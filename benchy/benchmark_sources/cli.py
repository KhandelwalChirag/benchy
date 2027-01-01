"""``benchy benchmarks fetch`` and ``benchy benchmarks prepare``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from benchy import benchmark_sources
from benchy.benchmark_sources.compat import Host, counts_by_class, fit_problem
from benchy.config import Settings


def _progress(event: dict[str, Any]) -> None:
    print(f"  {event.get('message', '')}", file=sys.stderr, flush=True)


def cmd_fetch(args: argparse.Namespace) -> int:
    try:
        fetched = benchmark_sources.fetch_benchmark(
            args.benchmark, offline=args.offline, progress=_progress
        )
    except benchmark_sources.BenchmarkSourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    host = Host.detect()
    release = fetched.release
    if args.json:
        print(
            json.dumps(
                {
                    "benchmark": release.name,
                    "version": release.version,
                    "path": str(fetched.path),
                    "license": release.license,
                    "counts": counts_by_class(fetched.catalog, host),
                    "tasks": [
                        {**task.to_dict(), "fit_problem": fit_problem(task, host)}
                        for task in fetched.catalog
                    ],
                },
                indent=2,
            )
        )
        return 0
    print(f"{release.name} {release.version} ({release.license}) in {fetched.path}")
    for kind, total in counts_by_class(fetched.catalog, host).items():
        print(f"  {total:>3}  {kind}")
    return 0


def cmd_prepare(args: argparse.Namespace) -> int:
    from benchy.store import Store

    store = Store(Settings.load(args.home))
    try:
        result = benchmark_sources.prepare_benchmark(
            args.benchmark,
            store=store,
            project_id=store.default_project().project_id,
            task_ids=args.task or None,
            count=args.count,
            check_health=not args.skip_health,
            repeats=args.repeats,
            recheck=args.recheck,
            offline=args.offline,
            progress=_progress,
        )
    except benchmark_sources.BenchmarkSourceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"{result['benchmark_version_id']}  {result['label']}")
    for task_id in result["selected"]:
        print(f"  {task_id}")
    if result["shortfall"]:
        print(f"  {result['shortfall']} fewer than asked: not enough healthy tasks")
    return 0


def add_parsers(subparsers: Any) -> None:
    for name, func, text in (
        ("fetch", cmd_fetch, "download a benchmark's pinned release and list its tasks"),
        ("prepare", cmd_prepare, "fetch, health-check and register a benchmark subset"),
    ):
        parser = subparsers.add_parser(name, help=text)
        parser.add_argument("benchmark", help="e.g. terminal-bench")
        parser.add_argument("--offline", action="store_true", help="use only the cache")
        parser.add_argument("--json", action="store_true")
        if name == "prepare":
            parser.add_argument("--home", default=None)
            parser.add_argument("--task", action="append", default=[])
            parser.add_argument("--count", type=int, default=5)
            parser.add_argument("--repeats", type=int, default=3)
            parser.add_argument("--recheck", action="store_true")
            parser.add_argument("--skip-health", action="store_true")
        parser.set_defaults(func=func)
