"""OF-015 restricted Drive delivery against a fake Drive API and fake rclone, in temporary folders. No service is
called."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import dot_drive  # noqa: E402
from dot_requests import Blocked  # noqa: E402

OWNER = "creator@example.test"
FOLDER = "folder-0000000001"
TOKEN = "tok-secret-value"
ROW = "4339a9fc328e81a9aec5e1e7ba5d05cb"
SHA = "c" * 64


def owner_only(pid="perm-1"):
    return {"id": pid, "type": "user", "role": "owner", "emailAddress": OWNER, "deleted": False}


class FakeDrive:
    """One folder. fail: how the next uploads go ("cut": nothing arrives; "lost": it arrives, no answer)."""

    def __init__(self):
        self.files = {FOLDER: self.meta(FOLDER, "OF-015 test", dot_drive.FOLDER, "root-000000000")}
        self.perms = {FOLDER: [owner_only()]}
        self.email, self.fail, self.calls, self.uploads, self.ids, self.pending = OWNER, [], [], 0, 0, {}
        self.after_upload = None

    @staticmethod
    def meta(fid, name, mime, parent, data=None):
        out = {"id": fid, "name": name, "mimeType": mime, "trashed": False, "ownedByMe": True,
               "owners": [{"emailAddress": OWNER}], "parents": [parent]}
        if data is not None:
            out.update(size=str(len(data)), md5Checksum=hashlib.md5(data).hexdigest(),
                       sha256Checksum=hashlib.sha256(data).hexdigest())
        return out

    def add(self, fid, name, data):
        self.files[fid] = self.meta(fid, name, "video/mp4", FOLDER, data)
        self.perms[fid] = [owner_only()]

    def videos(self):
        return [f for k, f in self.files.items() if k != FOLDER]

    def http(self, method, url, headers, data=None, timeout=600):
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        self.calls.append((method, url))
        u = urllib.parse.urlparse(url)
        path, query = u.path, urllib.parse.parse_qs(u.query)

        def ok(doc, got=None):
            return 200, got or {}, json.dumps(doc).encode()

        if path == "/upload/drive/v3/files" and method == "POST":
            body = json.loads(data)
            if body["id"] in self.files:
                return 409, {}, b""
            self.pending[body["id"]] = body
            return 200, {"Location": f"{dot_drive.UPLOAD}?uploadType=resumable&upload_id={body['id']}"}, b""
        if path == "/upload/drive/v3/files" and method == "PUT":
            fid = query["upload_id"][0]
            how = self.fail.pop(0) if self.fail else None
            if how == "cut":
                raise Blocked("drive-unavailable", retry=True)
            body = self.pending.pop(fid)
            assert body["parents"] == [FOLDER]
            self.add(fid, body["name"], data.read())
            self.uploads += 1
            if self.after_upload:
                self.after_upload(fid)
            if how == "lost":
                raise Blocked("drive-unavailable", retry=True)
            return ok({"id": fid})
        assert method == "GET"
        if path == "/drive/v3/about":
            return ok({"user": {"emailAddress": self.email}})
        if path == "/drive/v3/files/generateIds":
            self.ids += 1
            return ok({"ids": [f"generated-id-{self.ids:04d}"]})
        parts = path.split("/")[4:]
        if parts[0] not in self.files:
            return 404, {}, b""
        if parts[1:] == ["permissions"]:
            return ok({"permissions": self.perms[parts[0]]}) if parts[0] in self.perms else (404, {}, b"")
        return ok(self.files[parts[0]])

    def rclone(self, *args):
        def done(out=""):
            return subprocess.CompletedProcess(args, 0, out, "")

        if args[0] == "about":
            return done("{}")
        if args[:2] == ("config", "show"):
            token = json.dumps({"access_token": TOKEN, "expiry": "2099-01-01T10:00:00.123456789-05:00"})
            return done(f"[gdrive]\ntype = drive\nscope = drive\ntoken = {token}\nteam_drive = \n")
        assert args[0] == "lsjson" and args[args.index("--drive-root-folder-id") + 1] == FOLDER
        return done(json.dumps([{"ID": f["id"], "Name": f["name"], "Size": int(f["size"])}
                                for f in self.videos() if f["parents"] == [FOLDER] and not f["trashed"]]))

    def patch(self, case):
        for name in ("http", "rclone"):
            p = mock.patch.object(dot_drive, name, getattr(self, name))
            p.start()
            case.addCleanup(p.stop)


def destination(**over):
    return {"adapter": "drive", "folder_id": FOLDER, "folder_name": "OF-015 test", "owner": OWNER,
            "expires": "2099-01-01T00:00:00+00:00",
            "grant": {"row": ROW, "source": "src_l2", "sha256": SHA, "interval": "00:27:12-00:28:25"}, **over}


class Adapter(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        (self.root / "data").mkdir()
        self.cfg = {"data": self.root / "data", "env": {"RCLONE_REMOTE": "gdrive"}}
        self.clip = self.root / "clip.mp4"
        self.clip.write_bytes(b"synthetic excerpt" * 50)
        self.sha = hashlib.sha256(self.clip.read_bytes()).hexdigest()
        self.drive = FakeDrive()
        self.drive.patch(self)

    def put(self, cap=10_000):
        return dot_drive.Route(self.cfg, destination()).put(self.clip, self.sha, "dot-a.mp4", cap, "dr-1")

    def blocked(self, category, step=None):
        with self.assertRaises(Blocked) as got:
            (step or self.put)()
        self.assertEqual(got.exception.category, category)

    def test_one_verified_private_file_and_a_replay_adds_none(self):
        got = self.put()
        self.assertEqual(got["link"], f"https://drive.google.com/file/d/{got['file_id']}/view")
        self.assertEqual(self.put()["file_id"], got["file_id"])
        self.assertEqual((self.drive.uploads, self.drive.ids, len(self.drive.videos())), (1, 1, 1))
        self.assertEqual([x["state"] for x in dot_drive.inventory(self.cfg)], ["verified"])
        for p in self.cfg["data"].iterdir():
            self.assertNotIn(TOKEN.encode(), p.read_bytes())
        self.assertEqual(os.stat(self.cfg["data"] / "dot-drive.json").st_mode & 0o077, 0)

    def test_anything_but_owner_only_stops_before_the_upload(self):
        d = self.drive
        other = {"id": "p2", "role": "reader"}
        cases = {
            "link": lambda: d.perms[FOLDER].append(dict(other, type="anyone")),
            "domain": lambda: d.perms[FOLDER].append(dict(other, type="domain", domain="example.test")),
            "group": lambda: d.perms[FOLDER].append(dict(other, type="group", emailAddress="g@example.test")),
            "person": lambda: d.perms[FOLDER].append(dict(other, type="user", emailAddress="x@example.test")),
            "expiring": lambda: d.perms[FOLDER][0].update(expirationTime="2099-01-01T00:00:00Z"),
            "inherited": lambda: d.perms[FOLDER][0].update(permissionDetails=[{"inherited": True, "role": "owner"}]),
            "unreadable": lambda: d.perms.pop(FOLDER),
            "owner": lambda: d.files[FOLDER].update(owners=[{"emailAddress": "x@example.test"}]),
            "shared drive": lambda: d.files[FOLDER].update(driveId="team"),
            "trashed": lambda: d.files[FOLDER].update(trashed=True),
            "account": lambda: setattr(d, "email", "x@example.test"),
        }
        good = json.dumps([d.files, d.perms])
        for name, breakit in cases.items():
            with self.subTest(name):
                d.files, d.perms = json.loads(good)
                d.email = OWNER
                breakit()
                self.blocked("sharing")
        d.files, d.perms = json.loads(good)
        d.email = OWNER
        d.files[FOLDER]["name"] = "renamed"
        self.blocked("destination")
        self.assertEqual(d.uploads, 0)

    def test_expiry_grant_and_storage(self):
        for expires in ("", "2020-01-01T00:00:00+00:00"):
            self.blocked("expired", lambda: dot_drive.Route(self.cfg, destination(expires=expires)))
        route = dot_drive.Route(self.cfg, destination())
        route.authorize(ROW, "src_l2", SHA, 1632.0, 1705.0)
        for args in (("0" * 32, "src_l2", SHA, 1632.0, 1705.0), (ROW, "src_x", SHA, 1632.0, 1705.0),
                     (ROW, "src_l2", "d" * 64, 1632.0, 1705.0), (ROW, "src_l2", SHA, 1632.0, 1706.0),
                     (None, "src_l2", SHA, 1632.0, 1705.0)):
            self.blocked("grant", lambda: route.authorize(*args))
        self.blocked("storage", lambda: self.put(cap=10))
        self.assertEqual(self.drive.uploads, 0)

    def test_a_name_collision_is_left_alone(self):
        self.drive.add("someone-else-01", "dot-a.mp4", b"other")
        self.blocked("collision")
        self.assertEqual((self.drive.uploads, len(self.drive.videos())), (0, 1))

    def test_interrupted_uploads_replay_under_the_saved_id(self):
        self.drive.fail = ["cut"]
        self.blocked("drive-unavailable")
        self.assertEqual([x["state"] for x in dot_drive.inventory(self.cfg)], ["reserved"])
        self.assertEqual(self.put()["file_id"], "generated-id-0001")
        self.assertEqual((self.drive.uploads, self.drive.ids), (1, 1))

    def test_an_upload_that_arrived_without_an_answer_is_found(self):
        self.drive.fail = ["lost"]
        self.assertEqual(self.put()["file_id"], "generated-id-0001")
        self.assertEqual(self.drive.uploads, 1)

    def test_drift_after_delivery(self):
        got = self.put()
        delivery = dict(got, sha256=self.sha)
        confirm = lambda: dot_drive.Route(self.cfg, destination()).confirm(delivery)  # noqa: E731
        confirm()
        fid = got["file_id"]
        self.drive.perms[fid].append({"id": "p2", "type": "anyone", "role": "reader"})
        self.blocked("sharing", confirm)
        self.drive.perms[fid].pop()
        self.drive.files[fid]["md5Checksum"] = "0" * 32
        self.blocked("remote-changed", confirm)
        del self.drive.files[fid]
        self.blocked("remote-changed")  # gone after delivery: never silently sent again
        self.assertEqual(self.drive.uploads, 1)

    def crossing(self, at):
        """put() with a clock that passes the expiry at the given gate (1: before POST, 2: before PUT)."""
        clock, gates = {"now": 1e9}, []

        def gate():
            gates.append(1)
            if len(gates) == at:
                clock["now"] = 5e9

        with mock.patch.object(dot_drive, "now_s", lambda: clock["now"]):
            self.blocked("expired", lambda: dot_drive.Route(self.cfg, destination()).put(
                self.clip, self.sha, "dot-a.mp4", 10_000, "dr-1", gate=gate))
        return [m for m, _ in self.drive.calls if m != "GET"]

    def test_my_drive_owner_with_an_inherited_writer_detail_is_accepted(self):
        detail = [{"permissionType": "file", "role": "writer", "inherited": True},
                  {"permissionType": "file", "role": "owner", "inherited": False}]
        self.drive.perms[FOLDER][0]["permissionDetails"] = detail
        got = self.put()
        self.drive.perms[got["file_id"]][0]["permissionDetails"] = list(reversed(detail))
        self.assertEqual(self.put()["file_id"], got["file_id"])
        self.assertEqual(self.drive.uploads, 1)

    def test_inheritance_beyond_the_same_owners_writer_access_is_refused(self):
        owner = {"permissionType": "file", "role": "owner", "inherited": False}
        writer = {"permissionType": "file", "role": "writer", "inherited": True}
        cases = {
            "no direct ownership": [writer],
            "inherited ownership": [dict(writer, role="owner")],
            "inherited reader": [dict(writer, role="reader"), owner],
            "inherited organizer": [dict(writer, role="organizer"), owner],
            "shared drive member": [dict(writer, permissionType="member"), owner],
            "two direct owners": [owner, dict(owner)],
            "unknown field": [writer, dict(owner, via="group")],
            "not a list": {"role": "owner"},
        }
        for name, details in cases.items():
            with self.subTest(name):
                self.drive.perms[FOLDER] = [dict(owner_only(), permissionDetails=details)]
                self.blocked("sharing")
        self.drive.perms[FOLDER] = [dict(owner_only(), permissionDetails=[writer, owner]),
                                    {"id": "p2", "type": "user", "role": "writer", "emailAddress": "x@example.test"}]
        self.blocked("sharing")  # a second principal is still refused beside the accepted shape
        self.assertEqual(self.drive.uploads, 0)

    def test_expiry_crossing_before_the_post_sends_nothing(self):
        self.assertEqual((self.crossing(1), self.drive.uploads), ([], 0))

    def test_expiry_crossing_before_the_put_sends_no_bytes(self):
        self.assertEqual((self.crossing(2), self.drive.uploads), (["POST"], 0))

    def test_expiry_crossing_during_the_final_checks(self):
        got = dict(self.put(), sha256=self.sha)
        clock, listing = {"now": 1e9}, self.drive.rclone

        def slow(*args):
            if args[0] == "lsjson":
                clock["now"] = 5e9
            return listing(*args)

        with mock.patch.object(dot_drive, "now_s", lambda: clock["now"]), mock.patch.object(dot_drive, "rclone", slow):
            self.blocked("expired", lambda: dot_drive.Route(self.cfg, destination()).confirm(got))

    def test_only_reads_and_uploads_leave_this_mac(self):
        for method, url in (("DELETE", dot_drive.API + "files/x"), ("PATCH", dot_drive.API + "files/x"),
                            ("POST", dot_drive.API + "files/x/permissions"), ("GET", "https://example.test/")):
            with self.assertRaises(Blocked):
                _real_http(method, url, {})


_real_http = dot_drive.http


class Installer(unittest.TestCase):
    """install-watcher.sh --check against a fake rclone: nothing is installed."""

    def check(self, fail):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name).resolve()
        for d in ("engine", "pipelines/t", "bin"):
            (root / d).mkdir(parents=True)
        shutil.copy(Path(__file__).resolve().parents[1] / "engine/install-watcher.sh", root / "engine")
        (root / "pipelines/t/pipeline.json").write_text(json.dumps({"dot_requests": {
            "enabled": True, "playback": {"enabled": True, "destination": {"adapter": "drive",
                                                                           "folder_id": FOLDER}}}}))
        (root / "pipelines/t/local.env").write_text("RCLONE_REMOTE=gdrive\n")
        fake = root / "bin/rclone"
        fake.write_text(f'#!/bin/sh\necho "$@" > "{root}/args"\n' + ("echo refused >&2\nexit 1\n" if fail else ""))
        fake.chmod(0o755)
        r = subprocess.run(["bash", str(root / "engine/install-watcher.sh"), "t", "--check"], capture_output=True,
                           text=True, env={**os.environ, "PATH": f"{root}/bin:{os.environ['PATH']}"})
        return root, r

    def test_the_delivery_folder_is_listed_by_id(self):
        root, r = self.check(False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("ok   delivery folder", r.stdout)
        self.assertIn(f"--drive-root-folder-id {FOLDER}", (root / "args").read_text())

    def test_a_failure_is_kept_in_the_data_folder(self):
        root, r = self.check(True)
        self.assertEqual(r.returncode, 1)
        self.assertEqual((root / "workspace/t/data/drive-check.err").read_text().strip(), "refused")


if __name__ == "__main__":
    unittest.main()
