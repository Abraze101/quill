"""The optional, one-meeting coaching action on the existing local review page."""
from contextlib import closing
import hashlib
from html import escape
import json
from pathlib import Path
import secrets
import sqlite3
import stat
import threading
import time

from . import coaching, inference
from .local_deletion import stopped_jobs
from .pipeline import WorkflowError
from .recording_safety import RecordingSafetyHold, read_safety
from .review_library import _Sources, meeting_detail
from .review_ui import document

_UNAVAILABLE = (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error,
                WorkflowError, RecordingSafetyHold)


def _revision(source):
    return hashlib.sha256(json.dumps(source, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _allowed(state, config, job, directory):
    """Require the original approved session and a still-enabled standard notes provider."""
    try:
        settings = json.loads(config.read_text())
        if not inference.managed("notes", settings["notes"]) or job in stopped_jobs(state, job):
            return False
        if directory is None:
            from .cloud_review import archived, binding
            ticket = archived(state, job)
            return bool(ticket and ticket["binding"] == binding(state, job)[0])
        root = Path(settings.get("recordings_root") or "~/Recordings").expanduser().resolve()
        if not directory.is_absolute() or directory == root or not directory.is_relative_to(root):
            return False
        with closing(sqlite3.connect((state / "jobs.sqlite3").as_uri() + "?mode=ro",
                                     uri=True, timeout=0.2)) as db:
            binding = db.execute("SELECT session_id,device,inode FROM recording_safety_bindings WHERE job=?",
                                 (job,)).fetchone()
        if not binding or not binding[0] or directory.resolve() != directory:
            return False
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or binding[1:] != (info.st_dev, info.st_ino):
            return False
        read_safety(directory, required=True, expected_session_id=binding[0])
        return True
    except _UNAVAILABLE:
        return False


def _verified_folder(state, job, directory):
    """Check the manifest from the queue without opening any media files."""
    with closing(_Sources(state)) as saved:
        manifest = saved.json(f"recordings/{job}/manifest.json", 1_000_000)
    with closing(_Sources(directory)) as live:
        meta = live.read("meta.json", 100_000)
    expected = manifest.get("meta.json") if isinstance(manifest, dict) else None
    return (isinstance(meta, bytes) and isinstance(expected, dict) and len(meta) == expected.get("size")
            and hashlib.sha256(meta).hexdigest() == expected.get("sha256"))


class Selection:
    def __init__(self, state, config):
        self.state, self.config = Path(state).absolute(), Path(config).expanduser().absolute()

    def current(self, job, detail=None):
        if detail is None:
            detail = meeting_detail(self.state, job, private=True, config=self.config)
        source = (detail or {}).get("coaching_source")
        if not isinstance(source, dict) or not source.get("segments"):
            raise KeyError("Private review unavailable")
        if detail.get("cloud_only") and _allowed(self.state, self.config, job, None):
            return source, None
        if not detail.get("local_folder"):
            raise KeyError("Recording approval changed")
        directory = Path(detail["local_folder"])
        if not (_allowed(self.state, self.config, job, directory)
                and _verified_folder(self.state, job, directory)):
            raise KeyError("Recording approval changed")
        return source, directory

    def revision(self, job, detail=None):
        try:
            return _revision(self.current(job, detail)[0])
        except _UNAVAILABLE:
            return None

    def coach(self, job, revision, disconnected):
        source, directory = self.current(job)
        if not revision or _revision(source) != revision:
            raise KeyError("Review selection changed")
        result = coaching.review(source, cancelled=lambda: disconnected() or not _allowed(
            self.state, self.config, job, directory))
        if disconnected() or self.revision(job) != revision:
            raise KeyError("Review selection changed")
        return result


class PrivateReview:
    """Single-use form and a short-lived result. Only the model call runs off the server thread."""
    def __init__(self, state, config):
        self.selection = Selection(state, config)
        self.forms = {}
        self.active = None

    def form(self, job, detail, path):
        revision = self.selection.revision(job, detail)
        if not revision:
            return ""
        nonce = secrets.token_urlsafe(24)
        if len(self.forms) >= 32:
            self.forms.pop(next(iter(self.forms)))
        self.forms[nonce] = (job, revision, time.monotonic() + 600)
        return ('<details class="meeting-actions"><summary>Private sales coaching</summary>'
                '<p>Send this transcript once to GPT-6.3 Astra through your signed-in ChatGPT account. '
                'Spoken names may appear in the text. Audio stays out of the request. '
                'Quill keeps the review out of notes, sharing and Drive.</p>'
                '<form method="post" action="' + escape(path + 'coach') + '">'
                '<button name="consent" value="' + nonce + '">Review this transcript</button>'
                '</form></details>')

    def begin(self, nonce):
        job, revision, expires = self.forms.pop(nonce)
        self.expire()
        if self.active or time.monotonic() >= expires or self.selection.revision(job) != revision:
            raise KeyError("Review no longer available")
        work = _Review(self.selection, job, revision)
        work.thread.start()
        self.active = work
        return work.ticket

    def take(self, ticket):
        self.expire()
        work = self.active
        if not work or not secrets.compare_digest(work.ticket, ticket):
            raise KeyError("Invalid review")
        work.last_seen = time.monotonic()
        if work.thread.is_alive():
            return work.job, None
        self.active = None
        if work.answer is None:
            raise WorkflowError("Private review unavailable")
        if self.selection.revision(work.job) != work.revision:
            raise KeyError("Review selection changed")
        return work.job, work.answer

    def expire(self):
        if self.active and time.monotonic() - self.active.last_seen > 20:
            self.close()

    def close(self):
        if self.active:
            self.active.cancel.set()
            self.active = None


class _Review:
    def __init__(self, selection, job, revision):
        self.job, self.revision = job, revision
        self.ticket = secrets.token_urlsafe(24)
        self.cancel = threading.Event()
        self.last_seen = time.monotonic()
        self.answer = None

        def run():
            try:
                self.answer = selection.coach(job, revision, self.cancel.is_set)
            except Exception:
                # Provider errors can contain private content. Never log or render them.
                self.answer = None

        # Wait for bounded subprocess cleanup when the native launcher closes the server.
        self.thread = threading.Thread(target=run, name="private-coaching", daemon=False)


def _time(ms):
    minutes, rest = divmod(ms, 60_000)
    seconds, fraction = divmod(rest, 1000)
    return f"{minutes}:{seconds:02d}" + (f".{fraction:03d}".rstrip("0") if fraction else "")


def page(back, answer):
    body = ('<section class="meeting-main"><div class="meeting-document">'
            '<a class="back" href="' + escape(back) + '">Back to notes</a>'
            '<h1>Private sales coaching</h1>')
    if answer is None:
        body += '<p role="status">Reviewing this transcript… Keep this page open.</p></div></section>'
        return document(body).replace('</head>', '<meta http-equiv="refresh" content="2"></head>', 1)
    body += '<p class="muted">Private suggestions. Quill won’t add them to the meeting or send them.</p>'
    if answer["incomplete"]:
        body += '<p>Only part of this call was captured. These suggestions cover that excerpt.</p>'
    body += '<div class="notes-document">'
    for key, title in (("discovery", "Discovery"), ("objections", "Objections"),
                       ("missed_questions", "Questions to revisit"), ("follow_up", "Suggested follow-up"),
                       ("next_step", "One next step")):
        body += '<h2>' + title + '</h2>'
        items = answer["sections"][key]
        if not items:
            body += '<p class="muted">Insufficient evidence in this transcript.</p>'
        for item in items:
            body += '<p>' + escape(item["suggestion"]) + '</p>'
            for source in item["sources"]:
                body += ('<p><span class="muted">' + _time(source["start_ms"]) + ' · '
                         + escape(source["speaker"] or "Unknown speaker") + ' — “' + escape(source["quote"]) + '”</span></p>')
    if answer["timing"]:
        body += '<h2>Transcript timing</h2><p class="muted">Segment estimates only. Astra received text only.</p>'
        for row in answer["timing"]:
            body += '<p>' + _time(row["start_ms"]) + '–' + _time(row["end_ms"]) + ' · ' + escape(row["text"]) + '</p>'
    return document(body + '</div></div></section>')
