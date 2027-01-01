"""Copy source trees into execution contexts without staging credential paths.

Names mentioning secrets or credentials are ambiguous: source code (``secrets.py``,
a ``secret_manager/`` package) is kept unless it holds a literal credential, and
every other file under such a name is treated as a credential store.

Links are materialised only when their resolved targets remain in the selected
tree and pass the same path policy. No links are emitted into the destination.
"""

from __future__ import annotations

import fnmatch
import logging
import re
import shutil
import stat
from pathlib import Path

_EXCLUDED_NAMES = frozenset({
    ".git", "__pycache__", ".venv", "venv", "node_modules", ".aws", ".ssh",
    ".docker", ".kube", ".gnupg", ".azure", ".gcloud", ".npmrc", ".pypirc",
    ".netrc", ".git-credentials", ".env", ".secrets", ".credentials",
})
_EXCLUDED_PATTERNS = (
    ".env*", "*.env", "*.pyc", "*.pem", "*.key", "*.p12", "*.pfx", "*.ppk",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
)
_SECRET_NAME_PATTERNS = ("*credential*", "*secret*")
# Shell scripts are deliberately absent: they are a common place to export keys.
_CODE_SUFFIXES = frozenset({
    ".c", ".cc", ".cjs", ".clj", ".cpp", ".cs", ".dart", ".erl", ".ex", ".exs",
    ".go", ".h", ".hpp", ".java", ".js", ".jsx", ".kt", ".lua", ".m", ".mjs",
    ".php", ".py", ".pyi", ".rb", ".rs", ".scala", ".svelte", ".swift", ".ts",
    ".tsx", ".vue",
})
_LITERAL_CREDENTIAL = re.compile(
    rb"\bsk-[A-Za-z0-9_-]{16,}|\b(?:ghp|gho)_[A-Za-z0-9]{16,}|\bgithub_pat_\w{20,}"
    rb"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bAIza[0-9A-Za-z_-]{35}|\bxox[baprs]-[A-Za-z0-9-]{10,}"
    rb"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    # A quoted value mixing letters and digits assigned to a credential name.
    rb"|(?i:password|passwd|secret|api_?key|access_?key|token)\w*[\"']?\s*[:=]\s*[\"']"
    rb"(?![^\"'\s]*://)(?=[^\"'\s]*[A-Za-z])(?=[^\"'\s]*[0-9])[^\"'\s{}$]{8,}[\"']"
)
# Omissions nobody needs reported.
_NOISE = frozenset({"__pycache__", ".git", "node_modules"})
_log = logging.getLogger(__name__)


def _excluded(path: Path) -> bool:
    return any(
        part.casefold() in _EXCLUDED_NAMES
        or any(fnmatch.fnmatchcase(part.casefold(), pattern) for pattern in _EXCLUDED_PATTERNS)
        for part in path.parts
    )


def _secret_named(path: Path) -> bool:
    return any(
        fnmatch.fnmatchcase(part.casefold(), pattern)
        for part in path.parts
        for pattern in _SECRET_NAME_PATTERNS
    )


def _is_credential_file(names: tuple[Path, Path], resolved: Path) -> bool:
    """Whether a file with a secret-like name must stay out of the sandbox."""
    flagged = [name for name in names if _secret_named(name)]
    if not flagged:
        return False
    if any(name.suffix.casefold() not in _CODE_SUFFIXES for name in flagged):
        return True
    return _LITERAL_CREDENTIAL.search(resolved.read_bytes()) is not None


def copy_source_tree(source: Path, destination: Path, subdir: str = ".") -> list[str]:
    """Copy a selected source directory to a new or empty destination.

    Excluded, dangling, cyclic, external and non-regular entries are omitted.
    Hard-linked files are omitted because their other names may be outside the
    tree. Metadata is retained for regular files, including executable bits.
    Returns the omitted paths, relative to the selected directory (names only).
    """
    source = Path(source).resolve(strict=True)
    relative = Path(subdir or ".")
    if relative.is_absolute() or ".." in relative.parts or _excluded(relative):
        raise ValueError("source subdirectory must be an allowed relative path")
    root = (source / relative).resolve(strict=True)
    if not root.is_relative_to(source) or _excluded(root.relative_to(source)) or not root.is_dir():
        raise ValueError("source subdirectory must be an allowed directory inside the source")
    destination = Path(destination)
    dest_resolved = destination.resolve()
    if dest_resolved.is_relative_to(root) or root.is_relative_to(dest_resolved):
        raise ValueError("source and destination must be separate trees")
    if destination.is_symlink() or (destination.exists() and any(destination.iterdir())):
        raise ValueError("destination must be a new or empty directory")
    destination.mkdir(parents=True, exist_ok=True)
    omitted: list[str] = []

    def omit(entry: Path) -> None:
        if entry.name not in _NOISE and entry.suffix != ".pyc":
            omitted.append(entry.relative_to(root).as_posix())

    def visit(directory: Path, target: Path, ancestors: frozenset[Path]) -> None:
        for entry in sorted(directory.iterdir()):
            if _excluded(entry.relative_to(root)):
                omit(entry)
                continue
            try:
                resolved = entry.resolve(strict=True)
                if not resolved.is_relative_to(root) or _excluded(resolved.relative_to(root)):
                    omit(entry)
                    continue
                info = resolved.stat()
            except (OSError, RuntimeError):
                omit(entry)
                continue
            output = target / entry.name
            # Relative to the source, so a selected subdir keeps its own name.
            names = (entry.relative_to(source), resolved.relative_to(source))
            if stat.S_ISDIR(info.st_mode):
                if resolved in ancestors:
                    continue
                output.mkdir()
                visit(resolved, output, ancestors | {resolved})
                if any(map(_secret_named, names)) and not any(output.iterdir()):
                    output.rmdir()
                else:
                    shutil.copystat(resolved, output)
            elif (
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and not _is_credential_file(names, resolved)
            ):
                shutil.copy2(resolved, output)
            else:
                omit(entry)

    visit(root, destination, frozenset({root}))
    if omitted:
        _log.warning("source staging omitted: %s", ", ".join(omitted))
    return omitted
