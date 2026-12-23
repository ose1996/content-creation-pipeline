"""OF-007 v1, offline: automatic upload and scheduling (production_review.automatic_release), through the real path
(publish → shared-account final sign-off → sync → release_package → metricool_auto) on a synthetic profile. The Claude
Code CLI is never run: the read is test_supervised's stand-in, and the write stand-in plays the CLI's part of the
permission flow by running production's own one-use PreToolUse hook script on each tool call it is asked to make (the
hook is also run once as a real `python -I -B` process). Drive is a stand-in rclone; Metricool is an in-memory list.

  python3 -B tests/test_metricool_auto.py --counts    prints each scenario's counters as JSON, then exits
"""
import contextlib
import copy
import hashlib
import io
import json
import os
import runpy
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_production_activation as tpa  # noqa: E402
import test_production_release as tpr  # noqa: E402
import test_supervised as ts  # noqa: E402  (module only: its test classes aren't collected here)
import common  # noqa: E402
import metricool_auto as ma  # noqa: E402
import release  # noqa: E402
import supervised  # noqa: E402
from test_release import evidence  # noqa: E402

COPY_ID = "C" * 28  # the Drive copy's own file ID (the original's is "D" * 30)
PLANNER_URL = "https://app.metricool.com/planner"


def run_hook(command: str, payload) -> tuple[int, dict | None]:
    """The CLI's part of a PreToolUse hook, in process: the configured command's script run with its own arguments,
    the tool call on standard input; (exit status, its JSON answer)."""
    argv = shlex.split(command)
    assert argv[1:3] == ["-I", "-B"], argv  # isolated: nothing of production's environment or folders
    out, code = io.StringIO(), 0
    with mock.patch.object(sys, "argv", argv[3:]), mock.patch.object(sys, "stdin", io.StringIO(
            payload if isinstance(payload, str) else json.dumps(payload))), contextlib.redirect_stdout(out):
        try:
            runpy.run_path(argv[3], run_name="__main__")
        except SystemExit as e:
            code = e.code or 0
    try:
        return code, json.loads(out.getvalue())
    except ValueError:
        return code, None


def allowed(code, said) -> bool:
    return code == 0 and isinstance(said, dict) and said["hookSpecificOutput"]["permissionDecision"] == "allow"


class Writer:
    """Stands in for the isolated createScheduledPost call: the CLI's own events, with each tool call it makes first put
    to the configured PreToolUse hook (as the CLI does in dontAsk mode with no allow rule: only the hook can allow).
    Knobs: mutate (what the model sends instead), twice (it calls again), raise_, error (Metricool answers an error)."""

    def __init__(self, case):
        self.case, self.calls, self.decisions = case, [], []
        self.mutate, self.twice, self.raise_, self.error, self.tools = None, False, None, False, [ma.WRITE_TOOL]

    def __call__(self, cmd, prompt, timeout, cwd):
        sets = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())
        self.calls.append({"cmd": list(cmd), "prompt": prompt, "cwd": cwd, "cwd_files": os.listdir(cwd),
                           "settings": sets, "mcp": json.loads(Path(cmd[cmd.index("--mcp-config") + 1]).read_text())})
        if self.raise_:
            raise self.raise_
        args = json.loads(prompt.split("character for character:\n")[1].split("\n")[0])  # what the model was told
        sent = self.mutate(copy.deepcopy(args)) if self.mutate else args
        hook = sets["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        ev = [{"type": "system", "subtype": "init", "tools": self.tools, "permissionMode": "dontAsk",
               "mcp_servers": [{"name": "metricool", "status": "connected"}]}]
        for i in range(2 if self.twice else 1):
            code, said = run_hook(hook, {"tool_name": ma.WRITE_TOOL, "tool_input": sent, "hook_event_name": "PreToolUse"})
            ok = allowed(code, said)
            self.decisions.append(ok)
            if ok and not self.error:
                self.case.created(sent)
            body = ({"type": "tool_result", "tool_use_id": f"w{i}", "is_error": True, "content": "denied"} if not ok else
                    {"type": "tool_result", "tool_use_id": f"w{i}", "is_error": self.error,
                     "content": [{"type": "text", "text": "error" if self.error else json.dumps({"plannerUrl": PLANNER_URL})}]})
            ev += [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"w{i}", "name": ma.WRITE_TOOL,
                                                                   "input": sent}]}},
                   {"type": "user", "message": {"content": [body]}}]
        ev += [{"type": "assistant", "message": {"content": [{"type": "text", "text": "DONE, it's scheduled."}]}},
               {"type": "result", "usage": {"input_tokens": 10, "output_tokens": 1}}]
        return 0, "\n".join(json.dumps(e) for e in ev)


class Auto(ts.Supervised):
    """The OseFit shape: supervised mode, package writes off, delegated final sign-off on the shared account, and
    automatic release pinned to this profile. A fresh package is made with it on."""

    def setUp(self):
        super().setUp()
        self.w.cfg["production_review"].update(
            identities={"creator": tpr.DOT_ID, "reviewer": tpr.DOT_ID}, package_writes=False,
            delegated_final_signoff=True, delegated_final_signoff_profile=self.w.cfg["name"],
            automatic_release=True, automatic_release_profile=self.w.cfg["name"])
        self.writer, self.shas, self.drive_fail = Writer(self), {}, None
        self.during_copy = self.during_send = None  # run once: while Drive copies, while Metricool makes the first entry
        self.cli.posts = []
        tpa.start(self, [mock.patch.object(ma, "spawn", self.writer),
                         mock.patch.object(release, "media_sha256", lambda url, cache: self.shas.get(url))])

    def sh(self, cmd, **kw):
        """Drive as before, plus the copy: copyto into the automatic release folder, its stat and its link only."""
        if Path(cmd[0]).name == "rclone" and (cmd[1] in ("copyto", "link") or cmd[1:3] == ["lsjson", "--stat"]):
            self.shell.append(cmd)
            if cmd[1] == "copyto" and self.during_copy:
                self.during_copy()
            if self.drive_fail and self.drive_fail[0] == cmd[1]:
                if isinstance(self.drive_fail[1], BaseException):
                    raise self.drive_fail[1]
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")
            dst = cmd[-1]
            assert dst.startswith(f"remote:{ma.FOLDER}/") and Path(dst).name == self.pk["file"], cmd
            out = {"copyto": "", "link": f"https://drive.google.com/open?id={COPY_ID}",
                   "lsjson": json.dumps({"ID": COPY_ID, "Name": self.pk["file"], "IsDir": False})}[cmd[1]]
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return super().sh(cmd, **kw)

    def created(self, args):
        """Metricool makes the entry exactly as asked (its own copy of the video, hashed as the Drive copy's bytes)."""
        info = json.loads(args["info"])
        net = info["providers"][0]["network"]
        uuid = f"auto-{net}-{len(self.cli.posts)}"
        url = f"https://static.metricool.com/{uuid}.mp4"
        assert info["media"] == [f"https://drive.google.com/file/d/{COPY_ID}/view"], info["media"]
        self.shas[url] = getattr(self, "media_sha", None) or hashlib.sha256((self.ready / self.pk["file"]).read_bytes()).hexdigest()
        self.cli.posts.append({"uuid": uuid, "id": 9, "publicationDate": info["publicationDate"], "draft": info["draft"],
                               "autoPublish": info["autoPublish"], "providers": [{"network": net, "status": "PENDING"}],
                               "text": info["text"], "media": [url],
                               **{k: info[k] for k in ("tiktokData", "youtubeData") if k in info}})
        if self.during_send:
            act, self.during_send = self.during_send, None
            act()

    def go(self) -> dict:
        self.pk = self.packaged()
        self.sign(self.pk, user=tpr.tpc.DOT)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        return self.pk

    def copies(self) -> list:
        return [c for c in self.shell if Path(c[0]).name == "rclone" and c[1] == "copyto"]

    def links(self) -> list:
        return [c for c in self.shell if Path(c[0]).name == "rclone" and c[1] == "link"]

    def manual(self) -> list:
        return [r for r in self.log("Blocked") if r["entry"].startswith("Automatic release stopped")]

    def nothing_more(self, rounds=2):
        """Later syncs: no read, write, copy, model or Notion write, and no new row."""
        n = (len(self.cli.calls), len(self.writer.calls), len(self.shell_writes()), len(self.w.outbox()))
        for _ in range(rounds):
            self.turn(self.sync)
            self.assertEqual(self.w.model.calls, [])
        self.assertEqual((len(self.cli.calls), len(self.writer.calls), len(self.shell_writes()), len(self.w.outbox())), n)

    def shell_writes(self) -> list:
        return [c for c in self.shell if Path(c[0]).name == "rclone" and c[1] in ("copyto", "link")]

    def counts(self) -> dict:
        st, meta = self.row()
        return {"reads": len(self.cli.calls), "writes": len(self.writer.calls), "allowed": sum(self.writer.decisions),
                "denied": self.writer.decisions.count(False), "entries": len(self.cli.posts), "drive_copies": len(self.copies()),
                "links": len(self.links()), "state": st, "release": tpa.last_release(meta), "log_rows": len(self.w.outbox()),
                "manual_reports": len(self.manual()), "handoffs": len(self.handoffs()), "model_calls": len(self.w.model.calls)}

    def private_nowhere(self):
        said = json.dumps([self.w.outbox(), self.row()[1]])
        for x in (COPY_ID, "drive.google.com/open", "static.metricool.com", PLANNER_URL):
            self.assertNotIn(x, said)


class Success(Auto):
    def test_a_fresh_signed_package_is_copied_scheduled_verified_once(self):
        pk = self.go()
        self.assertEqual(pk["release"], common.AUTOMATIC)
        self.assertIn(release.AUTO_WORDING, self.w.notion.lines(self.pid))
        d12 = pk["digest"][:12]
        self.assertEqual(release.release_line(self.w.cfg, pk),
                         f"Dot authorizes automatic release of package {d12} for Ose on the shared Notion account")
        self.turn(self.sync)
        st, meta = self.row()
        self.assertEqual((st, tpa.last_release(meta)), ("scheduled", "scheduled"))
        # one strict read first, then per platform one right before its send and one read back
        self.assertEqual(len(self.cli.calls), 5)
        self.assertEqual((len(self.writer.calls), self.writer.decisions), (2, [True, True]))
        self.assertEqual(sorted(meta["metricool"]), ["tiktok", "youtube"])
        self.assertEqual({n: e["uuid"] for n, e in meta["metricool"].items()},
                         {"tiktok": "auto-tiktok-0", "youtube": "auto-youtube-1"})
        self.assertEqual(meta["package_report"]["state"], "scheduled")
        self.assertEqual(len(self.log("Scheduled")), 1)
        self.assertEqual((self.handoffs(), self.manual()), ([], []))
        self.nothing_reached_the_planner()  # never the package adapter
        self.assertEqual(self.w.model.calls, [])
        # Drive: one server-side copy into a fresh folder, and only that copy shared, never the original
        self.assertEqual(len(self.copies()), 1)
        src, dst = self.copies()[0][2:]
        self.assertTrue(src.endswith(f"Ready/{pk['file']}") and dst.startswith(f"remote:{ma.FOLDER}/"))
        self.assertEqual([c[2] for c in self.links()], [dst])
        for e in self.cli.posts:  # exactly what was approved, queued at the slot
            self.assertEqual((e["draft"], e["autoPublish"], e["publicationDate"]),
                             (False, True, {"dateTime": "2099-01-02T18:00:00", "timezone": "America/New_York"}))
        self.assertEqual(self.cli.posts[0]["text"], pk["copy"]["tiktok"]["text"])
        self.assertEqual(self.cli.posts[1]["youtubeData"]["tags"], pk["copy"]["youtube"]["tags"])
        self.private_nowhere()
        self.nothing_more()

    def test_the_write_is_isolated_and_fail_closed(self):
        self.go()
        self.turn(self.sync)
        c = self.writer.calls[0]
        cmd = c["cmd"]
        self.assertNotIn("--allowedTools", cmd)  # nothing is allowed up front: only the hook can allow
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "project,local")
        self.assertIn("--strict-mcp-config", cmd)
        denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
        for t in ("updateScheduledPost", "deleteScheduledPost", "getScheduledPosts", "createScheduledPostForReview"):
            self.assertIn(f"mcp__metricool__{t}", denied)
        self.assertNotIn(ma.WRITE_TOOL, denied)
        self.assertFalse([x for x in cmd if "dangerously" in x or "bypass" in x])
        self.assertEqual(c["mcp"], {"mcpServers": {"metricool": dict(supervised.PINNED)}})
        self.assertEqual(c["settings"]["permissions"], {"defaultMode": "dontAsk", "deny": list(ma.DENIED)})
        self.assertNotIn("allow", c["settings"]["permissions"])
        self.assertEqual(c["cwd_files"], [])  # an empty folder: no project settings to load
        self.assertFalse(Path(c["cwd"]).exists())  # cleaned up
        for private in (self.pk["drive_id"], self.pk["sha256"], self.pk["md5"], tpa.SECRET):
            self.assertNotIn(private, c["prompt"])


class EvidenceAtShare(Auto):
    """With the locker-room rule on, the pass is asked again between the copy's readback and its link."""

    def ready_with_evidence(self):
        pk = self.go()
        self.w.cfg.setdefault("broll", {})["locker_room_exclusion"] = True
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        meta = json.loads(con.execute("select meta from drafts where source_id = ?", (self.key,)).fetchone()[0] or "{}")
        meta.update(expected_s=3.0, version=pk["version"])
        con.execute("update drafts set meta = ? where source_id = ?", (json.dumps(meta), self.key))
        con.commit()
        con.close()
        return evidence(self.w.cfg["data"], self.key, pk["version"], pk["sha256"])

    def test_a_current_pass_is_shared(self):
        self.ready_with_evidence()
        self.turn(self.sync)
        self.assertEqual((len(self.copies()), len(self.links()), len(self.cli.posts)), (1, 1, 2))

    def test_a_pass_withdrawn_during_the_copy_readback_is_never_shared(self):
        saved = self.ready_with_evidence()
        real = self.sh

        def withdraws(cmd, **kw):
            done = real(cmd, **kw)
            if cmd[1:3] == ["lsjson", "--stat"]:
                saved.unlink()
            return done
        with mock.patch("subprocess.run", withdraws):
            self.turn(self.sync)
        self.assertEqual((len(self.copies()), self.links(), self.writer.calls, self.cli.posts), (1, [], [], []))
        self.assertIn("isn't shared by link", self.manual()[0]["details"])
        self.assertIn("playback check", self.manual()[0]["details"])


class Refused(Auto):
    def assert_manual_once(self, *words):
        st, meta = self.row()
        self.assertNotEqual(st, "scheduled")
        self.assertEqual(tpa.last_release(meta), "manual")
        m = self.manual()
        self.assertEqual(len(m), 1)
        for w in words:
            self.assertIn(w, m[0]["details"])
        self.assertIn("never retries", m[0]["details"])
        self.assertEqual(self.log("Scheduled"), [])
        self.private_nowhere()
        self.nothing_more()

    def test_arguments_changed_by_the_model_are_denied_and_nothing_is_sent(self):
        for name, change in (("queued as a draft", lambda a: {**a, "info": a["info"].replace('"draft": false', '"draft": true')}),
                             ("another time", lambda a: {**a, "date": "2099-01-02T19:00:00-05:00"}),
                             ("another brand", lambda a: {**a, "blogId": "2"}),
                             ("brand as a number", lambda a: {**a, "blogId": 1}),
                             ("an extra argument", lambda a: {**a, "extra": True})):
            with self.subTest(name):
                self.setUp_again()
                self.go()
                self.writer.mutate = change
                self.turn(self.sync)
                self.assertEqual((self.writer.decisions, self.cli.posts), ([False], []))
                self.assertEqual(len(self.writer.calls), 1)  # nothing for the second platform
                self.assertEqual(self.row()[1]["package_report"]["networks"]["tiktok"]["state"], "not sent")
                self.assert_manual_once("tiktok: the call wasn't allowed, so nothing was sent")

    def test_a_second_call_is_denied_and_the_outcome_held(self):
        self.go()
        self.writer.twice = True
        self.turn(self.sync)
        self.assertEqual(self.writer.decisions, [True, False])  # one use only
        self.assertEqual(len(self.cli.posts), 1)
        self.assert_manual_once("isn't exactly one call with these arguments that succeeded")

    def test_another_tool_on_offer_is_not_a_clean_session(self):
        self.go()
        self.writer.tools = [ma.WRITE_TOOL, "mcp__metricool__updateScheduledPost"]
        self.turn(self.sync)
        self.assert_manual_once("didn't end cleanly as scoped")

    def test_a_wrong_asset_in_the_planner_is_never_success(self):
        self.go()
        self.media_sha = "0" * 64
        self.turn(self.sync)
        self.assertEqual(len(self.writer.calls), 1)
        self.assertEqual(self.row()[1]["package_report"]["networks"]["tiktok"]["state"], "unknown")
        self.assertNotIn("metricool", self.row()[1])
        self.assert_manual_once("not byte-identical", "Already in Metricool: tiktok (unknown)")

    def test_a_timeout_is_held_and_never_retried(self):
        self.go()
        self.writer.raise_ = subprocess.TimeoutExpired("claude", 1)
        self.turn(self.sync)
        self.assertEqual(len(self.writer.calls), 1)
        self.writer.raise_ = None
        self.assert_manual_once("took too long, and may have been made")
        self.assertEqual(len(self.writer.calls), 1)

    def test_an_error_answer_after_the_call_was_allowed_is_unknown(self):
        self.go()
        self.writer.error = True
        self.turn(self.sync)
        self.assert_manual_once("tiktok (unknown)")

    def test_a_conflict_in_the_planner_stops_before_anything_is_copied_or_sent(self):
        for name, post in (("queued near the time", ts.raw_post("n1", "tiktok", "2099-01-02T17:30:00", False)),
                           ("a draft with this copy", None),
                           ("unclear", {"uuid": "odd", "providers": [{"network": "youtube", "status": "PENDING"}],
                                        "publicationDate": {"dateTime": "2099-01-02T18:30:00"}})):
            with self.subTest(name):
                self.setUp_again()
                pk = self.go()
                self.cli.posts.append(post or ts.raw_post("d1", "tiktok", "2099-01-05T12:00:00", True,
                                                          pk["copy"]["tiktok"]["text"]))
                self.turn(self.sync)
                self.assertEqual((len(self.writer.calls), self.copies()), (0, []))
                self.assert_manual_once("already has entries", "Nothing was scheduled in Metricool")

    def test_a_drive_copy_that_fails_sends_nothing(self):
        for step in ("copyto", "lsjson", "link"):
            with self.subTest(step):
                self.setUp_again()
                self.go()
                self.drive_fail = (step, None)
                self.turn(self.sync)
                self.assertEqual(self.writer.calls, [])
                self.assert_manual_once("Drive copy", "Nothing was scheduled in Metricool")

    def test_unauthorized_changes_during_the_release_stop_it(self):
        for name, change in (("release line taken back", lambda: self.revoke(release.release_line(self.w.cfg, self.pk))),
                             ("decision changed", lambda: self.w.notion.set(self.pid, "Publish decision", "Hold")),
                             ("local file changed", lambda: Path(self.local_file()).write_bytes(b"other"))):
            with self.subTest(name):
                self.setUp_again()
                self.go()
                self.cli.on_call = change  # during the first strict read
                self.turn(self.sync)
                self.assertEqual((self.writer.calls, self.copies()), ([], []))
                st, meta = self.row()
                self.assertEqual(tpa.last_release(meta), "manual")
                self.assertIn("after the planner read, this no longer holds", self.manual()[0]["details"])

    def test_a_change_between_platforms_stops_the_second(self):
        # reads: 1 first, 2 right before tiktok's send, 3 tiktok's read back, 4 right before youtube's send
        for at in (3, 4):  # 4: during that slow read itself, so only the checks made after it can catch it
            with self.subTest(read=at):
                self.setUp_again()
                self.go()
                n = [0]

                def on_read(at=at):
                    n[0] += 1
                    if n[0] == at:  # the sign-off is then taken back
                        self.revoke(release.release_line(self.w.cfg, self.pk))
                self.cli.on_call = on_read
                self.turn(self.sync)
                self.assertEqual(len(self.writer.calls), 1)
                meta = self.row()[1]
                self.assertEqual(meta["package_report"]["networks"],
                                 {"tiktok": {"state": "queued", "next_step": "human_check"},
                                  "youtube": {"state": "not sent", "next_step": "human_check"}})
                self.assertEqual(meta["metricool"]["tiktok"]["uuid"], "auto-tiktok-0")
                self.assertIn("youtube: right before scheduling it, this no longer holds", self.manual()[0]["details"])

    def test_a_duplicate_that_appears_during_the_upload_is_never_sent(self):
        for name, post in (("a draft with tiktok's copy", lambda pk: ts.raw_post(
                                "dup1", "tiktok", "2099-01-05T12:00:00", True, pk["copy"]["tiktok"]["text"])),
                           ("youtube's copy queued elsewhere", lambda pk: ts.raw_post(
                                "dup2", "youtube", "2099-01-03T09:00:00", False, pk["copy"]["youtube"]["description"])),
                           ("queued near the time", lambda pk: ts.raw_post("n2", "youtube", "2099-01-02T18:30:00", False))):
            with self.subTest(name):
                self.setUp_again()
                pk = self.go()
                self.during_copy = lambda: self.cli.posts.append(post(pk))
                self.turn(self.sync)
                self.assertEqual((len(self.copies()), self.writer.calls), (1, []))  # after the upload, nothing sent
                self.assertEqual([p["uuid"] for p in self.cli.posts], [post(pk)["uuid"]])
                self.assertEqual(self.row()[1]["package_report"]["networks"]["tiktok"]["state"], "not sent")
                self.assert_manual_once("tiktok: right before scheduling it, the planner already has entries",
                                        "Nothing was scheduled in Metricool")

    def test_a_duplicate_that_appears_during_the_first_send_is_never_sent(self):
        for name, post, words in (
                ("youtube's copy", lambda pk: ts.raw_post(
                    "dup3", "youtube", "2099-01-03T09:00:00", True, pk["copy"]["youtube"]["description"]),
                 "youtube: right before scheduling it, the planner already has entries"),
                ("another queued near the time on the platform just sent", lambda pk: ts.raw_post(
                    "n3", "tiktok", "2099-01-02T18:45:00", False),
                 "youtube: right before scheduling it, the planner already has entries"),
                ("a second entry with the copy just sent", lambda pk: ts.raw_post(
                    "dup4", "tiktok", "2099-01-02T18:00:00", False, pk["copy"]["tiktok"]["text"]),
                 "2 entries with its copy or title read back")):
            with self.subTest(name):
                self.setUp_again()
                pk = self.go()
                self.during_send = lambda: self.cli.posts.append(post(pk))
                self.turn(self.sync)
                self.assertEqual(len(self.writer.calls), 1)  # the second platform is never sent
                self.assertEqual([p["uuid"] for p in self.cli.posts if p["uuid"].startswith("auto-")], ["auto-tiktok-0"])
                self.assertEqual(self.row()[1]["package_report"]["networks"]["youtube"]["state"], "not sent")
                self.assert_manual_once(words)

    def test_an_interrupted_release_is_never_resumed(self):
        self.go()
        self.drive_fail = ("copyto", ts.Crash())
        with self.assertRaises(ts.Crash):
            self.turn(self.sync)
        self.drive_fail = None
        self.turn(self.sync)
        self.assertEqual((len(self.copies()), self.writer.calls), (1, []))
        self.assertIn("has no recorded end (interrupted, or still under way; last step: copying)",
                      self.manual()[0]["details"])
        self.nothing_more()


class Excluded(Auto):
    def test_a_creator_only_profile_makes_no_automatic_package(self):
        self.w.cfg["production_review"]["delegated_final_signoff"] = False  # automatic_release still true
        self.assertFalse(common.automatic_on(self.w.cfg))
        self.fill()
        self.turn(self.publish)
        pk = self.row()[1].get("package")
        self.assertTrue(pk is None or "release" not in pk, pk)
        if pk:
            self.sign(pk)
            self.w.notion.set(self.pid, "Publish decision", "Schedule")
            self.turn(self.sync)
        self.assertEqual((self.writer.calls, self.copies()), ([], []))
        self.assertNotEqual(self.row()[0], "scheduled")

    def test_a_creator_only_package_is_never_released_automatically(self):
        pk = self.go()
        bare = {k: v for k, v in pk.items() if k not in ("signoff", "digest")}
        bare["digest"] = common.digest(bare)
        self.assertEqual(ma.signoff_problem(self.w.cfg, bare), ma.CREATOR_ONLY)
        self.put_meta(package=bare)
        self.sign(bare)
        self.turn(self.sync)
        self.assertEqual((self.writer.calls, self.copies()), ([], []))
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertEqual(self.manual(), [])  # nothing was claimed

    def test_an_older_package_is_never_released_automatically(self):
        self.w.cfg["production_review"]["automatic_release"] = False
        pk = self.packaged()
        self.assertNotIn("release", pk)
        self.sign(pk, user=tpr.tpc.DOT)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.w.cfg["production_review"]["automatic_release"] = True
        self.turn(self.sync)
        self.assertEqual((self.writer.calls, self.copies(), self.handoffs()), ([], [], []))
        self.assertIn(release.MODE_CHANGED, json.dumps(self.log("Held")))
        self.turn(self.publish)  # a new package for the automatic release, to be signed off afresh
        self.assertEqual(self.row()[1]["package"]["release"], common.AUTOMATIC)
        self.assertEqual(self.writer.calls, [])

    def test_a_post_with_an_earlier_hand_off_or_release_is_left_for_a_person(self):
        for name, prior in (("a hand-off", {"supervised": {"state": "withdrawn", "code": "H-1"}}),
                            ("an earlier release", {"release": {"Schedule|x": {"state": "supervised", "nets": {}}}})):
            with self.subTest(name):
                self.setUp_again()
                self.go()
                self.put_meta(**prior)
                self.turn(self.sync)
                self.assertEqual((self.cli.calls, self.writer.calls, self.copies()), ([], [], []))
                self.assertIn("releases nothing for it automatically", json.dumps(self.log("Held")))

    def test_without_the_pinned_server_nothing_is_claimed(self):
        self.go()
        self.servers = {"metricool": {"type": "http", "url": "https://elsewhere.example/mcp"}}
        self.turn(self.sync)
        self.assertEqual((self.cli.calls, self.writer.calls, self.copies()), ([], [], []))
        self.assertEqual(tpa.last_release(self.row()[1]), "dependency")
        self.servers = {"metricool": dict(supervised.PINNED)}
        self.turn(self.sync)  # nothing was claimed: it goes once the server is the pinned one
        self.assertEqual(self.row()[0], "scheduled")


class Flags(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, ignore_errors=True))
        tpa.start(self, tpa.guards() + tpa.stub_tools(self.d))
        self.cfg = tpa.ready_profile(self.d)
        self.cfg["production_review"].update(package_writes=False, supervised_mcp=True, automatic_release=True,
                                             automatic_release_profile="synthetic", delegated_final_signoff=True,
                                             delegated_final_signoff_profile="synthetic",
                                             identities={"creator": tpr.DOT_ID, "reviewer": tpr.DOT_ID})

    def test_on_only_when_set_consistently(self):
        self.assertEqual((common.automatic_problems(self.cfg), common.readiness(self.cfg)), ([], []))
        self.assertEqual(common.release_mode(self.cfg), common.AUTOMATIC)
        self.assertIn("automatic release: on", common.readiness_report(self.cfg)[1])
        pr = self.cfg["production_review"]
        for name, change, want in (
                ("as text", lambda: pr.update(automatic_release="true"), "isn't true or false"),
                ("no pin", lambda: pr.pop("automatic_release_profile"), "doesn't name this profile"),
                ("another profile", lambda: pr.update(automatic_release_profile="other"), "doesn't name this profile"),
                ("supervised off", lambda: pr.update(supervised_mcp=False), "needs production_review.supervised_mcp true"),
                ("writes on", lambda: pr.update(package_writes=True), "package_writes set to false"),
                ("creator-only: delegation off", lambda: pr.update(delegated_final_signoff=False),
                 "needs production_review.delegated_final_signoff on"),
                ("creator-only: delegation absent", lambda: pr.pop("delegated_final_signoff"),
                 "needs production_review.delegated_final_signoff on"),
                ("delegation pinned elsewhere", lambda: pr.update(delegated_final_signoff_profile="other"),
                 "needs production_review.delegated_final_signoff on"),
                ("separate accounts", lambda: pr.update(identities={"creator": tpr.OSE_ID, "reviewer": tpr.DOT_ID}),
                 "needs production_review.delegated_final_signoff on")):
            with self.subTest(name):
                keep = copy.deepcopy(pr)
                change()
                self.assertFalse(common.automatic_on(self.cfg))
                self.assertIsNone(common.release_mode(self.cfg))
                self.assertTrue(any(want in w for w in common.readiness(self.cfg)), common.readiness(self.cfg))
                pr.clear()
                pr.update(keep)

    def test_the_package_must_carry_the_delegated_policy_exactly(self):
        pol = common.signoff_policy(self.cfg)
        self.assertEqual(pol["mode"], common.DELEGATED)
        self.assertIsNone(ma.signoff_problem(self.cfg, {"signoff": dict(pol)}))
        for name, pk in (("creator-only (none)", {}), ("not a mapping", {"signoff": "delegated"}),
                         ("another final signer", {"signoff": {**pol, "final": "someone else"}}),
                         ("another mode", {"signoff": {**pol, "mode": "creator"}})):
            with self.subTest(name):
                self.assertEqual(ma.signoff_problem(self.cfg, pk), ma.CREATOR_ONLY)
        self.cfg["production_review"]["delegated_final_signoff"] = False  # the profile itself creator-only now
        self.assertEqual(ma.signoff_problem(self.cfg, {"signoff": dict(pol)}), ma.CREATOR_ONLY)

    def test_defaults_are_unchanged(self):
        pr = self.cfg["production_review"]
        for value in (None, False):
            pr["automatic_release"] = value
            self.assertEqual((common.automatic_on(self.cfg), common.release_mode(self.cfg)), (False, None))
            self.assertEqual(common.automatic_problems(self.cfg), [])
            self.assertNotIn("automatic release:", common.readiness_report(self.cfg)[1] if value is None else "")
        self.assertFalse(common.REVIEW_DEFAULTS["automatic_release"])


class Judge(unittest.TestCase):
    ARGS = {"blogId": "1", "date": "2099-01-02T18:00:00-05:00", "info": "{}"}

    def events(self, tools=(ma.WRITE_TOOL,), error=False, uses=1, inp=None, text=PLANNER_URL):
        ev = [{"type": "system", "subtype": "init", "tools": list(tools), "permissionMode": "dontAsk",
               "mcp_servers": [{"name": "metricool", "status": "connected"}]}]
        for i in range(uses):
            ev += [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"u{i}", "name": ma.WRITE_TOOL,
                                                                   "input": inp or self.ARGS}]}},
                   {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"u{i}",
                                                             "is_error": error, "content": text}]}}]
        return ev

    def test_outcomes(self):
        j = lambda ev, used, code=0, ok=True: ma.judge(ev, ok, code, used, self.ARGS)[0]  # noqa: E731
        self.assertEqual(j(self.events(), True), "created")
        self.assertEqual(j(self.events(error=True), False), "not_sent")
        self.assertEqual(j(self.events(uses=0), False), "not_sent")
        self.assertEqual(j(self.events(), False), "unknown")  # a success the hook never allowed: uncontrolled
        self.assertEqual(j(self.events(error=True), False, ok=False), "unknown")
        self.assertEqual(j(self.events(error=True), False, code=1), "unknown")
        self.assertEqual(j(self.events(error=True), True), "unknown")
        self.assertEqual(j(self.events(uses=2), True), "unknown")
        self.assertEqual(j(self.events(inp={**self.ARGS, "date": "x"}), True), "unknown")
        self.assertEqual(j(self.events(text="ok"), True), "unknown")
        self.assertEqual(j(self.events(tools=(ma.WRITE_TOOL, "Bash")), True), "unknown")


class RealHook(unittest.TestCase):
    """The hook script as the CLI would start it: a real `python -I -B` process, nothing else."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.d, ignore_errors=True))
        self.args = {"blogId": "1", "date": "2099-01-02T18:00:00-05:00", "info": json.dumps({"text": "Ünïcode\nline"},
                                                                                            ensure_ascii=False)}
        (self.d / "hook.py").write_text(ma.HOOK)
        (self.d / "expect.json").write_text(json.dumps({"tool": ma.WRITE_TOOL, "input": self.args}, ensure_ascii=False),
                                            encoding="utf-8")
        (self.d / "token").write_text("t")
        self.cmd = ma.settings(self.d)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]

    def call(self, payload) -> tuple[int, str]:
        r = subprocess.run(self.cmd, shell=True, input=payload if isinstance(payload, str) else json.dumps(payload),
                           capture_output=True, text=True, timeout=30, cwd=self.d)
        return r.returncode, r.stdout

    def decision(self, payload):
        code, out = self.call(payload)
        return code, (json.loads(out)["hookSpecificOutput"]["permissionDecision"] if out.strip() else None)

    def test_exactly_once_and_only_exactly(self):
        self.assertEqual(self.decision({"tool_name": ma.WRITE_TOOL, "tool_input": {**self.args, "blogId": 1}}), (0, "deny"))
        self.assertEqual(self.decision({"tool_name": "mcp__metricool__updateScheduledPost", "tool_input": self.args}),
                         (0, "deny"))
        self.assertEqual(self.decision("not json"), (2, None))
        self.assertTrue((self.d / "token").exists())
        self.assertEqual(self.decision({"tool_name": ma.WRITE_TOOL, "tool_input": self.args}), (0, "allow"))
        self.assertEqual(((self.d / "token").exists(), (self.d / "used").exists()), (False, True))
        self.assertEqual(self.decision({"tool_name": ma.WRITE_TOOL, "tool_input": self.args}), (0, "deny"))

    def test_missing_expectation_blocks(self):
        (self.d / "expect.json").unlink()
        self.assertEqual(self.decision({"tool_name": ma.WRITE_TOOL, "tool_input": self.args}), (2, None))


def scenario_counts() -> dict:
    out = {}
    for name, cls, setup in (
            ("success, then two unchanged", Success, lambda t: (t.go(), t.turn(t.sync), t.turn(t.sync), t.turn(t.sync))),
            ("arguments changed by the model, then rerun", Refused,
             lambda t: (t.go(), setattr(t.writer, "mutate", lambda a: {**a, "blogId": "2"}), t.turn(t.sync), t.turn(t.sync))),
            ("timeout, then rerun", Refused,
             lambda t: (t.go(), setattr(t.writer, "raise_", subprocess.TimeoutExpired("claude", 1)), t.turn(t.sync),
                        setattr(t.writer, "raise_", None), t.turn(t.sync))),
            ("wrong asset", Refused, lambda t: (t.go(), setattr(t, "media_sha", "0" * 64), t.turn(t.sync))),
            ("conflict in the planner", Refused,
             lambda t: (t.go(), t.cli.posts.append(ts.raw_post("n1", "tiktok", "2099-01-02T17:30:00", False)),
                        t.turn(t.sync)))):
        t = cls(next(m for m in dir(cls) if m.startswith("test_")))
        t.setUp()
        try:
            setup(t)
            out[name] = t.counts()
        finally:
            t.doCleanups()
    return out


if __name__ == "__main__":
    if "--counts" in sys.argv:
        print(json.dumps(scenario_counts(), indent=1))
    else:
        unittest.main()
