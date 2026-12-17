"""One confirmed, recoverable cleanup of the private work copy after Personal filing.

No queue stage, model, background sweep or global deletion switch calls this module.
Only the local review form can request a cleanup. Every retry requires new consent.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re

from .drive_accounts import _transport
from .drive_destinations import PRIMARY, OTHER, live, project
from .drive_files import DriveReads
from .drive_issues import check
from .drive_processing import MeetingTree, Processing, _digest
from .drive_upload import (DOCUMENT_MIME, FOLDER_MIME, DriveUploader, UploadNeedsReview,
                           NATIVE_TEMPLATE_FORMAT, _hash, _id)
from .google_drive_auth import DRIVE_SCOPE, GoogleDriveAuth
from .local_deletion import job_lock, stopped_jobs
from .pipeline import INBOX, ConnectorRunner, atomic_json, load_config, read_json
from .review_library import _Sources, _entry, _processing_folder, _receipt_route

_PHASES = ("ready", "document_requested", "document_trashed", "detach_requested",
           "document_detached", "folder_requested", "finished")


def _require(ok):
    if not ok:
        raise UploadNeedsReview("The two saved copies could not be verified. Check both folders before retrying.")


@dataclass
class Selection:
    state: Path
    job: str
    tasks: dict
    route: dict
    processing: str
    personal: str
    revision: str
    phase: str

    @property
    def result(self):
        return self.state / "results" / self.job

    @property
    def marker(self):
        return self.result / "processing" / "cleanup.json"

    @property
    def has_doc(self):
        return "processing_notes" in self.tasks

    def save(self, phase):
        _require(phase in _PHASES and _PHASES.index(phase) > _PHASES.index(self.phase))
        _require(self.marker.parent.resolve() == self.marker.parent and not self.marker.is_symlink())
        atomic_json(self.marker, {"revision": self.revision, "phase": phase})
        self.phase = phase


def selection(state, job, detail=None, *, config_path=None):
    if detail is None:
        from .cloud_review import open_review
        with open_review(state, job, config_path):
            return _selection(state, job, detail)
    return _selection(state, job, detail)


def _selection(state, job, detail=None):
    """Local receipts only. Called for one open, filed meeting, never for the list."""
    _require(isinstance(job, str) and re.fullmatch(r"[a-f0-9]{24}", job))
    state = Path(state).absolute()
    with closing(_Sources(state)) as sources:
        rows, tasks, removed = sources.rows(job)
        _require(len(rows) == 1 and job not in removed and job not in stopped_jobs(state, job))
        tasks = tasks[job]
        route_task = tasks["route"]
        frozen = route_task["settings"]
        plan = frozen["drive_plan"]
        route = _receipt_route(frozen, route_task["receipt"])
        _require(route and plan["assignment"][route["company_id"]] == PRIMARY)
        if detail is None:
            detail = _entry(sources, rows[0], tasks, include_notes=True)
        _require(detail["storage_status"] == "saved_in_drive" and detail["company_id"] == route["company_id"])
        work = _id(_processing_folder(sources, job, tasks))
        personal = _id(detail["meeting_folder_id"])
        _require(work != personal and detail["processing_folder_id"] == work)
        required = {"notes", "route"}
        for stage, output in INBOX.items():
            final = tasks[output]
            if stage not in tasks:
                _require(final["settings"].get("enabled") is False and not final["receipt"])
                continue
            required.update((stage, output))
            for key, account, folder in ((stage, OTHER, work), (output, PRIMARY, personal)):
                task = tasks[key]
                saved = task["settings"]
                _require(saved.get("enabled") is True and saved["drive_revision"] == plan["revision"]
                         and saved["drive_key"] == account and saved["drive_processing"] == plan["processing"]
                         and saved.get("text_format") == NATIVE_TEMPLATE_FORMAT
                         and task["receipt"]["meeting_folder_id"] == folder)
        _require(len(required) > 2)
        for name in required:
            task = tasks[name]
            proof = task["receipt"]
            _require(task["status"] == "succeeded" and proof["job"] == job and proof["stage"] == name
                     and proof["idempotency_key"] == job + ":" + name
                     and proof["settings_sha256"] == _digest(task["settings"])
                     and proof == sources.json(f"results/{job}/{name}-receipt.json", 1_000_000))
        revision = _digest({name: tasks[name] for name in sorted(required)})
        marker = sources.json(f"results/{job}/processing/cleanup.json", 4096)
        phase = "ready" if marker is None else marker["phase"]
        _require(phase in _PHASES and (marker is None or marker == {"revision": revision, "phase": phase}))
        return Selection(state, job, tasks, route, work, personal, revision, phase)


def _filed(selection, config, stages):
    """Bind each Personal copy to the corresponding private Processing proof."""
    final = filed_journals(selection.state, selection.job, selection.tasks, selection.route,
                           selection.personal, config, stages)
    for stage, (journal, _) in final.items():
        original = stages[stage][0]
        if stage == "archive":
            _require(journal["identity"]["files"] == original["identity"]["files"])
        else:
            _require(len(original["receipt"]["files"]) == 1)
    return final


def filed_journals(state, job, tasks, route, folder, config, stages):
    """Prove the final folder and journals agree with independent queue receipts."""
    account = config["drive_account"]
    final = {}
    for stage in stages:
        task = tasks[stage]
        settings = task["settings"]
        journal = read_json(state / "results" / job / ("drive-" + stage + ".json"))
        ident, receipt = journal["identity"], journal["receipt"]
        ops = journal["operations"]
        _require(ident["job"] == job and ident["stage"] == stage
                 and journal["identity_sha256"] == _hash(ident)
                 and ident["route"] == route and ident["account_link_id"] == account["link_id"]
                 and ident["meetings_root_id"] == account["meetings_root_id"]
                 and journal["owner"].casefold() == account["email"].casefold()
                 and task["receipt"]["route_sha256"] == _digest(route)
                 and receipt == {k: v for k, v in task["receipt"].items()
                                 if k not in {"route_sha256", "input_sha256", "settings_sha256"}}
                 and set(ops) == {"meeting", "stage", *("file:" + f["name"] for f in receipt["files"])}
                 and len(ops) == len(receipt["files"]) + 2
                 and all(op["state"] == "verified" for op in ops.values())
                 and ops["stage"]["id"] == receipt["folder_id"]
                 and ops["stage"]["parent"] == ops["meeting"]["id"] == receipt["meeting_folder_id"]
                 and receipt["meeting_folder_id"] == folder
                 and ops["meeting"]["name"] == receipt["meeting_folder_name"]
                 and ops["meeting"]["parent"] == route["drive_folder_id"])
        if stage == "publish":
            _require(len(receipt["files"]) == 1
                     and ident["template_document_id"] == settings["template_document_id"]
                     == config["publish"]["template_document_id"]
                     and ident["template_sha256"] == settings["template_sha256"]
                     == config["publish"]["template_sha256"])
        final[stage] = (journal, settings)
    return final


def _tree_ids(stages):
    values = []
    for journal, _ in stages.values():
        receipt = journal["receipt"]
        values.extend([_id(receipt["folder_id"]), *(_id(f["id"]) for f in receipt["files"])])
    _require(len(set(values)) == len(values))
    return set(values)


def _connection(state, config, guard, cancelled):
    account = config["drive_account"]
    transport = _transport(config, link_id=account["link_id"])
    transport.cancelled = cancelled
    guard()
    profile = transport.invoke("get_profile", {})
    _require(profile["id"] == account["profile_id"] and profile["email"].casefold() == account["email"].casefold())
    uploader = DriveUploader(state, transport.invoke, account["meetings_root_id"], guard=guard,
                             account_link_id=account["link_id"], expected_owner=account["email"])
    uploader.read_session = getattr(transport, "stage_reads", None)
    return uploader, transport


def _verify_location(tree):
    u = tree.uploader
    root = u._folder_metadata(u.root_id)
    u._verify_access(root, tree.owner, mime=FOLDER_MIME)
    _require(u.root_id in u._find("root", root["title"], True))
    return u.verify_destination(tree.source, tree.owner)


def _confirm_tree(tree, stages, folder, *, document_trashed=False):
    context = "Processing copy" if tree.source["company_id"] == "quill-processing" else "Filed copy"
    with check(context):
        _verify_location(tree)
        parent = tree.source["drive_folder_id"]
        names = {j["receipt"]["meeting_folder_name"] for j, _ in stages.values()}
        _require(len(names) == 1)
        tree._verify_tree(stages, folder, names.pop(), parent, [], document_trashed=document_trashed)


def _clear_document(pick, tree, transport, journal, checkpoint):
    """The native Doc belongs to the Docs connector, outside the uploader's per-file grant.

    Drive refuses to trash its parent even when the Doc is in Trash. Detach just
    that already trashed ID to the verified private work root. Never move a live
    Doc out of the meeting, rename it or grant access to another account.
    """
    root = tree.uploader.root_id
    notes = journal["receipt"]["folder_id"]
    doc = _id(journal["receipt"]["files"][0]["id"])
    title = journal["identity"]["document_title"]

    def parent():
        info = tree.uploader._metadata(doc)
        tree.uploader._verify_access(info, tree.owner, name=title, mime=DOCUMENT_MIME)
        parents = info["parent_ids"]
        _require(parents in ([notes], [root]))
        return parents[0]

    if pick.phase in ("ready", "document_requested"):
        _require(parent() == notes)
        visible = tree._listed_ids(notes)
        # Only a previously dispatched request can explain a missing Doc.
        _require(visible == [doc] or (not visible and pick.phase == "document_requested"))
        if visible:
            if pick.phase == "ready":
                checkpoint("document_requested")
            checkpoint()
            confirmed = transport.clear_document(doc, notes, root, detach=False)
            _require(confirmed.get("success") is True)
        tree._children(notes, [])
        _require(parent() == notes)
        checkpoint("document_trashed")
    if pick.phase == "document_trashed":
        checkpoint("detach_requested")
    if pick.phase == "detach_requested":
        tree._children(notes, [])
        if parent() == notes:
            _verify_location(tree)
            tree._children(notes, [])
            checkpoint()
            moved = transport.clear_document(doc, notes, root, detach=True)
            _require(moved.get("id") == doc and moved.get("success") is True
                     and moved.get("parent_ids") == [root] and moved.get("title") == title)
        _require(parent() == root and doc not in tree._listed_ids(root))
        checkpoint("document_detached")
    _require(parent() == root and doc not in tree._listed_ids(root))


def clear(state, config_path, job, revision, phase, cancelled=lambda: False):
    """Run one confirmed action with an exclusive lease for just this job."""
    _require(isinstance(job, str) and re.fullmatch(r"[a-f0-9]{24}", job))
    from .cloud_review import open_review
    with job_lock(state, job), open_review(state, job, config_path) as cloud:
        pick = selection(state, job)
        _require(pick.revision == revision and pick.phase == phase and phase != "finished")
        config = load_config(config_path)
        route = pick.tasks["route"]["settings"]
        personal = live(config, route)
        work = project(config, OTHER)
        _require(not pick.route.get("drive_reader_emails"))
        stages = [stage for stage in INBOX if stage in pick.tasks]
        for stage in stages:
            for name, view in ((stage, work), (INBOX[stage], personal)):
                settings = pick.tasks[name]["settings"]
                current = live(config, settings, pick.route if view is personal else None)
                _require(current["drive_account"] == view["drive_account"])
        runner = ConnectorRunner(state, Path(__file__).parent, config_path=config_path)
        transcript = pick.result / "input/transcript.json"
        if not transcript.exists():
            transcript = pick.state / "recordings" / job / "transcript.json"
        _require(transcript.resolve() == transcript and pick.result.resolve() == pick.result)

        def approved():
            if cloud:
                return cloud.approved_route(route)
            return runner.approved_route(job, transcript, route)[0]
        _require(approved() == pick.route)

        def guard():
            if cloud:
                cloud.guard()
            _require(not cancelled() and load_config(config_path) == config
                     and job not in stopped_jobs(pick.state, job))

        def checkpoint(next_phase=None):
            guard()
            current = selection(state, job)
            _require(current.revision == pick.revision and current.phase == pick.phase)
            _require(approved() == pick.route)
            if next_phase:
                pick.save(next_phase)

        u, transport = _connection(state, work, guard, cancelled)
        original = Processing(runner, u, job, pick.tasks[stages[0]]["settings"], work, transcript)
        _require(not (original.directory / "move.json").exists())
        saved = original._inventory()
        _require(set(saved) == {INBOX[key] for key in stages})
        filed = _filed(pick, personal, saved)
        ids, copies = _tree_ids(saved), _tree_ids(filed)
        protected = {work["drive_account"]["meetings_root_id"], personal["drive_account"]["meetings_root_id"],
                     original.source["drive_folder_id"], work["publish"]["template_document_id"],
                     personal["publish"]["template_document_id"],
                     *(part["drive_folder_id"] for view in (route, config["route"], work["route"])
                       for c in view["companies"] for part in c.get("drive_folder_path", [c]))}
        _require(not ids & copies and not (ids | copies) & {pick.processing, pick.personal}
                 and not (ids | copies | {pick.processing, pick.personal}) & protected)
        proof = next(iter(saved.values()))[0]["receipt"]
        folder, name, source = pick.processing, proof["meeting_folder_name"], original.source["drive_folder_id"]
        info = original.files.metadata(folder)
        if pick.phase == "folder_requested" and original.files.is_trashed(info, folder, source, name):
            checkpoint("finished")
            return
        original.files.verify(info, folder, source, name)
        target, _ = _connection(state, personal, guard, cancelled)
        auth = GoogleDriveAuth(personal["archive"]["large_files"]["credentials_file"],
                               required_scope=DRIVE_SCOPE, expected_email=target.expected_owner)
        reader = DriveReads(auth, target.expected_owner, guard)
        copy = MeetingTree(target, reader, job, pick.route, transcript)

        with target.verification(), u.verification():
            _confirm_tree(copy, filed, pick.personal)
            removed = False
            if pick.has_doc and phase != "ready":
                notes = saved["publish"][0]["receipt"]["folder_id"]
                removed = not original._listed_ids(notes)
                _require(removed or phase == "document_requested")
            _confirm_tree(original, saved, folder, document_trashed=removed)
            if pick.has_doc:
                _clear_document(pick, original, transport, saved["publish"][0], checkpoint)
                # Refresh both inventories after the independent Docs operation.
                _confirm_tree(copy, filed, pick.personal)
                _confirm_tree(original, saved, folder, document_trashed=True)
            # No folder other than the reserved meeting ID is ever sent to Trash.
            if pick.phase != "folder_requested":
                checkpoint("folder_requested")
            checkpoint()
            original.files.trash_meeting(folder, source, name)
            checkpoint("finished")
