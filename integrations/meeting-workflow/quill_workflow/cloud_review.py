"""Private, bounded review data. Resolve only the selected meeting, never the index.

The local receipt pins a single Drive file and byte hash. A read returns memory
only. No file names from a remote archive are extracted onto the Mac.
"""
import base64
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import zlib

from .cloud_drive import PrivateDrive, digest, private_dir, require
from .drive_destinations import live
from .drive_issues import describe
from .local_deletion import stopped_jobs
from .pipeline import WorkflowError, atomic_json, load_config, read_json

POLICY = "drive_then_trash_v1"
JOB = re.compile(r"[a-f0-9]{24}\Z")
REQUIRED = {"recordings/meta.json", "recordings/manifest.json", "recordings/recording-safety.json",
            "results/notes/notes.json", "results/notes/provenance.json", "results/notes/notes.md",
            "results/notes/source-transcript.json"}
TRANSCRIPTS = {"results/input/transcript.json", "recordings/transcript.json"}
EDITABLE = {"results/speakers/" + part for part in (
    "corrections.json", "notes.json", "notes-binding.json", "review.json")}
ALLOWED = REQUIRED | TRANSCRIPTS | EDITABLE | {
    "recordings/speaker-activity.json", "recordings/transcript.md", "results/speaker-context.json"}
MAX_PLAIN = 128 * 1024 * 1024
_current = ContextVar("quill_selected_cloud_record", default=None)


class Unavailable(WorkflowError):
    """A safe message suitable for returning to the selected review."""


def activation(config):
    """An explicit cutoff. Invalid or disabled policy never affects normal filing."""
    block = config.get("cloud_retention")
    if not isinstance(block, dict) or block.get("policy") != POLICY:
        return None
    since = block.get("since")
    if type(since) in (int, float) and 0 < since < 253402300800 and math.isfinite(since):
        return since


def eligible(config, metadata):
    since = activation(config)
    if since is None:
        return False
    try:
        started = datetime.fromisoformat(metadata["started"].replace("Z", "+00:00"))
        return started.tzinfo is not None and started.timestamp() >= since and bool(metadata["ended"])
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, OSError):
        return False


def path_for(state, job):
    require(isinstance(job, str) and JOB.fullmatch(job))
    return Path(state).absolute() / "cloud" / (job + ".json")


def record(state, job):
    if not isinstance(job, str) or not JOB.fullmatch(job):
        return None
    path = path_for(state, job)
    if not os.path.lexists(path):
        return None
    require(path.parent == private_dir(Path(state).absolute()) and not path.is_symlink() and path.is_file())
    value = read_json(path, 512_000)
    require(isinstance(value, dict) and value.get("job") == job and value.get("version") == 1
            and value.get("phase") in ("checking", "uploading", "verified", "moving", "dispatching", "cloud")
            and (value.get("issue") is None or isinstance(value["issue"], str)))
    if value["phase"] == "cloud":
        require(isinstance(value.get("summary"), dict) and isinstance(value.get("ref"), dict)
                and isinstance(value.get("binding"), str))
    return value


def save(state, value):
    path = path_for(state, value["job"])
    require(path.parent == private_dir(Path(state).absolute()) and not path.is_symlink())
    atomic_json(path, value)


def archived(state, job):
    item = record(state, job)
    return item if item and item["phase"] == "cloud" else None


def previous(queue, session_id):
    """A restored Trash item cannot trigger another upload or another cleanup."""
    if not session_id:
        return None
    for row in queue.db.execute("SELECT job FROM recording_safety_bindings WHERE session_id=? COLLATE NOCASE", (session_id,)):
        saved = record(queue.state, row[0])
        if saved and saved["phase"] in ("moving", "dispatching", "cloud"):
            return row[0]


def relative(job, member):
    area, name = member.split("/", 1)
    return area + "/" + job + "/" + name


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def pack(job, members):
    require(JOB.fullmatch(job) and REQUIRED <= members.keys() <= ALLOWED and members.keys() & TRANSCRIPTS)
    require(all(isinstance(v, bytes) and 0 < len(v) <= 20_000_000 for v in members.values()))
    body = _encode({"version": 1, "job": job,
                    "files": {k: base64.b64encode(v).decode("ascii") for k, v in members.items()}})
    require(len(body) <= MAX_PLAIN)
    return zlib.compress(body)


def unpack(job, raw):
    stream = zlib.decompressobj()
    plain = stream.decompress(raw, MAX_PLAIN + 1)
    require(len(plain) <= MAX_PLAIN and stream.eof and not stream.unused_data)
    from .review_library import _object, _nonfinite
    data = json.loads(plain, object_pairs_hook=_object, parse_constant=_nonfinite)
    require(set(data) == {"version", "job", "files"} and data["version"] == 1 and data["job"] == job)
    members = data["files"]
    require(isinstance(members, dict) and REQUIRED <= members.keys() <= ALLOWED and members.keys() & TRANSCRIPTS)
    result = {name: base64.b64decode(encoded, validate=True) for name, encoded in members.items()}
    require(all(0 < len(v) <= 20_000_000 for v in result.values()))
    return result


def enrolled(state, job):
    if not isinstance(job, str) or not JOB.fullmatch(job):
        return False
    path = Path(state) / "jobs.sqlite3"
    if not path.exists():
        return False
    require(path.resolve() == path and path.is_file())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT settings FROM tasks WHERE job=? AND stage='archive'", (job,)).fetchone()
    if row and json.loads(row[0]).get("cloud_retention") == POLICY:
        return True
    return bool(row and (record(state, job) or {}).get("recovered_enrollment")
                and binding(state, job)[1].get("cloud_retention") == POLICY)


def filing_binding(state, job):
    """Fingerprint the settled local job, including its original, unmodified filing receipts."""
    require(JOB.fullmatch(job) and job not in stopped_jobs(state, job))
    path = Path(state) / "jobs.sqlite3"
    require(path.resolve() == path and path.is_file())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        rows = db.execute("SELECT stage,status,settings,receipt FROM tasks WHERE job=? ORDER BY stage", (job,)).fetchall()
        identity = db.execute("SELECT session_id,device,inode FROM recording_safety_bindings WHERE job=?", (job,)).fetchone()
        settled = db.execute("SELECT settled FROM recording_handoffs WHERE job=?", (job,)).fetchone()
    require(identity and identity[0] and settled == (1,))
    require({r[0] for r in rows} == {"archive", "publish", "notes", "route", "processing_media", "processing_notes"}
            and all(r[1] == "succeeded" and r[3] for r in rows))
    settings = {r[0]: json.loads(r[2]) for r in rows}
    route = json.loads(next(row[3] for row in rows if row[0] == "route"))["route"]
    return digest(_encode([job, identity, rows])), settings["archive"], route


def binding(state, job):
    """Keep authorization and queue receipts on the Mac. They never come from Drive."""
    fingerprint, saved, route = filing_binding(state, job)
    if saved.get("cloud_retention") != POLICY:
        # An older release could drop both enrollment fields on manual retry.
        # An explicit recovery needs a local pre-retry settings fingerprint
        # and an exact match to the completed job. Never infer it from age.
        ticket = record(state, job)
        require(ticket and ticket.get("binding") == fingerprint
                and not {"cloud_retention", "cloud_since"}.intersection(saved))
        proof = ticket.get("recovered_enrollment")
        require(isinstance(proof, dict) and set(proof) == {"since", "settings_sha256"})
        since = activation({"cloud_retention": {"policy": POLICY, "since": proof["since"]}})
        require(since is not None)
        saved = dict(saved, cloud_retention=POLICY, cloud_since=since)
        require(digest(json.dumps(saved, sort_keys=True).encode()) == proof["settings_sha256"])
    return fingerprint, saved, route


def config_file(path=None):
    return Path(path or "~/.config/quill/workflow.json").expanduser().absolute()


def selected(state, job):
    current = _current.get()
    return current if current and current.state == Path(state).absolute() and current.job == job else None


def read_part(state, path):
    current = _current.get()
    if current is None or current.state != Path(state).absolute():
        return False, None
    parts = str(path).split("/", 2)
    if len(parts) != 3 or parts[1] != current.job:
        return False, None
    key = parts[0] + "/" + parts[2]
    return key in ALLOWED, current.files.get(key)


class _Selected:
    def __init__(self, state, job, ticket, config, check=None):
        self.check = check
        self.state, self.job, self.ticket = Path(state).absolute(), job, ticket
        self.config_path = config_file(config)
        self.config = load_config(self.config_path)
        fingerprint, settings, route = binding(self.state, job)
        require(fingerprint == ticket["binding"])
        view = live(self.config, settings, route)
        self.storage = PrivateDrive(self.state, view, settings["drive_key"], self.guard)
        self.files = unpack(job, self.storage.read(job, ticket["ref"], interactive=True))
        approval = json.loads(self.files["recordings/recording-safety.json"])
        require(approval.get("phase") == "finished" and approval.get("review_status") == "approved")
        self.guard()

    @property
    def transcript(self):
        return self.files.get("results/input/transcript.json") or self.files["recordings/transcript.json"]

    def approved_route(self, frozen):
        from .routing import RoutingReviews
        self.guard()
        with closing(RoutingReviews(self.state)) as reviews:
            return reviews.route(self.job, self.transcript, frozen["companies"])

    def guard(self):
        # A stopped Library search can release its slot between Drive calls.
        if self.check is not None:
            self.check()
        require(self.ticket == archived(self.state, self.job) and self.config == load_config(self.config_path)
                and binding(self.state, self.job)[0] == self.ticket["binding"])

    def update(self, changes):
        """The caller owns the job lease. Commit the new pointer only after readback."""
        require(changes and changes.keys() <= EDITABLE)
        self.guard()
        next_files = dict(self.files)
        next_files.update({k: _encode(v) for k, v in changes.items()})
        if next_files == self.files:
            return
        raw = pack(self.job, next_files)
        pending = self.ticket.get("pending")
        if not pending or pending["sha256"] != digest(raw):
            pending = self.storage.prepare(raw)
            self.guard()
            self.ticket = dict(self.ticket, pending=pending)
            save(self.state, self.ticket)
        self.storage.write(self.job, pending, raw)
        self.guard()
        updated = dict(self.ticket, ref=pending)
        del updated["pending"]
        save(self.state, updated)
        self.ticket, self.files = updated, next_files


@contextmanager
def open_review(state, job, config=None, *, check=None):
    """Nested consumers share one verified in-memory snapshot for this action."""
    current = selected(state, job)
    if current is not None:
        yield current
        return
    try:
        item = archived(state, job)
        current = _Selected(state, job, item, config, check) if item else None
    except Exception as error:
        raise Unavailable(describe(error, "Private review data")) from None
    token = _current.set(current)
    try:
        yield current
    finally:
        _current.reset(token)
