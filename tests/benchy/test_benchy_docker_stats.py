"""``docker stats`` output parsing and the sandbox sample that uses it."""

from __future__ import annotations

import subprocess
import uuid

import pytest

from benchy.execution.factory import docker_available
from benchy.kernel.exec import local_docker
from benchy.kernel.exec.local_docker import DockerSandbox, _bytes, _parse_stats


@pytest.mark.parametrize(
    "text,expected",
    [
        ("0B", 0),
        ("648B", 648),
        ("1.45kB", 1450),
        ("12.3MB", 12_300_000),
        ("2GB", 2_000_000_000),
        ("512KiB", 512 * 1024),
        ("3.5MiB", 3_670_016),
        (" 7.456GiB ", round(7.456 * 2**30)),
        ("1.029e+03MB", 1_029_000_000),
        ("--", None),
        ("", None),
        (None, None),
        ("12XB", None),
    ],
)
def test_sizes(text, expected):
    assert _bytes(text) == expected


def test_a_real_row():
    row = {
        "CPUPerc": "0.07%", "MemUsage": "21.5MiB / 7.456GiB", "MemPerc": "0.28%",
        "NetIO": "1.17kB / 126B", "BlockIO": "0B / 0B", "PIDs": "3",
    }
    assert _parse_stats(row) == {
        "cpu_pct": 0.07,
        "mem_bytes": round(21.5 * 2**20),
        "mem_limit_bytes": round(7.456 * 2**30),
        "pids": 3,
        "net_rx_bytes": 1170,
        "net_tx_bytes": 126,
    }


def test_unknown_values_are_omitted_not_zeroed():
    row = {"CPUPerc": "--", "MemUsage": "-- / --", "NetIO": "--", "PIDs": "--"}
    assert _parse_stats(row) == {"pids": 0}


@pytest.mark.skipif(not docker_available(), reason="Docker is not available")
def test_stats_of_a_real_container():
    name = f"benchy-stats-test-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "python:3.12-slim", "sleep", "60"],
        check=True, capture_output=True, timeout=600,
    )
    try:
        sandbox = DockerSandbox.__new__(DockerSandbox)
        sandbox.container_id = name
        sandbox._destroyed = False
        stats = sandbox.stats()
    finally:
        subprocess.run(["docker", "kill", name], capture_output=True, timeout=60)
    assert stats["mem_bytes"] > 0 and stats["mem_limit_bytes"] > stats["mem_bytes"]
    assert stats["pids"] >= 1 and stats["cpu_pct"] >= 0
    assert stats["net_rx_bytes"] >= 0 and stats["oom_killed"] is False
    assert local_docker._percent("12.5%") == 12.5
