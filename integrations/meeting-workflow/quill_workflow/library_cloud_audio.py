"""On-demand playback of a final, verified audio file. Never play a staging copy."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import tempfile
from urllib.request import build_opener, ProxyHandler, Request

from .cloud_review import binding, open_review
from .cloud_drive import require
from .drive_destinations import live
from .drive_upload import _id
from .library_audio import _offset
from .resumable_drive import API, _NoRedirect
from .review_library import _recording_files, _settings_hash, meeting_detail
from .routing import route_folder_path, route_reader_emails


# Short clips and legacy compressed files use the original whole-file verifier.
MAX_BYTES = 512 * 1024 * 1024
SHORT_CLIP = 256 * 1024
MAX_STREAM_BYTES = 64 * 1024**3


def _reference(job, track, meta, media, journal, ticket):
    name, source = track["name"], track["kind"]
    item, = [f for f in journal["receipt"]["files"] if f["name"] == name]
    op = journal["operations"]["file:" + name]
    upload = op["resumable"]
    if not (op["transport"] == "google_drive_resumable" and upload["complete"] is True
            and upload["file_id"] == item["id"] == op["id"] and item["id"] in media["file_ids"]
            and item["verification"] == "metadata_and_checksum"
            and type(item["size"]) is int and 0 < item["size"] <= MAX_STREAM_BYTES
            and re.fullmatch("[a-f0-9]{64}", item["sha256"]) and upload["marker"] and upload["md5"]):
        return None
    stream = item["size"] > SHORT_CLIP and Path(name).suffix.lower() in (".caf", ".wav")
    if not stream and item["size"] > MAX_BYTES:
        return None
    # A link from another meeting or a previous private review version expires.
    identity = [job, ticket["binding"], ticket["ref"]["sha256"], item["id"], item["sha256"], source]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]
    public = dict(source=source, offset=_offset(meta, source), size=item["size"], key=key)
    ref = dict(public=public, file=item, folder=media["folder_id"], meeting=media["meeting_folder_id"],
               name=journal["receipt"]["meeting_folder_name"], md5=upload["md5"], marker=upload["marker"])
    if stream:
        public.update(stream=True, canDownload=item["size"] <= MAX_BYTES)
        ref.update(ticket_hash=_settings_hash(ticket), journal_hash=_settings_hash(journal))
    return ref


def references(job, metadata, media, journal, ticket):
    """Called only after _confirmed has checked the receipt, journal and frozen manifest."""
    if media.get("status") != "confirmed":
        return []
    result = []
    for track in _recording_files(metadata):
        if track["kind"] not in ("mic", "system"):
            continue
        try:
            value = _reference(job, track, metadata, media, journal, ticket)
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        if value:
            result.append(value)
    return result


def _path(settings, route, config, ref):
    view = live(config, settings, route)
    root = _id(view["drive_account"]["meetings_root_id"])
    require(root == settings["meetings_root_id"])
    company = next(c for c in view["route"]["companies"] if c["id"] == route["company_id"])
    viewers = route_reader_emails(route)
    parent, ancestors = root, {}
    for part in company.get("drive_folder_path", route_folder_path(route)):
        folder = _id(part["drive_folder_id"])
        ancestors[folder] = (parent, part["name"], viewers if folder == route["drive_folder_id"] else ())
        parent = folder
    require(parent == route["drive_folder_id"])
    ancestors[ref["meeting"]] = (parent, ref["name"], viewers)
    ancestors[ref["folder"]] = (ref["meeting"], "Recordings", viewers)
    return root, ancestors, viewers


def _verify(reader, settings, route, config, ref):
    root, ancestors, viewers = _path(settings, route, config, ref)
    reader.verify_path(root, ancestors)
    item = ref["file"]
    remote = reader.verify(reader.metadata(item["id"]), item["id"], ref["folder"],
                           item["name"], viewers, item["mime_type"])
    require(remote.get("md5Checksum") == ref["md5"] and str(remote.get("size")) == str(item["size"])
            and remote.get("appProperties") == {"quillUpload": ref["marker"], "quillSha256": item["sha256"]})
    return remote


def _download(reader, item):
    # No redirects, proxies, client-supplied URLs or access tokens in query strings.
    address = API + "/" + _id(item["id"]) + "?alt=media"
    reader.guard()
    token = reader.auth.access_token()
    reader.guard()
    request = Request(address, headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity"})
    return build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=45)


def _copy(reader, item, audio, guard):
    remaining = item["size"]
    digest = hashlib.sha256()
    with _download(reader, item) as response:
        require(response.status == 200 and response.headers.get("Content-Encoding", "identity") == "identity"
                and int(response.headers.get("Content-Length", remaining)) == remaining)
        while remaining:
            guard()
            block = response.read(min(remaining, 1024 * 1024))
            require(block and len(block) <= remaining)
            audio.write(block)
            digest.update(block)
            remaining -= len(block)
        require(not response.read(1) and digest.hexdigest() == item["sha256"])
    audio.seek(0)


@contextmanager
def opened(catalog, key, source, token, guard):
    job = catalog.jobs[key]
    entry = catalog.items[job]
    require(entry.get("cloud_only") and entry.get("filed") and not entry.get("archive_copy"))
    with open_review(catalog.state, job, catalog.config) as cloud:
        require(cloud is not None)
        value = meeting_detail(catalog.state, job, config=catalog.config, recent=True)
        require(value and not value.get("archive_copy"))
        ref, = [r for r in value.get("_playback", []) if r["public"]["key"] == token
                and r["public"]["source"] == source]
        require(ref["file"]["size"] <= MAX_BYTES)
        _, settings, route = binding(catalog.state, job)
        reader = cloud.storage.reader
        guard()
        _verify(reader, settings, route, cloud.config, ref)
        guard()
        # Anonymous temporary file. Nothing is returned before the entire digest,
        # destination, viewers and account have been checked a second time.
        with tempfile.TemporaryFile() as temp:
            _copy(reader, ref["file"], temp, guard)
            guard()
            _verify(reader, settings, route, cloud.config, ref)
            cloud.guard()
            guard()
            yield temp, Path(ref["file"]["name"]).suffix.lower()
