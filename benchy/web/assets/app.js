/* Benchy web app.
 * Vanilla ES modules: hash router, REST client, SSE live stream, evidence viewer.
 * The API is the only backend; nothing here talks to Docker or a database.
 */

import { trialKind, KIND_LABEL, rotor, bindRotor, ghostRotor, verdictStrip, durationChart, gantt, meter, scoreTrend, pairTasks, pairedTotals, compareChart } from "./charts.js";

const API = "/api/v1";
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

/* Async renders capture the route generation they started with. Any write
 * after an await goes through pageHost()/isCurrent() so a slow request cannot
 * clobber a newer route or a closed drawer. */
const isCurrent = (gen) => gen === state.generation;
const pageHost = (gen) => {
  if (!isCurrent(gen)) return null;
  return $("#app");
};

const blankSetupForm = () => ({
  repoUrl: "", commit: "", subdir: ".", benchmarkFamily: "terminal-bench",
  benchmarkIds: [], scope: "full", taskIds: [],
  provider: "", modelRef: "", modelMode: "configured", baseUrl: "",
  apiKey: "", apiKeyEnv: "", useEnvKey: false,
  assistantHarness: "builtin",
  trialsPerTask: 1, verificationRepeats: 2, maxUsd: 5, maxWallClockS: 3600,
  maxPromptTokens: null, maxCompletionTokens: null,
  concurrency: null,
});

const state = {
  health: null,
  healthError: "",
  system: { health: null, issues: null, capacity: null, available: false, checked: false, checkedAt: 0, loading: false, error: "" },
  route: "",
  routed: false,
  generation: 0,
  drawerGeneration: 0,
  runs: [],
  motion: {},
  eventsTruncated: false,
  benchmarks: [],
  benchmarkJob: null,
  models: [],
  harnesses: [],
  agents: [],
  run: null,
  trials: [],
  events: [],
  artifacts: [],
  checkpoints: [],
  stream: null,
  lastSeq: 0,
  refreshTimer: null,
  runRefreshTimer: null,
  finalizeTimer: null,
  finalizePolls: 0,
  runClockTimer: null,
  selectedTrial: null,
  filter: "all",
  tab: "overview",
  // Filled by resetSetupState(); the rest of a setup view starts empty.
  setup: { options: null, optionsAt: 0, optionsError: "", optionsPromise: null, form: blankSetupForm(), editMode: false, sessionId: "", session: null },
  wizard: { step: 1, source: null, agent: null, harness: null, busy: false, edit: false, extraGate: false },
  handoff: {
    repoUrl: "", commit: "", subdir: ".", family: "terminal-bench",
    benchmark: "", tasks: [], models: [], trials: 1, repeats: 2,
    timeout: 600, autoRepair: true, autoVerify: true,
    busy: false, stage: "", result: null, run: null, repair: null, verification: null,
    error: "", poll: null,
  },
  compare: { left: "", right: "" },
  liveLog: "",
  incidents: [],
  incident: { current: null, tab: "diagnosis", trace: null, traceError: "" },
};

/* ------------------------------------------------------------------ */
/* utilities                                                          */
/* ------------------------------------------------------------------ */
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const short = (value, n = 12) => {
  const s = String(value ?? "");
  return s.length > n ? s.slice(0, n) + "…" : s;
};
const fmtNum = (n) => Number(n ?? 0).toLocaleString("en-US");
const fmtMoney = (n, known = true) => {
  if (!known) return "Unknown";
  const v = Number(n ?? 0);
  if (v === 0) return "$0.00";
  if (v < 0.01) return "$" + v.toFixed(4);
  return "$" + v.toFixed(2);
};
const costStatusOf = (value, fallbackKnown = true) => {
  const s = String(value || "").toUpperCase();
  if (s === "UNKNOWN" || s === "KNOWN_FREE" || s === "KNOWN") return s;
  return fallbackKnown ? "KNOWN" : "UNKNOWN";
};
const fmtCost = (n, status, fallbackKnown = true) => {
  const s = costStatusOf(status, fallbackKnown);
  if (s === "UNKNOWN") return "Unknown";
  if (s === "KNOWN_FREE") return "$0.00 free";
  return fmtMoney(n, true);
};
const costBadge = (status) => {
  const s = costStatusOf(status);
  const cls = s === "UNKNOWN" ? "warn" : "pass";
  const label = s === "UNKNOWN" ? "Unknown" : s === "KNOWN_FREE" ? "known free" : "priced";
  return `<span class="badge ${cls}">${label}</span>`;
};
const costStatusLabel = (status) => {
  const s = costStatusOf(status);
  return s === "UNKNOWN" ? "price unknown" : s === "KNOWN_FREE" ? "known free" : "priced";
};
const fmtBudget = (budget) => {
  if (!budget) return "";
  const usd = budget.max_usd == null ? "no USD cap" : `USD cap ${fmtMoney(budget.max_usd)}`;
  const enforce = budget.max_usd != null && budget.usd_cap_enforceable === false ? " (unenforceable)" : "";
  const prompt = `${budget.prompt_tokens ?? 0}/${budget.max_prompt_tokens ?? "?"} prompt`;
  const completion = `${budget.completion_tokens ?? 0}/${budget.max_completion_tokens ?? "?"} completion`;
  return `${usd}${enforce} · ${prompt} · ${completion}`;
};
const fmtDuration = (s) => {
  const v = Number(s ?? 0);
  if (!v) return "—";
  if (v < 60) return v.toFixed(1) + "s";
  const m = Math.floor(v / 60), r = Math.round(v % 60);
  return `${m}m ${r}s`;
};
const relTime = (ts) => {
  if (!ts) return "—";
  const diff = Date.now() / 1000 - Number(ts);
  if (diff < 60) return "just now";
  if (diff < 3600) return Math.floor(diff / 60) + "m ago";
  if (diff < 86400) return Math.floor(diff / 3600) + "h ago";
  return Math.floor(diff / 86400) + "d ago";
};
const clock = (ts) => new Date(Number(ts || 0) * 1000).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dateTime = (ts) => ts ? new Date(Number(ts) * 1000).toLocaleString() : "—";

/* API enums (VERIFIER_UNSTABLE, run.finished, pass) as words in sentence case. */
function human(value) {
  let text = String(value ?? "").replace(/[_.]+/g, " ").trim();
  if (text === text.toUpperCase()) text = text.toLowerCase();
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function badge(status) {
  const s = String(status || "unknown").toLowerCase();
  return `<span class="badge ${esc(s)}"><span>${esc(human(status || "unknown"))}</span></span>`;
}

function trialClass(t) {
  if (t.excluded) return "excluded";
  if (t.verdict === "PASS") return "pass";
  if (t.verdict === "FAIL") return "fail";
  return String(t.state || "pending").toLowerCase();
}

function toast(message, kind = "info", timeout = 4200) {
  const stack = $("#toast-stack");
  const node = document.createElement("div");
  node.className = `toast ${kind}`;
  node.textContent = message;
  stack.appendChild(node);
  setTimeout(() => { node.style.opacity = "0"; setTimeout(() => node.remove(), 180); }, timeout);
}

async function api(path, options = {}) {
  const headers = { Accept: "application/json", ...(options.headers || {}) };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  const response = await fetch(API + path, {
    method: options.method || "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  const text = await response.text();
  let payload = null;
  try { payload = text ? JSON.parse(text) : null; } catch { payload = text; }
  if (!response.ok) {
    const detail = payload && typeof payload === "object" ? (payload.detail || payload.title || JSON.stringify(payload)) : String(payload);
    const err = new Error(detail || `HTTP ${response.status}`);
    err.status = response.status;
    err.payload = payload;
    throw err;
  }
  return payload;
}

const uid = () => (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()) + Math.random().toString(16).slice(2));

function copy(text) {
  navigator.clipboard?.writeText(text).then(() => toast("Copied", "ok", 1400)).catch(() => toast("Copy failed", "error"));
}

/* Incident copilot surfaces. Approval still goes through the existing
 * run-actions API; the browser never executes a repair itself. */
const INCIDENT_EXECUTABLE_ACTIONS = new Set(["RESTART_TRIAL", "QUARANTINE_TASK"]);
const ACTOR_STORAGE_KEY = "benchy:actor";
const currentActor = () => {
  try { return localStorage.getItem(ACTOR_STORAGE_KEY) || "local"; } catch { return "local"; }
};
const rememberActor = (name) => {
  try { if (name) localStorage.setItem(ACTOR_STORAGE_KEY, name); } catch { /* private mode */ }
};
function domText(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = String(text ?? "");
  return node;
}
function traceDetails(summary, text) {
  const details = document.createElement("details");
  details.className = "mt-12";
  details.appendChild(domText("summary", "muted small", summary));
  const pre = document.createElement("pre");
  pre.className = "codeblock mt-8";
  pre.style.maxHeight = "320px";
  pre.textContent = String(text ?? "");
  details.appendChild(pre);
  return details;
}

/* ------------------------------------------------------------------ */
/* modal + drawer                                                     */
/* ------------------------------------------------------------------ */
function closeOverlay() {
  // Invalidate any in-flight drawer render. A second close (route change plus
  // scrim click) must not dereference an already-removed drawer.
  state.drawerGeneration += 1;
  $$(".scrim").forEach((el) => el.remove());
  $$(".modal").forEach((el) => el.remove());
  const root = $("#drawer-root");
  const drawer = root ? $(".drawer", root) : null;
  if (drawer && root) {
    drawer.classList.remove("show");
    setTimeout(() => {
      // Only clear the drawer we closed; a new drawer may have opened since.
      if (root.isConnected && $(".drawer", root) === drawer) root.innerHTML = "";
    }, 180);
  }
}

function modal({ title, body, confirm = "Confirm", cancel = "Cancel", danger = false, requireReason = false, reasonLabel = "Reason", extra = "", collect = false }) {
  return new Promise((resolve) => {
    const root = $("#modal-root");
    root.innerHTML = `
      <div class="scrim show"></div>
      <div class="modal show" role="dialog" aria-modal="true" aria-label="${esc(title)}">
        <div class="modal-head"><h3>${esc(title)}</h3><button class="icon-btn drawer-close" data-close>×</button></div>
        <div class="modal-body">
          <div class="muted small">${body || ""}</div>
          ${requireReason ? `<div class="field mt-16"><label for="modal-reason">${esc(reasonLabel)}</label><textarea id="modal-reason" placeholder="Why? This is recorded in the audit."></textarea></div>` : ""}
          ${extra}
        </div>
        <div class="modal-foot">
          <button class="btn" data-close>${esc(cancel)}</button>
          <button class="btn ${danger ? "btn-danger" : "btn-primary"}" id="modal-confirm">${esc(confirm)}</button>
        </div>
      </div>`;
    const finish = (value) => { root.innerHTML = ""; resolve(value); };
    $$("[data-close]", root).forEach((b) => b.addEventListener("click", () => finish(null)));
    $(".scrim", root)?.addEventListener("click", () => finish(null));
    $("#modal-confirm", root).addEventListener("click", () => {
      const values = {};
      if (collect) $$("input, select, textarea", root).forEach((el) => { if (el.id) values[el.id] = el.value; });
      if (requireReason) {
        const reason = $("#modal-reason", root)?.value.trim() || "";
        if (!reason) { toast("A reason is required", "error"); return; }
        finish(collect ? { reason, values } : { reason });
      } else finish(collect ? { values } : true);
    });
    setTimeout(() => ($("#modal-reason", root) || $("#confirm-focus", root) || $("#modal-confirm", root))?.focus(), 30);
  });
}

/* ------------------------------------------------------------------ */
/* markdown (small, safe renderer for reports)                        */
/* ------------------------------------------------------------------ */
function inlineMd(text) {
  let t = esc(text);
  t = t.replace(/`([^`]+)`/g, "<code>$1</code>");
  t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  t = t.replace(/\*([^*]+)\*/g, "<em>$1</em>");
  t = t.replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
  return t;
}

function mdToHtml(md) {
  const lines = String(md || "").replace(/\r/g, "").split("\n");
  const out = [];
  let i = 0;
  let inCode = false;
  let code = [];
  let list = null;
  let para = [];
  const flushPara = () => { if (para.length) { out.push(`<p>${inlineMd(para.join(" ")).replace(/&lt;br&gt;/g, "<br>")}</p>`); para = []; } };
  const flushList = () => { if (list) { out.push(`<${list}><li>${listItems.join("</li><li>")}</li></${list}>`); list = null; listItems = []; } };
  let listItems = [];
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      flushPara(); flushList();
      if (inCode) { out.push(`<pre><code>${esc(code.join("\n"))}</code></pre>`); code = []; inCode = false; }
      else inCode = true;
      i++; continue;
    }
    if (inCode) { code.push(line); i++; continue; }
    if (/^\s*\|/.test(line) && i + 1 < lines.length && /^\s*\|\s*:?-{2,}/.test(lines[i + 1])) {
      flushPara(); flushList();
      const headers = line.split("|").slice(1, -1).map((x) => x.trim());
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|/.test(lines[i])) {
        rows.push(lines[i].split("|").slice(1, -1).map((x) => x.trim()));
        i++;
      }
      out.push(`<div class="table-wrap"><table><thead><tr>${headers.map((h) => `<th>${inlineMd(h)}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${inlineMd(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
      continue;
    }
    let m;
    if ((m = line.match(/^(#{1,4})\s+(.*)$/))) {
      flushPara(); flushList();
      const lvl = Math.min(m[1].length, 3);
      out.push(`<h${lvl}>${inlineMd(m[2])}</h${lvl}>`); i++; continue;
    }
    if (/^\s*[-*]\s+/.test(line)) {
      flushPara();
      if (list !== "ul") { flushList(); list = "ul"; }
      listItems.push(inlineMd(line.replace(/^\s*[-*]\s+/, ""))); i++; continue;
    }
    if (/^\s*\d+\.\s+/.test(line)) {
      flushPara();
      if (list !== "ol") { flushList(); list = "ol"; }
      listItems.push(inlineMd(line.replace(/^\s*\d+\.\s+/, ""))); i++; continue;
    }
    if (/^\s*>\s?/.test(line)) { flushPara(); flushList(); out.push(`<blockquote>${inlineMd(line.replace(/^\s*>\s?/, ""))}</blockquote>`); i++; continue; }
    if (!line.trim()) { flushPara(); flushList(); i++; continue; }
    para.push(line.trim() + (line.endsWith("  ") ? "<br>" : "")); i++;
  }
  flushPara(); flushList();
  return `<div class="md">${out.join("\n")}</div>`;
}

/* ------------------------------------------------------------------ */
/* shell / router                                                     */
/* ------------------------------------------------------------------ */
const NAV = [
  ["", "home"], ["runs", "runs"], ["setup", "setup"], ["onboard", "onboard"],
  ["benchmarks", "benchmarks"], ["models", "models"], ["harnesses", "harnesses"],
  ["agents", "agents"], ["handoff", "handoff"], ["compare", "compare"], ["settings", "settings"],
];

function setActiveNav(section) {
  $$(".topbar a[data-nav]").forEach((link) => {
    const active = link.dataset.nav === section;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  const more = $("#nav-more");
  if (more) {
    const inMenu = $$(".nav-menu a[data-nav]", more).some((a) => a.dataset.nav === section);
    more.classList.toggle("active", inMenu);
  }
}

function parseRoute() {
  const hash = location.hash.replace(/^#\/?/, "");
  const parts = hash.split("/").filter(Boolean).map((part) => part.split("?")[0]);
  if (!parts.length) return { page: "home", parts: [] };
  if (parts[0] === "runs" && parts[1]) {
    if (parts[2] === "trials" && parts[3]) return { page: "trial", parts, runId: parts[1], trialId: parts[3] };
    return { page: "run", parts, runId: parts[1], tab: parts[2] || "overview" };
  }
  if (parts[0] === "setup" && parts[1]) return { page: "setup", parts, sessionId: parts[1] };
  return { page: parts[0], parts };
}

async function route() {
  const firstRoute = !state.routed;
  state.routed = true;
  const generation = ++state.generation;
  stopHandoffPoll();
  stopSetupPoll();
  stopRunClock();
  closeStream();
  closeOverlay();
  const r = parseRoute();
  state.route = r.page;
  state.tab = r.tab || "overview";
  setActiveNav(r.page === "run" || r.page === "trial" ? "runs" : r.page);
  const app = $("#app");
  if (!app || !isCurrent(generation)) return;
  app.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading</div>`;
  try {
    if (r.page === "home") await renderHome();
    else if (r.page === "runs") await renderRuns();
    else if (r.page === "run") await renderRun(r.runId);
    else if (r.page === "trial") await renderRun(r.runId, r.trialId);
    else if (r.page === "setup") await renderSetup(r.sessionId || "");
    else if (r.page === "onboard") renderOnboard();
    else if (r.page === "handoff") await renderHandoff();
    else if (r.page === "new-run") renderNewRun(parseQuery());
    else if (r.page === "benchmarks") await renderBenchmarks();
    else if (r.page === "models") await renderModels();
    else if (r.page === "harnesses") await renderHarnesses();
    else if (r.page === "agents") await renderAgents();
    else if (r.page === "settings") await renderSettings();
    else if (r.page === "compare") await renderCompare();
    else app.innerHTML = `<div class="empty"><h3>No such page</h3><p>The route <code class="code">${esc(location.hash)}</code> does not exist.</p><a class="btn" href="#/">Go home</a></div>`;
  } catch (err) {
    console.error(err);
    if (!isCurrent(generation) || !app.isConnected) return;
    app.innerHTML = `<div class="empty"><h3>This page could not load</h3><p>${esc(err.message || String(err))}</p><button class="btn" data-reload>Reload</button></div>`;
    app.querySelector("[data-reload]")?.addEventListener("click", () => location.reload());
  }
  window.scrollTo({ top: 0, behavior: "instant" });
  // Keyboard/screen-reader route changes land on the new page content rather
  // than leaving focus on the navigation link that was just used. The initial
  // load keeps focus on the document so the skip link is the first tab stop.
  if (!firstRoute) app.focus({ preventScroll: true });
}

function parseQuery() {
  const raw = (location.hash.split("?")[1] || "");
  return Object.fromEntries(new URLSearchParams(raw));
}

function navigate(path) { location.hash = "#/" + path.replace(/^#?\//, ""); }

/* ------------------------------------------------------------------ */
/* health pill + system snapshot                                      */
/* ------------------------------------------------------------------ */
async function loadHealth() {
  try {
    state.health = await api("/health");
    state.healthError = "";
    const pill = $("#runtime-pill");
    if (pill) {
      pill.classList.remove("bad");
      pill.classList.add("ok");
      pill.title = `API online · worker ${state.health.worker.running ? "running" : "not running"} · ${state.health.storage}`;
    }
    if ($("#runtime-label")) $("#runtime-label").textContent = `${state.health.runtime}${state.health.isolated ? " · isolated" : " · local"}`;
    if ($("#footer-version")) $("#footer-version").textContent = "v" + state.health.version;
    return state.health;
  } catch (err) {
    state.health = null;
    state.healthError = err.message || "API offline";
    const pill = $("#runtime-pill");
    if (pill) {
      pill.classList.remove("ok");
      pill.classList.add("bad");
      pill.title = state.healthError;
    }
    if ($("#runtime-label")) $("#runtime-label").textContent = "API offline";
    return null;
  }
}

async function loadSetupOptions(force = false) {
  const s = state.setup;
  if (!force && s.options && Date.now() - s.optionsAt < 60_000) return s.options;
  if (!force && s.optionsPromise) return s.optionsPromise;
  s.optionsPromise = api("/setup/options")
    .then((data) => {
      s.options = data;
      s.optionsAt = Date.now();
      s.optionsError = "";
      ensureSetupDefaults();
      return data;
    })
    .catch((err) => {
      s.optionsError = err.message || "Setup options are unavailable";
      throw err;
    })
    .finally(() => { s.optionsPromise = null; });
  return s.optionsPromise;
}

async function loadSystemSnapshot(force = false) {
  const sys = state.system;
  if (sys.loading) return sys;
  if (sys.checked && !force && Date.now() - (sys.checkedAt || 0) < 30_000) return sys;
  sys.loading = true;
  const probe = (path) => api(path).then((data) => ({ ok: true, data })).catch((err) => ({ ok: false, status: err.status, message: err.message }));
  const [health, issues, capacity] = await Promise.all([
    probe("/system/health"),
    probe("/system/issues?limit=200"),
    probe("/system/capacity"),
  ]);
  state.system = {
    health: health.ok ? health.data : null,
    issues: issues.ok ? issues.data : null,
    capacity: capacity.ok ? capacity.data : null,
    available: health.ok || issues.ok || capacity.ok,
    checked: true,
    checkedAt: Date.now(),
    loading: false,
    error: !health.ok && !issues.ok && !capacity.ok
      ? ([401, 403, 404].includes(Number(health.status || issues.status || capacity.status)) ? "" : (health.message || issues.message || capacity.message || ""))
      : "",
  };
  return state.system;
}

const reducedMotion = () => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

const priceKnown = (trial) => trial.verification?.gateway?.price_known !== false;

const isSimulated = (run) => Boolean(run?.models?.length && run.models.every((model) => model.provider === "benchy-fake"));

/* The last time each trial was picked up, for the length of a running blade. */
function runningSince(events) {
  const since = new Map();
  for (const event of events || []) {
    if (event.kind === "trial.state" && event.data?.to === "PROVISIONING") since.set(event.trial_id, Number(event.ts));
  }
  return (trial) => (since.has(trial.trial_id) ? Math.max(0, Date.now() / 1000 - since.get(trial.trial_id)) : 0);
}

function trialDescriber(run, events) {
  const simulated = isSimulated(run);
  const runningFor = runningSince(events);
  return (trial) => {
    const kind = trialKind(trial);
    const seconds = Number(trial.duration_s || 0) || (kind === "running" ? runningFor(trial) : 0);
    return {
      result: kind === "queued" ? String(trial.state || "Pending") : KIND_LABEL[kind],
      duration: seconds ? fmtDuration(seconds) : "—",
      attempts: `${fmtNum(trial.attempts)} ${trial.attempts === 1 ? "attempt" : "attempts"}`,
      cost: `${fmtCost(trial.cost_usd, trial.cost_status, priceKnown(trial))}${simulated ? " simulated" : ""}`,
    };
  };
}

/* Blades grow once when a run's trials first arrive and ignite when one starts
 * or resolves. Re-renders during that second continue the same animation. */
function rotorMotion(runId, trials) {
  if (!trials.length || reducedMotion()) return { grow: null, ignite: new Map() };
  const now = performance.now();
  const motion = (state.motion[runId] ||= { grownAt: now, kinds: new Map(), lit: new Map() });
  for (const trial of trials) {
    const kind = trialKind(trial);
    const before = motion.kinds.get(trial.trial_id);
    if (before && before !== kind && kind !== "queued") motion.lit.set(trial.trial_id, now);
    motion.kinds.set(trial.trial_id, kind);
  }
  const ignite = new Map();
  for (const [trialId, at] of motion.lit) if (now - at < 900) ignite.set(trialId, now - at);
  return { grow: now - motion.grownAt < 900 ? now - motion.grownAt : null, ignite };
}

function trialRotor(run, trials, events) {
  return rotor(trials, { describe: trialDescriber(run, events), runningFor: runningSince(events), ...rotorMotion(run.run_id, trials) });
}

function alertBar(message, action = "") {
  return `<div class="alertbar" role="alert"><span class="mark" aria-hidden="true">!</span><span class="text">${esc(message)}</span>${action}</div>`;
}

const evidenceFact = (run) => run.bundle?.verified ? '<span data-run-verified>Verified</span>' : run.bundle ? '<span class="unverified">Verification failed</span>' : "Pending";

const benchmarkName = (run) => run.benchmark?.benchmark_id?.replace(/^bmk_/, "").replaceAll("_", " ") || "Benchmark";

const modelNames = (run) => (run.models || []).map((model) => model.model_id).join(", ") || "Model pending";

function spendFact(run) {
  const totals = run.totals || {};
  const status = totals.model_spend_status ?? totals.cost_status;
  const value = fmtCost(totals.model_spend_usd ?? totals.cost_usd, status, !totals.unknown_price_calls);
  const cap = totals.budget?.max_usd ?? run.spec?.budget?.max_usd;
  const known = costStatusOf(status, !totals.unknown_price_calls) !== "UNKNOWN";
  const ledger = run.budget_ledger;
  const reserved = Number(ledger?.in_flight?.usd || 0) + Number(ledger?.uncertain?.usd || 0);
  const notes = [isSimulated(run) ? "Simulated" : "", cap != null ? `cap ${fmtMoney(cap)}` : ""].filter(Boolean).join(" · ");
  return `${esc(value)}${notes ? `<small>${esc(notes)}</small>` : ""}${known && cap > 0 ? meter({ observed: Number(totals.model_spend_usd ?? totals.cost_usd ?? 0), reserved, cap: Number(cap), format: (v) => fmtMoney(v) }) : ""}`;
}

/* Observed against reserved, for each cap the run actually has. */
function budgetChart(run) {
  const totals = run.totals || {};
  const budget = totals.budget || {};
  const ledger = run.budget_ledger || {};
  const held = (key) => Number(ledger.in_flight?.[key] || 0) + Number(ledger.uncertain?.[key] || 0);
  const bars = [
    meter({ label: "Prompt tokens", observed: Number(totals.prompt_tokens || 0), reserved: held("prompt_tokens"), cap: Number(budget.max_prompt_tokens || 0), format: fmtNum }),
    meter({ label: "Completion tokens", observed: Number(totals.completion_tokens || 0), reserved: held("completion_tokens"), cap: Number(budget.max_completion_tokens || 0), format: fmtNum }),
  ].join("");
  return bars ? `<section class="budget-chart" aria-labelledby="budget-title"><h2 id="budget-title">Token budget</h2><div class="mt-12">${bars}</div></section>` : "";
}

/* The newest runs that measured the same benchmark version. */
function comparableRuns(runs) {
  const groups = new Map();
  for (const run of [...runs].sort((a, b) => Number(b.created_at) - Number(a.created_at))) {
    if (run.status !== "COMPLETED" || !run.totals?.scored || !run.benchmark) continue;
    const key = `${run.benchmark.benchmark_id}@${run.benchmark.version}`;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(run);
  }
  const [key, items] = [...groups].find(([, list]) => list.length >= 3) || [];
  return key ? { label: key.replace(/^bmk_/, ""), runs: items.slice(0, 12).reverse() } : null;
}

function statusStrip(health, active) {
  const slots = state.system.capacity?.recommendation?.concurrency;
  const items = [
    ["Worker", health?.worker?.running ? "Running" : "Stopped"],
    ["Runtime", `${health?.runtime || "Unavailable"}${health?.isolated ? " · isolated" : ""}`],
    ["Suggested slots", slots == null ? "—" : fmtNum(slots)],
    ["Active runs", fmtNum(active)],
  ];
  return `<dl class="status-strip" aria-label="Workspace status">${items.map(([label, value]) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>`;
}

function restoreBladeFocus(trialId) {
  if (!trialId) return;
  const blades = $$("#app [data-blade]");
  const next = blades.find((blade) => blade.dataset.blade === trialId);
  if (!next) return;
  blades.forEach((blade) => blade.setAttribute("tabindex", blade === next ? "0" : "-1"));
  next.focus({ preventScroll: true });
}

function runAlert(run, issues) {
  if (run.bundle && !run.bundle.verified) return alertBar(`Evidence verification failed: ${(run.bundle.errors || []).join("; ")}`);
  if (run.budget_ledger?.blocked_reason) return alertBar(run.budget_ledger.blocked_reason);
  if (issues.guardianProposal) return alertBar("A repair proposal is waiting for your review.");
  if (run.status === "PAUSED") return alertBar("Run paused. No new trials start until you resume it.");
  if (run.status === "FAILED") return alertBar("Run failed. Check the timeline and the excluded trials.");
  return "";
}

/* ------------------------------------------------------------------ */
/* home                                            */
/* ------------------------------------------------------------------ */
const RUN_ACTIVE = new Set(["RUNNING", "QUEUED", "PAUSED"]);
const RUN_ENDED = new Set(["COMPLETED", "FAILED", "CANCELLED"]);

function latestEventText(events, status = "") {
  const quiet = new Set(["sandbox.log", "budget.update", "lease.acquired", "lease.released", "lease.expired", "checkpoint.created", "checkpoint.accepted", "evidence.manifest"]);
  const list = events || [];
  const newest = [...list].reverse().find((item) => !quiet.has(item.kind))
    || [...list].reverse().find((item) => item.kind !== "sandbox.log");
  // A run that already ended reports the ending, not the teardown that trails
  // it: sandbox.destroyed / lease.released / checkpoint.accepted are appended
  // after run.finished, so the headline would otherwise read as in-flight on a
  // COMPLETED run.
  const ended = RUN_ENDED.has(status) ? [...list].reverse().find((item) => item.kind === "run.finished") : null;
  const event = ended || newest;
  if (!event) return "No events recorded yet.";
  const parts = [];
  if (event.trial_id) parts.push(short(event.trial_id, 12));
  parts.push(human(event.kind));
  const data = event.data || {};
  if (data.to) parts.push(`→ ${human(data.to)}`);
  else if (data.status) parts.push(`→ ${human(data.status)}`);
  else if (data.verdict) parts.push(`→ ${human(data.verdict)}`);
  else if (data.message) parts.push(`· ${String(data.message).slice(0, 120)}`);
  else if (data.reason) parts.push(`· ${String(data.reason).slice(0, 120)}`);
  else if (data.type) parts.push(`· ${data.type}`);
  return parts.join(" ");
}

function stageScore(run) {
  const counts = run.totals || {};
  const scored = Number(counts.scored || 0);
  const excluded = Number(counts.excluded || 0);
  const note = [
    scored ? `${Math.round(100 * (counts.passed || 0) / scored)}% pass rate` : "",
    excluded ? `${fmtNum(excluded)} excluded, not scored` : "",
  ].filter(Boolean).join(" · ");
  return `<div class="stage-score"><strong class="${scored ? "" : "is-empty"}">${fmtNum(counts.passed ?? 0)}<span>/${fmtNum(scored)}</span></strong><div>${scored ? "scored trials passed" : "No scored trials yet"}</div>${note ? `<small>${note}</small>` : ""}</div>`;
}

/* The records behind the overview's rotor and headline. */
async function loadFocusRecords(focus) {
  if (!focus) return { trials: [], events: [] };
  const id = encodeURIComponent(focus.run_id);
  const [trials, events] = await Promise.all([
    api(`/runs/${id}/trials?limit=2000`).catch(() => ({ items: [] })),
    // Newest events, not the first window: the headline reports the ending.
    api(`/runs/${id}/events?limit=40&tail=1`).catch(() => ({ items: [] })),
  ]);
  return { trials: trials.items || [], events: events.items || [] };
}

async function renderHome() {
  const gen = state.generation;
  const [runsData, health] = await Promise.all([
    api("/runs?limit=20"), loadHealth(), loadSystemSnapshot(),
  ]);
  if (!isCurrent(gen)) return;
  const active = runsData.items.filter((run) => RUN_ACTIVE.has(run.status));
  const recent = runsData.items.filter((run) => !RUN_ACTIVE.has(run.status));
  const focus = active[0] || recent[0];
  const { trials: focusTrials, events: focusEvents } = await loadFocusRecords(focus);
  const app = pageHost(gen);
  if (!app) return;
  state.runs = runsData.items;
  const systemOpen = app.querySelector(".workspace-system")?.open ?? !health;
  const focused = document.activeElement?.dataset?.blade;
  const trend = comparableRuns(state.runs);
  const workerStopped = health && !health.worker?.running && active.length;
  const alert = !health ? alertBar("The Benchy API is offline. Start it with `benchy up`.")
    : workerStopped ? alertBar(`The worker is stopped. ${active.length} run(s) are waiting.`)
    : focus?.bundle && !focus.bundle.verified ? alertBar("The latest run's evidence failed verification.", `<a class="btn btn-small" href="#/runs/${encodeURIComponent(focus.run_id)}/evidence">Open evidence</a>`)
    : "";

  app.innerHTML = focus ? `
    <header class="stage-heading overview-heading">
      <h1 id="workspace-title">${active.length ? "Live run" : "Latest run"}</h1>
      <p class="stage-subheading">${esc(focus.harness?.name || "Evaluation")}<span aria-hidden="true">·</span>${esc(benchmarkName(focus))}<span aria-hidden="true">·</span>${esc(modelNames(focus))}<span aria-hidden="true">·</span>${badge(focus.status)}</p>
    </header>
    <section class="instrument-stage overview-stage" aria-labelledby="workspace-title">
      <div class="stage-primary">
        ${stageScore(focus)}
        <a class="btn btn-primary stage-action" href="#/runs/${encodeURIComponent(focus.run_id)}">${active.length ? "Watch run" : "Inspect run"}</a>
      </div>
      <div class="stage-figure">${trialRotor(focus, focusTrials, focusEvents)}</div>
      <dl class="run-snapshot" aria-label="Run facts">
        <div><dt>Evidence</dt><dd>${evidenceFact(focus)}</dd></div>
        <div><dt>Excluded</dt><dd>${fmtNum(focus.totals?.excluded ?? 0)}</dd></div>
        <div class="span-2"><dt>Model spend</dt><dd>${spendFact(focus)}</dd></div>
        <div><dt>Elapsed</dt><dd>${fmtSpan(runClockValues(focus, focusTrials).elapsed)}</dd></div>
        <div><dt>Finished</dt><dd>${fmtNum(runClockValues(focus, focusTrials).done)}<small>of ${fmtNum(focusTrials.length)} trials</small></dd></div>
      </dl>
    </section>
    ${RUN_ACTIVE.has(focus.status) ? `<div class="now-line live mt-8"><i aria-hidden="true"></i><span>${esc(latestEventText(focusEvents, focus.status))}</span></div>` : ""}
    <div class="workspace-layout">
      <section aria-labelledby="workspace-runs-title">
        <div class="workspace-section-head">
          <h2 id="workspace-runs-title">Recent runs</h2>
          <div class="flex center wrap gap-12"><button class="btn btn-small btn-ghost" id="home-demo">Run fixture demo</button><a class="link small" href="#/runs">All runs</a></div>
        </div>
        ${runListHeader()}${[...active, ...recent].slice(0, 8).map(runRow).join("")}
      </section>
    </div>
    ${trend ? `<div class="workspace-layout">${scoreTrend(trend.runs, trend.label, (run) => relTime(run.created_at))}</div>` : ""}
    ${statusStrip(health, active.length)}
      <details class="workspace-system" ${systemOpen ? "open" : ""}>
        <summary>System health</summary>
        <div id="system-panel">${renderSystemPanel()}</div>
      </details>
    ${alert}
  ` : `
    <section class="first-run" aria-labelledby="workspace-title">
      <div>
        <h1 id="workspace-title">No runs yet</h1>
        <p>Pick a repository, tasks and a model. Benchy runs each trial locally and keeps the evidence. Each trial becomes a blade on this dial.</p>
        <div class="flex wrap gap-12 mt-24"><a class="btn btn-primary" href="#/setup">Choose a repository</a><button class="btn btn-ghost" id="home-demo">Run fixture demo</button></div>
      </div>
      ${ghostRotor()}
    </section>
    ${statusStrip(health, 0)}
    <details class="workspace-system mt-16" ${systemOpen ? "open" : ""}>
      <summary>System health</summary>
      <div id="system-panel">${renderSystemPanel()}</div>
    </details>
    ${alert}
  `;
  if (focus) bindRotor($(".overview-stage"), { trials: focusTrials, describe: trialDescriber(focus, focusEvents), onOpen: (trialId) => openTrialDrawer(focus.run_id, trialId) });
  restoreBladeFocus(focused);
  $("#home-demo")?.addEventListener("click", runDemo);
  bindSystemPanel();
}

function systemCheckRows(health) {
  if (!health || typeof health !== "object") return [];
  const raw = health.checks || health.components || [];
  const rows = [];
  if (Array.isArray(raw)) {
    raw.forEach((item, index) => {
      if (!item || typeof item !== "object") return;
      rows.push({
        id: item.id || item.name || item.component || `check-${index + 1}`,
        name: item.id || item.name || item.component || `check ${index + 1}`,
        status: item.status || item.state || "unknown",
        detail: item.detail || item.message || "",
        data: item.data || {},
      });
    });
  } else if (raw && typeof raw === "object") {
    Object.entries(raw).forEach(([name, value]) => {
      rows.push({
        id: name,
        name,
        status: typeof value === "string" ? value : (value?.status || value?.state || "unknown"),
        detail: typeof value === "object" ? (value?.detail || value?.message || "") : "",
        data: typeof value === "object" ? (value?.data || value || {}) : {},
      });
    });
  }
  return rows;
}

function systemCheck(id) {
  return systemCheckRows(state.system.health).find((row) => row.id === id) || null;
}

function checkTone(status) {
  const value = String(status || "").toLowerCase();
  if (["pass", "ok", "healthy", "running"].includes(value)) return "ok";
  if (["fail", "failed", "error", "critical", "broken", "stopped"].includes(value)) return "bad";
  if (["warn", "warning", "unknown"].includes(value)) return "warn";
  return "";
}

function systemIssueItems(issues) {
  if (!issues) return [];
  const raw = Array.isArray(issues) ? issues : (issues.items || issues.issues || []);
  return Array.isArray(raw) ? raw.filter((item) => item && typeof item === "object") : [];
}

function systemIssueCounts() {
  const counts = state.system.issues?.counts || {};
  const items = systemIssueItems(state.system.issues);
  return {
    critical: Number(counts.critical || items.filter((item) => item.severity === "critical").length || 0),
    warning: Number(counts.warning || items.filter((item) => item.severity === "warning").length || 0),
    info: Number(counts.info || items.filter((item) => item.severity === "info").length || 0),
    total: Number(counts.total || items.length || 0),
  };
}

function issueHref(issue) {
  if (issue?.run_id && issue?.trial_id) return `#/runs/${encodeURIComponent(issue.run_id)}/trials/${encodeURIComponent(issue.trial_id)}`;
  if (issue?.run_id) return `#/runs/${encodeURIComponent(issue.run_id)}`;
  if (issue?.benchmark_version_id) return "#/benchmarks";
  return "";
}

function issueRow(issue) {
  const href = issueHref(issue);
  const title = esc(issue.title || issue.message || issue.code || issue.kind || "Issue reported");
  const detail = issue.detail && issue.detail !== issue.title ? ` — ${esc(issue.detail)}` : "";
  const ask = issue?.run_id
    ? ` <button type="button" class="link tiny" data-ask-issue-run="${esc(issue.run_id)}" data-ask-issue-trial="${esc(issue.trial_id || "")}" data-ask-issue-task="${esc(issue.task_id || "")}" data-ask-issue-focus="${esc(`issue ${issue.code || issue.kind || "reported"}: ${issue.title || issue.detail || ""}`)}">Ask assistant</button>`
    : "";
  return `<div class="system-issue"><span class="badge ${esc(issue.severity || "info")}">${esc(issue.severity || "info")}</span><span>${href ? `<a class="link" href="${href}">${title}</a>` : title}${detail}${ask}</span></div>`;
}

function capacityApplyButton(rec) {
  const current = state.system.capacity?.worker?.max_workers;
  const target = Number(rec?.concurrency || 0);
  if (!target) return "";
  if (Number(current) === target) return `<span class="badge plain">worker matches recommendation</span>`;
  return `<button type="button" class="btn btn-small" data-apply-capacity="${target}">Apply ${target} concurrency</button>`;
}

async function applyCapacity(target) {
  const rec = state.system.capacity?.recommendation;
  const result = await modal({
    title: "Apply recommended concurrency",
    body: `<div>Set the worker concurrency to <strong>${fmtNum(target)}</strong>? This changes the worker setting only. It never rewrites a running plan, a saved plan, or an immutable run spec.</div>
      <div class="muted small mt-8">${esc(rec?.reason || "Capacity recommendation from the local system API.")}</div>`,
    confirm: "Apply concurrency",
  });
  if (!result) return;
  try {
    await api("/system/capacity:apply", {
      method: "POST",
      body: { max_workers: Number(target), confirm: true, reason: "apply dashboard capacity recommendation" },
      idempotencyKey: uid(),
    });
    toast(`Worker concurrency set to ${target}`, "ok");
    await Promise.all([loadHealth(), loadSystemSnapshot(true)]);
    if (state.route === "home") renderHome();
    else if (state.route === "run" || state.route === "trial") renderRunShell();
  } catch (err) {
    toast(err.message, "error", 7000);
  }
}

function bindSystemPanel() {
  $$("[data-system-refresh]").forEach((button) => button.addEventListener("click", async () => {
    button.disabled = true;
    await loadSystemSnapshot(true);
    if (state.route === "home") renderHome();
    else if (state.route === "run" || state.route === "trial") renderRunShell();
    else button.disabled = false;
  }));
  $$("[data-apply-capacity]").forEach((button) => button.addEventListener("click", () => applyCapacity(button.dataset.applyCapacity)));
  $$("[data-ask-issue-run]").forEach((button) => button.addEventListener("click", (event) => {
    event.preventDefault();
    askAssistant({
      runId: button.dataset.askIssueRun,
      trialId: button.dataset.askIssueTrial || "",
      taskId: button.dataset.askIssueTask || "",
      focus: button.dataset.askIssueFocus || "",
    });
  }));
  bindAskAssistant();
}

function renderSystemPanel() {
  const sys = state.system;
  const health = sys.health;
  const checks = systemCheckRows(health);
  const issues = systemIssueItems(sys.issues);
  const counts = systemIssueCounts();
  const cap = sys.capacity;
  const rec = cap?.recommendation;
  const status = health?.status || (sys.available ? "reported" : "not available");
  const summary = health?.summary || {};
  const failingChecks = checks.filter((row) => !["pass", "ok", "healthy"].includes(String(row.status).toLowerCase()));
  if (!sys.available) {
    return `<div class="card system-panel">
      <div class="flex between center gap-8"><div><div class="kicker">System health & issues</div><div class="card-title">Core signals only</div></div><div class="flex gap-6"><span class="badge plain">older server</span><button type="button" class="btn btn-small" data-system-refresh>Retry</button></div></div>
      <div class="notice info mt-12"><div>The system observation API is not available on this server. The dashboard falls back to <code class="code">/api/v1/health</code> and run-level Guardian data.</div></div>
      <div class="small mt-12">
        <div class="flex between gap-8"><span class="muted">API</span><span class="mono">${state.health ? "online" : "offline"}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">Worker</span><span class="mono">${state.health?.worker?.running ? "running" : "stopped"}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">Runtime</span><span class="mono">${esc(state.health?.runtime || "unknown")}${state.health?.isolated ? " · isolated" : ""}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">Run issues</span><span class="mono">Open a run for Guardian and exclusion detail</span></div>
      </div>
    </div>`;
  }
  return `<div class="card system-panel">
    <div class="flex between center gap-8"><div><div class="kicker">System health & issues</div><div class="card-title">${health?.ok ? "System healthy" : failingChecks.length ? "Needs attention" : "Issues reported"}</div></div><div class="flex gap-6 wrap">${badge(status)}<button type="button" class="btn btn-small" data-system-refresh>Refresh</button></div></div>
    ${health ? `<div class="system-summary mt-8"><span class="mono tiny">${Number(summary.pass || 0)} pass</span><span class="mono tiny">${Number(summary.warn || 0)} warn</span><span class="mono tiny">${Number(summary.fail || 0)} fail</span><span class="mono tiny muted">${esc(health.version ? "v" + health.version : "")}</span></div>` : ""}
    ${failingChecks.length ? `<div class="system-checks mt-10">${failingChecks.slice(0, 4).map((row) => `<div class="system-check"><span class="status-dot ${checkTone(row.status)}"></span><span class="name">${esc(row.name)} <span class="muted">· ${esc(row.detail || row.status)}</span></span><span class="mono tiny">${esc(row.status)}</span></div>`).join("")}</div>` : ""}
    <details class="system-checks-wrap mt-8"><summary class="muted small">All health checks · ${checks.length}</summary><div class="system-checks mt-8">${checks.map((row) => `<div class="system-check"><span class="status-dot ${checkTone(row.status)}"></span><span class="name">${esc(row.name)}</span><span class="mono tiny">${esc(row.status)}</span></div>`).join("")}</div></details>
    <div class="kicker mt-12">Capacity</div>
    ${rec ? `<div class="system-capacity mt-8">
      <div class="flex between center gap-8 wrap"><span><strong class="mono">${fmtNum(rec.concurrency)}</strong> <span class="muted small">concurrent trial(s)</span></span>${capacityApplyButton(rec)}</div>
      <div class="muted tiny mt-4">${esc(rec.reason || "")}</div>
      <div class="mono tiny mt-4">capped by ${esc(rec.capped_by || "unknown")} · worker ${fmtNum(cap.worker?.max_workers ?? "?")} · ${fmtNum(cap.active?.trials || 0)} active trial(s)</div>
      <div class="muted tiny mt-4">Advisory only. Applying changes the worker setting; it never rewrites a run.</div>
    </div>` : `<div class="muted small mt-8">Capacity endpoint unavailable; using the core health signal.</div>`}
    <div class="flex between center gap-8 mt-12"><div class="kicker">Issues · ${fmtNum(counts.total)}</div><span class="mono tiny">${fmtNum(counts.critical)} critical · ${fmtNum(counts.warning)} warning · ${fmtNum(counts.info)} info</span></div>
    ${!sys.issues ? `<div class="notice warn mt-8"><div>The issue feed is unavailable on this server; health checks above are still live.</div></div>` : issues.length ? `<div class="system-issues mt-8">${issues.slice(0, 6).map(issueRow).join("")}</div>` : `<div class="muted small mt-8">No open system issues reported.</div>`}
    ${sys.issues?.truncated ? `<div class="muted tiny mt-8">Showing ${fmtNum(sys.issues.returned || issues.length)} of ${fmtNum(counts.total)} issues.</div>` : ""}
  </div>`;
}

function runRow(run) {
  const totals = run.totals || {};
  const bench = run.benchmark ? `${run.benchmark.benchmark_id.replace("bmk_", "")} @${run.benchmark.version}` : "—";
  const harness = run.harness ? run.harness.name : "—";
  const known = !(run.totals?.unknown_price_calls ?? run.summary?.cost?.unknown_price_calls);
  return `<a class="run-row" href="#/runs/${encodeURIComponent(run.run_id)}">
    <div class="what"><div class="name">${esc(harness)}</div><div class="meta" title="${esc(`${bench} · ${run.run_id}`)}">${esc(bench)} · ${relTime(run.created_at)} · ${esc(run.run_id)}</div></div>
    <div class="run-row-strip">${verdictStrip(totals)}</div>
    <div class="score run-row-result">${totals.passed ?? 0}<span class="den">/${totals.scored ?? 0}</span> passed${totals.excluded ? ` · ${fmtNum(totals.excluded)} excluded` : ""}</div>
    <div class="score run-row-cost">${fmtCost(totals.model_spend_usd ?? totals.cost_usd, totals.model_spend_status ?? totals.cost_status, known)}${isSimulated(run) ? "<small>Simulated</small>" : ""}</div>
    <div class="right">${badge(run.status)}</div>
  </a>`;
}

function runListHeader() {
  return `<div class="run-row run-list-labels" aria-hidden="true"><span>Run</span><span>Trials</span><span>Score</span><span>Model spend</span><span class="right">Status</span></div>`;
}

async function runDemo() {
  if (state.wizard.busy) return;
  state.wizard.busy = true;
  try {
    toast("Onboarding the fixture harness, then starting the 2-task demo…");
    await route();
    const run = await api("/demo/run", { method: "POST", body: { inject_oom: true }, idempotencyKey: uid() });
    toast("Demo run started", "ok");
    navigate(`runs/${run.run_id}`);
  } catch (err) {
    toast(err.message, "error", 7000);
  } finally {
    state.wizard.busy = false;
  }
}

/* ------------------------------------------------------------------ */
/* runs list                                                          */
/* ------------------------------------------------------------------ */
async function renderRuns() {
  const gen = state.generation;
  const status = state.filter === "all" ? "" : state.filter.toUpperCase();
  const data = await api(`/runs?limit=100${status ? `&status=${encodeURIComponent(status)}` : ""}`);
  const app = pageHost(gen);
  if (!app) return;
  state.runs = data.items;
  app.innerHTML = `
    <div class="page-head">
      <div><h1>Runs</h1></div>
      <div class="flex gap-8 wrap"><a class="btn" href="#/compare">Compare runs</a><a class="btn" href="#/new-run">Advanced builder</a></div>
    </div>
    <div class="filters mb-16">
      ${["all", "running", "completed", "failed", "paused", "queued"].map((s) => `<button class="chip ${state.filter === s ? "active" : ""}" data-filter="${s}">${s === "all" ? "All" : s[0].toUpperCase() + s.slice(1)}</button>`).join("")}
    </div>
    ${state.runs.length ? `<div class="panel flush"><div class="run-list">${runListHeader()}${state.runs.map(runRow).join("")}</div></div>` : `
      <div class="empty"><div class="icon">◎</div><h3>No runs${status ? " with this status" : ""}</h3><p>Start from the guided wizard, or use the deterministic fixture demo to see recovery and evidence.</p><div class="flex gap-8 wrap" style="justify-content:center"><a class="btn btn-primary" href="#/setup">Start evaluation</a><button class="btn" id="demo-btn">Run fixture demo</button><a class="btn" href="#/new-run">Advanced builder</a></div></div>`}
  `;
  $$("[data-filter]").forEach((b) => b.addEventListener("click", () => { state.filter = b.dataset.filter; renderRuns(); }));
  $("#demo-btn")?.addEventListener("click", runDemo);
}

/* ------------------------------------------------------------------ */
/* run console                                                        */
/* ------------------------------------------------------------------ */
async function renderRun(runId, openTrialId = null) {
  const gen = state.generation;
  const [run, trialsData, eventsData, artifacts] = await Promise.all([
    api(`/runs/${encodeURIComponent(runId)}`),
    api(`/runs/${encodeURIComponent(runId)}/trials?limit=2000`),
    api(`/runs/${encodeURIComponent(runId)}/events?limit=2000`),
    api(`/runs/${encodeURIComponent(runId)}/evidence`).catch(() => ({ artifacts: [] })),
    loadSystemSnapshot().catch(() => state.system),
  ]);
  if (!pageHost(gen)) return;
  if (state.run?.run_id !== runId) {
    state.selectedTrial = null;
    state.filter = "all";
  }
  state.run = run; state.trials = trialsData.items; state.events = eventsData.items;
  state.eventsTruncated = Number(eventsData.last_seq || 0) > Number(eventsData.items.at(-1)?.seq || 0);
  state.finalizePolls = 0;
  state.lastSeq = eventsData.items.length ? eventsData.items[eventsData.items.length - 1].seq : 0;
  state.artifacts = artifacts.artifacts || [];
  state.selectedTrial = openTrialId || state.selectedTrial || (state.trials.find((t) => t.state === "RUNNING") || state.trials[0])?.trial_id || null;
  state.liveLog = buildLogText(runId, state.selectedTrial);
  renderRunShell(gen);
  connectStream(runId);
  if (openTrialId) openTrialDrawer(runId, openTrialId);
}

function runClockValues(run, trials = state.trials) {
  const counts = run.trial_counts || {};
  const total = trials.length || run.plan?.trials || 0;
  const done = (counts.VERDICT || 0) + (counts.DEAD || 0);
  const started = Number(run.started_at || run.created_at || 0);
  const finished = Number(run.finished_at || 0);
  const elapsed = started ? Math.max(0, (finished || Date.now() / 1000) - started) : 0;
  const eta = run.status === "RUNNING" && done > 0 && total > done ? elapsed * (total - done) / done : null;
  return { total, done, elapsed, eta, pct: total ? Math.round(100 * done / total) : 0 };
}

function fmtSpan(seconds) {
  const value = Number(seconds || 0);
  if (value < 1) return value > 0 ? `${value.toFixed(1)}s` : "0s";
  return fmtDuration(value);
}

function runStatusSentence(run) {
  return {
    DRAFT: "Draft run — not started.",
    PLANNED: "Plan frozen — waiting for start.",
    QUEUED: "Queued for the worker. No container is running yet.",
    RUNNING: "The worker is executing trials. Live events stream below.",
    PAUSED: "Paused — no new trials are being claimed.",
    COMPLETED: "Run completed. Evidence and report are available below.",
    FAILED: "Run failed. Inspect the timeline and Guardian issues.",
    CANCELLED: "Run cancelled. Non-terminal trials are excluded with reasons.",
  }[run.status] || `Run status: ${human(run.status)}.`;
}

function runIssueSummary(run) {
  const totals = run.totals || {};
  const summary = run.summary || {};
  const recovery = { ...(run.recovery || {}), ...(summary.recovery || {}) };
  const guardian = recovery.guardian_signals || recovery.guardian || [];
  const guardianProposal = run.recovery?.guardian_proposal || summary.recovery?.guardian_proposal || null;
  const retries = Number(recovery.retries ?? state.trials.reduce((n, t) => n + Math.max(0, Number(t.attempts || 0) - 1), 0));
  const unstable = Number(summary.integrity?.verifier_unstable_trials ?? state.trials.filter((t) => t.failure_class === "VERIFIER_UNSTABLE").length);
  const unknown = Number(totals.unknown_price_calls ?? summary.cost?.unknown_price_calls ?? state.trials.reduce((n, t) => n + Number(t.verification?.gateway?.unknown_price_calls || 0), 0));
  const missingEvidence = Number((summary.integrity?.missing_evidence_trials || []).length);
  const excluded = Number(totals.excluded || 0);
  const guardianCodes = new Set(guardian.map((signal) => signal.code));
  const issues = [];
  if (excluded) issues.push(["warn", `${excluded} trial(s) excluded — every exclusion has a reason and evidence.`]);
  if (retries) issues.push(["info", `${retries} retr${retries === 1 ? "y" : "ies"} recorded. Bounded and disclosed.`]);
  if (unstable) issues.push(["warn", `${unstable} verifier-unstable trial(s) excluded from the denominator.`]);
  if (unknown && !guardianCodes.has("UNKNOWN_PRICE")) issues.push(["warn", `${unknown} model call(s) have no known price. Cost is unknown, never $0.00 known.`]);
  if (run.bundle && !run.bundle.verified) issues.push(["danger", `Evidence bundle verification failed: ${(run.bundle.errors || []).join("; ")}`]);
  if (missingEvidence) issues.push(["warn", `${missingEvidence} terminal trial(s) have no evidence reference.`]);
  const guardianMessages = guardian.map((signal) => ({
    level: signal.level || "info",
    text: `${human(signal.code || "guardian")}${signal.task_id ? ` · ${signal.task_id}` : ""}${signal.trial_id ? ` · ${short(signal.trial_id, 14)}` : ""} — ${signal.detail || ""}`,
  }));
  if (guardianProposal) guardianMessages.push({ level: "info", text: `Guardian proposal: ${guardianProposal.summary || guardianProposal.kind || guardianProposal.proposal_id || "review required"}` });
  return { issues, guardianMessages, retries, unstable, unknown, excluded, guardianProposal };
}

function runSystemObservations(run) {
  const sys = state.system;
  const health = sys.health;
  const checks = systemCheckRows(health).filter((row) => ["api", "worker", "runtime", "docker", "capacity", "models", "benchmarks"].includes(row.id));
  const allIssues = systemIssueItems(sys.issues);
  const benchmarkIds = new Set(
    [...(run.benchmarks || []).map((item) => item.benchmark_version_id), run.benchmark?.benchmark_version_id]
      .filter(Boolean)
  );
  const issues = allIssues.filter((issue) => {
    if (issue.run_id === run.run_id) return true;
    if (!issue.run_id && ["worker", "docker", "capacity"].includes(issue.kind) && ["critical", "warning"].includes(issue.severity)) return true;
    if (issue.kind === "benchmark" && issue.benchmark_version_id && benchmarkIds.has(issue.benchmark_version_id)) return true;
    return false;
  });
  const counts = {
    critical: issues.filter((issue) => issue.severity === "critical").length,
    warning: issues.filter((issue) => issue.severity === "warning").length,
    info: issues.filter((issue) => issue.severity === "info").length,
  };
  return {
    available: sys.available,
    issuesAvailable: !!sys.issues,
    health,
    ok: health?.ok,
    status: health?.status || "reported",
    summary: health?.summary || {},
    checks: checks.filter((row) => !["api", "models", "benchmarks"].includes(row.id) || !["pass", "ok", "healthy"].includes(String(row.status).toLowerCase())).slice(0, 6),
    issues,
    counts,
  };
}

function renderRunShell(gen = state.generation) {
  const run = state.run;
  const app = pageHost(gen);
  if (!run || !app) return;
  const totals = run.totals || {};
  const clock = runClockValues(run);
  const active = RUN_ACTIVE.has(run.status);
  const ended = RUN_ENDED.has(run.status);
  const latest = active ? latestEventText(state.events, run.status) : "";
  const issues = runIssueSummary(run);
  const system = runSystemObservations(run);
  const important = issues.issues.filter(([tone]) => tone !== "info");
  const diagnosticOpen = app.querySelector(".run-diagnostics")?.open ?? false;
  const focused = document.activeElement?.dataset?.blade;
  const currentTab = state.tab;
  const showStage = currentTab === "overview";
  const tabs = [
    ["overview", "Summary"], ["trials", "Trials"], ["evidence", "Evidence"],
    ["report", "Report"], ["timeline", "Timeline"], ["terminal", "Terminal"],
    ["checkpoints", "Checkpoints"], ["assistant", "Assistant"],
  ];
  app.innerHTML = `
    <div class="run-toolbar">
      <nav aria-label="Breadcrumb" class="run-breadcrumb"><a href="#/runs">All runs</a><span aria-hidden="true">/</span><button type="button" class="run-id" aria-label="Copy run ID">${esc(run.run_id)}</button></nav>
      <div class="run-actions">
        ${run.status === "RUNNING" || run.status === "QUEUED" ? `<button class="btn btn-small" data-run-act="pause">Pause</button>` : ""}
        ${run.status === "PAUSED" ? `<button class="btn btn-small btn-primary" data-run-act="resume">Resume</button>` : ""}
        ${active ? `<button class="btn btn-small btn-danger" data-run-act="cancel">Cancel run</button>` : ""}
        ${ended && run.bundle ? `<button class="btn btn-small" data-run-act="verify">Verify evidence</button>` : ""}
        ${issues.guardianProposal ? `<button class="btn btn-small btn-primary" data-run-act="repair">Review repair</button>` : ""}
      </div>
    </div>
    <header class="stage-heading run-heading">
      <h1 id="run-heading">${esc(run.harness?.name || "Evaluation run")}</h1>
      <p class="stage-subheading">${esc(benchmarkName(run))}<span aria-hidden="true">·</span>${esc(modelNames(run))}<span aria-hidden="true">·</span>${badge(run.status)}</p>
    </header>

    <div class="tabs run-tabs" role="tablist" aria-label="Run views">
      ${tabs.map(([id, label]) => `<button type="button" role="tab" id="run-tab-${id}" aria-controls="run-panel" aria-selected="${currentTab === id}" tabindex="${currentTab === id ? 0 : -1}" class="${currentTab === id ? "active" : ""}" data-tab="${id}">${label}</button>`).join("")}
    </div>
    <section role="tabpanel" id="run-panel" aria-labelledby="run-tab-${esc(currentTab)}">
      ${showStage ? `<section class="instrument-stage run-stage" aria-label="Run outcome">
        <div class="stage-primary">
          ${stageScore(run)}
          ${ended ? "" : `<div class="stage-action muted">${clock.done} of ${clock.total || "?"} trials finished</div>`}
        </div>
        <div class="stage-figure">${trialRotor(run, state.trials, state.events)}</div>
        <dl class="run-snapshot" aria-label="Run facts">
          <div><dt>Evidence</dt><dd>${evidenceFact(run)}</dd></div>
          <div><dt>Excluded</dt><dd>${fmtNum(totals.excluded ?? 0)}${issues.unstable ? `<small>${fmtNum(issues.unstable)} verifier unstable</small>` : ""}</dd></div>
          <div class="span-2"><dt>Model spend</dt><dd>${spendFact(run)}</dd></div>
          <div><dt>Elapsed</dt><dd><span id="run-elapsed-value">${fmtSpan(clock.elapsed)}</span></dd></div>
          <div><dt>Retries</dt><dd>${fmtNum(issues.retries)}</dd></div>
          ${active ? `<div><dt>ETA</dt><dd><span id="run-eta-value">${clock.eta == null ? "—" : fmtSpan(clock.eta)}</span></dd></div>` : ""}
        </dl>
      </section>
      ${!ended ? `<div class="run-progress">
        <div class="now-line ${run.status === "RUNNING" ? "live" : ""}"><i aria-hidden="true"></i><span>${esc(runStatusSentence(run))}${latest && latest !== "No events recorded yet." ? ` Latest: ${esc(latest)}` : ""}</span></div>
        <div class="confidence mt-8"><div class="bar"><i style="width:${clock.pct}%"></i></div></div>
      </div>` : ""}` : ""}
      ${budgetReservations(run.budget_ledger)}
      ${(run.plan?.warnings || []).length ? `<details class="run-warning"><summary>Plan warnings (${run.plan.warnings.length})</summary><ul>${run.plan.warnings.map((warning) => `<li>${esc(warning)}</li>`).join("")}</ul></details>` : ""}
      <div id="run-tab"></div>
    </section>

    <details class="run-diagnostics" ${diagnosticOpen ? "open" : ""}>
      <summary>Guardian & issues <span class="muted">${important.length ? `${important.length} to review` : issues.retries ? "Recovery recorded" : ""}</span></summary>
      <div class="run-diagnostic-body">
        ${[...issues.issues.map(([level,text]) => ({level,text})), ...issues.guardianMessages]
          .map(({level,text}) => `<div class="issue-row ${esc(level)}"><span class="issue-dot"></span><span>${esc(text)}</span></div>`).join("")}
        ${system.available && !system.ok ? `<div class="system-checks">${system.checks.filter((row) => checkTone(row.status) !== "ok").map((row) => `<div class="system-check"><span class="status-dot ${checkTone(row.status)}"></span><span class="name">${esc(row.detail || row.name)}</span><span>${esc(row.status)}</span></div>`).join("")}</div>` : ""}
        ${system.available ? "" : '<div class="muted small">This server does not expose system health. The Guardian and exclusion records above still apply.</div>'}
        ${system.issues.map(issueRow).join("")}
        <div class="flex gap-8 wrap"><button class="btn btn-small" data-ask-assistant>Ask assistant</button><button type="button" class="btn btn-small" data-system-refresh>Refresh checks</button></div>
      </div>
    </details>
    ${runAlert(run, issues)}
  `;

  const tabButtons = $$(".run-tabs [data-tab]", app);
  const selectTab = (button) => {
    state.tab = button.dataset.tab;
    if (state.route === "run") history.replaceState(null, "", `#/runs/${encodeURIComponent(run.run_id)}/${state.tab}`);
    renderRunShell();
    $(`#run-tab-${state.tab}`, app)?.focus({ preventScroll: true });
  };
  tabButtons.forEach((button, index) => {
    button.addEventListener("click", () => selectTab(button));
    button.addEventListener("keydown", (event) => {
      const last = tabButtons.length - 1;
      const target = { ArrowLeft: index ? index - 1 : last, ArrowRight: index === last ? 0 : index + 1, Home: 0, End: last }[event.key];
      if (target == null) return;
      event.preventDefault();
      selectTab(tabButtons[target]);
    });
  });
  $$(".run-toolbar [data-run-act]", app).forEach((button) => button.addEventListener("click", () => runAction(button.dataset.runAct)));
  $(".run-id", app)?.addEventListener("click", () => copy(run.run_id));
  if (showStage) bindRotor($(".run-stage", app), { trials: state.trials, describe: trialDescriber(run, state.events), onOpen: (trialId) => openTrialDrawer(run.run_id, trialId) });
  restoreBladeFocus(focused);
  bindAskAssistant();
  if (active) startRunClock();
  else stopRunClock();
  bindSystemPanel();
  renderRunTab();
}

function startRunClock() {
  stopRunClock();
  state.runClockTimer = setInterval(() => {
    if (!state.run || !["run", "trial"].includes(state.route)) return;
    const clock = runClockValues(state.run);
    const elapsed = $("#run-elapsed-value");
    const eta = $("#run-eta-value");
    if (elapsed) elapsed.textContent = fmtSpan(clock.elapsed);
    if (eta) eta.textContent = clock.eta == null ? "—" : fmtSpan(clock.eta);
  }, 5000);
}

function stopRunClock() {
  clearInterval(state.runClockTimer);
  state.runClockTimer = null;
}

function budgetReservations(ledger) {
  if (!ledger) return "";
  const lines = [["In flight", ledger.in_flight], ["Missing usage", ledger.uncertain]]
    .filter(([, group]) => group?.requests)
    .map(([label, group]) => `<div><strong>${label}</strong> · ${fmtNum(group.requests)} requests · ${fmtNum(group.prompt_tokens + group.completion_tokens)} reserved tokens${group.usd == null ? " · price unknown" : ` · ${fmtMoney(group.usd)} reserved`}</div>`);
  if (!lines.length && !ledger.blocked_reason) return "";
  return `<div class="notice ${ledger.blocked_reason ? "warn" : "info"} mt-12"><div>${lines.join("")}${ledger.blocked_reason ? `<strong>${esc(ledger.blocked_reason)}</strong>` : ""}</div></div>`;
}

function renderRunTab() {
  const host = $("#run-tab");
  if (!host) return;
  if (state.tab === "overview") host.innerHTML = viewOverview();
  else if (state.tab === "trials") host.innerHTML = viewTrialsTable();
  else if (state.tab === "timeline") host.innerHTML = viewTimeline(1000);
  else if (state.tab === "terminal") host.innerHTML = viewTerminalLarge();
  else if (state.tab === "evidence") host.innerHTML = viewEvidence();
  else if (state.tab === "checkpoints") { host.innerHTML = viewCheckpoints(); loadRunCheckpoints(host); return; }
  else if (state.tab === "assistant") { host.innerHTML = viewAssistantIncidents(); loadRunIncidents(host); bindAskAssistant(host); return; }
  else if (state.tab === "report") { host.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading report</div>`; loadReport(host); return; }
  bindRunTab();
}

function viewOverview() {
  const run = state.run;
  const tries = runIssueSummary(run).retries;
  const recovery = run.summary?.recovery?.actions || run.recovery?.actions || [];
  return `<div class="run-layout">
    <section aria-labelledby="trial-results-title">
      ${viewTrialsTable(true)}
    </section>
    <aside class="run-context" aria-label="Run context">
      <section aria-labelledby="run-inputs-title">
        <h2 id="run-inputs-title">Run inputs</h2>
        <dl>
          <div><dt>Benchmark version</dt><dd>${esc(run.benchmark?.version || "—")}</dd></div>
          <div><dt>Verification repeats</dt><dd>${fmtNum(run.spec?.verification?.repeats ?? 0)}</dd></div>
          <div><dt>Runtime</dt><dd>${esc(run.plan?.node_requirements?.runtime || "—")}</dd></div>
          <div><dt>Started</dt><dd>${dateTime(run.started_at || run.created_at)}</dd></div>
          <div><dt>Budget</dt><dd>${esc(fmtBudget(run.totals?.budget || run.spec?.budget))}</dd></div>
        </dl>
      </section>
      ${budgetChart(run)}
      ${tries ? `<section aria-labelledby="recovery-title">
        <h2 id="recovery-title">Recovery</h2>
        <p>${fmtNum(tries)} ${tries === 1 ? "trial retry" : "trial retries"} recorded.</p>
        ${recovery.slice(-2).map((action) => `<p class="muted small">${esc(action.reason || action.type)}</p>`).join("")}
        <button class="btn btn-small" data-tab-jump="timeline">Open timeline</button>
      </section>` : ""}
    </aside>
  </div>`;
}

function viewTrialsTable(overview = false) {
  const labels = [["all", "All"], ["running", "Running"], ["pass", "Passed"], ["fail", "Failed"], ["excluded", "Excluded"]];
  const matches = {
    all: () => true,
    running: (trial) => ["RUNNING", "PROVISIONING", "VERIFYING", "COLLECTING", "READY"].includes(trial.state),
    pass: (trial) => trial.verdict === "PASS" && !trial.excluded,
    fail: (trial) => trial.verdict === "FAIL" && !trial.excluded,
    excluded: (trial) => trial.excluded,
  };
  const selected = labels.some(([id]) => id === state.filter) ? state.filter : "all";
  const trials = state.trials.filter(matches[selected]);
  const visible = overview ? trials.slice(0, 8) : trials;
  return `
    ${overview ? "" : durationChart(trials, trialDescriber(state.run, state.events), fmtDuration)}
    <div class="run-section-head">
      <h2 id="trial-results-title">Trial results</h2>
      <div class="filters" aria-label="Filter trials">${labels.map(([id, label]) => `<button class="chip ${selected === id ? "active" : ""}" aria-pressed="${selected === id}" data-tfilter="${id}">${label}</button>`).join("")}</div>
    </div>
    ${visible.length ? `<div class="table-wrap"><table class="trial-results">
      <thead><tr><th>Task</th><th>Result</th><th>Verifier</th><th class="right trial-wide">Attempts</th><th class="right trial-wide">Time</th>${overview ? "" : '<th class="right trial-wide">Model cost</th>'}</tr></thead>
      <tbody>${visible.map((trial) => {
        const verdict = trialKind(trial) === "unstable" ? "VERIFIER_UNSTABLE" : trial.excluded ? "Excluded" : (trial.verdict || trial.state);
        const failure = trial.failure_class !== "NONE" ? trial.failure_class : "";
        return `<tr>
          <td><button type="button" class="table-open" data-trial="${esc(trial.trial_id)}">${esc(trial.task_id)}</button><small>${esc(trial.model_id)}</small><small class="trial-compact">${fmtNum(trial.attempts)} ${trial.attempts === 1 ? "attempt" : "attempts"}${trial.duration_s ? ` · ${fmtDuration(trial.duration_s)}` : ""}${overview ? "" : ` · ${fmtCost(trial.cost_usd, trial.cost_status, priceKnown(trial))}`}</small></td>
          <td>${badge(verdict)}${failure ? `<small>${esc(human(failure))}</small>` : ""}</td>
          <td class="nowrap">${esc(human(trial.verification?.confidence || "—"))}</td>
          <td class="right trial-wide">${fmtNum(trial.attempts)}</td>
          <td class="right nowrap trial-wide">${fmtDuration(trial.duration_s)}</td>
          ${overview ? "" : `<td class="right nowrap trial-wide">${fmtCost(trial.cost_usd, trial.cost_status, priceKnown(trial))}</td>`}
        </tr>`;
      }).join("")}</tbody>
    </table></div>` : '<div class="workspace-empty">No matching trials</div>'}
    ${visible.length < trials.length ? `<button class="btn btn-small mt-12" data-tab-jump="trials">View all ${fmtNum(trials.length)} trials</button>` : ""}
  `;
}

function viewTimeline(limit = 200) {
  const events = state.events.filter((event) => event.kind !== "sandbox.log").slice(-limit).reverse();
  if (!events.length) return `<div class="workspace-empty">No events yet.</div>`;
  const taskNames = new Map(state.trials.map((trial) => [trial.trial_id, trial.task_id]));
  const labels = {
    "trial.state": "Trial state changed", "trial.result": "Trial result",
    "gateway.call": "Model request", "verifier.repeat": "Verification repeat",
    "verifier.unstable": "Verifier disagreement", "sandbox.oom": "Sandbox ran out of memory",
    "budget.killed": "Budget exhausted", "run.finished": "Run finished",
  };
  const chart = gantt(state.trials, state.events, trialDescriber(state.run, state.events), fmtDuration);
  const cut = state.eventsTruncated ? `<p class="muted small">This run has more events than one page holds; the timeline covers the first ${fmtNum(state.events.length)}.</p>` : "";
  return `${cut}${chart}<div class="run-section-head"><h2>Events</h2><span class="muted small">Newest first</span></div><div class="timeline">${events.map((e) => {
    const d = e.data || {};
    let msg = "";
    let cls = "";
    if (e.kind === "trial.state") msg = `<span class="k">${esc(human(d.from))}</span> → <span class="k">${esc(human(d.to))}</span>${d.verdict ? ` · ${esc(human(d.verdict))}` : ""}${d.reason ? ` · ${esc(String(d.reason).slice(0, 160))}` : ""}`;
    else if (e.kind === "trial.result") { msg = `Verdict: ${esc(human(d.verdict || "none"))} · failure class: ${esc(human(d.failure_class || "none"))}${d.excluded ? " · excluded" : ""}`; cls = d.verdict === "PASS" ? "s" : d.verdict === "FAIL" ? "e" : ""; }
    else if (e.kind === "gateway.call") msg = `Model call · ${esc(d.model || "")} · ${d.prompt_tokens || 0}+${d.completion_tokens || 0} tok · ${fmtCost(d.cost_usd, d.cost_status, d.price_known !== false)} · HTTP ${d.status || 200}`;
    else if (e.kind === "verifier.repeat") { msg = `Verifier repeat ${d.repeat}: ${esc(human(d.verdict))} · ${fmtDuration(d.duration_s)}`; cls = d.verdict === "PASS" ? "s" : "e"; }
    else if (e.kind === "verifier.unstable") { msg = `Verifier unstable · ${esc(d.confidence || "")} · trial excluded, not a model loss`; cls = "e"; }
    else if (e.kind.startsWith("action.")) { msg = `<span class="a">${esc(human(d.type || ""))}</span> · ${esc(d.reason || "")}`; cls = "a"; }
    else if (e.kind === "sandbox.oom") { msg = `OOM detected · ${esc(d.reason || "")}`; cls = "e"; }
    else if (e.kind === "budget.killed") { msg = `budget killed · ${esc(d.reason || "")}`; cls = "e"; }
    else if (e.kind === "run.finished") { msg = `Run finished · ${esc(human(d.status))}`; cls = "s"; }
    else if (d.reason || d.message) msg = esc(String(d.reason || d.message).slice(0, 220));
    const label = labels[e.kind] || e.kind.replaceAll(/[._]/g, " ");
    const task = taskNames.get(e.trial_id);
    return `<div class="tl-row"><div class="t">${clock(e.ts)}</div><div class="m"><strong>${esc(label)}</strong>${task ? ` <span class="muted">· ${esc(task)}</span>` : ""}${msg ? `<div class="${cls}">${msg}</div>` : ""}${Object.keys(d).length ? `<details><summary>Event data</summary><pre class="codeblock">${esc(JSON.stringify(d, null, 2))}</pre></details>` : ""}</div></div>`;
  }).join("")}</div>`;
}

function buildLogText(runId, trialId) {
  if (!trialId) return "";
  return state.events.filter((e) => e.kind === "sandbox.log" && (!trialId || e.trial_id === trialId)).map((e) => e.data?.chunk || "").join("");
}

function renderTerminalText() {
  const text = state.liveLog || "";
  if (!text) return `<span class="dim">Waiting for agent output…</span>`;
  return esc(text).replace(/(\[demo-harness\][^\n]*)/g, '<span class="accent">$1</span>');
}

function viewTerminalLarge() {
  return `<div class="split">
    <div class="terminal" style="min-height:520px">
      <div class="thead"><span>${esc(state.selectedTrial || "select a trial")} · agent stdout</span><div class="term-toolbar"><button data-terminal-copy>copy</button><button data-term-select>select trial</button></div></div>
      <div class="tbody" id="term-body" style="max-height:560px">${renderTerminalText()}</div>
    </div>
    <div class="panel"><div class="panel-head"><strong class="small">Trials</strong><span class="muted tiny">${state.trials.length}</span></div><div class="choice-list term-list">${state.trials.map((t) => `<button type="button" class="choice-card ${t.trial_id === state.selectedTrial ? "selected" : ""}" aria-pressed="${t.trial_id === state.selectedTrial}" data-term-pick="${esc(t.trial_id)}"><span class="choice-body"><span class="choice-title">${esc(t.task_id)}</span><span class="choice-meta">${esc(human(t.state))} · ${esc(t.model_id)}</span></span></button>`).join("")}</div></div>
  </div>`;
}

function viewEvidence() {
  const run = state.run;
  const bundle = run?.bundle;
  const taskNames = new Map(state.trials.map((trial) => [trial.trial_id, trial.task_id]));
  const groups = new Map();
  for (const artifact of state.artifacts) {
    const parts = artifact.name.split("/");
    const trialId = parts[0] === "trial" ? parts[1] : "";
    if (!groups.has(trialId)) groups.set(trialId, []);
    groups.get(trialId).push(artifact);
  }
  return `
    <div class="run-section-head">
      <h2>Evidence bundle</h2>
    </div>
    ${bundle ? `<div class="evidence-proof ${bundle.verified ? "verified" : "unverified"}">
      <div><strong>${bundle.verified ? "Bundle verified" : "Verification failed"}</strong>
      <div class="muted">${bundle.verified ? "Manifest and artifact hashes match." : esc((bundle.errors || []).join("; "))}</div></div>
      <details><summary>Manifest details</summary><dl><dt>Digest</dt><dd class="hash">${esc(bundle.digest || "")}</dd><dt>Local path</dt><dd class="mono">${esc(bundle.path)}</dd></dl><button class="btn btn-small" data-copy="${esc(`benchy verify ${bundle.path}`)}">Copy verify command</button></details>
    </div>` : '<p class="muted">The bundle is exported when the run finishes.</p>'}
    ${upstreamSuiteEvidence(run)}
    <div class="run-section-head evidence-list-head"><h2>Artifacts</h2><span class="muted">${fmtNum(state.artifacts.length)} files</span></div>
    ${state.artifacts.length ? `<div class="evidence-grid evidence-list">${[...groups].map(([trialId, artifacts]) => `
      <h3 class="artifact-group">${esc(trialId ? (taskNames.get(trialId) || trialId) : "Run files")} <span>${fmtNum(artifacts.length)} files</span></h3>
      ${artifacts.map((artifact) => `
      <div class="artifact">
        <div class="artifact-title"><a class="table-open" href="${API}/runs/${encodeURIComponent(run.run_id)}/evidence/${encodeURIComponent(artifact.sha256)}" target="_blank" rel="noreferrer">${esc(artifact.name.split("/").at(-1))}</a><small>${esc(artifact.kind.replaceAll("-", " "))}${artifact.name.match(/\/attempt-(\d+)\//) ? ` · attempt ${artifact.name.match(/\/attempt-(\d+)\//)[1]}` : ""}</small></div>
        <span class="artifact-size mono">${fmtBytes(artifact.size)}</span>
        <details><summary>File details</summary><div class="artifact-path mono">${esc(artifact.name)}</div><div class="sha">${esc(artifact.sha256)}</div><button class="btn btn-small" data-copy="${esc(artifact.sha256)}">Copy hash</button></details>
      </div>`).join("")}`).join("")}</div>` : '<div class="workspace-empty"><strong>No artifacts yet</strong></div>'}`;
}

function upstreamSuiteEvidence(run) {
  const suites = run?.summary?.upstream_suites || [];
  if (!suites.some((suite) => suite.excluded_tasks)) return "";
  return `<section class="mb-24" aria-label="Upstream suite exclusions">
    <h2 class="card-title">Upstream suite exclusions</h2>
    <p class="muted small">Declared by the imported suite. These tasks were outside the trial matrix.</p>
    ${suites.filter((suite) => suite.excluded_tasks).map((suite) => `
      <details class="card mb-8"><summary><span class="mono">${esc(suite.benchmark_version_id)}</span> · ${fmtNum(suite.excluded_tasks)} of ${fmtNum(suite.total_declared_tasks)} tasks excluded</summary>
        <div class="table-wrap mt-8"><table><thead><tr><th>Task</th><th>Class</th><th>Reason</th><th>Evidence</th></tr></thead><tbody>
        ${suite.exclusions.map((entry) => `<tr><td>${esc(entry.task_id)}</td><td class="mono">${esc(entry.class)}</td><td>${esc(entry.reason)}</td><td><a class="link" href="${API}/runs/${encodeURIComponent(run.run_id)}/evidence/${encodeURIComponent(entry.evidence.sha256)}" target="_blank" rel="noreferrer">Open</a></td></tr>`).join("")}
        </tbody></table></div>
      </details>`).join("")}
  </section>`;
}

function viewCheckpoints() {
  return `<div class="flex between center mb-16 wrap gap-12">
    <div><div class="kicker">Checkpoints</div><div class="card-sub">Per-trial checkpoint records captured before execution. Preview validates a checkpoint against the trial's environment and manifest. Applying a restore is not exposed by the API.</div></div>
    <button class="btn btn-small" data-cp-reload>Refresh</button>
  </div>
  <div id="checkpoint-host"><div class="loading-line"><span class="spinner"></span> loading checkpoints</div></div>`;
}

async function loadRunCheckpoints(host) {
  const checkpointHost = $("#checkpoint-host", host);
  if (!checkpointHost) return;
  const reload = $("[data-cp-reload]", host);
  if (reload && !reload.dataset.bound) {
    reload.dataset.bound = "1";
    reload.addEventListener("click", () => { if (reload.isConnected) loadRunCheckpoints(host); });
  }
  const runId = state.run?.run_id;
  if (!runId) return;
  try {
    const data = await api(`/handoff/runs/${encodeURIComponent(runId)}/checkpoints`);
    if (!checkpointHost.isConnected) return;
    state.checkpoints = data.checkpoints || [];
    checkpointHost.innerHTML = state.checkpoints.length ? `<div class="panel flush"><div class="table-wrap"><table>
      <thead><tr><th>Checkpoint</th><th>Trial</th><th>Attempt</th><th>Kind</th><th>Resume</th><th>Created</th><th></th></tr></thead>
      <tbody>${state.checkpoints.map((c) => `<tr>
        <td class="mono tiny">${short(c.checkpoint_id, 22)}</td>
        <td class="mono tiny"><a class="link" href="#/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(c.trial_id)}">${short(c.trial_id, 18)}</a></td>
        <td class="mono">${c.attempt}</td><td>${badge(c.kind)}</td><td class="mono tiny">${esc(c.resume_mode)}</td>
        <td class="mono tiny">${relTime(c.created_at)}</td>
        <td class="right"><button class="btn btn-small" data-cp-preview="${esc(c.trial_id)}">Preview restore</button></td>
      </tr>`).join("")}</tbody></table></div></div>` : `<div class="empty"><h3>No checkpoints</h3><p>Checkpoints are recorded when the runtime captures trial state. Completed runs may legitimately have none.</p></div>`;
    $$("[data-cp-preview]", checkpointHost).forEach((b) => b.addEventListener("click", () => previewCheckpoint(runId, b.dataset.cpPreview)));
  } catch (err) {
    if (checkpointHost.isConnected) checkpointHost.innerHTML = `<div class="notice danger"><div>${esc(err.message)}</div></div>`;
  }
}

async function previewCheckpoint(runId, trialId) {
  const gen = state.generation;
  try {
    const data = await api(`/handoff/runs/${encodeURIComponent(runId)}/checkpoints/${encodeURIComponent(trialId)}/restore`);
    if (!isCurrent(gen)) return;
    const checkpoint = data.checkpoint || {};
    const validation = data.validation || {};
    const body = `<div class="flex gap-6 wrap">${badge(data.restorable ? "restorable" : "blocked")}<span class="badge plain">${esc(checkpoint.kind || "checkpoint")}</span><span class="badge plain">${esc(checkpoint.resume_mode || "none")}</span></div>
      <div class="small mt-12">
        <div class="flex between gap-8"><span class="muted">checkpoint</span><span class="hash">${esc(checkpoint.checkpoint_id || "—")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">trial</span><span class="mono tiny">${esc(checkpoint.trial_id || trialId)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">attempt</span><span class="mono">${checkpoint.attempt ?? "—"}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">env digest</span><span class="hash">${short(checkpoint.env_digest, 32)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">manifest hash</span><span class="hash">${short(checkpoint.manifest_hash, 32)}</span></div>
      </div>
      <div class="notice ${data.restorable ? "ok" : "danger"} mt-16"><div>${data.restorable ? "Checkpoint validates against this trial's environment and manifest." : "Checkpoint cannot be restored: " + esc(validation.reason || data.restore_error || "validation failed")}</div></div>
      ${data.restored_count != null ? `<div class="muted small mt-8">${fmtNum(data.restored_count)} files in the restored snapshot preview${data.restored_files?.length ? " (paths shown below)" : ""}.</div><pre class="codeblock mt-8" style="max-height:220px">${esc((data.restored_files || []).join("\n"))}</pre>` : ""}
      <div class="muted tiny mt-8">This is a read-only preview. Applying a restore is not exposed by the API in v2.</div>`;
    await modal({ title: "Checkpoint preview", body, confirm: "Close", cancel: "Close" });
  } catch (err) { toast(err.message, "error", 7000); }
}

function fmtBytes(n) {
  const v = Number(n || 0);
  if (v < 1024) return v + " B";
  if (v < 1024 * 1024) return (v / 1024).toFixed(1) + " KB";
  return (v / 1024 / 1024).toFixed(1) + " MB";
}

async function loadReport(host) {
  const runId = state.run?.run_id;
  if (!host || !runId) return;
  try {
    const response = await fetch(`${API}/runs/${encodeURIComponent(runId)}/report?format=md`);
    if (!response.ok) throw new Error("Report is not ready yet");
    const md = await response.text();
    if (!host.isConnected || state.tab !== "report" || state.run?.run_id !== runId) return;
    host.innerHTML = `<div class="flex between center mb-16 wrap gap-8">
      <div class="kicker">Final report</div>
      <div class="flex gap-6">
        <button class="btn btn-small" data-download="md">Download .md</button>
        <button class="btn btn-small" data-download="json">Download .json</button>
        <button class="btn btn-small" data-download="html">Download .html</button>
      </div></div>${mdToHtml(md)}`;
    $$("[data-download]", host).forEach((b) => b.addEventListener("click", () => downloadReport(b.dataset.download, runId)));
  } catch (err) {
    if (!host.isConnected || state.tab !== "report") return;
    host.innerHTML = `<div class="empty"><div class="icon">◷</div><h3>Report not ready</h3><p>${esc(err.message)}. The report is generated when every trial is terminal and the evidence bundle verifies.</p></div>`;
  }
}

async function downloadReport(format, runId = state.run?.run_id) {
  if (!runId) return;
  const response = await fetch(`${API}/runs/${encodeURIComponent(runId)}/report?format=${format}`);
  if (!response.ok) { toast("Report not ready", "error"); return; }
  const blob = await response.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${runId}-report.${format}`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

function bindRunTab() {
  $$("#run-tab [data-run-act]").forEach((button) => button.addEventListener("click", () => runAction(button.dataset.runAct)));
  $$("#run-tab [data-trial]").forEach((el) => el.addEventListener("click", () => openTrialDrawer(state.run.run_id, el.dataset.trial)));
  $$("[data-tfilter]").forEach((b) => b.addEventListener("click", () => { state.filter = b.dataset.tfilter; renderRunTab(); }));
  $$("[data-term-pick]").forEach((b) => b.addEventListener("click", () => { state.selectedTrial = b.dataset.termPick; state.liveLog = buildLogText(state.run.run_id, state.selectedTrial); renderRunTab(); }));
  $$("[data-term-select]").forEach((b) => b.addEventListener("click", pickTrial));
  $$("[data-term-trial]").forEach((b) => b.addEventListener("click", pickTrial));
  $$("[data-tab-jump]").forEach((b) => b.addEventListener("click", (e) => { e.preventDefault(); state.tab = b.dataset.tabJump; renderRunShell(); }));
  $$("[data-terminal-copy]").forEach((b) => b.addEventListener("click", () => copy(state.liveLog || "")));
  $$("#run-tab [data-copy]").forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
  if (state.tab === "terminal") {
    const body = $("#term-body");
    if (body) body.scrollTop = body.scrollHeight;
  }
}

async function pickTrial() {
  if (!state.trials.length) return;
  const options = state.trials.map((t) => `<option value="${esc(t.trial_id)}" ${t.trial_id === state.selectedTrial ? "selected" : ""}>${esc(t.task_id)} · ${esc(human(t.state))} · ${esc(t.model_id)}</option>`).join("");
  const result = await modal({ title: "Select a trial", body: `<select id="trial-select" aria-label="Trial">${options}</select>`, confirm: "Open", collect: true });
  if (result) {
    const value = result.values?.["trial-select"];
    if (value) { state.selectedTrial = value; state.liveLog = buildLogText(state.run.run_id, value); renderRunTab(); }
  }
}

async function runAction(action) {
  if (!state.run) return;
  const gen = state.generation;
  const runId = state.run.run_id;
  const labels = { pause: ["Pause run", "New trials stop claiming; in-flight trials finish."], resume: ["Resume run", "Requeued trials continue."], cancel: ["Cancel run", "Non-terminal trials are excluded with a reason."], verify: ["Verify evidence", "Recompute the manifest and every artifact hash."], repair: ["Run guardian repair", "Executes proposed or approved bounded repair actions and records each outcome. Recipe-patch proposals still need human review."] };
  const [title, body] = labels[action] || [action, ""];
  const result = await modal({ title, body, confirm: action === "cancel" ? "Cancel run" : title, danger: action === "cancel", requireReason: ["pause", "cancel"].includes(action) });
  if (!result || !isCurrent(gen)) return;
  try {
    if (action === "verify") {
      const res = await api(`/runs/${encodeURIComponent(runId)}:verify`, { method: "POST", body: {} });
      toast(res.ok ? `Verified ${res.artifacts_checked} artifacts` : "Verification failed", res.ok ? "ok" : "error", 7000);
      if (isCurrent(gen)) await renderRun(runId);
      return;
    }
    if (action === "repair") {
      const res = await api(`/handoff/runs/${encodeURIComponent(runId)}:repair`, { method: "POST", body: {}, idempotencyKey: uid() });
      toast(`Repair: ${res.executed.length} executed · ${res.escalated.length} escalated`, res.escalated.length ? "info" : "ok", 7000);
      if (isCurrent(gen)) await renderRun(runId);
      return;
    }
    await api(`/runs/${encodeURIComponent(runId)}/actions`, { method: "POST", body: { type: action.toUpperCase(), reason: result.reason || "user action" }, idempotencyKey: uid() });
    toast("Action accepted", "ok");
    if (isCurrent(gen)) await renderRun(runId);
  } catch (err) { toast(err.message, "error", 6000); }
}

/* ------------------------------------------------------------------ */
/* live stream                                                        */
/* ------------------------------------------------------------------ */
const SSE_KINDS = ["trial.state", "trial.result", "trial.excluded", "trial.interrupted", "sandbox.log", "sandbox.oom", "sandbox.created", "sandbox.destroyed", "gateway.call", "verifier.repeat", "verifier.unstable", "action.proposed", "action.succeeded", "action.failed", "budget.update", "budget.killed", "run.finished", "run.paused", "run.resumed", "run.queued", "run.started", "evidence.manifest", "evidence.verify", "lease.acquired", "lease.expired", "lease.released", "checkpoint.created", "checkpoint.rejected"];

function connectStream(runId) {
  closeStream();
  if (!runId) return;
  const gen = state.generation;
  const es = new EventSource(`${API}/runs/${encodeURIComponent(runId)}/stream?after=${state.lastSeq}`);
  state.stream = es;
  const handle = (e) => {
    if (state.run?.run_id !== runId) return;
    let event;
    try { event = JSON.parse(e.data); } catch { return; }
    if (!event || !event.seq) return;
    state.lastSeq = Math.max(state.lastSeq, event.seq);
    state.events.push(event);
    if (state.events.length > 4000) state.events = state.events.slice(-3000);
    if (event.kind === "sandbox.log" && (!state.selectedTrial || event.trial_id === state.selectedTrial)) {
      state.liveLog += event.data?.chunk || "";
      const body = $("#term-body");
      if (body) {
        body.innerHTML = renderTerminalText();
        body.scrollTop = body.scrollHeight;
      }
    }
    scheduleRunRefresh(runId);
  };
  SSE_KINDS.forEach((kind) => es.addEventListener(kind, handle));
  es.addEventListener("stream.end", () => {
    // The stream closes the moment the run is terminal, but finalize() writes
    // the report and exports the evidence bundle *after* the status flips.
    // Re-read once on end so the terminal page is rendered from a finalized
    // run (refreshRunNow keeps polling while the bundle is still missing).
    closeStream();
    refreshRunNow(runId, gen);
  });
  es.onerror = () => { /* EventSource reconnects automatically with Last-Event-ID semantics via query. */ };
}

function closeStream() {
  if (state.stream) { try { state.stream.close(); } catch {} state.stream = null; }
  clearTimeout(state.runRefreshTimer);
  clearTimeout(state.finalizeTimer);
}

const RUN_TERMINAL_STATES = ["COMPLETED", "FAILED", "CANCELLED"];
const FINALIZE_POLL_INTERVAL_MS = 500;
const FINALIZE_POLL_LIMIT = 60;

/* finalize() marks the run terminal first, then renders the report and exports
   and verifies the evidence bundle. A poll that lands in that window renders a
   terminal run with no bundle, and the event stream has already ended, so
   waiting on the first terminal poll alone leaves the page without the
   "evidence verified" badge until a manual reload. Poll until the bundle lands;
   a FAILED run legitimately never gets one, so it is not retried. */
function awaitingEvidenceBundle(run) {
  return (run.status === "COMPLETED" || run.status === "CANCELLED") && !run.bundle;
}

async function refreshRunNow(runId, gen) {
  if (gen !== state.generation || state.run?.run_id !== runId) return;
  try {
    const [run, trials] = await Promise.all([api(`/runs/${encodeURIComponent(runId)}`), api(`/runs/${encodeURIComponent(runId)}/trials?limit=2000`)]);
    if (gen !== state.generation || state.run?.run_id !== runId) return;
    state.run = run; state.trials = trials.items;
    const terminal = RUN_TERMINAL_STATES.includes(run.status);
    if (state.tab === "evidence" || terminal) {
      const evidence = await api(`/runs/${encodeURIComponent(runId)}/evidence`).catch(() => ({ artifacts: [] }));
      if (gen !== state.generation || state.run?.run_id !== runId) return;
      state.artifacts = evidence.artifacts || [];
    }
    if (!state.selectedTrial) state.selectedTrial = state.trials[0]?.trial_id || null;
    if (terminal && awaitingEvidenceBundle(run) && state.finalizePolls < FINALIZE_POLL_LIMIT) {
      state.finalizePolls += 1;
      clearTimeout(state.finalizeTimer);
      state.finalizeTimer = setTimeout(() => refreshRunNow(runId, gen), FINALIZE_POLL_INTERVAL_MS);
    } else if (terminal) {
      closeStream();
    }
    renderRunShell(gen);
  } catch { /* stream survives a transient API error */ }
}

function scheduleRunRefresh(runId) {
  clearTimeout(state.runRefreshTimer);
  const gen = state.generation;
  state.runRefreshTimer = setTimeout(() => refreshRunNow(runId, gen), 350);
}

/* ------------------------------------------------------------------ */
/* trial drawer                                                       */
/* ------------------------------------------------------------------ */
async function openTrialDrawer(runId, trialId) {
  const root = $("#drawer-root");
  if (!root) return;
  const drawerGen = ++state.drawerGeneration;
  root.innerHTML = `<div class="scrim show"></div><div class="drawer" role="dialog" aria-modal="true"><div class="loading-line"><span class="spinner"></span> loading trial</div></div>`;
  const drawer = $(".drawer", root);
  if (!drawer) return;
  requestAnimationFrame(() => { if (drawer.isConnected) drawer.classList.add("show"); });
  $(".scrim", root)?.addEventListener("click", closeOverlay);
  const current = () => drawerGen === state.drawerGeneration && drawer.isConnected;
  try {
    const trial = await api(`/runs/${encodeURIComponent(runId)}/trials/${encodeURIComponent(trialId)}`);
    if (!current()) return;
    let tab = "overview";
    const render = () => {
      if (!current()) return;
      drawer.innerHTML = `
        <div class="drawer-head">
          <div><div class="kicker">Trial detail</div><h2>${esc(trial.task_id)} <span class="faint">· ${short(trial.trial_id, 18)}</span></h2><div class="flex gap-6 mt-8 wrap">${badge(trial.state)}${trial.verdict ? badge(trial.verdict) : ""}${trial.excluded ? badge("excluded") : ""}<span class="badge plain">${esc(trial.model_id)}</span></div></div>
          <button class="drawer-close" data-close aria-label="Close">×</button>
        </div>
        <div class="drawer-tabs">${[["overview", "Overview"], ["terminal", "Terminal"], ["transcript", "Transcript"], ["verifier", "Verifier"], ["files", "Files"], ["events", "Events"], ["recovery", "Recovery"], ["checkpoints", "Checkpoints"]].map(([id, label]) => `<button class="${tab === id ? "active" : ""}" data-dtab="${id}">${label}</button>`).join("")}</div>
        <div class="drawer-body" id="drawer-body">${drawerBody(trial, tab)}</div>`;
      $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
      $$("[data-dtab]", drawer).forEach((b) => b.addEventListener("click", () => { if (!current()) return; tab = b.dataset.dtab; render(); }));
      $$("[data-copy]", drawer).forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
      $$("[data-drawer-cp-preview]", drawer).forEach((b) => b.addEventListener("click", () => previewCheckpoint(runId, trialId)));
      $("[data-drawer-ask]", drawer)?.addEventListener("click", () => askAssistant({ runId, trialId }));
      const retry = $("[data-retry-trial]", drawer);
      if (retry) retry.addEventListener("click", async () => {
        const pageGen = state.generation;
        const result = await modal({ title: "Retry trial", body: "A retry is an explicit action, recorded with a reason. Completed terminal trials are not otherwise re-executed on resume.", confirm: "Retry", requireReason: true });
        if (!result) return;
        try {
          await api(`/runs/${encodeURIComponent(runId)}/actions`, { method: "POST", body: { type: "RETRY_TRIAL", trial_id: trialId, reason: result.reason }, idempotencyKey: uid() });
          toast("Trial requeued", "ok"); closeOverlay(); if (isCurrent(pageGen)) renderRun(runId);
        } catch (err) { toast(err.message, "error"); }
      });
      const repair = $("[data-drawer-repair]", drawer);
      if (repair) repair.addEventListener("click", async () => {
        const pageGen = state.generation;
        const result = await modal({ title: "Run guardian repair", body: "Executes proposed or approved bounded repair actions for this run and records each outcome. Recipe-patch proposals still need human review.", confirm: "Repair" });
        if (!result) return;
        try {
          const res = await api(`/handoff/runs/${encodeURIComponent(runId)}:repair`, { method: "POST", body: {}, idempotencyKey: uid() });
          toast(`Repair: ${res.executed.length} executed · ${res.escalated.length} escalated`, res.escalated.length ? "info" : "ok", 7000);
          closeOverlay();
          if (isCurrent(pageGen)) renderRun(runId);
        } catch (err) { toast(err.message, "error", 7000); }
      });
      if (tab === "transcript") loadTranscript(drawer, runId, trialId);
      if (tab === "checkpoints") loadTrialCheckpoints(drawer, runId, trialId);
    };
    render();
  } catch (err) {
    if (!current()) return;
    drawer.innerHTML = `<div class="drawer-head"><h2>Trial</h2><button class="drawer-close" data-close aria-label="Close">×</button></div><div class="drawer-body"><div class="notice danger">${esc(err.message)}</div></div>`;
    $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
  }
}

async function loadTrialCheckpoints(drawer, runId, trialId) {
  const host = $("#trial-checkpoint-host", drawer);
  if (!host) return;
  try {
    const data = await api(`/handoff/runs/${encodeURIComponent(runId)}/checkpoints`);
    if (!host.isConnected) return;
    const items = (data.checkpoints || []).filter((c) => c.trial_id === trialId);
    host.innerHTML = items.length ? `<div class="panel flush"><table><thead><tr><th>Checkpoint</th><th>Attempt</th><th>Kind</th><th>Resume</th><th>Created</th><th></th></tr></thead><tbody>${items.map((c) => `<tr><td class="mono tiny">${short(c.checkpoint_id, 22)}</td><td class="mono">${c.attempt}</td><td>${badge(c.kind)}</td><td class="mono tiny">${esc(c.resume_mode)}</td><td class="mono tiny">${relTime(c.created_at)}</td><td class="right"><button class="btn btn-small" data-drawer-cp-preview>Preview restore</button></td></tr>`).join("")}</tbody></table></div><div class="muted tiny mt-8">Preview is read-only. Applying a restore is not exposed by the API in v2.</div>` : `<div class="empty"><h3>No checkpoint for this trial</h3><p>Checkpoints are recorded when the runtime captures trial state; not every trial has one.</p></div>`;
    $$("[data-drawer-cp-preview]", host).forEach((b) => b.addEventListener("click", () => previewCheckpoint(runId, trialId)));
  } catch (err) {
    if (host.isConnected) host.innerHTML = `<div class="notice danger"><div>${esc(err.message)}</div></div>`;
  }
}

function drawerBody(t, tab) {
  const d = t.to_dict ? t.to_dict() : t;
  const evidence = d.evidence || {};
  const v = d.verification || {};
  const attempts = d.attempts_detail || [];
  if (tab === "overview") {
    return `<div class="grid cols-2">
      <div class="card"><div class="kicker">State</div><div class="stat-value" style="font-size:18px">${esc(human(d.state))}</div><div class="muted small mt-8">${d.excluded ? "Excluded: " + esc(d.exclude_reason) : d.failure_class !== "NONE" ? "Failure class: " + esc(human(d.failure_class)) : "No failure recorded"}</div>
        ${d.verdict ? `<div class="mt-12">${badge(d.verdict)} <span class="muted small">${esc(human(v.confidence || ""))}</span></div>` : ""}
        ${["VERDICT", "DEAD"].includes(d.state) ? `<button class="btn btn-small mt-12" data-retry-trial>Retry trial</button>` : ""}
        <button class="btn btn-small mt-8" data-drawer-ask>Ask assistant</button>
        <div class="muted tiny mt-6">Diagnosis is proposal-only; approving a repair uses the run-actions API.</div>
      </div>
      <div class="card"><div class="kicker">Measurement</div>
        <div class="small mt-8"><div class="flex between"><span class="muted">Model</span><span class="mono">${esc(d.model_id)}</span></div>
        <div class="flex between mt-4"><span class="muted">Trial index</span><span class="mono">${d.trial_index}</span></div>
        <div class="flex between mt-4"><span class="muted">Attempts</span><span class="mono">${d.attempts}</span></div>
        <div class="flex between mt-4"><span class="muted">Cost</span><span class="mono">${fmtCost(d.cost_usd, d.cost_status, v.gateway?.price_known !== false)}</span></div>
        <div class="flex between mt-4"><span class="muted">Tokens</span><span class="mono">${fmtNum(d.prompt_tokens)} / ${fmtNum(d.completion_tokens)}</span></div>
        <div class="flex between mt-4"><span class="muted">Duration</span><span class="mono">${fmtDuration(d.duration_s)}</span></div></div>
      </div>
    </div>
    <div class="card mt-16"><div class="kicker">Evidence refs</div><div class="mt-8">${Object.entries(evidence).length ? Object.entries(evidence).map(([k, value]) => `<div class="flex between gap-8 mt-4"><span class="small">${esc(k)}</span><span class="hash">${esc(String(value).slice(0, 40))}</span></div>`).join("") : '<span class="muted small">No evidence refs recorded.</span>'}</div></div>
    <div class="card mt-16"><div class="kicker">Environment</div><div class="hash mt-8">env ${esc(d.env_digest || "—")}</div><div class="hash mt-4">manifest ${esc(d.manifest_hash || "—")}</div></div>`;
  }
  if (tab === "terminal") {
    const logs = (d.events || []).filter((e) => e.kind === "sandbox.log").map((e) => e.data?.chunk || "").join("");
    return `<div class="terminal"><div class="thead"><span>agent · ${esc(d.trial_id)}</span><button class="btn btn-small" data-copy="${esc(logs)}">copy</button></div><div class="tbody" style="max-height:520px">${logs ? esc(logs) : '<span class="dim">No terminal output recorded.</span>'}</div></div>`;
  }
  if (tab === "transcript") return `<div id="transcript-host"><div class="loading-line"><span class="spinner"></span> loading transcript</div></div>`;
  if (tab === "verifier") {
    const reps = v.repeats || [];
    return `<div class="notice ${v.failure_class === "VERIFIER_UNSTABLE" ? "danger" : v.verdict === "PASS" ? "ok" : "warn"} mb-16"><div><strong>${esc(human(v.failure_class && v.failure_class !== "NONE" ? v.failure_class : "verification"))}</strong> · confidence ${esc(human(v.confidence || "—"))} · ${reps.length} repeat(s) on identical artifacts${v.excluded ? " · excluded from the denominator" : ""}</div></div>
      ${reps.length ? reps.map((r) => `<div class="card mb-8"><div class="flex between center"><div><span class="badge ${r.verdict === "PASS" ? "pass" : "fail"}">${esc(human(r.verdict))}</span> <span class="muted small">repeat ${r.repeat} · exit ${r.exit_code} · ${fmtDuration(r.duration_s)}</span></div><span class="mono tiny">${esc(r.command)}</span></div><pre class="codeblock mt-8" style="max-height:260px">${esc(r.output || "")}</pre></div>`).join("") : `<div class="empty"><h3>No verifier runs</h3><p>The trial did not reach verification.</p></div>`}`;
  }
  if (tab === "files") {
    const arts = d.artifact_index || [];
    return arts.length ? `<div class="evidence-grid">${arts.map((a) => `<div class="artifact"><div class="name">${esc(a.name)}</div><div class="meta"><span>${esc(a.kind)}</span><span>${fmtBytes(a.size)}</span></div><div class="sha">${esc(a.sha256)}</div><div class="flex gap-6 mt-8"><a class="btn btn-small" href="${API}/runs/${encodeURIComponent(d.run_id)}/evidence/${esc(a.sha256)}" target="_blank" rel="noreferrer">Open</a></div></div>`).join("")}</div>` : `<div class="empty"><h3>No files yet</h3><p>Patches, artifacts, transcripts, and verifier logs appear here.</p></div>`;
  }
  if (tab === "events") {
    return `<div class="timeline">${(d.events || []).slice().reverse().map((e) => `<div class="tl-row"><div class="t">${clock(e.ts)}</div><div class="m"><span class="k">${esc(e.kind)}</span>${e.data && Object.keys(e.data).length ? ` · ${esc(JSON.stringify(e.data).slice(0, 400))}` : ""}</div></div>`).join("") || '<div class="muted small">No events.</div>'}</div>`;
  }
  if (tab === "checkpoints") {
    return `<div class="kicker">Checkpoint inventory</div><div class="card-sub">Latest checkpoint for this trial, plus the full run inventory via the handoff endpoint.</div><div id="trial-checkpoint-host" class="mt-12"><div class="loading-line"><span class="spinner"></span> loading checkpoints</div></div>`;
  }
  if (tab === "recovery") {
    return `<div class="kicker">Attempts</div>${attempts.length ? `<div class="panel flush mt-8"><table><thead><tr><th>#</th><th>State</th><th>Class</th><th>Reason</th><th>Started</th></tr></thead><tbody>${attempts.map((a) => `<tr><td class="mono">${a.attempt}</td><td>${badge(a.state)}</td><td class="small">${esc(human(a.failure_class))}</td><td class="small">${esc(String(a.reason || "").slice(0, 160))}</td><td class="mono tiny">${dateTime(a.started_at)}</td></tr>`).join("")}</tbody></table></div>` : `<div class="muted small mt-8">No attempts.</div>`}
      <div class="kicker mt-24">Actions</div>${(d.actions || []).length ? d.actions.map((a) => `<div class="card mt-8"><div class="flex between"><span class="small">${esc(human(a.type))}</span>${badge(a.status)}</div><div class="small muted mt-4">${esc(a.reason)}</div></div>`).join("") : `<div class="muted small mt-8">No actions.</div>`}
      <div class="kicker mt-24">Checkpoint</div>${d.checkpoint ? `<div class="card mt-8"><div class="small"><div class="flex between"><span class="muted">id</span><span class="hash">${esc(d.checkpoint.checkpoint_id)}</span></div><div class="flex between mt-4"><span class="muted">kind</span><span class="mono">${esc(d.checkpoint.kind)}</span></div><div class="flex between mt-4"><span class="muted">resume</span><span class="mono">${esc(d.checkpoint.resume_mode)}</span></div></div><button class="btn btn-small mt-12" data-drawer-cp-preview>Preview restore</button><div class="muted tiny mt-8">Read-only validation; applying a restore is not exposed by the API in v2.</div></div>` : `<div class="muted small mt-8">No checkpoint.</div>`}
      <div class="kicker mt-24">Repair</div><button class="btn btn-small mt-8" data-drawer-repair>Run guardian repair</button><div class="muted tiny mt-8">Executes proposed or approved run-level repair actions. Recipe patches remain review-only.</div>`;
  }
  return "";
}

async function loadTranscript(drawer, runId, trialId) {
  const host = $("#transcript-host", drawer);
  if (!host) return;
  try {
    const response = await fetch(`${API}/runs/${encodeURIComponent(runId)}/transcript?trial_id=${encodeURIComponent(trialId)}`);
    if (!response.ok) throw new Error("No transcript recorded");
    const text = await response.text();
    if (!host.isConnected) return;
    const calls = text.split("\n").filter(Boolean).map((line) => { try { return JSON.parse(line); } catch { return null; } }).filter(Boolean);
    host.innerHTML = calls.length ? calls.map((c) => `<div class="card mb-8"><div class="flex between"><span class="mono tiny">${esc(c.model)} · HTTP ${c.status} · ${c.usage?.prompt_tokens || 0}+${c.usage?.completion_tokens || 0} tok</span>${costBadge(c.cost_status ?? (c.price_known ? "KNOWN" : "UNKNOWN"))}</div><details class="mt-8"><summary class="muted small">request</summary><pre class="codeblock">${esc((c.request?.messages || []).map((m) => `[${m.role}]\n${m.content}`).join("\n\n"))}</pre></details><details class="mt-4"><summary class="muted small">response</summary><pre class="codeblock">${esc(c.response || "")}</pre></details></div>`).join("") : `<div class="empty"><h3>Empty transcript</h3></div>`;
  } catch (err) {
    if (host.isConnected) host.innerHTML = `<div class="empty"><h3>No transcript</h3><p>${esc(err.message)}</p></div>`;
  }
}

/* ------------------------------------------------------------------ */
/* assistant incident drawer                                          */
/* ------------------------------------------------------------------ */
function incidentPct(value) {
  const n = Number(value ?? 0);
  return `${Math.round(Math.max(0, Math.min(1, n)) * 100)}%`;
}

function incidentTarget(action) {
  if (action.trial_id) return `trial ${short(action.trial_id, 18)}`;
  if (action.task_id) return `task ${action.task_id}`;
  return "run";
}

function incidentActionCard(action, index, incident) {
  const executable = INCIDENT_EXECUTABLE_ACTIONS.has(String(action.type || "").toUpperCase());
  const approvals = (incident.approvals || []).filter((item) => item.type === action.type);
  return `<div class="card mb-8">
    <div class="flex between center wrap gap-8">
      <div><div class="flex center gap-6 wrap"><span class="badge notice">${esc(action.type || "ACTION")}</span><span class="badge plain">${incidentPct(action.confidence)}</span></div>
      <div class="small mt-6">${esc(action.reason || "")}</div></div>
      <div class="mono tiny muted">${esc(incidentTarget(action))}</div>
    </div>
    ${approvals.length ? approvals.map((item) => `<div class="notice ok mt-8"><div>Approved by <strong>${esc(item.actor?.id || "local")}</strong> · ${esc(item.status)} · ${esc(item.action_id)} · ${relTime(item.created_at)}<div class="muted tiny mt-4">Execution went through <code class="code">POST /runs/${esc(incident.run_id)}/actions</code>; this incident remains proposal-only.</div></div></div>`).join("") : ""}
    ${executable
      ? `<button class="btn btn-small btn-primary mt-10" data-incident-approve="${index}">Approve action</button>`
      : `<div class="muted tiny mt-10">Advisory only — the existing run-actions API does not execute <code class="code">${esc(action.type)}</code>. Review it with the Guardian/proposal flow instead.</div>`}
  </div>`;
}

function incidentDiagnosisView(incident) {
  const d = incident.diagnosis || {};
  const a = incident.assistant || {};
  const fallback = incident.status === "FALLBACK";
  return `
    <div class="notice ${fallback ? "warn" : "info"}">
      <div><strong>${fallback ? "Deterministic fallback" : "Assistant diagnosis"}</strong> — ${esc(incident.status)} · ${esc(incident.mode)}
        <div class="mt-6">${fallback
          ? "The live assistant was unavailable or its answer was not trustworthy, so this diagnosis was built from recorded Guardian, exclusion, and system-health signals. It is not a model diagnosis."
          : "The configured assistant returned a grounded diagnosis at or above the confidence threshold."}</div>
        ${incident.error ? `<div class="muted tiny mt-6">${esc(incident.error)}</div>` : ""}
      </div>
    </div>
    <div class="grid cols-2 mt-16">
      <div class="card"><div class="kicker">Summary</div><div class="card-title mt-6">${esc(d.summary || "—")}</div>
        <div class="muted small mt-8">Severity ${badge(d.severity || "info")} · confidence <strong>${incidentPct(d.confidence)}</strong> · needs human ${d.needs_human ? "yes" : "no"}</div></div>
      <div class="card"><div class="kicker">Assistant</div>
        <div class="small mt-6"><div class="flex between gap-8"><span class="muted">selected</span><span class="mono tiny">${esc(a.label || a.kind || "deterministic")}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">used</span><span class="mono">${a.used ? "yes" : "no"}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">tokens</span><span class="mono">${fmtNum(a.prompt_tokens || 0)} / ${fmtNum(a.completion_tokens || 0)}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">cost</span><span class="mono">${fmtMoney(a.cost_usd || 0)}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">duration</span><span class="mono">${fmtDuration(a.duration_s)}</span></div>
          <div class="flex between gap-8 mt-4"><span class="muted">agent run</span><span class="mono tiny">${esc(short(incident.agent_run_id, 22))}</span></div></div>
        <button class="btn btn-small mt-10" data-incident-refresh>Diagnose again</button></div>
    </div>
    <div class="card mt-12"><div class="kicker">Likely cause</div><div class="small mt-6">${esc(d.likely_cause || "—")}</div></div>
    <div class="card mt-12"><div class="kicker">Next checks</div>${(d.next_checks || []).length ? `<ol class="muted small mt-8" style="padding-left:18px;line-height:1.8">${d.next_checks.map((item) => `<li>${esc(item)}</li>`).join("")}</ol>` : `<div class="muted small mt-8">No next checks recorded.</div>`}</div>
    ${(incident.filtered_actions || []).length ? `<div class="notice warn mt-12"><div><strong>${incident.filtered_actions.length} recommendation(s) were dropped.</strong> The copilot only recommends existing repair action types and ids from this run.<ul class="mt-6" style="padding-left:18px">${incident.filtered_actions.map((item) => `<li><code class="code">${esc(item.type || "unknown")}</code> — ${esc(item.reason || "")}</li>`).join("")}</ul></div></div>` : ""}`;
}

function incidentEvidenceView(incident) {
  const d = incident.diagnosis || {};
  const summary = incident.context_summary || {};
  return `<div class="card"><div class="kicker">Evidence cited by the diagnosis</div>
    ${(d.evidence || []).length ? `<ul class="small mt-8" style="padding-left:18px;line-height:1.8">${d.evidence.map((item) => `<li class="mono tiny">${esc(item)}</li>`).join("")}</ul>` : `<div class="muted small mt-8">No evidence was cited. This diagnosis cannot support a confident cause.</div>`}</div>
    <div class="card mt-12"><div class="kicker">Bounded context summary</div>
      <div class="small mt-8"><div class="flex between gap-8"><span class="muted">trials</span><span class="mono">${fmtNum(summary.trials || 0)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">terminal / scored / excluded</span><span class="mono">${fmtNum(summary.terminal || 0)} / ${fmtNum(summary.scored || 0)} / ${fmtNum(summary.excluded || 0)}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">failure classes</span><span class="mono tiny">${esc(Object.keys(summary.failure_classes || {}).map(human).join(", ") || "None")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">guardian codes</span><span class="mono tiny">${esc((summary.guardian_codes || []).join(", ") || "none")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">issue codes</span><span class="mono tiny">${esc((summary.issue_codes || []).join(", ") || "none")}</span></div>
        <div class="flex between gap-8 mt-4"><span class="muted">event kinds</span><span class="mono tiny">${esc((summary.event_kinds || []).join(", ") || "none")}</span></div></div>
      <div class="muted tiny mt-8">Raw logs, transcripts, and model payloads are not part of incident evidence. The trace view lists every redaction.</div></div>`;
}

function incidentActionsView(incident) {
  const actions = (incident.diagnosis || {}).recommended_actions || [];
  const approvals = incident.approvals || [];
  const rejections = incident.rejections || [];
  return `<div class="notice info"><div><strong>Proposal only.</strong> Nothing on this page executes automatically. <em>Approve action</em> posts the existing run-actions API with the approver name recorded on the action. Recommendations the run-actions API does not support stay advisory.</div></div>
    <div class="flex between center wrap gap-8 mt-16"><div><div class="kicker">Recommended actions</div><div class="card-sub">${actions.length ? `${actions.length} recommendation(s) from this incident` : "No repair recommendation"}</div></div>
      <div class="flex gap-6 wrap">${approvals.length ? `<span class="badge pass">${approvals.length} approved</span>` : ""}${rejections.length ? `<span class="badge rejected">${rejections.length} rejected</span>` : ""}<button class="btn btn-small" data-incident-reject>Reject incident</button></div></div>
    ${actions.length ? actions.map((action, index) => incidentActionCard(action, index, incident)).join("") : `<div class="empty"><h3>No recommended action</h3><p>The diagnosis did not recommend a repair. Use the next checks above.</p></div>`}
    ${approvals.length ? `<div class="card mt-16"><div class="kicker">Approval audit</div>${approvals.map((item) => `<div class="flex between gap-8 mt-6"><span class="small"><strong>${esc(item.actor?.id || "local")}</strong> approved <span class="mono tiny">${esc(item.type)}</span> · ${esc(item.reason || "")}</span><span class="mono tiny muted">${dateTime(item.created_at)}</span></div>`).join("")}</div>` : ""}
    ${rejections.length ? `<div class="card mt-12"><div class="kicker">Rejections</div>${rejections.map((item) => `<div class="flex between gap-8 mt-6"><span class="small"><strong>${esc(item.actor?.id || "local")}</strong> rejected · ${esc(item.reason || "")}</span><span class="mono tiny muted">${dateTime(item.created_at)}</span></div>`).join("")}</div>` : ""}`;
}

function renderIncidentTrace(host, trace) {
  const wrap = document.createElement("div");
  const banner = domText("div", "notice info", "Read-only incident trace. The prompt, bounded context, assistant response, and tool steps are shown after redaction. Nothing here can execute an action.");
  wrap.appendChild(banner);

  const budget = trace.budgets || {};
  const limits = budget.limits || {};
  const meta = document.createElement("div");
  meta.className = "card mt-16";
  meta.appendChild(domText("div", "kicker", "Budgets and usage"));
  const rows = [
    ["proposal only", trace.proposal_only ? "yes" : "no"],
    ["prompt chars", `${fmtNum(budget.prompt_chars || 0)} / ${fmtNum(limits.max_output_chars || 0)} max output chars`],
    ["context chars", fmtNum(budget.context_chars || 0)],
    ["tokens", `${fmtNum(budget.prompt_tokens || 0)} prompt / ${fmtNum(budget.completion_tokens || 0)} completion (caps ${fmtNum(limits.max_prompt_tokens || 0)} / ${fmtNum(limits.max_completion_tokens || 0)})`],
    ["wall clock", `${fmtNum(limits.timeout_s || 0)}s request · ${fmtNum(limits.max_wall_clock_s || 0)}s max`],
    ["cost", fmtMoney(budget.cost_usd || 0)],
    ["assistant status", `${budget.assistant_status || "—"}${budget.fallback ? " · deterministic fallback" : ""}`],
    ["trace sha", trace.trace_sha || "—"],
  ];
  const metaList = document.createElement("div");
  metaList.className = "small mt-8";
  rows.forEach(([label, value]) => {
    const row = document.createElement("div");
    row.className = "flex between gap-8 mt-4";
    row.appendChild(domText("span", "muted", label));
    row.appendChild(domText("span", "mono tiny", value));
    metaList.appendChild(row);
  });
  meta.appendChild(metaList);
  wrap.appendChild(meta);

  const prompt = trace.prompt || {};
  const promptBlock = document.createElement("div");
  promptBlock.className = "card mt-12";
  promptBlock.appendChild(domText("div", "kicker", "Prompt"));
  promptBlock.appendChild(domText("div", "muted tiny mt-4", `${fmtNum(prompt.chars || 0)} chars · sha256 ${prompt.sha256 || "—"}`));
  promptBlock.appendChild(traceDetails("Show redacted prompt", prompt.text || ""));
  wrap.appendChild(promptBlock);

  const steps = trace.steps || [];
  const stepBlock = document.createElement("div");
  stepBlock.className = "mt-16";
  stepBlock.appendChild(domText("div", "kicker", `Steps · tool calls and decisions (${steps.length})`));
  if (!steps.length) {
    stepBlock.appendChild(domText("div", "muted small mt-8", "No agent steps were recorded for this incident."));
  }
  steps.forEach((step) => {
    const card = document.createElement("div");
    card.className = "card mb-8";
    const head = document.createElement("div");
    head.className = "flex between center wrap gap-8";
    head.appendChild(domText("span", "mono tiny", `#${step.index ?? "?"} ${step.kind || "step"} · ${step.name || ""}`));
    const bits = document.createElement("span");
    bits.className = "flex gap-6 wrap";
    bits.appendChild(domText("span", `badge ${step.status === "ok" ? "pass" : step.status === "fallback" ? "notice" : "warn"}`, step.status || "unknown"));
    bits.appendChild(domText("span", "mono tiny muted", `${fmtDuration(step.duration_s)} · ${fmtNum(step.prompt_tokens || 0)}+${fmtNum(step.completion_tokens || 0)} tok`));
    head.appendChild(bits);
    card.appendChild(head);
    card.appendChild(traceDetails("input", JSON.stringify(step.input || {}, null, 2)));
    card.appendChild(traceDetails("output", JSON.stringify(step.output || {}, null, 2)));
    stepBlock.appendChild(card);
  });
  wrap.appendChild(stepBlock);

  const contextBlock = document.createElement("div");
  contextBlock.className = "card mt-12";
  contextBlock.appendChild(domText("div", "kicker", "Bounded context"));
  contextBlock.appendChild(domText("div", "muted tiny mt-4", "The exact redacted JSON supplied to the assistant."));
  contextBlock.appendChild(traceDetails("Show context JSON", JSON.stringify(trace.context || {}, null, 2)));
  wrap.appendChild(contextBlock);

  const responseBlock = document.createElement("div");
  responseBlock.className = "card mt-12";
  responseBlock.appendChild(domText("div", "kicker", "Assistant response"));
  responseBlock.appendChild(traceDetails("Show redacted response", JSON.stringify(trace.response || {}, null, 2)));
  wrap.appendChild(responseBlock);

  const redactions = trace.redactions || [];
  const redactionBlock = document.createElement("div");
  redactionBlock.className = "card mt-12";
  redactionBlock.appendChild(domText("div", "kicker", `Redactions (${redactions.length})`));
  if (!redactions.length) {
    redactionBlock.appendChild(domText("div", "muted small mt-8", "No credential, truncation, or sensitive-event marker was found in this trace."));
  } else {
    redactions.forEach((item) => {
      const row = document.createElement("div");
      row.className = "flex between gap-8 mt-4";
      row.appendChild(domText("span", "mono tiny", item.path || "trace"));
      row.appendChild(domText("span", `badge ${item.kind === "secret" ? "fail" : "warn"}`, item.kind || "redacted"));
      redactionBlock.appendChild(row);
      if (item.detail) redactionBlock.appendChild(domText("div", "muted tiny", item.detail));
    });
  }
  redactionBlock.appendChild(domText("div", "muted tiny mt-8", trace.fallback_reason ? `Fallback reason: ${trace.fallback_reason}` : "Assistant used: no fallback was needed."));
  wrap.appendChild(redactionBlock);

  host.replaceChildren(wrap);
}

async function loadIncidentTrace(drawer, incident, current) {
  const host = $("#incident-trace-host", drawer);
  if (!host) return;
  host.replaceChildren(domText("div", "loading-line", "loading trace"));
  try {
    const trace = await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}/trace`);
    if (!current() || !host.isConnected) return;
    state.incident.trace = trace;
    renderIncidentTrace(host, trace);
  } catch (err) {
    if (!current() || !host.isConnected) return;
    host.replaceChildren(domText("div", "notice danger", err.message || "Trace unavailable"));
  }
}

async function approveIncidentAction(incident, action) {
  const type = String(action.type || "").toUpperCase();
  if (!INCIDENT_EXECUTABLE_ACTIONS.has(type)) {
    toast(`${action.type} is advisory only; the run-actions API does not execute it`, "error", 7000);
    return;
  }
  const target = incidentTarget(action);
  const result = await modal({
    title: `Approve ${type}`,
    body: `<div><strong>${esc(type)}</strong> on ${esc(target)} for run <code class="code">${esc(incident.run_id)}</code>.</div>
      <div class="mt-8">This posts the existing run-actions API and records the approver on the action audit. The incident itself stays proposal-only; nothing executes before this confirmation.</div>
      <div class="muted small mt-8">${esc(action.reason || "")}</div>`,
    confirm: "Approve action",
    requireReason: true,
    reasonLabel: "Approval reason (recorded)",
    collect: true,
    extra: `<div class="field"><label for="approval-actor">Approved by</label><input id="approval-actor" type="text" maxlength="120" autocomplete="off" value="${esc(currentActor())}" /><div class="hint">Recorded as the action actor in the audit log. The local API has no login; this name is self-asserted, not authenticated.</div></div>`,
  });
  if (!result) return;
  const actor = String(result.values?.["approval-actor"] || "").trim();
  if (!actor) { toast("An approver name is required", "error"); return; }
  rememberActor(actor);
  const body = { type, reason: result.reason, actor, incident_id: incident.incident_id };
  if (action.trial_id) body.trial_id = action.trial_id;
  if (action.task_id) body.task_id = action.task_id;
  try {
    await api(`/runs/${encodeURIComponent(incident.run_id)}/actions`, {
      method: "POST", body, idempotencyKey: uid(),
    });
    toast(`${type} approved by ${actor}`, "ok", 7000);
    return true;
  } catch (err) {
    toast(err.message, "error", 8000);
    return false;
  }
}

async function rejectIncident(incident) {
  const result = await modal({
    title: "Reject incident recommendation",
    body: "<div>Record that this incident's recommendations were reviewed and rejected. No action is executed and the incident stays proposal-only.</div>",
    confirm: "Reject incident",
    danger: true,
    requireReason: true,
    reasonLabel: "Rejection reason (recorded)",
    collect: true,
    extra: `<div class="field"><label for="approval-actor">Rejected by</label><input id="approval-actor" type="text" maxlength="120" autocomplete="off" value="${esc(currentActor())}" /><div class="hint">Recorded on the run audit event. Nothing was executed.</div></div>`,
  });
  if (!result) return false;
  const actor = String(result.values?.["approval-actor"] || "").trim();
  if (!actor) { toast("A reviewer name is required", "error"); return false; }
  rememberActor(actor);
  try {
    await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}:reject`, {
      method: "POST",
      body: { reason: result.reason, actor },
      idempotencyKey: uid(),
    });
    toast(`Incident rejected by ${actor}; no action executed`, "ok", 7000);
    return true;
  } catch (err) {
    toast(err.message, "error", 8000);
    return false;
  }
}

async function askAssistant({ runId, trialId = "", taskId = "", focus = "", incidentId = "", initialTab = "diagnosis" }) {
  const root = $("#drawer-root");
  if (!root) return;
  if (!runId) { toast("The assistant needs a run to diagnose", "error", 6000); return; }
  state.incident.tab = initialTab;
  state.incident.trace = null;
  const drawerGen = ++state.drawerGeneration;
  root.innerHTML = `<div class="scrim show"></div><div class="drawer" role="dialog" aria-modal="true"><div class="loading-line"><span class="spinner"></span> asking the incident assistant</div><div class="drawer-body"><div class="muted small">The configured assistant reads a bounded, redacted incident context. This can take up to its configured budget. It cannot execute an action or edit a task, verifier, score, or measurement.</div></div></div>`;
  const drawer = $(".drawer", root);
  if (!drawer) return;
  requestAnimationFrame(() => { if (drawer.isConnected) drawer.classList.add("show"); });
  $(".scrim", root)?.addEventListener("click", closeOverlay);
  const current = () => drawerGen === state.drawerGeneration && drawer.isConnected;

  let incident;
  try {
    if (incidentId) {
      incident = await api(`/assistant/incidents/${encodeURIComponent(incidentId)}`);
    } else {
      const body = { run_id: runId };
      if (trialId) body.trial_id = trialId;
      if (taskId) body.task_id = taskId;
      if (focus) body.focus = String(focus).slice(0, 1000);
      incident = await api("/assistant/incidents", { method: "POST", body, idempotencyKey: uid() });
    }
  } catch (err) {
    if (!current()) return;
    drawer.innerHTML = `<div class="drawer-head"><div><div class="kicker">Assistant incident</div><h2>Diagnosis unavailable</h2></div><button class="drawer-close" data-close aria-label="Close">×</button></div><div class="drawer-body"><div class="notice danger">${esc(err.message || String(err))}</div><div class="muted small mt-12">No action was executed. Fix the API/assistant configuration and ask again.</div></div>`;
    $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
    return;
  }
  if (!current()) return;
  state.incident.current = incident;

  const render = () => {
    if (!current()) return;
    const tabs = [["diagnosis", "Diagnosis"], ["evidence", "Evidence"], ["actions", `Actions${(incident.diagnosis?.recommended_actions || []).length ? ` (${incident.diagnosis.recommended_actions.length})` : ""}`], ["trace", "Trace"]];
    const fallback = incident.status === "FALLBACK";
    drawer.innerHTML = `
      <div class="drawer-head">
        <div><div class="kicker">Assistant incident</div><h2>${esc(incident.incident_id)}</h2>
          <div class="flex gap-6 mt-8 wrap">${badge(incident.status)}<span class="badge plain">${esc(incident.mode)}</span><span class="badge notice">proposal only</span><span class="badge ${fallback ? "warn" : "pass"}">confidence ${incidentPct(incident.diagnosis?.confidence)}</span></div>
          <div class="muted tiny mt-6">run ${esc(incident.run_id)}${incident.trial_id ? ` · trial ${esc(short(incident.trial_id, 20))}` : ""}${incident.task_id ? ` · task ${esc(incident.task_id)}` : ""} · ${relTime(incident.created_at)}</div>
        </div>
        <button class="drawer-close" data-close aria-label="Close">×</button>
      </div>
      <div class="drawer-tabs">${tabs.map(([id, label]) => `<button class="${state.incident.tab === id ? "active" : ""}" data-incident-tab="${id}">${label}</button>`).join("")}</div>
      <div class="drawer-body">
        <div class="notice info mb-16"><div><strong>Proposal only · no auto-execution.</strong> This diagnosis is stored audit evidence, not an executed repair. Approving a recommendation uses the existing run-actions API and records who approved it.</div></div>
        <div id="incident-body">${state.incident.tab === "evidence" ? incidentEvidenceView(incident) : state.incident.tab === "actions" ? incidentActionsView(incident) : state.incident.tab === "trace" ? '<div id="incident-trace-host"><div class="loading-line"><span class="spinner"></span> loading trace</div></div>' : incidentDiagnosisView(incident)}</div>
      </div>`;
    $$("[data-close]", drawer).forEach((b) => b.addEventListener("click", closeOverlay));
    $$("[data-incident-tab]", drawer).forEach((b) => b.addEventListener("click", () => {
      if (!current()) return;
      state.incident.tab = b.dataset.incidentTab;
      render();
    }));
    $$("[data-incident-approve]", drawer).forEach((b) => b.addEventListener("click", async () => {
      const action = (incident.diagnosis?.recommended_actions || [])[Number(b.dataset.incidentApprove)];
      if (!action) return;
      b.disabled = true;
      const approved = await approveIncidentAction(incident, action);
      if (!current()) return;
      if (approved) {
        try { incident = await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}`); state.incident.current = incident; } catch { /* keep prior view */ }
        render();
        if (state.route === "run" || state.route === "trial") renderRunShell();
      } else b.disabled = false;
    }));
    $("[data-incident-reject]", drawer)?.addEventListener("click", async () => {
      const rejected = await rejectIncident(incident);
      if (!current()) return;
      if (rejected) {
        try { incident = await api(`/assistant/incidents/${encodeURIComponent(incident.incident_id)}`); state.incident.current = incident; } catch { /* keep prior view */ }
        render();
      }
    });
    $("[data-incident-refresh]", drawer)?.addEventListener("click", () => {
      if (current()) askAssistant({ runId: incident.run_id, trialId: incident.trial_id || "", taskId: incident.task_id || "", focus: incident.request?.focus || "" });
    });
    if (state.incident.tab === "trace") loadIncidentTrace(drawer, incident, current);
  };
  render();
}

/* ------------------------------------------------------------------ */
/* run incident list + entry points                                   */
/* ------------------------------------------------------------------ */
function viewAssistantIncidents() {
  return `<div class="flex between center mb-16 wrap gap-12">
    <div><div class="kicker">Assistant incident copilot</div><div class="card-sub">Ask the configured assistant to diagnose this run from a bounded, redacted context. Every result is proposal-only; approval goes through the existing run-actions API and records the approver.</div></div>
    <button class="btn btn-small btn-primary" data-ask-assistant>Ask assistant</button>
  </div>
  <div id="run-incidents-host"><div class="loading-line"><span class="spinner"></span> loading incidents</div></div>`;
}

async function loadRunIncidents(host) {
  const incidentHost = host ? $("#run-incidents-host", host) : null;
  if (!incidentHost) return;
  const runId = state.run?.run_id;
  if (!runId) return;
  try {
    const data = await api(`/assistant/incidents?run_id=${encodeURIComponent(runId)}&limit=50`);
    if (!incidentHost.isConnected) return;
    state.incidents = data.items || [];
    incidentHost.innerHTML = state.incidents.length ? `<div class="grid cols-2">${state.incidents.map((item) => `<div class="card">
      <div class="flex between center wrap gap-8"><div><div class="kicker">${esc(item.mode)}</div><div class="card-sub mono tiny">${esc(item.incident_id)}</div></div>
        <div class="flex gap-6 wrap">${badge(item.status)}<span class="badge notice">proposal only</span></div></div>
      <div class="small mt-8">${esc(item.diagnosis?.summary || "")}</div>
      <div class="muted tiny mt-6">severity ${esc(item.diagnosis?.severity || "info")} · confidence ${incidentPct(item.diagnosis?.confidence)} · ${relTime(item.created_at)}${item.trial_id ? ` · trial ${esc(short(item.trial_id, 16))}` : ""}</div>
      <div class="flex gap-6 mt-10 wrap"><button class="btn btn-small" data-incident-open="${esc(item.incident_id)}">Open diagnosis</button><button class="btn btn-small" data-incident-open="${esc(item.incident_id)}" data-incident-open-tab="trace">Trace</button><button class="btn btn-small" data-ask-assistant>Ask again</button></div>
    </div>`).join("")}</div>` : `<div class="empty"><h3>No incident diagnosis yet</h3><p>Ask the assistant to diagnose this run. The result is a proposal that you review before any action is executed.</p><button class="btn btn-primary" data-ask-assistant>Ask assistant</button></div>`;
    $$("[data-incident-open]", incidentHost).forEach((b) => b.addEventListener("click", () => {
      askAssistant({ runId, incidentId: b.dataset.incidentOpen, initialTab: b.dataset.incidentOpenTab || "diagnosis" });
    }));
    $$("[data-ask-assistant]", incidentHost).forEach((b) => b.addEventListener("click", () => askAssistant({ runId })));
  } catch (err) {
    if (incidentHost.isConnected) incidentHost.innerHTML = `<div class="notice danger"><div>${esc(err.message)}</div></div>`;
  }
}

function bindAskAssistant(root = document) {
  $$("[data-ask-assistant]", root).forEach((b) => {
    if (b.dataset.askBound) return;
    b.dataset.askBound = "1";
    b.addEventListener("click", () => {
      const runId = b.dataset.askRun || state.run?.run_id || "";
      const trialId = b.dataset.askTrial || "";
      askAssistant({ runId, trialId });
    });
  });
}

function renderOnboard(gen = state.generation) {
  const w = state.wizard;
  const app = pageHost(gen);
  if (!app) return;
  const step = w.harness ? (w.harness.status === "frozen" ? 4 : 3) : w.source ? 2 : 1;
  app.innerHTML = `<div class="progress-view">
    <div class="page-head"><div><h1>Check a harness</h1><p class="sub">Optional: <a class="link" href="#/setup">New evaluation</a> does this for you. Use this page to read or edit the manifest yourself.</p></div><a class="btn btn-ghost" href="#/harnesses">All harnesses</a></div>
    <div id="wizard-host">${wizardView(step)}</div>
  </div>`;
  bindWizard(step);
}

function wizardView(step) {
  const w = state.wizard;
  if (w.busy) {
    return `<div class="now" role="status"><span class="spinner" aria-hidden="true"></span><div><strong>${esc(human(w.busyLabel || "working"))}…</strong><span>Cloning, installing and the trial task can take a minute. The logs are kept as evidence.</span></div></div>`;
  }
  if (step === 1) {
    return `<div class="field"><label for="repo-url">Repository URL</label>
        <div class="ask-row"><input id="repo-url" type="text" autocomplete="off" spellcheck="false" placeholder="https://github.com/org/harness" value="${esc(w.repoUrl || "")}" /><button type="button" class="btn btn-primary" id="scan-btn">Scan repository</button></div>
        <div class="hint">An https address or a folder on this computer. <button type="button" class="link link-button" data-fixture>Use the demo harness</button>, no network needed.</div></div>
      <details class="quiet-details"><summary>Advanced</summary>
        <div class="form-row-3 mt-12"><div class="field"><label for="repo-commit">Commit or branch</label><input id="repo-commit" type="text" placeholder="latest" value="${esc(w.commit || "")}" /></div><div class="field"><label for="repo-subdir">Subdirectory</label><input id="repo-subdir" type="text" value="${esc(w.subdir || ".")}" /></div>
        <div class="field"><label for="repo-family">Benchmark family hint</label><select id="repo-family">${SETUP_FAMILIES.map(([value, label]) => `<option value="${value}" ${w.family === value ? "selected" : ""}>${label}</option>`).join("")}</select></div></div>
      </details>
      <details class="quiet-details"><summary>What the scan does</summary>
        <p class="hint mt-8">It copies the exact commit into a sandbox, proposes how to install and run it, then runs nine fixed checks. The manifest is frozen only when every required check passes. The agent cannot edit benchmark tests, the verifier or expected outputs.</p>
        <p class="hint mt-8">Local process mode is not a security boundary; Docker is the isolated runtime, and each report says which was used.</p>
      </details>`;
  }
  const h = w.harness;
  const gates = h.gates || h.gate_report?.checks || [];
  const passed = h.status === "frozen" || h.status === "gated";
  const manifestText = JSON.stringify(h.manifest || {}, null, 2);
  const next = h.status === "frozen"
    ? `<p class="hint">Frozen: it cannot change and a run can cite it.</p><a class="btn btn-primary" href="#/new-run?harness=${encodeURIComponent(h.manifest_id)}&benchmark=${encodeURIComponent(w.benchmark || "")}">Create a run</a>`
    : h.status === "gated"
      ? `<p class="hint">All required checks passed. Freezing records the content hash so a run can use it.</p><button type="button" class="btn btn-primary" id="freeze-btn">Freeze manifest</button>`
      : `<p class="hint">A required check failed. Open it below for its log, then edit the manifest or choose another commit.</p><button type="button" class="btn btn-primary" id="retry-only">Re-run checks</button>`;
  return `
    <div class="now"><div class="grow"><strong>${esc(h.name)} <span class="muted">${esc(h.version)}</span></strong><span>${passed ? "Passed the required checks" : "Blocked by a check"} · ${Math.round((h.confidence || 0) * 100)}% confidence · ${h.manifest?.capabilities?.network ? "uses the network" : "no network"}</span></div>${badge(h.status)}</div>
    ${h.unresolved?.length ? `<div class="notice warn mt-16"><div>${h.unresolved.map(esc).join("<br/>")}</div></div>` : ""}
    ${h.unsupported_reason ? `<div class="notice danger mt-16"><div><strong>Unsupported:</strong> ${esc(h.unsupported_reason)}</div></div>` : ""}
    <div class="mt-16">${next}</div>
    <div class="section-head"><h2>Required checks</h2></div>
    <div class="gate-list">${gates.map((g) => `<button type="button" class="gate-row" data-gate="${esc(g.id || g.gate_id)}" title="Open the check log"><span class="gate-dot ${esc(g.status)}" aria-hidden="true">${g.status === "pass" ? "✓" : g.status === "fail" ? "×" : "·"}</span><span class="grow"><span class="gate-name">${esc(g.id || g.gate_id)} <span class="sr-only">${esc(g.status)}</span>${g.required ? "" : '<span class="faint">(optional)</span>'}</span><span class="gate-detail">${esc(g.detail || "")}</span></span></button>`).join("") || '<div class="muted small">No check report.</div>'}</div>
    <details class="quiet-details" ${w.edit ? "open" : ""}><summary>Manifest</summary>
      <p class="hint mono mt-8">${esc(h.manifest_id)} · ${esc(h.engine || "process")} · ${esc(h.manifest?.headless?.stdin || "closed")} stdin</p>
      <button type="button" class="btn btn-small mt-8" id="edit-manifest">${w.edit ? "Cancel edit" : "Edit JSON"}</button>
      ${w.edit ? `<textarea id="manifest-edit" class="mt-8" spellcheck="false" aria-label="Harness manifest JSON">${esc(manifestText)}</textarea><div class="flex gap-8 mt-8 wrap center"><button type="button" class="btn btn-small" id="retry-gates">Save and re-run checks</button><span class="muted tiny">Your edit is allowed; the agent cannot edit benchmark content.</span></div>` : `<pre class="codeblock mt-8" style="max-height:310px">${esc(manifestText.slice(0, 16000))}</pre>`}
    </details>
    <details class="quiet-details"><summary>Onboarding report</summary><div class="mt-8">${mdToHtml(h.report_md || "")}</div></details>
    <details class="quiet-details"><summary>Source</summary>
      <dl class="facts"><div><dt>Repository</dt><dd>${esc(w.source?.repo_url || "")}</dd></div><div><dt>Commit</dt><dd class="mono">${esc(short(w.source?.commit, 16))}</dd></div><div><dt>License</dt><dd>${esc(w.source?.license || "Unknown")}</dd></div></dl>
      <button type="button" class="btn btn-small mt-8" data-copy="${esc(w.source?.commit || "")}">Copy commit</button>
    </details>
    <a class="btn btn-ghost mt-16" href="#/onboard" id="restart-wizard">Scan another repository</a>`;
}

function bindWizard(step) {
  const w = state.wizard;
  $("[data-fixture]")?.addEventListener("click", () => { $("#repo-url").value = "fixture://demo-harness"; });
  $("#scan-btn")?.addEventListener("click", scanRepo);
  $("#edit-manifest")?.addEventListener("click", () => { w.edit = !w.edit; renderOnboard(); });
  $("#retry-gates")?.addEventListener("click", async () => {
    try {
      const manifest = JSON.parse($("#manifest-edit").value);
      await retryGates(manifest);
    } catch (err) { toast("Manifest is not valid JSON: " + err.message, "error"); }
  });
  $("#retry-only")?.addEventListener("click", () => retryGates(null));
  $("#freeze-btn")?.addEventListener("click", freezeHarness);
  $$("[data-gate]", document).forEach((row) => row.addEventListener("click", async () => {
    try {
      const response = await fetch(`${API}/harnesses/${encodeURIComponent(w.harness.manifest_id)}/gates/${encodeURIComponent(row.dataset.gate)}`);
      const text = await response.text();
      await modal({ title: `Gate ${row.dataset.gate}`, body: `<pre class="codeblock" style="max-height:460px">${esc(text)}</pre>`, confirm: "Close", cancel: "Close" });
    } catch (err) { toast(err.message, "error"); }
  }));
  $("#restart-wizard")?.addEventListener("click", (e) => { e.preventDefault(); state.wizard = { step: 1, source: null, agent: null, harness: null, busy: false, edit: false }; renderOnboard(); });
}

async function scanRepo() {
  const w = state.wizard;
  const gen = state.generation;
  const repo = $("#repo-url").value.trim();
  if (!repo) { toast("Repository URL is required", "error"); return; }
  w.repoUrl = repo; w.commit = $("#repo-commit").value.trim(); w.subdir = $("#repo-subdir").value.trim() || "."; w.family = $("#repo-family").value;
  w.busy = true; w.busyLabel = "cloning and onboarding";
  renderOnboard(gen);
  try {
    const source = await api("/sources", { method: "POST", body: { repo_url: repo, commit: w.commit, subdir: w.subdir }, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.source = source;
    w.busyLabel = "scanning and running gates";
    renderOnboard(gen);
    const scan = await api("/harnesses:scan", { method: "POST", body: { source_id: source.source_id, benchmark_family: w.family, hints: {} }, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.agent = scan;
    const harness = await api(`/harnesses/${encodeURIComponent(scan.harness_id)}`);
    if (!isCurrent(gen)) return;
    w.harness = harness;
    w.busy = false;
    toast(scan.gates_passed ? "Gates passed — review and freeze" : "Onboarding finished with failed gates", scan.gates_passed ? "ok" : "error", 6000);
  } catch (err) {
    if (!isCurrent(gen)) return;
    w.busy = false;
    toast(err.message, "error", 8000);
  }
  if (isCurrent(gen)) renderOnboard(gen);
}

async function retryGates(manifest) {
  const w = state.wizard;
  const gen = state.generation;
  w.busy = true; w.busyLabel = "re-running gates"; renderOnboard(gen);
  try {
    const body = { reason: "manual edit", manifest };
    const harness = await api(`/harnesses/${encodeURIComponent(w.harness.manifest_id)}:retry-gates`, { method: "POST", body, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.harness = harness;
    w.edit = false;
    toast(harness.status === "gated" ? "Gates passed" : "Gates still failing", harness.status === "gated" ? "ok" : "error", 6000);
  } catch (err) { if (isCurrent(gen)) toast(err.message, "error", 7000); }
  if (!isCurrent(gen)) return;
  w.busy = false; renderOnboard(gen);
}

async function freezeHarness() {
  const w = state.wizard;
  const gen = state.generation;
  try {
    const harness = await api(`/harnesses/${encodeURIComponent(w.harness.manifest_id)}:freeze`, { method: "POST", body: { reason: "all required gates passed" }, idempotencyKey: uid() });
    if (!isCurrent(gen)) return;
    w.harness = harness;
    toast("Manifest frozen", "ok");
    renderOnboard(gen);
  } catch (err) { if (isCurrent(gen)) toast(err.message, "error", 7000); }
}

/* ------------------------------------------------------------------ */
/* guided evaluation setup (#/setup)                                  */
/* One page, four answers: harness repository, benchmarks, API key,   */
/* model. Everything else has a default and lives under Advanced.     */
/* ------------------------------------------------------------------ */
// Server-owned setup job phases (benchy/setup.py SETUP_PHASES). The UI never
// invents a phase: it renders session.job.phase from the API. "First trial"
// after them is read from the run the job queued.
const SETUP_PHASE_ORDER = ["resolving", "cloning", "gates", "freeze", "plan", "queued"];
const SETUP_PHASE_LABELS = {
  resolving: "Find the repository and commit",
  cloning: "Download the code",
  gates: "Build and check the harness",
  freeze: "Lock the checked setup",
  plan: "Plan the trials",
  queued: "Queue the run",
};
const SETUP_FAMILIES = [["terminal-bench", "Terminal-Bench"], ["swe-bench", "SWE-bench"], ["custom", "Custom suite"]];
const SETUP_OTHER_MODEL = "__other__";
const SETUP_DEFAULT_USD = 5;
/* Server validation field -> the control that fixes it. */
const SETUP_SERVER_FIELDS = {
  repo_url: "repo", commit: "commit", subdir: "subdir", benchmark_version_ids: "benchmarks",
  task_ids: "benchmarks", scope: "benchmarks", provider: "model", model_ref: "model",
  model_id: "model", base_url: "baseUrl", api_key: "key", api_key_env: "apiKeyEnv",
  max_usd: "spend", trials_per_task: "trials", verification_repeats: "repeats",
  max_prompt_tokens: "maxPrompt", max_completion_tokens: "maxCompletion",
  max_wall_clock_s: "wallClock", concurrency: "concurrency", assistant_harness: "assistant",
};
const SETUP_PROBLEM_TARGETS = {
  repo: "#setup-repo", benchmarks: "input[name=setup-version], input[name=setup-task]", key: "#setup-api-key",
  model: "#setup-model-input, #setup-model-select", baseUrl: "#setup-base-url", apiKeyEnv: "#setup-api-key-env",
  commit: "#setup-commit", subdir: "#setup-subdir", trials: "#setup-trials", repeats: "#setup-repeats",
  spend: "#setup-max-usd", maxPrompt: "#setup-max-prompt", maxCompletion: "#setup-max-completion",
  wallClock: "#setup-wall-clock", concurrency: "#setup-concurrency", assistant: "input[name=setup-assistant]",
};
const SETUP_ADVANCED_PROBLEMS = new Set(["commit", "subdir", "apiKeyEnv", "trials", "repeats", "maxPrompt", "maxCompletion", "wallClock", "concurrency", "assistant"]);

const freshSetupView = () => ({
  sessionId: "", session: null, editMode: false,
  starting: false, creating: false, startError: "", errorFields: {}, problems: {},
  startedAt: 0, poll: null, pollSession: "", resumeError: "", focusTitle: false,
  watchRunId: "", run: null, runEvents: [],
  open: { advanced: false, tasks: false, log: false },
  spendTouched: false, lastUsd: SETUP_DEFAULT_USD, credentialNote: "",
  repoCheck: { loading: false, result: null, error: "" },
  test: { loading: false, result: null, error: "" },
});

function resetSetupState() {
  stopSetupPoll();
  const { options, optionsAt } = state.setup;
  state.setup = { ...freshSetupView(), options, optionsAt, optionsError: "", optionsPromise: null, form: blankSetupForm() };
  ensureSetupDefaults();
}

function ensureSetupDefaults() {
  const s = state.setup;
  const opts = s.options;
  if (!opts) return;
  const form = s.form;
  const providers = opts.providers || [];
  if (!form.provider || !providers.some((p) => p.id === form.provider)) {
    const configured = providers.filter((p) => p.model_count > 0);
    const chosen = configured.find((p) => p.id === "benchy-fake") || configured[0]
      || providers.find((p) => p.id === "openai-compatible") || providers[0];
    form.provider = chosen?.id || "";
  }
  const provider = providers.find((p) => p.id === form.provider);
  const models = provider?.models || [];
  if (!form.modelRef && form.modelMode !== "custom") {
    const preferred = models.find((m) => m.model_id === "fixture-model") || models[0];
    if (preferred) form.modelRef = preferred.ref || preferred.model_id;
    else form.modelMode = "custom";
  }
  if (!form.baseUrl) form.baseUrl = selectedSetupModel()?.base_url || provider?.base_url || "";
  if (!form.benchmarkIds.length && !s.benchmarksTouched && (opts.benchmark_versions || []).length) {
    const versions = opts.benchmark_versions || [];
    // Prefer a healthy Terminal-Bench-style suite for the default fixture/demo
    // harness; the first healthy suite may be patch-mode and not executable by
    // that harness.
    const first = versions.find((v) => v.health === "healthy" && /terminal-bench/i.test(`${v.benchmark_id} ${v.benchmark_name}`))
      || versions.find((v) => v.health === "healthy")
      || versions[0];
    form.benchmarkIds = [first.benchmark_version_id];
  }
  applySpendDefault();
}

/* An unknown price cannot honour a dollar limit, so the default follows the
 * model until the person picks a limit themselves. */
function applySpendDefault() {
  const s = state.setup;
  if (s.spendTouched || !s.options) return;
  s.form.maxUsd = setupPriceStatus() === "UNKNOWN" ? null : SETUP_DEFAULT_USD;
}

function setupFormFromSession(session) {
  const form = blankSetupForm();
  const model = session?.model || {};
  const budget = session?.budget || {};
  form.repoUrl = session?.repo?.repo_url || "";
  form.commit = session?.repo?.commit || "";
  form.subdir = session?.repo?.subdir || ".";
  form.benchmarkIds = [...(session?.benchmark_version_ids || [])];
  form.scope = session?.scope || "full";
  form.taskIds = [...(session?.requested_task_ids || [])];
  form.provider = model.provider || "";
  form.modelRef = model.model_ref || model.model_id || "";
  form.modelMode = (state.setup.options?.models || []).some((item) => item.ref === form.modelRef) ? "configured" : "custom";
  form.baseUrl = model.base_url || "";
  form.apiKeyEnv = model.api_key_env || "";
  form.useEnvKey = Boolean(model.api_key_env);
  form.apiKey = "";
  form.assistantHarness = session?.assistant_harness?.id || "builtin";
  form.trialsPerTask = Number(session?.trials_per_task || 1);
  form.verificationRepeats = Number(session?.verification_repeats || 2);
  form.maxUsd = budget.max_usd ?? null;
  form.maxWallClockS = budget.max_wall_clock_s ?? null;
  form.maxPromptTokens = budget.max_prompt_tokens ?? null;
  form.maxCompletionTokens = budget.max_completion_tokens ?? null;
  return form;
}

function setupProvider() {
  return (state.setup.options?.providers || []).find((p) => p.id === state.setup.form.provider) || null;
}

function setupSelectedVersions() {
  const wanted = new Set(state.setup.form.benchmarkIds || []);
  return (state.setup.options?.benchmark_versions || []).filter((v) => wanted.has(v.benchmark_version_id));
}

function setupVersionTasks() {
  const rows = [];
  setupSelectedVersions().forEach((version) => {
    (version.tasks || []).forEach((task) => {
      rows.push({
        task_id: task.task_id,
        health: task.health || version.health || "unknown",
        verifier_mode: task.verifier_mode || version.verifier_mode,
        benchmark_version_id: version.benchmark_version_id,
        benchmark_name: version.benchmark_name,
      });
    });
  });
  return rows;
}

function setupEstimated() {
  const form = state.setup.form;
  const versions = setupSelectedVersions();
  let taskRows = 0;
  if (form.scope === "subset") {
    const selected = new Set(form.taskIds || []);
    taskRows = setupVersionTasks().filter((row) => selected.has(row.task_id)).length;
  } else {
    taskRows = versions.reduce((n, version) => n + Number(version.task_count || 0), 0);
  }
  const trials = Math.max(1, Number(form.trialsPerTask || 1));
  return { versions: versions.length, tasks: taskRows, trials: taskRows * trials, models: 1 };
}

function selectedSetupModel() {
  const f = state.setup.form;
  if (f.modelMode === "custom") return null;
  const models = state.setup.options?.models || [];
  return models.find((m) => m.ref === f.modelRef) || null;
}

/* KNOWN, KNOWN_FREE or UNKNOWN for the chosen model; never a price of zero by default. */
function setupPriceStatus() {
  const model = selectedSetupModel();
  if (!model) return "UNKNOWN";
  return costStatusOf(model.cost_status, model.price_known === true);
}

function setupUrlIdentity(value) {
  try {
    const url = new URL((value || "").trim());
    return url.protocol + "//" + url.host + url.pathname.replace(/\/+$/, "");
  } catch {
    return (value || "").trim().replace(/\/+$/, "");
  }
}

function setupMatchesSelectedEndpoint() {
  const f = state.setup.form;
  const model = selectedSetupModel();
  return !!model?.endpoint_id && model.provider === f.provider
    && setupUrlIdentity(f.baseUrl || setupProvider()?.base_url) === setupUrlIdentity(model.base_url);
}

function clearSetupCredentials() {
  const f = state.setup.form;
  if (f.apiKey || f.apiKeyEnv) state.setup.credentialNote = "The key was cleared because the destination changed. Enter it again.";
  f.apiKey = "";
  f.apiKeyEnv = "";
  f.useEnvKey = false;
  for (const id of ["#setup-api-key", "#setup-api-key-env"]) {
    if ($(id)) $(id).value = "";
  }
  if ($("#setup-use-env")) $("#setup-use-env").checked = false;
}

function setupConcurrencyPreview() {
  const form = state.setup.form;
  const capacity = state.setup.options?.capacity || {};
  const resolution = capacity.concurrency || {};
  const chosen = form.concurrency === null || form.concurrency === undefined || form.concurrency === ""
    ? null
    : Number(form.concurrency);
  const recommended = Number(resolution.recommended ?? resolution.concurrency ?? capacity.suggested_concurrency ?? 0);
  if (chosen) {
    return {
      value: chosen,
      source: "explicit",
      recommended,
      reason: `explicit choice: ${chosen} concurrent trial(s); the capacity recommendation (${recommended}) is recorded but never applied`,
    };
  }
  return {
    value: Number(resolution.concurrency ?? capacity.suggested_concurrency ?? 0),
    source: resolution.source || "recommended",
    recommended,
    reason: resolution.reason || capacity.suggested_concurrency_reason || "Capacity is read from /setup/options.",
  };
}

function setupNeedsOverrides() {
  const form = state.setup.form;
  const model = selectedSetupModel();
  return form.modelMode === "custom"
    || !model
    || model.provider !== form.provider
    || !setupMatchesSelectedEndpoint()
    || !!form.apiKey
    || (form.useEnvKey && !!form.apiKeyEnv);
}

/* The test-connection button is disabled only when the request has no honest
 * meaning (no provider/model, or a new endpoint without a base URL). A missing
 * key is not disabled: the API probes without Authorization and classifies a
 * 401, which is more useful than hiding the action. */
function setupTestDisabledReason() {
  const f = state.setup.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  if (!f.provider) return "Choose a service first.";
  if (!(model?.model_id || f.modelRef)) return "Enter a model id to test it.";
  if (f.useEnvKey && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(f.apiKeyEnv || "")) {
    return "Enter a valid environment variable name, or untick the environment option.";
  }
  if (!model?.endpoint_id && !(f.baseUrl || provider?.base_url)) {
    return "Enter the server address to test it.";
  }
  return "";
}

function setupConnectionPayload() {
  const f = state.setup.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  const body = {
    provider: f.provider,
    model_id: model?.model_id || f.modelRef,
    timeout_s: 10,
  };
  if (setupMatchesSelectedEndpoint() && f.modelMode === "configured") body.endpoint_id = model.endpoint_id;
  if (!body.endpoint_id) body.base_url = f.baseUrl || provider?.base_url || "";
  if (f.useEnvKey) body.api_key_env = f.apiKeyEnv;
  else if (f.apiKey) body.api_key = f.apiKey;
  return body;
}

function setupTestNotice() {
  const test = state.setup.test || {};
  if (test.loading) {
    return `<div class="notice info" id="setup-test-status" role="status"><div><span class="spinner"></span> Testing the model list and one short reply…</div></div>`;
  }
  if (test.error) {
    return `<div class="notice danger" id="setup-test-status" role="alert"><div><strong>Connection test could not run.</strong><div class="mt-4">${esc(test.error)}</div></div></div>`;
  }
  const r = test.result;
  if (!r) return "";
  const cls = r.ok ? (r.verdict === "warn" ? "warn" : "ok") : "danger";
  const keyLabel = r.key?.present
    ? (r.key.source === "pasted" ? "pasted key used for this test only" : `key source ${r.key.source}`)
    : "no key (unauthenticated probe)";
  return `<div class="notice ${cls}" id="setup-test-status" role="status">
    <div>
      <strong>${esc(r.title || (r.ok ? "Connection OK" : "Connection failed"))}</strong>
      <div class="mt-4">${esc(r.detail || "")}</div>
      ${r.action ? `<div class="mt-4"><strong>Next:</strong> ${esc(r.action)}</div>` : ""}
      <div class="muted tiny mt-4">${esc(r.provider || "")} · ${esc(r.model_id || "")} · ${esc(r.base_url || "")} · ${esc(keyLabel)}${r.http_status ? ` · HTTP ${esc(String(r.http_status))}` : ""}${r.failure_class ? ` · ${esc(r.failure_class)}` : ""}</div>
      ${(r.warnings || []).length ? `<ul class="mt-4">${r.warnings.map((warning) => `<li>${esc(warning)}</li>`).join("")}</ul>` : ""}
    </div>
  </div>`;
}

function setupWarnings() {
  const form = state.setup.form;
  const assistant = (state.setup.options?.assistant_harnesses || []).find((a) => a.id === form.assistantHarness);
  const warnings = [];
  if (assistant && (assistant.available === false || !(assistant.available ?? assistant.installed))) warnings.push(`${assistant.unavailable_reason || assistant.label + " is not installed on this host."} Onboarding will record the selection and use the deterministic scanner.`);
  setupSelectedVersions().forEach((version) => {
    if (version.health && version.health !== "healthy") warnings.push(`${version.benchmark_name} @${version.version} is marked ${version.health}; some of its tasks may be excluded, with evidence.`);
  });
  return warnings;
}

/* ---- validation -------------------------------------------------- */
function setupRepoProblem(f) {
  if (!f.repoUrl) return "Enter the repository address: an https URL, or a folder path on this computer.";
  if (f.repoUrl.startsWith("http://")) return "Only https:// addresses work. Change http:// to https://.";
  if (f.repoUrl.startsWith("git@")) return "SSH addresses are not supported. Use the https:// address, or a folder path.";
  if (!/^(fixture:\/\/|https:\/\/|file:\/\/|\/|\.\/|\.\.\/|~\/)/.test(f.repoUrl)) return "That is not an address Benchy can open. Start it with https://, file://, /, ./, ../ or ~/.";
  if (f.repoUrl.startsWith("fixture://") && !f.repoUrl.slice("fixture://".length).trim()) return "Name the sample, for example fixture://demo-harness.";
  return "";
}

function setupProblems() {
  const f = state.setup.form;
  const provider = setupProvider();
  const problems = {};
  const add = (key, message) => { if (message && !problems[key]) problems[key] = message; };
  add("repo", setupRepoProblem(f));
  if ((f.subdir || "").startsWith("/") || (f.subdir || "").split("/").includes("..")) add("subdir", "Use a folder inside the repository, without a leading / or '..'.");
  if (!f.benchmarkIds.length) add("benchmarks", "Choose at least one benchmark.");
  else if (f.scope === "subset" && !f.taskIds.length) add("benchmarks", "Choose at least one task.");
  if (!f.provider) add("model", "Choose a service.");
  if (!f.modelRef) add("model", "Enter the model id, for example vendor/model.");
  if (f.useEnvKey && !/^[A-Za-z_][A-Za-z0-9_]*$/.test(f.apiKeyEnv || "")) add("apiKeyEnv", "Enter a variable name such as OPENROUTER_API_KEY.");
  if (!selectedSetupModel()) {
    if (!f.baseUrl && !provider?.base_url) add("baseUrl", "Enter the server address, for example https://api.example.com/v1.");
    else if (f.baseUrl && !/^(https?:\/\/|fake:\/\/)/.test(f.baseUrl)) add("baseUrl", "The address must start with https:// or http://.");
  }
  const whole = (value, min, max) => Number.isInteger(Number(value)) && Number(value) >= min && Number(value) <= max;
  if (!whole(f.trialsPerTask, 1, 50)) add("trials", "Enter a whole number from 1 to 50.");
  if (!whole(f.verificationRepeats, 1, 10)) add("repeats", "Enter a whole number from 1 to 10.");
  if (f.maxUsd !== null && !(Number(f.maxUsd) >= 0)) add("spend", "Enter an amount of 0 or more, or choose no dollar limit.");
  else if (f.maxUsd === 0 && (setupPriceStatus() !== "KNOWN_FREE" || f.assistantHarness !== "builtin")) add("spend", "$0 only works with a known-free model and the built-in assistant. Raise the limit or choose no dollar limit.");
  for (const [key, value] of [["maxPrompt", f.maxPromptTokens], ["maxCompletion", f.maxCompletionTokens]]) {
    if (value !== null && (!Number.isSafeInteger(value) || value < 1)) add(key, "Enter a positive whole number, or leave it blank.");
  }
  if (f.maxWallClockS !== null && f.maxWallClockS !== undefined && !(Number(f.maxWallClockS) >= 1 && Number(f.maxWallClockS) <= 604800)) add("wallClock", "Enter 1 to 604800 seconds.");
  if (f.concurrency !== null && f.concurrency !== undefined && !whole(f.concurrency, 1, 64)) add("concurrency", "Enter 1 to 64, or leave it blank to use the recommended number.");
  return problems;
}

function applyServerFields(err, fields) {
  const s = state.setup;
  s.problems = {};
  for (const [name, value] of Object.entries(fields || {})) {
    const key = SETUP_SERVER_FIELDS[name];
    if (key) s.problems[key] = err ? `${err}` : String(value);
  }
  if (Object.keys(s.problems).some((key) => SETUP_ADVANCED_PROBLEMS.has(key))) s.open.advanced = true;
}

function setupProblem(key) {
  const message = state.setup.problems[key];
  return `<p class="problem" id="setup-problem-${key}" role="alert"${message ? "" : " hidden"}>${esc(message || "")}</p>`;
}

const setupInvalid = (key) => (state.setup.problems[key] ? `aria-invalid="true" aria-describedby="setup-problem-${key}"` : "");

function focusSetupProblem() {
  const key = Object.keys(SETUP_PROBLEM_TARGETS).find((name) => state.setup.problems[name]);
  if (!key) return;
  const target = $(SETUP_PROBLEM_TARGETS[key]) || $(`#setup-problem-${key}`);
  target?.focus({ preventScroll: true });
  target?.scrollIntoView({ block: "center" });
}

/* ---- the form ---------------------------------------------------- */
function setupStateLine(tone, text) {
  return `<span class="state-mark ${tone}" aria-hidden="true"></span><span>${esc(text)}</span>`;
}

function setupRepoState() {
  const s = state.setup;
  const check = s.repoCheck;
  const url = s.form.repoUrl;
  if (!url) return setupStateLine("idle", "Nothing entered yet.");
  if (check.loading) return `<span class="spinner"></span><span>Checking the repository…</span>`;
  if (check.error) return setupStateLine("bad", `Could not open it: ${check.error}`);
  if (check.result) {
    const r = check.result;
    return setupStateLine("ok", `Reachable · commit ${short(r.commit || "", 12) || "HEAD"}${r.license ? ` · license ${r.license}` : ""}`);
  }
  if (setupRepoProblem(s.form)) return setupStateLine("idle", "Not checked.");
  return setupStateLine("idle", "Not checked yet. Start checks it.");
}

function setupBenchmarkState() {
  const est = setupEstimated();
  if (!est.versions) return setupStateLine("warn", "No benchmark chosen.");
  const names = setupSelectedVersions().map((v) => v.benchmark_name);
  const from = names.length === 1 ? names[0] : `${names.length} benchmarks`;
  if (!est.tasks) return setupStateLine("warn", "No tasks chosen.");
  return setupStateLine("ok", `${fmtNum(est.tasks)} ${est.tasks === 1 ? "task" : "tasks"} chosen from ${from}${state.setup.form.scope === "subset" ? " (some left out)" : ""}.`);
}

function setupKeyPresent() {
  return Boolean(setupProvider()?.key_present || selectedSetupModel()?.key_present);
}

function setupKeyState() {
  const s = state.setup;
  const f = s.form;
  if (setupProvider()?.id === "benchy-fake") return setupStateLine("ok", "No key needed. The sample models run on this computer.");
  if (f.useEnvKey) return setupStateLine(f.apiKeyEnv ? "ok" : "warn", f.apiKeyEnv ? `Read from the variable ${f.apiKeyEnv} on the Benchy server.` : "Name the environment variable under Advanced.");
  if (f.apiKey) return setupStateLine("ok", "Key entered: provided (write-only). It is never shown again.");
  if (s.credentialNote) return setupStateLine("warn", s.credentialNote);
  if (setupKeyPresent()) return setupStateLine("ok", "A key is already saved. Leave this blank to use it.");
  return setupStateLine("warn", "No key yet. Paste one if this service needs it.");
}

function setupModelState() {
  const model = selectedSetupModel();
  const status = setupPriceStatus();
  if (!state.setup.form.modelRef) return setupStateLine("warn", "No model chosen.");
  if (status === "UNKNOWN") return setupStateLine("warn", "Price unknown. Cost will show as Unknown, not $0, and token limits apply.");
  if (status === "KNOWN_FREE") return setupStateLine("ok", "Known free: $0.00 is the real price.");
  return setupStateLine("ok", `Price known: ${fmtMoney(model.input_per_1m)} input, ${fmtMoney(model.output_per_1m)} output per 1M tokens.`);
}

const setupTokens = (value, fallback) => {
  const n = Number(value || fallback);
  if (n >= 1e6) return `${+(n / 1e6).toFixed(2)}M`;
  return n >= 1000 ? `${+(n / 1000).toFixed(1)}k` : String(n);
};

function setupTokenSummary() {
  const f = state.setup.form;
  return `${setupTokens(f.maxPromptTokens, 2000000)} input and ${setupTokens(f.maxCompletionTokens, 200000)} output tokens`;
}

function setupAdvancedSummary() {
  const f = state.setup.form;
  const concurrency = setupConcurrencyPreview();
  const assistant = (state.setup.options?.assistant_harnesses || []).find((a) => a.id === f.assistantHarness);
  return [
    f.commit ? `commit ${short(f.commit, 12)}` : "latest commit",
    f.subdir && f.subdir !== "." ? `folder ${f.subdir}` : "root folder",
    `${Number(f.trialsPerTask || 1)} trial per task`,
    `${fmtNum(concurrency.value)} at once`,
    `${Math.round(Number(f.maxWallClockS || 3600) / 60)} min max`,
    assistant?.builtin ? "built-in assistant" : (assistant?.label || f.assistantHarness),
  ].join(" · ");
}

function setupCountView() {
  const est = setupEstimated();
  const per = Number(state.setup.form.trialsPerTask || 1);
  return `<strong>${fmtNum(est.trials)}</strong> <span>${est.trials === 1 ? "trial" : "trials"}</span>
    <small>${fmtNum(est.tasks)} ${est.tasks === 1 ? "task" : "tasks"} × 1 model × ${fmtNum(per)} ${per === 1 ? "run" : "runs"} each</small>`;
}

function setupSpendNote() {
  const f = state.setup.form;
  const unknown = setupPriceStatus() === "UNKNOWN";
  if (unknown && f.maxUsd !== null) return `<p class="spend-note warn">This model's price is unknown, so a dollar limit cannot be enforced. Choose token limits.</p>`;
  if (unknown) return `<p class="spend-note">Price unknown, so token limits stop the run: ${esc(setupTokenSummary())}.</p>`;
  if (f.maxUsd === null) return `<p class="spend-note">The run stops at ${esc(setupTokenSummary())}.</p>`;
  return `<p class="spend-note">Also capped at ${esc(setupTokenSummary())}.</p>`;
}

function setupSummaryView() {
  const s = state.setup;
  const f = s.form;
  const editing = Boolean(s.editMode && s.sessionId);
  const count = Object.keys(s.problems).length;
  const warnings = setupWarnings();
  return `<div class="start-count" id="setup-count">${setupCountView()}</div>
    <fieldset class="spend">
      <legend>Spend limit</legend>
      <label class="check"><input type="radio" name="setup-spend" id="setup-spend-usd" value="usd" ${f.maxUsd !== null ? "checked" : ""} /><span class="name">Dollar limit</span></label>
      <div class="money${f.maxUsd === null ? " off" : ""}"><span aria-hidden="true">$</span><input id="setup-max-usd" type="number" min="0" step="any" aria-label="Dollar limit in US dollars" value="${f.maxUsd ?? s.lastUsd}" ${f.maxUsd === null ? "disabled" : ""} ${setupInvalid("spend")} /></div>
      <label class="check"><input type="radio" name="setup-spend" id="setup-spend-tokens" value="tokens" ${f.maxUsd === null ? "checked" : ""} /><span class="name">No dollar limit, token limits only</span></label>
      <div id="setup-spend-note">${setupSpendNote()}</div>
      ${setupProblem("spend")}
    </fieldset>
    ${warnings.length ? `<div class="notice warn"><div>${warnings.map(esc).join("<br/>")}</div></div>` : ""}
    <div id="setup-alert">${s.startError && !count ? `<div class="notice danger" role="alert"><div><strong>Could not start.</strong> ${esc(s.startError)}</div></div>` : ""}
    ${count ? `<div class="notice danger" role="alert"><div><strong>${count === 1 ? "One thing needs fixing." : `${count} things need fixing.`}</strong> <button type="button" class="link link-button" data-setup-jump>Show me</button></div></div>` : ""}</div>
    <button type="button" class="btn btn-primary btn-wide btn-start" data-setup-start ${s.starting ? "disabled" : ""}>${editing ? "Save & start" : "Start evaluation"}</button>
    ${editing ? `<button type="button" class="btn btn-wide" data-setup-save ${s.starting ? "disabled" : ""}>Save draft</button>` : ""}
    <p class="start-note">Start returns immediately: the worker takes over, so you can close this page.</p>`;
}

function setupRepoSection() {
  const f = state.setup.form;
  return `<div class="ask-row">
      <label class="sr-only" for="setup-repo">Repository address or folder</label>
      <input id="setup-repo" type="text" autocomplete="off" spellcheck="false" placeholder="https://github.com/org/harness" value="${esc(f.repoUrl)}" ${setupInvalid("repo")} />
      <button type="button" class="btn" data-setup-check ${state.setup.repoCheck.loading ? "disabled" : ""}>Check</button>
    </div>
    <p class="ask-state" id="setup-repo-state" role="status">${setupRepoState()}</p>
    ${setupProblem("repo")}
    <p class="hint">An https address or a folder on this computer; nothing is written to it. No repository handy? <button type="button" class="link link-button" data-setup-fixture>Use fixture://demo-harness</button>, no network needed.</p>`;
}

function setupBenchmarkSection() {
  const s = state.setup;
  const f = s.form;
  const versions = s.options?.benchmark_versions || [];
  const selected = new Set(f.benchmarkIds);
  const chosen = setupSelectedVersions();
  const picked = new Set(f.scope === "subset" ? f.taskIds : setupVersionTasks().map((task) => task.task_id));
  if (!versions.length) return `<div class="workspace-empty">No benchmarks are registered yet. <a class="link" href="#/benchmarks">Add one</a>.</div>${setupProblem("benchmarks")}`;
  return `<div class="pick-list" role="group" aria-label="Benchmarks">
      ${versions.map((version) => `<label class="check pick${selected.has(version.benchmark_version_id) ? " on" : ""}">
        <input type="checkbox" name="setup-version" value="${esc(version.benchmark_version_id)}" ${selected.has(version.benchmark_version_id) ? "checked" : ""} ${setupInvalid("benchmarks")} />
        <span class="pick-name">${esc(version.benchmark_name)} <span class="muted">@${esc(version.version)}</span></span>
        <span class="pick-meta">${fmtNum(version.task_count)} tasks${version.health && version.health !== "healthy" ? ` · ${esc(human(version.health))}` : ""}</span>
      </label>`).join("")}
    </div>
    <p class="ask-state" id="setup-benchmark-state" role="status">${setupBenchmarkState()}</p>
    ${setupProblem("benchmarks")}
    ${chosen.length ? `<details class="quiet-details" data-setup-open="tasks" ${s.open.tasks ? "open" : ""}><summary>Choose individual tasks</summary>
      <div class="flex gap-8 mt-8"><button type="button" class="btn btn-small" data-setup-tasks-all>Select all</button><button type="button" class="btn btn-small" data-setup-tasks-none>Clear</button></div>
      <div class="task-scroll">${chosen.map((version) => `<div class="task-group-head"><span>${esc(version.benchmark_name)} @${esc(version.version)} · ${esc(version.verifier_mode)} verifier · ${esc(version.license || "license unknown")}</span></div>
        ${(version.tasks || []).map((task) => `<label class="check"><input type="checkbox" name="setup-task" id="setup-task-${esc(version.benchmark_version_id)}-${esc(task.task_id)}" value="${esc(task.task_id)}" ${picked.has(task.task_id) ? "checked" : ""} /><span class="grow"><span class="name">${esc(task.task_id)}</span></span>${task.health && task.health !== "healthy" ? badge(task.health) : ""}</label>`).join("")}`).join("")}
      </div></details>` : ""}`;
}

function setupKeySection() {
  const s = state.setup;
  const f = s.form;
  const providers = s.options?.providers || [];
  const provider = setupProvider();
  const fake = provider?.id === "benchy-fake";
  const needsAddress = provider && !provider.base_url;
  return `<div class="ask-grid${fake ? " single" : ""}">
      <div class="field"><label for="setup-provider">Service</label>
        <select id="setup-provider">${providers.map((p) => `<option value="${esc(p.id)}" ${f.provider === p.id ? "selected" : ""}>${esc(p.label)}${p.key_present ? " · key saved" : ""}</option>`).join("")}</select></div>
      ${needsAddress ? `<div class="field"><label for="setup-base-url">Server address</label><input id="setup-base-url" type="url" autocomplete="off" spellcheck="false" placeholder="https://api.example.com/v1" value="${esc(f.baseUrl)}" ${setupInvalid("baseUrl")} />${setupProblem("baseUrl")}</div>` : ""}
      ${fake || f.useEnvKey ? "" : `<div class="field"><label for="setup-api-key">API key</label><input id="setup-api-key" type="password" autocomplete="new-password" spellcheck="false" placeholder="${f.apiKey ? "entered, not displayed" : setupKeyPresent() ? "saved, not displayed" : "paste your key"}" value="" ${setupInvalid("key")} /></div>`}
    </div>
    <p class="ask-state" id="setup-key-state" role="status">${setupKeyState()}</p>
    ${setupProblem("key")}
    ${fake ? "" : `<p class="hint">Saved in a file only your account can read. Never shown, logged or included in a run.</p>`}`;
}

function setupModelSection() {
  const s = state.setup;
  const f = s.form;
  const models = setupProvider()?.models || [];
  const custom = f.modelMode === "custom" || !models.length;
  const reason = setupTestDisabledReason();
  return `<div class="ask-row">
      ${models.length ? `<select id="setup-model-select" aria-label="Model" ${setupInvalid("model")}>${models.map((m) => `<option value="${esc(m.ref)}" ${!custom && f.modelRef === m.ref ? "selected" : ""}>${esc(m.model_label || m.model_id)}</option>`).join("")}<option value="${SETUP_OTHER_MODEL}" ${custom ? "selected" : ""}>Another model…</option></select>` : ""}
      ${custom ? `<input id="setup-model-input" type="text" aria-label="Model id" autocomplete="off" spellcheck="false" placeholder="vendor/model" value="${esc(f.modelRef)}" ${setupInvalid("model")} />` : ""}
      <button type="button" class="btn" data-setup-test ${s.test.loading || reason ? "disabled" : ""}>${s.test.loading ? "Testing…" : "Test connection"}</button>
    </div>
    <p class="ask-state" id="setup-model-state" role="status">${setupModelState()}</p>
    ${setupProblem("model")}
    <p class="hint" id="setup-test-reason"${reason ? "" : " hidden"}>${esc(reason)}</p>
    ${setupTestNotice()}`;
}

function setupNumberField(id, key, label, value, attrs, hint = "") {
  return `<div class="field"><label for="${id}">${label}</label><input id="${id}" type="number" ${attrs} value="${esc(value ?? "")}" ${setupInvalid(key)} />${hint ? `<div class="hint">${hint}</div>` : ""}${setupProblem(key)}</div>`;
}

function setupAdvancedSection() {
  const s = state.setup;
  const f = s.form;
  const provider = setupProvider();
  const model = selectedSetupModel();
  const concurrency = setupConcurrencyPreview();
  const capacity = s.options?.capacity;
  const assistants = s.options?.assistant_harnesses || [];
  const selected = assistants.find((a) => a.id === f.assistantHarness);
  const selectedAvailable = selected ? (selected.available ?? selected.installed) : false;
  const selectedReason = selected?.unavailable_reason || selected?.selection_hint || "Not installed on the API host.";
  return `<summary><span class="advanced-title">Advanced</span><span class="advanced-summary" id="setup-advanced-summary">${esc(setupAdvancedSummary())}</span></summary>
    <div class="advanced-body">
      <h3>Source</h3>
      <div class="form-row-3">
        <div class="field"><label for="setup-commit">Commit or branch</label><input id="setup-commit" type="text" autocomplete="off" spellcheck="false" placeholder="latest" value="${esc(f.commit)}" ${setupInvalid("commit")} />${setupProblem("commit")}</div>
        <div class="field"><label for="setup-subdir">Subdirectory</label><input id="setup-subdir" type="text" autocomplete="off" spellcheck="false" value="${esc(f.subdir || ".")}" ${setupInvalid("subdir")} />${setupProblem("subdir")}</div>
        <div class="field"><label for="setup-family">Benchmark family hint</label><select id="setup-family">${SETUP_FAMILIES.map(([value, label]) => `<option value="${value}" ${f.benchmarkFamily === value ? "selected" : ""}>${label}</option>`).join("")}</select></div>
      </div>
      <h3>Run</h3>
      <div class="form-row-3">
        ${setupNumberField("setup-trials", "trials", "Trials per task", f.trialsPerTask, 'min="1" max="50"')}
        ${setupNumberField("setup-repeats", "repeats", "Verifier repeats", f.verificationRepeats, 'min="1" max="10"')}
        ${setupNumberField("setup-concurrency", "concurrency", "Trials at once", f.concurrency, `min="1" max="64" placeholder="${fmtNum(concurrency.recommended || concurrency.value)} recommended"`)}
      </div>
      <details class="quiet-details"><summary>How trials at once is chosen</summary><p class="hint">${esc(concurrency.reason)}</p></details>
      ${capacity ? `<p class="hint">This machine: ${esc(capacity.runtime)}${capacity.isolated ? ", isolated" : ", local process (not a security boundary)"} · ${capacity.docker_reachable ? "Docker reachable" : "Docker unavailable"}. No fake data: these values come from the API.</p>` : ""}
      <h3>Limits</h3>
      <div class="form-row-3">
        ${setupNumberField("setup-max-prompt", "maxPrompt", "Input token limit", f.maxPromptTokens, 'min="1" placeholder="2,000,000"')}
        ${setupNumberField("setup-max-completion", "maxCompletion", "Output token limit", f.maxCompletionTokens, 'min="1" placeholder="200,000"')}
        ${setupNumberField("setup-wall-clock", "wallClock", "Time limit (seconds)", f.maxWallClockS || 3600, 'min="1" max="604800"')}
      </div>
      <h3>Connection</h3>
      ${provider && provider.base_url && !model ? `<div class="field"><label for="setup-base-url">Server address</label><input id="setup-base-url" type="url" autocomplete="off" spellcheck="false" value="${esc(f.baseUrl || provider.base_url)}" ${setupInvalid("baseUrl")} />${setupProblem("baseUrl")}</div>` : ""}
      <label class="check"><input type="checkbox" id="setup-use-env" ${f.useEnvKey ? "checked" : ""} /><span><span class="name">Read the key from an environment variable</span><span class="meta">The Benchy server reads it when needed; nothing is written to disk.</span></span></label>
      ${f.useEnvKey ? `<div class="field mt-12"><label for="setup-api-key-env">Environment variable name</label><input id="setup-api-key-env" type="text" autocomplete="off" spellcheck="false" placeholder="OPENROUTER_API_KEY" value="${esc(f.apiKeyEnv)}" ${setupInvalid("apiKeyEnv")} /><div class="hint">The name only, never the secret value.</div>${setupProblem("apiKeyEnv")}</div>` : ""}
      ${model?.endpoint_id && provider?.id !== "benchy-fake" ? `<div class="flex between center wrap gap-8 mt-12"><div><div class="kicker">Saved key</div><div class="hint">Replace uses the key entered above. Delete removes the saved reference and its file.</div></div><div class="flex gap-6 wrap"><button type="button" class="btn btn-small" data-setup-rotate-key ${f.useEnvKey && !f.apiKeyEnv && !f.apiKey ? "disabled" : ""}>Replace saved key</button><button type="button" class="btn btn-small btn-ghost" data-setup-delete-key ${setupKeyPresent() ? "" : "disabled"}>Delete saved key</button></div></div>` : ""}
      <h3 id="setup-assistant-title">Setup assistant</h3>
      <p class="hint">It reads the repository and proposes how to install and run it. It cannot edit tests, the verifier or expected outputs; nine fixed checks decide.</p>
      <div class="choice-list" role="radiogroup" aria-labelledby="setup-assistant-title">${assistants.map((a) => {
        const available = a.available ?? a.installed;
        return `<label class="check"><input type="radio" name="setup-assistant" id="setup-assistant-${esc(a.id)}" value="${esc(a.id)}" ${f.assistantHarness === a.id ? "checked" : ""} /><span class="grow"><span class="name">${esc(a.label)}</span><span class="meta">${available ? (a.builtin ? "Built in" : "Installed on the Benchy server") : esc(a.unavailable_reason || a.selection_hint || "Not installed on the API host.")}</span></span></label>`;
      }).join("")}</div>
      ${setupProblem("assistant")}
      ${selected && !selectedAvailable ? `<div class="notice warn mt-12" role="status"><div><strong>Assistant unavailable — deterministic fallback.</strong> ${esc(selectedReason)} Benchy records the selection and uses the deterministic scanner, then runs the same nine gates. No assistant command runs and no model capability is claimed.${selected.fallback ? ` <span class="mono small">fallback: ${esc(selected.fallback)}</span>` : ""}</div></div>` : ""}
      <h3>Other ways in</h3>
      <p class="hint"><a class="link" href="#/onboard">Check a harness by hand</a> to edit its manifest, or <a class="link" href="#/handoff">use the API handoff</a> to compare several models in one run.</p>
    </div>`;
}

function setupAsk(number, id, title, body) {
  return `<section class="ask" aria-labelledby="${id}">
    <h2 id="${id}"><span class="ask-n" aria-hidden="true">${number}</span>${title}</h2>
    <div class="ask-body">${body}</div>
  </section>`;
}

/* Rebuilding the form keeps keyboard focus (and the caret) where it was. */
function keepFocus(render) {
  const active = document.activeElement;
  const app = $("#app");
  let selector = "";
  if (active && app?.contains(active)) {
    if (active.id) selector = `#${CSS.escape(active.id)}`;
    else if (active.name) selector = `[name="${CSS.escape(active.name)}"][value="${CSS.escape(active.value)}"]`;
    else {
      const data = Array.from(active.attributes).find((a) => a.name.startsWith("data-"));
      if (data) selector = `[${data.name}="${CSS.escape(data.value)}"]`;
      else if (active.tagName === "SUMMARY") selector = `[data-setup-open="${CSS.escape(active.parentElement.dataset.setupOpen || "")}"] > summary`;
    }
  }
  const caret = selector && typeof active.selectionStart === "number" ? [active.selectionStart, active.selectionEnd] : null;
  const y = window.scrollY;
  render();
  if (!selector) return;
  const next = $(selector);
  if (!next) return;
  next.focus({ preventScroll: true });
  if (caret) { try { next.setSelectionRange(...caret); } catch { /* not a text control */ } }
  window.scrollTo({ top: y, behavior: "instant" });
}

function renderSetupForm(gen) {
  const s = state.setup;
  const app = pageHost(gen);
  if (!app) return;
  const editing = Boolean(s.editMode && s.sessionId);
  keepFocus(() => {
    app.innerHTML = `
      <div class="page-head">
        <div><h1 id="setup-panel-title" tabindex="-1">${editing ? "Edit saved setup" : "New evaluation"}</h1>
        <p class="sub">${editing ? "The same saved session is updated in place, revalidated and audited." : "Four answers. Everything else has a working default."}</p></div>
        <div class="flex gap-8 wrap">${editing ? '<button type="button" class="btn" data-setup-cancel-edit>Stop editing</button>' : ""}</div>
      </div>
      <div class="setup-layout">
        <div class="setup-main">
          ${setupAsk(1, "ask-repo", "Harness repository", setupRepoSection())}
          ${setupAsk(2, "ask-benchmarks", "Benchmarks", setupBenchmarkSection())}
          ${setupAsk(3, "ask-key", "API key", setupKeySection())}
          ${setupAsk(4, "ask-model", "Model", setupModelSection())}
          <details class="advanced" data-setup-open="advanced" ${s.open.advanced ? "open" : ""}>${setupAdvancedSection()}</details>
        </div>
        <aside class="setup-aside" aria-label="Summary and start"><div class="start-card" id="setup-summary">${setupSummaryView()}</div></aside>
      </div>`;
    bindSetupForm(gen);
  });
  if (s.focusTitle) {
    s.focusTitle = false;
    requestAnimationFrame(() => $("#setup-panel-title")?.focus());
  }
}

/* Typing updates only the words around the fields, never the field itself. */
function refreshSetupDerived() {
  const set = (selector, html) => { const node = $(selector); if (node) node.innerHTML = html; };
  set("#setup-repo-state", setupRepoState());
  set("#setup-benchmark-state", setupBenchmarkState());
  set("#setup-key-state", setupKeyState());
  set("#setup-model-state", setupModelState());
  set("#setup-count", setupCountView());
  set("#setup-spend-note", setupSpendNote());
  const summary = $("#setup-advanced-summary");
  if (summary) summary.textContent = setupAdvancedSummary();
  const reason = setupTestDisabledReason();
  const button = $("[data-setup-test]");
  if (button) button.disabled = Boolean(reason);
  const note = $("#setup-test-reason");
  if (note) { note.textContent = reason; note.hidden = !reason; }
  $$(".problem").forEach((node) => {
    const key = node.id.replace("setup-problem-", "");
    if (state.setup.problems[key]) return;
    node.hidden = true;
    const target = SETUP_PROBLEM_TARGETS[key] && $(SETUP_PROBLEM_TARGETS[key]);
    target?.removeAttribute("aria-invalid");
  });
  if (!Object.keys(state.setup.problems).length && !state.setup.startError) set("#setup-alert", "");
}

function captureSetupForm() {
  const s = state.setup;
  const f = s.form;
  const value = (id) => $(id)?.value.trim();
  const number = (id, current) => ($(id) ? ($(id).value === "" ? null : Number($(id).value)) : current);
  if ($("#setup-repo")) f.repoUrl = value("#setup-repo");
  if ($("#setup-commit")) f.commit = value("#setup-commit");
  if ($("#setup-subdir")) f.subdir = value("#setup-subdir") || ".";
  if ($("#setup-family")) f.benchmarkFamily = $("#setup-family").value;
  if ($("#setup-provider")) f.provider = $("#setup-provider").value;
  if ($("#setup-model-input")) f.modelRef = value("#setup-model-input");
  else if ($("#setup-model-select")) f.modelRef = $("#setup-model-select").value;
  if ($("#setup-base-url")) {
    const next = value("#setup-base-url");
    if (setupUrlIdentity(next) !== setupUrlIdentity(f.baseUrl)) clearSetupCredentials();
    f.baseUrl = next;
  }
  if ($("#setup-api-key")) {
    const typed = $("#setup-api-key").value;
    if (typed) { f.apiKey = typed; s.credentialNote = ""; }
  }
  if ($("#setup-api-key-env")) f.apiKeyEnv = value("#setup-api-key-env");
  if ($("#setup-use-env")) f.useEnvKey = $("#setup-use-env").checked;
  if ($("#setup-trials")) f.trialsPerTask = Number($("#setup-trials").value || 1);
  if ($("#setup-repeats")) f.verificationRepeats = Number($("#setup-repeats").value || 2);
  if ($("#setup-spend-tokens")) {
    if ($("#setup-spend-tokens").checked) f.maxUsd = null;
    else if ($("#setup-max-usd") && !$("#setup-max-usd").disabled) {
      const typed = $("#setup-max-usd").value;
      f.maxUsd = typed === "" ? NaN : Number(typed);
      if (typed !== "") s.lastUsd = f.maxUsd;
    }
  }
  f.maxPromptTokens = number("#setup-max-prompt", f.maxPromptTokens);
  f.maxCompletionTokens = number("#setup-max-completion", f.maxCompletionTokens);
  f.maxWallClockS = number("#setup-wall-clock", f.maxWallClockS);
  f.concurrency = number("#setup-concurrency", f.concurrency);
}

function resetSetupTest() {
  state.setup.test = { loading: false, result: null, error: "" };
}

function resetRepoCheck() {
  state.setup.repoCheck = { loading: false, result: null, error: "" };
}

async function checkSetupRepo() {
  const s = state.setup;
  const gen = state.generation;
  captureSetupForm();
  const problem = setupRepoProblem(s.form);
  delete s.problems.repo;
  if (problem) {
    s.problems.repo = problem;
    renderSetupForm(gen);
    $("#setup-repo")?.focus();
    return;
  }
  const url = s.form.repoUrl;
  s.repoCheck = { loading: true, result: null, error: "" };
  renderSetupForm(gen);
  let next;
  try {
    const source = await api("/sources", { method: "POST", body: { repo_url: url, commit: s.form.commit, subdir: s.form.subdir }, idempotencyKey: uid() });
    next = { loading: false, result: source, error: "" };
  } catch (err) {
    next = { loading: false, result: null, error: err.message || String(err) };
  }
  if (!isCurrent(gen) || s !== state.setup || s.form.repoUrl !== url) return;
  s.repoCheck = next;
  renderSetupForm(gen);
}

async function testSetupConnection() {
  const s = state.setup;
  if (s.test?.loading) return;
  captureSetupForm();
  const reason = setupTestDisabledReason();
  if (reason) {
    s.test = { loading: false, result: null, error: reason };
    renderSetupForm(state.generation);
    return;
  }
  s.test = { loading: true, result: null, error: "" };
  renderSetupForm(state.generation);
  try {
    const result = await api("/setup/provider:test-connection", {
      method: "POST",
      body: setupConnectionPayload(),
    });
    s.test = { loading: false, result, error: "" };
  } catch (err) {
    s.test = { loading: false, result: null, error: err.message || "Connection test failed." };
  }
  if (state.route === "setup") renderSetupForm(state.generation);
}

async function rotateSetupKey() {
  const s = state.setup;
  captureSetupForm();
  const endpointId = selectedSetupModel()?.endpoint_id;
  if (!endpointId) return;
  const body = { reason: "guided setup key rotation" };
  if (s.form.useEnvKey && s.form.apiKeyEnv) body.api_key_env = s.form.apiKeyEnv;
  else if (s.form.apiKey) body.api_key = s.form.apiKey;
  else {
    s.test = { loading: false, result: null, error: "Enter a new key or environment variable name first." };
    renderSetupForm(state.generation);
    return;
  }
  try {
    const result = await api(`/endpoints/${encodeURIComponent(endpointId)}:rotate-key`, {
      method: "POST",
      body,
      idempotencyKey: uid(),
    });
    s.form.apiKey = "";
    s.form.useEnvKey = false;
    await loadSetupOptions(true);
    s.test = {
      loading: false,
      error: "",
      result: {
        ok: true,
        verdict: result.key_present ? "pass" : "warn",
        title: "Saved key replaced",
        detail: result.key_present ? "The new key resolves in this Benchy server." : "The reference was saved but does not resolve yet.",
        action: "Test the connection, then start.",
        provider: setupProvider()?.id || s.form.provider,
        model_id: selectedSetupModel()?.model_id || s.form.modelRef,
        base_url: selectedSetupModel()?.base_url || s.form.baseUrl,
        key: { source: result.key_source, present: Boolean(result.key_present), managed: Boolean(result.managed) },
        warnings: result.warnings || [],
      },
    };
  } catch (err) {
    s.test = { loading: false, result: null, error: err.message || "Key rotation failed." };
  }
  if (state.route === "setup") renderSetupForm(state.generation);
}

async function deleteSetupKey() {
  const s = state.setup;
  const endpointId = selectedSetupModel()?.endpoint_id;
  if (!endpointId) return;
  const confirmed = await modal({
    title: "Delete saved key",
    body: "Delete this endpoint's key reference? The managed 0600 file is removed; an external environment variable or secret source is left in place.",
    confirm: "Delete key",
    danger: true,
  });
  if (!confirmed) return;
  try {
    const result = await api(`/endpoints/${encodeURIComponent(endpointId)}/key?reason=${encodeURIComponent("guided setup key delete")}`, {
      method: "DELETE",
      idempotencyKey: uid(),
    });
    await loadSetupOptions(true);
    s.test = {
      loading: false,
      error: "",
      result: {
        ok: true,
        verdict: "warn",
        title: result.already_absent ? "No saved key to delete" : "Saved key deleted",
        detail: result.already_absent ? "The endpoint already had no key." : "The endpoint no longer carries a key.",
        action: "Paste a new key before starting a run that needs one.",
        provider: setupProvider()?.id || s.form.provider,
        model_id: selectedSetupModel()?.model_id || s.form.modelRef,
        base_url: selectedSetupModel()?.base_url || s.form.baseUrl,
        key: { source: "none", present: false, managed: false },
        warnings: result.warnings || [],
      },
    };
  } catch (err) {
    s.test = { loading: false, result: null, error: err.message || "Key delete failed." };
  }
  if (state.route === "setup") renderSetupForm(state.generation);
}

function bindSetupForm(gen) {
  const s = state.setup;
  const rerender = () => renderSetupForm(gen);
  const changed = (key) => { delete s.problems[key]; s.startError = ""; };
  $$("[data-setup-open]").forEach((node) => node.addEventListener("toggle", () => { s.open[node.dataset.setupOpen] = node.open; }));
  $("[data-setup-fixture]")?.addEventListener("click", () => {
    const el = $("#setup-repo");
    el.value = "fixture://demo-harness";
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.focus();
  });
  $("[data-setup-check]")?.addEventListener("click", checkSetupRepo);
  const text = {
    "#setup-repo": "repo", "#setup-commit": "commit", "#setup-subdir": "subdir", "#setup-model-input": "model",
    "#setup-base-url": "baseUrl", "#setup-api-key": "key", "#setup-api-key-env": "apiKeyEnv",
    "#setup-trials": "trials", "#setup-repeats": "repeats", "#setup-concurrency": "concurrency",
    "#setup-max-prompt": "maxPrompt", "#setup-max-completion": "maxCompletion", "#setup-wall-clock": "wallClock",
    "#setup-max-usd": "spend",
  };
  Object.entries(text).forEach(([selector, key]) => {
    $(selector)?.addEventListener("input", () => {
      captureSetupForm();
      changed(key);
      if (key === "repo" || key === "commit" || key === "subdir") resetRepoCheck();
      if (key === "spend") s.spendTouched = true;
      if (["model", "baseUrl", "key", "apiKeyEnv"].includes(key)) {
        resetSetupTest();
        $("#setup-test-status")?.remove();
        applySpendDefault();
      }
      refreshSetupDerived();
    });
  });
  $("#setup-repo")?.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); checkSetupRepo(); } });
  // A finished field is judged at once, next to itself.
  $("#setup-repo")?.addEventListener("change", () => {
    const problem = s.form.repoUrl ? setupRepoProblem(s.form) : "";
    if (!problem) return;
    s.problems.repo = problem;
    const node = $("#setup-problem-repo");
    node.textContent = problem;
    node.hidden = false;
    $("#setup-repo").setAttribute("aria-invalid", "true");
    $("#setup-repo").setAttribute("aria-describedby", node.id);
  });
  $("#setup-family")?.addEventListener("change", captureSetupForm);
  $("#setup-provider")?.addEventListener("change", (event) => {
    const previous = s.form.provider;
    captureSetupForm();
    s.form.provider = event.target.value;
    if (previous !== s.form.provider) clearSetupCredentials();
    const provider = setupProvider();
    const models = provider?.models || [];
    s.form.modelRef = models[0]?.ref || "";
    s.form.modelMode = models.length ? "configured" : "custom";
    s.form.baseUrl = models[0]?.base_url || provider?.base_url || "";
    changed("model"); changed("baseUrl"); changed("key");
    resetSetupTest();
    applySpendDefault();
    rerender();
  });
  $("#setup-model-select")?.addEventListener("change", (event) => {
    const previous = selectedSetupModel()?.endpoint_id;
    if (event.target.value === SETUP_OTHER_MODEL) {
      s.form.modelMode = "custom";
      s.form.modelRef = "";
      s.form.baseUrl = s.form.baseUrl || setupProvider()?.base_url || "";
    } else {
      s.form.modelMode = "configured";
      s.form.modelRef = event.target.value;
      const next = selectedSetupModel();
      if (previous && previous !== next?.endpoint_id) clearSetupCredentials();
      s.form.baseUrl = next?.base_url || "";
    }
    changed("model"); changed("baseUrl");
    resetSetupTest();
    applySpendDefault();
    rerender();
    if (s.form.modelMode === "custom") $("#setup-model-input")?.focus();
  });
  $("#setup-use-env")?.addEventListener("change", (event) => {
    captureSetupForm();
    s.form.useEnvKey = event.target.checked;
    if (s.form.useEnvKey && !s.form.apiKeyEnv) s.form.apiKeyEnv = setupProvider()?.api_key_env || "";
    changed("apiKeyEnv");
    resetSetupTest();
    rerender();
  });
  $$("input[name=setup-version]").forEach((input) => input.addEventListener("change", () => {
    const previous = [...s.form.benchmarkIds];
    const next = $$("input[name=setup-version]:checked").map((box) => box.value);
    const added = next.filter((id) => !previous.includes(id));
    s.form.benchmarkIds = next;
    s.benchmarksTouched = true;
    if (s.form.scope === "subset") {
      const available = new Set(setupVersionTasks().map((task) => task.task_id));
      const additions = setupVersionTasks().filter((row) => added.includes(row.benchmark_version_id)).map((row) => row.task_id);
      s.form.taskIds = Array.from(new Set([...s.form.taskIds.filter((id) => available.has(id)), ...additions]));
    }
    changed("benchmarks");
    rerender();
  }));
  const setTasks = (ids) => {
    const all = setupVersionTasks().map((task) => task.task_id);
    const picked = Array.from(new Set(ids));
    const full = all.length > 0 && all.every((id) => picked.includes(id));
    s.form.scope = full ? "full" : "subset";
    s.form.taskIds = full ? [] : picked;
    changed("benchmarks");
    rerender();
  };
  $$("input[name=setup-task]").forEach((input) => input.addEventListener("change", () => setTasks($$("input[name=setup-task]:checked").map((box) => box.value))));
  $("[data-setup-tasks-all]")?.addEventListener("click", () => setTasks(setupVersionTasks().map((task) => task.task_id)));
  $("[data-setup-tasks-none]")?.addEventListener("click", () => setTasks([]));
  $$("input[name=setup-assistant]").forEach((input) => input.addEventListener("change", () => {
    s.form.assistantHarness = input.value;
    changed("assistant"); changed("spend");
    rerender();
  }));
  $$("input[name=setup-spend]").forEach((input) => input.addEventListener("change", () => {
    s.spendTouched = true;
    s.form.maxUsd = input.value === "tokens" ? null : s.lastUsd;
    changed("spend");
    rerender();
  }));
  $("[data-setup-test]")?.addEventListener("click", testSetupConnection);
  $("[data-setup-rotate-key]")?.addEventListener("click", rotateSetupKey);
  $("[data-setup-delete-key]")?.addEventListener("click", deleteSetupKey);
  $("[data-setup-jump]")?.addEventListener("click", focusSetupProblem);
  $("[data-setup-start]")?.addEventListener("click", () => startSetup(state.generation));
  $("[data-setup-save]")?.addEventListener("click", () => saveSetupEdit(state.generation, { startAfter: false }));
  $("[data-setup-cancel-edit]")?.addEventListener("click", () => {
    s.editMode = false;
    s.problems = {};
    s.startError = "";
    renderSetup(s.sessionId);
  });
}

/* Capture, validate, and show every problem beside its field. */
function setupFormIsValid(gen) {
  const s = state.setup;
  captureSetupForm();
  s.startError = "";
  s.errorFields = {};
  s.problems = setupProblems();
  if (!Object.keys(s.problems).length) return true;
  if (Object.keys(s.problems).some((key) => SETUP_ADVANCED_PROBLEMS.has(key))) s.open.advanced = true;
  renderSetupForm(gen);
  focusSetupProblem();
  return false;
}

async function renderSetup(sessionId = "") {
  const gen = state.generation;
  let s = state.setup;
  if (sessionId && s.sessionId !== sessionId) {
    resetSetupState();
    s = state.setup;
  }
  if (!sessionId) {
    if (s.sessionId || s.session) { resetSetupState(); s = state.setup; }
    if (!s.open) { resetSetupState(); s = state.setup; }
  }
  if (!s.options) {
    const app = pageHost(gen);
    if (app) app.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading setup options</div>`;
    try { await loadSetupOptions(); } catch { /* rendered below */ }
    if (!isCurrent(gen) || state.route !== "setup") return;
  }
  const app = pageHost(gen);
  if (!app) return;
  if (s.optionsError && !s.options) {
    app.innerHTML = `<div class="empty"><h3>Setup options unavailable</h3><p>${esc(s.optionsError)}</p><button class="btn" id="setup-retry-options">Retry</button><a class="btn" href="#/">Overview</a></div>`;
    $("#setup-retry-options")?.addEventListener("click", async () => {
      try { await loadSetupOptions(true); if (isCurrent(gen)) renderSetup(s.sessionId); }
      catch (err) { toast(err.message, "error"); }
    });
    return;
  }
  ensureSetupDefaults();
  if (s.starting || s.creating || s.watchRunId || s.session?.status === "starting") {
    renderSetupProgress(gen);
    if (s.sessionId) beginSetupPolling(s.sessionId, gen);
    return;
  }
  if (sessionId && !s.editMode) {
    await renderSetupSession(sessionId, gen);
    return;
  }
  renderSetupForm(gen);
}

function setupPayload() {
  const f = state.setup.form;
  const provider = setupProvider();
  const needsOverrides = setupNeedsOverrides();
  const baseUrl = f.baseUrl || provider?.base_url || "";
  const body = {
    repo_url: f.repoUrl,
    commit: f.commit || "",
    subdir: f.subdir || ".",
    benchmark_version_ids: f.benchmarkIds,
    scope: f.scope,
    task_ids: f.scope === "subset" ? f.taskIds : [],
    model_ref: f.modelRef,
    assistant_harness: f.assistantHarness,
    benchmark_family: f.benchmarkFamily || "terminal-bench",
    trials_per_task: Number(f.trialsPerTask || 1),
    verification_repeats: Number(f.verificationRepeats || 2),
    // Always present: an explicit null means "no dollar limit".
    max_usd: f.maxUsd === null || f.maxUsd === undefined || f.maxUsd === "" ? null : Number(f.maxUsd),
    max_prompt_tokens: f.maxPromptTokens,
    max_completion_tokens: f.maxCompletionTokens,
    max_wall_clock_s: f.maxWallClockS === null || f.maxWallClockS === undefined || f.maxWallClockS === "" ? null : Number(f.maxWallClockS),
    concurrency: f.concurrency === null || f.concurrency === undefined || f.concurrency === "" ? null : Number(f.concurrency),
  };
  // Editing: a blank "trials at once" means the recommendation, which the
  // edit endpoint wants said outright rather than as a null.
  if (state.setup.editMode && body.concurrency === null) {
    delete body.concurrency;
    body.use_recommendation = true;
  }
  if (needsOverrides) {
    body.provider = f.provider;
    if (baseUrl) body.base_url = baseUrl;
    if (f.useEnvKey) {
      body.api_key_env = f.apiKeyEnv;
    } else if (f.apiKey) {
      body.api_key = f.apiKey;
    }
  }
  return body;
}

function showSetupRejection(err, gen) {
  const s = state.setup;
  s.starting = false;
  s.creating = false;
  s.errorFields = err.payload?.fields || {};
  s.startError = err.message || String(err);
  applyServerFields(s.startError, s.errorFields);
  renderSetupForm(gen);
  focusSetupProblem();
}

async function saveSetupEdit(gen, { startAfter = false } = {}) {
  const s = state.setup;
  if (!s.sessionId || s.starting || s.creating) return false;
  if (!setupFormIsValid(gen)) return false;
  let saved;
  try {
    saved = await api(`/setup/sessions/${encodeURIComponent(s.sessionId)}`, {
      method: "PATCH",
      body: { ...setupPayload(), actor: currentActor() },
      idempotencyKey: uid(),
    });
  } catch (err) {
    if (!isCurrent(gen)) return false;
    showSetupRejection(err, gen);
    return false;
  }
  if (!isCurrent(gen)) return false;
  s.session = saved;
  s.sessionId = saved.session_id || s.sessionId;
  s.editMode = false;
  s.form.apiKey = "";
  s.startError = saved.error?.detail || "";
  s.errorFields = saved.error?.fields || {};
  if (!startAfter) {
    toast("Draft saved", "ok", 4000);
    s.focusTitle = true;
    renderSetup(s.sessionId);
    return true;
  }
  s.starting = true;
  s.startedAt = Date.now();
  s.focusTitle = true;
  renderSetupProgress(gen);
  await launchSetupSession(s.sessionId, gen, {
    retry: saved.status === "failed" || saved.status === "cancelled",
  });
  return true;
}

async function startSetup(gen) {
  const s = state.setup;
  if (s.starting || s.creating) return;
  if (s.editMode && s.sessionId) {
    await saveSetupEdit(gen, { startAfter: true });
    return;
  }
  if (!setupFormIsValid(gen)) return;
  s.starting = true;
  s.startedAt = Date.now();
  s.focusTitle = true;
  if (!s.sessionId) {
    s.creating = true;
    renderSetupProgress(gen);
    let created;
    try {
      created = await api("/setup/sessions", { method: "POST", body: setupPayload(), idempotencyKey: uid() });
    } catch (err) {
      if (!isCurrent(gen)) return;
      showSetupRejection(err, gen);
      return;
    }
    if (!isCurrent(gen)) {
      s.creating = false;
      s.starting = false;
      s.session = created;
      s.sessionId = created.session_id;
      s.form.apiKey = "";
      return;
    }
    s.session = created;
    s.sessionId = created.session_id;
    s.form.apiKey = "";
    s.creating = false;
    history.replaceState(null, "", `#/setup/${encodeURIComponent(created.session_id)}`);
    renderSetupProgress(gen);
  }
  await launchSetupSession(s.sessionId, gen);
}

async function launchSetupSession(sessionId, gen, options = {}) {
  const s = state.setup;
  const retry = Boolean(options.retry);
  if (!s.starting) {
    s.starting = true;
    s.startedAt = Date.now();
    s.startError = "";
    s.errorFields = {};
  }
  beginSetupPolling(sessionId, gen);
  try {
    const action = retry ? ":retry" : ":start";
    const started = await api(`/setup/sessions/${encodeURIComponent(sessionId)}${action}`, {
      method: "POST",
      body: { reason: retry ? "retry guided setup" : "guided setup", actor: currentActor() },
      idempotencyKey: uid(),
    });
    if (!isCurrent(gen)) return;
    s.session = started;
    s.sessionId = started.session_id || sessionId;
    s.startError = started.error?.detail || "";
    s.errorFields = started.error?.fields || {};
    if (started.status === "failed" || started.status === "cancelled") {
      s.starting = false;
      s.creating = false;
      stopSetupPoll();
      s.focusTitle = true;
      renderSetup(sessionId);
      return;
    }
    // 202: the durable job is queued/running. Polling owns the transition to
    // a run (or a failure) from here; no long request is held open.
    s.creating = false;
    if (started.run_id) s.watchRunId = started.run_id;
    renderSetupProgress(gen);
  } catch (err) {
    if (!isCurrent(gen)) return;
    s.starting = false;
    s.creating = false;
    s.startError = err.message || String(err);
    s.errorFields = err.payload?.fields || {};
    try {
      const fresh = await api(`/setup/sessions/${encodeURIComponent(sessionId)}`);
      if (isCurrent(gen)) s.session = fresh;
    } catch { /* keep the original error */ }
    stopSetupPoll();
    if (isCurrent(gen)) renderSetup(s.sessionId);
  }
}

function stopSetupPoll() {
  clearTimeout(state.setup.poll);
  state.setup.poll = null;
  state.setup.pollSession = "";
}

function openSetupRun(runId) {
  const s = state.setup;
  s.starting = false;
  s.creating = false;
  s.watchRunId = "";
  stopSetupPoll();
  navigate(`runs/${encodeURIComponent(runId)}`);
}

function beginSetupPolling(sessionId, gen) {
  if (!sessionId) return;
  if (state.setup.poll && state.setup.pollSession === sessionId) return;
  stopSetupPoll();
  state.setup.pollSession = sessionId;
  const s = state.setup;
  const live = () => isCurrent(gen) && state.route === "setup" && s === state.setup;
  const tick = async () => {
    if (!live()) return;
    try {
      const session = await api(`/setup/sessions/${encodeURIComponent(sessionId)}`);
      if (!live()) return;
      s.sessionId = sessionId;
      s.session = session;
      if (session.job?.started_at) s.startedAt = Number(session.job.started_at) * 1000;
      if (session.status === "failed" || session.status === "cancelled") {
        s.starting = false;
        s.creating = false;
        s.startError = session.error?.detail || s.startError || (session.status === "cancelled" ? "Setup was cancelled." : "Setup failed.");
        s.errorFields = session.error?.fields || {};
        stopSetupPoll();
        s.focusTitle = true;
        renderSetup(sessionId);
        return;
      }
      if (session.run_id) {
        s.watchRunId = session.run_id;
        const run = await api(`/runs/${encodeURIComponent(session.run_id)}`);
        if (!live()) return;
        s.run = run;
        const counts = run.trial_counts || {};
        const finished = (counts.VERDICT || 0) + (counts.DEAD || 0);
        // The first finished trial (or anything that ends or stops the run)
        // hands over to the run page, which owns everything after this.
        if (finished > 0 || !["PLANNED", "QUEUED", "RUNNING", "DRAFT"].includes(run.status)) {
          toast("Evaluation started", "ok", 5000);
          openSetupRun(session.run_id);
          return;
        }
        await loadHealth();
        if (!live()) return;
      }
      renderSetupProgress(gen);
    } catch { /* keep the last honest state; the next poll retries */ }
    if (live()) s.poll = setTimeout(tick, 1200);
  };
  s.poll = setTimeout(tick, 400);
}

/* ---- progress ---------------------------------------------------- */
const setupSeconds = (s) => (s < 60 ? `${Math.max(0, Math.round(s))}s` : `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`);

/* Discovery, build, checks and the first trial, each with what it took. */
function setupSteps(session, { failed = false } = {}) {
  const s = state.setup;
  const job = session?.job || {};
  const progress = session?.progress || {};
  const history = job.phases || [];
  const runId = s.watchRunId || session?.run_id || "";
  // A failed job's phase reads "failed"; the step it stopped in is the last real one.
  const phase = failed ? String(history.filter((entry) => SETUP_PHASE_ORDER.includes(entry.phase)).pop()?.phase || "") : String(job.phase || progress.phase || "");
  const index = runId ? SETUP_PHASE_ORDER.length : Math.max(0, SETUP_PHASE_ORDER.indexOf(phase));
  const at = (name) => Number(history.find((entry) => entry.phase === name)?.at || 0);
  const steps = [...SETUP_PHASE_ORDER, "trial"].map((name, i) => {
    const status = i < index ? "done" : i === index ? (failed ? "failed" : "current") : "waiting";
    const start = at(name);
    const end = SETUP_PHASE_ORDER.slice(i + 1).map(at).find(Boolean) || Number(job.finished_at || 0);
    return { name, status, label: name === "trial" ? "First trial" : SETUP_PHASE_LABELS[name], took: status === "done" && start && end >= start ? (end - start < 1 ? "<1s" : setupSeconds(end - start)) : "" };
  });
  const words = { done: "done", current: "in progress", waiting: "waiting", failed: "stopped here" };
  return `<ol class="steps">${steps.map((step) => `<li class="${step.status}" ${step.status === "current" ? 'aria-current="step"' : ""}><span class="step-mark" aria-hidden="true">${step.status === "done" ? "✓" : step.status === "failed" ? "×" : ""}</span><span class="step-label">${esc(step.label)}</span><span class="step-note"><span class="sr-only">${words[step.status]} </span>${esc(step.took)}</span></li>`).join("")}</ol>`;
}

function setupLog(session) {
  const job = session?.job || {};
  const gates = session?.gates?.checks || [];
  const lines = (job.phases || []).map((entry) => `${clock(entry.at)}  ${entry.phase}  ${entry.detail || ""}`);
  gates.forEach((gate) => lines.push(`check ${gate.id || gate.gate_id}: ${gate.status}  ${gate.detail || ""}`));
  return `<details class="quiet-details" data-setup-open="log" ${state.setup.open.log ? "open" : ""}><summary>Log</summary>
    <pre class="codeblock">${esc(lines.join("\n") || "Nothing logged yet.")}</pre></details>`;
}

const setupRepoName = (url) => String(url || "").replace(/\/+$/, "").split("/").pop()?.replace(/\.git$/, "") || "harness";

function renderSetupProgress(gen) {
  const s = state.setup;
  const app = pageHost(gen);
  if (!app) return;
  const session = s.session || {};
  const job = session.job || {};
  const progress = session.progress || {};
  const startedMs = job.started_at ? Number(job.started_at) * 1000 : s.startedAt;
  const elapsed = startedMs ? Math.max(0, (Date.now() - startedMs) / 1000) : 0;
  const run = s.watchRunId ? s.run : null;
  const counts = run?.trial_counts || {};
  const total = Object.values(counts).reduce((n, v) => n + Number(v || 0), 0);
  const cancelRequested = Boolean(job.cancel_requested || progress.cancel_requested);
  const now = s.creating ? "Saving the setup"
    : run ? `${run.status === "QUEUED" ? "Waiting for the worker" : "Running the first trial"}${total ? ` of ${fmtNum(total)}` : ""}`
      : s.watchRunId ? "Starting the first trial"
        : job.status === "queued" ? "Waiting for the worker" : (SETUP_PHASE_LABELS[job.phase] || "Starting");
  const detail = s.watchRunId ? "The run page opens as soon as the first result is in." : (job.job_id && progress.message ? progress.message : "Saving your answers.");
  const quiet = [];
  if (Number(job.attempt) > 1) quiet.push(`Recovering: attempt ${Number(job.attempt)} of ${Number(job.max_attempts || job.attempt)}. No action needed.`);
  if (session.assistant_availability?.available === false) quiet.push(`Assistant unavailable — using the deterministic scanner. ${session.assistant_availability.reason || ""}`);
  // The server's saved limit, so a default it applied is never hidden.
  if (session.budget) quiet.push(session.budget.max_usd == null ? "Spend limit: no dollar limit, token limits only." : `Spend limit: ${fmtMoney(session.budget.max_usd)}.`);
  const stalled = Boolean(state.health && state.health.worker && !state.health.worker.running);
  const runLink = s.watchRunId ? `<a class="btn" href="#/runs/${encodeURIComponent(s.watchRunId)}">Open run</a>` : "";
  keepFocus(() => {
    app.innerHTML = `<div class="progress-view" data-setup-starting>
      <div class="page-head"><div><h1 id="setup-panel-title" tabindex="-1">Setting up ${esc(setupRepoName(s.form.repoUrl || session.repo?.repo_url))}</h1><p class="sub">Nothing to do, and you can leave. Reloading this page resumes the same setup.</p></div>
        <div class="elapsed"><strong>${setupSeconds(elapsed)}</strong><span>elapsed</span></div></div>
      <div class="now" role="status"><span class="spinner" aria-hidden="true"></span><div><strong>${esc(now)}</strong><span>${esc(detail)}</span></div></div>
      ${setupSteps(session)}
      ${quiet.map((line) => `<p class="quiet-line">${esc(line)}</p>`).join("")}
      ${cancelRequested ? `<div class="notice warn mt-16"><div>Cancel requested. It stops after the current step finishes.</div></div>` : ""}
      ${setupLog(session)}
      <div class="flex gap-8 wrap mt-24">${runLink}
        ${!s.watchRunId && !cancelRequested && s.sessionId && !s.creating ? `<button type="button" class="btn btn-ghost" data-setup-cancel>Cancel setup</button>` : ""}
        <a class="btn btn-ghost" href="#/runs">Leave and open runs</a></div>
      ${stalled ? alertBar("The background worker is stopped, so nothing will progress. Restart benchy up, then reload.", '<button type="button" class="btn" data-reload>Reload</button>') : ""}
    </div>`;
    $$("[data-setup-open]").forEach((node) => node.addEventListener("toggle", () => { s.open[node.dataset.setupOpen] = node.open; }));
    $("[data-reload]")?.addEventListener("click", () => location.reload());
    bindSetupCancel(s.sessionId);
  });
  if (s.focusTitle) {
    s.focusTitle = false;
    requestAnimationFrame(() => $("#setup-panel-title")?.focus());
  }
}

function bindSetupCancel(sessionId) {
  if (!sessionId) return;
  $("[data-setup-cancel]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    button.textContent = "Cancelling…";
    try {
      const session = await api(`/setup/sessions/${encodeURIComponent(sessionId)}:cancel`, {
        method: "POST",
        body: { reason: "cancelled from the setup page", actor: currentActor() },
      });
      state.setup.session = session;
      state.setup.startError = session.error?.detail || "";
      state.setup.errorFields = session.error?.fields || {};
      if (session.status !== "starting") state.setup.starting = false;
      renderSetup(sessionId);
    } catch (err) {
      button.disabled = false;
      button.textContent = "Cancel setup";
      toast(err.message || String(err), "error");
    }
  });
}

/* ---- a saved setup ----------------------------------------------- */
async function renderSetupSession(sessionId, gen) {
  let s = state.setup;
  if (s.session?.session_id !== sessionId) {
    const app = pageHost(gen);
    if (app) app.innerHTML = `<div class="loading-line"><span class="spinner"></span> loading setup session</div>`;
    try {
      const session = await api(`/setup/sessions/${encodeURIComponent(sessionId)}`);
      if (!isCurrent(gen) || state.route !== "setup") return;
      s.session = session;
      s.sessionId = sessionId;
      s.form = setupFormFromSession(session);
      s.spendTouched = true;
      s.startedAt = session.status === "starting" ? Date.now() : 0;
      s.starting = session.status === "starting";
    } catch (err) {
      if (!isCurrent(gen) || state.route !== "setup") return;
      s.resumeError = err.message || String(err);
    }
  }
  const app = pageHost(gen);
  if (!app) return;
  if (s.resumeError) {
    app.innerHTML = `<div class="empty"><h3>Setup session not found</h3><p>${esc(s.resumeError)}</p><a class="btn btn-primary" href="#/setup">Start a new evaluation</a><a class="btn" href="#/runs">Runs</a></div>`;
    return;
  }
  const session = s.session;
  if (!session) return;
  // Reloading during the job, or before the first result, returns to progress.
  const early = session.run_id && ["QUEUED", "RUNNING"].includes(session.run?.status) && !Number(session.progress?.trials_finished || 0);
  if (session.status === "starting" || s.starting || early) {
    if (early) s.watchRunId = session.run_id;
    renderSetupProgress(gen);
    beginSetupPolling(sessionId, gen);
    return;
  }
  app.innerHTML = setupSessionView(session);
  bindSetupSession(session, sessionId, gen);
  if (s.focusTitle) {
    s.focusTitle = false;
    requestAnimationFrame(() => $("#setup-panel-title")?.focus());
  }
}

function setupSessionFacts(session) {
  const model = session.model || {};
  const benchmarks = (session.benchmarks || []).map((b) => b.benchmark_name || b.benchmark_version_id).filter(Boolean);
  const names = benchmarks.length ? benchmarks.join(", ") : `${session.benchmark_version_ids?.length || 0} selected`;
  const tasks = session.selected_task_ids?.length || 0;
  const row = (label, value) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
  return `<dl class="facts">
    ${row("Harness repository", `<span class="break">${esc(session.repo?.repo_url || "")}</span>`)}
    ${row("Benchmarks", esc(`${names} · ${tasks} ${tasks === 1 ? "task" : "tasks"}`))}
    ${row("API key", model.provider === "benchy-fake" ? "Not needed" : model.key_present ? "Saved" : "Not set")}
    ${row("Model", `${esc(model.model_id || model.model_ref || "")}${costStatusOf(model.cost_status, model.price_known === true) === "UNKNOWN" ? ' <span class="muted">price unknown</span>' : ""}`)}
    ${row("Spend limit", session.budget?.max_usd == null ? "No dollar limit, token limits only" : fmtMoney(session.budget.max_usd))}
  </dl>`;
}

function setupSessionDetails(session) {
  const job = session.job || {};
  const progress = session.progress || {};
  const concurrency = session.concurrency || {};
  const row = (label, value) => `<div><dt>${label}</dt><dd>${esc(value)}</dd></div>`;
  return `<details class="quiet-details"><summary>Details</summary>
    <dl class="facts">
      ${row("Session", session.session_id)}
      ${row("Created", dateTime(session.created_at))}
      ${row("Commit", session.repo?.resolved_commit || session.repo?.commit || "latest")}
      ${row("Tasks", session.scope || "full")}
      ${row("Trials", progress.trials_total ?? "?")}
      ${row("Trials at once", `${concurrency.max_trials ?? "?"} · ${concurrency.source || "unknown"}${concurrency.immutable ? " · locked" : ""}`)}
      ${row("Assistant", `${session.assistant_harness?.id || ""}${session.assistant_harness?.installed ? " · installed" : " · not installed"}`)}
      ${job.job_id ? row("Setup job", `${job.status || ""} · ${job.phase || ""}${job.attempt ? ` · attempt ${Number(job.attempt)}/${Number(job.max_attempts || 1)}` : ""}`) : ""}
    </dl>
    ${concurrency.reason ? `<p class="hint">${esc(concurrency.reason)}</p>` : ""}
    <p class="hint">The setup is stored by Benchy. Reloading this link re-reads it; starting twice links at most one run. Editing a draft or failed session updates this same id and writes an audit event. Setup inputs are frozen once a run exists.</p>
  </details>`;
}

function setupSessionView(session) {
  const s = state.setup;
  const job = session.job || {};
  const status = session.status || "draft";
  const error = session.error || job.error || (s.startError ? { detail: s.startError, fields: s.errorFields } : null);
  const gates = session.gates?.checks || [];
  const failedGates = gates.filter((g) => g.status === "fail");
  const heading = { draft: "Saved, not started", failed: "Setup stopped", cancelled: "Setup cancelled", started: "Run started" }[status] || human(status);
  const canEdit = setupActionAllowed(session, "edit", ["draft", "failed"].includes(status) && !session.run_id);
  const canRetry = setupActionAllowed(session, "retry", ["failed", "cancelled"].includes(status));
  // One action in the alert bar: fix the answer the server named, else retry.
  let alert = "";
  let alertAction = "";
  if (status === "failed" || (error && status === "draft")) {
    const fields = error?.fields || {};
    const named = Object.keys(fields).some((key) => SETUP_SERVER_FIELDS[key] || key === "harness_status") || failedGates.length > 0;
    alertAction = named && canEdit.allowed ? "edit" : canRetry.allowed ? "retry" : "";
    const action = alertAction === "edit" ? '<button type="button" class="btn" data-setup-edit>Edit inputs</button>'
      : alertAction === "retry" ? '<button type="button" class="btn" data-setup-resume-start>Retry start</button>' : "";
    alert = alertBar(named ? "Setup needs a change from you." : "Setup stopped. Try it again.", action);
  }
  return `<div class="progress-view">
    <div class="page-head"><div><h1 id="setup-panel-title" tabindex="-1">${esc(heading)}</h1><p class="sub">Saved setup for ${esc(setupRepoName(session.repo?.repo_url))}</p></div><div class="flex gap-8 wrap center">${badge(status)}<a class="btn btn-ghost" href="#/runs">Runs</a></div></div>
    ${error ? `<div class="notice danger" role="alert"><div><strong>What went wrong</strong><div class="mt-4">${esc(error.detail || "")}</div>${error.fields?.harness_status === "unsupported" ? '<div class="mt-4">Use a repository whose README gives a command that runs without a person, or <a class="link" href="#/onboard">check this harness by hand</a>.</div>' : ""}${Object.entries(error.fields || {}).filter(([key]) => SETUP_SERVER_FIELDS[key]).map(([key, value]) => `<div class="mt-4 muted">${esc(human(key))}: ${esc(String(value))}</div>`).join("")}${failedGates.map((g) => `<div class="mt-4">Check “${esc(human(g.id || g.gate_id))}” failed. ${esc(g.detail || "")}</div>`).join("")}</div></div>` : ""}
    ${status === "failed" ? setupSteps(session, { failed: true }) : ""}
    ${session.warnings?.length ? `<div class="notice warn mt-16"><div>${session.warnings.map(esc).join("<br/>")}</div></div>` : ""}
    ${session.assistant_diagnostic?.fallback ? `<div class="notice warn mt-12" role="status"><div><strong>Setup assistant fell back to the scanner.</strong> ${esc({ invalid_output: "The assistant returned no usable setup proposal.", unavailable: "The assistant was unavailable.", timeout: "The assistant timed out." }[session.assistant_diagnostic.status] || "The proposal could not be used.")}</div></div>` : ""}
    ${setupSessionFacts(session)}
    ${setupSessionActions(session, Boolean(alert), alertAction)}
    ${setupSessionDetails(session)}
    ${job.job_id ? setupLog(session) : ""}
    ${alert}
  </div>`;
}

function setupActionAllowed(session, name, fallback) {
  const entry = session?.actions?.[name];
  if (entry && typeof entry.allowed === "boolean") return entry;
  return { allowed: Boolean(fallback), reason: fallback ? "" : "This action is not available for the current session state." };
}

/* The action the alert bar holds is not repeated in the button row. */
function setupSessionActions(session, alerted = false, inAlert = "") {
  const primary = alerted ? "btn" : "btn btn-primary";
  const status = session?.status || "draft";
  const canStart = setupActionAllowed(session, "start", !session?.run_id && ["draft", "failed", "cancelled"].includes(status));
  const canRetry = setupActionAllowed(session, "retry", ["failed", "cancelled"].includes(status));
  const canEdit = setupActionAllowed(session, "edit", ["draft", "failed"].includes(status) && !session?.run_id);
  const canDelete = setupActionAllowed(session, "delete", ["draft", "failed"].includes(status) && !session?.run_id);
  const canDuplicate = setupActionAllowed(session, "duplicate", true);
  const startLabel = status === "failed" || status === "cancelled" ? "Retry start" : "Start evaluation";
  const disabled = (entry) => entry.allowed ? "" : `disabled title="${esc(entry.reason)}"`;
  const reasons = [
    ["Edit", canEdit],
    ["Delete", canDelete],
    ["Retry", canRetry],
    ["Start", canStart],
  ].filter(([label, entry]) => !entry.allowed && !(label === "Retry" && status === "draft") && !(label === "Start" && session?.run_id))
    .map(([label, entry]) => `<div><strong>${label} unavailable:</strong> ${esc(entry.reason)}</div>`);
  return `<div class="flex gap-8 wrap mt-20">
    ${session?.run_id ? `<a class="btn btn-primary" href="#/runs/${encodeURIComponent(session.run_id)}">Open run</a>` : ""}
    ${inAlert === "retry" ? "" : canRetry.allowed ? `<button type="button" class="${primary}" data-setup-resume-start>Retry start</button>` : canStart.allowed ? `<button type="button" class="${primary}" data-setup-resume-start>${startLabel}</button>` : ""}
    ${inAlert === "edit" ? "" : `<button type="button" class="btn" data-setup-edit ${disabled(canEdit)}>Edit inputs</button>`}
    <button type="button" class="btn" data-setup-duplicate ${disabled(canDuplicate)}>Duplicate</button>
    <button type="button" class="btn btn-ghost" data-setup-delete ${disabled(canDelete)}>Delete session</button>
    <a class="btn btn-ghost" href="#/setup" data-setup-new>New evaluation</a>
  </div>
  ${reasons.length ? `<div class="muted small mt-12" data-setup-action-reasons>${reasons.join("")}</div>` : ""}`;
}

function bindSetupSession(session, sessionId, gen) {
  const s = state.setup;
  $$("[data-setup-open]").forEach((node) => node.addEventListener("toggle", () => { s.open[node.dataset.setupOpen] = node.open; }));
  $$("[data-setup-resume-start]").forEach((button) => button.addEventListener("click", async () => {
    s.starting = true;
    s.startedAt = Date.now();
    s.startError = "";
    s.focusTitle = true;
    renderSetupProgress(gen);
    await launchSetupSession(sessionId, gen, {
      retry: session.status === "failed" || session.status === "cancelled",
    });
  }));
  $$("[data-setup-edit]").forEach((button) => button.addEventListener("click", () => {
    if (button.disabled) return;
    s.form = setupFormFromSession(session);
    s.editMode = true;
    s.spendTouched = true;
    s.benchmarksTouched = true;
    s.startError = "";
    s.errorFields = {};
    s.starting = false;
    applyServerFields(session.error?.detail, session.error?.fields);
    s.focusTitle = true;
    renderSetup(sessionId);
  }));
  $("[data-setup-duplicate]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    button.disabled = true;
    try {
      const copy = await api(`/setup/sessions/${encodeURIComponent(sessionId)}:duplicate`, {
        method: "POST",
        body: { reason: "duplicated from the setup page", actor: currentActor() },
        idempotencyKey: uid(),
      });
      s.session = copy;
      s.sessionId = copy.session_id;
      s.editMode = false;
      s.form = setupFormFromSession(copy);
      s.starting = false;
      s.focusTitle = true;
      history.replaceState(null, "", `#/setup/${encodeURIComponent(copy.session_id)}`);
      toast(`Duplicated to ${copy.session_id}`, "ok", 5000);
      renderSetup(copy.session_id);
    } catch (err) {
      button.disabled = false;
      toast(err.message || String(err), "error", 7000);
    }
  });
  $("[data-setup-delete]")?.addEventListener("click", async (event) => {
    const button = event.currentTarget;
    if (button.disabled) return;
    const confirmed = await modal({
      title: "Delete setup session",
      body: `Delete <code class="code">${esc(sessionId)}</code>? This removes its setup jobs and the session-owned secret reference. The audit trail is kept. Runs are never deleted here, and this cannot be undone.`,
      confirm: "Delete session",
      danger: true,
    });
    if (!confirmed) return;
    button.disabled = true;
    try {
      const result = await api(`/setup/sessions/${encodeURIComponent(sessionId)}?actor=${encodeURIComponent(currentActor())}`, {
        method: "DELETE",
      });
      s.session = null;
      s.sessionId = "";
      s.editMode = false;
      toast(result?.already_deleted ? "Setup session was already deleted" : "Setup session deleted", "ok", 5000);
      navigate("setup");
    } catch (err) {
      button.disabled = false;
      toast(err.message || String(err), "error", 7000);
    }
  });
  $("[data-setup-new]")?.addEventListener("click", (event) => {
    event.preventDefault();
    resetSetupState();
    navigate("setup");
  });
}

/* ------------------------------------------------------------------ */
/* handoff evaluation                                                 */
/* ------------------------------------------------------------------ */
function handoffDone(run) {
  return ["COMPLETED", "FAILED", "CANCELLED"].includes(run?.status);
}

function handoffProgress(run) {
  const counts = run?.trial_counts || {};
  const total = Object.values(counts).reduce((n, v) => n + Number(v || 0), 0) || run?.totals?.trials || 0;
  const done = (counts.VERDICT || 0) + (counts.DEAD || 0);
  const pct = total ? Math.round(100 * done / total) : 0;
  return { total, done, pct };
}

async function handoffTasksFor(version) {
  if (version?.tasks?.length) return version.tasks;
  if (!version) return [];
  const data = await api(`/benchmarks/${encodeURIComponent(version.benchmark_id)}/versions/${encodeURIComponent(version.version)}`);
  return data.tasks || [];
}

async function renderHandoff() {
  const gen = state.generation;
  const h = state.handoff;
  if (!h.versions?.length || !state.models.length) {
    const [benchData, modelData] = await Promise.all([api("/benchmarks"), api("/models")]);
    if (!isCurrent(gen)) return;
    state.models = modelData.items;
    h.versions = benchData.items.flatMap((b) => b.versions.map((v) => ({
      ...v,
      benchmark: b.benchmark,
      tasks: b.latest?.version?.benchmark_version_id === v.benchmark_version_id ? (b.latest.tasks || []) : [],
    })));
    if (!h.benchmark) h.benchmark = h.versions[0]?.benchmark_version_id || "";
    const selected = h.versions.find((v) => v.benchmark_version_id === h.benchmark) || h.versions[0];
    if (!h.taskOptions) h.taskOptions = selected?.tasks || [];
    if (!h.tasks.length) h.tasks = (h.taskOptions || []).map((t) => t.task_id);
    if (!h.models.length) {
      const fixture = state.models.filter((m) => m.model_id === "fixture-model").map((m) => m.ref);
      h.models = fixture.length ? fixture : (state.models[0] ? [state.models[0].ref] : []);
    }
  }
  const app = pageHost(gen);
  if (!app) return;
  const version = h.versions.find((v) => v.benchmark_version_id === h.benchmark) || h.versions[0];
  if (!h.taskOptions?.length && version?.tasks?.length) h.taskOptions = version.tasks;
  const tasks = h.taskOptions || version?.tasks || [];
  const selectedTasks = new Set(h.tasks);
  const selectedModels = new Set(h.models);
  const running = h.busy;
  const result = h.result;
  const run = h.run || result?.run || null;
  const progress = handoffProgress(run);

  if (running) {
    // Do not re-render the form while polling: it would discard edits. Show a
    // read-only progress view until the handoff finishes.
    app.innerHTML = `<div class="progress-view">
      <div class="page-head"><div><h1>Evaluation running</h1><p class="sub">You can leave this page; the run continues in the worker.</p></div></div>
      <div class="now" role="status"><span class="spinner" aria-hidden="true"></span><div class="grow"><strong>${run ? `${progress.done} of ${progress.total || "?"} trials finished` : "Cloning and checking the harness"}</strong><span>${esc(result?.harness?.name || h.repoUrl || "repository")} · ${esc(h.stage || "working")}</span></div>${run ? badge(run.status) : ""}</div>
      ${run ? `<div class="confidence mt-16"><div class="bar"><i style="width:${progress.pct}%"></i></div><span class="small">${progress.pct}%</span></div>` : ""}
      <div class="flex gap-8 mt-24 wrap">${run ? `<a class="btn btn-primary" href="#/runs/${encodeURIComponent(run.run_id)}">Open run</a>` : ""}<a class="btn btn-ghost" href="#/">Overview</a></div>
      ${h.error ? `<div class="notice danger mt-12" role="alert"><div>${esc(h.error)}</div></div>` : ""}
    </div>`;
    if (run?.run_id && !handoffDone(run) && !h.poll) pollHandoff(run.run_id, gen);
    return;
  }

  const modelList = state.models.map((m) => `<label class="check"><input type="checkbox" name="handoff-model" value="${esc(m.ref)}" ${selectedModels.has(m.ref) ? "checked" : ""} /><span class="grow"><span class="name">${esc(m.model_label || m.model_id)}</span><span class="meta">${esc(m.model_id)} · ${costStatusLabel(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}</span></span></label>`).join("");
  const outcome = result ? `<section aria-labelledby="handoff-result-title">
      <div class="now"><div class="grow"><strong id="handoff-result-title">${esc(result.harness?.name || "harness")}</strong><span>Score ${run?.totals?.passed ?? 0}/${run?.totals?.scored ?? 0} scored · ${run?.totals?.excluded ?? 0} excluded</span></div>${badge(run?.status || "unknown")}</div>
      <dl class="facts">
        <div><dt>Run</dt><dd><a class="link mono" href="#/runs/${encodeURIComponent(run?.run_id || "")}">${esc(run?.run_id || "—")}</a></dd></div>
        <div><dt>Manifest</dt><dd class="mono">${esc(result.harness?.manifest_id || "")} · ${esc(result.harness?.status || "")}</dd></div>
        <div><dt>Cost</dt><dd>${fmtCost(run?.totals?.cost_usd, run?.totals?.cost_status, !(run?.totals?.unknown_price_calls))}</dd></div>
        <div><dt>Planned trials</dt><dd>${result.plan?.trials ?? "—"}</dd></div>
        <div><dt>Repair</dt><dd>${h.repair ? `${h.repair.executed?.length || 0} executed, ${h.repair.escalated?.length || 0} escalated` : h.autoRepair ? "Not run yet" : "Off. Use Repair on the run page."}</dd></div>
        <div><dt>Evidence</dt><dd>${h.verification ? (h.verification.ok ? `Verified ${h.verification.artifacts_checked} artifacts` : `Verification failed: ${esc((h.verification.errors || []).join("; "))}`) : h.autoVerify ? "Not verified yet" : "Automatic verification is off"}</dd></div>
      </dl>
      ${result.plan?.warnings?.length ? `<div class="notice warn mt-12"><div>${result.plan.warnings.map(esc).join("<br/>")}</div></div>` : ""}
      <div class="flex gap-8 mt-16 wrap"><a class="btn btn-primary" href="#/runs/${encodeURIComponent(run?.run_id || "")}">Open run</a><a class="btn" href="#/runs/${encodeURIComponent(run?.run_id || "")}/checkpoints">Checkpoints</a><a class="btn" href="#/runs/${encodeURIComponent(run?.run_id || "")}/report">Report</a><button type="button" class="btn btn-ghost" id="handoff-reset">Run another</button></div>
    </section>` : "";

  app.innerHTML = `<div class="progress-view">
    <div class="page-head">
      <div><h1>API handoff</h1><p class="sub">One request does the whole evaluation, with one or several models. For a single model, <a class="link" href="#/setup">New evaluation</a> is simpler.</p></div>
    </div>
    ${outcome}
    <div class="field"><label for="handoff-repo">Harness repository</label><input id="handoff-repo" type="text" autocomplete="off" spellcheck="false" placeholder="https://github.com/org/harness" value="${esc(h.repoUrl || "")}" /><div class="hint">An https address or a folder on this computer. <button type="button" class="link link-button" id="handoff-fixture">Use the demo harness</button>, no network needed.</div></div>
    <div class="field"><label for="handoff-benchmark">Benchmark</label><select id="handoff-benchmark">${h.versions.map((v) => `<option value="${esc(v.benchmark_version_id)}" ${v.benchmark_version_id === (version?.benchmark_version_id || "") ? "selected" : ""}>${esc(v.benchmark.name)} @${esc(v.version)} · ${esc(v.task_count)} tasks</option>`).join("")}</select></div>
    <details class="quiet-details mb-16"><summary>Choose individual tasks</summary>
      <button type="button" class="btn btn-small mt-8" id="handoff-select-all">Select all</button>
      <div id="handoff-task-list" class="task-scroll mt-8">${tasks.map((t) => `<label class="check"><input type="checkbox" name="handoff-task" value="${esc(t.task_id)}" ${selectedTasks.has(t.task_id) ? "checked" : ""} /><span class="grow"><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)}</span></span></label>`).join("") || '<div class="muted small">Choose a benchmark to load its tasks.</div>'}</div>
    </details>
    <fieldset class="spend"><legend>Models (keys are the ones saved on each endpoint)</legend>${modelList}</fieldset>
    <details class="quiet-details mb-16"><summary>Advanced</summary>
      <div class="form-row-3 mt-12"><div class="field"><label for="handoff-commit">Commit or branch</label><input id="handoff-commit" type="text" placeholder="latest" value="${esc(h.commit || "")}" /></div><div class="field"><label for="handoff-subdir">Subdirectory</label><input id="handoff-subdir" type="text" value="${esc(h.subdir || ".")}" /></div>
      <div class="field"><label for="handoff-family">Benchmark family hint</label><select id="handoff-family">${SETUP_FAMILIES.map(([value, label]) => `<option value="${value}" ${h.family === value ? "selected" : ""}>${label}</option>`).join("")}</select></div></div>
      <div class="form-row-3">
        <div class="field"><label for="handoff-trials">Trials per task</label><input id="handoff-trials" type="number" min="1" value="${Number(h.trials || 1)}" /></div>
        <div class="field"><label for="handoff-repeats">Verifier repeats</label><input id="handoff-repeats" type="number" min="1" value="${Number(h.repeats || 2)}" /></div>
        <div class="field"><label for="handoff-timeout">Timeout (seconds)</label><input id="handoff-timeout" type="number" min="30" value="${Number(h.timeout || 600)}" /></div>
      </div>
      <label class="check"><input type="checkbox" id="handoff-auto-repair" ${h.autoRepair ? "checked" : ""} /><span><span class="name">Repair when the run finishes</span><span class="meta">Only bounded, approved repair actions. Recipe patches stay review-only.</span></span></label>
      <label class="check"><input type="checkbox" id="handoff-auto-verify" ${h.autoVerify ? "checked" : ""} /><span><span class="name">Verify the evidence bundle</span><span class="meta">Recomputes the manifest digest and every file hash.</span></span></label>
    </details>
    ${h.error ? `<div class="notice danger mb-12" role="alert"><div>${esc(h.error)}</div></div>` : ""}
    <button type="button" class="btn btn-primary btn-wide btn-start" id="handoff-submit">Evaluate repository</button>
    <details class="quiet-details mt-16"><summary>What happens, and the command line</summary>
      <p class="hint mt-8">Benchy resolves the exact commit, runs nine checks, freezes the manifest, plans and starts the run, then optionally repairs and verifies. The same pipeline is <code class="code">benchy handoff evaluate</code>. Checkpoints and repair are on each run; proposals from the onboarding agent are under <a class="link" href="#/agents">Agents</a>.</p>
    </details>
  </div>`;

  $("#handoff-fixture")?.addEventListener("click", () => { const el = $("#handoff-repo"); if (el) el.value = "fixture://demo-harness"; });
  $("#handoff-select-all")?.addEventListener("click", () => $$("input[name=handoff-task]").forEach((c) => (c.checked = true)));
  $("#handoff-benchmark")?.addEventListener("change", async () => {
    const selected = h.versions.find((v) => v.benchmark_version_id === $("#handoff-benchmark").value);
    h.benchmark = selected?.benchmark_version_id || "";
    h.taskOptions = [];
    h.tasks = [];
    if (selected) {
      try { h.taskOptions = await handoffTasksFor(selected); } catch (err) { toast(err.message, "error", 7000); }
    }
    if (!isCurrent(gen)) return;
    h.tasks = (h.taskOptions || []).map((t) => t.task_id);
    renderHandoff();
  });
  $("#handoff-submit")?.addEventListener("click", () => submitHandoff(gen));
  $("#handoff-reset")?.addEventListener("click", () => {
    stopHandoffPoll();
    state.handoff = { ...state.handoff, busy: false, stage: "", result: null, run: null, repair: null, verification: null, error: "", poll: null };
    renderHandoff();
  });
  if (running && run?.run_id && !handoffDone(run) && !h.poll) pollHandoff(run.run_id, gen);
}

function stopHandoffPoll() {
  clearTimeout(state.handoff.poll);
  state.handoff.poll = null;
}

async function submitHandoff(gen = state.generation) {
  const h = state.handoff;
  const repo = $("#handoff-repo")?.value.trim() || "";
  if (!repo) { toast("Repository URL is required", "error"); return; }
  h.repoUrl = repo;
  h.commit = $("#handoff-commit")?.value.trim() || "";
  h.subdir = $("#handoff-subdir")?.value.trim() || ".";
  h.family = $("#handoff-family")?.value || "terminal-bench";
  h.benchmark = $("#handoff-benchmark")?.value || h.benchmark;
  h.tasks = $$("input[name=handoff-task]:checked").map((c) => c.value);
  h.models = $$("input[name=handoff-model]:checked").map((c) => c.value);
  h.trials = Number($("#handoff-trials")?.value || 1);
  h.repeats = Number($("#handoff-repeats")?.value || 2);
  h.timeout = Number($("#handoff-timeout")?.value || 600);
  h.autoRepair = !!$("#handoff-auto-repair")?.checked;
  h.autoVerify = !!$("#handoff-auto-verify")?.checked;
  if (!h.tasks.length) { toast("Select at least one task", "error"); return; }
  if (!h.models.length) { toast("Select at least one model", "error"); return; }
  stopHandoffPoll();
  h.busy = true; h.stage = "cloning, scanning, and running gates"; h.error = "";
  h.result = null; h.run = null; h.repair = null; h.verification = null;
  renderHandoff();
  try {
    const result = await api("/handoff/evaluate", {
      method: "POST",
      idempotencyKey: uid(),
      body: {
        repo_url: h.repoUrl, commit: h.commit, subdir: h.subdir,
        benchmark_version_id: h.benchmark, task_ids: h.tasks, model_refs: h.models,
        benchmark_family: h.family, freeze: true, trials_per_task: h.trials,
        verification_repeats: h.repeats, wait: false, timeout_s: h.timeout,
      },
    });
    h.result = result;
    h.run = result.run;
    h.stage = "run started; polling progress";
    if (isCurrent(gen)) {
      renderHandoff();
      if (!state.handoff.poll) pollHandoff(result.run.run_id, gen);
    } else if (state.route === "handoff") {
      renderHandoff();
      if (!state.handoff.poll) pollHandoff(result.run.run_id, state.generation);
    }
  } catch (err) {
    h.busy = false;
    h.error = err.message || String(err);
    if (isCurrent(gen)) renderHandoff();
  }
}

function pollHandoff(runId, gen) {
  stopHandoffPoll();
  const tick = async () => {
    if (!isCurrent(gen) || state.route !== "handoff") { stopHandoffPoll(); return; }
    try {
      const run = await api(`/runs/${encodeURIComponent(runId)}`);
      if (!isCurrent(gen)) return;
      state.handoff.run = run;
      if (handoffDone(run)) {
        stopHandoffPoll();
        state.handoff.stage = "run finished";
        renderHandoff();
        if (state.handoff.autoRepair) {
          state.handoff.stage = "executing guardian repair";
          renderHandoff();
          try {
            state.handoff.repair = await api(`/handoff/runs/${encodeURIComponent(runId)}:repair`, { method: "POST", body: {}, idempotencyKey: uid() });
          } catch (err) { state.handoff.error = `repair: ${err.message}`; }
          if (!isCurrent(gen)) return;
        }
        if (state.handoff.autoVerify) {
          state.handoff.stage = "verifying evidence";
          renderHandoff();
          try {
            state.handoff.verification = await api(`/runs/${encodeURIComponent(runId)}:verify`, { method: "POST", body: {}, idempotencyKey: uid() });
          } catch (err) {
            state.handoff.error = `${state.handoff.error ? state.handoff.error + "; " : ""}verify: ${err.message}`;
            state.handoff.verification = { ok: false, errors: [err.message || String(err)] };
          }
          if (!isCurrent(gen)) return;
        }
        state.handoff.busy = false;
        state.handoff.stage = "complete";
        renderHandoff();
        return;
      }
      state.handoff.stage = `run ${run.status.toLowerCase()}`;
      renderHandoff();
      state.handoff.poll = setTimeout(tick, 1500);
    } catch (err) {
      if (!isCurrent(gen)) return;
      state.handoff.poll = setTimeout(tick, 2500);
    }
  };
  state.handoff.poll = setTimeout(tick, 800);
}

/* ------------------------------------------------------------------ */
/* new run                                                            */
/* ------------------------------------------------------------------ */
async function renderNewRun(query) {
  const gen = state.generation;
  plannedRun = null;
  const [harnesses, benchmarks, models] = await Promise.all([api("/harnesses"), api("/benchmarks"), api("/models")]);
  const app = pageHost(gen);
  if (!app) return;
  const frozen = harnesses.items.filter((h) => h.status === "frozen");
  const bmvs = benchmarks.items.flatMap((b) => b.versions.map((v) => ({ ...v, benchmark: b.benchmark, tasks: b.latest?.version?.benchmark_version_id === v.benchmark_version_id ? b.latest.tasks : [] })));
  state.harnesses = frozen; state.benchmarks = benchmarks.items; state.models = models.items;
  const selectedHarness = query.harness || frozen[0]?.manifest_id || "";
  const selectedBmv = query.benchmark || bmvs[0]?.benchmark_version_id || "";
  const chosen = bmvs.find((b) => b.benchmark_version_id === selectedBmv) || bmvs[0];
  const tasks = chosen?.tasks || [];
  app.innerHTML = `
    <div class="page-head"><div><h1>Plan a run</h1><p class="sub">Choose a frozen harness, benchmark tasks, and models.</p></div><a class="btn" href="#/onboard">Onboard a harness</a></div>
    ${!frozen.length ? `<div class="empty"><div class="icon">◌</div><h3>No frozen harness</h3><p>A run requires a frozen manifest. Onboard a repo and freeze it first, or run the demo which does both.</p><div class="flex gap-8" style="justify-content:center"><a class="btn btn-primary" href="#/onboard">Onboard</a><button class="btn" id="demo-btn">Run demo</button></div></div>` : `
    <div class="split">
      <div>
        <div class="card">
          <div class="kicker">Harness</div>
          <div class="field"><select id="run-harness" aria-label="Harness manifest">${frozen.map((h) => `<option value="${esc(h.manifest_id)}" ${h.manifest_id === selectedHarness ? "selected" : ""}>${esc(h.name)} · ${esc(h.manifest_id)} · ${short(h.content_hash, 10)}</option>`).join("")}</select></div>
          <div class="kicker mt-16">Benchmark version</div>
          <div class="field"><select id="run-benchmark" aria-label="Benchmark version">${bmvs.map((b) => `<option value="${esc(b.benchmark_version_id)}" ${b.benchmark_version_id === selectedBmv ? "selected" : ""}>${esc(b.benchmark.name)} @${esc(b.version)} · ${b.verifier_mode} · ${b.task_count} tasks</option>`).join("")}</select></div>
          <div class="flex between center mt-16"><div class="kicker">Task subset</div><button class="btn btn-small" id="select-all-tasks">Select all</button></div>
          <div id="task-list" class="mt-8" style="max-height:250px;overflow:auto">${tasks.map((t) => `<label class="check mb-6"><input type="checkbox" name="task" value="${esc(t.task_id)}" checked /><span><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)} · ${esc(t.metadata?.difficulty || "")} ${esc((t.metadata?.tags || []).join(", "))}</span></span></label>`).join("") || '<div class="muted small">No tasks loaded for this version.</div>'}</div>
        </div>
        <div class="card mt-16">
          <div class="kicker">Models</div>
          <div class="card-sub mb-12">All model calls go through a per-trial gateway. Unknown price is explicit and token caps still enforce the budget.</div>
          ${models.items.map((m) => `<label class="check mb-6"><input type="checkbox" name="model" value="${esc(m.ref)}" ${m.model_id === "fixture-model" ? "checked" : ""} /><span class="grow"><span class="name">${esc(m.model_label || m.model_id)}</span><span class="meta">${esc(m.model_id)} · ${esc(m.provider)} · ${costStatusOf(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN")) === "UNKNOWN" ? "price unknown" : `${m.pricing?.input_per_1m ?? m.input_per_1m ?? "?"}/${m.pricing?.output_per_1m ?? m.output_per_1m ?? "?"} per 1M`} · ${esc(m.pricing_source)}</span></span>${costBadge(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}</label>`).join("")}
        </div>
        <div class="card mt-16">
          <div class="kicker">Controls</div>
          <div class="form-row-3 mt-8">
            <div class="field"><label for="run-trials">Trials per task</label><input id="run-trials" type="number" min="1" value="1" /></div>
            <div class="field"><label for="run-repeats">Verifier repeats</label><input id="run-repeats" type="number" min="1" value="2" /></div>
            <div class="field"><label for="run-concurrency">Max concurrency</label><input id="run-concurrency" type="number" min="1" value="2" /></div>
          </div>
          <div class="form-row">
            <div class="field"><label for="run-budget">Model budget (USD)</label><input id="run-budget" type="number" min="0" step="any" value="5" aria-describedby="run-budget-hint" /><div class="hint" id="run-budget-hint">Leave blank for token limits only.</div></div>
            <div class="field"><label for="run-prompt-cap">Prompt token cap</label><input id="run-prompt-cap" type="number" min="0" value="2000000" /></div>
          </div>
          <details class="mt-8"><summary class="muted small">Advanced metadata / fault injection</summary><div class="field mt-8"><textarea id="run-metadata" aria-label="Advanced metadata and fault injection JSON" placeholder='{"inject": {"oom": {"trial_index": 2}}}'></textarea><div class="hint">Fixture-only fault injection. Planted failures are disclosed in the report.</div></div></details>
        </div>
      </div>
      <div>
        <div class="card" id="plan-card"><div class="kicker">Plan</div><div class="muted small mt-8">Choose a harness, benchmark, tasks, and models, then build the plan. No container is created until you start.</div></div>
        <div class="card mt-16"><div class="kicker">What is frozen</div><div class="muted small mt-8">Harness content hash · benchmark digest · sorted task ids · model ids and prices · budget · retries · verifier repeats · runtime.</div><div class="notice info mt-12"><div>A run id cannot be reused. Completed trials are never re-executed on resume.</div></div></div>
      </div>
    </div>`}
  `;
  $("#demo-btn")?.addEventListener("click", runDemo);
  $("#run-benchmark")?.addEventListener("change", () => { const b = bmvs.find((x) => x.benchmark_version_id === $("#run-benchmark").value); const list = $("#task-list"); if (list && b) list.innerHTML = (b.tasks || []).map((t) => `<label class="check mb-6"><input type="checkbox" name="task" value="${esc(t.task_id)}" checked /><span><span class="name">${esc(t.task_id)}</span><span class="meta">${esc(t.verifier_mode)}</span></span></label>`).join(""); });
  $("#select-all-tasks")?.addEventListener("click", () => $$("input[name=task]").forEach((c) => (c.checked = true)));
  $("#plan-build")?.addEventListener("click", buildPlan);
  // Replace the plan card with the action buttons after render.
  const planCard = $("#plan-card");
  if (planCard && frozen.length) planCard.innerHTML += `<button class="btn btn-primary btn-wide mt-12" id="plan-build">Build plan</button>`;
  $("#plan-build")?.addEventListener("click", buildPlan);
}

function selectedRunValues() {
  return {
    harness: $("#run-harness")?.value || "",
    benchmark: $("#run-benchmark")?.value || "",
    tasks: $$("input[name=task]:checked").map((c) => c.value),
    models: $$("input[name=model]:checked").map((c) => c.value),
    trials: Number($("#run-trials")?.value || 1),
    repeats: Number($("#run-repeats")?.value || 2),
    concurrency: Number($("#run-concurrency")?.value || 2),
    budget: $("#run-budget")?.value === "" ? null : Number($("#run-budget")?.value ?? 5),
    promptCap: Number($("#run-prompt-cap")?.value || 2000000),
    metadata: $("#run-metadata")?.value?.trim() || "",
  };
}

let plannedRun = null;

async function buildPlan() {
  const gen = state.generation;
  const v = selectedRunValues();
  if (!v.harness) { toast("Select a frozen harness", "error"); return; }
  if (!v.tasks.length) { toast("Select at least one task", "error"); return; }
  if (!v.models.length) { toast("Select at least one model", "error"); return; }
  let metadata = {};
  if (v.metadata) { try { metadata = JSON.parse(v.metadata); } catch { toast("Metadata is not valid JSON", "error"); return; } }
  try {
    const run = await api("/runs", { method: "POST", body: {
      harness_manifest_id: v.harness, benchmark_version_id: v.benchmark,
      arms: [{ benchmark_version_id: v.benchmark, model_ids: v.models }],
      task_ids: v.tasks, trials_per_task: v.trials, budget: { max_usd: v.budget, max_prompt_tokens: v.promptCap, max_completion_tokens: 200000, max_wall_clock_s: 3600 },
      concurrency: { max_trials: v.concurrency, max_per_node: v.concurrency },
      retries: { max_infra: 2, max_verifier: 1 }, verification: { repeats: v.repeats }, metadata,
    }, idempotencyKey: uid() });
    const planned = await api(`/runs/${encodeURIComponent(run.run_id)}:plan`, { method: "POST", body: {} });
    if (!isCurrent(gen)) return;
    plannedRun = planned;
    const plan = planned.plan;
    const card = $("#plan-card");
    if (!card) return;
    card.innerHTML = `<div class="kicker">Plan</div><div class="card-title mt-8">${plan.trials} trials · ${plan.arms} arm(s)</div>
      <div class="small mt-12"><div class="flex between"><span class="muted">tasks</span><span class="mono">${plan.resolved_tasks.length}</span></div><div class="flex between mt-4"><span class="muted">estimated cost</span><span class="mono">${plan.estimated_cost_usd == null ? "Unknown" : fmtCost(plan.estimated_cost_usd, plan.cost_status, true)}</span></div><div class="flex between mt-4"><span class="muted">estimated wall clock</span><span class="mono">${fmtDuration(plan.estimated_wall_clock_s)}</span></div><div class="flex between mt-4"><span class="muted">node floor</span><span class="mono">${plan.node_requirements.cpus} cpu / ${plan.node_requirements.memory_mb} MB</span></div><div class="flex between mt-4"><span class="muted">runtime</span><span class="mono">${esc(plan.node_requirements.runtime)}${plan.node_requirements.isolated ? " · isolated" : " · local process"}</span></div></div>
      ${plan.warnings?.length ? `<div class="notice warn mt-12"><div>${plan.warnings.map(esc).join("<br/>")}</div></div>` : ""}
      ${plan.budget_ok ? `<button class="btn btn-primary btn-wide mt-16" id="start-run">Start run</button>` : `<div class="notice danger mt-12"><div>Plan exceeds a hard budget. Adjust the controls and rebuild.</div></div>`}
      <div class="muted tiny mt-8">run ${esc(run.run_id)} · spec ${short(run.spec_hash, 16)}</div>`;
    $("#start-run")?.addEventListener("click", startPlannedRun);
    card.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) { toast(err.message, "error", 7000); }
}

async function startPlannedRun() {
  if (!plannedRun) return;
  try {
    const run = plannedRun.run;
    await api(`/runs/${encodeURIComponent(run.run_id)}:start`, { method: "POST", body: { reason: "started from web" }, idempotencyKey: uid() });
    toast("Run started", "ok");
    navigate(`runs/${run.run_id}`);
  } catch (err) { toast(err.message, "error", 7000); }
}

/* ------------------------------------------------------------------ */
/* benchmarks / models / harnesses / agents                          */
/* ------------------------------------------------------------------ */
function failedHealthChecks(checks) {
  return Object.entries(checks || {}).filter(([, check]) => check && check.status !== "pass");
}

function benchmarkHealthDetail(task) {
  const failed = failedHealthChecks(task.health_checks);
  if (!task.health_detail && !failed.length) return "";
  return `<div class="notice ${task.health === "broken" ? "danger" : "warn"} mt-8">
    <div><strong>${esc(task.health || "unknown")}</strong>${task.health_detail ? ` · ${esc(task.health_detail)}` : ""}</div>
    ${failed.length ? `<div class="muted tiny mt-4">failed gates: ${failed.map(([name, check]) => `<span class="mono">${esc(name)}</span>${check.detail ? ` — ${esc(String(check.detail).slice(0, 220))}` : ""}`).join("<br/>")}</div>` : ""}
  </div>`;
}

function benchmarkJobPanel(job) {
  if (!job) return "";
  const progress = job.progress || {};
  const percent = Math.max(0, Math.min(100, Number(progress.percent || 0)));
  const terminal = job.status === "succeeded" || job.status === "failed";
  const result = job.result || null;
  const failed = result && result.tasks ? result.tasks.filter((task) => task.status === "broken") : [];
  return `<div class="card mt-16" id="bench-job-panel">
    <div class="flex between center wrap gap-8">
      <div><div class="kicker">${esc(job.kind || "benchmark job")}</div><div class="card-title">${esc(job.job_id)} ${badge(job.status || "queued")}</div>
        <div class="card-sub">phase ${esc(job.phase || "—")} · ${esc(job.message || "")}</div></div>
      <div class="flex gap-6">${terminal ? "" : '<span class="spinner"></span>'}<button class="btn btn-small" data-job-clear>Dismiss</button></div>
    </div>
    <div class="mt-12" style="height:8px;background:var(--line);border-radius:999px;overflow:hidden" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${percent}" aria-label="Benchmark job progress"><div style="height:100%;width:${percent}%;background:var(--accent);transition:width 200ms"></div></div>
    <div class="flex between muted tiny mt-4"><span>${Number(progress.current || 0)} / ${Number(progress.total || 0)} ${progress.images_total ? `images (${Number(progress.images_done || 0)}/${Number(progress.images_total || 0)})` : "steps"}</span><span class="mono">${percent}%</span></div>
    ${job.error ? `<div class="notice danger mt-12"><div><strong>${esc(job.error.type || "failure")}</strong> during ${esc(job.error.phase || "unknown")}${job.error.task_id ? ` · task ${esc(job.error.task_id)}` : ""}</div><div class="muted small mt-4">${esc(job.error.message || "")}</div></div>` : ""}
    ${result && result.license ? `<div class="notice info mt-12"><div>Registered <strong>${esc(result.benchmark?.name || result.benchmark_id)}</strong> · license ${esc(result.license)} · ${Number(result.task_count || 0)} task(s)</div></div>` : ""}
    ${result && result.health ? `<div class="notice ${result.health === "healthy" ? "ok" : "danger"} mt-12"><div>Health <strong>${esc(result.health)}</strong>${failed.length ? ` · ${failed.length} broken task(s)` : ""}</div>${failed.length ? `<div class="muted tiny mt-4">${failed.map((task) => `${esc(task.task_id)}: ${esc(task.detail || "failed gates")}`).join("<br/>")}</div>` : ""}</div>` : ""}
    ${result && result.tasks ? `<div class="table-wrap mt-12"><table><thead><tr><th>Task</th><th>Gate</th><th>Detail</th></tr></thead><tbody>${result.tasks.map((task) => `<tr><td><strong>${esc(task.task_id)}</strong></td><td>${badge(task.status || "unknown")}</td><td class="small">${esc(task.detail || "")}${failedHealthChecks(task.checks).length ? `<div class="muted tiny mt-4">failed: ${failedHealthChecks(task.checks).map(([name]) => esc(name)).join(", ")}</div>` : ""}</td></tr>`).join("")}</tbody></table></div>` : ""}
  </div>`;
}

async function watchBenchmarkJob(jobId) {
  while (true) {
    let job;
    try {
      job = await api(`/benchmarks/jobs/${encodeURIComponent(jobId)}`);
    } catch (err) {
      toast(err.message, "error", 7000);
      return;
    }
    state.benchmarkJob = job;
    const panel = $("#bench-job-panel");
    if (panel) panel.outerHTML = benchmarkJobPanel(job);
    $("[data-job-clear]")?.addEventListener("click", () => { state.benchmarkJob = null; renderBenchmarks(); });
    if (job.terminal) {
      if (job.status === "succeeded") toast("Benchmark job complete", "ok");
      else toast(job.error?.message || "Benchmark job failed", "error", 7000);
      if (state.route === "benchmarks") await renderBenchmarks();
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
}

async function startBenchmarkJob(path, body, method = "POST") {
  try {
    const payload = await api(path, { method, body, idempotencyKey: uid() });
    state.benchmarkJob = payload.job || payload;
    if (state.route === "benchmarks") await renderBenchmarks();
    watchBenchmarkJob(state.benchmarkJob.job_id);
  } catch (err) { toast(err.message, "error", 7000); }
}

async function registerBenchmarkModal() {
  const result = await modal({
    title: "Register a benchmark",
    body: "Registration runs as a background job. Terminal-Bench images are content-addressed; the default reuses a local image and never pushes.",
    confirm: "Start registration",
    collect: true,
    extra: `<div class="form-row mt-12">
        <div class="field"><label for="bench-kind">Source</label><select id="bench-kind"><option value="terminal-bench">Terminal-Bench task dirs</option><option value="local">Local suite</option></select></div>
        <div class="field"><label for="bench-name">Name</label><input id="bench-name" placeholder="my-suite" /></div>
      </div>
      <div class="field"><label for="bench-source">Suite path (local) or single task dir</label><input id="bench-source" placeholder="/path/to/suite-or-task" /></div>
      <div class="field"><label for="bench-dirs">Terminal-Bench task directories (one per line)</label><textarea id="bench-dirs" placeholder="/path/to/task-a&#10;/path/to/task-b"></textarea></div>
      <div class="form-row"><div class="field"><label for="bench-version">Version</label><input id="bench-version" value="1.0.0" /></div><div class="field"><label for="bench-license">License override (blank = task metadata)</label><input id="bench-license" placeholder="MIT" /></div></div>
      <div class="form-row"><div class="field"><label for="bench-cache">Image cache</label><select id="bench-cache"><option value="">server default (reuse)</option><option value="reuse">reuse local image</option><option value="rebuild">rebuild (no cache)</option></select></div><div class="field"><label for="bench-visibility">Image visibility</label><select id="bench-visibility"><option value="">server default (local)</option><option value="local">local tags</option><option value="private">private local namespace</option></select></div></div>
      <div class="field"><label for="bench-namespace">Private namespace (optional)</label><input id="bench-namespace" placeholder="benchy-private" /></div>`,
  });
  if (!result) return;
  const values = result.values || {};
  const kind = values["bench-kind"] || "terminal-bench";
  const dirs = String(values["bench-dirs"] || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  const body = {
    name: values["bench-name"] || "",
    source: values["bench-source"] || "",
    version: values["bench-version"] || "1.0.0",
    license: values["bench-license"] || "",
    terminal_bench: kind === "terminal-bench",
    task_dirs: dirs,
    build_images: true,
    async_job: true,
  };
  if (values["bench-cache"]) body.image_cache = values["bench-cache"];
  if (values["bench-visibility"]) body.image_visibility = values["bench-visibility"];
  if (values["bench-namespace"]) body.image_namespace = values["bench-namespace"];
  await startBenchmarkJob("/benchmarks:register", body);
}

async function runBenchmarkHealth(benchmarkId, version) {
  await startBenchmarkJob(
    `/benchmarks/${encodeURIComponent(benchmarkId)}/versions/${encodeURIComponent(version)}:health?async=true&repeats=3`,
    {},
  );
}

async function renderBenchmarks() {
  const gen = state.generation;
  const data = await api("/benchmarks");
  const app = pageHost(gen);
  if (!app) return;
  app.innerHTML = `
    <div class="page-head"><div><h1>Benchmarks</h1></div><button class="btn btn-primary" id="register-benchmark">Register benchmark</button></div>
    ${benchmarkJobPanel(state.benchmarkJob)}
    ${data.items.length ? `<div class="catalog-list">${data.items.map((item) => {
      const b = item.benchmark, latest = item.latest, v = item.versions[0];
      const broken = (latest?.tasks || []).filter((t) => t.health === "broken");
      return `<section class="catalog-entry">
        <div class="catalog-head"><div><h2>${esc(b.name)} <span class="muted">${esc(v?.version || "")}</span></h2><p>${fmtNum(v?.task_count || 0)} tasks · ${esc(v?.verifier_mode || "Unknown verifier")} · ${esc(b.license)}${broken.length ? ` · ${fmtNum(broken.length)} broken` : ""}</p></div>
          <div class="flex center gap-8 wrap">${badge(latest?.version?.health || "unknown")}${latest?.version ? `<a class="btn btn-small" href="#/new-run?benchmark=${encodeURIComponent(latest.version.benchmark_version_id)}">Use in run</a>` : ""}</div></div>
        <details><summary>Tasks and health checks</summary>
          ${broken.length ? `<p class="muted small">Broken tasks stay outside scored runs until they pass health checks.</p>` : ""}
          <div class="table-wrap mt-8"><table><thead><tr><th>Task</th><th>Verifier</th><th>Health</th><th>Difficulty</th></tr></thead><tbody>${(latest?.tasks || []).map((t) => `<tr><td><strong>${esc(t.task_id)}</strong><div class="muted small">${esc(String(t.instruction || "").slice(0, 90))}</div>${t.health === "broken" ? benchmarkHealthDetail(t) : ""}</td><td>${esc(t.verifier_mode)}</td><td>${badge(t.health || "unknown")}</td><td>${esc(t.metadata?.difficulty || "—")}</td></tr>`).join("")}</tbody></table></div>
          <div class="flex between center gap-8 mt-12 wrap"><div class="muted small">${esc(b.source)} · ${esc(short(latest?.version?.digest, 12))}</div><button class="btn btn-small" data-health-benchmark="${esc(b.benchmark_id)}" data-health-version="${esc(v?.version || "")}">Run health gates</button></div>
        </details>
      </section>`;
    }).join("")}</div>` : `<div class="empty"><h3>No benchmarks registered</h3><p>Register a local suite or register Terminal-Bench task directories.</p></div>`}`;
  $("#register-benchmark")?.addEventListener("click", registerBenchmarkModal);
  $$("[data-health-benchmark]").forEach((button) => button.addEventListener("click", () => runBenchmarkHealth(button.dataset.healthBenchmark, button.dataset.healthVersion)));
  $$("[data-job-clear]").forEach((button) => button.addEventListener("click", () => { state.benchmarkJob = null; renderBenchmarks(); }));
}

async function renderModels() {
  const gen = state.generation;
  const data = await api("/models");
  const endpoints = await api("/endpoints");
  const app = pageHost(gen);
  if (!app) return;
  const byEndpoint = {};
  data.items.forEach((m) => { (byEndpoint[m.endpoint_id] ||= { endpoint: endpoints.items.find((e) => e.endpoint_id === m.endpoint_id), models: [] }).models.push(m); });
  app.innerHTML = `
    <div class="page-head"><div><h1>Models</h1></div><button class="btn btn-primary" id="add-endpoint">Add endpoint</button></div>
    <div class="catalog-list">
      ${Object.entries(byEndpoint).map(([id, group]) => {
        const e = group.endpoint || {};
        return `<section class="catalog-entry">
          <div class="catalog-head"><div><h2>${esc(e.label || id)}</h2><p>${esc(e.provider || "")} · ${e.key_present ? "Key configured" : "No key configured"}</p></div><button class="btn btn-small" data-test-endpoint="${esc(id)}">Test connection</button></div>
          <div class="table-wrap mt-12"><table><thead><tr><th>Model</th><th>Context</th><th>Price</th><th>Source</th></tr></thead><tbody>${group.models.map((m) => `<tr><td><strong>${esc(m.model_id)}</strong><div class="faint tiny">${esc(m.model_label)}</div></td><td class="mono tiny">${fmtNum(m.context_length)}</td><td>${costBadge(m.cost_status ?? (m.price_known ? "KNOWN" : "UNKNOWN"))}</td><td class="mono tiny">${esc(m.pricing_source)}</td></tr>`).join("")}</tbody></table></div>
          <details class="mt-12"><summary>Endpoint details</summary>
            <p class="muted small">${esc(e.base_url || "")}${e.key_source ? ` · key source ${esc(e.key_source)}` : ""}</p>
            <div class="flex gap-6 wrap"><button class="btn btn-small" data-probe="${esc(id)}">Probe endpoint</button>${e.key_present ? `<button class="btn btn-small btn-ghost" data-delete-key="${esc(id)}">Delete key</button>` : ""}</div>
          </details>
        </section>`;
      }).join("")}
    </div>
  `;
  $("#add-endpoint")?.addEventListener("click", addEndpointModal);
  $$("[data-probe]").forEach((b) => b.addEventListener("click", async () => { try { const r = await api("/models:probe", { method: "POST", body: { endpoint_id: b.dataset.probe } }); toast(r.ok ? `Probe OK · ${r.models?.length || 0} models` : `Probe failed: ${r.error}`, r.ok ? "ok" : "error", 7000); } catch (err) { toast(err.message, "error"); } }));
  $$("[data-test-endpoint]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    const previous = b.textContent;
    b.textContent = "Testing…";
    try {
      const r = await api("/models:test-connection", { method: "POST", body: { endpoint_id: b.dataset.testEndpoint } });
      toast(`${r.title}: ${r.detail}${r.action ? ` — ${r.action}` : ""}`, r.ok ? (r.verdict === "warn" ? "warn" : "ok") : "error", 9000);
    } catch (err) { toast(err.message, "error", 7000); }
    b.disabled = false;
    b.textContent = previous;
  }));
  $$("[data-delete-key]").forEach((b) => b.addEventListener("click", async () => {
    if (!window.confirm("Delete this endpoint's key reference? The managed 0600 file is removed; an external secret source is left in place.")) return;
    try {
      const r = await api(`/endpoints/${encodeURIComponent(b.dataset.deleteKey)}/key?reason=${encodeURIComponent("models page key delete")}`, { method: "DELETE", idempotencyKey: uid() });
      toast(r.already_absent ? "No stored key to delete" : "Key reference deleted", "ok", 5000);
      renderModels();
    } catch (err) { toast(err.message, "error", 7000); }
  }));
}

async function addEndpointModal() {
  const result = await modal({
    title: "Register a model endpoint",
    body: "The API key is read from the environment variable you name. It never enters the browser, a run spec, an event, a report, or a bundle.",
    confirm: "Register",
    extra: `<div class="form-row mt-12"><div class="field"><label for="ep-provider">Provider</label><select id="ep-provider"><option>openai-compatible</option><option>openrouter</option><option>nvidia-nim</option><option>vllm</option><option>openai</option></select></div><div class="field"><label for="ep-label">Label</label><input id="ep-label" placeholder="openrouter-main" /></div></div>
      <div class="field"><label for="ep-url">Base URL</label><input id="ep-url" placeholder="https://openrouter.ai/api/v1" /></div>
      <div class="form-row"><div class="field"><label for="ep-key">API key env var</label><input id="ep-key" placeholder="OPENROUTER_API_KEY" /></div><div class="field"><label for="ep-model">Model id</label><input id="ep-model" placeholder="vendor/model" /></div></div>
      <div class="field"><label for="ep-price">Pricing JSON</label><textarea id="ep-price" placeholder='{"known":true,"source":"manual","input_per_1m":1.0,"output_per_1m":2.0}'></textarea></div>`,
    collect: true,
  });
  if (!result) return;
  try {
    const values = result.values || {};
    const pricing = values["ep-price"]?.trim() ? JSON.parse(values["ep-price"]) : {};
    await api("/endpoints", { method: "POST", body: { provider: values["ep-provider"], base_url: values["ep-url"], label: values["ep-label"], api_key_env: values["ep-key"], model_id: values["ep-model"], pricing }, idempotencyKey: uid() });
    toast("Endpoint registered", "ok");
    renderModels();
  } catch (err) { toast(err.message, "error", 7000); }
}

async function renderHarnesses() {
  const gen = state.generation;
  const data = await api("/harnesses");
  const app = pageHost(gen);
  if (!app) return;
  state.harnesses = data.items;
  app.innerHTML = `
    <div class="page-head"><div><h1>Harnesses</h1></div><a class="btn btn-primary" href="#/onboard">Onboard repository</a></div>
    ${data.items.length ? `<div class="grid cols-2">${data.items.map((h) => `<div class="card card-hover">
      <div class="flex between center"><div><div class="kicker">${esc(h.source?.repo_url || "")}</div><div class="card-title">${esc(h.name)} <span class="faint">${esc(h.version)}</span></div><div class="card-sub mono tiny">${esc(h.manifest_id)} · ${short(h.content_hash, 16)}</div></div>${badge(h.status)}</div>
      <div class="flex gap-6 mt-12 wrap"><span class="badge plain">${esc(h.manifest?.test || h.manifest?.capabilities?.network ? "network" : "no egress")}</span><span class="badge plain">${esc(h.engine || "process")}</span><span class="badge plain">${h.manifest?.capabilities?.timeout_s || "?"}s timeout</span><span class="badge ${h.confidence >= 0.8 ? "pass" : "warn"}">${Math.round((h.confidence || 0) * 100)}% confidence</span></div>
      ${(h.gates || []).length ? `<details class="mt-12"><summary>${h.gates.filter((gate) => gate.status === "pass").length}/${h.gates.length} setup checks passed</summary><div class="gate-list mt-8">${h.gates.map((g) => `<div class="gate-row"><span class="gate-dot ${esc(g.status)}">${g.status === "pass" ? "✓" : g.status === "fail" ? "×" : "·"}</span><span class="gate-name">${esc(g.id)}</span></div>`).join("")}</div></details>` : ""}
      ${h.unsupported_reason ? `<div class="notice danger mt-12"><div>${esc(h.unsupported_reason)}</div></div>` : ""}
      <div class="flex gap-8 mt-12">${h.status === "frozen" ? `<a class="btn btn-small btn-primary" href="#/new-run?harness=${encodeURIComponent(h.manifest_id)}">Use in run</a>` : ""}<a class="btn btn-small" href="#/onboard">Re-onboard</a><button class="btn btn-small" data-harness="${esc(h.manifest_id)}">View manifest</button></div>
    </div>`).join("")}</div>` : `<div class="empty"><div class="icon">◌</div><h3>No harness manifests</h3><p>Connect a repo. The demo fixture proves the onboarding path without network.</p><a class="btn btn-primary" href="#/onboard">Onboard</a></div>`}`;
  $$("[data-harness]").forEach((b) => b.addEventListener("click", () => showHarness(b.dataset.harness)));
}

async function showHarness(id) {
  try {
    const h = await api(`/harnesses/${encodeURIComponent(id)}`);
    const result = await modal({ title: `${h.name} · ${h.manifest_id}`, body: `<div class="flex gap-6 wrap">${badge(h.status)}<span class="badge plain">${short(h.content_hash, 20)}</span></div><pre class="codeblock mt-12" style="max-height:460px">${esc(JSON.stringify(h.manifest, null, 2))}</pre><div class="mt-12">${mdToHtml(h.report_md || "")}</div>`, confirm: "Close", cancel: "Close" });
  } catch (err) { toast(err.message, "error"); }
}

function proposalCard(p) {
  const pending = p.status === "PROPOSED";
  return `<div class="card">
    <div class="flex between center wrap gap-8"><div><div class="kicker">${esc(human(p.kind))}</div><div class="card-sub mono tiny">${esc(p.proposal_id)} · agent ${esc(p.agent_run_id)}</div></div><div class="flex gap-6 wrap">${badge(p.status)}<span class="badge plain">${Math.round((p.confidence || 0) * 100)}% confidence</span></div></div>
    ${(p.unresolved || []).length ? `<div class="notice warn mt-12"><div>${p.unresolved.map(esc).join("<br/>")}</div></div>` : ""}
    <details class="mt-12"><summary class="muted small">Proposal payload</summary><pre class="codeblock mt-8" style="max-height:300px">${esc(JSON.stringify(p.payload || {}, null, 2))}</pre></details>
    ${(p.evidence || []).length ? `<div class="muted tiny mt-8">Evidence refs: ${p.evidence.map(esc).join(", ")}</div>` : ""}
    ${pending ? `<div class="flex gap-8 mt-12"><button class="btn btn-small btn-primary" data-proposal-approve="${esc(p.proposal_id)}">Approve</button><button class="btn btn-small" data-proposal-reject="${esc(p.proposal_id)}">Reject</button></div>` : ""}
  </div>`;
}

async function reviewProposal(proposalId, decision) {
  const gen = state.generation;
  const verb = decision === "approve" ? "Approve" : "Reject";
  const detail = decision === "approve"
    ? "Approval records the decision in the audit trail. It does not apply a recipe patch; the API has no apply endpoint in v2."
    : "Rejection is recorded with a reason and the proposal is not applied.";
  const result = await modal({ title: `${verb} proposal`, body: detail, confirm: verb, danger: decision === "reject", requireReason: decision === "reject", reasonLabel: "Rejection reason" });
  if (!result) return;
  try {
    await api(`/agents/proposals/${encodeURIComponent(proposalId)}:${decision}`, {
      method: "POST",
      body: { reason: result.reason || `${decision} from web UI` },
      idempotencyKey: uid(),
    });
    toast(decision === "approve" ? "Proposal approved" : "Proposal rejected", "ok");
    if (isCurrent(gen)) await renderAgents();
  } catch (err) { toast(err.message, "error", 7000); }
}

async function renderAgents() {
  const gen = state.generation;
  const data = await api("/agents/runs");
  const withProposal = data.items.filter((a) => a.proposal_id);
  const details = await Promise.all(withProposal.map((a) => api(`/agents/runs/${encodeURIComponent(a.agent_run_id)}`).catch(() => null)));
  if (!isCurrent(gen)) return;
  const app = pageHost(gen);
  if (!app) return;
  state.agents = data.items;
  const proposals = details.filter((d) => d && d.proposal).map((d) => d.proposal);
  app.innerHTML = `
    <div class="page-head"><div><h1>Agents</h1><p class="sub">Benchy ships one bounded deterministic onboarding agent. It proposes a harness manifest and nine gates decide whether it can freeze. Repair is the deterministic guardian on the run page.</p></div><a class="btn" href="#/onboard">Onboard repository</a></div>

    <div class="section-head"><div><h2>Proposals</h2><div class="sub">Human review of agent proposals. Approval records the decision; applying a recipe patch is not implemented in v2.</div></div></div>
    ${proposals.length ? `<div class="grid cols-2">${proposals.map(proposalCard).join("")}</div>` : `<div class="empty"><h3>No proposals yet</h3><p>Onboarding a repo records a HARNESS_MANIFEST proposal. Agent traces and proposals appear here.</p><a class="btn" href="#/onboard">Onboard a repo</a></div>`}

    <div class="section-head"><h2>Agent runs</h2></div>
    ${data.items.length ? `<div class="panel flush"><div class="table-wrap"><table><thead><tr><th>Agent run</th><th>Kind</th><th>Status</th><th>Steps</th><th>Tokens</th><th>Cost</th><th>Created</th></tr></thead><tbody>${data.items.map((a) => `<tr data-agent="${esc(a.agent_run_id)}" style="cursor:pointer"><td class="mono tiny">${esc(a.agent_run_id)}</td><td>${esc(human(a.kind))}</td><td>${badge(a.status)}</td><td class="mono">${a.steps.length}</td><td class="mono">${fmtNum(a.prompt_tokens + a.completion_tokens)}</td><td class="mono">${fmtMoney(a.cost_usd)}</td><td class="mono tiny">${relTime(a.created_at)}</td></tr>`).join("")}</tbody></table></div></div>` : `<div class="empty"><div class="icon">◌</div><h3>No agent runs</h3><p>Agent traces appear when you onboard a harness.</p><a class="btn btn-primary" href="#/onboard">Onboard a repo</a></div>`}`;
  $$("[data-agent]").forEach((row) => row.addEventListener("click", () => showAgent(row.dataset.agent)));
  $$("[data-proposal-approve]").forEach((b) => b.addEventListener("click", () => reviewProposal(b.dataset.proposalApprove, "approve")));
  $$("[data-proposal-reject]").forEach((b) => b.addEventListener("click", () => reviewProposal(b.dataset.proposalReject, "reject")));
}

async function showAgent(id) {
  try {
    const a = await api(`/agents/runs/${encodeURIComponent(id)}`);
    await modal({ title: `Agent ${a.agent_run_id}`, body: `<div class="flex gap-6 wrap">${badge(a.status)}<span class="badge plain">${esc(a.model)}</span>${a.proposal ? badge(a.proposal.status) : ""}</div>${a.error ? `<div class="notice danger mt-12"><div>${esc(a.error)}</div></div>` : ""}<div class="timeline mt-12">${a.steps.map((s) => `<div class="tl-row"><div class="t">${s.index}</div><div class="m"><span class="k">${esc(s.kind)}</span> · ${esc(s.name)} ${s.status !== "ok" ? `<span class="e">(${esc(s.status)})</span>` : ""} · ${fmtDuration(s.duration_s)}</div></div>`).join("")}</div>${a.proposal ? `<div class="kicker mt-16">Proposal · ${esc(a.proposal.status)}</div><pre class="codeblock mt-8" style="max-height:300px">${esc(JSON.stringify(a.proposal.payload, null, 2))}</pre><div class="muted tiny mt-8">Review proposals on the Agents page.</div>` : ""}`, confirm: "Close", cancel: "Close" });
  } catch (err) { toast(err.message, "error"); }
}

/* ------------------------------------------------------------------ */
/* settings                                                           */
/* ------------------------------------------------------------------ */
async function renderSettings() {
  const gen = state.generation;
  const s = await api("/settings");
  const app = pageHost(gen);
  if (!app) return;
  app.innerHTML = `
    <div class="page-head"><div><h1>Settings</h1></div></div>
    <div class="split-even settings-layout">
      <div class="card">
        <div class="kicker">Runtime</div>
        <div class="small mt-8"><div class="flex between"><span class="muted">execution</span><span class="mono">${esc(s.runtime)}</span></div><div class="flex between mt-4"><span class="muted">isolated</span><span class="mono">${s.isolated ? "yes (docker)" : "no (local process)"}</span></div><div class="flex between mt-4"><span class="muted">worker</span><span class="mono">${s.worker_running ? "running" : "stopped"}</span></div><div class="flex between mt-4"><span class="muted">lease TTL</span><span class="mono">${s.lease_ttl_s}s</span></div><div class="flex between mt-4"><span class="muted">project</span><span class="mono">${esc(s.project_id)}</span></div></div>
        ${!s.isolated ? `<div class="notice warn mt-12"><div>Local process mode is convenient but not a security boundary. Install Docker and set <code class="code">BENCHY_RUNTIME=docker</code> for isolated scored runs.</div></div>` : ""}
      </div>
      <div class="card settings-editable">
        <h2 class="card-title">Concurrency</h2>
        <div class="field mt-8"><label for="set-workers">Max workers</label><input id="set-workers" type="number" min="1" max="64" value="${s.max_workers}" /></div>
        <div class="field"><label for="set-delay">Simulation step delay (s)</label><input id="set-delay" type="number" min="0" step="0.01" value="0.02" /></div>
        <button class="btn btn-primary" id="save-settings">Save</button>
      </div>
      <div class="card">
        <div class="kicker">Paths</div>
        <div class="small mt-8"><div class="flex between gap-8"><span class="muted">home</span><span class="mono tiny truncate">${esc(s.home)}</span></div><div class="flex between gap-8 mt-4"><span class="muted">database</span><span class="mono tiny truncate">${esc(s.db)}</span></div><div class="flex between gap-8 mt-4"><span class="muted">runs</span><span class="mono tiny truncate">${esc(s.runs_dir)}</span></div></div>
      </div>
      <div class="card">
        <div class="kicker">Interfaces</div>
        <div class="small mt-8"><a class="link" href="/docs" target="_blank" rel="noreferrer">OpenAPI / Swagger UI →</a><div class="muted tiny mt-8">The web app uses only the API. CLI and SDK use the same contract.</div></div>
        <div class="flex gap-8 mt-12"><button class="btn btn-small" data-copy="benchy up">Copy start command</button><button class="btn btn-small" data-copy="benchy demo">Copy demo command</button></div>
      </div>
    </div>`;
  $("#save-settings")?.addEventListener("click", async () => {
    try {
      await api("/settings", { method: "POST", body: { max_workers: Number($("#set-workers").value), sim_delay: Number($("#set-delay").value) } });
      toast("Settings saved", "ok");
    } catch (err) { toast(err.message, "error"); }
  });
  $$("[data-copy]").forEach((b) => b.addEventListener("click", () => copy(b.dataset.copy)));
}

/* ------------------------------------------------------------------ */
/* compare                                                            */
/* ------------------------------------------------------------------ */
async function renderCompare() {
  const gen = state.generation;
  const data = await api("/runs?limit=100");
  const app = pageHost(gen);
  if (!app) return;
  const complete = data.items.filter((r) => r.status === "COMPLETED");
  const leftId = state.compare.left || complete[0]?.run_id || "";
  const rightId = state.compare.right || complete[1]?.run_id || "";
  app.innerHTML = `
    <div class="page-head"><div><h1>Compare runs</h1><p class="sub">Compare results for tasks shared by two runs.</p></div></div>
    ${complete.length < 2 ? `<div class="empty"><div class="icon">⇄</div><h3>Need two completed runs</h3><p>Run the demo twice, or run a model sweep on the same benchmark version.</p><a class="btn btn-primary" href="#/new-run">New run</a></div>` : `
    <div class="compare-grid">
      <div class="compare-card"><div class="kicker">Run A</div><select id="cmp-left" aria-label="Compare run A">${complete.map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === leftId ? "selected" : ""}>${esc(r.run_id)} · ${esc(r.harness?.name || "")}</option>`).join("")}</select><div id="cmp-left-body" class="mt-12"></div></div>
      <div class="compare-card"><div class="kicker">Run B</div><select id="cmp-right" aria-label="Compare run B">${complete.map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === rightId ? "selected" : ""}>${esc(r.run_id)} · ${esc(r.harness?.name || "")}</option>`).join("")}</select><div id="cmp-right-body" class="mt-12"></div></div>
    </div>
    <div id="cmp-result" class="mt-20"></div>`}`;
  const update = async () => {
    const genNow = state.generation;
    const leftEl = $("#cmp-left"), rightEl = $("#cmp-right"), resultEl = $("#cmp-result");
    if (!leftEl || !rightEl || !resultEl) return;
    const l = leftEl.value, r = rightEl.value;
    state.compare = { left: l, right: r };
    if (l === r) { resultEl.innerHTML = `<div class="notice warn">Pick two different runs.</div>`; return; }
    resultEl.innerHTML = `<div class="loading-line"><span class="spinner"></span> pairing tasks</div>`;
    try {
      const [ra, rb] = await Promise.all([api(`/runs/${encodeURIComponent(l)}/report?format=json`), api(`/runs/${encodeURIComponent(r)}/report?format=json`)]);
      if (!isCurrent(genNow)) return;
      const leftBody = $("#cmp-left-body"), rightBody = $("#cmp-right-body"), currentResult = $("#cmp-result");
      if (!leftBody || !rightBody || !currentResult) return;
      leftBody.innerHTML = compareSummary(ra);
      rightBody.innerHTML = compareSummary(rb);
      const pairs = pairTasks(ra.per_task, rb.per_task);
      const shared = pairedTotals(pairs);
      const rows = pairs.map(({ id, a, b, group }) => {
        const cell = (row) => (row ? taskCell(row) : '<span class="muted">Not run</span>');
        const verdict = { a: "A better", b: "B better", same: "Same", none: "Not comparable" }[group];
        return `<tr><td><strong>${esc(id)}</strong></td><td>${cell(a)}</td><td>${cell(b)}</td><td>${verdict}</td></tr>`;
      });
      const dc = (ra.cost.evaluated_usd ?? 0) - (rb.cost.evaluated_usd ?? 0);
      const scoreDelta = shared.tasks ? 100 * (shared.a.passed / shared.a.scored - shared.b.passed / shared.b.scored) : null;
      const costDeltaUnknown = costStatusOf(ra.cost.cost_status) === "UNKNOWN" || costStatusOf(rb.cost.cost_status) === "UNKNOWN";
      currentResult.innerHTML = `<div class="grid cols-4 mb-24 mt-24">
        <div class="card" data-compare-rate><div class="kicker">Pass-rate difference, shared tasks</div><div class="stat-value">${scoreDelta == null ? "—" : `${scoreDelta > 0 ? "+" : scoreDelta < 0 ? "−" : ""}${Math.abs(scoreDelta).toFixed(1)} pp`}</div><div class="stat-label">${shared.tasks ? `A ${shared.a.passed}/${shared.a.scored}, B ${shared.b.passed}/${shared.b.scored} on ${shared.tasks} tasks scored in both` : "No task was scored in both runs"}</div></div>
        <div class="card"><div class="kicker">Cost difference</div><div class="stat-value">${costDeltaUnknown ? "Unknown" : `${dc < 0 ? "−" : "+"}${fmtMoney(Math.abs(dc))}`}</div><div class="stat-label">A ${fmtCost(ra.cost.evaluated_usd, ra.cost.cost_status, ra.cost.price_known)}, B ${fmtCost(rb.cost.evaluated_usd, rb.cost.cost_status, rb.cost.price_known)}, all trials</div></div>
        <div class="card" data-compare-unpaired><div class="kicker">Not comparable</div><div class="stat-value">${pairs.filter((pair) => pair.group === "none").length}</div><div class="stat-label">tasks without a score in both runs</div></div>
        <div class="card"><div class="kicker">Evidence</div><div class="small mt-8"><a class="link" href="#/runs/${encodeURIComponent(l)}">A report</a><br/><a class="link" href="#/runs/${encodeURIComponent(r)}">B report</a></div></div>
      </div>
      ${compareChart(pairs)}
      <details><summary>Counts per task (passed, failed, excluded)</summary><div class="table-wrap"><table><thead><tr><th>Task</th><th>Run A</th><th>Run B</th><th>Outcome</th></tr></thead><tbody>${rows.join("")}</tbody></table></div></details>
      <div class="notice info mt-12"><div>Few trials per task make this a description, not a significance claim. Tasks that are not comparable stay out of the difference.</div></div>`;
    } catch (err) {
      const currentResult = $("#cmp-result");
      if (isCurrent(genNow) && currentResult) currentResult.innerHTML = `<div class="notice danger">${esc(err.message)}</div>`;
    }
  };
  $("#cmp-left")?.addEventListener("change", update);
  $("#cmp-right")?.addEventListener("change", update);
  if (complete.length >= 2) update();
}

function compareSummary(r) {
  const line = (label, value) => `<div class="flex between mt-4"><span class="muted">${label}</span><span class="mono">${value}</span></div>`;
  const unpriced = Number(r.cost.unknown_price_calls || 0);
  return `<div class="small">${line("Status", badge(r.run.status))}${line("Passed, of all scored trials", `${r.denominator.passed}/${r.denominator.scored}`)}${line("Excluded trials", r.denominator.excluded)}${line("Cost", fmtCost(r.cost.evaluated_usd, r.cost.cost_status, r.cost.price_known))}${line("Model calls without a price", unpriced ? fmtNum(unpriced) : "None")}</div>`;
}

function taskCell(t) {
  return `<span class="mono tiny">${t.passed}P / ${t.failed}F / ${t.excluded}E</span>`;
}

/* ------------------------------------------------------------------ */
/* boot                                                               */
/* ------------------------------------------------------------------ */
window.addEventListener("hashchange", route);
$("#menu-btn")?.addEventListener("click", () => {
  const nav = $("#mainnav");
  nav.classList.toggle("open");
  $("#menu-btn").setAttribute("aria-expanded", nav.classList.contains("open") ? "true" : "false");
});
$$(".mainnav a").forEach((link) => link.addEventListener("click", () => {
  const nav = $("#mainnav");
  if (nav) nav.classList.remove("open");
  const more = $("#nav-more");
  if (more) more.removeAttribute("open");
  if ($("#menu-btn")) $("#menu-btn").setAttribute("aria-expanded", "false");
}));
document.addEventListener("click", (event) => {
  const more = $("#nav-more");
  if (more?.open && !more.contains(event.target)) more.removeAttribute("open");
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    closeOverlay();
    const more = $("#nav-more");
    if (more) more.removeAttribute("open");
  }
  if (e.key === "/" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) { e.preventDefault(); navigate("runs"); }
});
$("[data-skip-link]")?.addEventListener("click", (event) => {
  event.preventDefault();
  $("#app")?.focus();
});
loadHealth();
route();
setInterval(() => {
  loadHealth();
  if (state.route === "home" && state.system.checked) loadSystemSnapshot(true).then(renderHome).catch(() => {});
}, 15000);
