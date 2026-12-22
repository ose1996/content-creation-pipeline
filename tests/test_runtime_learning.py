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


if __name__ == "__main__":
    unittest.main()
