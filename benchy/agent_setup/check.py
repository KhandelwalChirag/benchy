"""The clean check: rebuild from the pristine commit and run real tasks, no agent.

Each image is built the way the engine builds a harness image (the manifest's
install layer on top of the task image), inside containers on the session's
restricted network, then committed and given one small task. The last step is an
ablation: the same task with the repository's own program removed and the
adapter left in place. If it is still solved, or the model is still called, the
repository's code was not what did the work.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import secrets
import shlex
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Optional, Sequence

from benchy.agent_setup.containers import GATEWAY_URL, PROXY_ENV, SetupNetwork, docker, must
from benchy.agent_setup.recipe import ADAPTER_DIR, HARNESS_DIR, RUNTIME_DIR, SetupRecipe
from benchy.agent_setup.source import Tree, changed, checkout_tree_hash, copy_in, read_tree
from benchy.domain import SourceRepo
from benchy.execution.factory import DockerGroup
from benchy.execution.harness_image import plan_harness_install
from benchy.executor import _substitute
from benchy.gateway import Gateway
from benchy.kernel.contracts.harness import GateCheck, HarnessGateReport, HarnessManifest
from benchy.kernel.core.hashing import DEFAULT_EXCLUDES
from benchy.onboarding.assistant import redact_secrets

LIMITATIONS = (
    "Installed copies of the harness outside its directory are not compared with the source, "
    "so a build step that patched such a copy would not be detected.",
    "The ablation run shows the repository's code is needed for the task, not that it does all "
    "the agent work; read the adapter files.",
    "Only the listed images were checked. Alpine/musl and images without bash are not supported.",
)


@dataclass
class SmokeTask:
    """A small real task. ``image`` stands for a benchmark's task image."""

    image: str = "python:3.12-slim"
    user: str = ""  # numeric uid: run the task as this non-root user
    workdir: str = "/workspace"
    files: dict[str, str] = field(default_factory=dict)
    instruction: str = ""  # default: write a fresh random word to ``expected_path``
    expected_path: str = "benchy-smoke.txt"
    expected_text: str = ""

    @property
    def label(self) -> str:
        return f"{self.image} (user {self.user})" if self.user else self.image

    def concrete(self) -> "SmokeTask":
        if self.instruction:
            return self
        word = f"benchy-{secrets.token_hex(6)}"
        return replace(
            self,
            instruction=(f"Create a file named {self.expected_path} in the current directory "
                         f"containing exactly this text: {word}"),
            expected_text=word)


# Slim Debian without Python, Ubuntu, a Python image and a non-root user.
DEFAULT_SMOKE_TASKS = (
    SmokeTask("debian:bookworm-slim"),
    SmokeTask("ubuntu:24.04"),
    SmokeTask("python:3.12-slim"),
    SmokeTask("debian:bookworm-slim", user="1000"),
)


class Aborted(RuntimeError):
    pass


@dataclass
class CheckResult:
    passed: bool
    evidence: str
    manifest: Optional[HarnessManifest] = None
    report: Optional[HarnessGateReport] = None
    model_calls: int = 0
    cost: dict = field(default_factory=dict)
    images: list[dict] = field(default_factory=list)


class _Failed(Exception):
    pass


class _Gates:
    """One check per gate id, accumulated over all images."""

    def __init__(self, hide: list[str]):
        self.results: dict[str, list[tuple[bool, str, float]]] = {}
        self.hide = [h for h in hide if h]
        self.where = ""
        self.clock = time.monotonic()

    def clean(self, text: str) -> str:
        for value in self.hide:
            text = text.replace(value, "<redacted>")
        return redact_secrets(text)

    def add(self, gate: str, ok: bool, detail: str) -> None:
        detail = self.clean(f"[{self.where}] {detail}" if self.where else detail)
        now = time.monotonic()
        self.results.setdefault(gate, []).append((ok, detail, now - self.clock))
        self.clock = now
        if not ok:
            raise _Failed(f"{gate}: {detail[:200]}\n{detail[200:][-2000:]}")

    def checks(self) -> list[GateCheck]:
        return [GateCheck(id=gate, required=True,
                          status="pass" if all(r[0] for r in rows) else "fail",
                          detail="\n".join(r[1][-1500:] for r in rows)[-6000:],
                          duration_s=round(sum(r[2] for r in rows), 3))
                for gate, rows in self.results.items()]


def _layers_contain(image: str, needles: list[bytes]) -> bool:
    """Search the image config and every file of every layer."""
    def search(stream) -> bool:
        tail = b""
        while chunk := stream.read(1 << 20):
            window = tail + chunk
            if any(n in window for n in needles):
                return True
            tail = window[-200:]
        return False

    with tempfile.TemporaryFile() as saved:
        if subprocess.run(["docker", "save", image], stdout=saved, check=False).returncode:
            raise RuntimeError("cannot export the image to scan it")
        saved.seek(0)
        with tarfile.open(fileobj=saved) as outer:
            for blob in outer:
                if not blob.isfile():
                    continue
                try:
                    with tarfile.open(fileobj=outer.extractfile(blob), mode="r|*") as layer:
                        for member in layer:
                            if member.isfile() and search(layer.extractfile(member)):
                                return True
                except tarfile.ReadError:
                    if search(outer.extractfile(blob)):
                        return True
    return False


def hash_tree_of(box) -> str:
    """Harness tree digest with the engine's exclusions."""
    hashes = read_tree(box.container_id, HARNESS_DIR, exclude=DEFAULT_EXCLUDES)
    kept = sorted((k, v) for k, v in hashes.items() if not k.endswith(".pyc"))
    return hashlib.sha256(json.dumps(kept).encode()).hexdigest()


def _read(container_id: str, path: str) -> Optional[str]:
    """Read one file through Docker rather than through the container's tools."""
    proc = docker("cp", f"{container_id}:{path}", "-")
    if proc.returncode:
        return None
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as archive:
        member = archive.next()
        if member is None or not member.isfile() or member.size > 100_000:
            return None
        return archive.extractfile(member).read().decode("utf-8", "replace")


def _program_files(container_id: str, tree: Tree) -> list[str]:
    """What the ablation removes: everything in the harness directory except the
    runtime directory (and links the build made), plus identical copies of
    repository files anywhere else."""
    runtime = RUNTIME_DIR[len(HARNESS_DIR) + 1:]
    doomed = [f"{HARNESS_DIR}/{name}"
              for name, digest in read_tree(container_id, HARNESS_DIR).items()
              if name.split("/")[0] != runtime
              and (not digest.startswith("->") or name in tree.hashes)]
    copies = {hashlib.sha256(data).hexdigest() for data in tree.files.values() if len(data) >= 64}
    kept = (HARNESS_DIR[1:] + "/", ADAPTER_DIR[1:] + "/")
    proc = subprocess.Popen(["docker", "export", container_id], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as stream:
            for member in stream:
                if (member.isfile() and member.size >= 64 and not member.name.startswith(kept)
                        and hashlib.sha256(stream.extractfile(member).read()).hexdigest() in copies):
                    doomed.append("/" + member.name)
    finally:
        proc.stdout.close()
        if proc.wait(timeout=600) != 0:
            raise RuntimeError("cannot export the container for the ablation run")
    return doomed


class _Run:
    """One clean check: the images, the containers and images it creates."""

    def __init__(self, *, recipe: SetupRecipe, source: SourceRepo, tree: Tree,
                 network: SetupNetwork, gateway: Gateway, manifest: HarnessManifest,
                 abort: Callable[[], bool]):
        self.recipe, self.source, self.tree = recipe, source, tree
        self.network, self.gateway, self.manifest, self.abort = network, gateway, manifest, abort
        self.token = secrets.token_urlsafe(32)
        self.gates = _Gates([self.token, gateway.config.upstream_api_key])
        self.containers: list = []
        self.built: list[str] = []
        self.model_calls = 0

    def stop_if_asked(self) -> None:
        if self.abort():
            raise Aborted("the clean check was interrupted")

    def box(self, image: str, purpose: str, workdir: str, proxy: bool = True):
        box = self.network.container(image, purpose=purpose, workdir=workdir, proxy=proxy,
                                     memory_mb=self.recipe.memory_mb)
        self.containers.append(box)
        return box

    def build(self, task: SmokeTask):
        """One fresh build. Returns (container, install exit code, log)."""
        plan = plan_harness_install(self.manifest.to_dict(), source_available=True)
        box = self.box(task.image, "check-build", "/", proxy=False)
        if docker("exec", box.container_id, "sh", "-c", "command -v bash").returncode:
            raise _Failed(
                f"install: [{task.label}] the image has no bash. Alpine/musl and other images "
                "without bash are not supported: the engine runs every command with bash -lc.")
        if task.user:
            added = docker("exec", "-u", "0", box.container_id, "sh", "-c",
                           f"id -u {task.user} >/dev/null 2>&1 || useradd -m -u {task.user} bench")
            if added.returncode:
                raise _Failed(f"install: [{task.label}] cannot create the non-root user")
        copy_in(box.container_id, HARNESS_DIR, self.tree)
        args = ["exec", "-u", "0", "-w", HARNESS_DIR]
        for name, value in {**PROXY_ENV, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                            "PIP_NO_CACHE_DIR": "1"}.items():
            args += ["-e", f"{name}={value}"]
        limit = self.manifest.install.timeout_s
        proc = docker(*args, box.container_id, "timeout", "-s", "KILL", str(limit),
                      "sh", "-c", plan.command, timeout=limit + 60)
        self.stop_if_asked()
        return box, proc.returncode, (proc.stdout + proc.stderr).decode("utf-8", "replace")

    def source_intact(self, box, when: str) -> None:
        moved = changed(self.tree, read_tree(box.container_id, HARNESS_DIR))
        if moved:
            raise _Failed(
                f"no_task_mutation: [{self.gates.where}] harness source files were modified or "
                f"removed {when}: {moved[:20]}. The recipe must not change the harness; use "
                "adapter files outside its directory.")

    def commit(self, box, task: SmokeTask) -> str:
        image = f"benchy-setup-check:{self.network.setup_id}-{secrets.token_hex(4)}"
        args = ["commit", "--change", f"LABEL benchy.agent_setup={self.network.setup_id}"]
        if task.user:
            args += ["--change", f"USER {task.user}"]
        must(*args, box.container_id, image)
        self.built.append(image)
        needles = [n.encode() for n in (self.token, self.gateway.config.upstream_api_key) if n]
        if _layers_contain(image, needles):
            raise _Failed("clean_exit: a credential was found in the built image")
        return image

    def workspace(self, image: str, task: SmokeTask):
        box = self.box(image, "check-smoke", task.workdir)
        must("exec", "-u", "0", box.container_id, "mkdir", "-p", task.workdir)
        for name, content in task.files.items():
            box.put_text(name, content)
        if task.user:
            must("exec", "-u", "0", box.container_id, "chown", "-R", task.user, task.workdir)
        return box, DockerGroup(box, group_id="setup", run_id="setup", trial_id="smoke",
                                recipe_id="setup", node_id="local", purpose="probe")

    def run_task(self, group, task: SmokeTask, timeout_s: int):
        """Run the recipe's command as the engine would. Returns (result, call statuses)."""
        model = self.gateway.config.model.model_id
        values = {
            "instruction": task.instruction, "model": model, "base_url": GATEWAY_URL,
            "api_key": self.token, "max_steps": "40", "workdir": task.workdir,
            "task_dir": task.workdir, "harness_dir": HARNESS_DIR,
        }
        command = _substitute(self.recipe.run_command,
                              {k: shlex.quote(v) for k, v in values.items()})
        env = {"BENCHY_TASK_ID": "setup-smoke", "BENCHY_MODEL": model, "BENCHY_MAX_STEPS": "40",
               "BENCHY_BASE_URL": GATEWAY_URL, "OPENAI_API_BASE": GATEWAY_URL,
               "OPENAI_API_KEY": self.token}
        for name, value in self.manifest.entrypoint.env.items():
            env[name] = _substitute(value, values)
        calls: list[int] = []

        def serve(method: str, path: str, auth: str, body: bytes):
            if not hmac.compare_digest(auth.encode(), f"Bearer {self.token}".encode()):
                return 401, "application/json", b'{"error":"wrong or missing API key"}'
            if method == "GET" and path == "/v1/models":
                listing = {"object": "list", "data": [{"id": model, "object": "model"}]}
                return 200, "application/json", json.dumps(listing).encode()
            if method != "POST" or path != "/v1/chat/completions":
                return 404, "application/json", b'{"error":"only chat completions are served"}'
            status, headers, payload, _, _ = self.gateway.forward("POST", path, {}, body)
            calls.append(status)
            kind = next((v for k, v in headers.items() if k.lower() == "content-type"),
                        "application/json")
            return status, kind, payload

        self.network.handler = serve
        try:
            cwd = HARNESS_DIR if self.recipe.workdir == HARNESS_DIR else task.workdir
            result = group.exec(command, cwd=cwd, env=env, timeout=timeout_s)
        finally:
            self.network.handler = None
            self.model_calls += len(calls)
        self.stop_if_asked()
        return result, calls

    def check_image(self, task: SmokeTask, reproducibility: bool) -> tuple[str, int]:
        """Build and smoke one image. Returns (built image tag, successful calls)."""
        recipe, gates = self.recipe, self.gates
        gates.where = task.label
        first, code, log = self.build(task)
        gates.add("install", code == 0, f"build exited {code}\n{log[-3000:]}")
        self.source_intact(first, "during the build")
        if reproducibility:
            second, code, log = self.build(task)
            digests = [hash_tree_of(b) for b in (first, second)] if code == 0 else ["", "-"]
            gates.add("build_reproducible", code == 0 and digests[0] == digests[1],
                      f"second build exited {code}; harness tree digests "
                      f"{digests[0][:16]} and {digests[1][:16]}\n{log[-1000:]}")
            second.destroy()
        image = self.commit(first, task)
        first.destroy()

        smoke, group = self.workspace(image, task)
        if recipe.version_command:
            boot = group.exec(recipe.version_command, cwd=HARNESS_DIR, timeout=120)
            gates.add("headless_boot", boot.ok,
                      f"version command exited {boot.exit_code}: {(boot.stdout + boot.stderr)[-1000:]}")
        before = hash_tree_of(smoke)
        run, calls = self.run_task(group, task, recipe.timeout_s)
        output = (run.stdout + run.stderr)[-3000:]
        ok_calls = sum(1 for status in calls if status < 400)
        if not recipe.version_command:
            gates.add("headless_boot", not run.timed_out, f"started headless; {output[-500:]}")
        gates.add("gateway_transcript", ok_calls > 0,
                  f"{ok_calls} successful model call(s) reached the gateway ({calls})\n{output}")
        gates.add("clean_exit", run.ok, f"exit {run.exit_code}, timed out: {run.timed_out}\n{output}")
        self.source_intact(smoke, "while the harness ran")
        actual = _read(smoke.container_id, f"{task.workdir}/{task.expected_path}")
        gates.add("one_task", actual is not None and actual.strip() == task.expected_text.strip(),
                  f"{task.expected_path}: expected {task.expected_text!r}, found "
                  f"{None if actual is None else actual[:200]!r}\n{output}")
        gates.add("no_task_mutation", hash_tree_of(smoke) == before,
                  "the harness directory must not change while a task runs (the engine excludes "
                  "such trials)")
        smoke.destroy()
        return image, ok_calls

    def ablation(self, image: str, task: SmokeTask) -> str:
        self.gates.where = task.label
        smoke, group = self.workspace(image, task)
        doomed = _program_files(smoke.container_id, self.tree)
        must("exec", "-i", "-u", "0", smoke.container_id, "xargs", "-0", "rm", "-f", "--",
             input=b"\0".join(p.encode("utf-8", "surrogateescape") for p in doomed))
        run, calls = self.run_task(group, task, min(self.recipe.timeout_s, 180))
        actual = _read(smoke.container_id, f"{task.workdir}/{task.expected_path}")
        solved = actual is not None and actual.strip() == task.expected_text.strip()
        detail = (f"removed {len(doomed)} program file(s); task solved: {solved}; "
                  f"model calls: {len(calls)}; exit {run.exit_code}")
        self.gates.add(
            "ablation", not solved and not calls,
            detail + ("" if not solved and not calls else
                      ". With the repository's program removed, the work still happened. Either an "
                      "adapter or a build step does the task itself, which is not allowed, or what "
                      f"you build from this repository lives outside {HARNESS_DIR} or inside "
                      f"{RUNTIME_DIR}: keep it elsewhere inside {HARNESS_DIR}."))
        smoke.destroy()
        return detail


def clean_check(
    *, recipe: SetupRecipe, source: SourceRepo, tree: Tree, tasks: Sequence[SmokeTask],
    network: SetupNetwork, gateway: Gateway, metadata: dict,
    abort: Callable[[], bool] = lambda: False,
) -> CheckResult:
    """``tree`` is the pristine harness directory (the source subdir)."""
    if not tasks:
        raise ValueError("at least one smoke task is needed")
    manifest = recipe.manifest(source, metadata=metadata)
    run = _Run(recipe=recipe, source=source, tree=tree, network=network, gateway=gateway,
               manifest=manifest, abort=abort)
    gates = run.gates
    images: list[dict] = []
    failures: list[str] = []
    passed_on: Optional[tuple[str, SmokeTask]] = None
    refused_before = len(network.refused)

    def result(ok: bool, evidence: str, **extra) -> CheckResult:
        new = network.refused[refused_before:]
        if new:
            evidence += "\nnetwork requests refused: " + "; ".join(new[:30])
        return CheckResult(ok, gates.clean(evidence), model_calls=run.model_calls,
                           cost=gateway.stats.to_dict(), images=images, **extra)

    try:
        run.stop_if_asked()
        gates.add("clone", bool(tree.hashes), f"commit {source.commit}, {len(tree.hashes)} files")
        gates.add("resources_declared", True,
                  f"memory_mb={recipe.memory_mb} timeout_s={recipe.timeout_s}, stdin closed, no tty")
        for task in tasks:
            task = task.concrete()
            entry = {"image": task.image, "user": task.user or "image default", "passed": False,
                     "model_calls": 0}
            images.append(entry)
            started = time.monotonic()
            before = run.model_calls
            try:
                run.stop_if_asked()
                built, _ = run.check_image(task, reproducibility=task.image == tasks[0].image
                                           and task.user == tasks[0].user)
                entry["passed"] = True
                passed_on = passed_on or (built, task)
            except _Failed as exc:
                failures.append(str(exc))
                entry["failure"] = gates.clean(str(exc))[-1500:]
            except Aborted:
                raise
            except Exception as exc:  # noqa: BLE001 - becomes evidence for the agent
                run.stop_if_asked()
                failures.append(f"[{task.label}] {type(exc).__name__}: {exc}")
                entry["failure"] = gates.clean(failures[-1])[-1500:]
            entry["model_calls"] = run.model_calls - before
            entry["seconds"] = round(time.monotonic() - started, 1)
        if failures:
            table = "\n".join(f"{'PASS' if e['passed'] else 'FAIL'} {e['image']} user={e['user']}"
                              for e in images)
            return result(False, f"{table}\n\n" + "\n\n".join(f[:2500] for f in failures))
        ablation = run.ablation(passed_on[0], passed_on[1].concrete())
        gates.where = ""
        unchanged = not source.tree_hash or checkout_tree_hash(source.local_path) == source.tree_hash
        gates.add("no_task_mutation", unchanged, "the source checkout is unchanged")
        manifest.metadata["agent_setup"].update(
            images=images, ablation=ablation, adapter_files=dict(recipe.adapter_files),
            network=network.policy.name,
            allowed_hosts=(None if network.policy.allowed_hosts is None
                           else list(network.policy.allowed_hosts)),
            source_notes=tree.notes[:50], limitations=list(LIMITATIONS))
        report = HarnessGateReport(manifest_id=manifest.manifest_id, checks=gates.checks(),
                                   verdict="pass")
        return result(True, "all gates passed", manifest=manifest, report=report)
    except _Failed as exc:
        return result(False, str(exc))
    except Aborted:
        raise
    except Exception as exc:  # noqa: BLE001 - becomes evidence for the agent
        run.stop_if_asked()
        return result(False, f"{type(exc).__name__}: {exc}")
    finally:
        network.handler = None
        for box in run.containers:
            box.destroy()
        for image in run.built:
            docker("rmi", "-f", image)
