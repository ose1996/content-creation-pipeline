"""The owner's local model settings service, from temporary stores only: a loopback server on a spare port, a fictional
password, a stub command line tool in a versioned-looking path. Nothing is launched and no real profile is read."""
import contextlib
import http.client
import io
import json
import os
import plistlib
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
import common  # noqa: E402
import model_controls as mc  # noqa: E402
import model_policy as mp  # noqa: E402
import status  # noqa: E402

PASSWORD = "fictional-password-1"
SONNET, OPUS, HAIKU = mp.MODELS


class Clock:
    now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Temp(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.exe = self.cli("2.1.353")
        self.cfg = {"name": "p", "data": self.root / "data", "dashboard": {"model_settings_enabled": True},
                    "env": {"DRIVE_ROOT": "d", "NOTION_TOKEN": "SECRET-ENV"}, "broll": {"drive_folder": "B"},
                    "inbox_lane": "talking_head", "routine_planner": {"verified_read": True, "model": SONNET,
                                                                       "max_cost": 100}}
        self.log = self.root / "usage.jsonl"
        for target, name, new in ((mc, "BASE", self.root / "private" / "ModelControls"), (common, "USAGE_LOG", self.log),
                                  (mc, "load_profile", lambda name: self.cfg),
                                  (mc, "executable", lambda: self.exe)):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def cli(self, version):
        exe = self.root / "claude" / "versions" / version
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("stub")
        return str(exe)


class Client(Temp):
    """A running service on temporary stores and what a browser would send it."""

    def setUp(self):
        super().setUp()
        mc.init("p")
        self.clock = Clock()
        self.launch = mock.patch("subprocess.run", side_effect=AssertionError("nothing may be launched"))
        self.said = io.StringIO()
        for c in (contextlib.redirect_stdout(self.said), contextlib.redirect_stderr(self.said), self.launch):
            c.__enter__()
            self.addCleanup(c.__exit__, None, None, None)
        self.s = mc.Service("p", 0, clock=self.clock)
        thread = threading.Thread(target=self.s.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.s.server_close)
        self.addCleanup(self.s.shutdown)
        self.s.maintain()
        self.cookie = ""
        self.dir = mc.auth_dir("p")

    def call(self, method, path, fields=None, headers=None, raw=None):
        body = raw if raw is not None else urlencode(fields).encode() if fields is not None else None
        h = [("Host", self.s.origin[7:])]
        if method == "POST":
            h += [("Origin", self.s.origin), ("Content-Type", "application/x-www-form-urlencoded"),
                  ("Content-Length", str(len(body or b"")))]
        if self.cookie:
            h.append(("Cookie", self.cookie))
        if headers is not None:  # name → replacement values ([] drops it)
            h = [x for x in h if x[0] not in headers] + [(k, v) for k, vs in headers.items() for v in vs]
        con = http.client.HTTPConnection(mc.HOST, self.s.server_address[1], timeout=10)
        try:
            con.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for k, v in h:
                con.putheader(k, v)
            con.endheaders(body)
            r = con.getresponse()
            return r.status, dict(r.getheaders()), r.read().decode()
        finally:
            con.close()

    def token(self):
        return re.search(r"/setup#([A-Za-z0-9_-]+)", (self.dir / "bootstrap.html").read_text())[1]

    def hidden(self, page, name):
        return re.search(rf'name="{name}" value="([^"]*)"', page)[1]

    def setup_fields(self, **over):
        nonce = self.hidden(self.call("GET", "/setup")[2], "nonce")
        return {"nonce": nonce, "token": self.token(), "password": PASSWORD, "confirm": PASSWORD, **over}

    def login_fields(self, password=PASSWORD):
        return {"nonce": self.hidden(self.call("GET", "/login")[2], "nonce"), "password": password}

    def sign_in(self):
        if mc.auth_state("p")[0] != "initialized":
            self.assertEqual(self.call("POST", "/setup", self.setup_fields())[0], 303)
        status, headers, _ = self.call("POST", "/login", self.login_fields())
        self.assertEqual(status, 303)
        self.assertIn("HttpOnly; SameSite=Lax", headers["Set-Cookie"])
        self.cookie = headers["Set-Cookie"].split(";")[0]
        page = self.call("GET", "/models")[2]
        return self.hidden(page, "csrf"), page

    def pair_token(self):
        return re.search(r"/pair#([A-Za-z0-9_-]{43})", (self.dir / "bootstrap.html").read_text())[1]

    def pair_fields(self, **over):
        nonce = self.hidden(self.call("GET", "/pair")[2], "nonce")
        return {"nonce": nonce, "token": self.pair_token(), **over}

    def pair(self):
        """Sign in by the private link → the session's CSRF token."""
        status, headers, _ = self.call("POST", "/pair", self.pair_fields())
        self.assertEqual(status, 303)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        return self.hidden(self.call("GET", "/models")[2], "csrf")

    def restart(self, mode):
        """A new service run on the same stores, with the profile asking for mode (None: unset)."""
        self.s.shutdown()
        self.s.server_close()
        self.cfg["dashboard"].pop("owner_auth_mode", None)
        if mode is not None:
            self.cfg["dashboard"]["owner_auth_mode"] = mode
        self.s = mc.Service("p", 0, clock=self.clock)
        threading.Thread(target=self.s.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.s.server_close)
        self.addCleanup(self.s.shutdown)
        self.s.maintain()
        self.cookie = ""

    def save(self, csrf, task, model, revision, path="/save"):
        fields = {"csrf": csrf, "task": task, "revision": str(revision)}
        if path == "/save":
            fields["model"] = model
        return self.call("POST", path, fields)

    def files(self):
        return {str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.rglob("*") if p.is_file()}

    def row(self, task):
        return next(t for t in mp.snapshot(self.cfg)["tasks"] if t["key"] == task)

class Web(Client):
    def test_setup_files_are_private_and_the_token_is_never_said(self):
        token = self.token()
        for p in [self.dir, self.dir.parent]:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o700)
        for p in self.dir.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
        self.assertIn('url=bootstrap.html', (self.dir / "open.html").read_text())
        self.assertNotIn(token, (self.dir / "open.html").read_text())
        self.assertNotIn("<form", (self.dir / "bootstrap.html").read_text())
        before = self.files()
        for path in ("/", "/login", "/setup", "/health", "/save", "/logout", "/reset", "/nothing"):
            self.call("GET", path)
        self.assertEqual(self.files(), before)
        self.assertEqual(mc.auth_state("p")[0], "uninitialized")
        _, headers, page = self.call("GET", "/setup")
        self.assertIn("history.replaceState", page)
        self.assertNotIn(token, page)
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertEqual((headers["Referrer-Policy"], headers["Cache-Control"]), ("same-origin", "no-store"))
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(json.loads(self.call("GET", "/health")[2]),
                         {"service": mc.SERVICE, "profile": "p", "ready": True})

        fields = self.setup_fields(confirm="something else 12")
        self.assertEqual(self.call("POST", "/setup", fields)[0], 400)
        self.assertEqual(self.call("POST", "/setup", fields)[0], 403)  # the nonce was used
        self.assertEqual(self.call("POST", "/setup", self.setup_fields(token="x" * 43))[0], 403)
        self.assertEqual(self.call("POST", "/setup", self.setup_fields(password="short", confirm="short"))[0], 400)
        good = self.setup_fields()
        self.assertEqual(self.call("POST", "/setup", good)[0], 303)
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.assertIn(f"{self.s.origin}/login", (self.dir / "open.html").read_text())
        self.assertEqual(self.s.tokens, {})
        self.assertEqual(self.call("GET", "/setup")[0], 303)
        again = {**good, "nonce": self.s.nonce("setup", 1)}
        self.assertEqual(self.call("POST", "/setup", again)[0], 409)
        self.assertNotIn(PASSWORD.encode(), mc.auth_path("p").read_bytes())
        for secret in (token, PASSWORD):
            self.assertNotIn(secret, self.said.getvalue())

    def test_host_origin_and_body_are_strict(self):
        fields = self.setup_fields()
        good_host = self.s.origin[7:]
        for hosts in ([], ["localhost:8765"], ["evil.example"], [good_host, good_host], [good_host.split(":")[0]]):
            self.assertEqual(self.call("GET", "/health", headers={"Host": hosts})[0], 421, hosts)
            self.assertEqual(self.call("POST", "/setup", fields, headers={"Host": hosts})[0], 421, hosts)
        for origins in ([], ["null"], ["http://evil.example"], [self.s.origin, self.s.origin],
                        [self.s.origin.replace("127.0.0.1", "localhost")]):
            self.assertEqual(self.call("POST", "/setup", fields, headers={"Origin": origins})[0], 403, origins)
        body = urlencode(fields).encode()
        for headers, status in (({"Content-Type": ["text/plain"]}, 415), ({"Content-Length": []}, 411),
                                ({"Content-Length": [str(len(body))] * 2}, 411), ({"Content-Length": ["9999999"]}, 413),
                                ({"Transfer-Encoding": ["chunked"]}, 400)):
            self.assertEqual(self.call("POST", "/setup", fields, headers=headers)[0], status, headers)
        twice = body + b"&password=other"
        self.assertEqual(self.call("POST", "/setup", raw=twice)[0], 400)
        self.assertEqual(self.call("POST", "/setup", {**fields, "extra": "1"})[0], 400)
        self.assertEqual(mc.auth_state("p")[0], "uninitialized")
        self.assertEqual(self.call("PUT", "/setup")[0], 501)

    def test_tokens_rotate_and_expire_and_a_restart_ends_them(self):
        first = self.token()
        self.clock.now += mc.TOKEN_ROTATE
        self.s.maintain()
        second = self.token()
        self.assertNotEqual(first, second)
        self.assertEqual(len(self.s.tokens), 2)  # the opened one stays good until its own expiry
        for _ in range(4):
            (self.dir / "bootstrap.html").unlink()
            self.s.maintain()
        self.assertEqual(len(self.s.tokens), mc.TOKEN_KEPT)
        live = self.token()
        self.clock.now += mc.TOKEN_TTL + 1
        nonce = self.s.nonce("setup", 1)
        self.assertEqual(self.call("POST", "/setup", {"nonce": nonce, "token": live, "password": PASSWORD,
                                                      "confirm": PASSWORD})[0], 403)
        self.s.maintain()
        fields = self.setup_fields()
        other = mc.Service("p", 0, clock=self.clock)
        self.addCleanup(other.server_close)
        self.assertNotIn(mc._digest(fields["token"]), other.tokens)
        self.assertFalse(other.use_nonce("setup", 1, fields["nonce"]))

    def test_only_one_of_two_setups_wins(self):
        both = [self.setup_fields(password=p, confirm=p) for p in ("first-password-01", "second-password-2")]
        got: dict = {}
        threads = [threading.Thread(target=lambda i=i: got.__setitem__(i, self.call("POST", "/setup", both[i])[0]))
                   for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(got.values()), [303, 409])

    def test_leftover_bootstrap_is_removed_and_a_bad_store_fails_closed(self):
        self.assertTrue(mc.set_password("p", PASSWORD, 1))  # as if it stopped right after the commit
        self.assertTrue((self.dir / "bootstrap.html").exists())
        mc.Service.maintain(self.s)
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.assertIn("/login", (self.dir / "open.html").read_text())
        path = mc.auth_path("p")
        kept = path.read_bytes()
        os.chmod(path, 0o644)
        self.assertEqual(self.call("GET", "/health")[0], 503)
        os.chmod(path, 0o600)
        path.write_bytes(b"not a database")
        self.assertEqual(self.call("GET", "/setup")[0], 503)
        with self.assertRaises(mc.Unavailable):
            mc.init_auth("p")
        with self.assertRaises(mc.Unavailable):
            mc.reset("p")
        self.assertEqual(path.read_bytes(), b"not a database")
        path.unlink()
        self.s.maintain()
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.assertEqual(self.call("GET", "/setup")[0], 503)
        with self.assertRaises(mc.Unavailable):
            mc.Service("p", 0)
        with self.assertRaises(mc.Unavailable):
            mc.reset("p")
        self.assertFalse(path.exists())
        path.write_bytes(kept)
        os.chmod(path, 0o600)
        mc.init_auth("p")  # a valid store is never overwritten
        self.assertEqual(mc.auth_state("p")[0], "initialized")

    def test_sessions_expire_logout_reset_and_throttle(self):
        csrf, _ = self.sign_in()
        self.clock.now += mc.IDLE_S - 1
        self.assertEqual(self.call("GET", "/")[0], 200)
        self.clock.now += mc.IDLE_S
        self.assertEqual(self.call("GET", "/")[0], 303)
        csrf, _ = self.sign_in()
        for _ in range(8):  # exactly the absolute limit, never idle
            self.clock.now += mc.ABSOLUTE_S / 8
            status = self.call("GET", "/")[0]
        self.assertEqual(status, 303)  # past the absolute limit although never idle
        csrf, _ = self.sign_in()
        self.assertEqual(self.call("POST", "/logout", {"csrf": "wrong"})[0], 403)
        self.assertEqual(self.call("POST", "/logout", {"csrf": csrf})[0], 303)
        self.assertEqual(self.call("GET", "/")[0], 303)
        csrf, _ = self.sign_in()
        mc.reset("p")
        self.assertEqual(self.call("GET", "/")[0], 303)
        self.assertEqual(self.save(csrf, "pending-edit-direction", OPUS, 0)[0], 401)
        self.s.maintain()
        self.assertTrue((self.dir / "bootstrap.html").exists())
        self.cookie = ""
        self.sign_in()
        self.cookie = ""
        for _ in range(mc.ATTEMPTS):
            self.assertEqual(self.call("POST", "/login", self.login_fields("wrong password 1"))[0], 401)
        self.assertEqual(self.call("POST", "/login", self.login_fields())[0], 429)
        self.clock.now += mc.ATTEMPT_WINDOW
        self.assertEqual(self.call("POST", "/login", self.login_fields())[0], 303)

    def test_save_is_checked_compared_and_launches_nothing(self):
        csrf, page = self.sign_in()
        self.assertIn("Nothing chosen: verified planner baseline " + SONNET, page)
        self.assertIn("cut-plan".replace("-", " ").capitalize(), page)
        self.assertIn("inactive", page)
        self.assertIn("Haiku 5.5: unavailable", page)
        self.assertIn("$1.00 per read", page)
        self.assertNotIn("SECRET-ENV", page)
        task = "pending-edit-direction"
        self.assertEqual(self.save(csrf, task, OPUS, 0)[0], 303)
        first = self.row(task)["revision"]
        self.assertEqual(self.row(task)["selected"], OPUS)
        status, _, page = self.save(csrf, task, HAIKU, 0)  # a stale page
        self.assertEqual(status, 409)
        self.assertIn(f'<option value="{HAIKU}" selected>', page)
        self.assertEqual(self.hidden(page.split(f'id="{task}"')[1], "revision"), str(first))
        self.assertEqual(self.save("bad", task, HAIKU, first)[0], 403)
        for bad_task, model in (("cut-plan", OPUS), ("log-answer", OPUS), ("nothing", OPUS), (task, "claude-x")):
            self.assertEqual(self.save(csrf, bad_task, model, 0 if bad_task != task else first)[0], 400, bad_task)
        self.assertEqual(self.save(csrf, task, "", first, "/retry")[0], 409)  # nothing held
        with mock.patch.object(mc, "executable", return_value=self.cli("9.9.9")):
            self.assertEqual(self.save(csrf, task, HAIKU, first)[0], 400)
        for flag, status in ((False, 403), ("yes", 403)):
            self.cfg["dashboard"]["model_settings_enabled"] = flag
            self.assertEqual(self.save(csrf, task, HAIKU, first)[0], status)
            self.assertEqual(self.call("GET", "/")[0], 200)
        self.cfg["dashboard"]["model_settings_enabled"] = True
        self.assertEqual(self.row(task)["revision"], first)
        self.assertEqual(self.save(csrf, task, "", first)[0], 303)  # back to the default
        self.assertIsNone(self.row(task)["selected"])

        # a hold and then a running call: shown, and only an explicit retry gives a new revision
        self.save(csrf, task, OPUS, self.row(task)["revision"])
        pin = mp.resolve(self.cfg, task, self.exe)
        mp.record_hold(pin, "access_denied")
        page = self.call("GET", "/models")[2]
        self.assertIn("Held: access to the chosen model was denied", page)
        self.assertIn('action="/retry"', page)
        self.assertEqual(self.save(csrf, task, "", pin.selection_revision, "/retry")[0], 303)
        row = self.row(task)
        self.assertEqual((row["selected"], row["hold"]), (OPUS, None))
        self.assertGreater(row["revision"], pin.selection_revision)
        mp.claim(mp.resolve(self.cfg, task, self.exe), 300)
        self.assertIn("Running: a call for this choice is already in progress", self.call("GET", "/models")[2])
        mp.initialize(self.cfg)
        mp.store_path(self.cfg).write_bytes(b"broken")
        status, _, page = self.save(csrf, task, HAIKU, row["revision"])
        self.assertEqual(status, 409)
        self.assertIn("Nothing was saved", page)

    def revision(self, task="pending-edit-direction"):
        return self.row(task)["revision"]

    def test_a_reset_ends_setup_links_and_forms_made_before_it(self):
        old = self.setup_fields()
        mc.reset("p")  # still uninitialized, a new epoch
        self.assertEqual(self.call("POST", "/setup", old)[0], 403)
        fresh_nonce = self.hidden(self.call("GET", "/setup")[2], "nonce")
        self.assertEqual(self.call("POST", "/setup", {**old, "nonce": fresh_nonce})[0], 403)  # the old token
        self.assertEqual(self.s.tokens, {})
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.s.maintain()
        self.assertNotEqual(self.token(), old["token"])
        self.assertEqual(self.call("POST", "/setup", self.setup_fields())[0], 303)
        self.assertEqual(mc.auth_state("p")[:2], ("initialized", 2))

    def test_a_reset_just_before_the_password_is_written_refuses_it(self):
        fields, real = self.setup_fields(), mc._hash

        def reset_first(password, salt):
            mc.reset("p")
            return real(password, salt)

        with mock.patch.object(mc, "_hash", side_effect=reset_first):
            self.assertEqual(self.call("POST", "/setup", fields)[0], 409)
        self.assertEqual(mc.auth_state("p"), ("uninitialized", 2, None))
        self.s.maintain()
        self.assertEqual(self.call("POST", "/setup", self.setup_fields())[0], 303)

    def test_a_reset_or_sign_out_before_the_change_refuses_it(self):
        task = "pending-edit-direction"
        for revoke in ("reset", "logout"):
            self.cookie = ""
            if revoke == "logout":
                self.s.maintain()
            csrf, _ = self.sign_in()

            def executable(revoke=revoke, csrf=csrf):  # after the first sign-in check, before the guarded one
                if revoke == "reset":
                    mc.reset("p")
                else:
                    self.assertEqual(self.call("POST", "/logout", {"csrf": csrf})[0], 303)
                return self.exe

            with mock.patch.object(mc, "executable", side_effect=executable):
                self.assertEqual(self.save(csrf, task, OPUS, 0)[0], 401, revoke)
            self.assertEqual(self.revision(), 0)

    def test_a_reset_and_a_sign_out_wait_for_a_change_being_saved(self):
        task, real = "pending-edit-direction", mp.save
        for revoke in ("reset", "logout"):
            self.cookie = ""
            if revoke == "logout":
                self.s.maintain()
            csrf, _ = self.sign_in()
            before, seen = self.revision(), {}
            other = threading.Thread(target=(lambda: mc.reset("p")) if revoke == "reset" else
                                     (lambda: seen.update(out=self.call("POST", "/logout", {"csrf": csrf})[0])))

            def slow(*a, **k):
                other.start()
                other.join(0.4)
                seen["waited"] = other.is_alive()
                return real(*a, **k)

            with mock.patch.object(mp, "save", side_effect=slow):
                self.assertEqual(self.save(csrf, task, OPUS if revoke == "reset" else HAIKU, before)[0], 303)
            other.join(15)
            self.assertEqual((other.is_alive(), seen["waited"]), (False, True), revoke)
            saved = self.revision()
            self.assertGreater(saved, before)
            self.assertEqual(self.save(csrf, task, SONNET, saved)[0], 401)
            self.assertEqual(self.revision(), saved)
            if revoke == "reset":
                self.assertEqual(mc.auth_state("p")[0], "uninitialized")
            else:
                self.assertEqual(seen["out"], 303)

    def test_retry_and_the_default_are_checked_against_the_installed_version(self):
        csrf, _ = self.sign_in()
        task, old = "pending-edit-direction", self.cli("9.9.9")
        self.assertEqual(self.save(csrf, task, OPUS, 0)[0], 303)
        mp.record_hold(mp.resolve(self.cfg, task, self.exe), "access_denied")
        planner = mp.resolve(self.cfg, mp.PLANNER, self.exe, baseline=SONNET)
        mp.record_hold(planner, "access_denied")
        held = self.revision()
        with mock.patch.object(mc, "executable", return_value=old):
            self.assertEqual(self.save(csrf, task, "", held, "/retry")[0], 400)  # the held choice
            self.assertEqual(self.save(csrf, mp.PLANNER, "", 0, "/retry")[0], 400)  # the baseline
            self.assertEqual(self.save(csrf, mp.PLANNER, "", 0)[0], 400)
            self.assertEqual((self.revision(), self.revision(mp.PLANNER)), (held, 0))
            self.assertEqual(self.save(csrf, task, "", held)[0], 303)  # the CLI's own default needs no catalog
        self.assertEqual(self.save(csrf, mp.PLANNER, "", 0, "/retry")[0], 303)
        self.assertIsNone(self.row(mp.PLANNER)["hold"])
        self.cfg["routine_planner"]["model"] = "claude-other"
        self.assertEqual(self.save(csrf, mp.PLANNER, "", self.revision(mp.PLANNER))[0], 400)

    def test_a_usage_row_that_contradicts_a_verified_receipt_stays_unknown(self):
        now = datetime.fromtimestamp(self.clock.now).strftime("%Y-%m-%dT%H:%M:%S+0000")
        cases = {"agrees": {"main_model": SONNET, "selection_revision": 7}, "silent": {"models": None},
                 "main": {"main_model": OPUS}, "several": {"models": {SONNET: {}, HAIKU: {}}},
                 "other": {"models": {OPUS: {}}}, "revision": {"selection_revision": 8},
                 "garbled": {"models": {"not a model": {}}}}
        self.log.write_text("".join(json.dumps(
            {"row": "attempt", "schema": 2, "attempt_id": action, "at": now, "step": "sync", "outcome": "ok",
             "error": False, "cost_usd": 0.1, "cost_basis": "cli_estimate", "seconds": 5, "task": "planner-read",
             "job_id": action, "pipeline": "p", "requested_model": SONNET, "models": {SONNET: {}}, **more}) + "\n"
            for action, more in cases.items()))
        self.cfg["data"].mkdir(exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.cfg["data"] / mc.RECEIPTS)) as con, con:
            con.execute("create table planner_read (action text primary key, requested_model, actual_model, status, "
                        "reason, latency_ms, estimated_cost_usd, selection_revision)")
            con.executemany("insert into planner_read values (?, ?, ?, 'verified', null, 5, 0.1, 7)",
                            [(action, SONNET, SONNET) for action in cases])
        h = mc.history(self.cfg, self.clock.now)
        self.assertEqual(sum(r["n"] for r in h["rows"]), 7)
        self.assertEqual(sum(r["ok"] for r in h["rows"]), 2)
        self.assertEqual(sum(r["unknown"] for r in h["rows"]), 5)
        self.assertEqual(sum(r["receipts"].get("mismatch", 0) for r in h["rows"]), 5)
        self.assertEqual(round(sum(r["cost"] for r in h["rows"]), 2), 0.7)
        self.assertEqual(set(h["observed"]), {(mp.PLANNER, SONNET)})
        self.assertIn(OPUS, {r["main"] for r in h["rows"]})  # what the row reported is kept, not counted as success
        self.assertEqual(h["without_usage"], {})

    def test_a_wal_sign_in_store_is_refused_and_never_converted(self):
        csrf, _ = self.sign_in()

        def mode(set_to=None):
            with contextlib.closing(sqlite3.connect(mc.auth_path("p"))) as con:
                return con.execute("pragma journal_mode" + (f" = {set_to}" if set_to else "")).fetchone()[0]

        self.assertEqual(mode(), "delete")
        self.assertEqual(mode("wal"), "wal")
        for use in (lambda: mc.auth_state("p"), lambda: mc.reset("p"), lambda: mc.init_auth("p"),
                    lambda: mc.set_password("p", PASSWORD, 1)):
            with self.assertRaises(mc.Unavailable):
                use()
        self.assertEqual(self.save(csrf, "pending-edit-direction", OPUS, 0)[0], 503)
        self.assertEqual(self.row("pending-edit-direction")["revision"], 0)
        self.assertEqual(mode(), "wal")

    def test_a_redirected_folder_is_never_written_or_cleared_through(self):
        self.sign_in()
        mc.reset("p")
        self.s.maintain()
        top, moved = self.root / "private", self.root / "moved"
        top.rename(moved)
        top.symlink_to(moved)
        foreign = moved / "ModelControls" / "p" / "bootstrap.html"
        kept = foreign.read_text()
        self.s.sessions["x"] = {}
        self.s.maintain()
        self.s.maintain()
        self.assertEqual(foreign.read_text(), kept)
        self.assertEqual((self.s.tokens, self.s.sessions), ({}, {}))
        self.assertEqual(self.said.getvalue().count("can't be used"), 1)
        top.unlink()
        moved.rename(top)
        path = mc.auth_path("p")
        path.write_bytes(b"broken")  # a bad store in a good folder: the stale page does go
        self.s.maintain()
        self.assertFalse((mc.auth_dir("p") / "bootstrap.html").exists())

    def test_an_unusable_password_hash_or_epoch_never_serves(self):
        with mock.patch.object(mc.hashlib, "scrypt", side_effect=ValueError("unsupported")):
            with self.assertRaises(mc.Unavailable):
                mc.Service("p", 0)
        with contextlib.closing(sqlite3.connect(mc.auth_path("p"))) as con, con:
            con.execute("update meta set epoch = 0")
        with self.assertRaises(mc.Unavailable):
            mc.auth_state("p")

    def test_only_a_well_formed_agreeing_receipt_verifies_a_planner_read(self):
        now = datetime.fromtimestamp(self.clock.now).strftime("%Y-%m-%dT%H:%M:%S+0000")

        def row(n, action, **more):
            return {"row": "attempt", "schema": 2, "attempt_id": f"a{n}", "at": now, "step": "sync", "outcome": "ok",
                    "error": False, "cost_usd": 0.1, "cost_basis": "cli_estimate", "seconds": 5, "task": "planner-read",
                    "job_id": action, "requested_model": SONNET, "models": {SONNET: {}}, **more}

        rows = [row(1, "good", pipeline="p"), row(2, "bad-type", pipeline="p"), row(3, "bad-model", pipeline="p"),
                row(4, "gone", pipeline="p"), row(5, "other-request", pipeline="p"), row(6, "twice", pipeline="p"),
                row(7, "twice"), row(8, "twice-unnamed"), row(9, "twice-unnamed")]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows))
        self.cfg["data"].mkdir(exist_ok=True)
        path = self.cfg["data"] / mc.RECEIPTS

        def verified(action, requested=SONNET, actual=SONNET, latency=5):
            return (action, requested, actual, "verified", None, latency, 0.1, 7)

        with contextlib.closing(sqlite3.connect(path)) as con, con:
            con.execute("create table planner_read (action text primary key, requested_model, actual_model, status, "
                        "reason, latency_ms, estimated_cost_usd, selection_revision)")
            con.executemany("insert into planner_read values (?, ?, ?, ?, ?, ?, ?, ?)",
                            [verified("good"), verified("bad-type", latency="soon"), verified("bad-model", actual=OPUS),
                             verified("other-request", requested=OPUS, actual=OPUS), verified("twice"),
                             verified("twice-unnamed")])
        h = mc.history(self.cfg, self.clock.now)
        self.assertEqual(sum(r["n"] for r in h["rows"]), 6)  # only rows that name p: no join for a shared action
        self.assertEqual(sum(r["ok"] for r in h["rows"]), 1, h["rows"])
        status = {}
        for r in h["rows"]:
            for k, v in r["receipts"].items():
                status[k] = status.get(k, 0) + v
        self.assertEqual(status, {"verified": 1, "malformed": 2, "missing": 1, "mismatch": 1, "ambiguous": 1})
        self.assertEqual((h["unattributed"], h["malformed"], h["ambiguous"], h["without_usage"]), (3, 2, 2, {}))
        self.assertEqual(set(h["observed"]), {(mp.PLANNER, SONNET)})
        self.assertEqual([a["selection_revision"] for a in h["recent"] if a["result"] == "ok"], [7])
        path.write_bytes(b"not a database")
        h = mc.history(self.cfg, self.clock.now)
        self.assertTrue(h["receipts_problem"])
        self.assertEqual((sum(r["ok"] for r in h["rows"]), h["observed"]), (0, {}))


    def test_last_actual_comes_only_from_trustworthy_records_in_utc_order(self):
        def row(n, at, **more):
            return {"row": "attempt", "schema": 2, "attempt_id": f"a{n}", "at": at, "step": "sync", "outcome": "ok",
                    "error": False, "pipeline": "p", "requested_model": SONNET, **more}

        def read(n, at, action, **more):
            return row(n, at, task="planner-read", job_id=action, main_model=OPUS, **more)

        def cut(n, at, **more):
            return row(n, at, task="cut-plan", policy_task="cut-plan", **more)

        self.cfg["data"].mkdir(exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.cfg["data"] / mc.RECEIPTS)) as con, con:
            con.execute("create table planner_read (action text primary key, requested_model, actual_model, status, "
                        "reason, latency_ms, estimated_cost_usd, selection_revision)")
            con.executemany("insert into planner_read values (?, ?, ?, ?, ?, ?, null, null)", [
                ("good", SONNET, SONNET, "verified", None, 5), ("contra", SONNET, SONNET, "verified", None, 5),
                ("bad", SONNET, SONNET, "verified", None, "soon"), ("twice", SONNET, SONNET, "verified", None, 5),
                ("held", SONNET, None, "unknown", "receipt_mismatch", 5)])

        def last(rows, task=mp.PLANNER):
            self.log.write_text("".join(json.dumps(r) + "\n" for r in rows))
            return mc.last_actual(mc.history(self.cfg, self.clock.now), task)

        good = row(0, "2026-12-20T10:00:00+0000", task="planner-read", job_id="good", main_model=SONNET)
        self.assertEqual(last([good]), f"{SONNET} (2026-12-20)")
        later = "2026-12-21T10:00:00+0000"
        for bad in ([read(1, later, "contra")], [read(1, later, "bad")], [read(1, later, "held")],
                    [read(1, later, "nowhere")], [read(1, later, "twice"), read(2, later, "twice")]):
            with self.subTest(bad=bad[0]["job_id"]):
                self.assertEqual(last([good, *bad]), f"latest unavailable; last trustworthy: {SONNET} (2026-12-20)")
                self.assertTrue(last(bad).startswith("unavailable"), last(bad))
        unnamed = read(1, later, "contra")
        del unnamed["pipeline"]
        self.assertTrue(last([unnamed]).startswith("unavailable"))
        # an ordinary call's own main assistant counts, held or failed
        held = cut(1, later, main_model=OPUS, policy_hold="receipt_mismatch", outcome="invalid_reply", error=True)
        self.assertEqual(last([held], "cut-plan"), f"{OPUS} (2026-12-21)")
        # 23:00 at -0500 is after 01:00 UTC the next day, though its text sorts first
        rows = [cut(1, "2026-12-21T01:00:00+0000", main_model=SONNET),
                cut(2, "2026-12-20T23:00:00-0500", main_model=OPUS)]
        self.assertEqual(last(rows, "cut-plan"), f"{OPUS} (2026-12-20)")
        self.assertEqual(last([*rows, cut(3, later)], "cut-plan"),
                         f"latest unavailable; last trustworthy: {OPUS} (2026-12-20)")
        for at in (None, "2026-13-45T10:00:00+0000", "2026-12-21 10:00", "2026-12-21T10:00:00"):
            with self.subTest(at=at):
                alone = last([cut(1, at, main_model=OPUS)], "cut-plan")
                self.assertTrue(alone.startswith("unavailable"), alone)
                self.assertNotIn("None", last([rows[0], cut(2, at, main_model=OPUS)], "cut-plan"))
        self.assertEqual(last([], "cut-plan"), "not recorded")

    def test_an_inactive_task_shows_its_choice_and_what_the_catalog_cant_confirm(self):
        mp.initialize(self.cfg)
        snap = mp.snapshot(self.cfg)
        next(t for t in snap["tasks"] if t["key"] == "cut-plan")["selected"] = OPUS
        hist = mc.history(self.cfg, self.clock.now)
        body = mc.settings_body(self.cfg, snap, hist, "c", {}, "", self.exe, "now")
        self.assertIn(f"Chosen: {OPUS}<", body)
        self.assertIn("Nothing chosen: Claude Code default (availability not checked)", body)
        self.assertNotIn("unavailable: not in", body)
        body = mc.settings_body(self.cfg, snap, hist, "c", {}, "", self.cli("9.9.9"), "now")
        warned = "(unavailable: not in this Claude Code version&#x27;s catalog)"
        self.assertIn(f"Chosen: {OPUS} {warned}", body)
        idle = body.split("Fixed and inactive tasks</summary>")[1].split("</details>")[0]
        self.assertIn(f"Suggested: {SONNET} {warned}", idle)

    def test_history_joins_receipts_once_and_leaves_unattributed_calls_out(self):
        now = datetime.fromtimestamp(self.clock.now).strftime("%Y-%m-%dT%H:%M:%S+0000")

        def row(n, **more):
            return {"row": "attempt", "schema": 2, "attempt_id": f"a{n}", "at": now, "step": "sync", "outcome": "ok",
                    "error": False, "cost_usd": 0.1, "cost_basis": "cli_estimate", "seconds": 5,
                    "requested_model": SONNET, "models": {SONNET: {"costUSD": 0.1}}, **more}

        pinned = {"task": "edit-direction", "policy_task": "pending-edit-direction", "main_model": OPUS,
                  "requested_model": OPUS, "models": {OPUS: {}, HAIKU: {}}}
        rows = [row(1, task="planner-read", job_id="act1"), row(2, task="planner-read", job_id="act2"),
                row(3, pipeline="p", **pinned), row(4, pipeline="other", **pinned), row(5, task="log-answer"),
                row(6, task="planner-read", job_id="not-mine")]
        self.log.write_text("".join(json.dumps(r) + "\n" for r in rows + [rows[2]]))
        self.cfg["data"].mkdir(exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.cfg["data"] / mc.RECEIPTS)) as con, con:
            con.execute("create table planner_read (action text primary key, requested_model text, actual_model text, "
                        "status text, reason text, latency_ms integer, estimated_cost_usd real)")
            con.executemany("insert into planner_read values (?, ?, ?, ?, ?, ?, ?)",
                            [("act1", SONNET, SONNET, "verified", None, 5, 0.1),
                             ("act2", SONNET, None, "unknown", "timeout", 5, None),
                             ("act3", SONNET, None, "started", None, None, None)])
        h = mc.history(self.cfg, self.clock.now)
        got = {(r["key"], r["main"]): (r["n"], r["ok"], r["failed"], r["unknown"]) for r in h["rows"]}
        self.assertEqual(got, {("verified-planner-read", SONNET): (1, 1, 0, 0),
                               ("verified-planner-read", ""): (1, 0, 0, 1),
                               ("pending-edit-direction", OPUS): (1, 1, 0, 0)})
        self.assertEqual((h["unattributed"], h["without_usage"]), (2, {"started": 1}))
        self.assertEqual(set(h["observed"]), {("verified-planner-read", SONNET), ("pending-edit-direction", OPUS)})
        _, page = self.sign_in()
        self.assertIn("observed on this task in local history", page)
        self.assertIn("name no pipeline", page)
        self.assertIn("Most recent attempts", page)
        self.assertNotIn("act1", page)
        self.assertEqual({k: v[0] for k, v in h["last"].items()},
                         {"verified-planner-read": SONNET, "pending-edit-direction": OPUS})
        for text in (f"Last recorded actual: {OPUS}", f"Last recorded actual: {SONNET}", "Last recorded actual: not recorded",
                     "Complexity: Low", "Complexity: High", "control-sensitive, fixed", f"Suggested: {SONNET}",
                     "Haiku 4.5 have verified planner reads"):
            self.assertIn(text, page)
        self.assertEqual(page.count("Complexity: "), len(mp.TASKS))
        self.assertEqual(page.count('action="/save"'), sum(t["eligible"] and t["active"]
                                                           for t in mp.snapshot(self.cfg)["tasks"]))
        with mock.patch.object(mp, "supported", return_value=False):
            body = mc.settings_body(self.cfg, mp.snapshot(self.cfg), h, "c", {}, "", "unused", "now")
        self.assertIn(f"Suggested: {SONNET} (unavailable: not in this Claude Code version&#x27;s catalog)", body)
        self.assertEqual(mc.last_actual(dict(h, problem="x"), "cut-plan"), "unknown, the usage log can't be read")


class Dashboard(Client):
    """One signed-in shell with tabs: the overview reads the status page's data file and holds no decision form."""

    def setUp(self):
        super().setUp()
        p = mock.patch("approved_deploy.guard_status", return_value={"paused": False, "reason": ""})
        p.start()
        self.addCleanup(p.stop)

    def snapshot_file(self, data) -> Path:
        path = self.cfg["data"].parent / "status-data.js"
        path.write_text(status.encode(data) if isinstance(data, dict) else data)
        path.chmod(0o600)
        return path

    def approvals_on(self, engineering=2, skills=0):
        self.cfg["dashboard"].update(engineering_approvals_enabled=True, owner_approvals_enabled=True)
        for module, n in ((mc.engineering(), engineering), (mc.approvals(), skills)):
            found = {"pending": n, "problem": None if n is not None else "unavailable"}
            p = mock.patch.object(module, "summary", lambda cfg, now, found=found: dict(found))
            p.start()
            self.addCleanup(p.stop)

    def tabs(self, page):
        nav = page.split('<nav class="tabs" aria-label="Dashboard">')[1].split("</nav>")[0]
        return re.findall(r'<a href="([^"]*)"( aria-current="page")?>([^<]*)', nav)

    def test_nothing_is_shown_without_a_session(self):
        self.snapshot_file({"name": "private-title"})
        self.approvals_on()
        status_, headers, body = self.call("GET", "/overview.json")
        self.assertEqual(status_, 401)
        self.assertNotIn("private-title", body)
        for path in ("/", "/models", "/approvals", "/engineering"):
            status_, headers, body = self.call("GET", path)
            self.assertEqual((status_, headers["Location"]), (303, "/login"), path)
        status_, _, body = self.call("GET", "/overview.json", headers={"Host": ["localhost:1"]})
        self.assertEqual(status_, 421)
        self.assertNotIn("private-title", body)
        self.assertNotIn("<nav", body)

    def test_tabs_are_fixed_paths_shown_only_when_on_with_recorded_counts(self):
        csrf, _ = self.sign_in()
        page = self.call("GET", "/")[2]
        self.assertEqual([(to, bool(here)) for to, here, _ in self.tabs(page)], [("/", True), ("/models", False)])
        for path in ("/approvals", "/engineering", "/dashboard", "/models?tab=x", "/overview.json?x=1"):
            self.assertEqual(self.call("GET", path)[0], 404, path)
        self.approvals_on(engineering=2, skills=0)
        page = self.call("GET", "/models")[2]
        self.assertEqual([(to, bool(here), text) for to, here, text in self.tabs(page)],
                         [("/", False, "Overview"), ("/engineering", False, "Engineering approvals"),
                          ("/approvals", False, "Skill approvals"), ("/models", True, "Models")])
        self.assertIn('id="n-engineering">2<span class=sr> waiting</span></b>', page)
        self.assertIn('id="n-skills" hidden></b>', page)
        self.assertNotIn("target=", page)
        self.cfg["dashboard"]["model_settings_enabled"] = False
        self.assertEqual([to for to, _, _ in self.tabs(self.call("GET", "/")[2])], ["/", "/engineering", "/approvals"])
        self.approvals_on(engineering=None)
        self.assertIn('id="n-engineering">?<span class=sr> count unavailable</span></b>', self.call("GET", "/")[2])
        # a tab whose store can't be read says so and keeps the way out
        status_, _, page = self.call("GET", "/engineering")
        self.assertEqual(status_, 503)
        self.assertIn("Unavailable:", page)
        self.assertEqual([to for to, here, _ in self.tabs(page) if here], ["/engineering"])
        self.assertIn('<a href="/engineering">Back</a>', page)

    def test_the_overview_holds_no_decision_form_and_only_it_may_fetch(self):
        self.sign_in()
        self.approvals_on()
        self.snapshot_file({"name": "private-title"})
        status_, headers, page = self.call("GET", "/")
        self.assertEqual(status_, 200)
        policy = headers["Content-Security-Policy"]
        nonce = re.search(r"script-src 'nonce-([^']+)'", policy)[1]
        self.assertIn(f"style-src 'nonce-{nonce}'", policy)
        self.assertIn("connect-src 'self'", policy)
        self.assertNotIn("unsafe", policy)
        for part in (f'<style nonce="{nonce}">', f'<script nonce="{nonce}">', 'data-snapshot="/overview.json"'):
            self.assertIn(part, page)
        self.assertEqual(re.findall(r'<form method="post" action="([^"]+)"', page), ["/logout"])
        for absent in ('name="challenge"', 'style="', "private-title", "file://"):
            self.assertNotIn(absent, page)
        self.assertNotIn("connect-src", self.call("GET", "/models")[1]["Content-Security-Policy"])

    def test_the_snapshot_is_bounded_data_with_tab_links_and_live_counts(self):
        self.sign_in()
        self.assertEqual(self.call("GET", "/overview.json")[0], 503)  # nothing written yet
        hostile = "</script><script>alert(1)</script>"
        opener = "file:///Users/fictional/private/open.html"
        path = self.snapshot_file({"name": hostile, "models": {"link": opener, "tasks": []},
                                   "approvals": {"pending": 9, "link": opener},
                                   "engineering": {"pending": 9, "link": opener}})
        status_, headers, body = self.call("GET", "/overview.json")
        self.assertEqual((status_, headers["Content-Type"], headers["Cache-Control"]),
                         (200, "application/json", "no-store"))
        got = json.loads(body)
        self.assertEqual((got["name"], got["models"]["link"]), (hostile, "/models"))
        self.assertNotIn("approvals", got)  # off now, whatever the file recorded
        self.assertNotIn("engineering", got)
        self.assertNotIn("file://", body)
        self.approvals_on(engineering=1, skills=None)
        got = json.loads(self.call("GET", "/overview.json")[2])
        self.assertEqual(got["engineering"], {"pending": 1, "problem": None, "link": "/engineering"})
        self.assertEqual(got["approvals"], {"pending": None, "problem": "unavailable", "link": "/approvals"})
        self.assertEqual(self.call("GET", "/overview.json", headers={"Sec-Fetch-Site": ["same-site"]})[0], 403)
        for bad in ("alert(1);\n", "showStatus(alert(1));\n", "showStatus([1]);\n", 'showStatus({"a":1});x();\n'):
            self.snapshot_file(bad)
            self.assertEqual(self.call("GET", "/overview.json")[0], 503, bad)
        path.unlink()
        path.symlink_to(self.log)
        self.assertEqual(self.call("GET", "/overview.json")[0], 503)

    def test_the_pages_own_fetch_does_not_keep_a_session_alive(self):
        self.sign_in()
        self.snapshot_file({"name": "p"})
        for _ in range(3):
            self.clock.now += mc.IDLE_S // 4
            self.assertEqual(self.call("GET", "/overview.json")[0], 200)
        self.clock.now += mc.IDLE_S // 4
        self.assertEqual(self.call("GET", "/overview.json")[0], 401)
        self.assertEqual(self.call("GET", "/")[0], 303)

    def test_the_link_lands_on_the_overview_and_an_ended_session_names_the_shortcut(self):
        self.restart(mc.LINK_MODE)
        status_, headers, _ = self.call("POST", "/pair", self.pair_fields())
        self.assertEqual((status_, headers["Location"]), (303, "/"))
        self.cookie = headers["Set-Cookie"].split(";")[0]
        page = self.call("GET", "/")[2]
        self.assertIn('data-signin="Open the Watcher Dashboard shortcut on your Desktop again."', page)
        self.clock.now += mc.IDLE_S
        self.assertIn("Watcher Dashboard shortcut on your Desktop", self.call("GET", "/")[2])
        status_, _, page = self.call("POST", "/logout", {"csrf": "x"})
        self.assertEqual(status_, 401)
        self.assertIn(mc.SHORTCUT, page)


class Command(Temp):
    def test_names_cannot_name_a_path(self):
        for bad in ("", ".", "..", "../x", "a/b", "a.b", "-x", "a b", None):
            with self.assertRaises(ValueError):
                mc.profile_name(bad)

    def test_init_refuses_a_linked_folder(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        mc.BASE.parent.mkdir(parents=True)
        mc.BASE.symlink_to(elsewhere)
        with self.assertRaises(mc.Unavailable):
            mc.init_auth("p")
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_changeable_ancestor_or_an_unsafe_log_is_refused(self):
        mc.init("p")
        log = mc.log_path("p")
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        target = self.root / "target"
        target.write_text("kept")
        os.chmod(target, 0o600)
        for unsafe in ("link", "mode"):
            log.unlink()
            if unsafe == "link":
                log.symlink_to(target)
            else:
                log.write_text("")
                os.chmod(log, 0o644)
            with self.assertRaises(mc.Unavailable):
                mc.init("p")
            with self.assertRaises(mc.Unavailable):
                mc.serve("p")
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mc.main(["plist", "p"]), 1)
        self.assertEqual(target.read_text(), "kept")
        top = self.root / "private"
        os.chmod(top, 0o777)
        with self.assertRaises(mc.Unavailable):
            mc.auth_state("p")
        os.chmod(top, 0o700)
        top.rename(self.root / "moved")
        top.symlink_to(self.root / "moved")
        with self.assertRaises(mc.Unavailable):
            mc.auth_state("p")

    def test_only_this_services_own_launchd_file_passes(self):
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            path = mc.plist_path("p")
            mc.check_plist("p")  # absent
            path.parent.mkdir(parents=True, mode=0o700)
            own = plistlib.loads(mc.plist("p"))

            def put(data, mode=0o600):
                path.unlink(missing_ok=True)
                path.write_bytes(data)
                os.chmod(path, mode)

            put(plistlib.dumps(own))
            mc.check_plist("p")
            for bad in (plistlib.dumps({**own, "Label": "com.example.other"}),
                        plistlib.dumps({**own, "ProgramArguments": ["/bin/sh"]}),
                        plistlib.dumps({**own, "Program": "/bin/sh"}), b"not a plist"):
                put(bad)
                with self.assertRaises(mc.Unavailable):
                    mc.check_plist("p")
            put(plistlib.dumps(own), 0o666)
            with self.assertRaises(mc.Unavailable):
                mc.check_plist("p")
            put(plistlib.dumps(own))
            path.rename(self.root / "real.plist")
            path.symlink_to(self.root / "real.plist")
            with self.assertRaises(mc.Unavailable):
                mc.check_plist("p")

    def test_a_linked_parent_of_a_missing_launchd_folder_is_refused(self):
        home, elsewhere = self.root / "home", self.root / "elsewhere"
        home.mkdir(mode=0o700)
        elsewhere.mkdir(mode=0o700)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            mc.check_plist("p")  # nothing below home yet
            (home / "Library").symlink_to(elsewhere)
            with self.assertRaises(mc.Unavailable):
                mc.check_plist("p")
            (home / "Library").unlink()
            (home / "Library").symlink_to(self.root / "nowhere")  # dangling
            with self.assertRaises(mc.Unavailable):
                mc.check_plist("p")
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_the_installer_leaves_a_file_it_does_not_own(self):
        repo, home, bin_ = self.root / "repo", self.root / "home", self.root / "bin"
        shutil.copytree(ROOT / "engine", repo / "engine", ignore=shutil.ignore_patterns("__pycache__"))
        (repo / ".venv/bin").mkdir(parents=True)
        bin_.mkdir()
        home.mkdir(mode=0o700)
        calls = self.root / "launchctl.log"
        for stub, body in ((repo / ".venv/bin/python", f'exec "{sys.executable}" "$@"'),
                           (bin_ / "launchctl", f'echo "$*" >> "{calls}"')):
            stub.write_text(f"#!/bin/sh\n{body}\n")
            os.chmod(stub, 0o700)
        env = {"HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin"}
        agents = home / "Library/LaunchAgents"
        agents.mkdir(parents=True, mode=0o700)
        path = agents / "com.contentstudio.p.model-controls.plist"

        def run(*args):
            return subprocess.run(["bash", str(repo / "engine/install-model-controls.sh"), *args], env=env,
                                  capture_output=True, text=True, timeout=60)

        path.write_bytes(plistlib.dumps({"Label": "com.example.other", "ProgramArguments": ["/bin/sh"]}))
        os.chmod(path, 0o600)
        kept = path.read_bytes()
        for args in (("p",), ("p", "--uninstall")):
            self.assertEqual(run(*args).returncode, 1, args)
        self.assertEqual((path.read_bytes(), calls.exists()), (kept, False))
        path.write_bytes(plistlib.dumps({"Label": "com.contentstudio.p.model-controls", "ProgramArguments": [
            str(repo / ".venv/bin/python"), "-B", str(repo / "engine/model_controls.py"), "serve", "p"]}))
        other = agents / "com.example.other.plist"
        other.write_text("x")
        self.assertEqual(run("p", "--uninstall").returncode, 0)
        self.assertEqual(calls.read_text(), f"unload {path}\n")
        self.assertEqual((path.exists(), other.exists()), (False, True))


    def test_an_occupied_port_gets_no_token(self):
        mc.init("p")
        with socket.socket() as s:
            s.bind((mc.HOST, 0))
            s.listen()
            with mock.patch.object(mc, "PORT", s.getsockname()[1]), \
                    contextlib.redirect_stderr(io.StringIO()) as said:
                self.assertEqual(mc.serve("p"), 1)
        self.assertIn("is in use", said.getvalue())
        self.assertFalse((mc.auth_dir("p") / "bootstrap.html").exists())
        self.assertFalse((mc.auth_dir("p") / "open.html").exists())

    def test_the_service_definition_and_installer(self):
        got = plistlib.loads(mc.plist("p"))
        self.assertEqual(got["Label"], "com.contentstudio.p.model-controls")
        self.assertEqual(got["ProgramArguments"][1:], ["-B", str(ROOT / "engine/model_controls.py"), "serve", "p"])
        self.assertEqual((got["Umask"], got["RunAtLoad"], got["KeepAlive"]), (0o077, True, True))
        self.assertEqual(got["StandardOutPath"], str(mc.auth_dir("p") / "service.log"))
        script = str(ROOT / "engine/install-model-controls.sh")
        self.assertEqual(subprocess.run(["bash", "-n", script]).returncode, 0)
        env = {"HOME": str(self.root), "PATH": "/usr/bin:/bin"}
        for args in ([], ["../x"], ["p", "--remove"], ["p", "--uninstall", "more"]):
            r = subprocess.run(["bash", script, *args], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 2, args)
        self.assertFalse((self.root / "Library").exists())


class LocalLink(Client):
    """owner_auth_mode "local-link": a one-time link in a private file instead of a password."""

    def setUp(self):
        super().setUp()
        self.auth = mc.auth_path("p").read_bytes()
        self.restart(mc.LINK_MODE)

    def test_the_link_signs_in_once_and_the_sign_in_store_is_untouched(self):
        opener = (self.dir / "open.html").read_text()
        self.assertIn('location.replace("bootstrap.html")', opener)
        boot = self.dir / "bootstrap.html"
        token = self.pair_token()
        self.assertEqual(boot.stat().st_mode & 0o777, 0o600)
        self.assertIn(f'location.replace("{self.s.origin}/pair#{token}")', boot.read_text())
        self.assertNotIn(token, opener)
        status, _, page = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("no password is needed", page)
        for method, path in (("GET", "/login"), ("GET", "/setup"), ("POST", "/login"), ("POST", "/setup")):
            self.assertEqual(self.call(method, path, {} if method == "POST" else None)[0], 404, path)
        status, headers, page = self.call("GET", "/pair")
        policy = headers["Content-Security-Policy"]
        self.assertIn(f"script-src {mc._script_hash(mc.PAIR_SCRIPT)};", policy)
        self.assertNotIn("unsafe", policy)
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertEqual(headers["Referrer-Policy"], "same-origin")  # not no-referrer, which would send Origin: null
        self.assertLess(mc.PAIR_SCRIPT.index("replaceState"), mc.PAIR_SCRIPT.index("submit"))
        fields = self.pair_fields()
        csrf = self.pair()
        self.assertNotEqual(self.pair_token(), token)  # the next opening has its own
        self.assertEqual(self.call("POST", "/pair", fields)[0], 403)
        self.assertEqual(self.save(csrf, "broll-tag-refine", OPUS, 0)[0], 303)
        self.assertEqual(self.row("broll-tag-refine")["selected"], OPUS)
        self.assertNotIn('type="password"', self.call("GET", "/")[2])
        self.assertEqual(self.call("POST", "/logout", {"csrf": csrf})[1]["Location"], "/")
        self.assertEqual(mc.auth_path("p").read_bytes(), self.auth)
        self.assertNotIn(token, self.said.getvalue())

    def test_only_a_current_token_from_this_origin_pairs(self):
        good = self.pair_fields()
        for fields, status in (({**good, "token": "x" * 43}, 403), ({"nonce": good["nonce"]}, 400),
                               ({**good, "nonce": "1." + "0" * 24 + "." + "0" * 64}, 403),
                               ({**good, "extra": "1"}, 400)):
            got = self.call("POST", "/pair", fields)
            self.assertEqual(got[0], status, fields)
            self.assertNotIn(good["token"], got[2])
            self.assertNotIn("Set-Cookie", got[1])
        for origin in ("http://evil.example", "null"):
            self.assertEqual(self.call("POST", "/pair", good, headers={"Origin": [origin]})[0], 403)
        self.assertEqual(self.call("POST", "/pair", good, headers={"Host": ["localhost:1"]})[0], 421)
        for _ in range(mc.ATTEMPTS):
            self.call("POST", "/pair", {**good, "token": "y" * 43})
        self.assertEqual(self.call("POST", "/pair", {**good, "token": "y" * 43})[0], 429)
        self.assertEqual(self.call("POST", "/pair", good)[0], 303)  # wrong ones never lock out a good one
        self.assertEqual(self.call("POST", "/save", {"csrf": "x", "task": "t", "revision": "0", "model": ""})[0], 401)

    def test_two_submissions_of_one_token_make_one_session(self):
        fields, got = self.pair_fields(), []
        gate = threading.Barrier(2)

        def submit():
            gate.wait()
            got.append(self.call("POST", "/pair", fields)[0])

        threads = [threading.Thread(target=submit) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((sorted(got), len(self.s.sessions)), ([303, 403], 1))

    def test_tokens_expire_rotate_and_end_with_the_run(self):
        first, fields = self.pair_token(), self.pair_fields()
        self.clock.now += mc.TOKEN_TTL + 1  # the Mac slept: the next tick replaces the file
        self.assertEqual(self.call("POST", "/pair", fields)[0], 403)
        self.s.maintain()
        self.assertNotEqual(self.pair_token(), first)
        leftover, fields = (self.dir / "bootstrap.html").read_text(), self.pair_fields()
        self.restart(mc.LINK_MODE)
        (self.dir / "bootstrap.html").write_text(leftover)  # as if the old file had survived
        nonce = self.hidden(self.call("GET", "/pair")[2], "nonce")
        self.assertEqual(self.call("POST", "/pair", {"nonce": nonce, "token": fields["token"]})[0], 403)
        self.s.shutdown()
        self.s.server_close()
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.assertEqual(self.s.tokens, {})

    def test_a_bootstrap_file_that_cannot_be_replaced_fails_closed(self):
        fields = self.pair_fields()
        self.clock.now += mc.TOKEN_ROTATE
        with mock.patch.object(mc, "_write", side_effect=OSError("full")), self.assertRaises(OSError):
            self.s.maintain()
        self.assertEqual((self.s.tokens, (self.dir / "bootstrap.html").exists()), ({}, False))
        self.assertEqual(self.call("POST", "/pair", fields)[0], 403)
        elsewhere = self.root / "elsewhere"
        elsewhere.write_text("mine")
        (self.dir / "bootstrap.html").symlink_to(elsewhere)
        with self.assertRaises(OSError):
            self.s.maintain()
        self.assertEqual((elsewhere.read_text(), self.s.tokens), ("mine", {}))
        self.s.maintain()
        self.assertEqual(self.call("POST", "/pair", self.pair_fields())[0], 303)

    def test_a_token_is_for_one_purpose_and_mode(self):
        link = self.pair_token()
        self.restart(None)  # unset is the password mode
        self.assertEqual(self.s.mode, mc.PASSWORD_MODE)
        self.assertEqual(self.call("GET", "/pair")[0], 404)
        self.assertEqual(self.call("POST", "/pair", {"nonce": "n", "token": link})[0], 404)
        self.assertEqual(self.call("POST", "/setup", self.setup_fields(token=link))[0], 403)
        setup = self.token()
        self.restart(mc.LINK_MODE)
        self.assertEqual(self.call("POST", "/pair", self.pair_fields(token=setup))[0], 403)
        self.assertNotEqual(self.s.token_key("pair", ("uninitialized", 1), "t"),
                            self.s.token_key("setup", ("uninitialized", 1), "t"))

    def test_a_changed_mode_ends_everything_until_a_restart(self):
        csrf = self.pair()
        self.cfg["dashboard"]["owner_auth_mode"] = mc.PASSWORD_MODE
        for path in ("/", "/pair", "/login", "/health"):
            self.assertEqual(self.call("GET", path)[0], 503, path)
        self.assertEqual((self.s.sessions, self.s.tokens), ({}, {}))
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.cfg["dashboard"]["owner_auth_mode"] = mc.LINK_MODE  # changing it back isn't enough
        self.s.maintain()
        self.assertEqual(self.call("GET", "/")[0], 503)
        self.assertEqual(self.save(csrf, "broll-tag-refine", OPUS, 0)[0], 503)
        for bad in ("biometric", 1, None):
            self.cfg["dashboard"]["owner_auth_mode"] = bad
            with self.assertRaises(mc.Unavailable, msg=bad):
                mc.Service("p", 0, clock=self.clock)

    def test_a_mode_changed_during_a_slow_check_saves_nothing(self):
        csrf = self.pair()
        real = mp.snapshot

        def flips(*args, **kwargs):
            self.cfg["dashboard"]["owner_auth_mode"] = mc.PASSWORD_MODE
            return real(*args, **kwargs)

        with mock.patch.object(mp, "snapshot", flips):
            self.assertEqual(self.save(csrf, "broll-tag-refine", OPUS, 0)[0], 503)
        self.assertIsNone(self.row("broll-tag-refine")["selected"])

    def test_a_mode_changed_inside_the_save_rolls_it_back(self):
        csrf = self.pair()
        real = mp._row
        path = mp.store_path(self.cfg)

        def flips(*args):
            self.cfg["dashboard"]["owner_auth_mode"] = mc.PASSWORD_MODE
            return real(*args)

        def rows():
            with contextlib.closing(sqlite3.connect(path)) as con:
                return [con.execute(f"select * from {t}").fetchall() for t in ("meta", "selection")]

        def refused(model, revision):
            self.restart(mc.LINK_MODE)
            csrf = self.pair()
            before = rows()
            with mock.patch.object(mp, "_row", flips):
                self.assertEqual(self.save(csrf, "broll-tag-refine", model, revision)[0], 503)
            self.assertEqual(rows(), before)

        refused(OPUS, 0)  # the first choice: nothing is written
        self.restart(mc.LINK_MODE)
        csrf = self.pair()
        self.assertEqual(self.save(csrf, "broll-tag-refine", OPUS, 0)[0], 303)
        revision = self.row("broll-tag-refine")["revision"]
        refused(SONNET, revision)
        refused(OPUS, revision)  # the same choice again changes nothing, and is still refused
        self.assertEqual(mp.save(self.cfg, "broll-tag-refine", OPUS, revision), revision)  # no callback: as before
        called = []
        mp.save(self.cfg, "broll-tag-refine", OPUS, revision, before_commit=lambda: called.append(1) or False)
        self.assertEqual(called, [1])  # what it returns is ignored

    def test_only_a_missing_setting_means_the_password(self):
        for cfg in ({}, {"dashboard": {}}, {"dashboard": {"owner_auth_mode": "password"}}):
            self.assertEqual(mc.auth_mode(cfg), mc.PASSWORD_MODE)
        for cfg in (None, [], {"dashboard": None}, {"dashboard": "on"}, {"dashboard": {"owner_auth_mode": None}}):
            with self.assertRaises(mc.Unavailable, msg=cfg):
                mc.auth_mode(cfg)

    def test_an_unreadable_profile_ends_everything_until_a_restart(self):
        self.pair()
        with mock.patch.object(mc, "load_profile", side_effect=mc.Unavailable("the profile can't be loaded")):
            self.assertEqual(self.call("GET", "/")[0], 503)
        self.s.maintain()  # readable again
        self.assertEqual((self.s.sessions, self.s.tokens), ({}, {}))
        self.assertFalse((self.dir / "bootstrap.html").exists())
        self.assertEqual(self.call("GET", "/")[0], 503)

    def test_a_bootstrap_file_that_stopped_being_private_loses_its_token(self):
        boot = self.dir / "bootstrap.html"
        for use in ("pair", "maintain"):
            self.s.maintain()
            fields = self.pair_fields()
            os.chmod(boot, 0o644)
            if use == "maintain":
                with self.assertRaises(OSError):
                    self.s.maintain()
                self.assertFalse(boot.exists())
            self.assertEqual(self.call("POST", "/pair", fields)[0], 403)
            self.assertEqual((self.s.tokens, boot.exists()), ({}, False))

    def test_a_mode_changed_during_the_password_hash_writes_and_signs_in_nothing(self):
        real = mc._hash

        def flips(password, salt):
            self.cfg["dashboard"]["owner_auth_mode"] = mc.LINK_MODE
            return real(password, salt)

        self.restart(None)
        fields, before = self.setup_fields(), mc.auth_path("p").read_bytes()
        with mock.patch.object(mc, "_hash", side_effect=flips):
            self.assertEqual(self.call("POST", "/setup", fields)[0], 503)
        self.assertEqual(mc.auth_path("p").read_bytes(), before)
        self.restart(None)
        self.assertTrue(mc.set_password("p", PASSWORD, 1))
        fields = self.login_fields()
        with mock.patch.object(mc, "_hash", side_effect=flips):
            status, headers, _ = self.call("POST", "/login", fields)
        self.assertEqual((status, "Set-Cookie" in headers, self.s.sessions), (503, False, {}))

    def test_a_password_being_set_or_reset_ends_link_sessions(self):
        for change in (lambda: self.assertTrue(mc.set_password("p", PASSWORD, 1)), lambda: mc.reset("p")):
            self.s.maintain()
            csrf = self.pair()
            change()
            self.assertEqual(self.save(csrf, "broll-tag-refine", OPUS, 0)[0], 401)

    def test_an_existing_password_survives_the_link_mode(self):
        self.assertTrue(mc.set_password("p", PASSWORD, 1))
        before = mc.auth_path("p").read_bytes()
        self.s.maintain()
        self.pair()
        self.assertEqual(mc.auth_path("p").read_bytes(), before)
        self.restart(None)
        self.sign_in()


if __name__ == "__main__":
    unittest.main()
