// The native audio element can request an entire file for an open-ended
// range. Schedule bounded WAV windows instead, using the audio device clock.
// A new play or seek owns its own abort signal and scheduled sources.
export class DriveStream {
  constructor(context, url, start, events) {
    this.context = context;
    this.url = url;
    this.start = Math.floor(start);
    this.events = events;
    this.control = new AbortController();
    this.queue = [];
    this.last = this.start;
  }

  get position() {
    const now = this.context.currentTime;
    for (const part of this.queue) {
      if (now <= part.end) {
        const fraction = Math.max(0, (now - part.at) / (part.end - part.at));
        return (part.first + part.count * fraction) * 1000 / this.rate;
      }
    }
    return this.last;
  }

  stop() {
    this.control.abort();
    clearTimeout(this.timer);
    clearInterval(this.tick);
    for (const {node} of this.queue) {
      node.onended = null;
      node.stop();
      node.disconnect();
    }
    this.queue.length = 0;
  }

  async play(debounce) {
    try {
      // Start the context inside the user's gesture, before the first fetch.
      await this.context.resume();
      if (this.control.signal.aborted) return;
      if (debounce) this.timer = setTimeout(() => this.next(), 140);
      else await this.next();
    } catch {
      if (!this.control.signal.aborted) this.events.failed(0);
    }
  }

  async next() {
    const signal = this.control.signal;
    if (signal.aborted) return;
    const first = this.cursor === undefined;
    const headers = {"X-Quill-Library": "1"};
    headers[first ? "X-Quill-Start" : "X-Quill-Frame"] = String(first ? this.start : this.cursor);
    // The first refill has at most eight seconds to arrive. Grow to full windows
    // once there is enough queued audio to cover a slower round trip.
    if (this.windows === 1) headers["X-Quill-Fill"] = "short";
    try {
      const reply = await fetch(this.url, {headers, credentials: "omit", cache: "no-store",
        redirect: "error", signal});
      if (signal.aborted) return;
      if (!reply.ok) return this.events.failed(reply.status);
      const [frame, count, total, rate] = ["Frame", "Frames", "Total", "Rate"].map(name => {
        const value = reply.headers.get("X-Quill-" + name);
        if (!/^\d{1,12}$/.test(value)) throw new Error("Missing frame information");
        return Number(value);
      });
      if (rate < 1000 || rate > 384000 || !count || count > 20 * rate || frame + count > total ||
          frame !== (first ? Math.floor(this.start * rate / 1000) : this.cursor) ||
          (!first && (this.rate !== rate || this.total !== total))) throw new Error("Invalid window");
      const bytes = await reply.arrayBuffer();
      if (signal.aborted) return;
      if (bytes.byteLength > 4194304 + 44) throw new Error("Oversized window");
      const audio = await this.context.decodeAudioData(bytes);
      if (signal.aborted) return;
      if (Math.abs(audio.duration - count / rate) > .001) throw new Error("Wrong duration");
      this.rate = rate;
      this.total = total;
      this.cursor = frame + count;
      this.windows = (this.windows || 0) + 1;
      this.last = this.cursor * 1000 / rate;
      const node = this.context.createBufferSource();
      node.buffer = audio;
      node.connect(this.context.destination);
      const tail = this.queue[this.queue.length - 1];
      const at = Math.max(this.context.currentTime + .025, tail?.end || 0);
      const part = {node, first: frame, count, at, end: at + audio.duration};
      node.onended = () => {
        if (signal.aborted) return;
        node.disconnect();
        this.queue = this.queue.filter(other => other !== part);
        if (this.queue.length) return;
        if (this.cursor === this.total) this.events.ended();
        else this.events.waiting();
      };
      node.start(at);
      this.queue.push(part);
      this.events.ready(total * 1000 / rate);
      if (first) this.tick = setInterval(() => this.events.time(), 150);
      if (this.cursor < total) {
        // At most one request in flight. Only refill near the end of the
        // buffered audio, so leaving the tab cannot spool a whole meeting.
        const refill = () => {
          const wait = part.end - this.context.currentTime - 11;
          if (wait > 0) this.timer = setTimeout(refill, wait * 1000);
          else this.next();
        };
        this.timer = setTimeout(refill, 250);
      }
    } catch {
      if (!signal.aborted) this.events.failed(0);
    }
  }
}
