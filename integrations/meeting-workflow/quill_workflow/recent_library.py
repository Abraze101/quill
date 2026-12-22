"""Recent is a projection of the existing queue. Never resolve a meeting by title."""
from collections import defaultdict
from pathlib import Path
import math

from .capture_quality import notice, TRANSCRIPTION_NOTICES
from .commitments import rows
from .drive_destinations import PRIMARY, OTHER
from .review_library import (_JOB, _processing_folder, _queued_receipt, _text,
                             meeting_index, meeting_detail)
from .transcript_sources import (attribution_notice, effective_attributions,
                                 remote_microphone_owner, segment_label)


def _duration(meta):
    duration = meta.get("duration_seconds") if isinstance(meta, dict) else None
    return duration if type(duration) in (float, int) and 0 < duration < 1e9 else None


def index_facts(item, sources, job, stages):
    """Extra internal join keys for Recent only. Never send these IDs as links."""
    item["searchable"] = bool(item.get("cloud_only") or sources.has_saved_transcript(job))
    item["duration"] = _duration(sources.json(f"recordings/{job}/meta.json", 100_000))
    task = stages.get("route", {})
    settings = task.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    plan = settings.get("drive_plan") or {}
    if not isinstance(plan, dict):
        return
    item["choosing"] = bool(task.get("status") in ("pending", "running", "retry", "failed")
                            and settings.get("enabled") and settings.get("review_required")
                            and settings.get("companies") and not task.get("receipt"))
    account = OTHER if item.get("archive_copy") else PRIMARY
    if plan:
        account = plan.get("assignment", {}).get(item.get("company_id"))
        item["processing"] = _processing_folder(sources, job, stages)
    if account not in (OTHER, PRIMARY) or not item.get("folder_name"):
        return
    item["account"] = account
    # Prefer the validated migration map. Never reintroduce a personal original.
    if item.get("archive_copy"):
        item["filed"] = True
        return
    saved = set()
    for stage, part in (("archive", "media"), ("publish", "document")):
        if item["storage"][part]["status"] != "recorded":
            continue
        receipt = _queued_receipt(stages, job, stage)
        # folder_id identifies a media or notes subfolder. Both receipts must
        # identify the same meeting parent and the index already checked their route.
        if receipt:
            saved.add(receipt["meeting_folder_id"])
    item["filed"] = (len(saved) == 1 and item.get("storage_status") == "filing_recorded"
                     and (not item.get("meeting_folder_id") or item["meeting_folder_id"] in saved))
    if item["filed"]:
        item["meeting_folder_id"] = saved.pop()


def reading(transcript, notes, owner, metadata, error):
    """Project validated turns and corrections. Keep coaching prompts and answers out."""
    result = dict(turns=[], warnings=[], actions=[], summary=[], decisions=[],
                  topics=[], duration=_duration(metadata), attribution=None)
    if error:
        result["warnings"].append(error)
    if transcript:
        people = effective_attributions(transcript, notes, microphone_owner=owner)
        mic = remote_microphone_owner(transcript) or owner
        result["attribution"] = attribution_notice(transcript, notes, microphone_owner=mic)
        warning = notice(transcript)
        if warning:
            result["warnings"].append(warning)
        for segment in transcript["segments"]:
            turn = {"speaker": segment_label(segment, people, mic), "text": segment["text"],
                    "start": segment["start_ms"]}
            end = segment.get("end_ms")
            if type(end) is int and end >= turn["start"]:
                turn["end"] = end
            if segment.get("source") in ("mic", "system"):
                turn["source"] = segment["source"]
            result["turns"].append(turn)
    if notes and transcript:
        for section in ("summary", "decisions", "topics"):
            result[section] = [item["text"] for item in notes.get(section, [])]
        if not error:
            result["actions"] = rows(notes, transcript, microphone_owner=owner)
        # A legacy action has no verified commitment type or utterance.
        if not result["actions"]:
            result["actions"] = [dict(kind="recorded", text=a["text"], owner=a.get("owner"),
                                      due=a.get("due")) for a in notes.get("actions", [])]
            result["actions"].extend(dict(kind="suggestion", text=a["text"]) for a in notes.get("next_steps", []))
    return result


def local_folder(item, root):
    """The saved capture path may refer to a moved or deleted folder."""
    if item.get("cloud_only") or not item.get("local_folder") or not root:
        return None
    path = Path(item["local_folder"])
    try:
        if (path != root and path.is_relative_to(root) and path.resolve(strict=True) == path and path.is_dir()):
            for track in item.get("recording_files", []):
                child = path / track["name"]
                if not child.is_symlink() and child.is_file():
                    return path
    except (OSError, RuntimeError):
        pass
    return None


def selection(job):
    from .review_server import _selection
    return _selection(job)


def recordings_root(config):
    value = config.get("recordings_root") or "~/Recordings"
    try:
        path = Path(value).expanduser()
        # The queue stores the canonical capture path. macOS also exposes
        # system aliases such as /var for /private/var. Resolve only the
        # configured root here. Children must be ordinary, direct paths.
        if path.is_absolute() and not path.is_symlink():
            root = path.resolve(strict=True)
            if root != Path("/") and root.is_dir():
                return root
    except (OSError, RuntimeError, TypeError):
        pass
    return None


def row(entry, item, route, local):
    partial = route.get("untranscribed_source")
    attention = entry.get("attention", False) and (entry["status"] != "Choose a folder"
                 or entry.get("sharing_status") in ("ready", "needs_attention"))
    active = entry["status"] in ("Processing", "Waiting", "Waiting to retry", "Transcription pending")
    # A saved decision is authoritative even while the route worker is waking up.
    needs = (route.get("status") in ("pending", "unassigned")
             or (not route.get("status") and item.get("choosing", False)))
    if entry.get("processing_cancelled") or entry["status"] in ("Removal needs attention", "Stopping processing…"):
        needs = False
    company = item.get("folder_name") or entry.get("folder_name")
    account = item.get("account")
    if item.get("processing") and not account:
        account = OTHER
    stamp = entry.get("recorded_at")
    return dict(id=entry["selection"], title=_text(entry.get("title")) or "Saved meeting",
                recorded=stamp if type(stamp) in (float, int) and math.isfinite(stamp) else None,
                duration=item.get("duration"), participants=item.get("participants", []),
                status=entry["status"], needs=bool(needs), attention=bool(attention or (partial and needs)),
                warning=TRANSCRIPTION_NOTICES.get(partial), active=active, local=local,
                searchable=bool(item.get("searchable")),
                cloud=bool(item.get("cloud_only")), account=account, folder=company,
                filing=item.get("storage_status"), filed=bool(item.get("filed")),
                processingCopy=bool(item.get("processing") and account == PRIMARY),
                processing=bool(item.get("processing") and not item.get("filed")),
                missingFiles=bool(item.get("archive_copy", {}).get("missing_files")))


class Catalog:
    """Construct one ephemeral snapshot for each request. The browser gets opaque selection keys."""
    def __init__(self, server, config):
        self.state = server.review_state
        self.config = server.cloud_config
        self.root = recordings_root(config)
        self.items = meeting_index(self.state, config=self.config, recent=True)
        self.jobs = {selection(job): job for job in self.items}
        self.matches = defaultdict(set)
        self.local = set()
        for job, item in self.items.items():
            key = selection(job)
            if local_folder(item, self.root):
                self.local.add(key)
            if item.get("filed"):
                self.matches[item.get("account"), item.get("meeting_folder_id")].add(key)
            if item.get("processing"):
                self.matches[OTHER, item["processing"]].add(key)
        self.server = server

    def entries(self):
        from .review_server import _review_entries, _live_options
        options = self.server.action_summaries() if self.server.action_summaries else _live_options(self.server)
        entries = _review_entries(self.server, options=options, index=self.items)
        result = []
        for entry in entries:
            job = entry["job"]
            if not isinstance(job, str) or not _JOB.fullmatch(job):
                continue
            item = self.items.get(job, {})
            summary = row(entry, item, options["routing"].get(job) or {}, selection(job) in self.local)
            # A finished, unindexed folder offers its existing controls only.
            # Do not mask a live transcription, retry or removal warning.
            if entry.get("folder_only"):
                summary["folderOnly"] = True
            result.append(summary)
        return sorted(result, key=lambda item: (item["recorded"] is None, -(item["recorded"] or 0), item["id"]))

    def detail(self, key, streams=None):
        from .library_audio import tracks
        if key not in self.jobs:
            # A live transcription can appear in the queue before its index row.
            if any(entry["id"] == key and entry["active"] for entry in self.entries()):
                return {"pending": True}
            raise KeyError(key)
        job = self.jobs[key]
        value = meeting_detail(self.state, job, config=self.config, recent=True)
        if value is None:
            raise KeyError(key)
        if value.get("cloud_error"):
            return {"unavailable": True}
        page = value["reading"]
        if not value.get("cloud_only") and not self.items[job].get("filed"):
            from .folder_suggestions import hint
            tip = hint(self.state, job)
            if tip:
                page["folderSuggestion"] = {"name": tip["name"], "reason": tip["reason"]}
        page["tracks"] = tracks(self.state, job, self.root, value) if key in self.local else []
        if (self.items[job].get("filed") and value.get("cloud_only")
                and not self.items[job].get("archive_copy") and not value.get("archive_copy")):
            page["tracks"] = [track["public"] for track in value.get("_playback", [])]
            if streams is not None:
                for track in value.get("_playback", []):
                    if track["public"].get("stream"):
                        streams.remember(job, track)
        page["title"] = _text(value.get("title"))
        return page
