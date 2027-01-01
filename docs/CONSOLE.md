# The web console, screen by screen

`benchy up` serves the API, the worker, and the web console at
`http://127.0.0.1:8787/`. The console is a single-page app in
[`benchy/web`](../benchy/web) that uses only `/api/v1` and has no build step.
## The trial rotor

Overview and the run summary are built around one radial instrument. Each blade
is one trial, ordered by task. Blade length shows duration, and colour plus a
distinct shape shows the result: a lit outer edge for passed, plus a detached cap for failed,
dashed for running, outline for not finished. Excluded (hatched) and
verifier-unstable (broken) blades sit apart under a "not scored" arc, outside
the denominator. Hover or focus a blade for task, result, duration, attempts and
cost; click or press Enter to open the trial. Arrow keys, Home and End move
between blades, and a hidden table lists the same records.

Other graphs appear only when the API has the data: sorted trial durations
(Trials), a timeline of setup, agent and verification phases (Timeline), spend
and token use against the run's caps with reservations shown separately, pass
rate across three or more runs of the same benchmark version (Overview), and
per-task results grouped by which run did better, or paired pass rates when tasks
have several trials (Compare). Runs with six trials or fewer name each blade
beside the dial. Past 150 trials the dial grows and the blades are drawn longer
and solid.

Motion follows events: blades grow once when a run first loads and flash when a
trial starts or resolves; only running blades keep moving. Reduced motion turns
all of it off. The console loads no third-party JavaScript; the
[third-party notices](../benchy/web/assets/vendor/NOTICE.txt) cover the vendored
files.

| | |
|---|---|
| ![Home](benchy/images/home.png) | ![Guided setup](benchy/images/guided-setup-review.png) |
| **Home** — recent runs, worker status, recommended slots, and the fixture demo. | **New evaluation** — repository, benchmarks, API key and model on one page; other settings under Advanced. |
| ![Run console](benchy/images/guided-run.png) | ![Evidence](benchy/images/guided-evidence.png) |
| **Run console** — status, score, exclusions, retries, spend, Guardian/issues, system health, live tabs. | **Evidence** — bundle verification, digest, content-addressed artifacts, and hashes. |

The walkthrough that produces those screens is
[`QUICKSTART.md`](QUICKSTART.md) §4.

## Reading a run

Summary opens with the scored denominator, exclusions, evidence verification,
model spend, and duration. Trial results sit on the same grid as the run inputs
and recovery notes. Open a task to inspect its attempts and verifier repeats.
Timeline keeps raw event data behind individual disclosures, and Evidence groups
files by task. File details expose the full path and hash.

Colour is reserved for results and warnings. A bar at the bottom of a page
appears only when something needs you: failed verification, a blocked budget, a
repair proposal, a paused or failed run, or a stopped worker.

## What the console includes

- one-page setup with a progress view through the first trial, and a harness check page with the gate list and report;
- live run console: KPI strip, trial grid, event timeline, SSE live terminal;
- trial drawer: overview, terminal, transcript, verifier repeats, files, events,
  recovery/attempts/checkpoints;
- evidence viewer with hashes, downloads, and bundle verification;
- upstream suite exclusions and their source evidence in a separate section of the run evidence view;
- model spend and separate balances for in-flight requests and requests without usage;
- markdown/JSON/HTML report;
- paired run comparison with unpaired tasks called out;
- benchmark, model, harness, agent, and settings pages;
- keyboard escape/overlay behavior, responsive layout, reduced-motion support.

Screenshots are captured from real runs; the demo bundle they reference is
committed under [`example-run`](example-run/cargo-flight-dispatch-canary).
