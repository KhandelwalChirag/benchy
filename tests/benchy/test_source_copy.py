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
            assert "benchy.source-copy-policy=2" in args
            label = "2"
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
