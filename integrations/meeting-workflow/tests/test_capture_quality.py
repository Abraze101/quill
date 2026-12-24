"""Synthetic warning propagation, validation, and immutable export checks."""
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quill_workflow.capture_quality import (NOTICE, TRANSCRIPTION_NOTICES, brief_system_gap,
                                            validated_quality, warning_only_gap)
from quill_workflow.codex_notes import correction_prompt
from quill_workflow.meeting_document import build_document, render_document
from quill_workflow.native_template import build_payload, verify_document
from quill_workflow.pipeline import WorkflowError, notes_markdown_matches, render_notes
from quill_workflow.review_ui import notes_html
from test_native_template import filled_document, template_document


class GapNoticeTests(unittest.TestCase):
    def fixture(self, mic=(), system=(), seconds=300):
        affected = []
        metadata = {}
        for name, rate, frames in (("mic", 48000, mic), ("system", 44100, system)):
            if frames:
                affected.append(name)
            gaps = [dict(reason="capture_gap", start_seconds=t, end_seconds=t + n / rate, silence_inserted=True)
                    for t, n in zip(range(1, seconds, 7), frames)]
            track = dict(sample_rate=rate, captured_frames=seconds * rate - sum(frames), silence_frames=sum(frames),
                         duration_seconds=seconds, coverage_complete=not frames, errors=[],
                         capture_start_offset_seconds=0, interruptions=gaps)
            if name == "system":
                track.update(received_audio=True, interruption_count=len(gaps), error_count=0)
            metadata[name + "_capture"] = track
        return dict(capture_quality=dict(status="incomplete", affected_sources=affected)), metadata

    def test_exact_alert_boundaries_in_frames(self):
        for mic, system, seconds, allowed in (
                ((240000,), (), 300, True), ((240001,), (), 300, False),
                ((), (220500,), 300, True), ((), (220501,), 300, False),
                ((240000,), (220500,), 300, True), ((240000, 1), (220500,), 300, False),
                ((48000,), (44100,), 40, True), ((48001,), (44100,), 40, False),
                ((48000,), (), 10, False), ((65672,), (1303,), 3309, True)):
            with self.subTest(mic=mic, system=system, seconds=seconds):
                transcript, data = self.fixture(mic, system, seconds)
                self.assertEqual(warning_only_gap(transcript, data), allowed)
                self.assertFalse(brief_system_gap(transcript, data))

    def test_restart_marker_needs_its_matching_measured_gap(self):
        transcript, data = self.fixture(system=(44100,))
        track = data["system_capture"]
        gap = track["interruptions"][0]
        gap["reason"] = "audio_device_changed"
        marker = dict(start_seconds=1, reason=gap["reason"], attempt=1, silence_inserted=False)
        track.update(interruption_count=2, interruptions=[marker, gap])
        self.assertTrue(warning_only_gap(transcript, data))
        self.assertFalse(brief_system_gap(transcript, data))
        for change in (dict(start_seconds=0), dict(reason="system_audio_buffers_stopped"),
                       dict(attempt=True), dict(end_seconds=2)):
            track["interruptions"] = [dict(marker, **change), gap]
            self.assertFalse(warning_only_gap(transcript, data))
        track.update(interruption_count=1, interruptions=[marker])
        self.assertFalse(warning_only_gap(transcript, data))

    def test_missing_or_conflicting_capture_evidence_stays_visible(self):
        transcript, data = self.fixture(mic=(48000,))
        mic = data["mic_capture"]
        gap = mic["interruptions"][0]
        self.assertTrue(warning_only_gap(transcript, data))
        self.assertFalse(warning_only_gap({}, data))
        self.assertFalse(warning_only_gap(transcript, {}))
        self.assertFalse(warning_only_gap(dict(transcript, transcription_failed_sources=["system"]), data))
        for changes in (dict(errors=["write failed"]), dict(error_count=True), dict(interruption_count=2),
                        dict(coverage_complete=True), dict(received_audio=False), dict(captured_frames=0),
                        dict(interruptions=[]), dict(silence_frames=0), dict(duration_seconds=float("nan"))):
            with self.subTest(changes=changes):
                self.assertFalse(warning_only_gap(transcript, dict(data, mic_capture=dict(mic, **changes))))
        for change in (dict(silence_inserted=False), dict(reason="capture_ended_early"), dict(reason="audio_write_failed"),
                       dict(end_seconds=2.000001), dict(end_seconds=3), dict(start_seconds=True),
                       dict(end_seconds=float("inf")), dict(reason=None)):
            with self.subTest(change=change):
                altered = dict(mic, interruptions=[dict(gap, **change)])
                self.assertFalse(warning_only_gap(transcript, dict(data, mic_capture=altered)))
        for sources in (["mic", "mic"], ["system"], ["mic", "system"]):
            transcript["capture_quality"]["affected_sources"] = sources
            self.assertFalse(warning_only_gap(transcript, data))

    def test_one_outage_cannot_be_split_to_avoid_review(self):
        transcript, data = self.fixture(mic=(144000, 144000))
        self.assertTrue(warning_only_gap(transcript, data))
        second = data["mic_capture"]["interruptions"][1]
        for start in (1, 3, 4):
            second.update(start_seconds=start, end_seconds=start + 3)
            self.assertFalse(warning_only_gap(transcript, data))


class CaptureQualityTests(unittest.TestCase):
    def setUp(self):
        self.transcript = {"capture_quality": {"status": "incomplete", "affected_sources": ["system", "mic"]},
                           "segments": [{"start_ms": 1200, "end_ms": 2100, "speaker": "mic",
                                         "text": "We agreed to review the dashboard on Friday."}]}
        self.notes = {"schema_version": 1,
                      "summary": [{"text": "The dashboard review is planned.", "evidence": [0]}],
                      "decisions": [{"text": "Review the dashboard on Friday.", "evidence": [0]}],
                      "actions": [{"text": "Prepare the dashboard.", "owner": None, "due": "Friday", "evidence": [0]}]}
        self.metadata = {"started": "2026-10-24T09:00:00+08:00", "ended": "2026-10-24T09:01:00+08:00"}
        self.route = {"company_name": "Example Co"}

    def test_quality_is_bounded_canonical_and_deduplicated(self):
        original = copy.deepcopy(self.transcript)
        self.assertEqual(validated_quality(self.transcript),
                         {"status": "incomplete", "affected_sources": ["mic", "system"]})
        self.assertEqual(self.transcript, original)
        self.transcript["capture_quality"]["affected_sources"] = ["system", "system"]
        self.assertEqual(validated_quality(self.transcript)["affected_sources"], ["system"])

    def test_unreported_recorder_problems_are_distinct_from_legacy_metadata(self):
        from quill_workflow.capture_quality import unreported_interruptions
        self.assertFalse(unreported_interruptions({}, {}))
        self.assertFalse(unreported_interruptions({}, {"mic_capture": {"coverage_complete": True, "errors": []}}))
        partial = {"capture_quality": {"status": "incomplete", "affected_sources": ["system"]}}
        for issue in ({"coverage_complete": False}, {"errors": ["dropped"]}, {"silence_frames": 1},
                      {"interruptions": [{}]}, {"error_count": 1}, {"interruption_count": 1}, {"error": "failed"}):
            self.assertTrue(unreported_interruptions(partial, {"mic_capture": issue}))
            self.assertFalse(unreported_interruptions(partial, {"system_capture": issue}))
        self.assertTrue(unreported_interruptions({}, {"system_capture": {"received_audio": False}}))

    def test_bad_quality_never_reaches_notes_documents_or_model_prompt(self):
        for quality in (None, True, [], {}, {"status": "complete", "affected_sources": ["mic"]},
                        {"status": "incomplete", "affected_sources": []},
                        {"status": "incomplete", "affected_sources": "mic"},
                        {"status": "incomplete", "affected_sources": ["mic"] * 1000},
                        {"status": "incomplete", "affected_sources": [False]},
                        {"status": "incomplete", "affected_sources": [["mic"]]},
                        {"status": "incomplete", "affected_sources": ["screen"]},
                        {"status": "incomplete", "affected_sources": ["system"], "notice": "RAW DEVICE ERROR"}):
            transcript = dict(self.transcript, capture_quality=quality)
            for render in (
                    lambda: render_notes(self.notes, transcript),
                    lambda: render_document(self.notes, transcript, self.metadata, self.route),
                    lambda: build_payload(self.notes, transcript, self.metadata, self.route),
                    lambda: correction_prompt("Supplied skill", transcript, "Rejected draft", "error")):
                with self.subTest(quality=quality, render=render), self.assertRaises(WorkflowError):
                    render()

    def test_markdown_and_review_show_one_notice_without_timestamp_clutter(self):
        before = copy.deepcopy((self.notes, self.transcript))
        for include_sources in (False, True):
            markdown = render_notes(self.notes, self.transcript, include_sources=include_sources)
            self.assertEqual(markdown.count(NOTICE), 1)
            self.assertLess(markdown.index(NOTICE), markdown.index("## Summary"))
            self.assertTrue(notes_markdown_matches(markdown, self.notes, self.transcript))
            self.assertFalse(notes_markdown_matches(markdown.replace(NOTICE + "\n\n", ""), self.notes, self.transcript))
            self.assertEqual(notes_html(markdown).count(NOTICE), 1)
            if not include_sources:
                self.assertNotIn("00:01", markdown)
        self.assertEqual((self.notes, self.transcript), before)

    def test_missing_transcription_is_distinct_from_capture_and_speaker_status(self):
        for has_capture_issue in (True, False):
            transcript = dict(self.transcript, transcription_failed_sources=["system"])
            if not has_capture_issue:
                del transcript["capture_quality"]
            markdown = render_notes(self.notes, transcript)
            self.assertEqual(markdown.count(TRANSCRIPTION_NOTICES["system"]), 1)
            self.assertEqual(markdown.count(NOTICE), int(has_capture_issue))
            prompt = json.loads(correction_prompt("skill", transcript, "draft", "error"))
            self.assertEqual(prompt["untranscribed_source"], "system")
            native = build_payload(self.notes, transcript, self.metadata, self.route)
            self.assertEqual(json.dumps(native).count(TRANSCRIPTION_NOTICES["system"]), 1)
        for bad in ([], ["system", "mic"], "system", ["untrusted message"]):
            with self.assertRaises(WorkflowError):
                render_notes(self.notes, dict(self.transcript, transcription_failed_sources=bad))

    def test_legacy_transcripts_remain_unwarned(self):
        transcript = dict(self.transcript)
        transcript.pop("capture_quality")
        original = copy.deepcopy(transcript)
        self.assertIsNone(validated_quality(transcript))
        self.assertNotIn(NOTICE, render_notes(self.notes, transcript))
        payload = build_payload(self.notes, transcript, self.metadata, self.route)
        self.assertNotIn(NOTICE, json.dumps(payload))
        prompt = json.loads(correction_prompt("skill", transcript, "draft", "error"))
        self.assertNotIn("capture_quality", prompt)
        self.assertNotIn("capture_quality", prompt["transcript"])
        self.assertNotIn(NOTICE, json.dumps(prompt))
        prompt_transcript = copy.deepcopy(prompt["transcript"])
        self.assertIn("explicit segment_index", prompt_transcript.pop("segment_index_instruction"))
        self.assertEqual([segment.pop("segment_index") for segment in prompt_transcript["segments"]], [0])
        self.assertEqual(prompt_transcript, original)
        self.assertEqual(transcript, original)

    def test_combined_docx_warning_is_once_and_transcript_remains_exact(self):
        for layout in ("clean", "sources"):
            payload, text, _ = render_document(self.notes, self.transcript, self.metadata, self.route,
                                                notes_layout=layout)
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                content = ET.fromstring(archive.read("word/document.xml"))
                self.assertEqual("".join(content.itertext()).count(NOTICE), 1)
            self.assertEqual(text.count(NOTICE), 1)
            self.assertLess(text.index(NOTICE), text.index("Summary"))
            self.assertEqual(text[-1], "00:01 | Microphone  " + self.transcript["segments"][0]["text"])
            self.assertNotIn(NOTICE, "\n".join(text[text.index("Full transcript") + 1:]))

    def test_native_template_has_one_notice_and_preserves_styles_and_segments(self):
        payload = build_payload(self.notes, self.transcript, self.metadata, self.route)
        replacements = payload["replacements"]
        self.assertTrue(replacements["{{QUILL_SUMMARY}}"].startswith(NOTICE + "\n\n"))
        self.assertEqual("\n".join(replacements.values()).count(NOTICE), 1)
        self.assertEqual(replacements["{{QUILL_TRANSCRIPT}}"],
                         "00:01 | Microphone  " + self.transcript["segments"][0]["text"])
        template = template_document()
        self.assertTrue(verify_document(filled_document(payload, template), payload, template))

    def test_quality_change_invalidates_export_revision_without_overwrite(self):
        with tempfile.TemporaryDirectory() as temporary:
            first = build_document(self.notes, self.transcript, self.metadata, self.route, temporary)
            original = first["path"].read_bytes()
            repeated = build_document(self.notes, self.transcript, self.metadata, self.route, temporary)
            self.assertEqual(repeated["manifest"], first["manifest"])
            transcript = dict(self.transcript)
            transcript.pop("capture_quality")
            with self.assertRaisesRegex(ValueError, "explicit revision"):
                build_document(self.notes, transcript, self.metadata, self.route, temporary)
            self.assertEqual(first["path"].read_bytes(), original)

    def test_model_cannot_duplicate_fixed_notice_as_a_finding(self):
        notes = copy.deepcopy(self.notes)
        notes["summary"][0]["text"] += " " + NOTICE
        with self.assertRaisesRegex(WorkflowError, "exporter adds it once"):
            render_notes(notes, self.transcript)

    def test_correction_prompt_keeps_quality_structured_and_segments_exact(self):
        original = copy.deepcopy(self.transcript)
        payload = json.loads(correction_prompt("skill", self.transcript, "draft", "error"))
        self.assertEqual(payload["capture_quality"], {"status": "incomplete", "affected_sources": ["mic", "system"]})
        self.assertEqual(payload["transcript"]["capture_quality"], payload["capture_quality"])
        prompt_segments = copy.deepcopy(payload["transcript"]["segments"])
        self.assertEqual([segment.pop("segment_index") for segment in prompt_segments], [0])
        self.assertEqual(prompt_segments, original["segments"])
        self.assertIn("never infer or invent missing speech", payload["capture_quality_instruction"])
        self.assertIn("do not repeat", payload["capture_quality_instruction"])
        self.assertEqual(self.transcript, original)


if __name__ == "__main__":
    unittest.main()
