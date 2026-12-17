"""An interactive cloud open uses only fresh, verified data. No network or credentials."""
from contextlib import nullcontext
from http.client import RemoteDisconnected
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import test_resumable_drive as media
from quill_workflow import cloud_drive as api, drive_files, review_reads as reads
from quill_workflow.drive_upload import UploadNeedsReview, UploadRetryable
from quill_workflow.google_drive_auth import DRIVE_SCOPE, FILE_SCOPE
from quill_workflow.pipeline import NeedsConfiguration
from quill_workflow.resumable_drive import API, HTTPResponse


class ReviewReadTests(unittest.TestCase):
    def setUp(self):
        self.job, self.raw = "b" * 24, b"synthetic review"
        self.ref = dict(id=media.FILE_ID, parent=media.PARENT, sha256=api.digest(self.raw), size=len(self.raw))
        self.auth = Mock()
        self.auth.access_token.return_value = "test"
        self.guard = Mock()
        self.sockets, self.events = [], []
        self.status, self.on_media, self.drop = 200, lambda: None, None
        self.fresh = Mock(side_effect=self.fresh_request)
        for module, key, value in ((api, "GoogleDriveAuth", Mock(return_value=self.auth)),
                                   (drive_files, "_http_request", self.fresh),
                                   (api, "_http_request", self.fresh),
                                   (reads, "HTTPSConnection", self.connect)):
            p = patch.object(module, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.check_closed)
        self.configure("primary", DRIVE_SCOPE)

    def configure(self, key, scope):
        account = dict(meetings_root_id="root_123456789", email=media.OWNER, profile_id="owner")
        view = dict(drive_account=account, archive=dict(large_files=dict(credentials_file="/synthetic")))
        self.auth.preflight.return_value = dict(email=media.OWNER, scopes=[scope])
        self.store = api.PrivateDrive(Path("/synthetic"), view, key, self.guard)
        root = self.store.root
        self.items = {
            root: media.private(root, api.FOLDER_MIME),
            media.PARENT: dict(media.private(media.PARENT, api.FOLDER_MIME), name=api.FOLDER,
                               parents=[root], appProperties={"quillReviewStore": self.store.bucket}),
            media.FILE_ID: dict(media.private(media.FILE_ID, api.MIME), **self.store._metadata(self.job, self.ref),
                                size=str(len(self.raw))),
        }

    def check_closed(self):
        for conn in self.sockets:
            conn.close.assert_called_once()

    def reply(self, method, url, headers):
        self.assertEqual(method, "GET")
        self.assertEqual(headers, {"Authorization": "Bearer test"})
        path = urlsplit(url)
        item = path.path.split("/")[-1]
        if path.query == "alt=media":
            self.assertEqual(item, media.FILE_ID)
            self.events.append("download")
            self.on_media()
            return self.raw
        self.events.append(item)
        return json.dumps(self.items[item]).encode()

    def fresh_request(self, method, url, *, headers, body, **kwargs):
        self.assertIsNone(body)
        return HTTPResponse(200, {}, self.reply(method, url, headers))

    def connect(self, host, port, *, timeout, context):
        self.assertEqual((host, port), ("www.googleapis.com", None))
        self.assertTrue(context.check_hostname)
        conn = Mock(sock=None)
        def request(method, url, headers):
            self.assertFalse(urlsplit(url).netloc)
            if self.drop and self.drop(url):
                raise RemoteDisconnected()
            body = self.reply(method, url, headers)
            conn.getresponse.return_value = nullcontext(SimpleNamespace(
                status=self.status, headers={"Location": "https://other.invalid/"}, read=lambda limit: body[:limit]))
        conn.request.side_effect = request
        self.sockets.append(conn)
        return conn

    def read(self):
        return self.store.read(self.job, self.ref, interactive=True)

    def test_both_accounts_reopen_without_reusing_content_or_permissions(self):
        for key, scope in (("primary", DRIVE_SCOPE), ("secondary", FILE_SCOPE)):
            self.configure(key, scope)
            for _ in range(2):
                self.events.clear()
                self.assertEqual(self.read(), self.raw)
                self.assertCountEqual(self.events[:3], self.items)
                self.assertEqual(self.events[3], "download")
                self.assertCountEqual(self.events[4:], self.items)
                self.assertEqual(sorted(c.request.call_count for c in self.sockets[-3:]), [2, 2, 3])
                self.check_closed()
        self.assertEqual(len(self.sockets), 12)
        self.fresh.assert_not_called()

    def test_changed_access_before_or_after_download_prevents_open(self):
        for item in self.items.values():
            item["shared"] = True
            with self.assertRaises(UploadNeedsReview):
                self.read()
            item["shared"] = False
        self.assertNotIn("download", self.events)
        self.on_media = lambda: self.items[media.PARENT].update(parents=["unexpected_parent"])
        with self.assertRaises(UploadNeedsReview):
            self.read()
        self.assertEqual(self.events.count("download"), 1)
        self.fresh.assert_not_called()

    def test_no_fallback_for_bad_digest_redirect_or_denied_access(self):
        self.raw = b"x" * len(self.raw)
        with self.assertRaises(UploadNeedsReview):
            self.read()
        for self.status, error in ((302, UploadNeedsReview), (403, NeedsConfiguration), (500, UploadRetryable)):
            with self.assertRaises(error):
                self.read()
        self.assertEqual(self.events.count("download"), 1)
        self.fresh.assert_not_called()

    def test_changed_connection_or_cancelled_request_sends_no_authenticated_request(self):
        self.auth.preflight.return_value.update(email="different@example.test")
        with self.assertRaises(NeedsConfiguration):
            self.read()
        self.guard.side_effect = UploadNeedsReview("cancelled")
        with self.assertRaises(UploadNeedsReview):
            self.read()
        self.auth.access_token.assert_not_called()
        self.assertEqual(self.events, [])
        self.fresh.assert_not_called()

    def test_dropped_reused_socket_restarts_checks_only_once(self):
        self.drop = lambda url: url.endswith("?alt=media")
        self.assertEqual(self.read(), self.raw)
        self.assertEqual(self.fresh.call_count, 7)
        self.assertEqual(self.events.count("download"), 1)
        self.assertEqual(self.events.count(media.PARENT), 3)
        self.fresh.side_effect = RemoteDisconnected()
        with self.assertRaises(UploadRetryable):
            self.read()
        self.assertEqual(len(self.sockets), 6)
        self.assertEqual(self.events.count("download"), 1)

    def test_initial_disconnect_does_not_start_another_round(self):
        self.drop = lambda url: True
        with self.assertRaises(UploadRetryable):
            self.read()
        self.fresh.assert_not_called()

    def test_single_download_scope_size_limit_and_lifetime(self):
        url = API + "/" + media.FILE_ID + "?alt=media"
        headers = {"Authorization": "Bearer test"}
        with reads.review_reads(self.store.root, media.PARENT, media.FILE_ID) as get:
            for method, target, body in (("POST", url, None), ("GET", url, b"payload"),
                                         ("GET", url.replace(media.FILE_ID, media.PARENT), None),
                                         ("GET", url.replace("www.googleapis.com", "other.invalid"), None)):
                with self.assertRaises(UploadNeedsReview):
                    get(method, target, headers=headers, body=body, timeout=10)
            self.assertEqual(self.events, [])
            with self.assertRaises(UploadRetryable):
                get("GET", url, headers=headers, body=None, timeout=10, max_response=3)
        with self.assertRaises(UploadNeedsReview):
            get("GET", url, headers=headers, body=None, timeout=10)
        self.assertEqual(self.events, ["download"])
