"""The real-trial driver, against scripted models only."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

from agent_setup_helpers import (
    PY_AGENT, README, UPSTREAM_KEY, agent, image, make_source, recipe)
from benchy.agent_setup.source import checkout_tree_hash
from benchy.execution.factory import docker_available

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "agent_setup_trial.py"
spec = importlib.util.spec_from_file_location("agent_setup_trial", SCRIPT)
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)


def prepared(tmp_path, monkeypatch, url_of_model):
    source = make_source(tmp_path, {"agent.py": PY_AGENT, "README.md": README})
    monkeypatch.setenv("T_URL", url_of_model)
    monkeypatch.setenv("T_MODEL", "scripted")
    monkeypatch.setenv("T_KEY", UPSTREAM_KEY)

    def fetch(url, commit, subdir, repos_dir, home):
        source.tree_hash = checkout_tree_hash(source.local_path)
        return source, False

    argv = ["--url", "https://github.com/o/tool", "--commit", source.commit,
            "--base-url-env", "T_URL", "--model-env", "T_MODEL", "--api-key-env", "T_KEY",
            "--input-usd-per-1m", "1", "--output-usd-per-1m", "2", "--max-usd", "1",
            "--smoke-image", "python:3.12-slim", "--out", str(tmp_path / "out")]
    return argv, fetch


def everything_written(tmp_path, capsys):
    out = capsys.readouterr()
    text = out.out + out.err
    for path in (tmp_path / "out").rglob("*"):
        if path.is_file():
            text += path.read_bytes().decode("utf-8", "replace")
    return text


def test_dry_run_makes_no_model_call(agent, tmp_path, monkeypatch, capsys):
    model = agent([])
    argv, fetch = prepared(tmp_path, monkeypatch,
                           f"http://127.0.0.1:{model.server.server_address[1]}/v1")
    assert driver.main([*argv, "--dry-run"], fetch=fetch) == 0
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    assert summary["status"] == "dry_run" and summary["calls"] == 0 and summary["files"] == 2
    assert model.requests == []
    assert UPSTREAM_KEY not in everything_written(tmp_path, capsys)


def test_a_full_run_is_capped_summarised_and_keeps_the_key_out(
        agent, tmp_path, monkeypatch, capsys):
    # One endpoint serves both roles: the scripted agent streams, the harness does not.
    import io

    from test_benchy_agent_host_opencode import FakeModel

    turns: list[int] = []

    def script(_turn, _messages):
        turns.append(1)
        return recipe() if len(turns) == 1 else "done"

    model = FakeModel(script)
    seen: list[dict] = []
    Streaming = model.server.RequestHandlerClass

    class Both(Streaming):
        def do_POST(self):  # noqa: N802
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw)
            seen.append(body)
            if body.get("stream"):
                self.rfile = io.BytesIO(raw)
                return super().do_POST()
            words = body["messages"][-1]["content"].split()
            action = json.dumps({"path": words[4], "content": words[-1]})
            payload = json.dumps({"choices": [{"message": {"content": action}}],
                                  "usage": {"prompt_tokens": 10, "completion_tokens": 5}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    model.server.RequestHandlerClass = Both
    try:
        argv, fetch = prepared(tmp_path, monkeypatch,
                               f"http://127.0.0.1:{model.server.server_address[1]}/v1")
        code = driver.main(argv, fetch=fetch)
        summary = json.loads((tmp_path / "out" / "summary.json").read_text())
        written = everything_written(tmp_path, capsys)
    finally:
        model.close()
    assert code == 0 and summary["status"] == "ready", summary
    assert summary["calls"] == len(seen) and summary["transcripts"]
    assert summary["cost_status"] == "KNOWN" and summary["cost_usd"] > 0
    assert UPSTREAM_KEY not in written


@pytest.mark.parametrize("cap", [["--max-calls", "1"], ["--max-prompt-tokens", "10"],
                                 ["--max-usd", "0.000001"]], ids=["calls", "tokens", "usd"])
def test_caps_stop_calls_before_they_are_made(agent, tmp_path, monkeypatch, capsys, cap):
    model = agent([("benchy_list", {}), ("benchy_list", {})])
    argv, fetch = prepared(tmp_path, monkeypatch,
                           f"http://127.0.0.1:{model.server.server_address[1]}/v1")
    assert driver.main([*argv, *cap, "--max-wall-seconds", "200"], fetch=fetch) == 1
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    # The gateway refuses, or the session's own call limit stops the agent first.
    assert summary["status"] == "failed"
    assert summary["refused_by_caps"] or "limit" in summary["reason"], summary
    assert len(model.requests) == summary["calls"] <= (1 if cap[0] == "--max-calls" else 0)
    assert UPSTREAM_KEY not in everything_written(tmp_path, capsys)


def test_a_key_echoed_by_the_endpoint_is_redacted(tmp_path, monkeypatch, capsys):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.dumps({"error": {"message": "bad key " + UPSTREAM_KEY}}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        argv, fetch = prepared(tmp_path, monkeypatch,
                               f"http://127.0.0.1:{server.server_address[1]}/v1")
        assert driver.main([*argv, "--max-wall-seconds", "200"], fetch=fetch) == 1
    finally:
        server.shutdown()
    written = everything_written(tmp_path, capsys)
    assert UPSTREAM_KEY not in written and "bad key <redacted>" in written


def test_a_call_that_dies_upstream_is_charged_and_cost_is_unknown():
    import socket
    import threading

    listener = socket.create_server(("127.0.0.1", 0))

    def hang_up():
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.close()

    threading.Thread(target=hang_up, daemon=True).start()
    gateway = driver.CappedGateway(driver.GatewayConfig(
        run_id="r", trial_id="t",
        model=driver.ModelRef(endpoint_id="e", model_id="m", price_known=True,
                              input_per_1m=1.0, output_per_1m=1.0),
        upstream_base_url=f"http://127.0.0.1:{listener.getsockname()[1]}/v1",
        upstream_api_key=UPSTREAM_KEY), max_calls=5)
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "x" * 400}]}).encode()
    with pytest.raises(Exception):
        gateway.forward("POST", "/v1/chat/completions", {}, body)
    assert gateway.calls == 1 and gateway.lost_calls == 1
    assert gateway.unreported[0] > 0 and gateway.unreported[1] > 0
    listener.close()


def test_public_clone_checks_out_the_commit_with_its_submodule(tmp_path):
    library = make_source(tmp_path, {"lib.txt": "LIB\n"}, "library")
    source = make_source(tmp_path, {"a.txt": "A\n"}, "tool")

    def git(*args):
        subprocess.run(["git", "-C", source.local_path, "-c", "user.name=t", "-c",
                        "user.email=t@example.com", "-c", "protocol.file.allow=always", *args],
                       check=True, capture_output=True)

    git("submodule", "add", "-q", library.local_path, "vendor")
    git("commit", "-qm", "sub")
    commit = subprocess.run(["git", "-C", source.local_path, "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    remote = tmp_path / "served" / "o"
    remote.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", "--bare", source.local_path, str(remote / "tool.git")],
                   check=True)
    fetched, private = driver.fetch_source(
        "https://github.com/o/tool", commit, ".", tmp_path / "repos", tmp_path / "home",
        git_base=f"file://{tmp_path}/served", protocols=("file",))
    assert not private and fetched.commit == commit
    assert (Path(fetched.local_path) / "vendor" / "lib.txt").read_text() == "LIB\n"
