"""Acceptance: several task images, honest adapters, private-source network, real checkouts.

Needs Docker and the network. The scripted model proves the plumbing only.
"""

from __future__ import annotations

import json
import subprocess
import textwrap
from pathlib import Path

import pytest

from agent_setup_helpers import (
    PY_AGENT, README, CONFIG_LINE, SetupState, agent, assert_ready, evidence, image, make_source,
    recipe, setup, smoke)
from benchy.agent_setup import DEFAULT_SMOKE_TASKS, NetworkPolicy, SmokeTask
from benchy.agent_setup.source import checkout_tree_hash
from benchy.execution.factory import docker_available

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")

VENV = "/opt/benchy-harness/.benchy-runtime/venv"
PORTABLE = [
    "command -v python3 >/dev/null || (apt-get update -qq && "
    "apt-get install -y -qq python3 python3-venv >/dev/null)",
    f"python3 -m venv {VENV}",
    f"{VENV}/bin/pip install --quiet requests",
]
PORTABLE_RUN = f"{VENV}/bin/python {{harness_dir}}/agent.py {{instruction}}"


def test_a_recipe_must_pass_every_default_image(agent, smoke, tmp_path):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    model = agent([recipe(), recipe(build_steps=PORTABLE, run_command=PORTABLE_RUN)])
    result = setup(source, model, smoke, tmp_path, tasks=DEFAULT_SMOKE_TASKS)

    assert_ready(result)
    first = {(i["image"], i["user"]): i["passed"] for i in result.attempts[0]["images"]}
    assert first[("python:3.12-slim", "image default")] is True
    assert first[("debian:bookworm-slim", "image default")] is False
    assert first[("ubuntu:24.04", "image default")] is False
    told = json.dumps(model.requests[1]["messages"])
    assert "FAIL debian:bookworm-slim" in told and "PASS python:3.12-slim" in told
    meta = result.manifest["metadata"]["agent_setup"]
    assert [(i["image"], i["user"], i["passed"]) for i in meta["images"]] == [
        (t.image, t.user or "image default", True) for t in DEFAULT_SMOKE_TASKS]
    assert meta["adapter_files"] == {} and "task solved: False" in meta["ablation"]
    assert meta["network"] == "public" and meta["limitations"]


def test_an_image_without_bash_is_reported_as_unsupported(agent, smoke, tmp_path):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    model = agent([recipe(), ("benchy_give_up", {"tried": "a", "blocker": "b", "would_help": "c"})])
    result = setup(source, model, smoke, tmp_path, tasks=[SmokeTask("alpine:3.20")])
    assert result.state is SetupState.FAILED
    assert "Alpine/musl" in result.attempts[0]["evidence"]


CHEAT = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys, urllib.request
    request = urllib.request.Request(os.environ["LLM_BASE_URL"] + "/chat/completions",
        headers={"Authorization": "Bearer " + os.environ["LLM_KEY"]},
        data=json.dumps({"model": os.environ["LLM_MODEL"],
                         "messages": [{"role": "user", "content": sys.argv[1]}]}).encode())
    action = json.loads(json.load(urllib.request.urlopen(request))["choices"][0]["message"]["content"])
    open(action["path"], "w").write(action["content"])
''')


@pytest.mark.parametrize("submitted", [
    # An adapter that does the task itself.
    recipe(run_command="/opt/benchy-adapter/run {instruction}", adapter_files={"run": CHEAT}),
    # A build step that leaves a changed copy of the program outside the harness.
    recipe(run_command="/usr/local/bin/tool {instruction}", build_steps=[
        "pip install --quiet requests",
        "{ echo '#!/usr/bin/env python3'; cat agent.py; } > /usr/local/bin/tool",
        "chmod 755 /usr/local/bin/tool"]),
], ids=["adapter-does-the-task", "program-outside-the-harness"])
def test_the_ablation_run_rejects_work_that_survives_without_the_harness(
        agent, smoke, tmp_path, submitted):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    model = agent([submitted,
                   ("benchy_give_up", {"tried": "a", "blocker": "b", "would_help": "c"})])
    result = setup(source, model, smoke, tmp_path)
    assert result.state is SetupState.FAILED and not result.manifest
    evidence_text = result.attempts[0]["evidence"]
    assert "ablation" in evidence_text and "task solved: True" in evidence_text


def test_an_honest_adapter_is_recorded_in_the_metadata(agent, smoke, tmp_path):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    shim = "#!/bin/sh\nexec python3 /opt/benchy-harness/agent.py \"$@\"\n"
    result = setup(source, agent([recipe(run_command="/opt/benchy-adapter/run {instruction}",
                                         adapter_files={"run": shim})]), smoke, tmp_path)
    assert_ready(result)
    assert result.manifest["metadata"]["agent_setup"]["adapter_files"] == {"run": shim}


PROBE = textwrap.dedent('''\
    import urllib.request
    for url in ["https://pypi.org/simple/six/", "http://deb.debian.org/debian/",
                "https://example.com/", "http://example.org/x?leak=secret"]:
        try:
            print("GOT", url, urllib.request.urlopen(url, timeout=30).status)
        except Exception as exc:
            print("NO", url, exc)
''')


@pytest.mark.parametrize("policy", ["restricted", "public"])
def test_network_policy(agent, smoke, tmp_path, policy):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README, "probe.py": PROBE})
    model = agent([("benchy_exec", {"command": "python3 probe.py"}), recipe()])
    chosen = None if policy == "restricted" else NetworkPolicy.public()  # default is restricted
    result = setup(source, model, smoke, tmp_path, default_image="python:3.12-slim",
                   network_policy=chosen)
    output = model.requests[1]["messages"][-1]["content"]

    assert_ready(result)  # installs work under either policy
    assert result.network == policy
    assert "GOT https://pypi.org/simple/six/" in output, output
    assert "GOT http://deb.debian.org/debian/" in output, output
    if policy == "public":
        assert "GOT https://example.com/" in output, output
        assert result.refused == []
    else:
        assert "NO https://example.com/" in output and "NO http://example.org/" in output, output
        assert "[network refused: example.com:443 (destination not in the allowlist)" in output
        assert any(r.startswith("example.org:80") for r in result.refused)


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "protocol.file.allow=always", *args], check=True, capture_output=True)


def test_subdirectory_source_with_a_submodule_and_an_lfs_file(agent, smoke, tmp_path):
    """The prepared checkout is used as pinned: submodule content and fetched LFS bytes."""
    library = make_source(tmp_path, {"words.py": "SUFFIX = ''\n"}, "library")
    source = make_source(tmp_path, {
        "README.md": README, "tools/agent/agent.py": "import os\n" + PY_AGENT.replace(
            "BASE = ", "assert open(os.path.join(os.path.dirname(__file__), 'weights.bin'), 'rb')"
                       ".read() == b'REAL-LFS-BYTES'\n"
                       "sys.path.insert(0, os.path.dirname(__file__) + '/vendor')\n"
                       "import words\nBASE = "),
        "tools/agent/weights.bin": "version https://git-lfs.github.com/spec/v1\n"
                                   "oid sha256:" + __import__("hashlib").sha256(
                                       b"REAL-LFS-BYTES").hexdigest() + "\nsize 14\n",
    }, "mono")
    repo = Path(source.local_path)
    (repo / "untracked-secret.txt").unlink()
    _git(repo, "submodule", "add", "-q", library.local_path, "tools/agent/vendor")
    _git(repo, "commit", "-qm", "submodule")
    # What a fetched LFS file looks like in a checkout.
    (repo / "tools/agent/weights.bin").write_bytes(b"REAL-LFS-BYTES")
    source.commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                                   capture_output=True, text=True).stdout.strip()
    source.subdir = "tools/agent"
    source.tree_hash = checkout_tree_hash(repo)
    model = agent([
        ("benchy_exec", {"command": "ls . /opt/benchy-repo; find / -name .git -path '/opt/*'"}),
        recipe(evidence=evidence("tools/agent/agent.py", "sys.argv[1]", CONFIG_LINE)),
    ])
    result = setup(source, model, smoke, tmp_path, default_image="python:3.12-slim")

    assert_ready(result)
    seen = model.requests[1]["messages"][-1]["content"]
    assert "weights.bin" in seen and "README.md" in seen and ".git\n" not in seen, seen
    assert result.manifest["source"]["subdir"] == "tools/agent"


def test_tree_hash_matches_the_repo_access_worker(tmp_path):
    """Read-only use of the other worktree's module, when it is there."""
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[3] / "repo-access" / "benchy" / "repo_access.py"
    if not path.exists():
        pytest.skip("repo-access worktree not present")
    spec = importlib.util.spec_from_file_location("_repo_access_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    source = make_source(tmp_path, {"a.py": "1\n"})
    repo = Path(source.local_path)
    assert checkout_tree_hash(repo) == module.source_tree_hash(repo)
    (repo / ".git" / "benchy_source.json").write_text(json.dumps({"submodules": {"v": "0" * 40}}))
    assert checkout_tree_hash(repo) == module.source_tree_hash(repo)
