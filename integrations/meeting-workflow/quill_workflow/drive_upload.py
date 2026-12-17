"""Deterministic Google Drive filing through an injected connector transport.

This module chooses paths and validates receipts. The connector transport
receives one fixed operation at a time, including the destination and file list.
"""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
import re
import stat
import time
import unicodedata

from .pipeline import (WorkflowError, NeedsConfiguration, RecoverableUploadError,
                       atomic_json, read_json, safe_member)


class UploadNeedsReview(NeedsConfiguration):
    pass


class PendingViewerInheritance(UploadNeedsReview):
    """A verified owner, no unexpected grants, and an incomplete approved viewer list."""


class UploadRetryable(WorkflowError):
    pass


class _PendingTemplateCopy(UploadRetryable):
    drive_reason = "confirm_copy"


FOLDER_MIME = "application/vnd.google-apps.folder"
DOCUMENT_MIME = "application/vnd.google-apps.document"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
COMBINED_TEXT_FORMAT = "combined_google_doc_v1"
NATIVE_TEMPLATE_FORMAT = "native_template_google_doc_v1"
PREPARATION_JOURNAL = "drive-media-preparation.json"
# Codex rust-v0.150.0-alpha.8 local-file transfer limit; check before any write.
MAX_FILE_BYTES = 512 * 1024 * 1024
UNKNOWN_MEETING_FOLDER = "A meeting folder write has no saved Drive ID; confirm its ownership before retrying"
UNKNOWN_DOCUMENT = "A document import has no saved Drive ID; confirm its ownership before retrying"
UNKNOWN_TEMPLATE_DOCUMENT = "A native template copy has no saved Drive ID; confirm its ownership before retrying"
COPY_CONFIRMATION_SECONDS = 180
METADATA_FIELDS = "id,name,mimeType,parents,size,webViewLink,shared,permissions,driveId,capabilities(canShare)"
MIMES = {".caf": "audio/x-caf", ".mp4": "video/mp4", ".m4a": "audio/mp4",
         ".json": "application/json", ".md": "text/markdown", ".mkv": "video/x-matroska"}


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def verified_permission_owner(permissions, shared, *, owner=None, reader_emails=()):
    """Return the owner only when the entire effective ACL matches the approval."""
    expected = {email.casefold() for email in reader_emails}
    privacy_error = ("Drive access differs from the approved viewers" if expected else
                     "Drive destination privacy could not be verified as owner-only")
    if not isinstance(permissions, list) or len(permissions) > len(expected) + 1 or type(shared) is not bool:
        raise UploadNeedsReview(privacy_error)
    actual_readers, actual_owner = set(), None
    for permission in permissions:
        if (not isinstance(permission, dict) or permission.get("type") != "user"
                or permission.get("deleted") or permission.get("pendingOwner")):
            raise UploadNeedsReview(privacy_error)
        email = permission.get("emailAddress")
        if not isinstance(email, str) or not email or email.strip() != email:
            raise UploadNeedsReview("Drive permission email is unavailable")
        role = permission.get("role")
        if role == "owner" and actual_owner is None:
            actual_owner = email
        elif role == "reader" and email.casefold() in expected:
            actual_readers.add(email.casefold())
        else:
            raise UploadNeedsReview(privacy_error)
    if not actual_owner or owner is not None and actual_owner.casefold() != owner.casefold():
        raise UploadNeedsReview("Drive destination owner changed or is unavailable")
    if actual_owner.casefold() in actual_readers or len(permissions) != len(actual_readers) + 1:
        raise UploadNeedsReview(privacy_error)
    if owner and expected and (actual_readers < expected or not shared):
        # Still a hard failure everywhere except the bounded read after a move.
        raise PendingViewerInheritance(privacy_error)
    if actual_readers != expected or shared is not bool(expected):
        raise UploadNeedsReview(privacy_error)
    return actual_owner


def native_template_sha256(document, *, include_connector_timestamps=False):
    """Pin native template content/styles while ignoring identity and revisions."""
    # A copied document has its own title and connector-provided Drive timestamps.
    ignored_root = {"title"} if include_connector_timestamps else {"title", "created_time", "modified_time"}

    def stable(value, root=False):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()
                    if key not in {"documentId", "document_url", "url", "revisionId"}
                    and not (root and key in ignored_root)
                    # Connector versions may expose an absent optional native
                    # dropdown map as null. Actual definitions remain pinned.
                    and not (key == "dropdownDefinitions" and item is None)}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value
    return _hash(stable(document, root=True))


def matches_native_template_hash(document, expected):
    """Older approvals may include the connector timestamps of this exact document."""
    return (native_template_sha256(document) == expected
            or (("created_time" in document or "modified_time" in document)
                and native_template_sha256(document, include_connector_timestamps=True) == expected))


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{10,200}", value):
        raise UploadNeedsReview("Expected a fixed Google Drive folder/file ID")
    return value


def _query_text(value):
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _folder_name(date, job, title=None, meeting_timezone=None):
    """Use topic/participants then date; preserve the old name without a title."""
    from .meeting_dates import meeting_zone
    try:
        zone = meeting_zone(meeting_timezone) if meeting_timezone is not None else None
    except ValueError as error:
        raise UploadNeedsReview(str(error)) from error
    if title is not None and not isinstance(title, str):
        raise UploadNeedsReview("Meeting title must be text")
    if title:
        # The caller validates transcript evidence. This boundary also prevents
        # control characters and path separators in the supplied title.
        title = "".join(" " if unicodedata.category(char).startswith("C") else char
                        for char in unicodedata.normalize("NFC", title))
        title = " ".join(title.replace("/", "-").replace("\\", "-").split()).strip(" .-_")
        title = title.encode("utf-8")[:160].decode("utf-8", errors="ignore").rstrip()
        if title:
            local_date = date.astimezone(zone)
            date_label = f"{local_date.month}/{local_date.day}/{local_date:%y}"
            return (title + " - " + date_label).encode("utf-8")[:200].decode("utf-8", errors="ignore").rstrip()
    if zone is not None:
        local_date = date.astimezone(zone)
        return f"Meeting - {local_date.month}/{local_date.day}/{local_date:%y} - {job}"[:200]
    return (date.astimezone(timezone.utc).strftime("%Y-%m-%d %H-%M-%S UTC") + " - " + job)[:200]


def file_identity(path):
    """Hash the exact regular file while detecting replacement or modification."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size <= 0:
            raise UploadNeedsReview("Upload sources must be nonempty regular files")
        digest = hashlib.sha256()
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
        after = os.fstat(handle.fileno())
    current = Path(path).lstat()
    identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
    if identity(before) != identity(after) or identity(after) != identity(current) or not stat.S_ISREG(current.st_mode):
        raise UploadNeedsReview("An upload source changed while being checked")
    return {"size": before.st_size, "sha256": digest.hexdigest()}


def inventory(source, stage, text_format="legacy", document_path=None, *, allow_large_media=False):
    """No recursive uploads, logs, provenance files, or inferred media paths."""
    source = Path(source).expanduser()
    if source.is_symlink() or not source.is_dir():
        raise UploadNeedsReview("Upload source must be an explicit local directory")
    if text_format not in {"legacy", COMBINED_TEXT_FORMAT, NATIVE_TEMPLATE_FORMAT}:
        raise UploadNeedsReview("Unknown meeting text format")
    if stage == "publish" and text_format == NATIVE_TEMPLATE_FORMAT:
        raise UploadNeedsReview("Native templates require a validated replacement payload")
    if stage == "publish" and text_format == COMBINED_TEXT_FORMAT:
        if not isinstance(document_path, (str, Path)):
            raise UploadNeedsReview("The combined meeting document is missing")
        path = Path(document_path)
        if (not path.is_absolute() or path.is_symlink() or path.suffix.lower() != ".docx"
                or source.resolve() not in path.resolve().parents):
            raise UploadNeedsReview("The combined document must be a DOCX inside this job's results")
        identity = file_identity(path)
        if identity["size"] > MAX_FILE_BYTES:
            raise UploadNeedsReview("The combined document exceeds Codex's 512 MiB transfer limit")
        return [{"name": str(path.relative_to(source)), "mime_type": DOCUMENT_MIME,
                 "source_mime_type": DOCX_MIME, **identity}]
    if stage == "publish":
        names = ["notes.md", "notes.json"]
    elif stage == "archive":
        metadata = read_json(safe_member(source, "meta.json"), 100_000)
        files = metadata.get("files", {})
        if not metadata.get("started") or not metadata.get("ended") or not files.get("mic") or not files.get("system"):
            raise UploadNeedsReview("Only a finalized recording can be uploaded")
        names = [files["mic"], files["system"]]
        if text_format == "legacy":
            names.insert(0, "meta.json")
        if files.get("screen"):
            names.append(files["screen"])
        if text_format == "legacy":
            names.extend(name for name in ("transcript.json", "transcript.md") if (source / name).exists())
    else:
        raise UploadNeedsReview("Drive upload supports archive and publish only")
    entries = []
    for name in dict.fromkeys(names):
        path = safe_member(source, name)
        mime = MIMES.get(path.suffix.lower())
        if mime is None:
            raise UploadNeedsReview("Unsupported recording file type")
        if text_format in {COMBINED_TEXT_FORMAT, NATIVE_TEMPLATE_FORMAT} and stage == "archive" and not mime.startswith(("audio/", "video/")):
            raise UploadNeedsReview("The recording archive accepts only audio and video in the combined document format")
        identity = file_identity(path)
        if identity["size"] > MAX_FILE_BYTES and not (
                allow_large_media and stage == "archive" and mime.startswith(("audio/", "video/"))):
            raise UploadNeedsReview("A recording exceeds Codex's 512 MiB per-file transfer limit; keep it local or configure another transfer method")
        entries.append(dict(name=name, mime_type=mime, **identity))
    return sorted(entries, key=lambda item: item["name"])


def _normalized_text(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def native_document_text(document, identity):
    """Read the connector's native body in order, without trusting prose fields."""
    if document.get("documentId") != identity:
        raise UploadNeedsReview("Google Docs returned a different document")

    def content_text(content):
        if not isinstance(content, list):
            raise UploadNeedsReview("Google Docs did not return its complete document body")
        result = []
        for item in content:
            if not isinstance(item, dict):
                raise UploadNeedsReview("Google Docs returned an unreadable document element")
            paragraph = item.get("paragraph")
            if paragraph is not None:
                elements = paragraph.get("elements")
                if not isinstance(elements, list):
                    raise UploadNeedsReview("Google Docs returned an unreadable paragraph")
                chunks = []
                for element in elements:
                    if "textRun" in element:
                        text = element["textRun"].get("content")
                    elif "dateElement" in element:
                        text = element["dateElement"].get("dateElementProperties", {}).get("displayText")
                    else:
                        # Import produces text runs. Unknown native elements
                        # cannot be silently treated as verified transcript text.
                        text = ""
                    if not isinstance(text, str):
                        raise UploadNeedsReview("Google Docs returned unreadable paragraph text")
                    chunks.append(text)
                result.append("".join(chunks))
            table = item.get("table")
            if table is not None:
                for row in table.get("tableRows", []):
                    for cell in row.get("tableCells", []):
                        result.extend(content_text(cell.get("content")))
        return result

    tabs = document.get("tabs")
    if tabs:
        if not isinstance(tabs, list) or len(tabs) != 1 or not isinstance(tabs[0], dict):
            raise UploadNeedsReview("The combined meeting document has an unexpected tab layout")
        content = tabs[0].get("body", {}).get("content")
    else:
        content = (document.get("body") or {}).get("content")
    return _normalized_text(" ".join(content_text(content)))


class DriveUploader:
    def __init__(self, state, invoke, meetings_root_id, guard=None,
                 large_upload=None, large_upload_preflight=None, account_link_id=None,
                 expected_owner=None):
        if account_link_id is not None and (not isinstance(account_link_id, str)
                or not re.fullmatch(r"link_[A-Za-z0-9_-]{1,200}", account_link_id)):
            raise UploadNeedsReview("Expected a fixed connected Google Drive account link ID")
        if expected_owner is not None and (not isinstance(expected_owner, str)
                or len(expected_owner) > 254 or not expected_owner.isprintable()
                or not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+", expected_owner)):
            raise UploadNeedsReview("Expected the verified Google Drive account email")
        self.state = Path(state).expanduser()
        self.invoke = invoke
        self.root_id = _id(meetings_root_id)
        self.account_link_id = account_link_id
        self.expected_owner = expected_owner
        self.processing = self.promote = self.work_files = None
        self.primary_reads = self.upload_auth = None
        self.read_session = self.read_operation = None
        self.guard = guard or (lambda: None)
        self.large_upload = large_upload
        self.large_upload_preflight = large_upload_preflight
        self._reserved_media_retry = False

    @contextmanager
    def _upload_directory(self, job):
        if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", job):
            raise UploadNeedsReview("Expected a fixed meeting job ID")
        directory = self.state / "results" / job
        if self.processing is not None:
            directory = directory / "processing"
            if directory.is_symlink():
                raise UploadNeedsReview("The Processing journal must be local")
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(directory / "drive-upload.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield directory

    def _media_preparation(self, path, job, source, text_format, files, *, create=False):
        if not path.exists() and not path.is_symlink() and not create:
            return None
        identity = {"job": job, "meetings_root_id": self.root_id, "source": str(source),
                    "account_link_id": self.account_link_id, "owner": self.expected_owner,
                    "text_format": text_format, "files": files}
        if path.exists() or path.is_symlink():
            journal = read_json(path)
            if (not isinstance(journal, dict) or journal.get("schema_version") != 1
                    or journal.get("identity") != identity or not isinstance(journal.get("operations"), dict)):
                raise UploadNeedsReview("The prepared recording or its Drive account changed; review its upload")
            return journal
        journal = {"schema_version": 1, "identity": identity, "operations": {}}
        atomic_json(path, journal)
        return journal

    def prepare_media(self, job, source, text_format):
        """Transfer media prefixes privately. No file is committed before allocation."""
        from .resumable_drive import CHUNK_ALIGNMENT
        if (not self.large_upload or not callable(self.large_upload_preflight)
                or not self.account_link_id or not self.expected_owner
                or text_format not in {COMBINED_TEXT_FORMAT, NATIVE_TEMPLATE_FORMAT}):
            raise UploadNeedsReview("Early media upload requires a verified direct recording connection")
        source = Path(source).expanduser().absolute()
        with self._upload_directory(job) as directory:
            self.guard()
            if (directory / "drive-archive.json").exists():
                # Filing won the race or this is a historical transfer. Its
                # original operation owns any IDs and ambiguous writes.
                return {"prepared_bytes": 0}
            files = inventory(source, "archive", text_format, allow_large_media=True)
            eligible = [file for file in files if file["size"] > CHUNK_ALIGNMENT]
            if not eligible:
                return {"prepared_bytes": 0}
            account = self.large_upload_preflight()
            root = self._folder_metadata(self.root_id)
            owner = self._verify_access(root, self.expected_owner, mime=FOLDER_MIME)
            if (not isinstance(account, dict) or not isinstance(account.get("email"), str)
                    or account["email"].casefold() != owner.casefold()
                    or self.root_id not in self._find("root", root["title"], True)):
                raise UploadNeedsReview("The direct Drive account could not verify its private Meetings root")
            path = directory / PREPARATION_JOURNAL
            journal = self._media_preparation(path, job, source, text_format, files, create=True)
            prepared_bytes = 0
            for file in eligible:
                key = "file:" + file["name"]
                op = journal["operations"].setdefault(key, {})
                result = self.large_upload.upload(
                    source=source / file["name"], file=file, name=file["name"], mime=file["mime_type"],
                    parent=self.root_id, owner=owner, operation=op, prepare_only=True,
                    save=lambda: atomic_json(path, journal), guard=self.guard)
                prepared_bytes += result["prepared_bytes"]
            return {"prepared_bytes": prepared_bytes}

    def _resumable_media(self, stage, file, operation):
        """Pin transport once; never turn an uncertain legacy write into a create."""
        op = operation or {}
        transport = op.get("transport")
        if transport not in (None, "google_drive_resumable", "codex_connector"):
            raise UploadNeedsReview("The saved Drive upload transport is unknown")
        saved = "resumable" in op
        if saved and (transport == "codex_connector" or not isinstance(op["resumable"], dict)
                      or not op["resumable"]):
            raise UploadNeedsReview("The saved resumable upload state needs review")
        if saved and op.get("id") and op["id"] != op["resumable"].get("file_id"):
            raise UploadNeedsReview("The saved upload receipt has a different file ID")
        direct = saved or transport == "google_drive_resumable"
        media = stage == "archive" and file["mime_type"].startswith(("audio/", "video/"))
        if direct:
            if not media or self.large_upload is None:
                raise UploadNeedsReview("The saved media upload requires its direct Drive connection")
            return True
        if (transport == "codex_connector" or op.get("id")
                or op.get("state", "planned") != "planned"):
            return False
        return media and self.large_upload is not None

    def _call(self, name, arguments):
        self.guard()
        return self._invoke(name, arguments)

    @contextmanager
    def verification(self):
        if self.read_session is None:
            yield
            return
        with self.read_session() as read:
            self.read_operation = read
            try:
                yield
            finally:
                self.read_operation = None

    def _invoke(self, name, arguments):
        from .codex_drive_transport import DriveTimeoutError
        try:
            call = self.invoke
            if self.read_operation is not None:
                from .codex_drive_transport import STAGE_READS
                if name in STAGE_READS:
                    call = self.read_operation
            result = call(name, arguments)
        except DriveTimeoutError as error:
            if self._reserved_media_retry and name in {"get_file_metadata", "search", "list_folder"}:
                raise RecoverableUploadError("Drive upload verification timed out; it will retry later") from error
            raise
        if not isinstance(result, dict):
            raise UploadRetryable("Drive returned an unreadable result")
        return result

    def _folder_metadata(self, identity, readers=()):
        # Known, app-created folders expose live ownership, parents and trash
        # status directly. Full sibling listings still require the connector.
        if self.work_files is not None:
            return self.work_files.folder_metadata(identity, readers)
        return self._metadata(identity)

    def _metadata(self, identity):
        result = self._call("get_file_metadata", {"fileId": _id(identity), "fields": METADATA_FIELDS})
        if result.get("id") != identity:
            raise UploadNeedsReview("Drive metadata does not match the requested item")
        return result

    def _verify_access(self, item, owner=None, parent=None, name=None, mime=None, *, reader_emails=()):
        if item.get("current_user_can_share") is not True or item.get("drive_id"):
            raise UploadNeedsReview("Drive destination ownership or privacy could not be verified")
        email = verified_permission_owner(item.get("permissions"), item.get("shared"), owner=owner,
                                          reader_emails=reader_emails)
        if parent is not None and item.get("parent_ids") != [parent]:
            raise UploadNeedsReview("Drive destination moved outside its approved parent")
        if name is not None and item.get("title") != name:
            raise UploadNeedsReview("Drive destination name changed")
        if mime is not None and item.get("mime_type") != mime:
            raise UploadNeedsReview("Drive returned an unexpected file type")
        return email

    def _folder_files(self, parent):
        # Search silently omits some MIME types. Require the whole dedicated folder.
        result = self._call("list_folder", {
            "url": "https://drive.google.com/drive/folders/" + _id(parent), "top_k": 100})
        rows = result.get("files")
        if not isinstance(rows, list):
            raise UploadRetryable("Drive folder listing returned an unreadable result")
        if len(rows) >= 100 or result.get("next_page_token") or result.get("nextPageToken"):
            raise UploadNeedsReview("Drive folder listing may be incomplete; no upload was repeated")
        return rows

    def _recover_template_copy(self, operations, owner, original):
        """Identify a pristine copy only inside this job's two reserved private folders."""
        meeting, stage = operations["meeting"], operations["stage"]
        op = operations["file:native-template"]
        dispatched = op.get("dispatched_at")
        if (any(not part.get("id") or part.get("id") != part.get("reservation")
                or part.get("state") != "verified" for part in (meeting, stage))
                or stage["parent"] != meeting["id"] or stage["name"] != "Notes"
                or stage["id"] != op["parent"] or op.get("state") != "dispatched"
                or op.get("id") or "fill" in op or op.get("transport") != "codex_connector"
                or type(dispatched) not in (int, float) or not 0 < dispatched <= time.time()):
            raise UploadNeedsReview(UNKNOWN_TEMPLATE_DOCUMENT)
        rows = self._folder_files(stage["id"])
        if len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("title") != op["name"]:
            raise UploadNeedsReview(UNKNOWN_TEMPLATE_DOCUMENT)
        item = rows[0]
        identity = _id(item.get("id"))
        created = item.get("created_time")
        if (identity == original["documentId"] or not isinstance(created, str)
                or item.get("modified_time") != created):
            raise UploadNeedsReview(UNKNOWN_TEMPLATE_DOCUMENT)
        try:
            stamp = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if stamp.tzinfo is None or not dispatched <= stamp.timestamp() <= min(
                    time.time(), dispatched + COPY_CONFIRMATION_SECONDS):
                raise ValueError
        except (ValueError, OverflowError, OSError):
            raise UploadNeedsReview(UNKNOWN_TEMPLATE_DOCUMENT) from None
        self._verify(identity, stage["id"], op["name"], owner, DOCUMENT_MIME)
        doc = self._call("get_document", {"document_id": identity})
        revision = doc.get("revisionId")
        if (doc.get("documentId") != identity or doc.get("title") != op["name"]
                or doc.get("created_time") != created or doc.get("modified_time") != created
                or not isinstance(revision, str) or not revision
                or native_template_sha256(doc) != native_template_sha256(original)):
            raise UploadNeedsReview(UNKNOWN_TEMPLATE_DOCUMENT)
        return identity, revision

    def _find(self, parent, name, folder):
        if not folder:
            rows = self._folder_files(parent)
            ids = []
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                    raise UploadRetryable("Drive folder listing returned an unreadable item")
                identity = _id(row.get("id"))
                if row["title"] == name and identity not in ids:
                    ids.append(identity)
            return ids
        query = "trashed = false and '" + _query_text(parent) + "' in parents and name = '" + _query_text(name) + "'"
        if folder:
            query += " and mimeType = '" + FOLDER_MIME + "'"
        arguments = {"special_filter_query_str": query, "best_effort_fetch": False, "topn": 100}
        if folder:
            arguments["item_type"] = "folder"
        ids, tokens = [], set()
        for _ in range(10):
            result = self._call("search", arguments)
            rows = result.get("results")
            if not isinstance(rows, list):
                raise UploadRetryable("Drive search returned an unreadable result")
            for row in rows:
                if not isinstance(row, dict):
                    raise UploadRetryable("Drive search returned an unreadable item")
                identity = _id(row.get("id"))
                if identity not in ids:
                    ids.append(identity)
            token = result.get("next_page_token")
            if not token:
                if len(rows) >= 100:
                    raise UploadNeedsReview("Drive search may be incomplete; no upload was repeated")
                return ids
            if not isinstance(token, str) or token in tokens:
                raise UploadNeedsReview("Drive search pagination did not finish")
            tokens.add(token)
            arguments["page_token"] = token
        raise UploadNeedsReview("Drive search exceeded its bounded page limit")

    def _verify(self, identity, parent, name, owner, mime, size=None, *, reader_emails=()):
        item = self._folder_metadata(identity, reader_emails) if mime == FOLDER_MIME else self._metadata(identity)
        self._verify_access(item, owner, parent, name, mime, reader_emails=reader_emails)
        if size is not None and str(item.get("size")) != str(size):
            raise UploadNeedsReview("Drive file size does not match the local recording")
        return item

    def verify_destination(self, route, owner, current_company=None):
        """Read back every approved folder from root to leaf before writing."""
        from .routing import matches_destination, route_folder_path, route_reader_emails, RoutingError
        try:
            path = route_folder_path(route)
            reader_emails = route_reader_emails(route)
            if current_company is not None:
                if not matches_destination(current_company, route):
                    raise UploadNeedsReview("The configured folder no longer matches the approved destination")
                # Keep the approved name in every journal and document. Only
                # Drive's live metadata and name search use the current name.
                path = current_company.get("drive_folder_path", path)
        except (RoutingError, AttributeError) as error:
            raise UploadNeedsReview("The approved folder path is invalid") from error
        if any(part["drive_folder_id"] == self.root_id for part in path):
            raise UploadNeedsReview("The destination path cannot contain its Meetings root")
        parent, ancestors = self.root_id, {}
        for part in path:
            identity, name = _id(part["drive_folder_id"]), part["name"]
            allowed = reader_emails if identity == route["drive_folder_id"] else ()
            self._verify(identity, parent, name, owner, FOLDER_MIME, reader_emails=allowed)
            if self.work_files is None and identity not in self._find(parent, name, True):
                raise UploadNeedsReview("An approved destination folder is unavailable")
            ancestors[identity] = (parent, name, allowed)
            parent = identity
        return ancestors

    def upload(self, job, stage, source, route, started, meeting_title=None,
               text_format="legacy", document_path=None, document_title=None, document_text=None,
               template_document_id=None, template_sha256=None, template_payload=None,
               meeting_timezone=None, current_company=None):
        self._reserved_media_retry = False
        if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", job):
            raise UploadNeedsReview("Expected a fixed meeting job ID")
        if not isinstance(route, dict) or not isinstance(route.get("company_name"), str):
            raise UploadNeedsReview("An approved company route is required")
        company_id = _id(route.get("drive_folder_id"))
        try:
            date = datetime.fromisoformat(started.replace("Z", "+00:00"))
            if date.tzinfo is None:
                raise ValueError("Missing timezone")
        except (ValueError, AttributeError):
            raise UploadNeedsReview("Meeting start time must be an explicit timestamp")
        source = Path(source).expanduser().absolute()
        template = stage == "publish" and text_format == NATIVE_TEMPLATE_FORMAT
        template_document = None
        if template:
            from quill_workflow.native_template import expected_text, plan_requests, verify_document
            _id(template_document_id)
            if (not isinstance(template_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", template_sha256)
                    or not isinstance(template_payload, dict) or source.is_symlink() or not source.is_dir()):
                raise UploadNeedsReview("Native template settings and payload must be frozen before publishing")
            files = [{"name": "native-template", "mime_type": DOCUMENT_MIME,
                      "payload_sha256": _hash(template_payload)}]
        else:
            files = inventory(source, stage, text_format, document_path,
                              allow_large_media=self.large_upload is not None)
        expected_document = None
        if stage == "publish" and text_format == COMBINED_TEXT_FORMAT:
            if (not isinstance(document_text, list) or not document_text
                    or any(not isinstance(text, str) for text in document_text)):
                raise UploadNeedsReview("Combined document text is required for native readback")
            expected_document = _normalized_text(" ".join(document_text))
            if not expected_document:
                raise UploadNeedsReview("The combined meeting document is empty")
        if expected_document is not None or template:
            if (not isinstance(document_title, str) or not document_title.strip()
                    or len(document_title.encode("utf-8")) > 250
                    or any(unicodedata.category(char).startswith("C") for char in document_title)):
                raise UploadNeedsReview("A bounded combined document title is required")
        proposed_name = _folder_name(date, job, meeting_title, meeting_timezone)
        with self._upload_directory(job) as directory, self.verification():
            seed = self.promote(stage, route, proposed_name) if self.promote else None
            # A promoted tree already has every verified file ID. Never attach
            # an older primary-account upload session to the work account.
            preparation = (self._media_preparation(directory / PREPARATION_JOURNAL, job, source, text_format, files)
                           if stage == "archive" and not seed else None)
            path = directory / ("drive-" + stage + ".json")
            identity = {"job": job, "stage": stage, "idempotency_key": job + ":" + stage,
                        "meetings_root_id": self.root_id, "route": route, "started": started,
                        "files": files, "source": str(source)}
            # Omit the key for legacy jobs: even a null value changes their
            # frozen identity. Account enrollment requires an explicit review.
            if self.account_link_id is not None:
                identity["account_link_id"] = self.account_link_id
            if meeting_timezone is not None:
                identity["meeting_timezone"] = meeting_timezone
            if text_format != "legacy":
                identity["text_format"] = text_format
                if expected_document is not None:
                    identity["document_title"] = document_title
                    identity["document_text_sha256"] = hashlib.sha256(expected_document.encode("utf-8")).hexdigest()
                if template:
                    identity.update(template_document_id=template_document_id,
                                    template_sha256=template_sha256, document_title=document_title)
            signature = _hash(identity)
            meeting_path = directory / "drive-meeting.json"
            meeting = read_json(meeting_path) if meeting_path.exists() else None
            if (meeting is not None
                    and meeting.get("identity", {}).get("account_link_id") != self.account_link_id):
                raise UploadNeedsReview("The meeting's Drive account changed; review its saved account binding")
            if path.exists():
                journal = read_json(path)
                if journal.get("identity", {}).get("account_link_id") != self.account_link_id:
                    raise UploadNeedsReview("The upload's Drive account changed; review its saved account binding")
                if journal.get("identity_sha256") != signature or journal.get("identity") != identity:
                    raise UploadNeedsReview("Upload inputs or destination changed; create an explicit revision")
            else:
                journal = {"schema_version": 1, "identity": identity, "identity_sha256": signature,
                           "owner": None, "operations": seed or {}, "created_at": time.time()}
                atomic_json(path, journal)

            if seed and (set(journal["operations"]) != set(seed) or any(
                    saved.get("id") != seed[key]["id"] for key, saved in journal["operations"].items())):
                raise UploadNeedsReview("The filed item IDs differ from the private Processing inventory")
            # Choose from the durable operation, not just the file's size. Old
            # connector receipts remain verifiable without new credentials.
            direct_files = [file for file in files if self._resumable_media(
                stage, file, journal["operations"].get("file:" + file["name"]))]
            for file in direct_files:
                saved = journal["operations"].get("file:" + file["name"], {}).get("resumable", {})
                if saved.get("file_id"):
                    _id(saved["file_id"])
                    self._reserved_media_retry = True
            direct_account = None
            if direct_files:
                if not callable(self.large_upload_preflight):
                    raise UploadNeedsReview("Direct media uploads require an explicit Drive connection")
                self.guard()
                direct_account = self.large_upload_preflight()
                if (not isinstance(direct_account, dict) or not isinstance(direct_account.get("email"), str)
                        or not direct_account["email"].strip()):
                    raise UploadNeedsReview("The direct Drive account could not be verified")

            meeting_identity = {key: identity[key] for key in ("job", "meetings_root_id", "route", "started")}
            if self.account_link_id is not None:
                meeting_identity["account_link_id"] = self.account_link_id
            if meeting_timezone is not None:
                meeting_identity["meeting_timezone"] = meeting_timezone
            if meeting is not None:
                if meeting.get("identity") != meeting_identity:
                    raise UploadNeedsReview("The meeting folder belongs to a different approved route")
                # Legacy journals used UTC plus the job ID. Preserve that name
                # even if notes gained a descriptive title after their upload.
                folder_name = meeting.get("folder_name", _folder_name(date, job))
            else:
                folder_name = proposed_name
                meeting = {"schema_version": 1, "identity": meeting_identity, "owner": None,
                           "operation": None, "folder_name": folder_name}
                atomic_json(meeting_path, meeting)
            if not isinstance(folder_name, str) or not folder_name or len(folder_name.encode("utf-8")) > 200:
                raise UploadNeedsReview("Saved meeting folder name is invalid")
            meeting["folder_name"] = folder_name
            if meeting["operation"] is not None:
                if seed and meeting["operation"].get("id") != seed["meeting"]["id"]:
                    raise UploadNeedsReview("The saved meeting differs from the Processing folder")
                journal["operations"]["meeting"] = meeting["operation"]

            def save():
                journal["updated_at"] = time.time()
                atomic_json(path, journal)
                meeting["operation"] = journal["operations"].get("meeting")
                meeting["owner"] = journal["owner"]
                atomic_json(meeting_path, meeting)

            def dispatch(operation, tool, arguments):
                # A local guard rejection cannot have sent a Drive request.
                # Persist the intent only after it passes, before any remote I/O.
                self.guard()
                operation.update(state="dispatched", dispatched_at=time.time())
                save()
                try:
                    return self._invoke(tool, arguments)
                except Exception as error:
                    if getattr(error, "outcome_unknown", True) is False:
                        operation["state"] = "planned"
                        save()
                    raise

            self.guard()
            root = self._folder_metadata(self.root_id)
            owner = self._verify_access(root, meeting["owner"] or journal["owner"], mime=FOLDER_MIME)
            if self.expected_owner is not None and owner.casefold() != self.expected_owner.casefold():
                raise UploadNeedsReview("The Meetings folder owner differs from the verified Google Drive account")
            if direct_account and direct_account["email"].casefold() != owner.casefold():
                raise UploadNeedsReview("The direct Drive account must match the approved Meetings folder owner")
            # Search filters verify liveness because normalized metadata omits
            # Google's `trashed` field. Root was explicitly created in My Drive.
            if self.root_id not in self._find("root", root["title"], True):
                raise UploadNeedsReview("The approved Meetings root is unavailable")
            ancestors = self.verify_destination(route, owner, current_company)
            reader_emails = ancestors[company_id][2]
            journal["owner"] = owner
            save()

            if template:
                template_info = self._metadata(template_document_id)
                self._verify_access(template_info, owner, mime=DOCUMENT_MIME)
                template_document = self._call("get_document", {"document_id": template_document_id})
                if (template_document.get("documentId") != template_document_id
                        or not matches_native_template_hash(template_document, template_sha256)):
                    raise UploadNeedsReview("The saved native template changed; create an explicit template revision")
                try:
                    # Validate every placeholder and the complete payload before
                    # creating even the destination folders.
                    expected_document = expected_text(template_document, template_payload)
                    plan_requests(template_document, template_payload)
                except ValueError as error:
                    raise UploadNeedsReview(str(error)) from error

            def validate_ancestors():
                self.guard()
                checks = self.work_files or self.primary_reads
                if checks is not None:
                    # Only paired jobs have a verified direct reader. Resolve every
                    # ancestor afresh at the same boundaries as the serial checks.
                    checks.verify_path(self.root_id, ancestors)
                    return
                self._verify_access(self._folder_metadata(self.root_id), owner, mime=FOLDER_MIME)
                for identity, (parent, name, allowed) in ancestors.items():
                    self._verify(identity, parent, name, owner, FOLDER_MIME, reader_emails=allowed)

            def fill_template(known, op):
                """A saved copy ID precedes edits; unknown edits are read back."""
                current = self._call("get_document", {"document_id": known})
                if current.get("documentId") != known:
                    raise UploadNeedsReview("Native template copy readback returned a different document")
                fill = op.get("fill")
                if fill:
                    try:
                        if verify_document(current, template_payload, fill["template_document"]) is not True:
                            raise ValueError("Native document verifier did not confirm completion")
                    except ValueError:
                        if (fill.get("state") in {"acknowledged", "verified"}
                                or current.get("revisionId") != fill.get("revision")):
                            raise UploadNeedsReview("The copied meeting document changed during editing; review its saved copy")
                    else:
                        fill.update(state="verified", verified_at=time.time(), reconciled=fill.get("state") == "dispatched")
                        save()
                        return
                else:
                    revision = current.get("revisionId")
                    if not isinstance(revision, str) or not revision:
                        raise UploadNeedsReview("Native template editing requires the copied document revision")
                    if "recovered_revision" in op and revision != op["recovered_revision"]:
                        raise UploadNeedsReview("The recovered document changed before editing. Review its saved copy.")
                    if native_template_sha256(current) != native_template_sha256(template_document):
                        raise UploadNeedsReview("The native copy differs from the frozen template; review its saved copy")
                    try:
                        requests = plan_requests(current, template_payload)
                        if expected_text(current, template_payload) != expected_document:
                            raise ValueError("The native copy no longer matches the frozen template")
                    except ValueError as error:
                        raise UploadNeedsReview(str(error)) from error
                    # Keep the approved original for readback and sharing checks.
                    # Its saved fingerprint can include its own Drive timestamps.
                    fill = {"state": "planned", "revision": revision, "requests": requests,
                            "template_document": template_document}
                    op["fill"] = fill
                    save()
                validate_ancestors()
                self._verify(known, op["parent"], op["name"], owner, DOCUMENT_MIME,
                             reader_emails=reader_emails)
                dispatch(fill, "batch_update_document", {"document_id": known, "requests": fill["requests"],
                             "write_control": {"requiredRevisionId": fill["revision"]}})
                fill.update(state="acknowledged", acknowledged_at=time.time())
                save()
                actual = self._call("get_document", {"document_id": known})
                if actual.get("documentId") != known:
                    raise UploadNeedsReview("Native meeting document readback returned a different document")
                try:
                    if verify_document(actual, template_payload, fill["template_document"]) is not True:
                        raise ValueError("Native document verifier did not confirm completion")
                except ValueError as error:
                    raise UploadNeedsReview("Native meeting document readback failed: " + str(error)) from error
                fill.update(state="verified", verified_at=time.time())
                save()

            def ensure(key, parent, name, mime, file=None):
                if file and preparation and key not in journal["operations"]:
                    prepared = preparation["operations"].get(key, {}).get("resumable")
                    if prepared:
                        # Move ownership of this reserved ID and its current
                        # session to the route-bound archive journal before I/O.
                        journal["operations"][key] = {
                            "state": "dispatched", "name": name, "parent": parent,
                            "transport": "google_drive_resumable", "staging_parent": self.root_id,
                            "resumable": prepared}
                        save()
                op = journal["operations"].setdefault(key, {"state": "planned", "name": name, "parent": parent})
                if op["name"] != name or op["parent"] != parent:
                    raise UploadNeedsReview("Saved upload operation no longer matches its destination")
                # A readable title can belong to another job with the same
                # start time. A name match cannot prove ownership after a lost
                # response; only legacy names include the complete job ID.
                native_doc = mime == DOCUMENT_MIME
                needs_remote_id = native_doc or key == "meeting" and folder_name != _folder_name(date, job)
                unknown_message = (UNKNOWN_TEMPLATE_DOCUMENT if native_doc and template else
                                   UNKNOWN_DOCUMENT if native_doc else UNKNOWN_MEETING_FOLDER)
                private_copy = (native_doc and template and self.processing is not None
                                and self.processing is self.work_files and self.account_link_id
                                and self.expected_owner and not reader_emails and not seed
                                and route.get("company_id") == "quill-processing")
                # Validate parent before every mutation, including inherited
                # access. No operation can change permissions or delete files.
                validate_ancestors()
                if private_copy and op["state"] == "planned" and not op.get("id"):
                    if self._folder_files(parent):
                        raise UploadNeedsReview("The private Notes folder contains unexpected items")
                    ids = []
                else:
                    ids = self._find(parent, name, mime == FOLDER_MIME)
                if len(ids) > 1:
                    raise UploadNeedsReview("Multiple matching Drive items need review; no duplicate was created")
                if self.processing is not None and mime == FOLDER_MIME and not op.get("id"):
                    if reader_emails:
                        raise UploadNeedsReview("Processing requires an owner-only destination")
                    if not op.get("reservation"):
                        if ids or op["state"] != "planned":
                            raise UploadNeedsReview("An unexpected Processing folder already exists")
                        op["reservation"] = self.processing.reserve()
                        op["state"] = "dispatched"
                        save()
                    reserved = _id(op["reservation"])
                    if ids and ids != [reserved]:
                        raise UploadNeedsReview("An unexpected Processing folder already exists")
                    validate_ancestors()
                    self.processing.create_folder(reserved, name, parent)
                    op.update(id=reserved, state="acknowledged", acknowledged_at=time.time())
                    save()
                    ids = [reserved]
                direct = file is not None and self._resumable_media(stage, file, op)
                changed = False
                if file and "transport" not in op:
                    op["transport"] = "google_drive_resumable" if direct else "codex_connector"
                    changed = True
                if direct and op.get("state") == "planned":
                    # Older versions do not understand the transport marker.
                    # Their uncertain-write guard must also stop a fresh upload
                    # if this source is rolled back during a partial transfer.
                    op.update(state="dispatched", dispatched_at=time.time())
                    changed = True
                if changed:
                    save()  # Persist before dispatch, even before reserving an ID.
                if direct:
                    from .google_drive_auth import DriveAuthRetryable
                    # This provider owns its saved ID/session. A lost response
                    # must resume that exact operation, never adopt a name match.
                    saved = op.get("resumable", {})
                    reserved = saved.get("file_id") if isinstance(saved, dict) else None
                    if ids and ids != [reserved]:
                        raise UploadNeedsReview("A matching Drive item is not owned by this resumable upload")
                    staged = {}
                    if "staging_parent" in op:
                        if op["staging_parent"] != self.root_id:
                            raise UploadNeedsReview("The prepared media no longer matches the private Meetings root")
                        staged = {"staging_parent": self.root_id, "before_filing": validate_ancestors}
                    try:
                        validate_ancestors()
                        result = self.large_upload.upload(
                            source=source / file["name"], file=file, parent=parent,
                            name=name, mime=mime, owner=owner, operation=op,
                            save=save, guard=self.guard, **staged,
                            **({"reader_emails": reader_emails} if reader_emails else {}))
                    except (UploadRetryable, DriveAuthRetryable) as error:
                        saved = op.get("resumable")
                        if isinstance(saved, dict) and saved.get("file_id"):
                            _id(saved["file_id"])
                            # Only this reserved-ID operation can keep retrying
                            # through a prolonged outage without a new create.
                            raise RecoverableUploadError(str(error)) from error
                        raise
                    if not isinstance(result, dict) or result.get("success") is not True:
                        raise UploadRetryable("Resumable upload returned no verified completion")
                    known = _id(result.get("id"))
                    self._reserved_media_retry = True
                    item = self._verify(known, parent, name, owner, mime, file["size"],
                                        reader_emails=reader_emails)
                    op.update(id=known, state="verified", verified_at=time.time(),
                              url=item.get("url"), verification="metadata_and_checksum")
                    save()
                    return known, item
                known = op.get("id")
                if known:
                    if ids != [known]:
                        raise UploadNeedsReview("Previously uploaded Drive item moved, changed name, or is unavailable")
                elif op["state"] == "dispatched":
                    if private_copy:
                        known, revision = self._recover_template_copy(journal["operations"], owner, template_document)
                        if ids != [known]:
                            raise UploadNeedsReview(unknown_message)
                        op.update(state="acknowledged", recovered_revision=revision)
                    elif needs_remote_id:
                        raise UploadNeedsReview(unknown_message)
                    elif not ids:
                        if key == "stage":
                            raise UploadRetryable(
                                f'Drive has not confirmed the "{name}" folder. After automatic retries finish, '
                                f'check the meeting folder at https://drive.google.com/drive/folders/{parent}. '
                                f'If "{name}" is missing, create it there, then retry this meeting.')
                        raise UploadRetryable("Waiting to confirm a previous Drive write; it will not be blindly repeated")
                    else:
                        known = ids[0]
                    op.update(id=known, reconciled=True)
                    save()
                elif ids:
                    raise UploadNeedsReview("A matching Drive item exists without this upload's receipt")
                else:
                    arguments = {"name": name, "parent_folder": parent}
                    tool = "create_folder"
                    if file:
                        if template and native_doc:
                            arguments = {"url": "https://docs.google.com/document/d/" + template_document_id + "/edit",
                                         "new_title": name, "parent_folder": parent}
                            tool = "copy_file"
                        elif file_identity(source / file["name"]) != {key: file[key] for key in ("size", "sha256")}:
                            raise UploadNeedsReview("Local file changed before upload")
                        elif native_doc:
                            arguments = {"source_file": str(source / file["name"]), "title": name,
                                         "parent_folder_id": parent, "upload_mode": "native_google_docs"}
                            tool = "import_document"
                        else:
                            arguments = {"file_uri": str(source / file["name"]), "file_name": name,
                                         "mime_type": mime, "parent_folder_id": parent}
                            tool = "upload_file"
                    # Searches and hashing can take time. Check the chain again
                    # immediately before dispatching the mutation.
                    validate_ancestors()
                    try:
                        result = dispatch(op, tool, arguments)
                    except Exception as error:
                        if private_copy and op["state"] == "dispatched":
                            raise _PendingTemplateCopy("Waiting to verify the private Processing document") from error
                        if needs_remote_id and op["state"] == "dispatched":
                            raise UploadNeedsReview(unknown_message) from error
                        raise
                    if result.get("success") is not True or not result.get("id"):
                        if private_copy:
                            raise _PendingTemplateCopy("Waiting to verify the private Processing document")
                        if needs_remote_id:
                            raise UploadNeedsReview(unknown_message)
                        raise UploadRetryable("Drive write returned no confirmed file identity")
                    known = _id(result["id"])
                    op.update(id=known, state="acknowledged", acknowledged_at=time.time())
                    save()
                    if file and not template and file_identity(source / file["name"]) != {key: file[key] for key in ("size", "sha256")}:
                        raise UploadNeedsReview("Local source changed during upload; its Drive copy needs review")
                item = self._verify(known, parent, name, owner, mime, file["size"] if file and not native_doc else None,
                                    reader_emails=reader_emails)
                verification = "metadata"
                if native_doc and template:
                    fill_template(known, op)
                    item = self._verify(known, parent, name, owner, mime, reader_emails=reader_emails)
                    verification = "metadata_and_template_content"
                elif native_doc:
                    actual = native_document_text(self._call("get_document", {"document_id": known}), known)
                    if actual != expected_document:
                        raise UploadNeedsReview("Google Docs readback does not match the complete notes and transcript")
                    verification = "metadata_and_document_text"
                op.update(state="verified", verified_at=time.time(), url=item.get("url"), verification=verification)
                save()
                return known, item

            meeting_id, meeting_info = ensure("meeting", company_id, folder_name, FOLDER_MIME)
            ancestors[meeting_id] = (company_id, folder_name, reader_emails)
            label = "Recordings" if stage == "archive" else "Notes"
            stage_id, stage_info = ensure("stage", meeting_id, label, FOLDER_MIME)
            ancestors[stage_id] = (meeting_id, label, reader_emails)
            uploaded = []
            for file in files:
                remote_name = document_title if file["mime_type"] == DOCUMENT_MIME else file["name"]
                identity, item = ensure("file:" + file["name"], stage_id, remote_name, file["mime_type"], file)
                uploaded.append(dict(file, id=identity, url=item.get("url"),
                                     verification=journal["operations"]["file:" + file["name"]]["verification"],
                                     reconciled=journal["operations"]["file:" + file["name"]].get("reconciled", False)))
            self.guard()
            validate_ancestors()
            receipt = {"job": job, "stage": stage, "idempotency_key": job + ":" + stage,
                       "destination": stage_info.get("url") or stage_id, "folder_id": stage_id,
                       "meeting_folder_id": meeting_id, "meeting_folder_name": folder_name,
                       "meeting_folder_url": meeting_info.get("url"),
                       "files": uploaded, "verification": "metadata_and_template_content" if template else "metadata_and_document_text" if expected_document is not None else "per_file" if direct_files else "metadata",
                       "verified_at": time.time()}
            journal["receipt"] = receipt
            save()
            return receipt
