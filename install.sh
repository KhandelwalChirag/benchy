#!/usr/bin/env bash
# Benchy local installer.
#
# From a checkout:   bash install.sh
# From the internet: curl -fsSL <repo>/install.sh | bash
#
# Needs Python 3.11+ and git, and provides them on Ubuntu and Debian when they
# are missing. Uses uv when available, then pipx, then a private virtualenv. It never starts a long-running Benchy server; it prints
# the dashboard command at the end.
#
# Benchy runs benchmarks in Docker sandboxes, so setting up Docker is part of
# this install: a working Docker is used as it is; on Ubuntu and Debian (native
# or WSL2) a missing Docker Engine is installed from Docker's apt repository
# after one notice and confirmation. The install ends by running a real
# container with the limits Benchy uses.
#
#   --yes           unattended: no prompts (needs root or passwordless sudo)
#   --skip-runtime  do not check or set up Docker
# With `curl ... | bash`, pass flags as `bash -s -- --yes`.
#
# The 3.11 floor is a gate, not a label. `uv` provisions the Python it needs,
# so the host interpreter is irrelevant on that path; `pipx` builds each app's
# venv from its own default interpreter and the private-venv path uses the
# host `python3`, so those two refuse an interpreter below 3.11 before they
# clone or install, instead of failing after the banner said it was installing.
set -euo pipefail

MIN_PY_MAJOR=3
MIN_PY_MINOR=11

REPO_URL="${BENCHY_REPO_URL:-https://github.com/KhandelwalChirag/benchy.git}"
REF="${BENCHY_INSTALL_REF:-master}"
INSTALL_DIR="${BENCHY_INSTALL_DIR:-$HOME/.benchy/src}"

say() { printf '%s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

ASSUME_YES="${BENCHY_INSTALL_YES:-0}"
SKIP_RUNTIME="${BENCHY_INSTALL_SKIP_RUNTIME:-0}"
for arg in "$@"; do
  case "$arg" in
    -y|--yes|--unattended) ASSUME_YES=1 ;;
    --skip-runtime) SKIP_RUNTIME=1 ;;
    -h|--help)
      cat <<'HELP'
usage: bash install.sh [--yes] [--skip-runtime]

  --yes, --unattended  no prompts; needs root or passwordless sudo
  --skip-runtime       do not check or set up Docker (git and Python still are)

On Ubuntu 22.04/24.04/26.04/26.10 and Debian 12/13 (native or WSL2) anything
missing (git, Python 3.11+ with venv, Docker) is listed once and installed after
one confirmation. Exit 0 means installed and checked, with one possible
exception: if you were just added to the 'docker' group, this shell does not
have it yet. The exit code is still 0 and the last line names that one step
(open a new terminal). Unattended callers can use
`sg docker -c 'benchy ...'` in the meantime. Any other problem exits non-zero.
HELP
      exit 0
      ;;
    *) fail "unknown option: $arg (see --help)" ;;
  esac
done

# py_at_least <version> <major> <minor>: true when <version> >= <major>.<minor>.
# Numeric per-component comparison (awk), so "3.9" is below "3.11" and an
# unparsable version fails the check instead of passing it.
py_at_least() {
  awk -v have="$1" -v want="$2.$3" 'BEGIN {
    split(have, h, "."); split(want, w, ".")
    for (i = 1; i <= 2; i++) {
      if (h[i] + 0 > w[i] + 0) exit 0
      if (h[i] + 0 < w[i] + 0) exit 1
    }
    exit 0
  }'
}

PLATFORM="linux"
case "$(uname -s 2>/dev/null || echo unknown)" in
  Darwin) PLATFORM="macos" ;;
  Linux)
    if grep -qi microsoft /proc/version 2>/dev/null; then PLATFORM="wsl"; fi
    ;;
esac
PLATFORM="${BENCHY_INSTALL_PLATFORM:-$PLATFORM}"

# --- container runtime -------------------------------------------------------
# benchy/doctor.py classifies the same states and repeats the same container
# check; tests/launch keeps the two in step.
CHECK_IMAGE="${BENCHY_CHECK_IMAGE:-busybox:stable}"
CHECK_SCRIPT='p=$(cat /sys/fs/cgroup/pids.max 2>/dev/null || cat /sys/fs/cgroup/pids/pids.max); m=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || cat /sys/fs/cgroup/memory/memory.limit_in_bytes); [ "$p" = 128 ] && [ "$m" = 268435456 ] && grep -q host.docker.internal /etc/hosts && echo benchy-sandbox-ok'
DOCKER_DOCS="https://docs.docker.com/engine/install/"
APT_DIR="${BENCHY_APT_DIR:-/etc/apt}"
OS_RELEASE="${BENCHY_OS_RELEASE:-/etc/os-release}"
SYSTEMD_DIR="${BENCHY_SYSTEMD_DIR:-/run/systemd/system}"
DESKTOP_EXE="${BENCHY_DESKTOP_EXE:-/mnt/c/Program Files/Docker/Docker/Docker Desktop.exe}"
USE_SG=0
DOCKER_STATE=""
DOCKER_ERROR=""

not_ready() {
  printf 'error: %s\n' "$*" >&2
  printf '%s\n' \
    "Benchy is NOT ready to run Docker-sandboxed benchmarks." \
    "Fix the problem above and run the installer again; it continues from here." \
    "(--skip-runtime installs Benchy without Docker sandboxing.)" >&2
  exit 1
}

has() { command -v "$1" >/dev/null 2>&1; }
current_user() { id -un; }
is_root() { [ "$(id -u)" = "0" ]; }
# Group database (what a new login gets) versus this process's groups.
in_group_database() { id -nG "$(current_user)" 2>/dev/null | tr ' ' '\n' | grep -qx docker; }
in_group_process() { id -nG 2>/dev/null | tr ' ' '\n' | grep -qx docker; }
has_systemd() { [ -d "$SYSTEMD_DIR" ]; }

start_command() {
  if has_systemd; then echo "systemctl enable --now docker"; else echo "service docker start"; fi
}

# Sets DOCKER_STATE (and DOCKER_ERROR). Read-only.
detect_docker() {
  local path out version
  DOCKER_ERROR=""
  path="$(command -v docker 2>/dev/null || true)"
  if [ -n "$path" ]; then
    version="$(docker info --format '{{.ServerVersion}}' 2>/dev/null || true)"
    if [ -n "$version" ] && [ "$version" != "<no value>" ]; then
      DOCKER_STATE="ok"
      return 0
    fi
    out="$(docker info --format '{{.ServerVersion}}' 2>&1 || true)"
    DOCKER_ERROR="$out"
  fi

  # Windows Docker Desktop without WSL integration leaves no usable docker here.
  if [ "$PLATFORM" = "wsl" ] && ! has dockerd && [ -e "$DESKTOP_EXE" ]; then
    case "$path" in
      ""|/mnt/*) DOCKER_STATE="desktop-integration"; return 0 ;;
    esac
    case "$DOCKER_ERROR" in
      *"could not be found in this WSL"*) DOCKER_STATE="desktop-integration"; return 0 ;;
    esac
  fi
  if [ -z "$path" ]; then DOCKER_STATE="missing"; return 0; fi
  case "$PLATFORM:$path" in
    wsl:/mnt/*) DOCKER_STATE="missing"; return 0 ;;
  esac

  if [ -n "${DOCKER_HOST:-}" ]; then DOCKER_STATE="remote"; return 0; fi
  case "$(docker --version 2>/dev/null || true)" in
    *[Pp]odman*) DOCKER_STATE="podman"; return 0 ;;
  esac
  case "$(readlink -f "$path" 2>/dev/null || echo "$path") $DOCKER_ERROR" in
    *docker-desktop*|*.docker/desktop*|*dockerDesktopLinuxEngine*)
      DOCKER_STATE="desktop-stopped"; return 0 ;;
  esac
  case "$DOCKER_ERROR" in
    *"/run/user/"*) DOCKER_STATE="rootless-stopped" ;;
    *"permission denied"*)
      if ! in_group_database; then DOCKER_STATE="permission"
      elif ! in_group_process; then DOCKER_STATE="group-inactive"
      else DOCKER_STATE="unknown"; fi ;;
    *"Cannot connect to the Docker daemon"*|*"failed to connect to the docker API"*|*"Is the docker daemon running"*)
      if has dockerd; then DOCKER_STATE="stopped"; else DOCKER_STATE="missing"; fi ;;
    *) DOCKER_STATE="unknown" ;;
  esac
}

# Returns 0 on consent. One question, asked before the first privileged step.
confirm() {
  local answer="" tty="${BENCHY_INSTALL_TTY:-/dev/tty}"
  [ "$ASSUME_YES" = "1" ] && return 0
  if [ -t 0 ]; then
    printf 'Continue? [y/N] '
    read -r answer || true
  elif { : < "$tty"; } 2>/dev/null; then
    printf 'Continue? [y/N] '
    read -r answer < "$tty" || true
  else
    say "No terminal to ask on; rerun with --yes to approve without a prompt."
    return 1
  fi
  case "$answer" in
    y|Y|yes|YES|Yes) return 0 ;;
    *) return 1 ;;
  esac
}

as_root() {
  if is_root; then
    "$@" </dev/null
  elif [ "$ASSUME_YES" = "1" ]; then
    sudo -n "$@" </dev/null
  else
    sudo "$@" </dev/null
  fi
}

step() { as_root "$@" || not_ready "this step failed: $*"; }

require_sudo() {
  is_root && return 0
  has sudo || not_ready "administrator rights are needed and sudo is not available; rerun as root."
  if [ "$ASSUME_YES" = "1" ]; then
    sudo -n true 2>/dev/null || not_ready "--yes cannot type a sudo password; run as root or with passwordless sudo, or drop --yes."
  else
    sudo -v || not_ready "sudo authentication failed."
  fi
}

group_notice() {
  say "  - add user '$(current_user)' to the 'docker' group."
  say "    Membership of the docker group is root-equivalent: anything running as"
  say "    this user can take full control of this machine."
  say "    Rootless Docker avoids that but is not set up or verified by Benchy."
}

manual_install() {
  say "Install Docker Engine by following Docker's instructions: $DOCKER_DOCS"
  say "then make 'docker info' work as your user and run this installer again."
}

# Sets APT_DISTRO and APT_SUITE, or stops for anything not verified.
UV_VERSION="0.14.0"
UV_SHA256_X86_64="5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9"
UV_SHA256_AARCH64="8c02faed8eca1fba99194a9ee56c4795ff78d894bb28559cc2898257d7a88fef"
UV_DIR="${BENCHY_UV_DIR:-${HOME:-/root}/.benchy/bin}"
CA_FILE="${BENCHY_CA_FILE:-/etc/ssl/certs/ca-certificates.crt}"
SYSTEM_PYTHON="${BENCHY_SYSTEM_PYTHON:-/usr/bin/python3}"
APT_DISTRO=""
APT_SUITE=""
FOUND_DISTRO=""
APT_PKGS=""
NEED_UV=0
PY_FROM_APT=0
DOCKER_PLAN="none"

# Sets APT_DISTRO and APT_SUITE; false for anything not verified.
supported_distro() {
  local id="" suite=""
  case "$PLATFORM" in linux|wsl) ;; *) return 1 ;; esac
  if [ -r "$OS_RELEASE" ]; then
    # shellcheck disable=SC1090
    id="$(. "$OS_RELEASE" && printf '%s' "${ID:-}")"
    # shellcheck disable=SC1090
    suite="$(. "$OS_RELEASE" && printf '%s' "${UBUNTU_CODENAME:-${VERSION_CODENAME:-}}")"
  fi
  FOUND_DISTRO="${id:-unknown} $suite"
  case "$id:$suite" in
    ubuntu:jammy|ubuntu:noble|ubuntu:resolute|ubuntu:stonking|debian:bookworm|debian:trixie)
      APT_DISTRO="$id"; APT_SUITE="$suite" ;;
    *) return 1 ;;
  esac
  has apt-get && has dpkg && has dpkg-query
}

check_supported_distro() {
  supported_distro && return 0
  manual_install
  not_ready "automatic Docker setup supports Ubuntu 22.04/24.04/26.04/26.10 and Debian 12/13 only (found: $FOUND_DISTRO)."
}

check_no_conflicts() {
  local pkg found=""
  for pkg in docker.io docker-compose docker-compose-v2 docker-doc docker-buildx podman-docker containerd runc; do
    case "$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)" in
      *"install ok installed"*) found="$found $pkg" ;;
    esac
  done
  [ -z "$found" ] && return 0
  say "These installed packages conflict with Docker's official packages:$found"
  say "Benchy will not remove them for you. If nothing else needs them:"
  say "  sudo apt-get remove$found"
  not_ready "conflicting packages are installed."
}

install_engine() {
  local keyring="$APT_DIR/keyrings/docker.asc" list="$APT_DIR/sources.list.d/docker.sources" tmp arch
  local apt="env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120"
  # An existing Docker source (any file name) is reused: a second one with a
  # different Signed-By would break apt for the whole machine.
  local existing
  existing="$(grep -ls 'download\.docker\.com' "$APT_DIR/sources.list" "$APT_DIR"/sources.list.d/* 2>/dev/null | grep -vx "$list" || true)"
  # $apt is a fixed word list, split on purpose.
  step $apt update
  step $apt install -y --no-remove ca-certificates curl
  if [ -z "$existing" ]; then
    step install -m 0755 -d "$APT_DIR/keyrings"
    step curl -fsSL "https://download.docker.com/linux/$APT_DISTRO/gpg" -o "$keyring"
    step chmod a+r "$keyring"
    arch="$(dpkg --print-architecture)"
    tmp="$(mktemp)"
    printf 'Types: deb\nURIs: https://download.docker.com/linux/%s\nSuites: %s\nComponents: stable\nArchitectures: %s\nSigned-By: %s\n' \
      "$APT_DISTRO" "$APT_SUITE" "$arch" "$keyring" > "$tmp"
    step install -m 0644 "$tmp" "$list"
    rm -f "$tmp"
  fi
  if ! as_root $apt update; then
    [ -n "$existing" ] || as_root rm -f "$list" || true
    not_ready "apt could not read Docker's repository."
  fi
  step $apt install -y --no-remove docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  hash -r
}

start_engine() {
  local tries=0
  # Word splitting of the fixed command is intended.
  step $(start_command)
  until [ -n "$(as_root docker info --format '{{.ServerVersion}}' 2>/dev/null || true)" ]; do
    tries=$((tries + 1))
    if [ "$tries" -ge 30 ]; then
      not_ready "the Docker daemon did not come up. Check: sudo journalctl -u docker (without systemd: /var/log/docker.log)."
    fi
    sleep 1
  done
}

join_group() {
  is_root && return 0
  in_group_database && return 0
  step groupadd -f docker
  step usermod -aG docker "$(current_user)"
}

# After a change: does this shell reach the daemon, or only a new login?
settle_access() {
  detect_docker
  case "$DOCKER_STATE" in
    ok) ;;
    group-inactive) use_new_group ;;
    *) not_ready "Docker is still not usable after setup: ${DOCKER_ERROR:-$DOCKER_STATE}" ;;
  esac
}

use_new_group() {
  has sg || not_ready "your docker group membership is not active in this shell. Run 'newgrp docker' (or log out and in) and run the installer again."
  USE_SG=1
}

docker_as_user() {
  if [ "$USE_SG" = "1" ]; then
    # sg runs /bin/sh; every argument here is a single line, so %q is safe.
    sg docker -c "$(printf '%q ' docker "$@")" </dev/null
  else
    docker "$@" </dev/null
  fi
}

check_sandbox() {
  local net="benchy-check-$$" out status=0
  say "Running a container check with Benchy's sandbox limits ($CHECK_IMAGE)..."
  docker_as_user network create --driver bridge "$net" >/dev/null \
    || not_ready "Docker could not create a bridge network."
  out="$(docker_as_user run --rm --network "$net" \
    --cap-drop ALL --cap-add DAC_OVERRIDE --cap-add CHOWN --cap-add FOWNER \
    --cap-add SETUID --cap-add SETGID --security-opt no-new-privileges \
    --pids-limit 128 --memory 256m --cpus 1 \
    --add-host host.docker.internal:host-gateway \
    "$CHECK_IMAGE" sh -c "$CHECK_SCRIPT" 2>&1)" || status=$?
  docker_as_user network rm "$net" >/dev/null 2>&1 || say "warning: could not remove network $net"
  case "$status:$out" in
    0:*benchy-sandbox-ok*) say "Container check passed." ;;
    *)
      printf '%s\n' "$out" >&2
      not_ready "the container check failed (limits, bridge network, host gateway, or image pull)." ;;
  esac
}

# Read-only: what Docker needs, or stop here if the installer cannot fix it.
plan_runtime() {
  if [ "$PLATFORM" = "wsl" ]; then
    case "$(uname -r 2>/dev/null || true)" in
      *-Microsoft) not_ready "this is WSL1, which cannot run Docker. In Windows run: wsl --set-version <distro> 2" ;;
    esac
  fi
  detect_docker
  say "Container runtime: $DOCKER_STATE"
  if [ "$PLATFORM" = "macos" ] && [ "$DOCKER_STATE" != "ok" ]; then
    say "Benchy does not set up Docker on macOS. Install and start Docker Desktop,"
    say "OrbStack, or Colima, confirm 'docker info' works, then run this again."
    not_ready "no working container runtime."
  fi
  case "$DOCKER_STATE" in
    ok|group-inactive) ;;
    missing)
      check_supported_distro
      check_no_conflicts
      DOCKER_PLAN="install" ;;
    stopped) DOCKER_PLAN="start" ;;
    permission) DOCKER_PLAN="group" ;;
    rootless-stopped) DOCKER_PLAN="rootless" ;;
    desktop-integration)
      say "Docker Desktop is installed on Windows but this distro cannot use it."
      say "Start Docker Desktop, then in Settings > Resources > WSL integration enable"
      say "this distro and Apply."
      not_ready "Docker Desktop is not connected to this distro." ;;
    desktop-stopped) not_ready "start Docker Desktop and wait until it is running (on WSL2 also check Settings > Resources > WSL integration)." ;;
    remote) not_ready "DOCKER_HOST=$DOCKER_HOST is not reachable. Fix or unset it. $DOCKER_ERROR" ;;
    podman) not_ready "'docker' is Podman here, which Benchy has not been verified with. Install Docker Engine: $DOCKER_DOCS" ;;
    *) not_ready "Docker is not usable: ${DOCKER_ERROR:-unknown error}" ;;
  esac
}

needs_sudo() {
  [ -n "$APT_PKGS" ] && return 0
  case "$DOCKER_PLAN" in install|start|group) return 0 ;; esac
  return 1
}

# The one notice and the one question, covering everything that will change.
announce_and_confirm() {
  if [ -z "$APT_PKGS" ] && [ "$NEED_UV" = "0" ] && [ "$DOCKER_PLAN" = "none" ]; then
    return 0
  fi
  say ""
  say "Benchy needs a few things that are missing or not running. This installer will:"
  if [ -n "$APT_PKGS" ]; then
    say "  - with sudo, install these $APT_DISTRO packages:$APT_PKGS"
  fi
  if [ "$NEED_UV" = "1" ]; then
    say "  - download uv $UV_VERSION from github.com/astral-sh/uv, check its SHA-256, and put"
    say "    it in $UV_DIR; uv then downloads a private Python 3.12 for Benchy."
    say "    The system Python is not changed."
  fi
  case "$DOCKER_PLAN" in
    install)
      say "  - with sudo, add Docker's signed apt repository (download.docker.com) for $APT_DISTRO $APT_SUITE"
      say "  - install docker-ce, docker-ce-cli, containerd.io and the buildx and compose plugins"
      say "    (Docker runs the isolated benchmark sandboxes)"
      say "  - start the Docker service ($(start_command))"
      is_root || group_notice ;;
    start)
      say "  - with sudo, run: $(start_command)"
      is_root || in_group_database || group_notice ;;
    group)
      say "  - with sudo (Docker is running but this user may not use its socket):"
      group_notice ;;
    rootless) say "  - run: systemctl --user start docker" ;;
  esac
  confirm || not_ready "setup was declined; nothing was changed."
  if needs_sudo; then require_sudo; fi
}

install_packages() {
  local apt="env DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=120"
  [ -n "$APT_PKGS" ] || return 0
  # $apt and $APT_PKGS are word lists, split on purpose.
  step $apt update
  step $apt install -y --no-remove $APT_PKGS
  hash -r
}

install_uv() {
  local arch sha triple tmp
  [ "$NEED_UV" = "1" ] || return 0
  arch="$(uname -m)"
  case "$arch" in
    x86_64|amd64) triple="x86_64-unknown-linux-gnu"; sha="$UV_SHA256_X86_64" ;;
    *) triple="aarch64-unknown-linux-gnu"; sha="$UV_SHA256_AARCH64" ;;
  esac
  tmp="$(mktemp -d)"
  say "Downloading uv $UV_VERSION..."
  curl -fsSL --proto '=https' -o "$tmp/uv.tar.gz" \
    "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$triple.tar.gz" </dev/null \
    || not_ready "could not download uv."
  printf '%s  %s\n' "$sha" "$tmp/uv.tar.gz" | sha256sum -c - >/dev/null 2>&1 \
    || { rm -rf "$tmp"; not_ready "the uv download does not match its expected SHA-256; it was not used."; }
  tar -xzf "$tmp/uv.tar.gz" -C "$tmp" </dev/null || not_ready "could not unpack uv."
  mkdir -p "$UV_DIR"
  cp "$tmp/uv-$triple/uv" "$UV_DIR/uv"
  chmod 755 "$UV_DIR/uv"
  rm -rf "$tmp"
  export PATH="$UV_DIR:$PATH"
}

apply_runtime() {
  case "$DOCKER_PLAN" in
    install)
      install_engine
      start_engine
      join_group
      settle_access ;;
    start)
      start_engine
      join_group
      settle_access ;;
    group)
      join_group
      settle_access ;;
    rootless)
      systemctl --user start docker || not_ready "systemctl --user start docker failed."
      settle_access ;;
    none) [ "$DOCKER_STATE" != "group-inactive" ] || use_new_group ;;
  esac
  check_sandbox
}

PY_VERSION="none"
if has python3; then
  PY_VERSION="$(python3 -V 2>&1 | awk '{print $2}' || true)"
  PY_VERSION="${PY_VERSION:-unknown}"
fi
# A uv that an earlier run of this installer put in place.
if ! has uv && [ -x "$UV_DIR/uv" ]; then export PATH="$UV_DIR:$PATH"; fi

# pipx builds each app venv from its own default interpreter, which need not be
# $PATH's python3, so ask it rather than blaming the host version. The probe
# runs with HOME in a throwaway dir: pipx creates its state directories on
# first use, and a dry run must not write the caller's HOME.
probe_pipx_python() {
  local probe_home pipx_py
  probe_home="$(mktemp -d 2>/dev/null || true)"
  [ -n "$probe_home" ] || return 0
  pipx_py="$(HOME="$probe_home" PIPX_HOME="$probe_home/pipx" \
    PIPX_BIN_DIR="$probe_home/bin" \
    pipx environment --value PIPX_DEFAULT_PYTHON 2>/dev/null || true)"
  rm -rf "$probe_home"
  printf '%s' "$pipx_py"
}

# Which installer runs, and which interpreter that installer will build its
# environment from. Keep the two separate: the banner must name the interpreter
# that is actually used, not just whatever `python3` happens to be.
if has uv; then
  INSTALLER="uv"
elif has pipx; then
  INSTALLER="pipx"
else
  INSTALLER="venv"
fi

INSTALL_PY="$PY_VERSION"
INSTALL_PY_NOTE="system python3"
if [ "$INSTALLER" = "pipx" ]; then
  PIPX_PY="$(probe_pipx_python)"
  if [ -n "$PIPX_PY" ] && [ -x "$PIPX_PY" ]; then
    INSTALL_PY="$("$PIPX_PY" -V 2>&1 | awk '{print $2}' || true)"
    INSTALL_PY="${INSTALL_PY:-unknown}"
    INSTALL_PY_NOTE="pipx default interpreter ($PIPX_PY)"
  else
    INSTALL_PY_NOTE="pipx default interpreter (unreported)"
  fi
fi

venv_capable() {
  has python3 && py_at_least "$PY_VERSION" "$MIN_PY_MAJOR" "$MIN_PY_MINOR" \
    && python3 -c 'import ensurepip, venv' >/dev/null 2>&1
}

add_pkg() { APT_PKGS="$APT_PKGS $1"; }

# What is missing to install and run Benchy itself. Read-only. Where nothing
# can be provided (unsupported host) the choice above stands and is gated below.
plan_prerequisites() {
  local can=0 python_path
  if supported_distro; then can=1; fi
  if ! has git && [ "$can" = "1" ]; then add_pkg git; fi
  if [ "$INSTALLER" = "pipx" ] && py_at_least "$INSTALL_PY" "$MIN_PY_MAJOR" "$MIN_PY_MINOR"; then
    :
  elif [ "$INSTALLER" != "uv" ] && venv_capable && [ "$INSTALLER" = "venv" ]; then
    :
  elif [ "$INSTALLER" != "uv" ] && [ "$can" = "1" ]; then
    python_path="$(command -v python3 || true)"
    # Distro Python where it is new enough (every supported release except
    # Ubuntu 22.04, which ships 3.10) and would be the python3 that gets used.
    if [ "$APT_SUITE" != "jammy" ] \
      && { [ -z "$python_path" ] || { [ "$python_path" = "$SYSTEM_PYTHON" ] \
        && py_at_least "$PY_VERSION" "$MIN_PY_MAJOR" "$MIN_PY_MINOR"; }; }; then
      INSTALLER="venv"
      PY_FROM_APT=1
      [ -n "$python_path" ] || add_pkg python3
      add_pkg python3-venv
      INSTALL_PY_NOTE="$APT_DISTRO python3"
      [ -n "$python_path" ] || INSTALL_PY="from apt"
    elif venv_capable; then
      INSTALLER="venv"
      INSTALL_PY="$PY_VERSION"
      INSTALL_PY_NOTE="system python3"
    else
      case "$(uname -m)" in
        x86_64|amd64|aarch64|arm64) INSTALLER="uv"; NEED_UV=1 ;;
      esac
      if [ "$NEED_UV" = "1" ]; then
        has curl || add_pkg curl
      fi
    fi
  fi
  if { [ -n "$APT_PKGS" ] || [ "$NEED_UV" = "1" ]; } && [ ! -s "$CA_FILE" ]; then
    add_pkg ca-certificates
  fi
}
plan_prerequisites

say "Platform: $PLATFORM"
say "System Python: $PY_VERSION"
if [ "$INSTALLER" = "uv" ]; then
  say "Install interpreter: uv-managed Python $MIN_PY_MAJOR.$MIN_PY_MINOR+ (uv provisions its own)"
else
  say "Install interpreter: Python $INSTALL_PY ($INSTALL_PY_NOTE)"
fi

# Gate on the interpreter the chosen path will really use. `uv` downloads what
# it needs, so only the host-interpreter paths can fail this.
case "$INSTALLER" in
  uv) INSTALLER_LABEL="uv tool" ;;
  pipx) INSTALLER_LABEL="pipx" ;;
  *) INSTALLER_LABEL="private virtualenv" ;;
esac
REFUSAL=""
if [ "$INSTALLER" != "uv" ] && [ "$PY_FROM_APT" = "0" ] \
  && ! py_at_least "$INSTALL_PY" "$MIN_PY_MAJOR" "$MIN_PY_MINOR"; then
  REFUSAL="benchy needs Python $MIN_PY_MAJOR.$MIN_PY_MINOR+, but the $INSTALLER_LABEL path builds its environment from Python $INSTALL_PY ($INSTALL_PY_NOTE). Install uv (it provisions its own interpreter) or a newer Python $MIN_PY_MAJOR.$MIN_PY_MINOR+."
fi
if ! has git && [ -z "$APT_PKGS" ]; then REFUSAL="git is required"; fi
DRY_RUN="${BENCHY_INSTALL_DRY_RUN:-0}"
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && [ "$DRY_RUN" != "1" ] && is_root; then
  fail "run the installer without sudo (it asks for sudo itself); otherwise Benchy is installed for root."
fi
if [ -n "$REFUSAL" ] && [ "$DRY_RUN" != "1" ]; then
  fail "$REFUSAL"
fi

if [ -f ./pyproject.toml ] && grep -q 'name = "benchy"' ./pyproject.toml 2>/dev/null; then
  SRC="$(pwd)"
  CHECKOUT=1
  say "Installing Benchy from this checkout: $SRC"
else
  SRC="$INSTALL_DIR"
  CHECKOUT=0
fi

if [ "$DRY_RUN" = "1" ]; then
  say ""
  say "Dry run: no files were written and no packages were installed."
  if [ "$CHECKOUT" = "0" ]; then
    if [ -d "$SRC/.git" ]; then
      say "Would update checkout: $SRC"
    else
      say "Would clone $REPO_URL@$REF into $SRC"
    fi
  fi
  if [ -n "$REFUSAL" ]; then
    say "Would refuse: $REFUSAL"
  elif [ "$INSTALLER" = "uv" ]; then
    [ -z "$APT_PKGS" ] || say "Would install packages:$APT_PKGS"
    [ "$NEED_UV" = "0" ] || say "Would download uv $UV_VERSION and verify its SHA-256"
    say "Would run: uv tool install --force --from $SRC benchy"
  elif [ "$INSTALLER" = "pipx" ]; then
    say "Would run: pipx install --force $SRC"
  else
    [ -z "$APT_PKGS" ] || say "Would install packages:$APT_PKGS"
    say "Would create $INSTALL_DIR/.venv and install $SRC"
  fi
  if [ "$SKIP_RUNTIME" = "1" ]; then
    say "Would skip the container runtime (--skip-runtime)"
  else
    # docker may create ~/.docker on first use; a dry run must not.
    if [ ! -d "${HOME:-}/.docker" ]; then
      PROBE_HOME="$(mktemp -d)"
      REAL_HOME="${HOME:-}"
      export HOME="$PROBE_HOME"
      detect_docker
      export HOME="$REAL_HOME"
      rm -rf "$PROBE_HOME"
    else
      detect_docker
    fi
    say "Container runtime: $DOCKER_STATE"
    say "Would set up Docker if needed and run a container check"
  fi
  say "Would run: benchy doctor"
  say "Would run: benchy dashboard"
  say "Would run: benchy up --open"
  exit 0
fi

if [ "$SKIP_RUNTIME" = "1" ]; then
  say "Skipping the container runtime (--skip-runtime)."
else
  plan_runtime
fi
announce_and_confirm
install_packages
install_uv
has git || not_ready "git is still missing."
if [ "$PY_FROM_APT" = "1" ]; then
  PY_VERSION="$(python3 -V 2>&1 | awk '{print $2}' || true)"
  venv_capable || not_ready "python3 is still not Python $MIN_PY_MAJOR.$MIN_PY_MINOR+ with venv support."
fi
if [ "$SKIP_RUNTIME" != "1" ]; then apply_runtime; fi

if [ "$CHECKOUT" = "0" ]; then
  if [ -d "$SRC/.git" ]; then
    say "Updating Benchy checkout: $SRC"
    git -C "$SRC" fetch --quiet origin "$REF" || fail "could not fetch $REF from $REPO_URL"
    git -C "$SRC" checkout --quiet FETCH_HEAD
  else
    say "Cloning Benchy into $SRC"
    mkdir -p "$(dirname "$SRC")"
    git clone --quiet --depth 1 --branch "$REF" "$REPO_URL" "$SRC" \
      || fail "could not clone $REPO_URL (private repos need access)"
  fi
fi

ORIGINAL_PATH="$PATH"
case "$INSTALLER" in
  uv)
    say "Installing with uv tool..."
    if [ -x "$UV_DIR/uv" ] && [ "$(command -v uv)" = "$UV_DIR/uv" ]; then
      # Our private uv: name the Python, so an older system one is never picked.
      uv tool install --force --python 3.12 --from "$SRC" benchy
    else
      uv tool install --force --from "$SRC" benchy
    fi
    BIN_DIR="$(uv tool dir --bin 2>/dev/null || true)"
    if [ -n "$BIN_DIR" ]; then export PATH="$BIN_DIR:$PATH"; fi
    ;;
  pipx)
    say "Installing with pipx..."
    pipx install --force "$SRC"
    ;;
  venv)
    VENV="$INSTALL_DIR/.venv"
    say "uv/pipx not found; creating a private virtualenv at $VENV"
    python3 -m venv "$VENV"
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet "$SRC"
    mkdir -p "$HOME/.local/bin"
    ln -sf "$VENV/bin/benchy" "$HOME/.local/bin/benchy"
    export PATH="$HOME/.local/bin:$PATH"
    ;;
esac

command -v benchy >/dev/null 2>&1 || fail "benchy was installed but is not on PATH"

say ""
say "Benchy installed."
say "  benchy doctor      # first-run checks"
say "  benchy up --open   # start the live dashboard"
say ""
benchy doctor || true
say ""
benchy dashboard || true
say ""
# `benchy` must be found by name in the user's next shell.
PATH_STEP=0
BENCHY_AT="$(command -v benchy)"
case ":$ORIGINAL_PATH:" in
  *":${BENCHY_AT%/*}:"*) ;;
  *) PATH_STEP=1; say "benchy is at $BENCHY_AT, which is not on this shell's PATH." ;;
esac
if [ "$SKIP_RUNTIME" != "1" ] && [ "$PLATFORM" = "wsl" ] && ! has_systemd && has dockerd; then
  say "Note: systemd is off in this distro, so Docker does not start with WSL."
  say "After a WSL restart run: sudo service docker start"
fi
if [ "$SKIP_RUNTIME" = "1" ]; then
  say "Benchy is installed. Docker was skipped and not verified; see 'benchy doctor'."
elif [ "$USE_SG" = "1" ]; then
  say "Benchy is installed and the container check passed."
  if [ "$PLATFORM" = "wsl" ]; then
    say "(If a new terminal still cannot use Docker, run 'wsl --shutdown' in Windows when no other WSL work is running.)"
  fi
  if [ "$PATH_STEP" = "1" ]; then
    say "One step left: log out and back in (new 'docker' group, and ${BENCHY_AT%/*} on PATH)."
  else
    say "One step left: open a new terminal, or run 'newgrp docker', to get the new 'docker' group."
  fi
  exit 0
else
  say "Benchy is ready to run Docker-sandboxed benchmarks."
fi
if [ "$PATH_STEP" = "1" ]; then
  say "One step left: open a new login shell, or run: export PATH=\"${BENCHY_AT%/*}:\$PATH\""
fi
