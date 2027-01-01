"""Copy source trees into execution contexts without staging credential paths.

Links are materialised only when their resolved targets remain in the selected
tree and pass the same path policy. No links are emitted into the destination.
"""

from __future__ import annotations

import fnmatch
import shutil
import stat
from pathlib import Path

_EXCLUDED_NAMES = frozenset({
    ".git", "__pycache__", ".venv", "venv", "node_modules", ".aws", ".ssh",
    ".docker", ".kube", ".gnupg", ".azure", ".gcloud", ".npmrc", ".pypirc",
    ".netrc", ".git-credentials", ".env",
})
_EXCLUDED_PATTERNS = (
    ".env*", "*.env", "*.pyc", "*.pem", "*.key", "*.p12", "*.pfx", "*.ppk",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*credential*", "*secret*",
)


def _excluded(path: Path) -> bool:
    return any(
        part.casefold() in _EXCLUDED_NAMES
        or any(fnmatch.fnmatchcase(part.casefold(), pattern) for pattern in _EXCLUDED_PATTERNS)
        for part in path.parts
    )


def copy_source_tree(source: Path, destination: Path, subdir: str = ".") -> None:
    """Copy a selected source directory to a new or empty destination.

    Excluded, dangling, cyclic, external and non-regular entries are omitted.
    Hard-linked files are omitted because their other names may be outside the
    tree. Metadata is retained for regular files, including executable bits.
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

    def visit(directory: Path, target: Path, ancestors: frozenset[Path]) -> None:
        for entry in sorted(directory.iterdir()):
            if _excluded(entry.relative_to(root)):
                continue
            try:
                resolved = entry.resolve(strict=True)
                if not resolved.is_relative_to(root) or _excluded(resolved.relative_to(root)):
                    continue
                info = resolved.stat()
            except (OSError, RuntimeError):
                continue
            output = target / entry.name
            if stat.S_ISDIR(info.st_mode):
                if resolved in ancestors:
                    continue
                output.mkdir()
                visit(resolved, output, ancestors | {resolved})
                shutil.copystat(resolved, output)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                shutil.copy2(resolved, output)

    visit(root, destination, frozenset({root}))
