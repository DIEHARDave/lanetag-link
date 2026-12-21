const $ = id => document.getElementById(id);
if (new URLSearchParams(location.search).has("embed")) document.documentElement.classList.add("embed");
// In a frame of another site (Pegboard Online's LaneTag tab): what grants or
// changes things is only in Link's own tab, so a framing page can't trick a
// click on it. Inside PrintWarden (same site) everything is there.
const XFRAMED = (() => { if (window.top === window.self) return false; try { void window.top.location.href; return false; } catch (e) { return true; } })();
if (XFRAMED) document.documentElement.classList.add("xframed");
// Values from printers, Stations and Spoolman: a slot is a number, a color six hex digits.
const slotNum = v => Math.max(0, Math.trunc(Number(v)) || 0);
const hexColor = v => /^[0-9a-fA-F]{6}$/.test(String(v || "")) ? String(v) : "";
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
async function api(path, body) {
  const opt = body === undefined ? {} : {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)};
  const r = await fetch(path, opt);
  let data = {};
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}
function setStatus(el, text, ok) {
  el.textContent = text || "";
  el.className = (el.id === "scanStatus" ? "status " : "msg ") + (ok === true ? "ok" : ok === false ? "bad" : "");
  el.classList.toggle("hidden", !text);
}
function showTab(tab) {
  document.querySelectorAll("nav button").forEach(x => x.classList.toggle("on", x.dataset.tab === tab));
  document.querySelectorAll("section").forEach(s => s.classList.toggle("on", s.id === tab));
}
document.querySelectorAll("nav button").forEach(b => b.onclick = () => { showTab(b.dataset.tab); history.replaceState(null, "", "#" + b.dataset.tab); });
if (["scan", "printers", "settings"].includes(location.hash.slice(1))) {
  showTab(location.hash.slice(1));
  addEventListener("load", () => scrollTo(0, 0));  // the #tab is a section id: don't jump down to it
}

// Labels as on the Station's page.
const METHODS = {ff_nfc: "LaneTag for Klipper", lanetag_klipper: "LaneTag for Klipper", zmod_basic: "Zmod basic", stock: "Stock firmware", snapmaker: "Extended firmware", snapmaker_stock: "Stock firmware", bambu: "LAN mode (MQTT)", creality_cfs: "Stock firmware (CFS)", anycubic_ace: "LAN mode (ACE)", qidi_box: "Stock firmware (Box)", happy_hare: "Happy Hare MMU", afc: "AFC (Box Turtle, ...)", lane_data: "Moonraker lane data", spoolman: "Spoolman API"};
const MODELS = {ad5x: "Flashforge AD5X", creator5: "Flashforge Creator 5", snapmaker_u1: "Snapmaker U1", bambu: "Bambu Lab", ad5m: "Flashforge AD5M (Zmod / Forge-X)", creality: "Creality K1 / K2 / Hi", anycubic: "Anycubic Kobra (ACE)", qidi: "Qidi Plus4 / Q2 / Max4", klipper: "Klipper", spoolman: "Spoolman (no printer)"};
const U1 = "snapmaker_u1";
const isPlugin = p => p && (p.method === "lanetag_klipper" || p.method === "ff_nfc");
const describePrinter = p => [MODELS[p.model] || p.model, METHODS[p.method]].filter(Boolean).join(", ");

let printers = [], access = {}, rd = {ports: [], reader: {state: "closed"}, scale_reader: {state: "closed"}, target: {printer: "", slot: 0}};
let scans = [], cleared = 0, slots = {}, busy = false, sm = {url: "", scale: {auto_send: true, window: 120, min_weight: 50}};
const targetPrinter = () => printers.find(p => p.id === rd.target.printer);

// --- header -----------------------------------------------------------------
function renderHeader() {
  const r = rd.reader, pill = $("readerPill");
  if (typeof SRC !== "undefined" && SRC !== "local") {
    const x = stOf(), ok = stat && stat.reader && stat.reader.ok;
    pill.hidden = false;
    pill.textContent = (x ? x.name : "Station") + ": " + (stErr ? "not answering" : !stat ? "connecting…" : ok ? stat.reader.name : "reader not working");
    pill.title = "LaneTag Station" + (x ? " at " + x.host : "") + (stErr ? "\n" + stErr : stat && stat.reader && stat.reader.error ? "\n" + stat.reader.error : "");
    pill.className = "pill " + (stat && !stErr && ok ? "ok" : "bad");
    $("scalePill").classList.add("hidden");
    const sp0 = $("spoolmanPill");
    sp0.textContent = sm.url ? "Spoolman " + sm.url.replace(/^https?:\/\//, "") : "No Spoolman";
    sp0.className = "pill " + (sm.url ? "ok" : "");
    return;
  }
  pill.hidden = !READERS;
  pill.textContent = r.state === "connected" ? r.name : r.state === "closed" ? "No reader" : r.error || "Reader not answering";
  pill.title = r.error || "";
  pill.className = "pill " + (r.state === "connected" ? "ok" : "bad");
  // The scale-only Bridge, when one is open or kept from last time.
  const sr = rd.scale_reader || {state: "closed"}, sp2 = $("scalePill");
  sp2.classList.toggle("hidden", sr.state === "closed");
  const sc = sr.scale;
  sp2.textContent = sr.state !== "connected" ? "Scale: " + (sr.error || "not answering") :
    "Scale: " + (sc && sc.state === "connected" ? (sc.device || sc.source) + (sc.grams != null ? " · " + Math.round(sc.grams) + " g" : "")
      : sc ? (sc.device || sc.source || "scale") + " " + (sc.state || "off") : sr.name);
  sp2.title = sr.name + (sr.error ? " · " + sr.error : "");
  sp2.className = "pill " + (sr.state === "connected" && sc && sc.state === "connected" ? "ok" : "bad") + (sr.state === "closed" ? " hidden" : "");
  if (!READERS) sp2.className = "pill hidden";
  const sp = $("spoolmanPill");
  sp.textContent = sm.url ? "Spoolman " + sm.url.replace(/^https?:\/\//, "") : "No Spoolman";
  sp.className = "pill " + (sm.url ? "ok" : "");
}

// --- scan tab ---------------------------------------------------------------
function renderTarget() {
  if (SRC !== "local") return stTarget();
  const sel = $("target");
  const opts = `<option value="page">This page only (test scans)</option><option value="">${sm.url ? "No printer (Spoolman only)" : "No printer"}</option>` +
    printers.filter(p => p.kind === "moonraker").map(p => `<option value="${esc(p.id)}">${esc(p.name)} — ${esc(describePrinter(p))}</option>`).join("");
  if (sel.dataset.opts !== opts) { sel.innerHTML = opts; sel.dataset.opts = opts; }
  if (document.activeElement !== sel) sel.value = rd.target.printer || "";
  const p = targetPrinter(), sl = p && slots[p.id], fixed = rd.target.slot;
  const label = n => ((sl && sl.slots || []).find(x => x.slot === n) || {}).label || "slot " + n;
  $("targetHint").textContent = rd.target.printer === "page" ? "Test scans: each tag shows here and goes nowhere, no printer and no Spoolman." :
    !p ? (sm.url ? "Scans are looked up in Spoolman, and the scale's weights go to their spools; no printer." : "Scans show here; no printer." + (printers.length ? "" : " Add printers on the Printers tab.")) :
    fixed ? `This reader is fixed to ${label(fixed)}: scans go straight into it.` :
    isPlugin(p) ? "Scans go straight to the printer, which asks for the slot on its screen." :
    "This printer has no LaneTag for Klipper: Link can send scans only to printers that have it, for now.";
}
$("target").onchange = async () => {
  if (SRC !== "local") { try { const v = $("target").value; await (v === "page" ? stApi("page_only", {on: true}) : stApi("active", {printer: +v})); } catch (e) { setStatus($("scanStatus"), e.message, false); } return pollStation(); }
  try { rd.target = (await api("api/target", {printer: $("target").value, slot: 0})).target; } catch (e) { setStatus($("scanStatus"), e.message, false); }
  renderTarget(); loadSlots(true);
};

function age(t) { const s = Math.max(0, Math.round(Date.now() / 1000 - t)); return s < 60 ? s + " s" : Math.round(s / 60) + " min"; }
function current() { const s = scans[0]; return s && s.id > cleared ? s : null; }
const waiting = s => s && s.sent && s.sent.outcome === "prompt" && s.sent.printer === rd.target.printer;

const OUTCOME = {prompt: "asks for the slot on its screen; or click a slot below", no_slot: "has no such slot",
  disabled: "has NFC turned off", printing: "is printing: the scan was ignored", no_data: "couldn't read the tag's data",
  refused: "refused the scan", unknown: "took the scan but didn't say what it did with it"};
function scanStatus(s) {
  if (s.page_only) return ["Shown here only (test scans): not sent to a printer or Spoolman", true];
  if (s.incomplete) return ["The tag left the reader too soon: hold it still and read it again.", false];
  const t = s.sent;
  if (!t) return ["", undefined];
  const name = (printers.find(p => p.id === t.printer) || {}).name || "The printer";
  if (t.state === "sending") return [`Sending to ${name}…`, undefined];
  if (t.state === "failed") return [`${name}: ${t.message}`, false];
  if (t.outcome === "assigned") return [t.message || `${name}: assigned`, true];
  if (t.outcome === "error") return [`${name}: ${t.message}`, false];
  const extra = [t.message, t.spoolman].filter(Boolean).join("; ");
  return [`${name} ${OUTCOME[t.outcome] || t.outcome}` + (extra ? ` (${extra})` : ""), t.outcome === "prompt" ? undefined : false];
}
function renderScan() {
  if (SRC !== "local") return stScan();
  const s = current(), f = (s && s.filament) || {}, ps = (s && s.sent && s.sent.scan) || {};
  const color = f.color ? "#" + f.color : ps.color ? "#" + ps.color : "";
  $("swatch").style.background = color || "";
  if (!s) {
    $("scanTitle").textContent = "Waiting for a tag";
    $("scanSub").textContent = "Hold a spool's tag on the reader.";
    $("chips").innerHTML = "";
    setStatus($("scanStatus"), "");
  } else {
    $("scanTitle").textContent = ps.title || s.title || "Tag " + s.uid;
    $("scanSub").textContent = `${s.describe} · ${age(s.time)} ago`;
    const chips = [];
    chips.push(f.format ? f.format + " tag" : ps.format ? ps.format + " tag" : "Format decoded on the printer only");
    const mat = f.material || ps.material;
    if (mat) chips.push(mat + (f.modifiers && f.modifiers.length ? " " + f.modifiers.join(" ") : ""));
    if (color) chips.push(color.toUpperCase());
    if (f.nozzle_min || f.nozzle_max) chips.push("Nozzle " + [f.nozzle_min, f.nozzle_max].filter(Boolean).join("–") + " °C");
    if (f.bed_temp) chips.push("Bed " + f.bed_temp + " °C");
    if (f.weight) chips.push(f.weight + " g");
    const spool = (s.spool && s.spool.id) || ps.spool_id || f.spool_id;
    if (spool) chips.push("Spoolman #" + spool + (s.spool && s.spool.remaining_weight != null ? ` · ${s.spool.remaining_weight} g left` : ""));
    else if (s.spoolman_note && sm.url) chips.push("Spoolman: " + s.spoolman_note);
    $("chips").innerHTML = chips.map(c => `<span class="chip">${esc(c)}</span>`).join("");
    const [text, ok] = scanStatus(s);
    setStatus($("scanStatus"), text, ok);
  }
  const p = targetPrinter();
  $("resend").classList.toggle("hidden", !(s && !s.incomplete && p && isPlugin(p)));
  $("cancel").classList.toggle("hidden", !waiting(s));
  $("clearScan").classList.toggle("hidden", !s);
  $("rescan").disabled = rd.reader.state !== "connected";
}
function renderSlots() {
  if (SRC !== "local") return stSlotsRender();
  const el = $("slots"), hint = $("slotsHint"), p = targetPrinter(), s = current();
  if (!p) { el.innerHTML = ""; hint.textContent = ""; return; }
  const sl = slots[p.id];
  if (!sl) { el.innerHTML = ""; hint.textContent = "Loading slots…"; return; }
  if (!sl.ok) { el.innerHTML = ""; hint.textContent = "Printer: " + (sl.error || "not reachable"); return; }
  const w = waiting(s), next = rd.target.slot, list = sl.slots || [];
  const nextName = next && list.find(x => x.slot === next);
  hint.textContent = w ? "Click a slot to put this spool in it." :
    nextName && list.length === 1 ? `Every scan goes into ${nextName.label}, the printer's only one.` :
    nextName ? `The next scan goes into ${nextName.label}. Click another ${p.model === U1 ? "head" : "slot, or Ask,"} to change that.` :
    "The printer asks where each scan goes. Click a slot to send every scan there instead.";
  const mark = on => on && !w ? "<br><em>next scan</em>" : "";
  const tiles = w || p.model === U1 || list.length === 1 ? [] :
    [`<button class="slot${next ? "" : " next"}" data-slot="0" ${busy ? "disabled" : ""}><i class="q">?</i><div><b>Ask</b><span>on the printer's screen${mark(!next)}</span></div></button>`];
  for (const x of list) {
    const c = hexColor(x.color) ? `background:#${hexColor(x.color)}` : "";
    const what = [x.material && x.material !== "?" ? x.material : "", x.loaded ? "loaded" : "empty"].filter(Boolean).join(" · ");
    const on = x.slot === next;
    tiles.push(`<button class="slot${on && !w ? " next" : ""}" data-slot="${slotNum(x.slot)}" ${busy ? "disabled" : ""}><i style="${c}"></i><div><b>${esc(x.label || "Slot " + x.slot)}</b><span>${esc(what)}${mark(on)}</span></div></button>`);
  }
  el.innerHTML = tiles.join("");
  el.querySelectorAll("button").forEach(b => b.onclick = () => w ? assign(+b.dataset.slot) : setFixed(+b.dataset.slot));
}
let slotsKey = "";
async function loadSlots(force) {
  const p = targetPrinter(), s = current();
  const key = (p ? p.id : "") + ":" + (s ? s.id + ":" + (s.sent ? s.sent.outcome : "") : 0);
  if (!force && key === slotsKey) return;
  slotsKey = key;
  if (!p) { renderSlots(); return; }
  try { const r = (await api(`api/printers/${p.id}/slots`)).result; slots[p.id] = {ok: true, slots: r.slots || []}; }
  catch (e) { slots[p.id] = {ok: false, error: e.message}; }
  renderSlots(); renderTarget();
}
async function setFixed(slot) {
  busy = true; renderSlots();
  try { rd.target = (await api("api/target", {printer: rd.target.printer, slot})).target; } catch (e) { setStatus($("scanStatus"), e.message, false); }
  busy = false; renderSlots(); renderTarget();
}
async function assign(slot) {
  const s = current();
  busy = true; renderSlots();
  setStatus($("scanStatus"), "Sending…");
  try {
    const r = (await api(`api/printers/${s.sent.printer}/assign`, {slot})).result;
    Object.assign(s.sent, {outcome: "assigned", message: r.message || ""});
  } catch (e) { s.sent.message = e.message; s.sent.outcome = "error"; }
  busy = false; renderScan(); loadSlots(true);
}
$("cancel").onclick = async () => {
  if (SRC !== "local") return stDo("cancel", {printer: stat ? stat.active : 0});
  const s = current();
  try { await api(`api/printers/${s.sent.printer}/cancel`, {}); Object.assign(s.sent, {outcome: "refused", message: "cancelled"}); }
  catch (e) { setStatus($("scanStatus"), e.message, false); return; }
  renderScan(); renderSlots();
};
$("resend").onclick = async () => { if (SRC !== "local") return stDo("resend", {printer: stat ? stat.active : 0}); try { await api(`api/scans/${current().id}/resend`, {}); } catch (e) { setStatus($("scanStatus"), e.message, false); } };
$("rescan").onclick = async () => { if (SRC !== "local") return stDo("rescan", {}); try { await api("api/rescan", {}); } catch (e) { setStatus($("scanStatus"), e.message, false); } };
$("clearScan").onclick = () => { if (SRC !== "local") return stDo("clear", {}); cleared = scans[0] ? scans[0].id : 0; renderScan(); renderSlots(); renderScale(); };

// The scale: the scale-only Bridge when one is open, else the reader's own.
function activeScale() { return rd.scale_reader && rd.scale_reader.state !== "closed" ? rd.scale_reader.scale : rd.reader.scale; }
function renderScale() {
  if (SRC !== "local") return stScale();
  const sc = activeScale();
  $("scaleCard").classList.toggle("hidden", !sc);
  if (!sc) return;
  const on = sc.state === "connected", has = on && sc.grams != null, name = sc.device || sc.source;
  const fam = sc.family && sc.family !== name ? " (" + sc.family + ")" : "";
  const hx = sc.source === "hx711";
  $("scaleCal").classList.toggle("hidden", !hx);
  $("scaleWeight").textContent = has ? Math.round(sc.grams) + " g" : "–";
  $("scaleState").textContent = hx ?
    (sc.state === "no_answer" ? "No answer from the HX711; check its wiring" : sc.state !== "connected" ? "HX711: " + (sc.error || "off")
      : sc.calibrated === false ? "HX711: not calibrated yet; Tare with the pan empty, then Calibrate with a known weight"
      : "HX711" + (has ? (sc.settled ? ", settled" : ", settling...") : "")) :
    on ? name + fam + (has ? (sc.settled ? ", settled" : ", settling...") : sc.needs_zero ? ": zero not known yet; empty the pan and wait, or press Pan is empty" : ", waiting for a weight")
    : sc.state === "connecting" ? "Connecting to " + name + "..."
    : "Looking for " + name + "; switch it on" + (sc.error ? " (" + sc.error + ")" : "");
  const s = current();
  $("scaleSend").disabled = !has || !sc.settled || sc.grams <= 0 || !s || !s.spool;
  $("scaleSend").title = !sm.url ? "Set up Spoolman on the Printers tab" : s && !s.spool ? "The last tag has no Spoolman spool" : "";
  $("scaleTare").textContent = sc.family === "AiLink" ? "Pan is empty" : "Tare";
  $("scaleTare").disabled = !sc.can_tare;
  if (s && s.weight) setStatus($("scaleMsg"), s.weight.message, s.weight.ok);
  $("scaleUndo").classList.toggle("hidden", !(s && s.weight && s.weight.can_undo));
}
async function scaleAction(body) {
  if (SRC !== "local") return stDo("scale", body, $("scaleMsg"));
  try { await api("api/scale", body); setStatus($("scaleMsg"), ""); } catch (e) { setStatus($("scaleMsg"), e.message, false); }
}
$("scaleTare").onclick = () => scaleAction({tare: true});
$("scaleCalibrate").onclick = () => scaleAction({calibrate: +$("scaleKnown").value});
$("scaleUndo").onclick = async () => {
  if (SRC !== "local") return confirm("Undo the weight sent for this scan? Spoolman gets back the amount the spool had before it.") && stDo("scale", {undo: true}, $("scaleMsg"));
  const s = current();
  if (!confirm(`Undo the weight sent for ${s.spool ? s.spool.title : "this spool"}? Spoolman gets back the amount it had before this scan.`)) return;
  try { await api(`api/scans/${s.id}/undo_weight`, {}); } catch (e) { setStatus($("scaleMsg"), e.message, false); }
};
$("scaleSend").onclick = async () => {
  if (SRC !== "local") return stDo("scale", {send: true}, $("scaleMsg"));
  try { await api(`api/scans/${current().id}/weigh`, {}); } catch (e) { setStatus($("scaleMsg"), e.message, false); }
};


// --- LaneTag Stations: the Scan tab for a Station on the network --------------
// The same cards as the Station's own page, filled from its /api/status through
// Link (api/stations/<id>/...), with the Station page's rules and wording.
let SRC = "local", STATIONS = [], stat = null, stErr = "", stSlots = null, stSlotsKey = "", stTimer = null, stBusy = false;
const stOf = () => STATIONS.find(x => x.id === SRC);
const stApi = (path, body) => api(`api/stations/${SRC}/${path}`, body);
async function stDo(action, body, msgEl) {
  try { const r = await stApi(action, body); if (r && r.message) setStatus(msgEl || $("scanStatus"), r.message, r.ok); }
  catch (e) { setStatus(msgEl || $("scanStatus"), e.message, false); }
  pollStation();
}
function renderSource() {
  const opts = (READERS ? [["local", "This computer"]] : []).concat(STATIONS.map(x => [x.id, x.name + " (LaneTag Station)"]));
  const sel = $("source"), html = opts.map(([v, t]) => `<option value="${esc(v)}">${esc(t)}</option>`).join("");
  if (sel.dataset.opts !== html) { sel.innerHTML = html; sel.dataset.opts = html; }
  sel.value = SRC;
  $("sourceRow").hidden = opts.length < 2;
  $("targetLabel").style.marginTop = opts.length < 2 ? "0" : "";
  const x = stOf();
  $("sourceHint").innerHTML = !x ? "" : stErr ? esc(stErr) :
    stat ? `${esc(stat.product || "LaneTag Station")} ${esc(stat.version || "")} · ${esc(stat.reader ? stat.reader.name : "")}${stat.reader && !stat.reader.ok ? " (not working)" : ""} · <a href="http://${esc(x.host)}/" target="_blank" rel="noopener">its own page</a>` : "Asking the Station…";
}
function chooseSource(v) {
  SRC = STATIONS.some(x => x.id === v) ? v : READERS ? "local" : (STATIONS[0] || {}).id || "local";
  try { localStorage.setItem("lanetag-link.source", SRC); } catch (e) {}
  stat = null; stErr = ""; stSlots = null; stSlotsKey = "";
  clearInterval(stTimer);
  if (SRC !== "local") { pollStation(); stTimer = setInterval(pollStation, 1500); }
  renderAll();
  if (SRC === "local") loadSlots(true);
}
$("source").onchange = () => chooseSource($("source").value);
async function pollStation() {
  const id = SRC;
  if (id === "local") return;
  try { const r = await stApi("status"); if (SRC !== id) return; stat = r; stErr = ""; }
  catch (e) { if (SRC !== id) return; stErr = e.message; }
  renderHeader(); renderSource(); renderTarget(); renderScan(); renderSlots(); renderScale();
  stLoadSlots(false);
}
const stPrinter = () => stat && stat.printers ? stat.printers[stat.active] : null;
function stTarget() {
  const sel = $("target"), ps = (stat && stat.printers) || [];
  const opts = `<option value="page">This page only (test scans)</option>` +
    ps.map((p, i) => `<option value="${i}">${esc(p.name)} — ${esc(describePrinter(p))}</option>`).join("");
  if (sel.dataset.opts !== opts) { sel.innerHTML = opts; sel.dataset.opts = opts; }
  sel.disabled = false;
  if (document.activeElement !== sel && stat) sel.value = stat.page_only ? "page" : String(stat.active);
  const p = stPrinter();
  const label = n => ((stSlots && stSlots.slots) || []).find(x => x.slot === n)?.label || "slot " + n;
  $("targetHint").textContent = !stat ? "" : stat.page_only ? "Test scans: each tag shows here and goes nowhere, no printer and no Spoolman. Pick a printer to send scans again (a restart of the Station does too)." :
    !p ? "Add printers on the Station's own page." :
    p.slot ? `This reader is fixed to ${label(p.slot)}: scans go straight into it.` :
    p.method === "ff_nfc" ? "Scans go straight to the printer, which asks for the slot on its screen." :
    "Keep this page open: after each scan, pick the slot below. This printer's screen cannot ask, and nothing is set until you do. To skip this, click a slot below to send every scan there.";
}
function stScan() {
  const s = stat && stat.scan, f = (s && s.filament) || {};
  const color = f.color ? "#" + f.color : "";
  $("swatch").style.background = color || "";
  if (!s) {
    $("scanTitle").textContent = "Waiting for a tag";
    $("scanSub").textContent = "Hold a spool's tag on the Station's reader.";
    $("chips").innerHTML = "";
    setStatus($("scanStatus"), "");
  } else {
    $("scanTitle").textContent = s.printer_title || f.title || "Tag " + s.uid;
    $("scanSub").textContent = `${s.describe} · ${s.age < 60 ? s.age + " s" : Math.round(s.age / 60) + " min"} ago`;
    const chips = [];
    chips.push(f.format ? f.format + " tag" : "Format decoded on the printer only");
    if (f.material) chips.push(f.material + (f.modifiers ? " " + f.modifiers : ""));
    if (color) chips.push(color.toUpperCase());
    if (f.nozzle_min || f.nozzle_max) chips.push("Nozzle " + [f.nozzle_min, f.nozzle_max].filter(Boolean).join("–") + " °C");
    if (f.bed_temp) chips.push("Bed " + f.bed_temp + " °C");
    if (f.weight) chips.push(f.weight + " g");
    if (s.printer_spool || f.spool_id) chips.push("Spoolman #" + (s.printer_spool || f.spool_id));
    $("chips").innerHTML = chips.map(c => `<span class="chip">${esc(c)}</span>`).join("");
    setStatus($("scanStatus"), s.status, s.status ? s.ok : undefined);
  }
  const p = stPrinter();
  $("resend").classList.toggle("hidden", !(s && p && p.method === "ff_nfc") || stat.page_only);
  $("cancel").classList.toggle("hidden", !(s && s.waiting));
  $("clearScan").classList.toggle("hidden", !s);
  $("rescan").disabled = !(stat && stat.reader && stat.reader.ok);
}
async function stLoadSlots(force) {
  if (!stat) return;
  const key = SRC + ":" + stat.active + ":" + (stat.scan ? stat.scan.id + ":" + stat.scan.status : 0);
  if (!force && key === stSlotsKey) return;
  stSlotsKey = key;
  if (!stat.printers || !stat.printers.length) { stSlots = null; renderSlots(); return; }
  try { stSlots = await api(`api/stations/${SRC}/slots?printer=${stat.active}`); } catch (e) { stSlots = {ok: false, error: e.message}; }
  renderSlots(); renderTarget();
}
function stSlotsRender() {
  const el = $("slots"), hint = $("slotsHint"), p = stPrinter(), s = stat && stat.scan;
  if (!p || (stat && stat.page_only)) { el.innerHTML = ""; hint.textContent = ""; return; }
  if (!stSlots) { el.innerHTML = ""; hint.textContent = "Loading slots…"; return; }
  if (!stSlots.ok) { el.innerHTML = ""; hint.textContent = "Printer: " + (stSlots.error || "not reachable"); return; }
  const w = s && s.waiting, next = p.slot, list = stSlots.slots || [];
  const nextName = next && list.find(x => x.slot === next);
  hint.textContent = w ? "Click a slot to put this spool in it." :
    p.model === "spoolman" ? "Every scan is looked up in Spoolman." :
    nextName && list.length === 1 ? `Every scan goes into ${nextName.label}, the printer's only one.` :
    nextName ? `The next scan goes into ${nextName.label}. Click another ${p.model === U1 ? "head" : "slot, or Ask,"} to change that.` :
    "The printer asks where each scan goes. Click a slot to send every scan there instead.";
  const mark = on => on && !w ? "<br><em>next scan</em>" : "";
  const ask = p.method === "ff_nfc" ? "on the printer's screen" : "on this page";
  const tiles = w || p.model === U1 || list.length === 1 ? [] :
    [`<button class="slot${next ? "" : " next"}" data-slot="0" ${stBusy ? "disabled" : ""}><i class="q">?</i><div><b>Ask</b><span>${ask}${mark(!next)}</span></div></button>`];
  for (const x of list) {
    const c = hexColor(x.color) ? `background:#${hexColor(x.color)}` : "";
    const what = p.model === "spoolman" ? "version " + x.material :
      [x.material && x.material !== "?" ? x.material : "", x.loaded ? "loaded" : "empty"].filter(Boolean).join(" · ");
    const on = x.slot === next;
    tiles.push(`<button class="slot${on && !w ? " next" : ""}" data-slot="${slotNum(x.slot)}" ${stBusy ? "disabled" : ""}><i style="${c}"></i><div><b>${esc(x.label)}</b><span>${esc(what)}${mark(on)}</span></div></button>`);
  }
  el.innerHTML = tiles.join("");
  el.querySelectorAll("button").forEach(b => b.onclick = async () => {
    stBusy = true; stSlotsRender();
    if (w) setStatus($("scanStatus"), "Sending…");
    try {
      const r = await stApi(w ? "assign" : "fixed_slot", {printer: stat.active, slot: +b.dataset.slot});
      if (w) setStatus($("scanStatus"), r.message || r.error, r.ok);
    } catch (e) { setStatus($("scanStatus"), e.message, false); }
    stBusy = false; stSlotsKey = ""; pollStation();
  });
}
function stScale() {
  const sc = stat && stat.scale;
  $("scaleCard").classList.toggle("hidden", !sc || !sc.enabled);
  if (!sc || !sc.enabled) return;
  const on = sc.state === "connected", has = on && sc.grams !== undefined, name = sc.device || sc.name || "the scale";
  const fam = sc.family && sc.family !== name ? " (" + sc.family + ")" : "";
  const hx = sc.source === "hx711";
  $("scaleCal").classList.toggle("hidden", !hx);
  $("scaleWeight").textContent = has ? sc.grams + " g" : "–";
  $("scaleState").textContent = hx ?
    (sc.state === "no_answer" ? "No answer from the HX711 (" + sc.pins + "); check its wiring" : sc.state !== "connected" ? "HX711: " + (sc.error || "off")
      : !sc.calibrated ? "HX711 (" + sc.pins + "): not calibrated yet; Tare with the pan empty, then Calibrate with a known weight"
      : "HX711" + (has ? (sc.settled ? ", settled" : ", settling...") : "")) :
    on ? name + fam + (has ? (sc.settled ? ", settled" : ", settling...") : sc.needs_zero ? ": zero not known yet; empty the pan and wait, or press Pan is empty" : ", waiting for a weight")
    : sc.state === "connecting" ? "Connecting to " + name + "..."
    : "Looking for " + name + "; switch it on" + (sc.error ? " (" + sc.error + ")" : "");
  $("scaleSend").disabled = !has || !sc.settled || sc.grams <= 0 || !stat.scan || stat.page_only;
  $("scaleSend").title = "";
  $("scaleTare").textContent = sc.family === "AiLink" ? "Pan is empty" : "Tare";
  $("scaleTare").disabled = !sc.can_tare;
  $("scaleUndo").classList.toggle("hidden", !sc.can_undo);
}

// Stations on the Printers tab
let stEditing = null;
function renderStations() {
  $("stationList").innerHTML = STATIONS.length ? STATIONS.map(x =>
    `<div class="found"><div><b>${esc(x.name)}</b><span class="muted">${esc(x.host)}${x.password_set ? " · page password saved" : ""} · <a href="http://${esc(x.host)}/" target="_blank" rel="noopener">its own page</a></span></div>
      <button class="btn own-tab-only" data-st-edit="${esc(x.id)}">Edit</button><button class="btn danger own-tab-only" data-st-rm="${esc(x.id)}">Remove</button></div>`).join("")
    : `<div class="hint">No Stations yet.</div>`;
  document.querySelectorAll("[data-st-edit]").forEach(b => b.onclick = () => {
    stEditing = STATIONS.find(x => x.id === b.dataset.stEdit);
    $("stName").value = stEditing.name; $("stHost").value = stEditing.host; $("stPass").value = "";
    $("stPass").placeholder = stEditing.password_set ? "(saved; type to replace)" : "";
    $("stSave").textContent = "Save Station"; $("stCancelEdit").classList.remove("hidden");
  });
  document.querySelectorAll("[data-st-rm]").forEach(b => b.onclick = async () => {
    const x = STATIONS.find(y => y.id === b.dataset.stRm);
    if (!confirm(`Remove ${x.name} from Link? (Nothing on the Station changes.)`)) return;
    try { await api(`api/stations/${x.id}/delete`, {}); } catch (e) { setStatus($("stMsg"), e.message, false); }
    loadStations();
  });
}
function stFormReset() { stEditing = null; $("stName").value = $("stHost").value = $("stPass").value = ""; $("stPass").placeholder = ""; $("stSave").textContent = "Add Station"; $("stCancelEdit").classList.add("hidden"); }
$("stCancelEdit").onclick = stFormReset;
$("stSave").onclick = async () => {
  const body = {name: $("stName").value.trim(), host: $("stHost").value.trim()};
  if (stEditing) body.id = stEditing.id;
  if ($("stPass").value || !stEditing) body.password = $("stPass").value;
  const added = !stEditing;
  setStatus($("stMsg"), "Asking the Station…");
  try {
    const r = await api("api/stations", body);
    setStatus($("stMsg"), `${r.station.name}: ${r.status.product || "LaneTag Station"} ${r.status.version || ""}, ${r.status.printers.length} printer(s)`, true);
    stFormReset(); await loadStations();
    if (added && SRC === "local" && !READERS) chooseSource(r.station.id);
  } catch (e) { setStatus($("stMsg"), e.message, false); }
};
async function loadStations() {
  try { STATIONS = (await api("api/stations")).stations; } catch (e) { STATIONS = []; }
  renderStations(); updateScanTab();
  if (SRC !== "local" && !STATIONS.some(x => x.id === SRC)) chooseSource("local");
  else if (SRC === "local" && !READERS && STATIONS.length) chooseSource(STATIONS[0].id);
  renderSource();
}
// The Scan tab shows when this computer has readers or a Station is set up.
function updateScanTab() {
  const any = READERS || STATIONS.length > 0;
  document.querySelector('nav button[data-tab="scan"]').hidden = !any;
  if (!any && $("scan").classList.contains("on")) showTab("printers");
}

// --- printers tab -------------------------------------------------------------
function accessChips(p) {
  if (p.kind !== "moonraker") return "";
  const a = access[p.id];
  if (!a) return `<span class="chip">Access not checked</span>`;
  if (a.loading) return `<span class="chip">Checking…</span>`;
  if (a.failed) return `<span class="chip bad">${esc(a.failed)}</span>`;
  if (!a.reachable) return `<span class="chip bad">No answer</span>`;
  const c = [];
  if (a.trusted) c.push(`<span class="chip ok" title="Moonraker trusts ${esc(a.link_ip)}">Link: trusted</span>`);
  else if (a.api_key_ok) c.push(`<span class="chip ok">Link: API key</span>`);
  else c.push(`<span class="chip bad" title="${esc(a.link_ip)} is not in trusted_clients">${a.api_key_ok === false ? "Link: API key refused" : "Link: not trusted"}</span>`);
  for (const [o, ok] of Object.entries(a.origins || {}))
    c.push(`<span class="chip ${ok ? "ok" : ok === false ? "bad" : "warn"}" title="${esc(o)}">${esc(o.replace(/^https?:\/\//, ""))}: ${ok ? "allowed" : ok === false ? "blocked" : "?"}</span>`);
  if (a.state) c.push(`<span class="chip">Last status: ${esc(a.state)}</span>`);
  return c.join("");
}
function renderPrinters() {
  $("printerList").innerHTML = printers.length ? printers.map((p, i) => {
    const a = access[p.id], needs = a && a.needs && Object.keys(a.needs).length;
    const port = p.kind === "moonraker" && p.moonraker_port !== 7125 ? ":" + p.moonraker_port : "";
    if (p.pending) return `<div class="printer"><b>${esc(p.name)}</b> <span class="muted">${esc(p.host + port)}</span>
      <div class="chips"><span class="chip warn">Shared by ${esc(p.shared_by || "a web page")}: waiting for your approval</span></div>
      <div class="actions own-tab-only"><button class="btn primary" data-approve="${i}">Approve</button><button class="btn danger" data-remove="${i}">Ignore</button></div></div>`;
    return `<div class="printer"><b>${esc(p.name)}</b> <span class="muted">${esc(describePrinter(p))} · ${esc(p.host + port)}</span>
      <div class="chips">${accessChips(p)}</div>
      <div class="actions">${p.kind === "moonraker" ? `<button class="btn" data-check="${i}">Check</button><button class="btn${needs ? " primary" : ""}" data-fix="${i}">Fix access</button>` : ""}
        <button class="btn" data-edit="${i}">Edit</button><button class="btn danger own-tab-only" data-remove="${i}">Remove</button></div></div>`;
  }).join("") : `<div class="hint">No printers yet: find them, or add one by its address.</div>`;
  document.querySelectorAll("[data-check]").forEach(b => b.onclick = () => checkOne(printers[+b.dataset.check].id));
  document.querySelectorAll("[data-fix]").forEach(b => b.onclick = () => openFix(printers[+b.dataset.fix]));
  document.querySelectorAll("[data-edit]").forEach(b => b.onclick = () => openEdit(printers[+b.dataset.edit]));
  document.querySelectorAll("[data-remove]").forEach(b => b.onclick = () => removePrinter(printers[+b.dataset.remove]));
  document.querySelectorAll("[data-approve]").forEach(b => b.onclick = () => approvePrinter(printers[+b.dataset.approve]));
  renderShared();
}
async function approvePrinter(p) {
  try { await api(`api/printers/${p.id}/approve`, {}); } catch (e) { alert(e.message); }
  await loadPrinters(); checkOne(p.id);
}
// What web pages shared (printers, a Spoolman): nothing is used until approved here.
function renderShared() {
  const ps = printers.filter(p => p.pending), sms = (sm && sm.pending) || [];
  const rows = ps.map(p => `<li><b>${esc(p.name)}</b> ${esc(p.host)}${p.shared_by ? " · from " + esc(p.shared_by) : ""}</li>`)
    .concat(sms.map(u => `<li>Spoolman <b>${esc(u)}</b></li>`));
  // One by one: a bad entry can't hide among real ones behind one button.
  const one = ps.map(p => `<li><b>${esc(p.name)}</b> <code>${esc(p.host)}:${esc(p.moonraker_port)}</code>${p.shared_by ? " · from " + esc(p.shared_by) : ""}
      <button class="btn" data-ok-printer="${esc(p.id)}">Approve</button></li>`)
    .concat(sms.map((u, i) => `<li>Spoolman <code>${esc(u)}</code> <button class="btn" data-ok-sm="${i}">Approve</button></li>`));
  $("sharedBanners").innerHTML = one.length ? `<div class="banner own-tab-only">A web page shared these with LaneTag Link. Link uses them for web pages only once you approve each one; approve only addresses you know:<ul>${one.join("")}</ul>
    <div class="actions"><button class="btn" id="ignoreShared">Ignore all</button></div></div>` : "";
  if (!one.length) return;
  document.querySelectorAll("[data-ok-printer]").forEach(b => b.onclick = () => approvePrinter(printers.find(p => p.id === b.dataset.okPrinter)));
  document.querySelectorAll("[data-ok-sm]").forEach(b => b.onclick = async () => {
    try { await api("api/spoolman/pending", {url: sms[+b.dataset.okSm], approve: true}); } catch (e) {}
    await loadSpoolman(); await loadPrinters();
  });
  $("ignoreShared").onclick = () => answerShared(false);
}
async function answerShared(yes) {
  for (const p of printers.filter(p => p.pending)) {
    try { await api(yes ? `api/printers/${p.id}/approve` : `api/printers/${p.id}/delete`, {}); } catch (e) {}
  }
  for (const u of (sm && sm.pending) || []) {
    try { await api("api/spoolman/pending", {url: u, approve: yes}); } catch (e) {}
  }
  await loadSpoolman(); await loadPrinters();
}
async function loadPrinters() { printers = (await api("api/printers")).printers; renderPrinters(); renderTarget(); }
async function checkOne(id) {
  access[id] = {loading: true}; renderPrinters();
  try {
    const a = await api(`api/printers/${id}/access`); access[id] = a;
    // The check also refreshes the name from Fluidd / Mainsail.
    const i = printers.findIndex(p => p.id === id);
    if (a.printer && i >= 0) { printers[i] = a.printer; renderTarget(); }
  } catch (e) { access[id] = {failed: e.message}; }
  renderPrinters();
}
$("checkAll").onclick = () => printers.filter(p => p.kind === "moonraker").forEach(p => checkOne(p.id));
async function removePrinter(p) {
  if (!confirm(`Remove ${p.name} from Link? (Nothing on the printer changes.)`)) return;
  await api(`api/printers/${p.id}/delete`, {}); delete access[p.id]; loadPrinters();
}

let found = [];
function renderFound(d) {
  renderStationsFound(d);
  found = (d.found || []).filter(f => f.kind !== "station");
  const where = (d.subnets || []).join(", ") || "the network";
  const head = d.running ? `Searching ${esc(where)}… ${d.progress}%` : d.error ? esc(d.error) :
    !d.subnets || !d.subnets.length ? "" : found.length ? `Found on ${esc(where)}:` :
    `No printers found on ${esc(where)}. Printers that are off, asleep or on another network do not show up; add those by hand.`;
  const have = new Set(printers.map(p => p.host + "|" + p.kind));
  $("foundList").innerHTML = (head ? `<div class="hint">${head}</div>` : "") + found.map((f, i) => {
    const what = `${esc(MODELS[f.model] || f.kind)}${f.supported && METHODS[f.method] ? ", " + esc(METHODS[f.method]) : ""} · ${esc(f.host)}`;
    const btn = f.kind === "spoolman" ? `<button class="btn own-tab-only" data-sm="${i}">Use for Spoolman</button>` :
      have.has(f.host + "|" + f.kind) ? '<span class="muted">added</span>' : `<button class="btn own-tab-only" data-add="${i}">Add</button>`;
    return `<div class="found"><div><b>${esc(f.name)}</b><span class="muted">${what}</span>${f.note ? `<div class="hint">${esc(f.note)}</div>` : ""}</div>${btn}</div>`;
  }).join("");
  document.querySelectorAll("[data-add]").forEach(b => b.onclick = async () => {
    const f = found[+b.dataset.add];
    const r = await api("api/printers", {name: f.name, host: f.host, kind: f.kind, model: f.model, method: f.method});
    await loadPrinters(); renderFound(d);
    setStatus($("printersMsg"), `${f.name} added`, true);
    if (f.kind === "moonraker") checkOne(r.printer.id);
  });
  document.querySelectorAll("[data-sm]").forEach(b => b.onclick = () => { $("spoolmanUrl").value = found[+b.dataset.sm].host + ":7912"; saveSpoolman(); });
}
// Stations the search found: in the Stations section, each with Add Station.
// A Station with a page password doesn't say what it is: add it by its address.
let stShown = false;
function renderStationsFound(d) {
  if (!stShown) return;
  const list = (d.found || []).filter(f => f.kind === "station");
  const have = new Set((STATIONS || []).map(x => String(x.host).toLowerCase()));
  const head = d.running ? `Looking for Stations… ${d.progress}%` : d.error ? esc(d.error) : list.length ? "Found:" :
    "No Stations found. One with a page password, or asleep, doesn't show up: add it by its address above.";
  $("stFound").innerHTML = `<div class="hint">${head}</div>` + list.map((f) => {
    const added = have.has(f.host.toLowerCase());
    return `<div class="found"><div><b>${esc(f.name)}</b><span class="muted">${esc(f.note)} · ${esc(f.host)}</span></div>${added ? '<span class="muted">added</span>' : `<button class="btn own-tab-only" data-st-add="${esc(f.host)}">Add Station</button>`}</div>`;
  }).join("");
  document.querySelectorAll("[data-st-add]").forEach(b => b.onclick = async () => {
    b.disabled = true;
    setStatus($("stMsg"), "Asking the Station…");
    try {
      const r = await api("api/stations", {name: "", host: b.dataset.stAdd, password: ""});
      setStatus($("stMsg"), `${r.station.name}: ${r.status.product || "LaneTag Station"} ${r.status.version || ""}, ${r.status.printers.length} printer(s)`, true);
      await loadStations(); renderStationsFound(d);
      if (SRC === "local" && !READERS) chooseSource(r.station.id);
    } catch (e) { b.disabled = false; setStatus($("stMsg"), e.message, false); }
  });
}
$("findStations").onclick = async () => {
  stShown = true;
  try { renderFound(await api("api/discover", {})); clearTimeout(polling); pollFind(); } catch (e) { setStatus($("stMsg"), e.message, false); }
};
let polling = null;
async function pollFind() {
  const d = await api("api/discover"); renderFound(d);
  $("findPrinters").disabled = !!d.running;
  $("findStations").disabled = !!d.running;
  if (d.running) polling = setTimeout(pollFind, 800);
}
$("findPrinters").onclick = async () => {
  try { renderFound(await api("api/discover", {})); clearTimeout(polling); pollFind(); } catch (e) { setStatus($("printersMsg"), e.message, false); }
};

// Spoolman
async function findSpoolman(quiet) {
  if (!quiet) $("spoolmanFound").textContent = "Asking the printers which Spoolman they use…";
  try {
    const r = await api("api/spoolman/candidates");
    $("spoolmanList").innerHTML = r.candidates.map(c => `<option value="${esc(c.url)}">${esc(c.sources.join(", "))}</option>`).join("");
    if (!r.candidates.length) { $("spoolmanFound").textContent = quiet ? "" : "None of the printers has a Spoolman set up, and Find printers found none: enter its address."; return; }
    $("spoolmanFound").textContent = r.candidates.map(c => `${c.url.replace(/^http:\/\//, "")} (used by ${c.sources.join(", ")})`).join("; ");
    if (!$("spoolmanUrl").value) $("spoolmanUrl").value = r.candidates[0].url;
  } catch (e) { $("spoolmanFound").textContent = e.message; }
}
async function saveSpoolman() {
  setStatus($("spoolmanMsg"), "Checking…");
  try {
    const v = await api("api/spoolman", {url: $("spoolmanUrl").value});
    sm = v; renderHeader();
    setStatus($("spoolmanMsg"), v.url ? `Spoolman ${v.version} at ${v.url}` : "No Spoolman: tags are only decoded, nothing is weighed.", true);
  } catch (e) { setStatus($("spoolmanMsg"), e.message, false); }
}
$("findSpoolman").onclick = () => findSpoolman(false);
$("saveSpoolman").onclick = saveSpoolman;
async function loadSpoolman() {
  sm = await api("api/spoolman");
  $("spoolmanUrl").value = sm.url;
  $("scaleAuto").value = sm.scale.auto_send ? "1" : "0"; $("scaleWindow").value = sm.scale.window; $("scaleMin").value = sm.scale.min_weight;
  renderHeader(); renderShared();
  if (!sm.url) findSpoolman(true);
}

// --- edit / fix dialogs -------------------------------------------------------
let editing = null;
function openEdit(p) {
  editing = p || {};
  const f = $("editForm");
  $("editTitle").textContent = p && p.id ? "Edit " + p.name : "Add printer";
  for (const n of ["host", "moonraker_port", "ssh_user", "ssh_port", "ssh_key_file", "moonraker_conf", "conf_target", "restart_cmd"])
    f.elements[n].value = editing[n] ?? (n === "moonraker_port" ? 7125 : "");
  f.elements.name.value = editing.manual_name ?? "";
  const ui = {fluidd: "Fluidd", mainsail: "Mainsail"}[editing.ui_name_from];
  $("nameHint").textContent = editing.ui_name ? `Name (shown as "${editing.ui_name}", set in ${ui}; this one is used only when Fluidd and Mainsail have none)` : "Name";
  for (const n of ["api_key", "ssh_password"]) { f.elements[n].value = ""; f.elements[n].placeholder = editing[n + "_set"] ? "(saved; type to replace)" : ""; }
  const hk = $("hostKey"); hk.innerHTML = "";
  if (editing.ssh_host_key) {
    hk.innerHTML = `SSH host key: ${esc(editing.ssh_host_key)} <button type="button" class="btn" id="forgetKey">Forget it</button>`;
    $("forgetKey").onclick = async () => { await api(`api/printers/${editing.id}/forget_host_key`, {}); editing.ssh_host_key = ""; hk.textContent = "Saved host key cleared: the next SSH connection saves the new one."; loadPrinters(); };
  }
  setStatus($("editErr"), "");
  $("editDlg").showModal();
}
$("addPrinter").onclick = () => openEdit(null);
$("editForm").addEventListener("submit", async ev => {
  if (ev.submitter && ev.submitter.value !== "save") return;
  ev.preventDefault();
  const f = ev.target, body = {};
  if (editing.id) body.id = editing.id;
  for (const n of ["name", "host", "ssh_user", "ssh_key_file", "moonraker_conf", "conf_target", "restart_cmd"]) body[n] = f.elements[n].value.trim();
  for (const n of ["moonraker_port", "ssh_port"]) if (f.elements[n].value) body[n] = Number(f.elements[n].value);
  for (const n of ["api_key", "ssh_password"]) if (f.elements[n].value) body[n] = f.elements[n].value;
  for (const k of ["kind", "model", "method"]) if (editing[k]) body[k] = editing[k];
  try { const r = await api("api/printers", body); $("editDlg").close(); await loadPrinters(); if (r.printer.kind === "moonraker") checkOne(r.printer.id); }
  catch (e) { setStatus($("editErr"), e.message, false); }
});

let fixing = null, fixPlan = null;
function diffView(text) {
  return `<pre class="diff">` + text.split("\n").map(l => `<span class="${l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : ""}">${esc(l)}\n</span>`).join("") + `</pre>`;
}
async function loadPlan() {
  const body = $("fixBody"); $("fixApply").disabled = true; fixPlan = null;
  body.innerHTML = `<div class="hint">Reading the printer's Moonraker config…</div>`;
  try {
    const plan = await api(`api/printers/${fixing.id}/access/plan`, {route: $("fixRoute").value});
    access[fixing.id] = plan.status; renderPrinters();
    const busyPrinter = plan.status.state === "printing" || plan.status.state === "paused";
    if (plan.restart_only) {
      fixPlan = plan;
      body.innerHTML = `<div class="msg">The printer's config files already have this change, but Moonraker hasn't been restarted since. Restart it to use them.</div>`;
      $("fixApply").disabled = busyPrinter; return;
    }
    if (!plan.file) { body.innerHTML = `<div class="msg ok">Nothing to change: Link and every web page in Settings can reach this printer.</div>`; return; }
    fixPlan = plan;
    const n = plan.status.needs;
    body.innerHTML = `<p>Link will change <code>${esc(plan.file)}</code>${plan.new_file ? " (a new file)" : ""} through ${plan.route === "ssh" ? "SSH" : "Moonraker"}, keep a backup of the old file next to it, then restart Moonraker (Klipper keeps running).</p><ul>` +
      (n.trusted_clients ? `<li>trusted_clients gets <code>${esc(n.trusted_clients.join(", "))}</code> (this computer)</li>` : "") +
      (n.cors_domains ? `<li>cors_domains gets <code>${esc(n.cors_domains.join(", "))}</code></li>` : "") + `</ul>` + diffView(plan.diff) +
      (busyPrinter ? `<div class="msg bad">The printer is ${esc(plan.status.state)}: Link won't restart Moonraker until it's idle.</div>` : "");
    $("fixApply").disabled = busyPrinter;
  } catch (e) { body.innerHTML = `<div class="msg bad">${esc(e.message)}</div>`; }
}
function openFix(p) { fixing = p; $("fixTitle").textContent = "Fix access: " + p.name; $("fixRoute").value = "auto"; $("fixDlg").showModal(); loadPlan(); }
$("fixRoute").onchange = loadPlan;
$("fixClose").onclick = () => $("fixDlg").close();
$("fixApply").onclick = async () => {
  if (!fixPlan) return;
  $("fixApply").disabled = true;
  const body = $("fixBody");
  body.insertAdjacentHTML("beforeend", `<div class="hint">Changing it and restarting Moonraker…</div>`);
  try {
    const r = await api(`api/printers/${fixing.id}/access/apply`, {route: fixPlan.route, diff: fixPlan.diff});
    access[fixing.id] = r.status; renderPrinters();
    const left = r.status && r.status.needs ? Object.keys(r.status.needs) : [];
    body.innerHTML = `<div class="msg ${left.length ? "" : "ok"}">` + esc((r.changed ? (r.file ? `Changed ${r.file}` + (r.backup ? ` (backup: ${r.backup})` : "") + "; " : "") + `${r.restart}. ` : "Nothing needed changing. ") +
      (left.length ? "Still missing after the restart: " + left.join(", ") + ". Moonraker may still be starting: press Check in a moment." : "Access checks out now.")) + `</div>`;
  } catch (e) { body.insertAdjacentHTML("beforeend", `<div class="msg bad">${esc(e.message)}</div>`); }
};

// --- settings tab -------------------------------------------------------------
function portOptions(sel, current) {
  const opts = rd.ports.map(p => `<option value="${esc(p.path)}">${esc(p.path + (p.product ? " · " + p.product : "") + (p.bridge ? " (LaneTag Bridge)" : ""))}</option>`).join("") || `<option value="">No USB serial ports</option>`;
  if (sel.dataset.opts !== opts) { const keep = sel.value; sel.innerHTML = opts; sel.dataset.opts = opts; sel.value = keep; }
  if (current) sel.value = current;
  else if (!sel.value) sel.value = (rd.ports.find(p => p.bridge) || rd.ports[0] || {}).path || "";
}
const STATE = {closed: "Not open", opening: "Opening…", connected: "Connected", reconnecting: "Not answering, retrying"};
function renderPorts() {
  const r = rd.reader, s = rd.scale_reader || {state: "closed"};
  portOptions($("portSel"), r.path); portOptions($("scalePortSel"), s.path);
  $("readerLine").textContent = STATE[r.state] + (r.state === "connected" ? ": " + r.name : r.error ? ": " + r.error : "");
  $("closeReader").classList.toggle("hidden", r.state === "closed");
  $("scaleLine").textContent = s.state === "closed" ? "No scale-only Bridge open." : STATE[s.state] + (s.state === "connected" ? ": " + s.name : s.error ? ": " + s.error : "");
  $("scaleCloseBtn").classList.toggle("hidden", s.state === "closed");
}
async function portCall(path, body, msg) {
  if (path.endsWith("find")) setStatus($(msg), "Trying the USB serial ports…");
  try { Object.assign(rd, await api(path, body)); setStatus($(msg), ""); renderAll(); } catch (e) { setStatus($(msg), e.message, false); }
}
$("openBtn").onclick = () => $("portSel").value && portCall("api/readers", {path: $("portSel").value}, "readerMsg");
$("closeReader").onclick = () => portCall("api/readers", {path: ""}, "readerMsg");
$("findReader").onclick = () => portCall("api/readers/find", {}, "readerMsg");
$("scaleOpenBtn").onclick = () => $("scalePortSel").value && portCall("api/scale/port", {path: $("scalePortSel").value}, "scaleSetMsg");
$("scaleCloseBtn").onclick = () => portCall("api/scale/port", {path: ""}, "scaleSetMsg");
$("saveScale").onclick = async () => {
  try {
    sm = await api("api/spoolman", {auto_send: $("scaleAuto").value === "1", window: +$("scaleWindow").value, min_weight: +$("scaleMin").value});
    setStatus($("scaleSetMsg"), "Saved", true);
  } catch (e) { setStatus($("scaleSetMsg"), e.message, false); }
};
// Headless (no readers on this computer): no Scan tab, reader pills or reader settings.
let READERS = true;
function applyReaders(on) {
  READERS = on;
  $("readersOn").checked = on;
  for (const id of ["readerCard", "scaleSetCard", "readerPill"]) $(id).hidden = !on;
  if (!on) $("scalePill").classList.add("hidden");
  updateScanTab();
  if (!on && SRC === "local" && STATIONS.length) chooseSource(STATIONS[0].id);
  else if (on && SRC === "local") renderSource();
}
$("readersOn").onchange = async () => {
  try { const s = await api("api/settings", {readers: $("readersOn").checked}); applyReaders(s.readers); setStatus($("readersMsg"), "Saved", true); loadReaders(); }
  catch (e) { setStatus($("readersMsg"), e.message, false); }
};
async function loadStatus() {
  const s = await api("api/status");
  applyReaders(s.readers !== false);
  $("version").textContent = "LaneTag Link " + s.version;
  $("folder").textContent = s.settings_folder;
  $("origins").value = s.origins.join("\n"); $("subnets").value = s.subnets.join("\n");
  $("linkIp").value = s.link_ip || ""; $("embeddedHint").hidden = !s.embedded;
}
$("saveSettings").onclick = async () => {
  const lines = id => $(id).value.split("\n").map(x => x.trim()).filter(Boolean);
  try { await api("api/settings", {origins: lines("origins"), subnets: lines("subnets"), link_ip: $("linkIp").value.trim()}); setStatus($("settingsMsg"), "Saved", true); loadStatus(); }
  catch (e) { setStatus($("settingsMsg"), e.message, false); }
};

// --- paired web pages ------------------------------------------------------------
function when(t) { return t ? new Date(t * 1000).toLocaleString() : "never"; }
function renderPages(v) {
  $("pairBanners").innerHTML = (v.waiting || []).map(r =>
    `<div class="banner own-tab-only"><b>${esc(r.name)}</b> at <b>${esc(r.origin)}</b> wants to use LaneTag Link. Allow it only if that page shows the code <b>${esc(r.code)}</b> too.
      <div class="actions"><button class="btn primary" data-allow="${esc(r.id)}">Allow</button><button class="btn" data-deny="${esc(r.id)}">Deny</button></div></div>`).join("");
  document.querySelectorAll("[data-allow],[data-deny]").forEach(b => b.onclick = async () => {
    try { renderPages(await api(`api/pages/${b.dataset.allow || b.dataset.deny}/answer`, {allow: !!b.dataset.allow})); }
    catch (e) { alert(e.message); loadPages(); }
  });
  const G = v.grants || {};
  $("pairedList").innerHTML = (v.paired || []).length ? v.paired.map(p =>
    `<div class="found" style="align-items:flex-start"><div><b>${esc(p.name)}</b><span class="muted">${esc(p.origin)} · paired ${esc(when(p.created))} · last used ${esc(when(p.last_used))}</span>
      <div class="hint">Reads printers, sends scans and weights. Through Link it may also:</div>
      ${Object.entries(G).map(([g, label]) => `<label style="display:flex;gap:6px;align-items:center;margin:4px 0;color:var(--text)"><input type="checkbox" data-grant="${esc(g)}" data-page="${esc(p.id)}" ${(p.grants || []).includes(g) ? "checked" : ""}>${esc(label)}</label>`).join("")}</div>
      <button class="btn danger" data-unpair="${esc(p.id)}">Remove</button></div>`).join("") : `<div class="hint">No web pages paired yet.</div>`;
  document.querySelectorAll("[data-grant]").forEach(c => c.onchange = async () => {
    const page = c.dataset.page;
    const grants = [...document.querySelectorAll(`[data-grant][data-page="${page}"]`)].filter(x => x.checked).map(x => x.dataset.grant);
    try { renderPages(await api(`api/pages/paired/${page}/grants`, {grants})); setStatus($("pagesMsg"), "Saved", true); }
    catch (e) { setStatus($("pagesMsg"), e.message, false); loadPages(); }
  });
  document.querySelectorAll("[data-unpair]").forEach(b => b.onclick = async () => {
    if (!confirm("Remove this page? It can't use Link until it is paired again.")) return;
    try { renderPages(await api(`api/pages/paired/${b.dataset.unpair}/remove`, {})); } catch (e) { setStatus($("pagesMsg"), e.message, false); }
  });
  if (v.allowed && document.activeElement !== $("pages")) $("pages").value = v.allowed.join("\n");
}
async function loadPages() { try { renderPages(await api("api/pages")); } catch (e) {} }
$("savePages").onclick = async () => {
  const lines = $("pages").value.split("\n").map(x => x.trim()).filter(Boolean);
  try { await api("api/settings", {pages: lines}); setStatus($("pagesMsg"), "Saved", true); loadPages(); }
  catch (e) { setStatus($("pagesMsg"), e.message, false); }
};

// --- live updates -------------------------------------------------------------
function renderAll() { renderHeader(); renderSource(); renderTarget(); renderScan(); renderSlots(); renderScale(); renderPorts(); }
async function loadReaders() { Object.assign(rd, await api("api/readers")); renderAll(); loadSlots(true); }
function listen() {
  const es = new EventSource("api/events");
  es.addEventListener("scan", ev => {
    const s = JSON.parse(ev.data), i = scans.findIndex(x => x.id === s.id);
    if (i >= 0) scans[i] = s; else scans.unshift(s);
    scans = scans.slice(0, 20); renderScan(); renderScale(); loadSlots(false);
  });
  es.addEventListener("reader", ev => { rd.reader = JSON.parse(ev.data); renderAll(); });
  es.addEventListener("scale", ev => { rd.scale_reader = JSON.parse(ev.data); renderAll(); });
  es.addEventListener("pairing", () => loadPages());
  es.addEventListener("pending", () => { loadSpoolman(); loadPrinters(); });
  es.addEventListener("weigh", ev => { rd.weigh = JSON.parse(ev.data); renderScale(); });
  es.onerror = () => { es.close(); setTimeout(() => { loadReaders(); loadScans(); listen(); }, 3000); };
}
async function loadScans() { scans = (await api("api/scans")).scans; renderScan(); renderScale(); }
setInterval(() => { if (current()) $("scanSub").textContent = `${current().describe} · ${age(current().time)} ago`; }, 5000);

loadStatus();
loadSpoolman();
loadPrinters().then(() => { printers.filter(p => p.kind === "moonraker").forEach(p => checkOne(p.id)); loadReaders(); });
loadScans(); listen(); pollFind(); loadPages();
loadStations().then(() => { let v = ""; try { v = localStorage.getItem("lanetag-link.source") || ""; } catch (e) {} if (v && v !== SRC) chooseSource(v); });
