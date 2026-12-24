"""Two simulated Drives. No user data or real Trash calls."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

import test_drive_cleanup as paired
from test_focused_speaker_review import source
from quill_workflow import cloud_retention as retention, cloud_review as review, cloud_trash
from quill_workflow.cloud_drive import digest, require
from quill_workflow.drive_files import DriveReads, WorkFiles
from quill_workflow.drive_upload import UploadNeedsReview
from quill_workflow.pipeline import atomic_json, read_json
from quill_workflow.review_library import meeting_detail, meeting_index


class CloudTests(unittest.TestCase):
    fixture = paired.CleanupTests.fixture
    base = paired.CleanupTests
    tearDown = base.tearDown
    states, write, execute = base.states, base.write, base.execute
    auth, move, check, drain = base.auth, base.move, base.check, base.drain
    stage, receipt, choose = base.stage, base.receipt, base.choose
    transport, request, event = base.transport, base.request, base.event
    run_clear = base.run_clear

    def setUp(self):
        self.base.setUp(self)
        self.state = self.queue.state
        self.transcript = source()
        atomic_json(self.session / "transcript.json", self.transcript)
        self.config["cloud_retention"] = dict(policy=review.POLICY, since=1)
        self.write()
        self.path = self.runner.config_path
        self.disk = {}
        self.reads, self.reservations = [], []
        self.lost_reply = self.unavailable = False
        # macOS temporary directories may start with the /var symlink.
        # Exercise the canonical destination returned by Finder.
        self.trash_can = self.root.resolve() / "Trash"
        self.trash_can.mkdir()
        self.safety = dict(schema_version=1, session_id=str(uuid.uuid4()), owner="manual",
                           phase="finished", review_status="approved", reasons=[],
                           started_at="2026-08-15T00:00:00Z", check_in_at="2026-08-15T02:00:00Z",
                           stop_at="2026-08-15T02:05:00Z", warning_revision=1)
        atomic_json(self.session / "recording-safety.json", self.safety)
        atomic_json(self.session / ".meeting-files-v1.json",
                    dict(schema_version=1, shared_processing_lease=True))

        case = self

        class Private:
            def __init__(self, state, view, key, guard):
                self.key, self.guard = key, guard
                account = view["drive_account"]
                auth = case.auth(view["archive"]["large_files"]["credentials_file"])
                self.reader = (WorkFiles if key == "secondary" else DriveReads)(auth, account["email"], guard)

            def prepare(self, raw):
                self.guard()
                case.reservations.append(self.key)
                return dict(id=str(len(case.reservations)), sha256=digest(raw), size=len(raw))

            def write(self, job, ref, raw):
                self.guard()
                require(digest(raw) == ref["sha256"])
                case.disk.setdefault((self.key, job, ref["id"]), raw)
                if case.lost_reply:
                    case.lost_reply = False
                    raise ConnectionError("private contents")
                require(self.read(job, ref) == raw)

            def read(self, job, ref, *, interactive=False):
                self.guard()
                case.reads.append((self.key, job))
                if case.unavailable:
                    raise ConnectionError("secret never displayed")
                data = case.disk[(self.key, job, ref["id"])]
                require(digest(data) == ref["sha256"])
                return data

        for name in ("cloud_review.PrivateDrive", "cloud_retention.PrivateDrive"):
            fixture = patch("quill_workflow." + name, Private)
            fixture.start()
            self.addCleanup(fixture.stop)
        config = patch.object(review, "config_file", lambda path=None: path or self.path)
        config.start()
        self.addCleanup(config.stop)

    def enqueue(self):
        return self.queue.enqueue(self.session, self.config, handoff=True)

    def prepare(self, company="sales"):
        self.job = self.stage()
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.choose(self.job, company)
        self.check(self.job, archive="succeeded", publish="succeeded")
        self.result = self.state / "results" / self.job
        self.tasks = [dict(t) for t in self.queue.tasks(self.job)]
        self.receipts = {f.name: f.read_bytes() for f in self.result.glob("*-receipt.json")}
        self.assertEqual(len(self.receipts), 6)

    def trash(self, wrapper):
        return wrapper.rename(self.trash_can / wrapper.name)

    def finish(self, trash=None):
        retention.run_one(self.state, self.path, self.job, trash=trash or self.trash)
        return review.record(self.state, self.job)

    def assert_saved(self):
        self.assertEqual(self.tasks, [dict(t) for t in self.queue.tasks(self.job)])
        self.assertEqual(self.receipts, {f.name: f.read_bytes() for f in self.result.glob("*-receipt.json")})
        self.assertFalse(self.session.exists())
        self.assertFalse((self.state / "recordings" / self.job).exists())
        self.assertFalse((self.result / "notes").exists())
        self.assertEqual(len(list(self.trash_can.iterdir())), 1)
        recovery = next(self.trash_can.iterdir())
        self.assertEqual({p.name for p in recovery.iterdir()}, {"Original", "Processing", "Review"})
        self.assertEqual((recovery / "Original/mic.caf").read_bytes(), b"synthetic fixture")
        self.assertEqual(read_json(recovery / "Review/notes/source-transcript.json"), self.transcript)
        for file in self.result.rglob("*.json"):
            for text in (b"The agenda was agreed.", b"Jamie, can you send", b"session_uri"):
                self.assertNotIn(text, file.read_bytes())
        self.assertIsNone(retention.next_job(self.queue, self.config))

    def test_shared_work_only_private_review_data_and_one_recovery_copy(self):
        self.prepare()
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assert_saved()
        self.assertEqual(self.reservations, ["secondary"])
        self.assertEqual(self.finish(), ticket)
        self.assertEqual(len(self.disk), 1)
        self.assertEqual(self.trashed, set())

    def test_personal_keeps_processing_copy(self):
        self.prepare("general")
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assert_saved()
        self.assertEqual(self.reservations, ["primary"])
        self.assertEqual(self.trashed, set())

    def test_open_on_demand_and_private_speaker_edits_survive_without_local_content(self):
        from quill_workflow.speaker_corrections import SpeakerCorrections
        from quill_workflow.review_library import meeting_library
        self.prepare()
        self.finish()
        self.reads.clear()
        for method in (meeting_index, meeting_library):
            item = method(self.state)[self.job]
            self.assertTrue(item["cloud_only"])
            self.assertIsNone(item["local_folder"])
            self.assertNotIn("agenda", str(item))
        self.assertEqual(self.reads, [])
        detail = meeting_detail(self.state, self.job)
        self.assertEqual(detail["storage_status"], "saved_in_drive")
        self.assertIn("Jamie, can you", detail["transcript_text"])
        self.assertNotIn("coaching_source", detail)
        self.assertEqual(self.reads, [("secondary", self.job)])
        store = SpeakerCorrections(self.state, self.path)
        old = store.options(self.job)
        updated = store.decision("speaker_save", self.job, old["revision"], "system_speaker_1", "Jamie Taylor")
        self.assertNotEqual(updated["revision"], old["revision"])
        with self.assertRaises(ValueError):
            store.decision("speaker_clear", self.job, old["revision"], "system_speaker_1")
        after = meeting_detail(self.state, self.job)
        self.assertIn("Jamie Taylor", after["transcript_text"])
        self.assertTrue(after["speaker_corrections_cloud"])
        self.assertFalse((self.result / "speakers").exists())
        self.assert_saved()

    def test_offline_and_replaced_private_data_show_no_content(self):
        self.prepare()
        self.finish()
        for missing in (True, False):
            self.unavailable = missing
            if not missing:
                self.disk[next(iter(self.disk))] = b"untrusted"
            result = meeting_detail(self.state, self.job)
            self.assertTrue(result["cloud_error"])
            self.assertNotIn("secret", str(result))
            self.assertIsNone(result["notes_text"])
            self.assertIsNone(result["transcript_text"])
            self.assertEqual(result["meeting_folder_id"], self.folder)
        self.assert_saved()

    def test_personal_separate_confirmation_can_verify_both_trees_after_mac_cleanup(self):
        self.prepare("general")
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud")
        pick = retention.drive_cleanup.selection(self.state, self.job)
        self.assertEqual(pick.phase, "ready")
        self.assertEqual(self.trashed, set())
        self.run_clear(pick)
        self.assertEqual(self.mutations, ["doc", "detach", "folder"])
        self.assertIn(self.folder, self.trashed)
        self.assertEqual(retention.drive_cleanup.selection(self.state, self.job).phase, "finished")
        self.assertEqual(meeting_detail(self.state, self.job)["storage_status"], "saved_in_drive")
        self.assert_saved()

    def test_explicit_sharing_preview_stays_bound_to_filed_notes(self):
        from contextlib import closing
        from quill_workflow.sharing import SharingReviews
        self.prepare("general")
        with closing(SharingReviews(self.state, self.path)) as store:
            before = store.snapshot(self.job)
            self.assertIn("The agenda was agreed.", before["preview"])
            self.assertNotIn("Jamie, can you", str(before))
            store.put(dict(store._new(self.job, before), status="available"))
            self.assertNotIn("preview", store.get(self.job))
            self.assertNotIn("The agenda was agreed.", str(store.get(self.job)))
            self.finish()
            self.assertEqual(store.snapshot(self.job), before)
            self.assertEqual(store.card(self.job)["preview"], before["preview"])
            self.reads.clear()
            store.summaries(set(), set())
            store.options()
            self.assertEqual(self.reads, [])
            self.assertNotIn("approval", store.get(self.job))
        self.assert_saved()

    def retry_held_filing(self):
        self.job = self.stage()
        audience = self.work.items[self.sales]["permissions"]
        audience[-1]["role"] = "writer"
        self.choose(self.job, "sales")
        self.check(self.job, archive="held", publish="held")
        audience[-1]["role"] = "reader"
        before = {r["stage"]: r["settings"] for r in self.queue.tasks(self.job)}
        for stage in ("archive", "publish"):
            self.queue.release(self.job, stage, self.config)
        self.drain(self.job)
        self.check(self.job, archive="succeeded", publish="succeeded")
        self.assertEqual(before, {r["stage"]: r["settings"] for r in self.queue.tasks(self.job)})

    def test_release_retains_initial_cleanup_enrollment(self):
        self.small_gap()
        self.retry_held_filing()
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.moves), 1)

    def test_release_does_not_enroll_an_unenrolled_recording(self):
        policy = self.config.pop("cloud_retention")
        self.write()
        self.retry_held_filing()
        self.config["cloud_retention"] = policy
        self.write()
        self.assertFalse(review.enrolled(self.state, self.job))
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertIsNone(self.finish())
        self.assertTrue(self.session.is_dir())

    def lost_enrollment(self):
        # Simulate a retry by the earlier worker before it wrote its receipt.
        self.small_gap()
        self.job = self.stage()
        self.reviews.approve(self.job, "sales", self.reviews.get(self.job)["revision"])
        self.queue.release(self.job, "route", self.config)
        self.queue.run_ready(self.runner, stages=("route",))
        self.check(self.job, route="succeeded", archive="pending")
        before = next(t["settings"] for t in self.queue.tasks(self.job) if t["stage"] == "archive")
        saved = json.loads(before)
        self.assertEqual(saved.pop("cloud_retention"), review.POLICY)
        since = saved.pop("cloud_since")
        with self.queue.db:
            self.queue.db.execute("UPDATE tasks SET settings=? WHERE stage='archive' AND job=?",
                                  (json.dumps(saved, sort_keys=True), self.job))
        self.drain(self.job)
        self.check(self.job, archive="succeeded", publish="succeeded")
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertFalse(review.enrolled(self.state, self.job))
        self.assertIsNone(self.finish())
        with self.assertRaises(UploadNeedsReview):
            review.binding(self.state, self.job)
        signature, _, _ = review.filing_binding(self.state, self.job)
        return dict(job=self.job, version=1, phase="checking", step="local", issue=None, binding=signature,
                    recovered_enrollment=dict(since=since, settings_sha256=digest(before.encode())))

    def test_one_bound_recovery_keeps_all_completed_receipts_and_opens_from_drive(self):
        proof = self.lost_enrollment()
        self.result = self.state / "results" / self.job
        self.tasks = [dict(t) for t in self.queue.tasks(self.job)]
        self.receipts = {f.name: f.read_bytes() for f in self.result.glob("*-receipt.json")}
        review.save(self.state, proof)
        self.assertTrue(review.enrolled(self.state, self.job))
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assert_saved()
        self.assertTrue(meeting_detail(self.state, self.job, config=self.path)["cloud_only"])
        self.assertEqual(ticket, self.finish())

    def test_recovery_does_not_accept_a_changed_binding_settings_or_cutoff(self):
        proof = self.lost_enrollment()
        enrollment = proof["recovered_enrollment"]
        for invalid in (dict(proof, binding="different"), dict(proof, recovered_enrollment={}),
                        dict(proof, recovered_enrollment=dict(enrollment, since=2)),
                        dict(proof, recovered_enrollment=dict(enrollment, settings_sha256="a" * 64))):
            review.save(self.state, invalid)
            with self.assertRaises(UploadNeedsReview):
                review.binding(self.state, self.job)
            self.assertIsNone(retention.next_job(self.queue, self.config))
            self.assertEqual(self.finish(), invalid)
        review.save(self.state, proof)
        self.config["cloud_retention"]["since"] += 1
        self.write()
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(self.finish(), proof)
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))

    def test_only_new_paired_completed_and_approved_jobs(self):
        self.config.pop("cloud_retention")
        self.write()
        self.prepare()
        self.config["cloud_retention"] = dict(policy=review.POLICY, since=1)
        self.write()
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertIsNone(self.finish())
        self.assertTrue(self.session.is_dir())
        self.assertEqual(self.reservations, [])

    def test_even_a_new_hook_does_not_enroll_a_historical_recording(self):
        self.config["cloud_retention"]["since"] = 1900000000
        self.write()
        self.prepare()
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertIsNone(self.finish())
        self.assertTrue(self.session.exists())

    def test_edited_spool_or_unexpected_attachment_holds_entire_meeting(self):
        self.prepare()
        added = self.session / "personal attachment.txt"
        added.write_text("leave me")
        ticket = self.finish()
        self.assertTrue(ticket["issue"])
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(added.read_text(), "leave me")
        self.assertEqual(self.reservations, [])
        added.unlink()
        media = self.state / "recordings" / self.job / "mic.caf"
        media.write_bytes(b"changed")
        retention.retry(self.state, self.job, retention.status(self.state, self.job)[2], self.config)
        self.assertTrue(self.finish()["issue"])
        self.assertTrue(media.exists())
        self.assertTrue(self.session.exists())
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_changed_remote_document_never_moves_local_files(self):
        self.prepare()
        with patch.object(retention.MeetingTree, "_document", side_effect=UploadNeedsReview(
                "Google document content differs from the filed notes")):
            self.assertEqual(self.finish()["issue"], "content")
        self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")
        self.assertTrue(self.session.is_dir())
        self.assertEqual(self.tasks, [dict(t) for t in self.queue.tasks(self.job)])
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_lost_reply_reuses_reserved_id_and_rechecks_approval(self):
        self.prepare()
        self.lost_reply = True
        self.assertEqual(self.finish()["issue"], "offline")
        state, label, revision = retention.status(self.state, self.job)
        self.assertEqual(state, "needs_attention")
        self.assertIn("Mac copy kept", label)
        self.assertNotIn("private contents", label)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertTrue(self.session.is_dir())
        retention.retry(self.state, self.job, revision, self.config)
        with self.assertRaises(UploadNeedsReview):
            retention.retry(self.state, self.job, revision, self.config)
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assertEqual(self.reservations, ["secondary"])
        self.assertEqual(len(self.disk), 1)
        self.assert_saved()

    def test_trash_error_restores_all_sources_before_retry(self):
        self.prepare()
        def denied(wrapper):
            raise OSError("Mac Trash unavailable")
        self.assertEqual(self.finish(denied)["issue"], "trash")
        self.assertEqual((self.session / "mic.caf").read_bytes(), b"synthetic fixture")
        self.assertEqual(meeting_detail(self.state, self.job)["storage_status"], "saved_in_drive")
        self.assertTrue((self.result / "notes/notes.json").exists())
        retention.retry(self.state, self.job, retention.status(self.state, self.job)[2], self.config)
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assert_saved()

    def test_lost_trash_reply_is_not_replayed_or_requeued_after_restore(self):
        self.prepare()
        def lost(wrapper):
            self.trash(wrapper)
            raise TimeoutError("synthetic")
        ticket = self.finish(lost)
        self.assertTrue(ticket["check_trash"])
        self.assert_saved()
        (next(self.trash_can.iterdir()) / "Original").rename(self.session)
        self.assertEqual(self.enqueue(), self.job)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(self.finish(), ticket)
        self.assertTrue(self.session.exists())
        self.assertEqual(self.tasks, [dict(t) for t in self.queue.tasks(self.job)])

    def test_review_server_reads_once_on_selection_including_offline_help(self):
        import workflow
        from quill_workflow.review_server import create_server, _reviews_page, _selection
        from quill_workflow.speaker_corrections import SpeakerCorrections
        self.prepare("general")
        self.finish()
        server = create_server(self.state,
            action_summaries=lambda: workflow.review_action_summaries(self.path, self.state),
            deletion_options=lambda job: workflow.deletion_options(self.path, self.state, job),
            on_delete=lambda *args: None,
            cancellation_options=lambda job: workflow.cancellation_options(self.path, self.state, job),
            on_cancel_processing=lambda *args: None,
            sharing_options=lambda job: workflow.sharing_options(self.path, self.state, job),
            on_sharing=lambda *args: None, speaker_options=SpeakerCorrections(self.state, self.path).options,
            on_speaker=lambda *args: None, cleanup_config=self.path)
        self.addCleanup(server.server_close)
        self.reads.clear()
        page = _reviews_page(server)
        self.assertNotIn("Jamie, can you", page)
        self.assertEqual(self.reads, [])
        for tab, visible in (("notes", "The agenda was agreed."), ("speakers", "saved privately in Drive"),
                             ("transcript", "Jamie, can you"), ("recording", "Mac Trash"),
                             ("sharing", "The agenda was agreed."), ("notes", "Drive unavailable")):
            self.reads.clear()
            self.unavailable = visible == "Drive unavailable"
            page = _reviews_page(server, selected=_selection(self.job), tab=tab)
            self.assertIn(visible, page)
            self.assertEqual(self.reads, [("primary", self.job)])
            self.assertIn("Open filed meeting" if self.unavailable else "Open Personal meeting folder", page)
            self.assertEqual(page.count('folders/' + self.receipt(self.job, "archive")["meeting_folder_id"] + '"'), 1)
            self.assertNotIn("secret never displayed", page)
            if self.unavailable:
                self.assertNotIn("Clear Processing copy", page)
                self.assertNotIn("The agenda was agreed.", page)
                self.assertIn("Check your connection", page)
            else:
                self.assertIn("Clear Processing copy", page)
        self.assertFalse(self.mutations)

    def test_corrected_names_refresh_privately_and_coaching_is_explicit(self):
        from quill_workflow import codex_notes, speaker_notes, private_review
        from quill_workflow.speaker_corrections import SpeakerCorrections
        from quill_workflow.sharing_source import sharing_snapshot
        self.prepare("general")
        self.finish()
        self.config["notes"] = dict(enabled=True, command=[
            "/usr/bin/python3", "/fake/codex_notes.py", "--input", "{input}", "--output", "{output}",
            "--skill", "{skill}", "--context", "{context}", "--codex", "/synthetic/codex"])
        self.write()
        before = sharing_snapshot(self.state, self.path, self.job)
        store = SpeakerCorrections(self.state, self.path)
        item = store.options(self.job)
        store.decision("speaker_save", self.job, item["revision"], "system_speaker_1", "Jamie Taylor")
        temp = []

        def generate(input_path, output, **kwargs):
            temp.append(input_path)
            self.assertEqual(read_json(input_path), self.transcript)
            notes = {key: [] for key in codex_notes.SECTIONS}
            notes.update(schema_version=1, actions=[], follow_up_draft=None,
                         summary=[{"text": "Jamie Taylor will send the agenda.", "evidence": [2]}],
                         meeting_title={"text": "Agenda planning", "evidence": [1, 2], "participants": []},
                         _speaker_identity=read_json(kwargs["identity_path"]))
            atomic_json(output, notes)

        with patch.object(codex_notes, "run", side_effect=generate):
            for _ in range(2):
                speaker_notes.refresh(self.state, self.job, self.path)
        self.assertEqual(len(temp), 1)
        self.assertFalse(temp[0].exists())
        self.assertFalse((self.result / "speakers/notes.json").exists())
        self.assertIn("Jamie Taylor will send", meeting_detail(self.state, self.job)["notes_text"])
        self.assertEqual(sharing_snapshot(self.state, self.path, self.job), before)
        with patch("quill_workflow.inference.saved_profile", return_value=True), \
                patch("quill_workflow.inference.managed", return_value=True), \
                patch.object(private_review.coaching, "review", return_value={"private": "Only the user sees this"}) as coach:
            selected = private_review.Selection(self.state, self.path)
            revision = selected.revision(self.job)
            self.assertIsNotNone(revision)
            coach.assert_not_called()
            files = dict(self.disk)
            result = selected.coach(self.job, revision, lambda: False)
            self.assertEqual(result["private"], "Only the user sees this")
            self.assertEqual(coach.call_count, 1)
            self.assertIn("Jamie Taylor", str(coach.call_args.args[0]))
            self.assertEqual(self.disk, files)
            self.assertEqual(sharing_snapshot(self.state, self.path, self.job), before)
            self.assertNotIn("Only the user sees this", str(meeting_detail(self.state, self.job)))
        self.assert_saved()

    def test_busy_meeting_retries_without_moving_or_holding_another_job(self):
        from quill_workflow.local_deletion import ProcessingBusy, job_lock
        self.prepare()
        with job_lock(self.state, self.job, shared=True):
            with self.assertRaises(ProcessingBusy):
                self.finish()
        self.assertTrue(self.session.exists())
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assert_saved()

    def test_slow_verification_keeps_polling_drive_and_local_stages(self):
        from threading import Event, get_ident
        import workflow
        self.prepare()
        started, uploads, notes = Event(), Event(), Event()
        worker = get_ident()
        original = retention.run_one
        verify = retention._verify_final
        ready = self.queue.run_ready
        has_work = type(self.queue).has_work
        progress = []

        def wait_inside_verifier(*args):
            started.set()
            progress.append((get_ident() != worker, uploads.wait(5), notes.wait(5)))
            verify(*args)

        def polling(*args, **kwargs):
            if started.is_set():
                uploads.set()
            return ready(*args, **kwargs)

        def pending(queue, *args, **kwargs):
            if started.is_set() and kwargs.get("stages") == ("notes", "route"):
                notes.set()
            return has_work(queue, *args, **kwargs)

        with patch.object(retention, "run_one", side_effect=lambda s, p, j: original(s, p, j, trash=self.trash)), \
                patch.object(retention, "_verify_final", side_effect=wait_inside_verifier), \
                patch.object(self.queue, "run_ready", side_effect=polling), \
                patch.object(type(self.queue), "has_work", new=pending):
            workflow.process_work(self.queue, self.path, None, False)
        self.assertEqual(progress, [(True, True, True)])
        self.assert_saved()

    def test_verifier_scan_failure_does_not_stop_normal_work(self):
        import workflow
        self.prepare()
        with patch.object(retention, "next_job", side_effect=OSError("unavailable")), \
                patch.object(self.queue, "run_ready", wraps=self.queue.run_ready) as normal:
            workflow.process_work(self.queue, self.path, None, True)
            self.assertTrue(normal.called)
        self.assertTrue(self.session.is_dir())
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        self.assertFalse(self.reads)

    def test_damaged_pointer_never_triggers_a_second_upload_or_removal(self):
        self.prepare()
        self.finish()
        path = review.path_for(self.state, self.job)
        saved = read_json(path)
        self.reads.clear()
        for change in ({"phase": "other"}, {"summary": None}, {"binding": 42}, {"ref": "other"}):
            atomic_json(path, dict(saved, **change))
            self.assertIsNone(retention.next_job(self.queue, self.config))
            self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")
            self.assertNotIn(self.job, meeting_index(self.state))
            self.assertIsNone(meeting_detail(self.state, self.job))
        self.assertEqual(self.reads, [])
        atomic_json(path, saved)
        self.assert_saved()

    def test_only_verification_can_be_retried_after_a_cloud_failure(self):
        import workflow
        from quill_workflow.queue_status import compact_status
        from quill_workflow.review_server import create_server, _reviews_page, _selection
        self.prepare()
        self.lost_reply = True
        self.finish()
        server = create_server(self.state,
            action_summaries=lambda: workflow.review_action_summaries(self.path, self.state),
            processing_options=lambda job: workflow.processing_meetings(self.path, self.state, job),
            on_retry=lambda *a: None)
        self.addCleanup(server.server_close)
        item = workflow.processing_meetings(self.path, self.state, self.job)[0]
        self.assertTrue(item["retryable"])
        self.assertEqual(item["stage"], "cloud")
        self.assertIn("Mac copy kept", str(compact_status(self.queue)))
        page = _reviews_page(server, selected=_selection(self.job))
        self.assertIn("Retry cloud check", page)
        self.assertNotIn("Retry this meeting", page)
        with patch.object(workflow, "start_worker") as start:
            self.assertEqual(workflow.retry_meeting(self.job, item["revision"], self.path, self.state), ["cloud"])
            start.assert_called_once()
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assert_saved()

    def test_two_phase_capture_automatic_worker_and_no_repeat(self):
        import workflow
        (self.session / "transcript.json").unlink()
        self.job = self.queue.enqueue(self.session, self.config, recording_ready=True)
        self.drain(self.job)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        atomic_json(self.session / "transcript.json", self.transcript)
        self.assertEqual(self.enqueue(), self.job)
        self.drain(self.job)
        self.choose(self.job, "general")
        self.check(self.job, archive="succeeded", publish="succeeded")
        self.result = self.state / "results" / self.job
        self.tasks = [dict(t) for t in self.queue.tasks(self.job)]
        self.receipts = {f.name: f.read_bytes() for f in self.result.glob("*-receipt.json")}
        original = retention.run_one
        with patch.object(retention, "run_one", side_effect=lambda s, p, j: original(s, p, j, trash=self.trash)) as finalize:
            workflow.process_work(self.queue, self.path, None, True)
            workflow.process_work(self.queue, self.path, None, True)
            self.assertEqual(finalize.call_count, 1)
        self.assert_saved()
        self.assertIn("Jamie, can you", meeting_detail(self.state, self.job)["transcript_text"])

    def test_incomplete_audio_keeps_original_after_both_stages_succeed(self):
        self.transcript["capture_quality"] = {"status": "incomplete", "affected_sources": ["system"]}
        atomic_json(self.session / "transcript.json", self.transcript)
        self.prepare()
        self.assertEqual(self.finish()["issue"], "partial")
        self.assertIsNone(retention.status(self.state, self.job)[2])
        self.assertTrue(self.session.exists())
        self.assertFalse(self.disk)
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_keep_recovery_copy_only_resolves_the_reviewed_audio_warning(self):
        from quill_workflow.capture_quality import NOTICE
        from quill_workflow.queue_status import compact_status
        self.transcript["capture_quality"] = {"status": "incomplete", "affected_sources": ["system"]}
        atomic_json(self.session / "transcript.json", self.transcript)
        self.prepare()
        original = self.finish()
        self.assertEqual(original["issue"], "partial")
        self.assertEqual(compact_status(self.queue)["processing"]["state"], "needs_attention")
        uploads = list(self.uploads)
        preview = retention.keep_recovery_copy(self.state, self.path, self.job)
        self.assertFalse(preview["kept"])
        self.assertEqual(original, review.record(self.state, self.job))
        with self.assertRaises(UploadNeedsReview):
            retention.keep_recovery_copy(self.state, self.path, self.job, "stale")
        saved = retention.keep_recovery_copy(self.state, self.path, self.job, preview["revision"])
        self.assertTrue(saved["kept"])
        self.assertEqual(self.finish(), dict(original, keep_recovery=preview["revision"]))
        self.assertEqual(retention.status(self.state, self.job)[0], "idle")
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(compact_status(self.queue)["processing"]["state"], "idle")
        self.assertIn(NOTICE, meeting_detail(self.state, self.job)["transcript_text"])
        self.assertTrue(self.session.exists())
        self.assertEqual(self.uploads, uploads)
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))
        self.assertEqual(self.tasks, self.queue.tasks(self.job))
        self.assertEqual(self.receipts, {p.name: p.read_bytes() for p in self.result.glob("*-receipt.json")})
        with self.assertRaises(UploadNeedsReview):
            retention.retry(self.state, self.job, preview["revision"], self.config)
        with self.assertRaises(UploadNeedsReview):
            retention.keep_recovery_copy(self.state, self.path, self.job, preview["revision"])
        review.save(self.state, dict(original, keep_recovery="invalid"))
        self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")
        review.save(self.state, dict(original, keep_recovery=preview["revision"], issue="media"))
        self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")

    def test_keep_recovery_copy_requires_original_receipts(self):
        self.transcript["capture_quality"] = {"status": "incomplete", "affected_sources": ["mic"]}
        atomic_json(self.session / "transcript.json", self.transcript)
        self.prepare()
        before = self.finish()
        version = retention.keep_recovery_copy(self.state, self.path, self.job)["revision"]
        (self.result / "publish-receipt.json").unlink()
        with self.assertRaises(UploadNeedsReview):
            retention.keep_recovery_copy(self.state, self.path, self.job, version)
        self.assertEqual(before, review.record(self.state, self.job))
        self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")
        self.assertTrue(self.session.is_dir())

    def test_access_and_checksum_must_still_match_at_the_end(self):
        self.prepare()
        viewer = self.work.items[self.sales]["permissions"][-1]
        viewer.update(role="writer")
        self.assertTrue(self.finish()["issue"])
        self.assertTrue(self.session.exists())
        viewer.update(role="reader")
        self.work.items[self.uploads[0][1]]["media"]["md5Checksum"] = "f" * 32
        retention.retry(self.state, self.job, retention.status(self.state, self.job)[2], self.config)
        self.assertEqual(self.finish()["issue"], "media")
        self.assertTrue(self.session.exists())
        self.assertEqual(self.reservations, ["secondary"])
        self.assertEqual(len(self.uploads), 2)

    def small_gap(self, frames=1462):
        self.transcript["capture_quality"] = {"status": "incomplete", "affected_sources": ["system"]}
        atomic_json(self.session / "transcript.json", self.transcript)
        track = dict(sample_rate=48000, duration_seconds=60, capture_start_offset_seconds=0,
                     captured_frames=60 * 48000, silence_frames=0, coverage_complete=True,
                     interruptions=[], errors=[])
        gap = dict(reason="capture_gap", silence_inserted=True, start_seconds=13, end_seconds=13 + frames / 48000)
        system = dict(track, received_audio=True, coverage_complete=False, silence_frames=frames,
                      captured_frames=track["captured_frames"] - frames, interruptions=[gap],
                      interruption_count=1, error_count=0)
        meta = self.session / "meta.json"
        data = dict(read_json(meta), mic_capture=track, system_capture=system)
        atomic_json(meta, data)
        return data

    def test_missing_warning_for_recorded_gap_cannot_be_treated_as_clean(self):
        self.small_gap()
        del self.transcript["capture_quality"]
        atomic_json(self.session / "transcript.json", self.transcript)
        self.prepare()
        ticket = self.finish()
        self.assertEqual(ticket["issue"], "capture")
        status, message, revision = retention.status(self.state, self.job)
        self.assertEqual(status, "needs_attention")
        self.assertIn("missing a recording warning", message)
        self.assertIsNone(revision)
        with self.assertRaises(UploadNeedsReview):
            retention.retry(self.state, self.job, retention._revision(ticket), self.config)
        with self.assertRaises(UploadNeedsReview):
            retention.verify_audio_cleanup(self.state, self.path, self.job)
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(self.receipts, {f.name: f.read_bytes() for f in self.result.glob("*-receipt.json")})

    def test_brief_gap_does_not_allow_cleanup_after_a_track_failed(self):
        from quill_workflow.capture_quality import brief_system_gap
        self.transcript["transcription_failed_sources"] = ["system"]
        data = self.small_gap()
        self.assertFalse(brief_system_gap(self.transcript, data))
        self.prepare()
        ticket = self.finish()
        self.assertEqual(ticket["issue"], "transcription")
        state, detail, retry = retention.status(self.state, self.job)
        self.assertEqual(state, "idle")
        self.assertIn("partial transcript", detail)
        self.assertIsNone(retry)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        with self.assertRaises(UploadNeedsReview):
            retention.verify_audio_cleanup(self.state, self.path, self.job)
        with self.assertRaises(UploadNeedsReview):
            retention.retry(self.state, self.job, retention._revision(ticket), self.config)
        self.assertTrue(self.session.exists())
        self.assertFalse(self.reads or self.reservations or list(self.trash_can.iterdir()))

    def test_brief_gap_still_verifies_and_keeps_notice_without_prompt(self):
        from quill_workflow.capture_quality import NOTICE
        self.small_gap()
        self.prepare()
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assertFalse(ticket["check_trash"])
        self.assertNotIn("reviewed_gap", ticket)
        self.assert_saved()
        self.assertIn(NOTICE, meeting_detail(self.state, self.job, config=self.path)["transcript_text"])
        self.assertEqual(self.finish(), ticket)

    def test_brief_gap_does_not_override_cloud_readback(self):
        self.small_gap(2256)
        self.prepare()
        with patch.object(retention.MeetingTree, "_document", side_effect=UploadNeedsReview(
                "Google document content differs from the filed notes")):
            self.assertEqual(self.finish()["issue"], "content")
        self.assertTrue(self.session.is_dir())
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_lost_copy_with_brief_gap_only_cleans_up_once_after_verified_filing(self):
        self.small_gap()
        self.job = self.fixture.lost_processing_copy(self)
        self.choose(self.job, "sales")
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or self.moves or list(self.trash_can.iterdir()))
        self.fixture.retry_copy(self, self.job)
        self.check(self.job, processing_notes="succeeded", archive="succeeded", publish="succeeded")
        self.assertEqual(self.receipt(self.job, "publish")["files"][0]["id"], self.copy_id)
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assertEqual(self.finish(), ticket)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(len(list(self.trash_can.iterdir())), 1)
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.work.native_writes), 2)
        self.assertEqual(self.reservations, ["secondary"])

    def mic_gap(self, frames=65672, *, both=False):
        data = self.small_gap(1303)
        mic = data["mic_capture"]
        gap = dict(reason="audio_device_changed", silence_inserted=True,
                   start_seconds=2, end_seconds=2 + frames / mic["sample_rate"])
        if not both:
            data["system_capture"] = dict(mic, received_audio=True, interruption_count=0, error_count=0)
        mic.update(captured_frames=mic["captured_frames"] - frames, silence_frames=frames,
                   coverage_complete=False, interruptions=[gap])
        self.transcript["capture_quality"]["affected_sources"] = ["mic", "system"] if both else ["mic"]
        atomic_json(self.session / "transcript.json", self.transcript)
        atomic_json(self.session / "meta.json", data)
        return data

    def assert_warning_only(self):
        from types import SimpleNamespace
        import workflow
        from quill_workflow.capture_quality import NOTICE
        from quill_workflow.queue_status import compact_status
        from quill_workflow.review_server import _review_entries
        uploads, moves = self.uploads[:], self.moves[:]
        ticket = self.finish()
        self.assertEqual(retention.status(self.state, self.job)[0], "idle")
        self.assertNotIn("keep_recovery", ticket)
        self.assertNotIn("reviewed_gap", ticket)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(self.finish(), ticket)
        self.assertEqual(workflow.processing_meetings(self.path, self.state, self.job), [])
        processing = compact_status(self.queue)["processing"]
        self.assertEqual(processing["state"], "idle")
        self.assertIsNone(processing["alert_revision"])
        self.assertEqual(processing["retryable_jobs"], 0)
        options = workflow.review_action_summaries(self.path, self.state)
        server = SimpleNamespace(review_state=self.state, review_path="/test/", cloud_config=self.path)
        row, = [r for r in _review_entries(server, options=options) if r["job"] == self.job]
        self.assertFalse(row.get("attention"), row.get("status"))
        detail = meeting_detail(self.state, self.job, config=self.path)
        for key in ("notes_text", "transcript_text"):
            self.assertEqual(detail[key].count(NOTICE), 1)
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or self.reservations or list(self.trash_can.iterdir()))
        self.assertEqual((self.uploads, self.moves), (uploads, moves))
        self.assertEqual(self.tasks, self.queue.tasks(self.job))
        self.assertEqual(self.receipts, {p.name: p.read_bytes() for p in self.result.glob("*-receipt.json")})
        with self.assertRaises(UploadNeedsReview):
            retention.retry(self.state, self.job, retention._revision(ticket), self.config)
        return ticket

    def test_filed_mic_device_change_plus_separate_system_gap(self):
        self.mic_gap(both=True)
        self.prepare()
        ticket = self.assert_warning_only()
        review.save(self.state, dict(ticket, binding="stale"))
        self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")

    def test_filed_mic_gap_on_personal_drive(self):
        self.mic_gap()
        self.prepare("general")
        self.assert_warning_only()

    def test_automatic_notice_does_not_authorize_trash_or_prevent_later_review(self):
        self.mic_gap()
        self.prepare()
        ticket = self.assert_warning_only()
        before = retention.verify_audio_cleanup(self.state, self.path, self.job)
        self.assertFalse(before["scheduled"])
        self.assertEqual(self.finish(), ticket)
        self.assertTrue(self.session.is_dir())
        retention.verify_audio_cleanup(self.state, self.path, self.job, before["revision"])
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assert_saved()

    def test_automatic_notice_and_manual_keep_are_distinct(self):
        self.mic_gap()
        self.prepare()
        ticket = self.assert_warning_only()
        version = retention.keep_recovery_copy(self.state, self.path, self.job)["revision"]
        self.assertEqual(self.finish(), ticket)
        retention.keep_recovery_copy(self.state, self.path, self.job, version)
        saved = self.finish()
        self.assertNotIn("gap_notice", saved)
        self.assertIn("keep_recovery", saved)
        self.assertEqual(retention.status(self.state, self.job)[0], "idle")
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))

    def test_gap_notice_cannot_suppress_another_error(self):
        self.mic_gap()
        self.prepare()
        ticket = self.assert_warning_only()
        for changes in (dict(gap_notice="stale"), dict(issue="media"), dict(step="filing"),
                        dict(phase="uploading"), dict(keep_recovery=ticket["gap_notice"])):
            with self.subTest(changes=changes):
                review.save(self.state, dict(ticket, **changes))
                self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")

    def test_unfiled_mic_gap_keeps_folder_choice(self):
        from quill_workflow.queue_status import compact_status
        self.mic_gap()
        self.job = self.stage()
        self.assertIsNone(self.finish())
        self.assertEqual(compact_status(self.queue)["processing"]["state"], "waiting_for_company")

    def test_small_gap_cannot_mask_a_missing_filing_receipt(self):
        self.mic_gap()
        self.prepare()
        (self.result / "publish-receipt.json").unlink()
        self.finish()
        self.assertEqual(retention.status(self.state, self.job)[0], "needs_attention")
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))

    def test_major_mic_gap_still_requires_attention(self):
        from quill_workflow.queue_status import compact_status
        self.mic_gap(6 * 48000)
        self.prepare()
        self.assertEqual(self.finish()["issue"], "partial")
        self.assertEqual(compact_status(self.queue)["processing"]["state"], "needs_attention")
        self.assertIsNotNone(retention.keep_recovery_copy(self.state, self.path, self.job)["revision"])
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))

    def test_system_gap_above_trash_limit_keeps_local_without_alert(self):
        self.small_gap(2401)
        self.prepare()
        self.assert_warning_only()

    def padded_gaps(self, lengths=(1250, 1550, 1650, 1450, 1600)):
        data = self.small_gap()
        track = data["system_capture"]
        gaps = [dict(track["interruptions"][0], start_seconds=i, end_seconds=i + frames / 48000)
                for i, frames in enumerate(lengths, start=1)]
        track.update(interruptions=gaps, interruption_count=len(gaps), silence_frames=sum(lengths),
                     captured_frames=60 * 48000 - sum(lengths))
        atomic_json(self.session / "meta.json", data)
        return data

    def test_repeated_padded_gaps_verify_once_with_warning_on_personal_drive(self):
        from quill_workflow.capture_quality import NOTICE
        self.padded_gaps()
        self.prepare("general")
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assertFalse(ticket["check_trash"])
        self.assertNotIn("reviewed_gap", ticket)
        self.assert_saved()
        self.assertIn(NOTICE, meeting_detail(self.state, self.job, config=self.path)["transcript_text"])
        self.assertEqual(self.finish(), ticket)
        self.assertEqual(self.reservations, ["primary"])
        self.assertFalse(self.trashed)

    def test_repeated_padded_gaps_do_not_relax_cloud_checks(self):
        self.padded_gaps()
        self.prepare()
        self.work.items[self.uploads[0][1]]["media"]["md5Checksum"] = "f" * 32
        self.assertEqual(self.finish()["issue"], "media")
        self.assertTrue(self.session.exists())
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_combined_gap_budget_in_frames(self):
        from quill_workflow.capture_quality import brief_system_gap
        for lengths, allowed in (((2400,) * 5, True), ((2000,) * 6, True),
                                 ((2400, 2401), False), ((2400,) * 5 + (1,), False),
                                 ((100,) * 48, True), ((100,) * 49, False)):
            with self.subTest(lengths=lengths):
                data = self.padded_gaps(lengths)
                self.assertEqual(brief_system_gap(self.transcript, data), allowed)

    def test_multiple_gaps_over_budget_keep_local_without_upload(self):
        self.padded_gaps((2000,) * 5 + (2001,))
        self.prepare()
        self.assert_warning_only()

    def test_every_interruption_needs_complete_matching_evidence(self):
        from quill_workflow.capture_quality import brief_system_gap
        data = self.padded_gaps((1200, 1200))
        system = data["system_capture"]
        a, b = system["interruptions"]
        for change in (
                dict(interruptions=[a, dict(b, reason="device_change")]),
                dict(interruptions=[a, dict(b, silence_inserted=False)]),
                dict(interruptions=[a, dict(b, end_seconds=2.02501)]),
                dict(interruptions=[a, dict(b, start_seconds=True)]),
                dict(interruptions=[a, dict(b, start_seconds=1.025, end_seconds=1.050)]),
                dict(interruptions=[a, dict(b, start_seconds=1.02, end_seconds=1.045)]),
                dict(interruptions=[a, a]), dict(interruptions=[b, a]),
                dict(interruptions=[a, None]), dict(interruption_count=3),
                dict(interruption_count=True), dict(error="capture failed"),
                dict(captured_frames=system["captured_frames"] + 1, silence_frames=2399)):
            with self.subTest(change=change):
                self.assertFalse(brief_system_gap(self.transcript, dict(data, system_capture=dict(system, **change))))
        no_coverage = dict(system, capture_start_offset_seconds=58)
        self.assertFalse(brief_system_gap(self.transcript, dict(data, system_capture=no_coverage)))
        invalid_mic = dict(data["mic_capture"], interruptions=[a], interruption_count=1)
        self.assertFalse(brief_system_gap(self.transcript, dict(data, mic_capture=invalid_mic)))
        self.assertFalse(brief_system_gap(dict(self.transcript, transcription_failed_sources=["mic"]), data))

    def test_brief_gap_needs_consistent_frame_counts_and_uninterrupted_microphone(self):
        from quill_workflow.capture_quality import brief_system_gap
        import copy
        for frames in (1462, 2256, 2400):
            data = self.small_gap(frames)
            self.assertTrue(brief_system_gap(self.transcript, data))
        system = data["system_capture"]
        track, gap = "system_capture", system["interruptions"][0]
        for name, changes in (
                ("mic_capture", dict(errors=["failed"])), ("mic_capture", dict(coverage_complete=False)),
                ("mic_capture", dict(capture_start_offset_seconds=14)),
                ("mic_capture", dict(silence_frames=1)), ("mic_capture", dict(interruptions=[gap])),
                (track, dict(received_audio=False)), (track, dict(interruptions=[gap, gap])),
                (track, dict(errors=["failed"])), (track, dict(error_count=1)), (track, dict(interruption_count=2)),
                (track, dict(interruptions=[dict(gap, end_seconds=float("nan"))])),
                (track, dict(interruptions=[dict(gap, end_seconds=13.051)])),
                (track, dict(interruptions=[dict(gap, silence_inserted=False)])),
                (track, dict(interruptions=[dict(gap, reason="device_change")])),
                (track, dict(sample_rate=0)), (track, dict(captured_frames=True)),
                (track, dict(duration_seconds=60.1)), (track, dict(silence_frames=None))):
            with self.subTest(track=name, changes=changes):
                changed = copy.deepcopy(data)
                changed[name].update(changes)
                self.assertFalse(brief_system_gap(self.transcript, changed))
        for sources in (["mic"], ["mic", "system"], ["system", "system"]):
            self.transcript["capture_quality"]["affected_sources"] = sources
            self.assertFalse(brief_system_gap(self.transcript, data))

    def prepare_gap(self):
        self.transcript["capture_quality"] = {"status": "incomplete", "affected_sources": ["system"]}
        atomic_json(self.session / "transcript.json", self.transcript)
        self.prepare()
        before = self.finish()
        self.assertEqual(before["issue"], "partial")
        preview = retention.verify_audio_cleanup(self.state, self.path, self.job)
        self.assertFalse(preview["scheduled"])
        self.assertIsNone(retention.next_job(self.queue, self.config))
        self.assertEqual(before, review.record(self.state, self.job))
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))
        return preview["revision"]

    def test_audio_gap_approval_is_explicit_and_keeps_notice_after_cloud_verification(self):
        from quill_workflow.capture_quality import NOTICE
        import workflow
        from contextlib import redirect_stdout
        from io import StringIO
        version = self.prepare_gap()
        keep = retention.keep_recovery_copy(self.state, self.path, self.job)
        self.assertNotEqual(keep["revision"], version)
        with self.assertRaises(UploadNeedsReview):
            retention.verify_audio_cleanup(self.state, self.path, self.job, keep["revision"])
        with self.assertRaises(UploadNeedsReview):
            retention.keep_recovery_copy(self.state, self.path, self.job, version)
        cmd = ["--config", str(self.path), "--state", str(self.state), "verify-audio-cleanup", self.job]
        with patch.object(workflow, "start_worker") as start, redirect_stdout(StringIO()) as output:
            self.assertEqual(workflow.main(cmd), 0)
            self.assertEqual(json.loads(output.getvalue()), {"scheduled": False, "revision": version})
            start.assert_not_called()
            self.assertEqual(workflow.main(cmd + ["--trash-revision", version]), 0)
            start.assert_called_once()
        self.assertTrue(self.session.is_dir())
        with self.assertRaises(UploadNeedsReview):
            retention.verify_audio_cleanup(self.state, self.path, self.job, version)
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        ticket = self.finish()
        self.assertEqual(ticket["phase"], "cloud", ticket)
        self.assertFalse(ticket["check_trash"])
        self.assertEqual(ticket["reviewed_gap"], version)
        self.assert_saved()
        self.assertIn(NOTICE, meeting_detail(self.state, self.job, config=self.path)["transcript_text"])
        self.assertEqual(self.finish(), ticket)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.reservations), 1)

    def test_audio_gap_approval_does_not_override_permissions_or_readback(self):
        version = self.prepare_gap()
        retention.verify_audio_cleanup(self.state, self.path, self.job, version)
        viewer = self.work.items[self.sales]["permissions"][-1]
        viewer.update(role="writer")
        self.assertTrue(self.finish()["issue"])
        self.assertTrue(self.session.is_dir())
        self.assertFalse(list(self.trash_can.iterdir()))
        viewer.update(role="reader")
        self.unavailable = True
        retention.retry(self.state, self.job, retention.status(self.state, self.job)[2], self.config)
        self.assertTrue(self.finish()["issue"])
        self.assertTrue(self.session.is_dir())
        self.assertFalse(list(self.trash_can.iterdir()))
        self.unavailable = False
        retention.retry(self.state, self.job, retention.status(self.state, self.job)[2], self.config)
        self.assertEqual(self.finish()["phase"], "cloud")
        self.assert_saved()
        self.assertEqual(len(self.reservations), 1)

    def test_audio_gap_changed_review_copy_stops_before_cloud_write(self):
        version = self.prepare_gap()
        retention.verify_audio_cleanup(self.state, self.path, self.job, version)
        (self.session / "transcript.md").write_text("An edit after approval")
        self.assertTrue(self.finish()["issue"])
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.disk or list(self.trash_can.iterdir()))

    def test_audio_gap_changed_preview_and_failed_media_check_keep_the_original(self):
        version = self.prepare_gap()
        (self.session / "transcript.md").write_text("Updated readable transcript")
        with self.assertRaises(UploadNeedsReview):
            retention.verify_audio_cleanup(self.state, self.path, self.job, version)
        self.assertIsNone(retention.next_job(self.queue, self.config))
        updated = retention.verify_audio_cleanup(self.state, self.path, self.job)
        self.assertNotEqual(updated["revision"], version)
        retention.verify_audio_cleanup(self.state, self.path, self.job, updated["revision"])
        self.work.items[self.uploads[0][1]]["media"]["md5Checksum"] = "f" * 32
        self.assertEqual(self.finish()["issue"], "media")
        self.assertTrue(self.session.is_dir())
        self.assertFalse(list(self.trash_can.iterdir()))
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_read_channel_lost_reopens_only_for_verification(self):
        self.prepare()
        real = retention._verify_final
        calls = []

        def verify(*args):
            calls.append(True)
            if len(calls) == 1:
                raise retention.DriveOperationError("Could not read Google Doc")
            return real(*args)

        with patch.object(retention, "_verify_final", side_effect=verify):
            self.assertEqual(self.finish()["phase"], "cloud")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(self.reservations, ["secondary"])
        self.assert_saved()

    def test_lost_doc_reply_and_interrupted_verification_preserve_links_viewers_and_cleanup(self):
        self.small_gap()
        self.job = self.fixture.lost_processing_copy(self)
        media = self.receipt(self.job, "processing_media")
        self.choose(self.job, "sales")
        self.assertFalse(self.moves)
        self.fixture.retry_copy(self, self.job)
        self.assertEqual(set(self.states(self.job).values()), {"succeeded"})
        self.assertEqual(self.receipt(self.job, "processing_media"), media)
        self.assertEqual(self.moves, [(self.folder, self.sales)])
        self.assertEqual(self.receipt(self.job, "publish")["meeting_folder_id"], self.folder)
        self.result = self.state / "results" / self.job
        self.tasks = [dict(t) for t in self.queue.tasks(self.job)]
        self.receipts = {f.name: f.read_bytes() for f in self.result.glob("*-receipt.json")}
        self.assertEqual(len(self.receipts), 6)
        self.assertEqual(retention.next_job(self.queue, self.config), self.job)
        verify = retention._verify_final
        with patch.object(retention, "_verify_final") as attempt:
            def interrupted(*args):
                if attempt.call_count == 1:
                    raise retention.DriveOperationError("lost read")
                return verify(*args)
            attempt.side_effect = interrupted
            self.assertEqual(self.finish()["phase"], "cloud")
            self.assertEqual(attempt.call_count, 2)
        self.assert_saved()
        self.assertEqual([tool for tool, _ in self.work.native_writes], ["copy_file", "batch_update_document"])
        self.assertEqual(self.work.native_writes[-1][1]["document_id"], self.copy_id)
        for identity in [self.folder, self.copy_id, *(file for _, file in self.uploads)]:
            self.assertEqual(self.work.items[identity]["permissions"], self.work.items[self.sales]["permissions"])
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(self.personal.calls)
        self.assertEqual(self.reservations, ["secondary"])
        self.assertEqual(meeting_detail(self.state, self.job)["meeting_folder_id"], self.folder)

    def test_exhausted_doc_read_does_not_multiply_verification_attempts(self):
        self.prepare()
        error = retention.DriveOperationError("temporary document read")
        error.doc_reader_reopened = True
        error.drive_reason = "offline"
        with patch.object(retention, "_verify_final", side_effect=error) as verify:
            self.assertEqual(self.finish()["issue"], "offline")
            verify.assert_called_once()
        self.assertTrue(self.session.is_dir())
        self.assertFalse(list(self.trash_can.iterdir()))
        self.assertEqual(len(self.uploads), 2)
        self.assertEqual(len(self.work.native_writes), 2)

    def test_change_to_original_during_verification_aborts_before_trash(self):
        self.prepare()
        real = retention._verify_final

        def change(*args):
            real(*args)
            atomic_json(self.session / "recording-safety.json", dict(self.safety, review_status="kept_local"))

        with patch.object(retention, "_verify_final", side_effect=change):
            self.assertTrue(self.finish()["issue"])
        self.assertTrue(self.session.exists())
        self.assertTrue((self.result / "notes/notes.json").exists())
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_crash_mid_move_restores_without_replaying_the_operation(self):
        self.prepare()
        rename = cloud_trash._rename

        def interrupt(path, target, identity):
            rename(path, target, identity)
            if target.name == "Processing":
                raise KeyboardInterrupt

        with patch.object(cloud_trash, "_rename", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.finish()
        self.assertEqual(review.record(self.state, self.job)["phase"], "moving")
        self.assertFalse(self.session.exists())
        self.assertEqual(self.finish()["issue"], "local")
        self.assertTrue((self.session / "mic.caf").exists())
        self.assertTrue((self.state / "recordings" / self.job / "mic.caf").exists())
        self.assertFalse(list(self.trash_can.iterdir()))
        self.assertEqual(self.reservations, ["secondary"])

    def test_mac_copy_kept_if_an_extra_file_appears_after_google_verification(self):
        self.prepare()
        real = retention._verify_final

        def change(*args):
            real(*args)
            (self.session / "attach.txt").write_text("leave this here")

        with patch.object(retention, "_verify_final", side_effect=change):
            self.assertEqual(self.finish()["issue"], "extra")
        self.assertEqual((self.session / "attach.txt").read_text(), "leave this here")
        self.assertFalse(list(self.trash_can.iterdir()))

    def test_renamed_original_and_automatic_suggestions_do_not_leave_a_local_preview(self):
        from contextlib import closing
        from quill_workflow.local_naming import name_session
        from quill_workflow.sharing import SharingReviews
        self.config.update(local_naming=dict(enabled=True), sharing=dict(
            automatic_calendar_suggestions=True, automatic_calendar_suggestions_since=1))
        self.write()
        self.prepare("general")
        name_session(self.queue, self.job, display_title="Meeting with the supplier", meeting_date="2026-08-15")
        from quill_workflow.local_naming import session_path
        moved = session_path(self.queue, self.job)
        self.assertNotEqual(moved, self.session)
        self.assertTrue(moved.exists())
        with closing(SharingReviews(self.state, self.path)) as store:
            request = store.request_automatic(self.job, 1)
            self.assertTrue(request)
            self.assertNotIn("preview", store.get(self.job))
            self.assertIsNone(retention.next_job(self.queue, self.config))
            self.assertIsNone(self.finish())
            self.assertTrue(moved.exists())
            with store.locked(self.job):
                row = store.get(self.job)
                row["automatic_suggestion"]["state"] = "failed"
                row["suggestion_status"] = "needs_attention"
                store.put(row)
            self.assertEqual(retention.next_job(self.queue, self.config), self.job)
            self.assertEqual(self.finish()["phase"], "cloud")
            self.assertFalse(moved.exists())
            self.assertNotIn("The agenda was agreed.", str(store.get(self.job)))
            self.assertIn("The agenda was agreed.", store.card(self.job)["preview"])
            self.assertEqual(meeting_index(self.state)[self.job]["title"], "Meeting with the supplier")
            self.reads.clear()
            with store.db:
                store.db.execute("DELETE FROM sharing_reviews WHERE job=?", (self.job,))
            self.assertIsNone(store.request_automatic(self.job, 1))
            self.assertEqual(self.reads, [])
        self.assert_saved()

    def test_disabling_new_cleanup_still_opens_verified_cloud_meetings(self):
        self.prepare()
        saved = self.config.pop("cloud_retention")
        self.write()
        self.assertIsNone(self.finish())
        self.assertTrue(self.session.is_dir())
        self.config["cloud_retention"] = saved
        self.write()
        self.assertEqual(self.finish()["phase"], "cloud")
        del self.config["cloud_retention"]
        self.write()
        self.assertIn("The agenda was agreed.", meeting_detail(self.state, self.job)["notes_text"])
        self.assert_saved()

    def test_no_symlink_or_hardlink_is_collected(self):
        self.prepare()
        extra = self.root / "outside"
        extra.write_text("outside")
        link = self.session / "transcribe.log"
        link.symlink_to(extra)
        self.assertTrue(self.finish()["issue"])
        link.unlink()
        import os
        os.link(extra, link)
        retention.retry(self.state, self.job, retention.status(self.state, self.job)[2], self.config)
        self.assertTrue(self.finish()["issue"])
        self.assertEqual(extra.read_text(), "outside")
        self.assertTrue(self.session.exists())
        self.assertFalse(self.disk)

    def test_archive_format_refuses_foreign_or_unexpected_content(self):
        import zlib
        self.prepare()
        ticket = self.finish()
        raw = next(iter(self.disk.values()))
        self.assertEqual(len(review.unpack(self.job, raw)["results/notes/source-transcript.json"]),
                         len((next(self.trash_can.iterdir()) / "Review/notes/source-transcript.json").read_bytes()))
        with self.assertRaises(UploadNeedsReview):
            review.unpack("1" * 24, raw)
        with self.assertRaises(UploadNeedsReview):
            review.unpack(self.job, raw + raw)
        files = json.loads(zlib.decompress(raw))
        files["files"]["../../outside"] = "eA=="
        with self.assertRaises(UploadNeedsReview):
            review.unpack(self.job, zlib.compress(json.dumps(files).encode()))
        self.assertIn("Quill meeting ", ticket["recovery_name"])
        self.assertTrue((self.trash_can / ticket["recovery_name"]).is_dir())


class PrivateDriveTests(unittest.TestCase):
    def test_owner_and_parent_rechecked_on_both_sides_of_download(self):
        from quill_workflow import cloud_drive as api
        from unittest.mock import Mock
        import test_resumable_drive as media
        from quill_workflow.google_drive_auth import DRIVE_SCOPE
        job = "b" * 24
        raw = b"synthetic review data"
        cred = Mock()
        cred.preflight.return_value = dict(email=media.OWNER, scopes=[DRIVE_SCOPE])
        account = dict(meetings_root_id="root_123456789", email=media.OWNER, profile_id="owner")
        view = dict(drive_account=account, archive=dict(large_files=dict(credentials_file="/synthetic")))
        with patch.object(api, "GoogleDriveAuth", return_value=cred):
            store = api.PrivateDrive(Path("/synthetic"), view, "primary", lambda: None)
        ref = {"id": media.FILE_ID, "parent": media.PARENT, "sha256": digest(raw), "size": len(raw)}
        items = {
            store.root: media.private(store.root, api.FOLDER_MIME),
            media.PARENT: dict(media.private(media.PARENT, api.FOLDER_MIME), name=api.FOLDER,
                               parents=[store.root], appProperties={"quillReviewStore": store.bucket}),
            media.FILE_ID: dict(media.private(media.FILE_ID, api.MIME), **store._metadata(job, ref), size=str(len(raw)))
        }
        store.reader.metadata_group = Mock(return_value=items)
        store._call = Mock(return_value=Mock(body=raw))
        self.assertEqual(store.read(job, ref), raw)
        self.assertEqual(store.reader.metadata_group.call_count, 2)
        for item in items.values():
            item["shared"] = True
            with self.assertRaises(UploadNeedsReview):
                store.read(job, ref)
            item["shared"] = False
        store._call.assert_called_once()
        def revoke(*args, **kwargs):
            items[media.PARENT].update(parents=["unexpected_parent"])
            return Mock(body=raw)
        store._call.side_effect = revoke
        with self.assertRaises(UploadNeedsReview):
            store.read(job, ref)
