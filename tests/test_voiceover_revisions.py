"""Voiceover revisions that change the footage or its timing: rebuilt from the same recording and the B-roll library,
posted as one new Pending version, with caption-only edits still on the fast path and nothing rendered before
approval. Everything runs offline: the audio, Notion and Claude are stubbed."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import common  # noqa: E402
import voiceover as vo  # noqa: E402

CARD = "https://app.notion.com/p/Pull-Ups-" + "a1b2c3d4" * 4
SAY = ("Here is exactly what I focus on during every set of pull-ups. I pull my elbows down to my hips and keep my chest up the whole time and I "
       "control every rep on the way down so my lats do the work and my grip never quits before my back does. "
       "See you on the journey, guys.")


def words():
    out, t = [], 1.0
    for w in SAY.split():
        out.append({"w": w, "start": round(t, 2), "end": round(t + 0.3, 2)})
        t += 0.6
    return out


def profile(physique=True):
    return {"signoff": "See you on the journey, guys", "min_clip_s": 4.0,
            "voiceover": {"footage": {"classes": {"pull-up": [r"pull-?ups?\b", r"\blats?\b"]}},
                          "opener": {"physique": physique}}}


LIB = [
    {"file": "IMG_0251.MOV", "exercise": "Pull-ups", "captured": "2026-12-01", "segments": [
        {"in": 2.0, "out": 12.8, "kind": "full set"}]},
    {"file": "IMG_0279.MOV", "exercise": "Pull-ups", "captured": "2026-12-09", "segments": [
        {"in": 12.0, "out": 44.0, "kind": "full set"}]},
    {"file": "IMG_0300.MOV", "exercise": "Pull-ups", "captured": "2026-12-10", "segments": [
        {"in": 5.0, "out": 20.0, "kind": "full set"}, {"in": 30.0, "out": 50.0, "kind": "full set"}]},
    {"file": "IMG_0285.MOV", "shirtless": True, "captured": "2026-12-12", "segments": [{"in": 0.0, "out": 9.0}]},
    {"file": "IMG_0252.MOV", "shirtless": True, "captured": "2026-12-02", "segments": [{"in": 0.0, "out": 12.0}]},
]


class Base(unittest.TestCase):
    physique = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / "t.json").write_text(json.dumps({"words": words()}))
        self.cfg = profile(self.physique)
        vo.configure(self.cfg)
        self.take = {"id": "vo_x", "original": "take.m4a", "kind": "voice memo", "sha": "s", "narration": "n.wav",
                     "duration_s": words()[-1]["end"] + 2.0, "transcript": str(d / "t.json"), "local": str(d / "n.wav"),
                     "match": {"card": CARD, "hook_at_word": 0}}
        self.card = {"url": CARD, "title": "What I Focus on During Pull-Ups", "notes_hash": "h", "hook": "",
                     "shots": "Pull-up sets.", "lifts": ["pull-up"]}
        ear = lambda narr, after, limit, word: (round(min(after, limit - 0.05), 3), True)  # noqa: E731
        for p in (mock.patch.object(vo, "ear_end", ear), mock.patch.object(vo, "label_cfg", lambda c: {}),
                  mock.patch.object(common, "clear_start", lambda cfg, clip, ranges, length, used, why: ranges[0][0]),
                  mock.patch.object(common, "people_clear", lambda cfg, clip, a, b: (True, ""))):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()
        vo.configure({})

    def plan(self, shots=None, caption_fixes=None, take_shots=None):
        take = dict(self.take, **({"shots": take_shots} if take_shots else {}))
        rev = {"shots": shots or {}, "caption_fixes": caption_fixes or []} if shots or caption_fixes else None
        return vo.build_plan(self.cfg, take, self.card, LIB, revision=rev)

    def work(self, plan):
        return [(x["clip"], x["in"], x["out"]) for x in plan["timeline"] if x["what"].startswith("workout")]


class StandingRules(Base):
    def test_no_request_keeps_todays_plan(self):
        a, b = self.plan(), self.plan(shots={}, caption_fixes=[])
        self.assertEqual(a["hash"], b["hash"])
        self.assertNotIn("shots", a)
        self.assertEqual(a["blockers"], [])
        self.assertEqual(a["timeline"][0]["clip"], "IMG_0285.MOV")


class FootageRequests(Base):
    def test_clip_swap_uses_the_asked_clip_first(self):
        p = self.plan(shots={"workout": [{"clip": "IMG_0300.MOV"}]})
        self.assertEqual(p["blockers"], [])
        self.assertEqual(self.work(p)[0][0], "IMG_0300.MOV")
        self.assertTrue(any("IMG_0300" in x for x in p["shots_done"]), p["shots_done"])
        self.assertEqual(p["shots_not_done"], [])

    def test_exact_range_inside_a_tagged_set(self):
        p = self.plan(shots={"workout": [{"clip": "IMG_0300.MOV", "in": 31.0, "out": 49.0},
                                         {"clip": "IMG_0279.MOV"}]})
        self.assertEqual(p["blockers"], [])
        first = self.work(p)[0]
        self.assertEqual(first[0], "IMG_0300.MOV")
        self.assertGreaterEqual(first[1], 31.0)
        self.assertLessEqual(first[2], 49.0)
        self.assertEqual(p["shots_not_done"], [])

    def test_range_outside_a_tagged_set_isnt_used_and_is_named(self):
        p = self.plan(shots={"workout": [{"clip": "IMG_0300.MOV", "in": 18.0, "out": 35.0}]})
        self.assertNotIn("IMG_0300.MOV", [c for c, _, _ in self.work(p)][:1])
        self.assertTrue(any("not inside one tagged usable set" in x for x in p["shots_not_done"]), p["shots_not_done"])
        self.assertEqual(p["blockers"], [])  # the standing rules still fill the footage

    def test_leave_a_clip_out(self):
        base = self.plan()
        out = base["timeline"][1]["clip"]
        p = self.plan(shots={"avoid": [out]})
        self.assertNotIn(out, [c for c, _, _ in self.work(p)])

    def test_unknown_clip_is_named_not_invented(self):
        p = self.plan(shots={"workout": [{"clip": "IMG_9999.MOV"}]})
        self.assertTrue(any("IMG_9999" in x and "not a tagged workout clip" in x for x in p["shots_not_done"]))


class OpenerAndCut(Base):
    def test_opener_swap(self):
        p = self.plan(shots={"opener": {"clip": "IMG_0252.MOV", "in": 1.0}})
        op = p["timeline"][0]
        self.assertEqual((op["clip"], op["in"]), ("IMG_0252.MOV", 1.0))
        self.assertTrue(any("opener: IMG_0252.MOV" in x for x in p["shots_done"]))

    def test_opener_that_cant_last_the_hook_falls_back_and_says_so(self):
        p = self.plan(shots={"opener": {"clip": "IMG_0285.MOV", "in": 7.5}})
        self.assertTrue(any("doesn't last the whole hook" in x for x in p["shots_not_done"]), p["shots_not_done"])
        self.assertEqual(p["timeline"][0]["clip"], "IMG_0252.MOV")  # the next usable front pose

    def test_people_in_frame_refuse_the_asked_opener(self):
        with mock.patch.object(common, "people_clear", lambda cfg, clip, a, b: (clip != "IMG_0252.MOV", "0:01")):
            p = self.plan(shots={"opener": {"clip": "IMG_0252.MOV", "in": 1.0}})
        self.assertTrue(any("another person is in frame" in x for x in p["shots_not_done"]))
        self.assertEqual(p["timeline"][0]["clip"], "IMG_0285.MOV")

    def test_cut_after_a_later_word_snaps_to_its_end(self):
        base, p = self.plan(), self.plan(shots={"cut_after": "elbows"})
        w = next(x for x in words() if x["w"] == "elbows")
        self.assertGreater(p["hook"]["cut_at"], base["hook"]["cut_at"])
        self.assertEqual(p["timeline"][0]["to"], p["hook"]["cut_at"])
        self.assertGreaterEqual(p["hook"]["cut_at"] + p["voice"]["from"], w["start"] + 0.3)  # never inside the word
        self.assertEqual(p["overlay"]["label_until"], p["hook"]["cut_at"])

    def test_cut_after_a_word_never_said(self):
        base, p = self.plan(), self.plan(shots={"cut_after": "deadlift"})
        self.assertEqual(p["hook"]["cut_at"], base["hook"]["cut_at"])
        self.assertTrue(any("isn't spoken" in x for x in p["shots_not_done"]))

    def test_cut_later_than_any_opener_lasts_falls_back_to_the_hook(self):
        base, p = self.plan(), self.plan(shots={"cut_after": "quits"})
        self.assertEqual(p["hook"]["cut_at"], base["hook"]["cut_at"])
        self.assertEqual(p["blockers"], [])
        self.assertTrue(any("longest usable front pose" in x for x in p["shots_not_done"]), p["shots_not_done"])

    def test_voice_is_never_touched(self):
        base = self.plan()
        p = self.plan(shots={"cut_after": "elbows", "workout": [{"clip": "IMG_0300.MOV"}],
                             "opener": {"clip": "IMG_0252.MOV"}})
        self.assertEqual(p["voice"], base["voice"])
        self.assertEqual([c["w"] for c in p["captions"]], [c["w"] for c in base["captions"]])


class RequestsCarryForward(Base):
    def test_take_shots_merge_with_new_ones(self):
        self.assertEqual(vo.merge_shots({"opener": {"clip": "A"}, "cut_after": "x"}, {"cut_after": "y"}),
                         {"opener": {"clip": "A"}, "cut_after": "y"})
        p = self.plan(take_shots={"workout": [{"clip": "IMG_0300.MOV"}]})
        self.assertEqual(self.work(p)[0][0], "IMG_0300.MOV")


class NoPhysiqueProfile(Base):
    physique = False

    def test_opener_requests_are_ignored_when_the_profile_has_no_opener(self):
        p = self.plan(shots={"opener": {"clip": "IMG_0252.MOV"}})
        self.assertFalse(any(x["clip"] == "IMG_0252.MOV" for x in p["timeline"]))


class RevisionFlow(Base):
    """revise_requested: one new Pending version on the same card, caption-only edits on the fast path."""

    def run_revision(self, reply, posted_plan=None):
        plan = posted_plan or self.plan()
        st = {"takes": {"vo_x": dict(self.take, status="posted", version=3, plan=plan)}}
        card = {"archived": False, "decision": None, "script_version": 3, "review": "Changes requested"}
        posts = []
        with mock.patch.object(vo.notion_api, "card", lambda cfg, url: card), \
                mock.patch.object(vo.notion_api, "version_notes", lambda cfg, url, v: {"text": "use IMG_0300"}), \
                mock.patch.object(vo, "library", lambda cfg: LIB), \
                mock.patch.object(vo.common, "used_openers", lambda *a: []), \
                mock.patch("publish.run_claude", lambda prompt, timeout=0: json.dumps(reply)), \
                mock.patch.object(vo, "post", lambda cfg, t, p, v: posts.append((p, v))), \
                mock.patch.object(vo, "block") as block, mock.patch.object(vo, "blocker_on_card"):
            vo.revise_requested(self.cfg, st, [self.card])
            vo.revise_requested(self.cfg, st, [self.card])  # the same request again makes nothing new
        return st["takes"]["vo_x"], posts, block

    def test_footage_request_posts_one_new_version(self):
        t, posts, block = self.run_revision({"caption_fixes": [], "shots": {"workout": [{"clip": "IMG_0300.MOV"}]},
                                             "done_by_rules": [], "not_done": []})
        self.assertEqual(len(posts), 1)
        new, ver = posts[0]
        self.assertEqual(ver, 4)
        self.assertEqual(new["card"]["url"], CARD)
        self.assertEqual(self.work(new)[0][0], "IMG_0300.MOV")
        self.assertTrue(any("IMG_0300" in x for x in new["revision"]["done"]))
        self.assertEqual(t["shots"], {"workout": [{"clip": "IMG_0300.MOV"}]})
        block.assert_not_called()

    def test_caption_only_stays_on_the_fast_path(self):
        t, posts, block = self.run_revision({"caption_fixes": [{"heard": "lats", "correct": "lats (latissimus)"}],
                                             "shots": {}, "done_by_rules": [], "not_done": []})
        block.assert_not_called()
        self.assertEqual(len(posts), 1)
        new = posts[0][0]
        self.assertNotIn("shots", t)
        self.assertNotIn("shots", new)
        self.assertEqual(new["timeline"], self.plan()["timeline"])  # footage untouched
        self.assertIn("lats (latissimus)", [c["w"] for c in new["captions"]])

    def test_nothing_possible_is_blocked_with_the_reason(self):
        t, posts, block = self.run_revision({"caption_fixes": [], "shots": {"workout": [{"clip": "IMG_9999.MOV"}]},
                                             "done_by_rules": [], "not_done": ["slow motion"]})
        self.assertEqual(posts, [])
        block.assert_called_once()
        why = block.call_args[0][3]
        self.assertIn("IMG_9999", why)
        self.assertIn("slow motion", why)
        self.assertEqual(t["revision"]["result"], "blocked")


class ApprovalGates(Base):
    """A plan renders only when the card shows Approved on that exact version, with that plan on the card."""

    def check(self, review, version=4, heading=None):
        plan = self.plan()
        plan["card"]["notes_hash"] = "h"
        st = {"takes": {"vo_x": dict(self.take, status="posted", version=4, plan=plan)}}
        heading = heading if heading is not None else f"Script v4 · plan {plan['hash']}"
        with mock.patch.object(vo.notion_api, "card", lambda c, u: {"script_version": version, "review": review}), \
                mock.patch.object(vo, "card_script", lambda c, u: {"notes_hash": "h"}), \
                mock.patch.object(vo, "latest_label", lambda c: (plan["overlay"]["label"], [], None)), \
                mock.patch.object(vo.notion_api, "sections", lambda c, u: [{"heading": heading}]), \
                mock.patch.object(vo, "render", side_effect=RuntimeError("stop")) as render, \
                mock.patch.object(vo, "block"):
            vo.check_posted(self.cfg, st, True, None)
        return render

    def test_pending_never_renders(self):
        self.check("Pending").assert_not_called()

    def test_changes_requested_never_renders(self):
        self.check("Changes requested").assert_not_called()

    def test_approved_on_an_older_version_never_renders(self):
        self.check("Approved", version=3).assert_not_called()

    def test_approved_but_a_different_plan_on_the_card_never_renders(self):
        self.check("Approved", heading="Script v4 · plan 0000000000").assert_not_called()

    def test_approved_on_this_plan_renders(self):
        self.check("Approved").assert_called_once()


if __name__ == "__main__":
    unittest.main()
