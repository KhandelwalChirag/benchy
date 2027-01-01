"""Fetching, classifying and preparing a benchmark release (offline, no Docker).

Every task here is synthetic. Downloads go to an HTTP server on 127.0.0.1.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import tarfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from benchy import benchmark_sources, verification
from benchy.benchmark_sources import BenchmarkSourceError, fetch_benchmark, prepare_benchmark
from benchy.benchmark_sources.compat import Host, counts_by_class, starter_order
from benchy.benchmark_sources.download import download_verified, install_release, sha256_file
from benchy.benchmark_sources.health import HealthRunner
from benchy.benchmark_sources.release import TERMINAL_BENCH_4_1, Release
from benchy.benchmarks import _require_verdict_file
from benchy.config import Settings
from benchy.kernel.tasks.terminal_bench import load_terminal_bench
from benchy.store import Store

PIN = "registry.example/tb:{}@sha256:" + "a" * 64
HOST = Host(memory_mb=8000, cpus=8)
GOLD = "echo THE-ORACLE-ANSWER > /app/answer.txt\n"


def write_task(
    root: Path,
    name: str,
    *,
    memory: int = 1024,
    gpus: int = 0,
    category: str = "Software",
    extra_toml: str = "",
    compose: bool = False,
    test_sh: str = "echo 1 > /logs/verifier/reward.txt\n",
) -> Path:
    task = root / name
    (task / "environment").mkdir(parents=True)
    (task / "tests").mkdir()
    (task / "solution").mkdir()
    (task / "environment" / "Dockerfile").write_text("FROM scratch\nWORKDIR /app\n")
    (task / "tests" / "Dockerfile").write_text("FROM scratch\n")
    (task / "tests" / "test.sh").write_text(test_sh)
    (task / "solution" / "solve.sh").write_text(GOLD)
    (task / "instruction.md").write_text(f"Do {name}.")
    (task / "task.toml").write_text(
        'artifacts = ["/app/answer.txt"]\n'
        f"{extra_toml}"
        f'[task]\nname = "synthetic/{name}"\nversion = "1.0"\n'
        f'[metadata]\ncategory = "{category}"\n'
        '[verifier]\ntimeout_sec = 60\nenvironment_mode = "separate"\n'
        "[verifier.environment]\ncpus = 1\nmemory_mb = 512\n"
        f'docker_image = "{PIN.format(name + "-verifier")}"\n'
        "[agent]\ntimeout_sec = 900\n"
        f"[environment]\ncpus = 1\nmemory_mb = {memory}\nstorage_mb = 2048\ngpus = {gpus}\n"
        f'docker_image = "{PIN.format(name)}"\n'
    )
    if compose:
        (task / "environment" / "docker-compose.yaml").write_text("services: {}\n")
    return task


def pack(source: Path, archive: Path) -> Path:
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname="tasks")
    return archive


class Server:
    """Serves one blob, with Range support and injectable interruptions."""

    def __init__(self, blob: bytes):
        self.blob = blob
        self.cuts = 0  # the next N responses stop half way
        self.ignore_range = False
        self.ranges: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                header = self.headers.get("Range") or ""
                server.ranges.append(header)
                start = 0
                if header and not server.ignore_range:
                    start = int(header.split("=")[1].rstrip("-"))
                body = server.blob[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if server.cuts:
                    server.cuts -= 1
                    body = body[: len(body) // 2]
                    self.close_connection = True
                self.wfile.write(body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_address[1]}/release.tar.gz"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    write_task(root, "alpha", category="Software")
    write_task(root, "beta", memory=2048, category="Science")
    write_task(root, "gamma", memory=1536, category="Software")
    write_task(root, "compose", compose=True)
    write_task(root, "gpu", gpus=1)
    write_task(
        root, "hooked", extra_toml='[[verifier.collect]]\ncommand = "true"\n'
    )
    write_task(root, "huge", memory=65536)
    broken = write_task(root, "no-verifier-image")
    (broken / "tests" / "Dockerfile").unlink()
    return root


@pytest.fixture
def served(source: Path, tmp_path: Path):
    archive = pack(source, tmp_path / "release.tar.gz")
    server = Server(archive.read_bytes())
    release = Release(
        name="terminal-bench",
        version="4.1.0",
        tag="test",
        commit="0" * 40,
        url=server.url,
        sha256=sha256_file(archive),
        size=archive.stat().st_size,
        task_count=8,
        license="Apache-2.0",
        license_url="",
        source_url="",
        canary="synthetic",
    )
    try:
        yield server, release
    finally:
        server.close()


@pytest.fixture
def cache(tmp_path: Path) -> Path:
    return tmp_path / "cache"


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(Settings.load(tmp_path / "home"))


@pytest.fixture
def builds(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake_build(**kwargs):
        context = Path(kwargs["build_context"])
        calls.append(
            {
                **kwargs,
                "files": sorted(p.name for p in context.iterdir()),
                "text": Path(kwargs["dockerfile"]).read_text(),
            }
        )
        return kwargs["image_tag"]

    monkeypatch.setattr(verification, "build_image", fake_build)
    return calls


def get(server: Server, dest: Path, release: Release, **kwargs):
    return download_verified(
        server.url,
        dest,
        sha256=release.sha256,
        size=release.size,
        retry_delay_s=0,
        **kwargs,
    )


def test_interrupted_download_resumes_with_a_range_request(served, tmp_path):
    server, release = served
    server.cuts = 2
    dest = tmp_path / "out" / "r.tar.gz"

    get(server, dest, release)

    assert sha256_file(dest) == release.sha256
    assert server.ranges[0] == "" and server.ranges[1].startswith("bytes=")
    assert not dest.with_name("r.tar.gz.part").exists()


def test_partial_file_from_an_earlier_process_is_continued(served, tmp_path):
    server, release = served
    dest = tmp_path / "r.tar.gz"
    dest.with_name("r.tar.gz.part").write_bytes(server.blob[:100])

    get(server, dest, release)

    assert server.ranges == ["bytes=100-"]
    assert dest.read_bytes() == server.blob


def test_server_ignoring_range_does_not_corrupt_the_file(served, tmp_path):
    server, release = served
    server.ignore_range = True
    dest = tmp_path / "r.tar.gz"
    dest.with_name("r.tar.gz.part").write_bytes(server.blob[:100])

    get(server, dest, release)

    assert dest.read_bytes() == server.blob


def test_corrupted_download_installs_nothing(served, cache):
    server, release = served
    server.blob = server.blob[:-1] + bytes([server.blob[-1] ^ 1])

    with pytest.raises(BenchmarkSourceError, match="checksum mismatch"):
        install_release(release, root=cache, retry_delay_s=0)

    home = cache / "benchmarks" / release.key
    assert not (home / "release.tar.gz").exists()
    assert not (home / "content").exists()
    assert not (home / "complete.json").exists()


def test_cached_release_is_usable_offline_and_repaired_if_changed(served, cache):
    server, release = served
    tree = install_release(release, root=cache)
    server.close()

    again = install_release(release, root=cache, offline=True)
    assert again == tree

    (tree / "tasks" / "alpha" / "tests" / "test.sh").write_text("exit 0\n")
    repaired = install_release(release, root=cache, offline=True)
    assert "reward.txt" in (repaired / "tasks" / "alpha" / "tests" / "test.sh").read_text()


def test_offline_without_a_cache_says_so(served, cache):
    _, release = served
    with pytest.raises(BenchmarkSourceError, match="offline"):
        install_release(release, root=cache, offline=True)


@pytest.mark.parametrize("kind", ["traversal", "symlink"])
def test_unsafe_archive_members_are_refused(tmp_path, cache, kind):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        member = tarfile.TarInfo("../escape" if kind == "traversal" else "link")
        if kind == "symlink":
            member.type, member.linkname = tarfile.SYMTYPE, "/etc/passwd"
            tar.addfile(member)
        else:
            member.size = 1
            tar.addfile(member, io.BytesIO(b"x"))
    release = Release(
        "terminal-bench", "0", "t", "0", "http://127.0.0.1:1/x", sha256_file(archive),
        archive.stat().st_size, 0, "", "", "", "",
    )
    home = cache / "benchmarks" / release.key
    home.mkdir(parents=True)
    shutil.copy(archive, home / "release.tar.gz")

    with pytest.raises(BenchmarkSourceError):
        install_release(release, root=cache, offline=True)
    assert not (home / "content").exists()
    assert not (home / "escape").exists()


def test_every_task_is_listed_with_its_reason(served, cache):
    _, release = served
    fetched = fetch_benchmark("terminal-bench", cache_dir=cache, release=release)

    classes = {
        t.task_id: (t.exclusions[0]["class"] if t.exclusions else "") for t in fetched.catalog
    }
    assert classes == {
        "alpha": "",
        "beta": "",
        "gamma": "",
        "huge": "",
        "compose": "MULTI_CONTAINER",
        "gpu": "GPU_REQUIRED",
        "hooked": "PRE_COLLECTION_HOOK",
        "no-verifier-image": "UNLOADABLE",
    }
    assert all(e["reason"] and e["evidence"] for t in fetched.catalog for e in t.exclusions)
    assert sum(counts_by_class(fetched.catalog, HOST).values()) == release.task_count
    # smallest first, one per category before a category repeats
    assert [t.task_id for t in starter_order(fetched.catalog, HOST)] == ["alpha", "beta", "gamma"]


def test_wrong_task_count_is_an_error_not_a_silent_subset(served, cache):
    _, release = served
    short = Release(**{**release.__dict__, "task_count": 9})
    with pytest.raises(ValueError, match="9 tasks"):
        fetch_benchmark("terminal-bench", cache_dir=cache, release=short)


def test_prepare_registers_a_labelled_subset_and_hides_the_solution(
    served, cache, store, builds
):
    _, release = served
    result = prepare_benchmark(
        "terminal-bench",
        store=store,
        project_id=store.default_project().project_id,
        count=2,
        check_health=False,
        cache_dir=cache,
        release=release,
        host=HOST,
    )

    assert result["selected"] == ["alpha", "beta"]
    assert result["official_score"] is False
    assert "2 of 8 tasks" in result["label"] and "Not an official" in result["label"]
    reasons = {item["task_id"]: item["class"] for item in result["excluded"]}
    assert len(reasons) + len(result["selected"]) == release.task_count
    assert reasons["huge"] == "EXCEEDS_THIS_MACHINE"
    assert reasons["gamma"] == "NOT_SELECTED"
    assert reasons["compose"] == "MULTI_CONTAINER"

    version = store.get_benchmark_version(result["benchmark_version_id"])
    assert version.provenance["excluded_tasks"] == result["excluded"]
    assert version.provenance["official_score"] is False
    for task in version.tasks:
        assert "THE-ORACLE-ANSWER" not in str(task.environment) + str(task.verification)
        assert "THE-ORACLE-ANSWER" not in task.instruction
        secrets = store.task_secrets(version.benchmark_version_id, task.task_id)
        assert "THE-ORACLE-ANSWER" in secrets["gold_files"]["/solution/solve.sh"]
    # Images come from the release's digest pins; no build sees task files.
    assert len(builds) == 4
    for call in builds:
        assert call["files"] == ["Dockerfile"]
        assert call["text"].startswith("FROM registry.example/tb:")
        assert "@sha256:" in call["text"]


def test_unsupported_task_cannot_be_asked_for(served, cache, store):
    _, release = served
    with pytest.raises(BenchmarkSourceError, match="compose"):
        prepare_benchmark(
            "terminal-bench",
            store=store,
            project_id=store.default_project().project_id,
            task_ids=["alpha", "compose"],
            cache_dir=cache,
            release=release,
        )


def test_unhealthy_tasks_are_reported_and_replaced(served, cache, store, builds, monkeypatch):
    _, release = served
    ran: list[str] = []

    def fake_run(self, task_dir):
        ran.append(task_dir.name)
        status = "broken" if task_dir.name == "alpha" else "healthy"
        record = self._record(task_dir.name, status, status, {})
        record["checks"] = {"reproducible_env": {"status": "pass"}}
        return record

    monkeypatch.setattr(HealthRunner, "_run", fake_run)
    kwargs = dict(
        store=store,
        project_id=store.default_project().project_id,
        count=2,
        cache_dir=cache,
        release=release,
        host=HOST,
    )

    result = prepare_benchmark("terminal-bench", **kwargs)

    assert result["selected"] == ["beta", "gamma"]
    reasons = {item["task_id"]: item["class"] for item in result["excluded"]}
    assert reasons["alpha"] == "UNHEALTHY"
    health = store.task_health(result["benchmark_version_id"])
    assert {key: value["status"] for key, value in health.items()} == {
        "beta": "healthy",
        "gamma": "healthy",
    }

    ran.clear()
    prepare_benchmark("terminal-bench", **kwargs)
    assert ran == [], "results are cached by digest"


def test_health_cache_misses_when_the_task_or_sandbox_fails(tmp_path, monkeypatch):
    task = write_task(tmp_path, "alpha")
    outcomes = ["fail", "pass", "pass"]

    def fake_run(self, task_dir):
        checks = {"reproducible_env": {"status": outcomes.pop(0)}}
        return self._record(task_dir.name, "broken", "x", checks)

    monkeypatch.setattr(HealthRunner, "_run", fake_run)
    runner = HealthRunner(work_dir=tmp_path / "h", release_sha="s", image_dir=tmp_path / "i")

    assert runner.check(task)["cached"] is False
    assert runner.check(task)["cached"] is False, "a sandbox failure is not remembered"
    assert runner.check(task)["cached"] is True
    (task / "instruction.md").write_text("changed")
    assert runner.check(task)["cached"] is False


def test_health_checks_refuse_to_run_without_docker(tmp_path, monkeypatch):
    task = write_task(tmp_path, "alpha")
    monkeypatch.setenv("BENCHY_RUNTIME", "process")
    runner = HealthRunner(work_dir=tmp_path / "h", release_sha="s", image_dir=tmp_path / "i")
    with pytest.raises(BenchmarkSourceError, match="Docker is required"):
        runner.check(task)


def test_prebuilt_images_must_be_pinned(tmp_path):
    task = write_task(tmp_path, "alpha")
    toml = task / "task.toml"
    toml.write_text(toml.read_text().replace("@sha256:" + "a" * 64, ":latest"))
    with pytest.raises(ValueError, match="not pinned"):
        load_terminal_bench(task, image_dir=tmp_path / "images")


def test_official_limits_and_separate_verifier_resources_are_kept(tmp_path):
    task = write_task(tmp_path, "alpha", memory=4096)
    loaded, _ = load_terminal_bench(task, image_dir=tmp_path / "images")

    assert loaded.timeout_seconds == 900
    assert loaded.verification["timeout_seconds"] == 60
    assert loaded.verification["agent"]["resources"] == {
        "cpus": 1, "memory_mb": 4096, "disk_mb": 2048,
    }
    assert loaded.verification["verifier"]["resources"] == {"cpus": 1, "memory_mb": 512}
    agent = loaded.verification["agent"]["build_context"]
    verifier = loaded.verification["verifier"]["build_context"]
    assert agent != verifier and str(task) not in agent + verifier


def test_release_commands_restore_the_image_path(tmp_path):
    task = write_task(tmp_path, "alpha")
    loaded, gold = load_terminal_bench(task, image_dir=tmp_path / "images")
    for command in (loaded.verification["verify_command"], gold["gold_command"]):
        assert "/proc/1/environ" in command and command.rstrip().endswith(".sh")

    plain, plain_gold = load_terminal_bench(task)
    assert plain.verification["verify_command"] == "bash /tests/test.sh"
    assert plain_gold["gold_command"] == "bash /solution/solve.sh"


@pytest.mark.skipif(shutil.which("bash") is None or os.name == "nt", reason="needs bash")
def test_a_verifier_that_writes_no_verdict_cannot_pass(tmp_path):
    verdict = tmp_path / "reward.txt"
    command = _require_verdict_file("true", str(verdict))
    assert subprocess.run(["bash", "-c", command], capture_output=True).returncode == 70

    command = _require_verdict_file(f"echo 0 > {verdict}", str(verdict))
    assert subprocess.run(["bash", "-c", command], capture_output=True).returncode == 0


def test_names_and_cli():
    from benchy.cli import build_parser

    assert benchmark_sources.available_benchmarks() == ["terminal-bench"]
    with pytest.raises(BenchmarkSourceError, match="unknown benchmark"):
        fetch_benchmark("terminal-bench@1.0")
    args = build_parser().parse_args(["benchmarks", "fetch", "terminal-bench", "--offline"])
    assert args.benchmark == "terminal-bench" and args.offline


@pytest.mark.skipif(
    not os.environ.get("BENCHY_LIVE_TESTS"),
    reason="downloads about 460 MB; set BENCHY_LIVE_TESTS=1",
)
def test_live_release_matches_its_pin(tmp_path):
    cache_dir = os.environ.get("BENCHY_CACHE_DIR") or tmp_path
    fetched = fetch_benchmark("terminal-bench", cache_dir=cache_dir)
    assert len(fetched.catalog) == TERMINAL_BENCH_4_1.task_count
    assert all(t.environment_image_bytes for t in fetched.catalog)
