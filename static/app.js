"use strict";
const REFRESH_MS = 15000;
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const store = (k, v) => v === undefined ? JSON.parse(localStorage.getItem(k) || "null") : localStorage.setItem(k, JSON.stringify(v));

let S = null;                       // latest state from the server
let tab = store("tab") || "log", range = store("range") || "auto";
let opened = null;                  // expanded rows; null = open positions by default
let busy = false, dragging = null;
const chartData = {};               // "TICKER range" -> {points, range, at}

// ---------- formatting ----------
const usd = (v, d = 2) => v == null ? "–" : v.toLocaleString("en-US", { style: "currency", currency: "USD", minimumFractionDigits: d, maximumFractionDigits: d });
const price = v => v == null ? "–" : usd(v, v < 1 ? 4 : 2);
const signed = v => v == null ? "–" : (v > 0.004 ? "+" : v < -0.004 ? "−" : "") + usd(Math.abs(v));
const pct = v => v == null ? "–" : (v > 0.004 ? "+" : v < -0.004 ? "−" : "") + Math.abs(v).toFixed(2) + "%";
const cls = v => v == null || Math.abs(v) < 0.005 ? "" : v > 0 ? "up" : "down";
const pnl = v => `<span class="${cls(v)}">${signed(v)}</span>`;
const qty = v => v.toLocaleString("en-US", { maximumFractionDigits: 6 });
const when = (ts, time = true) => new Date(ts * 1000).toLocaleString("en-US", {
  month: "short", day: "numeric", year: new Date(ts * 1000).getFullYear() === new Date().getFullYear() ? undefined : "numeric",
  hour: time ? "numeric" : undefined, minute: time ? "2-digit" : undefined });
const KIND = { open: "Opened", add: "Added", trim: "Trimmed", close: "Closed" };
const VERDICT = { good: "✓ Good", poor: "✕ Poor", even: "– Even", pending: "–" };
const verdict = l => `<span class="verdict ${{ good: "up", poor: "down" }[l.verdict] || ""}">${VERDICT[l.verdict]}</span>`;
const SIDE = { buy: "Bought", sell: "Sold", short: "Shorted", cover: "Covered" };

// ---------- server ----------
async function api(method, path, body) {
  let r;
  try {
    r = await fetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) });
  } catch { throw Error("Tradebook isn't running. Start it again with “Start Tradebook.bat”."); }
  const data = await r.json();
  if (!r.ok) throw Error(data.error);
  if (data.totals && !("dividends" in data.totals)) throw Error("Tradebook was updated. Close its window and start it again to finish.");
  return data;
}
async function change(method, path, body = {}) {
  const data = await api(method, path, body);
  S = data; render(true);
  return data;
}
async function refresh() {
  if (busy) return;
  busy = true; $("#refresh").disabled = true;
  try {
    if (!S) { S = await api("GET", "/api/state"); render(); $("#asof").textContent = "Loading prices…"; }
    S = await api("GET", "/api/state?refresh=1");
    render();
  } catch (e) { warn(e.message); }
  busy = false; $("#refresh").disabled = false;
}
function warn(text) { $("#warning").textContent = text || ""; }

// ---------- page ----------
function render(force) {
  const t = S.totals;
  const tile = (label, v, c = "") => `<div class="${c}"><div class="label">${label}</div><div class="value ${cls(v)}">${signed(v)}</div></div>`;
  const today = new Date().toLocaleDateString("en-CA");
  const day = !t.session || t.session === today ? "Today" : "Last session, " + when(Date.parse(t.session + "T12:00") / 1000, false);
  $("#totals").innerHTML = tile("Total P&amp;L", t.total, "hero") + tile(day, t.day) + tile("Open positions", t.unrealized) + tile("Locked in", t.realized) + tile("Dividends", t.dividends);
  $("#asof").textContent = S.prices_asof ? "Prices as of " + when(S.prices_asof) : "";
  const missing = [...new Set([...S.unpriced, ...S.day_missing])];
  warn([S.warning && S.warning + ". Showing the last prices I have.",
        missing.length && `No price for ${missing.join(", ")}, so the totals leave ${missing.length > 1 ? "them" : "it"} out.`].filter(Boolean).join(" "));
  const fills = newFills();
  if (fills.length) {
    const ok = document.createElement("button"); ok.className = "link"; ok.textContent = "Dismiss";
    ok.onclick = () => { store("seenOrders", S.orders.filter(o => o.status !== "open").map(o => o.id)); render(true); };
    $("#warning").append(" " + fills.map(describeFill).join(" ") + " ", ok);
  }
  document.title = S.prices_asof ? `${signed(t.total)} · Tradebook` : "Tradebook";
  document.querySelectorAll("[data-tab]").forEach(b => {
    b.setAttribute("aria-selected", b.dataset.tab === tab);
    $("#" + b.dataset.tab).hidden = b.dataset.tab !== tab;
  });
  if (tab === "log") renderLog();
  if (tab === "thesis") renderTheses();
  if (tab === "best") renderBest();
  if (tab === "charts") renderCharts();
  // don't redraw the group editor under someone who is typing or dragging
  if (tab === "allocation" && (force || !(dragging || (document.activeElement.matches("input, select") && $("#allocation").contains(document.activeElement))))) renderAllocation();
}

const DO = { buy: "Buy", sell: "Sell", short: "Short", cover: "Cover" };
const ORDER = { filled: "✓ Filled", cancelled: "Cancelled", expired: "Expired", problem: "✕ Not logged" };
let pastOrders = false;
function ordersHtml() {
  const open = S.orders.filter(o => o.status === "open"), past = S.orders.filter(o => o.status !== "open").sort((a, b) => b.ended - a.ended);
  const what = o => `<td><b>${esc(o.ticker)}</b></td><td>${DO[o.side]} ${qty(o.qty)}${o.note ? `<br><span class="note">${esc(o.note)}</span>` : ""}</td><td class="n">${price(o.price)}</td>`;
  const until = o => o.tif === "gtc" ? "Until cancelled" : o.session ? when(Date.parse(o.session + "T12:00") / 1000, false) + " only" : "Next trading day";
  const table = (heads, rows) => `<div class="scroll"><table><thead><tr>${heads.map(h => `<th class="${["Limit", "Price now", "To go", "Fill price"].includes(h) ? "n" : ""}">${h}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
  return (open.length ? `<h2 class="heading">Limit orders</h2>` + table(["Stock", "Order", "Limit", "Price now", "To go", "Good for", "Placed", ""], open.map(o =>
      `<tr>${what(o)}<td class="n">${price(o.last)}</td><td class="n">${o.last ? pct((o.price / o.last - 1) * 100) : "–"}</td><td>${until(o)}</td><td class="nowrap">${when(o.placed)}</td>
      <td class="n"><button class="link" data-focus="o${o.id}" data-cancel="${o.id}">Cancel</button></td></tr>`)) : "") +
    (past.length ? `<details id="pastorders" ${pastOrders ? "open" : ""}><summary>${past.length} past limit order${past.length > 1 ? "s" : ""}</summary>` +
      table(["Stock", "Order", "Limit", "Fill price", "Result", "When"], past.map(o =>
        `<tr>${what(o)}<td class="n">${price(o.fill_price)}</td><td>${ORDER[o.status]}${o.reason ? `<br><span class="muted">Price hit, but ${esc(o.reason)}</span>` : ""}</td><td class="nowrap">${when(o.ended)}</td></tr>`)) + `</details>` : "");
}
// fills stay announced until dismissed, so ones that happened while the app was closed aren't missed
const newFills = () => { const seen = store("seenOrders") || []; return S.orders.filter(o => ["filled", "problem"].includes(o.status) && !seen.includes(o.id)); };
const describeFill = o => o.status === "filled" ? `Limit order filled: ${SIDE[o.side].toLowerCase()} ${qty(o.qty)} ${o.ticker} at ${price(o.fill_price)}, ${when(o.ended)}.`
  : `Your ${o.ticker} limit order hit its price but wasn't logged: ${o.reason}.`;

function renderLog() {
  if (!S.positions.length) { $("#log").innerHTML = ordersHtml() + `<p class="empty">Your trades will show up here. Enter your first one above.</p>`; return; }
  if (!opened) opened = new Set(S.positions.filter(p => !p.closed).map(p => p.id));
  const focus = document.activeElement?.dataset?.focus;
  const row = p => {
    const isOpen = opened.has(p.id), adds = p.legs.filter(l => l.kind !== "close" && l.kind !== "open");
    const good = adds.filter(l => l.verdict === "good").length;
    return `<tr class="pos" data-pos="${p.id}">
      <td><button class="expand" data-focus="p${p.id}" aria-expanded="${isOpen}">${esc(p.ticker)}</button>${p.dir < 0 ? " <span class=muted>short</span>" : ""}</td>
      ${p.closed ? `<td>${when(p.opened, false)} – ${when(p.closed, false)}</td>`
        : `<td class="n">${qty(p.qty)}</td><td class="n">${price(p.avg)}</td><td class="n">${price(p.last)}</td>`}
      <td class="n">${pnl(p.gains)}${!p.closed && Math.abs(p.realized) > 0.004 ? `<br><span class="muted">${signed(p.realized)} locked in</span>` : ""}</td><td class="n">${pnl(p.dividends)}</td>
      <td class="n"><b>${pnl(p.total)}</b></td><td class="n ${cls(p.pct)}">${pct(p.pct)}</td>
      <td class="n">${adds.length ? `${good} of ${adds.length} good` : "–"}</td></tr>` + (isOpen ? legs(p) : "");
  };
  const table = (title, list, heads) => list.length ? `<h2 class="heading">${title}</h2><div class="scroll"><table><thead><tr>${heads.map((h, i) =>
    `<th class="${i && h !== "Dates" ? "n" : ""}">${h}</th>`).join("")}</tr></thead><tbody>${list.map(row).join("")}</tbody></table></div>` : "";
  $("#log").innerHTML = ordersHtml() +
    table("Open", S.positions.filter(p => !p.closed), ["Stock", "Shares", "Avg cost", "Price", "Cap gains", "Dividends", "Total P&amp;L", "Return", "Adds and trims"]) +
    table("Closed", S.positions.filter(p => p.closed), ["Stock", "Dates", "Cap gains", "Dividends", "Total P&amp;L", "Return", "Adds and trims"]);
  if (focus) document.querySelector(`[data-focus="${focus}"]`)?.focus({ preventScroll: true });
}
// a thesis belongs to the position that was open, or most recently opened, when it was written
const thesesFor = p => {
  const mine = S.positions.filter(q => q.ticker === p.ticker).sort((a, b) => a.opened - b.opened), i = mine.indexOf(p);
  return S.theses.filter(t => t.ticker === p.ticker && (i === 0 || t.ts >= p.opened) && (!mine[i + 1] || t.ts < mine[i + 1].opened));
};
// when this purchase's gains become long-term, given the account the stock is in
const taxCell = (l, p) => {
  if (!l.left) return "";
  const account = S.accounts.find(a => a.id === S.account_members[p.ticker]);
  if (account && !account.taxable) return `<span class="muted" title="In ${esc(account.name)}, so capital gains tax doesn't apply">Retirement</span>`;
  if (p.dir < 0) return `<span class="muted" title="Gains on shorts are generally short-term">Short-term</span>`;
  return l.long_term ? `<b title="Since ${new Date(l.long_term_from * 1000).toLocaleDateString()}">✓ Long-term</b>` : when(l.long_term_from, false);
};
const thesisRow = t => `<tr><td>${S.theses.find(o => o.ticker === t.ticker) === t ? "Thesis" : "Thesis edited"}</td><td class="nowrap">${when(t.ts)}</td>
  <td colspan="6" class="prose">${esc(t.text)}</td><td class="n"><button class="link" data-focus="t${t.id}" data-thesis="${esc(t.ticker)}">Edit</button></td></tr>`;
const legs = p => `<tr class="legs"><td colspan="9"><table><thead><tr><th>Trade</th><th>When</th><th class="n">Shares</th><th class="n">Price</th><th>Long-term from</th><th class="n">Locked in</th><th>Good trade?</th><th>Why</th><th></th></tr></thead><tbody>${
  [...p.legs, ...thesesFor(p)].sort((a, b) => a.ts - b.ts).map(l => !l.kind ? thesisRow(l) : `<tr><td>${KIND[l.kind]}</td><td class="nowrap">${when(l.ts, l.has_time)}</td>
    <td class="n">${"buy cover".includes(l.side) ? "+" : "−"}${qty(l.qty)}</td><td class="n">${price(l.price)}</td><td class="nowrap">${taxCell(l, p)}</td><td class="n">${l.realized == null ? "" : pnl(l.realized)}</td>
    <td>${verdict(l)}</td><td>${esc(l.why)}${l.fee ? ` <span class="muted">(fee ${usd(l.fee)})</span>` : ""}${l.note ? `<br><span class="note">${esc(l.note)}</span>` : ""}</td>
    <td class="n"><button class="link" data-focus="e${l.id}" data-edit="${l.id}">Edit</button><button class="link" data-focus="d${l.id}" data-del="${l.id}">Delete</button></td></tr>`).join("")
}</tbody></table>${p.payouts.length ? `<p class="payouts muted">Dividends by ex-date: ${p.payouts.map(d => `${when(d.ts, false)} ${signed(d.amount)}`).join(" · ")}</p>` : ""}${
  S.theses.some(t => t.ticker === p.ticker) ? "" : `<button class="link payouts" data-focus="n${p.id}" data-thesis="${esc(p.ticker)}">Write a thesis</button>`}</td></tr>`;

// ---------- theses ----------
const drafts = store("drafts") || {};  // unsaved text by ticker, kept if the page reloads
const tkey = () => $("#tticker").value.trim().replace(/^\$/, "").toUpperCase().replace(/^([A-Z]+)\.([AB])$/, "$1-$2");
const versions = t => S.theses.filter(x => x.ticker === t);
let tcurrent = "";
function keepDraft() {
  const text = $("#ttext").value;
  if (text.trim() && text !== versions(tcurrent).at(-1)?.text) drafts[tcurrent] = text; else delete drafts[tcurrent];
  store("drafts", drafts);
}
function pickThesis(typed) {
  const t = tkey(); if (t === tcurrent && typed) return;
  // text written before a stock was chosen moves to the stock
  if (typed && !tcurrent && drafts[""]) { drafts[t] = drafts[""]; delete drafts[""]; store("drafts", drafts); }
  tcurrent = t;
  $("#ttext").value = drafts[t] ?? versions(t).at(-1)?.text ?? "";
  thesisInfo();
}
function thesisInfo() {
  const v = versions(tcurrent);
  $("#tinfo").textContent = [v.length && `Last saved ${when(v.at(-1).ts)}. Saving adds a new version and keeps the old one.`, tcurrent in drafts && "Unsaved changes."].filter(Boolean).join(" ");
}
function editThesis(t) {
  if (tab !== "thesis") { tab = "thesis"; store("tab", tab); render(true); }
  $("#tticker").value = t; $("#tmsg").textContent = ""; pickThesis(); $("#ttext").focus(); $("#thesisform").scrollIntoView({ block: "center" });
}
let thesisShown = null;
function renderTheses() {
  if (!tcurrent && !$("#ttext").value && drafts[""]) $("#ttext").value = drafts[""];
  const held = [...new Set(S.positions.filter(p => !p.closed).map(p => p.ticker))];
  const all = [...new Set([...S.positions.map(p => p.ticker), ...S.theses.map(t => t.ticker)])].sort();
  const sig = JSON.stringify([S.theses, held, all]);
  if (sig === thesisShown) return;  // prices alone don't change this tab
  thesisShown = sig;
  $("#tickers").innerHTML = all.map(t => `<option value="${esc(t)}">`).join("");
  const written = [...new Set(S.theses.map(t => t.ticker).reverse())], none = held.filter(t => !written.includes(t));
  const open = new Set([...document.querySelectorAll("#thesislist details[open]")].map(d => d.dataset.t));
  const del = v => `<button class="link" data-delthesis="${v.id}">Delete</button>`;
  $("#thesislist").innerHTML = (none.length ? `<p class="muted">No thesis yet: ${none.map(t => `<button class="link" data-thesis="${esc(t)}">${esc(t)}</button>`).join("")}</p>` : "") +
    written.map(t => {
      const [now, ...old] = versions(t).reverse();
      return `<article class="chart"><div class="chart-head"><h2>${esc(t)}</h2><span class="muted">${held.includes(t) ? "Held" : "Not held"} · saved ${when(now.ts)}</span>
        <span><button class="link" data-thesis="${esc(t)}">Edit</button>${del(now)}</span></div><p class="prose">${esc(now.text)}</p>` +
        (old.length ? `<details data-t="${esc(t)}" ${open.has(t) ? "open" : ""}><summary>${old.length} earlier version${old.length > 1 ? "s" : ""}</summary>${old.map(v =>
          `<div class="old"><span class="muted">${when(v.ts)}</span> ${del(v)}<p class="prose">${esc(v.text)}</p></div>`).join("")}</details>` : "") + `</article>`;
    }).join("");
  thesisInfo();
}

// ---------- best trades ----------
let allTrades = false;
function renderBest() {
  if (!S.positions.length) { $("#best").innerHTML = `<p class="empty">Your trades will be ranked here once you add some.</p>`; return; }
  const buys = new Map(), stocks = new Map();
  const add = (map, key, start, v) => {
    if (!map.has(key)) map.set(key, { ...start, qty: 0, cost: 0, left: 0, dividends: 0, total: 0 });
    const r = map.get(key);
    r.qty += v.qty; r.cost += v.qty * v.price; r.left += v.left; r.dividends += v.dividends;
    r.total = r.total == null || v.value == null ? null : r.total + v.value;
  };
  for (const p of S.positions) for (const l of p.legs) {
    if (l.kind !== "open" && l.kind !== "add") continue;  // each buy already includes what its shares sold for
    // trades without a time (imported ones) on the same day are pieces of one order
    add(buys, l.has_time ? "t" + l.id : p.id + when(l.ts, false), { ticker: l.ticker, dir: p.dir, ts: l.ts, has_time: l.has_time }, l);
    add(stocks, l.ticker, { ticker: l.ticker }, l);
  }
  const rank = m => [...m.values()].sort((a, b) => (b.total ?? -Infinity) - (a.total ?? -Infinity));
  const money = r => `<td class="n">${pnl(r.total == null ? null : r.total - r.dividends)}</td><td class="n">${pnl(r.dividends)}</td><td class="n"><b>${pnl(r.total)}</b></td>
    <td class="n ${cls(r.total)}">${pct(r.total == null ? null : r.total / r.cost * 100)}</td>`;
  const status = r => r.left < 1e-9 ? "Closed" : r.left < r.qty - 1e-9 ? "Partly closed" : "Held";
  const table = (heads, rows) => `<div class="scroll"><table><thead><tr>${heads.map(h =>
    `<th class="${/^(Stock|When|Status)$/.test(h) ? "" : "n"}">${h}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>`;
  const ranked = rank(buys), shown = allTrades ? ranked : ranked.slice(0, 10), focused = document.activeElement?.id === "alltrades";
  const short = r => r.dir < 0 ? " <span class=muted>short</span>" : "";
  $("#best").innerHTML = `<h2 class="heading">By trade</h2>` +
    table(["#", "Stock", "When", "Shares", "Price", "Cap gains", "Dividends", "Total P&amp;L", "Return", "Status"], shown.map((r, i) =>
      `<tr><td class="n">${i + 1}</td><td><b>${esc(r.ticker)}</b>${short(r)}</td><td class="nowrap">${when(r.ts, r.has_time)}</td><td class="n">${qty(r.qty)}</td><td class="n">${price(r.cost / r.qty)}</td>${money(r)}<td class="nowrap">${status(r)}</td></tr>`).join("")) +
    (ranked.length > 10 ? `<button id="alltrades" class="link">${allTrades ? "Show top 10" : `Show all ${ranked.length}`}</button>` : "") +
    `<p class="muted">Each row is one buy (or short) and what those shares have made. Same-day buys without a time count as one trade.</p>
    <h2 class="heading">By stock</h2>` +
    table(["#", "Stock", "Cap gains", "Dividends", "Total P&amp;L", "Return", "Status"], rank(stocks).map((r, i) =>
      `<tr><td class="n">${i + 1}</td><td><b>${esc(r.ticker)}</b></td>${money(r)}<td class="nowrap">${status(r)}</td></tr>`).join(""));
  const more = $("#alltrades");
  if (more) { more.onclick = () => { allTrades = !allTrades; renderBest(); }; if (focused) more.focus({ preventScroll: true }); }
}

// ---------- stock charts ----------
const RANGES = { auto: "My trades", "1d": "1D", "5d": "5D", "1mo": "1M", "6mo": "6M", "1y": "1Y", "5y": "5Y" };
function renderCharts() {
  $("#ranges").innerHTML = Object.entries(RANGES).map(([k, v]) => `<button data-range="${k}" aria-pressed="${k === range}">${v}</button>`).join("");
  const all = [...new Set(S.positions.map(p => p.ticker))];
  const open = S.positions.filter(p => !p.closed).map(p => p.ticker);
  const list = $("#closed").checked ? all : open;
  const grid = $("#chartgrid");
  if (!list.length) { grid.innerHTML = `<p class="empty">Charts appear here for each stock you own.</p>`; return; }
  if ([...grid.children].map(c => c.dataset.ticker).join() !== list.join())
    grid.innerHTML = list.map(t => `<article class="chart" data-ticker="${esc(t)}"><div class="chart-head"></div><div class="plot"><p class="empty">Loading…</p></div></article>`).join("");
  for (const el of grid.children) loadChart(el);
}
async function loadChart(el) {
  const t = el.dataset.ticker, key = t + " " + range, asked = range;
  if (chartData[key]) drawChart(el, chartData[key]);
  if (chartData[key] && Date.now() - chartData[key].at < 60000) return;
  try {
    const d = await api("GET", `/api/chart?ticker=${encodeURIComponent(t)}&range=${range}`);
    chartData[key] = { ...d, at: Date.now() };
    if (asked === range && el.isConnected) drawChart(el, chartData[key]);
  } catch (e) { if (asked === range && !chartData[key]) el.querySelector(".plot").innerHTML = `<p class="empty">${esc(e.message)}</p>`; }
}
function ticks(lo, hi, n) {
  const raw = (hi - lo) / n, mag = 10 ** Math.floor(Math.log10(raw)), step = [1, 2, 5, 10].find(m => m * mag >= raw) * mag;
  const out = []; for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-6; v += step) out.push(v);
  return { out, digits: Math.max(0, Math.min(4, -Math.floor(Math.log10(step) + 1e-9))) };
}
function drawChart(el, data) {
  const t = data.ticker, ps = S.positions.filter(p => p.ticker === t);
  const cur = ps.find(p => !p.closed), trades = ps.flatMap(p => p.legs).sort((a, b) => a.ts - b.ts);
  const pts = data.points.slice(), plot = el.querySelector(".plot");
  if (cur?.last != null && pts.length) pts[pts.length - 1] = [pts.at(-1)[0], cur.last];
  // each trade sits on the last price bar that started before it
  const at = ts => { let lo = 0, hi = pts.length - 1; while (lo < hi) { const m = (lo + hi + 1) >> 1; pts[m][0] <= ts ? lo = m : hi = m - 1; } return lo; };
  const sod = pts.length ? new Date(pts[0][0] * 1000).setHours(0, 0, 0, 0) / 1000 : 0;
  const shown = trades.filter(l => l.ts >= sod), hidden = trades.length - shown.length;
  const avgOf = ls => { const q = ls.reduce((s, l) => s + l.qty, 0); return q ? ls.reduce((s, l) => s + l.qty * l.price, 0) / q : null; };
  const buys = avgOf(shown.filter(l => "buy cover".includes(l.side))), sells = avgOf(shown.filter(l => "sell short".includes(l.side)));
  el.querySelector(".chart-head").innerHTML = `<h2>${esc(t)}</h2>` + (cur ? `<span>${price(cur.last)}</span><span>${pnl(cur.total)}</span>` : `<span class="muted">No longer held</span>`) +
    `<span class="muted">${[buys && "Avg buy " + price(buys), sells && "Avg sell " + price(sells),
      hidden && `${hidden} earlier trade${hidden > 1 ? "s" : ""} not shown at this range`].filter(Boolean).join(" · ")}</span>`;
  if (pts.length < 2) { plot.innerHTML = `<p class="empty">Yahoo has no price history for this range.</p>`; return; }

  const W = plot.clientWidth, H = 250, L = 8, R = 84, T = 12, B = 24;
  const vals = pts.map(p => p[1]).concat(shown.map(l => l.price));
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const span = hi - lo || hi * .02, avg = cur?.avg;
  const showAvg = avg != null && avg > lo - span && avg < hi + span;
  if (showAvg) { lo = Math.min(lo, avg); hi = Math.max(hi, avg); }
  const pad = (hi - lo || hi * .02) * .07; lo -= pad; hi += pad;
  const x = i => L + i / (pts.length - 1) * (W - L - R), y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  const yt = ticks(lo, hi, 4);
  let svg = yt.out.map(v => `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/>` +
    (showAvg && Math.abs(y(v) - y(avg)) < 14 ? "" : `<text x="${W - R + 8}" y="${y(v) + 4}">${v.toLocaleString("en-US", { minimumFractionDigits: yt.digits, maximumFractionDigits: yt.digits })}</text>`)).join("");
  const spanDays = (pts.at(-1)[0] - pts[0][0]) / 86400, n = Math.max(2, Math.min(6, Math.floor(W / 130)));
  const xf = ts => new Date(ts * 1000).toLocaleString("en-US", spanDays < 1.2 ? { hour: "numeric", minute: "2-digit" } : spanDays < 400 ? { month: "short", day: "numeric" } : { month: "short", year: "numeric" });
  let last = "";
  for (let k = 0; k < n; k++) {
    const i = Math.round((k + .5) / n * (pts.length - 1)), s = xf(pts[i][0]);
    if (s !== last) svg += `<text x="${x(i)}" y="${H - 5}" text-anchor="middle">${s}</text>`;
    last = s;
  }
  svg += `<path class="price" d="M${pts.map((p, i) => x(i).toFixed(1) + "," + y(p[1]).toFixed(1)).join("L")}"/>`;
  if (showAvg) svg += `<line class="avg" x1="${L}" x2="${W - R}" y1="${y(avg)}" y2="${y(avg)}"/><text x="${W - R + 8}" y="${y(avg) + 4}">Avg ${avg.toFixed(avg < 1000 ? 2 : 0)}</text>`;
  svg += `<line class="cross" y1="${T}" y2="${H - B}" visibility="hidden"/>`;
  const dots = shown.map(l => ({ l, cx: x(at(l.ts)), cy: y(l.price) }));
  svg += dots.map(d => `<circle class="trade ${"buy cover".includes(d.l.side) ? "buy" : "sell"}" cx="${d.cx}" cy="${d.cy}" r="7"/>`).join("");
  plot.innerHTML = `<svg width="${W}" height="${H}" role="img" aria-label="${esc(t)} price with ${shown.length} of your trades marked. The Log tab lists them.">${svg}</svg>`;

  const node = plot.firstChild, cross = node.querySelector(".cross");
  node.onpointermove = e => {
    const box = node.getBoundingClientRect(), mx = e.clientX - box.left, my = e.clientY - box.top;
    const near = dots.map(d => ({ d, r: Math.hypot(d.cx - mx, d.cy - my) })).sort((a, b) => a.r - b.r)[0];
    let cx, text;
    if (near && near.r < 18) {
      const l = near.d.l; cx = near.d.cx;
      text = `${SIDE[l.side]} ${qty(l.qty)} at ${price(l.price)}\n${when(l.ts, l.has_time)}${l.has_time ? "" : " (no time entered)"}\n${VERDICT[l.verdict]}: ${l.why}${l.note ? "\n" + l.note : ""}`;
    } else {
      const i = Math.max(0, Math.min(pts.length - 1, Math.round((mx - L) / (W - L - R) * (pts.length - 1))));
      cx = x(i); text = `${price(pts[i][1])}\n${when(pts[i][0], spanDays < 40)}`;
    }
    cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible");
    tip(e, text);
  };
  node.onpointerleave = () => { cross.setAttribute("visibility", "hidden"); $("#tip").hidden = true; };
}
function tip(e, text) {
  const el = $("#tip"); el.textContent = text; el.hidden = false;
  el.style.left = Math.max(8, Math.min(e.clientX + 14, innerWidth - el.offsetWidth - 8)) + "px";
  el.style.top = (e.clientY + 18 + el.offsetHeight > innerHeight ? e.clientY - el.offsetHeight - 12 : e.clientY + 18) + "px";
}

// ---------- allocation ----------
// The same editor sorts stocks into the user's own groups or into accounts.
let sortBy = store("sortBy") || "groups";
const SORT = {
  groups: { label: "My groups", none: "Ungrouped", one: "group", add: "New group", members: "/api/members" },
  accounts: { label: "Accounts", none: "No account set", one: "account", add: "New account", members: "/api/account-members" },
};
function renderAllocation() {
  const sort = SORT[sortBy], list = S[sortBy], inGroup = sortBy === "groups" ? S.members : S.account_members;
  const held = S.positions.filter(p => !p.closed), root = $("#allocation");
  const sum = a => a.reduce((s, p) => s + (p.value || 0), 0);
  const total = sum(held), share = v => total ? v / total * 100 : 0;
  const groups = list.map(g => ({ ...g, fill: g.color == null ? "var(--none)" : `var(--c${g.color})`, items: held.filter(p => inGroup[p.ticker] === g.id) }));
  const loose = held.filter(p => !(p.ticker in inGroup));
  if (loose.length || !groups.length) groups.push({ id: null, name: sort.none, fill: "var(--none)", items: loose });
  groups.forEach(g => { g.items.sort((a, b) => (b.value || 0) - (a.value || 0)); g.value = sum(g.items); });

  // donut
  const C = 150, R = 140, r = 92; let a = -Math.PI / 2;
  const pt = (rad, ang) => `${(C + rad * Math.cos(ang)).toFixed(2)},${(C + rad * Math.sin(ang)).toFixed(2)}`;
  const slices = groups.map((g, i) => {
    if (!g.value) return "";
    const b = a + Math.min(g.value / total, .99999) * 2 * Math.PI, big = b - a > Math.PI ? 1 : 0;
    const d = `M${pt(R, a)}A${R},${R} 0 ${big} 1 ${pt(R, b)}L${pt(r, b)}A${r},${r} 0 ${big} 0 ${pt(r, a)}Z`;
    a = b; return `<path d="${d}" style="fill:${g.fill}" data-slice="${i}"/>`;
  }).join("");
  const options = id => list.map(g => `<option value="${g.id}" ${g.id === id ? "selected" : ""}>${esc(g.name)}</option>`).join("");
  const top = Math.max(1, ...held.map(p => share(p.value || 0)));
  const label = groups.filter(g => g.value).map(g => `${g.name} ${share(g.value).toFixed(1)}%`).join(", ");
  root.innerHTML = `<div class="bar"><div class="seg" role="group" aria-label="Sort stocks by">${Object.entries(SORT).map(([k, v]) =>
    `<button data-sort="${k}" aria-pressed="${k === sortBy}">${v.label}</button>`).join("")}</div>
    ${sortBy === "accounts" ? `<span class="muted">Sets “Long-term from” in the Log. Stocks with no account are treated as taxable.</span>` : ""}</div>
  <div class="alloc">
    <div class="donut">${total ? `<svg width="300" height="300" role="img" aria-label="Allocation: ${esc(label)}">${slices}
      <text x="150" y="150" class="mid" text-anchor="middle">${usd(total, 0)}</text><text x="150" y="170" text-anchor="middle">invested</text></svg>` : `<p class="empty">No open positions with a price yet.</p>`}
      ${held.some(p => p.dir < 0) ? `<p class="muted">Shorts count at their full market value.</p>` : ""}</div>
    <div>${groups.map(g => `<div class="group" data-group="${g.id ?? ""}">
      <div class="group-head"><i class="swatch" style="background:${g.fill}"></i>
        ${g.id == null ? `<span class="name">${sort.none}</span>` : `<input value="${esc(g.name)}" aria-label="Name" maxlength="40" data-rename="${g.id}">`}
        ${sortBy === "accounts" && g.id != null ? `<select aria-label="Tax type for ${esc(g.name)}" data-tax="${g.id}"><option value="1">Taxable</option><option value="" ${g.taxable ? "" : "selected"}>Retirement</option></select>` : ""}
        <b class="n">${share(g.value).toFixed(1)}%</b><span class="n">${usd(g.value, 0)}</span>
        ${g.id == null ? "" : `<button class="link" data-delgroup="${g.id}">Delete</button>`}</div>
      ${g.items.map(p => `<div class="member" draggable="true" data-ticker="${esc(p.ticker)}">
        <span>${esc(p.ticker)}${p.dir < 0 ? " <span class=muted>short</span>" : ""}</span>
        <span class="track"><i style="width:${share(p.value || 0) / top * 100}%;background:${g.fill}"></i></span>
        <span class="n">${p.value == null ? "–" : share(p.value).toFixed(1) + "%"}</span><span class="n">${p.value == null ? "no price" : usd(p.value, 0)}</span>
        <select aria-label="Move ${esc(p.ticker)}" data-move="${esc(p.ticker)}"><option value="">${sort.none}</option>${options(g.id)}<option value="new">${sort.add}…</option></select></div>`).join("")
        || `<p class="muted" style="margin:4px 0 2px 28px">${g.id == null ? "Nothing here" : "Drag a stock here"}</p>`}
    </div>`).join("")}
    <form id="newgroup"><input name="name" placeholder="${sort.add} name${sortBy === "accounts" ? ", such as Roth IRA (use a nickname, not a number)" : ""}" aria-label="${sort.add} name" required maxlength="40"><button>Add ${sort.one}</button></form>
    <p class="muted">Drag stocks between ${sort.one}s, or use the menu beside each one.</p><p class="error" id="grouperr" role="alert"></p></div></div>`;
  root.querySelectorAll("[data-slice]").forEach(el => {
    const g = groups[el.dataset.slice];
    el.onpointermove = e => tip(e, `${g.name}: ${share(g.value).toFixed(1)}%, ${usd(g.value, 0)}\n` + g.items.filter(p => p.value).map(p => `${p.ticker} ${share(p.value).toFixed(1)}%`).join("\n"));
    el.onpointerleave = () => $("#tip").hidden = true;
  });
}
const groupChange = (...a) => change(...a).catch(e => { renderAllocation(); $("#grouperr").textContent = e.message; });

// ---------- events ----------
$("#refresh").onclick = refresh;
document.querySelectorAll("[data-tab]").forEach(b => b.onclick = () => { tab = b.dataset.tab; store("tab", tab); $("#tip").hidden = true; if (S) render(true); });

const text = $("#text");
const grow = () => { text.style.height = "auto"; text.style.height = text.scrollHeight + 2 + "px"; };
text.oninput = grow;
text.onkeydown = e => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#entry").requestSubmit(); } };
$("#entry").onsubmit = async e => {
  e.preventDefault();
  const msg = $("#msg"), button = $("#entry button"); if (button.disabled) return;
  button.disabled = true; msg.className = ""; msg.textContent = "Adding…";
  try {
    const d = await api("POST", "/api/trades", { text: text.value });
    S = d;
    if (opened) d.added.filter(a => a.id).forEach(a => { const p = S.positions.find(p => p.legs.some(l => l.id === a.id)); if (p) opened.add(p.id); });
    render(true);
    text.value = ""; grow();
    msg.textContent = d.added.map(a => a.order ? `Limit order placed: ${DO[a.side].toLowerCase()} ${qty(a.qty)} ${a.ticker} at ${price(a.price)}, ${a.order === "gtc" ? "good til cancelled" : "good for one trading day"}` : `${SIDE[a.side]} ${qty(a.qty)} ${a.ticker} at ${price(a.price)}, ${when(a.ts, a.has_time)}`).concat(d.notes).join("\n");
    refresh();
  } catch (err) { msg.className = "error"; msg.textContent = err.message; }
  button.disabled = false; text.focus();
};

$("#log").addEventListener("toggle", e => { if (e.target.id === "pastorders") pastOrders = e.target.open; }, true);
$("#log").onclick = async e => {
  const { edit, del, thesis, cancel } = e.target.dataset;
  if (cancel) {
    const o = S.orders.find(o => o.id == cancel);
    if (confirm(`Cancel “${DO[o.side]} ${qty(o.qty)} ${o.ticker} at ${price(o.price)}”?`)) change("DELETE", "/api/orders/" + cancel).catch(err => alert(err.message));
    return;
  }
  if (thesis) return editThesis(thesis);
  const find = id => S.positions.flatMap(p => p.legs).find(l => l.id == id);
  if (edit) return openEdit(find(edit));
  if (del) {
    const l = find(del);
    if (confirm(`Delete “${SIDE[l.side]} ${qty(l.qty)} ${l.ticker} at ${price(l.price)}”?`)) change("DELETE", "/api/trades/" + del).catch(err => alert(err.message));
    return;
  }
  const row = e.target.closest("tr.pos"); if (!row) return;
  const id = +row.dataset.pos; opened.has(id) ? opened.delete(id) : opened.add(id); renderLog();
};
function openEdit(l) {
  const dlg = $("#edit"), f = dlg.querySelector("form");
  const d = new Date(l.ts * 1000), local = new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  for (const k of ["side", "ticker", "qty", "price", "fee", "note"]) f.elements[k].value = l[k];
  f.elements.ts.value = local; f.querySelector(".error").textContent = "";
  f.querySelector("[data-act=cancel]").onclick = () => dlg.close();
  f.onsubmit = async e => {
    e.preventDefault();
    const b = Object.fromEntries(new FormData(f));
    b.ts = b.ts === local ? l.ts : new Date(b.ts).getTime() / 1000;
    try { await change("PUT", "/api/trades/" + l.id, b); dlg.close(); refresh(); } catch (err) { f.querySelector(".error").textContent = err.message; }
  };
  dlg.showModal();
}

$("#tticker").oninput = () => pickThesis(true);
$("#ttext").oninput = () => { keepDraft(); thesisInfo(); $("#tmsg").textContent = ""; };
$("#thesisform").onsubmit = async e => {
  e.preventDefault();
  const msg = $("#tmsg"), button = $("#thesisform button"), t = tkey(), text = $("#ttext").value; if (button.disabled) return;
  button.disabled = true; msg.className = "";
  try {
    const d = await api("POST", "/api/theses", { ticker: t, text });
    if (drafts[t] === text) { delete drafts[t]; store("drafts", drafts); }
    S = d; render(true); thesisInfo();
    msg.textContent = d.saved ? `Saved your ${d.saved} thesis.` : "Nothing changed since the last version.";
  } catch (err) { msg.className = "error"; msg.textContent = err.message; }
  button.disabled = false;
};
$("#thesislist").onclick = e => {
  const { thesis, delthesis } = e.target.dataset;
  if (thesis) editThesis(thesis);
  if (delthesis && confirm("Delete this version of your thesis? It also disappears from the log."))
    change("DELETE", "/api/theses/" + delthesis).then(() => { if (!(tcurrent in drafts)) pickThesis(); }).catch(err => alert(err.message));
};

$("#charts").onclick = e => { const r = e.target.dataset.range; if (r) { range = r; store("range", r); renderCharts(); } };
$("#closed").onchange = renderCharts;
let resizing; addEventListener("resize", () => { clearTimeout(resizing); resizing = setTimeout(() => S && tab === "charts" && renderCharts(), 150); });

const alloc = $("#allocation");
alloc.onsubmit = e => { e.preventDefault(); groupChange("POST", "/api/" + sortBy, { name: e.target.elements.name.value }); };
alloc.onkeydown = e => { if (e.key === "Enter" && e.target.dataset.rename) e.target.blur(); };
alloc.onchange = e => {
  const { rename, move, tax } = e.target.dataset, v = e.target.value;
  if (rename) groupChange("PUT", `/api/${sortBy}/${rename}`, { name: v });
  if (tax) groupChange("PUT", "/api/accounts/" + tax, { taxable: !!v });
  if (move && v === "new") {
    const name = prompt(`Name for the new ${SORT[sortBy].one}`);
    name ? groupChange("POST", "/api/" + sortBy, { name, ticker: move }) : renderAllocation();
  } else if (move) groupChange("PUT", SORT[sortBy].members, { ticker: move, group_id: v ? +v : null });
};
alloc.onclick = e => {
  const { delgroup: id, sort } = e.target.dataset;
  if (sort) { sortBy = sort; store("sortBy", sort); renderAllocation(); alloc.querySelector(`[data-sort=${sort}]`).focus({ preventScroll: true }); }
  if (id && confirm(`Delete this ${SORT[sortBy].one}? Its stocks move to “${SORT[sortBy].none}”.`)) groupChange("DELETE", `/api/${sortBy}/${id}`);
};
alloc.ondragstart = e => { dragging = e.target.dataset?.ticker || null; if (dragging) e.dataTransfer.setData("text/plain", dragging); };
alloc.ondragend = () => { dragging = null; alloc.querySelectorAll(".over").forEach(x => x.classList.remove("over")); };
alloc.ondragover = e => {
  const g = dragging && e.target.closest(".group"); alloc.querySelectorAll(".over").forEach(x => x !== g && x.classList.remove("over"));
  if (g) { e.preventDefault(); g.classList.add("over"); }
};
alloc.ondrop = e => {
  const g = e.target.closest(".group"); if (!g || !dragging) return;
  e.preventDefault(); const ticker = dragging; dragging = null;
  groupChange("PUT", SORT[sortBy].members, { ticker, group_id: g.dataset.group ? +g.dataset.group : null });
};

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
