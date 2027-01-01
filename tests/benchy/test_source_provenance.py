from __future__ import annotations

import os
import subprocess
import zlib
from pathlib import Path

import pytest

from benchy.errors import ValidationError
from benchy.onboarding.source_git import git_env, materialize_commit, remote_commit
from benchy.setup import SetupService


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def test_local_source_is_exact_commit_in_independent_tree(context, git_repo):
    repo = git_repo("source", {"main.py": "original\n"})
    original = git(repo, "rev-parse", "HEAD")
    (repo / "main.py").write_text("dirty\n")
    (repo / "untracked.py").write_text("untracked\n")
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url=str(repo), commit=original,
    )
    snapshot = Path(source.local_path)
    assert snapshot != repo
    assert (snapshot / "main.py").read_text() == "original\n"
    assert not (snapshot / "untracked.py").exists()
    assert not (snapshot / ".git").exists()
    assert git(repo, "rev-parse", "HEAD") == original
    assert (repo / "main.py").read_text() == "dirty\n"
    assert (repo / "untracked.py").exists()
    (snapshot / "main.py").write_text("tampered\n")
    with pytest.raises(ValidationError, match="recorded hash"):
        context.onboarding.start_scan(source_id=source.source_id)
    second = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url=str(repo), commit=original,
    )
    assert (Path(second.local_path) / "main.py").read_text() == "original\n"


def test_old_commit_does_not_checkout_user_repository(context, git_repo):
    repo = git_repo("history", {"main.py": "first"})
    first = git(repo, "rev-parse", "HEAD")
    (repo / "main.py").write_text("second")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "second")
    second = git(repo, "rev-parse", "HEAD")
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url=f"file://{repo}", commit=first,
    )
    assert source.commit == first
    assert (Path(source.local_path) / "main.py").read_text() == "first"
    assert git(repo, "rev-parse", "HEAD") == second
    assert (repo / "main.py").read_text() == "second"
    with pytest.raises(ValidationError, match="full 40-character"):
        context.onboarding.resolve_source(
            project_id=context.project.project_id, repo_url=str(repo), commit="missing",
        )


@pytest.mark.parametrize("url", [
    "https://user:secret@example.com/repo", "https://secret@example.com/repo",
    "https://example.com/repo?token=secret", "https://example.com/repo#secret",
    "https://example.com:bad/repo", "https://example.com/\nsecret",
    "https://example.com\\@evil.example/repo",
])
def test_credential_urls_rejected_before_events_or_storage(context, url):
    phases = []
    with pytest.raises(ValidationError) as err:
        context.onboarding.resolve_source(
            project_id=context.project.project_id, repo_url=url,
            on_phase=lambda *args: phases.append(args),
        )
    assert not phases
    assert "secret" not in str(err.value)
    with pytest.raises(ValidationError) as setup_err:
        SetupService(context)._validate_repo({"repo_url": url})
    assert "secret" not in str(setup_err.value)


def test_git_objects_are_verified_and_links_rejected(tmp_path, git_repo):
    repo = git_repo("objects", {"file": "original"})
    commit = git(repo, "rev-parse", "HEAD")
    blob = git(repo, "rev-parse", "HEAD:file")
    obj = repo / ".git" / "objects" / blob[:2] / blob[2:]
    obj.chmod(0o644)
    obj.write_bytes(zlib.compress(b"blob 8\0tampered"))
    with pytest.raises(ValidationError, match="hash mismatch"):
        materialize_commit(repo, commit, tmp_path / "corrupt")

    linked = git_repo("linked", {"file": "safe"})
    (linked / "link").symlink_to("/etc/passwd")
    git(linked, "add", "link")
    git(linked, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "link")
    with pytest.raises(ValidationError, match="unsupported entry"):
        materialize_commit(linked, git(linked, "rev-parse", "HEAD"), tmp_path / "linked-tree")


def test_git_environment_keeps_host_config_but_discards_git_overrides(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "!unsafe")
    monkeypatch.setenv("GIT_DIR", "/tmp/wrong")
    env = git_env()
    assert "GIT_CONFIG_COUNT" not in env and "GIT_DIR" not in env
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env.get("HOME") == os.environ.get("HOME")


def test_remote_rewrite_is_rejected_before_network(monkeypatch):
    from benchy.onboarding import source_git

    calls = []

    def fake_git(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, b"https://other.example/repo\n", b"")

    monkeypatch.setattr(source_git, "run_git", fake_git)
    with pytest.raises(ValidationError, match="rewriting"):
        remote_commit("https://example.com/repo", "")
    assert len(calls) == 1 and "--get-url" in calls[0]
