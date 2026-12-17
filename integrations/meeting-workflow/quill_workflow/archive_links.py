"""Read-only navigation for verified copies of historical Drive filings.

The private map belongs to one pair of Drive roots. Its digest is pinned in
settings after migration. It is never consulted by a worker, sharing, cleanup
or retention. Receipts and their verification status still describe the
original filing, even when a review opens a newer copy.
"""
import hashlib
import os
import re
import stat

from .drive_destinations import OTHER, project
from .pipeline import WorkflowError, load_config

MEMBER = "drive-archive-links.json"
_DOCUMENT = "application/vnd.google-apps.document"
_ID = re.compile(r"[A-Za-z0-9_-]{10,200}")
_ERRORS = (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, WorkflowError)


def read_links(sources, config=None):
    """Load once per list or detail. A missing or invalid map leaves ordinary review intact."""
    from .cloud_review import config_file
    from .review_library import _decode
    try:
        info = os.stat(MEMBER, dir_fd=sources.fd, follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_nlink != 1 or info.st_uid != os.getuid()):
            return {}
        raw = sources.read(MEMBER, 2_000_000)
        if not isinstance(raw, bytes):
            return {}
        current = load_config(config_file(config))
        if hashlib.sha256(raw).hexdigest() != current.get("archive_links_sha256"):
            return {}
        data = _decode(raw)
        block = current["drive_destinations"]
        if (set(data) != {"version", "source_root", "target_root", "entries"}
                or type(data["version"]) is not int or data["version"] != 1 or block["enabled"] is not True
                or data["source_root"] != current["drive_account"]["meetings_root_id"]
                or data["target_root"] != block["secondary_account"]["meetings_root_id"]):
            return {}
        view = project(current, OTHER)["route"]
        companies = {c["id"]: c for c in view["companies"] if c["id"] in block["folders"]}
        label = view["drive_plan"]["labels"][OTHER]
        links, old, new = {}, set(), set()
        for job, entry in data["entries"].items():
            company = companies[entry["company_id"]]
            copies = entry["copies"]
            if (set(entry) - {"notes_copy"} != {"company_id", "folder_id", "receipts_sha256", "copies", "missing"}
                    or entry["folder_id"] != company["drive_folder_id"]
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["receipts_sha256"])
                    or not isinstance(copies, dict) or not isinstance(entry["missing"], list)):
                return {}
            keys = list(copies) + entry["missing"]
            targets = list(copies.values())
            if "notes_copy" in entry:
                # A separately migrated Doc may postdate a JSON/Markdown
                # filing. It must never alias a folder or any receipt file.
                note = entry["notes_copy"]
                if (not isinstance(note, dict)
                        or set(note) != {"source", "target", "source_parent", "target_parent"}
                        or note["source_parent"] not in copies
                        or copies[note["source_parent"]] != note["target_parent"]):
                    return {}
                keys.append(note["source"])
                targets.append(note["target"])
            if (not all(_ID.fullmatch(i) for i in keys + targets)
                    or len(set(keys)) != len(keys) or len(set(targets)) != len(targets)
                    or old.intersection(keys) or new.intersection(targets)):
                return {}
            old.update(keys)
            new.update(targets)
            links[job] = (entry, company["name"], label, data["source_root"])
        reserved = {data["source_root"], data["target_root"], view["drive_plan"]["processing"]["drive_folder_id"]}
        for route in (view, current["route"]):
            reserved.update(c["drive_folder_id"] for c in route["companies"])
        return {} if new & old or reserved & (new | old) else links
    except _ERRORS:
        return {}


def display(item, job, tasks, links):
    """Return a separate review projection only for the exact migrated, successful filing."""
    from .review_library import _queued_receipt, _receipt_route, _settings_hash
    if job not in links or item.get("cloud_only"):
        return item
    try:
        entry, name, label, root = links[job]
        if "drive_plan" in tasks["route"]["settings"]:
            return item
        receipts = {stage: _queued_receipt(tasks, job, stage) for stage in ("route", "archive", "publish")}
        if not all(receipts.values()) or _settings_hash(receipts) != entry["receipts_sha256"]:
            return item
        route = _receipt_route(tasks["route"]["settings"], receipts["route"])
        meeting = receipts["archive"]["meeting_folder_id"]
        copies, missing = entry["copies"], set(entry["missing"])
        if not route or meeting not in copies or len({r["input_sha256"] for r in receipts.values()}) != 1:
            return item
        expected = [meeting]
        documents = []
        storage = dict(item["storage"])
        for kind, stage in (("media", "archive"), ("document", "publish")):
            receipt = receipts[stage]
            settings = tasks[stage]["settings"]
            folder = receipt["folder_id"]
            if (settings.get("type") != "codex_drive" or settings.get("enabled") is not True
                    or settings.get("meetings_root_id") != root or receipt["route_sha256"] != _settings_hash(route)
                    or receipt["meeting_folder_id"] != meeting or folder not in copies or not receipt["files"]):
                return item
            ids = [f["id"] for f in receipt["files"]]
            expected.extend([folder, *ids])
            if kind == "document":
                documents = [copies[f["id"]] for f in receipt["files"]
                             if f.get("mime_type") == _DOCUMENT and f["id"] in copies]
                if "notes_copy" in entry:
                    note = entry["notes_copy"]
                    types = {f.get("mime_type") for f in receipt["files"]}
                    if (note["source_parent"] != folder or note["target_parent"] != copies[folder]
                            or types != {"application/json", "text/markdown"} or not set(ids) <= missing):
                        return item
                    # Navigation only. Keep missing receipt IDs and the
                    # original filing status unchanged for audit and recovery.
                    documents = [note["target"]]
            saved = storage[kind]
            if saved.get("status") == "confirmed":
                if (saved["meeting_folder_id"] != meeting or saved["folder_id"] != folder
                        or saved["file_ids"] != ids):
                    return item
                storage[kind] = dict(saved, meeting_folder_id=copies[meeting], folder_id=copies[folder],
                                     file_ids=[copies[i] for i in ids if i in copies])
        if len(set(expected)) != len(expected) or set(expected) != set(copies) | missing:
            return item
        # Only link a track when its exact local filename occurs once in the
        # original media receipt. Never identify a channel by list position.
        tracks = []
        for track in item.get("recording_files", []):
            matches = [f["id"] for f in receipts["archive"]["files"] if f.get("name") == track["name"]
                       and str(f.get("mime_type", "")).startswith(("audio/", "video/"))]
            tracks.append(dict(track, drive_id=copies[matches[0]]) if len(matches) == 1 and matches[0] in copies
                          else track)
        return dict(item, company_id=entry["company_id"], folder_id=entry["folder_id"], folder_name=name,
                    recording_files=tracks,
                    meeting_folder_id=copies[meeting], storage=storage,
                    archive_copy={"label": label, "document_id": documents[0] if len(documents) == 1 else None,
                                  "missing_files": len(missing)})
    except _ERRORS:
        return item
