import test from "node:test";
import assert from "node:assert/strict";
import {Player} from "../library/player.js";
import {DriveStream} from "../library/stream.js";

const local = {duration: 300, tracks: [{source:"mic", offset:0}, {source:"system", offset:250}]};
const drive = {...local, tracks: local.tracks.map((t,i) => ({...t, size:50, key:String(i)}))};
const path = "api/config/audio/selected";
const streaming = {...drive, tracks: drive.tracks.map(t => ({...t, stream:true, canDownload:true}))};

class Clock {
  constructor() { this.currentTime = 0; this.nodes = []; }
  async resume() { this.state = "running"; }
  async suspend() { this.state = "suspended"; }
  async close() { this.state = "closed"; }
  async decodeAudioData() { return {duration: 6}; }
  createBufferSource() {
    const node = {start(when) { this.at = when; }, stop() { this.stopped = true; }, connect() {}, disconnect() {}};
    this.nodes.push(node);
    return node;
  }
}
function reply(frame, count = 48000) {
  return new Response(new Uint8Array([1]), {headers:{"X-Quill-Frame": String(frame),
    "X-Quill-Frames": String(count), "X-Quill-Total":"2400000", "X-Quill-Rate":"8000"}});
}

// Simulate the player controls. No browser, audio hardware or network required.
function fixture(t) {
  function element() {
    return {append() {}, replaceChildren() {},
      getAttribute(k) { return this[k] ?? null; },
      setAttribute(k, v) { this[k] = v; },
      removeAttribute(k) { delete this[k]; }};
  }
  const audio = {...element(), paused:true, currentTime:0, duration:300, readyState:1,
    load() {this.currentTime = 0;},
    pause() {this.paused = true;},
    async play() {this.paused = false;}};
  const dom = {audio};
  globalThis.document = {createElementNS:element, createElement:element,
    getElementById: id => dom[id] ??= element()};
  globalThis.window = {addEventListener() {}};
  t.after(() => { player.reset(); delete globalThis.document; delete globalThis.window; });
  const times = [];
  const player = new Player((...position) => times.push(position), () => player.reset());
  return {dom, audio, player, times};
}

test("track offsets, silence before playback and position after a refresh", t => {
  const {player, audio, times} = fixture(t);
  player.setup(path, local);
  assert.equal(times.at(-1)[0], null);
  player.seek(6000, "system", true);
  assert.equal(audio.currentTime, 5.75);
  assert.equal(audio.src, path + "/system");
  const previous = player.snapshot();
  player.reset();
  player.setup(path, local, previous);
  assert.deepEqual(times.at(-1), ["system", 6000]);
  assert.equal(audio.src, undefined);
  player.reset();
  player.setup(path + "-changed", local, previous);
  assert.equal(times.at(-1)[0], null);
});

test("opening a transcript match positions only its own track and waits for Play", t => {
  const {player, audio, times, dom} = fixture(t);
  const get = t.mock.method(globalThis, "fetch", async () => { throw new Error("unexpected media read"); });
  for (const input of [local, drive, streaming]) {
    player.reset();
    player.setup(path, input, null, {source:"system", start:10798});
    assert.deepEqual(times.at(-1), ["system", 10798]);
    assert.equal(dom.track.value, "system");
    assert.equal(audio.paused, true);
    assert.equal(audio.src, undefined);
    assert.equal(get.mock.callCount(), 0);
  }
  player.reset();
  player.setup(path, {...local, tracks:local.tracks.slice(0,1)}, null, {source:"system", start:10798});
  assert.equal(times.at(-1)[0], null);
  assert.match(dom["audio-message"].textContent, /no matching audio track/);
});

test("missing channels cannot play the other side or continue a previous track", t => {
  const {player, audio, dom} = fixture(t);
  player.setup(path, {...local, tracks:local.tracks.slice(0,1)});
  player.seek(1000, "mic", true);
  player.seek(2000, "system", true);
  assert.equal(audio.paused, true);
  assert.equal(audio.src, undefined);
  assert.equal(dom["audio-message"].hidden, false);
});

test("Drive does not load on open or scrub, and switching meetings revokes playback", async t => {
  const {player, audio} = fixture(t);
  const get = t.mock.method(globalThis, "fetch", async () => new Response(new Blob(["fixture"])));
  const revoke = t.mock.method(URL, "revokeObjectURL");
  player.setup(path, drive);
  player.seek(4000, "system", false);
  assert.equal(get.mock.callCount(), 0);
  await player.seek(6000, "system", true);
  assert.equal(get.mock.calls[0].arguments[0], "api/config/play/selected/system/1");
  assert.equal(audio.currentTime, 5.75);
  const source = audio.src;
  player.seek(8000, "system", true);
  assert.equal(get.mock.callCount(), 1);
  player.reset();
  assert.equal(revoke.mock.calls[0].arguments[0], source);
  assert.equal(audio.src, undefined);
});

test("a late Drive response cannot play after cancellation or a meeting change", async t => {
  const {player, audio, dom} = fixture(t);
  let finish;
  t.mock.method(globalThis, "fetch", () => new Promise(resolve => {finish = resolve;}));
  player.setup(path, drive);
  for (const cancel of [() => dom.play.onclick(), () => player.reset()]) {
    const request = player.seek(2000, "mic", true);
    const signal = player.loading.signal;
    cancel();
    assert.equal(signal.aborted, true);
    finish(new Response(new Blob(["fixture"])));
    await request;
    assert.equal(audio.paused, true);
    assert.equal(audio.src, undefined);
  }
});

test("stream seek uses the channel clock, cancels old nodes and never loads a whole track", async t => {
  const {player, dom, audio} = fixture(t);
  window.AudioContext = Clock;
  const get = t.mock.method(globalThis, "fetch", async (url, {headers}) => reply(Number(headers["X-Quill-Start"])*8));
  player.setup(path, streaming);
  player.seek(4250, "system", false);
  assert.equal(get.mock.callCount(), 0);
  await player.seek(4250, "system", true);
  const context = player.context;
  const [url, {headers,signal}] = get.mock.calls[0].arguments;
  assert.equal(url,"api/config/stream/selected/system/1");
  assert.equal(headers["X-Quill-Start"],"4000");
  assert.equal(audio.src, undefined);
  context.currentTime = context.nodes[0].at + 2.7;
  assert(Math.abs(player.position - 6950) < .01);
  await player.seek(28000, "mic", true);
  assert(signal.aborted && context.nodes[0].stopped);
  assert.equal(player.position, 28000);
  dom.play.onclick();
  assert.equal(player.playing, false);
  assert.equal(player.context.state, "suspended");
  assert.equal(player.snapshot().position, 28000);
  player.reset();
  assert.equal(player.context, null);
});

test("late network or decoded audio cannot start after cancelling or leaving", async t => {
  const {player, dom} = fixture(t);
  window.AudioContext = Clock;
  let finish;
  t.mock.method(globalThis, "fetch", () => new Promise(resolve => {finish = resolve;}));
  player.setup(path, streaming);
  const play = player.seek(0,"mic",true);
  await Promise.resolve();
  const context = player.context;
  const signal = player.stream.control.signal;
  dom.play.onclick();
  assert.equal(signal.aborted, true);
  finish(reply(0));
  await play;
  assert.equal(context.nodes.length, 0);
  let decode, ready;
  const started = new Promise(resolve => {ready=resolve;});
  context.decodeAudioData = () => new Promise(resolve => {decode=resolve;ready();});
  const again = player.seek(0,"mic",true);
  await Promise.resolve();
  finish(reply(0));
  await started;
  player.reset();
  decode({duration:6});
  await again;
  assert.equal(context.nodes.length, 0);
  assert.equal(context.state, "closed");
});

test("stalls freeze the meeting clock and never splice the wrong continuation", async t => {
  const context = new Clock();
  const errors = [];
  let waits = 0;
  const events = {ready() {},time() {},failed: status => errors.push(status), waiting:()=>waits++};
  const stream = new DriveStream(context,"/only-this-test",1000,events);
  t.after(() => stream.stop());
  const get = t.mock.method(globalThis,"fetch",async()=>reply(8000));
  await stream.play(false);
  clearTimeout(stream.timer);
  context.currentTime = 15;
  context.nodes[0].onended();
  assert.equal(waits, 1);
  assert.equal(stream.position, 7000);
  await stream.next();
  assert.equal(get.mock.calls[1].arguments[1].headers["X-Quill-Frame"], "56000");
  assert.equal(get.mock.calls[1].arguments[1].headers["X-Quill-Fill"], "short");
  assert.deepEqual(errors, [0]);
  assert.equal(context.nodes.length, 1);
});

test("stream errors never trigger a whole download or change the selected speaker", async t => {
  const {player, dom} = fixture(t);
  window.AudioContext = Clock;
  const get = t.mock.method(globalThis, "fetch", async () => new Response("{}", {status:503}));
  player.setup(path, streaming);
  await player.seek(5200,"system",true);
  assert.equal(player.position, 5200);
  assert.equal(player.track.source, "system");
  assert.equal(player.playing, false);
  assert.match(dom["audio-message"].textContent, /Couldn’t stream/);
  assert.equal(get.mock.callCount(), 1);
});
