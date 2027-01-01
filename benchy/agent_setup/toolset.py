"""The setup agent's tools: the file tools plus fresh sandboxes and the three exits."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Optional, Sequence

from benchy.agent_host.tools import TOOLS, SandboxTools, ToolError, _schema
from benchy.agent_host.toolset import ToolReply, file_tool
from benchy.agent_setup.check import Aborted, SmokeTask, clean_check
from benchy.agent_setup.prompt import REPO_DIR
from benchy.agent_setup.containers import SetupNetwork, docker
from benchy.agent_setup.recipe import (
    CLAIMS, HARNESS_DIR, RecipeError, SetupRecipe, official_image, verify_evidence)
from benchy.agent_setup.source import Tree, copy_in
from benchy.domain import SourceRepo
from benchy.gateway import Gateway

CANNOT_REASONS = ("no_agent_entrypoint", "gui_only", "vendor_locked_model_api", "other")

_STRING_LIST = {"type": "array", "items": {"type": "string"}}
_EVIDENCE = {"type": "array", "description": "Quotes from repository files",
             "items": {"type": "object", "properties": {
                 "claim": {"type": "string"}, "file": {"type": "string"}, "quote": {"type": "string"}},
                 "required": ["claim", "file", "quote"]}}


def _object(required: list[str], **properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


_text = lambda d: {"type": "string", "description": d}  # noqa: E731

DEFINITIONS = [t for t in TOOLS if t["name"] != "submit_result"] + [
    {"name": "reset_sandbox",
     "description": "Throw the sandbox away and start a fresh one with the untouched source.",
     "inputSchema": _schema(base_image=("string", "Docker Official Image, name:tag", True))},
    {"name": "submit_result",
     "description": "Submit the recipe. Benchy rebuilds it from scratch and runs a real task; "
                    "a failure comes back here with evidence and you may submit again.",
     "inputSchema": _object(
         ["base_image", "build_steps", "run_command", "api", "base_url_env", "api_key_env",
          "model_env", "evidence"],
         base_image=_text("Image you developed on"),
         build_steps={**_STRING_LIST, "description": "Root shell commands, run in the project "
                      "directory on the benchmark task image"},
         run_command=_text("One line with {instruction}; may use {harness_dir} {workdir} {model}"),
         workdir=_text("/workspace (default) or /opt/benchy-harness"),
         api=_text("openai-chat"),
         base_url_env=_text("Variable the harness reads the API base URL from (ends in /v1)"),
         api_key_env=_text("Variable it reads the API key from"),
         model_env=_text("Variable it reads the model name from"),
         env={"type": "object", "description": "Other fixed variables"},
         adapter_files={"type": "object", "description": "Path to content; installed under "
                        "/opt/benchy-adapter/"},
         expected_outputs=_STRING_LIST,
         version_command=_text("Optional quick command proving the install works"),
         timeout_s={"type": "integer"}, memory_mb={"type": "integer"},
         evidence={**_EVIDENCE, "description": f"One quote per claim: {', '.join(CLAIMS)}"})},
    {"name": "cannot_benchmark",
     "description": "This repository cannot be benchmarked. Cite the files that show why.",
     "inputSchema": _object(
         ["reason", "explanation", "evidence"],
         reason={"type": "string", "enum": list(CANNOT_REASONS)},
         explanation=_text("Why"), evidence=_EVIDENCE)},
    {"name": "give_up",
     "description": "Stop when something outside your control blocks the setup.",
     "inputSchema": _object(
         ["tried", "blocker", "would_help"],
         tried=_text("What you tried"), blocker=_text("What blocks it"),
         would_help=_text("What the user could provide"))},
]


class SetupToolset:
    definitions = DEFINITIONS

    def __init__(self, *, network: SetupNetwork, source: SourceRepo, tree: Tree, build_tree: Tree,
                 tasks: Sequence[SmokeTask], smoke_gateway: Callable[[], Gateway], default_image: str,
                 recorder: Any, exec_timeout_s: int = 600, max_exec_timeout_s: int = 3600,
                 max_output_bytes: int = 64_000):
        self.network, self.source, self.tree, self.build_tree = network, source, tree, build_tree
        self.tasks, self.smoke_gateway, self.default_image = tasks, smoke_gateway, default_image
        self.recorder = recorder
        self.limits = (exec_timeout_s, max_exec_timeout_s, max_output_bytes)
        self.sandbox = None
        self.outcome: Optional[dict[str, Any]] = None  # SetupResult fields
        self.frozen = None
        self.stopped = False

    def start(self, session_id: str) -> None:
        self._sandbox(self.default_image)

    def _sandbox(self, image: str) -> None:
        box = self.network.container(image, purpose="work", workdir=HARNESS_DIR)
        try:
            copy_in(box.container_id, HARNESS_DIR, self.build_tree)
            if self.source.subdir not in ("", "."):
                copy_in(box.container_id, REPO_DIR, self.tree)
            needs = "command -v bash && command -v realpath && command -v base64 && command -v timeout"
            if docker("exec", box.container_id, "sh", "-c", needs).returncode:
                raise ToolError(f"{image} lacks bash or GNU coreutils; use a Debian-based image")
        except BaseException:
            box.destroy()
            raise
        if self.sandbox is not None:
            self.sandbox.destroy()
        self.sandbox = box
        exec_s, max_exec_s, max_output = self.limits
        self.tools = SandboxTools(box, exec_timeout_s=exec_s, max_output_bytes=max_output,
                                  max_exec_timeout_s=max_exec_s)

    def dispatch(self, name: str, arguments: dict[str, Any]) -> ToolReply:
        try:
            if name == "reset_sandbox":
                image = official_image(arguments.get("base_image"))
                try:
                    self._sandbox(image)
                except RuntimeError as exc:
                    raise ToolError(str(exc)) from exc
                return ToolReply(f"fresh sandbox from {image}")
            if name == "submit_result":
                return self._submit(dict(arguments))
            if name == "cannot_benchmark":
                return self._cannot(**arguments)
            if name == "give_up":
                return self._give_up(**arguments)
        except RecipeError as exc:
            raise ToolError(str(exc)) from exc
        seen = len(self.network.refused)
        reply = file_tool(self.tools, name, arguments)
        new = self.network.refused[seen:]
        if new:
            reply.text += "\n[network refused: " + "; ".join(new[:20]) + "]"
        return reply

    def _submit(self, data: dict[str, Any]) -> ToolReply:
        # Quotes may come from the harness directory or from the rest of the repository.
        both = Tree(b"", files={**self.tree.files, **self.build_tree.files})
        recipe = SetupRecipe.parse(data, both)
        result = self.recorder.result
        attempt = {"recipe": recipe.to_dict(), "passed": False, "evidence": "check did not finish"}
        result.attempts.append(attempt)
        self.recorder.save()
        metadata = {"agent_setup": {
            "setup_id": result.setup_id, "developed_on": recipe.base_image,
            "evidence": recipe.evidence}}
        try:
            check = clean_check(
                recipe=recipe, source=self.source, tree=self.build_tree, tasks=self.tasks,
                network=self.network, gateway=self.smoke_gateway(), metadata=metadata,
                abort=lambda: self.stopped)
        except Aborted as exc:
            raise ToolError(str(exc)) from exc
        attempt.update(passed=check.passed, evidence=check.evidence,
                       model_calls=check.model_calls, cost=check.cost, images=check.images)
        self.recorder.save()
        if not check.passed:
            return ToolReply(f"clean check FAILED\n{check.evidence}\nFix the recipe and submit again.")
        self.frozen = check.manifest.freeze(check.report)
        report = replace(check.report, manifest_id=self.frozen.manifest_id)
        self.outcome = {"state": type(result.state)("ready"), "manifest": self.frozen.to_dict(),
                        "gate_report": report.to_dict(), "evidence": recipe.evidence}
        return ToolReply("clean check passed; stop now", done="ready")

    def _cannot(self, reason: str, explanation: str, evidence: list) -> ToolReply:
        if reason not in CANNOT_REASONS:
            raise ToolError(f"reason: one of {CANNOT_REASONS}")
        checked = verify_evidence(evidence, self.tree)
        state = type(self.recorder.result.state)("cannot_be_benchmarked")
        self.outcome = {"state": state, "reason": f"{reason}: {explanation}"[:2000],
                        "evidence": checked}
        return ToolReply("recorded; stop now", done="cannot_be_benchmarked")

    def _give_up(self, tried: str, blocker: str, would_help: str) -> ToolReply:
        state = type(self.recorder.result.state)("failed")
        self.outcome = {"state": state, "reason": str(blocker)[:2000], "tried": str(tried)[:2000],
                        "blocker": str(blocker)[:2000], "would_help": str(would_help)[:2000]}
        return ToolReply("recorded; stop now", done="failed")

    def interrupt(self) -> None:
        """Stop whatever is running: the clean check or a command in the sandbox."""
        self.stopped = True
        for purpose in ("check-build", "check-smoke", "work"):
            ids = docker("ps", "-q", "--filter", f"label={self.network.label}",
                         "--filter", f"label=benchy.purpose={purpose}").stdout.decode().split()
            if ids:
                docker("rm", "-f", *ids)

    def close(self) -> None:
        self.stopped = True
        if self.sandbox is not None:
            self.sandbox.destroy()
            self.sandbox = None


__all__ = ["DEFINITIONS", "SetupToolset"]
