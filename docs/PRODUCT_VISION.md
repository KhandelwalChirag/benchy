# Benchy — Product Vision

**Status:** current product vision
**Last updated:** 2026-12-15

Benchy is a **complete hands-off benchmarking suite for coding agents**. Point it at a repository, choose benchmarks and models, and get a reproducible, defensible result with evidence you can verify offline — without hand-building the environment or writing harness adapters.

## The problem

Agent and harness teams change prompts, models, tools, and scaffolding constantly. They need to know:

- Did a change make the agent better or worse on the tasks that matter?
- Did the environment or verifier change the result?
- Was a failure real, infrastructure, or a flaky verifier?
- Can the number be proved to someone who does not trust it?

Today teams either run ad-hoc scripts and lose state, hand-build environments and retry logic, use public leaderboards that do not measure private tasks, or spend weeks writing adapters for each harness.

The pain is not running one benchmark. The pain is **running the whole thing reliably, repeatedly, and defensibly**.

## Who it is for

**Primary:** agent and harness teams shipping a coding agent. They have a repository, a private task set, and model endpoints, and need private regression testing before a release.

**Secondary:** platform and developer-productivity teams building internal coding agents with private repositories and strict data-egress requirements. They need a local or self-hosted evaluation control plane.

**Tertiary:** benchmark maintainers and auditors who need reproducibility checks and verifiable evidence bundles.

**Not the initial customer:** public leaderboard operators, general LLM observability buyers, model training teams, and teams that only want a one-off score.

## The promise

The user provides three things:

1. a repository containing a coding-agent harness or benchmark target,
2. the benchmarks/tasks to run,
3. the models and providers to evaluate.

Benchy handles the rest:

- repository exploration and headless-mode discovery,
- environment construction and dependency installation,
- benchmark task selection and health checks,
- sandbox provisioning and isolation,
- model routing, transcripts, cost, and budget enforcement,
- scheduling and concurrency,
- monitoring, repair, retry, checkpoints, and resume,
- verification and evidence,
- live observability and a final report.

**Hands-off does not mean opaque.** The user can inspect the proposed harness manifest, the plan, every action, every transcript, and every artifact.

## The moat

Not another leaderboard. The moat is **trust plus removal of setup work**:

1. **Verifier isolation** — a fresh sandbox, the agent's patch or declared artifacts, gold restored afterwards; an agent cannot edit its way to a pass.
2. **Honest denominator** — every exclusion has a class, a reason, and evidence; infrastructure failures are never counted as model losses.
3. **Repeatability-aware verdicts** — a failure is a measurement only when it is reproducible; verifier disagreement is `VERIFIER_UNSTABLE` and excluded.
4. **Cost truth** — `KNOWN`, `KNOWN_FREE`, or `UNKNOWN`; unknown is shown as unknown, never `$0.00`, and token caps enforce the budget.
5. **Hands-off onboarding** — an unfamiliar repository becomes a frozen, runnable harness manifest through deterministic gates.
6. **Portable content-addressed evidence** — a result is a bundle that can be recomputed and verified offline.

## Product principles

1. **Local-first, cloud-ready.** The same contracts work on one laptop and a multi-node deployment.
2. **Agents propose; deterministic gates dispose.** Agents handle the long tail; deterministic code handles the critical path.
3. **No silent exclusions.** A task that cannot be measured is excluded with a reason and evidence.
4. **A failure is a measurement only when it is reproducible.**
5. **Every action is attributable.** Actor, reason, before/after, evidence.
6. **No retry-until-green.** Retries are bounded and disclosed.
7. **No secrets in sandboxes.** The gateway owns upstream credentials.
8. **Everything is content-addressed.** A result is a bundle you can recompute.
9. **Boring operations win.** One process locally; no Kubernetes until needed.
10. **No public leaderboard.** Private-by-default regression infrastructure.

## Scope

### Current cycle: complete local suite

The local-first suite is complete in scope when one local command takes a repository, a harness, and a benchmark suite and — with no human step — produces a finished run, a live console, and a bundle `benchy verify` accepts offline, with every task either counted or excluded with class, reason, and evidence, and the run resumable after a kill.

That is a scope claim, not a claim that a measured zero-touch rate is proven. The current evidence state is in [`PROGRESS.md`](PROGRESS.md).

### Later: hosted control plane

The hosted control plane — device-code pairing, a node that dials home, metadata-only sync — is the same product's second half, not a separate product and not part of the local suite's definition of complete. The tree has local scheduling and SSH node placement; it does not have pairing or dial-home code.

### Non-goals

- A public benchmark leaderboard.
- A general-purpose LLM judge or observability platform.
- A custom sandbox or inference runtime.
- Multi-cloud or multi-tenant SaaS on day one.
- Agent-authored verifiers in v1.
- GUI automation for harnesses without a headless mode.
- A guarantee that runs are never disrupted; the guarantee is bounded recovery and no silent progress loss.

## Success metrics

| Area | Metric | Target |
|---|---|---|
| Product | Time from repo URL to first completed trial | < 15 minutes for a small task |
| Product | Onboarding success on unseen open-source harnesses | > 70% without human intervention, > 90% with one human fix |
| Product | Runs started per team per week | > 3 |
| Product | Repeat-run verdict agreement on healthy tasks | > 95% |
| Trust | Silent exclusions | 0 |
| Trust | Silent unknown-price costs displayed as known | 0 |
| Trust | Resume without repeating completed trials | > 95% |
| Trust | Known infrastructure failures auto-recovered within retry budget | > 90% |
| Evidence | Every trial has evidence; every exclusion has a reason; every verdict is reproducible | 100% |
| External proof | Public repos onboarded / case studies with bundles | 3 / 1 |

## Product and package boundaries

- **Benchy** is the product and the repository (`KhandelwalChirag/benchy`).
- **`benchy/`** is the product Python package: API, durable queue, planner, Guardian, verifier, gateway, CLI, and web console.
- **`benchy/kernel/`** is the measurement kernel underneath it: tasks, recipes, trials, verifier isolation, model gateway primitives, failure taxonomy, and evidence hashes.

The kernel is a component of the suite, not a separate product. See [`ARCHITECTURE.md`](ARCHITECTURE.md) for the module split and [`QUICKSTART.md`](QUICKSTART.md) for the user path.

## Twelve-month direction

Make “repo URL in, verified evidence out” true for an unseen harness with no human touching the environment. Every feature should either improve that path or improve the proof that it works.

## Technical documentation map

| Document | Answers |
|---|---|
| [`../README.md`](../README.md) | What is Benchy and how do I install/run it? |
| [`PROGRESS.md`](PROGRESS.md) | What is built, what is measured, and what remains? |
| [`QUICKSTART.md`](QUICKSTART.md) | How do I go from checkout to a verified bundle? |
| [`CLI.md`](CLI.md) | What does every command and flag do? |
| [`ARCHITECTURE.md`](ARCHITECTURE.md) | How is the system shaped? |
| [`RUNTIME.md`](RUNTIME.md) | Runtime modes, isolation, credentials, storage, signing, deployment. |
| [`CONSOLE.md`](CONSOLE.md) | What does the web console look like, screen by screen? |
| [`TRUST.md`](TRUST.md) | What is guaranteed, and which test proves it? |
| [`LIMITATIONS.md`](LIMITATIONS.md) | What is Benchy not, and which gaps remain? |
| [`LAUNCH-TEST-GATE.md`](LAUNCH-TEST-GATE.md) | What is the release gate? |
