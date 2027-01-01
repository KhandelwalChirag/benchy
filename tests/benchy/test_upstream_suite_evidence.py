from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from benchy.benchmarks import register_local_suite
from benchy.hashing import sha256_json
from benchy.kernel.core.evidence import verify_bundle as verify_portable_bundle
from benchy.report import build_summary
from benchy.states import FailureClass, RunStatus
from benchy.suites import load_suite, validate_manifest_file


def make_suite(root: Path) -> Path:
    (root / "tasks").mkdir(parents=True)
    original = load_suite("local-12")
    shutil.copyfile(original.directory / "tasks/range-sum.json", root / "tasks/range-sum.json")
    evidence = b'{"task_id":"unstable-task","status":"broken","observations":3}\n'
    (root / "health.json").write_bytes(evidence)
    manifest = {"schema_version": 1, "name": "custom", "version": "1.0.0",
                "description": "A local suite with an upstream exclusion", "counted": 1,
                "defaults": original.manifest["defaults"], "tasks": ["tasks/range-sum.json"],
                "health": {"range-sum": {"status": "unmeasured"}},
                "excluded": [{"task_id": "unstable-task", "class": FailureClass.TASK_FLAKY.value,
                    "reason": "Upstream verifier disagreed", "evidence": {"path": "health.json",
                    "sha256": hashlib.sha256(evidence).hexdigest()}}]}
    path = root / "suite.json"
    path.write_text(json.dumps(manifest))
    assert validate_manifest_file(path) == []
    return path


def test_upstream_exclusion_survives_run_and_offline_verification(context, frozen_harness, tmp_path, api_client):
    path = make_suite(tmp_path / "suite")
    original = (path.parent / "health.json").read_bytes()
    version = register_local_suite(context.store, context.project.project_id, path.parent)
    assert version.provenance["upstream_suite"]["excluded"][0]["task_id"] == "unstable-task"
    # Subsequent edits to the user directory cannot alter the registered evidence.
    (path.parent / "health.json").write_text("changed after registration")
    run = context.runs.create(project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id, benchmark_version_id=version.benchmark_version_id,
        arms=[{"benchmark_version_id": version.benchmark_version_id, "model_ids": ["fixture-model"]}],
        task_ids=["range-sum"], trials_per_task=1, verification={"repeats": 2})
    context.runs.plan(run.run_id)
    context.runs.start(run.run_id)
    context.worker.drain(timeout_s=90)
    run = context.store.get_run(run.run_id)
    assert run.status is RunStatus.COMPLETED
    summary = build_summary(context.store, context.settings, run)
    assert summary["denominator"]["attempted"] == summary["denominator"]["scored"] == 1
    assert summary["denominator"]["excluded"] == 0
    coverage = summary["upstream_suites"][0]
    assert (coverage["counted_tasks"], coverage["excluded_tasks"], coverage["total_declared_tasks"]) == (1, 1, 2)
    assert coverage["exclusions"][0]["reason"] == "Upstream verifier disagreed"
    bundle = Path(run.recovery["bundle"]["path"])
    assert context.evidence.verify_bundle(bundle).ok
    assert verify_portable_bundle(bundle)[0]
    digest = hashlib.sha256(original).hexdigest()
    assert (bundle / "artifacts" / digest).read_bytes() == original
    assert "Upstream suite" in (bundle / "report.md").read_text()
    detail = api_client.get(f"/api/v1/runs/{run.run_id}").json()
    assert detail["summary"]["upstream_suites"] == [coverage]
    assert detail["totals"]["scored"] == 1 and detail["totals"]["excluded"] == 0
    response = api_client.get(f"/api/v1/runs/{run.run_id}/evidence/{digest}")
    assert response.status_code == 200 and response.content == original

    altered = tmp_path / "altered-bundle"
    shutil.copytree(bundle, altered)
    (altered / "artifacts" / digest).write_bytes(b"tampered")
    assert not context.evidence.verify_bundle(altered).ok
    assert not verify_portable_bundle(altered)[0]

    # A recomputed manifest digest cannot conceal missing upstream coverage.
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["summary"]["upstream_suites"] = []
    manifest.pop("digest")
    manifest["digest"] = sha256_json(manifest)
    (altered / "manifest.json").write_text(json.dumps(manifest))
    assert any("coverage" in error for error in verify_portable_bundle(altered)[1])

    (altered / "artifacts" / digest).write_bytes(original)
    from benchy.kernel.core.suite_evidence import suite_coverage

    manifest["benchmarks"][0]["provenance"]["upstream_suite"]["excluded"][0]["class"] = "INVENTED"
    manifest["summary"]["upstream_suites"] = suite_coverage(manifest["benchmarks"])
    manifest.pop("digest")
    manifest["digest"] = sha256_json(manifest)
    (altered / "manifest.json").write_text(json.dumps(manifest))
    assert any("invalid upstream exclusion" in error for error in verify_portable_bundle(altered)[1])


def test_upstream_evidence_rejects_credentials_and_changed_versions(context, tmp_path, monkeypatch):
    path = make_suite(tmp_path / "suite")
    version = register_local_suite(context.store, context.project.project_id, path.parent)
    assert register_local_suite(context.store, context.project.project_id, path.parent).digest == version.digest
    manifest = json.loads(path.read_text())
    secret = "synthetic-private-credential-value"
    monkeypatch.setenv("TEST_API_KEY", secret)
    evidence = secret.encode()
    (path.parent / "health.json").write_bytes(evidence)
    manifest["excluded"][0]["evidence"]["sha256"] = hashlib.sha256(evidence).hexdigest()
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="credential"):
        register_local_suite(context.store, context.project.project_id, path.parent)
    evidence = b"updated upstream evidence"
    (path.parent / "health.json").write_bytes(evidence)
    manifest["excluded"][0]["evidence"]["sha256"] = hashlib.sha256(evidence).hexdigest()
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="different content"):
        register_local_suite(context.store, context.project.project_id, path.parent)
    assert context.store.get_benchmark_version(version.benchmark_version_id).digest == version.digest
    manifest.pop("schema_version")
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="different content"):
        register_local_suite(context.store, context.project.project_id, path.parent)
    assert context.store.get_benchmark_version(version.benchmark_version_id).digest == version.digest
