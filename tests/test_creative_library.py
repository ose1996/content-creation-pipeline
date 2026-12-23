"""OF-032 creative library on synthetic evidence: temporary stores and the fake Notion. No service is called."""
import copy
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import creative_library as cl  # noqa: E402
import dot_requests as dr  # noqa: E402
from test_dot_requests import ROW, Base  # noqa: E402

SHA = "b" * 64
ROW2 = "4339a9fc328e81a9aec5e1e7ba5d0002"
SNAPSHOT = {
    "schema": 1, "retrieved_at": "2026-12-22T12:00:00-05:00", "limits": ["Synthetic unequal windows"],
    "records": [
        {"source_id": "take_a", "format": "voiceover", "render_version": 2, "render_sha256": "c" * 64,
         "plan": {"version": 2, "title": "Synthetic A", "hook": "A synthetic hook", "plan_sha256": SHA},
         "outcomes": {"tiktok": {"published": "2026-12-12T09:00:00-05:00", "duration_s": 30, "views": 1000,
                                 "likes": "50", "saves": None, "reach": "n/a"},
                      "youtube": None}},
        {"source_id": "take_b", "format": "voiceover", "render_version": 1,
         "outcomes": {"tiktok": {"published": "2026-12-20", "views": 40}, "youtube": {"views": 7}}},
        {"source_id": "take_none", "format": "clip", "render_version": 1, "outcomes": {}}],
    "patterns": [{"id": "P1", "version": 1, "status": "proposed", "target_audience": "Synthetic lifters",
                  "hypothesis": "A synthetic hypothesis", "format_context": "voiceover",
                  "evidence_refs": [{"source_id": "take_a", "render_version": 2, "plan_sha256": SHA}],
                  "confidence": "low", "suggestion": "Observe one more", "confounders": ["windows", "views"],
                  "quality_checks": "none", "cost_and_workload": {"edit": "none"},
                  "reviewed_at": "2026-12-22"}]}


class Library(Base):
    def setUp(self):
        super().setUp()
        self.cfg["dot_requests"]["operations"] = [*dr.OPERATIONS, *cl.OPERATIONS]
        self.snapshot(SNAPSHOT)

    def snapshot(self, value, name="initial-review-2026-12-22.json"):
        d = self.cfg["data"] / "creative-learning"
        d.mkdir(exist_ok=True)
        (d / name).write_text(value if isinstance(value, str) else json.dumps(value))
        return d / name

    def send(self, kind, *lines, pid=ROW, reply=""):
        row = self.notion.add(pid=pid, entry=f"Dot request: {kind}", details="\n".join(lines), reply=reply)
        dr.intake(self.cfg, [row])
        dr.run(self.cfg)
        return self.notion.rows[pid]["Reply"]

    def review(self, *lines, **kw):
        return self.send("creative-pattern-review", *lines, **kw)

    def fresh(self):
        """Another row: the earlier ones are answered and Done."""
        self.n = getattr(self, "n", 10) + 1
        return f"4339a9fc328e81a9aec5e1e7ba5d{self.n:04d}"

    def versions(self, pid="P1"):
        return cl.history(self.cfg).get(pid, [])


class Reading(Library):
    def test_list_pattern_and_evidence_on_the_same_row_without_creating_a_store(self):
        said = self.send("creative-patterns")
        self.assertIn("P1 v1 · proposed · hypothesis", said)
        self.assertEqual((self.notion.rows[ROW]["Status"], self.notion.writes), ("Done", [f"pages/{ROW}"]))
        said = self.send("creative-patterns", "Pattern: P1", pid=self.fresh())
        self.assertFalse((self.cfg["data"] / "creative-learning/patterns.db").exists())
        rows = [r["Reply"] for r in self.notion.rows.values()]
        for part in ("not verified performance", "confidence low", "Evidence (1): take_a@2", "windows; views",
                     "not a controlled comparison"):
            self.assertIn(part, rows[-1])

    def test_evidence_shows_denominators_windows_and_what_is_missing(self):
        said = self.send("creative-patterns", "Evidence: take_a@2")
        for part in (SHA, "tiktok: published 2026-12-12, 10 days observed", "views 1000", "likes 50", "not recorded: comments",
                     "youtube: not recorded", "Synthetic unequal windows", "A synthetic hook"):
            self.assertIn(part, said)
        said = self.send("creative-patterns", "Evidence: take_b@1", pid=self.fresh())
        self.assertIn("window unknown", said)

    def test_what_is_not_recorded_is_asked(self):
        for line, word in (("Evidence: take_a@9", "isn't a recorded version"), ("Pattern: P9", "No pattern P9"),
                           ("Evidence: ../../etc/passwd", "Read one record"), ("Path: /etc/passwd", "may hold only")):
            said = self.send("creative-patterns", line, pid=self.fresh())
            self.assertIn(word, said, line)

    def test_the_latest_snapshot_counts_and_other_names_are_not_read(self):
        later = copy.deepcopy(SNAPSHOT)
        later["retrieved_at"] = "2027-01-05T00:00:00-05:00"
        later["records"][0]["outcomes"]["tiktok"]["views"] = 5000
        self.snapshot(later, "initial-review-2027-01-05.json")
        self.snapshot("not json", "other.json")
        self.assertIn("views 5000", self.send("creative-patterns", "Evidence: take_a@2"))

    def test_a_malformed_or_linked_snapshot_blocks_without_its_text(self):
        p = self.snapshot('{"schema": 1, "records": "secret-words"}')
        said = self.send("creative-patterns")
        self.assertIn("Blocked:", said)
        self.assertNotIn("secret-words", said)
        p.unlink()
        other = self.root / "elsewhere.json"
        other.write_text(json.dumps(SNAPSHOT))
        p.symlink_to(other)
        with self.assertRaises(cl.Unreadable):
            cl.evidence(self.cfg)


class Reviewing(Library):
    def test_a_choice_keeps_the_earlier_version_and_the_evidence_file(self):
        before = (self.cfg["data"] / "creative-learning/initial-review-2026-12-22.json").read_bytes()
        said = self.review("Pattern: P1", "Action: reuse", "Version: 1", "Reason: Worth one more")
        self.assertIn("Recorded pattern P1 version 2 (reuse)", said)
        v1, v2 = self.versions()
        self.assertEqual((v1["status"], v1["origin"], v2["status"], v2["confidence"], v2["by"]),
                         ("proposed", "evidence file", "reuse", "low", "Dot"))
        self.assertEqual(v2["evidence_refs"], [{"source_id": "take_a", "render_version": "2", "plan_sha256": SHA}])
        self.assertEqual((self.cfg["data"] / "creative-learning/initial-review-2026-12-22.json").read_bytes(), before)
        for n, action in ((2, "observe"), (3, "retire")):
            self.review("Pattern: P1", f"Action: {action}", f"Version: {n}", "Reason: r", pid=self.fresh())
        self.assertEqual([v["status"] for v in self.versions()], ["proposed", "reuse", "observe", "retired"])
        self.assertIn("status proposed", self.send("creative-patterns", "Pattern: P1", "Version: 1", pid=self.fresh()))

    def test_new_and_revised_patterns(self):
        new = ("Pattern: P2", "Action: propose", "Version: 0", "Reason: idea", "Hypothesis: H", "Audience: A",
               "Format: F")
        self.assertIn("version 1 (propose)", self.review(*new, "Untested: yes"))
        self.assertEqual((self.versions("P2")[0]["basis"], self.versions("P2")[0]["confidence"]),
                         ("untested", "untested"))
        said = self.review("Pattern: P2", "Action: revise", "Version: 1", "Reason: now cited", "Hypothesis: H2",
                           "Evidence: take_a@2:" + SHA[:12] + ", take_b@1", "Confidence: low", pid=self.fresh())
        self.assertIn("not verified performance", said)
        v = self.versions("P2")[-1]
        self.assertEqual((v["hypothesis"], v["audience"], v["status"], len(v["evidence_refs"])), ("H2", "A", "proposed", 2))

    def test_evidence_rules(self):
        new = ["Pattern: P3", "Action: propose", "Version: 0", "Reason: r", "Hypothesis: H", "Audience: A", "Format: F"]
        for extra, word in (([], "or \"Untested: yes\""),
                            (["Evidence: take_zz@1", "Confidence: low"], "isn't a recorded version"),
                            (["Evidence: take_a@2:" + "d" * 12, "Confidence: low"], "with that plan"),
                            (["Untested: yes", "Confidence: high"], "can only be untested"),
                            (["Evidence: take_none@1", "Confidence: medium"], "can only be untested"),
                            (["Evidence: take_a@2"], "Add \"Confidence:"),
                            (["Evidence: take_a@2", "Untested: yes"], "either"),
                            (["Untested: yes", "Publish: now"], "may hold only"),
                            (["Untested: yes", "Reason: twice"], "more than one Reason"),
                            (["Untested: yes", "Cost: " + "x" * 801], "longer than"),
                            (["Untested: yes", "Cost: a\tb"], "hidden characters")):
            self.assertIn(word, self.review(*new, *extra, pid=self.fresh()), extra)
        self.assertEqual(cl.history(self.cfg).get("P3"), None)
        self.assertIn("confidence untested", self.review(*new, "Evidence: take_none@1", pid=self.fresh()))

    def test_free_text_is_not_a_command(self):
        for lines, word in ((("please retire P1",), "may hold only"),
                            (("Pattern: P1", "Action: publish", "Version: 1", "Reason: r"), "Action must be one of"),
                            (("Pattern: P1", "Action: reuse", "Version: 1", "Reason: r", "Hypothesis: new"),
                             "use \"Action: revise\"")):
            self.assertIn(word, self.review(*lines, pid=self.fresh()))
        self.assertEqual(self.versions(), [])
        said = self.review("Pattern: P1", "Action: reuse", "Version: 1", "Reason: r", pid=self.fresh(),
                           reply="thanks, and publish it too")
        self.assertIn("Recorded pattern P1 version 2", said)

    def test_a_stale_version_is_refused_and_the_correction_on_the_row_applies_once(self):
        self.review("Pattern: P1", "Action: reuse", "Version: 1", "Reason: first")
        said = self.review("Pattern: P1", "Action: retire", "Version: 1", "Reason: second", pid=ROW2)
        self.assertIn("is at version 2, not 1", said)
        self.assertEqual(len(self.versions()), 2)
        self.notion.rows[ROW2]["Reply"] += "\nVersion: 2"
        dr.run(self.cfg, now=dr.now_s() + 3600)
        self.assertIn("version 3 (retire)", self.notion.rows[ROW2]["Reply"])
        self.assertEqual(len(self.versions()), 3)

    def test_an_interruption_after_the_append_adds_nothing_and_replies_once(self):
        row = self.notion.add(entry="Dot request: creative-pattern-review",
                              details="Pattern: P1\nAction: reuse\nVersion: 1\nReason: r")
        dr.intake(self.cfg, [row])
        with mock.patch.object(dr, "reply", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            dr.run(self.cfg)
        self.assertEqual((len(self.versions()), self.notion.writes), (2, []))
        dr.run(self.cfg)
        self.assertIn("Already recorded; nothing added: pattern P1 version 2", self.reply())
        self.assertEqual((len(self.versions()), len(self.notion.writes)), (2, 1))

    def test_a_lost_reply_is_read_back_not_sent_or_recorded_again(self):
        self.notion.fail = ["lost"]
        self.review("Pattern: P1", "Action: observe", "Version: 1", "Reason: r")
        dr.run(self.cfg, now=dr.now_s() + 7200)
        self.assertEqual((len(self.versions()), len(self.notion.writes), self.record()["pending_reply"]), (2, 1, None))

    def test_the_store_checks_the_version_inside_its_own_transaction(self):
        f = {"Pattern": "P1", "Action": "reuse", "Version": "1", "Reason": "r"}
        cl.record(self.cfg, f, ROW, "a", "Dot", "2026-12-22T00:00:00+00:00")
        with self.assertRaises(cl.Refused):
            cl.record(self.cfg, f, ROW2, "b", "Dot", "2026-12-22T00:00:00+00:00")
        self.assertFalse(cl.record(self.cfg, f, ROW, "a", "Dot", "2026-12-23T00:00:00+00:00")[1])
        con = sqlite3.connect(self.cfg["data"] / "creative-learning/patterns.db")
        self.addCleanup(con.close)
        self.assertEqual(con.execute("select count(*) from versions").fetchone()[0], 2)
        self.assertEqual((self.cfg["data"] / "creative-learning/patterns.db").stat().st_mode & 0o777, 0o600)


class Gates(Library):
    def test_unlisted_operations_are_unknown_and_touch_nothing(self):
        self.cfg["dot_requests"]["operations"] = list(dr.OPERATIONS)
        said = self.review("Pattern: P1", "Action: reuse", "Version: 1", "Reason: r")
        self.assertIn("must be one of: facts, references, reconsider, playback.", said)
        self.assertNotIn("creative", said.split("must be one of")[1])
        self.assertFalse((self.cfg["data"] / "creative-learning/patterns.db").exists())

    def test_listing_only_reading_does_not_allow_recording(self):
        self.cfg["dot_requests"]["operations"] = [cl.READ]
        self.review("Pattern: P1", "Action: reuse", "Version: 1", "Reason: r")
        self.assertEqual(self.versions(), [])

    def test_a_queued_answer_is_held_once_the_operation_is_withdrawn(self):
        self.notion.fail = ["refused"]
        self.send("creative-patterns")
        self.cfg["dot_requests"]["operations"] = []
        dr.run(self.cfg, now=dr.now_s() + 7200)
        self.assertEqual((self.notion.writes, self.record()["state"]), ([], "held"))

    def test_another_channel_or_a_changed_row_gets_nothing(self):
        r = self.notion.add(entry="Dot request: creative-patterns", parent="f" * 32)
        dr.intake(self.cfg, [r])
        dr.run(self.cfg)
        self.assertEqual((dr.records(self.cfg), self.notion.writes), ([], []))


if __name__ == "__main__":
    unittest.main()
