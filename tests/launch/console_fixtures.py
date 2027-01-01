"""Synthetic API responses for browser checks of the web console.

Test data only: the product never ships or renders any of this. Shapes follow
``GET /api/v1/runs``, ``/runs/{id}``, ``/trials``, ``/events``, ``/evidence``
and ``/report?format=json`` as far as the console reads them.
"""

from __future__ import annotations

import json
import random
import re
import time
from urllib.parse import parse_qs, urlsplit

TASKS = [
    "add-two-numbers", "cargo-flight-dispatch", "csv-deduplicate", "fix-race-condition",
    "git-bisect-regression", "json-schema-migrate", "log-window-stats", "matrix-rotate",
    "nginx-rate-limit", "parse-ini-config", "retry-with-backoff", "write-greeting",
]
ACTIVE = {"PROVISIONING", "READY", "RUNNING", "COLLECTING", "VERIFYING"}


def _trial(run_id: str, index: int, kind: str, rng: random.Random, cost_status: str, n: int) -> dict:
    task = TASKS[index % len(TASKS)]
    if n > len(TASKS):
        task = f"{task}-{index // len(TASKS) + 1:02d}"
    state, verdict, failure, excluded, reason = "VERDICT", None, "NONE", False, ""
    duration = round(rng.uniform(14, 240), 1)
    if kind == "pass":
        verdict = "PASS"
    elif kind == "fail":
        verdict, failure = "FAIL", "MODEL_FAIL"
    elif kind == "unstable":
        failure, excluded, reason = "VERIFIER_UNSTABLE", True, "verifier repeats disagreed"
    elif kind == "excluded":
        state, failure, excluded, reason = "DEAD", "INFRA_SANDBOX", True, "sandbox could not start"
        duration = round(rng.uniform(3, 40), 1)
    elif kind == "running":
        state, duration = "RUNNING", 0.0
    else:
        state, duration = "PENDING", 0.0
    unknown = cost_status == "UNKNOWN"
    calls = 0 if kind == "queued" else 3
    return {
        "schema_version": 1, "trial_id": f"trial_{run_id[4:]}_{index:04d}", "run_id": run_id,
        "task_id": task, "model_id": "fixture-model", "trial_index": 1,
        "benchmark_version_id": "bmkv_fixture", "state": state, "verdict": verdict,
        "failure_class": failure, "excluded": excluded, "exclude_reason": reason,
        "attempts": 0 if kind == "queued" else (2 if index % 7 == 3 else 1),
        "cost_usd": 0.0 if unknown or kind == "queued" else round(rng.uniform(0.004, 0.06), 4),
        "cost_status": cost_status, "prompt_tokens": calls * 900, "completion_tokens": calls * 140,
        "duration_s": duration, "env_digest": "e" * 64, "manifest_hash": "m" * 64, "evidence": {},
        "verification": {
            "confidence": "" if kind in ("running", "queued") else "2/2",
            "gateway": {"calls": calls, "price_known": not unknown, "unknown_price_calls": calls if unknown else 0},
        },
        "created_at": time.time() - 900, "updated_at": time.time(),
    }


def make_run(
    run_id: str,
    kinds: list[str],
    *,
    status: str = "COMPLETED",
    cost_status: str = "KNOWN",
    harness: str = "mini-swe-agent",
    age_s: float = 3600,
    seed: int = 7,
) -> dict:
    """One run with its trials, events and report."""
    rng = random.Random(seed)
    kinds = list(kinds)
    trials = [_trial(run_id, i, kind, rng, cost_status, len(kinds)) for i, kind in enumerate(kinds)]
    now = time.time()
    created = now - age_s
    events: list[dict] = []

    def event(kind: str, ts: float, trial_id: str | None = None, **data) -> None:
        events.append({"seq": 0, "kind": kind, "ts": ts, "trial_id": trial_id, "run_id": run_id, "data": data})

    event("run.started", created)
    clock = [created + 2, created + 3, created + 5, created + 8]
    for trial, kind in zip(trials, kinds):
        if kind == "queued":
            continue
        slot = clock.index(min(clock))
        start = clock[slot]
        tid = trial["trial_id"]
        if kind == "running":
            start = now - rng.uniform(20, 140)
        duration = trial["duration_s"] or (now - start)
        event("trial.state", start, tid, **{"from": "PENDING", "to": "PROVISIONING"})
        if trial["attempts"] == 2:
            event("trial.state", start + duration * 0.2, tid, **{"from": "RUNNING", "to": "PROVISIONING"})
        event("trial.state", start + duration * (0.32 if trial["attempts"] == 2 else 0.1), tid, **{"from": "READY", "to": "RUNNING"})
        if kind != "running":
            event("trial.state", start + duration * 0.8, tid, **{"from": "RUNNING", "to": "VERIFYING"})
            event("trial.state", start + duration, tid, **{"from": "VERIFYING", "to": trial["state"], "verdict": trial["verdict"]})
            clock[slot] = start + duration + 1
    events.sort(key=lambda item: item["ts"])
    ended = status in ("COMPLETED", "FAILED", "CANCELLED")
    finished = max(clock) if ended else None
    if ended:
        event("run.finished", finished, status=status)
    for seq, item in enumerate(events, 1):
        item["seq"] = seq

    passed = sum(1 for t in trials if t["verdict"] == "PASS")
    failed = sum(1 for t in trials if t["verdict"] == "FAIL")
    excluded = sum(1 for t in trials if t["excluded"])
    spend = round(sum(t["cost_usd"] for t in trials), 4)
    unknown = cost_status == "UNKNOWN"
    prompt = sum(t["prompt_tokens"] for t in trials)
    completion = sum(t["completion_tokens"] for t in trials)
    counts: dict[str, int] = {}
    for t in trials:
        counts[t["state"]] = counts.get(t["state"], 0) + 1
    totals = {
        "trials": len(trials), "passed": passed, "failed": failed, "excluded": excluded,
        "scored": passed + failed, "cost_usd": spend, "cost_status": cost_status,
        "model_spend_usd": spend, "model_spend_status": cost_status,
        "prompt_tokens": prompt, "completion_tokens": completion,
        "unknown_price_calls": sum(t["verification"]["gateway"]["unknown_price_calls"] for t in trials),
        "budget": {"max_usd": 5.0, "max_prompt_tokens": max(4000, prompt * 2), "max_completion_tokens": max(1000, completion * 3),
                   "prompt_tokens": prompt, "completion_tokens": completion, "spent_usd": spend},
    }
    held = sum(1 for k in kinds if k == "running")
    group = {"requests": held, "usd": None if unknown else round(held * 0.11, 2), "prompt_tokens": held * 2000, "completion_tokens": held * 400}
    detail = {
        "run_id": run_id, "status": status, "created_at": created, "started_at": created,
        "finished_at": finished, "harness": {"name": harness},
        "benchmark": {"benchmark_id": "bmk_terminal_fixture", "benchmark_version_id": "bmkv_fixture", "version": "1.0.0"},
        "models": [{"model_id": "fixture-model", "provider": "openai-compatible"}],
        "plan": {"trials": len(trials), "warnings": [], "node_requirements": {"runtime": "docker"}},
        "spec": {"verification": {"repeats": 2}, "budget": totals["budget"]},
        "trial_counts": counts, "totals": totals, "summary": {}, "recovery": {},
        "budget_ledger": {"settled": {"requests": 0}, "in_flight": group, "uncertain": {"requests": 0}, "blocked_reason": ""},
        "bundle": {"verified": True, "digest": "d" * 64, "path": "/tmp/bundle", "errors": []} if ended else None,
    }
    per_task = [
        {"task_id": t["task_id"], "passed": int(t["verdict"] == "PASS"), "failed": int(t["verdict"] == "FAIL"), "excluded": int(t["excluded"])}
        for t in trials
    ]
    report = {
        "run": {"status": status},
        "denominator": {"passed": passed, "scored": passed + failed, "excluded": excluded,
                        "score": passed / (passed + failed) if passed + failed else None},
        "cost": {"evaluated_usd": spend, "cost_status": cost_status, "price_known": not unknown,
                 "unknown_price_calls": totals["unknown_price_calls"]},
        "per_task": per_task,
    }
    return {"run": detail, "trials": trials, "events": events, "report": report}


def kinds_for(total: int, *, fail: int = 0, excluded: int = 0, unstable: int = 0, running: int = 0, queued: int = 0, seed: int = 3) -> list[str]:
    kinds = (["fail"] * fail + ["excluded"] * excluded + ["unstable"] * unstable
             + ["running"] * running + ["queued"] * queued)
    kinds += ["pass"] * (total - len(kinds))
    random.Random(seed).shuffle(kinds)
    return kinds


def scenarios() -> dict[str, dict]:
    return {
        "mixed": make_run("run_aa12", kinds_for(12, fail=3, excluded=2, unstable=1), age_s=1800),
        "one": make_run("run_one1", ["pass"], age_s=600),
        "two": make_run("run_two2", ["pass", "fail"], age_s=600),
        "three": make_run("run_tri3", ["pass", "excluded", "pass"], age_s=600),
        "five": make_run("run_fiv5", ["pass", "fail", "pass", "unstable", "pass"], age_s=600),
        "prior": make_run("run_bb12", kinds_for(12, fail=5, excluded=1, seed=9), age_s=90000, seed=11),
        "older": make_run("run_cc12", kinds_for(12, fail=7, seed=5), age_s=200000, seed=13),
        "big": make_run("run_dd80", kinds_for(80, fail=17, excluded=6, unstable=3), cost_status="UNKNOWN", age_s=7200),
        "live": make_run("run_ee24", kinds_for(24, fail=3, excluded=1, running=4, queued=9), status="RUNNING", age_s=420),
        "huge": make_run("run_ff30", kinds_for(300, fail=61, excluded=14, unstable=5), age_s=5000),
    }


def install(page, runs: list[dict]) -> None:
    """Serve ``runs`` to ``page`` in place of the API's run endpoints."""
    by_id = {item["run"]["run_id"]: item for item in runs}

    def handle(route) -> None:
        url = urlsplit(route.request.url)
        path = url.path.removeprefix("/api/v1")
        if path == "/runs" and route.request.method == "GET":
            wanted = parse_qs(url.query).get("status", [""])[0]
            items = [i["run"] for i in runs if not wanted or i["run"]["status"] == wanted]
            route.fulfill(json={"items": items})
            return
        match = re.match(r"^/runs/([^/:]+)(/.*)?$", path)
        item = by_id.get(match.group(1)) if match else None
        if not item:
            route.continue_()
            return
        rest = match.group(2) or ""
        if not rest:
            route.fulfill(json=item["run"])
        elif rest == "/trials":
            route.fulfill(json={"items": item["trials"]})
        elif rest.startswith("/trials/"):
            trial = next(t for t in item["trials"] if t["trial_id"] == rest.split("/")[-1])
            route.fulfill(json={**trial, "events": [], "attempts_detail": [], "actions": []})
        elif rest == "/events":
            events = item["events"]
            if "tail=1" in url.query:
                events = events[-40:]
            route.fulfill(json={"items": events, "last_seq": item["events"][-1]["seq"]})
        elif rest == "/evidence":
            route.fulfill(json={"artifacts": []})
        elif rest == "/report":
            route.fulfill(json=item["report"])
        elif rest == "/stream":
            route.fulfill(status=200, headers={"content-type": "text/event-stream"}, body="retry: 600000\n\n")
        else:
            route.continue_()

    page.route(re.compile(r"/api/v1/runs([/?].*)?$"), handle)


if __name__ == "__main__":  # pragma: no cover - eyeballing the shapes
    print(json.dumps(scenarios()["mixed"]["run"], indent=2))
