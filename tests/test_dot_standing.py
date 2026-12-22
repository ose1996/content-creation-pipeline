"""OF-016 review fixes: only new cases, on the same synthetic setup as the standing cases in test_dot_drive.py. Run by
name; the inherited cases of that class are not part of this module's run."""
import copy
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import dot_playback  # noqa: E402
import dot_requests as dr  # noqa: E402
import test_dot_drive as D  # noqa: E402
from test_dot_requests import ROW  # noqa: E402

setUpModule, tearDownModule = D.setUpModule, D.tearDownModule


def pid(n: int) -> str:
    return f"4339a9fc328e81a9aec5e1e7ba5d03{n:02d}"


class Review(D.Standing):
    def test_for_is_production_only_and_a_followup_after_handoff_is_allowed(self):
        self.request(pid=pid(1), for_="Everyone")
        dr.run(self.cfg)
        self.assertEqual(dr.records(self.cfg), [])
        self.request(pid=pid(2))
        dr.run(self.cfg)
        self.assertEqual(self.rec(pid(2))["state"], "delivered")
        self.notion.rows[pid(2)]["For"] = "Everyone"  # handed back by someone else: not the handoff production made
        self.notion.rows[pid(2)]["Reply"] += "\nInterval: 00:00:30-00:00:40"
        self.later()
        self.assertEqual((self.rec(pid(2))["state"], self.drive.uploads), ("held", 1))
        self.notion.rows[pid(2)]["For"] = "Dot"  # the row production handed back to the reviewer
        self.later(4)
        self.assertEqual((self.rec(pid(2))["state"], self.drive.uploads), ("delivered", 2))

    def test_linked_roots_and_ancestors_are_never_read(self):
        ws, data = self.root, self.cfg["data"]
        other = ws / "other-pipeline"
        (other / "x").mkdir(parents=True)
        shutil.copy(D.MEDIA["c"], other / "x" / "o.mp4")
        shutil.rmtree(ws / "lives")
        os.symlink(other / "x", ws / "lives")  # the whole root is a link
        os.symlink(other / "x", ws / "inbox" / "sub")  # an ancestor inside a root is a link
        (ws / "out").mkdir()
        shutil.copy(D.MEDIA["c"], ws / "out" / "render.mp4")
        for sid, path in (("src_r1", ws / "lives" / "o.mp4"), ("src_r2", ws / "inbox" / "sub" / "o.mp4"),
                          ("src_r3", ws / "inbox" / ".." / "out" / "render.mp4"), ("src_r4", ws / "out" / "render.mp4")):
            (data / "sources" / sid).mkdir()
            (data / "sources" / sid / "manifest.json").write_text(D.json.dumps({
                "source_id": sid, "path": str(path), "filename": path.name, "duration_s": 30}))
        for i, name in enumerate(("o.mp4", "render.mp4", "src_r1")):
            self.request(name, "00:00:01-00:00:05", pid(10 + i))
        dr.run(self.cfg)
        for i in range(3):
            self.assertIn("can't find", self.said(pid(10 + i)))
        self.assertEqual(self.drive.uploads, 0)

    def test_a_name_that_becomes_ambiguous_after_pinning_stops_the_work(self):
        self.request("b.mp4")
        self.drive.fail = ["cut"] * 3
        dr.run(self.cfg)
        self.assertEqual((self.rec()["state"], "pin" in self.rec()), ("retry", True))
        shutil.copy(D.MEDIA["c"], self.root / "lives" / "b.mp4")
        (self.cfg["data"] / "sources" / "src_x").mkdir()
        (self.cfg["data"] / "sources" / "src_x" / "manifest.json").write_text(D.json.dumps({
            "source_id": "src_x", "path": str(self.root / "lives" / "b.mp4"), "filename": "b.mp4", "duration_s": 30}))
        self.later()
        self.assertEqual((self.rec()["blocker"]["category"], self.drive.uploads), ("source-changed", 0))

    def test_the_profile_is_read_again_at_the_transfer(self):
        saved = copy.deepcopy((self.cfg["dot_requests"], self.cfg["broll"]))
        grant = {"row": "", "source": "src_a", "sha256": "a" * 64, "interval": "00:00:10-00:00:20"}
        changes = {
            "operations": lambda c: c["dot_requests"].update(operations=["facts"]),
            "disabled": lambda c: c["dot_requests"]["standing"].update(enabled=False),
            "activation": lambda c: c["dot_requests"]["standing"].update(activated="2026-12-21T00:00:00+00:00"),
            "reviewer": lambda c: c["dot_requests"]["standing"].update(reviewer="Someone"),
            "channel": lambda c: c["dot_requests"]["channel"].update(log_database="0" * 32),
            "seconds": lambda c: c["dot_requests"]["standing"].update(max_seconds=5),
            "bytes": lambda c: c["dot_requests"]["standing"].update(max_bytes=1),
            "locker": lambda c: c["broll"].update(locker_room_exclusion=False),
            "fixed grant": lambda c: c["dot_requests"]["playback"]["destination"].update(
                grant=dict(grant, row=ROW), expires="2099-01-01T00:00:00+00:00"),
            "route": lambda c: c["dot_requests"]["playback"].update(enabled=False),
            "destination": lambda c: c["dot_requests"]["playback"]["destination"].update(folder_name="renamed"),
        }
        real_live = dr.live
        for name, change in changes.items():
            with self.subTest(name):
                self.cfg["dot_requests"], self.cfg["broll"] = copy.deepcopy(saved)
                (self.cfg["data"] / "dot-requests.db").unlink(missing_ok=True)
                self.notion.rows.clear()
                self.drive = D.FakeDrive()
                self.drive.patch(self)
                store = self.cfg["data"] / "dot-playback"

                def live(cfg, change=change):  # the profile changes once the excerpt exists: during the long work
                    if store.is_dir() and any(store.glob("excerpt-*.json")):
                        change(cfg)
                    return real_live(cfg)

                self.request()
                with mock.patch.object(dr, "live", live):
                    dr.run(self.cfg)
                self.assertEqual(self.drive.uploads, 0, name)
                self.assertNotEqual(self.rec()["state"], "delivered", name)
                self.assertNotIn("drive.google.com", self.notion.rows[ROW]["Reply"], name)
                if name in ("disabled", "operations", "fixed grant", "route"):
                    self.cfg["dot_requests"]["sources"] = {"src_a": {"sha256": "a" * 64, "aliases": ["a.mp4"]}}
                    self.cfg["dot_requests"]["since"] = "2026-12-01T00:00:00+00:00"
                    self.later()  # the old path would have to answer now; it must not
                    self.assertEqual((self.rec()["state"], self.drive.uploads), ("held", 0), name)

    def test_confirmation_needs_the_reviewer_after_the_posted_marker(self):
        # text that is on the row before any delivery exists never confirms it
        dr.intake(self.cfg, [self.notion.add(pid=pid(20), entry="Dot request: playback", reply="Playback confirmed",
                                             details="Source: a.mp4\nInterval: 00:00:10-00:00:20")])
        dr.run(self.cfg)
        self.later()
        r = self.rec(pid(20))
        self.assertEqual((r["state"], r["confirmed_at"]), ("delivered", None))
        self.notion.rows[pid(20)]["Reply"] += "\nPlayback confirmed"  # now after the posted marker
        self.later(4)
        r = self.rec(pid(20))
        self.assertEqual((r["state"], bool(r["confirmed_at"])), ("done", True))
        # after the marker but not from the reviewer's row
        self.request(pid=pid(23))
        dr.run(self.cfg)
        self.notion.rows[pid(23)].update(Who="Ose", Reply=self.said(pid(23)) + "\nPlayback confirmed")
        self.later()
        self.assertEqual((self.rec(pid(23))["state"], self.rec(pid(23))["confirmed_at"]), ("held", None))
        # a row closed by hand with confirmation text while its delivery was never posted
        self.people.return_value = (None, "unknown")
        self.request(pid=pid(21), span="00:00:30-00:00:40")
        dr.run(self.cfg)
        self.assertEqual(self.rec(pid(21))["state"], "retry")
        self.notion.rows[pid(21)].update(Status="Done", Reply="Playback confirmed")
        self.later()
        r = self.rec(pid(21))
        self.assertEqual((r["state"], r["confirmed_at"]), ("done", None))
        # a correction written with a confirmation is a new request, not a confirmation
        self.people.return_value = (True, "")
        self.request(pid=pid(22))
        dr.run(self.cfg)
        self.notion.rows[pid(22)]["Reply"] += "\nInterval: 00:00:40-00:00:50\nPlayback confirmed"
        self.later()
        r = self.rec(pid(22))
        self.assertEqual((r["revision"], r["confirmed_at"], r["state"]), (2, None, "delivered"))
        self.assertEqual(r["evidence"]["delivery"]["interval"], [40.0, 50.0])

    def test_ambiguous_characters_are_questions_and_a_reply_cannot_change_the_kind(self):
        ok = "Interval: 00:00:10-00:00:20"
        cases = [f"Source: a\\b.mp4\n{ok}", f"Source: a.mp4\u200b\n{ok}", f"Source:\ta.mp4\n{ok}",
                 f"Source: a.mp4\r\n{ok}", f"Source: a.mp4\u00a0\n{ok}", f"Source: a.mp4\u2028{ok}"]
        for i, details in enumerate(cases):
            dr.intake(self.cfg, [self.notion.add(pid=pid(30 + i), entry="Dot request: playback", details=details)])
        dr.intake(self.cfg, [self.notion.add(pid=pid(40), entry="Dot request: playback\\",
                                             details=f"Source: a.mp4\n{ok}")])
        dr.run(self.cfg)
        for n in [*(30 + i for i in range(len(cases))), 40]:
            self.assertIn("I need one detail", self.said(pid(n)), n)
        self.assertEqual(self.drive.uploads, 0)
        self.request(pid=pid(41))
        dr.run(self.cfg)
        writes = len(self.notion.writes)
        self.notion.rows[pid(41)]["Reply"] += "\nDot request: facts\nDot request: confirm-playback"
        self.later()
        r = self.rec(pid(41))
        self.assertEqual((r["kind"], r["state"], r["confirmed_at"], len(self.notion.writes)),
                         ("playback", "delivered", None, writes))

    def test_a_recording_without_audio_is_declined_with_the_real_reason(self):
        silent = self.root / "inbox" / "silent.mp4"
        subprocess.run([str(D.FFMPEG), "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:r=15:d=20",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(silent)], check=True)
        (self.cfg["data"] / "sources" / "src_s").mkdir()
        (self.cfg["data"] / "sources" / "src_s" / "manifest.json").write_text(D.json.dumps({
            "source_id": "src_s", "path": str(silent), "filename": "silent.mp4", "duration_s": 20, "has_audio": False}))
        self.request("silent.mp4", "00:00:01-00:00:05")
        dr.run(self.cfg)
        self.assertEqual((self.rec()["state"], self.drive.uploads), ("waiting_dot", 0))
        self.assertIn("no audio track", self.said())
        self.assertNotIn("isn't inside", self.said())

    def fresh(self, saved):
        self.cfg["dot_requests"], self.cfg["broll"] = copy.deepcopy(saved)
        for name in ("dot-requests.db", "dot-drive.json"):
            (self.cfg["data"] / name).unlink(missing_ok=True)
        shutil.rmtree(self.cfg["data"] / "dot-playback", ignore_errors=True)
        self.notion.rows.clear()
        self.notion.writes.clear()
        self.drive = D.FakeDrive()
        self.drive.patch(self)

    def test_a_queued_link_is_judged_on_the_current_profile(self):
        saved = copy.deepcopy((self.cfg["dot_requests"], self.cfg["broll"]))
        changes = {
            "seconds": lambda c: c["dot_requests"]["standing"].update(max_seconds=30),
            "bytes": lambda c: c["dot_requests"]["standing"].update(max_bytes=1),
            "locker": lambda c: c["broll"].update(locker_room_exclusion=False),
            "operations": lambda c: c["dot_requests"].update(operations=["facts"]),
        }
        for name, change in changes.items():
            with self.subTest(name):
                self.fresh(saved)
                self.notion.fail = ["refused"]  # the link is made and queued, but the row can't be written yet
                self.request(span="00:00:10-00:01:50")
                dr.run(self.cfg)
                self.assertEqual((self.rec()["pending_reply"] is not None, self.drive.uploads, self.notion.writes),
                                 (True, 1, []), name)
                change(self.cfg)
                self.later()
                self.assertNotIn("drive.google.com", self.said(), name)  # a plain blocker note may be written, no link

    def test_the_profile_and_row_are_read_again_after_the_slow_drive_checks(self):
        real = dot_playback.confirm

        def slow(cfg, delivery, row):
            real(cfg, delivery, row)
            self.cfg["dot_requests"]["standing"].update(max_seconds=30)  # changed while Drive was being checked

        self.request(span="00:00:10-00:01:50")
        with mock.patch.object(dot_playback, "confirm", slow):
            dr.run(self.cfg)
        self.assertEqual(self.drive.uploads, 1)
        self.assertNotIn("drive.google.com", self.said())

    def test_a_closed_row_whose_request_changed_is_not_confirmed(self):
        self.request()
        dr.run(self.cfg)
        self.assertEqual(self.rec()["state"], "delivered")
        self.notion.rows[ROW].update(Status="Done", Details="Source: a.mp4\nInterval: 00:00:30-00:00:40",
                                     Reply=self.said() + "\nPlayback confirmed")
        self.later()
        r = self.rec()
        self.assertEqual((r["state"], r["confirmed_at"]), ("done", None))

    def test_a_second_request_line_never_changes_the_routing(self):
        ok = "Source: a.mp4\nInterval: 00:00:10-00:00:20"
        dr.intake(self.cfg, [self.notion.add(pid=pid(50), entry="Dot request: playback",
                                             details=ok + "\nDot request: facts")])
        dr.intake(self.cfg, [self.notion.add(pid=pid(51), entry="Dot request: facts",
                                             details="Dot request: playback\n" + ok)])
        dr.run(self.cfg)
        r = self.rec(pid(50))
        self.assertEqual((r["kind"], r["state"]), ("playback", "waiting_dot"))
        self.assertIn("I need one detail", self.said(pid(50)))
        self.assertEqual([x["row"] for x in dr.records(self.cfg)], [pid(50)])  # the facts row was never taken as playback
        self.assertEqual(self.drive.uploads, 0)

    def test_a_link_that_arrived_before_its_readback_is_counted_once_with_a_following_confirmation(self):
        self.notion.fail = ["refused"]
        self.request()
        dr.run(self.cfg)
        pr = self.rec()["pending_reply"]
        self.assertTrue(pr and pr["verify"] and self.rec()["delivery_op"] if "delivery_op" in self.rec() else pr)
        self.notion.rows[ROW]["Reply"] = f"— production: {pr['text']} {pr['op']}\nPlayback confirmed"  # it did arrive
        self.later()
        r = self.rec()
        self.assertEqual((r["state"], bool(r["confirmed_at"]), r["pending_reply"], r["delivery_op"]),
                         ("done", True, None, pr["op"]))
        self.assertEqual(self.notion.rows[ROW]["Reply"].count(pr["op"]), 1)
        self.assertEqual((self.drive.uploads, self.notion.rows[ROW]["Status"]), (1, "Done"))


if __name__ == "__main__":
    unittest.main()
