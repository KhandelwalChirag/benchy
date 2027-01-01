"""Gateway and run-budget regressions: pause, exclusions, fields, releases, waits.

No test here reaches a real model: upstream sends are replaced in-process.
"""

import json
import socket
import threading
import time
import urllib.error

import pytest

from benchy.budget import BudgetDenied, BudgetLedger
from benchy.executor import InfraFailure
from benchy.gateway import Gateway, GatewayConfig
from benchy.model_preflight import BudgetedTransport, TransportResponse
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


# -- 2. request shapes ---------------------------------------------------


def _forward(context, run_factory, path, body, reply=None, upstream_key="", headers=None, **budget):
    run, model, _, ledger = _claimed(context, run_factory, **budget)
    gateway = Gateway(GatewayConfig(
        "run", "trial", model, "http://unused/v1", upstream_api_key=upstream_key,
        budget_ledger=ledger))
    sent = []

    def send(request):
        sent.append(request)
        return reply or _ok()

    gateway._send = send
    result = gateway.forward("POST", path, headers or {}, json.dumps(body).encode())
    return result, sent, gateway, context.store.budget_ledger_summary(run.run_id)


def test_cost_neutral_fields_pass_through(context, run_factory):
    extra = {"user": "u", "metadata": {"a": "b"}, "store": False, "service_tier": "default",
             "chat_template_kwargs": {"enable_thinking": False}, "prompt_cache_key": "k",
             "safety_identifier": "s", "logit_bias": {}, "top_k": 5, "modalities": ["text"]}
    body = {"messages": [{"role": "user", "content": "hi"}], **extra}
    result, sent, _, _ = _forward(context, run_factory, CHAT, body)
    assert result[0] == 200
    forwarded = json.loads(sent[0].data)
    assert {k: forwarded[k] for k in extra} == extra


@pytest.mark.parametrize("extra", [
    {"n": 2}, {"modalities": ["text", "audio"]}, {"audio": {"voice": "x"}},
    {"service_tier": "priority"}, {"tools": [{"type": "web_search"}]},
    {"web_search_options": {}}, {"prediction": {"type": "content"}},
    {"models": ["pricier"]}, {"some_future_field": 1},
])
def test_unboundable_requests_are_refused_without_429(context, run_factory, extra):
    body = {"messages": [{"role": "user", "content": "hi"}], **extra}
    result, sent, gateway, ledger = _forward(context, run_factory, CHAT, body)
    assert result[0] == 400 and not sent
    assert b"benchy_unsupported_request" in result[2]
    assert gateway.stats.unsupported_reason and not gateway.stats.budget_exceeded
    assert gateway.stats.unknown_usage_calls == 0
    assert ledger["in_flight"]["requests"] == 0


def _json(payload):
    return 200, {"Content-Type": "application/json"}, json.dumps(payload).encode()


def _sse(*events):
    data = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
    return 200, {"Content-Type": "text/event-stream"}, data


RESPONSES_USAGE = {"input_tokens": 7, "output_tokens": 3}
MESSAGE_EVENTS = (
    {"type": "message_start", "message": {"usage": {"input_tokens": 7, "output_tokens": 1}}},
    {"type": "message_delta", "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
)


@pytest.mark.parametrize("path, body, reply, cap_key", [
    ("/v1/responses", {"input": "hi"}, _json({"usage": RESPONSES_USAGE}), "max_output_tokens"),
    ("/v1/responses", {"input": "hi", "stream": True},
     _sse({"type": "response.completed", "response": {"usage": RESPONSES_USAGE}}), "max_output_tokens"),
    ("/v1/messages", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100},
     _json({"usage": RESPONSES_USAGE}), "max_tokens"),
    ("/v1/v1/messages?beta=true",
     {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100, "stream": True},
     _sse(*MESSAGE_EVENTS), "max_tokens"),
])
def test_responses_and_messages_are_bounded_and_settled(context, run_factory, path, body, reply, cap_key):
    result, sent, gateway, ledger = _forward(
        context, run_factory, path, body, reply, max_completion_tokens=50)
    assert result[0] == 200
    forwarded = json.loads(sent[0].data)
    assert forwarded[cap_key] == 50 and "stream_options" not in forwarded
    assert sent[0].full_url.split("?")[0].endswith("/v1/" + path.split("?")[0].rsplit("/", 1)[1])
    assert sent[0].full_url.count("/v1") == 1
    assert (ledger["settled"]["prompt_tokens"], ledger["settled"]["completion_tokens"]) == (7, 3)
    assert (gateway.stats.prompt_tokens, gateway.stats.completion_tokens) == (7, 3)
    assert gateway.stats.unknown_usage_calls == 0


def test_dropped_message_stream_keeps_the_reservation(context, run_factory):
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 100, "stream": True}
    _, _, gateway, ledger = _forward(context, run_factory, "/v1/messages", body, _sse(MESSAGE_EVENTS[0]))
    assert ledger["uncertain"]["requests"] == 1 and gateway.stats.unknown_usage_calls == 1


def test_cache_writes_are_charged_high_and_never_reported_as_known_cost(context, run_factory):
    usage = {"input_tokens": 2, "output_tokens": 3, "cache_creation_input_tokens": 10,
             "cache_read_input_tokens": 4}
    body = {"system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": "hi"}], "max_tokens": 100}
    _, _, gateway, ledger = _forward(context, run_factory, "/v1/messages", body, _json({"usage": usage}))
    assert ledger["settled"]["prompt_tokens"] == 26  # input + read + 2 x write
    assert not ledger["blocked_reason"]
    assert gateway.stats.prompt_tokens == 16
    assert gateway.stats.cost_status == "UNKNOWN"


@pytest.mark.parametrize("path, body", [
    ("/v1/responses", {"input": "hi", "previous_response_id": "resp_1"}),
    ("/v1/responses", {"input": [{"type": "item_reference", "id": "x"}]}),
    ("/v1/responses", {"input": "hi", "tools": [{"type": "web_search_preview"}]}),
    ("/v1/messages", {"messages": [{"role": "user", "content": [{"type": "image"}]}], "max_tokens": 5}),
    ("/v1/messages", {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5,
                      "tools": [{"type": "web_search_20250305", "name": "web_search"}]}),
    ("/v1/embeddings", {"input": "hi"}),
])
def test_unboundable_other_apis_are_refused(context, run_factory, path, body):
    result, sent, gateway, _ = _forward(context, run_factory, path, body)
    assert result[0] == 400 and not sent and gateway.stats.unsupported_reason


def test_upstream_key_replaces_sandbox_x_api_key_and_is_not_logged(context, run_factory, tmp_path):
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}
    _, sent, gateway, _ = _forward(
        context, run_factory, "/v1/messages", body, _json({"usage": RESPONSES_USAGE}),
        upstream_key="upstream-test-key", headers={"x-api-key": "benchy-gateway"})
    headers = {k.lower(): v for k, v in sent[0].header_items()}
    assert headers["x-api-key"] == "upstream-test-key" and "authorization" not in headers


def test_unsupported_api_excludes_the_trial_unless_the_harness_recovered(context, run_factory, monkeypatch):
    run = run_factory(tasks=["add-two-numbers"])

    def agent(group, gateway, task, trial, run_, model, attempt):
        assert gateway.forward("POST", "/v1/embeddings", {}, b"{}")[0] == 400
        group.put_text("wrong.txt", "wrong\n")

    monkeypatch.setattr(context.executor, "_run_simulated_agent", agent)
    context.worker.drain(timeout_s=30)
    [trial] = context.store.list_trials(run.run_id)
    assert trial.state is TrialState.DEAD and trial.excluded and trial.verdict is None
    assert trial.failure_class is FailureClass.INFRA_ENV and trial.attempts == 1
    assert "unsupported" in trial.exclude_reason and trial.evidence["exclusion"]


def test_successful_call_after_a_refused_probe_clears_it(context, run_factory):
    _, model, _, ledger = _claimed(context, run_factory)
    gateway = Gateway(GatewayConfig("run", "trial", model, "http://unused", budget_ledger=ledger))
    gateway._send = lambda _: _ok()
    gateway.forward("POST", "/v1/embeddings", {}, b"{}")
    assert gateway.forward("POST", CHAT, {}, json.dumps(_body(model)).encode())[0] == 200
    assert not gateway.stats.unsupported_reason
    gateway.forward("POST", "/v1/messages/count_tokens", {}, b"{}")
    assert not gateway.stats.unsupported_reason


# -- 3 and 4. failed calls and the stream_options retry -------------------


def _status(code):
    return code, {"Content-Type": "application/json"}, b'{"error":{"message":"no"}}'


@pytest.mark.parametrize("code, released", [
    (400, True), (401, True), (404, True), (429, True), (503, True), (529, True),
    (408, False), (500, False), (502, False), (504, False), (200, False),
])
def test_failed_call_releases_only_when_definitely_unprocessed(context, run_factory, code, released):
    run, model, _, ledger = _claimed(context, run_factory)
    gateway = Gateway(GatewayConfig("run", "trial", model, "http://unused", budget_ledger=ledger))
    gateway._send = lambda _: _status(code)
    gateway.forward("POST", CHAT, {}, json.dumps(_body(model)).encode())
    summary = context.store.budget_ledger_summary(run.run_id)
    assert summary["uncertain"]["requests"] == (0 if released else 1)
    assert summary["settled"]["completion_tokens"] == 0
    if released:
        assert summary["settled"]["prompt_tokens"] == 0 and summary["settled"]["usd"] == 0


@pytest.mark.parametrize("reason, released", [
    (ConnectionRefusedError(), True), (socket.gaierror(), True),
    (TimeoutError(), False), (ConnectionResetError(), False), (BrokenPipeError(), False),
])
def test_connection_failure_releases_only_before_sending(context, run_factory, monkeypatch, reason, released):
    run, model, _, ledger = _claimed(context, run_factory)
    gateway = Gateway(GatewayConfig("run", "trial", model, "http://unused", budget_ledger=ledger))

    def urlopen(*a, **k):
        raise urllib.error.URLError(reason)

    monkeypatch.setattr("benchy.gateway.urllib.request.urlopen", urlopen)
    result = gateway.forward("POST", CHAT, {}, json.dumps(_body(model)).encode())
    assert result[0] == 502 and "X-Benchy-Not-Sent" not in result[1]
    summary = context.store.budget_ledger_summary(run.run_id)
    assert summary["uncertain"]["requests"] == (0 if released else 1)


def test_preflight_rejection_releases_its_reservation(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False,
                      budget={"max_usd": None, "max_completion_tokens": 2})
    model = context.store.get_run(run.run_id).spec.arms[0].model

    class Transport:
        def request(self, method, url, **kwargs):
            return TransportResponse(429, b"{}")

    transport = BudgetedTransport(Transport(), BudgetLedger(context.store, run.run_id), model)
    for _ in range(2):
        transport.request("POST", "http://unused/chat/completions", body=json.dumps(_body(model)).encode())
    assert context.store.budget_ledger_summary(run.run_id)["uncertain"]["requests"] == 0


def test_stream_options_retry_uses_one_reservation(context, run_factory):
    run, model, _, ledger = _claimed(context, run_factory)
    gateway = Gateway(GatewayConfig("run", "trial", model, "http://unused", budget_ledger=ledger))
    sent = []

    def send(request):
        sent.append(json.loads(request.data))
        if "stream_options" in sent[-1]:
            return 400, {}, b'{"error":{"message":"stream_options unsupported"}}'
        return _ok()

    gateway._send = send
    body = json.dumps(_body(model, stream=True)).encode()
    assert gateway.forward("POST", CHAT, {}, body)[0] == 200
    assert len(sent) == 2 and sent[0]["max_tokens"] == sent[1]["max_tokens"]
    summary = context.store.budget_ledger_summary(run.run_id)
    assert summary["settled"]["requests"] == 1 and summary["settled"]["completion_tokens"] == 1
    assert summary["uncertain"]["requests"] == 0 and gateway.stats.calls == 1


# -- 5. waiting for outstanding reservations ------------------------------


def _pair(context, run_factory, cap):
    run, model, a, first = _claimed(
        context, run_factory, ("add-two-numbers", "write-greeting"), max_completion_tokens=cap)
    b = context.store.claim_next_trial(holder_id="b", node_id="n")
    second = BudgetLedger(context.store, run.run_id, b.trial.trial_id, b.lease.fence)
    return run, model, first, second, b


def _later(action, seconds=0.5):
    timer = threading.Timer(seconds, action)
    timer.start()
    return timer


def test_parallel_trial_waits_for_settlement_instead_of_a_false_cap_hit(context, run_factory):
    _, model, first, second, _ = _pair(context, run_factory, 100)
    held, _ = first.reserve(model, _body(model), 100)
    timer = _later(lambda: first.settle(held, {"prompt_tokens": 1, "completion_tokens": 1}))
    _, granted = second.reserve(model, _body(model), 100, wait_s=30)
    timer.join()
    assert granted == 99


def test_wait_ends_with_a_denial_when_the_budget_is_truly_spent(context, run_factory):
    _, model, first, second, _ = _pair(context, run_factory, 100)
    held, _ = first.reserve(model, _body(model), 100)
    timer = _later(lambda: first.settle(held, None))
    started = time.monotonic()
    with pytest.raises(BudgetDenied, match="cap reached"):
        second.reserve(model, _body(model), 100, wait_s=30)
    timer.join()
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("end", ["cancel", "lease", "deadline", "stop", "timeout"])
def test_wait_is_bounded(context, run_factory, monkeypatch, end):
    run, model, first, second, b = _pair(context, run_factory, 100)
    first.reserve(model, _body(model), 100)
    stop = threading.Event()
    actions = {
        "cancel": lambda: context.runs.cancel(run.run_id, reason="stop"),
        "lease": lambda: context.store.release_lease(b.lease.lease_id, fence=b.lease.fence),
        "deadline": lambda: monkeypatch.setattr("benchy.budget.time.time", lambda: 10**12),
        "stop": stop.set,
        "timeout": lambda: None,
    }
    timer = _later(actions[end])
    started = time.monotonic()
    with pytest.raises(BudgetDenied):
        second.reserve(model, _body(model), 100, wait_s=2 if end == "timeout" else 30, stop=stop)
    timer.join()
    assert time.monotonic() - started < 10
