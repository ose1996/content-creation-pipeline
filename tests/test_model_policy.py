"""The manual model policy and the pinned launch. Synthetic fixtures in temporary folders; the CLI is a stub file in a
versioned-looking path and subprocess.run is replaced: nothing is launched."""
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import common  # noqa: E402
import learning_metrics  # noqa: E402
import model_policy as mp  # noqa: E402
import publish  # noqa: E402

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
        self.cfg = {"name": "p", "data": self.dir / "data", "dashboard": {"model_settings_enabled": True}}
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
        with self.stub(ended(is_error=True, api_error_status=401, result="sign in"), code=1):
            with self.assertRaisesRegex(RuntimeError, "claude failed: sign in"):
                self.call(pin)
        with self.stub(out='{"torn', code=1):
            with self.assertRaises(RuntimeError) as got:
                self.call(pin)
        self.assertNotIn("torn", str(got.exception))
        with self.stub(raises=subprocess.TimeoutExpired("claude", 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                self.call(pin)
        self.assertEqual([r["outcome"] for r in self.rows()], ["nonzero_exit", "nonzero_exit", "timeout"])
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", self.exe).model, SONNET)

    def test_a_hold_that_cannot_be_saved_still_discards_the_answer(self):
        pin = self.chosen()
        with self.stub(said(OPUS), ended()), mock.patch.object(mp, "record_hold",
                                                              side_effect=mp.StoreError("store_unavailable")):
            self.assertIs(self.held("receipt_mismatch", lambda: self.call(pin)).recorded, False)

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
            with self.stub(said(SONNET), end):
                r = common.claude_cli([self.exe, "-p"], "x", 1, pin=pin)
            self.assertEqual((r.returncode, r.stdout), (1, ""))
            self.assertNotIn(SECRET, r.stderr)
            self.assertEqual((len(self.launched), len(self.rows())), (n, n))
            self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["cost_usd"], self.rows()[-1]["policy_hold"]),
                             ("reported_error", 0.5, None))
        self.assertEqual(mp.resolve(self.cfg, "cut-plan", self.exe).model, SONNET)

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


if __name__ == "__main__":
    unittest.main()
