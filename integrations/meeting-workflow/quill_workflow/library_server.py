"""Short-lived Library companion to the existing, script-free approval server."""
from contextlib import contextmanager
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import select
import socket
from socketserver import TCPServer
import sqlite3
import threading
import time

from . import library_collections as collections, library_drive as drive
from .library_audio import serve_audio
from .library_search import search
from .library_stream import StreamReferences, serve_stream
from .pipeline import load_config, WorkflowError
from .recent_library import Catalog

_ASSETS = {"": ("index.html", "text/html"), "library.css": ("library.css", "text/css"),
           **{name: (name, "text/javascript") for name in ("library.js", "reader.js", "player.js", "stream.js", "ui.js", "search.js")}}
_DIRECTORY = Path(__file__).resolve().parents[1] / "library"
_ROUTES = re.compile(r"api/([0-9a-f]{32})/(meeting/[0-9a-f]{24}|audio/[0-9a-f]{24}/(?:mic|system)"
                     r"|(?:play|stream)/[0-9a-f]{24}/(?:mic|system)/[0-9a-f]{32}"
                     r"|folders/(?:primary|secondary)(?:/[0-9a-f]{32}){0,12}|collections|search)")


class _SearchBusy(Exception):
    pass


class _SearchSlots:
    """Share the read budget fairly across windows, including after Stop."""

    def __init__(self, limit):
        self.available = limit
        self.max_waiting = 2 * limit
        self.waiting = []
        self.changed = threading.Condition()

    @contextmanager
    def take(self, present):
        token = object()
        with self.changed:
            if len(self.waiting) >= self.max_waiting:
                raise _SearchBusy()
            self.waiting.append(token)
            self.changed.notify_all()
            try:
                while not self.available or self.waiting[0] is not token:
                    self.changed.wait(timeout=0.2)
                    present()
                self.available -= 1
            finally:
                self.waiting.remove(token)
                self.changed.notify_all()
        try:
            present()
            yield
        finally:
            with self.changed:
                self.available += 1
                self.changed.notify_all()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def end_headers(self):
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                         "media-src 'self' blob:; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'none'")
        super().end_headers()

    def reply(self, status, result, mime="application/json"):
        if mime == "application/json":
            result = json.dumps(result, ensure_ascii=True, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(result)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(result)

    def dispatch(self):
        post = self.command == "POST"
        if (self.headers.get_all("Host", []) != [self.server.host]
                or self.headers.get_all("Origin", [self.server.origin]) != [self.server.origin]
                or not self.path.startswith(self.server.prefix)):
            return self.reply(403, {})
        path = self.path[len(self.server.prefix):]
        if path in _ASSETS and not post:
            name, mime = _ASSETS[path]
            return self.reply(200, self.server.assets[name], mime)
        if (post and self.headers.get_all("Origin", []) != [self.server.origin]
                or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
            return self.reply(403, {})
        match = _ROUTES.fullmatch(path)
        if not match and path != "api/index":
            return self.reply(404, {})
        route = match[2].split("/") if match else ["index"]
        kind = route[0]
        if post != (kind in ("collections", "search")) or (self.command == "HEAD" and kind != "audio"):
            return self.reply(405, {})
        if kind != "audio" and self.headers.get_all("X-Quill-Library", []) != ["1"]:
            return self.reply(403, {})
        review = self.server.review
        config = load_config(review.cloud_config)
        revision = drive.revision(config)

        def guard():
            if (self.server.closing.is_set() or revision != drive.revision(load_config(review.cloud_config))
                    or (match and match[1] != revision)):
                raise drive.Changed("Library configuration changed.")

        guard()
        # Build a search snapshot only after the wait. A meeting can be
        # filed, corrected or removed while another window holds a slot.
        catalog = None if kind == "search" else Catalog(review, config)
        if kind == "index":
            data = collections.snapshot(catalog.state, catalog.local)
            result = dict(entries=catalog.entries(), accounts=drive.accounts(config),
                          collections=data, revision=revision, review=review.review_url)
        elif kind == "folders":
            result = drive.branch(config, route[1], route[2:], catalog.matches, guard)
        elif kind == "meeting":
            result = catalog.detail(route[1], self.server.streams)
        elif kind == "audio":
            guard()
            return serve_audio(self, catalog, route[1], route[2], guard, head=self.command == "HEAD")
        elif kind in ("play", "stream"):
            if self.headers.get_all("Range"):
                return self.reply(400, {})
            if not self.server.downloads.acquire(blocking=False):
                return self.reply(429, {})

            def connected():
                if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                    raise BrokenPipeError()
                guard()

            try:
                connected()
                if kind == "stream":
                    return serve_stream(self, catalog, *route[1:], connected, revision)
                return serve_audio(self, catalog, route[1], route[2], connected, token=route[3])
            finally:
                self.server.downloads.release()
        else:
            if (self.headers.get_all("Content-Type", []) != ["application/json"]
                    or len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get("Transfer-Encoding")):
                return self.reply(400, {})
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 64_000:
                return self.reply(413, {})
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                return self.reply(400, {})
            guard()
            if kind == "search":
                def present():
                    if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                        raise BrokenPipeError()
                    guard()

                slots = self.server.drive_searches if body.get("cloud") is True else self.server.local_searches
                with slots.take(present):
                    result = search(Catalog(review, config), body, present)
            else:
                result = collections.change(catalog.state, body, catalog.local)
        guard()
        self.reply(200, result)

    def do_GET(self):
        try:
            self.dispatch()
        except (ConnectionError, TimeoutError):
            return
        except _SearchBusy:
            self.reply(429, {})
        except (collections.Conflict, drive.Changed):
            self.reply(409, {})
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
            self.reply(400, {})
        except (WorkflowError, OSError, sqlite3.Error, HTTPException):
            self.reply(503, {})

    do_HEAD = do_POST = do_GET


class LibraryServer(ThreadingHTTPServer):
    """Keep slow reads off the approval and recording paths, with a bounded lifetime."""
    daemon_threads = True

    def __init__(self, review):
        self.review = review
        self.assets = {name: (_DIRECTORY / name).read_bytes() for name, _ in _ASSETS.values()}
        self.closing = threading.Event()
        self.limit = threading.BoundedSemaphore(12)
        self.downloads = threading.BoundedSemaphore(2)
        # At most three active and six queued searches. Leave capacity for
        # refresh, detail and playback even with several search tabs open.
        self.local_searches = _SearchSlots(1)
        self.drive_searches = _SearchSlots(2)
        self.streams = StreamReferences()
        self.playback_until = 0
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = "127.0.0.1:" + str(self.server_address[1])
        self.origin = "http://" + self.host
        self.prefix = "/" + secrets.token_urlsafe(32) + "/"
        self.url = self.origin + self.prefix

    def playback_progress(self):
        # Only a completed, verified window can extend an active stream.
        # An open tab, a failed request or the ordinary index never does.
        self.playback_until = time.monotonic() + 60

    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def process_request(self, request, client_address):
        if not self.limit.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.limit.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.limit.release()

    def handle_error(self, request, client_address):
        # Never log session URLs or meeting content.
        pass


@contextmanager
def recent_window(review):
    with LibraryServer(review) as library:
        thread = threading.Thread(target=library.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        review.library_url = library.url
        try:
            yield library
        finally:
            review.library_url = None
            library.closing.set()
            library.shutdown()
            thread.join(timeout=3)
