"""The trial gateway spends the user's key only for the holder of its token."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from benchy.artifacts import ArtifactStore
from benchy.domain import ModelRef
from benchy.execution.factory import GroupManager, docker_available
from benchy.gateway import Gateway, GatewayConfig


class _Upstream(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.path, dict(self.headers.items()), body))
        payload = json.dumps(
            {"choices": [{"message": {"content": "ok"}}],
             "usage": {"prompt_tokens": 3, "completion_tokens": 1}}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


@pytest.fixture
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    server.seen = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _gateway(upstream, tmp_path, *, key="upstream-key", **config):
    return Gateway(
        GatewayConfig(
            run_id="run_auth",
            trial_id="trial_auth",
            model=ModelRef(endpoint_id="mep", model_id="m", price_known=True),
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            upstream_api_key=key,
            log_path=tmp_path / "gateway.jsonl",
            transcript_path=tmp_path / "transcript.jsonl",
            **config,
        )
    )


def _call(url, headers, *, content="hi", method="POST"):
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": content}]})
    request = urllib.request.Request(
        url,
        data=body.encode() if method == "POST" else None,
        method=method,
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def test_each_gateway_gets_its_own_token(upstream, tmp_path):
    first, second = _gateway(upstream, tmp_path), _gateway(upstream, tmp_path)
    assert first.token != second.token and len(first.token) > 40


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"x-api-key": "wrong"},
     {"Authorization": "Bearer benchy-gateway"}],
    ids=["none", "wrong-bearer", "wrong-x-api-key", "old-placeholder"],
)
def test_unauthenticated_calls_cost_nothing(upstream, tmp_path, headers):
    gateway = _gateway(upstream, tmp_path)
    url = gateway.start()
    try:
        assert _call(url + "/chat/completions", headers) == 401
        assert _call(url + "/models", headers, method="GET") == 401
    finally:
        gateway.stop()
    assert upstream.seen == []
    assert gateway.stats.calls == 0
    assert not (tmp_path / "gateway.jsonl").exists()


@pytest.mark.parametrize("style", ["bearer", "x-api-key"])
@pytest.mark.parametrize("key", ["upstream-key", ""])
def test_token_is_accepted_and_never_travels_on_or_persists(upstream, tmp_path, style, key):
    gateway = _gateway(upstream, tmp_path, key=key)
    token = gateway.token
    headers = (
        {"Authorization": f"Bearer {token}"} if style == "bearer" else {"x-api-key": token}
    )
    url = gateway.start()
    try:
        # the harness also echoes its key into the prompt
        assert _call(url + "/chat/completions", headers, content=f"my key is {token}") == 200
    finally:
        gateway.stop()
    path, sent, body = upstream.seen[0]
    sent = {k.lower(): v for k, v in sent.items()}
    assert token not in path + json.dumps(sent) + body.decode()
    assert sent.get("authorization") == (f"Bearer {key}" if key else None)
    assert "x-api-key" not in sent
    for name in ("gateway.jsonl", "transcript.jsonl"):
        assert token not in (tmp_path / name).read_text()


def test_in_process_forward_needs_no_token(upstream, tmp_path):
    gateway = _gateway(upstream, tmp_path)
    status, *_ = gateway.forward(
        "POST", "/v1/chat/completions", {}, b'{"model":"m","messages":[]}'
    )
    assert status == 200 and len(upstream.seen) == 1


def test_token_is_redacted_from_events_and_artifacts(context, upstream, tmp_path):
    gateway = _gateway(upstream, tmp_path)
    token = gateway.token
    context.store.append_event("run_auth", "sandbox.log", {"chunk": f"key={token}\n"})
    event = context.store.list_events("run_auth")[-1]
    assert token not in event.data["chunk"] and "[redacted]" in event.data["chunk"]
    assert token not in context.settings.run_events_path("run_auth").read_text()
    store = ArtifactStore(context.settings)
    artifact = store.put_text(f"+OPENAI_API_KEY={token}\n", "patch.diff")
    assert token not in store.get_text(artifact.sha256)


def test_onboarding_and_trials_hand_the_harness_the_token(context, run_factory, monkeypatch):
    started: list[Gateway] = []
    real_start = Gateway.start

    def spy(self):
        started.append(self)
        return real_start(self)

    monkeypatch.setattr(Gateway, "start", spy)
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    assert context.store.list_trials(run.run_id)[0].verdict.value == "PASS"
    assert started
    leaked = [g.token for g in started]
    stored = [p for p in context.settings.home.rglob("*") if p.is_file()]
    assert not [
        str(p) for p in stored if any(t.encode() in p.read_bytes() for t in leaked)
    ]


@pytest.mark.skipif(not docker_available(), reason="Docker is not available")
def test_real_container_reaches_the_gateway_only_with_the_token(context, upstream, tmp_path):
    bind, advertise = GroupManager(context.settings, context.store, runtime="docker").gateway_bind()
    gateway = _gateway(upstream, tmp_path, bind_host=bind, advertise_host=advertise)
    url = gateway.start() + "/chat/completions"
    probe = (
        "import socket,sys,time,urllib.parse,urllib.request,urllib.error\n"
        "u=urllib.parse.urlsplit(sys.argv[1])\n"
        "for i in range(8):\n"
        "    try:\n"
        "        socket.create_connection((u.hostname,u.port or 80),timeout=5).close(); break\n"
        "    except OSError as e:\n"
        "        last=e\n"
        "        if i<7: time.sleep(0.5)\n"
        "else: sys.exit('gateway never accepted a TCP connection after 8 tries: %s' % last)\n"
        "for auth in (None, sys.argv[2]):\n"
        "    h={'Content-Type':'application/json'}\n"
        "    if auth: h['Authorization']='Bearer '+auth\n"
        "    r=urllib.request.Request(sys.argv[1], data=b'{\"model\":\"m\",\"messages\":[]}', headers=h)\n"
        "    try: print(urllib.request.urlopen(r, timeout=20).status)\n"
        "    except urllib.error.HTTPError as e: print(e.code)\n"
    )
    from benchy.kernel.exec.local_docker import DOCKER_NETWORK_NAME, ensure_egress_network

    ensure_egress_network()
    try:
        proc = subprocess.run(
            ["docker", "run", "--rm", "--network", DOCKER_NETWORK_NAME,
             "--add-host", "host.docker.internal:host-gateway", "python:3.12-slim",
             "python", "-c", probe, url, gateway.token],
            capture_output=True, text=True, timeout=600,
        )
    finally:
        gateway.stop()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["401", "200"]
    assert len(upstream.seen) == 1
