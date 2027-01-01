# Benchy — Progress

**Status:** consolidated progress record
**Last updated:** 2026-12-31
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
| Product API and console | FastAPI control plane, SSE events, local browser console, guided setup flow, trial grid, transcripts, evidence viewer, incident proposal/approval UI |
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

### Console redesign, one-page setup and scoring fixes (2027-01-01)

Fixture-model tests, with no real provider call, cover the following. A real
browser starts an evaluation from the one-page setup and reaches verified
evidence. Choosing an unknown-price model starts a token-only run whose cost
reads as Unknown, and a saved setup can move from a dollar limit to no limit and
back. A verifier timeout or OOM kill on every repeat scores `FAIL`, while a
budget refusal or an unsupported API excludes the trial before the verifier can
score it.

### SkillPilot canary (2026-12-28)

A public [SkillPilot checkout](https://github.com/YorkHsu2017/skillPilot/tree/085af47fb4bd849a92dcda64342285aa70346d3a) passed all nine Docker onboarding gates after supplying its documented one-shot entrypoint and adding support for its `write_file(path, content)` tool to Benchy's deterministic smoke model. The initial scanner-only attempt passed eight gates and failed the smoke task. This was an operator-assisted onboarding canary, so it does not change the historical zero-touch sweep below.

Run `run_7beaad57b377bab0` used frozen harness `harn_4b573a2b6886` and ran the built-in `write-greeting` task against the free NVIDIA NIM developer endpoint for `nvidia/nemotron-3.5-lightning-30b-a3b`. It measured one scored PASS with zero exclusions and two agreeing isolated verifier repeats. Benchy recorded three model calls, 5,728 prompt tokens, 178 completion tokens, and `KNOWN_FREE` cost. Offline verification accepted all 10 bundle artifacts. The built-in task is a functional canary and does not measure model quality on a general benchmark suite.

### SkillPilot hands-off follow-up

The `canary/skillpilot-free-nim` worktree now discovers the one-shot CLI from the Python console script and its argument parser. Static inspection of the pinned checkout identified `skillpilot`, the single-task and workspace flags, the chat provider, and the model and base URL flags. Discovery reads source files without importing or executing them.

When the initial gates show a matching invocation or missing-artifact failure, Benchy can create a new candidate with the discovered command and rerun all nine gates once. The onboarding trace records both attempts and the before/after manifest IDs. Installation, reproducibility, isolation, and unrelated failures retain their existing gate outcomes. The handoff CLI now accepts explicit benchmark-run time, token, and cost limits.

The fresh-home Docker handoff `run_923528a238239aa4` cloned the pinned public repository, recorded an initial `one_task` failure, applied `REPLACE_HEADLESS_ENTRYPOINT`, passed the full gate suite on its second attempt, and froze manifest `harn_f588a00c5068`. The `write-greeting` trial scored one PASS with zero exclusions and two agreeing verifier repeats. Its three model calls were recorded as `KNOWN_FREE` at `$0.00`, and offline verification accepted all 10 bundle artifacts. The verifier and benchmark material were held fixed throughout the run.

The fix-wave rerun `run_d0ec157b1bda599d` started from the same pinned GitHub repository in another fresh home and enforced a literal `$0` budget. The Docker trial finished with one scored PASS, zero exclusions, and `KNOWN_FREE` cost. Offline verification accepted all 10 artifacts. The exported bundle also passed a check for the configured credential.

### Unfamiliar dashboard canary

The first fresh-home guided run against [InsightAgent at `25451a5`](https://github.com/nikcuts/insightAgent/tree/25451a5877a5b843e2d826586060e27feb12e2ac) stopped at onboarding. The assistant chose the interactive command, which rejected the task prompt before reaching the gateway. The dashboard session `setup_327c36ac26d3` recorded two failed gates and no benchmark run. See [local release readiness](LOCAL-RELEASE-READINESS.md) for the test matrix and cloud follow-up.

After the fix wave, the fresh-home dashboard run `run_3c25a2cec93ef001` selected the documented `insightagent.run_task` module without a manual manifest or hosted setup calls. All nine gates passed. The Docker `write-greeting` trial scored PASS with zero exclusions and two agreeing verifier repeats. With a literal `$0` ceiling and explicit token limits, three calls to the declared free NIM model were recorded as `KNOWN_FREE`. Offline verification accepted all 10 artifacts in the exported bundle.

The local release candidate passed the fast launch gate (43 tests) and strict Chromium checks (8 tests). The staging and Docker integration batch passed 23 tests. Clean installs of the wheel and source archive each ran the Docker demo, verified 18 artifacts offline, and served the dashboard on WSL. Wheel build identity matched disposable snapshot `58f62684b8fc`. A separate Docker fixture run recovered from an interrupted worker on its second attempt and verified offline. See the [gap register](LOCAL-RELEASE-GAPS.md) for platform coverage and remaining qualification.

The follow-up introduced shared request reservations for model preflight and concurrent trials, and preserved imported suite exclusions in reports and offline-verifiable evidence. The console now prioritizes evaluations, runs, and evidence, with locally served Three.js artwork and GSAP motion on the overview. The 107-test budget, evidence, suite registration, CLI, and API batch passed. The updated Docker and product E2E batch passed 16 tests, and strict Chromium passed eight. Desktop WebGL and the mobile layout were also checked on the fixture dashboard.

The reference-led dashboard revision centers the scored result and its evidence state on the workbench and run summary. The wireframe execution diagram runs independently of the pointer and supports pause, reduced motion, and offline assets. Evidence and other detail tabs use a compact layout. Strict Chromium and accessibility checks passed 14 tests, and the launch gate passed 44. The fixture walkthrough captured 35 desktop and mobile views.

The console's looping wireframe illustration, with Three.js and GSAP, has since been replaced by a trial rotor: one blade per recorded trial, with excluded and verifier-unstable trials drawn outside the scored set. The two paragraphs above describe the earlier revisions.

### Historical evaluation sweeps

The following measurements come from the earlier December 2026 evaluation sweeps. The repository no longer carries the agent control plane that produced them. Git history preserves their original evidence links.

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
