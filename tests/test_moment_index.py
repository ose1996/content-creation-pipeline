"""Offline projections over synthetic step_find records. No video or account required."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import moment_index as index


def speech(cid, kind, a, b):
    return dict(id=cid, kind=kind, start=a, end=b, seen=dict(ok=True, media="sha256:abc", range=[a, b]))


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.checked = dict(n=1, reps=3, setup_at=1, end_at=4, continuous=True, in_frame=True)
        self.lift = dict(id="L1", kind="Lift", set=1, start=0, end=5, reaction=True)
        self.exchange = speech("L2", "Q&A", 5, 10)
        self.answer = speech("L3", "Insight", 10, 15)
        self.live = dict(sid="sid", duration_s=20, sets={"0": self.checked},
                         candidates=[self.lift, self.exchange, self.answer])
        self.manifest = dict(transcript=dict(words=[
            dict(start=5.5, end=6, w="Choosing weights?"),
            dict(start=7, end=8, w="um"), dict(start=8.5, end=9, w="Try ten."),
            dict(start=11, end=14, w="Start light.")]))

    def rows(self, *uses):
        return index.build(self.live, self.manifest, list(uses), "abc")

    def test_discovery_is_read_only_and_trim_mapping_is_precise(self):
        self.exchange["trims"] = [{"from": 6.5, "to": 8.125}]
        before = copy.deepcopy(self.live)
        rows = self.rows()
        self.assertEqual(before, self.live)
        self.assertEqual(rows, index.select(rows))
        self.assertEqual(index.search(rows, "a full set with a good reaction"), rows[:1])
        self.assertEqual(index.search(rows, "an actual exchange about picking weight"), rows[1:2])
        self.assertEqual(rows[1]["transcript"], "Choosing weights? Try ten.")
        self.assertEqual(rows[1]["mapping"][1], {"source": [8.125, 10], "cut": [1.5, 3.375]})
        self.assertEqual(rows[1]["words"][1]["w"], "um")

    def test_unresolved_never_selected(self):
        for change in (dict(start=6), dict(end=None), dict(references=[dict(start=5, end=11)]),
                       dict(seen=dict(ok=True, range=[5, 10], media="wrong")),
                       dict(trims=[{"from": 6, "to": 8.75}]), dict(trims=[{"from": -1, "to": 6}]),
                       dict(evidence=dict(range=[5, 10], why="private"))):
            with self.subTest(change=change):
                self.live["candidates"][1] = dict(self.exchange, **change)
                self.assertFalse(self.rows()[1]["ready"])
        self.manifest["source_id"] = "another live"
        self.assertEqual(index.select(self.rows()), [])

    def test_held_items_and_history(self):
        self.exchange["acted"] = dict(result="banked", why="reviewer's decision")
        self.live["banked"] = [dict(self.live["candidates"].pop(), reason="off topic")]
        self.live["sets"]["1"] = dict(self.checked, n=2, to=19, exercise="squat", **{"from": 16})
        rows = self.rows(dict(sid="sid", id="L1", status="proposed", url="plan"),
                         dict(sid="sid", start=4, end=5, status="confirmed", url="published"),
                         dict(sid="other", id="L1", status="confirmed", url="irrelevant"))
        self.assertEqual(index.select(rows), rows[:1])
        self.assertEqual([u["url"] for u in rows[0]["uses"]["confirmed"]], ["published"])
        self.assertEqual(rows[0]["uses"]["proposed"][0]["url"], "plan")
        self.assertEqual([r["reason"] for r in index.search(rows, "banked")],
                         ["reviewer's decision", "off topic"])
        self.assertFalse(index.search(rows, "overlooked squat")[0]["ready"])

    def test_maximum_coverage_not_greedy(self):
        self.live["candidates"].insert(0, speech("L4", "Q&A", 4, 12))
        self.assertEqual([r["id"] for r in index.select(self.rows())], ["L1", "L2", "L3"])
        self.answer["id"] = "L2"
        self.assertEqual(len(index.select(self.rows())), 1)

    def test_set_must_be_continuous_and_complete_even_in_silence(self):
        self.manifest.clear()
        self.assertEqual([r["id"] for r in index.select(self.rows())], ["L1"])
        for change in (dict(end_at=6), dict(reps=0), dict(in_frame=False), dict(continuous=False),
                       dict(rep_ends=[1.5, 2, 5.1])):
            self.live["sets"]["0"] = dict(self.checked, **change)
            self.assertEqual(index.select(self.rows()), [])

    def test_handled_bank_and_production_keep(self):
        self.lift["handled"] = {"1:Bank": dict(result="banked")}
        self.exchange["handled"] = {"1:Keep": dict(result="banked by production", reason="private chat")}
        rows = self.rows()
        self.assertEqual(index.select(rows), rows[2:])
        self.assertEqual(index.search(rows, "banked"), rows[:2])
        self.assertEqual(rows[1]["reason"], "private chat")

    def test_stale_decision_keeps_old_card_reference_without_banking_rework(self):
        self.exchange.update(version=3, acted={"result": "banked"},
                             handled={"1:Keep": dict(result="card", card="old"),
                                      "2:Bank": dict(result="banked", why="bad timing")})
        row = self.rows()[1]
        self.assertTrue(row["ready"])
        self.assertIsNone(row["reason"])
        self.assertEqual(row["uses"]["proposed"], [{"url": "old", "source": "handled.1:Keep.card"}])
        row = self.rows(dict(sid="sid", id="L2", status="confirmed", url="old"))[1]
        self.assertEqual(row["uses"]["proposed"], [])

    def test_short_kept_fragment_is_held_before_packet_selection(self):
        self.exchange["trims"] = [{"from": 5.075, "to": 5.25}]
        self.assertIn("segment shorter than review minimum", self.rows()[1]["issues"])
        self.assertFalse(self.rows()[1]["ready"])
