"""Anonymous fetches of real public repositories from github.com.

Opt-in: ``BENCHY_LIVE_GITHUB=1``. Runs with a temporary HOME and an empty
BENCHY_HOME, so no saved grant, ``gh`` sign-in or git credential can be used.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from benchy import repo_access as ra

pytestmark = pytest.mark.skipif(
    os.environ.get("BENCHY_LIVE_GITHUB") != "1",
    reason="BENCHY_LIVE_GITHUB=1 not set; live GitHub checks skipped",
)

AGENTLESS = "https://github.com/OpenAutoCoder/Agentless"
PINNED = "5ce5888b9f149beaace393957a55ea8ee46c9f71"


@pytest.fixture(autouse=True)
def no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ra, "_gh_token", lambda: pytest.fail("gh must not be used"))


def _resolve(context, url, **kwargs):
    return context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url=url, **kwargs
    )


def test_pinned_commit(context):
    source = _resolve(context, AGENTLESS, commit=PINNED)
    assert source.commit == PINNED
    assert (Path(source.local_path) / "README.md").is_file()


def test_branch_and_tag_links(context):
    branch = _resolve(context, f"{AGENTLESS}/tree/main/agentless")
    assert branch.subdir == "agentless" and len(branch.commit) == 40
    tag = _resolve(context, "https://github.com/pallets/markupsafe/tree/2.1.5")
    assert len(tag.commit) == 40 and (Path(tag.local_path) / "setup.py").is_file()


def test_public_repository_with_a_submodule(context):
    source = _resolve(context, "https://github.com/h2o/picohttpparser")
    checkout = Path(source.local_path)
    assert ra._read_manifest(checkout)["submodules"].keys() == {"picotest"}
    assert (checkout / "picotest" / "picotest.h").is_file()
    assert source.tree_hash == ra.source_tree_hash(checkout)


def test_nonexistent_repository_asks_for_access(context):
    with pytest.raises(ra.RepoAccessRequired) as caught:
        _resolve(context, "https://github.com/OpenAutoCoder/benchy-no-such-repo-3f9a1c")
    assert caught.value.fields["reason"] == "needs_access"
    assert "private or doesn't exist" in caught.value.detail
