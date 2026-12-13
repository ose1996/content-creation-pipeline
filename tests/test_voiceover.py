"""Voiceover-first posts: matching a take to one card, the physique label, footage classes, the plan hash."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import voiceover as vo  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from profiles import OSEFIT, osefit  # noqa: E402,F401


def setUpModule():
    vo.configure(OSEFIT)  # these tests are about a fitness creator's voiceover rules (tests/profiles.py)



RACK = {"url": "u-rack", "title": "How I Progress My Rack Pulls",
        "hook": "You shouldn’t waste time at the gym trying to figure out how much weight you’re going to lift.",
        "read": "You shouldn’t waste time at the gym trying to figure out how much weight you’re going to lift.\n"
                "Have a plan before you get to the gym. Say I did 3 sets of six on rack pulls.\nGood luck on your journey."}
PULL = {"url": "u-pull", "title": "What I Focus on During Pull-Ups",
        "hook": "I’m trying to build a wider back, so here’s how I get more out of my pull-ups.",
        "read": "I’m trying to build a wider back, so here’s how I get more out of my pull-ups.\nI think about my elbows."
                "\nGood luck on your journey."}
BACK = {"url": "u-back", "title": "Two Back Lifts, Two Jobs",
        "hook": "If I’m keeping back day short, these two lifts have different jobs.",
        "read": "If I’m keeping back day short, these two lifts have different jobs.\nThat’s how I make the time count."}
CFG = osefit()


def take(text: str, name: str = "New Recording 1.m4a") -> dict:
    d = Path(tempfile.mkdtemp())
    words = [{"w": w, "start": k * 0.4, "end": k * 0.4 + 0.35} for k, w in enumerate(text.split())]
    (d / "t.json").write_text(json.dumps({"words": words}))
    return {"original": name, "transcript": str(d / "t.json")}


class MatchTest(unittest.TestCase):
    def test_hook_matches_one_card(self):
        m = vo.match_take(CFG, take(RACK["read"].replace("\n", " ")), [RACK, PULL, BACK])
        self.assertEqual((m["status"], m["card_title"], m["by"]), ("matched", RACK["title"], "hook"))

    def test_digits_and_curly_quotes_still_match(self):
        t = "You shouldn't waste time at the gym trying to figure out how much weight you're going to lift. " \
            "Have a plan before you get to the gym. Say I did three sets of 6 on rack pulls. Good luck on your journey."
        self.assertEqual(vo.match_take(CFG, take(t), [RACK])["status"], "matched")

    def test_preamble_before_hook_is_allowed(self):
        m = vo.match_take(CFG, take("Okay, take two. " + PULL["read"].replace("\n", " ")), [RACK, PULL])
        self.assertEqual((m["status"], m["hook_at_word"]), ("matched", 3))

    def test_the_file_name_never_decides(self):
        # Dot never needs Drive: a file named after another card still matches the card whose hook it opens with
        m = vo.match_take(CFG, take(PULL["read"].replace("\n", " "), "How I Progress My Rack Pulls.m4a"), [RACK, PULL])
        self.assertEqual((m["status"], m["card"]), ("matched", PULL["url"]))

    def test_without_a_hook_nothing_else_decides(self):
        # no hook on any card: the recording's name, Drive file ID and lifts never pick a card; it waits
        rack = {"url": "r", "title": "How I Progress My Rack Pulls", "hook": None, "lifts": ["rack pull"],
                "recordings": ["rpreplay_final1797006958.mp4"], "drive_ids": ["DA"], "template": "gym-decision-v1"}
        read = "I keep back day short. I start with rack pulls. Good luck on your journey."
        for name, did in (("RPReplay_Final1797006958.mp4", None), ("How I Progress My Rack Pulls.m4a", None),
                          ("x.mp4", "DA"), ("x.mp4", None)):
            m = vo.match_take(CFG, dict(take(read, name), drive_id=did), [rack])
            self.assertEqual(m["status"], "unmatched", name)
        self.assertEqual(m["near"], [(1.0, rack["title"])], "the lifts still point at the near card")

    def test_close_not_exact(self):
        # a few words misheard, dropped or reworded still match
        t = ("I'm trying to build a wide back, so here's how I get more from my pull-ups. "
             "I think about my elbows. Good luck on your journey.")
        m = vo.match_take(CFG, take(t), [RACK, PULL, BACK])
        self.assertEqual((m["status"], m["card"]), ("matched", PULL["url"]))
        self.assertGreaterEqual(m["hook_score"], vo.HOOK_MIN)
        self.assertLess(m["hook_score"], 1.0)

    def test_two_close_hooks_are_asked_not_picked(self):
        twin = dict(PULL, url="u-twin", title="Pull-Up Cues",
                    hook="I’m trying to build a wider back, so here’s how I get more out of pull-ups.")
        m = vo.match_take(CFG, take(PULL["read"].replace("\n", " ")), [PULL, twin])
        self.assertEqual(m["status"], "ambiguous")
        self.assertIn("more than one card", m["why"])

    def test_the_hook_comes_from_the_script_not_the_source_notes(self):
        secs = [{"heading": "", "paras": [{"text": "Format: gym-decision-v1 · Voiceover.", "bold": False}]},
                {"heading": "Voiceover source and match", "paras": [
                    {"text": "Drive file ID: 10LT9qlnUGGNB98EsZZa4IcEP_RBSSWY9", "bold": False}]},
                {"heading": "Voiceover plan v2 · vo_x · plan abc", "paras": [{"text": "Take: x.mp4", "bold": False}]},
                {"heading": "Voiceover script", "paras": [
                    {"text": "I’m trying to build my chest without spending more time in the gym, so here’s why I use "
                             "the Smith machine when I train alone.", "bold": False},
                    {"text": "When I’m pushing a heavy set on barbell bench, I want a spotter.", "bold": False}]}]
        from unittest import mock
        with mock.patch("notion_api.sections", lambda cfg, page: secs):
            c = vo.card_script({}, "p")
        self.assertTrue(c["hook"].startswith("I’m trying to build my chest"))

    def test_test_cards_are_never_offered(self):
        from unittest import mock
        pages = [{"id": i, "url": f"https://n/{i}", "properties": {}} for i in ("a", "b", "c")]
        names = {"a": "[Test] Keep Your Bench Press Warm-Up Short", "b": "[TEST] When my usual machines aren't there",
                 "c": "Why I Use the Smith Machine When I Train Alone"}
        prop = lambda p, k: names[p["id"]] if k == "Name" else None  # noqa: E731
        with mock.patch("notion_api.query", lambda *a, **k: pages), mock.patch("notion_api.prop", prop), \
                mock.patch.object(vo, "card_script", lambda cfg, i: {"hook": "h", "template": "gym-decision-v1"}):
            cards = vo.voiceover_cards({"notion": {"calendar_db": "cal"}})
        self.assertEqual([c["title"] for c in cards], [names["c"]])

    def test_unrelated_take_is_unmatched(self):
        m = vo.match_take(CFG, take("I tried a new coffee shop this morning."), [RACK, PULL])
        self.assertEqual(m["status"], "unmatched")

    def test_a_take_that_stops_early_is_incomplete(self):
        m = vo.match_take(CFG, take(RACK["hook"] + " Have a plan before you get to the gym."), [RACK])
        self.assertEqual(m["status"], "incomplete")

    def test_the_recording_is_the_script(self):
        # Ose may word the body his own way: it matches on the hook and is complete when it ends on the sign-off
        m = vo.match_take(CFG, take(RACK["hook"] + " Write it down before you leave. Good luck on your journey."), [RACK])
        self.assertEqual(m["status"], "matched")
        m = vo.match_take(CFG, take(BACK["read"].replace("\n", " ")), [BACK])
        self.assertEqual(m["status"], "incomplete")

    def test_two_takes_for_one_card_are_never_picked_between(self):
        st = {"takes": {"a": dict(take(PULL["read"].replace("\n", " ")), status="prepared", kind="voice memo"),
                        "b": dict(take(PULL["read"].replace("\n", " "), "x.mp4"), status="prepared", kind="video")}}
        logged = []
        old_prep, old_log = vo.prepare, vo.log
        vo.prepare, vo.log = (lambda *a: None), (lambda *a, **k: logged.append(a[3]))
        try:
            vo.match_all(CFG, st, [RACK, PULL])
        finally:
            vo.prepare, vo.log = old_prep, old_log
        self.assertEqual({t["status"] for t in st["takes"].values()}, {"ambiguous"})
        self.assertEqual(len(logged), 1, "one question for the batch, listing both")

    def test_a_new_take_for_an_already_matched_card_is_held(self):
        st = {"takes": {"old": {"status": "posted", "match": {"status": "matched", "card": "u-pull"}},
                        "new": dict(take(PULL["read"].replace("\n", " ")), status="prepared", kind="voice memo")}}
        old_prep, old_log = vo.prepare, vo.log
        vo.prepare, vo.log = (lambda *a: None), (lambda *a, **k: None)
        try:
            vo.match_all(CFG, st, [PULL])
        finally:
            vo.prepare, vo.log = old_prep, old_log
        self.assertEqual(st["takes"]["new"]["status"], "ambiguous")
        self.assertEqual(st["takes"]["old"]["status"], "posted")


SMITH = {"url": "u-smith", "title": "Why I Use the Smith Machine When I Train Alone",
         "hook": "I’m trying to build my chest without spending more time in the gym, so here’s why I use the Smith "
                 "machine when I train alone."}
SMITH_READ = ("I'm trying to build my chest without spending more time in the gym, so here's why I use the Smith Machine "
              "when I train alone. When I'm pushing a heavy set on barbell bench, I want a spotter. Good luck on your journey.")


class WaitAndMoveTest(unittest.TestCase):
    """No clear card → wait and retry on every card change; a take not rendered yet moves to the card its hook fits."""
    def setUp(self):
        self.logged = []
        self.old = vo.prepare, vo.log
        vo.prepare = lambda *a: None
        vo.log = lambda cfg, tid, typ, title, *a, **k: self.logged.append((typ, title))
        self.addCleanup(lambda: setattr(vo, "prepare", self.old[0]) or setattr(vo, "log", self.old[1]))

    def loop(self, st, cards):  # what run() does with the cards on each watcher loop
        vo.recheck(CFG, st, cards)
        vo.match_all(CFG, st, cards)

    def test_waits_across_loops_then_matches_when_the_card_appears(self):
        st = {"takes": {"s": dict(take(SMITH_READ, "RPReplay_Final1797171771.mp4"), status="received", kind="video")}}
        self.loop(st, [RACK, PULL])
        self.assertEqual(st["takes"]["s"]["status"], "unmatched")
        for _ in range(3):  # nothing changed in Notion: still waiting, asked only once
            self.loop(st, [RACK, PULL])
        self.assertEqual(st["takes"]["s"]["status"], "unmatched")
        self.loop(st, [RACK, dict(PULL, title="Pull-Up Focus")])  # an unrelated change: retried, same reason, quiet
        self.assertEqual(st["takes"]["s"]["status"], "unmatched")
        self.assertEqual([t for t, _ in self.logged], ["Question"], "one question for the whole wait")
        self.loop(st, [RACK, PULL, SMITH])  # Dot adds the card: matched on that loop
        self.assertEqual((st["takes"]["s"]["status"], st["takes"]["s"]["match"]["card"]), ("matched", SMITH["url"]))
        self.assertNotIn("asked", st["takes"]["s"])

    def test_a_tie_waits_and_is_retried_when_a_card_is_fixed(self):
        twin = dict(SMITH, url="u-twin", title="Smith Machine Notes")
        st = {"takes": {"s": dict(take(SMITH_READ), status="received", kind="video")}}
        self.loop(st, [SMITH, twin])
        self.assertEqual(st["takes"]["s"]["status"], "ambiguous")
        self.loop(st, [SMITH, dict(twin, hook="Here's what I do on leg day when the gym is packed.")])
        self.assertEqual((st["takes"]["s"]["status"], st["takes"]["s"]["match"]["card"]), ("matched", SMITH["url"]))

    def test_no_draft_card_is_ever_started(self):
        self.assertFalse(hasattr(vo, "create_draft"))

    def posted(self, card, status="posted"):
        return dict(take(SMITH_READ, "RPReplay_Final1797171771.mp4"), status=status, kind="video", version=2,
                    plan={"card": {"url": card}}, match={"status": "matched", "card": card, "card_title": "[Test] Bench"})

    def test_a_posted_take_on_a_removed_test_card_moves_to_the_card_its_hook_fits(self):
        st = {"takes": {"s": self.posted("u-test")}}
        self.loop(st, [RACK, SMITH])  # the test card is no longer offered
        t = st["takes"]["s"]
        self.assertEqual((t["status"], t["match"]["card"]), ("matched", SMITH["url"]))
        self.assertNotIn("version", t)
        self.assertNotIn("plan", t)

    def test_a_posted_take_moves_when_another_cards_hook_fits_and_its_own_doesnt(self):
        st = {"takes": {"s": self.posted(RACK["url"])}}
        self.loop(st, [RACK, SMITH])
        self.assertEqual(st["takes"]["s"]["match"]["card"], SMITH["url"])

    def test_a_posted_take_whose_card_still_fits_stays(self):
        st = {"takes": {"s": dict(self.posted(SMITH["url"]))}}
        self.loop(st, [RACK, SMITH])
        self.assertEqual((st["takes"]["s"]["status"], st["takes"]["s"]["version"]), ("posted", 2))
        self.assertEqual(self.logged, [])

    def test_a_take_whose_card_is_gone_and_nothing_fits_waits(self):
        st = {"takes": {"s": self.posted("u-test")}}
        self.loop(st, [RACK, PULL])
        self.assertEqual(st["takes"]["s"]["status"], "unmatched")

    def test_a_rendered_take_is_never_moved_only_asked_once(self):
        for status in ("rendered", "held"):
            self.logged.clear()
            st = {"takes": {"s": self.posted(RACK["url"], status)}}
            self.loop(st, [RACK, SMITH])
            t = st["takes"]["s"]
            self.assertEqual((t["status"], t["version"], t["match"]["card"]), (status, 2, RACK["url"]))
            self.assertEqual([k for k, _ in self.logged], ["Question"])
            self.loop(st, [RACK, SMITH, PULL])  # the cards change again: no second question
            self.assertEqual(len(self.logged), 1)

    def test_a_rendered_take_whose_card_was_published_is_left_alone(self):
        st = {"takes": {"s": self.posted("u-published", "rendered")}}
        self.loop(st, [RACK, PULL])
        self.assertEqual((st["takes"]["s"]["status"], self.logged), ("rendered", []))


class SlowDownTest(unittest.TestCase):
    def test_short_footage_plays_slower_to_cover_the_lines(self):
        import math
        avail, need = 12.5, 28.4
        speed = max(vo.SLOW_MIN, math.floor(avail / need * 1000) / 1000)
        self.assertLess(speed, 1)
        self.assertGreaterEqual(avail / speed, need - 0.01)


class LabelAndFootageTest(unittest.TestCase):
    CAP = "2026-12-10T03:13:06Z"  # Dec 9, evening ET

    ROW = {"clip": "IMG_0252.MOV", "day": "2026-12-09", "height": "5'10\"", "weight": 210, "confirmed": True}

    def test_label_is_height_and_that_days_weight_only(self):
        self.assertEqual(vo.size_label(self.ROW, self.CAP), (["5′10″ · 210 lb"], []))

    def test_weight_from_another_day_blocks(self):
        label, b = vo.size_label(dict(self.ROW, day="2026-12-04"), self.CAP)
        self.assertEqual(label, [])
        self.assertIn("captured 2026-12-09", b[0])

    def test_unconfirmed_missing_or_absent_rows_block(self):
        self.assertTrue(vo.size_label(dict(self.ROW, confirmed=False), self.CAP)[1])
        self.assertEqual(len(vo.size_label(dict(self.ROW, height=None, weight=None), self.CAP)[1]), 2)
        self.assertIn("has no row", vo.size_label(None, self.CAP)[1][0])
        self.assertIn("2 rows", vo.size_label({"ambiguous": 2}, self.CAP)[1][0])

    def test_rows_match_by_file_name(self):
        cfg = {"_measurements": [dict(self.ROW, clip="IMG_0252"), dict(self.ROW, clip="IMG_0232 210.MOV")]}
        self.assertEqual(vo.measurement(cfg, "IMG_0252.MOV#back")["clip"], "IMG_0252")
        self.assertIsNone(vo.measurement(cfg, "IMG_0999.MOV"))

    def test_exercise_classes(self):
        self.assertEqual(vo.families("Two Back Lifts: rack pulls, then T-bar rows"), ["rack pull", "row"])
        self.assertEqual(vo.families("single-arm cable triceps pushdown"), ["triceps"])
        self.assertEqual(vo.families("seated alternating dumbbell curls"), ["curl"])
        self.assertEqual(vo.families("pull-up on the overhead bar"), ["pull-up"])
        self.assertEqual(vo.families("Do a set of barbell curls, go right into hammer curls"),
                         ["barbell curl", "hammer curl"])
        self.assertEqual(vo.families("standing EZ-bar curl", parents=True), ["barbell curl", "curl"])
        self.assertEqual(vo.families("seated dumbbell curls", parents=True), ["curl"])

    def test_card_shot_notes(self):
        t = "Reuse the existing Dec 9 front still at \\~0:18 of IMG\\_0252 … IMG_0245.MOV: keep the set; IMG_0252 again"
        self.assertEqual(vo.named_clips(t), ["IMG_0252", "IMG_0245"])
        self.assertEqual(vo.still_time(t), 18)


class PlanTest(unittest.TestCase):
    def plan(self):
        p = {"card": {"url": "u", "title": "T", "notes_hash": "r", "hook": "h"},
             "take": {"id": "vo_x", "original": "a.m4a", "kind": "voice memo", "sha": "s", "narration": "n",
                      "duration_s": 40.0},
             "voice": {"from": 0.1, "to": 39.0, "seconds": 38.9, "last_word": "journey.", "end_heard": True,
                       "beat_s": 1.0},
             "hook": {"text": "h", "cut_at": 4.2, "heard": True},
             "template": {"id": "gym-decision-v1", "name": "Gym Decision + Proof", "mode": "new voiceover",
                          "beats": [{"beat": "hook", "from": 0.0, "to": 4.2, "text": "h", "over": "physique front"}]},
             "overlay": {"title": "T", "label": ["5′10″ · 210 lb"], "label_until": 4.2},
             "timeline": [{"from": 0, "to": 4.2, "what": "physique front (still)", "clip": "s.jpg", "in": 0,
                           "out": 4.2, "still_of": "IMG_0252.MOV at 0:18.0"}],
             "captions": [{"w": "h", "start": 0, "end": 1}], "missing": [], "blockers": [], "notes": []}
        p["hash"] = vo.plan_hash(p)
        return p

    def test_review_carries_the_render_plans_hash(self):
        p = self.plan()
        md = vo.to_markdown(p, 3)
        self.assertIn(f"## Voiceover plan v3 · vo_x · plan {p['hash']}", md)
        self.assertIn("5′10″ · 210 lb", md)

    def test_any_change_to_what_renders_changes_the_hash(self):
        p = self.plan()
        for k, v in (("hook", {"text": "h", "cut_at": 4.3, "heard": True}),
                     ("overlay", dict(p["overlay"], label=[])),
                     ("captions", [{"w": "H", "start": 0, "end": 1}])):
            self.assertNotEqual(vo.plan_hash(dict(p, **{k: v})), p["hash"], k)
        self.assertEqual(vo.plan_hash(dict(p, notes=["x"])), p["hash"])


if __name__ == "__main__":
    unittest.main()


class RevisionTest(unittest.TestCase):
    def test_caption_spelling_fix_keeps_timing(self):
        caps = [{"w": w, "start": k, "end": k + 0.5, "i": k} for k, w in enumerate("Then I go to T-ball rows.".split())]
        out, done, probs = vo.fix_captions(caps, [{"heard": "T-ball rows", "correct": "T-bar rows"}])
        self.assertEqual(" ".join(c["w"] for c in out), "Then I go to T-bar rows.")
        self.assertEqual((done[0]["times"], probs), (1, []))
        _, done, probs = vo.fix_captions(caps, [{"heard": "lat pulldown", "correct": "Lat pulldown"}])
        self.assertEqual(done, [])
        self.assertTrue(probs)

    def test_label_is_the_latest_confirmed_row_whatever_the_footage(self):
        cfg = {"_measurements": [
            {"clip": "IMG_0252.MOV", "day": "2026-12-09", "height": "5'10\"", "weight": 210, "confirmed": True},
            {"clip": "IMG_0300.MOV", "day": "2026-12-20", "height": "5'10\"", "weight": 205, "confirmed": True},
            {"clip": "IMG_0400.MOV", "day": "2026-12-30", "height": "5'10\"", "weight": 200, "confirmed": False}]}
        label, blockers, row = vo.latest_label(cfg)
        self.assertEqual((label, blockers), (["5′10″ · 205 lb"], []))
        self.assertEqual(vo.latest_label({"_measurements": []})[0], [])

    def test_one_request_makes_exactly_one_version(self):
        calls = []
        card = {"url": "u", "title": "Keep Triceps Work Simple"}
        st = {"takes": {"vo_1": {"status": "rendered", "version": 1, "original": "x.mp4",
                                 "plan": {"hash": "old", "card": {"url": "u", "title": card["title"]}}}}}
        review = {"v": 1, "review": "Changes requested"}
        saved = (vo.notion_api.card, vo.notion_api.version_notes, vo.build_plan, vo.revision_requests, vo.post,
                 vo.library)
        vo.notion_api.card = lambda cfg, url: {"archived": False, "decision": None, "script_version": review["v"],
                                               "review": review["review"]}
        vo.notion_api.version_notes = lambda cfg, url, v: {"text": "Fix T-ball rows"}
        vo.build_plan = lambda cfg, t, c, lib, revision=None, used=None: {
            "hash": "new", "blockers": [], "caption_fixes": [], "timeline": [], "captions": [], "card": {}, "take": {},
            "template": {}, "voice": {}, "hook": {}, "overlay": {}}
        vo.revision_requests = lambda cfg, notes, plan, card=None, lib=None: {"caption_fixes": [], "done_by_rules": [], "not_done": []}
        vo.library = lambda cfg: []

        def post(cfg, t, plan, version):
            calls.append(version)
            t.update(status="posted", version=version, plan=dict(plan, card=t["plan"]["card"]))
            review.update(v=version, review="Pending")
        vo.post = post
        try:
            vo.revise_requested({"voiceover": {}, "data": Path(tempfile.mkdtemp())}, st, [card])
            vo.revise_requested({"voiceover": {}, "data": Path(tempfile.mkdtemp())}, st, [card])  # the card now shows v2 Pending: nothing more
            self.assertEqual(calls, [2])
            review.update(v=2, review="Changes requested")  # Dot asks again on v2, same words: a new request
            st["takes"]["vo_1"]["revision"] = dict(st["takes"]["vo_1"]["revision"])
            vo.revise_requested({"voiceover": {}, "data": Path(tempfile.mkdtemp())}, st, [card])
            self.assertEqual(calls, [2, 3])
        finally:
            (vo.notion_api.card, vo.notion_api.version_notes, vo.build_plan, vo.revision_requests, vo.post,
             vo.library) = saved
