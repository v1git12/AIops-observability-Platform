/* AIOps Agents UI. Vanilla JS, one SSE connection feeding a small store, one render function per tab.
   Untrusted text (LLM output, log lines, agent names) is only ever inserted with textContent / text nodes. */
"use strict";

// ---------------------------------------------------------------- helpers
const $ = (sel, el = document) => el.querySelector(sel);
const SVGNS = "http://www.w3.org/2000/svg";

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") el.style.cssText = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
function svg(tag, attrs, ...kids) {
  const el = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
  for (const kid of kids.flat()) if (kid) el.append(kid);
  return el;
}
const icon = (paths) => svg("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" }, ...paths.map((d) => svg("path", { d })));

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts,
    body: opts.body ? JSON.stringify(opts.body) : undefined });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) throw new Error((data && (data.detail?.[0]?.msg || data.detail)) || `${res.status} ${res.statusText}`);
  return data;
}
function toast(msg, err = false) {
  const t = h("div", { class: "toast" + (err ? " err" : "") }, msg);
  $("#toasts").append(t);
  setTimeout(() => t.remove(), err ? 7000 : 3500);
}
const guard = (fn) => async (...a) => { try { return await fn(...a); } catch (e) { toast(e.message, true); } };
const clock = (iso) => { const d = new Date(iso); return d.toTimeString().slice(0, 8) + "." + String(d.getMilliseconds()).padStart(3, "0"); };
const secs = (ms) => (ms / 1000).toFixed(ms < 10000 ? 2 : 1) + "s";
const slug = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");

// inline markdown subset (bold, code, bullets) built from DOM nodes, never innerHTML
function inline(text) {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).filter(Boolean).map((p) =>
    p.startsWith("**") ? h("strong", null, p.slice(2, -2)) : p.startsWith("`") ? h("code", null, p.slice(1, -1)) : p);
}
function markdown(text) {
  const out = []; let list = null;
  for (const line of String(text).split("\n")) {
    const m = line.match(/^\s*[-*]\s+(.*)/);
    if (m) { if (!list) { list = h("ul"); out.push(list); } list.append(h("li", null, inline(m[1]))); }
    else { list = null; if (line.trim()) out.push(h("p", null, inline(line))); }
  }
  return out;
}

// ---------------------------------------------------------------- constants
const AGENTS = {
  observability: { name: "Observability", color: "var(--obs)", role: "Detects breaches" },
  sre: { name: "SRE", color: "var(--sre)", role: "Runbook fixes" },
  rca: { name: "RCA", color: "var(--rca)", role: "Root cause" },
  human: { name: "Human", color: "var(--human)", role: "Decides" },
};
const TABS = [
  { id: "dashboard", title: "Dashboard", short: "Dashboard", ic: ["M3 3h7v9H3z", "M14 3h7v5h-7z", "M14 12h7v9h-7z", "M3 16h7v5H3z"] },
  { id: "incidents", title: "Incidents", short: "Incidents", ic: ["M12 3l9 16H3z", "M12 10v4", "M12 17v.01"] },
  { id: "telemetry", title: "Live Telemetry", short: "Telemetry", ic: ["M3 12h3l2-6 4 12 3-9 2 3h4"] },
  { id: "control", title: "Chat & Control", short: "Chat & Control", ic: ["M21 12a8 8 0 0 1-11.5 7.2L4 20l1-4.6A8 8 0 1 1 21 12z"] },
  { id: "live", title: "Live Agents", short: "Live Agents", ic: ["M3 12h4l3-8 4 16 3-8h4"] },
  { id: "kpi", title: "Agent KPIs", short: "KPIs", ic: ["M4 20V10", "M10 20V4", "M16 20v-7", "M22 20H2"] },
  { id: "runbook", title: "Runbook", short: "Runbook", ic: ["M6 3h9l4 4v14H6z", "M14 3v5h5", "M9 13h7", "M9 17h7"] },
];
const OPEN = new Set(["DETECTED", "TRIAGING", "FIXING", "ESCALATED_RCA", "AWAITING_HUMAN"]);
const STATE_LABEL = { DETECTED: "Detected", TRIAGING: "Triaging", FIXING: "Fixing", RESOLVED: "Resolved", ESCALATED_RCA: "RCA analysing",
  AWAITING_HUMAN: "Awaiting human", CLOSED: "Closed", DISMISSED: "Dismissed (false alarm)", FAILED: "Failed" };
const STATUS = { // icon + label always accompany the color
  good: { label: "On target", color: "var(--good)", path: "M4 12.5l5 5L20 6.5" },
  warn: { label: "Near target", color: "var(--warning)", path: "M12 4l9 16H3z" },
  bad: { label: "Off target", color: "var(--critical)", path: "M6 6l12 12M18 6L6 18" },
  info: { label: "Tracking", color: "var(--text-2)", path: "M12 12m-2 0a2 2 0 1 0 4 0a2 2 0 1 0-4 0" },
  na: { label: "No data yet", color: "var(--text-3)", path: "M5 12h14" },
};

// ---------------------------------------------------------------- store
const S = {
  tab: location.hash.slice(1) || "dashboard", tel: null, telErr: null, dash: null, dashErr: null, dashHist: [], feed: [], work: [],
  config: null, scenarios: [], sim: { active: null }, actions: {}, incidents: [], runbook: [], kpis: null, demo: { running: false },
  selected: null, auto: true, details: {}, // incident id -> detail (handoffs, events)
  chat: [], chatBusy: false, connected: false,
  hitl: {}, // per-incident form state so SSE re-renders never lose what the user typed
  kpiAgent: "overview", kpiTable: false,
  tl: { id: null, lastId: 0 },
};
const curIncident = () => S.incidents.find((i) => i.incident_id === S.selected) || null;
const openIncident = () => S.incidents.find((i) => OPEN.has(i.state)) || null;

async function loadIncidents() {
  S.incidents = await api("/api/incidents");
  if (S.auto || !curIncident()) S.selected = (openIncident() || S.incidents[0] || {}).incident_id || null;
  if (S.selected) await loadDetail(S.selected);
}
async function loadDetail(id) { S.details[id] = await api(`/api/incidents/${id}`); }
const loadSim = async () => { S.sim = await api("/api/sim/status"); };
const loadRunbook = async () => { S.runbook = await api("/api/runbook"); };
const loadKpis = async () => { S.kpis = await api("/api/kpis"); };
const loadDemo = async () => { S.demo = await api("/api/demo/status"); };

// ---------------------------------------------------------------- SSE
let refreshTimer = null;
function connect() {
  const es = new EventSource("/api/events");
  es.onopen = () => { S.connected = true; renderChips(); };
  es.onerror = () => { S.connected = false; renderChips(); };
  es.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error(e); } };
}
const FEED_SKIP = new Set(["tool.called", "tool.result", "step.started", "system.hello", "llm.called"]);
let dashTimer = null;
const WORK_TYPES = new Set(["tool.called", "tool.result", "tool.error", "llm.called", "step.started", "step.finished", "handoff.created", "agent.error"]);
let incTimer = null;
function onEvent(ev) {
  if (WORK_TYPES.has(ev.type)) { S.work.push(ev); if (S.work.length > 60) S.work.shift(); if (S.tab === "dashboard") paintWork(); }
  if (ev.type === "autopilot.state" && S.dash) { S.dash.autopilot = ev.data; if (S.tab === "dashboard") paintAutopilot(); }
  if (S.tab === "incidents" && ev.incident_id && ev.incident_id === S.selected) { clearTimeout(incTimer); incTimer = setTimeout(paintIncidents, 300); }
  if (!FEED_SKIP.has(ev.type)) { S.feed.push(ev); if (S.feed.length > 80) S.feed.shift(); if (S.tab === "dashboard") paintFeed(); }
  if (S.tab === "dashboard" && (!FEED_SKIP.has(ev.type) || ev.type === "step.started" || ev.type === "llm.called")) { clearTimeout(dashTimer); dashTimer = setTimeout(() => pollDashboard(true), 250); }
  if (ev.type.startsWith("sim.")) { loadSim().then(() => { renderChips(); if (S.tab === "control") renderControl(); }); }
  if (ev.type === "demo.progress") { S.demo = ev.data; if (S.tab === "control") renderControl(); }
  if (ev.type === "runbook.updated") loadRunbook().then(() => { if (S.tab === "runbook") renderRunbook(); });
  if (ev.type === "llm.called") renderChips();
  const d = ev.incident_id && S.details[ev.incident_id];
  if (d && ev.id > (d.events.at(-1)?.id || 0)) d.events.push(ev);
  if (ev.incident_id && S.tab === "live" && ev.incident_id === S.selected) appendTimeline(ev);
  const structural = ["incident.opened", "incident.restored", "incident.state", "incident.closed", "incident.failed", "handoff.created", "human.decision",
    "human.fix_applied", "human.fix_failed", "human.error", "human.limit"].includes(ev.type);
  if (structural) { clearTimeout(refreshTimer); refreshTimer = setTimeout(refreshIncidents, 120); }
  if (ev.type === "step.started" || ev.type === "step.finished" || ev.type === "agent.error") { if (S.tab === "live") renderPipeline(); }
  if (ev.type === "incident.closed" && S.tab === "kpi") loadKpis().then(renderKpi);
  if (["human.error", "human.limit"].includes(ev.type) && ev.data?.message) toast(ev.data.message, true);
  if (ev.type === "human.fix_failed") toast(`Fix ${ev.data.action} did not recover the system; choose another action.`, true);
}
async function refreshIncidents() {
  await loadIncidents();
  renderChips();
  if (S.tab === "control") renderControl(); else if (S.tab === "live") renderLive(); else if (S.tab === "incidents") paintIncidents();
  renderNavBadges();
}

// ---------------------------------------------------------------- shell
function renderNav() {
  const nav = $("#nav"); nav.replaceChildren();
  for (const t of TABS) {
    nav.append(h("button", { role: "tab", "aria-selected": String(S.tab === t.id), onclick: () => setTab(t.id) },
      svg("svg", { viewBox: "0 0 24 24" }, ...t.ic.map((d) => svg("path", { d }))), h("span", { class: "lbl" }, t.short),
      t.id === "control" ? h("span", { class: "badge", id: "badge-control" }) : null));
  }
  renderNavBadges();
}
function renderNavBadges() {
  const b = $("#badge-control"); if (!b) return;
  const wait = S.incidents.filter((i) => i.state === "AWAITING_HUMAN").length;
  b.replaceChildren(wait ? h("span", { class: "chip", title: "Incident awaiting your decision" }, h("span", { class: "dot warn pulse" }), wait) : "");
}
function renderChips() {
  const c = $("#topChips"); if (!c) return;
  const cfg = S.config, a = S.sim.active;
  c.replaceChildren(
    cfg ? h("span", { class: "chip", title: cfg.mock ? "No OPENROUTER_API_KEY set: deterministic mock LLM" : "Live model via OpenRouter" },
      h("span", { class: "dot " + (cfg.mock ? "warn" : "live") }), cfg.mock ? "Mock LLM (offline)" : `Live · ${cfg.model}`) : "",
    h("span", { class: "chip" }, h("span", { class: "dot " + (a ? "bad pulse" : "live") }),
      a ? `Fault: ${a.scenario_id}${a.recovering ? " (recovering)" : ""}` : "System healthy"),
    h("span", { class: "chip", title: "Server-sent events stream" }, h("span", { class: "dot " + (S.connected ? "live" : "bad") }),
      S.connected ? "Live stream" : "Reconnecting…"));
  $("#railFoot").textContent = cfg ? (cfg.mock ? "Mock mode · set OPENROUTER_API_KEY in .env for live" : "OpenRouter connected") : "";
}
function setTab(id) {
  S.tab = id; location.hash = id;
  renderNav(); $("#pageTitle").textContent = TABS.find((t) => t.id === id).title;
  ({ dashboard: renderDashboard, incidents: renderIncidents, telemetry: renderTelemetry, control: renderControl, live: renderLive, kpi: renderKpiTab, runbook: renderRunbook })[id]();
}

// ---------------------------------------------------------------- autopilot + agents-at-work (dashboard)
const AP_PHASE = { off: "Off", waiting: "Waiting for the next incident", incident: "Incident in progress", awaiting_human: "Waiting for a decision" };
function paintAutopilot() {
  const box = $("#dAuto"), ap = S.dash?.autopilot; if (!box || !ap) return;
  if (box.contains(document.activeElement) && document.activeElement.tagName !== "BODY") return; // never steal focus from a control being used
  const post = guard(async (body) => { S.dash.autopilot = await api("/api/autopilot", { method: "POST", body }); paintAutopilot(); pollDashboard(true); });
  const opts = (vals, cur, fmtv) => (vals.includes(cur) ? vals : [...vals, cur].sort((a, b) => a - b)).map((v) => h("option", { value: v, selected: v === cur }, fmtv(v)));
  const sel = (label, vals, cur, key, fmtv, disabled) => h("label", { class: "field" }, label, h("select", { disabled, onchange: (e) => post({ [key]: Number(e.target.value) }) }, opts(vals, cur, fmtv)));
  const chk = (label, key) => h("label", { class: "row", style: "cursor:pointer" }, h("input", { type: "checkbox", checked: ap[key], onchange: (e) => post({ [key]: e.target.checked }) }), h("span", null, label));
  const status = ap.phase === "waiting" && ap.next_in_s != null ? `Next incident in ${Math.ceil(ap.next_in_s)}s` : AP_PHASE[ap.phase];
  const live = S.config && !S.config.mock;
  box.replaceChildren(
    h("div", { class: "row spread wrap" },
      h("div", { class: "row" }, h("span", { class: "chip" }, h("span", { class: "dot " + (ap.enabled ? "live pulse" : "") }), status),
        ap.enabled ? h("span", { class: "muted sm" }, `${ap.injected} generated${ap.remaining != null ? ` · ${ap.remaining} left in budget` : ""}`) : null),
      h("button", { class: "btn " + (ap.enabled ? "" : "primary"), onclick: () => post({ enabled: !ap.enabled }) }, ap.enabled ? "■ Stop autopilot" : "▶ Start autopilot")),
    h("div", { class: "ap-grid" },
      sel("New incident every", [15, 30, 60, 120], ap.interval_s, "interval_s", (v) => v + " s"),
      sel("Stop after", [3, 5, 10, 25, 0], ap.limit, "limit", (v) => (v ? v + " incidents" : "never")),
      sel("Auto-approve after", [5, 10, 15, 30], ap.human_delay_s, "human_delay_s", (v) => v + " s", !ap.auto_human),
      h("div", { class: "stack", style: "gap:6px;justify-content:center" }, chk("Act as the human (approve the top hypothesis)", "auto_human"), chk("Learn approved fixes into the runbook", "learn"))),
    live ? h("div", { class: "faint sm", style: "margin-top:8px" }, "Live LLM mode: each generated incident makes 3-4 model calls (roughly $0.02-0.05). The budget stops autopilot automatically.") : null);
}
function paintWork() {
  const box = $("#dWork"); if (!box || S.tab !== "dashboard") return;
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60 || !box.children.length;
  const running = Object.entries(S.dash?.agents || {}).filter(([, a]) => a.status === "running" || a.status === "waiting");
  const rows = S.work.map((ev) => {
    const d = describe(ev), ag = AGENTS[ev.agent], hand = ev.type === "handoff.created";
    return h("div", { class: "tl" + (hand ? " handoff" : "") + (d.cls === "error" ? " error" : "") },
      h("span", { class: "time" }, clock(ev.ts)), h("span", { class: "agent-tag" }, ag ? [h("i", { style: `background:${ag.color}` }), ag.name] : "system"),
      h("div", { class: "what" }, h("span", { class: "ic" }, d.ic), d.text));
  });
  if (!rows.length) rows.push(h("div", { class: "empty" }, "The agents are idle. Start autopilot above, or inject a scenario in Chat & Control, and watch them work here."));
  box.replaceChildren(...rows, ...running.map(([k, a]) => h("div", { class: "working" }, h("span", { class: "dot live pulse" }),
    h("b", null, AGENTS[k].name), a.status === "waiting" ? " is waiting for your decision" : a.tool ? ` is running ▸ ${a.tool}` : " is thinking…")));
  if (stick) box.scrollTop = box.scrollHeight;
}

// ---------------------------------------------------------------- tab: incidents
const incDuration = (i) => { const end = i.resolved_at ? new Date(i.resolved_at) : new Date(); const sec = (end - new Date(i.opened_at)) / 1000; return sec < 90 ? sec.toFixed(0) + " s" : (sec / 60).toFixed(1) + " min"; };
function renderIncidents() {
  $("#view").replaceChildren(h("div", { class: "cols inc-cols" },
    h("section", { class: "card" }, h("div", { class: "row spread" }, h("h2", { style: "margin:0" }, "All incidents"), h("span", { class: "faint", id: "incCount", style: "font-size:12px" })), h("div", { class: "feed tall", id: "incList" })),
    h("div", { class: "stack", id: "incDetail" })));
  paintIncidents();
  if (S.selected && !S.details[S.selected]) loadDetail(S.selected).then(paintIncidents).catch(() => {});
}
function paintIncidents() {
  if (S.tab !== "incidents" || !$("#incList")) return;
  $("#incCount").textContent = `${S.incidents.length} total · ${S.incidents.filter((i) => OPEN.has(i.state)).length} open`;
  $("#incList").replaceChildren(...(S.incidents.length ? S.incidents.map((i) => h("button", { class: "frow inc" + (i.incident_id === S.selected ? " sel" : ""),
    onclick: guard(async () => { S.selected = i.incident_id; S.auto = false; await loadDetail(i.incident_id); paintIncidents(); }) },
    h("span", { class: "grow" }, h("div", { class: "row spread" }, h("b", null, i.title), h("span", { class: "sev " + i.severity }, i.severity)),
      h("div", { class: "row wrap sm", style: "margin-top:4px" }, h("span", { class: "faint" }, clock(i.opened_at).slice(0, 8) + " · " + i.service + " · " + incDuration(i)), stateChip(i.state),
        i.resolved_by ? h("span", { class: "faint" }, "by " + i.resolved_by) : null)))) : [h("div", { class: "empty" }, "No incidents yet. Start autopilot on the Dashboard to generate them, or inject one in Chat & Control.")]));
  const inc = curIncident(), d = inc && S.details[inc.incident_id], box = $("#incDetail");
  if (!inc) { box.replaceChildren(h("section", { class: "card" }, h("div", { class: "empty" }, "Select an incident to see what each agent did."))); return; }
  if (!d) { box.replaceChildren(h("section", { class: "card" }, h("div", { class: "empty" }, "Loading…"))); return; }
  const ev = d.events, hs = d.handoffs, rca = [...hs].reverse().find((x) => x.from_agent === "rca");
  const tile = (l, v) => h("div", { class: "tile" }, h("div", { class: "v", style: "font-size:20px" }, v), h("div", { class: "l" }, l));
  const per = ["observability", "sre", "rca"].map((a) => {
    const mine = ev.filter((e) => e.agent === a), fin = mine.filter((e) => e.type === "step.finished"), llm = mine.filter((e) => e.type === "llm.called");
    return { a, steps: fin.length, ms: fin.reduce((x, e) => x + (e.data.duration_ms || 0), 0), tools: mine.filter((e) => e.type === "tool.called").length,
      tokens: llm.reduce((x, e) => x + (e.data.input_tokens || 0) + (e.data.output_tokens || 0), 0), calls: llm.length, err: mine.some((e) => e.type === "agent.error") };
  });
  const milestones = ev.filter((e) => ["incident.opened", "incident.state", "handoff.created", "human.decision", "human.fix_applied", "human.fix_failed", "human.error", "incident.closed", "incident.failed", "agent.error"].includes(e.type));
  box.replaceChildren(
    h("section", { class: "card" }, h("div", { class: "row spread wrap" }, h("h2", { style: "margin:0" }, inc.title), stateChip(inc.state)),
      h("div", { class: "faint mono", style: "margin:4px 0 12px" }, inc.incident_id),
      h("div", { class: "tiles" }, tile("Severity", inc.severity), tile("Service", inc.service), tile("Duration", incDuration(inc) + (inc.resolved_at ? "" : " (running)")),
        tile("Resolved by", inc.resolved_by || (inc.resolved_at ? "no one (" + (inc.resolution || "").replace(/_/g, " ") + ")" : "open")), tile("RCA rounds", inc.rounds || 1), tile("Handoffs", hs.length)),
      inc.state === "AWAITING_HUMAN" ? h("div", { class: "callout alert", style: "margin-top:12px" }, h("div", { class: "row spread wrap" }, h("span", null, h("b", null, "Waiting for a human decision. "), "Review the hypotheses below, or let autopilot decide."),
        h("button", { class: "btn primary sm", onclick: () => setTab("control") }, "Decide now →"))) : null),
    h("section", { class: "card" }, h("h2", null, "What each agent did"), h("div", { class: "tiles", style: "grid-template-columns:repeat(3,1fr)" }, per.map((p) =>
      h("div", { class: "tile" }, h("div", { class: "agent-tag" }, h("i", { style: `background:${AGENTS[p.a].color}` }), AGENTS[p.a].name),
        h("div", { class: "v", style: "font-size:18px;margin-top:6px" }, p.steps ? secs(p.ms) : "—"),
        h("div", { class: "l" }, p.steps ? `${p.steps} run${p.steps > 1 ? "s" : ""} · ${p.tools} tool calls · ${p.calls} LLM call${p.calls === 1 ? "" : "s"} · ${p.tokens.toLocaleString()} tokens` : "did not run"), p.err ? h("span", { class: "status", style: "margin-top:4px" }, statusIcon(STATUS.bad), "error") : null)))),
    h("section", { class: "card" }, h("div", { class: "row spread", style: "margin-bottom:8px" }, h("h2", { style: "margin:0" }, "Journey: state changes, handoffs and decisions"),
      h("button", { class: "btn sm ghost", onclick: () => { S.auto = false; setTab("live"); } }, "Full event log →")), h("div", { class: "timeline", style: "max-height:420px" }, milestones.length ? milestones.map(tlRow) : h("div", { class: "empty" }, "No events yet."))),
    rca ? h("section", { class: "card" }, h("h2", null, `Root-cause hypotheses (round ${rca.payload.analysis_round || 1})`), h("p", { class: "muted", style: "margin:0 0 10px" }, rca.payload.narrative || rca.summary),
      (rca.payload.hypotheses || []).map((x) => h("div", { class: "hyp", style: "cursor:default" }, h("div", { class: "row" }, h("span", { class: "rank" }, x.rank), h("div", { class: "grow" }, h("b", null, x.root_cause)),
        h("div", { class: "meter" }, h("i", { style: `width:${Math.round(x.confidence * 100)}%` })), h("span", { class: "num muted" }, Math.round(x.confidence * 100) + "%")),
        h("div", { class: "row wrap", style: "margin-top:8px" }, x.evidence.map(evChip)), h("div", { style: "margin-top:8px" }, h("span", { class: "muted" }, "Suggested fix: "), x.recommended_fix, x.fix_action ? h("code", { class: "mono", style: "margin-left:6px" }, x.fix_action) : null)))) : null);
}

// ---------------------------------------------------------------- tab: dashboard (whole-app live overview)
function trendChart(pts, fmtFn, label, minSpan) {
  const W = 320, H = 56, pad = 5;
  if (pts.length < 2) return h("div", { class: "trend none" }, "Collecting samples…");
  let lo = Math.min(...pts), hi = Math.max(...pts);
  if (hi - lo < minSpan) { const mid = (hi + lo) / 2; lo = mid - minSpan / 2; hi = mid + minSpan / 2; }
  if (lo > 0 && lo < (hi - lo)) lo = 0;
  const span = hi - lo, x = (i) => pad + (i / (pts.length - 1)) * (W - pad * 2), y = (v) => H - pad - ((v - lo) / span) * (H - pad * 2);
  const line = pts.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
  const cross = svg("line", { x1: 0, x2: 0, y1: 2, y2: H, stroke: "var(--text-3)", "stroke-width": "1", opacity: "0" });
  const hov = svg("circle", { r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": "2", opacity: "0" });
  const el = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": `${label} trend, latest ${fmtFn(pts.at(-1))}` },
    svg("path", { d: `${line} L${x(pts.length - 1)} ${H} L${x(0)} ${H} Z`, fill: "var(--series-1)", opacity: "0.1" }),
    svg("path", { d: line, fill: "none", stroke: "var(--series-1)", "stroke-width": "2", "stroke-linejoin": "round", "stroke-linecap": "round" }),
    cross, hov, svg("circle", { cx: x(pts.length - 1), cy: y(pts.at(-1)), r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": "2" }));
  const wrap = h("div", { class: "trend" }, el); let tip = null;
  wrap.addEventListener("pointermove", (e) => {
    const r = el.getBoundingClientRect(), rel = Math.min(Math.max((e.clientX - r.left) / r.width, 0), 1), i = Math.round(rel * (pts.length - 1));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("opacity", "1");
    hov.setAttribute("cx", x(i)); hov.setAttribute("cy", y(pts[i])); hov.setAttribute("opacity", "1");
    tip ||= h("div", { class: "tip" }); document.body.append(tip);
    tip.replaceChildren(h("div", { class: "tv" }, h("i"), fmtFn(pts[i])), h("div", { class: "tl2" }, `${label} · sample ${i + 1} of ${pts.length}`));
    tip.style.left = Math.min(e.clientX + 12, innerWidth - 190) + "px"; tip.style.top = r.top - 52 + "px";
  });
  wrap.addEventListener("pointerleave", () => { cross.setAttribute("opacity", "0"); hov.setAttribute("opacity", "0"); tip?.remove(); tip = null; });
  return wrap;
}
function renderDashboard() {
  const card = (title, id, extra) => h("section", { class: "card" }, h("div", { class: "row spread", style: "margin-bottom:10px" }, h("h2", { style: "margin:0" }, title), extra || null), h("div", { id }));
  $("#view").replaceChildren(h("div", { class: "stack" },
    h("div", { class: "hero", id: "dHero" }, h("div", { class: "empty" }, "Loading…")),
    h("section", { class: "card" }, h("div", { class: "row spread", style: "margin-bottom:10px" }, h("h2", { style: "margin:0" }, "Autopilot · generate incidents automatically"), h("span", { class: "faint", style: "font-size:12px" }, "uses the real pipeline")), h("div", { id: "dAuto" })),
    h("section", { class: "card" }, h("div", { class: "row spread", style: "margin-bottom:10px" }, h("h2", { style: "margin:0" }, "Agent pipeline"), h("span", { class: "faint", id: "dPipeNote", style: "font-size:12px" })), h("div", { class: "pipeline", id: "dPipe" })),
    h("section", { class: "card" }, h("div", { class: "row spread", style: "margin-bottom:8px" }, h("h2", { style: "margin:0" }, "Agents at work"), h("span", { class: "faint", style: "font-size:12px" }, "every tool call, LLM call and handoff, live")), h("div", { class: "timeline", id: "dWork", style: "max-height:300px;min-height:140px" })),
    card("Services", "dSvc", h("button", { class: "btn sm ghost", onclick: () => setTab("telemetry") }, "Open telemetry →")),
    h("div", { class: "trends", id: "dTrends" }),
    h("div", { class: "cols2" }, card("Live activity", "dFeed"), card("Recent incidents", "dInc", h("button", { class: "btn sm ghost", onclick: () => setTab("live") }, "Live agents →"))),
    card("LLM usage", "dLlm")));
  $("#dFeed").className = "feed";
  if (S.dash) paintDashboard(); paintFeed(); paintWork(); pollDashboard(true);
}
async function pollDashboard(force) {
  if (S.tab !== "dashboard" || (!force && (document.hidden || document.querySelector(".tip")))) return;
  try {
    S.dash = await api("/api/dashboard"); S.dashErr = null;
    const sv = S.dash.services, errs = sv.filter((x) => x.red.error_ratio != null);
    S.dashHist.push({ rate: sv.reduce((a, x) => a + (x.red.rate_per_s || 0), 0), err: errs.length ? errs.reduce((a, x) => a + x.red.error_ratio, 0) / errs.length * 100 : 0 });
    if (S.dashHist.length > 90) S.dashHist.shift();
  } catch (e) { S.dashErr = e.message; }
  paintDashboard();
}
function paintDashboard() {
  if (S.tab !== "dashboard" || !$("#dHero")) return;
  const d = S.dash; if (!d) return;
  const inc = d.incidents.open, bad = d.services.filter((x) => x.breached);
  let st;
  if (S.dashErr) st = { t: STATUS.bad, label: "Backend unreachable", sub: S.dashErr };
  else if (inc && inc.state === "AWAITING_HUMAN") st = { t: STATUS.warn, label: "Needs your decision", sub: inc.title, cta: true };
  else if (inc) st = { t: STATUS.warn, label: "Incident in progress", sub: `${inc.title} · ${STATE_LABEL[inc.state]}` };
  else if (bad.length) st = { t: STATUS.bad, label: "Degraded", sub: `${bad.map((x) => x.service).join(", ")} over threshold; agents are confirming` };
  else if (d.sim.active) st = { t: STATUS.warn, label: "Fault injected", sub: "Waiting for the Observability agent to confirm the breach" };
  else st = { t: STATUS.good, label: "All systems healthy", sub: `${d.services.length} services within their limits` };
  const tile = (l, v, sub) => h("div", { class: "tile" }, h("div", { class: "v" }, v), h("div", { class: "l" }, l), sub ? h("div", { class: "faint", style: "font-size:11px" }, sub) : null);
  const inci = d.incidents, pct = (v) => v == null ? "—" : Math.round(v * 100) + "%";
  $("#dHero").replaceChildren(
    h("div", { class: "statcard", style: `--c:${st.t.color}` }, h("div", { class: "row" }, h("span", { class: "bigicon" }, statusIcon(st.t)), h("div", null, h("div", { class: "big" }, st.label), h("div", { class: "muted sm" }, st.sub))),
      h("div", { class: "row spread", style: "margin-top:12px" }, h("span", { class: "chip" }, h("span", { class: "dot " + (S.dashErr ? "bad" : "live pulse") }), `Live · ${new Date(d.generated_at).toTimeString().slice(0, 8)}`),
        st.cta ? h("button", { class: "btn primary sm", onclick: () => setTab("control") }, "Review & decide →") : h("span", { class: "chip" }, d.mode.mock ? "Mock LLM" : d.mode.model))),
    h("div", { class: "tiles" }, tile("Incidents", inci.total, `${inci.by_state.DISMISSED || 0} dismissed`), tile("Auto-resolved by SRE", pct(inci.auto_resolution_rate), `${inci.sre_resolved} incidents`),
      tile("Mean time to resolve", inci.mttr_s == null ? "—" : inci.mttr_s + " s"), tile("LLM calls", d.llm.calls.toLocaleString(), d.llm.all_mock ? "mock, simulated" : `${d.llm.errors} errors`),
      tile("Est. LLM cost", "$" + d.llm.est_cost_usd.toFixed(d.llm.est_cost_usd < 1 ? 4 : 2), d.llm.all_mock ? "mock tokens" : "estimate"),
      tile("Runbook entries", d.runbook.entries, `${d.runbook.learned} learned from humans`)));

  const a = d.agents, order = ["observability", "sre", "rca", "human"];
  const sub = (k) => a[k].status === "running" ? (a[k].tool ? `▸ ${a[k].tool}` : "thinking…") : a[k].status === "waiting" ? "needs your decision" : a[k].status === "error" ? "failed" : a[k].status === "done" ? "step complete" : `${a[k].runs} ${k === "human" ? "decisions" : "runs"} total`;
  const node = (k) => h("div", { class: "node " + a[k].status, style: `--c:${AGENTS[k].color}` }, h("span", { class: "bar" }), h("div", { class: "label" }, h("span", { class: "dot" }), AGENTS[k].name), h("div", { class: "sub" }, sub(k)));
  const arrow = (k) => h("div", { class: "arrow" + (a[k].status !== "idle" ? " on" : "") + (a[k].status === "running" ? " flow" : "") });
  $("#dPipe").replaceChildren(node("observability"), arrow("sre"), node("sre"), arrow("rca"), node("rca"), arrow("human"), node("human"));
  $("#dPipeNote").textContent = inc ? `Incident ${inc.incident_id}` : "No open incident";
  paintAutopilot(); paintWork();

  $("#dSvc").replaceChildren(...d.services.map((x) => {
    const t = x.breached ? STATUS.bad : STATUS.good, r = x.red;
    return h("button", { class: "dsv" + (x.breached ? " breached" : ""), onclick: () => setTab("telemetry") },
      h("div", { class: "row spread" }, h("b", null, x.service), h("span", { class: "status" }, statusIcon(t), x.breached ? "Over threshold" : "Healthy")),
      h("div", { class: "faint sm" }, `${r.rate_per_s ?? "—"} req/s · ${r.error_ratio == null ? "—" : (r.error_ratio * 100).toFixed(1) + "% err"} · ${r.p95_s == null ? "—" : Math.round(r.p95_s * 1000) + " ms p95"}`),
      x.breached ? h("div", { class: "sm" }, x.breaching_metrics.map((m) => METRIC_LABEL[m] || m).join(", ")) : null);
  }));

  const rate = S.dashHist.map((p) => p.rate), err = S.dashHist.map((p) => p.err), lat = d.llm.recent_latency_ms;
  const tcard = (title, val, chart) => h("section", { class: "card" }, h("div", { class: "faint sm" }, title), h("div", { class: "tbig num" }, val), chart);
  $("#dTrends").replaceChildren(
    tcard("Traffic, all services", rate.length ? rate.at(-1).toFixed(0) + " req/s" : "—", trendChart(rate, (v) => v.toFixed(0) + " req/s", "Traffic", 20)),
    tcard("Average error rate", err.length ? err.at(-1).toFixed(1) + " %" : "—", trendChart(err, (v) => v.toFixed(1) + " %", "Error rate", 2)),
    tcard(`LLM latency, last ${lat.length} calls`, lat.length ? lat.at(-1).toLocaleString() + " ms" : "—", trendChart(lat, (v) => Math.round(v).toLocaleString() + " ms", "LLM latency", 200)));

  const rows = d.incidents.recent;
  $("#dInc").replaceChildren(...(rows.length ? rows.map((i) => h("button", { class: "frow", onclick: guard(async () => { S.selected = i.incident_id; S.auto = false; await loadDetail(i.incident_id); setTab("live"); }) },
    h("span", { class: "time" }, clock(i.opened_at).slice(0, 8)), h("span", { class: "grow" }, i.title, h("div", { class: "faint sm" }, i.service + (i.resolved_by ? ` · resolved by ${i.resolved_by}` : ""))), stateChip(i.state)))
    : [h("div", { class: "empty" }, "No incidents yet. Inject a scenario in Chat & Control.")]));

  const L = d.llm, max = Math.max(1, ...Object.values(L.by_agent).map((x) => x.calls));
  const stat = (l, v) => h("div", { class: "rs" }, h("div", { class: "v num" }, v), h("div", { class: "l" }, l));
  $("#dLlm").replaceChildren(h("div", { class: "red5" }, stat("Calls", L.calls.toLocaleString()), stat("Tokens in", L.tokens_in.toLocaleString()), stat("Tokens out", L.tokens_out.toLocaleString()),
    stat("Latency p95", L.p95_ms == null ? "—" : Math.round(L.p95_ms).toLocaleString() + " ms"), stat("Errors · retries", `${L.errors} · ${L.retries}`)),
    h("div", { class: "bars" }, Object.entries(L.by_agent).map(([k, v]) => h("div", { class: "bar-row" }, h("span", { class: "agent-tag" }, h("i", { style: `background:${AGENTS[k].color}` }), AGENTS[k].name),
      h("div", { class: "track" }, h("i", { style: `width:${(v.calls / max) * 100}%;background:${AGENTS[k].color}` })), h("span", { class: "num muted sm" }, `${v.calls} call${v.calls === 1 ? "" : "s"} · ${v.tokens.toLocaleString()} tokens`)))),
    L.all_mock ? h("div", { class: "faint sm", style: "margin-top:8px" }, "Mock LLM: latency and token counts are simulated. Add an OPENROUTER_API_KEY for real numbers.") : null);
}
function paintFeed() {
  const box = $("#dFeed"); if (!box || S.tab !== "dashboard") return;
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60 || !box.children.length;
  box.replaceChildren(...(S.feed.length ? S.feed.map((ev) => {
    const d = describe(ev), ag = AGENTS[ev.agent];
    const kids = [h("span", { class: "time" }, clock(ev.ts).slice(0, 8)), h("span", { class: "agent-tag", style: "width:104px;flex:none" }, ag ? [h("i", { style: `background:${ag.color}` }), ag.name] : h("span", { class: "faint" }, "system")),
      h("span", { class: "grow" }, h("span", { class: "ic" }, d.ic), d.text)];
    const cls = "frow" + (d.cls === "error" ? " err" : "");
    return ev.incident_id ? h("button", { class: cls, onclick: guard(async () => { S.selected = ev.incident_id; S.auto = false; await loadDetail(ev.incident_id); setTab("live"); }) }, kids) : h("div", { class: cls + " static" }, kids);
  }) : [h("div", { class: "empty" }, "Waiting for activity…")]));
  if (stick) box.scrollTop = box.scrollHeight;
}

// ---------------------------------------------------------------- tab: live telemetry (OTel signals from the synthetic services)
const METRIC_LABEL = { "http.server.request.duration": "Latency p95", "http.server.error_ratio": "Error ratio", "process.cpu.utilization": "CPU",
  "system.memory.utilization": "Memory", "system.disk.utilization": "Disk", "db.client.connection.pending_requests": "DB pool pending",
  "messaging.queue.depth": "Queue depth", "cache.hit_ratio": "Cache hit ratio" };
const telUI = { paused: false };
function fmtMetric(name, v) {
  if (v == null) return "—";
  if (name === "http.server.request.duration") return v < 1 ? Math.round(v * 1000) + " ms" : v.toFixed(2) + " s";
  if (name === "http.server.error_ratio") return (v * 100).toFixed(v < 0.1 ? 1 : 0) + " %";
  if (/utilization|hit_ratio/.test(name)) return Math.round(v * 100) + " %";
  return Math.round(v).toLocaleString();
}
function miniChart(name, m) {
  const pts = m.points, W = 160, H = 34, pad = 4;
  if (pts.length < 2) return h("div", { class: "mini faint" }, "…");
  let lo = Math.min(...pts), hi = Math.max(...pts);
  const minSpan = m.threshold ? 0.25 * Math.abs(m.threshold.value) : 0.5 * (Math.abs(hi) || 1); // keep normal noise from looking like an incident
  if (hi - lo < minSpan) { const mid = (hi + lo) / 2; lo = mid - minSpan / 2; hi = mid + minSpan / 2; }
  const span = hi - lo, x = (i) => pad + (i / (pts.length - 1)) * (W - pad * 2), y = (v) => H - pad - ((v - lo) / span) * (H - pad * 2);
  const col = m.breached ? "var(--critical)" : "var(--series-1)";
  const line = pts.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
  const thr = m.threshold && m.threshold.value > lo && m.threshold.value < hi ? y(m.threshold.value) : null;
  const cross = svg("line", { x1: 0, x2: 0, y1: 2, y2: H, stroke: "var(--text-3)", "stroke-width": "1", opacity: "0" });
  const hov = svg("circle", { r: 4, fill: col, stroke: "var(--surface-1)", "stroke-width": "2", opacity: "0" });
  const el = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img",
    "aria-label": `${METRIC_LABEL[name]} trend, latest ${fmtMetric(name, m.latest)}${m.breached ? ", over threshold" : ""}` },
    thr != null ? svg("line", { x1: 0, x2: W, y1: thr, y2: thr, stroke: "var(--serious)", "stroke-width": "1", "stroke-dasharray": "3 3", opacity: ".8" }) : null,
    svg("path", { d: `${line} L${x(pts.length - 1)} ${H} L${x(0)} ${H} Z`, fill: col, opacity: "0.1" }),
    svg("path", { d: line, fill: "none", stroke: col, "stroke-width": "2", "stroke-linejoin": "round", "stroke-linecap": "round" }),
    cross, hov, svg("circle", { cx: x(pts.length - 1), cy: y(pts.at(-1)), r: 4, fill: col, stroke: "var(--surface-1)", "stroke-width": "2" }));
  const wrap = h("div", { class: "mini" }, el); let tip = null;
  const show = (cx) => {
    const r = el.getBoundingClientRect(), rel = Math.min(Math.max((cx - r.left) / r.width, 0), 1), i = Math.round(rel * (pts.length - 1));
    cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("opacity", "1");
    hov.setAttribute("cx", x(i)); hov.setAttribute("cy", y(pts[i])); hov.setAttribute("opacity", "1");
    tip ||= h("div", { class: "tip" }); document.body.append(tip);
    tip.replaceChildren(h("div", { class: "tv" }, h("i"), fmtMetric(name, pts[i])), h("div", { class: "tl2" }, `${METRIC_LABEL[name]} · ${pts.length - 1 - i}s ago`));
    tip.style.left = Math.min(r.left + rel * r.width + 12, innerWidth - 190) + "px"; tip.style.top = r.top - 52 + "px";
  };
  wrap.addEventListener("pointermove", (e) => show(e.clientX));
  wrap.addEventListener("pointerleave", () => { cross.setAttribute("opacity", "0"); hov.setAttribute("opacity", "0"); tip?.remove(); tip = null; });
  return wrap;
}
function serviceCard(sv) {
  const st = sv.breached ? STATUS.bad : STATUS.good, red = sv.red;
  const stat = (l, v) => h("div", { class: "rs" }, h("div", { class: "v num" }, v), h("div", { class: "l" }, l));
  const rows = Object.entries(sv.metrics).map(([name, m]) => h("div", { class: "mrow" + (m.breached ? " breach" : "") },
    h("div", { class: "mt" }, h("span", { class: "ml" }, METRIC_LABEL[name] || name), h("span", { class: "mv num" }, fmtMetric(name, m.latest)),
      m.breached ? h("span", { class: "status" }, statusIcon(STATUS.bad), "Breach") : null),
    miniChart(name, m),
    m.threshold ? h("div", { class: "lim" }, `limit ${m.threshold.op} ${fmtMetric(name, m.threshold.value)}`) : null));
  return h("div", { class: "svc" + (sv.breached ? " breached" : "") },
    h("div", { class: "row spread" }, h("div", null, h("b", null, sv.service), " ", sv.version ? h("span", { class: "chip", style: "font-size:11px;padding:1px 8px" }, "v" + sv.version) : null),
      h("span", { class: "status" }, statusIcon(st), sv.breached ? "Over threshold" : "Healthy")),
    h("div", { class: "red" }, stat("req/s", red.rate_per_s ?? "—"), stat("errors", red.error_ratio == null ? "—" : (red.error_ratio * 100).toFixed(1) + "%"),
      stat("p95", red.p95_s == null ? "—" : Math.round(red.p95_s * 1000) + " ms")), rows);
}
const statusIcon = (t) => svg("svg", { viewBox: "0 0 24 24", fill: "none", stroke: t.color, "stroke-width": "2.6", "stroke-linecap": "round", "stroke-linejoin": "round" }, svg("path", { d: t.path }));
const ns2clock = (ns) => clock(new Date(ns / 1e6).toISOString());

function renderTelemetry() {
  $("#view").replaceChildren(h("div", { class: "stack" },
    h("div", { class: "row spread wrap" }, h("div", { class: "tiles grow", id: "telTiles" }),
      h("div", { class: "row" }, h("span", { class: "chip", id: "telLive" }), h("button", { class: "btn sm", id: "telPause", onclick: () => { telUI.paused = !telUI.paused; if (!telUI.paused) pollTelemetry(); paintTelemetry(); } }, "Pause"))),
    h("div", { class: "svc-grid", id: "telSvc" }, h("div", { class: "empty" }, "Loading OpenTelemetry signals…")),
    h("section", { class: "card" }, h("h2", null, "Service dependencies (from span peer.service)"), h("div", { class: "row wrap", id: "telDeps" })),
    h("div", { class: "cols2" },
      h("section", { class: "card" }, h("div", { class: "row spread" }, h("h2", { style: "margin:0" }, "Recent traces"), h("span", { class: "faint", style: "font-size:12px" }, "click for the span waterfall")), h("div", { class: "feed", id: "telTraces" })),
      h("section", { class: "card" }, h("div", { class: "row spread" }, h("h2", { style: "margin:0" }, "Logs"), h("span", { class: "faint", style: "font-size:12px" }, "OTel LogRecords, correlated to traces")), h("div", { class: "feed", id: "telLogs" })))));
  if (S.tel) paintTelemetry(); pollTelemetry(true);
}
async function pollTelemetry(force) {
  if (S.tab !== "telemetry" || (!force && (telUI.paused || document.hidden || document.querySelector(".tip")))) return;
  try { S.tel = await api("/api/telemetry/overview"); S.telErr = null; } catch (e) { S.telErr = e.message; }
  paintTelemetry();
}
function paintTelemetry() {
  if (S.tab !== "telemetry" || !$("#telSvc")) return;
  const t = S.tel, live = $("#telLive"), pause = $("#telPause");
  if (pause) pause.textContent = telUI.paused ? "Resume" : "Pause";
  if (live) live.replaceChildren(h("span", { class: "dot " + (S.telErr ? "bad" : telUI.paused ? "warn" : "live pulse") }),
    S.telErr ? "Telemetry unavailable" : telUI.paused ? "Paused" : t ? `Live · ${ns2clock(t.now_ns).slice(0, 8)}` : "Connecting…");
  if (!t) return;
  const svcs = t.services, bad = svcs.filter((x) => x.breached).length;
  const rate = svcs.reduce((a, x) => a + (x.red.rate_per_s || 0), 0);
  const errs = svcs.filter((x) => x.red.error_ratio != null);
  const tile = (l, v) => h("div", { class: "tile" }, h("div", { class: "v" }, v), h("div", { class: "l" }, l));
  $("#telTiles").replaceChildren(tile("Services", svcs.length), tile("Over threshold", bad), tile("Requests / s", rate.toFixed(0)),
    tile("Avg error rate", errs.length ? (errs.reduce((a, x) => a + x.red.error_ratio, 0) / errs.length * 100).toFixed(1) + " %" : "—"),
    tile("Traces · logs in view", `${t.traces.length} · ${t.logs.length}`));
  $("#telSvc").replaceChildren(...svcs.map(serviceCard));
  $("#telDeps").replaceChildren(...(t.dependencies.length ? t.dependencies.map((d) => h("span", { class: "chip dep" + (d.errors ? " err" : "") },
    h("b", null, d.from), " → ", h("b", null, d.to), h("span", { class: "faint" }, ` ${d.calls} calls · ${d.avg_ms} ms`), d.errors ? h("span", { class: "status" }, statusIcon(STATUS.bad), `${d.errors} errors`) : null))
    : [h("span", { class: "faint" }, "No cross-service calls yet")]));
  const traces = $("#telTraces");
  traces.replaceChildren(...t.traces.map((tr) => {
    const err = tr.status === "ERROR", e0 = tr.errors[0];
    return h("button", { class: "frow" + (err ? " err" : ""), onclick: () => openEvidence({ kind: "trace", ref: tr.trace_id }) },
      h("span", { class: "time" }, ns2clock(tr.start_ns)),
      h("span", { class: "grow" }, h("b", null, tr.root_service), " ", tr.root, h("div", { class: "faint sm" }, err && e0 ? `${e0.exception_type || "error"}: ${(e0.message || "").slice(0, 90)}` : `${tr.span_count} spans · ${tr.services.length} services · slowest ${tr.slowest_span.name}`)),
      h("span", { class: "num" }, Math.round(tr.duration_ms) + " ms"),
      h("span", { class: "status" }, statusIcon(err ? STATUS.bad : STATUS.good), err ? "ERROR" : "OK"));
  }));
  const logs = $("#telLogs"), stick = logs.scrollHeight - logs.scrollTop - logs.clientHeight < 60 || !logs.children.length;
  logs.replaceChildren(...t.logs.map((l) => h("button", { class: "frow log " + l.severity.toLowerCase(), onclick: () => openEvidence({ kind: "log", ref: String(l.id) }) },
    h("span", { class: "time" }, ns2clock(l.ts_ns)), h("span", { class: "sevtxt" }, l.severity), h("span", { class: "faint" }, l.service), h("span", { class: "grow" }, l.body))));
  if (stick) logs.scrollTop = logs.scrollHeight;
}

// ---------------------------------------------------------------- tab: chat & control
const chatState = { built: false, log: null };
function renderControl() {
  const view = $("#view");
  if (!chatState.built || !view.querySelector("#controlRoot")) {
    view.replaceChildren(h("div", { class: "cols", id: "controlRoot" }, buildChat(), h("div", { class: "stack", id: "controlRight" })));
    chatState.built = true;
  } else if (!view.contains(chatState.log)) { view.replaceChildren(...[]); chatState.built = false; return renderControl(); }
  const right = $("#controlRight"); right.replaceChildren(incidentCard(), controlsCard());
}
function buildChat() {
  const log = h("div", { class: "chat-log", id: "chatLog", "aria-live": "polite" });
  chatState.log = log;
  const input = h("input", { type: "text", id: "chatInput", placeholder: "Ask about incidents, handoffs, the runbook or KPIs…", autocomplete: "off", "aria-label": "Message" });
  const send = guard(async (text) => {
    if (!text.trim() || S.chatBusy) return;
    const history = S.chat.slice(-6).map((m) => ({ role: m.role, content: m.text }));
    S.chat.push({ role: "user", text }); S.chatBusy = true; paintChat();
    try {
      const r = await api("/api/chat", { method: "POST", body: { message: text, history } });
      S.chat.push({ role: "assistant", text: r.answer, cites: r.cited_incidents });
    } catch (e) {
      S.chat.push({ role: "assistant", text: `⚠ I could not answer: ${e.message}. The LLM may be unreachable; the agents and runbook still work.` });
    } finally { S.chatBusy = false; paintChat(); }
  });
  const form = h("form", { onsubmit: (e) => { e.preventDefault(); const t = input.value; input.value = ""; send(t); } },
    input, h("button", { class: "btn primary", type: "submit" }, "Send"));
  const suggest = h("div", { class: "suggest" }, ["What's the current status?", "Why did the last incident happen?", "Show the runbook", "How are the agents performing?"]
    .map((q) => h("button", { type: "button", onclick: () => send(q) }, q)));
  const card = h("section", { class: "card chat" },
    h("div", { class: "chat-head" }, h("div", { class: "row spread" }, h("h2", { style: "margin:0" }, "Incident assistant"),
      h("span", { class: "faint", style: "font-size:12px" }, "Answers from live app state only"))),
    log, h("div", { class: "chat-foot" }, suggest, form));
  paintChat();
  return card;
}
function paintChat() {
  const log = chatState.log; if (!log) return;
  log.replaceChildren();
  if (!S.chat.length) log.append(h("div", { class: "msg" }, h("p", null, "Hi! I can explain what the agents are doing, why an incident happened, what's in the runbook and how the KPIs look."),
    h("p", { class: "muted" }, "Inject a scenario on the right to watch the pipeline work.")));
  for (const m of S.chat) {
    const cites = (m.cites || []).map((id) => h("button", { class: "ev", onclick: () => { S.selected = id; S.auto = false; setTab("live"); loadDetail(id).then(renderLive); } }, h("b", null, "incident"), h("span", null, id)));
    log.append(h("div", { class: "msg " + m.role }, m.role === "user" ? h("p", null, m.text) : markdown(m.text), cites.length ? h("div", { class: "cites" }, cites) : null));
  }
  if (S.chatBusy) log.append(h("div", { class: "msg" }, h("span", { class: "typing" }, h("i"), h("i"), h("i"))));
  log.scrollTop = log.scrollHeight;
}

function controlsCard() {
  const busy = !!S.sim.active || !!openIncident();
  const inject = guard(async (id) => { await api(`/api/scenarios/${id}/inject`, { method: "POST" }); await loadSim(); S.auto = true; renderChips(); renderControl(); });
  const rows = S.scenarios.map((s) => h("div", { class: "scn" },
    h("div", { class: "grow" }, h("div", { class: "t" }, s.title), h("div", { class: "d" }, `${s.service} · ${s.description}`)),
    h("span", { class: "sev " + s.severity }, s.severity),
    h("button", { class: "btn sm", disabled: busy, onclick: () => inject(s.id) }, "Inject")));
  const demo = S.demo || {};
  const startDemo = guard(async () => {
    try { await api("/api/demo/seed", { method: "POST" }); }
    catch (e) {
      if (!/force=true/.test(e.message) || !confirm("Live LLM mode: the demo runs ~9 incidents and will spend tokens on your OpenRouter key. Continue?")) throw e;
      await api("/api/demo/seed?force=true", { method: "POST" });
    }
    await loadDemo(); renderControl();
  });
  return h("section", { class: "card" },
    h("div", { class: "row spread", style: "margin-bottom:10px" }, h("h2", { style: "margin:0" }, "Inject a synthetic incident"),
      S.sim.active ? h("button", { class: "btn sm ghost", onclick: guard(async () => { await api("/api/sim/clear", { method: "POST" }); await loadSim(); renderChips(); renderControl(); }) }, "Clear fault") : null),
    rows.length ? rows : h("div", { class: "empty" }, "Loading scenarios…"),
    h("div", { class: "callout", style: "margin-top:12px" },
      h("div", { class: "row spread wrap" },
        h("div", { class: "grow" }, h("b", null, "Populate the KPIs"), h("div", { class: "muted", style: "font-size:12px" },
          demo.running ? `Running scenario ${demo.step}/${demo.total}: ${demo.current || ""}` : "Runs a mixed sequence of ~9 incidents (acting as the human) so the KPI tab fills up.")),
        demo.running ? h("button", { class: "btn sm", onclick: guard(async () => { await api("/api/demo/stop", { method: "POST" }); await loadDemo(); renderControl(); }) }, "Stop")
          : h("button", { class: "btn sm", disabled: busy, onclick: startDemo }, "Run demo")),
      demo.running ? h("div", { class: "progress", style: "margin-top:8px" }, h("i", { style: `width:${Math.round(((demo.step - 1) / demo.total) * 100)}%` })) : null,
      demo.error ? h("div", { style: "margin-top:6px;color:var(--text)" }, `⚠ Demo stopped: ${demo.error}`) : null));
}

function stateChip(state) {
  const color = { RESOLVED: "good", CLOSED: "good", DISMISSED: "live", FAILED: "bad", AWAITING_HUMAN: "warn pulse" }[state] || "live pulse";
  const cls = color === "good" ? "live" : color;
  return h("span", { class: "chip state-chip" }, h("span", { class: "dot " + cls }), STATE_LABEL[state] || state);
}
function incidentCard() {
  const inc = curIncident();
  if (!inc) return h("section", { class: "card" }, h("h2", null, "Current incident"),
    h("div", { class: "empty" }, S.sim.active ? "A fault is active; waiting for the Observability agent to confirm the breach…" : "No incidents yet. Inject a scenario to start."));
  const d = S.details[inc.incident_id];
  const handoffs = d?.handoffs || [];
  const reached = new Set(["observability"]); handoffs.forEach((x) => { reached.add(x.from_agent); reached.add(x.to_agent); });
  const order = ["observability", "sre", "rca", "human"];
  const steps = order.flatMap((a, i) => [i ? h("span", { class: "step-sep" }, "→") : null,
    h("span", { class: "step " + (reached.has(a) ? "done" : "") + (a === "human" && inc.state === "AWAITING_HUMAN" ? " active" : "") },
      h("span", { class: "agent-tag" }, h("i", { style: `background:${AGENTS[a].color}` }), AGENTS[a].name))]);
  const last = handoffs.at(-1);
  const rcaH = [...handoffs].reverse().find((x) => x.from_agent === "rca");
  return h("section", { class: "card" },
    h("div", { class: "row spread wrap" }, h("h2", { style: "margin:0" }, "Current incident"), stateChip(inc.state)),
    h("div", { style: "margin-top:8px" }, h("b", null, inc.title), " ", h("span", { class: "sev " + inc.severity }, inc.severity)),
    h("div", { class: "faint mono", style: "margin-top:2px" }, inc.incident_id + (inc.resolved_by ? ` · resolved by ${inc.resolved_by}` : "")),
    h("div", { class: "steps" }, steps),
    last && !(inc.state === "AWAITING_HUMAN" && rcaH) ? h("div", { class: "callout" }, h("div", { class: "faint", style: "font-size:11.5px;margin-bottom:3px" }, `Latest handoff · ${AGENTS[last.from_agent].name} → ${AGENTS[last.to_agent].name}`), last.summary) : null,
    inc.state === "AWAITING_HUMAN" && rcaH ? hitlPanel(inc, rcaH) : null,
    inc.state === "FAILED" ? h("div", { class: "callout alert", style: "margin-top:10px" }, "An agent failed. See the Live Agents tab for the error; clear the fault and try again.") : null,
    h("div", { style: "margin-top:12px" }, h("button", { class: "btn sm", onclick: () => setTab("live") }, "Watch live →")));
}

// ---- human-in-the-loop panel
function hitlPanel(inc, rca) {
  const id = inc.incident_id, hyps = rca.payload.hypotheses || [];
  const st = S.hitl[id] ||= { rank: 1, notes: "", addRb: false, rb: null, fix: null };
  const sel = hyps.find((x) => x.rank === st.rank) || hyps[0];
  const defaultRb = (x) => ({ key: `learned_${slug(inc.service)}_${x?.fix_action || "fix"}`, title: (x?.root_cause || "").slice(0, 80),
    fix_action: x?.fix_action || Object.keys(S.actions)[0], symptoms: (x?.symptoms || []).join("\n"), steps: (x?.fix_steps || []).join("\n") });
  st.rb ||= defaultRb(sel);
  const rerender = () => { $("#controlRight")?.replaceChildren(incidentCard(), controlsCard()); };
  const pick = (x) => { st.rank = x.rank; st.fix = null; st.rb = defaultRb(x); rerender(); };
  const cards = hyps.map((x) => h("div", { class: "hyp", role: "radio", tabindex: "0", "aria-checked": String(x.rank === st.rank), onclick: () => pick(x),
      onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(x); } } },
    h("div", { class: "row" }, h("span", { class: "rank" }, x.rank), h("div", { class: "grow" }, h("b", null, x.root_cause)),
      h("div", { class: "meter", title: `${Math.round(x.confidence * 100)}% confidence` }, h("i", { style: `width:${Math.round(x.confidence * 100)}%` })),
      h("span", { class: "num muted" }, Math.round(x.confidence * 100) + "%")),
    h("div", { class: "row wrap", style: "margin-top:8px" }, x.evidence.map(evChip)),
    h("div", { style: "margin-top:8px" }, h("span", { class: "muted" }, "Suggested fix: "), x.recommended_fix, x.fix_action ? h("code", { class: "mono", style: "margin-left:6px" }, x.fix_action) : null),
    x.rank === st.rank && x.fix_steps?.length ? h("ol", { class: "fix" }, x.fix_steps.map((s) => h("li", null, s))) : null));
  const submit = guard(async (decision) => {
    const body = { decision, hypothesis_rank: st.rank, notes: st.notes, fix_action: st.fix || null };
    if (decision === "approve" && st.addRb) {
      const syms = st.rb.symptoms.split("\n").map((s) => s.trim()).filter(Boolean);
      if (!st.rb.key.trim() || syms.length < 2) throw new Error("A runbook entry needs a key and at least 2 symptoms (one per line).");
      body.add_to_runbook = { key: st.rb.key.trim(), title: st.rb.title.trim() || st.rb.key, fix_action: st.rb.fix_action, symptoms: syms,
        steps: st.rb.steps.split("\n").map((s) => s.trim()).filter(Boolean) };
    }
    await api(`/api/incidents/${id}/decision`, { method: "POST", body });
    toast({ approve: "Approved: applying the fix and verifying…", reject: "Rejected", more_analysis: "Asked RCA for another pass…" }[decision]);
    if (decision !== "more_analysis") delete S.hitl[id]; else st.notes = "";
  });
  const bind = (obj, key) => ({ value: obj[key], oninput: (e) => { obj[key] = e.target.value; } });
  const rbForm = st.addRb ? h("div", { class: "form-grid", style: "margin-top:10px" },
    h("label", { class: "field" }, "Key", h("input", { type: "text", ...bind(st.rb, "key") })),
    h("label", { class: "field" }, "Fix action", h("select", { onchange: (e) => { st.rb.fix_action = e.target.value; } },
      Object.keys(S.actions).map((a) => h("option", { value: a, selected: a === st.rb.fix_action }, a)))),
    h("label", { class: "field full" }, "Title", h("input", { type: "text", ...bind(st.rb, "title") })),
    h("label", { class: "field" }, "Symptoms (one per line; matched against metrics, log text and exception types)", h("textarea", { ...bind(st.rb, "symptoms") })),
    h("label", { class: "field" }, "Steps (one per line)", h("textarea", { ...bind(st.rb, "steps") }))) : null;
  return h("div", { style: "margin-top:14px" },
    h("div", { class: "callout alert" }, h("b", null, "Your decision is needed. "), rca.summary),
    h("div", { role: "radiogroup", "aria-label": "Root-cause hypotheses", style: "margin-top:12px" }, cards),
    h("div", { class: "form-grid", style: "margin-top:12px" },
      h("label", { class: "field" }, "Fix to apply (override optional)", h("select", { onchange: (e) => { st.fix = e.target.value || null; } },
        h("option", { value: "" }, `Use hypothesis ${st.rank}'s fix${sel?.fix_action ? ` (${sel.fix_action})` : ""}`),
        Object.entries(S.actions).map(([a, d]) => h("option", { value: a, selected: a === st.fix, title: d }, a)))),
      h("label", { class: "field" }, "Notes for RCA (used with “more analysis”)", h("input", { type: "text", placeholder: "e.g. check the payment gateway dependency", ...bind(st, "notes") }))),
    h("label", { class: "row", style: "margin-top:12px;cursor:pointer" }, h("input", { type: "checkbox", checked: st.addRb, onchange: (e) => { st.addRb = e.target.checked; rerender(); } }),
      h("span", null, "Add this fix to the runbook ", h("span", { class: "muted" }, "(next time the SRE agent resolves it without escalating)"))),
    rbForm,
    h("div", { class: "row wrap", style: "margin-top:14px" },
      h("button", { class: "btn primary", onclick: () => submit("approve") }, "Approve & apply fix"),
      h("button", { class: "btn", disabled: (inc.rounds || 1) >= 2, title: (inc.rounds || 1) >= 2 ? "Maximum analysis rounds reached" : "", onclick: () => submit("more_analysis") }, "Request more analysis"),
      h("button", { class: "btn danger", onclick: () => submit("reject") }, "Reject")));
}

function evChip(e) {
  const label = { metric: e.ref, trace: e.ref.slice(0, 10) + "…", log: "#" + e.ref, deploy: e.ref, runbook: e.ref }[e.kind] || e.ref;
  return h("button", { class: "ev", title: e.detail || e.ref, onclick: () => openEvidence(e) }, h("b", null, e.kind), h("span", null, label));
}
function openModal(title, ...body) {
  const root = $("#modalRoot");
  const close = () => root.replaceChildren();
  root.replaceChildren(h("div", { class: "overlay", onclick: (e) => { if (e.target.classList.contains("overlay")) close(); }, onkeydown: (e) => { if (e.key === "Escape") close(); } },
    h("div", { class: "modal", role: "dialog", "aria-modal": "true", "aria-label": title },
      h("div", { class: "row spread" }, h("h3", { style: "margin:0" }, title), h("button", { class: "btn sm ghost", onclick: close, "aria-label": "Close" }, "✕")), h("div", { style: "margin-top:12px" }, body))));
  root.querySelector(".modal button")?.focus();
  return close;
}
const openEvidence = guard(async (e) => {
  if (e.kind === "trace") {
    const spans = await api(`/api/telemetry/trace/${e.ref}`);
    const t0 = Math.min(...spans.map((s) => s.start_ns)), total = Math.max(...spans.map((s) => (s.start_ns - t0) / 1e6 + s.duration_ms));
    openModal(`Trace ${e.ref.slice(0, 12)}…`, h("div", { class: "muted", style: "margin-bottom:8px" }, `${spans.length} spans · ${total.toFixed(0)} ms end-to-end`),
      spans.map((s) => {
        const off = ((s.start_ns - t0) / 1e6 / total) * 100, w = Math.max(0.8, (s.duration_ms / total) * 100);
        const err = s.status === "ERROR", ex = s.events.find((x) => x.name === "exception");
        return h("div", { class: "span-row" }, h("div", null, h("div", null, h("b", null, s.service), " ", s.name, err ? " ✕" : ""),
          h("div", { style: "position:relative;height:5px;margin-top:4px;background:rgba(255,255,255,.06);border-radius:4px" },
            h("div", { class: "span-bar" + (err ? " err" : ""), style: `position:absolute;left:${off}%;width:${w}%` })),
          ex ? h("div", { class: "muted mono", style: "margin-top:3px" }, `${ex.attributes["exception.type"]}: ${ex.attributes["exception.message"]}`) : null),
          h("div", { class: "num muted", style: "text-align:right" }, s.duration_ms + " ms"));
      }));
  } else if (e.kind === "log") {
    const l = await api(`/api/telemetry/log/${e.ref}`);
    openModal(`Log record #${l.id}`, h("div", { class: "row wrap" }, h("span", { class: "chip" }, l.service), h("span", { class: "chip" }, l.severity), l.trace_id ? h("button", { class: "ev", onclick: () => openEvidence({ kind: "trace", ref: l.trace_id }) }, h("b", null, "trace"), h("span", null, l.trace_id.slice(0, 12) + "…")) : null),
      h("pre", { class: "json" }, l.body), h("pre", { class: "json" }, JSON.stringify(JSON.parse(l.attributes || "{}"), null, 2)));
  } else {
    openModal(`${e.kind}: ${e.ref}`, h("p", null, e.detail || "No further detail."), h("p", { class: "muted" },
      e.kind === "metric" ? "Open the Live Agents tab to see the agent's metric queries for this signal." : ""));
  }
});

// ---------------------------------------------------------------- tab: live agents
function agentStatus(events, inc) {
  const st = {};
  for (const a of ["observability", "sre", "rca"]) {
    const ev = events.filter((e) => e.agent === a);
    const started = ev.filter((e) => e.type === "step.started").length, finished = ev.filter((e) => e.type === "step.finished").length;
    const err = ev.some((e) => e.type === "agent.error");
    const tool = [...ev].reverse().find((e) => e.type === "tool.called");
    st[a] = !started ? "idle" : err ? "error" : started > finished ? "running" : "done";
    st[a + "_sub"] = st[a] === "running" ? (tool ? `▸ ${tool.data.tool}` : "thinking…") : st[a] === "done" ? `${finished} run${finished > 1 ? "s" : ""} complete` : st[a] === "error" ? "failed" : "";
  }
  const humanActed = events.some((e) => e.type === "human.decision");
  st.human = inc?.state === "AWAITING_HUMAN" ? "waiting" : humanActed || ["CLOSED"].includes(inc?.state) ? "done" : "idle";
  st.human_sub = st.human === "waiting" ? "needs your decision" : st.human === "done" ? "decided" : "";
  if (inc && ["RESOLVED", "DISMISSED"].includes(inc.state)) { if (st.rca === "idle") st.rca = "skipped"; if (st.human === "idle") st.human = "skipped"; if (inc.state === "DISMISSED" && st.sre === "idle") st.sre = "skipped"; }
  return st;
}
function renderPipeline() {
  const box = $("#pipeline"); if (!box) return;
  const inc = curIncident(), d = inc && S.details[inc.incident_id], events = d?.events || [];
  const st = agentStatus(events, inc), hs = d?.handoffs || [];
  const has = (a, b) => hs.some((x) => x.from_agent === a && x.to_agent === b);
  const hasFlow = (a, b) => has(a, b) || (a === "rca" && b === "human" && false);
  const node = (a) => h("div", { class: "node " + st[a], style: `--c:${AGENTS[a].color}` }, h("span", { class: "bar" }),
    h("div", { class: "label" }, h("span", { class: "dot" }), AGENTS[a].name), h("div", { class: "sub" }, st[a + "_sub"] || AGENTS[a].role));
  const arrow = (a, b) => { const on = hasFlow(a, b) || (a === "sre" && b === "rca" && has("sre", "rca")); return h("div", { class: "arrow" + (on ? " on" : "") + (on && st[b] === "running" ? " flow" : ""), title: on ? `${AGENTS[a].name} → ${AGENTS[b].name} handoff` : "" }); };
  box.replaceChildren(node("observability"), arrow("observability", "sre"), node("sre"), arrow("sre", "rca"), node("rca"), arrow("rca", "human"), node("human"));
}
function renderLive() {
  const view = $("#view");
  const sel = h("select", { "aria-label": "Incident", style: "max-width:340px", onchange: guard(async (e) => { S.selected = e.target.value; S.auto = false; await loadDetail(S.selected); renderLive(); }) },
    S.incidents.length ? S.incidents.map((i) => h("option", { value: i.incident_id, selected: i.incident_id === S.selected }, `${clock(i.opened_at).slice(0, 8)} · ${i.title} · ${STATE_LABEL[i.state]}`)) : h("option", null, "No incidents yet"));
  const inc = curIncident();
  view.replaceChildren(h("div", { class: "stack" },
    h("section", { class: "card" }, h("div", { class: "row spread wrap", style: "margin-bottom:10px" },
      h("h2", { style: "margin:0" }, "Pipeline"), h("div", { class: "row" }, sel, inc ? stateChip(inc.state) : null)),
      h("div", { class: "pipeline", id: "pipeline" })),
    h("section", { class: "card" }, h("div", { class: "row spread wrap", style: "margin-bottom:8px" }, h("h2", { style: "margin:0" }, "Event timeline"),
      h("span", { class: "faint", style: "font-size:12px" }, "tool calls, LLM calls and handoffs, as they happen")),
      h("div", { class: "timeline", id: "timeline", tabindex: "0", "aria-label": "Event timeline" }))));
  renderPipeline(); rebuildTimeline();
}
function rebuildTimeline() {
  const box = $("#timeline"); if (!box) return;
  const d = S.selected && S.details[S.selected];
  S.tl = { id: S.selected, lastId: 0 };
  box.replaceChildren();
  if (!d?.events?.length) { box.append(h("div", { class: "empty" }, S.sim.active ? "Waiting for the first agent step…" : "Inject a scenario from Chat & Control to see the agents work.")); return; }
  d.events.forEach((e) => box.append(tlRow(e)));
  S.tl.lastId = d.events.at(-1).id; box.scrollTop = box.scrollHeight;
}
function appendTimeline(ev) {
  const box = $("#timeline"); if (!box || S.tl.id !== ev.incident_id || ev.id <= S.tl.lastId) return;
  if (!S.tl.lastId) box.replaceChildren();
  const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  box.append(tlRow(ev)); S.tl.lastId = ev.id; if (stick) box.scrollTop = box.scrollHeight;
}
function describe(ev) {
  const d = ev.data || {};
  switch (ev.type) {
    case "step.started": return { ic: "▸", text: "started" };
    case "step.finished": return { ic: "■", text: `finished in ${secs(d.duration_ms)}` };
    case "tool.called": return { ic: "⚙", text: h("span", null, h("b", null, d.tool), " ", h("span", { class: "faint mono" }, (d.args || "").slice(0, 110))) };
    case "tool.result": return { ic: "✓", text: h("span", null, h("b", null, d.tool), h("span", { class: "faint" }, ` · ${d.duration_ms} ms`), h("div", { class: "sum mono" }, (d.summary || "").slice(0, 220))) };
    case "tool.error": return { ic: "✕", text: `${d.tool} failed: ${d.error}`, cls: "error" };
    case "llm.called": return { ic: "✦", text: `LLM ${d.mock ? "(mock) " : ""}${d.model} · ${secs(d.latency_ms)} · ${d.input_tokens}→${d.output_tokens} tokens${d.retries ? ` · ${d.retries} retry` : ""}` };
    case "agent.error": return { ic: "✕", text: `Error during ${d.stage}: ${d.error}`, cls: "error" };
    case "incident.opened": return { ic: "●", text: `Incident opened: ${d.incident?.title || ""}`, cls: "state" };
    case "incident.state": return { ic: "◆", text: `State: ${STATE_LABEL[d.previous] || d.previous} → ${STATE_LABEL[d.state] || d.state}`, cls: "state" };
    case "incident.closed": return { ic: "◼", text: `Closed (${d.resolution})${d.resolved_by ? ` by ${d.resolved_by}` : ""}`, cls: "state" };
    case "incident.failed": return { ic: "✕", text: `Incident failed: ${d.error}`, cls: "error" };
    case "human.decision": return { ic: "☝", text: `Decision: ${d.decision}${d.notes ? ` — “${d.notes}”` : ""}${d.fix_action ? ` (fix ${d.fix_action})` : ""}` };
    case "human.fix_applied": return { ic: "⚙", text: `Fix ${d.action} ${d.effective ? "effective, recovering" : "applied, no improvement"}` };
    case "human.fix_failed": return { ic: "✕", text: `Fix ${d.action} did not recover the system`, cls: "error" };
    case "human.error": case "human.limit": return { ic: "!", text: d.message, cls: "error" };
    case "autopilot.state": return { ic: "🤖", text: `Autopilot ${d.enabled ? "on" : "off"}${d.enabled ? ` · new incident every ${d.interval_s}s${d.auto_human ? ", acting as the human" : ""}` : ""}` };
    case "sim.scenario.injected": return { ic: "⚡", text: `Fault injected: ${d.title}`, cls: "error" };
    case "sim.scenario.recovering": return { ic: "↻", text: `Fix ${d.action} applied; metrics recovering` };
    case "sim.scenario.cleared": return { ic: "✓", text: `Fault cleared${d.self_healed ? " (self-healed)" : ""}` };
    case "handoff.created": return { ic: "⇢", text: `Handoff ${AGENTS[ev.agent]?.name || ev.agent} → ${AGENTS[d.to_agent]?.name || d.to_agent}: ${d.summary}` };
    case "demo.progress": return { ic: "▶", text: d.finished ? "Demo finished" : `Demo ${d.step}/${d.total}: ${d.current || ""}` };
    case "runbook.updated": return { ic: "✎", text: `Runbook updated: ${d.key || "reset"}` };
    default: return { ic: "·", text: ev.type };
  }
}
function tlRow(ev) {
  if (ev.type === "handoff.created") return handoffRow(ev);
  const d = describe(ev), ag = AGENTS[ev.agent];
  return h("div", { class: "tl " + (d.cls || "") }, h("span", { class: "time" }, clock(ev.ts)),
    h("span", { class: "agent-tag" }, ag ? [h("i", { style: `background:${ag.color}` }), ag.name] : h("span", { class: "faint" }, "system")),
    h("div", { class: "what" }, h("span", { class: "ic" }, d.ic), d.text));
}
function handoffRow(ev) {
  const hd = ev.data, ag = AGENTS[ev.agent], to = AGENTS[hd.to_agent];
  const body = h("div"); let open = false;
  const toggle = h("button", { class: "btn sm ghost", onclick: () => {
    open = !open; toggle.textContent = open ? "Hide JSON" : "Show JSON";
    body.replaceChildren(...(open ? [h("pre", { class: "json" }, JSON.stringify(hd, null, 2))] : []));
  } }, "Show JSON");
  return h("div", { class: "tl handoff" }, h("span", { class: "time" }, clock(ev.ts)),
    h("span", { class: "agent-tag" }, h("i", { style: `background:${ag.color}` }), ag.name),
    h("div", { class: "what" }, h("div", { class: "row wrap" }, h("span", { class: "ic" }, "⇢"), h("b", null, `Handoff → ${to.name}`),
      h("span", { class: "chip" }, `${Math.round(hd.confidence * 100)}% confidence`), toggle),
      h("div", { class: "sum" }, hd.summary),
      hd.reason_for_escalation ? h("div", { class: "sum" }, h("span", { class: "faint" }, "Why: "), hd.reason_for_escalation) : null,
      hd.actions_taken?.length ? h("div", { class: "sum" }, h("span", { class: "faint" }, "Actions: "), hd.actions_taken.join(" · ")) : null,
      hd.evidence?.length ? h("div", { class: "row wrap", style: "margin-top:6px" }, hd.evidence.slice(0, 8).map(evChip)) : null, body));
}

// ---------------------------------------------------------------- tab: KPIs
function fmt(m) {
  const v = m.value; if (v == null) return ["—", ""];
  switch (m.unit) {
    case "ratio": return [(v * 100).toFixed(v < 0.1 && v > 0 ? 1 : 0), "%"];
    case "ms": return [Math.round(v).toLocaleString(), "ms"];
    case "s": return [v.toFixed(v < 10 ? 1 : 0), "s"];
    case "USD": return ["$" + v.toFixed(4), ""];
    case "tokens": return [Math.round(v).toLocaleString(), "tokens"];
    default: return [Number.isInteger(v) ? String(v) : v.toFixed(1), m.unit];
  }
}
function targetText(m) {
  if (m.target == null) return "No target";
  const [n, u] = fmt({ ...m, value: m.target });
  return `Target ${m.direction === "lower" ? "≤" : "≥"} ${n}${u ? " " + u : ""}`;
}
function statusEl(s) {
  const t = STATUS[s] || STATUS.na;
  return h("span", { class: "status" }, svg("svg", { viewBox: "0 0 24 24", fill: "none", stroke: t.color, "stroke-width": "2.6", "stroke-linecap": "round", "stroke-linejoin": "round" }, svg("path", { d: t.path })), t.label);
}
function sparkline(m) {
  const pts = m.series || [];
  if (pts.length < 2) return h("div", { class: "spark" }, h("div", { class: "none" }, "Not enough data for a trend"));
  const W = 200, H = 40, pad = 5, lo = Math.min(...pts), hi = Math.max(...pts), span = hi - lo || 1;
  const x = (i) => pad + (i / (pts.length - 1)) * (W - pad * 2), y = (v) => H - pad - ((v - lo) / span) * (H - pad * 2);
  const line = pts.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
  const area = `${line} L${x(pts.length - 1).toFixed(1)} ${H} L${x(0).toFixed(1)} ${H} Z`;
  const cross = svg("line", { x1: 0, x2: 0, y1: 2, y2: H, stroke: "var(--text-3)", "stroke-width": "1", opacity: "0" });
  const hov = svg("circle", { r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": "2", opacity: "0" });
  const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": `${m.label} trend, ${pts.length} points, latest ${fmt(m).join(" ")}` },
    svg("path", { d: area, fill: "var(--series-1)", opacity: "0.1" }),
    svg("path", { d: line, fill: "none", stroke: "var(--series-1)", "stroke-width": "2", "stroke-linejoin": "round", "stroke-linecap": "round" }),
    cross, hov, svg("circle", { cx: x(pts.length - 1), cy: y(pts.at(-1)), r: 4, fill: "var(--series-1)", stroke: "var(--surface-1)", "stroke-width": "2" }));
  const wrap = h("div", { class: "spark", tabindex: "0" }, s);
  let tip = null;
  const show = (clientX) => {
    const r = s.getBoundingClientRect(); const rel = Math.min(Math.max((clientX - r.left) / r.width, 0), 1);
    const i = Math.round(rel * (pts.length - 1)); const cx = x(i);
    cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("opacity", "1");
    hov.setAttribute("cx", cx); hov.setAttribute("cy", y(pts[i])); hov.setAttribute("opacity", "1");
    tip ||= h("div", { class: "tip" }); document.body.append(tip);
    const [n, u] = fmt({ ...m, value: pts[i] });
    tip.replaceChildren(h("div", { class: "tv" }, h("i"), n + (u ? " " + u : "")), h("div", { class: "tl2" }, `${m.label} · #${i + 1} of ${pts.length}`));
    tip.style.left = Math.min(r.left + rel * r.width + 12, innerWidth - 190) + "px"; tip.style.top = r.top - 52 + "px";
  };
  const hide = () => { cross.setAttribute("opacity", "0"); hov.setAttribute("opacity", "0"); tip?.remove(); tip = null; };
  wrap.addEventListener("pointermove", (e) => show(e.clientX)); wrap.addEventListener("pointerleave", hide); wrap.addEventListener("blur", hide);
  wrap.addEventListener("focus", () => { const r = s.getBoundingClientRect(); show(r.right); });
  return wrap;
}
function kpiCard(m) {
  const [n, u] = fmt(m);
  return h("div", { class: "kpi", title: m.desc }, h("div", { class: "l" }, h("span", null, m.label), statusEl(m.status)),
    h("div", { class: "v" }, n, u ? h("small", null, u) : null), h("div", { class: "tg" }, targetText(m)), sparkline(m));
}
const CAT = { system: ["System", "LLM health, latency, tokens and cost of this agent"], process: ["Process", "How well the incident workflow runs: speed, hand-offs, escalations"],
  quality: ["Quality", "Correctness against the known ground truth of each injected scenario"] };
function kpiTable(metrics) {
  return h("table", { class: "t" }, h("thead", null, h("tr", null, ["Category", "KPI", "Value", "Target", "Status"].map((c) => h("th", null, c)))),
    h("tbody", null, metrics.map((m) => { const [n, u] = fmt(m); return h("tr", null, h("td", { class: "muted" }, CAT[m.category][0]), h("td", null, m.label), h("td", { class: "num" }, n + (u ? " " + u : "")), h("td", { class: "muted" }, targetText(m)), h("td", null, statusEl(m.status))); })));
}
const HEADLINES = { observability: ["mttd", "detection_recall", "detection_precision", "llm_latency_p95"], sre: ["mtta", "auto_resolution_rate", "fix_success_rate", "llm_latency_p95"],
  rca: ["time_to_hypothesis", "top1_accuracy", "evidence_resolvability", "llm_latency_p95"] };
function renderKpiTab() { const view = $("#view"); view.replaceChildren(h("div", { class: "empty" }, "Loading KPIs…")); loadKpis().then(renderKpi).catch((e) => toast(e.message, true)); }
function renderKpi() {
  if (S.tab !== "kpi" || !S.kpis) return;
  const k = S.kpis, sm = k.summary, view = $("#view");
  const seg = h("div", { class: "seg", role: "group", "aria-label": "Agent filter" }, [["overview", "Overview"], ...Object.keys(AGENTS).slice(0, 3).map((a) => [a, AGENTS[a].name])]
    .map(([id, name]) => h("button", { "aria-pressed": String(S.kpiAgent === id), onclick: () => { S.kpiAgent = id; renderKpi(); } }, id !== "overview" ? h("span", { class: "agent-tag" }, h("i", { style: `background:${AGENTS[id].color}` }), name) : name)));
  const pct = (v) => v == null ? "—" : Math.round(v * 100) + "%";
  const tile = (l, v) => h("div", { class: "tile" }, h("div", { class: "v" }, v), h("div", { class: "l" }, l));
  const tiles = h("div", { class: "tiles" }, tile("Incidents", sm.incidents), tile("Resolved by SRE", sm.resolved_by_sre), tile("Closed by human", sm.closed_by_human),
    tile("Dismissed", sm.dismissed), tile("Auto-resolution", pct(sm.auto_resolution_rate)), tile("Mean time to resolve", sm.mttr_s == null ? "—" : sm.mttr_s + " s"));
  let body;
  if (S.kpiAgent === "overview") {
    const all = Object.entries(k.agents).flatMap(([a, c]) => Object.values(c).flat().map((m) => ({ ...m, label: `${AGENTS[a].name} · ${m.label}` })));
    body = S.kpiTable ? kpiTable(all) : Object.entries(k.agents).map(([a, cats]) => {
      const flat = Object.values(cats).flat(), pick = HEADLINES[a].map((key) => flat.find((m) => m.key === key)).filter(Boolean);
      return h("div", { class: "kpi-sec" }, h("h2", null, h("span", { class: "agent-tag" }, h("i", { style: `background:${AGENTS[a].color}` }), AGENTS[a].name)),
        h("p", null, AGENTS[a].role + " · headline KPIs. Select the agent for all 25+ metrics."), h("div", { class: "kpis" }, pick.map(kpiCard)));
    });
  } else {
    const cats = k.agents[S.kpiAgent];
    body = S.kpiTable ? kpiTable(Object.values(cats).flat()) : Object.entries(cats).map(([c, ms]) => h("div", { class: "kpi-sec" }, h("h2", null, CAT[c][0]), h("p", null, CAT[c][1]), h("div", { class: "kpis" }, ms.map(kpiCard))));
  }
  view.replaceChildren(h("div", { class: "row spread wrap", style: "margin-bottom:14px" }, seg,
    h("div", { class: "row" }, h("span", { class: "faint", style: "font-size:12px" }, "Updated " + new Date(k.generated_at).toTimeString().slice(0, 8)),
      h("button", { class: "btn sm", "aria-pressed": String(S.kpiTable), onclick: () => { S.kpiTable = !S.kpiTable; renderKpi(); } }, S.kpiTable ? "Card view" : "Table view"),
      h("button", { class: "btn sm", onclick: guard(async () => { await loadKpis(); renderKpi(); }) }, "Refresh"))), tiles, ...[].concat(body));
  if (sm.incidents === 0) view.append(h("div", { class: "callout", style: "margin-top:16px" }, "No incidents yet, so most KPIs are empty. Inject scenarios (or press “Run demo” in Chat & Control) and come back."));
}

// ---------------------------------------------------------------- tab: runbook
function renderRunbook() {
  const view = $("#view");
  const edit = (entry) => rbModal(entry);
  view.replaceChildren(h("section", { class: "card" }, h("div", { class: "row spread wrap", style: "margin-bottom:10px" },
    h("div", null, h("h2", { style: "margin:0" }, "Known fixes"), h("div", { class: "muted", style: "font-size:12.5px;margin-top:3px" }, "The SRE agent applies an entry when at least 2 of its symptoms appear in the telemetry.")),
    h("div", { class: "row" }, h("button", { class: "btn sm", onclick: guard(async () => { if (confirm("Reset the runbook to the seeded entries? Fixes added by humans will be removed.")) { await api("/api/runbook/reset", { method: "POST" }); toast("Runbook reset"); } }) }, "Reset to seed"),
      h("button", { class: "btn primary sm", onclick: () => edit(null) }, "+ Add entry"))),
    S.runbook.length ? h("table", { class: "t" }, h("thead", null, h("tr", null, ["Entry", "Symptoms", "Fix action", "Source", ""].map((c) => h("th", null, c)))),
      h("tbody", null, S.runbook.map((e) => h("tr", null, h("td", null, h("b", null, e.title), h("div", { class: "mono faint" }, e.key)),
        h("td", null, h("div", { class: "row wrap", style: "gap:5px" }, e.symptoms.map((s) => h("span", { class: "chip", style: "font-size:11px" }, s)))),
        h("td", null, h("code", { class: "mono" }, e.fix_action)), h("td", null, h("span", { class: "chip" }, e.added_by === "human" ? "✎ human" : "seed")),
        h("td", { style: "white-space:nowrap" }, h("button", { class: "btn sm ghost", onclick: () => edit(e) }, "Edit"),
          h("button", { class: "btn sm ghost", onclick: guard(async () => { if (confirm(`Delete “${e.title}”?`)) { await api(`/api/runbook/${encodeURIComponent(e.key)}`, { method: "DELETE" }); } }) }, "Delete")))))) : h("div", { class: "empty" }, "The runbook is empty, so every incident will escalate to RCA.")));
}
function rbModal(entry) {
  const st = entry ? { ...entry, symptoms: entry.symptoms.join("\n"), steps: entry.steps.join("\n") } : { key: "", title: "", fix_action: Object.keys(S.actions)[0], symptoms: "", steps: "" };
  const bind = (k) => ({ value: st[k], oninput: (e) => { st[k] = e.target.value; } });
  let close;
  const save = guard(async () => {
    const symptoms = st.symptoms.split("\n").map((s) => s.trim()).filter(Boolean);
    if (!st.key.trim() || symptoms.length < 2) throw new Error("Key and at least 2 symptoms are required.");
    const body = { key: st.key.trim(), title: st.title.trim() || st.key.trim(), fix_action: st.fix_action, symptoms, steps: st.steps.split("\n").map((s) => s.trim()).filter(Boolean), added_by: entry?.added_by || "human" };
    await api(`/api/runbook/${encodeURIComponent(body.key)}`, { method: "PUT", body }); close(); toast("Runbook saved");
  });
  close = openModal(entry ? "Edit runbook entry" : "Add runbook entry", h("div", { class: "form-grid" },
    h("label", { class: "field" }, "Key", h("input", { type: "text", disabled: !!entry, ...bind("key") })),
    h("label", { class: "field" }, "Fix action", h("select", { onchange: (e) => { st.fix_action = e.target.value; } }, Object.entries(S.actions).map(([a, d]) => h("option", { value: a, selected: a === st.fix_action, title: d }, a)))),
    h("label", { class: "field full" }, "Title", h("input", { type: "text", ...bind("title") })),
    h("label", { class: "field" }, "Symptoms (one per line)", h("textarea", { rows: 6, ...bind("symptoms") })),
    h("label", { class: "field" }, "Steps (one per line)", h("textarea", { rows: 6, ...bind("steps") }))),
    h("div", { class: "row", style: "margin-top:14px;justify-content:flex-end" }, h("button", { class: "btn", onclick: () => close() }, "Cancel"), h("button", { class: "btn primary", onclick: save }, "Save")));
}

// ---------------------------------------------------------------- boot
async function boot() {
  renderNav();
  $("#pageTitle").textContent = (TABS.find((t) => t.id === S.tab) || TABS[0]).title;
  window.addEventListener("hashchange", () => { const id = location.hash.slice(1); if (TABS.some((t) => t.id === id) && id !== S.tab) setTab(id); });
  try {
    [S.config, S.scenarios, S.actions] = await Promise.all([api("/api/config"), api("/api/scenarios"), api("/api/actions")]);
    await Promise.all([loadSim(), loadRunbook(), loadDemo(), loadIncidents()]);
  } catch (e) { toast("Could not reach the backend: " + e.message, true); }
  if (!TABS.some((t) => t.id === S.tab)) S.tab = "dashboard";
  connect(); renderChips(); setTab(S.tab);
  setInterval(pollTelemetry, 2000);
  setInterval(pollDashboard, 3000);
  setInterval(() => { loadSim().then(renderChips).catch(() => {}); if (S.tab === "kpi") loadKpis().then(renderKpi).catch(() => {}); }, 8000);
}
boot();
