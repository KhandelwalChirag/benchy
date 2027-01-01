"""Resumable, verified, atomic download and unpacking into a per-user cache."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from benchy.benchmark_sources.errors import BenchmarkSourceError
from benchy.filelock import exclusive_file_lock

Progress = Optional[Callable[[dict[str, Any]], None]]

CHUNK = 256 * 1024
SOCKET_TIMEOUT_S = 60
# A connection that stays open but barely delivers is reopened with a Range
# request. Observed with release downloads: silent for over half an hour.
STALL_WINDOW_S = 60
STALL_MIN_BYTES = 256 * 1024
MAX_FAILURES_WITHOUT_PROGRESS = 5


def cache_root(explicit: str | os.PathLike[str] | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    if os.environ.get("BENCHY_CACHE_DIR"):
        return Path(os.environ["BENCHY_CACHE_DIR"]).expanduser().resolve()
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base).expanduser().resolve() / "benchy"


def notify(progress: Progress, phase: str, message: str, **extra: Any) -> None:
    if progress is not None:
        progress({"phase": phase, "message": message, **extra})


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _transfer(url: str, part: Path, size: int, progress: Progress) -> None:
    """Append to ``part`` from where it stops. Raises on any interruption."""
    offset = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": "benchy"}
    if offset:
        headers["Range"] = f"bytes={offset}-"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=SOCKET_TIMEOUT_S) as response:
        # A server that ignores Range answers 200 with the whole file.
        mode = "ab" if offset and response.status == 206 else "wb"
        done = offset if mode == "ab" else 0
        window_start, window_bytes, last_report = time.monotonic(), 0, 0.0
        with part.open(mode) as handle:
            while True:
                block = response.read1(CHUNK)
                if not block:
                    break
                handle.write(block)
                done += len(block)
                window_bytes += len(block)
                if done > size:
                    raise ValueError("server sent more bytes than the pinned size")
                now = time.monotonic()
                if now - last_report >= 2 or done == size:
                    last_report = now
                    notify(
                        progress,
                        "download",
                        f"downloading {done / 1e6:.0f} of {size / 1e6:.0f} MB",
                        current=done,
                        total=size,
                    )
                if now - window_start >= STALL_WINDOW_S:
                    if window_bytes < STALL_MIN_BYTES:
                        raise TimeoutError("download stalled")
                    window_start, window_bytes = now, 0
    if done < size:
        raise ConnectionError(f"connection closed at {done} of {size} bytes")


def download_verified(
    url: str,
    dest: Path,
    *,
    sha256: str,
    size: int,
    progress: Progress = None,
    offline: bool = False,
    retry_delay_s: float = 2.0,
) -> Path:
    """Return ``dest`` holding exactly the pinned bytes, downloading if needed.

    Partial data is kept in ``<dest>.part`` and resumed. ``dest`` only ever
    appears through an atomic rename after the digest matched.
    """
    if dest.is_file():
        if dest.stat().st_size == size and sha256_file(dest) == sha256:
            return dest
        dest.unlink()
    if offline:
        raise BenchmarkSourceError(
            f"offline, and no verified copy of {url} is cached at {dest}"
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    failures = 0
    corrupted = 0
    while True:
        have = part.stat().st_size if part.exists() else 0
        if have >= size:
            if have == size and sha256_file(part) == sha256:
                os.replace(part, dest)
                return dest
            part.unlink()
            corrupted += 1
            if corrupted >= 2:
                raise BenchmarkSourceError(
                    f"checksum mismatch for {url}: expected sha256 {sha256}. "
                    "Nothing was installed."
                )
            notify(progress, "download", "checksum mismatch; downloading again")
            continue
        try:
            _transfer(url, part, size, progress)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            if isinstance(exc, ValueError):
                part.unlink(missing_ok=True)
            now_have = part.stat().st_size if part.exists() else 0
            failures = 0 if now_have > have else failures + 1
            if failures >= MAX_FAILURES_WITHOUT_PROGRESS or (
                isinstance(exc, ValueError) and failures >= 2
            ):
                raise BenchmarkSourceError(
                    f"download of {url} failed: {exc}. "
                    f"{now_have} bytes are kept and will be resumed next time."
                ) from exc
            notify(progress, "download", f"interrupted ({exc}); resuming")
            time.sleep(retry_delay_s)


def tree_digest(root: Path) -> str:
    """Digest of every path and file content below ``root``."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            digest.update(f"L {rel} {os.readlink(path)}\n".encode())
        elif path.is_file():
            digest.update(f"F {rel} {sha256_file(path)}\n".encode())
        else:
            digest.update(f"D {rel}\n".encode())
    return digest.hexdigest()


def _safe_extract(archive: Path, target: Path) -> None:
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        for member in members:
            name = Path(member.name)
            if name.is_absolute() or ".." in name.parts:
                raise BenchmarkSourceError(f"unsafe path in archive: {member.name!r}")
            if not (member.isfile() or member.isdir()):
                raise BenchmarkSourceError(
                    f"archive member is not a plain file or directory: {member.name!r}"
                )
        for member in members:
            path = target / member.name
            if member.isdir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            source = tar.extractfile(member)
            assert source is not None
            with source, path.open("wb") as handle:
                shutil.copyfileobj(source, handle)
            path.chmod(0o755 if member.mode & 0o100 else 0o644)


def install_release(
    release: Any,
    *,
    root: Path,
    progress: Progress = None,
    offline: bool = False,
    retry_delay_s: float = 2.0,
) -> Path:
    """Fetch and unpack a pinned release; return the unpacked directory.

    A cached tree is re-hashed before reuse. A tree that no longer matches is
    rebuilt from the verified archive rather than trusted.
    """
    home = root / "benchmarks" / release.key
    tree = home / "content"
    marker = home / "complete.json"
    archive = home / "release.tar.gz"
    home.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(home / "install.lock", timeout_s=4 * 3600):
        if marker.is_file() and tree.is_dir():
            notify(progress, "verify", "verifying the cached release")
            recorded = json.loads(marker.read_text(encoding="utf-8"))
            if recorded.get("sha256") == release.sha256 and recorded.get(
                "tree_digest"
            ) == tree_digest(tree):
                return tree
            notify(progress, "verify", "cached files changed; unpacking again")
        marker.unlink(missing_ok=True)
        needed = release.size * 3
        if not archive.is_file() and shutil.disk_usage(home).free < needed:
            raise BenchmarkSourceError(
                f"not enough disk space in {home}: about {needed / 1e9:.1f} GB is needed"
            )
        download_verified(
            release.url,
            archive,
            sha256=release.sha256,
            size=release.size,
            progress=progress,
            offline=offline,
            retry_delay_s=retry_delay_s,
        )
        notify(progress, "unpack", "unpacking")
        staging = home / "content.tmp"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir()
        try:
            _safe_extract(archive, staging)
            digest = tree_digest(staging)
            shutil.rmtree(tree, ignore_errors=True)
            os.replace(staging, tree)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        pending = marker.with_suffix(".tmp")
        pending.write_text(
            json.dumps({"sha256": release.sha256, "tree_digest": digest}), encoding="utf-8"
        )
        os.replace(pending, marker)
    return tree
