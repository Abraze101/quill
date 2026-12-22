"""Refresh one held folder review from the current local configuration."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from .local_deletion import job_lock
from .pipeline import WorkflowError, load_config, read_json, route_settings, safe_member
from .routing import RoutingReviews, _digest, freeze_companies, preserves_company_map, transcript_identity, validate_companies


def _held_settings(queue, job, record, *, allow_prepared=False):
    queue.require_processing(job)
    tasks = {task["stage"]: task for task in queue.tasks(job)}
    route, notes = tasks.get("route", {}), tasks.get("notes", {})
    if (route.get("status") != "held" or route.get("receipt") is not None
            or notes.get("status") != "succeeded"):
        raise WorkflowError("Only a held folder review with completed notes can be refreshed")
    for stage in ("archive", "publish"):
        task = tasks.get(stage)
        if task and (task["status"] not in ("held", "pending") or task["attempts"] or task["receipt"] is not None):
            raise WorkflowError("This meeting has filing activity; its folder choices cannot be refreshed")
    result = queue.state / "results" / job
    allowed = {"drive-media-preparation.json", "drive-upload.lock"} if allow_prepared else set()
    if result.is_symlink() or any(
            (member.name in ("route.json", "processing") or member.name.startswith(
                ("archive-", "publish-", "drive-", "route-receipt", "processing_")))
            and (member.name not in allowed or member.is_symlink() or not member.is_file())
            for member in result.iterdir()):
        raise WorkflowError("This meeting already has filing evidence")
    sharing = queue.state / "sharing.sqlite3"
    if sharing.is_symlink():
        raise WorkflowError("Cannot verify the meeting's sharing state")
    if sharing.exists():
        with closing(sqlite3.connect(sharing.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sharing_reviews WHERE job=?", (job,)).fetchone():
                raise WorkflowError("This meeting already has a sharing review")
    attached = result / "input"
    source = attached if os.path.lexists(attached / "transcript.json") else queue.state / "recordings" / job
    if source.is_symlink():
        raise WorkflowError("The saved transcript folder is linked")
    path = safe_member(source, "transcript.json")
    if path.stat().st_size > 20_000_000:
        raise WorkflowError("The saved transcript is too large")
    digest, _ = transcript_identity(path.read_bytes())
    for receipt in (json.loads(notes["receipt"] or "{}"), read_json(result / "notes-receipt.json")):
        if (record["transcript_sha256"] != digest or receipt.get("input_sha256") != digest
                or receipt.get("job") != job or receipt.get("stage") != "notes"):
            raise WorkflowError("The review and completed notes must match the saved transcript")
    return json.loads(route["settings"])


def _recovery_choices(record, frozen, original, live):
    target_hash = record.get("refresh_target_sha256")
    target = record.get("refresh_target_companies")
    if target is None:
        # Earlier markers saved only the hash. Either the task or the current
        # configuration can identify that exact map. Otherwise undo the refresh
        # only if the task still contains the verified original.
        target = next((choices for choices in (frozen, freeze_companies(live))
                       if _digest(choices) == target_hash), None)
        if target is None and frozen == original:
            return original
    if target is None or _digest(target) != target_hash or frozen not in (original, target):
        raise WorkflowError("The interrupted refresh no longer matches the saved routing task")
    if preserves_company_map(live, original) and preserves_company_map(live, target):
        return target
    return original


def _require(condition):
    if not condition:
        raise WorkflowError("Only an unchanged, unfiled review can switch to the verified Drive folders")


def _preparation(queue, job, task, account):
    """Recognize only the legacy prefix upload. A completed or ambiguous write blocks migration."""
    from .drive_upload import MIMES, PREPARATION_JOURNAL
    from .resumable_drive import CHUNK_ALIGNMENT, _id, _session_url

    _require(task["status"] == "succeeded" and task["receipt"])
    settings = json.loads(task["settings"])
    receipt = json.loads(task["receipt"])
    source = queue.state / "recordings" / job
    _require(not source.is_symlink())
    manifest = read_json(safe_member(source, "manifest.json"))
    names = read_json(safe_member(source, "meta.json"), 100_000)["files"]
    files = []
    for name in sorted([names["mic"], names["system"]] + ([names["screen"]] if names.get("screen") else [])):
        path = safe_member(source, name)
        _require(name in manifest and manifest[name]["size"] == path.stat().st_size)
        files.append(dict(name=name, mime_type=MIMES[path.suffix.lower()], **manifest[name]))
    eligible = {"file:" + f["name"]: f for f in files if f["size"] > CHUNK_ALIGNMENT}
    path = queue.state / "results" / job / PREPARATION_JOURNAL
    prepared = 0
    if eligible or os.path.lexists(path):
        journal = read_json(path)
        identity = dict(job=job, meetings_root_id=account["meetings_root_id"], source=str(source),
                        account_link_id=account["link_id"], owner=account["email"],
                        text_format=settings["text_format"], files=files)
        _require(eligible and isinstance(journal, dict) and set(journal) == {"schema_version", "identity", "operations"}
                 and journal["schema_version"] == 1 and journal["identity"] == identity
                 and isinstance(journal["operations"], dict) and journal["operations"].keys() == eligible.keys())
        for key, file in eligible.items():
            operation = journal["operations"][key]
            _require(isinstance(operation, dict) and set(operation) == {"resumable"})
            upload = operation["resumable"]
            expected = dict(source=str(source / file["name"]), size=file["size"], sha256=file["sha256"],
                            parent=identity["meetings_root_id"], name=file["name"], mime=file["mime_type"],
                            owner=identity["owner"].lower())
            _require(isinstance(upload, dict) and set(upload) == {
                "schema_version", "identity", "md5", "marker", "file_id", "session_uri", "offset"}
                and upload["schema_version"] == 1 and upload["identity"] == expected
                and type(upload["offset"]) is int and 0 < upload["offset"] < file["size"]
                and upload["offset"] % CHUNK_ALIGNMENT == 0
                and all(re.fullmatch("[0-9a-f]{32}", str(upload[k])) for k in ("marker", "md5")))
            _id(upload["file_id"])
            _session_url(upload["session_uri"])
            prepared += upload["offset"]
    signature = hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
    _require(receipt == dict(job=job, stage="prepare_media", idempotency_key=job + ":prepare_media",
                             settings_sha256=signature, prepared_bytes=prepared))
    return settings


def _paired_settings(queue, job, record, config, revision):
    """Prepare a reversible, explicitly requested change to three untouched settings only."""
    from .drive_destinations import PRIMARY, STAGES, new_job

    tasks = {t["stage"]: t for t in queue.tasks(job)}
    _require(set(tasks) == {"notes", "prepare_media", "route", *STAGES}
             and tasks["route"]["error"] == "Choose this meeting's company in the routing review"
             and config.get("drive_destinations", {}).get("enabled") is True
             and all(tasks[k]["status"] == "pending" for k in STAGES)
             and not os.path.lexists(queue.state / "cloud" / (job + ".json")))
    current = new_job(config)
    route = route_settings(current["route"])
    _require("drive_plan" in route and route["enabled"] and route["review_required"]
             and not route["auto_file_explicit_companies"])
    plan = route["drive_plan"]
    original = freeze_companies(route_settings(config["route"])["companies"])
    choices = freeze_companies(route["companies"])
    _require(record["companies"] == original and record["company_map_sha256"] == _digest(original))
    # Projection only substitutes a complete folder tree. Preserve the exact
    # reviewers too, including intentionally private folders.
    by_id = {c["id"]: c for c in choices}
    for before in original:
        after = by_id.get(before["id"])
        _require(after and before.get("drive_reader_emails") == after.get("drive_reader_emails"))
    prepared = _preparation(queue, job, tasks["prepare_media"], current["drive_account"])
    stored = {k: json.loads(tasks[k]["settings"]) for k in ("route", *STAGES)}
    old = {k: dict(config[k], requires_route=True) for k in STAGES}
    for settings in old.values():
        if "meeting_timezone" in prepared:
            settings["meeting_timezone"] = prepared["meeting_timezone"]
        _require(settings["enabled"] and not {"cloud_retention", "cloud_since", "prepare_after_choice"} & settings.keys())
    _require(old["archive"] == prepared)
    old["route"] = dict(stored["route"], companies=original, review_required=record["review_required"],
                        auto_file_explicit_companies=record["auto_file_explicit_companies"])
    old["route"].pop("drive_plan", None)
    target = {k: dict(old[k], drive_key=PRIMARY, drive_revision=plan["revision"],
                      drive_processing=plan["processing"], prepare_after_choice=True) for k in STAGES}
    target["route"] = dict(old["route"], companies=choices, drive_plan=plan,
                           review_required=True, auto_file_explicit_companies=False)
    marker = dict(config=revision, before=_digest(old), after=_digest(target))
    if record["status"] == "pending":
        _require("drive_refresh" not in record and stored == old)
    else:
        _require(record.get("drive_refresh") == marker and stored in (old, target))
    return marker, target


def _refresh_paired(queue, reviews, config_path, record, revision):
    from .drive_accounts import _snapshot

    job = record["job"]
    path, config, actual = _snapshot(config_path)
    _require(revision == actual)
    try:
        marker, target = _paired_settings(queue, job, record, config, revision)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise WorkflowError("The saved upload or folder settings could not be verified") from error
    # Close any open forms before the first task write. An interrupted call
    # can restart with the original form revision and the same Drive settings.
    if record["status"] == "pending":
        record.update(status="refreshing", drive_refresh=marker)
        reviews._save(record)
        reviews.db.commit()
        reviews.db.execute("BEGIN IMMEDIATE")
        _require(reviews.get(job) == record)
    for stage, settings in target.items():
        _require(queue.db.execute("UPDATE tasks SET settings=? WHERE job=? AND stage=?",
                                  (json.dumps(settings, sort_keys=True), job, stage)).rowcount == 1)
    _require(_snapshot(path)[2] == revision)
    queue.db.commit()
    choices = target["route"]["companies"]
    record.pop("drive_refresh")
    record.pop("folder_context", None)
    record.update(status="pending", companies=choices, company_map_sha256=_digest(choices),
                  review_required=True, auto_file_explicit_companies=False,
                  revision=uuid.uuid4().hex, updated_at=time.time())
    reviews._save(record)
    return record


def refresh_folder_choices(queue, config_path, job, revision, *, drive_revision=None):
    """The original revision resumes a crash between the two database commits."""
    with job_lock(queue.state, job), closing(RoutingReviews(queue.state)) as reviews, queue.db, reviews.db:
        queue.db.execute("BEGIN IMMEDIATE")
        reviews.db.execute("BEGIN IMMEDIATE")
        record = reviews.get(job)
        if (not record or record.get("job") != job or record.get("revision") != revision
                or record.get("status") not in ("pending", "refreshing")
                or any(record.get(key) is not None for key in (
                    "approved_route", "decision_from_revision", "decision_source", "automatic_basis"))):
            raise WorkflowError("This folder review changed or already has a decision; reload it")
        settings = _held_settings(queue, job, record, allow_prepared=drive_revision is not None)
        if drive_revision is not None:
            from .drive_accounts import _locked
            path = Path(config_path).expanduser().absolute()
            with _locked(path.with_name(path.name + ".lock"), "Drive settings are being saved. Try again."):
                return _refresh_paired(queue, reviews, path, record, drive_revision)
        _require("drive_refresh" not in record)
        frozen = route_settings(settings)["companies"]
        original = validate_companies(record["companies"])
        from .drive_destinations import live as account_config
        live = route_settings(account_config(load_config(config_path), settings).get("route", {}))["companies"]
        if _digest(original) != record["company_map_sha256"]:
            raise WorkflowError("The saved folder review no longer matches its original choices")
        if record["status"] == "pending":
            if original != frozen:
                raise WorkflowError("The folder review and queued routing settings disagree")
            if not preserves_company_map(live, original):
                raise WorkflowError("The current folder configuration does not preserve the reviewed destinations")
            current = freeze_companies(live)
            if current == original:
                return record
            # WAL cannot atomically commit an attached database. Close the old
            # form durably before touching the task. Until the final commit,
            # both approval and skip reject this status, even after a crash.
            record.update(status="refreshing", refresh_target_companies=current,
                          refresh_target_sha256=_digest(current))
            reviews._save(record)
            reviews.db.commit()
            reviews.db.execute("BEGIN IMMEDIATE")
        else:
            current = _recovery_choices(record, frozen, original, live)
        if frozen != current:
            settings["companies"] = current
            queue.db.execute("UPDATE tasks SET settings=? WHERE job=? AND stage='route'",
                             (json.dumps(settings, sort_keys=True), job))
        queue.db.commit()
        record.pop("refresh_target_sha256")
        record.pop("refresh_target_companies", None)
        record.pop("folder_context", None)
        record.update(status="pending", companies=current, company_map_sha256=_digest(current),
                      revision=uuid.uuid4().hex, updated_at=time.time())
        reviews._save(record)
        return record
