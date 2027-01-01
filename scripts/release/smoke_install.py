"""Exercise the installed CLI, Docker demo, and served assets from outside the checkout."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen


def main() -> None:
    cli = [str(Path(sys.executable).with_name("benchy"))]
    demo = subprocess.run([*cli, "demo", "--json"], capture_output=True, text=True, timeout=240)
    if demo.returncode:
        raise RuntimeError(f"installed Docker demo failed: {demo.stderr}\n{demo.stdout}")
    run = json.loads(demo.stdout)
    assert run["report"]["denominator"]["passed"] == 2, run["report"]["denominator"]
    assert run["report"]["denominator"]["excluded"] == 0, run["report"]["denominator"]
    subprocess.run([*cli, "verify", run["bundle"]["path"]], check=True, timeout=60)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    with subprocess.Popen([*cli, "up", "--host", "127.0.0.1", "--port", str(port)]) as dashboard:
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    with urlopen(base + "/api/v1/health", timeout=2) as response:
                        assert response.status == 200
                    break
                except (URLError, TimeoutError):
                    if dashboard.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("installed dashboard did not start") from None
                    time.sleep(0.2)
            with urlopen(base + "/", timeout=5) as response:
                assert b"Benchy" in response.read()
            with urlopen(base + "/assets/app.js", timeout=5) as response:
                assert b"setup/sessions" in response.read()
        finally:
            if dashboard.poll() is None:
                dashboard.terminate()
                try:
                    dashboard.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    dashboard.kill()


if __name__ == "__main__":
    main()
