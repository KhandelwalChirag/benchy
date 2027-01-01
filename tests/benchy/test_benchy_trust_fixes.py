"""Trust fixes: verdict files, unstable re-rolls, restricted harness builds.

Offline: no Docker and no network.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchy import report as report_module
from benchy.agent_setup import engine_build
from benchy.domain import TaskDef
from benchy.errors import Conflict
from benchy.execution import harness_image
from benchy.executor import InfraFailure
from benchy.kernel.orchestrator.artifact_verify import run_artifact_verifier
from benchy.states import FailureClass, TrialState, Verdict
from benchy.verification import VerificationService

REWARD = "/logs/verifier/reward.txt"


# -- 1. a declared verdict file is the only source of the verdict -------------


class _Group:
    workspace = "/workspace"

    def __init__(self, files):
        self.files = files

    def exec(self, command, **_):
        return SimpleNamespace(stdout="ran", stderr="", exit_code=0)

    def exists(self, path):
        return path in self.files

    def get_text(self, path):
        return self.files[path]

    def put_text(self, path, content):
        pass


def _verify(files, *, declared=True):
    groups = SimpleNamespace(create=lambda **_: _Group(files), destroy=lambda group: None)
    task = TaskDef(
        task_id="t", benchmark_version_id="b", instruction="i",
        verification={"command": "true", **({"verdict_file": REWARD} if declared else {})},
    )
    return VerificationService(None, None, groups).run(
        run_id="r", trial_id="t", task=task, secrets={}, repeats=2)


@pytest.mark.parametrize("content", [None, "", "banana", "nan", "inf"])
def test_missing_or_invalid_verdict_is_a_verifier_error(content):
    outcome = _verify({} if content is None else {REWARD: content})
    assert outcome.verdict is None and outcome.excluded
    assert outcome.failure_class is FailureClass.INFRA_ENV
    assert [r.verdict for r in outcome.repeats] == [Verdict.ERROR] * 2
    assert REWARD in outcome.detail and REWARD in outcome.repeats[0].output


@pytest.mark.parametrize("files,declared,verdict", [
    ({REWARD: "1\n"}, True, Verdict.PASS),
    ({REWARD: "0\n"}, True, Verdict.FAIL),
    ({}, False, Verdict.PASS),  # nothing declared: the exit status still decides
])
def test_readable_and_undeclared_verdicts_are_unchanged(files, declared, verdict):
    assert _verify(files, declared=declared).verdict is verdict


@pytest.mark.parametrize("exit_ok", [True, False])
def test_kernel_verifier_does_not_fall_back_to_the_exit_status(exit_ok):
    class Sandbox:
        def exec(self, command, **_):
            return SimpleNamespace(ok=exit_ok, duration_s=0.0, combined_output=lambda: "ran")

        def copy_in(self, *args):
            pass

        def copy_out(self, path, destination):
            target = Path(destination) / path.strip("/")
            target.mkdir(parents=True, exist_ok=True)
            return [path]

        def exists(self, path):
            return False

        def destroy(self):
            pass

    task = SimpleNamespace(
        task_id="t", workdir="/app", verification={
            "copy_paths": ["/app"], "verify_command": "x", "verdict_file": REWARD},
        metadata={}, base_image="img", version="1", timeout_seconds=10, network=False)
    provider = SimpleNamespace(create=lambda recipe, purpose: Sandbox())
    from benchy.kernel.orchestrator import artifact_verify

    original = artifact_verify.verifier_recipe_for
    artifact_verify.verifier_recipe_for = lambda task: None
    try:
        outcome = run_artifact_verifier(provider, task, Sandbox())
    finally:
        artifact_verify.verifier_recipe_for = original
    assert outcome.verdict is artifact_verify.Verdict.ERROR
    assert outcome.failure_class.value != "MODEL_FAIL"


# -- 3. an unstable result cannot be re-rolled until it passes ----------------


@pytest.mark.parametrize("limit", [0, 2])
def test_unstable_retries_stop_at_the_infra_retry_limit(context, run_factory, limit):
    run = run_factory(
        tasks=["add-two-numbers"], retries={"max_infra": limit},
        metadata={"inject": {"verifier_flaky": ["add-two-numbers"]}})
    context.worker.drain(timeout_s=30)
    trial_id = context.store.list_trials(run.run_id)[0].trial_id

    for _ in range(limit):
        assert context.store.get_trial(trial_id).failure_class is FailureClass.VERIFIER_UNSTABLE
        context.runs.retry_trial(run.run_id, trial_id, reason="again")
        context.worker.drain(timeout_s=30)

    with pytest.raises(Conflict, match="unstable verifier"):
        context.runs.retry_trial(run.run_id, trial_id, reason="again")
    with pytest.raises(Conflict, match="unstable verifier"):
        context.store.requeue_trial(trial_id, reason="again")
    assert context.store.get_trial(trial_id).excluded

    events = context.store.list_events(run.run_id, kind="trial.superseded", trial_id=trial_id)
    assert len(events) == limit
    assert all(e.data["evidence"]["verification"] and e.data["verdicts"] for e in events)
    assert len({e.data["evidence"]["verification"] for e in events}) == limit

    summary = report_module.build_summary(
        context.store, context.settings, context.store.get_run(run.run_id))
    assert summary["verification"]["retries_after_unstable"] == limit
    assert summary["integrity"]["retries_after_unstable"] == limit
    assert summary["verification"]["detail"][0]["retries_after_unstable"] == limit
    markdown = report_module.render_markdown(summary, context.store.get_run(run.run_id))
    line = f"Manual retries after a verifier-unstable result: **{limit}**"
    assert line in markdown
    assert line in report_module.render_html(summary, markdown)


def test_a_different_later_failure_does_not_reset_the_count(context, run_factory):
    run = run_factory(
        tasks=["add-two-numbers"], retries={"max_infra": 1},
        metadata={"inject": {"verifier_flaky": ["add-two-numbers"]}})
    context.worker.drain(timeout_s=30)
    trial = context.store.list_trials(run.run_id)[0]
    context.runs.retry_trial(run.run_id, trial.trial_id, reason="again")
    context.runs._dead_trial(
        context.store.get_trial(trial.trial_id), "sandbox lost", FailureClass.INFRA_SANDBOX)
    assert context.store.get_trial(trial.trial_id).state is TrialState.DEAD
    with pytest.raises(Conflict, match="unstable verifier"):
        context.runs.retry_trial(run.run_id, trial.trial_id, reason="again")


# -- 4. agent-written build steps only run under the recorded network ---------


def _manifest(record):
    metadata = {} if record is None else {"agent_setup": record}
    return {"name": "h", "version": "1", "metadata": metadata,
            "install": {"kind": "script", "command": "test -d . && true"}}


def test_only_agent_setup_manifests_get_a_build_network():
    network = harness_image.agent_build_network
    assert network(_manifest(None)) is None
    assert network(_manifest({"network": "public"})) == {"policy": "public"}
    assert network(_manifest({"network": "restricted", "allowed_hosts": ["a.example"]})) == {
        "policy": "restricted", "allowed_hosts": ["a.example"]}
    for broken in ({}, {"network": "bridge"}, "yes",
                   {"network": "restricted", "allowed_hosts": "a.example"}):
        with pytest.raises(harness_image.HarnessImageError, match="network policy"):
            network({"name": "h", "metadata": {"agent_setup": broken}})


def test_build_network_is_part_of_the_image_identity_and_picks_the_builder(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(harness_image, "_docker",
                        lambda *a, **k: calls.append("docker build") or SimpleNamespace(returncode=0))
    monkeypatch.setattr(engine_build, "build_restricted_image",
                        lambda plan, context, **_: calls.append(plan.build_network["policy"]))
    tags = []
    for record in (None, {"network": "restricted"}, {"network": "public"}):
        built = set()

        def build(plan, context):
            harness_image.build_docker_harness_image(plan, context)
            built.add(plan.tag)

        tags.append(harness_image.prepare_harness_image(
            base_image="base", manifest=_manifest(record), content_hash="same",
            source_path=tmp_path, image_id=lambda _: "sha256:1", image_user=lambda _: "",
            image_exists=lambda tag: tag in built, build=build).tag)
    assert calls == ["docker build", "restricted", "public"]
    assert len(set(tags)) == 3


def test_unenforceable_policy_builds_nothing(monkeypatch, tmp_path):
    closed = []

    class Network:
        refused: list = []

        def __init__(self, *args):
            pass

        def start(self):
            raise RuntimeError("cannot create an isolated network")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(engine_build, "SetupNetwork", Network)
    monkeypatch.setattr(harness_image, "_docker",
                        lambda *a, **k: pytest.fail("fell back to docker build"))
    plan = SimpleNamespace(tag="t", base_image="b", build_network={"policy": "restricted"})
    with pytest.raises(harness_image.HarnessImageError, match="cannot create an isolated"):
        harness_image.build_docker_harness_image(plan, tmp_path)
    assert closed


def test_agent_setup_install_never_runs_inside_a_trial(context):
    ran = []
    group = SimpleNamespace(harness_preinstalled=False, exec=lambda *a, **k: ran.append(a))
    record = SimpleNamespace(manifest=_manifest({"network": "restricted"}))
    with pytest.raises(InfraFailure) as caught:
        context.executor._install(group, record, TaskDef("t", "b", "i"))
    assert caught.value.failure_class is FailureClass.POLICY_BLOCKED and not ran


@pytest.mark.parametrize("record,expected", [
    ({"network": "restricted"}, [("git", "task"), ("harness", "task+git")]),
    (None, [("harness", "task"), ("git", "task+harness")]),
])
def test_git_is_never_derived_on_top_of_agent_written_layers(context, monkeypatch, record, expected):
    """Deriving git is a ``docker build`` that runs the image's own programs."""
    built = []

    def prepared(kind, base_image):
        built.append((kind, base_image))
        tag = f"{base_image}+{kind}"
        return SimpleNamespace(tag=tag, preinstalled=True, to_dict=lambda: {"tag": tag})

    class Stop(Exception):
        pass

    def provider():
        raise Stop

    groups = context.groups
    groups.runtime = "docker"
    monkeypatch.setattr(groups, "require_runtime", lambda: None)
    monkeypatch.setattr(groups, "_overlay_runtime_dir", lambda **_: None)
    monkeypatch.setattr(groups, "_prepare_harness_image",
                        lambda *, base_image, **_: prepared("harness", base_image))
    monkeypatch.setattr(groups, "_prepare_git_image",
                        lambda *, base_image: prepared("git", base_image))
    monkeypatch.setattr(groups, "_docker", provider)
    with pytest.raises(Exception):
        groups.create(run_id="r", trial_id="t", purpose="agent", recipe_id="x",
                      environment={"base_image": "task"}, resources={},
                      harness_manifest=_manifest(record), requires_patch=True)
    assert built == expected
