"""A patch that hangs or exhausts the verifier stays in the denominator.

The verifier command timing out or being OOM-killed on every repeat is a
reproducible failure. A sandbox lost for any other reason is infrastructure and
stays excluded with evidence.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from benchy.domain import TaskDef
from benchy.execution.base import ExecResult, GroupStats, SandboxOOM, SandboxTimeout
from benchy.kernel.exec import local_docker
from benchy.states import FailureClass, Verdict
from benchy.verification import VerificationService


def _task(**verification):
    return TaskDef(
        "task", "version", "instruction",
        verification={"mode": "artifact", "command": "test", **verification},
    )


def _run(behaviors, *, stats=None, docker=False, **verification):
    """One fake verifier group per repeat, each following one behavior."""
    remaining = list(behaviors)
    destroyed = []

    class Group:
        workspace = "/workspace"

        def __init__(self, behavior):
            self.behavior = behavior
            if docker:
                self.sandbox = object()

        def exec(self, *args, **kwargs):
            if isinstance(self.behavior, Exception):
                raise self.behavior
            return {
                "pass": ExecResult(0),
                "fail": ExecResult(1),
                "timeout": ExecResult(124, timed_out=True),
                "oom": ExecResult(137, oom_killed=True),
                "killed": ExecResult(137),
                "daemon": ExecResult(1, stderr="Error response from daemon"),
            }[self.behavior]

        def stats(self):
            return stats

        def exists(self, path):
            return False

    groups = SimpleNamespace(
        create=lambda **kw: Group(remaining.pop(0)), destroy=destroyed.append
    )
    outcome = VerificationService(None, None, groups).run(
        run_id="r", trial_id="t", task=_task(**verification), secrets={},
        repeats=len(behaviors),
    )
    assert len(destroyed) == len(behaviors)
    return outcome


def _assert_scored_fail(outcome, reason):
    assert outcome.verdict is Verdict.FAIL and not outcome.excluded
    assert outcome.failure_class is FailureClass.MODEL_FAIL
    assert reason in outcome.detail
    assert all(r.verdict is Verdict.FAIL for r in outcome.repeats)


@pytest.mark.parametrize("behaviors, reason", [
    (["timeout", "timeout"], "timed out"),
    (["oom", "oom"], "OOM-killed"),
    ([SandboxTimeout("command exceeded 1s")] * 2, "timed out"),
    ([SandboxOOM("memory")] * 2, "OOM-killed"),
    (["timeout", "fail"], "timed out"),
])
def test_command_timeout_or_oom_on_every_repeat_is_a_scored_fail(behaviors, reason):
    _assert_scored_fail(_run(behaviors), reason)


def test_timeout_with_a_declared_verdict_file_is_still_a_scored_fail():
    _assert_scored_fail(_run(["timeout", "timeout"], verdict_file="/reward.txt"), "timed out")


def test_docker_oom_kill_is_a_scored_fail():
    stats = GroupStats(oom_killed=True, extra={"status": "running"})
    _assert_scored_fail(_run(["killed", "killed"], stats=stats, docker=True), "OOM-killed")


@pytest.mark.parametrize("other", ["timeout", "oom"])
def test_mix_of_kill_and_pass_is_unstable(other):
    outcome = _run([other, "pass"])
    assert outcome.failure_class is FailureClass.VERIFIER_UNSTABLE
    assert outcome.excluded and outcome.verdict is None


@pytest.mark.parametrize("behaviors, stats, docker", [
    (["timeout", RuntimeError("daemon unavailable")], None, False),
    (["killed", "killed"], GroupStats(extra={"status": "exited"}), True),
    (["killed", "killed"], GroupStats(), True),
    (["daemon", "daemon"], GroupStats(), True),
])
def test_lost_sandbox_is_excluded_with_evidence(behaviors, stats, docker):
    outcome = _run(behaviors, stats=stats, docker=docker)
    assert outcome.failure_class is FailureClass.INFRA_ENV
    assert outcome.excluded and outcome.verdict is None
    assert outcome.repeats[-1].verdict is Verdict.ERROR and outcome.repeats[-1].output


def _real_verifier(context, command, timeout_s, on_create=None):
    def creating(**kwargs):
        group = context.groups.create(**kwargs)
        if on_create:
            on_create(group)
        return group

    groups = SimpleNamespace(create=creating, destroy=context.groups.destroy)
    return VerificationService(context.settings, context.store, groups).run(
        run_id="run_timeout", trial_id="trial_timeout", secrets={}, repeats=2,
        task=_task(command=command), timeout_s=timeout_s,
    )


def test_real_hanging_command_is_a_scored_fail(context):
    _assert_scored_fail(_real_verifier(context, "sleep 30", 1), "timed out")


def test_real_sandbox_destroyed_from_outside_is_excluded(context):
    timers = []

    def destroy_later(group):
        timers.append(threading.Timer(0.5, context.groups.destroy, [group]))
        timers[-1].start()

    outcome = _real_verifier(context, "sleep 20", 15, destroy_later)
    for timer in timers:
        timer.join()
    assert outcome.failure_class is FailureClass.INFRA_ENV
    assert outcome.excluded and outcome.verdict is None


def test_container_stats_parse_so_an_oom_kill_is_visible(monkeypatch):
    # Without this the OOM flag is lost and every non-zero exit looks unexplained.
    sample = {
        "CPUPerc": "1.5%", "MemUsage": "12MiB / 128MiB",
        "NetIO": "1.5kB / 0B", "PIDs": "3",
    }

    def docker(cmd, **kwargs):
        body = sample if cmd[1] == "stats" else {"OOMKilled": True, "Status": "running"}
        return SimpleNamespace(returncode=0, stdout=json.dumps(body))

    monkeypatch.setattr(local_docker, "_run", docker)
    stats = local_docker.DockerSandbox.stats(
        SimpleNamespace(_assert_alive=lambda: None, container_id="c")
    )
    assert stats["oom_killed"] is True and stats["status"] == "running"
    assert (stats["mem_bytes"], stats["mem_limit_bytes"]) == (12 * 1024**2, 128 * 1024**2)
    assert (stats["cpu_pct"], stats["pids"], stats["net_rx_bytes"]) == (1.5, 3, 1500)
