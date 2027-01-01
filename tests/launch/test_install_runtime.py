"""Installer and doctor contracts for the container runtime.

Nothing here touches the host: the installer runs with a PATH holding only stub
commands and links to harmless text tools, so no real sudo, apt, systemctl or
docker can be reached, and HOME is a temporary directory.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from benchy import doctor
from benchy.kernel.exec.local_docker import ALLOWED_CAP_ADD

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install.sh"
REAL_TOOLS = (
    "bash sh awk grep sed cat mktemp rm mkdir dirname tr env readlink true".split()
)
PRIVILEGED = (
    "sudo", "apt-get", "usermod", "groupadd", "systemctl", "service", "install", "curl",
)

DOCKER = r'''
echo "docker $*" >> "$STATE/log"
mode=$(cat "$STATE/mode")
denied() { echo "permission denied while trying to connect to the Docker daemon socket" >&2; exit 1; }
case "$1" in
  --version) if [ "$mode" = podman ]; then echo "podman version 5"; else echo "Docker version 29"; fi; exit 0 ;;
esac
case "$mode" in
  stopped) echo "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?" >&2; exit 1 ;;
  desktop) echo "Cannot connect to the Docker daemon at unix:///home/t/.docker/desktop/docker.sock" >&2; exit 1 ;;
  rootless) echo "Cannot connect to the Docker daemon at unix:///run/user/1000/docker.sock" >&2; exit 1 ;;
  podman|unreachable) echo "Cannot connect to the Docker daemon" >&2; exit 1 ;;
  permission) [ -n "${FAKE_ROOT:-}${FAKE_SG:-}${FAKE_ACTIVE:-}" ] || [ "${FAKE_UID:-}" = 0 ] || denied ;;
esac
case "$1" in
  info) echo 29.0.0 ;;
  run)
    [ ! -e "$STATE/run_fail" ] || { echo "cannot set memory limit" >&2; exit 125; }
    echo benchy-sandbox-ok ;;
esac
exit 0
'''

STUBS = {
    "uname": 'if [ "$1" = -m ]; then echo "${FAKE_ARCH:-x86_64}"; elif [ "$1" = -r ]; then echo "${FAKE_KERNEL:-6.6.0-microsoft-standard-WSL2}"; '
    'else echo "${FAKE_OS:-Linux}"; fi',
    "id": r'''
case "$1" in
  -u) if [ -n "${FAKE_ROOT:-}" ]; then echo 0; else echo "${FAKE_UID:-1000}"; fi ;;
  -un) echo tester ;;
  -nG)
    groups="tester sudo"
    if [ -n "${2:-}" ]; then [ ! -e "$STATE/in_group" ] || groups="$groups docker"
    else [ -z "${FAKE_ACTIVE:-}" ] || groups="$groups docker"; fi
    echo "$groups" ;;
esac''',
    "sudo": r'''
echo "sudo $*" >> "$STATE/log"
if [ "$1" = -n ]; then [ ! -e "$STATE/sudo_needs_password" ] || exit 1; shift; fi
if [ "$1" = -v ]; then exit 0; fi
FAKE_ROOT=1 exec "$@"''',
    "apt-get": r'''
echo "apt-get $*" >> "$STATE/log"
case "$*" in
  *update*) ;;
  *)
    for pkg; do
      case "$pkg" in
        git) /bin/cp "$STATE/git.template" "$BIN/git"; /bin/chmod 755 "$BIN/git" ;;
        python3) /bin/cp "$STATE/python.template" "$BIN/python3"; /bin/chmod 755 "$BIN/python3" ;;
        python3-venv) : > "$STATE/has_venv" ;;
        curl) /bin/cp "$STATE/curl.template" "$BIN/curl"; /bin/chmod 755 "$BIN/curl" ;;
      esac
    done ;;
esac
case "$*" in
  *docker-ce*)
    [ ! -e "$STATE/apt_fail" ] || { echo "E: broken" >&2; exit 100; }
    cp "$STATE/docker.template" "$BIN/docker"
    cp "$STATE/docker.template" "$BIN/dockerd"
    echo stopped > "$STATE/mode" ;;
esac''',
    "dpkg": "echo amd64",
    "dpkg-query": r'''
for last; do :; done
grep -qx "$last" "$STATE/installed" 2>/dev/null && echo "install ok installed" && exit 0
exit 1''',
    "install": 'echo "install $*" >> "$STATE/log"',
    "curl": r'''
echo "curl $*" >> "$STATE/log"
[ ! -e "$STATE/curl_fail" ] || exit 22
while [ $# -gt 1 ]; do if [ "$1" = -o ] && [ -d "${2%/*}" ]; then : > "$2"; fi; shift; done''',
    "sha256sum": '[ ! -e "$STATE/bad_sum" ]',
    "tar": r'''
for last; do :; done
for triple in x86_64 aarch64; do
  mkdir -p "$last/uv-$triple-unknown-linux-gnu"
  /bin/cp "$STATE/uv.template" "$last/uv-$triple-unknown-linux-gnu/uv"
done''',
    "chmod": 'echo "chmod $*" >> "$STATE/log"',
    "cp": '/bin/cp "$1" "$2"; /bin/chmod 755 "$2"',
    "groupadd": 'echo "groupadd $*" >> "$STATE/log"',
    "usermod": 'echo "usermod $*" >> "$STATE/log"; : > "$STATE/in_group"',
    "systemctl": r'''
echo "systemctl $*" >> "$STATE/log"
[ -e "$STATE/no_start" ] || echo permission > "$STATE/mode"''',
    "service": r'''
echo "service $*" >> "$STATE/log"
[ -e "$STATE/no_start" ] || echo permission > "$STATE/mode"''',
    "sg": 'echo "sg $1" >> "$STATE/log"; FAKE_SG=1 exec /bin/sh -c "$3"',
    "sleep": "exit 0",
    "python3": r'''
if [ "$1" = -c ]; then [ -e "$STATE/has_venv" ]; exit; fi
if [ "$1" = -m ]; then
  mkdir -p "$3/bin"
  /bin/cp "$STATE/pip.template" "$3/bin/python"
  /bin/cp "$BIN/benchy" "$3/bin/benchy"
  echo "venv $3" >> "$STATE/log"
  exit 0
fi
echo "Python ${FAKE_PYTHON:-3.12.5}"''',
    "ln": 'echo "ln $*" >> "$STATE/log"',
    "git": "exit 0",
    "uv": 'echo "uv $*" >> "$STATE/log"; if [ "$2" = dir ]; then echo "$BIN"; fi',
    "benchy": "exit 0",
}


class Host:
    def __init__(self, tmp: Path, mode: str | None = "ok", distro: str = "ubuntu:noble"):
        self.tmp = tmp
        self.bin = tmp / "bin"
        self.state = tmp / "state"
        self.bin.mkdir()
        self.state.mkdir()
        for tool in REAL_TOOLS:
            (self.bin / tool).symlink_to(shutil.which(tool))
        for name, body in STUBS.items():
            self._write(self.bin / name, body)
        self._write(self.state / "docker.template", DOCKER)
        self._write(self.state / "git.template", STUBS["git"])
        self._write(self.state / "python.template", STUBS["python3"])
        self._write(self.state / "pip.template", "exit 0")
        self._write(self.state / "uv.template", STUBS["uv"])
        self._write(self.state / "curl.template", STUBS["curl"])
        self.set("has_venv")
        (tmp / "ca.crt").write_text("x\n")
        if mode is not None:
            self._write(self.bin / "docker", DOCKER)
            self._write(self.bin / "dockerd", "exit 0")
            self.set("mode", mode)
        name, _, codename = distro.partition(":")
        (tmp / "os-release").write_text(f"ID={name}\nVERSION_CODENAME={codename}\n")
        (tmp / "apt" / "sources.list.d").mkdir(parents=True)
        (tmp / "systemd").mkdir()
        self.env = {
            "PATH": str(self.bin),
            "BIN": str(self.bin),
            "STATE": str(self.state),
            "HOME": str(tmp / "home"),
            "TMPDIR": str(tmp),
            "BENCHY_INSTALL_DIR": str(tmp / "src"),
            "BENCHY_INSTALL_PLATFORM": "linux",
            "BENCHY_OS_RELEASE": str(tmp / "os-release"),
            "BENCHY_APT_DIR": str(tmp / "apt"),
            "BENCHY_SYSTEMD_DIR": str(tmp / "systemd"),
            "BENCHY_DESKTOP_EXE": str(tmp / "no-desktop.exe"),
            "BENCHY_INSTALL_TTY": str(tmp / "no-tty" / "tty"),
            "BENCHY_UV_DIR": str(tmp / "uv-dir"),
            "BENCHY_CA_FILE": str(tmp / "ca.crt"),
            "BENCHY_SYSTEM_PYTHON": str(self.bin / "python3"),
        }

    @staticmethod
    def _write(path: Path, body: str) -> None:
        path.write_text("#!/bin/sh\nset -e\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)

    def set(self, name: str, value: str = "") -> None:
        (self.state / name).write_text(value + "\n")

    def answer(self, text: str) -> None:
        tty = self.tmp / "tty"
        tty.write_text(text + "\n")
        self.env["BENCHY_INSTALL_TTY"] = str(tty)

    def run(self, *args: str, **env: str):
        result = subprocess.run(
            [str(self.bin / "bash"), str(INSTALL), *args],
            cwd=ROOT,
            env={**self.env, **env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        result.output = result.stdout + result.stderr
        return result

    @property
    def log(self) -> list[str]:
        path = self.state / "log"
        return path.read_text().splitlines() if path.exists() else []

    def privileged(self) -> list[str]:
        return [line for line in self.log if line.split()[0] in PRIVILEGED]

    def package_installed(self) -> bool:
        return any(line.startswith("uv tool install") for line in self.log)


def _assert_refused(host: Host, result, *needles: str) -> None:
    assert result.returncode != 0, result.output
    assert "NOT ready" in result.output, result.output
    assert "Benchy is ready" not in result.output
    assert "Benchy installed." not in result.output
    assert not host.package_installed()
    for needle in needles:
        assert needle in result.output, result.output


def test_working_docker_is_used_and_nothing_privileged_runs(tmp_path):
    host = Host(tmp_path, "ok")
    result = host.run()
    assert result.returncode == 0, result.output
    assert "Benchy is ready to run Docker-sandboxed benchmarks." in result.output
    assert host.privileged() == []
    run = next(line for line in host.log if line.startswith("docker run"))
    for flag in ("--cap-drop ALL", "no-new-privileges", "--pids-limit", "--memory", "--cpus",
                 "--network benchy-check-", "host.docker.internal:host-gateway"):
        assert flag in run, flag
    assert any(line.startswith("docker network rm") for line in host.log)
    # Safe to rerun.
    assert host.run().returncode == 0
    assert host.privileged() == []


@pytest.mark.parametrize("distro", ["ubuntu:jammy", "ubuntu:noble", "debian:trixie"])
def test_missing_docker_is_installed_by_default(tmp_path, distro):
    host = Host(tmp_path, None, distro)
    host.answer("y")
    result = host.run()
    assert result.returncode == 0, result.output
    log = "\n".join(host.log)
    name = distro.split(":")[0]
    assert f"https://download.docker.com/linux/{name}/gpg" in log
    assert "install -y --no-remove docker-ce docker-ce-cli containerd.io" in log
    assert "systemctl enable --now docker" in log
    assert "usermod -aG docker tester" in log
    assert "sg docker" in log
    assert result.output.count("root-equivalent") == 1
    assert result.output.index("root-equivalent") < result.output.index("Container check passed")
    assert result.output.count("Continue? [y/N]") == 1
    assert "One step left" in result.output
    assert "Benchy is ready" not in result.output
    assert host.package_installed()


def test_unattended_install_asks_nothing(tmp_path):
    host = Host(tmp_path, None)
    result = host.run("--yes")
    assert result.returncode == 0, result.output
    assert "Continue?" not in result.output
    assert all(line.startswith("sudo -n ") for line in host.log if line.startswith("sudo"))


@pytest.mark.parametrize("mode", [None, "stopped", "permission"])
@pytest.mark.parametrize("reply", ["n", "", None])
def test_declined_or_unanswerable_prompt_changes_nothing(tmp_path, mode, reply):
    host = Host(tmp_path, mode)
    if reply is not None:
        host.answer(reply)
    result = host.run()
    _assert_refused(host, result)
    assert host.privileged() == []
    assert not (tmp_path / "home").exists()


def test_piped_install_script_runs_to_the_end(tmp_path):
    """``curl ... | bash -s -- --yes``: no child may swallow the script."""
    host = Host(tmp_path, None)
    result = subprocess.run(
        [str(host.bin / "bash"), "-s", "--", "--yes"],
        cwd=ROOT,
        env=host.env,
        input=INSTALL.read_text(encoding="utf-8"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "One step left" in result.stdout
    assert host.package_installed()


def test_unattended_without_passwordless_sudo_stops(tmp_path):
    host = Host(tmp_path, None)
    host.set("sudo_needs_password")
    _assert_refused(host, host.run("--yes"), "passwordless sudo")
    assert host.privileged() == ["sudo -n true"]


def test_failed_package_install_is_not_success_and_rerun_continues(tmp_path):
    host = Host(tmp_path, None)
    host.set("apt_fail")
    _assert_refused(host, host.run("--yes"), "this step failed")
    (host.state / "apt_fail").unlink()
    result = host.run("--yes")
    assert result.returncode == 0, result.output


def test_daemon_that_never_starts_is_not_success(tmp_path):
    host = Host(tmp_path, "stopped")
    host.set("no_start")
    _assert_refused(host, host.run("--yes"), "did not come up")


def test_failed_container_check_is_not_success(tmp_path):
    host = Host(tmp_path, "ok")
    host.set("run_fail")
    _assert_refused(host, host.run(), "container check failed", "cannot set memory limit")


@pytest.mark.parametrize("systemd", [True, False])
def test_stopped_daemon_is_started_the_way_the_host_allows(tmp_path, systemd):
    host = Host(tmp_path, "stopped")
    if not systemd:
        (tmp_path / "systemd").rmdir()
    result = host.run("--yes", BENCHY_INSTALL_PLATFORM="wsl")
    assert result.returncode == 0, result.output
    expected = "systemctl enable --now docker" if systemd else "service docker start"
    assert expected in host.log
    assert not any(line.startswith("apt-get") for line in host.log)
    assert ("systemd is off" in result.output) is not systemd


def test_permission_problem_only_adds_the_group(tmp_path):
    host = Host(tmp_path, "permission")
    result = host.run("--yes")
    assert result.returncode == 0, result.output
    assert {line.split()[2] for line in host.log if line.startswith("sudo -n ")} == {
        "true", "groupadd", "usermod"
    }


def test_inactive_group_needs_no_sudo_and_says_what_is_left(tmp_path):
    host = Host(tmp_path, "permission")
    host.set("in_group")
    result = host.run()
    assert result.returncode == 0, result.output
    assert host.privileged() == []
    assert "newgrp docker" in result.output
    assert "Benchy is ready" not in result.output


def test_inactive_group_without_sg_is_not_success(tmp_path):
    host = Host(tmp_path, "permission")
    host.set("in_group")
    (host.bin / "sg").unlink()
    _assert_refused(host, host.run(), "newgrp docker")


@pytest.mark.parametrize(
    "distro", ["fedora:", "linuxmint:wilma", "ubuntu:focal", "debian:bullseye", "arch:"]
)
def test_unsupported_distro_gets_instructions_not_success(tmp_path, distro):
    host = Host(tmp_path, None, distro)
    _assert_refused(host, host.run("--yes"), "https://docs.docker.com/engine/install/")
    assert host.privileged() == []


def test_conflicting_packages_are_never_removed(tmp_path):
    host = Host(tmp_path, None)
    host.set("installed", "containerd\nrunc")
    _assert_refused(host, host.run("--yes"), "sudo apt-get remove containerd runc")
    assert host.privileged() == []


def test_existing_docker_apt_source_is_reused(tmp_path):
    host = Host(tmp_path, None)
    (tmp_path / "apt" / "sources.list.d" / "docker.list").write_text(
        "deb https://download.docker.com/linux/ubuntu noble stable\n"
    )
    assert host.run("--yes").returncode == 0
    assert not any("docker.sources" in line for line in host.log)


@pytest.mark.parametrize(
    "mode,needle",
    [
        ("desktop", "Docker Desktop"),
        ("podman", "Podman"),
        ("unreachable", "DOCKER_HOST"),
    ],
)
def test_runtimes_the_installer_must_not_repair(tmp_path, mode, needle):
    host = Host(tmp_path, mode)
    env = {"DOCKER_HOST": "tcp://example.invalid:2375"} if mode == "unreachable" else {}
    _assert_refused(host, host.run("--yes", **env), needle)
    assert host.privileged() == []


def test_windows_docker_desktop_without_integration(tmp_path):
    host = Host(tmp_path, None)
    (tmp_path / "desktop.exe").write_text("")
    result = host.run(
        "--yes",
        BENCHY_INSTALL_PLATFORM="wsl",
        BENCHY_DESKTOP_EXE=str(tmp_path / "desktop.exe"),
    )
    _assert_refused(host, result, "WSL integration")
    assert host.privileged() == []


def test_wsl1_is_refused(tmp_path):
    host = Host(tmp_path, None)
    result = host.run(
        "--yes", BENCHY_INSTALL_PLATFORM="wsl", FAKE_KERNEL="4.4.0-19041-Microsoft"
    )
    _assert_refused(host, result, "WSL1")
    assert host.privileged() == []


def test_macos_without_a_runtime_gets_instructions(tmp_path):
    host = Host(tmp_path, None)
    result = host.run("--yes", BENCHY_INSTALL_PLATFORM="macos")
    _assert_refused(host, result, "Colima")
    assert host.privileged() == []


def test_sudo_invocation_is_refused(tmp_path):
    host = Host(tmp_path, "ok")
    result = host.run(FAKE_UID="0", SUDO_USER="tester")
    assert result.returncode != 0
    assert "without sudo" in result.output
    assert host.log == []


def test_skip_runtime_never_touches_docker_or_claims_ready(tmp_path):
    host = Host(tmp_path, None)
    result = host.run("--skip-runtime")
    assert result.returncode == 0, result.output
    assert "skipped and not verified" in result.output
    assert "Benchy is ready" not in result.output
    assert host.privileged() == []
    assert not any(line.startswith("docker") for line in host.log)


def test_dry_run_reports_state_without_changing_anything(tmp_path):
    host = Host(tmp_path, None)
    result = host.run(BENCHY_INSTALL_DRY_RUN="1")
    assert result.returncode == 0, result.output
    assert "Container runtime: missing" in result.output
    assert host.log == []
    assert not (tmp_path / "home").exists()


def test_unknown_option_is_an_error(tmp_path):
    host = Host(tmp_path, "ok")
    assert host.run("--unattened").returncode != 0
    assert host.log == []


# --- git, Python and venv support --------------------------------------------


def _clean(tmp_path, distro, mode=None) -> Host:
    """A host with none of git, Python or uv (and no Docker unless ``mode``)."""
    host = Host(tmp_path, mode, distro)
    for name in ("git", "python3", "uv", "curl"):
        (host.bin / name).unlink()
    (host.state / "has_venv").unlink()
    (tmp_path / "ca.crt").unlink()
    return host


@pytest.mark.parametrize(
    "distro", ["ubuntu:noble", "ubuntu:resolute", "debian:bookworm", "debian:trixie"]
)
def test_clean_machine_gets_distro_packages_after_one_question(tmp_path, distro):
    host = _clean(tmp_path, distro)
    host.answer("y")
    result = host.run(FAKE_UID="0")
    assert result.returncode == 0, result.output
    assert result.output.count("Continue? [y/N]") == 1
    notice = result.output.split("Continue?")[0]
    for needle in ("git python3 python3-venv ca-certificates", "docker-ce"):
        assert needle in notice, result.output
    assert any(
        line.startswith("apt-get") and "git python3 python3-venv ca-certificates" in line
        for line in host.log
    )
    assert any(line.startswith("venv ") for line in host.log)
    assert not any("astral-sh" in line for line in host.log)


def test_ubuntu_2204_gets_a_checked_uv_and_keeps_its_python(tmp_path):
    host = _clean(tmp_path, "ubuntu:jammy")
    # curl arrives with the packages; system python3 stays 3.10.
    host._write(host.bin / "python3", STUBS["python3"])
    result = host.run("--yes", FAKE_PYTHON="3.10.12")
    assert result.returncode == 0, result.output
    log = "\n".join(host.log)
    assert "releases/download/0." in log
    assert "git curl ca-certificates" in log
    assert not any(
        line.startswith("apt-get") and " python3" in line for line in host.log
    )
    assert "uv tool install --force --python 3.12 --from" in log
    # A rerun reuses the private uv and asks nothing.
    before = len(host.log)
    again = host.run(FAKE_PYTHON="3.10.12")
    assert again.returncode == 0, again.output
    assert "Continue?" not in again.output
    assert not any("astral-sh" in line or line.startswith("sudo") for line in host.log[before:])


@pytest.mark.parametrize("fault,needle", [("bad_sum", "SHA-256"), ("curl_fail", "download uv")])
def test_a_bad_uv_download_is_not_used(tmp_path, fault, needle):
    host = Host(tmp_path, "ok", "ubuntu:jammy")
    (host.bin / "uv").unlink()
    host.set(fault)
    _assert_refused(host, host.run("--yes", FAKE_PYTHON="3.10.12"), needle)
    assert not (tmp_path / "uv-dir").exists()


def test_an_architecture_without_a_pinned_uv_is_refused_up_front(tmp_path):
    host = _clean(tmp_path, "ubuntu:jammy")
    result = host.run("--yes", FAKE_ARCH="armv7l")
    assert result.returncode != 0, result.output
    assert "3.11" in result.output
    assert host.privileged() == []


def test_clean_machine_decline_changes_nothing(tmp_path):
    host = _clean(tmp_path, "ubuntu:noble")
    host.answer("n")
    _assert_refused(host, host.run(), "nothing was changed")
    assert host.privileged() == []
    assert not (tmp_path / "home").exists()


def test_only_venv_support_missing_installs_only_that(tmp_path):
    host = Host(tmp_path, "ok")
    (host.bin / "uv").unlink()
    (host.state / "has_venv").unlink()
    result = host.run("--yes")
    assert result.returncode == 0, result.output
    assert any(line.endswith("install -y --no-remove python3-venv") for line in host.log)
    assert not any("docker-ce" in line for line in host.log)


def test_skip_runtime_still_provides_prerequisites(tmp_path):
    host = _clean(tmp_path, "debian:trixie")
    result = host.run("--yes", "--skip-runtime")
    assert result.returncode == 0, result.output
    assert any("git python3 python3-venv" in line for line in host.log)
    assert not any(line.startswith("docker") or "docker-ce" in line for line in host.log)


def test_group_step_is_the_last_line_and_help_documents_it(tmp_path):
    host = Host(tmp_path, "permission")
    result = host.run("--yes")
    assert result.returncode == 0, result.output
    assert result.stdout.rstrip().splitlines()[-1].startswith("One step left:")
    usage = host.run("--help").output
    assert "docker' group" in usage and "exit code is still 0" in usage


# --- doctor agrees with the installer ----------------------------------------


@pytest.mark.parametrize(
    "mode,groups,installer_state",
    [
        (None, (False, False), "missing"),
        ("stopped", (False, False), "stopped"),
        ("permission", (False, False), "permission"),
        ("permission", (True, False), "group-inactive"),
        ("desktop", (False, False), "desktop-stopped"),
        ("rootless", (False, False), "rootless-stopped"),
        ("podman", (False, False), "podman"),
    ],
)
def test_doctor_and_installer_name_the_same_state(
    tmp_path, monkeypatch, mode, groups, installer_state
):
    host = Host(tmp_path, mode)
    if groups[0]:
        host.set("in_group")
    installer = host.run(BENCHY_INSTALL_DRY_RUN="1")
    assert f"Container runtime: {installer_state}\n" in installer.output, installer.output

    for key, value in host.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(doctor, "_is_wsl", lambda: False)
    monkeypatch.setattr(doctor, "_group_state", lambda: groups)
    monkeypatch.setattr(doctor.sys, "platform", "linux")
    state, fix = doctor.diagnose_docker()
    assert state == installer_state
    assert fix


def test_doctor_and_installer_run_the_same_container_check():
    script = INSTALL.read_text(encoding="utf-8")
    assert f"CHECK_SCRIPT='{doctor.SANDBOX_CHECK_SCRIPT}'" in script
    assert f"BENCHY_CHECK_IMAGE:-{doctor.SANDBOX_CHECK_IMAGE}}}" in script
    flat = " ".join(script.replace("\\\n", " ").split())
    assert " ".join(doctor.SANDBOX_CHECK_FLAGS) in flat
    caps = [
        value
        for flag, value in zip(doctor.SANDBOX_CHECK_FLAGS, doctor.SANDBOX_CHECK_FLAGS[1:])
        if flag == "--cap-add"
    ]
    assert tuple(caps) == ALLOWED_CAP_ADD


def _doctor_docker_check(tmp_path, **probes):
    from benchy.config import Settings

    return doctor.run_doctor(
        Settings.load(tmp_path / "home"),
        port_probe=lambda host, port: True,
        model_probe=lambda settings: {},
        **probes,
    )["checks"]["docker"]


def test_doctor_reports_the_exact_fix(tmp_path):
    check = _doctor_docker_check(
        tmp_path,
        docker_probe=lambda: False,
        diagnosis_probe=lambda: ("stopped", "sudo systemctl enable --now docker"),
    )
    assert check["status"] == "fail"
    assert "stopped" in check["detail"]
    assert "sudo systemctl enable --now docker" in check["detail"]


def test_doctor_fails_a_reachable_docker_that_cannot_sandbox(tmp_path):
    check = _doctor_docker_check(
        tmp_path,
        docker_probe=lambda: True,
        sandbox_probe=lambda: "the sandbox container check failed: cannot set memory limit",
    )
    assert check["status"] == "fail"
    assert "cannot set memory limit" in check["detail"]


def test_doctor_container_check_never_pulls(monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append(args)
        if args[0] == "run":
            return 0, "benchy-sandbox-ok\n"
        return 0, ""

    monkeypatch.setattr(doctor, "_docker_command", fake)
    assert doctor.docker_sandbox_problem() is None
    run = next(args for args in calls if args[0] == "run")
    assert run[run.index("--pull") + 1] == "never"
    assert calls[-1][:2] == ("network", "rm")

    calls.clear()
    monkeypatch.setattr(doctor, "_docker_command", lambda *a, **k: calls.append(a) or (1, ""))
    assert doctor.docker_sandbox_problem() is None
    assert [args[0] for args in calls] == ["image"]
