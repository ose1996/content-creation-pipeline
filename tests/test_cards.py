"""The punch card's rules, against a throwaway PostgreSQL server in a temporary folder. The real one is never used.

Run: .venv/bin/python -m unittest tests.test_cards
"""
from concurrent.futures import ThreadPoolExecutor
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import psycopg
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.db import server
from cards.interfaces import cli
from cards.media import media

COPY = {"tiktok": {"title": "Split squats", "caption": "Keep the front heel down", "hashtags": ["#legday"]},
        "youtube": {"title": "Split squats", "caption": "Keep the front heel down", "hashtags": []}}
COPY2 = {**COPY, "tiktok": {**COPY["tiktok"], "caption": "Front heel stays down"}}
CHECKS = ("opens", "format", "audio_present", "lengths_match", "motion", "last_word", "hash", "captions", "copy_rules",
          "whole_sentences", "planned_words", "set_unbroken", "opener_fade", "titles", "topics",
          "live", "dates", "opening")
DEFECT = {"at_seconds": 3, "what": "The title covers their eyes", "smallest_fix": "Move it up"}
PLAN = {"hook": "Keep the heel down", "stay": "It fixes a common mistake"}
CRITERIA = ("opens_strong", "one_point", "fits_brief", "captions", "ends_cleanly", "copy_matches")
LATER = datetime.now(timezone.utc) + timedelta(days=2)
counter = itertools.count(1)
temp = None


def setUpModule():
    global temp
    temp = tempfile.TemporaryDirectory()
    os.environ["CARDS_HOME"] = temp.name
    server.create()
    server.start()
    server.migrate()


def tearDownModule():
    server.stop()
    temp.cleanup()
    del os.environ["CARDS_HOME"]


FFMPEG = Path(os.environ.get("CARDS_FFMPEG") or shutil.which("ffmpeg") or "no-ffmpeg")   # a full one (ADR-0011)


def film(path, seconds, size="320x240", tone=440) -> None:
    """A small moving test picture with a tone that comes and goes every second. No real footage."""
    subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"testsrc=d={seconds}:s={size}:r=30", "-f", "lavfi", "-i",
                    f"sine=f={tone}:d={seconds}:r=48000", "-af", "volume='if(lt(mod(t,1),0.5),1,0.001)':eval=frame", "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", path], check=True)


def sha(text) -> str:
    return hashlib.sha256(str(text).encode()).hexdigest()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = {r: server.connect(r) for r in (*server.LOGINS, "postgres")}
        cls.call(cls, "cards_admin", "save_brief", "Useful training clips")

    @classmethod
    def tearDownClass(cls):
        for c in cls.con.values():
            c.close()

    def call(self, role, fn, *args):
        q = f"select {fn}({', '.join(['%s'] * len(args))})"
        return self.con[role].execute(q, [Jsonb(a) if isinstance(a, dict) else a for a in args]).fetchone()[0]

    def sql(self, q, *args):
        return self.con["postgres"].execute(q, args).fetchall()

    def age_events(self, where, days, *args):
        """Pretend events are older. Only a test may switch off the rule that history cannot change."""
        con = self.con["postgres"]
        con.execute("alter table events disable trigger all")
        try:
            con.execute(f"update events set created_at = now() - make_interval(hours => %s) where {where}", [int(days * 24), *args])
        finally:
            con.execute("alter table events enable trigger all")

    @contextlib.contextmanager
    def refused(self, code):
        with self.assertRaises(psycopg.errors.RaiseException) as e:
            yield
        self.assertEqual(e.exception.diag.message_detail, code, e.exception.diag.message_primary)

    # one step of a card's life each
    def source(self):
        return self.call("cards_listener", "add_source", "/tmp/a.mov", sha(f"source{next(counter)}"), 600)

    def run_(self, agent, source=None, card=None, version=None, seconds=600):
        return self.con["cards_listener"].execute("select * from start_run(%s, %s, %s, %s, %s)",
                                                  [agent, source, card, version, seconds]).fetchone()

    def token(self, *args, **kw):
        return self.run_(*args, **kw)[1]

    def pick(self, source=None, token=None, at=None, kind="live_moment", plan=PLAN, **kw):
        """Every pick is another moment, unless a start is given."""
        token = token or self.token("producer", source or self.source())
        start = next(counter) % 12 * 45 + 10 if at is None else at
        r = self.con["cards_agent"].execute(
            "select pick_moment(%s, 'Split squats', %s::numeric, %s::numeric, 'Heel down', 'Teaches one cue', %s, %s, %s, %s)",
            [token, start, start + 30, kind, Jsonb(plan), LATER, kw.get("replaces")]).fetchone()[0]
        return r["card"]

    def version(self, card):
        return self.sql("select current_version from cards where id = %s", card)[0][0]

    def state(self, card):
        return self.sql("select status, step, current_version from cards where id = %s", card)[0]

    def punch(self, agent, card, step, result, scope=None, proof=None, reason=None, version=None, token=None):
        version = version or self.version(card)
        token = token or self.token(agent, card=card, version=version)
        return self.call("cards_agent", "punch", token, card, version, step, result, scope, proof or {}, reason)

    def edit(self, card, video="video", copy=COPY, used=None, plan="plan", **kw):
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        return self.punch("editor", card, 3, "pass", proof={
            "clip_path": "/tmp/c.mp4", "video_sha256": sha(video), "edit_sha256": sha(plan), "duration_s": 28, "summary": "SECRET editor note", "copy": copy,
            "used": used or [{"source": source, "start_s": 10, "end_s": 38, "how": "picture"}]}, **kw)

    def check(self, card, result="pass", scope=None, **kw):
        v = self.sql("select video_sha256 from card_versions where card_id = %s and version = %s", card, self.version(card))[0][0]
        checks = {n: {"ok": True} for n in CHECKS}
        if result == "redo":
            checks["captions"] = {"ok": False, "detail": "61% match"}
        return self.punch("checks", card, 4, result, scope, {"video_sha256": v, "checks": checks, "flagged_words": []},
                          "Captions do not match" if result == "redo" else None, **kw)

    def review(self, card, result="pass", scope=None, score=4, **kw):
        return self.punch("critic", card, 5, result, scope, {"scores": {n: score for n in CRITERIA}, "defects": [] if result == "pass" else [DEFECT]},
                          "Clear and complete", **kw)

    def critic_power(self, on=True):
        """What the admin may decide later: the Critic can send clips back."""
        self.sql("update settings set critic_may_send_back = %s returning 1", on)
        if on:
            self.addCleanup(self.critic_power, False)

    def ready(self, video="video"):
        card = self.pick()
        self.edit(card, video)
        self.check(card)
        self.review(card)
        return card

    def decide(self, card, result, version=None, scope=None, proof=None, reason="because", role="cards_admin"):
        return self.call(role, "decide", card, version or self.version(card), result, scope, proof or {}, reason)

    def posting(self, on):
        self.sql("update settings set posting_enabled = %s returning 1", on)
        if on:
            self.addCleanup(self.posting, False)

    def limit(self, last=None):
        """A card whose third redo was just asked for: by the Critic, if it may, or by the checks."""
        self.critic_power()
        card = self.pick()
        for i in range(2):
            self.edit(card, f"try{i}")
            self.check(card)
            self.review(card, "redo", "edit", 2)
        self.edit(card, "try2")
        if last == "checks":
            return card, self.check(card, "redo", "edit")
        self.check(card)
        return card, self.review(card, "redo", "edit", 2)


class Order(Base):
    def test_a_card_goes_from_received_to_posted(self):
        self.posting(True)
        card = self.ready()
        self.assertEqual(self.state(card), ("open", 6, 1))
        self.decide(card, "pass")
        token = self.token("publisher", card=card, version=1)
        with self.refused("bad_proof"):
            self.punch("publisher", card, 7, "pass", token=token)
        for platform in ("tiktok", "youtube"):
            self.call("cards_publisher", "post_begin", token, card, 1, platform)
            with self.refused("bad_proof"):
                self.punch("publisher", card, 7, "pass", token=token)
            self.call("cards_publisher", "post_update", token, card, 1, platform, "live", "x", f"https://example.com/{platform}")
        self.punch("publisher", card, 7, "pass", token=token)
        self.assertEqual(self.state(card)[0], "posted")
        events = [r[0] for r in self.sql("select type from events where card_id = %s order by id", card)]
        self.assertEqual(events, ["card.created", "clip.edited", "clip.checked", "clip.reviewed", "clip.ready",
                                  "clip.approved", "clip.posted"])
        proof = self.sql("select proof from punches where card_id = %s and step = 7", card)[0][0]
        self.assertEqual(proof["urls"]["youtube"], "https://example.com/youtube")

    def test_skipping_a_step_is_refused(self):
        card = self.pick()
        with self.refused("step_skipped"):
            self.punch("critic", card, 5, "pass", proof={"scores": {n: 5 for n in CRITERIA}}, reason="x")
        with self.refused("step_skipped"):
            self.decide(card, "pass")

    def test_the_wrong_agent_is_refused(self):
        card = self.pick()
        self.edit(card)
        with self.refused("wrong_actor"):
            self.punch("editor", card, 4, "pass")
        with self.refused("wrong_actor"):
            self.punch("critic", card, 6, "pass")

    def test_a_closed_step_cannot_be_punched_again(self):
        card = self.pick()
        token = self.token("editor", card=card, version=1)
        self.edit(card, token=token)
        with self.refused("step_closed"):
            self.edit(card, "another", token=token)

    def test_missing_or_false_proof_is_refused(self):
        card = self.pick()
        with self.refused("bad_proof"):
            self.punch("editor", card, 3, "pass")
        self.edit(card)
        with self.refused("bad_proof"):
            self.punch("checks", card, 4, "pass", proof={"video_sha256": sha("video"), "checks": {}, "flagged_words": []})
        with self.refused("bad_proof"):  # a different file from the one submitted
            self.punch("checks", card, 4, "pass", proof={"video_sha256": sha("other"), "flagged_words": [],
                                                          "checks": {n: {"ok": True} for n in CHECKS}})
        with self.refused("bad_proof"):  # one failed check
            self.punch("checks", card, 4, "pass", proof={"video_sha256": sha("video"), "flagged_words": [],
                                                          "checks": {n: {"ok": n != "motion"} for n in CHECKS}})
        for name in ("live", "dates", "opening"):  # each of these alone sends a clip back
            other = self.pick()
            self.edit(other)
            self.punch("checks", other, 4, "redo", "edit", reason=name, proof={
                "video_sha256": sha("video"), "flagged_words": [], "checks": {n: {"ok": n != name} for n in CHECKS}})
            self.assertEqual(self.state(other), ("open", 3, 2))
        self.check(card)
        with self.refused("bad_proof"):  # a concern without a time, what is wrong and a fix
            self.punch("critic", card, 5, "would_send_back", proof={"defects": [{"what": "Slow"}]}, reason="x")
        self.assertEqual(self.state(card), ("open", 5, 1))

    def test_two_punches_at_once_close_the_step_once(self):
        card = self.pick()
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        tokens = [self.token("editor", card=card, version=1) for _ in range(6)]

        def go(i):
            with server.connect("cards_agent") as con:
                try:
                    con.execute("select punch(%s, %s, 1, 3, 'pass', null, %s)", [tokens[i], card, Jsonb(
                        {"clip_path": "/c", "video_sha256": sha(i), "edit_sha256": sha(i), "duration_s": 5, "summary": "s", "copy": COPY,
                         "used": [{"source": source, "start_s": 1, "end_s": 6, "how": "voice"}]})])
                    return "ok"
                except psycopg.errors.RaiseException as e:
                    return e.diag.message_detail
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(sorted(pool.map(go, range(6))), ["ok"] + ["step_closed"] * 5)
        self.assertEqual(self.sql("select count(*) from events where card_id = %s and type = 'clip.edited'", card), [(1,)])


class Tokens(Base):
    def test_ended_expired_and_made_up_tokens_are_refused(self):
        card = self.pick()
        run, token = self.run_("editor", card=card, version=1)
        self.con["cards_listener"].execute("select end_run(%s, 'ok')", [run])
        with self.refused("token_used"):
            self.edit(card, token=token)
        with self.refused("token_expired"):
            self.edit(card, token=self.token("editor", card=card, version=1, seconds=0))
        with self.refused("bad_token"):
            self.edit(card, token="made-up")

    def test_a_token_covers_only_its_card(self):
        one, two = self.pick(), self.pick()
        with self.refused("out_of_scope"):
            self.edit(two, token=self.token("editor", card=one, version=1))

    def test_the_producer_makes_several_cards_but_only_from_its_source(self):
        other = self.pick()
        source = self.source()
        token = self.token("producer", source)
        self.assertEqual(len({self.pick(token=token) for _ in range(3)}), 3)
        self.assertEqual(self.sql("select count(*) from cards where source_id = %s", source), [(3,)])
        with self.refused("out_of_scope"):
            self.call("cards_agent", "ask", token, other, 1, "Is this right?")
        with self.refused("out_of_scope"):
            self.call("cards_agent", "producer_decide", token, other, "drop", "x")

    def test_tokens_are_stored_hashed_and_hidden(self):
        token = self.token("producer", self.source())
        self.assertEqual(self.sql("select count(*) from runs where token_hash = %s", token), [(0,)])
        for role in ("cards_listener", "cards_telegram", "cards_publisher", "cards_admin"):
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self.con[role].execute("select token_hash from runs")


class Permissions(Base):
    def test_agents_cannot_read_or_write_tables_or_act_as_admin(self):
        card = self.ready()
        for q in ("select * from cards", "update cards set step = 7", "insert into settings default values",
                  "select decide(1, 1, 'pass')", "select * from start_run('editor', 1)", "select refuse('a', 'b')",
                  "select save_brief('x')", "create table cards.x (a int)"):
            with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=q):
                self.con["cards_agent"].execute(q)
        with self.refused("wrong_actor"):
            self.punch("critic", card, 6, "pass")

    def test_every_model_call_is_logged_against_its_own_run(self):
        card = self.ready()
        run, token = self.run_("critic", card=card, version=1)[:2]
        call = {"model_asked": "claude-opus-5-6", "model_used": "claude-opus-5-6", "input_tokens": 12, "output_tokens": 2584,
                "cache_read_tokens": 92436, "cache_write_tokens": 24036, "cost_usd": 0.26, "turns": 4, "ended": "success", "role": "producer"}
        self.con["cards_agent"].execute("select log_inference(%s, %s)", [token, Jsonb(call)])
        self.assertEqual(self.sql("select role, run_id, card_id, version, output_tokens, cost_usd::float from inference"),
                         [("critic", run, card, 1, 2584, 0.26)])                           # who it was comes from the token, not the call
        with self.refused("bad_proof"):
            self.con["cards_listener"].execute("select log_inference(null, %s)", [Jsonb({"model_asked": "m", "ended": "ok"})])
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.con["cards_admin"].execute("select log_inference(null, %s)", [Jsonb({**call, "role": "labeler"})])
        with self.refused("append_only"):
            self.sql("update inference set cost_usd = 0")

    def test_no_login_can_write_a_table(self):
        for role in server.LOGINS:
            for q in ("update cards set step = 7", "delete from punches", "update settings set posting_enabled = true"):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege, msg=f"{role}: {q}"):
                    self.con[role].execute(q)

    def test_history_cannot_be_rewritten_even_by_the_owner(self):
        self.pick()
        for table in ("punches", "events", "briefs", "reversals"):
            with self.refused("append_only"):
                self.sql(f"truncate {table} cascade")
        for q in ("delete from punches", "update punches set reason = 'x'", "delete from events", "update briefs set goal = 'x'"):
            with self.refused("append_only"):
                self.sql(q)

    def test_the_critic_never_sees_the_editors_notes(self):
        card = self.pick()
        self.edit(card)
        self.check(card)
        job = self.call("cards_agent", "my_job", self.token("critic", card=card, version=1))
        self.assertNotIn("SECRET", str(job))
        self.assertEqual(job["cards"][0]["copy"], COPY)
        self.assertIn("SECRET", str(self.call("cards_agent", "my_job", self.token("editor", card=card, version=1))))


class Redos(Base):
    def test_a_third_redo_becomes_the_producers_decision(self):
        for last, step in ((None, 5), ("checks", 4)):
            card, r = self.limit(last)
            self.assertEqual(r["result"], "redo_limit_reached")
            self.assertEqual(self.state(card), ("stuck", step, 3))
            self.assertEqual(self.sql("select count(*) from punches where card_id = %s and result = 'redo'", card), [(2,)])
            self.assertEqual(self.sql("select count(*) from events where card_id = %s and type = 'redo.limit_reached'", card), [(1,)])

    def producer(self, card, choice):
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        return self.call("cards_agent", "producer_decide", self.token("producer", source), card, choice, "my reason")

    def test_the_producer_can_send_it_unless_the_checks_failed(self):
        card, _ = self.limit()
        self.producer(card, "send")
        self.assertEqual(self.state(card), ("open", 6, 3))
        self.assertEqual(self.sql("select critic_not_satisfied from card_versions where card_id = %s and version = 3", card),
                         [("Clear and complete",)])
        self.decide(card, "pass")
        failed, _ = self.limit("checks")
        with self.refused("checks_failed"):
            self.producer(failed, "send")
        with self.refused("bad_result"):
            self.producer(failed, "resolve")
        with self.refused("not_waiting"):
            self.call("cards_admin", "resolve", failed, "try again")
        self.producer(failed, "drop")
        self.assertEqual(self.state(failed)[0], "dropped")

    def test_the_producer_can_replace_it_with_another_moment(self):
        card, _ = self.limit()
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        new = self.pick(source, replaces=card)
        self.assertEqual((self.state(card)[0], self.state(new)), ("dropped", ("open", 3, 1)))
        with self.refused("not_waiting"):
            self.pick(source, replaces=new)

    def test_a_copy_redo_goes_to_the_editor_and_keeps_the_video(self):
        card = self.pick()
        self.edit(card)
        self.check(card, "redo", "copy")
        self.assertEqual(self.state(card), ("open", 3, 2))
        with self.refused("unchanged"):
            self.edit(card)
        with self.refused("bad_proof"):  # another video
            self.edit(card, "new video", COPY2)
        self.edit(card, copy=COPY2)
        self.assertEqual(self.sql("select count(distinct video_sha256), count(distinct copy_hash) from card_versions where card_id = %s", card), [(1, 2)])
        self.assertEqual(self.sql("select step from punches where card_id = %s and version = 2 and carried_from is not null order by step", card),
                         [(1,), (2,)])
        self.check(card, "redo", "edit")
        self.edit(card, "new video")
        self.assertEqual(self.check(card, "redo", "both")["result"], "redo_limit_reached")

    def test_the_same_video_copy_and_plan_is_refused(self):
        card = self.pick()
        self.edit(card)
        self.check(card, "redo", "edit")
        with self.refused("unchanged"):
            self.edit(card)
        self.edit(card, "new video")

    def test_a_new_plan_for_the_same_video_counts_as_a_change(self):
        card = self.pick()
        self.edit(card)
        self.check(card, "redo", "edit")
        self.edit(card, plan="a set listed by mistake is taken out")
        self.assertEqual(self.sql("select count(distinct edit_sha256) from card_versions where card_id = %s", card), [(2,)])

    def test_the_editor_hands_in_its_plan(self):
        card = self.pick()
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        with self.refused("bad_proof"):
            self.punch("editor", card, 3, "pass", proof={"clip_path": "/tmp/c.mp4", "video_sha256": sha("video"), "duration_s": 28, "summary": "s",
                                                        "copy": COPY, "used": [{"source": source, "start_s": 1, "end_s": 2, "how": "voice"}]})

    def test_oses_redos_do_not_count(self):
        card = self.ready("v1")
        for i in range(3):
            self.decide(card, "redo", scope="edit")
            self.edit(card, f"again{i}")
            self.check(card)
            self.review(card)
        self.decide(card, "redo", scope="edit")
        self.edit(card, "last")
        self.assertEqual(self.check(card, "redo", "edit")["result"], "redo")

    def test_a_redo_needs_a_scope_and_a_reason(self):
        card = self.ready()
        with self.refused("bad_scope"):
            self.decide(card, "redo")
        with self.refused("bad_proof"):
            self.decide(card, "redo", scope="edit", reason=" ")

    def test_an_old_version_is_refused(self):
        card = self.pick()
        old = self.token("editor", card=card, version=1)
        self.edit(card)
        self.check(card, "redo", "edit")
        with self.refused("old_version"):
            self.edit(card, "x", version=1, token=old)


class Decisions(Base):
    def test_an_approval_of_version_1_cannot_approve_version_2(self):
        card = self.ready()
        self.decide(card, "redo", scope="edit")
        self.edit(card, "v2")
        self.check(card)
        self.review(card)
        for result in ("pass", "hold", "drop"):
            with self.refused("old_version"):
                self.decide(card, result, version=1)
        self.decide(card, "pass", version=2)

    def test_the_approval_records_exactly_what_was_approved(self):
        card = self.ready()
        with self.refused("bad_proof"):
            self.decide(card, "pass", proof={"platforms": ["facebook"]})
        with self.refused("time_passed"):
            self.decide(card, "pass", proof={"post_time": "2020-01-01T00:00:00Z"})
        self.decide(card, "pass", proof={"platforms": ["youtube"], "copy": "ignored"}, role="cards_telegram")
        (via, proof), = self.sql("select via, proof from punches where card_id = %s and step = 6", card)
        self.assertEqual((via, proof["platforms"], proof["video_sha256"], proof["copy"]), ("telegram", ["youtube"], sha("video"), COPY))
        self.assertEqual(datetime.fromisoformat(proof["post_time"]), LATER)

    def test_undo_works_until_sending_starts(self):
        self.posting(True)
        card = self.ready()
        for result in ("pass", "hold", "drop"):
            self.decide(card, result)
            self.assertEqual(self.call("cards_admin", "undo", card)["undone"], result)
            self.assertEqual(self.state(card), ("open", 6, 1))
        self.assertEqual(self.sql("select count(*) from punches where card_id = %s and step = 6", card), [(3,)])
        with self.refused("nothing_to_undo"):
            self.call("cards_admin", "undo", card)
        self.decide(card, "hold")
        self.decide(card, "pass")
        token = self.token("publisher", card=card, version=1)
        self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")
        with self.refused("sending_started"):
            self.call("cards_admin", "undo", card)
        with self.refused("sending_started"):
            self.decide(card, "drop")
        with self.refused("already_sent"):
            self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")

    def test_nothing_is_sent_while_posting_is_off_or_after_undo(self):
        card = self.ready()
        self.decide(card, "pass")
        token = self.token("publisher", card=card, version=1)
        with self.refused("posting_off"):
            self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")
        self.posting(True)
        self.call("cards_admin", "undo", card)
        with self.refused("not_approved"):
            self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")

    def test_a_new_brief_leaves_cards_underway_alone(self):
        card = self.pick()
        before = self.sql("select brief_id from cards where id = %s", card)
        new = self.call("cards_admin", "save_brief", "Something else")
        self.edit(card)
        self.assertEqual(self.sql("select brief_id from cards where id = %s", card), before)
        self.assertEqual(self.call("cards_agent", "my_job", self.token("checks", card=card, version=1))["brief"]["id"], before[0][0])
        self.assertEqual(self.sql("select brief_id from cards where id = %s", self.pick()), [(new,)])


class Stuck(Base):
    def test_a_stuck_card_does_not_stop_another(self):
        source = self.source()
        one, two = self.pick(source), self.pick(source)
        self.punch("editor", one, 3, "stuck", proof={"owner": "producer"}, reason="Footage ends mid-sentence")
        with self.refused("card_stuck"):
            self.edit(one)
        self.edit(two)
        self.check(two)
        self.review(two)
        self.assertEqual((self.state(one)[0], self.state(two)), ("stuck", ("open", 6, 1)))

    def test_a_question_waits_for_the_admin_and_reopens_the_same_step(self):
        card = self.pick()
        token = self.token("editor", card=card, version=1)
        self.call("cards_agent", "ask", token, card, 1, "Is it sealing or feeling?", 24)
        self.assertEqual(self.sql("select type from events where card_id = %s order by id desc limit 1", card), [("needs.admin",)])
        self.call("cards_admin", "resolve", card, "feeling")
        self.assertEqual(self.state(card), ("open", 3, 1))
        self.assertEqual(self.sql("select answer, answered_by from questions where card_id = %s", card), [("feeling", "admin")])
        self.edit(card, token=token)

    def test_undoing_a_drop_brings_back_a_stuck_card_as_stuck(self):
        card = self.pick()
        self.punch("editor", card, 3, "stuck", proof={"owner": "admin"}, reason="No usable ending")
        self.decide(card, "drop")
        with self.refused("card_closed"):
            self.edit(card)
        self.call("cards_admin", "undo", card)
        self.assertEqual(self.state(card), ("stuck", 3, 1))

    def test_stuck_needs_an_owner_and_a_reason(self):
        card = self.pick()
        with self.refused("bad_proof"):
            self.punch("editor", card, 3, "stuck", reason="x")
        with self.refused("bad_proof"):
            self.punch("editor", card, 3, "stuck", proof={"owner": "admin"})


class Terminal(Base):
    def cards(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main([str(a) for a in args])
        return out.getvalue()

    def test_the_admin_can_run_a_card_from_the_terminal(self):
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as f:
            f.write("Goal: Clips people save\nLook for: one clear cue\nmore cues\nAvoid:\nTone: calm\nMust-have: a full sentence\n")
            f.flush()
            self.assertIn("Saved as brief", self.cards("brief", f.name, "--yes"))
        self.assertEqual(self.sql("select look_for, avoid from briefs order by id desc limit 1"), [("one clear cue\nmore cues", "")])
        card = self.ready()
        self.assertRegex(self.cards("status"), rf"Ready +#{card} +Split squats +v1 +Planned")
        self.assertIn("Approved", self.cards("approve", f"#{card}", "--version", 1, "--platform", "tiktok"))
        self.assertIn("approval", self.cards("undo", card))
        self.assertIn("On hold", self.cards("hold", card))
        self.assertIn("Now on v2", self.cards("redo", card, "Slow start"))
        shown = self.cards("show", card)
        self.assertIn("[undone]", shown)
        self.assertIn("carried forward", shown)
        with self.assertRaisesRegex(SystemExit, "Refused .old_version."):
            self.cards("approve", card, "--version", 1)
        self.assertIn("Dropped", self.cards("drop", card, "Not worth it"))

    def test_a_real_file_goes_from_add_to_a_question(self):
        if not FFMPEG.exists():
            self.skipTest("no ffmpeg: set CARDS_FFMPEG")
        with tempfile.TemporaryDirectory() as d:
            video = Path(d) / "a.mp4"
            film(video, 3)
            source = int(re.search(r"source (\d+)", self.cards("add", video))[1])
            with self.assertRaisesRegex(SystemExit, "Refused .source_exists."):
                self.cards("add", video)
            video.write_text("not a video")
            with self.assertRaisesRegex(SystemExit, "does not open"):
                self.cards("add", video)
        self.addCleanup(os.environ.pop, "CARDS_TOKEN", None)
        os.environ["CARDS_TOKEN"] = self.token("producer", source)
        pick = ["pick", "--label", "Test", "--point", "p", "--why", "w", "--type", "live_moment", "--plan", json.dumps(PLAN), "--start", "0.5", "--end"]
        with self.assertRaisesRegex(SystemExit, "Refused .bad_proof."):
            self.cards(*pick, 9)
        card = json.loads(self.cards(*pick, 2.5))["card"]
        self.assertEqual(len(json.loads(self.cards("job"))["cards"]), 1)
        self.cards("ask", card, 1, "Is it sealing or feeling?", "--at", 1)
        self.assertRegex(self.cards("status"), rf"Needs you +#{card} .*feeling\? \(at 0:01\)")
        self.cards("resolve", card, "feeling")
        os.environ["CARDS_TOKEN"] = self.token("editor", card=card, version=1)
        self.cards("punch", card, 1, 3, "stuck", "--proof", '{"owner": "producer"}', "--reason", "No ending")
        os.environ["CARDS_TOKEN"] = self.token("producer", source)
        self.cards("decide", card, "drop", "No ending")
        self.assertEqual(self.state(card)[0], "dropped")

    def test_a_brief_without_a_goal_is_refused(self):
        with self.assertRaisesRegex(SystemExit, "Goal"):
            cli.parse_brief("Tone: calm")

    def test_agent_commands_need_a_token(self):
        os.environ.pop("CARDS_TOKEN", None)
        with self.assertRaisesRegex(SystemExit, "CARDS_TOKEN"):
            self.cards("job")

    def test_setup_twice_changes_nothing(self):
        self.assertIn("Nothing new", self.cards("setup"))

    def test_the_server_is_private(self):
        self.assertEqual((Path(temp.name) / "secrets.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.sql("show listen_addresses"), [("",)])
        with self.assertRaises(psycopg.OperationalError):
            psycopg.connect(host=temp.name, port=server.port(), user="cards_admin", password="wrong", dbname="cards")


if __name__ == "__main__":
    unittest.main()
