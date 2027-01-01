from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from benchy.benchmarks import register_local_suite
from benchy.states import FailureClass
from benchy.suites import validate_manifest_file


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def versioned_suite(root: Path) -> Path:
    (root / "tasks").mkdir(parents=True)
    write_json(root / "tasks/a.json", {
        "task_id": "a", "instruction": "Write result.txt.",
        "environment": {"base_image": "python:3.12-slim", "files": {}},
        "verification": {"mode": "artifact", "copy_paths": ["result.txt"], "command": "true"},
        "resources": {"cpus": 1, "memory_mb": 512},
    })
    evidence = root / "broken.json"
    evidence.write_text('{"task_id":"b","status":"broken"}', encoding="utf-8")
    manifest = {
        "schema_version": 1, "name": "custom", "version": "1.0.0", "description": "Test suite",
        "counted": 1, "defaults": {"repo": "fixture://benchy", "harness": "fixture://demo-harness",
            "model": "fixture-model", "runtime": "process", "trials": 1, "concurrency": 1,
            "verify_repeats": 2},
        "tasks": ["tasks/a.json"], "health": {"a": {"status": "unmeasured"}},
        "excluded": [{"task_id": "b", "class": FailureClass.TASK_FLAKY.value,
                      "reason": "Fixture task is unstable", "evidence": {"path": "broken.json",
                      "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}}],
    }
    path = root / "suite.json"
    write_json(path, manifest)
    assert validate_manifest_file(path) == []
    return path


def catalog_ids(context):
    benchmarks = context.store.list_benchmarks()
    return ({b.benchmark_id for b in benchmarks},
            {v.benchmark_version_id for b in benchmarks for v in context.store.list_benchmark_versions(b.benchmark_id)})


@pytest.mark.parametrize("use_file", [False, True])
def test_invalid_versioned_denominator_and_exclusion_never_persist(context, tmp_path, use_file):
    path = versioned_suite(tmp_path / "suite")
    manifest = json.loads(path.read_text())
    manifest["counted"] = 2
    manifest["excluded"][0]["task_id"] = "a"
    manifest["excluded"][0]["evidence"]["sha256"] = "0" * 64
    write_json(path, manifest)
    before = catalog_ids(context)
    with pytest.raises(ValueError, match="invalid suite manifest") as exc:
        register_local_suite(context.store, context.project.project_id, path if use_file else path.parent)
    assert "counted is 2" in str(exc.value)
    assert "counted and cannot also be excluded" in str(exc.value)
    assert "sha256" in str(exc.value)
    assert catalog_ids(context) == before


@pytest.mark.parametrize("async_job", [False, True])
def test_guided_registration_refuses_invalid_versioned_manifest(api_client, context, tmp_path, async_job):
    path = versioned_suite(tmp_path / "suite")
    manifest = json.loads(path.read_text())
    manifest["counted"] = 0
    write_json(path, manifest)
    before = catalog_ids(context)
    response = api_client.post("/api/v1/benchmarks:register", json={
        "name": "invalid", "source": str(path.parent), "terminal_bench": False, "async_job": async_job,
    })
    if async_job:
        assert response.status_code == 202, response.text
        job = context.benchmark_jobs.wait(response.json()["job_id"], timeout_s=10)
        assert job["status"] == "failed", job
        assert "counted is 0" in job["error"]["message"]
    else:
        assert response.status_code == 422, response.text
        assert "counted is 0" in response.json()["detail"]
    assert catalog_ids(context) == before


def test_valid_versioned_and_unversioned_inputs_remain_supported(context, tmp_path):
    path = versioned_suite(tmp_path / "versioned")
    version = register_local_suite(context.store, context.project.project_id, path.parent)
    assert version.task_ids == ["a"]
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    task = json.loads((path.parent / "tasks/a.json").read_text())
    write_json(legacy / "a.json", task)
    assert register_local_suite(context.store, context.project.project_id, legacy).task_ids == ["a"]
    write_json(legacy / "suite.json", {"name": "legacy", "tasks": ["a.json"]})
    assert register_local_suite(context.store, context.project.project_id, legacy / "suite.json").task_ids == ["a"]


@pytest.mark.parametrize("schema_version", [2, "1", True, 1.0])
def test_unknown_or_noninteger_schema_is_rejected(context, tmp_path, schema_version):
    path = versioned_suite(tmp_path / "suite")
    manifest = json.loads(path.read_text())
    manifest["schema_version"] = schema_version
    write_json(path, manifest)
    before = catalog_ids(context)
    with pytest.raises(ValueError, match="schema_version"):
        register_local_suite(context.store, context.project.project_id, path)
    assert catalog_ids(context) == before
