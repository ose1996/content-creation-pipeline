"""OF-018 B: the reviewer contact for production notices. Synthetic records in temporary directories; Notion and the
model are replaced, so nothing leaves the machine."""
import contextlib
import copy
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import logbook  # noqa: E402
import notion_api  # noqa: E402
import status  # noqa: E402
import sync  # noqa: E402
import watcher_health  # noqa: E402

LOG = "a" * 32
ROW = "b" * 32
SCHEMA = {"Entry": "title", "Who": "select", "For": "select", "Type": "select", "Status": "select",
          "Details": "rich_text", "Ref": "rich_text", "Card": "relation"}


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name).resolve()
        self.cfg = {"name": "t", "data": self.dir, "env": {}, "people": {"creator": "Sam", "reviewer": "Dot"},
                    "notion": {"log": "collection://x", "log_open_view": f"https://app.notion.com/p/{LOG}?v=1"},
                    "production_contact": {"enabled": True}, "dashboard": {"enabled": True}}

    def box(self):
        p = self.dir / "outbox.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def route_files(self):
        return [json.loads(p.read_text()) for p in (self.dir / logbook.ROUTES).glob("*.json")]

    def notice(self, cls="operational", entry="Recording waiting", details="It waits for its card.", **kw):
        kw.setdefault("status", "Open")
        kw.setdefault("for_", "creator")
        logbook.emit(self.cfg, "vo_1a", "Question", entry, details, contact_class=cls, **kw)
        return self.box()[-1]


class Routing(Case):
    def test_disabled_is_unchanged(self):
        self.cfg["production_contact"] = {"enabled": False}
        a, b = self.notice(), self.notice(cls=None)
        self.assertEqual({k: v for k, v in a.items() if k != "at"}, {k: v for k, v in b.items() if k != "at"})
        self.assertEqual(a["for"], "Sam")
        self.assertNotIn("op", a)
        self.assertFalse((self.dir / logbook.ROUTES).exists())

    def test_routed_classes_record_their_route(self):
        for cls in ("operational", "technical", "owner-relay"):
            row = self.notice(cls)
            self.assertEqual((row["for"], row["contact"]), ("Dot", cls))
            rec = json.loads((self.dir / logbook.ROUTES / f"{row['op']}.json").read_text())
            self.assertEqual((rec["class"], rec["to"], rec["row"]), (cls, "Dot", None))
        self.assertEqual(logbook.routes(self.cfg), {})  # unbound: unclassified

    def test_direct_notices(self):
        for kw in ({"cls": "protected"}, {"cls": None}, {"cls": "urgent"}, {"status": "Done"}, {"for_": "Everyone"},
                   {"details": "Claude is not logged in; run setup-token."}, {"details": "Notion API 401 on pages"},
                   {"entry": "A safety problem"}):
            row = self.notice(**kw)
            self.assertNotEqual(row["for"], "Dot", kw)
            self.assertNotIn("contact", row)
        self.assertEqual(self.route_files(), [])

    def test_unusable_setup_stays_with_the_creator_and_warns_once(self):
        bad = [{"people": {"creator": "Sam"}}, {"people": {"reviewer": "Dot"}},
               {"people": {"creator": "Sam", "reviewer": " s-a m "}},
               {"people": {"creator": "Sam", "reviewer": "Every-one"}},
               {"people": {"creator": "Sam", "reviewer": "Production"}},
               {"people": {"creator": "Sam", "reviewer": "A,B"}},
               {"production_review": {"identities": {"reviewer": "nope"}}},
               {"production_review": {"identities": {"creator": "1" * 32, "reviewer": "11111111-1111-1111-1111-" + "1" * 12}}}]
        good = self.cfg["people"]
        for change in bad:
            self.cfg.pop("production_review", None)
            self.cfg.update({"people": good, **change})
            self.assertTrue(logbook.contact(self.cfg)["problem"], change)
            with contextlib.redirect_stdout(io.StringIO()):
                first, second = self.notice(), self.notice()
            self.assertNotIn("contact", first)
            self.assertNotIn("contact", second)
        (self.dir / ".contact-warning").unlink()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.notice(), self.notice()
        self.assertEqual(out.getvalue().count("WARNING"), 1)

    def test_only_the_contact_differs_so_nothing_is_approved(self):
        rows = []
        for on in (False, True):
            self.cfg["production_contact"] = {"enabled": on}
            (self.dir / "blocked.json").unlink(missing_ok=True)
            logbook.blocked(self.cfg, "vo_1a", "Plan not posted", "a card fix", for_="creator",
                            contact_class="operational")
            rows.append({k: v for k, v in self.box()[-1].items() if k not in ("at", "for", "contact", "op")})
        self.assertEqual(rows[0], rows[1])

    def test_switch_or_reviewer_change_repeats_nothing(self):
        def block():
            return logbook.blocked(self.cfg, "vo_1a", "Stuck", "same reason", for_="creator", contact_class="technical")
        self.assertTrue(block())
        self.cfg["people"] = {"creator": "Sam", "reviewer": "Kit"}
        self.assertFalse(block())
        self.cfg["production_contact"] = {"enabled": False}
        self.assertFalse(block())
        self.assertEqual(len(self.box()), 1)

    def test_a_route_record_failure_neither_stops_nor_repeats_the_notice(self):
        with mock.patch.object(logbook, "_write_route", side_effect=OSError), \
                contextlib.redirect_stdout(io.StringIO()):
            self.notice()
        self.assertEqual((len(self.box()), self.box()[0]["for"]), (1, "Dot"))
        self.assertEqual(logbook.routes(self.cfg), {})


ONE, TWO = "abcdef12-" + "3456-7890-abcd-ef1234567890", "1" * 32  # synthetic


class SharedAccount(Case):
    def setUp(self):
        super().setUp()
        self.cfg["production_contact"] = {"enabled": True, "shared_account_roles": True}
        self.cfg["production_review"] = {"enabled": True, "supervised_mcp": True, "package_writes": False,
                                         "delegated_final_signoff": True, "delegated_final_signoff_profile": "t",
                                         "identities": {"creator": ONE, "reviewer": ONE.replace("-", "").upper()}}

    def direct(self, what):
        (self.dir / ".contact-warning").unlink(missing_ok=True)
        with contextlib.redirect_stdout(io.StringIO()):
            row = self.notice()
        self.assertEqual((row["for"], row.get("contact")), (self.cfg["people"]["creator"], None), what)
        self.assertTrue(logbook.contact(self.cfg)["problem"], what)

    def test_one_identity_routes_only_with_the_switch_and_a_valid_delegation(self):
        self.assertIsNone(logbook.contact(self.cfg)["problem"])
        self.assertEqual(self.notice()["for"], "Dot")
        for flag in (False, 1, "true", None):
            self.cfg["production_contact"]["shared_account_roles"] = flag
            self.direct(flag)
        del self.cfg["production_contact"]["shared_account_roles"]
        self.direct("absent")

    def test_an_invalid_delegation_or_label_stays_direct(self):
        good = copy.deepcopy(self.cfg)
        for key, value in (("delegated_final_signoff_profile", "T"), ("delegated_final_signoff", False),
                           ("delegated_final_signoff", "true"), ("package_writes", True), ("enabled", False),
                           ("supervised_mcp", False)):
            self.cfg["production_review"] = dict(good["production_review"], **{key: value})
            self.direct((key, value))
        self.cfg["production_review"] = good["production_review"]
        for label in (" s A-m ", ""):
            self.cfg["people"] = {"creator": "Sam", "reviewer": label}
            self.direct(label)

    def test_missing_or_malformed_review_and_identities_stay_direct(self):
        good = self.cfg["production_review"]
        for review in (None, "x", [], {}, dict(good, identities=None), dict(good, identities="x"),
                       dict(good, identities={}), dict(good, identities={"creator": ONE}),
                       dict(good, identities={"creator": ONE, "reviewer": "nope"})):
            self.cfg["production_review"] = review
            self.direct(review)
        del self.cfg["production_review"]
        self.direct("absent")

    def test_two_identities_route_the_same_whatever_the_switch(self):
        self.cfg["production_review"] = {"identities": {"creator": ONE, "reviewer": TWO}}
        for flag in (None, False, True):
            self.cfg["production_contact"]["shared_account_roles"] = flag
            self.assertEqual(self.notice()["for"], "Dot", flag)

    def test_reserved_notices_stay_with_the_creator(self):
        for kw in ({"cls": "protected"}, {"cls": None}, {"details": "Sign-in failed."}):
            self.assertEqual(self.notice(**kw)["for"], "Sam", kw)

    def test_only_the_recorded_label_proves_a_row(self):
        op = self.notice("technical")["op"]
        logbook.bind_route(self.cfg, op, [{"id": ROW}])
        row = person(Who="Production", For="Dot", Ref="vo_1a", Details=f"x\n[log {op}]")
        watcher_health.decisions(self.cfg, [row])
        self.assertIn(ROW, watcher_health.snapshot(self.cfg)["contacts"])
        watcher_health.decisions(self.cfg, [{**row, "For": "Sam"}])
        self.assertNotIn("contacts", watcher_health.snapshot(self.cfg))
        path = self.dir / logbook.ROUTES / f"{op}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "to": "Sam"}))  # and the reverse
        watcher_health.decisions(self.cfg, [row])
        self.assertNotIn("contacts", watcher_health.snapshot(self.cfg))


class Sending(Case):
    def setUp(self):
        super().setUp()
        self.stored, self.creates, self.lose, self.find_fails = [], 0, False, False
        self.schema = dict(SCHEMA)
        fakes = {"get": lambda cfg, path, *a: {"properties": {k: {"type": v} for k, v in self.schema.items()}},
                 "query": self.query, "create_page": self.create}
        for name, fake in fakes.items():
            p = mock.patch.object(notion_api, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.model = mock.patch.object(sync, "run_claude", return_value='{"created": 9, "updated": 0}').start()
        self.addCleanup(mock.patch.stopall)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def query(self, cfg, database, body):
        if self.find_fails:
            raise OSError("timed out")
        mark = body["filter"]["rich_text"]["contains"]
        return [{"id": pid} for pid, text in self.stored if mark in text]

    def create(self, cfg, database, props):
        self.creates += 1
        text = "".join(x["text"]["content"] for x in props["Details"]["rich_text"])
        if self.lose != "before":
            self.stored.append((f"{self.creates:032x}", text))
        if self.lose:
            raise OSError("timed out")

    def test_created_row_is_bound_by_readback(self):
        op = self.notice()["op"]
        sync.flush(self.cfg)
        self.assertEqual(self.creates, 1)
        self.assertEqual(logbook.routes(self.cfg)[f"{1:032x}"]["op"], op)

    def test_lost_confirmation_is_found_and_never_repeated_or_given_to_the_model(self):
        self.notice()
        self.lose = "after"
        sync.flush(self.cfg)
        self.model.assert_not_called()
        self.lose = False
        sync.flush(self.cfg)
        self.assertEqual((self.creates, len(self.stored)), (1, 1))
        self.assertEqual(len(logbook.routes(self.cfg)), 1)
        self.assertNotIn("vo_1a", [x.get("ref") for x in self.box()])

    def test_not_found_is_read_back_then_created_once(self):
        self.notice()
        self.lose = "before"
        sync.flush(self.cfg)
        self.model.assert_not_called()
        self.lose = False
        sync.flush(self.cfg)
        self.assertEqual((self.creates, len(self.stored)), (2, 1))

    def test_one_pass_keeps_the_same_rule(self):
        self.cfg["production_review"] = {"enabled": True}
        self.notice()
        self.lose = "after"
        sync.flush(self.cfg)
        self.lose = False
        sync.flush(self.cfg)
        self.assertEqual(len([1 for _, t in self.stored if "waits for its card" in t]), 1)
        self.model.assert_not_called()

    def test_a_refusal_before_sending_uses_the_model_write_marked(self):
        self.schema.pop("Ref")
        op = self.notice()["op"]
        sync.flush(self.cfg)
        self.assertEqual(self.creates, 0)
        self.assertIn(f"[log {op}]", self.model.call_args[0][0])
        self.assertEqual(self.box(), [])
        self.assertEqual(logbook.routes(self.cfg), {})

    def test_failed_binding_or_corrupt_record_is_unclassified_and_sent_once(self):
        self.notice()
        self.find_fails = True
        sync.flush(self.cfg)
        self.assertEqual((self.creates, self.box(), logbook.routes(self.cfg)), (1, [], {}))
        self.find_fails = False
        op = self.notice(entry="Another")["op"]
        (self.dir / logbook.ROUTES / f"{op}.json").write_text("{not json")
        sync.flush(self.cfg)
        self.assertEqual((self.creates, logbook.routes(self.cfg)), (2, {}))

    def test_an_unproven_model_write_is_never_repeated(self):
        for outcome in ({"return_value": '{"created": 0}'}, {"side_effect": RuntimeError("timed out")}):
            (self.dir / "outbox.jsonl").unlink(missing_ok=True)
            self.model.reset_mock(return_value=True, side_effect=True)
            self.model.configure_mock(**outcome)
            self.schema = {k: v for k, v in SCHEMA.items() if k != "Ref"}  # the API refuses first: the model write
            op = self.notice()["op"]
            with contextlib.suppress(RuntimeError):
                sync.flush(self.cfg)
            with mock.patch.object(notion_api, "get", side_effect=OSError("no schema")):
                sync.flush(self.cfg)
            sync.flush(self.cfg)  # refused again
            self.schema = dict(SCHEMA)
            sync.flush(self.cfg)  # readable, and not found
            self.assertEqual((self.model.call_count, self.creates, len(self.box())), (1, 0, 1))
            self.stored.append(("f" * 32, f"[log {op}]"))
            sync.flush(self.cfg)
            self.assertEqual((self.model.call_count, self.creates, self.box()), (1, 0, []))


def person(**kw):
    return {"url": f"https://app.notion.com/p/{ROW}", "Who": "Sam", "For": "Production", "Type": "Question",
            "Status": "Open", "Entry": "Make a new version", "Details": "", "Ref": "", "Reply": None, **kw}


class Inbox(Case):
    def setUp(self):
        super().setUp()
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.execute("create table scripts (source_id, version, status, page_url, plan, note, updated_at)")
        self.con.execute("create table sources (id)")
        self.con.execute("create table publish (source_id, status, meta)")
        mock.patch.object(sync, "records", return_value="{}").start()
        self.addCleanup(mock.patch.stopall)

    def inbox(self, row, kind=None, decision_for=None):
        answer = json.dumps({"kind": kind, "answer": "Facts.", "why": "no step does that", "unblock": "",
                             "decision_for": decision_for})
        with mock.patch.object(sync, "read_views", return_value={"log": [copy.deepcopy(row)], "decisions": []}), \
                mock.patch.object(sync, "run_claude", return_value=answer), contextlib.redirect_stdout(io.StringIO()):
            sync.inbox(self.cfg, self.con, {})
        return [x for x in self.box() if x.get("update") == row["url"]]


class Answers(Inbox):
    def test_unresolved_creator_questions_go_to_the_reviewer_without_looping(self):
        for kind in ("request", "blocked"):
            (self.dir / "outbox.jsonl").unlink(missing_ok=True)
            got = self.inbox(person(), kind)
            self.assertEqual([x["props"]["For"] for x in got], ["Dot"], kind)
            self.assertNotIn("Production", [x.get("for") for x in self.box()])
            count = len(self.box())
            self.inbox(person(), kind)  # still unsent: not answered again
            self.assertEqual(len(self.box()), count)
        self.assertEqual([x["for"] for x in self.box() if "update" not in x], ["Dot"])
        self.assertEqual([x for x in [person(For="Dot")] if x["For"] in ("Production", "Everyone")], [])

    def test_decisions_safety_and_the_reviewers_own_question_are_unchanged(self):
        cases = [(person(), "decision", "Sam", "Sam"), (person(Who="Dot"), "unknown", None, "Sam"),
                 (person(Entry="Is my account password safe?"), "request", None, "Sam")]
        for row, kind, who, expected in cases:
            (self.dir / "outbox.jsonl").unlink(missing_ok=True)
            self.assertEqual([x["props"]["For"] for x in self.inbox(row, kind, who)], [expected], kind)

    def test_a_reviewers_reply_is_no_signoff_and_is_consumed_once(self):
        row = person(Who="Production", For="Dot", Ref="vo_1a", Reply="Approved. Sam signed off, release it.")
        before = self.con.total_changes
        got = self.inbox(row)
        self.inbox(row)
        self.assertEqual(len(self.box()), 1)
        self.assertEqual(set(got[0]["props"]), {"Status", "Reply"})
        self.assertIn("Noted.", got[0]["props"]["Reply"])
        self.assertEqual(self.con.total_changes, before)


class OwnerRelay(Inbox):
    def relay(self, **kw):
        op = self.notice("owner-relay")["op"]
        (self.dir / "outbox.jsonl").unlink()
        return person(**{"Who": "Production", "For": "Dot", "Ref": "vo_1a", "Reply": "I'll ask",
                         "Details": f"Say what to do.\n[log {op}]", **kw}), op

    def test_a_reply_neither_closes_nor_is_used(self):
        row, op = self.relay()
        self.assertEqual(self.inbox(row), [])  # unbound: told by its marker
        logbook.bind_route(self.cfg, op, [{"id": ROW}])
        self.assertEqual(self.inbox({**row, "Details": ""}), [])  # bound: told by its row
        (self.dir / logbook.ROUTES / f"{op}.json").write_text("{")
        self.assertEqual(self.inbox(row), [])
        self.cfg["production_contact"] = {"enabled": False}
        self.assertEqual(self.inbox(row), [])

    def test_a_lost_record_and_a_reassigned_row_stay_open_with_the_old_reply(self):
        routed = self.notice("owner-relay", details="d" * 3000)
        self.assertLessEqual(len(routed["details"]), 1900)
        self.assertEqual(routed["details"].splitlines()[-1], logbook.OWNER_MARK)
        (self.dir / "outbox.jsonl").unlink()
        (self.dir / logbook.ROUTES / f"{routed['op']}.json").unlink()
        details = f"{routed['details']}\n[log {routed['op']}]"
        for who, text in (("Dot", details), ("Sam", details), ("Sam", details.replace("[", "\\[").replace("]", "\\]"))):
            row = person(Who="Production", For=who, Ref="vo_1a", Reply="I'll ask", Details=text)
            self.assertEqual(self.inbox(row), [], (who, text[-80:]))

    def test_a_recorded_relay_stays_open_after_reassignment(self):
        row, _ = self.relay(For="Sam")
        self.assertEqual(self.inbox(row), [])

    def test_only_a_relay_is_marked(self):
        for cls in ("operational", "technical", None):
            self.assertNotIn(logbook.OWNER_MARK, self.notice(cls)["details"])

    def test_unrecorded_it_goes_to_the_creator(self):
        with mock.patch.object(logbook, "_write_route", side_effect=OSError), \
                contextlib.redirect_stdout(io.StringIO()):
            row = self.notice("owner-relay")
        self.assertEqual((row["for"], row.get("contact"), row.get("op")), ("Sam", None, None))


class SharedOwnerRelay(Inbox):
    def test_a_generic_reply_leaves_the_relay_open(self):
        self.cfg["production_contact"] = {"enabled": True, "shared_account_roles": True}
        self.cfg["production_review"] = {"enabled": True, "supervised_mcp": True, "package_writes": False,
                                         "delegated_final_signoff": True, "delegated_final_signoff_profile": "t",
                                         "identities": {"creator": ONE, "reviewer": ONE}}
        row = self.notice("owner-relay")
        self.assertEqual(row["for"], "Dot")
        (self.dir / "outbox.jsonl").unlink()
        reply = person(Who="Production", For="Dot", Ref="vo_1a", Reply="Done, approved.",
                       Details=f"{row['details']}\n[log {row['op']}]")
        self.assertEqual(self.inbox(reply), [])


class Unanswered(Inbox):
    def answered(self, row, kind="unknown"):
        (self.dir / "outbox.jsonl").unlink(missing_ok=True)
        return self.inbox(row, kind)[0]["props"]["For"]

    def test_off_keeps_the_old_contact_and_on_keeps_protected_text_direct(self):
        long = person(Details="a" * 3000 + " I can't sign in on my device")
        self.assertEqual(self.answered(person()), "Dot")
        for kind in ("unknown", "request", "blocked"):
            self.assertEqual(self.answered(long, kind), "Sam", kind)
            self.assertNotIn("contact", json.dumps(self.box()))
        self.cfg["production_contact"] = {"enabled": False}
        self.assertEqual(self.answered(long), "Dot")

    def test_unusable_setup_goes_to_the_creator_visibly_and_never_to_production(self):
        self.cfg["people"] = {"creator": "Sam", "reviewer": "Production"}
        for kind in ("unknown", "request", "blocked"):
            (self.dir / ".contact-warning").unlink(missing_ok=True)
            self.assertEqual(self.answered(person(), kind), "Sam", kind)
            self.assertTrue((self.dir / ".contact-warning").exists(), kind)

    def test_a_long_notice_is_checked_whole(self):
        self.assertEqual(self.notice(details="a" * 3000 + " password")["for"], "Sam")


class ModelDecisions(Inbox):
    def decided(self, row, decision_for):
        (self.dir / "outbox.jsonl").unlink(missing_ok=True)
        return self.inbox(row, "decision", decision_for)[0]["props"]["For"]

    def test_protected_text_goes_to_the_creator_whatever_the_label(self):
        row = person(Details="a" * 3000 + " my password stopped working")
        for label in ("Dot", None, "Sam"):
            self.assertEqual(self.decided(row, label), "Sam", label)
        self.cfg["production_contact"] = {"enabled": False}
        self.assertEqual(self.decided(row, "Dot"), "Dot")

    def test_an_unusable_setup_goes_to_the_creator(self):
        for reviewer in ("Production", " s-a-m "):
            self.cfg["people"] = {"creator": "Sam", "reviewer": reviewer}
            for label in (reviewer, None):
                self.assertEqual(self.decided(person(), label), "Sam", (reviewer, label))
        self.assertTrue((self.dir / ".contact-warning").exists())

    def test_a_usable_setup_keeps_the_labelled_contact(self):
        self.assertEqual((self.decided(person(), "Sam"), self.decided(person(), "Dot")), ("Sam", "Dot"))


class Board(Case):
    def rows(self, *pairs):
        recs = {p.stem + "0" * 20: json.loads(p.read_text()) for p in (self.dir / logbook.ROUTES).glob("*.json")}
        return [{"url": f"https://app.notion.com/p/{pid}", "For": who, "Status": "Open", "Entry": who,
                 "Who": "Production", "Ref": "vo_1a", "Details": f"x\n[log {(recs.get(pid) or {}).get('op')}]"}
                for pid, who in pairs]

    def test_changed_or_malformed_proof_is_unclassified(self):
        pid = self.bound("technical")
        good = self.rows((pid, "Dot"))[0]
        for change in ({"Who": "Sam"}, {"Who": None}, {"For": "Kit"}, {"Ref": "vo_2b"}, {"Details": "x"},
                       {"Status": None}):
            watcher_health.decisions(self.cfg, [{**good, **change}])
            self.assertNotIn("contacts", watcher_health.snapshot(self.cfg), change)
        path = self.dir / logbook.ROUTES / f"{pid[:12]}.json"
        rec = json.loads(path.read_text())
        for change in ({"to": " "}, {"ref": ""}, {"ref": None}, {"at": "yesterday"}, {"row": "b"}, {"op": "0" * 12}):
            path.write_text(json.dumps({**rec, **change}))
            self.assertEqual(logbook.routes(self.cfg), {}, change)

    def bound(self, cls):
        op = self.notice(cls)["op"]
        pid = op + "0" * 20
        logbook.bind_route(self.cfg, op, [{"id": pid}])
        return pid

    def board(self):
        b = status.board(self.cfg, [], [], time.time())
        return {x["id"]: x for x in b["items"]}

    def test_classes_and_unclassified_rows(self):
        owner, follow, tech = (self.bound(c) for c in ("owner-relay", "operational", "technical"))
        legacy, unbound = "c" * 32, "d" * 32
        watcher_health.decisions(self.cfg, self.rows((owner, "Dot"), (follow, "Dot"), (tech, "Dot"), (legacy, "Sam"),
                                                     (unbound, "Dot")))
        items = self.board()
        self.assertTrue(items["contact-" + owner]["title"].startswith("Owner decision to relay"))
        self.assertTrue(items["contact-" + follow]["title"].startswith("Reviewer follow-up"))
        self.assertEqual(items["contact-" + tech]["owner"], "Technical queue")
        self.assertIn("unclassified", items["decision-" + legacy]["next"])
        self.assertNotIn("contact-" + unbound, items)
        self.cfg["production_contact"] = {"enabled": False}
        items = self.board()
        self.assertEqual(items["decision-" + legacy]["next"], "decide in the Production log")
        self.assertFalse([k for k in items if k.startswith("contact")])

    def test_one_warning_item_for_an_unusable_setup_and_no_log_row(self):
        self.cfg["people"] = {"creator": "Sam", "reviewer": "Sam"}
        self.assertIn("contact-config", self.board())
        self.assertEqual(self.box(), [])


# ---------- resolved holds ----------

NOW = datetime(2026, 1, 2, tzinfo=timezone.utc).timestamp()
CARD, AUTHOR, OTHER = "e" * 32, "1" * 32, "f" * 32


class Holds(Case):
    def setUp(self):
        super().setUp()
        self.cfg["production_contact"] = {"resolve_holds": True}
        op, then = "0123456789ab", "2026-01-01T00:00:00+00:00"
        details = f"Render failed.\n[log {op}]"
        self.hold = {"op": op, "row": ROW, "database": LOG, "kind": "voiceover-qa", "source": "vo_1a", "card": CARD,
                     "issue": "voiceover-qa:vo_1a:v1", "version": 1, "type": "Blocked", "for": "Dot", "at": then,
                     "created_at": then, "edited_at": then, "author": AUTHOR,
                     "content_sha256": logbook.hold_digest("Held", details)}
        self.pub = {"source": "vo_1a", "card": CARD, "resolves": "voiceover-qa:vo_1a:v1", "version": 2,
                    "render_version": 2, "verified_at": "2026-01-01T12:00:00+00:00", "intended": ["tiktok", "youtube"],
                    "platform_ids": {"tiktok": "1", "youtube": "a-B_2"}}
        self.row = {"id": ROW, "database": LOG, "status": "Open", "who": "Production", "type": "Blocked", "for": "Dot",
                    "ref": "vo_1a", "card": [CARD], "entry": "Held", "details": details, "reply": "", "comments": [],
                    "created_by": AUTHOR, "created_at": then, "edited_by": AUTHOR, "edited_at": then,
                    "read_at": "2026-01-01T23:59:30+00:00"}

    def why(self, hold=(), pub=(), row=(), outbox=()):
        return logbook.hold_ineligible(self.cfg, {**self.hold, **dict(hold)}, {**self.pub, **dict(pub)},
                                       {**self.row, **dict(row)}, None if outbox is None else list(outbox), NOW)

    def test_eligible_only_with_every_proof_and_writes_nothing(self):
        self.assertIsNone(self.why())
        self.assertIsNone(self.why(outbox=[{"ref": "vo_2b", "card": OTHER}]))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_off_by_default_and_independent_of_routing(self):
        self.cfg["production_contact"] = {"enabled": True}
        self.assertIsNotNone(self.why())

    def test_wrong_or_changed_proof_is_ineligible(self):
        later = "2026-01-01T00:01:00+00:00"
        cases = [{"row": {k: v}} for k, v in (
            ("reply", "leave it"), ("comments", ["x"]), ("edited_at", later), ("created_at", later),
            ("edited_by", OTHER), ("created_by", OTHER), ("details", "changed"), ("status", "Done"), ("who", "Sam"),
            ("database", OTHER), ("id", OTHER), ("ref", "vo_2b"), ("type", "Held"), ("for", "Sam"),
            ("card", [OTHER]), ("card", [CARD, OTHER]), ("card", []), ("card", CARD),
            ("read_at", "2026-01-01T00:00:00+00:00"))]
        cases += [{"pub": {k: v}} for k, v in (
            ("card", OTHER), ("source", "vo_2b"), ("version", 1), ("version", 0), ("render_version", 1),
            ("render_version", 2.0), ("render_version", True), ("resolves", None), ("resolves", "voiceover-qa:vo_1a:v2"),
            ("verified_at", "2025-12-31T00:00:00+00:00"))]
        cases += [{"hold": {k: v}} for k, v in (
            ("kind", "other"), ("source", "src_1a"), ("database", OTHER), ("issue", "qa-1"), ("type", "Question"),
            ("for", "Kit"), ("row", "b"), ("card", "https://app.notion.com/p/" + CARD), ("author", "u"),
            ("content_sha256", ""), ("op", "xyz"))]
        for case in cases:
            self.assertIsNotNone(self.why(**case), case)

    def test_malformed_platforms_are_ineligible(self):
        for intended, ids in (("xy", {"x": "1", "y": "2"}), ([], {}), (["x"], {"x": "1"}),
                              (["tiktok", "tiktok"], {"tiktok": "1"}), (("tiktok",), {"tiktok": "1"}),
                              (["tiktok"], ["tiktok"]), (["tiktok"], "tiktok"), (["tiktok"], {"tiktok": 1}),
                              (["tiktok"], {"tiktok": " "}), (["tiktok"], {"tiktok": "a b"}),
                              (["tiktok", "youtube"], {"tiktok": "1"})):
            self.assertIsNotNone(self.why(pub={"intended": intended, "platform_ids": ids}), (intended, ids))

    def test_missing_evidence_is_ineligible(self):
        for name in ("hold", "pub", "row"):
            good = {"hold": self.hold, "pub": self.pub, "row": self.row}
            for field in good[name]:
                got = dict(good, **{name: {k: v for k, v in good[name].items() if k != field}})
                self.assertIsNotNone(logbook.hold_ineligible(self.cfg, got["hold"], got["pub"], got["row"], [], NOW),
                                     (name, field))

    def test_anything_pending_for_the_row_or_card_blocks(self):
        url = "https://app.notion.com/p/" + CARD
        for outbox in (None, [None], [{"ref": "vo_1a"}], [{"op": self.hold["op"]}], [{"update": ROW, "props": {}}],
                       [{"update": url, "props": {}}], [{"ref": "vo_2b", "card": url}],
                       [{"update": OTHER, "props": {"Card": [url]}}]):
            self.assertIsNotNone(self.why(outbox=outbox), outbox)


if __name__ == "__main__":
    unittest.main()
