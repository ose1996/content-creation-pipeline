"""Blocked reporting (production says what it can't do, and why, on the card and in the log) and the pull-up fixes:
clips a card rules out, and one continuous set over joined sets."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import logbook  # noqa: E402
import voiceover as vo  # noqa: E402

CARD = "https://app.notion.com/p/Pull-Ups-" + "a1b2c3d4" * 4


def cfg(tmp, reason_property="Blocked reason"):
    return {"data": Path(tmp), "notion": {"log": "x", "blocked": {"status": "Blocked", "reason_property": reason_property}},
            "people": {"creator": "Ose", "reviewer": "Dot"}}


def rows(c):
    p = c["data"] / "outbox.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


class CardNamedClips(unittest.TestCase):
    def test_a_clip_the_card_rules_out_isnt_named(self):
        text = ("The main shot source below supersedes IMG\\_0251 for this edit. [IMG\\_0279.MOV](x) is the only "
                "workout source. Leave IMG\\_0251 out. Newest moving opener: IMG_0285.MOV")
        self.assertEqual(vo.named_clips(text), ["IMG_0279", "IMG_0285"])
        for ruled_out in ("Use IMG_0279 instead of IMG_0251.", "Don't use IMG_0251.", "Drop the old IMG_0251 set.",
                          "IMG_0279, without IMG_0251.", "IMG_0279 replaces IMG_0251."):
            self.assertEqual(vo.named_clips(ruled_out), ["IMG_0279"] if "0279" in ruled_out else [], ruled_out)

    def test_a_named_clip_stays_named(self):
        self.assertEqual(vo.named_clips("Use IMG_0251 0:09–0:22, then IMG_0279."), ["IMG_0251", "IMG_0279"])


class OneContinuousSet(unittest.TestCase):
    OLD = ({"file": "IMG_0251.MOV"}, {"in": 11.2, "out": 22.0})   # 10.8 s
    NEW = ({"file": "IMG_0279.MOV"}, {"in": 12.0, "out": 44.0})   # 32 s

    def test_a_set_long_enough_is_used_alone(self):
        self.assertEqual(vo.one_set([self.OLD, self.NEW], 28.4), [self.NEW])

    def test_the_first_long_enough_set_wins(self):
        other = ({"file": "IMG_0300.MOV"}, {"in": 0.0, "out": 40.0})
        self.assertEqual(vo.one_set([self.NEW, other], 28.4), [self.NEW])

    def test_no_set_long_enough_keeps_them_all(self):
        self.assertEqual(vo.one_set([self.OLD, self.NEW], 40.0), [self.OLD, self.NEW])


class BlockedOnTheCard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c = cfg(self.tmp.name)
        p = mock.patch("notion_api.get", return_value={"properties": {"Production status": {
            "type": "select", "select": {"name": "Script posted"}}}})
        p.start()
        self.addCleanup(p.stop)

    def test_blocked_shows_on_the_card_with_its_reason_and_in_the_log(self):
        self.assertTrue(logbook.blocked(self.c, "vo_1", "Revision of v3 not made: Pull-Ups", "notes ask for X.",
                                        card=CARD, unblock="change the notes"))
        r = rows(self.c)[0]
        self.assertEqual((r["type"], r["status"], r["for"], r["prod_status"]), ("Blocked", "Open", "Dot", "Blocked"))
        self.assertIn("notes ask for X.", r["blocked_reason"])
        self.assertIn("To unblock: change the notes", r["blocked_reason"])
        self.assertEqual(logbook.status_props(self.c, r),
                         {"Production status": "Blocked", "Blocked reason": r["blocked_reason"]})

    def test_the_same_block_is_reported_once_and_a_new_reason_again(self):
        logbook.blocked(self.c, "vo_1", "Not rendered", "reason A", card=CARD)
        self.assertFalse(logbook.blocked(self.c, "vo_1", "Not rendered", "reason A", card=CARD))
        self.assertTrue(logbook.blocked(self.c, "vo_1", "Not rendered", "reason B", card=CARD))
        self.assertEqual(len(rows(self.c)), 2)

    def test_moving_on_clears_the_reason(self):
        logbook.blocked(self.c, "vo_1", "Not rendered", "reason A", card=CARD)
        logbook.emit(self.c, "vo_1", "Note", "v4 posted", card=CARD, prod_status="Script posted")
        r = rows(self.c)[-1]
        self.assertEqual(logbook.status_props(self.c, r), {"Production status": "Script posted", "Blocked reason": ""})
        self.assertFalse(logbook.is_blocked(self.c, "vo_1"))
        self.assertTrue(logbook.blocked(self.c, "vo_1", "Not rendered", "reason A", card=CARD), "a new block reports")

    def test_without_a_reason_property_only_the_status_is_set(self):
        c = cfg(self.tmp.name, reason_property="")
        logbook.blocked(c, "vo_2", "Not rendered", "why", card=CARD)
        self.assertEqual(logbook.status_props(c, rows(c)[-1]), {"Production status": "Blocked"})

    def test_no_card_only_the_log(self):
        logbook.blocked(self.c, "sync", "Stuck: the sync", "limit reached")
        r = rows(self.c)[-1]
        self.assertEqual((r["type"], r["prod_status"]), ("Blocked", None))


class TroubleBecomesBlocked(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c = cfg(self.tmp.name)
        p = mock.patch("notion_api.get", return_value={"properties": {"Production status": {
            "type": "select", "select": {"name": "Script posted"}}}})
        p.start()
        self.addCleanup(p.stop)

    def age(self, minutes):
        st = json.loads((self.c["data"] / "trouble.json").read_text())
        for rec in st.values():
            rec["first"] = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        (self.c["data"] / "trouble.json").write_text(json.dumps(st))

    def test_quiet_while_it_retries_then_reported_once(self):
        for _ in range(3):
            self.assertFalse(logbook.trouble(self.c, "src_1#c1", "reading the card", "timeout", card=CARD))
        self.age(31)
        self.assertTrue(logbook.trouble(self.c, "src_1#c1", "reading the card", "timeout", card=CARD))
        self.assertFalse(logbook.trouble(self.c, "src_1#c1", "reading the card", "timeout", card=CARD))
        r = rows(self.c)
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]["type"], r[0]["entry"], r[0]["prod_status"]), ("Blocked", "Stuck: reading the card", "Blocked"))
        self.assertIn("timeout", r[0]["details"])

    def test_cleared_puts_the_card_back(self):
        for _ in range(3):
            logbook.trouble(self.c, "src_1#c1", "reading the card", "timeout", card=CARD)
        self.age(31)
        logbook.trouble(self.c, "src_1#c1", "reading the card", "timeout", card=CARD)
        logbook.trouble_cleared(self.c, "src_1#c1", "reading the card")
        r = rows(self.c)[-1]
        self.assertEqual((r["entry"], r["prod_status"], r["blocked_reason"]), ("Unblocked: reading the card", "Script posted", ""))
        self.assertFalse(logbook.is_blocked(self.c, "src_1#c1"))

    def test_a_passing_failure_never_reports(self):
        logbook.trouble(self.c, "metricool", "reading the Metricool planner", "x")
        logbook.trouble_cleared(self.c, "metricool", "reading the Metricool planner")
        self.assertEqual(rows(self.c), [])


if __name__ == "__main__":
    unittest.main()
