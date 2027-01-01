"""One setup session: the agent works, submits, and Benchy checks, until a final state.

State is written after every step. A session that failed, or whose process was
killed, continues with the same ``setup_id``; a hint from the user is added to
what the agent is told.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from benchy.agent_host import AgentStatus, Limits, run_agent_session
from benchy.agent_setup import containers
from benchy.agent_setup.check import DEFAULT_SMOKE_TASKS, SmokeTask
from benchy.agent_setup.containers import SETUP_LABEL, SetupNetwork
from benchy.agent_setup.policy import NetworkPolicy
from benchy.agent_setup.prompt import instructions
from benchy.agent_setup.recipe import RecipeError
from benchy.agent_setup.source import pristine
from benchy.agent_setup.toolset import SetupToolset
from benchy.artifacts import ArtifactStore
from benchy.domain import HarnessRecord, SourceRepo
from benchy.filelock import exclusive_file_lock
from benchy.gateway import Gateway
from benchy.states import ManifestStatus
from benchy.store import Store


class SetupState(str, Enum):
    RUNNING = "running"
    READY = "ready"
    CANNOT_BE_BENCHMARKED = "cannot_be_benchmarked"
    FAILED = "failed"


@dataclass
class SetupResult:
    setup_id: str
    state: SetupState
    reason: str = ""
    evidence: list[dict[str, str]] = field(default_factory=list)
    tried: str = ""
    blocker: str = ""
    would_help: str = ""
    manifest: dict[str, Any] = field(default_factory=dict)
    gate_report: dict[str, Any] = field(default_factory=dict)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)
    agent: dict[str, Any] = field(default_factory=dict)
    network: str = ""
    refused: list[str] = field(default_factory=list)  # destinations the proxy refused

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["state"] = self.state.value
        return data


class _Recorder:
    def __init__(self, path: Path, result: SetupResult):
        self.path = path
        self.result = result

    def save(self) -> None:
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps(self.result.to_dict(), indent=1), encoding="utf-8")
        os.replace(part, self.path)


def load_setup(state_dir: str | Path, setup_id: str) -> Optional[SetupResult]:
    path = Path(state_dir) / setup_id / "state.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    data["state"] = SetupState(data["state"])
    return SetupResult(**data)


def run_setup(
    source: SourceRepo,
    *,
    agent_gateway: Gateway,
    smoke_gateway: Callable[[], Gateway],
    state_dir: str | Path,
    setup_id: str = "",
    hint: str = "",
    tasks: Optional[Sequence[SmokeTask]] = None,
    network_policy: Optional[NetworkPolicy] = None,
    limits: Optional[Limits] = None,
    cancel: Optional[threading.Event] = None,
    artifacts: Optional[ArtifactStore] = None,
    store: Optional[Store] = None,
    default_image: str = "debian:bookworm-slim",
) -> SetupResult:
    """Set up one harness. ``smoke_gateway`` returns an unstarted gateway for a
    clean check; return the same instance each time to make its budget cover
    every attempt. ``tasks`` are the images the recipe must pass on. Without a
    ``network_policy`` the sandbox gets the restricted one; pass
    ``NetworkPolicy.public()`` for a public repository.

    Two processes cannot run the same ``setup_id``; the second gets ``Conflict``.
    """
    setup_id = setup_id or f"set-{secrets.token_hex(6)}"
    if not setup_id.replace("-", "").isalnum():
        raise ValueError("setup_id: letters, digits and dashes")
    home = Path(state_dir) / setup_id
    home.mkdir(parents=True, exist_ok=True)
    tasks = tuple(tasks or DEFAULT_SMOKE_TASKS)
    policy = network_policy or NetworkPolicy.restricted()
    limits = limits or Limits(wall_time_s=3600, max_tool_calls=300, max_model_calls=350)
    with exclusive_file_lock(home / "lock", timeout_s=1, what=f"setup {setup_id}"):
        result = load_setup(state_dir, setup_id)
        if result is None:
            result = SetupResult(setup_id, SetupState.RUNNING)
        elif result.state is SetupState.READY or (
                result.state is SetupState.CANNOT_BE_BENCHMARKED and not hint):
            return result
        if hint:
            result.hints.append(hint[:4000])
        result.state = SetupState.RUNNING
        result.reason = result.tried = result.blocker = result.would_help = ""
        recorder = _Recorder(home / "state.json", result)
        recorder.save()
        containers.cleanup(setup_id)  # whatever a killed process left behind
        result.network = policy.name
        network = SetupNetwork(setup_id, policy)
        try:
            tree = pristine(source)
            build_tree = pristine(source, source.subdir)
            network.start()
            toolset = SetupToolset(
                network=network, source=source, tree=tree, build_tree=build_tree, tasks=tasks,
                smoke_gateway=smoke_gateway, default_image=default_image, recorder=recorder)
            agent = run_agent_session(
                task=instructions(source, tasks, policy, result),
                toolset=toolset, gateway=agent_gateway, limits=limits, cancel=cancel,
                artifacts=artifacts, labels=(f"{SETUP_LABEL}={setup_id}",))
            (home / f"transcript-{len(result.hints)}-{len(result.attempts)}.json").write_text(
                json.dumps(agent.to_dict()), encoding="utf-8")
            result.agent = {
                "status": agent.status.value, "limit": agent.limit, "detail": agent.detail,
                "tool_calls": agent.tool_calls, "model_calls": agent.model_calls,
                "cost": agent_gateway.stats.to_dict(), "duration_s": agent.duration_s,
            }
            _conclude(result, toolset, agent.status, agent.detail)
            if result.state is SetupState.READY and store is not None:
                _record(store, source, result, toolset)
        except (RecipeError, ValueError, RuntimeError, OSError) as exc:
            result.state = SetupState.FAILED
            result.reason = result.blocker = f"{type(exc).__name__}: {exc}"
            result.would_help = "Fix the reported problem, then continue this setup."
        finally:
            result.refused = list(dict.fromkeys(result.refused + network.refused))
            network.close()
            recorder.save()
    return result


def _conclude(result: SetupResult, toolset: SetupToolset, status: AgentStatus, detail: str) -> None:
    if toolset.outcome is not None:
        for key, value in toolset.outcome.items():
            setattr(result, key, value)
        return
    result.state = SetupState.FAILED
    last = result.attempts[-1]["evidence"] if result.attempts else ""
    result.reason = f"agent {status.value}: {detail}"
    result.tried = f"{len(result.attempts)} recipe(s) submitted"
    result.blocker = last or result.reason
    result.would_help = ("Continue with a hint about how this harness is run, or raise the "
                         "limit that was reached.")


def _record(store: Store, source: SourceRepo, result: SetupResult, toolset: SetupToolset) -> None:
    frozen = toolset.frozen
    store.save_source(source)
    store.save_harness(HarnessRecord(
        manifest_id=frozen.manifest_id, project_id=source.project_id, source_id=source.source_id,
        status=ManifestStatus.FROZEN, name=frozen.name, version=frozen.version,
        content_hash=frozen.content_hash, manifest=frozen.to_dict(),
        gate_report=result.gate_report, engine="docker", frozen_at=frozen.frozen_at,
    ))


__all__ = ["SetupResult", "SetupState", "SmokeTask", "load_setup", "run_setup"]
