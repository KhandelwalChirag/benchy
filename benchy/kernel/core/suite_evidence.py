"""Portable checks for upstream suite declarations in a bundle manifest."""

from __future__ import annotations

import re
from typing import Any

from benchy.states import FailureClass


def suite_coverage(benchmarks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for benchmark in benchmarks:
        upstream = (benchmark.get("provenance") or {}).get("upstream_suite")
        if upstream is None:
            continue
        excluded = upstream["excluded"]
        rows.append({"benchmark_version_id": benchmark["benchmark_version_id"],
                     "counted_tasks": upstream["counted"], "excluded_tasks": len(excluded),
                     "total_declared_tasks": upstream["counted"] + len(excluded),
                     "exclusions": excluded})
    return rows


def verify_suite_coverage(manifest: dict[str, Any]) -> list[str]:
    """Check declarations against the artifact inventory, whose bytes are hashed separately."""
    errors: list[str] = []
    try:
        benchmarks = manifest.get("benchmarks") or []
        expected = suite_coverage(benchmarks)
        recorded = (manifest.get("summary") or {}).get("upstream_suites") or []
        if recorded != expected:
            errors.append("upstream suite coverage does not match benchmark provenance")
        artifacts = manifest.get("artifacts") or []
        for suite in expected:
            bmv_id = suite["benchmark_version_id"]
            benchmark = next(b for b in benchmarks if b["benchmark_version_id"] == bmv_id)
            upstream = (benchmark.get("provenance") or {})["upstream_suite"]
            if upstream.get("schema_version") != 1:
                errors.append(f"unsupported upstream suite schema: {bmv_id}")
            if type(suite["counted_tasks"]) is not int or suite["counted_tasks"] != benchmark["task_count"]:
                errors.append(f"upstream counted task mismatch: {bmv_id}")
            counted = upstream.get("counted_task_ids")
            if (not isinstance(counted, list) or len(counted) != suite["counted_tasks"]
                    or any(not isinstance(task, str) or not task for task in counted)
                    or len(set(counted)) != len(counted)):
                errors.append(f"upstream counted task IDs are invalid: {bmv_id}")
                counted = []
            seen = set()
            for entry in suite["exclusions"]:
                task_id = entry.get("task_id")
                evidence = entry.get("evidence") or {}
                digest = evidence.get("sha256")
                if (not isinstance(task_id, str) or not task_id or task_id in seen or task_id in counted
                        or not isinstance(entry.get("reason"), str) or not entry["reason"].strip()
                        or not isinstance(entry.get("class"), str)
                        or entry["class"] not in {c.value for c in FailureClass if c is not FailureClass.NONE}
                        or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                        or type(evidence.get("size")) is not int or evidence["size"] < 0):
                    errors.append(f"invalid upstream exclusion: {bmv_id}/{task_id}")
                seen.add(task_id)
                if not any(a.get("kind") == "upstream-suite-evidence"
                           and a.get("name") == f"suite-evidence/{bmv_id}/{digest}.bin"
                           and a.get("sha256") == digest and a.get("size") == evidence.get("size")
                           for a in artifacts):
                    errors.append(f"upstream exclusion evidence missing: {bmv_id}/{task_id}")
    except (AttributeError, KeyError, TypeError, ValueError, StopIteration):
        errors.append("invalid upstream suite declaration")
    return errors
