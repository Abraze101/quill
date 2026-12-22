import {$, el, icon, button, link, date, timestamp, request, notify} from "./ui.js";
import {Player} from "./player.js";
import {fold, highlight, lineMatches} from "./search.js";

const tabs = ["Notes", "Transcript", "Actions"];
const chunk = 160;
const text = (k, t) => el(k, "", t);
const quiet = t => el("p", "quiet", t);
const warning = t => el("div", "warning", icon("issue"), text("span", t));
const formatTurn = t => timestamp(t.start) + "  " + t.speaker + "\n" + t.text;
const pad = s => s ? " · " + s : "";

export class Reader {
  constructor(close, changed) {
    this.close = close;
    this.changed = changed;
    this.player = new Player((source, ms) => this.highlight(source, ms), () => this.changed());
    $("query").oninput = () => this.find(0);
    $("query").onkeydown = event => {
      if (event.key === "Enter") this.find(event.shiftKey ? -1 : 1);
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        $("query").value = "";
        this.find(0);
      }
    };
    $("next").onclick = () => this.find(1);
    $("previous").onclick = () => this.find(-1);
    $("export").onclick = () => this.export();
    this.clear();
  }

  clear() {
    this.abort?.abort();
    this.entry = this.data = this.index = this.abort = null;
    this.playing = this.cited = this.marked = null;
    this.normalized = this.results = this.lastQuery = this.preferred = null;
    this.lines = this.more = this.location = null;
    $("notice").hidden = true;
    this.player.reset();
    $("heading").replaceChildren();
    $("tabs").replaceChildren();
    $("query").value = "";
    $("heading").hidden = $("tabs").hidden = $("find").hidden = true;
    $("app").classList.remove("opened");
    $("content").setAttribute("aria-label", "Select a meeting");
    $("content").removeAttribute("aria-labelledby");
    $("content").removeAttribute("aria-busy");
    $("content").replaceChildren(el("div", "empty", icon("feather"), text("strong", "Select a meeting"),
      quiet("Open its notes, transcript and actions.")));
  }

  async open(entry, index, location, resume = null) {
    this.clear();
    $("app").classList.add("opened");
    this.entry = entry;
    this.index = index;
    this.location = location;
    this.tab = resume?.tab || "Notes";
    this.abort = new AbortController();
    const signal = this.abort.signal;
    this.drawHeading();
    $("content").setAttribute("aria-busy", "true");
    $("content").setAttribute("aria-label", "Opening meeting");
    $("content").replaceChildren(quiet(entry.cloud ? "Checking Drive access and opening the meeting…" : "Opening meeting…"));
    try {
      const data = await request(index.revision + "/meeting/" + entry.id, {signal});
      if (signal.aborted) return;
      if (data.pending) {
        resume?.target?.stale();
        $("content").replaceChildren(quiet("Quill is preparing this recording. Refresh the Library to check progress."));
        return;
      }
      if (data.unavailable) throw new Error("Unavailable");
      this.data = data;
      let target;
      if (resume?.target) {
        const {hit, query, stale} = resume.target;
        const turn = data.turns[hit.turn];
        if (turn && turn.start === hit.start && turn.source === hit.source && turn.speaker.slice(0, 160) === hit.speaker &&
            this.lookup(query).some(m => m.i === hit.turn)) {
          target = turn;
          this.preferred = hit.turn;
          $("query").value = query;
        } else stale();
      }
      this.player.setup("api/" + index.revision + "/audio/" + entry.id, data, resume?.player, target);
      this.drawHeading();
      this.show(this.tab);
      if (target) this.reveal(this.marked, true);
      else if (resume?.target) $("content").prepend(warning("The transcript changed. Search again for the latest matches."));
    } catch (error) {
      if (signal.aborted) return;
      if (error.status === 409) return this.changed();
      resume?.target?.stale();
      if (entry.cloud) {
        this.location = null;
        this.entry = {id: entry.id, title: "Drive meeting unavailable", recorded: null};
        this.drawHeading();
      }
      $("content").replaceChildren(warning(entry.cloud ? "Quill couldn’t verify this Drive copy. Reconnect or try again."
        : "This meeting’s details aren’t available. Check processing or refresh the list."),
        button("control", () => this.open(entry, index, null), "Try again"));
    } finally {
      if (!signal.aborted) $("content").removeAttribute("aria-busy");
    }
  }

  review(tab, name, cls = "link") {
    return link(this.index.review + "?meeting=" + this.entry.id + "&tab=" + tab, name, cls);
  }

  drawHeading() {
    const m = this.entry;
    const account = this.index.accounts.find(x => x.key === m.account);
    const back = button("icon", this.close, icon("back"));
    back.id = "back";
    back.setAttribute("aria-label", "Back to meetings");
    const crumb = el("div", "crumb", back);
    if (this.location) {
      crumb.append(icon("cloud"), this.location.name, link(this.location.url, "Open in Drive"));
    } else if (m.filed) {
      crumb.append(icon("folder"), "Filed to " + [account?.label, m.folder].filter(Boolean).join(" / "));
      crumb.title = "From the filing receipt. Open the Drive location to check the current path.";
    } else if (m.needs) {
      crumb.append(icon("add"), "Needs a folder");
    } else if (m.folder) {
      crumb.append(icon("folder"), "Selected " + m.folder);
    } else if (m.local) {
      crumb.append(icon("mac"), "On This Mac");
    } else {
      crumb.append(icon("recent"), "Recent");
    }
    const heading = text("h2", this.data?.title || m.title);
    heading.tabIndex = -1;
    const info = [date(m.recorded, true)];
    const duration = this.data?.duration || m.duration;
    if (duration) info.push(timestamp(duration * 1000));
    if (m.local && m.filed) info.push("Mac copy available");
    else if (m.cloud) info.push("Drive only");
    if (m.active || (m.attention && !m.warning)) info.push(m.status);
    const actions = el("div", "links");
    const main = m.needs ? "Choose folder" : m.attention ? "Review issue" : "Review meeting";
    actions.append(this.review("notes", main, m.needs || m.attention ? "control primary" : "link"));
    if (this.data?.turns.length) actions.append(this.review("speakers", "Edit speakers"));
    if (m.cloud || m.filed) actions.append(this.review("recording", "Recording files"));
    $("heading").hidden = false;
    $("heading").replaceChildren(crumb, heading, el("p", "detail-meta", info.filter(Boolean).join(" · ")), actions);
    const tip = m.needs && this.data?.folderSuggestion;
    if (tip) $("heading").append(el("p", "folder-tip",
      el("strong", "", "Suggested folder · " + tip.name), " ", tip.reason));
  }

  show(tab, focus = false) {
    if (!this.data) return;
    this.tab = tab;
    const panel = $("content");
    const strip = $("tabs");
    strip.hidden = false;
    strip.replaceChildren(...tabs.map((name, i) => {
      const b = button("", () => this.show(name, true), name);
      b.id = "tab-" + name;
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", String(tab === name));
      b.setAttribute("aria-controls", "content");
      b.tabIndex = tab === name ? 0 : -1;
      b.onkeydown = e => {
        if (["ArrowRight", "ArrowLeft", "Home", "End"].includes(e.key)) {
          e.preventDefault();
          this.show(tabs[e.key === "Home" ? 0 : e.key === "End" ? 2 : (i + (e.key === "ArrowLeft" ? 2 : 1)) % 3], true);
        }
      };
      return b;
    }));
    if (focus) $("tab-" + tab).focus();
    panel.removeAttribute("aria-label");
    panel.setAttribute("aria-labelledby", "tab-" + tab);
    panel.scrollTop = 0;
    panel.replaceChildren(...this.warnings().map(warning));
    $("find").hidden = tab !== "Transcript" || !this.data.turns.length;
    if (tab === "Notes") this.notes();
    if (tab === "Actions") this.actions();
    if (tab === "Transcript") this.transcript();
  }

  warnings() {
    return [...new Set([this.entry.warning, ...this.data.warnings].filter(Boolean))];
  }

  notes() {
    const data = this.data;
    const panel = $("content");
    const section = (title, lines) => {
      if (lines.length) panel.append(el("section", "", text("h3", title), ...lines));
    };
    section("Summary", data.summary.map(t => text("p", t)));
    if (!data.summary.length) {
      panel.append(quiet(this.entry.active ? "Notes are still processing." : "No verified summary is available."));
    }
    section("Decisions", data.decisions.map(t => text("p", t)));
    const quotes = new Map();
    for (const action of data.actions) {
      const turn = data.turns[action.statement_index];
      if (action.kind === "commitment" && turn && !quotes.has(action.statement_index)) {
        const b = button("quote", () => this.cite(action.statement_index), text("p", "“" + turn.text + "”"),
          el("span", "meta", turn.speaker + " · " + timestamp(turn.start), icon("right")));
        quotes.set(action.statement_index, b);
      }
    }
    section(quotes.size === 1 ? "Commitment" : "Commitments", [...quotes.values()]);
    section("Topics", data.topics.map(t => text("p", t)));
    if (this.entry.processingCopy) panel.append(quiet("This filing also has a Processing receipt. Check Recording files for the current copy."));
    if (this.entry.missingFiles) panel.append(quiet("Some original files were missing when the archive was copied."));
  }

  actions() {
    const data = this.data;
    const names = {commitment: "Commitments", suggestion: "Suggestions", recorded: "Earlier action items"};
    if (!data.actions.length) $("content").append(quiet("No action items were captured in the available notes."));
    for (const [kind, label] of Object.entries(names)) {
      const items = data.actions.filter(a => a.kind === kind);
      if (!items.length) continue;
      const section = el("section", "", text("h3", label));
      for (const action of items) {
        const owner = action.owner || "Owner unknown";
        const due = action.due ? "Due " + action.due : "No date given";
        const summary = el("div", "", text("p", action.text), el("div", "meta", owner + " · " + due));
        const turn = data.turns[action.statement_index];
        if (turn) summary.append(button("action-source", () => this.cite(action.statement_index),
          (action.speaker || turn.speaker) + pad(timestamp(turn.start)), icon("right")));
        section.append(el("div", "action", icon(kind === "suggestion" ? "right" : "circle"), summary));
      }
      $("content").append(section);
    }
  }

  cite(index) {
    this.cited = index;
    $("query").value = "";
    this.show("Transcript");
    this.reveal(index, true);
  }

  transcript() {
    this.lines = el("div");
    this.rendered = 0;
    this.more = button("control more", () => this.appendTo(this.rendered), "Show more lines");
    const turns = this.data.turns;
    if (!turns.length) {
      $("content").append(quiet("No transcript is available for this meeting."));
      return;
    }
    if (!this.data.tracks.length) $("content").append(quiet(this.entry.cloud
      ? "Audio is in Drive. Open Recording files to listen." : "No matching audio is available on this Mac."));
    $("content").append(this.lines, this.more);
    if (this.data.attribution) $("content").append(quiet(this.data.attribution));
    this.appendTo(0);
    this.find(0);
    if (this.marked != null) return;
    if (this.playing != null) this.reveal(this.playing, false);
    else if (this.cited != null) this.reveal(this.cited, false);
  }

  appendTo(index) {
    const turns = this.data.turns;
    const limit = Math.min(turns.length, Math.max(this.rendered + chunk, index + 20));
    const fragment = document.createDocumentFragment();
    while (this.rendered < limit) {
      const i = this.rendered++;
      const t = turns[i];
      const canPlay = this.data.tracks.some(track => track.source === t.source);
      const caption = el("span", "turn-head", text("strong", t.speaker), timestamp(t.start));
      if (canPlay) caption.append(icon("play"));
      if (t.source) caption.append(text("small", t.source === "mic" ? "Mic" : "System"));
      const line = canPlay ? button("turn", () => {
        this.cited = null;
        this.lines.querySelector(".cited")?.classList.remove("cited");
        this.player.seek(t.start, t.source, true);
      }) : el("div", "turn");
      line.tabIndex = canPlay ? 0 : -1;
      line.dataset.turn = i;
      if (canPlay) line.title = "Play from " + timestamp(t.start) + (this.entry.cloud ? " using Drive audio" : "");
      line.classList.toggle("playing", this.playing === i);
      line.classList.toggle("cited", this.cited === i);
      line.append(caption, text("span", t.text));
      fragment.append(line);
    }
    this.lines.append(fragment);
    this.more.hidden = this.rendered >= turns.length;
  }

  reveal(index, focus) {
    if (this.tab !== "Transcript" || !this.data) return;
    if (this.rendered <= index) this.appendTo(index);
    const node = this.lines.children[index];
    if (!node) return;
    if (focus) node.focus({preventScroll: true});
    node.scrollIntoView({block: "nearest"});
  }

  highlight(source, ms) {
    if (!this.data) return;
    const i = source ? this.data.turns.findIndex(t => t.source === source && t.start <= ms && ms < t.end) : -1;
    const index = i < 0 ? null : i;
    if (index === this.playing) return;
    this.playing = index;
    if (this.tab !== "Transcript" || !this.lines) return;
    this.lines.querySelector(".playing")?.classList.remove("playing");
    if (index !== null) {
      if (!this.lines.isConnected) return;
      if (!$("query").value) this.reveal(index, false);
      this.lines.children[index]?.classList.add("playing");
    }
  }

  lookup(query) {
    const key = fold(query);
    if (key !== this.lastQuery) {
      if (key && !this.normalized) this.normalized = this.data.turns.map(t =>
        ({t, words: fold(t.text), name: fold(t.speaker)}));
      this.results = key ? lineMatches(this.normalized, key) : [];
      this.lastQuery = key;
    }
    return this.results;
  }

  find(direction) {
    const q = $("query").value.trim();
    const turns = this.data.turns;
    if (this.marked != null && this.lines.children[this.marked]) {
      const previous = this.lines.children[this.marked];
      previous.classList.remove("match");
      previous.lastChild.textContent = turns[this.marked].text;
      previous.querySelector("strong").textContent = turns[this.marked].speaker;
      const next = previous.nextElementSibling;
      if (next?.querySelector("mark")) next.lastChild.textContent = turns[this.marked + 1].text;
    }
    this.marked = null;
    const matches = this.lookup(q);
    $("next").disabled = $("previous").disabled = !matches.length;
    if (!matches.length) {
      $("matches").textContent = q ? "No matches" : "";
      return;
    }
    this.match = direction ? (this.match + matches.length + direction) % matches.length :
      Math.max(0, matches.findIndex(m => m.i === this.preferred));
    const hit = matches[this.match];
    this.preferred = this.marked = hit.i;
    if (hit.rest && this.rendered <= hit.i + 1) this.appendTo(hit.i + 1);
    this.reveal(this.marked, false);
    $("matches").textContent = (this.match + 1) + "/" + matches.length;
    const line = this.lines.children[this.marked];
    line.classList.add("match");
    const turn = turns[hit.i];
    if (hit.speaker) highlight(line.querySelector("strong"), turn.speaker, hit.start, hit.length);
    else highlight(line.lastChild, turn.text, hit.start, hit.length);
    if (hit.rest) highlight(line.nextElementSibling.lastChild, turns[hit.i + 1].text, 0, hit.rest);
  }

  export() {
    const lines = [this.data.title || this.entry.title, ...this.warnings(), this.data.attribution,
      ...this.data.turns.map(formatTurn)].filter(Boolean);
    const a = el("a");
    a.download = "Quill transcript.txt";
    a.href = URL.createObjectURL(new Blob([lines.join("\n\n") + "\n"], {type: "text/plain;charset=utf-8"}));
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    notify("Transcript export requested");
  }
}
