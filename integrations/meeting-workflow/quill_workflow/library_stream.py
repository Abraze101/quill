"""Read just the selected frames from a filed, receipt-bound Drive channel."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from copy import copy
from pathlib import Path
import re
import threading
from urllib.parse import urlencode

from . import library_cloud_audio as cloud, library_pcm as pcm
from .cloud_drive import PrivateDrive, require
from .cloud_review import archived, binding
from .drive_destinations import live
from .drive_files import DETAIL, DriveReads
from .drive_upload import _id
from .pipeline import load_config
from .resumable_drive import API
from .review_library import _Sources, _settings_hash
from .review_reads import read_connections


class StreamReferences:
    """Only the selected meeting's verified detail can issue a playback handle.

    Bound the lifetime to this review server. Never cache media, permissions,
    transcript text or metadata responses. Reuse the normal expiring Drive
    sign-in only within the same account and configuration.
    """
    def __init__(self):
        self.lock = threading.Lock()
        self.refs = OrderedDict()
        self.auth = {}

    def remember(self, job, ref):
        key = (job, ref["public"]["source"], ref["public"]["key"])
        with self.lock:
            self.refs[key] = (ref, None)
            self.refs.move_to_end(key)
            if len(self.refs) > 128:
                self.refs.popitem(last=False)

    def lookup(self, key):
        with self.lock:
            return self.refs[key]

    def parsed(self, key, ref, layout):
        with self.lock:
            if key in self.refs and self.refs[key][0] is ref:
                self.refs[key] = (ref, layout)

    def access_token(self, revision, storage):
        with self.lock:
            key = (revision, storage.bucket)
            if len(self.auth) > 4:
                self.auth.clear()
            auth, lock = self.auth.setdefault(key, (storage.auth, threading.Lock()))
        with lock:
            return auth.access_token()


def _local(catalog, job, ref):
    ticket = archived(catalog.state, job)
    require(ticket and _settings_hash(ticket) == ref["ticket_hash"])
    fingerprint, settings, route = binding(catalog.state, job)
    require(ticket["binding"] == fingerprint)
    with closing(_Sources(catalog.state)) as sources:
        journal = sources.json(f"results/{job}/drive-archive.json")
        require(isinstance(journal, dict) and _settings_hash(journal) == ref["journal_hash"])
    return ticket["ref"], settings, route


class _Snapshot(DriveReads):
    """Supply a single, freshly fetched round to the existing two verifiers."""
    def __init__(self, owner, items):
        self.owner, self.items = owner, items

    def metadata(self, identity):
        return self.items[identity]

    def metadata_group(self, identities):
        return {identity: self.metadata(identity) for identity in identities}


def _range(get, token, url, size, offset, count):
    require(0 <= offset < offset + count <= size and count <= 4096 * 1024)
    interval = f"{offset}-{offset + count - 1}"
    response = get("GET", url, headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity",
                                       "Range": "bytes=" + interval},
                   body=None, timeout=30, max_response=count)
    headers = {name.lower(): value for name, value in response.headers.items()}
    require(response.status == 206 and headers.get("content-range") == f"bytes {interval}/{size}"
            and headers.get("content-encoding", "identity") == "identity"
            and headers.get("content-length", str(count)) == str(count) and len(response.body) == count)
    return response.body


@contextmanager
def verified_ranges(storage, ids, item, authorize, check, guard):
    """Check the exact Drive tree on either side of the bytes, before serving.

    Older receipts pin a whole-file digest, not per-block digests. Require
    Drive's own SHA-256 in addition to the upload marker and MD5, use TLS
    against a fixed origin, and reject any intervening version change.
    """
    ids = tuple(_id(i) for i in ids)
    require(1 <= len(ids) <= 24 and len(set(ids)) == len(ids) and item["id"] in ids)
    query = {"fields": DETAIL + ",version,sha256Checksum"}
    allowed = {API + "/" + i + "?" + urlencode(query): i for i in ids}
    url = API + "/" + item["id"] + "?alt=media"
    allowed[url] = item["id"]
    guard()
    with read_connections(ids, allowed.get) as get, ThreadPoolExecutor(max_workers=8) as pool:
        token = authorize()
        reader = copy(storage.reader)
        reader.request = get

        def metadata(i):
            value = reader._send("GET", "/" + i, query, token)
            require(value.get("id") == i and re.fullmatch("[0-9]{1,24}", str(value.get("version"))))
            return value

        def verify():
            guard()
            group = dict(zip(ids, pool.map(metadata, ids)))
            guard()
            check(_Snapshot(storage.owner, group))
            require(group[item["id"]].get("sha256Checksum") == item["sha256"])
            return tuple(group[i]["version"] for i in ids)

        def take(offset, count):
            guard()
            data = _range(get, token, url, item["size"], offset, count)
            guard()
            return data

        before = verify()
        yield take
        require(before == verify())


def _window(catalog, job, ref, layout, start_ms, frame, authorize, guard, *, short):
    private, saved, route = _local(catalog, job, ref)
    config = load_config(catalog.config)
    guard()
    storage = PrivateDrive(catalog.state, live(config, saved, route), saved["drive_key"], guard)
    root, ancestors, _ = cloud._path(saved, route, config, ref)
    item = ref["file"]
    ids = [root, *ancestors, item["id"], private["parent"], private["id"]]

    def check(snapshot):
        storage._check(job, private, reader=snapshot)
        require(snapshot.metadata(private["id"]).get("sha256Checksum") == private["sha256"])
        cloud._verify(snapshot, saved, route, config, ref)

    with verified_ranges(storage, ids, item, lambda: authorize(storage), check, guard) as take:
        if layout is None:
            prefix = take(0, min(item["size"], 64 * 1024))
            layout = pcm.parse(prefix, item["size"], Path(item["name"]).suffix.lower())
        first, count, offset, length, header = layout.window(start_ms, frame, short=short)
        audio = take(offset, length)
    guard()
    _local(catalog, job, ref)
    return layout, first, count, header + audio


def serve_stream(handler, catalog, key, source, token, guard, revision):
    start = handler.headers.get_all("X-Quill-Start", [])
    frame = handler.headers.get_all("X-Quill-Frame", [])
    short = handler.headers.get_all("X-Quill-Fill", [])
    values = start + frame
    if (len(values) != 1 or not re.fullmatch("[0-9]{1,12}", values[0])
            or short and (short != ["short"] or not frame)):
        return handler.reply(400, {})
    job = catalog.jobs[key]
    entry = catalog.items[job]
    require(entry.get("cloud_only") and entry.get("filed") and not entry.get("archive_copy"))
    streams = handler.server.streams
    handle = (job, source, token)
    ref, layout = streams.lookup(handle)

    def authorize(storage):
        return streams.access_token(revision, storage)

    try:
        layout, first, count, data = _window(catalog, job, ref, layout,
                                             int(start[0]) if start else None,
                                             int(frame[0]) if frame else None, authorize, guard, short=bool(short))
    except pcm.Unsupported:
        return handler.reply(415, {})
    except IndexError:
        return handler.reply(416, {})
    guard()
    streams.parsed(handle, ref, layout)
    handler.send_response(200)
    handler.send_header("Content-Type", "audio/wav")
    handler.send_header("Content-Length", str(len(data)))
    for name, value in (("Frame", first), ("Frames", count), ("Rate", layout.rate), ("Total", layout.total)):
        handler.send_header("X-Quill-" + name, str(value))
    handler.end_headers()
    handler.wfile.write(data)
    handler.server.playback_progress()
