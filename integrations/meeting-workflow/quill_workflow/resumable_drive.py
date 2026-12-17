"""Bounded, journaled Drive media uploads. Only staged uploads can change parent.

Protocol: https://developers.google.com/workspace/drive/api/guides/manage-uploads
Reserved IDs make a lost final response recoverable without another Drive file.
"""
from dataclasses import dataclass
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from .drive_upload import UploadNeedsReview, UploadRetryable, verified_permission_owner
from .pipeline import NeedsConfiguration

CHUNK_BYTES = 8 * 1024 * 1024
CHUNK_ALIGNMENT = 256 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
API = "https://www.googleapis.com/drive/v3/files"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3/files"
FIELDS = ("id,name,mimeType,parents,size,md5Checksum,appProperties,trashed,shared,"
          "driveId,permissions(type,role,emailAddress,deleted,pendingOwner),"
          "owners(emailAddress,me),capabilities(canShare)")


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    headers: dict
    body: bytes = b""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_request(method, url, *, headers, body, timeout, max_response=MAX_RESPONSE_BYTES):
    # Explicit proxy disabling avoids forwarding bearer tokens via an ambient
    # proxy. TLS certificate verification remains urllib's default.
    from urllib.request import ProxyHandler
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    request = Request(url, data=body, headers=headers, method=method)
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        data = response.read(max_response + 1)
        if len(data) > max_response:
            raise UploadRetryable("Drive returned an oversized response")
        return HTTPResponse(response.code, dict(response.headers), data)


def _json(response):
    try:
        value = json.loads(response.body)
    except (ValueError, TypeError):
        raise UploadRetryable("Drive returned unreadable metadata") from None
    if not isinstance(value, dict):
        raise UploadRetryable("Drive returned unreadable metadata")
    return value


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", value):
        raise UploadNeedsReview("The saved resumable Drive ID is invalid")
    return value


def _session_url(url):
    try:
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        valid = (parts.scheme == "https" and parts.netloc == "www.googleapis.com"
                 and parts.path == "/upload/drive/v3/files" and not parts.fragment
                 and query.get("uploadType") == ["resumable"]
                 and len(query.get("upload_id", [])) == 1 and query["upload_id"][0]
                 and len(url) <= 16384 and not any(ord(c) < 33 or ord(c) > 126 for c in url))
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise UploadNeedsReview("Drive returned an untrusted resumable upload address")
    return url


def _verify_access(item, owner, reader_emails, *, expected_trashed=False):
    owners, capabilities = item.get("owners"), item.get("capabilities")
    if (item.get("trashed") is not expected_trashed or item.get("driveId")
            or not isinstance(capabilities, dict) or capabilities.get("canShare") is not True
            or not isinstance(owners, list) or len(owners) != 1 or not isinstance(owners[0], dict)
            or owners[0].get("me") is not True
            or str(owners[0].get("emailAddress", "")).casefold() != owner.casefold()):
        raise UploadNeedsReview("The upload account could not verify ownership of the Drive destination")
    verified_permission_owner(item.get("permissions"), item.get("shared"),
                              owner=owner, reader_emails=reader_emails)


def _stat_key(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


class ResumableDriveUploader:
    """request is injectable; it receives bounded bytes and returns HTTPResponse.

    Transient failures escape to the workflow's backoff retry scheduler. Every
    later attempt queries the server before sending more data. Session URLs are
    credentials: the caller must save its journal privately and never log it.
    """
    def __init__(self, access_token, request=None, *, clock=time.monotonic, deadline_seconds=1200):
        self.access_token = access_token
        self.request = request or _http_request
        self.clock = clock
        self.deadline_seconds = deadline_seconds

    def _token(self):
        token = self.access_token()
        if (not isinstance(token, str) or not token or len(token) > 16384
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise NeedsConfiguration("Google Drive upload authorization is unavailable")
        return token

    def preflight(self):
        self._token()

    @staticmethod
    def _failure(response):
        from .drive_issues import tag
        if response.status == 404:
            raise tag(UploadNeedsReview("Google Drive item is missing or inaccessible"), "missing")
        if response.status == 401:
            raise NeedsConfiguration("Google Drive upload authorization expired; reconnect the upload account")
        if response.status == 403:
            try:
                reasons = {item.get("reason") for item in _json(response).get("error", {}).get("errors", [])}
            except (AttributeError, TypeError, UploadRetryable):
                reasons = set()
            if "storageQuotaExceeded" in reasons:
                raise tag(NeedsConfiguration("Drive storage is full"), "quota")
            if reasons & {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "backendError"}:
                raise UploadRetryable("Google Drive temporarily limited this upload; it will resume later")
            raise NeedsConfiguration("Google Drive refused the upload; check the upload account and access")
        if response.status in {408, 429} or response.status >= 500:
            raise tag(UploadRetryable("Google Drive upload was interrupted; it will resume later"),
                      "busy" if response.status == 429 else "timeout" if response.status == 408 else "offline")
        raise UploadNeedsReview("Google Drive rejected the resumable upload; review its saved state")

    def upload(self, *, source, file, parent, name, mime, owner, operation, save, guard, reader_emails=(),
               prepare_only=False, staging_parent=None, before_filing=None):
        source = Path(source).absolute()
        _id(parent)
        if (not isinstance(file, dict) or type(file.get("size")) is not int or file["size"] <= 0
                or not isinstance(file.get("sha256"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", file["sha256"])
                or not isinstance(name, str) or not name
                or not isinstance(mime, str) or not re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime)
                or mime.startswith("application/vnd.google-apps.")
                or not isinstance(owner, str) or not owner
                or not isinstance(reader_emails, (list, tuple))
                or any(not isinstance(email, str) for email in reader_emails)):
            raise UploadNeedsReview("The resumable upload identity is invalid")
        upload_parent = _id(staging_parent) if staging_parent is not None else parent
        if (prepare_only and (reader_emails or staging_parent is not None)
                or staging_parent is not None and (parent == staging_parent or not callable(before_filing))):
            raise UploadNeedsReview("Staged recordings require a private upload root and a separate approved destination")
        identity = {"source": str(source), "size": file["size"], "sha256": file["sha256"],
                    "parent": upload_parent, "name": name, "mime": mime, "owner": owner.casefold()}
        if reader_emails:
            reader_emails = sorted(email.casefold() for email in reader_emails)
            if staging_parent is None:
                identity["reader_emails"] = reader_emails
        deadline = self.clock() + self.deadline_seconds
        guard()
        try:
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            raise UploadNeedsReview("The recording is unavailable or is not a regular file") from None
        with os.fdopen(descriptor, "rb") as handle:
            initial = os.fstat(handle.fileno())
            if not stat.S_ISREG(initial.st_mode) or initial.st_size != file["size"]:
                raise UploadNeedsReview("The recording changed before resumable upload")

            def stable():
                try:
                    current = source.lstat()
                    opened = os.fstat(handle.fileno())
                except OSError:
                    raise UploadNeedsReview("The recording changed during resumable upload") from None
                if (not stat.S_ISREG(current.st_mode) or _stat_key(current) != _stat_key(initial)
                        or _stat_key(opened) != _stat_key(initial)):
                    raise UploadNeedsReview("The recording changed during resumable upload")
                if self.clock() >= deadline:
                    raise UploadRetryable("The upload reached its time limit; it will resume later")

            sha, md5 = hashlib.sha256(), hashlib.md5()
            while True:
                stable()
                block = handle.read(CHUNK_BYTES)
                if not block:
                    break
                sha.update(block)
                md5.update(block)
            stable()
            if sha.hexdigest() != file["sha256"]:
                raise UploadNeedsReview("The recording content changed before resumable upload")
            checksum = md5.hexdigest()
            state = operation.get("resumable")
            if state is None:
                state = {"schema_version": 1, "identity": identity, "md5": checksum,
                         "marker": uuid.uuid4().hex}
                operation["resumable"] = state
                save()
            elif (not isinstance(state, dict) or state.get("schema_version") != 1
                  or state.get("identity") != identity or state.get("md5") != checksum
                  or not re.fullmatch(r"[a-f0-9]{32}", str(state.get("marker", "")))):
                raise UploadNeedsReview("The recording or destination changed since this upload was started")

            def call(method, url, body=None, headers=None):
                stable()
                guard()
                token = self._token()
                # The only variable endpoint is separately checked as a session.
                if not (url.startswith(API + "/") or url.startswith(UPLOAD_API + "?")):
                    raise UploadNeedsReview("The Drive upload endpoint is invalid")
                parts = urlsplit(url)
                if parts.scheme != "https" or parts.netloc != "www.googleapis.com" or parts.fragment:
                    raise UploadNeedsReview("The Drive upload endpoint is invalid")
                request_headers = {"Authorization": "Bearer " + token, **(headers or {})}
                if body is not None:
                    request_headers["Content-Length"] = str(len(body))
                stable()
                guard()
                try:
                    response = self.request(method, url, headers=request_headers, body=body,
                                            timeout=max(1, min(60, deadline - self.clock())))
                except (OSError, URLError, HTTPException):
                    raise UploadRetryable("Google Drive upload was interrupted; it will resume later") from None
                stable()
                if not isinstance(response, HTTPResponse) or len(response.body) > MAX_RESPONSE_BYTES:
                    raise UploadRetryable("Drive returned an unreadable upload response")
                return response

            if not state.get("file_id"):
                response = call("GET", API + "/generateIds?count=1&space=drive&type=files")
                if response.status != 200:
                    self._failure(response)
                ids = _json(response).get("ids")
                if not isinstance(ids, list) or len(ids) != 1:
                    raise UploadRetryable("Drive did not return one reserved file ID")
                state["file_id"] = _id(ids[0])
                save()  # A create is forbidden until this ID is durable.
            reserved = _id(state["file_id"])
            if operation.get("id") not in {None, reserved}:
                raise UploadNeedsReview("The saved upload receipt has a different file ID")
            metadata_url = API + "/" + reserved + "?" + urlencode({"fields": FIELDS})
            properties = {"quillUpload": state["marker"], "quillSha256": file["sha256"]}

            def verify_parent(folder, readers):
                response = call("GET", API + "/" + folder + "?" + urlencode({"fields": FIELDS}))
                if response.status == 404:
                    raise UploadNeedsReview("The Drive upload folder is unavailable")
                if response.status != 200:
                    self._failure(response)
                item = _json(response)
                if item.get("id") != folder or item.get("mimeType") != "application/vnd.google-apps.folder":
                    raise UploadNeedsReview("Drive returned a different upload folder")
                _verify_access(item, owner, readers)

            def verify_content(item, folder, readers):
                _verify_access(item, owner, readers)
                if (item.get("id") != reserved or item.get("name") != name
                        or item.get("parents") != [folder] or item.get("mimeType") != mime
                        or item.get("appProperties") != properties
                        or str(item.get("size")) != str(file["size"])
                        or item.get("md5Checksum") != checksum):
                    raise UploadNeedsReview("The reserved Drive file does not match this recording upload")

            def complete_if_present(required=False):
                response = call("GET", metadata_url)
                if response.status == 404:
                    if required or state.get("complete") or operation.get("id"):
                        raise UploadRetryable("Waiting to verify the completed Drive upload")
                    return False
                if response.status != 200:
                    self._failure(response)
                item = _json(response)
                if prepare_only:
                    raise UploadNeedsReview("The reserved recording unexpectedly exists before folder selection")
                if staging_parent is not None and item.get("parents") == [staging_parent]:
                    verify_content(item, staging_parent, ())
                    verify_parent(staging_parent, ())
                    verify_parent(parent, reader_emails)
                    before_filing()
                    # The reserved ID and content marker survive a lost PATCH response.
                    # On retry, read its current parent before attempting another move.
                    move = API + "/" + reserved + "?" + urlencode({
                        "addParents": parent, "removeParents": staging_parent, "fields": "id"})
                    moved = call("PATCH", move, b"{}", {"Content-Type": "application/json"})
                    if moved.status != 200:
                        self._failure(moved)
                    response = call("GET", metadata_url)
                    if response.status == 404:
                        raise UploadRetryable("Waiting to verify the filed recording in its approved folder")
                    if response.status != 200:
                        self._failure(response)
                    item = _json(response)
                verify_content(item, parent, reader_emails)
                verify_parent(parent, reader_emails)
                state.update(complete=True, offset=file["size"])
                operation["id"] = reserved  # Only a verified complete file reaches the outer receipt.
                save()
                return True

            upload_readers = () if staging_parent is not None else reader_emails
            verify_parent(upload_parent, upload_readers)
            if staging_parent is not None:
                verify_parent(parent, reader_emails)
            if complete_if_present():
                return {"success": True, "id": reserved}
            offset = 0
            session = state.get("session_uri")
            if session:
                _session_url(session)
                response = call("PUT", session, b"", {"Content-Range": f"bytes */{file['size']}"})
                if response.status in {200, 201}:
                    complete_if_present(required=True)
                    return {"success": True, "id": reserved}
                if response.status == 404:
                    if complete_if_present():
                        return {"success": True, "id": reserved}
                    # Session expired. Retain the reserved ID so restart cannot
                    # create a second file, even if completion raced this read.
                    state.pop("session_uri", None)
                    state["offset"] = 0
                    save()
                    session = None
                elif response.status == 308:
                    offset = self._offset(response, file["size"])
                else:
                    self._failure(response)
            if not session:
                payload = json.dumps({"id": reserved, "name": name, "parents": [upload_parent],
                                      "mimeType": mime, "appProperties": properties}).encode()
                response = call("POST", UPLOAD_API + "?uploadType=resumable", payload,
                                {"Content-Type": "application/json; charset=UTF-8",
                                 "X-Upload-Content-Type": mime, "X-Upload-Content-Length": str(file["size"])})
                if response.status == 409:
                    if complete_if_present():
                        return {"success": True, "id": reserved}
                    raise UploadRetryable("The reserved Drive upload is awaiting reconciliation")
                if response.status not in {200, 201}:
                    self._failure(response)
                session = _session_url({k.lower(): v for k, v in response.headers.items()}.get("location"))
                state["session_uri"] = session
                state["offset"] = 0
                save()  # Persist the bearer-like session before sending media.
            # Drive commits when the final byte arrives. While the destination
            # is undecided, leave a final chunk and keep only a resumable session.
            limit = file["size"] - 1 if prepare_only else file["size"]
            while offset < limit:
                verify_parent(upload_parent, upload_readers)
                stable()
                handle.seek(offset)
                length = min(CHUNK_BYTES, limit - offset)
                if prepare_only:
                    # A partially acknowledged request may resume off an aligned
                    # offset. Keep each unfinished request a multiple of 256 KiB.
                    length -= length % CHUNK_ALIGNMENT
                    if not length:
                        break
                block = handle.read(length)
                if not block:
                    raise UploadNeedsReview("The recording changed during resumable upload")
                response = call("PUT", session, block,
                                {"Content-Type": mime,
                                 "Content-Range": f"bytes {offset}-{offset + len(block) - 1}/{file['size']}"})
                if response.status in {200, 201}:
                    complete_if_present(required=True)
                    return {"success": True, "id": reserved}
                if response.status == 404:
                    # Keep exact session until next attempt queries it, then
                    # reconciles the reserved ID before restarting.
                    raise UploadRetryable("The Drive upload session expired; it will resume later")
                if response.status != 308:
                    self._failure(response)
                next_offset = self._offset(response, file["size"])
                if next_offset <= offset or next_offset > offset + len(block):
                    raise UploadRetryable("Drive did not confirm upload progress; it will be checked before retrying")
                offset = next_offset
                state["offset"] = offset
                save()
            if prepare_only:
                return {"prepared_bytes": offset}
            # A 308 claiming all bytes is not a completion receipt.
            complete_if_present(required=True)
            return {"success": True, "id": reserved}

    @staticmethod
    def _offset(response, total):
        value = {k.lower(): v for k, v in response.headers.items()}.get("range")
        if value is None:
            return 0
        match = re.fullmatch(r"bytes=0-([0-9]+)", str(value))
        if not match or int(match[1]) >= total:
            raise UploadNeedsReview("Drive returned an invalid resumable upload offset")
        return int(match[1]) + 1
