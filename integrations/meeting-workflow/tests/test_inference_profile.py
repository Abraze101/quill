"""Run the actual queue and adapters with synthetic captures and stand-in CLIs."""
from contextlib import ExitStack
import copy
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import sys
import threading
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quill_workflow import private_review
from quill_workflow import codex_notes, codex_routing, inference, speaker_review
from quill_workflow.pipeline import ModelFailure, WorkflowError, atomic_json
import test_pipeline_routing as routing
import test_recording_safety as safety
import test_focused_speaker_review as voices


def command(stage, executable):
    name = "codex_notes.py" if stage == "notes" else "codex_routing.py"
    common = ["/usr/bin/python3", str(ROOT / "quill_workflow" / name), "--input", "{input}"]
    options = ["--output", "{output}", "--codex", executable, "--timeout", "30"]
    if stage == "notes":
        return common + options + ["--skill", "{skill}", "--context", "{context}"]
    return common + ["--companies", "{companies}"] + options


class InferenceTests(unittest.TestCase):
    def test_pins_custom_adapters_and_disabled_stages_are_untouched(self):
        base = command("notes", inference.DEFAULT_CLI)
        for options in ({"command": base + ["--model", "pinned"]},
                        {"command": base + ["--model=pinned"]}, {"command": base, "model": "pinned"},
                        {"command": base, "enabled": False}, {"command": command("notes", "/custom")},
                        {"command": [base[0], "/elsewhere/codex_notes.py", *base[2:]]}):
            settings = dict({"enabled": True}, **options)
            original = copy.deepcopy(settings)
            with patch.object(inference, "ENROLL_NEW_JOBS", True), patch("os.access", return_value=True):
                inference.freeze("notes", settings)
            self.assertEqual(settings, original)

    def test_bounded_provider_fallback_never_on_cancellation_validation_or_written_results(self):
        calls = []
        def provider(cli, model, timeout):
            calls.append((cli, model, timeout))
            if model == inference.MODEL:
                raise ModelFailure("provider unavailable")
            return "old"
        with patch.object(inference, "verified_cli", return_value=True):
            self.assertEqual(inference.preferred(provider, inference.DEFAULT_CLI, None, 100), "old")
            self.assertEqual([call[1] for call in calls], [inference.MODEL, inference.FALLBACK_MODEL])
            self.assertLessEqual(calls[0][2], 70)
            self.assertLessEqual(calls[1][2], 100)
            calls.clear()
            with self.assertRaises(WorkflowError):
                inference.preferred(provider, inference.DEFAULT_CLI, None, 100, cancelled=lambda: len(calls) > 0)
            self.assertEqual(len(calls), 1)
            with self.assertRaises(WorkflowError):
                inference.preferred(provider, inference.DEFAULT_CLI, None, 100, output=__file__)
            self.assertEqual(len(calls), 1)
            def rejected(*args):
                calls.append(args)
                raise WorkflowError("source changed")
            with self.assertRaisesRegex(WorkflowError, "source changed"):
                inference.preferred(rejected, inference.DEFAULT_CLI, None, 100)
            self.assertEqual(len(calls), 2)
        with patch.object(inference, "verified_cli", return_value=False):
            self.assertEqual(inference.preferred(provider, inference.DEFAULT_CLI, None, 100), "old")
        self.assertEqual(len(calls), 3)


class SyntheticQueueTests(unittest.TestCase):
    fixture = routing.PipelineRoutingTests
    tearDown = fixture.tearDown
    states = fixture.states
    approve = fixture.approve
    enqueue = fixture.enqueue

    def setUp(self):
        self.fixture.setUp(self)
        self.session_id = str(uuid.uuid4())
        atomic_json(self.session / "meta.json", {
            "started": "2026-01-01T10:00:00Z", "ended": "2026-01-01T10:01:00Z",
            "files": {"mic": "mic.caf", "system": "system.caf"}})
        safety.RecordingSafetyTests.journal(self)
        self.transcript = {"segments": [{"start_ms": 12000, "end_ms": 15000,
                                       "text": "Acme will send the agenda on Friday."}]}
        atomic_json(self.session / "transcript.json", self.transcript)
        self.config_path = self.root / "workflow.json"
        self.attempts = self.root / "calls"
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.primary, self.old = self.root / "astra", self.root / "original"
        stack.enter_context(patch.multiple(inference, ASTRA_CLI=str(self.primary),
                                         DEFAULT_CLI=str(self.old), ENROLL_NEW_JOBS=True))
        stack.enter_context(patch.object(inference, "verified_cli", return_value=True))
        self.selection = private_review.Selection(self.queue.state, self.config_path)
        for stage in ("notes", "route"):
            self.config[stage]["command"] = command(stage, str(self.old))
        atomic_json(self.config_path, self.config)
        self.program(self.primary)
        self.program(self.old)
        self.adapters = []

    def program(self, path, fail=False):
        notes = {key: [] for key in codex_notes.SECTIONS}
        action = {"text": "Send the agenda.", "evidence": [0], "owner": "Acme", "due": "Friday"}
        notes.update(schema_version=1, summary=[{"text": "Acme will send an agenda.", "evidence": [0]}],
                     meeting_title={"text": "Agenda planning", "participants": [], "evidence": [0]},
                     actions=[action, action] if path == self.primary else [action],
                     speaker_review={"schema_version": 1, "assignments": []}, follow_up_draft=None)
        path.write_text("#!" + sys.executable + "\nimport json,sys\nfrom pathlib import Path\n"
            "schema=json.loads(Path('schema.json').read_text())['properties']\n"
            "stage='notes' if 'actions' in schema else ('speaker' if 'speakers' in schema else 'route')\n"
            "model=sys.argv[sys.argv.index('--model')+1] if '--model' in sys.argv else 'default'\n"
            f"with Path({str(self.attempts)!r}).open('a') as f: print(stage,model,file=f)\n"
            "request=json.load(sys.stdin)\n"
            + ("sys.exit(17)\n" if fail else "")
            + f"result={{'notes':{notes!r}, 'route':{self.suggestion!r}, 'speaker':{voices.draft()!r}}}[stage]\n"
            "if stage=='notes' and request['transcript'].get('capture_quality'):\n"
            "    assert 'Missing speech cannot prove' in Path('instructions.txt').read_text()\n"
            "if stage=='notes' and 'statement_index' in schema['actions']['items']['properties']:\n"
            "    for action in result['actions']: action.update(statement_index=0,owner_basis='named')\n"
            "    result['follow_up_draft']={'subject':'PRIVATE_DRAFT','body':'Do not file','evidence':[0]}\n"
            "if stage=='speaker': assert set(request['required_speaker_ids'])=={'mic_speaker_1','system_speaker_1'}\n"
            "Path('answer.json').write_text(json.dumps(result))\n")
        path.chmod(0o700)

    def execute(self, argv, cwd, timeout):
        if argv[0] != "/usr/bin/python3":
            return self.fixture.execute(self, argv, cwd, timeout)
        self.adapters.append(argv)
        module = codex_notes if argv[1].endswith("codex_notes.py") else codex_routing
        if module.main(argv[2:]):
            raise WorkflowError("Adapter failed")

    def completed_notes(self):
        job = self.enqueue()
        self.queue.run_ready(self.runner)
        self.assertEqual(self.states(job)["notes"], "succeeded", self.queue.tasks(job))
        self.assertEqual(self.states(job)["route"], "held")
        return job

    def files(self):
        return {str(path.relative_to(self.queue.state)): hashlib.sha256(path.read_bytes()).hexdigest()
                for directory in ("recordings", "results")
                for path in (self.queue.state / directory).rglob("*") if path.is_file()}

    def test_actual_speaker_worker_takes_the_selected_model_and_bound_schema(self):
        data, context, output = (self.root / name for name in ("data", "context", "review"))
        atomic_json(data, voices.source())
        atomic_json(context, voices.context())
        speaker_review.run(data, output, str(self.primary), inference.MODEL, context_path=context, bound_voices=True)
        self.assertEqual(self.attempts.read_text().strip(), "speaker " + inference.MODEL)
        self.assertEqual(len(json.loads(output.read_text())["speakers"]), 2)

    def test_preexisting_task_retry_release_and_receipts_stay_on_original(self):
        with patch.object(inference, "ENROLL_NEW_JOBS", False):
            job = self.enqueue()
        frozen = self.queue.tasks(job)
        self.assertEqual(job, self.enqueue())
        self.assertEqual(frozen, self.queue.tasks(job))
        self.queue.run_ready(self.runner)
        self.approve(job)
        self.queue.run_ready(self.runner)
        self.assertTrue(all("--prefer-astra" not in argv for argv in self.adapters))
        self.assertTrue(all(inference.PROFILE_KEY not in t["settings"] for t in self.queue.tasks(job)))
        self.assertIsNone(self.selection.revision(job))
        self.assertEqual(self.attempts.read_text().splitlines(), ["notes default", "route default"])

    def test_primary_outage_uses_luna_once_and_does_not_duplicate_filing(self):
        self.program(self.primary, fail=True)
        job = self.completed_notes()
        self.assertEqual(self.attempts.read_text().splitlines(),
                         ["notes " + inference.MODEL, "notes " + inference.FALLBACK_MODEL, "route " + inference.MODEL, "route " + inference.FALLBACK_MODEL])
        self.assertEqual(len(private_review.meeting_detail(self.queue.state, job, private=True)["steps"]), 1)
        self.assertNotIn("PRIVATE_DRAFT", (self.queue.state / "results" / job / "notes/notes.json").read_text())
        self.approve(job)
        self.queue.run_ready(self.runner)
        self.assertEqual(set(self.states(job).values()), {"succeeded"})
        self.assertCountEqual(self.calls, ["archive", "publish"])
        self.assertEqual(len(self.adapters), 2)
        self.assertEqual(len(self.attempts.read_text().splitlines()), 4)
        saved = self.files()
        self.assertEqual(self.queue.run_ready(self.runner), 0)
        self.assertEqual(self.files(), saved)
        self.assertCountEqual(self.calls, ["archive", "publish"])

    def test_partial_capture_scopes_negative_claims_and_keeps_notice(self):
        self.transcript["capture_quality"] = {"status": "incomplete", "affected_sources": ["system"]}
        atomic_json(self.session / "transcript.json", self.transcript)
        job = self.completed_notes()
        detail = private_review.meeting_detail(self.queue.state, job, private=True)
        self.assertTrue(detail["coaching_source"]["incomplete"])
        self.assertEqual(len(detail["steps"]), 1)
        self.assertEqual(self.attempts.read_text().splitlines(), ["notes " + inference.MODEL, "route " + inference.MODEL])

    def test_both_workers_down_keep_the_normal_retry_and_manual_route(self):
        self.program(self.primary, fail=True)
        self.program(self.old, fail=True)
        job = self.enqueue()
        with contextlib.redirect_stderr(io.StringIO()):
            self.queue.run_ready(self.runner, now=10)
        task = next(t for t in self.queue.tasks(job) if t["stage"] == "notes")
        self.assertEqual((task["status"], task["attempts"], task["receipt"]), ("retry", 1, None))
        self.assertEqual(self.queue.run_ready(self.runner, now=task["next_attempt"] - 1), 0)
        self.assertIsNone(self.selection.revision(job))
        self.assertFalse(self.calls)
        self.program(self.old)
        previous = self.execute
        def outage(argv, cwd, timeout):
            if argv[1].endswith("codex_routing.py"):
                self.program(self.old, fail=True)
            return previous(argv, cwd, timeout)
        self.runner.execute = outage
        with contextlib.redirect_stderr(io.StringIO()):
            self.queue.run_ready(self.runner, now=task["next_attempt"] + 1)
        self.assertEqual(self.states(job)["notes"], "succeeded")
        self.assertIsNone(self.reviews.get(job)["suggestion"])
        self.assertEqual(self.states(job)["route"], "held")
        self.assertFalse(self.calls)
        self.approve(job)
        self.queue.run_ready(self.runner)
        self.assertCountEqual(self.calls, ["archive", "publish"])
        self.assertEqual(self.attempts.read_text().splitlines(),
                         ["notes " + inference.MODEL, "notes " + inference.FALLBACK_MODEL] * 2 + ["route " + inference.MODEL, "route " + inference.FALLBACK_MODEL])

    def test_rejects_late_review_after_speaker_change_and_disabled_notes(self):
        job = self.completed_notes()
        revision = self.selection.revision(job)
        original = private_review.meeting_detail
        def correct_during_review(*args, **kwargs):
            def changed(*a, **kw):
                data = original(*a, **kw)
                data["coaching_source"]["segments"][0]["speaker"] = "Corrected"
                return data
            private_review.meeting_detail = changed
            return {"private": "discarded"}
        with patch.object(private_review, "meeting_detail", original), \
                patch("quill_workflow.coaching.review", side_effect=correct_during_review):
            with self.assertRaises(KeyError):
                self.selection.coach(job, revision, lambda: False)
        self.config["notes"]["enabled"] = False
        atomic_json(self.config_path, self.config)
        self.assertIsNone(self.selection.revision(job))
        with patch("quill_workflow.coaching.review") as review, self.assertRaises(KeyError):
            self.selection.coach(job, revision, lambda: False)
        review.assert_not_called()

    def test_only_current_revision_and_approved_source_can_be_coached(self):
        job = self.completed_notes()
        detail = private_review.meeting_detail(self.queue.state, job, private=True)
        self.assertEqual(len(detail["steps"]), 1)
        revision = self.selection.revision(job, detail)
        before = (self.files(), self.queue.tasks(job))
        with patch("quill_workflow.coaching.review", return_value={"private": "private-marker"}) as review:
            with self.assertRaises(KeyError):
                self.selection.coach(job, "0" * 64, lambda: False)
            review.assert_not_called()
            self.assertEqual(self.selection.coach(job, revision, lambda: False), review.return_value)
            self.assertNotIn("private-marker", str(private_review.meeting_detail(self.queue.state, job, private=True)))
            self.assertEqual((self.files(), self.queue.tasks(job)), before)
            def removed(*args, **kwargs):
                safety.RecordingSafetyTests.journal(self, review_status="kept_local")
                return {"private": "late"}
            review.side_effect = removed
            with self.assertRaises(KeyError):
                self.selection.coach(job, revision, lambda: False)
            self.assertIsNone(self.selection.revision(job))
            with self.assertRaises(KeyError):
                self.selection.coach(job, revision, lambda: False)
            self.assertEqual(review.call_count, 2)

    def test_slow_private_review_never_blocks_queue_or_reaches_file_connectors(self):
        job = self.completed_notes()
        revision = self.selection.revision(job)
        waiting, finish = threading.Event(), threading.Event()
        responses = []
        def slow(*args, **kwargs):
            waiting.set()
            if finish.wait(15):
                return {"private": "NEVER_SEND_THIS"}
        with patch("quill_workflow.coaching.review", side_effect=slow):
            thread = threading.Thread(target=lambda: responses.append(
                self.selection.coach(job, revision, lambda: False)))
            thread.start()
            try:
                self.assertTrue(waiting.wait(3))
                self.approve(job)
                self.queue.run_ready(self.runner)
                self.assertCountEqual(self.calls, ["archive", "publish"])
                self.assertEqual(set(self.states(job).values()), {"succeeded"})
                other = self.session.with_name("new-capture")
                shutil.copytree(self.session, other)
                marker = other / "recording-safety.json"
                atomic_json(marker, dict(json.loads(marker.read_text()), session_id=str(uuid.uuid4())))
                second = self.queue.enqueue(other, self.config)
                self.assertNotEqual(job, second)
                self.queue.run_ready(self.runner)
                self.assertEqual(self.states(second)["notes"], "succeeded")
                self.assertEqual(self.states(second)["route"], "held")
                self.assertCountEqual(self.calls, ["archive", "publish"])
                self.assertTrue(thread.is_alive())
                saved = self.files()
            finally:
                finish.set()
                thread.join(timeout=4)
        self.assertEqual(responses, [{"private": "NEVER_SEND_THIS"}])
        self.assertEqual(self.files(), saved)
        self.assertEqual(self.attempts.read_text().splitlines(),
                         ["notes " + inference.MODEL, "route " + inference.MODEL] * 2)
        self.assertTrue(all("--prefer-astra" in argv for argv in self.adapters))
        for file in saved:
            self.assertNotIn(b"NEVER_SEND_THIS", (self.queue.state / file).read_bytes())
        self.assertNotIn("NEVER_SEND_THIS", str(self.queue.tasks()))

    def test_saved_profile_survives_an_adapter_relocation_without_trusting_an_old_command(self):
        job = self.completed_notes()
        original = private_review.meeting_detail(self.queue.state, job)
        self.assertNotIn("coaching_source", original)
        self.assertNotIn("steps", original)
        settings = json.loads(next(t["settings"] for t in self.queue.tasks(job) if t["stage"] == "notes"))
        self.assertTrue(inference.enrolled("notes", settings))
        old = copy.deepcopy(settings)
        old["command"][1] = "/previous/install/quill_workflow/codex_notes.py"
        self.assertTrue(inference.saved_profile(old))
        self.assertFalse(inference.enrolled("notes", old))
        self.assertFalse(inference.managed("notes", old))
        with patch.object(inference, "ENROLL_NEW_JOBS", False):
            current = copy.deepcopy(settings)
            inference.freeze("notes", current)
            self.assertNotIn(inference.PROFILE_KEY, current)
            inference.freeze("notes", current, previous=old)
            self.assertEqual(current[inference.PROFILE_KEY], inference.PROFILE)
        self.assertIsNotNone(self.selection.revision(job))
        self.assertEqual(private_review.meeting_detail(self.queue.state, job), original)

    def test_private_review_requires_the_same_approved_folder_and_metadata(self):
        job = self.completed_notes()
        revision = self.selection.revision(job)
        self.assertIsNotNone(revision)
        meta = self.session / "meta.json"
        payload = json.loads(meta.read_text())
        atomic_json(meta, dict(payload, changed=True))
        self.assertIsNone(self.selection.revision(job))
        with patch("quill_workflow.coaching.review") as review, self.assertRaises(KeyError):
            self.selection.coach(job, revision, lambda: False)
        review.assert_not_called()
        self.assertIsNotNone(private_review.meeting_detail(self.queue.state, job)["notes_text"])
