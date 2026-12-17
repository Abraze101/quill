"""Synthetic media only. Exercise the real loopback player and both fake Drives."""
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import io
import json
import re
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_library_audio as audio
from test_recent_library import send
from quill_workflow import cloud_drive as api, cloud_review as review
from quill_workflow import library_cloud_audio as remote, library_pcm as pcm, library_stream as stream
from quill_workflow.resumable_drive import HTTPResponse
from quill_workflow.review_server import serve_review


def track(seconds=33, rate=8000, channels=1):
    width = channels * 2
    data = bytes(range(256)) * ((rate * seconds * width + 255) // 256)
    data = data[:rate * seconds * width]
    desc = struct.pack(">d4sIIIII", rate, b"lpcm", 2, width, 1, channels, 16)
    return (b"caff\0\1\0\0desc" + struct.pack(">q", len(desc)) + desc
            + b"data" + struct.pack(">qi", len(data) + 4, 0) + data)


class RangeDrive:
    """Add the private root, checksums and HTTP byte ranges to the two-Drive fixture."""
    def __init__(self, case, payload):
        self.case = case
        self.payload = payload
        self.requests = []
        self.spans = []
        self.alter = lambda response: response
        self.metadata = lambda value: value
        ticket = review.archived(case.state, case.job)
        private = ticket["ref"]
        _, saved, route = review.binding(case.state, case.job)
        key = saved["drive_key"]
        view = stream.live(case.config, saved, route)
        with patch.object(api, "GoogleDriveAuth", case.auth):
            store = api.PrivateDrive(case.state, view, key, lambda: None)
        self.name = store.auth.access_token()
        self.drive = drive = case.drives[self.name]
        raw = case.disk.pop((key, case.job, private["id"]))
        private.update(id="private_review_0001", parent="private_folder_0001")
        case.disk[key, case.job, private["id"]] = raw
        review.save(case.state, ticket)
        drive.add(private["parent"], api.FOLDER, store.root, api.FOLDER_MIME)
        drive.items[private["parent"]]["media"] = dict(appProperties={"quillReviewStore": store.bucket})
        meta = store._metadata(case.job, private)
        drive.add(private["id"], meta["name"], private["parent"], api.MIME, len(raw))
        drive.items[private["id"]]["media"] = dict(appProperties=meta["appProperties"], sha256Checksum=api.digest(raw))
        self.private = private

    @contextmanager
    def connections(self, ids, route):
        def get(method, url, *, headers, body, timeout, max_response=None):
            identity = route(url)
            assert identity in ids and method == "GET" and body is None
            assert headers["Authorization"] == "Bearer " + self.name
            self.requests.append(identity)
            if url.endswith("?alt=media"):
                assert headers["Accept-Encoding"] == "identity"
                assert self.drive.items[identity]["title"] == "system.caf"
                match = re.fullmatch(r"bytes=(\d+)-(\d+)", headers["Range"])
                start, end = map(int, match.groups())
                assert 0 <= start <= end < len(self.payload) and end - start + 1 == max_response
                self.spans.append((start, end + 1))
                data = self.payload[start:end+1]
                return self.alter(HTTPResponse(206, {"content-range": f"bytes {start}-{end}/{len(self.payload)}",
                                                    "Content-Length": str(len(data))}, data))
            response = self.case.request(method, url, headers=headers, body=body, timeout=timeout)
            value = dict(json.loads(response.body), version="10")
            if "quillSha256" in value.get("appProperties", {}):
                value["sha256Checksum"] = value["appProperties"]["quillSha256"]
            return replace(response, body=json.dumps(self.metadata(value)).encode())
        yield get

    @contextmanager
    def active(self):
        with patch.object(api, "GoogleDriveAuth", self.case.auth), patch.object(stream, "read_connections", self.connections):
            yield self


class StreamTests(unittest.TestCase):
    @contextmanager
    def setup_stream(self, company="sales", payload=None):
        self.data = payload or track()
        player = audio.AudioTests()
        original = audio.caf
        with patch.object(audio, "caf", lambda n: self.data if n == 20 else original(n)), player.fixture(company) as case:
            with RangeDrive(case, self.data).active() as drive:
                self.player, self.drive = player, drive
                status, _, body = send(player.server, player.base + "/meeting/" + player.key, headers=player.headers)
                self.assertEqual(status, 200)
                detail = json.loads(body)
                public, = [t for t in detail["tracks"] if t["source"] == "system"]
                self.assertTrue(public["stream"])
                self.assertEqual(set(public), {"stream", "size", "offset", "key", "canDownload", "source"})
                self.url = player.base + "/stream/" + player.key + "/system/" + public["key"]
                self.assertFalse(drive.requests)
                yield case

    def get(self, **headers):
        return send(self.player.server, self.url, headers=dict(self.player.headers, **headers))

    def test_both_accounts_play_only_selected_frames_and_continue_exactly(self):
        for company in ["general", "sales"]:
            with self.subTest(company=company), self.setup_stream(company) as case:
                reads = len(case.reads)
                with patch.object(remote, "_download") as whole:
                    first = 1234 * 8
                    for pos, count in [({"X-Quill-Start": "1234"}, 64000),
                                       ({"X-Quill-Frame": str(first + 64000)}, 160000),
                                       ({"X-Quill-Frame": str(first + 224000)}, 40000 - first)]:
                        status, headers, data = self.get(**pos)
                        self.assertEqual(status, 200)
                        self.assertIn("no-store", headers["Cache-Control"])
                        self.assertEqual(headers["Content-Type"], "audio/wav")
                        for field, expected in (("Frame", first), ("Frames", count), ("Rate", 8000), ("Total", 264000)):
                            self.assertEqual(int(headers["X-Quill-" + field]), expected)
                        offset = 68 + 2 * first
                        self.assertEqual(self.drive.spans[-1], (offset, offset + 2 * count))
                        with wave.open(io.BytesIO(data)) as clip:
                            self.assertEqual(clip.readframes(count), self.data[offset:offset+2*count])
                        first += count
                    whole.assert_not_called()
                self.assertEqual(len(self.drive.spans), 4)
                self.assertEqual(len(case.reads), reads)

    def test_require_matching_handle_session_source_and_position(self):
        with self.setup_stream():
            headers = dict(self.player.headers, **{"X-Quill-Start": "0"})
            self.assertEqual(send(self.player.server, self.url)[0], 403)
            for url in [self.url.replace("/system/", "/mic/"), self.url[:-32] + "0" * 32, self.url + "?file=wrong"]:
                self.assertNotEqual(send(self.player.server, url, headers=headers)[0], 200)
            for invalid in [{}, {"X-Quill-Start": "-1"}, {"X-Quill-Frame": "1.2"},
                            {"X-Quill-Start": "1", "X-Quill-Fill": "short"},
                            {"X-Quill-Frame": "1", "X-Quill-Fill": "unbounded"},
                            {"X-Quill-Start": "1", "X-Quill-Frame": "2"},
                            {"X-Quill-Start": "0", "Range": "bytes=1-"}]:
                self.assertEqual(self.get(**invalid)[0], 400)
            self.assertFalse(self.drive.requests)
            self.assertEqual(self.get(**{"X-Quill-Start": "33000"})[0], 416)
            self.assertEqual(self.player.server.playback_until, 0)

    def test_only_completed_audio_extends_default_window_and_short_refill_is_bounded(self):
        with self.setup_stream():
            self.assertEqual(self.player.server.playback_until, 0)
            self.assertEqual(self.get(**{"X-Quill-Start": "0"})[0], 200)
            self.assertGreater(self.player.server.playback_until, time.monotonic() + 55)
            status, headers, data = self.get(**{"X-Quill-Frame": "64000", "X-Quill-Fill": "short"})
            self.assertEqual((status, headers["X-Quill-Frames"], len(data)), (200, "80000", 160044))
            self.assertEqual(data[44:], self.data[128068:288068])

    def test_review_deadline_respects_explicit_timeout_and_expires_after_playback(self):
        # Advance the playback lease with a simulated successful window, then
        # measure the shutdown callback directly instead of waiting 30 minutes.
        from quill_workflow import library_server
        original = library_server.recent_window
        seen = []

        @contextmanager
        def short_lease(review):
            with original(review) as server:
                server.playback_until = time.monotonic() + .24
                shutdown = review.shutdown
                def checked_shutdown():
                    seen.append(time.monotonic() >= server.playback_until)
                    shutdown()
                review.shutdown = checked_shutdown
                yield server

        with tempfile.TemporaryDirectory() as root, patch.object(library_server, "recent_window", short_lease):
            for grace in [False, True]:
                serve_review(Path(root), open_browser=False, timeout_seconds=.025, recent=True,
                             playback_grace=grace)
        self.assertEqual(seen, [False, True])

    def test_changed_file_private_review_access_or_version_never_releases_a_sample(self):
        with self.setup_stream() as case:
            for ident, change in [(case.sales, {"permissions": []}), (case.sales, {"version": "11"}),
                                  (self.drive.private["id"], {"sha256Checksum": "f"*64}),
                                  (self.drive.private["parent"], {"trashed": True}),
                                  ("system.caf", {"version": "11"}), ("system.caf", {"sha256Checksum": None}),
                                  ("system.caf", {"size": "999999"}), ("system.caf", {"parents": ["moved"]})]:
                self.drive.spans.clear()
                def altered(value):
                    if self.drive.spans and ident in (value["id"], value["name"]):
                        return dict(value, **change)
                    return value
                self.drive.metadata = altered
                status, _, data = self.get(**{"X-Quill-Start": "2"})
                self.assertEqual((status, data), (503, b"{}"), (ident, change))
            self.drive.spans.clear()
            self.drive.metadata = lambda v: dict(v, sha256Checksum="") if v["name"] == "system.caf" else v
            self.assertEqual(self.get(**{"X-Quill-Start": "0"})[0], 503)
            self.assertFalse(self.drive.spans)

    def test_reject_wrong_partial_responses_and_changed_journal(self):
        with self.setup_stream() as case:
            for fn in [lambda r: replace(r, status=200), lambda r: replace(r, status=302),
                       lambda r: replace(r, body=r.body[:-1]), lambda r: replace(r, body=r.body + b"0"),
                       lambda r: replace(r, headers={"Content-Range": "bytes 0-3/4"}),
                       lambda r: replace(r, headers=dict(r.headers, **{"Content-Encoding": "gzip"}))]:
                self.drive.alter = fn
                status, _, data = self.get(**{"X-Quill-Start": "0"})
                self.assertEqual((status, data), (503, b"{}"))
            self.drive.requests.clear()
            (case.result / "drive-archive.json").write_text("{}")
            self.assertNotEqual(self.get(**{"X-Quill-Start": "0"})[0], 200)
            self.assertFalse(self.drive.requests)

    def test_wave_fractional_frame_rate_and_large_caf(self):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as output:
            output.setparams((2, 2, 44100, 0, "NONE", ""))
            output.writeframes(bytes(44100*4*10))
        layout = pcm.parse(buf.getvalue()[:128], len(buf.getvalue()), ".wav")
        self.assertEqual(layout.window(129, None)[:2], (5688, 352800))
        header = track(1, 48000, 2)[:56] + struct.pack(">qi", -1, 0)
        size = 9 * 1024**3 + 68
        layout = pcm.parse(header, size, ".caf")
        self.assertEqual(layout.window(None, layout.total - 1)[1:4], (1, size - 4, 4))
        with self.assertRaises(pcm.Unsupported):
            pcm.parse(header.replace(b"lpcm", b"aac "), size, ".caf")
        with self.assertRaises(pcm.Unsupported):
            pcm.parse(header[:11], size, ".caf")
