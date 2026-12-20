"""Editorial spacing at release and the payoff rule, against fixture data only (nothing live is read or written).
Run: python3 -m unittest discover tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import release  # noqa: E402
import script  # noqa: E402
from test_release import WHEN, ReleaseTest  # noqa: E402


def neighbour(uuid, date, net="tiktok", draft=False, title="Cardio only to rebuild momentum"):
    return {"uuid": uuid, "networks": {net: {"status": "PENDING"}}, "date": date, "draft": draft, "title": title,
            "full_text": title, "media": None, "media_all": [], "titles": {}, "autoPublish": True}


class SpacingTest(ReleaseTest):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.verdict = "similar"

    def compare(self, cfg, net, a, b):
        self.calls.append((net, b))
        return {"verdict": self.verdict, "why": "both ask why he does cardio"}

    def run_release(self, when=WHEN):
        return release.release(release_cfg(), self.con, "ref", "https://app.notion.com/p/" + "1" * 32,
                               {"date:Publish time:start": when}, self.meta, planner=self.f.planner,
                               schedule=self.f.schedule, compare=self.compare)

    def test_similar_post_within_48h_goes_to_dot_and_nothing_is_written(self):
        self.f.posts["n1"] = neighbour("n1", "2099-01-01T18:00:00")  # 24 h before, same platform
        r = self.run_release()
        self.assertEqual(r["state"], "spacing", r)
        self.assertEqual(self.f.writes, [])
        self.assertEqual([m["uuid"] for m in r["spacing"]["matches"]], ["n1"])
        self.assertTrue(r["problems"][0].startswith(release.SPACING_PREFIX))

    def test_ambiguous_match_also_goes_to_dot(self):
        self.verdict = "ambiguous"
        self.f.posts["n1"] = neighbour("n1", "2099-01-03T10:00:00")
        self.assertEqual(self.run_release()["state"], "spacing")

    def test_distinct_topic_is_fine(self):
        self.verdict = "distinct"
        self.f.posts["n1"] = neighbour("n1", "2099-01-01T18:00:00")
        self.assertEqual(self.run_release()["state"], "scheduled")

    def test_48_hours_apart_is_fine_without_asking(self):
        self.f.posts["n1"] = neighbour("n1", "2098-12-31T18:00:00")
        self.assertEqual(self.run_release()["state"], "scheduled")
        self.assertEqual(self.calls, [])

    def test_a_post_in_between_separates_them(self):
        self.f.posts["n1"] = neighbour("n1", "2099-01-01T18:00:00")
        self.f.posts["n2"] = neighbour("n2", "2099-01-02T09:00:00", title="Rack pulls first")
        self.verdict = "similar"
        r = self.run_release()  # only the adjacent post (n2) is compared
        self.assertEqual([b for _, b in self.calls if "Cardio only" in b], [])
        self.assertEqual(r["state"], "spacing")  # the stub calls n2 similar too
        self.verdict = "distinct"
        self.meta.pop("spacing_verdicts")
        self.assertEqual(self.run_release()["state"], "scheduled")

    def test_other_platform_and_drafts_are_ignored(self):
        self.f.posts["n1"] = neighbour("n1", "2099-01-02T12:00:00", net="instagram")
        self.f.posts["n2"] = neighbour("n2", "2099-01-02T20:00:00", draft=True)
        self.assertEqual(self.run_release()["state"], "scheduled")
        self.assertEqual(self.calls, [])

    def test_dot_clearing_this_exact_check_releases(self):
        self.f.posts["n1"] = neighbour("n1", "2099-01-01T18:00:00")
        r = self.run_release()
        self.meta["spacing_ok"] = r["spacing"]["sig"]
        self.assertEqual(self.run_release()["state"], "scheduled")

    def test_clearance_for_another_time_does_not_count(self):
        self.f.posts["n1"] = neighbour("n1", "2099-01-01T18:00:00")
        self.meta["spacing_ok"] = "2099-01-05T18:00|tiktok:n1"
        self.assertEqual(self.run_release()["state"], "spacing")

    def test_verdict_is_cached_between_syncs(self):
        self.f.posts["n1"] = neighbour("n1", "2099-01-01T18:00:00")
        self.run_release()
        self.run_release()
        self.assertEqual(len(self.calls), 1)

    def test_failed_comparison_counts_as_ambiguous(self):
        release.run_claude, saved = (lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline"))), release.run_claude
        try:
            self.assertEqual(release.compare_topics({}, "tiktok", "a", "b")["verdict"], "ambiguous")
        finally:
            release.run_claude = saved


def release_cfg():
    from test_release import CFG
    return CFG


SCENES = [{"n": 1, "spoken": "So right now, I'm trying to lean out a bit.", "src_in": 12.9, "src_out": 16.1},
          {"n": 2, "spoken": "The cardio is not going to leave me exhausted.", "src_in": 19.8, "src_out": 25.3},
          {"n": 3, "spoken": "I do cardio first because my legs are fresh for it.", "src_in": 26.0, "src_out": 30.0}]


def plan(pay, drop=(), broll=()):
    return {"title": "Why I'm Doing Cardio First", "scenes": SCENES, "drop": list(drop), "broll": list(broll),
            "payoff_lands": {"promise": "why cardio comes before lifting", **pay}}


class PayoffTest(unittest.TestCase):
    def test_exact_spoken_line_in_a_kept_scene_lands(self):
        ok, line = script.payoff_check(plan({"kind": "spoken", "scene": 3, "quote": "because my legs are fresh for it"}))
        self.assertTrue(ok, line)
        self.assertIn("source 0:26.0–0:30.0", line)

    def test_paraphrase_does_not_land(self):
        ok, _ = script.payoff_check(plan({"kind": "spoken", "scene": 3, "quote": "because his legs feel fresh"}))
        self.assertFalse(ok)

    def test_dropped_scene_does_not_land(self):
        ok, why = script.payoff_check(plan({"kind": "spoken", "scene": 3, "quote": "my legs are fresh"}, drop=[3]))
        self.assertFalse(ok)
        self.assertIn("isn't in this cut", why)

    def test_none_is_source_material(self):
        ok, why = script.payoff_check(plan({"kind": "none", "why": "he never says why cardio comes first"}))
        self.assertFalse(ok)
        self.assertIn("never says why", why)

    def test_missing_statement_does_not_land(self):
        self.assertFalse(script.payoff_check({"scenes": SCENES, "drop": []})[0])

    def test_visual_payoff_in_the_cut_lands(self):
        b = [{"clip": "IMG_1.mov", "scenes": [2, 3]}]
        ok, line = script.payoff_check(plan({"kind": "visual", "clip": "IMG_1.mov", "visual": "the full set"}, broll=b))
        self.assertTrue(ok, line)
        self.assertFalse(script.payoff_check(plan({"kind": "visual", "clip": "IMG_9.mov"}, broll=b))[0])


class PayoffVerifyTest(unittest.TestCase):
    """The independent strict read, with the model stubbed."""
    def setUp(self):
        self.saved, self.asked = script.run_claude, []

    def tearDown(self):
        script.run_claude = self.saved

    def stub(self, reply):
        def run(prompt, **k):
            self.asked.append(prompt)
            if isinstance(reply, Exception):
                raise reply
            return reply
        script.run_claude = run

    def good(self):
        return plan({"kind": "spoken", "scene": 3, "quote": "because my legs are fresh for it"})

    def test_lands_only_when_the_strict_read_agrees(self):
        self.stub('{"lands": true, "why": "he gives the reason for the order"}')
        self.assertTrue(script.payoff_verified({}, self.good())[0])
        self.stub('{"lands": false, "why": "only reassurance"}')
        ok, why = script.payoff_verified({}, self.good())
        self.assertFalse(ok)
        self.assertIn("only reassurance", why)

    def test_unverifiable_fails_closed(self):
        self.stub(RuntimeError("offline"))
        self.assertFalse(script.payoff_verified({}, self.good())[0])

    def test_code_check_failing_skips_the_model(self):
        self.stub('{"lands": true}')
        self.assertFalse(script.payoff_verified({}, plan({"kind": "spoken", "scene": 3, "quote": "made up"}))[0])
        self.assertEqual(self.asked, [])


del ReleaseTest  # its tests run from test_release; only the fixture is reused here

if __name__ == "__main__":
    unittest.main()


class OverlapTest(unittest.TestCase):
    def test_a_repeated_span_is_never_kept_twice(self):
        sc = [{"n": 1, "words": [0, 9]}, {"n": 12, "words": [236, 259]}, {"n": 13, "words": [236, 259]},
              {"n": 14, "words": [250, 270]}]
        self.assertEqual(script.overlapping(sc), {13, 14})


class RetrySwapTest(unittest.TestCase):
    """Pending Metricool swaps: retried while their render is current, dropped once it's replaced (no live calls)."""
    def setUp(self):
        import json
        import sqlite3
        import revise
        self.json, self.revise, self.calls = json, revise, []
        self.saved = revise.swap_into_metricool
        revise.swap_into_metricool = lambda cfg, con, sid, res, rd: self.calls.append((sid, res["output"]))
        self.con = sqlite3.connect(":memory:")
        self.con.execute("create table publish (source_id text, status text, created_at text, meta text)")
        self.con.execute("create table drafts (source_id text, status text, title text, output text, created_at text, meta text)")
        self.con.execute("create table scripts (source_id text, version int, status text)")
        self.con.execute("insert into publish values ('p', 'draft', '', ?)", (json.dumps(
            {"swap_pending": {"output": "/out/x-v6_c2.mp4", "tries": 1}, "render": {"superseded": "earlier"}}),))
        self.con.execute("insert into drafts values ('p', 'ready', 't', '/out/x-v6_c2.mp4', '', '{}')")
        self.con.execute("insert into scripts values ('p', 6, 'rendered')")

    def tearDown(self):
        self.revise.swap_into_metricool = self.saved

    def pending(self):
        return self.json.loads(self.con.execute("select meta from publish").fetchone()[0]).get("swap_pending")

    def test_current_render_is_retried(self):
        script.retry_swaps({}, self.con, Path("/ready"))
        self.assertEqual(self.calls, [("p", "/out/x-v6_c2.mp4")])

    def test_change_request_drops_it(self):
        self.con.execute("update scripts set version = 7, status = 'pending'")
        script.retry_swaps({}, self.con, Path("/ready"))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.pending())

    def test_newer_render_drops_the_old_one(self):
        self.con.execute("update drafts set output = '/out/x-v7_c2.mp4'")
        script.retry_swaps({}, self.con, Path("/ready"))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.pending())


class UnscriptedTest(unittest.TestCase):
    """The script step works from transcribed videos with no script yet, so a run cut off after transcribing catches up."""

    def test_only_sources_without_any_drafts_row(self):
        import sqlite3
        con = sqlite3.connect(":memory:")
        con.execute("create table sources (id text, manifest text, path text)")
        con.execute("create table drafts (source_id text, status text, title text, output text, created_at text, meta text)")
        con.executemany("insert into sources values (?, ?, ?)", [(s, f"{s}.json", f"/ws/inbox/{s}.mov")
                                                                 for s in ("src_a", "src_b", "src_c", "src_d")])
        # a livestream is never scripted as a take: its moments go through the live step
        con.execute("insert into sources values ('src_live', 'src_live.json', '/ws/lives/gym.mp4')")
        con.executemany("insert into drafts (source_id, status) values (?, ?)",
                        [("src_a#c1", "ready"), ("src_b", "skipped"), ("src_c#held", "held")])
        self.assertEqual(script.unscripted(con), [("src_d", "src_d.json")])
        self.assertEqual(script.unscripted(con, "src_a"), [])
        self.assertEqual(script.unscripted(con, "src_live"), [])
