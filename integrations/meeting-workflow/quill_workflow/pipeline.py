"""Durable, resumable post-recording pipeline; never scans old recordings."""
import hashlib
import fcntl
from contextlib import ExitStack, contextmanager
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time

from quill_workflow import inference
from quill_workflow.routing import (RoutingError, RoutingReviews, decode_transcript, freeze_companies,
                                    matches_destination, preserves_company_map, transcript_identity, validate_companies)
from quill_workflow.meeting_title import meeting_participants, meeting_title
from quill_workflow.meeting_dates import recording_timezone
from quill_workflow.recording_safety import (FILENAME, RecordingSafetyHold, ProcessingCancelled, check_cancellation,
                                             processing_safety, read_safety, require_approved)

STAGES = ("archive", "notes", "publish")
ALL_STAGES = STAGES + ("route",)
PREPARE_MEDIA = "prepare_media"
INBOX = {"processing_media": "archive", "processing_notes": "publish"}
QUEUE_STAGES = (*ALL_STAGES, PREPARE_MEDIA, *INBOX)
WAITING_TRANSCRIPT = "Transcribing on this Mac"
NO_TRANSCRIPT = "No transcript is available; transcription approval is required"
MAX_ATTEMPTS = 6
SCHEMA = """
CREATE TABLE IF NOT EXISTS local_deletions (job TEXT PRIMARY KEY, record TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS processing_cancellations (
 job TEXT PRIMARY KEY, device INTEGER NOT NULL, inode INTEGER NOT NULL, started TEXT NOT NULL, session_id TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
 id TEXT PRIMARY KEY, session TEXT NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recording_handoffs (
 job TEXT PRIMARY KEY REFERENCES jobs(id), path TEXT NOT NULL, device INTEGER NOT NULL,
 inode INTEGER NOT NULL, started TEXT NOT NULL, settled INTEGER NOT NULL,
 UNIQUE(path,device,inode,started)
);
CREATE TABLE IF NOT EXISTS tasks (
 job TEXT NOT NULL REFERENCES jobs(id), stage TEXT NOT NULL,
 status TEXT NOT NULL, settings TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt REAL NOT NULL DEFAULT 0, error TEXT, receipt TEXT,
 PRIMARY KEY(job, stage)
);
CREATE TABLE IF NOT EXISTS recording_safety_bindings (
 job TEXT PRIMARY KEY REFERENCES jobs(id), session_id TEXT,
 device INTEGER NOT NULL, inode INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS recording_identities (
 job TEXT PRIMARY KEY REFERENCES jobs(id), identity TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_names (
 job TEXT PRIMARY KEY REFERENCES jobs(id), settings TEXT NOT NULL,
 destination TEXT, device INTEGER NOT NULL, inode INTEGER NOT NULL,
 status TEXT NOT NULL, error TEXT
);
CREATE TABLE IF NOT EXISTS local_title_labels (
 job TEXT PRIMARY KEY REFERENCES local_names(job), title TEXT NOT NULL, meeting_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_name_aliases (
 job TEXT NOT NULL REFERENCES jobs(id), path TEXT NOT NULL,
 PRIMARY KEY(job,path)
);
"""


class WorkflowError(Exception):
    pass


class ModelFailure(WorkflowError):
    """The model failed or its answer was rejected before publication."""


class RecoverableUploadError(WorkflowError):
    """Transient media failure with a durable, validated reserved Drive file ID.

    Only the resumable upload boundary can establish that another attempt will
    continue the same remote file. Other connector errors keep their retry cap.
    """


class NeedsConfiguration(WorkflowError):
    pass


@contextmanager
def atomic_output(path, mode):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".quill-", dir=path.parent)
    try:
        with os.fdopen(fd, mode) as handle:
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def atomic_json(path, data):
    with atomic_output(path, "w") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False, allow_nan=False)
        handle.write("\n")


def read_json(path, limit=20_000_000):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise WorkflowError("Expected a bounded, regular JSON file: " + path.name)
    try:
        with path.open() as handle:
            return json.load(handle)
    except (ValueError, OSError) as error:
        raise WorkflowError("Cannot read " + path.name) from error


def load_config(path):
    if not Path(path).exists():
        return {"recordings_root": str(Path.home() / "Recordings")}
    config = read_json(path, 100_000)
    if not isinstance(config, dict):
        raise WorkflowError("Workflow config must be an object")
    for stage in ALL_STAGES:
        settings = config.get(stage, {})
        if not isinstance(settings, dict) or not isinstance(settings.get("enabled", False), bool):
            raise WorkflowError(stage + " settings must contain a boolean enabled value")
    if "route" in config:
        route_settings(config["route"])
    if "title_owner_names" in config.get("notes", {}):
        from .title_participants import validate_guest_names
        try:
            validate_guest_names(config["notes"]["title_owner_names"])
        except ValueError as error:
            raise WorkflowError("notes.title_owner_names must contain up to eight distinct person names") from error
    automatic_calendar_suggestions_since(config)
    from quill_workflow.local_naming import enabled
    enabled(config)
    return config


def automatic_calendar_suggestions_since(config):
    """Return the explicit activation boundary, never an inferred backfill date."""
    settings = config.get("sharing", {})
    if not isinstance(settings, dict):
        raise WorkflowError("sharing settings must be an object")
    enabled = settings.get("automatic_calendar_suggestions", False)
    if type(enabled) is not bool:
        raise WorkflowError("sharing.automatic_calendar_suggestions must be a boolean")
    since = settings.get("automatic_calendar_suggestions_since")
    if since is not None and (type(since) not in (int, float) or not math.isfinite(since) or since <= 0):
        raise WorkflowError("Automatic calendar suggestions need a positive finite activation timestamp")
    if enabled and since is None:
        raise WorkflowError("Set an explicit activation timestamp before enabling automatic calendar suggestions")
    return float(since) if enabled else None


def route_settings(settings):
    """Validate current destinations and their explicitly registered former names."""
    try:
        companies = validate_companies(settings.get("companies"))
        # Store rename history separately on disk so an older worker already
        # uploading another meeting can still read its unchanged settings.
        if "previous_drive_folder_names" in settings:
            history = settings["previous_drive_folder_names"]
            if not isinstance(history, dict) or set(history) - {c["drive_folder_id"] for c in companies}:
                raise RoutingError("Previous folder names must reference a configured Drive folder ID")
            for c in companies:
                if c["drive_folder_id"] in history:
                    c["previous_folder_names"] = history[c["drive_folder_id"]]
            companies = validate_companies(companies)
    except RoutingError as error:
        raise NeedsConfiguration(str(error)) from error
    if type(settings.get("review_required", True)) is not bool:
        raise WorkflowError("route.review_required must be a boolean")
    if type(settings.get("auto_file_explicit_companies", False)) is not bool:
        raise WorkflowError("route.auto_file_explicit_companies must be a boolean")
    result = dict(settings, companies=companies, review_required=settings.get("review_required", True),
                  auto_file_explicit_companies=settings.get("auto_file_explicit_companies", False))
    result.pop("previous_drive_folder_names", None)
    return result


def large_files_configured(settings, stage):
    value = settings.get("large_files")
    if value is None:
        return True
    return (stage == "archive" and isinstance(value, dict)
            and set(value) == {"type", "credentials_file"}
            and value.get("type") == "google_drive_resumable"
            and isinstance(value.get("credentials_file"), str)
            and Path(value["credentials_file"]).is_absolute())


def configured(settings, stage):
    if settings.get("enabled") is not True:
        return False
    if stage in INBOX:
        return (bool(settings.get("drive_processing")) and settings.get("drive_key") == "secondary"
                and configured(settings, INBOX[stage]))
    if stage == PREPARE_MEDIA:
        return (settings.get("type") == "codex_drive" and bool(settings.get("large_files"))
                and settings.get("text_format") in ("combined_google_doc_v1", "native_template_google_doc_v1")
                and configured(settings, "archive"))
    if settings.get("type") == "codex_drive":
        root = settings.get("meetings_root_id")
        return (stage in ("archive", "publish") and isinstance(root, str)
                and re.fullmatch(r"[A-Za-z0-9_-]{10,200}", root) is not None
                and ("codex" not in settings or isinstance(settings["codex"], str)
                     and bool(settings["codex"].strip()))
                and (settings.get("model") is None or isinstance(settings["model"], str)
                     and bool(settings["model"].strip()))
                and (isinstance(settings.get("account_link_id"), str)
                     and re.fullmatch(r"link_[A-Za-z0-9_-]{1,200}", settings["account_link_id"]) is not None)
                and settings.get("text_format", "legacy") in ("legacy", "combined_google_doc_v1", "native_template_google_doc_v1")
                and (settings.get("text_format") != "native_template_google_doc_v1" or stage != "publish"
                     or isinstance(settings.get("template_document_id"), str)
                     and re.fullmatch(r"[A-Za-z0-9_-]{10,200}", settings["template_document_id"]) is not None
                     and isinstance(settings.get("template_sha256"), str)
                     and re.fullmatch(r"[a-f0-9]{64}", settings["template_sha256"]) is not None)
                and settings.get("notes_layout", "sources") in ("sources", "clean")
                and large_files_configured(settings, stage)
                and ("document_timezone" not in settings
                     or isinstance(settings["document_timezone"], str)
                     and bool(settings["document_timezone"].strip())))
    if settings.get("type") == "rclone" and stage in ("archive", "publish"):
        return bool(settings.get("remote") and settings.get("folder"))
    command = settings.get("command")
    return (isinstance(command, list) and bool(command)
            and all(isinstance(part, str) and part for part in command))


def safe_member(directory, name):
    if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
        raise WorkflowError("Session members must be plain filenames")
    path = directory / name
    if path.is_symlink() or not path.is_file() or path.stat().st_size == 0:
        raise WorkflowError("Missing, empty, or linked session file: " + name)
    return path


def _transcript_bytes(path):
    """Validate and hash the same bounded file even if an input is replaced."""
    safe_member(path.parent, path.name)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        return handle.read(20_000_001)


def optional_speaker_timeline(session, metadata):
    """Ignore missing/invalid optional UI evidence, keeping ordinary notes usable."""
    if metadata.get("speaker_activity_file") != "speaker-activity.json":
        return None
    try:
        from .meeting_context import meeting_context
        from .speaker_timeline import validate_timeline
        context = meeting_context(metadata.get("meeting_context"))
        timeline = validate_timeline(read_json(safe_member(session, "speaker-activity.json"), 10_000_000))
        if any(timeline[key] != context[key] for key in ("provider", "key")):
            return None
        return timeline
    except (ValueError, OSError, WorkflowError):
        return None


def snapshot_session(session, recordings_root, destination, *, include_transcript=True):
    """Copy only explicitly completed session files; leave originals untouched."""
    raw = Path(session).expanduser()
    if raw.is_symlink():
        raise WorkflowError("A session cannot be a symlink")
    session = raw.resolve(strict=True)
    root = Path(recordings_root).expanduser().resolve(strict=True)
    if session.parent != root or not session.is_dir():
        raise WorkflowError("Session must be a direct child of the configured recordings root")
    processing_safety(session)
    metadata = read_json(safe_member(session, "meta.json"), 100_000)
    if not isinstance(metadata, dict) or not metadata.get("ended") or not metadata.get("started"):
        raise WorkflowError("Session has no completed recording metadata")
    files = metadata.get("files")
    if not isinstance(files, dict) or not files.get("mic") or not files.get("system"):
        raise WorkflowError("Both microphone and system tracks must be finalized")
    names = ["meta.json", files["mic"], files["system"]]
    # Optional video must be finalized and copied into this same session first.
    if files.get("screen"):
        names.append(files["screen"])
    if include_transcript:
        for name in ("transcript.json", "transcript.md"):
            if (session / name).exists():
                names.append(name)
    if optional_speaker_timeline(session, metadata) is not None:
        names.append("speaker-activity.json")
    members = [safe_member(session, name) for name in dict.fromkeys(names)]
    destination.mkdir(parents=True, exist_ok=False)
    manifest = {}
    for member in members:
        processing_safety(session)
        before = member.stat()
        digest = hashlib.sha256()
        # O_NOFOLLOW closes the symlink race between checking and opening.
        fd = os.open(member, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as source, (destination / member.name).open("xb") as target:
            if os.fstat(source.fileno()).st_ino != before.st_ino:
                raise WorkflowError("Session changed while being queued")
            while True:
                check_cancellation(session)
                block = source.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
                target.write(block)
            target.flush()
            os.fsync(target.fileno())
            after = os.fstat(source.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise WorkflowError("Session is still changing; queue after finalization")
        manifest[member.name] = {"sha256": digest.hexdigest(), "size": before.st_size}
    processing_safety(session)
    atomic_json(destination / "manifest.json", manifest)
    return session, manifest


class Queue:
    def __init__(self, state):
        self.state = Path(state).expanduser().resolve()
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.state / "jobs.sqlite3", timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def require_processing(self, job):
        """Check the live original, following only recorded local-name moves."""
        if self.db.execute("SELECT 1 FROM local_deletions WHERE job=?", (job,)).fetchone():
            raise RecordingSafetyHold("This local meeting was deleted; processing stays stopped")
        if self.db.execute("SELECT 1 FROM processing_cancellations WHERE job=?", (job,)).fetchone():
            raise ProcessingCancelled("Processing cancelled; local files are kept")
        from quill_workflow.local_naming import session_path
        from quill_workflow.recording_identity import remember_identity, verify_directory
        try:
            session = session_path(self, job)
        except (WorkflowError, OSError) as error:
            # A missing or changed named folder blocks this meeting, not every
            # later completion when the worker reconciles its saved queue.
            # Keep the original identity binding; never silently trust a new one.
            raise RecordingSafetyHold("Original recording location needs review: " + str(error)) from error
        check_cancellation(session)
        binding = self.db.execute("SELECT * FROM recording_safety_bindings WHERE job=?", (job,)).fetchone()
        marker_exists = os.path.lexists(session / FILENAME)
        if binding or marker_exists:
            if session.is_symlink() or not session.is_dir():
                raise RecordingSafetyHold("Original recording is unavailable; processing stays local")
            identity = session.stat()
            if binding:
                identity = verify_directory(self, job, session, binding["device"], binding["inode"])
            # Remember presence even if the journal is malformed or not yet
            # approved. Deleting it later must not create a legacy exemption.
            if not binding:
                active_transaction = self.db.in_transaction
                self.db.execute("INSERT INTO recording_safety_bindings VALUES (?,NULL,?,?)",
                                (job, identity.st_dev, identity.st_ino))
                if not active_transaction:
                    self.db.commit()
            data = read_safety(session, required=True,
                               expected_session_id=binding["session_id"] if binding else None, require_approval=False)
            if not binding or binding["session_id"] is None:
                active_transaction = self.db.in_transaction
                self.db.execute("UPDATE recording_safety_bindings SET session_id=? WHERE job=?",
                                (data["session_id"], job))
                if not active_transaction:
                    self.db.commit()
            require_approved(data, session)
            try:
                remember_identity(self, job, session, data)
            except (WorkflowError, OSError, ValueError, TypeError) as error:
                raise RecordingSafetyHold("Original recording identity needs review: " + str(error)) from error
            return data
        return None

    def stop_remaining(self, job):
        """Caller owns the transaction. Completed receipts and upload journals stay intact."""
        self.db.execute("UPDATE tasks SET status='cancelled',error='Processing cancelled',next_attempt=0 "
                        "WHERE job=? AND status NOT IN ('succeeded','deleted','cancelled')", (job,))
        self.db.execute("UPDATE local_names SET status='cancelled',error=NULL WHERE job=? "
                        "AND status IN ('pending','planned','retry')", (job,))

    def reconcile_safety(self):
        """Withdraw queued work, or resume only this distinct safety hold."""
        jobs = self.db.execute("SELECT DISTINCT job FROM tasks WHERE status IN ('pending','retry','safety_held')").fetchall()
        for row in jobs:
            try:
                self.require_processing(row["job"])
            except ProcessingCancelled:
                with self.db:
                    self.stop_remaining(row["job"])
            except RecordingSafetyHold as error:
                with self.db:
                    self.db.execute("UPDATE tasks SET status='safety_held',error=? WHERE job=? "
                                    "AND status IN ('pending','retry','safety_held')", (str(error), row["job"]))
            else:
                with self.db:
                    self.db.execute("UPDATE tasks SET status='retry',error=NULL WHERE job=? AND status='safety_held'",
                                    (row["job"],))

    def enqueue(self, session, config, now=None, *, recording_ready=False, handoff=False):
        from quill_workflow.local_deletion import MARKER
        if os.path.lexists(Path(session).expanduser() / MARKER):
            raise WorkflowError("This local meeting was deleted; completion cannot enqueue it again")
        processing_safety(Path(session).expanduser())
        # Relocation and repeated hooks share the same database lock. Keep it
        # through snapshotting so a completed folder cannot move mid-copy.
        from quill_workflow.local_naming import relocated_job
        self.db.execute("BEGIN IMMEDIATE")
        try:
            previous = None
            if (self.state / "cloud").is_dir():
                from .cloud_review import previous as archived_job
                safety = processing_safety(Path(session).expanduser())
                previous = archived_job(self, (safety or {}).get("session_id"))
            previous = previous or relocated_job(
                self, session, config.get("recordings_root", str(Path.home() / "Recordings")))
            if previous:
                self.db.rollback()
                return previous
            info = Path(session).expanduser().stat()
            source = Path(session).expanduser()
            safety = processing_safety(source)
            candidates = self.db.execute("SELECT started,session_id FROM processing_cancellations "
                                         "WHERE (device=? AND inode=?) OR session_id=?",
                                         (info.st_dev, info.st_ino, (safety or {}).get("session_id"))).fetchall()
            if candidates:
                started = read_json(safe_member(source, "meta.json"), 100_000).get("started")
                if any(row["started"] == started and row["session_id"] == (safety or {}).get("session_id")
                       for row in candidates):
                    raise ProcessingCancelled("Processing cancelled; this meeting cannot be queued again")
            for row in self.db.execute("SELECT record FROM local_deletions"):
                tree = json.loads(row[0])["snapshot"]["trees"][0]
                if (info.st_dev, info.st_ino) == (tree["device"], tree["inode"]):
                    raise WorkflowError("This local meeting is being deleted; completion cannot enqueue it again")
            binding = None
            bound = self.db.execute("SELECT 1 FROM recording_handoffs WHERE path=? LIMIT 1", (str(source.resolve()),)).fetchone()
            if recording_ready or handoff or bound:
                if source.is_symlink() or source.resolve().parent != Path(config.get(
                        "recordings_root", str(Path.home() / "Recordings"))).expanduser().resolve():
                    raise WorkflowError("Expected a recording in the configured root")
                meta = read_json(safe_member(source, "meta.json"), 100_000)
                started = meta.get("started") if isinstance(meta, dict) else None
                if not isinstance(started, str) or not started:
                    raise WorkflowError("Expected completed recording metadata")
                binding = (str(source.resolve()), info.st_dev, info.st_ino, started)
                saved = self.db.execute("SELECT job,settled FROM recording_handoffs WHERE path=? "
                                        "AND device=? AND inode=? AND started=?", binding).fetchone()
                if saved is None and bound and safety:
                    from quill_workflow.recording_identity import verify_directory
                    candidates = self.db.execute(
                        "SELECT h.job,h.settled,h.device,h.inode FROM recording_handoffs h "
                        "JOIN recording_safety_bindings b ON b.job=h.job WHERE h.path=? AND h.started=? "
                        "AND b.session_id=? COLLATE NOCASE", (binding[0], started, safety["session_id"])).fetchall()
                    if len(candidates) > 1:
                        raise WorkflowError("Ambiguous recording handoff after remount; review is required")
                    if candidates:
                        saved = candidates[0]
                        verified = verify_directory(self, saved["job"], source, saved["device"], saved["inode"])
                        self.db.execute("UPDATE recording_handoffs SET device=? WHERE job=?", (verified.st_dev, saved["job"]))
                if saved:
                    self.require_processing(saved["job"])
                    if not recording_ready and not saved["settled"]:
                        self._finish_handoff(saved["job"], source, config)
                    self.db.commit()
                    return saved["job"]
                if not handoff and not recording_ready:
                    binding = None
                if recording_ready and config.get("route", {}).get("enabled") is not True:
                    self.db.rollback()
                    return None
            return self._enqueue_locked(session, config, now, binding, recording_ready)
        except BaseException:
            self.db.rollback()
            raise

    def _enqueue_locked(self, session, config, now=None, binding=None, recording_ready=False):
        now = time.time() if now is None else now
        from .drive_destinations import new_job
        setup_issue = None
        inbox = None
        try:
            original = config
            config = new_job(original)
            if config.get("archive", {}).get("drive_processing") and config["route"].get("enabled"):
                from .drive_destinations import OTHER, project
                inbox = project(original, OTHER)
        except NeedsConfiguration as error:
            # A damaged destination map may never fall back to the primary Drive.
            # Keep the immutable snapshot and local processing available.
            setup_issue = str(error)
        routing = route_settings(config["route"]) if "route" in config else None
        if routing is not None:
            routing["companies"] = freeze_companies(routing["companies"])
        staging_root = self.state / "staging"
        staging_root.mkdir(exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix="enqueue-", dir=staging_root)) / "recording"
        try:
            session, manifest = snapshot_session(
                session, config.get("recordings_root", str(Path.home() / "Recordings")), temporary,
                include_transcript=not recording_ready)
            identity = str(session) + "\n" + json.dumps(manifest, sort_keys=True)
            job = hashlib.sha256(identity.encode()).hexdigest()[:24]
            spool = self.state / "recordings" / job
            spool.parent.mkdir(exist_ok=True)
            # Serialize both publication of the immutable snapshot and rows.
            try:
                if self.db.execute("SELECT id FROM jobs WHERE id=?", (job,)).fetchone():
                    relocation = self.db.execute("SELECT device,inode FROM local_names WHERE job=? AND destination IS NOT NULL",
                                                  (job,)).fetchone()
                    if relocation and (session.stat().st_dev, session.stat().st_ino) != tuple(relocation):
                        raise WorkflowError("The original path was replaced after local naming; review is required")
                    self.require_processing(job)
                    if binding:
                        if self.db.execute("SELECT 1 FROM recording_handoffs WHERE job=?", (job,)).fetchone():
                            raise WorkflowError("The original recording folder changed since its first handoff")
                        self.db.execute("INSERT INTO recording_handoffs VALUES (?,?,?,?,?,?)",
                                        (job, *binding, int("transcript.json" in manifest)))
                        self.db.commit()
                    else:
                        self.db.rollback()
                    return job
                if spool.exists():
                    if read_json(spool / "manifest.json") != manifest:
                        raise WorkflowError("Existing queue snapshot does not match its identity")
                else:
                    os.replace(temporary, spool)
                try:
                    metadata = read_json(spool / "meta.json", 100_000)
                    date_zone = recording_timezone(metadata)
                except ValueError as error:
                    raise WorkflowError(str(error)) from error
                self.db.execute("INSERT INTO jobs VALUES (?, ?, ?)", (job, str(session), now))
                waiting = recording_ready and "transcript.json" not in manifest
                deferred_inventory = (binding and routing and routing["enabled"] and "transcript.json" not in manifest
                                      and (recording_ready or metadata.get("transcription_requested") is True))
                if binding:
                    self.db.execute("INSERT INTO recording_handoffs VALUES (?,?,?,?,?,?)",
                                    (job, *binding, int("transcript.json" in manifest)))
                self.require_processing(job)
                for stage in (ALL_STAGES if routing is not None else STAGES):
                    settings = dict(routing if stage == "route" else config.get(stage, {}))
                    if stage in ("notes", "route"):
                        inference.freeze(stage, settings)
                    if stage == "archive":
                        settings.pop("cloud_retention", None)
                        settings.pop("cloud_since", None)
                        if (binding and inbox and not setup_issue and original.get("cloud_retention")
                                and settings.get("enabled") and config.get("publish", {}).get("enabled")):
                            from .cloud_review import POLICY, activation, eligible
                            if eligible(original, metadata) and self.db.execute(
                                    "SELECT 1 FROM recording_safety_bindings "
                                    "WHERE job=? AND session_id IS NOT NULL", (job,)).fetchone():
                                settings.update(cloud_retention=POLICY, cloud_since=activation(original))
                        settings.pop("deferred_transcript_inventory", None)
                        if deferred_inventory and (settings.get("type") != "codex_drive" or settings.get("text_format", "legacy") == "legacy"):
                            settings["deferred_transcript_inventory"] = True
                    if stage in ("archive", "publish"):
                        # Managed from recording metadata, not a mutable config
                        # default. Both folder and document use this snapshot.
                        settings.pop("meeting_timezone", None)
                        if date_zone is not None:
                            settings["meeting_timezone"] = date_zone
                    if routing is not None and stage in ("archive", "publish"):
                        settings["requires_route"] = True
                    status = "pending" if configured(settings, stage) else "held"
                    setup_error = None
                    if stage == "notes" and waiting and status == "pending":
                        status, setup_error = "held", WAITING_TRANSCRIPT
                    if settings.get("type") == "codex_drive" and settings.get("enabled") is True:
                        from quill_workflow.drive_accounts import require_verified_account
                        try:
                            require_verified_account(config, settings)
                        except NeedsConfiguration as error:
                            status, setup_error = "held", str(error)
                    if setup_issue and stage in ("route", "archive", "publish"):
                        settings["drive_revision"] = "unverified"
                        status, setup_error = "held", setup_issue
                    if stage == "archive" and settings.get("deferred_transcript_inventory") and status == "pending":
                        status, setup_error = "held", WAITING_TRANSCRIPT
                    self.db.execute(
                        "INSERT INTO tasks(job,stage,status,settings,error) VALUES (?,?,?,?,?)",
                        (job, stage, status, json.dumps(settings, sort_keys=True), setup_error))
                    if (stage == "archive" and routing and routing.get("enabled") and status == "pending"
                            and "drive_revision" not in settings
                            and configured(settings, PREPARE_MEDIA)):
                        self.db.execute("INSERT INTO tasks(job,stage,status,settings) VALUES (?,?,?,?)",
                                        (job, PREPARE_MEDIA, "pending", json.dumps(settings, sort_keys=True)))
                if inbox and not setup_issue:
                    for name, output in INBOX.items():
                        private = dict(inbox[output], requires_route=False)
                        if date_zone is not None:
                            private["meeting_timezone"] = date_zone
                        if configured(private, name):
                            self.db.execute("INSERT INTO tasks(job,stage,status,settings) VALUES (?,?,?,?)",
                                            (job, name, "pending", json.dumps(private, sort_keys=True)))
                from quill_workflow.local_naming import enabled, request_naming
                if enabled(config):
                    request_naming(self, job, config)
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
            return job
        finally:
            # Only the private temporary directory created above is removed.
            shutil.rmtree(temporary.parent, ignore_errors=True)

    def tasks(self, job=None):
        if job:
            rows = self.db.execute("SELECT * FROM tasks WHERE job=? ORDER BY stage", (job,))
        else:
            rows = self.db.execute("SELECT * FROM tasks ORDER BY job,stage")
        return [dict(row) for row in rows]

    def release(self, job, stage, config):
        self.require_processing(job)
        stored = self.db.execute("SELECT settings FROM tasks WHERE job=? AND stage=?", (job, stage)).fetchone()
        if not stored:
            raise WorkflowError("Unknown task; release cannot add stages to legacy jobs")
        previous = json.loads(stored["settings"])
        from .drive_destinations import live
        if stage in ("archive", "publish", "route", *INBOX):
            config = live(config, previous)
        if stage == "archive" and previous.get("deferred_transcript_inventory") and self.db.execute(
                "SELECT 1 FROM recording_handoffs WHERE job=? AND settled=0", (job,)).fetchone():
            raise NeedsConfiguration("This archive waits for its completed transcript inventory")
        settings = dict(config.get(stage, {}))
        if stage in INBOX:
            current = config[INBOX[stage]]
            if not configured(current, stage) or not configured(config["route"], "route"):
                raise NeedsConfiguration("Re-enable the private Processing connection before resuming")
            settings = dict(previous, enabled=True)
        if stage in ("notes", "route"):
            inference.freeze(stage, settings, previous)
        if stage in ("archive", "publish"):
            # A normal retry/release is not a content-format migration. Preserve
            # the exact frozen presence/value, including absent legacy fields,
            # so old upload inventories and receipts remain resumable after a
            # new default format or timezone is configured for future meetings.
            # Enrollment belongs to the first recording handoff. Releasing
            # a held filing must neither lose it nor enroll a legacy meeting.
            for key in ("text_format", "document_timezone", "meeting_timezone", "notes_layout",
                        "template_document_id", "template_sha256", "account_link_id",
                        "deferred_transcript_inventory", "cloud_retention", "cloud_since"):
                if key in previous:
                    settings[key] = previous[key]
                else:
                    settings.pop(key, None)
        frozen_route = self.db.execute("SELECT settings FROM tasks WHERE job=? AND stage='route'", (job,)).fetchone()
        if frozen_route:
            frozen_route = route_settings(json.loads(frozen_route["settings"]))
            if stage == "notes" and "drive_plan" in frozen_route:
                # A notes-only release does not choose or change a Drive connection.
                config = dict(config, route=frozen_route)
            if "route" in config and not preserves_company_map(
                    route_settings(config["route"])["companies"], frozen_route["companies"]):
                raise NeedsConfiguration("Company folders changed; create an explicit revision and a new routing review")
            if stage == "route":
                settings.pop("previous_drive_folder_names", None)
                settings.update(companies=frozen_route["companies"], review_required=frozen_route["review_required"],
                                auto_file_explicit_companies=frozen_route["auto_file_explicit_companies"])
        if stage in ("archive", "publish") and (previous.get("requires_route") is True or frozen_route):
            settings["requires_route"] = True
        if not configured(settings, stage):
            raise NeedsConfiguration("Configure and enable " + stage + " before releasing a job")
        with self.db:
            changed = self.db.execute(
                "UPDATE tasks SET status='pending',settings=?,attempts=0,next_attempt=0,error=NULL "
                "WHERE job=? AND stage=? AND settings=? AND status IN ('held','failed','safety_held')",
                (json.dumps(settings, sort_keys=True), job, stage, stored["settings"])).rowcount
        if not changed:
            raise WorkflowError("No held or failed task matched; completed tasks cannot be released again")

    def _finish_handoff(self, job, session, config):
        """The normal completion hook settles the original media-only job exactly once."""
        path = session / "transcript.json"
        if path.exists() or path.is_symlink():
            source = self._verified_transcript(job, path, native_handoff=True)
            self._store_transcript(job, source)
            archive = self.db.execute("SELECT * FROM tasks WHERE job=? AND stage='archive'", (job,)).fetchone()
            if archive and json.loads(archive["settings"]).get("deferred_transcript_inventory") is True:
                self._seal_archive_input(job, session, source, archive)
                if configured(config.get("archive", {}), "archive"):
                    self.db.execute("UPDATE tasks SET status='pending',error=NULL WHERE job=? AND stage='archive' "
                                    "AND status='held' AND error IN (?,?)", (job, WAITING_TRANSCRIPT, NO_TRANSCRIPT))
                else:
                    self.db.execute("UPDATE tasks SET error='Stage disabled in current configuration' WHERE job=? AND stage='archive' "
                                    "AND status='held' AND error IN (?,?)", (job, WAITING_TRANSCRIPT, NO_TRANSCRIPT))
            notes = self.db.execute("SELECT settings FROM tasks WHERE job=? AND stage='notes'", (job,)).fetchone()
            enabled = notes and configured(json.loads(notes["settings"]), "notes") and configured(config.get("notes", {}), "notes")
            state, error = ("pending", None) if enabled else ("held", "Stage disabled in current configuration")
            self.db.execute("UPDATE recording_handoffs SET settled=1 WHERE job=?", (job,))
        else:
            state, error = "held", NO_TRANSCRIPT
            self.db.execute("UPDATE tasks SET error=? WHERE job=? AND stage='archive' AND status='held' AND error=?",
                            (NO_TRANSCRIPT, job, WAITING_TRANSCRIPT))
        self.db.execute("UPDATE tasks SET status=?, error=? WHERE job=? AND stage='notes' AND status='held' AND error IN (?,?)",
                        (state, error, job, WAITING_TRANSCRIPT, NO_TRANSCRIPT))

    def _seal_archive_input(self, job, session, transcript, archive):
        """Complete a legacy archive without changing the media snapshot or its identity."""
        from quill_workflow.drive_upload import file_identity
        from quill_workflow.local_naming import _rename_exclusive
        result = self.state / "results" / job
        if (archive["attempts"] or archive["receipt"] or archive["status"] not in ("pending", "held", "safety_held")
                or any(os.path.lexists(result / name) for name in ("archive-receipt.json", "drive-archive.json"))):
            raise WorkflowError("Archive work has already begun; its inventory cannot change")
        recording = self.state / "recordings" / job
        media = read_json(recording / "manifest.json")
        manifest = dict(media)
        manifest["transcript.json"] = {"size": len(transcript), "sha256": hashlib.sha256(transcript).hexdigest()}
        if file_identity(safe_member(result / "input", "transcript.json")) != manifest["transcript.json"]:
            raise WorkflowError("The transcript bytes changed after attachment; review the original recording")
        markdown = session / "transcript.md"
        if os.path.lexists(markdown):
            manifest["transcript.md"] = file_identity(safe_member(session, markdown.name))
        sealed = result / "archive-input"
        if os.path.lexists(sealed):
            # Files can survive a crash just before the SQLite commit. Accept
            # that exact inventory only, including file names for rclone/copy.
            if (sealed.is_symlink() or not sealed.is_dir()
                    or {p.name for p in sealed.iterdir()} != set(manifest) | {"manifest.json"}
                    or read_json(sealed / "manifest.json") != manifest
                    or any(not safe_member(sealed, name).samefile(safe_member(recording, name)) for name in media)
                    or any(file_identity(safe_member(sealed, name)) != manifest[name] for name in manifest.keys() - media.keys())):
                raise WorkflowError("Existing archive input differs from this handoff; review is required")
            return
        with tempfile.TemporaryDirectory(prefix=".archive-input-", dir=result) as temporary:
            staged = Path(temporary) / "files"
            staged.mkdir()
            for name in media:
                os.link(safe_member(recording, name), staged / name, follow_symlinks=False)
            with atomic_output(staged / "transcript.json", "wb") as output:
                output.write(transcript)
            if "transcript.md" in manifest:
                fd = os.open(markdown, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as source, atomic_output(staged / markdown.name, "wb") as output:
                    shutil.copyfileobj(source, output)
                if file_identity(staged / markdown.name) != manifest["transcript.md"]:
                    raise WorkflowError("Readable transcript changed during handoff; retry the same recording")
            atomic_json(staged / "manifest.json", manifest)
            _rename_exclusive(staged, sealed)

    def _verified_transcript(self, job, transcript_path, *, native_handoff=False):
        """Pin the transcript bytes to the original captured sources."""
        row = self.db.execute("SELECT session FROM jobs WHERE id=?", (job,)).fetchone()
        if not row:
            raise WorkflowError("Unknown job")
        self.require_processing(job)
        from quill_workflow.local_naming import session_path
        session = session_path(self, job)
        source = Path(transcript_path).expanduser()
        if source.is_symlink() or source.resolve() != (session / "transcript.json").resolve():
            raise WorkflowError("Attach the transcript from this job's original session directory")
        transcript = _transcript_bytes(session / "transcript.json")
        try:
            transcript_identity(transcript, allow_silence=native_handoff)
        except RoutingError as error:
            raise WorkflowError(str(error)) from error
        snapshot = self.state / "recordings" / job
        manifest = read_json(snapshot / "manifest.json")
        # Verify provenance before accepting a later transcript. This only
        # hashes the explicitly selected job's source files; it never decodes audio.
        from quill_workflow.drive_upload import file_identity
        for name, expected in manifest.items():
            if name.startswith("transcript."):
                continue
            member = safe_member(session, name)
            if file_identity(member) != expected:
                raise WorkflowError("Original recording changed; transcript provenance needs review")
        return transcript

    def _store_transcript(self, job, transcript):
        target = self.state / "results" / job / "input/transcript.json"
        if target.exists() or target.is_symlink():
            # Earlier repairs saved an equivalent JSON serialization. Keep
            # its exact bytes if prior receipts might already refer to it.
            if read_json(target) != json.loads(transcript):
                raise WorkflowError("A different transcript is already attached; create an explicit revision")
        else:
            with atomic_output(target, "wb") as handle:
                handle.write(transcript)

    def attach_transcript(self, job, transcript_path):
        """Explicit repair of a raw-only job. Does not release or rerun a stage."""
        transcript = self._verified_transcript(job, transcript_path)
        self.db.execute("BEGIN IMMEDIATE")
        try:
            notes = self.db.execute("SELECT status FROM tasks WHERE job=? AND stage='notes'", (job,)).fetchone()
            if not notes or notes["status"] not in ("held", "failed"):
                raise WorkflowError("Only a held or failed notes job can receive a transcript")
            self._store_transcript(job, transcript)
            if self.db.execute("SELECT 1 FROM recording_handoffs WHERE job=? AND settled=0", (job,)).fetchone():
                archive = self.db.execute("SELECT * FROM tasks WHERE job=? AND stage='archive'", (job,)).fetchone()
                if archive and json.loads(archive["settings"]).get("deferred_transcript_inventory") is True:
                    self._seal_archive_input(job, Path(transcript_path).expanduser().parent, transcript, archive)
                    self.db.execute("UPDATE tasks SET error='Transcript attached; release required' "
                                    "WHERE job=? AND stage='archive' AND status='held' AND error IN (?,?)",
                                    (job, WAITING_TRANSCRIPT, NO_TRANSCRIPT))
                self.db.execute("UPDATE recording_handoffs SET settled=1 WHERE job=?", (job,))
            self.db.execute("UPDATE tasks SET status='held',error='Transcript attached; release required' "
                            "WHERE job=? AND stage='notes'", (job,))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        self.write_status()

    def recover(self, now=None):
        now = time.time() if now is None else now
        with self.db:
            self.db.execute("UPDATE tasks SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'retry' END,"
                            "next_attempt=?,error='Worker interrupted' WHERE status='running'", (MAX_ATTEMPTS, now))
        self.reconcile_safety()

    def retry_failed(self, job, revision, config):
        """Retry unchanged failures and private upload checks without releasing filing approvals."""
        from quill_workflow.queue_status import can_retry, retry_revision
        self.db.execute("BEGIN IMMEDIATE")
        try:
            tasks = self.tasks(job)
            if not tasks or retry_revision(tasks) != revision:
                raise WorkflowError("Processing changed; reload the meeting review before retrying")
            if any(task["status"] in ("running", "safety_held") for task in tasks):
                raise WorkflowError("This meeting is running or needs a recording review; it cannot be retried here")
            self.require_processing(job)
            kept_local = False
            if (self.state / "reviews.sqlite3").exists():
                reviews = RoutingReviews(self.state)
                try:
                    review = reviews.get(job)
                finally:
                    reviews.close()
                kept_local = review and review["status"] == "skipped"
            selected = [task for task in tasks if can_retry(task) and (not kept_local or task["stage"] == "notes")]
            if not selected:
                raise WorkflowError("No failed processing matched this meeting")
            for task in selected:
                stage, frozen = task["stage"], json.loads(task["settings"])
                from .drive_destinations import live
                resolved = live(config, frozen) if stage != "notes" else config
                current = resolved.get(INBOX.get(stage, stage), {})
                if stage in INBOX:
                    current = dict(current, requires_route=False)
                if not configured(current, stage) or not configured(frozen, stage):
                    raise NeedsConfiguration("Configure and enable " + stage + " before retrying")
                # Repairing a connection never silently selects a different
                # destination or opts an old meeting into new processing.
                for key in ("type", "remote", "folder", "meetings_root_id", "requires_route"):
                    if key in frozen and key in current and frozen[key] != current[key]:
                        raise NeedsConfiguration("Processing destination changed; review this meeting before retrying")
                if (frozen.get("account_link_id") is not None
                        and frozen["account_link_id"] != current.get("account_link_id")):
                    raise NeedsConfiguration("Drive account changed; restore this meeting's saved connection before retrying")
                route = next((item for item in tasks if item["stage"] == "route"), None)
                if route and stage != "notes":
                    frozen_route = route_settings(json.loads(route["settings"]))
                    if (not configured(resolved.get("route", {}), "route")
                            or not preserves_company_map(route_settings(resolved["route"])["companies"],
                                                         frozen_route["companies"])):
                        raise NeedsConfiguration("Company routing changed or is disabled; review it before retrying")
                self.db.execute("UPDATE tasks SET status='pending',attempts=0,next_attempt=0,error=NULL "
                                "WHERE job=? AND stage=? AND status=? AND receipt IS NULL",
                                (job, stage, task["status"]))
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise
        self.write_status()
        return [task["stage"] for task in selected]

    def run_ready(self, runner, now=None, enabled=None, on_completed=None, *, stages=None, progress_event=None):
        # Freeze eligibility for this pass, but start backoff at failure. A long
        # upload (or a sleep while it runs) can outlast the entire delay.
        clock = time.time if now is None else lambda: now
        cutoff = clock()
        def refresh_enabled():
            current = enabled() if callable(enabled) else enabled
            if current is None:
                return None
            current = dict(current, prepare_media=current.get("archive") is True and current.get("route") is True)
            for name, output in INBOX.items():
                current[name] = current.get(output) is True and current.get("route") is True
            # Hold disabled stages even during retry backoff. Otherwise the
            # worker keeps polling until their old retry deadlines arrive.
            with self.db:
                self.db.executemany(
                    "UPDATE tasks SET status='held',error='Stage disabled in current configuration' "
                    "WHERE stage=? AND status IN ('pending','retry','safety_held')",
                    ((stage,) for stage in QUEUE_STAGES if current.get(stage) is not True))
            return current

        refresh_enabled()
        self.reconcile_safety()
        allowed = tuple(stages) if stages is not None else QUEUE_STAGES
        stage_filter = ",".join("?" for _ in allowed)
        rows = self.db.execute(
            f"SELECT * FROM tasks WHERE stage IN ({stage_filter}) AND status IN ('pending','retry') AND next_attempt<=? "
            "ORDER BY CASE stage WHEN 'notes' THEN 0 WHEN 'route' THEN 1 WHEN 'archive' THEN 2 ELSE 3 END,job",
            (*allowed, cutoff)).fetchall()
        processed = 0
        for row in rows:
            row = dict(row)
            if row["stage"] == PREPARE_MEDIA:
                # Final filing can use the same reservation, including after
                # a preparation failure. Never restart optional staging once filed.
                archived = self.db.execute("SELECT status FROM tasks WHERE job=? AND stage='archive'", (row["job"],)).fetchone()
                if archived and archived[0] == "succeeded":
                    with self.db:
                        self.db.execute("UPDATE tasks SET status='held',error='Recording already filed' "
                                        "WHERE job=? AND stage=? AND status IN ('pending','retry')", (row["job"], PREPARE_MEDIA))
                    continue
            # A previous connector can take minutes. Re-read settings before
            # claiming the next stage, never unholding withdrawn work.
            current = refresh_enabled()
            if current is not None and current.get(row["stage"]) is not True:
                with self.db:
                    self.db.execute("UPDATE tasks SET status='held',error='Stage disabled in current configuration' "
                                    "WHERE job=? AND stage=? AND status IN ('pending','retry')",
                                    (row["job"], row["stage"]))
                continue
            dependencies = self.dependencies(row)
            if "route" in dependencies and current is not None and current.get("route") is not True:
                with self.db:
                    self.db.execute("UPDATE tasks SET status='held',error='Required routing is disabled' "
                                    "WHERE job=? AND stage=? AND status IN ('pending','retry')", (row["job"], row["stage"]))
                continue
            dependency_states = [self.db.execute("SELECT status FROM tasks WHERE job=? AND stage=?",
                                                 (row["job"], dependency)).fetchone() for dependency in dependencies]
            if any(state is None or state[0] != "succeeded" for state in dependency_states):
                continue
            with self.db:
                changed = self.db.execute(
                    "UPDATE tasks SET status='running',attempts=attempts+1 WHERE job=? AND stage=? "
                    "AND status IN ('pending','retry') AND (stage NOT IN ('prepare_media','processing_media','processing_notes','archive','publish') "
                    "OR NOT EXISTS (SELECT 1 FROM tasks other WHERE other.job=tasks.job "
                    "AND other.stage IN ('prepare_media','processing_media','processing_notes','archive','publish') AND other.status='running'))",
                    (row["job"], row["stage"])).rowcount
            if not changed:
                continue
            processed += 1
            # A scoped Retry can reset an unclaimed task while another
            # meeting's connector runs. Use the committed claim's counter.
            # A route completed earlier in this pass can have bound a different
            # verified account since the SELECT that found these pending rows.
            attempt, row["settings"] = self.db.execute(
                "SELECT attempts,settings FROM tasks WHERE job=? AND stage=?",
                (row["job"], row["stage"])).fetchone()
            self.write_status()
            def issue(error, retrying=False):
                from .drive_issues import task_error
                if json.loads(row["settings"]).get("type") == "codex_drive":
                    return task_error(row["stage"], error, retrying=retrying)
                return str(error)[:500]

            leases = ExitStack()
            try:
                from .local_deletion import ProcessingBusy, job_lock
                leases.enter_context(job_lock(self.state, row["job"], shared=row["stage"] in ("notes", "route", PREPARE_MEDIA, *INBOX)))
                self.require_processing(row["job"])
                receipt = runner(row["stage"], row["job"], json.loads(row["settings"]))
                if not isinstance(receipt, dict) or receipt.get("job") != row["job"] or receipt.get("stage") != row["stage"]:
                    raise WorkflowError("Connector did not return a matching completion receipt")
                with self.db:
                    if row["stage"] == "route":
                        from .drive_destinations import bind_outputs
                        bind_outputs(self.db, row["job"], json.loads(row["settings"]), receipt)
                    # Acknowledged external writes must survive a cancellation racing their response.
                    self.db.execute("UPDATE tasks SET status=CASE WHEN status='deleted' THEN 'deleted' ELSE 'succeeded' END,receipt=?,error=NULL "
                                    "WHERE job=? AND stage=?", (json.dumps(receipt), row["job"], row["stage"]))
            except ProcessingBusy:
                # Another owner is editing/renaming this meeting. No work ran
                # and ordinary lock contention must not consume a connector retry.
                with self.db:
                    self.db.execute("UPDATE tasks SET status=?,attempts=attempts-1,next_attempt=? "
                                    "WHERE job=? AND stage=? AND status='running'",
                                    (row["status"], clock() + 1, row["job"], row["stage"]))
            except ProcessingCancelled:
                with self.db:
                    self.stop_remaining(row["job"])
            except RecordingSafetyHold as error:
                with self.db:
                    self.db.execute("UPDATE tasks SET status='safety_held',error=? WHERE job=? AND stage=? AND status NOT IN ('deleted','cancelled')",
                                    (str(error), row["job"], row["stage"]))
            except NeedsConfiguration as error:
                with self.db:
                    self.db.execute("UPDATE tasks SET status='held',error=? WHERE job=? AND stage=? AND status NOT IN ('deleted','cancelled')",
                                    (issue(error), row["job"], row["stage"]))
            except Exception as error:
                recoverable_upload = row["stage"] in ("archive", "processing_media") and isinstance(error, RecoverableUploadError)
                failed = attempt >= MAX_ATTEMPTS and not recoverable_upload
                # Reserved-ID media uploads can outlast an offline period.
                # Clamp before exponentiation even after arbitrarily many retries.
                delay = min(3600, 30 * (2 ** min(7, max(0, attempt - 1))))
                with self.db:
                    self.db.execute("UPDATE tasks SET status=?,next_attempt=?,error=? WHERE job=? AND stage=? AND status NOT IN ('deleted','cancelled')",
                                    ("failed" if failed else "retry", clock() + delay,
                                     issue(error, retrying=not failed), row["job"], row["stage"]))
            else:
                # Completion observers run only after the receipt commits.
                # A failed optional follow-up must never undo successful
                # filing or cause the connector to upload a second copy.
                from .local_deletion import stopped_jobs
                if on_completed is not None and row["job"] not in stopped_jobs(self.state):
                    try:
                        on_completed(row["stage"], row["job"], dict(receipt))
                    except Exception:
                        # A durable observer records its own failed attempt;
                        # later startup reconciliation can recover a missed
                        # dispatch without reopening this completed stage.
                        pass
            finally:
                leases.close()
            # A completed route can make filing eligible. Wake the other lane
            # only after it can acquire the meeting's exclusive filing lease.
            if progress_event is not None:
                progress_event.set()
            self.write_status()
        refresh_enabled()
        self.write_status()
        return processed

    def write_status(self):
        # Serialize capture of the snapshot as well as its atomic rename. A
        # slower lane must not replace a newer worker/meeting state with an old one.
        fd = os.open(self.state / "status-write.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._write_status()

    def _write_status(self):
        from quill_workflow.queue_status import compact_status
        counts = dict(self.db.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status"))
        pending_reviews = 0
        if (self.state / "reviews.sqlite3").exists():
            reviews = RoutingReviews(self.state)
            try:
                pending_reviews = len(reviews.pending())
            finally:
                reviews.close()
        atomic_json(self.state / "status.json", dict(compact_status(self), **{"updated": time.time(), "tasks": counts,
                                                "pending_reviews": pending_reviews,
                                                "local_naming": dict(self.db.execute(
                                                    "SELECT status,COUNT(*) FROM local_names GROUP BY status"))}))

    def dependencies(self, task):
        dependencies = ["notes"] if task["stage"] in ("publish", "route", "processing_notes") else []
        if task["stage"] in ("archive", "publish"):
            settings = json.loads(task["settings"])
            if settings.get("requires_route") is True or self.db.execute(
                    "SELECT 1 FROM tasks WHERE job=? AND stage='route'", (task["job"],)).fetchone():
                dependencies.append("route")
            if settings.get("drive_processing"):
                # A job only enrolls the outputs enabled at capture. A final
                # folder can never expose a half-written or unverified tree.
                dependencies += [r[0] for r in self.db.execute(
                    "SELECT stage FROM tasks WHERE job=? AND stage IN ('processing_media','processing_notes')",
                    (task["job"],))]
        return dependencies

    def has_work(self, *, stages=None):
        allowed = tuple(stages) if stages is not None else QUEUE_STAGES
        stage_filter = ",".join("?" for _ in allowed)
        rows = self.db.execute(
            "SELECT job,stage,status,settings FROM tasks WHERE job IN "
            f"(SELECT job FROM tasks WHERE status IN ('pending','retry','running') AND stage IN ({stage_filter}))", allowed)
        tasks = {(task["job"], task["stage"]): task for task in rows}

        def possible(task, seen):
            key = (task["job"], task["stage"])
            if key in seen or task["status"] not in ("pending", "retry", "running", "succeeded"):
                return False
            if task["status"] in ("running", "succeeded"):
                return True
            for dependency in self.dependencies(task):
                target = tasks.get((task["job"], dependency))
                if target is None or not possible(target, seen | {key}):
                    return False
            return True

        return any((stages is None or task["stage"] in stages)
                   and task["status"] in ("pending", "retry", "running") and possible(task, set())
                   for task in tasks.values())


def _render_historical_notes(data, transcript, include_sources=False, *, participants_first=True):
    """Validate evidence and preserve both historical Markdown formats exactly."""
    from .capture_quality import notice, validate_note_notice
    try:
        validate_note_notice(data, transcript)
        capture_notice = notice(transcript)
    except ValueError as error:
        raise WorkflowError(str(error)) from error
    segments = transcript.get("segments", [])
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise WorkflowError("Notes must use schema_version 1")
    if not isinstance(segments, list) or not segments:
        raise WorkflowError("Transcript has no segments; do not generate notes from empty audio")
    try:
        display_title = meeting_title(data, transcript, participants_first=participants_first)
    except ValueError as error:
        raise WorkflowError(str(error)) from error
    # Escape Markdown punctuation in names/topics while keeping Drive names plain.
    heading = re.sub(r"([\\`*_\[\]()#])", r"\\\1", display_title) if display_title else "Meeting notes"
    lines = ["# " + heading, ""]
    if capture_notice:
        lines.extend([capture_notice, ""])
    sections = [("summary", "Summary"), ("topics", "Discussion points"),
                ("customer_priorities", "Customer priorities"), ("objections", "Concerns and objections"),
                ("competitive_intel", "Competitor mentions"), ("decisions", "Decisions"),
                ("next_steps", "Agreed next steps"), ("deal_implications", "Deal implications (assessment)"),
                ("open_questions", "Open questions")]

    def evidence(item):
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            raise WorkflowError("Each finding needs text")
        refs = item.get("evidence")
        if not isinstance(refs, list) or not refs:
            raise WorkflowError("Every finding needs transcript segment references")
        labels = []
        for index in refs:
            if type(index) is not int or not 0 <= index < len(segments):
                raise WorkflowError("Invalid transcript segment reference")
            segment = segments[index]
            start = segment.get("start_ms")
            if type(start) is not int or start < 0:
                raise WorkflowError("Transcript segment has no valid timestamp")
            seconds = start // 1000
            labels.append(f"{seconds // 60:02d}:{seconds % 60:02d}, segment {index}")
        return "; ".join(labels)

    if display_title:
        title = data["meeting_title"]
        refs = evidence(title)
        if include_sources:
            lines.extend(["Title source: " + refs, ""])
        participants = meeting_participants(data, transcript)
        if participants:
            lines.extend(["Participants identified in the transcript:", ""])
            for person in participants:
                refs = evidence({"text": person["name"], "evidence": person["evidence"]})
                lines.append("- " + person["name"] + (" (" + refs + ")" if include_sources else ""))
            lines.append("")

    for key, title in sections:
        items = data.get(key, [])
        if not isinstance(items, list):
            raise WorkflowError(key + " must be an array")
        if items:
            if key == "next_steps" and any(isinstance(item, dict) and "statement_index" in item for item in items):
                title = "Suggestions"
            lines.extend(["## " + title, ""])
            for item in items:
                refs = evidence(item)
                lines.append("- " + item["text"] + (" (" + refs + ")" if include_sources else ""))
            lines.append("")
    actions = data.get("actions", [])
    if not isinstance(actions, list):
        raise WorkflowError("actions must be an array")
    if actions:
        lines.extend(["## Action items", ""])
        cited = []
        if include_sources and any(isinstance(item, dict) and "statement_index" in item for item in actions):
            from .commitments import line, rows
            try:
                cited = rows(data, transcript)
            except (ValueError, TypeError, KeyError) as error:
                raise WorkflowError("Invalid action source") from error
        for index, item in enumerate(actions):
            refs = evidence(item)
            for key in ("owner", "due"):
                if key not in item or (item[key] is not None and not isinstance(item[key], str)):
                    raise WorkflowError("Action owner and due must be strings or null")
            if cited:
                lines.append("- [ ] " + line(cited[index]) + " (" + refs + ")")
            else:
                lines.append("- [ ] " + item["text"] + " — Owner: " + (item["owner"] or "Unresolved")
                             + "; due: " + (item["due"] or "Not stated")
                             + (" (" + refs + ")" if include_sources else ""))
        lines.append("")
    if not any(data.get(key) for key, _ in sections) and not actions:
        raise WorkflowError("Notes contain no findings")
    draft = data.get("follow_up_draft")
    if draft is not None:
        if not isinstance(draft, dict) or not all(isinstance(draft.get(key), str) and draft[key].strip()
                                                for key in ("subject", "body")):
            raise WorkflowError("Follow-up draft needs a subject and body")
        refs = evidence({"text": draft["body"], "evidence": draft.get("evidence")})
        lines.extend(["## Customer follow-up draft", "", "Subject: " + draft["subject"], "",
                      draft["body"], ""])
        if include_sources:
            lines.extend(["Source: " + refs, ""])
    return "\n".join(lines)


def render_notes(data, transcript, include_sources=False, *, participants_first=True):
    """Render the meeting template after checking all evidence, including hidden refs."""
    historical = _render_historical_notes(data, transcript, include_sources=include_sources,
                                           participants_first=participants_first)
    if include_sources:
        return historical
    # The native document uses these same sections. Import here so this module
    # remains available to the native builder's evidence-validation step.
    from quill_workflow.native_template import note_sections
    from quill_workflow.capture_quality import notice
    try:
        sections = note_sections(data, transcript)
    except ValueError as error:
        raise WorkflowError(str(error)) from error

    def escaped(value):
        return re.sub(r"([\\`*_\[\]()#])", r"\\\1", value)

    title = meeting_title(data, transcript, participants_first=participants_first) or "Meeting notes"
    lines = ["# " + escaped(title), ""]
    capture_notice = notice(transcript)
    if capture_notice:
        lines.extend([capture_notice, ""])
    participants = meeting_participants(data, transcript)
    if participants:
        lines.extend(["Participants: " + ", ".join(escaped(person["name"]) for person in participants), ""])
    lines.extend(["## Summary", "", sections["SUMMARY"], "", "## Decisions", ""])
    if data.get("decisions"):
        lines.extend(["**Aligned**", ""])
        lines.extend("- " + line for line in sections["DECISIONS"].splitlines())
    else:
        lines.append(sections["DECISIONS"])
    lines.extend(["", "## Next steps", ""])
    if data.get("actions") or data.get("next_steps"):
        lines.extend("- " + line for line in sections["ACTIONS"].splitlines())
    else:
        lines.append(sections["ACTIONS"])
    lines.extend(["", "## Details", ""])
    for line in sections["DETAILS"].splitlines():
        label = re.match(r"^([^:\n]{1,100}):\s(.*)$", line)
        if label:
            lines.append("- **" + escaped(label[1]) + ":** " + label[2])
        else:
            # In particular, preserve every paragraph of a follow-up draft.
            lines.extend(["", line])
    lines.append("")
    return "\n".join(lines)


def notes_markdown_matches(markdown, data, transcript):
    """Accept only exact template, former clean, or legacy-source renderings."""
    return any(markdown == render(data, transcript, participants_first=order, **options)
               for order in (True, False)
               for render, options in ((render_notes, {}),
                   (_render_historical_notes, {"include_sources": False}),
                   (_render_historical_notes, {"include_sources": True})))


class ConnectorRunner:
    def __init__(self, state, skill, lock_fd=None, config_path=None, check_worker=None):
        self.state = Path(state)
        self.skill = str(Path(skill).resolve())
        self.lock_fd = lock_fd
        self.config_path = Path(config_path) if config_path is not None else None
        self.check_worker = check_worker
        self._suggesting = None

    def require_processing(self, job):
        if self.check_worker is not None:
            self.check_worker()
        queue = Queue(self.state)
        try:
            return queue.require_processing(job)
        finally:
            queue.close()

    def cancelled(self, job):
        from .local_deletion import deleted_jobs
        return job in deleted_jobs(self.state)

    def execute(self, argv, cwd, timeout, job=None):
        job = job or getattr(self, "_active_job", None)
        from .processing_lease import child_lease_fds, adapter_environment
        try:
            process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                       start_new_session=True, env=adapter_environment(),
                                       pass_fds=child_lease_fds() + (() if self.lock_fd is None else (self.lock_fd,)))
        except FileNotFoundError as error:
            raise NeedsConfiguration("Configured connector executable is not installed") from error
        try:
            try:
                deadline = time.monotonic() + timeout
                while True:
                    if job:
                        self.require_processing(job)
                        if self._suggesting is not None:
                            decision = self._suggesting.get(job)
                            if (decision and decision.get("decision_source") == "user"
                                    and decision.get("status") in ("approved", "skipped")):
                                # Only the optional suggestion is interrupted. The
                                # normal source, folder and cancellation checks
                                # still run after the owned process group exits.
                                return False
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise WorkflowError("Connector timed out")
                    try:
                        process.wait(timeout=min(0.25, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except subprocess.TimeoutExpired as error:
                raise WorkflowError("Connector timed out") from error
            if process.returncode != 0:
                raise WorkflowError("Connector exited with status " + str(process.returncode))
        finally:
            # subprocess.run kills its immediate child on timeout or an
            # interrupt. Give our adapter time to unwind its own Codex process
            # group before escalating; retain the worker lock until cleanup.
            from .owned_process import stop_process_group
            stop_process_group(process, grace_seconds=5)

    def task(self, job, stage):
        path = self.state / "jobs.sqlite3"
        if not path.exists():
            return None
        connection = sqlite3.connect(path)
        try:
            row = connection.execute("SELECT status,settings FROM tasks WHERE job=? AND stage=?",
                                     (job, stage)).fetchone()
            return {"status": row[0], "settings": json.loads(row[1])} if row else None
        finally:
            connection.close()

    def approved_route(self, job, transcript_path, frozen):
        self.require_processing(job)
        # Run before any external action or cached receipt is accepted.
        source = _transcript_bytes(transcript_path)
        reviews = RoutingReviews(self.state)
        try:
            route = reviews.route(job, source, frozen["companies"])
        except RoutingError as error:
            raise NeedsConfiguration(str(error)) from error
        finally:
            reviews.close()
        if route is None:
            raise NeedsConfiguration("Choose this meeting's company in the routing review")
        return route, source

    @staticmethod
    def merge_external_receipt(receipt, returned):
        if (not isinstance(returned, dict)
                or any(returned.get(key) != receipt[key]
                       for key in ("job", "stage", "idempotency_key"))
                or not returned.get("destination")):
            raise WorkflowError("Connector must verify its destination and return the matching receipt")
        # A connector may add destination evidence, but cannot rewrite the
        # identities established by this worker before external work began.
        reserved = {"job", "stage", "idempotency_key", "settings_sha256",
                    "input_sha256", "route_sha256"}
        if any(key in returned and (key not in receipt or returned[key] != receipt[key])
               for key in reserved):
            raise WorkflowError("Connector returned conflicting reserved receipt fields")
        return dict(receipt, **returned)

    def drive_uploader(self, job, stage, settings, guard, verified_account):
        from quill_workflow.codex_drive_transport import CodexDriveTransport
        from quill_workflow.drive_upload import DriveUploader
        transport = CodexDriveTransport(
            settings.get("codex", "/Applications/Codex.app/Contents/Resources/codex"),
            model=settings.get("model"),
            account_link_id=settings.get("account_link_id"),
            timeout=min(7200, max(1, int(settings.get("timeout_seconds", 180)))))
        transport.cancelled = lambda: self.cancelled(job)
        if verified_account is not None:
            profile = transport.invoke("get_profile", {})
            if (not isinstance(profile, dict) or profile.get("id") != verified_account["profile_id"]
                    or not isinstance(profile.get("email"), str)
                    or profile["email"].casefold() != verified_account["email"].casefold()):
                raise NeedsConfiguration("The connected Google account changed. Verify it in Quill Settings before filing.")
        upload_options = {}
        if verified_account is not None:
            upload_options["expected_owner"] = verified_account["email"]
        if stage == "archive" and settings.get("large_files"):
            from quill_workflow.google_drive_auth import GoogleDriveAuth
            from quill_workflow.resumable_drive import ResumableDriveUploader
            restrictions = {}
            if "drive_revision" in settings:
                from .google_drive_auth import FILE_SCOPE
                restrictions["expected_email"] = verified_account["email"]
                if settings.get("drive_key") == "secondary":
                    restrictions["required_scope"] = FILE_SCOPE
            auth = GoogleDriveAuth(settings["large_files"]["credentials_file"], **restrictions)
            upload_options.update(large_upload=ResumableDriveUploader(auth.access_token),
                                  large_upload_preflight=auth.preflight)
        uploader = DriveUploader(self.state, transport.invoke, settings["meetings_root_id"],
                                guard=guard, account_link_id=settings.get("account_link_id"), **upload_options)
        if settings.get("drive_revision"):
            uploader.read_session = getattr(transport, "stage_reads", None)
            if upload_options.get("large_upload"):
                uploader.upload_auth = auth
        return uploader

    def prepare_media(self, job, settings, recording):
        from .drive_accounts import require_verified_account
        from .drive_upload import UploadNeedsReview
        if self.config_path is None:
            raise NeedsConfiguration("Private upload requires the current Drive configuration")
        from .drive_destinations import live
        account = require_verified_account(live(load_config(self.config_path), settings), settings)

        def guard():
            self.require_processing(job)
            current = live(load_config(self.config_path), settings)
            archive = current.get("archive", {})
            if (current.get("route", {}).get("enabled") is not True or not configured(archive, "archive")
                    or any(archive.get(key) != settings.get(key) for key in (
                        "type", "meetings_root_id", "account_link_id", "large_files", "text_format"))
                    or require_verified_account(current, archive) != account):
                raise NeedsConfiguration("Private upload paused because the Drive configuration changed")
            if (self.state / "reviews.sqlite3").exists():
                reviews = RoutingReviews(self.state)
                try:
                    review = reviews.get(job)
                    if review and review["status"] == "skipped":
                        raise NeedsConfiguration("Recording kept local")
                finally:
                    reviews.close()

        guard()
        uploader = self.drive_uploader(job, "archive", settings, guard, account)
        try:
            return uploader.prepare_media(job, recording, settings["text_format"])
        except UploadNeedsReview as error:
            raise NeedsConfiguration(str(error)) from error

    def run_codex_drive(self, job, stage, settings, source, recording, transcript_path, route, *, preparing=False):
        self.require_processing(job)
        # These adapters reuse the notes harness, which imports pipeline helpers.
        from quill_workflow.drive_upload import UploadNeedsReview, UploadRetryable
        from .drive_destinations import live as account_config, OTHER
        verified_account = None
        if self.config_path is not None:
            from quill_workflow.drive_accounts import require_verified_account
            verified_account = require_verified_account(
                account_config(load_config(self.config_path), settings, None if preparing else route), settings)
        elif "drive_revision" in settings:
            raise NeedsConfiguration("Connected Drive filing needs the current verified settings")

        initial_company = None

        def guard():
            live_company = None
            self.require_processing(job)
            if not settings.get("account_link_id"):
                raise NeedsConfiguration("Choose and verify a Google account in Quill Settings before Drive filing")
            if "drive_reader_emails" in route and self.config_path is None:
                raise NeedsConfiguration("Shared-folder filing requires the current workflow configuration")
            if self.config_path is not None:
                from quill_workflow.drive_accounts import require_verified_account
                live_config = account_config(load_config(self.config_path), settings, None if preparing else route)
                current_account = require_verified_account(live_config, settings)
                if any(current_account[key] != verified_account[key] for key in ("link_id", "profile_id", "email", "meetings_root_id")):
                    raise NeedsConfiguration("Drive account changed during filing. Verify the connection before retrying.")
                live = live_config.get(stage, {})
                if "drive_revision" in settings and (live.get("enabled") is not True
                        or live_config.get("route", {}).get("enabled") is not True
                        or any(live.get(k) != settings.get(k) for k in (
                            "account_link_id", "meetings_root_id", "large_files", "template_document_id",
                            "template_sha256", "drive_key", "drive_processing", "text_format"))):
                    raise NeedsConfiguration("The approved Drive connection or filing settings changed")
                if live.get("account_link_id") != settings["account_link_id"]:
                    raise NeedsConfiguration("Drive account changed; the saved upload is on hold")
                if settings.get("large_files") and (live.get("enabled") is not True
                        or live.get("large_files") != settings["large_files"]):
                    raise NeedsConfiguration("Direct Drive filing was disabled or its connection changed; the saved upload is on hold")
                if preparing:
                    if (settings.get("drive_key") != OTHER or not settings.get("drive_revision")
                            or live.get("drive_processing") != route or "drive_reader_emails" in route):
                        raise NeedsConfiguration("A private Processing folder must be verified before uploading")
                    frozen_route = self.task(job, "route")
                    if (not frozen_route or frozen_route["settings"].get("drive_plan", {}).get("revision")
                            != settings["drive_revision"]):
                        raise NeedsConfiguration("The meeting’s Processing folder changed")
                    if (self.state / "reviews.sqlite3").exists():
                        reviews = RoutingReviews(self.state)
                        try:
                            review = reviews.get(job)
                            if review and review["status"] == "skipped":
                                raise NeedsConfiguration("Further uploads were stopped")
                        finally:
                            reviews.close()
                    return None
                if "drive_folder_path" in route:
                    live_routing = live_config.get("route")
                    destination = "shared folder" if "drive_reader_emails" in route else "subfolder"
                    if (not isinstance(live_routing, dict) or live_routing.get("enabled") is not True
                            or live.get("enabled") is not True or live.get("type") != "codex_drive"
                            or live.get("meetings_root_id") != settings["meetings_root_id"]):
                        raise NeedsConfiguration(f"Filing to the {destination} is disabled or its destination changed")
                    companies = route_settings(live_routing)["companies"]
                    live_company = next((company for company in companies if company["id"] == route["company_id"]), None)
                    if live_company is None or not matches_destination(live_company, route):
                        raise NeedsConfiguration(f"The approved {destination} or its viewers changed")
                    if initial_company is not None and live_company["name"] != initial_company["name"]:
                        raise NeedsConfiguration("The folder was renamed during filing; retry to verify its new name")
            current = self.task(job, "route")
            if (not current or current["status"] != "succeeded"
                    or current["settings"].get("enabled") is not True):
                raise NeedsConfiguration("This destination waits for its required company routing review")
            if "drive_plan" in current["settings"] and (
                    current["settings"]["drive_plan"].get("revision") != settings.get("drive_revision")):
                raise NeedsConfiguration("The meeting has no matching Drive account approval")
            current_route, _ = self.approved_route(job, transcript_path, route_settings(current["settings"]))
            if current_route != route:
                raise NeedsConfiguration("Company routing changed before upload; a new review is required")
            return live_company

        initial_company = guard()
        display_title = None
        result_dir = self.state / "results" / job
        notes_path = result_dir / "notes/notes.json"
        combined = settings.get("text_format") == "combined_google_doc_v1"
        native_template = settings.get("text_format") == "native_template_google_doc_v1"
        structured_document = combined or native_template
        document = None
        payload = None
        if structured_document and stage == "publish" and not notes_path.exists():
            raise NeedsConfiguration("Combined meeting document waits for validated notes")
        if not (preparing and stage == "archive") and (notes_path.exists() or notes_path.is_symlink()):
            notes = read_json(notes_path)
            if structured_document and stage == "publish" or isinstance(notes, dict) and "meeting_title" in notes:
                notes_task = self.task(job, "notes")
                notes_receipt = read_json(result_dir / "notes-receipt.json")
                provenance = read_json(result_dir / "notes/provenance.json")
                source_hash = hashlib.sha256(transcript_path.read_bytes()).hexdigest()
                if (not notes_task or notes_task["status"] != "succeeded"
                        or notes_receipt.get("input_sha256") != source_hash
                        or any(provenance.get(key) != notes_receipt.get(key)
                               for key in ("input_sha256", "settings_sha256"))
                        or safe_member(result_dir / "notes", "source-transcript.json").read_bytes()
                        != transcript_path.read_bytes()):
                    raise NeedsConfiguration("Meeting title notes use different source or settings; an explicit revision is required")
                transcript = read_json(transcript_path)
                render_notes(notes, transcript)
                display_title = meeting_title(notes, transcript)
        metadata = read_json(safe_member(recording, "meta.json"), 100_000)
        started = metadata.get("started") if isinstance(metadata, dict) else None
        if not isinstance(started, str) or not started.strip():
            raise WorkflowError("Completed recording has no start timestamp")
        date_zone = settings.get("meeting_timezone")
        try:
            if date_zone != recording_timezone(metadata):
                raise ValueError("Saved meeting timezone differs from its recording")
        except ValueError as error:
            raise NeedsConfiguration(str(error)) from error
        document_zone = date_zone or settings.get("document_timezone", "UTC")
        if combined and stage == "publish":
            from quill_workflow.meeting_document import build_document
            try:
                document = build_document(notes, transcript, metadata, route,
                                          result_dir / "documents",
                                          document_zone,
                                          notes_layout=settings.get("notes_layout", "sources"))
            except ValueError as error:
                raise NeedsConfiguration(str(error)) from error
            # Only the explicit DOCX below is eligible for this inventory; the
            # result directory also holds local provenance and source snapshots.
            source = result_dir
        if native_template and stage == "publish":
            from quill_workflow.native_template import build_bound_payload, build_payload
            try:
                journal_path = (result_dir / "processing" if preparing else result_dir) / "drive-publish.json"
                if journal_path.exists() or journal_path.is_symlink():
                    frozen = read_json(journal_path)
                    if not isinstance(frozen, dict):
                        raise ValueError("The saved native document journal needs review")
                    payload = build_bound_payload(notes, transcript, metadata, route,
                                                  document_zone, frozen.get("identity"))
                else:
                    payload = build_payload(notes, transcript, metadata, route, document_zone)
            except ValueError as error:
                raise NeedsConfiguration(str(error)) from error
            source = result_dir
        uploader = self.drive_uploader(job, stage, settings, guard, verified_account)
        try:
            options = {"meeting_title": None if preparing else display_title}
            if settings.get("drive_key") == OTHER:
                from .drive_processing import Processing
                account = account_config(load_config(self.config_path), settings)
                processor = Processing(self, uploader, job, settings, account, transcript_path)
                if preparing:
                    uploader.processing = processor.files
                elif settings.get("drive_processing"):
                    uploader.promote = processor.promote
            elif settings.get("drive_key") == "primary" and settings.get("drive_revision"):
                from .drive_files import DriveReads
                from .google_drive_auth import GoogleDriveAuth, DRIVE_SCOPE
                media = account_config(load_config(self.config_path), settings)["archive"]["large_files"]
                auth = uploader.upload_auth or GoogleDriveAuth(
                    media["credentials_file"], expected_email=verified_account["email"])
                if auth.preflight()["scopes"] == [DRIVE_SCOPE]:
                    uploader.primary_reads = DriveReads(auth, verified_account["email"], guard)
            if initial_company is not None:
                options["current_company"] = initial_company
            if date_zone is not None:
                options["meeting_timezone"] = date_zone
            if combined:
                options["text_format"] = "combined_google_doc_v1"
            if native_template:
                options["text_format"] = "native_template_google_doc_v1"
                if stage == "publish":
                    options.update(template_document_id=settings["template_document_id"],
                                   template_sha256=settings["template_sha256"], template_payload=payload,
                                   document_title=payload["title"])
            if document:
                options.update(document_path=document["path"],
                               document_title=document["title"] + " - Notes and transcript",
                               document_text=document["text"])
            return uploader.upload(job, stage, source, route, started, **options)
        except UploadNeedsReview as error:
            # Preserve typed diagnostics and the hold required for manual review.
            if isinstance(error, NeedsConfiguration):
                raise
            raise NeedsConfiguration(str(error)) from error
        except RecoverableUploadError:
            # Reserved uploads keep their longer retry policy.
            raise
        except UploadRetryable as error:
            if isinstance(error, WorkflowError):
                raise
            raise WorkflowError(str(error)) from error

    def run_route(self, job, settings, transcript_path, result_dir, receipt):
        self.require_processing(job)
        frozen_task = self.task(job, "route")
        if frozen_task is None:
            raise NeedsConfiguration("This job has no frozen company routing stage")
        frozen = route_settings(frozen_task["settings"])
        if "drive_plan" in frozen:
            from .drive_destinations import live
            if self.config_path is None:
                raise NeedsConfiguration("Connected Drive filing needs the current verified settings")
            live(load_config(self.config_path), frozen)
        if route_settings(settings)["companies"] != frozen["companies"]:
            raise NeedsConfiguration("Company folders changed; a new routing review is required")
        notes_task = self.task(job, "notes")
        if not notes_task or notes_task["status"] != "succeeded":
            raise NeedsConfiguration("Routing waits for completed meeting notes")
        source = _transcript_bytes(transcript_path)
        source_hash, _ = transcript_identity(source)
        notes_receipt = read_json(result_dir / "notes-receipt.json")
        if notes_receipt.get("input_sha256") != source_hash:
            raise NeedsConfiguration("Notes use a different transcript; an explicit revision is required")
        receipt["input_sha256"] = source_hash
        reviews = RoutingReviews(self.state)
        try:
            plan = frozen.get("drive_plan")
            previous = reviews.bind_early_decision(job, source, frozen["companies"], drive_plan=plan)
            if previous is None:
                staging = Path(tempfile.mkdtemp(prefix="route-", dir=result_dir))
                try:
                    companies_path = staging / "companies.json"
                    atomic_json(companies_path, frozen["companies"])
                    output = staging / "output.json"
                    values = {"input": str(transcript_path), "companies": str(companies_path),
                              "output": str(output), "job": job, "stage": "route",
                              "skill": self.skill, "idempotency_key": receipt["idempotency_key"]}
                    argv = [part.format_map(values) for part in settings["command"]]
                    if inference.enrolled("route", settings):
                        argv.append("--prefer-astra")
                    timeout = min(7200, max(1, int(settings.get("timeout_seconds", 1200))))
                    self.require_processing(job)
                    try:
                        self._suggesting = reviews
                        completed = self.execute(argv, staging, timeout)
                        suggestion = None if completed is False else read_json(output)
                    except (WorkflowError, OSError):
                        # Without a suggestion the frozen folders are still valid
                        # for a manual choice. Never use a failed command's output.
                        suggestion = None
                    finally:
                        self._suggesting = None
                    self.require_processing(job)
                    if transcript_path.read_bytes() != source:
                        raise NeedsConfiguration("Transcript changed during routing; an explicit revision is required")
                    reviews.propose(job, source, frozen["companies"], suggestion,
                                    review_required=frozen["review_required"],
                                    auto_file_explicit_companies=frozen["auto_file_explicit_companies"],
                                    allow_manual_fallback=True, drive_plan=plan)
                except (WorkflowError, RoutingError, OSError, ValueError):
                    self.require_processing(job)
                    if transcript_path.read_bytes() != source:
                        raise
                    decided = reviews.bind_early_decision(job, source, frozen["companies"], drive_plan=plan)
                    if not decided or decided["decision_source"] != "user":
                        raise
                finally:
                    shutil.rmtree(staging, ignore_errors=True)
            # A held, approved, or skipped unchanged review never calls the model again.
            route = reviews.route(job, source, frozen["companies"])
        except RoutingError as error:
            raise NeedsConfiguration(str(error)) from error
        finally:
            reviews.close()
        if route is None:
            raise NeedsConfiguration("Choose this meeting's company in the routing review")
        atomic_json(result_dir / "route.json", route)
        receipt["route"] = route
        atomic_json(result_dir / "route-receipt.json", receipt)
        return receipt

    def __call__(self, stage, job, settings):
        previous = getattr(self, "_active_job", None)
        self._active_job = job
        try:
            return self._call(stage, job, settings)
        finally:
            self._active_job = previous

    def _call(self, stage, job, settings):
        self.require_processing(job)
        if not configured(settings, stage):
            raise NeedsConfiguration(stage + " is disabled or incomplete")
        recording = self.state / "recordings" / job
        result_dir = self.state / "results" / job
        result_dir.mkdir(parents=True, exist_ok=True)
        signature = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        receipt = {"job": job, "stage": stage, "idempotency_key": job + ":" + stage,
                   "settings_sha256": signature}
        transcript_path = result_dir / "input/transcript.json"
        speaker_context = None
        identity_context = None
        timeline = None
        uses_speaker_context = stage == "notes" and any("{context}" in part for part in settings.get("command", []))
        if not transcript_path.exists():
            transcript_path = recording / "transcript.json"
        if stage == PREPARE_MEDIA:
            return dict(receipt, **self.prepare_media(job, settings, recording))
        if stage in INBOX:
            output = INBOX[stage]
            route = settings["drive_processing"]
            if output == "publish":
                receipt["input_sha256"] = hashlib.sha256(safe_member(
                    transcript_path.parent, transcript_path.name).read_bytes()).hexdigest()
            saved = self.run_codex_drive(job, output, settings, recording, recording,
                                         transcript_path, route, preparing=True)
            for name in ("meeting_folder_id", "meeting_folder_name", "folder_id", "verified_at"):
                receipt[name] = saved[name]
            receipt["tree_sha256"] = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
            atomic_json(result_dir / (stage + "-receipt.json"), receipt)
            return receipt
        if stage == "route":
            return self.run_route(job, settings, transcript_path, result_dir, receipt)
        route = None
        if stage in ("archive", "publish"):
            own_task, routing_task = self.task(job, stage), self.task(job, "route")
            if stage == "archive" and own_task and own_task["settings"].get("deferred_transcript_inventory") is True:
                recording = result_dir / "archive-input"
                if recording.is_symlink() or not recording.is_dir():
                    raise NeedsConfiguration("This archive waits for its completed transcript inventory")
            required = (settings.get("type") == "codex_drive"
                        or settings.get("requires_route") is True or routing_task is not None
                        or own_task and own_task["settings"].get("requires_route") is True)
            if required:
                if not routing_task or routing_task["status"] != "succeeded":
                    raise NeedsConfiguration("This destination waits for its required company routing review")
                frozen = route_settings(routing_task["settings"])
                if settings.get("type") == "codex_drive" and frozen.get("enabled") is not True:
                    raise NeedsConfiguration("This destination waits for its required company routing review")
                route, source = self.approved_route(job, transcript_path, frozen)
                receipt["input_sha256"] = hashlib.sha256(source).hexdigest()
                receipt["route_sha256"] = hashlib.sha256(json.dumps(route, sort_keys=True).encode()).hexdigest()
                atomic_json(result_dir / "route.json", route)
            elif transcript_path.exists():
                # An older connector without a folder review cannot collect an
                # informed choice. This never holds the private staging upload.
                data = read_json(transcript_path)
                if isinstance(data, dict) and ("transcription_failed_sources" in data or "no_speech_detected" in data):
                    raise NeedsConfiguration("Review the recording before filing an incomplete transcript.")
        if stage == "notes":
            if not transcript_path.exists():
                raise NeedsConfiguration("No transcript is available; transcription approval is required")
            notes_input = _transcript_bytes(transcript_path)
            try:
                transcript = decode_transcript(notes_input, allow_silence=True)
            except RoutingError as error:
                raise NeedsConfiguration("Check the transcript before generating notes.") from error
            if not transcript["segments"]:
                raise NeedsConfiguration("No speech detected. Review the recording before generating notes.")
            receipt["input_sha256"] = hashlib.sha256(notes_input).hexdigest()
            identity_metadata = read_json(safe_member(recording, "meta.json"), 100_000)
            timeline = optional_speaker_timeline(recording, identity_metadata)
            receipt["speaker_timeline_sha256"] = (hashlib.sha256(json.dumps(
                timeline, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
                if timeline is not None else None)
            if uses_speaker_context:
                from .meeting_context import meeting_context
                metadata = read_json(safe_member(recording, "meta.json"), 100_000)
                if metadata.get("meeting_context") is not None:
                    speaker_context = meeting_context(metadata["meeting_context"])
                receipt["context_sha256"] = hashlib.sha256(json.dumps(
                    speaker_context, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        receipt_path = result_dir / (stage + "-receipt.json")
        if receipt_path.exists():
            previous = read_json(receipt_path)
            if all(previous.get(key) == value for key, value in receipt.items()):
                # Commit the same success after a crash; don't run the skill
                # or send the same completed output a second time.
                return previous
        if stage == "notes" and (result_dir / "notes/notes.json").exists():
            provenance = read_json(result_dir / "notes/provenance.json")
            if any(provenance.get(key) != receipt.get(key) for key in ("input_sha256", "settings_sha256", "context_sha256", "speaker_timeline_sha256")):
                raise NeedsConfiguration("Existing notes use different input or settings; an explicit revision is required")
            render_notes(read_json(result_dir / "notes/notes.json"), transcript)
            atomic_json(receipt_path, receipt)
            return receipt
        if settings.get("type") == "codex_drive":
            source = recording if stage == "archive" else result_dir / "notes"
            returned = self.run_codex_drive(job, stage, settings, source, recording, transcript_path, route)
            receipt = self.merge_external_receipt(receipt, returned)
            atomic_json(receipt_path, receipt)
            return receipt
        if settings.get("type") == "rclone":
            remote, folder = settings["remote"], settings["folder"]
            if not isinstance(remote, str) or not remote.replace("-", "").replace("_", "").isalnum():
                raise NeedsConfiguration("rclone remote must be a configured remote name")
            if not isinstance(folder, str) or not folder.strip("/") or ".." in folder.split("/"):
                raise NeedsConfiguration("Choose a non-root destination folder")
            source = recording if stage == "archive" else result_dir / "notes"
            if not source.is_dir():
                raise WorkflowError("No completed output exists for this stage")
            target = remote + ":" + folder.strip("/") + "/" + job + "/" + stage
            command = [settings.get("executable", "rclone"), "copy", str(source), target,
                       "--immutable", "--checksum", "--retries", "1", "--low-level-retries", "3"]
            drive_folder_id = route["drive_folder_id"] if route else settings.get("drive_folder_id")
            if drive_folder_id:
                command.extend(["--drive-root-folder-id", drive_folder_id])
            self.require_processing(job)
            self.execute(command, result_dir, 7200)
            receipt["destination"] = target
            atomic_json(result_dir / (stage + "-receipt.json"), receipt)
            return receipt

        staging = Path(tempfile.mkdtemp(prefix=stage + "-", dir=result_dir))
        try:
            output = staging / "output.json"
            if stage == "notes":
                source = transcript_path
            elif stage == "publish":
                source = result_dir / "notes"
            else:
                source = recording
            values = {"input": str(source), "output": str(output), "skill": self.skill,
                      "idempotency_key": receipt["idempotency_key"], "job": job,
                      "stage": stage}
            if uses_speaker_context:
                context_path = staging / "meeting-context.json"
                atomic_json(context_path, speaker_context)
                values["context"] = str(context_path)
            if route:
                values.update(route=str(result_dir / "route.json"), drive_folder_id=route["drive_folder_id"])
            argv = [part.format_map(values) for part in settings["command"]]
            if stage == "notes" and inference.enrolled(stage, settings):
                argv.append("--prefer-astra")
            if (stage == "notes" and self.config_path is not None
                    and str(Path(__file__).with_name("codex_notes.py").resolve()) in argv
                    and (transcript.get("speaker_labels") == "diarized_v1" or identity_metadata.get("meeting_context"))):
                from .speaker_context import build_context
                from .speaker_corrections import SpeakerCorrections
                identity_context, lookup_status = build_context(
                    job, identity_metadata, transcript,
                    config=load_config(self.config_path), learned=SpeakerCorrections(self.state).learned(),
                    guard=lambda: self.require_processing(job),
                    timeline=timeline)
                identity_path = staging / "speaker-context.json"
                atomic_json(identity_path, identity_context)
                argv.extend(["--speaker-context", str(identity_path)])
                atomic_json(result_dir / "speaker-context-status.json", {"status": lookup_status})
            self.require_processing(job)
            self.execute(argv, staging, min(7200, max(1, int(settings.get("timeout_seconds", 1200)))))
            returned = read_json(output)
            if stage == "notes":
                if _transcript_bytes(transcript_path) != notes_input:
                    raise NeedsConfiguration("Transcript changed during notes review")
                current_metadata = read_json(safe_member(recording, "meta.json"), 100_000)
                if optional_speaker_timeline(recording, current_metadata) != timeline:
                    raise WorkflowError("Speaker timeline changed during notes review")
                if identity_context is not None and transcript.get("speaker_labels") == "diarized_v1":
                    bound_identity = returned.get("_speaker_identity") if isinstance(returned, dict) else None
                    if (not isinstance(bound_identity, dict)
                            or bound_identity.get("context") != identity_context):
                        raise WorkflowError("Speaker identity review belongs to different evidence")
                if (identity_context is not None
                        and current_metadata.get("meeting_context") != identity_metadata.get("meeting_context")):
                    raise WorkflowError("Meeting context changed during speaker review")
                if uses_speaker_context:
                    current_context = current_metadata.get("meeting_context")
                    if current_context is not None:
                        current_context = meeting_context(current_context)
                    if current_context != speaker_context:
                        raise WorkflowError("Meeting context changed during notes review")
                review = returned.get("speaker_review") if isinstance(returned, dict) else None
                if review is not None and (not isinstance(review, dict) or review.get("context") != speaker_context):
                    raise WorkflowError("Speaker review belongs to different meeting context")
                # The caller owns the guest-only label even for a custom notes
                # command. Never accept additional names asserted by an adapter.
                if isinstance(returned, dict) and "meeting_title" in returned:
                    from .title_participants import bind_title_guests
                    returned = bind_title_guests(returned, transcript, identity_context, speaker_context,
                                                 owner_names=settings.get("title_owner_names", []))
                markdown = render_notes(returned, transcript)
                notes = staging / "notes"
                notes.mkdir()
                atomic_json(notes / "notes.json", returned)
                atomic_json(notes / "provenance.json", receipt)
                (notes / "source-transcript.json").write_bytes(notes_input)
                (notes / "notes.md").write_text(markdown, encoding="utf-8")
                if review is not None:
                    from .transcript_sources import render_reviewed_transcript
                    (notes / "transcript-reviewed.md").write_text(
                        render_reviewed_transcript(transcript, returned), encoding="utf-8")
                destination = result_dir / "notes"
                if destination.exists():
                    # A crash after publishing notes but before committing the
                    # receipt can reuse the already validated result.
                    existing = read_json(destination / "notes.json")
                    render_notes(existing, transcript)
                else:
                    os.replace(notes, destination)
            else:
                receipt = self.merge_external_receipt(receipt, returned)
            atomic_json(result_dir / (stage + "-receipt.json"), receipt)
            return receipt
        finally:
            shutil.rmtree(staging, ignore_errors=True)
