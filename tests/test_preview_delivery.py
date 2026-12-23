"""OF-035 private preview delivery against a fake Drive, rclone and Notion, in temporary folders. No service, model,
render or Metricool call."""
import argparse
import copy
import fcntl
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoedit  # noqa: E402
import dot_drive  # noqa: E402
import locker_room  # noqa: E402
import logbook  # noqa: E402
import metricool_auto  # noqa: E402
import notion_api  # noqa: E402
import preview_delivery as pd  # noqa: E402
import publish  # noqa: E402
import release  # noqa: E402
import revise  # noqa: E402
import script  # noqa: E402
import sync  # noqa: E402
from test_dot_drive import FOLDER, OWNER, FakeDrive  # noqa: E402

CAL = "c" * 32
CARD = "https://app.notion.com/p/Split-Squats-" + "4" * 32
REF = "src_abc"
BYTES = b"the approved render" * 20
SHA = hashlib.sha256(BYTES).hexdigest()


REAL_SHARE = publish.share_anyone_with_link
BEFORE = "9fc53df0cf6ad9dd4db5c60e62b63fa4f6db9964"  # the release this sampler change is made against


def old_modules() -> tuple:
    """logbook and preview_delivery as they were before the change, for what a rollback would run."""
    root, made = Path(__file__).resolve().parents[1], {}
    for name in ("logbook", "preview_delivery"):
        source = subprocess.run(["git", "-C", str(root), "show", f"{BEFORE}:engine/{name}.py"], capture_output=True,
                                text=True, check=True).stdout
        module = types.ModuleType(name)
        module.__file__ = str(root / "engine" / f"{name}.py")
        with mock.patch.dict(sys.modules, made):
            exec(compile(source, module.__file__, "exec"), module.__dict__)
        made[name] = module
    return made["logbook"], made["preview_delivery"]


def current_pass(**changes) -> dict:
    locker = {"sampler": locker_room.SAMPLER, "policy": locker_room.VERSION, "sha256": SHA, "expected_s": 3.0,
              "interval": [0.0, 3.0], "picture_s": 3.0, **changes}
    return {"problems": [], "sha256": SHA, "qa_passed_at": "2026-12-23T10:00:00+00:00",
            "locker": {k: v for k, v in locker.items() if v is not None}}


def text(v):
    return [{"plain_text": v}] if v else []


class FakeNotion:
    def __init__(self):
        self.schema = {"Footage or edit": {"type": "url"}, "Production status": {"type": "select"}}
        self.props = {"Footage or edit": {"type": "url", "url": None},
                      "Script version": {"type": "rich_text", "rich_text": text(f"v1 · {REF}")},
                      "Pre-edit review": {"type": "select", "select": {"name": "Approved"}},
                      "Publish decision": {"type": "select", "select": {"name": "Hold"}},
                      "Publish time": {"type": "date", "date": None},
                      "Production status": {"type": "select", "select": {"name": "Blocked"}}}
        self.writes, self.lose = [], []

    def get(self, cfg, path, body=None):
        if path.startswith("databases/"):
            return {"properties": copy.deepcopy(self.schema)}
        return {"parent": {"database_id": CAL}, "archived": False, "properties": copy.deepcopy(self.props)}

    def write(self, cfg, path, body, method="PATCH"):
        self.writes.append((path, body))
        if path.startswith("databases/"):
            for name, spec in body["properties"].items():
                kind = next(iter(spec))
                self.schema[name] = {"type": kind, **spec}
            return {}
        how = self.lose.pop(0) if self.lose else None
        if how == "refused":
            raise notion_api.NotionError("Notion API 503 on pages/x: unavailable")
        for name, v in body["properties"].items():
            kind = next(iter(v))
            val = v[kind]
            if kind == "rich_text":
                val = [{"plain_text": x["text"]["content"]} for x in val]
            if kind == "date" and val:
                val = {"start": val["start"][:16] + ":00.000+00:00"}  # Notion keeps minutes
            self.props[name] = {"type": kind, kind: val}
        if how == "lost":
            e = notion_api.NotionError("Notion API unreachable: timed out")
            e.uncertain = True
            raise e
        return {}

    def page_writes(self):
        return [w for w in self.writes if w[0].startswith("pages/")]

    def value(self, name):
        return notion_api.prop({"properties": self.props}, name)


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        data = self.root / "data"
        data.mkdir()
        (self.root / "drive" / "Ready").mkdir(parents=True)
        self.out = self.root / "split-squats-v1.mp4"
        self.out.write_bytes(BYTES)
        self.cfg = {"name": "t", "data": data, "speaker": "Ose", "drive": {"ready": "Ready"},
                    "env": {"RCLONE_REMOTE": "gdrive", "NOTION_TOKEN": "x", "DRIVE_ROOT": str(self.root / "drive")},
                    "notion": {"calendar_db": CAL}, "metricool": {"brand_id": 1, "timezone": "America/New_York"}, "approval": {"render_signoff": True},
                    "preview_delivery": {"enabled": True, "folder_id": FOLDER, "folder_name": "OF-015 test",
                                         "owner": OWNER}}
        con = sqlite3.connect(data / "studio.db")
        con.execute("create table scripts (source_id text, version int, status text, plan text, page_url text, "
                    "updated_at text, note text, markdown text)")
        con.execute("create table drafts (source_id text primary key, status text, title text, output text, "
                    "created_at text, meta text)")
        con.execute("create table sources (id text primary key, manifest text)")
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        con.execute("insert into scripts values (?, 1, 'rendered', '{}', ?, '2026-12-20T10:00:07+00:00', null, '')",
                    (REF, CARD))
        con.execute("insert into drafts values (?, 'ready', 'Split Squats', ?, 'x', '{}')", (REF, str(self.out)))
        con.commit()
        self.con = con
        self.addCleanup(con.close)
        self.check_p = data / "drafts" / REF / "export-check-v1.json"
        self.check_p.parent.mkdir(parents=True)
        self.check_p.write_text(json.dumps({"problems": [], "sha256": SHA, "qa_passed_at": "2026-12-20T10:00:07+00:00"}))
        self.drive, self.notion = FakeDrive(), FakeNotion()
        self.drive.patch(self)
        for name in ("get", "write"):
            self.patch(notion_api, name, getattr(self.notion, name))
        for module, name in ((publish, "run_claude"), (publish, "share_anyone_with_link"), (publish, "metricool_draft"),
                             (sync, "run_claude"), (autoedit, "render"), (autoedit, "verify_export")):
            self.patch(module, name, mock.Mock(side_effect=AssertionError(f"{name} must not run")))

    def patch(self, module, name, value):
        p = mock.patch.object(module, name, value)
        p.start()
        self.addCleanup(p.stop)

    def later(self):
        """Past any backoff."""
        db = sqlite3.connect(self.cfg["data"] / "preview.db")
        db.execute("update receipts set next_at = 0")
        db.commit()
        db.close()

    def status(self):
        return self.notion.value("Preview status")


class Delivery(Base):
    def test_hold_without_time_is_playable_in_one_pass_and_a_repeat_does_nothing(self):
        logbook._save(self.cfg, "blocked.json", {REF: {"card": CARD, "key": hashlib.sha1(
            f"{REF}\npackage the card has no Publish time".encode()).hexdigest()[:10]}})
        self.assertEqual(pd.pending(self.cfg), 1)
        pd.reconcile(self.cfg)
        n = self.notion
        fid = n.value("Drive file ID")
        self.assertEqual(n.value("Footage or edit"), f"https://drive.google.com/file/d/{fid}/view")
        self.assertEqual((self.status(), n.value("Render version"), n.value("Render SHA-256")),
                         ("Ready for review", 1, SHA))
        self.assertEqual(n.value("Render completed UTC"), "2026-12-20T10:00:07+00:00")
        self.assertIn("passed", n.value("QA result"))
        self.assertEqual((n.value("Publish decision"), n.value("Publish time")), ("Hold", None))
        self.assertEqual(n.value("Production status"), "Rendered")
        self.assertEqual((self.drive.uploads, len(self.drive.videos())), (1, 1))
        before = (len(n.writes), len(self.drive.calls))
        pd.reconcile(self.cfg)
        self.assertEqual((len(n.writes), len(self.drive.calls)), before)

    def test_another_block_is_left_and_an_identical_existing_file_is_used(self):
        self.drive.add("historic-upload-0001", self.out.name, BYTES)
        pd.reconcile(self.cfg)
        self.assertEqual(self.notion.value("Drive file ID"), "historic-upload-0001")
        self.assertEqual(self.notion.value("Production status"), "Blocked")
        self.assertEqual((self.drive.uploads, self.drive.ids), (0, 0))

    def test_failed_upload_retries_the_same_id_with_the_exact_error(self):
        self.drive.fail = ["cut"]
        pd.reconcile(self.cfg)
        self.assertEqual(self.status(), "Delivery failed")
        self.assertIn("drive: drive-unavailable", self.notion.value("Preview error"))
        self.assertIsNone(self.notion.value("Footage or edit"))
        calls = len(self.drive.calls)
        pd.reconcile(self.cfg)  # backoff
        self.assertEqual(len(self.drive.calls), calls)
        self.later()
        pd.reconcile(self.cfg)
        self.assertEqual((self.status(), self.notion.value("Preview error")), ("Ready for review", ""))
        self.assertEqual((self.drive.uploads, self.drive.ids), (1, 1))

    def test_provider_status_is_kept(self):
        with mock.patch.object(dot_drive, "http", lambda *a, **k: (
                403, {}, json.dumps({"error": {"errors": [{"reason": "rateLimitExceeded"}]}}).encode())):
            pd.reconcile(self.cfg)
        self.assertEqual(self.notion.value("Preview error"), "drive: drive-unavailable (HTTP 403 rateLimitExceeded)")

    def test_notion_timeouts_read_back_and_never_upload_again(self):
        self.notion.lose = ["lost"]
        pd.reconcile(self.cfg)
        self.assertEqual(self.status(), "Ready for review")
        self.notion.props["Footage or edit"]["url"] = "Render v1 · mixed text"
        self.notion.lose = ["refused", "refused"]
        pd.reconcile(self.cfg)  # stale: the write is refused
        self.later()
        self.notion.lose = []
        pd.reconcile(self.cfg)
        self.assertTrue(self.notion.value("Footage or edit").startswith("https://drive.google.com/file/d/"))
        self.assertEqual((self.drive.uploads, self.status()), (1, "Ready for review"))

    def test_nothing_unproven_or_shared_is_called_ready(self):
        for check in ({"problems": []}, {"problems": ["frozen"], "sha256": SHA}, {"problems": [], "sha256": "0" * 64}):
            self.check_p.write_text(json.dumps(check))
            self.later() if (self.cfg["data"] / "preview.db").exists() else None
            pd.reconcile(self.cfg)
            self.assertEqual(self.status(), "Delivery failed")
        self.assertEqual(self.drive.uploads, 0)

    def test_public_original_or_other_bytes_fail_closed(self):
        self.drive.add("historic-upload-0001", self.out.name, BYTES)
        self.drive.perms["historic-upload-0001"].append({"id": "a", "type": "anyone", "role": "reader"})
        pd.reconcile(self.cfg)
        self.assertEqual(self.notion.value("Preview error"), "drive: sharing")
        self.drive.perms["historic-upload-0001"].pop()
        self.drive.add("historic-upload-0001", self.out.name, b"other bytes")
        self.later()
        pd.reconcile(self.cfg)
        self.assertEqual(self.notion.value("Preview error"), "drive: remote-changed")
        self.assertEqual(self.drive.uploads, 0)

    def test_other_version_bank_and_off_write_nothing(self):
        self.notion.props["Script version"]["rich_text"] = text("v2 · x")
        pd.reconcile(self.cfg)
        self.notion.props["Script version"]["rich_text"] = text("v1 · x")
        self.notion.props["Publish decision"]["select"] = {"name": "Bank"}
        pd.reconcile(self.cfg)
        self.cfg["preview_delivery"]["enabled"] = False
        self.assertEqual(pd.pending(self.cfg), 0)
        pd.reconcile(self.cfg)
        self.assertEqual((self.notion.writes, self.drive.calls), ([], []))

    def test_a_later_version_supersedes_only_its_old_preview(self):
        pd.reconcile(self.cfg)
        self.con.execute("update scripts set version = 2, status = 'pending'")
        self.con.commit()
        self.notion.props["Script version"]["rich_text"] = text("v2 · src_other")
        pd.reconcile(self.cfg)
        self.assertEqual(self.status(), "Ready for review")  # another source's later version isn't ours to mark
        self.notion.props["Script version"]["rich_text"] = text(f"v2 · {REF}")
        self.notion.props["Publish decision"]["select"] = {"name": "Schedule"}
        pd.reconcile(self.cfg)
        self.assertEqual((self.status(), self.notion.value("Publish decision")), ("Superseded", "Schedule"))
        writes = len(self.notion.writes)
        pd.reconcile(self.cfg)
        self.assertEqual(len(self.notion.writes), writes)

    def test_a_queued_status_row_is_flushed_first_or_waited_for(self):
        box = self.cfg["data"] / "outbox.jsonl"
        box.write_text(json.dumps({"card": CARD, "prod_status": "Rendered"}) + "\n")
        pd.reconcile(self.cfg)
        self.assertEqual(self.notion.page_writes(), [])
        self.cfg["notion"]["log"] = "collection://x"
        with mock.patch.object(sync, "flush_by_api", lambda cfg, p: p.write_text("")):
            self.later()
            pd.reconcile(self.cfg)
        self.assertEqual(self.status(), "Ready for review")

    def test_a_voiceover_take_needs_no_metricool_queue(self):
        self.con.execute("delete from scripts")
        self.con.commit()
        take = {"status": "rendered", "version": 1, "output": str(self.out), "rendered": "2026-12-20T10:00:07+00:00",
                "plan": {"hash": "abc", "card": {"url": CARD}}}
        (self.cfg["data"] / "voiceover.json").write_text(json.dumps({"takes": {REF: take}}))
        with mock.patch.object(notion_api, "sections", lambda *a: [{"heading": "Voiceover plan abc"}]):
            pd.reconcile(self.cfg)
        self.assertEqual(self.status(), "Ready for review")

    def receipt(self, columns):
        db = sqlite3.connect(self.cfg["data"] / "preview.db")
        try:
            return db.execute(f"select {columns} from receipts").fetchone()
        finally:
            db.close()

    def test_an_unreadable_release_ledger_delivers_no_voiceover(self):
        self.con.execute("delete from scripts")
        self.con.execute("drop table publish")
        self.con.execute("create table publish (source_id text)")
        self.con.commit()
        take = {"status": "rendered", "version": 1, "output": str(self.out), "rendered": "2026-12-20T10:00:07+00:00",
                "plan": {"hash": "abc", "card": {"url": CARD}}}
        (self.cfg["data"] / "voiceover.json").write_text(json.dumps({"takes": {REF: take}}))
        with mock.patch.object(notion_api, "sections", lambda *a: [{"heading": "Voiceover plan abc"}]):
            pd.reconcile(self.cfg)
        self.assertEqual((self.drive.uploads, self.status()), (0, "Delivery failed"))
        self.assertIn("whether this render was released can't be told: studio.db", self.receipt("error")[0])

    def test_a_queued_conflict_is_named_kept_and_only_the_card_write_is_retried(self):
        box = self.cfg["data"] / "outbox.jsonl"
        queued = json.dumps({"update": CARD, "props": {"Footage or edit": "old take and https://x.test/v0"}}) + "\n"
        box.write_text(queued)
        pd.reconcile(self.cfg)
        error, tries, waiting, next_at = self.receipt("error, tries, await_notion, next_at")
        self.assertIn("waiting: unsent queued updates", error)
        self.assertIn("old take and https://x.test/v0", error)
        self.assertEqual((tries, waiting, box.read_text(), self.notion.page_writes()), (1, 1, queued, []))
        self.assertTrue(next_at > 0)
        self.assertIn(f"preview:{REF}", " ".join(logbook._state(self.cfg, "trouble.json")))
        calls = len(self.drive.calls)
        box.write_text("")
        self.later()
        pd.reconcile(self.cfg)
        self.assertEqual((self.status(), len(self.drive.calls)), ("Ready for review", calls))

    def test_qa_evidence_binds_bytes_and_keeps_the_first_time(self):
        p = self.root / "check.json"
        first = autoedit.qa_evidence(p, {"problems": []}, self.out, SHA)
        self.assertEqual((first["sha256"], first["bytes"]), (SHA, len(BYTES)))
        p.write_text(json.dumps(dict(first, qa_passed_at="2026-01-01T00:00:00+00:00")))
        self.assertEqual(autoedit.qa_evidence(p, {"problems": []}, self.out, SHA)["qa_passed_at"], "2026-01-01T00:00:00+00:00")
        for check, tested in (({"problems": []}, "0" * 64), ({"problems": [], "sha256": "0" * 64}, SHA)):
            with self.assertRaisesRegex(RuntimeError, "QA failed"):
                autoedit.qa_evidence(p, check, self.out, tested)


class Release(Base):
    def setUp(self):
        super().setUp()
        self.synced = self.root / "drive" / "Ready" / self.out.name
        self.synced.write_bytes(BYTES)
        (self.root / "manifest.json").write_text("{}")
        self.con.execute("insert into sources values (?, ?)", (REF, str(self.root / "manifest.json")))
        self.con.commit()
        pd.reconcile(self.cfg)
        self.private = self.notion.value("Drive file ID")

    def publish(self):
        a = argparse.Namespace(only=None, ready_dir=self.synced.parent, wait=0)
        with mock.patch.object(publish, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view"), \
                mock.patch.object(pd, "release_copy") as made:
            publish.run(self.cfg, a)
        made.assert_not_called()

    def test_hold_is_recorded_once_and_nothing_is_shared_or_sent(self):
        self.assertEqual(publish.pending(self.con, self.cfg), 1)
        self.publish()
        status, meta = self.con.execute("select status, meta from publish").fetchone()
        self.assertEqual(status, "preview_hold")
        self.assertIn("Schedule", json.loads(meta)["preview_hold"])
        self.assertEqual(publish.pending(self.con, self.cfg), 0)

    def test_gate_needs_schedule_time_and_exact_sign_off(self):
        self.notion.props["Publish decision"]["select"] = {"name": "Schedule"}
        self.notion.props["Publish time"]["date"] = {"start": "2099-01-02T18:00:00.000-05:00"}
        with mock.patch.object(release, "signoff_problem", lambda *a: "no sign-off line"):
            self.assertEqual(pd.release_gate(self.cfg, REF, CARD, self.out)[0], "no sign-off line")
        with mock.patch.object(release, "signoff_problem", lambda *a: None):
            why, scheduled, link = pd.release_gate(self.cfg, REF, CARD, self.out)
        self.assertEqual((why, scheduled), (None, True))
        self.assertIn(self.private, link)

    def fake_rclone(self, files, calls, fail_link=1, names=1):
        def rclone(args):
            calls.append(args)
            done = lambda out="", code=0: subprocess.CompletedProcess(args, code, out, "")  # noqa: E731
            dst = args[-1]
            if args[0] == "copyto":
                files[dst] = "release-copy-id-000000001"
                return done()
            if args[0] == "lsjson":
                found = [{"ID": v, "Name": self.out.name} for k, v in files.items() if k.startswith(dst + "/")]
                return done(json.dumps(found * names)) if found else done(code=3)
            if args[0] == "md5sum":
                return done(hashlib.md5(BYTES).hexdigest() + "  x")
            if sum(c[0] == "link" for c in calls) <= fail_link:
                return done(code=1)
            return done(f"https://drive.google.com/open?id={files[dst]}")
        return rclone

    def test_release_copy_is_made_once_and_only_the_failed_share_is_finished(self):
        files, calls, seen = {}, [], []
        private = f"https://drive.google.com/file/d/{self.private}/view"
        db = sqlite3.connect(self.cfg["data"] / "preview.db")
        self.addCleanup(db.close)

        def gate():
            seen.append(db.execute("select file_id from release_copies").fetchone()[0])
        with mock.patch.object(metricool_auto, "rclone", self.fake_rclone(files, calls)):
            with self.assertRaisesRegex(RuntimeError, "^release copy:"):
                pd.release_copy(self.cfg, REF, self.synced, private, gate)
            self.assertEqual(seen, [None, "release-copy-id-000000001"])  # the ID is saved before it is shared
            link = pd.release_copy(self.cfg, REF, self.synced, private)
            pd.release_copy(self.cfg, REF, self.synced, private)
        self.assertIn("release-copy-id-000000001", link)
        self.assertEqual([sum(c[0] == k for c in calls) for k in ("copyto", "link")], [1, 2])
        self.assertTrue(all("Production automatic release/preview-" in c[-1] for c in calls if c[0] == "link"))

    def test_release_copy_refuses_duplicates_a_concurrent_run_and_a_closed_gate(self):
        private = f"https://drive.google.com/file/d/{self.private}/view"
        files, calls = {}, []

        def closed():
            raise pd.ReleaseHeld("no")
        with mock.patch.object(metricool_auto, "rclone", self.fake_rclone(files, calls, 0, 2)):
            with self.assertRaises(pd.ReleaseHeld):
                pd.release_copy(self.cfg, REF, self.synced, private, closed)
            self.assertEqual(files, {})
            with self.assertRaisesRegex(RuntimeError, "exactly one"):
                pd.release_copy(self.cfg, REF, self.synced, private)
            with open(self.cfg["data"] / ".preview-release.lock", "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                with self.assertRaisesRegex(RuntimeError, "another run"):
                    pd.release_copy(self.cfg, REF, self.synced, private)
        self.assertNotIn("link", [c[0] for c in calls])

    def decide(self, decision, when=None):
        self.notion.props["Publish decision"]["select"] = {"name": decision}
        self.notion.props["Publish time"]["date"] = {"start": when} if when else None
        sync.apply_decision(self.cfg, self.con, {"url": CARD, "Publish decision": decision,
                                                 "date:Publish time:start": when, "Name": "Split Squats"}, {})
        return self.con.execute("select status from publish").fetchone()[0]

    def test_hold_then_schedule_stays_due_and_is_never_marked_a_draft(self):
        self.publish()
        self.assertEqual(self.decide("Hold"), "preview_hold")
        self.assertEqual(publish.pending(self.con, self.cfg), 0)
        self.assertEqual(self.decide("Schedule", "2099-01-02T18:00:00.000-05:00"), "preview_hold")
        self.assertEqual(publish.pending(self.con, self.cfg), 1)
        self.con.execute("delete from publish")  # the decision was read before any publish pass
        self.assertEqual(self.decide("Hold"), "pending")
        self.assertEqual(self.decide("Schedule", "2099-01-02T18:00:00.000-05:00"), "pending")
        self.assertEqual(publish.pending(self.con, self.cfg), 1)

    def eligible(self):
        self.notion.props["Publish decision"]["select"] = {"name": "Schedule"}
        self.notion.props["Publish time"]["date"] = {"start": "2099-01-02T18:00:00.000-05:00"}
        self.patch(release, "signoff_problem", lambda *a: None)
        self.patch(release, "drive_check", lambda *a: None)
        self.copy = {"tiktok": {"title": "Split squats", "text": "Legs."}}
        self.made = mock.Mock(return_value="https://drive.google.com/file/d/release-copy-id-000000001/view")
        self.patch(pd, "release_copy", self.made)

    def swap(self):
        sent = mock.Mock(return_value={"status": "not_found"})
        with mock.patch.object(revise, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view"), \
                mock.patch.object(revise, "swap_media", sent), \
                mock.patch.object(revise, "share_anyone_with_link", publish.share_anyone_with_link):
            meta = {"per_network": True, "metricool": {"tiktok": {"uuid": "u"}}}
            self.con.execute("insert or replace into publish values (?, 'draft', 'x', ?)", (REF, json.dumps(meta)))
            self.con.commit()
            revise.swap_into_metricool(self.cfg, self.con, REF, {"output": str(self.out)}, self.synced.parent)
        return sent

    def test_a_swap_makes_the_copy_only_after_copy_and_drive_checks(self):
        self.eligible()
        self.swap().assert_not_called()  # no approved copy anywhere
        self.made.assert_not_called()
        self.con.execute("update scripts set plan = ?", (json.dumps({"copy": self.copy}),))
        self.con.commit()
        with mock.patch.object(release, "drive_check", lambda *a: "different bytes"):
            self.swap().assert_not_called()
        self.made.assert_not_called()
        sent = self.swap()
        self.made.assert_called_once()
        self.assertIn("release-copy-id", sent.call_args.args[2])

    def test_a_decision_changed_after_the_copy_stops_the_swap(self):
        self.eligible()
        self.con.execute("update scripts set plan = ?", (json.dumps({"copy": self.copy}),))
        self.con.commit()

        def made(*a):
            self.notion.props["Publish decision"]["select"] = {"name": "Hold"}
            return "https://drive.google.com/file/d/release-copy-id-000000001/view"
        self.made.side_effect = made
        self.swap().assert_not_called()

    def test_a_qualified_post_is_sent_with_the_separate_copy(self):
        self.eligible()
        plan = self.cfg["data"] / "drafts" / REF / "plan.json"
        plan.write_text(json.dumps({"approved": True, "copy": self.copy}))
        self.cfg["metricool"]["networks"] = ["tiktok"]
        sent = mock.Mock(return_value={"plannerUrl": "p"})
        a = argparse.Namespace(only=None, ready_dir=self.synced.parent, wait=0)
        with mock.patch.object(publish, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view"), \
                mock.patch.object(publish, "metricool_draft", sent), \
                mock.patch.object(publish, "drive_copy_problem", lambda *a: None), \
                mock.patch.object(publish, "link_in_notion", lambda *a: "no brief"), \
                mock.patch.object(autoedit, "qa_video", lambda *a, **k: []):
            publish.run(self.cfg, a)
        self.assertIn("release-copy-id", sent.call_args.args[1]["media"][0])
        self.assertEqual(self.con.execute("select status from publish").fetchone()[0], "draft")


    def qualified_run(self, sent):
        a = argparse.Namespace(only=None, ready_dir=self.synced.parent, wait=0)
        with mock.patch.object(publish, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view"), \
                mock.patch.object(publish, "metricool_draft", sent), \
                mock.patch.object(publish, "drive_copy_problem", lambda *a: None), \
                mock.patch.object(publish, "link_in_notion", lambda *a: "no brief"), \
                mock.patch.object(autoedit, "qa_video", lambda *a, **k: []):
            publish.run(self.cfg, a)

    def test_gate_refuses_a_receipt_or_card_that_is_not_the_current_exact_preview(self):
        self.eligible()
        gate = lambda: pd.release_gate(self.cfg, REF, CARD, self.out)  # noqa: E731
        self.assertIsNone(gate()[0])
        saved = copy.deepcopy(self.notion.props)
        for name, value in (("Drive file ID", text("another-file")), ("Render SHA-256", text("0" * 64))):
            self.notion.props[name]["rich_text"] = value
            self.assertIn("exact private preview", gate()[0])
            self.notion.props = copy.deepcopy(saved)
        db = sqlite3.connect(self.cfg["data"] / "preview.db")
        self.addCleanup(db.close)
        for column in ("authority", "output", "card"):
            old = db.execute(f"select {column} from receipts").fetchone()[0]
            db.execute(f"update receipts set {column} = 'other'")
            db.commit()
            self.assertEqual(gate()[::2], ("there is no verified private preview of this exact file yet", None))
            db.execute(f"update receipts set {column} = ?", (old,))
            db.commit()
        self.con.execute("insert into publish values (?, 'published', 'x', '{}')", (REF,))
        self.con.commit()
        self.assertIn("unreleased", gate()[0])

    def test_gate_acts_on_the_decision_and_time_read_last(self):
        for name, late in (("Publish decision", {"type": "select", "select": {"name": "Hold"}}),
                           ("Publish time", {"type": "date", "date": None})):
            self.eligible()

            def signed(*a, name=name, late=late):
                self.notion.props[name] = late
            with mock.patch.object(release, "signoff_problem", signed):
                why, _, link = pd.release_gate(self.cfg, REF, CARD, self.out)
            self.assertTrue(why)
            self.assertIsNone(link)

    def test_card_copy_changed_after_it_was_chosen_is_not_sent(self):
        self.eligible()
        self.cfg["metricool"]["networks"] = ["tiktok"]
        later = {"tiktok": {"title": "Split squats", "text": "New."}}
        self.patch(publish, "card_copy_of", mock.Mock(side_effect=[(self.copy, [])] + [(later, [])] * 9))
        sent = mock.Mock()
        self.qualified_run(sent)
        sent.assert_not_called()
        self.made.assert_called_once()  # held at the boundary before the send
        status, meta = self.con.execute("select status, meta from publish").fetchone()
        self.assertEqual(status, "preview_hold")
        self.assertIn("approved post copy changed", meta)

    def test_a_swap_stops_when_valid_copy_changes_after_it_was_checked(self):
        self.eligible()
        later = {"tiktok": {"title": "Split squats", "text": "New."}}
        self.patch(revise, "card_copy_of", mock.Mock(side_effect=[(self.copy, [])] + [(later, [])] * 9))
        self.swap().assert_not_called()
        self.assertIn("approved post copy changed", self.con.execute("select meta from publish").fetchone()[0])

    def test_align_copy_swap_stops_when_the_card_copy_changes_after_it_was_read(self):
        self.eligible()
        later = {"tiktok": {"title": "Split squats", "text": "New."}}
        self.patch(publish, "card_copy_of", lambda *a: (self.copy, []))  # what align_copy read
        self.patch(revise, "card_copy_of", mock.Mock(side_effect=[(self.copy, [])] + [(later, [])] * 9))
        self.patch(revise, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view")
        sent = mock.Mock()
        self.patch(revise, "swap_media", sent)
        meta = {"per_network": True, "networks": ["tiktok"], "metricool": {"tiktok": {"uuid": "u"}}}
        self.con.execute("insert into publish values (?, 'draft', 'x', ?)", (REF, json.dumps(meta)))
        self.con.commit()
        sync.align_copy(self.cfg, self.con, REF, CARD, meta)
        self.made.assert_called_once()
        sent.assert_not_called()
        self.assertIn("approved post copy changed", self.con.execute("select meta from publish").fetchone()[0])

    def test_a_card_sourced_swap_writes_the_complete_checked_copy(self):
        self.eligible()
        card = {"tiktok": {"title": "Split squats", "text": "Legs."},
                "youtube": {"title": "Split squat form", "description": "How to.", "tags": ["legs"]}}
        self.patch(revise, "card_copy_of", lambda *a: (card, []))
        self.patch(revise, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view")
        self.patch(release, "read_planner", lambda cfg: {})
        sent = mock.Mock(return_value={"status": "updated"})
        self.patch(revise, "swap_media", sent)
        self.con.execute("update scripts set plan = ?", (json.dumps({"copy": {"tiktok": card["tiktok"]}}),))
        for per_network, entries in ((True, {n: {"uuid": n} for n in card}), (False, {"uuid": "shared"})):
            sent.reset_mock()
            self.cfg["metricool"]["networks"] = list(card)
            meta = {"per_network": per_network, "metricool": entries}
            self.con.execute("insert or replace into publish values (?, 'draft', 'x', ?)", (REF, json.dumps(meta)))
            self.con.commit()
            revise.swap_into_metricool(self.cfg, self.con, REF, {"output": str(self.out)}, self.synced.parent)
            written = [c.kwargs["copy"] for c in sent.call_args_list]
            self.assertEqual(len(written), 2 if per_network else 1)
            self.assertEqual(written[-1]["youtube_title"], "Split squat form")
            self.assertEqual(written[-1]["youtube_tags"], ["legs"])
            self.assertEqual(written[-1]["text"], "How to." if per_network else "Legs.")
            self.assertEqual((written[0]["text"], written[0]["tiktok_title"]), ("Legs.", "Split squats"))

    def test_an_existing_blank_draft_goes_from_hold_to_schedule_and_is_sent_once(self):
        self.eligible()
        self.cfg["metricool"]["networks"] = ["tiktok"]
        (self.cfg["data"] / "drafts" / REF / "plan.json").write_text(json.dumps({"approved": True, "copy": self.copy}))
        old = {"decision_applied": "Hold|", "asked": "no copy"}
        for extra in ({"partial": True}, {"error": "timed out"}, {"metricool": {"tiktok": {"uuid": "u"}}},
                      {"swap_pending": {}}):
            self.con.execute("insert or replace into publish values (?, 'draft', 'x', ?)",
                             (REF, json.dumps({**old, **extra})))
            self.con.commit()
            self.assertEqual(publish.pending(self.con, self.cfg), 0, extra)
        self.con.execute("update publish set meta = ?", (json.dumps(old),))
        self.con.commit()
        self.assertEqual(self.decide("Schedule", "2099-01-02T18:00:00.000-05:00"), "draft")
        meta = json.loads(self.con.execute("select meta from publish").fetchone()[0])
        self.assertEqual((meta["asked"], meta["decision_applied"].split("|")[0]), ("no copy", "Schedule"))
        self.assertEqual(publish.pending(self.con, self.cfg), 1)
        sent = mock.Mock(return_value={"plannerUrl": "p"})
        self.qualified_run(sent)
        self.qualified_run(sent)
        sent.assert_called_once()


class Authority(Base):
    def test_another_source_on_the_same_version_writes_nothing(self):
        self.notion.props["Script version"]["rich_text"] = text("v1 · src_other")
        pd.reconcile(self.cfg)
        self.assertEqual((self.notion.writes, self.drive.calls), ([], []))

    def test_a_live_highlight_needs_its_exact_line_not_the_property(self):
        import common
        self.patch(common, "one_pass", lambda *a: True)
        self.patch(script, "approval_problem", lambda *a: "no line")
        pd.reconcile(self.cfg)
        self.assertEqual(self.drive.calls, [])
        self.notion.props["Pre-edit review"]["select"] = {"name": "Pending"}
        with mock.patch.object(script, "approval_problem", lambda *a: None):
            pd.reconcile(self.cfg)
        self.assertEqual(self.status(), "Ready for review")

    def test_drift_between_the_two_upload_requests_stops_the_second(self):
        def card():
            self.notion.props["Script version"]["rich_text"] = text("v1 · src_other")

        def source():
            self.con.execute("update scripts set version = 2")
            self.con.commit()

        def file():
            self.out.write_bytes(b"changed")
        for drift in (card, source, file):
            with self.subTest(drift.__name__):
                real = self.drive.http

                def http(method, url, *a, **k):
                    got = real(method, url, *a, **k)
                    if method == "POST":
                        drift()
                    return got
                with mock.patch.object(dot_drive, "http", http):
                    pd.reconcile(self.cfg)
                self.assertEqual((self.drive.uploads, self.notion.value("Footage or edit")), (0, None))
                self.notion.props["Script version"]["rich_text"] = text(f"v1 · {REF}")
                self.con.execute("update scripts set version = 1")
                self.con.commit()
                self.out.write_bytes(BYTES)
                (self.cfg["data"] / "preview.db").unlink()

    def test_a_concurrent_pass_uploads_nothing_more(self):
        self.drive.after_upload = lambda fid: pd.reconcile(self.cfg)
        pd.reconcile(self.cfg)
        self.assertEqual((self.drive.uploads, self.drive.ids, self.status()), (1, 1, "Ready for review"))

    def test_a_failed_card_write_is_retried_without_drive(self):
        self.notion.lose = ["refused", "refused"]
        pd.reconcile(self.cfg)
        self.assertEqual(self.drive.uploads, 1)
        calls = len(self.drive.calls)
        self.later()
        pd.reconcile(self.cfg)
        self.assertEqual((self.status(), len(self.drive.calls)), ("Ready for review", calls))
        self.notion.props["Footage or edit"]["url"] = "stale"
        pd.reconcile(self.cfg)  # a delivered preview that went stale is verified again
        self.assertGreater(len(self.drive.calls), calls)
        self.assertEqual(self.drive.uploads, 1)

    def test_a_later_reason_keeps_the_card_blocked(self):
        self.cfg["notion"]["blocked"] = {"reason_property": "Why"}
        self.notion.schema["Why"] = {"type": "rich_text"}
        said = ("No release package yet: x. The render is finished. Before it can be signed off:\n- the card has no "
                "Publish time To unblock: put all of it on the card; production reads it again every 10 minutes.")
        logbook._save(self.cfg, "blocked.json", {REF: {"card": CARD, "entry": "No release package yet: x",
                      "key": hashlib.sha1(f"{REF}\npackage the card has no Publish time".encode()).hexdigest()[:10]}})
        self.notion.props["Why"] = {"type": "rich_text", "rich_text": text("A later safety hold")}
        pd.reconcile(self.cfg)
        self.assertEqual(self.notion.value("Production status"), "Blocked")
        self.notion.props["Why"] = {"type": "rich_text", "rich_text": text(said)}
        pd.reconcile(self.cfg)
        self.assertEqual((self.notion.value("Production status"), self.notion.value("Why")), ("Rendered", ""))

    def test_an_unreadable_ledger_or_record_is_kept_as_trouble(self):
        (self.cfg["data"] / "voiceover.json").write_text("{broken")
        self.assertEqual(pd.pending(self.cfg), 2)
        with mock.patch.object(pd, "_receipt", mock.Mock(side_effect=OSError("unreadable"))):
            pd.reconcile(self.cfg)
        keys = " ".join(logbook._state(self.cfg, "trouble.json"))
        self.assertIn("preview:inventory:voiceover.json", keys)
        self.assertIn(f"preview:{REF}", keys)

    def test_each_live_render_is_delivered_right_after_its_commit(self):
        seen = []
        rows = [(k, 1, CARD, "{}", "", "", "pending") for k in ("src_a#c1", "src_b#c1")]
        self.patch(notion_api, "query", lambda *a: [])
        self.patch(script, "live_post", lambda cfg, con, r, *a: seen.append("post " + r[0]) or "rendered")
        self.patch(pd, "reconcile", lambda cfg, only=None: seen.append("deliver " + only))
        script.check_live(self.cfg, self.con, rows, None, True)
        self.assertEqual(seen, ["post src_a#c1", "post src_b#c1"])
        seen.clear()
        script.check_live(self.cfg, self.con, rows, None, False)
        self.assertEqual(seen, ["post src_a#c1", "deliver src_a#c1", "post src_b#c1", "deliver src_b#c1"])


FAKE_PYTHON = """#!/bin/bash
case "$*" in
  *"common.py shell"*) cat <<X
P_NAME=t; P_DISPLAY=t; P_INBOX=$T/in; P_DATA=$T/data; DRIVE_ROOT=$T/drive; DRIVE_IN=''; DRIVE_OUT=$T/drive/Ready
DRIVE_LIVES=''; PHOTOS_ALBUM=''; NOTIFY_CMD=''; P_CREATOR=c; P_REVIEWER=r; P_PREVIEW=1
X
  ;;
  *"preview_delivery.py t pending"*) echo 1 ;;
  *"preview_delivery.py t run"*) echo preview >> "$T/order" ;;
  *"publish.py t "*"--pending"*) echo 1 ;;
  *"publish.py t "*) echo publish >> "$T/order" ;;
  *"script.py t due"*) echo 1 ;;
  *"script.py t check"*) echo check >> "$T/order"; echo RENDERED=1 ;;
esac
exit 0
"""


class WatcherOrder(unittest.TestCase):
    def test_an_idle_pass_delivers_before_each_publish(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for d in ("engine", ".venv/bin", "workspace/.deploy-guard", "data", "drive/Ready"):
                (root / d).mkdir(parents=True)
            (root / "workspace/.deploy-guard/lock").touch()
            (root / "data/studio.db").touch()
            (root / "engine/watch.sh").write_text(
                (Path(__file__).resolve().parents[1] / "engine/watch.sh").read_text())
            for name, body in (("python3", FAKE_PYTHON), ("osascript", "#!/bin/bash\n"), ("sqlite3", "#!/bin/bash\n")):
                (root / ".venv/bin" / name).write_text(body)
                (root / ".venv/bin" / name).chmod(0o755)
            # its heartbeat loop outlives the run for one sleep: nothing is piped, so the test doesn't wait for it
            with open(root / "err", "w") as err:
                r = subprocess.run(["/bin/bash", str(root / "engine/watch.sh"), "t"], env={"T": t, "HOME": t},
                                   stdout=subprocess.DEVNULL, stderr=err, timeout=60)
            self.assertEqual(r.returncode, 0, (root / "err").read_text())
            order = (root / "order").read_text().split()
        self.assertEqual(order, ["preview", "publish", "check", "preview", "publish"])


class LockerEvidence(Base):
    def rule_on(self):
        self.con.execute("update drafts set meta = ?", (json.dumps({"version": 1, "expected_s": 3.0}),))
        self.con.commit()
        self.cfg["broll"] = {"locker_room_exclusion": True}
        self.new_p = self.check_p.parent / logbook.check_name(self.cfg, "", 1)

    def current(self, **changes):
        self.new_p.write_text(json.dumps(current_pass(**changes)))


class InFlightAcrossTheChange(LockerEvidence):
    def test_delivery_needs_a_whole_export_pass_of_the_approved_length(self):
        self.rule_on()
        pd.reconcile(self.cfg)
        self.assertEqual((self.drive.uploads, self.status()), (0, "Delivery failed"))
        for changes in ({"interval": None}, {"expected_s": None}, {"expected_s": 2.0, "interval": [0.0, 2.0]}):
            self.current(**changes)
            self.later()
            pd.reconcile(self.cfg)
            self.assertEqual(self.drive.uploads, 0, changes)
        self.current()
        self.later()
        pd.reconcile(self.cfg)
        self.assertEqual((self.drive.uploads, self.status()), (1, "Ready for review"))

    def test_rolled_back_code_delivers_nothing_on_a_new_pass(self):
        self.rule_on()
        self.current()
        self.check_p.unlink()
        _, before = old_modules()
        before.reconcile(self.cfg)
        self.assertEqual((self.drive.uploads, self.status()), (0, "Delivery failed"))

    def test_a_delivered_preview_is_left_alone_by_the_upgrade(self):
        pd.reconcile(self.cfg)
        before = (len(self.notion.writes), self.drive.uploads)
        self.cfg["broll"] = {"locker_room_exclusion": True}
        pd.reconcile(self.cfg)
        self.assertEqual((len(self.notion.writes), self.drive.uploads), before)


class ReleaseBoundaries(LockerEvidence):
    eligible = Release.eligible

    def setUp(self):
        super().setUp()
        self.synced = self.root / "drive" / "Ready" / self.out.name
        self.synced.write_bytes(BYTES)
        (self.root / "manifest.json").write_text("{}")
        self.con.execute("insert into sources values (?, ?)", (REF, str(self.root / "manifest.json")))
        self.con.commit()
        pd.reconcile(self.cfg)  # delivered before the change, on the earlier check
        self.private = self.notion.value("Drive file ID")
        self.rule_on()

    def test_the_release_gate_refuses_the_other_versions_evidence(self):
        self.eligible()
        gate = lambda module: module.release_gate(self.cfg, REF, CARD, self.out)[0]  # noqa: E731
        self.assertIn("playback check", gate(pd))  # new code, earlier pass
        self.current()
        self.assertIsNone(gate(pd))
        _, before = old_modules()
        self.assertIsNone(gate(before))  # earlier code still reads the check it wrote itself
        self.check_p.unlink()
        self.assertIn("playback check", gate(before))  # but never a new one

    def test_a_direct_send_asks_again_before_sharing_and_before_sending(self):
        self.eligible()
        self.cfg["preview_delivery"]["enabled"] = False
        self.cfg["metricool"]["networks"] = ["tiktok"]
        (self.cfg["data"] / "drafts" / REF / "plan.json").write_text(json.dumps({"approved": True, "copy": self.copy}))
        sent, share = mock.Mock(return_value={"plannerUrl": "p"}), mock.Mock()
        self.patch(publish, "metricool_draft", sent)
        self.patch(publish, "share_anyone_with_link", share)
        self.patch(publish, "drive_copy_problem", lambda *a: None)
        self.patch(publish, "link_in_notion", lambda *a: "no brief")
        self.patch(publish, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view")
        self.patch(autoedit, "qa_video", lambda *a, **k: [])
        args = argparse.Namespace(only=None, ready_dir=self.synced.parent, wait=0)

        def run() -> str:
            self.con.execute("delete from publish")
            self.con.commit()
            publish.run(self.cfg, args)
            return self.con.execute("select status from publish").fetchone()[0]
        self.assertEqual((run(), share.call_count, sent.call_count), ("preview_hold", 0, 0))
        self.current()
        share.side_effect = lambda *a: self.new_p.unlink()  # gone between sharing and sending
        self.assertEqual((run(), share.call_count, sent.call_count), ("preview_hold", 1, 0))
        self.current()
        share.side_effect = None
        self.assertEqual((run(), sent.call_count), ("draft", 1))

    def fake_rclone(self, link=0, md5=None):
        """rclone: Drive holds what the Ready folder holds (or `md5`); the link call answers `link`."""
        def run(cmd, **kw):
            if cmd[1] == "md5sum":
                said = md5 or hashlib.md5(self.synced.read_bytes()).hexdigest()
                return subprocess.CompletedProcess(cmd, 0, f"{said}  {self.synced.name}", "")
            return subprocess.CompletedProcess(cmd, link, "", "object not found" if link else "")
        return mock.Mock(side_effect=run)

    def links(self, ran) -> int:
        return sum(c.args[0][1] == "link" for c in ran.call_args_list)

    def test_a_ready_copy_that_differs_from_the_render_is_never_linked(self):
        self.current()
        other = b"not the render" * 20
        sha = hashlib.sha256(other).hexdigest()
        self.synced.write_bytes(other)  # valid evidence for the Ready copy, a different local render
        self.new_p.write_text(json.dumps(dict(current_pass(sha256=sha), sha256=sha)))
        ran = self.fake_rclone()
        with mock.patch.object(publish.subprocess, "run", ran):
            with self.assertRaisesRegex(RuntimeError, "local render"):
                REAL_SHARE(self.cfg, self.synced)
        ran.assert_not_called()

    def test_a_file_that_changes_while_it_is_read_is_never_linked(self):
        self.current()
        real, ran = logbook.fingerprint, self.fake_rclone()

        def changes(path):
            got = real(path)
            if path == self.out:
                self.synced.write_bytes(BYTES + b"!")
            return got
        with mock.patch.object(logbook, "fingerprint", changes), mock.patch.object(publish.subprocess, "run", ran):
            with self.assertRaisesRegex(RuntimeError, "unchanged"):
                REAL_SHARE(self.cfg, self.synced)
        ran.assert_not_called()

    def test_drive_bytes_that_are_not_the_renders_are_never_linked(self):
        self.current()
        ran = self.fake_rclone(md5="0" * 32)
        with mock.patch.object(publish.subprocess, "run", ran):
            with self.assertRaisesRegex(RuntimeError, "isn't shared"):
                REAL_SHARE(self.cfg, self.synced, wait_s=-1)
        self.assertEqual(self.links(ran), 0)

    def test_sharing_by_link_needs_a_current_pass(self):
        ran = self.fake_rclone()
        with mock.patch.object(publish.subprocess, "run", ran):
            with self.assertRaisesRegex(RuntimeError, "not shared"):
                REAL_SHARE(self.cfg, self.synced)
            ran.assert_not_called()
            self.current()
            REAL_SHARE(self.cfg, self.synced)
        self.assertEqual(self.links(ran), 1)

    def test_every_link_attempt_asks_again(self):
        other = b"a replacement render" * 20
        sha = hashlib.sha256(other).hexdigest()

        def replaced():  # with a pass of its own
            self.out.write_bytes(other)
            self.synced.write_bytes(other)
            self.new_p.write_text(json.dumps(dict(current_pass(sha256=sha), sha256=sha)))

        for change, words in ((lambda: self.new_p.unlink(), "playback check"), (replaced, "changed while it waited")):
            self.out.write_bytes(BYTES)
            self.synced.write_bytes(BYTES)
            self.current()
            ran = self.fake_rclone(link=1)
            with mock.patch.object(publish.subprocess, "run", ran), \
                    mock.patch.object(publish.time, "sleep", lambda s: change()):
                with self.assertRaisesRegex(RuntimeError, words):
                    REAL_SHARE(self.cfg, self.synced)
            self.assertEqual(self.links(ran), 1)

    def test_an_unchanged_package_file_needs_a_current_pass(self):
        self.cfg["preview_delivery"]["enabled"] = False
        self.con.execute("update scripts set plan = ?", (json.dumps({"networks": ["tiktok"]}),))
        meta = {"package": {"version": 1, "file": self.out.name, "link": "L", "drive_id": "d", "sha256": SHA,
                            "md5": "m"}}
        self.con.execute("insert or replace into publish values (?, 'package', 'x', ?)", (REF, json.dumps(meta)))
        self.con.commit()
        card = {"archived": False, "decision": "Hold", "script_version": 1, "review": "Approved",
                "publish_time": "2099-01-02T18:00:00.000-05:00"}

        class Built(Exception):
            pass
        blocked = mock.Mock(return_value=False)
        self.patch(notion_api, "card", lambda *a: card)
        self.patch(publish, "package_copy", lambda *a: ({"tiktok": {"title": "t", "text": "t"}}, []))
        self.patch(release, "slot_problem", lambda *a: None)
        self.patch(release, "make_package", mock.Mock(side_effect=Built))
        self.patch(script, "approval_problem", lambda *a: None)
        self.patch(script, "plan_code", lambda *a: "c")
        self.patch(publish, "blocked", blocked)

        def package():
            return publish.package_post(self.cfg, self.con, REF, "t", self.out, self.synced, "L",
                                        "2026-12-23T10:00:00+00:00")
        self.assertFalse(package())
        self.assertIn("no passed playback check", blocked.call_args.args[3])
        self.current()
        with self.assertRaises(Built):
            package()

        # the same name and version, other bytes, with their own pass: never packaged under the earlier SHA-256
        other = b"a replacement render" * 20
        sha = hashlib.sha256(other).hexdigest()
        self.out.write_bytes(other)
        self.synced.write_bytes(other)
        self.new_p.write_text(json.dumps(dict(current_pass(sha256=sha), sha256=sha)))
        with self.assertRaises(Built):
            package()
        self.assertEqual(release.make_package.call_args.args[2]["sha256"], sha)

        # changed again while the package was being made: nothing is posted
        put = mock.Mock()
        self.patch(notion_api, "put_blocks", put)
        made = []

        def build(*a):
            made.append(1)
            if len(made) == 2:
                self.out.write_bytes(BYTES)
                self.synced.write_bytes(BYTES)
            return {"digest": "d" * 64}
        self.patch(release, "make_package", build)
        self.patch(release, "package_blocks", lambda *a: [])
        self.assertFalse(package())
        put.assert_not_called()

    def test_a_file_replaced_during_a_direct_send_is_not_sent(self):
        self.eligible()
        self.cfg["preview_delivery"]["enabled"] = False
        self.cfg["metricool"]["networks"] = ["tiktok"]
        (self.cfg["data"] / "drafts" / REF / "plan.json").write_text(json.dumps({"approved": True, "copy": self.copy}))
        other = b"a replacement render" * 20
        sha = hashlib.sha256(other).hexdigest()

        def replace(*a):  # with a pass of its own, so only the earlier bytes can tell
            self.synced.write_bytes(other)
            self.new_p.write_text(json.dumps(dict(current_pass(sha256=sha), sha256=sha)))
        sent = mock.Mock(return_value={"plannerUrl": "p"})
        self.patch(publish, "metricool_draft", sent)
        self.patch(publish, "share_anyone_with_link", replace)
        self.patch(publish, "drive_copy_problem", lambda *a: None)
        self.patch(publish, "link_in_notion", lambda *a: "no brief")
        self.patch(publish, "drive_link", lambda *a: f"https://drive.google.com/file/d/{self.private}/view")
        self.patch(autoedit, "qa_video", lambda *a, **k: [])
        self.current()
        publish.run(self.cfg, argparse.Namespace(only=None, ready_dir=self.synced.parent, wait=0))
        self.assertEqual((self.con.execute("select status from publish").fetchone()[0], sent.call_count),
                         ("preview_hold", 0))


if __name__ == "__main__":
    unittest.main()
