"""Finish a newly enrolled meeting after filing, independently of the queue.

Never schedule Drive deletion, re-run an adapter or infer a destination. A
failed check retains the local files and offers a single-job verification retry.
"""
from contextlib import closing, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from . import cloud_review as review, cloud_trash, drive_cleanup, drive_issues
from .capture_quality import (brief_system_gap, notice, unavailable_track, unreported_interruptions,
                              warning_only_gap)
from .cloud_drive import PrivateDrive, digest, require
from .codex_drive_transport import DriveOperationError, DriveTimeoutError
from .drive_destinations import OTHER, live
from .drive_processing import MeetingTree, _digest
from .drive_upload import NATIVE_TEMPLATE_FORMAT, UploadNeedsReview, inventory
from .local_deletion import (LEASE, LocalMeetingDeletion, ProcessingBusy, _lock, job_lock,
                             lease_capable, stopped_jobs, trash_directory)
from .local_naming import _verify_files
from .pipeline import load_config, read_json
from .review_library import _Sources, _entry
from .routing import RoutingReviews, route_reader_emails
from .speaker_notes import _lock_path, read_status

MOVING = {"moving", "dispatching"}
KEEP_LOCAL = {"capture", "partial", "transcription"}
LABELS = {"local": "Local check", "filing": "Drive check", "private": "Private review data",
          "trash": "Mac Trash", "paused": "Cloud cleanup paused"}


def _revision(ticket):
    return _digest(["cloud", ticket])


def _incomplete(ticket):
    return (ticket and ticket.get("phase") == "checking" and ticket.get("step") == "local"
            and ticket.get("issue") == "partial" and ticket.get("binding")
            and not set(ticket).intersection({"ref", "summary", "pending", "recovery_name"}))


def status(state, job):
    """Display only bounded, fixed language. Never expose remote diagnostics."""
    try:
        ticket = review.record(state, job)
        # Filing a partial transcript required an explicit decision. Preserve
        # the audio for recovery without repeatedly asking for that decision.
        if (ticket and ticket.get("issue") == "transcription" and ticket["phase"] == "checking"
                and ticket.get("step") == "local" and review.binding(state, job)[0] == ticket["binding"]):
            return "idle", "Filed with a partial transcript · Mac copy kept for recovery", None
        if _incomplete(ticket) and "reviewed_gap" not in ticket:
            markers = {"keep_recovery", "gap_notice"}.intersection(ticket)
            if len(markers) == 1:
                marker = markers.pop()
                original = {k: v for k, v in ticket.items() if k != marker}
                if ticket[marker] == _revision(original) and review.binding(state, job)[0] == ticket["binding"]:
                    return "idle", "Filed in Drive · Mac copy kept because audio may be incomplete", None
    except Exception:
        return "needs_attention", "Mac cleanup record unavailable. Check the meeting and Drive.", None
    if not ticket:
        return None
    if ticket["phase"] == "cloud":
        if ticket.get("check_trash"):
            return "needs_attention", "Saved in Drive. Check Mac Trash for the recovery copy.", None
        return None
    if ticket.get("issue"):
        code = ticket["issue"]
        prefix = ("Check the recovery copy" if ticket["phase"] in MOVING else "Mac copy kept")
        if code == "trash":
            detail = "Mac Trash was unavailable. Close active edits and try again."
        else:
            detail = drive_issues.MESSAGES.get(code, drive_issues.MESSAGES["unknown"])
        label = LABELS.get(ticket.get("step"), "Cloud check")
        return ("needs_attention", f"{prefix} · {label} · {detail}",
                None if code in KEEP_LOCAL else _revision(ticket))
    return "running", "Filed in Drive · Verifying files before Mac cleanup", None


def retry(state, job, revision, config):
    with job_lock(state, job):
        ticket = review.record(state, job)
        require(ticket and ticket.get("issue") and ticket["issue"] not in KEEP_LOCAL
                and ticket["phase"] != "cloud" and _revision(ticket) == revision
                and job not in stopped_jobs(state, job) and review.activation(config),
                "The cloud check changed. Reopen this meeting before retrying.")
        ticket.update(issue=None, attempt=ticket.get("attempt", 0) + 1)
        review.save(state, ticket)


def _sharing_busy(state, job):
    path = state / "sharing.sqlite3"
    if not os.path.lexists(path):
        return False
    require(path.is_file() and path.resolve() == path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
        row = db.execute("SELECT record FROM sharing_reviews WHERE job=?", (job,)).fetchone()
    if not row:
        return False
    value = json.loads(row[0])
    return (value["status"] in {"preparing", "sharing"}
            or value.get("suggestion_status") == "searching"
            or value.get("automatic_suggestion", {}).get("state") == "pending")


def next_job(queue, config, exclude=(), *, only=None):
    """Only tickets frozen at first handoff can become eligible. No backfill."""
    since = review.activation(config)
    if not since or not hasattr(queue, "db"):
        return None
    rows = queue.db.execute("""
        SELECT a.job,a.settings FROM tasks a JOIN jobs j ON j.id=a.job
        JOIN recording_handoffs h ON h.job=a.job
        LEFT JOIN local_names n ON n.job=a.job
        WHERE a.stage='archive' AND a.status='succeeded' AND (instr(a.settings,?)>0 OR j.created>=?)
        AND h.settled=1 AND (n.status IS NULL OR n.status IN ('succeeded','skipped'))
        AND (SELECT count(*) FROM tasks t WHERE t.job=a.job AND t.status='succeeded')=6
        AND NOT EXISTS(SELECT 1 FROM tasks t WHERE t.job=a.job AND t.status<>'succeeded')
        ORDER BY j.created,a.job""", (review.POLICY, since)).fetchall()
    for job, settings in rows:
        if job in exclude or (only is not None and job != only) or not review.JOB.fullmatch(job):
            continue
        try:
            frozen = json.loads(settings)
            ticket = review.record(queue.state, job)
            if ticket and (ticket["phase"] == "cloud" or ticket.get("issue")):
                continue
            if ticket and ticket.get("recovered_enrollment"):
                _, frozen, _ = review.binding(queue.state, job)
            if frozen.get("cloud_retention") != review.POLICY or frozen.get("cloud_since") != since:
                continue
            if job in stopped_jobs(queue.state, job):
                continue
            if not ticket or ticket["phase"] not in MOVING:
                if _sharing_busy(queue.state, job):
                    continue
                if (read_status(queue.state, job) or {}).get("state") in ("pending", "running"):
                    continue
            return job
        except Exception:
            # Malformed evidence on one job must never block another.
            continue


def _route(state, job, tasks, raw):
    with closing(RoutingReviews(state)) as reviews:
        return reviews.route(job, raw, tasks["route"]["settings"]["companies"])


def _original(owner, job, config):
    queue = owner.queue
    snap = owner._snapshot(job, include_related=False)
    source = Path(snap["trees"][0]["path"])
    approval = queue.require_processing(job)
    require(approval and approval == snap["safety"] and lease_capable(source))
    info = source.stat()
    # Refuse to touch a source shared by a second handoff or alias.
    require(not queue.db.execute("""
        SELECT 1 FROM jobs j LEFT JOIN recording_safety_bindings b ON b.job=j.id
        LEFT JOIN local_names n ON n.job=j.id WHERE j.id<>? AND
        (b.session_id=? COLLATE NOCASE OR (b.device=? AND b.inode=?)
         OR j.session IN (?,?) OR n.destination=?) LIMIT 1""",
        (job, approval["session_id"], info.st_dev, info.st_ino, str(source),
         snap["original"], str(source))).fetchone())
    metadata = read_json(source / "meta.json", 100_000)
    require(review.eligible(config, metadata) and review.eligible(config, dict(metadata, started=approval["started_at"])))
    return source, approval


def _snapshot(state, job, approval, config, route, source, *, reviewed_gap=False):
    with closing(_Sources(state)) as sources:
        rows, all_tasks, removed = sources.rows(job)
        require(len(rows) == 1 and job not in removed)
        tasks = all_tasks[job]
        for name, task in tasks.items():
            proof = task["receipt"]
            require(task["status"] == "succeeded" and proof["job"] == job and proof["stage"] == name
                    and proof["idempotency_key"] == job + ":" + name
                    and proof["settings_sha256"] == _digest(task["settings"])
                    and proof == sources.json(f"results/{job}/{name}-receipt.json", 1_000_000))
        parts = {}
        for key in review.ALLOWED:
            raw = sources.read(review.relative(job, key), 20_000_000)
            if raw is not None:
                require(isinstance(raw, bytes))
                parts[key] = raw
        parts["recordings/recording-safety.json"] = review._encode(approval)
        with closing(_Sources(source)) as original:
            readable = original.read("transcript.md", 20_000_000)
            if readable is not None:
                require(isinstance(readable, bytes))
                parts["recordings/transcript.md"] = readable
        transcript = parts.get("results/input/transcript.json") or parts["recordings/transcript.json"]
        content = json.loads(transcript)
        warning = notice(content)
        missing = unavailable_track(content)
        metadata = json.loads(parts.get("recordings/meta.json", b"{}"))
        if not missing and unreported_interruptions(content, metadata):
            raise drive_issues.tag(UploadNeedsReview("Missing capture warning"), "capture")
        keep_local = False
        if reviewed_gap:
            require(warning and not missing, "This recording needs a different review.")
        elif warning and not missing and not brief_system_gap(content, metadata):
            if not warning_only_gap(content, metadata):
                raise drive_issues.tag(UploadNeedsReview("The recording may be incomplete"), "partial")
            keep_local = True
        require(parts["results/notes/source-transcript.json"] == transcript)
        require(_route(state, job, tasks, transcript) == route)
        detail = _entry(sources, rows[0], tasks, include_notes=True)
    require(detail["storage_status"] == "saved_in_drive" and detail.get("notes_text")
            and detail.get("transcript_text") and not detail.get("speaker_review_error")
            and detail["company_id"] == route["company_id"])
    folder = detail["meeting_folder_id"]
    require(folder and all(v["status"] == "confirmed" and v["meeting_folder_id"] == folder
                           for v in detail["storage"].values()))
    view = live(config, tasks["archive"]["settings"], route)
    for stage in ("archive", "publish"):
        saved = tasks[stage]["settings"]
        require(saved["enabled"] is True and saved["text_format"] == NATIVE_TEMPLATE_FORMAT
                and live(config, saved, route)["drive_account"] == view["drive_account"])
    stages = drive_cleanup.filed_journals(state, job, tasks, route, folder, view, ("archive", "publish"))
    if missing:
        raise drive_issues.tag(UploadNeedsReview("A track could not be transcribed"), "transcription")
    if keep_local:
        require(warning in detail["notes_text"] and warning in detail["transcript_text"])
    return parts, detail, tasks, view, stages, keep_local


def keep_recovery_copy(state, config_path, job, revision=None):
    """Resolve only a filed recording's cleanup hold. Never move, upload or rewrite its files."""
    return _review_gap(state, config_path, job, revision, verify_for_trash=False)


def verify_audio_cleanup(state, config_path, job, trash_revision=None):
    """Preview or explicitly request normal cloud verification for one reviewed audio gap."""
    return _review_gap(state, config_path, job, trash_revision, verify_for_trash=True)


def _trash_revision(ticket, raw):
    # Bind the decision to this meeting's exact capture, approved receipts,
    # transcript (including the warning) and private review files.
    return _digest(["verified-trash-v1", ticket["job"], ticket["binding"], digest(raw)])


def _review_gap(state, config_path, job, revision, *, verify_for_trash):
    with closing(LocalMeetingDeletion(state, config_path)) as owner, job_lock(state, job):
        ticket = review.record(state, job)
        require(_incomplete(ticket) and "keep_recovery" not in ticket and "reviewed_gap" not in ticket,
                "This meeting has no pending audio interruption to review.")
        config = load_config(config_path)
        fingerprint, frozen, route = review.binding(state, job)
        require(ticket["binding"] == fingerprint and frozen["cloud_since"] == review.activation(config))
        source, approval = _original(owner, job, config)
        with _lock(source / LEASE), _lock(_lock_path(state, job)), _lock(_lock_path(state, job, True)):
            require(not _sharing_busy(state, job) and (read_status(state, job) or {}).get("state") not in
                    ("pending", "running"))
            parts, *_ = _snapshot(state, job, approval, config, route, source, reviewed_gap=True)
            expected = _trash_revision(ticket, review.pack(job, parts)) if verify_for_trash else _revision(ticket)
            require(revision is None or revision == expected, "This meeting changed. Check the audio notice again.")
            _verify_files(owner.queue, job, source)
            require(_original(owner, job, config) == (source, approval) and review.record(state, job) == ticket
                    and review.binding(state, job)[0] == fingerprint and load_config(config_path) == config)
            # An explicit decision replaces any automatic notice for this revision.
            ticket.pop("gap_notice", None)
            if verify_for_trash:
                if revision is not None:
                    review.save(state, dict(ticket, issue=None, reviewed_gap=expected))
                return {"revision": expected, "scheduled": revision is not None}
            if revision is not None:
                # Preserve the quality finding and the hard stop on every cleanup
                # entry point, including normal retry and restart recovery.
                review.save(state, dict(ticket, keep_recovery=_revision(ticket)))
            return {"revision": expected, "kept": revision is not None}


def _verify_final(state, view, storage, stages, detail, job, route, guard):
    uploader, _ = drive_cleanup._connection(state, view, guard, lambda: False)
    if stages["archive"][1]["drive_key"] == OTHER:
        uploader.work_files = storage.reader
    transcript = state / "results" / job / "input/transcript.json"
    if not transcript.exists():
        transcript = state / "recordings" / job / "transcript.json"
    tree = MeetingTree(uploader, storage.reader, job, route, transcript)
    with uploader.verification():
        drive_cleanup._verify_location(tree)
        tree._verify_tree(stages, detail["meeting_folder_id"], detail["meeting_folder_name"],
                          route["drive_folder_id"], route_reader_emails(route))


def _finish(owner, job, ticket, config, source, approval):
    state, config_path = owner.queue.state, owner.config_path
    fingerprint, frozen, route = review.binding(state, job)
    require(frozen["cloud_since"] == review.activation(config))
    require(ticket.get("binding", fingerprint) == fingerprint)
    ticket.update(binding=fingerprint)
    decision = ticket.get("reviewed_gap")

    def guard():
        require(config == load_config(config_path) and review.binding(state, job)[0] == fingerprint,
                "The recording decision or Drive connection changed")
        if decision is not None:
            require((review.record(state, job) or {}).get("reviewed_gap") == decision,
                    "The audio review changed. Keep the original on this Mac.")

    parts, detail, tasks, view, stages, keep_local = _snapshot(
        state, job, approval, config, route, source, reviewed_gap=decision is not None)
    metadata = json.loads(parts["recordings/meta.json"])
    manifest = json.loads(parts["recordings/manifest.json"])
    media = {item["name"] for item in stages["archive"][0]["identity"]["files"]}
    require({"mic.caf", "system.caf"} <= media <= {"mic.caf", "system.caf", "screen.mp4", "screen.mkv"}
            and set(manifest) >= media | {"meta.json"}
            and set(manifest) <= media | {"meta.json", "transcript.json", "transcript.md", "speaker-activity.json"})
    trees = cloud_trash.inventory(state, source, job, media, manifest)
    _verify_files(owner.queue, job, source)
    require(read_json(source / "meta.json", 100_000) == metadata)
    require(inventory(state / "recordings" / job, "archive", NATIVE_TEMPLATE_FORMAT, allow_large_media=True)
            == stages["archive"][0]["identity"]["files"])
    if keep_local:
        # This is a completed filing with a protected local copy, never an
        # approval to clear audio. Keep the original stop on retries/restarts.
        guard()
        held = dict(ticket, issue="partial")
        require(_incomplete(held) and _original(owner, job, config) == (source, approval))
        review.save(state, dict(held, gap_notice=_revision(held)))
        return
    raw = review.pack(job, parts)
    require(review.unpack(job, raw) == parts)
    if decision is not None:
        require(decision == _trash_revision(ticket, raw),
                "The reviewed audio or private files changed. Keep the original on this Mac.")
    guard()
    ticket.update(step="private", phase="uploading", summary={
        k: detail[k] for k in ("title", "display_date", "recorded_at", "meeting_folder_id", "meeting_folder_name")})
    review.save(state, ticket)
    storage = PrivateDrive(state, view, frozen["drive_key"], guard)
    if (ticket.get("ref") or {}).get("sha256") != digest(raw):
        ticket["ref"] = storage.prepare(raw)
        review.save(state, ticket)
    storage.write(job, ticket["ref"], raw)
    ticket.update(step="filing")
    review.save(state, ticket)
    try:
        _verify_final(state, view, storage, stages, detail, job, route, guard)
    except (DriveOperationError, DriveTimeoutError) as error:
        # A verification session can lose a read after Google has already
        # acknowledged the Doc. Reopen the pinned read channel once, never a write.
        if (getattr(error, "doc_reader_reopened", False) or error.outcome_unknown
                or drive_issues.reason(error) not in {"unknown", "offline", "timeout"}):
            raise
        guard()
        _verify_final(state, view, storage, stages, detail, job, route, guard)
    require(storage.read(job, ticket["ref"]) == raw)
    ticket.update(phase="verified", step="local")
    review.save(state, ticket)
    guard()
    require(_original(owner, job, config) == (source, approval))
    require(_route(state, job, tasks, parts["results/notes/source-transcript.json"]) == route)
    # Re-read all bounded text after verification so a change during the
    # original snapshot (including a private name edit) cannot be lost.
    fresh, _, _, _, journals, keep_local = _snapshot(
        state, job, approval, config, route, source, reviewed_gap=decision is not None)
    require(not keep_local and fresh == parts and journals == stages, "The meeting changed during verification")
    safety_lock = source / ".recording-safety.lock"
    with (_lock(safety_lock) if os.path.lexists(safety_lock) else nullcontext()):
        require(cloud_trash.inventory(state, source, job, media, manifest) == trees)
        require(owner.queue.require_processing(job) == approval)
        ticket.update(step="trash")
        cloud_trash.move_to_trash(state, job, source, trees, ticket, guard, trash=owner.trash)


def _recover(owner, job, ticket, config):
    queue = owner.queue
    row = queue.db.execute("SELECT j.session,n.destination FROM jobs j LEFT JOIN local_names n ON n.job=j.id "
                           "WHERE j.id=?", (job,)).fetchone()
    source = Path(row[1] or row[0])
    root = Path(config.get("recordings_root", "~/Recordings")).expanduser().resolve(strict=True)
    require(source.parent == root and ticket["binding"] == review.binding(queue.state, job)[0])
    cloud_trash.recover(queue.state, job, ticket, source)


def run_one(state, config_path, job, *, trash=trash_directory):
    """Acquire only this job's leases. No queue rows are modified."""
    with closing(LocalMeetingDeletion(state, config_path, trash=trash)) as owner, job_lock(state, job):
        config = load_config(config_path)
        ticket = review.record(state, job)
        if ticket and (ticket["phase"] == "cloud" or ticket.get("issue")):
            return
        if next_job(owner.queue, config, only=job) != job:
            return
        ticket = ticket or dict(job=job, version=1, phase="checking", step="local", issue=None)
        try:
            with _lock(Path(state) / ("sharing-" + hashlib.sha256(job.encode()).hexdigest() + ".lock")), \
                    _lock(_lock_path(state, job)), _lock(_lock_path(state, job, True)):
                if ticket["phase"] in MOVING:
                    _recover(owner, job, ticket, config)
                    return
                source, approval = _original(owner, job, config)
                capture = source / ".quill-capture.lock"
                with _lock(source / LEASE), (_lock(capture) if os.path.lexists(capture) else nullcontext()):
                    require(_original(owner, job, config) == (source, approval))
                    require(not _sharing_busy(owner.queue.state, job))
                    ticket.update(step="local")
                    review.save(state, ticket)
                    _finish(owner, job, ticket, config, source, approval)
        except ProcessingBusy:
            raise
        except Exception as error:
            if ticket["phase"] == "cloud":
                return
            issue = drive_issues.reason(error)
            if ticket["step"] == "trash":
                issue = "trash"
            elif issue == "unknown" and ticket["step"] == "local":
                issue = "local"
            ticket.update(issue=issue)
            review.save(state, ticket)
