"""A recipe frozen by agent setup runs on the existing executor, unchanged.

Needs Docker and the network. The benchmark model is scripted.
"""

from __future__ import annotations

import pytest

from benchy.agent_host import opencode
from benchy.agent_setup import SetupState
from benchy.benchmarks import ensure_builtins
from benchy.config import Settings
from benchy.context import AppContext
from benchy.demo import wait_for_run
from benchy.domain import ModelEndpoint, ModelInfo
from benchy.execution.factory import docker_available
from agent_setup_helpers import (
    PY_AGENT, README, SmokeModel, agent, make_source, recipe, setup)

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")
__all__ = ["agent"]


def test_frozen_recipe_runs_one_trial_on_the_engine(agent, tmp_path):
    try:
        opencode.OpenCodeAdapter().ensure_image()
    except RuntimeError as exc:
        pytest.skip(f"agent image unavailable: {exc}")
    settings = Settings.load(tmp_path / "home")
    settings.runtime = "docker"
    settings.auto_worker = False
    settings.max_workers = 1
    ctx = AppContext.create(settings, runtime="docker", start_worker=False)
    smoke = SmokeModel()
    try:
        builtins = ensure_builtins(ctx.store, ctx.settings, ctx.project.project_id)
        source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
        source.project_id = ctx.project.project_id
        result = setup(source, agent([recipe()]), smoke, tmp_path, store=ctx.store)
        assert result.state is SetupState.READY, result.attempts

        ctx.store.save_endpoint(ModelEndpoint(
            endpoint_id="mep_scripted", project_id=ctx.project.project_id, provider="custom",
            base_url=f"http://127.0.0.1:{smoke.server.server_address[1]}/v1", api_key_ref="",
            label="Scripted", models=[ModelInfo(model_id="cheap-model", label="c",
                                                context_length=8000, tools=True)]))
        bmv = builtins["terminal_bench"]
        run = ctx.runs.create(
            project_id=ctx.project.project_id,
            harness_manifest_id=result.manifest["manifest_id"],
            arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["cheap-model"],
                   "endpoint_id": "mep_scripted"}],
            benchmark_version_id=bmv.benchmark_version_id,
            task_ids=bmv.task_ids[:1], trials_per_task=1,
            budget={"max_usd": 1.0, "max_prompt_tokens": 100_000},
            concurrency={"max_trials": 1, "max_per_node": 1},
            verification={"repeats": 1})
        ctx.runs.plan(run.run_id)
        ctx.runs.start(run.run_id)
        smoke.requests.clear()
        run = wait_for_run(ctx, run.run_id, timeout_s=600)

        trial = ctx.store.list_trials(run.run_id)[0]
        events = [(e.kind, e.data) for e in ctx.store.list_events(run.run_id)]
        print("RUN", run.status, "TRIAL", trial.state, trial.verdict, trial.excluded,
              trial.failure_class, trial.exclude_reason, "CALLS", len(smoke.requests))
        print("HARNESS_TREE", trial.verification.get("harness_tree"))
        assert smoke.requests, events[-15:]
        assert not trial.excluded and trial.verdict is not None, (trial.exclude_reason, events[-15:])
    finally:
        smoke.server.shutdown()
        ctx.close()
