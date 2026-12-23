"""Task attribution of the sync's model calls, the strict read's attempt rows and the status page's task and model
groups. Synthetic fixtures in temporary folders; the CLI, Notion and the planner are stubs: nothing is launched."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import common  # noqa: E402
import learning_metrics  # noqa: E402
import model_policy  # noqa: E402
import routine_planner  # noqa: E402
import status  # noqa: E402
import supervised  # noqa: E402
import sync  # noqa: E402
from test_status import FAKE_PAGE, NODE  # noqa: E402

SECRET = "SECRET-CONTENT"


def result(**more):
    return dict({"type": "result", "subtype": "success", "is_error": False, "result": SECRET, "total_cost_usd": 0.5,
                 "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3,
                           "output_tokens": 4}, "modelUsage": {"model-a": {"inputTokens": 1}}}, **more)


def lines(*events):
    return "\n".join(json.dumps(e) for e in events)


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = self.dir / "usage.jsonl"
        self.patch(common, "USAGE_LOG", self.log)

    def patch(self, target, name, new):
        p = mock.patch.object(target, name, new)
        p.start()
        self.addCleanup(p.stop)

    def rows(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []


class StreamRecorder(Temp):
    def spawn(self, out="", code=0, raises=None):
        def run(cmd, **kw):
            if raises:
                raise raises
            return subprocess.CompletedProcess(cmd, code, stdout=out, stderr="")
        with mock.patch.object(subprocess, "run", run):
            return supervised.spawn(["claude", "-p"], "prompt", 1)

    def test_only_the_final_result_counts_and_the_output_is_untouched(self):
        out = lines({"type": "assistant", "message": {"usage": {"input_tokens": 100}, "content": SECRET}}, result())
        self.assertEqual(self.spawn(out), (0, out))
        [row] = self.rows()
        self.assertEqual((row["input"], row["output"], row["actual_models"], row["cost_usd"], row["outcome"]),
                         (1, 4, ["model-a"], 0.5, "ok"))
        self.assertNotIn(SECRET, self.log.read_text())

    def test_no_result_event_and_failures_stay_unknown(self):
        self.spawn(lines({"type": "assistant"}))
        self.spawn("not json", code=-9)
        for e in (subprocess.TimeoutExpired("claude", 1), OSError("x")):
            with self.assertRaises(type(e)):
                self.spawn(raises=e)
        self.assertEqual([r["outcome"] for r in self.rows()], ["invalid_reply", "nonzero_exit", "timeout", "os_error"])
        self.assertTrue(all(r["input"] is None and r["actual_models"] is None and r["error"] for r in self.rows()))

    def test_metering_failure_changes_nothing(self):
        with mock.patch.object(common, "_record_attempt", side_effect=RuntimeError):
            self.assertEqual(self.spawn("x", code=2), (2, "x"))
        deep = "[" * 100000
        self.assertEqual(self.spawn(deep), (0, deep))


class SyncAttribution(Temp):
    def setUp(self):
        super().setUp()
        self.cfg = {"name": "p", "data": self.dir, "metricool": {}, "notion": {"log_open_view": "v", "log": "c://x",
                    "decisions_view": "d"}}
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.seen = []
        for name in ("trouble", "trouble_cleared", "beat", "queue_update"):
            self.patch(sync, name, lambda *a, **k: None)

    def capture(self, reply):
        def call(*a, **k):
            self.seen.append(dict(common._ATTEMPT.get()))
            return reply
        return call

    def test_the_planner_read_is_labelled_per_due_run_and_the_context_ends(self):
        self.patch(sync, "read_planner", self.capture(None))
        for stamp in (1, 1, 2):
            (self.dir / ".sync-metricool").write_text("")
            import os
            os.utime(self.dir / ".sync-metricool", ns=(stamp, stamp))
            self.assertEqual(sync.metricool(self.cfg, self.con, {"s": 1}), {"s": 1})
        a, b, c = self.seen
        self.assertEqual((a["task"], a["job_id"]), ("planner-read", b["job_id"]))
        self.assertNotEqual(a["job_id"], c["job_id"])
        self.assertEqual(common._ATTEMPT.get(), {})

    def test_actual_planner_verification_failure_is_retained_for_technical_trouble(self):
        def fail(cfg, action, ordinary, failures):
            failures.append("not_scoped")
            return None
        trouble = mock.Mock()
        self.patch(sync.routine_planner, "read", fail)
        self.patch(sync, "trouble", trouble)
        snap = {"prior": {}}
        self.assertIs(sync.metricool(self.cfg, self.con, snap), snap)
        trouble.assert_called_once_with(self.cfg, "metricool", "reading the Metricool planner",
                                        "planner verification: not_scoped", contact_class="technical")

    def test_the_context_ends_when_the_call_raises(self):
        self.patch(sync, "read_planner", mock.Mock(side_effect=RuntimeError))
        with self.assertRaises(RuntimeError):
            sync.metricool(self.cfg, self.con, {})
        self.assertEqual(common._ATTEMPT.get(), {})

    def test_read_fallback_answer_and_write_fallback(self):
        self.patch(sync, "read_views", mock.Mock(side_effect=RuntimeError("api")))
        self.patch(sync, "run_claude", self.capture('{"error": "no"}'))
        sync.inbox(self.cfg, self.con, {})
        row = {"url": "https://app.notion.com/p/" + "a" * 32, "Who": "Reviewer", "For": "Production",
               "Entry": SECRET, "Ref": ""}
        self.patch(sync, "read_views", lambda cfg: {"log": [dict(row)], "decisions": []})
        self.patch(sync, "run_claude", self.capture('{"kind": "facts", "answer": "yes"}'))
        self.patch(sync, "records", lambda *a: "")
        self.patch(sync, "creator", lambda cfg: "Sam")
        self.patch(sync, "reviewer", lambda cfg: "Reviewer")
        sync.inbox(self.cfg, self.con, {})
        (self.dir / "outbox.jsonl").write_text(json.dumps({"entry": SECRET, "op": "op1"}) + "\n")
        self.patch(sync, "flush_by_api", lambda *a: 0)
        self.patch(sync, "run_claude", self.capture('{"created": 0}'))
        sync.flush(self.cfg)
        self.assertEqual([c["task"] for c in self.seen], ["notion-read-fallback", "log-answer", "log-write-fallback"])
        self.assertTrue(all(c["job_id"].startswith("j-") for c in self.seen[1:]))
        self.assertNotIn(SECRET, json.dumps(self.seen))


class StatusGroups(Temp):
    def row(self, n, task=None, models=("model-a",), days=0, **more):
        at = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S+0000")
        return dict({"row": "attempt", "schema": 2, "attempt_id": f"a{n}", "at": at, "step": "sync", "task": task,
                     "job_id": "secret-job", "models": {m: {} for m in models} or None, "input": 5, "cache_write": 0,
                     "cache_read": 0, "output": 5, "cost_usd": 0.25, "cost_basis": "cli_estimate", "seconds": n,
                     "outcome": "ok", "error": False}, **more)

    def test_grouped_by_task_and_model_with_unknowns(self):
        rows = [self.row(1, "planner-read"), self.row(2, "planner-read", cost_usd=None, cost_basis="unknown"),
                self.row(3, "<img src=x>", models=("model-a", "model-b")), self.row(4, models=()),
                self.row(5, "log-answer", days=3), self.row(6, "log-answer", days=30)]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows) + "torn {")
        got = status.usage_by_task()
        today = {(g["task"], g["model"]): g for g in got["today"]}
        self.assertEqual(set(today), {("Planner read (sync)", "model-a"), ("Unclassified", "multiple"),
                                      ("Unclassified", "unknown")})
        planner = today["Planner read (sync)", "model-a"]
        self.assertEqual((planner["attempts"], planner["tokens"], planner["cost_usd"], planner["cost_unknown"],
                          planner["seconds"], planner["seconds_n"]), (2, 20, 0.25, 1, 1, 2))
        self.assertEqual(sum(g["attempts"] for g in got["week"]), 5)
        self.assertEqual(got["skipped"], 1)
        self.assertNotIn("secret-job", json.dumps(got))
        self.assertNotIn("<img", json.dumps(got))

    def test_missing_or_unreadable_log_never_breaks_the_page(self):
        self.assertEqual(status.usage_by_task(), {"today": [], "week": [], "skipped": 0})
        self.log.write_bytes(b'\xff\xfe\n{"at": 5, "step": ["x"]}\n[' + b"[" * 100000 + b"\n")
        self.assertEqual(common.usage_summary()["today"]["calls"], 0)
        self.assertIsNotNone(status.usage_by_task())
        self.log.unlink()
        self.log.mkdir()
        self.assertEqual(common.usage_summary()["week"]["calls"], 0)
        self.assertIsNone(status.usage_by_task())

    @unittest.skipUnless(NODE, "node is required")
    def test_the_page_escapes_and_labels(self):
        usage = {"today": {"calls": 0}, "week": {"calls": 0}, "steps": {}, "by_task": {
            "skipped": 2, "week": [], "today": [{"task": "Unclassified", "model": "<b>x", "attempts": 1,
                                                 "tokens": None, "cost_usd": None, "seconds": None, "alternate": 0}]}}
        script = status.PAGE.split("<script>")[1].split("</script>")[0]
        js = (FAKE_PAGE + script + f"\nwindow.showStatus({json.dumps({'at': time.time(), 'usage': usage})});\n"
              "console.log(JSON.stringify([els.bytask.innerHTML, els.bytasknote.textContent]));\n")
        r = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True, timeout=30, cwd=self.dir)
        self.assertEqual(r.returncode, 0, r.stderr)
        table, note = json.loads(r.stdout)
        self.assertIn("&lt;b&gt;x", table)
        self.assertNotIn("<b>x", table)
        self.assertIn("unknown", table)
        self.assertIn("shared by every pipeline", note)
        self.assertIn("2 log line(s)", note)



class HostileRows(Temp):
    def test_bad_numbers_dates_and_steps(self):
        today = datetime.now().strftime("%Y-%m-%d")
        ahead = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d")
        good = {"at": today + "T01:00:00", "step": "sync", "cost_usd": 0.5, "input": 1, "cache_write": 1,
                "cache_read": 1, "output": 1}
        bad = [dict(good, cost_usd=v, input=v, step="not a step")
               for v in (True, -1, float("nan"), float("inf"), int("9" * 400), 1e16)]
        bad[0]["step"] = [["x"]]  # not even a legacy row to the grouped view, which counts it as left out
        excluded = [dict(good, at=v) for v in (ahead + "T01:00:00", "9999-99-99", today + "junk", [today], None)]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in [good, *bad, *excluded]))
        u = common.usage_summary()
        for period in ("today", "week"):
            self.assertEqual({k: u[period][k] for k in ("calls", "cost_usd", "tokens", "cost_unknown",
                                                        "tokens_unknown")},
                             {"calls": 7, "cost_usd": 0.5, "tokens": 22, "cost_unknown": 6, "tokens_unknown": 6})
        self.assertEqual(sorted(u["steps"]), ["?", "sync"])
        json.dumps(u, allow_nan=False)
        got = status.usage_by_task()
        self.assertEqual([sum(g["attempts"] for g in got[p]) for p in ("today", "week")], [6, 6])
        json.dumps(got, allow_nan=False)


class BatchIdentity(unittest.TestCase):
    def test_a_mixed_batch_or_unnamed_pipeline_has_no_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = []

            def call(*a, **k):
                seen.append(common._ATTEMPT.get().get("job_id"))
                return '{"created": 0}'
            box = Path(tmp) / "outbox.jsonl"
            with mock.patch.object(sync, "flush_by_api", lambda *a: 0), mock.patch.object(sync, "run_claude", call):
                for name, items in (("p", [{"op": "a"}, {"entry": "x"}]), ("p", [{"op": "a"}, {"op": 5}]),
                                    ("", [{"op": "a"}]), (7, [{"op": "a"}]), ("p", [{"op": "a"}, {"op": "b"}])):
                    box.write_text("".join(json.dumps(i) + "\n" for i in items))
                    sync.flush({"name": name, "data": Path(tmp), "notion": {"log": "c://x"}})
        self.assertEqual(seen[:4], [None] * 4)
        self.assertTrue(seen[4].startswith("j-"))


# ---------- the optional verified planner read with a hand-set model ----------
def entry(uuid="u-1", **more):
    return dict({"uuid": uuid, "id": 7, "publicationDate": {"dateTime": "2026-12-23T12:00:00", "timezone": "UTC"},
                 "draft": True, "text": "copy", "providers": [{"network": "tiktok", "status": "PENDING"}]}, **more)


class RawCheck(unittest.TestCase):
    def test_a_complete_page_with_extra_fields(self):
        got = routine_planner.entries(json.dumps({"data": [entry(extra={"x": 1})], "total": 1}))
        self.assertEqual(list(got), ["u-1"])
        self.assertEqual(routine_planner.entries('{"data": []}'), {})

    def test_anything_else_is_unreadable(self):
        bad = ["not json", "Output too large; saved to /tmp/x", '{"data": [', '{"data": {}}', "[]",
               '{"data": [], "data": []}', '{"data": [], "hasMore": true}', '{"data": [], "total": 3}',
               '{"data": [], "x": NaN}']
        entries_ = [[entry(), entry()], [entry(uuid="")], [entry(uuid=5)], [entry(draft="false")], [entry(text=None)],
                    [entry(publicationDate={"dateTime": "soon"})],
                    [entry(publicationDate={"dateTime": "2026-12-23T12:00:00+00:00"})], [entry(providers=[])],
                    [entry(providers=[{"network": "tiktok"}])], [entry(media="u")], [entry(tiktokData=[])],
                    [entry(providers=[{"network": "tiktok", "status": "PENDING"}] * 2)], [entry(), "x"]]
        for text in bad + [json.dumps({"data": x}) for x in entries_]:
            self.assertIsNone(routine_planner.entries(text), text[:80])


SONNET, OPUS, HAIKU = "claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-4-5-20251001"
OLD_CHOICE = {"enabled": True, "policy_version": "v1", "check": "planner-raw-v1",
              "default": {"model": OPUS, "entitled": True, "worst_cost": 100, "worst_quota": 1},
              "alternate": {"model": HAIKU, "entitled": True, "worst_cost": 100, "worst_quota": 1}}


class Stop(BaseException):
    """The process stops during the call."""


class PlannerStubs(Temp):
    def setUp(self):
        super().setUp()
        self.cfg = {"name": "p", "data": self.dir, "metricool": {"brand_id": "9", "timezone": "UTC"},
                    "routine_planner": {"verified_read": True, "model": SONNET, "max_cost": 100, "max_quota": 1,
                                        "model_choice": OLD_CHOICE}}  # left over in a profile: ignored
        self.commands, self.answer = [], json.dumps({"data": [entry()]})
        self.patch(common, "user_mcp_servers", lambda: {"metricool": dict(supervised.PINNED)})
        self.patch(supervised, "common_claude", lambda: "claude")
        self.patch(subprocess, "run", self.cli)
        self.ordinary = mock.Mock(return_value={"old": {}})
        self.shape = lambda events: events

    def cli(self, cmd, input, **kw):
        self.commands.append(cmd)
        want = json.loads(next(x for x in input.splitlines() if x.startswith("{")))
        model = cmd[cmd.index("--model") + 1]
        events = [
            {"type": "system", "subtype": "init", "tools": [supervised.READ_TOOL], "permissionMode": supervised.MODE,
             "mcp_servers": [{"name": "metricool", "status": "connected"}]},
            {"type": "assistant", "message": {"model": model, "content": [
                {"type": "tool_use", "id": "t", "name": supervised.READ_TOOL, "input": want}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t", "content": self.answer}]}},
            {"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": SECRET}]}},
            result(modelUsage={model: {}})]
        return subprocess.CompletedProcess(cmd, 0, stdout=lines(*self.shape(events)), stderr="")

    def read(self, action):
        return routine_planner.read(self.cfg, action, self.ordinary)

    def models(self):
        return [c[c.index("--model") + 1] for c in self.commands]

    def receipts(self, data=None):
        con = sqlite3.connect((data or self.dir) / routine_planner.RECEIPTS)
        con.row_factory = sqlite3.Row
        try:
            return {r["action"]: dict(r) for r in con.execute("select * from planner_read")}
        finally:
            con.close()

    def stored(self):
        return (self.dir / routine_planner.RECEIPTS).exists()


class VerifiedRead(PlannerStubs):
    def test_off_or_invalid_keeps_the_ordinary_read(self):
        for section in (None, {}, {"verified_read": False, "model": SONNET}, {"verified_read": "yes"}, []):
            self.cfg["routine_planner"] = section
            self.assertEqual(self.read("j-1"), {"old": {}})
        self.assertEqual((self.ordinary.call_count, self.commands, self.stored()), (5, [], False))

    def test_the_pinned_model_is_asked_for_and_receipted(self):
        self.assertEqual(list(self.read("j-1")), ["u-1"])
        [cmd] = self.commands
        self.assertEqual(cmd[-4:], ["--model", SONNET, "--max-budget-usd", "1.00"])
        self.assertNotIn("--fallback-model", cmd)
        row = self.receipts()["j-1"]
        self.assertGreaterEqual(row.pop("latency_ms"), 0)
        self.assertEqual(row, {"action": "j-1", "requested_model": SONNET, "actual_model": SONNET,
                               "status": "verified", "reason": None, "estimated_cost_usd": 0.5,
                               "selection_revision": None})
        self.assertEqual([(r["job_id"], r["requested_model"], r["assignment"]) for r in self.rows()],
                         [("j-1", SONNET, None)])
        self.assertNotIn(SECRET.encode(), (self.dir / routine_planner.RECEIPTS).read_bytes())
        self.ordinary.assert_not_called()

    def test_a_changed_pin_applies_to_the_next_action_only(self):
        self.read("j-1")
        self.cfg["routine_planner"]["model"] = OPUS
        self.assertIsNone(self.read("j-1"))  # already read: no second launch
        self.read("j-2")
        self.read("j-3")
        self.assertEqual(self.models(), [SONNET, OPUS, OPUS])  # nothing alternates
        self.assertEqual(self.receipts()["j-1"]["requested_model"], SONNET)

    def test_missing_or_invalid_limits_make_no_call(self):
        section = self.cfg["routine_planner"]
        bad = [("max_cost", v) for v in (None, 0, -1, 1.5, 100.0, True, "100", 1001)]
        bad += [("max_quota", v) for v in (None, 0, 2, 1.0, True, "1")]
        for key, value in bad:
            self.cfg["routine_planner"] = dict(section, **{key: value})
            with mock.patch("builtins.print") as said:
                self.assertIsNone(self.read("j-1"), (key, value))
            self.assertIn("no call", said.call_args.args[0])
        self.assertEqual((self.commands, self.stored()), ([], False))
        self.ordinary.assert_not_called()

    def test_the_budget_is_in_cents_up_to_ten_dollars(self):
        for n, cents in enumerate((205, 1000)):
            self.cfg["routine_planner"]["max_cost"] = cents
            self.read(f"j-{n}")
        self.assertEqual([c[-1] for c in self.commands], ["2.05", "10.00"])
        self.assertNotIn("--max-budget-usd", supervised.command("conf.json"))

    def test_a_missing_or_unlisted_pin_makes_no_call(self):
        for pin in (None, "", "sonnet", "claude-haiku-5-5", "claude-haiku-4-5", SONNET + "[1m]",
                    SONNET + "-20260101", 5, [SONNET]):
            self.cfg["routine_planner"]["model"] = pin
            with mock.patch("builtins.print") as said:
                self.assertIsNone(self.read("j-1"), pin)
            self.assertIn("no call", said.call_args.args[0])
        del self.cfg["routine_planner"]["model"]
        self.assertIsNone(self.read("j-1"))
        self.assertEqual((self.commands, self.stored()), ([], False))
        self.ordinary.assert_not_called()
        for n, pin in enumerate((SONNET, OPUS, HAIKU)):
            self.cfg["routine_planner"]["model"] = pin
            self.assertEqual(list(self.read(f"j-{n}")), ["u-1"], pin)

    def test_only_the_exact_pin_everywhere_is_read(self):
        def said(*models):  # the model of each assistant message
            def shape(events):
                for e, m in zip((events[1], events[3]), models):
                    e["message"]["model"] = m
                return events
            return shape

        def used(usage):
            return lambda e: e[:-1] + [dict(e[-1], modelUsage=usage)]

        both = lambda m: lambda e: used({m: {}})(said(m, m)(e))  # noqa: E731
        cases = [(both(OPUS), OPUS), (both(SONNET + "-20260101"), SONNET + "-20260101"), (said(SONNET, HAIKU), None),
                 (said(SONNET, None), None), (used({OPUS: {}}), None), (used({SONNET: {}, HAIKU: {}}), None),
                 (used({}), None), (used(None), None), (used({SONNET: 1}), SONNET),
                 (lambda e: e[:1] + e[2:3] + e[4:], None)]
        for n, (shape, actual) in enumerate(cases):
            self.shape = shape
            self.assertIsNone(self.read(f"j-{n}"), n)
            row = self.receipts()[f"j-{n}"]
            self.assertEqual((row["status"], row["actual_model"]), ("unknown", actual), n)
        self.assertEqual(self.models(), [SONNET] * len(cases))  # one call each, no fallback
        self.ordinary.assert_not_called()

    def test_a_session_outside_its_scope_is_held(self):
        def offered(*tools, mode=supervised.MODE):
            return lambda e: [dict(e[0], tools=[supervised.READ_TOOL, *tools], permissionMode=mode)] + e[1:]

        def twice(events):
            events[1]["message"]["content"] *= 2
            return events

        def none(events):
            events[1]["message"]["content"] = []
            return events

        cases = [(offered("mcp__metricool__somethingNew"), "not_scoped"), (offered("ToolSearch"), "not_scoped"),
                 (offered("mcp__metricool__getLibraryPosts"), "not_scoped"), (offered(mode="default"), "not_scoped"),
                 (none, "no_read"), (twice, "unexpected_tool_use")]
        for n, (shape, why) in enumerate(cases):
            self.shape = shape
            failures = []
            self.assertIsNone(routine_planner.read(self.cfg, f"j-{n}", self.ordinary, failures), why)
            self.assertEqual(failures, [why])
            self.assertEqual(self.receipts()[f"j-{n}"]["reason"], why)
        self.assertEqual(len(self.commands), len(cases))
        self.ordinary.assert_not_called()

    def test_a_reported_cost_above_the_cap_is_held(self):
        for n, (cost, good) in enumerate(((1.01, False), (1.0, True), (None, True))):
            self.shape = lambda e: e[:-1] + [dict(e[-1], total_cost_usd=cost)]
            self.assertEqual(self.read(f"j-{n}") is not None, good, cost)
            row = self.receipts()[f"j-{n}"]
            self.assertEqual((row["estimated_cost_usd"], row["reason"]), (cost, None if good else "over_budget"))

    def test_a_bad_answer_holds_without_a_fallback(self):
        self.answer = '{"data": [], "hasMore": true}'
        self.assertIsNone(self.read("j-1"))
        row = self.receipts()["j-1"]
        self.assertEqual((len(self.commands), row["status"], row["reason"]), (1, "unknown", "answer_check"))
        self.ordinary.assert_not_called()

    def test_an_unconfigured_server_makes_no_call(self):
        self.patch(common, "user_mcp_servers", lambda: {})
        self.assertIsNone(self.read("j-1"))
        self.assertEqual((self.commands, self.stored()), ([], False))
        self.ordinary.assert_not_called()


class Refusals(PlannerStubs):
    """The verified read's own refusals."""

    def test_no_action_or_an_unreadable_store_makes_no_call(self):
        self.assertIsNone(self.read(None))
        (self.dir / routine_planner.RECEIPTS).write_bytes(b"not a database" * 100)
        self.assertIsNone(self.read("j-1"))
        self.assertEqual(self.commands, [])
        self.ordinary.assert_not_called()

    def test_an_unknown_start_is_never_read_again(self):
        def stop(events):
            raise Stop

        self.shape = stop
        with self.assertRaises(Stop):
            self.read("j-1")
        self.shape = lambda e: e
        self.assertIsNone(self.read("j-1"))
        self.assertEqual((len(self.commands), self.receipts()["j-1"]["status"]), (1, "started"))
        self.ordinary.assert_not_called()

    def test_a_receipt_that_cant_be_saved_holds_the_read(self):
        def spoil(events):
            (self.dir / routine_planner.RECEIPTS).write_bytes(b"not a database" * 100)
            return events

        self.shape = spoil
        self.assertIsNone(self.read("j-1"))
        self.assertEqual(len(self.commands), 1)
        self.ordinary.assert_not_called()

    def test_unfinished_or_nontext_streams_are_held(self):
        def tool(content):
            def shape(events):
                events[2]["message"]["content"][0]["content"] = content
                return events
            return shape
        text = {"type": "text", "text": self.answer}
        shapes = [lambda e: e[:-1], lambda e: e + [e[-1]], lambda e: e[:-1] + [dict(e[-1], is_error=True)],
                  lambda e: e[:-1] + [dict(e[-1], subtype="error_max_turns")], lambda e: e + [{"type": "system"}],
                  tool([text, {"type": "resource_link", "uri": "file:///x"}]), tool([text, "more"]),
                  tool([{"type": "image"}])]
        for n, shape in enumerate(shapes):
            self.shape = shape
            self.assertIsNone(self.read(f"j-{n}"), n)
        self.assertEqual(len(self.commands), len(shapes))  # one call each, no second read
        self.shape = tool([text])
        self.assertEqual(list(self.read("j-ok")), ["u-1"])
        self.ordinary.assert_not_called()

    def test_an_unknown_provider_status_is_held(self):
        for status_ in ("ERROR", "pending", "NEW_STATE"):
            got = {"data": [entry(providers=[{"network": "tiktok", "status": status_}])]}
            self.assertIsNone(routine_planner.entries(json.dumps(got)), status_)
        for status_ in routine_planner.STATES:
            got = {"data": [entry(providers=[{"network": "tiktok", "status": status_}])]}
            self.assertIsNotNone(routine_planner.entries(json.dumps(got)), status_)


class ManualChoice(PlannerStubs):
    """dashboard.model_settings_enabled: the owner's saved choice, its holds and its receipts."""

    def setUp(self):
        super().setUp()
        exe = self.dir / "claude" / "versions" / "2.1.353"  # the version is read from the path: nothing is asked
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        self.patch(supervised, "common_claude", lambda: str(exe))
        self.cfg["dashboard"] = {"model_settings_enabled": True}

    def choose(self, model, revision=0, retry=False):
        return model_policy.save(self.cfg, model_policy.PLANNER, model, revision, retry=retry)

    def markers(self):
        con = sqlite3.connect(model_policy.store_path(self.cfg))
        try:
            return con.execute("select task, model, revision, timeout from inflight").fetchall()
        finally:
            con.close()

    def holds(self):
        con = sqlite3.connect(model_policy.store_path(self.cfg))
        try:
            return con.execute("select reason from hold").fetchall()
        finally:
            con.close()

    def test_installed_catalog_update_keeps_selected_model_and_reports_an_unknown_version(self):
        model_policy.initialize(self.cfg)
        self.choose(HAIKU)
        exe = self.dir / "claude" / "versions" / "2.1.357"
        exe.write_text("")
        self.patch(supervised, "common_claude", lambda: str(exe))
        failures = []
        self.assertEqual(list(routine_planner.read(self.cfg, "j-new", self.ordinary, failures)), ["u-1"])
        self.assertEqual((self.models(), failures), ([HAIKU], []))
        other = exe.with_name("2.1.999")
        other.write_text("")
        self.patch(supervised, "common_claude", lambda: str(other))
        self.assertIsNone(routine_planner.read(self.cfg, "j-unknown", self.ordinary, failures))
        self.assertEqual(failures, ["cli_unsupported"])
        self.assertEqual(self.models(), [HAIKU])

    def test_the_marker_is_claimed_before_the_launch_and_removed_after_the_receipt(self):
        model_policy.initialize(self.cfg)
        revision = self.choose(OPUS)
        during, settle = [], model_policy.settle

        def running(events):
            during.append((self.markers(), self.receipts()["j-1"]["status"]))
            return events

        def settled(*args, **kw):
            during.append(self.receipts()["j-1"]["status"])
            return settle(*args, **kw)

        self.shape = running
        common.RUN.update(counts={}, model=[], clips=[], rates={})
        self.addCleanup(common.RUN.clear)
        with mock.patch.object(model_policy, "settle", settled):
            self.assertEqual(list(self.read("j-1")), ["u-1"])
        self.assertEqual(during, [([(model_policy.PLANNER, OPUS, revision, supervised.TIMEOUT_S)], "started"),
                                  "verified"])
        self.assertEqual((self.markers(), common.RUN["counts"]), ([], {"planner reads (model)": 1}))

    def test_an_action_that_cant_be_claimed_touches_no_marker(self):
        model_policy.initialize(self.cfg)
        self.read("j-1")
        with mock.patch.object(model_policy, "claim", mock.Mock(side_effect=AssertionError)):
            self.assertIsNone(self.read("j-1"))
            self.assertIsNone(self.read(None))
        self.assertEqual((len(self.commands), self.markers()), (1, []))

    def test_a_marker_refused_after_the_receipt_launches_nothing(self):
        model_policy.initialize(self.cfg)
        first = self.choose(OPUS)
        claim = model_policy.claim

        def changed_first(pin, timeout):
            self.choose(HAIKU, first)
            return claim(pin, timeout)

        common.RUN.update(counts={}, model=[], clips=[], rates={})
        self.addCleanup(common.RUN.clear)
        with mock.patch.object(model_policy, "claim", changed_first):
            self.assertIsNone(self.read("j-1"))
        row = self.receipts()["j-1"]
        self.assertEqual((row["status"], row["reason"], row["requested_model"], row["latency_ms"]),
                         ("unknown", "selection_changed", OPUS, None))
        self.assertEqual((self.commands, self.rows(), self.markers()), ([], [], []))
        self.assertEqual(common.RUN["counts"], {"planner reads failed": 1})
        self.assertIsNone(self.read("j-1"))  # the new choice doesn't reopen the action
        self.assertEqual(list(self.read("j-2")), ["u-1"])
        self.assertEqual(self.models(), [HAIKU])
        self.ordinary.assert_not_called()

    def test_a_stop_before_the_launch_leaves_the_receipt_open(self):
        model_policy.initialize(self.cfg)
        revision = self.choose(OPUS)
        claim = model_policy.claim

        def after(pin, timeout):
            claim(pin, timeout)
            raise Stop

        for n, (stop, marked) in enumerate(((mock.Mock(side_effect=Stop), 0), (after, 1))):
            with mock.patch.object(model_policy, "claim", stop), self.assertRaises(Stop):
                self.read(f"j-{n}")
            self.assertEqual((self.receipts()[f"j-{n}"]["status"], len(self.markers())), ("started", marked))
            self.assertIsNone(self.read(f"j-{n}"))
        self.assertIsNone(self.read("j-next"))  # the second stop's marker blocks
        self.assertEqual((self.commands, "j-next" in self.receipts()), ([], False))
        self.choose(OPUS, revision, retry=True)
        self.assertIsNone(self.read("j-1"))
        self.assertEqual(list(self.read("j-new")), ["u-1"])

    def test_only_a_launch_known_to_be_over_removes_its_marker(self):
        def ends(**more):
            return lambda e: e[:-1] + [dict(e[-1], **more)]

        def raises(error):
            def run(cmd, input, **kw):
                self.commands.append(cmd)
                raise error
            return run

        def exits(code, out=None):
            def run(cmd, input, **kw):
                done = self.cli(cmd, input, **kw)
                return subprocess.CompletedProcess(cmd, code, stdout=done.stdout if out is None else out, stderr="")
            return run

        def torn(cmd, input, **kw):
            done = self.cli(cmd, input, **kw)
            return subprocess.CompletedProcess(cmd, 0, stdout=done.stdout + '\n{"type": ', stderr="")

        cases = {  # name: (the CLI, its events, whether the marker stays)
            "budget": (self.cli, ends(subtype="error_max_budget_usd", is_error=True), False),
            "answer": (self.cli, ends(total_cost_usd=9.0), False),
            "os error": (raises(OSError()), None, True),
            "timeout": (raises(subprocess.TimeoutExpired("claude", 1)), None, True),
            "nonzero exit": (exits(1), None, True),
            "signal": (exits(-9), None, True),
            "no result": (self.cli, lambda e: e[:-1], True),
            "two results": (self.cli, lambda e: e + [e[-1]], True),
            "torn": (torn, None, True),
            "success with an error": (self.cli, ends(is_error=True), True),
            "crash": (raises(Stop()), None, True),
        }
        model_policy.initialize(self.cfg)
        revision = self.choose(SONNET)
        for name, (run, shape, stays) in cases.items():
            with self.subTest(name):
                self.shape = shape or (lambda e: e)
                action, launches = name.replace(" ", "-"), []

                def counted(*args, run=run, **kw):
                    launches.append(1)
                    return run(*args, **kw)

                with mock.patch.object(subprocess, "run", counted):
                    if name == "crash":
                        with self.assertRaises(Stop):
                            self.read(action)
                    else:
                        self.assertIsNone(self.read(action))
                self.assertEqual((len(launches), action in self.receipts()), (1, True))
                own = [m for m in self.markers() if m[2] == revision]  # a retry leaves older revisions' markers
                self.assertEqual((len(own), self.holds()), (int(stays), []))
                revision = self.choose(SONNET, revision, retry=True)

    def test_an_os_error_of_the_launch_keeps_the_marker(self):
        def broke(cmd, input, **kw):  # perhaps after the CLI started: strict_call can't tell
            self.commands.append(cmd)
            raise BrokenPipeError

        model_policy.initialize(self.cfg)
        revision = self.choose(OPUS)
        common.RUN.update(counts={}, model=[], clips=[], rates={})
        self.addCleanup(common.RUN.clear)
        with mock.patch.object(subprocess, "run", broke):
            self.assertIsNone(self.read("j-1"))
        row = self.receipts()["j-1"]
        self.assertEqual((row["status"], row["reason"], row["actual_model"], row["estimated_cost_usd"]),
                         ("unknown", "cli_unavailable", None, None))
        self.assertEqual(self.markers(), [(model_policy.PLANNER, OPUS, revision, supervised.TIMEOUT_S)])
        self.assertEqual([(r["outcome"], r["cost_usd"]) for r in self.rows()], [("os_error", None)])
        with mock.patch("builtins.print") as said:
            self.assertIsNone(self.read("j-2"))
        self.assertIn(model_policy.REASONS["in_progress"], said.call_args.args[0])
        self.assertEqual((len(self.commands), "j-2" in self.receipts(), self.holds()), (1, False, []))
        self.assertEqual(common.RUN["counts"], {"planner reads (model)": 1, "planner reads failed": 2})
        self.ordinary.assert_not_called()

    def test_a_model_problem_saves_its_hold_and_removes_the_marker_before_the_receipt(self):
        model_policy.initialize(self.cfg)
        self.choose(SONNET)
        finish, seen = routine_planner._finish, []

        def finishing(*args):
            seen.append((self.markers(), self.holds()))
            return finish(*args)

        self.shape = lambda e: e[:-1] + [dict(e[-1], modelUsage={SONNET: {}, HAIKU: {}})]
        with mock.patch.object(routine_planner, "_finish", finishing):
            self.assertIsNone(self.read("j-1"))
        self.assertEqual(seen, [([], [("receipt_mismatch",)])])

    def test_a_receipt_that_cant_be_closed_keeps_the_marker(self):
        model_policy.initialize(self.cfg)
        self.choose(SONNET)
        with mock.patch.object(routine_planner, "_finish", mock.Mock(return_value=False)):
            self.assertIsNone(self.read("j-1"))
        self.assertEqual((self.receipts()["j-1"]["status"], len(self.markers())), ("started", 1))

    def test_a_marker_that_cant_be_removed_keeps_the_verified_read(self):
        model_policy.initialize(self.cfg)
        self.choose(SONNET)
        with mock.patch.object(model_policy, "settle", mock.Mock(side_effect=model_policy.StoreError(
                "store_unavailable"))), mock.patch("builtins.print") as said:
            self.assertEqual(list(self.read("j-1")), ["u-1"])
        self.assertIn(model_policy.REASONS["store_unavailable"], said.call_args.args[0])
        self.assertEqual((self.receipts()["j-1"]["status"], len(self.markers())), ("verified", 1))
        self.assertIsNone(self.read("j-2"))
        self.assertEqual(len(self.commands), 1)

    def test_the_choice_applies_to_the_next_action_with_its_revision(self):
        model_policy.initialize(self.cfg)
        self.read("j-base")
        first = self.choose(OPUS)

        def changed_during_the_run(events):
            self.choose(HAIKU, first)
            return events

        self.shape = changed_during_the_run
        self.assertEqual(list(self.read("j-1")), ["u-1"])
        self.shape = lambda e: e
        self.assertIsNone(self.read("j-1"))  # claimed: a new choice reads it no second time
        self.read("j-2")
        self.assertEqual(self.models(), [SONNET, OPUS, HAIKU])
        got = self.receipts()
        self.assertEqual([(got[a]["requested_model"], got[a]["selection_revision"]) for a in ("j-base", "j-1", "j-2")],
                         [(SONNET, 0), (OPUS, first), (HAIKU, first + 1)])
        [cmd] = self.commands[1:2]
        self.assertEqual(cmd[-4:], ["--model", OPUS, "--max-budget-usd", "1.00"])
        self.assertNotIn("--fallback-model", cmd)

    def test_off_reads_as_before_with_no_store_or_version_check(self):
        self.patch(model_policy, "cli_version", mock.Mock(side_effect=AssertionError))
        for n, dashboard in enumerate(({}, {"model_settings_enabled": False})):
            self.cfg["dashboard"] = dashboard
            self.assertEqual(list(self.read(f"j-{n}")), ["u-1"])
        self.assertEqual(self.models(), [SONNET, SONNET])
        self.assertFalse(model_policy.store_path(self.cfg).parent.exists())

    def test_a_held_configuration_claims_nothing(self):
        def held():
            with mock.patch("builtins.print") as said:
                self.assertIsNone(self.read("j-1"))
            self.assertIn("no call", said.call_args.args[0])

        held()  # no store
        path = model_policy.store_path(self.cfg)
        path.parent.mkdir(mode=0o700)
        path.write_bytes(b"not a database" * 100)
        path.chmod(0o600)
        held()
        path.unlink()
        model_policy.initialize(self.cfg)
        self.choose(OPUS)
        for bad in (None, "sonnet", [SONNET]):  # the profile's own model stays required
            self.cfg["routine_planner"]["model"] = bad
            held()
        self.cfg["routine_planner"]["model"] = SONNET
        for dashboard in ([], {"model_settings_enabled": "yes"}):
            self.cfg["dashboard"] = dashboard
            held()
        self.assertEqual((self.commands, self.stored()), ([], False))
        self.ordinary.assert_not_called()
        self.cfg["dashboard"] = {"model_settings_enabled": True}
        self.assertEqual(list(self.read("j-1")), ["u-1"])

    def test_a_model_problem_holds_until_the_owner_retries_or_changes_it(self):
        def failed(**more):
            return lambda e: e[:1] + [dict(e[-1], is_error=True, **more)]

        def helper(events):
            return events[:-1] + [dict(events[-1], modelUsage={SONNET: {}, HAIKU: {}})]

        def mixed(events):
            events[3]["message"]["model"] = HAIKU
            return events

        def unnamed(events):
            del events[3]["message"]["model"]
            return events

        model_policy.initialize(self.cfg)
        revision = self.choose(SONNET)
        cases = [(failed(api_error_status=404), "model_unavailable"), (failed(api_error_status=403), "access_denied"),
                 (helper, "receipt_mismatch"), (mixed, "receipt_mismatch"), (unnamed, "receipt_unverified")]
        for n, (shape, reason) in enumerate(cases):
            self.shape = shape
            self.assertIsNone(self.read(f"j-{n}"), reason)
            self.shape = lambda e: e
            launches = len(self.commands)
            with mock.patch("builtins.print") as said:
                self.assertIsNone(self.read(f"next-{n}"), reason)
            self.assertIn(model_policy.REASONS[reason], said.call_args.args[0])
            self.assertEqual(len(self.commands), launches)
            self.assertNotIn(f"next-{n}", self.receipts())
            revision = self.choose(SONNET, revision, retry=True)
            self.assertIsNone(self.read(f"j-{n}"))  # its receipt stands
            self.assertEqual(list(self.read(f"next-{n}")), ["u-1"], reason)
        self.shape = helper
        self.read("j-last")
        self.shape = lambda e: e
        self.choose(OPUS, revision)
        self.assertEqual(list(self.read("j-opus")), ["u-1"])
        self.ordinary.assert_not_called()

    def test_other_failures_hold_no_model(self):
        model_policy.initialize(self.cfg)
        self.shape = lambda e: e[:-1] + [dict(e[-1], subtype="error_max_budget_usd", is_error=True)]
        self.assertIsNone(self.read("j-1"))
        self.shape = lambda e: e
        self.answer = '{"data": [], "hasMore": true}'
        self.assertIsNone(self.read("j-2"))
        with mock.patch.object(subprocess, "run", mock.Mock(side_effect=subprocess.TimeoutExpired("claude", 1))):
            self.assertIsNone(self.read("j-3"))
        self.answer = json.dumps({"data": [entry()]})
        self.assertIsNone(self.read("j-blocked"))  # no hold, but the timed-out call's marker stays
        self.assertNotIn("j-blocked", self.receipts())
        self.choose(None, self.choose(OPUS))
        self.assertEqual(list(self.read("j-4")), ["u-1"])
        self.assertEqual({r["status"] for a, r in self.receipts().items() if a != "j-4"}, {"unknown"})

    def test_a_hold_that_cant_be_saved_still_discards_the_answer(self):
        model_policy.initialize(self.cfg)
        self.choose(SONNET)
        self.shape = lambda e: e[:-1] + [dict(e[-1], modelUsage={SONNET: {}, HAIKU: {}})]
        with mock.patch.object(model_policy, "settle", mock.Mock(side_effect=model_policy.StoreError(
                "store_unavailable"))), mock.patch("builtins.print") as said:
            self.assertIsNone(self.read("j-1"))
        self.assertIn("couldn't be saved", said.call_args_list[0].args[0])
        self.assertEqual(self.receipts()["j-1"]["status"], "unknown")
        self.shape = lambda e: e
        self.assertIsNone(self.read("j-2"))  # the marker stayed: the next due run launches nothing
        self.assertEqual((len(self.commands), len(self.markers()), "j-2" in self.receipts()), (1, 1, False))

    def test_an_older_receipt_store_keeps_its_rows(self):
        old = ("j-old", SONNET, SONNET, "verified", None, 5, 0.1)
        con = sqlite3.connect(self.dir / routine_planner.RECEIPTS)
        with con:
            con.execute(routine_planner.TABLE.replace(", selection_revision integer", ""))
            con.execute("insert into planner_read values (?, ?, ?, ?, ?, ?, ?)", old)
        con.close()
        model_policy.initialize(self.cfg)
        revision = self.choose(OPUS)
        self.assertIsNone(self.read("j-old"))
        self.assertEqual(list(self.read("j-new")), ["u-1"])
        got = self.receipts()
        self.assertEqual(tuple(got["j-old"].values()), (*old, None))
        self.assertEqual(got["j-new"]["selection_revision"], revision)
        self.assertEqual(self.models(), [OPUS])


class OneLaunchPerDueRun(PlannerStubs):
    """Two ticks of sync.run inside one interval: whatever became of the read, it launched once."""

    def test_a_failed_read_uses_up_its_due_run(self):
        def budget(events):  # the whole answer arrived, then the CLI stopped at its budget
            return events[:-1] + [dict(events[-1], subtype="error_max_budget_usd", is_error=True)]

        def exits(cmd, input, **kw):  # a model the CLI or the service refuses
            self.commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unknown model")

        def slow(cmd, input, **kw):
            self.commands.append(cmd)
            raise subprocess.TimeoutExpired(cmd, 1)

        def stopped(cmd, input, **kw):
            self.commands.append(cmd)
            raise Stop

        cases = {"budget": (self.cli, budget), "refused": (exits, None), "timeout": (slow, None),
                 "rejected": (self.cli, lambda e: e[:2]), "crash": (stopped, None)}
        for name in ("trouble", "trouble_cleared", "inbox", "flush"):
            self.patch(sync, name, lambda *a, **k: None)
        self.patch(sync, "planner_needed", lambda *a: True)
        self.patch(sync, "metricool_every", lambda *a: 60)
        self.patch(sync, "read_planner", self.ordinary)
        root = self.dir
        for name, (run, shape) in cases.items():
            with self.subTest(name):
                self.cfg["data"] = root / name
                self.cfg["data"].mkdir()
                snapshot = self.cfg["data"] / "metricool-snapshot.json"
                snapshot.write_text('{"old": {"draft": true}}')
                self.commands, self.shape = [], shape or (lambda e: e)
                with mock.patch.object(subprocess, "run", run):
                    if name == "crash":
                        with self.assertRaises(Stop):
                            sync.run(self.cfg, False)
                    else:
                        sync.run(self.cfg, False)
                    sync.run(self.cfg, False)
                self.assertEqual(len(self.commands), 1)
                self.assertEqual(json.loads(snapshot.read_text()), {"old": {"draft": True}})
                job = sync.job(self.cfg, "planner-read", sync.cycle(self.cfg, "metricool"))
                self.assertEqual({k: r["status"] for k, r in self.receipts(self.cfg["data"]).items()},
                                 {job: "started" if name == "crash" else "unknown"})
        self.ordinary.assert_not_called()


if __name__ == "__main__":
    unittest.main()
