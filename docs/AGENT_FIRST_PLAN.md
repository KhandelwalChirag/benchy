# Agent-first Benchy: build plan

**Status:** direction confirmed by the owner 2026-12-28; in progress
**Decision made:** keep the run engine; build a new agent setup and watcher on it.

## The product

The user gives four things and nothing else:

1. one or more harness repository links;
2. the benchmarks to run;
3. an API key;
4. which models to run on which benchmark, for each harness if they differ.

Everything after that happens without the user: setup, sandboxes, parallel runs,
monitoring, repair, and results. It all runs on the user's machine, and everything
it needs is included when Benchy is installed.

**Rule for every feature:** if it adds a question for the user, it needs a default
that works without an answer. Benchy stops for the user only when it cannot
continue honestly: a rejected key, no access to the repo, a spent budget, or a
harness that cannot be run.

**Any GitHub harness, public or private.** Setup must not depend on a list of known
harnesses, languages, or build tools. If a repo is private, Benchy asks the user for
read access to it and then continues. A repo that cannot be benchmarked, such as a
library with no agent to run or a tool that only has a graphical interface, gets a
clear reason with evidence, never a guess.

## What stays, changes, and goes

| Keep | Rebuild | Freeze (no new work, delete later) |
|---|---|---|
| Trial executor and Docker sandboxes | Setup: agent works on the repo instead of returning one JSON answer | `website/` |
| Verifier isolation and repeated checks | Watcher: live triggers and a tool-using agent | SSH, Modal, Nebius, and autoscaling code |
| Durable queue, leases, evidence, reports | Mid-run fixes: versioned manifests | S3/Postgres seams |
| Live console and run comparison | `benchy up`: background service | Kernel CLI and site |

## Core design

### 1. One agent host, two jobs

Setup and watching use the same component: a supervised agent CLI session with
time, token, and cost limits and a full transcript.

**Benchy includes its own agent.** OpenCode is installed with Benchy at a pinned
version and uses the API key the user already gave, so there is no second sign-in.
The user can instead choose their own Claude Code, Codex, or OpenCode subscription,
which Benchy drives through that tool's headless mode. Each is offered only once it
is shown to work with Benchy's tools alone and its vendor's terms allow this use.

**The agent and the repository's code run in different places.** The agent CLI
holds the user's key or login. The repository is untrusted code. Trust invariant 5 says
secrets never enter a sandbox, so:

- the agent CLI runs in Benchy's own environment, outside the work sandbox;
- its built-in shell and file tools are turned off;
- it acts only through tools Benchy provides over MCP: read, search, write, and
  run commands **inside the work sandbox**;
- Benchy records every call and redacts secrets from what the agent sees.

If a CLI cannot reliably turn its built-in tools off, it is not supported until
that is solved. Phase 1 starts by proving this for OpenCode.

There is no silent fallback. If the agent cannot start or fails, Benchy says
so and stops.

### 2. Setup: agents propose, Benchy checks

1. Benchy clones the repo at a pinned commit into a work sandbox.
2. The agent reads the code, installs, runs, and debugs with no fixed number of
   attempts, only the overall limits.
3. It submits a recipe: Dockerfile, run command, model settings, and a small
   adapter script if the harness needs one. It may not change harness source.
4. Benchy rebuilds the recipe **from scratch, without the agent**, and runs a
   real smoke task with the user's cheapest selected model.
5. If that fails, the agent gets the evidence and continues. If it passes, the
   recipe is frozen with its hash.

The existing fake model speaks only one API shape and knows only certain tools,
so it stops being a required gate for unfamiliar harnesses. It stays for tests.

### 3. Watcher: fix, record, continue

Triggers: repeated infrastructure failures, stalled trials, abnormal error
rates, provider rate limits, disk or memory pressure, and unhealthy verifiers.
Rules detect; the agent is woken only when needed, which keeps cost down.

| Watcher action | Allowed | Effect on results |
|---|---|---|
| Lower concurrency, back off, restart infrastructure, free disk | Automatic | Same recipe; infrastructure retry |
| Fix recipe: dependency, image, environment, adapter script | Automatic, within limits | New recipe version; affected tasks all rerun |
| Raise a task's official time limit | Never automatic | Would change the benchmark |
| Edit harness source, benchmark, verifier, or answers | Never | Blocked by the tools, not only by instructions |

**Keeping a fixed run honest.** A recipe fix creates a child version with the
parent's hash, the diff, and the reason. It must pass the same clean rebuild and
smoke. Every trial the change could affect is rerun, **including the ones that
passed**. Old attempts stay in the evidence as superseded, and the report shows
the fix. When the affected set is unclear, all trials rerun. The number of fixes
per run is capped.

### 4. Persistent session

`benchy up` installs and starts a background service (systemd user service on
Linux and WSL2 first). Work continues after the terminal closes and resumes after
a restart. Finished trials are kept; an interrupted trial restarts clean. Downtime
does not use up the run's time budget.

On Windows this lasts only while WSL is running, so shutdown and sleep behaviour
must be tested and documented.

### 5. Sandboxing included

Installing Benchy also sets up its container runtime. The installer uses a working
Docker if there is one, and otherwise installs and starts Docker Engine on Linux
and WSL2. That step needs administrator rights once, and the installer says so
before asking. The first run never stops because of a missing runtime.

### 6. Models and harness APIs

A run accepts a separate model list for each benchmark.


The gateway keeps the real keys and gives each trial a temporary one. It gains
native pass-through for Anthropic Messages, then OpenAI Responses, then Google.
It does not translate between APIs, because that would change what is measured.
Each needs budget limits and truthful cost accounting before it is enabled.

### 7. Run matrix and results

A benchmark session is a matrix of harness x model x benchmark. For example, three
harnesses (two open source, one the user's own), three models, and two benchmarks
make 18 combinations. The engine's current run holds one harness, so a session groups
several runs and shares one budget, one queue, and one report.

**The report adapts to the matrix.** A fixed base template guarantees a score summary,
exclusions, cost, time, fixes made, and links to evidence. Comparison views appear only
when they make sense: models when there are several, harnesses when there are several,
and so on. The user can choose what to compare and drill down to a single task.

**The agent writes the report; Benchy supplies the numbers.** The agent chooses the
emphasis and writes the findings, failure explanations, and suggestions. Every figure
comes from verified results through data references, and Benchy rejects a report with a
number it cannot trace. The agent's text is shown as analysis, separate from measured
results. If the agent fails, the base report is still produced.

**Fair comparison.** Only tasks measured on both sides are compared directly. Missing or
excluded combinations are shown as gaps, and small differences from a single attempt are
not presented as a winner.

## Phases

Each phase ends with something that can be shown working.

### Phase 0: make the engine safe
- A retry can no longer erase a scored result.
- No Docker means the run stops, unless the user explicitly chose process mode.
- Time budget excludes downtime.
- **Done when:** a regression test proves each one and the launch gate passes.

### Phase 1: bundled agent and sandbox
- Prove OpenCode can run with only Benchy's tools.
- Agent host, sandbox tools, limits, transcript, redaction.
- OpenCode bundled at a pinned version and using the run's API key.
- Installer sets up the container runtime.
- **Done when:** the bundled agent fixes a deliberately broken sample project inside a
  sandbox, and tests show that it cannot read host files and that its login is
  never visible in the sandbox.

### Phase 2: agent-driven setup on any repo
- Private repo access: detect, ask once, read-only, never exposed to a sandbox or agent.
- The setup loop, recipe submission, clean rebuild, and real-model smoke.
- **Done when:** one repo that failed the 2026-12-11 sweep reaches a frozen
  recipe with no human help, then the whole 10-repo sweep is rerun and its real
  success rate recorded. No harness-specific code is allowed. The target is over 70%.

### Phase 3: first full run
- Select Terminal-Bench tasks and fetch them at a pinned version.
- Sessions that group harness x model x benchmark, and the dynamic agent-written report.
- **Done when:** repo link to final report works unattended on 5 tasks with a real
  model, and the evidence verifies offline. A small matrix of 2 harnesses and 2 models
  then produces one report whose every number traces to evidence. Time and cost are recorded.

### Phase 4: watcher
- Live triggers, watcher tools, recipe versions, and superseded attempts.
- **Done when:** planted faults (broken dependency, rate limiting, full disk,
  stalled trial) are repaired and the run finishes, and a planted attempt to edit
  the verifier is blocked.

### Phase 5: persistent session
- Background service, automatic resume, and a finished/needs-you notification.
- **Done when:** a run survives closing the terminal, killing the worker, and
  restarting WSL.

### Phase 6: widen
- Optional Claude Code and Codex, more model APIs, SWE-bench, and one simple
  setup flow in the console.
- **Done when:** a new set of unseen repos, across several languages, is measured and
  the real success rate is published in `PROGRESS.md`.

## Owner decisions (2026-12-28)

- **Agent model:** the user's API key, or their Claude Code, Codex, or OpenCode
  subscription where that is possible.
- **Spending:** show an estimate and a hard limit at the start, then never ask again.
  Stop cleanly at the limit. Unknown prices are shown as unknown, never as zero.
- **Bugs in the harness:** they count as real failures. The report explains the bug
  and suggests a fix; Benchy never changes the harness code.
- **First benchmark:** Terminal-Bench.
- **Where it is used:** a local web page, plus one terminal command that does the same.
- **Attempts:** one per task by default; the report says so. The user can raise it.
- **Setup failure:** stop with a report of what was tried and what blocked it. The user
  can add a hint and continue from there. One harness failing does not stop the others.
- **Results:** a dynamic HTML report built from whatever the run contained.

## Working assumptions

| Topic | Assumed |
|---|---|
| First agent | OpenCode, bundled |
| First harness | `QwenLM/qwen-code`, a real failure from the sweep |
| First benchmark | 5 Terminal-Bench tasks |
| First users | The owner and their team; public release later |
| Platform | WSL2 and Linux; no native Windows |
| Interrupted trial | Restarts clean |
| Private repos | Existing GitHub sign-in with the user's OK, or a read-only token |

## Risks

- **Agent login in a product.** Whether a personal subscription login may be used
  this way depends on each vendor's terms. Check before any public release; an API
  key is the fallback.
- **Agent cost.** Setup and watching use the user's agent allowance. Limits are on
  by default and usage appears in the report, separate from benchmark cost.
- **This machine.** WSL has 16 CPUs but about 7.6 GB of memory, so memory will
  limit parallel trials.
- **Prompt injection.** A repo can contain text aimed at the agent. The sandbox
  tools must be safe even if the agent is fooled.
- **Network access.** Destination filtering for sandboxes is modelled, not enforced.
  This must be fixed before running untrusted repos for other users.

## Paused work

Unreviewed edits remain in `.worktrees/onboarding-recipe` and
`.worktrees/onboarding-assistant`. The check that an entrypoint program really
exists is worth reusing in Phase 2. The changes to the old assistant's prompt are
replaced by this plan. Neither is deleted without the owner's approval.

## Where work stopped (2026-12-28, paused by the owner)

Nothing is committed. All branches start at `1ebfbf7`.

| Worktree | State |
|---|---|
| `.worktrees/agent-first` | Combined tree. **Staged:** engine safety, installer, repo access, agent host and setup, Terminal-Bench. **Unstaged:** half-finished trust fixes, unreviewed and untested. |
| `.worktrees/agent-host` | Source of the agent host and setup. May hold half-finished edits made after it was combined; compare it with `agent-first` before reuse. |
| `engine-safety`, `bundled-runtime`, `repo-access`, `terminal-bench` | Finished; already in the combined tree. |
| `onboarding-recipe`, `onboarding-assistant` | Older paused work, replaced by this plan. |

**Tested:** engine safety, installer, and repo access together: 1,463 passed, 6 skipped.
The full suite has not been run with agent setup and Terminal-Bench added.

**Trust fixes in progress**
1. A declared but missing verdict file can score PASS when the verifier exits 0.
2. `bash -lc` drops the image's own PATH.
3. Unstable results can be retried by hand without a limit.
4. The engine's harness build does not use setup's network limits.

**First real trial:** `QwenLM/qwen-code` at `498d0f7f2a54ee5f563e139632267546cde4ef7e`, model
`nvidia/nemotron-3.5-super-vl-120b-a12b`. Failed at the prompt-token cap after 34 calls, 3,012,108
prompt tokens, and 52 minutes, with no recipe submitted. Transcript (WSL):
`~/benchy-trials/qwen-code-1/state/trial/transcript-0-0.json`. Fixes needed before a rerun:
- caps must hold exactly (this run went over by 12,108 tokens);
- shrink the conversation (about 88k tokens per call);
- size sandboxes from available memory, and report memory limits to the agent;
- a work image with common tools, a persistent PATH, and background commands;
- warn the agent before limits, and report the real blocker.

A second real trial has **not** been approved.

**Still to do after that:** web prompt for private repos, model check before a run, docs,
harness x model x benchmark sessions, agent-written report, watcher, background service.
**Needs the owner:** one private repo, and one clean machine for the installer.
