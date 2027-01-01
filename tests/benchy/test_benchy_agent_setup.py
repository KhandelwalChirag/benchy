"""Fast agent-setup unit tests: no Docker, no network."""

from __future__ import annotations

import base64
import io
import re
import subprocess
import tarfile
from pathlib import Path

import pytest

from benchy.agent_setup.policy import NetworkPolicy
from benchy.agent_setup.recipe import RecipeError, SetupRecipe, official_image
from benchy.agent_setup.source import changed, pristine
from benchy.domain import SourceRepo
from benchy.execution.harness_image import plan_harness_install, render_harness_dockerfile

PACKAGE = Path(__file__).resolve().parents[2] / "benchy" / "agent_setup"


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    (repo / "README.md").write_text("run main.py; it is non-interactive\n")
    (repo / "main.py").write_text("print('x')\n")
    (repo / ".env").write_text("SECRET=1\n")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A", "-f"], check=True)
    subprocess.run([*git, "commit", "-qm", "i"], check=True)
    (repo / "untracked.txt").write_text("not committed\n")
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    return SourceRepo(source_id="s", project_id="p", repo_url="https://example.com/o/r.git",
                      commit=head.stdout.strip(), local_path=str(repo))


def data(**changes):
    quote = {"file": "README.md", "quote": "non-interactive"}
    return {"base_image": "debian:bookworm", "build_steps": ["pip install x", "python -m pip -V"],
            "run_command": "python3 {harness_dir}/main.py {instruction}", "api": "openai-chat",
            "base_url_env": "A", "api_key_env": "B", "model_env": "C",
            "evidence": [{"claim": c, **quote} for c in
                         ("run_command", "model_settings", "non_interactive")], **changes}


def test_pristine_tree_is_the_commit_without_git_or_secrets(source):
    tree = pristine(source)
    assert sorted(tree.hashes) == ["README.md", "main.py"]
    assert tree.files["main.py"] == b"print('x')\n"
    names = tarfile.open(fileobj=io.BytesIO(tree.tar)).getnames()
    assert not [n for n in names if ".git" in n or ".env" in n]
    assert changed(tree, dict(tree.hashes)) == []
    assert changed(tree, {**tree.hashes, "main.py": "other", "new": "1"}) == ["main.py"]
    assert changed(tree, {"main.py": tree.hashes["main.py"]}) == ["README.md"]
    assert "left out (secret-named): .env" in tree.notes
    (Path(source.local_path) / "main.py").write_text("print('edited after checkout')\n")
    with pytest.raises(ValueError, match="differs from the commit: main.py"):
        pristine(source)


def test_recipe_maps_to_a_manifest_the_engine_can_install(source):
    recipe = SetupRecipe.parse(data(adapter_files={"go.sh": "echo hi\n"}), pristine(source))
    manifest = recipe.manifest(source, metadata={}).to_dict()
    plan = plan_harness_install(manifest, source_available=True)
    assert plan.needs_source and plan.command == recipe.install_command()
    docker_file = render_harness_dockerfile("img", plan)
    assert "COPY harness /opt/benchy-harness" in docker_file
    blob = re.search(r"echo '(.*)' \| base64", plan.command)[1].replace("''", "")
    assert base64.b64decode(blob).decode() == recipe.script()
    assert manifest["entrypoint"]["env"] == {"A": "{base_url}", "B": "{api_key}", "C": "{model}"}
    assert manifest["source"]["commit"] == source.commit and manifest["name"] == "r"


@pytest.mark.parametrize("changes,message", [
    ({"api": "anthropic-messages"}, "vendor_locked_model_api"),
    ({"run_command": "python3 main.py"}, "instruction"),
    ({"workdir": "/etc"}, "workdir"),
    ({"adapter_files": {"../main.py": "x"}}, "relative"),
    ({"base_image": "evil.example.com/x:1"}, "Official"),
    ({"evidence": [{"claim": "run_command", "file": "README.md", "quote": "invented"}]}, "quote"),
    ({"evidence": [{"claim": "run_command", "file": "README.md", "quote": "main.py"}]}, "claim"),
    ({"base_url_env": "A=B"}, "variable"),
    ({"source_patch": "x"}, "unknown fields"),
])
def test_invalid_recipes_are_refused(source, changes, message):
    with pytest.raises(RecipeError, match=message):
        SetupRecipe.parse(data(**changes), pristine(source))


def test_only_docker_official_images():
    assert official_image("node:22-bookworm-slim")
    for bad in ("library/node", "ghcr.io/a/b", "-v", "node:1 --privileged"):
        with pytest.raises(RecipeError):
            official_image(bad)


def test_no_harness_or_language_specific_branches():
    """Setup code must not know any harness, or decide anything by ecosystem."""
    harnesses = ("aider", "mini-swe", "minisweagent", "qwen", "cline", "goose", "openhands",
                 "skillpilot", "swe-agent", "goagent", "harness.js", "toolkit", "mathlib")
    ecosystems = ("package.json", "go.mod", "pyproject", "requirements.txt", "cargo", "npm ",
                  "go build", "golang")
    for path in PACKAGE.glob("*.py"):
        if path.name == "policy.py":
            continue  # the registry allowlist is data; the test below checks it has no code
        text = path.read_text().lower()
        assert not [n for n in (*harnesses, *ecosystems) if n in text], path.name


def test_policy_lists_are_data_only():
    assert NetworkPolicy.public().allowed_hosts is None
    restricted = NetworkPolicy.restricted(("Mirror.Example.org.",))
    for host in ("pypi.org", "deb.debian.org", "github.com", "registry-1.docker.io",
                 "mirror.example.org"):
        assert host in restricted.allowed_hosts
    assert "example.com" not in restricted.allowed_hosts
    assert not [h for h in restricted.allowed_hosts if "*" in h or h.startswith(".")]
    assert not re.search(r"^\s*(if|for|match) ", (PACKAGE / "policy.py").read_text(), re.M)
