"""The pristine tree of a prepared checkout: the files of its pinned commit.

Content is read from the checkout, so submodules and downloaded LFS files are
included, and every file is verified against the commit. ``.git`` directories
and secret-named files are left out. The tree is carried as a tar stream and
never unpacked on the host.
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from benchy.agent_setup.containers import docker
from benchy.domain import SourceRepo
from benchy.hashing import hash_tree, sha256_json

# Same names the engine's ``write_harness`` keeps out of a sandbox.
SECRET_NAMES = (".git", ".env", ".env.*", "*.pem", "*.key", "id_rsa*", ".aws", ".ssh")
_LFS_HEAD = b"version https://git-lfs.github.com/spec/v1"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Tree:
    tar: bytes
    hashes: dict[str, str] = field(default_factory=dict)  # path -> sha256 or "->target"
    files: dict[str, bytes] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def checkout_tree_hash(directory: str | Path) -> str:
    """Same value as ``repo_access.source_tree_hash``."""
    tree = hash_tree(directory)
    try:
        manifest = json.loads(
            (Path(directory) / ".git" / "benchy_source.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}
    submodules = manifest.get("submodules")
    return sha256_json({"tree": tree, "submodules": submodules}) if submodules else tree


def git(directory: str | Path, *args: str) -> bytes:
    """git on a checkout, without the user's configuration or credential helpers."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(
        ["git", "-c", "safe.directory=*", "-c", "core.fsmonitor=false", "-C", str(directory), *args],
        capture_output=True, timeout=600, check=False, env=env)
    if proc.returncode != 0:
        raise ValueError(f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace')[-500:]}")
    return proc.stdout


def _blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _matches(repo: Path, name: str, data: bytes, blob: str) -> bool:
    if _blob_id(data) == blob:
        return True
    committed = git(repo, "cat-file", "blob", blob)
    if committed.startswith(_LFS_HEAD):  # a downloaded LFS file
        return f"oid sha256:{_digest(data)}".encode() in committed
    # Line-ending attributes: what git would store for this working file.
    return git(repo, "hash-object", f"--path={name}", "--", name).decode().strip() == blob


def _walk(repo: Path, root: Path, prefix: str, commit: str,
          notes: list[str]) -> Iterator[tuple[str, str, bytes]]:
    """``(path, git mode, content or link target)`` for every file of the commit."""
    if git(repo, "rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError(f"the checkout {prefix or '.'} is not at its pinned commit {commit}")
    for entry in git(repo, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if not entry:
            continue
        meta, _, raw = entry.partition(b"\t")
        mode, _, blob = meta.decode().split()
        name = raw.decode("utf-8", "surrogateescape")
        path = repo / name
        parts = name.split("/")
        if any(fnmatch.fnmatch(part, p) for part in parts for p in SECRET_NAMES):
            notes.append(f"left out (secret-named): {prefix}{name}")
            continue
        if not os.path.realpath(path.parent).startswith(os.path.realpath(root)):
            raise ValueError(f"the checkout was modified: {prefix}{name} leads outside it")
        if mode == "160000":
            if (path / ".git").exists():
                yield from _walk(path, root, f"{prefix}{name}/", blob, notes)
            else:
                notes.append(f"submodule not fetched: {prefix}{name}")
            continue
        if mode == "120000":
            data = os.readlink(path).encode("utf-8", "surrogateescape") if path.is_symlink() else b""
            ok = _blob_id(data) == blob
        else:
            ok = path.is_file() and not path.is_symlink()
            data = path.read_bytes() if ok else b""
            ok = ok and _matches(repo, name, data, blob)
        if not ok:
            raise ValueError(f"the checkout differs from the commit: {prefix}{name}")
        if data.startswith(_LFS_HEAD):
            notes.append(f"Git LFS file not downloaded (pointer only): {prefix}{name}")
        yield prefix + name, mode, data


def pristine(source: SourceRepo, subdir: str = ".") -> Tree:
    if not re.fullmatch(r"[0-9a-f]{40}", source.commit or ""):
        raise ValueError("the source needs a resolved 40-hex commit")
    root = Path(source.local_path)
    if source.tree_hash and checkout_tree_hash(root) != source.tree_hash:
        raise ValueError("the checkout changed since it was prepared (tree hash differs)")
    want = "" if subdir in ("", ".") else subdir.strip("/") + "/"
    out = io.BytesIO()
    tree = Tree(b"")
    with tarfile.open(fileobj=out, mode="w") as dst:
        for name, mode, data in _walk(root, root, "", source.commit, tree.notes):
            if not name.startswith(want):
                continue
            member = tarfile.TarInfo(name[len(want):])
            if mode == "120000":
                member.type = tarfile.SYMTYPE
                member.linkname = data.decode("utf-8", "surrogateescape")
                tree.hashes[member.name] = f"->{member.linkname}"
                dst.addfile(member)
            else:
                member.mode = 0o755 if mode == "100755" else 0o644
                member.size = len(data)
                tree.hashes[member.name] = _digest(data)
                tree.files[member.name] = data
                dst.addfile(member, io.BytesIO(data))
    if not tree.hashes:
        raise ValueError(f"no files under {subdir!r} at the commit")
    tree.tar = out.getvalue()
    return tree


def copy_in(container_id: str, destination: str, tree: Tree) -> None:
    mkdir = docker("exec", "-u", "0", container_id, "mkdir", "-p", destination)
    copied = docker("cp", "-", f"{container_id}:{destination}", input=tree.tar)
    if mkdir.returncode or copied.returncode:
        raise RuntimeError(f"cannot copy the source in: {copied.stderr.decode('utf-8', 'replace')[-500:]}")


def read_tree(container_id: str, path: str, exclude: Iterable[str] = ()) -> dict[str, str]:
    """Hashes of a directory as Docker reports it, not as tools inside the container do."""
    skip = set(exclude)
    proc = subprocess.Popen(["docker", "cp", f"{container_id}:{path}", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    hashes: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as stream:
            for member in stream:
                name = member.name.split("/", 1)[1] if "/" in member.name else ""
                if not name or skip.intersection(name.split("/")):
                    continue
                if member.isfile():
                    hashes[name] = _digest(stream.extractfile(member).read())
                elif member.issym():
                    hashes[name] = f"->{member.linkname}"
                elif member.islnk():
                    target = member.linkname.split("/", 1)[-1]
                    hashes[name] = hashes.get(target, "?")
    finally:
        proc.stdout.close()
        if proc.wait(timeout=600) != 0:
            raise RuntimeError(f"cannot read {path} back from the container")
    return hashes


def changed(tree: Tree, current: dict[str, str]) -> list[str]:
    """Tracked files that were modified or removed."""
    return sorted(name for name, digest in tree.hashes.items() if current.get(name) != digest)
