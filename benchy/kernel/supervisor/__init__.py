"""Supervision: capability lattice, deterministic sentinel, digests, episodes."""

from benchy.kernel.supervisor.actions import Action, ActionType, AUTONOMOUS, PROPOSAL_ONLY, validate
from benchy.kernel.supervisor.digest import HeartbeatDigest, build_digest
from benchy.kernel.supervisor.episodes import count_episodes, record_episode
from benchy.kernel.supervisor.llm import LlmSupervisor, LlmSupervisorConfig, LlmSupervisorStub
from benchy.kernel.supervisor.sentinel import Sentinel, SentinelConfig

__all__ = [
    "Action",
    "ActionType",
    "AUTONOMOUS",
    "PROPOSAL_ONLY",
    "validate",
    "HeartbeatDigest",
    "build_digest",
    "count_episodes",
    "record_episode",
    "LlmSupervisor",
    "LlmSupervisorConfig",
    "LlmSupervisorStub",
    "Sentinel",
    "SentinelConfig",
]
