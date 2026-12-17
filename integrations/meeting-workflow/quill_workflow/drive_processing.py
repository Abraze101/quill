"""Publish only an exact Quill-created private meeting tree.

A lost move response is resolved using the reserved folder ID and its parent.
The normal archive and document workers still perform their receipt readback.
No shared-folder mutation is attempted for an unexpected item or edited Doc.
"""
import copy
import hashlib
import json
import sqlite3
import time
from contextlib import closing

from .drive_files import WorkFiles
from .drive_upload import (DOCUMENT_MIME, FOLDER_MIME, PendingViewerInheritance, UploadNeedsReview, _hash, _id,
                           matches_native_template_hash, inventory)
from .google_drive_auth import FILE_SCOPE, GoogleDriveAuth
from .native_template import build_bound_payload, verify_document
from .pipeline import INBOX, NeedsConfiguration, atomic_json, load_config, read_json
from .routing import route_reader_emails


def _must(value, message="The Processing copy changed. Check the private folder before filing."):
    if not value:
        raise UploadNeedsReview(message)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class MeetingTree:
    """Read back only the exact meeting and complete contents identified by its receipts."""

    def __init__(self, uploader, files, job, route, transcript_path):
        self.uploader, self.files = uploader, files
        self.state, self.job = uploader.state, job
        self.result = self.state / "results" / job
        self.transcript = transcript_path
        self.source, self.owner = route, uploader.expected_owner

    def _listed_ids(self, folder):
        # A per-file OAuth grant cannot see an unrelated addition. Always get
        # the whole child listing through the connected Drive account here.
        result = self.uploader._call("list_folder", {
            "url": "https://drive.google.com/drive/folders/" + _id(folder), "top_k": 100})
        children = result.get("files")
        _must(isinstance(children, list) and len(children) < 100 and not result.get("next_page_token")
              and not result.get("nextPageToken"), "Incomplete meeting folder listing")
        return sorted(_id(child["id"]) for child in children)

    def _children(self, folder, expected):
        _must(self._listed_ids(folder) == sorted(expected),
              "Unexpected files in Processing. Review this folder before changing its audience.")

    def _document(self, saved, journal, operation, identity):
        template = operation["fill"]["template_document"]
        _must(operation["fill"]["state"] == "verified"
              and matches_native_template_hash(template, saved["template_sha256"]))
        from .cloud_review import selected
        cloud = selected(self.state, self.job)
        if cloud:
            cloud.guard()
            notes, transcript, metadata = (json.loads(raw) for raw in (
                cloud.files["results/notes/notes.json"], cloud.transcript, cloud.files["recordings/meta.json"]))
        else:
            notes = read_json(self.result / "notes/notes.json")
            transcript = read_json(self.transcript)
            metadata = read_json(self.state / "recordings" / self.job / "meta.json")
        payload = build_bound_payload(notes, transcript, metadata,
                                     self.source, saved.get("meeting_timezone") or saved.get("document_timezone", "UTC"),
                                     journal["identity"])
        data = self.uploader._call("get_document", {"document_id": identity})
        _must(data.get("documentId") == identity and verify_document(data, payload, template) is True,
              "Google document content differs from the filed notes")

    def _verify_tree(self, stages, meeting, name, parent, readers, *, document_trashed=False):
        known = [meeting, *(j["receipt"]["folder_id"] for j, _ in stages.values())]
        if "archive" in stages:
            known.extend(f["id"] for f in stages["archive"][0]["receipt"]["files"])
        items_by_id = self.files.metadata_group(known)
        self.files.verify(items_by_id[meeting], meeting, parent, name, readers)
        self._children(meeting, [j["receipt"]["folder_id"] for j, _ in stages.values()])
        for stage, (journal, saved) in stages.items():
            folder = _id(journal["receipt"]["folder_id"])
            label = "Recordings" if stage == "archive" else "Notes"
            self.files.verify(items_by_id[folder], folder, meeting, label, readers)
            items = journal["receipt"]["files"]
            _must(len(items) == len(journal["identity"]["files"]) and items)
            if document_trashed and stage == "publish":
                self._children(folder, [])
                continue
            self._children(folder, [item["id"] for item in items])
            for item, local in zip(items, journal["identity"]["files"]):
                op = journal["operations"]["file:" + item["name"]]
                identity = _id(item["id"])
                _must(op["id"] == identity and op["parent"] == folder
                      and all(item[k] == v for k, v in local.items()))
                if stage == "publish":
                    self.uploader._verify(identity, folder, journal["identity"]["document_title"], self.owner,
                                          DOCUMENT_MIME, reader_emails=readers)
                    self._document(saved, journal, op, identity)
                else:
                    upload = op["resumable"]
                    remote = self.files.verify(items_by_id[identity], identity, folder,
                                               item["name"], readers, item["mime_type"])
                    _must(upload["complete"] is True and upload["file_id"] == identity
                          and op["transport"] == "google_drive_resumable"
                          and remote["md5Checksum"] == upload["md5"]
                          and str(remote["size"]) == str(item["size"])
                          and remote["appProperties"] == {"quillUpload": upload["marker"],
                                                         "quillSha256": item["sha256"]},
                          "A Drive recording checksum, size or identity changed")


class Processing(MeetingTree):
    def __init__(self, runner, uploader, job, settings, config, transcript_path):
        self.runner, self.settings = runner, settings
        owner = config["drive_account"]["email"]
        source = config["route"]["drive_plan"].get("processing")
        _must(settings.get("drive_key") == "secondary"
              and settings.get("drive_processing") == source
              and owner.casefold() == uploader.expected_owner.casefold())
        auth = uploader.upload_auth or GoogleDriveAuth(
            config["archive"]["large_files"]["credentials_file"],
            required_scope=FILE_SCOPE, expected_email=owner)
        super().__init__(uploader, WorkFiles(auth, owner, uploader.guard), job, source, transcript_path)
        self.directory = self.result / "processing"
        uploader.work_files = self.files

    def _inventory(self):
        _must(self.directory.is_dir() and not self.directory.is_symlink())
        with closing(sqlite3.connect((self.state / "jobs.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            rows = list(db.execute("SELECT stage,status,settings,receipt FROM tasks "
                                   "WHERE job=? AND stage IN ('processing_media','processing_notes')", (self.job,)))
        from .cloud_review import selected
        cloud = selected(self.state, self.job)
        stages = {}
        for name, status, settings, receipt in rows:
            _must(status == "succeeded" and receipt, "The private meeting is still uploading.")
            saved, receipt = json.loads(settings), json.loads(receipt)
            stage = INBOX[name]
            _must(saved.get("drive_revision") == self.settings["drive_revision"]
                  and saved.get("drive_processing") == self.source
                  and saved.get("account_link_id") == self.uploader.account_link_id
                  and saved.get("meetings_root_id") == self.uploader.root_id
                  and saved.get("drive_key") == "secondary")
            _must(receipt == read_json(self.result / (name + "-receipt.json"))
                  and receipt.get("settings_sha256") == _digest(saved)
                  and receipt["job"] == self.job and receipt["stage"] == name
                  and receipt["idempotency_key"] == self.job + ":" + name)
            journal = read_json(self.directory / ("drive-" + stage + ".json"))
            identity = journal["identity"]
            linked = journal["receipt"]
            _must(_digest(linked) == receipt["tree_sha256"] and linked["job"] == self.job
                  and linked["stage"] == stage and linked["folder_id"] == receipt["folder_id"]
                  and linked["meeting_folder_id"] == receipt["meeting_folder_id"]
                  and identity["stage"] == stage and identity["job"] == self.job
                  and identity["route"] == self.source and identity["meetings_root_id"] == self.uploader.root_id
                  and identity["account_link_id"] == self.uploader.account_link_id
                  and journal["identity_sha256"] == _hash(identity))
            ops = journal["operations"]
            _must(set(ops) == {"meeting", "stage", *("file:" + item["name"] for item in linked["files"])}
                  and len(ops) == len(linked["files"]) + 2
                  and all(o["state"] == "verified" for o in ops.values())
                  and ops["meeting"]["id"] == receipt["meeting_folder_id"] == ops["meeting"]["reservation"]
                  and ops["stage"]["id"] == receipt["folder_id"] == ops["stage"]["reservation"]
                  and ops["stage"]["parent"] == ops["meeting"]["id"]
                  and ops["meeting"]["parent"] == self.source["drive_folder_id"]
                  and ops["meeting"]["name"] == linked["meeting_folder_name"])
            if stage == "archive":
                if cloud:
                    # The local media has already gone to Mac Trash. Both live
                    # Drive trees must still match this verified source manifest.
                    from .drive_upload import MIMES
                    from pathlib import Path
                    cloud.guard()
                    files = json.loads(cloud.files["recordings/meta.json"])["files"]
                    manifest = json.loads(cloud.files["recordings/manifest.json"])
                    names = {files["mic"], files["system"]} | ({files["screen"]} if files.get("screen") else set())
                    expected = [dict(name=n, mime_type=MIMES[Path(n).suffix.lower()], **manifest[n])
                                for n in sorted(names)]
                else:
                    expected = inventory(self.state / "recordings" / self.job, stage, saved["text_format"],
                                         allow_large_media=True)
                _must(expected == identity["files"])
            else:
                raw = cloud.transcript if cloud else self.transcript.read_bytes()
                _must(receipt["input_sha256"] == hashlib.sha256(raw).hexdigest())
                _must(identity["template_document_id"] == saved["template_document_id"]
                      and identity["template_sha256"] == saved["template_sha256"])
            stages[stage] = (journal, saved)
        _must(stages and len({(j["receipt"]["meeting_folder_id"], j["receipt"]["meeting_folder_name"])
                             for j, _ in stages.values()}) == 1)
        return stages

    def _enabled(self, stages):
        current = load_config(self.runner.config_path)
        if any(current.get(stage, {}).get("enabled") is not True for stage in stages):
            raise NeedsConfiguration("A Drive output in this Processing folder has been disabled.")
        self.uploader.guard()

    def promote(self, stage, route, title):
        try:
            return self._promote(stage, route, title)
        except (KeyError, TypeError, ValueError, IndexError) as error:
            raise UploadNeedsReview("Verify the private meeting and its receipts before filing.") from error

    def _promote(self, stage, route, title):
        stages = self._inventory()
        _must(stage in stages)
        self._enabled(stages)
        u = self.uploader
        u._verify_access(u._folder_metadata(u.root_id), self.owner, mime=FOLDER_MIME)
        u.verify_destination(self.source, self.owner)
        u.verify_destination(route, self.owner)
        final = route["drive_folder_id"]
        readers = route_reader_emails(route)
        receipt = stages[stage][0]["receipt"]
        folder, old = receipt["meeting_folder_id"], receipt["meeting_folder_name"]
        origin = self.source["drive_folder_id"]
        _must(final != origin)
        intent = {"job": self.job, "id": folder, "from": origin, "to": final, "title": title,
                  "revision": self.settings["drive_revision"], "route": route,
                  "receipts": {s: _digest(j["receipt"]) for s, (j, _) in stages.items()}}
        path = self.directory / "move.json"
        saved = read_json(path) if path.exists() or path.is_symlink() else None
        _must(saved is None or saved["intent"] == intent)
        item = self.files.metadata(folder)
        if item.get("parents") == [origin]:
            _must(not saved or not saved.get("verified"))
            _must(not u._find(final, title, True), "A meeting with this name already exists in the destination.")
            self._verify_tree(stages, folder, old, origin, [])
            self._enabled(stages)
            u.verify_destination(route, self.owner)
            u.verify_destination(self.source, self.owner)
            _must(not u._find(final, title, True))
            # Write intent before the single parent change. Never move a tree
            # that has been adopted or edited independently in the meantime.
            self._children(folder, [j["receipt"]["folder_id"] for j, _ in stages.values()])
            for journal, _ in stages.values():
                self._children(journal["receipt"]["folder_id"],
                               [item["id"] for item in journal["receipt"]["files"]])
            self.files.verify(self.files.metadata(folder), folder, origin, old)
            self._enabled(stages)
            atomic_json(path, {"intent": intent, "verified": False})
            # The Docs connector created the native file. The limited media
            # grant cannot authorize changes affecting that child. Use the
            # same pinned connector for one metadata-only parent change.
            moved = u._call("update_file", {"fileId": folder, "name": title,
                                            "removeParents": origin, "addParents": final})
            _must(moved.get("id") == folder and moved.get("parent_ids") == [final]
                  and moved.get("success") is True and moved.get("title") == title
                  and moved.get("mime_type") == FOLDER_MIME and moved.get("accepted_input") is None)
        else:
            _must(saved and item.get("parents") == [final],
                  "The Processing folder moved outside Quill. No second copy was created.")
        # A move can be visible before its child items inherit the new viewers.
        # Repeat only the reads. Never reissue the move or edit permissions.
        delays = (1, 3) if readers and not (saved and saved.get("verified")) else ()
        for attempt in range(len(delays) + 1):
            try:
                self._verify_tree(stages, folder, title, final, readers)
                break
            except PendingViewerInheritance:
                if attempt == len(delays):
                    raise
                time.sleep(delays[attempt])
                self._enabled(stages)
                u.verify_destination(route, self.owner)
        u.verify_destination(route, self.owner)
        self._enabled(stages)
        atomic_json(path, {"intent": intent, "verified": True})
        # Seed the route-bound journal with verified IDs only. The ordinary
        # upload verifier confirms media checksums, Doc contents and viewers.
        ops = copy.deepcopy(stages[stage][0]["operations"])
        ops["meeting"].update(parent=final, name=title)
        if stage == "archive" and readers:
            for op in ops.values():
                if "resumable" in op:
                    op["resumable"]["identity"]["reader_emails"] = sorted(readers)
        return ops
