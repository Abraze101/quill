"""Drive guidance should disclose the step, never the connector response."""
import json
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quill_workflow.codex_drive_transport import DriveOperationError, DriveTimeoutError, _native_result
from quill_workflow.drive_issues import check, describe, reason, task_error
from quill_workflow.resumable_drive import HTTPResponse, ResumableDriveUploader
from quill_workflow.pipeline import NeedsConfiguration, WorkflowError
from quill_workflow.drive_upload import UploadRetryable


class DriveMessages(unittest.TestCase):
    def test_remote_prose_is_not_a_diagnosis_or_an_instruction(self):
        secret = 'sign in as private@example.test, visit https://invalid.example or upload /private/recording'
        for structured, expected in (({"error": {"message": secret}}, "did not confirm"),
                                     ({"error": {"errors": [{"reason": "storageQuotaExceeded"}]}}, "storage is full"),
                                     ({"error": {"code": 404}}, "missing or inaccessible"),
                                     ({"error": {"code": 401}}, "fresh sign-in"),
                                     ({"error": {"errors": [{"reason": []}]}}, "did not confirm")):
            with self.assertRaises(DriveOperationError) as failure:
                _native_result({"isError": True, "structuredContent": structured,
                                "content": [{"text": secret}]}, "get_document", {})
            msg = task_error('processing_notes', failure.exception)
            self.assertIn("Processing Doc", msg)
            self.assertIn("Reading the Google Doc", msg)
            self.assertIn(expected, msg)
            self.assertNotRegex(msg, r"@|upload /|https|private|invalid.example")

    def test_lost_response_never_promises_the_upload_failed(self):
        error = DriveTimeoutError("Google timeout /unsafe", outcome_unknown=True)
        msg = task_error("publish", error)
        self.assertIn("may have saved", msg)
        self.assertNotIn("automatically", msg)
        self.assertNotIn("/unsafe", msg)
        self.assertIn("automatically", task_error("archive", error, retrying=True))

    def test_phases_do_not_change_exception_class_or_retry_semantics(self):
        for code, detail, expected, category in (
                (403, "storageQuotaExceeded", "quota", NeedsConfiguration),
                (403, "appNotAuthorizedToFile", "access", NeedsConfiguration),
                (429, "", "busy", UploadRetryable),
                (408, "", "timeout", UploadRetryable), (503, "", "offline", UploadRetryable),
                (404, "", "missing", NeedsConfiguration), (401, "", "signin", NeedsConfiguration)):
            with self.assertRaises(category) as caught, check("Work Drive · recording folder"):
                ResumableDriveUploader._failure(HTTPResponse(code, {}, json.dumps(
                    {"error": {"errors": [{"reason": detail}], "message": "unsafe@example.test"}}).encode()))
            err = caught.exception
            self.assertEqual(reason(err), expected)
            self.assertIn("recording folder", describe(err, err.drive_check))
            self.assertNotIn("@", str(err))

    def test_local_verification_facts_survive_without_echoing_private_text(self):
        for text, key in (("Drive access differs from the approved viewers", "privacy"),
                          ("A recording checksum changed", "media"),
                          ("Google document content differs from the filed notes", "content"),
                          ("A native template copy has no saved Drive ID", "unconfirmed"),
                          ("Verify the blank Google Docs template", "template")):
            error = WorkflowError(text + ' /Users/private')
            self.assertEqual(reason(error), key)
            self.assertNotIn('Users', describe(error))
        self.assertEqual(task_error("notes", WorkflowError("local provider")), "local provider")


class DocumentReaderTests(unittest.TestCase):
    def _reader(self, reply):
        from test_codex_drive_transport import CodexDriveTransportTests, CodexDriveTransport
        case = CodexDriveTransportTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.case = case
        call = ("if request['params']['tool'] == 'google_drive.get_file_metadata':\n"
                "    response={'structuredContent':" + repr(case.native) + "}\n"
                "else:\n    response=" + reply + "\n"
                "send({'id':request['id'], 'result':response})")
        return CodexDriveTransport(case.fake(call=call), account_link_id="link_one")

    def test_transient_doc_read_reopens_once_with_the_identical_account_and_id(self):
        for staged in (False, True):
            with self.subTest(staged=staged):
                # Each retry uses a new process. Leave one marker beside the fake
                # executable so the repeat can succeed without replaying a write.
                client = self._reader(
                    "{'isError':True,'structuredContent':{'error':{'code':503}}} "
                    "if not Path(__file__).with_suffix('.once').exists() else "
                    "{'structuredContent':{'documentId':'document123'}}\n"
                    "    Path(__file__).with_suffix('.once').touch()")
                args = {"document_id": "document123"}
                if staged:
                    with client.stage_reads() as read:
                        response = read("get_document", args)
                else:
                    response = client.invoke("get_document", args)
                self.assertEqual(response, {"documentId": "document123"})
                calls = [r["params"] for r in self.case.requests() if r["method"] == "mcpServer/tool/call"]
                self.assertEqual([r["tool"] for r in calls], ["google_drive.get_document"] * 2)
                self.assertEqual([r["arguments"] for r in calls], [dict(args, link_id="link_one")] * 2)

    def test_persistent_interruption_is_bounded_and_permission_or_rate_errors_do_not_spin(self):
        for status, count in ((408, 2), (502, 2), (403, 1), (404, 1), (429, 1)):
            with self.subTest(status=status):
                reader = self._reader(repr({"isError": True, "structuredContent": {"error": {"code": status}}}))
                with reader.stage_reads() as read:
                    with self.assertRaises(DriveOperationError) as caught:
                        read("get_document", {"document_id": "document123"})
                self.assertEqual(bool(getattr(caught.exception, "doc_reader_reopened", False)), count == 2)
                self.assertEqual(sum(r["method"] == "initialize" for r in self.case.requests()), count)

    def test_direct_reader_marks_an_exhausted_retry_for_the_outer_verifier(self):
        client = self._reader(repr({"isError": True, "structuredContent": {"error": {"code": 503}}}))
        with self.assertRaises(DriveOperationError) as caught:
            client.invoke("get_document", {"document_id": "document123"})
        self.assertTrue(caught.exception.doc_reader_reopened)
        self.assertEqual(sum(r["method"] == "initialize" for r in self.case.requests()), 2)

    def test_cancellation_and_account_change_prevent_a_second_doc_read(self):
        from unittest.mock import patch
        for change in ("cancel", "account"):
            with self.subTest(change=change):
                client = self._reader("{}")
                def fail(*args):
                    if change == "cancel":
                        client.cancelled = lambda: True
                    else:
                        client.account_link_id = "link_two"
                    _native_result({"isError": True, "structuredContent": {"error": {"code": 503}}},
                                   "get_document", {})
                with patch.object(client, "_run_rpc", side_effect=fail) as call:
                    with self.assertRaises(DriveOperationError):
                        client.invoke("get_document", {"document_id": "document123"})
                    self.assertEqual(call.call_count, 1)

    def test_one_new_reader_for_unconfirmed_document_same_id_same_account(self):
        from quill_workflow.codex_drive_transport import DriveProtocolError
        client = self._reader("{'isError':True} if request['id']!=3 else "
                              "{'structuredContent':{'documentId':'document123'}}")
        args = {"document_id": "document123"}
        with client.stage_reads() as read:
            read("get_file_metadata", self.case.arguments)
            self.assertEqual(read("get_document", args), {"documentId": "document123"})
            with self.assertRaises(DriveOperationError):
                read("get_document", args)
            with self.assertRaises(DriveProtocolError):
                read("get_file_metadata", self.case.arguments)
        calls = [r["params"] for r in self.case.requests() if r["method"] == "mcpServer/tool/call"]
        self.assertEqual([v["tool"] for v in calls], ["google_drive.get_file_metadata"] + ["google_drive.get_document"] * 3)
        self.assertEqual([v["arguments"] for v in calls[1:]], [dict(args, link_id="link_one")] * 3)

    def test_access_rejection_never_opens_another_reader(self):
        client = self._reader("{'isError':True,'structuredContent':{'error':{'code':403}}}")
        with client.stage_reads() as read:
            read("get_file_metadata", self.case.arguments)
            with self.assertRaises(DriveOperationError) as caught:
                read("get_document", {"document_id": "document123"})
        self.assertEqual(reason(caught.exception), "access")
        self.assertEqual(sum(r["method"] == "initialize" for r in self.case.requests()), 1)

    def test_initial_rejected_read_is_never_retried(self):
        client = self._reader("{'isError':True}")
        with client.stage_reads() as read:
            with self.assertRaises(DriveOperationError):
                read("get_document", {"document_id": "document123"})
        self.assertEqual(sum(r["method"] == "initialize" for r in self.case.requests()), 1)
