"""Verified, private review data. Never put review files in a shared meeting tree."""
import hashlib
import json
import os
from pathlib import Path
from urllib.error import URLError
from http.client import HTTPException
from urllib.parse import urlencode

from .drive_destinations import OTHER
from .drive_files import DriveReads, WorkFiles
from .drive_upload import FOLDER_MIME, UploadNeedsReview, UploadRetryable, _id
from .google_drive_auth import GoogleDriveAuth, FILE_SCOPE, DRIVE_SCOPE
from .local_deletion import _lock
from .review_reads import ReusedConnectionClosed, review_reads
from .pipeline import atomic_json, read_json
from .resumable_drive import (API, FIELDS, UPLOAD_API, ResumableDriveUploader, _http_request,
                              _json, _session_url, _verify_access)

MAX_BYTES = 32 * 1024 * 1024
FOLDER = "Quill review data"
MIME = "application/octet-stream"


def digest(value):
    return hashlib.sha256(value).hexdigest()


def require(ok, message="The private review file changed. Check the Drive copy before continuing."):
    if not ok:
        raise UploadNeedsReview(message)


def private_dir(state):
    path = Path(state) / "cloud"
    path.mkdir(exist_ok=True, mode=0o700)
    info = path.lstat()
    require(path.resolve() == path and path.is_dir() and not info.st_mode & 0o077 and info.st_uid == os.getuid())
    return path


class PrivateDrive:
    """One user's My Drive on the account that owns the final meeting.

    Create immutable files at reserved IDs only. Never list shared folders or
    issue a permission update. Mutation retries must reuse their reservation.
    """

    def __init__(self, state, view, key, guard):
        self.state, self.guard = state, guard
        account = view["drive_account"]
        self.root = _id(account["meetings_root_id"])
        self.owner = account["email"]
        self.bucket = digest((self.root + "/" + account["profile_id"]).encode())
        self.auth = GoogleDriveAuth(view["archive"]["large_files"]["credentials_file"],
                                    expected_email=self.owner, required_scope=FILE_SCOPE if key == OTHER else DRIVE_SCOPE)
        self.reader = (WorkFiles if key == OTHER else DriveReads)(self.auth, self.owner, guard)

    def _call(self, method, url, *, body=None, headers=None, missing=False, download=False, request=None):
        self.guard()
        token = self.auth.access_token()
        self.guard()
        try:
            response = (request or _http_request)(
                method, url, headers=dict(headers or {}, Authorization="Bearer " + token),
                body=body, timeout=60, **({"max_response": MAX_BYTES} if download else {}))
        except (OSError, URLError, HTTPException):
            raise UploadRetryable("Drive connection interrupted during the private review check") from None
        self.guard()
        if missing and response.status == 404:
            return None
        if response.status not in (200, 201):
            ResumableDriveUploader._failure(response)
        return response

    def reserve(self):
        ids = _json(self._call("GET", API + "/generateIds?count=1&space=drive&type=files")).get("ids")
        require(isinstance(ids, list) and len(ids) == 1)
        return _id(ids[0])

    def _check_folder(self, identity):
        identity = _id(identity)
        self.reader.verify_path(self.root, {identity: (self.root, FOLDER, ())})
        folder = self.reader.metadata(identity)
        self.reader.verify(folder, identity, self.root, FOLDER)
        require(folder.get("appProperties") == {"quillReviewStore": self.bucket})

    def _root(self):
        item = self.reader.metadata(self.root)
        _verify_access(item, self.owner, ())
        require(item["id"] == self.root and item["mimeType"] == FOLDER_MIME)

    def folder(self):
        path = private_dir(self.state) / ("store-" + self.bucket + ".json")
        with _lock(path.with_suffix(".lock")):
            require(not path.is_symlink())
            self._root()
            if not path.exists():
                atomic_json(path, {"id": self.reserve(), "ready": False})
            saved = read_json(path, 1024)
            identity = _id(saved["id"])
            require(identity != self.root)
            if saved["ready"] is False and self.reader.metadata(identity, missing_ok=True) is None:
                self._root()
                metadata = {"id": identity, "name": FOLDER, "parents": [self.root], "mimeType": FOLDER_MIME,
                            "appProperties": {"quillReviewStore": self.bucket}}
                self._call("POST", API + "?fields=id&ignoreDefaultVisibility=true",
                           headers={"Content-Type": "application/json"}, body=json.dumps(metadata).encode())
            self._check_folder(identity)
            atomic_json(path, {"id": identity, "ready": True})
            return identity

    def prepare(self, raw):
        require(0 < len(raw) <= MAX_BYTES)
        return {"parent": self.folder(), "id": self.reserve(), "sha256": digest(raw), "size": len(raw)}

    def _metadata(self, job, ref):
        parent, identity = _id(ref["parent"]), _id(ref["id"])
        require(len({parent, identity, self.root}) == 3 and type(ref["size"]) is int and 0 < ref["size"] <= MAX_BYTES)
        return {"id": identity, "name": "review-" + job + "-" + ref["sha256"][:12] + ".quill",
                "mimeType": MIME, "parents": [parent], "appProperties": {"quillReview": ref["sha256"]}}

    def _check(self, job, ref, *, optional=False, reader=None):
        meta = self._metadata(job, ref)
        reader = reader or self.reader
        group = reader.metadata_group([self.root, ref["parent"]] + ([] if optional else [ref["id"]]))
        root, folder = group[self.root], group[ref["parent"]]
        _verify_access(root, self.owner, ())
        require(root.get("mimeType") == FOLDER_MIME)
        reader.verify(folder, ref["parent"], self.root, FOLDER)
        require(folder.get("appProperties") == {"quillReviewStore": self.bucket})
        item = reader.metadata(ref["id"], missing_ok=True) if optional else group[ref["id"]]
        if item is None and optional:
            return False
        reader.verify(item, ref["id"], ref["parent"], meta["name"], mime=MIME)
        require(item.get("appProperties") == meta["appProperties"] and str(item.get("size")) == str(ref["size"]))
        return True

    def read(self, job, ref, *, interactive=False):
        if interactive:
            self.guard()
            self._metadata(job, ref)
            try:
                with review_reads(self.root, ref["parent"], ref["id"]) as get:
                    reader = type(self.reader)(self.auth, self.owner, self.guard, request=get)
                    return self._read(job, ref, reader, get)
            except ReusedConnectionClosed:
                # Start over once with fresh connections, including both
                # permission checks. Never repeat an edit or a write.
                self.guard()
        return self._read(job, ref, self.reader, None)

    def _read(self, job, ref, reader, request):
        self._check(job, ref, reader=reader)
        raw = self._call("GET", API + "/" + _id(ref["id"]) + "?alt=media", download=True, request=request).body
        require(len(raw) == ref["size"] and digest(raw) == ref["sha256"])
        self._check(job, ref, reader=reader)
        return raw

    def write(self, job, ref, raw):
        """A lost response is reconciled at the same ID before another upload starts."""
        require(len(raw) == ref["size"] and digest(raw) == ref["sha256"])
        if not self._check(job, ref, optional=True):
            headers = {"Content-Type": "application/json; charset=UTF-8",
                       "X-Upload-Content-Type": MIME, "X-Upload-Content-Length": str(len(raw))}
            options = urlencode({"uploadType": "resumable", "fields": FIELDS, "ignoreDefaultVisibility": "true"})
            start = self._call("POST", UPLOAD_API + "?" + options, headers=headers,
                               body=json.dumps(self._metadata(job, ref)).encode())
            url = _session_url(next((v for k, v in start.headers.items() if k.lower() == "location"), None))
            self._check_folder(ref["parent"])
            self._call("PUT", url, headers={"Content-Type": MIME, "Content-Length": str(len(raw))}, body=raw)
        require(self.read(job, ref) == raw)
