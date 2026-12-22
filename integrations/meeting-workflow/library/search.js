import {$, button, date, el, request, timestamp} from "./ui.js";

// Equivalent to library_search.fold. Keep raw strings for display and exports.
export function fold(value) {
  return value.normalize("NFKD").replace(/\p{M}/gu, "").toLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, " ").trim();
}

// Map a match in normalized text back to the original characters, including
// accents and punctuation. Do this only for visible results or the active line.
export function highlight(node, value, start, length) {
  if (start < 0 || !length) return;
  let lo, hi, offset = 0, n = 0, space = false;
  for (const c of value) {
    const units = c.normalize("NFKD").toLowerCase().replace(/\p{M}/gu, "");
    if (!units && hi === offset) hi += c.length;
    for (const u of units) {
      if (/[\p{L}\p{N}]/u.test(u)) {
        if (space) n++;
        space = false;
        if (n >= start && n < start + length) {
          if (lo == null) lo = offset;
          hi = offset + c.length;
        }
        n += u.length;
      } else if (n) space = true;
    }
    if (n > start + length) break;
    offset += c.length;
  }
  if (lo != null) node.replaceChildren(value.slice(0, lo), el("mark", "", value.slice(lo, hi)), value.slice(hi));
}

export function lineMatches(lines, query) {
  const result = [];
  if (!query) return result;
  lines.forEach((line, i) => {
    const start = line.words.indexOf(query);
    if (start >= 0) result.push({i, start, length: query.length});
    else if (line.name.includes(query)) result.push({i, speaker: true, start: line.name.indexOf(query), length: query.length});
    else {
      const next = lines[i + 1];
      if (!next || !line.words || !next.words || line.t.speaker !== next.t.speaker ||
          line.t.source !== next.t.source || !Number.isInteger(line.t.end) ||
          line.t.end > next.t.start || next.t.start - line.t.end > 1500) return;
      const size = line.words.length;
      const pos = (line.words + " " + next.words.slice(0, query.length)).indexOf(query, Math.max(0, size + 1 - query.length));
      if (pos >= 0 && pos < size) result.push({i, start: pos, length: size - pos, rest: query.length - size + pos - 1});
    }
  });
  return result;
}

const count = (n, word) => n + " " + word + (n === 1 ? "" : "s");
const input = () => $("search").value.trim();
const hint = text => el("p", "hint", text);

export class TranscriptSearch {
  constructor(reader, changed) {
    this.reader = reader;
    this.changed = changed;
    $("scope").onchange = () => this.reset();
    $("submit-search").onclick = () => this.run ? this.stop() : this.submit();
  }

  configure(index) {
    if (index === this.index) return;
    this.clear();
    this.index = index;
    const active = !!index;
    $("transcript-tools").hidden = !active;
    $("search").placeholder = active ? "Words or speaker name" : "Find a meeting";
    $("search").setAttribute("aria-label", active ? "Search transcripts" : "Filter by title, participant, date or folder");
    $("rows").setAttribute("aria-label", active ? "Transcript results" : "Meetings");
    if (!active) return;
    const scope = $("scope");
    scope.replaceChildren(new Option("All meetings", "all"), new Option("On This Mac", "mac"));
    for (const a of index.accounts) scope.append(new Option("Filed in " + a.label + " Drive", a.key));
    this.reset();
  }

  clear() {
    this.run?.abort();
    this.run = null;
    this.index = null;
    this.available = [];
    this.stats = null;
    $("coverage").textContent = "";
    $("rows").removeAttribute("aria-busy");
    $("submit-search").textContent = "Search";
  }

  reset() {
    const index = this.index;
    this.clear();
    this.index = index;
    this.reader.clear();
    $("submit-search").disabled = !fold(input());
    const scope = $("scope").value;
    this.available = index.entries.filter(m => m.searchable && (scope === "all" ||
      (scope === "mac" ? !m.cloud : m.account === scope && m.filed)));
    const n = this.available.length;
    const cloud = this.available.filter(m => m.cloud).length;
    $("coverage").textContent = count(n, "transcript") + (cloud ? " · " + cloud + " in Drive only" : "");
    $("rows").replaceChildren(hint(n ? (cloud ?
      "Press Return to search. Quill checks Drive access for cloud-only meetings." :
      "Press Return to search the available transcripts.") : "No transcripts available here."));
    $("rows").scrollTop = 0;
    if (!n) $("submit-search").disabled = true;
  }

  stop() {
    if (!this.run) return;
    this.run.abort();
    this.finish(true);
  }

  finish(stopped = false) {
    this.run = null;
    $("submit-search").textContent = "Search";
    $("rows").removeAttribute("aria-busy");
    this.progress(stopped);
    const {matches, skipped} = this.stats;
    if (!matches) $("rows").replaceChildren(hint(stopped ? "Search stopped." : skipped ?
      "No matches in the transcripts Quill could check." : "No matching words or speakers."));
    if (skipped && !stopped) $("rows").append(hint("Some transcripts were unavailable or changed. Refresh the Library and try again."));
  }

  progress(stopped = false) {
    const {matches, meetings, checked, skipped} = this.stats;
    const label = matches ? count(matches, "line") + " in " + count(meetings, "meeting") :
      checked ? "No matches" : "No transcripts checked";
    const progress = checked + "/" + this.available.length + " checked";
    $("coverage").textContent = (this.run || stopped ? (stopped ? "Stopped · " : "") + progress +
      (matches ? " · " + label : "") : label) + (skipped ? " · " + skipped + " unavailable" : "");
  }

  async submit() {
    const query = input();
    if (this.run || !fold(query) || !this.available.length) return;
    this.reset();
    const controller = this.run = new AbortController();
    const signal = controller.signal;
    this.stats = {checked: 0, matches: 0, meetings: 0, skipped: 0};
    $("submit-search").textContent = "Stop";
    const rows = $("rows");
    rows.setAttribute("aria-busy", "true");
    const local = this.available.filter(m => !m.cloud);
    const remote = this.available.filter(m => m.cloud);
    const rank = new Map([...local, ...remote].map((m, i) => [m.id, i]));
    const path = this.index.revision + "/search";
    rows.replaceChildren(hint(local.length ? "Searching this Mac…" : "Checking Drive transcripts…"));

    const check = async (page, cloud) => {
      const ids = page.map(m => m.id);
      let data;
      try {
        data = await request(path, {body: {query, cloud, ids}, signal});
      } catch (error) {
        if (signal.aborted) return;
        if (error.status === 409) {
          controller.abort();
          return this.changed();
        }
        data = {results: [], skipped: ids};
      }
      if (signal.aborted) return;
      this.stats.skipped += data.skipped.length;
      this.stats.checked += ids.length - data.skipped.length;
      for (const group of data.results) {
        if (!this.stats.matches) rows.replaceChildren();
        this.stats.matches += group.count;
        this.stats.meetings++;
        // Show each reply immediately without moving existing buttons or
        // letting network order determine which meeting appears first.
        const block = this.group(page.find(m => m.id === group.id), group, query);
        const position = rank.get(group.id);
        block.dataset.rank = position;
        const next = Array.from(rows.children).find(el => Number(el.dataset.rank) > position);
        rows.insertBefore(block, next ?? null);
      }
      this.progress();
    };

    // Keep a fast first result even when the next local meeting is long.
    // Each Drive request still checks just one meeting on its own account.
    const onMac = async () => {
      if (!local.length) return;
      await check(local.slice(0, 1), false);
      for (let i = 1; !signal.aborted && i < local.length; i += 12) {
        await check(local.slice(i, i + 12), false);
      }
      if (!signal.aborted && !this.stats.matches && this.stats.checked < this.available.length) {
        rows.replaceChildren(hint("Checking Drive transcripts…"));
      }
    };
    const remaining = remote.values();
    const onDrive = async () => {
      while (!signal.aborted) {
        const item = remaining.next();
        if (item.done) return;
        await check([item.value], true);
      }
    };
    await Promise.all([onMac(), onDrive(), onDrive()]);
    if (!signal.aborted) this.finish();
  }

  group(entry, group, query) {
    const key = fold(query);
    const account = this.index.accounts.find(a => a.key === entry.account);
    const where = entry.filed ? [account?.label, entry.folder].filter(Boolean).join(" / ") :
      entry.cloud ? "Drive" : "On This Mac";
    const block = el("section", "search-group",
      el("h2", "row-title", entry.title),
      el("p", "meta", [date(entry.recorded), where, count(group.count, "line")].filter(Boolean).join(" · ")));
    if (group.warning) block.append(el("p", "hit-warning", "Check the transcript warning"));
    for (const hit of group.hits) {
      const excerpt = el("span", "excerpt", hit.snippet);
      const speaker = el("span", "ellipsis", hit.speaker);
      for (const node of [excerpt, speaker]) {
        const value = node.textContent;
        highlight(node, value, fold(value).indexOf(key), key.length);
      }
      const b = button("transcript-hit", () => {
        $("rows").querySelector("[aria-current]")?.removeAttribute("aria-current");
        b.setAttribute("aria-current", "true");
        this.reader.open(entry, this.index, null, {tab: "Transcript", target: {query, hit,
          stale: () => {
            if (!b.isConnected) return;
            block.replaceChildren(hint("This meeting changed or is unavailable. Search again."));
            this.stats.meetings--;
            this.stats.matches -= group.count;
            this.stats.checked--;
            this.stats.skipped++;
            this.progress();
          }}});
        if (matchMedia("(max-width: 700px)").matches) $("back").focus();
      }, el("span", "hit-head", el("time", "", timestamp(hit.start)), speaker), excerpt);
      block.append(b);
    }
    if (group.count > group.hits.length) block.append(el("p", "more-hits",
      "Open a result to see all " + group.count + " lines."));
    return block;
  }
}
