/* Charts for the Benchy console: the trial rotor and the small supporting
 * graphs. Everything is drawn from API records; a chart with no data renders
 * nothing. Strings return markup; every untrusted value is escaped. */

const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const num = (n) => Number(n ?? 0).toLocaleString("en-US");

const ACTIVE_STATES = new Set(["PROVISIONING", "READY", "RUNNING", "COLLECTING", "VERIFYING"]);

export const KIND_LABEL = {
  pass: "Passed", fail: "Failed", running: "Running", queued: "Not finished",
  excluded: "Excluded", unstable: "Verifier unstable",
};
const SCORED_ORDER = ["pass", "fail", "running", "queued"];
const OUTSIDE = new Set(["excluded", "unstable"]);

/* One classification for every chart. Unstable and excluded trials are outside
 * the score; they are never shown as failures. */
export function trialKind(trial) {
  if (trial.failure_class === "VERIFIER_UNSTABLE") return "unstable";
  if (trial.excluded) return "excluded";
  if (trial.verdict === "PASS") return "pass";
  if (trial.verdict === "FAIL") return "fail";
  return ACTIVE_STATES.has(trial.state) ? "running" : "queued";
}

const byTask = (a, b) => String(a.task_id).localeCompare(String(b.task_id))
  || String(a.model_id).localeCompare(String(b.model_id))
  || Number(a.trial_index || 0) - Number(b.trial_index || 0);

export function countKinds(trials) {
  const counts = { pass: 0, fail: 0, running: 0, queued: 0, excluded: 0, unstable: 0 };
  trials.forEach((trial) => { counts[trialKind(trial)] += 1; });
  return counts;
}

/* ------------------------------------------------------------------ */
/* rotor                                                              */
/* ------------------------------------------------------------------ */
const C = 200;          // centre of the dial
const HUB = 70;         // blades root here
const MIN_LEN = 24;     // shortest visible blade
const SPAN = 80;        // extra length for the longest trial
const LIFT = 14;        // excluded blades float this far off the hub
const MAX_STEP = 26;    // 24 degrees of blade and 2 of air, so few trials stay slim
const PACKED = 150;       // past this, blades are hairlines: longer, wider and brighter
const LABELLED = 6;     // up to this many blades are named outside the dial
const SIZE = 424;       // dial width in drawing units
const CALLOUT_SIZE = 660; // dial plus the column of names beside it

const xy = (r, deg) => {
  const rad = (deg - 90) * Math.PI / 180;
  return [C + r * Math.cos(rad), C + r * Math.sin(rad)];
};
const point = (r, deg) => xy(r, deg).map((v) => v.toFixed(2)).join(" ");

function sector(r0, r1, a0, a1) {
  const large = a1 - a0 > 180 ? 1 : 0;
  return `M${point(r0, a0)}L${point(r1, a0)}A${r1} ${r1} 0 ${large} 1 ${point(r1, a1)}L${point(r0, a1)}A${r0} ${r0} 0 ${large} 0 ${point(r0, a0)}Z`;
}

function arc(r, a0, a1) {
  return `M${point(r, a0)}A${r} ${r} 0 ${a1 - a0 > 180 ? 1 : 0} 1 ${point(r, a1)}`;
}

/* A finely divided bezel, so a dial with two blades still reads as a dial. */
function ticks() {
  return Array.from({ length: 144 }, (_, i) => {
    const major = i % 12 === 0;
    return `M${point(major ? 187 : 191, i * 2.5)}L${point(195, i * 2.5)}`;
  }).join("");
}

/* Lay the trials out: scored (and still pending) blades first, ordered by task,
 * then a gap, then the trials that do not count. */
export function rotorLayout(trials, runningFor = () => 0) {
  const sorted = [...trials].sort(byTask);
  const inside = sorted.filter((trial) => !OUTSIDE.has(trialKind(trial)));
  const outside = sorted.filter((trial) => OUTSIDE.has(trialKind(trial)));
  const items = [...inside, ...outside];
  const n = items.length;
  const labelled = n > 0 && n <= LABELLED;
  const gap = outside.length && inside.length ? Math.max(9, Math.min(14, 360 / n)) : 0;
  const step = n ? Math.min(MAX_STEP, (360 - 2 * gap) / n) : 0;
  const packed = n > PACKED;
  const pad = Math.min(step * (packed ? 0.1 : 0.2), 2);
  // Few blades sit on the right, beside their names; many start at the top.
  const base = labelled ? 90 - (n * step + gap) / 2 : gap / 2;
  const seconds = (trial) => Number(trial.duration_s || 0) || (trialKind(trial) === "running" ? Number(runningFor(trial) || 0) : 0);
  const longest = items.reduce((max, trial) => Math.max(max, seconds(trial)), 0);
  const blades = items.map((trial, index) => {
    const kind = trialKind(trial);
    const out = OUTSIDE.has(kind);
    const start = base + index * step + (out && inside.length ? gap : 0);
    const inner = HUB + (out ? LIFT : 0);
    const length = (packed ? MIN_LEN * 2 : MIN_LEN) + (longest ? (packed ? SPAN - MIN_LEN : SPAN) * seconds(trial) / longest : 0);
    return { trial, kind, inner, outer: inner + length, a0: start + pad / 2, a1: start + step - pad / 2 };
  });
  return { blades, inside: inside.length, outside: outside.length, longest, labelled };
}

/* Light, not paint: a faint body that brightens in two steps towards a fine
 * edge at the outer end. */
function litEnd(inner, outer, a0, a1) {
  const length = outer - inner;
  return `<path class="tip" d="${sector(outer - length * 0.45, outer, a0, a1)}"/><path class="tip" d="${sector(outer - length * 0.18, outer, a0, a1)}"/><path class="edge" d="${arc(outer, a0, a1)}"/>`;
}

function bladeShapes(blade) {
  const { kind, inner, outer, a0, a1 } = blade;
  if (kind === "unstable") {
    // Three broken segments: the verifier did not agree with itself.
    const seg = (outer - inner - 8) / 3;
    return [0, 1, 2].map((i) => `<path class="body" d="${sector(inner + i * (seg + 4), inner + i * (seg + 4) + seg, a0, a1)}"/>`).join("")
      + litEnd(outer - seg, outer, a0, a1);
  }
  const body = `<path class="body" d="${sector(inner, outer, a0, a1)}"/>`;
  if (kind === "excluded" || kind === "queued") return body;
  return `${body}${litEnd(inner, outer, a0, a1)}${kind === "fail" ? `<path class="cap" d="${sector(outer + 4, outer + 8, a0, a1)}"/>` : ""}`;
}

const clip = (text, max) => (text.length > max ? `${text.slice(0, max - 1)}…` : text);

/* Names beside the dial, joined to their blades by thin leader lines. */
function callouts(blades, describe) {
  let last = -Infinity;
  return blades.map(({ trial, kind, outer, a0, a1 }) => {
    const mid = (a0 + a1) / 2;
    const [ex, ey] = xy(206, mid);
    const y = Math.max(ey, last + 44);
    last = y;
    const info = describe(trial);
    const result = OUTSIDE.has(kind) ? `${KIND_LABEL[kind]}, not scored` : info.result;
    return `<path class="leader" d="M${point(outer + (kind === "fail" ? 11 : 5), mid)}L${ex.toFixed(2)} ${y.toFixed(2)}H420"/>
      <text x="426" y="${(y - 2).toFixed(2)}" class="callout">${esc(clip(String(trial.task_id), 25))}<tspan x="426" dy="19">${esc(`${result} · ${info.duration}`)}</tspan></text>`;
  }).join("");
}

function legend(counts) {
  const entry = (kind) => `<li data-legend="${kind}"><span class="key ${kind}" aria-hidden="true"></span>${KIND_LABEL[kind]} <b>${num(counts[kind])}</b></li>`;
  const scored = SCORED_ORDER.filter((kind) => counts[kind] || kind === "pass" || kind === "fail").map(entry).join("");
  const outside = ["excluded", "unstable"].filter((kind) => counts[kind]);
  return `<ul class="rotor-legend" aria-label="Trials by result">${scored}${outside.length ? `<li class="group">Outside score</li>${outside.map(entry).join("")}` : ""}</ul>`;
}

/* opts: describe(trial) -> {result, duration, attempts, cost};
 * grow: ms since first data (number) or null; ignite: Map(trialId -> ms since change);
 * runningFor(trial) -> seconds; interactive: false renders a static picture. */
export function rotor(trials, opts = {}) {
  const describe = opts.describe || (() => ({ result: "", duration: "", attempts: "", cost: "" }));
  const { blades, inside, outside, longest, labelled } = rotorLayout(trials, opts.runningFor);
  const counts = countKinds(trials);
  const phase = -(Date.now() % 2400);
  const ignite = opts.ignite || new Map();
  const interactive = opts.interactive !== false;

  const glow = blades.filter((b) => ["pass", "fail", "unstable", "running"].includes(b.kind))
    .map((b) => `<path class="${b.kind}" d="${sector(b.outer - (b.outer - b.inner) * 0.22, b.outer + 2, b.a0, b.a1)}"/>`).join("");

  const marks = blades.map((blade, index) => {
    const { trial, kind } = blade;
    const info = describe(trial);
    const age = ignite.get(trial.trial_id);
    const label = `${trial.task_id}, ${trial.model_id}, ${info.result}, duration ${info.duration}, ${info.attempts}, cost ${info.cost}`;
    const styles = [age != null ? `--ignite-delay:${-Math.round(age)}ms` : "", kind === "running" ? `--phase:${phase}ms` : ""].filter(Boolean).join(";");
    return `<g class="blade ${kind}${age != null ? " ignite" : ""}" data-blade="${esc(trial.trial_id)}" data-index="${index}" data-mid="${((blade.a0 + blade.a1) / 2).toFixed(2)}"${styles ? ` style="${styles}"` : ""}${interactive ? ` role="button" tabindex="${index === 0 ? 0 : -1}" aria-label="${esc(label)}"` : ""}>
      <path class="hit" d="${sector(HUB - 4, HUB + LIFT + MIN_LEN + SPAN + 4, blade.a0, blade.a1)}"/>${bladeShapes(blade)}<path class="focus-arc" d="${arc(HUB - 7, blade.a0, blade.a1)}"/></g>`;
  }).join("");

  let outsideMark = "";
  if (outside && !labelled) {
    const a0 = blades[inside].a0;
    const a1 = blades[blades.length - 1].a1;
    outsideMark = `<path id="rotor-outside" class="outside-arc" d="${arc(200, a0, Math.max(a1, a0 + 1))}"/>`;
    const mid = (a0 + a1) / 2;
    if (a1 - a0 >= 24 && (mid < 90 || mid > 270)) outsideMark += `<text class="outside-label" dy="-4"><textPath href="#rotor-outside" startOffset="50%" text-anchor="middle">not scored</textPath></text>`;
  }
  const running = counts.running;
  const hubValue = running ? running : blades.length;
  const hubLabel = running ? "running now" : blades.length === 1 ? "trial" : "trials";
  const svg = `<svg viewBox="-12 -12 ${labelled ? CALLOUT_SIZE : SIZE} ${SIZE}" role="${interactive ? "group" : "img"}" aria-label="Trial rotor: one blade per trial, ${blades.length} in total">
    <defs>
      <pattern id="rh-excluded" patternUnits="userSpaceOnUse" width="5" height="5" patternTransform="rotate(45)"><rect width="1.4" height="5" fill="var(--excluded)"/></pattern>
      <filter id="rotor-blur" filterUnits="userSpaceOnUse" x="-60" y="-60" width="520" height="520"><feGaussianBlur stdDeviation="7"/></filter>
    </defs>
    <path class="ticks" d="${ticks()}" aria-hidden="true"/>
    <g class="${opts.grow != null ? "grow" : ""}"${opts.grow != null ? ` style="--grow-delay:${-Math.round(opts.grow)}ms"` : ""}>
      <g class="glow" filter="url(#rotor-blur)" aria-hidden="true">${glow}</g>
      <circle class="ring" cx="${C}" cy="${C}" r="${HUB - 7}"/>
      <g class="blades">${marks}</g>
      ${outsideMark}
    </g>
    ${labelled ? `<g class="callouts" aria-hidden="true">${callouts(blades, describe)}</g>` : ""}
    <g aria-hidden="true"><text class="hub-value" x="${C}" y="${C + 4}" text-anchor="middle">${num(hubValue)}</text><text x="${C}" y="${C + 22}" text-anchor="middle">${hubLabel}</text></g>
  </svg>`;

  // On a narrow screen the callouts become a list under the dial.
  const keys = labelled ? `<ul class="rotor-keys" aria-hidden="true">${blades.map(({ trial, kind }) => `<li><span class="key ${kind}"></span><span>${esc(trial.task_id)}</span><span>${esc(describe(trial).duration)}</span></li>`).join("")}</ul>` : "";

  const table = interactive ? `<div class="sr-only"><table data-rotor-table><caption>Every trial in this run</caption>
    <thead><tr><th>Task</th><th>Model</th><th>Result</th><th>Duration</th><th>Attempts</th><th>Cost</th></tr></thead>
    <tbody>${blades.map(({ trial }) => { const info = describe(trial); return `<tr><td>${esc(trial.task_id)}</td><td>${esc(trial.model_id)}</td><td>${esc(info.result)}</td><td>${esc(info.duration)}</td><td>${esc(info.attempts)}</td><td>${esc(info.cost)}</td></tr>`; }).join("")}</tbody></table></div>` : "";

  return `<figure class="rotor${labelled ? " labelled" : ""}${blades.length > 120 ? " dense" : ""}${blades.length > PACKED ? " packed" : ""}" data-rotor data-blades="${blades.length}" data-scored-set="${inside}" data-outside="${outside}">
    <div class="rotor-plot">${svg}</div>
    ${keys}
    <div class="rotor-foot">${blades.length ? legend(counts) : ""}<div class="rotor-tip" role="status" hidden></div></div>
    ${longest ? `<figcaption class="sr-only">Blade length shows trial duration. The longest is ${esc(describe({ ...blades[0].trial, duration_s: longest }).duration)}.</figcaption>` : ""}
    ${table}
  </figure>`;
}

/* The empty instrument shown before there is any run. */
export function ghostRotor() {
  const n = 36;
  const paths = Array.from({ length: n }, (_, i) => `<path d="${sector(HUB, HUB + 104, i * 360 / n + 1.6, (i + 1) * 360 / n - 1.6)}"/>`).join("");
  return `<svg class="ghost" viewBox="0 0 400 400" aria-hidden="true">${paths}</svg>`;
}

export function bindRotor(root, { trials, describe, onOpen }) {
  const figure = root?.querySelector?.("[data-rotor]");
  if (!figure) return;
  const blades = Array.from(figure.querySelectorAll("[data-blade]"));
  const tip = figure.querySelector(".rotor-tip");
  const foot = figure.querySelector(".rotor-foot");
  const svg = figure.querySelector("svg");
  const byId = new Map(trials.map((trial) => [trial.trial_id, trial]));
  let near = null;
  // The detail takes the legend's place under the dial, so it never hides a blade.
  const show = (blade) => {
    const trial = byId.get(blade.dataset.blade);
    if (!trial || !tip) return;
    const info = describe(trial);
    tip.innerHTML = `<strong>${esc(trial.task_id)}</strong><span class="muted">${esc(trial.model_id)}</span>
      <dl><div><dt>Result</dt><dd>${esc(info.result)}</dd></div><div><dt>Duration</dt><dd>${esc(info.duration)}</dd></div><div><dt>Attempts</dt><dd>${esc(trial.attempts)}</dd></div><div><dt>Cost</dt><dd>${esc(info.cost)}</dd></div></dl>`;
    tip.hidden = false;
    foot.classList.add("detail");
  };
  const hide = () => {
    if (!tip) return;
    tip.hidden = true;
    foot.classList.remove("detail");
  };
  const point = (blade) => {
    near?.classList.remove("near");
    near = blade;
    near?.classList.add("near");
    if (blade) { show(blade); return; }
    const focused = blades.find((item) => item === document.activeElement);
    if (focused) show(focused);
    else hide();
  };
  /* The closest blade by angle, so hairline blades need no precise aim. */
  const nearest = (event) => {
    const matrix = svg.getScreenCTM();
    if (!matrix) return null;
    const at = new DOMPoint(event.clientX, event.clientY).matrixTransform(matrix.inverse());
    const radius = Math.hypot(at.x - C, at.y - C);
    if (radius < HUB - 12 || radius > 202) return null;
    const angle = (Math.atan2(at.y - C, at.x - C) * 180 / Math.PI + 450) % 360;
    let best = null;
    let distance = 20;
    for (const blade of blades) {
      const raw = Math.abs(angle - ((Number(blade.dataset.mid) + 360) % 360));
      const apart = Math.min(raw, 360 - raw);
      if (apart < distance) { best = blade; distance = apart; }
    }
    return best;
  };
  svg.addEventListener("pointermove", (event) => {
    const blade = nearest(event);
    if (blade !== near) point(blade);
    svg.style.cursor = blade ? "pointer" : "";
  });
  svg.addEventListener("pointerleave", () => point(null));
  svg.addEventListener("click", (event) => {
    const blade = nearest(event);
    if (blade) onOpen(blade.dataset.blade);
  });
  const focusAt = (index) => {
    const next = blades[(index + blades.length) % blades.length];
    blades.forEach((blade) => blade.setAttribute("tabindex", blade === next ? "0" : "-1"));
    next.focus();
  };
  blades.forEach((blade, index) => {
    blade.addEventListener("focus", () => show(blade));
    blade.addEventListener("blur", hide);
    blade.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onOpen(blade.dataset.blade); return; }
      const target = { ArrowRight: index + 1, ArrowDown: index + 1, ArrowLeft: index - 1, ArrowUp: index - 1, Home: 0, End: blades.length - 1 }[event.key];
      if (target == null) return;
      event.preventDefault();
      focusAt(target);
    });
  });
}

/* ------------------------------------------------------------------ */
/* small charts                                                       */
/* ------------------------------------------------------------------ */

/* One tick per trial from a run's totals (proportional above 48 trials). */
export function verdictStrip(totals = {}) {
  const total = Number(totals.trials || 0);
  if (!total) return '<span class="muted tiny">no trials</span>';
  const pass = Number(totals.passed || 0), fail = Number(totals.failed || 0), excluded = Number(totals.excluded || 0);
  const pending = Math.max(0, total - pass - fail - excluded);
  const groups = [["pass", pass], ["fail", fail], ["queued", pending], ["gap", excluded && total > excluded ? 1 : 0], ["excluded", excluded]];
  const cells = groups.map(([kind, count]) => {
    if (!count) return "";
    if (kind === "gap") return '<i class="gap"></i>';
    return total <= 48 ? `<i class="${kind}"></i>`.repeat(count) : `<i class="${kind}" style="flex-grow:${count}"></i>`;
  }).join("");
  return `<span class="strip" role="img" aria-label="${pass} passed, ${fail} failed, ${excluded} excluded, ${pending} not finished">${cells}</span>`;
}

export function durationChart(trials, describe, fmtDuration) {
  const timed = trials.filter((trial) => Number(trial.duration_s) > 0).sort((a, b) => a.duration_s - b.duration_s);
  if (timed.length < 2) return "";
  const longest = timed[timed.length - 1].duration_s;
  const mid = Math.floor(timed.length / 2);
  const median = timed.length % 2 ? timed[mid].duration_s : (timed[mid - 1].duration_s + timed[mid].duration_s) / 2;
  return `<figure class="chart mb-24" data-duration-chart>
    <figcaption><strong>Trial durations</strong><span>median ${esc(fmtDuration(median))} · longest ${esc(fmtDuration(longest))}</span></figcaption>
    <div class="bars" style="${timed.length > 100 ? "gap:1px" : ""}">${timed.map((trial) => `<button type="button" tabindex="-1" class="${trialKind(trial)}" data-trial="${esc(trial.trial_id)}" style="--h:${Math.max(4, 100 * trial.duration_s / longest).toFixed(1)}%" title="${esc(`${trial.task_id} · ${describe(trial).result} · ${fmtDuration(trial.duration_s)}`)}" aria-label="${esc(`${trial.task_id} ${fmtDuration(trial.duration_s)}`)}"></button>`).join("")}</div>
    <div class="axis"><span>shortest</span><span>longest</span></div>
  </figure>`;
}

/* Trials and attempts over time, from trial.state events. Returns "" when the
 * events cannot place a trial in time. */
export function gantt(trials, events, describe, fmtDuration, now = Date.now() / 1000) {
  const steps = new Map();
  for (const event of events) {
    if (event.kind !== "trial.state" || !event.trial_id || !event.ts) continue;
    if (!steps.has(event.trial_id)) steps.set(event.trial_id, []);
    steps.get(event.trial_id).push({ ts: Number(event.ts), to: event.data?.to || "" });
  }
  const phaseOf = { PROVISIONING: "setup", READY: "setup", RUNNING: "run", COLLECTING: "verify", VERIFYING: "verify" };
  const rows = trials.map((trial) => {
    const list = (steps.get(trial.trial_id) || []).sort((a, b) => a.ts - b.ts);
    const segments = [];
    const attempts = [];
    const live = trialKind(trial) === "running";
    list.forEach((step, i) => {
      if (step.to === "PROVISIONING") attempts.push(step.ts);
      const phase = phaseOf[step.to];
      const end = list[i + 1]?.ts ?? (live ? now : null);
      if (phase && end != null) segments.push({ phase, from: step.ts, to: Math.max(end, step.ts) });
    });
    return { trial, segments, attempts };
  }).filter((row) => row.segments.length);
  if (!rows.length) return "";
  const t0 = Math.min(...rows.map((row) => row.segments[0].from));
  const t1 = Math.max(...rows.map((row) => row.segments[row.segments.length - 1].to));
  const span = t1 - t0;
  if (!(span > 0)) return "";
  const pos = (ts) => (100 * (ts - t0) / span).toFixed(2);
  rows.sort((a, b) => a.segments[0].from - b.segments[0].from || byTask(a.trial, b.trial));
  return `<figure class="chart gantt mb-24" data-gantt>
    <figcaption><strong>Trials over time</strong><span>thin: setup · solid: agent · faded: verification · white tick: retry${rows.length < trials.length ? ` · ${num(trials.length - rows.length)} without timing` : ""}</span></figcaption>
    ${rows.map(({ trial, segments, attempts }) => {
      const kind = trialKind(trial);
      return `<div class="gantt-row ${kind}" data-gantt-row><button type="button" class="table-open" data-trial="${esc(trial.trial_id)}" title="${esc(trial.task_id)}">${esc(trial.task_id)}</button>
        <span class="gantt-track" role="img" aria-label="${esc(`${describe(trial).result}, started ${fmtDuration(segments[0].from - t0)} after the first trial, ${attempts.length || 1} attempt(s)`)}">${segments.map((s) => `<i class="${s.phase}" style="left:${pos(s.from)}%;width:${Math.max(0, pos(s.to) - pos(s.from)).toFixed(2)}%"></i>`).join("")}${attempts.slice(1).map((ts) => `<i class="mark" style="left:${pos(ts)}%"></i>`).join("")}</span>
        <span class="gantt-end"><span class="key ${kind}" aria-hidden="true"></span>${esc(describe(trial).duration)}</span></div>`;
    }).join("")}
    <div class="axis">${[0, 0.25, 0.5, 0.75, 1].map((f) => `<span>${esc(f ? fmtDuration(span * f) : "0s")}</span>`).join("")}</div>
  </figure>`;
}

/* Observed and reserved use against one cap. Reservations are not spend. */
export function meter({ label, observed, reserved = 0, cap, format, note = "" }) {
  if (!(cap > 0)) return "";
  const a = Math.min(100, 100 * observed / cap);
  const b = Math.min(100 - a, 100 * reserved / cap);
  const text = `${format(observed)} used${reserved > 0 ? `, ${format(reserved)} reserved` : ""}, cap ${format(cap)}`;
  return `<div class="meter" role="img" aria-label="${esc(`${label || "Budget"}: ${text}`)}">
    ${label ? `<div class="meter-label"><span>${esc(label)}</span><span>${esc(text)}</span></div>` : ""}
    <div class="meter-track"><i class="observed" style="width:${observed > 0 ? Math.max(a, 0.6).toFixed(2) : 0}%"></i>${reserved > 0 ? `<i class="reserved" style="width:${Math.max(b, 0.6).toFixed(2)}%"></i>` : ""}</div>
    ${note ? `<small>${esc(note)}</small>` : ""}</div>`;
}

/* Pass rate across comparable runs, oldest first. */
export function scoreTrend(runs, label, when) {
  if (runs.length < 3) return "";
  return `<figure class="chart" data-score-trend>
    <figcaption><strong>Score across runs</strong><span>${esc(label)} · pass rate of scored trials</span></figcaption>
    <div class="trend">${runs.map((run) => {
      const pct = Math.round(100 * run.totals.passed / run.totals.scored);
      const text = `${run.harness?.name || run.run_id}: ${run.totals.passed} of ${run.totals.scored} passed${run.totals.excluded ? `, ${run.totals.excluded} excluded` : ""}`;
      return `<div><a href="#/runs/${encodeURIComponent(run.run_id)}" aria-label="${esc(text)}" title="${esc(text)}"><b>${pct}%</b><i style="--h:${pct * 0.8}%"></i></a><span>${esc(when(run))}</span></div>`;
    }).join("")}</div>
  </figure>`;
}

/* Pair two reports' per-task rows. A task compares only when both runs scored
 * it; excluded, unfinished and unrun tasks are "none" everywhere on the page. */
export function pairTasks(rowsA, rowsB) {
  const a = new Map(rowsA.map((row) => [row.task_id, row]));
  const b = new Map(rowsB.map((row) => [row.task_id, row]));
  const scored = (row) => (row ? row.passed + row.failed : 0);
  return [...new Set([...a.keys(), ...b.keys()])].sort().map((id) => {
    const left = a.get(id), right = b.get(id);
    let group = "none";
    if (scored(left) && scored(right)) {
      const delta = left.passed / scored(left) - right.passed / scored(right);
      group = delta > 0 ? "a" : delta < 0 ? "b" : "same";
    }
    return { id, a: left, b: right, group };
  });
}

/* Pass counts for both runs over the comparable tasks only. */
export function pairedTotals(pairs) {
  const total = (side) => pairs.filter((pair) => pair.group !== "none").reduce((sum, pair) => (
    { passed: sum.passed + pair[side].passed, scored: sum.scored + pair[side].passed + pair[side].failed }
  ), { passed: 0, scored: 0 });
  return { tasks: pairs.filter((pair) => pair.group !== "none").length, a: total("a"), b: total("b") };
}

const GROUPS = [["a", "A better"], ["b", "B better"], ["same", "Same"], ["none", "Not comparable"]];

/* With one trial per task a rate is only pass or fail, so show the marks. */
function outcomeList(pairs) {
  const mark = (row) => {
    const [kind, label] = !row ? ["queued", "Not run"]
      : row.passed ? ["pass", "Passed"]
        : row.failed ? ["fail", "Failed"]
          : row.excluded ? ["excluded", "Excluded"] : ["queued", "Not finished"];
    return `<span class="outcome"><span class="key ${kind}" aria-hidden="true"></span>${label}</span>`;
  };
  return `<figure class="chart outcomes mb-24" data-outcomes>
    <figcaption><strong>Results by task</strong><span>one trial per task</span></figcaption>
    <div class="pair-row pair-head"><span>Task</span><span>Run A</span><span>Run B</span></div>
    ${GROUPS.map(([group, title]) => {
      const rows = pairs.filter((pair) => pair.group === group);
      return rows.length ? `<section data-group="${group}"><h3>${title} <b>${num(rows.length)}</b></h3>${rows.map((pair) => `<div class="pair-row" data-pair><span>${esc(pair.id)}</span>${mark(pair.a)}${mark(pair.b)}</div>`).join("")}</section>` : "";
    }).join("")}
  </figure>`;
}

export function compareChart(pairs) {
  if (!pairs.length) return "";
  const repeated = pairs.some(({ a, b }) => [a, b].some((row) => row && row.passed + row.failed > 1));
  return repeated ? dumbbell(pairs) : outcomeList(pairs);
}

/* Paired pass rate per task: A is a filled dot, B a ring. */
function dumbbell(rows) {
  if (!rows.length) return "";
  const rate = (side) => (side && side.passed + side.failed ? 100 * side.passed / (side.passed + side.failed) : null);
  return `<figure class="chart mb-24" data-dumbbell>
    <figcaption><strong>Pass rate by task</strong><span><span class="key-a"></span> Run A &nbsp; <span class="key-b"></span> Run B</span></figcaption>
    ${rows.map(({ id, a, b }) => {
      const ra = rate(a), rb = rate(b);
      const say = (r, side) => (side ? (r == null ? "no scored trials" : `${Math.round(r)}%`) : "not run");
      const paired = ra != null && rb != null;
      const delta = paired ? Math.round(ra - rb) : null;
      return `<div class="dumbbell-row" data-pair="${paired ? "paired" : "none"}"><span>${esc(id)}</span>
        <span class="dumbbell-track" role="img" aria-label="${esc(`A ${say(ra, a)}, B ${say(rb, b)}`)}">${paired && ra !== rb ? `<i class="link-line" style="left:${Math.min(ra, rb)}%;width:${Math.abs(ra - rb)}%"></i>` : ""}${rb != null ? `<i class="b" style="left:${rb}%"></i>` : ""}${ra != null ? `<i class="a" style="left:${ra}%"></i>` : ""}</span>
        <span class="right ${delta > 0 ? "delta-up" : delta < 0 ? "delta-down" : "delta-flat"}">${paired ? `${delta > 0 ? "+" : ""}${delta} pp` : "Not comparable"}</span></div>`;
    }).join("")}
    <div class="dumbbell-row" style="border:0"><span></span><span class="axis"><span>0%</span><span>50%</span><span>100%</span></span><span></span></div>
  </figure>`;
}
