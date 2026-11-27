"use strict";
/* Rewind workspace: sidebar views, document grid + preview, copilot chat, and the
   rewind timeline (the dock along the bottom, the Version History view in Rewind History). */

const $ = (id) => document.getElementById(id);
const log = $("log"), strip = $("timeline"), app = $("app");
const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
const phone = () => matchMedia("(max-width: 860px)").matches;
const floating = () => matchMedia("(max-width: 1180px)").matches;

const TITLES = { overview: "Overview", docs: "My Documents", receipts: "Receipts", history: "Rewind History", trash: "Trash", settings: "Settings", about: "About Rewind" };
const TIME_CHIPS = new Set(["Go back to before you deleted the receipts", "Undo", "Redo"]);
const CAT_COLORS = { Bills: "#e0883a", Contracts: "#3d7be0", Letters: "#2aa198", Receipts: "#3aa55d", Drafts: "#8b5cf6", Insurance: "#d94f8a", Medical: "#d94f8a", Tax: "#c9a227" };
const PALETTE = ["#e0883a", "#3d7be0", "#2aa198", "#3aa55d", "#8b5cf6", "#d94f8a", "#c9a227", "#6b7cff"];

const S = {
  view: "overview",
  docs: null,        // rows from /documents (null until loaded)
  inbox: [],         // file names waiting in inbox/
  tl: { current: 0, points: [] },
  act: null,         // /activity
  trash: null,       // /trash items
  filter: "all",     // folder chip in My Documents
  rfilter: "all",    // merchant chip in Receipts
  layout: "grid",
  reading: new Set(),
  fresh: new Set(),
  known: null,       // document paths seen on the last refresh
  running: false,
  hsel: null,        // selected history entry (key), shown in the detail pane
  pv: null,          // { path, id, doc, row, version }
  sel: new Set(),    // selected document paths (multi-select on cards)
  sq: { q: "", category: "", min: "", max: "", from: "", to: "" },  // search panel
  results: null,     // /search rows while a search is active
  dups: [],          // /duplicates groups
  ov: null,          // /overview
  revertedIds: new Set(),
  uploads: new Map(),  // upload batches in flight -> their file names (shown as "uploading")
  answer: null,      // the search Answer card: {loading} | {reply, sources, kind}
  answerQ: null,     // the question that answer is for
  branches: [],      // /branches
};
const pendingNames = () => [...S.uploads.values()].flat();

let boot = null;     // server boot id; a new one means the Sprite restarted
let jobPoll = null;
let resetting = false;

/* ---------- small helpers ---------- */
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
function icon(id, cls) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("aria-hidden", "true");
  if (cls) s.setAttribute("class", cls);
  const u = document.createElementNS("http://www.w3.org/2000/svg", "use");
  u.setAttribute("href", "#" + id);
  s.appendChild(u);
  return s;
}
function btn(label, cls, onclick, ico) {
  const b = el("button", "btn " + (cls || ""));
  b.type = "button";
  if (ico) b.appendChild(icon(ico));
  b.appendChild(document.createTextNode(label));
  if (onclick) b.onclick = onclick;
  return b;
}
const plural = (n, w) => n + " " + w + (n === 1 ? "" : "s");
const store = {
  get(k) { try { return JSON.parse(sessionStorage.getItem(k)); } catch (e) { return null; } },
  set(k, v) { try { sessionStorage.setItem(k, JSON.stringify(v)); } catch (e) {} },
  del(k) { try { sessionStorage.removeItem(k); } catch (e) {} },
};
const prefs = {
  get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
  del(k) { try { localStorage.removeItem(k); } catch (e) {} },
};
const enc = encodeURIComponent;
const extOf = (p) => { const m = /\.([a-z0-9]+)$/i.exec(p || ""); return m ? m[1].toLowerCase() : ""; };
const baseName = (p) => (p || "").split("/").pop();
const isImage = (p) => ["png", "jpg", "jpeg", "webp"].includes(extOf(p));
const inlineOk = (p) => ["pdf", "png", "jpg", "jpeg", "webp", "md", "txt"].includes(extOf(p));
const previewUrl = (p) => "/preview?path=" + enc(p);
const blobUrl = (sha, p) => "/blob/" + enc(sha) + "?ext=" + enc(extOf(p));
const downloadUrl = (p) => "/download?path=" + enc(p);

class Locked extends Error {}
// 401: either the passcode gate (go to /login) or a missing workspace cookie (reload to get one).
function unauthorised(data) {
  if (data && /session is missing/i.test(data.reply || "")) {
    if (!store.get("rw_reloaded")) { store.set("rw_reloaded", 1); location.reload(); }  // once per browser session
    else notice("Rewind needs cookies to keep your private workspace.", true);
    return;
  }
  location.href = "/login";
}
// POSTs that start an operation: the copilot's activity card follows them (/status.activity).
// (Not: account, search, proposals and comparisons that change nothing, and travel, which
// shows its own steps on the rewind overlay.)
const QUIET_POSTS = /^\/(account\/|login|branch\/|search|compare|trash-proposal|edit|travel|reset-demo)/;
async function api(path, opts) {
  if (opts && opts.method === "POST" && !QUIET_POSTS.test(path)) expectActivity();
  const r = await fetch(path, Object.assign({ cache: "no-store" }, opts || {}));
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (r.status === 401 && path !== "/account/login") { unauthorised(data); throw new Locked(); }  // login 401 = wrong password
  return { ok: r.ok, status: r.status, data };
}
const post = (path, body) => api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
async function health() {
  try {
    const r = await fetch("/health", { cache: "no-store" });
    return r.ok ? (await r.json()).boot || null : null;
  } catch (e) { return null; }  // expected while the Sprite restarts
}
async function recordBoot() { const b = await health(); if (b) boot = b; }

/* ---------- dates, money, names ---------- */
function ts(iso) {
  const t = Date.parse(String(iso || "").replace(/(\.\d{3})\d+/, "$1"));
  return isNaN(t) ? 0 : t;
}
function hm(iso) {
  const t = ts(iso);
  return t ? new Date(t).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
}
function when(iso) {
  const t = ts(iso);
  if (!t) return "";
  const d = new Date(t);
  return d.toDateString() === new Date().toDateString() ? hm(iso) : d.toLocaleDateString([], { day: "numeric", month: "short" }) + ", " + hm(iso);
}
function dayLabel(t) {
  const d = new Date(t), now = new Date();
  const y = new Date(now); y.setDate(now.getDate() - 1);
  if (d.toDateString() === now.toDateString()) return "Today";
  if (d.toDateString() === y.toDateString()) return "Yesterday";
  return d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" });
}
function localDate(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s || "");
  return m ? new Date(+m[1], +m[2] - 1, +m[3]) : null;
}
function niceDate(s) {
  const d = localDate(s);
  return d ? d.toLocaleDateString([], { day: "numeric", month: "short", year: "numeric" }) : (s || "");
}
function dueInfo(s) {
  const d = localDate(s);
  if (!d) return null;
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const days = Math.round((d - today) / 86400000);
  if (days < 0) return { cls: "late", text: "Overdue " + plural(-days, "day"), days };
  if (days === 0) return { cls: "late", text: "Due today", days };
  if (days <= 14) return { cls: "soon", text: days === 1 ? "Due tomorrow" : "Due in " + days + " days", days };
  return { cls: "", text: "Due " + d.toLocaleDateString([], { day: "numeric", month: "short" }), days };
}
function money(r) {
  if (typeof r.amount_value === "number") {
    try {
      if (r.currency) return new Intl.NumberFormat(undefined, { style: "currency", currency: r.currency }).format(r.amount_value);
    } catch (e) {}
    return r.amount_value.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + (r.currency ? " " + r.currency : "");
  }
  return r.amount || "";
}
function catColor(c) {
  if (!c) return "var(--faint)";
  if (CAT_COLORS[c]) return CAT_COLORS[c];
  let h = 0;
  for (const ch of c) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return PALETTE[h % PALETTE.length];
}
const folderOf = (p) => { const parts = (p || "").split("/"); return parts.length >= 3 ? parts[1] : null; };
// "2026-11-21_northgrid-electric_electricity-bill.pdf" -> readable bits, for rows with no record.
function pretty(name) {
  const cap = (s) => s.replace(/-/g, " ").replace(/^\w/, c => c.toUpperCase());
  const m = name.match(/^(\d{4}-\d{2}-\d{2}|undated)_([^_/]+)_([^/]+?)(?:-\d+)?\.(\w+)$/);
  if (m) return { main: cap(m[3]), sub: m[2].split("-").map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(" ") };
  const d = name.match(/^(\d{4}-\d{2}-\d{2})_([^/]+?)(?:-\d+)?\.(\w+)$/);
  if (d) return { main: cap(d[2]), sub: "Written " + niceDate(d[1]) };
  return { main: name, sub: "" };
}
function titleOf(r) {
  if (r.id) return r.title || baseName(r.path);
  return pretty(baseName(r.path)).main;
}
function partyOf(r) { return r.id ? (r.party || "") : pretty(baseName(r.path)).sub; }
const isGenerated = (r) => !r.id && /^filed\/[^/]+$/.test(r.path);
const docRows = () => (S.docs || []).filter(r => !isGenerated(r));
const isReceipt = (r) => r.category === "Receipts" || folderOf(r.path) === "Receipts";
function findDoc(path) { return (S.docs || []).find(r => r.path === path) || null; }

/* ---------- notices + dialogs ---------- */
// kind: true or "err" for a problem, "ok" for a success, anything else is plain information
function notice(text, kind) {
  const k = kind === "ok" ? "ok" : kind ? "err" : "info";
  const n = el("div", "notice " + k);
  n.setAttribute("role", k === "err" ? "alert" : "status");
  const ic = el("span", "nico");
  ic.appendChild(icon(k === "ok" ? "i-check" : k === "err" ? "i-warn" : "i-info"));
  n.append(ic, el("span", null, text));
  $("notices").appendChild(n);
  setTimeout(() => n.remove(), 4400);
}
function confirmDialog({ title, body, ok, danger, list }) {
  const d = $("dlg");
  return new Promise(resolve => {
    d.replaceChildren(el("h3", null, title), el("p", null, body));
    if (list && list.length) {
      const l = el("div", "paths");
      list.forEach(p => l.appendChild(el("div", null, p.replace(/^filed\//, ""))));
      d.appendChild(l);
    }
    const row = el("div", "row");
    const done = (v) => { d.close(); resolve(v); };
    const cancel = btn("Cancel", "", () => done(false));
    const go = btn(ok, danger ? "danger" : "primary", () => done(true));
    row.append(cancel, go);
    d.appendChild(row);
    d.onclose = () => resolve(false);
    d.oncancel = () => resolve(false);
    d.showModal();
    cancel.focus();
  });
}

let popClose = null;
function popover(anchor, { text, note, goLabel, onGo, input, max, fields, choices, wide, closeLabel }) {
  const pop = $("pop");
  if (popClose) popClose();
  pop.classList.toggle("wide", !!wide);
  pop.replaceChildren(el("p", null, text));
  if (note) pop.appendChild(el("small", null, note));
  const close = () => { pop.hidden = true; document.removeEventListener("pointerdown", outside, true); document.removeEventListener("keydown", esc); popClose = null; };
  const outside = (e) => { if (!pop.contains(e.target) && !anchor.contains(e.target)) close(); };
  const esc = (e) => { if (e.key === "Escape") { close(); anchor.focus(); } };
  if (choices && choices.length) {
    const c = el("div", "pchoices");
    choices.forEach(ch => {
      const b = el("button", "chip" + (ch.on ? " on" : ""), ch.label);
      b.type = "button";
      b.onclick = () => { close(); ch.onPick(); };
      c.appendChild(b);
    });
    pop.appendChild(c);
  }
  const inputs = [];
  const specs = fields || (input ? [{ name: "_", placeholder: input, max: max || 60 }] : []);
  if (specs.length) {
    const box = el("div", "pfields" + (specs.length > 1 ? " two" : ""));
    specs.forEach(f => {
      const i = el("input");
      i.type = f.type || "text"; i.placeholder = f.placeholder || ""; i.value = f.value || "";
      if (f.max) i.maxLength = f.max;
      if (f.step) i.step = f.step;
      i.setAttribute("aria-label", f.label || f.placeholder || f.name);
      i.dataset.name = f.name;
      if (f.label) { const l = el("label", "pfield"); l.append(el("span", null, f.label), i); box.appendChild(l); }
      else box.appendChild(i);
      inputs.push(i);
    });
    pop.appendChild(box);
  }
  const value = () => fields ? Object.fromEntries(inputs.map(i => [i.dataset.name, i.value])) : (inputs[0] ? inputs[0].value : undefined);
  if (goLabel) {
    const row = el("div", "row");
    const go = btn(goLabel, "primary", () => { const v = value(); close(); onGo(v); });
    inputs.forEach(i => i.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); go.click(); } }));
    row.append(go, btn("Cancel", "", () => { close(); anchor.focus(); }));
    pop.appendChild(row);
  } else if (closeLabel) {
    const row = el("div", "row");
    row.appendChild(btn(closeLabel, "", () => { close(); anchor.focus(); }));
    pop.appendChild(row);
  }
  pop.hidden = false;
  const a = anchor.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
  const left = Math.min(Math.max(16, a.left + a.width / 2 - w / 2), innerWidth - w - 16);
  const below = a.bottom + 10 + h < innerHeight;
  pop.style.left = left + "px";
  pop.style.top = (below ? a.bottom + 8 : Math.max(16, a.top - h - 8)) + "px";
  setTimeout(() => { document.addEventListener("pointerdown", outside, true); document.addEventListener("keydown", esc); }, 0);
  popClose = close;
  const first = inputs[0] || pop.querySelector(".pchoices button, .row .btn");
  if (first) first.focus({ preventScroll: true });
}

/* ---------- navigation ---------- */
function setView(v, opts) {
  if (!TITLES[v]) v = "overview";
  if (S.pv && !(opts && opts.keepPreview)) closePreview(true);
  S.view = v;
  store.set("rw_view", v);
  document.querySelectorAll("[data-view]").forEach(b => {
    if (b.tagName !== "BUTTON") return;
    if (b.dataset.view === v) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  document.querySelectorAll(".view").forEach(s => { s.hidden = s.dataset.view !== (v === "receipts" ? "docs" : v); });
  $("vtitle").textContent = TITLES[v];
  document.title = TITLES[v] + " · Rewind";
  renderView();
  renderChips();
  if (v === "history" || v === "overview") refreshActivity();
  if (v === "overview") refreshOverview();
  if (v === "trash") refreshTrash();
}
function renderView() {
  const v = S.view;
  if (v === "overview") renderOverview();
  else if (v === "docs" || v === "receipts") renderDocs();
  else if (v === "history") renderTape();
  else if (v === "trash") renderTrash();
  else if (v === "settings") renderSettings();
}
document.querySelectorAll("button[data-view]").forEach(b => b.addEventListener("click", () => setView(b.dataset.view)));

/* ---------- copilot panel ---------- */
function setCopilot(open) {
  if (phone()) {
    app.classList.toggle("co-open", open);
    $("scrim").hidden = !open;
    if (open) setTimeout(() => { scrollLog(); }, 50);
    return;
  }
  app.classList.toggle("co-off", !open);
  $("copilot-toggle").setAttribute("aria-pressed", String(open));
  if (!floating()) prefs.set("rw_copilot", open ? "1" : "0");
  if (open) scrollLog();
}
$("copilot-toggle").onclick = () => setCopilot(app.classList.contains("co-off"));
$("fab").onclick = () => setCopilot(true);
$("co-close").onclick = () => setCopilot(false);
$("scrim").onclick = () => setCopilot(false);

const isText = (p) => ["md", "txt"].includes(extOf(p));
// The documents the copilot is "looking at": the multi-selection, else the open preview.
function focusDocs() {
  if (S.sel.size) return [...S.sel].map(findDoc).filter(Boolean);
  if (S.pv && S.pv.row && /^filed\//.test(S.pv.path) && !isGenerated(S.pv.row)) return [S.pv.row];
  return [];
}
function docName(d) { const p = partyOf(d); return "the " + titleOf(d).toLowerCase() + (p ? " from " + p : ""); }
function chipsFor(v) {
  const C = (label, run, cls) => ({ label, run, cls });
  const ask = (text, cls, label) => C(label || text, () => send(text), cls);
  const gr = aiRun().length ? [C("Undo everything you just did", (b) => askGlobalRewind(b), "tt gr")] : [];
  if (v === "history") return [...gr, ask("What have you done so far?"), ask("Undo", "tt"), ask("Redo", "tt")];
  if (v === "about") return [...gr, ask("What can you do?"), ask("What have you done so far?")];
  if (v === "trash") return [...gr, ask("Go back to before you deleted the receipts", "tt"), ask("Undo", "tt")];
  if (v === "settings") return [...gr, ask("What needs my attention?"), ask("Undo", "tt")];
  const sel = focusDocs();
  if (sel.length === 2) return [C("Compare", () => compareDocs(sel[0].path, sel[1].path, titleOf(sel[0]), titleOf(sel[1])), "tt"),
    C("Move both to Trash", () => trashPicked(sel.map(d => d.path)))];
  if (sel.length > 2) return [C("Move " + sel.length + " to Trash", () => trashPicked(sel.map(d => d.path))), C("Clear selection", () => clearSel())];
  if (sel.length === 1) {
    const d = sel[0];
    return [ask("Summarise " + docName(d), "", "Summarise this"), C("Extract data", () => extractCard(d)),
      ...(isText(d.path) ? [C("Rewrite…", (b) => askRewrite(b, d))] : []), C("Move to…", (b) => askMove(b, d))];
  }
  const sortChip = S.inbox.length && !S.running && !S.sortPending ? [ask("Sort my documents")] : [];
  return [...gr, ...sortChip, ask("Summarise all my documents", "", "Summarise all"), C("Find", () => focusSearch()),
    ask("Organise my documents"), ask("What needs my attention?")];
}
function renderChips() {
  const box = $("chips");
  box.replaceChildren(...chipsFor(S.view).map(c => {
    const b = el("button", "chip" + (c.cls ? " " + c.cls : ""), c.label);
    b.type = "button";
    b.onclick = () => c.run(b);
    return b;
  }));
}
function focusSearch() {
  if (S.view !== "docs") setView("docs");
  if (phone()) setCopilot(false);
  setTimeout(() => $("q").focus(), 30);
}
function openCopilot() {
  if (phone()) { if (!app.classList.contains("co-open")) setCopilot(true); }
  else if (app.classList.contains("co-off")) setCopilot(true);
}
// One document's extracted fields, straight from its record (no AI call).
function extractCard(d) {
  openCopilot();
  userMsg("Extract data from " + titleOf(d));
  const bd = botMsg("extract");
  bd.appendChild(el("p", null, "Here's what I read from " + docName(d) + ":"));
  const rows = [["Title", titleOf(d)], ["From", d.party], ["Folder", d.category || folderOf(d.path)], ["Dated", d.date && niceDate(d.date)],
    ["Due", d.due_date && niceDate(d.due_date)], ["Amount", money(d)], ["File", d.path.replace(/^filed\//, "")]].filter(r => r[1]);
  const dl = el("dl", "fields xfields");
  rows.forEach(([k, v]) => dl.append(el("dt", null, k), el("dd", null, v)));
  bd.appendChild(dl);
  if (d.summary) bd.appendChild(el("p", "enote", d.summary));
  const row = actionsRow(bd);
  const copy = btn("Copy as text", "sm", async () => {
    try { await navigator.clipboard.writeText(rows.map(([k, v]) => k + ": " + v).join("\n")); notice("Copied to the clipboard."); }
    catch (e) { notice("I couldn't copy that. Select the text instead.", true); }
  }, "i-copy");
  row.appendChild(copy);
  scrollLog(); saveLog();
}
function askRewrite(anchor, d) {
  popover(anchor, {
    text: "Rewrite " + baseName(d.path), note: "Say what to change. I'll show you the edit before anything is saved.",
    input: "e.g. make it more formal", max: 300, goLabel: "Draft the edit",
    onGo: async (v) => {
      v = (v || "").trim();
      if (!v) return;
      openCopilot();
      userMsg("Rewrite " + baseName(d.path) + ": " + v);
      const wait = say("Rewriting…", "busy");
      try {
        const r = (await post("/edit", { path: d.path, instruction: v })).data || { reply: "Something went wrong.", kind: "error" };
        wait.parentElement.remove();
        showReply(r);
      } catch (e) { wait.parentElement.remove(); if (!(e instanceof Locked)) say("I couldn't reach the server. Try again in a moment.", "error"); }
    },
  });
}
function askMove(anchor, d) {
  const here = folderOf(d.path);
  const folders = [...new Set(docRows().map(r => folderOf(r.path)).filter(Boolean))].filter(f => f !== here).sort();
  const go = (f) => { f = (f || "").trim().replace(/[\\/]+/g, " ").slice(0, 40); if (f) send("Please organise my documents: move " + d.path + " to " + f); };
  popover(anchor, {
    text: "Move " + titleOf(d) + " to…", note: "I'll propose the move. Nothing changes until you approve it.",
    choices: folders.map(f => ({ label: f, onPick: () => go(f) })), input: "Or a new folder name", max: 40,
    goLabel: "Propose move", onGo: go,
  });
}

/* ---------- conversation ---------- */
function saveLog() {
  const items = [...log.children].slice(-60).map(m => {
    const c = m.cloneNode(true);
    c.querySelectorAll(".ask-row").forEach(a => a.remove());  // a stale Delete/Go must not come back
    return c.outerHTML;
  });
  store.set("rw_log", items);
}
function scrollLog() { log.scrollTop = log.scrollHeight; }
function userMsg(text) { log.appendChild(el("div", "msg user", text)); scrollLog(); saveLog(); }
function botMsg(cls) {
  const m = el("div", "msg bot " + (cls || ""));
  const av = icon(cls === "error" ? "i-warn" : "i-spark", "av");
  const bd = el("div", "bd");
  m.append(av, bd);
  log.appendChild(m);
  return bd;
}
function say(text, cls) {
  const bd = botMsg(cls);
  renderText(bd, text);
  scrollLog(); saveLog();
  return bd;
}
function splice(text) {
  const s = el("div", "splice");
  s.appendChild(el("span", null, text));
  log.appendChild(s);
  scrollLog(); saveLog();
}
const DL = /(?:Download[^:\n]*:\s*)?\/download\?path=(\S+)/g;
function dlButton(path, label) {
  const a = el("a", "btn sm");
  a.href = downloadUrl(path);
  a.setAttribute("download", "");
  a.append(icon("i-down"), document.createTextNode(label || "Download " + baseName(path)));
  return a;
}
function takeDownloads(text) {
  const paths = [];
  text = text.replace(DL, (_, p) => { paths.push(p.replace(/[.,)]+$/, "")); return ""; });
  return { text: text.replace(/[ \t]+$/gm, "").trim(), paths };
}
// "Sources: filed/a.pdf, filed/b.png" -> buttons that open the preview.
function sourceRow(line) {
  const row = el("div", "srcs", "Sources");
  line.replace(/^Sources:\s*/, "").split(/,\s*(?=filed\/)/).map(p => p.trim()).filter(Boolean).forEach(p => {
    const b = el("button", "src");
    b.type = "button";
    b.dataset.src = p;
    const d = findDoc(p);
    b.append(icon("i-docs"), el("span", null, d ? titleOf(d) : baseName(p)));
    b.title = p;
    row.appendChild(b);
  });
  return row;
}
log.addEventListener("click", e => {
  const s = e.target.closest(".src");
  if (s && s.dataset.src) { openPreview(s.dataset.src); if (phone()) setCopilot(false); }
});
function renderText(bd, text) {
  (text || "").split(/\n{2,}/).forEach(block => {
    let ul = null, para = null;
    block.split("\n").forEach(line => {
      if (/^Sources:/.test(line)) { bd.appendChild(sourceRow(line)); ul = para = null; return; }
      const li = line.match(/^\s*[-•*]\s+(.*)$/);
      if (li) {
        para = null;
        if (!ul) { ul = el("ul"); bd.appendChild(ul); }
        const item = el("li");
        const d = li[1].match(/^(\d{4}-\d{2}-\d{2}):\s*(.*)$/);
        if (d) item.append(el("span", "when", niceDate(d[1])), document.createTextNode(d[2]));
        else item.textContent = li[1];
        ul.appendChild(item);
        return;
      }
      ul = null;
      if (/^[A-Z][^.!?]{0,40}:$/.test(line.trim())) {
        bd.appendChild(el("div", "head" + (/^overdue/i.test(line) ? " overdue" : ""), line.trim().replace(/:$/, "")));
        para = null;
        return;
      }
      if (!line.trim()) return;
      if (para) para.textContent += "\n" + line;
      else { para = el("p", null, line); bd.appendChild(para); }
    });
  });
}
function actionsRow(bd, ask) { const r = el("div", "row actions" + (ask ? " ask-row" : "")); bd.appendChild(r); scrollLog(); return r; }

function showReply(r) {
  const kind = r.kind;
  const { text, paths } = takeDownloads(r.reply || "");
  if (kind === "proposal" && r.proposal) return showProposal(r.proposal, r.reply);
  if (kind === "travel_offer") return askGo(r);
  if (kind === "confirm" && r.confirm === "start-fresh") return askStartFresh(r);
  if (kind === "compare") {
    const name = (x) => { const d = findDoc(x); return d ? titleOf(d) : baseName(x || "") || "an earlier version"; };
    return compareCard(r, name(r.a), name(r.b));
  }
  if (kind === "draft") {
    const bd = botMsg("draft");
    bd.appendChild(el("p", null, "Here's a draft. I've filed it under Drafts."));
    const sh = el("div", "sheet");
    const body = text.replace(/^#\s+(.*)\n?/, (_, t) => { sh.appendChild(el("span", "ttl", t)); return ""; });
    sh.appendChild(document.createTextNode(body.trim()));
    bd.appendChild(sh);
    if (paths.length) {
      const row = actionsRow(bd);
      const open = el("button", "btn sm primary");
      open.type = "button"; open.dataset.src = paths[0];
      open.classList.add("src");
      open.append(icon("i-eye"), document.createTextNode("Open the letter"));
      row.append(open, dlButton(paths[0], "Download"));
    }
    scrollLog(); saveLog();
    return;
  }
  if (kind === "revert" && /^All \d+ operations? reversed/.test(text || "")) return rewoundCard(text);
  const cls = { error: "error", busy: "busy", syncing: "busy" }[kind] || kind;
  const bd = say(text, cls);
  if (kind === "calendar" && paths.length) {
    const b = dlButton(paths[0], "Add to my calendar (.ics)");
    b.replaceChild(icon("i-cal"), b.firstChild);
    actionsRow(bd).appendChild(b);
  } else if (paths.length) {
    const row = actionsRow(bd);
    paths.forEach(p => row.appendChild(dlButton(p)));
  }
  scrollLog(); saveLog();
}

/* Proposals: I suggest, you approve, and only then does anything change (POST /apply).
   Task 7 adds per-item review here; for now one card with "Approve all". */
const shownProposals = new Set();
const OPS = { move: ["i-arrow", "mv", "Move"], rename: ["i-rename", "mv", "Rename"], trash: ["i-trash", "del", "Trash"], edit: ["i-edit", "ed", "Edit"] };
function shortPath(p) { return (p || "").replace(/^(filed|inbox)\//, ""); }
// A diff as lines; long unchanged runs fold to "N unchanged lines".
function diffBlock(lines) {
  const box = el("div", "diff");
  const out = [];
  let run = [];
  const flush = (last) => {
    const head = out.length ? 2 : 0, tail = last ? 0 : 2;
    if (run.length > head + tail + 2) {
      run.slice(0, head).forEach(l => out.push(l));
      out.push({ op: "fold", text: plural(run.length - head - tail, "unchanged line") });
      run.slice(run.length - tail).forEach(l => out.push(l));
    } else run.forEach(l => out.push(l));
    run = [];
  };
  (lines || []).forEach(l => { if (l.op === "same") run.push(l); else { flush(false); out.push(l); } });
  flush(true);
  out.forEach(l => {
    const d = el("div", "dl " + l.op);
    d.append(el("span", "sg", l.op === "add" ? "+" : l.op === "del" ? "−" : ""), el("span", "tx", l.text || " "));
    box.appendChild(d);
  });
  return box;
}
function showProposal(p, reply) {
  if (!p || !p.token) return;
  shownProposals.add(p.token);
  if (p.kind === "sort") { S.sortPending = true; renderChips(); if (S.view === "docs") renderDocs(); }
  log.querySelectorAll(`.msg[data-token="${CSS.escape(p.token)}"]`).forEach(m => m.remove());
  const bd = botMsg("proposal");
  bd.parentElement.dataset.token = p.token;
  const items = p.items || [];
  const card = el("div", "pcard");
  const head = el("div", "phead");
  head.append(el("b", null, p.title || "Proposed changes"), el("span", "tag", plural(items.length, "change")));
  card.appendChild(head);
  if (reply) { const r = el("div", "preply"); renderText(r, reply); card.appendChild(r); }
  const multi = items.length > 1;
  const ul = el("ul", "plist");
  const boxes = [];
  items.forEach(it => {
    const [ico, cls, word] = OPS[it.op] || ["i-edit", "mv", it.op];
    const li = el("li", "pitem");
    const lab = el(multi ? "label" : "div", "prow");
    if (multi) {
      const cb = el("input"); cb.type = "checkbox"; cb.checked = true; cb.setAttribute("checked", ""); cb.value = it.id;
      cb.setAttribute("aria-label", word + " " + shortPath(it.path));
      boxes.push(cb);
      lab.appendChild(cb);
    }
    const k = el("span", "k " + cls); k.appendChild(icon(ico)); k.title = word;
    const t = el("span", "ptext");
    // before → after: badges, the folder and the file name with what changes marked
    const dest = it.to || (it.op === "trash" ? "trash/-/" + baseName(it.path) : null);
    const kinds = it.op === "edit" ? ["edited"] : it.op === "trash" ? ["trashed"] : changeKinds(it.path, it.to);
    const top = el("span", "ptop");
    top.appendChild(badges(kinds));
    const d = findDoc(it.path);
    if (d && d.id) top.appendChild(el("b", "pttl", titleOf(d)));
    t.append(top, pathCompare(it.path, it.op === "edit" ? it.path : dest));
    if (it.reason) t.appendChild(el("small", null, it.reason));
    lab.append(k, t);
    if (items.length <= 4 && /^(filed|inbox)\//.test(it.path || "")) { lab.classList.add("thumbed"); lab.appendChild(miniThumb(it.path, null)); }
    li.appendChild(lab);
    if (it.op === "edit") {
      const det = el("details", "pdiff");
      det.appendChild(el("summary", null, "Show the changes"));
      det.appendChild(it.diff ? diffBlock(it.diff) : el("p", "enote", "This document is too big to show the changes line by line."));
      if (!multi) det.open = true;
      li.appendChild(det);
    }
    ul.appendChild(li);
  });
  card.appendChild(ul);
  bd.appendChild(card);
  const row = actionsRow(bd, true);
  // saved copies of the log keep what was ticked when the card was settled
  const done = () => boxes.forEach(b => { b.toggleAttribute("checked", b.checked); b.disabled = true; });
  const all = btn(multi ? "Approve all" : "Approve", "primary sm", () => applyProposal(p, row, "all", done), "i-check");
  row.appendChild(all);
  if (multi) {
    const some = btn("Approve selected", "sm", () => applyProposal(p, row, boxes.filter(b => b.checked).map(b => b.value), done));
    const sync = () => {
      const n = boxes.filter(b => b.checked).length;
      some.disabled = n === 0;
      some.lastChild.textContent = n === items.length ? "Approve selected" : "Approve selected (" + n + ")";
    };
    boxes.forEach(b => b.addEventListener("change", sync));
    row.appendChild(some);
  }
  row.appendChild(btn("Cancel", "sm ghost", () => {
    row.remove(); done();
    if (p.kind === "sort") { S.sortPending = false; renderChips(); if (S.view === "docs") renderDocs(); }
    say("OK, I haven't changed anything.");
  }));
  scrollLog(); saveLog();
}
async function applyProposal(p, row, ids, done) {
  row && row.querySelectorAll("button").forEach(b => b.disabled = true);
  S.applying = (S.applying || 0) + 1;  // its reply comes from here, not from watchJob
  try {
    const r = (await post("/apply", { token: p.token, item_ids: ids || "all" })).data || {};
    if (r.kind === "busy" || r.kind === "syncing") {
      row && row.querySelectorAll("button").forEach(b => b.disabled = false);
      say(r.reply, "busy");
      return r;
    }
    if (r.kind !== "applied") {
      // keep the card so it's clear which suggestion failed
      done && done();
      const why = /expired/i.test(r.reply || "") ? "This suggestion expired — ask me again." : (r.reply || "I couldn't make those changes.");
      if (row) { row.classList.remove("ask-row"); row.replaceChildren(el("p", "pnote", why)); }
      if (p.kind === "sort") { S.sortPending = false; renderChips(); if (S.view === "docs") renderDocs(); }
      if (r.kind === "error") checkRollback();
      saveLog();
      return r;
    }
    row && row.remove();
    done && done();
    const chosen = ids === "all" || !ids ? (p.items || []) : (p.items || []).filter(i => ids.includes(i.id));
    const applied = new Set(r.applied || []);
    if (p.kind === "sort") { S.sortPending = false; await replayFlights({ items: chosen.filter(i => applied.has(i.id)) }); }
    showReply(r);
    if (r.kind === "applied") {
      const a = (r.applied || []).length, s = (r.skipped || []).length;
      notice("Applied " + plural(a, "change") + (s ? ", skipped " + s : "") + ". It's on your timeline.", "ok");
    }
    if (S.pv && chosen.some(i => i.path === S.pv.path)) {
      if (chosen.some(i => i.path === S.pv.path && i.op !== "edit")) closePreview();
      else if (r.kind === "applied") openPreview(S.pv.path);  // show the edited text
    }
    if (r.kind === "error") checkRollback();
    clearSel(true);
    refreshAll();
    return r;
  } catch (err) {
    if (!(err instanceof Locked)) say("I couldn't reach the server. Try again in a moment.", "error");
    row && row.querySelectorAll("button").forEach(b => b.disabled = false);
    return null;
  } finally { S.applying--; }
}
// Applying a sort files the documents; play their flights from the inbox into the folders.
async function replayFlights(p) {
  S.replaying = true;
  try {
    // On a first sort there are no folders yet: show the ones the documents are heading for.
    S.landingFolders = [...new Set((p && p.items || []).map(i => folderOf(i.to || "")).filter(Boolean))];
    if (S.view === "docs") renderDocs();
    const s = (await api("/status")).data;
    const names = new Set((p && p.items || []).map(i => baseName(i.path)));  // skipped items stay put
    (s && s.events || []).filter(e => (e.stage === "filed" || e.stage === "review") && names.has(e.doc)).forEach(queueFlight);
    await new Promise(res => { const wait = () => (flying || flights.length) ? setTimeout(wait, 120) : res(); wait(); });
  } catch (e) {
  } finally {
    S.replaying = false;
    S.landingFolders = [];
  }
}
async function checkRollback() {
  try {
    const s = (await api("/status")).data;
    if (s && s.state === "rolled_back") startRewind(Date.now(), s.reply);
  } catch (e) {}
}
async function compareDocs(a, b, an, bn) {
  openCopilot();
  userMsg("Compare " + an + " with " + bn);
  const wait = say("Comparing…", "busy");
  try {
    const r = (await post("/compare", { a, b })).data || { reply: "Something went wrong.", kind: "error" };
    wait.parentElement.remove();
    if (r.kind === "compare") compareCard(r, an, bn);
    else say(r.reply || "I couldn't compare those just now.", r.kind === "error" ? "error" : "");
  } catch (e) {
    wait.parentElement.remove();
    if (!(e instanceof Locked)) say("I couldn't reach the server. Try again in a moment.", "error");
  }
  scrollLog(); saveLog();
}
function compareCard(r, an, bn) {
  const bd = botMsg("compare");
  const card = el("div", "ccard");
  const head = el("div", "chead");
  const side = (tag, name) => { const s = el("div", "cside"); s.append(el("span", "ctag", tag), el("b", null, name)); return s; };
  head.append(side("A", an), side("B", bn));
  card.appendChild(head);
  card.appendChild(el("p", "csum", r.summary || r.reply || ""));
  if (r.mode === "text") {
    if ((r.lines || []).some(l => l.op !== "same")) card.appendChild(diffBlock(r.lines));
  } else if ((r.changes || []).length) {
    const t = el("table", "ctable");
    const hr = el("tr");
    hr.append(el("th", null, "What"), el("th", null, "A"), el("th", null, "B"));
    const thead = el("thead"); thead.appendChild(hr);
    const tb = el("tbody");
    r.changes.forEach(c => {
      const tr = el("tr");
      tr.append(el("td", null, c.field), el("td", "was", c.before || "—"), el("td", "now", c.after || "—"));
      tb.appendChild(tr);
    });
    t.append(thead, tb);
    card.appendChild(t);
  }
  bd.appendChild(card);
  scrollLog(); saveLog();
}
function askGo(r) {
  const bd = botMsg("travel_offer");
  renderText(bd, r.reply);
  const row = actionsRow(bd, true);
  row.append(
    btn("Go", "primary sm", () => { row.remove(); saveLog(); travel(r.pos, r.id); }),
    btn("Stay here", "sm", () => { row.remove(); say("OK, staying here."); }));
  scrollLog(); saveLog();
}

async function send(text) {
  text = (text || "").trim();
  if (!text) return;
  if (phone() && !app.classList.contains("co-open")) setCopilot(true);
  if (!phone() && app.classList.contains("co-off")) setCopilot(true);
  userMsg(text);
  $("msg").value = "";
  $("send").disabled = true;
  const t0 = Date.now();
  await recordBoot();
  try {
    const r = (await post("/chat", { message: text })).data || { reply: "Something went wrong.", kind: "error" };
    if (r.kind === "job_started") { say(r.reply, "busy"); watchJob(); }
    else showReply(r);
    if (["draft", "put_back", "calendar", "applied", "revert", "restore", "checkpoint"].includes(r.kind)) refreshAll();
    if (r.kind === "travel" && r.moving) startRewind(t0, r.reply);
  } catch (e) {
    if (!(e instanceof Locked)) say("I couldn't reach the server. Try again in a moment.", "error");
  }
  $("send").disabled = false;
  if (!phone()) $("msg").focus({ preventScroll: true });
}
$("form").onsubmit = (e) => { e.preventDefault(); send($("msg").value); };

/* ---------- compact film strip (header) ---------- */
const pointAt = (pos) => S.tl.points.find(p => p.pos === pos);
// Every event id some rewind has reversed (a group rewind lists several).
function revertedSet() {
  return new Set(((S.act && S.act.events) || []).flatMap(e => [].concat((e.meta && e.meta.reverts) || [])).filter(Boolean));
}
// The state at `pos` is what the step before it left behind.
function stateLabel(pos) {
  if (pos === 0) return "Start";
  const prev = pointAt(pos - 1);
  return prev && prev.action ? prev.action : "Saved point";
}
// Where a jump to `pos` lands, in words (mirrors actions._where on the server). A named
// checkpoint changes no files, so the points either side of it are that checkpoint.
function whereText(pos, back) {
  const p = pointAt(pos), prev = pointAt(pos - 1);
  const named = (back ? [p, prev] : [prev, p]).find(x => x && x.kind === "checkpoint");
  if (named) return (back ? "back" : "forward") + " to your checkpoint “" + named.action + "”";
  if (back) return p && p.action ? "back to before “" + p.action + "”" : "back to the start";
  return prev && prev.action ? "forward to after “" + prev.action + "”" : "forward to this point";
}
function offerText(pos) { return "Go " + whereText(pos, pos < S.tl.current) + "?"; }
function offerTravel(anchor, pos) {
  const p = pointAt(pos);
  if (!p) return;
  popover(anchor, {
    text: offerText(pos),
    note: pos > S.tl.current ? "Nothing is lost: you can come back here." : "Nothing is lost: the steps after it stay on the timeline.",
    goLabel: "Go", onGo: () => travel(pos, p.id),
  });
}
function setDigits(n) {
  const b = $("digits");
  const s = String(Math.max(0, n));
  if (b.textContent !== s) { b.textContent = s; b.classList.remove("roll"); void b.offsetWidth; b.classList.add("roll"); }
  b.parentElement.title = "You're at step " + n + ". Each step is one change on your timeline; step 0 is the beginning, before anything changed.";
  b.parentElement.setAttribute("aria-label", "Step " + n + (n === 0 ? ": the beginning, nothing has changed yet" : ""));
}
// Who made the step that led into `pos`: the event recorded with the checkpoint before it.
const AI_KINDS = new Set(["sort", "draft", "calendar", "organise", "move", "rename", "edit", "revert"]);
function actorInto(pos) {
  const prev = pointAt(pos - 1);
  if (!prev) return null;
  if (prev.kind === "mark") return "restore";
  const ev = ((S.act && S.act.events) || []).find(e => e.checkpoint === prev.id);
  if (ev && ev.actor) return ev.actor;
  const a = ((S.act && S.act.audit) || []).find(x => x.id === prev.id);
  if (a && a.actor) return a.actor;
  return AI_KINDS.has(prev.kind) ? "ai" : "you";
}
// What a step back (or forward) reverses, in words: "Renamed 11 documents".
function stepWords(p, back) {
  if (!p) return "";
  if (p.kind === "checkpoint") return (back ? "back to before “" : "forward past “") + p.action + "”";
  if (p.kind === "mark") return "Your rewind";
  return p.action || "Saved point";
}
function setTransport(cur) {
  const back = pointAt(cur - 1), fwd = pointAt(cur + 1) ? pointAt(cur) : null;
  [["undo", back, "Nothing to undo"], ["redo", fwd, "Nothing to redo"]].forEach(([id, p, none]) => {
    const b = $(id), what = stepWords(p, id === "undo") || none;
    b.disabled = !p;
    $(id + "-what").textContent = what;
    const full = p ? (id === "undo" ? "Undo: " : "Redo: ") + what : none;
    b.title = full;
    b.setAttribute("aria-label", full);
  });
}
function renderStrip(landed) {
  const cur = S.tl.current;
  // a rewind's landing pulse must survive the /activity refresh that lands a moment later
  if (landed) S.landedAt = Date.now();
  else if (S.landedAt && Date.now() - S.landedAt < 1200) landed = true;
  const pts = S.tl.points.slice().sort((a, b) => a.pos - b.pos);
  const frames = pts.map(p => ({ pos: p.pos, point: p }));
  if (!pts.some(p => p.pos === cur) && (pts.length || cur > 0)) frames.push({ pos: cur, point: null });
  frames.sort((a, b) => a.pos - b.pos);
  strip.replaceChildren();
  if (!frames.length) {
    const li = el("li", "frame empty");
    li.appendChild(el("div", null, "Every step I take lands here as a point you can go back to."));
    strip.appendChild(li);
  }
  frames.forEach(f => {
    const here = f.pos === cur;
    const li = el("li", "frame " + (here ? "here" : f.pos > cur ? "ahead" : "past") + (here && landed ? " landed" : ""));
    const box = el(here ? "div" : "button");
    const who = f.pos === 0 ? "start" : actorInto(f.pos) || "you";
    const av = el("span", "who " + who);
    av.appendChild(icon(who === "start" ? "i-start" : who === "ai" ? "i-spark" : who === "restore" ? "i-restore" : "i-user"));
    av.title = who === "ai" ? "AI" : who === "restore" ? "Rewind" : who === "start" ? "Start" : "You";
    const prev = pointAt(f.pos - 1);
    const t = el("span", "tm", f.pos === 0 ? "Nothing has changed yet" : hm((prev && prev.time) || (f.point && f.point.time)));
    const txt = el("span", "txt");
    txt.append(el("span", "act", f.pos === 0 ? "Step 0 · The beginning" : stateLabel(f.pos)), t);
    box.append(av, txt);
    if (here) {
      box.setAttribute("aria-current", "step");
      box.title = f.pos === 0 ? "You are here: step 0, the beginning. Nothing has changed yet; every change you or I make adds a step." : "You are here: " + stateLabel(f.pos);
    } else {
      box.type = "button";
      box.setAttribute("aria-label", offerText(f.pos).replace(/\?$/, ""));
      box.title = offerText(f.pos).replace(/\?$/, "") + (f.pos === 0 ? ". Step 0 is the beginning, before anything changed" : "");
      box.onclick = () => offerTravel(box, f.pos);
    }
    li.appendChild(box);
    strip.appendChild(li);
  });
  if (frames.length && !frames.some(f => f.pos > cur)) {
    const li = el("li", "frame next");
    const g = el("div");
    g.appendChild(icon("i-plus"));
    li.title = "Your next step lands here";
    li.appendChild(g);
    li.setAttribute("aria-hidden", "true");
    strip.appendChild(li);
  }
  setTransport(cur);
  setDigits(cur);
  // re-scroll only when "you are here" moved, so a refresh never yanks a dock you're scrolling
  if (S.dockAt !== cur || landed) { S.dockAt = cur; scrollDock(landed && !reduced); }
}
// Keep "you are here" and what follows it in view; the past scrolls off to the left. The
// scroll always lands on a pill boundary, so the leftmost pill is never cut mid-word.
function scrollDock(smooth) {
  const wrap = $("stripwrap"), h = strip.querySelector(".here");
  if (!h) return;
  const base = 10, pad = 26;  // the strip's padding, and room for its edge fade
  const pos = (li) => base + li.offsetLeft - pad;
  const last = strip.lastElementChild;
  const end = base + last.offsetLeft + last.offsetWidth + 24 - wrap.clientWidth;
  const want = Math.max(0, Math.min(pos(h), end));
  const first = [...strip.children].find(li => pos(li) >= want - 1) || h;
  const left = first === strip.firstElementChild ? 0 : pos(first);
  // snapping forward can ask for more than the strip can scroll: give the future some room
  strip.style.paddingRight = "";
  const short = left - (wrap.scrollWidth - wrap.clientWidth);
  if (short > 0) strip.style.paddingRight = (24 + Math.ceil(short)) + "px";
  wrap.scrollTo({ left, behavior: smooth ? "smooth" : "auto" });
}
let dockTimer = null;
addEventListener("resize", () => { clearTimeout(dockTimer); dockTimer = setTimeout(() => scrollDock(false), 120); });
if (document.fonts) document.fonts.ready.then(() => scrollDock(false));
async function refreshTimeline(landed) {
  try {
    const r = await api("/timeline");
    if (r.ok && r.data) { S.tl = r.data; renderStrip(landed); paintBranchBtn(); if (S.view === "history") renderTape(landed); if (S.view === "overview") renderOverview(); }
  } catch (e) {}
}

async function travel(pos, id) { return jump(() => post("/travel", id ? { pos, id } : { pos })); }
async function jump(call) {
  const t0 = Date.now();
  const label = S.jumpLabel || null;
  S.jumpLabel = null;
  await recordBoot();
  try {
    const res = await call();
    const r = res.data || {};
    if (r.kind === "travel" && r.moving) { say(r.reply); startRewind(t0, r.reply, label); return; }
    resetting = false;
    const text = r.reply || (typeof r.detail === "string" && r.detail) || "Something went wrong.";
    const bad = r.kind === "error" || (!res.ok && !r.reply);
    say(text, bad ? "error" : r.kind === "busy" ? "busy" : "");
    notice(text, bad);
  } catch (e) {
    resetting = false;
    if (!(e instanceof Locked)) say("I couldn't reach the server. Try again in a moment.", "error");
  }
}
$("undo").onclick = () => { const p = pointAt(S.tl.current - 1); if (p) travel(p.pos, p.id); };
$("redo").onclick = () => { const p = pointAt(S.tl.current + 1); if (p) travel(p.pos, p.id); };
function askReset(anchor) {
  popover(anchor, {
    text: "Go back to the start?", note: "Where you are now stays on the timeline.", goLabel: "Reset",
    onGo: () => { resetting = true; jump(() => api("/reset-demo", { method: "POST" })); },
  });
}


/* ---------- rewinding: wait for the Sprite to come back, then reload ---------- */
async function startRewind(t0, reply, label) {
  const ov = $("overlay");
  if (!ov.hidden) return;
  if (!boot) await recordBoot();
  let wasDown = false;
  if (popClose) popClose();
  closeBranchPanel();
  label = label || (resetting ? "Went back to the start" : "Travelled in time");
  store.set("rw_jump", { t0, reply: reply || "", label });
  $("ovtitle").textContent = /^(Switched|Started)/.test(label) ? "Switching paths…" : "Rewinding time…";
  paintOvSteps(0);
  setTimeout(() => { if (!ov.hidden) paintOvSteps(1); }, reduced ? 0 : 280);
  ov.hidden = false;
  document.body.classList.add("rewinding");
  const wrap = $("stripwrap");
  if (!reduced && wrap.scrollLeft > 0) wrap.scrollTo({ left: 0, behavior: "smooth" });
  const tick = () => {
    if (ov.hidden) return;
    $("watch").textContent = ((Date.now() - t0) / 1000).toFixed(1) + " s";
    requestAnimationFrame(tick);
  };
  tick();
  const started = Date.now();
  const timer = setInterval(async () => {
    const b = await health();
    if (!b) { wasDown = true; paintOvSteps(2); }
    if (b && (boot ? b !== boot : wasDown)) {
      clearInterval(timer);
      paintOvSteps(2);
      store.set("rw_rewound", { secs: (Date.now() - t0) / 1000, reply: reply || "", reset: resetting, label });
      if (resetting) store.del("rw_log");
      store.del("rw_jump");
      location.reload();
      return;
    }
    if (b) {  // the same process is still up: did the restore itself fail?
      try {
        const s = (await api("/status")).data;
        if (s && s.state === "error") {
          clearInterval(timer); ov.hidden = true; store.del("rw_jump"); document.body.classList.remove("rewinding"); $("ovtitle").textContent = "Rewinding time…";
          say(s.reply, "error"); refreshAll(); return;
        }
      } catch (e) {}
    }
    if (Date.now() - started > 60000) $("ovtitle").textContent = "Still rewinding…";
  }, 400);
}
function toast(secs) {
  const t = el("div");
  t.id = "toast";
  t.setAttribute("role", "status");
  t.append(icon("i-restore"), document.createTextNode("Rewound in "), el("b", null, secs.toFixed(1) + " s"));
  document.body.appendChild(t);
  setTimeout(() => t.remove(), 4800);
}

/* ---------- data ---------- */
async function refreshDocs() {
  try {
    const [f, d, dp] = await Promise.all([api("/files"), api("/documents"), api("/duplicates").catch(() => ({}))]);
    if (f.ok && f.data) S.inbox = (f.data.inbox || []);
    if (d.ok && Array.isArray(d.data)) {
      const paths = d.data.map(r => r.path);
      if (S.known) paths.forEach(p => { if (!S.known.has(p)) S.fresh.add(p); });
      S.known = new Set(paths);
      S.docs = d.data;
      [...S.sel].forEach(p => { if (!S.known.has(p)) S.sel.delete(p); });
    }
    if (dp && dp.ok && Array.isArray(dp.data)) S.dups = dp.data;
  } catch (e) { return; }
  updateCounts();
  summaryPill();
  if (S.results !== null) runSearch();
  if (["docs", "receipts", "overview"].includes(S.view)) renderView();
  renderChips();
  if (S.pv && !findDoc(S.pv.path) && !S.pv.version && /^filed\//.test(S.pv.path)) closePreview();
  setTimeout(() => S.fresh.clear(), 2600);
}
async function refreshOverview() {
  try { const r = await api("/overview"); if (r.ok && r.data) S.ov = r.data; } catch (e) { return; }
  if (S.view === "overview") renderOverview();
}
async function refreshTrash() {
  try { const r = await api("/trash"); if (r.ok && r.data) S.trash = r.data.items || []; } catch (e) { return; }
  updateCounts();
  if (S.view === "trash") renderTrash();
}
async function refreshActivity() {
  try { const r = await api("/activity"); if (r.ok && r.data) S.act = r.data; } catch (e) { return; }
  renderStrip();
  renderChips();
  if (S.view === "history") renderTape();
  if (S.view === "overview") renderOverview();
  if (S.pv && !S.pv.id) renderPreview();
}
function refreshAll(landed) { return Promise.all([refreshDocs(), refreshTimeline(landed), refreshTrash(), refreshActivity(), refreshOverview(), refreshBranches()]); }
let docsTimer = null;
// Not during a replay: the server inbox is already empty, so a refresh would wipe the cards
// still waiting to fly (applyProposal refreshes everything once the replay ends).
function refreshDocsSoon() { if (S.replaying) return; clearTimeout(docsTimer); docsTimer = setTimeout(refreshDocs, 250); }

function updateCounts() {
  const rows = docRows();
  $("n-docs").textContent = S.docs ? String(rows.length) : "";
  $("n-receipts").textContent = S.docs ? String(rows.filter(isReceipt).length) : "";
  const n = (S.trash || []).length;
  ["n-trash", "n-trash-m"].forEach(id => { $(id).hidden = !n; $(id).textContent = String(n); });
}

/* ---------- My Documents + Receipts ---------- */
function emptyState(ico, title, text, action) {
  const e = el("div", "empty");
  const i = el("span", "eico"); i.appendChild(icon(ico));
  e.append(i, el("b", null, title), el("p", null, text));
  if (action) e.appendChild(action);
  return e;
}
function thumbFor(r) {
  const t = el("div", "thumb");
  if (isImage(r.path)) {
    const img = el("img");
    img.loading = "lazy"; img.alt = ""; img.src = previewUrl(r.path);
    img.onerror = () => img.remove();
    t.appendChild(img);
  } else {
    const p = el("div", "paper");
    p.style.setProperty("--c", catColor(r.category || folderOf(r.path)));
    for (let i = 0; i < 6; i++) p.appendChild(el("i"));
    p.appendChild(el("b", null, (extOf(r.path) || "file").toUpperCase()));
    t.appendChild(p);
  }
  return t;
}
function catChip(c) {
  const s = el("span", "cat");
  const d = el("span", "dot"); d.style.setProperty("--c", catColor(c));
  s.append(d, document.createTextNode(c));
  return s;
}
function dueChip(r) {
  const i = dueInfo(r.due_date);
  if (!i) return null;
  const s = el("span", "due " + i.cls, i.text);
  s.title = "Due " + niceDate(r.due_date);
  return s;
}
function pickBox(r) {
  const l = el("label", "pick");
  l.title = "Select";
  const cb = el("input");
  cb.type = "checkbox"; cb.checked = S.sel.has(r.path);
  cb.setAttribute("aria-label", "Select " + titleOf(r));
  cb.onchange = () => toggleSel(r.path, cb.checked);
  l.addEventListener("click", e => e.stopPropagation());
  l.appendChild(cb);
  return l;
}
function openable(node, r) {
  node.tabIndex = 0;
  node.setAttribute("role", "button");
  node.setAttribute("aria-label", "Open " + titleOf(r));
  node.onclick = () => openPreview(r.path);
  node.onkeydown = (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === node) { e.preventDefault(); openPreview(r.path); } };
}
function docCard(r) {
  const b = el("div", "dcard" + (S.fresh.has(r.path) ? " fresh" : "") + (S.sel.has(r.path) ? " selected" : ""));
  b.dataset.path = r.path;
  if (S.pv && S.pv.path === r.path) b.setAttribute("aria-current", "true");
  const body = el("div", "dbody");
  body.append(el("div", "dtitle", titleOf(r)));
  const party = partyOf(r);
  body.append(el("div", "dparty", party || baseName(r.path)));
  const meta = el("div", "dmeta");
  meta.appendChild(el("span", "amt", money(r)));
  const due = dueChip(r);
  if (due) meta.appendChild(due);
  else { const c = r.category || folderOf(r.path); if (c) meta.appendChild(catChip(c)); }
  body.appendChild(meta);
  b.append(pickBox(r), thumbFor(r), body);
  b.title = r.path;
  openable(b, r);
  return b;
}
function docRow(r) {
  const b = el("div", "lrow" + (S.fresh.has(r.path) ? " fresh" : "") + (S.sel.has(r.path) ? " selected" : ""));
  b.dataset.path = r.path;
  if (S.pv && S.pv.path === r.path) b.setAttribute("aria-current", "true");
  const ico = el("span", "ico");
  if (isImage(r.path)) { const img = el("img"); img.loading = "lazy"; img.alt = ""; img.src = previewUrl(r.path); ico.appendChild(img); }
  else ico.appendChild(icon("i-docs"));
  const c = el("span", "c"); const cat = r.category || folderOf(r.path); if (cat) c.appendChild(catChip(cat));
  const d = el("span", "d"); const due = dueChip(r); if (due) d.appendChild(due);
  b.append(pickBox(r), ico, el("span", "t", titleOf(r)), el("span", "p", partyOf(r)), c, d, el("span", "amt", money(r)));
  openable(b, r);
  return b;
}
function toggleSel(path, on) {
  if (on) S.sel.add(path); else S.sel.delete(path);
  document.querySelectorAll(`#tree [data-path="${CSS.escape(path)}"]`).forEach(n => n.classList.toggle("selected", on));
  $("tree").classList.toggle("selecting", S.sel.size > 0);
  renderSelBar();
  renderChips();
}
function clearSel(quiet) {
  S.sel.clear();
  if (quiet) return;
  if (S.view === "docs" || S.view === "receipts") renderDocs();
  renderChips();
}
function renderSelBar() {
  const bar = $("selbar");
  const sel = [...S.sel].map(findDoc).filter(Boolean);
  bar.hidden = !sel.length;
  if (!sel.length) return bar.replaceChildren();
  const txt = el("span", "sbtxt");
  txt.append(el("b", null, String(sel.length)), document.createTextNode(" selected"));
  const parts = [txt, el("span", "grow")];
  if (sel.length === 2) parts.push(btn("Compare", "sm primary", () => compareDocs(sel[0].path, sel[1].path, titleOf(sel[0]), titleOf(sel[1])), "i-compare"));
  else if (sel.length === 1) parts.push(el("span", "muted sbhint", "Pick one more to compare"));
  parts.push(btn("Move to Trash", "sm danger-ghost", () => trashPicked(sel.map(d => d.path)), "i-trash"),
    btn("Clear", "sm ghost", () => clearSel()));
  bar.replaceChildren(...parts);
}
// Move documents the user picked to the Trash: a proposal for exactly those files.
async function trashPicked(paths) {
  try {
    const r = await post("/trash-proposal", { paths });
    const d = r.data || {};
    if (d.kind !== "proposal") { notice(d.reply || "I couldn't do that just now.", true); return; }
    openCopilot();
    showProposal(d.proposal, d.reply);
  } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
}
function inboxSection() {
  const sec = el("section", "sect inbox");
  sec.id = "inbox-shelf";
  const h = el("div", "sect-h");
  const waiting = S.inbox.length + pendingNames().filter(n => !S.inbox.includes(n)).length;
  h.append(el("h2", null, "Inbox"), el("span", "muted", plural(waiting, "file") + " waiting to be sorted"), el("span", "grow"));
  if (S.replaying) h.appendChild(el("span", "tag", "Filing them now"));
  else if (S.sortPending) h.appendChild(el("span", "tag", "Waiting for your approval in the copilot"));
  else if (!S.running) h.appendChild(btn("Sort them now", "primary sm", () => send("Sort my documents"), "i-spark"));
  sec.appendChild(h);
  const row = el("div", "inbox-row");
  pendingNames().filter(n => !S.inbox.includes(n)).forEach(n => {
    const c = el("div", "icard pending");
    c.append(el("span", "ext", (extOf(n) || "file").toUpperCase().slice(0, 4)), el("span", "nm", n), el("span", "st", "uploading"));
    row.appendChild(c);
  });
  S.inbox.forEach(n => {
    const c = el("div", "icard" + (S.reading.has(n) ? " reading" : ""));
    c.dataset.name = n;
    c.append(el("span", "ext", (extOf(n) || "file").toUpperCase().slice(0, 4)), el("span", "nm", n), el("span", "st", S.reading.has(n) ? "reading" : ""));
    row.appendChild(c);
  });
  sec.appendChild(row);
  return sec;
}
function generatedSection() {
  const gen = (S.docs || []).filter(isGenerated);
  if (!gen.length) return null;
  const sec = el("section", "sect");
  const h = el("div", "sect-h");
  h.append(el("h2", null, "Generated"), el("span", "muted", "Files I keep up to date from your documents"));
  sec.appendChild(h);
  const row = el("div", "utils");
  gen.forEach(r => {
    const c = el("div", "ucard");
    const ext = extOf(r.path);
    const name = ext === "ics" ? "Calendar reminders" : /deadlines/.test(r.path) ? "Deadline list" : baseName(r.path);
    const t = el("span"); t.append(el("b", null, name), document.createTextNode(" "), el("small", null, baseName(r.path)));
    c.append(icon(ext === "ics" ? "i-cal" : "i-docs", "u"), t);
    if (inlineOk(r.path)) { const p = btn("Preview", "sm ghost", () => openPreview(r.path), "i-eye"); c.appendChild(p); }
    c.appendChild(dlButton(r.path, "Download"));
    row.appendChild(c);
  });
  sec.appendChild(row);
  return sec;
}
const searchActive = () => !!(S.sq.q.trim() || S.sq.category || S.sq.min || S.sq.max || S.sq.from || S.sq.to);
// Results only (filters changed, or the documents did): the answer stays while the question does.
async function runSearch() {
  if (!searchActive()) { S.results = null; S.answer = null; if (S.view === "docs") renderDocs(); return; }
  if (S.answerQ !== S.sq.q.trim()) S.answer = null;
  const asked = searchQS().toString();
  try {
    const r = await api("/search?" + asked);
    if (asked !== searchQS().toString()) return;  // a newer search won
    S.results = r.ok && Array.isArray(r.data) ? r.data : [];
  } catch (e) { return; }
  if (S.view === "docs") renderDocs();
}
// Typing doesn't search: Enter (or the Search button) does, and asks for an answer too.
$("sform").addEventListener("submit", e => { e.preventDefault(); submitSearch(); });
$("q").addEventListener("input", () => {
  if (!$("q").value.trim() && S.results !== null && S.sq.q) { S.sq.q = ""; runSearch(); }
  $("sform").classList.toggle("typed", !!$("q").value.trim());
});
$("q").addEventListener("keydown", e => { if (e.key === "Escape" && $("q").value) { e.stopPropagation(); clearSearch(); } });
function clearSearch() {
  S.sq = { q: "", category: "", min: "", max: "", from: "", to: "" };
  $("q").value = "";
  $("sform").classList.remove("typed");
  S.results = null;
  S.searching = false;
  S.answer = null; S.answerQ = null;
  renderDocs();
}
function renderFilters() {
  const box = $("sfilters");
  const cats = [...new Set(docRows().map(r => r.category).filter(Boolean))].sort();
  const cur = (r) => r.currency;
  const sym = (() => { const c = new Set(docRows().map(cur).filter(Boolean)); return c.size === 1 ? [...c][0] : ""; })();
  const fmt = (v) => sym ? money({ amount_value: +v, currency: sym }) : v;
  const chip = (key, label, value, open) => {
    const wrap = el("span", "schip" + (value ? " on" : ""));
    const b = el("button", "slbl");
    b.type = "button";
    b.append(icon("i-filter"), document.createTextNode(value || label));
    b.onclick = () => open(b);
    wrap.appendChild(b);
    if (value) {
      const x = el("button", "sx");
      x.type = "button"; x.setAttribute("aria-label", "Clear " + label.toLowerCase() + " filter");
      x.appendChild(icon("i-x"));
      x.onclick = () => { key.forEach(k => S.sq[k] = ""); renderFilters(); runSearch(); };
      wrap.appendChild(x);
    }
    return wrap;
  };
  const amountText = S.sq.min && S.sq.max ? fmt(S.sq.min) + " to " + fmt(S.sq.max) : S.sq.min ? "From " + fmt(S.sq.min) : S.sq.max ? "Up to " + fmt(S.sq.max) : "";
  const dateText = S.sq.from && S.sq.to ? niceDate(S.sq.from) + " to " + niceDate(S.sq.to) : S.sq.from ? "Since " + niceDate(S.sq.from) : S.sq.to ? "Until " + niceDate(S.sq.to) : "";
  box.replaceChildren(
    chip(["category"], "Category", S.sq.category, (b) => popover(b, {
      text: "Category", choices: cats.map(c => ({ label: c, on: S.sq.category === c, onPick: () => { S.sq.category = c; renderFilters(); runSearch(); } })),
      note: cats.length ? null : "Sort some documents first.", closeLabel: "Close",
    })),
    chip(["min", "max"], "Amount", amountText, (b) => popover(b, {
      text: "Amount", fields: [{ name: "min", label: "From", type: "number", step: "0.01", value: S.sq.min, placeholder: "0" },
        { name: "max", label: "To", type: "number", step: "0.01", value: S.sq.max, placeholder: "Any" }],
      goLabel: "Apply", onGo: (v) => { S.sq.min = v.min; S.sq.max = v.max; renderFilters(); runSearch(); },
    })),
    chip(["from", "to"], "Date", dateText, (b) => popover(b, {
      text: "Document date", fields: [{ name: "from", label: "From", type: "date", value: S.sq.from }, { name: "to", label: "To", type: "date", value: S.sq.to }],
      goLabel: "Apply", onGo: (v) => { S.sq.from = v.from; S.sq.to = v.to; renderFilters(); runSearch(); },
    })),
  );
}
// Highlight the query's words inside a snippet, as text nodes (no HTML injection).
function marked(text, q) {
  const span = el("span");
  const words = (q || "").toLowerCase().split(/\W+/).filter(w => w.length > 2);
  if (!words.length) { span.textContent = text; return span; }
  const re = new RegExp("(" + words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "ig");
  text.split(re).forEach((part, i) => span.appendChild(i % 2 ? el("mark", null, part) : document.createTextNode(part)));
  return span;
}
function resultsSection() {
  const sec = el("section", "sect results");
  const h = el("div", "sect-h");
  const n = S.results ? S.results.length : 0;
  const label = S.sq.q.trim() ? "for “" + S.sq.q.trim() + "”" : "with these filters";
  h.append(el("h2", null, S.results === null ? "Searching…" : plural(n, "result")), el("span", "muted", label), el("span", "grow"));
  h.appendChild(btn("Clear search", "sm ghost", () => clearSearch(), "i-x"));
  const ans = answerCard();
  if (ans) sec.appendChild(ans);
  sec.appendChild(h);
  if (S.results === null) {
    const l = el("div", "rlist");
    for (let i = 0; i < 3; i++) { const sk = el("div", "sk"); sk.style.height = "64px"; l.appendChild(sk); }
    sec.appendChild(l);
    return sec;
  }
  if (!n) {
    sec.appendChild(emptyState("i-search", "Nothing matches", "Try fewer words, or clear a filter. I search what's inside each document, not just the file names."));
    return sec;
  }
  const list = el("div", "rlist");
  S.results.forEach(r => {
    const c = el("div", "rcard");
    const top = el("div", "rtop");
    top.append(el("b", null, titleOf(r)), el("span", "muted", [partyOf(r), money(r)].filter(Boolean).join(", ")), el("span", "grow"));
    const due = dueChip(r); if (due) top.appendChild(due);
    const cat = r.category || folderOf(r.path); if (cat) top.appendChild(catChip(cat));
    c.appendChild(top);
    if (r.snippet) { const s = el("p", "snip"); s.appendChild(marked(r.snippet, S.sq.q)); c.appendChild(s); }
    openable(c, r);
    list.appendChild(c);
  });
  sec.appendChild(list);
  return sec;
}
const dupCopies = () => S.dups.reduce((n, g) => n + Math.max(0, (g.docs || []).length - 1), 0);
const dupKey = () => S.dups.map(g => (g.docs || []).map(d => d.path).join("|")).join(";");
function dupBanner() {
  const box = $("dupbanner");
  const n = dupCopies();
  const hide = !n || S.view !== "docs" || S.results !== null || store.get("rw_dups_hide") === dupKey();
  box.hidden = hide;
  if (hide) return box.replaceChildren();
  box.className = "dupban";
  const ico = el("span", "dico"); ico.appendChild(icon("i-copy"));
  const t = el("div", "dtext");
  t.append(el("b", null, "I found " + (n === 1 ? "1 possible duplicate" : n + " possible duplicates")),
    el("span", null, "Same file, or the same amount from the same place a few days apart."));
  box.replaceChildren(ico, t, btn("Review", "sm primary", () => openDupReview()),
    btn("Not now", "sm ghost", () => { store.set("rw_dups_hide", dupKey()); dupBanner(); }));
}
function openDupReview() {
  const d = $("dupdlg");
  const head = el("div", "duphead");
  const n = dupCopies();
  const close = el("button", "ibtn");
  close.type = "button"; close.setAttribute("aria-label", "Close"); close.appendChild(icon("i-x"));
  close.onclick = () => d.close();
  const ht = el("div");
  const h3 = el("h3", null, "Possible duplicates"); h3.id = "dup-title";
  ht.append(h3, el("p", null, "I'd keep the oldest of each and move the " + (n === 1 ? "copy" : "copies") + " to the Trash. Nothing moves until you approve, and you can recover them any time."));
  head.append(ht, close);
  const body = el("div", "dupbody");
  S.dups.forEach(g => {
    const grp = el("section", "dgroup");
    grp.appendChild(el("div", "dgh", g.reason === "exact" ? "Identical files" : "Looks like the same document"));
    const cols = el("div", "dcols");
    (g.docs || []).forEach((doc, i) => {
      const c = el("div", "dcol" + (i ? " copy" : " keep"));
      const badge = el("span", "dbadge", i ? "Copy" : "Keep");
      const th = thumbFor(doc);
      const meta = el("dl", "fields");
      [["From", doc.party], ["Amount", money(doc)], ["Dated", doc.date && niceDate(doc.date)], ["File", baseName(doc.path)]]
        .filter(r => r[1]).forEach(([k, v]) => meta.append(el("dt", null, k), el("dd", null, v)));
      const open = btn("Preview", "sm ghost", () => { d.close(); openPreview(doc.path); }, "i-eye");
      c.append(badge, th, el("b", "dctitle", titleOf(doc)), meta, open);
      cols.appendChild(c);
    });
    grp.appendChild(cols);
    body.appendChild(grp);
  });
  const foot = el("div", "row dupfoot");
  foot.append(btn("Cancel", "", () => d.close()),
    btn("Propose moving " + (n === 1 ? "the copy" : "the " + n + " copies") + " to Trash", "primary", () => { d.close(); send("Find duplicates"); }, "i-trash"));
  d.replaceChildren(head, body, foot);
  d.showModal();
}
function renderDocs() {
  const receipts = S.view === "receipts";
  const tree = $("tree"), folders = $("folders");
  const intake = $("intake");
  document.querySelectorAll("[data-layout]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.layout === S.layout)));
  if (S.docs === null) {
    folders.replaceChildren();
    const g = el("div", "grid");
    for (let i = 0; i < 8; i++) g.appendChild(el("div", "sk skcard"));
    tree.replaceChildren(g);
    return;
  }
  let rows = docRows();
  if (receipts) rows = rows.filter(isReceipt);
  const empty = !rows.length && !S.inbox.length && !pendingNames().length;
  $("searchbar").hidden = receipts || !docRows().length;
  if (!$("searchbar").hidden) renderFilters();
  $("tree").classList.toggle("selecting", S.sel.size > 0);
  renderSelBar();
  dupBanner();
  if (!receipts && (S.results !== null || S.searching)) {
    $("doc-toolbar").hidden = true;
    intake.hidden = true;
    tree.replaceChildren(resultsSection());
    return;
  }
  intake.classList.toggle("big", empty && !receipts);
  intake.hidden = (receipts && !empty) || (!receipts && S.sel.size > 0);
  // filter chips: folders in My Documents, merchants in Receipts
  const key = receipts ? (r) => r.party || "Other" : (r) => folderOf(r.path) || r.category || "Other";
  const groups = new Map();
  rows.forEach(r => groups.set(key(r), (groups.get(key(r)) || 0) + 1));
  if (!receipts) (S.landingFolders || []).forEach(k => { if (!groups.has(k)) groups.set(k, 0); });
  let f = receipts ? S.rfilter : S.filter;
  if (f !== "all" && !groups.has(f)) { f = "all"; if (receipts) S.rfilter = f; else S.filter = f; }
  const chip = (name, n) => {
    const b = el("button", "fchip");
    b.type = "button";
    b.dataset.folder = name;
    b.setAttribute("aria-pressed", String(f === name));
    if (name !== "all" && !receipts) { const d = el("span", "dot"); d.style.setProperty("--c", catColor(name)); b.appendChild(d); }
    b.append(document.createTextNode(name === "all" ? "All" : name), el("em", null, String(n)));
    b.onclick = () => { if (receipts) S.rfilter = name; else S.filter = name; renderDocs(); };
    return b;
  };
  folders.replaceChildren(...(groups.size ? [chip("all", rows.length), ...[...groups.keys()].sort().map(k => chip(k, groups.get(k)))] : []));
  $("doc-toolbar").hidden = !groups.size;
  const shown = f === "all" ? rows : rows.filter(r => key(r) === f);
  shown.sort((a, b) => (a.due_date || "9999").localeCompare(b.due_date || "9999") || titleOf(a).localeCompare(titleOf(b)));
  const out = [];
  if ((S.inbox.length || pendingNames().length) && !receipts) out.push(inboxSection());
  if (receipts && rows.length) {
    const vals = shown.filter(r => typeof r.amount_value === "number");
    const cur = new Set(vals.map(r => r.currency || ""));
    if (vals.length && cur.size === 1) {
      const total = money({ amount_value: vals.reduce((s, r) => s + r.amount_value, 0), currency: [...cur][0] || null });
      const h = el("div", "sect-h");
      h.append(el("span", "muted", plural(shown.length, "receipt") + ", " + total + " in total"));
      out.push(h);
    }
  }
  if (shown.length) {
    if (S.layout === "list") {
      const l = el("div", "list");
      const head = el("div", "lrow lhead");
      head.append(el("span"), el("span"), el("span", null, "Document"), el("span", "p", "From"), el("span", "c", "Folder"), el("span", "d", "Due"), el("span", "amt", "Amount"));
      l.appendChild(head);
      shown.forEach(r => l.appendChild(docRow(r)));
      out.push(l);
    } else {
      const g = el("div", "grid");
      shown.forEach(r => g.appendChild(docCard(r)));
      out.push(g);
    }
  } else if (receipts) {
    out.push(emptyState("i-receipt", "No receipts yet", "Snap a receipt or drop one in, then ask me to sort it. Receipts land here with their totals.",
      btn("Snap a receipt", "primary", () => $("camera").click(), "i-camera")));
  } else if (empty) {
    const keep = S.loadingSamples && tree.querySelector(".welcome");
    out.push(keep || welcomeCard(true));
  }
  if (!receipts) { const g = generatedSection(); if (g) out.push(g); }
  tree.replaceChildren(...out);
}
document.querySelectorAll("[data-layout]").forEach(b => b.onclick = () => { S.layout = b.dataset.layout; prefs.set("rw_layout", S.layout); renderDocs(); });

/* ---------- preview pane ---------- */
async function openPreview(path, opts) {
  const row = findDoc(path) || { path, id: null, title: baseName(path) };
  S.pv = { path, id: row.id, row, doc: null, version: null };
  store.set("rw_preview", path);
  const pane = $("preview");
  pane.hidden = false;
  renderPreview();
  renderChips();
  if (S.view === "docs" || S.view === "receipts") renderDocs();
  if (opts && opts.version) S.pv.version = opts.version;
  if (!row.id) refreshActivity();
  if (row.id) {
    try {
      const r = await api("/documents/" + enc(row.id));
      if (S.pv && S.pv.path === path && r.ok && r.data) { S.pv.doc = r.data; renderPreview(); }
    } catch (e) {}
  }
}
function closePreview(silent) {
  S.pv = null;
  store.del("rw_preview");
  $("preview").hidden = true;
  $("preview").replaceChildren();
  if (!silent) { renderChips(); if (S.view === "docs" || S.view === "receipts") renderDocs(); }
}
function actorBadge(a) {
  const map = { you: ["You", "i-user"], ai: ["AI", "i-spark"], restore: ["Restore", "i-restore"] };
  const [t, i] = map[a] || [a || "?", "i-info"];
  const s = el("span", "actor " + (a || ""));
  s.append(icon(i), document.createTextNode(t));
  return s;
}
function viewerFor(path, src) {
  const v = el("div", "viewer");
  if (S.pv.version) {
    const b = el("div", "vbanner");
    b.append(icon("i-history"), document.createTextNode("Viewing the version from " + when(S.pv.version.time)));
    const back = el("button", "linkbtn", "Back to current");
    back.type = "button";
    back.onclick = () => { S.pv.version = null; renderPreview(); };
    b.appendChild(back);
    v.appendChild(b);
  }
  const ext = extOf(path);
  if (isImage(path)) {
    const w = el("div", "imgwrap");
    const img = el("img"); img.src = src; img.alt = titleOf(S.pv.row);
    w.appendChild(img);
    v.appendChild(w);
  } else if (inlineOk(path)) {
    const f = el("iframe");
    f.src = src; f.title = "Preview of " + titleOf(S.pv.row);
    if (ext !== "pdf") f.setAttribute("sandbox", "");
    v.appendChild(f);
  } else {
    const n = el("div", "noview");
    n.append(el("p", null, "I can't show this kind of file here."), dlButton(path, "Download it"));
    v.appendChild(n);
  }
  return v;
}
function renderPreview() {
  const pane = $("preview"), pv = S.pv;
  if (!pv) return;
  const row = pv.row, doc = pv.doc || {};
  const src = pv.version && pv.version.sha ? blobUrl(pv.version.sha, pv.path) : previewUrl(pv.path);
  const top = el("div", "pv-top");
  const close = el("button", "ibtn");
  close.type = "button"; close.setAttribute("aria-label", "Close the preview"); close.appendChild(icon("i-x"));
  close.onclick = () => closePreview();
  const ttl = el("div", "ttl");
  ttl.append(el("b", null, titleOf(row)), el("small", null, [partyOf(row), pv.path.replace(/^filed\//, "")].filter(Boolean).join(" — ")));
  const acts = el("div", "pv-acts");
  if (inlineOk(pv.path)) {
    const o = el("a", "btn sm ghost");
    o.href = src; o.target = "_blank"; o.rel = "noopener";
    o.append(icon("i-ext"), el("span", "lbl", "Open in new tab"));
    acts.appendChild(o);
  }
  const dl = el("a", "btn sm ghost");
  dl.href = /^filed\//.test(pv.path) ? downloadUrl(pv.path) : src; dl.setAttribute("download", "");
  dl.append(icon("i-down"), el("span", "lbl", "Download"));
  acts.appendChild(dl);
  if (/^filed\//.test(pv.path) && !isGenerated(row) && isText(pv.path)) {
    const w = el("button", "btn sm ghost");
    w.type = "button";
    w.append(icon("i-edit"), el("span", "lbl", "Rewrite"));
    w.onclick = () => askRewrite(w, row);
    acts.appendChild(w);
  }
  if (/^filed\//.test(pv.path) && !isGenerated(row)) {
    const t = el("button", "btn sm danger-ghost");
    t.type = "button";
    t.append(icon("i-trash"), el("span", "lbl", "Move to Trash"));
    t.onclick = () => trashFromPreview(t);
    acts.appendChild(t);
  }
  top.append(close, ttl, acts);

  const side = el("div", "side");
  const fields = [["From", row.party], ["Folder", row.category || folderOf(pv.path)], ["Dated", row.date && niceDate(row.date)],
    ["Due", row.due_date && niceDate(row.due_date)], ["Amount", money(row)]].filter(f => f[1]);
  if (fields.length) {
    const s = el("section"); s.appendChild(el("h3", null, "Details"));
    const dl2 = el("dl", "fields");
    fields.forEach(([k, v]) => {
      const dd = el("dd", null, v);
      if (k === "Due") { const i = dueInfo(row.due_date); if (i && i.cls) { dd.textContent = v + " "; dd.appendChild(el("span", "due " + i.cls, i.text)); } }
      dl2.append(el("dt", null, k), dd);
    });
    s.appendChild(dl2);
    side.appendChild(s);
  }
  if (row.summary) { const s = el("section"); s.append(el("h3", null, "What I read"), el("p", "summary", row.summary)); side.appendChild(s); }
  // Versions: each recorded state of this document, newest first.
  const vs = el("section"); vs.appendChild(el("h3", null, "Versions"));
  // Recorded documents get versions from the server; others (drafts) from the event log.
  const vlist = isGenerated(row) ? [] : row.id ? (pv.doc ? (doc.versions || []) : null) : (S.act ? versionsFor(pv.path) : null);
  if (vlist === null) vs.appendChild(el("div", "sk", "")).style.height = "64px";
  else if (!vlist.length) vs.appendChild(el("p", "enote", isGenerated(row) ? "I regenerate this file whenever your documents change." : "No saved versions yet."));
  else {
    const ol = el("ol", "versions");
    vlist.forEach((v, i) => {
      const li = el("li", (pv.version ? pv.version.event_id === v.event_id : i === 0) ? "cur" : "");
      const body = el("div");
      body.appendChild(el("div", "vl", v.label || v.kind));
      const m = el("div", "vm");
      m.append(actorBadge(v.actor), el("span", null, when(v.time)));
      if (i === 0) m.appendChild(el("span", "tag", "Current"));
      body.appendChild(m);
      const r = el("div", "row");
      if (v.sha && inlineOk(v.path) && (i > 0 || pv.version)) {
        r.appendChild(btn(i === 0 ? "Back to current" : "Preview", "sm", () => { S.pv.version = i === 0 ? null : v; renderPreview(); }, "i-eye"));
      }
      if (v.sha && i > 0 && v.sha !== vlist[0].sha) {
        r.appendChild(btn("Compare with current", "sm", () => compareDocs("sha:" + v.sha, pv.path, "Earlier version (" + when(v.time) + ")", "Current version"), "i-compare"));
        const rb = btn("Restore this version", "sm accent-ghost", () => askRestoreVersion(rb, pv.path, v), "i-restore");
        r.appendChild(rb);
      }
      if (r.children.length) body.appendChild(r);
      li.append(el("span", "vd"), body);
      ol.appendChild(li);
    });
    vs.appendChild(ol);
  }
  side.appendChild(vs);
  const rel = (doc.related || []).filter(d => d.path !== pv.path);
  if (row.id && pv.doc) {
    const rs = el("section"); rs.appendChild(el("h3", null, "Related documents"));
    if (!rel.length) rs.appendChild(el("p", "enote", "Nothing else from " + (row.party || "this sender") + " yet."));
    else {
      const ul = el("ul", "related");
      rel.forEach(d => {
        const li = el("li");
        const b = el("button", "relrow");
        b.type = "button";
        const ico = el("span", "ico"); ico.appendChild(icon(isImage(d.path) ? "i-receipt" : "i-docs"));
        const t = el("span", "t");
        t.append(el("b", null, titleOf(d)), el("small", null, [d.party, money(d), d.date && niceDate(d.date)].filter(Boolean).join(", ")));
        b.append(ico, t);
        b.onclick = () => openPreview(d.path);
        li.appendChild(b);
        ul.appendChild(li);
      });
      rs.appendChild(ul);
    }
    side.appendChild(rs);
  }
  const bodyEl = el("div", "pv-body");
  bodyEl.append(viewerFor(pv.path, src), side);
  pane.replaceChildren(top, bodyEl);
}
// A file's states, newest first, followed back through moves (mirrors history.versions).
function versionsFor(path) {
  const out = [];
  let cur = path;
  for (const e of (S.act && S.act.events) || []) {  // newest first
    if (!cur) break;
    const c = (e.changes || []).find(x => x.after === cur);
    if (c) {
      out.push({ event_id: e.id, time: e.time, actor: e.actor, kind: e.kind, label: e.label, path: cur, sha: c.sha_after });
      cur = c.before;
    }
  }
  return out;
}
function askRestoreVersion(anchor, path, v) {
  popover(anchor, {
    text: "Restore this version?", note: "The current file is kept as a version, and this step lands on your timeline.",
    goLabel: "Restore this version", onGo: async () => {
      try {
        const r = (await post("/restore-version", { path, sha: v.sha })).data || {};
        notice(r.reply || "Done.", r.kind !== "restore" || "ok");
        if (S.pv && S.pv.path === path) { S.pv.version = null; openPreview(path); }
        refreshAll();
      } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
    },
  });
}
async function trashFromPreview(anchor) {
  const path = S.pv.path;
  anchor.disabled = true;
  try {
    const r = (await post("/trash-proposal", { paths: [path] })).data || {};
    if (r.kind !== "proposal" || !r.proposal) { notice(r.reply || "I couldn't do that just now.", true); return; }
    const paths = (r.proposal.items || []).map(i => i.path);
    const ok = await confirmDialog({
      title: "Move to Trash?", list: paths, ok: "Move to Trash", danger: true,
      body: "You can recover " + (paths.length === 1 ? "it" : "them") + " from the Trash any time, and this step lands on your timeline.",
    });
    if (!ok) return;
    const c = (await post("/apply", { token: r.proposal.token, item_ids: "all" })).data || {};
    notice(c.reply || "Done.", c.kind !== "applied" || "ok");
    if (c.kind === "applied") { closePreview(); refreshAll(); }
  } catch (e) {
    if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true);
  } finally { anchor.disabled = false; }
}

/* ---------- Rewind History: the tape ---------- */
// Audit (every checkpoint, including abandoned ones) merged with the event log by checkpoint id.
function tapeItems() {
  const act = S.act || { events: [], audit: [] };
  const events = (act.events || []).slice().reverse();  // oldest first
  const byCp = new Map();
  events.forEach(e => { if (e.checkpoint) byCp.set(e.checkpoint, e); });
  const used = new Set();
  const items = (act.audit || []).map(a => {
    const ev = byCp.get(a.id);
    if (ev) used.add(ev.id);
    return Object.assign({}, a, { event: ev || null, t: ts(a.time) }, ev && ev.actor ? { actor: ev.actor } : {});
  });
  events.forEach(e => {
    if (!used.has(e.id)) items.push({ id: null, time: e.time, kind: e.kind, label: e.label, actor: e.actor, abandoned: false, event: e, t: ts(e.time), branch: S.tl.branch || 1 });
  });
  items.sort((a, b) => a.t - b.t);
  const pts = new Map(S.tl.points.map(p => [p.id, p]));
  const audById = new Map(items.filter(i => i.id).map(i => [i.id, i]));
  items.forEach(i => { i.point = i.id && pts.get(i.id) && i.kind !== "mark" ? pts.get(i.id) : null; });
  // a fork point: the new branch keeps the state but not the action that was taken from it
  items.forEach(i => { if (i.point && !i.point.action && !["checkpoint", "demo-start"].includes(i.kind) && (i.branch || 1) !== (S.tl.branch || 1)) i.point = null; });
  // A rewind's mark can take over an action's slot on the timeline; the action is still live.
  S.tl.points.forEach(p => {
    const holder = audById.get(p.id);
    if (!p.action || !holder || holder.kind !== "mark") return;
    const orig = items.filter(i => i.kind === p.kind && i.label === p.action && i.t <= holder.t && !i.point && (i.branch || 1) === (p.branch || 1)).pop();
    if (orig) { orig.point = p; orig.abandoned = false; }
  });
  items.forEach(i => {
    if (i.kind === "mark") {
      const p = i.id && pts.get(i.id);
      i.target = p && !p.action ? p.pos : null;
      i.markLive = !!p;
      if (p) i.abandoned = false;
    } else if (i.kind === "demo-start") {
      i.target = i.id && pts.get(i.id) ? 0 : null;
    } else {
      i.target = i.point ? i.point.pos + 1 : null;
    }
  });
  const demos = items.filter(i => i.kind === "demo-start");
  if (demos.length) demos[demos.length - 1].demoLatest = true;
  demos.forEach(d => { d.abandoned = false; });
  // a step on another branch: still there (switch to it), just not on the path you're on
  items.forEach(i => {
    i.branch = i.branch || 1;
    i.other = !i.abandoned && !["start", "demo-start"].includes(i.kind) && !i.point && !(i.kind === "mark" && i.markLive);
  });
  return items;
}
function nodeFor(i) {
  const n = el("span", "node");
  if (i.kind === "start") n.appendChild(icon("i-start"));
  else if (i.kind === "checkpoint" || i.kind === "demo-start") { n.classList.add("flag"); n.appendChild(icon("i-flag")); }
  else if (i.actor === "restore" || i.kind === "mark" || i.kind === "revert") { n.classList.add("restore"); n.appendChild(icon(i.kind === "revert" ? "i-undo" : "i-restore")); }
  else if (i.actor === "ai") { n.classList.add("ai"); n.appendChild(icon("i-spark")); }
  else { n.classList.add("you"); n.appendChild(icon("i-user")); }
  return n;
}
const KIND_WORD = { upload: "Upload", sort: "Sort", organise: "Sort", draft: "Draft", create: "New file", calendar: "Calendar", edit: "Edit", trash: "Trash", delete: "Trash",
  recover: "Recover", purge: "Empty trash", checkpoint: "Checkpoint", "restore-files": "Put back", move: "Move", rename: "Rename", revert: "Revert", mark: "Rewind", "demo-start": "Start" };
function changeRow(c, kind) {
  const li = el("li", "chg");
  const k = el("span", "k");
  const pth = el("span", "pth");
  const short = (p) => (p || "").replace(/^(filed|inbox)\//, "").replace(/^trash\/[^/]+\//, "Trash/");
  let ico = "i-edit";
  if (!c.before && c.after) { k.classList.add("add"); ico = "i-plus"; pth.textContent = short(c.after); }
  else if (c.before && !c.after) { k.classList.add("del"); ico = "i-x"; pth.appendChild(el("s", null, short(c.before))); }
  else if (c.before !== c.after) {
    const toTrash = /^trash\//.test(c.after || "");
    k.classList.add(toTrash ? "del" : "mv"); ico = toTrash ? "i-trash" : "i-arrow";
    pth.append(document.createTextNode(short(c.before)), el("span", "to", "→"), document.createTextNode(short(c.after)));
  } else pth.textContent = short(c.after);
  k.appendChild(icon(ico));
  pth.title = [c.before, c.after].filter(Boolean).join(" → ");
  const lk = el("span", "lk");
  const link = (label, sha, path) => {
    const b = el("button", "mini");
    b.type = "button";
    b.append(icon("i-eye"), document.createTextNode(label));
    b.onclick = (e) => { e.stopPropagation(); openBlob(sha, path, label); };
    return b;
  };
  if (kind === "purge") { li.append(k, pth, lk); return li; }
  if (c.sha_before && c.before && inlineOk(c.before) && (c.sha_before !== c.sha_after || !c.after)) lk.appendChild(link("Before", c.sha_before, c.before));
  if (c.sha_after && c.after && inlineOk(c.after)) lk.appendChild(link(c.sha_before && c.sha_before !== c.sha_after ? "After" : "Preview", c.sha_after, c.after));
  li.append(k, pth, lk);
  return li;
}
function openBlob(sha, path, label) {
  const doc = findDoc(path);
  const row = doc || { path, id: null, title: pretty(baseName(path)).main };
  S.pv = { path, id: row.id, row, doc: null, version: { sha, event_id: null, time: null, label } };
  $("preview").hidden = false;
  renderPreview();
  const b = $("preview").querySelector(".vbanner");
  if (b) b.firstChild.nextSibling.textContent = "Viewing the file as it was " + (label === "Before" ? "before" : "after") + " this step";
  if (doc && doc.id) api("/documents/" + enc(doc.id)).then(r => { if (S.pv && S.pv.path === path && r.ok) { S.pv.doc = r.data; renderPreview(); fixBanner(label); } }).catch(() => {});
}
function fixBanner(label) {
  const b = $("preview").querySelector(".vbanner");
  if (b && !S.pv.version.time) b.firstChild.nextSibling.textContent = "Viewing the file as it was " + (label === "Before" ? "before" : "after") + " this step";
}
function restoreButton(i, anchorText, cls) {
  const p = pointAt(i.target);
  if (!p) return null;
  const b = btn(anchorText || "Restore to here", cls || "sm accent-ghost restore-btn", null, "i-restore");
  b.onclick = (e) => {
    e.stopPropagation();
    const back = i.target < S.tl.current;
    // the same words the server will use when it makes this exact jump
    const w = whereText(i.target, back);
    const text = i.target === 0 ? "Rewind to the start?"
      : /your checkpoint/.test(w) ? (back ? "Rewind " : "Go ") + w.replace(/^(back|forward) /, back ? "" : "forward ") + "?"
      : (back ? "Rewind to " : "Go forward to ") + "after “" + (i.point ? i.point.action : i.label) + "”?";
    popover(b, {
      text,
      note: "Nothing is lost: where you are now stays on the timeline.",
      goLabel: "Restore", onGo: () => travel(p.pos, p.id),
    });
  };
  return b;
}
const itemKey = (i) => i.kind === "start" ? "start" : i.id || (i.event && i.event.id);
const itemLabel = (i) => i.kind === "start" ? "The beginning" : i.kind === "mark" ? "You rewound time" : i.kind === "demo-start" ? "Start" : (i.label || KIND_WORD[i.kind] || i.kind);
function itemKindWord(i) {
  if (i.kind === "checkpoint") return "Checkpoint";
  // the event knows best what happened; the checkpoint kind is the fallback
  const k = i.event ? (i.event.meta && i.event.meta.restored_from ? "version" : i.event.kind) : i.kind;
  return k === "version" ? "Version restore" : KIND_WORD[k] || k;
}
const itemActor = (i) => i.kind === "mark" ? "restore" : i.kind === "demo-start" || i.kind === "start" ? "you" : i.actor;
function entryLi(i, ahead) {
  const key = itemKey(i);
  const sel = S.hsel === key;
  const li = el("li", "ev" + (ahead ? " ahead" : "") + (sel ? " sel" : "") + (i.other ? " other" : ""));
  const time = el("time", null, i.kind === "start" ? "" : hm(i.time));
  time.dateTime = i.time || "";
  const card = el("div", "ecard");
  const head = el("div", "ehead");
  head.setAttribute("role", "button");
  head.tabIndex = 0;
  head.setAttribute("aria-pressed", String(sel));
  const txt = el("div", "etext");
  txt.appendChild(el("div", "elabel", itemLabel(i)));
  const meta = el("div", "emeta");
  if (i.kind === "start") meta.appendChild(el("span", null, "Before any changes"));
  else {
    meta.appendChild(actorBadge(itemActor(i)));
    if (i.kind === "checkpoint") meta.appendChild(el("span", "tag cp", "Checkpoint"));
    else meta.appendChild(el("span", null, itemKindWord(i)));
    const n = i.event ? (i.event.changes || []).length : 0;
    if (n) meta.appendChild(el("span", null, plural(n, "file")));
    if (ahead && i.target != null && i.kind !== "mark") meta.appendChild(el("span", "tag", "Undone"));
    if (i.other) {
      const bt = el("span", "tag btag", "On " + branchName(i.branch));
      bt.style.setProperty("--c", laneColor(i.branch));
      bt.prepend(el("i"));
      meta.appendChild(bt);
    }
    if (i.event && S.revertedIds.has(i.event.id)) meta.appendChild(el("span", "tag rv", "Rewound"));
    meta.appendChild(el("span", "t-m", hm(i.time)));
  }
  txt.appendChild(meta);
  head.append(txt);
  card.appendChild(head);
  const pick = () => {
    S.hsel = phone() && sel ? null : key;
    S.hselAuto = false;
    renderTape();
    if (!phone()) $("hist-detail").querySelector(".hd-title")?.focus({ preventScroll: true });
  };
  head.onclick = pick;
  head.onkeydown = (e) => {
    if ((e.key === "Enter" || e.key === " ") && e.target === head) { e.preventDefault(); pick(); }
    else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const all = [...$("tape").querySelectorAll(".ehead")];
      const n = all[all.indexOf(head) + (e.key === "ArrowDown" ? 1 : -1)];
      if (n) n.focus();
    }
  };
  if (sel && phone()) card.appendChild(detailFor(i, ahead, true));
  li.append(time, nodeFor(i), card);
  li._item = i;
  return li;
}
// The selected checkpoint: what it was, what changed, and the ways back to it.
function detailFor(i, ahead, inline) {
  const box = el("div", "hd" + (inline ? " inline" : ""));
  const isNow = i.target != null && i.target === S.tl.current && i.kind !== "mark";
  if (!inline) {
    const top = el("div", "hd-top");
    if (i.kind !== "start") top.appendChild(actorBadge(itemActor(i)));
    top.appendChild(el("span", "tag", i.kind === "start" ? "Start" : itemKindWord(i)));
    if (isNow) { const c = el("span", "herechip"); c.append(el("i"), document.createTextNode("You are here")); top.appendChild(c); }
    box.appendChild(top);
    const h = el("h3", "hd-title", (i.kind === "start" || !i.time ? "" : hm(i.time) + ": ") + itemLabel(i));
    h.tabIndex = -1;
    box.appendChild(h);
    if (i.time) box.appendChild(el("p", "hd-when", dayLabel(ts(i.time)) + ", " + new Date(ts(i.time)).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" })));
  }
  let sub = "";
  if (i.kind === "start") sub = "Before any changes. Every later step stays on the timeline if you go back here.";
  else if (i.kind === "mark") sub = "You travelled to an earlier point. I saved where you were first, so you can still go forward again.";
  else if (i.other) sub = "This step is on “" + branchName(i.branch) + "”, a different path from the one you're on. Switch to it to see your files that way; where you are now stays on its own branch.";
  else if (i.kind === "checkpoint" || i.kind === "demo-start") sub = "A named point on your timeline. No files changed.";
  else if (ahead) sub = "This step is undone. Restore to it to bring its changes back.";
  else if (isNow) sub = "The latest step: your files look exactly like this right now.";
  else if (i.target != null) sub = "Restoring brings every file back to how it was right after this step. Later steps stay on the timeline.";
  if (sub) box.appendChild(el("p", "hd-sub", sub));
  const ch = i.event ? i.event.changes || [] : [];
  if (ch.length) {
    box.appendChild(el("h4", "hd-h", "What changed" + (ch.length > 1 ? " · " + plural(ch.length, "file") : "")));
    const cards = el("div", "bacs");
    const FULL = 3;
    ch.slice(0, FULL).forEach((c, n) => cards.appendChild(compareChange(c, i.kind, n === 0 && ch.length === 1)));
    box.appendChild(cards);
    if (ch.length > FULL) {
      const det = el("details", "bmore");
      det.appendChild(el("summary", null, "And " + plural(ch.length - FULL, "more file")));
      const ul = el("ul", "changes");
      ch.slice(FULL).forEach(c => ul.appendChild(changeRow(c, i.kind)));
      det.appendChild(ul);
      box.appendChild(det);
    }
  } else if (!["start", "mark", "checkpoint", "demo-start"].includes(i.kind) && !ahead) {
    box.appendChild(el("p", "enote", "No file changes were recorded for this step."));
  }
  const acts = el("div", "hd-acts");
  if (i.kind === "demo-start" && i.demoLatest && i.target == null) {
    const b = btn("Reset to here", "primary", (e) => { e.stopPropagation(); askReset(b); }, "i-start");
    acts.appendChild(b);
  } else if (i.other) {
    const b = branchOf(i.branch);
    if (b && !b.current) { const sw = btn("Switch to this branch", "primary", () => switchBranch(b), "i-branch"); sw.title = "Switch to “" + b.name + "”"; acts.appendChild(sw); }
  } else if (i.target != null && i.kind !== "mark" && !isNow) {
    const b = restoreButton(i, i.kind === "start" ? "Restore to the beginning" : "Restore this checkpoint", "primary");
    if (b) acts.appendChild(b);
  }
  if (!i.other && i.target != null && i.target < S.tl.current && i.kind !== "mark" && pointAt(i.target)) {
    const label = i.kind === "start" ? "" : (i.point ? i.point.action : i.label) || itemLabel(i);
    const nb = btn("Try a different path from here", "branch-btn-a", (e) => { e.stopPropagation(); askNewBranch(nb, i.target, label); }, "i-branch");
    nb.title = "Go back to this point on a new branch. Where you are now is kept.";
    acts.appendChild(nb);
  }
  const ev = i.event;
  if (ev && ev.actor === "ai" && !ahead && !i.abandoned && !i.other && !["revert", "purge", "checkpoint"].includes(ev.kind)
      && !S.revertedIds.has(ev.id) && (ev.changes || []).length) {
    const rb = btn("Rewind this", "rewind-btn", (e) => { e.stopPropagation(); askRevert(rb, ev); }, "i-undo");
    rb.title = "Reverse only this step's changes";
    acts.appendChild(rb);
  }
  if (ev && !ahead && !i.other && aiRun().includes(ev.id) && aiRun().length > 1) {
    const wr = btn("Rewind this whole run", "rewind-btn", (e) => { e.stopPropagation(); askGlobalRewind(wr); }, "i-recover");
    wr.title = "Reverse all " + aiRun().length + " steps of the AI's latest run, as one step";
    acts.appendChild(wr);
  }
  if (acts.children.length) box.appendChild(acts);
  return box;
}
function askRevert(anchor, ev) {
  popover(anchor, {
    text: "Rewind just “" + ev.label + "”?",
    note: "I'll reverse only this step's changes. Everything after it stays, and the rewind itself lands on your timeline.",
    goLabel: "Rewind this", onGo: async () => {
      try {
        const r = (await post("/revert", { event_id: ev.id })).data || {};
        notice(r.reply || "Done.", r.kind !== "revert" || "ok");
        if (r.kind === "revert") say(r.reply);
        refreshAll();
      } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
    },
  });
}
function branchLi(group) {
  const li = el("li", "branch");
  const box = el("div", "branch-box");
  const h = el("div", "branch-h");
  h.append(icon("i-history"), document.createTextNode("From an earlier timeline. " + (group.length === 1 ? "This step was" : "These " + group.length + " steps were") + " replaced when you rewound and carried on."));
  box.appendChild(h);
  group.slice().forEach(i => {
    const r = el("div", "brow");
    const label = i.kind === "mark" ? "You rewound time" : (i.label || KIND_WORD[i.kind] || i.kind);
    const t = el("time", null, hm(i.time));
    const bl = el("span", "bl", label);
    bl.appendChild(actorBadge(i.kind === "mark" ? "restore" : i.actor));
    r.append(t, el("span", "bn"), bl);
    r.title = "From an earlier timeline: " + label;
    box.appendChild(r);
  });
  li.appendChild(box);
  return li;
}
function renderTape(landed) {
  const tape = $("tape"), det = $("hist-detail");
  if (!S.act) {
    tape.replaceChildren(...Array.from({ length: 5 }, () => { const l = el("li"); l.appendChild(el("div", "sk skrow")); return l; }));
    det.replaceChildren(el("div", "sk skdet"));
    return;
  }
  // a group rewind lists every event it reversed
  S.revertedIds = revertedSet();
  const items = tapeItems().reverse();  // newest first
  const cur = S.tl.current;
  if (!items.length) {
    tape.replaceChildren(emptyState("i-history", "Your timeline is empty", "Every step I take, and every step you take, will appear here. Add some documents to begin.",
      btn("Add documents", "primary", () => { setView("docs"); $("picker").click(); }, "i-upload")));
    det.replaceChildren();
    det.hidden = true;
    return;
  }
  det.hidden = phone();
  const out = [];
  // The playhead sits just below the newest step you can still redo (an undone action);
  // with nothing to redo it is at the top. Rewind markers are past events, never "ahead".
  let lastAhead = -1;
  items.forEach((i, idx) => { if (!i.abandoned && i.kind !== "mark" && i.target != null && i.target > cur) lastAhead = idx; });
  const hereAt = lastAhead + 1;
  const start = { kind: "start", target: pointAt(0) ? 0 : null, time: null, actor: "you", event: null };
  const live = items.filter(i => !i.abandoned);
  const keys = new Set([...live.map(itemKey), "start"]);
  // until you pick one, the selection follows "you are here"
  if (!phone() && (S.hselAuto || !S.hsel || !keys.has(S.hsel))) {
    const atHere = live.find(i => items.indexOf(i) >= hereAt && !i.other);
    S.hsel = atHere ? itemKey(atHere) : "start";
    S.hselAuto = true;
  }
  let lastDay = null, group = [];
  const flush = () => { if (group.length) { out.push(branchLi(group)); group = []; } };
  const playhead = () => {
    const li = el("li", "playhead" + (landed ? " landed" : ""));
    const ph = el("div", "ph");
    const tag = el("span", "ph-tag");
    tag.append(document.createTextNode("You are here"), el("span", null, "Step " + cur));
    tag.lastChild.style.opacity = ".75";
    ph.append(el("span", "ph-l", "Now"), el("span", "ph-dot"), tag);
    li.appendChild(ph);
    return li;
  };
  let passed = false, selItem = null, selAhead = false, runShown = false;
  const run = new Set(aiRun());
  items.forEach((i, idx) => {
    if (idx === hereAt && !passed) { flush(); out.push(playhead()); passed = true; }
    const d = dayLabel(i.t || Date.now());
    if (i.abandoned) { group.push(i); return; }
    flush();
    if (d !== lastDay) { const dl = el("li", "day" + (passed ? "" : " ahead")); dl.appendChild(el("span", null, d)); out.push(dl); lastDay = d; }
    if (!runShown && passed && i.event && run.has(i.event.id)) { out.push(runBar(run.size)); runShown = true; }
    if (itemKey(i) === S.hsel) { selItem = i; selAhead = !passed; }
    out.push(entryLi(i, !passed));
  });
  flush();
  if (!passed) out.push(playhead());
  // the beginning: before any changes
  if (S.hsel === "start") selItem = start;
  out.push(entryLi(start, false));
  tape.replaceChildren(...out);
  const lis = [...tape.children];
  if (lis.length) { lis[0].classList.add("first"); lis[lis.length - 1].classList.add("last"); }
  // more than one branch: git-style lanes, one coloured rail per branch
  const rows = lis.map(li => ({ li, item: li._item || null }));
  const L = laneLayout(rows);
  tape.classList.toggle("laned", !!L);
  tape.style.setProperty("--lx", L ? ((L.n - 1) * 18) + "px" : "0px");
  if (L) paintLanes(rows, L, S.tl.branch || 1, lis.findIndex(li => li.classList.contains("playhead")));
  const legend = laneLegend();
  const head = $("history").querySelector(".lanelegend");
  if (head) head.remove();
  if (legend) $("history").querySelector(".vh").before(legend);
  if (!phone()) {
    // announce the detail only when you pick another step, not on every refresh
    const picked = S.hselAnnounced !== S.hsel;
    det.setAttribute("aria-live", picked && !S.hselAuto ? "polite" : "off");
    S.hselAnnounced = S.hsel;
    const keepScroll = picked ? 0 : det.scrollTop;
    det.replaceChildren(...(selItem ? [detailFor(selItem, selAhead)] : []));
    if (picked && det.firstChild) det.firstChild.classList.add("enter");  // animate a new pick, not a refresh
    det.scrollTop = keepScroll;
  }
  if (landed) tape.querySelector(".playhead")?.scrollIntoView({ block: "center", behavior: reduced ? "auto" : "smooth" });
}
$("save-cp").onclick = () => popover($("save-cp"), {
  text: "Save a checkpoint", note: "A named point you can come back to. No files change.", input: "Name, e.g. Before taxes",
  goLabel: "Save checkpoint", onGo: async (name) => {
    try {
      const r = (await post("/checkpoint", { name: (name || "").trim() })).data || {};
      notice(r.reply || "Saved.", r.kind === "error" || r.kind === "busy" || "ok");
      refreshAll();
    } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
  },
});

/* ---------- Trash ---------- */
function renderTrash() {
  const box = $("trash-list");
  const items = S.trash;
  $("empty-trash").disabled = !(items && items.length);
  if (items === null) { box.replaceChildren(...Array.from({ length: 3 }, () => el("div", "sk skrow"))); box.querySelectorAll(".skrow").forEach(s => s.style.marginLeft = "0"); return; }
  if (!items.length) {
    box.replaceChildren(emptyState("i-trash", "Trash is empty", "Documents you delete wait here until you empty the Trash. Ask me to delete something, or use Move to Trash on a document."));
    return;
  }
  const list = el("div", "list");
  items.forEach(it => {
    const r = el("div", "trow");
    const ico = el("span", "ico"); ico.appendChild(icon(isImage(it.trash_path) ? "i-receipt" : "i-docs"));
    const t = el("div", "t");
    t.append(el("b", null, it.title || baseName(it.trash_path)), el("small", null, "From " + (it.original || "").replace(/^filed\//, "")));
    const tm = el("time", null, when(it.time));
    const pv = el("button", "ibtn");
    pv.type = "button"; pv.setAttribute("aria-label", "Preview " + (it.title || "")); pv.appendChild(icon("i-eye"));
    pv.onclick = () => openPreview(it.trash_path);
    if (!inlineOk(it.trash_path)) pv.hidden = true;
    const rec = btn("Recover", "sm", async () => {
      rec.disabled = true;
      try {
        const res = (await post("/recover", { trash_path: it.trash_path })).data || {};
        notice(res.reply || "Done.", res.kind === "error" || res.kind === "busy");
        refreshAll();
      } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
      rec.disabled = false;
    }, "i-recover");
    r.append(ico, t, tm, pv, rec);
    list.appendChild(r);
  });
  box.replaceChildren(list);
}
$("empty-trash").onclick = async () => {
  const n = (S.trash || []).length;
  const ok = await confirmDialog({
    title: "Empty the Trash?", ok: "Empty trash", danger: true,
    body: plural(n, "document") + " will leave the Trash; you can still rewind the timeline to before this step.",
  });
  if (!ok) return;
  try {
    const r = (await post("/trash/empty", { confirm: true })).data || {};
    notice(r.reply || "Done.", r.kind === "error" || r.kind === "busy");
    refreshAll();
  } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
};

/* ---------- Overview ---------- */
function renderOverview() {
  const box = $("overview");
  if (S.docs === null) {
    box.replaceChildren(el("div", "sk", "")); box.firstChild.style.height = "120px";
    return;
  }
  const rows = docRows();
  if (!rows.length && !S.inbox.length && !pendingNames().length) {
    if (!(S.loadingSamples && box.querySelector(".welcome"))) box.replaceChildren(welcomeCard(false));
    return;
  }
  const dated = rows.filter(r => dueInfo(r.due_date)).map(r => ({ r, i: dueInfo(r.due_date) })).sort((a, b) => a.i.days - b.i.days);
  const overdue = dated.filter(d => d.i.days < 0).length;
  const soon = dated.filter(d => d.i.days >= 0 && d.i.days <= 14).length;
  const hero = el("div", "ov-hero");
  const left = el("div");
  let head, sub;
  if (!rows.length && !S.inbox.length) { head = "Let's get your paperwork in order."; sub = "Drop in bills, letters and receipts. I'll sort them, track what's due, and every change I make stays reversible."; }
  else if (!rows.length) { head = plural(S.inbox.length, "document") + " waiting to be sorted."; sub = "Ask me to sort them. You'll see each one land, and you can rewind the whole sort in one click."; }
  else if (soon && !overdue) { head = (soon === 1 ? "One thing needs" : soon + " things need") + " you in the next two weeks."; sub = "Nothing is overdue."; }
  else if (overdue && !soon) { head = overdue === 1 ? "One thing is overdue." : overdue + " things are overdue."; sub = "Nothing else is due in the next two weeks."; }
  else if (overdue && soon) { head = (overdue + soon) + " things need your attention."; sub = (overdue === 1 ? "One is" : overdue + " are") + " already overdue, and " + soon + " more " + (soon === 1 ? "is" : "are") + " due in the next two weeks."; }
  else { head = "Nothing urgent. Your paperwork is in order."; sub = "I'll flag anything that comes due."; }
  left.append(el("h2", null, head), el("p", "lede", sub));
  hero.appendChild(left);
  if (rows.length || S.inbox.length) {
    const stats = el("div", "stats");
    const stat = (n, label, cls) => { const s = el("div", "stat " + (cls || "")); s.append(el("b", null, String(n)), el("span", null, label)); return s; };
    stats.append(stat(rows.length, "Documents"), stat(soon, "Due in 14 days"), stat(overdue, "Overdue", overdue ? "alert" : ""), stat(S.tl.current, "Steps taken"));
    hero.appendChild(stats);
  } else {
    hero.appendChild(btn("Add documents", "primary", () => { setView("docs"); $("picker").click(); }, "i-upload"));
  }
  const sections = [];
  // Reminders: what's due in the next 30 days, overdue first.
  const ups = S.ov ? (S.ov.upcoming || []) : null;
  const rem = el("section", "sect");
  const rh = el("div", "sect-h"); rh.appendChild(el("h2", null, "Reminders"));
  rem.appendChild(rh);
  if (ups === null) rem.appendChild(el("div", "sk")).style.height = "112px";
  else if (!ups.length) rem.appendChild(emptyState("i-cal", "Nothing due in the next 30 days", "When I find a due date in a document, a reminder shows up here."));
  else {
    const g = el("div", "rems");
    ups.forEach(u => {
      const d = findDoc(u.path) || {};
      const late = u.days_left < 0, today = u.days_left === 0;
      const c = el("div", "rem" + (late ? " late" : u.days_left <= 7 ? " soon" : ""));
      const big = el("div", "rbig");
      big.append(el("b", null, today ? "Today" : String(Math.abs(u.days_left))), el("span", null, today ? "due" : late ? (Math.abs(u.days_left) === 1 ? "day overdue" : "days overdue") : (u.days_left === 1 ? "day left" : "days left")));
      const who = d.party ? d.party + " " : "";
      const what = (u.title || "document").toLowerCase();
      const line = late ? "Your " + who + what + " was due " + plural(-u.days_left, "day") + " ago"
        : today ? "Your " + who + what + " is due today" : "Your " + who + what + " is due in " + plural(u.days_left, "day");
      const t = el("div", "rtext");
      t.append(el("p", null, line), el("small", null, [niceDate(u.due_date), u.amount || money(d)].filter(Boolean).join(", ")));
      c.append(big, t);
      if (u.path) openable(c, Object.assign({ path: u.path, title: u.title }, d));
      g.appendChild(c);
    });
    rem.appendChild(g);
  }
  sections.push(rem);
  const cols = el("div", "ov-cols");
  // Totals per category: one measure, one hue, labels and values written out (no legend needed).
  const tot = el("section");
  const th = el("div", "sect-h"); th.appendChild(el("h2", null, "Totals by category"));
  tot.appendChild(th);
  const totals = S.ov ? (S.ov.totals || []) : null;
  if (totals === null) tot.appendChild(el("div", "sk")).style.height = "160px";
  else if (!totals.length) tot.appendChild(emptyState("i-receipt", "No amounts yet", "Bills, receipts and contracts with an amount add up here."));
  else {
    const byCur = new Map();
    totals.forEach(t => { const k = t.currency || ""; if (!byCur.has(k)) byCur.set(k, []); byCur.get(k).push(t); });
    byCur.forEach((list, cur) => {
      const max = Math.max(...list.map(t => t.total)) || 1;
      const bars = el("div", "bars");
      bars.setAttribute("role", "list");
      if (byCur.size > 1) bars.appendChild(el("div", "bcur", cur || "No currency"));
      list.slice().sort((a, b) => b.total - a.total).forEach(t => {
        const n = (S.ov.counts && S.ov.counts.by_category && S.ov.counts.by_category[t.category]) || 0;
        const val = money({ amount_value: t.total, currency: cur || null });
        const r = el("button", "cbar");
        r.type = "button";
        r.setAttribute("role", "listitem");
        r.title = t.category + ": " + val + (n ? " across " + plural(n, "document") : "");
        const lab = el("span", "blab"); lab.append(el("b", null, t.category), el("small", null, n ? plural(n, "doc") : ""));
        const track = el("span", "btrack");
        const fill = el("span", "bfill"); fill.style.width = Math.max(3, (t.total / max) * 100) + "%";
        track.appendChild(fill);
        r.append(lab, track, el("span", "bval", val));
        r.onclick = () => { S.filter = t.category; setView("docs"); };
        bars.appendChild(r);
      });
      tot.appendChild(bars);
    });
  }
  // Recent activity with who did it.
  const rec = el("section");
  const rch = el("div", "sect-h");
  const all = el("button", "linkbtn", "Open Rewind History");
  all.type = "button"; all.onclick = () => setView("history");
  rch.append(el("h2", null, "Recent activity"), el("span", "grow"), all);
  rec.appendChild(rch);
  const evs = S.ov ? (S.ov.recent || []) : (S.act ? (S.act.events || []).slice(0, 5) : null);
  if (evs === null) rec.appendChild(el("div", "sk")).style.height = "180px";
  else if (evs.length) {
    const ul = el("ul", "ulist");
    evs.forEach(e => {
      const li = el("li");
      const b = el("button", "urow");
      b.type = "button";
      const t = el("span", "t");
      t.append(document.createTextNode(e.label || e.kind), el("small", null, plural((e.changes || []).length, "file")));
      b.append(actorBadge(e.actor), t, el("time", null, when(e.time)));
      b.onclick = () => { S.hsel = e.checkpoint || e.id; S.hselAuto = false; setView("history"); };
      li.appendChild(b);
      ul.appendChild(li);
    });
    rec.appendChild(ul);
  } else rec.appendChild(emptyState("i-history", "Nothing yet", "Each step I take shows up here, and you can undo any of them."));
  cols.append(tot, rec);
  sections.push(cols);
  box.replaceChildren(hero, ...sections);
}

/* ---------- Settings ---------- */
function themeMode() { const t = prefs.get("rw_theme"); return t === "light" || t === "dark" ? t : "system"; }
const darkMq = matchMedia("(prefers-color-scheme: dark)");
function effectiveTheme() { const m = themeMode(); return m === "system" ? (darkMq.matches ? "dark" : "light") : m; }
function setTheme(m) {
  if (m === "system") { prefs.del("rw_theme"); delete document.documentElement.dataset.theme; }
  else { prefs.set("rw_theme", m); document.documentElement.dataset.theme = m; }
  renderSettings();
}
function renderSettings() {
  document.querySelectorAll("[data-theme-set]").forEach(b => b.setAttribute("aria-checked", String(b.dataset.themeSet === themeMode())));
  const next = effectiveTheme() === "dark" ? "light" : "dark";
  const tb = $("theme-toggle");
  tb.setAttribute("aria-label", "Switch to " + next + " mode");
  tb.title = "Switch to " + next + " mode";
}
document.querySelectorAll("[data-theme-set]").forEach(b => b.onclick = () => setTheme(b.dataset.themeSet));
$("theme-toggle").onclick = () => {
  const tb = $("theme-toggle");
  tb.classList.remove("flip"); void tb.offsetWidth; tb.classList.add("flip");
  setTheme(effectiveTheme() === "dark" ? "light" : "dark");
};
darkMq.addEventListener?.("change", renderSettings);
renderSettings();

/* ---------- live sorting ---------- */
const flights = [];
let flying = false;
function queueFlight(e) { flights.push(e); if (!flying) nextFlight(); }
function nextFlight() {
  const e = flights.shift();
  if (!e) { flying = false; return; }
  flying = true;
  const folder = folderOf(e.to || "") || "Other";
  const card = document.querySelector(`#tree .icard[data-name="${CSS.escape(e.doc)}"]`);
  const land = () => {
    S.reading.delete(e.doc);
    S.inbox = S.inbox.filter(n => n !== e.doc);
    if (e.to) S.fresh.add(e.to);
    card?.remove();
    const left = document.querySelectorAll("#inbox-shelf .icard").length;
    const cnt = document.querySelector("#inbox-shelf .sect-h .muted");
    if (cnt) cnt.textContent = plural(left, "file") + " waiting to be sorted";
    const chip = document.querySelector(`#folders .fchip[data-folder="${CSS.escape(folder)}"]`);
    if (chip) {
      chip.classList.remove("bump"); void chip.offsetWidth; chip.classList.add("bump");
      if (S.replaying) {
        [chip, document.querySelector('#folders .fchip[data-folder="all"]')].forEach(c => {
          const em = c && c.querySelector("em");
          if (em) em.textContent = String((parseInt(em.textContent, 10) || 0) + 1);
        });
      }
    }
    refreshDocsSoon();
    setTimeout(nextFlight, 90);
  };
  const visible = card && card.offsetParent && !reduced;
  if (!visible) { land(); return; }
  const shown = (x) => { if (!x) return null; const r = x.getBoundingClientRect(); return r.width && r.height ? x : null; };
  const target = shown(document.querySelector(`#folders .fchip[data-folder="${CSS.escape(folder)}"]`))
    || shown(document.querySelector("#tree .grid, #tree .list"))
    || shown(document.querySelector('.nav-item[data-view="docs"]'))
    || shown(document.querySelector('.tab[data-view="docs"]'));
  if (!target) { land(); return; }
  const from = card.getBoundingClientRect(), to = target.getBoundingClientRect();
  const fly = card.cloneNode(true);
  fly.classList.remove("reading");
  fly.querySelector(".st").textContent = "";
  fly.classList.add("flyer");
  Object.assign(fly.style, { left: from.left + "px", top: from.top + "px", width: from.width + "px" });
  document.body.appendChild(fly);
  card.style.visibility = "hidden";
  const dx = to.left + 16 - from.left, dy = to.top - from.top;
  const anim = fly.animate([
    { transform: "translate(0,0) rotate(0) scale(1)", opacity: 1 },
    { transform: `translate(${dx * .5}px, ${dy * .5 - 30}px) rotate(-4deg) scale(.85)`, opacity: 1, offset: .55 },
    { transform: `translate(${dx}px, ${dy}px) rotate(2deg) scale(.4)`, opacity: 0 },
  ], { duration: 540, easing: "cubic-bezier(.5,0,.3,1)" });
  anim.onfinish = () => { fly.remove(); land(); };
}
function watchJob() {
  if (jobPoll) return;
  S.running = true;
  renderChips();
  if (S.view === "docs") renderDocs();
  let seen = 0, applied = false;
  jobPoll = setInterval(async () => {
    if (S.applying) applied = true;
    let s;
    try { s = (await api("/status")).data; } catch (e) { return; }
    if (!s) return;
    const ev = s.events || [];
    if (ev.length < seen) seen = 0;
    ev.slice(seen).forEach(e => {
      if (e.stage === "reading") {
        S.reading.add(e.doc);
        const c = document.querySelector(`#tree .icard[data-name="${CSS.escape(e.doc)}"]`);
        if (c) { c.classList.add("reading"); c.querySelector(".st").textContent = "reading"; }
      } else if (e.stage === "done") {
        S.reading.delete(e.doc);
        const c = document.querySelector(`#tree .icard[data-name="${CSS.escape(e.doc)}"]`);
        if (c) { c.classList.remove("reading"); c.querySelector(".st").textContent = "read"; }
      } else queueFlight(e);
    });
    seen = ev.length;
    if (s.state === "running") return;
    clearInterval(jobPoll); jobPoll = null;
    const finish = () => {
      if (flying || flights.length) return setTimeout(finish, 150);
      S.running = false;
      S.reading.clear();
      log.querySelectorAll(".msg.busy").forEach(m => m.remove());
      if (s.state === "rolled_back") { say(s.reply, "error"); startRewind(Date.now(), s.reply); return; }
      if (s.state === "proposal" && s.proposal) { showProposal(s.proposal, s.reply); refreshAll(); return; }
      if (s.reply && !S.applying && !applied) say(s.reply, s.state === "error" ? "error" : "");
      refreshAll();
    };
    finish();
  }, 500);
}

/* ---------- uploads ---------- */
// POST with upload progress (fetch can't report it). Resolves like api().
function sendWithProgress(path, body, onProgress) {
  return new Promise((resolve, reject) => {
    const x = new XMLHttpRequest();
    x.open("POST", path);
    x.responseType = "text";
    x.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    x.onload = () => {
      let data = null;
      try { data = JSON.parse(x.responseText); } catch (e) {}
      if (x.status === 401) { unauthorised(data); reject(new Locked()); return; }
      resolve({ ok: x.status >= 200 && x.status < 300, status: x.status, data });
    };
    x.onerror = () => reject(new Error("network"));
    expectActivity();
    x.send(body);
  });
}
function setUpBar(frac, label) {
  const bar = $("upbar"), fill = $("upfill");
  if (frac == null) { bar.classList.add("done"); setTimeout(() => { bar.hidden = true; bar.classList.remove("done"); fill.style.width = "0"; }, 450); return; }
  bar.hidden = false;
  const pct = Math.round(frac * 100);
  fill.style.width = pct + "%";
  bar.setAttribute("aria-valuenow", String(pct));
  if (label) bar.setAttribute("aria-valuetext", label);
  const d = $("drop").querySelector("strong");
  if (d) d.textContent = pct < 100 ? "Uploading… " + pct + "%" : "Saving…";
}
async function upload(files) {
  files = [...(files || [])];
  if (!files.length) return;
  const fd = new FormData();
  files.forEach(f => fd.append("files", f));
  userMsg("Added " + plural(files.length, "file"));
  // optimistic: the files show up in the inbox straight away, marked as uploading
  const batch = Symbol("upload");
  S.uploads.set(batch, files.map(f => f.name));
  if (S.view !== "docs") setView("docs"); else renderDocs();
  setUpBar(0, "Uploading " + plural(files.length, "file"));
  try {
    const r = await sendWithProgress("/upload", fd, (f) => setUpBar(f));
    const d = r.data || {};
    if (!r.ok) { say(d.reply || "I couldn't add those files just now — try again in a moment.", r.status === 409 ? "busy" : "error"); notice(d.reply || "Upload failed.", true); return; }
    const saved = d.saved || [];
    let msg = saved.length ? "I put " + plural(saved.length, "document") + " in your inbox. Say “Sort my documents” when you're ready." : "I didn't find any files I could add.";
    if (d.skipped && d.skipped.length) msg += "\n\nI skipped:\n" + d.skipped.map(s => "- " + s).join("\n");
    say(msg);
    if (saved.length) notice("Uploaded " + plural(saved.length, "document") + ".", "ok");
  } catch (e) {
    if (!(e instanceof Locked)) { say("I couldn't add those files just now — try again in a moment.", "error"); notice("Upload failed. Try again in a moment.", true); }
  } finally {
    S.uploads.delete(batch);
    if (!S.uploads.size) setUpBar(null);
    const d = $("drop").querySelector("strong");
    if (d && !S.uploads.size) d.textContent = "Drop documents here";
    await refreshAll();
  }
}
const drop = $("drop"), picker = $("picker"), camera = $("camera");
drop.onclick = () => picker.click();
$("snap").onclick = () => camera.click();
picker.onchange = () => { upload(picker.files); picker.value = ""; };
camera.onchange = () => { upload(camera.files); camera.value = ""; };
const docsView = $("docs");
["dragenter", "dragover"].forEach(ev => docsView.addEventListener(ev, e => { if ([...(e.dataTransfer?.types || [])].includes("Files")) { e.preventDefault(); drop.classList.add("over"); } }));
["dragleave", "drop"].forEach(ev => docsView.addEventListener(ev, e => { if (ev === "drop" || !docsView.contains(e.relatedTarget)) drop.classList.remove("over"); }));
docsView.addEventListener("drop", e => { if (e.dataTransfer?.files?.length) { e.preventDefault(); upload(e.dataTransfer.files); } });

/* ---------- memory pill + background status ---------- */
async function pollStatus() {
  try {
    const s = (await api("/status")).data;
    if (s) {
      paintMemory(s);
      onActivity(s.activity);
      if (s.activity && s.activity.state === "running") fastActivity();
      if (s.state === "running" && !S.applying) watchJob();
      else if (s.state === "proposal" && s.proposal && !shownProposals.has(s.proposal.token)) showProposal(s.proposal, s.reply);
    }
  } catch (e) {}
  setTimeout(pollStatus, $("mem").classList.contains("ready") || $("mem").classList.contains("err") ? 4000 : 1000);
}

/* ---------- Global Rewind: the AI's latest run, undone as one step ---------- */
// Mirrors history.ai_run_since_last_you: newest first, skipping your single rewinds,
// stopping at anything else you did. Only steps that can still be reversed count
// (history._revertable): the deadline list and calendar are rebuilt, so they don't.
const DERIVED = new Set(["filed/deadlines.md", "filed/deadlines.ics"]);
function aiRun() {
  const evs = (S.act && S.act.events) || [];
  const reverted = revertedSet();
  const ids = [];
  for (const e of evs) {
    if (e.actor === "you") {
      if (e.kind === "revert" && typeof (e.meta && e.meta.reverts) === "string") continue;
      break;
    }
    if (e.actor !== "ai" || ["revert", "purge", "checkpoint"].includes(e.kind) || reverted.has(e.id)) continue;
    if ((e.changes || []).some(c => c && !DERIVED.has(c.before) && !DERIVED.has(c.after))) ids.push(e.id);
  }
  return ids;
}
let rewindingAll = false;
async function globalRewind() {
  if (rewindingAll) return;
  const n = aiRun().length;
  rewindingAll = true;
  openCopilot();
  userMsg("Undo everything you just did");
  const busy = botMsg("busy");
  renderText(busy, "Reversing " + plural(n, "step") + "…");
  scrollLog();
  try {
    const r = (await post("/revert-all", { scope: "run" })).data || { reply: "Something went wrong.", kind: "error" };
    busy.parentElement.remove();
    showReply(r);
    // the reply card already says it when the copilot is on screen
    const coShown = phone() ? app.classList.contains("co-open") : !app.classList.contains("co-off");
    const reply = r.reply || "";
    if (!coShown && reply) notice(r.kind === "revert" ? reply.split(". ")[0] + "." : reply, r.kind === "revert" ? "ok" : r.kind === "error");
  } catch (e) {
    busy.parentElement.remove();
    if (!(e instanceof Locked)) say("I couldn't reach the server. Try again in a moment.", "error");
  }
  rewindingAll = false;
  refreshAll();
}
function askGlobalRewind(anchor) {
  const n = aiRun().length;
  popover(anchor, {
    text: "Rewind the AI's whole latest run?",
    note: "I'll reverse all " + plural(n, "step") + " as one new step. Anything you did yourself stays, and you can undo this too.",
    goLabel: "Rewind " + plural(n, "step"), onGo: () => globalRewind(),
  });
}
function rewoundCard(text) {
  const bd = botMsg("done");
  const card = el("div", "rw-done");
  const ring = el("span", "rw-ring");
  ring.appendChild(icon("i-check"));
  const m = /^(All \d+ operations? reversed\.)\s*(.*)$/s.exec(text) || [null, text, ""];
  const t = el("div", "rw-text");
  t.append(el("b", null, m[1]), el("span", null, m[2]));
  card.append(ring, t);
  bd.appendChild(card);
  scrollLog(); saveLog();
  return bd;
}
function runBar(n) {
  const li = el("li", "runbar");
  const box = el("div", "runbox");
  const ic = el("span", "runico"); ic.appendChild(icon("i-spark"));
  const t = el("div", "runtext");
  t.append(el("b", null, "The AI's latest run"), el("small", null, plural(n, "step") + " since you last did something yourself"));
  const b = btn("Rewind this whole run", "sm accent-ghost", (e) => { e.stopPropagation(); askGlobalRewind(b); }, "i-recover");
  box.append(ic, t, b);
  li.appendChild(box);
  return li;
}

/* ---------- onboarding: an empty workspace ---------- */
const STARTER_PROMPTS = ["Sort my documents", "What needs my attention?", "When does my lease end?", "Draft a letter ending my phone contract"];
function welcomeCard(compact) {
  const w = el("section", "welcome" + (compact ? " compact" : ""));
  const glow = el("div", "wl-glow"); glow.setAttribute("aria-hidden", "true");
  const head = el("div", "wl-head");
  head.append(el("h2", null, "Welcome to Rewind"), el("p", "lede", "Your paperwork, sorted by an AI you can always take back."));
  const ul = el("ul", "wl-points");
  [["i-docs", "Organised for you", "Bills, letters, contracts and receipts, read, renamed and filed into folders, with every due date tracked."],
   ["i-spark", "An AI that does the work", "Ask questions, find anything, draft replies and clear duplicates, all from the copilot."],
   ["i-restore", "Every step reversible", "Each change lands on the timeline below. Undo one step, the AI's whole run, or travel back in time."]]
    .forEach(([ic, b, p]) => {
      const li = el("li");
      const i = el("span", "wl-ico"); i.appendChild(icon(ic));
      const tx = el("div");
      tx.append(el("b", null, b), el("p", null, p));
      li.append(i, tx);
      ul.appendChild(li);
    });
  const acts = el("div", "wl-acts");
  const load = btn("Load sample documents", "primary lg", () => loadSamples(load), "i-docs");
  const own = btn("Add your own", "lg", () => { setView("docs"); $("picker").click(); }, "i-upload");
  acts.append(load, own);
  const note = el("p", "wl-note", "11 fictional bills, letters and receipts, so you can try everything safely.");
  const tries = el("div", "wl-try");
  tries.appendChild(el("span", "wl-try-l", "Then try asking"));
  STARTER_PROMPTS.forEach(q => {
    const c = el("button", "chip", q);
    c.type = "button";
    c.onclick = () => { $("msg").value = q; openCopilot(); $("msg").focus(); };
    tries.appendChild(c);
  });
  w.append(glow, head, ul, acts, note, tries);
  return w;
}
/* ---------- start fresh ---------- */
async function doStartFresh() {
  try {
    const r = await post("/start-fresh", { confirm: true });
    const d = r.data || {};
    const text = d.reply || (r.ok ? "Moved everything to the Trash." : "I couldn't do that just now.");
    say(text, r.ok ? "" : "error");  // the reply shows once, in the chat
    await refreshAll();
    if (r.ok) setView("trash");
  } catch (e) {
    if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true);
  }
}
async function startFresh() {
  const yes = await confirmDialog({ title: "Start fresh?", body: "Move all your documents to the Trash? You can recover them from the Trash or rewind the timeline.", ok: "Start fresh", danger: true });
  if (yes) doStartFresh();
}
function askStartFresh(r) {
  const bd = botMsg("travel_offer");
  renderText(bd, r.reply);
  const row = actionsRow(bd, true);
  row.append(
    btn("Start fresh", "danger sm", () => { row.remove(); saveLog(); doStartFresh(); }),
    btn("Cancel", "sm", () => { row.remove(); say("OK, nothing changed."); }));
  scrollLog(); saveLog();
}
$("start-fresh").onclick = startFresh;
$("load-set").onclick = () => loadSamples($("load-set"));

/* ---------- account ---------- */
const acct = { email: null, tab: "in" };
const EMAIL_RE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
function paintAcctBtn() {
  const b = $("acct-btn");
  b.classList.toggle("on", !!acct.email);
  b.textContent = acct.email ? acct.email.charAt(0) : "Sign in";
  b.setAttribute("aria-label", acct.email ? "Account: " + acct.email : "Sign in or create an account");
  b.title = acct.email ? acct.email : "Sign in or create an account";
}
function closeAcct() {
  const p = $("acct-panel");
  if (p) p.hidden = true;
  $("acct-btn").setAttribute("aria-expanded", "false");
}
function ensureAcctPanel() {
  let p = $("acct-panel");
  if (p) return p;
  p = el("div"); p.id = "acct-panel"; p.hidden = true;
  p.setAttribute("role", "dialog"); p.setAttribute("aria-label", "Account");
  document.body.appendChild(p);
  document.addEventListener("pointerdown", e => { if (!p.hidden && !p.contains(e.target) && !$("acct-btn").contains(e.target)) closeAcct(); }, true);
  document.addEventListener("keydown", e => { if (e.key === "Escape" && !p.hidden) { closeAcct(); $("acct-btn").focus(); } });
  return p;
}
const PRIVACY = "Your workspace is private to you. Create an account to open it from another device.";
const PRIVACY_IN = "Your workspace is private to you. Sign in with this email on another device to open it.";
function forgetView() { store.del("rw_log"); store.del("rw_view"); store.del("rw_preview"); }
function renderAcct() {
  const p = ensureAcctPanel();
  if (acct.email) {
    const out = btn("Sign out", "", async () => {
      out.disabled = true;
      try {
        const r = await post("/account/logout");
        if (!r.ok) { out.disabled = false; notice((r.data && r.data.reply) || "I couldn't sign you out just now.", true); return; }
      } catch (e) { out.disabled = false; if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); return; }
      forgetView();
      location.reload();
    });
    p.replaceChildren(el("h3", null, "Your account"), el("p", "who", acct.email), out, el("p", "priv", PRIVACY_IN));
    return;
  }
  const signup = acct.tab === "up";
  const tabs = el("div", "acct-tabs"); tabs.setAttribute("role", "tablist");
  [["in", "Sign in"], ["up", "Create account"]].forEach(([k, label]) => {
    const t = el("button", null, label); t.type = "button";
    t.setAttribute("role", "tab"); t.setAttribute("aria-selected", String(acct.tab === k));
    t.onclick = () => { acct.tab = k; renderAcct(); const f = p.querySelector("input"); if (f) f.focus(); };
    tabs.appendChild(t);
  });
  const form = el("form", "acct-form"); form.noValidate = true;
  const mk = (label, type, auto) => {
    const l = el("label", null, label), i = el("input"); i.type = type; i.autocomplete = auto; i.required = true;
    i.maxLength = type === "email" ? 254 : 1024;
    l.appendChild(i); form.appendChild(l); return i;
  };
  const em = mk("Email", "email", "email");
  const pw = mk(signup ? "Password (8 or more characters)" : "Password", "password", signup ? "new-password" : "current-password");
  const err = el("p", "acct-err"); err.setAttribute("role", "alert");
  const go = btn(signup ? "Create account" : "Sign in", "primary");
  go.type = "submit";
  form.append(err, go);
  const bad = (msg, field) => { err.textContent = msg; [em, pw].forEach(i => i.setAttribute("aria-invalid", String(i === field))); if (field) field.focus(); };
  form.onsubmit = async (e) => {
    e.preventDefault();
    const email = em.value.trim();
    if (!EMAIL_RE.test(email)) return bad("That doesn't look like an email address.", em);
    if (!pw.value) return bad("Enter your password.", pw);
    if (signup && pw.value.length < 8) return bad("Use a password of at least 8 characters.", pw);
    bad("", null); go.disabled = true;
    try {
      const r = await post(signup ? "/account/signup" : "/account/login", { email, password: pw.value });
      const d = r.data || {};
      if (!r.ok) { bad(d.reply || (r.status === 422 ? "That email or password is too long." : "That didn't work. Try again."), null); go.disabled = false; return; }
      acct.email = d.email || email;
      if (!signup && d.switched) { forgetView(); store.set("rw_flash", "Signed in as " + acct.email + ". Here is your workspace."); location.reload(); return; }
      paintAcctBtn(); renderAcct();
      notice(signup ? "Account created. You can now open this workspace from another device." : "Signed in.", "ok");
    } catch (x) {
      if (x instanceof Locked) return;
      bad("I couldn't reach the server. Try again in a moment.", null); go.disabled = false;
    }
  };
  p.replaceChildren(tabs, form, el("p", "priv", PRIVACY));
}
$("acct-btn").onclick = () => {
  const p = ensureAcctPanel();
  if (!p.hidden) { closeAcct(); return; }
  renderAcct(); p.hidden = false;
  $("acct-btn").setAttribute("aria-expanded", "true");
  const f = p.querySelector("input, button.btn");
  if (f) f.focus();
};
async function loadAccount() {
  try {
    const r = await api("/account");
    acct.email = (r.ok && r.data && r.data.email) || null;
    if (r.ok) store.del("rw_reloaded");  // the cookie works: allow one reload again later
  } catch (e) {}
  paintAcctBtn();
}

async function loadSamples(b) {
  if (S.loadingSamples) return;
  S.loadingSamples = true;
  if (b) { b.disabled = true; b.lastChild.textContent = "Loading samples…"; b.classList.add("loading"); }
  let go = false;
  try {
    const r = await api("/load-samples", { method: "POST" });
    const d = r.data || {};
    if (r.ok && d.kind === "upload") {
      const bd = say((d.reply || "I added the sample documents to your inbox.") + " Ready when you are:");
      actionsRow(bd).appendChild(btn("Sort my documents", "primary sm", () => send("Sort my documents"), "i-spark"));
      notice(d.reply || "Samples added.", "ok");
      saveLog();
      go = true;
    } else if (r.ok) {
      notice(d.reply || "Your sample documents are already here.");
      go = true;
    } else {
      notice(d.reply || "I couldn't load the samples just now.", true);
    }
  } catch (e) {
    if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true);
  }
  try {
    await refreshAll();
  } finally {
    S.loadingSamples = false;
    if (b && b.isConnected) { b.disabled = false; b.lastChild.textContent = "Load sample documents"; b.classList.remove("loading"); }
  }
  if (go) setView("docs");
}

/* ---------- keyboard shortcuts: u, r, /, g h, ? ---------- */
let gPending = 0;
document.addEventListener("keydown", e => {
  if (e.repeat || e.ctrlKey || e.metaKey || e.altKey || e.defaultPrevented) return;
  const t = e.target;
  if (t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName))) return;
  if (!$("pop").hidden || $("dlg").open || $("dupdlg").open || !$("overlay").hidden) return;
  const k = e.key;
  if (k === "h" && Date.now() - gPending < 1200) { gPending = 0; e.preventDefault(); setView("history"); return; }
  gPending = 0;
  if (k === "g") { gPending = Date.now(); return; }
  if (k === "u") { if (!$("undo").disabled) { e.preventDefault(); $("undo").click(); } }
  else if (k === "r") { if (!$("redo").disabled) { e.preventDefault(); $("redo").click(); } }
  else if (k === "/") { e.preventDefault(); openCopilot(); setTimeout(() => $("msg").focus(), 60); }
  else if (k === "?") { e.preventDefault(); setView("about"); }
});
document.addEventListener("keydown", e => {
  if (e.key !== "Escape" || !$("pop").hidden || $("dlg").open) return;
  if (app.classList.contains("co-open")) setCopilot(false);
  else if (S.pv) closePreview();
});

/* ---------- live agent activity: the stepper card in the copilot ---------- */
// /status.activity is {op, state: idle|running|done|failed, steps: [{t, stage, text, path?}]}
// (the last 40 steps of the current operation). One card per operation; it collapses to
// "Done · N steps" when the operation ends.
const STAGE_ICON = { checkpoint: "i-flag", read: "i-eye", extract: "i-scan", folder: "i-folder", move: "i-arrow", rename: "i-rename",
  trash: "i-trash", recover: "i-recover", restore: "i-restore", edit: "i-edit", memory: "i-memory", done: "i-check" };
const F = { seeded: false, key: null, op: null, state: "idle", last: null, card: null, steps: [], anchor: null, until: 0, timer: null, polling: false };
const stepSig = (s) => s ? s.t + "|" + s.stage + "|" + s.text : null;
function expectActivity() {
  if (!F.anchor || !F.anchor.isConnected) F.anchor = log.lastElementChild;
  F.until = Date.now() + 3000;
  fastActivity();
}
function fastActivity() {
  if (F.timer) return;
  const tick = async () => {
    F.timer = null;
    let s = null;
    try { s = (await api("/status")).data; } catch (e) {}
    if (s) { onActivity(s.activity); paintMemory(s); }
    if ((s && s.activity && s.activity.state === "running") || Date.now() < F.until) F.timer = setTimeout(tick, 320);
  };
  F.timer = setTimeout(tick, 120);
}
function onActivity(a) {
  if (!a || !Array.isArray(a.steps)) return;
  const steps = a.steps, last = stepSig(steps[steps.length - 1]);
  // one card per operation, keyed by its id (older servers: by op name and first step)
  const key = a.id != null ? a.id : (a.op || "") + "|" + stepSig(steps[0]);
  $("dock").classList.toggle("busy", a.state === "running");
  if (!F.seeded) {  // what was already there when the page loaded is old news
    F.seeded = true;
    Object.assign(F, { key, op: a.op, state: a.state, last, card: null, steps: [] });
    if (a.state !== "running") return;
    F.last = null;  // an op still running at load: show it
  }
  if (key !== F.key) Object.assign(F, { key, card: null, steps: [], last: null, state: null });
  if (last === F.last && a.state === F.state) return;
  if (a.state === "idle" || !steps.length) { Object.assign(F, { op: a.op, state: a.state, last }); return; }  // started, no steps yet
  if (F.card && F.card.isConnected) {
    const idx = F.last ? steps.findIndex(s => stepSig(s) === F.last) : -1;
    F.steps.push(...steps.slice(idx + 1));  // idx -1: everything in the window is new
  } else if (F.card === null) {  // false: travel, which has no card here
    F.steps = steps.slice();
    F.card = a.op === "Travelling in time" ? false : newStepperCard();  // travel has its own (synthesised) card
  }
  Object.assign(F, { op: a.op, state: a.state, last });
  if (F.card) paintStepper(F.card, { op: a.op, state: a.state, steps: F.steps });
  if (a.state !== "running") saveLog();
}
function newStepperCard() {
  const bd = botMsg("activity");
  const m = bd.parentElement;
  if (F.anchor && F.anchor.isConnected && F.anchor !== m) F.anchor.after(m);
  F.anchor = null;
  bd.appendChild(el("div", "stepper"));
  scrollLog();
  return bd.firstChild;
}
// state: running | done | failed. Steps after the 6 newest fold into "N earlier steps" while running.
function paintStepper(box, { op, state, steps }) {
  const open = box.classList.contains("open");
  box.className = "stepper " + state + (open ? " open" : "");
  const work = steps.filter(s => s.stage !== "done");
  const final = steps.length && steps[steps.length - 1].stage === "done" ? steps[steps.length - 1] : null;
  const head = el("button", "st-head");
  head.type = "button";
  head.setAttribute("aria-expanded", String(state === "running" || open));
  const ring = el("span", "st-ring");
  ring.appendChild(icon(state === "failed" ? "i-warn" : state === "running" ? "i-spark" : "i-check"));
  const t = el("span", "st-t");
  t.appendChild(el("b", null, op || "Working on it"));
  const n = work.length;
  t.appendChild(el("small", null, state === "running" ? "Working… " + plural(n, "step") + " so far"
    : state === "failed" ? "Didn't finish after " + plural(n, "step")
    : "Done · " + plural(n, "step")));
  head.append(ring, t);
  if (state !== "running") head.appendChild(icon("i-chev", "st-chev"));
  const ol = el("ol", "st-list");
  const shown = state === "running" && !open ? work.slice(-6) : work;
  if (shown.length < work.length) {
    const more = el("li", "st-more");
    const b = el("button", "st-morebtn", plural(work.length - shown.length, "earlier step"));
    b.type = "button";
    more.appendChild(b);
    ol.appendChild(more);
  }
  shown.forEach((s, i) => {
    const cur = state === "running" && i === shown.length - 1;
    const li = el("li", "stp " + (cur ? "cur" : "ok"));
    const ic = el("span", "st-ico"); ic.appendChild(icon(STAGE_ICON[s.stage] || "i-info"));
    const tx = el("span", "st-tx", s.text);
    if (s.path) tx.title = s.path;
    li.append(ic, tx);
    if (!cur) li.appendChild(icon("i-check", "st-ok"));
    ol.appendChild(li);
  });
  if (final) {
    const li = el("li", "stp end " + (state === "failed" ? "bad" : "good"));
    const ic = el("span", "st-ico"); ic.appendChild(icon(state === "failed" ? "i-warn" : "i-check"));
    li.append(ic, el("span", "st-tx", state === "failed" ? final.text : "Done"));  // the reply itself is in the chat
    ol.appendChild(li);
  }
  box.replaceChildren(head, ol);
  scrollLog();
}
log.addEventListener("click", e => {
  const h = e.target.closest(".st-head, .st-morebtn");
  if (!h) return;
  const box = h.closest(".stepper");
  if (!box || (box.classList.contains("running") && h.classList.contains("st-head"))) return;
  if (box === F.card && h.classList.contains("st-morebtn")) { box.classList.add("open"); paintStepper(box, { op: F.op, state: F.state, steps: F.steps }); return; }
  box.classList.toggle("open");
  const hb = box.querySelector(".st-head"); if (hb) hb.setAttribute("aria-expanded", String(box.classList.contains("open")));
  box.querySelectorAll(".st-more").forEach(m => m.remove());
  saveLog();
});

/* ---------- travel: the engine restarts, so its steps are shown from here ---------- */
const TRAVEL_STEPS = ["Saving where you are", "Restoring your snapshot", "Rebuilding memory"];
function paintOvSteps(at) {
  const ol = $("ovsteps");
  ol.replaceChildren(...TRAVEL_STEPS.map((t, i) => {
    const li = el("li", i < at ? "ok" : i === at ? "cur" : "");
    const ic = el("span", "ov-ico"); ic.appendChild(icon(i < at ? "i-check" : ["i-flag", "i-restore", "i-memory"][i]));
    li.append(ic, el("span", null, t));
    return li;
  }));
}
// After the reload: the same steps as a copilot card, finishing once memory is ready.
function travelCard(label) {
  const bd = botMsg("activity");
  const box = el("div", "stepper");
  bd.appendChild(box);
  const steps = (n) => TRAVEL_STEPS.slice(0, n).map(text => ({ stage: text === TRAVEL_STEPS[0] ? "checkpoint" : text === TRAVEL_STEPS[1] ? "restore" : "memory", text }));
  const paint = (done) => paintStepper(box, { op: label || "Travelled in time", state: done ? "done" : "running",
    steps: done ? [...steps(3), { stage: "done", text: "Your workspace is back the way it was" }] : steps(3) });
  paint(false);
  S.travelCard = paint;
  return box;
}

/* ---------- getting ready: skeleton workspace until memory is rebuilt ---------- */
let warmSince = 0;
function paintMemory(s) {
  const m = $("mem"), warm = $("warm");
  const ready = s.memory === "ready", err = s.memory === "error";
  if (!ready && !err && !S.memSeen) {  // only while the workspace boots, not on every resync
    if (!warmSince) { warmSince = Date.now(); warm.hidden = false; document.body.classList.add("warming"); }
    if (Date.now() - warmSince > 12000) endWarm();
  } else endWarm();
  if (ready || err) S.memSeen = true;
  if (ready && S.travelCard) { S.travelCard(true); S.travelCard = null; saveLog(); }
  m.classList.toggle("err", err);
  m.classList.toggle("ready", ready);
  m.classList.toggle("busy", !ready && !err);
  if (err) { m.hidden = false; m.textContent = "Search memory offline"; m.title = "Search and answers are unavailable for now. Your documents are safe."; return; }
  if (!ready) { m.hidden = false; m.textContent = S.memSeen ? "Updating memory…" : "Getting your workspace ready…"; m.title = ""; return; }
  summaryPill();
}
function endWarm() {
  if ($("warm").hidden) return;
  $("warm").hidden = true;
  document.body.classList.remove("warming");
}
function summaryPill() {
  const m = $("mem");
  if (!m.classList.contains("ready")) return;
  const rows = docRows();
  if (S.docs === null || (!rows.length && !S.inbox.length)) { m.hidden = true; return; }
  const due = rows.filter(r => { const i = dueInfo(r.due_date); return i && i.days <= 14; }).length;
  const parts = rows.length ? [plural(rows.length, "document")] : [];
  if (S.inbox.length) parts.push(S.inbox.length + " to sort");
  if (due) parts.push(due + " due soon");
  m.textContent = parts.join(" · ");
  m.title = "Your workspace is ready. Open the Overview";
  m.hidden = false;
}
$("mem").onclick = () => { if ($("mem").classList.contains("ready")) setView("overview"); };

/* ---------- branches ---------- */
const LANE_COLORS = ["var(--accent)", "#16a3c4", "#e0962a", "#e0567f", "#3fae68", "#4f86ff"];
const laneColor = (bid) => LANE_COLORS[Math.max(0, (bid || 1) - 1) % LANE_COLORS.length];
const branchOf = (bid) => (S.branches || []).find(b => b.id === bid) || null;
const branchName = (bid) => { const b = branchOf(bid); return b ? b.name : bid === 1 ? "Main" : "Branch " + bid; };
async function refreshBranches() {
  try { const r = await api("/branches"); if (r.ok && Array.isArray(r.data)) S.branches = r.data; } catch (e) { return; }
  paintBranchBtn();
  if (!$("brpanel").hidden) renderBranchPanel();
  if (S.view === "history") renderTape();
}
function paintBranchBtn() {
  const cur = (S.branches || []).find(b => b.current);
  const n = (S.branches || []).length;
  const id = cur ? cur.id : S.tl.branch || 1;
  $("branch-name").textContent = cur ? cur.name : branchName(id);
  const b = $("branch-btn");
  b.style.setProperty("--c", laneColor(id));
  b.classList.toggle("multi", n > 1);
  $("branch-count").hidden = n < 2;
  $("branch-count").textContent = String(n);
  b.title = n > 1 ? "You're on “" + $("branch-name").textContent + "”. " + plural(n, "branch") + ": switch between them here" : "Branches: go back and try something different, and both paths are kept";
  b.setAttribute("aria-label", "Branch: " + $("branch-name").textContent + (n > 1 ? ", " + plural(n, "branch") : ""));
}
function closeBranchPanel(focus) {
  const p = $("brpanel");
  if (p.hidden) return;
  p.hidden = true;
  $("branch-btn").setAttribute("aria-expanded", "false");
  if (focus) $("branch-btn").focus();
}
function placeBranchPanel() {
  const p = $("brpanel"), a = $("branch-btn").getBoundingClientRect();
  const w = p.offsetWidth;
  p.style.left = Math.max(12, Math.min(a.right - w, innerWidth - w - 12)) + "px";
  p.style.bottom = (innerHeight - a.top + 10) + "px";
}
function renderBranchPanel(editing) {
  const p = $("brpanel");
  const list = (S.branches || []).slice().sort((a, b) => (b.current - a.current) || (ts(b.tip_time) - ts(a.tip_time)));
  const head = el("div", "brp-h");
  head.append(el("b", null, "Branches"), el("p", null, "Go back and do something different, and both paths are kept. Switch any time: nothing is lost."));
  const ul = el("ul", "brp-list");
  if (!list.length) ul.appendChild(el("li", "brp-empty", "You're on the main path."));
  list.forEach(b => {
    const li = el("li", "brp-row" + (b.current ? " cur" : ""));
    li.dataset.id = String(b.id);
    li.style.setProperty("--c", laneColor(b.id));
    const dot = el("span", "brp-dot");
    const t = el("div", "brp-t");
    if (editing === b.id) {
      const f = el("form", "brp-edit");
      const i = el("input");
      i.value = b.name; i.maxLength = 40; i.setAttribute("aria-label", "Branch name");
      const err = el("small", "brp-err");
      const save = btn("Save", "sm primary"); save.type = "submit";
      const cancel = btn("Cancel", "sm ghost", () => renderBranchPanel());
      f.onsubmit = async (e) => {
        e.preventDefault();
        const name = i.value.replace(/\s+/g, " ").trim();
        if (!name) { err.textContent = "Give the branch a name."; i.focus(); return; }
        if (name.length > 40) { err.textContent = "Keep branch names to 40 characters."; i.focus(); return; }
        save.disabled = true;
        try {
          const r = await post("/branch/rename", { id: b.id, name });
          if (!r.ok) { err.textContent = (r.data && (r.data.detail || r.data.reply)) || "I couldn't rename it just now."; save.disabled = false; i.focus(); return; }
          b.name = (r.data && r.data.name) || name;
          notice("Renamed to “" + b.name + "”.", "ok");
          await refreshBranches();
          renderBranchPanel();
          $("brpanel").querySelector(`.brp-row[data-id="${b.id}"] .ibtn`)?.focus();
        } catch (x) { if (!(x instanceof Locked)) { err.textContent = "I couldn't reach the server. Try again in a moment."; save.disabled = false; } }
      };
      i.addEventListener("keydown", e => { if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); renderBranchPanel(); } });
      const count = el("small", "brp-count", i.value.length + "/40");
      i.addEventListener("input", () => { count.textContent = i.value.length + "/40"; err.textContent = ""; });
      const rowb = el("div", "brp-erow"); rowb.append(save, cancel, count);
      f.append(i, rowb, err);
      t.appendChild(f);
      li.append(dot, t);
      ul.appendChild(li);
      setTimeout(() => { i.focus(); i.select(); }, 0);
      return;
    }
    const nm = el("div", "brp-name");
    nm.appendChild(el("b", null, b.name));
    if (b.current) nm.appendChild(el("span", "tag here-tag", "You're here"));
    const meta = [b.tip_label ? "Last: " + b.tip_label : "No steps yet", b.tip_time ? when(b.tip_time) : "", plural(b.points || 0, "point")].filter(Boolean).join(", ");
    t.append(nm, el("small", null, meta));
    const acts = el("div", "brp-acts");
    const ren = el("button", "ibtn sm-i");
    ren.type = "button"; ren.title = "Rename"; ren.setAttribute("aria-label", "Rename " + b.name); ren.appendChild(icon("i-edit"));
    ren.onclick = () => renderBranchPanel(b.id);
    acts.appendChild(ren);
    if (!b.current) {
      const go = btn("Switch", "sm accent-ghost brp-go", () => switchBranch(b));
      go.setAttribute("aria-label", "Switch to " + b.name);
      acts.appendChild(go);
    }
    li.append(dot, t, acts);
    ul.appendChild(li);
  });
  const foot = el("p", "brp-foot");
  foot.append(icon("i-info"), document.createTextNode("Start one from any past point in Rewind History: “Try a different path from here”."));
  p.replaceChildren(head, ul, foot);
  placeBranchPanel();
}
$("branch-btn").onclick = () => {
  const p = $("brpanel");
  if (!p.hidden) { closeBranchPanel(); return; }
  if (popClose) popClose();
  p.hidden = false;
  $("branch-btn").setAttribute("aria-expanded", "true");
  renderBranchPanel();
  refreshBranches();
  const f = p.querySelector(".brp-go, .ibtn");
  if (f) f.focus({ preventScroll: true });
};
document.addEventListener("pointerdown", e => { const p = $("brpanel"); if (!p.hidden && !p.contains(e.target) && !$("branch-btn").contains(e.target)) closeBranchPanel(); }, true);
document.addEventListener("keydown", e => { if (e.key === "Escape" && !$("brpanel").hidden) { e.stopPropagation(); closeBranchPanel(true); } }, true);
addEventListener("resize", () => { if (!$("brpanel").hidden) placeBranchPanel(); });
function switchBranch(b) {
  closeBranchPanel();
  S.jumpLabel = "Switched to “" + b.name + "”";
  return jump(() => post("/branch/switch", { id: b.id }));
}
function askNewBranch(anchor, pos, label) {
  popover(anchor, {
    text: "Try a different path from here?",
    note: "Where you are now is kept as its own branch. I'll take you back to " + (pos === 0 ? "the beginning" : "after “" + label + "”") + ", and whatever you do next starts a new branch.",
    input: "Name it (optional), e.g. Plan B", max: 40, goLabel: "Start the new path",
    onGo: (name) => {
      name = (name || "").replace(/\s+/g, " ").trim();
      S.jumpLabel = "Started a new path" + (name ? ": “" + name + "”" : "");
      jump(() => post("/branch/new", name ? { from_pos: pos, name } : { from_pos: pos }));
    },
  });
}
// Lanes: one coloured rail per branch, main on the left. A fork bends into its parent's rail
// at the step it grew from. Rows are the tape's <li>s, newest first.
function laneLayout(rows) {
  const ids = [...new Set([1, ...(S.branches || []).map(b => b.id), ...rows.filter(r => r.item).map(r => r.item.branch || 1)])].sort((a, b) => a - b);
  if (ids.length < 2) return null;
  const lane = new Map(ids.map((id, i) => [id, Math.min(i, 5)]));
  const span = new Map();  // branch -> {top, bottom, fork}
  rows.forEach((r, idx) => {
    if (!r.item || r.item.kind === "start") return;
    const b = r.item.branch || 1;
    const s = span.get(b) || { top: idx, bottom: idx };
    s.top = Math.min(s.top, idx); s.bottom = Math.max(s.bottom, idx);
    span.set(b, s);
  });
  const startIdx = rows.findIndex(r => r.item && r.item.kind === "start");
  const m = span.get(1) || { top: startIdx, bottom: startIdx };
  m.bottom = startIdx; span.set(1, m);
  // where each fork grew from: the parent's step at fork_pos - 1 (or the beginning)
  const pts = new Map(S.tl.points.map(p => [p.pos, p]));
  (S.branches || []).forEach(b => {
    const s = span.get(b.id);
    if (!s || b.id === 1) return;
    let fork = -1;
    if (b.fork_pos === 0 || b.fork_pos == null) fork = startIdx;
    else {
      const p = pts.get(b.fork_pos - 1);
      if (p) fork = rows.findIndex(r => r.item && r.item.id === p.id);
      if (fork < 0) {  // not on the line you're on: the parent's newest step older than the fork
        const first = rows[s.bottom].item.t;
        fork = rows.findIndex((r, i) => i > s.bottom && r.item && (r.item.branch || 1) === (b.parent || 1) && r.item.kind !== "mark" && r.item.t <= first);
      }
    }
    s.fork = fork > s.bottom ? fork : startIdx;
    s.parent = b.parent || 1;
  });
  return { lane, span, n: Math.min(ids.length, 6) };
}
const LANE_X = (l) => 14 + l * 18;
function paintLanes(rows, L, curBranch, hereIdx) {
  // your path: your branch's rail, and its ancestors' rails only below where it forked
  const mine = L.span.get(curBranch);
  const forkRow = curBranch === 1 || !mine || mine.fork == null ? -1 : mine.fork;
  rows.forEach((r, idx) => {
    const box = el("span", "rails");
    box.setAttribute("aria-hidden", "true");
    L.span.forEach((s, bid) => {
      const l = L.lane.get(bid);
      if (l == null || s.top == null) return;
      const end = bid === 1 ? s.bottom : s.fork;
      if (idx < s.top || idx > end) return;
      const on = bid === curBranch || (isAncestor(bid, curBranch) && idx >= forkRow);
      const seg = el("i", "rl" + (on ? " on" : "") + (bid === curBranch && idx < hereIdx ? " dash" : ""));
      seg.style.left = (LANE_X(l) - 1) + "px";
      seg.style.setProperty("--c", laneColor(bid));
      const isTop = idx === s.top && r.item, isEnd = idx === end;
      if (isTop && isEnd && bid === 1) return;
      if (bid !== 1 && isEnd) {
        // the fork: down from the top of this row, then bend left into the parent's rail
        const pl = L.lane.get(s.parent) ?? 0;
        seg.className = "fork" + (on ? " on" : "");
        seg.style.left = (LANE_X(pl)) + "px";
        seg.style.width = (LANE_X(l) - LANE_X(pl)) + "px";
        if (isTop) seg.classList.add("short");
      } else if (isTop) seg.classList.add("from");
      else if (isEnd) seg.classList.add("to");
      box.appendChild(seg);
    });
    r.li.prepend(box);
    if (r.item && r.item.kind !== "start") {
      const node = r.li.querySelector(".node");
      const l = L.lane.get(r.item.branch || 1) ?? 0;
      if (node) { node.style.marginLeft = (LANE_X(l) - 13) + "px"; node.style.setProperty("--c", laneColor(r.item.branch || 1)); node.classList.add("laned"); }
    }
    if (r.li.classList.contains("playhead")) r.li.querySelector(".ph-dot")?.style.setProperty("margin-left", (LANE_X(L.lane.get(curBranch) ?? 0) - 8) + "px");
  });
}
function isAncestor(a, b) {
  let x = branchOf(b), guard = 0;
  while (x && x.parent && guard++ < 20) { if (x.parent === a) return true; x = branchOf(x.parent); }
  return false;
}
function laneLegend() {
  const bs = S.branches || [];
  if (bs.length < 2) return null;
  const box = el("div", "lanelegend");
  box.appendChild(el("span", "ll-l", "Paths"));
  bs.forEach(b => {
    const c = el("button", "llchip" + (b.current ? " cur" : ""));
    c.type = "button";
    c.style.setProperty("--c", laneColor(b.id));
    c.append(el("i"), document.createTextNode(b.name));
    c.title = b.current ? "You're on this branch" : "Switch to " + b.name;
    c.onclick = () => { if (!b.current) popover(c, { text: "Switch to “" + b.name + "”?", note: "Where you are now stays on its own branch, so you can come back.", goLabel: "Switch", onGo: () => switchBranch(b) }); };
    box.appendChild(c);
  });
  return box;
}

/* ---------- before/after comparison ---------- */
// "filed/Bills/2026_x.pdf" -> { where: ["Bills"], name }
function crumbs(p) {
  p = p || "";
  if (/^trash\//.test(p)) return { where: ["Trash"], name: baseName(p) };
  if (/^inbox\//.test(p)) return { where: ["Inbox"], name: baseName(p) };
  const parts = p.replace(/^filed\//, "").split("/");
  const name = parts.pop();
  return { where: parts.length ? parts : ["My Documents"], name };
}
// The part of b that differs from a: [same start, a's middle, b's middle, same end]
function midDiff(a, b) {
  let i = 0;
  while (i < a.length && i < b.length && a[i] === b[i]) i++;
  let j = 0;
  while (j < a.length - i && j < b.length - i && a[a.length - 1 - j] === b[b.length - 1 - j]) j++;
  return [a.slice(0, i), a.slice(i, a.length - j), b.slice(i, b.length - j), a.slice(a.length - j)];
}
function nameDiff(a, b, side) {
  const s = el("span", "nm-" + side);
  const [pre, ma, mb, suf] = midDiff(a, b);
  if (ma.length + mb.length > 0.6 * (a.length + b.length)) s.classList.add("whole");  // a new name, not an edit of the old one
  const mid = side === "old" ? ma : mb;
  s.append(document.createTextNode(pre));
  if (mid) s.appendChild(el(side === "old" ? "del" : "ins", null, mid));
  s.append(document.createTextNode(suf));
  return s;
}
function crumbTrail(where, other, side) {
  const t = el("span", "trail " + side);
  where.forEach((seg, i) => {
    if (i) t.appendChild(el("span", "sep", "›"));
    const changed = other[i] !== seg;
    const c = el("span", "seg" + (changed ? " ch" : ""), seg);
    if (seg === "Trash") c.classList.add("trash");
    t.appendChild(c);
  });
  return t;
}
const BADGE = { moved: ["Moved", "i-folder"], renamed: ["Renamed", "i-rename"], edited: ["Edited", "i-edit"], trashed: ["Trashed", "i-trash"],
  recovered: ["Recovered", "i-recover"], added: ["Added", "i-plus"], removed: ["Removed for good", "i-x"] };
function changeKinds(before, after, shaB, shaA) {
  if (!before && after) return ["added"];
  if (before && !after) return ["removed"];
  const out = [];
  if (/^trash\//.test(after) && !/^trash\//.test(before)) out.push("trashed");
  else if (/^trash\//.test(before) && !/^trash\//.test(after)) out.push("recovered");
  else {
    const a = crumbs(before), b = crumbs(after);
    if (a.where.join("/") !== b.where.join("/")) out.push("moved");
    if (a.name !== b.name) out.push("renamed");
  }
  if (shaB && shaA && shaB !== shaA) out.push("edited");
  return out;
}
function badges(kinds) {
  const r = el("span", "bdgs");
  kinds.forEach(k => { const [t, i] = BADGE[k]; const b = el("span", "bdg " + k); b.append(icon(i), document.createTextNode(t)); r.appendChild(b); });
  return r;
}
// The location line: old folder › name  →  new folder › name, changed parts marked.
function pathCompare(before, after) {
  const box = el("div", "pcmp");
  const a = before ? crumbs(before) : null, b = after ? crumbs(after) : null;
  if (a && b) {
    const sameWhere = a.where.join("/") === b.where.join("/");
    const loc = el("div", "pc-line");
    loc.append(icon("i-folder", "pc-i"));
    if (sameWhere) loc.append(crumbTrail(a.where, a.where, "same"), el("span", "pc-note", "same folder"));
    else loc.append(crumbTrail(a.where, b.where, "old"), el("span", "pc-to", "→"), crumbTrail(b.where, a.where, "new"));
    const nm = el("div", "pc-line");
    nm.append(icon("i-docs", "pc-i"));
    if (a.name === b.name) nm.appendChild(el("span", "nm-same", a.name));
    else nm.append(nameDiff(a.name, b.name, "old"), el("span", "pc-to", "→"), nameDiff(a.name, b.name, "new"));
    box.append(loc, nm);
  } else {
    const x = a || b;
    const loc = el("div", "pc-line");
    loc.append(icon("i-folder", "pc-i"), crumbTrail(x.where, x.where, "same"), el("span", "sep", "›"), el("span", "nm-same", x.name));
    box.appendChild(loc);
  }
  return box;
}
function miniThumb(path, sha, src) {
  const t = el("div", "bthumb");
  if (!path) { t.classList.add("none"); t.appendChild(el("span", null, "Not there")); return t; }
  const url = src || (sha ? blobUrl(sha, path) : previewUrl(path));
  if (isImage(path)) {
    const img = el("img"); img.loading = "lazy"; img.alt = ""; img.src = url;
    img.onerror = () => { img.remove(); t.appendChild(paperTile(path)); };
    t.appendChild(img);
  } else t.appendChild(paperTile(path));
  return t;
}
function paperTile(path) {
  const p = el("div", "paper");
  const f = crumbs(path).where[0];
  p.style.setProperty("--c", catColor(f === "Trash" || f === "Inbox" || f === "My Documents" ? null : f));
  for (let i = 0; i < 6; i++) p.appendChild(el("i"));
  p.appendChild(el("b", null, (extOf(path) || "file").toUpperCase()));
  return p;
}
// A History change as a card: badges, where it was and went, before/after side by side,
// and for text documents the line-by-line diff.
function compareChange(c, kind, openDiff) {
  const card = el("div", "bac");
  const kinds = kind === "purge" ? ["removed"] : changeKinds(c.before, c.after, c.sha_before, c.sha_after);
  const top = el("div", "bac-top");
  top.append(badges(kinds));
  const d = findDoc(c.after) || findDoc(c.before);
  if (d && d.id) top.appendChild(el("span", "bac-ttl", titleOf(d)));
  card.append(top, pathCompare(c.before, c.after));
  if (kind !== "purge") {
    const pair = el("div", "bac-pair");
    const side = (label, path, sha, cls) => {
      const f = el("button", "bside " + cls);
      f.type = "button";
      f.appendChild(miniThumb(path, sha));
      f.appendChild(el("span", "bcap", label));
      if (path && sha && inlineOk(path)) { f.onclick = (e) => { e.stopPropagation(); openBlob(sha, path, label); }; f.title = "Open the file as it was " + label.toLowerCase() + " this step"; }
      else f.disabled = true;
      return f;
    };
    pair.append(side("Before", c.before, c.sha_before, "before"), el("span", "bac-arrow", "→"), side("After", c.after, c.sha_after, "after" + (/^trash\//.test(c.after || "") ? " trashed" : "")));
    card.appendChild(pair);
  }
  if (c.sha_before && c.sha_after && c.sha_before !== c.sha_after && isText(c.after || c.before)) {
    const det = el("details", "pdiff bdiff");
    det.appendChild(el("summary", null, "Show what changed in the text"));
    const load = async () => {
      if (det.dataset.loaded) return;
      det.dataset.loaded = "1";
      const wait = el("div", "sk"); wait.style.height = "64px";
      det.appendChild(wait);
      try {
        const r = await api("/diff?a=" + enc(c.sha_before) + "&b=" + enc(c.sha_after));
        wait.remove();
        if (r.ok && r.data && r.data.lines) det.appendChild(diffBlock(r.data.lines));
        else { det.appendChild(el("p", "enote", r.status === 415 ? "This document is too big to show line by line." : "I couldn't load the changes just now. Close and open this again in a moment.")); if (r.status !== 415) delete det.dataset.loaded; }
      } catch (e) { wait.remove(); delete det.dataset.loaded; det.appendChild(el("p", "enote", "I couldn't reach the server.")); }
    };
    det.addEventListener("toggle", () => { if (det.open) load(); });
    if (openDiff) { det.open = true; load(); }
    card.appendChild(det);
  }
  return card;
}

/* ---------- search with answers ---------- */
function answerCard() {
  const a = S.answer;
  if (!a) return null;
  const card = el("section", "answer" + (a.loading ? " loading" : a.kind === "error" ? " err" : ""));
  card.setAttribute("aria-live", "polite");
  card.setAttribute("aria-busy", String(!!a.loading));
  if (!a.shown) { a.shown = true; card.classList.add("enter"); }  // fade in once, not on every refresh
  const h = el("div", "ans-h");
  const ic = el("span", "ans-ico"); ic.appendChild(icon(a.kind === "error" ? "i-warn" : "i-spark"));
  h.append(ic, el("b", null, a.loading ? "Finding the answer…" : a.kind === "error" ? "I couldn't answer that just now" : "Answer"), el("span", "muted", a.loading ? "Reading your documents" : a.kind === "error" ? "The results below still work" : "From your documents"));
  card.appendChild(h);
  if (a.loading) {
    const sk = el("div", "ans-sk");
    ["92%", "78%", "54%"].forEach(w => { const l = el("i", "sk"); l.style.width = w; sk.appendChild(l); });
    card.appendChild(sk);
    return card;
  }
  const body = el("div", "ans-tx");
  renderText(body, a.reply || "");
  card.appendChild(body);
  if ((a.sources || []).length) {
    const row = el("div", "srcs", "Sources");
    a.sources.forEach(p => {
      const b = el("button", "src");
      b.type = "button";
      const d = findDoc(p);
      b.append(icon(isImage(p) ? "i-receipt" : "i-docs"), el("span", null, d ? titleOf(d) : baseName(p)));
      b.title = "Open " + shortPath(p);
      b.onclick = () => openPreview(p);
      row.appendChild(b);
    });
    card.appendChild(row);
  }
  return card;
}
async function submitSearch() {
  const q = $("q").value.trim();
  S.sq.q = q;
  if (!searchActive()) { clearSearch(); return; }
  const ask = q.length >= 3;
  S.answer = ask ? { loading: true } : null;
  S.answerQ = ask ? q : null;
  S.results = null;
  S.searching = true;
  renderDocs();
  const qs = searchQS();
  const base = qs.toString();
  if (ask) qs.set("answer", "1");
  const asked = qs.toString();
  try {
    const r = await api("/search?" + asked);
    if (S.sq.q !== q) return;  // a newer search won
    if (!r.ok) throw new Error("search " + r.status);
    const fresh = searchQS().toString() === base;  // filters changed meanwhile: runSearch has newer results
    if (ask) {
      if (fresh || S.results === null) S.results = Array.isArray(r.data && r.data.results) ? r.data.results : [];
      const an = r.data && r.data.answer;
      S.answer = an ? { reply: an.reply, sources: an.sources || [], kind: an.kind || "answer" } : null;
    } else if (fresh || S.results === null) S.results = Array.isArray(r.data) ? r.data : [];
  } catch (e) {
    if (e instanceof Locked || S.sq.q !== q) return;
    if (S.results === null) S.results = [];
    S.answer = ask ? { kind: "error", reply: "I couldn't reach the server, so there's no answer yet. Press Enter to try again.", sources: [] } : null;
  } finally { if (S.sq.q === q) S.searching = false; }
  if (S.view === "docs") renderDocs();
}
function searchQS() {
  const qs = new URLSearchParams();
  Object.entries(S.sq).forEach(([k, v]) => { if (String(v).trim()) qs.set(k, String(v).trim()); });
  return qs;
}

/* ---------- settings: remove the samples (only them) ---------- */
$("remove-samples").onclick = async () => {
  const ok = await confirmDialog({
    title: "Remove the sample documents?", ok: "Remove samples", danger: true,
    body: "Only the fictional sample documents move to the Trash. Anything you added yourself stays. You can recover them from the Trash, or rewind the timeline.",
  });
  if (!ok) return;
  const b = $("remove-samples");
  b.disabled = true;
  try {
    const r = (await post("/remove-samples")).data || {};
    const good = r.kind === "trash";
    notice(r.reply || "Done.", good ? "ok" : r.kind === "error" || r.kind === "busy" || r.kind === "syncing" ? true : "");
    if (good) say(r.reply);
    refreshAll();
  } catch (e) { if (!(e instanceof Locked)) notice("I couldn't reach the server. Try again in a moment.", true); }
  b.disabled = false;
};

/* ---------- start ---------- */
(function init() {
  const lay = prefs.get("rw_layout");
  if (lay === "list" || lay === "grid") S.layout = lay;
  const co = prefs.get("rw_copilot");
  if (!phone()) setCopilot(floating() ? false : co !== "0");
  const past = store.get("rw_log");
  if (Array.isArray(past) && past.length) {
    log.innerHTML = past.join("");
    log.querySelectorAll(".msg.busy, .ask-row").forEach(m => m.remove());
    log.querySelectorAll(".stepper.running").forEach(st => st.closest(".msg")?.remove());  // live cards don't survive a reload
    log.querySelectorAll(".plist input").forEach(i => { i.disabled = true; });
  } else say("Hi, I'm Rewind. Drop your paperwork in and I'll sort it, remember it and handle the dull parts. Every step I take lands on your timeline, so you can go back, or forward again, whenever you like.");
  paintAcctBtn(); loadAccount();
  const flash = store.get("rw_flash");
  if (flash) { store.del("rw_flash"); setTimeout(() => notice(flash, "ok"), 300); }
  const rew = store.get("rw_rewound");
  store.del("rw_rewound");
  store.del("rw_jump");
  if (rew && typeof rew.secs === "number") {
    splice((rew.reset ? "Back to the start in " : "Rewound in ") + rew.secs.toFixed(1) + " s");
    toast(rew.secs);
    travelCard(rew.label || (rew.reset ? "Went back to the start" : "Travelled in time"));
    // memory rebuilds after every travel: show the skeleton from the first paint, not a moment later
    warmSince = Date.now(); $("warm").hidden = false; document.body.classList.add("warming");
    saveLog();
  }
  setView(store.get("rw_view") || "overview");
  scrollLog();
  if (document.fonts) document.fonts.ready.then(scrollLog);
  recordBoot();
  const pvPath = store.get("rw_preview");
  refreshAll(!!rew).then(() => {
    if (pvPath && (findDoc(pvPath) || /^trash\//.test(pvPath))) openPreview(pvPath);
    pollStatus();
  });
})();
