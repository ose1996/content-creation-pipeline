"""Attempt recording in common.claude_cli and the learning_metrics report. Synthetic fixtures in a temporary folder:
subprocess is stubbed and USAGE_LOG is moved there, so no Claude or service call is made."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import common  # noqa: E402
import learning_metrics as lm  # noqa: E402

SECRET = "PRIVATE-PROMPT-TEXT"


def reply(**over):
    r = {"is_error": False, "result": "ok", "total_cost_usd": 0.2,
         "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3,
                   "output_tokens": 4},
         "modelUsage": {"model-a": {"inputTokens": 1, "outputTokens": 4, "costUSD": 0.2}}}
    return {**r, **over}


def done(stdout, code=0):
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr="e")


class Temp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.log = self.dir / "usage.jsonl"
        for p in (mock.patch.object(common, "USAGE_LOG", self.log),
                  mock.patch.object(common, "user_mcp_servers", return_value={})):
            p.start()
            self.addCleanup(p.stop)
        common.RUN.update(counts={}, model=[], clips=[], rates={})
        self.addCleanup(common.RUN.clear)

    def call(self, result, *extra):
        kw = {"side_effect": result} if isinstance(result, BaseException) else {"return_value": result}
        with mock.patch("subprocess.run", **kw):
            return common.claude_cli(["claude", "-p", *extra], SECRET, 30)

    def rows(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()]


class Recording(Temp):
    def test_normal_call(self):
        with common.attempt_context(job_id="job-1", skill_version="v2", effort="low", cohort="bad value/path"):
            r = self.call(done(json.dumps(reply())), "--model", "model-asked")
        self.assertEqual(r.stdout, "ok")
        [row] = self.rows()
        self.assertEqual((row["job_id"], row["skill_version"], row["effort"], row["cohort"]),
                         ("job-1", "v2", "low", None))
        self.assertEqual((row["requested_model"], row["actual_models"], row["model_status"], row["outcome"]),
                         ("model-asked", ["model-a"], "single", "ok"))
        self.assertEqual((row["cost_usd"], row["cost_basis"], row["input"], row["cache_read"]),
                         (0.2, "cli_estimate", 1, 3))
        self.assertNotIn(SECRET, self.log.read_text())
        self.call(done(json.dumps(reply())))
        self.assertIsNone(self.rows()[1]["job_id"])  # the context ended
        self.assertNotEqual(self.rows()[0]["attempt_id"], self.rows()[1]["attempt_id"])

    def test_every_failure_is_one_row_and_the_original_outcome_stands(self):
        for error, name in ((subprocess.TimeoutExpired("claude", 1), "timeout"), (OSError(SECRET), "os_error"),
                            (KeyboardInterrupt(), "interrupted")):
            with self.assertRaises(type(error)) as got:
                self.call(error)
            self.assertIs(got.exception, error)
            self.assertEqual(self.rows()[-1]["outcome"], name)
        r = self.call(done("boom", 1))
        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "boom", "e"))
        self.assertEqual(self.call(done("[1]")).stdout, "[1]")
        rows = self.rows()
        self.assertEqual([x["outcome"] for x in rows[-2:]], ["nonzero_exit", "invalid_reply"])
        self.assertEqual(len(rows), 5)
        self.assertEqual(len(common.RUN["model"]), 5)
        self.assertTrue(all(x["cost_usd"] is None and x["input"] is None for x in rows))
        self.assertNotIn(SECRET, self.log.read_text())
        u = common.usage_summary()
        self.assertEqual((u["today"]["calls"], u["today"]["cost_unknown"], u["today"]["complete"]), (5, 5, False))

    def test_malformed_provider_fields_are_unknown(self):
        bad = reply(total_cost_usd=float("nan"), usage={"input_tokens": True, "cache_creation_input_tokens": -1,
                                                        "cache_read_input_tokens": float("inf"), "output_tokens": "4"},
                    modelUsage={"/a/path " + SECRET: {"inputTokens": 1}})
        self.assertEqual(self.call(done(json.dumps(bad))).stdout, "ok")
        [row] = self.rows()
        self.assertEqual([row[k] for k in ("cost_usd", "input", "cache_write", "cache_read", "output", "models")],
                         [None] * 6)
        self.assertNotIn(SECRET, self.log.read_text())

    def test_a_metering_failure_never_replaces_the_result_or_the_exception(self):
        with mock.patch.object(common, "USAGE_LOG", self.dir):  # a folder: the append fails
            self.assertEqual(self.call(done(json.dumps(reply()))).stdout, "ok")
            with self.assertRaises(subprocess.TimeoutExpired):
                self.call(subprocess.TimeoutExpired("claude", 1))
        self.assertEqual(len(common.RUN["model"]), 2)


def attempt(i, job="j1", **over):
    basis = "unknown" if over.get("cost_usd", 1.0) is None else "cli_estimate"
    return {"row": "attempt", "schema": 2, "attempt_id": i, "job_id": job, "at": "2026-01-02T03:04:05+0000",
            "step": "s", "cost_usd": 1.0, "cost_basis": basis, "seconds": 2.0, "input": 1, "cache_write": 0, "cache_read": 0, "output": 1,
            "outcome": "ok", "error": False, **over}


def receipt(job="j1", effect="e1", rev=1, evidence="destination_readback", ref="ref-1"):
    return {"row": "job_receipt", "schema": 1, "job_id": job, "effect_id": effect, "revision": rev,
            "evidence_type": evidence, "evidence_ref": ref}


def charge(i, basis="actual", usd=0.5):
    extra = {"actual_usd": usd, "evidence": "invoice"} if basis == "actual" else {"evidence": "subscription_record"}
    return {"row": "billing", "schema": 1, "attempt_id": i, "basis": basis, **extra}


class Report(Temp):
    def write(self, *rows, name="m.jsonl", tail=""):
        p = self.dir / name
        p.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows) + tail)
        return p

    def cost(self, out, basis="estimate"):
        return out["jobs"]["cost_per_verified_job"][basis]

    def test_retries_cost_twice_and_a_job_counts_once(self):
        first = attempt("a1", outcome="timeout", error=True, seconds=30.0)
        out = lm.report([self.write(first, first, attempt("a2"), attempt("a3", job="j2"), receipt(), receipt(),
                                    receipt(effect="e2"), charge("a1"), charge("a2"), charge("a3"))])
        self.assertTrue(out["complete"])
        self.assertEqual((out["attempts"], out["jobs"]["verified"], out["input"]["duplicates_ignored"]), (3, 1, 2))
        self.assertEqual((self.cost(out)["usd"], self.cost(out, "actual")["usd"]), (3.0, 1.5))
        self.assertEqual((out["seconds"]["n"], out["seconds"]["median"], out["seconds"]["p95"]), (2, 2.0, 2.0))
        self.assertEqual((out["seconds"]["timeouts"]["attempts"], out["seconds"]["timeouts"]["p95"]), (1, 30.0))

    def test_no_cost_per_job_on_an_incomplete_or_mixed_basis(self):
        for rows, basis, why in (
                ([attempt("a1")], "estimate", "no_verified_jobs"),
                ([attempt("a1"), attempt("a2", cost_usd=None), receipt()], "estimate", "unknown_estimate"),
                ([attempt("a1"), attempt("a2", job=None), receipt()], "estimate", "unlinked_attempts"),
                ([attempt("a1"), receipt(), receipt(job="j2")], "estimate", "verified_job_without_attempts"),
                ([attempt("a1"), receipt()], "actual", "unknown_basis"),
                ([attempt("a1"), attempt("a2"), receipt(), charge("a1"), charge("a2", "subscription")], "actual",
                 "mixed_basis")):
            got = self.cost(lm.report([self.write(*rows)]), basis)
            self.assertIsNone(got["usd"], why)
            self.assertIn(why, got["unavailable"])

    def test_conflicts_bad_proof_and_bad_lines_are_left_out_and_located(self):
        p = self.write(attempt("a1"), attempt("a1", cost_usd=9.0), receipt(), receipt(ref="ref-2"),
                       receipt(job="j2", evidence="model_claim"), receipt(job="j3", evidence="exit_status"),
                       {"row": "attempt", "schema": 9}, "{" + SECRET, attempt("a2", step="/x " + SECRET),
                       tail='{"row": "att')
        out = lm.report([p])
        self.assertFalse(out["complete"])
        self.assertEqual((out["attempts"], out["jobs"]["verified"]), (1, 0))
        where = {k: [x["line"] for x in out["input"][k]] for k in ("conflicts", "rejected", "malformed",
                                                                  "torn_final_lines")}
        self.assertEqual(where, {"conflicts": [2, 4], "rejected": [5, 6, 7], "malformed": [8],
                                 "torn_final_lines": [10]})
        self.assertNotIn(SECRET, json.dumps(out))

    def test_legacy_rows_models_events_and_filters(self):
        old = {"at": "2026-01-01T00:00:00+0000", "step": "old", "cost_usd": 0.1, "billing": "subscription"}
        two = attempt("a1", models={"model-a": {"inputTokens": 1}, "model-b": {"inputTokens": 2}})
        event = {"row": "event", "schema": 1, "event_id": "v1", "event": "intervention", "category": "wrong-cut",
                 "source": "manual", "job_id": "j1"}
        p = self.write(old, old, two, receipt(), event)
        out = lm.report([p])
        self.assertEqual((out["attempts"], out["by_step"]["old"]["attempts"]), (3, 2))  # never merged by content
        self.assertEqual((out["by_actual_model"]["multiple"]["attempts"], out["seconds"]["n"]), (1, 1))
        self.assertEqual(out["per_model_usage"]["model-b"]["input"]["total"], 2)
        self.assertEqual(out["tokens"]["input"], {"total": None, "known_total": 1, "unknown": 2})
        self.assertEqual(out["billing"]["without_evidence"]["inferred_unverified"], {"subscription": 2, "unknown": 1})
        self.assertEqual(out["events"]["intervention"]["manual"], {"wrong-cut": 1})
        part = lm.report([p], job="j1")
        self.assertEqual(part["attempts"], 1)
        self.assertIn("filtered", self.cost(part)["unavailable"])

    def test_groups_hold_each_attempt_once_with_estimate_and_charge_apart(self):
        two = {"model-a": {"inputTokens": 1}, "model-b": {"inputTokens": 2}}
        named = {"task": "captions", "purpose": "draft", "skill_version": "v2", "cohort": "c1", "assignment": "arm-a",
                 "models": {"model-a": {}}}
        out = lm.report([self.write(attempt("a1", **named), attempt("a2", **named, outcome="timeout", error=True),
                                    attempt("a3", job=None, models=two, cost_usd=None),
                                    charge("a1"), charge("a2", "subscription"))])
        for name, value in (("task", "captions"), ("purpose", "draft"), ("job_id", "j1"), ("skill_version", "v2"),
                            ("cohort", "c1"), ("assignment", "arm-a")):
            groups = out[f"by_{name}"]
            self.assertEqual({k: g["attempts"] for k, g in groups.items()}, {value: 2, "unknown": 1}, name)
            self.assertEqual((groups[value]["cost_usd_estimate"]["total"], groups[value]["failed"]), (2.0, 1))
            self.assertIsNone(groups["unknown"]["cost_usd_estimate"]["total"])
            self.assertNotIn("cost_per_verified_job", groups[value])
        billed = out["by_task"]["captions"]["billing"]
        self.assertEqual(billed["actual_usd"], {"total": None, "known_total": 0.5, "unknown": 1})
        self.assertEqual((billed["actual_attempts"], billed["subscription_attempts"]), (1, 1))
        self.assertIsNone(out["by_task"]["unknown"]["billing"]["actual_usd"]["known_total"])
        self.assertEqual([(g["task"], g["model"], g["skill_version"], g["attempts"])
                          for g in out["by_task_model_skill"]],
                         [("captions", "model-a", "v2", 2), ("unknown", "multiple", "unknown", 1)])

    def test_a_cost_that_contradicts_its_basis_is_rejected(self):
        unlabelled = attempt("a6")
        del unlabelled["cost_basis"]
        legacy = {"at": "2026-01-01T00:00:00+0000", "step": "old", "cost_usd": 0.1, "cost_basis": "actual"}
        out = lm.report([self.write(attempt("a1"), attempt("a2", cost_basis="actual"),
                                    attempt("a3", cost_basis="subscription"), attempt("a4", cost_basis="unknown"),
                                    attempt("a5", cost_usd=None, cost_basis="cli_estimate"), unlabelled, legacy,
                                    receipt())])
        self.assertEqual([x["line"] for x in out["input"]["rejected"]], [2, 3, 4, 5, 6, 7])
        self.assertEqual((out["attempts"], out["cost_usd_estimate"]["total"], out["complete"]), (1, 1.0, False))
        self.assertIsNone(self.cost(out)["usd"])

    def test_recorded_rows_are_accepted_with_or_without_a_cost(self):
        self.call(done(json.dumps(reply())))
        self.call(done("boom", 1))
        out = lm.report([self.log])
        self.assertEqual((out["attempts"], out["input"]["rejected"]), (2, []))
        self.assertEqual(out["cost_usd_estimate"], {"total": None, "known_total": 0.2, "unknown": 1})

    def test_the_pending_edit_label_groups_apart_from_unclassified(self):
        at = datetime.now().strftime("%Y-%m-%dT%H:%M:%S%z")
        self.log.write_text("".join(json.dumps(
            {"row": "attempt", "schema": 2, "attempt_id": f"a{n}", "at": at, "step": "script", "task": task,
             "models": {"model-a": {}}, "input": n, "cache_write": 0, "cache_read": 0, "output": 0, "cost_usd": None,
             "cost_basis": "unknown", "seconds": 1, "outcome": "ok", "error": False}) + "\n"
            for n, task in enumerate(("edit-direction", "edit-direction", "something-else"), 1)))
        day = at[:10]
        got = lm.usage_groups(self.log, day, day)["today"]
        self.assertEqual([(g["task"], g["attempts"], g["tokens"]) for g in got],
                         [("Pending talking-head edit direction", 2, 3), ("Unclassified", 1, 3)])
        self.assertEqual(sorted(lm.report([self.log])["by_task"]), ["edit-direction", "something-else"])

    def test_cli_reads_only_the_named_files_and_rejects_a_repeat(self):
        p = self.write(attempt("a1"), receipt())
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(lm.main([str(p)]), 0)
            self.assertEqual(lm.main([str(p), str(self.dir / "." / "m.jsonl")]), 2)
        self.assertEqual(json.loads(out.getvalue())["jobs"]["cost_per_verified_job"]["estimate"]["usd"], 1.0)
        self.assertEqual(sorted(x.name for x in self.dir.iterdir()), ["m.jsonl"])

    def test_import_reads_and_writes_nothing(self):
        import importlib
        no = AssertionError("file access on import")
        with mock.patch.dict(sys.modules), mock.patch("builtins.open", side_effect=no), \
                mock.patch.object(Path, "read_bytes", side_effect=no), \
                mock.patch.object(Path, "read_text", side_effect=no), \
                mock.patch.object(Path, "write_text", side_effect=no):
            sys.modules.pop("learning_metrics")
            importlib.import_module("learning_metrics")


if __name__ == "__main__":
    unittest.main()
