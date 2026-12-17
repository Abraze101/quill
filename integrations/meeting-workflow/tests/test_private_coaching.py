"""Tests use fictional turns, a private loopback server and a synthetic executable."""
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quill_workflow import coaching, inference
from quill_workflow.pipeline import WorkflowError


def source():
    return {"incomplete": False, "segments": [
        {"start_ms": 0, "end_ms": 9000, "speaker": "Corrected Name", "source": "system",
         "text": "We lose two hours each morning to paperwork. Our budget is tight and does not cover this price."},
        {"start_ms": 11000, "end_ms": 14000, "speaker": "Avery", "source": "mic",
         "text": "What would work for your team?"},
        {"start_ms": 13500, "end_ms": 16000, "speaker": None, "source": "system",
         "text": "Please send a breakdown."}]}


def answer():
    output = {key: [] for key in coaching.SECTIONS}
    output["discovery"] = [{"suggestion": "Which parts of the paperwork take the longest?",
                            "sources": [{"segment_index": 0, "quote": "two hours each morning"}]}]
    output["follow_up"] = [{"suggestion": "Would a breakdown help with the budget discussion?",
                            "sources": [{"segment_index": 0, "quote": "Our budget is tight"},
                                        {"segment_index": 2, "quote": "Please send a breakdown."}]}]
    return output


class CoachingTests(unittest.TestCase):
    def test_only_turn_text_and_opaque_voice_numbers_leave_the_mac(self):
        data = source()
        data.update(drive_account="private@example.test", folder_name="sensitive",
                    metadata={"recording_path": "/Users/someone/secret.caf"})
        data["segments"][0]["text"] += " Email me at guest@example.test. File is /Users/abc/no.caf"
        data["segments"][1].update(email="owner@example.test", path="secret.caf")
        payload = coaching.prompt(data).decode()
        for token in ("@", "secret", "sensitive", "/Users", "Corrected Name", "Avery", ".caf", "start_ms"):
            self.assertNotIn(token, payload)
        self.assertIsNone(json.loads(payload)["segments"][-1]["voice"])
        self.assertIn("Please send a breakdown", payload)

    def test_time_and_speaker_always_come_from_source(self):
        result = coaching.grounded(answer(), source())
        refs = result["sections"]["follow_up"][0]["sources"]
        self.assertEqual([(i["speaker"], i["start_ms"]) for i in refs], [("Corrected Name", 0), (None, 13500)])
        self.assertEqual(len(result["timing"]), 3)
        partial = dict(source(), incomplete=True)
        self.assertEqual(coaching.grounded(answer(), partial)["timing"], [])
        self.assertTrue(coaching.grounded(answer(), partial)["incomplete"])
        without_end = source()
        for row in without_end["segments"]:
            del row["end_ms"]
        self.assertEqual(coaching.timing(without_end), [])

    def test_discard_ungrounded_or_unsupported_advice(self):
        for change in ({"quote": "An invented quote"}, {"segment_index": 99}, {"segment_index": True},
                       {"speaker": "Invented"}, {"start_ms": 123}):
            value = answer()
            value["follow_up"][0]["sources"][1].update(change)
            self.assertFalse(coaching.grounded(value, source())["sections"]["follow_up"])
        for wording in ("They felt nervous.", "Their tone changed.", "They intended to buy.", "I will send a quote on Friday.",
                        "They sounded annoyed.", "They were trying to leave.", "Email sales@example.test"):
            value = answer()
            value["discovery"][0]["suggestion"] = wording
            self.assertFalse(coaching.grounded(value, source())["sections"]["discovery"])
        malformed = dict(answer(), crm="anything")
        with self.assertRaises(WorkflowError):
            coaching.grounded(malformed, source())

    def test_no_repeated_advice_or_untrusted_output_fields(self):
        value = answer()
        value["objections"] = copy.deepcopy(value["discovery"])
        self.assertEqual(coaching.grounded(value, source())["sections"]["objections"], [])
        value["discovery"][0]["send"] = True
        with self.assertRaises(WorkflowError):
            coaching.grounded(value, source())

    def test_restricted_invocation_and_temporary_cleanup_on_success_failure_and_cancellation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cli, record = root / "cli", root / "check"
            def program(body):
                cli.write_text("#!" + sys.executable + "\nimport os,sys,json,time\nfrom pathlib import Path\n"
                    "assert '--ephemeral' in sys.argv and '--ignore-user-config' in sys.argv\n"
                    "assert sys.argv[sys.argv.index('--model')+1]=='gpt-6.3-astra'\n"
                    "assert sys.argv[sys.argv.index('--sandbox')+1]=='read-only'\n"
                    "assert 'OPENAI_API_KEY' not in os.environ\n"
                    "assert 'segments' in json.load(sys.stdin)\n"
                    f"Path({str(record)!r}).write_text(os.getcwd())\n" + body)
                cli.chmod(0o700)
            with patch.object(inference, "verified_cli", return_value=True), \
                    patch.object(inference, "ASTRA_CLI", str(cli)), patch.dict(os.environ, OPENAI_API_KEY="fake"):
                program("Path('answer.json').write_text(" + repr(json.dumps(answer())) + ")")
                result = coaching.review(source(), cancelled=lambda: False)
                self.assertTrue(result["sections"]["discovery"])
                self.assertFalse(Path(record.read_text()).exists())
                program("sys.exit(9)")
                with self.assertRaises(WorkflowError):
                    coaching.review(source(), cancelled=lambda: False)
                self.assertFalse(Path(record.read_text()).exists())
                program("time.sleep(30)")
                record.unlink()
                with self.assertRaisesRegex(WorkflowError, "stopped"):
                    coaching.review(source(), cancelled=record.exists, timeout=3)
                self.assertFalse(Path(record.read_text()).exists())


class PrivatePageTests(unittest.TestCase):
    """Real HTTP requests against the original Review meetings entry point."""
    import test_review_server as _tests
    setUp = _tests.ReviewServerTests.setUp
    tearDown = _tests.ReviewServerTests.tearDown
    request = _tests.ReviewServerTests.request
    detail = _tests.ReviewServerTests.detail

    def start(self):
        import re
        import threading
        from quill_workflow.private_review import PrivateReview
        self.private = PrivateReview(self.state, self.state / "settings")
        self.server.private_review = self.private
        self.data = {"notes_text": "## Summary\n\nOriginal notes.", "coaching_source": source()}
        detail = patch("quill_workflow.review_server.meeting_detail", return_value=self.data)
        current = patch.object(self.private.selection, "current", return_value=(self.data["coaching_source"], self.state))
        allowed = patch("quill_workflow.private_review._allowed", return_value=True)
        for p in (detail, current, allowed):
            p.start()
            self.addCleanup(p.stop)
        self.review = patch("quill_workflow.coaching.review", return_value=coaching.grounded(answer(), source()))
        self.model = self.review.start()
        self.addCleanup(self.review.stop)
        self.ready = threading.Event()
        self.endpoint = self.server.review_path + "coach"
        text = self.detail()[2]
        self.assertIn("Private sales coaching", text)
        self.assertIn("Review this transcript", text)
        self.assertIn("Original notes.", text)
        self.consent = 'consent=' + re.search(r'name="consent" value="([-_a-zA-Z0-9]+)"', text)[1]

    def begin(self):
        code, headers, _ = self.request("POST", self.endpoint, self.consent)
        self.assertEqual(code, 303)
        self.assertTrue(headers["Location"].startswith(self.endpoint + "/"))
        self.assertNotIn("test-job", headers["Location"])
        return headers["Location"]

    def test_opt_in_bound_to_local_post_and_once_only(self):
        self.start()
        self.assertNotIn("Private sales coaching", self.request()[2])
        for tab in ("transcript", "sharing", "speakers", "activity", "recording"):
            self.assertNotIn("Private sales coaching", self.detail(tab=tab)[2])
        self.assertEqual(self.request("GET", self.endpoint)[0], 404)
        for header in ({"Origin": "https://other.example"}, {"Origin": None}, {"Host": "example.test"}):
            self.assertEqual(self.request("POST", self.endpoint, self.consent, headers=header)[0], 403)
        self.assertEqual(self.request("POST", self.endpoint, self.consent + "&job=other")[0], 400)
        self.assertEqual(self.request("POST", self.endpoint, "consent=unknown")[0], 409)
        self.model.assert_not_called()
        location = self.begin()
        self.private.active.thread.join(3)
        self.assertEqual(self.request("POST", self.endpoint, self.consent)[0], 409)
        code, headers, body = self.request(path=location)
        self.assertEqual((code, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn("two hours each morning", body)
        self.assertIn("0:13.5", body)
        self.assertIn("Unknown speaker", body)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertNotIn("test-job", body)
        self.assertEqual(self.request(path=location)[0], 410)
        self.assertIsNone(self.private.active)
        for tab in ("notes","sharing","activity"):
            self.assertNotIn("two hours each morning", self.detail(tab=tab)[2])
        self.model.assert_called_once()

    def test_slow_review_does_not_block_filing_ui_or_publish_stale_result(self):
        import threading
        self.start()
        finish = threading.Event()
        def slow(*a, **kw):
            self.ready.set()
            finish.wait(5)
            return coaching.grounded(answer(), source())
        self.model.side_effect = slow
        location = self.begin()
        try:
            self.assertTrue(self.ready.wait(2))
            self.assertIn('http-equiv="refresh"', self.request(path=location)[2])
            self.assertIn("Use this folder", self.detail()[2])
            self.assertEqual(self.request()[0], 200)
            self.assertTrue(self.private.active.thread.is_alive())
            self.data["coaching_source"]["segments"][0]["speaker"] = "Changed"
        finally:
            finish.set()
            self.private.active.thread.join(3)
        self.assertEqual(self.request(path=location)[0], 503)
        self.assertEqual(self.request(path=location)[0], 410)

    def test_errors_are_private_and_expired_work_cannot_be_recovered(self):
        self.start()
        self.model.side_effect = WorkflowError("private-provider-error")
        location = self.begin()
        self.private.active.thread.join(3)
        code, _, body = self.request(path=location)
        self.assertEqual(code, 503)
        self.assertNotIn("private-provider-error", body)
        self.assertIn("Use this folder", self.detail()[2])
        self.start()
        location = self.begin()
        work = self.private.active
        work.thread.join(3)
        work.last_seen -= 35
        self.assertEqual(self.request(path=location)[0], 410)
        self.assertTrue(work.cancel.is_set())

    def test_escaped_advice_and_timing_with_subseconds(self):
        from quill_workflow.private_review import page
        value = coaching.grounded(answer(), source())
        value["sections"]["discovery"][0]["suggestion"] = "<script>bad</script>"
        body = page("/review/", value)
        self.assertIn("0:13.5–0:14", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>", body)
        partial = page("/review/", coaching.grounded(answer(), dict(source(), incomplete=True)))
        self.assertNotIn("Transcript timing", partial)
        self.assertIn("Only part", partial)
