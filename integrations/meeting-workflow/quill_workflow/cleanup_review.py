"""Session-only confirmation and nonblocking status for one selected Processing copy."""
from html import escape
import secrets
import threading
import time

from . import drive_cleanup
from .review_ui import document


def _page(body):
    return document('<div class="error-page">' + body + '</div>')


def _form(path, step, token, text):
    style = ' class="danger"' if step == "confirm" else ' class="secondary"'
    return ('<form method="post" action="' + escape(path + 'clear-processing') + '">'
            '<button' + style + ' name="' + step + '" value="' + token + '">' + text + '</button></form>')


def _link(identity, label):
    return ('<a href="https://drive.google.com/drive/folders/' + escape(identity) +
            '" target="_blank" rel="noopener noreferrer">' + escape(label) + '</a>')


class CleanupReview:
    """Issue one-use tickets. The client never supplies a job, path, Google ID or account."""

    def __init__(self, state, config, path):
        self.state, self.config, self.path = state, config, path
        self.forms = {}
        self.active = None
        self.stopped = threading.Event()

    def _issue(self, pick, step, title):
        while len(self.forms) >= 32:
            self.forms.pop(next(iter(self.forms)))
        nonce = secrets.token_urlsafe(24)
        self.forms[nonce] = (step, pick.job, pick.revision, pick.phase, title, time.monotonic() + 600)
        return nonce

    def controls(self, job, detail, title, work, personal):
        try:
            pick = drive_cleanup.selection(self.state, job, detail)
        except Exception:
            # Missing proof must never break meeting details or enable cleanup.
            return {}
        primary = _link(pick.personal, "Open " + personal + " meeting folder")
        if pick.phase == "finished":
            return {"drive_link": primary, "cleanup_status": "Processing copy cleared"}
        if self.active and self.active.job == job and self.active.thread.is_alive():
            return {"drive_link": primary, "cleanup_status": "Checking Drive copies…"}
        original = _link(pick.processing, "Open " + work + " Processing copy")
        caption = "Clear Processing copy" if pick.phase == "ready" else "Review Processing cleanup"
        button = _form(self.path, "prepare", self._issue(pick, "prepare", title), caption)
        return {"drive_link": primary + " · " + original, "cleanup_controls": button}

    def _take(self, token, expected):
        step, job, revision, phase, title, expiry = self.forms.pop(token)
        if (expected != step or self.stopped.is_set() or expiry <= time.monotonic()
                or (self.active and self.active.thread.is_alive())):
            raise KeyError("Expired or busy")
        try:
            pick = drive_cleanup.selection(self.state, job, config_path=self.config)
        except Exception:
            raise KeyError("Unavailable") from None
        if pick.revision != revision or pick.phase != phase or pick.phase == "finished":
            raise KeyError("Changed")
        return pick, title

    def prepare(self, token, back):
        pick, title = self._take(token, "prepare")
        labels = pick.tasks["route"]["settings"]["drive_plan"]["labels"]
        work, personal = escape(labels["secondary"]), escape(labels["primary"])
        body = '<h1>Clear the Processing copy?</h1><h2>' + escape(title) + '</h2>'
        if pick.phase != "ready":
            body += '<p>Cleanup was interrupted. Some items may already be in Trash. Quill will check both locations again.</p>'
        body += ('<p>Quill will check the filed copy in ' + personal + ' Drive and move only the ' +
                 work + ' Processing copy to Google Drive Trash. Your filed copy stays in ' + personal + ' Drive.</p>')
        if pick.has_doc:
            body += '<p>Google keeps the Doc and the meeting folder as separate items in Trash. Restore both if needed.</p>'
        body += _form(self.path, "confirm", self._issue(pick, "confirm", title), "Move Processing copy to Trash")
        return _page(body + '<p><a href="' + escape(back(pick.job)) + '">Cancel</a></p>')

    def begin(self, token):
        pick, _ = self._take(token, "confirm")
        self.forms.clear()
        task = _Task(pick.job)
        def run():
            try:
                drive_cleanup.clear(self.state, self.config, pick.job, pick.revision, pick.phase, self.stopped.is_set)
                task.success = True
            except Exception as error:
                from .drive_issues import describe
                task.issue = describe(error, getattr(error, "drive_check", "Processing cleanup"))
                task.success = False
        task.thread = threading.Thread(target=run, name="processing-cleanup", daemon=True)
        task.thread.start()
        self.active = task
        return self.path + "clear-processing/" + task.ticket

    def status(self, ticket, back):
        task = self.active
        if not task or not secrets.compare_digest(task.ticket, ticket):
            raise KeyError("Expired")
        url = back(task.job)
        if task.thread.is_alive():
            page = _page('<h1>Checking both Drive copies…</h1><p>Quill will verify the files before moving anything to Trash.</p>'
                         '<p><a href="' + escape(url) + '">Back to meeting</a></p>')
            return 200, page.replace('</head>', '<meta http-equiv="refresh" content="3"></head>', 1), None
        if task.success:
            return 303, "", url
        return 409, _page('<h1>Cleanup not confirmed</h1><p>' + escape(task.issue) + '</p>'
                          '<p>Quill stopped. Check the filed copy, Processing and Google Drive Trash before trying again.</p>'
                          '<p><a href="' + escape(url) + '">Back to meeting</a></p>'), None

    def close(self):
        self.forms.clear()
        self.stopped.set()


class _Task:
    def __init__(self, job):
        self.job = job
        self.ticket = secrets.token_urlsafe(24)
        self.success = False
        self.issue = "Check both Drive locations before continuing."
        self.thread = None
