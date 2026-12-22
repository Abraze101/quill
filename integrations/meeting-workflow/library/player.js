import {$, el, icon, timestamp} from "./ui.js";
import {DriveStream} from "./stream.js";

const label = source => source === "mic" ? "Microphone" : "System audio";
const bytes = track => Math.max(1, Math.ceil(track.size / (1024 * 1024))) + " MB";

// All positions outside this class are meeting time in milliseconds. A channel
// may have started later. Never silently substitute the other speaker's track.
export class Player {
  constructor(onTime, changed) {
    this.onTime = onTime;
    this.changed = changed;
    this.audio = $("audio");
    this.reset();
    $("track").onchange = () => this.seek(this.position, $("track").value, this.playing);
    $("play").onclick = () => {
      if (this.loading) {
        this.release();
        this.hint();
        return;
      }
      if (!this.track) return;
      if (this.playing) this.pause();
      else this.seek(this.ended ? 0 : this.position, this.track.source, true);
    };
    $("scrub").oninput = () => this.seek(Number($("scrub").value) * 1000, this.track.source, this.playing, true);
    this.audio.onloadedmetadata = () => {
      if (!this.track || this.stream) return;
      this.apply();
      this.render();
    };
    this.audio.onplay = () => { if (!this.stream) this.playButton(true); };
    this.audio.onpause = () => { if (!this.stream) this.playButton(false); };
    this.audio.ontimeupdate = () => this.render();
    this.audio.onseeked = () => this.render();
    this.audio.onended = () => {
      if (this.stream) return;
      this.playButton(false);
      this.onTime(null, null);
    };
    this.audio.onerror = () => {
      if (this.audio.hasAttribute("src")) this.report("Quill couldn’t play this track. Check the recording in Processing Center.");
    };
    window.addEventListener("pagehide", () => this.release());
  }

  get position() {
    if (this.stream) return this.track.offset + this.stream.position;
    return this.pending ?? (this.audio.currentTime * 1000 + (this.track?.offset || 0));
  }

  get playing() { return Boolean(this.stream) || !this.audio.paused; }
  get ended() { return this.streamEnded || (!this.stream && this.audio.ended); }

  stopStream() {
    if (!this.stream) return;
    this.pending = this.position;
    this.stream.stop();
    this.stream = null;
    this.playButton(false);
  }

  pause() {
    if (this.stream) {
      this.stopStream();
      this.context.suspend().catch(() => {});
      this.hint();
      this.render();
    } else if (this.loading) {
      this.release();
      this.hint();
    } else this.audio.pause();
  }

  release() {
    this.session = (this.session || 0) + 1;
    this.stopStream();
    this.context?.close().catch(() => {});
    this.context = null;
    this.streamEnded = false;
    this.loading?.abort();
    this.loading = null;
    this.audio.pause();
    this.audio.removeAttribute("src");
    this.audio.load();
    if (this.objectURL) URL.revokeObjectURL(this.objectURL);
    this.objectURL = null;
    this.loaded = null;
    this.playButton(false);
  }

  reset() {
    this.release();
    this.durations = new WeakMap();
    this.fullOnly = new WeakSet();
    this.positioned = false;
    this.track = null;
    this.pending = null;
    this.tracks = [];
    this.report("");
    $("player").hidden = true;
  }

  snapshot() {
    return this.track && {position: this.ended ? 0 : this.position, positioned: this.positioned && !this.ended,
      source: this.track.source, signature: this.signature};
  }

  setup(path, data, resume, turn) {
    this.tracks = data.tracks;
    if (!this.tracks.length) return;
    this.path = path;
    this.signature = JSON.stringify([path, this.tracks, data.duration]);
    this.length = (data.duration || 0) * 1000;
    const keep = resume && resume.signature === this.signature;
    const target = turn && this.tracks.find(t => t.source === turn.source);
    this.track = target || (keep && this.tracks.find(t => t.source === resume.source)) || this.tracks[0];
    $("track").replaceChildren(...this.tracks.map(t => {
      const opt = el("option", "", label(t.source));
      opt.value = t.source;
      return opt;
    }));
    $("track").value = this.track.source;
    if (target) {
      // Position the controls only. Don't fetch media until the user presses Play.
      this.pending = Math.max(target.offset, turn.start);
      this.positioned = true;
    } else if (keep) {
      this.pending = resume.position;
      this.positioned = resume.positioned;
    }
    $("player").hidden = false;
    this.hint();
    if (turn && !target) this.report("This line has no matching audio track. Choose a playable line to listen.");
    this.render();
  }

  playButton(playing) {
    if (this.stream && !this.stream.queue.length) {
      $("play").replaceChildren(icon("close"));
      $("play").setAttribute("aria-label", "Cancel audio streaming");
      return;
    }
    if (this.loading) {
      $("play").replaceChildren(icon("close"));
      $("play").setAttribute("aria-label", "Cancel audio download");
      return;
    }
    $("play").replaceChildren(icon(playing ? "pause" : "play"));
    $("play").setAttribute("aria-label", playing ? "Pause" : "Play");
  }

  hint() {
    if (this.track.stream && !this.fullOnly.has(this.track)) return this.report("Streams from Drive when you press Play.");
    this.report(this.track.key ? "Play loads this track from Drive (" + bytes(this.track) + ")." : "");
  }

  report(message) {
    $("audio-message").textContent = message;
    $("audio-message").hidden = !message;
  }

  render() {
    if (!this.track) return;
    const at = this.position;
    const end = this.durations.get(this.track) ?? (Number.isFinite(this.audio.duration)
      ? this.audio.duration * 1000 + this.track.offset : this.length);
    $("elapsed").textContent = timestamp(at);
    $("length").textContent = end > 0 ? timestamp(end) : "";
    $("scrub").max = (end || 1) / 1000;
    $("scrub").disabled = !end;
    $("scrub").value = at / 1000;
    $("scrub").setAttribute("aria-valuetext", timestamp(at));
    this.onTime(this.positioned && !this.ended ? this.track.source : null, at);
  }

  apply() {
    if (this.pending === null || this.audio.readyState < 1) return;
    const seconds = Math.max(0, this.pending - this.track.offset) / 1000;
    if (Number.isFinite(this.audio.duration) && seconds >= this.audio.duration) {
      this.audio.pause();
      this.report("This point is beyond the end of the selected track.");
    }
    this.audio.currentTime = seconds;
    this.pending = null;
  }

  async fromDrive(track) {
    const control = this.loading = new AbortController();
    this.playButton(false);
    this.report("Checking Drive and loading " + label(track.source).toLowerCase() + " (" + bytes(track) + ")…");
    try {
      const url = this.path.replace("/audio/", "/play/") + "/" + track.source + "/" + track.key;
      const response = await fetch(url, {headers: {"X-Quill-Library": "1"}, credentials: "omit",
        cache: "no-store", redirect: "error", signal: control.signal});
      if (control.signal.aborted) return;
      if (response.status === 409) return this.changed();
      if (!response.ok) throw new Error("Audio unavailable");
      const blob = await response.blob();
      if (control.signal.aborted) return;
      this.objectURL = URL.createObjectURL(blob);
      this.loading = null;
      this.playButton(false);
      this.seek(this.pending, track.source, true);
    } catch {
      if (control.signal.aborted) return;
      this.loading = null;
      this.playButton(false);
      this.report("Couldn’t load verified audio. Try again or open Recording files.");
    }
  }

  streamFromDrive(track, debounce) {
    const Context = window.AudioContext || window.webkitAudioContext;
    const failed = status => {
      this.pause();
      if (status === 409) return this.changed();
      if (status === 416) return this.report("This point is beyond the end of the selected track.");
      if (status === 415 && track.canDownload) {
        this.fullOnly.add(track);
        return this.report("This format needs the full track. Press Play to load " + bytes(track) + " from Drive.");
      }
      this.report("Couldn’t stream verified audio. Try again or open Recording files.");
    };
    if (!Context) return failed(415);
    try {
      this.context ??= new Context();
      const url = this.path.replace("/audio/", "/stream/") + "/" + track.source + "/" + track.key;
      const waiting = () => {
        this.playButton(false);
        this.report("Loading " + label(track.source).toLowerCase() + " from Drive…");
      };
      this.stream = new DriveStream(this.context, url, this.pending - track.offset, {
        failed, waiting, time: () => this.render(),
        ready: duration => {
          this.durations.set(track, duration + track.offset);
          this.playButton(true);
          this.report("");
          this.render();
        },
        ended: () => {
          this.streamEnded = true;
          this.pause();
        }
      });
      waiting();
      return this.stream.play(debounce);
    } catch {
      failed(0);
    }
  }

  seek(at, source, play, debounce = false) {
    const track = this.tracks.find(t => t.source === source);
    if (!track) {
      this.positioned = false;
      this.release();
      this.onTime(null, null);
      this.report("This line has no matching audio track.");
      return;
    }
    if (track !== this.track || this.audio.error) this.release();
    this.stopStream();
    this.streamEnded = false;
    this.track = track;
    this.positioned = true;
    this.pending = Math.max(track.offset, at);
    $("track").value = source;
    if (track.key && !this.objectURL) {
      this.render();
      if (this.loading) return;
      if (!play) return this.hint();
      if (track.stream && !this.fullOnly.has(track)) return this.streamFromDrive(track, debounce);
      return this.fromDrive(track);
    }
    this.report("");
    const url = this.objectURL || this.path + "/" + source;
    this.loaded = track;
    if (this.audio.getAttribute("src") !== url || this.audio.error) {
      this.audio.pause();
      this.audio.src = url;
      this.audio.load();
    }
    this.apply();
    this.render();
    if (play && $("audio-message").hidden) {
      const session = this.session;
      this.audio.play().catch(error => {
        if (this.session === session && error.name !== "AbortError") this.report("Press Play to continue from this point.");
      });
    }
  }
}
