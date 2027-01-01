"""Gateway and run-budget regressions: pause, exclusions, fields, releases, waits.

No test here reaches a real model: upstream sends are replaced in-process.
"""

import json

import pytest

from benchy.budget import BudgetDenied, BudgetLedger
from benchy.executor import InfraFailure
from benchy.gateway import Gateway, GatewayConfig
from benchy.states import FailureClass, RunStatus, TrialState, Verdict

CHAT = "/v1/chat/completions"


def _body(model, output=100, **extra):
    return {"model": model.model_id, "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": output, **extra}


def _ok(completion=1, prompt=5):
    payload = json.dumps({"choices": [{"message": {"content": "ok"}}],
                          "usage": {"prompt_tokens": prompt, "completion_tokens": completion}}).encode()
    return 200, {"Content-Type": "application/json"}, payload


def _claimed(context, run_factory, tasks=("add-two-numbers",), **budget):
    run = run_factory(tasks=list(tasks), budget={"max_usd": None, **budget})
    model = context.store.get_run(run.run_id).spec.arms[0].model
    claim = context.store.claim_next_trial(holder_id="a", node_id="n")
    ledger = BudgetLedger(context.store, run.run_id, claim.trial.trial_id, claim.lease.fence)
    return run, model, claim, ledger


# -- 1. pause and budget exhaustion -------------------------------------


def test_pause_keeps_leased_trial_calls_but_cancel_cuts_them(context, run_factory):
    run, model, _, ledger = _claimed(context, run_factory, ("add-two-numbers", "write-greeting"))
    context.runs.pause(run.run_id, reason="maintenance")
    request_id, _ = ledger.reserve(model, _body(model), 100)
    ledger.settle(request_id, {"prompt_tokens": 1, "completion_tokens": 1})
    assert context.store.claim_next_trial(holder_id="b", node_id="n") is None
    context.runs.cancel(run.run_id, reason="stop")
    with pytest.raises(BudgetDenied):
        ledger.reserve(model, _body(model), 100)


def test_pause_mid_trial_finishes_it_without_retry_or_fail(context, run_factory, monkeypatch):
    run = run_factory(tasks=["add-two-numbers", "write-greeting"], concurrency={"max_trials": 1})
    chat = context.executor._chat

    def pausing_chat(gateway, model, prompt):
        context.runs.pause(run.run_id, reason="maintenance")
        return chat(gateway, model, prompt)

    monkeypatch.setattr(context.executor, "_chat", pausing_chat)
    context.worker.drain(timeout_s=30)
    trials = context.store.list_trials(run.run_id)
    done = [t for t in trials if t.state is TrialState.VERDICT]
    assert len(done) == 1 and done[0].verdict is Verdict.PASS and done[0].attempts == 1
    assert [t.state for t in trials if t is not done[0]] == [TrialState.PENDING]
    assert context.store.get_run(run.run_id).status is RunStatus.PAUSED


def test_trial_claimed_before_pause_still_runs(context, run_factory):
    run, _, claim, _ = _claimed(context, run_factory)
    context.runs.pause(run.run_id, reason="maintenance")
    context.executor.execute(claim)
    trial = context.store.get_trial(claim.trial.trial_id)
    assert trial.state is TrialState.VERDICT and trial.attempts == 1


@pytest.mark.parametrize("harness_fails", [False, True])
def test_budget_denial_in_flight_is_a_budget_exclusion(context, run_factory, monkeypatch, harness_fails):
    run = run_factory(tasks=["add-two-numbers"], budget={"max_usd": None, "max_completion_tokens": 50})

    def agent(group, gateway, task, trial, run_, model, attempt):
        # Another request spent the rest of the run budget.
        other = BudgetLedger(context.store, run_.run_id, trial.trial_id, gateway.config.budget_ledger.fence)
        request_id, _ = other.reserve(model, _body(model, 50), 50)
        other.settle(request_id, None)
        gateway._send = lambda _: _ok()
        assert gateway.forward("POST", CHAT, {}, json.dumps(_body(model)).encode())[0] == 429
        if harness_fails:
            raise InfraFailure(FailureClass.HARNESS_CRASH, "gave up", retryable=True)
        group.put_text("wrong.txt", "wrong\n")

    monkeypatch.setattr(context.executor, "_run_simulated_agent", agent)
    context.worker.drain(timeout_s=30)
    [trial] = context.store.list_trials(run.run_id)
    assert trial.state is TrialState.DEAD and trial.excluded and trial.verdict is None
    assert trial.failure_class is FailureClass.BUDGET_EXHAUSTED and trial.attempts == 1, trial.exclude_reason
    assert trial.evidence["exclusion"]


def test_response_truncated_by_run_budget_marks_the_trial(context, run_factory):
    _, model, _, ledger = _claimed(context, run_factory, max_completion_tokens=5)
    gateway = Gateway(GatewayConfig("run", "trial", model, "http://unused", budget_ledger=ledger))
    gateway._send = lambda _: _ok(completion=5)
    assert gateway.forward("POST", CHAT, {}, json.dumps(_body(model)).encode())[0] == 200
    assert gateway.stats.budget_exceeded
    assert gateway.stats.unknown_usage_calls == 0
