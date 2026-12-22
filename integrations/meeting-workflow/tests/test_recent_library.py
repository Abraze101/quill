"""Run through synthetic jobs and local HTTP servers. No external services."""
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import workflow
import test_cloud_retention as cloud
import test_drive_destinations as destinations
import test_review_workflow as fixtures
import test_commitments as commitments
from quill_workflow import library_collections as collections, library_drive as drive
from quill_workflow.library_server import recent_window
from quill_workflow.pipeline import atomic_json
from quill_workflow.recent_library import Catalog, reading, row, selection
from quill_workflow.review_library import meeting_detail, meeting_index
from quill_workflow.review_server import create_server, serve_review
from quill_workflow.routing import RoutingReviews
from quill_workflow.speaker_corrections import SpeakerCorrections


def send(server, path, *, method="GET", body=None, headers=None):
    with closing(HTTPConnection(*server.server_address, timeout=4)) as conn:
        conn.request(method, path, body, headers or {})
        response = conn.getresponse()
        return response.status, response.headers, response.read()


class RecentTests(unittest.TestCase):
    def test_decided_partial_keeps_warning_without_reopening_folder_or_attention(self):
        entry = {"selection": "a" * 24, "status": "Processing"}
        for status in ("approved", "skipped"):
            result = row(entry, {"choosing": True}, {"status": status, "untranscribed_source": "system"}, False)
            self.assertFalse(result["attention"] or result["needs"])
            self.assertTrue(result["warning"] and result["active"])
        entry.update(status="Choose a folder", attention=True, sharing_status="ready")
        result = row(entry, {}, {"status": "pending"}, False)
        self.assertTrue(result["needs"] and result["attention"])

    def cloud(self, company):
        case = cloud.CloudTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        case.prepare(company)
        case.finish()
        case.reads.clear()
        review = create_server(case.state, cleanup_config=case.path,
                               action_summaries=lambda: workflow.review_action_summaries(case.path, case.state))
        self.addCleanup(review.server_close)
        return case, Catalog(review, case.config)

    def test_personal_and_processing_folder_both_resolve_to_one_meeting(self):
        case, catalog = self.cloud("general")
        item, = catalog.entries()
        self.assertFalse(item["local"])
        self.assertTrue(item["cloud"] and item["filed"] and item["processingCopy"])
        self.assertEqual(item["account"], "primary")
        self.assertEqual(set(key for key, _ in catalog.matches), {"primary", "secondary"})
        self.assertTrue(all(keys == {item["id"]} for keys in catalog.matches.values()))
        self.assertEqual(case.reads, [])
        self.assertNotIn("agenda", json.dumps(item))
        self.assertNotIn(str(case.root), json.dumps(item))
        self.assertNotIn("meeting_folder_id", json.dumps(item))
        value = catalog.detail(item["id"])
        self.assertIn("Jamie, can you", value["turns"][1]["text"])
        self.assertEqual(case.reads, [("primary", case.job)])
        self.assertEqual({track["source"] for track in value["tracks"]}, {"mic", "system"})
        self.assertTrue(all(set(t) == {"source", "offset", "key", "size"} for t in value["tracks"]))
        self.assertNotIn("reserved_home", json.dumps(value))
        self.assertNotIn("coaching_source", str(value))
        case.assert_saved()

    def test_work_move_and_corrected_cloud_speaker_never_create_an_extra_row(self):
        case, catalog = self.cloud("sales")
        item, = catalog.entries()
        self.assertEqual(item["account"], "secondary")
        self.assertTrue(item["filed"])
        self.assertFalse(item["processingCopy"])
        self.assertEqual(len(catalog.matches), 1)
        self.assertEqual(case.reads, [])
        store = SpeakerCorrections(case.state, case.path)
        old = store.options(case.job)
        store.decision("speaker_save", case.job, old["revision"], "system_speaker_1", "Jamie Taylor")
        value = catalog.detail(item["id"])
        self.assertIn("Jamie Taylor", value["turns"][2]["speaker"])
        self.assertFalse((case.result / "speakers").exists())
        case.unavailable = True
        self.assertEqual(catalog.detail(item["id"]), {"unavailable": True})
        self.assertNotIn("reading", meeting_detail(case.state, case.job))
        case.assert_saved()

    def test_source_evidence_and_corrections_do_not_promote_suggestions(self):
        fixture = commitments.CommitmentTests()
        fixture.setUp()
        fixture.bind()
        renamed = commitments.corrected(fixture.notes, fixture.data, "Jaime Smith")
        result = reading(fixture.data, renamed, None, {}, None)
        commitment, = result["actions"]
        self.assertEqual(commitment["kind"], "commitment")
        self.assertEqual(commitment["owner"], "Jaime Smith")
        self.assertEqual(commitment["start_ms"], result["turns"][commitment["statement_index"]]["start"])
        old = reading(fixture.data, {"actions": [{"text": "Call back"}],
                                     "next_steps": [{"text": "Perhaps a pilot"}]}, None, {}, None)
        self.assertEqual([a["kind"] for a in old["actions"]], ["recorded", "suggestion"])
        self.assertNotIn("statement_index", old["actions"][0])
        self.assertIsNone(old["actions"][0]["due"])

    def test_migrated_folder_supersedes_original_without_matching_titles(self):
        fixture = destinations.DestinationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        job, original, _ = fixture.legacy_archive()
        with create_server(fixture.queue.state, cleanup_config=fixture.runner.config_path) as server:
            catalog = Catalog(server, fixture.config)
            self.assertNotIn(("primary", original), catalog.matches)
            self.assertEqual(catalog.matches[("secondary", "work_meeting_123")], {selection(job)})
            self.assertTrue(catalog.items[job]["filed"])
            self.assertNotIn(original, json.dumps(catalog.entries()))


class WindowTests(unittest.TestCase):
    def setUp(self):
        self.case = f = fixtures.ReviewWorkflowTests()
        f.setUp()
        self.addCleanup(f.tearDown)
        self.key = selection(f.job)
        self.saved = []
        self.review = create_server(f.queue.state, cleanup_config=f.config_path,
                                    on_decision=self.saved.append,
                                    action_summaries=lambda: workflow.review_action_summaries(f.config_path, f.queue.state))
        self.addCleanup(self.review.server_close)
        self.headers = {"X-Quill-Library": "1"}

    @contextmanager
    def window(self):
        thread = threading.Thread(target=self.review.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            with recent_window(self.review) as server:
                self.window_url = server.prefix
                self.api = server.prefix + "api/"
                self.end = self.api + drive.revision(self.case.config) + "/"
                yield server
        finally:
            self.review.shutdown()
            thread.join(2)

    def index(self, server):
        status, headers, data = send(server, self.api + "index", headers=self.headers)
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertNotIn(str(self.case.root), data.decode())
        return json.loads(data)

    def test_review_launch_helpers_and_untrusted_origins(self):
        with self.window() as server:
            status, headers, _ = send(self.review, self.review.review_path)
            self.assertEqual((status, headers["Location"]), (302, server.url))
            center = self.review.review_path + "?view=all"
            markup = send(self.review, center)[2].decode()
            self.assertIn("All meetings", markup)
            self.assertIn(f'href="{center}" class="refresh">Refresh status', markup)
            self.assertIn(f'href="{self.review.review_path}" class="nav-link">Back to Library', markup)
            selected = send(self.review, self.review.review_path + "?meeting=" + self.key)[2].decode()
            self.assertIn(f'href="{center}" class="back">Meetings', selected)
            for asset in ("", "library.js", "reader.js", "ui.js", "player.js", "search.js", "library.css"):
                status, headers, body = send(server, server.prefix + asset)
                self.assertEqual(status, 200)
                self.assertNotIn("unsafe-inline", headers["Content-Security-Policy"])
                self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
                self.assertNotIn(str(self.case.root), body.decode())
            for bad in ({}, {"Host": "example.org"}, {"Origin": "https://example.org"},
                        {"Sec-Fetch-Site": "cross-site"}):
                headers = dict(self.headers, **bad) if bad else {}
                self.assertEqual(send(server, self.api + "index", headers=headers)[0], 403)
            self.assertEqual(send(server, "/api/index", headers=self.headers)[0], 403)
            self.assertEqual(send(server, self.api + "../workflow.json", headers=self.headers)[0], 404)
            self.assertEqual(send(server, self.api + "index", method="POST", body="{}",
                                  headers=self.headers)[0], 403)
            self.assertEqual(send(server, self.end + "meeting/" + self.key,
                                  headers=self.headers)[0], 200)
            self.assertNotIn("reading", meeting_detail(self.case.queue.state, self.case.job))
            self.assertNotIn("choosing", meeting_index(self.case.queue.state)[self.case.job])
        self.assertFalse(getattr(self.review, "library_url", None))

    def test_in_progress_and_needs_folder_are_independent(self):
        with self.case.queue.db as db:
            db.execute("UPDATE tasks SET status='pending' WHERE stage='route'")
        with self.window() as server:
            item, = self.index(server)["entries"]
            self.assertTrue(item["active"])
            self.assertTrue(item["needs"])
            self.assertFalse(item["attention"])
            self.assertTrue(item["local"])
            self.assertNotIn("folder_id", item)
            self.assertIn(b"Choose folder", send(self.review, self.review.review_path + "?meeting=" + item["id"])[2])

    def test_damaged_collection_does_not_hide_meetings_or_accept_edits(self):
        path = self.case.queue.state / "library-collections-v1.json"
        path.write_bytes(b"unreadable")
        path.chmod(0o600)
        with self.window() as server:
            index = self.index(server)
            self.assertTrue(index["collections"]["unavailable"])
            self.assertEqual(index["entries"][0]["id"], self.key)
            self.assertEqual(send(server, self.end + "meeting/" + self.key, headers=self.headers)[0], 200)
            headers = dict(self.headers, Origin=server.origin, **{"Content-Type": "application/json"})
            code, _, _ = send(server, self.end + "collections", method="POST", headers=headers,
                              body=json.dumps(dict(op="new", name="Fresh", revision="initial")))
            self.assertNotEqual(code, 200)
        self.assertEqual(path.read_bytes(), b"unreadable")

    def test_live_transcription_before_the_index_has_a_row(self):
        catalog = Catalog(self.review, self.case.config)
        with patch.object(catalog, "entries", return_value=[dict(id="b" * 24, active=True)]):
            self.assertEqual(catalog.detail("b" * 24), {"pending": True})
            with self.assertRaises(KeyError):
                catalog.detail("c" * 24)

    def test_local_folder_controls_are_separate_from_meetings_and_pending_transcription(self):
        catalog = Catalog(self.review, self.case.config)
        options = self.review.action_summaries()
        folder, live = ["local-" + letter * 24 for letter in ("a", "b")]
        options["deletion"].extend(dict(job=k, available=True, title="Same title") for k in (folder, live))
        options["cancellation"].append(dict(job=live, state="available", phase="transcription"))
        with patch.object(self.review, "action_summaries", return_value=options):
            entries = {m["id"]: m for m in catalog.entries()}
            item = entries[selection(folder)]
            self.assertTrue(item["folderOnly"])
            self.assertFalse(item["local"] or item["active"] or item["needs"] or item["filed"])
            self.assertNotIn(selection(folder), catalog.local)
            self.assertNotIn("folderOnly", entries[self.key])
            self.assertNotIn("folderOnly", entries[selection(live)])
            self.assertEqual(catalog.detail(selection(live)), {"pending": True})
            with self.assertRaises(KeyError):
                catalog.detail(selection(folder))

    def test_unverified_local_folder_opens_explanation_but_never_offers_deletion(self):
        options = self.review.action_summaries()
        job = "local-" + "f" * 24
        item = dict(job=job, available=True, title="Local example")
        options["deletion"].append(item)
        checked = [dict(item, available=False, detail="Sensitive internal path")]
        with self.window(), patch.object(self.review, "action_summaries", return_value=options), \
                patch.object(self.review, "deletion_options", side_effect=lambda key: checked), \
                patch.object(self.review, "on_delete") as remove:
            path = self.review.review_path + "?meeting=" + selection(job) + "&tab=recording"
            status, _, body = send(self.review, path)
            self.assertEqual(status, 200)
            self.assertIn(b"<h1>Local example</h1>", body)
            self.assertIn(b"verify this folder for removal", body)
            self.assertNotIn(b'aria-label="Meeting content"', body)
            self.assertNotIn(b"Sensitive internal path", body)
            self.assertNotIn(b'delete_prepare', body)
            checked[0] = dict(item, revision="fresh")
            active = send(self.review, path)[2]
            self.assertIn(b'<h1>Local example</h1>', active)
            self.assertIn(b'value="delete_prepare"', active)
            self.assertNotIn(b'value="delete_confirm"', active)
            checked.clear()
            self.assertNotIn(b"<h1>Local example</h1>", send(self.review, path)[2])
            remove.assert_not_called()

    def test_review_keeps_local_title_when_selected_notes_have_no_title(self):
        with self.window(), patch("quill_workflow.review_server.meeting_index",
                                  return_value={self.case.job: {"title": "Pilot review"}}), \
                patch("quill_workflow.review_server.meeting_detail", return_value={"title": None}):
            path = self.review.review_path + "?meeting=" + self.key + "&tab=speakers"
            status, _, html = send(self.review, path)
            self.assertEqual(status, 200)
            self.assertIn(b"<h1>Pilot review</h1>", html)

    def test_missing_library_assets_leave_original_review_usable(self):
        opened = []
        with patch("quill_workflow.library_server._DIRECTORY", self.case.root / "absent"), \
                patch("quill_workflow.review_server.create_server", return_value=self.review), \
                patch.object(self.review, "serve_forever") as serve:
            serve.side_effect = lambda **kwargs: opened.append(getattr(self.review, "library_url", None))
            serve_review(self.case.queue.state, open_browser=False, recent=True, on_ready=opened.append)
        self.assertEqual(opened, [self.review.review_url, None])

    def test_slow_folder_request_cannot_block_a_regular_review_or_repeat_decision(self):
        f = self.case
        with closing(RoutingReviews(f.queue.state)) as reviews:
            pending = reviews.propose(f.job, b'{"segments":[{"text":"synthetic"}]}',
                                      f.config["route"]["companies"], {"schema_version": 1, "company_id": None,
                                      "confidence": "low", "reason": "Synthetic", "evidence": [], "ambiguous": True})
        started, release = threading.Event(), threading.Event()
        def slow(*args):
            started.set()
            release.wait(8)
            return {"levels": [[]]}
        with self.window() as server, patch.object(drive, "branch", slow):
            worker = threading.Thread(target=send, args=(server, self.end + "folders/primary"),
                                      kwargs={"headers": self.headers}, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertTrue(self.index(server)["entries"][0]["needs"])
                address = self.review.review_path + "?meeting=" + self.key
                self.assertIn(b'company_id', send(self.review, address)[2])
                form = urlencode({"job": f.job, "action": "approve", "company_id": "one", "revision": pending["revision"]})
                args = dict(method="POST", body=form, headers={"Origin": self.review.review_origin,
                            "Content-Type": "application/x-www-form-urlencoded"})
                self.assertEqual(send(self.review, self.review.review_path + "decision", **args)[0], 303)
                self.assertTrue(worker.is_alive())
                self.assertEqual(len(self.saved), 1)
                self.assertEqual(self.saved[0]["approved_route"]["company_id"], "one")
                self.assertFalse(self.index(server)["entries"][0]["needs"])
            finally:
                release.set()
                worker.join(4)

    def test_local_collections_are_private_revision_checked_and_separate_from_capture(self):
        f = self.case
        before = f.queue.tasks(f.job)
        original = Path(f.config["recordings_root"]) / "test"
        files = {p.name: p.read_bytes() for p in original.iterdir()}
        with self.window() as server:
            data = self.index(server)["collections"]
            def submit(change, status=200, origin=None):
                headers = dict(self.headers, Origin=origin or server.origin)
                headers["Content-Type"] = "application/json"
                code, _, raw = send(server, self.end + "collections", method="POST", body=json.dumps(change), headers=headers)
                self.assertEqual(code, status)
                return json.loads(raw)
            first = dict(op="new", name="Internal", target=None, revision=data["revision"])
            submit(first, 403, "https://example.org")
            data = submit(first)
            submit(first, 409)
            parent = data["folders"][0]["id"]
            data = submit(dict(op="new", name="Pilot", target=parent, revision=data["revision"]))
            child = data["folders"][1]["id"]
            submit(dict(op="remove", target=parent, revision=data["revision"]), 400)
            submit(dict(op="assign", target=child, meetings=["0" * 24], revision=data["revision"]), 400)
            data = submit(dict(op="assign", target=child, meetings=[self.key], revision=data["revision"]))
            self.assertEqual(data["assignments"], {self.key: child})
            self.assertEqual(collections.read(f.queue.state), data)
            self.assertEqual({p.name: p.read_bytes() for p in original.iterdir()}, files)
            self.assertEqual(f.queue.tasks(f.job), before)
            self.assertEqual(self.saved, [])

    def test_account_change_expires_old_selection_and_inflight_reads(self):
        with self.window() as server:
            self.index(server)
            def changed(*args):
                atomic_json(self.case.config_path, dict(self.case.config, other_setting="changed"))
                return {"stale": "old title"}
            with patch.object(Catalog, "detail", changed):
                status, _, body = send(server, self.end + "meeting/" + self.key, headers=self.headers)
                self.assertEqual(status, 409)
                self.assertNotIn(b"old title", body)
            self.assertEqual(send(server, self.end + "meeting/" + self.key, headers=self.headers)[0], 409)
