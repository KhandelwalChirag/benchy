import json
from pathlib import Path
import runpy
import subprocess

import pytest


ACTION = Path(__file__).resolve().parents[2] / ".github" / "actions" / "benchy"


@pytest.mark.parametrize(("failure", "expected"), [
    (None, 0), ("score", 1), ("excluded", 1), ("cost", 1), ("unknown", 1),
    ("verification", 1), ("missing_bundle", 1), ("unsettled_cost", 1),
])
def test_composite_action_runs_selected_configuration_and_requires_evidence(
    tmp_path, monkeypatch, failure, expected,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BENCHY_REPO", "https://example.invalid/harness")
    monkeypatch.setenv("BENCHY_MODEL", "mep_custom::custom-model")
    monkeypatch.setenv("BENCHY_BENCHMARK", "bmkv_custom")
    monkeypatch.setenv("BENCHY_MAX_USD", "0.20")
    monkeypatch.setenv("BENCHY_FAIL_ON_EXCLUDED", "true")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "github-output"))
    report_path = tmp_path / "runner" / "benchy-handoff.json"
    report_path.parent.mkdir()
    monkeypatch.setenv("BENCHY_HANDOFF_REPORT", str(report_path))
    existing_report = tmp_path / "benchy-handoff.json"
    existing_report.write_text("existing report", encoding="utf-8")
    bundle = tmp_path / "state" / "runs" / "run_test" / "bundle"
    if failure != "missing_bundle":
        bundle.mkdir(parents=True)
        (bundle / "manifest.json").write_text("{}", encoding="utf-8")
    payload = {
        "run": {"run_id": "run_test", "status": "COMPLETED", "recovery": {"bundle": {"path": str(bundle)}}},
        "verify": "FAIL" if failure == "verification" else "OK",
        "verification": {"ok": failure != "verification"},
        "report": {"json": {
            "denominator": {"passed": 1, "failed": int(failure == "score"), "excluded": int(failure == "excluded")},
            "cost": {"total_usd": 0.21 if failure == "cost" else 0.1,
                     "cost_status": "UNKNOWN" if failure == "unknown" else "KNOWN"},
        }},
    }
    if failure == "unsettled_cost":
        payload["report"]["json"]["cost"]["total_cost_status"] = "UNKNOWN"

    def handoff(command, *, stdout, check):
        assert command[1:] == [
            "-I", "-m", "benchy", "handoff", "evaluate", "--json", "--repo", "https://example.invalid/harness",
            "--model", "mep_custom::custom-model", "--max-usd", "0.20", "--benchmark", "bmkv_custom",
        ]
        json.dump(payload, stdout)
        return subprocess.CompletedProcess(command, expected)

    monkeypatch.setattr(subprocess, "run", handoff)
    assert runpy.run_path(str(ACTION / "gate.py"))["main"]() == expected
    outputs = dict(line.split("=", 1) for line in (tmp_path / "github-output").read_text().splitlines())
    assert outputs["report-path"] == str(report_path)
    assert existing_report.read_text(encoding="utf-8") == "existing report"
    assert outputs["verdict"] == ("PASS" if expected == 0 else "FAIL")
    assert outputs["bundle-path"] == ("" if failure in {"verification", "missing_bundle"} else str(bundle))
