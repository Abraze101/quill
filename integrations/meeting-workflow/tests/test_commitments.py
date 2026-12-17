"""Synthetic evidence and historical rendering compatibility. No provider needed."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quill_workflow import codex_notes, commitments, speaker_identity, speaker_review
from quill_workflow.capture_quality import NOTICE
from quill_workflow.meeting_document import render_document
from quill_workflow.native_template import build_payload, note_sections
from quill_workflow.pipeline import WorkflowError, render_notes
from test_focused_speaker_review import source


def action(index, text, **changes):
    return dict({"text": text, "owner": None, "owner_basis": "speaker", "due": None,
                 "evidence": [index], "statement_index": index}, **changes)


def draft():
    notes = {key: [] for key in codex_notes.SECTIONS}
    notes.update(schema_version=1, follow_up_draft=None,
                 summary=[{"text": "Agenda review.", "evidence": [1]}],
                 actions=[action(2, "Send the agenda.", evidence=[1, 2], due="this evening")])
    return notes


def corrected(notes, transcript, name):
    bundle = speaker_identity.empty_bundle(transcript)
    bundle["corrections"]["assignments"]["system_speaker_1"] = {
        "name": name, "email": None, "status": "user_confirmed"}
    return speaker_identity.attach(notes, transcript, bundle)


class CommitmentTests(unittest.TestCase):
    def setUp(self):
        self.data = source()
        self.data["segments"][3]["text"] = "I will confirm the total."
        self.data["segments"].append({"speaker": "mic_speaker_1", "source": "mic",
                                      "start_ms": 6000, "end_ms": 7200, "text": "Maybe we could explore a pilot."})
        self.notes = corrected(draft(), self.data, "Jamie Adams")

    def bind(self):
        codex_notes.validate_result(self.notes, self.data, bind_steps=True)
        return commitments.rows(self.notes, self.data)

    def test_acceptance_not_the_earlier_request_sets_speaker_and_time(self):
        row, = self.bind()
        self.assertEqual((row["speaker"], row["owner"], row["start_ms"], row["due"]),
                         ("Jamie Adams", "Jamie Adams", 3200, "this evening"))
        renamed = corrected(self.notes, self.data, "Jaime Smith")
        new, = commitments.rows(renamed, self.data)
        self.assertEqual((new["speaker"], new["owner"]), ("Jaime Smith", "Jaime Smith"))
        self.assertEqual(self.notes["actions"][0]["owner"], "Jamie Adams")
        self.assertNotIn("Jamie Adams", render_notes(renamed, self.data))

    def test_speaker_is_distinct_from_a_named_owner(self):
        self.data["segments"][2]["text"] = "We agreed that Taylor will send the agenda tomorrow."
        self.notes = corrected(draft(), self.data, "Jamie Adams")
        self.notes["actions"][0].update(owner_basis="named", owner="Taylor", due="tomorrow")
        row, = self.bind()
        self.assertEqual((row["owner"], row["speaker"], row["due"]), ("Taylor", "Jamie Adams", "tomorrow"))

    def test_unidentified_commitment_gaps_and_unsupported_deadlines(self):
        self.data["capture_quality"] = {"status": "incomplete", "affected_sources": ["mic"]}
        self.notes = draft()
        self.notes["actions"] = [action(3, "Confirm the total.", owner="Anna", due="next year")]
        row, = self.bind()
        self.assertEqual((row["speaker"], row["owner"], row["due"]), (None, None, None))
        text = render_notes(self.notes, self.data)
        self.assertEqual(text.count(NOTICE), 1)
        self.assertIn("00:05 · Unknown speaker", text)
        self.assertNotIn("next year", text)

    def test_duplicates_echoed_proposals_and_distinct_tasks(self):
        self.notes["actions"].append(action(2, "SEND agenda!"))
        self.notes["actions"].append(action(3, "Confirm total"))
        self.notes["next_steps"] = [{"text": "Proposed: Send the agenda", "evidence": [1], "statement_index": 1},
                                    {"text": "Explore a pilot", "evidence": [4], "statement_index": 4}]
        self.assertEqual([r["kind"] for r in self.bind()], ["commitment", "commitment", "suggestion"])
        self.assertEqual(len(self.notes["actions"]), 2)
        self.assertEqual(self.notes["next_steps"][0]["text"], "Proposed: Explore a pilot")
        codex_notes.validate_result(self.notes, self.data)

    def test_non_acceptance_and_fabricated_primary_references_rejected(self):
        for index in [True, -1, 77, 3, 1]:
            self.notes = draft()
            self.notes["actions"][0]["statement_index"] = index
            with self.subTest(index=index), self.assertRaises((ValueError, WorkflowError)):
                self.bind()
        for words in ("Maybe we could do it.", "If the budget changes, I could do it.", "Can you do it?"):
            self.data["segments"][2]["text"] = words
            self.notes = draft()
            with self.subTest(words=words), self.assertRaisesRegex(ValueError, "acceptance"):
                self.bind()

    def test_rendered_steps_match_native_and_local_while_sharing_stays_abridged(self):
        self.notes["next_steps"] = [{"text": "Proposed: Explore a pilot", "evidence": [4], "statement_index": 4}]
        self.bind()
        meta = {"started": "2026-10-20T00:00:00Z", "ended": "2026-10-20T00:01:00Z"}
        route = {"company_name": "Example"}
        native = build_payload(self.notes, self.data, meta, route)["replacements"]["{{QUILL_ACTIONS}}"]
        local = render_notes(self.notes, self.data)
        _, paragraphs, _ = render_document(self.notes, self.data, meta, route)
        for text in (local, native, "\n".join(paragraphs), render_notes(self.notes, self.data, include_sources=True)):
            self.assertIn("00:03 · Jamie Adams", text)
            self.assertIn("Explore a pilot", text)
            self.assertNotIn("Agreed next steps", text)
        self.assertNotIn("00:03", note_sections(self.notes)["ACTIONS"])

    def test_team_promise_does_not_assign_the_person_who_spoke(self):
        self.data["segments"][2]["text"] = "We will send the agenda."
        self.notes = corrected(draft(), self.data, "Taylor")
        step, = self.bind()
        self.assertEqual((step["speaker"], step["owner"], step["due"]), ("Taylor", None, None))

    def test_later_confirmed_deadline_and_distinct_owners(self):
        self.data["segments"].append(dict(self.data["segments"][2], start_ms=8800, end_ms=9900,
                                          text="Actually I will send the agenda tomorrow."))
        self.data["segments"].append(dict(self.data["segments"][0], start_ms=10000, end_ms=12000,
                                          text="I will also send the agenda."))
        self.notes = corrected(draft(), self.data, "Taylor")
        self.notes["actions"].extend([action(5, "Send agenda", due="tomorrow"), action(6, "Send agenda")])
        rows = self.bind()
        self.assertEqual([(r["owner"], r["due"]) for r in rows], [("Taylor", "tomorrow"), (None, None)])
        self.assertEqual(rows[0]["start_ms"], 8800)

    def test_old_schema_and_historical_format_are_unchanged(self):
        notes = draft()
        del notes["actions"][0]["statement_index"], notes["actions"][0]["owner_basis"]
        original = copy.deepcopy(notes)
        codex_notes.validate_result(notes, self.data)
        self.assertEqual(notes, original)
        self.assertEqual(note_sections(notes, self.data)["ACTIONS"], "[Unassigned] Send the agenda. Due: this evening")
        self.assertNotIn("statement_index", codex_notes.output_schema()["properties"]["actions"]["items"]["required"])
        self.assertNotIn("enum", speaker_review.output_schema()["properties"]["speakers"]["items"]["properties"]["speaker_id"])
        bound = speaker_review.output_schema(self.data["speakers"])["properties"]["speakers"]
        self.assertEqual(bound["minItems"], bound["maxItems"])
        self.assertEqual(bound["items"]["properties"]["speaker_id"]["enum"], sorted(self.data["speakers"]))

    def test_first_person_promise_after_a_correction_keeps_the_local_owner(self):
        self.data["capture_quality"] = {"status": "incomplete", "affected_sources": ["system"]}
        self.data["segments"][2]["text"] = "Correction. Friday, not Tuesday. I’ll send the revised quote on Friday."
        for kind, person in (("named", "Daniel"), ("unknown", None)):
            with self.subTest(kind=kind):
                self.notes = corrected(draft(), self.data, "Daniel")
                self.notes["actions"] = [action(2, "Send the revised quote.", owner_basis=kind, owner=person,
                                                due="Friday")]
                row, = self.bind()
                self.assertEqual((row["speaker"], row["owner"], row["due"]), ("Daniel", "Daniel", "Friday"))
                renamed = corrected(self.notes, self.data, "Dan")
                self.assertEqual(commitments.rows(renamed, self.data)[0]["owner"], "Dan")

    def test_no_automatic_owner_for_partial_quoted_conditional_or_delegated_language(self):
        for text in ("I'll send it if they approve.", "If approved, I will send the revised quote.",
                     "He said I'll send the revised quote.", "I'll ask Kim to send the revised quote.",
                     "I'll send the revised quote unless we change our mind.", "I'll send the revised"):
            with self.subTest(text=text):
                self.assertFalse(commitments._direct_promise(text.lower(), ("send", "revised", "quote"), None))
