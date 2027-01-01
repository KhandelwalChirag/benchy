"""The recipe an agent submits, its validation, and its ``HarnessManifest``."""

from __future__ import annotations

import base64
import posixpath
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from benchy.agent_setup.source import Tree
from benchy.domain import SourceRepo
from benchy.kernel.contracts.harness import HarnessManifest

HARNESS_DIR = "/opt/benchy-harness"
ADAPTER_DIR = "/opt/benchy-adapter"
RUNTIME_DIR = f"{HARNESS_DIR}/.benchy-runtime"
CLAIMS = ("run_command", "model_settings", "non_interactive")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
# Docker Official Images only: no registry or namespace.
_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$")
MAX_SCRIPT = 64_000


class RecipeError(ValueError):
    pass


def official_image(name: Any) -> str:
    if not isinstance(name, str) or not _IMAGE.fullmatch(name):
        raise RecipeError(f"not a Docker Official Image reference (name:tag): {name!r}")
    return name


def verify_evidence(items: Any, tree: Tree, *, claims: tuple[str, ...] = ()) -> list[dict[str, str]]:
    """Each item must quote text that really is in the named pristine file."""
    if not isinstance(items, list) or not items:
        raise RecipeError("evidence: a non-empty list of {claim, file, quote} is required")
    checked = []
    for item in items:
        if not isinstance(item, dict):
            raise RecipeError("evidence: every item must be an object")
        claim, name, quote = (str(item.get(k) or "") for k in ("claim", "file", "quote"))
        data = tree.files.get(posixpath.normpath(name))
        if data is None:
            raise RecipeError(f"evidence: {name!r} is not a file in the pristine commit")
        if len(quote.strip()) < 4 or quote not in data.decode("utf-8", "replace"):
            raise RecipeError(f"evidence: the quote for {claim!r} is not in {name}")
        checked.append({"claim": claim, "file": name, "quote": quote[:500]})
    missing = set(claims) - {item["claim"] for item in checked}
    if missing:
        raise RecipeError(f"evidence: no item for claim(s) {sorted(missing)}")
    return checked


@dataclass
class SetupRecipe:
    base_image: str
    build_steps: list[str]
    run_command: str
    workdir: str
    api: str
    base_url_env: str
    api_key_env: str
    model_env: str
    env: dict[str, str] = field(default_factory=dict)
    adapter_files: dict[str, str] = field(default_factory=dict)
    expected_outputs: list[str] = field(default_factory=list)
    evidence: list[dict[str, str]] = field(default_factory=list)
    version_command: str = ""
    timeout_s: int = 900
    memory_mb: int = 4096

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def parse(cls, data: dict[str, Any], tree: Tree) -> "SetupRecipe":
        unknown = set(data) - set(cls.__dataclass_fields__)
        if unknown:
            raise RecipeError(f"unknown fields: {sorted(unknown)}")
        steps = data.get("build_steps")
        if not isinstance(steps, list) or not all(isinstance(s, str) and s.strip() for s in steps):
            raise RecipeError("build_steps: a list of shell commands (may be empty)")
        command = data.get("run_command")
        if not isinstance(command, str) or "{instruction}" not in command:
            raise RecipeError("run_command: must contain the {instruction} placeholder")
        if "\n" in command:
            raise RecipeError("run_command: one line; use an adapter file for more")
        workdir = data.get("workdir", "/workspace")
        if workdir not in ("/workspace", HARNESS_DIR):
            raise RecipeError(f"workdir: '/workspace' (the task) or '{HARNESS_DIR}'")
        if data.get("api") != "openai-chat":
            raise RecipeError(
                "api: only 'openai-chat' (OpenAI chat completions) is supported. If the "
                "harness cannot use it, call cannot_benchmark with reason vendor_locked_model_api")
        env = data.get("env") or {}
        names = [data.get(k) for k in ("base_url_env", "api_key_env", "model_env")]
        if not isinstance(env, dict) or not all(
                isinstance(n, str) and _ENV_NAME.fullmatch(n) for n in [*names, *env]):
            raise RecipeError("base_url_env, api_key_env, model_env and env keys: variable names")
        if not all(isinstance(v, str) and len(v) < 2000 for v in env.values()):
            raise RecipeError("env values must be short strings")
        adapters: dict[str, str] = {}
        for name, content in (data.get("adapter_files") or {}).items():
            clean = posixpath.normpath(str(name))
            if clean.startswith(("/", "..")) or clean == "." or not isinstance(content, str):
                raise RecipeError(f"adapter_files: relative paths with text content, not {name!r}")
            adapters[clean] = content
        outputs = data.get("expected_outputs") or []
        if not isinstance(outputs, list) or not all(isinstance(o, str) for o in outputs):
            raise RecipeError("expected_outputs: a list of strings")
        timeout_s, memory_mb = data.get("timeout_s", 900), data.get("memory_mb", 4096)
        if not (isinstance(timeout_s, int) and 0 < timeout_s <= 7200
                and isinstance(memory_mb, int) and 128 <= memory_mb <= 65536):
            raise RecipeError("timeout_s: 1..7200; memory_mb: 128..65536")
        recipe = cls(
            base_image=official_image(data.get("base_image")), build_steps=list(steps),
            run_command=command, workdir=workdir, api="openai-chat",
            base_url_env=names[0], api_key_env=names[1], model_env=names[2],
            env=dict(env), adapter_files=adapters, expected_outputs=list(outputs),
            evidence=verify_evidence(data.get("evidence"), tree, claims=CLAIMS),
            version_command=str(data.get("version_command") or ""),
            timeout_s=timeout_s, memory_mb=memory_mb,
        )
        if len(recipe.script()) > MAX_SCRIPT:
            raise RecipeError(f"build steps plus adapter files exceed {MAX_SCRIPT} bytes")
        return recipe

    def script(self) -> str:
        """Run as root in the harness directory on top of the task image."""
        lines = ["set -eu"]
        for name, content in sorted(self.adapter_files.items()):
            path = f"{ADAPTER_DIR}/{name}"
            blob = base64.b64encode(content.encode("utf-8")).decode()
            lines.append(f"mkdir -p '{posixpath.dirname(path)}'")
            lines.append(f"echo '{blob}' | base64 -d > '{path}' && chmod 0755 '{path}'")
        for step in self.build_steps:
            lines.append(f"cd {HARNESS_DIR}")
            lines.append(step)
        return "\n".join(lines) + "\n"

    def install_command(self) -> str:
        """The script as one line, which is what the engine's Dockerfile needs.

        ``test -d .`` makes the engine copy the harness source into the image.
        The quotes split the base64 so the engine's ``python``/``pip`` word
        matching cannot fire on encoded bytes.
        """
        blob = base64.b64encode(self.script().encode("utf-8")).decode()
        split = "''".join(blob[i:i + 2] for i in range(0, len(blob), 2))
        return f"test -d . && echo '{split}' | base64 -d | sh"

    def manifest(self, source: SourceRepo, *, metadata: dict[str, Any]) -> HarnessManifest:
        name = re.sub(r"[^A-Za-z0-9_.-]+", "-",
                      source.repo_url.rstrip("/").rsplit("/", 1)[-1]).removesuffix(".git")
        return HarnessManifest.from_dict({
            "schema_version": 1,
            "name": name or "harness",
            "version": source.commit[:12],
            "source": {"repo_url": source.repo_url, "commit": source.commit,
                       "subdir": source.subdir or ".", "license": source.license},
            "install": {"kind": "script", "command": self.install_command(),
                        "workdir": HARNESS_DIR, "timeout_s": 1800},
            "entrypoint": {
                "command_template": self.run_command, "workdir": self.workdir, "shell": True,
                "env": {**self.env, self.base_url_env: "{base_url}",
                        self.api_key_env: "{api_key}", self.model_env: "{model}"},
                "timeout_s": self.timeout_s,
            },
            "model_contract": {"api": self.api, "base_url_env": self.base_url_env,
                               "api_key_env": self.api_key_env, "model_env": self.model_env},
            "headless": {"stdin": "closed", "tty": False},
            "artifacts": {"collect": [{"path": ".", "required": False, "mode": "diff"}]},
            "capabilities": {"network": True, "timeout_s": self.timeout_s},
            "resources": {"cpus": 2, "memory_mb": self.memory_mb},
            "health": {"version_command": self.version_command},
            "metadata": metadata,
        })
