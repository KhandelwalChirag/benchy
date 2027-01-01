"""The engine's harness build for manifests that came from agent setup.

``docker build`` would run the agent-written steps on the ordinary Docker
network. Instead they run here the way the setup check ran them: in a container
on an internal network whose only way out is the allowlisting relay, committed
to the content-addressed tag the engine asked for. Nothing from the Benchy
process (keys included) is passed into the build.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path

from benchy.agent_setup.containers import PROXY_ENV, SETUP_LABEL, SetupNetwork, docker, must
from benchy.agent_setup.policy import NetworkPolicy
from benchy.agent_setup.recipe import HARNESS_DIR
from benchy.execution.harness_image import HarnessImageError, HarnessImagePlan

_BUILD_ENV = {"PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1"}


def _policy(recorded: dict) -> NetworkPolicy:
    if recorded["policy"] == "public":
        return NetworkPolicy.public()
    hosts = recorded.get("allowed_hosts")
    return NetworkPolicy.restricted() if hosts is None else NetworkPolicy("restricted", tuple(hosts))


def build_restricted_image(plan: HarnessImagePlan, context: Path, *, timeout_s: int) -> None:
    network = SetupNetwork(f"build-{secrets.token_hex(6)}", _policy(plan.build_network))
    try:
        network.start()
        # The base by id, so what is built on is what the tag was computed from.
        config = json.loads(must("image", "inspect", "--format", "{{json .Config}}",
                                 plan.base_image_id))
        box = network.container(plan.base_image_id, purpose="engine-build", workdir="/",
                                proxy=False, memory_mb=plan.build_memory_mb)
        cid = box.container_id
        must("exec", "-u", "0", cid, "mkdir", "-p", HARNESS_DIR)
        if plan.install.needs_source:
            must("cp", f"{context / 'harness'}/.", f"{cid}:{HARNESS_DIR}")
        command = plan.install.command
        if plan.install.runtime_check:
            command += f" && {plan.install.runtime_check}"
        args = ["exec", "-u", "0", "-w", HARNESS_DIR]
        for name, value in {**PROXY_ENV, **_BUILD_ENV}.items():
            args += ["-e", f"{name}={value}"]
        proc = docker(*args, cid, "timeout", "-s", "KILL", str(timeout_s),
                      "sh", "-c", command, timeout=timeout_s + 60)
        if proc.returncode != 0:
            detail = (proc.stdout + proc.stderr).decode("utf-8", "replace").strip()[-4000:]
            if network.refused:
                detail += "\nnetwork requests refused: " + "; ".join(network.refused[:30])
            raise RuntimeError(f"build exited {proc.returncode}: {detail}")
        # A commit records how this container was started; put the image's own
        # start command back, and drop the labels cleanup() would delete it by.
        changes = [
            f"ENTRYPOINT {json.dumps(config.get('Entrypoint') or [])}",
            f"CMD {json.dumps(config.get('Cmd') or [])}",
            f"WORKDIR {HARNESS_DIR if plan.install.needs_source else config.get('WorkingDir') or '/'}",
            *(f"ENV {name}={value}" for name, value in _BUILD_ENV.items()),
            f'LABEL {SETUP_LABEL}="" benchy.purpose="" benchy.managed=true '
            "benchy.harness-image=true",
        ]
        must("commit", *(arg for change in changes for arg in ("--change", change)), cid, plan.tag)
    except Exception as exc:  # noqa: BLE001 - any failure means no image
        raise HarnessImageError(
            f"restricted build failed for {plan.tag} under the {plan.build_network['policy']!r} "
            f"network policy recorded at setup: {exc}",
            base_image=plan.base_image, tag=plan.tag, detail=str(exc)[-4000:],
        ) from exc
    finally:
        network.close()
