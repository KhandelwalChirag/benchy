from copy import deepcopy

import pytest

from benchy.onboarding.agent import OnboardingAgent
from benchy.onboarding.scanner import Inventory, propose_manifest


def _inventory(tmp_path):
    return Inventory(
        root=str(tmp_path),
        language="Python",
        ecosystems=["python"],
        harness_family="generic",
        version="1.2.3",
        scripts={"example": "example.cli:main"},
        cli_candidates=[{
            "script": "example", "target": "example.cli:main", "source": "example/cli.py",
            "flags": ["--once", "--workspace"], "env": {},
        }],
    )


def _gates(**failures):
    names = (
        "clone", "resources_declared", "install", "build_reproducible", "headless_boot",
        "one_task", "gateway_transcript", "clean_exit", "no_task_mutation",
    )
    return {
        "passed": not failures,
        "verdict": "fail" if failures else "pass",
        "checks": [
            {"gate_id": name, "required": True, "status": "fail" if name in failures else "pass",
             "detail": failures.get(name, "passed")}
            for name in names
        ],
        "logs": failures,
    }


@pytest.mark.parametrize("fallback", [False, True])
def test_repair_runs_full_gates_once_and_preserves_original(tmp_path, fallback):
    inventory = _inventory(tmp_path)
    source = {"repo_url": "https://example.org/repo", "commit": "a" * 40}
    baseline = propose_manifest(inventory, source)
    original = deepcopy(baseline)
    calls = []

    def run(manifest):
        calls.append(deepcopy(manifest))
        if len(calls) == 1:
            return _gates(one_task="artifact: response.txt exists=False content_matches=False")
        return _gates()

    agent = OnboardingAgent(inventory=inventory, source=source, gate_runner=run)
    result = agent._deterministic_outcome(baseline, fallback_reason="unavailable" if fallback else "")
    assert baseline == original
    assert len(calls) == 2
    assert calls[0] == original["manifest"]
    assert "--workspace {workdir}" in calls[1]["entrypoint"]["command_template"]
    assert calls[1]["manifest_id"] != calls[0]["manifest_id"]
    assert result.proposal.payload["manifest"] == calls[1]
    assert result.gate_outcome["passed"]
    assert [a["passed"] for a in result.report["gate_attempts"]] == [False, True]
    assert result.report["deterministic_repairs"][0]["before_manifest_id"] == calls[0]["manifest_id"]
    assert result.report["comparison"]["fallback_used"] is fallback


@pytest.mark.parametrize("failure", [
    {},
    {"install": "No module named dependency"},
    {"no_task_mutation": "tree changed", "one_task": "artifact: response.txt exists=False"},
    {"one_task": "model request returned 401", "gateway_transcript": "1 model call(s)"},
])
def test_no_repair_on_success_or_unrelated_failure(tmp_path, failure):
    inventory = _inventory(tmp_path)
    source = {"repo_url": "https://example.org/repo", "commit": "a" * 40}
    calls = []

    def run(manifest):
        calls.append(manifest)
        return _gates(**failure)

    agent = OnboardingAgent(inventory=inventory, source=source, gate_runner=run)
    result = agent._deterministic_outcome(propose_manifest(inventory, source))
    assert len(calls) == 1
    assert result.report["deterministic_repairs"] == []


def test_failed_repair_stops_after_second_gate_run(tmp_path):
    inventory = _inventory(tmp_path)
    source = {"repo_url": "https://example.org/repo", "commit": "a" * 40}
    calls = []

    def run(manifest):
        calls.append(manifest)
        return _gates(one_task="artifact: response.txt exists=False content_matches=False")

    agent = OnboardingAgent(inventory=inventory, source=source, gate_runner=run)
    result = agent._deterministic_outcome(propose_manifest(inventory, source))
    assert len(calls) == 2
    assert not result.gate_outcome["passed"]
    assert result.report["status"] == "gates_failed"
    assert result.report["deterministic_repairs"][0]["failing_after"]
