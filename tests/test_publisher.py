"""ADR-0018: post times, dry runs and learning when to post. Nothing leaves the Mac: Telegram and rclone are stand-ins.

Run: .venv/bin/python -m unittest tests.test_publisher
"""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import agent, publisher, timing, trial
from cards.creator import skillbook, slots
from cards.db import server
from cards.interfaces import telegram
from cards.media import metricool, share
from tests import test_telegram
from tests.test_cards import setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)

NY = ZoneInfo("America/New_York")
TIMES = {"times": ["07:30", "10:00", "12:00", "18:00"], "most_per_day": 3, "apart_minutes": 150, "lead_minutes": 30}
COPY = {"title": "Heel down", "caption": "Keep the heel down.", "hashtags": ["#squat"]}


def at(day, clock):
    return datetime.fromisoformat(f"2027-01-{day:02} {clock}").replace(tzinfo=NY)


class Base(test_telegram.Base):
    def setUp(self):
        super().setUp()
        f = self.home / "profile.json"
        before = f.read_text()
        f.write_text(json.dumps({**json.loads(before), "metricool": {"timezone": "America/New_York"}}))
        self.addCleanup(f.write_text, before)
        self.times(TIMES)
        self.addCleanup(lambda: slots.path().unlink(missing_ok=True))
        self.sql("update deliveries set state = 'done', lease_expires_at = null returning 1")
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        self.sql("update settings set daily_runs = 100000 returning 1")

    def times(self, cfg):
        slots.path().write_text(json.dumps(cfg))

    def job(self, name):
        return self.con["cards_listener"].execute("select start_next_job(%s)", [Jsonb({name: 60})]).fetchone()[0]


class Times(Base):
    def fill(self, n, start, kind=None):
        taken = []
        for _ in range(n):
            taken.append((slots.next_free(taken, start, kind), False))
        return [t for t, _ in taken]

    def test_three_a_day_never_ten_and_twelve_and_every_time_gets_its_turn(self):
        got = self.fill(24, at(4, "00:01"))
        days = {}
        for t in got:
            days.setdefault(t.date(), []).append(f"{t:%H:%M}")
        self.assertTrue(all(len(d) <= 3 and not {"10:00", "12:00"} <= set(d) for d in days.values()), days)
        used = {t: sum(d.count(t) for d in days.values()) for t in TIMES["times"]}
        self.assertTrue(all(used.values()), used)
        self.assertLessEqual(abs(used["10:00"] - used["12:00"]), 2, used)
        self.assertEqual(len(set(got)), 24)

    def test_a_time_that_is_too_soon_is_not_used(self):
        self.assertEqual(slots.next_free([], at(4, "17:45")), at(5, "07:30"))

    def test_a_kind_of_clip_can_have_its_own_days_and_times(self):
        self.times({**TIMES, "for": {"meal": {"days": ["sun"], "times": ["12:00"]}}})
        self.assertEqual(slots.next_free([], at(4, "09:00"), "meal"), at(10, "12:00"))
        self.assertEqual(slots.next_free([], at(4, "09:00"), "live_lift"), at(4, "10:00"))

    def test_one_place_a_day_is_kept_for_the_daily_kind(self):
        self.times({**TIMES, "daily": "bake"})
        taken = [(t, False) for t in self.fill(6, at(4, "00:01"))]
        self.assertEqual([t.day for t, _ in taken], [4, 4, 5, 5, 6, 6])
        for day in (4, 5, 6, 7):                                                                # the first day without one, one a day
            t = slots.next_free(taken, at(4, "00:01"), shows=True)
            self.assertEqual(t.day, day)
            taken.append((t, True))
        self.assertEqual([slots.next_free(taken, at(4, "00:01")).day], [7])                     # and then the rest of that day is free
        with self.assertRaises(ValueError):
            slots.read(json.dumps({**TIMES, "daily": "dancing"}))

    def test_a_clip_with_a_last_day_may_use_the_kept_place_but_not_a_later_day(self):
        self.times({**TIMES, "daily": "bake"})
        taken = [(t, False) for t in self.fill(6, at(4, "00:01"))]                                # two a day on 4, 5 and 6
        self.assertEqual(slots.next_free(taken, at(4, "00:01")).day, 7)
        self.assertEqual(slots.next_free(taken, at(4, "00:01"), by=at(5, "00:00").date()).day, 4)
        full = taken + [(slots.next_free(taken, at(d, "00:01"), by=at(d, "00:00").date()), False) for d in (4, 5)]
        self.assertIsNone(slots.next_free(full, at(4, "00:01"), by=at(5, "00:00").date()))

    def test_wrong_settings_are_refused(self):
        for bad in ({}, {"times": ["7:30"]}, {"times": ["07:30"], "days": ["monday"]}, {"times": ["07:30"], "most_per_day": 0},
                    {"times": ["07:30"], "for": {"meal": {"most_per_day": 2}}}, {"times": ["07:30"], "posting": True}):
            with self.assertRaises(ValueError, msg=bad):
                slots.read(json.dumps(bad))


class Approved(Base):
    def approve(self):
        """A clip with a real file, approved with one tap."""
        card = self.pick()
        clip = Path(self.cloud) / "final.mp4"
        clip.write_bytes(b"video")
        self.sql("update card_versions set proposed_time = null where card_id = %s returning 1", card)
        with mock.patch.object(type(self), "edit", type(self).edit):
            source = self.sql("select source_id from cards where id = %s", card)[0][0]
            self.punch("editor", card, 3, "pass", proof={"clip_path": str(clip), "video_sha256": sha("video"), "edit_sha256": sha("plan"),
                       "duration_s": 28, "summary": "note", "copy": test_telegram.test_cards.COPY,
                       "used": [{"source": source, "start_s": 10, "end_s": 38, "how": "picture"}]})
        self.check(card)
        self.review(card)
        self.sql("update deliveries set state = 'done', lease_expires_at = null where consumer = 'agents' returning 1")
        self.connect()
        self.call("cards_admin", "telegram_send", card)
        self.round()
        m = self.sql("select id from messages where card_id = %s and kind = 'clip'", card)[0][0]
        self.update(data=f"m{m}:pass")
        return card, clip

    def publish(self, job):
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": job["token"]}), mock.patch.object(share, "opens", return_value=True):
            agent.Agent().publisher()
        return self.con["cards_listener"].execute("select finish_job(%s, 'ok')", [job["run"]]).fetchone()[0]


class Posts(Approved):
    def test_the_post_is_the_approved_words_and_says_what_is_wrong(self):
        long = {**COPY, "title": "x" * 95}
        proof = {"post_time": "2027-01-05T12:30:00+00:00", "platforms": ["facebook", "tiktok", "youtube"],
                 "copy": {"facebook": COPY, "tiktok": long, "youtube": long}}
        got = publisher.build(proof, "https://d/x", 120, 1000, "America/New_York", at(4, "09:00"))
        self.assertEqual(got["youtube"]["send"]["text"], "Keep the heel down.\n\n#squat")
        self.assertEqual(got["youtube"]["send"]["publicationDate"], {"dateTime": "2027-01-05T07:30:00", "timezone": "America/New_York"})
        self.assertIs(got["youtube"]["send"]["youtubeData"]["madeForKids"], False)
        self.assertEqual(got["youtube"]["faults"], [])
        self.assertIn("120 s", got["facebook"]["faults"][0])
        self.assertIn("95 characters", got["tiktok"]["faults"][0])
        self.assertIn("passed", publisher.build(proof, "https://d/x", 30, 1, "UTC", at(6, "09:00"))["youtube"]["faults"][0])

    def test_an_approval_gets_the_next_time_and_one_dry_run_and_nothing_is_posted(self):
        card, _ = self.approve()
        said = self.api.said()[-1]["text"]
        self.assertIn("Approved for", said)
        self.assertIn("nothing is posted", said)
        planned = next(t for t, c, *_ in slots.planned(self.con["cards_admin"]) if c == card)
        self.assertIn(f"{planned.astimezone(NY):%H:%M}", TIMES["times"])
        job = self.job("publisher")
        self.assertEqual((job["agent"], job["card"]), ("publisher", card))
        self.assertEqual(self.publish(job), "done")
        posts = self.sql("select posts from dry_runs where card_id = %s", card)[0][0]
        self.assertTrue(posts)
        self.assertEqual([x["faults"] for x in posts.values()], [[]] * len(posts))
        self.assertEqual(self.sql("select count(*) from posts where card_id = %s", card), [(0,)])
        self.assertEqual(self.sql("select status, step from cards where id = %s", card), [("open", 7)])
        self.round()
        self.assertIn("Dry run, nothing was posted", self.api.said()[-1]["text"])
        self.assertIsNone(self.job("publisher"))                                                # once per approval

    def test_a_changed_file_is_told_and_not_linked(self):
        card, clip = self.approve()
        clip.write_bytes(b"other")
        self.publish(self.job("publisher"))
        posts = self.sql("select posts from dry_runs where card_id = %s", card)[0][0]
        self.assertTrue(all("not the one that was approved" in x["faults"][0] and x["send"]["media"] == [] for x in posts.values()))

    def test_the_same_lesson_waits_and_the_admin_sees_why(self):
        self.times({**TIMES, "same_lesson_days": 30})
        now = datetime.now().astimezone()
        self.sql("insert into published (platform, key, url, title, posted_at) values ('tiktok', 'near', 'u', 'Waiting on a machine', %s) returning id", now - timedelta(days=10))
        self.addCleanup(self.sql, "delete from published where key = 'near' returning 1")
        card = self.pick()
        self.edit(card)
        self.check(card)
        job = self.job("critic")
        c = self.call("cards_agent", "my_job", job["token"])["cards"][0]
        folder = Path(self.cloud)

        def claude(a, task, where, tools, env, *more):
            line = next(x for x in task.splitlines() if "Waiting on a machine" in x)
            Path(env["ANSWER"]).write_text(json.dumps({"number": int(line.split(".")[0]), "why": "same advice"}))
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": job["token"]}), mock.patch.object(agent.Agent, "claude", claude):
            near = agent.Agent().same_lesson(c, folder)
        self.assertEqual((near["about"], near["why"]), ("Waiting on a machine", "same advice"))
        self.call("cards_agent", "punch", job["token"], card, 1, 5, "pass", None,
                  {"scores": {}, "defects": [], "close_to": near}, "fine")
        self.con["cards_listener"].execute("select finish_job(%s, 'ok')", [job["run"]])
        when = slots.for_card(self.con["cards_admin"], card, 1)
        self.assertEqual((when.astimezone(NY).date() - (now - timedelta(days=10)).astimezone(NY).date()).days, 30)
        with server.connect("cards_telegram", row_factory=test_telegram.dict_row) as con:
            self.assertIn("Waiting on a machine", telegram.clip_text(con, {"card_id": card, "version": 1, "link": "x"}))

    def test_no_dry_run_while_posting_is_on(self):
        card, _ = self.approve()
        job = self.job("publisher")
        self.posting(True)
        with self.refused("posting_on"):
            self.con["cards_publisher"].execute("select dry_run(%s, %s, 1, %s, 'x')", [job["token"], card, Jsonb({"tiktok": {}})])


class Sending(Approved):
    """Posting on, with a stand-in for Metricool that remembers what it was given."""

    def setUp(self):
        super().setUp()
        f = self.home / "profile.json"
        f.write_text(json.dumps({**json.loads(f.read_text()), "metricool": {"timezone": "America/New_York", "brand": 1}}))
        self.calls, self.spoil, self.fail = [], {}, {}

        def call(tool, wanted, name, model, provider, folder):
            step, platform = name.split("-")
            self.calls.append(name)
            if name in self.fail:
                raise self.fail[name]
            info = json.loads(wanted["info"])
            return {**info, "id": 7, "uuid": f"u-{platform}", "media": ["https://static/x.mp4"], **self.spoil.get(name, {})}, {}
        p = mock.patch.object(metricool, "_call", call)
        p.start()
        self.addCleanup(p.stop)

    def states(self, card):
        return dict(self.sql("select platform, state from posts where card_id = %s", card))

    def on(self):
        self.posting(True)
        return self.approve()[0]

    def test_a_draft_is_checked_then_scheduled_then_seen_live(self):
        card = self.on()
        platforms = self.sql("select proof -> 'platforms' from punches where card_id = %s and step = 6", card)[0][0]
        self.assertEqual(self.publish(self.job("publisher")), "done")
        self.assertEqual(self.states(card), {p: "scheduled" for p in platforms})
        self.assertEqual(self.calls, [f"{step}-{p}" for p in platforms for step in ("draft", "release")])
        self.assertIsNone(self.job("publisher"))                                                # nothing is sent twice
        for p in platforms:
            copy, when = self.sql("select copy, scheduled_time from posts where card_id = %s and platform = %s", card, p)[0]
            url = {"tiktok": "https://www.tiktok.com/@x/video/99%s", "youtube": "https://youtube.com/shorts/abcdefgh%s"}[p] % str(card).zfill(3)
            self.con["cards_listener"].execute("select save_results(%s, %s::jsonb)", [p, json.dumps([
                {"url": url, "title": copy["title"], "caption": copy["caption"] + " #x", "posted_at": when.isoformat(), "numbers": {}}])])
        self.assertEqual(self.con["cards_listener"].execute("select confirm_posts()").fetchone()[0], len(platforms))
        self.assertEqual(self.sql("select status from cards where id = %s", card), [("posted",)])
        self.assertEqual(self.sql("select count(*) from published where card_id = %s", card), [(len(platforms),)])

    def test_a_changed_word_stays_a_draft_and_never_holds_the_others(self):
        self.spoil = {"draft-tiktok": {"text": "Other words"}}
        self.fail = {"draft-youtube": ValueError("Metricool refused: no")}
        card = self.on()
        self.publish(self.job("publisher"))
        self.assertEqual(self.states(card), {"tiktok": "unclear", "youtube": "failed"})
        self.assertNotIn("release-tiktok", self.calls)
        self.assertIn("differs from what was approved in: text", self.sql("select reason from messages where card_id = %s order by id desc limit 1", card)[0][0])
        self.assertIsNone(self.job("publisher"))

    def test_a_fault_holds_the_whole_clip(self):
        self.posting(True)
        card, clip = self.approve()
        clip.write_bytes(b"other")
        self.publish(self.job("publisher"))
        self.assertEqual((self.calls, self.states(card)), ([], {}))
        self.assertEqual(self.sql("select status, stuck_owner from cards where id = %s", card), [("stuck", "admin")])

    def test_a_clip_one_platform_does_not_take_goes_to_the_others_with_one_tap(self):
        self.posting(True)
        card, _ = self.approve()
        time = self.sql("select proof ->> 'post_time' from punches where card_id = %s and step = 6 and result = 'pass'", card)
        with mock.patch.dict(publisher.LIMITS["tiktok"], {"seconds": (3, 20)}):
            self.publish(self.job("publisher"))
            self.assertEqual(self.states(card), {})
            self.round()
            said = self.api.said()[-1]
            self.assertIn("Post to the others: it goes to YouTube at the time you approved", said["text"])
            self.assertEqual([[b["text"] for b in row] for row in said["reply_markup"]["inline_keyboard"]], [["Post to the others"], ["Try again", "Drop"]])
            m = self.sql("select id from messages where card_id = %s and kind = 'alert'", card)[0][0]
            self.update(data=f"m{m}:others")
            self.assertIn("Only on YouTube", self.api.said()[-1]["text"])
            self.publish(self.job("publisher"))
        self.assertEqual(self.states(card), {"youtube": "scheduled"})
        self.assertEqual(self.sql("select proof ->> 'post_time' from punches where card_id = %s and step = 6 and result = 'pass' order by id desc limit 1", card), time)
        self.update(data=f"m{m}:others")                                                        # a button works once
        self.assertIn("already answered", self.api.said()[-1]["text"])

    def test_a_fault_everywhere_offers_no_others(self):
        self.posting(True)
        card, clip = self.approve()
        clip.write_bytes(b"other")
        self.publish(self.job("publisher"))
        self.round()
        self.assertNotIn("Post to the others", self.api.said()[-1]["text"])
        m = self.sql("select id from messages where card_id = %s and kind = 'alert'", card)[0][0]
        clip.write_bytes(b"video")
        self.update(data=f"m{m}:again")
        self.publish(self.job("publisher"))
        self.assertEqual(set(self.states(card).values()), {"scheduled"})

    def test_an_approval_still_waiting_for_its_dry_run_is_not_released_either(self):
        card, _ = self.approve()
        self.posting(True)
        self.assertIsNone(self.job("publisher"))
        self.assertEqual(self.states(card), {})
        self.call("cards_admin", "send_approved", card)
        self.publish(self.job("publisher"))
        self.assertEqual(set(self.states(card).values()), {"scheduled"})

    def test_turning_posting_on_releases_nothing_by_itself(self):
        card, _ = self.approve()
        self.publish(self.job("publisher"))                                                    # its dry run
        with self.refused("posting_off"):
            self.call("cards_admin", "send_approved", card)
        self.posting(True)
        self.assertIsNone(self.job("publisher"))
        self.call("cards_admin", "send_approved", card)
        self.publish(self.job("publisher"))
        self.assertEqual(set(self.states(card).values()), {"scheduled"})
        with self.refused("already_sent"):
            self.call("cards_admin", "send_approved", card)


class Drafts(unittest.TestCase):
    """A stand-in for Metricool: what the session's stream would hold."""

    def setUp(self):
        self.info = {"providers": [{"network": "tiktok"}], "text": "Keep the heel down. 💪", "media": ["https://d/x"], "draft": True, "autoPublish": False,
                     "publicationDate": {"dateTime": "2027-01-05T07:30:00", "timezone": "America/New_York"}, "tiktokData": {"title": "Heel"}}
        self.wanted = {"blogId": "1", "date": "2027-01-05T07:30:00-05:00", "info": json.dumps(self.info)}

    def stream(self, args=None, result=None, error=False, calls=1):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        f = Path(folder.name) / "s.jsonl"
        text = json.dumps({"data": {**self.info, "uuid": "9", "media": ["https://static/x.mp4"]}}) if result is None else result
        use = [{"type": "tool_use", "id": str(n), "name": metricool.CREATE, "input": args or self.wanted} for n in range(calls)]
        rows = [{"subtype": "init", "tools": [metricool.CREATE]}, {"message": {"content": use}}]
        if result != "":
            rows.append({"message": {"content": [{"type": "tool_result", "tool_use_id": "0", "is_error": error, "content": text}]}})
        f.write_text("\n".join(json.dumps(r) for r in rows))
        return f

    def test_the_servers_answer_is_compared_with_what_was_approved(self):
        post = metricool.answer(self.stream(), self.wanted)
        self.assertEqual(metricool.differences(post, self.info), [])
        self.assertEqual(metricool.differences({**post, "text": "Other", "draft": False, "tiktokData": {}}, self.info), ["text", "draft", "tiktokData.title"])

    def test_only_a_clear_no_may_be_tried_again(self):
        for bad in ({"calls": 0}, {"result": "no such brand", "error": True}):
            with self.assertRaises(ValueError):
                metricool.answer(self.stream(**bad), self.wanted)
        for unsure in ({"calls": 2}, {"result": ""}, {"result": "fine!"}, {"args": {**self.wanted, "info": "{}"}}):
            with self.assertRaises(metricool.Unclear, msg=unsure):
                metricool.answer(self.stream(**unsure), self.wanted)


class Learning(Base):
    def setUp(self):
        super().setUp()
        for t in ("feedback", "results", "published"):
            self.sql(f"delete from {t} returning 1")
        self.sql("update proposals set state = 'declined' where state in ('trying', 'tried') returning 1")

    def post(self, n, views, clock="12:00", age=7, platform="tiktok"):
        up = datetime.combine((datetime.now() - timedelta(days=30 + n)).date(), datetime.strptime(clock, "%H:%M").time(), NY)
        i = self.sql("insert into published (platform, key, url, title, posted_at) values (%s, %s, 'u', 'Squats', %s) returning id", platform, f"k{n}", up)[0][0]
        self.sql("insert into results (published_id, day, numbers) values (%s, %s, %s) returning 1", i, up.date() + timedelta(days=age), Jsonb({"views": views}))

    def test_posts_are_compared_at_the_same_age_with_their_own_platform(self):
        for n in range(6):
            self.post(n, 200 if n < 2 else 100, "18:00" if n < 2 else "07:30")
        self.post(6, 90000, "18:00", age=60)                                                    # read too late to compare
        posts = [dict(zip(("clip", "platform", "posted_at", "type", "about", "views", "read_on"), r)) for r in self.sql("select * from week_old_posts()")]
        got = timing.summary([{**p, "posted_at": p["posted_at"].isoformat(), "views": float(p["views"])} for p in posts], "America/New_York")
        self.assertEqual({g["time"]: (g["clips"], g["against_usual"]) for g in got["by_time"]}, {"07:00": (4, 1.0), "18:00": (2, 2.0)})

    def test_enough_new_posts_ask_the_strategist_once_and_a_yes_writes_the_times(self):
        ask = lambda n: self.con["cards_listener"].execute("select review_timing(%s)", [n]).fetchone()[0]      # noqa: E731
        for n in range(5):
            self.post(n, 100)
        self.assertIsNone(ask(6))
        first = ask(5)
        self.assertIsNotNone(first)
        self.assertIsNone(ask(5))
        job = self.job("strategist")
        context = self.call("cards_agent", "my_job", job["token"])
        self.assertEqual((context["feedback"][0]["kind"], len(context["timing"])), ("timing", 5))
        self.assertIn(slots.NAME, skillbook.editable())
        p = self.con["cards_agent"].execute("select strategist_answer(%s, 'Evenings do better', %s, %s, '\"12:00\"', '\"13:00\"')",
                                            [job["token"], Jsonb([first]), slots.NAME]).fetchone()[0]["proposal"]
        self.con["cards_listener"].execute("select finish_job(%s, 'ok')", [job["run"]])
        job = self.job("trial")
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": job["token"]}):
            trial.run(agent.Agent())                                                            # no clip is edited for it
        self.con["cards_listener"].execute("select finish_job(%s, 'ok')", [job["run"]])
        self.assertEqual(self.sql("select state, cost_usd from proposals where id = %s", p), [("tried", 0)])
        self.assertEqual(slots.load()["times"], TIMES["times"])
        row = dict(zip(("skill", "old_text", "new_text"), self.sql("select skill, old_text, new_text from proposals where id = %s", p)[0]))
        before, _ = skillbook.apply(row)
        self.assertEqual(slots.load()["times"], ["07:30", "10:00", "13:00", "18:00"])
        skillbook.restore({**row, "version_before": before})
        self.assertEqual(slots.load(), TIMES)
        with self.assertRaises(ValueError):
            skillbook.apply({**row, "new_text": '"noon"'})
        self.assertEqual(slots.load(), TIMES)


if __name__ == "__main__":
    unittest.main()
