"""First-run diagnostics: Python, runtime, port, home, and model setup.

The doctor is deliberately independent of a running API. It inspects local
settings and probes reachability, then returns a structured list of checks so
the CLI and automation can share the same truth. It never prints secret values.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Callable

from benchy import build_info
from benchy.config import Settings
from benchy.launch import dashboard_url

PASS = "pass"
WARN = "warn"
FAIL = "fail"

PYTHON_MIN = (3, 11)
PROVIDER_KEY_ENVS = (
    "OPENAI_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
    "NVIDIA_NIM_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
)
FIXTURE_PROVIDERS = {"benchy-fake"}

# The dashboard identifies itself on ``GET /api/v1/health`` with a JSON body
# carrying ``"product": "benchy"``. ``GET /`` is not proof: the web app answers
# 200 with an SPA fallback for any path, so any foreign server could imitate it.
DASHBOARD_IDENTITY_PATH = "/api/v1/health"
DASHBOARD_IDENTITY_BYTES = 4096
# Identity is not ownership: a dashboard on the port may be serving a *different*
# home. ``GET /api/v1/settings`` reports the ``home``/``db`` it actually serves,
# so the port check can name both instead of passing another instance's server.
DASHBOARD_HOME_PATH = "/api/v1/settings"
DASHBOARD_HOME_BYTES = 16384
DASHBOARD_IDENTITY_TIMEOUT_S = 1.5
_WILDCARD_HOSTS = {"", "0.0.0.0", "*", "::", "[::]", "localhost"}


# The same states and container check as install.sh; tests/launch keeps the two
# in step.
SANDBOX_CHECK_IMAGE = "busybox:stable"
SANDBOX_CHECK_SCRIPT = (
    "p=$(cat /sys/fs/cgroup/pids.max 2>/dev/null || cat /sys/fs/cgroup/pids/pids.max); "
    "m=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || "
    "cat /sys/fs/cgroup/memory/memory.limit_in_bytes); "
    '[ "$p" = 128 ] && [ "$m" = 268435456 ] && '
    "grep -q host.docker.internal /etc/hosts && echo benchy-sandbox-ok"
)
SANDBOX_CHECK_FLAGS = (
    "--cap-drop", "ALL",
    "--cap-add", "DAC_OVERRIDE",
    "--cap-add", "CHOWN",
    "--cap-add", "FOWNER",
    "--cap-add", "SETUID",
    "--cap-add", "SETGID",
    "--security-opt", "no-new-privileges",
    "--pids-limit", "128",
    "--memory", "256m",
    "--cpus", "1",
    "--add-host", "host.docker.internal:host-gateway",
)
DOCKER_DOCS = "https://docs.docker.com/engine/install/"


def docker_reachable() -> bool:
    from benchy.execution.factory import docker_available

    return docker_available()


def _docker_command(*args: str, timeout: int = 15) -> tuple[int, str]:
    """Run ``docker``; (exit code, combined output). Never raises."""
    try:
        proc = subprocess.run(
            ["docker", *args], capture_output=True, text=True, errors="replace", timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _is_wsl() -> bool:
    try:
        return "microsoft" in Path("/proc/version").read_text(encoding="utf-8").lower()
    except OSError:
        return False


def _group_state() -> tuple[bool, bool]:
    """(listed in the group database, active in this process) for ``docker``."""
    try:
        import grp
        import pwd

        group = grp.getgrnam("docker")
        user = pwd.getpwuid(os.getuid())
        listed = user.pw_name in group.gr_mem or user.pw_gid == group.gr_gid
        active = group.gr_gid in os.getgroups() or os.getgid() == group.gr_gid
    except (ImportError, KeyError, OSError):
        return False, False
    return listed, active


def diagnose_docker() -> tuple[str, str]:
    """Why Docker is unusable, as (state, exact fix). Read-only."""
    path = shutil.which("docker")
    error = ""
    if path:
        error = _docker_command("info", "--format", "{{.ServerVersion}}")[1]
    wsl = _is_wsl()
    desktop_exe = os.environ.get(
        "BENCHY_DESKTOP_EXE", "/mnt/c/Program Files/Docker/Docker/Docker Desktop.exe"
    )
    windows_shim = wsl and (path or "").startswith("/mnt/")
    if (
        wsl
        and not shutil.which("dockerd")
        and Path(desktop_exe).exists()
        and (not path or windows_shim or "could not be found in this WSL" in error)
    ):
        return "desktop-integration", (
            "start Docker Desktop and enable this distro under Settings > Resources > "
            "WSL integration"
        )
    install = f"run `bash install.sh` from the Benchy checkout, or see {DOCKER_DOCS}"
    if sys.platform == "darwin":
        return (
            "missing" if not path else "stopped",
            "install and start Docker Desktop, OrbStack, or Colima, then check `docker info`",
        )
    if not path or windows_shim:
        return "missing", install
    if os.environ.get("DOCKER_HOST"):
        return "remote", "DOCKER_HOST is not reachable; fix or unset it"
    if "podman" in _docker_command("--version")[1].lower():
        return "podman", f"`docker` is Podman, which is not verified; install Docker Engine: {DOCKER_DOCS}"
    haystack = f"{os.path.realpath(path)} {error}"
    if any(
        marker in haystack
        for marker in ("docker-desktop", ".docker/desktop", "dockerDesktopLinuxEngine")
    ):
        return "desktop-stopped", "start Docker Desktop and wait until it is running"
    if "/run/user/" in error:
        return "rootless-stopped", "systemctl --user start docker"
    if "permission denied" in error:
        listed, active = _group_state()
        if not listed:
            return "permission", (
                'sudo usermod -aG docker "$USER", then log in again '
                "(docker group membership is root-equivalent)"
            )
        if not active:
            return "group-inactive", "run `newgrp docker` or open a new terminal"
        return "unknown", "check the ownership of the Docker socket; see `docker info`"
    if any(
        marker in error
        for marker in (
            "Cannot connect to the Docker daemon",
            "failed to connect to the docker API",
            "Is the docker daemon running",
        )
    ):
        if not shutil.which("dockerd"):
            return "missing", install
        if Path("/run/systemd/system").is_dir():
            return "stopped", "sudo systemctl enable --now docker"
        return "stopped", "sudo service docker start"
    return "unknown", "run `docker info` to see the error"


def docker_sandbox_problem() -> str | None:
    """Run the installer's container check; None when it passes or cannot run.

    It never pulls: without the image (runtime setup was skipped) there is
    nothing to report beyond reachability.
    """
    image = os.environ.get("BENCHY_CHECK_IMAGE", SANDBOX_CHECK_IMAGE)
    if _docker_command("image", "inspect", image)[0] != 0:
        return None
    network = f"benchy-check-doctor-{os.getpid()}"
    code, output = _docker_command("network", "create", "--driver", "bridge", network)
    if code != 0:
        return "Docker cannot create a bridge network: " + output.strip()[-300:]
    try:
        code, output = _docker_command(
            "run", "--rm", "--pull", "never", "--network", network, *SANDBOX_CHECK_FLAGS,
            image, "sh", "-c", SANDBOX_CHECK_SCRIPT, timeout=60,
        )
    finally:
        _docker_command("network", "rm", network)
    if code == 0 and "benchy-sandbox-ok" in output:
        return None
    return (
        "the sandbox container check failed (limits, bridge network, or host gateway): "
        + (output.strip()[-300:] or f"exit {code}")
    )


def port_available(host: str, port: int) -> bool:
    address = (host or "127.0.0.1").strip()
    if address in {"", "*"}:
        address = "0.0.0.0"
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    address = address.strip("[]")
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((address, int(port)))
    except OSError:
        return False
    return True


def _dashboard_url(host: str, port: int, path: str) -> str:
    address = (host or "").strip()
    if address.lower() in _WILDCARD_HOSTS:
        address = "127.0.0.1"
    address = address.strip("[]")
    if ":" in address:
        address = f"[{address}]"
    return f"http://{address}:{int(port)}{path}"


def _dashboard_json(host: str, port: int, path: str, limit: int) -> Any:
    """GET ``path`` from the answering dashboard and decode JSON; None on failure.

    Cheap (one loopback request, bounded by ``DASHBOARD_IDENTITY_TIMEOUT_S``) and
    offline-safe: any error, non-200, or non-JSON body is simply "no answer", and
    the body is never printed.

    No credential is ever sent: the listener on the configured port is whatever
    got there first, and a peer that merely echoes ``{"product": "benchy"}`` is
    not authenticated, so ``BENCHY_AUTH_TOKEN`` must never leave this process for
    it (POLICY §3, auth path). A token-guarded dashboard therefore lands on the
    "cannot confirm" warn below instead of a pass.
    """
    headers = {"Accept": "application/json"}
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        request = urllib.request.Request(_dashboard_url(host, port, path), headers=headers)
        with opener.open(request, timeout=DASHBOARD_IDENTITY_TIMEOUT_S) as response:
            if getattr(response, "status", None) != 200:
                return None
            body = response.read(limit)
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - a probe never raises or prints the body
        return None


def dashboard_identity(host: str, port: int) -> dict[str, Any] | None:
    """The health payload when host:port answers as a Benchy dashboard.

    Returning the whole payload (not just a bool) lets the port check name the
    checkout the *server* is executing -- the local cwd says nothing about the
    process answering on the port (t_0657eb91).
    """
    payload = _dashboard_json(host, port, DASHBOARD_IDENTITY_PATH, DASHBOARD_IDENTITY_BYTES)
    if isinstance(payload, dict) and payload.get("product") == "benchy":
        return payload
    return None


def dashboard_served_home(host: str, port: int) -> str | None:
    """The home the answering dashboard reports it serves, or None if it does not say."""
    payload = _dashboard_json(host, port, DASHBOARD_HOME_PATH, DASHBOARD_HOME_BYTES)
    if not isinstance(payload, dict):
        return None
    home = payload.get("home")
    return str(home) if home else None


def _same_path(left: str | Path, right: str | Path) -> bool:
    """Compare two filesystem paths after resolving ``..``/symlinks and separators."""
    try:
        return Path(left).expanduser().resolve(strict=False) == Path(right).expanduser().resolve(
            strict=False
        )
    except (OSError, RuntimeError):
        return False


def home_writable(home: Path) -> bool:
    try:
        home.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".benchy-doctor-", dir=home):
            pass
        return True
    except OSError:
        return False


def model_setup(settings: Settings) -> dict[str, Any]:
    """Summarise configured endpoints without reading or revealing key values."""
    endpoint_rows: list[tuple[str, str, str]] = []
    path = settings.db_path
    if path.exists():
        try:
            connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
            try:
                endpoint_rows = list(
                    connection.execute(
                        "SELECT provider, models_json, api_key_ref FROM endpoints"
                    )
                )
            finally:
                connection.close()
        except sqlite3.Error:
            endpoint_rows = []

    external = 0
    external_models = 0
    fixture = 0
    key_references = 0
    for provider, models_json, api_key_ref in endpoint_rows:
        try:
            models = json.loads(models_json or "[]")
        except (TypeError, ValueError):
            models = []
        model_count = len(models) if isinstance(models, list) else 0
        if provider in FIXTURE_PROVIDERS:
            if model_count:
                fixture += 1
            continue
        if model_count:
            external += 1
            external_models += model_count
            if api_key_ref:
                key_references += 1

    env_keys = [name for name in PROVIDER_KEY_ENVS if os.environ.get(name)]
    return {
        "database": path.exists(),
        "external_endpoints": external,
        "external_models": external_models,
        "fixture_endpoints": fixture,
        "key_references": key_references,
        "env_keys": env_keys,
    }


def _check(name: str, status: str, detail: str, *, required: bool = True) -> dict[str, Any]:
    return {"name": name, "status": status, "required": required, "detail": detail}


def _python_check() -> dict[str, Any]:
    current = ".".join(str(part) for part in sys.version_info[:3])
    required = ".".join(str(part) for part in PYTHON_MIN)
    if sys.version_info >= PYTHON_MIN:
        return _check("python", PASS, f"Python {current} (requires >= {required})")
    return _check("python", FAIL, f"Python {current} is older than {required}")


def _docker_check(
    runtime: str,
    reachable: bool,
    diagnosis: tuple[str, str] | None = None,
    sandbox_problem: str | None = None,
) -> dict[str, Any]:
    normalized = (runtime or "auto").lower()
    why = f" ({diagnosis[0]}). Fix: {diagnosis[1]}" if diagnosis else ""
    if normalized in {"auto", "docker"}:
        if reachable and sandbox_problem:
            return _check(
                "docker", FAIL, f"Docker is reachable but {sandbox_problem}"
            )
        if reachable:
            return _check("docker", PASS, "Docker is reachable; isolated scored runs are available")
        return _check(
            "docker",
            FAIL,
            f"Docker is not reachable{why}; isolated scored runs need Docker. "
            "Set BENCHY_RUNTIME=process explicitly to accept the non-isolated runtime",
        )
    if normalized in {"process", "local"}:
        if reachable:
            return _check(
                "docker",
                PASS,
                "Docker is reachable; BENCHY_RUNTIME=process is explicit and does not require it",
                required=False,
            )
        return _check(
            "docker",
            WARN,
            "Docker is not reachable; BENCHY_RUNTIME=process is explicit, "
            "so local runs work but are not isolated",
            required=False,
        )
    if reachable:
        return _check(
            "docker",
            PASS,
            f"Docker is reachable; BENCHY_RUNTIME={normalized} does not require it",
            required=False,
        )
    return _check(
        "docker",
        PASS,
        f"BENCHY_RUNTIME={normalized} does not require Docker",
        required=False,
    )


def _port_check(
    host: str,
    port: int,
    available: bool,
    own_dashboard: Any = False,
    served_home: str | None = None,
    expected_home: Path | None = None,
) -> dict[str, Any]:
    target = f"{host or '127.0.0.1'}:{port}"
    if available:
        return _check("dashboard_port", PASS, f"dashboard port {target} is available")
    # The identity is the server's own /health payload, so the build facts below
    # name the checkout the *server* runs, not the caller's (t_0657eb91). A
    # legacy bool from an injected probe carries no build facts.
    identity = own_dashboard if isinstance(own_dashboard, dict) else None
    build_suffix = ""
    if isinstance(identity, dict):
        build = identity.get("build")
        if isinstance(build, dict):
            checkout = build.get("checkout") or "unknown"
            commit = str(build.get("commit") or "")[:12] or "unknown"
            build_suffix = f" (server checkout {checkout} at {commit}"
            behind = build.get("behind_origin_master")
            if isinstance(behind, int) and behind > 0:
                build_suffix += f", {behind} commit(s) behind its origin/master"
            if build.get("dirty") is True:
                build_suffix += ", dirty tree"
            build_suffix += ")"
        else:
            build_suffix = " (the server did not report its build checkout)"
    if own_dashboard and served_home:
        if expected_home is not None and _same_path(served_home, expected_home):
            return _check(
                "dashboard_port",
                PASS,
                f"Benchy dashboard already running on {target} (home {served_home})"
                f"{build_suffix}",
            )
        if expected_home is not None:
            return _check(
                "dashboard_port",
                WARN,
                f"{target} is in use by a Benchy dashboard serving another home "
                f"({served_home}); this home is {expected_home}; stop that instance "
                f"or run `benchy up --port <other>`{build_suffix}",
                required=False,
            )
    if own_dashboard:
        suffix = (
            f"; cannot confirm it serves {expected_home}" if expected_home is not None else ""
        )
        return _check(
            "dashboard_port",
            WARN,
            f"{target} is in use by a Benchy dashboard that did not report its home"
            f"{suffix}{build_suffix}",
            required=False,
        )
    return _check(
        "dashboard_port",
        FAIL,
        f"dashboard port {target} is already in use; stop the other process or choose another port",
    )


def _home_check(home: Path, writable: bool) -> dict[str, Any]:
    if writable:
        return _check("benchy_home", PASS, f"BENCHY_HOME is writable: {home}")
    return _check("benchy_home", FAIL, f"BENCHY_HOME is not writable: {home}")


def _models_check(setup: dict[str, Any]) -> dict[str, Any]:
    external = int(setup.get("external_endpoints") or 0)
    models = int(setup.get("external_models") or 0)
    fixture = int(setup.get("fixture_endpoints") or 0)
    env_keys = list(setup.get("env_keys") or [])
    if external:
        keys = int(setup.get("key_references") or 0)
        suffix = f"; {keys} endpoint key reference(s) configured" if keys else ""
        return _check(
            "models",
            PASS,
            f"{external} external model endpoint(s) and {models} model(s) configured{suffix}",
        )
    if fixture:
        return _check(
            "models",
            WARN,
            "fixture models only; register an external model endpoint in Models for real runs",
            required=False,
        )
    if env_keys:
        return _check(
            "models",
            WARN,
            f"{len(env_keys)} provider key environment variable(s) set but no model endpoint "
            "is registered; add one in Models",
            required=False,
        )
    if not setup.get("database", True):
        return _check(
            "models",
            WARN,
            "local state is not initialized; `benchy up` or `benchy init` creates fixture models, "
            "or register an external endpoint in Models",
            required=False,
        )
    return _check(
        "models",
        FAIL,
        "no model endpoint or provider key configured; run `benchy init` for fixture models "
        "or register an endpoint in Models",
    )


def _stale_checkout_check(identity: dict[str, Any]) -> dict[str, Any]:
    """Name what is known about the running build, and nothing more.

    Three states reach here, and each gets its own sentence:

    - a checkout (``source: git``) is compared with its local ``origin/master``;
    - a stamped install (``source: stamped``) names the commit it was built from
      but has no checkout, so staleness is *not checked* — saying "current"
      there would be a claim the install cannot make;
    - anything else (``source: unstamped``) cannot name its commit at all. That
      used to be a ``pass`` reading "not a git checkout", which was false
      whenever the install *came from* a git checkout (2026-12-10).
    """
    source = identity.get("source")
    behind = identity.get("behind_origin_master")
    commit = identity.get("commit") or ""
    short = commit[:12] or "unknown"

    if source == build_info.SOURCE_STAMPED:
        if identity.get("dirty") is True:
            return _check(
                "stale checkout",
                WARN,
                f"installed build was stamped from a modified checkout ({short}); "
                "it does not match that commit",
                required=False,
            )
        return _check(
            "stale checkout",
            PASS,
            f"installed build is stamped {short}; staleness is not checked "
            "without a checkout",
            required=False,
        )

    if source == build_info.SOURCE_GIT:
        if isinstance(behind, int) and behind > 0:
            return _check(
                "stale checkout",
                WARN,
                f"checkout is {behind} commit(s) behind origin/master ({short})",
                required=False,
            )
        if isinstance(behind, int):
            return _check(
                "stale checkout",
                PASS,
                f"checkout is current with origin/master ({short})",
                required=False,
            )
        # A checkout with no local origin/master ref: known commit, unknown drift.
        return _check(
            "stale checkout",
            PASS,
            f"checkout is {short}; no local origin/master ref, staleness not checked",
            required=False,
        )

    return _check(
        "stale checkout",
        WARN,
        "build cannot name the commit it runs: not a git checkout and no build stamp",
        required=False,
    )


def run_doctor(
    settings: Settings,
    *,
    docker_probe: Callable[[], bool] | None = None,
    port_probe: Callable[[str, int], bool] | None = None,
    identity_probe: Callable[[str, int], Any] | None = None,
    served_home_probe: Callable[[str, int], str | None] | None = None,
    home_probe: Callable[[Path], bool] | None = None,
    model_probe: Callable[[Settings], dict[str, Any]] | None = None,
    build_probe: Callable[[], dict[str, Any]] | None = None,
    diagnosis_probe: Callable[[], tuple[str, str]] | None = None,
    sandbox_probe: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Run all checks. Probes are injectable so tests never touch the network."""
    runtime = (settings.runtime or "auto").lower()
    host = settings.host or "127.0.0.1"
    port = int(settings.port)
    # An injected docker probe replaces the real daemon, so the follow-up
    # probes must not reach for it either.
    injected = docker_probe is not None
    diagnosis_probe = diagnosis_probe or (None if injected else diagnose_docker)
    sandbox_probe = sandbox_probe or (None if injected else docker_sandbox_problem)
    docker_probe = docker_probe or docker_reachable
    port_probe = port_probe or port_available
    identity_probe = identity_probe or dashboard_identity
    served_home_probe = served_home_probe or dashboard_served_home
    home_probe = home_probe or home_writable
    model_probe = model_probe or model_setup
    build_probe = build_probe or build_info.build_identity

    available = bool(port_probe(host, port))
    # Keep the payload, not just its truthiness: the port check names the
    # server's build checkout from it (t_0657eb91). Only ask *which* home it
    # serves once the listener proved it is Benchy: an occupied port with a
    # foreign listener costs one request, not two.
    identity = False if available else identity_probe(host, port)
    own_dashboard = bool(identity)
    served_home = served_home_probe(host, port) if own_dashboard else None
    reachable = bool(docker_probe())
    needs_docker = runtime in {"auto", "docker"}
    diagnosis = diagnosis_probe() if needs_docker and not reachable and diagnosis_probe else None
    problem = sandbox_probe() if needs_docker and reachable and sandbox_probe else None
    checks = [
        _python_check(),
        _docker_check(runtime, reachable, diagnosis, problem),
        _port_check(host, port, available, identity, served_home, settings.home),
        _home_check(settings.home, bool(home_probe(settings.home))),
        _models_check(model_probe(settings)),
        _stale_checkout_check(build_probe()),
    ]
    by_name = {check["name"]: check for check in checks}
    ok = not any(check["status"] == FAIL and check["required"] for check in checks)
    return {
        "ok": ok,
        "runtime": runtime,
        "dashboard_url": dashboard_url(settings),
        "checks": by_name,
    }
