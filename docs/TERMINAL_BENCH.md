# Terminal-Bench in Benchy

```bash
benchy benchmarks fetch terminal-bench           # download and list every task
benchy benchmarks prepare terminal-bench         # health-check and register 5 tasks
benchy benchmarks prepare terminal-bench --task music-harmony --task wal-recovery-ordering
```

From Python: `benchy.benchmark_sources.prepare_benchmark("terminal-bench", store=..., project_id=...)`.

## Release

Terminal-Bench 4.1.0, the
[v4.1.0 release](https://github.com/harbor-framework/terminal-bench/releases/tag/v4.1.0)
(commit `4070d6cef56a7d20cb5dc98d5e10ada88a6b9440`), 66 tasks,
[Apache-2.0](https://github.com/harbor-framework/terminal-bench/blob/v4.1.0/LICENSE).
The bundle is pinned by the SHA-256 GitHub lists for it and each task's images are
pinned by digest. Task files carry a canary string asking that benchmark data never
enter training corpora. They are cached per user
(`BENCHY_CACHE_DIR`, else `~/.cache/benchy`) and are never committed here.

`--offline` covers the task files. Task images are pulled from Docker Hub the first
time a task is prepared.

## What can run

Every task is listed, with a class, reason and evidence when excluded. A registered
suite is always labelled a subset and **not an official Terminal-Bench score**.

Not supported: compose sidecars, pre-collection hooks, GPUs. Tasks are never edited
to fit, and declared CPU, memory and time limits are never lowered.

## Starter set

Deterministic, and independent of how hard a model might find a task:

1. supported format, declared memory fits this machine (total minus 2 GB), declared
   CPUs fit, and the test script installs nothing at verification time;
2. ordered by declared memory, CPUs, verifier time limit, compressed image size, name;
3. one task per category before a category repeats;
4. taken in that order until five pass the health check.

## Health check

No model is used: the environment builds, the official solution passes three times,
an untouched environment fails, and the agent image holds no solution or tests.
Results are cached by release, task content, judging code and CPU architecture.
`--recheck` ignores the cache.

## Differences from the official harness

- Benchy's verifier has no network. Harbor allows it unless a task says otherwise.
  A task whose verifier needs the network fails its health check.
- Commands see the image's `PATH`, ahead of what the login shell adds.
- A verifier that writes no readable reward file is a verifier error: the trial is
  excluded, never scored as a pass or a model failure.
- Artifact transfer does not keep file modes, symlinks or deletions.
