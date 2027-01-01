"""Fetch, check and register a benchmark by name.

``prepare_benchmark("terminal-bench", ...)`` is the whole job for a setup flow:
download the pinned release, work out which tasks can run here, health-check
them without a model, and register the healthy ones as a labelled subset.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from benchy import benchmarks
from benchy.benchmark_sources.compat import (
    Host,
    TaskInfo,
    build_catalog,
    counts_by_class,
    fit_problem,
    starter_order,
    tasks_root,
)
from benchy.benchmark_sources.download import Progress, cache_root, install_release, notify
from benchy.benchmark_sources.errors import BenchmarkSourceError
from benchy.benchmark_sources.health import HealthRunner
from benchy.benchmark_sources.release import RELEASES, Release

__all__ = [
    "BenchmarkSourceError",
    "Fetched",
    "available_benchmarks",
    "fetch_benchmark",
    "prepare_benchmark",
]

DEFAULT_TASK_COUNT = 5


@dataclass
class Fetched:
    release: Release
    path: Path
    catalog: list[TaskInfo]

    def task_dir(self, task_id: str) -> Path:
        return tasks_root(self.path) / task_id


def available_benchmarks() -> list[str]:
    return sorted(RELEASES)


def resolve_release(name: str) -> Release:
    base, _, version = str(name or "").strip().lower().partition("@")
    release = RELEASES.get(base)
    if release is None or (version and version.lstrip("v") != release.version):
        known = ", ".join(f"{r.name}@{r.version}" for r in RELEASES.values())
        raise BenchmarkSourceError(f"unknown benchmark {name!r}; available: {known}")
    return release


def fetch_benchmark(
    name: str,
    *,
    cache_dir: str | Path | None = None,
    offline: bool = False,
    progress: Progress = None,
    release: Optional[Release] = None,
) -> Fetched:
    release = release or resolve_release(name)
    path = install_release(
        release, root=cache_root(cache_dir), progress=progress, offline=offline
    )
    catalog = build_catalog(path, expected=release.task_count, sizes_file=release.image_sizes)
    return Fetched(release=release, path=path, catalog=catalog)


def _exclusion(task_id: str, kind: str, reason: str, evidence: str) -> dict[str, str]:
    return {"task_id": task_id, "class": kind, "reason": reason, "evidence": evidence}


def prepare_benchmark(
    name: str,
    *,
    store: Any,
    project_id: str,
    task_ids: Optional[Sequence[str]] = None,
    count: int = DEFAULT_TASK_COUNT,
    check_health: bool = True,
    repeats: int = 3,
    recheck: bool = False,
    offline: bool = False,
    cache_dir: str | Path | None = None,
    progress: Progress = None,
    release: Optional[Release] = None,
    host: Optional[Host] = None,
) -> dict[str, Any]:
    """Register a runnable subset of a benchmark and account for every task.

    Without ``task_ids`` the starter set is chosen: candidates in
    ``starter_order`` until ``count`` of them are healthy. Explicit task ids are
    taken as given, and any that cannot run is an error rather than a silent
    substitution.
    """
    fetched = fetch_benchmark(
        name, cache_dir=cache_dir, offline=offline, progress=progress, release=release
    )
    release = fetched.release
    host = host or Host.detect()
    by_id = {task.task_id: task for task in fetched.catalog}
    home = cache_root(cache_dir) / "benchmarks" / release.key
    image_dir = home / "images"

    if task_ids:
        wanted = list(dict.fromkeys(task_ids))
        problems = []
        for task_id in wanted:
            task = by_id.get(task_id)
            if task is None:
                problems.append(f"{task_id}: not in {release.name} {release.version}")
            elif not task.supported:
                problems.append(f"{task_id}: {task.exclusions[0]['reason']}")
        if problems:
            raise BenchmarkSourceError("cannot run: " + "; ".join(problems))
        candidates = [by_id[task_id] for task_id in wanted]
        count = len(candidates)
    else:
        candidates = starter_order(fetched.catalog, host)

    selected: list[str] = []
    checked: dict[str, dict[str, Any]] = {}
    runner = HealthRunner(
        work_dir=home / "health",
        release_sha=release.sha256,
        image_dir=image_dir,
        repeats=repeats,
        recheck=recheck,
        progress=progress,
    )
    for task in candidates:
        if len(selected) >= count:
            break
        if check_health:
            record = runner.check(fetched.task_dir(task.task_id))
            checked[task.task_id] = record
            if record["status"] != "healthy":
                continue
        selected.append(task.task_id)

    unhealthy = [t for t, r in checked.items() if r["status"] != "healthy"]
    if task_ids and unhealthy:
        raise BenchmarkSourceError(
            "health check failed: "
            + "; ".join(f"{t}: {checked[t]['detail']}" for t in unhealthy)
        )
    if not selected:
        raise BenchmarkSourceError(
            f"no {release.name} task could be prepared on this machine"
            + (f"; unhealthy: {', '.join(unhealthy)}" if unhealthy else "")
        )

    excluded: list[dict[str, str]] = []
    for task in fetched.catalog:
        task_id = task.task_id
        if task_id in selected:
            continue
        if not task.supported:
            first = task.exclusions[0]
            excluded.append(_exclusion(task_id, first["class"], first["reason"], first["evidence"]))
        elif task_id in unhealthy:
            record = checked[task_id]
            excluded.append(
                _exclusion(task_id, "UNHEALTHY", record["detail"][:500], "model-free health check")
            )
        elif fit_problem(task, host):
            excluded.append(
                _exclusion(task_id, "EXCEEDS_THIS_MACHINE", fit_problem(task, host), "task.toml [environment]")
            )
        else:
            excluded.append(
                _exclusion(task_id, "NOT_SELECTED", "supported, not part of this subset", "selection rule")
            )

    label = (
        f"{release.name} {release.version} subset: {len(selected)} of "
        f"{release.task_count} tasks. Not an official Terminal-Bench score."
    )
    notify(progress, "register", f"registering {len(selected)} task(s)")
    version = benchmarks.register_terminal_bench(
        store,
        project_id,
        [fetched.task_dir(task_id) for task_id in selected],
        name=f"{release.name}-{release.version}-subset",
        version=release.version,
        image_dir=image_dir,
        description=label,
        provenance_extra={
            "official_score": False,
            "label": label,
            "release": {
                "version": release.version,
                "commit": release.commit,
                "sha256": release.sha256,
                "url": release.source_url,
                "license": release.license,
                "canary": release.canary,
            },
            "release_task_count": release.task_count,
            "excluded_tasks": excluded,
            "health_checked": check_health,
        },
        progress=progress,
    )
    if check_health:
        for task_id in selected:
            record = checked[task_id]
            store.save_task_health(
                version.benchmark_version_id, task_id, "healthy", record["detail"], record
            )
        store.set_benchmark_health(version.benchmark_version_id, "healthy")
    return {
        "benchmark_version_id": version.benchmark_version_id,
        "label": label,
        "official_score": False,
        "selected": selected,
        "shortfall": max(0, count - len(selected)),
        "excluded": excluded,
        "health": checked,
        "counts": counts_by_class(fetched.catalog, host),
    }
