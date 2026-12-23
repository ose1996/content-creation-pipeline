"""OF-036 §3: bounded render diagnosis on temporary records and synthetic clocks. No service, media or model."""
import errno
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import logbook  # noqa: E402
import notion_api  # noqa: E402
import render_incidents as ri  # noqa: E402
import script  # noqa: E402
import test_production_review as tprv  # noqa: E402  (module only: its test classes aren't collected here)

NOW = (1_000_000.0, 5_000.0)


def at(seconds: float) -> tuple:
    return NOW[0] + seconds, NOW[1] + seconds


class Failed(RuntimeError):
    def __init__(self, message="QA failed: x", code=None, **facts):
        super().__init__(message)
        if code:
            self.qa_code = code
        if facts:
            self.qa_facts = facts


def busy(*_):
    raise OSError(errno.EDEADLK, "Resource deadlock avoided")


class Records(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        data = self.root / "workspace" / "t" / "data"
        data.mkdir(parents=True)
        self.cfg = {"name": "t", "data": data, "env": {}, "people": {"creator": "Ose", "reviewer": "Dot"},
                    "render_diagnosis": {"enabled": True, "retries": True}}
        con = self.db()
        con.execute("create table scripts (source_id text primary key, status text, version int)")
        con.execute("create table drafts (source_id text primary key, output text)")
        con.commit()
        con.close()

    def db(self):
        return sqlite3.connect(self.cfg["data"] / "studio.db")

    def post(self, job="src_a", status="held", version=1, output=None):
        con = self.db()
        con.execute("insert or replace into scripts values (?, ?, ?)", (job, status, version))
        con.execute("insert or replace into drafts values (?, ?)", (job, output))
        con.commit()
        con.close()

    def fail(self, job="src_a", version=1, code="coverage", after=0, plan=None, **facts):
        return ri.render_failed(self.cfg, job, version, plan or {"cut": 1}, Failed(code=code, **facts), now=at(after))

    def cycle(self, after=0, reader=None, fresh=None):
        ri.cycle(self.cfg, now=at(after), reader=reader, fresh=fresh or (lambda: self.cfg))

    def claims(self, kind="retry"):
        con = sqlite3.connect(self.cfg["data"] / ri.STORE)
        n = con.execute("select count(*) from claims where kind = ?", (kind,)).fetchone()[0]
        con.close()
        return n


class Incidents(Records):
    def test_disabled_writes_nothing_and_both_switches_must_be_exactly_true(self):
        for section in (None, {}, {"enabled": "true"}, {"retries": True}):
            self.cfg["render_diagnosis"] = section
            self.assertIsNone(self.fail())
            self.cycle()
            self.assertFalse(ri.acknowledge(self.cfg, "x"))
            self.assertEqual(ri.view(self.cfg), [])
        self.assertFalse((self.cfg["data"] / ri.STORE).exists())
        self.cfg["render_diagnosis"] = {"enabled": True, "retries": "yes"}
        self.assertFalse(ri.retries_enabled(self.cfg))

    def test_repeats_are_one_private_incident_and_new_evidence_needs_a_new_acknowledgement(self):
        first = self.fail(expected_samples=13, decoded_samples=12, note="secret")
        self.assertEqual(self.fail(after=60, expected_samples=13, decoded_samples=12), first)
        [i] = ri.view(self.cfg)
        self.assertEqual((i["seen"], i["owner"], i["route"]), (2, "Engineering", "engineering"))
        self.assertIn("expected samples 13, decoded samples 12", i["detail"])
        self.assertNotIn("secret", i["detail"])
        self.assertIn("handoff to Engineering not acknowledged", i["detail"])
        self.assertTrue(ri.acknowledge(self.cfg, first, now=NOW[0]))
        self.fail(after=90, expected_samples=13, decoded_samples=12)
        self.assertIn("handoff acknowledged", ri.view(self.cfg)[0]["detail"])
        self.fail(after=120, expected_samples=14, decoded_samples=12)
        self.assertIn("not acknowledged", ri.view(self.cfg)[0]["detail"])
        self.assertEqual(os.stat(self.cfg["data"] / ri.STORE).st_mode & 0o777, 0o600)
        self.fail(version=2, after=130)
        self.assertEqual(len(ri.view(self.cfg)), 2)

    def test_only_the_structured_code_classifies_and_no_message_is_kept(self):
        for code, want in (("coverage", "coverage"), ("exclusion", "exclusion"), ("unknown", "unknown"),
                           ("surprise", "unknown"), (["coverage"], "unknown")):
            self.assertEqual(ri.qa_code(Failed(code=code)), want)
        words = "QA failed: coverage exclusion retry now; token sk-SECRET <img src=x>"
        self.assertIsNone(ri.qa_code(Failed(words)))
        ri.render_failed(self.cfg, "../../<b>", 1, {}, Failed(words), now=NOW)
        ri.render_failed(self.cfg, "src_b", 1, {}, Failed(code="exclusion"), now=at(1))
        got = ri.view(self.cfg)
        self.assertEqual([(i["class"], i["owner"]) for i in got], [("unknown", "Technical queue"), ("exclusion", "Dot")])
        raw = (self.cfg["data"] / ri.STORE).read_bytes()
        for word in (b"SECRET", b"<img", b"<b>", b"retry now"):
            self.assertNotIn(word, raw)

    def test_only_a_recorded_render_with_its_file_closes_an_incident(self):
        self.post()
        self.fail()
        out = self.root / "out.mp4"
        for status, version, made in (("held", 1, b"x"), ("rendered", 1, None), ("rendered", 1, b""),
                                      ("pending", 2, b"x")):
            out.unlink(missing_ok=True)
            if made is not None:
                out.write_bytes(made)
            self.post(status=status, version=version, output=str(out))
            self.cycle()
            self.assertEqual(len(ri.view(self.cfg)), 1, (status, made))
        out.write_bytes(b"x")
        self.post(status="rendered", version=2, output=str(out))
        self.cycle(60)
        self.assertEqual(ri.view(self.cfg), [])
        self.fail(after=120)  # seen again: open again, one inspection only
        self.post(status="held", version=1)
        self.cycle(180)
        self.assertEqual((len(ri.view(self.cfg)), self.claims("inspect")), (1, 1))

    def test_unavailable_or_foreign_storage_changes_nothing_and_runs_no_read(self):
        reader = mock.Mock()
        con = sqlite3.connect(self.cfg["data"] / ri.STORE)
        con.execute("pragma user_version = 99")
        con.close()
        before = (self.cfg["data"] / ri.STORE).read_bytes()
        with mock.patch("builtins.print"):
            self.assertIsNone(self.fail())
        for call in (lambda: self.cycle(reader=reader), lambda: ri.view(self.cfg)):
            self.assertRaises(ri.StoreError, call)
        self.assertEqual((self.cfg["data"] / ri.STORE).read_bytes(), before)
        (self.cfg["data"] / ri.STORE).unlink()
        (self.cfg["data"] / ri.STORE).mkdir()
        with mock.patch("builtins.print"):
            self.assertIsNone(self.fail())
        self.assertRaises(OSError, self.cycle, 0, reader)
        reader.assert_not_called()


class Retry(Records):
    def setUp(self):
        super().setUp()
        self.post()
        self.fail()
        self.reader = mock.Mock(return_value="the record still shows this version held")

    def test_one_delayed_read_retry_after_five_minutes_and_never_another(self):
        self.cycle(0, busy)
        for early in (1, ri.DELAY_S - 1):
            self.cycle(early, self.reader)
        self.reader.assert_not_called()
        self.cycle(ri.DELAY_S, self.reader)
        for later in (400, 4000, ri.DAY_S * 2):
            self.cycle(later, self.reader)
        self.assertEqual((self.reader.call_count, self.claims()), (1, 1))
        self.assertEqual(len(ri.view(self.cfg)), 1)  # a read that worked verifies the read, not the render

    def test_a_retry_that_fails_again_is_not_repeated(self):
        self.cycle(0, busy)
        self.cycle(300, busy)
        self.cycle(900, self.reader)
        self.reader.assert_not_called()
        self.assertEqual(self.claims(), 1)

    def test_only_allowlisted_structured_read_failures_are_retried(self):
        def other(*_):
            raise OSError(errno.ENOENT, "Resource deadlock avoided")
        self.cycle(0, other)
        self.cycle(600, self.reader)
        self.reader.assert_not_called()
        self.assertEqual(self.claims(), 0)
        locked = sqlite3.OperationalError("x")
        locked.sqlite_errorcode = 5
        self.assertTrue(ri.transient(locked))
        self.assertFalse(ri.transient(sqlite3.OperationalError("database is locked")))
        self.assertFalse(ri.transient(RuntimeError("Resource deadlock avoided")))

    def test_a_wall_clock_jump_or_a_restart_waits_the_whole_delay_again(self):
        self.cycle(0, busy)
        ri.cycle(self.cfg, now=(NOW[0] + 9999, NOW[1] + 10), reader=self.reader, fresh=lambda: self.cfg)
        ri.cycle(self.cfg, now=(NOW[0] + 10000, 3.0), reader=self.reader, fresh=lambda: self.cfg)  # restarted
        ri.cycle(self.cfg, now=(NOW[0] + 10299, 302.0), reader=self.reader, fresh=lambda: self.cfg)
        self.reader.assert_not_called()
        ri.cycle(self.cfg, now=(NOW[0] + 10300, 303.0), reader=self.reader, fresh=lambda: self.cfg)
        self.reader.assert_called_once()

    def test_the_switch_and_revision_are_checked_again_before_running(self):
        self.cycle(0, busy)
        off = dict(self.cfg, render_diagnosis={"enabled": True})
        self.cycle(300, self.reader, fresh=lambda: off)
        self.assertEqual((self.reader.call_count, self.claims()), (0, 0))
        self.post(version=2, status="pending")
        self.cycle(600, self.reader)
        self.assertEqual((self.reader.call_count, self.claims()), (0, 0))
        self.assertIn("the post changed", ri.view(self.cfg)[0]["detail"])

    def test_at_most_one_a_cycle_and_three_a_rolling_day(self):
        for n in range(1, 6):
            self.post(f"src_{n}")
            self.fail(f"src_{n}", after=n)
        for t in range(6):  # one inspection per cycle, each one failing for a passing reason
            self.cycle(t, busy)
        for n in range(6):
            before = self.reader.call_count
            self.cycle(400 + n, self.reader)
            self.assertLessEqual(self.reader.call_count - before, 1)
        self.assertEqual(self.claims(), ri.PER_DAY)

    def test_a_run_that_stops_after_claiming_has_spent_it(self):
        self.cycle(0, busy)

        def crash(*_):
            raise KeyboardInterrupt
        self.assertRaises(KeyboardInterrupt, self.cycle, 300, crash)
        self.cycle(900, self.reader)
        self.reader.assert_not_called()
        self.assertEqual(self.claims(), 1)
        self.assertIn("already spent", ri.view(self.cfg)[0]["detail"])

    def test_concurrent_cycles_run_the_retry_once(self):
        self.cycle(0, busy)
        gate, calls, errors = threading.Barrier(4), [], []

        def slow(*_):
            calls.append(1)
            return "read"

        def run():
            try:
                gate.wait(timeout=5)
                self.cycle(300, slow)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((errors, len(calls), self.claims()), ([], 1, 1))


class Stalled(Records):
    def setUp(self):
        super().setUp()
        self.post(status="pending")
        self.lock = self.root / "workspace" / ".render.lock"
        self.lock.mkdir()
        self.progress()

    def progress(self, **over):
        p = {"pid": os.getpid(), "updated": self.lock.stat().st_mtime, "stage": "rendered", "done": 10, "total": 100,
             "post": "src_a", **over}
        (self.root / "workspace" / ".render-progress.json").write_text(json.dumps(p))

    def test_slow_but_advancing_waits_and_two_missed_intervals_are_one_incident(self):
        for t in (0, 500, 599):
            self.cycle(t)
        self.progress(done=11)
        self.cycle(600)
        self.cycle(1100)
        self.assertEqual(ri.view(self.cfg), [])
        for t in (1200, 1800, 2400):
            self.progress(done=11, updated=self.lock.stat().st_mtime + t)  # a heartbeat proves no progress
            self.cycle(t)
        [i] = ri.view(self.cfg)
        self.assertEqual((i["class"], i["seen"]), ("stalled", 1))
        self.assertIn("done 11, stage rendered, total 100", i["detail"])
        self.progress(done=12)
        self.cycle(2500)
        self.assertIn("advancing again", ri.view(self.cfg)[0]["detail"])  # still open until the render is recorded
        self.assertTrue(self.lock.is_dir())

    def test_anything_unproven_stays_unknown(self):
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        for over in ({"stage": "checking"}, {"stage": "starting"}, {"pid": gone.pid}, {"post": "src_elsewhere"},
                     {"updated": self.lock.stat().st_mtime - 60}, {"done": None}):
            with self.subTest(over=over):
                self.progress(**over)
                for t in (0, 700, 1400):
                    self.cycle(t)
                self.assertEqual(ri.view(self.cfg), [])
        self.progress()
        self.lock.rmdir()
        for t in (0, 700):
            self.cycle(t)
        self.assertEqual(ri.view(self.cfg), [])

    def test_time_asleep_or_a_changed_clock_is_not_a_stall(self):
        self.cycle(0)
        ri.cycle(self.cfg, now=(NOW[0] + 90000, NOW[1] + 30), fresh=lambda: self.cfg)
        self.assertEqual(ri.view(self.cfg), [])


class LiveRenderHold(tprv.Review):
    def test_a_structured_failure_holds_once_and_is_recorded(self):
        self.w.cfg["render_diagnosis"] = {"enabled": True}
        self.carded("L2")
        self.w.approve(self.w.card(tprv.LIFT), prop=False)
        render = mock.Mock(side_effect=Failed("the check could not finish", code="coverage"))
        with mock.patch.object(script, "render_plan", render):
            self.turn()
            self.turn()
        self.assertEqual((render.call_count, self.plan(tprv.LIFT)["status"]), (1, "held"))
        [i] = ri.view(self.w.cfg)
        self.assertEqual((i["class"], i["revision"]), ("coverage", 1))


class CardRenderHold(Records):
    """The card check's own render path, with every service edge stubbed."""

    def run_check(self, error):
        self.cfg["render_diagnosis"] = {"enabled": True}
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        con.execute("drop table scripts")
        script.table(con)
        con.execute("create table publish (source_id text primary key, status text, meta text)")
        con.execute("create table sources (id text primary key, manifest text)")
        man = self.root / "man.json"
        man.write_text(json.dumps({"transcript": {"words": []}}))
        con.execute("insert into sources values ('a', ?)", (str(man),))
        plan = {"version": 1, "sid": "a", "title": "T", "mode": "full_take", "brief": {}}
        con.execute("insert into scripts values ('a', 1, 'pending', 'https://app.notion.com/p/x?y', ?, '', '', '')",
                    (json.dumps(plan),))
        con.commit()
        reads = [json.dumps({"review": "Approved", "version": "v1 · a", "notes": ""}), json.dumps({"changed": False})]
        stubs = [mock.patch.object(script, n, return_value=v) for n, v in (
            ("pending_sig", None), ("card_sig", None), ("card_instruction", {"text": ""}), ("record_acted", None),
            ("trouble_cleared", None), ("blocked", True), ("retry_swaps", None), ("clear_rejected", None),
            ("broll_library", {}), ("material_changes", []), ("mark_queued", None))]
        for p in [*stubs, mock.patch.object(script, "run_claude", side_effect=reads),
                  mock.patch.object(script, "render_plan", side_effect=error),
                  mock.patch.object(logbook, "package_held", return_value=False),
                  mock.patch("brief.post_brief", return_value=None),
                  mock.patch.object(notion_api, "brief_fingerprint", return_value=None), mock.patch("builtins.print")]:
            p.start()
            self.addCleanup(p.stop)
        script.check_scripts(self.cfg, con, None, None)
        return con.execute("select status, note from scripts").fetchone()

    def test_a_qa_code_without_the_old_words_is_still_held_and_recorded(self):
        status, note = self.run_check(Failed("Cannot reuse this edit.", code="exclusion"))
        self.assertEqual((status, note.startswith("QA failed: ")), ("held", True))
        self.assertEqual([(i["job"], i["owner"]) for i in ri.view(self.cfg)], [("a", "Dot")])

    def test_an_ordinary_failure_is_neither_held_nor_recorded(self):
        self.assertEqual(self.run_check(RuntimeError("render failed: x"))[0], "pending")
        self.assertEqual(ri.view(self.cfg), [])


if __name__ == "__main__":
    unittest.main()
