"""Research voiceovers: the citation under the title during the hook, an optional approved result timed to what the
creator says, non-lift footage tags, comparisons shown with the filmed side, and other formats left exactly as they
were. Offline: the audio, Notion and the people check are stubbed."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import broll  # noqa: E402
import common  # noqa: E402
import inventory  # noqa: E402
import voiceover as vo  # noqa: E402

CARD = "https://app.notion.com/p/Research-" + "b2c3d4e5" * 4
RESEARCH = {"name": "Research Voiceover", "labels": ["Research Voiceover"],
            "beats": [["claim", "c"], ["tested", "t"], ["found", "f"], ["takeaway", "w"]],
            "subtitle": {"heading": "Citation", "until": "hook", "required": True, "max_chars": 70},
            "result": {"heading": "Approved result", "show_s": 4, "max_chars": 90, "label": "Study result"},
            "examples_ok": True}
CLASSES = {"meal prep": [r"meal[- ]?prep\w*"], "plated meals and portions": [r"\bportions?\b", r"\bmeals?\b"],
           "cardio": [r"\bcardio\b", r"treadmill"], "pull-up": [r"pull[- ]?ups?"], "row": [r"\brows?\b"]}


def profile():
    return {"signoff": "See you on the journey, guys", "min_clip_s": 4.0, "people": {"creator": "Sam"},
            "broll": {"scenes": {"meal prep": "", "plated meals and portions": "", "cardio": ""}},
            "voiceover": {"footage": {"classes": CLASSES},
                          "opener": {"physique": True},
                          "templates": {"research-voiceover-v1": RESEARCH,
                                        "gym-decision-v1": {"name": "Gym Decision + Proof",
                                                            "beats": [["setup", "s"]]}}}}


LIFT_SAY = ("A new study says slower pull-ups build more back muscle. They tested lifters doing pull-ups with a three "
            "second lowering for twelve weeks and the slow group gained 3.4 percent more lat thickness than the fast "
            "group so now I lower every rep for three seconds and stop a rep before my form breaks. "
            "See you on the journey, guys.")
FOOD_SAY = ("A new study says meal prep beats eating out for fat loss. They compared people who did meal prep on "
            "Sunday with people who bought portions every day and the meal prep group lost 2.1 kilograms more over "
            "eight weeks so I cook every meal on Sunday and weigh the rice and chicken before it goes in the boxes. "
            "See you on the journey, guys.")

LIB = [
    {"file": "IMG_0279.MOV", "exercise": "pull-up (cable tower bar)", "captured": "2026-12-09",
     "segments": [{"in": 12.0, "out": 44.0, "kind": "full set"}]},
    {"file": "IMG_0300.MOV", "exercise": "pull-up (assisted)", "captured": "2026-12-10",
     "segments": [{"in": 5.0, "out": 25.0, "kind": "full set"}]},
    {"file": "IMG_0401.MOV", "exercise": "meal prep: rice and chicken into containers", "captured": "2026-12-11",
     "segments": [{"in": 0.0, "out": 30.0, "kind": "portioning into boxes"}]},
    {"file": "IMG_0402.MOV", "exercise": "meal prep: cooking chicken", "captured": "2026-12-11",
     "segments": [{"in": 3.0, "out": 33.0, "kind": "chicken in the pan"}]},
    {"file": "IMG_0285.MOV", "shirtless": True, "captured": "2026-12-12", "segments": [{"in": 0.0, "out": 12.0}]},
]


def words(say):
    out, t = [], 1.0
    for w in say.split():
        out.append({"w": w, "start": round(t, 2), "end": round(t + 0.3, 2)})
        t += 0.6
    return out


class Base(unittest.TestCase):
    say = LIFT_SAY

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / "t.json").write_text(json.dumps({"words": words(self.say)}))
        self.cfg = profile()
        vo.configure(self.cfg)
        self.take = {"id": "vo_r", "original": "r.m4a", "kind": "voice memo", "sha": "s", "narration": "n.wav",
                     "duration_s": words(self.say)[-1]["end"] + 2.0, "transcript": str(d / "t.json"),
                     "local": str(d / "n.wav"), "match": {"card": CARD, "hook_at_word": 0}}
        ear = lambda narr, after, limit, word: (round(min(after, limit - 0.05), 3), True)  # noqa: E731
        for p in (mock.patch.object(vo, "ear_end", ear), mock.patch.object(vo, "label_cfg", lambda c: {}),
                  mock.patch.object(common, "clear_start", lambda cfg, clip, ranges, length, used, why: ranges[0][0]),
                  mock.patch.object(common, "people_clear", lambda cfg, clip, a, b: (True, ""))):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()
        vo.configure({})

    def card(self, citation="Smith et al., J Strength Cond Res, 2024", result="", template="research-voiceover-v1",
             shots="Pull-up sets."):
        fields = {"subtitle": citation, "result": result} if template == "research-voiceover-v1" else {}
        return {"url": CARD, "title": "Slow Pull-Ups Build More Back", "notes_hash": "h", "hook": "", "template": template,
                "shots": shots, "lifts": vo.families(shots), **({"fields": fields} if fields else {})}

    def plan(self, card=None, lib=LIB):
        return vo.build_plan(self.cfg, self.take, card or self.card(), lib)


class LiftResearchPlan(Base):
    def test_citation_under_the_title_until_the_cut(self):
        p = self.plan(self.card(result="Slow lowering: +3.4% lat thickness in 12 weeks"))
        self.assertEqual(p["blockers"], [])
        o = p["overlay"]
        self.assertEqual(o["subtitle"], "Smith et al., J Strength Cond Res, 2024")
        self.assertEqual(o["subtitle_until"], p["hook"]["cut_at"])
        self.assertEqual(p["timeline"][0]["clip"], "IMG_0285.MOV")  # the physique opener, as on every voiceover
        self.assertTrue(o["label"] is not None)
        self.assertTrue(all(x["clip"] in ("IMG_0279.MOV", "IMG_0300.MOV") for x in p["timeline"][1:]))
        self.assertNotIn("Smith", " ".join(c["w"] for c in p["captions"]))  # separate from the spoken captions

    def test_result_at_the_spoken_number_word_for_word(self):
        res = "Slow lowering: +3.4% lat thickness in 12 weeks"
        p = self.plan(self.card(result=res))
        r = p["overlay"]["result"]
        said = next(w for w in words(self.say) if w["w"] == "3.4")
        self.assertAlmostEqual(r["from"] + p["voice"]["from"], said["start"], places=2)
        self.assertEqual(r["lines"], ["Study result", res])  # labelled, wording untouched
        self.assertLessEqual(r["to"] - r["from"], 4.0)

    def test_result_that_names_the_study_needs_no_label(self):
        res = "Study: slow group +3.4% lat thickness"
        self.assertEqual(self.plan(self.card(result=res))["overlay"]["result"]["lines"], [res])

    def test_blank_result_renders_without_an_overlay(self):
        p = self.plan(self.card(result=""))
        self.assertEqual(p["blockers"], [])
        self.assertNotIn("result", p["overlay"])
        props = {"hook": {}}
        vo.text_props(p["overlay"], props)
        self.assertNotIn("dataCard", props)
        self.assertEqual(props["hook"]["subtitleUntil"], p["hook"]["cut_at"])

    def test_number_said_twice_is_a_question_not_a_guess(self):
        p = self.plan(self.card(result="3 seconds down, 12 weeks: +3.4%"))  # "three" is said twice
        self.assertNotIn("result", p["overlay"])
        q = p["questions"]
        self.assertEqual(len(q), 1)
        self.assertIn("2 times", q[0])
        self.assertIn("Show when he says", q[0])

    def test_number_never_said_is_a_question(self):
        q = self.plan(self.card(result="+9.9% lat thickness"))["questions"]
        self.assertIn("nowhere", q[0])

    def test_show_when_line_sets_the_timing(self):
        p = self.plan(self.card(result="3 seconds down, 12 weeks: +3.4%\nShow when he says: the slow group"))
        r = p["overlay"]["result"]
        said = next(w for w in words(self.say) if w["w"] == "slow" and w["start"] > 5)
        self.assertAlmostEqual(r["from"] + p["voice"]["from"], said["start"] - 0.6, places=2)  # "the"
        self.assertNotIn("Show when", " ".join(r["lines"]))

    def test_missing_citation_is_one_question_for_the_reviewer(self):
        p = self.plan(self.card(citation=""))
        self.assertEqual(p["questions"], p["blockers"])
        self.assertIn("\"Citation\" section is empty", p["questions"][0])

    def test_citation_too_long_is_a_question(self):
        q = self.plan(self.card(citation="x" * 90))["questions"]
        self.assertIn("short form", q[0])

    def test_render_props(self):
        p = self.plan(self.card(result="Slow lowering: +3.4% lat thickness in 12 weeks"))
        props = {"hook": {"title": "T"}}
        vo.text_props(p["overlay"], props)
        self.assertEqual(props["hook"]["subtitle"], p["overlay"]["subtitle"])
        self.assertEqual(props["hook"]["subtitleUntil"], p["hook"]["cut_at"])
        self.assertEqual(props["dataCard"], {**{k: p["overlay"]["result"][k] for k in ("lines", "from", "to")},
                                             "underTitle": True})

    def test_plan_page_shows_both(self):
        p = self.plan(self.card(result="Slow lowering: +3.4% lat thickness in 12 weeks"))
        md = vo.to_markdown(p, 1, self.cfg)
        self.assertIn("Subtitle under the title: \"Smith et al.", md)
        self.assertIn("(the cut to the demonstration)", md)
        self.assertIn("Result overlay", md)
        self.assertIn("Sam says", md)


class NutritionResearchPlan(Base):
    say = FOOD_SAY

    def food_card(self, **kw):
        return dict(self.card(shots="Meal prep footage; portions.", **kw), title="Meal Prep Beats Eating Out")

    def test_meal_prep_footage_and_the_unfilmed_side_as_an_example(self):
        p = self.plan(self.food_card(result="Meal prep group: −2.1 kg more in 8 weeks"))
        self.assertEqual(p["blockers"], [])
        foot = [x for x in p["timeline"][1:]]
        self.assertTrue(foot and all(x["clip"] in ("IMG_0401.MOV", "IMG_0402.MOV") for x in foot), foot)
        self.assertTrue(all(x["what"].startswith("footage:") for x in foot))
        self.assertTrue(any("as an example" in n for n in p["notes"]), p["notes"])
        r = p["overlay"]["result"]
        said = next(w for w in words(self.say) if w["w"] == "2.1")
        self.assertAlmostEqual(r["from"] + p["voice"]["from"], said["start"], places=2)

    def assert_example_fallback(self, p):
        self.assertEqual(p["blockers"], [])
        foot = p["timeline"][1:]
        self.assertTrue(foot and all(x["clip"] in ("IMG_0401.MOV", "IMG_0402.MOV") for x in foot), foot)
        self.assertTrue(any("as an example" in n for n in p["notes"]), p["notes"])
        self.assertFalse(any(x["clip"] == "IMG_0500.MOV" for x in p["timeline"]))

    def test_unfilmed_side_with_an_empty_library_entry_still_shows_the_example(self):
        # a clip tagged with the unfilmed side but no usable stretch (empty or missing segments) is no footage of it
        for entry in ({"segments": []}, {}):
            lib = LIB + [{"file": "IMG_0500.MOV", "exercise": "plated meals and portions", "captured": "2026-12-13",
                          **entry}]
            with self.subTest(entry=entry):
                self.assert_example_fallback(self.plan(self.food_card(), lib=lib))

    def test_unfilmed_side_with_an_empty_named_clip_still_shows_the_example(self):
        for entry in ({"segments": []}, {}):
            lib = LIB + [{"file": "IMG_0500.MOV", "exercise": "plated meals and portions", "captured": "2026-12-13",
                          **entry}]
            with self.subTest(entry=entry):
                shots = "Meal prep footage; portions. IMG_0500"
                p = self.plan(dict(self.food_card(), shots=shots, lifts=vo.families(shots)), lib=lib)
                self.assert_example_fallback(p)

    def test_filmed_side_keeps_its_own_footage(self):
        # normal routing: a usable clip of that side is used for its lines, no example stand-in
        lib = LIB + [{"file": "IMG_0500.MOV", "exercise": "plated meals and portions", "captured": "2026-12-13",
                      "segments": [{"in": 0.0, "out": 40.0, "kind": "plates"}]}]
        base = self.plan(self.food_card(), lib=lib)
        self.assertTrue(any(x["clip"] == "IMG_0500.MOV" for x in base["timeline"]), base["timeline"])
        self.assertFalse(any("as an example" in n for n in base["notes"]), base["notes"])
        # an extra empty entry of the same side changes nothing
        more = lib + [{"file": "IMG_0501.MOV", "exercise": "plated meals and portions", "captured": "2026-12-14",
                       "segments": []}]
        p = self.plan(self.food_card(), lib=more)
        self.assertEqual(p["timeline"], base["timeline"])
        self.assertEqual(p["blockers"], base["blockers"])

    def test_footage_gaps_need_only_one_filmed_side(self):
        lifts = ["meal prep", "plated meals and portions"]
        self.assertEqual(vo.footage_gaps(lifts, LIB, examples_ok=True), [])
        self.assertEqual(vo.footage_gaps(lifts, LIB), ["plated meals and portions"])  # other formats: as before
        self.assertEqual(vo.footage_gaps(["cardio"], LIB, examples_ok=True), ["cardio"])

    def test_no_honest_footage_blocks(self):
        lib = [c for c in LIB if not c["file"].startswith("IMG_040")]  # only pull-up footage: never a stand-in for food
        p = self.plan(self.food_card(), lib=lib)
        self.assertFalse(any(x["clip"].startswith("IMG_02") and x["clip"] != "IMG_0285.MOV" for x in p["timeline"]))
        self.assertTrue(any("footage runs out" in b for b in p["blockers"]), p["blockers"])


class OtherFormatsUnchanged(Base):
    def test_existing_template_has_no_subtitle_or_result(self):
        p = self.plan(self.card(template="gym-decision-v1"))
        self.assertEqual(set(p["overlay"]), {"title", "label", "label_until", "stamp_px"})
        self.assertNotIn("questions", p)
        props = {"hook": {}}
        vo.text_props(p["overlay"], props)
        self.assertEqual(props, {"hook": {}})
        self.assertNotIn("Subtitle", vo.to_markdown(p, 1, self.cfg))

    def test_card_without_fields_keeps_its_notes_hash(self):
        secs = [{"heading": "", "paras": [{"text": "gym-decision-v1 · pull-up sets", "bold": False}]},
                {"heading": "Shot notes", "paras": [{"text": "IMG_0279 full set", "bold": False}]}]
        with mock.patch.object(vo.notion_api, "sections", lambda cfg, page: secs):
            c = vo.card_script(self.cfg, CARD)
        import hashlib
        self.assertEqual(c["notes_hash"], hashlib.sha1(json.dumps(
            ["gym-decision-v1", ["gym-decision-v1 · pull-up sets", "IMG_0279 full set"]]).encode()).hexdigest()[:10])
        self.assertNotIn("fields", c)


class ResearchCards(Base):
    def test_label_and_sections_are_read(self):
        secs = [{"heading": "", "paras": [{"text": "Research Voiceover · slow pull-ups", "bold": False}]},
                {"heading": "Citation", "paras": [{"text": "Smith et al., 2024", "bold": False}]},
                {"heading": "Approved result:", "paras": [{"text": "+3.4% lat thickness", "bold": False}]},
                {"heading": "Footage for Production", "paras": [{"text": "IMG_0279", "bold": False}]}]
        with mock.patch.object(vo.notion_api, "sections", lambda cfg, page: secs):
            c = vo.card_script(self.cfg, CARD)
        self.assertEqual(c["template"], "research-voiceover-v1")
        self.assertEqual(c["fields"], {"subtitle": "Smith et al., 2024", "result": "+3.4% lat thickness"})
        self.assertNotIn("Smith", c["shots"])
        secs[1]["paras"][0]["text"] = "Smith et al., 2025"  # an edited citation re-plans the card
        with mock.patch.object(vo.notion_api, "sections", lambda cfg, page: secs):
            self.assertNotEqual(vo.card_script(self.cfg, CARD)["notes_hash"], c["notes_hash"])

    def test_blank_result_section(self):
        secs = [{"heading": "", "paras": [{"text": "research-voiceover-v1", "bold": False}]},
                {"heading": "Citation", "paras": [{"text": "Smith et al., 2024", "bold": False}]}]
        with mock.patch.object(vo.notion_api, "sections", lambda cfg, page: secs):
            self.assertEqual(vo.card_script(self.cfg, CARD)["fields"], {"subtitle": "Smith et al., 2024", "result": ""})


CHECKIN = {"name": "Physique Check-in", "footage": "physique", "beats": [["setup", "s"]]}


class MergedWithCheckIns(Base):
    """Research templates next to physique check-ins (voiceover.templates.<id>.footage): both kinds of template keep
    their own rules on the same production path."""

    def setUp(self):
        super().setUp()
        self.cfg["voiceover"]["templates"]["progress-check-v1"] = CHECKIN
        self.cfg["data"] = Path(self.tmp.name)
        vo.configure(self.cfg)

    def test_templates_keep_footage_and_research_keys(self):
        r, c, g = (vo.TEMPLATES[k] for k in ("research-voiceover-v1", "progress-check-v1", "gym-decision-v1"))
        self.assertEqual((r["footage"], c["footage"], g["footage"]), ("workout", "physique", "workout"))
        self.assertEqual(r["subtitle"]["heading"], "Citation")
        self.assertEqual(r["result"]["heading"], "Approved result")
        self.assertTrue(r["examples_ok"])
        self.assertEqual((c["subtitle"], c["result"], c["examples_ok"], c["labels"]), (None, None, False, []))
        self.assertTrue(vo.physique_template("progress-check-v1"))
        self.assertFalse(vo.physique_template("research-voiceover-v1"))

    def run_plan_takes(self, cards, plans):
        """plan_takes over one matched take per card; build_plan returns plans[title]. Returns (built, block calls)."""
        st = {"takes": {f"t{i}": {"original": f"{i}.m4a", "status": "matched", "local": str(Path(self.tmp.name) / "n"),
                                  "match": {"card": c["url"]}} for i, c in enumerate(cards)}}
        built, blocks = [], []
        with mock.patch.object(vo, "library", lambda cfg: LIB), mock.patch.object(vo, "measurements", lambda cfg: {}), \
                mock.patch.object(vo, "build_plan", lambda cfg, t, c, lib, **k: built.append(c["title"])
                                  or plans.get(c["title"], {"blockers": []})), \
                mock.patch.object(vo, "to_markdown", lambda *a: ""), \
                mock.patch.object(vo, "blocker_on_card", lambda *a: None), \
                mock.patch.object(vo, "block", lambda cfg, ref, entry, reason, **kw: blocks.append((entry, kw["for_"]))), \
                mock.patch.object(vo, "log", lambda *a, **kw: None), \
                mock.patch.object(broll, "library_path", lambda cfg: Path(self.tmp.name) / "none.json"):
            vo.plan_takes(self.cfg, st, cards, False)
        return st, built, blocks

    def test_plan_takes_footage_gate_per_template(self):
        both = ["meal prep", "plated meals and portions"]  # one side filmed (meal prep), one not
        cards = [{"url": "u-check", "title": "Check-in", "template": "progress-check-v1", "notes_hash": "a",
                  "lifts": ["cardio"]},  # nothing filmed: a check-in plays over physique footage, never held for it
                 {"url": "u-res", "title": "Research", "template": "research-voiceover-v1", "notes_hash": "b",
                  "lifts": both},
                 {"url": "u-gym", "title": "Gym", "template": "gym-decision-v1", "notes_hash": "c", "lifts": both}]
        st, built, _ = self.run_plan_takes(cards, {})
        self.assertEqual(built, ["Check-in", "Research"])
        self.assertEqual([st["takes"][f"t{i}"]["status"] for i in range(3)], ["planned", "planned", "blocked"])
        self.assertEqual(st["takes"]["t2"]["footage_gaps"], ["plated meals and portions"])  # other formats: as before

    def test_card_questions_go_to_the_reviewer_other_blockers_to_the_creator(self):
        q = "the card's \"Citation\" section is empty. What study citation goes under the title?"
        gap = "physique footage runs out: 3 s of the read has no usable moving physique footage"
        cards = [{"url": "u-res", "title": "Research", "template": "research-voiceover-v1", "notes_hash": "b",
                  "lifts": ["pull-up"]},
                 {"url": "u-check", "title": "Check-in", "template": "progress-check-v1", "notes_hash": "a",
                  "lifts": []}]
        st, _, blocks = self.run_plan_takes(cards, {"Research": {"blockers": [q], "questions": [q]},
                                                    "Check-in": {"blockers": [gap]}})
        self.assertEqual(blocks, [("Question: Research", "reviewer"), ("Voiceover plan not posted: Check-in", "creator")])
        self.assertEqual([st["takes"][k]["status"] for k in ("t0", "t1")], ["blocked", "blocked"])

    def test_check_in_plan_has_no_research_text(self):
        p = self.plan(self.card(template="progress-check-v1", shots="Front and back poses."))
        self.assertEqual(set(p["overlay"]), {"title", "label", "label_until", "stamp_px"})
        self.assertNotIn("questions", p)
        reads = [b for b in p["template"]["beats"] if b["beat"] == "read"]
        self.assertTrue(reads and all(b.get("over") == "physique" for b in reads), p["template"]["beats"])
        self.assertFalse(any(x["what"].startswith(("workout", "footage")) for x in p["timeline"]), p["timeline"])


SHORT = Path(__file__).resolve().parent.parent / "render" / "src" / "Short.tsx"


class ResultOverlayRender(unittest.TestCase):
    """The result card under the title (Short.tsx), checked offline: the TSX isn't compiled or run here, so the source
    is read and its reveal timing is replayed frame by frame with the same formula."""

    def setUp(self):
        self.src = SHORT.read_text()
        start = self.src.index("{p.dataCard && p.dataCard.underTitle &&")
        self.block = self.src[start:self.src.index("{p.dataCard && !p.dataCard.underTitle &&")]

    @staticmethod
    def reveal(lines, length):  # mirrors resultReveal in Short.tsx (the source is checked below)
        if (lines - 1) * 8 + 9 < length:
            return 8, 9
        return 0, min(9, length // 3)

    @staticmethod
    def opacity(frame, delay, rise):  # mirrors Reveal: clamped 0→1 over `rise` frames from `delay`
        return 1.0 if rise <= 0 else min(1.0, max(0.0, (frame - delay) / rise))

    def test_reveal_formula_matches_the_source(self):
        self.assertIn("if ((lines - 1) * 8 + 9 < len) return { step: 8, rise: 9 };", self.src)
        self.assertIn("return { step: 0, rise: Math.min(9, Math.floor(len / 3)) };", self.src)
        self.assertIn("const p = rise <= 0 ? 1", self.src)
        self.assertIn("resultReveal(dc.lines.length, len)", self.block)
        self.assertIn("delay={i * step} rise={rise}", self.block)

    def test_every_line_is_fully_shown_before_the_card_leaves(self):
        for n in range(1, 11):
            for length in range(1, 301):
                step, rise = self.reveal(n, length)
                last = length - 1  # the card's last frame
                for i in range(n):
                    self.assertEqual(self.opacity(last, i * step, rise), 1.0, (n, length, i))

    def test_seven_lines_in_45_frames_show_together(self):
        step, rise = self.reveal(7, 45)
        self.assertEqual((step, rise), (0, 9))
        self.assertEqual([self.opacity(rise, i * step, rise) for i in range(7)], [1.0] * 7)  # all up at frame 9
        self.assertEqual(self.opacity(44, 6 * 8, 9), 0.0)  # the old fixed stagger never showed the 7th line

    def test_usual_cards_keep_the_staggered_reveal(self):
        # the research result is 1-2 lines shown up to 4 s: unchanged timing
        for n, length in ((1, 120), (2, 120), (2, 60), (3, 45)):
            self.assertEqual(self.reveal(n, length), (8, 9))

    def test_duplicate_lines_have_distinct_stable_keys(self):
        self.assertIn("key={`line${i}`}", self.block)
        self.assertNotIn("key={l}", self.block)

    def test_visible_subtitle_space_is_reserved_under_the_title(self):
        # the invisible copy uses the visible subtitle's own style object and text, inside the same 110 px-inset
        # box as the title, so it wraps to the same lines and takes exactly the same height
        self.assertIn('const SUBTITLE: React.CSSProperties = { fontWeight: 600, fontSize: 42, marginTop: 12 };', self.src)
        self.assertIn("<div style={SUBTITLE}>{p.hook.subtitle}</div>", self.src)  # persistent subtitle
        self.assertIn("<div style={{ ...SUBTITLE, ...edge(th, 0.8) }}>", self.src)  # subtitle that leaves at the cut
        self.assertIn('{underSubtitle && <div style={{ visibility: "hidden", ...SUBTITLE }}>{p.hook.subtitle}</div>}',
                      self.block)
        self.assertIn("left: 110, right: 110", self.block)
        # reserved only while the subtitle is on screen as the result appears: a citation that left at the cut
        # leaves the result where it was
        self.assertIn("const subtitleEnd = p.hook.subtitleUntil === undefined ? titleFrames : "
                      "Math.min(titleFrames, Math.round(p.hook.subtitleUntil * FPS));", self.block)
        self.assertIn("const underSubtitle = !!p.hook.subtitle && subtitleEnd > from;", self.block)
        self.assertLess(self.block.index("{p.hook.title}"), self.block.index("{underSubtitle &&"))
        self.assertLess(self.block.index("{underSubtitle &&"), self.block.index("dc.lines.map"))

    def test_other_data_cards_unchanged(self):
        other = self.src[self.src.index("{p.dataCard && !p.dataCard.underTitle &&"):]
        self.assertIn("{p.dataCard.lines.map((l, i) => <Reveal key={l} delay={i * 8}>{l}</Reveal>)}", other)


class FootageTags(unittest.TestCase):
    def test_tagging_rule_only_when_the_profile_has_scenes(self):
        self.assertEqual(broll.scenes_rule({}), "")
        rule = broll.scenes_rule({"meal prep": "portioning meals", "cardio": ""})
        self.assertIn("meal prep (portioning meals); cardio", rule)
        self.assertTrue(rule.endswith("\n"))

    def test_inventory_reads_scene_footage_as_footage(self):
        ents = [{"exercise": "meal prep: rice into boxes", "segments": [{"in": 0, "out": 24, "kind": "boxes"}]},
                {"exercise": "pull-up", "segments": [{"in": 12, "out": 44, "kind": "full set"}]}]
        txt = inventory.lifting_analysis(ents, ("meal prep",))
        self.assertIn("Footage: meal prep: rice into boxes.\nUsable: 0:00.0–0:24.0.", txt)
        self.assertIn("Lifting: pull-up.", txt)
        self.assertEqual(inventory.lifting_analysis(ents[1:]), inventory.lifting_analysis(ents[1:], ("meal prep",)))


if __name__ == "__main__":
    unittest.main()
