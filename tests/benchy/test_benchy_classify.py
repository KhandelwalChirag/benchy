"""E2c — the three-bucket classifier is data, repairs are bounded, verdicts honest.

Configuration: the onboarding classifier contract (classifier as
data), §2.3 (verdict mapping) and §3 (budget, audit trail, stop point).

The classifier is a table lookup. No test here may let a model choose a bucket:
an unmatched signature stays ``UNCLASSIFIED`` with zero repair attempts, and the
proposer (the only LLM-bearing seam) is never called to decide one.
"""

from __future__ import annotations

import types

import pytest

from benchy.domain import GateCheck
from benchy.handoff_verdict import build_handoff_verdict
from benchy.onboarding.agent import RepairLoop
from benchy.onboarding.classify import (
    MAX_ATTEMPTS,
    MEASUREMENT,
    RULES,
    SETUP_BUDGET,
    SETUP_FIXABLE,
    STRUCTURAL,
    UNCLASSIFIED,
    classify,
    decide,
)
from benchy.onboarding.gates import GateOutcome
from benchy.states import (
    EXCLUDABLE_FAILURES,
    FAILURE_COUNTS_AGAINST_MODEL,
    FailureClass,
    ManifestStatus,
)

FLOOR = {
    "floor_steps": 6,
    "floor_source": "mini-swe-agent prompt: six-step workflow",
    "multiplier": 2.0,
    "applied_steps": 12,
    "floor_timeout_s": 900,
    "applied_timeout_s": 1800,
}
BUDGET_FIELDS = {
    "applied_steps",
    "floor_steps",
    "floor_source",
    "multiplier",
    "applied_timeout_s",
    "floor_timeout_s",
}
ARTIFACT_EMPTY = "smoke completed but the declared artifact response.txt is empty (size 0)"
INSTALL_MISSING = "ModuleNotFoundError: No module named 'libfoo'"


def _manifest(budget=None):
    return {
        "name": "repo",
        "version": "1.0.0",
        "metadata": {"harness_family": "mini-swe-agent"},
        "capabilities": {"max_steps": 40, "timeout_s": 900, "budget": dict(budget or {})},
    }


def _gate_outcome(*fails):
    checks = [
        GateCheck(gate_id=gate, required=True, status="fail", detail=detail)
        for gate, detail in fails
    ]
    checks.append(GateCheck(gate_id="clone", required=True, status="pass", detail="cloned"))
    return GateOutcome(checks=checks, verdict="fail")


def _failure(gate, detail):
    return {"gate": gate, "status": "fail", "detail": detail, "evidence": "", "log": ""}


def _record_with(classification):
    return types.SimpleNamespace(
        manifest_id="harn_classifier_test",
        status=ManifestStatus.REJECTED,
        gate_report={
            "checks": [
                {
                    "id": "install",
                    "status": "fail",
                    "required": True,
                    "detail": INSTALL_MISSING,
                }
            ],
            "classification": classification,
        },
        unsupported_reason="",
    )


class _Artifacts:
    def __init__(self):
        self.calls = []

    def put_json(self, payload, name=""):
        self.calls.append((name, payload))
        return types.SimpleNamespace(sha256="0" * 64)


def test_rules_keep_stable_ids_and_precedence():
    assert [rule.rule_id for rule in RULES] == [
        "R01", "R02", "R03", "R11", "R04", "R05", "R06", "R07", "R08", "R09", "R10"
    ]
    assert {rule.bucket for rule in RULES} == {
        SETUP_FIXABLE,
        SETUP_BUDGET,
        MEASUREMENT,
        STRUCTURAL,
        "INFRA",
    }
    assert RULES[0].bucket == SETUP_FIXABLE and RULES[0].action == "OVERLAY_WRITE"


@pytest.mark.parametrize(
    "rule_id,gate,detail,budget",
    [
        ("R01", "install", INSTALL_MISSING, None),
        ("R02", "build_reproducible", "docker build returned a non-zero code: 1", None),
        ("R03", "headless_boot", "bash: node: command not found", None),
        ("R04", "one_task", ARTIFACT_EMPTY, dict(FLOOR, applied_steps=4)),
        ("R05", "one_task", "smoke timed out after 300s", dict(FLOOR, applied_timeout_s=300)),
        ("R06", "one_task", "artifact: response.txt exists=False content_matches=False", FLOOR),
        ("R07", "gateway_transcript", "HTTP 429 rate limit from the model endpoint", None),
        ("R08", "gateway_transcript", "Could not resolve host: api.example.com", None),
        ("R09", "no_task_mutation", "probe changed the harness repository tree", None),
        (
            "R10",
            "build_reproducible",
            "the fix would edit harness source file def run_agent",
            None,
        ),
    ],
)
def test_each_rule_has_a_real_matched_example(rule_id, gate, detail, budget):
    classified = classify(gate, detail, budget=budget)
    assert classified.rule_id == rule_id, classified
    assert set(classified.evidence) >= set(
        next(rule for rule in RULES if rule.rule_id == rule_id).evidence_keys
    )


def test_raise_applied_budget_never_lowers_a_floor_or_invents_one():
    from benchy.onboarding.agent import _raise_applied_budget

    short = dict(FLOOR, applied_steps=4, applied_timeout_s=300)
    raised = _raise_applied_budget(_manifest(short))
    budget = raised["capabilities"]["budget"]
    assert budget["applied_steps"] == 12 and budget["applied_timeout_s"] == 1800
    for key in ("floor_steps", "floor_source", "floor_timeout_s", "multiplier"):
        assert budget[key] == short[key]

    generous = _raise_applied_budget(
        _manifest(dict(FLOOR, applied_steps=40, applied_timeout_s=3600))
    )
    assert generous["capabilities"]["budget"]["applied_steps"] == 40
    assert generous["capabilities"]["budget"]["applied_timeout_s"] == 3600

    unknown = {
        "name": "r",
        "version": "1",
        "metadata": {},
        "capabilities": {
            "budget": dict(FLOOR, floor_source="unknown", applied_steps=0)
        },
    }
    assert _raise_applied_budget(unknown)["capabilities"]["budget"] == dict(
        unknown["capabilities"]["budget"]
    )
    # With no declared block the raise uses E1c2's derived value and still
    # writes only applied_* — it never invents floor_* fields.
    derived_only = _raise_applied_budget(_manifest({}))
    budget = derived_only["capabilities"]["budget"]
    assert budget["applied_steps"] == 12
    assert "floor_steps" not in budget and "floor_source" not in budget



def test_classifier_requires_a_rule_and_never_llm_judges():
    llm_calls = []

    def llm(*args, **kwargs):  # pragma: no cover - must never run
        llm_calls.append(args)
        raise AssertionError("classification must never consult an LLM")

    loop = RepairLoop(
        gate_runner=lambda manifest: _gate_outcome(
            ("install", "an unlisted failure shape that no rule describes")
        ),
        artifacts=None,
    )
    outcome = loop.run(_manifest(), propose=llm)

    assert llm_calls == []
    assert outcome.gate_runs == 1
    assert len(outcome.log) == 1
    assert outcome.log[0]["attempt"] == 0
    assert outcome.log[0]["action"] == "NONE"
    assert outcome.log[0]["rule_id"] == ""
    assert outcome.classification["bucket"] == UNCLASSIFIED
    assert outcome.classification["rule_id"] == ""
    assert outcome.classification["reason_code"] == "UNCLASSIFIED_SIGNATURE"
    assert outcome.status == "UNSUPPORTED"
    assert classify("install", "an unlisted failure shape", budget=None).rule_id == ""


CLI_SMOKE = """harness family: generic
protocol: generic
command: insightagent {instruction}
exit: 2
model calls: 0
gateway: calls=0 errors=0 base_url=http://localhost
artifact: response.txt exists=False content_matches=False
no model calls observed: the harness never reached the gateway
task success was not claimed because 'response.txt' was not created
harness exited non-zero: 2
output:
usage: insightagent [-h] [--once ONCE]
insightagent: error: unrecognized arguments: task
"""
ZERO_GATEWAY = "0 model call(s) observed by the per-trial gateway"


def _cli_failures(smoke=CLI_SMOKE, gateway=ZERO_GATEWAY):
    return [_failure("one_task", smoke), _failure("gateway_transcript", gateway)]


def test_cli_parse_error_allows_only_initial_bounded_setup_repair():
    decision = decide(_cli_failures(), budget=FLOOR, attempt=0)
    assert decision.classification.rule_id == "R11"
    assert decision.classification.bucket == SETUP_FIXABLE
    assert decision.classification.action == "OVERLAY_WRITE"
    assert not decision.stop
    assert decide(_cli_failures(), budget=FLOOR, attempt=1).stop
    assert decide(_cli_failures(), budget=FLOOR, attempt=0, writes=24).stop


@pytest.mark.parametrize("smoke,gateway", [
    (CLI_SMOKE.replace("exit: 2", "exit: 1"), ZERO_GATEWAY),
    (CLI_SMOKE.replace("model calls: 0", "model calls: 1"), ZERO_GATEWAY),
    (CLI_SMOKE.replace("calls=0 errors=0", "calls=1 errors=0"), ZERO_GATEWAY),
    (CLI_SMOKE.replace("calls=0 errors=0", "calls=0 errors=1"), ZERO_GATEWAY),
    (CLI_SMOKE.replace("error: unrecognized arguments:", "error: invalid choice:"), ZERO_GATEWAY),
    (CLI_SMOKE.replace("output:\n", ""), ZERO_GATEWAY),
    (CLI_SMOKE + "Connection refused\n", ZERO_GATEWAY),
    (CLI_SMOKE, "1 model call(s) observed by the per-trial gateway"),
])
def test_cli_parse_error_does_not_authorize_repair_without_all_evidence(smoke, gateway):
    decision = decide(_cli_failures(smoke, gateway), budget=FLOOR, attempt=0)
    assert decision.stop
    assert decision.classification.rule_id != "R11"


def test_cli_parse_error_cannot_hide_other_failed_gates_or_repair_a_scored_task():
    for failures in (
        [_failure("one_task", CLI_SMOKE)],
        _cli_failures() + [_failure("no_task_mutation", "tree changed")],
        _cli_failures() + [_failure("install", INSTALL_MISSING)],
        [_failure("one_task", CLI_SMOKE.replace("exit: 2", "exit: 0")),
         _failure("gateway_transcript", "1 model call(s) observed by the per-trial gateway")],
    ):
        assert decide(failures, budget=FLOOR, attempt=0).classification.rule_id != "R11"
    assert classify("gateway_transcript", CLI_SMOKE, budget=FLOOR).rule_id != "R11"


def test_repair_stops_at_budget_and_emits_unsupported_with_log():
    runs = []

    def failing(manifest):
        runs.append(dict(manifest))
        return _gate_outcome(("install", INSTALL_MISSING))

    artifacts = _Artifacts()
    outcome = RepairLoop(gate_runner=failing, artifacts=artifacts).run(_manifest())

    assert MAX_ATTEMPTS == 3
    assert len(runs) == 3
    assert outcome.gate_runs == 3
    assert len(outcome.log) == 3
    assert [entry["attempt"] for entry in outcome.log] == [0, 1, 2]
    assert all(entry["rule_id"] == "R01" for entry in outcome.log)
    assert all(entry["action"] == "OVERLAY_WRITE" for entry in outcome.log[:2])
    assert outcome.status == "UNSUPPORTED"
    assert outcome.classification["reason_code"] == "REPAIR_EXHAUSTED"
    assert outcome.classification["rule_id"] == "R01"
    last = outcome.classification["evidence"]["last_failing_gates"]
    assert [gate["name"] for gate in last] == ["install"]
    assert artifacts.calls[-1][0] == "overlay-repair-log.json"
    assert len(artifacts.calls[-1][1]) == 3
    assert len(runs) == 3  # exactly one full run per attempt, and no fourth


def test_measurement_outcome_is_never_repaired(tmp_path):
    proposed = []

    def propose(*args, **kwargs):
        proposed.append(args)
        return None

    overlay = tmp_path / "overlay"
    r06 = RepairLoop(
        gate_runner=lambda manifest: _gate_outcome(("one_task", ARTIFACT_EMPTY)),
        artifacts=None,
    ).run(_manifest(FLOOR), propose=propose)

    assert r06.status == "BLOCKED"
    assert r06.classification["bucket"] == MEASUREMENT
    assert r06.classification["rule_id"] == "R06"
    assert r06.classification["reason_code"] == "MEASUREMENT_NOT_SETUP"
    assert r06.gate_runs == 1
    assert proposed == []
    assert not overlay.exists()

    r09 = RepairLoop(
        gate_runner=lambda manifest: _gate_outcome(
            ("no_task_mutation", "probe changed the harness repository tree")
        ),
        artifacts=None,
    ).run(_manifest(FLOOR), propose=propose)

    assert r09.status == "BLOCKED"
    assert r09.classification["bucket"] == MEASUREMENT
    assert r09.classification["rule_id"] == "R09"
    assert r09.classification["reason_code"] == "MEASUREMENT_NOT_SETUP"
    assert proposed == []
    assert not overlay.exists()


def test_sub_floor_ceiling_is_setup_budget_not_model_fail():
    short = dict(FLOOR, applied_steps=4, applied_timeout_s=300)
    classified = classify("one_task", ARTIFACT_EMPTY, budget=short)

    assert classified.bucket == SETUP_BUDGET
    assert classified.rule_id == "R04"
    assert classified.action == "RAISE_APPLIED_BUDGET"
    assert BUDGET_FIELDS <= set(classified.evidence)
    assert classified.evidence["applied_steps"] == 4
    assert classified.evidence["floor_steps"] == 6

    decision = decide([_failure("one_task", ARTIFACT_EMPTY)], budget=short, attempt=0)
    assert decision.stop is True
    assert decision.reason_code == "SETUP_BUDGET"
    assert decision.status == "BLOCKED"

    # E1c2's inheritance: an exclusion, never a model failure.
    assert FailureClass.SETUP_BUDGET in EXCLUDABLE_FAILURES
    assert FAILURE_COUNTS_AGAINST_MODEL == frozenset({FailureClass.MODEL_FAIL})

    verdict = build_handoff_verdict(
        record=_record_with(decision.as_dict()), at=1.0
    )
    payload = verdict.to_dict()
    assert payload["schema_version"] == 1
    assert payload["status"] == "BLOCKED"
    assert payload["classification"]["reason_code"] == "SETUP_BUDGET"
    assert "ceiling" in payload["next_step"]

    # No sourced floor: the classifier may not claim a budget defect at all.
    unknown = dict(FLOOR, floor_source="unknown")
    assert classify("one_task", ARTIFACT_EMPTY, budget=unknown).bucket != SETUP_BUDGET
    assert decide([_failure("one_task", ARTIFACT_EMPTY)], budget=unknown, attempt=0).reason_code != "SETUP_BUDGET"


@pytest.mark.parametrize(
    "bucket,reason_code,expected",
    [
        (SETUP_FIXABLE, "REPAIR_EXHAUSTED", "UNSUPPORTED"),
        (SETUP_BUDGET, "SETUP_BUDGET", "BLOCKED"),
        (MEASUREMENT, "MEASUREMENT_NOT_SETUP", "BLOCKED"),
        (STRUCTURAL, "STRUCTURAL", "UNSUPPORTED"),
        (UNCLASSIFIED, "UNCLASSIFIED_SIGNATURE", "UNSUPPORTED"),
        ("INFRA", "INFRA", "BLOCKED"),
    ],
)
def test_verdict_status_mapping_never_interchanges_unsupported_and_blocked(
    bucket, reason_code, expected
):
    classification = {
        "bucket": bucket,
        "rule_id": "R01" if bucket != UNCLASSIFIED else "",
        "reason_code": reason_code,
        "evidence": {"gate": "install"},
    }
    verdict = build_handoff_verdict(record=_record_with(classification), at=1.0)
    payload = verdict.to_dict()
    assert set(payload["classification"]) == {
        "bucket",
        "rule_id",
        "reason_code",
        "evidence",
    }
    assert payload["classification"]["reason_code"] == reason_code
    assert payload["status"] == expected


def test_detail_evidence_is_bounded_and_redacted_before_it_is_stored():
    secret = "sk-" + "a" * 24
    detail = f"api_key={secret} Authorization: Bearer {secret} " + "x" * 5000
    classified = classify("install", detail, budget=None)

    stored = classified.evidence["detail"]
    assert len(stored) <= 4000
    assert secret not in stored
    assert "<redacted>" in stored
