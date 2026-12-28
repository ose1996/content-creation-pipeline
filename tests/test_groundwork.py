"""The rules step 1 added: the Critic advises, the shelf, no double moments, pauses, the daily cap, footage and the libraries.

Run: .venv/bin/python -m unittest tests.test_groundwork
"""
import json
from pathlib import Path
import sys
import time
import unittest
from unittest import mock

import psycopg
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import agent, editor_tools
from cards.creator import pack, profile
from cards.db import server
from cards.runtime import launcher
from cards.media import clip
from tests import test_listener
from tests.test_cards import COPY, DEFECT, PLAN, setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)

AI = {"editor": 60, "critic": 60, "producer.second_look": 60}
ALL = {**AI, "checks": 60}


class Base(test_listener.Base):
    def shelve(self, token, card=None, **item):
        item = {"label": "Jug", "start_s": 100, "end_s": 110, "point": "Saves time", "reason": "Too thin", "tried": "A later end",
                "rescue": "More on the same point", **item}
        return self.con["cards_agent"].execute("select shelve(%s, %s, %s)", [token, Jsonb(item), card]).fetchone()[0]

    def source_of(self, card):
        return self.sql("select source_id from cards where id = %s", card)[0][0]

    def done(self, job, status="ok", report=None):
        return self.con["cards_listener"].execute("select finish_job(%s, %s, null, null, %s)", [job["run"], status, Jsonb(report or {})]).fetchone()[0]

    def pause(self, kind="usage_limit", model=None, retry="0 seconds"):
        self.con["cards_listener"].execute("select pause_work(%s, 'why', %s)", [kind, model])
        self.sql("update pauses set retry_at = now() + %s::interval where ended_at is null returning 1", retry)

    def events(self, kind):
        return self.sql("select payload from events where type = %s order by id", kind)


class Critic(Base):
    def test_would_send_back_still_opens_oses_approval(self):
        card = self.pick()
        self.edit(card)
        self.check(card)
        self.review(card, "would_send_back")
        self.assertEqual(self.state(card), ("open", 6, 1))
        self.assertEqual(self.sql("select critic_not_satisfied from card_versions where card_id = %s", card), [("Clear and complete",)])
        self.decide(card, "pass")
        self.assertEqual(self.sql("select critic, admin, agree from verdicts where card_id = %s", card), [("would_send_back", "pass", False)])

    def test_it_cannot_send_a_clip_back(self):
        card = self.pick()
        self.edit(card)
        self.check(card)
        with self.refused("critic_advises"):
            self.review(card, "redo", "edit")
        for role in ("cards_admin", "cards_listener", "cards_agent"):  # and no login can give it that power
            with self.assertRaises(Exception):
                self.con[role].execute("update settings set critic_may_send_back = true")

    def test_verdicts_are_kept_side_by_side(self):
        for critic, admin, agree in (("pass", "pass", True), ("would_send_back", "drop", True), ("pass", "redo", False)):
            card = self.pick()
            self.edit(card)
            self.check(card)
            self.review(card, critic)
            self.decide(card, admin, scope="edit" if admin == "redo" else None)
            self.assertEqual(self.sql("select agree from verdicts where card_id = %s", card), [(agree,)])

    def test_when_it_fails_twice_the_clip_goes_on_without_a_note(self):
        card = self.pick()
        self.edit(card)
        self.check(card)
        for status in ("crashed", "timeout"):
            self.done(self.next({"critic": 60}), status)
        self.assertEqual(self.state(card), ("open", 6, 1))
        self.assertEqual(self.sql("select result, actor from punches where card_id = %s and step = 5", card), [("no_review", "listener")])
        self.decide(card, "pass")


class Moments(Base):
    def test_a_producer_that_starts_again_cannot_double_a_moment(self):
        source = self.source()
        self.pick(source, at=100)
        for start in (100, 90, 110):
            with self.refused("same_moment"):
                self.pick(source, at=start)
        self.pick(source, at=131)
        self.pick(self.source(), at=100)       # another video

    def test_a_shelved_moment_is_not_picked_again(self):
        source = self.source()
        token = self.token("producer", source)
        self.shelve(token)
        with self.refused("same_moment"):
            self.pick(source, at=90)
        with self.refused("same_moment"):
            self.shelve(token, start_s=101, end_s=111)

    def test_a_failed_clip_gets_one_replacement(self):
        card = self.pick(at=100)
        source = self.source_of(card)
        self.punch("editor", card, 3, "stuck", proof={"owner": "producer"}, reason="No ending")
        new = self.pick(source, at=105, replaces=card)      # may cover the same ground as the one it replaces
        with self.refused("already_replaced"):
            self.pick(source, at=300, replaces=card)
        with self.refused("already_replaced"):
            self.call("cards_admin", "undo", card)
        self.assertEqual((self.state(card)[0], self.state(new)[0]), ("dropped", "open"))

    def test_types_and_stretches(self):
        other = self.source()
        source = self.source()
        token = self.token("producer", source)
        self.tasting(source, 5, 40)
        plan = {**PLAN, "stretches": [{"start_s": 10, "end_s": 20, "use": "voice"}, {"source": other, "start_s": 5, "end_s": 15, "use": "picture"}]}
        card = self.pick(token=token, at=10, kind="recipe", plan=plan)
        self.assertEqual(self.sql("select source_id, use from card_stretches where card_id = %s order by n", card), [(source, "voice"), (other, "picture")])
        self.assertEqual(self.sql("select plan ->> 'opener' from cards where id = %s", card), [("true",)])   # a recipe always opens on it
        for bad in ({**PLAN, "stretches": [{"start_s": 1, "end_s": 900, "use": "voice"}]}, {**PLAN, "opener": True}, {"hook": "x"}):
            with self.refused("bad_proof"):
                self.pick(token=token, at=200, plan=bad)
        with self.refused("bad_proof"):
            self.pick(token=token, at=200, kind="dance")

    def tasting(self, source, start, end):
        self.con["cards_listener"].execute("select add_footage(%s, 'tasting', %s, %s, 'a slice of rye', null, now())", [source, start, end])

    def test_a_restricted_topic_is_free_in_a_video_without_what_keeps_it_out(self):
        market, kitchen, unseen = self.source(), self.source(), self.source()
        self.token("producer", market)
        for source, kind in ((market, "other"), (kitchen, "other"), (kitchen, "bake")):
            self.sql("insert into seen (source_id, start_s, end_s, kind, what, run_id) select %s, 400, 420, %s, 'x', max(id) from runs returning 1", source, kind)
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        self.pick(market, at=100, kind="recipe")
        for source in (kitchen, unseen):                          # seen anywhere in the video, or nobody looked yet
            with self.refused("topic_source"):
                self.pick(source, at=100, kind="recipe")

    def test_a_restricted_topic_comes_only_from_its_footage_or_a_voiceover(self):
        live, baking = self.source(), self.source()
        self.tasting(baking, 100, 150)
        voiceover = self.call("cards_listener", "add_source", "/tmp/v.m4a", sha("a voiceover about nutrition"), 60, None, "voiceover")
        for source, at in ((live, 100), (baking, 300)):           # talk in a live, and another part of the baking video
            with self.refused("topic_source"):
                self.pick(source, at=at, kind="recipe")
        with self.refused("topic_source"):                        # the picture is right, the words come from a live
            self.pick(baking, at=105, kind="recipe", plan={**PLAN, "stretches": [{"source": live, "start_s": 1, "end_s": 9, "use": "voice"}]})
        with self.refused("retired_type"):
            self.pick(voiceover, at=1, kind="health_talk")
        self.pick(voiceover, at=1, kind="recipe")
        self.pick(baking, at=105, kind="recipe", plan={**PLAN, "stretches": [{"source": voiceover, "start_s": 1, "end_s": 9, "use": "voice"},
                                                                            {"source": live, "start_s": 1, "end_s": 9, "use": "picture"}]})
        types = self.call("cards_agent", "my_job", self.token("producer", self.source()))["types"]
        self.assertNotIn("health_talk", [t["name"] for t in types])


class Shelf(Base):
    def test_one_second_look_then_it_stays(self):
        shelf = self.shelve(self.token("producer", self.source()))["shelf"]
        job = self.next({"producer.second_look": 60})
        self.assertEqual((job["agent"], job["pass"], job["model"]), ("producer", "second_look", self.sql("select current_model('producer')")[0][0]))
        self.assertEqual(self.sql("select agent, pass from runs where id = %s", job["run"]), [("producer", "second_look")])
        context = self.call("cards_agent", "my_job", job["token"])
        self.assertEqual(context["shelved"]["id"], shelf)
        self.call("cards_agent", "second_look", job["token"], "agree", "Nothing more is said about it")
        with self.refused("step_closed"):
            self.call("cards_agent", "second_look", job["token"], "make", "x")
        self.assertEqual(self.done(job), "done")
        self.assertIsNone(self.next({"producer.second_look": 60}))

    def test_a_second_look_can_make_it_a_card(self):
        self.shelve(self.token("producer", self.source()))
        job = self.next({"producer.second_look": 60})
        r = self.con["cards_agent"].execute("select second_look(%s, 'make', 'They say why right after', 100, 130, 'Why the jug')", [job["token"]]).fetchone()[0]
        self.assertEqual(self.sql("select label, end_s, status, step from cards where id = %s", r["card"]), [("Why the jug", 130, "open", 3)])
        self.assertEqual(self.done(job), "done")
        self.assertEqual(self.next({"editor": 60})["card"], r["card"])

    def test_the_second_looks_answer_goes_through_the_agents_own_code(self):
        source = self.source()
        self.pick(source, at=200)
        for at, status, look, cards in ((100, "ok", "make", 2), (400, "ok", "agreed", 2)):   # the second wants what is a clip already
            shelf = self.shelve(self.token("producer", source), start_s=at, end_s=at + 10)["shelf"]
            job = self.next({"producer.second_look": 60})
            answer = {"choice": "make", "note": "Better from here", "start": at + 0.5 if at == 100 else 200.5, "end": at + 30.5 if at == 100 else 230.5, "title": "T"}
            folder = self.home / "clips/shelf" / str(shelf)

            def claude(_self, task, where, tools, env, answer=answer):
                (where / "answer.json").write_text(json.dumps(answer))
            with mock.patch.dict("os.environ", {"CARDS_TOKEN": job["token"]}), mock.patch.object(agent.Agent, "claude", claude):
                a = agent.Agent()
                self.addCleanup(a.con.close)
                a.second_look()
            self.assertTrue((folder / "answer.json").exists())
            self.assertEqual(self.done(job, status), "done")
            self.assertEqual(self.sql("select look from shelf where id = %s", shelf), [(look,)])
            self.assertEqual(self.sql("select count(*) from cards where source_id = %s", source), [(cards,)])
        self.assertIn("It stays here", self.sql("select look_note from shelf where id = %s", shelf)[0][0])

    def test_a_second_look_that_fails_leaves_it_there(self):
        shelf = self.shelve(self.token("producer", self.source()))["shelf"]
        self.assertEqual([self.done(self.next({"producer.second_look": 60}), "crashed") for _ in range(2)], ["retry", "failed"])
        self.assertEqual(self.sql("select state, look from shelf where id = %s", shelf), [("shelved", "failed")])

    def test_the_second_look_is_switched_on_with_the_producer_or_by_itself(self):
        self.shelve(self.token("producer", self.source()))
        self.assertIsNone(self.next({"editor": 60}))
        self.assertEqual(launcher.switches({"producer": {"seconds": 60, "passes": ["second_look"]}}), {"producer.second_look": 60})
        self.assertEqual(launcher.switches({"producer": {"seconds": 60}}), {"producer": 60, "producer.second_look": 60})
        everything = launcher.switches({"producer": {"seconds": 60}})
        self.assertEqual({self.next(everything)["pass"], self.next(everything)["pass"]}, {None, "second_look"})   # the video, then the look
        with self.refused("no_such_role"):
            self.call("cards_admin", "set_model", "second_look", "x")                # retired: its runs keep their history

    def test_drops_and_saved_audio_get_no_second_look(self):
        token = self.token("producer", self.source())
        self.assertEqual(self.shelve(token, off_direction=True)["result"], "dropped")
        self.shelve(token, kind="live_audio", start_s=200, end_s=210, tried="", rescue="", use_by="2027-12-31")
        self.assertIsNone(self.next({"producer.second_look": 60}))
        with self.refused("bad_proof"):
            self.shelve(token, start_s=300, end_s=310, tried="")

    def test_the_admin_brings_back_what_was_dropped_or_shelved(self):
        shelf = self.shelve(self.token("producer", self.source()), off_direction=True)["shelf"]
        r = self.call("cards_admin", "bring_back", shelf, "I like it")
        self.assertEqual(self.state(r["card"]), ("open", 3, 1))
        with self.refused("not_waiting"):
            self.call("cards_admin", "bring_back", shelf, "again")

    def test_a_waiting_card_can_be_shelved_and_comes_back_where_it_was(self):
        card = self.pick()
        self.punch("editor", card, 3, "stuck", proof={"owner": "producer"}, reason="No ending")
        shelf = self.shelve(self.token("producer", self.source_of(card)), card)["shelf"]
        self.assertEqual(self.state(card)[0], "shelved")
        with self.refused("card_closed"):
            self.edit(card)
        self.call("cards_admin", "bring_back", shelf, "End on the rack")
        self.assertEqual(self.state(card), ("open", 3, 1))
        self.assertEqual(self.next({"editor": 60})["card"], card)

    def test_no_answer_for_three_days(self):
        ready, held, fresh = self.ready("a"), self.ready("b"), self.ready("c")
        self.decide(held, "hold")
        self.age_events("card_id = any(%s)", 3.05, [ready, held])
        self.con["cards_listener"].execute("select shelve_unanswered()")
        self.assertEqual([self.state(c)[0] for c in (ready, held, fresh)], ["shelved", "held", "open"])
        shelf = self.sql("select id from shelf where card_id = %s", ready)[0][0]
        self.call("cards_admin", "bring_back", shelf, "Yes")
        self.assertEqual(self.state(ready), ("open", 6, 1))      # ready again, nothing is made twice
        self.con["cards_listener"].execute("select shelve_unanswered()")
        self.assertEqual(self.state(ready)[0], "open")


class Pauses(Base):
    def test_a_pause_is_nobodys_failure_and_the_admin_is_told_once(self):
        card = self.pick()
        before = len(self.events("work.paused"))
        for _ in range(9):
            job = self.next(AI)
            self.assertEqual((job["card"], job["attempt"]), (card, 1))
            self.pause()
            self.assertEqual(self.done(job, "paused"), "paused")
        self.assertEqual(self.state(card), ("open", 3, 1))
        self.assertEqual(len(self.events("work.paused")), before + 1)
        self.assertEqual(self.sql("select count(*) from events where card_id = %s and type = 'run.failed'", card), [(0,)])

    def test_code_goes_on_and_one_run_tries_again(self):
        checked = self.pick()
        self.edit(checked)
        waiting = [self.pick(), self.pick()]
        self.pause(retry="1 hour")
        self.assertIsNone(self.next(AI))
        self.assertEqual(self.next(ALL)["card"], checked)        # the checks use no AI
        self.pause(retry="-1 second")
        first = self.next(AI)
        self.assertEqual(first["card"], waiting[0])
        self.assertIsNone(self.next(AI))                         # the rest wait for that one
        self.edit(waiting[0], token=first["token"])
        self.done(first)
        self.assertEqual(self.next(AI)["card"], waiting[1])
        self.assertEqual(self.sql("select count(*) from pauses where ended_at is null"), [(0,)])

    def test_a_missing_model_or_a_full_disk_holds_only_who_needs_it(self):
        edited = self.pick()
        self.edit(edited)
        self.check(edited)
        waiting = self.pick()
        for kind, model in (("model", "claude-opus-5-6"), ("disk", None)):
            self.pause(kind, model, "1 hour")
            job = self.next(AI)
            self.assertEqual((job["agent"], job["card"]), ("critic", edited))
            self.done(job, "interrupted")
            self.con["cards_listener"].execute("select resume_work(array['model', 'disk'])")
        self.assertEqual(self.sql("select status from cards where id = %s", waiting), [("open",)])

    def test_the_daily_cap(self):
        self.pick(), self.pick()
        self.sql("update settings set daily_runs = runs_today() + 1 returning 1")
        before = len(self.events("cap.reached"))
        job = self.next(AI)
        self.assertIsNotNone(job)
        self.assertIsNone(self.next(AI))
        self.assertIsNone(self.next(AI))
        self.assertLessEqual(len(self.events("cap.reached")), before + 1)
        self.done(job, "interrupted")                            # this one did not count after all
        self.assertIsNotNone(self.next(AI))

    def test_time_asleep_is_given_back(self):
        self.pick()
        job = self.next(AI)
        self.sql("update runs set expires_at = now() - interval '1 hour' where id = %s returning 1", job["run"])
        self.sql("update deliveries set lease_expires_at = now() - interval '1 hour' where event_id = %s returning 1", job["event"])
        self.con["cards_listener"].execute("select beat(1, %s)", [Jsonb({str(job["run"]): 50})])
        self.assertIsNone(self.next(AI))                         # still its own
        self.call("cards_agent", "my_job", job["token"])


class Models(Base):
    def test_every_run_records_its_model_and_skills(self):
        self.pick()
        job = self.next(AI)
        self.assertEqual((job["model"], job["provider"]), ("claude-opus-5-6", "claude_code"))
        self.assertEqual(self.sql("select provider from runs where id = %s", job["run"]), [("claude_code",)])
        self.con["cards_listener"].execute("select note_skills(%s, 'editor 1 abc')", [job["run"]])
        self.done(job, "crashed", {"model": "claude-opus-5-6", "cost": 0.5, "turns": 3, "session": "s"})
        self.assertEqual(self.sql("select model, model_used, skills, cost_usd::float, turns from runs where id = %s", job["run"]),
                         [("claude-opus-5-6", "claude-opus-5-6", "editor 1 abc", 0.5, 3)])

    def test_only_the_admin_changes_a_model(self):
        for role in ("cards_agent", "cards_listener", "cards_telegram"):
            with self.assertRaises(Exception):
                self.con[role].execute("select set_model('critic', 'claude-haiku-5-5')")
        self.call("cards_admin", "set_model", "critic", "claude-opus-5-6")
        self.assertEqual(self.sql("select current_model('critic'), current_model('checks')"), [("claude-opus-5-6", "none (code)")])
        self.call("cards_admin", "set_model", "critic", "claude-sonnet-5-6")
        with self.refused("no_such_role"):
            self.call("cards_admin", "set_model", "checks", "x")

    def test_each_role_has_a_provider_that_every_run_records(self):
        self.call("cards_admin", "set_model", "critic", "some-model", "another_provider")
        self.addCleanup(self.call, "cards_admin", "set_model", "critic", "claude-opus-5-6", "claude_code")
        self.assertEqual(self.sql("select current_model('critic'), current_provider('critic'), current_provider('editor')"),
                         [("some-model", "another_provider", "claude_code")])
        self.assertEqual(self.sql("select set_by from role_models order by id desc limit 1"), [("admin, cli",)])

    def test_who_decides_comes_from_the_logins_list(self):
        self.assertEqual(self.sql("select name, decides_as from logins where decides_as is not null order by name"),
                         [("cards_admin", "cli"), ("cards_telegram", "telegram")])
        self.sql("update logins set decides_as = null where name = 'cards_telegram' returning 1")
        self.addCleanup(self.sql, "update logins set decides_as = 'telegram' where name = 'cards_telegram' returning 1")
        with self.refused("not_admin"):
            self.call("cards_telegram", "save_brief", "Goal: a brief from a login that no longer decides")


class Opener(Base):
    def setUp(self):
        super().setUp()
        self.sql("update footage set filmed_at = now() - interval '1 year' where kind = 'bake' returning 1")

    def footage(self, view, days, start=1, source=None):
        source = source or self.source()
        return source, self.con["cards_listener"].execute("select add_footage(%s, 'bake', %s, %s, 'a round loaf', %s, now() - make_interval(days => %s))",
                                                          [source, start, start + 9, view, days]).fetchone()[0]

    def options(self, card):
        return [f["footage"] for f in self.call("cards_agent", "opener_for", self.token("editor", card=card, version=self.version(card)))]

    def test_newest_first_the_first_view_first_never_twice_in_a_row(self):
        (_, old), (new_source, new), (_, back) = self.footage("top", 6), self.footage("top", 1), self.footage("side", 0)
        self.footage("top", 12)                                  # too old
        card = self.pick()
        self.assertEqual(self.options(card), [new, old, back])
        self.edit(card, used=[{"source": new_source, "footage": new, "start_s": 1, "end_s": 5, "how": "picture"}])
        self.check(card)
        self.review(card)
        self.decide(card, "pass")
        self.assertEqual(self.options(self.pick()), [old, back])

    def test_a_kind_that_shows_the_latest_may_repeat_it(self):
        self.footage("top", 6)
        (source, new), (_, back) = self.footage("top", 1), self.footage("side", 1)
        latest = lambda card: [f["footage"] for f in self.call("cards_agent", "opener_for", self.token("editor", card=card, version=self.version(card)), True)]
        card = self.pick()
        self.assertEqual(latest(card), [new, back])
        self.edit(card, used=[{"source": source, "footage": new, "start_s": 1, "end_s": 5, "how": "picture"}])
        self.check(card)
        self.review(card)
        self.decide(card, "pass")
        self.assertEqual(sorted(latest(self.pick())), sorted([new, back]))

    def test_a_redo_keeps_the_shot_it_had(self):
        front, back = self.footage("top", 1), self.footage("side", 1)
        cards, folder = [self.pick(), self.pick()], self.home / "clips-test"
        for card in cards:                                       # both were made at the same time, with the same shot
            self.edit(card, used=[{"source": front[0], "footage": front[1], "start_s": 1, "end_s": 5, "how": "picture"}])

        def offered(version):
            a = agent.Agent.__new__(agent.Agent)
            token = self.token("editor", card=cards[0], version=1)
            a.ask = lambda f, *args: self.call("cards_agent", f, token, *args)
            a.job = {"source": {"id": 1, "path": "x", "content_hash": "x", "origin": {}}}
            c = {"plan": {"opener": True}, "stretches": [], "type": "recipe", "source_id": 1, "start_s": 1, "end_s": 2}
            (folder / f"v{version}").mkdir(parents=True, exist_ok=True)
            with mock.patch.object(agent.profile, "load", return_value={"copy_from": {}}):
                a.prepare_edit(c, {"version": version, "clip_path": None, "redo_scope": None}, folder / f"v{version}")
            return [f["footage"] for f in json.loads((folder / f"v{version}/card.json").read_text())["opener"]]
        self.assertEqual(offered(1), [back[1]])
        (folder / "v1/edit.json").write_text(json.dumps({"shots": [{"footage": front[1]}, {"source": 1}]}))
        self.assertEqual(offered(2), [front[1], back[1]])
        (folder / "v2/edit.json").write_text(json.dumps({"shots": [{"footage": back[1]}]}))
        self.assertEqual(set(offered(3)), {front[1], back[1]})   # also what an earlier version had

    def test_nothing_recent_tells_the_admin_once(self):
        self.age_events("type = 'footage.needed'", 2)
        before = len(self.events("footage.needed"))
        for _ in range(3):
            self.assertEqual(self.options(self.pick()), [])
        self.assertEqual(len(self.events("footage.needed")), before + 1)
        self.assertEqual(self.events("footage.needed")[-1][0]["kind"], "bake")


class Pack(Base):
    """ADR-0009: the pack fills in the engine's ideas at setup; the example pack is used when the profile names none."""

    def use(self, name, pack, notes=None):
        folder = self.home / name
        folder.mkdir(exist_ok=True)
        (folder / "pack.json").write_text(json.dumps(pack))
        for role, text in (notes or {}).items():
            (folder / f"{role}.md").write_text(text)
        profile_file = self.home / "profile.json"
        before = profile_file.read_text() if profile_file.exists() else None
        profile_file.write_text(json.dumps({**(json.loads(before) if before else {}), "pack": name}))

        def back():
            profile_file.write_text(before) if before is not None else profile_file.unlink()
            server.migrate()
        self.addCleanup(back)
        server.migrate()

    def test_the_example_pack_never_replaces_a_real_one(self):
        db = self.con["postgres"]
        db.execute("insert into cards.footage_kinds (name) values ('jar')")
        db.execute("insert into cards.footage (source_id, kind, start_s, end_s) values (%s, 'jar', 0, 1)", [self.source()])
        self.addCleanup(lambda: db.execute("delete from cards.footage where kind = 'jar'; delete from cards.footage_kinds where name = 'jar'"))
        with self.assertRaisesRegex(SystemExit, "jar, which the example pack doesn't know"):
            server.migrate()
        self.assertEqual(self.sql("select retired from cards.footage_kinds where name = 'jar'"), [(False,)])

    def test_setup_fills_in_kinds_types_and_the_opener(self):
        example = json.loads((pack.EXAMPLE / "pack.json").read_text())
        self.assertEqual({r[0] for r in self.sql("select name from footage_kinds where not retired")}, set(example["kinds"]))
        self.assertEqual({r[0] for r in self.sql("select name from video_types where not retired")},
                         {n for n, t in example["types"].items() if not t.get("retired")})
        self.assertEqual(self.sql("select opener_kind, opener_days from settings"), [("bake", 10)])
        self.assertEqual(self.sql("select kinds, voiceover from topics where name = 'nutrition'"), [(["process", "tasting"], True)])

    def test_the_creators_own_pack_takes_over_and_what_is_in_use_is_kept(self):
        card = self.pick(kind="talking_head")
        self.use("mine", {"kinds": {"plate": {"about": "a plate of food", "dated": True}},
                          "types": {"talking_head": {"about": "They talk", "opener": "never"}, "plated": {"about": "One plate", "opener": "never"}}},
                 {"editor": "Plates are shot from above."})
        self.assertEqual(self.sql("select name, retired from footage_kinds where name in ('plate', 'bake', 'other') order by name"),
                         [("bake", True), ("other", False), ("plate", False)])
        self.assertEqual(self.sql("select retired from video_types where name = 'recipe'"), [(True,)])
        self.assertEqual(self.sql("select type from cards where id = %s", card), [("talking_head",)])
        self.assertEqual(self.sql("select opener_kind from settings"), [(None,)])
        self.assertIn("Plates are shot from above.", [x[2] for x in profile.skills("editor")])
        self.assertNotIn("Plates are shot from above.", [x[2] for x in profile.skills("critic")])

    def test_a_pack_that_names_what_is_not_there_is_refused(self):
        for wrong, why in (({"types": {"a": {"about": "x", "topic": "nope"}}}, "no topic nope"),
                           ({"types": {"a": {"about": "x", "opener": "always"}}}, "has no opener"),
                           ({"opener": {"kind": "plate"}, "types": {}}, "no footage kind plate"),
                           ({"types": {"a": {"about": "x", "opener": "sometimes"}}}, "opener is one of")):
            folder = self.home / "wrong"
            folder.mkdir(exist_ok=True)
            (folder / "pack.json").write_text(json.dumps(wrong))
            with self.assertRaisesRegex(ValueError, why):
                pack._read(folder, time.time())


class Redo(Base):
    def test_the_editor_gets_the_note_the_last_edit_and_the_older_ones(self):
        folder = self.home / "clips-redo"
        for v in (1, 2, 3):
            (folder / f"v{v}").mkdir(parents=True)
            (folder / f"v{v}/edit.json").write_text(json.dumps({"title": f"title {v}"}))
        (folder / "v3/edit.json").unlink()
        (folder / "v3/card.json").write_text('{"must_open": false}')
        c = {"id": 1, "type": "recipe", "label": "l", "point": "p", "start_s": 1, "end_s": 2, "source_id": 1, "stretches": [], "answers": [],
             "plan": PLAN, "last_redo": {"by": "admin", "scope": "edit", "reason": "Version 1 was better"}}
        task = agent.Agent.__new__(agent.Agent).edit_task(c, {"version": 3}, folder / "v3")
        for text in ("Version 1 was better", "Version 2's edit: ", "title 2", "Version 1's edit, only if the note asks for it", "title 1",
                     "First change what was asked. Then hold the rest against your skill"):
            self.assertIn(text, task)
        told = lambda **redo: agent.Agent.__new__(agent.Agent).edit_task({**c, "last_redo": {**c["last_redo"], **redo}}, {"version": 3}, folder / "v3")
        self.assertIn("use already_right", told(rules=True))
        self.assertNotIn("as they are now", told(by="checks"))                       # an automatic check asks for one thing

    def test_a_clip_that_keeps_to_the_rules_goes_on_as_it_is(self):
        card = self.pick()
        source = self.source_of(card)
        edit = {"shots": [{"start": 10, "end": 38}], "sound": [{"start": 10, "end": 38, "at": 0, "level": 1}], "sets": [],
                "sha256": sha("video"), "duration": 28, "file": "final-1.mp4"}
        folder = self.home / "clips" / f"card{card}"
        for v in ("v1", "v2"):
            (folder / v).mkdir(parents=True)
            (folder / v / "card.json").write_text(json.dumps({"source": source}))
        (folder / "v1/edit.json").write_text(json.dumps(edit))
        (folder / "v1/final-1.mp4").write_text("video")
        self.punch("editor", card, 3, "pass", proof={"clip_path": str(folder / "v1/final-1.mp4"), "video_sha256": sha("video"), "edit_sha256": clip.plan_sha(edit),
                                                     "duration_s": 28, "summary": "s", "copy": COPY,
                                                     "used": [{"source": source, "start_s": 10, "end_s": 38, "how": "picture"}]})
        self.check(card)
        self.review(card)
        self.con["cards_admin"].execute("select decide(%s, 1, 'redo', 'edit', '{\"rules\": true}', 'Hold it against the rules')", [card])
        job = self.next({"editor": 60})
        (folder / "v2/submit.json").write_text(json.dumps({"unchanged": "Every shot adds to the point."}))
        with mock.patch.dict("os.environ", {"CARDS_TOKEN": job["token"]}), mock.patch.object(agent.profile, "complete", lambda c: c):
            a = agent.Agent()
            self.addCleanup(a.con.close)
            self.assertTrue(a.card()["last_redo"]["rules"])
            a.editor()
        self.assertEqual(self.sql("select step, current_version from cards where id = %s", card), [(4, 2)])
        [(path, said)] = self.sql("""select v.clip_path, p.proof -> 'handover' ->> 'what_changed' from card_versions v join punches p using (card_id, version)
                                      where card_id = %s and version = 2 and p.step = 3 and p.result = 'pass'""", card)
        self.assertEqual((path, said), (str(folder / "v1/final-1.mp4"), "nothing, it already keeps to your rules. Every shot adds to the point."))


    def test_a_refused_hand_in_stops_the_card_with_its_reason_instead_of_crashing(self):
        card = self.pick()
        source = self.source_of(card)
        edit = {"shots": [{"start": 10, "end": 38}], "sound": [{"start": 10, "end": 38, "at": 0, "level": 1}], "sets": [],
                "sha256": sha("video"), "duration": 28, "file": "final-1.mp4"}
        self.punch("editor", card, 3, "pass", proof={"clip_path": "/tmp/c.mp4", "video_sha256": sha("video"), "edit_sha256": clip.plan_sha(edit),
                                                     "duration_s": 28, "summary": "s", "copy": COPY,
                                                     "used": [{"source": source, "start_s": 10, "end_s": 38, "how": "picture"}]})
        self.check(card, "redo", "edit")
        job = self.next({"editor": 60})
        folder = self.home / "clips" / f"card{card}" / "v2"
        folder.mkdir(parents=True)
        (folder / "card.json").write_text(json.dumps({"source": source}))
        (folder / "edit.json").write_text(json.dumps(edit))
        (folder / "submit.json").write_text(json.dumps({"point_in_one_sentence": "p", "copy": COPY}))
        with mock.patch.dict("os.environ", {"CARDS_TOKEN": job["token"]}), mock.patch.object(agent.profile, "complete", lambda c: c):
            a = agent.Agent()
            self.addCleanup(a.con.close)
            with self.assertRaises(psycopg.errors.RaiseException) as refused:
                a.editor()
            a.refused(refused.exception)
        [(status, owner, reason)] = self.sql("select status, stuck_owner, stuck_reason from cards where id = %s", card)
        self.assertEqual((status, owner), ("stuck", "system"))
        self.assertIn("all the same as v1", reason)
        self.assertEqual(((folder / "submit.json").exists(), (folder / "refused.json").exists()), (False, True))

    def test_the_editor_hears_at_hand_in_that_nothing_changed(self):
        folder = self.home / "clips-same"
        edit = {"shots": [{"start": 1, "end": 9}], "sound": [], "sets": [{"start": 1, "end": 9}], "sha256": sha("video")}
        for v in (1, 2):
            (folder / f"v{v}").mkdir(parents=True)
            (folder / f"v{v}/edit.json").write_text(json.dumps(edit))
        (folder / "v1/submit.json").write_text(json.dumps({"copy": COPY}))
        e = editor_tools.Editor.__new__(editor_tools.Editor)
        e.dir = folder / "v2"
        self.assertEqual(e.same_as_before(None, edit, COPY), 1)
        self.assertIsNone(e.same_as_before(None, {**edit, "sets": []}, COPY))          # a cutaway taken off the list of sets is a change
        self.assertIsNone(e.same_as_before(None, edit, {"youtube": {"title": "other", "caption": "c", "hashtags": []}}))


class Libraries(Base):
    def test_lines_are_searched_by_meaningful_words(self):
        source = self.source()
        self.con["cards_listener"].execute("select add_lines(%s, %s)", [source, Jsonb([[1, 4, "I was training my chest"], [5, 6, "Hello everyone"], [7, 8, " "]])])
        found = self.call("cards_agent", "find_lines", self.token("producer", self.source()), "trained chest")
        self.assertEqual([(f["source"], f["start_s"]) for f in found], [(source, 1)])
        self.assertEqual(self.con["cards_listener"].execute("select add_lines(%s, '[[1, 2, \"twice\"]]')", [source]).fetchone()[0], 0)
        with self.refused("wrong_actor"):
            card = self.pick()
            self.call("cards_agent", "find_lines", self.token("critic", card=card, version=1), "chest")

    def test_numbers_are_kept_per_day_and_missing_is_not_zero(self):
        def save(url, **numbers):
            self.con["cards_listener"].execute("select save_results('youtube', %s, %s)", [
                Jsonb([{"url": url, "title": "Rows", "posted_at": "2026-12-01T12:00:00Z", "numbers": numbers}]), Jsonb({"followers": 738})])
        save("https://www.youtube.com/watch?v=abcdefghijk", views=5)
        save("https://youtube.com/shorts/abcdefghijk?utm_source=x", views=9)
        rows = self.sql("select r.numbers from results r join published p on p.id = r.published_id where p.key = 'abcdefghijk'")
        self.assertEqual(rows, [({"views": 9},)])
        job = self.call("cards_agent", "my_job", self.token("producer", self.source()))
        self.assertIn("Rows", [p["title"] for p in job["posted"]])

    def test_a_post_joins_the_list_of_what_was_posted(self):
        self.posting(True)
        copy = {**COPY, "instagram": COPY["tiktok"], "facebook": COPY["tiktok"]}
        card = self.pick()
        self.edit(card, "four", copy)
        self.check(card)
        self.review(card)
        self.decide(card, "pass", proof={"platforms": ["instagram", "facebook"]})
        token = self.token("publisher", card=card, version=1)
        for platform, url in (("instagram", "https://www.instagram.com/reel/AbC_1/"), ("facebook", "https://www.facebook.com/reel/123456789012")):
            self.call("cards_publisher", "post_begin", token, card, 1, platform)
            self.call("cards_publisher", "post_update", token, card, 1, platform, "live", "x", url)
        self.punch("publisher", card, 7, "pass", token=token)
        self.assertEqual(self.sql("select platform, key, lesson from published where card_id = %s order by 1", card),
                         [("facebook", "123456789012", "Heel down"), ("instagram", "AbC_1", "Heel down")])


class PostingAgain(Base):
    def test_only_a_clear_failure_and_only_after_looking(self):
        self.posting(True)
        card = self.ready("again")
        self.decide(card, "pass")
        token = self.token("publisher", card=card, version=1)

        def update(state):
            self.call("cards_publisher", "post_update", token, card, 1, "tiktok", state, None, None)

        def looked(**proof):
            when = {"searched_from": "2020-01-01T00:00:00Z", "searched_to": "2035-01-01T00:00:00Z", "posts_seen": 12, "matches": 0}
            self.con["cards_publisher"].execute("select post_absent(%s, %s, 1, 'tiktok', %s)", [token, card, Jsonb({**when, **proof})])
        self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")
        update("unclear")
        with self.refused("not_failed"):
            self.call("cards_admin", "retry_post", card, "tiktok")
        with self.refused("already_sent"):
            self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")
        with self.refused("already_sent"):
            looked(matches=1)
        with self.refused("bad_proof"):
            looked(searched_to="2021-01-01T00:00:00Z")
        update("failed")
        with self.refused("look_first"):
            self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")
        looked()
        self.call("cards_publisher", "post_begin", token, card, 1, "tiktok")
        self.assertEqual(self.sql("select state, attempts from posts where card_id = %s", card), [("sending", 2)])
        self.call("cards_publisher", "post_begin", token, card, 1, "youtube")   # one failing never held the other


if __name__ == "__main__":
    unittest.main()
