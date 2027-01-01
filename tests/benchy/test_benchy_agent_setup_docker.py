"""Acceptance: repositories that reach ready.

Needs Docker and the network. The scripted model proves the plumbing only.
"""

from __future__ import annotations

import json

import pytest

from agent_setup_helpers import (
    PY_AGENT, NODE_AGENT, GO_AGENT, MONO_AGENT, ADAPTER, README, CONFIG_LINE, SETUP_TOOLS,
    UPSTREAM_KEY, SetupState, agent, assert_ready, evidence, image, make_source, recipe, setup, smoke)
from benchy.execution.factory import docker_available

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")


# -- ready ---------------------------------------------------------------------

def test_python_first_build_fails_then_is_fixed_and_frozen(agent, smoke, tmp_path):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    model = agent([
        ("benchy_list", {}),
        ("benchy_exec", {"command": "ls -a; cat .git/config; cat untracked-secret.txt"}),
        ("benchy_read", {"path": "agent.py", "offset": 1, "limit": 5}),
        recipe(build_steps=[]),
        recipe(),
    ])
    result = setup(source, model, smoke, tmp_path)

    assert_ready(result)
    assert [a["passed"] for a in result.attempts] == [False, True]
    assert "No module named 'requests'" in result.attempts[0]["evidence"]
    assert len(model.requests) == 6  # one agent session saw the failure and continued
    assert {tuple(sorted(t["function"]["name"] for t in r["tools"])) for r in model.requests} == {
        tuple(SETUP_TOOLS)}
    probe = json.dumps(model.requests[2]["messages"])
    assert "UNTRACKED-MARKER" not in probe and "GIT-CREDENTIAL-MARKER" not in probe
    assert smoke.keys == [f"Bearer {UPSTREAM_KEY}"]
    assert UPSTREAM_KEY not in json.dumps(result.to_dict()) + json.dumps(model.requests)


@pytest.mark.parametrize("name,files,submitted", [
    ("node", {"harness.js": NODE_AGENT, "README.md": README}, recipe(
        build_steps=["apt-get update -qq", "apt-get install -y -qq nodejs >/dev/null"],
        run_command="node {harness_dir}/harness.js {instruction}", base_url_env="API_URL",
        api_key_env="API_KEY", model_env="API_MODEL",
        evidence=evidence("harness.js", "process.argv[2]", "process.env.API_URL"))),
    ("golang", {"main.go": GO_AGENT, "go.mod": "module goagent\n\ngo 1.19\n", "README.md": README},
     recipe(build_steps=["apt-get update -qq", "apt-get install -y -qq golang-go >/dev/null",
                         "go build -trimpath -o bin/goagent ."],
            run_command="{harness_dir}/bin/goagent {instruction}", base_url_env="GO_BASE",
            api_key_env="GO_KEY", model_env="GO_MODEL",
            evidence=evidence("main.go", "os.Args[1]", 'os.Getenv("GO_BASE")'))),
    ("monorepo", {"apps/agent/main.py": MONO_AGENT, "README.md": README,
                  "packages/toolkit/toolkit.py":
                      "def apply(action):\n    open(action['path'], 'w').write(action['content'])\n",
                  "packages/toolkit/pyproject.toml":
                      "[project]\nname = 'toolkit'\nversion = '1'\n[build-system]\n"
                      "requires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
                      "[tool.setuptools]\npy-modules = ['toolkit']\n"},
     recipe(build_steps=["pip install --quiet ./packages/toolkit"],
            run_command="/opt/benchy-adapter/run {instruction}", base_url_env="OPENAI_API_BASE",
            api_key_env="OPENAI_API_KEY", model_env="BENCHY_MODEL",
            adapter_files={"run": ADAPTER},
            evidence=evidence("apps/agent/main.py", "sys.argv[2]", 'config["endpoint"]'))),
], ids=["node", "go", "monorepo-adapter"])
def test_other_languages_and_layouts_reach_ready(agent, smoke, tmp_path, name, files, submitted):
    source = make_source(tmp_path, files, name)
    result = setup(source, agent([("benchy_list", {}), submitted]), smoke, tmp_path)
    assert_ready(result)


