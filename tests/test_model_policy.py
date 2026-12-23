"""The manual model policy and the pinned launch. Synthetic fixtures in temporary folders; the CLI is a stub file in a
versioned-looking path and subprocess.run is replaced: nothing is launched."""
import ast
import json
import os
import re
import runpy
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import autoedit  # noqa: E402
import broll  # noqa: E402
import common  # noqa: E402
import cuts  # noqa: E402
import learning_metrics  # noqa: E402
import live  # noqa: E402
import logbook  # noqa: E402
import model_policy as mp  # noqa: E402
import notion_api  # noqa: E402
import publish  # noqa: E402
import script  # noqa: E402

SECRET = "SECRET-CONTENT"
SONNET, OPUS, HAIKU = mp.MODELS


def said(model, **more):
    return dict({"type": "assistant", "message": {"model": model, "content": SECRET}}, **more)


def ended(**more):
    return dict({"type": "result", "subtype": "success", "is_error": False, "result": "answer", "total_cost_usd": 0.5,
                 "modelUsage": {SONNET: {"costUSD": 0.4}, HAIKU: {"costUSD": 0.1}}}, **more)


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        self.exe = self.cli("2.1.353")
        # every task is run by some pipeline: this one plans cuts, tags B-roll, reads lives and verifies the planner
        self.cfg = {"name": "p", "data": self.dir / "data", "dashboard": {"model_settings_enabled": True},
                    "env": {"DRIVE_ROOT": "d"}, "broll": {"drive_folder": "B"}, "live": {"on": 1},
                    "drive": {"lives": "L"}, "routine_planner": {"verified_read": True}}
        self.log = self.dir / "usage.jsonl"
        for target, name, new in ((common, "USAGE_LOG", self.log), (publish, "CLAUDE", self.exe)):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.launched = []

    def cli(self, version):
        path = self.dir / "claude" / "versions" / version
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        return str(path)

    def rows(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def stub(self, *events, code=0, out=None, err="", raises=None):
        def run(cmd, **kw):
            self.launched.append(cmd)
            if raises:
                raise raises
            text = "\n".join(json.dumps(e) for e in events) if out is None else out
            return subprocess.CompletedProcess(cmd, code, stdout=text, stderr=err)
        return mock.patch.object(subprocess, "run", run)

    def chosen(self, task="cut-plan", model=SONNET):
        mp.initialize(self.cfg)
        mp.save(self.cfg, task, model, 0)
        return mp.resolve(self.cfg, task, self.exe)

    def held(self, reason, call):
        with self.assertRaises(mp.ModelPolicyHold) as got:
            call()
        self.assertEqual(got.exception.reason, reason)
        return got.exception


class Resolving(Temp):
    def test_off_ignores_the_store_and_malformed_or_missing_holds(self):
        for off in ({}, {"dashboard": {}}, {"dashboard": {"enabled": True, "model_settings_enabled": False}},
                    {"model_settings_enabled": True}, {"model_settings_enabled": "yes"}):
            cfg = {"name": "p", "data": self.dir / "none", **off}
            self.assertEqual((mp.resolve(cfg, "cut-plan", "no-cli").model, mp.resolve(cfg, "cut-plan", "x").active),
                             (None, False))
            self.assertEqual(mp.resolve(cfg, mp.PLANNER, "no-cli", baseline=OPUS).model, OPUS)
            self.assertFalse((self.dir / "none").exists())
        bad_flags = [{"model_settings_enabled": v} for v in ("true", 1, None)]
        for bad in (None, True, [], "on", *bad_flags):
            self.cfg["dashboard"] = bad
            self.held("policy_flag_malformed", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
            self.assertEqual((mp.snapshot(self.cfg)["enabled"], mp.snapshot(self.cfg)["problem"]),
                             (None, "policy_flag_malformed"))
        self.cfg["dashboard"] = {"model_settings_enabled": True}
        self.assertIs(mp.enabled(self.cfg), True)
        self.held("store_missing", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
        self.assertEqual(mp.snapshot(self.cfg)["problem"], "store_missing")
        self.assertFalse(mp.store_path(self.cfg).exists())

    def test_the_store_is_private_validated_and_never_reset(self):
        path = mp.initialize(self.cfg)
        self.assertEqual((stat.S_IMODE(path.parent.stat().st_mode), stat.S_IMODE(path.stat().st_mode)), (0o700, 0o600))
        self.assertEqual(os.listdir(path.parent), [path.name])
        mp.save(self.cfg, "cut-plan", OPUS, 0)
        mp.initialize(self.cfg)
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", self.exe).model, OPUS)
        os.chmod(path, 0o644)
        self.held("store_invalid", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
        os.chmod(path, 0o600)
        with sqlite3.connect(path) as con:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("delete from audit")
        con.close()
        lock = sqlite3.connect(path, isolation_level=None)
        lock.execute("begin exclusive")
        with mock.patch.object(mp, "BUSY_S", 0):
            self.held("store_unavailable", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
        lock.close()
        self.held("store_invalid", lambda: mp.resolve({**self.cfg, "name": "other"}, "cut-plan", self.exe))
        path.write_bytes(b"not a database")
        self.held("store_invalid", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
        with self.assertRaises(mp.StoreError):
            mp.initialize(self.cfg)
        self.assertEqual(path.read_bytes(), b"not a database")

    def test_choices_are_per_task_and_compare_and_swap(self):
        mp.initialize(self.cfg)
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", "no-cli").model, None)
        self.assertEqual(mp.resolve(self.cfg, mp.PLANNER, self.exe, baseline=HAIKU).model, HAIKU)
        first = mp.save(self.cfg, "cut-plan", OPUS, 0)
        self.assertEqual(mp.save(self.cfg, "cut-plan", OPUS, first), first)
        with self.assertRaises(mp.StaleRevision):
            mp.save(self.cfg, "cut-plan", SONNET, 0)
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", self.exe).model, OPUS)
        self.assertEqual(mp.resolve(self.cfg, "live-scan", self.exe).model, None)
        for task, model in (("log-answer", OPUS), ("nothing", OPUS), ("cut-plan", "opus")):
            with self.assertRaises(ValueError):
                mp.save(self.cfg, task, model, 0)
        with self.assertRaises(ValueError):
            mp.resolve(self.cfg, "strict-release-write", self.exe)
        with self.assertRaises(ValueError):
            mp.resolve(self.cfg, "cut-plan", self.exe, baseline=OPUS)
        rows = {t["key"]: t for t in mp.snapshot(self.cfg)["tasks"]}
        self.assertEqual((rows["cut-plan"]["selected"], rows["cut-plan"]["revision"]), (OPUS, first))
        self.assertNotIn("models", rows["log-answer"])

    def test_only_a_catalogued_cli_takes_an_explicit_model(self):
        self.chosen()
        self.held("cli_unsupported", lambda: mp.resolve(self.cfg, "cut-plan", self.cli("2.2.0")))
        self.assertEqual(mp.resolve(self.cfg, "live-scan", self.cli("2.2.0")).model, None)
        other = self.dir / "claude-bin"
        other.write_text("")
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout="2.1.353 (Claude Code)\n", stderr="")) as asked:
            self.assertEqual((mp.cli_version(str(other)), mp.cli_version(str(other))), ("2.1.353", "2.1.353"))
        self.assertEqual(asked.call_count, 1)
        self.assertEqual(self.rows(), [])


class Launching(Temp):
    def call(self, pin, **kw):
        return publish.run_claude(SECRET, pin=pin, **kw)

    def test_a_verified_answer_is_returned_after_one_launch(self):
        pin = self.chosen()
        helper = said(HAIKU, parent_tool_use_id="t1")
        with self.stub({"type": "system"}, said(SONNET), helper, ended()):
            self.assertEqual(self.call(pin, tools="Read"), "answer")
        [cmd] = self.launched
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertEqual(cmd[cmd.index("--model") + 1], SONNET)
        self.assertIn("--verbose", cmd)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")
        self.assertFalse({"--effort", "--json-schema", "--fallback-model"} & set(cmd))
        [row] = self.rows()
        self.assertEqual((row["task"], row["policy_task"], row["pipeline"], row["requested_model"], row["main_model"],
                          row["actual_models"], row["cost_basis"], row["outcome"], row["policy_hold"]),
                         ("cut-plan", "cut-plan", "p", SONNET, SONNET, sorted([SONNET, HAIKU]), "cli_estimate", "ok",
                          None))
        self.assertEqual(row["selection_revision"], pin.selection_revision)
        self.assertNotIn(SECRET, self.log.read_text())

    def test_another_main_model_holds_that_task_only_until_the_owner_acts(self):
        pin = self.chosen()
        other = self.chosen("live-scan")
        with self.stub(said(HAIKU), ended()):
            got = self.held("receipt_mismatch", lambda: self.call(pin))
        self.assertTrue(got.recorded)
        self.assertEqual((self.rows()[0]["main_model"], self.rows()[0]["outcome"]), (HAIKU, "invalid_reply"))
        with self.stub(said(SONNET), ended()):
            self.held("receipt_mismatch", lambda: self.call(pin))
            self.held("receipt_mismatch", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
            self.assertEqual(len(self.launched), 1)
            self.assertEqual(self.call(other), "answer")
        rows = {t["key"]: t for t in mp.snapshot(self.cfg)["tasks"]}
        self.assertEqual(rows["cut-plan"]["hold"]["reason"], "receipt_mismatch")
        mp.save(self.cfg, "cut-plan", SONNET, pin.selection_revision, retry=True)
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", self.exe).model, SONNET)

    def test_a_hold_for_an_old_selection_does_not_stop_a_new_one(self):
        pin = self.chosen()
        self.assertTrue(mp.record_hold(pin, "access_denied"))
        mp.save(self.cfg, "cut-plan", OPUS, pin.selection_revision)
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", self.exe).model, OPUS)

    def test_unverifiable_and_refused_runs_hold(self):
        refused = said("<synthetic>", error="model_not_found")
        for task, reason, kw, events in (
                ("cut-plan", "receipt_unverified", {}, [ended()]),
                ("live-scan", "receipt_unverified", {}, [said(SONNET)]),
                ("live-sets", "model_unavailable", {"code": 1}, [refused, ended(is_error=True)]),
                ("live-find", "access_denied", {"code": 1}, [ended(is_error=True, api_error_status=403)]),
                ("footage-look", "model_unavailable",
                 {"code": 1, "err": "There's an issue with the selected model (x)."}, [])):
            pin = self.chosen(task)
            with self.stub(*events, **kw):
                self.held(reason, lambda: self.call(pin))
        self.assertEqual(len(self.launched), 5)
        self.assertEqual(len(self.rows()), 5)

    def test_ordinary_failures_stay_ordinary(self):
        pin = self.chosen()
        with self.stub(ended(subtype="error_during_execution", is_error=True, api_error_status=401,
                             result="sign in"), code=1):
            with self.assertRaisesRegex(RuntimeError, "claude failed: sign in"):
                self.call(pin)
        with self.stub(out='{"torn', code=1):
            with self.assertRaises(RuntimeError) as got:
                self.call(pin)
        self.assertNotIn("torn", str(got.exception))
        self.held("in_progress", lambda: self.call(pin))  # a torn stream proves no outcome
        mp.save(self.cfg, "cut-plan", SONNET, pin.selection_revision, retry=True)
        pin = mp.resolve(self.cfg, "cut-plan", self.exe)
        with self.stub(raises=subprocess.TimeoutExpired("claude", 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.call(pin)
        self.assertEqual([r["outcome"] for r in self.rows()], ["nonzero_exit", "nonzero_exit", "timeout"])
        self.held("in_progress", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))  # nothing proves the child ended

    def test_a_hold_that_cannot_be_saved_still_discards_the_answer(self):
        pin = self.chosen()
        with self.stub(said(OPUS), ended()), mock.patch.object(mp, "settle",
                                                              side_effect=mp.StoreError("store_unavailable")):
            self.assertIs(self.held("receipt_mismatch", lambda: self.call(pin)).recorded, False)
        with self.stub(said(SONNET), ended()):  # the marker stayed, so nothing repeats the call
            self.held("in_progress", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
            self.held("in_progress", lambda: self.call(pin))
        self.assertEqual(len(self.launched), 1)

    def test_default_pins_keep_the_json_call_and_bad_pins_and_flags_never_launch(self):
        mp.initialize(self.cfg)
        pin = mp.resolve(self.cfg, "cut-plan", self.exe)
        reply = json.dumps({"result": "plain", "modelUsage": {OPUS: {}}})
        with self.stub(out=reply):
            self.assertEqual(self.call(pin), "plain")
            self.assertEqual(publish.run_claude("x"), "plain")
            common.claude_cli([self.exe, "-p", "--model", "any-model"], "x", 1)
        pinned, plain, own = self.launched
        self.assertEqual(pinned, plain)
        self.assertNotIn("--model", plain)
        self.assertEqual(own[own.index("--model") + 1], "any-model")
        first, second = self.rows()[:2]
        self.assertEqual((first["task"], first["main_model"], first["requested_model"]), ("cut-plan", None, None))
        self.assertNotIn("policy_task", second)
        forged = mp.Pin("cut-plan", "cut-plan", "p", SONNET, 0, None, "override", False)
        with self.stub():
            self.held("invalid_pin", lambda: common.claude_cli([self.exe, "-p"], "x", 1, pin=forged))
            self.held("conflicting_model_flag",
                      lambda: common.claude_cli([self.exe, "-p", "--model", OPUS], "x", 1, pin=pin))
        self.assertEqual(len(self.launched), 3)

    def test_a_reported_error_with_exit_0_is_an_ordinary_failure_without_its_text(self):
        pin = self.chosen()
        for n, end in enumerate((ended(is_error=True, result=SECRET), ended(subtype="error_max_turns", result=SECRET),
                                 ended(subtype="error_during_execution", is_error=True)), 1):
            pin = mp.resolve(self.cfg, "cut-plan", self.exe)
            with self.stub(said(SONNET), end):
                r = common.claude_cli([self.exe, "-p"], "x", 1, pin=pin)
            self.assertEqual((r.returncode, r.stdout), (1, ""))
            self.assertNotIn(SECRET, r.stderr)
            self.assertEqual((len(self.launched), len(self.rows())), (n, n))
            self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["cost_usd"], self.rows()[-1]["policy_hold"]),
                             ("reported_error", 0.5, None))
            if n < 3:  # is_error and subtype disagree: the marker stays until the owner retries
                self.held("in_progress", lambda: mp.check(pin, self.exe))
                mp.save(self.cfg, "cut-plan", SONNET, pin.selection_revision, retry=True)
        mp.check(pin, self.exe)  # a consistent error result cleared it

    def test_exit_0_without_one_whole_successful_result_holds(self):
        def without(key):
            return {k: v for k, v in ended().items() if k != key}
        ends = ([without("subtype")], [without("is_error")], [without("result")], [ended(subtype="done")],
                [ended(is_error="false")], [ended(is_error=None)], [ended(result=None)], [ended(), ended()],
                [ended(), {"type": "system"}])
        tasks = [t.key for t in mp.TASKS.values() if t.eligible]
        mp.initialize(self.cfg)
        for n, events in enumerate(ends):
            task, revision = tasks[n % len(tasks)], 0
            if n >= len(tasks):
                revision = {t["key"]: t for t in mp.snapshot(self.cfg)["tasks"]}[task]["revision"]
            self.cfg["inbox_lane"] = "talking_head" if task == "pending-edit-direction" else "cuts"
            mp.save(self.cfg, task, OPUS if revision else SONNET, revision)
            pin = mp.resolve(self.cfg, task, self.exe)
            with self.stub(said(pin.model), *events):
                self.held("receipt_unverified", lambda: self.call(pin))
            self.assertEqual((len(self.launched), len(self.rows())), (n + 1, n + 1))
            self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["cost_usd"]), ("invalid_reply", 0.5))

    def test_an_invalid_pin_names_no_text_of_its_own(self):
        class Odd:
            task = SECRET
        forged = mp.Pin(SECRET, SECRET, "p", SONNET, 0, None, "override", False)
        known = mp.Pin("cut-plan", "cut-plan", "p", SONNET, 0, None, "override", False)
        for bad, task in ((forged, "?"), (Odd(), "?"), (object(), "?"), (known, "cut-plan")):
            for call in (lambda: mp.check(bad, self.exe), lambda: common.claude_cli([self.exe, "-p"], "x", 1, pin=bad)):
                got = self.held("invalid_pin", call)
                self.assertEqual(got.task, task)
                self.assertNotIn(SECRET, str(got))

    def test_the_report_reads_old_and_new_rows(self):
        pin = self.chosen()
        with self.stub(said(SONNET), ended()):
            self.call(pin)
        old = {"at": "2026-12-01T10:00:00", "step": "sync"}
        with open(self.log, "a") as f:
            f.write(json.dumps(old) + "\n")
        self.assertEqual(learning_metrics.report([self.log])["attempts"], 2)
        self.assertEqual(learning_metrics.report([self.log], pipeline="p")["attempts"], 1)
        day = self.rows()[0]["at"][:10]
        [group] = learning_metrics.usage_groups(self.log, day, day, pipeline="p")["today"]
        self.assertEqual(group["task"], "Cut plan")
        self.assertEqual(learning_metrics.usage_groups(self.log, day, day, pipeline="q")["today"], [])


class Marker(Temp):
    """The in-flight marker: one launch at a time per task, model and selection revision, kept until its outcome is
    known."""

    def marks(self):
        with sqlite3.connect(mp.store_path(self.cfg)) as con:
            got = con.execute("select task, revision, token from inflight").fetchall()
        con.close()
        return got

    def call(self, pin, **kw):
        return publish.run_claude(SECRET, pin=pin, **kw)

    def test_a_second_claim_while_the_first_runs_launches_nothing(self):
        pin = self.chosen()
        other = mp.resolve(self.cfg, "cut-plan", self.exe)  # passed preflight before the first claim

        def run(cmd, **kw):
            self.launched.append(cmd)
            [mark] = self.marks()  # committed before the launch
            self.held("in_progress", lambda: self.call(other))
            self.assertEqual(self.marks(), [mark])
            return subprocess.CompletedProcess(cmd, 0, stdout="\n".join(map(json.dumps, [said(SONNET), ended()])),
                                               stderr="")
        with mock.patch.object(subprocess, "run", run):
            self.assertEqual(self.call(pin), "answer")
        self.assertEqual((len(self.launched), len(self.rows()), self.marks()), (1, 1, []))
        with self.stub(said(SONNET), ended()):  # a later look of the same operation, e.g. refine or a repair
            self.assertEqual(self.call(pin), "answer")
        self.assertEqual(self.marks(), [])

    def test_a_choice_changed_before_the_claim_is_refused(self):
        pin = self.chosen()
        mp.save(self.cfg, "cut-plan", OPUS, pin.selection_revision)
        with self.stub():
            self.held("selection_changed", lambda: self.call(pin))
        self.assertEqual((self.launched, self.rows(), self.marks()), ([], [], []))

    def test_an_old_call_settling_late_leaves_the_retried_one_alone(self):
        pin = self.chosen()
        old = mp.claim(pin, 300)
        mp.save(self.cfg, "cut-plan", SONNET, pin.selection_revision, retry=True)
        new_pin = mp.resolve(self.cfg, "cut-plan", self.exe)
        new = mp.claim(new_pin, 300)
        mp.settle(new_pin, old)  # not its token
        self.assertEqual(len(self.marks()), 2)
        mp.settle(pin, old, hold="receipt_mismatch")
        self.assertEqual(self.marks(), [("cut-plan", new_pin.selection_revision, new)])
        self.held("receipt_mismatch", lambda: mp.check(pin, self.exe))
        self.held("in_progress", lambda: mp.check(new_pin, self.exe))
        self.assertIsNone(mp.claim(mp.resolve({**self.cfg, "dashboard": {}}, "cut-plan", self.exe), 300))
        self.assertIsNone(mp.claim(mp.resolve(self.cfg, "live-scan", self.exe), 300))  # no model: nothing to mark

    def test_a_wrong_token_saves_no_hold_and_leaves_the_running_call(self):
        pin = self.chosen()
        token = mp.claim(pin, 300)
        for bad in ("not-the-token", None):
            self.assertIs(mp.settle(pin, bad, hold="receipt_mismatch"), False)
        self.assertEqual(self.marks(), [("cut-plan", pin.selection_revision, token)])
        self.held("in_progress", lambda: mp.check(pin, self.exe))  # no hold: a hold would be reported instead
        self.assertIs(mp.settle(pin, token, hold="receipt_mismatch"), True)
        self.assertEqual(self.marks(), [])
        self.held("receipt_mismatch", lambda: mp.check(pin, self.exe))

    def test_a_cleared_token_cannot_hold_a_later_call_of_the_same_revision(self):
        pin = self.chosen()
        stale = mp.claim(pin, 300)
        self.assertIs(mp.settle(pin, stale), True)
        later = mp.claim(pin, 300)
        self.assertIs(mp.settle(pin, stale, hold="access_denied"), False)
        self.assertEqual(self.marks(), [("cut-plan", pin.selection_revision, later)])
        self.assertIs(mp.settle(pin, later), True)
        mp.check(pin, self.exe)  # neither a hold nor a marker is left

    def test_a_failed_exit_clears_only_with_one_whole_final_error_result(self):
        def lines(*events, tail=""):
            return "\n".join(map(json.dumps, events)) + tail
        error = ended(subtype="error_during_execution", is_error=True)
        for n, out in enumerate(("", "crashed", lines(said(SONNET)), lines(said(SONNET), error, tail='\n{"torn'),
                                 lines(error, error), lines(error, {"type": "system"}), lines(ended()),
                                 lines(ended(is_error=True)), lines(ended(subtype=None, is_error=True)))):
            with self.subTest(n):
                self.cfg["data"] = self.dir / f"c{n}"
                pin = self.chosen()
                with self.stub(out=out, code=1):
                    self.assertEqual(common.claude_cli([self.exe, "-p"], "x", 1, pin=pin).returncode, 1)
                self.assertEqual(len(self.marks()), 1)
        self.cfg["data"] = self.dir / "whole"
        pin = self.chosen()
        with self.stub(said(SONNET), error, code=1):
            common.claude_cli([self.exe, "-p"], "x", 1, pin=pin)
        self.assertEqual(self.marks(), [])

    def test_a_malformed_timeout_event_keeps_the_timeout_and_a_known_problem_still_holds(self):
        def timed_out(*events):
            return {"raises": subprocess.TimeoutExpired("claude", 1, output="\n".join(map(json.dumps, events)))}
        pin = self.chosen()
        with self.stub(**timed_out(said(["x"]), said({"id": "y"}), said(SONNET))):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.call(pin)
        self.assertEqual((len(self.launched), [r["outcome"] for r in self.rows()], len(self.marks())),
                         (1, ["timeout"], 1))
        pin = self.chosen("live-scan")
        with self.stub(**timed_out(said(["x"]), said(HAIKU))):
            self.held("receipt_mismatch", lambda: self.call(pin))

    def test_a_claim_takes_only_a_finite_bounded_timeout(self):
        pin = self.chosen()
        for bad in (0, -1, True, float("inf"), float("nan"), "300", None, mp.MAX_TIMEOUT_S + 1):
            with self.assertRaises(ValueError):
                mp.claim(pin, bad)
        self.assertEqual(self.marks(), [])
        self.assertIsNotNone(mp.claim(pin, mp.MAX_TIMEOUT_S))

    def test_a_malformed_marker_fails_closed_and_is_not_removed(self):
        for n, (column, value) in enumerate((
                ("task", "nope"), ("model", "x"), ("revision", 1.5), ("revision", 99), ("token", "short"),
                ("token", b"0" * 32), ("started", "abc"), ("started", float("inf")), ("started", -1.0),
                ("timeout", "abc"), ("timeout", float("inf")), ("timeout", 0))):
            with self.subTest(column=column, value=value):
                self.cfg["data"] = self.dir / f"m{n}"
                pin = self.chosen()
                mp.claim(pin, 300)
                with sqlite3.connect(mp.store_path(self.cfg)) as con:
                    con.execute(f"update inflight set {column} = ?", (value,))
                con.close()
                self.held("store_invalid", lambda: mp.check(pin, self.exe))
                self.held("store_invalid", lambda: mp.claim(pin, 300))
                got = mp.snapshot(self.cfg)
                self.assertEqual(got["problem"], "store_invalid")
                self.assertEqual({t.get("marker") for t in got["tasks"]}, {None})
                self.assertEqual(len(self.marks()), 1)

    def test_an_unknown_outcome_keeps_the_marker_and_age_only_relabels_it(self):
        for task, run in (("cut-plan", {"raises": KeyboardInterrupt()}),
                          ("footage-look", {"raises": subprocess.TimeoutExpired("claude", 300)}),
                          ("live-scan", {"code": -15, "out": ""}),
                          ("live-sets", {"raises": OSError("pipe")})):
            pin = self.chosen(task)
            with self.stub(**run):
                with self.assertRaises((KeyboardInterrupt, subprocess.TimeoutExpired, OSError, RuntimeError)):
                    self.call(pin)
            self.held("in_progress", lambda: mp.resolve(self.cfg, task, self.exe))
            with mock.patch.object(mp.time, "time", return_value=mp.time.time() + 3600):
                self.held("uncertain", lambda: mp.resolve(self.cfg, task, self.exe))
                row = {t["key"]: t for t in mp.snapshot(self.cfg)["tasks"]}[task]
        self.assertEqual((row["marker"]["reason"], row["marker"]["message"], row["hold"]),
                         ("uncertain", mp.REASONS["uncertain"], None))
        self.assertGreaterEqual(row["marker"]["age_s"], 3599)
        self.assertNotIn(SECRET, json.dumps(row))
        mp.save(self.cfg, "live-sets", SONNET, row["revision"], retry=True)
        self.assertEqual(mp.resolve(self.cfg, "live-sets", self.exe).model, SONNET)

    def test_a_cli_that_never_started_clears_its_marker(self):
        pin = self.chosen()
        with self.stub(raises=FileNotFoundError(2, "missing", self.exe)):
            with self.assertRaises(FileNotFoundError):
                self.call(pin)
        self.assertEqual(self.marks(), [])

    def test_a_model_problem_outranks_a_timeout_or_a_failed_exit(self):
        def lines(*events):
            return "\n".join(map(json.dumps, events)) + '\n{"torn'
        for task, reason, run in (
                ("cut-plan", "receipt_mismatch",
                 {"raises": subprocess.TimeoutExpired("claude", 1, output=lines(said(HAIKU)).encode())}),
                ("live-scan", "model_unavailable", {"raises": subprocess.TimeoutExpired(
                    "claude", 1, output=lines(said("<synthetic>", error="model_not_found")))}),
                ("live-sets", "receipt_unverified", {"code": 1, "out": lines({"type": "assistant", "message": {}})})):
            pin = self.chosen(task)
            with self.stub(**run):
                self.assertTrue(self.held(reason, lambda: self.call(pin)).recorded)
            self.held(reason, lambda: mp.resolve(self.cfg, task, self.exe))
        self.assertEqual(self.marks(), [])

    def test_a_marker_that_cannot_be_removed_keeps_the_answer(self):
        pin = self.chosen()
        with self.stub(said(SONNET), ended()), mock.patch.object(mp, "settle", side_effect=mp.StoreError(
                "store_unavailable")), mock.patch("sys.stderr") as err:
            self.assertEqual(self.call(pin), "answer")
        self.assertIn("marker couldn't be removed", "".join(c.args[0] for c in err.write.call_args_list))
        self.held("in_progress", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))

    def old_store(self):
        """The store as the schema before the markers made it, with a choice, its audit and a hold."""
        path = mp.store_path(self.cfg)
        path.parent.mkdir(parents=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        with sqlite3.connect(path) as con:
            for statement in mp.STATEMENTS[:-1]:
                con.execute(statement)
            con.execute("insert into meta values (1, 1, 'p', 1)")
            con.execute("insert into selection values ('cut-plan', ?, 1, 'set')", (OPUS,))
            con.execute("insert into hold values ('cut-plan', ?, 1, 'access_denied', 'then')", (OPUS,))
        con.close()
        os.chmod(path, 0o600)
        return path

    def dump(self, path):
        with sqlite3.connect(path) as con:
            got = (con.execute("select schema from meta").fetchone()[0],
                   bool(con.execute("select 1 from sqlite_master where name = 'inflight'").fetchone()),
                   con.execute("select * from audit").fetchall(), con.execute("select * from hold").fetchall())
        con.close()
        return got

    def test_the_previous_schema_is_read_as_is_and_migrated_only_by_a_committed_write(self):
        path = self.old_store()
        before = self.dump(path)
        self.held("access_denied", lambda: mp.resolve(self.cfg, "cut-plan", self.exe))
        self.assertEqual(mp.snapshot(self.cfg)["problem"], None)
        mp.initialize(self.cfg)
        with self.assertRaises(mp.StaleRevision):
            mp.save(self.cfg, "cut-plan", SONNET, 0)
        self.assertEqual(self.dump(path), before)
        mp.save(self.cfg, "cut-plan", SONNET, 1)
        schema, table, audit, hold = self.dump(path)
        self.assertEqual((schema, table, audit[:len(before[2])], hold), (2, True, before[2], before[3]))
        self.assertEqual(self.marks(), [])

    def test_a_claim_migrates_an_old_store(self):
        path = self.old_store()
        pin = mp.resolve(self.cfg, "live-scan", self.exe)
        self.assertIsNone(mp.claim(pin, 1))  # nothing chosen
        self.assertEqual(self.dump(path)[0], 1)
        pin = mp.resolve(self.cfg, mp.PLANNER, self.exe, baseline=SONNET)
        self.assertIsNotNone(mp.claim(pin, 1))
        self.assertEqual(self.dump(path)[:2], (2, True))

    def test_a_newer_or_altered_schema_launches_nothing(self):
        for change in ("update meta set schema = 3", "create table extra (x)", "drop table inflight"):
            self.cfg["data"] = self.dir / change.split()[0]
            pin = self.chosen()
            with sqlite3.connect(mp.store_path(self.cfg)) as con:
                con.execute(change)
            con.close()
            with self.stub():
                self.held("store_invalid", lambda: self.call(pin))
                self.held("store_invalid", lambda: mp.claim(pin, 1))
        self.assertEqual(self.launched, [])


class Activity(Temp):
    def rows(self):
        return {t["key"]: t for t in mp.snapshot(self.cfg)["tasks"]}

    def test_the_inbox_lane_flips_which_tasks_run(self):
        mp.initialize(self.cfg)
        cut = mp.save(self.cfg, "cut-plan", OPUS, 0)
        with self.assertRaises(ValueError):
            mp.save(self.cfg, "pending-edit-direction", OPUS, 0)
        self.assertEqual([self.rows()[k]["active"] for k in ("cut-plan", "footage-look", "pending-edit-direction")],
                         [True, True, False])
        self.assertIsNone(mp.choose(self.cfg, "pending-edit-direction", self.exe))
        self.assertEqual(mp.choose(self.cfg, "cut-plan", self.exe).model, OPUS)
        self.cfg["inbox_lane"] = "talking_head"
        rows = self.rows()
        self.assertEqual([rows[k]["active"] for k in ("cut-plan", "footage-look", "pending-edit-direction")],
                         [False, False, True])
        self.assertEqual((rows["cut-plan"]["selected"], rows["cut-plan"]["revision"]), (OPUS, cut))
        # a stale choice on an inactive task neither applies nor holds, even with a broken CLI or a saved hold
        self.assertIsNone(mp.choose(self.cfg, "cut-plan", self.cli("2.2.0")))
        self.assertIsNone(mp.resolve(self.cfg, "cut-plan", self.exe).model)
        for retry in (False, True):
            with self.assertRaises(ValueError):
                mp.save(self.cfg, "cut-plan", OPUS, cut, retry=retry)
        self.assertFalse(rows["edit-direction"]["eligible"])

    def test_unconfigured_work_is_inactive_and_off_chooses_nothing(self):
        bare = {"name": "p", "data": self.dir / "none", "dashboard": {"model_settings_enabled": True}}
        for task in ("broll-tag-refine", "live-scan", "live-sets", "live-find", mp.PLANNER):
            self.assertIsNotNone(mp.inactive(bare, task))
            self.assertIsNone(mp.choose(bare, task, self.exe))
            self.assertIsNone(mp.inactive(self.cfg, task))
        self.assertIsNone(mp.choose({**self.cfg, "dashboard": {}}, "live-scan", self.exe))


class Advice(Temp):
    """Display labels: every listed task has them, and they change nothing that is saved or run."""

    def test_every_listed_task_is_labelled_and_a_new_one_fails(self):
        self.assertEqual(set(mp._ADVICE), set(mp.TASKS), "a new task needs a complexity and guidance")
        for key, task in mp.TASKS.items():
            a = mp.advice(key)
            self.assertIn(a["complexity"], ("Low", "Medium", "High"), key)
            self.assertTrue(a["note"], key)
            if task.eligible:
                self.assertEqual((a["control"], a["recommended"]), (False, SONNET), key)
            else:
                self.assertIsNone(a["recommended"], key)
        self.assertEqual(mp.advice(mp.PLANNER)["complexity"], "Low")
        self.assertIn("Haiku 4.5 have verified planner reads", mp.advice(mp.PLANNER)["note"])
        self.assertIn("observed on this task", mp.access(mp.PLANNER, HAIKU))
        self.assertIn("not yet observed on this task", mp.access("cut-plan", HAIKU))
        self.assertTrue(mp.advice("strict-release-write")["control"])
        self.assertFalse(mp.advice("live-look")["control"])
        with mock.patch.dict(mp.TASKS, {"new-task": mp.TASKS["cut-plan"]}), self.assertRaises(KeyError):
            mp.advice("new-task")

    def test_saved_choices_load_and_resolve_the_same_whatever_the_labels_say(self):
        eligible = [k for k, t in mp.TASKS.items() if t.eligible]
        self.assertEqual(eligible, [mp.PLANNER, "pending-edit-direction", "footage-look", "cut-plan",
                                    "broll-tag-refine", "live-scan", "live-sets", "live-find"])
        mp.initialize(self.cfg)
        six = [k for k in eligible if not mp.inactive(self.cfg, k)][:6]
        six += [k for k in eligible if k not in six][:6 - len(six)]
        for key in six:
            mp.save(self.cfg, key, SONNET, 0)

        def read():
            rows = {t["key"]: (t.get("selected"), t.get("baseline"), t.get("revision"), t.get("hold"), t.get("marker"))
                    for t in mp.snapshot(self.cfg)["tasks"]}
            pins = [mp.resolve(self.cfg, k, self.exe) for k in eligible]
            return (mp.snapshot(self.cfg)["store_revision"], rows,
                    [(p.task, p.label, p.model, p.selection_revision, p.source, p.active) for p in pins])
        before, stored = read(), mp.store_path(self.cfg).read_bytes()
        self.assertEqual(before[0], 6)
        other = {k: ("High", "claude-opus-5-6", "different") for k in mp.TASKS}
        with mock.patch.dict(mp._ADVICE, other):
            self.assertEqual(read(), before)
        self.assertEqual(mp.store_path(self.cfg).read_bytes(), stored)


class Inventory(unittest.TestCase):
    """Every place the engine can reach a model, by the syntax tree. A new one fails until it is listed here with its
    tasks. CLAUDE and common_claude are the executable itself; strict_call and ask are the other ways to launch."""
    NAMES = {"claude_cli", "run_claude", "run_json", "CLAUDE", "common_claude", "strict_call"}
    FLOW = {"direct", "plan_draft", "clean_take", "plan_cuts"}
    REFS = {  # (file, function): {name: (references, task keys)}
        ("autoedit", "direct"): {"CLAUDE": 1, "claude_cli": 2, "tasks": "edit-direction pending-edit-direction"},
        ("brief", "lookup"): {"CLAUDE": 1, "claude_cli": 1, "tasks": "brief-match"},
        ("broll", "apply_corrections"): {"run_claude": 1, "tasks": "broll-corrections"},
        ("broll", "refine"): {"run_claude": 1, "tasks": "broll-tag-refine"},
        ("broll", "tag"): {"CLAUDE": 1, "run_claude": 1, "tasks": "broll-tag-refine"},
        ("common", "claude_cli"): {"run_json": 1, "tasks": ""},
        ("cuts", "plan_cuts"): {"CLAUDE": 2, "run_claude": 1, "tasks": "cut-plan footage-look"},
        ("cuts", "talking_head_look"): {"run_claude": 1, "tasks": "footage-look"},
        ("live", "ask"): {"run_claude": 3, "tasks": ""},
        ("live", "stage_pin"): {"CLAUDE": 1, "tasks": "live-scan live-sets live-find"},
        ("live", "step_scan"): {"ask": 1, "tasks": "live-scan"},
        ("live", "step_sets"): {"ask": 1, "tasks": "live-sets"},
        ("live", "step_find"): {"ask": 1, "tasks": "live-find"},
        ("live", "look"): {"ask": 1, "tasks": "live-look"},
        ("live", "rework"): {"ask": 1, "tasks": "live-rework"},
        ("live", "count_reps"): {"ask": 1, "tasks": "live-rep-count"},
        ("live", "ending"): {"ask": 1, "tasks": "live-ending"},
        ("live", "verify_lift"): {"ask": 1, "tasks": "live-verify-lift"},
        ("locker_room", "_sample"): {"run_claude": 1, "tasks": "locker-room-safety"},
        ("model_controls", "executable"): {"CLAUDE": 1, "tasks": ""},
        ("metricool_auto", "command"): {"common_claude": 1, "tasks": "strict-release-read strict-release-check "
                                        "strict-release-write strict-release-readback"},
        ("model_policy", "run"): {"run_json": 1, "tasks": ""},
        ("publish", "link_in_notion"): {"run_claude": 1, "tasks": "legacy-notion-link"},
        ("publish", "metricool_draft"): {"run_claude": 1, "tasks": "legacy-metricool-draft"},
        ("publish", "propose_captions"): {"run_claude": 1, "tasks": "captions-legacy"},
        ("publish", "run_claude"): {"CLAUDE": 1, "claude_cli": 2, "tasks": ""},
        ("publish", "swap_media"): {"run_claude": 1, "tasks": "legacy-media-swap"},
        ("release", "compare_topics"): {"run_claude": 1, "tasks": "compare-topics"},
        ("release", "read_planner"): {"run_claude": 1, "tasks": "legacy-planner-read"},
        ("release", "set_schedule"): {"run_claude": 1, "tasks": "legacy-set-schedule legacy-planner-update"},
        ("routine_planner", "_verified"): {"common_claude": 1, "strict_call": 1, "tasks": "verified-planner-read"},
        ("script", "ask_once"): {"ask": 1, "tasks": "script-bank notes-conflict"},
        ("script", "bank_requested"): {"run_claude": 1, "tasks": "script-bank"},
        ("script", "card_instruction"): {"run_claude": 1, "tasks": "notes-conflict"},
        ("script", "check_scripts"): {"run_claude": 2, "tasks": "card-review-read card-reconcile"},
        ("script", "clean_front"): {"run_claude": 1, "tasks": "still-check"},
        ("script", "confirm_still"): {"run_claude": 1, "tasks": "opener-cleanup"},
        ("script", "new_scripts"): {"CLAUDE": 1, "tasks": "pending-edit-direction"},
        ("script", "payoff_verified"): {"run_claude": 1, "tasks": "video-payoff-check"},
        ("script", "post_script"): {"run_claude": 2, "tasks": "script-post"},
        ("script", "revise_call"): {"run_claude": 2, "tasks": "script-edit-plan"},
        ("supervised", "command"): {"common_claude": 1, "tasks": "strict-release-read verified-planner-read"},
        ("supervised", "common_claude"): {"CLAUDE": 1, "tasks": ""},
        ("supervised", "strict_read"): {"strict_call": 1, "tasks": "strict-release-read"},
        ("sync", "flush"): {"run_claude": 1, "tasks": "log-write-fallback"},
        ("sync", "inbox"): {"run_claude": 2, "tasks": "notion-read-fallback log-answer"},
        ("voiceover", "revision_requests"): {"run_claude": 1, "tasks": "voiceover-revision"},
    }
    CALLERS = {  # (file, function, called): whether it hands a pin on
        ("autoedit", "plan_draft", "direct"): True, ("autoedit", "make_draft", "plan_draft"): False,
        ("cuts", "plan_cuts", "plan_draft"): False, ("cuts", "<module>", "plan_cuts"): False,
        ("script", "clean_take", "plan_draft"): True, ("script", "new_scripts", "clean_take"): True,
        ("script", "new_scripts", "plan_cuts"): False, ("script", "new_version_for", "plan_draft"): False,
        ("script", "main", "plan_draft"): False,
    }

    def trees(self):
        for path in sorted((Path(__file__).resolve().parent.parent / "engine").rglob("*.py")):
            yield path.stem, ast.parse(path.read_text())

    @staticmethod
    def walk(tree):
        """(enclosing top-level function, node) of every node; a lambda or nested function counts as its function's."""
        def go(node, fn):
            if fn == "<module>" and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = node.name
            yield fn, node
            for child in ast.iter_child_nodes(node):
                yield from go(child, fn)
        return go(tree, "<module>")

    def test_every_model_reference_is_listed(self):
        found, calls = {}, {}
        for stem, tree in self.trees():
            modules = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
                       if a.name == "live"}
            for fn, n in self.walk(tree):
                if isinstance(n, ast.ImportFrom):
                    for a in n.names:  # a rename or a direct import of ask would slip past the names below
                        if a.name in self.NAMES | self.FLOW:
                            self.assertIsNone(a.asname, (stem, a.name))
                        self.assertFalse(n.module == "live" and a.name == "ask", stem)
                name = None
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                    name = n.id if n.id in self.NAMES or (stem == "live" and n.id == "ask") else None
                elif isinstance(n, ast.Attribute):
                    owner = n.value.id if isinstance(n.value, ast.Name) else None
                    name = n.attr if n.attr in self.NAMES or (n.attr == "ask" and owner in modules) else None
                elif isinstance(n, ast.Constant) and n.value in self.NAMES:  # getattr by name
                    self.fail(f"{stem}.{fn} names {n.value} as a string")
                if name:
                    at = found.setdefault((stem, fn), {})
                    at[name] = at.get(name, 0) + 1
                if isinstance(n, ast.Call):
                    f = n.func
                    called = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                    if called in self.FLOW:
                        pinned = any(k.arg == "pin" for k in n.keywords)
                        calls[(stem, fn, called)] = calls.get((stem, fn, called), False) or pinned
        self.assertEqual(found, {k: {n: c for n, c in v.items() if n != "tasks"} for k, v in self.REFS.items()})
        self.assertEqual(calls, self.CALLERS)

    def test_every_listed_task_is_in_the_catalog_and_every_eligible_one_has_a_caller(self):
        used = {t for v in self.REFS.values() for t in v["tasks"].split()}
        self.assertEqual(used, set(mp.TASKS))

    def test_only_the_listed_python_builds_a_cli_command_and_no_script_launches_it(self):
        root = Path(__file__).resolve().parent.parent
        def role_names(stem, tree):
            """The two places "claude" names a role or a model family, not a command: only these very nodes."""
            for fn, n in self.walk(tree):
                if (stem, fn) == ("owner_approvals", "<module>") and isinstance(n, ast.Assign) \
                        and [getattr(t, "id", None) for t in n.targets] == ["SESSION_VARIABLE"]:
                    yield from n.value.keys
                if (stem, fn) == ("engineering_approvals", "queue_deploy") and isinstance(n, ast.Call) \
                        and isinstance(n.func, ast.Attribute) and n.func.attr == "startswith":
                    yield from n.args
        exe = set()
        for stem, tree in self.trees():
            roles = set(map(id, role_names(stem, tree)))
            exe |= {(stem, fn) for fn, n in self.walk(tree) if id(n) not in roles and isinstance(n, ast.Constant)
                    and isinstance(n.value, str) and re.search(r"(^|/)claude$", n.value)}
        self.assertEqual(exe, {("autoedit", "<module>"), ("autoedit", "direct"), ("brief", "<module>"),
                               ("publish", "<module>"), ("model_policy", "cli_version")})
        files = [p for pattern in ("*.sh", "engine/**/*.sh", "render/src/**/*.[jt]s*", "render/*.[jt]s*",
                                   "render/*.mjs") for p in root.glob(pattern)]
        self.assertTrue(files)
        launched = [(p.name, line) for p in files for line in p.read_text(errors="replace").splitlines()
                    if not line.lstrip().startswith(("#", "//"))
                    and re.search(r"""\bclaude["']?\s+(-p\b|--print\b)|(spawn|exec)\w*\(\s*["']claude\b""", line)]
        self.assertEqual(launched, [])


WORDS = [{"w": w, "start": i * 0.5, "end": i * 0.5 + 0.4}
         for i, w in enumerate("I slow every rep down and my shoulders feel much better now.".split())]
ANSWER = json.dumps({"title": "Slow reps", "fixes": [], "flags": [], "tags": {}})
CARD = "https://www.notion.so/card-1"


class PendingDraft(Temp):
    """The one path that pins edit direction: a new talking-head take → a Pending script."""

    def setUp(self):
        super().setUp()
        self.cfg.update(inbox_lane="talking_head", dir=self.dir, metricool={}, notion={"calendar": "c"})
        self.cfg["data"].mkdir()
        self.con = autoedit.db(self.cfg)
        script.table(self.con)
        self.posted = []
        for target, name, new in (
                (autoedit, "CLAUDE", self.exe), (autoedit, "get_brief", mock.Mock(return_value={"matched": False})),
                (script, "preflight", mock.Mock(return_value=[])), (script, "to_markdown", mock.Mock(return_value="md")),
                (script, "settle_ending", mock.Mock()), (script, "brief_record", mock.Mock(return_value={})),
                (script, "emit", mock.Mock()), (script, "blocked", mock.Mock()),
                (script, "run_claude", mock.Mock(side_effect=self.notion))):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def notion(self, prompt, **kw):
        self.assertNotIn("pin", kw)
        self.posted.append(prompt)
        return CARD

    def take(self, sid, words=WORDS):
        man = {"filename": f"{sid}.mov", "duration_s": 8.0, "transcript": {"words": words}}
        path = self.dir / f"{sid}.json"
        path.write_text(json.dumps(man))
        self.con.execute("insert into sources (id, path, manifest) values (?, ?, ?)", (sid, str(path), str(path)))
        self.con.commit()

    def pass_(self):
        with mock.patch("builtins.print") as said:
            script.new_scripts(self.cfg, self.con, None)
        return "\n".join(str(c.args[0]) for c in said.call_args_list if c.args)

    def drafts(self):
        return dict(self.con.execute("select source_id, status from drafts").fetchall())

    def answers(self, model):
        return self.stub(said(model), ended(result=ANSWER))

    def test_a_held_choice_leaves_takes_unscripted_until_it_is_fixed(self):
        mp.initialize(self.cfg)
        mp.save(self.cfg, "pending-edit-direction", OPUS, 0)
        self.take("a")
        self.take("short", WORDS[:3])
        with mock.patch.object(autoedit, "CLAUDE", self.cli("2.2.0")), self.answers(OPUS):
            out = self.pass_()
        self.assertIn("model hold for pending-edit-direction", out)
        self.assertNotIn("FAILED", out)
        self.assertEqual((self.launched, self.posted, self.drafts()), ([], [], {"short": "skipped"}))
        autoedit.get_brief.assert_not_called()
        with self.answers(OPUS):
            self.pass_()
        self.assertEqual(self.launched[0][self.launched[0].index("--model") + 1], OPUS)
        self.assertEqual(self.drafts(), {"short": "skipped", "a#c1": "script"})

    def test_a_mismatch_is_one_call_until_the_revision_changes(self):
        mp.initialize(self.cfg)
        first = mp.save(self.cfg, "pending-edit-direction", OPUS, 0)
        self.take("a")
        self.take("b")
        with self.answers(SONNET):
            self.pass_()
            self.pass_()
        self.assertEqual((len(self.launched), self.posted, self.drafts()), (1, [], {}))
        self.assertEqual(self.con.execute("select count(*) from scripts").fetchone()[0], 0)
        script.blocked.assert_not_called()
        mp.save(self.cfg, "pending-edit-direction", OPUS, first, retry=True)
        with self.answers(OPUS):
            self.pass_()
        self.assertEqual(self.drafts(), {"a#c1": "script", "b#c1": "script"})

    def test_ordinary_failures_keep_the_rules_fallback_pinned_or_not(self):
        fallbacks = []
        for dashboard in ({}, {"model_settings_enabled": True}):
            self.cfg["dashboard"] = dashboard
            if dashboard:
                mp.initialize(self.cfg)
                mp.save(self.cfg, "pending-edit-direction", OPUS, 0)
            with self.stub(out="", code=1, err="no sign-in"):
                pin = mp.choose(self.cfg, "pending-edit-direction", self.exe)
                fallbacks.append(autoedit.direct(self.cfg, WORDS, None, **({} if pin is None else {"pin": pin})))
        self.assertEqual(fallbacks[0][1], "rules")
        self.assertEqual(fallbacks[0][0]["title"], fallbacks[1][0]["title"])
        self.assertEqual([("--model" in c) for c in self.launched], [False, True])

    def test_another_error_still_writes_a_failed_row(self):
        mp.initialize(self.cfg)
        self.take("a")
        autoedit.get_brief.side_effect = RuntimeError("boom")
        self.pass_()
        self.assertEqual(self.drafts(), {"a": "failed"})

    def test_the_pending_version_is_rendered_from_the_stored_plan_without_the_director(self):
        mp.initialize(self.cfg)
        mp.save(self.cfg, "pending-edit-direction", OPUS, 0)
        self.take("a")
        with self.answers(OPUS), mock.patch.object(script, "render_plan") as render:
            self.pass_()
        render.assert_not_called()
        self.con.execute("create table publish (source_id text primary key, status text, meta text)")
        self.assertIn('"Pre-edit review" = "Pending"', self.posted[0])
        self.assertEqual(self.con.execute("select status from scripts").fetchone()[0], "pending")
        replies = [json.dumps({"review": "Approved", "version": "v1 · a", "notes": ""}), json.dumps({"changed": False})]
        render = mock.Mock(return_value={"title": "Slow reps", "output": str(self.dir / "o.mp4")})
        with mock.patch.object(script, "run_claude", mock.Mock(side_effect=replies)), \
                mock.patch.object(script, "render_plan", render), mock.patch.object(autoedit, "direct") as director, \
                mock.patch.object(script, "pending_sig", return_value=None), \
                mock.patch.object(script, "card_instruction", return_value={"text": ""}), \
                mock.patch.object(script, "record_acted"), mock.patch.object(script, "trouble_cleared"), \
                mock.patch("brief.post_brief", return_value=None), \
                mock.patch.object(notion_api, "brief_fingerprint", return_value=None), mock.patch("builtins.print"):
            script.check_scripts(self.cfg, self.con, None, None)
        director.assert_not_called()
        self.assertEqual(render.call_args.args[3]["title"], "Slow reps")


class Cuts(Temp):
    def setUp(self):
        super().setUp()
        self.cfg["data"].mkdir()
        mp.initialize(self.cfg)
        mp.save(self.cfg, "footage-look", OPUS, 0)
        self.man = {"transcript": {"words": WORDS}}
        p = mock.patch.object(publish, "CLAUDE", self.cli("2.2.0"))  # an explicit choice is held
        p.start()
        self.addCleanup(p.stop)

    def test_held_choices_stop_before_any_call_or_file_and_a_cached_look_needs_none(self):
        with mock.patch.object(cuts, "plan_draft", return_value=None) as base:
            self.held("cli_unsupported", lambda: cuts.plan_cuts(self.cfg, "a", self.man))
            base.assert_not_called()
            look = self.cfg["data"] / "drafts" / "a" / "look.json"
            look.parent.mkdir(parents=True)
            look.write_text("{}")
            cuts.plan_cuts(self.cfg, "a", self.man)
            base.assert_called_once_with(self.cfg, "a", self.man)
            cuts.plan_cuts(self.cfg, "b", {"transcript": {"words": []}})  # no speech: no call, so no hold
            self.cfg["inbox_lane"] = "talking_head"
            cuts.plan_cuts(self.cfg, "c", self.man)  # inactive: the saved choice is ignored
        self.assertEqual(self.launched, [])

    def test_the_command_line_exits_75_on_a_hold(self):
        con = autoedit.db(self.cfg)
        path = self.dir / "m.json"
        path.write_text(json.dumps(self.man))
        con.execute("insert into sources (id, manifest) values ('a', ?)", (str(path),))
        con.commit()
        con.close()
        with mock.patch.object(common, "pipeline", return_value=self.cfg), mock.patch("sys.argv", ["cuts", "p", "a"]), \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit) as got:
            runpy.run_path(cuts.__file__, run_name="__main__")
        self.assertEqual(got.exception.code, 75)


class Broll(Temp):
    def setUp(self):
        super().setUp()
        self.cfg["data"].mkdir()
        mp.initialize(self.cfg)

    def test_a_hold_is_no_try_and_other_clips_go_on(self):
        clips = [{"name": "a.mov", "size": 1}, {"name": "b.mov", "size": 1}]

        def due(cfg, st):
            st["files"] = {c["name"]: {"bytes": 1} for c in clips}
            return clips

        def tagger(cfg, f):
            if f["name"] == "a.mov":
                raise mp.ModelPolicyHold("broll-tag-refine", "cli_unsupported")
            return [{"file": f["name"], "segments": []}]
        with mock.patch.object(broll, "due", due), mock.patch.object(broll, "report"), mock.patch("builtins.print"), \
                mock.patch.object(logbook, "emit") as emit:
            res = broll.index(self.cfg, tagger)
        self.assertEqual(res, {"INDEXED": 1, "FAILED": 0, "GAVE_UP": 0})
        self.assertEqual(broll.load_json(broll.state_path(self.cfg), {})["files"]["a.mov"], {"bytes": 1})
        self.assertEqual([c["file"] for c in cuts.library(self.cfg)], ["b.mov"])
        emit.assert_not_called()

    def test_a_held_tagger_downloads_nothing_and_its_clips_stay_counted(self):
        mp.save(self.cfg, "broll-tag-refine", OPUS, 0)
        with mock.patch.object(publish, "CLAUDE", self.cli("2.2.0")), mock.patch.object(broll, "download") as get, \
                mock.patch.object(broll, "folder", return_value=self.dir), \
                mock.patch.object(broll, "candidates", return_value=[{"name": "a.mov", "size": 1}]):
            self.held("cli_unsupported", lambda: broll.tag(self.cfg, {"name": "a.mov", "size": 1}))
            for lane in ("talking_head", "cuts", None):  # watch.sh's dependency wait sees the real count in every lane
                self.assertEqual(broll.pending({**self.cfg, "inbox_lane": lane}), 1)
        get.assert_not_called()


class Live(Temp):
    def setUp(self):
        super().setUp()
        self.cfg["data"].mkdir()
        mp.initialize(self.cfg)

    def state(self, status, **more):
        return {"sid": "s", "status": status, "tries": {}, "local": str(self.dir / "v.mov"), "duration_s": 60.0, **more}

    def work(self, lv):
        st = {"lives": {"s": lv}}
        with mock.patch.object(live, "load", return_value=st), mock.patch.object(live, "save"), \
                mock.patch.object(live, "receive"), mock.patch.object(live, "decisions", return_value=0) as decided, \
                mock.patch.object(live, "short_name", return_value="v"), \
                mock.patch.object(live, "sheets", return_value=[self.dir / "s.jpg"]), \
                mock.patch.object(logbook, "trouble") as trouble, mock.patch.object(logbook, "trouble_cleared"), \
                mock.patch.object(logbook, "blocked") as blocked, mock.patch("builtins.print"):
            live.work(self.cfg)
        decided.assert_called_once()
        trouble.assert_not_called()
        blocked.assert_not_called()

    def test_each_discovery_stage_waits_on_its_own_choice_without_a_try(self):
        for task, status, more in (("live-scan", "transcribed", {}),
                                   ("live-sets", "scanned", {"stretches": [{"from": 0, "to": 9, "exercise": "row"}]}),
                                   ("live-find", "sets_checked", {})):
            mp.save(self.cfg, task, OPUS, 0)
            lv = self.state(status, **more)
            with mock.patch.object(publish, "CLAUDE", self.cli("2.2.0")), \
                    mock.patch.object(live, "manifest", return_value={"transcript": {"words": WORDS}}), \
                    mock.patch.object(live, "transcript_text", return_value="t"), self.stub():
                self.work(lv)
            self.assertEqual((lv["status"], lv["tries"], self.launched), (status, {}, []), task)
            self.assertNotIn("error", lv)
            self.assertNotIn("finding_started", lv)

    def test_the_malformed_answer_repair_uses_the_same_pin(self):
        self.cfg["production_review"] = {"enabled": True}
        mp.save(self.cfg, "live-find", OPUS, 0)
        pin = mp.resolve(self.cfg, "live-find", self.exe)
        replies = iter(["not json", '{"candidates": []}'])
        with mock.patch.object(publish, "run_claude", side_effect=lambda *a, **k: next(replies)) as run:
            live.ask("q", cfg=self.cfg, pin=pin)
        self.assertEqual([c.kwargs.get("pin") for c in run.call_args_list], [pin, pin])

    def test_a_remembered_answer_needs_no_choice(self):
        self.cfg["production_review"] = {"enabled": True}
        with mock.patch.object(common, "one_pass", return_value=True), \
                mock.patch.object(common, "cached", return_value={"candidates": []}), \
                mock.patch.object(live, "manifest", return_value={"transcript": {"words": WORDS}}), \
                mock.patch.object(live, "transcript_text", return_value="t"), \
                mock.patch.object(live, "media_key", return_value="k"), mock.patch.object(live, "save"), \
                mock.patch.object(mp, "choose") as choose, mock.patch("builtins.print"):
            lv = self.state("sets_checked")
            live.step_find(self.cfg, {}, lv, 0)
        choose.assert_not_called()
        self.assertIn("finding_started", lv)
        self.assertEqual(lv["status"], "found")


if __name__ == "__main__":
    unittest.main()
