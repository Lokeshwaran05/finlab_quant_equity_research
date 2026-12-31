"use strict";

const PRICE_POLL_MS = 15000;
const CLOSED_POLL_MS = 300000; // outside market hours prices do not move
const TRADES_POLL_MS = 60000;
const MAX_LOG_LINES = 1000;
const MOCK_KEY = "dailyScan.mock";
const THEME_KEY = "dailyScan.theme";
const EMPTY_NO_SCAN = "No scan yet. Press Run Scan.";
const EMPTY_NO_NEWS = "No tracked stock had material news in the last 24 hours.";
const NO_TRADES_LIVE = "No closed trades yet. Press Buy on a buy setup to start one.";
const NO_TRADES_MOCK = "No closed sample trades yet.";
const NO_BANK_ROCE = new Set(["BANK", "NBFC", "OTHER_FINANCIAL"]);
const DEBT_NOT_USED = {
  BANK: "Not used for banks",
  NBFC: "Not used for NBFCs",
  OTHER_FINANCIAL: "Not used for financials",
};
const BUY_TONE = {
  "In buy zone": "good",
  "Setup failed": "bad",
  "No buy setup": "bad",
  "Wait for pullback": "warn",
  "Below buy zone": "warn",
  "Data incomplete": "warn",
  Expired: "warn",
  "Market closed": "neutral",
};
const MAX_QUOTES = 200; // the server's limits for one request
const MAX_RUNS = 20;
const AGING_SECONDS = 120; // amber after this
const STALE_SECONDS = 300; // red after this, as the server refuses older quotes in market hours
const VERDICT_TONE = { Good: "good", Weak: "bad", Mixed: "neutral", Incomplete: "warn" };
const SIGNAL_TONE = { Positive: "good", Negative: "bad" };
const TREND_TONE = { Bullish: "good", Bearish: "bad", Neutral: "neutral" };
const STATUS_TONE = {
  "Target hit": "good",
  "Stop hit": "bad",
  "Closed at close": "neutral",
  Exited: "neutral",
  Cancelled: "neutral",
  Open: "warn",
  Waiting: "neutral",
  "Not entered": "neutral",
  "Not tracked": "neutral",
};
const STATE_TEXT = { idle: "Idle", working: "Working", done: "Done" };
const CLOSED = new Set(["Target hit", "Stop hit", "Closed at close", "Exited"]);
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const MONTHS_LONG = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const WEEKDAY_SHORT = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MON_FRI = [1, 2, 3, 4, 5];
const KINDS = ["COMPANY", "BANK", "NBFC", "OTHER_FINANCIAL"];
// Entry times are IST minutes after midnight. The last bucket ends at 15:31 so 15:30 is included.
const ENTRY_BUCKETS = [
  { label: "09:15–09:59", from: 555, to: 600 },
  { label: "10:00–10:59", from: 600, to: 660 },
  { label: "11:00–11:59", from: 660, to: 720 },
  { label: "12:00–12:59", from: 720, to: 780 },
  { label: "13:00–13:59", from: 780, to: 840 },
  { label: "14:00–15:30", from: 840, to: 931 },
];
const SESSIONS = [
  { label: "Open", window: "09:15–10:30", from: 555, to: 630 },
  { label: "Mid-day", window: "10:30–13:30", from: 630, to: 810 },
  { label: "Close", window: "13:30–15:30", from: 810, to: 931 },
];
const SVG_NS = "http://www.w3.org/2000/svg";

const $ = (id) => document.getElementById(id);

// Every value from the server is added as text only, never as HTML.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function svg(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value !== undefined && value !== null) node.setAttribute(key, String(value));
  }
  node.append(...children);
  return node;
}

const isNum = (n) => typeof n === "number" && Number.isFinite(n);
const fmtNum = (n, digits = 1) =>
  n.toLocaleString("en-IN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
const fmtPct = (n) => `${n > 0 ? "+" : ""}${fmtNum(n, 1)}%`;
const pad2 = (n) => String(n).padStart(2, "0");
const inr = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", minimumFractionDigits: 2, maximumFractionDigits: 2 });
const money = (n) => (isNum(n) ? inr.format(n) : "–");
const signed = (n) => (isNum(n) ? `${n > 0 ? "+" : ""}${inr.format(n)}` : "–");
const sgnClass = (n) => (isNum(n) && n > 0 ? "pos" : isNum(n) && n < 0 ? "neg" : "");
const count = (n) => (isNum(n) ? n.toLocaleString("en-IN") : "–");
const pct = (n, digits = 0) => (isNum(n) ? `${n.toFixed(digits)}%` : "–");
const plural = (n, one, many) => (n === 1 ? one : many);

function compact(n) {
  if (!isNum(n)) return "–";
  const a = Math.abs(n);
  const sign = n < 0 ? "-" : "";
  if (a >= 1e7) return `${sign}₹${(a / 1e7).toFixed(1)}Cr`;
  if (a >= 1e5) return `${sign}₹${(a / 1e5).toFixed(1)}L`;
  if (a >= 1e3) return `${sign}₹${(a / 1e3).toFixed(1)}K`;
  return `${sign}₹${a.toFixed(0)}`;
}
const signedCompact = (n) => (isNum(n) ? `${n > 0 ? "+" : ""}${compact(n)}` : "–");

// Python writes up to microseconds; trim to milliseconds so every engine parses it.
const timeOf = (iso) => Date.parse(String(iso).replace(/(\.\d{3})\d+/, "$1"));

function fmtDateTime(iso) {
  const t = timeOf(iso);
  return Number.isNaN(t) ? "unknown time" : new Date(t).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
}

// Scan dates are plain YYYY-MM-DD strings in IST; work on their parts so the browser's zone cannot shift them.
function dayLabel(ymd) {
  const [y, m, d] = ymd.split("-").map(Number);
  return `${d} ${MONTHS[m - 1]} ${y}`;
}
function dayShort(ymd) {
  const [, m, d] = ymd.split("-").map(Number);
  return `${d} ${MONTHS[m - 1]}`;
}
function weekdayOf(ymd) {
  const [y, m, d] = ymd.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d)).getUTCDay();
}
function ymdOf(date) {
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`;
}
// Entry and exit times come from the server as "2026-12-30T09:41:00+05:30": the clock part is already IST.
function clockOf(iso) {
  const m = /T(\d{2}):(\d{2})/.exec(String(iso ?? ""));
  return m ? `${m[1]}:${m[2]}` : "–";
}
function minutesOf(iso) {
  const m = /T(\d{2}):(\d{2})/.exec(String(iso ?? ""));
  return m ? Number(m[1]) * 60 + Number(m[2]) : NaN;
}
function durationText(ms) {
  if (!isNum(ms)) return "–";
  const mins = Math.round(ms / 60000);
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h ? `${h}h ${m}m` : `${m}m`;
}
const mean = (list) => (list.length ? list.reduce((a, b) => a + b, 0) / list.length : null);
const sum = (list) => (list.length ? list.reduce((a, b) => a + b, 0) : null);

function badge(text, tone) {
  return el("span", { className: `badge ${tone || "neutral"}`, textContent: text });
}

// A metric value coloured by the matching check's quality, or "n/a" when the source gave none.
function metric(value, check, text) {
  if (value == null) return el("span", { className: "na", textContent: "n/a" });
  return el("span", { className: `q-${check?.quality ?? "neutral"}`, textContent: text, title: check?.text ?? "" });
}

function setText(id, text) {
  $(id).textContent = text;
}

function mount(id, ...nodes) {
  $(id).replaceChildren(...nodes);
}

// Every copy of an agent panel (overview and developer) shows the same values.
function setField(key, text) {
  for (const node of document.querySelectorAll(`[data-field="${key}"]`)) node.textContent = text;
}

function setAgent(key, s) {
  for (const node of document.querySelectorAll(`[data-agent="${key}"]`)) {
    node.textContent = STATE_TEXT[s];
    node.className = `state state-${s}`;
  }
}

// ---------- Charts (hand-built SVG, colours from CSS variables) ----------

function chartFrame(width, height, label, ...children) {
  return el("div", { className: "chart-scroll" },
    svg("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": label, preserveAspectRatio: "xMidYMid meet" },
      svg("title", {}, label), ...children));
}

function emptyChart(text) {
  return el("p", { className: "empty-chart", textContent: text });
}

function axisRange(values) {
  let lo = Math.min(0, ...values);
  let hi = Math.max(0, ...values);
  if (hi === lo) hi = lo + 1;
  return { lo, hi };
}

function lineChart({ points, color, label, xLabels = [], width = 640, height = 260, empty }) {
  if (points.length === 0) return emptyChart(empty);
  const L = 66, R = 14, T = 14, B = 30;
  const n = points.length;
  const { lo, hi } = axisRange(points.map((p) => p.y));
  const x = (i) => (n === 1 ? (L + width - R) / 2 : L + ((width - L - R) * i) / (n - 1));
  const y = (v) => T + ((height - T - B) * (hi - v)) / (hi - lo);
  const parts = [];
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4;
    parts.push(svg("line", { x1: L, x2: width - R, y1: y(v), y2: y(v), class: "grid" }));
    parts.push(svg("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end", class: "axis" }, compact(v)));
  }
  const zero = y(0);
  parts.push(svg("line", { x1: L, x2: width - R, y1: zero, y2: zero, class: "zero" }));
  const linePath = points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(p.y).toFixed(1)}`).join(" ");
  const areaPath = `${linePath} L${x(n - 1).toFixed(1)} ${zero.toFixed(1)} L${x(0).toFixed(1)} ${zero.toFixed(1)} Z`;
  parts.push(svg("path", { d: areaPath, class: `area-${color}` }));
  parts.push(svg("path", { d: linePath, class: `line-${color}` }));
  points.forEach((p, i) => {
    parts.push(svg("circle", { cx: x(i).toFixed(1), cy: y(p.y).toFixed(1), r: n > 60 ? 2 : 3.5, class: `dot-${color}` }, svg("title", {}, p.title)));
  });
  for (const item of xLabels) {
    const anchor = item.i === 0 ? "start" : item.i === n - 1 ? "end" : "middle";
    parts.push(svg("text", { x: x(item.i).toFixed(1), y: height - 8, "text-anchor": anchor, class: "axis" }, item.text));
  }
  return chartFrame(width, height, label, ...parts);
}

function barChart({ items, label, width = 640, height = 260, empty }) {
  const values = items.map((it) => it.value).filter(isNum);
  if (values.length === 0) return emptyChart(empty);
  const L = 66, R = 12, T = 26, B = 58;
  const { lo, hi } = axisRange(values);
  const band = (width - L - R) / items.length;
  const bw = Math.min(64, band * 0.56);
  const y = (v) => T + ((height - T - B) * (hi - v)) / (hi - lo);
  const parts = [];
  for (let k = 0; k <= 4; k++) {
    const v = lo + ((hi - lo) * k) / 4;
    parts.push(svg("line", { x1: L, x2: width - R, y1: y(v), y2: y(v), class: "grid" }));
    parts.push(svg("text", { x: L - 8, y: y(v) + 4, "text-anchor": "end", class: "axis" }, compact(v)));
  }
  const zero = y(0);
  parts.push(svg("line", { x1: L, x2: width - R, y1: zero, y2: zero, class: "zero" }));
  items.forEach((it, i) => {
    const cx = L + band * (i + 0.5);
    if (isNum(it.value)) {
      const top = y(Math.max(it.value, 0));
      const bottom = y(Math.min(it.value, 0));
      parts.push(svg("rect", { x: (cx - bw / 2).toFixed(1), y: top.toFixed(1), width: bw.toFixed(1), height: Math.max(1, bottom - top).toFixed(1), rx: 3, class: it.value >= 0 ? "bar-pos" : "bar-neg" },
        svg("title", {}, it.title)));
      const vy = it.value >= 0 ? top - 6 : bottom + 13;
      parts.push(svg("text", { x: cx.toFixed(1), y: vy.toFixed(1), "text-anchor": "middle", class: "val" }, signedCompact(it.value)));
    } else {
      parts.push(svg("text", { x: cx.toFixed(1), y: (zero - 6).toFixed(1), "text-anchor": "middle", class: "sub" }, "–"));
    }
    parts.push(svg("text", { x: cx.toFixed(1), y: height - B + 28, "text-anchor": "middle", class: "cat" }, it.label));
    parts.push(svg("text", { x: cx.toFixed(1), y: height - B + 42, "text-anchor": "middle", class: "sub" }, it.sub ?? ""));
  });
  return chartFrame(width, height, label, ...parts);
}

// A ring showing a share from 0 to 1; "–" in the middle when there is no share.
function ringChart(share, label) {
  const R = 44;
  const C = 2 * Math.PI * R;
  const frac = isNum(share) ? Math.min(1, Math.max(0, share)) : 0;
  const text = isNum(share) ? `${Math.round(share * 100)}%` : "–";
  return svg("svg", { viewBox: "0 0 120 120", role: "img", "aria-label": label },
    svg("title", {}, label),
    svg("circle", { cx: 60, cy: 60, r: R, class: "ring-track" }),
    svg("circle", { cx: 60, cy: 60, r: R, class: "ring-fg", "stroke-dasharray": `${(C * frac).toFixed(2)} ${C.toFixed(2)}`, transform: "rotate(-90 60 60)" }),
    svg("text", { x: 60, y: 67, "text-anchor": "middle", class: "ring-text" }, text));
}

// Green share of average win against average loss, drawn as one bar.
function splitBar(avgWin, avgLoss) {
  const total = isNum(avgWin) && isNum(avgLoss) ? avgWin + Math.abs(avgLoss) : 0;
  const share = total > 0 ? Math.max(0, Math.min(1, avgWin / total)) : 0;
  return svg("svg", { viewBox: "0 0 100 12", preserveAspectRatio: "none", role: "img", "aria-label": `Average win ${money(avgWin)} against average loss ${money(avgLoss)}` },
    svg("title", {}, "Average win against average loss"),
    svg("rect", { x: 0, y: 0, width: 100, height: 12, class: "split-track" }),
    svg("rect", { x: 0, y: 0, width: (share * 100).toFixed(2), height: 12, class: "split-pos" }),
    svg("rect", { x: (share * 100).toFixed(2), y: 0, width: total > 0 ? ((1 - share) * 100).toFixed(2) : 0, height: 12, class: "split-neg" }));
}

// ---------- State ----------

let state = null;
let latest = { live: null, mock: null };
let displayed = null;    // the ScanResult on screen
let scanTime = NaN;      // as_of of the displayed result, in ms
let running = false;
let runMode = null;
let runSource = null;    // open EventSource for the active run
let lastSeq = 0;
let follow = true;       // auto-scroll the log unless the user scrolled up
let priceBusy = false;
let resultRows = [];      // Overview -> Latest Scan: { tr, make } for the cells kept live
let fullRows = [];        // the same for the live lines of Developer -> Full Results
let emptyNote = "Loading…"; // what Results says when it has no rows
const seenRows = new Map(); // symbol -> its newest scan row of today, for pinned stocks
const lastQuotes = new Map(); // symbol -> its newest live price
const todayScans = new Map(); // index -> its newest live scan of today

let tradesPayload = null; // GET /api/trades for the mode on screen
let tradesError = null;
let tradesSeq = 0;
let tradesToday = null;   // trades_today from /api/state, when the server sends it
let pnlMode = "net";      // "net" or "gross"
let calYear = null;

let liveSource = null;    // open EventSource of the live window
let livePaused = false;
let liveState = null;     // the server's last "state" event
let liveNextAt = 0;       // when the next refresh is due, in this page's clock
let liveProblem = null;   // why nothing is being watched, if that is unexpected
const MAX_CHANGES = 8;

// ---- Mode, status and errors ----

const modeNow = () => ($("mock").checked ? "mock" : "live");

function readSavedMock() {
  try {
    return localStorage.getItem(MOCK_KEY) === "1";
  } catch {
    return false;
  }
}

function saveMock(on) {
  try {
    localStorage.setItem(MOCK_KEY, on ? "1" : "0");
  } catch {
    /* storage can be blocked; the checkbox still works for this visit */
  }
}

function setStatus(text) {
  $("status").textContent = text;
}

function showError(text) {
  $("error").textContent = text;
  $("error").hidden = false;
}

function clearError() {
  $("error").textContent = "";
  $("error").hidden = true;
}

function updateBanner() {
  const mockShown =
    (displayed && displayed.mode === "mock") ||
    (running && runMode === "mock") ||
    (modeNow() === "mock" && tradesPayload?.sample === true);
  $("mock-banner").hidden = !mockShown;
}

function setRunning(on) {
  running = on;
  $("run").disabled = on;
  $("log-date").disabled = $("log-run").disabled = on; // the running scan has the log to itself
  $("run").textContent = on ? "Scanning…" : "Run Scan";
  updateBanner();
}

// ---- API ----

async function api(path, options = {}) {
  let res;
  try {
    res = await fetch(path, { ...options, headers: { "Content-Type": "application/json" } });
  } catch {
    throw Object.assign(new Error("Cannot reach the scan server."), { status: 0 });
  }
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw Object.assign(new Error(body.error || `Request failed (${res.status}).`), { status: res.status });
  return body;
}

function parseData(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

// ---- Agent panels ----

function setPanelCounts(result) {
  const rows = result ? result.rows : [];
  const tally = (test) => rows.filter(test).length;
  const none = !result;
  setField("a1-stocks", none ? "–" : count(result.stocks_scanned));
  setField("a1-filings", none ? "–" : count(result.filings_in_window));
  setField("a1-routine", none ? "–" : count(result.routine_dropped));
  setField("a1-positive", none ? "–" : count(tally((r) => r.catalyst.signal === "Positive")));
  setField("a1-negative", none ? "–" : count(tally((r) => r.catalyst.signal === "Negative")));
  setField("a2-received", none ? "–" : count(rows.length));
  setField("a2-good", none ? "–" : count(tally((r) => r.view.verdict === "Good")));
  setField("a2-mixed", none ? "–" : count(tally((r) => r.view.verdict === "Mixed")));
  setField("a2-weak", none ? "–" : count(tally((r) => r.view.verdict === "Weak")));
  setField("a2-incomplete", none ? "–" : count(tally((r) => r.view.verdict === "Incomplete")));
}

// ---- Live log ----

function appendLog(ev) {
  const log = $("log");
  const t = new Date(timeOf(ev.time));
  const stamp = Number.isNaN(t.getTime()) ? "--:--:--" : `${pad2(t.getHours())}:${pad2(t.getMinutes())}:${pad2(t.getSeconds())}`;
  const head = [
    el("time", { textContent: stamp }), " ",
    el("span", { className: "tag", textContent: ev.kind }),
    el("span", { className: "msg", textContent: ev.message }),
  ];
  const line = ev.data
    ? el("details", { className: `line level-${ev.level}` },
      el("summary", {}, ...head),
      el("pre", { className: "json", textContent: JSON.stringify(ev.data, null, 2) }))
    : el("div", { className: `line level-${ev.level}` }, ...head);
  log.append(line);
  while (log.childElementCount > MAX_LOG_LINES) log.firstElementChild.remove();
  if (follow) log.scrollTop = log.scrollHeight;
}

// Saved logs: the newest one is shown when no scan is running, any other can be picked.
let runLogSeq = 0;

async function loadRunLogs(day = $("log-date").value, newest = false) {
  const seq = ++runLogSeq;
  try {
    const params = new URLSearchParams({ mode: modeNow() });
    if (day && !newest) params.set("day", day);
    const body = await api(`/api/logs?${params}`);
    if (seq !== runLogSeq) return;
    const before = $("log-run").value;
    $("log-date").replaceChildren(...body.days.map((d) => el("option", { value: d, textContent: dayLabel(d) })));
    $("log-date").value = body.day ?? "";
    $("log-run").replaceChildren(...body.runs.map((r) => el("option", { value: r.id,
      textContent: `${r.time.slice(0, 5)} · ${r.index}${r.automatic ? " (automatic)" : ""}${r.failure ? " · failed" : ""} · ${count(r.events)} ${plural(r.events, "line", "lines")}` })));
    const keep = !newest && body.runs.some((r) => r.id === before);
    if (keep) $("log-run").value = before;
    else if (!running) showRunLog();
  } catch {
    /* the live log still works without the saved ones */
  }
}

async function showRunLog() {
  const id = $("log-run").value;
  if (running) return;
  if (!id) {
    $("log").replaceChildren();
    return;
  }
  try {
    const body = await api(`/api/logs/${encodeURIComponent(id)}?day=${$("log-date").value}`);
    if (running || $("log-run").value !== id) return;
    $("log").replaceChildren();
    follow = true;
    body.events.forEach(appendLog);
  } catch (err) {
    showError(err.message);
  }
}

function onEvent(ev) {
  appendLog(ev);
  if (["graph", "feed", "agent1"].includes(ev.kind)) setAgent("agent1", "working");
  if (ev.kind === "handoff") setAgent("agent1", "done");
  if (["handoff", "agent2", "mcp"].includes(ev.kind)) setAgent("agent2", "working");
}

// ---- Results table ----

function sourceCell(row) {
  const sources = row.catalyst.sources;
  const first = sources[0];
  const hours = Math.max(0, Math.round((scanTime - timeOf(first.published_at)) / 36e5));
  const age = Number.isNaN(hours) ? "" : ` · ${hours} ${hours === 1 ? "hour" : "hours"} before scan`;
  let link = el("span", { textContent: first.subject || first.title });
  if (first.url) {
    try {
      if (new URL(first.url).protocol === "https:") {
        link = el("a", { href: first.url, target: "_blank", rel: "noopener noreferrer", textContent: first.subject || first.title });
      }
    } catch {
      /* not a URL: show the title as text */
    }
  }
  // Only a source that says official: false is labelled; an unlabelled source is treated as a filing.
  const news = first.official === false ? el("span", { className: "news-note", textContent: "News report, not a filing" }) : "";
  return el("div", { className: "cell-stack" },
    el("div", {}, el("strong", { className: "inline", textContent: first.publisher }), " ", news, age),
    link,
    sources.length > 1 ? el("small", { className: "sub", textContent: `+${sources.length - 1} more` }) : "");
}

function buyCell(row) {
  const zone = row.levels ? `${fmtNum(row.levels.buy_low, 2)} – ${fmtNum(row.levels.buy_high, 2)}` : "–";
  return el("div", { className: "cell-stack" }, el("div", { textContent: zone }),
    badge(row.buy_status, BUY_TONE[row.buy_status]));
}

// The price's IST time as a Date: the server writes IST without an offset.
function priceDate(row) {
  if (!row.price_time) return null;
  const at = new Date(`${row.price_time.replace(" ", "T")}+05:30`);
  return Number.isNaN(at.getTime()) ? null : at;
}

function istDay(date) {
  return date.toLocaleDateString("en-CA", { timeZone: "Asia/Kolkata" });
}

// How fresh a shown price is: fresh, aging (amber) or stale (red, or from a previous day).
function freshness(row, now = new Date()) {
  if (displayed?.mode === "mock") return "fresh"; // sample prices are not live
  const at = priceDate(row);
  if (!at) return "stale";
  if (row.market_closed) return istDay(at) === istDay(now) ? "closed" : "closed-old";
  const age = (now - at) / 1000;
  if (istDay(at) !== istDay(now) || age > STALE_SECONDS) return "stale";
  return age > AGING_SECONDS ? "aging" : "fresh";
}

function ageText(seconds) {
  if (seconds < 60) return `${Math.max(0, Math.round(seconds))} s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  return `${Math.round(seconds / 3600)} h ago`;
}

function priceCell(row) {
  if (row.price == null) return el("span", { className: "na", textContent: "n/a" });
  if (row.frozen) { // a saved scan: the price as it was then, with no freshness colour
    const source = row.price_source ? `${row.price_source} · ` : "";
    const closed = row.market_closed ? ", market closed" : "";
    return el("div", { className: "cell-stack" }, el("div", { textContent: fmtNum(row.price, 2) }),
      el("small", { className: "sub", textContent: `${source}${row.price_time ?? ""}${closed}` }),
      row.price_note ? el("small", { className: "sub price-note", textContent: row.price_note }) : "");
  }
  const at = priceDate(row);
  const state = freshness(row);
  const source = row.price_source ? `${row.price_source} · ` : "";
  let when;
  if (!at) when = row.price_time ?? "time unknown";
  else if (row.market_closed) {
    const stamp = at.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
    when = `Last traded ${stamp}, market closed`;
  } else when = `${row.price_time.slice(11)} · ${ageText((Date.now() - at) / 1000)}`;
  const tip = { fresh: "Fresh: under 2 minutes old", aging: "Over 2 minutes old", stale: "Stale: over 5 minutes old or from an earlier day",
    closed: "The market is closed: the last trade of today's session", "closed-old": "The market is closed: the last trade of an earlier session" }[state];
  return el("div", { className: "cell-stack" },
    el("div", { className: `price-${state}`, textContent: fmtNum(row.price, 2), title: tip }),
    el("small", { className: `sub price-${state}`, textContent: source + when, title: tip }),
    row.price_note ? el("small", { className: "sub price-note", textContent: row.price_note }) : "");
}

// A cell that is refreshed in place, so that a new price never takes a button from under a click.
function liveCell(name, content, className = "") {
  const cell = el("td", { className }, content);
  cell.dataset.cell = name;
  return cell;
}

const liveCells = (row) => ({ price: () => priceCell(row), buy: () => buyCell(row), trade: () => tradeCell(row), order: () => orderCell(row) });

function refreshCells(names) {
  for (const { tr, make } of [...resultRows, ...fullRows]) {
    for (const name of names) if (make[name]) tr.querySelector(`[data-cell="${name}"]`)?.replaceChildren(make[name]());
  }
}

function loggedCell(row) {
  return el("td", { className: "nowrap" }, el("div", { className: "cell-stack" },
    el("div", { textContent: `${dayLabel(row.logged_date)}, ${row.logged_time.slice(0, 5)}` }),
    el("small", { className: "sub", textContent: `${row.logged_index}${row.logged_automatic ? " · automatic" : ""}` }),
    row.logged_change ? badge(row.logged_change, row.logged_change === "New" ? "good" : "neutral") : ""));
}

// ---- Search ----

const matches = (query, item) => !query || item.symbol.toLowerCase().includes(query) || (item.name ?? "").toLowerCase().includes(query);
const queryOf = (id) => $(id).value.trim().toLowerCase();

function later(fn, ms) {
  let timer = 0;
  return () => { clearTimeout(timer); timer = setTimeout(fn, ms); };
}

// ---- Starting a paper trade: only ever by a person's click ----

const startingTrades = new Set();
const exitingTrades = new Set();

const runOf = (row) => row.logged_run_id ?? displayed?.run_id;
const dayOf = (row) => row.logged_date ?? (displayed ? istDay(new Date(timeOf(displayed.as_of))) : "");

function tradeOf(row) {
  if (tradesPayload?.mode !== "live" || modeNow() !== "live") return null;
  return tradesPayload.trades.find((t) => t.id === `${dayOf(row)}:${row.symbol}`) ?? null;
}

const tradeBadge = (trade) => badge(trade.status, STATUS_TONE[trade.status]);

const naNote = (text) => el("span", { className: "na", textContent: text });
const shownTrade = (row) => (row.logged_latest === false ? null : tradeOf(row));

function tradeCell(row) {
  const trade = shownTrade(row);
  return trade ? tradeBadge(trade) : naNote("Not started");
}

// The last column: a paper trade starts only from its Buy button, and Exit ends it at any time.
function orderCell(row) {
  const trade = shownTrade(row);
  if (trade) return exitCell(trade);
  if (!row.levels || !(row.levels.quantity > 0)) return naNote("No buy setup");
  if (modeNow() === "mock") return naNote("Live scans only");
  if (row.frozen) return naNote("Older scan");
  if (row.buy_status === "Expired" || row.buy_status === "Setup failed") return naNote(row.buy_status);
  const busy = startingTrades.has(row.symbol);
  const button = el("button", { type: "button", className: "trade-start", disabled: busy,
    textContent: busy ? "Starting…" : "Buy",
    title: `Simulated trade of ${count(row.levels.quantity)} ${row.symbol} shares. No real order is placed.` });
  button.setAttribute("aria-label", `Buy ${row.symbol} as a simulated trade`);
  button.addEventListener("click", () => startTrade(row));
  return button;
}

function exitCell(trade) {
  if (!isUnsettled(trade)) return naNote("Finished");
  const busy = exitingTrades.has(trade.id);
  const button = el("button", { type: "button", className: "trade-exit", disabled: busy,
    textContent: busy ? "Exiting…" : "Exit",
    title: trade.status === "Open"
      ? `Close this simulated trade of ${count(trade.quantity)} ${trade.symbol} shares at the live price`
      : "Not entered yet: this drops the simulated trade" });
  button.setAttribute("aria-label", `Exit the simulated trade in ${trade.symbol}`);
  button.addEventListener("click", () => exitTrade(trade));
  return el("div", { className: "cell-stack" }, el("div", {}, naNote("Started")), button);
}

async function exitTrade(trade) {
  if (exitingTrades.has(trade.id)) return;
  exitingTrades.add(trade.id);
  refreshCells(["trade", "order"]);
  try {
    const ended = await api("/api/trades/exit", { method: "POST", body: JSON.stringify({ trade_id: trade.id }) });
    setStatus(ended.status === "Cancelled"
      ? `${ended.symbol}: the simulated trade was dropped before it was entered.`
      : `${ended.symbol}: ${ended.status} at ${priceText(ended.exit_price)}, net P&L ${signed(ended.net_pnl)}.`);
  } catch (err) {
    showError(`${trade.symbol}: ${err.message}`);
  } finally {
    await loadTrades();
    exitingTrades.delete(trade.id);
    refreshCells(["trade", "order"]);
  }
}

async function startTrade(row) {
  if (startingTrades.has(row.symbol)) return;
  startingTrades.add(row.symbol);
  refreshCells(["trade", "order"]);
  try {
    await api("/api/trades", { method: "POST", body: JSON.stringify({ run_id: runOf(row), symbol: row.symbol }) });
    setStatus(`Simulated trade started for ${row.symbol}. It stays on top of Latest Scan and is in Logs.`);
  } catch (err) {
    showError(`${row.symbol}: ${err.message}`);
  } finally {
    await loadTrades();
    startingTrades.delete(row.symbol);
    refreshCells(["trade", "order"]);
  }
}

function levelCell(row, value) {
  if (!row.levels) return el("span", { className: "na", textContent: "–" });
  const top = row.levels.buy_high;
  return el("div", { className: "cell-stack" }, el("div", { textContent: fmtNum(value, 2) }),
    el("small", { className: "sub", textContent: `${fmtPct(((value - top) / top) * 100)} from buy top` }));
}

const CHECK_MARK = { Passed: ["✓", "q-good"], Failed: ["✗", "q-bad"], "Not checked": ["–", "na"] };

// The conditions of a buy setup, as the scan applied them: any failure means "No buy setup".
function checksCell(row) {
  const checks = row.setup_checks ?? [];
  if (checks.length === 0) return el("span", { className: "na", textContent: "Not recorded (older scan)" });
  return el("ul", { className: "setup-checks" }, ...checks.map((c) => {
    const [mark, tone] = CHECK_MARK[c.result] ?? ["?", "na"];
    return el("li", { title: `${c.name}: ${c.result}` },
      el("span", { className: tone, textContent: `${mark} ${c.name}` }),
      el("small", { className: "sub", textContent: c.detail }));
  }));
}

// layout: "compact" for Overview, "full" for Developer, "log" for the Logs tab.
function buildRow(row, layout) {
  const f = row.fundamentals;
  const checks = new Map(row.view.checks.map((c) => [c.metric, c]));
  const kind = row.kind;

  let debtCell;
  if (DEBT_NOT_USED[kind]) {
    const children = [el("span", { className: "na", textContent: DEBT_NOT_USED[kind] })];
    if (kind === "BANK" || kind === "NBFC") {
      children.push(el("small", { className: "sub" },
        metric(f.gnpa, checks.get("GNPA"), f.gnpa == null ? "GNPA n/a" : `GNPA ${fmtNum(f.gnpa, 2)}%`),
        " · ",
        metric(f.nim, checks.get("NIM"), f.nim == null ? "NIM n/a" : `NIM ${fmtNum(f.nim, 2)}%`)));
    }
    debtCell = el("div", { className: "cell-stack" }, ...children);
  } else {
    debtCell = f.debt_to_equity == null
      ? el("span", { className: "na", textContent: "n/a" })
      : metric(f.debt_to_equity, checks.get("Debt/Equity"), fmtNum(f.debt_to_equity, 2));
  }

  const roceCell = NO_BANK_ROCE.has(kind)
    ? el("span", { className: "na", textContent: "Not used" })
    : metric(f.roce, checks.get("ROCE"), f.roce == null ? "" : `${fmtNum(f.roce, 1)}%`);

  const technicals = row.technicals
    ? el("div", { className: "cell-stack" },
      badge(row.technicals.trend, TREND_TONE[row.technicals.trend]),
      row.technicals.strength
        ? el("div", {}, el("strong", { className: "inline", textContent: row.technicals.strength.text }))
        : "",
      el("div", { textContent: row.technicals.summary }),
      el("small", { className: "sub", textContent: `Close ₹${fmtNum(row.technicals.last_close, 2)} · ATR ₹${fmtNum(row.technicals.atr, 2)} · ${row.technicals.last_session}` }))
    : el("span", { className: "na", textContent: "n/a" });

  const verdict = el("div", { className: "cell-stack" },
    badge(row.view.verdict, VERDICT_TONE[row.view.verdict]),
    row.view.missing.length
      ? el("small", { className: "sub", textContent: `Missing: ${row.view.missing.join(", ")}` })
      : "");

  const head = [
    el("td", {}, el("strong", { textContent: row.symbol }), el("small", { className: "sub", textContent: row.name }),
      layout === "compact" && row.scan_index ? el("small", { className: "sub", textContent: row.scan_index }) : ""),
    el("td", {}, el("div", { className: "cell-stack" },
      badge(row.catalyst.signal, SIGNAL_TONE[row.catalyst.signal]),
      el("small", { className: "sub", textContent: row.catalyst.summary }))),
    liveCell("price", priceCell(row), "num"),
    liveCell("buy", buyCell(row)),
    el("td", { className: "num" }, row.levels ? levelCell(row, row.levels.target) : el("span", { className: "na", textContent: "–" })),
    el("td", { className: "num" }, row.levels ? levelCell(row, row.levels.stop) : el("span", { className: "na", textContent: "–" })),
  ];
  if (layout !== "log") head.push(liveCell("trade", tradeCell(row)));
  if (layout === "compact") return el("tr", {}, ...head, el("td", {}, verdict), liveCell("order", orderCell(row), "order"));
  if (layout === "full") head.splice(2, 0, el("td", {}, checksCell(row)));
  head.unshift(loggedCell(row));
  const numbers = [
    el("td", { className: "num" }, metric(f.pe, checks.get("P/E"), f.pe == null ? "" : fmtNum(f.pe, 1))),
    el("td", { className: "num" }, el("div", { className: "cell-stack" },
      row.sector_pe == null ? el("span", { className: "na", textContent: "n/a" }) : el("div", { textContent: fmtNum(row.sector_pe, 1) }),
      el("small", { className: "sub", textContent: row.sector_index ?? "" }))),
    el("td", { className: "num" }, roceCell),
    el("td", { className: "num" }, debtCell),
    el("td", { className: "num" }, metric(f.roe, checks.get("ROE"), f.roe == null ? "" : `${fmtNum(f.roe, 1)}%`)),
  ];
  // The Logs copy keeps the prices and numbers only; the reasons stay in Full Results.
  if (layout === "log") return el("tr", {}, ...head, ...numbers, el("td", {}, verdict));
  return el("tr", {}, ...head, ...numbers,
    el("td", {}, technicals),
    el("td", {}, verdict),
    el("td", {}, el("span", { textContent: row.why || "–" })),
    el("td", {}, sourceCell(row)),
    liveCell("order", orderCell(row), "order"));
}

// ---- Overview -> Latest Scan: the newest scan of every index scanned today ----

const isToday = (result) => istDay(new Date(timeOf(result.as_of))) === istDay(new Date());

// Each row says which scan it is from, so that a trade starts at the levels of that scan.
function remember(result) {
  if (result.mode !== "live" || !isToday(result)) return;
  const day = istDay(new Date(timeOf(result.as_of)));
  for (const row of result.rows) Object.assign(row, { logged_run_id: result.run_id, logged_date: day, scan_index: result.index });
  todayScans.set(result.index, result);
}

const otherScans = () => (displayed?.mode === "live"
  ? [...todayScans.values()].filter((r) => r.index !== displayed.index && isToday(r)).sort((x, y) => timeOf(y.as_of) - timeOf(x.as_of))
  : []);

// The scan on screen first, then stocks that only another index's scan found.
function shownRows() {
  const seen = new Set();
  return [displayed, ...otherScans()].flatMap((r) => r?.rows ?? []).filter((r) => !seen.has(r.symbol) && seen.add(r.symbol));
}

function renderResultMeta() {
  if (!displayed) return setText("result-meta", "");
  const n = shownRows().length;
  const indices = [displayed, ...otherScans()].map((r) => r.index).join(", ");
  setText("result-meta", `${n} ${plural(n, "stock", "stocks")} · ${indices} · as of ${fmtDateTime(displayed.as_of)}`);
}

// ---- Overview -> Latest Scan: stocks with a paper trade today stay on top, whatever the latest scan found ----

const PIN_ORDER = ["Open", "Waiting"]; // then the finished ones

function pinnedTrades() {
  if (modeNow() !== "live" || tradesPayload?.mode !== "live") return [];
  const rank = (t) => (PIN_ORDER.indexOf(t.status) + PIN_ORDER.length + 1) % (PIN_ORDER.length + 1);
  const today = istDay(new Date());
  return tradesPayload.trades.filter((t) => t.scan_date === today)
    .sort((x, y) => rank(x) - rank(y) || x.symbol.localeCompare(y.symbol));
}

// The newest price known for a pinned stock, from a live quote, a scan or the trade's own check.
function pinnedPrice(trade) {
  const row = seenRows.get(trade.symbol);
  const found = [lastQuotes.get(trade.symbol), row,
    isNum(trade.last_price) && trade.last_seen ? { price: trade.last_price, price_time: istStamp(trade.last_seen) } : null];
  return found.filter((p) => p?.price != null && p.price_time)
    .sort((x, y) => (x.price_time < y.price_time ? 1 : -1))[0] ?? { price: null };
}

const zoneOf = (levels) => `${fmtNum(levels.buy_low, 2)} – ${fmtNum(levels.buy_high, 2)}`;

// Shown at the levels the trade was started with, not those of a later scan.
function pinnedRow(id) {
  const now = () => tradesPayload?.trades?.find((t) => t.id === id);
  const trade = now();
  const row = seenRows.get(trade.symbol);
  const make = { price: () => priceCell(pinnedPrice(now() ?? trade)), trade: () => tradeBadge(now() ?? trade), order: () => exitCell(now() ?? trade) };
  const tr = el("tr", { className: "pinned" },
    el("td", {}, el("strong", { textContent: trade.symbol }), el("small", { className: "sub", textContent: trade.name })),
    el("td", {}, el("div", { className: "cell-stack" },
      row ? badge(row.catalyst.signal, SIGNAL_TONE[row.catalyst.signal]) : "",
      el("small", { className: "sub", textContent: trade.signal_summary }))),
    liveCell("price", make.price(), "num"),
    el("td", { textContent: zoneOf(trade.levels) }),
    el("td", { className: "num" }, levelCell(trade, trade.levels.target)),
    el("td", { className: "num" }, levelCell(trade, trade.levels.stop)),
    liveCell("trade", make.trade()),
    el("td", {}, row ? badge(row.view.verdict, VERDICT_TONE[row.view.verdict]) : naNote("–")),
    liveCell("order", make.order(), "order"));
  return { tr, make };
}

let pinsShown = "";
const pinsKey = () => pinnedTrades().map((t) => `${t.id} ${t.status}`).join("|");

function renderResults() {
  const query = queryOf("overview-search");
  const pins = pinnedTrades();
  const pinned = new Set(pins.map((t) => t.symbol));
  const scanned = shownRows();
  const rest = scanned.filter((r) => !pinned.has(r.symbol) && matches(query, r));
  resultRows = [
    ...pins.filter((t) => matches(query, t)).map((t) => pinnedRow(t.id)),
    ...rest.map((row) => ({ tr: buildRow(row, "compact"), make: liveCells(row) })),
  ];
  pinsShown = pinsKey();
  $("rows").replaceChildren(...(resultRows.length ? resultRows.map((r) => r.tr)
    : [emptyRow(9, query && (scanned.length || pins.length) ? "No stock matches this search." : emptyNote)]));
}

function tableMessage(text) {
  emptyNote = text;
  renderResults();
}

// ---- Developer -> Full Results: every kept scan, newest first ----

const FULL_COLUMNS = 19;
const FULL_STEP = 300;
let fullLimit = FULL_STEP;
let fullSeq = 0;

async function loadFull() {
  const seq = ++fullSeq;
  const mode = modeNow();
  const params = new URLSearchParams({ mode, limit: String(fullLimit), q: $("full-search").value.trim() });
  if ($("full-date").value) params.set("day", $("full-date").value);
  try {
    const body = await api(`/api/log?${params}`);
    if (seq !== fullSeq) return;
    renderFull(body, mode);
  } catch (err) {
    if (seq !== fullSeq) return;
    fullRows = [];
    $("rows-full").replaceChildren(emptyRow(FULL_COLUMNS, err.message));
  }
}

function renderFull(body, mode) {
  const today = istDay(new Date());
  const built = body.entries.map((entry) => {
    // A stock's newest line of today stays live; the older lines keep the price of their scan.
    const live = mode === "live" && entry.logged_latest && entry.logged_date === today;
    const row = { ...entry, frozen: !live };
    if (live) {
      applyQuote(row);
      if (!seenRows.has(row.symbol)) seenRows.set(row.symbol, row);
    }
    return { tr: buildRow(row, "full"), make: liveCells(row), row, live };
  });
  fullRows = built.filter((r) => r.live);
  setText("result-meta-full", `${count(built.length)} of ${count(body.total)} ${plural(body.total, "entry", "entries")} from ${count(body.scans)} ${plural(body.scans, "scan", "scans")}`);
  $("full-more").hidden = built.length >= body.total;
  const filtered = $("full-search").value.trim() || $("full-date").value;
  $("rows-full").replaceChildren(...(built.length ? built.map((r) => r.tr)
    : [emptyRow(FULL_COLUMNS, filtered ? "No saved result matches these filters." : EMPTY_NO_SCAN)]));
  if (pinnedTrades().length) renderResults(); // a pinned stock may have found its scan row
}

function resetFull() {
  fullLimit = FULL_STEP;
  loadFull();
}

function showResult(result) {
  const another = displayed?.run_id !== result.run_id;
  displayed = result;
  remember(result);
  scanTime = timeOf(result.as_of);
  setText("last-scan", `${fmtDateTime(result.finished_at)} · ${result.index} · ${result.mode}`);
  renderResultMeta();
  const warnings = result.mode === "live" ? result.warnings : [];
  $("warnings").replaceChildren(...warnings.map((w) => el("li", { textContent: w })));
  $("warnings").hidden = warnings.length === 0;
  setPanelCounts(result);
  if (!running) {
    setAgent("agent1", "done");
    setAgent("agent2", "done");
  }
  if (result.mode === "live") {
    const today = istDay(new Date(scanTime)) === istDay(new Date());
    for (const row of result.rows) {
      applyQuote(row); // the page may already have a newer price than this refresh
      if (today) seenRows.set(row.symbol, row);
    }
  }
  tableMessage(EMPTY_NO_NEWS);
  renderPicks();
  updateBanner();
  if (another) {
    loadScanLog();
    loadRunLogs();
  }
}

function showEmpty() {
  displayed = null;
  setText("last-scan", "No scan yet");
  setText("result-meta", "");
  $("warnings").hidden = true;
  setPanelCounts(null);
  if (!running) {
    setAgent("agent1", "idle");
    setAgent("agent2", "idle");
  }
  tableMessage(EMPTY_NO_SCAN);
  renderPicks();
  updateBanner();
}

function showLatest() {
  const result = latest[modeNow()];
  if (result) showResult(result);
  else showEmpty();
}

function onModeChange() {
  saveMock($("mock").checked);
  $("live-changes").replaceChildren();
  $("live-changes").hidden = true;
  showLatest();
  syncLive();
  loadTrades();
  loadRunLogs("", true);
}

// ---- Scan run ----

function closeSource() {
  if (runSource) runSource.close();
  runSource = null;
}

function finish(errorText) {
  if (!running) return;
  closeSource();
  setRunning(false);
  loadTrades();
  loadRunLogs("", true);
  if (errorText) {
    showLatest(); // the counts and states go back to the last finished scan
    showError(errorText);
    setStatus(`Scan failed: ${errorText}`);
  } else {
    setStatus("Scan finished.");
  }
}

function attach(runId) {
  closeSource();
  const src = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
  runSource = src;
  src.addEventListener("log", (e) => {
    const ev = parseData(e.data);
    if (!ev || ev.seq <= lastSeq) return; // already shown, e.g. after a reconnect
    lastSeq = ev.seq;
    onEvent(ev);
  });
  src.addEventListener("result", (e) => {
    const result = parseData(e.data);
    if (!result) return;
    latest[result.mode] = result;
    if (modeNow() === result.mode) showResult(result);
    loadScanLog(); // the scan is now in the results log
    setAgent("agent1", "done");
    setAgent("agent2", "done");
  });
  src.addEventListener("failed", (e) => {
    const body = parseData(e.data) ?? {};
    finish(body.message || "The scan failed.");
  });
  src.addEventListener("end", () => finish(null));
  src.onerror = () => {
    if (src.readyState === EventSource.CLOSED) finish("Connection to the scan server was lost.");
  };
}

function resetRunView(mode) {
  $("log").replaceChildren();
  follow = true;
  lastSeq = 0;
  runMode = mode;
  setPanelCounts(null);
  setAgent("agent1", "idle");
  setAgent("agent2", "idle");
}

async function startScan() {
  if (running) return;
  clearError();
  const mode = modeNow();
  resetRunView(mode);
  setRunning(true);
  setStatus(`Starting ${mode} scan…`);
  try {
    const body = await api("/api/scan", { method: "POST", body: JSON.stringify({ mode, index: $("index").value }) });
    setStatus(`Scan started (${mode} mode).`);
    attach(body.run_id);
  } catch (err) {
    if (err.status === 409) {
      // Another run is active: attach to it instead.
      try {
        state = await api("/api/state");
        if (state.running) {
          joinActiveRun(state);
          return;
        }
      } catch {
        /* fall through to the error below */
      }
    }
    setRunning(false);
    showError(err.message);
    setStatus(`Scan failed: ${err.message}`);
  }
}

function joinActiveRun(s) {
  if (s.run_mode) {
    $("mock").checked = s.run_mode === "mock";
    saveMock($("mock").checked);
  }
  resetRunView(s.run_mode ?? modeNow());
  setRunning(true);
  setStatus("A scan is already running. Showing its progress.");
  showLatest();
  attach(s.run_id);
}

// ---- Live window: the server renews prices and scans only while this stream is open ----

const clock = (iso) => new Date(timeOf(iso)).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });

function liveWanted() {
  return modeNow() === "live" && !livePaused && document.visibilityState === "visible" && state?.watch_seconds > 0;
}

function closeLive() {
  if (liveSource) liveSource.close();
  liveSource = null;
  liveState = null;
}

function syncLive() {
  const index = $("index").value;
  if (liveSource && (!liveWanted() || liveSource.index !== index)) closeLive();
  if (!liveSource && liveWanted()) {
    liveProblem = null;
    const src = new EventSource(`/api/live?index=${encodeURIComponent(index)}`);
    src.index = index;
    liveSource = src;
    src.addEventListener("result", (e) => {
      const result = parseData(e.data);
      if (!result || src !== liveSource) return;
      latest.live = result;
      showResult(result);
    });
    src.addEventListener("state", (e) => {
      const told = parseData(e.data);
      if (!told || src !== liveSource) return;
      liveState = told;
      liveNextAt = Date.now() + (told.next_in ?? 0) * 1000;
      addChanges(told);
      renderLiveStatus();
    });
    src.onerror = () => {
      if (src !== liveSource) return;
      liveState = null;
      if (src.readyState === EventSource.CLOSED) {
        liveSource = null;
        liveProblem = "Live updates stopped. Reload the page to start them again.";
      } else {
        liveProblem = "Connection lost, trying again…";
      }
      renderLiveStatus();
    };
    src.onopen = () => {
      liveProblem = null;
      renderLiveStatus();
    };
  }
  renderLiveStatus();
}

function addChanges(told) {
  const list = $("live-changes");
  for (const text of told.changes ?? []) {
    list.prepend(el("li", {}, el("time", { textContent: clock(told.time) }), el("span", { textContent: text })));
  }
  while (list.childElementCount > MAX_CHANGES) list.lastElementChild.remove();
  list.hidden = list.childElementCount === 0;
}

function renderLiveStatus() {
  const mock = modeNow() === "mock";
  const s = liveState;
  let text = "Connecting…";
  let dot = "";
  if (mock) text = "Sample data, not live";
  else if (!state?.watch_seconds) text = "Live updates are switched off";
  else if (livePaused) text = "Paused";
  else if (liveProblem) { text = liveProblem; dot = "bad"; }
  else if (s?.phase === "scanning") { text = "Scanning news and prices…"; dot = "busy"; }
  else if (s?.phase === "pricing") { text = "Updating prices…"; dot = "busy"; }
  else if (s) {
    const left = Math.max(0, Math.ceil((liveNextAt - Date.now()) / 1000));
    text = `${s.market_open ? "Live" : "Market closed, last prices"} · checked ${clock(s.time)} · next check in ${left} s`;
    dot = s.error ? "bad" : s.market_open ? "on" : "";
  }
  setText("live-status", text);
  $("live-dot").className = `live-dot ${dot}`;
  $("live-toggle").hidden = mock || !state?.watch_seconds;
  $("live-toggle").textContent = livePaused ? "Resume" : "Pause";
  $("live-toggle").setAttribute("aria-pressed", String(livePaused));
  const error = !mock && !livePaused ? s?.error : null;
  $("live-error").textContent = error ? `Last refresh failed: ${error} The results below are from the scan before.` : "";
  $("live-error").hidden = !error;
}

const PICK_ORDER = ["In buy zone", "Wait for pullback", "Below buy zone", "Setup failed", "Data incomplete", "Expired"];

function renderPicks() {
  const query = queryOf("overview-search");
  const pins = pinnedTrades().filter(isUnsettled);
  const pinned = new Set(pins.map((t) => t.symbol));
  const rows = shownRows().filter((r) => r.levels && !pinned.has(r.symbol) && matches(query, r))
    .sort((a, b) => PICK_ORDER.indexOf(a.buy_status) - PICK_ORDER.indexOf(b.buy_status));
  const kept = pins.filter((t) => matches(query, t));
  if (rows.length + kept.length === 0) {
    const text = query ? "No stock matches this search." : displayed ? "No stock has a buy setup right now." : EMPTY_NO_SCAN;
    $("live-rows").replaceChildren(el("tr", {}, el("td", { colSpan: 7, className: "empty", textContent: text })));
  } else {
    $("live-rows").replaceChildren(...kept.map((t) => el("tr", { className: "pinned" },
      el("td", {}, el("strong", { textContent: t.symbol })),
      el("td", {}, tradeBadge(t)),
      el("td", { className: "num" }, priceCell(pinnedPrice(t))),
      el("td", { className: "num", textContent: zoneOf(t.levels) }),
      el("td", { className: "num", textContent: fmtNum(t.levels.target, 2) }),
      el("td", { className: "num", textContent: fmtNum(t.levels.stop, 2) }),
      el("td", { textContent: t.signal_summary }))), ...rows.map((r) => el("tr", {},
      el("td", {}, el("strong", { textContent: r.symbol })),
      el("td", {}, badge(r.buy_status, BUY_TONE[r.buy_status])),
      el("td", { className: "num" }, priceCell(r)),
      el("td", { className: "num", textContent: `${fmtNum(r.levels.buy_low, 2)} – ${fmtNum(r.levels.buy_high, 2)}` }),
      el("td", { className: "num", textContent: fmtNum(r.levels.target, 2) }),
      el("td", { className: "num", textContent: fmtNum(r.levels.stop, 2) }),
      el("td", { textContent: r.catalyst.summary }))));
  }
  const took = displayed?.timings ?? [];
  setText("live-timings", took.length
    ? `Last full scan: ${took.map((t) => `${t.step} ${(t.ms / 1000).toFixed(2)} s`).join(" · ")}`
    : "");
}

// ---- Price refresh ----

const isUnsettled = (t) => t.status === "Waiting" || t.status === "Open";
const istStamp = (iso) => new Date(iso).toLocaleString("sv-SE", { timeZone: "Asia/Kolkata" });
const sameLevels = (a, b) => ["buy_low", "buy_high", "target", "stop"].every((k) => a?.[k] === b?.[k]);
let nextPoll = 0;

// Times are IST text in one format, so they compare as text. A price never goes back in time.
function applyQuote(row) {
  const quote = lastQuotes.get(row.symbol);
  if (!quote || (row.price_time && quote.price_time < row.price_time)) return;
  const { buy_status: status, levels, ...price } = quote;
  Object.assign(row, price);
  if (status && row.levels && sameLevels(row.levels, levels)) row.buy_status = status;
}

// Live prices for the paper trades, the stocks in Latest Scan and the live lines of Full Results.
async function pollPrices() {
  if (priceBusy || running || modeNow() !== "live" || document.visibilityState !== "visible" || Date.now() < nextPoll) return;
  const trades = tradesPayload?.mode === "live" ? tradesPayload.trades : [];
  const shown = displayed?.mode === "live" ? shownRows() : [];
  const full = fullRows.map((r) => r.row);
  const symbols = [...new Set([...pinnedTrades(), ...trades.filter(isUnsettled), ...shown, ...full].map((r) => r.symbol))].slice(0, MAX_QUOTES);
  if (symbols.length === 0) return;
  const runs = [...new Set([...shown, ...full].map(runOf))].slice(0, MAX_RUNS);
  priceBusy = true;
  try {
    const body = await api("/api/quotes", { method: "POST", body: JSON.stringify({ symbols, run_ids: runs }) });
    if (modeNow() !== "live") return;
    nextPoll = body.market_open ? 0 : Date.now() + CLOSED_POLL_MS;
    for (const [symbol, quote] of Object.entries(body.quotes)) {
      const before = lastQuotes.get(symbol);
      if (!before || before.price_time <= quote.price_time) lastQuotes.set(symbol, quote);
    }
    for (const row of [...(displayed?.mode === "live" ? shownRows() : []), ...fullRows.map((r) => r.row)]) applyQuote(row);
    applyQuotesToTrades();
    renderAll();
  } catch {
    /* keep the last prices shown, with their age; the next tick retries */
  } finally {
    priceBusy = false;
    refreshCells(["price", "buy"]);
    renderPicks();
  }
}

// Display only: entries and exits are booked by the server from its own checks.
function applyQuotesToTrades() {
  if (tradesPayload?.mode !== "live") return;
  for (const trade of tradesPayload.trades) {
    const quote = lastQuotes.get(trade.symbol);
    const at = quote && priceDate(quote);
    if (!at || !isUnsettled(trade) || at < new Date(timeOf(trade.scanned_at))) continue;
    if (trade.last_seen && at <= new Date(timeOf(trade.last_seen))) continue;
    trade.last_price = quote.price;
    trade.last_seen = `${quote.price_time.replace(" ", "T")}+05:30`; // IST, as the server writes it
  }
}

// ---- Paper trades: load, filter, statistics ----

async function loadTrades() {
  const mode = modeNow();
  const seq = ++tradesSeq;
  try {
    const body = await api(`/api/trades?mode=${mode}`);
    if (seq !== tradesSeq) return;
    tradesPayload = body;
    tradesError = null;
    applyQuotesToTrades();
  } catch (err) {
    if (seq !== tradesSeq) return;
    tradesPayload = null;
    tradesError = err.status === 404 ? "Trade history is not available on this server yet." : err.message;
  }
  renderAll();
  if (pinsKey() !== pinsShown) renderResults(); // rebuilt only when needed: a button may be in use
  refreshCells(["trade", "order"]);
  renderPicks();
}

async function refreshTradesToday() {
  try {
    const s = await api("/api/state");
    tradesToday = s.trades_today ?? null;
  } catch {
    /* keep the last value */
  }
}

// The date range pill: "7" or "30" keeps the last N calendar days (today included).
function rangeCutoff() {
  const days = Number($("range").value);
  if (!Number.isFinite(days) || days <= 0) return null;
  const d = new Date();
  d.setDate(d.getDate() - (days - 1));
  return ymdOf(d);
}

const pnlOf = (t) => (pnlMode === "gross" ? t.gross_pnl : t.net_pnl);
const timeKey = (t) => {
  const v = timeOf(t.exit_time ?? t.scanned_at);
  return Number.isNaN(v) ? 0 : v;
};
const holdingMs = (t) => {
  const a = timeOf(t.entry_time);
  const b = timeOf(t.exit_time);
  return Number.isNaN(a) || Number.isNaN(b) ? null : b - a;
};
const fieldValues = (list, key) => list.map((t) => t[key]).filter(isNum);

// Stats for a list of closed, priced trades. Win = P&L above zero in the selected mode.
function summarize(list) {
  const vals = list.map(pnlOf);
  const wins = vals.filter((v) => v > 0);
  const losses = vals.filter((v) => !(v > 0));
  const n = list.length;
  const net = sum(vals);
  const holds = list.map(holdingMs).filter(isNum);
  return {
    n,
    w: wins.length,
    l: losses.length,
    winPct: n ? (wins.length / n) * 100 : null,
    net,
    avg: n ? net / n : null,
    avgWin: mean(wins),
    avgLoss: mean(losses),
    holdMs: mean(holds),
    days: new Set(list.map((t) => t.scan_date)).size,
    exits: {
      target: list.filter((t) => t.status === "Target hit").length,
      stop: list.filter((t) => t.status === "Stop hit").length,
      close: list.filter((t) => t.status === "Closed at close").length,
      person: list.filter((t) => t.status === "Exited").length,
    },
  };
}

function buildView() {
  const all = tradesPayload?.trades ?? [];
  const cutoff = rangeCutoff();
  const inRange = all.filter((t) => !cutoff || t.scan_date >= cutoff);
  const counted = inRange.filter((t) => CLOSED.has(t.status) && isNum(pnlOf(t)));
  const stats = summarize(counted);

  // Day totals: a day's result is the sum of its closed trades in the selected mode.
  const dayMap = new Map();
  for (const t of counted) dayMap.set(t.scan_date, (dayMap.get(t.scan_date) ?? 0) + pnlOf(t));
  const days = [...dayMap.keys()].sort();
  const nets = days.map((d) => dayMap.get(d));
  const winDays = nets.filter((v) => v > 0).length;
  const loseDays = nets.filter((v) => v < 0).length;

  // Current streak: consecutive days from the latest one with the same sign.
  let streakCount = 0;
  let streakSign = 0;
  for (let i = nets.length - 1; i >= 0; i--) {
    const s = nets[i] > 0 ? 1 : nets[i] < 0 ? -1 : 0;
    if (s === 0) break;
    if (streakSign === 0) streakSign = s;
    if (s !== streakSign) break;
    streakCount++;
  }

  const grossWins = counted.map((t) => t.gross_pnl).filter((g) => isNum(g) && g > 0);
  const grossLosses = counted.map((t) => t.gross_pnl).filter((g) => isNum(g) && g < 0);
  const grossWin = sum(grossWins) ?? 0;
  const grossLoss = Math.abs(sum(grossLosses) ?? 0);

  const ordered = counted.slice().sort((a, b) => timeKey(a) - timeKey(b));
  return {
    inRange,
    counted,
    all: stats,
    dayMap,
    days,
    nets,
    winDays,
    loseDays,
    dayWinPct: days.length ? (winDays / days.length) * 100 : null,
    streak: { count: streakCount, sign: streakSign },
    profitFactor: grossLoss > 0 ? grossWin / grossLoss : null,
    grossWin,
    grossSum: sum(fieldValues(counted, "gross_pnl")),
    chargeSum: sum(fieldValues(counted, "charges")),
    ordered,
  };
}

function renderAll() {
  const v = buildView();
  renderOverview(v);
  renderDeveloper(v);
  renderLogs();
  updateBanner();
}

// ---- Overview ----

function renderOverview(v) {
  const hasAny = v.counted.length > 0;
  const a = v.all;

  setText("k-net-label", pnlMode === "gross" ? "Gross P&L" : "Net P&L");
  setText("k-net", hasAny ? signed(a.net) : "–");
  $("k-net").className = `kpi-value ${hasAny ? sgnClass(a.net) : ""}`;
  setText("k-gross", money(v.grossSum));
  setText("k-charges", money(v.chargeSum));

  setText("k-pf", v.profitFactor == null ? "–" : v.profitFactor.toFixed(2));
  setText("k-pf-sub", v.profitFactor == null && v.grossWin > 0 ? "No losing trades yet" : "Gross wins ÷ gross losses");

  mount("ring-win", ringChart(hasAny ? a.winPct / 100 : null, `Trade win rate ${pct(a.winPct)}`));
  $("k-win-sub").replaceChildren(
    el("span", { className: "pos", textContent: `${count(a.w)} ${plural(a.w, "win", "wins")}` }),
    " · ",
    el("span", { className: "neg", textContent: `${count(a.l)} ${plural(a.l, "loss", "losses")}` }));

  if (v.days.length === 0) {
    setText("k-streak", "–");
    $("k-streak").className = "kpi-value";
    setText("k-streak-sub", "No closed days yet");
  } else {
    const s = v.streak;
    const word = s.sign > 0 ? "winning" : s.sign < 0 ? "losing" : "flat";
    setText("k-streak", `${s.count} ${plural(s.count, "day", "days")}`);
    $("k-streak").className = `kpi-value ${s.sign > 0 ? "pos" : s.sign < 0 ? "neg" : ""}`;
    setText("k-streak-sub", s.count
      ? `${s.count} ${word} ${plural(s.count, "day", "days")} in a row · ${count(a.w)} winning trades`
      : `Latest day is flat · ${count(a.w)} winning trades`);
  }

  setText("k-trades", count(a.n));
  setText("k-trades-sub", `${count(v.days.length)} trading ${plural(v.days.length, "day", "days")} · closed & priced`);

  mount("ring-day", ringChart(v.dayWinPct == null ? null : v.dayWinPct / 100, `Winning day rate ${pct(v.dayWinPct)}`));
  setText("k-day-sub", v.days.length ? `${v.winDays} winning days / ${v.loseDays} losing days` : "No closed days yet");

  const ratio = isNum(a.avgWin) && isNum(a.avgLoss) && a.avgLoss !== 0 ? a.avgWin / Math.abs(a.avgLoss) : null;
  setText("k-avg", ratio == null ? "–" : `${ratio.toFixed(2)}×`);
  mount("split-bar", splitBar(a.avgWin, a.avgLoss));
  setText("k-avg-sub", `Avg win ${money(a.avgWin)} · Avg loss ${money(a.avgLoss)}`);

  renderSectors(v);
  mount("cum-chart", cumulativeChart(v));
  renderHeatmap(v);

  const rangeText = { all: "all time", 30: "last 30 days", 7: "last 7 days" }[$("range").value] ?? "";
  if (hasAny) {
    const first = v.days[0];
    const last = v.days[v.days.length - 1];
    setText("summary-line", `${count(a.n)} closed & priced ${plural(a.n, "trade", "trades")} · ${dayLabel(first)} – ${dayLabel(last)} · net = gross − charges`);
  } else {
    setText("summary-line", `No closed & priced trades (${rangeText})`);
  }

  renderNotice(v);
  renderToday();
}

function renderNotice(v) {
  const note = $("trades-note");
  let text = "";
  if (tradesError) text = `${tradesError} The scan results below still work.`;
  else if (v.counted.length === 0) text = modeNow() === "mock" ? NO_TRADES_MOCK : NO_TRADES_LIVE;
  note.textContent = text;
  note.hidden = text === "";
}

function renderSectors(v) {
  const groups = new Map();
  for (const t of v.counted) {
    const key = t.sector || "Unknown sector";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(t);
  }
  const rows = [...groups.entries()]
    .map(([name, list]) => ({ name, s: summarize(list) }))
    .sort((x, y) => y.s.net - x.s.net);
  if (rows.length === 0) {
    mount("sector-list", emptyChart("No closed trades in this range."));
    return;
  }
  const maxAbs = Math.max(...rows.map((r) => Math.abs(r.s.net)), 1);
  mount("sector-list", ...rows.map(({ name, s }) => {
    const share = (Math.abs(s.net) / maxAbs) * 100;
    return el("div", { className: "sector-row" },
      el("div", {},
        el("div", { className: "sector-name", textContent: name }),
        el("div", { className: "sector-meta", textContent: `${count(s.n)} ${plural(s.n, "trade", "trades")} · ${count(s.w)} wins · ${pct(s.winPct)} win` })),
      el("div", { className: `sector-val ${sgnClass(s.net)}`, textContent: signed(s.net) }),
      el("div", { className: "sector-bar" },
        svg("svg", { viewBox: "0 0 100 8", preserveAspectRatio: "none", role: "img", "aria-label": `${name} net ${signed(s.net)}` },
          svg("rect", { x: 0, y: 0, width: 100, height: 8, class: "bar-track" }),
          svg("rect", { x: 0, y: 0, width: share.toFixed(2), height: 8, class: s.net >= 0 ? "bar-pos" : "bar-neg" }))));
  }));
}

function cumulativeChart(v) {
  const points = v.days.map((d, i) => {
    const cum = v.nets.slice(0, i + 1).reduce((a, b) => a + b, 0);
    return { y: cum, title: `${dayLabel(d)}: day ${signed(v.nets[i])}, cumulative ${signed(cum)}` };
  });
  const xLabels = points.length
    ? [{ i: 0, text: dayShort(v.days[0]) }, { i: points.length - 1, text: dayShort(v.days[v.days.length - 1]) }]
    : [];
  const last = points.length ? points[points.length - 1].y : 0;
  return lineChart({
    points,
    color: last < 0 ? "neg" : "pos",
    label: `Cumulative net P&L by trading day, ${points.length} days`,
    xLabels,
    empty: "No closed trades in this range.",
  });
}

function renderHeatmap(v) {
  const wrap = $("heatmap");
  if (v.days.length === 0) {
    wrap.replaceChildren(emptyChart("No closed days in this range."));
    setText("heat-count", "");
    $("heat-rate").replaceChildren();
    return;
  }
  const lastDay = v.days[v.days.length - 1];
  const firstDay = v.days[0];
  const monday = (ymd) => {
    const [y, m, d] = ymd.split("-").map(Number);
    const dt = new Date(Date.UTC(y, m - 1, d));
    const back = (dt.getUTCDay() + 6) % 7;
    return new Date(Date.UTC(y, m - 1, d - back));
  };
  const toYmd = (dt) => `${dt.getUTCFullYear()}-${pad2(dt.getUTCMonth() + 1)}-${pad2(dt.getUTCDate())}`;
  const endMonday = monday(lastDay);
  let startMonday = monday(firstDay);
  const maxWeeks = 26;
  const spanWeeks = Math.round((endMonday - startMonday) / (7 * 864e5)) + 1;
  if (spanWeeks > maxWeeks) startMonday = new Date(endMonday.getTime() - (maxWeeks - 1) * 7 * 864e5);
  const weeks = Math.round((endMonday - startMonday) / (7 * 864e5)) + 1;

  const maxAbs = Math.max(...v.nets.map((x) => Math.abs(x)), 1);
  const cells = [];
  for (let w = 0; w < weeks; w++) {
    for (let r = 0; r < 5; r++) {
      const dt = new Date(startMonday.getTime() + (w * 7 + r) * 864e5);
      const ymd = toYmd(dt);
      const net = v.dayMap.get(ymd);
      const cls = heatClass(net, maxAbs);
      const title = net == null ? `${dayLabel(ymd)}: no trades` : `${dayLabel(ymd)}: ${signed(net)}`;
      cells.push(el("div", { className: `heat-day ${cls}`, title }));
    }
  }
  const labels = el("div", { className: "heat-labels", "aria-hidden": "true" },
    ...["Mon", "Tue", "Wed", "Thu", "Fri"].map((d) => el("span", { textContent: d })));
  wrap.replaceChildren(el("div", { className: "heatmap-inner" }, el("div", { className: "heat-grid" }, labels,
    el("div", { className: "heatmap", role: "img", "aria-label": `Progress tracker: ${v.winDays} winning days of ${v.days.length}` }, ...cells))));
  setText("heat-count", `Winning days ${count(v.winDays)} / ${count(v.days.length)}`);
  const rate = v.days.length ? v.winDays / v.days.length : null;
  $("heat-rate").replaceChildren(svg("svg", { viewBox: "0 0 100 10", preserveAspectRatio: "none", role: "img", "aria-label": `Day win rate ${pct(rate == null ? null : rate * 100)}` },
    svg("rect", { x: 0, y: 0, width: 100, height: 10, class: "rate-track" }),
    svg("rect", { x: 0, y: 0, width: ((rate ?? 0) * 100).toFixed(2), height: 10, class: "rate-fg" })));
}

// Colour bucket for a day's net P&L: darker when the day is a bigger share of the largest day shown.
function heatClass(net, maxAbs) {
  if (!isNum(net) || net === 0) return "h-none";
  const share = Math.abs(net) / (maxAbs || 1);
  const level = share > 0.66 ? 3 : share > 0.33 ? 2 : 1;
  return `${net > 0 ? "h-p" : "h-n"}${level}`;
}

function renderToday() {
  const all = tradesPayload?.trades ?? [];
  const latestDay = all.reduce((best, t) => (!best || t.scan_date > best ? t.scan_date : best), null);
  const todays = latestDay ? all.filter((t) => t.scan_date === latestDay) : [];
  setText("today-date", latestDay ? `· ${dayLabel(latestDay)}` : "");
  setText("today-pnl-head", pnlMode === "gross" ? "Gross P&L" : "Net P&L");

  // The table and its chips always describe the same trades (live or sample).
  const counts = {
    waiting: todays.filter((t) => t.status === "Waiting").length,
    open: todays.filter((t) => t.status === "Open").length,
    closed: todays.filter((t) => CLOSED.has(t.status)).length,
  };
  $("today-chips").replaceChildren(
    chip("Waiting", counts.waiting),
    chip("Open", counts.open),
    chip("Closed", counts.closed));

  const query = queryOf("overview-search");
  const listed = todays.filter((t) => matches(query, t));
  const tbody = $("today-rows");
  if (todays.length > 0 && listed.length === 0) {
    tbody.replaceChildren(emptyRow(6, "No trade matches this search."));
  } else if (todays.length === 0) {
    tbody.replaceChildren(el("tr", {}, el("td", { colSpan: 6, className: "empty",
      textContent: tradesError ? "Trade history is not available right now." : "No trades yet. Press Buy on a buy setup to start one." })));
  } else {
    tbody.replaceChildren(...listed.map((t) => {
      const pnl = CLOSED.has(t.status) ? pnlOf(t) : null;
      return el("tr", {},
        el("td", {}, el("strong", { textContent: t.symbol }), el("small", { className: "sub", textContent: t.name })),
        el("td", {}, badge(t.status, STATUS_TONE[t.status])),
        lastCell(t),
        el("td", { className: "num" }, el("div", { textContent: isNum(t.entry_price) ? fmtNum(t.entry_price, 2) : "–" }),
          el("small", { className: "sub", textContent: clockOf(t.entry_time) })),
        el("td", { className: "num" }, el("div", { textContent: isNum(t.exit_price) ? fmtNum(t.exit_price, 2) : "–" }),
          el("small", { className: "sub", textContent: clockOf(t.exit_time) })),
        el("td", { className: `num ${sgnClass(pnl)}`, textContent: isNum(pnl) ? signed(pnl) : "–" }));
    }));
  }

  const cost = isNum(tradesPayload?.cost_bps_per_side) ? `Charges ${fmtNum(tradesPayload.cost_bps_per_side, 1)} bps per side.` : "";
  const tracker = tradesPayload?.tracking;
  const tracking = tracker
    ? `Tracking ${tracker.enabled ? "on" : "off"} · market ${tracker.market_open ? "open" : "closed"} · last check ${tracker.last_check ? fmtDateTime(tracker.last_check) : "–"}.`
    : "";
  const note = tradesPayload?.capital_note ?? "";
  setText("trade-foot", [note, cost, tracking].filter(Boolean).join(" "));
}

// The newest live price the tracker applied, and when: shows where a waiting trade stands.
function lastCell(t) {
  return el("td", { className: "num" },
    el("div", { textContent: isNum(t.last_price) ? fmtNum(t.last_price, 2) : "–" }),
    el("small", { className: "sub", textContent: clockOf(t.last_seen) }));
}

function zoneText(t) {
  const z = t.levels;
  return z && isNum(z.buy_low) && isNum(z.buy_high) ? `${fmtNum(z.buy_low, 2)} – ${fmtNum(z.buy_high, 2)}` : "–";
}

function chip(label, n) {
  return el("span", { className: "chip" }, `${label} `, el("b", { textContent: count(n) }));
}

// ---- Logs tab: every paper trade of the mode on screen, any status ----

const EXIT_REASON_TEXT = { target: "Target", stop: "Stop", close: "Market close", person: "Exited by you" };
let logsDate = "";        // YYYY-MM-DD, or "" for all dates

// Newest scan date first, then the latest entry (or scan time when never entered).
function logsOrder(a, b) {
  if (a.scan_date !== b.scan_date) return a.scan_date < b.scan_date ? 1 : -1;
  const ta = timeOf(a.entry_time ?? a.scanned_at);
  const tb = timeOf(b.entry_time ?? b.scanned_at);
  return (Number.isNaN(tb) ? 0 : tb) - (Number.isNaN(ta) ? 0 : ta);
}

const priceText = (n) => (isNum(n) ? fmtNum(n, 2) : "–");

function renderLogs() {
  const all = tradesPayload?.trades ?? [];
  const dates = [...new Set(all.map((t) => t.scan_date))].sort().reverse();

  // Date dropdown: keep the current choice even when it has no trades, so it matches the calendar.
  const select = $("logs-date-select");
  const options = [el("option", { value: "", textContent: "All dates" }),
    ...dates.map((d) => el("option", { value: d, textContent: dayLabel(d) }))];
  if (logsDate && !dates.includes(logsDate)) {
    options.push(el("option", { value: logsDate, textContent: `${dayLabel(logsDate)} (no trades)` }));
  }
  select.replaceChildren(...options);
  select.value = logsDate;

  const cal = $("logs-date");
  cal.min = dates.length ? dates[dates.length - 1] : "";
  cal.max = dates.length ? dates[0] : "";
  if (cal.value !== logsDate) cal.value = logsDate;

  const symbols = [...new Set(all.map((t) => t.symbol))].sort();
  $("logs-symbols").replaceChildren(...symbols.map((s) => el("option", { value: s })));

  const query = $("logs-search").value.trim().toLowerCase();
  const shown = all
    .filter((t) => !logsDate || t.scan_date === logsDate)
    .filter((t) => !query || t.symbol.toLowerCase().includes(query) || (t.name ?? "").toLowerCase().includes(query))
    .sort(logsOrder);

  const closed = shown.filter((t) => CLOSED.has(t.status) && isNum(t.net_pnl));
  const net = sum(closed.map((t) => t.net_pnl));
  const countEl = $("logs-count");
  countEl.replaceChildren(
    `${count(shown.length)} of ${count(all.length)} ${plural(all.length, "trade", "trades")}`,
    closed.length ? " · net P&L of closed " : "",
    closed.length ? el("b", { className: sgnClass(net), textContent: signed(net) }) : "");

  const tbody = $("logs-rows");
  if (shown.length === 0) {
    let text = "No trades match these filters.";
    if (tradesError) text = "Trade history is not available right now.";
    else if (!tradesPayload) text = "Loading…";
    else if (all.length === 0) text = modeNow() === "mock" ? "No demo trades yet." : "No trades yet. Press Buy on a buy setup and it is logged here.";
    tbody.replaceChildren(emptyRow(14, text));
    return;
  }
  tbody.replaceChildren(...shown.map((t) => tr([
    td(dayLabel(t.scan_date), { cls: "nowrap" }),
    el("td", {}, el("strong", { textContent: t.symbol }), el("small", { className: "sub", textContent: t.name ?? "" })),
    td(badge(t.status, STATUS_TONE[t.status])),
    td(zoneText(t), { num: true, cls: "nowrap" }),
    lastCell(t),
    td(clockOf(t.entry_time), { num: true }),
    td(priceText(t.entry_price), { num: true }),
    td(clockOf(t.exit_time), { num: true }),
    td(priceText(t.exit_price), { num: true }),
    td(t.exit_reason ? (EXIT_REASON_TEXT[t.exit_reason] ?? t.exit_reason) : "–"),
    td(isNum(t.quantity) ? count(t.quantity) : "–", { num: true }),
    td(signed(t.gross_pnl), { num: true, cls: sgnClass(t.gross_pnl) }),
    td(money(t.charges), { num: true }),
    td(signed(t.net_pnl), { num: true, cls: sgnClass(t.net_pnl) }),
  ])));
}

function setLogsDate(ymd) {
  logsDate = /^\d{4}-\d{2}-\d{2}$/.test(ymd) ? ymd : "";
  renderLogs();
}

// ---- Logs tab: saved scans, by date ----

let scanLog = null;          // { mode, scans: [...] } from /api/results
let scanLogDate = "";        // YYYY-MM-DD shown
let scanLogId = "";          // the scan shown
const scanLogCache = new Map();
const olderDays = new Map(); // "mode day" -> scans of a day older than the ones loaded, once asked for

async function loadScanLog() {
  const mode = modeNow();
  try {
    const body = await api(`/api/results?mode=${mode}`);
    const older = [...olderDays].filter(([key]) => key.startsWith(`${mode} `)).flatMap(([, scans]) => scans);
    const loaded = new Set(body.scans.map((s) => s.id));
    const scans = [...body.scans, ...older.filter((s) => !loaded.has(s.id))].sort((x, y) => (x.id < y.id ? 1 : -1));
    scanLog = { mode, scans, days: body.days, error: null };
  } catch (err) {
    scanLog = { mode, scans: [], days: [], error: err.message };
  }
  renderScanLog();
  const days = [...new Set(scanLog.scans.map((s) => s.date))];
  const chosen = $("full-date").value;
  $("full-date").replaceChildren(el("option", { value: "", textContent: "Recent days" }), ...days.map((d) => el("option", { value: d, textContent: dayLabel(d) })));
  $("full-date").value = days.includes(chosen) ? chosen : "";
  loadFull();
}

const LOG_COLUMNS = 13;
const ALL_SCANS = "all"; // the day's scans merged, without repeats

async function renderScanLog() {
  const tbody = $("scanlog-rows");
  if (!scanLog || scanLog.mode !== modeNow()) {
    tbody.replaceChildren(emptyRow(LOG_COLUMNS, "Loading…"));
    return;
  }
  const scans = scanLog.scans;
  const dates = [...new Set(scans.map((s) => s.date))]; // newest first, as sent
  if (!dates.includes(scanLogDate)) scanLogDate = dates[0] ?? "";
  $("scanlog-date").replaceChildren(...dates.map((d) => el("option", { value: d, textContent: dayLabel(d) })));
  $("scanlog-date").value = scanLogDate;
  const cal = $("scanlog-cal");
  cal.min = scanLog.days.at(-1) ?? ""; // any saved day can be picked, also one not loaded yet
  cal.max = scanLog.days[0] ?? "";
  cal.value = scanLogDate;

  const ofDay = scans.filter((s) => s.date === scanLogDate);
  if (!ofDay.some((s) => s.id === scanLogId)) scanLogId = ofDay.length ? ALL_SCANS : "";
  const all = ofDay.length ? [el("option", { value: ALL_SCANS, textContent: `All ${count(ofDay.length)} ${plural(ofDay.length, "scan", "scans")}, no repeats` })] : [];
  $("scanlog-scan").replaceChildren(...all, ...ofDay.map((s) => el("option", { value: s.id,
    textContent: `${s.time.slice(0, 5)} · ${s.index}${s.automatic ? " (automatic)" : ""} · ${count(s.rows)} ${plural(s.rows, "stock", "stocks")} · ${count(s.setups)} ${plural(s.setups, "setup", "setups")}` })));
  $("scanlog-scan").value = scanLogId;
  setText("scanlog-count", `${count(scans.length)} saved ${plural(scans.length, "scan", "scans")} on ${count(dates.length)} ${plural(dates.length, "day", "days")}`);

  if (scanLog.error) return tbody.replaceChildren(emptyRow(LOG_COLUMNS, `Saved scans are not available: ${scanLog.error}`));
  if (!scanLogId) return tbody.replaceChildren(emptyRow(LOG_COLUMNS, "No saved scans yet. Each scan you start is kept here."));
  const id = scanLogId;
  if (id === ALL_SCANS) return renderDayLog(scanLogDate, scanLog.mode);
  let result = scanLogCache.get(id);
  if (!result) {
    tbody.replaceChildren(emptyRow(LOG_COLUMNS, "Loading…"));
    try {
      result = await api(`/api/results/${encodeURIComponent(id)}`);
    } catch (err) {
      if (scanLogId === id) tbody.replaceChildren(emptyRow(LOG_COLUMNS, err.message));
      return;
    }
    scanLogCache.set(id, result);
  }
  if (scanLogId !== id) return; // another scan was chosen meanwhile
  const rows = result.rows ?? [];
  if (rows.length === 0) return tbody.replaceChildren(emptyRow(LOG_COLUMNS, "This scan found no stock with material news."));
  const meta = ofDay.find((s) => s.id === id);
  tbody.replaceChildren(...rows.map((row) => buildRow({ ...row, frozen: true, logged_date: meta.date, logged_time: meta.time, logged_index: meta.index, logged_automatic: meta.automatic }, "log")));
}

// The day's scans as one log: a stock again only when its price, status, signal or levels changed.
async function renderDayLog(day, mode) {
  const tbody = $("scanlog-rows");
  const current = () => scanLogId === ALL_SCANS && scanLogDate === day && modeNow() === mode;
  try {
    const body = await api(`/api/log?mode=${mode}&day=${day}&limit=5000`);
    if (!current()) return;
    const n = body.total;
    setText("scanlog-count", `${count(n)} ${plural(n, "entry", "entries")} from ${count(body.scans)} ${plural(body.scans, "scan", "scans")} · ${count(body.repeats)} unchanged ${plural(body.repeats, "repeat", "repeats")} left out`);
    if (n === 0) return tbody.replaceChildren(emptyRow(LOG_COLUMNS, "These scans found no stock with material news."));
    tbody.replaceChildren(...body.entries.map((row) => buildRow({ ...row, frozen: true }, "log")));
  } catch (err) {
    if (current()) tbody.replaceChildren(emptyRow(LOG_COLUMNS, err.message));
  }
}

async function setScanLogDate(ymd) {
  const mode = modeNow();
  if (scanLog?.days.includes(ymd) && !scanLog.scans.some((s) => s.date === ymd)) {
    setText("scanlog-count", `Loading ${dayLabel(ymd)}…`);
    try {
      olderDays.set(`${mode} ${ymd}`, (await api(`/api/results?mode=${mode}&day=${ymd}`)).scans);
      await loadScanLog();
    } catch (err) {
      showError(err.message);
    }
  }
  scanLogDate = /^\d{4}-\d{2}-\d{2}$/.test(ymd) ? ymd : "";
  scanLogId = "";
  renderScanLog();
}

function wireLogs() {
  $("scanlog-date").addEventListener("change", (e) => setScanLogDate(e.target.value));
  $("scanlog-cal").addEventListener("change", (e) => setScanLogDate(e.target.value));
  $("scanlog-scan").addEventListener("change", (e) => { scanLogId = e.target.value; renderScanLog(); });
  $("tab-logs").addEventListener("click", loadScanLog);
  $("log-date").addEventListener("change", (e) => loadRunLogs(e.target.value));
  $("log-run").addEventListener("change", showRunLog);
  $("full-search").addEventListener("input", later(resetFull, 250));
  $("full-date").addEventListener("change", resetFull);
  $("full-more").addEventListener("click", () => { fullLimit += FULL_STEP; loadFull(); });
  $("overview-search").addEventListener("input", () => { renderResults(); renderPicks(); renderToday(); });
  $("mock").addEventListener("change", loadScanLog);
  loadScanLog();
  $("logs-search").addEventListener("input", renderLogs);
  $("logs-date-select").addEventListener("change", (e) => setLogsDate(e.target.value));
  $("logs-date").addEventListener("change", (e) => setLogsDate(e.target.value));
  $("logs-clear").addEventListener("click", () => {
    $("logs-search").value = "";
    setLogsDate("");
  });
}

// ---- Developer tab ----

const td =(content, opts = {}) => el("td", { className: [opts.num ? "num" : "", opts.cls ?? ""].join(" ").trim() }, content);
const tr = (cells, total = false) => el("tr", { className: total ? "total" : "" }, ...cells);
function emptyRow(colSpan, text) {
  return el("tr", {}, el("td", { colSpan, className: "empty", textContent: text }));
}
const wl = (s) => `${count(s.w)} / ${count(s.l)}`;

function renderDeveloper(v) {
  renderDays(v);
  renderWinsLosses(v);
  renderMarket(v);
  renderCalendar(v);
}

function renderDays(v) {
  const dowRows = [];
  const dowItems = [];
  for (const d of MON_FRI) {
    const list = v.counted.filter((t) => weekdayOf(t.scan_date) === d);
    const s = summarize(list);
    const name = WEEKDAY_SHORT[d];
    dowItems.push({ label: name, sub: `${count(s.n)} ${plural(s.n, "trade", "trades")}`, value: s.n ? s.net : null, title: `${name}: ${signed(s.net)}, ${count(s.n)} trades` });
    dowRows.push(tr([
      td(name),
      td(count(s.days), { num: true }),
      td(count(s.n), { num: true }),
      td(wl(s), { num: true }),
      td(pct(s.winPct), { num: true }),
      td(money(meanPnl(list, true)), { num: true }),
      td(money(meanPnl(list, false)), { num: true }),
      td(signed(s.net), { num: true, cls: sgnClass(s.net) }),
    ]));
  }
  const all = v.all;
  dowRows.push(tr([
    td("All", { cls: "" }),
    td(count(all.days), { num: true }),
    td(count(all.n), { num: true }),
    td(wl(all), { num: true }),
    td(pct(all.winPct), { num: true }),
    td(money(all.avgWin), { num: true }),
    td(money(all.avgLoss), { num: true }),
    td(signed(all.net), { num: true, cls: sgnClass(all.net) }),
  ], true));
  mount("dow-chart", barChart({ items: dowItems, label: "Net P&L by day of week", empty: "No closed trades in this range." }));
  $("dow-rows").replaceChildren(...dowRows);

  const bucketRows = [];
  const bucketItems = [];
  const timed = v.counted.filter((t) => Number.isFinite(minutesOf(t.entry_time)));
  for (const b of ENTRY_BUCKETS) {
    const list = timed.filter((t) => {
      const m = minutesOf(t.entry_time);
      return m >= b.from && m < b.to;
    });
    const s = summarize(list);
    bucketItems.push({ label: b.label, sub: `${count(s.n)} ${plural(s.n, "trade", "trades")}`, value: s.n ? s.net : null, title: `${b.label}: ${signed(s.net)}, ${count(s.n)} trades` });
    bucketRows.push(tr([
      td(b.label),
      td(count(s.n), { num: true }),
      td(wl(s), { num: true }),
      td(pct(s.winPct), { num: true }),
      td(money(s.avg), { num: true }),
      td(signed(s.net), { num: true, cls: sgnClass(s.net) }),
    ]));
  }
  mount("et-chart", barChart({ items: bucketItems, label: "Net P&L by entry time", empty: "No entered trades in this range." }));
  $("et-rows").replaceChildren(...bucketRows);
}

// Average of a day's trades by sign: the wins (true) or the losses (false) of a list.
function meanPnl(list, wins) {
  const vals = list.map(pnlOf).filter((x) => (wins ? x > 0 : !(x > 0)));
  return mean(vals);
}

function renderWinsLosses(v) {
  const wins = v.ordered.filter((t) => pnlOf(t) > 0);
  const losses = v.ordered.filter((t) => !(pnlOf(t) > 0));
  setText("wins-count", count(wins.length));
  setText("losses-count", count(losses.length));
  $("wins-stats").replaceChildren(...statsItems(wins, v, "best"));
  $("losses-stats").replaceChildren(...statsItems(losses, v, "worst"));

  // Running total in time order; only the trades of one side add to it.
  const cumulative = (keep) => {
    let run = 0;
    return v.ordered.map((t, i) => {
      if (keep(pnlOf(t))) run += pnlOf(t);
      return { y: run, title: `Trade ${i + 1}, ${t.symbol}, ${dayLabel(t.scan_date)}: running ${signed(run)}` };
    });
  };
  const winPoints = cumulative((x) => x > 0);
  const lossPoints = cumulative((x) => !(x > 0));
  const trades = v.ordered.length;
  const xLabels = trades ? [{ i: 0, text: "Trade 1" }, { i: trades - 1, text: `Trade ${trades}` }] : [];
  mount("wins-cum", lineChart({ points: winPoints, color: "pos", label: "Cumulative net P&L of winning trades", xLabels, empty: "No closed trades in this range." }));
  mount("losses-cum", lineChart({ points: lossPoints, color: "neg", label: "Cumulative net P&L of losing trades", xLabels, empty: "No closed trades in this range." }));
}

// Stats list for one group (wins or losses). "Share" is of all closed trades in the range.
function statsItems(group, v, extremeKind) {
  const s = summarize(group);
  const allN = v.all.n;
  const nets = fieldValues(group, "net_pnl");
  const charges = fieldValues(group, "charges");
  const holds = group.map(holdingMs).filter(isNum);
  let largest = null;
  for (const t of group) {
    const p = pnlOf(t);
    if (largest === null || (extremeKind === "best" ? p > pnlOf(largest) : p < pnlOf(largest))) largest = t;
  }
  const items = [
    ["Total trades", count(s.n)],
    ["Total net P&L", signed(sum(nets))],
    ["Total gross P&L", signed(sum(fieldValues(group, "gross_pnl")))],
    ["Average net P&L", signed(mean(nets))],
    ["Largest trade", largest ? `${signed(pnlOf(largest))} · ${dayShort(largest.scan_date)} · ${largest.symbol}` : "–"],
    ["Average holding time", durationText(mean(holds))],
    ["Average charges / trade", money(mean(charges))],
    ["Total charges", money(sum(charges))],
    ["Target hit", count(s.exits.target)],
    ["Stop hit", count(s.exits.stop)],
    ["Closed at close", count(s.exits.close)],
    ["Exited by you", count(s.exits.person)],
    ["Share of all trades", allN ? pct((s.n / allN) * 100, 1) : "–"],
  ];
  return items.map(([label, value]) => el("div", {}, el("dt", { textContent: label }), el("dd", { textContent: value })));
}

function renderMarket(v) {
  const timed = v.counted.filter((t) => Number.isFinite(minutesOf(t.entry_time)));
  const items = [];
  const rows = [];
  for (const s of SESSIONS) {
    const list = timed.filter((t) => {
      const m = minutesOf(t.entry_time);
      return m >= s.from && m < s.to;
    });
    const st = summarize(list);
    items.push({
      label: `${s.label} ${s.window}`,
      sub: `${count(st.n)} ${plural(st.n, "trade", "trades")} · ${pct(st.winPct)} win`,
      value: st.n ? st.net : null,
      title: `${s.label} ${s.window}: ${signed(st.net)}, ${count(st.n)} trades, ${pct(st.winPct)} win`,
    });
    rows.push(tr([
      td(s.label),
      td(count(st.n), { num: true }),
      td(wl(st), { num: true }),
      td(pct(st.winPct), { num: true }),
      td(money(st.avg), { num: true }),
      td(durationText(st.holdMs), { num: true }),
      td(signed(st.net), { num: true, cls: sgnClass(st.net) }),
    ]));
  }
  mount("session-chart", barChart({ items, label: "Net P&L by session window", empty: "No entered trades in this range." }));
  $("session-rows").replaceChildren(...rows);

  $("kind-rows").replaceChildren(...KINDS.map((kind) => {
    const st = summarize(v.counted.filter((t) => t.kind === kind));
    return tr([
      td(kind),
      td(count(st.n), { num: true }),
      td(wl(st), { num: true }),
      td(pct(st.winPct), { num: true }),
      td(money(st.avg), { num: true }),
      td(signed(st.net), { num: true, cls: sgnClass(st.net) }),
    ]);
  }));
}

function renderCalendar(v) {
  const years = [...new Set(v.counted.map((t) => Number(t.scan_date.slice(0, 4))))].sort((a, b) => a - b);
  const thisYear = new Date().getFullYear();
  const minYear = years.length ? years[0] : thisYear;
  const maxYear = years.length ? years[years.length - 1] : thisYear;
  if (calYear == null || calYear < minYear || calYear > maxYear) calYear = maxYear;
  setText("cal-year", String(calYear));
  $("cal-prev").disabled = calYear <= minYear;
  $("cal-next").disabled = calYear >= maxYear;

  const yearKey = String(calYear);
  const yearTrades = v.counted.filter((t) => t.scan_date.startsWith(`${yearKey}-`));
  const yearStats = summarize(yearTrades);
  const yearDays = [...v.dayMap.keys()].filter((d) => d.startsWith(`${yearKey}-`));
  setText("cal-year-stats", `${signed(yearStats.net)} net · ${count(yearDays.length)} trading ${plural(yearDays.length, "day", "days")} · ${count(yearStats.n)} ${plural(yearStats.n, "trade", "trades")}`);
  $("cal-year-stats").className = `muted ${sgnClass(yearStats.net)}`;

  const monthNet = (m) => {
    const prefix = `${yearKey}-${pad2(m + 1)}-`;
    const list = yearTrades.filter((t) => t.scan_date.startsWith(prefix));
    return { n: list.length, net: list.length ? sum(list.map(pnlOf)) : null };
  };
  const chips = [];
  for (let m = 0; m < 12; m++) {
    const mn = monthNet(m);
    chips.push(el("span", { className: "chip" }, `${MONTHS[m]} `,
      el("b", { className: sgnClass(mn.net), textContent: mn.net == null ? "–" : signed(mn.net) })));
  }
  chips.push(el("span", { className: "chip dark" }, `Year ${calYear} `,
    el("b", { textContent: yearStats.n ? signed(yearStats.net) : "–" })));
  $("cal-months").replaceChildren(...chips);

  const maxAbs = Math.max(...yearDays.map((d) => Math.abs(v.dayMap.get(d))), 1);
  const months = [];
  for (let m = 0; m < 12; m++) {
    const mn = monthNet(m);
    const first = new Date(Date.UTC(calYear, m, 1));
    const daysInMonth = new Date(Date.UTC(calYear, m + 1, 0)).getUTCDate();
    const cells = [];
    for (let i = 0; i < first.getUTCDay(); i++) cells.push(el("div", { className: "cal-day blank" }));
    for (let d = 1; d <= daysInMonth; d++) {
      const ymd = `${yearKey}-${pad2(m + 1)}-${pad2(d)}`;
      const net = v.dayMap.get(ymd);
      cells.push(el("div", {
        className: `cal-day ${heatClass(net, maxAbs)}`,
        title: net == null ? `${dayLabel(ymd)}: no trades` : `${dayLabel(ymd)}: ${signed(net)}`,
        textContent: String(d),
      }));
    }
    months.push(el("div", { className: "cal-month" },
      el("div", { className: "cal-head" },
        el("h3", { textContent: MONTHS_LONG[m] }),
        el("span", { textContent: mn.n ? `${signed(mn.net)} · ${count(mn.n)} ${plural(mn.n, "trade", "trades")}` : "–" })),
      el("div", { className: "cal-table", "aria-hidden": "true" },
        ...WEEKDAY_SHORT.map((w) => el("div", { className: "cal-wd", textContent: w[0] })),
        ...cells),
      mn.n ? "" : el("p", { className: "cal-empty", textContent: "No trades logged" })));
  }
  $("cal-grid").replaceChildren(...months);
}

// ---- Tabs and theme ----

function selectTab(tabs, target, focus) {
  for (const t of tabs) {
    const on = t === target;
    t.setAttribute("aria-selected", on ? "true" : "false");
    t.tabIndex = on ? 0 : -1;
    const panel = document.getElementById(t.getAttribute("aria-controls"));
    if (panel) panel.hidden = !on;
  }
  if (focus) target.focus();
}

function wireTabs(list, onPick) {
  const tabs = [...list.querySelectorAll('[role="tab"]')];
  for (const tab of tabs) {
    tab.addEventListener("click", () => {
      selectTab(tabs, tab, false);
      if (onPick) onPick(tab);
    });
    tab.addEventListener("keydown", (e) => {
      const i = tabs.indexOf(tab);
      let next = null;
      if (e.key === "ArrowRight") next = tabs[(i + 1) % tabs.length];
      else if (e.key === "ArrowLeft") next = tabs[(i - 1 + tabs.length) % tabs.length];
      else if (e.key === "Home") next = tabs[0];
      else if (e.key === "End") next = tabs[tabs.length - 1];
      if (!next) return;
      e.preventDefault();
      selectTab(tabs, next, true);
      if (onPick) onPick(next);
    });
  }
}

function currentTheme() {
  return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  $("theme").textContent = theme === "dark" ? "Light theme" : "Dark theme";
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch {
    /* storage can be blocked; the theme still applies for this visit */
  }
}

function setPnlMode(mode) {
  pnlMode = mode;
  for (const b of document.querySelectorAll("[data-pnl]")) {
    b.setAttribute("aria-pressed", b.dataset.pnl === mode ? "true" : "false");
  }
  renderAll();
}

function exportCsv() {
  const v = buildView();
  const header = ["id", "mode", "symbol", "name", "sector", "kind", "status", "scan_date", "entry_time", "entry_price",
    "exit_time", "exit_price", "exit_reason", "quantity", "gross_pnl", "charges", "net_pnl", "last_seen", "last_price"];
  const cell = (x) => {
    const s = x == null ? "" : String(x);
    return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  const lines = [header.join(",")];
  for (const t of v.inRange) lines.push(header.map((k) => cell(t[k])).join(","));
  const blob = new Blob(["\uFEFF" + lines.join("\r\n") + "\r\n"], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: `paper-trades-${modeNow()}.csv` });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  setStatus(`Exported ${count(v.inRange.length)} ${plural(v.inRange.length, "trade", "trades")} to CSV.`);
}

// ---- Start ----

async function refreshEverything() {
  await loadTrades();
  refreshTradesToday().then(renderAll);
}

async function init() {
  applyTheme(currentTheme());
  $("theme").addEventListener("click", () => applyTheme(currentTheme() === "dark" ? "light" : "dark"));
  $("run").addEventListener("click", startScan);
  $("mock").addEventListener("change", onModeChange);
  $("range").addEventListener("change", renderAll);
  $("export").addEventListener("click", exportCsv);
  $("cal-prev").addEventListener("click", () => { calYear -= 1; renderAll(); });
  $("cal-next").addEventListener("click", () => { calYear += 1; renderAll(); });
  for (const b of document.querySelectorAll("[data-pnl]")) {
    b.addEventListener("click", () => setPnlMode(b.dataset.pnl));
  }
  wireTabs(document.querySelector(".tablist"), null);
  wireTabs(document.querySelector("#panel-developer .subtabs"), null);
  wireLogs();
  $("log").addEventListener("scroll", () => {
    const log = $("log");
    follow = log.scrollTop + log.clientHeight >= log.scrollHeight - 8;
  });
  $("index").addEventListener("change", syncLive);
  $("live-toggle").addEventListener("click", () => { livePaused = !livePaused; syncLive(); });
  document.addEventListener("visibilitychange", syncLive);
  setInterval(renderLiveStatus, 1000);
  setInterval(pollPrices, PRICE_POLL_MS);
  setInterval(refreshEverything, TRADES_POLL_MS);

  try {
    state = await api("/api/state");
  } catch (err) {
    setText("last-scan", "unavailable");
    showError(err.message);
    tableMessage(EMPTY_NO_SCAN);
    loadTrades();
    return;
  }

  $("index").replaceChildren(...state.indices.map((name) => el("option", { value: name, textContent: name })));
  $("index").value = state.default_index;

  // Mock is the default until the graph is ready; a saved choice wins after that.
  $("mock").checked = !state.live_ready.graph || readSavedMock();
  latest = state.latest ?? { live: null, mock: null };
  (state.today ?? []).forEach(remember);
  tradesToday = state.trades_today ?? null;

  if (state.running && state.run_id) {
    joinActiveRun(state);
  } else {
    showLatest();
    loadRunLogs("", true);
  }
  syncLive();
  await loadTrades();
  pollPrices();
}

init();
