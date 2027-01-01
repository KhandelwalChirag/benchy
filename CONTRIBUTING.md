# Contributing to Benchy

Start with [the quickstart](docs/QUICKSTART.md) and [the trust contract](docs/TRUST.md). Use an isolated worktree from `origin/master` and a disposable `BENCHY_HOME` when testing changes. On Windows, run the Python and Docker commands from WSL2.

Use `benchy demo` and `benchy verify` to check the local Docker path without a model API key. Run the focused regression tests for your change, `make launch-gate`, and the Docker integration suite for execution changes. The [release test gate](docs/LAUNCH-TEST-GATE.md) describes the browser and artifact checks.

For a product issue, include the Benchy version and build commit, host OS and runtime, a short reproduction, and the outcome you expected. If you can reproduce it in a fresh Benchy home with synthetic inputs, include the relevant output. Remove credentials and private source material before sharing logs or bundles. Use the [private reporting process](SECURITY.md) for security issues.
