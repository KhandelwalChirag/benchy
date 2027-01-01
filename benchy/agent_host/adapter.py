"""What a particular agent CLI must provide, and the bridge all of them share.

Command, config, auth, tool restriction and output parsing belong to the
adapter. The MCP tools, limits, transcript and sandbox code do not depend on it.

The agent container runs with ``--network none``. Its only way out is the bridge
below: an HTTP listener on the container's own loopback that relays each request
as one JSON line over the ``docker run -i`` pipe held by Benchy. No port is
opened on the host, so neither the LAN nor the work sandbox can reach it.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

BRIDGE_PORT = 7777


@dataclass(frozen=True)
class RefusedCall:
    """A tool call the CLI rejected itself, so Benchy never executed it."""

    call_id: str
    tool: str
    arguments: str
    result: str


class AgentAdapter(Protocol):
    name: str
    image: str  # must contain ``node`` (runs the bridge)
    model_path: str  # the only model API path the bridge relays

    def ensure_image(self) -> str: ...

    def env(self, model_id: str, token: str, tool_wait_s: int) -> dict[str, str]:
        """Container environment: config, tool restriction and the session token."""

    def command(self, model_id: str, task: str) -> list[str]: ...

    def parse_output(self, raw: str) -> str: ...

    def refused_calls(self, messages: list[Any]) -> list[RefusedCall]: ...


BRIDGE_JS = r"""
const http = require('http');
const readline = require('readline');
const pending = new Map();
let next = 0;
const MAX = 16 * 1024 * 1024;
readline.createInterface({input: process.stdin, crlfDelay: Infinity})
  .on('line', (line) => {
    const m = JSON.parse(line);
    const res = pending.get(m.id);
    if (!res) return;
    pending.delete(m.id);
    const body = Buffer.from(m.body, 'base64');
    if (res.keepAlive) {
      clearInterval(res.keepAlive);
      return res.end('event: message\ndata: ' + body.toString('utf8') + '\n\n');
    }
    res.writeHead(m.status, {'content-type': m.contentType, 'content-length': body.length});
    res.end(body);
  })
  .on('close', () => process.exit(0));
http.createServer((req, res) => {
  const chunks = [];
  let size = 0;
  req.on('data', (c) => { size += c.length; if (size > MAX) req.destroy(); else chunks.push(c); });
  req.on('end', () => {
    const id = ++next;
    pending.set(id, res);
    // A tool call can outlast the client's HTTP timeout (300 s for headers or
    // silence), so answer it as an event stream and keep that stream busy.
    let call = false;
    try { call = JSON.parse(Buffer.concat(chunks)).method === 'tools/call'; } catch (e) {}
    if (call && String(req.headers.accept || '').includes('text/event-stream')) {
      res.writeHead(200, {'content-type': 'text/event-stream', 'cache-control': 'no-cache'});
      res.write(': waiting\n\n');
      res.keepAlive = setInterval(() => res.write(': waiting\n\n'), 15000);
    }
    process.stdout.write(JSON.stringify({id, method: req.method, path: req.url,
      auth: req.headers.authorization || '',
      body: Buffer.concat(chunks).toString('base64')}) + '\n');
  });
}).listen(__PORT__, '127.0.0.1', () => process.stdout.write('{"ready":true}\n'));
""".replace("__PORT__", str(BRIDGE_PORT))

def build_image(tag: str, dockerfile: str) -> str:
    """Build the agent image once. Needs network only for this build."""
    probe = subprocess.run(["docker", "image", "inspect", tag], capture_output=True, check=False)
    if probe.returncode == 0:
        return tag
    with tempfile.TemporaryDirectory() as context:
        Path(context, "Dockerfile").write_text(dockerfile, encoding="utf-8")
        built = subprocess.run(
            ["docker", "build", "-q", "-t", tag, context],
            capture_output=True, text=True, timeout=900, check=False,
        )
    if built.returncode != 0:
        raise RuntimeError(f"agent image build failed: {built.stderr[-2000:]}")
    return tag
