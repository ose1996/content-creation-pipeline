"""What the admin is told and asked, and one clip that waits for the Producer (ADR-0023).

Run: .venv/bin/python -m unittest tests.test_told
"""
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest import mock

from cards.agents import agent, card_tools
from cards.creator import slots
from cards.interfaces import telegram
from cards.media import clip, drive
from tests import test_telegram
from tests.test_cards import setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)

PLAN = [[0, 0.4, "Drop", 1], [0.5, 0.9, "the", 1], [1, 1.4, "weight", 1], [1.5, 2, "gradually.", 1]]


def said(text, start, step=0.3):
    return [[start + i * step, start + i * step + 0.05, w, 1] for i, w in enumerate(text.split())]


class Heard(unittest.TestCase):
    def test_a_phrase_made_up_again_and_again_after_the_voice_does_not_count(self):
        loop = said("you know it's just going to be better " * 5, 5)
        self.assertEqual(clip.really_heard(PLAN, PLAN + loop), PLAN)

    def test_other_words_after_the_voice_still_count(self):
        real = said("thanks for joining guys how are you doing today", 5)
        self.assertEqual(clip.really_heard(PLAN, PLAN + real), PLAN + real)

    def test_a_phrase_repeated_where_speech_is_planned_stays(self):
        plan = said("one more rep come on " * 4, 0)
        self.assertEqual(clip.really_heard(plan, plan), plan)


class Plain(unittest.TestCase):
    def test_a_failed_check_is_told_without_its_technical_words(self):
        text = telegram.plain('planned_words: 63% of the planned words heard again in the finished file; last_word: planned "a", heard "b; c"')
        self.assertEqual(text, "The automatic check says not all of your words were heard in the finished video and your last words were not heard at the end")
        self.assertEqual(telegram.plain("Is this public?"), "Is this public?")


class Told(test_telegram.Base):
    def setUp(self):
        super().setUp()
        self.sql("update deliveries set state = 'done', lease_expires_at = null returning 1")
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")

    def job(self, name="producer"):
        self.sql("update deliveries d set state = 'done' from events e where e.id = d.event_id and e.type = 'source.received' returning 1")
        return self.con["cards_listener"].execute("select start_next_job(%s)", [test_telegram.test_cards.Jsonb({name: 60, f"{name}.second_look": 60})]).fetchone()[0]

    def held(self):
        """A clip the checks sent back until its redos were used up, with a real file."""
        card, _ = self.limit("checks")
        f = Path(self.cloud) / "held.mp4"
        f.write_bytes(b"held")
        self.sql("update card_versions set clip_path = %s, video_sha256 = %s where card_id = %s and version = 3 returning 1", str(f), sha("held"), card)
        return card

    def ran(self, job, choice, reason):
        """The Producer's run on one clip, with a stand-in for the model that calls the decide tool."""
        seen = {}

        def claude(a, task, folder, tools, env, *more, **kw):
            seen.update(task=task, tools=tools)
            with mock.patch.dict(os.environ, {**env, "WHO": "x"}), mock.patch.object(card_tools, "serve") as serve:
                card_tools.main()
            tool = next(t for t in serve.call_args.args[0] if t[0] == "decide")[3]
            seen["said"] = tool(choice, reason)
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": job["token"]}), mock.patch.object(agent.Agent, "claude", claude):
            agent.Agent().producer()
        return seen, self.con["cards_listener"].execute("select finish_job(%s, 'ok')", [job["run"]]).fetchone()[0]

    def test_a_clip_a_check_stopped_is_watched_by_the_admin_and_then_goes_on(self):
        self.connect()
        card = self.held()
        self.round()
        self.assertEqual(self.api.said(), [])                                              # the Producer decides first
        job = self.job()
        self.assertEqual(job["card"], card)
        with self.assertRaisesRegex(ValueError, "Ask the admin"):
            self.ran(job, "send", "It looks fine")
        seen, end = self.ran(job, "ask", "Are you talking after your last word?")
        self.assertEqual((seen["tools"], end), ("card_tools", "done"))
        self.assertIn("Decide about this clip only", seen["task"])
        self.round()
        text = self.api.said()[-1]["text"]
        for part in ("needs you", "Are you talking after your last word?", "Why it was held: Captions do not match", "Watch it: https://drive.example/"):
            self.assertIn(part, text)
        m = self.sql("select id from messages where card_id = %s and kind = 'alert'", card)[0][0]
        self.update(data=f"m{m}:answer")
        self.update(text="The clip is good")
        seen, end = self.ran(self.job(), "send", "The admin watched it")
        self.assertIn("The clip is good", seen["task"])
        self.assertEqual((end, self.state(card)), ("done", ("open", 6, 3)))
        self.assertEqual(self.sql("select critic_not_satisfied from card_versions where card_id = %s and version = 3", card), [(None,)])

    def test_a_video_ends_with_a_summary_and_its_question_is_acted_on(self):
        self.connect()
        source = self.source()
        token = self.token("producer", source)
        self.pick(source, token)
        aside = {"label": "I want to compete", "start_s": 500, "end_s": 520, "kind": "live_audio", "reason": "Personal", "rescue": "A yes from them"}
        shelf = self.call("cards_agent", "shelve", token, test_telegram.test_cards.Jsonb(aside))["shelf"]
        self.call("cards_agent", "ask_shelf", token, shelf, "You said you want to compete. May that be public?")
        self.call("cards_agent", "producer_done", token, "SECRET internal note")
        self.round()
        asked, summary = [x["text"] for x in self.api.said()[-2:]]
        self.assertIn("May that be public?", asked)
        for part in ("has been reviewed", "Clips being made:\n- ", "- I want to compete: A yes from them"):
            self.assertIn(part, summary)
        self.assertNotIn("SECRET", summary)
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        m = self.sql("select id from messages where shelf_id = %s", shelf)[0][0]
        self.update(data=f"m{m}:answer")
        self.update(text="Yes, in 2027")
        job = self.job()
        self.assertEqual(job["pass"], "second_look")
        shelved = self.call("cards_agent", "my_job", job["token"])["shelved"]
        self.assertEqual((shelved["answer"], shelved["question"][:8]), ("Yes, in 2027", "You said"))
        self.assertEqual(self.call("cards_agent", "second_look", job["token"], "make", "They want it public")["result"], "pass")

    def test_no_leaves_it_on_the_shelf(self):
        self.connect()
        token = self.token("producer", self.source())
        shelf = self.call("cards_agent", "shelve", token, test_telegram.test_cards.Jsonb(
            {"label": "Family", "start_s": 540, "end_s": 560, "kind": "live_audio", "reason": "Personal"}))["shelf"]
        self.call("cards_agent", "ask_shelf", token, shelf, "Do you want a family post?")
        self.round()
        m = self.sql("select id from messages where shelf_id = %s", shelf)[0][0]
        self.update(data=f"m{m}:no")
        self.assertIn("It stays set aside", self.api.said()[-1]["text"])
        self.assertEqual(self.sql("select state, kind, look, answer from shelf where id = %s", shelf), [("shelved", "live_audio", None, "no")])

    def test_a_last_day_goes_from_the_shelf_to_the_clip_and_its_time(self):
        today = self.sql("select current_date")[0][0]
        by = today + timedelta(days=3)
        token = self.token("producer", self.source())
        J = test_telegram.test_cards.Jsonb
        shelf = self.call("cards_agent", "shelve", token, J({"label": "Holiday", "start_s": 400, "end_s": 430, "kind": "live_audio", "reason": "Personal",
                                                             "use_by": str(by), "use_by_why": "It is about the holidays"}))["shelf"]
        self.call("cards_agent", "ask_shelf", token, shelf, "Do you want this?")
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        self.call("cards_admin", "answer_shelf", shelf, "Yes")
        card = self.call("cards_agent", "second_look", self.job()["token"], "make", "Good")["card"]
        self.assertEqual(self.sql("select post_by, post_by_why from cards where id = %s", card), [(by, "It is about the holidays")])
        self.sql("update cards set step = 6 where id = %s returning 1", card)
        self.sql("update card_versions set copy = '{}' where card_id = %s returning 1", card)
        f = self.home / "profile.json"
        self.addCleanup(f.write_text, f.read_text())
        f.write_text(json.dumps({**json.loads(f.read_text()), "metricool": {"timezone": "America/New_York"}}))
        slots.path().write_text(json.dumps({"times": ["09:00", "18:00"], "most_per_day": 1}))
        self.addCleanup(slots.path().unlink)
        full = [(datetime.combine(today + timedelta(days=n), time(9), slots.zone()), 0, "x", False) for n in range(8)]
        m = {"card_id": card, "version": 1, "link": "L"}
        with mock.patch.object(slots, "planned", return_value=[x for x in full if x[0].date() != today + timedelta(days=2)]):
            text = telegram.clip_text(self.tg, m)
            self.assertIn(f"Post time if you approve now: {today + timedelta(days=2):%a %d %b}", text)
            self.assertIn(f"Post by {by:%a %d %b}: It is about the holidays", text)
            self.assertNotIn("nothing is free", text)
        with mock.patch.object(slots, "planned", return_value=full):
            self.assertIn("nothing is free before it", telegram.clip_text(self.tg, m))

    def test_a_clip_near_its_last_day_is_reminded_of_once(self):
        self.connect()
        card = self.ready()
        self.call("cards_admin", "set_post_by", card, self.sql("select current_date + 1")[0][0], "It is about New Year")
        remind = lambda: self.call("cards_listener", "remind_post_by")
        self.assertEqual(remind(), 0)                                                       # it only just came
        self.age_events("card_id = %s", 1, card)
        self.assertEqual((remind(), remind()), (1, 0))
        self.round()
        self.assertIn("It is about New Year", self.api.said()[-1]["text"])

    def test_a_date_that_passed_or_has_no_reason_is_refused(self):
        plan = test_telegram.test_cards.PLAN
        for extra in ({"post_by": "2020-01-01", "post_by_why": "old"}, {"post_by": "2099-01-01"}, {"post_by": "soon", "post_by_why": "x"}):
            with self.refused("bad_proof"):
                self.pick(plan={**plan, **extra})

    def test_an_upload_that_takes_too_long_is_a_failed_try(self):
        with mock.patch.object(drive.subprocess, "run", side_effect=subprocess.TimeoutExpired("rclone", 1800)):
            with self.assertRaisesRegex(ValueError, "longer than 30 minutes"):
                drive._rclone("copyto", timeout=1800)


if __name__ == "__main__":
    unittest.main()
