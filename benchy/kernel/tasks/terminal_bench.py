"""Terminal-Bench 2.x / Harbor task loader.

Supports the **separate verifier** layout used by current Terminal-Bench tasks:

    task_dir/
      task.toml              # artifacts, [task], [verifier], [environment], ...
      instruction.md
      environment/Dockerfile # agent environment (build context: environment/)
      tests/Dockerfile       # verifier environment (build context: tests/)
      tests/test.sh          # writes /logs/verifier/reward.txt
      solution/solve.sh      # oracle solution (gold; never shipped to the agent)

The resulting Task uses artifact verification (see
`benchy.kernel.orchestrator.artifact_verify`). Shared-verifier tasks (no
tests/Dockerfile) are deliberately rejected rather than silently run in a
weaker isolation mode.
"""

from __future__ import annotations

import base64
import re
import tomllib
from pathlib import Path
from typing import Any

from benchy.kernel.core.hashing import hash_tree, sha256_text
from benchy.kernel.core.models import Task

_WORKDIR_RE = re.compile(r"^\s*WORKDIR\s+(.+?)\s*$", re.IGNORECASE)

# Sandbox commands run in a login shell, whose /etc/profile replaces the PATH
# the image declares. Official solutions and verifiers rely on the image PATH,
# so release tasks restore it from the container's first process.
_IMAGE_PATH = (
    "p=$(tr '\\0' '\\n' </proc/1/environ 2>/dev/null | sed -n 's/^PATH=//p'); "
    '[ -n "$p" ] && export PATH="$p"; '
)


def _parse_workdir(dockerfile: Path, default: str = "/app") -> str:
    if not dockerfile.exists():
        return default
    workdir = default
    for line in dockerfile.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _WORKDIR_RE.match(line)
        if match:
            workdir = match.group(1).strip().strip('"').strip("'")
    return workdir


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _declared_license(data: dict[str, Any]) -> tuple[str, str]:
    """Return ``(license, field)`` declared by a Terminal-Bench task.

    Upstream task metadata is not perfectly uniform: some suites put the
    license under ``[metadata]``, some under ``[task]``, and a few use a
    top-level key. Read all three without inventing a value. An undeclared
    license stays explicit (``""``) so registration can record ``unknown``
    rather than silently inheriting a permissive default.
    """
    metadata = data.get("metadata") or {}
    task_meta = data.get("task") or {}
    for field, value in (
        ("metadata.license", metadata.get("license")),
        ("task.license", task_meta.get("license")),
        ("license", data.get("license")),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip(), field
    return "", ""


def _load_solution(task_dir: Path) -> dict[str, Any]:
    solution_dir = task_dir / "solution"
    if not solution_dir.exists():
        return {"gold_files": {}, "gold_command": ""}
    files: dict[str, Any] = {}
    for file in sorted(solution_dir.rglob("*")):
        if not file.is_file():
            continue
        try:
            content: Any = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            # Gold fixtures are not always text: layout tasks ship reference
            # PNGs that solve.py opens directly. Dropping them makes an
            # otherwise valid oracle fail with FileNotFoundError. Keep the
            # bytes in the secret store with an explicit encoding marker so
            # health can materialise them exactly.
            content = {
                "encoding": "base64",
                "data": base64.b64encode(file.read_bytes()).decode("ascii"),
            }
        rel = file.relative_to(solution_dir).as_posix()
        # CRITICAL: gold must live OUTSIDE the task's workspace/artifact tree.
        # Terminal-Bench tasks often declare the whole workdir (e.g. "/app/") as
        # an artifact; anything we place inside it is copied into the verifier
        # and can trip the verifier's own structural gates. `/solution` matches
        # Harbor's own mount convention (some solve.sh scripts hardcode it).
        files[f"/solution/{rel}"] = content
    command = "bash /solution/solve.sh" if (solution_dir / "solve.sh").exists() else ""
    return {"gold_files": files, "gold_command": command}


def _normalize_artifact_specs(raw: list[Any]) -> list[dict[str, Any]]:
    """Normalise Harbor artifact declarations to one explicit shape.

    Terminal-Bench allows either a path string or a mapping such as
    ``{source = "...", exclude = [...]}``. A mapping with ``service`` names an
    artifact collected from an auxiliary compose service; that requires the
    multi-container runtime and is surfaced as unsupported rather than turned
    into the string ``"{'source': ...}"`` and copied out of the agent.
    """
    specs: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            specs.append({"source": item, "exclude": []})
        elif isinstance(item, dict) and isinstance(item.get("source"), str):
            spec = dict(item)
            spec["exclude"] = list(item.get("exclude") or [])
            specs.append(spec)
        else:
            raise ValueError(f"unsupported artifact declaration: {item!r}")
    return specs


def unsupported_features(
    data: dict[str, Any], directory: Path
) -> list[dict[str, str]]:
    """Everything a task needs that the single-container runtime cannot do.

    Each entry has a ``class``, a ``reason`` and the ``evidence`` in the task
    that shows it. A task with any entry is excluded, never adapted.
    """
    env = data.get("environment") or {}
    verifier = data.get("verifier") or {}
    verifier_env = verifier.get("environment") or {}
    found: list[dict[str, str]] = []

    def add(kind: str, reason: str, evidence: str) -> None:
        found.append({"class": kind, "reason": reason, "evidence": evidence})

    for name in ("docker-compose.yaml", "docker-compose.yml", "compose.yaml"):
        if (directory / "environment" / name).exists():
            add("MULTI_CONTAINER", "needs compose sidecar services", f"environment/{name}")
    for spec in _normalize_artifact_specs(list(data.get("artifacts") or [])):
        if spec.get("service"):
            add(
                "MULTI_CONTAINER",
                f"multi-container artifact service={spec['service']!r} ({spec['source']})",
                "task.toml artifacts",
            )
    if verifier.get("collect"):
        add(
            "PRE_COLLECTION_HOOK",
            "needs a command run in the agent environment before artifacts are collected",
            "task.toml [[verifier.collect]]",
        )
    for label, section in (("environment", env), ("verifier.environment", verifier_env)):
        if int(section.get("gpus") or 0) > 0:
            add("GPU_REQUIRED", "needs a GPU", f"task.toml [{label}] gpus={section['gpus']}")
        if section.get("mcp_servers"):
            add("MCP_SERVER", "needs an MCP server", f"task.toml [{label}] mcp_servers")
        for key in ("healthcheck", "skills_dir"):
            if section.get(key):
                add("UNSUPPORTED_ENVIRONMENT", f"needs {key}", f"task.toml [{label}] {key}")
        if section.get("env"):
            add("UNSUPPORTED_ENVIRONMENT", "needs environment variables", f"task.toml [{label}] env")
    if verifier.get("env"):
        add("UNSUPPORTED_ENVIRONMENT", "needs verifier variables", "task.toml [verifier.env]")
    user = (data.get("agent") or {}).get("user")
    if user:
        add("AGENT_USER", f"needs the agent to run as user {user!r}", "task.toml [agent] user")
    if data.get("steps"):
        add("MULTI_STEP", "multi-step tasks are not supported", "task.toml [[steps]]")
    return found


def _prebuilt_spec(image: str, role: str, image_dir: Path) -> dict[str, str]:
    """A one-line build that resolves to the release's digest-pinned image.

    The build context holds only this Dockerfile, so nothing from the task
    directory (tests, solution) can reach the image through it.
    """
    if "@sha256:" not in image:
        raise ValueError(f"prebuilt {role} image is not pinned by digest: {image}")
    key = sha256_text(image)[:16]
    context = image_dir / key
    context.mkdir(parents=True, exist_ok=True)
    dockerfile = context / "Dockerfile"
    dockerfile.write_text(f"FROM {image}\n", encoding="utf-8")
    return {
        "build_context": str(context),
        "dockerfile": str(dockerfile),
        "image_tag": f"benchy-tb-{role}-{key}",
        "source_image": image,
    }


def _resources(section: dict[str, Any]) -> dict[str, Any]:
    pairs = (("cpus", "cpus"), ("memory_mb", "memory_mb"), ("disk_mb", "storage_mb"))
    return {out: section[key] for out, key in pairs if section.get(key) is not None}


def load_terminal_bench(
    task_dir: str | Path, *, image_dir: str | Path | None = None
) -> tuple[Task, dict[str, Any]]:
    """Load a Terminal-Bench task directory.

    With ``image_dir``, a task that declares prebuilt ``docker_image`` pins (the
    official release bundle) runs those exact images instead of rebuilding
    from its Dockerfiles.

    Returns (task, gold) where gold is `{"gold_files": ..., "gold_command": ...}`
    suitable for `SecretStore.put_gold_script`.
    """
    directory = Path(task_dir).resolve()
    toml_path = directory / "task.toml"
    if not toml_path.exists():
        raise FileNotFoundError(f"not a Terminal-Bench task (no task.toml): {directory}")

    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    task_meta = data.get("task", {})
    verifier_meta = data.get("verifier", {})
    env_meta = data.get("environment", {})

    env_dir = directory / "environment"
    tests_dir = directory / "tests"
    if not (env_dir / "Dockerfile").exists():
        raise FileNotFoundError(f"missing environment/Dockerfile in {directory}")
    if not (tests_dir / "Dockerfile").exists():
        raise NotImplementedError(
            f"{directory.name}: shared-verifier Terminal-Bench tasks are not supported. "
            f"Convert to separate-verifier mode (tests/Dockerfile) — see the upstream "
            f"SEPARATE_VERIFIER_CONVERSION.md."
        )

    instruction_path = directory / "instruction.md"
    if not instruction_path.exists():
        raise FileNotFoundError(f"missing instruction.md in {directory}")
    instruction = _read_text(instruction_path)

    version = str(task_meta.get("version", "unknown"))
    task_id = directory.name
    workdir = _parse_workdir(env_dir / "Dockerfile")

    # Content-addressed image tags: a task's image is built once per content
    # version, not once per trial (design doc §5 economics).
    agent_tag = "evalops-tb-" + sha256_text(
        f"{task_id}:{version}:{hash_tree(env_dir)}"
    )[:16]
    verifier_tag = "evalops-tb-verify-" + sha256_text(
        f"{task_id}:{version}:{hash_tree(tests_dir)}"
    )[:16]

    copy_paths = list(data.get("artifacts") or [f"{workdir.rstrip('/')}/"])
    artifact_specs = _normalize_artifact_specs(copy_paths)
    unsupported = [item["reason"] for item in unsupported_features(data, directory)]
    verifier_timeout = int(verifier_meta.get("timeout_sec", 900))
    resources = _resources(env_meta)
    verifier_env = verifier_meta.get("environment") or {}
    verifier_resources = _resources(verifier_env) or resources

    verification = {
        "mode": "artifact",
        "copy_paths": copy_paths,
        "artifact_specs": artifact_specs,
        "verify_command": "bash /tests/test.sh",
        "verdict_file": "/logs/verifier/reward.txt",
        "timeout_seconds": verifier_timeout,
        "agent": {
            "build_context": str(env_dir),
            "dockerfile": str(env_dir / "Dockerfile"),
            "image_tag": agent_tag,
            "resources": resources,
        },
        "verifier": {
            "build_context": str(tests_dir),
            "dockerfile": str(tests_dir / "Dockerfile"),
            "image_tag": verifier_tag,
            "workdir": workdir,
            "network": False,
            "timeout_seconds": verifier_timeout,
            "resources": verifier_resources,
        },
    }
    if image_dir is not None:
        for role, section in (("agent", env_meta), ("verifier", verifier_env)):
            if section.get("docker_image"):
                verification[role].update(
                    _prebuilt_spec(str(section["docker_image"]), role, Path(image_dir))
                )

    license_name, license_field = _declared_license(data)
    metadata = {
        "source": "terminal-bench",
        "task_dir": str(directory),
        "license": license_name,
        "license_field": license_field,
        "category": data.get("metadata", {}).get("category"),
        "subcategory": data.get("metadata", {}).get("subcategory"),
        "tags": list(data.get("metadata", {}).get("tags", []) or []),
        "author": data.get("metadata", {}).get("author_name"),
        "expert_time_estimate_hours": data.get("metadata", {}).get("expert_time_estimate_hours"),
        "environment_mode": verifier_meta.get("environment_mode", "unknown"),
        "schema_version": data.get("schema_version"),
    }
    if unsupported:
        # Only unsupported tasks carry this key, so supported task
        # fingerprints/provenance do not change for an empty list.
        metadata["unsupported_features"] = unsupported

    task = Task(
        task_id=task_id,
        benchmark="terminal-bench",
        version=version,
        instruction=instruction,
        base_image="(built)",
        setup=[],
        test_command="",
        workdir=workdir,
        files={},
        network=bool(env_meta.get("network", True)),
        timeout_seconds=int(data.get("agent", {}).get("timeout_sec", 900)),
        metadata=metadata,
        verification=verification,
    )
    gold = _load_solution(directory)
    if image_dir is not None:
        for holder, key in ((task.verification, "verify_command"), (gold, "gold_command")):
            if holder.get(key):
                holder[key] = _IMAGE_PATH + holder[key]
    return task, gold
