"""Engineering approvals (scope and deploy), from temporary stores, a throwaway Git checkout and synthetic plans only.
The page is a loopback server on a spare port; nothing is merged by the code under test."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import engineering_approvals as ea  # noqa: E402
import model_controls as mc  # noqa: E402
import owner_approvals as oa  # noqa: E402
import test_model_controls as tm  # noqa: E402
import test_owner_approvals as to  # noqa: E402

PLAN = "# Plan r1\n\nChange the example only. <script>alert(1)</script> Deploy it and spend money.\n"
SAID = {"synopsis": "Change the example", "limits": "Two files, offline"}


class Fixture(to.Fixture):
    def setUp(self):
        super().setUp()
        self.cfg["dashboard"]["engineering_approvals_enabled"] = True
        self.plans = self.repo / "workspace" / "approval-plans"
        self.plans.mkdir()
        self.plan("my-plan", PLAN)
        self.git("init", "-q", "-b", "main")
        self.write(".gitignore", "workspace/\n*.log\n")
        self.write("a.txt", "one\n")
        self.write("keep.txt", "keep\n")
        self.write("old/inner.txt", "inner\n")
        self.base = self.commit("base")
        self.git("checkout", "-q", "-b", "work")
        self.write("a.txt", "two\n")
        self.write("new/file.txt", "new\n")
        self.write("build.log", "built\n")
        shutil.rmtree(self.repo / "old")
        self.write("old", "now a file\n")
        self.git("add", "-f", "build.log")
        self.candidate = self.commit("candidate")
        self.git("checkout", "-q", "main")

    def git(self, *args):
        env = {"PATH": ea.GIT_PATH, "HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=self.repo,
                              env=env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def write(self, path, text):
        file = self.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        return file

    def plan(self, slug, text):
        file = self.plans / f"{slug}.md"
        file.write_text(text)
        os.chmod(file, 0o600)
        return file

    def init(self):
        super().init()
        oa.init("p", oa.verify_lead("p"), self.now, ea.BOOK)

    def lead(self):
        lead = oa.verify_lead("p")
        oa.record_lead("p", lead, self.now, ea.BOOK)
        return lead

    def scope(self, slug="my-plan", **over):
        digest = over.pop("digest", None) or ea.read_plan(slug)[0]
        fields = {**SAID, "reviewer_model": ea.PLAN_REVIEWER, "reviewer_session": "reviewer-0001",
                  "author_session": "author-0001", "verdict": "approve", "review_revision": "r1",
                  "review_digest": digest, **over}
        return ea.queue_scope("p", slug, self.lead(), fields, self.now)

    def deploy(self, **over):
        fields = {**SAID, "candidate": self.candidate, "base": self.base, "branch": "main", "checks": "3 tests passed",
                  "reviewer_model": "codex-reported", "reviewer_session": "reviewer-0002",
                  "author_session": "author-0001", "implementer_session": "implementer-1", "verdict": "approve",
                  "reviewer_engine": "codex",
                  "review_revision": over.get("candidate", self.candidate), **over}
        return ea.queue_deploy("p", self.lead(), fields, self.now)

    def approve(self, pid, choice="approved"):
        return oa.decide("p", pid, choice, lambda item: True, lambda: self.now, lambda: True, ea.BOOK)

    def show_id(self, pid):
        return ea.show("p", pid, self.lead(), lambda: self.now, lambda: True)

    def item(self, pid):
        return next(i for i in ea.listing("p", self.now) if i["id"] == pid)

    def state(self, pid):
        return self.item(pid)["state"]

    def held(self, pid, why):
        with self.assertRaisesRegex(mc.Unavailable, why):
            self.show_id(pid)

    def table(self, name):
        with contextlib.closing(sqlite3.connect(oa.store_path("p", ea.BOOK))) as con:
            return con.execute(f"select * from {name}").fetchall()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(ea.time, "time", lambda: self.now):
            code = ea.main([args[0], "p", *args[1:]])
        return code, out.getvalue(), err.getvalue()


class Store(Fixture):
    def setUp(self):
        super().setUp()
        mc.init("p")
        self.init()

    def test_a_separate_private_append_only_store_that_use_never_creates(self):
        path = oa.store_path("p", ea.BOOK)
        self.assertNotEqual(path, oa.store_path("p"))
        self.assertEqual((path.stat().st_mode & 0o777, path.parent.stat().st_mode & 0o777), (0o600, 0o700))
        skills = oa.store_path("p").read_bytes()
        pid = self.scope()["id"]
        self.approve(pid)
        self.assertEqual(oa.store_path("p").read_bytes(), skills)
        with contextlib.closing(sqlite3.connect(path)) as con:
            self.assertEqual(con.execute("pragma journal_mode").fetchone()[0], "delete")
            for sql in ("delete from receipts", "update plans set body = 'x'", "update proposals set revision = 'x'"):
                with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                    con.execute(sql)
        before = path.read_bytes()
        ea.listing("p", self.now), ea.summary(self.cfg, self.now)
        self.assertEqual(path.read_bytes(), before)
        shutil.copy(oa.store_path("p"), path)  # the skill store is not an engineering store
        with self.assertRaises(mc.Unavailable):
            ea.listing("p", self.now)
        path.unlink()
        for use in (lambda: ea.listing("p", self.now), self.scope, lambda: self.show_id(pid)):
            with self.assertRaises(mc.Unavailable):
                use()
        self.assertFalse(path.exists())

    def test_scope_needs_the_exact_private_plan_and_a_matching_review(self):
        for over, why in (({"reviewer_model": "claude-opus-5-5"}, "exactly claude-opus-5-6"),
                          ({"reviewer_session": "author-0001"}, "different session"),
                          ({"verdict": "hold"}, "approving"), ({"digest": "0" * 64}, "different revision"),
                          ({"limits": ""}, "limits text is required")):
            with self.assertRaisesRegex(mc.Unavailable, why):
                self.scope(**over)
        file = self.plans / "my-plan.md"
        os.chmod(file, 0o644)
        self.assertRaisesRegex(mc.Unavailable, "plan file", ea.read_plan, "my-plan")
        os.chmod(file, 0o600)
        os.link(file, self.plans / "hard.md")
        self.assertRaisesRegex(mc.Unavailable, "plan file", ea.read_plan, "my-plan")
        (self.plans / "hard.md").unlink()
        (self.plans / "soft.md").symlink_to(file)
        self.assertRaisesRegex(mc.Unavailable, "plan file", ea.read_plan, "soft")
        self.plan("big", "x" * (ea.MAX_PLAN + 1))
        self.assertRaisesRegex(mc.Unavailable, "plan file", ea.read_plan, "big")
        self.plan("secret", "token ghp_" + "a1B2" * 8)
        self.assertRaisesRegex(mc.Unavailable, "credential scan", ea.read_plan, "secret")
        self.assertRaisesRegex(mc.Unavailable, "not a plan name", ea.read_plan, "../my-plan")
        self.assertEqual(self.table("proposals"), [])
        real = self.plans.rename(self.repo / "workspace" / "real-plans")
        self.plans.symlink_to(real)
        self.assertRaises(mc.Unavailable, ea.read_plan, "my-plan")

    def test_scope_approval_covers_only_those_bytes_and_a_changed_plan_replaces_it(self):
        pid = self.scope()["id"]
        self.held(pid, "pending")
        receipt = self.approve(pid)
        self.assertEqual((receipt["store"], receipt["action"], receipt["scope"]),
                         (ea.MODE, "scope", ea.ALLOWS["scope"]))
        shown = self.show_id(pid)
        self.assertEqual((shown["state"], shown["plan"], shown["allows"]), ("approved", "my-plan", ea.ALLOWS["scope"]))
        self.plan("my-plan", PLAN + "more\n")
        self.held(pid, "plan file changed")
        second = self.scope()  # an approval of other bytes stays on record, held; an undecided one is replaced
        self.assertEqual((second["result"], self.state(pid)), ("submitted", "held"))
        self.plan("my-plan", PLAN)
        self.assertEqual(self.scope()["id"], pid)
        self.assertEqual((self.state(pid), self.state(second["id"])), ("approved", "superseded"))
        self.selector.write_text("orchestrator: claude\n")
        self.checkpoint.write_text(self.checkpoint.read_text().replace("Codex", "Claude"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": self.session}):
            self.assertRaisesRegex(mc.Unavailable, "Codex lead", self.scope)
            self.assertRaisesRegex(mc.Unavailable, "review route", ea.revalidate, "p", pid, self.lead(), self.now)
            self.held(pid, "review route")

    def test_a_changed_review_or_base_replaces_and_other_words_hold(self):
        first = self.scope()["id"]
        self.approve(first)
        self.assertEqual(self.scope()["id"], first)  # the same words again: no second request
        held = self.scope(synopsis="Something wider")
        self.assertEqual((held["id"], held["result"], self.state(first)), (first, "held", "held"))
        with self.assertRaisesRegex(mc.Unavailable, "nothing to renew"):
            ea.revalidate("p", first, self.lead(), self.now)
        self.assertEqual(self.scope()["result"], "revalidated")
        self.assertEqual(self.state(first), "approved")
        other = self.scope(reviewer_session="reviewer-0009")  # a plan's changed review holds the same request
        self.assertEqual((other["id"], other["result"], self.state(first)), (first, "held", "held"))
        with self.assertRaisesRegex(mc.Unavailable, "nothing to renew"):
            ea.revalidate("p", first, self.lead(), self.now)
        self.assertEqual((self.scope(review_revision="r2")["result"], len(self.table("proposals"))), ("held", 1))
        self.assertEqual((self.scope()["result"], self.state(first)), ("revalidated", "approved"))
        self.git("checkout", "-q", "work")
        self.write("extra.txt", "x\n")
        tip = self.commit("on top of the candidate")
        self.git("checkout", "-q", "main")
        deploy = self.deploy(candidate=tip)["id"]
        self.approve(deploy)
        self.git("merge", "-q", "--ff-only", self.candidate)  # the base moves, still behind the tip
        self.held(deploy, "expected base")
        moved = self.deploy(candidate=tip, base=self.candidate)
        self.assertEqual((moved["result"], self.state(deploy), self.state(moved["id"])),
                         ("replaced", "superseded", "pending"))
        self.assertEqual(self.item(moved["id"])["supersedes"], deploy)
        again = self.deploy(candidate=tip, base=self.candidate, reviewer_session="reviewer-0009")
        self.assertEqual((again["result"], self.item(again["id"])["generation"]), ("replaced", 3))

    def test_a_decline_is_final_across_evidence_bases_and_names(self):
        pid, deploy = self.scope()["id"], self.deploy()["id"]
        self.approve(pid, "declined"), self.approve(deploy, "declined")
        events = self.table("events")
        self.assertEqual(self.scope(reviewer_session="reviewer-0009")["result"], "declined")
        self.plan("other-name", PLAN)
        self.assertEqual(self.scope("other-name"), {"id": pid, "revision": ea.read_plan("my-plan")[0],
                                                    "result": "declined"})
        self.write("keep.txt", "moved on\n")
        self.git("commit", "-q", "-am", "unrelated")
        self.git("checkout", "-q", "-b", "other")
        self.write("extra.txt", "x\n")
        self.commit("new candidate, fine")
        self.git("checkout", "-q", "main")
        self.git("reset", "-q", "--hard", self.base)
        self.assertEqual(self.deploy(checks="different")["result"], "declined")
        self.assertEqual(self.table("events"), events)
        with self.assertRaises(oa.Conflict):
            self.approve(pid)
        with self.assertRaisesRegex(mc.Unavailable, "declined"):
            ea.revalidate("p", pid, self.lead(), self.now)

    def test_deploy_checks_the_running_checkout_exactly(self):
        for over, why in (({"candidate": self.candidate[:12]}, "40-character"), ({"base": "HEAD"}, "40-character"),
                          ({"branch": "work"}, "expected branch"), ({"base": self.candidate}, "expected base"),
                          ({"candidate": "0" * 40}, "missing"), ({"review_revision": self.base}, "different revision"),
                          ({"reviewer_session": "implementer-1"}, "different session"),
                          ({"reviewer_session": "author-0001"}, "different session")):
            with self.assertRaisesRegex(mc.Unavailable, why):
                self.deploy(**over)
        orphan = self.git("commit-tree", "-m", "unrelated", f"{self.base}^{{tree}}")
        self.assertRaisesRegex(mc.Unavailable, "not a fast-forward|isn't a fast-forward", self.deploy,
                               candidate=orphan)
        tree = self.git("rev-parse", f"{self.base}^{{tree}}")
        self.assertRaisesRegex(mc.Unavailable, "isn't a commit", self.deploy, candidate=tree)
        with mock.patch.object(ea, "MAX_PATHS", 2):
            self.assertRaisesRegex(mc.Unavailable, "too many paths", self.deploy)
        (self.repo / ".git" / "MERGE_HEAD").write_text(self.candidate)
        self.assertRaisesRegex(mc.Unavailable, "in progress", self.deploy)
        (self.repo / ".git" / "MERGE_HEAD").unlink()
        self.assertEqual(self.table("proposals"), [])
        pid = self.deploy()["id"]
        self.assertEqual(sorted(self.item(pid)["evidence"]["bound"]["paths"]),
                         ["a.txt", "build.log", "new/file.txt", "old", "old/inner.txt"])
        self.approve(pid)
        shown = self.show_id(pid)
        self.assertEqual((shown["base"], shown["revision"], shown["branch"]), (self.base, self.candidate, "main"))
        self.git("checkout", "-q", "--detach")
        self.held(pid, "expected branch")
        self.git("checkout", "-q", "main")
        head = self.git("rev-parse", "HEAD")
        self.git("merge", "-q", "--ff-only", self.candidate)
        self.assertEqual(head, self.base)
        self.held(pid, "already at this commit")

    def test_local_changes_in_the_way_hold_and_unrelated_ones_stay(self):
        pid = self.deploy()["id"]
        self.approve(pid)
        self.write("keep.txt", "my own edit\n")
        self.write("untracked.txt", "mine\n")
        self.write("other.log", "ignored\n")
        self.write("staged.txt", "staged elsewhere\n")
        self.git("add", "staged.txt")
        self.assertEqual(self.show_id(pid)["state"], "approved")

        def blocked(why="in the way"):
            self.held(pid, why)
            self.git("reset", "-q", "--hard")
            self.git("clean", "-qfdx", "-e", "workspace", "-e", "AGENTS.md")
            self.assertEqual(self.show_id(pid)["state"], "approved")

        self.write("a.txt", "my edit\n")
        blocked()
        self.write("a.txt", "my edit\n")
        self.git("add", "a.txt")
        self.write("a.txt", "one\n")  # only the index differs
        blocked("staged changes")
        os.chmod(self.repo / "a.txt", 0o755)
        blocked()
        (self.repo / "a.txt").unlink()
        blocked()
        self.write("build.log", "an ignored file the fast-forward would overwrite\n")
        blocked()
        self.write("new/file.txt", "untracked\n")
        blocked()
        self.write("new", "a file where a folder has to go\n")
        blocked()
        self.write("old/mine.log", "ignored, in a folder that has to become a file\n")
        blocked()

    def test_a_commit_review_has_to_be_codexs(self):
        for over in ({"reviewer_engine": "claude"}, {"reviewer_engine": None}, {"reviewer_engine": "lead"},
                     {"reviewer_model": "claude-opus-5-6"}):
            with self.assertRaisesRegex(mc.Unavailable, "Codex session"):
                self.deploy(**over)
        self.assertEqual(self.table("proposals"), [])
        self.assertEqual(self.item(self.deploy()["id"])["evidence"]["bound"]["review"]["reviewer_engine"], "codex")

    def test_folders_and_path_spellings_that_are_ambiguous_hold(self):
        pid = self.deploy()["id"]
        self.approve(pid)
        # empty or unrelated folders where a file has to go, nested in the tracked one too
        for made, top in (("old/empty", "old/empty"), ("old/a/b", "old/a"), ("new/file.txt", "new")):
            (self.repo / made).mkdir(parents=True)
            self.held(pid, "in the way")
            shutil.rmtree(self.repo / top)
        (self.repo / "a-dir" / "x").mkdir(parents=True)  # one nowhere near the commit stays
        self.assertEqual(self.show_id(pid)["state"], "approved")  # the tracked folder may still become a file
        (self.repo / "NEW").mkdir()
        if (self.repo / "new").exists():  # a case-insensitive filesystem
            self.held(pid, "in the way")
        (self.repo / "NEW").rmdir()
        add = ("000000", "0" * 40, "100644")
        for tree, changed in ((["X", "x"], ["X", "x"]), (["d/a", "D/b"], ["D/b"]),
                              (["caf\u00e9", "cafe\u0301"], ["cafe\u0301"]), (["KEEP.txt", "keep.txt"], ["KEEP.txt"])):
            with self.assertRaisesRegex(mc.Unavailable, "case or form", msg=tree):
                ea._unambiguous(tree, [(p, *add) for p in changed])
        ea._unambiguous(["old", "X", "x"], [("old", *add), ("old/inner.txt", "100644", "0" * 40, "000000")])

    def test_a_tracked_file_spelled_differently_on_disk_holds(self):
        if not (self.repo / "A.TXT").exists():
            self.skipTest("this filesystem tells spellings apart")
        pid = self.deploy()["id"]
        self.approve(pid)
        for tracked, other in (("a.txt", "A.txt"), ("old/inner.txt", "old/Inner.txt")):  # changed, and removed
            (self.repo / tracked).rename(self.repo / other)  # the same bytes and mode, under another name
            self.held(pid, "in the way")
            (self.repo / other).rename(self.repo / tracked)
            self.assertEqual(self.show_id(pid)["state"], "approved")

    def test_a_checkout_that_moves_or_gets_busy_during_the_checks_holds(self):
        pid = self.deploy()["id"]
        self.approve(pid)
        real = ea._clear
        git = self.repo / ".git"
        for drift, why in (((lambda: (git / "BISECT_START").write_text("x")), "in progress"),
                           ((lambda: (git / "sequencer").mkdir()), "in progress"),
                           ((lambda: self.git("checkout", "-q", "-b", "elsewhere")), "expected branch"),
                           ((lambda: self.git("commit", "-q", "--allow-empty", "-m", "moved")), "changed while")):
            def then(*args, drift=drift):
                real(*args)
                drift()

            with mock.patch.object(ea, "_clear", then):
                self.held(pid, why)
            (git / "BISECT_START").unlink(missing_ok=True)
            shutil.rmtree(git / "sequencer", ignore_errors=True)
            self.git("checkout", "-q", "main")
            self.git("reset", "-q", "--hard", self.base)

    def test_git_checks_run_no_filter_monitor_or_hook(self):
        marker = self.root / "ran"
        script = self.write("workspace/run.sh", f"#!/bin/sh\ntouch {marker}\ncat\n")
        os.chmod(script, 0o700)
        for key in ("filter.x.clean", "filter.x.process", "core.fsmonitor", "diff.external", "diff.x.textconv"):
            self.git("config", key, str(script))
        self.write(".git/info/attributes", "* filter=x diff=x\n")
        stamp = (self.repo / "a.txt").stat().st_mtime + 5
        os.utime(self.repo / "a.txt", (stamp, stamp))  # a status or diff would now re-read it through the filter
        index = (self.repo / ".git" / "index").read_bytes()
        pid = self.deploy()["id"]
        self.approve(pid)
        self.show_id(pid)
        self.assertFalse(marker.exists())
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), index)

    def test_expiry_and_handoff_need_an_explicit_renewal(self):
        pid, deploy = self.scope()["id"], self.deploy()["id"]
        receipt = self.approve(deploy)
        self.now += oa.BINDING_TTL
        self.lead()
        self.assertEqual((self.state(pid), self.state(deploy)), ("expired", "expired"))
        with self.assertRaisesRegex(oa.Conflict, "Expired"):
            self.approve(pid)
        ea.revalidate("p", pid, self.lead(), self.now)
        self.assertEqual(self.state(pid), "pending")
        self.assertEqual(self.deploy()["result"], "revalidated")  # queuing the same again renews too
        self.assertEqual(self.show_id(deploy)["state"], "approved")
        self.handoff("handoff-0002")
        self.assertEqual(ea.summary(self.cfg, self.now)["pending"], 1)  # recorded, until the new lead records itself
        self.held(deploy, "earlier handoff")
        self.assertEqual(ea.summary(self.cfg, self.now)["pending"], 0)
        self.write("a.txt", "dirty\n")
        with self.assertRaisesRegex(mc.Unavailable, "nothing was renewed"):
            ea.revalidate("p", deploy, self.lead(), self.now)
        self.git("checkout", "-q", "a.txt")
        ea.revalidate("p", deploy, self.lead(), self.now)
        self.assertEqual(self.show_id(deploy)["state"], "approved")
        self.assertEqual(self.item(deploy)["receipt"], receipt)

    def test_a_lock_or_a_damaged_receipt_refuses(self):
        pid = self.scope()["id"]
        path = oa.store_path("p", ea.BOOK)
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as con:
            con.execute("begin immediate")
            with self.assertRaises(mc.Unavailable):
                self.approve(pid)
        self.approve(pid)
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as con:
            con.execute("drop trigger receipts_no_update")
            got = json.loads(con.execute("select receipt from receipts").fetchone()[0])
            con.execute("update receipts set receipt = ?", (json.dumps({**got, "store": oa.MODE}),))
            con.execute(next(s for s in ea.STATEMENTS if s.startswith("create trigger receipts_no_update")))
        self.held(pid, "isn't valid")
        self.assertEqual(ea.summary(self.cfg, self.now), {"pending": None, "problem": "unavailable"})

    def test_status_reads_the_store_and_recorded_lead_only(self):
        self.scope(), self.deploy()
        nothing = AssertionError("status read more than the store")
        with mock.patch.object(ea, "_git", side_effect=nothing), mock.patch.object(ea, "read_plan", side_effect=nothing), \
                mock.patch.object(oa, "read_selector", side_effect=nothing), \
                mock.patch.object(oa, "read_checkpoint", side_effect=nothing):
            self.assertEqual(ea.summary(self.cfg, self.now), {"pending": 2, "problem": None})
            unavailable = {"pending": None, "problem": "unavailable"}
            self.assertEqual(ea.summary(self.cfg, self.now + oa.LEAD_TTL), unavailable)
            oa.store_path("p", ea.BOOK).unlink()
            self.assertEqual(ea.summary(self.cfg, self.now), unavailable)
        for section in ({"engineering_approvals_enabled": "yes"}, {"engineering_approvals_enabled": True,
                                                                   "enabled": False}):
            self.assertIsNone(ea.summary({"dashboard": section}, self.now))

    def test_the_commands(self):
        for args in (["queue-deploy", "p"], ["approve", "p"], ["queue-deploy", "p", "--checkout", "x"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ea.main(args)
        common = ["--synopsis", "s", "--limits", "l", "--reviewer-model", ea.PLAN_REVIEWER, "--reviewer-session",
                  "reviewer-0001", "--author-session", "author-0001", "--verdict", "approve"]
        code, out, err = self.run_cli("queue-scope", "my-plan", *common, "--review-revision", "r1", "--review-digest",
                                  ea.read_plan("my-plan")[0])
        self.assertEqual(code, 0, err)
        pid = json.loads(out)["id"]
        self.assertEqual(self.run_cli("show", pid)[0], 1)
        self.approve(pid)
        code, out, err = self.run_cli("show", pid)
        self.assertEqual((code, json.loads(out)["state"]), (0, "approved"), err)
        code, out, err = self.run_cli("queue-deploy", *common, "--review-revision", self.candidate, "--candidate",
                                  self.candidate, "--base", self.base, "--branch", "main", "--checks", "c",
                                  "--reviewer-model", "codex-reported",
                                  "--implementer-session", "implementer-1", "--reviewer-engine", "codex")
        self.assertEqual(code, 0, err)
        for command in (("lead",), ("init",), ("revalidate", pid)):
            self.assertEqual(self.run_cli(*command)[0], 0, command)
        self.cfg["dashboard"]["engineering_approvals_enabled"] = False
        for command in (("lead",), ("init",), ("show", pid)):
            code, _, err = self.run_cli(*command)
            self.assertEqual((code, "off in this profile" in err), (1, True), command)


class Page(Fixture):
    call, token, hidden = tm.Web.call, tm.Web.token, tm.Web.hidden
    setup_fields, login_fields, sign_in = tm.Web.setup_fields, tm.Web.login_fields, tm.Web.sign_in

    def setUp(self):
        super().setUp()
        self.serve_page()

    def serve_page(self):
        mc.init("p")
        self.init()
        self.clock = tm.Clock()
        for c in (contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            c.__enter__()
            self.addCleanup(c.__exit__, None, None, None)
        self.s = mc.Service("p", 0, clock=self.clock)
        threading.Thread(target=self.s.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.s.server_close)
        self.addCleanup(self.s.shutdown)
        self.s.maintain()
        self.cookie, self.dir = "", mc.auth_dir("p")

    def form(self, pid, choice="approved", path="/engineering"):
        page = self.call("GET", path)[2]
        form = page.split(f'name="id" value="{pid}"')[1]
        fields = {"csrf": self.hidden(page, "csrf"), "id": pid, "challenge": self.hidden(form, "challenge"),
                  "choice": choice, "password": tm.PASSWORD}
        if path == "/engineering":
            fields["action"] = self.hidden(form, "action")
        return fields

    def post(self, fields, path="/decide-engineering"):
        return self.call("POST", path, fields)[0]

    def test_both_choices_replay_conflict_and_no_effect(self):
        scope, deploy = self.scope()["id"], self.deploy()["id"]
        self.sign_in()
        self.assertIn('href="/engineering"', self.call("GET", "/")[2])
        before = oa.store_path("p", ea.BOOK).read_bytes()
        status, headers, page = self.call("GET", "/engineering")
        self.assertEqual((status, headers["Cache-Control"], oa.store_path("p", ea.BOOK).read_bytes()),
                         (200, "no-store", before))
        self.assertIn("form-action 'self'", headers["Content-Security-Policy"])
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertNotIn("<script", page)
        for words in (ea.ALLOWS["scope"], ea.ALLOWS["deploy"], ea.EFFECT, self.base, self.candidate,
                      "Reported by the lead", "Waiting for your decision", "Expires "):
            self.assertIn(mc.esc(words), page)
        yes, no = self.form(scope), self.form(deploy, "declined")
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(self.post({**yes, "password": "wrong password 1"}), 401)
        self.assertEqual(self.post({**yes, "action": "deploy"}), 409)
        self.assertEqual((self.post(yes), self.post(no)), (303, 303))
        events = self.table("events")
        self.assertEqual(self.post(yes), 303)
        self.assertEqual(self.post({**yes, "choice": "declined"}), 409)
        self.assertEqual((self.table("events"), len(self.table("receipts"))), (events, 2))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        page = self.call("GET", "/engineering")[2]
        self.assertNotIn('action="/decide-engineering"', page)
        self.assertIn("History (1)", page)

    def test_a_form_of_one_store_is_refused_by_the_other(self):
        scope, skill = self.scope()["id"], self.queue()["id"]
        self.sign_in()
        engineering, skills = self.form(scope), self.form(skill, path="/approvals")
        action = engineering.pop("action")
        self.assertEqual(self.post(engineering, "/decide"), 409)  # no such skill proposal
        self.assertEqual(self.post({**skills, "action": "scope"}), 409)
        # even with the other request's ID, the signature is for its own store and request
        self.assertEqual(self.post({**engineering, "id": skill}, "/decide"), 409)
        self.assertEqual(self.post({**skills, "id": scope, "action": "scope"}), 409)
        self.assertEqual((self.table("receipts"), self.rows("receipts")), ([], []))
        self.assertEqual(self.post({**engineering, "action": action}), 303)
        self.assertEqual(self.post(skills, "/decide"), 303)

    def test_changes_after_the_page_was_shown_record_nothing(self):
        scope, deploy = self.scope()["id"], self.deploy()["id"]
        self.sign_in()
        first, second = self.form(scope), self.form(deploy)
        self.plan("my-plan", PLAN + "changed\n")
        self.write("a.txt", "dirty\n")
        self.assertEqual((self.post(first), self.post(second)), (409, 409))
        self.plan("my-plan", PLAN)
        self.git("checkout", "-q", "a.txt")
        real = ea.problem

        def slow(item):
            self.clock.now += mc.NONCE_TTL + 1
            return real(item)

        with mock.patch.object(ea, "problem", slow):
            self.assertEqual(self.post(first), 409)
        self.assertEqual(self.table("receipts"), [])

    def test_off_has_no_route_link_or_store_access_and_skills_work(self):
        scope, skill = self.scope()["id"], self.queue()["id"]
        self.sign_in()
        fields, skills = self.form(scope), self.form(skill, path="/approvals")
        for flag in (False, "yes", None):
            self.cfg["dashboard"]["engineering_approvals_enabled"] = flag
            with mock.patch.object(ea, "_items", side_effect=AssertionError("the store was read")):
                self.assertEqual(self.call("GET", "/engineering")[0], 404)
                self.assertEqual(self.post(fields), 404)
                for path in ("/", "/approvals"):
                    self.assertNotIn("/engineering", self.call("GET", path)[2])
                self.assertIsNone(ea.summary(self.cfg, self.now))
        self.assertEqual(self.post(skills, "/decide"), 303)
        self.assertEqual(self.table("receipts"), [])


class LinkPage(Fixture):
    """Engineering decisions with owner_auth_mode "local-link"."""
    call, hidden, restart = tm.Web.call, tm.Web.hidden, tm.Web.restart
    pair, pair_fields, pair_token = tm.Web.pair, tm.Web.pair_fields, tm.Web.pair_token
    serve_page, post = Page.serve_page, Page.post

    def setUp(self):
        super().setUp()
        self.serve_page()

    def init(self):
        super().init()
        self.cfg["dashboard"]["owner_auth_mode"] = mc.LINK_MODE

    def form(self, pid, choice="approved"):
        page = self.call("GET", "/engineering")[2]
        form = page.split(f'name="id" value="{pid}"')[1]
        return {"csrf": self.hidden(page, "csrf"), "id": pid, "challenge": self.hidden(form, "challenge"),
                "action": self.hidden(form, "action"), "choice": choice}

    def test_both_actions_are_decided_without_a_password_and_say_so(self):
        scope, deploy = self.scope()["id"], self.deploy()["id"]
        self.pair()
        page = self.call("GET", "/engineering")[2]
        self.assertNotIn('type="password"', page)
        self.assertIn("not that you personally clicked", page)
        yes, no = self.form(scope), self.form(deploy, "declined")
        self.assertEqual(self.post({**yes, "password": tm.PASSWORD}), 400)
        self.assertEqual((self.post(yes), self.post(no)), (303, 303))
        self.assertEqual({json.loads(r[1])["auth_method"] for r in self.table("receipts")}, {"local-link"})
        self.assertIn("signed in by private local link", self.call("GET", "/engineering")[2])
        self.assertEqual(self.show_id(scope)["authenticated"], "local-link")

    def test_a_mode_changed_during_the_git_and_plan_checks_records_nothing(self):
        scope, deploy = self.scope()["id"], self.deploy()["id"]
        for pid in (scope, deploy):
            self.pair() if pid == scope else (self.restart(mc.LINK_MODE), self.pair())
            fields, real = self.form(pid), ea.problem

            def flips(item, real=real):
                self.cfg["dashboard"]["owner_auth_mode"] = mc.PASSWORD_MODE
                return real(item)

            with mock.patch.object(ea, "problem", flips):
                self.assertEqual(self.post(fields), 503)
        self.assertEqual(self.table("receipts"), [])


if __name__ == "__main__":
    unittest.main()
