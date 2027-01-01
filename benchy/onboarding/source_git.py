"""Validate repository URLs and materialize exact Git objects into private trees."""

from __future__ import annotations

import os
import re
import subprocess
import hashlib
from pathlib import Path
from urllib.parse import urlsplit

from benchy.errors import ValidationError


_SHA = re.compile(r"[0-9a-f]{40}\Z")


def validate_https_url(url: str) -> None:
    """Accept credential-free HTTPS URLs. Authentication belongs to Git helpers."""
    try:
        parts = urlsplit(url)
        valid = (
            url.startswith("https://")
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
            and "?" not in url
            and "#" not in url
            and "\\" not in url
            and not any(ord(c) <= 32 or ord(c) == 127 for c in url)
        )
        _ = parts.port  # Reject malformed ports as well.
    except ValueError:
        valid = False
    if not valid:
        # Never echo the supplied URL: it may contain a credential.
        raise ValidationError(
            "repository URL must be HTTPS without credentials, query, or fragment",
            fields={"repo_url": "invalid HTTPS URL"},
        )


def git_env() -> dict[str, str]:
    """Ignore inherited Git overrides while retaining host credential helpers."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    return env


def git_args(*args: str) -> list[str]:
    return [
        "git", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
        "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
        "-c", "http.followRedirects=false", *args,
    ]


def run_git(*args: str, cwd: Path | None = None, timeout: int = 120) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            git_args(*args), cwd=cwd, env=git_env(), capture_output=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValidationError("Git operation failed or timed out") from exc


def local_commit(path: Path, commit: str) -> str:
    root = run_git("rev-parse", "--show-toplevel", cwd=path)
    if root.returncode or Path(os.fsdecode(root.stdout.rstrip(b"\n"))).resolve() != path.resolve():
        raise ValidationError("local repository must be a Git checkout root")
    if commit and not _SHA.fullmatch(commit):
        raise ValidationError("local commit must be a full 40-character Git commit")
    result = run_git("rev-parse", "--verify", f"{commit or 'HEAD'}^{{commit}}", cwd=path)
    sha = result.stdout.decode("ascii", errors="replace").strip()
    if result.returncode or not _SHA.fullmatch(sha) or (commit and sha != commit):
        raise ValidationError("requested local commit was not found")
    return sha


def remote_commit(url: str, commit: str) -> str:
    validate_https_url(url)
    expanded = run_git("ls-remote", "--get-url", "--", url, cwd=Path("/"))
    if expanded.returncode or expanded.stdout.rstrip(b"\n") != url.encode():
        raise ValidationError("repository URL rewriting is not permitted")
    if commit and _SHA.fullmatch(commit):
        return commit
    if commit:
        ref = f"refs/heads/{commit}"
        if run_git("check-ref-format", ref).returncode:
            raise ValidationError("invalid repository branch", fields={"commit": "invalid branch"})
    else:
        ref = "HEAD"
    result = run_git("ls-remote", "--", url, ref, cwd=Path("/"))
    if result.returncode:
        raise ValidationError("could not reach repository", fields={"repo_url": "unreachable"})
    for line in result.stdout.splitlines():
        sha, _, name = line.partition(b"\t")
        value = sha.decode("ascii", errors="replace")
        if name == ref.encode() and _SHA.fullmatch(value):
            return value
    raise ValidationError("commit or branch not found", fields={"commit": "not found"})


def materialize_commit(repo: Path, commit: str, destination: Path) -> None:
    """Write only blobs from the pinned tree. Never run checkout filters or hooks.

    Symlinks and submodules are rejected because their contents cannot be
    represented safely as an ordinary self-contained source tree.
    """
    if not _SHA.fullmatch(commit):
        raise ValidationError("invalid Git commit")
    destination.mkdir(parents=True, exist_ok=False)
    try:
        proc = subprocess.Popen(
            git_args("cat-file", "--batch"), cwd=repo, env=git_env(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            def read_object(oid: str, kind: str, output=None) -> bytes:
                proc.stdin.write(oid.encode() + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[0] != oid.encode() or header[1] != kind.encode():
                    raise ValidationError("could not read Git object")
                size = int(header[2])
                digest = hashlib.sha1(f"{kind} {size}\0".encode())
                data = bytearray()
                while size:
                    chunk = proc.stdout.read(min(size, 1024 * 1024))
                    if not chunk:
                        raise ValidationError("incomplete Git object")
                    digest.update(chunk)
                    if output is None:
                        data.extend(chunk)
                    else:
                        output.write(chunk)
                    size -= len(chunk)
                if proc.stdout.read(1) != b"\n":
                    raise ValidationError("invalid Git object framing")
                if digest.hexdigest() != oid:
                    raise ValidationError("Git object hash mismatch")
                return bytes(data)

            first_line = read_object(commit, "commit").split(b"\n", 1)[0]
            tree = first_line.removeprefix(b"tree ").decode("ascii", errors="replace")
            if not first_line.startswith(b"tree ") or not _SHA.fullmatch(tree):
                raise ValidationError("invalid Git commit tree")
            pending = [(destination, tree)]
            while pending:
                directory, tree = pending.pop()
                raw = read_object(tree, "tree")
                offset = 0
                while offset < len(raw):
                    end = raw.find(b"\0", offset)
                    if end < 0 or end + 21 > len(raw):
                        raise ValidationError("invalid Git tree entry")
                    mode, sep, name = raw[offset:end].partition(b" ")
                    oid = raw[end + 1:end + 21].hex()
                    offset = end + 21
                    if (not sep or not name or name in {b".", b".."} or b"/" in name
                        or b"\\" in name or name.lower() == b".git"):
                        raise ValidationError("unsafe Git tree entry")
                    target = directory / os.fsdecode(name)
                    if mode == b"40000":
                        target.mkdir()
                        pending.append((target, oid))
                    elif mode in {b"100644", b"100755"}:
                        with target.open("xb") as out:
                            read_object(oid, "blob", out)
                        target.chmod(0o755 if mode == b"100755" else 0o644)
                    else:
                        raise ValidationError("Git tree contains an unsupported entry")
            proc.stdin.close()
            if proc.wait(timeout=120):
                raise ValidationError("could not read Git objects")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            if not proc.stdin.closed:
                proc.stdin.close()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ValidationError("could not materialize Git commit") from exc
