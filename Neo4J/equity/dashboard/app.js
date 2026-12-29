"use strict";

const PAGE_SIZE = 100;
const NONE = "(none)";
const CAPS = ["Large", "Mid", "Small", "Micro", "Unclassified"];
const $ = (id) => document.getElementById(id);
const number = (n) => n.toLocaleString("en-IN");
let companies = [];
let indices = [];
let shown = PAGE_SIZE;

// Names come from data files, so they are only ever added as text, never as HTML.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

function countBy(rows, key) {
  const counts = new Map();
  for (const row of rows) counts.set(key(row), (counts.get(key(row)) ?? 0) + 1);
  return counts;
}

function fillSelect(id, options, first) {
  const select = $(id);
  const before = select.value;
  select.replaceChildren(...(first ? [el("option", { value: "", textContent: first })] : []),
    ...options.map(([value, text]) => el("option", { value, textContent: text })));
  if ([...select.options].some((o) => o.value === before)) select.value = before;
}

// One row per bar. With onPick, a bar is a button that sets or clears a filter.
function drawBars(id, rows, { picked = "", onPick, unit = "", max } = {}) {
  const top = max ?? Math.max(1, ...rows.map((r) => r.value));
  $(id).replaceChildren(...rows.map((row) => {
    const fill = el("span", { className: "fill" });
    fill.style.width = `${(100 * row.value) / top}%`;
    if (row.value > 0) fill.style.minWidth = "2px";
    const text = number(row.value) + unit;
    const bar = el(onPick ? "button" : "div", { className: "bar", title: row.title ?? `${row.name}: ${text}` },
      el("span", { className: "name", textContent: row.name }), el("span", {}, fill),
      el("span", { className: "value", textContent: text }));
    if (picked && picked !== row.name) bar.classList.add("faded");
    if (onPick) {
      bar.type = "button";
      bar.setAttribute("aria-pressed", String(picked === row.name));
      bar.onclick = () => onPick(row.name);
    }
    return bar;
  }));
}

function companyRow(company) {
  return el("tr", {},
    el("td", {}, el("button", { type: "button", textContent: company.name, onclick: () => showCompany(company) })),
    el("td", { textContent: company.symbol ?? "" }), el("td", { textContent: company.sector ?? "–" }),
    el("td", { textContent: company.cap ?? "–" }),
    el("td", { className: "num", textContent: company.indices.length }));
}

function fillRows(id, rows, columns, emptyText) {
  $(id).replaceChildren(...(rows.length ? rows
    : [el("tr", {}, el("td", { className: "empty", colSpan: columns, textContent: emptyText }))]));
}

// ---- Companies ----
function filterCompanies(skip) {
  const words = $("search").value.trim().toLowerCase();
  const index = $("index").value;
  const sector = skip === "sector" ? "" : $("sector").value;
  const cap = skip === "cap" ? "" : $("cap").value;
  return companies.filter((c) => (!words || c.text.includes(words))
    && (!index || c.indexSet.has(Number(index)))
    && (!sector || (c.sector ?? NONE) === sector) && (!cap || (c.cap ?? NONE) === cap));
}

function drawCompanies() {
  const rows = filterCompanies();
  // Each chart ignores its own filter, so the other choices stay visible, only faded.
  const caps = countBy(filterCompanies("cap"), (c) => c.cap ?? NONE);
  const sectors = countBy(filterCompanies("sector"), (c) => c.sector ?? NONE);
  const pick = (id) => (name) => {
    $(id).value = $(id).value === name ? "" : name;
    changed();
    [...$(`${id}-bars`).children].find((b) => b.title.startsWith(`${name}: `))?.focus();
  };
  drawBars("cap-bars", CAPS.map((name) => ({ name, value: caps.get(name) ?? 0 })),
    { picked: $("cap").value, onPick: pick("cap") });
  const missing = sectors.get(NONE) ?? 0;
  sectors.delete(NONE);
  drawBars("sector-bars", [...sectors].map(([name, value]) => ({ name, value }))
    .sort((a, b) => b.value - a.value || a.name.localeCompare(b.name)),
  { picked: $("sector").value, onPick: pick("sector") });
  $("sector-note").textContent = missing
    ? `${number(missing)} more have no sector: NSE gives an industry only for companies in its broad indices.` : "";
  $("company-count").textContent = `${number(rows.length)} ${rows.length === 1 ? "company" : "companies"}`;
  fillRows("company-rows", rows.slice(0, shown).map(companyRow), 5, "No company matches these filters.");
  $("more").hidden = rows.length <= shown;
}

function changed() {
  shown = PAGE_SIZE;
  drawCompanies();
}

function showCompany(company) {
  $("detail-name").textContent = company.name;
  const facts = [["Symbol", company.symbol], ["ISIN", company.isin], ["Sector", company.sector],
    ["Size", company.cap], ["Group", company.groups.join(", ")],
    ["Owned by", company.owners.map((o) => `${o.name} (${o.percent}%, ${o.as_of})`).join(", ")],
    ["Listed", company.listed ? "Yes" : "No"]];
  $("detail-facts").replaceChildren(...facts.filter(([, value]) => value).flatMap(([name, value]) =>
    [el("dt", { textContent: name }), el("dd", { textContent: value })]));
  const byCategory = Map.groupBy(company.indices, (i) => indices[i].category);
  $("detail-indices").replaceChildren(...(byCategory.size ? [...byCategory].flatMap(([category, list]) => [
    el("h3", { textContent: `${category} indices (${list.length})` }),
    el("div", { className: "links" }, ...list.map((i) =>
      el("button", { type: "button", textContent: indices[i].name, onclick: () => openIndex(i) })))])
    : [el("h3", { textContent: "In no index" })]));
  $("detail").showModal();
  $("detail").scrollTop = 0;
}

function openIndex(i) {
  $("detail").close();
  document.querySelector("#companies form").reset();
  $("index").value = String(i);
  changed();
  showView("companies");
}

// ---- Indices ----
function drawIndices() {
  const words = $("index-search").value.trim().toLowerCase();
  const category = $("category").value;
  const rows = indices.filter((i) => i.name.toLowerCase().includes(words) && (!category || i.category === category));
  $("index-count").textContent = `${number(rows.length)} ${rows.length === 1 ? "index" : "indices"}`;
  fillRows("index-rows", rows.map((i) => el("tr", {},
    el("td", {}, el("button", { type: "button", textContent: i.name, onclick: () => openIndex(i.place) })),
    el("td", { textContent: i.category }), el("td", { className: "num", textContent: number(i.members.length) }),
    el("td", { textContent: i.topSector }))), 4, "No index matches these filters.");
}

// ---- Overlap ----
function drawOverlap() {
  const [a, b] = [indices[$("first").value], indices[$("second").value]];
  const inBoth = (other) => a.members.filter((c) => c.indexSet.has(other.place));
  const shared = inBoth(b);
  $("overlap-title").textContent = `${a.name} and ${b.name}`;
  drawBars("overlap-bars", [{ name: "In both", value: shared.length },
    { name: "Only in first", title: `Only in ${a.name}: ${number(a.members.length - shared.length)}`, value: a.members.length - shared.length },
    { name: "Only in second", title: `Only in ${b.name}: ${number(b.members.length - shared.length)}`, value: b.members.length - shared.length }]);
  $("closest-title").textContent = `Most similar to ${a.name}`;
  const closest = indices.filter((i) => i !== a)
    .map((i) => {
      const both = inBoth(i).length;
      return { name: i.name, share: both / Math.max(1, a.members.length + i.members.length - both) };
    })
    .sort((x, y) => y.share - x.share || x.name.localeCompare(y.name)).slice(0, 12)
    .map((i) => ({ name: i.name, value: Math.floor(100 * i.share) })); // so 100% always means the same companies
  drawBars("closest-bars", closest, { unit: "%", max: 100, onPick: (name) => {
    $("second").value = String(indices.find((i) => i.name === name).place);
    drawOverlap();
  } });
  $("shared-title").textContent = `${number(shared.length)} in both`;
  fillRows("shared-rows", shared.map(companyRow), 5, "These two indices share no company.");
}

// ---- Page ----
function showView(name) {
  for (const button of document.querySelectorAll("nav button")) {
    const current = button.dataset.view === name;
    $(button.dataset.view).hidden = !current;
    current ? button.setAttribute("aria-current", "page") : button.removeAttribute("aria-current");
  }
  window.scrollTo(0, 0);
}

function use(data) {
  // An index is remembered by name, because its number can change when the graph does.
  const remembered = ["index", "first", "second"].map((id) => [id, indices[$(id).value]?.name]);
  indices = data.indices.map((i, place) => ({ ...i, place, members: [] }));
  companies = data.companies.map((c) => ({ ...c, sector: c.sectors[0], cap: c.caps[0], indexSet: new Set(c.indices),
    text: [c.name, c.symbol, c.isin].filter(Boolean).join("\n").toLowerCase() }));
  for (const c of companies) for (const i of c.indices) indices[i].members.push(c);
  for (const i of indices) {
    const [top] = [...countBy(i.members.filter((c) => c.sector), (c) => c.sector)].sort((a, b) => b[1] - a[1]);
    i.topSector = top ? `${top[0]} (${top[1]})` : "–";
  }
  const options = indices.map((i) => [String(i.place), i.name]);
  const sectors = [...new Set(companies.map((c) => c.sector).filter(Boolean))].sort();
  fillSelect("index", options, "All companies");
  fillSelect("sector", [...sectors.map((s) => [s, s]), [NONE, "No sector"]], "All sectors");
  fillSelect("cap", CAPS.map((c) => [c, c]), "All sizes");
  fillSelect("category", [...new Set(indices.map((i) => i.category))].sort().map((c) => [c, c]), "All categories");
  fillSelect("first", options);
  fillSelect("second", options);
  const place = (name) => String(indices.find((i) => i.name === name)?.place ?? "");
  const start = { first: "Nifty 50", second: "Nifty 100" };
  for (const [id, name] of remembered) $(id).value = place(name) || place(start[id]) || (id === "index" ? "" : "0");
}

async function load() {
  $("reload").disabled = true;
  document.querySelector("main").classList.add("loading");
  try {
    const reply = await fetch("api/graph");
    const data = await reply.json();
    if (!reply.ok) throw new Error(data.error ?? `The server answered ${reply.status}`);
    if (!data.indices.length) throw new Error("The graph is empty. Run rebuild.py first.");
    use(data);
    drawCompanies();
    drawIndices();
    drawOverlap();
    document.querySelector("main").hidden = false;
    $("error").hidden = true;
    $("read-at").textContent = `Read from Neo4j ${new Date(data.read_at).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" })}`;
  } catch (problem) {
    $("error").textContent = `Could not read the graph. ${problem instanceof TypeError ? "Is dashboard.py still running?" : problem.message}`;
    $("error").hidden = false;
    $("read-at").textContent = companies.length ? "Showing the data read earlier" : "";
  } finally {
    $("reload").disabled = false;
    document.querySelector("main").classList.remove("loading");
  }
}

for (const form of document.querySelectorAll(".filters")) {
  form.addEventListener("submit", (event) => event.preventDefault());
  const draw = { companies: changed, indices: drawIndices, overlap: drawOverlap }[form.parentElement.id];
  form.addEventListener("input", draw);
  form.addEventListener("reset", () => setTimeout(draw)); // the fields are cleared after this event
}
for (const button of document.querySelectorAll("nav button")) button.onclick = () => showView(button.dataset.view);
$("more").onclick = () => { shown += PAGE_SIZE; drawCompanies(); };
$("reload").onclick = load;
load();
