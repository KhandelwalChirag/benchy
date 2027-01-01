"""The tools the agent may use. Every one of them acts on the work sandbox only.

File tools are additionally confined to the sandbox workdir: the path is
resolved inside the sandbox (following symlinks) and refused if it lands
elsewhere. ``exec`` is bounded by the sandbox container itself.
"""

from __future__ import annotations

import base64
import shlex
from typing import Any, Optional

from benchy.kernel.exec.local_docker import DockerSandbox


class ToolError(Exception):
    """A refused or failed tool call; the text is returned to the agent."""


def _schema(**props: tuple[str, str, bool]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {k: {"type": t, "description": d} for k, (t, d, _) in props.items()},
        "required": [k for k, (_, _, required) in props.items() if required],
        "additionalProperties": False,
    }


TOOLS: list[dict[str, Any]] = [
    {"name": "list", "description": "List files in a project directory (two levels).",
     "inputSchema": _schema(path=("string", "Directory, default project root", False))},
    {"name": "read", "description": "Read a project file. Long files are paged by line.",
     "inputSchema": _schema(path=("string", "File path", True),
                            offset=("integer", "First line, from 1", False),
                            limit=("integer", "Number of lines", False))},
    {"name": "search", "description": "Search project files for a regular expression.",
     "inputSchema": _schema(pattern=("string", "Extended regular expression", True),
                            path=("string", "Where to search, default project root", False))},
    {"name": "write", "description": "Create or overwrite a project file.",
     "inputSchema": _schema(path=("string", "File path", True),
                            content=("string", "Full file content", True))},
    {"name": "edit", "description": "Replace one exact piece of text in a file.",
     "inputSchema": _schema(path=("string", "File path", True),
                            old_string=("string", "Exact text that occurs once", True),
                            new_string=("string", "Replacement", True))},
    {"name": "exec", "description": "Run a bash command in the project root.",
     "inputSchema": _schema(command=("string", "Command", True),
                            timeout_s=("integer", "Longer limit for builds", False))},
    {"name": "submit_result", "description": "Finish the task and report the result.",
     "inputSchema": _schema(summary=("string", "What was done and how to verify it", True))},
]


REDACTION_MARK = "<redacted>"
MAX_EDIT_BYTES = 2_000_000


class SandboxTools:
    def __init__(self, sandbox: DockerSandbox, *, exec_timeout_s: int, max_output_bytes: int,
                 max_exec_timeout_s: int = 0):
        self.sandbox = sandbox
        self.root = sandbox.recipe.workdir.rstrip("/")
        self.exec_timeout_s = int(exec_timeout_s)
        self.max_exec_timeout_s = max(int(max_exec_timeout_s), self.exec_timeout_s)
        self.max_output_bytes = int(max_output_bytes)

    def _run(self, script: str, timeout_s: int = 0) -> tuple[int, str]:
        limit = (timeout_s or self.exec_timeout_s) + 30
        result = self.sandbox.exec(script, timeout=limit, cwd=self.root)
        return result.exit_code, result.stdout

    def _capped(self, command: str, *, keep: str = "head",
                timeout_s: int = 0) -> tuple[int, str, int]:
        """Run ``command`` in a subshell; return (exit code, bounded output, size)."""
        script = (
            f"f=$(mktemp); ( {command} ) >\"$f\" 2>&1 </dev/null; rc=$?; "
            f"echo \"$rc $(stat -c %s \"$f\")\"; "
            f"{keep} -c {self.max_output_bytes} \"$f\" | base64 -w0; rm -f \"$f\""
        )
        code, out = self._run(script, timeout_s)
        header, _, encoded = out.partition("\n")
        try:
            rc, size = (int(v) for v in header.split())
            text = base64.b64decode(encoded).decode("utf-8", errors="replace")
        except ValueError as exc:
            raise ToolError(f"sandbox command failed (exit {code})") from exc
        return rc, text, size

    def _note(self, text: str, size: int) -> str:
        if size <= self.max_output_bytes:
            return text
        return f"{text}\n[output truncated: {size} bytes, limit {self.max_output_bytes}]"

    def resolve(self, path: Any) -> str:
        if not isinstance(path, str) or "\0" in path or len(path) > 4096:
            raise ToolError("invalid path")
        code, out = self._run(f"realpath -m -- {shlex.quote(path or '.')}")
        resolved = out[:-1] if out.endswith("\n") else out
        if code != 0 or not (resolved == self.root or resolved.startswith(self.root + "/")):
            raise ToolError(f"refused: path is outside the project: {path}")
        return resolved

    def list(self, path: str = ".") -> str:
        target = shlex.quote(self.resolve(path))
        rc, text, size = self._capped(
            f"find {target} -mindepth 1 -maxdepth 2 -name .git -prune -o "
            f"-mindepth 1 -maxdepth 2 -printf '%y %s %P\\n' | sort -k3"
        )
        if rc != 0:
            raise ToolError(text)
        return self._note(text, size)

    def read(self, path: str, offset: int = 1, limit: int = 0) -> str:
        target = shlex.quote(self.resolve(path))
        first = max(1, int(offset))
        command = f"test -f {target} && tail -n +{first} -- {target}"
        if int(limit) > 0:
            command += f" | head -n {int(limit)}"
        rc, text, size = self._capped(command)
        if rc != 0:
            raise ToolError(f"not a readable file: {path}")
        if size > self.max_output_bytes:
            shown = text.count("\n")
            return (f"{text}\n[output truncated: {size} bytes, limit {self.max_output_bytes}; "
                    f"continue with offset={first + max(1, shown)}]")
        if first > 1 or int(limit) > 0:
            code, total = self._run(f"wc -l < {target}")
            text += f"\n[lines from {first}; file has {total.strip()} lines]"
        return text

    def search(self, pattern: str, path: str = ".") -> str:
        target = shlex.quote(self.resolve(path))
        rc, text, size = self._capped(
            f"timeout -s KILL {self.exec_timeout_s} grep -rnIE --exclude-dir=.git "
            f"-e {shlex.quote(str(pattern))} -- {target}"
        )
        if rc > 1:
            raise ToolError(self._note(text, size) or f"search failed (exit {rc})")
        return self._note(text, size) or "no matches"

    def _content(self, target: str) -> Optional[str]:
        """The exact current content of a text file, or None if there is none."""
        quoted = shlex.quote(target)
        code, out = self._run(
            f"test -f {quoted} && test $(stat -c %s {quoted}) -le {MAX_EDIT_BYTES} "
            f"&& base64 -w0 -- {quoted}")
        if code != 0:
            return None
        try:
            return base64.b64decode(out).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None

    def _no_mark(self, text: str, current: Optional[str] = None) -> None:
        """A redacted read must never be written back over the real value."""
        if text.count(REDACTION_MARK) > (current or "").count(REDACTION_MARK):
            raise ToolError(
                f"refused: {REDACTION_MARK} stands for a hidden value and must not be "
                "written. Use edit on text that does not include it.")

    def write(self, path: str, content: str) -> str:
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        target = self.resolve(path)
        quoted = shlex.quote(target)
        code, mode = self._run(f"test ! -d {quoted} && (stat -c %a {quoted} 2>/dev/null || true)")
        if code != 0:
            raise ToolError(f"is a directory: {path}")
        if REDACTION_MARK in content:
            self._no_mark(content, self._content(target))
        self.sandbox.put_text(target, content)
        if mode.strip():
            self._run(f"chmod {int(mode.strip())} {quoted}")
        return f"wrote {len(content.encode('utf-8'))} bytes to {path}"

    def edit(self, path: str, old_string: str, new_string: str) -> str:
        if not old_string or old_string == new_string:
            raise ToolError("old_string must be non-empty and differ from new_string")
        self._no_mark(old_string)
        self._no_mark(new_string)
        current = self._content(self.resolve(path))
        if current is None:
            raise ToolError(f"not an editable text file: {path}")
        found = current.count(old_string)
        if found != 1:
            raise ToolError(f"old_string occurs {found} times in {path}; it must occur once")
        self.write_exact(path, current.replace(old_string, new_string, 1))
        return f"edited {path}"

    def write_exact(self, path: str, content: str) -> None:
        """Write content derived from the real file (it may contain its own marks)."""
        target = self.resolve(path)
        quoted = shlex.quote(target)
        _, mode = self._run(f"stat -c %a {quoted} 2>/dev/null || true")
        self.sandbox.put_text(target, content)
        if mode.strip():
            self._run(f"chmod {int(mode.strip())} {quoted}")

    def exec(self, command: str, timeout_s: int = 0) -> tuple[str, bool]:
        """Return (text, timed_out). A timeout kills the command, not the sandbox."""
        self._no_mark(str(command))
        limit = min(int(timeout_s) or self.exec_timeout_s, self.max_exec_timeout_s)
        rc, text, size = self._capped(
            f"timeout -s KILL {limit} bash -c {shlex.quote(str(command))}",
            keep="tail", timeout_s=limit,
        )
        timed_out = rc in (124, 137)
        status = f"exit code {rc}"
        if timed_out:
            status += f" (killed; exec timeout is {limit}s)"
        return f"{status}\n{self._note(text, size)}", timed_out
