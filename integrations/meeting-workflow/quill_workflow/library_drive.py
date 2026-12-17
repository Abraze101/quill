"""Read a live Drive branch on demand. The client never supplies Google IDs or paths."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode

from .cloud_drive import FOLDER
from .drive_destinations import ACTIVE, OTHER, PRIMARY, project
from .drive_files import DETAIL, DriveReads, WorkFiles
from .drive_upload import FOLDER_MIME, _id
from .google_drive_auth import GoogleDriveAuth, DRIVE_SCOPE, FILE_SCOPE
from .pipeline import WorkflowError
from .resumable_drive import API, _verify_access
from .review_reads import read_connections, ReusedConnectionClosed
from .review_library import _text

_FIELDS = ("nextPageToken,incompleteSearch,files(id,name,parents,mimeType,trashed,driveId,"
           "appProperties,owners(me,emailAddress))")
_DOC = "application/vnd.google-apps.document"


class Changed(WorkflowError):
    """Throw away an old selection instead of carrying it into a different account."""


def _check(valid):
    if not valid:
        raise Changed("Refresh this Drive folder.")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


def revision(config):
    """Bind selections to the same setup, including replacement of a credential file."""
    stamps = []
    for block in (config.get("archive"), config.get(ACTIVE)):
        try:
            info = Path(block["large_files"]["credentials_file"]).expanduser().lstat()
            stamps.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
        except (KeyError, TypeError, OSError, ValueError):
            stamps.append(None)
    return _hash([config, stamps])


def accounts(config):
    block = config.get(ACTIVE) or {}
    if isinstance(block, dict) and block.get("enabled") is True:
        return [{"key": key, "label": _text(block.get(key + "_label")) or label}
                for key, label in ((OTHER, "Work"), (PRIMARY, "Personal"))]
    if config.get("drive_account"):
        return [{"key": PRIMARY, "label": "Google"}]
    return []


def _owned(item, owner):
    owners = item.get("owners") or []
    return (item.get("trashed") is False and not item.get("driveId")
            and len(owners) == 1 and owners[0].get("me") is True
            and (owners[0].get("emailAddress") or "").casefold() == owner.casefold())


def _visible(item):
    name = item.get("name") or ""
    props = item.get("appProperties") or {}
    return (bool(_text(name)) and name.casefold() != FOLDER.casefold()
            and not name.casefold().endswith(".quill") and not name.startswith(".")
            and not any(k in props for k in ("quillReviewStore", "quillReview")))


def _children(reader, parent, owner, folders_only):
    query = "'" + _id(parent) + "' in parents and trashed=false"
    if folders_only:
        query += " and mimeType='" + FOLDER_MIME + "'"
    args = dict(q=query, spaces="drive", fields=_FIELDS, pageSize=250)
    seen, children = set(), {}
    for _ in range(40):
        page = reader._call("GET", "", args)
        _check(page.get("incompleteSearch") is not True and isinstance(page.get("files"), list))
        for item in page["files"]:
            if not (_owned(item, owner) and item.get("parents") == [parent] and _visible(item)):
                continue
            kind = item.get("mimeType") or ""
            if kind != FOLDER_MIME and (folders_only or not (kind == _DOC or kind.startswith(("audio/", "video/")))):
                continue
            identity = _id(item.get("id"))
            _check(identity not in children and identity != parent)
            children[identity] = item
        token = page.get("nextPageToken")
        if not token:
            return children
        _check(isinstance(token, str) and token not in seen)
        args["pageToken"] = token
        seen.add(token)
    raise Changed("Too many Drive pages to verify.")


def _reader(config, key, guard):
    if config.get(ACTIVE, {}).get("enabled"):
        view = project(config, key)
    else:
        from .drive_accounts import require_verified_account
        _check(key == PRIMARY)
        require_verified_account(config)
        view = config
    account = view["drive_account"]
    root = _id(account["meetings_root_id"])
    owner = account["email"]
    _check(view["archive"]["meetings_root_id"] == root)
    auth = GoogleDriveAuth(view["archive"]["large_files"]["credentials_file"],
                           expected_email=owner, required_scope=FILE_SCOPE if key == OTHER else DRIVE_SCOPE)
    return (WorkFiles if key == OTHER else DriveReads)(auth, owner, guard), root, owner


def branch(config, key, path, matches, guard):
    """Rebuild every ancestor on refresh. No persistent or cross-account listing cache."""
    _check(key in {a["key"] for a in accounts(config)} and len(path) <= 12
           and all(re.fullmatch(r"[0-9a-f]{32}", part) for part in path))
    reader, root, owner = _reader(config, key, guard)
    # Only ancestors discovered from our own private root may become a
    # request target. All list pages are sequential. The final metadata
    # check uses groups of at most five, each on a distinct socket.
    allowed = {}
    lists = set()

    def permit(identity):
        url = API + "/" + _id(identity) + "?" + urlencode({"fields": DETAIL})
        allowed[url] = len(allowed) % 5
        query = "'" + identity + "' in parents and trashed=false"
        lists.update((query, query + " and mimeType='" + FOLDER_MIME + "'"))

    def route(url):
        if url in allowed:
            return allowed[url]
        if url.startswith(API + "?"):
            query = parse_qs(url[len(API) + 1:], strict_parsing=True, max_num_fields=5)
            if (set(query) <= {"q", "pageToken", "pageSize", "spaces", "fields"}
                    and query.get("fields") == [_FIELDS] and len(query.get("q", [])) == 1
                    and query["q"][0] in lists and query.get("spaces") == ["drive"]):
                return 0
        return None

    permit(root)
    fresh = reader.request
    try:
        with read_connections(range(min(len(path) + 1, 5)), route) as get:
            reader.request = get
            return _branch(config, key, path, matches, guard, reader, root, owner, permit)
    except ReusedConnectionClosed:
        guard()
        reader.request = fresh
        return _branch(config, key, path, matches, guard, reader, root, owner, lambda _: None)


def _branch(config, key, path, matches, guard, reader, root, owner, permit):
    stamp = revision(config)

    def verify_root(item):
        _verify_access(item, owner, ())
        _check(item["id"] == root and item["mimeType"] == FOLDER_MIME)

    guard()
    verify_root(reader.metadata(root))
    levels, ancestors = [], {}
    parent = root
    for depth in range(len(path) + 1):
        children = _children(reader, parent, owner, depth == 0)
        selected = None
        entries = []
        for identity, child in children.items():
            token = _hash((stamp, key, parent, identity))
            is_folder = child["mimeType"] == FOLDER_MIME
            if depth < len(path) and path[depth] == token:
                _check(is_folder and identity != root and identity not in ancestors)
                selected = identity
            kind = "folder" if is_folder else "document" if child["mimeType"] == _DOC else "media"
            match = matches.get((key, identity), set()) if is_folder else set()
            entry = dict(id=token, name=_text(child["name"]), kind=kind)
            if len(match) == 1:
                entry["meeting"] = next(iter(match))
            # Only a verified result can supply a link. Never use Drive's arbitrary webViewLink.
            entry["url"] = ("https://drive.google.com/drive/folders/" if is_folder else
                            "https://drive.google.com/open?id=") + identity
            entries.append(entry)
        levels.append(sorted(entries, key=lambda e: (e["kind"] != "folder", e["name"].casefold(), e["id"])))
        if depth < len(path):
            if not selected:
                break  # The child was removed. Return just the newly verified ancestors.
            ancestors[selected] = (parent, children[selected]["name"])
            permit(selected)
            parent = selected
    # Catch an account swap, moved folder or loss of access during pagination.
    confirmed = reader.metadata_group([root, *ancestors])
    verify_root(confirmed[root])
    for identity, (parent, name) in ancestors.items():
        current = confirmed[identity]
        _check(_owned(current, owner) and current["parents"] == [parent] and current["name"] == name
               and current["mimeType"] == FOLDER_MIME and _visible(current))
    guard()
    return dict(levels=levels, checked=datetime.now(timezone.utc).isoformat(),
                removed=len(levels) != len(path) + 1)
