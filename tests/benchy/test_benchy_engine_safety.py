"""Engine safety: scored results stay, no silent unsandboxing, downtime is free."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from benchy.errors import Conflict
from benchy.states import ActionStatus, ActionType, RunStatus, TrialState, Verdict
from benchy.store import Store


def _finished_trial(context, run_factory, *, verdict="PASS"):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.state is TrialState.VERDICT
    if verdict == "FAIL":
        with context.store._tx() as c:
            c.execute(
                "UPDATE trials SET verdict='FAIL', failure_class='MODEL_FAIL' WHERE trial_id=?",
                (trial.trial_id,),
            )
    return run, context.store.get_trial(trial.trial_id)


def _assert_untouched(context, before):
    after = context.store.get_trial(before.trial_id)
    assert (after.state, after.verdict, after.failure_class, after.excluded) == (
        before.state, before.verdict, before.failure_class, before.excluded,
    )
    kinds = [e.kind for e in context.store.list_events(before.run_id, trial_id=before.trial_id)]
    assert "trial.requeued" not in kinds
    assert not [
        a for a in context.store.list_actions(before.run_id)
        if a.type is ActionType.RESTART_TRIAL and a.reason == "reroll"
    ]


# -- 1. a retry can never erase a scored result ------------------------------


@pytest.mark.parametrize("verdict", ["PASS", "FAIL"])
def test_scored_trial_refused_by_service_and_store(context, run_factory, verdict):
    run, trial = _finished_trial(context, run_factory, verdict=verdict)
    with pytest.raises(Conflict, match="scored measurement"):
        context.runs.retry_trial(run.run_id, trial.trial_id, reason="reroll")
    with pytest.raises(Conflict, match="scored measurement"):
        context.store.requeue_trial(trial.trial_id, reason="reroll")
    _assert_untouched(context, trial)


@pytest.mark.parametrize("state", [TrialState.DEAD, TrialState.PENDING, TrialState.INFRA_FAILED])
def test_direct_state_writes_cannot_move_a_scored_trial(context, run_factory, state):
    _, trial = _finished_trial(context, run_factory, verdict="FAIL")
    assert context.store.set_trial_state(
        trial.trial_id, state, verdict=None, excluded=True
    ) is False
    _assert_untouched(context, trial)


@pytest.mark.parametrize(
    "path,body",
    [
        (":retry-trial", {}),
        ("/actions", {"type": "RESTART_TRIAL"}),
        ("/actions", {"type": "RETRY_TRIAL"}),
        ("/actions", {"type": "RESTART_TRIAL", "incident_id": "inc_test"}),
    ],
    ids=["retry-trial", "restart-action", "retry-action", "incident-approval"],
)
def test_scored_trial_refused_by_api(context, run_factory, api_client, monkeypatch, path, body):
    run, trial = _finished_trial(context, run_factory, verdict="FAIL")
    incident = SimpleNamespace(
        incident_id="inc_test",
        run_id=run.run_id,
        diagnosis={"recommended_actions": [{"type": "RESTART_TRIAL", "trial_id": trial.trial_id}]},
    )
    monkeypatch.setattr(context.store, "get_assistant_incident", lambda _id: incident)
    response = api_client.post(
        f"/api/v1/runs/{run.run_id}{path}",
        json={**body, "trial_id": trial.trial_id, "reason": "reroll"},
        headers={"Idempotency-Key": f"reroll-{path}-{body.get('type')}"},
    )
    assert response.status_code == 409, response.text
    assert "scored measurement" in response.text
    _assert_untouched(context, trial)


def test_scored_trial_refused_by_cli(context, run_factory, capsys):
    import uvicorn

    from benchy.api import create_app
    from benchy.cli import main

    run, trial = _finished_trial(context, run_factory)
    app = create_app(context.settings, context=context, start_worker=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        while not server.started and time.time() < deadline:
            time.sleep(0.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        code = main([
            "run", "retry", run.run_id, "--url", f"http://127.0.0.1:{port}",
            "--trial-id", trial.trial_id, "--reason", "reroll",
        ])
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    output = capsys.readouterr()
    assert code != 0
    assert "scored measurement" in output.out + output.err
    _assert_untouched(context, trial)


@pytest.mark.parametrize(
    "atype", [ActionType.RESTART_TRIAL, ActionType.REQUEUE, ActionType.REBUILD_ENV]
)
def test_scored_trial_refused_by_handoff_repair(context, run_factory, atype):
    from benchy.domain import Action

    run, trial = _finished_trial(context, run_factory, verdict="FAIL")
    action = Action.create(
        run_id=run.run_id, type=atype, actor="system", actor_id="guardian",
        reason="reroll repair", trial_id=trial.trial_id, task_id=trial.task_id,
    )
    context.store.save_action(action)
    outcome = context.handoff().execute_action(context.store.get_run(run.run_id), action)
    assert outcome["status"] != "succeeded", outcome
    _assert_untouched(context, trial)
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED


def test_allowed_retry_keeps_the_earlier_outcome(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    context.runs.start(run.run_id)
    trial = context.store.list_trials(run.run_id)[0]
    context.runs._dead_trial(
        trial, "sandbox lost", __import__("benchy").states.FailureClass.INFRA_SANDBOX
    )
    before = context.store.get_trial(trial.trial_id)
    context.runs.retry_trial(run.run_id, trial.trial_id, reason="infra retry")

    after = context.store.get_trial(trial.trial_id)
    assert after.state is TrialState.PENDING and not after.excluded
    event = [
        e for e in context.store.list_events(run.run_id, trial_id=trial.trial_id)
        if e.kind == "trial.superseded"
    ][-1]
    assert event.data["failure_class"] == "INFRA_SANDBOX"
    assert event.data["exclude_reason"] == "sandbox lost"
    assert event.data["excluded"] is True
    assert event.data["evidence"]["exclusion"] == before.evidence["exclusion"]


# -- 2. no Docker means stop, not run on the host ----------------------------


def _no_docker(context, monkeypatch, runtime="auto"):
    monkeypatch.setattr("benchy.execution.factory.docker_available", lambda: False)
    context.groups.runtime = runtime


@pytest.mark.parametrize("runtime", ["auto", "docker"])
def test_start_refused_without_docker(context, run_factory, monkeypatch, runtime):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    _no_docker(context, monkeypatch, runtime)
    assert context.groups.driver == "docker"
    with pytest.raises(Conflict, match="BENCHY_RUNTIME=process"):
        context.runs.start(run.run_id)
    assert all(t.attempts == 0 for t in context.store.list_trials(run.run_id))
    assert context.store.get_run(run.run_id).status in {RunStatus.DRAFT, RunStatus.PLANNED}


def test_queued_run_waits_for_docker(context, run_factory, monkeypatch):
    run = run_factory(tasks=["add-two-numbers"])
    _no_docker(context, monkeypatch)
    assert context.worker.tick() == 0
    assert context.worker.tick() == 0
    trial = context.store.list_trials(run.run_id)[0]
    assert (trial.state, trial.attempts) == (TrialState.PENDING, 0)
    gates = [
        e for e in context.store.list_events(run.run_id, kind="health.gate")
        if e.data.get("code") == "RUNTIME_UNAVAILABLE"
    ]
    assert len(gates) == 1
    with pytest.raises(Conflict, match="Docker is required"):
        context.worker.drain(timeout_s=10)


def test_group_create_refuses_without_docker(context, monkeypatch):
    _no_docker(context, monkeypatch)
    with pytest.raises(Conflict, match="Docker is required"):
        context.groups.create(
            run_id="run_x", trial_id="trial_x", purpose="agent", recipe_id="rec_x",
            environment={}, resources={},
        )


def test_process_mode_is_still_an_explicit_choice(context, monkeypatch):
    _no_docker(context, monkeypatch, "process")
    assert context.groups.driver == "process"


# -- 3. the time budget counts active execution only ------------------------


def _age(context, run_id, seconds=10 * 3600):
    with context.store._tx() as c:
        c.execute(
            "UPDATE runs SET created_at=created_at-?, started_at=? WHERE run_id=?",
            (seconds, time.time() - seconds, run_id),
        )


def test_downtime_does_not_consume_the_budget(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], budget={"max_wall_clock_s": 3600})
    _age(context, run.run_id)
    assert context.runs.enforce_deadline(run.run_id).status is not RunStatus.CANCELLED
    context.runs.pause(run.run_id, reason="overnight")
    assert context.runs.enforce_deadline(run.run_id).status is RunStatus.PAUSED
    context.runs.resume(run.run_id, reason="morning")
    context.worker.drain(timeout_s=30)
    assert context.store.list_trials(run.run_id)[0].verdict is Verdict.PASS


def test_active_time_is_bounded_and_survives_a_restart(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], budget={"max_wall_clock_s": 100})
    context.store.add_active_time(run.run_id, 99)
    assert context.runs.enforce_deadline(run.run_id).status is not RunStatus.CANCELLED
    reopened = Store(context.settings)
    try:
        assert reopened.get_run(run.run_id).active_s == pytest.approx(99)
    finally:
        reopened.close()
    context.store.add_active_time(run.run_id, 2)
    final = context.runs.enforce_deadline(run.run_id)
    assert final.status is RunStatus.CANCELLED
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.failure_class.value == "BUDGET_EXHAUSTED"
    assert trial.evidence.get("exclusion")


def test_worker_charges_a_run_once_and_caps_gaps(context, run_factory, monkeypatch):
    from benchy import worker as worker_module

    run = run_factory(tasks=["add-two-numbers"])
    stamp = [1000.0]
    monkeypatch.setattr(worker_module, "time", SimpleNamespace(monotonic=lambda: stamp[0]))
    clock = worker_module._ActiveClock(context.store, max_gap_s=60)
    active = lambda: context.store.get_run(run.run_id).active_s

    clock.enter(run.run_id)
    clock.enter(run.run_id)  # a second concurrent trial of the same run
    stamp[0] += 10
    clock.flush()
    assert active() == pytest.approx(10)
    stamp[0] += 5
    clock.exit(run.run_id)
    clock.exit(run.run_id)
    assert active() == pytest.approx(15)
    stamp[0] += 10_000  # nothing in flight: not charged
    clock.flush()
    assert active() == pytest.approx(15)
    clock.enter(run.run_id)
    stamp[0] += 10_000  # a suspended process
    clock.flush()
    assert active() == pytest.approx(75)


def test_worker_records_execution_time(context, run_factory):
    context.settings.sim_delay = 0.3
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    assert 0 < context.store.get_run(run.run_id).active_s < 30


def test_existing_database_gains_the_active_time_column(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    with context.store._tx() as c:
        c.execute("ALTER TABLE runs DROP COLUMN active_s")
    for _ in range(2):  # idempotent
        reopened = Store(context.settings)
        try:
            assert reopened.get_run(run.run_id).active_s == 0
        finally:
            reopened.close()


def test_default_budget_is_finite_and_covers_unattended_runs():
    from benchy.domain import Budget

    assert 3600 < Budget().max_wall_clock_s <= 7 * 24 * 3600
    assert Budget.from_dict({}).max_wall_clock_s == Budget().max_wall_clock_s
