"""OF-014 playback on synthetic footage in temporary folders: the real excerpt encoder and checks, a fake Notion and a
temporary render lock. The locker-room check is replaced: it is a model call."""
import errno
import os
import shutil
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
import dot_playback  # noqa: E402
import dot_requests as dr  # noqa: E402
import footage  # noqa: E402
import status  # noqa: E402
import watcher_health  # noqa: E402
from test_dot_requests import ROW, Base  # noqa: E402

try:
    import imageio_ffmpeg
    FFMPEG = Path(imageio_ffmpeg.get_ffmpeg_exe())
except (ImportError, RuntimeError):
    FFMPEG = None

LENGTH = 1710  # seconds: long enough for 00:27:12-00:28:25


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


class Playback(Base):
    def setUp(self):
        super().setUp()
        self.dest = self.root / "dest"
        self.dest.mkdir(mode=0o700)
        (self.dest / ".dot-destination").write_text("pin-1")
        self.cfg["dot_requests"].update(
            sources={"src_l2": {"sha256": SOURCE_SHA, "aliases": ["L2"], "path": str(SOURCE)}},
            playback={"enabled": True, "max_bytes": 50_000_000,
                      "destination": {"adapter": "local-test", "path": str(self.dest), "pin": "pin-1"}})
        man = self.cfg["data"] / "sources" / "src_l2"
        man.mkdir(parents=True)
        (man / "manifest.json").write_text('{"duration_s": %d, "has_audio": true}' % LENGTH)
        self.people = mock.patch.object(common, "people_clear", return_value=(True, ""))
        self.check = self.people.start()
        for p in (mock.patch.object(footage, "ROOT", self.root), mock.patch.object(footage.autoedit, "FFMPEG", FFMPEG),
                  mock.patch.object(common, "USAGE_LOG", self.root / "usage.jsonl")):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.people.stop)
        self.sent = []

    def request(self, interval="00:27:12–00:28:25"):
        self.ask(entry="Dot request: playback", details=f"Source: L2\nInterval: {interval}")

    def delivered(self):
        return sorted(p.name for p in self.dest.iterdir() if not p.name.startswith("."))

    def alerts(self):
        watcher_health.check(self.cfg, send=lambda t, m: self.sent.append(m) or True)
        return self.sent

    def later(self, hours=2):
        dr.run(self.cfg, now=dr.now_s() + hours * 3600)

    def test_l2_replay(self):
        self.request()
        dr.run(self.cfg)
        rec = self.record()
        got = rec["evidence"]["delivery"]
        self.assertEqual(rec["state"], "delivered")
        self.assertAlmostEqual(got["seconds"], 73, delta=0.1)
        self.assertEqual((got["interval"], got["checks"]["audio"], got["checks"]["sync"]),
                         ([1632.0, 1705.0], "source", "verified"))
        start, end = got["checks"]["activity"][0]  # the tone at source second 1638 is 6 s into the excerpt
        self.assertAlmostEqual(start, 6.0, delta=0.2)
        self.assertAlmostEqual(end, 7.0, delta=0.2)
        self.assertEqual(self.delivered(), [got["file"]])
        self.assertEqual(os.stat(self.dest / got["file"]).st_mode & 0o777, 0o600)
        self.assertEqual(len(self.notion.writes), 1)
        self.assertIn(got["file"], self.reply())
        self.assertEqual((self.notion.rows[ROW]["For"], self.notion.rows[ROW]["Status"]), ("Dot", "Open"))
        self.assertEqual(self.alerts(), [])
        board = status.data(self.cfg)["board"]
        self.assertEqual([x["bucket"] for x in board["items"]], ["waiting"])
        self.assertFalse((self.root / "workspace" / ".render.lock").exists())
        self.notion.rows[ROW]["Reply"] += "\nPlayback confirmed"
        self.later()
        rec = self.record()
        self.assertEqual((rec["state"], self.notion.rows[ROW]["Status"]), ("done", "Done"))
        self.assertTrue(rec["delivered_at"] and rec["confirmed_at"])
        self.assertEqual((self.delivered(), len(self.notion.writes), self.alerts()), ([got["file"]], 2, []))

    def test_a_changed_interval_is_a_new_revision(self):
        self.request("00:00:10-00:00:20")
        dr.run(self.cfg)
        self.notion.rows[ROW]["Details"] = "Source: L2\nInterval: 00:00:30-00:00:45"
        self.later()
        rec = self.record()
        self.assertEqual((rec["revision"], rec["evidence"]["delivery"]["interval"]), (2, [30.0, 45.0]))
        self.assertEqual(len(self.delivered()), 2)  # the first is never removed by itself

    def test_the_render_lock_is_left_to_its_owner(self):
        lock = self.root / "workspace" / ".render.lock"
        lock.mkdir(parents=True)
        self.request("00:00:10-00:00:20")
        dr.run(self.cfg)
        rec = self.record()
        self.assertEqual((rec["state"], rec["tries"], self.delivered()), ("retry", 0, []))
        self.assertTrue(lock.is_dir())
        lock.rmdir()
        self.later()
        self.assertEqual(self.record()["state"], "delivered")

    def test_interrupted_upload_ends_in_one_file_and_one_reply(self):
        def cut(src, out, *a):
            out.write(src.read(100))
            raise OSError(errno.EIO, "synthetic")

        self.request("00:00:10-00:00:20")
        with mock.patch.object(dot_playback.shutil, "copyfileobj", cut):
            dr.run(self.cfg)
        self.assertEqual((self.record()["state"], self.delivered(), self.notion.writes), ("retry", [], []))
        self.later()
        self.assertEqual((self.record()["state"], len(self.delivered()), len(self.notion.writes)), ("delivered", 1, 1))

    def test_expired_access_alerts_once_and_recovers(self):
        self.cfg["dot_requests"]["playback"]["destination"]["expires"] = "2026-01-01T00:00:00+00:00"
        self.request("00:00:10-00:00:20")
        dr.run(self.cfg)
        self.assertEqual((self.record()["state"], self.record()["blocker"]["category"]), ("needs_ose", "expired"))
        self.alerts()
        self.later()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(len(self.notion.writes), 1)
        self.cfg["dot_requests"]["playback"]["destination"]["expires"] = ""
        self.later(4)
        self.assertEqual(self.record()["state"], "delivered")
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(watcher_health.snapshot(self.cfg)["alerts"], {})

    def test_blockers(self):
        play = self.cfg["dot_requests"]["playback"]
        destination = dict(play["destination"])
        cases = [("route", lambda: play["destination"].update(adapter="public-link")),
                 ("destination", lambda: play["destination"].update(pin="other")),
                 ("destination", lambda: os.chmod(self.dest, 0o755)),
                 ("storage", lambda: play.update(max_bytes=10)),
                 ("source-changed", lambda: self.cfg["dot_requests"]["sources"]["src_l2"].update(sha256="b" * 64))]
        sources = {k: dict(v) for k, v in self.cfg["dot_requests"]["sources"].items()}
        for category, breakit in cases:
            play.update(destination=dict(destination), max_bytes=50_000_000)
            os.chmod(self.dest, 0o700)
            self.cfg["dot_requests"]["sources"] = {k: dict(v) for k, v in sources.items()}
            (self.cfg["data"] / "dot-requests.db").unlink(missing_ok=True)
            self.notion.rows.clear()
            breakit()
            self.request("00:00:10-00:00:20")
            dr.run(self.cfg)
            self.assertEqual(self.record()["blocker"]["category"], category)
            self.assertEqual(self.delivered(), [], category)

    def test_disk_full_stops_before_writing(self):
        self.cfg["alerts"]["min_free_gb"] = 1
        self.request("00:00:10-00:00:20")
        with mock.patch.object(shutil, "disk_usage", return_value=shutil._ntuple_diskusage(100, 100, 0)):
            dr.run(self.cfg)
        self.assertEqual((self.record()["blocker"]["category"], self.delivered()), ("storage", []))
        self.assertFalse((self.cfg["data"] / "dot-playback").exists())

    def test_bystanders_and_an_unverified_shot(self):
        self.check.return_value = (False, "Another person is visible")
        self.request("00:00:10-00:00:20")
        dr.run(self.cfg)
        self.assertEqual((self.record()["state"], self.delivered()), ("waiting_dot", []))
        self.assertIn("another person is visible", self.reply())
        self.check.return_value = (None, "unknown")
        self.notion.rows[ROW]["Details"] = "Source: L2\nInterval: 00:00:30-00:00:40"
        self.later()
        self.assertEqual((self.record()["state"], self.delivered()), ("retry", []))

    def test_a_too_long_interval_is_never_shortened(self):
        self.request("00:00:00-00:05:00")
        dr.run(self.cfg)
        self.assertEqual((self.record()["state"], self.delivered()), ("waiting_dot", []))
        self.assertIn("never shortened", self.reply())


if __name__ == "__main__":
    unittest.main()
