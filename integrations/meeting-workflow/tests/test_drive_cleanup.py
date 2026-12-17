"""Recoverable, explicitly confirmed work cleanup. All identities and files are synthetic."""
import copy
import http.client
import json
import re
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit, urlencode

import test_drive_destinations as paired
from quill_workflow import drive_cleanup as cleanup
from quill_workflow.drive_upload import FOLDER_MIME, DOCUMENT_MIME, UploadNeedsReview, UploadRetryable
from quill_workflow.pipeline import WorkflowError, atomic_json
from quill_workflow.local_deletion import job_lock, ProcessingBusy


class CleanupTests(unittest.TestCase):
    # Exercise the same real queue, approvals, dual upload, document and review validators.
    fixture = paired.DestinationTests
    tearDown = fixture.tearDown
    states, enqueue, write, execute = fixture.states, fixture.enqueue, fixture.write, fixture.execute
    auth, move, check, drain = fixture.auth, fixture.move, fixture.check, fixture.drain
    stage, receipt, choose = fixture.stage, fixture.receipt, fixture.choose

    def setUp(self):
        self.trashed, self.mutations = set(), []
        self.interrupt, self.inject = None, None
        self.fixture.setUp(self)
        mock = patch("quill_workflow.drive_cleanup.GoogleDriveAuth", self.auth)
        mock.start()
        self.addCleanup(mock.stop)

    def event(self, step):
        self.mutations.append(step)
        if self.inject:
            self.inject(step)
        if self.interrupt == step:
            self.interrupt = None
            raise OSError("synthetic lost response")

    def transport(self, *args, account_link_id, **kwargs):
        base = self.fixture.transport(self, *args, account_link_id=account_link_id, **kwargs)
        invoke = base.invoke
        def run(tool, arguments):
            result = invoke(tool, arguments)
            if tool == "list_folder":
                result["files"] = [r for r in result["files"] if r["id"] not in self.trashed]
            return result
        def clear_doc(doc, notes, root, *, detach):
            self.assertEqual(account_link_id, "link_work")
            self.assertEqual(self.work.items[doc]["mime_type"], DOCUMENT_MIME)
            self.assertEqual(self.work.items[doc]["parent_ids"], [notes])
            self.assertEqual(self.work.items[notes]["parent_ids"], [self.folder])
            self.assertEqual(root, self.work.ROOT)
            if not detach:
                self.assertNotIn(doc, self.trashed)
                self.trashed.add(doc)
                self.event("doc")
                return {"success": True}
            self.assertIn(doc, self.trashed)
            self.work.items[doc]["parent_ids"] = [root]
            self.event("detach")
            return dict(self.work.items[doc], success=True)
        base.invoke, base.clear_document = run, clear_doc
        return base

    def request(self, method, url, *, headers, body, timeout):
        identity = urlsplit(url).path.split("/")[-1]
        if method == "PATCH":
            self.assertEqual(headers["Authorization"], "Bearer work")
            self.assertEqual(identity, self.folder)
            self.assertEqual(json.loads(body), {"trashed": True})
            self.assertNotIn(identity, self.trashed)
            self.trashed.add(identity)
            self.event("folder")
            return paired.media.response(value={"id": identity, "trashed": True})
        response = self.fixture.request(self, method, url, headers=headers, body=body, timeout=timeout)
        if method == "GET" and identity in self.trashed:
            return paired.media.response(value=dict(json.loads(response.body), trashed=True))
        return response

    def filed(self):
        self.job = self.stage()
        self.choose(self.job, "general")
        self.check(self.job, archive="succeeded", publish="succeeded")
        self.pick = cleanup.selection(self.queue.state, self.job)
        self.assertEqual(self.pick.processing, self.folder)
        self.assertNotEqual(self.pick.personal, self.folder)
        self.personal_snapshot = copy.deepcopy(self.personal.items)
        self.receipts = {p.name: p.read_bytes() for p in self.pick.result.glob("*-receipt.json")}
        self.tasks = [dict(t) for t in self.queue.tasks(self.job)]

    def run_clear(self, pick=None, **kwargs):
        pick = pick or self.pick
        cleanup.clear(self.queue.state, self.runner.config_path, self.job, pick.revision, pick.phase, **kwargs)

    def untouched(self):
        self.assertEqual(self.personal_snapshot, self.personal.items)
        self.assertEqual(self.receipts, {p.name: p.read_bytes() for p in self.pick.result.glob("*-receipt.json")})
        self.assertEqual(self.tasks, [dict(t) for t in self.queue.tasks(self.job)])

    def test_confirmed_personal_filing_clears_work_only_and_cannot_repeat(self):
        self.filed()
        self.assertEqual(self.mutations, [])
        self.run_clear()
        final = cleanup.selection(self.queue.state, self.job)
        self.assertEqual(final.phase, "finished")
        self.assertEqual(self.mutations, ["doc", "detach", "folder"])
        self.assertIn(self.folder, self.trashed)
        self.assertEqual(len(self.trashed), 2)
        self.untouched()
        for stale in (self.pick, final):
            with self.assertRaises(UploadNeedsReview):
                self.run_clear(stale)
        self.assertEqual(len(self.mutations), 3)

    def test_pending_and_work_destinations_never_qualify(self):
        job = self.stage()
        with self.assertRaises(UploadNeedsReview):
            cleanup.selection(self.queue.state, job)
        self.choose(job, "sales")
        with self.assertRaises(UploadNeedsReview):
            cleanup.selection(self.queue.state, job)
        self.assertEqual(self.mutations, [])

    def test_fail_closed_on_missing_damaged_or_replaced_receipts(self):
        self.filed()
        for path in [self.pick.result/"publish-receipt.json", self.pick.result/"processing"/"drive-archive.json",
                     self.pick.result/"drive-publish.json", self.pick.result/"processing_media-receipt.json"]:
            original = path.read_bytes()
            with self.subTest(path=path.name):
                path.write_text("{}")
                with self.assertRaises((WorkflowError, KeyError, TypeError)):
                    self.run_clear()
                self.assertFalse(self.mutations)
            path.write_bytes(original)
        self.untouched()

    def test_incomplete_personal_journal_or_damaged_checkpoint_cannot_authorize_cleanup(self):
        self.filed()
        path = self.pick.result / "drive-publish.json"
        original = path.read_bytes()
        journal = json.loads(original)
        del journal["receipt"]["verified_at"]
        atomic_json(path, journal)
        with self.assertRaises(WorkflowError):
            self.run_clear()
        path.write_bytes(original)
        for invalid in ("{", json.dumps({"revision": "a"*64, "phase": "document_requested"}),
                        json.dumps({"revision": self.pick.revision, "phase": "never"})):
            self.pick.marker.write_text(invalid)
            with self.assertRaises((WorkflowError, TypeError, KeyError)):
                self.run_clear()
        self.assertEqual(self.mutations, [])
        self.untouched()

    def test_missing_work_doc_on_first_request_cannot_be_treated_as_a_lost_response(self):
        self.filed()
        original = cleanup._clear_document
        def hide(pick, tree, transport, journal, checkpoint):
            self.trashed.add(journal["receipt"]["files"][0]["id"])
            return original(pick, tree, transport, journal, checkpoint)
        with patch.object(cleanup, "_clear_document", hide), self.assertRaises(UploadNeedsReview):
            self.run_clear()
        self.assertFalse(self.pick.marker.exists())
        self.assertEqual(self.mutations, [])
        self.untouched()

    def test_changed_personal_copy_after_doc_trash_stops_before_work_folder(self):
        self.filed()
        def change(step):
            if step == "detach":
                self.personal.items[self.pick.personal]["shared"] = True
        self.inject = change
        with self.assertRaises(WorkflowError):
            self.run_clear()
        self.assertEqual(self.mutations, ["doc", "detach"])
        self.assertNotIn(self.folder, self.trashed)
        retry = cleanup.selection(self.queue.state, self.job)
        self.assertEqual(retry.phase, "document_detached")
        with self.assertRaises(WorkflowError):
            self.run_clear(retry)
        self.assertNotIn(self.folder, self.trashed)

    def test_personal_files_and_private_contents_are_both_required(self):
        self.filed()
        items = self.personal.items
        recording = self.receipt(self.job, "archive")["files"][0]["id"]
        doc = self.receipt(self.job, "publish")["files"][0]["id"]
        work_doc = next(i for i in self.work.documents if i != self.work.TEMPLATE)
        for source, changes in [
                (items[recording], {"media": {"md5Checksum": "0"*32}}),
                (items[self.pick.personal], {"parent_ids": [self.personal.ROOT]}),
                (items[self.general], {"shared": True}),
                (self.personal.documents[doc]["tabs"][0], {"style": {}}),
                (self.work.documents[work_doc]["tabs"][0], {"style": {}}),
                (self.work.items[self.folder], {"title": "Different meeting"}),
                (self.work.items[self.processing], {"shared": True}),
                (self.work.items[work_doc], {"permissions": []}),
                (self.accounts["work"], {"profile_id": "unexpected"}),
        ]:
            with self.subTest(field=next(iter(changes))), patch.dict(source, changes):
                with self.assertRaises((WorkflowError, ValueError, KeyError)):
                    self.run_clear()
                self.assertEqual(self.mutations, [])
        self.untouched()

    def test_unrelated_child_and_incomplete_listing_block_cleanup(self):
        self.filed()
        extra = self.work.add("user_added_item_1", "Do not touch", self.folder, FOLDER_MIME)
        with self.assertRaises(UploadNeedsReview):
            self.run_clear()
        del self.work.items[extra]
        for flag in ("next_page_token", "nextPageToken"):
            self.work.list_override = lambda parent, args: {
                "files": [i for i in self.work.items.values() if i["parent_ids"] == [parent]], flag: "more"}
            with self.assertRaises(UploadNeedsReview):
                self.run_clear()
        self.assertEqual(self.mutations, [])
        self.untouched()

    def test_changed_account_or_interrupted_job_never_mutates_drive(self):
        self.filed()
        with self.assertRaises(UploadNeedsReview):
            self.run_clear(cancelled=lambda: True)
        for patch_data in ({"link_id": "link_alternate"}, {"email": "alternate@example.test"},
                           {"meetings_root_id": self.work.ROOT}):
            with patch.dict(self.config["drive_account"], patch_data):
                self.write()
                with self.assertRaises(WorkflowError):
                    self.run_clear()
        self.write()
        with job_lock(self.queue.state, self.job):
            with self.assertRaises(ProcessingBusy):
                self.run_clear()
        with self.assertRaises(UploadNeedsReview):
            cleanup.clear(self.queue.state, self.runner.config_path, self.job, '0'*64, 'ready')
        self.assertEqual(self.mutations, [])
        self.untouched()

    def lost_reply(self, step):
        self.filed()
        self.interrupt = step
        with self.assertRaises(UploadRetryable if step == "folder" else OSError):
            self.run_clear()
        with self.assertRaises(UploadNeedsReview):
            self.run_clear()  # stale confirmation cannot resume partial work
        retry = cleanup.selection(self.queue.state, self.job)
        self.run_clear(retry)
        self.assertEqual(self.mutations, ["doc", "detach", "folder"])
        self.assertEqual(cleanup.selection(self.queue.state, self.job).phase, "finished")
        self.untouched()

    def test_lost_document_response_requires_explicit_reconfirmation(self):
        self.lost_reply("doc")

    def test_lost_parent_change_does_not_move_twice(self):
        self.lost_reply("detach")

    def test_lost_folder_response_does_not_trash_twice(self):
        self.lost_reply("folder")

    def test_added_child_during_document_move_protects_recordings(self):
        self.filed()
        def change(step):
            if step == "detach":
                self.work.add("user_added_item_1", "Retain", self.folder, FOLDER_MIME)
        self.inject = change
        with self.assertRaises(UploadNeedsReview):
            self.run_clear()
        self.assertNotIn(self.folder, self.trashed)
        self.assertEqual(self.mutations, ["doc", "detach"])
        self.untouched()

    def test_no_download_or_permanent_deletion_if_unavailable(self):
        self.filed()
        self.offline = True
        with self.assertRaises(WorkflowError):
            self.run_clear()
        self.assertEqual(self.mutations, [])
        self.untouched()

    def disabled(self, stage):
        self.config[stage]["enabled"] = False
        self.write()
        self.job = self.enqueue()
        self.drain(self.job)
        self.choose(self.job, "general")
        self.pick = cleanup.selection(self.queue.state, self.job)
        self.folder = self.pick.processing
        self.run_clear()

    def test_only_media_enabled_never_requests_a_document_mutation(self):
        self.disabled("publish")
        self.assertEqual(self.mutations, ["folder"])

    def test_only_notes_enabled(self):
        self.disabled("archive")
        self.assertEqual(self.mutations, ["doc", "detach", "folder"])

    def browser(self):
        from quill_workflow.review_server import create_server, _selected_path
        server = create_server(self.queue.state, cleanup_config=self.runner.config_path)
        run = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        run.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.detail_url = _selected_path(server, self.job)
        self.action = server.review_path + "clear-processing"
        self.server = server

    def http(self, target, data=None, *, origin=None):
        client = http.client.HTTPConnection(*self.server.server_address, timeout=2)
        self.addCleanup(client.close)
        if data is None:
            client.request("GET", target)
        else:
            client.request("POST", target, urlencode(data),
                           {"Origin": origin or self.server.review_origin,
                            "Content-Type": "application/x-www-form-urlencoded"})
        response = client.getresponse()
        body = response.read().decode()
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        return response.status, body, response.getheader("Location")

    def token(self, html, name):
        matches = re.findall('name="' + name + '" value="([a-zA-Z0-9_-]{32})"', html)
        self.assertEqual(len(matches), 1, html[-800:])
        return matches[0]

    def confirm(self):
        status, body, _ = self.http(self.detail_url)
        self.assertEqual(status, 200)
        token = self.token(body, "prepare")
        status, page, _ = self.http(self.action, {"prepare": token})
        self.assertEqual(status, 200)
        self.assertIn("separate items in Trash", page)
        self.assertIn("Cancel", page)
        for secret in (self.work.OWNER, self.personal.OWNER, "credentials_file", "link_work",
                       str(self.runner.config_path)):
            self.assertNotIn(secret, body + page)
        return {"confirm": self.token(page, "confirm")}

    def test_local_http_rejects_forged_and_stale_confirmations(self):
        self.filed()
        self.browser()
        status, body, _ = self.http(self.server.review_path)
        self.assertEqual(status, 200)
        self.assertNotIn("Clear Processing copy", body)
        token = self.token(self.http(self.detail_url)[1], "prepare")
        self.assertEqual(self.http(self.action, {"prepare": token}, origin="https://example.test")[0], 403)
        self.assertEqual(self.http(self.action, {"confirm": token})[0], 409)
        self.assertEqual(self.http(self.action, {"prepare": token})[0], 409)
        form = self.confirm()
        self.assertEqual(self.http(self.action, dict(form, job=self.job))[0], 400)
        self.assertEqual(self.http(self.action, [*form.items(), *form.items()])[0], 400)
        with patch("quill_workflow.cleanup_review.time.monotonic", return_value=10**11):
            self.assertEqual(self.http(self.action, form)[0], 409)
        form = self.confirm()
        (self.pick.result/"archive-receipt.json").write_text("{}")
        self.assertEqual(self.http(self.action, form)[0], 409)
        self.assertFalse(self.mutations)

    def test_local_http_confirmation_is_one_shot_and_nonblocking(self):
        self.filed()
        self.browser()
        form = self.confirm()
        self.assertFalse(self.mutations)
        started = threading.Event()
        resume = threading.Event()
        actual = cleanup.clear
        def pause(*args):
            started.set()
            if not resume.wait(4):
                raise RuntimeError("test deadline")
            actual(*args)
        with patch.object(cleanup, "clear", pause):
            status, _, url = self.http(self.action, form)
            self.assertEqual(status, 303)
            self.assertTrue(started.wait(2))
            try:
                self.assertTrue(url.startswith(self.action + "/"))
                self.assertIn("Checking both Drive copies", self.http(url)[1])
                self.assertEqual(self.http(self.server.review_path)[0], 200)
                self.assertEqual(self.http(self.action, form)[0], 409)
                self.assertFalse(self.mutations)
            finally:
                resume.set()
            self.server.cleanup.active.thread.join(5)
        status, _, location = self.http(url)
        self.assertEqual((status, location), (303, self.detail_url))
        body = self.http(self.detail_url)[1]
        self.assertIn("Open Personal meeting folder", body)
        self.assertIn("Processing copy cleared", body)
        self.assertNotIn("Clear Processing copy", body)
        self.assertNotIn(self.folder, body)
        self.assertEqual(self.mutations, ["doc", "detach", "folder"])
        self.untouched()

    def test_cleanup_error_page_does_not_leak_remote_details(self):
        self.filed()
        self.browser()
        with patch.object(cleanup, "clear", side_effect=RuntimeError("private " + self.work.OWNER)):
            _, _, url = self.http(self.action, self.confirm())
            self.server.cleanup.active.thread.join(2)
        status, body, _ = self.http(url)
        self.assertEqual(status, 409)
        self.assertNotIn(self.work.OWNER, body)
        self.assertIn("Cleanup not confirmed", body)
        self.assertFalse(self.mutations)
