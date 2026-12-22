"""Post copy is Dot's to write (production never proposes it), and every headless Claude call is recorded for the
status page. Fixtures only: no Claude, Notion or Metricool call is made."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import common  # noqa: E402
import release  # noqa: E402
import script  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
