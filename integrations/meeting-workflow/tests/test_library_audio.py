"""Only generated audio and fake Drive accounts. Never open a user's recordings."""
from contextlib import contextmanager
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_cloud_retention as cloud
from test_recent_library import send
from quill_workflow import library_audio as audio, library_cloud_audio as remote, library_drive as drive
from quill_workflow.library_server import recent_window
from quill_workflow.review_server import create_server
from quill_workflow.recent_library import Catalog, selection
from quill_workflow.pipeline import atomic_json


def caf(sample):
    data = struct.pack("<h", sample) * 8000
    desc = struct.pack(">d4sIIIII", 8000, b"lpcm", 2, 2, 1, 1, 16)
    return (b"caff\0\1\0\0desc" + struct.pack(">q", len(desc)) + desc
            + b"data" + struct.pack(">qi", len(data) + 4, 0) + data)


class Response(io.BytesIO):
    status = 200
    headers = {}


class AudioTests(unittest.TestCase):
    @contextmanager
    def fixture(self, company="sales", *, archived=True):
        case = cloud.CloudTests()
        case.setUp()
        try:
            case.config["recordings_root"] = str(case.session.resolve().parent)
            case.write()
            for name, sample in (("mic", 10), ("system", 20)):
                (case.session / (name + ".caf")).write_bytes(caf(sample))
            path = case.session / "meta.json"
            atomic_json(path, dict(json.loads(path.read_bytes()), start_offset_ms={"mic": 0, "system": 250}))
            case.prepare(company)
            if archived:
                case.finish()
            case.reads.clear()
            with create_server(case.state, cleanup_config=case.path) as review, recent_window(review) as server:
                self.server = server
                self.catalog = Catalog(review, case.config)
                self.key = selection(case.job)
                self.base = server.prefix + "api/" + drive.revision(case.config)
                self.headers = {"X-Quill-Library": "1"}
                self.local = self.base + "/audio/" + self.key + "/"
                self.remote = self.base + "/play/" + self.key + "/"
                yield case
            if archived:
                self.assertEqual(case.tasks, [dict(t) for t in case.queue.tasks(case.job)])
                self.assertEqual(case.receipts, {f.name: f.read_bytes() for f in case.result.glob("*-receipt.json")})
                self.assertFalse(case.session.exists())
                self.assertFalse((case.state / "recordings" / case.job).exists())
                recovery, = case.trash_can.iterdir()
                self.assertEqual((recovery / "Original/mic.caf").read_bytes(), caf(10))
        finally:
            case.tearDown()
            case.doCleanups()

    def url(self, source):
        result = self.catalog.detail(self.key)
        track, = [track for track in result["tracks"] if track["source"] == source]
        self.assertEqual(track["offset"], 250 if source == "system" else 0)
        self.assertEqual(track["size"], len(caf(0)))
        return self.remote + source + "/" + track["key"]

    def test_local_caf_ranges_include_a_valid_pcm_header_and_exact_samples(self):
        with self.fixture(archived=False) as case:
            self.assertEqual(len(self.catalog.detail(self.key)["tracks"]), 2)
            url = self.local + "system"
            status, headers, data = send(self.server, url)
            self.assertEqual((status, headers["Content-Type"], len(data)), (200, "audio/wav", 16044))
            with wave.open(io.BytesIO(data)) as stream:
                self.assertEqual((stream.getframerate(), stream.readframes(1)), (8000, b"\x14\0"))
            for span, part in (("0-43", data[:44]), ("42-48", data[42:49]), ("-7", data[-7:]), ("48-", data[48:])):
                status, headers, contents = send(self.server, url, headers={"Range": "bytes=" + span})
                self.assertEqual((status, contents), (206, part))
            for span in ("0-1,3-4", "90000-", "-", "-0", "3-1", "2-" + "0" * 40):
                self.assertEqual(send(self.server, url, headers={"Range": "bytes=" + span})[0], 416)
            self.assertEqual(send(self.server, url, method="HEAD")[2], b"")
            self.assertEqual(case.reads, [])

    def test_changed_local_files_hard_links_and_symlinks_fail_closed(self):
        with self.fixture(archived=False) as case:
            path = case.session / "mic.caf"
            other = case.root / "other.caf"
            path.write_bytes(caf(30))
            self.assertNotEqual(send(self.server, self.local + "mic")[0], 200)
            path.write_bytes(caf(10))
            os.link(path, other)
            self.assertNotEqual(send(self.server, self.local + "mic")[0], 200)
            path.unlink()
            path.symlink_to(other)
            self.assertNotEqual(send(self.server, self.local + "mic")[0], 200)
            self.assertEqual(send(self.server, self.local + "system")[0], 200)
            (case.session / "meta.json").write_bytes(b"{}")
            self.assertNotEqual(send(self.server, self.local + "system")[0], 200)

    def test_personal_and_work_play_from_final_account_only_after_click(self):
        for company, account in [("sales", "work"), ("general", "home")]:
            with self.subTest(company=company), self.fixture(company) as case:
                with patch.object(remote, "build_opener") as opener:
                    url = self.url("system")
                    opener.assert_not_called()
                    self.assertEqual(len(case.reads), 1)
                    self.assertEqual(send(self.server, url)[0], 403)
                    self.assertEqual(send(self.server, url, method="HEAD", headers=self.headers)[0], 405)
                    self.assertEqual(send(self.server, url, headers=dict(self.headers, Range="bytes=0-"))[0], 400)
                    for wrong in (url.replace("/system/", "/mic/"), url[:-32] + "0" * 32, self.local + "system"):
                        self.assertNotEqual(send(self.server, wrong, headers=self.headers)[0], 200)
                    opener.assert_not_called()
                    opener.return_value.open.return_value = Response(caf(20))
                    status, headers, data = send(self.server, url, headers=self.headers)
                    self.assertEqual((status, len(data)), (200, 16044))
                    self.assertEqual(data[44:48], b"\x14\0\x14\0")
                    self.assertIn("no-store", headers["Cache-Control"])
                    req = opener.return_value.open.call_args.args[0]
                    self.assertEqual(req.get_method(), "GET")
                    self.assertEqual(req.headers["Authorization"], "Bearer " + account)
                    self.assertTrue(req.full_url.startswith(remote.API + "/reserved_" + account))
                    self.assertTrue(req.full_url.endswith("?alt=media"))
                    self.assertIsInstance(opener.call_args.args[1], remote._NoRedirect)

    def test_changed_viewers_during_download_discard_all_bytes(self):
        with self.fixture() as case:
            url = self.url("mic")

            def changed(*args):
                case.work.items[case.sales]["permissions"].pop()
                return Response(caf(10))

            with patch.object(remote, "_download", changed):
                status, _, body = send(self.server, url, headers=self.headers)
                self.assertEqual(status, 503)
                self.assertEqual(body, b"{}")
            with patch.object(remote, "_download") as request:
                self.assertEqual(send(self.server, url, headers=self.headers)[0], 503)
                request.assert_not_called()

    def test_reject_bad_length_hash_and_redirect_without_falling_back(self):
        with self.fixture():
            url = self.url("system")
            redirect = Response(caf(20))
            redirect.status = 302
            for response in [Response(caf(10)), Response(caf(20)[:-1]), Response(caf(20) + b"?"), redirect]:
                with patch.object(remote, "_download", return_value=response) as request:
                    status, _, body = send(self.server, url, headers=self.headers)
                    self.assertEqual((status, body), (503, b"{}"))
                    self.assertTrue(response.closed)
                    request.assert_called_once()

    def test_oversize_track_has_no_inline_channel(self):
        with self.fixture() as case, patch.object(remote, "MAX_BYTES", 50):
            details = self.catalog.detail(self.key)
            self.assertTrue(details["turns"])
            self.assertEqual(details["tracks"], [])
            self.assertEqual(len(case.reads), 1)

    def test_removed_private_review_cannot_be_replaced_by_a_local_or_processing_copy(self):
        with self.fixture("general") as case:
            url = self.url("system")
            case.unavailable = True
            with patch.object(remote, "_download") as transfer:
                self.assertEqual(send(self.server, url, headers=self.headers)[0], 503)
                transfer.assert_not_called()

    def test_no_lookup_if_an_archive_journal_no_longer_matches_its_receipt(self):
        with self.fixture() as case:
            url = self.url("mic")
            path = case.result / "drive-archive.json"
            contents = json.loads(path.read_bytes())
            contents["receipt"]["files"][0]["sha256"] = "f" * 64
            atomic_json(path, contents)
            with patch.object(remote, "_download") as transfer:
                self.assertNotEqual(send(self.server, url, headers=self.headers)[0], 200)
                self.assertEqual(self.catalog.detail(self.key)["tracks"], [])
                transfer.assert_not_called()

    @unittest.skipUnless(Path("/usr/bin/afconvert").exists(), "macOS codec")
    def test_aac_is_remuxed_without_leaving_a_named_file(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "generated.wav"
            dest = source.with_suffix(".caf")
            with wave.open(str(source), "wb") as writer:
                writer.setparams((1, 2, 44100, 0, "NONE", ""))
                writer.writeframes(bytes(88200))
            subprocess.run(["/usr/bin/afconvert", "-f", "caff", "-d", "aac", str(source), str(dest)], check=True)
            with tempfile.TemporaryFile() as file:
                file.write(dest.read_bytes())
                file.seek(0)
                with audio._playback(file, ".caf") as (stream, mime, prefix, offset, size):
                    self.assertEqual((mime, prefix, offset), ("audio/mp4", b"", 0))
                    self.assertGreater(size, 100)
                    self.assertEqual(stream.read(12)[4:8], b"ftyp")
                    self.assertEqual(os.fstat(stream.fileno()).st_nlink, 0)
