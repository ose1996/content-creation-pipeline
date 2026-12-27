"""ADR-0021: a clip is made for one platform and posted on all of them.

Run: .venv/bin/python -m unittest tests.test_platform
"""
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import agent, timing
from cards.media import media
from cards.runtime import launcher
from tests import test_listener
from tests.test_cards import setUpModule, tearDownModule  # noqa: F401  (unittest runs these)

ON = {"strategist.platform": 60, "editor": 60}
CHOICE = ("tiktok", "It is a quick opinion", "Open on the opinion. Keep it short.")


class Base(test_listener.Base):
    def choose(self, job, *choice):
        self.con["cards_agent"].execute("select choose_platform(%s, %s, %s, %s)", [job["token"], *(choice or CHOICE)])

    def plan_of(self, card):
        return self.sql("select plan from cards where id = %s", card)[0][0]


class Choice(Base):
    def test_the_platform_is_chosen_before_the_editor_starts(self):
        card = self.pick()
        job = self.next(ON)
        self.assertEqual((job["agent"], job["pass"], job["card"]), ("strategist", "platform", card))
        context = self.con["cards_agent"].execute("select my_job(%s)", [job["token"]]).fetchone()[0]
        self.assertEqual(context["cards"][0]["id"], card)
        self.assertIsInstance(context["made_for"], list)
        with self.refused("bad_proof"):
            self.choose(job, "myspace", "why", "how")
        self.choose(job)
        with self.refused("step_closed"):
            self.choose(job)
        self.assertEqual(self.finish(job), "next")
        self.assertEqual((self.plan_of(card)["made_for"], self.plan_of(card)["made_for_how"]), (CHOICE[0], CHOICE[2]))
        self.assertEqual(self.next(ON)["agent"], "editor")

    def test_a_clip_is_made_without_a_platform_after_two_tries(self):
        card = self.pick()
        self.assertEqual(self.finish(self.next(ON), "crashed"), "retry")
        self.assertEqual(self.finish(self.next(ON), "ok"), "next")
        self.assertNotIn("made_for", self.plan_of(card))
        self.assertEqual(self.next(ON)["agent"], "editor")

    def test_switched_off_the_editor_starts_at_once(self):
        self.pick()
        self.assertEqual(self.next({"editor": 60})["agent"], "editor")
        self.assertEqual(launcher.switches({"strategist": {"seconds": 9, "passes": ["platform"]}}), {"strategist.platform": 9})
        self.assertEqual(launcher.switches({"strategist": {"seconds": 9, "passes": ["platform", "skills"]}}), {"strategist.platform": 9, "strategist": 9})


class Run(Base):
    def test_the_strategist_sees_the_moment_and_its_choice_is_saved(self):
        card = self.pick()
        job, given = self.next(ON), {}

        def claude(a, task, folder, tools, env, budget=None, prompt=None):
            given.update(task=task, tools=tools, prompt=prompt)
            media.save(Path(env["ANSWER"]), dict(zip(("platform", "why", "how"), CHOICE)))
        with mock.patch.dict("os.environ", CARDS_TOKEN=job["token"]), mock.patch.object(agent.Agent, "claude", claude):
            agent.Agent().platform()
        self.assertEqual((given["tools"], given["prompt"]), ("platform_tools", "platform"))
        self.assertIn("Made for each platform lately", given["task"])
        self.assertEqual(self.plan_of(card)["made_for"], "tiktok")

    def test_results_are_shown_by_the_platform_a_clip_was_made_for(self):
        posts = [{"clip": f"card {n}", "platform": p, "posted_at": "2027-01-05T12:00:00+00:00", "type": "x", "about": "a", "made_for": "tiktok" if n < 3 else None,
                  "views": 200 if n < 3 and p == "tiktok" else 100} for n in range(9) for p in ("tiktok", "youtube")]
        found = {(r["made_for"], r["platform"]): r["against_usual"] for r in timing.summary(posts, "UTC")["by_made_for"]}
        self.assertEqual(found, {("tiktok", "tiktok"): 2.0, ("tiktok", "youtube"): 1.0})
        json.dumps(timing.summary(posts, "UTC"))


if __name__ == "__main__":
    unittest.main()
