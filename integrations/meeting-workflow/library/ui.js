const paths = {
  feather: "M20 12a6 6 0 0 0-8-8L4.6 11.4 4 20l8.6-.6L20 12ZM2 22 15 9M9 15h7",
  sidebar: "M3 4h18v16H3zM9 4v16",
  refresh: "M4 4v6h6M4 10a8 8 0 1 1 1 7",
  recent: "M3.5 6v5h5M4 10a8.5 8.5 0 1 1 1.6 7.3M12 7v5l3 2",
  folder: "M3 6a2 2 0 0 1 2-2h5l3 3h6a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z",
  issue: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7.5V13M12 16.5h.01",
  cloud: "M6 18a4.5 4.5 0 0 1-.4-9 6.5 6.5 0 0 1 12.6 1.1A4 4 0 0 1 18 18Z",
  mac: "M4 16V6a1 1 0 0 1 1-1h14a1 1 0 0 1 1 1v10M2 18h20l-1 1.4H3Z",
  select: "M5 12l4 4L19 6M3 4h10m7 8v8H3V4",
  check: "M5 12l4 4L19 6",
  circle: "M20 12a8 8 0 1 1-16 0 8 8 0 1 1 16 0Z",
  right: "m8 5 7 7-7 7",
  back: "m14 5-7 7 7 7",
  up: "m5 15 7-7 7 7",
  down: "m5 9 7 7 7-7",
  search: "M17 10.5A6.5 6.5 0 1 1 4 10.5a6.5 6.5 0 1 1 13 0ZM15.4 15.4 21 21",
  close: "m6 6 12 12M6 18 18 6",
  external: "M6 18 18 6H8m10 0v10",
  download: "M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4",
  play: "M7 4.5v15l12-7.5Z",
  pause: "M8 5v14M16 5v14",
  document: "M5 3h9l5 5v13H5ZM14 3v6h5M8 13h8m-8 4h5",
  sound: "M4 10v4m4-8v12m4-15v18m4-14v10m4-7v4",
};
paths.add = paths.folder + "M9 14h6m-3-3v6";
export const $ = id => document.getElementById(id);

export function el(tag, cls, ...contents) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  node.append(...contents.filter(x => x !== null && x !== undefined));
  return node;
}

export function icon(key) {
  const make = tag => document.createElementNS("http://www.w3.org/2000/svg", tag);
  const svg = make("svg");
  svg.setAttribute("aria-hidden", "true");
  svg.setAttribute("viewBox", "0 0 24 24");
  const path = make("path");
  path.setAttribute("d", paths[key]);
  path.setAttribute("fill", key === "play" ? "currentColor" : "none");
  path.setAttribute("stroke", "currentColor");
  path.setAttribute("stroke-width", key === "pause" ? 3 : 1.65);
  path.setAttribute("stroke-linejoin", "round");
  path.setAttribute("stroke-linecap", "round");
  svg.append(path);
  return svg;
}

export function button(cls, handler, ...nodes) {
  const b = el("button", cls, ...nodes);
  b.type = "button";
  b.addEventListener("click", handler);
  return b;
}

export function link(href, text, cls = "link") {
  const a = el("a", cls, text, icon("external"));
  a.href = href;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

export function timestamp(ms) {
  const n = Math.floor(Math.max(0, ms || 0) / 1000);
  const pad = i => String(i).padStart(2, "0");
  return (n >= 3600 ? Math.floor(n / 3600) + ":" + pad(Math.floor(n / 60) % 60)
                    : Math.floor(n / 60)) + ":" + pad(n % 60);
}

export function date(recorded, full = false) {
  if (recorded === null) return "";
  const time = new Date(recorded * 1000);
  if (!Number.isFinite(time.getTime())) return "";
  const today = new Date();
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  if (full) return time.toLocaleString(undefined, {dateStyle: "medium", timeStyle: "short"});
  if (today.toDateString() === time.toDateString()) return time.toLocaleTimeString(undefined, {timeStyle: "short"});
  if (yesterday.toDateString() === time.toDateString()) return "Yesterday";
  return time.toLocaleDateString(undefined, {month: "short", day: "numeric",
    year: time.getFullYear() === today.getFullYear() ? undefined : "numeric"});
}

let timer;
export function notify(text) {
  $("notice").textContent = text;
  $("notice").hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => { $("notice").hidden = true; }, 4300);
}

export async function request(path, {signal, body} = {}) {
  const headers = {"X-Quill-Library": "1"};
  if (body) headers["Content-Type"] = "application/json";
  const response = await fetch("api/" + path, {method: body ? "POST" : "GET", headers, signal,
    cache: "no-store", credentials: "omit", redirect: "error", body: body ? JSON.stringify(body) : undefined});
  if (!response.ok) throw Object.assign(new Error("Library unavailable"), {status: response.status});
  return response.json();
}
