#!/usr/bin/env python3
"""One real-model setup trial: one GitHub repository at one commit, under hard caps.

The endpoint URL, model id and API key are read from the environment variables
you name; the key's value is never printed or written. The same model serves the
setup agent and the smoke runs, through one gateway, so the caps cover both.

``--dry-run`` prepares the source and prints the plan without any model call.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchy.agent_host import Limits  # noqa: E402
from benchy.agent_setup import (  # noqa: E402
    DEFAULT_SMOKE_TASKS, NetworkPolicy, SmokeTask, run_setup)
from benchy.agent_setup.source import checkout_tree_hash, pristine  # noqa: E402
from benchy.domain import ModelRef, SourceRepo  # noqa: E402
from benchy.gateway import Gateway, GatewayConfig, estimate_prompt_tokens  # noqa: E402

_GITHUB = re.compile(r"^https://github\.com/([A-Za-z0-9_-]+)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")


class CappedGateway(Gateway):
    """The engine's gateway with a call cap and caps checked before each call.

    A call is refused if its worst case (estimated prompt plus the largest output
    it may request) would cross a cap. Calls are serialised so two cannot pass
    the check together. A call with no usage in its reply is charged its worst
    case. The upstream key is removed from every reply.
    """

    def __init__(self, config: GatewayConfig, max_calls: int):
        super().__init__(config)
        self.max_calls = max_calls
        self.calls = 0
        self.refusals: list[str] = []
        self.unreported = [0, 0]  # prompt, completion tokens charged for unknown usage
        self.lost_calls = 0  # sent upstream, no reply: may have been billed
        self._per_call = config.max_tokens_per_call
        self._serial = threading.Lock()

    def forward(self, method, path, headers, body):
        with self._serial:
            try:
                request = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                request = {}
            prompt = estimate_prompt_tokens(request.get("messages") or "")
            config, stats = self.config, self.stats
            output = self._per_call
            why = ""
            if self.calls >= self.max_calls:
                why = f"call cap reached ({self.max_calls})"
            used_prompt = stats.prompt_tokens + self.unreported[0]
            used_output = stats.completion_tokens + self.unreported[1]
            if config.max_completion_tokens:
                output = min(output, config.max_completion_tokens - used_output)
                if output <= 0:
                    why = why or "completion-token cap reached"
            if config.max_prompt_tokens and used_prompt + prompt > config.max_prompt_tokens:
                why = why or "prompt-token cap reached"
            model = config.model
            if config.max_usd is not None and model.price_known:
                spent = stats.cost_usd + (self.unreported[0] * model.input_per_1m
                                          + self.unreported[1] * model.output_per_1m) / 1e6
                worst = (prompt * model.input_per_1m + max(output, 0) * model.output_per_1m) / 1e6
                if spent + worst > config.max_usd:
                    why = why or f"USD cap reached ({spent:.4f} spent, next call up to {worst:.4f})"
            if why:
                self.refusals.append(why)
                return self._budget_response(why, request)
            self.calls += 1
            config.max_tokens_per_call = output
            unknown = stats.unknown_usage_calls
            try:
                status, reply_headers, payload, parsed, streamed = super().forward(
                    method, path, headers, body)
            except BaseException:
                self.lost_calls += 1
                self.unreported[0] += prompt
                self.unreported[1] += output
                raise
            if stats.unknown_usage_calls > unknown and status < 400:
                self.unreported[0] += prompt
                self.unreported[1] += output
            key = config.upstream_api_key.encode()
            if key:
                payload = payload.replace(key, b"<redacted>")
            return status, reply_headers, payload, parsed, streamed


def fetch_source(url: str, commit: str, subdir: str, repos_dir: Path,
                 benchy_home: Path, *, git_base: str = "https://github.com",
                 protocols: tuple[str, ...] = ("https",)) -> tuple[SourceRepo, bool]:
    """A prepared checkout and whether it is private.

    Uses Benchy's repo access when this build has it. Otherwise clones a public
    repository anonymously, with the user's git configuration switched off.
    """
    match = _GITHUB.match(url)
    if not match:
        raise ValueError("--url must be https://github.com/<owner>/<repo>")
    name = f"{match[1]}/{match[2]}"
    private = False
    try:
        from benchy.repo_access import RepoAccess, parse_repo_link
    except ImportError:
        directory = _clone_public(f"{git_base}/{name}.git", commit, repos_dir / "checkout",
                                  protocols)
        sha = commit
    else:
        access, link = RepoAccess(benchy_home), parse_repo_link(url)
        private = bool(access.open(link)[1])
        directory, sha, subdir = access.fetch(
            link, commit=commit, subdir=subdir, repos_dir=repos_dir,
            phase=lambda _stage, message: print(message, flush=True))
    return SourceRepo(source_id=f"src-{sha[:12]}", project_id="trial", repo_url=url, commit=sha,
                      subdir=subdir or ".", local_path=str(directory),
                      tree_hash=checkout_tree_hash(directory)), private


def _clone_public(remote: str, commit: str, target: Path, protocols: tuple[str, ...]) -> Path:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    base = ["git", "-c", "credential.helper=", "-c", "protocol.allow=never"]
    for protocol in protocols:
        base += ["-c", f"protocol.{protocol}.allow=always"]

    def git(*args: str, cwd: Optional[Path] = None) -> str:
        proc = subprocess.run([*base, *args], cwd=cwd, env=env, capture_output=True, text=True,
                              timeout=1800, check=False, stdin=subprocess.DEVNULL)
        if proc.returncode:
            raise ValueError(f"git {args[0]} failed (private repositories need Benchy's repo "
                             f"access): {proc.stderr.strip()[-500:]}")
        return proc.stdout

    if target.exists():
        shutil.rmtree(target)
    git("clone", "--quiet", "--no-checkout", remote, str(target))
    git("checkout", "--quiet", "--detach", commit, cwd=target)

    def submodules(directory: Path) -> None:
        modules = directory / ".gitmodules"
        if not modules.is_file():
            return
        for line in git("config", "-f", str(modules), "--get-regexp", r"\.url$").splitlines():
            link = line.split(" ", 1)[1]
            # Relative or GitHub only: a repository must not point git at other hosts.
            if not link.startswith(("./", "../", "https://github.com/")) and "file" not in protocols:
                raise ValueError(f"submodule URL not allowed without repo access: {link}")
        git("submodule", "--quiet", "update", "--init", cwd=directory)
        for line in git("ls-tree", "-r", "HEAD", cwd=directory).splitlines():
            if line.startswith("160000 "):
                submodules(directory / line.split("\t", 1)[1])

    submodules(target)
    if shutil.which("git-lfs"):
        subprocess.run([*base, "lfs", "pull"], cwd=target, env=env, capture_output=True,
                       timeout=1800, check=False, stdin=subprocess.DEVNULL)
    return target.resolve()


def _scrub_files(root: Path, key: str) -> None:
    needle = key.encode()
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink() and "source" not in path.relative_to(root).parts:
            data = path.read_bytes()
            if needle in data:
                path.write_bytes(data.replace(needle, b"<redacted>"))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--url", required=True)
    p.add_argument("--commit", required=True, help="full 40-hex SHA")
    p.add_argument("--subdir", default=".")
    p.add_argument("--base-url-env", required=True, help="NAME of the variable with the /v1 URL")
    p.add_argument("--model-env", required=True, help="NAME of the variable with the model id")
    p.add_argument("--api-key-env", required=True, help="NAME of the variable with the API key")
    p.add_argument("--input-usd-per-1m", type=float)
    p.add_argument("--output-usd-per-1m", type=float)
    p.add_argument("--free", action="store_true", help="the endpoint charges nothing")
    p.add_argument("--allow-unknown-price", action="store_true",
                   help="run with token and call caps only; cost is reported as unknown")
    p.add_argument("--max-usd", type=float, required=True)
    p.add_argument("--max-prompt-tokens", type=int, default=3_000_000)
    p.add_argument("--max-completion-tokens", type=int, default=100_000)
    p.add_argument("--max-tokens-per-call", type=int, default=16_000)
    p.add_argument("--max-calls", type=int, default=120)
    p.add_argument("--max-wall-seconds", type=int, default=3600)
    p.add_argument("--smoke-image", action="append", default=[], metavar="IMAGE[@UID]",
                   help="repeatable; default: the built-in image set")
    p.add_argument("--restrict-network", action="store_true",
                   help="registry allowlist even for a public repository")
    p.add_argument("--hint", default="")
    p.add_argument("--setup-id", default="trial", help="reuse with --out to continue a session")
    p.add_argument("--out", required=True, help="directory for state, transcript and summary")
    p.add_argument("--dry-run", action="store_true")
    return p


def main(argv: Optional[list[str]] = None, fetch: Callable = fetch_source) -> int:
    args = parser().parse_args(argv)
    key = ""
    try:
        values = {}
        for role in ("base_url", "model", "api_key"):
            name = getattr(args, f"{role}_env")
            values[role] = os.environ.get(name, "").strip()
            if not values[role]:
                raise ValueError(f"environment variable {name} is empty or unset")
        key = values["api_key"]
        if len(key) < 8 or any(c.isspace() or not c.isprintable() for c in key):
            raise ValueError("the API key variable does not hold a single key")
        url = urlsplit(values["base_url"])
        if url.scheme not in ("http", "https") or "@" in url.netloc or key in values["base_url"]:
            raise ValueError("the base URL must be http(s) without credentials in it")
        priced = args.input_usd_per_1m is not None and args.output_usd_per_1m is not None
        if not (priced or args.free or args.allow_unknown_price):
            raise ValueError("give both prices, or --free, or --allow-unknown-price")
        if min(args.max_usd, args.max_prompt_tokens, args.max_completion_tokens,
               args.max_tokens_per_call, args.max_calls, args.max_wall_seconds) <= 0:
            raise ValueError("every cap must be positive")
        if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
            raise ValueError("--commit must be the full 40-hex SHA")

        started = time.monotonic()
        out = Path(args.out).resolve()
        out.mkdir(parents=True, exist_ok=True)
        os.environ.pop(args.api_key_env, None)  # no child process inherits it
        source, private = fetch(args.url, args.commit, args.subdir, out / "source", out / "home")
        policy = (NetworkPolicy.restricted() if private or args.restrict_network
                  else NetworkPolicy.public())
        tasks = tuple(SmokeTask(*spec.split("@", 1)) for spec in args.smoke_image
                      ) or DEFAULT_SMOKE_TASKS
        prices = (0.0, 0.0) if args.free else (args.input_usd_per_1m, args.output_usd_per_1m)
        known = args.free or priced
        model = ModelRef(endpoint_id="trial", model_id=values["model"], price_known=known,
                         input_per_1m=prices[0] if known else 0.0,
                         output_per_1m=prices[1] if known else 0.0,
                         pricing_source="command line" if known else "unknown")
        summary = {
            "repo": source.repo_url, "commit": source.commit, "model": model.model_id,
            "network": policy.name, "images": [t.label for t in tasks],
            "caps": {"usd": args.max_usd, "usd_cap_enforced": known,
                     "prompt_tokens": args.max_prompt_tokens,
                     "completion_tokens": args.max_completion_tokens,
                     "calls": args.max_calls, "wall_seconds": args.max_wall_seconds},
        }
        if args.dry_run:
            tree = pristine(source)
            docker = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                                    capture_output=True, text=True, timeout=60, check=False)
            summary.update(status="dry_run", files=len(tree.hashes), source_notes=tree.notes[:20],
                           docker=docker.stdout.strip() or "unreachable", calls=0,
                           cost_usd=0.0, cost_status="KNOWN_FREE",
                           seconds=round(time.monotonic() - started, 1))
            return _finish(out, summary, key, 0 if docker.returncode == 0 else 1)

        gateway = CappedGateway(GatewayConfig(
            run_id="agent-setup-trial", trial_id=args.setup_id, model=model,
            upstream_base_url=values["base_url"], upstream_api_key=key,
            max_prompt_tokens=args.max_prompt_tokens,
            max_completion_tokens=args.max_completion_tokens,
            max_tokens_per_call=args.max_tokens_per_call, max_usd=args.max_usd,
            timeout_s=min(600, args.max_wall_seconds)), args.max_calls)
        remaining = max(60, int(args.max_wall_seconds - (time.monotonic() - started)))
        cancel = threading.Event()
        watchdog = threading.Timer(remaining, cancel.set)
        watchdog.daemon = True
        watchdog.start()
        try:
            result = run_setup(
                source, agent_gateway=gateway, smoke_gateway=lambda: gateway,
                state_dir=out / "state", setup_id=args.setup_id, hint=args.hint, tasks=tasks,
                network_policy=policy, cancel=cancel,
                limits=Limits(wall_time_s=remaining, max_tool_calls=300,
                              max_model_calls=args.max_calls,
                              max_total_output_bytes=8_000_000))
        finally:
            watchdog.cancel()
        stats = gateway.stats
        exact = known and not stats.unknown_usage_calls and not gateway.lost_calls
        if exact and stats.cost_status != "UNKNOWN":
            cost = {"cost_status": stats.cost_status, "cost_usd": round(stats.cost_usd, 6)}
        else:  # never show an unknown cost as a number
            cost = {"cost_status": "UNKNOWN", "cost_usd": "unknown"}
        if result.manifest:
            (out / "manifest.json").write_text(json.dumps(result.manifest, indent=1))
        summary.update(
            status=result.state.value, reason=result.reason, would_help=result.would_help,
            calls=gateway.calls, refused_by_caps=sorted(set(gateway.refusals)),
            prompt_tokens=stats.prompt_tokens, completion_tokens=stats.completion_tokens,
            calls_without_usage=stats.unknown_usage_calls, calls_without_reply=gateway.lost_calls,
            seconds=round(time.monotonic() - started, 1),
            recipes_submitted=len(result.attempts), network_refused=result.refused,
            state=str(out / "state" / args.setup_id / "state.json"),
            transcripts=[str(p) for p in sorted(
                (out / "state" / args.setup_id).glob("transcript-*.json"))], **cost)
        return _finish(out, summary, key, 0 if result.state.value != "failed" else 1)
    except Exception as exc:  # noqa: BLE001 - never a traceback that could carry the key
        message = f"{type(exc).__name__}: {exc}"
        print("error: " + (message.replace(key, "<redacted>") if key else message), file=sys.stderr)
        return 2
    finally:
        if key and Path(args.out).is_dir():
            _scrub_files(Path(args.out), key)


def _finish(out: Path, summary: dict, key: str, code: int) -> int:
    text = json.dumps(summary, indent=2).replace(key, "<redacted>")
    (out / "summary.json").write_text(text, encoding="utf-8")
    print(text)
    return code


if __name__ == "__main__":
    sys.exit(main())
