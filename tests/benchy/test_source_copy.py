"""Credential and path boundaries for every harness staging route."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchy.execution.base import write_harness
from benchy.execution.factory import DockerGroup
from benchy.execution import harness_image
from benchy.execution.harness_image import prepare_harness_image
from benchy.execution.source_copy import copy_source_tree
from benchy.hashing import hash_tree


@pytest.fixture
def source_tree(tmp_path):
    root = tmp_path / "source"
    nested = root / "package" / "deep"
    nested.mkdir(parents=True)
    (root / ".env").write_text("synthetic")
    for name in (".env.local", "token.key", "id_ed25519", ".npmrc", "credentials.json"):
        (nested / name).write_text("synthetic")
    (nested / ".aws").mkdir()
    (nested / ".aws" / "config").write_text("synthetic")
    executable = nested / "run.sh"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    return root


def assert_clean(root: Path):
    assert sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()) == [
        "package/deep/run.sh"
    ]
    assert (root / "package/deep/run.sh").stat().st_mode & 0o111


def test_process_and_probe_staging_filter_at_every_depth(source_tree, tmp_path):
    write_harness(source_tree, tmp_path / "process")
    copy_source_tree(source_tree, tmp_path / "probe")
    assert_clean(tmp_path / "process")
    assert_clean(tmp_path / "probe")


def test_docker_staging_uses_same_policy(source_tree):
    class Sandbox:
        def copy_in(self, destination, source):
            assert destination == "/opt/benchy-harness"
            assert_clean(Path(source))

    group = DockerGroup(Sandbox(), group_id="g", run_id="r", trial_id="t",
                        recipe_id="p", node_id="n", purpose="agent")
    group.copy_harness(source_tree)


def test_image_build_context_uses_same_policy(source_tree):
    manifest = {
        "name": "local", "version": "1",
        "install": {"kind": "pip", "command": "python -m pip install ."},
    }
    present = set()

    def build(plan, context):
        assert_clean(context / "harness")
        present.add(plan.tag)

    prepared = prepare_harness_image(
        base_image="python:3", manifest=manifest, content_hash="a" * 64,
        source_path=source_tree, image_id=lambda _: "base",
        image_user=lambda _: "", image_exists=present.__contains__, build=build,
    )
    assert not prepared.cache_hit


def test_docker_cache_requires_current_source_filter_policy(monkeypatch, tmp_path):
    tag = "benchy-harness-test"
    label = ""

    def docker(*args, timeout):
        nonlocal label
        if args[0] == "build":
            assert "benchy.source-copy-policy=3" in args
            label = "3"
        else:
            assert args == (
                "image", "inspect", "--format", '{{index .Config.Labels "benchy.source-copy-policy"}}', tag,
            )
        return subprocess.CompletedProcess(args, 0, stdout=label)

    monkeypatch.setattr(harness_image, "_docker", docker)
    assert not harness_image.docker_image_exists(tag)
    harness_image.build_docker_harness_image(SimpleNamespace(tag=tag), tmp_path)
    assert harness_image.docker_image_exists(tag)


def test_links_cannot_escape_or_alias_excluded_files(source_tree, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("synthetic")
    try:
        (source_tree / "outside-link").symlink_to(outside)
        (source_tree / "secret-link").symlink_to(source_tree / ".env")
        (source_tree / "alias.sh").symlink_to(source_tree / "package/deep/run.sh")
        (source_tree / "loop").symlink_to(source_tree, target_is_directory=True)
        os.link(outside, source_tree / "hard-link")
    except OSError as exc:
        pytest.skip(f"filesystem does not support test links: {exc}")
    dest = tmp_path / "copy"
    copy_source_tree(source_tree, dest)
    assert (dest / "alias.sh").read_text() == "#!/bin/sh\n"
    assert not (dest / "alias.sh").is_symlink()
    for name in ("outside-link", "secret-link", "loop", "hard-link"):
        assert not (dest / name).exists()


def test_subdirectory_cannot_escape_source(source_tree, tmp_path):
    with pytest.raises(ValueError):
        copy_source_tree(source_tree, tmp_path / "copy", "../")
    with pytest.raises(ValueError):
        copy_source_tree(source_tree, tmp_path / "copy", ".aws")


def _write(root: Path, files: dict) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def _files(root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}


# Source code whose *name* mentions secrets/credentials: the harness imports it.
_CODE = {
    "secrets.py": "import os\nKEY_ENV = 'ANTHROPIC_API_KEY'\n",
    "src/credentials.ts": "export const load = () => process.env.TOKEN;\n",
    "secret_manager/__init__.py": "from .client import Client\n",
    "secret_manager/client.py": "class Client: pass\n",
    "credentials/provider.go": "package credentials\n",
    "test_secrets.py": "def test_x(): pass\n",
}

# Credential stores: these must never reach a sandbox.
_STORES = (
    "credentials.json", "secrets.yaml", "secrets.yml", "client_secret.json",
    "secrets.toml", "secrets.sh", "config/credentials", "app.secrets", "secrets.tfvars",
    ".credentials.json", "secrets/db_password.txt", "secrets/prod.json",
    "secret_manager/dev.env", "secret_manager/config.ini", ".secrets/token.py",
    "credentials/service.pem", ".env.secrets",
)


def test_source_code_named_like_secrets_is_kept(tmp_path):
    root = _write(tmp_path / "source", _CODE)
    copy_source_tree(root, tmp_path / "copy")
    assert _files(tmp_path / "copy") == set(_CODE)


def test_credential_stores_never_reach_the_sandbox_and_are_recorded_by_name(tmp_path):
    value = "synthetic-store-value"
    root = _write(tmp_path / "source", {**_CODE, **{name: value for name in _STORES}})
    dropped = copy_source_tree(root, tmp_path / "copy")
    assert _files(tmp_path / "copy") == set(_CODE)
    for name in _STORES:
        assert any(name == item or name.startswith(item + "/") for item in dropped), name
    assert not any(value in item for item in dropped)


@pytest.mark.parametrize("literal", [
    "API_KEY = 'sk-" + "a1" * 12 + "'",
    "TOKEN = 'ghp_" + "a1" * 12 + "'",
    "AWS = 'AKIA" + "A1" * 8 + "'",
    "KEY = '''-----BEGIN RSA PRIVATE KEY-----'''",
    "DB_PASSWORD = 'hunter2hunter2'",
    '{"client_secret": "a8f3k2j9d0s1"}',
])
def test_secret_named_code_holding_a_literal_credential_is_dropped(tmp_path, literal):
    root = _write(tmp_path / "source", {"secrets.py": literal + "\n", "main.py": "pass\n"})
    dropped = copy_source_tree(root, tmp_path / "copy")
    assert _files(tmp_path / "copy") == {"main.py"}
    assert dropped == ["secrets.py"]


def test_secret_named_subdirectory_and_links_keep_the_same_policy(tmp_path):
    root = _write(tmp_path / "source", {
        "secrets/db.txt": "synthetic", "secrets/loader.py": "pass\n",
    })
    copy_source_tree(root, tmp_path / "sub", "secrets")
    assert _files(tmp_path / "sub") == {"loader.py"}
    try:
        (root / "config").symlink_to(root / "secrets", target_is_directory=True)
        (root / "alias.py").symlink_to(root / "secrets" / "db.txt")
    except OSError as exc:
        pytest.skip(f"filesystem does not support test links: {exc}")
    copy_source_tree(root, tmp_path / "copy")
    assert _files(tmp_path / "copy") == {"secrets/loader.py", "config/loader.py"}


def test_onboarding_records_dropped_names(context):
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url="fixture://demo-harness",
    )
    root = Path(source.local_path)
    (root / "credentials.json").write_text("synthetic-store-value")
    source.tree_hash = hash_tree(root)
    context.store.save_source(source)
    agent_run, _ = context.onboarding.start_scan(
        source_id=source.source_id, benchmark_family="terminal-bench"
    )
    [step] = [s for s in agent_run.steps if s.name == "source.excluded"]
    assert step.output["names"] == ["credentials.json"]
    saved = context.store.get_agent_run(agent_run.agent_run_id)
    assert any(s.name == "source.excluded" for s in saved.steps)
