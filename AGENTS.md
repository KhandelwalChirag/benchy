# Benchy — agent operating rules

Benchy is a local-first benchmarking and evaluation platform for coding agents.
`benchy/` is the product. `benchy/kernel/` is the measurement kernel. Start with
`README.md`, `docs/PRODUCT_VISION.md`, `docs/PROGRESS.md`, and
`docs/ARCHITECTURE.md`.

## Trust invariants — never weaken

1. The verifier runs isolated; the agent cannot edit its way to a pass.
2. The denominator is honest: every exclusion has a class, reason, and evidence.
3. A failure is a measurement only when it is reproducible; disagreement is
   `VERIFIER_UNSTABLE`, never a scored loss.
4. Cost is `KNOWN`, `KNOWN_FREE`, or `UNKNOWN`; unknown is never shown as $0.00.
5. Secrets never enter a sandbox, event, report, or evidence bundle.
6. Evidence is content-addressed and verifiable offline.

Any change touching verifier isolation, denominator integrity, cost truth,
evidence verification, or secret handling must include a test that proves the
invariant still holds. If it cannot, stop instead of shipping.

## Runtime

The host is Windows; the real toolchain is WSL2 Ubuntu.

- Run repo commands as:
  `wsl bash -lc 'cd /mnt/c/Users/hkhan/benchy && .venv/bin/<command>'`
- Do not run `python`, `pytest`, or `benchy` from Windows against this repo.
- Docker Desktop must be running. `benchy demo` is the acceptance path.
- The dashboard is `wsl bash -lc 'cd /mnt/c/Users/hkhan/benchy && .venv/bin/benchy up'`.

## Work protocol

- Branch from `origin/master` in an isolated worktree; never commit directly to
  `master` unless the user explicitly asks.
- Keep changes focused and include tests for behavior changes.
- Required before merge: relevant pytest, `make launch-gate`, and Docker
  integration when execution changed.
- Update `docs/PROGRESS.md` when a measured result or shipped capability
  changes; keep detailed behavior in the relevant technical document.

## Forbidden

- Editing verifier, gold, or protected test fixtures to make a test pass.
- Weakening exclusions, retries, or cost status to get a green run.
- Adding dependencies without approval.
- Secrets in code, logs, prompts, fixtures, issues, or PR bodies.
- Force-push, history rewriting, or deleting evidence.
- Product or marketing claims not backed by a verified run or citation.

## Team

The autonomous multi-agent control plane has been retired. This repository is
maintained with a normal human-directed workflow; do not recreate hidden agent
cron jobs, Kanban dispatch, or unattended merge automation.
