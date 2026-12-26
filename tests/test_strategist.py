"""ADR-0015: the admin's words become a proposal, which is tried in a copy of the system and written only on the admin's yes.

Run: .venv/bin/python -m unittest tests.test_strategist
"""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import agent, strategist_tools, trial
from cards.creator import skillbook
from cards.db import server
from cards.interfaces import telegram
from cards.runtime import listener
from tests import test_listener
from tests.test_cards import setUpModule, tearDownModule  # noqa: F401  (unittest runs these)

SKILL = "---\nname: edit-clips\nversion: 0.3\n---\nCut long pauses.\nKeep the words as said.\n"
WORDS = "The pause at the start is too long"


class Base(test_listener.Base):
    def setUp(self):
        super().setUp()
        self.sql("delete from messages where kind = 'proposal' or (kind = 'alert' and card_id is null) returning 1")
        self.sql("delete from feedback returning 1")
        self.sql("delete from proposals returning 1")
        folder = self.home / "skills/edit-clips"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(SKILL)
        f = self.home / "profile.json"
        before = f.read_text() if f.exists() else None
        f.write_text(json.dumps({**(json.loads(before) if before else {}), "skills": {"editor": ["skills/edit-clips/SKILL.md"]}}))
        self.addCleanup(lambda: f.write_text(before) if before is not None else f.unlink())

    def redo(self, card, words=WORDS, version=1):
        return self.call("cards_admin", "decide", card, version, "redo", "edit", {}, words)

    def strategist(self):
        job = self.next({"strategist": 60})
        self.assertEqual(job["agent"], "strategist")
        return job

    def propose(self, job, covers, old="Cut long pauses.", new="Cut long pauses, also before the first word."):
        return self.con["cards_agent"].execute("select strategist_answer(%s, %s, %s, %s, %s, %s)",
                                               [job["token"], "Pauses at the start count too", Jsonb(covers), "edit-clips", old, new]).fetchone()[0]

    def feedback(self):
        return [r[0] for r in self.sql("select id from feedback where run_id is null order by id")]

    def tried(self, proposal, trial_result=None):
        job = self.next({"trial": 60})
        self.assertEqual(job["agent"], "trial")
        self.con["cards_agent"].execute("select trial_done(%s, %s, 1.5)", [job["token"], Jsonb(trial_result or {"clips": []})])
        self.finish(job)
        return self.sql("select id from messages where proposal_id = %s and reason is null", proposal)[0][0]


class Feedback(Base):
    def test_the_admins_words_are_kept_and_wake_the_strategist(self):
        card = self.ready()
        self.redo(card)
        other = self.ready()
        self.call("cards_admin", "decide", other, 1, "drop", None, {}, "Nobody cares about this one")
        self.call("cards_admin", "note_rule", "Never end on a question")
        self.assertEqual(self.sql("select kind, words, card_id, version from feedback order by id"),
                         [("redo", WORDS, card, 1), ("drop", "Nobody cares about this one", other, 1), ("rule", "Never end on a question", None, None)])
        job = self.strategist()
        self.assertIsNone(job["source"])
        context = self.call("cards_agent", "my_job", job["token"])
        self.assertEqual([f["words"] for f in context["feedback"]], [WORDS, "Nobody cares about this one", "Never end on a question"])
        self.assertEqual({c["card"] for c in context["cards"]}, {card, other})
        self.assertIsNone(self.next({"strategist": 60}))                                        # one run takes all of it

    def test_no_change_is_an_answer_and_the_admin_hears_why(self):
        self.redo(self.ready())
        job = self.strategist()
        with self.refused("bad_proof"):
            self.con["cards_agent"].execute("select strategist_answer(%s, 'x', %s)", [job["token"], Jsonb([999999])])
        self.con["cards_agent"].execute("select strategist_answer(%s, %s, %s)", [job["token"], "Only a rule for this one clip would do", Jsonb(self.feedback())])
        self.assertEqual(self.feedback(), [])
        self.assertEqual(self.sql("select reason from messages where kind = 'alert' and card_id is null"),
                         [("The Strategist proposes no skill change: Only a rule for this one clip would do",)])
        with self.refused("step_closed"):
            self.con["cards_agent"].execute("select strategist_answer(%s, 'again', %s)", [job["token"], Jsonb([1])])
        self.assertEqual(self.finish(job), "done")


class Proposals(Base):
    def test_a_proposal_is_tried_and_written_only_on_the_admins_yes(self):
        self.redo(self.ready())
        job = self.strategist()
        proposal = self.propose(job, self.feedback())["proposal"]
        self.finish(job)
        self.redo(self.ready(), "Too slow")                                                     # waits while one proposal is open
        self.assertIsNone(self.next({"strategist": 60}))
        message = self.tried(proposal)
        self.assertEqual(self.sql("select state, cost_usd from proposals where id = %s", proposal), [("tried", 1.5)])
        text, keys = telegram.proposal_text(self.con["cards_telegram"].cursor(row_factory=dict_row),
                                            self.con["cards_telegram"].cursor(row_factory=dict_row).execute(
                                                "select * from messages where id = %s", [message]).fetchone())
        self.assertIn('Was: "Cut long pauses."', text)
        self.assertEqual([b["text"] for b in keys["inline_keyboard"][0]], ["Yes", "No"])
        self.assertEqual((self.home / "skills/edit-clips/SKILL.md").read_text(), SKILL)        # nothing changes before the yes
        self.call("cards_telegram", "telegram_answer", message, "yes", None, None, None)
        li = self.listen()
        li.skills()
        now = (self.home / "skills/edit-clips/SKILL.md").read_text()
        self.assertIn("version: 0.4", now)
        self.assertIn("Cut long pauses, also before the first word.", now)
        before, after = self.sql("select version_before, version_after from proposals where id = %s", proposal)[0]
        self.assertEqual((before.split()[0], after.split()[0]), ("0.3", "0.4"))
        self.assertEqual((self.home / "skills/edit-clips/versions" / f"{before.split()[1]}.md").read_text(), SKILL)
        self.assertEqual(self.strategist()["agent"], "strategist")                             # what waited goes on now

        self.call("cards_admin", "roll_back", proposal)
        li.skills()
        self.assertEqual((self.home / "skills/edit-clips/SKILL.md").read_text(), SKILL)
        self.assertEqual(self.sql("select state from proposals where id = %s", proposal), [("rolled_back",)])

    def test_a_no_with_words_goes_back_to_the_strategist(self):
        self.redo(self.ready())
        job = self.strategist()
        proposal = self.propose(job, self.feedback())["proposal"]
        self.finish(job)
        self.call("cards_admin", "decide_proposal", self.tried(proposal) and proposal, False, "It cuts breaths that carry meaning")
        self.assertEqual(self.sql("select kind, words, proposal_id from feedback where run_id is null"),
                         [("reply", "It cuts breaths that carry meaning", proposal)])
        context = self.call("cards_agent", "my_job", self.strategist()["token"])
        self.assertEqual(context["proposals"][0]["replies"], ["It cuts breaths that carry meaning"])

    def test_redos_rising_after_a_change_offer_a_rollback_once(self):
        for _ in range(10):
            self.decide(self.ready(), "pass")
        self.redo(self.ready())
        job = self.strategist()
        proposal = self.propose(job, self.feedback())["proposal"]
        self.finish(job)
        self.call("cards_telegram", "telegram_answer", self.tried(proposal), "yes", None, None, None)
        self.listen().skills()
        for result in ("redo", "redo", "pass", "redo", "redo"):
            card = self.ready()
            self.call("cards_admin", "decide", card, 1, result, "edit" if result == "redo" else None, {}, "Still slow" if result == "redo" else None)
        self.assertEqual(self.call("cards_listener", "offer_rollbacks"), 1)
        self.assertEqual(self.call("cards_listener", "offer_rollbacks"), 0)
        reason, = self.sql("select reason from messages where proposal_id = %s and reason is not null", proposal)[0]
        self.assertIn("4 of the next 5", reason)


class Tools(Base):
    def test_the_tools_refuse_what_is_not_a_small_real_change(self):
        folder = self.home / "strategist/test"
        folder.mkdir(parents=True, exist_ok=True)
        media_job = {"feedback": [{"id": 7}], "cards": [{"card": 1}], "proposals": []}
        (folder / "job.json").write_text(json.dumps(media_job))
        seen = {}
        with mock.patch.dict(os.environ, {"SDIR": str(folder), "WHO": "test"}), \
                mock.patch.object(strategist_tools, "serve", side_effect=lambda t, who: seen.update({n: f for n, _, _, f in t})):
            strategist_tools.main()
        self.assertIn("edit-clips", seen["skills"]())
        for args, why in (({"skill": "agents"}, "no such skill"), ({"old_text": "Not in it"}, "exactly once"),
                          ({"new_text": "x" * 2000}, "smallest change"), ({"covers": [8]}, "covers")):
            call = {"why": "w", "covers": [7], "skill": "edit-clips", "old_text": "Cut long pauses.", "new_text": "Cut pauses.", **args}
            with self.assertRaisesRegex(ValueError, why):
                seen["answer"](**call)
        self.assertEqual(seen["answer"](why="w", covers=[7], skill="edit-clips", old_text="Cut long pauses.", new_text="Cut pauses."),
                         "recorded. You are done.")
        with self.assertRaisesRegex(ValueError, "only the clips"):
            seen["clip"](card=2, version=1)

    def test_the_strategists_answer_goes_through_its_own_code(self):
        self.redo(self.ready())
        job = self.strategist()
        ids = self.feedback()

        def claude(_self, task, where, tools, env):
            self.assertIn(WORDS, task)
            (where / "answer.json").write_text(json.dumps({"why": "General", "covers": ids, "skill": "edit-clips",
                                                            "old_text": "Cut long pauses.", "new_text": "Cut pauses longer than a breath."}))
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": job["token"]}), mock.patch.object(agent.Agent, "claude", claude):
            a = agent.Agent()
            self.addCleanup(a.con.close)
            a.strategist()
        self.assertEqual(self.sql("select skill, state from proposals"), [("edit-clips", "trying")])


class Trial(Base):
    def test_a_trial_runs_in_a_copy_and_the_real_cards_stay_as_they_were(self):
        card = self.ready()
        self.redo(card)
        job = self.strategist()
        proposal = self.propose(job, self.feedback())["proposal"]
        self.finish(job)
        self.roles(only=("editor", "checks", "critic"), seconds=60)
        before = self.sql("select count(*) from punches where card_id = %s", card)
        run = self.next({"trial": 600})
        with mock.patch.dict(os.environ, {"CARDS_TOKEN": run["token"]}), mock.patch.object(trial, "LOOK", 0.5), \
                mock.patch.object(trial.share, "upload", return_value="https://drive/x"):
            a = agent.Agent()
            self.addCleanup(a.con.close)
            trial.run(a)
        self.assertEqual(self.sql("select count(*) from punches where card_id = %s", card), before)   # the real card didn't move
        state, result, cost = self.sql("select state, trial, cost_usd from proposals where id = %s", proposal)[0]
        self.assertEqual((state, result["stopped"]), ("tried", ""))
        tried = {c["card"]: c for c in result["clips"]}
        self.assertEqual((tried[card]["why"], tried[card]["new"]["version"], tried[card]["new"]["checks"], tried[card]["new"]["critic"]["result"]),
                         ("feedback", 2, "pass", "pass"))
        self.assertEqual(tried[card]["old"]["version"], 2)                                    # what the old skill made from the same words
        self.assertEqual(list(Path("/tmp").glob(f"cards-trial{proposal}-*")), [])            # the copy is gone
        self.assertEqual(self.sql("select count(*) from messages where proposal_id = %s", proposal), [(1,)])


if __name__ == "__main__":
    unittest.main()
