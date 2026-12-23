"""Post copy is Dot's to write (production never proposes it), and every headless Claude call is recorded for the
status page. Fixtures only: no Claude, Notion or Metricool call is made."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import release  # noqa: E402
import script  # noqa: E402
import test_production_review as tpr  # noqa: E402

from test_release import Fixture, ReleaseTest, heading, para  # noqa: E402


class PreEditScriptsLeaveCopyToDot(unittest.TestCase):
    def test_scripts_no_longer_propose_copy(self):
        self.assertFalse(hasattr(script, "propose_captions"))
        src = Path(script.__file__).read_text()
        self.assertNotIn("propose_captions(", src)
        self.assertIn("writes the post copy; production doesn't.</b>", src)  # the reviewer, by name


class ReleaseReadsDotsCopyFromTheCard(ReleaseTest):
    """A scripted post whose script has no copy is released with the card's "Approved post copy" (Dot's)."""

    def setUp(self):
        super().setUp()
        self.con.execute("update scripts set plan = ?", (json.dumps({"copy": None}),))
        self.meta["networks"] = ["tiktok", "youtube"]
        from test_release import COPY
        lines = [heading("Approved post copy"), para("TikTok"), para(f"Title: {COPY['tiktok']['title']}"),
                 para(f"Caption: {COPY['tiktok']['text']}"), para("YouTube Shorts"),
                 para(f"Title: {COPY['youtube']['title']}"), para(f"Description: {COPY['youtube']['description']}")]
        self.copy_blocks = lines
        self.f.blocks = self.f.blocks + lines

    def test_card_copy_releases_it(self):
        r = self.run_release()
        self.assertEqual(r["state"], "scheduled", r["problems"])

    def test_no_copy_anywhere_holds_it(self):
        self.f.blocks = [b for b in self.f.blocks if b not in self.copy_blocks]
        self.blocked("no approved post copy")


class UsageIsRecorded(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "usage.jsonl"
        p = mock.patch.object(common, "USAGE_LOG", self.log)
        p.start()
        self.addCleanup(p.stop)

    def fake(self, reply):
        return mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(reply),
                                                                                    stderr=""))

    def test_a_call_records_tokens_and_cost_and_returns_the_text(self):
        reply = {"type": "result", "is_error": False, "result": "{\"ok\": 1}", "total_cost_usd": 0.15,
                 "usage": {"input_tokens": 2, "cache_creation_input_tokens": 18793, "cache_read_input_tokens": 12015,
                           "output_tokens": 4}}
        with self.fake(reply) as run:
            r = common.claude_cli(["claude", "-p", "--output-format", "text"], "hi", 30)
        self.assertEqual(run.call_args[0][0][:4], ["claude", "-p", "--output-format", "json"])
        self.assertEqual((r.returncode, r.stdout), (0, "{\"ok\": 1}"))
        rec = json.loads(self.log.read_text())
        self.assertEqual((rec["cost_usd"], rec["cache_write"], rec["cache_read"], rec["output"]), (0.15, 18793, 12015, 4))

    def test_non_json_output_is_passed_through_and_recorded_with_unknown_cost(self):
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stdout="boom", stderr="e")):
            r = common.claude_cli(["claude", "-p", "--output-format", "text"], "hi", 30)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (1, "boom", "e"))
        [line] = self.log.read_text().splitlines()
        rec = json.loads(line)
        self.assertEqual((rec["cost_usd"], rec["cost_basis"], rec["error"]), (None, "unknown", True))

    def test_summary_today_week_and_by_step(self):
        from datetime import datetime, timedelta
        now = datetime(2026, 12, 11, 20, 0)
        rows = [(now, "publish", 0.5, 1000), (now, "publish", 0.25, 500), (now, "script", 1.0, 3000),
                (now - timedelta(days=3), "script", 2.0, 9000), (now - timedelta(days=9), "script", 9.0, 1)]
        self.log.write_text("".join(json.dumps({"at": t.strftime("%Y-%m-%dT%H:%M:%S"), "step": s, "cost_usd": c,
                                                "input": n, "cache_write": 0, "cache_read": 0, "output": 0}) + "\n"
                                    for t, s, c, n in rows) + "not json\n")
        u = common.usage_summary(now.timestamp())
        whole = {"cost_unknown": 0, "tokens_unknown": 0, "complete": True}
        self.assertEqual(u["today"], {"calls": 3, "cost_usd": 1.75, "tokens": 4500, **whole})
        self.assertEqual(u["week"], {"calls": 4, "cost_usd": 3.75, "tokens": 13500, **whole})
        self.assertEqual(u["steps"]["publish"], {"calls": 2, "cost_usd": 0.75, "tokens": 1500, **whole})

    def test_an_unknown_cost_or_token_count_is_never_added_as_free(self):
        from datetime import datetime
        now = datetime(2026, 12, 11, 20, 0)
        at = now.strftime("%Y-%m-%dT%H:%M:%S")
        rows = [{"at": at, "step": "live", "cost_usd": 0.5, "input": 10, "cache_write": 0, "cache_read": 0, "output": 5},
                {"at": at, "step": "live", "cost_usd": None, "input": 7, "cache_write": None, "cache_read": 0, "output": 1},
                {"at": at, "step": "sync"}]  # a call that reported nothing at all
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        u = common.usage_summary(now.timestamp())
        self.assertEqual(u["today"], {"calls": 3, "cost_usd": 0.5, "tokens": 23, "cost_unknown": 2, "tokens_unknown": 2,
                                      "complete": False})
        self.assertEqual((u["steps"]["sync"]["cost_unknown"], u["steps"]["sync"]["complete"]), (1, False))

    def test_a_failed_or_timed_out_call_is_still_recorded_as_a_call(self):
        common.RUN.update(counts={}, model=[], clips=[], rates={})
        self.addCleanup(common.RUN.clear)
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("claude", 1)):
            with self.assertRaises(subprocess.TimeoutExpired):
                common.claude_cli(["claude", "-p"], "hi", 1)
        with mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1, stdout="boom", stderr="e")):
            common.claude_cli(["claude", "-p"], "hi", 30)
        u = common.model_use(common.RUN["model"], {})
        self.assertEqual((u["calls"], u["calls_failed"], u["tokens_status"], u["cost_usd_estimate"]),
                         (2, 2, "unavailable", None))


class CallsAreTrimmed(unittest.TestCase):
    """Each headless call gets only the tools its --allowedTools name (measured on Dec 11: 2-7x fewer tokens)."""
    LOCAL = {"metricool": {"type": "http", "url": "https://ai.metricool.com/mcp"},
             "tripo": {"type": "http", "url": "https://t", "oauth": {"x": 1}}}

    def flags(self, tools, env=None):
        cmd = ["claude", "-p", "--output-format", "json"] + (["--allowedTools", tools] if tools else [])
        with mock.patch.object(common, "user_mcp_servers", return_value=self.LOCAL), \
                mock.patch.dict("os.environ", env or {}, clear=False):
            return common.trim_flags(cmd)

    def opt(self, flags, name):
        return flags[flags.index(name) + 1] if name in flags else None

    def test_plain_question_gets_no_tools_and_no_servers(self):
        f = self.flags("")
        self.assertEqual(self.opt(f, "--tools"), "")
        self.assertEqual(json.loads(self.opt(f, "--mcp-config")), {"mcpServers": {}})
        self.assertIn("--strict-mcp-config", f)
        self.assertIn("--disable-slash-commands", f)

    def test_image_check_keeps_read_only(self):
        f = self.flags("Read")
        self.assertEqual(self.opt(f, "--tools"), "Read")
        self.assertEqual(json.loads(self.opt(f, "--mcp-config")), {"mcpServers": {}})

    def test_metricool_call_loads_only_metricool_with_on_demand_tools(self):
        f = self.flags("mcp__metricool__getScheduledPosts,mcp__metricool__updateScheduledPost")
        self.assertEqual(self.opt(f, "--tools"), "ToolSearch,Read")  # Read: large results come back as a file
        self.assertEqual(json.loads(self.opt(f, "--mcp-config")), {"mcpServers": {"metricool": self.LOCAL["metricool"]}})

    def test_notion_connector_call_keeps_all_servers(self):
        f = self.flags("mcp__claude_ai_Notion__notion-fetch,mcp__claude_ai_Notion__notion-update-page")
        self.assertEqual(self.opt(f, "--tools"), "ToolSearch,Read")
        self.assertNotIn("--strict-mcp-config", f)

    def test_unknown_server_is_not_cut_off(self):
        f = self.flags("mcp__someserver__do")
        self.assertNotIn("--strict-mcp-config", f)

    def test_off_switch_restores_full_calls(self):
        self.assertEqual(self.flags("", env={"WATCH_CLAUDE_FULL": "1"}), [])

    def test_allowed_tools_are_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(common, "USAGE_LOG", Path(tmp) / "usage.jsonl"), \
                mock.patch.object(common, "user_mcp_servers", return_value=self.LOCAL), \
                mock.patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout="x", stderr="")) as run:
            common.claude_cli(["claude", "-p", "--output-format", "text", "--allowedTools", "Read"], "hi", 30)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")


del ReleaseTest  # only the subclass runs here



def reading(**changed) -> dict:
    """A whole reading: nothing changed and nothing impossible, unless said."""
    if changed.pop("changes", False):
        return {"changed": True, "title": tpr.LIFT, "subtitle": None, "data_card_lines": None, "drop": [],
                "caption_fixes": [], "copy": None, "unsupported": [], **changed}
    return {"changed": False, "unsupported": [], **changed}


class HeldFullTake(tpr.Review):
    """A lift-only clip held after approval by a reading that didn't know what a full take renders gets one more."""

    def setUp(self):
        super().setUp()
        self.carded("L2")
        self.pid = self.w.card(tpr.LIFT)
        self.w.notion.comment(self.pid, "Keep the gym sound.")
        self.answer(reading(unsupported=["the whole recording"]))
        self.w.approve(self.pid, prop=False)
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (1, 0))
        self.turn()  # the block's own card update is read, so the saved record is up to date
        self.assertEqual(self.calls(), 0)
        self.key = self.plan(tpr.LIFT)["key"]
        self.answer(reading())

    def answer(self, value):
        self.w.model.say["reconcile"] = lambda p: value

    def calls(self):
        return self.w.model.calls.count("reconcile")

    def renders(self):
        return self.w.local.count("render")

    def cards(self) -> dict:
        return json.loads((self.w.cfg["data"] / "live-cards.json").read_text())

    def held_by_the_old_engine(self, **saved):
        st = self.cards()
        del st[self.key]["full_take_read"]
        st[self.key].update(saved)
        (self.w.cfg["data"] / "live-cards.json").write_text(json.dumps(st))
        # the old prompt didn't describe a full take, so its cached answer isn't an answer to the new one
        (self.w.cfg["data"] / "derived-cache.json").unlink(missing_ok=True)

    def test_an_unchanged_card_is_read_once_more_and_renders(self):
        self.held_by_the_old_engine()
        sig = self.cards()[self.key]["sig"]
        self.turn()
        self.assertEqual((self.calls(), self.renders(), self.plan(tpr.LIFT)["status"]), (1, 1, "rendered"))
        self.assertIn('"mode": "full_take"', self.w.model.prompts[0])
        self.assertIn("planned_duration_s", self.w.model.prompts[0])
        self.assertEqual(self.cards()[self.key]["sig"], sig)
        self.turn()
        self.assertEqual(self.calls(), 0)

    def test_still_unsupported_keeps_the_hold_and_costs_no_later_read(self):
        for answer in (reading(unsupported=["a slow motion ending"]), reading(drop=[9]),  # no scene to leave out
                       reading(caption_fixes=[{"scene": 1, "from": "a", "to": "b"}]), reading(full_take=False),
                       reading(changes=True, drop=[1]),
                       reading(changes=True, scene_times=[{"scene": 1, "start_at": 2.0}])):  # another range
            with self.subTest(answer=answer):
                self.held_by_the_old_engine()
                self.answer(answer)
                self.turn()
                if not self.calls():  # the last hold's card update was read first
                    self.turn()
                self.assertEqual((self.calls(), self.renders(), self.plan(tpr.LIFT)["status"]), (1, 0, "pending"))
                self.assertIn("full_take_read", self.cards()[self.key])
                self.turn()
                with mock.patch.object(script, "live_card", wraps=script.live_card) as read:
                    self.turn()
                self.assertEqual((self.calls(), read.call_count), (0, 0))

    def test_a_stale_record_is_brought_up_to_date_before_any_reading(self):
        self.held_by_the_old_engine(quick="stale")
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (0, 0))
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (1, 1))

    def test_a_failed_cut_off_or_malformed_answer_saves_nothing_and_holds(self):
        self.held_by_the_old_engine()
        for answer in (RuntimeError("the model is away"), {"note": "no verdict"}, {"changed": False},
                       {"changed": False, "unsupported": None}, {"changed": "no", "unsupported": []},
                       {"changed": True, "unsupported": []}, reading(changes=True, drop=None), reading(drop=[True]),
                       reading(caption_fixes=[{"scene": "1", "from": "a", "to": "b"}])):
            with self.subTest(answer=answer):
                self.answer(answer)
                self.turn()
                self.assertEqual((self.calls(), self.renders()), (1, 0))
                self.assertNotIn("full_take_read", self.cards()[self.key])
        self.answer(reading())
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (1, 1))

    def test_a_noted_change_becomes_a_new_version_and_is_not_rendered(self):
        self.held_by_the_old_engine()
        self.answer(reading(changes=True, title="Curls, Start To Finish"))
        self.turn()
        self.assertEqual((self.renders(), self.plan("Curls, Start To Finish")["version"]), (0, 2))

    def test_another_hold_or_a_rendered_clip_is_never_read_again(self):
        blocked = self.w.cfg["data"] / "blocked.json"
        was = blocked.read_text()
        self.held_by_the_old_engine()
        blocked.write_text(was.replace("Not rendered after approval", "Some other hold"))
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (0, 0))
        blocked.write_text(was)
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (1, 1))
        blocked.write_text(was)
        self.held_by_the_old_engine()
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (0, 0))

    def manifest(self) -> Path:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        path = con.execute("select manifest from sources where id = ?", (self.key.split("#")[0],)).fetchone()[0]
        con.close()
        return Path(path)

    def test_a_different_length_is_held_with_its_own_reason_and_no_reading(self):
        path = self.manifest()
        path.write_text(json.dumps(dict(json.loads(path.read_text()), duration_s=12.0)))
        self.held_by_the_old_engine()
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (0, 0))
        self.assertIn("length doesn't match", json.loads((self.w.cfg["data"] / "blocked.json").read_text())[self.key]["entry"])

    def test_a_missing_manifest_takes_the_trouble_path(self):
        self.manifest().unlink()
        self.held_by_the_old_engine()
        self.turn()
        self.assertEqual((self.calls(), self.renders()), (0, 0))
        self.assertIn("can't verify the clip", (self.w.cfg["data"] / "trouble.json").read_text())


if __name__ == "__main__":
    unittest.main()
