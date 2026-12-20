"""Reusable formats for live highlights, through the real path: the reviewer's log row writes a version down, its card is
approved once, and each clip that names it gets one complete plan or one grouped blocker. Offline fixtures only."""
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_production_cost as tpc  # noqa: E402
import autoedit as ae  # noqa: E402
import common  # noqa: E402
import live  # noqa: E402
import notion_api  # noqa: E402

TALK_B = ("My shoulders feel better since I slowed down every rep. I take three seconds on the way down. "
          "Nothing fancy at all.")
WORDS = tpc.WORDS + tpc.talk(TALK_B, 200.0)
SETS = {"0": tpc.one_set(1, "hammer curl", 120.0), "1": tpc.one_set(2, "cable row", 300.0)}


def talk_at(title, start, end, opening, closing) -> dict:
    return {"kind": "Mindset", "title": title, "start": start, "end": end, "set": None, "opening": opening, "closing": closing,
            "payoff": "a clear answer", "shown": "talking to camera", "others": None, "trims": []}


def lift_at(title, n, start) -> dict:
    return {"kind": "Lift", "title": title, "start": start, "end": start + 28, "set": n, "opening": "he sets up",
            "closing": "the weight is racked", "payoff": "a full clean set", "shown": "lifting", "others": None, "trims": []}


FOUND = {"candidates": [talk_at("How I Keep Going", 60.0, 71.5, "So people ask me", "That is the whole trick for me."),
                        lift_at("Six Clean Hammer Curls", 1, 120), lift_at("Cable Rows Done Right", 2, 300),
                        talk_at("Why I Slow Down Reps", 200.0, 209.0, "My shoulders feel better", "Nothing fancy at all.")],
         "banked": []}
TITLES = [c["title"] for c in FOUND["candidates"]]


class Formats(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(tpc, "WORDS", WORDS),):
            p.start()
            self.addCleanup(p.stop)
        self.w = w = tpc.World()
        w.lives({tpc.SID: w.live(sets=copy.deepcopy(SETS))})
        w.model.say["find moments"] = lambda p: copy.deepcopy(FOUND)
        w.props = {}
        real = w.render

        def render(cfg, job, props, out, post=None, title=None):
            w.props[props["hook"]["title"]] = copy.deepcopy(props)
            return real(cfg, job, props, out, post, title)
        w.render = render
        ctx = w.on()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        w.run_live()

    # -- what people do
    def turn(self, *steps):
        self.w.reset()
        self.w.notion.tick()
        for s in steps or (self.w.watch,):
            s()

    def cid(self, title) -> str:
        return next(notion_api.prop(p, "Candidate ID") for p in self.w.notion.rows(tpc.CAND_DB)
                    if title in notion_api.prop(p, "Candidate"))

    def keep(self, title, why="Keep it."):
        pid = self.w.row(self.cid(title))
        self.w.notion.set(pid, "Why", why)
        self.w.notion.set(pid, "Decision", "Keep")
        return pid

    def plan(self, title) -> dict | None:
        return next((x for x in self.w.plans() if x["plan"]["title"] == title), None)

    def approve(self, pid):
        """The reviewer's one approval line (a plan version or a format), with the property set too."""
        self.w.approve(pid)

    def reference(self, title, name) -> str:
        """Keep, approve and render a moment, then make it the reference of a format. Returns the format's card."""
        self.keep(title)
        self.turn()
        self.approve(self.w.card(title))
        self.turn()
        self.w.log_row(f"Format: {name}", ref=self.plan(title)["key"])
        self.turn()
        return next(p["id"] for p in self.w.notion.cards() if notion_api.prop(p, "Name").startswith(f"Reusable format: {name}"))

    def blocks(self) -> list:
        return [r for r in self.w.outbox() if r.get("type") == "Blocked"]

    def stored(self) -> dict:
        return live.formats(self.w.cfg)


class TheFlow(Formats):
    def test_one_approval_of_the_format_then_one_exact_plan_per_clip(self):
        talk, lift = self.reference(TITLES[0], "talk"), self.reference(TITLES[1], "lift")
        self.approve(talk), self.approve(lift)
        self.keep(TITLES[3], "format: talk v1"), self.keep(TITLES[2], "Use format: lift v1 here.")
        cards = len(self.w.notion.cards())
        self.turn()
        self.assertEqual(self.w.model.calls, [])  # no model call to match, fill or check a format
        self.assertEqual(len(self.w.notion.cards()), cards + 2)  # one exact plan each, and nothing to approve again
        a, b = self.plan(TITLES[3]), self.plan(TITLES[2])
        self.assertEqual([a["status"], b["status"]], ["pending", "pending"])  # each exact plan still needs approval
        self.assertEqual(a["plan"]["format_use"]["format"], "talk v1")
        self.assertEqual(b["plan"]["format_use"]["digest"], self.stored()["lift v1"]["digest"])
        text = "\n".join(self.w.notion.lines(self.w.card(TITLES[3])))
        self.assertIn("Format talk v1 (approved, digest", text)
        self.assertIn(f'title "{TITLES[3]}"', text)
        self.assertNotIn(TITLES[0], text)  # nothing of the reference leaks into the clip that reuses its format
        self.assertNotIn("trick", json.dumps(a["plan"]))
        self.assertNotIn("approved", a["plan"]["format_use"]["values"])
        self.turn()
        self.assertEqual((self.w.model.calls, self.w.local, self.w.notion.writes()), ([], [], []))
        reuse = [json.loads(x)["counts"].get("formats reused") for x in
                 (self.w.cfg["data"] / "production-runs.jsonl").read_text().splitlines()]
        self.assertEqual(sum(x or 0 for x in reuse), 2)

    def test_the_captions_recorded_are_the_ones_shown(self):
        talk = self.reference(TITLES[0], "talk")
        self.approve(talk)
        self.keep(TITLES[3], "format: talk v1")
        self.turn()
        p = self.plan(TITLES[3])["plan"]
        man = json.loads((self.w.cfg["data"] / "sources" / p["sid"] / "manifest.json").read_text())
        shown = live.shown_captions(p, man)
        upper = self.stored()["talk v1"]["def"]["layout"]["uppercase_captions"]
        self.assertEqual(p["format_use"]["values"]["captions"],
                         common.digest([g.upper() if upper else g for g in shown], 16))
        fixed = dict(p, fixes=[{"i": 0, "w": "Mine"}])  # a spelling fix changes what is shown, so what is recorded
        self.assertNotEqual(live.shown_captions(fixed, man), shown)
        self.assertNotEqual(common.digest(shown, 16), common.digest([w["w"] for w in man["transcript"]["words"]], 16))

    def test_a_release_or_a_render_alone_never_makes_a_format(self):
        self.keep(TITLES[0])
        self.turn()
        self.approve(self.w.card(TITLES[0]))
        self.turn()
        self.assertEqual(self.plan(TITLES[0])["status"], "rendered")
        self.assertEqual(self.stored(), {})


def normal(props: dict) -> dict:
    """Render props without the folder names, which carry the clip's id."""
    p = {k: copy.deepcopy(v) for k, v in props.items() if k != "_meta"}
    p["voice"], p["hook"]["src"] = Path(p["voice"]).name, Path(p["hook"]["src"]).name
    for s in p["shots"]:
        s["src"] = Path(s["src"]).name
    p["words"] = [[w["w"], w["start"], w["end"]] for w in p["words"]]
    return p


EXPECTED = {  # fixed by hand: a change here is a change to what an approved format looks like
    TITLES[3]: {"durationInSeconds": 9.7, "voice": "voice.m4a", "theme": {"font": "Barlow"},
                "hook": {"src": "clean.mp4", "startFrom": 0, "end": 4.1, "title": "Why I Slow Down Reps", "subtitle": None,
                         "persistTitle": True},
                "shots": [{"src": "clean.mp4", "at": 4.1, "startFrom": 4.1}],
                "words": [[w, round(0.1 + 0.4 * i, 2), round(0.45 + 0.4 * i, 2)] for i, w in enumerate(TALK_B.split())]},
    TITLES[2]: {"durationInSeconds": 30.5, "voice": "voice.m4a", "theme": {"font": "Barlow"},
                "hook": {"src": "clean.mp4", "startFrom": 0, "end": 3.5, "title": "Cable Rows Done Right", "subtitle": None,
                         "persistTitle": True},
                "shots": [{"src": "clean.mp4", "at": 3.5, "startFrom": 3.5}], "words": []}}


class RenderProps(Formats):
    def test_each_format_renders_its_fixed_props(self):
        self.approve(self.reference(TITLES[0], "talk")), self.approve(self.reference(TITLES[1], "lift"))
        self.keep(TITLES[3], "format: talk v1"), self.keep(TITLES[2], "format: lift v1")
        self.turn()
        self.approve(self.w.card(TITLES[3])), self.approve(self.w.card(TITLES[2]))
        self.turn()
        self.assertEqual(self.w.model.calls, [])
        for t, want in EXPECTED.items():
            self.assertEqual(normal(self.w.props[t]), want)


class CleanRuns(unittest.TestCase):
    def test_two_clean_runs_give_the_same_plan_and_props(self):
        def once():
            t = RenderProps("test_each_format_renders_its_fixed_props")
            try:
                t.setUp()
                t.test_each_format_renders_its_fixed_props()
                plans = {x["plan"]["title"]: x["plan"] for x in t.w.plans()}
                ids = {k: (p["live"]["clip"], p["live"]["evidence"], p["source"]["filename"], p["sid"])
                       for k, p in plans.items()}
                return plans, ids, {k: normal(v) for k, v in t.w.props.items()}
            finally:
                t.doCleanups()
        one, two = once(), once()
        # the same recording in another folder, with other file times: the same clip ids, evidence, file names and plans
        self.assertEqual(one[1], two[1])
        self.assertEqual(one, two)


class Held(Formats):
    """What stops a format is reported once, for the clips that use it only, and nothing is put in its place."""

    def setUp(self):
        super().setUp()
        self.fmt = self.reference(TITLES[0], "talk")

    def use(self, title=TITLES[3], why="format: talk v1"):
        n = len(self.blocks()), len(self.w.notion.cards())
        pid = self.keep(title, why)
        self.turn()
        return pid, self.blocks()[n[0]:], len(self.w.notion.cards()) - n[1]

    def test_before_its_approval_one_blocker_then_one_plan(self):
        _, b, cards = self.use()
        self.assertEqual((len(b), cards, self.plan(TITLES[3])), (1, 0, None))
        self.assertIn("not approved yet", b[0]["details"])
        self.turn()
        self.assertEqual(self.w.model.calls, [])
        self.assertEqual(len(self.blocks()), 1)  # said once
        self.approve(self.fmt)  # the only thing that changes is the format's card
        self.turn()
        self.assertEqual(self.plan(TITLES[3])["plan"]["format_use"]["format"], "talk v1")
        self.assertEqual(self.plan(TITLES[3])["version"], 1)

    def test_retired_by_its_review_or_by_archiving(self):
        self.approve(self.fmt)
        self.assertIsNone(live.format_problem(self.w.cfg, "talk v1", fresh=True))
        self.w.notion.set(self.fmt, "Pre-edit review", "Changes requested")
        self.assertIn("retired", live.format_problem(self.w.cfg, "talk v1", fresh=True))
        self.approve(self.fmt)
        self.w.notion.pages[self.fmt]["archived"] = True
        _, b, cards = self.use()
        self.assertEqual((len(b), cards), (1, 0))
        self.assertIn("retired", b[0]["details"])

    def test_only_the_reviewers_own_format_line_approves_it(self):
        def problem():
            return live.format_problem(self.w.cfg, "talk v1", fresh=True)
        self.w.notion.set(self.fmt, "Pre-edit review", "Approved")  # the property alone
        self.assertIn("not approved yet", problem())
        line = tpc.approval_line(self.w.notion, self.fmt)
        self.assertTrue(line.startswith("Approve format talk v1 · "), line)
        self.w.notion.comment(self.fmt, line, tpc.OSE)  # someone else's line
        self.assertIn("wasn't written by Dot's own Notion account", problem())
        self.w.notion.comments[self.fmt].clear()
        for text in (line[:-12] + "0123456789ab", line.replace("v1", "v2"), f"{line} after the next live"):
            self.w.notion.comment(self.fmt, text)  # another digest, another version, or words that only contain it
            self.assertIn("not approved yet", problem(), text)
            self.w.notion.comments[self.fmt].clear()
        self.w.notion.set(self.fmt, "Pre-edit review", "Pending")
        self.w.approve(self.fmt, prop=False)  # the reviewer's own line alone
        self.assertIsNone(problem())

    def test_a_missing_and_a_changed_asset_are_told_apart(self):
        self.approve(self.fmt)
        f = self.w.render_dir / "src/Short.tsx"
        was = f.read_text()
        f.write_text(was + " // moved the title")
        self.assertIn("approved with another version of: src/Short.tsx", live.format_problem(self.w.cfg, "talk v1", fresh=True))
        f.unlink()
        self.assertIn("missing on this machine: src/Short.tsx", live.format_problem(self.w.cfg, "talk v1", fresh=True))
        f.write_text(was)
        self.assertIsNone(live.format_problem(self.w.cfg, "talk v1", fresh=True))
        self.w.cfg["theme"] = {"font": "Barlow", "titleTop": 300}
        self.assertIn("another version of: theme", live.format_problem(self.w.cfg, "talk v1", fresh=True))

    def test_an_asset_changed_while_a_plan_waits_holds_only_that_clip(self):
        self.approve(self.fmt)
        self.use()
        self.use(TITLES[1], "Keep it.")  # no format
        (self.w.render_dir / "package-lock.json").write_text("upgraded")
        self.approve(self.w.card(TITLES[3])), self.approve(self.w.card(TITLES[1]))
        n = len(self.blocks())
        self.turn()
        self.assertEqual((self.plan(TITLES[3])["status"], self.plan(TITLES[1])["status"]), ("pending", "rendered"))
        self.assertEqual(len(self.blocks()), n + 1)
        self.assertIn("package-lock.json", self.blocks()[-1]["details"])
        self.assertEqual(self.w.local.count("render"), 1)
        self.turn()
        self.assertEqual(len(self.blocks()), n + 1)
        (self.w.render_dir / "package-lock.json").write_text("renderer package-lock.json")  # put back: it goes on by itself
        self.turn()
        self.assertEqual(self.plan(TITLES[3])["status"], "rendered")
        self.assertEqual(self.w.model.calls, [])

    def test_a_held_clip_goes_on_as_a_one_off_when_the_reviewer_says_so(self):
        self.approve(self.fmt)
        self.use()
        (self.w.render_dir / "src/Root.tsx").write_text("changed")
        pid = self.w.card(TITLES[3])
        self.approve(pid)
        self.turn()
        self.w.notion.write_under(pid, "Dot's notes", ["format: one-off"])
        self.w.notion.set(pid, "Pre-edit review", "Changes requested")
        self.turn()
        p = self.plan(TITLES[3])
        self.assertEqual((p["version"], p["status"]), (2, "pending"))  # reviewed on its own, not slipped through
        self.assertNotIn("format_use", p["plan"])
        self.assertIn("a one-off", "\n".join(p["plan"]["flags"]))
        self.assertEqual(self.w.model.calls, [])

    def test_an_edit_on_the_formats_card_during_its_review_isnt_approved_by_accident(self):
        self.w.notion.edit_line(self.fmt, "rules.slots.title_lines: 2", "rules.slots.title_lines: 3")
        self.approve(self.fmt)
        _, b, cards = self.use()
        self.assertEqual((len(b), cards), (1, 0))
        self.assertIn("was edited", b[0]["details"])

    def test_the_stored_rules_must_match_their_digest(self):
        self.approve(self.fmt)
        st = self.stored()
        st["talk v1"]["def"]["rules"]["slots"]["title_lines"] = 9
        common.write_json(self.w.cfg["data"] / live.FORMATS, st)
        self.assertIn("don't match their digest", live.format_problem(self.w.cfg, "talk v1", fresh=True))

    def test_another_reference_is_a_new_version_and_the_old_one_stays(self):
        self.approve(self.fmt)
        one = copy.deepcopy(self.stored()["talk v1"])
        self.w.log_row("Format: talk", ref=self.plan(TITLES[0])["key"])
        n = len(self.w.notion.cards())
        self.turn()
        self.assertEqual((list(self.stored()), len(self.w.notion.cards())), (["talk v1"], n))  # the same request: no new version
        self.reference(TITLES[3], "talk")
        self.assertEqual(sorted(self.stored()), ["talk v1", "talk v2"])
        self.assertEqual(self.stored()["talk v1"]["def"], one["def"])
        self.assertEqual(self.stored()["talk v1"]["digest"], one["digest"])
        self.assertIsNone(live.format_problem(self.w.cfg, "talk v1", fresh=True))
        self.assertIn("not approved yet", live.format_problem(self.w.cfg, "talk v2", fresh=True))

    def test_everything_wrong_with_a_match_is_one_blocker_and_no_card(self):
        self.approve(self.fmt)
        self.w.cfg["metricool"]["networks"] = ["tiktok", "youtube"]
        st = self.w.state()
        c = next(c for c in st["lives"][tpc.SID]["candidates"] if c["title"] == TITLES[3])
        c["title"] = "A Very Long Title That Keeps Going And Going Until It Can Never Fit On Two Lines Of The Screen"
        (self.w.cfg["data"] / "live.json").write_text(json.dumps(st))
        _, b, cards = self.use()
        self.assertEqual((len(b), cards, len(self.w.plans())), (1, 0, 1))
        self.assertIn("doesn't fit 2 lines", b[0]["details"])
        self.assertIn("not youtube", b[0]["details"])

    def test_the_wrong_kind_of_clip(self):
        self.approve(self.fmt)
        _, b, cards = self.use(TITLES[1])
        self.assertEqual((len(b), cards), (1, 0))
        self.assertIn("is for a conversation, and this clip is a lift", b[0]["details"])

    def test_a_version_is_never_picked_for_the_reviewer(self):
        self.approve(self.fmt)
        pid, b, cards = self.use(why="format: talk")
        self.assertEqual((len(b), cards), (1, 0))
        self.assertIn("which version", b[0]["details"])
        self.w.notion.set(pid, "Why", "format: talk v1")
        self.turn()
        self.assertEqual(self.plan(TITLES[3])["version"], 1)


class Proposing(Formats):
    def setUp(self):
        super().setUp()
        self.keep(TITLES[0])
        self.turn()

    def ask(self, ref, who="Dot"):
        pid = self.w.log_row("Format: talk", ref=ref, who=who)
        self.turn()
        return self.w.notion.prop(pid, "Reply")

    def test_the_reference_must_be_rendered_and_chosen_by_the_reviewer(self):
        key = self.plan(TITLES[0])["key"]
        self.assertIn("Not done", self.ask(key))
        self.approve(self.w.card(TITLES[0]))
        self.turn()
        self.assertIn("Not done: only Dot", self.ask(key, who="Ose"))
        self.assertIn("Not done", self.ask("src_0000#c1"))
        (self.w.render_dir / "src/index.ts").unlink()
        self.assertIn("missing", self.ask(key))
        self.assertEqual(self.stored(), {})
        self.assertEqual(self.w.model.calls, [])

    def test_a_lost_reply_from_notion_doesnt_make_a_second_card(self):
        self.approve(self.w.card(TITLES[0]))
        self.turn()
        self.w.notion.faults.append(("after", lambda m, p, b: m == "POST" and p == "pages" and "Reusable" in json.dumps(b),
                                     TimeoutError("lost")))
        self.w.log_row("Format: talk", ref=self.plan(TITLES[0])["key"])
        self.turn()
        self.turn()
        cards = [p for p in self.w.notion.cards() if notion_api.prop(p, "Name").startswith("Reusable")]
        self.assertEqual(len(cards), 1)
        self.approve(cards[0]["id"])
        self.assertIsNone(live.format_problem(self.w.cfg, "talk v1", fresh=True))


class Bounds(unittest.TestCase):
    """The slots' limits on exact inputs, one at a time."""

    def fmt(self, kind="conversation"):
        s = copy.deepcopy(live.SHAPES[kind])
        s["slots"]["duration_s"][1] = 180
        return {"def": {"kind": kind, "name": "x", "version": 1, "platforms": ["tiktok"], "rules": s,
                        "layout": {"uppercase_captions": True}}}

    def plan(self, **kw):
        return {"title": "Short Title", "networks": ["tiktok"], "duration_s": 30.0, "mode": "full_take", "broll": [],
                "live": {"lift": False, "trims": []}, **kw}

    def talk(self, text="I just show up and do the first set."):
        return {"transcript": {"words": tpc.talk(text, 0.0)}}

    def test_five_completed_reps_fit_and_four_plus_an_attempt_dont(self):
        p = self.plan(live={"lift": True, "trims": []})
        self.assertEqual(live.format_misfit(self.fmt("lift"), p, {}, 5), [])
        self.assertEqual(live.format_misfit(self.fmt("lift"), p, {}, 4), ["4 completed reps; format x v1 needs 5"])
        self.assertIn("no completed reps", live.format_misfit(self.fmt("lift"), p, {}, None)[0])

    def test_a_lift_has_no_captions(self):
        p = self.plan(live={"lift": True, "trims": []})
        self.assertIn("has no captions", live.format_misfit(self.fmt("lift"), p, self.talk(), 5)[0])

    def test_a_caption_that_cannot_fit(self):
        self.assertEqual(live.format_misfit(self.fmt(), self.plan(), self.talk(), None), [])
        long = "electroencephalographically electroencephalographically electroencephalographically " * 2
        self.assertIn("a caption doesn't fit 3 lines", live.format_misfit(self.fmt(), self.plan(), self.talk(long), None)[0])

    def test_duration_trims_and_platforms(self):
        f = self.fmt()
        for p, want in ((self.plan(duration_s=7.9), "the clip is 7.9 s"), (self.plan(duration_s=180.5), "the clip is 180.5 s"),
                        (self.plan(live={"lift": False, "trims": [1, 2, 3]}), "3 trims"), (self.plan(networks=["tiktok", "instagram"]),
                        "not instagram"), (self.plan(networks=[]), "without platforms"), (self.plan(title=" "), "needs a title"),
                        (self.plan(subtitle="More"), "no subtitle"), (self.plan(broll=[{"clip": "a"}]), "without B-roll")):
            got = live.format_misfit(f, p, self.talk(), None)
            self.assertEqual(len(got), 1, got)
            self.assertIn(want, got[0])

    def test_naming_a_format(self):
        self.assertEqual(live.asked_format(["Keep it", ""]), (None, None))
        self.assertEqual(live.asked_format(["Use Format: Talk v2."]), ("talk v2", None))
        self.assertEqual(live.asked_format(["format: one-off"]), ("one-off", None))
        self.assertIn("more than one", live.asked_format(["format: a v1", "format: b v1"])[1])
        self.assertIn("which version", live.asked_format(["format: talk"])[1])

    def test_captions_are_grouped_as_the_renderer_groups_them(self):
        w = tpc.talk("one two three four five six seven eight. nine ten, eleven", 0.0)
        self.assertEqual(live.caption_groups(w), ["one two three four five", "six seven eight.", "nine ten,", "eleven"])


if __name__ == "__main__":
    unittest.main()
