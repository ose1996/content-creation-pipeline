"""OF-014 alerts on temporary records, a synthetic clock and a recorded sender. Nothing is shown or installed."""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import logbook  # noqa: E402
import watcher_health as health  # noqa: E402
from test_dot_requests import ROW, config  # noqa: E402

LOW = shutil._ntuple_diskusage(100, 100, 0)


class Records(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.cfg = config(Path(t.name).resolve())
        self.cfg["alerts"] = {"enabled": True, "min_free_gb": 0}
        self.sent, self.works = [], True
        self.t0 = time.time()

    def send(self, title, message):
        self.sent.append(message)
        return self.works

    def check(self, after=0, monitor=False):
        return health.check(self.cfg, monitor=monitor, now=self.t0 + after, send=self.send)

    def beat(self, after):
        logbook.beat(self.cfg, "watch")
        os.utime(self.cfg["data"] / ".beat-watch", (self.t0 + after,) * 2)


class Alerts(Records):
    def test_off_does_nothing(self):
        self.cfg["alerts"]["enabled"] = False
        with mock.patch.object(shutil, "disk_usage", return_value=LOW):
            self.assertEqual(self.check(), [])
        self.assertFalse((self.cfg["data"] / "health.json").exists())

    def test_stopped_watcher_alerts_once_after_grace_and_rearms(self):
        self.beat(0)
        for t in (0, 300, 600, 900, 1200, 1500):
            self.check(t, monitor=True)
        self.assertEqual(len(self.sent), 1)
        self.beat(1800)
        self.check(1800, monitor=True)
        for t in (2100, 2400, 2700, 3000):
            self.check(t, monitor=True)
        self.assertEqual(len(self.sent), 2)

    def test_sleep_is_not_reported(self):
        self.beat(0)
        self.check(0, monitor=True)
        self.check(8 * 3600, monitor=True)  # the Mac slept: the heartbeat is old, the monitor's gap says why
        self.beat(8 * 3600 + 60)
        self.check(8 * 3600 + 300, monitor=True)
        self.assertEqual(self.sent, [])

    def test_low_disk_alerts_once_and_again_after_recovery(self):
        with mock.patch.object(shutil, "disk_usage", return_value=LOW):
            self.cfg["alerts"]["min_free_gb"] = 2
            self.check(0)
            self.check(60)
        self.cfg["alerts"]["min_free_gb"] = 0
        self.check(120)
        with mock.patch.object(shutil, "disk_usage", return_value=LOW):
            self.cfg["alerts"]["min_free_gb"] = 2
            self.check(180)
        self.assertEqual(len(self.sent), 2)

    def test_a_notification_that_fails_is_kept_and_tried_again(self):
        self.works = False
        with mock.patch.object(shutil, "disk_usage", return_value=LOW):
            self.cfg["alerts"]["min_free_gb"] = 2
            self.check(0)
            self.check(60)
            self.assertFalse(health.snapshot(self.cfg)["alerts"]["disk"]["delivered"])
            self.works = True
            self.check(1000)
            self.check(2000)
        self.assertEqual(len(self.sent), 2)

    def test_only_a_persistent_failure_alerts_and_its_words_stay_private(self):
        for t in (0, 600, 1200):
            health.note_failure(self.cfg, "Rendering failed", now=self.t0 + t)
            self.check(t)
        self.assertEqual(self.sent, [])
        health.note_failure(self.cfg, "Rendering failed", now=self.t0 + 1900)
        self.check(1900)
        self.check(1960)
        self.assertEqual(len(self.sent), 1)
        (self.cfg["data"] / "trouble.json").write_text(json.dumps({"sync|the sync": {
            "first": "2026-01-01T00:00:00+00:00", "tries": 9, "last_error": "API 401 secret-token-123"}}))
        self.check(2000)
        self.assertNotIn("secret-token", " ".join(self.sent))
        self.assertIn("permission or sign-in", self.sent[-1])

    def test_a_decision_alerts_once_until_it_is_answered(self):
        row = {"url": "https://app.notion.com/p/" + ROW, "For": "Ose", "Status": "Open", "Entry": "Choose a title"}
        health.decisions(self.cfg, [row])
        self.check(0)
        health.decisions(self.cfg, [row])
        self.check(600)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("Choose a title", self.sent[0])
        health.decisions(self.cfg, [])
        self.check(1200)
        self.assertEqual(health.snapshot(self.cfg)["alerts"], {})

    def test_state_is_owner_only(self):
        self.check(0)
        self.assertEqual(os.stat(self.cfg["data"] / "health.json").st_mode & 0o777, 0o600)



class HeldSummary(Records):
    """watch.sh's "scripts held" line is a review hold with a next actor, not an owner alert; nothing else changes."""

    def line(self) -> str:
        sh = (Path(health.__file__).parent / "watch.sh").read_text()
        said = re.search(r'notify "\$h (script\(s\) held:[^"]*)" Basso', sh)[1]
        return "3 " + said.replace("$P_REVIEWER", "Dot")

    def repeat(self, message, start=0):
        for t in (0, 900, 1900):
            health.note_failure(self.cfg, message, now=self.t0 + start + t)
        return self.check(start + 1900)

    def record(self, *holds):
        """(ref, outbox file or None): a recorded block and, if any, its log row."""
        data = self.cfg["data"]
        block = {"card": "c", "at": "2026-12-22T10:00:00+00:00"}
        (data / "blocked.json").write_text(json.dumps({ref: dict(block, entry=f"Not rendered: {ref}") for ref, _ in holds}))
        for name in ("outbox.jsonl", "outbox-sent.jsonl"):
            (data / name).write_text("".join(json.dumps(dict(block, ref=ref, type="Blocked", entry=f"Not rendered: {ref}",
                                                             **{"for": "Dot"})) + "\n" for ref, f in holds if f == name))

    def incident(self):
        return next(i for i in health.snapshot(self.cfg)["incidents"] if i["key"].startswith("failure:"))

    def test_the_watchers_own_line_is_a_quiet_hold_with_the_next_actor(self):
        self.record(("a", "outbox-sent.jsonl"))
        self.assertEqual(self.repeat(self.line()), [])
        i = self.incident()
        self.assertEqual((i["needs"], i["owner"], self.sent), (False, "Dot", []))
        self.assertIn("Sent in the Production log to Dot. Next: Dot.", i["message"])

    def test_an_unsent_or_unrecorded_hold_is_said_first(self):
        self.record(("a", "outbox.jsonl"), ("b", None))
        self.repeat(self.line())
        i = self.incident()
        self.assertEqual(i["owner"], "Production")
        self.assertIn("1 hold(s) NOT SENT yet (queued for Dot). 1 hold(s) with NO DELIVERY RECORD", i["message"])
        self.assertIn("Next: Production.", i["message"])
        self.record()
        self.check(1960)
        self.assertIn("NO ROUTE RECORDED", self.incident()["message"])

    def test_only_this_blocks_own_row_proves_delivery(self):
        self.record(("a", "outbox-sent.jsonl"))
        data = self.cfg["data"]
        self.assertEqual(health.delivered_to(health.holds(self.cfg)[0]), "Dot")
        sent = json.loads((data / "outbox-sent.jsonl").read_text())
        for change in ({"at": "2026-12-20T10:00:00+00:00"}, {"card": "other"}):  # an earlier block, the same title
            (data / "outbox-sent.jsonl").write_text(json.dumps(dict(sent, **change)) + "\n")
            self.assertEqual((health.holds(self.cfg)[0]["delivery"], health.held_route(self.cfg)[0]), (None, "Production"))
        (data / "outbox-sent.jsonl").write_text(json.dumps(sent) + "\n{half a li")
        self.assertEqual(health.holds(self.cfg)[0]["delivery"], "sent")  # its own row is still there
        (data / "outbox.jsonl").write_text("{half a li")  # a damaged queue may hold a newer unsent one
        self.assertEqual(health.holds(self.cfg)[0]["delivery"], "unknown")
        (data / "blocked.json").write_text(json.dumps({"a": "damaged"}))
        self.assertIsNone(health.holds(self.cfg))

    def test_no_time_or_differing_receipts_prove_nothing(self):
        self.record(("a", "outbox-sent.jsonl"))
        data = self.cfg["data"]
        sent = json.loads((data / "outbox-sent.jsonl").read_text())
        block = json.loads((data / "blocked.json").read_text())["a"]

        def got(blocked, sent_rows, queued=()):
            (data / "blocked.json").write_text(json.dumps({"a": blocked}))
            for name, rows in (("outbox-sent.jsonl", sent_rows), ("outbox.jsonl", queued)):
                (data / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
            return health.holds(self.cfg)[0]["delivery"]
        for at in (None, "", "yesterday", "2026-12-22T10:00:00", 5):  # the same unusable value on both proves nothing
            with self.subTest(at=at):
                self.assertIsNone(got(dict(block, at=at), [dict(sent, at=at)]))
        bare = {k: v for k, v in block.items() if k != "at"}
        self.assertIsNone(got(bare, [{k: v for k, v in sent.items() if k != "at"}]))
        self.assertEqual(got(block, [dict(sent, sent="later", by="api"), sent]), "sent")
        self.assertEqual(got(block, [dict(sent, sent="later")], [dict(sent, tried=True)]), "queued")  # a retry
        for other in ({"for": "Ose"}, {"details": "another reason"}, {"op": "abc"}):
            with self.subTest(other=other):
                self.assertEqual(got(block, [sent, dict(sent, **other)]), "unknown")
                self.assertEqual(got(block, [sent], [dict(sent, **other)]), "unknown")
                self.assertEqual(health.held_route(self.cfg)[0], "Production")

    def test_a_sentence_too_long_to_be_recorded_whole_is_an_ordinary_failure(self):
        name = "R" * 86
        self.cfg["people"]["reviewer"] = name
        whole = health.normalized(self.line().replace("Dot", name))
        self.assertEqual(len(whole), 200)  # capped storage can't tell this from anything that follows it
        self.assertFalse(health.held_summary(self.cfg, whole))

    def test_anything_added_and_real_failures_still_alert(self):
        for n, message in enumerate((self.line() + " Rendering an approved script failed.",
                                     "Rendering an approved script failed. See workspace/t/data/watch.log")):
            self.repeat(message, start=n * 10)
        self.assertEqual(len(self.sent), 2)

    def test_the_old_owner_alert_closes_and_other_alerts_stay(self):
        with mock.patch.object(health, "held_summary", return_value=False):  # as the old code alerted
            for t in (0, 900, 1900):
                health.note_failure(self.cfg, "Production log sync failed", now=self.t0 + t)
            self.repeat(self.line())
        self.assertEqual(len(health.snapshot(self.cfg)["alerts"]), 2)
        self.check(1960)
        st = health.snapshot(self.cfg)
        self.assertEqual([a["message"].split(".")[0] for a in st["alerts"].values()], ["A watcher step keeps failing"])
        self.assertCountEqual([h.get("resolution") for h in st["history"]], ["reclassified", None])
        self.assertEqual(len(st["incidents"]), 2)
        self.assertEqual(len(self.sent), 2)


if __name__ == "__main__":
    unittest.main()
