import {$, button, date, el, icon, link, notify, request, timestamp} from "./ui.js";
import {Reader} from "./reader.js";
import {TranscriptSearch} from "./search.js";

document.querySelectorAll("[data-icon]").forEach(node => node.append(icon(node.dataset.icon)));
const small = matchMedia("(max-width: 700px)");
const drawer = matchMedia("(max-width: 960px)");
const views = {recent: "Recent", transcripts: "Search transcripts", needs: "Needs a folder",
  attention: "Needs attention", mac: "On This Mac"};
const state = {
  filter: "recent", index: null, remote: null, collection: null, selection: null, refreshing: null,
};
const reader = new Reader(closeReader, changed);
const transcripts = new TranscriptSearch(reader, changed);
const searching = () => state.filter === "transcripts";
const accounts = () => state.index?.accounts || [];
const account = key => accounts().find(x => x.key === key);
const current = () => account(state.filter);
const local = () => state.filter === "mac";
const collections = () => state.index.collections;
const folder = id => collections().folders.find(f => f.id === id);
const inside = () => state.remote?.path?.length > 0;
const levels = () => state.remote?.levels || [];
const latest = () => levels().at(-1) || [];
const driveName = key => (account(key)?.label || "Google") + " Drive";
const selectedPath = () => (state.remote?.path || []).map((id, i) => levels()[i]?.find(f => f.id === id));
const name = () => current() ? selectedPath().at(-1)?.name || driveName(state.filter)
  : local() && state.collection ? folder(state.collection)?.name || views.mac : views[state.filter];
const keyFor = parts => parts.join("/");

function openMenu(open) {
  open = open && drawer.matches;
  $("locations").classList.toggle("open", open);
  $("menu").setAttribute("aria-expanded", String(open));
  $("scrim").hidden = !open;
  for (const area of [$("reader"), $("inbox"), document.querySelector(".toolbar")]) area.inert = open;
  if (open) $("close-menu").focus();
  else if (drawer.matches && $("locations").contains(document.activeElement)) $("menu").focus();
}
$("menu").onclick = () => openMenu(true);
$("close-menu").onclick = $("scrim").onclick = () => openMenu(false);
drawer.addEventListener("change", () => openMenu(false));
small.addEventListener("change", () => openMenu(false));

function navRow(label, glyph, active, click, {count, expand, unfolded} = {}) {
  const title = el("span", "", label);
  const item = button("navitem", click, icon(glyph), title);
  item.title = label;
  if (active) item.setAttribute("aria-current", "page");
  if (count) item.append(el("small", "", String(count)));
  const line = el("div", "navrow" + (active ? " active" : ""), item);
  if (expand) {
    const control = button("icon disclose", expand, icon(unfolded ? "down" : "right"));
    control.setAttribute("aria-expanded", String(unfolded));
    control.setAttribute("aria-label", (unfolded ? "Collapse " : "Expand ") + label);
    line.append(control);
  }
  return line;
}

function driveTree(depth) {
  const container = el("div", "branch");
  for (const item of (levels()[depth] || []).filter(f => f.kind === "folder" && !f.meeting)) {
    const path = state.remote.path.slice(0, depth).concat(item.id);
    const expanded = item.id === state.remote.path[depth] && !!levels()[depth + 1];
    const select = () => browse(state.filter, path);
    container.append(navRow(item.name, "folder", expanded && state.remote.path.length === depth + 1,
      select, {unfolded: expanded, expand: () => browse(state.filter, expanded ? path.slice(0, -1) : path)}));
    if (expanded) container.append(driveTree(depth + 1));
  }
  return container;
}

function localTree(parent = null) {
  const container = el("div", "branch");
  for (const item of collections().folders.filter(f => f.parent === parent)) {
    container.append(navRow(item.name, "folder", item.id === state.collection, () => choose("mac", item.id)),
      localTree(item.id));
  }
  return container;
}

function nav() {
  const entries = state.index.entries;
  const n = $("nav");
  n.replaceChildren();
  for (const [key, glyph] of [["recent", "recent"], ["transcripts", "search"], ["needs", "add"], ["attention", "issue"]]) {
    n.append(navRow(views[key], glyph, state.filter === key, () => choose(key),
      {count: key === "recent" ? 0 : entries.filter(m => m[key]).length}));
  }
  n.append(el("div", "group", "Locations"));
  for (const {key} of accounts()) {
    const active = state.filter === key;
    const enter = () => browse(key, []);
    n.append(navRow(driveName(key), "cloud", active && !inside(), enter,
      {unfolded: active, expand: () => active ? choose("recent") : enter()}));
    if (active) {
      if (state.remote?.loading) n.append(el("div", "nav-note", "Checking folders…"));
      else if (levels().length) n.append(driveTree(0));
    }
  }
  n.append(navRow(views.mac, "mac", local() && !state.collection, () => choose("mac"),
    collections().folders.length ? {unfolded: local(), expand: () => choose(local() ? "recent" : "mac")} : {}));
  if (local()) n.append(localTree());
}

function resetView(view) {
  transcripts.configure(null);
  state.remote?.abort.abort();
  state.remote = null;
  state.filter = view;
  state.collection = null;
  state.selection = null;
  $("search").value = "";
  $("rows").scrollTop = 0;
  reader.clear();
  openMenu(false);
}

function choose(view, collection = null) {
  resetView(view);
  state.collection = collection;
  render();
  $(searching() ? "search" : "list-title").focus({preventScroll: true});
}

async function browse(key, path) {
  resetView(key);
  const remote = {loading: true, abort: new AbortController(), path: []};
  state.remote = remote;
  render();
  $("list-title").focus({preventScroll: true});
  try {
    const data = await request(keyFor([state.index.revision, "folders", key, ...path]), {signal: remote.abort.signal});
    if (state.remote !== remote) return;
    Object.assign(remote, data, {loading: false, path: path.slice(0, data.levels.length - 1)});
    if (data.removed) notify("That folder moved or was removed. Showing its last available parent.");
  } catch (error) {
    if (state.remote !== remote) return;
    if (error.status === 409) return changed();
    Object.assign(remote, {loading: false, unavailable: true});
  }
  render();
}

function visibleEntries() {
  const q = $("search").value.trim().toLowerCase();
  let items = state.index.entries;
  if (local()) {
    items = items.filter(m => m.folderOnly ? !state.collection && !state.selection :
      m.local && (!state.collection || collections().assignments[m.id] === state.collection));
  } else if (current()) {
    if (!levels().length) return [];
    if (inside()) {
      const matches = new Set(latest().map(item => item.meeting).filter(Boolean));
      items = items.filter(m => matches.has(m.id));
    } else {
      items = items.filter(m => m.account === state.filter && (m.filed || m.processing));
    }
  } else if (state.filter !== "recent") {
    items = items.filter(m => m[state.filter]);
  }
  return items.filter(m => !q || [m.title, ...m.participants, m.folder, date(m.recorded), date(m.recorded, true)].filter(Boolean)
    .some(value => value.toLowerCase().includes(q)));
}

function meetingStatus(m) {
  if (m.warning) return ["issue", "Partial transcript"];
  if (m.attention) return ["issue", m.status];
  if (m.needs) return ["add", m.active ? m.status + " · Needs a folder" : views.needs];
  if (m.active) return ["recent", m.status];
  if (current() && inside() && m.account !== state.filter) return ["folder", "Processing copy"];
  if (m.filed) return ["folder", m.folder];
  if (m.folder) return ["folder", "Selected " + m.folder];
  if (m.local) return ["mac", views.mac];
  return [m.cloud ? "cloud" : "recent", m.status];
}

function createRow(item) {
  const [symbol, status] = meetingStatus(item);
  const title = el("span", "row-title", item.title);
  const meta = el("span", "meta", icon(symbol), el("span", "ellipsis", status));
  if (item.attention) meta.firstChild.classList.add("warn");
  const duration = item.duration && (item.duration >= 60
    ? Math.round(item.duration / 60) + " min" : timestamp(item.duration * 1000));
  const when = [date(item.recorded), duration].filter(Boolean).join(" · ");
  if (when) meta.append(el("time", "right", when));
  const row = button("meeting", () => selectRow(item), title, meta);
  row.title = [item.title, date(item.recorded, true), status].filter(Boolean).join("\n");
  row.dataset.id = item.id;
  if (state.selection) {
    const selected = state.selection.has(item.id);
    row.setAttribute("aria-pressed", String(selected));
    title.prepend(icon(selected ? "check" : "circle"), " ");
  } else if (reader.entry?.id === item.id) row.setAttribute("aria-current", "true");
  return row;
}

function selectRow(item, resume = null) {
  if (state.selection) {
    if (state.selection.has(item.id)) state.selection.delete(item.id);
    else state.selection.add(item.id);
    drawList();
    focusRow(item.id);
    return;
  }
  const hit = inside() ? latest().find(x => x.meeting === item.id) : null;
  const where = hit ? {name: [driveName(state.filter), ...selectedPath().map(p => p.name)].join(" / "), url: hit.url} : null;
  reader.open(item, state.index, where, resume);
  for (const node of $("rows").querySelectorAll(".meeting")) {
    if (node.dataset.id === item.id) node.setAttribute("aria-current", "true");
    else node.removeAttribute("aria-current");
  }
  if (small.matches && !resume) $("back").focus();
}

function focusRow(id) {
  const row = Array.from($("rows").querySelectorAll(".meeting")).find(b => b.dataset.id === id);
  (row || $("list-title")).focus({preventScroll: true});
  row?.scrollIntoView({block: "nearest"});
}

function closeReader() {
  const id = reader.entry?.id;
  reader.clear();
  if (searching()) {
    const hit = $("rows").querySelector("[aria-current]");
    (hit || $("search")).focus({preventScroll: true});
    hit?.removeAttribute("aria-current");
    return;
  }
  drawList();
  focusRow(id);
}

function locationInfo() {
  const info = $("location-info");
  info.replaceChildren();
  if (state.remote?.checked) {
    const when = new Date(state.remote.checked);
    const stamp = el("time", "", "Checked " + when.toLocaleTimeString(undefined, {timeStyle: "short"}));
    stamp.title = when.toLocaleString();
    info.append(stamp);
    if (inside()) {
      const path = selectedPath();
      info.append(button("link", () => browse(state.filter, state.remote.path.slice(0, -1)), icon("back"), "Up"));
      info.append(link(path.at(-1).url, "Open in Drive"));
    }
  }
  if (state.collection) {
    info.append(button("link", () => edit("rename"), "Rename"),
      button("link", () => edit("remove"), "Remove collection"));
  }
  if (local() && collections().unavailable) info.append(el("span", "", "Collections unavailable. Refresh to retry."));
  info.hidden = !info.childNodes.length;
}

function localFolders(items, open) {
  const block = el("details", "local-folders", el("summary", "", "Local folders (" + items.length + ")"),
    el("p", "", "These folders have no transcript or verified audio in the Library. Open a folder’s controls in Processing Center."));
  block.open = open;
  for (const item of items) {
    const control = link(state.index.review + "?meeting=" + item.id + "&tab=recording",
      el("span", "row-title", item.title), "drive-entry");
    control.prepend(icon("folder"));
    control.setAttribute("aria-label", "Recording controls for " + item.title);
    block.append(control);
  }
  return block;
}

function drawList() {
  $("list-title").textContent = name();
  $("new").hidden = $("select").hidden = !local() || !!collections().unavailable;
  $("select").setAttribute("aria-pressed", String(!!state.selection));
  locationInfo();
  const menu = $("selection");
  menu.hidden = !state.selection;
  transcripts.configure(searching() ? state.index : null);
  if (searching()) return;
  if (state.selection) {
    const assign = button("control", () => edit("assign"), "Assign…");
    assign.disabled = !state.selection.size;
    menu.replaceChildren(el("span", "", state.selection.size + " selected"), assign,
      button("control", leaveSelection, "Done"));
  }
  const rows = $("rows");
  if (state.remote?.loading || state.remote?.unavailable) {
    rows.replaceChildren(el("p", "hint", state.remote.loading ? "Checking Drive folders…"
      : "Quill couldn’t verify this Drive. Refresh to retry, or open On This Mac."));
    return;
  }
  const entries = visibleEntries();
  if (reader.entry && !entries.some(m => m.id === reader.entry.id)) reader.clear();
  const q = $("search").value.trim().toLowerCase();
  const extra = [];
  if (current()) {
    // A fresh Mac can browse folders and open ordinary Drive media without
    // pretending to know speakers or linking a folder to a job by its name.
    for (const file of latest()) {
      if (file.meeting || !file.name.toLowerCase().includes(q)) continue;
      if (file.kind === "folder") {
        const path = [...state.remote.path, file.id];
        const b = button("drive-entry", () => browse(state.filter, path), icon("folder"), file.name, icon("right"));
        b.title = file.name;
        extra.push(b);
      } else {
        const a = link(file.url, file.name, "drive-entry");
        a.prepend(icon(file.kind === "media" ? "sound" : "document"));
        extra.push(a);
      }
    }
  }
  const folders = entries.filter(m => m.folderOnly);
  const expanded = !!q || !!rows.querySelector(".local-folders[open]");
  rows.replaceChildren(...extra, ...entries.filter(m => !m.folderOnly).map(createRow));
  if (folders.length) rows.append(localFolders(folders, expanded || !rows.childElementCount));
  if (!rows.childNodes.length) {
    const empty = {needs: "Every available meeting has a folder choice.", attention: "No meetings need attention.",
      recent: "Recordings will appear here after capture.", mac: state.collection
        ? "Select recordings in On This Mac to add them here." : "No recordings are available on this Mac."};
    rows.append(el("p", "hint", q ? "No matching meetings." : empty[state.filter] || "No accessible recordings in this folder."));
  }
  if (q && state.filter === "recent" && !entries.length) {
    rows.append(button("drive-entry", () => {
      const words = $("search").value;
      choose("transcripts");
      $("search").value = words;
      transcripts.reset();
      transcripts.submit();
    }, icon("search"), "Search all transcripts"));
  }
}

function render() {
  nav();
  drawList();
}

function leaveSelection() {
  state.selection = null;
  drawList();
}

function edit(op) {
  const dialog = $("dialog");
  const names = {new: "New collection", rename: "Rename collection", assign: "Assign to collection", remove: "Remove collection"};
  const collection = state.collection;
  const isName = op === "new" || op === "rename";
  const keys = state.selection ? [...state.selection] : [];
  if (op === "remove" && collections().folders.some(f => f.parent === collection)) {
    notify("Remove the nested collections first.");
    return;
  }
  const input = $("name");
  $("dialog-title").textContent = names[op];
  $("dialog-help").textContent = op === "remove"
    ? "Your recordings stay where they are. Only this collection and its assignments will be removed."
    : "Collections organize recordings on this Mac. They leave files and Drive folders where they are.";
  $("name-box").hidden = !isName;
  input.required = isName;
  input.value = op === "rename" ? folder(collection).name : "";
  $("target-box").hidden = op !== "assign";
  $("dialog-error").hidden = true;
  $("save").disabled = false;
  $("save").textContent = {new: "Create", rename: "Save", remove: "Remove", assign: "Assign"}[op];
  $("target").replaceChildren(new Option("No collection", ""));
  function options(parent, prefix) {
    for (const f of collections().folders.filter(v => v.parent === parent)) {
      const name = prefix + f.name;
      $("target").append(new Option(name, f.id));
      options(f.id, name + " / ");
    }
  }
  options(null, "");
  $("target").value = collection || "";
  const revision = collections().revision;
  $("editor").onsubmit = async event => {
    event.preventDefault();
    if ($("save").disabled) return;
    const body = {op, target: collection, revision};
    if (isName) {
      if (!input.value.trim()) return input.focus();
      body.name = input.value.trim();
    }
    if (op === "assign") Object.assign(body, {target: $("target").value || null, meetings: keys});
    $("save").disabled = $("cancel").disabled = true;
    try {
      const data = await request(state.index.revision + "/collections", {body});
      state.index.collections = data;
      dialog.close();
      if (op === "remove") state.collection = null;
      if (op === "assign") {
        state.selection = null;
        notify(keys.length === 1 ? "Recording assigned" : "Recordings assigned");
      }
      render();
      $("list-title").focus();
    } catch (error) {
      $("dialog-error").hidden = false;
      $("dialog-error").textContent = error.status === 409 ? "Collections changed. Cancel and refresh to see the latest version."
        : "Couldn’t save. Check for a duplicate name or refresh the list.";
    } finally {
      $("save").disabled = $("cancel").disabled = false;
    }
  };
  dialog.showModal();
  (isName ? input : op === "assign" ? $("target") : $("cancel")).focus();
  if (isName) input.select();
}

$("new").onclick = () => edit("new");
$("cancel").onclick = () => $("dialog").close();
$("dialog").oncancel = event => { if ($("cancel").disabled) event.preventDefault(); };
$("select").onclick = () => {
  if (state.selection) return leaveSelection();
  if (!collections().folders.length) return edit("new");
  reader.clear();
  state.selection = new Set();
  drawList();
  $("rows").querySelector(".meeting")?.focus();
};
$("search").oninput = () => {
  if (searching()) return transcripts.reset();
  drawList();
  $("rows").scrollTop = 0;
};
$("search").onkeydown = event => {
  if (event.isComposing) return;
  if (searching() && event.key === "Enter") {
    event.preventDefault();
    transcripts.submit();
    return;
  }
  if (["ArrowDown", "Enter"].includes(event.key)) {
    event.preventDefault();
    $("rows").querySelector("button, a, summary")?.focus();
  }
};

$("rows").onkeydown = event => {
  if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
  const rows = [...$("rows").querySelectorAll("button, a, summary")].filter(b => b.getClientRects().length);
  const i = rows.indexOf(event.target);
  if (i < 0) return;
  event.preventDefault();
  const next = event.key === "Home" ? 0 : event.key === "End" ? rows.length - 1 :
    Math.min(rows.length - 1, Math.max(0, i + (event.key === "ArrowDown" ? 1 : -1)));
  rows[next].focus();
};

document.addEventListener("keydown", event => {
  if ($("dialog").open) return;
  if ($("locations").classList.contains("open")) {
    if (event.key === "Escape") openMenu(false);
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.shiftKey && event.key.toLowerCase() === "f" && state.index && !state.refreshing) {
    event.preventDefault();
    if (!searching()) choose("transcripts");
    if (small.matches && reader.entry) closeReader();
    $("search").focus();
    $("search").select();
    return;
  }
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f" && reader.data?.turns.length) {
    event.preventDefault();
    if (reader.tab !== "Transcript") reader.show("Transcript");
    $("query").focus();
    $("query").select();
  }
  if (event.target.matches("input,select,textarea")) return;
  if (event.key === "Escape") {
    if (state.selection) leaveSelection();
    else if (reader.entry) closeReader();
  }
  if (event.key === "/" && !small.matches) {
    event.preventDefault();
    $("search").focus();
  }
});

function changed() {
  resetView("recent");
  refresh();
  notify("Drive settings changed. Refreshing Recent.");
}

async function refresh() {
  state.refreshing?.abort();
  const controller = new AbortController();
  state.refreshing = controller;
  const before = state.index;
  const previous = reader.entry?.id;
  const resume = {tab: reader.tab, player: reader.player.snapshot()};
  const key = current()?.key;
  const path = state.remote?.path || [];
  const query = $("search").value;
  const scope = $("scope").value;
  transcripts.configure(null);
  state.remote?.abort.abort();
  state.remote = null;
  state.selection = null;
  reader.clear();
  $("nav").replaceChildren();
  $("selection").hidden = $("location-info").hidden = true;
  $("new").hidden = $("select").hidden = true;
  $("list-title").textContent = "Recent";
  $("rows").replaceChildren(el("p", "hint", "Loading meetings…"));
  $("search").disabled = true;
  $("refresh").setAttribute("aria-busy", "true");
  try {
    const result = await request("index", {signal: controller.signal});
    if (controller.signal.aborted) return;
    state.index = result;
    $("center").href = result.review + "?view=all";
    $("center").hidden = false;
    $("search").disabled = false;
    if (before && result.revision !== before.revision) resetView("recent");
    else if (key && current()) {
      await browse(key, path);
      if (!controller.signal.aborted && current()?.key === key && state.remote?.path
          && keyFor(state.remote.path) === keyFor(path)) {
        $("search").value = query;
        drawList();
        const prior = visibleEntries().find(m => m.id === previous);
        if (prior && !state.remote.unavailable && !state.remote.removed) selectRow(prior, resume);
      }
      return;
    }
    if (state.collection && !folder(state.collection)) state.collection = null;
    render();
    if (searching()) {
      if (scope && Array.from($("scope").options).some(opt => opt.value === scope)) {
        $("scope").value = scope;
        transcripts.reset();
      }
      return;
    }
    const prior = visibleEntries().find(m => m.id === previous);
    if (prior && before?.revision === result.revision) {
      reader.open(prior, result, null, resume);
      drawList();
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    state.index = null;
    $("rows").replaceChildren(el("p", "hint", "Quill couldn’t refresh the list. Reopen Review meetings if this window has expired."));
    $("center").hidden = true;
    state.filter = "recent";
    state.collection = null;
  } finally {
    if (state.refreshing === controller) {
      $("refresh").removeAttribute("aria-busy");
      state.refreshing = null;
    }
  }
}

$("refresh").onclick = refresh;
// After the owner opens an approval, re-read that selection when they return.
// Do not refresh on unrelated tab switches or poll Drive in the background.
let awaitingReview = false;
document.addEventListener("click", event => {
  const a = event.target.closest("a");
  if (a && state.index && a.href.startsWith(state.index.review + "?")) {
    awaitingReview = true;
    reader.player.pause();
  }
});
function returnFromReview() {
  if (!awaitingReview || document.hidden || $("dialog").open || state.selection) return;
  awaitingReview = false;
  refresh();
}
document.addEventListener("visibilitychange", returnFromReview);
window.addEventListener("focus", returnFromReview);
window.addEventListener("pageshow", event => { if (event.persisted) refresh(); });
window.addEventListener("pagehide", () => {
  state.refreshing?.abort();
  state.remote?.abort.abort();
  transcripts.configure(null);
  $("rows").replaceChildren();
  $("search").value = "";
  reader.clear();
});
refresh();
