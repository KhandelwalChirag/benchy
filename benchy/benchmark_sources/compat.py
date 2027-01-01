"""Which tasks of a release Benchy can run, and why not.

Every task in the release is listed. Format support is decided by the loader;
whether a task fits this machine is reported separately because it depends on
the machine, not on the task.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional

from benchy.kernel.tasks.terminal_bench import load_terminal_bench, unsupported_features

# Memory left for the operating system, Docker and Benchy itself.
HOST_RESERVE_MB = 2048
_INSTALL = re.compile(r"pip3? install|uv (?:sync|pip install)|apt-get (?:update|install)|npm (?:ci|install)")


@dataclass
class TaskInfo:
    task_id: str
    category: str = ""
    cpus: int = 0
    memory_mb: int = 0
    storage_mb: int = 0
    gpus: int = 0
    agent_timeout_s: int = 0
    verifier_timeout_s: int = 0
    environment_image_bytes: Optional[int] = None
    verifier_image_bytes: Optional[int] = None
    exclusions: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def supported(self) -> bool:
        return not self.exclusions

    @property
    def image_bytes(self) -> Optional[int]:
        known = [self.environment_image_bytes, self.verifier_image_bytes]
        return None if None in known else sum(known)  # type: ignore[arg-type]

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "supported": self.supported}


@dataclass(frozen=True)
class Host:
    memory_mb: int
    cpus: int

    @classmethod
    def detect(cls) -> "Host":
        try:
            memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
        except (AttributeError, ValueError, OSError):
            memory = 0
        return cls(memory_mb=int(memory), cpus=os.cpu_count() or 1)


def fit_problem(task: TaskInfo, host: Host) -> str:
    """Why this machine cannot give the task its declared resources, or ""."""
    available = host.memory_mb - HOST_RESERVE_MB
    if host.memory_mb and task.memory_mb > available:
        return (
            f"declares {task.memory_mb} MB of memory; this machine has "
            f"{host.memory_mb} MB, {max(available, 0)} MB usable for one task"
        )
    if task.cpus > host.cpus:
        return f"declares {task.cpus} CPUs; this machine has {host.cpus}"
    return ""


def inspect_task(task_dir: Path, sizes: dict[str, Any]) -> TaskInfo:
    info = TaskInfo(task_id=task_dir.name)
    try:
        data = tomllib.loads((task_dir / "task.toml").read_text(encoding="utf-8"))
        env = data.get("environment") or {}
        info.category = str((data.get("metadata") or {}).get("category") or "")
        info.cpus = int(env.get("cpus") or 0)
        info.memory_mb = int(env.get("memory_mb") or 0)
        info.storage_mb = int(env.get("storage_mb") or 0)
        info.gpus = int(env.get("gpus") or 0)
        info.agent_timeout_s = int((data.get("agent") or {}).get("timeout_sec") or 0)
        info.verifier_timeout_s = int((data.get("verifier") or {}).get("timeout_sec") or 0)
        info.exclusions = unsupported_features(data, task_dir)
        if not info.exclusions:
            load_terminal_bench(task_dir)
        script = task_dir / "tests" / "test.sh"
        if script.is_file():
            code = "\n".join(
                line
                for line in script.read_text(encoding="utf-8", errors="replace").splitlines()
                if not line.lstrip().startswith("#")
            )
            if _INSTALL.search(code):
                info.notes.append(
                    "tests/test.sh installs packages; Benchy's verifier has no network"
                )
    except Exception as exc:  # noqa: BLE001 - a task that cannot load is listed, not dropped
        info.exclusions.append(
            {
                "class": "UNLOADABLE",
                "reason": f"{type(exc).__name__}: {exc}"[:500],
                "evidence": "loader error",
            }
        )
    size = sizes.get(task_dir.name) or {}
    info.environment_image_bytes = size.get("environment")
    info.verifier_image_bytes = size.get("verifier")
    return info


def tasks_root(content: Path) -> Path:
    return content / "tasks" if (content / "tasks").is_dir() else content


def image_sizes(filename: str) -> dict[str, Any]:
    if not filename:
        return {}
    path = Path(__file__).with_name(filename)
    return json.loads(path.read_text(encoding="utf-8"))["tasks"] if path.is_file() else {}


def build_catalog(content: Path, *, expected: int, sizes_file: str = "") -> list[TaskInfo]:
    sizes = image_sizes(sizes_file)
    catalog = [
        inspect_task(path, sizes)
        for path in sorted(tasks_root(content).iterdir())
        if path.is_dir()
    ]
    if len(catalog) != expected:
        raise ValueError(
            f"the release should hold {expected} tasks but {len(catalog)} were found"
        )
    return catalog


def starter_order(catalog: list[TaskInfo], host: Host) -> list[TaskInfo]:
    """Deterministic candidate order for a small starter set.

    Uses only format support, declared resources, image size and category.
    Nothing about how hard a model is expected to find a task. Smallest first
    (memory, CPUs, verifier time limit, compressed image size, name), taking
    one task per category before a category repeats.
    """
    fitting = [
        task
        for task in catalog
        if task.supported and not task.notes and not fit_problem(task, host)
    ]
    fitting.sort(
        key=lambda t: (
            t.memory_mb,
            t.cpus,
            t.verifier_timeout_s,
            t.image_bytes if t.image_bytes is not None else float("inf"),
            t.task_id,
        )
    )
    seen: dict[str, int] = {}
    ranked = []
    for position, task in enumerate(fitting):
        round_number = seen.get(task.category, 0)
        seen[task.category] = round_number + 1
        ranked.append((round_number, position, task))
    return [task for _, _, task in sorted(ranked, key=lambda item: item[:2])]


def counts_by_class(catalog: list[TaskInfo], host: Host) -> dict[str, int]:
    """One primary outcome per task, so the counts add up to the release size."""
    counts: dict[str, int] = {}
    for task in catalog:
        if task.exclusions:
            key = task.exclusions[0]["class"]
        elif fit_problem(task, host):
            key = "EXCEEDS_THIS_MACHINE"
        else:
            key = "SUPPORTED"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))
