"""The queue and the listener, with a fake agent on a throwaway server. No real agent, launchd job or service is used.

Run: .venv/bin/python -m unittest tests.test_listener
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.db import server
from cards.runtime import listener
from tests import test_cards
from tests.test_cards import setUpModule, tearDownModule  # noqa: F401  (unittest runs these)

ROOT = Path(__file__).resolve().parents[1]
ALL = {"producer": 60, "editor": 60, "checks": 60, "critic": 60}


def alive(pid: int) -> bool:
    out = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


class Base(test_cards.Base):
    def setUp(self):
        self.home = server.home()
        self.sql("update deliveries set state = 'done', lease_expires_at = null returning 1")
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        self.sql("update pauses set ended_at = now() where ended_at is null returning 1")
        self.sql("update settings set daily_runs = 100000 returning 1")
        for f in ("fake.json", "agents.json", "hung"):
            (self.home / f).unlink(missing_ok=True)

    def roles(self, seconds=30, only=ALL, max_runs=1):
        (self.home / "agents.json").write_text(json.dumps({"max_runs": max_runs, "roles": {
            r: {"command": [sys.executable, str(ROOT / "tests/fake_agent.py"), r], "seconds": seconds} for r in only}}))

    def plan(self, **modes):
        (self.home / "fake.json").write_text(json.dumps(modes))

    def until(self, ready, seconds=60, step=None):
        end = time.monotonic() + seconds
        while not ready():
            self.assertLess(time.monotonic(), end, "waited too long")
            if step:
                step()
            time.sleep(0.05)

    def listen(self):
        li = listener.Listener()
        li.open()
        self.addCleanup(li.shut_down)
        return li

    def idle(self, li):
        """Run it until nothing is running or waiting for a role that is on."""
        li.step()
        self.until(lambda: not li.jobs, step=li.step)

    def next(self, agents=ALL, con=None):
        return (con or self.con["cards_listener"]).execute("select start_next_job(%s)", [Jsonb(agents)]).fetchone()[0]

    def finish(self, job, status="ok"):
        return self.con["cards_listener"].execute("select finish_job(%s, %s)", [job["run"], status]).fetchone()[0]

    def runs(self, card):
        return self.sql("select agent, exit_status from runs where card_id = %s and event_id is not null order by id", card)


class Queue(Base):
    def test_workers_racing_for_one_event_start_one_run(self):
        card = self.pick()

        def go(_):
            with server.connect("cards_listener") as con:
                return self.next(con=con)
        with ThreadPoolExecutor(8) as pool:
            jobs = [j for j in pool.map(go, range(8)) if j]
        self.assertEqual([(j["agent"], j["card"]) for j in jobs if j["card"] == card], [("editor", card)])

    def test_the_same_event_twice_changes_nothing(self):
        card = self.pick()
        job = self.next({"editor": 60})
        self.edit(card, token=job["token"])
        self.assertEqual(self.finish(job), "done")
        self.assertEqual(self.finish(job), "already")
        before = self.sql("select (select count(*) from runs), (select count(*) from punches), (select count(*) from events)")
        self.sql("update deliveries set state = 'pending' where event_id = %s returning 1", job["event"])
        self.assertIsNone(self.next({"editor": 60}))
        self.assertEqual(self.sql("select (select count(*) from runs), (select count(*) from punches), (select count(*) from events)"), before)

    def test_a_role_that_is_off_leaves_its_event_waiting(self):
        card = self.pick()
        self.assertIsNone(self.next({"critic": 60}))
        self.assertEqual(self.next({"editor": 60})["card"], card)

    def test_an_expired_lease_is_taken_over_without_counting(self):
        card = self.pick()
        first = self.next({"editor": 60})
        self.assertIsNone(self.next({"editor": 60}))
        self.sql("update deliveries set lease_expires_at = now() - interval '1 second' where event_id = %s returning 1", first["event"])
        second = self.next({"editor": 60})
        self.assertEqual((second["card"], second["attempt"]), (card, 1))
        with self.refused("token_used"):
            self.edit(card, token=first["token"])
        self.edit(card, token=second["token"])

    def test_endless_interruptions_end_with_the_admin(self):
        card = self.pick()
        results = [self.finish(self.next({"editor": 60}), "interrupted") for _ in range(6)]
        self.assertEqual(results, ["interrupted"] * 5 + ["failed"])
        self.assertEqual(self.state(card)[0], "stuck")

    def test_a_drop_while_an_agent_works_is_not_a_failure(self):
        card = self.pick()
        job = self.next({"editor": 60})
        self.decide(card, "drop")
        with self.refused("card_closed"):
            self.edit(card, token=job["token"])
        self.assertEqual(self.finish(job, "crashed"), "done")

    def test_when_the_deciding_producer_fails_the_admin_hands_it_back(self):
        card, _ = self.limit()
        self.sql("update sources set producer_done_at = now() returning 1")  # it had finished picking
        for _ in range(2):
            result = self.finish(self.next({"producer": 60}), "crashed")
        self.assertEqual(result, "failed")
        self.assertEqual(self.sql("select stuck_owner from cards where id = %s", card), [("admin",)])
        self.call("cards_admin", "resolve", card, "try again")
        self.assertEqual(self.sql("select stuck_owner, stuck_reason, redo_limit_hit from cards where id = %s", card),
                         [("producer", "Clear and complete", True)])
        job = self.next({"producer": 60})
        self.call("cards_agent", "producer_decide", job["token"], card, "send", "Good enough")
        self.assertEqual((self.finish(job), self.state(card)[1]), ("done", 6))

    def test_only_the_listener_may_run_the_queue(self):
        for role in ("cards_agent", "cards_admin", "cards_telegram", "cards_publisher"):
            with self.assertRaises(test_cards.psycopg.errors.InsufficientPrivilege):
                self.con[role].execute("select start_next_job('{}')")


class Agents(Base):
    def test_a_video_goes_from_received_to_ready(self):
        self.roles()
        source = self.source()  # received while no listener is running
        li = self.listen()
        self.idle(li)
        cards = self.sql("select id, status, step from cards where source_id = %s order by id", source)
        self.assertEqual([c[1:] for c in cards], [("open", 6)] * 2)
        for c in cards:
            self.assertEqual(self.runs(c[0]), [("editor", "ok"), ("checks", "ok"), ("critic", "ok")])
        self.assertEqual(self.sql("select count(*) from deliveries where consumer = 'agents' and state <> 'done'"), [(0,)])

    def test_picking_nothing_is_a_valid_answer(self):
        self.roles()
        self.plan(producer=["none"])
        source = self.source()
        self.idle(self.listen())
        self.assertEqual(self.sql("select producer_note, failed_reason from sources where id = %s", source),
                         [("Nothing makes one complete point", None)])
        self.assertEqual(self.sql("select count(*) from runs where source_id = %s", source), [(1,)])


class Failures(Base):
    def test_a_crash_is_retried_once(self):
        self.roles(only=["editor"])
        self.plan(editor=["crash", "punch"])
        card = self.pick()
        self.idle(self.listen())
        self.assertEqual(self.runs(card), [("editor", "crashed"), ("editor", "ok")])
        self.assertEqual(self.state(card), ("open", 4, 1))

    def test_two_failures_end_with_the_admin_and_the_reason(self):
        for mode, why in (("crash", "it crashed (exit code 3)"), ("nothing", "it ended without recording an answer")):
            self.roles(only=["editor"])
            self.plan(editor=[mode])
            card = self.pick()
            li = self.listen()
            self.idle(li)
            li.shut_down()
            self.assertEqual(self.sql("select status, stuck_owner, stuck_reason from cards where id = %s", card),
                             [("stuck", "admin", f"The Editor failed twice: {why}")])
            self.assertEqual(len(self.runs(card)), 2)
            types = [r[0] for r in self.sql("select type from events where card_id = %s order by id", card)]
            self.assertEqual(types, ["card.created", "run.failed", "run.failed", "needs.admin"])

    def test_a_crash_after_punching_is_not_a_failure(self):
        self.roles(only=["editor"])
        self.plan(editor=["late"])
        card = self.pick()
        self.idle(self.listen())
        self.assertEqual(self.runs(card), [("editor", "crashed")])
        self.assertEqual(self.state(card), ("open", 4, 1))

    def test_a_hung_agent_is_ended_with_its_children(self):
        self.roles(seconds=2, only=["editor"])
        self.plan(editor=["hang"])
        card = self.pick()
        li = self.listen()
        self.until((self.home / "hung").exists, step=li.step)
        pids = [int(p) for p in (self.home / "hung").read_text().split()]
        self.assertTrue(all(map(alive, pids)))
        self.plan(editor=["nothing"])
        self.idle(li)
        self.assertFalse(any(map(alive, pids)))
        self.assertEqual(self.runs(card), [("editor", "timeout"), ("editor", "ok")])
        self.assertEqual(self.state(card)[0], "stuck")


class Limits(Base):
    def test_a_failed_source_waits_for_the_admin_then_runs_again(self):
        self.roles(only=["producer"])
        self.plan(producer=["crash", "crash", "punch"])
        source = self.source()
        li = self.listen()
        self.idle(li)
        self.assertEqual(self.sql("select failed_reason from sources where id = %s", source),
                         [("The Producer failed twice: it crashed (exit code 3)",)])
        self.call("cards_admin", "retry_source", source)
        self.idle(li)
        self.assertEqual(self.sql("select count(*) from cards where source_id = %s", source), [(2,)])

    def test_one_run_at_a_time_unless_told_otherwise(self):
        for limit in (1, 3):
            self.roles(only=["editor"], max_runs=limit)
            self.plan(editor=["hang"])
            for _ in range(4):
                self.pick()
            li = self.listen()
            li.step()
            li.step()
            self.assertEqual(len(li.jobs), limit)
            listener.GRACE, grace = 0.2, listener.GRACE
            li.shut_down()
            listener.GRACE = grace
            self.setUp()


class Process(Base):
    """The listener as a separate process, the way launchd runs it."""

    def spawn(self):
        p = subprocess.Popen([sys.executable, "-m", "cards.runtime.listener"], cwd=ROOT,
                             env={**os.environ, "PYTHONPATH": str(ROOT)})
        self.addCleanup(lambda: (p.kill(), p.wait()) if p.poll() is None else None)
        return p

    def test_a_killed_listener_leaves_nothing_behind(self):
        self.roles(only=["editor"])
        self.plan(editor=["hang", "punch"])
        card = self.pick()
        first = self.spawn()
        self.until((self.home / "hung").exists)
        self.until(lambda: list((self.home / "runs").glob("*.json")))
        first.kill()
        first.wait()
        pids = [int(p) for p in (self.home / "hung").read_text().split()]
        self.assertTrue(all(map(alive, pids)))
        second = self.spawn()
        self.until(lambda: self.state(card)[1] == 4)
        self.assertFalse(any(map(alive, pids)))
        self.until(lambda: self.runs(card) == [("editor", "interrupted"), ("editor", "ok")])
        second.send_signal(signal.SIGTERM)
        self.assertEqual(second.wait(10), 0)

    def test_it_wakes_at_once_and_survives_a_database_restart(self):
        self.roles(only=["editor"])
        p = self.spawn()
        self.until(lambda: self.sql("select 1 from listener_status where pid = %s", p.pid))
        time.sleep(0.5)
        start = time.monotonic()
        card = self.pick()
        self.until(lambda: self.state(card)[1] == 4, 10)
        self.assertLess(time.monotonic() - start, 10)  # woken by the notification, not the 30-second sweep
        for c in self.con.values():
            c.close()
        server.stop()
        self.until(server.running, 15)
        type(self).con = {}
        self.until(self.reconnect, 10)
        card = self.pick()
        self.until(lambda: self.state(card)[1] == 4, 15)
        self.assertIsNone(p.poll())
        p.terminate()
        self.assertEqual(p.wait(10), 0)

    def reconnect(self):
        try:
            type(self).con = {r: server.connect(r) for r in (*server.LOGINS, "postgres")}
            return True
        except test_cards.psycopg.OperationalError:
            return False

    def test_a_second_listener_refuses_to_run(self):
        self.listen()
        p = self.spawn()
        self.assertEqual(p.wait(10), 1)


if __name__ == "__main__":
    unittest.main()
