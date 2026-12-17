"""A new machine can browse verified subfolders without a local job or text cache."""
import copy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quill_workflow import library_drive as drive, review_reads
from quill_workflow.drive_upload import UploadNeedsReview
from quill_workflow.google_drive_auth import FILE_SCOPE, DRIVE_SCOPE
from quill_workflow.pipeline import WorkflowError


OWNER = "recorder@example.test"
ROOT = "recording_root"
TEAM = "team_folder_01"
MEETING = "meeting_folder_01"
OTHER = "another_folder_01"


def item(identity, parent, name, mime=drive.FOLDER_MIME, **changes):
    result = {"id": identity, "parents": [parent], "name": name, "mimeType": mime, "trashed": False,
              "owners": [{"me": True, "emailAddress": OWNER}], "shared": False,
              "permissions": [{"type": "user", "role": "owner", "emailAddress": OWNER}],
              "capabilities": {"canShare": True}}
    result.update(changes)
    return result


class FolderTests(unittest.TestCase):
    def setUp(self):
        self.guard = Mock()
        self.config = dict(drive_destinations=dict(enabled=True, primary_label="Personal", secondary_label="Work"))
        self.items = {ROOT: item(ROOT, "root", "Recordings"), TEAM: item(TEAM, ROOT, "Team"),
                      MEETING: item(MEETING, TEAM, "Demo"), OTHER: item(OTHER, TEAM, "Demo")}
        self.events, self.sockets = [], []
        self.phase = lambda: None
        self.page = None
        def grant(path, expected_email, required_scope):
            self.assertEqual(expected_email, OWNER)
            self.assertEqual(required_scope, FILE_SCOPE if path == "work" else DRIVE_SCOPE)
            auth = Mock()
            auth.preflight.return_value = {"scopes": [required_scope], "email": OWNER}
            auth.access_token.return_value = "test"
            return auth
        def project(config, key):
            return dict(drive_account=dict(meetings_root_id=ROOT, email=OWNER),
                        archive=dict(meetings_root_id=ROOT, large_files=dict(
                            credentials_file="work" if key == "secondary" else "personal")))
        for target in (patch.object(drive, "GoogleDriveAuth", grant), patch.object(drive, "project", project),
                       patch.object(review_reads, "HTTPSConnection", self.socket)):
            target.start()
            self.addCleanup(target.stop)
        self.addCleanup(self.closed)

    def closed(self):
        for sock in self.sockets:
            sock.close.assert_called_once()

    def socket(self, host, port, *, timeout, context):
        self.assertEqual(host, "www.googleapis.com")
        connection = MagicMock()
        connection.sock = None
        def request(method, url, *, headers):
            self.assertEqual(method, "GET")
            self.assertEqual(headers, {"Authorization": "Bearer test"})
            parts = urlsplit(url)
            query = parse_qs(parts.query)
            self.assertNotIn("alt", query)
            if "q" in query:
                parent = query["q"][0].split("'")[1]
                self.events.append(("list", parent))
                children = [copy.deepcopy(i) for i in self.items.values() if i["parents"] == [parent]]
                result = {"files": children}
                if self.page:
                    result = self.page(query, children)
                self.phase()
            else:
                identity = parts.path.split("/")[-1]
                self.events.append(("check", identity))
                result = self.items[identity]
            response = connection.getresponse.return_value.__enter__.return_value
            response.status, response.headers = 200, {}
            response.read.return_value = json.dumps(result).encode()
        connection.request.side_effect = request
        self.sockets.append(connection)
        return connection

    def browse(self, *path, account="secondary", matches=None):
        return drive.branch(self.config, account, list(path), matches or {}, self.guard)

    def test_fresh_profile_can_browse_but_shared_private_and_foreign_data_do_not_leak(self):
        self.items.update({
            "private_store": item("private_store", ROOT, "Custom name", appProperties={"quillReviewStore": "test"}),
            "private_file": item("private_file", ROOT, drive.FOLDER),
            "deleted_entry": item("deleted_entry", ROOT, "Gone", trashed=True),
            "someone_else": item("someone_else", ROOT, "Other", owners=[{"me": False, "emailAddress": OWNER}]),
            "review_asset": item("review_asset", TEAM, "review.quill", "audio/mpeg"),
            "not_a_folder": item("not_a_folder", TEAM, "Shortcut", "application/vnd.google-apps.shortcut"),
            "example_note": item("example_note", MEETING, "Notes", drive._DOC),
            "example_wave": item("example_wave", MEETING, "Audio", "audio/wav"),
        })
        first, = self.browse()["levels"][0]
        self.assertEqual(first["name"], "Team")
        children = self.browse(first["id"])["levels"][1]
        self.assertEqual(len(children), 2)
        self.assertFalse(any("meeting" in c for c in children))
        meeting = next(c for c in children if c["url"].endswith(MEETING))
        result = self.browse(first["id"], meeting["id"])
        self.assertEqual({i["name"] for i in result["levels"][2]}, {"Notes", "Audio"})
        self.assertNotIn(OWNER, str(result))
        self.assertNotIn("permissions", str(result))
        self.assertNotIn("review", str(result))

    def test_exact_id_and_account_join_never_title(self):
        matches = {("secondary", MEETING): {"job"}, ("primary", OTHER): {"personal"}}
        for key, expected in (("secondary", "job"), ("primary", "personal")):
            root = self.browse(account=key)["levels"][0][0]
            rows = self.browse(root["id"], account=key, matches=matches)["levels"][-1]
            self.assertEqual([r.get("meeting") for r in rows if r.get("meeting")], [expected])
        other = self.browse(account="secondary")["levels"][0][0]
        self.assertTrue(self.browse(other["id"], account="primary")["removed"])
        ambiguous = {("secondary", MEETING): {"job1", "job2"}}
        result = self.browse(other["id"], matches=ambiguous)
        self.assertFalse(any("meeting" in r for r in result["levels"][-1]))

    def test_parent_rename_and_removal_revalidate_the_entire_path(self):
        first = self.browse()["levels"][0][0]["id"]
        child = self.browse(first)["levels"][-1][0]["id"]
        self.items[TEAM]["name"] = "Renamed"
        self.assertEqual(self.browse(first, child)["levels"][0][0]["name"], "Renamed")
        del self.items[TEAM]
        self.events.clear()
        result = self.browse(first, child)
        self.assertTrue(result["removed"])
        self.assertEqual(result["levels"], [[]])
        self.assertNotIn(("list", TEAM), self.events)

    def test_revoked_root_or_changed_ancestry_fails_closed(self):
        branch = self.browse()["levels"][0][0]["id"]
        self.phase = lambda: self.items[ROOT].update(shared=True)
        with self.assertRaises(UploadNeedsReview):
            self.browse(branch)
        self.items[ROOT]["shared"] = False
        self.phase = lambda: self.items[TEAM].update(parents=["other_root"])
        with self.assertRaises(drive.Changed):
            self.browse(branch)

    def test_paginate_and_stop_on_a_duplicate_token_or_partial_search(self):
        self.page = lambda q, items: {"files": items} if "pageToken" in q else {"files": [], "nextPageToken": "next"}
        self.assertEqual(len(self.browse()["levels"][0]), 1)
        self.page = lambda q, items: {"files": [], "nextPageToken": "same"}
        with self.assertRaises(drive.Changed):
            self.browse()
        self.page = lambda q, items: {"files": items, "incompleteSearch": True}
        with self.assertRaises(drive.Changed):
            self.browse()

    def test_no_bytes_requested_for_unknown_account_invalid_key_or_unverified_root(self):
        for key, path in (("unknown", []), ("primary", ["../../../outside"]), ("primary", ["a"*32]*13)):
            with self.assertRaises(drive.Changed):
                self.browse(*path, account=key)
        self.assertFalse(self.events)
        self.items[ROOT]["shared"] = True
        with self.assertRaises(WorkflowError):
            self.browse()
        self.assertEqual(self.events, [("check", ROOT)])
