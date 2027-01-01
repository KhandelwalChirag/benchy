"""Acceptance: continuing, restarting and cancelling a setup.

Needs Docker and the network. The scripted model proves the plumbing only.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import threading
import time

import pytest

from agent_setup_helpers import (
    PY_AGENT, README, SetupState, SourceRepo, agent, assert_ready, containers, image, leftovers,
    make_source, recipe, setup, smoke)
from benchy.execution.factory import docker_available

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")


# -- continuing ------------------------------------------------------------------

def test_failed_session_continues_with_a_hint(agent, smoke, tmp_path):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    first = setup(source, agent([recipe(build_steps=[]), "I am stuck."]), smoke, tmp_path)
    assert first.state is SetupState.FAILED and "without submit_result" in first.reason
    assert "No module named" in first.blocker

    model = agent([recipe()])
    second = setup(source, model, smoke, tmp_path, setup_id=first.setup_id,
                   hint="it needs the requests package")
    assert_ready(second)
    assert len(second.attempts) == 2 and second.hints == ["it needs the requests package"]
    told = json.dumps(model.requests[0]["messages"])
    assert "it needs the requests package" in told and "No module named" in told
    # A ready setup is returned as it is.
    assert setup(source, agent([]), smoke, tmp_path, setup_id=first.setup_id).state is SetupState.READY


KILLED = """
import sys
sys.path[:0] = {path!r}
from benchy.agent_host import Limits
from benchy.agent_setup import run_setup
import agent_setup_helpers as t
import pathlib
tmp = pathlib.Path({tmp!r})
source = t.make_source(tmp, {{"agent.py": t.PY_AGENT, "README.md": t.README}}, "killed")
model = t.FakeModel(lambda turn, m: ("benchy_exec", {{"command": "sleep 300"}}))
run_setup(source, agent_gateway=model.gateway(), smoke_gateway=t.SmokeModel().gateway,
          state_dir=tmp / "state", setup_id={sid!r}, limits=Limits(exec_timeout_s=400),
          tasks=[t.SmokeTask()], network_policy=t.NetworkPolicy.public())
"""


def test_a_killed_process_can_restart_cleanly(agent, smoke, tmp_path):
    sid = f"set-killtest-{time.time_ns()}"
    script = KILLED.format(path=[p for p in sys.path if p], tmp=str(tmp_path), sid=sid)
    child = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    try:
        for _ in range(600):
            running = containers.docker("top", f"benchy-setup-{sid}-work-1").stdout
            if b"sleep 300" in running:
                break
            time.sleep(0.2)
        else:
            pytest.fail("the child never reached its command")
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()
    assert leftovers(sid), "expected orphans after SIGKILL"
    state = json.loads((tmp_path / "state" / sid / "state.json").read_text())
    assert state["state"] == "running"

    source = SourceRepo(source_id="src-killed", project_id="p",
                        repo_url="https://example.com/x/killed", local_path=str(tmp_path / "killed"),
                        commit=subprocess.run(["git", "-C", str(tmp_path / "killed"), "rev-parse", "HEAD"],
                                              capture_output=True, text=True, check=True).stdout.strip())
    result = setup(source, agent([recipe()]), smoke, tmp_path, setup_id=sid)
    assert_ready(result)


def test_cancel_during_the_clean_check(agent, smoke, tmp_path):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    cancel = threading.Event()
    cancel_id = f"set-cancel-{time.time_ns()}"

    def watch():
        for _ in range(600):
            found = containers.docker("ps", "-q", "--filter", "label=benchy.purpose=check-build",
                                      "--filter", f"label={containers.SETUP_LABEL}={cancel_id}")
            if found.stdout.strip():
                return cancel.set()
            time.sleep(0.2)

    threading.Thread(target=watch, daemon=True).start()
    started = time.monotonic()
    result = setup(source, agent([recipe(build_steps=["sleep 600"])]), smoke, tmp_path, cancel=cancel,
                   setup_id=cancel_id)
    assert result.state is SetupState.FAILED and "cancelled" in result.reason
    assert time.monotonic() - started < 120


def test_a_tool_call_longer_than_five_minutes_is_waited_for(agent, smoke, tmp_path):
    """The clean check runs inside submit_result, past the 60 s MCP and 300 s HTTP timeouts."""
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    model = agent([recipe(build_steps=["sleep 160", "pip install --quiet requests"])])
    result = setup(source, model, smoke, tmp_path)
    assert_ready(result)
    assert result.agent["duration_s"] > 320 and len(result.attempts) == 1
