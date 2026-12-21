"""OF-015 end to end on synthetic footage: the one-shot command and the watcher's request path against a fake Drive and
a fake Notion, with the real excerpt encoder, a temporary render lock and temporary stores. The locker-room check and
Mac notifications are replaced."""
import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoedit  # noqa: E402
import common  # noqa: E402
import dot_cleanup  # noqa: E402
import dot_drive  # noqa: E402
import dot_playback  # noqa: E402
import dot_pilot  # noqa: E402
import dot_requests as dr  # noqa: E402
import footage  # noqa: E402
import notion_api  # noqa: E402
import status  # noqa: E402
import watcher_health  # noqa: E402
from test_dot_drive import FOLDER, OWNER, FakeDrive, destination  # noqa: E402
from test_dot_requests import DB, ROW, FakeNotion, config  # noqa: E402

try:
    import imageio_ffmpeg
    FFMPEG = Path(imageio_ffmpeg.get_ffmpeg_exe())
except (ImportError, RuntimeError):
    FFMPEG = None

LENGTH = 1710  # seconds: long enough for 00:27:12-00:28:25
EARLIER = "— production: Production blocked: there is no approved delivery route yet.\nYes, use the December 20 one."


def setUpModule():
    global SOURCE, SOURCE_SHA, _TMP
    if not FFMPEG:
        raise unittest.SkipTest("FFmpeg is required")
    _TMP = tempfile.TemporaryDirectory()
    SOURCE = Path(_TMP.name).resolve() / "live.mp4"
    subprocess.run([str(FFMPEG), "-v", "error", "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=30:d={LENGTH}",
                    "-f", "lavfi", "-i", f"aevalsrc=if(lt(mod(t\\,7)\\,1)\\,0.5*sin(2*PI*440*t)\\,0):s=16000:d={LENGTH}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(SOURCE)],
                   check=True)
    SOURCE_SHA = autoedit.file_sha256(SOURCE)


def tearDownModule():
    if FFMPEG:
        _TMP.cleanup()


class Fakes(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.notion, self.drive, self.shown = FakeNotion(), FakeDrive(), []
        self.drive.patch(self)
        for target, name, new in (
                (notion_api, "get", self.notion.get), (notion_api, "write", self.notion.write),
                (common, "people_clear", lambda *a: (True, "")), (common, "USAGE_LOG", self.root / "usage.jsonl"),
                (watcher_health, "notify_mac", lambda title, message: self.shown.append(message) or True)):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)


class OneShot(Fakes):
    def setUp(self):
        super().setUp()
        (self.root / "live/workspace").mkdir(parents=True)
        (self.root / "local.env").write_text("NOTION_TOKEN=not-real\nRCLONE_REMOTE=gdrive\n")
        self.notion.add(entry="Which December 20 stretch should Smith be?", reply=EARLIER, for_="Dot",
                        who="Production")
        self.settings = {
            "state": str(self.root / "state"), "workspace": str(self.root / "live/workspace"), "ffmpeg": str(FFMPEG),
            "env_files": [str(self.root / "local.env")], "people": {"creator": "Ose", "reviewer": "Dot"},
            "channel": {"log_database": DB}, "row": ROW, "revision": "",
            "source": {"id": "src_l2", "path": str(SOURCE), "sha256": SOURCE_SHA}, "interval": "00:27:12-00:28:25",
            "max_bytes": 50_000_000, "destination": destination(), "alerts": {"min_free_gb": 0}}
        del self.settings["destination"]["grant"]
        self.file = self.root / "pilot.json"

    def cli(self, command):
        self.file.write_text(json.dumps(self.settings))
        self.file.chmod(0o600)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = dot_pilot.main(["--config", str(self.file), command])
        return code, json.loads(out.getvalue())

    def pin(self):
        self.settings["revision"] = self.cli("readback")[1]["revision"]

    def page(self):
        text = (self.root / "state/status-data.js").read_text()
        return json.loads(text.removeprefix("showStatus(").rstrip().removesuffix(");"))["board"]

    def reply(self):
        return self.notion.rows[ROW]["Reply"]

    def test_readback_dry_run_delivery_replay_and_confirmation(self):
        lock = footage.ROOT
        self.pin()
        code, dry = self.cli("dry-run")
        self.assertEqual((code, dry["ok"], dry["seconds"], dry["problems"]), (0, True, 73.0, []))
        self.assertEqual((self.drive.uploads, self.notion.writes), (0, []))

        code, got = self.cli("run")
        self.assertEqual((code, got["status"]), (0, "posted"), got)
        self.assertAlmostEqual(got["delivery"]["seconds"], 73, delta=0.1)
        self.assertEqual((got["checks"]["audio"], got["checks"]["sync"]), ("source", "verified"))
        start, end = got["checks"]["activity"][0]  # the tone at source second 1638 is 6 s into the excerpt
        self.assertAlmostEqual(start, 6.0, delta=0.2)
        self.assertAlmostEqual(end, 7.0, delta=0.2)
        self.assertTrue(self.reply().startswith(EARLIER))
        self.assertIn(got["delivery"]["link"], self.reply())
        row = self.notion.rows[ROW]
        self.assertEqual((row["For"], row["Status"], row["Ref"], len(self.notion.writes)), ("Dot", "Open", "", 1))
        self.assertEqual(footage.ROOT, lock)
        self.assertFalse((self.root / "live/workspace/.render.lock").exists())

        self.assertEqual(self.cli("run")[1]["status"], "already posted; nothing sent or written")
        self.assertEqual((self.drive.uploads, len(self.notion.writes)), (1, 1))
        self.assertEqual(self.cli("confirm")[1]["status"], "not yet confirmed")

        calls = len(self.drive.calls)
        code, board = self.cli("dashboard")
        self.assertEqual((code, len(self.drive.calls)), (0, calls))  # local records only
        shown = self.page()
        self.assertEqual([x["proof"] for x in shown["items"]], ["Verified in Drive, not yet confirmed by Dot"])
        self.assertEqual([x["state"] for x in shown["remote"]], ["verified"])
        self.assertEqual(shown["inventory"], board["cleanup_dry_run"])
        self.assertEqual(len(self.drive.videos()), 1)

        self.notion.rows[ROW]["Reply"] += "\nPlayback confirmed"
        self.assertEqual(self.cli("confirm")[1]["status"], "confirmed")
        self.cli("dashboard")
        self.assertEqual([x["proof"] for x in self.page()["items"]], ["Playback confirmed by Dot"])
        self.assertEqual(self.cli("alert")[1]["test_notification_accepted"], True)
        self.assertEqual(len(self.shown), 1)
        self.assertEqual(len(self.notion.writes), 1)

    def test_a_changed_row_sends_nothing(self):
        self.pin()
        self.notion.rows[ROW]["Reply"] += "\nActually wait."
        code, got = self.cli("run")
        self.assertEqual(code, 1)
        self.assertIn("the row isn't at the pinned revision", got["problems"])
        self.notion.rows[ROW]["Reply"] = EARLIER
        for field, value in (("Status", "Done"), ("Ref", "take-1"), ("For", "Production")):
            old, self.notion.rows[ROW][field] = self.notion.rows[ROW][field], value
            self.pin()
            self.assertEqual(self.cli("run")[0], 1, field)
            self.notion.rows[ROW][field] = old
        self.assertEqual((self.drive.uploads, self.notion.writes), (0, []))

    def test_shared_folder_blocks_shows_and_alerts(self):
        self.pin()
        self.drive.perms[FOLDER].append({"id": "p2", "type": "anyone", "role": "reader"})
        self.assertEqual(self.cli("dry-run")[0], 1)
        code, got = self.cli("run")
        self.assertEqual((code, got["next"]), (1, "restore owner-only access in Drive"))
        self.assertEqual((self.drive.uploads, self.notion.writes), (0, []))
        self.cli("dashboard")
        self.assertEqual([x["bucket"] for x in self.page()["items"]], ["needs"])
        self.assertEqual(self.cli("alert")[1]["due_alerts_sent"], 1)
        self.assertIn("needs you", self.shown[-1])

    def test_sharing_that_appears_during_the_upload_sends_no_link(self):
        self.pin()
        self.drive.after_upload = lambda fid: self.drive.perms[fid].append({"id": "p2", "type": "anyone",
                                                                           "role": "reader"})
        self.assertEqual(self.cli("run")[0], 1)
        self.assertEqual((self.drive.uploads, self.notion.writes, self.reply()), (1, [], EARLIER))

    def test_a_row_change_during_the_upload_sends_no_link(self):
        self.pin()
        self.drive.after_upload = lambda fid: self.notion.rows[ROW].update(Status="Done")
        code, got = self.cli("run")
        self.assertEqual((code, self.notion.writes), (1, []))
        self.assertIn("The row changed", got["status"])

    def test_a_lost_reply_write_is_read_back(self):
        self.pin()
        self.notion.fail = ["lost"]
        self.assertEqual(self.cli("run")[1]["status"], "posted")
        self.assertEqual((len(self.notion.writes), self.drive.uploads), (1, 1))

    def test_a_refused_reply_write_replays_without_a_second_upload(self):
        self.pin()
        self.notion.fail = ["refused"]
        self.assertEqual(self.cli("run")[0], 1)
        self.assertEqual(self.reply(), EARLIER)
        self.assertEqual(self.cli("run")[1]["status"], "posted")
        self.assertEqual((len(self.notion.writes), self.drive.uploads), (1, 1))


    def test_a_row_change_during_the_slow_listing_uploads_nothing(self):
        self.pin()
        listing, seen = self.drive.rclone, []

        def slow(*args):
            if args[0] == "lsjson":
                seen.append(1)
                if len(seen) == 2:  # the listing inside the transfer, after delivery's own gate
                    self.notion.rows[ROW]["Status"] = "Done"
            return listing(*args)

        with mock.patch.object(dot_drive, "rclone", slow):
            code, got = self.cli("run")
        self.assertEqual((code, len(seen)), (1, 2))
        self.assertIn("The row changed", got["status"])
        self.assertEqual(([m for m, _ in self.drive.calls if m != "GET"], self.notion.writes), ([], []))

    def test_expiry_after_verification_posts_nothing(self):
        self.pin()
        clock, confirm = {"now": 1e9}, dot_playback.confirm

        def then_expire(*args):
            confirm(*args)
            clock["now"] = 5e9

        with mock.patch.object(dot_drive, "now_s", lambda: clock["now"]), \
                mock.patch.object(dot_playback, "confirm", then_expire):
            code, got = self.cli("run")
        self.assertEqual((code, got["status"]), (1, dr.BLOCKERS["expired"][1]))
        self.assertEqual((self.drive.uploads, self.notion.writes, self.reply()), (1, [], EARLIER))


class Watcher(Fakes):
    """The request path the watcher runs, with the Drive route preauthorized for one row."""

    def setUp(self):
        super().setUp()
        self.cfg = config(self.root)
        self.cfg["env"] = {"RCLONE_REMOTE": "gdrive"}
        self.cfg["alerts"]["min_free_gb"] = 0
        dest = destination()
        dest["grant"] = {"row": ROW, "source": "src_l2", "sha256": SOURCE_SHA, "interval": "00:00:10-00:00:20"}
        self.cfg["dot_requests"].update(
            sources={"src_l2": {"sha256": SOURCE_SHA, "aliases": ["L2"], "path": str(SOURCE)}},
            playback={"enabled": True, "max_bytes": 50_000_000, "destination": dest})
        man = self.cfg["data"] / "sources/src_l2"
        man.mkdir(parents=True)
        (man / "manifest.json").write_text('{"duration_s": %d, "has_audio": true}' % LENGTH)
        for target, name, new in ((footage, "ROOT", self.root), (autoedit, "FFMPEG", FFMPEG)):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)

    def request(self, interval="00:00:10-00:00:20"):
        dr.intake(self.cfg, [self.notion.add(entry="Dot request: playback",
                                             details=f"Source: L2\nInterval: {interval}")])

    def later(self, hours):
        dr.run(self.cfg, now=dr.now_s() + hours * 3600)

    def record(self):
        (rec,) = dr.records(self.cfg)
        return rec

    def proof(self):
        return [x["proof"] for x in status.data(self.cfg)["board"]["items"]]

    def test_verified_then_confirmed_and_cleanup_leaves_the_drive_copy(self):
        self.request()
        dr.run(self.cfg)
        self.assertEqual(self.record()["state"], "delivered")
        self.assertIn("https://drive.google.com/file/d/generated-id-0001/view", self.notion.rows[ROW]["Reply"])
        self.assertEqual(self.proof(), ["Verified in Drive, not yet confirmed by Dot"])
        self.notion.rows[ROW]["Reply"] += "\nPlayback confirmed"
        self.later(2)
        self.assertEqual(self.proof(), ["Playback confirmed by Dot"])
        self.cfg["dot_requests"]["cleanup"] = {"enabled": True, "retention_days": 0, "max_bytes_per_run": 10**9}
        dot_cleanup.run(self.cfg, now=dr.now_s() + 90 * 86400)
        self.assertEqual(len(self.drive.videos()), 1)
        self.assertIn("remote copy, never removed", [x["status"] for x in dot_cleanup.inventory(self.cfg)])

    def test_an_interval_that_was_not_preauthorized(self):
        self.request("00:00:30-00:00:40")
        dr.run(self.cfg)
        self.assertEqual((self.record()["state"], self.record()["blocker"]["category"]), ("needs_ose", "grant"))
        self.assertEqual(self.drive.calls, [])

    def test_a_waiting_reply_is_rechecked_before_it_is_sent(self):
        self.notion.fail = ["refused"]
        self.request()
        dr.run(self.cfg)
        self.assertEqual(self.notion.writes, [])
        self.drive.perms["generated-id-0001"].append({"id": "p2", "type": "anyone", "role": "reader"})
        self.later(2)
        self.assertEqual((self.record()["state"], self.record()["blocker"]["category"]), ("needs_ose", "sharing"))
        self.assertNotIn("drive.google.com", self.notion.rows[ROW]["Reply"])
        watcher_health.check(self.cfg)
        self.assertEqual(len(self.shown), 1)
        self.drive.perms["generated-id-0001"].pop()
        self.later(4)
        self.assertEqual(self.record()["state"], "delivered")
        self.assertIn("drive.google.com", self.notion.rows[ROW]["Reply"])
        self.assertEqual((self.drive.uploads, self.record()["blocker"]), (1, None))

    def queued(self):
        """A verified delivery whose reply didn't reach the row."""
        self.notion.fail = ["refused"]
        self.request()
        dr.run(self.cfg)
        self.assertEqual((self.notion.writes, bool(self.record()["pending_reply"])), ([], True))

    def after_the_checks(self, then):
        confirm = dot_playback.confirm

        def wrapped(*args):
            confirm(*args)
            then()

        with mock.patch.object(dot_playback, "confirm", wrapped):
            self.later(2)

    def test_a_row_change_during_the_checks_sends_no_link(self):
        self.queued()
        self.after_the_checks(lambda: self.notion.rows[ROW].update(Status="Done"))
        self.assertEqual(self.notion.writes, [])
        self.assertNotIn("drive.google.com", self.notion.rows[ROW]["Reply"])

    def test_expiry_during_the_checks_sends_no_link(self):
        self.queued()
        clock = {"now": 1e9}
        with mock.patch.object(dot_drive, "now_s", lambda: clock["now"]):
            self.after_the_checks(lambda: clock.update(now=5e9))
        self.assertEqual(self.record()["blocker"]["category"], "expired")
        self.assertNotIn("drive.google.com", self.notion.rows[ROW]["Reply"])

    def refused_grant(self, change):
        self.queued()
        change(self.cfg["dot_requests"]["playback"]["destination"])
        self.later(2)
        self.assertEqual(self.record()["blocker"]["category"], "grant")
        self.assertNotIn("drive.google.com", self.notion.rows[ROW]["Reply"])

    def test_a_changed_grant_never_sends_the_queued_link(self):
        self.refused_grant(lambda dest: dest["grant"].update(interval="00:00:10-00:00:21"))

    def test_a_withdrawn_grant_never_sends_the_queued_link(self):
        self.refused_grant(lambda dest: dest.pop("grant"))


if __name__ == "__main__":
    unittest.main()
