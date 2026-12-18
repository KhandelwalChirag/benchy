# Benchy — Progress

**Status:** consolidated progress record
**Last updated:** 2026-12-15
**Repository state:** consolidated from `master` at `dad08ca` (2026-12-11) plus the package/repository rename to Benchy.

This file supersedes the former design corpus, dated agent reports, north-star ledger, release drafts, and handoff notes. Git history retains the old documents if a historical detail is ever needed. For what Benchy is and where it is going, read [`PRODUCT_VISION.md`](PRODUCT_VISION.md).

## Current snapshot

Benchy is a working local-first product at version `2.1.0`:

- one API process, one worker, and a web console on the user's machine;
- SQLite and filesystem storage, no account, no telemetry;
- Docker is the isolated runtime; `BENCHY_RUNTIME=process` is an explicit convenience mode;
- `benchy demo`, `benchy up`, `benchy verify`, `benchy handoff evaluate`, and the guided setup console exist and are covered by the test suite;
- the repository and Python distribution are now named `benchy`; the measurement kernel lives in `benchy/kernel/`.

## What is built

| Area | Delivered |
|---|---|
| Install and CLI | `bash install.sh`, `benchy doctor`, `benchy demo`, `benchy up --open`, `benchy run`, `benchy verify`, JSON output and stable exit codes |
| Product API and console | FastAPI control plane, SSE events, dependency-free browser console, guided setup flow, trial grid, transcripts, evidence viewer, incident proposal/approval UI |
| Harness onboarding | Repository scanner, bounded typed-tool onboarding agent, nine deterministic gates, manifest freeze, retry/repair, explicit unsupported reasons |
| Benchmarks and models | Benchmark versions and hashes, artifact and patch verifier modes, custom suites, Terminal-Bench loader, model endpoints and secret references, preflight, cost truth, token caps |
| Execution and scheduling | Fresh sandbox groups per trial, durable queue/leases/fencing, pause/resume/cancel/retry, concurrency control, local node placement, container cleanup |
| Reliability | Guardian classification, typed recovery actions, bounded retries, exclusion evidence, trial-boundary resume, checkpoint artifacts, preemption handshake |
| Verification and evidence | Isolated verifier runs, repeated verifier checks, `VERIFIER_UNSTABLE` exclusion, content-addressed artifacts, hash-chained manifest, offline `benchy verify`, Markdown/JSON/HTML reports |
| Security | Local loopback default, optional shared-token auth, CSRF and rate limiting, secret resolver, redaction, Docker capability/limits profile, verifier `--network none`, egress policy and audit |
| Harnesses | Real E2E matrix for mini-swe-agent, Aider, and OpenCode; portability and timeout handling; documented unsupported paths |
| One-call evaluation | `benchy handoff evaluate`, multi-arm benchmark/model sweeps, submitted/executing build identity in bundles |
| Setup and operations | Async guided setup jobs, reference setup/health API contracts, benchmark registration jobs, retention/disk safety, recovery runbook |

Key technical references: [`ARCHITECTURE.md`](ARCHITECTURE.md), [`CLI.md`](CLI.md), [`RUNTIME.md`](RUNTIME.md), [`CONSOLE.md`](CONSOLE.md), [`TRUST.md`](TRUST.md), [`RECOVERY.md`](RECOVERY.md), [`RETENTION.md`](RETENTION.md), [`HARNESS-MATRIX.md`](HARNESS-MATRIX.md), [`HARNESS-PORTABILITY.md`](HARNESS-PORTABILITY.md), [`BENCHMARK-TRIAGE.md`](BENCHMARK-TRIAGE.md), [`setup-api.md`](benchy/setup-api.md), [`system-health-api.md`](benchy/system-health-api.md).

## Measured evidence

The latest retained measurements come from the December 2026 evaluation sweeps. The repository no longer carries the agent control plane that produced them; the numbers are summarized here with their original evidence links preserved in git history.

| Metric | Latest recorded state | Target |
|---|---|---|
| Real-agent PASS | **10** distinct healthy tasks, bundle-verified; 3 of the 10 came from `benchy handoff evaluate` (2026-12-09) | 1, then 10 |
| Zero-touch PASS | **3 of 3** PASSes added since 2026-12-05; 0 of the 7 earlier PASSes backfilled | 100% of new PASSes |
| Onboarding success | **0 of 10** unseen public repos reached a frozen manifest (2026-12-11 sweep) | > 70% without human fix |
| Time to first trial | **Unmeasured** for unseen repos; no repo in the 10-repo sweep reached a run | < 15 min |
| Exclusion integrity | Enforced by tests: every exclusion carries class, reason, and evidence | 100% |
| External proof | 0 of 10 attempted repos onboarded; 0 case studies | 3 repos / 1 case study |
| Release artifacts | 2.1.0 built and locally gated (858 passed, 2 skipped in the recorded run); unsigned and unpublished | Published, reproducible release |

What the evidence supports:

- the local fixture/acceptance path produces a verified bundle;
- real models have produced verified PASSes on healthy tasks, including through `benchy handoff evaluate`;
- every recorded bundle verified offline with `benchy verify`.

What the evidence does not support:

- claiming a measured onboarding rate above zero on unseen repositories;
- claiming the full 12-task real-agent suite has completed cleanly;
- claiming a hosted service, live cloud providers, multi-tenant auth, or a published/signed release.

## Retired agent program

The autonomous agent control plane that ran during development was intentionally removed from the repository:

- Hermes profiles, Kanban dispatch, cron prompts, agent scripts, marketing queue, and dated agent reports are gone;
- the former `ops/` control plane is gone;
- the former design corpus (`docs/benchy/00`–`20`), launch backlog/tickets/post, release draft, findings log, and older kernel limits list are gone;
- the durable technical/API documents and generated fixture/example bundles remain.

This file is the record of what that program accomplished so far.

## Known gaps and limitations

See [`LIMITATIONS.md`](LIMITATIONS.md) for the full list. The most important current gaps:

- **Onboarding rate is 0/10** on the recorded unseen-public-repo sweep; zero-touch operation is not yet proven on an unseen harness.
- **No full 12-task real-agent run** with zero infrastructure exclusions has been recorded.
- **Time to first trial is unmeasured** for unseen repositories.
- **Not a hosted SaaS:** no account system, billing, multi-tenancy, or RBAC; local loopback is the default and the only supported single-user mode.
- **No mid-trial resume:** interrupted trials restart clean; checkpoints are evidence/restorable snapshots, not conversation continuation.
- **Native Windows is unsupported:** use WSL2; capacity detection is Linux-shaped.
- **Single-container tasks only:** compose/sidecar tasks are rejected.
- **Process runtime is not a security boundary:** use Docker for untrusted work; routed egress host enforcement is a modeled seam.
- **Release is unpublished:** artifacts are unsigned and there is no `v2.1.0` tag or public release note.
- **Remote providers and cloud seams are not live claims:** Modal/SSH/Postgres/S3/OTel/OIDC layers remain opt-in interfaces or seams without a live deployment.
- **Live assistant setup on real repositories is not proven** beyond the recorded narrow runs; deterministic/fixture paths are what the suite proves end to end.

## Next priorities

1. **Move onboarding from 0/10 to a measured rate:** fix the last gate-level blockers found by the 10-repo sweep and re-run the same denominator.
2. **Measure time to first trial** on unseen repositories once at least one repo reaches a run.
3. **Complete a clean full-suite real-agent run** with recorded health and zero infrastructure exclusions.
4. **Prove live setup-assistant paths** on real repositories or narrow the claim and surface deterministic fallback clearly.
5. **Publish and sign the release** after deciding the distribution name and repository visibility.
6. **Then, and only then, expand:** hosted control plane, remote compute providers, and team features.

## Verify it yourself

```bash
bash install.sh
benchy demo
benchy verify "${BENCHY_HOME:-$HOME/.benchy}/runs/<run_id>/bundle"
benchy up --open
```

See [`QUICKSTART.md`](QUICKSTART.md) for the full walkthrough and [`DOCS-VERIFICATION.md`](DOCS-VERIFICATION.md) for recorded command verification.
