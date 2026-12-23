"""OF-014 Dot requests on synthetic rows: a fake Notion, temporary queues and stores. No service is called."""
import copy
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import dot_requests as dr  # noqa: E402
import notion_api  # noqa: E402

DB = "4309a9fc328e81759b52eea3e1aef15d"
VIEW = f"https://www.notion.so/{DB}?v=1"
ROW = "4339a9fc328e81a9aec5e1e7ba5d05cb"
CARD = "https://app.notion.com/p/4339a9fc328e81c99bbec5bd04fdc022"


class FakeNotion:
    """Rows of one database. fail: how the next writes go ("lost": applied, no answer; "refused": not applied)."""

    def __init__(self):
        self.rows, self.writes, self.fail = {}, [], []

    def add(self, pid=ROW, entry="Dot request: facts", details="", reply="", status="Open", who="Dot",
            for_="Production", created="2026-12-20T10:00:00.000Z", parent=DB, ref=""):
        self.rows[pid] = dict(Entry=entry, Details=details, Reply=reply, Ref=ref, Status=status, Who=who, For=for_,
                              created=created, parent=parent)
        return {"url": "https://app.notion.com/p/" + pid, "Entry": entry, "Details": details, "Who": who,
                "For": for_, "Status": status, "Reply": reply}

    def get(self, cfg, path, body=None):
        pid = path.split("/")[1]
        r = self.rows[pid]
        props = {"Entry": {"type": "title", "title": [{"plain_text": r["Entry"]}]}}
        for k in ("Details", "Reply", "Ref"):
            props[k] = {"type": "rich_text", "rich_text": [{"plain_text": r[k]}]}
        for k in ("Status", "Who", "For"):
            props[k] = {"type": "select", "select": {"name": r[k]}}
        return {"id": pid, "properties": props, "created_time": r["created"], "parent": {"database_id": r["parent"]}}

    def write(self, cfg, path, body, method="PATCH"):
        how = self.fail.pop(0) if self.fail else None
        if how == "refused":
            raise notion_api.NotionError("Notion API unreachable: synthetic")
        r = self.rows[path.split("/")[1]]
        for k, v in body["properties"].items():
            r[k] = "".join(t["text"]["content"] for t in v["rich_text"]) if "rich_text" in v else v["select"]["name"]
        self.writes.append(path)
        if how == "lost":
            raise notion_api.NotionError("Notion API unreachable: synthetic")
        return {}

    def query(self, cfg, database, body=None):
        return [self.get(cfg, f"pages/{p}") for p, r in self.rows.items() if r["Status"] == "Open"]


def config(root: Path, **dot) -> dict:
    (root / "data").mkdir(parents=True, exist_ok=True)
    base = {"enabled": True, "since": "2026-12-01T00:00:00+00:00", "channel": {"log_database": DB},
            "operations": list(dr.OPERATIONS), "sources": {"src_l2": {"sha256": "a" * 64, "aliases": ["L2"]}}}
    base.update(dot)
    return {"name": "t", "display_name": "T", "data": root / "data", "env": {},
            "people": {"creator": "Ose", "reviewer": "Dot"}, "notion": {"log": "collection://x", "log_open_view": VIEW},
            "dot_requests": base, "alerts": {"enabled": True, "min_free_gb": 0}, "dashboard": {"enabled": True}}


def live_records(cfg: dict) -> None:
    banked = [{"id": "b1", "start": 100.0, "end": 160.0, "reason": "prior use", "kind": "Insight"},
              {"id": "b2", "start": 100.0, "end": 160.0, "reason": "same moment", "kind": "Insight"},
              {"id": "b3", "start": 300.0, "end": 330.0, "reason": "weak", "kind": "Insight",
               "handled": {"1:Bank": {"result": "banked", "at": "2026-12-19T00:00:00+00:00"}}}]
    lv = {"sid": "src_l2", "status": "batched", "duration_s": 1800.0, "banked": banked,
          "candidates": [{"id": "c1", "start": 150.0, "end": 200.0, "kind": "Insight", "handled": {
              "1:Keep": {"result": "card", "card": CARD, "at": "2026-12-19T00:00:00+00:00"}}},
              {"id": "c2", "start": 400.0, "end": 420.0, "kind": "Insight"}],
          "rows": {"b1": "43390000328e81a9aec5e1e7ba5d0001", "b3": "43390000328e81a9aec5e1e7ba5d0003"}}
    (cfg["data"] / "live.json").write_text(json.dumps({"lives": {"src_l2": lv}}))


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.cfg = config(self.root)
        self.notion = FakeNotion()
        for name in ("get", "write", "query"):
            p = mock.patch.object(notion_api, name, getattr(self.notion, name))
            p.start()
            self.addCleanup(p.stop)

    def ask(self, **row):
        r = self.notion.add(**row)
        return dr.intake(self.cfg, [r])

    def record(self):
        (rec,) = dr.records(self.cfg)
        return rec

    def reply(self):
        return self.notion.rows[ROW]["Reply"]


class Intake(Base):
    def test_off_changes_nothing(self):
        self.cfg["dot_requests"]["enabled"] = False
        rows = [self.notion.add()]
        self.assertEqual(dr.intake(self.cfg, rows), rows)
        self.assertEqual(dr.run(self.cfg), 0)
        self.assertFalse((self.cfg["data"] / "dot-requests.db").exists())

    def test_the_creative_library_is_off_unless_listed(self):
        rec_row = dict(entry="Dot request: creative-patterns", details="Pattern: P1")
        self.assertEqual(dr.creative(self.cfg), ())
        self.ask(**rec_row)
        dr.run(self.cfg)
        self.assertEqual(self.record()["state"], "waiting_dot")
        self.assertNotIn("creative", self.record()["params"])
        self.assertIn("must be one of: facts, references, reconsider, playback.", self.reply())
        self.assertFalse((self.cfg["data"] / "creative-learning").exists())

    def test_free_text_is_left_to_the_other_steps_but_unqualified_requests_are_not(self):
        r = self.notion.add(entry="Please publish the pull-up clip")
        self.assertEqual(dr.intake(self.cfg, [r]), [r])
        for row in (dict(created="2026-11-01T00:00:00.000Z"), dict(parent="f" * 32)):
            self.assertEqual(dr.intake(self.cfg, [self.notion.add(**row)]), [], row)
        self.assertEqual(dr.records(self.cfg), [])

    def test_an_old_row_can_be_opted_in(self):
        self.cfg["dot_requests"]["opt_in_rows"] = ["https://app.notion.com/p/" + ROW]
        self.assertEqual(self.ask(created="2026-11-01T00:00:00.000Z"), [])
        self.assertEqual(self.record()["state"], "queued")

    def test_polling_twice_makes_one_record_and_one_reply(self):
        live_records(self.cfg)
        row = self.notion.add(details="Source: L2")
        for _ in range(2):
            self.assertEqual(dr.intake(self.cfg, [row]), [])
            dr.run(self.cfg)
        self.assertEqual(len(dr.records(self.cfg)), 1)
        self.assertEqual(len(self.notion.writes), 1)
        self.assertIn("2 proposed", self.reply())
        self.assertEqual((self.record()["state"], self.notion.rows[ROW]["Status"]), ("done", "Done"))

    def test_unreadable_row_is_never_handed_to_the_model_path(self):
        row = self.notion.add()
        with mock.patch.object(notion_api, "get", side_effect=notion_api.NotionError("down")):
            self.assertEqual(dr.intake(self.cfg, [row]), [])

    def test_inventory_lists_and_changes_nothing(self):
        self.notion.add(created="2026-11-01T00:00:00.000Z")
        res = dr.inventory(self.cfg)
        self.assertEqual((res["open"], res["rows"][0]["processed"], self.notion.writes), (1, False, []))


class Answers(Base):
    def setUp(self):
        super().setUp()
        live_records(self.cfg)

    def answer(self, **row):
        self.ask(**row)
        dr.run(self.cfg)
        return self.record()

    def test_reconsideration_reports_recorded_evidence_and_revives_nothing(self):
        before = (self.cfg["data"] / "live.json").read_text()
        rec = self.answer(entry="Dot request: reconsider", details="Source: L2\nCandidate: b1")
        for part in ("not proposed by production", "Original reason: prior use", "b2", "c1", "Prior use:",
                     "Evidence gaps:", "set Keep or Rework with a Why"):
            self.assertIn(part, self.reply())
        self.assertEqual(rec["state"], "done")
        self.assertEqual((self.cfg["data"] / "live.json").read_text(), before)

    def test_an_explicit_bank_is_named(self):
        self.answer(entry="Dot request: reconsider", details="Source: L2\nCandidate: b3")
        self.assertIn("explicitly banked by the reviewer", self.reply())

    def test_baseline_counts_duplicates_apart(self):
        n = dr.baseline(self.cfg)
        self.assertEqual((n["rows"], n["banked"], n["duplicate_ranges"], n["new_discoveries"]), (2, 2, 0, 3))
        self.assertEqual(self.notion.writes, [])

    def test_missing_detail_is_asked_on_the_row_and_the_follow_up_is_a_new_revision(self):
        rec = self.answer(entry="Dot request: reconsider", details="Source: L2")
        self.assertEqual((rec["state"], self.notion.rows[ROW]["For"]), ("waiting_dot", "Dot"))
        self.notion.rows[ROW]["Reply"] += "\nCandidate: b1"
        dr.run(self.cfg, now=dr.now_s() + 3600)
        rec = self.record()
        self.assertEqual((rec["revision"], rec["state"]), (2, "done"))
        self.assertIn("Candidate: b1", self.reply())
        self.assertIn("revised", [e["step"] for e in rec["timeline"]])

    def test_invalid_requests(self):
        for details, word in (("Source: L2\nSource: L3", "two different Source"),
                              ("Source: L2; rm -rf /", "isn't a plain ID")):
            self.notion.rows.clear()
            (self.cfg["data"] / "dot-requests.db").unlink(missing_ok=True)
            rec = self.answer(details=details)
            self.assertEqual(rec["state"], "waiting_dot", details)
            self.assertIn(word, self.reply())
        self.assertIsNone(dr.parse(self.cfg, {"entry": "Dot request: playback", "details": "Interval: 00:02:00-00:01:00",
                                    "reply_user": "", "ref": ""})["interval"])

    def test_publishing_is_outside_and_needs_the_creator(self):
        rec = self.answer(entry="Dot request: publish", details="Source: L2")
        self.assertEqual((rec["state"], rec["owner"], self.notion.rows[ROW]["For"]), ("needs_ose", "ose", "Ose"))
        dr.run(self.cfg, now=dr.now_s() + 3600)
        self.assertEqual(len(self.notion.writes), 1)

    def test_unapproved_recording(self):
        rec = self.answer(details="Source: src_other")
        self.assertEqual(rec["blocker"]["category"], "source-approval")

    def test_a_write_with_no_answer_is_read_back_not_repeated(self):
        self.notion.fail = ["lost"]
        rec = self.answer(details="Source: L2")
        self.assertEqual((rec["pending_reply"], len(self.notion.writes)), (None, 1))

    def test_a_refused_write_is_retried_once_it_can_be(self):
        self.notion.fail = ["refused"]
        rec = self.answer(details="Source: L2")
        self.assertIsNotNone(rec["pending_reply"])
        self.assertIsNotNone(rec["next_try"])
        dr.run(self.cfg)  # not due yet
        self.assertEqual(self.notion.writes, [])
        dr.run(self.cfg, now=dr.now_s() + 7200)
        self.assertEqual((len(self.notion.writes), self.record()["pending_reply"]), (1, None))
        self.assertEqual(self.reply().count("[dr-"), 1)

    def test_nothing_is_written_over_a_row_that_changed_after_the_answer(self):
        self.ask(details="Source: L2")
        con = dr.database(self.cfg)
        self.addCleanup(con.close)
        rec = dr.tracked(con, ROW)
        dr.answer(self.cfg, rec)
        self.notion.rows[ROW]["Details"] = "Source: L2\nCandidate: b1"
        self.assertFalse(dr.send(self.cfg, rec))
        self.assertEqual(self.notion.writes, [])

    def test_a_row_closed_by_a_person_ends_the_request(self):
        self.ask(entry="Dot request: publish")
        dr.run(self.cfg)
        self.notion.rows[ROW]["Status"] = "Done"
        dr.run(self.cfg, now=dr.now_s() + 3600)
        self.assertEqual(self.record()["state"], "done")


if __name__ == "__main__":
    unittest.main()
