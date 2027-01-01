"""Regression tests for cancellation fences and verifier infrastructure."""

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchy.domain import TaskDef
from benchy.execution.base import ExecResult, LocalGroup
from benchy.executor import BudgetStop, StaleWorker
from benchy.states import FailureClass, RunStatus, TrialState, Verdict
from benchy.verification import VerificationService


@pytest.mark.parametrize("deadline", [False, True])
def test_cancel_fences_write_already_waiting_for_sql(context, run_factory, monkeypatch, deadline):
    run = run_factory(tasks=["add-two-numbers"])
    claim = context.store.claim_next_trial(holder_id="test", node_id="test")
    trial = claim.trial
    context.executor._fences[(trial.trial_id, trial.attempts)] = claim.lease.fence
    entered, resume = threading.Event(), threading.Event()
    original = context.store.set_trial_state

    def delayed(*args, **kwargs):
        entered.set()
        assert resume.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(context.store, "set_trial_state", delayed)
    errors = []

    def stale_write():
        try:
            context.executor._set(trial, TrialState.READY, "trial.state", {})
        except StaleWorker as exc:
            errors.append(exc)

    worker = threading.Thread(target=stale_write)
    worker.start()
    try:
        assert entered.wait(10)
        if deadline:
            monkeypatch.setattr("benchy.run_service.now", lambda: 10**12)
            context.runs.enforce_deadline(run.run_id)
        else:
            context.runs.cancel(run.run_id, reason="test")
    finally:
        resume.set()
        worker.join(10)
    assert not worker.is_alive() and len(errors) == 1
    saved = context.store.get_trial(trial.trial_id)
    assert saved.state is TrialState.DEAD and saved.excluded and saved.verdict is None
    assert saved.failure_class is (FailureClass.BUDGET_EXHAUSTED if deadline else FailureClass.POLICY_BLOCKED)
    assert saved.evidence["exclusion"]
    assert context.store.active_lease(trial.trial_id) is None
    assert context.store.get_run(run.run_id).status is RunStatus.CANCELLED
    assert not context.store.pause_run_for_budget(run.run_id)
    assert not context.store.heartbeat(claim.lease.lease_id, claim.lease.fence)


@pytest.mark.parametrize("behavior, expected", [
    ("fail", FailureClass.MODEL_FAIL),
    ("timeout", FailureClass.MODEL_FAIL),
    ("exception", FailureClass.INFRA_ENV),
    ("missing", FailureClass.INFRA_ENV),
    ("invalid", FailureClass.INFRA_ENV),
    ("unstable", FailureClass.VERIFIER_UNSTABLE),
])
def test_verifier_infrastructure_is_never_a_model_loss(behavior, expected):
    destroyed = []

    class Group:
        workspace = "/workspace"

        def exec(self, *args, **kwargs):
            if behavior == "exception":
                raise RuntimeError("daemon unavailable")
            return ExecResult(exit_code=1, timed_out=behavior == "timeout")

        def exists(self, path):
            return behavior == "invalid"

        def get_text(self, path):
            return "invalid"

    groups = SimpleNamespace(create=lambda **kw: Group(), destroy=destroyed.append)
    verifier = VerificationService(None, None, groups)
    config = {"mode": "artifact", "command": "test"}
    if behavior in {"missing", "invalid"}:
        config["verdict_file"] = "/reward.txt"
    task = TaskDef("task", "version", "instruction", verification=config)
    outcome = verifier.run(run_id="r", trial_id="t", task=task, secrets={}, repeats=2,
                           flaky_sequence=["PASS", "FAIL"] if behavior == "unstable" else None)
    assert outcome.failure_class is expected
    assert outcome.excluded is (expected is not FailureClass.MODEL_FAIL)
    assert len(outcome.repeats) == len(destroyed) == 2
    if expected is FailureClass.INFRA_ENV:
        assert all(r.verdict is Verdict.ERROR for r in outcome.repeats)


def test_zero_usd_guard_runs_before_preflight(context, run_factory, monkeypatch):
    from benchy.errors import ValidationError

    run = run_factory(tasks=["add-two-numbers"], start=False, budget={"max_usd": 0})
    current = context.store.get_run(run.run_id)
    # The fixture is free. Change only the in-memory copy returned to start.
    current.spec.arms[0].model.price_known = False
    monkeypatch.setattr(context.store, "get_run", lambda _: current)
    monkeypatch.setattr(context.runs, "_preflight_run", lambda _: pytest.fail("probe must not run"))
    with pytest.raises(ValidationError, match="zero USD"):
        context.runs.start(run.run_id)


@pytest.mark.parametrize("limit", ["prompt", "completion"])
def test_retry_cannot_start_gateway_with_exhausted_run_tokens(
    context, run_factory, frozen_harness, monkeypatch, limit
):
    run = run_factory(
        tasks=["add-two-numbers"], trials_per_task=2,
        budget={f"max_{limit}_tokens": 10},
    )
    retry, other = context.store.list_trials(run.run_id)
    for trial, used in ((retry, 4), (other, 6)):
        assert context.store.set_trial_state(
            trial.trial_id, trial.state, **{f"{limit}_tokens": used}
        )
    monkeypatch.setattr("benchy.executor.Gateway", lambda *a: pytest.fail("unexpected gateway"))
    with pytest.raises(BudgetStop, match=f"run {limit}-token cap reached"):
        context.executor._start_gateway(run, retry, run.spec.arms[0].model, frozen_harness)


def test_changed_source_is_excluded_before_trial_execution(context, run_factory, frozen_harness, monkeypatch):
    run = run_factory(tasks=["add-two-numbers"])
    source = context.store.get_source(frozen_harness.source_id)
    (Path(source.local_path) / "unexpected-file.txt").write_text("synthetic change", encoding="utf-8")
    monkeypatch.setattr(context.groups, "create", lambda **kwargs: pytest.fail("source reached sandbox"))
    context.worker.drain(timeout_s=10)
    [trial] = context.store.list_trials(run.run_id)
    assert trial.state is TrialState.DEAD and trial.excluded and trial.verdict is None
    assert trial.failure_class is FailureClass.INFRA_ENV
    exclusion = json.loads(context.artifacts.get_bytes(trial.evidence["exclusion"]))
    assert exclusion["failure_class"] == FailureClass.INFRA_ENV.value
    assert "gated snapshot" in exclusion["reason"]


def test_frozen_run_in_auto_mode_does_not_fall_back_to_process(context, run_factory, monkeypatch):
    from benchy.errors import ValidationError

    run = run_factory(tasks=["add-two-numbers"], start=False)
    monkeypatch.setattr(context.settings, "runtime", "auto")
    monkeypatch.setattr(type(context.groups), "isolated", property(lambda self: False))
    monkeypatch.setattr(context.runs, "_preflight_run", lambda _: pytest.fail("probe must not run"))
    with pytest.raises(ValidationError, match="Docker is unavailable"):
        context.runs.start(run.run_id)
    assert not context.store.list_trials(run.run_id)


def test_destroy_stops_owned_process(tmp_path):
    import os
    import time

    group = LocalGroup(group_id="g", run_id="r", trial_id="t", recipe_id="rec",
                       node_id="n", purpose="agent", root=tmp_path / "group")
    os.mkfifo(group.workspace / "hold")
    done = threading.Event()

    def run():
        try:
            # Builtins keep the fixture independent of the host per-user PID limit.
            group.exec(": > started; read -r line < hold", timeout=35)
        finally:
            done.set()

    worker = threading.Thread(target=run)
    worker.start()
    try:
        limit = time.monotonic() + 10
        while not (group.workspace / "started").exists() and time.monotonic() < limit:
            time.sleep(0.02)
        assert (group.workspace / "started").exists()
    finally:
        group.destroy()
        worker.join(10)
    assert done.is_set() and not worker.is_alive()
