"""Docker plumbing for one setup session: restricted network, containers, cleanup.

Every sandbox sits on a per-session ``--internal`` network with the isolated
gateway mode, so Docker gives it no route and no host-side address. Its only
peer is the relay container, which

* forwards HTTP/HTTPS (ports 80 and 443) to public addresses only, resolving
  the name itself and connecting to the address it checked, limited to the hosts
  of the session's :class:`~benchy.agent_setup.policy.NetworkPolicy`, and
* relays ``http://benchy-gateway:8080`` to the Benchy process over its
  ``docker run -i`` pipe, so no port is opened on the host.

The engine builds these recipes' images on it too (:mod:`.engine_build`).
Not covered: trials in the engine do not use this network.
"""

from __future__ import annotations

import base64
import json
import socket
import subprocess
import threading
from typing import Callable, Optional

from benchy.agent_setup.policy import NetworkPolicy
from benchy.kernel.core.recipe import Recipe
from benchy.kernel.exec.local_docker import DockerSandbox

SETUP_LABEL = "benchy.agent_setup"
RELAY_IMAGE = "node:22-bookworm-slim"
PROXY_URL = "http://benchy-proxy:3128"
GATEWAY_URL = "http://benchy-gateway:8080/v1"
PROXY_ENV = {
    "HTTP_PROXY": PROXY_URL, "HTTPS_PROXY": PROXY_URL,
    "http_proxy": PROXY_URL, "https_proxy": PROXY_URL,
    "NO_PROXY": "localhost,127.0.0.1,benchy-gateway",
    "no_proxy": "localhost,127.0.0.1,benchy-gateway",
    "NODE_USE_ENV_PROXY": "1",
}

RELAY_JS = r"""
const net = require('net'), http = require('http'), dns = require('dns'), os = require('os');
const readline = require('readline');
const blocked = new net.BlockList();
for (const [a, p] of [['0.0.0.0',8],['10.0.0.0',8],['100.64.0.0',10],['127.0.0.0',8],
  ['169.254.0.0',16],['172.16.0.0',12],['192.0.0.0',24],['192.168.0.0',16],['198.18.0.0',15],
  ['224.0.0.0',4],['240.0.0.0',4]]) blocked.addSubnet(a, p, 'ipv4');
for (const [a, p] of [['::',128],['::1',128],['64:ff9b::',96],['2002::',16],['fc00::',7],
  ['fe80::',10],['ff00::',8]]) blocked.addSubnet(a, p, 'ipv6');
for (const a of (process.env.BENCHY_BLOCK || '').split(',').filter(net.isIP))
  blocked.addAddress(a, net.isIPv6(a) ? 'ipv6' : 'ipv4');
const allowed = JSON.parse(process.env.BENCHY_ALLOW || 'null');
function resolve(host, port, done) {
  host = host.replace(/^\[|\]$/g, '').toLowerCase().replace(/\.$/, '');
  const refuse = (why) => {
    process.stdout.write(JSON.stringify({refused: host + ':' + port, why}) + '\n');
    done(new Error(why + ': ' + host));
  };
  if (port !== 80 && port !== 443) return refuse('port not allowed');
  // Checked before the name is looked up, so a refused name is never resolved.
  if (allowed && !allowed.includes(host)) return refuse('destination not in the allowlist');
  dns.lookup(host, {all: true}, (err, list) => {
    if (err) return done(err);
    if (list.some((e) => blocked.check(e.address, e.family === 6 ? 'ipv6' : 'ipv4')))
      return refuse('address not allowed');
    done(null, (list.find((e) => e.family === 4) || list[0]).address);
  });
}
const proxy = http.createServer((req, res) => {
  const refuse = (why) => { res.writeHead(403); res.end('benchy proxy: ' + why + '\n'); };
  let url;
  try { url = new URL(req.url); } catch (e) { return refuse('absolute http URL required'); }
  if (url.protocol !== 'http:') return refuse('protocol not allowed');
  const port = Number(url.port || 80);
  resolve(url.hostname, port, (err, ip) => {
    if (err) return refuse(err.message);
    const headers = {...req.headers, host: url.host};
    delete headers['proxy-connection'];
    const up = http.request({host: ip, port, method: req.method, path: url.pathname + url.search,
      headers}, (r) => { res.writeHead(r.statusCode, r.headers); r.pipe(res); });
    up.on('error', () => res.destroy());
    req.pipe(up);
  });
});
proxy.on('connect', (req, client, head) => {
  client.on('error', () => {});
  const at = req.url.lastIndexOf(':');
  const port = Number(req.url.slice(at + 1));
  resolve(req.url.slice(0, at), port, (err, ip) => {
    if (err) return client.end('HTTP/1.1 403 Forbidden\r\n\r\nbenchy proxy: ' + err.message + '\n');
    const up = net.connect(port, ip, () => {
      client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
      up.write(head); up.pipe(client); client.pipe(up);
    });
    up.on('error', () => client.destroy());
    client.on('close', () => up.destroy());
  });
});
const pending = new Map();
let next = 0;
readline.createInterface({input: process.stdin, crlfDelay: Infinity}).on('line', (line) => {
  const m = JSON.parse(line), res = pending.get(m.id);
  if (!res) return;
  pending.delete(m.id);
  const body = Buffer.from(m.body, 'base64');
  res.writeHead(m.status, {'content-type': m.contentType, 'content-length': body.length});
  res.end(body);
}).on('close', () => process.exit(0));
const gateway = http.createServer((req, res) => {
  const chunks = []; let size = 0;
  req.on('data', (c) => { size += c.length; if (size > 16777216) req.destroy(); else chunks.push(c); });
  req.on('end', () => {
    const id = ++next;
    pending.set(id, res);
    process.stdout.write(JSON.stringify({id, method: req.method, path: req.url,
      auth: req.headers.authorization || '', body: Buffer.concat(chunks).toString('base64')}) + '\n');
  });
});
// Only the internal network exists at this point, so this is its address.
const address = Object.values(os.networkInterfaces()).flat()
  .find((i) => !i.internal && i.family === 'IPv4').address;
proxy.listen(3128, address, () => gateway.listen(8080, address,
  () => process.stdout.write('{"ready":true}\n')));
"""

Handler = Callable[[str, str, str, bytes], tuple[int, str, bytes]]


def docker(*args: str, timeout: int = 600, input: Optional[bytes] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, timeout=timeout,
                          input=input, check=False)


def must(*args: str, **kwargs) -> str:
    proc = docker(*args, **kwargs)
    if proc.returncode != 0:
        raise RuntimeError(
            f"docker {args[0]} failed: {proc.stderr.decode('utf-8', 'replace')[-1500:]}")
    return proc.stdout.decode("utf-8", "replace").strip()


def _host_addresses() -> str:
    try:
        return ",".join(sorted({i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None)}))
    except OSError:
        return ""


def cleanup(setup_id: str) -> None:
    """Remove every container, network and image labelled with this setup."""
    match = f"label={SETUP_LABEL}={setup_id}"
    for listing, remove in ((("ps", "-aq"), ("rm", "-f")),
                            (("network", "ls", "-q"), ("network", "rm")),
                            (("images", "-q"), ("rmi", "-f"))):
        ids = docker(*listing, "--filter", match).stdout.decode().split()
        if ids:
            docker(*remove, *sorted(set(ids)))


class SetupNetwork:
    """The session's internal network and its relay."""

    def __init__(self, setup_id: str, policy: Optional[NetworkPolicy] = None):
        self.setup_id = setup_id
        self.policy = policy or NetworkPolicy.restricted()
        self.refused: list[str] = []  # "host:port (why)", each once
        self.name = f"benchy-setup-{setup_id}"
        self.label = f"{SETUP_LABEL}={setup_id}"
        self.handler: Optional[Handler] = None  # set only while a smoke run needs it
        self._relay: Optional[subprocess.Popen] = None
        self._count = 0

    def start(self) -> None:
        must("network", "create", "--label", self.label, "--internal",
             "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated", self.name)
        relay = f"{self.name}-relay"
        self._relay = subprocess.Popen(
            ["docker", "run", "-i", "--rm", "--init", "--name", relay, "--label", self.label,
             "--network", self.name, "--network-alias", "benchy-proxy",
             "--network-alias", "benchy-gateway", "--cap-drop", "ALL",
             "--security-opt", "no-new-privileges", "--read-only", "--user", "node",
             "--memory", "256m", "--pids-limit", "128",
             "-e", f"BENCHY_BLOCK={_host_addresses()}",
             "-e", f"BENCHY_ALLOW={json.dumps(self.policy.allowed_hosts)}", RELAY_IMAGE, "node", "-e", RELAY_JS],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8",
        )
        ready = self._relay.stdout.readline()
        if '"ready"' not in ready:
            raise RuntimeError("the network relay did not start")
        must("network", "connect", "bridge", relay)
        threading.Thread(target=self._pump, args=(self._relay,), daemon=True).start()

    def _pump(self, relay: subprocess.Popen) -> None:
        lock = threading.Lock()

        def serve(message: dict) -> None:
            status, content_type, payload = 404, "application/json", b'{"error":"closed"}'
            try:
                handler = self.handler
                if handler is not None:
                    status, content_type, payload = handler(
                        message["method"], message["path"], message["auth"],
                        base64.b64decode(message["body"]))
            except Exception:  # noqa: BLE001 - the relay must be answered
                status, payload = 502, b'{"error":"gateway failed"}'
            reply = json.dumps({"id": message["id"], "status": status, "contentType": content_type,
                                "body": base64.b64encode(payload).decode()})
            try:
                with lock:
                    relay.stdin.write(reply + "\n")
                    relay.stdin.flush()
            except (OSError, ValueError):
                pass

        for line in relay.stdout:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "refused" in message:
                entry = f"{message['refused']} ({message['why']})"[:300]
                if entry not in self.refused and len(self.refused) < 200:
                    self.refused.append(entry)
            elif "id" in message:
                threading.Thread(target=serve, args=(message,), daemon=True).start()

    def container(self, image: str, *, purpose: str, workdir: str, proxy: bool = True,
                  memory_mb: int = 4096) -> DockerSandbox:
        """A sleeping container on the internal network: no mounts, few capabilities."""
        self._count += 1
        name = f"{self.name}-{purpose}-{self._count}"
        args = ["run", "-d", "--init", "--name", name, "--label", self.label,
                "--label", f"benchy.purpose={purpose}", "--network", self.name,
                "--cap-drop", "ALL"]
        for cap in ("DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID"):
            args += ["--cap-add", cap]
        args += ["--security-opt", "no-new-privileges", "--pids-limit", "1024",
                 "--memory", f"{memory_mb}m"]
        for key, value in (PROXY_ENV.items() if proxy else ()):
            args += ["-e", f"{key}={value}"]
        args += ["--entrypoint", "sleep", image, "infinity"]
        container_id = must(*args, timeout=1800)  # may pull the image
        recipe = Recipe(recipe_id=name, base_image=image, workdir=workdir, manage_git=False)
        return DockerSandbox(container_id, recipe, name)

    def close(self) -> None:
        if self._relay is not None:
            try:
                self._relay.stdin.close()
                self._relay.wait(timeout=20)
            except (OSError, subprocess.TimeoutExpired):
                self._relay.kill()
            self._relay = None
        cleanup(self.setup_id)
