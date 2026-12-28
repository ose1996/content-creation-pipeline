"""ADR-0018: post times, dry runs and learning when to post. Nothing leaves the Mac: Telegram and rclone are stand-ins.

Run: .venv/bin/python -m unittest tests.test_publisher
"""
import base64
from datetime import datetime, timedelta
import hashlib
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import agent, publisher, timing, trial
from cards.creator import skillbook, slots
from cards.db import server
from cards.interfaces import telegram
from cards.media import account, metricool, share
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
        self.calls, self.spoil, self.fail, self.planner = [], {}, {}, []

        def call(tool, args):
            if tool == "getScheduledPosts":
                self.calls.append("look")
                return {"data": self.planner}
            info = json.loads(args["info"])
            platform = info["providers"][0]["network"]
            self.calls.append(name := f"{'draft' if tool == 'createScheduledPost' else 'release'}-{platform}")
            if name in self.fail:
                raise self.fail[name]
            return {"data": {**info, "id": 7, "uuid": f"u-{platform}", "media": ["https://static/x.mp4"], **self.spoil.get(name, {})}}
        for p in (mock.patch.object(account, "call", call), mock.patch.object(account, "ready", lambda: "login")):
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

    def test_a_failed_post_goes_again_only_when_nothing_is_there(self):
        self.fail = {"draft-youtube": account.NotSent("no")}
        card = self.on()
        self.publish(self.job("publisher"))
        self.assertEqual(self.states(card), {"tiktok": "scheduled", "youtube": "failed"})
        retry = lambda: self.call("cards_admin", "retry_post", card, "youtube")      # noqa: E731
        self.fail, self.calls = {}, []
        when = self.sql("select to_char(scheduled_time at time zone 'America/New_York', 'YYYY-MM-DD\"T\"HH24:MI:SS') from posts where card_id = %s limit 1", card)[0][0]
        self.planner = [{"providers": [{"network": "youtube"}], "text": "Changed by hand", "publicationDate": {"dateTime": when}}]
        retry()
        self.publish(self.job("publisher"))
        self.assertEqual((self.calls, self.states(card)["youtube"]), (["look"], "failed"))
        self.assertIn("planner already", self.sql("select reason from messages where card_id = %s order by id desc limit 1", card)[0][0])
        self.planner, self.calls = [{"providers": [{"network": "tiktok"}], "text": "x", "publicationDate": {"dateTime": when}}], []
        self.sql("update deliveries set state = 'done', lease_expires_at = null returning 1")
        retry()
        self.publish(self.job("publisher"))
        self.assertEqual((self.calls, self.states(card)), (["look", "draft-youtube", "release-youtube"], {"tiktok": "scheduled", "youtube": "scheduled"}))
        self.assertIsNone(self.job("publisher"))

    def test_signed_out_holds_the_clip_until_the_admin_tries_again(self):
        card = self.on()
        with mock.patch.object(account, "ready", side_effect=account.NotSent(account.AGAIN)):
            self.publish(self.job("publisher"))
        self.assertEqual((self.calls, self.states(card)), ([], {}))
        self.round()
        self.assertIn("sign in again", self.api.said()[-1]["text"])
        self.assertNotIn("Post to the others", self.api.said()[-1]["text"])
        m = self.sql("select id from messages where card_id = %s and kind = 'alert'", card)[0][0]
        self.update(data=f"m{m}:again")
        self.publish(self.job("publisher"))
        self.assertEqual(set(self.states(card).values()), {"scheduled"})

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


class Metricool(http.server.BaseHTTPRequestHandler):
    """A stand-in for Metricool's sign-in and its tools."""

    def log_message(self, *a):
        pass

    def reply(self, code, body=None, kind="application/json", **headers):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for k, v in {"Content-Type": kind, "Content-Length": len(data), **headers}.items():
            self.send_header(k.replace("_", "-"), str(v))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        s, raw = self.server, self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/register":
            s.registered = json.loads(raw)
            return self.reply(201, {"client_id": "c1"})
        if self.path == "/token":
            q = dict(urllib.parse.parse_qsl(raw.decode()))
            s.asked.append(q["grant_type"])
            good = q.get("code") == "once" and s.challenge == base64.urlsafe_b64encode(hashlib.sha256(q["code_verifier"].encode()).digest()).rstrip(b"=").decode()
            if not good and q.get("refresh_token") != s.refresh:
                return self.reply(400, {"error": "invalid_grant"})
            s.n += 1
            s.access, s.refresh = f"a{s.n}", f"r{s.n}"
            return self.reply(200, {"access_token": s.access, "refresh_token": s.refresh, "expires_in": 3600})
        m = json.loads(raw)
        if self.headers["Authorization"] != f"Bearer {s.access}":
            return self.reply(401, {"error": "unauthorized"})
        if m["method"] == "initialize":
            if s.down:
                s.down -= 1
                return self.reply(503, {})
            return self.reply(200, {"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2025-06-18"}}, Mcp_Session_Id="s1")
        if m["method"] != "tools/call":
            return self.reply(202, b"")
        assert self.headers["Mcp-Session-Id"] == "s1"
        s.calls.append(m["params"])
        code, result = s.answer
        if code != 200:
            return self.reply(code, {})
        stream = f"event: message\r\ndata: {json.dumps({'jsonrpc': '2.0', 'method': 'notifications/progress'})}\r\n\r\ndata: {json.dumps({'jsonrpc': '2.0', 'id': m['id'], **result})}\r\n\r\n"
        self.reply(200, stream.encode(), "text/event-stream")


class Account(unittest.TestCase):
    def setUp(self):
        self.s = s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Metricool)
        s.registered, s.asked, s.calls, s.n, s.access, s.refresh, s.challenge, s.down = None, [], [], 0, None, None, None, 0
        self.says({"id": 5})
        threading.Thread(target=s.serve_forever, daemon=True).start()
        home, at = tempfile.TemporaryDirectory(), f"http://127.0.0.1:{s.server_address[1]}"
        for p in (mock.patch.object(server, "home", lambda: Path(home.name)), mock.patch.object(account, "URL", at + "/mcp"),
                  mock.patch.object(account, "AUTH", at), mock.patch.object(account, "TRIES", (0, 0))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(home.cleanup)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        self.addCleanup(account._session.clear)
        account._session.clear()

    def says(self, value, error=False):
        self.s.answer = (200, {"result": {"isError": error, "content": [{"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}]}})

    def browse(self, address, state=None):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(address).query))
        self.s.challenge = q["code_challenge"]
        back = q["redirect_uri"] + "?" + urllib.parse.urlencode({"code": "once", "state": state or q["state"]})

        def visit():
            try:
                urllib.request.urlopen(back, timeout=5).read()
            except urllib.error.HTTPError:
                pass
        threading.Thread(target=visit).start()

    def test_one_sign_in_then_calls_as_given_and_a_login_that_renews_itself(self):
        account.connect(self.browse)
        self.assertEqual(oct(account.path().stat().st_mode & 0o777), "0o600")
        self.assertEqual(account.call("t", {"a": "💪"}), {"id": 5})
        self.assertEqual(self.s.calls, [{"name": "t", "arguments": {"a": "💪"}}])
        account._save({**json.loads(account.path().read_text()), "until": 0})            # it ran out
        self.assertEqual(account.call("t", {}), {"id": 5})
        self.s.access = "ended early"                                                       # turned away once, renewed, made once
        self.assertEqual(account.call("t", {"b": 1}), {"id": 5})
        self.assertEqual((len(self.s.calls), self.s.asked), (3, ["authorization_code", "refresh_token", "refresh_token"]))

    def test_a_page_with_the_wrong_state_connects_nothing(self):
        with self.assertRaisesRegex(ValueError, "in time"):
            account.connect(lambda a: self.browse(a, "other"), patience=1)
        self.assertFalse(account.path().exists())

    def test_what_is_certain_and_what_is_not(self):
        with self.assertRaisesRegex(account.NotSent, "sign in again"):
            account.call("t", {})
        account.connect(self.browse)
        self.s.down, self.s.calls = 1, []
        account._session.clear()
        self.assertEqual(account.call("t", {}), {"id": 5})                                  # it was down for a moment before the call
        self.s.down = 9
        account._session.clear()
        with self.assertRaisesRegex(account.NotSent, "nothing was sent"):
            account.call("t", {})
        self.assertEqual(len(self.s.calls), 1)
        self.s.down = 0
        self.says("no such brand", error=True)
        with self.assertRaisesRegex(account.Refused, "no such brand"):
            account.call("t", {})
        for answer in ((502, {}), (200, {"result": {"content": [{"type": "text", "text": "fine!"}]}})):
            self.s.answer, before = answer, len(self.s.calls)
            with self.assertRaises(account.Unclear):
                account.call("t", {})
            self.assertEqual(len(self.s.calls), before + 1)                               # never made a second time
        self.s.access, self.s.refresh = "x", "y"                                            # the admin took the permission away
        with self.assertRaisesRegex(account.NotSent, "sign in again"):
            account.call("t", {})

    def test_the_servers_answer_is_compared_with_what_was_approved(self):
        info = {"providers": [{"network": "tiktok"}], "text": "Keep the heel down. 💪", "media": ["https://d/x"], "draft": True, "autoPublish": False,
                "publicationDate": {"dateTime": "2027-01-05T07:30:00", "timezone": "America/New_York"}, "tiktokData": {"title": "Heel"}}
        post = {**info, "uuid": "9", "media": ["https://static/x.mp4"]}
        self.assertEqual(metricool.differences(post, info), [])
        self.assertEqual(metricool.differences({**post, "text": "Other", "draft": False, "tiktokData": {}}, info), ["text", "draft", "tiktokData.title"])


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
