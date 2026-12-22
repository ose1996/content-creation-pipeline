"""Skill approvals for private offline evaluation, from temporary stores and synthetic candidates only: a fictional
checkout, checkpoint, lead session, password and skill. The page is a loopback server on a spare port."""
import contextlib
import io
import json
import os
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
import model_controls as mc  # noqa: E402
import owner_approvals as oa  # noqa: E402
import owner_decisions  # noqa: E402
import test_model_controls as tm  # noqa: E402

SKILL = "example-skill"
FIELDS = {"provenance": "written for this test", "license": "own work", "review": "no independent review yet"}
CANONICAL = oa.canonical_root  # before a fixture replaces it
BODY = "---\nname: example-skill\n---\n\n# Example\n\n<script>alert(1)</script> [link](https://example.com)\n"


class Fixture(tm.Temp):
    def setUp(self):
        super().setUp()
        self.cfg["dashboard"]["owner_approvals_enabled"] = True
        self.repo = self.root / "repo"
        self.skills = self.repo / "workspace" / "skill-candidates"
        self.skills.mkdir(parents=True)
        self.selector = self.repo / "AGENTS.md"
        self.selector.write_text("# Rules\n\norchestrator: codex\n")
        self.checkpoint = self.root / "Start Here.md"
        self.session = "session-0001"
        self.handoff("handoff-0001")
        for p in (mock.patch.object(oa, "canonical_root", lambda: self.repo),
                  mock.patch.dict(os.environ, {"CODEX_THREAD_ID": self.session})):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("CLAUDECODE", None)  # patch.dict puts it back
        self.put("SKILL.md", BODY)
        self.now = 1_800_000_000.0

    def handoff(self, handoff):
        self.checkpoint.write_text(f"# Notes\n## Checkpoint · today\nLead Codex · session {self.session} · "
                                   f"handoff {handoff}\n")

    def put(self, path, text, skill=SKILL, mode=0o600):
        file = self.skills / skill / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        os.chmod(file, mode)
        return file

    def lead(self):
        lead = oa.verify_lead(self.checkpoint)
        oa.write_lead_state("p", lead, self.now)
        return lead

    def queue(self, skill=SKILL, **over):
        return oa.queue_skill("p", skill, self.lead(), {**FIELDS, **over}, self.now)

    def items(self):
        return oa.listing("p", self.now)

    def item(self, pid):
        return next(i for i in self.items() if i["id"] == pid)

    def rows(self, table):
        with contextlib.closing(sqlite3.connect(oa.store_path("p"))) as con:
            return con.execute(f"select * from {table}").fetchall()

    def command(self, command, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = oa.main([command, "p", *args, "--checkpoint", str(self.checkpoint)])
        return code, out.getvalue(), err.getvalue()


class Store(Fixture):
    def setUp(self):
        super().setUp()
        mc.init("p")
        oa.init("p")

    def approve(self, pid, choice="approved"):
        return oa.decide("p", pid, choice, lambda item: True, self.now)

    def test_private_explicit_store_and_a_fictional_or_foreign_one_is_refused(self):
        path = oa.store_path("p")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        with contextlib.closing(sqlite3.connect(path)) as con:
            self.assertEqual(con.execute("pragma journal_mode").fetchone()[0], "delete")
            for sql in ("update meta set mode = 'fictional'", "delete from meta",
                        "insert into proposals values ('x','deploy','n',null,1,'{}','d','t')"):
                with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                    con.execute(sql)
        with self.assertRaises(owner_decisions.DecisionError):  # the fictional core never takes the real store
            owner_decisions.OwnerDecisionStore(path, owner_id="owner", authenticator=lambda c: None,
                                               clock=lambda: None, current_state=lambda: None)
        path.unlink()
        with self.assertRaises(mc.Unavailable):
            oa.listing("p", self.now)
        self.assertFalse(path.exists())  # never created by use
        owner_decisions.OwnerDecisionStore(path, owner_id="owner", authenticator=lambda c: None, clock=lambda: None,
                                           current_state=lambda: None)
        os.chmod(path, 0o600)
        for use in (lambda: oa.listing("p", self.now), lambda: oa.init("p"), self.queue):
            with self.assertRaises(mc.Unavailable):
                use()

    def test_the_lead_is_the_selector_the_checkpoint_and_this_session(self):
        self.assertEqual(oa.verify_lead(self.checkpoint)["handoff"], "handoff-0001")
        good, selector = self.checkpoint.read_text(), self.selector.read_text()
        for text in ("", good + good, good.replace(self.session, "session-9999"), good.replace("Codex", "Claude")):
            self.checkpoint.write_text(text)
            with self.assertRaises(mc.Unavailable, msg=text):
                oa.verify_lead(self.checkpoint)
        self.checkpoint.write_text(good)
        for text in ("orchestrator: claude\n", selector + "orchestrator: codex\n", "no selector\n"):
            self.selector.write_text(text)
            with self.assertRaises(mc.Unavailable, msg=text):
                oa.verify_lead(self.checkpoint)
        self.selector.write_text(selector)
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(mc.Unavailable):
            oa.verify_lead(self.checkpoint)  # a Claude worker that inherited the lead's thread variable

    def test_the_main_checkout_is_found_from_a_worktree(self):
        import common
        tree = self.root / "tree"
        tree.mkdir()
        (tree / ".git").write_text(f"gitdir: {self.repo}/.git/worktrees/tree\n")
        with mock.patch.object(common, "ROOT", tree):
            self.assertEqual(CANONICAL(), self.repo)

    def test_the_tree_is_bounded_and_refused_whole(self):
        digest, _ = oa.snapshot(SKILL)
        self.assertEqual(oa.snapshot(SKILL)[0], digest)
        os.chmod(self.skills / SKILL / "SKILL.md", 0o700)
        self.assertNotEqual(oa.snapshot(SKILL)[0], digest)  # the executable bit is part of the bytes approved
        self.put("scripts/run.py", "print(1)\n")
        _, files = oa.snapshot(SKILL)
        self.assertEqual([(f["path"], oa.is_script(f)) for f in files], [("SKILL.md", True), ("scripts/run.py", True)])

        def refused(why):
            with self.assertRaises(mc.Unavailable, msg=why):
                oa.snapshot(SKILL)

        base = self.skills / SKILL
        for path, text in (("extra.md", "x"), (".hidden", "x"), ("references/a.bin", "x"), ("references/b.md", "a\0b"),
                           ("references/big.md", "x" * (oa.MAX_FILE + 1)), ("references/a b.md", "x"),
                           ("references/x/y/z/w/deep.md", "x")):
            file = self.put(path, text)
            refused(path)
            file.unlink()
            for folder in (file.parent, *file.parent.parents):
                if folder != base and base in folder.parents and not any(folder.iterdir()):
                    folder.rmdir()
        (base / "link.md").symlink_to(base / "SKILL.md")
        refused("symlink")
        (base / "link.md").unlink()
        os.link(base / "SKILL.md", self.root / "hard")
        refused("hard link")
        (self.root / "hard").unlink()
        os.chmod(base / "SKILL.md", 0o666)
        refused("others can write it")
        os.chmod(base / "SKILL.md", 0o600)
        self.put("references/a.md", "x")
        listdir, stat_ = os.listdir, os.stat
        with mock.patch.object(oa.os, "listdir", lambda fd: [n for x in listdir(fd) for n in
                                                              ((x, "A.md") if x == "a.md" else (x,))]), \
                mock.patch.object(oa.os, "stat", lambda n, **k: stat_("a.md" if n == "A.md" else n, **k)):
            refused("case collision")
        (base / "SKILL.md").unlink()
        refused("no SKILL.md")
        for name in ("../x", "a/b", "A", ""):
            with self.assertRaises(mc.Unavailable):
                oa.snapshot(name)

    def test_a_credential_hit_stores_nothing_and_never_says_the_value(self):
        secret = "ghp_" + "a1B2" * 8
        self.put("references/notes.md", f"use {secret} here\n")
        self.lead()
        code, out, err = self.command("queue-skill", SKILL, "--provenance", "p", "--license", "l", "--review", "r")
        self.assertEqual(code, 1)
        self.assertIn("rule github-token matched in references/notes.md", err)
        self.assertNotIn(secret, out + err)
        self.assertEqual((self.rows("proposals"), self.rows("snapshots"), self.rows("events")), ([], [], []))
        self.assertNotIn(secret.encode(), oa.store_path("p").read_bytes())
        (self.skills / SKILL / "references" / "notes.md").unlink()
        with self.assertRaises(mc.Unavailable):
            self.queue(review=f"see {secret}")
        self.assertEqual(self.rows("proposals"), [])

    def test_changed_bytes_replace_pending_and_declined_is_final(self):
        first = self.queue()
        self.put("SKILL.md", BODY + "more\n")
        second = self.queue()
        self.assertEqual((second["revision"], second["result"]), (2, "submitted"))
        self.assertEqual(self.item(first["id"])["state"], "superseded")
        self.assertEqual(self.item(second["id"])["state"], "pending")
        self.put("SKILL.md", BODY)  # back to the first bytes: the same proposal, current again
        again = self.queue()
        self.assertEqual((again["id"], again["revision"], again["result"]), (first["id"], 1, "revalidated"))
        self.assertEqual(self.item(second["id"])["state"], "superseded")
        self.approve(first["id"], "declined")
        events = len(self.rows("events"))
        self.assertEqual(self.queue()["result"], "declined")
        self.assertEqual(len(self.rows("events")), events)
        with self.assertRaises(oa.Conflict):
            self.approve(first["id"])
        self.put("SKILL.md", BODY + "third\n")
        third = self.queue()
        self.assertEqual([self.item(x)["state"] for x in (first["id"], third["id"])], ["declined", "pending"])
        self.assertEqual(len(self.rows("proposals")), 3)

    def test_a_handoff_renewal_carries_an_approval_only_when_nothing_changed(self):
        pid = self.queue()["id"]
        receipt = self.approve(pid)
        self.assertEqual(oa.show("p", SKILL, self.lead(), self.now)["state"], "approved")
        self.handoff("handoff-0002")
        with self.assertRaisesRegex(mc.Unavailable, "earlier handoff"):
            oa.show("p", SKILL, self.lead(), self.now)
        self.assertEqual(self.item(pid)["state"], "held")
        self.assertEqual(oa.revalidate("p", SKILL, self.lead(), self.now)[0]["result"], "revalidated")
        self.assertEqual(oa.show("p", SKILL, self.lead(), self.now)["state"], "approved")
        item = self.item(pid)
        self.assertEqual((item["events"][-1]["from_handoff"], item["handoff"]), ("handoff-0001", "handoff-0002"))
        self.assertEqual(item["receipt"], receipt)  # the decision itself is never remade or altered
        self.assertEqual(self.queue(license="something else")["result"], "held")
        self.assertEqual((self.item(pid)["state"], self.item(pid)["receipt"]), ("held", receipt))
        with self.assertRaises(mc.Unavailable):
            oa.show("p", SKILL, self.lead(), self.now)
        self.assertEqual(oa.revalidate("p", SKILL, self.lead(), self.now)[0]["result"], "held")
        self.assertEqual(self.item(pid)["state"], "held")
        self.assertEqual(self.queue()["result"], "revalidated")  # exactly the original evidence again
        self.put("SKILL.md", BODY + "edited\n")
        self.assertEqual(oa.revalidate("p", SKILL, self.lead(), self.now)[0]["result"], "held")
        self.assertIn("bytes differ", self.item(pid)["why"])
        with self.assertRaisesRegex(mc.Unavailable, "never queued"):  # no approval transfers to new bytes
            oa.show("p", SKILL, self.lead(), self.now)
        self.assertEqual(len(self.rows("receipts")), 1)

    def test_status_counts_only_what_can_be_decided_and_never_claims_zero_blindly(self):
        self.queue()
        self.assertEqual(oa.summary(self.cfg, self.now), {"pending": 1, "problem": None})
        self.assertNotIn(SKILL, json.dumps(oa.summary(self.cfg, self.now)))
        unavailable = {"pending": None, "problem": "unavailable"}
        later = self.now + oa.BINDING_TTL
        oa.write_lead_state("p", oa.verify_lead(self.checkpoint), later)
        self.assertEqual(oa.summary(self.cfg, later)["pending"], 0)  # expired
        self.assertEqual(oa.listing("p", later)[0]["state"], "expired")
        self.lead()
        self.put("SKILL.md", "changed\n")
        self.assertEqual(oa.summary(self.cfg, self.now)["pending"], 0)  # held
        self.assertEqual(self.items()[0]["state"], "held")
        self.assertEqual(oa.summary(self.cfg, self.now + oa.LEAD_TTL), unavailable)  # the lead record ran out
        (mc.auth_dir("p") / oa.LEAD_STATE).unlink()
        self.assertEqual(oa.summary(self.cfg, self.now), unavailable)
        self.assertEqual(self.items()[0]["why"], "No current lead is recorded and verified.")
        self.lead()
        self.selector.write_text("orchestrator: claude\n")
        self.assertEqual(oa.summary(self.cfg, self.now), unavailable)
        self.selector.write_text("orchestrator: codex\n")
        # an interrupted write leaves a journal a reader may not play back
        subprocess.run([sys.executable, "-c", (
            "import os, sqlite3, sys\n"
            "con = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "con.execute('pragma cache_size = 1'); con.execute('begin immediate')\n"
            "for i in range(200): con.execute(\"insert into events (proposal, kind, at, detail) values "
            "('x', 'n', 't', ?)\", ('y' * 2000,))\n"
            "os._exit(0)\n"), str(oa.store_path("p"))], check=True)
        journal = oa.store_path("p").with_name(oa.STORE + "-journal")
        self.assertTrue(journal.exists())
        self.assertEqual(oa.summary(self.cfg, self.now), unavailable)
        self.assertTrue(journal.exists())
        self.queue()  # a writer recovers it, and the interrupted rows are gone
        self.assertEqual(len([r for r in self.rows("events") if r[1] == "x"]), 0)
        oa.store_path("p").write_bytes(b"not a database")
        self.assertEqual(oa.summary(self.cfg, self.now), unavailable)

    def test_the_commands(self):
        for args in (["queue-skill", "p", SKILL, "--checkpoint", "c", "--action", "deploy"], ["approve", "p"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                oa.main(args)
        with mock.patch.object(oa.time, "time", lambda: self.now):
            screens = ("--screen", "3/3 synthetic text screens", "--screen-digest",
                       oa.snapshot(SKILL)[1][0]["sha256"])
            code, out, err = self.command("queue-skill", SKILL, "--provenance", "p", "--license", "l", "--review", "r",
                                      *screens)
            self.assertEqual(code, 0, err)
            pid = json.loads(out)["id"]
            self.assertEqual(self.command("show", SKILL)[0], 1)
            self.approve(pid)
            code, out, err = self.command("show", SKILL)
            self.assertEqual((code, json.loads(out)["allows"]), (0, oa.ALLOWS), err)
            self.cfg["dashboard"]["owner_approvals_enabled"] = "yes"
            for command in (("lead",), ("init",), ("show", SKILL), ("revalidate", SKILL)):
                code, _, err = self.command(*command)
                self.assertEqual((code, "off in this profile" in err), (1, True), command)


class Page(Fixture):
    call, token, hidden = tm.Web.call, tm.Web.token, tm.Web.hidden
    setup_fields, login_fields, sign_in = tm.Web.setup_fields, tm.Web.login_fields, tm.Web.sign_in

    def setUp(self):
        super().setUp()
        mc.init("p")
        oa.init("p")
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

    def form(self, pid, choice="approved", password=tm.PASSWORD):
        page = self.call("GET", "/approvals")[2]
        form = page.split(f'name="id" value="{pid}"')[1]
        return {"csrf": self.hidden(page, "csrf"), "id": pid, "challenge": self.hidden(form, "challenge"),
                "choice": choice, "password": password}

    def post(self, fields):
        return self.call("POST", "/decide", fields)

    def test_two_outcomes_replay_and_conflict(self):
        first = self.queue()["id"]
        self.put("SKILL.md", BODY, skill="other-skill")
        second = self.queue("other-skill")["id"]
        self.sign_in()
        self.assertIn('href="/approvals"', self.call("GET", "/")[2])
        status, headers, page = self.call("GET", "/approvals")
        self.assertEqual((status, headers["Cache-Control"], headers["X-Frame-Options"]), (200, "no-store", "DENY"))
        self.assertIn("form-action 'self'", headers["Content-Security-Policy"])
        self.assertIn("&lt;script&gt;alert(1)", page)
        self.assertNotIn("<script", page)
        self.assertNotIn('href="https://', page)
        self.assertIn(oa.NEVER, page)
        self.assertRegex(page, r'<form method="post" action="/decide">(<input type="hidden"[^>]*>)+<button disabled hidden>')
        yes, no = self.form(first), self.form(second, "declined")
        before = self.rows("events")
        self.assertEqual((self.post(yes)[0], self.post(no)[0]), (303, 303))
        self.assertEqual(sorted(json.loads(r[1])["choice"] for r in self.rows("receipts")), ["approved", "declined"])
        events = self.rows("events")
        self.assertEqual(len(events), len(before) + 2)
        self.assertEqual(self.post(yes)[0], 303)  # the same choice again: the same receipt, nothing new
        self.assertEqual(self.post({**yes, "choice": "declined"})[0], 409)
        self.assertEqual(self.post({**no, "choice": "approved"})[0], 409)
        self.assertEqual((self.rows("events"), len(self.rows("receipts"))), (events, 2))
        page = self.call("GET", "/approvals")[2]
        self.assertNotIn('action="/decide"', page)

    def test_a_decision_needs_the_password_the_session_and_the_proposal_as_shown(self):
        pid = self.queue()["id"]
        self.sign_in()
        fields = self.form(pid)
        self.assertEqual(self.post({**fields, "password": "wrong password 1"})[0], 401)
        self.assertEqual(self.post({**fields, "csrf": "wrong"})[0], 403)
        self.assertEqual(self.post({**fields, "challenge": "1." + "0" * 64})[0], 409)
        self.assertEqual(self.post({**fields, "choice": "activate"})[0], 400)
        self.assertEqual(self.post({**fields, "action": "deploy"})[0], 400)
        self.assertEqual(self.call("GET", "/decide")[0], 404)
        self.clock.now += mc.NONCE_TTL + 1
        self.assertEqual(self.post(fields)[0], 409)  # the form expired
        fields = self.form(pid)
        self.put("SKILL.md", BODY + "changed after it was shown\n")
        self.assertEqual(self.post(fields)[0], 409)
        self.assertIn("changed", self.call("GET", "/approvals")[2])
        self.put("SKILL.md", BODY)
        self.handoff("handoff-0002")
        oa.revalidate("p", SKILL, self.lead(), self.now)
        self.assertEqual(self.post(fields)[0], 409)  # made for the earlier handoff
        fields, real = self.form(pid), mc._hash

        def reset_first(password, salt):
            digest = real(password, salt)
            mc.reset("p")
            return digest

        with mock.patch.object(mc, "_hash", side_effect=reset_first):
            self.assertEqual(self.post(fields)[0], 401)
        self.assertEqual(self.rows("receipts"), [])
        self.cookie = ""
        self.assertEqual(self.post(fields)[0], 401)

    def test_the_sign_in_store_is_held_first_and_timeouts_and_crashes_roll_back(self):
        pid = self.queue()["id"]
        self.sign_in()
        fields = self.form(pid)
        blocker = sqlite3.connect(oa.store_path("p"), isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("begin exclusive")
        self.assertEqual(self.post(fields)[0], 503)
        blocker.execute("rollback")
        with mock.patch.object(oa, "_event", side_effect=RuntimeError("crash between the receipt and the event")):
            self.assertEqual(self.post(fields)[0], 500)
        self.assertEqual(self.rows("receipts"), [])
        real, held = oa.decide, []

        def decide(*args):
            with contextlib.closing(sqlite3.connect(mc.auth_path("p"), timeout=0, isolation_level=None)) as con:
                try:
                    con.execute("begin exclusive")
                except sqlite3.OperationalError:
                    held.append(True)
            real(*args)
            raise RuntimeError("stopped after the commit, before the answer")

        with mock.patch.object(oa, "decide", side_effect=decide):
            self.assertEqual(self.post(fields)[0], 500)
        self.assertEqual((held, len(self.rows("receipts"))), ([True], 1))
        receipt, events = self.rows("receipts"), self.rows("events")
        self.assertEqual(self.post(fields)[0], 303)
        self.assertEqual((self.rows("receipts"), self.rows("events")), (receipt, events))

    def test_a_source_link_and_a_hidden_character_are_shown_but_a_link_is_never_approved(self):
        lead = self.lead()
        pid = oa.queue_source("p", "linked-skill", lead,
                              {**FIELDS, "source_url": "https://example.com/skill", "source_revision": "abc123",
                               "claimed_digest": "a" * 64}, self.now)["id"]
        self.put("references/long.md", "safe \u202e reversed " + "x" * oa.PREVIEW)
        shown = self.queue()["id"]
        csrf, _ = self.sign_in()
        page = self.call("GET", "/approvals")[2]
        self.assertEqual(self.item(pid)["state"], "held")
        self.assertIn("https://example.com/skill", page)
        self.assertNotIn(f'name="id" value="{pid}"', page)
        self.assertIn("\u27e8U+202E\u27e9", page)
        self.assertNotIn("\u202e", page)
        self.assertIn("Truncated:", page)
        sid = self.cookie.split("=", 1)[1]
        forged = self.s.challenge(sid, mc.auth_state("p")[1], self.item(pid))
        fields = {"csrf": csrf, "id": pid, "challenge": forged, "choice": "approved", "password": tm.PASSWORD}
        self.assertEqual(self.post(fields)[0], 409)
        self.assertEqual(self.rows("receipts"), [])
        self.assertIn(f'name="id" value="{shown}"', page)

    def test_off_has_no_route_link_or_store_access(self):
        pid = self.queue()["id"]
        csrf, _ = self.sign_in()
        fields = self.form(pid)
        for flag in (False, "yes", None):
            self.cfg["dashboard"]["owner_approvals_enabled"] = flag
            with mock.patch.object(oa, "_store", side_effect=AssertionError("the store was opened")):
                self.assertEqual(self.call("GET", "/approvals")[0], 404)
                self.assertEqual(self.post(fields)[0], 404)
                self.assertNotIn("/approvals", self.call("GET", "/")[2])
                self.assertIsNone(oa.summary(self.cfg, self.now))
        self.assertEqual(self.rows("receipts"), [])


if __name__ == "__main__":
    unittest.main()
