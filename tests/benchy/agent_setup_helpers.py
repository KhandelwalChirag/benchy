"""Shared by the agent-setup acceptance files: synthetic harnesses and scripted models."""

from __future__ import annotations

import json
import re
import subprocess
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from benchy.agent_host import Limits, opencode
from benchy.agent_setup import NetworkPolicy, SetupState, SmokeTask, containers, run_setup
from benchy.domain import ModelRef, SourceRepo
from benchy.gateway import Gateway, GatewayConfig
from test_benchy_agent_host_opencode import BENCHY_TOOLS, UPSTREAM_KEY, FakeModel

SETUP_TOOLS = sorted(
    set(BENCHY_TOOLS) | {f"benchy_{n}" for n in ("reset_sandbox", "cannot_benchmark", "give_up")})

# -- synthetic harnesses -------------------------------------------------------

README = "# tool\n\nRun `agent.py \"<task>\"`. It is non-interactive and exits when done.\n"
CONFIG_LINE = 'BASE = os.environ["LLM_BASE_URL"]'

PY_AGENT = textwrap.dedent('''\
    import json, os, sys
    import requests

    BASE = os.environ["LLM_BASE_URL"]
    KEY = os.environ["LLM_KEY"]
    MODEL = os.environ["LLM_MODEL"]

    reply = requests.post(BASE + "/chat/completions", timeout=60,
        headers={"Authorization": "Bearer " + KEY},
        json={"model": MODEL, "messages": [{"role": "user", "content": sys.argv[1]}]})
    reply.raise_for_status()
    action = json.loads(reply.json()["choices"][0]["message"]["content"])
    open(action["path"], "w").write(action["content"])
''')

NODE_AGENT = textwrap.dedent('''\
    const fs = require('fs');
    (async () => {
      const reply = await fetch(process.env.API_URL + '/chat/completions', {method: 'POST',
        headers: {'authorization': 'Bearer ' + process.env.API_KEY, 'content-type': 'application/json'},
        body: JSON.stringify({model: process.env.API_MODEL,
          messages: [{role: 'user', content: process.argv[2]}]})});
      if (!reply.ok) process.exit(1);
      const action = JSON.parse((await reply.json()).choices[0].message.content);
      fs.writeFileSync(action.path, action.content);
    })();
''')

GO_AGENT = textwrap.dedent('''\
    package main

    import (
    \t"bytes"
    \t"encoding/json"
    \t"net/http"
    \t"os"
    )

    func main() {
    \tbody, _ := json.Marshal(map[string]any{"model": os.Getenv("GO_MODEL"),
    \t\t"messages": []map[string]string{{"role": "user", "content": os.Args[1]}}})
    \treq, _ := http.NewRequest("POST", os.Getenv("GO_BASE")+"/chat/completions", bytes.NewReader(body))
    \treq.Header.Set("Authorization", "Bearer "+os.Getenv("GO_KEY"))
    \treply, err := http.DefaultClient.Do(req)
    \tif err != nil || reply.StatusCode != 200 {
    \t\tos.Exit(1)
    \t}
    \tvar data struct{ Choices []struct{ Message struct{ Content string } } }
    \tjson.NewDecoder(reply.Body).Decode(&data)
    \tvar action struct{ Path, Content string }
    \tjson.Unmarshal([]byte(data.Choices[0].Message.Content), &action)
    \tos.WriteFile(action.Path, []byte(action.Content), 0o644)
    }
''')

# Monorepo: the agent package needs a sibling library and reads only a config file.
MONO_AGENT = textwrap.dedent('''\
    import json, sys, urllib.request
    from toolkit import apply

    config = json.load(open(sys.argv[1]))
    request = urllib.request.Request(config["endpoint"] + "/chat/completions",
        headers={"Authorization": "Bearer " + config["secret"], "Content-Type": "application/json"},
        data=json.dumps({"model": config["model"],
                         "messages": [{"role": "user", "content": sys.argv[2]}]}).encode())
    reply = json.load(urllib.request.urlopen(request, timeout=60))
    apply(json.loads(reply["choices"][0]["message"]["content"]))
''')

ADAPTER = textwrap.dedent('''\
    #!/bin/sh
    printf '{"endpoint":"%s","secret":"%s","model":"%s"}' "$OPENAI_API_BASE" "$OPENAI_API_KEY" "$BENCHY_MODEL" > /tmp/agent.json
    exec python3 /opt/benchy-harness/apps/agent/main.py /tmp/agent.json "$1"
''')


def make_source(tmp_path: Path, files: dict[str, str], name: str = "tool") -> SourceRepo:
    repo = tmp_path / name
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "init"], check=True)
    # Untracked files and repository credentials must never reach a sandbox.
    (repo / "untracked-secret.txt").write_text("UNTRACKED-MARKER")
    with (repo / ".git" / "config").open("a") as config:
        config.write("[credential]\n\thelper = GIT-CREDENTIAL-MARKER\n")
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return SourceRepo(source_id=f"src-{name}", project_id="p", repo_url=f"https://example.com/x/{name}",
                      commit=head.stdout.strip(), local_path=str(repo))


class SmokeModel:
    """Stands in for the benchmark model: does what the instruction asks."""

    def __init__(self):
        self.requests: list[dict] = []
        self.keys: list[str] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(body)
                outer.keys.append(self.headers.get("Authorization", ""))
                asked = re.search(r"file named (\S+) .*exactly this text: (\S+)",
                                  body["messages"][-1]["content"])
                path, text = (asked[1], asked[2]) if asked else ("answer.txt", "a benchmark task")
                content = json.dumps({"path": path, "content": text})
                payload = json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": content}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def gateway(self) -> Gateway:
        return Gateway(GatewayConfig(
            run_id="setup", trial_id="smoke",
            model=ModelRef(endpoint_id="e", model_id="cheap-model"),
            upstream_base_url=f"http://127.0.0.1:{self.server.server_address[1]}/v1",
            upstream_api_key=UPSTREAM_KEY))


@pytest.fixture(scope="module", autouse=True)
def image():
    try:
        opencode.OpenCodeAdapter().ensure_image()
    except RuntimeError as exc:
        pytest.skip(f"agent image unavailable (network?): {exc}")


@pytest.fixture
def smoke():
    model = SmokeModel()
    yield model
    model.server.shutdown()


@pytest.fixture
def agent():
    models = []

    def make(steps):
        models.append(FakeModel(lambda turn, _m: steps[turn] if turn < len(steps) else "done"))
        return models[-1]

    yield make
    for model in models:
        model.close()


def setup(source, model, smoke, tmp_path, **kwargs):
    kwargs.setdefault("limits", Limits(wall_time_s=900, exec_timeout_s=60))
    kwargs.setdefault("tasks", [SmokeTask()])
    kwargs.setdefault("network_policy", NetworkPolicy.public())
    result = run_setup(source, agent_gateway=model.gateway(), smoke_gateway=smoke.gateway,
                       state_dir=tmp_path / "state", **kwargs)
    assert leftovers(result.setup_id) == [], "containers, networks or images left behind"
    return result


def leftovers(setup_id):
    match = f"label={containers.SETUP_LABEL}={setup_id}"
    found = []
    for listing in (["ps", "-aq"], ["network", "ls", "-q"], ["images", "-q"]):
        found += containers.docker(*listing, "--filter", match).stdout.decode().split()
    return found


def evidence(file, run_quote, model_quote=None, headless_quote=None):
    return [{"claim": "run_command", "file": file, "quote": run_quote},
            {"claim": "model_settings", "file": file, "quote": model_quote or run_quote},
            {"claim": "non_interactive", "file": "README.md", "quote": headless_quote or "non-interactive"}]


def recipe(**changes):
    base = {
        "base_image": "python:3.12-slim",
        "build_steps": ["pip install --quiet requests"],
        "run_command": "python3 {harness_dir}/agent.py {instruction}",
        "api": "openai-chat", "base_url_env": "LLM_BASE_URL", "api_key_env": "LLM_KEY",
        "model_env": "LLM_MODEL", "evidence": evidence("agent.py", "sys.argv[1]", CONFIG_LINE),
    }
    return ("benchy_submit_result", {**base, **changes})


def assert_ready(result):
    assert result.state is SetupState.READY, (result.reason, result.blocker, result.agent,
                                              [a["evidence"] for a in result.attempts])
    checks = {c["id"]: c["status"] for c in result.gate_report["checks"]}
    assert set(checks.values()) == {"pass"}
    assert result.manifest["status"] == "frozen" and result.manifest["content_hash"]


