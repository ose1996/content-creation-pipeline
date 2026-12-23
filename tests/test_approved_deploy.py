"""The automatic deployment kind and its worker, from temporary stores, a throwaway checkout and a synthetic checkpoint
only. The only merge is in that checkout; launchd, the network and models are never touched."""
import json
import os
import plistlib
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import approved_deploy as ad  # noqa: E402
import deployment_guard as guard  # noqa: E402
import engineering_approvals as ea  # noqa: E402
import model_controls as mc  # noqa: E402
import owner_approvals as oa  # noqa: E402
import test_engineering_approvals as te  # noqa: E402

DAY = 24 * 3600


class Fixture(te.Fixture):
    def setUp(self):
        super().setUp()
        self.cfg["dashboard"]["automatic_deploy_enabled"] = True
        self.write("engine/status.py", "one\n")
        self.write("docs/guide.md", "one\n")
        self.base = self.commit("eligible base")
        self.git("checkout", "-q", "-b", "auto")
        self.write("engine/status.py", "two\n")
        self.write("docs/added.md", "new\n")
        self.candidate = self.commit("eligible candidate")
        self.git("checkout", "-q", "main")
        env = mock.patch.dict(os.environ, {"HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / "xdg")})
        env.start()
        self.addCleanup(env.stop)
        mc.init("p")
        self.init()
        oa.init("p", oa.verify_lead("p"), self.now, ea.AUTO_BOOK)
        ad.init("p")

    def queue(self, **over):
        fields = {**te.SAID, "candidate": self.candidate, "base": self.base, "branch": "main", "checks": "tests passed",
                  "reviewer_model": "codex-reported", "reviewer_session": "reviewer-0002",
                  "author_session": "author-0001", "implementer_session": "implementer-1", "verdict": "approve",
                  "reviewer_engine": "codex", "review_revision": over.get("candidate", self.candidate), **over}
        return ea.queue_deploy("p", oa.verify_lead("p"), fields, self.now, auto=True)

    def decide(self, pid, choice="approved"):
        return oa.decide("p", pid, choice, lambda item: True, lambda: self.now, lambda: True, ea.AUTO_BOOK)

    def approved(self):
        pid = self.queue()["id"]
        self.decide(pid)
        return pid

    def close_chat(self):
        os.environ.pop("CODEX_THREAD_ID", None)  # patch.dict restores it

    def run_worker(self):
        ad.run("p", clock=lambda: self.now, wait=0)

    def job(self):
        found = ad.jobs("p")
        self.assertEqual(len(found), 1)
        return found[0]

    def head(self):
        return self.git("rev-parse", "HEAD")

    def assert_job(self, state, reason="", head=None):
        job = self.job()
        self.assertEqual(job["state"], state, job)
        self.assertIn(reason, job["reason"])
        self.assertEqual(self.head(), head or (self.candidate if state == "applied" else self.base))


class Applying(Fixture):
    def test_applies_once_with_no_chat_and_past_the_lead_records_day(self):
        pid = self.queue()["id"]
        self.now += 2 * DAY  # the 24-hour lead record has lapsed; the 7-day binding hasn't
        receipt = self.decide(pid)
        self.assertEqual((receipt["store"], receipt["scope"]), (ea.AUTO_MODE, ea.AUTO_ALLOWS))
        self.close_chat()
        self.run_worker()
        self.assert_job("applied")
        self.assertEqual((self.job()["head"], self.job()["refresh"]), (self.candidate, True))
        self.assertEqual((self.repo / "engine/status.py").read_text(), "two\n")
        self.assertIsNone(guard.read_marker(self.repo))
        self.git("reset", "-q", "--hard", self.base)
        self.run_worker()
        self.assert_job("applied", head=self.base)  # rolled back: never applied again
        summary = ad.summary(self.cfg, self.now)
        self.assertEqual((summary["pending"], summary["jobs"][0]["state"], summary["problem"]), (0, "applied", None))
        self.assertEqual(ad.decisions("p", self.now)[0]["job"]["state"], "applied")

    def test_nothing_manual_declined_or_undecided_starts_it(self):
        manual = self.deploy(candidate=self.candidate)["id"]
        self.approve(manual)
        pid = self.queue()["id"]
        self.assertNotEqual(pid, manual)
        self.run_worker()
        self.assertEqual(ad.jobs("p"), [])
        self.assertEqual(ad.summary(self.cfg, self.now)["pending"], 1)
        self.decide(pid, "declined")
        self.run_worker()
        self.assertEqual((ad.jobs("p"), self.head()), ([], self.base))
        self.assertEqual(self.queue()["result"], "declined")

    def test_the_page_still_needs_a_current_lead_for_manual_requests(self):
        manual = self.deploy(candidate=self.candidate)["id"]
        self.now += 2 * DAY
        with self.assertRaisesRegex(oa.Conflict, "No current lead"):
            self.approve(manual)

    def test_off_queues_nothing_and_runs_nothing(self):
        self.cfg["dashboard"]["automatic_deploy_enabled"] = False
        self.assertRaisesRegex(mc.Unavailable, "off", self.queue)
        self.run_worker()
        self.assertIsNone(ad.summary({**self.cfg, "name": "nobody"}, self.now))
        code, _, err = self.run_cli("lead-auto")
        self.assertEqual(code, 1)
        self.assertIn("automatic deployments are off", err)

    def test_only_listed_paths_may_be_queued(self):
        for path in ("AGENTS.md", "docs/CLAUDE.md", ".gitattributes", ".claude/skills/x.md", "engine/watch.sh",
                     "engine/common.py", "engine/approved_deploy.py", "engine/Model_Controls.py",
                     "engine/install-watcher.sh", "pipelines/example/pipeline.json", "docs/owner-decisions.md",
                     "setup.sh", "a.txt"):
            self.assertFalse(ea._auto_path(path, "100644", "100644"), path)
        for path, old, new in (("engine/sqlite3.py", "000000", "100644"), ("engine/status.py", "100644", "000000"),
                               ("docs/x.md", "000000", "120000")):
            self.assertFalse(ea._auto_path(path, old, new), path)
        self.git("checkout", "-q", "auto")
        self.write("AGENTS.md", "orchestrator: codex\nmore\n")
        tip = self.commit("touches authority")
        self.git("checkout", "-q", "main")
        self.assertRaisesRegex(mc.Unavailable, "only the lead", self.queue, candidate=tip)

    def test_a_decided_request_is_never_renewed_and_changed_evidence_blocks_it(self):
        pid = self.approved()
        lead = oa.verify_lead("p")
        self.assertRaisesRegex(mc.Unavailable, "never renewed", ea.revalidate, "p", pid, lead, self.now, True)
        self.assertEqual(self.queue()["result"], "decided")
        self.assertEqual(self.queue(synopsis="something wider")["result"], "held")
        self.run_worker()
        self.assert_job("blocked", "changed after the approval")

    def test_a_commit_already_there_is_not_claimed(self):
        self.approved()
        self.git("merge", "-q", "--ff-only", self.candidate)
        self.run_worker()
        self.assert_job("present", "not applied by the worker", head=self.candidate)

    def test_the_command_line_queues_the_automatic_kind(self):
        code, out, err = self.run_cli(
            "queue-auto-deploy", "--candidate", self.candidate, "--base", self.base, "--branch", "main",
            "--synopsis", "s", "--limits", "l", "--checks", "c", "--reviewer-engine", "codex", "--reviewer-model", "m",
            "--reviewer-session", "reviewer-0002", "--author-session", "author-0001", "--implementer-session",
            "implementer-1", "--verdict", "approve", "--review-revision", self.candidate)
        self.assertEqual(code, 0, err)
        self.assertEqual(ea.auto_listing("p", self.now)[0]["id"], json.loads(out)["id"])


def _checkpoint_gone(t):
    t.checkpoint.unlink()


def _new_handoff(t):
    t.handoff("handoff-0002")


def _selector_conflict(t):
    t.selector.write_text("orchestrator: claude\n")
    t.git("update-index", "--assume-unchanged", "AGENTS.md")


def _expired_binding(t):
    ad._derive("p", t.now)
    t.now += 7 * DAY


def _dirty(t):
    t.write("engine/status.py", "local edit\n")


def _moved_base(t):
    t.write("keep.txt", "moved\n")
    t.commit("elsewhere")
    t.base = t.head()


def _hook(t):
    os.chmod(t.write(".git/hooks/post-merge", "#!/bin/sh\n"), 0o755)


def _hooks_path(t):
    (t.root / ".gitconfig").write_text("[core]\n\thooksPath = /tmp/elsewhere\n")


def _autocrlf(t):
    t.git("config", "core.autocrlf", "true")


def _filter(t):
    (t.root / "xdg" / "git").mkdir(parents=True)
    (t.root / "xdg" / "git" / "attributes").write_text("*.py filter=anything\n")


def _branch(t):
    t.git("checkout", "-q", "-b", "other")


class Refused(Fixture):
    def check(self, change, reason):
        self.approved()
        self.close_chat()
        change(self)
        self.run_worker()
        self.assert_job("blocked", reason)
        self.assertEqual(self.job()["next"], ad.MANUAL)

    def test_blocked_is_final_for_that_receipt(self):
        self.check(_hook, "hook would run")
        (self.repo / ".git/hooks/post-merge").unlink()
        self.run_worker()
        self.assert_job("blocked")

    def test_switched_off_after_the_approval(self):
        self.approved()
        ad._derive("p", self.now)
        self.cfg["dashboard"]["automatic_deploy_enabled"] = False
        self.run_worker()
        self.assert_job("blocked", "off")

    def test_a_change_between_the_first_check_and_the_merge(self):
        self.approved()
        real = ad._marker

        def late(*args):
            real(*args)
            self.handoff("handoff-0002")

        with mock.patch.object(ad, "_marker", late):
            self.run_worker()
        self.assert_job("blocked", "taken over")
        self.assertIsNone(guard.read_marker(self.repo))


for _change, _reason in ((_checkpoint_gone, "checkpoint can't be read"), (_new_handoff, "taken over"),
                         (_selector_conflict, "different leads"), (_expired_binding, "expired"),
                         (_dirty, "in the way"), (_moved_base, "expected base"), (_hook, "hook would run"),
                         (_hooks_path, "hook path"), (_autocrlf, "could change the merge"),
                         (_filter, "filter or convert"), (_branch, "expected branch")):
    setattr(Refused, f"test{_change.__name__}",
            lambda self, change=_change, reason=_reason: self.check(change, reason))


class Waiting(Fixture):
    def test_an_edit_rendering_is_waited_for_and_its_lock_left_alone(self):
        self.approved()
        lock = self.repo / "workspace" / ".render.lock"
        lock.mkdir()
        self.run_worker()
        self.run_worker()
        self.assert_job("waiting", "rendering")
        self.assertTrue(lock.is_dir())
        with ad._jobs("p") as con:
            self.assertEqual(con.execute("select count(*) from events").fetchone()[0], 2)
        lock.rmdir()
        self.run_worker()
        self.assert_job("applied")

    def test_a_git_operation_and_a_watcher_run_are_waited_for_until_expiry(self):
        self.approved()
        busy = self.write(".git/index.lock", "")
        self.run_worker()
        self.assert_job("waiting", "Git operation")
        busy.unlink()
        guard.folder(self.repo)
        fd = guard.open_file(self.repo / "workspace/.deploy-guard/lock")
        self.addCleanup(os.close, fd)
        self.assertTrue(guard.shared(self.repo, fd))
        self.run_worker()
        self.assert_job("waiting", "still going")
        self.now += 7 * DAY
        self.run_worker()
        self.assert_job("blocked", "expired")


class Interrupted(Fixture):
    def crash(self, target, **how):
        self.approved()
        with mock.patch.object(ad, target, **how), self.assertRaises(KeyboardInterrupt):
            self.run_worker()
        self.assertEqual((self.job()["state"], guard.read_marker(self.repo)["state"]), ("applying", "applying"))
        self.assertTrue(guard.paused(self.repo))
        self.cfg["dashboard"]["automatic_deploy_enabled"] = False  # still read back

    def test_before_git_ran_it_is_not_retried(self):
        self.crash("fast_forward", side_effect=KeyboardInterrupt)
        self.run_worker()
        self.assert_job("blocked", "isn't retried")
        self.assertIsNone(guard.read_marker(self.repo))

    def test_after_git_finished_it_is_recorded_as_recovered(self):
        self.crash("_finish", side_effect=KeyboardInterrupt)
        self.run_worker()
        self.assert_job("applied", "Recovered")
        self.assertIsNone(guard.read_marker(self.repo))

    def test_a_partial_merge_pauses_the_watcher_until_the_paths_match_head(self):
        self.approved()
        with mock.patch.object(ad, "fast_forward", lambda *a: self.write("engine/status.py", "half\n")):
            self.run_worker()
        self.assert_job("blocked", "uncertain")
        self.assertIn("Production recovery needed", self.job()["next"])
        self.assertEqual(guard.paused(self.repo), guard.PAUSED["mixed"])
        self.assertEqual(ad.summary(self.cfg, self.now)["paused"], guard.PAUSED["mixed"])
        self.git("checkout", "-q", "--", "engine/status.py")
        self.assertEqual(guard.paused(self.repo), "")


class NoReplay(Fixture):
    def test_a_lost_job_store_is_never_recreated_after_an_approval(self):
        self.approved()
        self.run_worker()
        self.assert_job("applied")
        self.git("reset", "-q", "--hard", self.base)
        ad.jobs_path("p").unlink()
        self.assertRaisesRegex(mc.Unavailable, "isn't recreated", ad.init, "p")
        self.assertRaisesRegex(mc.Unavailable, "isn't initialized", self.run_worker)
        self.assertFalse(ad.jobs_path("p").exists())
        self.assertEqual(self.head(), self.base)

    def test_it_can_still_be_set_up_before_the_first_approval(self):
        ad.jobs_path("p").unlink()
        self.queue()  # a request nobody has approved holds nothing to replay
        ad.init("p")
        self.assertEqual(ad.jobs("p"), [])


class Declines(Fixture):
    def test_a_manual_decline_closes_the_automatic_kind(self):
        self.approve(self.deploy(candidate=self.candidate)["id"], "declined")
        self.assertRaisesRegex(mc.Unavailable, "final for both", self.queue)
        self.assertEqual(ea.auto_listing("p", self.now), [])

    def test_an_automatic_decline_closes_the_manual_kind(self):
        self.decide(self.queue()["id"], "declined")
        self.assertRaisesRegex(mc.Unavailable, "final for both", self.deploy, candidate=self.candidate)
        self.assertEqual(ea.listing("p", self.now), [])
        self.assertEqual(self.scope()["result"], "submitted")


class LaterDeclines(Fixture):
    """Both kinds queued before either is decided."""

    def both(self):
        return self.queue()["id"], self.deploy(candidate=self.candidate)["id"]

    def refused(self, approve, pid):
        with self.assertRaisesRegex(oa.Conflict, "final for both"):
            approve(pid)

    def test_a_manual_decline_after_the_automatic_approval_blocks_the_worker(self):
        auto, manual = self.both()
        self.decide(auto)
        self.approve(manual, "declined")
        item = ea.auto_listing("p", self.now)[0]
        self.assertEqual(item["state"], "held")
        self.assertIn("final for both", item["why"])
        self.run_worker()
        self.assert_job("blocked", "final for both")

    def test_an_automatic_decline_after_the_manual_approval_holds_show(self):
        auto, manual = self.both()
        self.approve(manual)
        self.assertEqual(self.show_id(manual)["state"], "approved")
        self.decide(auto, "declined")
        self.assertEqual(self.state(manual), "held")
        self.held(manual, "final for both")

    def test_a_pending_counterpart_cannot_be_approved_afterwards(self):
        auto, manual = self.both()
        self.approve(manual, "declined")
        self.refused(self.decide, auto)
        self.run_worker()
        self.assertEqual((ad.jobs("p"), self.head()), ([], self.base))

    def test_nor_the_manual_one_after_an_automatic_decline(self):
        auto, manual = self.both()
        self.decide(auto, "declined")
        self.refused(self.approve, manual)

    def test_a_decline_during_the_final_checks_stops_the_merge(self):
        auto, manual = self.both()
        self.decide(auto)
        real, calls = ad.preflight, []

        def preflight(*args):
            real(*args)
            calls.append(1)
            if len(calls) == 2:
                self.approve(manual, "declined")

        with mock.patch.object(ad, "preflight", preflight):
            self.run_worker()
        self.assert_job("blocked", "final for both")
        self.assertIsNone(guard.read_marker(self.repo))

    def test_an_unreadable_other_store_holds_and_blocks(self):
        auto, manual = self.both()
        self.decide(auto)
        self.approve(manual)
        kept = oa.store_path("p", ea.BOOK).read_bytes()
        oa.store_path("p", ea.BOOK).write_bytes(b"not a store")
        self.assertEqual(ea.auto_listing("p", self.now)[0]["state"], "held")
        self.run_worker()
        self.assert_job("blocked", "manual requests don't allow it")
        oa.store_path("p", ea.BOOK).write_bytes(kept)
        oa.store_path("p", ea.AUTO_BOOK).write_bytes(b"not a store")
        self.held(manual, "approvals store")

    def test_a_decline_after_a_rollback_leaves_the_applied_record(self):
        auto, manual = self.both()
        self.decide(auto)
        self.run_worker()
        self.git("reset", "-q", "--hard", self.base)
        self.approve(manual, "declined")
        self.run_worker()
        self.assert_job("applied", head=self.base)


class CrashWindows(Fixture):
    def crash_before_applying(self):
        self.approved()
        real = ad._move

        def move(name, job, kind, *args):
            if kind == "applying":
                raise KeyboardInterrupt
            return real(name, job, kind, *args)

        with mock.patch.object(ad, "_move", move), self.assertRaises(KeyboardInterrupt):
            self.run_worker()
        self.assertEqual((self.job()["state"], guard.read_marker(self.repo)["state"]), ("intent", "applying"))
        self.assertTrue(guard.paused(self.repo))

    def test_a_record_written_before_the_job_was_marked_is_cleared_once_verified(self):
        self.crash_before_applying()
        self.run_worker()
        self.assert_job("applied")
        self.assertIsNone(guard.read_marker(self.repo))

    def test_that_record_stays_as_mixed_over_a_changed_path(self):
        self.crash_before_applying()
        self.write("engine/status.py", "local edit\n")
        self.run_worker()
        self.assert_job("waiting", "needs recovery")
        self.assertEqual(guard.read_marker(self.repo)["state"], "mixed")
        self.git("checkout", "-q", "--", "engine/status.py")
        self.run_worker()
        self.assert_job("applied")

    def test_a_record_left_after_the_job_finished_is_cleared(self):
        self.approved()
        with mock.patch.object(guard, "clear_marker", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.run_worker()
        self.assertEqual((self.job()["state"], guard.read_marker(self.repo)["state"]), ("applied", "applying"))
        self.run_worker()
        self.assertIsNone(guard.read_marker(self.repo))
        self.assert_job("applied")


class SecondCheck(Fixture):
    def during(self, before=None, after=None):
        """Run the worker with a change around its second preflight, the one after "applying"."""
        self.approved()
        real, calls = ad.preflight, []

        def preflight(*args):
            calls.append(1)
            if len(calls) == 2 and before:
                before()
            real(*args)
            if len(calls) == 2 and after:
                after()

        with mock.patch.object(ad, "preflight", preflight), mock.patch.object(ad, "fast_forward") as merge:
            self.run_worker()
        merge.assert_not_called()
        self.assertEqual(len(calls), 2)

    def test_switched_off_while_the_checkout_was_being_checked(self):
        self.during(after=lambda: self.cfg["dashboard"].update(automatic_deploy_enabled=False))
        self.assert_job("blocked", "off")
        self.assertIsNone(guard.read_marker(self.repo))

    def test_a_new_handoff_while_the_checkout_was_being_checked(self):
        self.during(after=lambda: self.handoff("handoff-0002"))
        self.assert_job("blocked", "taken over")
        self.assertIsNone(guard.read_marker(self.repo))

    def test_a_dirty_path_found_then_keeps_the_watcher_paused(self):
        self.during(before=lambda: self.write("engine/status.py", "local edit\n"))
        self.assert_job("blocked", "in the way")
        self.assertEqual((guard.paused(self.repo), self.job()["next"]), (guard.PAUSED["mixed"], ad.NEXT["mixed"]))
        self.git("checkout", "-q", "--", "engine/status.py")
        self.assertEqual(guard.paused(self.repo), "")


class Probe(Fixture):
    def test_the_probe_records_only_whether_the_pinned_checkpoint_could_be_read(self):
        self.assertFalse(ad.probed("p"))
        self.assertTrue(ad.probe("p"))
        self.assertTrue(ad.probed("p"))
        self.assertNotIn(self.session, (mc.auth_dir("p") / ad.PROBE).read_text())
        self.checkpoint.unlink()
        self.assertFalse(ad.probe("p"))
        self.assertFalse(ad.probed("p"))

    def test_the_jobs_launchd_would_run(self):
        job, probe = plistlib.loads(ad.plist("p")), plistlib.loads(ad.plist("p", True))
        self.assertEqual((job["StartInterval"], job["RunAtLoad"], job["ProgramArguments"][-2:]), (60, True, ["run", "p"]))
        self.assertEqual((probe["ProgramArguments"][-2:], "StartInterval" in probe), (["probe", "p"], False))
        self.assertEqual(job["ProgramArguments"][:3], probe["ProgramArguments"][:3])
        script = ROOT / "engine" / "install-approved-deploy.sh"
        self.assertEqual(subprocess.run(["/bin/bash", "-n", str(script)]).returncode, 0)


if __name__ == "__main__":
    unittest.main()


class AutomaticDashboard(Fixture):
    """The actual signed-in synthetic service uses the right receipt Book and shows execution results."""
    call, token, hidden = te.Page.call, te.Page.token, te.Page.hidden
    setup_fields, login_fields, sign_in = te.Page.setup_fields, te.Page.login_fields, te.Page.sign_in
    serve_page, form, post = te.Page.serve_page, te.Page.form, te.Page.post

    def test_tabs_sign_the_automatic_book_and_show_the_applied_job(self):
        self.serve_page()
        self.clock.now = self.now
        manual = self.deploy(candidate=self.candidate)["id"]
        automatic = self.queue()["id"]
        self.sign_in()
        page = self.call("GET", "/engineering")[2]
        self.assertIn(ea.AUTO_ALLOWS, page)
        self.assertIn(mc.esc(ea.ALLOWS["deploy"]), page)
        self.assertIn('action="/decide-auto-deploy"', page)
        self.assertLess(page.index('action="/decide-auto-deploy"'), page.rindex("Exact request and independent review evidence"))
        self.assertIn("Change the example", page)
        self.assertIn('id="n-engineering">2', page)
        form = self.form(automatic)
        self.assertEqual(self.post(form, "/decide-engineering"), 409)
        self.assertEqual(self.post({**form, "password": "wrong password"}, "/decide-auto-deploy"), 401)
        self.assertEqual(self.post(form, "/decide-auto-deploy"), 303)
        self.assertEqual(self.head(), self.base)
        self.assertEqual(len(ad.jobs("p")), 0)
        self.run_worker()
        self.assert_job("applied")
        page = self.call("GET", "/engineering")[2]
        self.assertIn("<summary>Applied deployments", page)
        self.assertIn("Recorded checkout:", page)
        self.assertIn(self.candidate, page)
        self.assertNotIn('action="/decide-auto-deploy"', page)
        self.assertIn(manual, page)


class AutomaticLocalLink(Fixture):
    """The same automatic approval tab is passwordless for explicitly local-link profiles."""
    call, hidden = te.LinkPage.call, te.LinkPage.hidden
    pair, pair_fields, pair_token = te.LinkPage.pair, te.LinkPage.pair_fields, te.LinkPage.pair_token
    serve_page, form, post = te.LinkPage.serve_page, te.LinkPage.form, te.LinkPage.post

    def test_passwordless_auto_receipt_uses_the_exact_signed_form(self):
        self.cfg["dashboard"]["owner_auth_mode"] = mc.LINK_MODE
        self.serve_page()
        self.clock.now = self.now
        pid = self.queue()["id"]
        self.pair()
        page = self.call("GET", "/engineering")[2]
        self.assertIn('action="/decide-auto-deploy"', page)
        self.assertNotIn('type="password"', page)
        form = self.form(pid)
        self.assertEqual(self.post({**form, "password": "unexpected"}, "/decide-auto-deploy"), 400)
        self.assertEqual(self.post(form, "/decide-auto-deploy"), 303)
        self.assertEqual(self.head(), self.base)
        items = ea.auto_listing("p", self.now)
        self.assertEqual(items[0]["receipt"]["auth_method"], mc.LINK_MODE)
        self.run_worker()
        self.assert_job("applied")

    def test_missing_or_corrupt_job_store_blocks_new_owner_approval(self):
        self.cfg["dashboard"]["owner_auth_mode"] = mc.LINK_MODE
        self.serve_page()
        self.clock.now = self.now
        pid = self.queue()["id"]
        self.pair()
        form = self.form(pid)
        cookie, self.cookie = self.cookie, ""
        try:
            with mock.patch.object(ad, "ready", side_effect=AssertionError("unauthenticated job read")):
                self.assertEqual(self.post(form, "/decide-auto-deploy"), 401)
        finally:
            self.cookie = cookie
        path = ad.jobs_path("p")
        path.unlink()
        for damage in ("missing", "corrupt"):
            if damage == "corrupt":
                path.write_bytes(b"not a job database")
                path.chmod(0o600)
            page = self.call("GET", "/engineering")[2]
            self.assertIn("Automatic deployment records are unavailable.", page)
            self.assertNotIn('action="/decide-auto-deploy"', page)
            self.assertEqual(self.post(form, "/decide-auto-deploy"), 503)
            self.assertIsNone(ea.auto_listing("p", self.now)[0]["receipt"])
            self.assertEqual(ad.summary(self.cfg, self.now)["problem"], "unavailable")

    def test_global_guard_pause_is_reported_even_when_auto_is_off(self):
        self.cfg["dashboard"]["owner_auth_mode"] = mc.LINK_MODE
        self.serve_page()
        self.clock.now = self.now
        self.pair()
        self.cfg["dashboard"]["automatic_deploy_enabled"] = False
        folder = guard.folder(self.repo)
        marker = folder / "state.json"
        marker.write_text("{")
        marker.chmod(0o600)
        path = self.cfg["data"].parent / "status-data.js"
        path.parent.mkdir(exist_ok=True)
        path.write_text("showStatus({});\n")
        path.chmod(0o600)
        code, _, body = self.call("GET", "/overview.json")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["deployment_guard"], {"paused": True, "reason": guard.PAUSED["unsafe"]})
        self.assertEqual(marker.read_text(), "{")
