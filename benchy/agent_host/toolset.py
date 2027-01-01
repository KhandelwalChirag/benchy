"""What the agent can call. The host handles limits, redaction and the transcript.

A toolset owns its sandbox. ``dispatch`` may finish the run by setting
``done``; ``interrupt`` must make an in-flight call return promptly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol

from benchy.agent_host.tools import TOOLS, SandboxTools, ToolError
from benchy.kernel.core.recipe import Recipe
from benchy.kernel.exec.local_docker import DockerProvider, DockerSandbox


@dataclass
class ToolReply:
    text: str
    timed_out: bool = False
    done: Optional[str] = None  # set to the run's summary to end it as submitted


class Toolset(Protocol):
    definitions: list[dict[str, Any]]

    def start(self, session_id: str) -> None: ...

    def dispatch(self, name: str, arguments: dict[str, Any]) -> ToolReply: ...

    def interrupt(self) -> None: ...

    def close(self) -> None: ...


def file_tool(tools: SandboxTools, name: str, arguments: dict[str, Any]) -> ToolReply:
    if name in {"exec", "job"}:
        text, timed_out = getattr(tools, name)(**arguments)
        return ToolReply(text, timed_out=timed_out)
    if name in {"list", "read", "search", "write", "edit"}:
        return ToolReply(getattr(tools, name)(**arguments))
    raise ToolError(f"unknown tool: {name}")


class SandboxToolset:
    """The plain toolset: one fresh work sandbox and ``submit_result(summary)``."""

    definitions = TOOLS

    def __init__(self, recipe: Recipe, *, exec_timeout_s: int, max_output_bytes: int,
                 max_exec_timeout_s: int = 0, wait_s: int = 300,
                 on_finish: Optional[Callable[[DockerSandbox], None]] = None):
        self.recipe = recipe
        self.exec_timeout_s = exec_timeout_s
        self.max_output_bytes = max_output_bytes
        self.max_exec_timeout_s, self.wait_s = max_exec_timeout_s, wait_s
        self.on_finish = on_finish
        self.sandbox: Optional[DockerSandbox] = None

    def start(self, session_id: str) -> None:
        self.sandbox = DockerProvider().create(self.recipe, "agent-work", run_id=session_id)
        self.tools = SandboxTools(self.sandbox, exec_timeout_s=self.exec_timeout_s,
                                  max_output_bytes=self.max_output_bytes,
                                  max_exec_timeout_s=self.max_exec_timeout_s, wait_s=self.wait_s)

    def dispatch(self, name: str, arguments: dict[str, Any]) -> ToolReply:
        if name == "submit_result":
            summary = str(arguments["summary"])
            return ToolReply("result submitted; stop now", done=summary)
        return file_tool(self.tools, name, arguments)

    def interrupt(self) -> None:
        if self.sandbox is not None:
            # Everything but the sandbox's PID 1.
            self.sandbox.exec("kill -9 -1", timeout=30, cwd="/")

    def close(self) -> None:
        if self.sandbox is None:
            return
        try:
            if self.on_finish is not None:
                self.on_finish(self.sandbox)
        finally:
            self.sandbox.destroy()
            self.sandbox = None
