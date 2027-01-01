# The web console, screen by screen

`benchy up` serves the API, the worker, and the web console at
`http://127.0.0.1:8787/`. The console is a single-page app in
[`benchy/web`](../benchy/web) that uses only `/api/v1` and has no build step.
The workbench and run summary use an open instrument view. The scored result
is the primary reading. Evidence, exclusions, spend, and duration sit beside it
on the run summary. The locally served Three.js and GSAP illustration traces
the path from repository to trials to evidence, with accents based on run state.
It can be paused directly and uses a static view without WebGL or with reduced
motion enabled.
The [third-party notices](../benchy/web/assets/vendor/NOTICE.txt) cover the
vendored browser files.

| | |
|---|---|
| ![Home](benchy/images/home.png) | ![Guided setup](benchy/images/guided-setup-review.png) |
| **Home** — recent runs, worker status, recommended slots, and the fixture demo. | **Guided setup** — repository, benchmark, model, assistant, review, task rows, and concurrency. |
| ![Run console](benchy/images/guided-run.png) | ![Evidence](benchy/images/guided-evidence.png) |
| **Run console** — status, score, exclusions, retries, spend, Guardian/issues, system health, live tabs. | **Evidence** — bundle verification, digest, content-addressed artifacts, and hashes. |

![Guided setup: review, async onboarding phases, completed run, verified evidence](benchy/images/guided-setup-flow.gif)

The walkthrough that produces those screens is
[`QUICKSTART.md`](QUICKSTART.md) §4.

## Reading a run

Summary opens with the scored denominator, exclusions, evidence verification,
model spend, and duration. Trial results sit on the same grid as the run inputs
and recovery notes. Open a task to inspect its attempts and verifier repeats.
Timeline keeps raw event data behind individual disclosures, and Evidence groups
files by task. File details expose the full path and hash.

The redesign used scale and grouping to establish the first reading order, then
placed progressively deeper details on the same alignment. The console's
approach draws on [Nielsen Norman Group's visual hierarchy guidance](https://www.nngroup.com/articles/visual-hierarchy-ux-definition/)
and the [Carbon dashboard guidance](https://www.carbondesignsystem.com/building-blocks/data-visualization/dashboards).
The [Carbon motion guidance](https://www.carbondesignsystem.com/building-blocks/foundations/motion/overview)
informed the distinction between the overview illustration and the quiet run
workspace. [Searching for Birds](https://searchingforbirds.visualcinnamon.com/),
a [Webby People's Voice winner](https://winners.webbyawards.com/2026/websites-and-mobile-sites/features-design/best-data-visualization/384216/searching-for-birds),
provided a reference for presenting the result before offering deeper inspection.

## What the console includes

- onboarding wizard with gate checklist and report;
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
