"""Only the independent reads within a validation may overlap."""
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quill_workflow.drive_files import DriveReads, WorkFiles, DRIVE_SCOPE, FILE_SCOPE, FOLDER_MIME
from quill_workflow.drive_upload import UploadNeedsReview, UploadRetryable
from quill_workflow.resumable_drive import HTTPResponse
from quill_workflow.pipeline import NeedsConfiguration


class ReadGroupTests(unittest.TestCase):
    def setUp(self):
        self.owner = "owner@example.test"
        self.main = threading.get_ident()
        self.root = "root_123456789"
        self.parent = "company_123456789"
        self.child = "destination_123456789"
        self.ancestors = {self.parent: (self.root, "Company", ()), self.child: (self.parent, "Sales", ())}
        self.items = {key: dict(id=key, mimeType=FOLDER_MIME, trashed=False, shared=False,
                               capabilities={"canShare": True}, owners=[dict(emailAddress=self.owner, me=True)],
                               permissions=[dict(type="user", role="owner", emailAddress=self.owner)])
                      for key in (self.root, *self.ancestors)}
        for key, (parent, name, _) in self.ancestors.items():
            self.items[key].update(parents=[parent], name=name)
        self.gate = None
        self.calls = []
        self.tokens = 0
        self.stop = False

    def guard(self):
        self.assertEqual(threading.get_ident(), self.main)
        if self.stop:
            raise NeedsConfiguration("stopped")

    def token(self):
        self.assertEqual(threading.get_ident(), self.main)
        self.tokens += 1
        return "test"

    def request(self, method, url, *, headers, body, timeout):
        self.assertEqual(method, "GET")
        self.assertIsNone(body)
        self.assertEqual(headers, {"Authorization": "Bearer test"})
        key = urlsplit(url).path.split("/")[-1]
        self.calls.append(key)
        if self.gate:
            self.gate.wait(3)
        return HTTPResponse(200, {}, json.dumps(self.items[key]).encode())

    def reader(self, cls=WorkFiles, scope=FILE_SCOPE, request=None):
        auth = SimpleNamespace(preflight=lambda: {"scopes": [scope], "email": self.owner}, access_token=self.token)
        return cls(auth, self.owner, self.guard, request or self.request)

    def test_overlap_and_fresh_read_before_every_write(self):
        for cls, scope in ((WorkFiles, FILE_SCOPE), (DriveReads, DRIVE_SCOPE)):
            self.gate = threading.Barrier(3)
            self.calls, self.tokens = [], 0
            reader = self.reader(cls, scope)
            reader.verify_path(self.root, self.ancestors)
            self.assertCountEqual(self.calls, list(self.items))
            self.assertEqual(self.tokens, 1)
            with patch.dict(self.items[self.parent], trashed=True), self.assertRaises(UploadNeedsReview):
                reader.verify_path(self.root, self.ancestors)
            self.assertCountEqual(self.calls, list(self.items)*2)

    def test_folder_and_permissions_checked_for_each_item(self):
        for key, values in ((self.root, dict(shared=True)), (self.root, dict(mimeType="audio/x-caf")),
                            (self.child, dict(id=self.root)), (self.child, dict(name="New sales")),
                            (self.parent, dict(parents=[self.child])), (self.child, dict(owners=[])),
                            (self.parent, dict(capabilities={"canShare": False})),
                            (self.parent, dict(permissions=[]))):
            with self.subTest(key=key, values=values), patch.dict(self.items[key], values):
                with self.assertRaises(UploadNeedsReview):
                    self.reader().verify_path(self.root, self.ancestors)

    def test_missing_id_duplicate_and_cancellation_cannot_skip_verification(self):
        def fail(*args, **kw):
            raise OSError("offline")
        with self.assertRaises(UploadRetryable):
            self.reader(request=fail).verify_path(self.root, self.ancestors)
        for invalid in ([], ["root"], [self.root, self.root], ["id_" + str(i).zfill(8) for i in range(101)]):
            with self.assertRaises(UploadNeedsReview):
                self.reader().metadata_group(invalid)
        self.stop = True
        with self.assertRaises(NeedsConfiguration):
            self.reader().verify_path(self.root, self.ancestors)
        self.assertFalse(self.calls)

    def test_cancel_during_batch_stops_next_group(self):
        for i in range(10):
            ident = "test_item_" + str(i)
            self.items[ident] = dict(id=ident)
        def cancel(*args, **kw):
            self.stop = True
            return self.request(*args, **kw)
        with self.assertRaises(NeedsConfiguration):
            self.reader(request=cancel).metadata_group(self.items)
        self.assertLessEqual(len(self.calls), 5)

    def test_credential_scope_is_pinned_and_primary_has_no_mutations(self):
        with self.assertRaises(NeedsConfiguration):
            self.reader(WorkFiles, DRIVE_SCOPE)
        with self.assertRaises(NeedsConfiguration):
            self.reader(DriveReads, FILE_SCOPE)
        with self.assertRaises(NeedsConfiguration):
            self.reader(DriveReads, DRIVE_SCOPE)._call("PATCH", "/not-permitted", {})
        self.assertFalse(self.calls)
