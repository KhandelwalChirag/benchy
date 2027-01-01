"""Shared budget admission, interruption, and preflight regressions."""

import json
import threading

import pytest

from benchy.budget import BudgetDenied, BudgetLedger
from benchy.errors import ValidationError
from benchy.gateway import Gateway, GatewayConfig
from benchy.model_preflight import BudgetedTransport, TransportResponse
from benchy.store import Store


def _body(model, output=100):
    return {"model": model.model_id, "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": output}


def _gateway(model, ledger):
    return Gateway(GatewayConfig("run", "trial", model, "http://unused", budget_ledger=ledger))


def test_two_gateways_share_inflight_reservations_across_connections(context, run_factory):
    run = run_factory(tasks=["add-two-numbers", "write-greeting"],
                      budget={"max_usd": None, "max_prompt_tokens": 10000, "max_completion_tokens": 100})
    model = context.store.get_run(run.run_id).spec.arms[0].model
    a = context.store.claim_next_trial(holder_id="a", node_id="n")
    b = context.store.claim_next_trial(holder_id="b", node_id="n")
    other = Store(context.settings)
    first = _gateway(model, BudgetLedger(context.store, run.run_id, a.trial.trial_id, a.lease.fence))
    second = _gateway(model, BudgetLedger(other, run.run_id, b.trial.trial_id, b.lease.fence))
    entered, finish = threading.Event(), threading.Event()
    response = json.dumps({"choices": [{"message": {"content": "ok"}}],
                           "usage": {"prompt_tokens": 5, "completion_tokens": 1}}).encode()

    def slow_send(request):
        entered.set()
        assert finish.wait(10)
        return 200, {"Content-Type": "application/json"}, response

    first._send = slow_send
    second._send = lambda _: (200, {"Content-Type": "application/json"}, response)
    body = json.dumps(_body(model)).encode()
    results = []
    worker = threading.Thread(target=lambda: results.append(first.forward("POST", "/v1/chat/completions", {}, body)))
    worker.start()
    try:
        assert entered.wait(10)
        assert second.forward("POST", "/v1/chat/completions", {}, body)[0] == 429
        finish.set()
        worker.join(10)
        assert results[0][0] == 200
        assert second.forward("POST", "/v1/chat/completions", {}, body)[0] == 200
    finally:
        finish.set()
        worker.join(10)
        other.close()


def test_restart_retains_unsettled_and_uncertain_reservations(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"],
                      budget={"max_usd": None, "max_prompt_tokens": 10000, "max_completion_tokens": 100})
    model = context.store.get_run(run.run_id).spec.arms[0].model
    claim = context.store.claim_next_trial(holder_id="a", node_id="n")
    ledger = BudgetLedger(context.store, run.run_id, claim.trial.trial_id, claim.lease.fence)
    request_id, cap = ledger.reserve(model, _body(model), 100)
    assert cap == 100
    reopened = Store(context.settings)
    try:
        resumed = BudgetLedger(reopened, run.run_id, claim.trial.trial_id, claim.lease.fence)
        with pytest.raises(BudgetDenied, match="cap reached"):
            resumed.reserve(model, _body(model), 100)
        assert reopened.budget_ledger_summary(run.run_id)["in_flight"]["requests"] == 1
        assert reopened.release_lease(claim.lease.lease_id, fence=claim.lease.fence)
        assert reopened.budget_ledger_summary(run.run_id)["uncertain"]["completion_tokens"] == 100
        resumed.settle(request_id, None)
        assert reopened.budget_ledger_summary(run.run_id)["requests"][0]["status"] == "UNCERTAIN"
    finally:
        reopened.close()


def test_provider_overrun_blocks_future_requests(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], budget={"max_usd": None})
    model = context.store.get_run(run.run_id).spec.arms[0].model
    claim = context.store.claim_next_trial(holder_id="a", node_id="n")
    ledger = BudgetLedger(context.store, run.run_id, claim.trial.trial_id, claim.lease.fence)
    request_id, _ = ledger.reserve(model, _body(model, 1), 1)
    ledger.settle(request_id, {"prompt_tokens": 1, "completion_tokens": 2})
    with pytest.raises(BudgetDenied, match="exceeded"):
        ledger.reserve(model, _body(model), 100)


def test_unknown_price_requires_explicit_token_only_budget(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], models=["mystery-model"], start=False)
    with pytest.raises(ValidationError, match="max_usd to null"):
        context.runs.start(run.run_id)
    token_only = run_factory(tasks=["add-two-numbers"], models=["mystery-model"],
                             budget={"max_usd": None})
    assert context.store.get_run(token_only.run_id).spec.budget.max_usd is None


def test_preflight_posts_share_budget_and_never_forward_after_exhaustion(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False,
                      budget={"max_usd": None, "max_prompt_tokens": 10000, "max_completion_tokens": 2})
    model = context.store.get_run(run.run_id).spec.arms[0].model
    calls = []

    class Transport:
        def request(self, method, url, **kwargs):
            calls.append(json.loads(kwargs["body"]))
            return TransportResponse(200, json.dumps({"usage": {"prompt_tokens": 2, "completion_tokens": 2}}).encode())

    transport = BudgetedTransport(Transport(), BudgetLedger(context.store, run.run_id), model)
    transport.request("POST", "http://unused/chat/completions", body=json.dumps(_body(model)).encode())
    assert calls[0]["max_tokens"] == 2
    with pytest.raises(BudgetDenied, match="cap reached"):
        transport.request("POST", "http://unused/chat/completions", body=json.dumps(_body(model)).encode())
    assert len(calls) == 1


def test_paid_preflight_uncertainty_reserves_balance_without_inventing_spend(context, run_factory, api_client):
    run = run_factory(tasks=["add-two-numbers"], start=False,
                      budget={"max_usd": 0.001, "max_prompt_tokens": 10000, "max_completion_tokens": 1000})
    model = context.store.get_run(run.run_id).spec.arms[0].model

    class Transport:
        def request(self, method, url, **kwargs):
            raise OSError("synthetic interrupted response")

    transport = BudgetedTransport(Transport(), BudgetLedger(context.store, run.run_id), model)
    with pytest.raises(OSError, match="interrupted"):
        transport.request("POST", "http://unused/chat/completions", body=json.dumps(_body(model)).encode())

    data = api_client.get(f"/api/v1/runs/{run.run_id}").json()
    assert data["budget_ledger"]["settled"]["requests"] == 0
    assert data["budget_ledger"]["uncertain"]["requests"] == 1
    assert 0 < data["budget_ledger"]["uncertain"]["usd"] <= 0.001
    assert data["totals"]["budget"]["remaining_usd"] < 0.001
    assert data["totals"]["model_spend_status"] == "UNKNOWN"
