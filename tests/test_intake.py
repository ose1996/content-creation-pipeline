"""Intake against a temporary folder: Drive, fetch.py and ingest.py are stubbed.
Run: python3 -m unittest discover tests"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import intake  # noqa: E402
import logbook  # noqa: E402


class IntakeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.drive = self.tmp / "Drive Inbox"
        self.drive.mkdir()
        self.cfg = {"name": "t", "inbox": self.tmp / "inbox", "data": self.tmp / "data"}
        self.cfg["inbox"].mkdir()
        self.cfg["data"].mkdir()
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        con.execute("create table sources (id text primary key)")
        con.commit()
        con.close()
        self.ids = {}
        old_drive_id, old_emit = intake.drive_id, logbook.emit
        self.addCleanup(setattr, intake, "drive_id", old_drive_id)  # never leak the stubs into other test modules
        self.addCleanup(setattr, logbook, "emit", old_emit)
        intake.drive_id = lambda f: self.ids.get(f.name)
        self.fetches = []
        self.rows = []
        logbook.emit = lambda *a, **k: self.rows.append(a[3])

    def video(self, name, size=9 << 20):
        f = self.drive / name
        f.write_bytes(os.urandom(size))
        self.ids[name] = "1" + name.replace(".", "x") * 4
        return f

    def fetch(self, src, dst):
        self.fetches.append(src.name)
        shutil.copy(src, dst)
        return True

    def test_copied_checked_then_moved(self):
        self.video("IMG_1.MOV")
        self.assertEqual(intake.receive(self.cfg, self.drive, self.fetch), 1)
        self.assertFalse((self.drive / "IMG_1.MOV").exists())
        self.assertTrue((self.drive / "Processed" / "IMG_1.MOV").exists())
        self.assertEqual(len(intake.videos(self.cfg["inbox"])), 1)

    def test_incomplete_copy_never_moves_the_original(self):
        self.video("IMG_1.MOV")

        def truncated(src, dst):
            dst.write_bytes(src.read_bytes()[:1000])
            return True
        self.assertEqual(intake.receive(self.cfg, self.drive, truncated), 0)
        self.assertTrue((self.drive / "IMG_1.MOV").exists())
        self.assertEqual(intake.videos(self.cfg["inbox"]), [])

    def test_no_drive_id_yet_waits(self):
        self.video("IMG_1.MOV")
        self.ids.clear()
        self.assertEqual(intake.receive(self.cfg, self.drive, self.fetch), 0)
        self.assertEqual(self.fetches, [])

    def test_interrupted_after_copy_reuses_it(self):
        f = self.video("IMG_1.MOV")
        local = self.cfg["inbox"] / "drive_earlier_IMG_1.MOV"
        shutil.copy(f, local)  # a run copied it and recorded it, then stopped before moving the original
        intake.save(self.cfg, {"drive": {self.ids["IMG_1.MOV"]: {"local": local.name}}, "files": {}})
        self.assertEqual(intake.receive(self.cfg, self.drive, self.fetch), 1)
        self.assertEqual(self.fetches, [], "no second copy")
        self.assertEqual(len(intake.videos(self.cfg["inbox"])), 1)
        self.assertTrue((self.drive / "Processed" / "IMG_1.MOV").exists())

    def ingest_result(self, ok):
        def run(f):
            if ok:
                con = sqlite3.connect(self.cfg["data"] / "studio.db")
                con.execute("insert or ignore into sources values (?)", (intake.source_id(f),))
                con.commit()
                con.close()
            return SimpleNamespace(stdout="" if ok else "FAILED: whisper missing", stderr="")
        return run

    def test_failed_transcription_backs_off_then_gives_up(self):
        self.video("IMG_1.MOV")
        intake.receive(self.cfg, self.drive, self.fetch)
        self.assertEqual(intake.transcribe(self.cfg, self.ingest_result(False))["FAILED"], 1)
        self.assertEqual(intake.transcribe(self.cfg, self.ingest_result(False))["FAILED"], 0, "waits before retrying")
        for _ in range(2):  # let the backoff pass, fail again
            st = intake.load(self.cfg)
            for rec in st["files"].values():
                rec["next_try"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            intake.save(self.cfg, st)
            res = intake.transcribe(self.cfg, self.ingest_result(False))
        self.assertEqual(res["GAVE_UP"], 1)
        self.assertEqual(len(self.rows), 1, "asks once")
        self.assertEqual(intake.due(self.cfg, intake.load(self.cfg)), [], "stops retrying")

    def test_retry_succeeds_once(self):
        self.video("IMG_1.MOV")
        intake.receive(self.cfg, self.drive, self.fetch)
        intake.transcribe(self.cfg, self.ingest_result(False))
        st = intake.load(self.cfg)
        for rec in st["files"].values():
            rec["next_try"] = None
        intake.save(self.cfg, st)
        self.assertEqual(intake.transcribe(self.cfg, self.ingest_result(True))["TRANSCRIBED"], 1)
        self.assertEqual(intake.transcribe(self.cfg, self.ingest_result(True))["TRANSCRIBED"], 0, "only once")


if __name__ == "__main__":
    unittest.main()
