"""Cheaper checks that change nothing about what production does: a pending card is read in full by Claude only when
the card changed (pending_sig), and an unreadable signature falls back to the full read. Fixture data only."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import script  # noqa: E402

PAGE = "https://app.notion.com/p/4339a9fc328e81ca8e2efe0ea29773a5"


class PendingCardsAreReadOnlyWhenTheyChange(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = {"data": self.d, "name": "t", "notion": {}}
        self.con = sqlite3.connect(self.d / "studio.db")
        script.table(self.con)
        self.con.execute("create table sources (id text primary key, manifest text)")
        self.con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        (self.d / "m.json").write_text(json.dumps({"transcript": {"words": []}}))
        self.con.execute("insert into sources values ('src_a', ?)", (str(self.d / "m.json"),))
        self.con.execute("insert into scripts values ('src_a#c1', 2, 'pending', ?, ?, '', '2026-12-11T00:00:00+00:00', '')",
                         (PAGE, json.dumps({"version": 2, "sid": "src_a#c1", "title": "Playlist"})))
        self.con.commit()
        self.sig = "S1"
        self.answer = {"review": "Pending", "version": "v2", "section": "", "notes": ""}
        self.reads = []
        for target, new in (("script.pending_sig", lambda cfg, page: self.sig),
                            ("script.run_claude", lambda prompt, **k: self.reads.append(prompt) or json.dumps(self.answer)),
                            ("script.retry_swaps", lambda *a: None), ("script.cuts_from_takes", lambda *a: 0),
                            ("script.broll_library", lambda cfg: {})):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)

    def check(self):
        script.check_scripts(self.cfg, self.con, None, None)

    def test_unchanged_card_is_read_once(self):
        self.check()
        self.check()
        self.check()
        self.assertEqual(len(self.reads), 1)

    def test_a_change_on_the_card_is_read(self):
        self.check()
        self.sig = "S2"  # Dot wrote a note, changed the review, or commented
        self.check()
        self.assertEqual(len(self.reads), 2)

    def test_unreadable_signature_falls_back_to_the_full_read_every_time(self):
        self.sig = None
        self.check()
        self.check()
        self.assertEqual(len(self.reads), 2)

    def test_an_approval_is_never_remembered_as_nothing_to_do(self):
        self.answer = {"review": "Approved", "version": "v2", "section": "", "notes": ""}
        with mock.patch("script.card_instruction", lambda *a, **k: {"text": ""}), \
                mock.patch("script.json_in", side_effect=lambda t: json.loads(t)), \
                mock.patch("script.apply_changes", side_effect=RuntimeError("stop: acting on the approval")):
            try:  # the approval path needs a real config past this point: stopping anywhere in it is fine here
                self.check()
            except Exception:  # noqa: BLE001
                pass
        self.assertGreaterEqual(len(self.reads), 1, "the approval was read in full")
        plan = json.loads(self.con.execute("select plan from scripts").fetchone()[0])
        self.assertNotIn("pending_sig", plan)

    def test_the_plan_is_otherwise_unchanged(self):
        before = json.loads(self.con.execute("select plan from scripts").fetchone()[0])
        self.check()
        after = json.loads(self.con.execute("select plan from scripts").fetchone()[0])
        after.pop("pending_sig")
        self.assertEqual(before, after)


# ---------- sync: the views and writes by code, the planner on a timer ----------
import sync  # noqa: E402
from datetime import datetime  # noqa: E402


def page(pid, props, archived=False):
    out = {}
    for k, (t, v) in props.items():
        if t in ("title", "rich_text"):
            out[k] = {"type": t, t: [{"plain_text": v}] if v else []}
        elif t == "select":
            out[k] = {"type": t, t: {"name": v} if v else None}
        elif t == "date":
            out[k] = {"type": t, t: {"start": v} if v else None}
        elif t == "relation":
            out[k] = {"type": t, t: [{"id": x} for x in v]}
    return {"id": pid, "properties": out, "archived": archived}


LOG_VIEW = "https://www.notion.so/4309a9fc328e81759b52eea3e1aef15d?v=1"
CAL_VIEW = "https://www.notion.so/42d9a9fc328e818aa86dda1dfa75100f?v=2"


class ViewsByCode(unittest.TestCase):
    def setUp(self):
        self.cfg = {"notion": {"log_open_view": LOG_VIEW, "decisions_view": CAL_VIEW}}
        self.queries = []

        def query(cfg, db, body=None):
            self.queries.append((db, body))
            if db == "4309a9fc328e81759b52eea3e1aef15d":
                return [page("4339a9fc-328e-81a9-aec5-e1e7ba5d05cb", {
                    "Entry": ("title", "Need a new Publish time"), "Who": ("select", "Dot"), "For": ("select", "Production"),
                    "Type": ("select", None), "Status": ("select", "Open"), "Reply": ("rich_text", "Done, 6:40"),
                    "Details": ("rich_text", "x"), "Ref": ("rich_text", "vo_b8c98d5c1d03"),
                    "Card": ("relation", ["4339a9fc-328e-81c9-9bbe-c5bd04fdc022"])}),
                        page("gone", {"Entry": ("title", "old")}, archived=True)]
            return [page("4339a9fc-328e-81c9-9bbe-c5bd04fdc022", {
                "Name": ("title", "Two Back Lifts, Two Jobs"), "Publish decision": ("select", "Schedule"),
                "Publish time": ("date", "2026-12-11T18:40:00.000-05:00"), "Production status": ("select", "Scheduled")}),
                    page("4339a9fc-328e-819b-bd41-fcc69cb49403", {
                        "Name": ("title", "Stop laddering"), "Publish decision": ("select", "Bank"),
                        "Publish time": ("date", None)})]
        p = mock.patch("notion_api.query", query)
        p.start()
        self.addCleanup(p.stop)

    def test_rows_have_the_view_querys_shape(self):
        res = sync.read_views(self.cfg)
        self.assertEqual(res["log"], [{"Entry": "Need a new Publish time", "Details": "x", "For": "Production",
                                       "Ref": "vo_b8c98d5c1d03", "Reply": "Done, 6:40", "Status": "Open", "Type": None,
                                       "Who": "Dot", "Card": ["https://app.notion.com/p/4339a9fc328e81c99bbec5bd04fdc022"],
                                       "url": "https://app.notion.com/p/4339a9fc328e81a9aec5e1e7ba5d05cb"}])
        self.assertEqual(res["decisions"][0]["date:Publish time:start"], "2026-12-11T23:40:00.000Z",
                         "the same form the view query gave, so stored decision keys still match")
        self.assertIsNone(res["decisions"][1]["date:Publish time:start"])
        self.assertEqual(res["decisions"][0]["url"], "https://app.notion.com/p/4339a9fc328e81c99bbec5bd04fdc022")

    def test_the_same_filters_as_the_saved_views(self):
        sync.read_views(self.cfg)
        log, cal = self.queries
        self.assertEqual(log[1]["filter"], {"property": "Status", "select": {"equals": "Open"}})
        self.assertEqual(log[1]["sorts"], [{"timestamp": "created_time", "direction": "ascending"}])
        self.assertEqual(cal[1]["filter"], {"property": "Publish decision", "select": {"is_not_empty": True}})

    def test_dates(self):
        self.assertEqual(sync.utc_z("2026-12-11T19:15:00.000-05:00"), "2026-12-12T00:15:00.000Z")
        self.assertEqual(sync.utc_z("2026-12-12T00:15:00.000Z"), "2026-12-12T00:15:00.000Z")
        self.assertEqual(sync.utc_z("2026-12-12"), "2026-12-12")

    def test_an_api_failure_falls_back_to_the_claude_read(self):
        d = Path(tempfile.mkdtemp())
        cfg = dict(self.cfg, data=d)
        cfg["notion"]["log"] = "collection://x"
        con = sqlite3.connect(d / "studio.db")
        with mock.patch("sync.read_views", side_effect=RuntimeError("API down")), \
                mock.patch("sync.run_claude", return_value='{"log": [], "decisions": []}') as rc:
            sync.inbox(cfg, con, {})
        rc.assert_called_once()


class WritesByCode(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = {"data": self.d, "notion": {"log": "collection://x", "log_open_view": LOG_VIEW}}
        self.created, self.written, self.fail = [], [], set()
        schema = {"Entry": "title", "Who": "select", "For": "select", "Type": "select", "Status": "select",
                  "Details": "rich_text", "Ref": "rich_text", "Card": "relation", "Reply": "rich_text"}

        def get(cfg, path, body=None):
            if path.startswith("databases/"):
                return {"properties": {k: {"type": v} for k, v in schema.items()}}
            return {"properties": {"Status": {"type": "select"}, "Reply": {"type": "rich_text"},
                                   "Production status": {"type": "select"}, "Footage or edit": {"type": "url"}}}

        def write(cfg, path, body, method="PATCH"):
            if any(k in self.fail for k in body["properties"]):
                raise RuntimeError("refused")
            self.written.append((path, body))

        for target, new in (("notion_api.get", get), ("notion_api.write", write),
                            ("notion_api.create_page", lambda cfg, db, props, paragraphs=None:
                             self.created.append((db, props)) or {"url": "u"})):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        self.box = self.d / "outbox.jsonl"
        self.box.write_text("".join(json.dumps(x) + "\n" for x in [
            {"at": "t", "ref": "vo_1", "type": "Held", "entry": "Held: X", "details": "why", "card": PAGE,
             "status": "Open", "for": "Dot", "prod_status": "Held"},
            {"update": "https://app.notion.com/p/4339a9fc328e81a9aec5e1e7ba5d05cb",
             "props": {"Status": "Done", "Reply": "Production: done"}}]))

    def test_everything_goes_by_api_and_no_model_is_called(self):
        with mock.patch("sync.run_claude") as rc:
            sync.flush(self.cfg)
        rc.assert_not_called()
        self.assertEqual(self.box.read_text(), "")
        db, props = self.created[0]
        self.assertEqual(db, "4309a9fc328e81759b52eea3e1aef15d")
        self.assertEqual(props["Who"], {"select": {"name": "Production"}})
        self.assertEqual(props["Card"], {"relation": [{"id": "4339a9fc328e81ca8e2efe0ea29773a5"}]})
        self.assertEqual(props["Entry"]["title"][0]["text"]["content"], "Held: X")
        paths = [p for p, _ in self.written]
        self.assertIn("pages/4339a9fc328e81a9aec5e1e7ba5d05cb", paths)
        self.assertIn(("pages/4339a9fc328e81ca8e2efe0ea29773a5",
                       {"properties": {"Production status": {"select": {"name": "Held"}}}}), self.written)
        sent = [json.loads(x) for x in (self.d / "outbox-sent.jsonl").read_text().splitlines()]
        self.assertEqual(len(sent), 3)

    def test_what_the_api_refuses_goes_to_the_claude_write_once(self):
        self.fail = {"Reply"}
        with mock.patch("sync.run_claude", return_value='{"created": 0, "updated": 1, "errors": []}') as rc:
            sync.flush(self.cfg)
        rc.assert_called_once()
        prompt = rc.call_args.args[0]
        self.assertIn("Production: done", prompt)
        self.assertNotIn("Held: X", prompt, "the row already created is never sent twice")
        self.assertEqual(len(self.created), 1)

    def test_a_second_flush_sends_nothing_again(self):
        sync.flush(self.cfg)
        sync.flush(self.cfg)
        self.assertEqual(len(self.created), 1)


class PlannerTimer(unittest.TestCase):
    CFG = {"metricool": {"timezone": "America/New_York"}}

    def snap(self, date, status="PENDING", draft=False):
        return {"u1": {"date": date, "draft": draft, "networks": {"tiktok": {"status": status}}}}

    def test_quiet_hourly_busy_every_15(self):
        at = datetime(2026, 12, 11, 18, 30)
        self.assertEqual(sync.metricool_every(self.CFG, self.snap("2026-12-11T18:40:00"), at), 15)
        self.assertEqual(sync.metricool_every(self.CFG, self.snap("2026-12-11T17:30:00"), at), 15, "just went out")
        self.assertEqual(sync.metricool_every(self.CFG, self.snap("2026-12-12T09:00:00"), at), 60)
        self.assertEqual(sync.metricool_every(self.CFG, self.snap("2026-12-11T18:40:00", "PUBLISHED"), at), 60)
        self.assertEqual(sync.metricool_every(self.CFG, self.snap("2026-12-11T18:40:00", draft=True), at), 60)
        self.assertEqual(sync.metricool_every(self.CFG, {}, at), 15, "no snapshot yet")


class DecisionsAreSaved(unittest.TestCase):
    def test_a_bank_is_kept_after_the_sync(self):
        d = Path(tempfile.mkdtemp())
        con = sqlite3.connect(d / "studio.db")
        script.table(con)
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        con.execute("insert into scripts values ('src_a#c3', 8, 'pending', ?, '{}', '', 't', '')", (PAGE,))
        con.commit()
        con.close()
        cfg = {"data": d, "name": "t", "notion": {"log": "collection://x", "log_open_view": LOG_VIEW,
                                                   "decisions_view": CAL_VIEW}}
        dec = {"log": [], "decisions": [{"Name": "Pump", "Publish decision": "Bank", "date:Publish time:start": None,
                                         "url": PAGE}]}
        for _ in range(2):
            with mock.patch("sync.pipeline", lambda name: cfg), mock.patch("sync.read_views", lambda c: dec), \
                    mock.patch("sync.flush", lambda c: None), \
                    mock.patch("sys.argv", ["sync.py", "t", "--force"]):
                sync.main()
        con = sqlite3.connect(d / "studio.db")
        self.assertEqual(con.execute("select status from scripts").fetchone()[0], "held")
        rows = [json.loads(x) for x in (d / "outbox.jsonl").read_text().splitlines()]
        self.assertEqual([r["type"] for r in rows], ["Banked"], "banked once, not on every sync")


class DotRequestsInTheInbox(unittest.TestCase):
    """OF-014: a Dot request row is only recorded by the sync, never answered by a model; off, nothing changes."""

    def inbox(self, enabled):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_dot_requests import FakeNotion, config
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        cfg = config(Path(t.name).resolve(), enabled=enabled)
        cfg["alerts"], cfg["dashboard"] = {}, {}
        notion = FakeNotion()
        row = notion.add()
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        script.table(con)
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        model = mock.Mock(return_value='{"kind": "facts", "answer": "a"}')
        with mock.patch("notion_api.get", notion.get), mock.patch("sync.read_views",
                                                                 lambda c: {"log": [dict(row)], "decisions": []}), \
                mock.patch("sync.run_claude", model):
            sync.inbox(cfg, con, {})
        return cfg, model

    def test_enabled_records_without_a_model(self):
        cfg, model = self.inbox(True)
        model.assert_not_called()
        self.assertTrue((cfg["data"] / "dot-requests.db").exists())
        self.assertFalse((cfg["data"] / "outbox.jsonl").exists())

    def test_off_answers_as_before(self):
        cfg, model = self.inbox(False)
        model.assert_called_once()
        self.assertFalse((cfg["data"] / "dot-requests.db").exists())


if __name__ == "__main__":
    unittest.main()
