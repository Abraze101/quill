import test from "node:test";
import assert from "node:assert/strict";
import {fold, highlight, lineMatches, TranscriptSearch} from "../library/search.js";

const find = (query, next = {}) => lineMatches([
  {text:"A PRICÍNG", speaker:"Renée", start:200, end:1400, source:"mic"},
  {text:"objection. Let’s discuss it.", speaker:"Renée", start:1700, end:2900, source:"mic", ...next}
].map(t => ({t, words:fold(t.text), name:fold(t.speaker)})), fold(query));

test("global hits and Find use the same short continuation and correction rules", () => {
  assert.deepEqual(find("pricing–objection"), [{i:0, start:2, length:7, rest:9}]);
  assert.deepEqual(find("objection"), [{i:1, start:0, length:9}]);
  assert.deepEqual(find("renee").map(m => m.speaker), [true, true]);
  assert.equal(find("LET'S discuss")[0].i, 1);
  assert.deepEqual(find("   "), []);
  for (const next of [{source:"system"}, {speaker:"Ren"}, {start:3100}, {start:950}]) {
    assert.deepEqual(find("pricing objection", next), []);
  }
});

test("highlight uses text nodes and keeps punctuation and combining marks", t => {
  globalThis.document = {createElement(tag) {return {tag, append(text) { this.text = text; }};}};
  t.after(() => {delete globalThis.document;});
  const node = {replaceChildren(...items) {this.items = items;}};
  for (const item of ["Pílot—outline", "Pilot,    outline", "Café", "Cafe\u0301", "oﬀer"]) {
    const text = "<img>  " + item + "!";
    const key = fold(item);
    highlight(node, text, fold(text).indexOf(key), key.length);
    assert.deepEqual(node.items.slice(0,1), ["<img>  "]);
    assert.equal(node.items[1].tag, "mark");
    assert.equal(node.items[1].text, item);
    assert.equal(node.items[2], "!");
  }
});

function setup(t, entries) {
  const nodes = {};
  const element = () => ({
    append(...xs) {this.children.push(...xs);}, children:[],
    insertBefore(node, anchor) {
      this.children.splice(anchor ? this.children.indexOf(anchor) : this.children.length, 0, node);
    },
    replaceChildren(...xs) {this.children = xs;},
    setAttribute(k, v) {this[k] = v;}, removeAttribute(k) {delete this[k];}
  });
  globalThis.document = {getElementById:id => nodes[id] ??= element(), createElement:element};
  t.after(() => {delete globalThis.document;});
  const search = new TranscriptSearch({clear() {}}, () => assert.fail("unexpected settings change"));
  search.group = entry => ({id:entry.id, dataset:{}});
  search.index = {entries, revision:"test"};
  nodes.scope.value = "all";
  nodes.search = {...element(), value:"customer"};
  return {nodes, search};
}

test("a single local result leads the batches, Mac scope never contacts Drive", async t => {
  const entries = Array.from({length:15}, (_, i) => ({id:i, searchable:true, filed:true, cloud:i < 2}));
  const {nodes, search} = setup(t, [...entries, {id:15, folderOnly:true}]);
  const batches = [];
  t.mock.method(globalThis, "fetch", async (url, params) => {
    assert.equal(params.method, "POST");
    assert.equal(params.cache, "no-store");
    assert(!url.includes("customer"));
    const {ids, cloud} = JSON.parse(params.body);
    batches.push([cloud, ids.length]);
    return Response.json({skipped: cloud ? [ids[0]] : [], results: []});
  });
  search.reset();
  assert.equal(batches.length, 0);
  await search.submit();
  assert.deepEqual(batches, [[false,1], [true,1], [true,1], [false,12]]);
  assert.match(nodes.coverage.textContent, /2 unavailable/);
  batches.length = 0;
  nodes.scope.value = "mac";
  search.reset();
  await search.submit();
  assert.deepEqual(batches, [[false,1], [false,12]]);
});

function controlled(t, entries = [1,2,3,4].map(id => ({id, searchable:true, cloud:true}))) {
  const {nodes, search} = setup(t, entries);
  const calls = [];
  t.mock.method(globalThis, "fetch", (url, params) => new Promise(resolve => {
    const {ids, cloud} = JSON.parse(params.body);
    calls.push({ids, cloud, signal:params.signal, reply(status = 200) {
      resolve(Response.json({results:ids.map(id => ({id, count:1, hits:[]})), skipped:[]}, {status}));
    }});
  }));
  search.reset();
  return {nodes, search, calls, shown:() => nodes.rows.children.filter(node => node.id != null).map(node => node.id)};
}

const tick = () => new Promise(resolve => setImmediate(resolve));

test("two Drive checks progress independently and keep the same order as the Library", async t => {
  const {nodes, search, calls, shown} = controlled(t);
  const pending = search.submit();
  assert.equal(calls.length, 2);
  calls[1].reply();
  await tick();
  assert.deepEqual(shown(), [2]);
  assert.equal(calls.length, 3);
  calls[2].reply(503);
  await tick();
  assert.equal(calls.length, 4);
  calls[3].reply();
  calls[0].reply();
  await pending;
  assert.deepEqual(shown(), [1,2,4]);
  assert.equal(nodes.rows.children.at(-1).className, "hint");
  assert.deepEqual(calls.map(c => c.ids), [[1],[2],[3],[4]]);
  assert.deepEqual(search.stats, {checked:3, matches:3, meetings:3, skipped:1});
  assert.equal(nodes.coverage.textContent, "3 lines in 3 meetings · 1 unavailable");
  assert.equal(nodes.rows["aria-busy"], undefined);
});

test("Stop retains visible matches, cancels both requests and never starts the next reader", async t => {
  const {nodes, search, calls, shown} = controlled(t);
  const pending = search.submit();
  calls[0].reply();
  await tick();
  search.stop();
  calls[1].reply();
  calls[2].reply();
  await pending;
  assert.equal(calls.length, 3);
  assert(calls.every(c => c.signal.aborted));
  assert.deepEqual(shown(), [1]);
  assert.match(nodes.coverage.textContent, /Stopped · 1\/4 checked/);
});

test("a replacement search ignores late replies, including an older 409", async t => {
  const {nodes, search, calls, shown} = controlled(t, [0,1,2,3].map(id => ({
    id, searchable:true, cloud:id > 1, account:"primary", filed:true
  })));
  const first = search.submit();
  assert.deepEqual(calls.map(c => c.ids), [[0],[2],[3]]);
  nodes.scope.value = "mac";
  search.reset();
  const next = search.submit();
  calls[2].reply(409);
  calls[1].reply();
  calls[0].reply();
  await first;
  assert.equal(nodes.rows["aria-busy"], "true");
  calls[3].reply();
  await tick();
  calls[4].reply();
  await next;
  assert.deepEqual(shown(), [0,1]);
  assert.equal(nodes.coverage.textContent, "2 lines in 2 meetings");
});

test("an account change aborts the other checks and clears existing excerpts once", async t => {
  const {nodes, search, calls} = controlled(t);
  let refreshed = 0;
  search.changed = () => {
    refreshed++;
    search.clear();
    nodes.rows.replaceChildren();
  };
  const pending = search.submit();
  calls[1].reply();
  await tick();
  calls[0].reply(409);
  calls[2].reply(409);
  await pending;
  assert.equal(refreshed, 1);
  assert.equal(calls.length, 3);
  assert(calls.every(c => c.signal.aborted));
  assert.equal(nodes.rows.children.length, 0);
});

test("account filters omit unfiled work and use the local copy of filed meetings", async t => {
  const {nodes, search, calls, shown} = controlled(t, [0,1,2,3,4].map(id => ({
    id, searchable:true, cloud:id > 0, account:id === 1 ? "primary" : "secondary", filed:id !== 2
  })));
  nodes.scope.value = "secondary";
  search.reset();
  const pending = search.submit();
  assert.deepEqual(calls.map(c => [c.cloud, c.ids]), [[false,[0]], [true,[3]], [true,[4]]]);
  calls.reverse().forEach(c => c.reply());
  await pending;
  assert.deepEqual(shown(), [0,3,4]);
});
