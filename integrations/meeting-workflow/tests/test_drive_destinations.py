"""Two independent simulated Google accounts through the production workflow."""
import copy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import test_native_template_drive as nt
import test_pipeline_routing as rt
import test_resumable_drive as media
from quill_workflow.codex_drive_transport import validate_arguments
# Load the sharing transport subclass before setUp replaces its Drive base with a test double.
from quill_workflow import sharing
from quill_workflow.drive_destinations import new_job, project, live
from quill_workflow.drive_upload import FOLDER_MIME, NATIVE_TEMPLATE_FORMAT, native_template_sha256
from quill_workflow.google_drive_auth import DRIVE_SCOPE, FILE_SCOPE
from quill_workflow.pipeline import NeedsConfiguration, WorkflowError, atomic_json, read_json
from quill_workflow.folder_choice_refresh import refresh_folder_choices
from quill_workflow.routing import RoutingError, RoutingReviews
from quill_workflow.queue_status import retry_revision


class WorkDrive(nt.NativeDrive):
    OWNER = "work-owner@example.test"
    ROOT = "work_root_1234"
    COMPANY = "work_company_123"
    TEMPLATE = "work_template_123"


def account(drive, key):
    return dict(email=drive.OWNER, link_id="link_" + key, profile_id="profile_" + key,
                meetings_root_id=drive.ROOT, verified_at=1)


def template(drive):
    return dict(template_document_id=drive.TEMPLATE,
                template_sha256=native_template_sha256(drive.documents[drive.TEMPLATE]))


class DestinationTests(unittest.TestCase):
    tearDown = rt.PipelineRoutingTests.tearDown
    states = rt.PipelineRoutingTests.states
    enqueue = rt.PipelineRoutingTests.enqueue

    def setUp(self):
        rt.PipelineRoutingTests.setUp(self)
        atomic_json(self.session / "meta.json", {
            "started": "2026-08-15T00:00:00Z", "ended": "2026-08-15T00:01:00Z",
            "files": {"mic": "mic.caf", "system": "system.caf"}})
        self.work, self.personal = w, p = WorkDrive(), nt.NativeDrive()
        self.general = p.add("general_folder_123", "General", p.ROOT, FOLDER_MIME)
        old = p.add("old_sales_123", "Sales", p.COMPANY, FOLDER_MIME)
        self.processing = w.add("new_processing_123", "Processing", w.COMPANY, FOLDER_MIME)
        self.sales = w.add("new_sales_123", "Sales", w.COMPANY, FOLDER_MIME)
        for item in [w.items[self.sales], p.items[old]]:
            item.update(shared=True)
            item["permissions"] += [{"type": "user", "role": "reader", "emailAddress": a}
                                    for a in media.READERS]
        self.companies.extend([
            dict(id="general", name="General", drive_folder_id=self.general),
            dict(id="sales", name="Acme / Sales", drive_folder_id=old,
                 drive_reader_emails=media.READERS, drive_folder_path=[
                     dict(name="Acme", drive_folder_id=p.COMPANY), dict(name="Sales", drive_folder_id=old)])])
        self.accounts = {key: account(drive, key) for key, drive in (("work", w), ("home", p))}
        self.drives = {"work": w, "home": p}
        base = dict(enabled=True, type="codex_drive", text_format=NATIVE_TEMPLATE_FORMAT,
                    requires_route=True, meetings_root_id=p.ROOT, account_link_id="link_home")

        def large(key):
            return {"type": "google_drive_resumable", "credentials_file": str(self.root / key)}

        self.block = dict(
            version=1, enabled=True, primary_label="Personal", secondary_label="Work",
            folders={"acme": {"path": [w.COMPANY], "viewers": "same"},
                     "sales": {"path": [w.COMPANY, self.sales], "viewers": "same"}},
            secondary_account=self.accounts["work"], large_files=large("work"),
            processing=dict(parent_company="acme", name="Processing", drive_folder_id=self.processing),
            **template(w))
        self.config.update(drive_account=self.accounts["home"], archive=dict(base, large_files=large("home")),
                           publish=dict(base, **template(p)), drive_destinations=self.block)
        self.config["route"].update(auto_file_explicit_companies=True)
        self.runner.config_path = self.root / "workflow.json"
        self.write()
        self.reserved, self.uploads, self.moves = [], [], []
        self.lost, self.offline = False, False
        self.grants = {"work": [FILE_SCOPE], "home": [DRIVE_SCOPE]}
        self.metadata = {}
        for module, value in [
                ("native_template.expected_text", nt.expected_text),
                ("native_template.plan_requests", nt.plan_requests),
                ("native_template.verify_document", nt.verify_document),
                ("drive_processing.verify_document", nt.verify_document),
                ("google_drive_auth.GoogleDriveAuth", self.auth),
                ("drive_processing.GoogleDriveAuth", self.auth),
                ("codex_drive_transport.CodexDriveTransport", self.transport),
                ("drive_files._http_request", self.request), ("resumable_drive._http_request", self.request)]:
            mock = patch("quill_workflow." + module, value)
            mock.start()
            self.addCleanup(mock.stop)

    def write(self):
        atomic_json(self.runner.config_path, self.config)

    def execute(self, argv, cwd, timeout):
        self.calls.append(argv[0])
        if argv[0] == "notes":
            atomic_json(argv[1], {"schema_version": 1,
                        "summary": [{"text": "The agenda was agreed.", "evidence": [0]}]})
        elif argv[0] == "route":
            self.assertNotIn("credentials_file", Path(argv[2]).read_text())
            atomic_json(argv[3], self.suggestion)
        else:
            self.fail("Unexpected connector")

    def auth(self, credentials, **restrictions):
        key = Path(credentials).name
        profile = {"email": self.drives[key].OWNER, "scopes": self.grants[key]}
        return SimpleNamespace(access_token=lambda: key, preflight=lambda: profile, verify_owner=lambda: profile)

    def transport(self, *args, account_link_id, **kwargs):
        key = account_link_id.split("_")[1]
        profile = self.accounts[key]

        def invoke(tool, arguments):
            if tool == "get_profile":
                return {"id": profile["profile_id"], "email": self.drives[key].OWNER}
            if tool == 'update_file':
                validate_arguments(tool, arguments, account_link_id=account_link_id)
                return self.move(self.drives[key], arguments)
            return self.drives[key](tool, arguments)
        return SimpleNamespace(invoke=invoke)

    def request(self, method, url, *, headers, body, timeout):
        key = headers["Authorization"].split()[1]
        d = self.drives[key]
        identity = urlsplit(url).path.split("/")[-1]
        if self.offline:
            raise OSError("synthetic connection interruption")
        if identity == "generateIds":
            reserved = "reserved_%s_%04d" % (key, len(self.reserved))
            self.reserved.append(reserved)
            return media.response(value={"ids": [reserved]})
        if method == "GET":
            if identity not in d.items:
                return media.response(404)
            item = d.items[identity]
            info = media.private(identity, item["mime_type"])
            info.update(owners=[{"emailAddress": d.OWNER, "me": True}], parents=item["parent_ids"],
                        permissions=item["permissions"], shared=item["shared"], name=item["title"],
                        size=item["size"], **item.get("media", {}))
            return media.response(value=info)
        if method == "POST":
            values = json.loads(body)
            if values["mimeType"] == FOLDER_MIME:
                d.add(values["id"], values["name"], values["parents"][0], FOLDER_MIME)
                return media.response(value={"id": values["id"]})
            self.metadata[key] = values
            return media.response(headers={"Location": media.SESSION})
        if method == "PUT":
            meta = self.metadata[key]
            item = d.add(meta["id"], meta["name"], meta["parents"][0], meta["mimeType"], len(body))
            d.items[item]["media"] = dict(md5Checksum=hashlib.md5(body).hexdigest(),
                                          appProperties=meta["appProperties"])
            self.uploads.append((key, item))
            return media.response(201, {"id": item})
        self.fail("No direct parent or sharing operations on the per-file grant")

    def move(self, d, arguments):
        self.assertIs(d, self.work)
        self.assertEqual(set(arguments), {"fileId", "addParents", "removeParents", "name"})
        identity = arguments["fileId"]
        parent = arguments["addParents"]
        self.assertEqual([arguments["removeParents"]], d.items[identity]["parent_ids"])
        d.items[identity].update(parent_ids=[parent], title=arguments["name"])

        def inherit(item):
            item.update(shared=d.items[parent]["shared"], permissions=copy.deepcopy(d.items[parent]["permissions"]))
            for child in d.items.values():
                if child["parent_ids"] == [item["id"]]:
                    inherit(child)
        inherit(d.items[identity])
        self.moves.append((identity, parent))
        if self.lost:
            self.lost = False
            raise OSError("response lost")
        return {"id": identity, "success": True, "mime_type": FOLDER_MIME,
                "title": arguments["name"], "parent_ids": [parent]}

    def check(self, job, **states):
        actual = self.states(job)
        self.assertEqual({k: actual.get(k) for k in states}, states,
                         [(x["stage"], x["status"], x["error"]) for x in self.queue.tasks(job)])

    def drain(self, job):
        for _ in range(6):
            before = self.states(job)
            self.queue.run_ready(self.runner)
            if before == self.states(job):
                break

    def stage(self):
        job = self.enqueue()
        self.drain(job)
        self.check(job, processing_media="succeeded", processing_notes="succeeded", notes="succeeded",
                   route="held", archive="pending", publish="pending")
        self.assertEqual(self.moves, [])
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(self.personal.calls)
        self.assertFalse(self.queue.has_work())
        self.folder = self.receipt(job, "processing_media")["meeting_folder_id"]
        self.assertEqual(self.work.items[self.folder]["parent_ids"], [self.processing])
        self.assertFalse(self.work.items[self.folder]["shared"])
        self.assertEqual(self.folder, self.receipt(job, "processing_notes")["meeting_folder_id"])
        return job

    def receipt(self, job, stage):
        return json.loads(next(t["receipt"] for t in self.queue.tasks(job) if t["stage"] == stage))

    def choose(self, job, company):
        self.reviews.approve(job, company, self.reviews.get(job)["revision"])
        self.queue.release(job, "route", self.config)
        self.drain(job)

    def test_private_processing_then_shared_destination_moves_once(self):
        meta = self.session / "meta.json"
        atomic_json(meta, dict(read_json(meta), recording_timezone="UTC"))
        job = self.stage()
        self.choose(job, "sales")
        self.check(job, route="succeeded", archive="succeeded", publish="succeeded")
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.work.native_writes), 2)
        self.assertTrue(self.work.items[self.folder]["shared"])
        self.assertIn("8/15/26", self.work.items[self.folder]["title"])
        for stage in ("archive", "publish"):
            final = read_json(self.queue.state / "results" / job / ("drive-" + stage + ".json"))
            self.assertEqual(final["receipt"]["meeting_folder_id"], self.folder)
        self.assertFalse(self.personal.calls)

    def test_personal_copy_uses_own_upload_and_doc_without_a_cross_account_grant(self):
        job = self.stage()
        self.choose(job, "general")
        self.check(job, route="succeeded", archive="succeeded", publish="succeeded")
        self.assertFalse(self.moves)
        self.assertEqual([key for key, _ in self.uploads], ["work", "work", "home", "home"])
        self.assertEqual(len(self.personal.native_writes), 2)
        self.assertFalse(self.work.items[self.folder]["shared"])
        self.assertEqual(self.work.items[self.folder]["parent_ids"], [self.processing])
        self.assertEqual(len([i for i in self.personal.items.values() if i["parent_ids"] == [self.general]]), 1)
        self.assertFalse(any(x["shared"] for x in self.personal.items.values()
                             if x["title"] != "Sales"))

    def add_private_choices(self):
        self.block["additional_folders"] = [
            dict(id=key, parent_company="acme", name=label, description=label + " meetings",
                 drive_folder_id=self.work.add("new_work_" + key, label, self.work.COMPANY, FOLDER_MIME))
            for key, label in (("training", "Training and Support"), ("community", "Community"))]
        self.write()

    def test_new_work_choices_are_private_and_only_exist_on_work_drive(self):
        from quill_workflow import review_server, review_library
        before = copy.deepcopy(self.config["route"])
        self.add_private_choices()
        job = self.stage()
        groups = review_library.meeting_index(self.queue.state)[job]["drive_choices"]
        self.assertEqual(groups, [{"name": "Work", "ids": ["acme", "community", "sales", "training"]},
                                  {"name": "Personal", "ids": ["general"]}])
        server = rt.create_server(self.queue.state)
        self.addCleanup(server.server_close)
        page = review_server._reviews_page(server, selected=rt._selection(job))
        for name in ("Training and Support", "Community"):
            self.assertIn(name, page)
        self.choose(job, "community")
        self.check(job, route="succeeded", archive="succeeded", publish="succeeded")
        self.assertEqual(self.moves, [(self.folder, "new_work_community")])
        self.assertFalse(self.work.items[self.folder]["shared"])
        self.assertFalse(self.personal.calls)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(before, self.config["route"])

    def test_sidebar_includes_private_destinations_before_the_first_new_job(self):
        from workflow import review_action_summaries
        self.add_private_choices()
        def catalog():
            summary = review_action_summaries(self.runner.config_path, self.queue.state)
            return {c["id"]: c for c in summary["folder_catalog"]}
        items = catalog()
        self.assertEqual(items["training"]["drive_folder_path"][0]["drive_folder_id"], self.work.COMPANY)
        self.assertEqual(items["community"]["drive_folder_id"], "new_work_community")
        self.assertNotIn("drive_reader_emails", items["sales"])
        self.block["additional_folders"][0]["drive_folder_id"] = self.processing
        self.write()
        self.assertEqual(set(catalog()), {c["id"] for c in self.companies})
        self.assertFalse(self.queue.tasks())

    def test_reject_shared_or_ambiguous_new_children(self):
        self.add_private_choices()
        original = self.block["additional_folders"][0]
        for update in (dict(name="sALES"), dict(name="PROCESSING"), dict(name="community"),
                       dict(name="../other"), dict(id="quill-processing"), dict(id="general"),
                       dict(drive_folder_id="old_sales_123"), dict(drive_folder_id=self.work.TEMPLATE),
                       dict(drive_folder_id=self.processing), dict(drive_folder_id=self.sales),
                       dict(parent_company="general"), dict(parent_company="sales"),
                       dict(drive_reader_emails=media.READERS)):
            self.block["additional_folders"][0] = dict(original, **update)
            with self.subTest(update=update), self.assertRaises(NeedsConfiguration):
                project(self.config)
        self.block["additional_folders"][0] = original
        self.work.items["new_work_training"].update(shared=True, permissions=self.work.items[self.sales]["permissions"])
        job = self.stage()
        self.choose(job, "training")
        self.check(job, route="succeeded", archive="held", publish="held")
        self.assertFalse(self.moves)

    def test_prior_plan_remains_frozen_across_new_private_choices_and_retry(self):
        initial = project(self.config, "secondary")
        self.offline = True
        job = self.enqueue()
        self.drain(job)
        self.choose(job, "sales")
        self.add_private_choices()
        self.assertEqual(live(self.config, initial["archive"])["route"], initial["route"])
        self.assertNotIn("training", live(self.config, initial["route"])["route"]["drive_plan"]["assignment"])
        self.offline = False
        self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)
        self.drain(job)
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertEqual(self.moves, [(self.receipt(job, "processing_media")["meeting_folder_id"], self.sales)])
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(self.personal.calls)

    def test_added_choices_do_not_mask_a_changed_account_or_destination(self):
        previous = project(self.config)
        self.add_private_choices()
        new = project(self.config)
        self.block["additional_folders"][0]["drive_folder_id"] = "substitute_id"
        with self.assertRaises(NeedsConfiguration):
            live(self.config, new["route"])
        self.block["folders"]["sales"]["viewers"] = "private"
        for settings in (previous["route"], previous["archive"], previous["publish"]):
            with self.assertRaises(NeedsConfiguration):
                live(self.config, settings)

    def test_account_and_folder_assignment_frozen_until_resolved(self):
        original = copy.deepcopy(self.config)
        projected = new_job(self.config)
        self.assertEqual(self.config, original)
        self.assertFalse(projected["route"]["auto_file_explicit_companies"])
        self.assertTrue(projected["route"]["review_required"])
        old = self.config["archive"]
        self.assertIs(live(self.config, old), self.config)
        self.block["processing"]["drive_folder_id"] = "substituted_processing"
        with self.assertRaises(NeedsConfiguration):
            live(self.config, projected["archive"])
        self.block["folders"].pop("sales")
        with self.assertRaises(NeedsConfiguration):
            project(self.config)

    def test_partial_transcript_requires_a_new_choice_even_if_a_folder_was_saved(self):
        from quill_workflow.review_server import _reviews_page
        from quill_workflow.capture_quality import TRANSCRIPTION_NOTICES
        path = self.session / "transcript.json"
        path.unlink()
        job = self.queue.enqueue(self.session, self.config, recording_ready=True)
        early = rt.early_folder_choice(self.queue.state, job)
        self.reviews.approve(job, "sales", early["revision"])
        self.drain(job)
        atomic_json(path, dict(self.transcript, transcription_failed_sources=["system"]))
        self.assertEqual(self.queue.enqueue(self.session, self.config, handoff=True), job)
        self.drain(job)
        self.check(job, notes="succeeded", processing_media="succeeded", processing_notes="succeeded",
                   route="held", archive="pending", publish="pending")
        self.assertNotIn("route", self.calls)
        self.assertFalse(self.moves or self.personal.calls or self.queue.has_work())
        review = self.reviews.get(job)
        self.assertEqual(review["status"], "pending")
        self.assertEqual(review["early_company_id"], "sales")
        with self.assertRaises(RoutingError):
            self.reviews.approve(job, "sales", early["revision"])
        server = rt.create_server(self.queue.state)
        self.addCleanup(server.server_close)
        page = _reviews_page(server, selected=rt._selection(job))
        self.assertIn("File with partial transcript", page)
        self.assertIn("Your earlier choice was Acme / Sales", page)
        self.assertIn(TRANSCRIPTION_NOTICES["system"], page)
        self.choose(job, "sales")
        self.drain(job)
        self.check(job, route="succeeded", archive="succeeded", publish="succeeded")
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(len(self.uploads), 2)

    def test_silence_settles_native_handoff_once_without_empty_notes_or_filing(self):
        path = self.session / "transcript.json"
        path.unlink()
        job = self.queue.enqueue(self.session, self.config, recording_ready=True)
        self.drain(job)
        atomic_json(path, {"segments": [], "no_speech_detected": True})
        for _ in range(2):
            self.assertEqual(self.queue.enqueue(self.session, self.config, handoff=True), job)
            self.drain(job)
        self.check(job, processing_media="succeeded", notes="held", route="pending")
        note = next(t for t in self.queue.tasks(job) if t["stage"] == "notes")
        self.assertIn("No speech detected", note["error"])
        self.assertEqual(note["attempts"], 1)
        self.assertFalse(self.queue.has_work() or self.moves or self.personal.calls or self.calls)
        self.assertEqual(len(self.uploads), 2)
        with self.assertRaises(WorkflowError):
            self.queue.attach_transcript(job, path)

    def test_early_choice_before_transcript_and_no_duplicate_handoff(self):
        (self.session / "transcript.json").unlink()
        job = self.queue.enqueue(self.session, self.config, recording_ready=True)
        choice = rt.early_folder_choice(self.queue.state, job)
        self.assertIsNotNone(choice)
        self.reviews.approve(job, "sales", choice["revision"])
        self.drain(job)
        self.check(job, processing_media="succeeded", notes="held", processing_notes="pending",
                   route="pending", archive="pending", publish="pending")
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(self.moves)
        atomic_json(self.session / "transcript.json", self.transcript)
        self.assertEqual(self.queue.enqueue(self.session, self.config, handoff=True), job)
        self.drain(job)
        self.check(job, route="succeeded", archive="succeeded", publish="succeeded")
        self.assertEqual(self.calls, ["notes"])
        self.assertEqual(self.queue.enqueue(self.session, self.config, handoff=True), job)
        self.assertEqual(self.queue.run_ready(self.runner), 0)
        self.assertEqual(len(self.moves), 1)
        self.assertEqual(len(self.uploads), 2)

    def test_user_stops_before_upload(self):
        job = self.enqueue()
        choice = rt.early_folder_choice(self.queue.state, job)
        self.reviews.skip(job, choice["revision"])
        self.drain(job)
        self.check(job, notes="succeeded", processing_media="held", processing_notes="held")
        self.assertEqual(self.moves + self.uploads + self.work.calls + self.personal.calls, [])
        self.assertFalse(self.queue.has_work())

    def test_extra_child_blocks_move_even_if_invisible_to_direct_upload_grant(self):
        job = self.stage()
        stage = self.receipt(job, "processing_media")["folder_id"]
        self.work.add("unrelated_file_123", "Foreign file", stage, "application/json")
        self.choose(job, "sales")
        self.check(job, route="succeeded", archive="held", publish="held")
        self.assertFalse(self.moves)
        self.assertFalse(self.work.items[self.folder]["shared"])

    def test_edited_document_stays_private(self):
        job = self.stage()
        edited, = (value for key, value in self.work.documents.items() if key != self.work.TEMPLATE)
        edited["tabs"][0]["body"]["text"] += "unrelated edits"
        self.choose(job, "sales")
        self.check(job, archive="held", publish="held")
        self.assertFalse(self.moves)

    def test_different_viewers_are_never_autoaccepted(self):
        job = self.stage()
        self.work.items[self.sales]["permissions"][-1].update(role="writer")
        self.choose(job, "sales")
        self.check(job, archive="held", publish="held")
        self.assertFalse(self.moves)
        self.assertFalse(self.queue.has_work())

    def after_move_reads(self, edit):
        from quill_workflow.drive_files import WorkFiles
        original = WorkFiles.metadata_group
        track = self.uploads[0][1]

        def read(files, ids):
            items = original(files, ids)
            if self.moves and track in items and self.folder in items:
                edit(items[track])
            return items

        return patch.object(WorkFiles, "metadata_group", read)

    def test_missing_viewers_after_the_move_rechecks_the_tree_without_another_write(self):
        job = self.stage()
        steps = [1, 0]

        def lag(item):
            if steps:
                count = steps.pop()
                item.update(shared=bool(count), permissions=item["permissions"][:count + 1])

        with self.after_move_reads(lag), patch("quill_workflow.drive_processing.time.sleep") as wait:
            self.choose(job, "sales")
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.work.native_writes), 2)

    def test_persistent_missing_viewers_still_block_both_stages(self):
        job = self.stage()

        def missing(item):
            item["permissions"].pop()

        with self.after_move_reads(missing), patch("quill_workflow.drive_processing.time.sleep") as wait:
            self.choose(job, "sales")
        self.check(job, archive="held", publish="held")
        self.assertEqual(wait.call_count, 4)
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertFalse(read_json(self.queue.state / "results" / job / "processing/move.json")["verified"])

    def test_unexpected_reader_after_move_never_retries_as_missing(self):
        job = self.stage()

        def unexpected(item):
            item["permissions"][-1]["emailAddress"] = "unknown@example.test"

        with self.after_move_reads(unexpected), patch("quill_workflow.drive_processing.time.sleep") as wait:
            self.choose(job, "sales")
        self.check(job, archive="held", publish="held")
        wait.assert_not_called()
        self.assertEqual(self.moves, [(self.folder, self.sales)])

    def test_recheck_stops_when_destination_access_changes(self):
        job = self.stage()

        def missing(item):
            item["permissions"].pop()

        def change(_):
            self.work.items[self.sales]["permissions"][-1]["role"] = "writer"

        with self.after_move_reads(missing), patch("quill_workflow.drive_processing.time.sleep", side_effect=change) as wait:
            self.choose(job, "sales")
        self.check(job, archive="held", publish="held")
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(self.moves, [(self.folder, self.sales)])

    def test_offline_upload_keeps_notes_and_user_choice_usable(self):
        self.offline = True
        job = self.enqueue()
        self.drain(job)
        self.check(job, notes="succeeded", route="held", processing_media="retry",
                   processing_notes="retry", archive="pending", publish="pending")
        self.choose(job, "sales")
        self.check(job, route="succeeded", archive="pending")
        self.assertFalse(self.moves)
        self.offline = False
        revision = retry_revision(self.queue.tasks(job))
        self.assertEqual(set(self.queue.retry_failed(job, revision, self.config)),
                         {"processing_media", "processing_notes"})
        self.drain(job)
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertEqual(len(self.moves), 1)

    def lost_processing_copy(self):
        def timestamp(document):
            stamp = datetime.now(timezone.utc).isoformat()
            item = self.work.items[document["documentId"]]
            for data in (document, item):
                data.update(created_time=stamp, modified_time=stamp)
            self.copy_id = item["id"]

        self.work.after_copy = timestamp
        self.work.fail_copy = True
        job = self.enqueue()
        self.drain(job)
        self.check(job, processing_media="succeeded", processing_notes="retry")
        message = next(t["error"] for t in self.queue.tasks(job) if t["stage"] == "processing_notes")
        self.assertIn("private Notes folder", message)
        self.assertIn("automatically", message)
        self.assertEqual(len(self.work.native_writes), 1)
        self.journal = self.queue.state / "results" / job / "processing" / "drive-publish.json"
        self.assertNotIn("id", read_json(self.journal)["operations"]["file:native-template"])
        self.work.fail_copy = False
        self.folder = self.receipt(job, "processing_media")["meeting_folder_id"]
        return job

    def retry_copy(self, job):
        self.queue.run_ready(self.runner, now=time.time() + 3600)
        self.drain(job)

    def test_lost_private_copy_finds_same_pristine_document_and_files_once(self):
        job = self.lost_processing_copy()
        media = self.receipt(job, "processing_media")
        self.choose(job, "sales")
        self.assertFalse(self.moves)
        self.retry_copy(job)
        self.check(job, processing_notes="succeeded", route="succeeded", archive="succeeded", publish="succeeded")
        op = read_json(self.journal)["operations"]["file:native-template"]
        self.assertTrue(op["reconciled"])
        self.assertEqual(op["id"], self.copy_id)
        self.assertEqual(op["fill"]["revision"], "before-fill")
        self.assertEqual(self.work.native_writes[-1][1]["document_id"], self.copy_id)
        self.assertEqual([tool for tool, _ in self.work.native_writes], ["copy_file", "batch_update_document"])
        self.assertEqual(self.receipt(job, "processing_media"), media)
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(self.personal.calls)

    def test_lost_private_copy_missing_then_explicit_retry_after_visibility(self):
        job = self.lost_processing_copy()
        self.work.items[self.copy_id]["trashed"] = True
        self.retry_copy(job)
        self.check(job, processing_notes="held")
        self.assertEqual(len(self.work.native_writes), 1)
        self.work.items[self.copy_id]["trashed"] = False
        self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)
        self.drain(job)
        self.check(job, processing_notes="succeeded")
        self.assertEqual(len(self.work.native_writes), 2)
        self.assertEqual(len(self.uploads), 2)

    def test_lost_private_copy_cannot_adopt_ambiguous_or_changed_document(self):
        job = self.lost_processing_copy()
        original = read_json(self.journal)
        saved_item = copy.deepcopy(self.work.items[self.copy_id])
        saved_doc = copy.deepcopy(self.work.documents[self.copy_id])
        for case in ("duplicate", "extra", "edited", "shared", "different", "no-time", "late",
                     "stale", "unreserved", "no-revision", "truncated"):
            with self.subTest(case=case):
                self.work.items.pop("unknown_item_123", None)
                self.work.list_override = None
                item = self.work.items[self.copy_id] = copy.deepcopy(saved_item)
                doc = self.work.documents[self.copy_id] = copy.deepcopy(saved_doc)
                journal = copy.deepcopy(original)
                ops = journal["operations"]
                parent = ops["stage"]["id"]
                if case in ("duplicate", "extra"):
                    name = item["title"] if case == "duplicate" else "unrelated"
                    self.work.add("unknown_item_123", name, parent, nt.DOCUMENT_MIME)
                elif case == "edited":
                    item["modified_time"] = doc["modified_time"] = "2026-01-01T00:00:00Z"
                elif case == "shared":
                    item["shared"] = True
                elif case == "different":
                    doc["tabs"][0]["style"]["font"] = "Changed"
                elif case == "no-time":
                    del item["created_time"]
                elif case in ("late", "stale"):
                    ops["file:native-template"]["dispatched_at"] += -3600 if case == "late" else 3600
                elif case == "unreserved":
                    del ops["stage"]["reservation"]
                elif case == "no-revision":
                    del doc["revisionId"]
                else:
                    self.work.list_override = lambda p, a: (
                        dict(files=[item], next_page_token="more") if p == parent else None)
                atomic_json(self.journal, journal)
                if self.states(job)["processing_notes"] == "held":
                    self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)
                self.retry_copy(job)
                self.check(job, processing_notes="held")
                self.assertNotIn("id", read_json(self.journal)["operations"]["file:native-template"])
                self.assertEqual(len(self.work.native_writes), 1)
                self.assertFalse(self.moves)

    def test_recovered_copy_revision_change_prevents_first_edit(self):
        from quill_workflow.drive_upload import DriveUploader
        job = self.lost_processing_copy()
        recover = DriveUploader._recover_template_copy

        def race(uploader, *args):
            result = recover(uploader, *args)
            self.work.documents[self.copy_id]["revisionId"] = "another-edit"
            return result

        with patch.object(DriveUploader, "_recover_template_copy", race):
            self.retry_copy(job)
        self.check(job, processing_notes="held")
        self.assertEqual(len(self.work.native_writes), 1)
        self.assertFalse(self.moves)

    def test_lost_move_response_uses_same_folder_and_preserves_receipts(self):
        job = self.stage()
        self.lost = True
        self.choose(job, "sales")
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertIn("retry", self.states(job).values())
        self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)
        self.drain(job)
        self.check(job, publish="succeeded", archive="succeeded")
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertEqual(len(self.work.native_writes), 2)
        self.assertEqual(len(self.uploads), 2)

    def test_legacy_waiting_meeting_keeps_original_destination_when_pairing_enabled(self):
        self.config.pop("drive_destinations")
        self.config["route"]["auto_file_explicit_companies"] = False
        self.write()
        job = self.enqueue()
        self.queue.run_ready(self.runner, stages=("notes", "route"))
        before = self.queue.tasks(job)
        self.config["drive_destinations"] = self.block
        self.write()
        self.assertEqual(self.enqueue(), job)
        self.assertEqual(before, self.queue.tasks(job))
        self.choose(job, "acme")
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertNotIn("processing_media", self.states(job))
        self.assertFalse(self.work.calls)
        self.assertEqual([key for key, _ in self.uploads], ["home", "home"])

    def held_legacy(self, *, prefixes=False):
        self.config.pop("drive_destinations")
        self.suggestion.update(confidence="medium", ambiguous=True)
        if prefixes:
            for name in ("mic.caf", "system.caf"):
                (self.session / name).write_bytes(b"x" * (media.CHUNK_ALIGNMENT + 1))
        self.write()
        job = self.enqueue()

        def partial(method, url, **kwargs):
            if method == "PUT":
                self.assertEqual(len(kwargs["body"]), media.CHUNK_ALIGNMENT)
                return media.response(308, headers={"Range": "bytes=0-%d" % (media.CHUNK_ALIGNMENT - 1)})
            return self.request(method, url, **kwargs)

        with patch("quill_workflow.resumable_drive._http_request", partial):
            self.drain(job)
        self.check(job, notes="succeeded", prepare_media="succeeded", route="held", archive="pending", publish="pending")
        self.config["drive_destinations"] = self.block
        self.add_private_choices()
        self.old_review = self.reviews.get(job)
        self.assertEqual(self.old_review["status"], "pending")
        self.old_tasks = self.queue.tasks(job)
        self.personal.calls.clear()
        self.assertFalse(self.uploads)
        self.assertFalse(self.moves)
        return job

    def refresh(self, job, pin=None):
        path = self.runner.config_path
        return refresh_folder_choices(self.queue, path, job, self.old_review["revision"],
                                      drive_revision=pin or hashlib.sha256(path.read_bytes()).hexdigest())

    def test_refresh_prepared_review_waits_for_choice_then_only_uses_work(self):
        from quill_workflow import review_server
        from quill_workflow.review_library import meeting_index
        job = self.held_legacy(prefixes=True)
        path = self.queue.state / "results" / job / "drive-media-preparation.json"
        prefix, receipts, calls = path.read_bytes(), [t["receipt"] for t in self.old_tasks], list(self.calls)
        updated = self.refresh(job)
        self.assertEqual(updated["status"], "pending")
        self.assertFalse(updated["auto_file_explicit_companies"])
        self.assertNotEqual(updated["revision"], self.old_review["revision"])
        for field in ("created_at", "suggestion", "transcript_sha256", "approved_route"):
            self.assertEqual(updated[field], self.old_review[field])
        self.assertEqual(meeting_index(self.queue.state)[job]["drive_choices"], [
            {"name": "Work", "ids": ["acme", "community", "sales", "training"]},
            {"name": "Personal", "ids": ["general"]}])
        self.drain(job)
        self.assertEqual([t["receipt"] for t in self.queue.tasks(job)], receipts)
        server = rt.create_server(self.queue.state)
        self.addCleanup(server.server_close)
        page = review_server._reviews_page(server, selected=rt._selection(job))
        for label in ("Community", "Training and Support", "Work Drive", "Personal Drive"):
            self.assertIn(label, page)
        self.assertNotIn("Private upload destination", page)
        self.assertNotIn("Open Work Processing copy", page)
        self.assertFalse(self.queue.has_work())
        self.assertFalse(self.work.calls or self.personal.calls or self.moves or self.uploads)
        with self.assertRaises(RoutingError):
            self.reviews.approve(job, "sales", self.old_review["revision"])
        with self.assertRaises(RoutingError):
            self.reviews.skip(job, self.old_review["revision"])
        with self.assertRaises(WorkflowError):
            self.refresh(job)
        self.choose(job, "sales")
        self.check(job, processing_media="succeeded", processing_notes="succeeded",
                   route="succeeded", archive="succeeded", publish="succeeded")
        self.assertEqual(self.calls, calls)
        self.assertEqual(self.moves, [(self.receipt(job, "archive")["meeting_folder_id"], self.sales)])
        self.assertEqual([key for key, _ in self.uploads], ["work", "work"])
        self.assertFalse(self.personal.calls)
        self.assertEqual(path.read_bytes(), prefix)
        self.assertEqual(len(self.work.native_writes), 2)

    def test_refresh_legacy_personal_choice_never_stages_on_work(self):
        job = self.held_legacy()
        self.refresh(job)
        self.choose(job, "general")
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertNotIn("processing_media", self.states(job))
        self.assertEqual([key for key, _ in self.uploads], ["home", "home"])
        self.assertFalse(self.work.calls or self.moves)

    def test_refresh_personal_after_session_expiry_reuses_reserved_ids(self):
        from urllib.parse import parse_qs
        job = self.held_legacy(prefixes=True)
        reserved = set(self.reserved)
        self.refresh(job)

        def expired(method, url, **kwargs):
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer home")
            if method == "PUT" and not kwargs["body"]:
                return media.response(404)
            if method == "PATCH":
                item = urlsplit(url).path.split("/")[-1]
                self.assertIn(item, reserved)
                args = parse_qs(urlsplit(url).query)
                self.assertEqual(args["removeParents"], [self.personal.ROOT])
                self.personal.items[item]["parent_ids"] = args["addParents"]
                return media.response(value={"id": item})
            return self.request(method, url, **kwargs)

        with patch("quill_workflow.resumable_drive._http_request", expired):
            self.choose(job, "general")
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertEqual({file["id"] for file in self.receipt(job, "archive")["files"]}, reserved)
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(self.work.calls or self.moves)

    def test_refresh_restarts_before_queue_commit_and_respects_keep_local(self):
        job = self.held_legacy()
        self.queue.db.execute("""CREATE TEMP TRIGGER interrupt_refresh BEFORE UPDATE OF settings ON tasks
                                 WHEN new.stage='archive' BEGIN SELECT RAISE(ABORT,'interrupted'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.refresh(job)
        self.queue.db.execute("DROP TRIGGER interrupt_refresh")
        self.assertEqual(self.reviews.get(job)["status"], "refreshing")
        self.assertEqual(self.queue.tasks(job), self.old_tasks)
        with self.assertRaises(RoutingError):
            self.reviews.skip(job, self.old_review["revision"])
        updated = self.refresh(job)
        self.reviews.skip(job, updated["revision"])
        self.drain(job)
        self.assertFalse(self.work.calls or self.personal.calls or self.uploads or self.moves)
        self.assertNotIn("processing_media", self.states(job))

    def test_refresh_rejects_ambiguous_writes_and_changed_configuration(self):
        job = self.held_legacy(prefixes=True)
        with self.assertRaises(WorkflowError):
            self.refresh(job, "wrong")
        self.block["folders"]["sales"]["viewers"] = "private"
        self.write()
        with self.assertRaises(WorkflowError):
            self.refresh(job)
        self.block["folders"]["sales"]["viewers"] = "same"
        self.write()
        result = self.queue.state / "results" / job
        path = result / "drive-publish.json"
        atomic_json(path, {})
        with self.assertRaises(WorkflowError):
            self.refresh(job)
        path.unlink()
        path = result / "drive-media-preparation.json"
        record = read_json(path)
        op = next(iter(record["operations"].values()))
        op["resumable"]["offset"] = op["resumable"]["identity"]["size"]
        atomic_json(path, record)
        with self.assertRaises(WorkflowError):
            self.refresh(job)
        self.assertEqual(self.old_review, self.reviews.get(job))
        self.assertEqual(self.old_tasks, self.queue.tasks(job))

    def test_refresh_retry_after_offline_work_approval_cannot_fall_back_to_personal(self):
        job = self.held_legacy(prefixes=True)
        self.refresh(job)
        self.offline = True
        self.choose(job, "sales")
        self.check(job, route="succeeded", processing_media="retry", processing_notes="retry",
                   publish="pending", archive="pending")
        self.assertFalse(self.uploads or self.personal.calls or self.moves)
        self.offline = False
        self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)
        self.drain(job)
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertEqual([key for key, _ in self.uploads], ["work", "work"])
        self.assertEqual(len(self.moves), 1)
        self.assertFalse(self.personal.calls)

    def test_refresh_restarts_with_original_revision_after_queue_commit(self):
        job = self.held_legacy()
        save = RoutingReviews._save

        def interrupt(reviews, record):
            if record["status"] == "pending":
                raise OSError("synthetic crash")
            return save(reviews, record)

        with patch.object(RoutingReviews, "_save", interrupt), self.assertRaises(OSError):
            self.refresh(job)
        self.assertEqual(self.reviews.get(job)["status"], "refreshing")
        with self.assertRaises(RoutingError):
            self.reviews.approve(job, "acme", self.old_review["revision"])
        with self.assertRaises(WorkflowError):
            refresh_folder_choices(self.queue, self.runner.config_path, job, self.old_review["revision"])
        self.assertEqual(self.refresh(job)["status"], "pending")
        self.choose(job, "community")
        self.check(job, archive="succeeded", publish="succeeded")
        self.assertEqual(self.moves[0][1], "new_work_community")

    def legacy_archive(self):
        self.config.pop("drive_destinations")
        self.config["route"]["auto_file_explicit_companies"] = False
        self.write()
        job = self.enqueue()
        self.queue.run_ready(self.runner, stages=("notes", "route"))
        self.choose(job, "acme")
        self.check(job, archive="succeeded", publish="succeeded")
        self.config["drive_destinations"] = self.block
        receipts = {k: self.receipt(job, k) for k in ("route", "publish", "archive")}
        original = receipts["archive"]["meeting_folder_id"]
        copies = {original: "work_meeting_123"}
        for stage in ("archive", "publish"):
            receipt = receipts[stage]
            copies[receipt["folder_id"]] = "folder_work_" + stage
            for n, file in enumerate(receipt["files"]):
                copies[file["id"]] = "file_work_" + stage + str(n)
        self.archive_path = self.queue.state / "drive-archive-links.json"
        self.archive_record = {"company_id": "sales", "folder_id": self.sales, "copies": copies, "missing": [],
                               "receipts_sha256": hashlib.sha256(json.dumps(receipts, sort_keys=True).encode()).hexdigest()}
        self.map = {"version": 1, "source_root": self.personal.ROOT, "target_root": self.work.ROOT,
                    "entries": {job: self.archive_record}}
        self.pin_map()
        return job, original, receipts

    def pin_map(self):
        atomic_json(self.archive_path, self.map)
        self.config["archive_links_sha256"] = hashlib.sha256(self.archive_path.read_bytes()).hexdigest()
        self.write()

    def test_historical_review_uses_verified_work_copies_without_changing_receipts(self):
        from quill_workflow import review_library, review_server
        job, original, receipts = self.legacy_archive()
        state, config = self.queue.state, self.runner.config_path
        tasks = self.queue.tasks(job)
        with patch.object(review_library, "_transcript", side_effect=AssertionError("slow list")):
            index = review_library.meeting_index(state, config=config)[job]
        self.assertEqual(index["storage"]["media"]["file_ids"], [])
        for item in (index, review_library.meeting_library(state, config=config)[job],
                     review_library.meeting_detail(state, job, config=config)):
            self.assertEqual(item["company_id"], "sales")
            self.assertEqual(item["folder_id"], self.sales)
            self.assertEqual(item["meeting_folder_id"], "work_meeting_123")
            self.assertEqual(item["archive_copy"]["document_id"], "file_work_publish0")
            self.assertNotIn(original, json.dumps(item))
        detail = review_library.meeting_detail(state, job, config=config)
        self.assertEqual(detail["storage_status"], "saved_in_drive")
        self.assertEqual(detail["storage"]["media"]["file_ids"], ["file_work_archive0", "file_work_archive1"])
        self.assertEqual(detail["storage"]["document"]["folder_id"], "folder_work_publish")
        server = rt.create_server(state, cleanup_config=config)
        self.addCleanup(server.server_close)
        page = review_server._reviews_page(server, selected=rt._selection(job))
        self.assertIn("https://drive.google.com/drive/folders/work_meeting_123", page)
        self.assertIn("https://docs.google.com/document/d/file_work_publish0/edit", page)
        self.assertIn("Open Work folder", page)
        tracks = review_server._reviews_page(server, selected=rt._selection(job), tab="recording")
        for recording in detail["recording_files"]:
            source = next(f for f in receipts["archive"]["files"] if f["name"] == recording["name"])
            identity = self.archive_record["copies"][source["id"]]
            self.assertEqual(recording["drive_id"], identity)
            self.assertIn("https://drive.google.com/file/d/" + identity + '/view"', tracks)
            self.assertNotIn(source["id"], tracks)
        self.assertEqual(len(detail["recording_files"]), 2)
        for secret in (original, self.work.OWNER, self.personal.OWNER, *media.READERS, "Clear Processing copy"):
            self.assertNotIn(secret, page)
        self.assertFalse(self.work.calls)
        self.assertEqual(self.queue.tasks(job), tasks)
        for stage, receipt in receipts.items():
            self.assertEqual(read_json(state / "results" / job / (stage + "-receipt.json")), receipt)

    def test_missing_historical_file_keeps_folder_link_without_substituting_a_document(self):
        from quill_workflow import review_library, review_server
        job, _, receipts = self.legacy_archive()
        old = receipts["publish"]["files"][0]["id"]
        self.archive_record["copies"].pop(old)
        self.archive_record["missing"].append(old)
        self.pin_map()
        detail = review_library.meeting_detail(self.queue.state, job, config=self.runner.config_path)
        self.assertEqual(detail["archive_copy"]["missing_files"], 1)
        self.assertFalse(detail["storage"]["document"]["file_ids"])
        server = rt.create_server(self.queue.state, cleanup_config=self.runner.config_path)
        self.addCleanup(server.server_close)
        page = review_server._reviews_page(server, selected=rt._selection(job))
        self.assertIn("Open Work folder", page)
        self.assertNotIn("Open notes in Drive", page)
        self.assertIn("Some original files were unavailable", page)

    def legacy_export_archive(self):
        job, original, receipts = self.legacy_archive()
        publish = receipts["publish"]
        old = publish["files"][0]["id"]
        self.archive_record["copies"].pop(old)
        publish["files"] = [{"id": "old_export_json", "mime_type": "application/json"},
                            {"id": "old_export_markdown", "mime_type": "text/markdown"}]
        self.archive_record["missing"] = [f["id"] for f in publish["files"]]
        self.archive_record["receipts_sha256"] = hashlib.sha256(json.dumps(receipts, sort_keys=True).encode()).hexdigest()
        self.archive_record["notes_copy"] = {"source": "home_native_doc", "target": "work_native_doc",
                                             "source_parent": publish["folder_id"],
                                             "target_parent": "folder_work_publish"}
        self.queue.db.execute("UPDATE tasks SET receipt=? WHERE stage='publish' AND job=?",
                              (json.dumps(publish), job))
        self.queue.db.commit()
        atomic_json(self.queue.state / "results" / job / "publish-receipt.json", publish)
        self.pin_map()
        return job, original, receipts

    def test_explicit_doc_copy_opens_from_legacy_notes_folder_without_rewriting_receipts(self):
        from quill_workflow import review_library, review_server
        job, original, receipts = self.legacy_export_archive()
        config, state = self.runner.config_path, self.queue.state
        before = self.queue.tasks(job)
        note = self.archive_record.pop("notes_copy")
        self.pin_map()
        original_item = review_library.meeting_detail(state, job, config=config)
        self.assertIsNone(original_item["archive_copy"]["document_id"])
        self.archive_record["notes_copy"] = note
        self.pin_map()
        item = review_library.meeting_detail(state, job, config=config)
        self.assertEqual(item["archive_copy"]["document_id"], note["target"])
        self.assertEqual(item["archive_copy"]["missing_files"], 2)
        self.assertEqual(item["storage"], original_item["storage"])
        self.assertEqual(item["storage_status"], original_item["storage_status"])
        self.assertEqual(item["notes_text"], original_item["notes_text"])
        self.assertEqual(item["recording_files"], original_item["recording_files"])
        server = rt.create_server(state, cleanup_config=config)
        self.addCleanup(server.server_close)
        page = review_server._reviews_page(server, selected=rt._selection(job))
        self.assertIn("https://docs.google.com/document/d/work_native_doc/edit", page)
        self.assertIn("Open Work folder", page)
        for source in (note["source"], original, *self.archive_record["missing"]):
            self.assertNotIn(source, page)
        self.assertEqual(self.queue.tasks(job), before)
        self.assertEqual(receipts["publish"], read_json(state / "results" / job / "publish-receipt.json"))
        self.assertFalse(self.work.calls)

    def test_untrusted_or_misplaced_doc_never_overrides_a_receipt(self):
        from quill_workflow import review_library
        job, original, receipts = self.legacy_export_archive()
        note = self.archive_record["notes_copy"]
        for change in ({"target": original}, {"source": "old_export_json"}, {"target": self.processing},
                       {"target": "work_meeting_123"}, {"target": "file_work_archive0"},
                       {"target": "https://example.test/wrong"}, {"source": "work_native_doc"},
                       {"target_parent": "folder_work_archive"}, {"target": None},
                       {"source_parent": receipts["archive"]["folder_id"], "target_parent": "folder_work_archive"}):
            with self.subTest(change=change):
                self.archive_record["notes_copy"] = dict(note, **change)
                self.pin_map()
                item = review_library.meeting_index(self.queue.state, config=self.runner.config_path)[job]
                self.assertNotIn("archive_copy", item)

    def test_newer_native_doc_cannot_be_substituted(self):
        from quill_workflow import review_library
        job, original, receipts = self.legacy_archive()
        self.archive_record["notes_copy"] = dict(source="home_alternate_doc", target="work_alternate_doc",
            source_parent=receipts["publish"]["folder_id"], target_parent="folder_work_publish")
        self.pin_map()
        item = review_library.meeting_detail(self.queue.state, job, config=self.runner.config_path)
        self.assertNotIn("archive_copy", item)
        self.assertEqual(item["meeting_folder_id"], original)

    def test_untrusted_archive_links_fail_closed_without_hiding_the_meeting(self):
        from quill_workflow import review_library
        job, original, _ = self.legacy_archive()
        state, config = self.queue.state, self.runner.config_path

        def rejected():
            item = review_library.meeting_index(state, config=config)[job]
            self.assertNotIn("archive_copy", item)
            self.assertEqual(item["company_id"], "acme")
        self.archive_path.chmod(0o644)
        rejected()
        self.archive_path.chmod(0o600)
        self.archive_path.write_bytes(self.archive_path.read_bytes() + b" ")
        rejected()
        for identity in (original, self.general, self.processing, 'bad"><script>', "https://other.test", 123):
            self.archive_record["copies"][original] = identity
            self.pin_map()
            rejected()
        self.archive_record["copies"][original] = "work_meeting_123"
        self.map["target_root"] = self.personal.ROOT
        self.pin_map()
        rejected()
        self.map["target_root"] = self.work.ROOT
        self.archive_record["receipts_sha256"] = "a" * 64
        self.pin_map()
        rejected()
        moved = self.archive_path.rename(self.root / "other.json")
        self.archive_path.symlink_to(moved)
        rejected()

    def test_invalid_overlay_holds_drive_and_keeps_notes(self):
        self.block["processing"]["drive_folder_id"] = self.sales
        job = self.enqueue()
        self.drain(job)
        self.check(job, notes="succeeded", route="held", archive="held", publish="held")
        self.assertFalse(self.work.calls + self.personal.calls)
        self.assertNotIn("prepare_media", self.states(job))

    def test_work_upload_requires_private_folder_and_per_file_permission(self):
        self.grants["work"] = [DRIVE_SCOPE]
        job = self.enqueue()
        self.drain(job)
        self.check(job, processing_media="held", processing_notes="held", notes="succeeded")
        self.assertFalse(self.uploads)
        self.grants["work"] = [FILE_SCOPE]
        self.work.items[self.processing]["permissions"].append(
            {"role": "reader", "type": "user", "emailAddress": "another@example.test"})
        self.work.items[self.processing]["shared"] = True
        for stage in ("processing_notes", "processing_media"):
            self.queue.release(job, stage, self.config)
        self.drain(job)
        self.check(job, processing_media="held", processing_notes="held")
        self.assertFalse(self.work.native_writes or self.uploads)

    def test_picker_and_confirmed_detail_use_the_frozen_connection_and_no_credentials(self):
        from quill_workflow import review_server, review_library
        job = self.stage()
        server = rt.create_server(self.queue.state)
        self.addCleanup(server.server_close)
        page = review_server._reviews_page(server, selected=rt._selection(job))
        self.assertIn("Work Drive", page)
        self.assertIn("Personal Drive", page)
        self.assertIn("Stop filing", page)
        self.assertIn("Open Work Processing copy", page)
        self.assertNotIn("Drive save not confirmed", page)
        self.assertNotIn("Keep local", page)
        for data in (self.work.OWNER, self.personal.OWNER, *media.READERS, "link_work",
                     "credentials_file", self.block["large_files"]["credentials_file"]):
            self.assertNotIn(data, page)
        self.choose(job, "sales")
        detail = review_library.meeting_detail(self.queue.state, job)
        self.assertEqual(detail["storage_status"], "saved_in_drive")
        self.assertEqual(detail["meeting_folder_id"], self.folder)
        self.assertEqual(detail["drive_choices"][0]["name"], "Work")
        self.assertEqual(detail["folder_id"], self.sales)
        after = review_server._reviews_page(server, selected=rt._selection(job))
        self.assertIn("Open Work meeting folder", after)
        self.assertNotIn("Processing copy", after)

    def test_pairing_checks_both_profiles_without_modifying_the_queue_or_original_bindings(self):
        from quill_workflow.drive_accounts import _snapshot, select_account
        from quill_workflow.drive_destinations import check_or_pair
        self.config.pop("drive_destinations")
        self.write()
        block = self.root / "pair.json"
        atomic_json(block, self.block)
        path = self.runner.config_path
        before = path.read_bytes()
        revision = _snapshot(path)[2]
        def verify(rev=None):
            with patch("quill_workflow.native_template.TOKENS", ("{{QUILL_TITLE}}",)):
                return check_or_pair(path, self.queue.state, plan_file=block, revision=rev)
        result = verify()
        self.assertFalse(result["saved"])
        self.assertEqual(result["verified"]["secondary"], {"label": "Work", "folders": 2})
        self.assertEqual(result["verified"]["primary"], {"label": "Personal", "folders": 1})
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(NeedsConfiguration):
            verify("f" * 64)
        self.assertEqual(path.read_bytes(), before)
        result = verify(revision)
        self.assertTrue(result["saved"])
        self.assertEqual(read_json(path), dict(self.config, drive_destinations=self.block))
        self.assertFalse(self.queue.tasks())
        self.assertFalse(self.work.writes or self.personal.writes or self.work.native_writes or self.personal.native_writes)
        with self.assertRaisesRegex(NeedsConfiguration, "Both Drives"):
            select_account(path, self.queue.state, "link_work", result["revision"],
                           expected_profile_id="profile_work", expected_email=self.work.OWNER)
        self.assertEqual(read_json(path), dict(self.config, drive_destinations=self.block))

    def test_unexpected_connection_edits_block_filing_without_breaking_local_notes(self):
        job = self.enqueue()
        self.block["secondary_account"]["profile_id"] = "changed"
        self.write()
        self.drain(job)
        self.check(job, notes="succeeded", route="held", processing_media="held", processing_notes="held")
        self.assertFalse(self.work.calls or self.personal.calls)
        self.assertFalse(self.queue.has_work())
        with self.assertRaises(NeedsConfiguration):
            self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)

    def test_partial_transfer_repair_does_not_unhold_an_approval_or_change_stage_settings(self):
        self.work.items[self.processing]["shared"] = True
        job = self.enqueue()
        self.drain(job)
        self.check(job, processing_media="held", processing_notes="held", route="held")
        before = {t["stage"]: t["settings"] for t in self.queue.tasks(job)}
        self.work.items[self.processing]["shared"] = False
        self.assertTrue(rt.meetings(self.queue, job)[0]["retryable"])
        selected = self.queue.retry_failed(job, retry_revision(self.queue.tasks(job)), self.config)
        self.assertEqual(set(selected), {"processing_media", "processing_notes"})
        self.drain(job)
        self.check(job, processing_media="succeeded", processing_notes="succeeded", route="held")
        self.assertEqual(before, {t["stage"]: t["settings"] for t in self.queue.tasks(job)})
        self.assertFalse(self.moves)

    def test_user_can_disable_either_output_for_future_meetings(self):
        self.config["archive"]["enabled"] = False
        self.write()
        job = self.enqueue()
        self.drain(job)
        self.assertNotIn("processing_media", self.states(job))
        self.check(job, archive="held", processing_notes="succeeded")
        self.choose(job, "acme")
        self.check(job, archive="held", publish="succeeded")
        self.assertFalse(self.uploads)
        self.assertEqual(len(self.moves), 1)

    def test_private_folder_duplicate_and_checksum_changes_are_rejected(self):
        job = self.stage()
        identity = self.uploads[0][1]
        self.work.items[identity]["media"]["md5Checksum"] = "f" * 32
        self.choose(job, "sales")
        self.check(job, archive="held", publish="held")
        self.assertFalse(self.moves)
        self.assertEqual(len(self.uploads), 2)

    def test_file_scope_and_private_template_stay_distinct_from_primary(self):
        for field, replacement in (
                ("large_files", self.config["archive"]["large_files"]),
                ("template_document_id", self.personal.TEMPLATE),
                ("secondary_account", dict(self.accounts["work"], email=self.personal.OWNER)),
                ("processing", None),
                ("secondary_label", "personal"),
                ("secondary_label", "user@example.test")):
            with self.subTest(field=field), self.assertRaises(NeedsConfiguration):
                project(dict(self.config, drive_destinations=dict(self.block, **{field: replacement})))
        backup = copy.deepcopy(self.config)
        self.block["enabled"] = False
        self.assertIs(new_job(self.config), self.config)
        self.assertEqual(live(self.config, project(backup)["archive"])["archive"],
                         project(backup)["archive"])
