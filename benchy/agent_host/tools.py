"""The tools the agent may use. Every one of them acts on the work sandbox only.

File tools are additionally confined to the sandbox workdir: the path is
resolved inside the sandbox (following symlinks) and refused if it lands
elsewhere. ``exec`` is bounded by the sandbox container itself.
"""

from __future__ import annotations

import base64
import shlex
import time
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
    {"name": "list", "description": "List one directory. Directories end in /.",
     "inputSchema": _schema(path=("string", "Directory, default project root", False),
                            offset=("integer", "Skip this many entries", False))},
    {"name": "read", "description": "Read part of a project file: 200 lines unless limit says more.",
     "inputSchema": _schema(path=("string", "File path", True),
                            offset=("integer", "First line, from 1", False),
                            limit=("integer", "Number of lines", False))},
    {"name": "search", "description": "Search project files for a regular expression. "
     "Shows at most 10 matches per file and 80 in all.",
     "inputSchema": _schema(pattern=("string", "Extended regular expression", True),
                            path=("string", "Where to search, default project root", False))},
    {"name": "write", "description": "Create or overwrite a project file.",
     "inputSchema": _schema(path=("string", "File path", True),
                            content=("string", "Full file content", True))},
    {"name": "edit", "description": "Replace one exact piece of text in a file.",
     "inputSchema": _schema(path=("string", "File path", True),
                            old_string=("string", "Exact text that occurs once", True),
                            new_string=("string", "Replacement", True))},
    {"name": "exec", "description": "Run a bash command in the project root. Exported variables "
     "(PATH too) stay set for later commands. If it is still running after a few minutes you "
     "get its output so far and a job id to wait for or stop.",
     "inputSchema": _schema(command=("string", "Command", True),
                            timeout_s=("integer", "Kill it after this many seconds", False),
                            background=("boolean", "Return at once with a job id", False))},
    {"name": "job", "description": "Wait for, look at, or stop a command that is still running.",
     "inputSchema": _schema(id=("integer", "Job id", True),
                            action=("string", "wait (default) or stop", False),
                            wait_s=("integer", "Longest wait; 0 only looks", False))},
    {"name": "submit_result", "description": "Finish the task and report the result.",
     "inputSchema": _schema(summary=("string", "What was done and how to verify it", True))},
]


REDACTION_MARK = "<redacted>"
MAX_EDIT_BYTES = 2_000_000
READ_LINES = 200
LIST_ENTRIES = 200
JOB_DIR = "/tmp/benchy-jobs"
ENV_FILE = "/tmp/benchy-env"
AT_LIMIT = 0.92  # share of the memory limit at which a command is reported as at it

# cgroup v2: working set (without reclaimable file cache), limit, OOM kills.
_MEMORY = (
    "cat /sys/fs/cgroup/memory.current /sys/fs/cgroup/memory.max 2>/dev/null; "
    "awk '/^inactive_file /{print $2}' /sys/fs/cgroup/memory.stat 2>/dev/null; "
    "awk '/^oom_kill /{print $2}' /sys/fs/cgroup/memory.events 2>/dev/null"
)


def clip(text: str, limit: int, saved: str = "") -> str:
    """Keep the start and the end of long output; errors show up at either."""
    if len(text) <= limit:
        return text
    head = limit // 4
    where = f"; all of it is in {saved}" if saved else ""
    return (f"{text[:head]}\n[... {len(text) - limit} characters left out{where} ...]\n"
            f"{text[-(limit - head):]}")


class SandboxTools:
    def __init__(self, sandbox: DockerSandbox, *, exec_timeout_s: int, max_output_bytes: int,
                 max_exec_timeout_s: int = 0, wait_s: int = 300):
        self.sandbox = sandbox
        self.root = sandbox.recipe.workdir.rstrip("/")
        self.exec_timeout_s = int(exec_timeout_s)
        self.max_exec_timeout_s = max(int(max_exec_timeout_s), self.exec_timeout_s)
        self.max_output_bytes = int(max_output_bytes)
        self.wait_s = int(wait_s)
        self.jobs: dict[int, dict[str, Any]] = {}
        self.events: list[str] = []  # memory and time trouble, for the final report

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

    def list(self, path: str = ".", offset: int = 0) -> str:
        target = shlex.quote(self.resolve(path))
        rc, text, size = self._capped(
            f"test -d {target} && find {target} -mindepth 1 -maxdepth 1 -name .git -prune -o "
            f"-mindepth 1 -maxdepth 1 -printf '%y\\t%s\\t%f\\n' | sort -t \"$(printf '\\t')\" -k3")
        if rc != 0:
            raise ToolError(f"not a directory: {path}")
        entries = []
        for line in text.splitlines():
            kind, _, rest = line.partition("\t")
            bytes_, _, name = rest.partition("\t")
            if kind == "d":
                entries.append(f"{name}/")
            elif bytes_.isdigit() and int(bytes_) >= 10_000:
                entries.append(f"{name} ({int(bytes_) // 1000}k)")
            else:
                entries.append(name)
        first = max(0, int(offset))
        shown = entries[first:first + LIST_ENTRIES]
        out = "  ".join(shown) or "(empty)"
        if first + len(shown) < len(entries):
            out += (f"\n[{len(entries)} entries; {first + 1}-{first + len(shown)} shown, "
                    f"continue with offset={first + len(shown)}]")
        return out

    def read(self, path: str, offset: int = 1, limit: int = 0) -> str:
        target = shlex.quote(self.resolve(path))
        first = max(1, int(offset))
        wanted = int(limit) if int(limit) > 0 else READ_LINES
        rc, text, size = self._capped(
            f"test -f {target} && tail -n +{first} -- {target} | head -n {wanted}")
        if rc != 0:
            is_dir = self._run(f"test -d {target}")[0] == 0
            raise ToolError(f"{path} is a directory; use list" if is_dir else
                            f"no such file: {path}; use list or search to find it")
        total = int(self._run(f"wc -l < {target}")[1].strip() or 0)
        if size > self.max_output_bytes:
            text = text[:text.rfind("\n") + 1] or text
        end = first - 1 + max(1, text.count("\n"))
        if end < total:
            text += f"\n[lines {first}-{end} of {total}; continue with offset={end + 1}]"
        elif first > 1:
            text += f"\n[lines from {first}; file has {total} lines]"
        return text

    def search(self, pattern: str, path: str = ".") -> str:
        target = shlex.quote(self.resolve(path))
        summary = (
            "awk -F: -v root=" + shlex.quote(self.root + "/") + " '"
            "{ sub(\"^\" root, \"\"); total++; if (++count[$1] <= 10 && shown < 80) "
            "{ print substr($0, 1, 200); shown++ } } "
            "END { n = 0; for (f in count) n++; if (total > shown) "
            "printf \"[%d matches in %d files, %d shown; narrow the pattern or search one path]\\n\", "
            "total, n, shown }'")
        rc, text, size = self._capped(
            f"timeout -s KILL {self.exec_timeout_s} grep -rnIE --exclude-dir=.git "
            f"-e {shlex.quote(str(pattern))} -- {target} | {summary}; exit ${{PIPESTATUS[0]}}"
        )
        if rc > 1:
            raise ToolError(clip(text, 2000) or f"search failed (exit {rc})")
        return clip(text, self.max_output_bytes) or "no matches"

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

    # -- commands -----------------------------------------------------------

    def memory(self) -> tuple[int, int, int]:
        """(MB in use, MB limit, processes killed for memory) of the sandbox."""
        values = self._run(_MEMORY)[1].split()
        if len(values) != 4 or not all(v.isdigit() for v in values):
            return 0, 0, 0
        current, limit, inactive, kills = (int(v) for v in values)
        return (current - inactive) >> 20, limit >> 20, kills

    def exec(self, command: str, timeout_s: int = 0,
             background: bool = False) -> tuple[str, bool]:
        """Return (text, timed_out). A timeout kills the command, not the sandbox."""
        self._no_mark(str(command))
        limit = min(int(timeout_s) or self.exec_timeout_s, self.max_exec_timeout_s)
        if sum(1 for job in self.jobs.values() if not job["done"]) >= 3:
            raise ToolError("three commands are still running; wait for or stop one first")
        job_id = len(self.jobs) + 1
        home = f"{JOB_DIR}/{job_id}"
        # Variables exported by one command are kept for the next.
        inner = (f". {ENV_FILE} 2>/dev/null; cd {shlex.quote(self.root)}; "
                 f"trap 'export -p > {ENV_FILE}' EXIT; eval \"$1\"")
        runner = (f"timeout -s KILL {limit} bash -c {shlex.quote(inner)} _ \"$1\" "
                  f">{home}/out 2>&1; echo $? >{home}/rc")
        _, _, kills = self.memory()
        code, out = self._run(
            f"mkdir -p {home} && {{ setsid bash -c {shlex.quote(runner)} _ "
            f"{shlex.quote(str(command))} </dev/null >/dev/null 2>&1 & echo $! >{home}/pid; }}")
        if code != 0:
            raise ToolError(f"cannot start the command: {out[-500:]}")
        self.jobs[job_id] = {"command": str(command)[:200], "started": time.monotonic(),
                             "limit": limit, "kills": kills, "peak": 0, "done": False}
        return self._wait(job_id, 0 if background else self.wait_s)

    def job(self, id: int, action: str = "wait", wait_s: Optional[int] = None) -> tuple[str, bool]:
        job_id = int(id)
        if job_id not in self.jobs:
            raise ToolError(f"no job {job_id}")
        if action == "stop":
            # Every process of the job's session, whatever group it moved to.
            self._run(
                f"sid=$(cat {JOB_DIR}/{job_id}/pid); for p in /proc/[0-9]*; do "
                "s=$(cat $p/stat 2>/dev/null) || continue; set -- ${s##*) }; "
                "[ \"$4\" = \"$sid\" ] && kill -9 ${p#/proc/} 2>/dev/null; done; "
                f"test -f {JOB_DIR}/{job_id}/rc || echo 137 >{JOB_DIR}/{job_id}/rc")
            return self._wait(job_id, 5, stopped=True)
        if action != "wait":
            raise ToolError("action: wait or stop")
        return self._wait(job_id, self.wait_s if wait_s is None else
                          max(0, min(int(wait_s), self.wait_s)))

    def stop_jobs(self) -> None:
        for job_id, job in list(self.jobs.items()):
            if not job["done"]:
                self.job(job_id, "stop")

    def _wait(self, job_id: int, wait_s: int, stopped: bool = False) -> tuple[str, bool]:
        job, home = self.jobs[job_id], f"{JOB_DIR}/{job_id}"
        deadline = time.monotonic() + wait_s
        pause = 0.2
        while True:
            # A runner that died without writing its status was killed.
            code, out = self._run(f"cat {home}/rc 2>/dev/null || "
                                  f"{{ sleep 0.1; test -d /proc/$(cat {home}/pid) || "
                                  f"cat {home}/rc 2>/dev/null || echo 137; }}")
            if code != 0:
                raise ToolError("the sandbox is gone")
            rc = out.strip()
            used, limit_mb, kills = self.memory()
            job["peak"] = max(job["peak"], used)
            if rc or time.monotonic() >= deadline:
                break
            time.sleep(min(pause, max(0.0, deadline - time.monotonic())))
            pause = min(pause * 2, 5.0)
        elapsed = int(time.monotonic() - job["started"])
        saved = f"{home}/out"
        size_text = self._run(f"stat -c %s {saved} 2>/dev/null || echo 0")[1].strip()
        size, half = int(size_text or 0), self.max_output_bytes
        read = (f"cat {saved}" if size <= half else
                f"head -c {half // 4} {saved}; printf '\\n[... {size - half} bytes left out; "
                f"all of it is in {saved} ...]\\n'; tail -c {half - half // 4} {saved}")
        encoded = self._run(f"{{ {read}; }} 2>/dev/null | base64 -w0")[1]
        output = base64.b64decode(encoded or "").decode("utf-8", errors="replace")

        notes = []
        killed = kills - job["kills"]
        peak = job["peak"]
        if killed > 0:
            notes.append(f"OUT OF MEMORY: {killed} process(es) were killed. This sandbox has "
                         f"{limit_mb} MB; the command reached about {peak} MB")
        elif limit_mb and peak >= AT_LIMIT * limit_mb:
            notes.append(f"AT THE MEMORY LIMIT: about {peak} of {limit_mb} MB. It is probably "
                         "thrashing; use less parallelism or a smaller heap")
        timed_out = bool(rc) and not stopped and rc in ("124", "137") and elapsed >= job["limit"] - 1
        if not rc:
            status = (f"job {job_id} still running after {elapsed}s of its {job['limit']}s limit; "
                      f"memory {used} of {limit_mb} MB. Use job to wait or stop")
        else:
            status = f"exit code {rc}"
            if stopped:
                status += f" (stopped after {elapsed}s)"
            elif timed_out:
                status += f" (killed; time limit is {job['limit']}s)"
            elif elapsed >= 30:
                status += f" (took {elapsed}s, peak memory {peak} of {limit_mb} MB)"
            job["done"] = True
        for note in notes + ([status] if timed_out else []):
            event = f"`{job['command'][:80]}`: {note}"
            if event not in self.events:
                self.events.append(event)
        return "\n".join([status, *(f"[{n}]" for n in notes), output]), timed_out
