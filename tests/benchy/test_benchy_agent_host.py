"""Fast agent-host unit tests: no Docker, no network."""

from __future__ import annotations

import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from benchy.agent_host import Limits, host, opencode
from benchy.agent_host.adapter import BRIDGE_JS
from benchy.agent_host.tools import TOOLS, SandboxTools, ToolError
from benchy.agent_host.toolset import SandboxToolset
from benchy.domain import ModelRef
from benchy.gateway import Gateway, GatewayConfig

UPSTREAM_KEY = "sk-dummy-upstream-key-0123456789abcdef"


class LocalShellSandbox:
    """Runs the tool scripts on a temp dir, standing in for the container."""

    def __init__(self, root):
        self.recipe = SimpleNamespace(workdir=str(root))

    def exec(self, cmd, timeout=300, cwd=None):
        proc = subprocess.run(["bash", "-c", cmd], cwd=cwd, capture_output=True,
                              text=True, timeout=timeout)
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout)

    def put_text(self, path, content):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)


@pytest.fixture
def root(tmp_path):
    if not shutil.which("realpath"):
        pytest.skip("needs GNU coreutils")
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("hello\n")
    (tmp_path / "outside.txt").write_text("secret\n")
    (work / "link").symlink_to(tmp_path / "outside.txt")
    (work / "dangling").symlink_to(tmp_path / "new.txt")
    (work / "up").symlink_to(tmp_path)
    return work


def make_session(root, limits=None):
    limits = limits or Limits()
    tools = SandboxTools(LocalShellSandbox(root), exec_timeout_s=limits.exec_timeout_s,
                         max_output_bytes=limits.max_output_bytes)
    gateway = Gateway(GatewayConfig(
        run_id="r", trial_id="t", model=ModelRef(endpoint_id="e", model_id="scripted"),
        upstream_base_url="http://127.0.0.1:1/v1", upstream_api_key=UPSTREAM_KEY))
    toolset = SandboxToolset(None, exec_timeout_s=1, max_output_bytes=1)
    toolset.tools = tools
    return host._Session(opencode.OpenCodeAdapter(), toolset, gateway, limits, [UPSTREAM_KEY])


def test_config_denies_everything_but_benchy_tools():
    config = opencode.opencode_config("m", "tok")
    assert config["permission"] == {"*": "deny", "benchy_*": "allow"}
    assert config["tools"] == {"*": False, "benchy_*": True}
    assert config["agent"]["benchy"]["permission"] == config["permission"]
    assert config["plugin"] == [] and config["autoupdate"] is False
    assert config["share"] == "disabled"
    assert opencode.AGENT_ENV["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert f"opencode-linux-x64@{opencode.OPENCODE_VERSION}" in opencode.DOCKERFILE


def test_agent_container_has_no_network_mounts_or_capabilities():
    argv = host.agent_container_command("n", "s", "img", {"A": "1"})
    assert argv[argv.index("--network") + 1] == "none"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--read-only" in argv
    assert not {"-v", "--mount", "--volume", "-p", "--publish", "--privileged"} & set(argv)
    assert argv[-1] == BRIDGE_JS and "127.0.0.1" in BRIDGE_JS


@pytest.mark.parametrize("path", ["../outside.txt", "/etc/passwd", "link", "dangling",
                                  "up/outside.txt", "a.txt/../../outside.txt", "x\0y"])
def test_file_tools_refuse_paths_outside_the_project(root, path):
    tools = make_session(root).tools.tools
    for call in (tools.read, tools.list, lambda p: tools.write(p, "x"),
                 lambda p: tools.search("secret", p)):
        with pytest.raises(ToolError):
            call(path)
    assert (root.parent / "outside.txt").read_text() == "secret\n"
    assert not (root.parent / "new.txt").exists()


def test_tools_work_inside_the_project(root):
    tools = make_session(root).tools.tools
    assert tools.read("a.txt") == "hello\n"
    assert tools.write("a.txt", "bye\n").startswith("wrote")
    assert "a.txt:1:bye" in tools.search("bye")
    assert "a.txt" in tools.list()
    assert tools.exec("echo out; echo err >&2; exit 3") == ("exit code 3\nout\nerr\n", False)


def test_bridge_requests_need_the_session_token_and_allow_two_routes(root):
    session = make_session(root)
    good = f"Bearer {session.token}"
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    for auth in ("", "Bearer wrong", f"Bearer {UPSTREAM_KEY}"):
        assert session.handle("POST", "/mcp", auth, body)[0] == 401
    status, _, payload = session.handle("POST", "/mcp", good, body)
    assert status == 200 and json.loads(payload)["result"]["tools"] == TOOLS
    assert session.handle("GET", "/mcp", good, b"")[0] == 405
    for path in ("/v1/embeddings", "/v1/files", "/v1/chat/completions/../../x"):
        assert session.handle("POST", path, good, b"{}")[0] == 404
    other = session.handle("POST", "/v1/chat/completions", good, b'{"model":"other"}')
    assert other[0] == 400 and b"model not allowed" in other[2]


def test_secrets_are_redacted_from_results_and_transcript(root):
    session = make_session(root)
    (root / "leak.txt").write_text(f"{UPSTREAM_KEY}\n{session.token}\nghp_{'a' * 20}\n")
    text, is_error = session.call("read", {"path": "leak.txt"})
    assert not is_error
    dumped = text + json.dumps(session.transcript)
    for secret in (UPSTREAM_KEY, session.token, "ghp_" + "a" * 20):
        assert secret not in dumped


def test_limits_refuse_further_calls_and_bad_calls_are_errors(root):
    session = make_session(root, Limits(max_tool_calls=2))
    assert session.call("bash", {})[1] and session.call("read", {"nope": 1})[1]
    text, is_error = session.call("read", {"path": "a.txt"})
    assert is_error and "limit" in text
    assert session.stop[2] == "tool_calls" and session.tool_calls == 2
    assert [e["executed"] for e in session.transcript] == [True, True, False]


def test_refused_builtin_calls_are_recorded_once(root):
    session = make_session(root)
    messages = [
        {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "bash", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "unavailable"},
    ]
    session._note_refused(messages)
    session._note_refused(messages)
    assert [(e["tool"], e["executed"]) for e in session.transcript] == [("bash", False)]


def test_gateway_budget_ends_the_run_without_calling_upstream(root):
    session = make_session(root)
    session.gateway.config.max_prompt_tokens = 1
    body = json.dumps({"model": "scripted", "messages": [{"content": "x" * 400}]}).encode()
    status = session.handle("POST", "/v1/chat/completions", f"Bearer {session.token}", body)[0]
    assert status == 429 and session.stop[2] == "budget"


def test_paged_read_and_exact_edit(root):
    tools = make_session(root).tools.tools
    (root / "n.txt").write_text("".join(f"{i}\n" for i in range(1, 11)))
    assert tools.read("n.txt", offset=4, limit=2).startswith("4\n5\n")
    assert "file has 10 lines" in tools.read("n.txt", offset=4, limit=2)
    tools.edit("n.txt", "10\n", "ten\n")
    assert (root / "n.txt").read_text().endswith("9\nten\n")
    with pytest.raises(ToolError, match="occurs"):
        tools.edit("n.txt", "\n", "x")


def test_a_redacted_read_cannot_be_written_back(root):
    session = make_session(root)
    tools = session.tools.tools
    secret = "ghp_" + "a" * 20
    (root / "cfg").write_text(f"key={secret}\nmode=1\n")
    shown, _ = session.call("read", {"path": "cfg"})
    assert secret not in shown and "<redacted>" in shown
    for name, args in (("write", {"path": "cfg", "content": shown}),
                       ("edit", {"path": "cfg", "old_string": "mode=1", "new_string": "<redacted>"}),
                       ("exec", {"command": "echo '<redacted>' > cfg"})):
        assert session.call(name, args)[1], name
    tools.edit("cfg", "mode=1", "mode=2")
    assert (root / "cfg").read_text() == f"key={secret}\nmode=2\n"
