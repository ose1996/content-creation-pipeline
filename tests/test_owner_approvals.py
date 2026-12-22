"""Skill approvals for private offline evaluation, from temporary stores and synthetic candidates only: a fictional
checkout, checkpoint, lead session, password and skill. The page is a loopback server on a spare port."""
import contextlib
import importlib.util
import io
import hashlib
import json
import os
import sqlite3
import struct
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
        self.cfg["dashboard"]["owner_approvals_checkpoint"] = str(self.checkpoint)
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
        lead = oa.verify_lead("p")
        oa.record_lead("p", lead, self.now)
        return lead

    def init(self):
        oa.init("p", oa.verify_lead("p"), self.now)

    def show(self):
        return oa.show("p", SKILL, self.lead(), lambda: self.now, lambda: True)

    def queue(self, skill=SKILL, **over):
        return oa.queue_skill("p", skill, self.lead(), {**FIELDS, **over}, self.now)

    def items(self):
        return oa.listing("p", self.now)

    def item(self, pid):
        return next(i for i in self.items() if i["id"] == pid)

    def rows(self, table):
        with contextlib.closing(sqlite3.connect(oa.store_path("p"))) as con:
            return con.execute(f"select * from {table}").fetchall()

    def forge(self, table, sql, *values):
        """What someone who can write the file could do: drop a guard, change a row, restore the schema."""
        with contextlib.closing(sqlite3.connect(oa.store_path("p"), isolation_level=None)) as con:
            for verb in ("update", "delete"):
                con.execute(f"drop trigger {table}_no_{verb}")
            con.execute(sql, values)
            for statement in oa.STATEMENTS:
                if statement.startswith((f"create trigger {table}_no_",)):
                    con.execute(statement)

    def command(self, command, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = oa.main([command, "p", *args, "--checkpoint", str(self.checkpoint)])
        return code, out.getvalue(), err.getvalue()


class Store(Fixture):
    def setUp(self):
        super().setUp()
        mc.init("p")
        self.init()

    def approve(self, pid, choice="approved"):
        return oa.decide("p", pid, choice, lambda item: True, lambda: self.now, lambda: True)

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
        for use in (lambda: oa.listing("p", self.now), self.init, self.queue):
            with self.assertRaises(mc.Unavailable):
                use()

    def test_the_lead_is_the_selector_the_checkpoint_and_this_session(self):
        self.assertEqual(oa.verify_lead("p")["handoff"], "handoff-0001")
        good, selector = self.checkpoint.read_text(), self.selector.read_text()
        for text in ("", good + good, good.replace(self.session, "session-9999"), good.replace("Codex", "Claude")):
            self.checkpoint.write_text(text)
            with self.assertRaises(mc.Unavailable, msg=text):
                oa.verify_lead("p")
        self.checkpoint.write_text(good)
        for text in ("orchestrator: claude\n", selector + "orchestrator: codex\n", "no selector\n"):
            self.selector.write_text(text)
            with self.assertRaises(mc.Unavailable, msg=text):
                oa.verify_lead("p")
        self.selector.write_text(selector)
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), self.assertRaises(mc.Unavailable):
            oa.verify_lead("p")  # a Claude worker that inherited the lead's thread variable

    def test_the_main_checkout_is_found_from_a_worktree(self):
        import common
        tree = self.root / "tree"
        tree.mkdir()
        (self.repo / ".git").mkdir()
        (tree / ".git").write_text(f"gitdir: {self.repo}/.git/worktrees/tree\n")
        with mock.patch.object(common, "ROOT", tree):
            self.assertEqual(CANONICAL(), self.repo)

    def test_only_the_profiles_checkpoint_counts_and_the_store_stays_bound_to_it(self):
        pid = self.queue()["id"]
        self.approve(pid)
        pending = self.put("SKILL.md", BODY, skill="other-skill") and self.queue("other-skill")["id"]
        lead, good = oa.verify_lead("p"), str(self.checkpoint)
        forged = self.root / "forged.md"
        forged.write_text(self.checkpoint.read_text())  # the same format, lead and inherited session
        os.chmod(forged, 0o600)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(oa.main(["lead", "p", "--checkpoint", str(forged)]), 1)
        self.assertIn("isn't the trusted checkpoint", err.getvalue())
        with mock.patch.object(oa.time, "time", lambda: self.now), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(oa.main(["lead", "p"]), 0)  # no path needed
        tables = ("proposals", "events", "receipts", "leads")
        before = [self.rows(t) for t in tables]
        uses = (self.lead, self.items, self.init, self.show, lambda: self.approve(pending),
                lambda: oa.revalidate("p", SKILL, lead, self.now),
                lambda: oa.show("p", SKILL, lead, lambda: self.now, lambda: True))
        for value in (str(forged), None, "", "Start Here.md", f"{self.root}//Start Here.md",
                      f"{self.root}/x/../Start Here.md", 7):
            self.cfg["dashboard"]["owner_approvals_checkpoint"] = value
            for use in uses:
                with self.assertRaises(mc.Unavailable, msg=value):
                    use()
            self.assertEqual(oa.summary(self.cfg, self.now), {"pending": None, "problem": "unavailable"}, value)
        del self.cfg["dashboard"]["owner_approvals_checkpoint"]
        with self.assertRaises(mc.Unavailable):
            self.items()
        self.cfg["dashboard"]["owner_approvals_checkpoint"] = good
        self.assertEqual([self.rows(t) for t in tables], before)

        def refused(why):
            with self.assertRaises(mc.Unavailable, msg=why):
                oa.verify_lead("p")

        os.chmod(self.checkpoint, 0o666)
        refused("others can write the file")
        os.chmod(self.checkpoint, 0o600)
        os.chmod(self.root, 0o777)
        refused("others can change the folder")
        os.chmod(self.root, 0o700)
        real = self.root / "real.md"
        self.checkpoint.rename(real)
        self.checkpoint.symlink_to(real)
        refused("a link")
        self.checkpoint.unlink()
        (self.root / "folder").mkdir(mode=0o700)
        (self.root / "linked").symlink_to(self.root / "folder")
        real.rename(self.root / "folder" / "c.md")
        self.cfg["dashboard"]["owner_approvals_checkpoint"] = str(self.root / "linked" / "c.md")
        refused("a linked folder")

    def slow(self, advance, on_call=1):
        """The candidate takes `advance` seconds to read, from its on_call-th read."""
        real, calls, at = oa.snapshot, [], [self.now]

        def snapshot(skill):
            calls.append(skill)
            if len(calls) == on_call:
                at[0] += advance
            return real(skill)

        return mock.patch.object(oa, "snapshot", snapshot), lambda: at[0]

    def test_time_that_passes_during_show_or_a_decision_counts(self):
        pid = self.queue()["id"]
        patch, clock = self.slow(oa.LEAD_TTL)
        with patch, self.assertRaises(oa.Conflict):  # the lead record runs out while the bytes are read
            oa.decide("p", pid, "approved", lambda item: True, clock, lambda: True)
        self.assertEqual(self.rows("receipts"), [])
        self.approve(pid)
        lead = oa.verify_lead("p")
        patch, clock = self.slow(oa.LEAD_TTL, on_call=2)
        with patch, self.assertRaisesRegex(mc.Unavailable, "missing, expired"):
            oa.show("p", SKILL, lead, clock, lambda: True)
        # a fresh lead record just before the binding runs out: only the binding expires during the read
        self.now += oa.BINDING_TTL - 10
        self.lead()
        patch, clock = self.slow(20, on_call=2)
        self.assertEqual(oa.show("p", SKILL, lead, lambda: self.now, lambda: True)["state"], "approved")
        with patch, self.assertRaisesRegex(mc.Unavailable, "expired"):
            oa.show("p", SKILL, lead, clock, lambda: True)
        self.put("SKILL.md", BODY, skill="other-skill")
        other = self.queue("other-skill")["id"]
        self.now += oa.BINDING_TTL - 10
        self.lead()
        patch, clock = self.slow(20)
        with patch, self.assertRaisesRegex(oa.Conflict, "Expired"):
            oa.decide("p", other, "approved", lambda item: True, clock, lambda: True)
        self.assertEqual(len(self.rows("receipts")), 1)

    def test_show_needs_the_matching_unexpired_lead_record(self):
        pid = self.queue()["id"]
        self.approve(pid)
        lead = oa.verify_lead("p")
        ask = lambda now=self.now: oa.show("p", SKILL, lead, lambda: now, lambda: True)  # noqa: E731
        self.assertEqual(ask()["state"], "approved")
        with self.assertRaisesRegex(mc.Unavailable, "missing, expired or not this lead"):
            ask(self.now + oa.LEAD_TTL)
        row = json.loads(self.rows("leads")[-1][1])
        for bad in ({**row, "handoff": "handoff-9999"}, {**row, "session": "session-9999"}, {**row, "schema": True},
                    {**row, "expires": row["expires"] + 1}, {**row, "extra": 1}):
            self.forge("leads", "insert into leads (record) values (?)", json.dumps(bad))
            with self.assertRaises(mc.Unavailable, msg=bad):
                ask()
        with self.assertRaisesRegex(mc.Unavailable, "off"):
            self.lead()
            oa.show("p", SKILL, lead, lambda: self.now, lambda: False)
        real, calls = oa.verify_lead, []

        def moves(name):  # the handoff changes while the answer is being worked out
            calls.append(1)
            self.handoff("handoff-0002")
            return real(name)

        with mock.patch.object(oa, "verify_lead", moves), self.assertRaises(mc.Unavailable):
            ask()
        self.assertTrue(calls)

    def test_a_lead_that_changes_during_a_write_rolls_it_back(self):
        pid = self.queue()["id"]
        self.approve(pid)
        tables = ("proposals", "events", "receipts", "leads")
        before = [self.rows(t) for t in tables]
        real = oa._event

        def moves(*args):
            real(*args)
            self.handoff("handoff-0003")

        lead = self.lead()
        before = [self.rows(t) for t in tables]
        with mock.patch.object(oa, "_event", moves):
            with self.assertRaisesRegex(mc.Unavailable, "isn't the lead|lead changed"):
                oa.revalidate("p", SKILL, lead, self.now)
        self.assertEqual([self.rows(t) for t in tables], before)
        self.handoff("handoff-0001")

        def off(*args):
            real(*args)
            self.cfg["dashboard"]["enabled"] = False

        with mock.patch.object(oa, "_event", off), self.assertRaisesRegex(mc.Unavailable, "off"):
            oa.revalidate("p", SKILL, lead, self.now)
        self.assertEqual([self.rows(t) for t in tables], before)
        with self.assertRaisesRegex(mc.Unavailable, "off"):  # the dashboard written off is off everywhere
            self.lead()
        self.assertIsNone(oa.summary(self.cfg, self.now))
        self.assertEqual([self.rows(t) for t in tables], before)

    def test_the_lead_record_waits_for_a_decision_being_saved(self):
        pid = self.queue()["id"]
        lead, real, seen = oa.verify_lead("p"), oa._event, []

        def during(*args):
            try:
                oa.record_lead("p", lead, self.now)
            except mc.Unavailable:
                seen.append("waited")
            real(*args)

        with mock.patch.object(oa, "_event", during):
            self.approve(pid)
        self.assertEqual(seen, ["waited"])

    def test_a_repeated_choice_keeps_the_original_sign_in_method(self):
        pid = self.queue()["id"]
        first = self.approve(pid)
        again = oa.decide("p", pid, "approved", lambda item: True, lambda: self.now, lambda: True, None, "local-link")
        self.assertEqual((again, again["auth_method"], len(self.rows("receipts"))), (first, "password", 1))

    def test_a_damaged_or_contradicted_receipt_is_refused(self):
        pid = self.queue()["id"]
        good = self.approve(pid)
        stored = self.rows("receipts")[0][1]
        self.assertEqual(good["auth_method"], "password")
        changes = [{"auth_method": "biometric"}, {"auth_method": None}, {"choice": "declined"}, {"choice": "maybe"}, {"profile": "other"}, {"name": "other"},
                   {"digest": "0" * 64}, {"revision": True}, {"evidence_digest": "0" * 64}, {"scope": "everything"},
                   {"at": "soon"}, {"handoff": "handoff-9999"}, {"binding": {**good["binding"], "seq": 99}},
                   {"extra": 1}]
        for bad in [json.dumps({**good, **c}) for c in changes] + ["not json", "[]"]:
            self.forge("receipts", "update receipts set receipt = ?", bad)
            for use in (self.show, self.items, lambda: oa.revalidate("p", SKILL, self.lead(), self.now),
                        lambda: self.approve(pid)):
                with self.assertRaises(mc.Unavailable, msg=bad):
                    use()
        self.forge("receipts", "update receipts set receipt = ?", stored)
        self.assertEqual(self.show()["state"], "approved")
        self.forge("receipts", "delete from receipts")  # a decision event with no receipt
        with self.assertRaises(mc.Unavailable):
            self.show()

    def test_a_damaged_or_missing_snapshot_is_refused(self):
        pid = self.queue()["id"]
        stored = self.rows("snapshots")[0][1]
        one = json.loads(stored)[0]
        bad = [[{**one, "text": one["text"] + "x"}], [{**one, "size": one["size"] + 1}], [{**one, "exec": 0}],
               [{**one, "path": "../SKILL.md"}], [one, one], [], [{**one, "extra": 1}]]
        for files in [json.dumps(f) for f in bad] + [None]:
            if files is None:
                self.forge("snapshots", "delete from snapshots")
            else:
                self.forge("snapshots", "update snapshots set tree = ?", files)
            for use in (self.items, lambda: self.approve(pid), lambda: oa.revalidate("p", SKILL, self.lead(), self.now),
                        self.show):
                with self.assertRaises(mc.Unavailable, msg=files):
                    use()
        self.assertEqual(self.rows("receipts"), [])

    def test_the_tree_digest_format_is_pinned(self):
        files = [{"path": p, "exec": x, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()}
                 for p, x, d in (("scripts/run.py", True, b"print(1)\n"), ("SKILL.md", False, b"# a\n"))]
        want = hashlib.sha256(b"content-studio-skill-tree-v1\n")
        for f in (files[1], files[0]):  # ordered by the path's bytes
            path = f["path"].encode()
            want.update(struct.pack(">I", len(path)) + path + bytes([f["exec"]]) + struct.pack(">Q", f["size"])
                        + bytes.fromhex(f["sha256"]))
        self.assertEqual(oa.tree_digest(files), want.hexdigest())
        self.assertEqual(oa.tree_digest(files), "a1768e1ae9d69726ec4b895c0717e62266d5a79a83d37bbf513743835be89f71")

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
        self.assertEqual(self.show()["state"], "approved")
        self.handoff("handoff-0002")
        with self.assertRaisesRegex(mc.Unavailable, "earlier handoff"):
            self.show()
        self.assertEqual(self.item(pid)["state"], "held")
        self.assertEqual(oa.revalidate("p", SKILL, self.lead(), self.now)[0]["result"], "revalidated")
        self.assertEqual(self.show()["state"], "approved")
        item = self.item(pid)
        self.assertEqual((item["events"][-1]["from_handoff"], item["handoff"]), ("handoff-0001", "handoff-0002"))
        self.assertEqual(item["receipt"], receipt)  # the decision itself is never remade or altered
        self.assertEqual(self.queue(license="something else")["result"], "held")
        self.assertEqual((self.item(pid)["state"], self.item(pid)["receipt"]), ("held", receipt))
        with self.assertRaises(mc.Unavailable):
            self.show()
        self.assertEqual(oa.revalidate("p", SKILL, self.lead(), self.now)[0]["result"], "held")
        self.assertEqual(self.item(pid)["state"], "held")
        self.assertEqual(self.queue()["result"], "revalidated")  # exactly the original evidence again
        self.put("SKILL.md", BODY + "edited\n")
        self.assertEqual(oa.revalidate("p", SKILL, self.lead(), self.now)[0]["result"], "held")
        self.assertIn("bytes differ", self.item(pid)["why"])
        with self.assertRaisesRegex(mc.Unavailable, "never queued"):  # no approval transfers to new bytes
            self.show()
        self.assertEqual(len(self.rows("receipts")), 1)

    def test_status_counts_only_what_can_be_decided_and_never_claims_zero_blindly(self):
        self.queue()
        self.assertEqual(oa.summary(self.cfg, self.now), {"pending": 1, "problem": None})
        self.assertNotIn(SKILL, json.dumps(oa.summary(self.cfg, self.now)))
        unavailable = {"pending": None, "problem": "unavailable"}
        later = self.now + oa.BINDING_TTL
        oa.record_lead("p", oa.verify_lead("p"), later)
        self.assertEqual(oa.summary(self.cfg, later)["pending"], 0)  # expired
        self.assertEqual(oa.listing("p", later)[0]["state"], "expired")
        self.lead()
        self.put("SKILL.md", "changed\n")
        self.assertEqual(oa.summary(self.cfg, self.now)["pending"], 0)  # held
        self.assertEqual(self.items()[0]["state"], "held")
        self.assertEqual(oa.summary(self.cfg, self.now + oa.LEAD_TTL), unavailable)  # the lead record ran out
        self.lead()
        self.forge("leads", "insert into leads (record) values ('{}')")  # a last record that says nothing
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


class EarlierStore(Fixture):
    """A store written by the code before the store kinds were added (commit BASE) is read unchanged."""
    BASE = "50fa531f8d99e469f7cd42531bd305020006c36d"

    def test_it_opens_validates_and_stays_byte_for_byte(self):
        got = subprocess.run(["git", "show", f"{self.BASE}:engine/owner_approvals.py"], cwd=ROOT, capture_output=True)
        if got.returncode:
            self.skipTest("the earlier commit isn't in this clone")
        source = self.root / "earlier" / "earlier_owner_approvals.py"
        source.parent.mkdir()
        source.write_bytes(got.stdout)
        spec = importlib.util.spec_from_file_location("earlier_owner_approvals", source)
        earlier = importlib.util.module_from_spec(spec)
        with mock.patch.object(sys, "dont_write_bytecode", True):
            spec.loader.exec_module(earlier)
        mc.init("p")
        with mock.patch.object(earlier, "canonical_root", lambda: self.repo):
            earlier.init("p", earlier.verify_lead("p"), self.now)
            lead = earlier.verify_lead("p")
            decided = earlier.queue_skill("p", SKILL, lead, FIELDS, self.now)["id"]
            receipt = earlier.decide("p", decided, "approved", lambda item: True, lambda: self.now, lambda: True)
            self.put("SKILL.md", BODY, skill="other-skill")
            pending = earlier.queue_skill("p", "other-skill", lead, FIELDS, self.now)["id"]

        def schema():
            with contextlib.closing(sqlite3.connect(f"{oa.store_path('p').as_uri()}?mode=ro", uri=True)) as con:
                return con.execute("select sql from sqlite_master order by name").fetchall()

        before = (schema(), oa.store_path("p").read_bytes())
        self.assertEqual({i["id"]: (i["state"], i["receipt"]) for i in self.items()},
                         {decided: ("approved", receipt), pending: ("pending", None)})
        self.assertEqual((("auth_method" in receipt), oa.auth_method(receipt)), (False, "password"))
        self.assertEqual(oa.show("p", SKILL, lead, lambda: self.now, lambda: True)["state"], "approved")
        self.assertEqual(oa.summary(self.cfg, self.now), {"pending": 1, "problem": None})
        self.assertEqual((schema(), oa.store_path("p").read_bytes()), before)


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

    def test_a_replay_needs_the_exact_form_that_decided(self):
        pid = self.queue()["id"]
        self.sign_in()
        fields = self.form(pid)
        sid = self.cookie.split("=", 1)[1]
        self.assertEqual(self.post(fields)[0], 303)
        state = (self.rows("receipts"), self.rows("events"))
        item, epoch = self.item(pid), mc.auth_state("p")[1]
        other = {**item, "binding": {**item["binding"], "expires": item["binding"]["expires"] + 1}}
        for forged in ("1." + "0" * 64, self.s.challenge(sid, epoch, other), self.s.challenge("other", epoch, item)):
            self.assertEqual(self.post({**fields, "challenge": forged})[0], 409)
        self.assertEqual(self.post(fields)[0], 303)
        self.handoff("handoff-0002")  # a later renewal doesn't unmake the original form
        oa.revalidate("p", SKILL, self.lead(), self.now)
        state = (self.rows("receipts"), self.rows("events"))
        self.assertEqual(self.post(fields)[0], 303)
        self.clock.now += mc.NONCE_TTL + 1
        self.assertEqual(self.post(fields)[0], 409)  # an expired form returns nothing
        self.assertEqual((self.rows("receipts"), self.rows("events")), state)

    def test_a_switch_turned_off_during_the_password_hash_records_nothing(self):
        pid = self.queue()["id"]
        self.sign_in()
        fields, real = self.form(pid), mc._hash
        for key, value in (("owner_approvals_enabled", False), ("enabled", False)):
            before = self.cfg["dashboard"].get(key)

            def switched(password, salt, key=key, value=value):
                self.cfg["dashboard"][key] = value
                return real(password, salt)

            with mock.patch.object(mc, "_hash", side_effect=switched):
                self.assertEqual(self.post(fields)[0], 404, key)
            if before is None:
                del self.cfg["dashboard"][key]
            else:
                self.cfg["dashboard"][key] = before
        self.assertEqual(self.rows("receipts"), [])

    def test_a_form_that_expires_while_the_bytes_are_read_records_nothing(self):
        pid = self.queue()["id"]
        self.sign_in()
        fields, real = self.form(pid), oa.snapshot

        def slow(skill):
            self.clock.now += mc.NONCE_TTL + 1
            return real(skill)

        with mock.patch.object(oa, "snapshot", slow):
            self.assertEqual(self.post(fields)[0], 409)
        self.assertEqual(self.rows("receipts"), [])

    def test_a_password_receipt_is_never_relabelled_by_a_later_mode(self):
        pid = self.queue()["id"]
        self.sign_in()
        self.assertEqual(self.post(self.form(pid))[0], 303)
        self.restart(mc.LINK_MODE)
        self.pair()
        page = self.call("GET", "/approvals")[2]
        self.assertIn("signed in by password", page)
        self.assertNotIn("signed in by private local link", page)
        self.assertEqual(self.show()["authenticated"], "password")

    restart, pair, pair_fields, pair_token = (tm.Web.restart, tm.Web.pair, tm.Web.pair_fields, tm.Web.pair_token)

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


class LinkPage(Fixture):
    """Skill decisions with owner_auth_mode "local-link": no password, the same session, CSRF and signed form."""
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
        page = self.call("GET", "/approvals")[2]
        form = page.split(f'name="id" value="{pid}"')[1]
        return {"csrf": self.hidden(page, "csrf"), "id": pid, "challenge": self.hidden(form, "challenge"),
                "choice": choice}

    def test_both_choices_need_the_form_but_no_password(self):
        yes = self.queue()["id"]
        self.put("SKILL.md", BODY, skill="other-skill")
        no = self.queue("other-skill")["id"]
        self.pair()
        page = self.call("GET", "/approvals")[2]
        self.assertNotIn('type="password"', page)
        self.assertIn("not that you personally clicked", page)
        self.assertIn("<button disabled hidden></button>", page)
        first, second = self.form(yes), self.form(no, "declined")
        missing = {k: v for k, v in first.items() if k != "choice"}
        for fields, status in ((missing, 400), ({**first, "password": tm.PASSWORD}, 400),
                               ({**first, "choice": "maybe"}, 400), ({**first, "csrf": "x"}, 403),
                               ({**first, "challenge": second["challenge"]}, 409)):
            self.assertEqual(self.post(fields)[0], status, fields)
        self.assertEqual(self.rows("receipts"), [])
        self.assertEqual((self.post(first)[0], self.post(second)[0]), (303, 303))
        self.assertEqual([json.loads(r[1])["auth_method"] for r in self.rows("receipts")], ["local-link"] * 2)
        rows = self.rows("events")
        self.assertEqual((self.post(first)[0], self.rows("events")), (303, rows))
        self.assertIn("signed in by private local link", self.call("GET", "/approvals")[2])
        self.assertEqual(self.show()["authenticated"], "local-link")

    def test_a_form_from_before_a_restart_or_a_mode_change_records_nothing(self):
        pid = self.queue()["id"]
        self.pair()
        stale = self.form(pid)
        self.restart(mc.LINK_MODE)
        self.assertEqual(self.post(stale)[0], 401)
        self.pair()
        self.assertEqual(self.post({**stale, "csrf": self.form(pid)["csrf"]})[0], 409)
        fields, real = self.form(pid), oa.snapshot

        def flips(skill):
            self.cfg["dashboard"]["owner_auth_mode"] = mc.PASSWORD_MODE
            return real(skill)

        with mock.patch.object(oa, "snapshot", flips):
            self.assertEqual(self.post(fields)[0], 503)
        self.assertEqual(self.rows("receipts"), [])


if __name__ == "__main__":
    unittest.main()
