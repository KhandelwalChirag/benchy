"""Real browser E2E: guided setup -> run -> evidence (Playwright).

The test is intentionally self-contained: it starts ``benchy up`` on a free
port with a throwaway home and the deterministic fixture harness, then drives
the actual SPA in Chromium. It skips with an explicit install hint when
Playwright, the driver or a browser binary is unavailable -- including a driver
that cannot even start because a host library is missing, which Playwright
reports as a plain ``Exception`` rather than a ``PlaywrightError``; CI installs
the ``e2e`` extra and ``playwright install --with-deps chromium`` so this is a
real gate there.

Run locally:
    .venv/bin/pip install -e ".[dev,e2e]"
    .venv/bin/playwright install --with-deps chromium
    .venv/bin/pytest tests/launch/test_browser_e2e.py -q
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import NoReturn

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import console_fixtures  # noqa: E402

if os.environ.get("BENCHY_REQUIRE_BROWSER") != "1":
    pytest.importorskip(
        "playwright.sync_api",
        reason=(
            "browser E2E needs Playwright: pip install -e '.[dev,e2e]' "
            "&& playwright install chromium"
        ),
    )
from playwright.sync_api import Error as PlaywrightError  # noqa: E402
from playwright.sync_api import expect, sync_playwright  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SETUP_TIMEOUT_MS = 180_000


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_health(base_url: str, timeout_s: float = 60.0) -> None:
    deadline = time.time() + timeout_s
    last: Exception | None = None
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/v1/health", timeout=2) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        time.sleep(0.25)
    raise AssertionError(f"benchy up did not become healthy in {timeout_s}s: {last}")


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    home = tmp_path_factory.mktemp("browser-e2e-home")
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = home.parent / "benchy-up.log"
    env = dict(os.environ)
    env.update(
        {
            "BENCHY_HOME": str(home),
            "BENCHY_RUNTIME": "simulated",
            "BENCHY_SIM_DELAY": "0",
            "BENCHY_WORKER_POLL_S": "0.02",
            "BENCHY_AUTO_WORKER": "true",
            "BENCHY_HOST": "127.0.0.1",
            "BENCHY_PORT": str(port),
            "BENCHY_PUBLIC_URL": base_url,
        }
    )
    log = log_path.open("wb")
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "benchy",
            "up",
            "--home",
            str(home),
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        try:
            _wait_for_health(base_url)
        except AssertionError:
            raise AssertionError(
                f"server did not start; log:\n{log_path.read_text(errors='replace')[-4000:]}"
            )
        yield {"base_url": base_url, "home": home, "log_path": log_path}
    finally:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        log.close()


INSTALL_HINT = (
    "browser E2E needs a launchable Playwright browser: "
    "pip install -e '.[dev,e2e]' && playwright install --with-deps chromium"
)

# A driver that cannot start is an unavailable browser, not a product failure.
# Playwright reports the commonest shape -- its bundled ``node`` failing to load
# because a host library is missing, e.g. ``libatomic.so.1: cannot open shared
# object file`` on a host without ``libatomic1`` -- as a *plain* ``Exception``
# from the driver transport, so the message is what identifies it.
# ``PlaywrightError`` covers the driver and browser binaries Playwright itself
# refuses to find.
_UNAVAILABLE_BROWSER = re.compile(
    r"Connection closed while reading from the driver"
    r"|Cannot launch Node\.js executable"
    r"|does not include Node\.js"
    r"|Executable doesn't exist"
    r"|Host system is missing dependencies"
    r"|error while loading shared libraries",
    re.IGNORECASE,
)


def _skip_if_browser_unavailable(exc: Exception) -> NoReturn:
    """Skip the arm when the browser stack cannot start; re-raise anything else.

    A broken driver, a missing browser binary and a missing host library are all
    "the browser is unavailable", which this module promises to skip with an
    install hint. Any other exception is a real failure and must stay one.
    """
    if isinstance(exc, PlaywrightError) or _UNAVAILABLE_BROWSER.search(str(exc)):
        if os.environ.get("BENCHY_REQUIRE_BROWSER") == "1":
            pytest.fail(f"{INSTALL_HINT} (required browser could not start: {exc})")
        pytest.skip(f"{INSTALL_HINT} (browser could not start: {exc})")
    raise exc


@pytest.fixture(scope="module")
def browser():
    manager = sync_playwright()
    try:
        playwright = manager.__enter__()
    except Exception as exc:  # the driver process could not start at all
        _skip_if_browser_unavailable(exc)
    try:
        try:
            instance = playwright.chromium.launch(headless=True)
        except PlaywrightError as exc:
            _skip_if_browser_unavailable(exc)
        try:
            yield instance
        finally:
            instance.close()
    finally:
        manager.__exit__(None, None, None)


@pytest.fixture
def page(browser):
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    try:
        yield page
    finally:
        context.close()


class _DeadDriver:
    """A ``sync_playwright()`` whose driver dies the way a missing host lib does.

    Playwright 1.65 raises a plain ``Exception`` from its driver transport when
    the bundled ``node`` cannot load -- on this host ``libatomic.so.1`` is
    missing, so every fixture that enters the driver errored instead of
    skipping and the nightly gate read as a product failure (t_f356483c).
    """

    def __init__(self, error: BaseException | None = None) -> None:
        self.error = error or Exception("Connection closed while reading from the driver")

    def __enter__(self):
        raise self.error

    def __exit__(self, *exc_info) -> bool:
        return False


def test_browser_fixture_skips_when_the_driver_cannot_start(monkeypatch):
    """An unavailable driver is an unavailable browser: skip, never error.

    The module promises to skip with an install hint when Playwright or a
    browser binary is unavailable, and a driver that cannot start is exactly
    that. Without the guard this raises the transport's exception and the
    session errors.
    """
    monkeypatch.setattr(sys.modules[__name__], "sync_playwright", _DeadDriver)
    monkeypatch.delenv("BENCHY_REQUIRE_BROWSER", raising=False)
    with pytest.raises(pytest.skip.Exception, match="playwright install"):
        next(getattr(browser, "__wrapped__")())


def test_required_browser_fails_when_the_driver_cannot_start(monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "sync_playwright", _DeadDriver)
    monkeypatch.setenv("BENCHY_REQUIRE_BROWSER", "1")
    with pytest.raises(pytest.fail.Exception, match="required browser could not start"):
        next(getattr(browser, "__wrapped__")())


def test_browser_fixture_still_fails_on_an_unexpected_driver_exception(monkeypatch):
    """The skip is narrow: a bug that is not an unavailable browser must raise.

    Without this, the guard could quietly turn any broken fixture into a skip
    and the arm would report green while testing nothing.
    """
    monkeypatch.setattr(
        sys.modules[__name__],
        "sync_playwright",
        lambda: _DeadDriver(RuntimeError("fixture bug, not an unavailable browser")),
    )
    with pytest.raises(RuntimeError, match="fixture bug"):
        next(getattr(browser, "__wrapped__")())


def _open_setup(live_server, page) -> None:
    page.goto(f"{live_server['base_url']}/#/setup", wait_until="domcontentloaded")
    page.locator("#setup-repo").wait_for(state="visible", timeout=SETUP_TIMEOUT_MS)


def _open_fixture_run(live_server, page, name: str, tab: str = "") -> dict:
    item = console_fixtures.scenarios()[name]
    console_fixtures.install(page, [item])
    run_id = item["run"]["run_id"]
    page.goto(f"{live_server['base_url']}/#/runs/{run_id}{tab}", wait_until="domcontentloaded")
    return item


def test_overview_without_runs_offers_one_clear_action(live_server, page):
    console_fixtures.install(page, [])
    page.goto(f"{live_server['base_url']}/#/", wait_until="domcontentloaded")
    expect(page.get_by_role("heading", name="No runs yet")).to_be_visible()
    expect(page.get_by_role("link", name="Choose a repository")).to_be_visible()
    expect(page.get_by_role("link", name="New evaluation")).to_be_visible()
    expect(page.locator("[data-blade]")).to_have_count(0)
    expect(page.locator("#app .btn-primary")).to_have_count(1)


@pytest.mark.parametrize("name", ["mixed", "big", "live", "huge"])
def test_rotor_draws_one_blade_per_trial_and_keeps_exclusions_unscored(live_server, page, name):
    item = _open_fixture_run(live_server, page, name)
    trials, totals = item["trials"], item["run"]["totals"]
    blades = page.locator("[data-blade]")
    expect(blades).to_have_count(len(trials))
    expect(page.locator("[data-rotor-table] tbody tr")).to_have_count(len(trials))
    outside = {t["trial_id"] for t in trials if t["excluded"]}
    drawn_outside = set(page.locator("[data-blade].excluded, [data-blade].unstable").evaluate_all(
        "nodes => nodes.map(node => node.dataset.blade)"
    ))
    assert drawn_outside == outside
    rotor = page.locator("[data-rotor]")
    expect(rotor).to_have_attribute("data-outside", str(len(outside)))
    expect(rotor).to_have_attribute("data-scored-set", str(len(trials) - len(outside)))
    expect(page.locator(".stage-score strong")).to_have_text(f"{totals['passed']}/{totals['scored']}")
    expect(page.locator("[data-blade].fail")).to_have_count(totals["failed"])
    expect(page.locator('[data-legend="fail"] b')).to_have_text(str(totals["failed"]))


def test_rotor_never_shows_unknown_cost_as_zero(live_server, page):
    _open_fixture_run(live_server, page, "big")
    expect(page.locator(".run-snapshot")).to_contain_text("Unknown")
    expect(page.locator(".run-snapshot")).not_to_contain_text("$0.00")
    label = page.locator("[data-blade]").first.get_attribute("aria-label")
    assert "cost Unknown" in label and "$0.00" not in label


def test_rotor_is_operable_from_the_keyboard(live_server, page):
    _open_fixture_run(live_server, page, "mixed")
    blades = page.locator("[data-blade]")
    expect(page.locator('[data-blade][tabindex="0"]')).to_have_count(1)
    blades.first.focus()
    expect(page.locator(".rotor-tip")).to_be_visible()
    expect(page.locator(".rotor-tip")).to_contain_text("Duration")
    page.keyboard.press("ArrowRight")
    expect(blades.nth(1)).to_be_focused()
    page.keyboard.press("End")
    expect(blades.last).to_be_focused()
    page.keyboard.press("Home")
    page.keyboard.press("Enter")
    expect(page.get_by_role("dialog")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_have_count(0)


def test_rotor_holds_still_for_reduced_motion(live_server, page):
    page.emulate_media(reduced_motion="reduce")
    _open_fixture_run(live_server, page, "live")
    expect(page.locator("[data-blade]")).to_have_count(24)
    expect(page.locator("[data-rotor] .grow, [data-rotor] .ignite")).to_have_count(0)
    moving = page.evaluate(
        "() => document.getAnimations().filter(a => a.effect.getComputedTiming().duration > 1).length"
    )
    assert moving == 0


def test_only_running_blades_loop(live_server, page):
    _open_fixture_run(live_server, page, "live")
    expect(page.locator("[data-blade]")).to_have_count(24)
    looping = page.evaluate(
        """() => document.getAnimations()
             .filter(a => a.effect.getComputedTiming().iterations === Infinity)
             .map(a => a.effect.target.closest('[data-blade]')?.classList.contains('running') || false)"""
    )
    assert looping and all(looping), looping


@pytest.mark.parametrize("name", ["one", "two", "three", "five"])
def test_few_trials_are_slim_blades_named_outside_the_dial(live_server, page, name):
    item = _open_fixture_run(live_server, page, name)
    expect(page.locator("[data-blade]")).to_have_count(len(item["trials"]))
    expect(page.locator("[data-rotor] .callout")).to_have_count(len(item["trials"]))
    # No blade is wider than a slim sector of the dial, and no name sits on it.
    assert page.evaluate(
        """() => {
          const mids = [...document.querySelectorAll('[data-blade]')].map(b => Number(b.dataset.mid));
          const dial = document.querySelector('[data-rotor] .ticks').getBoundingClientRect();
          return mids.every((m, i) => !i || m - mids[i - 1] <= 40)
            && [...document.querySelectorAll('[data-rotor] .callout')].every(t => {
              const box = t.getBoundingClientRect();
              return box.left >= dial.right && box.right <= document.documentElement.clientWidth;
            });
        }"""
    )


def test_trial_detail_never_covers_the_dial(live_server, page):
    _open_fixture_run(live_server, page, "mixed")
    page.locator("[data-blade]").first.focus()
    tip = page.locator(".rotor-tip")
    expect(tip).to_be_visible()
    assert tip.bounding_box()["y"] >= page.locator("[data-rotor] svg").bounding_box()["y"] + page.locator(
        "[data-rotor] svg"
    ).bounding_box()["height"] - 1


def test_dense_rotor_moves_by_arrow_and_picks_the_nearest_blade(live_server, page):
    _open_fixture_run(live_server, page, "huge")
    blades = page.locator("[data-blade]")
    expect(blades).to_have_count(300)
    blades.first.focus()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    expect(blades.nth(2)).to_be_focused()
    page.keyboard.press("ArrowLeft")
    expect(blades.nth(1)).to_be_focused()
    blades.nth(1).evaluate("node => node.blur()")
    # Just inside the hub ring, off every drawn blade: the closest one answers.
    dial = page.locator("[data-rotor] .ticks").bounding_box()
    page.mouse.move(dial["x"] + dial["width"] / 2, dial["y"] + dial["height"] * 0.82)
    expect(page.locator("[data-blade].near")).to_have_count(1)
    expect(page.locator(".rotor-tip")).to_be_visible()


def _compare(live_server, page, runs: list[dict]) -> None:
    console_fixtures.install(page, runs)
    page.goto(f"{live_server['base_url']}/#/compare", wait_until="domcontentloaded")
    page.locator("[data-compare-unpaired]").wait_for(timeout=30_000)


def test_compare_counts_match_the_rows_and_use_shared_tasks(live_server, page):
    runs = [console_fixtures.scenarios()[name] for name in ("mixed", "prior")]
    rows_a, rows_b = (run["report"]["per_task"] for run in runs)
    scored = lambda row: row["passed"] + row["failed"]
    shared = [(a, b) for a, b in zip(rows_a, rows_b) if scored(a) and scored(b)]
    _compare(live_server, page, runs)
    unpaired = page.locator('[data-group="none"] [data-pair]')
    assert unpaired.count() == len(rows_a) - len(shared) > 0
    expect(page.locator("[data-compare-unpaired] .stat-value")).to_have_text(str(unpaired.count()))
    expect(page.locator("[data-outcomes] [data-pair]")).to_have_count(len(rows_a))
    expect(page.locator("[data-dumbbell]")).to_have_count(0)
    passed_a, passed_b = (sum(pair[side]["passed"] for pair in shared) for side in (0, 1))
    expect(page.locator("[data-compare-rate]")).to_contain_text(
        f"A {passed_a}/{len(shared)}, B {passed_b}/{len(shared)} on {len(shared)} tasks"
    )


def test_compare_keeps_rates_for_repeated_trials(live_server, page):
    runs = [console_fixtures.scenarios()[name] for name in ("mixed", "prior")]
    for run in runs:
        for row in run["report"]["per_task"]:
            row["passed"] *= 3
            row["failed"] *= 3
    _compare(live_server, page, runs)
    expect(page.locator("[data-dumbbell]")).to_have_count(1)
    unpaired = page.locator('[data-dumbbell] [data-pair="none"]').count()
    expect(page.locator("[data-compare-unpaired] .stat-value")).to_have_text(str(unpaired))


def test_overview_shows_recent_runs_above_the_fold(live_server, page):
    page.set_viewport_size({"width": 1280, "height": 800})
    console_fixtures.install(page, [console_fixtures.scenarios()[n] for n in ("mixed", "prior", "older")])
    page.goto(f"{live_server['base_url']}/#/", wait_until="domcontentloaded")
    rows = page.locator("a.run-row")
    expect(rows).to_have_count(3)
    second = rows.nth(1).bounding_box()
    assert second["y"] + second["height"] <= 800, second
    expect(page.locator(".now-line")).to_have_count(0)


@pytest.mark.parametrize("width", [375, 768, 1280, 1920])
def test_run_pages_never_scroll_sideways(live_server, page, width):
    page.set_viewport_size({"width": width, "height": 900})
    item = _open_fixture_run(live_server, page, "mixed")
    for tab in ("", "/trials", "/timeline"):
        page.goto(f"{live_server['base_url']}/#/runs/{item['run']['run_id']}{tab}")
        page.locator("#run-tab > *").first.wait_for(timeout=30_000)
        over = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert over <= 0, f"{tab or '/'} overflows by {over}px at {width}px"


@pytest.mark.parametrize("change", ["provider", "base_url"])
def test_guided_connection_does_not_reuse_a_key_after_destination_change(live_server, page, change):
    base = live_server["base_url"]
    page.route("**/api/v1/setup/provider:test-connection", lambda route: route.abort())
    _open_setup(live_server, page)
    page.locator("#setup-repo").fill("fixture://demo-harness")
    page.locator("#setup-provider").select_option("openai-compatible")
    page.locator("#setup-model-input").fill("synthetic-model")
    page.locator("#setup-base-url").fill("https://a.example.invalid/v1")
    page.locator("#setup-api-key").fill("synthetic-test-key")
    if change == "provider":
        page.locator("#setup-provider").select_option("nvidia-nim")
        page.locator("#setup-model-input").fill("synthetic-model")
    else:
        page.locator("#setup-base-url").fill("https://b.example.invalid/v1")
    with page.expect_request("**/api/v1/setup/provider:test-connection") as request:
        page.locator("[data-setup-test]").click()
    payload = request.value.post_data_json
    assert "api_key" not in payload and "api_key_env" not in payload
    assert payload["provider"] == ("nvidia-nim" if change == "provider" else "openai-compatible")


def test_guided_run_reaches_verified_evidence(live_server, page):
    base = live_server["base_url"]
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    _open_setup(live_server, page)

    # Deterministic model of the CI flake (run 46887227606 attempt 1): the run
    # detail poll can land after the status flips to COMPLETED but before
    # finalize() exports and verifies the evidence bundle. Strip the bundle
    # from every terminal run-detail response for FINALIZE_WINDOW_S after the
    # first one, so the page must keep polling instead of freezing on a
    # terminal page with no "evidence verified" badge. Stripping only one
    # response is not enough: the 350 ms SSE refresh that is already scheduled
    # would carry the bundle and the test would pass even with the finalize
    # poll loop removed (t_2fd8af97).
    FINALIZE_WINDOW_S = 3.0
    race = {"stripped": 0, "first_terminal_at": None}
    run_detail = re.compile(r"/api/v1/runs/run_[0-9a-f]+$")

    def strip_bundle_while_finalizing(route):
        response = route.fetch()
        payload = response.json()
        terminal = payload.get("status") in {"COMPLETED", "FAILED", "CANCELLED"}
        if terminal and payload.get("bundle"):
            if race["first_terminal_at"] is None:
                race["first_terminal_at"] = time.monotonic()
            if time.monotonic() - race["first_terminal_at"] < FINALIZE_WINDOW_S:
                payload["bundle"] = None
                race["stripped"] += 1
                route.fulfill(response=response, json=payload)
                return
        route.fulfill(response=response)

    page.route(run_detail, strip_bundle_while_finalizing)

    # The repository is the only answer without a default.
    page.locator("#setup-repo").fill("fixture://demo-harness")
    expect(page.locator("#setup-model-select")).to_have_value(re.compile("fixture-model$"))
    expect(page.locator("#setup-count")).to_contain_text("2 trials")
    expect(page.locator("#setup-benchmark-state")).to_contain_text("2 tasks chosen")
    expect(page.locator("#setup-key-state")).to_contain_text("No key needed")
    expect(page.locator("#setup-model-state")).to_contain_text("Price known")
    page.locator("[data-setup-start]").click()
    expect(page.locator("[data-setup-starting], .run-heading")).to_be_visible()

    page.wait_for_url(re.compile(r"#/runs/run_[0-9a-f]+"), timeout=SETUP_TIMEOUT_MS)
    run_id = page.url.rsplit("/", 1)[-1]
    assert run_id.startswith("run_")

    # The live run page reaches the terminal state and shows the verified bundle.
    expect(page.locator(".run-id")).to_have_text(run_id, timeout=30_000)
    expect(page.locator(".run-heading .badge")).to_have_text("Completed", timeout=SETUP_TIMEOUT_MS)
    expect(page.locator("body")).to_contain_text("2/2", timeout=30_000)
    # The badge is its own element, and it is the evidence verdict: wait on the
    # badge, not on the whole body text, so a re-render can never satisfy this
    # with unrelated copy.
    verified_badge = page.locator("[data-run-verified]")
    expect(verified_badge).to_be_visible(timeout=30_000)
    expect(verified_badge).to_have_text("Verified")
    expect(page.get_by_role("heading", name="Trial results")).to_be_visible()
    assert page.locator(".run-diagnostics").get_attribute("open") is None
    summary_tab = page.get_by_role("tab", name="Summary")
    summary_tab.focus()
    summary_tab.press("ArrowRight")
    expect(page.get_by_role("tab", name="Trials")).to_have_attribute("aria-selected", "true")
    assert race["stripped"] >= 1, (
        f"race probe never saw a terminal run page without its bundle: {race}"
    )

    # Evidence tab: the bundle paths, digest, and content-addressed artifacts
    # come from the API, not from a static placeholder.
    page.locator('[data-tab="evidence"]').click()
    expect(page.locator("body")).to_contain_text("Bundle verified", timeout=30_000)
    artifacts = page.locator(".evidence-grid .artifact")
    expect(artifacts.first).to_be_visible(timeout=30_000)
    expect(page.get_by_role("heading", name="Run files", exact=False)).to_be_visible()
    assert artifacts.count() >= 4
    artifacts.first.get_by_text("File details", exact=True).click()
    expect(artifacts.first.locator(".sha")).to_be_visible()
    hashes = page.locator(".evidence-grid .artifact .sha").all_text_contents()
    assert hashes and all(re.fullmatch(r"[0-9a-f]{64}", value.strip()) for value in hashes)

    # Report tab: the generated report is rendered from the persisted run.
    page.locator('[data-tab="report"]').click()
    expect(page.locator("body")).to_contain_text("Final report", timeout=30_000)
    expect(page.locator("body")).to_contain_text("Repeats per scored trial", timeout=30_000)

    # Cross-check the same run through the API the duplicate of the UI would use.
    report = page.request.get(f"{base}/api/v1/runs/{run_id}/report?format=json")
    assert report.ok, report.text()
    payload = report.json()
    assert payload["denominator"]["passed"] == 2
    assert payload["denominator"]["scored"] == 2
    assert payload["verification"]["repeats_per_trial"] == 2
    assert page_errors == [], page_errors


def test_setup_puts_each_problem_beside_its_field(live_server, page):
    _open_setup(live_server, page)
    expect(page.locator(".ask h2")).to_have_text(
        ["1Harness repository", "2Benchmarks", "3API key", "4Model"]
    )
    assert page.locator(".advanced").get_attribute("open") is None
    posted: list[str] = []
    page.on("request", lambda r: r.method == "POST" and posted.append(r.url))
    page.locator("[data-setup-start]").click()
    expect(page.locator("#setup-problem-repo")).to_contain_text("Enter the repository address")
    expect(page.locator("#setup-repo")).to_be_focused()
    expect(page.locator("#setup-repo")).to_have_attribute("aria-invalid", "true")

    page.locator("#setup-repo").fill("fixture://demo-harness")
    expect(page.locator("#setup-problem-repo")).to_be_hidden()
    page.locator('input[name="setup-version"]:checked').click()
    page.locator("[data-setup-start]").click()
    expect(page.locator("#setup-problem-benchmarks")).to_contain_text("at least one benchmark")

    # A problem under Advanced opens it.
    page.locator('input[name="setup-version"]').first.check()
    page.locator(".advanced > summary").click()
    page.locator("#setup-trials").fill("0")
    page.locator(".advanced > summary").click()
    page.locator("[data-setup-start]").click()
    expect(page.locator("#setup-trials")).to_be_visible()
    expect(page.locator("#setup-problem-trials")).to_contain_text("1 to 50")
    assert posted == []


def test_spend_limit_sends_an_explicit_null_and_never_prices_unknown_as_zero(live_server, page):
    _open_setup(live_server, page)
    page.locator("#setup-repo").fill("fixture://demo-harness")
    expect(page.locator("#setup-max-usd")).to_have_value("5")
    page.locator("#setup-model-select").select_option(label="Mystery model (unknown price)")
    expect(page.locator("#setup-spend-tokens")).to_be_checked()
    expect(page.locator("#setup-model-state")).to_contain_text("Price unknown")
    expect(page.locator("#setup-summary")).not_to_contain_text("$0")
    page.locator("#setup-spend-usd").check()
    expect(page.locator("#setup-spend-note")).to_contain_text("cannot be enforced")
    page.locator("#setup-spend-tokens").check()

    page.route("**/api/v1/setup/sessions", lambda route: route.abort())
    with page.expect_request("**/api/v1/setup/sessions") as request:
        page.locator("[data-setup-start]").click()
    payload = request.value.post_data_json
    assert "max_usd" in payload and payload["max_usd"] is None


def _no_entrypoint_repo(tmp_path):
    repo = tmp_path / "no-entrypoint"
    repo.mkdir()
    (repo / "notes.txt").write_text("nothing to run here\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b.invalid", "-c", "user.name=t", "commit", "-qm", "init"]):
        subprocess.run(["git", *args], cwd=repo, check=True)
    return repo


def test_failed_setup_asks_for_one_thing_and_can_be_edited(live_server, page, tmp_path):
    repo = _no_entrypoint_repo(tmp_path)
    _open_setup(live_server, page)
    page.locator("#setup-repo").fill(str(repo))
    page.locator("[data-setup-start]").click()

    bar = page.locator(".alertbar")
    expect(bar).to_have_count(1, timeout=SETUP_TIMEOUT_MS)
    expect(bar.locator("button")).to_have_count(1)
    expect(page.locator(".steps li.failed")).to_contain_text("Build and check the harness")
    session_url = page.url
    bar.get_by_role("button", name="Edit inputs").click()
    expect(page.locator("#setup-panel-title")).to_have_text("Edit saved setup")
    expect(page.locator("#setup-repo")).to_have_value(str(repo))
    page.locator("#setup-repo").fill("fixture://demo-harness")
    page.locator("[data-setup-save]").click()
    expect(page.locator("#setup-panel-title")).to_have_text("Saved, not started")
    expect(page.locator(".facts").first).to_contain_text("fixture://demo-harness")
    assert page.url == session_url

    # Reloading the saved setup reads it back from the server.
    page.reload(wait_until="domcontentloaded")
    expect(page.locator(".facts").first).to_contain_text("fixture://demo-harness")
    page.locator("[data-setup-resume-start]").click()
    page.wait_for_url(re.compile(r"#/runs/run_[0-9a-f]+"), timeout=SETUP_TIMEOUT_MS)


def _session_budget(live_server, page, session_id: str) -> dict:
    response = page.request.get(f"{live_server['base_url']}/api/v1/setup/sessions/{session_id}")
    assert response.ok, response.text()
    return response.json()["budget"]


def test_no_dollar_limit_starts_a_token_only_run_with_unknown_cost(live_server, page):
    _open_setup(live_server, page)
    page.locator("#setup-repo").fill("fixture://demo-harness")
    page.locator("#setup-model-select").select_option(label="Mystery model (unknown price)")
    expect(page.locator("#setup-spend-tokens")).to_be_checked()
    page.locator("[data-setup-start]").click()
    page.wait_for_url(re.compile(r"#/runs/run_[0-9a-f]+"), timeout=SETUP_TIMEOUT_MS)
    run_id = page.url.rsplit("/", 1)[-1]
    expect(page.locator(".run-heading .badge")).to_have_text("Completed", timeout=SETUP_TIMEOUT_MS)
    expect(page.locator(".run-snapshot")).to_contain_text("Unknown")
    expect(page.locator(".run-snapshot")).not_to_contain_text("$0")

    run = page.request.get(f"{live_server['base_url']}/api/v1/runs/{run_id}").json()
    assert run["spec"]["budget"]["max_usd"] is None
    assert run["spec"]["budget"]["max_completion_tokens"] > 0
    assert run["totals"]["cost_status"] == "UNKNOWN"


def test_saved_setup_changes_between_a_dollar_limit_and_none(live_server, page):
    options = page.request.get(f"{live_server['base_url']}/api/v1/setup/options").json()
    version = next(v for v in options["benchmark_versions"] if "terminal-bench" in v["benchmark_name"])
    created = page.request.post(
        f"{live_server['base_url']}/api/v1/setup/sessions",
        data={"repo_url": "fixture://demo-harness", "model_ref": "fixture-model", "max_usd": 5,
              "benchmark_version_ids": [version["benchmark_version_id"]]},
    )
    assert created.status == 201, created.text()
    session_id = created.json()["session_id"]
    page.goto(f"{live_server['base_url']}/#/setup/{session_id}", wait_until="domcontentloaded")
    facts = page.locator(".facts").first
    expect(facts).to_contain_text("$5.00")

    def edit(choose) -> None:
        page.get_by_role("button", name="Edit inputs").click()
        expect(page.locator("#setup-panel-title")).to_have_text("Edit saved setup")
        choose()
        page.locator("[data-setup-save]").click()
        expect(page.locator("#setup-panel-title")).to_have_text("Saved, not started")

    edit(lambda: page.locator("#setup-spend-tokens").check())
    expect(facts).to_contain_text("No dollar limit, token limits only")
    assert _session_budget(live_server, page, session_id)["max_usd"] is None
    page.reload(wait_until="domcontentloaded")
    expect(facts).to_contain_text("No dollar limit, token limits only")

    def seven_dollars() -> None:
        expect(page.locator("#setup-spend-tokens")).to_be_checked()
        page.locator("#setup-spend-usd").check()
        page.locator("#setup-max-usd").fill("7")

    edit(seven_dollars)
    expect(facts).to_contain_text("$7.00")
    assert _session_budget(live_server, page, session_id)["max_usd"] == 7


@pytest.mark.parametrize("width", [375, 1280])
def test_stopped_setup_offers_edit_once_and_the_bar_ends_below_the_actions(live_server, page, tmp_path, width):
    repo = _no_entrypoint_repo(tmp_path)
    page.set_viewport_size({"width": width, "height": 700})
    _open_setup(live_server, page)
    page.locator("#setup-repo").fill(str(repo))
    page.locator("[data-setup-start]").click()
    bar = page.locator(".alertbar")
    expect(bar).to_have_count(1, timeout=SETUP_TIMEOUT_MS)
    expect(page.get_by_role("button", name="Edit inputs")).to_have_count(1)
    # Tabbing or scrolling to a control must not leave it underneath the bar.
    page.evaluate("document.documentElement.style.scrollBehavior = 'auto'")
    for name in ("Retry start", "Duplicate", "Delete session"):
        button = page.get_by_role("button", name=name)
        button.evaluate("node => node.scrollIntoView({block: 'end'})")
        box, cover = button.bounding_box(), bar.bounding_box()
        assert box["y"] + box["height"] <= cover["y"] + 0.5, f"{name} is under the bar at {width}px"


@pytest.mark.parametrize("width", [375, 768, 1280, 1920])
def test_setup_pages_never_scroll_sideways(live_server, page, width):
    page.set_viewport_size({"width": width, "height": 900})
    for route, ready in (("setup", "#setup-repo"), ("onboard", "#repo-url"), ("handoff", "#handoff-repo")):
        page.goto(f"{live_server['base_url']}/#/{route}", wait_until="domcontentloaded")
        page.locator(ready).wait_for(timeout=30_000)
        page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
        over = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert over <= 0, f"{route} overflows by {over}px at {width}px"


def test_setup_is_operable_from_the_keyboard(live_server, page):
    _open_setup(live_server, page)
    page.locator("#setup-repo").focus()
    page.keyboard.type("fixture://demo-harness")
    order = []
    for _ in range(40):
        page.keyboard.press("Tab")
        order.append(page.evaluate("document.activeElement.id || document.activeElement.getAttribute('name') || document.activeElement.textContent.trim()"))
        if order[-1] == "Start evaluation":
            break
    wanted = ["setup-version", "setup-provider", "setup-model-select", "setup-spend", "Start evaluation"]
    positions = [next(i for i, name in enumerate(order) if name.startswith(w)) for w in wanted]
    assert positions == sorted(positions), order
    # A choice that rebuilds the page keeps focus where it was.
    page.locator("#setup-spend-usd").focus()
    page.keyboard.press("ArrowDown")
    expect(page.locator("#setup-spend-tokens")).to_be_focused()
    expect(page.locator("#setup-spend-tokens")).to_be_checked()


def test_keyboard_focus_and_skip_link_in_a_real_browser(live_server, page):
    page.goto(f"{live_server['base_url']}/#/runs", wait_until="domcontentloaded")
    page.locator("h1").first.wait_for(state="visible", timeout=30_000)
    page.keyboard.press("Tab")
    focused = page.evaluate("() => ({tag: document.activeElement.tagName, cls: document.activeElement.className, text: document.activeElement.textContent.trim()})")
    assert focused["tag"] == "A", focused
    assert "skip-link" in focused["cls"], focused
    assert "Skip to content" in focused["text"]
    page.keyboard.press("Enter")
    assert page.evaluate("() => document.activeElement.id") == "app"

    # Escape closes the navigation disclosure and the mobile menu state.
    page.locator("#nav-more summary").click()
    assert page.evaluate("() => document.querySelector('#nav-more').open") is True
    page.keyboard.press("Escape")
    assert page.evaluate("() => document.querySelector('#nav-more').open") is False


def test_reduced_motion_in_a_real_browser(live_server, browser):
    context = browser.new_context(reduced_motion="reduce")
    page = context.new_page()
    try:
        page.goto(f"{live_server['base_url']}/", wait_until="domcontentloaded")
        page.locator("h1").first.wait_for(state="visible", timeout=30_000)
        assert page.evaluate(
            "() => matchMedia('(prefers-reduced-motion: reduce)').matches"
        ) is True
        duration = page.evaluate(
            """() => {
              const el = document.createElement('span');
              el.className = 'spinner';
              document.body.appendChild(el);
              const value = getComputedStyle(el).animationDuration;
              el.remove();
              return value;
            }"""
        )
        seconds = float(duration.rstrip("s")) if duration.endswith("s") else float(duration)
        assert seconds <= 0.001, f"reduced motion left animation at {duration}"
    finally:
        context.close()
