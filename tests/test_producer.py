"""ADR-0016: the Producer's main work in passes. Picture, words and match save what they find; only the review makes cards.

Run: .venv/bin/python -m unittest tests.test_producer
"""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import agent, mcp, producer_tools
from cards.runtime import launcher
from tests import test_listener
from tests.test_cards import PLAN, setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)

ALL = {"producer": 60, "producer.picture": 60, "producer.words": 60, "producer.match": 60}
DAY = "2026-12-06 18:00+00"
MOMENT = {"label": "Why I pause", "start_s": 100, "end_s": 140, "point": "Pauses take the bounce away", "hook": "I pause every rep",
          "stay": "He shows the set right after", "type": "live_moment"}


class Base(test_listener.Base):
    def setUp(self):
        super().setUp()
        self.live = self.call("cards_listener", "add_source", "/tmp/live.mov", sha(f"live{id(self)}"), 600, None, "live", DAY)

    def job(self, agents=ALL, want=None):
        j = self.next(agents)
        self.assertIsNotNone(j)
        self.assertEqual((j["agent"], j["source"], j["pass"]), ("producer", self.live, want))
        return j

    def agent_call(self, job, fn, *args):
        q = f"select {fn}({', '.join(['%s'] * (len(args) + 1))})"
        return self.con["cards_agent"].execute(q, [job["token"], *[Jsonb(a) if isinstance(a, (dict, list)) else a for a in args]]).fetchone()[0]

    def kind(self):
        return self.sql("select name, views from footage_kinds where not retired and views is not null order by name limit 1")[0]

    def footage(self, day=DAY):
        broll = self.call("cards_listener", "add_source", "/tmp/b.mov", sha(f"broll{day}{id(self)}"), 60, None, "broll", day)
        kind, _ = self.kind()
        return self.con["cards_listener"].execute("select add_footage(%s, %s, 2, 30, 'one set', null, %s)", [broll, kind, day]).fetchone()[0]


class Order(Base):
    def test_the_passes_run_in_order_and_hand_the_video_on(self):
        picture = self.job(want="picture")
        with self.refused("wrong_actor"):
            self.agent_call(picture, "propose", MOMENT)
        kind, views = self.kind()
        self.assertEqual(self.agent_call(picture, "see", [{"start_s": 90, "end_s": 150, "what": "a hard set", "kind": kind, "view": views[0]},
                                                          {"start_s": 0, "end_s": 20, "what": "talks to the camera"}]), 2)
        with self.refused("bad_proof"):
            self.agent_call(picture, "see", [{"start_s": 0, "end_s": 20, "what": "x", "kind": "no such kind"}])
        self.agent_call(picture, "pass_done", "The whole video is seen")
        self.assertEqual(self.finish(picture), "next")

        words = self.job(want="words")
        context = self.call("cards_agent", "my_job", words["token"])
        self.assertEqual([x["what"] for x in context["seen"]], ["talks to the camera", "a hard set"])
        moment = self.agent_call(words, "propose", MOMENT)["moment"]
        with self.refused("same_moment"):
            self.agent_call(words, "propose", {**MOMENT, "start_s": 105})
        with self.refused("wrong_actor"):
            self.agent_call(words, "pick_moment", "x", 1, 2, "p", "w", "live_moment", PLAN)
        with self.refused("wrong_actor"):
            self.agent_call(words, "shelve", {"reason": "weak"})
        self.agent_call(words, "pass_done", "One moment")
        self.assertEqual(self.finish(words), "next")

        match = self.job(want="match")
        with self.refused("bad_proof"):
            self.agent_call(match, "match_footage", moment, [{"footage": self.footage("2026-11-01 10:00+00"), "use": "the set"}], "Another day")
        same = self.footage()
        with self.refused("bad_proof"):
            self.agent_call(match, "match_footage", moment, [{"start_s": 590, "end_s": 700, "use": "past the end"}], "x")
        self.agent_call(match, "match_footage", moment, [{"footage": same, "use": "the set he means"}, {"start_s": 300, "end_s": 330, "use": "his face"}],
                        "The set from the same day")
        self.agent_call(match, "pass_done", "Matched")
        self.assertEqual(self.finish(match), "next")

        review = self.job(want=None)
        context = self.call("cards_agent", "my_job", review["token"])
        self.assertEqual([(m["id"], m["left"], m["footage"][0]["footage"]) for m in context["moments"]], [(moment, True, same)])
        with self.refused("moments_left"):
            self.agent_call(review, "producer_done", "Nothing")
        card = self.agent_call(review, "pick_moment", "Why I pause", 100, 140, "Pauses", "Fits", "live_moment",
                               {**PLAN, "footage": [{"footage": same, "use": "the set he means"}]})["card"]
        self.agent_call(review, "producer_done", "One card")
        self.assertEqual(self.finish(review), "done")
        self.assertEqual(self.sql("select plan -> 'footage' -> 0 ->> 'footage' from cards where id = %s", card), [(str(same),)])
        self.assertIsNone(self.next(ALL))
        editor = self.next({"editor": 60})
        self.assertEqual([x["what"] for x in self.call("cards_agent", "my_job", editor["token"])["seen"]], ["talks to the camera", "a hard set"])

    def test_only_the_passes_that_are_on_run(self):
        self.job({"producer": 60, "producer.words": 60}, "words")
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        self.sql("update deliveries set state = 'pending' where state = 'leased' returning 1")
        self.job({"producer": 60}, None)                                                # alone: no moments, no match
        self.assertEqual(launcher.switches({"producer": {"seconds": 9, "passes": ["review", "words"]}}), {"producer": 9, "producer.words": 9})
        self.assertEqual(launcher.switches({"producer": {"seconds": 9}}), {"producer": 9, "producer.second_look": 9})

    def test_a_pass_that_ends_without_done_is_tried_again(self):
        self.assertEqual(self.finish(self.job(want="picture")), "retry")
        self.job(want="picture")

    def test_a_shelved_or_dropped_moment_is_answered_and_a_new_production_starts_over(self):
        words = self.job({"producer": 60, "producer.words": 60}, "words")
        self.agent_call(words, "propose", MOMENT)
        self.agent_call(words, "pass_done", "One")
        self.finish(words)
        review = self.job({"producer": 60}, None)
        self.agent_call(review, "shelve", {"label": "Why I pause", "start_s": 100, "end_s": 140, "reason": "Off the brief", "off_direction": True})
        self.agent_call(review, "producer_done", "Dropped the one moment")
        self.call("cards_admin", "produce", self.live)
        self.assertEqual(self.sql("select count(*) from candidates where source_id = %s", self.live), [(0,)])
        self.assertEqual(self.sql("select count(*) from passes_done where source_id = %s", self.live), [(0,)])


class Covers(Base):
    """ADR-0017: a clip covers what is said in it, not everything between its first and last line."""
    def pick(self, job, start, end, stretches=(), label="x"):
        return self.agent_call(job, "pick_moment", label, start, end, "p", "w", "live_moment", {**PLAN, "stretches": list(stretches)})

    def far_apart(self, *more):
        return [{"start_s": 100, "end_s": 140, "use": "both"}, {"start_s": 480, "end_s": 495, "use": "both"}, *more]

    def test_a_moment_between_two_lines_of_another_clip_is_still_free(self):
        words = self.job({"producer": 60, "producer.words": 60}, "words")
        between = self.agent_call(words, "propose", {**MOMENT, "start_s": 200, "end_s": 330})["moment"]
        self.agent_call(words, "pass_done", "One")
        self.finish(words)
        review = self.job({"producer": 60}, None)
        self.pick(review, 100, 495, self.far_apart())
        self.assertEqual(self.sql("select uncovered(%s)", self.live), [(between,)])
        with self.refused("moments_left"):
            self.agent_call(review, "producer_done", "Done")
        self.pick(review, 200, 330)
        self.agent_call(review, "producer_done", "Both")

    def test_the_same_words_are_still_refused(self):
        review = self.job({"producer": 60}, None)
        self.pick(review, 100, 495, self.far_apart())
        with self.refused("same_moment"):
            self.pick(review, 102, 138)
        with self.refused("same_moment"):
            self.pick(review, 100, 495, self.far_apart())
        self.pick(review, 300, 340)
        with self.refused("same_moment"):                          # a picture stretch elsewhere doesn't make it another clip
            self.pick(review, 301, 340, [{"start_s": 500, "end_s": 520, "use": "picture"}])

    def test_the_review_gets_more_for_more_moments(self):
        words = self.job({"producer": 60, "producer.words": 60}, "words")
        for n in range(30):
            self.agent_call(words, "propose", {**MOMENT, "start_s": 10 * n, "end_s": 10 * n + 8})
        self.agent_call(words, "pass_done", "Thirty")
        self.finish(words)
        review = self.job({"producer": 60}, None)
        limits = []
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": review["token"]}), \
                mock.patch.object(agent.Agent, "claude", lambda _s, *a, **k: limits.append(k.get("budget"))):
            a = agent.Agent()
            self.addCleanup(a.con.close)
            a.producer()
        self.assertEqual(limits, [3.05])


class Tools(Base):
    def test_the_review_passes_a_moments_footage_on_and_the_editor_sees_what_was_seen(self):
        folder = self.home / "producer/test"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "card.json").write_text(json.dumps({"source": self.live, "near": [0, 600], "footage": [], "sources": {}}))
        (folder / "job.json").write_text(json.dumps({"seen": [{"start_s": 1, "end_s": 5, "kind": None, "view": None, "what": "waves", "people": "",
                                                               "sound": ""}], "posted": [], "shelf": [],
                                                     "moments": [{"id": 7, "footage": [{"footage": 3, "use": "the set"},
                                                                                       {"start_s": 9, "end_s": 20, "use": "raises"}]}]}))
        seen = {}
        asked = []
        with mock.patch.dict(os.environ, {"PDIR": str(folder), "PASS": "review", "WHO": "test", "CARDS_TOKEN": "t"}), \
                mock.patch.object(producer_tools, "serve", side_effect=lambda t, who: seen.update({n: f for n, _, _, f in t})), \
                mock.patch.object(producer_tools.Producer, "ask", lambda _s, *a: asked.append(a) or {"card": 1}):
            producer_tools.main()
            self.assertEqual(seen["seen"](0, 10), "1-5 s  : waves")
            seen["pick"](label="l", start=1, end=2, point="p", why="w", type="live_moment", plan={"hook": "h"}, moment=7)
            self.assertEqual(asked[-1][-1], {"hook": "h", "footage": [{"footage": 3, "use": "the set"}],
                                             "stretches": [{"start_s": 9, "end_s": 20, "use": "picture", "note": "raises"}]})
            with self.assertRaisesRegex(ValueError, "no moment 8"):
                seen["pick"](label="l", start=1, end=2, point="p", why="w", type="live_moment", plan={}, moment=8)

    def test_every_pass_takes_its_calls_through_the_tool_checker(self):
        folder = self.home / "producer/test2"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "card.json").write_text(json.dumps({"source": self.live, "near": [0, 600], "footage": [], "sources": {}}))
        (folder / "job.json").write_text(json.dumps({"seen": [], "posted": [], "shelf": [], "moments": []}))
        calls = {"picture": ("save", {"items": [{"start_s": 1, "end_s": 2, "what": "a set"}]}), "words": ("save", {"moment": MOMENT}),
                 "match": ("match", {"moment": 1, "footage": [{"start_s": 1, "end_s": 2, "use": "the set"}], "note": "n"}),
                 "review": ("pick", {"label": "l", "start": 1, "end": 2, "point": "p", "why": "w", "type": "live_moment",
                                     "plan": {"hook": "h", "stretches": [{"start_s": 1}]}})}
        for step, (name, args) in calls.items():
            schemas = {}
            with mock.patch.dict(os.environ, {"PDIR": str(folder), "PASS": step, "WHO": "test", "CARDS_TOKEN": "t"}), \
                    mock.patch.object(producer_tools, "serve", side_effect=lambda t, who: schemas.update({n: s for n, _, s, _ in t})):
                producer_tools.main()
            self.assertIsNone(mcp.wrong(schemas[name], args), step)
            self.assertIsNone(mcp.wrong(schemas["done"], {"note": "n"}), step)
        self.assertEqual(mcp.wrong(schemas["shelve"], {"item": "not an object"}), "item must be an object")

    def test_an_agents_tools_get_the_ffmpeg_and_the_database_it_was_given(self):
        picture = self.job(want="picture")
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": picture["token"]}):
            a = agent.Agent()
            self.addCleanup(a.con.close)
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": picture["token"], "CARDS_FFMPEG": "/x/ffmpeg", "CARDS_PORT": "5999"}), \
                mock.patch.object(agent.runner, "run", return_value={}), mock.patch.object(a, "log_call"):
            a.claude("task", self.home, "producer_tools", {"PASS": "picture"})
        env = json.loads((self.home / "mcp.json").read_text())["mcpServers"]["clip"]["env"]
        self.assertEqual((env["CARDS_FFMPEG"], env["CARDS_PORT"], env["PASS"]), ("/x/ffmpeg", "5999", "picture"))

    def test_the_tools_reach_the_database_with_what_a_model_sends(self):
        folder = self.home / "producer/test3"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "card.json").write_text(json.dumps({"source": self.live, "near": [0, 600], "footage": [], "sources": {}}))
        (folder / "job.json").write_text(json.dumps({"seen": [], "posted": [], "shelf": [], "moments": []}))

        def tools(step, token):
            got = {}
            with mock.patch.dict(os.environ, {"PDIR": str(folder), "PASS": step, "WHO": "test", "CARDS_TOKEN": token}), \
                    mock.patch.object(producer_tools, "serve", side_effect=lambda t, who: got.update({n: f for n, _, _, f in t})):
                producer_tools.main()
            return got
        words = self.job({"producer": 60, "producer.words": 60}, "words")
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": words["token"]}):
            t = tools("words", words["token"])
            t["save"]({**MOMENT, "start_s": 100.5, "end_s": 140.25})              # numbers as a model sends them
            t["done"]("One")
        self.finish(words)
        review = self.job({"producer": 60}, None)
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": review["token"]}):
            t = tools("review", review["token"])
            self.assertEqual(json.loads(t["pick"](label="Why I pause", start=100.5, end=140.25, point="p", why="w", type="live_moment",
                                                  plan={"hook": "h", "stay": "s"}))["result"], "pass")
            with self.assertRaisesRegex(ValueError, "no moment 2"):
                t["pick"](label="Again", start=101.0, end=140.0, point="p", why="w", type="live_moment", plan={}, moment=2.0)
            with self.assertRaisesRegex(ValueError, "Card #"):
                t["pick"](label="Again", start=101.0, end=140.0, point="p", why="w", type="live_moment", plan={"hook": "h", "stay": "s"})
            self.assertIn("You are done", t["done"]("One card"))

    def test_each_pass_is_told_what_it_does(self):
        picture = self.job(want="picture")
        tasks = []
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": picture["token"]}), \
                mock.patch.object(agent.Agent, "claude", lambda _s, task, *a, **k: tasks.append((task, k.get("budget")))):
            a = agent.Agent()
            self.addCleanup(a.con.close)
            a.producer()
        self.assertTrue(tasks[0][0].startswith("Picture pass."))
        self.assertIn("Footage kinds:", tasks[0][0])


if __name__ == "__main__":
    unittest.main()
