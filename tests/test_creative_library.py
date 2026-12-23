"""OF-032 creative library on synthetic evidence: temporary stores and the fake Notion. No service is called."""
import copy
import json
import os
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
                                 "likes": 50, "saves": None, "reach": "900"},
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
        d.mkdir(mode=0o700, exist_ok=True)
        (d / name).write_text(value if isinstance(value, str) else json.dumps(value))
        (d / name).chmod(0o600)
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
        for part in ("not verified performance", "confidence low", "Evidence (1, 0 unlinked): take_a@2", "windows; views",
                     "not a controlled comparison", "snapshot "):
            self.assertIn(part, rows[-1])

    def test_evidence_shows_denominators_windows_and_what_is_missing(self):
        said = self.send("creative-patterns", "Evidence: take_a@2")
        for part in (SHA, "tiktok: published 2026-12-12, 10 days observed", "views 1000", "likes 50", "not a valid number: comments, shares, saves, reach",
                     "youtube: not recorded", "Synthetic unequal windows", "A synthetic hook", "latest snapshot"):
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

    def test_a_cited_version_never_moves_to_a_later_or_missing_snapshot(self):
        first = self.cfg["data"] / "creative-learning/initial-review-2026-12-22.json"
        later = copy.deepcopy(SNAPSHOT)
        later["retrieved_at"] = "2027-01-05T00:00:00-05:00"
        later["records"][0]["outcomes"]["tiktok"]["views"] = 5000
        self.snapshot(later, "initial-review-2027-01-05.json")
        _, seeds, _ = cl.evidence(self.cfg)
        self.assertEqual(seeds["P1"]["evidence_refs"][0]["pin"]["snapshot"], first.name)
        cl.record(self.cfg, {"Pattern": "P1", "Action": "reuse", "Version": "1", "Reason": "r"}, ROW, "a", "Dot", "")
        cl.record(self.cfg, {"Pattern": "P1", "Action": "revise", "Version": "2", "Reason": "r", "Suggestion": "s",
                             "Evidence": "take_a@2", "Confidence": "low"}, ROW2, "b", "Dot", "")
        for p in first.parent.glob("*.json"):
            p.unlink()
        for version, views in (("2", "views 1000"), ("3", "views 5000")):
            self.assertIn(views, cl.read(self.cfg, {"Pattern": "P1", "Version": version, "Evidence": "take_a@2"}))
        with self.assertRaises(cl.Refused):
            cl.read(self.cfg, {"Evidence": "take_a@2"})

    def test_what_cannot_be_cited_is_counted_and_bad_metrics_are_not_shown(self):
        v = copy.deepcopy(SNAPSHOT)
        v["retrieved_at"] = "sometime"
        v["records"].append({"source_id": "take_old", "outcomes": {}})
        v["records"][0]["outcomes"]["tiktok"].update(views=-1, likes="secret 9", comments=float("nan"), shares=True,
                                                     completion_raw="42.5%", for_you_raw="token-123")
        v["patterns"][0]["evidence_refs"].append({"source_id": "take_old"})
        self.snapshot(v)
        said = cl.read(self.cfg, {"Pattern": "P1"})
        for part in ("2, 1 unlinked", "take_old@(no version) (unlinked)", "1 evidence record(s)"):
            self.assertIn(part, said)
        said = cl.read(self.cfg, {"Evidence": "take_a@2"})
        for part in ("retrieved unknown", "window unknown", "completion_raw 42.5%", "not a valid number: views"):
            self.assertIn(part, said)
        for part in ("secret", "token-123", "nan", "-1,"):
            self.assertNotIn(part, said)

    def test_a_snapshot_pattern_must_be_a_bounded_proposal(self):
        for key, value in (("status", "reuse"), ("confidence", "verified"), ("version", True),
                           ("hypothesis", "x" * 1501)):
            v = copy.deepcopy(SNAPSHOT)
            v["patterns"][0][key] = value
            self.snapshot(v)
            with self.assertRaises(cl.Unreadable, msg=key):
                cl.evidence(self.cfg)

    def test_a_long_reply_says_what_is_left_out(self):
        said = cl.bounded("x" * (cl.REPLY_MAX + 10))
        self.assertIn("characters are not shown]", said)
        self.assertTrue(said.endswith(cl.CAVEAT) and len(said) <= cl.REPLY_MAX)

    def test_a_malformed_or_linked_snapshot_blocks_without_its_text(self):
        p = self.snapshot('{"schema": 1, "records": "secret-words"}')
        said = self.send("creative-patterns")
        self.assertIn("Blocked:", said)
        self.assertNotIn("secret-words", said)
        p.unlink()
        other = self.root / "elsewhere.json"
        other.write_text(json.dumps(SNAPSHOT))
        other.chmod(0o600)
        for link in (p.symlink_to, lambda o: os.link(o, p)):
            link(other)
            with self.assertRaises(cl.Unreadable):
                cl.evidence(self.cfg)
            p.unlink()
        self.snapshot(SNAPSHOT).chmod(0o644)
        with self.assertRaises(cl.Unreadable):
            cl.evidence(self.cfg)
        self.assertEqual(p.stat().st_mode & 0o777, 0o644)  # refused, not repaired


class Reviewing(Library):
    def test_a_choice_keeps_the_earlier_version_and_the_evidence_file(self):
        before = (self.cfg["data"] / "creative-learning/initial-review-2026-12-22.json").read_bytes()
        said = self.review("Pattern: P1", "Action: reuse", "Version: 1", "Reason: Worth one more")
        self.assertIn("Recorded pattern P1 version 2 (reuse)", said)
        v1, v2 = self.versions()
        self.assertEqual((v1["status"], v1["origin"], v2["status"], v2["confidence"], v2["by"]),
                         ("proposed", "evidence file", "reuse", "low", "Dot"))
        self.assertEqual(v2["evidence_refs"], v1["evidence_refs"])
        ref = v2["evidence_refs"][0]
        self.assertEqual((ref["plan_sha256"], ref["pin"]["record"]["outcomes"]["tiktok"]["metrics"]["views"],
                          len(ref["pin"]["sha256"])), (SHA, 1000, 64))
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
                            (["Evidence: take_a@2", "Confidence: verified"], "verified outcome"),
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

    def test_a_row_records_once_and_replays_without_the_evidence(self):
        f = {"Pattern": "P1", "Action": "reuse", "Version": "1", "Reason": "r"}
        first, added = cl.record(self.cfg, f, ROW, "a", "Dot", "2026-12-22T00:00:00+00:00")
        with self.assertRaises(cl.Refused):  # a stale expected version from another row
            cl.record(self.cfg, f, ROW2, "b", "Dot", "")
        self.snapshot("broken")
        self.assertEqual(cl.record(self.cfg, f, ROW, "c", "Dot", "later"), (first, False))
        for changed in ({**f, "Reason": "other"}, {**f, "Pattern": "P9", "Action": "propose", "Version": "0"}):
            with self.assertRaisesRegex(cl.Refused, "on a new row"):
                cl.record(self.cfg, changed, ROW, "d", "Dot", "")
        self.assertEqual((added, len(self.versions())), (True, 2))


class Store(Library):
    CHOICE = {"Pattern": "P1", "Action": "reuse", "Version": "1", "Reason": "r"}

    def make(self):
        cl.record(self.cfg, self.CHOICE, ROW, "a", "Dot", "")
        return self.cfg["data"] / "creative-learning/patterns.db"

    def sql(self, path, *statements):
        con = sqlite3.connect(path, isolation_level=None)
        try:
            for s in statements:
                con.execute(s)
        finally:
            con.close()

    def test_private_append_only_and_for_this_profile(self):
        p = self.make()
        self.assertEqual((p.stat().st_mode & 0o777, p.stat().st_nlink, p.parent.stat().st_mode & 0o777),
                         (0o600, 1, 0o700))
        for statement in ("update versions set data = '{}'", "delete from versions", "delete from meta",
                          "insert or replace into versions select * from versions",
                          "insert or replace into meta values (1, 1, 'x', 'y')"):
            with self.assertRaises(sqlite3.DatabaseError, msg=statement):
                self.sql(p, statement)
        with self.assertRaises(cl.Unreadable):
            cl.history({**self.cfg, "name": "other"})

    def test_an_altered_linked_or_shared_store_is_refused(self):
        p = self.make()
        good = p.read_bytes()
        self.sql(p, "insert into versions values ('P7', 1, null, null, '{}')")
        with self.assertRaises(cl.Unreadable):
            cl.history(self.cfg)
        p.write_bytes(good)
        self.sql(p, "drop trigger versions_no_delete")
        with self.assertRaises(cl.Unreadable):
            cl.history(self.cfg)
        p.write_bytes(good)
        p.chmod(0o644)
        with self.assertRaises(cl.Unreadable):
            cl.history(self.cfg)
        p.chmod(0o600)
        os.link(p, self.root / "second-name")
        with self.assertRaises(cl.Unreadable):
            cl.history(self.cfg)

    def test_a_linked_folder_or_parent_is_refused_and_nothing_is_made(self):
        real = self.cfg["data"] / "creative-learning"
        real.rename(self.root / "moved")
        real.symlink_to(self.root / "moved")
        with self.assertRaises(cl.Unreadable):
            cl.record(self.cfg, self.CHOICE, ROW, "a", "Dot", "")
        (self.root / "alias").symlink_to(self.cfg["data"])
        with self.assertRaises(cl.Unreadable):
            cl.history({**self.cfg, "data": self.root / "alias"})
        self.assertFalse((self.root / "moved/patterns.db").exists())


class Gates(Library):
    CHOICE = ("Pattern: P1", "Action: reuse", "Version: 1", "Reason: r")

    def untouched(self):
        self.assertEqual((self.notion.writes, self.versions()), ([], []))

    def test_only_a_real_list_under_an_enabled_handler_turns_it_on(self):
        for dot in ({"operations": "creative-pattern-review"}, {"operations": {"creative-pattern-review": 1}},
                    {"operations": [cl.REVIEW, 1]}, {"operations": [cl.READ]}, {"enabled": "yes"}):
            self.cfg["dot_requests"].update({"enabled": True, "operations": [cl.REVIEW], **dot})
            self.review(*self.CHOICE, pid=self.fresh())
        self.untouched()

    def test_who_for_and_channel(self):
        for extra in (dict(who="Ose"), dict(for_="Everyone"), dict(for_="Dot"), dict(parent="f" * 32)):
            row = self.notion.add(pid=self.fresh(), entry="Dot request: creative-pattern-review",
                                  details="\n".join(self.CHOICE), **extra)
            dr.intake(self.cfg, [row])
        dr.run(self.cfg)
        self.untouched()

    def test_a_queued_row_reassigned_or_disabled_is_held(self):
        for change in (lambda r: r.update(For="Ose"), lambda r: r.update(Who="Ose"),
                       lambda r: self.cfg["dot_requests"].update(operations=[]),
                       lambda r: r.update(Entry="Dot request: facts", Details="Source: L2")):
            self.cfg["dot_requests"]["operations"] = [*dr.OPERATIONS, *cl.OPERATIONS]
            pid = self.fresh()
            dr.intake(self.cfg, [self.notion.add(pid=pid, entry="Dot request: creative-pattern-review",
                                                 details="\n".join(self.CHOICE))])
            change(self.notion.rows[pid])
            dr.run(self.cfg, now=dr.now_s() + 3600)
            self.assertEqual([r["state"] for r in dr.records(self.cfg) if r["row"] == pid], ["held"])
            self.untouched()

    def test_the_row_and_profile_are_read_again_before_the_append(self):
        dr.intake(self.cfg, [self.notion.add(entry="Dot request: creative-pattern-review",
                                             details="\n".join(self.CHOICE))])
        off = copy.deepcopy(self.cfg)
        off["dot_requests"]["operations"] = []
        with mock.patch.object(dr, "live", side_effect=[self.cfg, off]):
            dr.run(self.cfg)
        self.untouched()

    def test_a_change_while_evidence_is_read_adds_nothing(self):
        real = cl.evidence
        for change in (lambda r: self.cfg["dot_requests"].update(operations=[]), lambda r: r.update(For="Ose"),
                       lambda r: r.update(Details=r["Details"].replace("Reason: r", "Reason: other"))):
            self.cfg["dot_requests"]["operations"] = list(cl.OPERATIONS)
            pid = self.fresh()
            dr.intake(self.cfg, [self.notion.add(pid=pid, entry="Dot request: creative-pattern-review",
                                                 details="\n".join(self.CHOICE))])

            def slow(cfg, change=change, pid=pid):
                got = real(cfg)
                change(self.notion.rows[pid])
                return got

            with mock.patch.object(cl, "evidence", slow):
                dr.run(self.cfg)
            self.untouched()
            self.notion.rows[pid]["Status"] = "Done"  # out of the way of the next case

    def test_a_replay_asks_for_no_new_authorization(self):
        f = {"Pattern": "P1", "Action": "reuse", "Version": "1", "Reason": "r"}
        asked = mock.Mock()
        for _ in range(2):
            cl.record(self.cfg, f, ROW, "a", "Dot", "", asked)
        asked.assert_called_once_with()

    def test_a_legacy_row_seen_naming_a_creative_operation_never_goes_back(self):
        for listed, edit in (([], dict(Entry="Dot request: creative-patterns", Details="")),
                             (list(cl.OPERATIONS), dict(Details="Dot request: creative-patterns\njunk")),
                             ([], dict(Details="Dot request: creative-patterns", Status="Waiting"))):
            self.cfg["dot_requests"]["operations"] = [*dr.OPERATIONS, *listed]
            pid = self.fresh()
            dr.intake(self.cfg, [self.notion.add(pid=pid)])  # "facts" with no source: a question, row still Open
            dr.run(self.cfg)
            row = self.notion.rows[pid]
            row.update(edit)
            dr.run(self.cfg, now=dr.now_s() + 3600)
            wrote = len(self.notion.writes)
            row.update(Entry="Dot request: facts", Details="Source: L2", Status="Open", For="Production")
            dr.run(self.cfg, now=dr.now_s() + 7200)
            (rec,) = [r for r in dr.records(self.cfg) if r["row"] == pid]
            self.assertEqual((rec["creative"], rec["state"], len(self.notion.writes)), (True, "held", wrote), edit)
            self.assertNotIn("Recorded facts", row["Reply"])

    def test_a_queued_answer_is_held_once_the_operation_is_withdrawn(self):
        self.notion.fail = ["refused"]
        self.send("creative-patterns")
        self.cfg["dot_requests"]["operations"] = []
        dr.run(self.cfg, now=dr.now_s() + 7200)
        self.assertEqual((self.notion.writes, self.record()["state"]), ([], "held"))

    def test_a_different_request_line_in_the_details_or_reply_changes_nothing(self):
        said = self.review("Dot request: facts", *self.CHOICE)
        self.assertIn("name a different operation", said)
        said = self.send("facts", "Dot request: creative-pattern-review", *self.CHOICE, pid=self.fresh())
        self.assertEqual(self.versions(), [])
        said = self.review(*self.CHOICE, pid=self.fresh(), reply="Dot request: facts")
        self.assertIn("Recorded pattern P1 version 2", said)
        self.assertIn("snapshot ", said)


if __name__ == "__main__":
    unittest.main()
