"""Only synthetic meetings, temporary profiles and simulated accounts."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_cloud_retention as cloud
import test_recent_library as recent
from quill_workflow import library_search as search, library_server
from quill_workflow.pipeline import atomic_json
from quill_workflow.speaker_corrections import SpeakerCorrections


def turn(text, start=200, source="mic", name="One"):
    return dict(text=text, start=start, end=start + 1200, source=source, speaker=name)


class PhraseTests(unittest.TestCase):
    def test_normalized_phrase_can_cross_one_short_continuation_only(self):
        left, right = turn("A PRICÍNG"), turn("objection? Let’s discuss it.", 1700)
        q = search.fold("pricing–OBJECTION")
        result = search.matches([left, right], q)
        self.assertEqual(result["hits"], [dict(turn=0, start=200, speaker="One", source="mic",
                                              snippet="A PRICÍNG objection? Let’s discuss it.")])
        for change in [dict(speaker="Two"), dict(source="system"), dict(start=1100), dict(start=4100)]:
            self.assertFalse(search.matches([left, dict(right, **change)], q)["hits"])
        self.assertEqual(search.matches([left, right], "objection")["count"], 1)
        self.assertEqual(search.matches([left, right], search.fold("Let's discuss"))["count"], 1)

    def test_results_are_bounded_and_timestamps_are_original(self):
        lines = [turn("Noise " * 800 + "A café,   plan. " + "other " * 240, i * 1400) for i in range(15)]
        result = search.matches(lines, "cafe plan")
        self.assertEqual(result["count"], 15)
        self.assertEqual([t["start"] for t in result["hits"]], [0, 1400, 2800])
        self.assertIn("café,   plan", result["hits"][2]["snippet"])
        self.assertLessEqual(len(result["hits"][0]["snippet"]), 242)


class WindowTests(unittest.TestCase):
    setUp = recent.WindowTests.setUp
    window = recent.WindowTests.window
    index = recent.WindowTests.index

    def attach(self, **changes):
        self.path = self.case.queue.state / "recordings" / self.case.job / "transcript.json"
        data = dict(cloud.source(), **changes)
        atomic_json(self.path, data)

    def request(self, server, q="agenda", status=200, **extra):
        headers = dict(self.headers, Origin=server.origin)
        headers["Content-Type"] = "application/json"
        body = dict(query=q, ids=[self.key], cloud=False)
        body.update(extra)
        code, response, raw = recent.send(server, self.end + "search", method="POST", headers=headers,
                                          body=json.dumps(body))
        self.assertEqual(code, status, raw[:80])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn(str(self.case.root).encode(), raw)
        return json.loads(raw)

    def test_list_is_lazy_and_query_searches_only_requested_text_and_corrected_names(self):
        self.attach()
        private = self.case.queue.state / "results" / self.case.job / "coaching" / "feedback.json"
        atomic_json(private, {"feedback": "do not leak this sentence"})
        store = SpeakerCorrections(self.case.queue.state, self.case.config_path)
        with self.window() as server:
            with patch.object(search, "_read", side_effect=AssertionError("unexpected transcript read")):
                entries = self.index(server)["entries"]
            self.assertTrue(entries[0]["searchable"])
            self.assertNotIn("agenda", json.dumps(entries))
            self.assertEqual(self.request(server, "do not leak"), {"results": [], "skipped": []})
            self.assertEqual(self.request(server, "Riley")["results"], [])
            store.decision("speaker_save", self.case.job, store.options(self.case.job)["revision"],
                           "system_speaker_1", "Riley Morgan")
            result, = self.request(server, "riley")["results"]
            self.assertEqual(result["id"], self.key)
            self.assertEqual(result["count"], 1)
            self.assertEqual(result["hits"][0]["speaker"], "Riley Morgan")
            self.assertEqual(result["hits"][0]["start"], 3200)
            self.assertNotIn("agenda", json.dumps(result))
            self.assertNotIn(self.case.job, json.dumps(result))
            self.assertEqual(self.saved, [])

    def test_missing_damaged_and_removed_transcript_skip_without_matching_other_files(self):
        self.attach()
        with self.window() as server:
            self.assertEqual(self.request(server)["results"][0]["hits"][0]["turn"], 1)
            unknown = "e" * 24
            response = self.request(server, ids=[self.key, unknown])
            self.assertEqual(response["skipped"], [unknown])
            self.assertEqual(len(response["results"]), 1)
            self.path.write_bytes(b"{}")
            self.assertEqual(self.request(server), {"results": [], "skipped": [self.key]})
            self.path.unlink()
            self.assertFalse(self.index(server)["entries"][0]["searchable"])
            self.assertEqual(self.request(server)["skipped"], [self.key])
            self.attach()
            with patch.object(search, "stopped_jobs", side_effect=[set(), {self.case.job}]):
                self.assertEqual(self.request(server), {"results": [], "skipped": [self.key]})

    def test_change_during_search_discards_stale_excerpt(self):
        self.attach()
        with self.window() as server:
            original = search._read
            def replacing(*args):
                result = original(*args)
                self.assertTrue(result["count"])
                self.path.unlink()
                return result
            with patch.object(search, "_read", side_effect=replacing):
                self.assertEqual(self.request(server), {"results": [], "skipped": [self.key]})

    def test_partial_transcript_retains_warning_and_has_no_fabricated_audio(self):
        self.attach(transcription_failed_sources=["system"],
                    segments=cloud.source()["segments"][:2])
        with self.window() as server:
            result, = self.request(server)["results"]
            self.assertTrue(result["warning"])
            self.assertNotIn("tracks", result)

    def test_only_bounded_same_origin_posts_allow_search(self):
        self.attach()
        with self.window() as server, patch.object(search, "_read") as read:
            url = self.end + "search"
            self.assertEqual(recent.send(server, url, headers=self.headers)[0], 405)
            self.assertEqual(recent.send(server, url+"?query=agenda", headers=self.headers)[0], 404)
            headers = dict(self.headers, Origin=server.origin)
            headers["Content-Type"] = "application/json"
            for h in [dict(headers, Origin="https://example.org"),
                      {k:v for k,v in headers.items() if k != "X-Quill-Library"}]:
                self.assertEqual(recent.send(server, url, method="POST", headers=h, body="{}")[0], 403)
            for args in [dict(ids=[]), dict(ids=[self.key] * 2), dict(ids=["/tmp"]), dict(cloud=1),
                         dict(ids=[self.key, "e" * 24], cloud=True), dict(ids=[f"{i:024x}" for i in range(13)]),
                         dict(source="file"), dict(query="x" * 161), dict(query="\x00x"), dict(query=".*"),
                         dict(query=42), dict(query=True), dict(query=" ")]:
                self.request(server, status=400, **args)
            self.assertEqual(self.request(server, cloud=True)["skipped"], [self.key])
            read.assert_not_called()

    def test_blocked_search_does_not_block_meetings_or_refresh(self):
        self.attach()
        waiting, finish = threading.Event(), threading.Event()
        def slow(*args):
            waiting.set()
            finish.wait(3)
            return None
        with self.window() as server, patch.object(search, "_read", side_effect=slow):
            replies = []
            worker = threading.Thread(target=lambda: replies.append(self.request(server)))
            worker.start()
            try:
                self.assertTrue(waiting.wait(1))
                self.assertTrue(self.index(server)["entries"])
                self.assertEqual(recent.send(server, self.end + "meeting/" + self.key, headers=self.headers)[0], 200)
            finally:
                finish.set()
                worker.join(2)
            self.assertEqual(replies, [dict(results=[], skipped=[self.key])])

    def test_two_windows_share_drive_slots_without_dropping_pages_or_blocking_local_reads(self):
        self.attach()
        release = threading.Event()
        arrivals = threading.Barrier(3)
        order = []

        def delayed(catalog, body, guard):
            if not body["cloud"]:
                return search.search(catalog, body, guard)
            order.append(body["query"])
            if body["query"].startswith("first"):
                arrivals.wait(timeout=3)
                release.wait(4)
            return {"results": [], "skipped": []}

        with self.window() as server, patch.object(library_server, "search", delayed), ThreadPoolExecutor(4) as pool:
            pending = [pool.submit(self.request, server, "first" + str(n), cloud=True) for n in range(2)]
            try:
                arrivals.wait(timeout=3)
                slots = server.drive_searches
                for n in (1, 2):
                    pending.append(pool.submit(self.request, server, "second" + str(n), cloud=True))
                    with slots.changed:
                        self.assertTrue(slots.changed.wait_for(lambda: len(slots.waiting) == n, timeout=1))
                self.assertEqual(len(order), 2)
                self.assertTrue(self.request(server)["results"])
                self.assertTrue(self.index(server)["entries"])
                self.assertEqual(recent.send(server, self.end + "meeting/" + self.key, headers=self.headers)[0], 200)
            finally:
                release.set()
            for future in pending:
                self.assertEqual(future.result(timeout=3), dict(results=[], skipped=[]))
            self.assertCountEqual(order, ["first0", "first1", "second1", "second2"])
            self.assertEqual((slots.available, slots.waiting), (2, []))

    def test_queued_read_checks_account_change_before_it_loads_a_meeting(self):
        self.attach()
        with self.window() as server, patch.object(library_server, "search") as fetch, ThreadPoolExecutor(1) as pool:
            slots = server.drive_searches
            with slots.take(lambda: None), slots.take(lambda: None):
                future = pool.submit(self.request, server, cloud=True, status=409)
                with slots.changed:
                    self.assertTrue(slots.changed.wait_for(lambda: len(slots.waiting) == 1, timeout=1))
                atomic_json(self.case.config_path, dict(self.case.config, other_setting="changed"))
                self.assertEqual(future.result(timeout=2), {})
            fetch.assert_not_called()
            self.assertEqual((slots.available, slots.waiting), (2, []))

    def test_disconnected_waiter_releases_its_place_and_the_next_read_succeeds(self):
        slots = library_server._SearchSlots(1)
        def closed():
            raise BrokenPipeError()
        with slots.take(lambda: None):
            with self.assertRaises(BrokenPipeError), slots.take(closed):
                self.fail("a disconnected client must not begin a read")
        with self.assertRaises(BrokenPipeError), slots.take(closed):
            self.fail("a disconnected client must not keep the slot")
        with slots.take(lambda: None):
            self.assertEqual((slots.available, slots.waiting), (0, []))


class DriveTests(unittest.TestCase):
    cloud = recent.RecentTests.cloud

    def test_stopped_search_cancels_between_drive_calls_before_reading_the_transcript(self):
        case, catalog = self.cloud("sales")
        item, = catalog.entries()
        body = dict(cloud=True, ids=[item["id"]], query="agenda")
        stopped = threading.Event()

        def connected():
            if stopped.is_set():
                raise BrokenPipeError()

        storage = search.cloud_review.PrivateDrive
        read = storage.read

        def stop_during_read(*args, **kwargs):
            stopped.set()
            return read(*args, **kwargs)

        with patch.object(storage, "read", stop_during_read), self.assertRaises(BrokenPipeError):
            search.search(catalog, body, connected)
        self.assertTrue(stopped.is_set())
        self.assertFalse(case.reads)
        stopped.clear()
        self.assertEqual(len(search.search(catalog, body, connected)["results"]), 1)
        self.assertEqual(case.reads, [("secondary", case.job)])

    def test_filing_can_finish_during_search_and_withholds_the_moved_copy(self):
        case = cloud.CloudTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.addCleanup(case.tearDown)
        case.job = case.stage()
        review = recent.create_server(case.state, cleanup_config=case.path,
                                      action_summaries=lambda: recent.workflow.review_action_summaries(
                                          case.path, case.state))
        self.addCleanup(review.server_close)
        catalog = recent.Catalog(review, case.config)
        item, = catalog.entries()
        self.assertTrue(item["searchable"] and not item["cloud"])
        body = dict(cloud=False, ids=[item["id"]], query="agenda")
        ready, finish = threading.Event(), threading.Event()
        original = search._read

        def blocked(*args):
            result = original(*args)
            self.assertTrue(result["count"])
            ready.set()
            finish.wait(5)
            return result

        with patch.object(search, "_read", blocked), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(search.search, catalog, body, lambda: None)
            try:
                self.assertTrue(ready.wait(2))
                case.choose(case.job, "sales")
                case.check(case.job, route="succeeded", archive="succeeded", publish="succeeded")
                self.assertEqual(case.finish()["phase"], "cloud")
            finally:
                finish.set()
            self.assertEqual(pending.result(timeout=2), {"results": [], "skipped": [item["id"]]})
        fresh = recent.Catalog(review, case.config)
        renewed = search.search(fresh, dict(body, cloud=True), lambda: None)
        self.assertEqual([m["id"] for m in renewed["results"]], [item["id"]])
        self.assertEqual(case.moves, [(case.folder, case.sales)])
        self.assertEqual(len(case.uploads), 2)
        self.assertEqual(len(list(case.trash_can.iterdir())), 1)

    def test_cloud_search_uses_final_account_then_rechecks_access_and_corrections(self):
        for company, account in [("sales", "secondary"), ("general", "primary")]:
            with self.subTest(account=account):
                case, catalog = self.cloud(company)
                item, = catalog.entries()
                self.assertTrue(item["searchable"])
                body = dict(cloud=True, ids=[item["id"]], query="agenda")
                def ask(**extra):
                    return search.search(catalog, dict(body, **extra), lambda: None)
                self.assertEqual(ask(cloud=False)["skipped"], [item["id"]])
                self.assertFalse(case.reads)
                result, = ask()["results"]
                self.assertEqual(result["hits"][0]["start"], 2000)
                self.assertEqual(case.reads, [(account, case.job)])
                self.assertNotIn("meeting_folder_id", json.dumps(result))
                store = SpeakerCorrections(case.state, case.path)
                store.decision("speaker_save", case.job, store.options(case.job)["revision"],
                               "system_speaker_1", "Terry Lake")
                self.assertEqual(ask(query="terry")["results"][0]["hits"][0]["speaker"], "Terry Lake")
                case.unavailable = True
                self.assertEqual(ask(), dict(results=[], skipped=[item["id"]]))
                self.assertFalse((case.result / "speakers").exists())
                case.assert_saved()
