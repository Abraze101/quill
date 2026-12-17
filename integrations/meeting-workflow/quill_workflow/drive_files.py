"""Quill-created work folders. No credentials, arbitrary URLs or sharing endpoints in journals."""
from concurrent.futures import ThreadPoolExecutor
import json
from http.client import HTTPException
from urllib.error import URLError
from urllib.parse import urlencode

from .drive_upload import FOLDER_MIME, UploadNeedsReview, UploadRetryable, _id
from .google_drive_auth import DRIVE_SCOPE, FILE_SCOPE
from .pipeline import NeedsConfiguration
from .resumable_drive import API, FIELDS, ResumableDriveUploader, _http_request, _json, _verify_access

DETAIL = FIELDS + ",webViewLink"


class DriveReads:
    """Fresh reads from the existing primary uploader. Only the caller handles auth and queue state."""
    scope = DRIVE_SCOPE

    def __init__(self, auth, owner, guard, request=None):
        info = auth.preflight()
        if info.get("scopes") != [self.scope] or info.get("email", "").casefold() != owner.casefold():
            raise NeedsConfiguration("Verify the Drive uploader and its permission for this account.")
        self.auth, self.owner, self.guard = auth, owner, guard
        self.request = request or _http_request

    def metadata_group(self, identities):
        """Overlap independent reads within one check. Never reuse a result for a later write."""
        ids = [_id(identity) for identity in identities]
        if not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids):
            raise UploadNeedsReview("Check the saved Drive item IDs")
        self.guard()
        token = self.auth.access_token()
        self.guard()

        def get(identity):
            item = self._send("GET", "/" + identity, {"fields": DETAIL}, token)
            if item.get("id") != identity:
                raise UploadNeedsReview("Drive returned a different item during verification")
            return item

        # Keep guards, OAuth refresh, journal writes and SQLite on this thread.
        # Bound each group so a cancelled job cannot schedule the remaining reads.
        result = {}
        with ThreadPoolExecutor(max_workers=5, thread_name_prefix="quill-drive-read") as pool:
            for start in range(0, len(ids), 5):
                group = ids[start:start+5]
                self.guard()
                result.update(zip(group, pool.map(get, group)))
        self.guard()
        return result

    def verify_path(self, root, ancestors):
        items = self.metadata_group([root, *ancestors])
        _verify_access(items[root], self.owner, ())
        if items[root].get("mimeType") != FOLDER_MIME:
            raise UploadNeedsReview("The recording root is no longer a folder")
        for identity, (parent, name, readers) in ancestors.items():
            self.verify(items[identity], identity, parent, name, readers)

    def _call(self, method, suffix, query, values=None, acceptable=()):
        self.guard()
        token = self.auth.access_token()
        self.guard()
        return self._send(method, suffix, query, token, values, acceptable)

    def _send(self, method, suffix, query, token, values=None, acceptable=()):
        if self.scope != FILE_SCOPE and method != "GET":
            raise NeedsConfiguration("This connection is for Drive checks only")
        url = API + suffix + "?" + urlencode(query)
        headers = {"Authorization": "Bearer " + token}
        body = None
        if values is not None:
            body = json.dumps(values, allow_nan=False).encode()
            headers["Content-Type"] = "application/json; charset=UTF-8"
        try:
            response = self.request(method, url, headers=headers, body=body, timeout=50)
        except (OSError, URLError, HTTPException):
            raise UploadRetryable("Drive connection interrupted. Check the saved folder before retrying.") from None
        if response.status in acceptable:
            return None
        if response.status not in (200, 201):
            ResumableDriveUploader._failure(response)
        return _json(response)

    def metadata(self, identity, *, missing_ok=False):
        return self._call("GET", "/" + _id(identity), {"fields": DETAIL},
                          acceptable=(404,) if missing_ok else ())

    def verify(self, item, identity, parent, name, readers=(), mime=FOLDER_MIME):
        _verify_access(item, self.owner, readers)
        if (item.get("id") != _id(identity) or item.get("name") != name
                or item.get("mimeType") != mime or item.get("parents") != [_id(parent)]):
            raise UploadNeedsReview("The Drive item changed or moved outside the approved folder")
        return item

    def folder_metadata(self, identity, readers=()):
        """Read a known app-created folder with fresh ownership and trash state."""
        item = self.metadata(identity)
        _verify_access(item, self.owner, readers)
        if item.get("id") != identity or item.get("mimeType") != FOLDER_MIME:
            raise UploadNeedsReview("The selected Drive folder changed")
        return {"id": identity, "parent_ids": item.get("parents"), "title": item.get("name"),
                "mime_type": FOLDER_MIME, "shared": item["shared"], "permissions": item["permissions"],
                "current_user_can_share": True, "drive_id": None,
                "url": "https://drive.google.com/drive/folders/" + identity}


class WorkFiles(DriveReads):
    """Only the limited work grant can create or clear a Processing folder."""
    scope = FILE_SCOPE

    def reserve(self):
        ids = self._call("GET", "/generateIds", {"count": 1, "space": "drive", "type": "files"}).get("ids")
        if not isinstance(ids, list) or len(ids) != 1:
            raise UploadRetryable("Drive did not reserve one folder ID")
        return _id(ids[0])

    def create_folder(self, identity, name, parent, *, home=None):
        """The caller saves the reserved ID before dispatch. A 409 is safe only on exact readback."""
        values = {"id": _id(identity), "name": name, "mimeType": FOLDER_MIME}
        if parent != "root":
            values["parents"] = [_id(parent)]
        expected = _id(home if parent == "root" else parent)
        exists = self.metadata(identity, missing_ok=True)
        if not exists:
            self._call("POST", "", {"fields": "id", "ignoreDefaultVisibility": "true"},
                       values, acceptable=(409,))
        return self.verify(self.metadata(identity), identity, expected, name)

    def trash_meeting(self, identity, parent, name):
        """Only a verified private folder. Never delete permanently or trash the parent."""
        if _id(identity) == _id(parent):
            raise UploadNeedsReview("Choose a single private meeting folder")
        self.verify(self.metadata(identity), identity, parent, name)
        self._call("PATCH", "/" + identity, {"fields": "id,trashed"}, {"trashed": True})
        item = self.metadata(identity)
        if not self.is_trashed(item, identity, parent, name):
            raise UploadRetryable("Drive has not confirmed the meeting folder in Trash")

    def is_trashed(self, item, identity, parent, name):
        if item.get("trashed") is not True:
            return False
        _verify_access(item, self.owner, (), expected_trashed=True)
        if (item.get("id") != _id(identity) or item.get("name") != name
                or item.get("mimeType") != FOLDER_MIME or item.get("parents") != [_id(parent)]):
            raise UploadNeedsReview("The trashed folder no longer matches the saved Processing copy")
        return True
