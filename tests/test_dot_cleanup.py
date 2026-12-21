"""OF-014 v2: cleanup of the handler's own files and the review fixes, on synthetic rows, files and footage in temporary
folders, with a fake Notion and temporary locks. No service is called."""
import errno
import fcntl
import hashlib
import json
import os
import shutil
import stat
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
import dot_playback  # noqa: E402
import dot_requests as dr  # noqa: E402
import footage  # noqa: E402
import notion_api  # noqa: E402
import source_review_media as media  # noqa: E402
import status  # noqa: E402
import sync  # noqa: E402
import watcher_health  # noqa: E402
from test_dot_requests import ROW, Base, live_records  # noqa: E402
from test_status import FAKE_PAGE, NODE  # noqa: E402

try:
    import imageio_ffmpeg
    FFMPEG = Path(imageio_ffmpeg.get_ffmpeg_exe())
except (ImportError, RuntimeError):
    FFMPEG = None

DAY = 86400
OTHER = "4339a9fc328e81a9aec5e1e7ba5d0999"
SOURCE = SOURCE_SHA = _TMP = None


def setUpModule():
    global SOURCE, SOURCE_SHA, _TMP
    if not FFMPEG:
        return
    _TMP = tempfile.TemporaryDirectory()
    SOURCE = Path(_TMP.name).resolve() / "live.mp4"
    subprocess.run([str(FFMPEG), "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64:r=30:d=60",
                    "-f", "lavfi", "-i", "aevalsrc=if(lt(mod(t\\,7)\\,1)\\,0.5*sin(2*PI*440*t)\\,0):s=16000:d=60",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(SOURCE)],
                   check=True)
    SOURCE_SHA = autoedit.file_sha256(SOURCE)


def tearDownModule():
    if _TMP:
        _TMP.cleanup()


class Gate(Base):
    """A request row is answered only while it is authorized, and never reaches another responder."""

    def setUp(self):
        super().setUp()
        live_records(self.cfg)

    def later(self):
        dr.run(self.cfg, now=dr.now_s() + 7200)

    def test_unauthorized_request_rows_are_withheld_and_not_recorded(self):
        for row in (dict(created="2026-11-01T00:00:00.000Z"), dict(parent="f" * 32), dict(for_="Ose"),
                    dict(status="Blocked"), dict(entry="Please look", details="context\nDot request: facts")):
            self.notion.rows.clear()
            (self.cfg["data"] / "dot-requests.db").unlink(missing_ok=True)
            left = self.ask(**row)
            self.assertEqual(left, [], row)
            self.assertEqual(len(dr.records(self.cfg)), 1 if "entry" in row else 0, row)
        self.cfg["dot_requests"]["channel"] = {"log_database": "e" * 32}
        self.assertEqual(self.ask(), [])
        self.assertEqual(self.notion.writes, [])

    def test_other_readers_of_the_log_never_see_request_rows(self):
        self.notion.add(created="2026-11-01T00:00:00.000Z")
        self.notion.add(OTHER, entry="Please tighten the cut")
        self.assertEqual([r["Entry"] for r in sync.log_rows(self.cfg)], ["Please tighten the cut"])
        self.assertEqual(len(sync.log_rows(self.cfg, requests=True)), 2)
        self.cfg["dot_requests"]["enabled"] = False
        self.assertEqual(len(sync.log_rows(self.cfg)), 2)

    def test_removed_marker_closes_before_any_work(self):
        self.ask(details="Source: L2")
        self.notion.rows[ROW]["Entry"] = "never mind"
        dr.run(self.cfg)
        self.assertEqual((self.record()["state"], self.notion.writes), ("done", []))

    def test_status_opt_in_and_direction_are_checked_before_work(self):
        self.ask(details="Source: L2")
        since = self.cfg["dot_requests"]["since"]
        for breakit, restore in (
                (lambda: self.notion.rows[ROW].update(Status="Blocked"),
                 lambda: self.notion.rows[ROW].update(Status="Open")),
                (lambda: self.notion.rows[ROW].update(For="Ose"),
                 lambda: self.notion.rows[ROW].update(For="Production")),
                (lambda: self.cfg["dot_requests"].update(since="2027-01-01T00:00:00+00:00"),
                 lambda: self.cfg["dot_requests"].update(since=since))):
            breakit()
            self.later()
            self.assertEqual((self.record()["state"], self.notion.writes), ("held", []))
            restore()
            con = dr.database(self.cfg)
            rec = dr.tracked(con, ROW)
            self.assertTrue(dr.admit(self.cfg, con, rec, dr.read_row(self.cfg, ROW), dr.now_s()))
            self.assertEqual(rec["state"], "queued")
            rec["next_try"] = None
            dr.save(con, rec)
            con.close()
        self.later()
        self.assertEqual((self.record()["state"], len(self.notion.writes)), ("done", 1))

    def test_a_retried_write_is_checked_again(self):
        for change, state in ((dict(Entry="withdrawn"), "done"), (dict(parent="f" * 32), "held"),
                              (dict(Status="Blocked"), "held"), (dict(For="Ose"), "held")):
            self.notion.rows.clear()
            (self.cfg["data"] / "dot-requests.db").unlink(missing_ok=True)
            self.notion.fail = ["refused"]
            self.ask(details="Source: L2")
            dr.run(self.cfg)
            self.notion.rows[ROW].update(change)
            self.later()
            self.assertEqual((self.record()["state"], self.notion.writes), (state, []), change)

    def test_a_failed_read_never_redoes_delivered_work(self):
        self.ask(details="Source: L2")
        dr.run(self.cfg)
        con = dr.database(self.cfg)
        rec = dr.tracked(con, ROW)
        rec.update(state="delivered", polled=None)
        dr.save(con, rec)
        con.close()
        with mock.patch.object(notion_api, "get", side_effect=notion_api.NotionError("down")):
            self.later()
        self.assertEqual((self.record()["state"], len(self.notion.writes)), ("delivered", 1))


class Baseline(Base):
    def setUp(self):
        super().setUp()
        banked = [{"id": f"b{i}", "start": float(i % 75), "end": float(i % 75) + 0.5, "reason": "weak"}
                  for i in range(80)]
        explicit = [{"id": f"L{i}", "start": 1000.0 + i, "end": 1000.5 + i,
                     "handled": {"1:Bank": {"result": "banked", "at": "2026-11-20T00:00:00+00:00"}}}
                    for i in range(15)]
        carded = [{"id": f"k{i}", "start": 2000.0 + i, "end": 2000.5 + i, "acted": {"result": "card"}}
                  for i in range(5)]
        undecided = [{"id": f"u{i}", "start": 3000.0 + i, "end": 3000.5 + i} for i in range(3)]
        rows = {c["id"]: "43390000328e81a9aec5e1e7ba5d%04d" % n
                for n, c in enumerate(banked + explicit + carded + undecided)}
        lv = {"status": "batched", "batched": "2026-11-15T00:00:00+00:00", "banked": banked,
              "candidates": explicit + carded + undecided, "rows": rows}
        later = {"status": "batched", "batched": "2026-12-15T00:00:00+00:00", "candidates": [{"id": "n1"}],
                 "banked": [{"id": "n2"}]}
        (self.cfg["data"] / "live.json").write_text(json.dumps({"lives": {"src_l2": lv, "src_new": later}}))

    def test_95_of_103_banked_with_new_discoveries_apart(self):
        n = dr.baseline(self.cfg)
        self.assertEqual((n["rows"], n["banked"], n["banked_explicitly"], n["banked_by_production"]), (103, 95, 15, 80))
        self.assertEqual((n["carded"], n["undecided_proposals"], n["new_discoveries"]), (5, 3, 2))
        self.assertEqual((n["duplicate_ranges"], n["distinct_banked"]), (5, 90))
        self.assertEqual(self.notion.writes, [])

    def test_a_closed_row_is_never_pointed_to_keep_or_rework(self):
        for cid, offered in (("L1", False), ("k1", False), ("b1", True), ("u1", True)):
            said = dr.reconsider(self.cfg, {"source": "L2", "candidate": cid})
            self.assertEqual("Keep or Rework" in said, offered, cid)


class Cleanup(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(footage, "ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)
        self.store = self.cfg["data"] / "dot-playback"
        self.store.mkdir(mode=0o700)
        self.request("dr-done", "done", 30)

    def request(self, rid, state, days=0, evidence=None):
        con = dr.database(self.cfg)
        dr.save(con, {"id": rid, "row": rid, "revision": 1, "state": state, "evidence": evidence or {}, "kind": "facts",
                      "owner": "none", "next_action": "none", "result": "", "tries": 0,
                      "done_at": dr.stamp(dr.now_s() - days * DAY) if state == "done" else None})
        con.close()

    def file(self, name, request="dr-done", kind="excerpt", body=b"x" * 100):
        p = self.store / name
        p.write_bytes(body)
        p.chmod(0o600)
        dot_cleanup.record(self.cfg, p, kind, request, sha256=hashlib.sha256(body).hexdigest())
        return p

    def allow(self, cap=1_000_000):
        self.cfg["dot_requests"]["cleanup"] = {"enabled": True, "retention_days": 14, "max_bytes_per_run": cap}

    def test_off_by_default_reports_and_deletes_nothing(self):
        p = self.file("a.mp4")
        self.assertEqual([x["status"] for x in dot_cleanup.inventory(self.cfg)], ["eligible"])
        res = dot_cleanup.run(self.cfg)
        self.assertEqual((res["mode"], res["eligible"], res["eligible_bytes"], res["removed"]), ("report", 1, 100, 0))
        self.assertTrue(p.exists())
        self.cfg["dot_requests"]["enabled"] = False
        self.assertIsNone(dot_cleanup.run(self.cfg))

    def test_dry_run_changes_nothing(self):
        p = self.file("a.mp4")
        self.allow()
        before = (self.cfg["data"] / "dot-cleanup.json").read_bytes()
        with mock.patch.object(common, "pipeline", return_value=self.cfg), \
                mock.patch.object(sys, "argv", ["x", "t", "dry-run"]), mock.patch("builtins.print") as said:
            dot_cleanup.main()
        self.assertIn("would remove 1 file(s), 100 bytes", said.call_args_list[0].args[0])
        self.assertEqual((self.cfg["data"] / "dot-cleanup.json").read_bytes(), before)
        self.assertTrue(p.exists())

    def test_cap_and_retention(self):
        self.request("dr-new", "done", 1)
        a, b, fresh = self.file("a.mp4"), self.file("b.mp4"), self.file("c.mp4", "dr-new")
        self.allow(cap=150)
        res = dot_cleanup.run(self.cfg)
        self.assertEqual((res["removed"], res["bytes"]), (1, 100))
        self.assertEqual(res["skipped"], {"over the run cap": 1, "inside retention": 1})
        self.assertEqual([a.exists(), b.exists(), fresh.exists()], [False, True, True])
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 1)

    def test_open_unconfirmed_unknown_changed_linked_and_unrecorded_files_stay(self):
        self.request("dr-open", "delivered")
        self.request("dr-held", "held")
        shared = self.file("shared.mp4")
        dot_cleanup.refer(self.cfg, shared, "dr-open")
        same = self.file("same.mp4", body=b"same")
        self.request("dr-user", "confirming",
                     evidence={"delivery": {"sha256": hashlib.sha256(b"same").hexdigest()}})
        held = self.file("held.mp4", "dr-held")
        unknown = self.file("unknown.mp4", "dr-gone", body=b"u")
        changed = self.file("changed.mp4", body=b"c" * 10)
        changed.write_bytes(b"d" * 10)
        linked = self.file("linked.mp4", body=b"l")
        os.link(linked, self.root / "other-owner.mp4")
        readable = self.file("readable.mp4", body=b"r")
        readable.chmod(0o644)
        replaced = self.file("replaced.mp4", body=b"o")
        (self.store / "tmp").write_bytes(b"o")
        os.replace(self.store / "tmp", replaced)
        outside = self.root / "original.mp4"
        outside.write_bytes(b"original")
        outside.chmod(0o600)
        dot_cleanup.record(self.cfg, outside, "excerpt", "dr-done", sha256=hashlib.sha256(b"original").hexdigest())
        symlink = self.store / "symlink.mp4"
        symlink.symlink_to(outside)
        dot_cleanup.record(self.cfg, symlink, "excerpt", "dr-done")
        stranger = self.store / "stranger.mp4"
        stranger.write_bytes(b"?")
        self.allow()
        res = dot_cleanup.run(self.cfg)
        self.assertEqual(res["removed"], 0, res)
        for p in (shared, same, held, unknown, changed, linked, readable, replaced, outside, symlink, stranger):
            self.assertTrue(os.path.lexists(p), p.name)
        self.assertEqual(res["skipped"]["not made by this workflow"], 1)
        self.assertEqual(res["skipped"]["request still open"], 2)

    def test_locks_held_by_others_are_left_to_them(self):
        p = self.file("a.mp4")
        self.allow()
        for name, label in ((".production-writer.lock", "writer"), (".dot-cleanup.lock", "cleanup"),
                            (".dot-requests.lock", "requests")):
            with open(self.cfg["data"] / name, "a") as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(dot_cleanup.run(self.cfg), {"busy": label})
        render = self.root / "workspace" / ".render.lock"
        render.mkdir(parents=True)  # as a crashed or running render leaves it
        self.assertEqual(dot_cleanup.run(self.cfg), {"busy": "render"})
        self.assertTrue(render.is_dir() and p.exists())
        render.rmdir()
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 1)
        self.assertFalse(render.exists())

    def test_an_interrupted_removal_is_retried(self):
        a = self.file("a.mp4")
        self.allow()
        real = os.unlink

        def fail(path, *args, **kwargs):
            if path == "a.mp4":
                raise OSError(errno.EIO, "synthetic")
            return real(path, *args, **kwargs)

        with mock.patch.object(os, "unlink", fail):
            res = dot_cleanup.run(self.cfg)
        self.assertEqual((res["errors"], res["removed"], a.exists()), (1, 0, True))
        with mock.patch.object(dot_cleanup, "save", side_effect=OSError(errno.ENOSPC, "full")):
            res = dot_cleanup.run(self.cfg)
        self.assertEqual((res["removed"], res["errors"], a.exists()), (1, 1, False))
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 0)
        self.assertEqual(dot_cleanup.load(self.cfg)["files"], {})

    def test_low_disk_changes_nothing_that_is_eligible(self):
        self.request("dr-new", "done", 1)
        fresh = self.file("c.mp4", "dr-new")
        self.allow()
        with mock.patch.object(shutil, "disk_usage", return_value=shutil._ntuple_diskusage(100, 100, 0)):
            self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 0)
        self.assertTrue(fresh.exists())

    def test_a_damaged_manifest_deletes_nothing_and_is_kept(self):
        a = self.file("a.mp4")
        self.allow()
        (self.cfg["data"] / "dot-cleanup.json").write_text("{broken")
        with self.assertRaises(ValueError):
            dot_cleanup.run(self.cfg)
        self.assertEqual((a.exists(), (self.cfg["data"] / "dot-cleanup.json").read_text()), (True, "{broken"))
        self.assertEqual(dot_cleanup.last(self.cfg), {"unavailable": True})

    def test_scratch_is_removed_on_failure_and_after_a_crash(self):
        with self.assertRaises(RuntimeError):
            with dot_cleanup.scratch(self.cfg, "dr-done") as work:
                with tempfile.TemporaryDirectory() as inner:
                    self.assertEqual(Path(inner).parent, work)
                raise RuntimeError("synthetic")
        self.assertFalse(work.exists())
        self.assertNotEqual(tempfile.tempdir, str(work))
        crashed = self.cfg["data"] / "dot-scratch" / "run-crashed"
        (crashed / "deep").mkdir(parents=True)
        (crashed / "deep" / "part").write_bytes(b"12345")
        dot_cleanup.record(self.cfg, crashed, "scratch", "dr-done")
        res = dot_cleanup.run(self.cfg)
        self.assertEqual((res["removed"], (crashed / "deep" / "part").read_bytes()), (0, b"12345"))

    def crashed_scratch(self):
        """A scratch folder as a dead process leaves it: three recorded entries of its own."""
        root = self.cfg["data"] / "dot-scratch"
        root.mkdir(mode=0o700)
        run = root / "run-crashed"
        run.mkdir(mode=0o700)
        dot_cleanup.record(self.cfg, run, "scratch", "dr-done")
        for name in ("tmp-empty", "tmp-mixed"):
            (run / name).mkdir()
            dot_cleanup.record(self.cfg, run / name, "temp", "dr-done")
        (run / "part.mp4").write_bytes(b"12345")
        dot_cleanup.record(self.cfg, run / "part.mp4", "temp", "dr-done")
        return run

    def test_unrelated_files_and_folders_survive_a_crash(self):
        run = self.crashed_scratch()
        (run / "replaced").write_bytes(b"mine")
        dot_cleanup.record(self.cfg, run / "replaced", "temp", "dr-done")
        (run / "new").write_bytes(b"theirs")
        os.replace(run / "new", run / "replaced")
        unrelated = [run / "note.txt", run / "theirs" / "deep.bin", run / "tmp-mixed" / "other"]
        (run / "theirs").mkdir()
        (run / "empty-theirs").mkdir()
        for p in unrelated:
            p.write_bytes(b"keep")
        for _ in range(2):
            res = dot_cleanup.run(self.cfg)  # deletion is off
            self.assertEqual(res["errors"], 0, res)
        self.assertEqual([p.read_bytes() for p in [*unrelated, run / "replaced"]], [b"keep"] * 3 + [b"theirs"])
        self.assertTrue((run / "empty-theirs").is_dir())
        self.assertFalse((run / "part.mp4").exists() or (run / "tmp-empty").exists())
        self.assertEqual(res["skipped"], {"holds unknown files": 2, "identity changed": 1})

    def test_a_crashed_folder_holding_only_recorded_entries_is_removed(self):
        run = self.crashed_scratch()
        res = dot_cleanup.run(self.cfg)
        self.assertEqual((res["removed"], res["bytes"], run.exists()), (4, 5, False), res)

    def test_unrelated_files_survive_a_normal_exit(self):
        with dot_cleanup.scratch(self.cfg, "dr-done") as work:
            (work / "mine").write_bytes(b"m")
            dot_cleanup.record(self.cfg, work / "mine", "temp", "dr-done")
            (work / "theirs").write_bytes(b"t")
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["theirs"])

    def test_a_clip_left_without_its_receipt_is_removed_only_when_inactive_expired_and_unchanged(self):
        self.request("dr-open", "queued")
        self.request("dr-new", "done", 1)
        old = self.file("excerpt-a.mp4")
        active = self.file("excerpt-b.mp4")
        dot_cleanup.refer(self.cfg, active, "dr-open")
        changed = self.file("excerpt-c.mp4")
        changed.write_bytes(b"y" * 100)
        fresh = self.file("excerpt-d.mp4", "dr-new")
        clips = [old, active, changed, fresh]
        self.assertEqual([dot_cleanup.reconcile(self.cfg, p) for p in clips], [False] * 4)
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 0)
        self.assertEqual([p.exists() for p in clips], [True] * 4)
        self.allow()
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 1)
        self.assertEqual([p.exists() for p in clips], [False, True, True, True])

    def test_a_clip_and_its_receipt_go_only_together(self):
        pairs = {k: [self.file(f"excerpt-{k}.mp4", body=k.encode() * 100),
                     self.file(f"excerpt-{k}.json", body=b"r" * 100)] for k in "pqs"}
        pairs["p"][0].write_bytes(b"z" * 100)
        self.request("dr-user", "delivered",
                     evidence={"delivery": {"sha256": hashlib.sha256(b"q" * 100).hexdigest()}})
        self.allow(cap=150)  # s is eligible but the two don't fit together
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 0)
        self.allow()
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 2)
        self.assertEqual({k: [p.exists() for p in v] for k, v in pairs.items()},
                         {"p": [True, True], "q": [True, True], "s": [False, False]})

    def test_the_status_page_shows_the_recorded_run_only(self):
        self.file("a.mp4")
        self.cfg["alerts"] = {"enabled": False}
        with mock.patch.object(status, "running", lambda root: []), \
                mock.patch.object(common, "USAGE_LOG", self.root / "usage.jsonl"):
            self.assertIsNone(status.data(self.cfg)["board"]["cleanup"])
            dot_cleanup.run(self.cfg)
            d = status.data(self.cfg)
        self.assertEqual(d["board"]["cleanup"]["eligible"], 1)
        self.assertEqual(self.notion.writes, [])
        if NODE:
            script = status.PAGE.split("<script>")[1].split("</script>")[0]
            js = (FAKE_PAGE + script + f"\nwindow.showStatus({json.dumps(d)});\n"
                  "console.log(JSON.stringify([els.cleanup.textContent, els.totals.textContent]));\n")
            r = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True, timeout=30, cwd=self.root)
            self.assertEqual(r.returncode, 0, r.stderr)
            cleanup, totals = json.loads(r.stdout)
            self.assertIn("Cleanup (report)", cleanup)
            self.assertIn("Alerts marked false: 0", totals)


@unittest.skipUnless(FFMPEG, "FFmpeg is required")
class Delivery(Base):
    def setUp(self):
        super().setUp()
        self.dest = self.root / "dest"
        self.dest.mkdir(mode=0o700)
        (self.dest / ".dot-destination").write_text("pin-1")
        self.cfg["dot_requests"].update(
            sources={"src_l2": {"sha256": SOURCE_SHA, "aliases": ["L2"], "path": str(SOURCE)}},
            playback={"enabled": True, "max_bytes": 50_000_000,
                      "destination": {"adapter": "local-test", "path": str(self.dest), "pin": "pin-1"}},
            cleanup={"enabled": True, "retention_days": 14, "max_bytes_per_run": 50_000_000})
        man = self.cfg["data"] / "sources" / "src_l2"
        man.mkdir(parents=True)
        (man / "manifest.json").write_text('{"duration_s": 60, "has_audio": true}')
        for p in (mock.patch.object(footage, "ROOT", self.root), mock.patch.object(footage.autoedit, "FFMPEG", FFMPEG),
                  mock.patch.object(common, "USAGE_LOG", self.root / "usage.jsonl"),
                  mock.patch.object(common, "people_clear", return_value=(True, ""))):
            self.people = p.start()
            self.addCleanup(p.stop)
        self.ask(entry="Dot request: playback", details="Source: L2\nInterval: 00:00:10-00:00:20")

    def delivered(self):
        return sorted(p.name for p in self.dest.iterdir() if p.name != ".dot-destination")

    def name(self):
        key = footage.key([media.SCHEMA, SOURCE_SHA, 10.0, 20.0, True])
        return f"dot-{hashlib.sha256(key.encode()).hexdigest()[:16]}.mp4"

    def scratch_left(self):
        return list((self.cfg["data"] / "dot-scratch").iterdir())

    def test_delivery_leaves_no_scratch_and_is_cleaned_only_after_completion_and_retention(self):
        dr.run(self.cfg)
        self.assertEqual(self.record()["state"], "delivered")
        self.assertEqual((self.delivered(), self.scratch_left()), ([self.record()["evidence"]["delivery"]["file"]], []))
        store = self.cfg["data"] / "dot-playback"
        self.assertEqual(len(list(store.iterdir())), 2)
        self.assertEqual(dot_cleanup.run(self.cfg, now=dr.now_s() + 30 * DAY)["removed"], 0)
        self.notion.rows[ROW]["Reply"] += "\nPlayback confirmed"
        dr.run(self.cfg, now=dr.now_s() + 3600)
        self.assertEqual(self.record()["state"], "done")
        self.assertEqual(dot_cleanup.run(self.cfg)["removed"], 0)
        res = dot_cleanup.run(self.cfg, now=dr.now_s() + 30 * DAY)
        self.assertEqual((res["removed"], res["errors"]), (3, 0), res)
        self.assertEqual((self.delivered(), list(store.iterdir())), ([], []))
        self.assertTrue(SOURCE.exists())

    def test_a_row_that_changes_during_the_work_is_not_delivered_to(self):
        for change, state in ((dict(Status="Blocked"), "held"), (dict(Entry="withdrawn"), "done"),
                              (dict(Details="Source: L2\nInterval: 00:00:30-00:00:40"), None)):
            self.notion.rows.clear()
            (self.cfg["data"] / "dot-requests.db").unlink(missing_ok=True)
            self.ask(entry="Dot request: playback", details="Source: L2\nInterval: 00:00:10-00:00:20")

            def check(*a, **k):
                self.notion.rows[ROW].update(change)
                return True, ""

            with mock.patch.object(common, "people_clear", side_effect=check):
                dr.run(self.cfg)
            self.assertEqual((self.delivered(), self.notion.writes, self.scratch_left()), ([], [], []), change)
            if state:
                dr.run(self.cfg, now=dr.now_s() + 3600)
                self.assertEqual((self.record()["state"], self.delivered()), (state, []), change)

    def stored(self, suffix):
        return sorted((self.cfg["data"] / "dot-playback").glob(f"*{suffix}"))

    def another(self, pid, interval="00:00:10-00:00:20"):
        """A second request for an interval, run; its record."""
        self.ask(pid=pid, entry="Dot request: playback", details=f"Source: L2\nInterval: {interval}")
        dr.run(self.cfg)
        return {r["row"]: r for r in dr.records(self.cfg)}[pid]

    def close_all(self):
        for row in self.notion.rows.values():
            row["Status"] = "Done"
        dr.run(self.cfg, now=dr.now_s() + 2 * 3600)
        self.assertEqual({r["state"] for r in dr.records(self.cfg)}, {"done"})

    def test_a_clip_without_its_receipt_is_kept_and_never_redone(self):
        dr.run(self.cfg)
        (clip,), (receipt,) = self.stored(".mp4"), self.stored(".json")
        body = clip.read_bytes()
        receipt.unlink()
        later = dr.now_s() + 30 * DAY
        rec = self.another(OTHER)
        self.assertEqual(rec["blocker"]["category"], "interrupted")
        self.assertFalse(dot_cleanup.reconcile(self.cfg, clip))
        self.assertEqual(dot_cleanup.run(self.cfg, now=later)["removed"], 0)  # both requests open
        self.notion.rows[ROW]["Status"] = "Done"
        dr.run(self.cfg, now=dr.now_s() + 3600)
        dot_cleanup.run(self.cfg, now=later)  # the request waiting on the clip is still open
        self.assertEqual(clip.read_bytes(), body)
        self.close_all()
        dot_cleanup.run(self.cfg)  # inside retention
        self.assertEqual(clip.read_bytes(), body)
        dot_cleanup.run(self.cfg, now=later)
        self.assertFalse(clip.exists())

    def test_a_changed_clip_and_a_lone_receipt_are_kept(self):
        dr.run(self.cfg)
        (clip,), (receipt,) = self.stored(".mp4"), self.stored(".json")
        kept = receipt.read_bytes()
        clip.write_bytes(b"changed")
        for n, breakit in enumerate((lambda: None, receipt.unlink)):
            breakit()
            rec = self.another("4339a9fc328e81a9aec5e1e7ba5d1%03d" % n)
            self.assertEqual((rec["blocker"]["category"], clip.read_bytes()), ("interrupted", b"changed"))
        self.close_all()
        dot_cleanup.run(self.cfg, now=dr.now_s() + 30 * DAY)
        self.assertEqual(clip.read_bytes(), b"changed")
        clip.unlink()
        receipt.write_bytes(kept)
        receipt.chmod(0o600)
        rec = self.another("4339a9fc328e81a9aec5e1e7ba5d1999")
        self.assertEqual((rec["blocker"]["category"], receipt.read_bytes(), clip.exists()),
                         ("interrupted", kept, False))

    def test_a_half_stored_excerpt_is_redone_unless_it_changed(self):
        real = os.replace

        def cut(a, b, *args, **kwargs):
            if Path(b).parent.name == "dot-playback" and str(b).endswith(".json"):
                raise OSError(errno.EIO, "synthetic")
            return real(a, b, *args, **kwargs)

        with mock.patch.object(os, "replace", cut):
            dr.run(self.cfg)
        self.assertEqual((self.record()["state"], len(self.stored(".mp4")), self.stored(".json"), self.scratch_left()),
                         ("retry", 1, [], []))
        dr.run(self.cfg, now=dr.now_s() + 3600)
        self.assertEqual(self.record()["state"], "delivered")
        first = self.stored(".mp4")
        with mock.patch.object(os, "replace", cut):
            self.another(OTHER, "00:00:30-00:00:40")
        (half,) = [p for p in self.stored(".mp4") if p not in first]
        half.write_bytes(b"changed")
        dr.run(self.cfg, now=dr.now_s() + 3600)
        rec = {r["row"]: r for r in dr.records(self.cfg)}[OTHER]
        self.assertEqual((rec["blocker"]["category"], half.read_bytes()), ("interrupted", b"changed"))

    def test_the_encoder_output_is_recorded_while_it_is_being_checked(self):
        real, seen = media.verify, []

        def check(source, path, *args):
            entry = dot_cleanup.load(self.cfg)["files"].get(str(path)) or {}
            seen.append((entry.get("kind"), entry.get("ino") == path.stat().st_ino))
            return real(source, path, *args)

        with mock.patch.object(media, "verify", check):
            dr.run(self.cfg)
        self.assertEqual((seen, self.record()["state"]), ([("temp", True)], "delivered"))
        self.assertEqual({e["kind"] for e in dot_cleanup.load(self.cfg)["files"].values()}, {"excerpt", "copy"})

    def test_a_hard_linked_pending_file_is_never_truncated_or_changed(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(b"someone else's content")
        outside.chmod(0o644)
        pending = self.dest / f".{self.name()}.pending"
        os.link(outside, pending)
        dr.run(self.cfg)
        self.assertEqual(self.record()["blocker"]["category"], "interrupted")
        self.assertEqual(outside.read_bytes(), b"someone else's content")
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)
        self.assertEqual(self.delivered(), [pending.name])

    def test_an_interrupted_upload_is_reconciled_only_when_proven(self):
        def cut(src, out, *a):
            out.write(src.read(100))
            raise OSError(errno.EIO, "synthetic")

        with mock.patch.object(dot_playback.shutil, "copyfileobj", cut):
            dr.run(self.cfg)
        self.assertEqual((self.delivered(), self.scratch_left()), ([], []))
        with mock.patch.object(dot_playback.shutil, "copyfileobj", cut), \
                mock.patch.object(dot_cleanup, "reconcile", return_value=False):  # the process died mid-copy
            dr.run(self.cfg, now=dr.now_s() + 3600)
        self.assertEqual(self.delivered(), [f".{self.name()}.pending"])
        dr.run(self.cfg, now=dr.now_s() + 7200)
        self.assertEqual((self.delivered(), self.record()["state"]), ([self.name()], "delivered"))


class Metrics(Base):
    def test_interventions_and_false_alerts_come_from_recorded_facts(self):
        def check(at):
            watcher_health.check(self.cfg, send=lambda t, m: True, now=at)

        def count():
            return watcher_health.metrics(watcher_health.snapshot(self.cfg))

        row = {"url": "https://app.notion.com/p/" + ROW, "For": "Ose", "Entry": "decide"}
        watcher_health.decisions(self.cfg, [row])
        check(1000.0)
        self.assertEqual(count(), {"alerts_sent": 1, "interventions": 0, "false_alerts": 0})
        watcher_health.decisions(self.cfg, [])
        check(2000.0)
        self.assertEqual(count(), {"alerts_sent": 1, "interventions": 1, "false_alerts": 0})
        self.ask(entry="Dot request: publish")
        dr.run(self.cfg)
        check(3000.0)
        self.notion.rows[ROW]["Status"] = "Done"
        dr.run(self.cfg, now=dr.now_s() + 3600)
        check(4000.0)
        self.assertEqual(count()["interventions"], 2)
        first = watcher_health.snapshot(self.cfg)["history"][0]["id"]
        self.assertFalse(watcher_health.mark_false(self.cfg, "nothing"))
        self.assertTrue(watcher_health.mark_false(self.cfg, first))
        self.assertEqual(count(), {"alerts_sent": 2, "interventions": 1, "false_alerts": 1})


if __name__ == "__main__":
    unittest.main()
