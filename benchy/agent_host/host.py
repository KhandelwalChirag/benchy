"""Supervise one agent session: containers, tool server, limits, transcript.

Benchy holds the only links to both containers. The agent container gets a
random per-session token; the real upstream key stays in this process, inside
the :class:`benchy.gateway.Gateway` that model calls are forwarded through.
The gateway does not authenticate callers, so it is never started as a server
here: the token is checked in this module before ``Gateway.forward``.
"""

from __future__ import annotations

import base64
import hmac
import json
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Callable, Optional

from benchy.agent_host.adapter import BRIDGE_JS, AgentAdapter
from benchy.agent_host.opencode import OpenCodeAdapter
from benchy.agent_host.tools import ToolError
from benchy.agent_host.toolset import SandboxToolset, Toolset
from benchy.artifacts import ArtifactStore
from benchy.domain import Artifact
from benchy.gateway import Gateway
from benchy.kernel.core.recipe import Recipe
from benchy.kernel.exec.local_docker import DockerSandbox
from benchy.observability import redact
from benchy.onboarding.assistant import redact_secrets

SESSION_LABEL = "benchy.agent_session"
WARN_AT = (0.6, 0.8, 0.9)  # shares of a limit at which the agent is told
KEEP_NEWEST = 3  # tool results that are always resent whole
ELIDE_OVER = 1200


def elide_old_results(messages: list[Any], keep_chars: int) -> int:
    """Shorten old, long tool results in place; return the characters removed.

    Every request resends the whole conversation, so one large result is paid for
    on every later call. The newest results stay whole. An older one keeps its
    start and end and says how to get the rest; the transcript keeps everything.
    """
    removed = kept = newer = 0
    for message in reversed(messages):
        if not (isinstance(message, dict) and message.get("role") == "tool"):
            continue
        content = message.get("content")
        if not isinstance(content, str):
            continue
        newer += 1
        kept += len(content)
        if newer <= KEEP_NEWEST or kept <= keep_chars or len(content) <= ELIDE_OVER:
            continue
        short = (f"{content[:500]}\n[... {len(content) - 800} characters of this older result "
                 f"are no longer resent; call the tool again if you need them ...]\n{content[-300:]}")
        removed += len(content) - len(short)
        message["content"] = short
    return removed


class AgentStatus(str, Enum):
    SUBMITTED = "submitted"
    LIMIT_REACHED = "limit_reached"
    AGENT_FAILED = "agent_failed"
    CANCELLED = "cancelled"


@dataclass
class Limits:
    wall_time_s: float = 1800.0
    max_tool_calls: int = 200
    max_model_calls: int = 250
    exec_timeout_s: int = 600
    max_exec_timeout_s: int = 1800  # what the agent may ask for on a build
    exec_wait_s: int = 300  # longest one call stays silent while a command runs
    tool_wait_s: int = 7200  # how long the CLI waits for one tool call
    max_exec_timeouts: int = 5
    max_output_bytes: int = 12_000  # one tool result; longer output is cut or paged
    keep_result_chars: int = 30_000  # newest tool results resent in full; 0 keeps all
    max_total_output_bytes: int = 4_000_000  # all tool results; ends the run


@dataclass
class AgentResult:
    status: AgentStatus
    detail: str = ""
    limit: str = ""
    summary: str = ""
    transcript: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: int = 0
    model_calls: int = 0
    duration_s: float = 0.0
    startup_s: float = 0.0
    agent_output: str = ""
    transcript_artifact: Optional[Artifact] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        data.pop("transcript_artifact")
        return data


class _Session:
    def __init__(self, adapter: AgentAdapter, tools: Toolset, gateway: Gateway,
                 limits: Limits, secrets_: list[str]):
        self.adapter = adapter
        self.tools = tools
        self.gateway = gateway
        self.limits = limits
        self.token = secrets.token_urlsafe(32)
        self.secrets = [s for s in [self.token, *secrets_] if s]
        self.lock = threading.Lock()  # one tool call at a time
        self.stop: Optional[tuple[AgentStatus, str, str]] = None
        self.summary: Optional[str] = None
        self.transcript: list[dict[str, Any]] = []
        self.tool_calls = 0
        self.model_calls = 0
        self.output_bytes = 0
        self.exec_timeouts = 0
        self.refused: set[str] = set()
        self.ready = threading.Event()
        self.started = time.monotonic()
        self.warned: dict[str, float] = {}

    def usage(self) -> dict[str, tuple[float, float]]:
        """``limit name -> (used, cap)`` for every limit that ends the run."""
        usage = {
            "tool calls": (self.tool_calls, self.limits.max_tool_calls),
            "model calls": (self.model_calls, self.limits.max_model_calls),
            "seconds": (time.monotonic() - self.started, self.limits.wall_time_s),
        }
        from_gateway = getattr(self.gateway, "usage", None)
        if from_gateway is not None:
            usage.update(from_gateway())
        else:
            config, stats = self.gateway.config, self.gateway.stats
            usage["prompt tokens"] = (stats.prompt_tokens, config.max_prompt_tokens)
            usage["completion tokens"] = (stats.completion_tokens, config.max_completion_tokens)
            usage["USD"] = (stats.cost_usd, config.max_usd or 0)
        return usage

    def budget_warning(self) -> str:
        """Said once per limit and threshold, on the tool result that follows it."""
        lines = []
        for name, (used, cap) in self.usage().items():
            if not cap:
                continue
            passed = [at for at in WARN_AT if used >= at * cap]
            if passed and passed[-1] > self.warned.get(name, 0):
                self.warned[name] = passed[-1]
                left = max(0, cap - used)
                lines.append(f"{name}: {used / cap:.0%} used, "
                             f"{left:.2f} left" if name == "USD" else
                             f"{name}: {used / cap:.0%} used, {int(left)} left")
        if not lines:
            return ""
        return ("\n[BUDGET " + "; ".join(lines) + ". The check that submit_result runs also uses "
                "the token, call and time budget. Submit your best recipe while it can still be "
                "checked, or call a stop tool and say what you learned and what blocks you.]")

    def clean(self, value: Any) -> Any:
        """Redact exact session secrets and credential-shaped text."""
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "<redacted>")
            return redact_secrets(value)
        if isinstance(value, dict):
            return redact({k: self.clean(v) for k, v in value.items()})
        if isinstance(value, list):
            return [self.clean(v) for v in value]
        return value

    def limit(self, name: str, detail: str) -> None:
        if self.stop is None:
            self.stop = (AgentStatus.LIMIT_REACHED, detail, name)

    # -- MCP ---------------------------------------------------------------

    def mcp(self, message: dict[str, Any]) -> Optional[dict[str, Any]]:
        """The subset of MCP (JSON-RPC 2.0) that a tools-only server needs."""
        if "id" not in message:
            return None  # notification
        method = message.get("method")
        params = message.get("params") or {}
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            reply["result"] = {
                "protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "benchy", "version": "1"},
            }
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": self.tools.definitions}
        elif method == "tools/call":
            text, is_error = self.call(str(params.get("name")), params.get("arguments") or {})
            reply["result"] = {"content": [{"type": "text", "text": text}], "isError": is_error}
        else:
            reply["error"] = {"code": -32601, "message": "method not found"}
        return reply

    def call(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        with self.lock:
            started, clock = time.time(), time.monotonic()
            executed, is_error = False, True
            if self.stop or self.summary is not None:
                text = "refused: the run has ended"
            elif self.tool_calls >= self.limits.max_tool_calls:
                self.limit("tool_calls", f"tool call limit of {self.limits.max_tool_calls} reached")
                text = "refused: tool call limit reached"
            else:
                self.tool_calls += 1
                executed = True
                try:
                    text, is_error = self._dispatch(name, arguments), False
                except ToolError as exc:
                    text = str(exc)
                except TypeError:
                    text = f"invalid arguments for {name}"
                except Exception as exc:  # noqa: BLE001 - report, never hang the agent
                    text = f"tool failed: {type(exc).__name__}: {exc}"
                    self.stop = self.stop or (AgentStatus.AGENT_FAILED, self.clean(text), "")
            text = self.clean(text)
            if executed and self.summary is None:
                text += self.budget_warning()
            self.transcript.append({
                "seq": len(self.transcript) + 1, "tool": name,
                "arguments": self.clean(arguments), "result": text, "is_error": is_error,
                "executed": executed, "started_at": started,
                "duration_s": round(time.monotonic() - clock, 3),
            })
            self.output_bytes += len(text.encode("utf-8"))
            if self.output_bytes > self.limits.max_total_output_bytes:
                self.limit("total_output", "total tool output limit reached")
            return text, is_error

    def _dispatch(self, name: str, arguments: dict[str, Any]) -> str:
        reply = self.tools.dispatch(name, arguments)
        if reply.done is not None:
            self.summary = self.clean(reply.done)
        if reply.timed_out:
            self.exec_timeouts += 1
            if self.exec_timeouts >= self.limits.max_exec_timeouts:
                self.limit("exec_timeouts", f"{self.exec_timeouts} commands timed out")
        return reply.text

    # -- HTTP relayed from the agent container ------------------------------

    def handle(self, method: str, path: str, auth: str, body: bytes) -> tuple[int, str, bytes]:
        if not hmac.compare_digest(auth.encode(), f"Bearer {self.token}".encode()):
            return 401, "application/json", b'{"error":"unauthorized"}'
        if path == "/mcp":
            if method != "POST":
                return 405, "application/json", b"{}"
            reply = self.mcp(json.loads(body))
            if reply is None:
                return 202, "application/json", b""
            return 200, "application/json", json.dumps(reply).encode()
        # Only chat completions: the gateway would forward any path with the real key.
        if method == "POST" and path == self.adapter.model_path:
            return self.model_call(body)
        return 404, "application/json", b'{"error":"not found"}'

    def model_call(self, body: bytes) -> tuple[int, str, bytes]:
        request = json.loads(body)
        self._note_refused(request.get("messages") or [])
        self.model_calls += 1
        if self.stop or self.model_calls > self.limits.max_model_calls:
            self.limit("model_calls", f"model call limit of {self.limits.max_model_calls} reached")
            return 400, "application/json", b'{"error":{"message":"benchy: run has ended"}}'
        if request.get("model") != self.gateway.config.model.model_id:
            return 400, "application/json", b'{"error":{"message":"benchy: model not allowed"}}'
        if self.limits.keep_result_chars and elide_old_results(
                request.get("messages") or [], self.limits.keep_result_chars):
            body = json.dumps(request).encode()
        status, headers, payload, _, _ = self.gateway.forward(
            "POST", self.adapter.model_path, {}, body
        )
        if self.gateway.stats.budget_exceeded:
            self.limit("budget", self.gateway.stats.budget_reason)
        content_type = next(
            (v for k, v in headers.items() if k.lower() == "content-type"), "application/json"
        )
        return status, content_type, payload

    def _note_refused(self, messages: list[Any]) -> None:
        for call in self.adapter.refused_calls(messages):
            if call.call_id in self.refused:
                continue
            self.refused.add(call.call_id)
            self.transcript.append({
                "seq": len(self.transcript) + 1, "tool": call.tool,
                "arguments": self.clean(call.arguments), "result": self.clean(call.result),
                "is_error": True, "executed": False, "started_at": time.time(), "duration_s": 0.0,
            })

    # -- bridge pipe --------------------------------------------------------

    def pump(self, bridge: subprocess.Popen) -> None:
        write_lock = threading.Lock()

        def serve(message: dict[str, Any]) -> None:
            try:
                status, content_type, payload = self.handle(
                    message["method"], message["path"], message["auth"],
                    base64.b64decode(message["body"]),
                )
            except Exception as exc:  # noqa: BLE001 - the bridge must be answered
                status, content_type = 502, "application/json"
                payload = json.dumps({"error": self.clean(str(exc))}).encode()
            reply = json.dumps({
                "id": message["id"], "status": status, "contentType": content_type,
                "body": base64.b64encode(payload).decode(),
            })
            try:
                with write_lock:
                    bridge.stdin.write(reply + "\n")
                    bridge.stdin.flush()
            except (OSError, ValueError):
                pass  # container already gone

        for line in bridge.stdout:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("ready"):
                self.ready.set()
            elif "id" in message:
                threading.Thread(target=serve, args=(message,), daemon=True).start()


def agent_container_command(name: str, session_id: str, image: str, env: dict[str, str],
                            labels: tuple[str, ...] = ()) -> list[str]:
    """``docker run`` argv for the agent: no network, mounts, socket or capabilities."""
    command = [
        "docker", "run", "-i", "--rm", "--init", "--name", name,
        "--label", "benchy.managed=true", "--label", f"{SESSION_LABEL}={session_id}",
        "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "256", "--memory", "1g", "--read-only",
        "--tmpfs", "/tmp:rw,exec,nosuid,size=256m,mode=1777",
        "--tmpfs", "/home/node:rw,nosuid,size=256m,uid=1000,gid=1000",
    ]
    for label in labels:
        command += ["--label", label]
    for key, value in env.items():
        command += ["-e", f"{key}={value}"]
    return command + [image, "node", "-e", BRIDGE_JS]


def run_agent_session(
    *,
    task: str,
    recipe: Optional[Recipe] = None,
    toolset: Optional[Toolset] = None,
    gateway: Gateway,
    limits: Optional[Limits] = None,
    cancel: Optional[threading.Event] = None,
    artifacts: Optional[ArtifactStore] = None,
    on_finish: Optional[Callable[[DockerSandbox], None]] = None,
    adapter: Optional[AgentAdapter] = None,
    labels: tuple[str, ...] = (),
) -> AgentResult:
    """Run one agent task with a toolset (default: a fresh sandbox from ``recipe``).

    ``gateway`` must not be started: it is used for forwarding, budget and cost
    only. ``on_finish`` sees the work sandbox before it is destroyed. A recipe
    with ``network=False`` gives the sandbox no network at all.
    """
    limits = limits or Limits()
    cancel = cancel or threading.Event()
    adapter = adapter or OpenCodeAdapter()
    if toolset is None:
        if recipe is None:
            raise ValueError("pass a recipe or a toolset")
        toolset = SandboxToolset(recipe, exec_timeout_s=limits.exec_timeout_s,
                                 max_output_bytes=limits.max_output_bytes,
                                 max_exec_timeout_s=limits.max_exec_timeout_s,
                                 wait_s=limits.exec_wait_s,
                                 on_finish=on_finish)
    started = time.monotonic()
    session_id = secrets.token_hex(6)
    name = f"benchy-agenthost-{session_id}"
    session: Optional[_Session] = None
    bridge: Optional[subprocess.Popen] = None
    agent: Optional[subprocess.Popen] = None
    output = tempfile.TemporaryFile()
    startup_s = 0.0
    status: tuple[AgentStatus, str, str] = (AgentStatus.AGENT_FAILED, "not started", "")

    def interrupted() -> Optional[tuple[AgentStatus, str, str]]:
        if cancel.is_set():
            return AgentStatus.CANCELLED, "cancelled by caller", ""
        if session and session.stop:
            return session.stop
        if time.monotonic() - started >= limits.wall_time_s:
            return (AgentStatus.LIMIT_REACHED,
                    f"wall time limit of {limits.wall_time_s}s reached", "wall_time")
        return None

    try:
        adapter.ensure_image()
        toolset.start(session_id)
        session = _Session(adapter, toolset, gateway, limits, [gateway.config.upstream_api_key])
        model_id = gateway.config.model.model_id
        bridge = subprocess.Popen(
            agent_container_command(
                name, session_id, adapter.image,
                adapter.env(model_id, session.token, limits.tool_wait_s), labels),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8",
        )
        threading.Thread(target=session.pump, args=(bridge,), daemon=True).start()
        while not session.ready.wait(0.1):
            if bridge.poll() is not None:
                raise RuntimeError("agent container exited before it was ready")
            if interrupted():
                break
        startup_s = time.monotonic() - started
        stopped = interrupted()
        if not stopped:
            agent = subprocess.Popen(
                ["docker", "exec", name, *adapter.command(model_id, task)],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            )
            while agent.poll() is None and not (stopped := interrupted()):
                time.sleep(0.1)
        stopped = stopped or session.stop
        if session.summary is not None:
            status = (AgentStatus.SUBMITTED, "", "")
        elif stopped:
            status = stopped
        else:
            status = (AgentStatus.AGENT_FAILED,
                      f"agent exited with code {agent.returncode} without submit_result", "")
    except Exception as exc:  # noqa: BLE001 - every run ends in an explicit status
        detail = f"{type(exc).__name__}: {exc}"
        status = (AgentStatus.AGENT_FAILED, session.clean(detail) if session else detail, "")
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        for process in (agent, bridge):
            if process is None:
                continue
            if process.stdin:
                process.stdin.close()  # the bridge exits on EOF and --rm removes it
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
        # BaseException (Ctrl-C) skips the code below, so clean up here.
        if sys.exc_info()[0] is not None:
            toolset.close()

    result = AgentResult(status=status[0], detail=status[1], limit=status[2])
    result.startup_s = round(startup_s, 3)
    try:
        if session is not None:
            session.stop = session.stop or status
            if session.lock.locked():
                toolset.interrupt()
            with session.lock:
                result.summary = session.summary or ""
                result.transcript = list(session.transcript)
                result.tool_calls = session.tool_calls
                result.model_calls = session.model_calls
        output.seek(0, 2)
        output.seek(max(0, output.tell() - 200_000))
        result.agent_output = adapter.parse_output(output.read().decode("utf-8", errors="replace"))
        output.close()
        if session is not None:
            result.agent_output = session.clean(result.agent_output)
    finally:
        toolset.close()
    result.duration_s = round(time.monotonic() - started, 3)
    if artifacts is not None:
        result.transcript_artifact = artifacts.put_json(
            result.to_dict(), f"agent/{session_id}/transcript.json"
        )
    return result
