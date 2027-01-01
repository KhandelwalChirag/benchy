"""Model-free health checks for release tasks, cached by digest.

Runs Benchy's own health gates (environment builds, the official solution
passes, doing nothing fails) in a scratch database, so checking a candidate
never touches the user's store. Docker is required: the official solutions are
third-party code and must never run on the host.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from pathlib import Path
from typing import Any, Optional

from benchy import benchmarks, verification
from benchy import health as health_gates
from benchy.benchmark_sources.download import Progress, notify, sha256_file, tree_digest
from benchy.benchmark_sources.errors import BenchmarkSourceError
from benchy.config import Settings
from benchy.execution.factory import GroupManager
from benchy.hashing import sha256_json
from benchy.kernel.tasks import terminal_bench
from benchy.store import Store

HEALTH_SCHEMA = 1


def cache_key(release_sha: str, task_dir: Path, repeats: int) -> str:
    """Changes when the release, the task, or the code that judges it changes."""
    code = [
        sha256_file(Path(module.__file__))
        for module in (terminal_bench, verification, health_gates, benchmarks)
    ]
    return sha256_json(
        {
            "schema": HEALTH_SCHEMA,
            "release": release_sha,
            "task": tree_digest(task_dir),
            "repeats": repeats,
            "code": code,
            "arch": platform.machine(),
        }
    )


def solution_hidden(image: str) -> tuple[bool, str]:
    """The agent's image must not already hold the solution or the tests."""
    proc = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", image, "-c",
         'for p in /solution /tests; do if [ -e "$p" ] && [ -n "$(ls -A "$p")" ]; then echo "$p"; fi; done'],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if proc.returncode != 0:
        return False, f"could not inspect the agent image: {proc.stderr.strip()[:300]}"
    found = proc.stdout.split()
    if found:
        return False, "agent image already contains " + ", ".join(found)
    return True, "no /solution or /tests content in the agent image"


class HealthRunner:
    def __init__(
        self,
        *,
        work_dir: Path,
        release_sha: str,
        image_dir: Path,
        repeats: int = 3,
        recheck: bool = False,
        progress: Progress = None,
    ):
        self.results = work_dir / "results"
        self.scratch = work_dir / "scratch"
        self.release_sha = release_sha
        self.image_dir = image_dir
        self.repeats = repeats
        self.recheck = recheck
        self.progress = progress

    def cached(self, task_dir: Path) -> Optional[dict[str, Any]]:
        path = self.results / f"{cache_key(self.release_sha, task_dir, self.repeats)}.json"
        if self.recheck or not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def check(self, task_dir: Path) -> dict[str, Any]:
        cached = self.cached(task_dir)
        if cached is not None:
            notify(self.progress, "health", f"{task_dir.name}: {cached['status']} (cached)")
            return {**cached, "cached": True}
        record = self._run(task_dir)
        # A sandbox that never came up says nothing lasting about the task.
        if record["checks"].get("reproducible_env", {}).get("status") == "pass":
            self.results.mkdir(parents=True, exist_ok=True)
            path = self.results / f"{cache_key(self.release_sha, task_dir, self.repeats)}.json"
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps(record), encoding="utf-8")
            os.replace(pending, path)
        return {**record, "cached": False}

    def _run(self, task_dir: Path) -> dict[str, Any]:
        settings = Settings.load(self.scratch)
        store = Store(settings)
        groups = GroupManager(settings, store)
        if groups.driver != "docker":
            raise BenchmarkSourceError(
                "Docker is required to health-check Terminal-Bench tasks: start Docker and retry"
            )
        name = task_dir.name
        notify(self.progress, "health", f"{name}: preparing images")
        try:
            version = benchmarks.register_terminal_bench(
                store,
                store.default_project().project_id,
                [task_dir],
                name=f"health-{name}",
                version="health",
                image_dir=self.image_dir,
            )
        except Exception as exc:  # noqa: BLE001 - image pull/build failure is a result
            return self._record(name, "broken", f"environment did not build: {exc}"[:2000], {})
        notify(self.progress, "health", f"{name}: running the health gates")
        task = version.tasks[0]
        result = health_gates.HealthService(
            settings=settings, store=store, groups=groups
        ).check_task(version, task, repeats=self.repeats)
        checks = result.checks
        hidden, detail = solution_hidden(str(task.environment["base_image"]))
        checks["solution_hidden"] = {"status": "pass" if hidden else "fail", "detail": detail}
        status = result.status if hidden else "broken"
        text = result.detail if hidden else f"{result.detail}; {detail}"
        return self._record(name, status, text, checks)

    def _record(
        self, task_id: str, status: str, detail: str, checks: dict[str, Any]
    ) -> dict[str, Any]:
        return {
            "task_id": task_id,
            "status": status,
            "detail": detail,
            "checks": checks,
            "repeats": self.repeats,
        }
