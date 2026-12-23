"""OF-035 private preview delivery against a fake Drive, rclone and Notion, in temporary folders. No service, model,
render or Metricool call."""
import argparse
import copy
import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoedit  # noqa: E402
import dot_drive  # noqa: E402
import logbook  # noqa: E402
import metricool_auto  # noqa: E402
import notion_api  # noqa: E402
import preview_delivery as pd  # noqa: E402
import publish  # noqa: E402
import release  # noqa: E402
import sync  # noqa: E402
from test_dot_drive import FOLDER, OWNER, FakeDrive  # noqa: E402

CAL = "c" * 32
CARD = "https://app.notion.com/p/Split-Squats-" + "4" * 32
REF = "src_abc"
BYTES = b"the approved render" * 20
SHA = hashlib.sha256(BYTES).hexdigest()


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
                    "notion": {"calendar_db": CAL}, "metricool": {"brand_id": 1, "timezone": "America/New_York"},
                    "preview_delivery": {"enabled": True, "folder_id": FOLDER, "folder_name": "OF-015 test",
                                         "owner": OWNER}}
        con = sqlite3.connect(data / "studio.db")
        con.execute("create table scripts (source_id text, version int, status text, plan text, page_url text, "
                    "updated_at text, note text)")
        con.execute("create table drafts (source_id text primary key, status text, title text, output text, "
                    "created_at text, meta text)")
        con.execute("create table sources (id text primary key, manifest text)")
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        con.execute("insert into scripts values (?, 1, 'rendered', '{}', ?, '2026-12-20T10:00:07+00:00', null)",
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
        logbook._save(self.cfg, "blocked.json", {REF: {"key": hashlib.sha1(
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
        self.notion.props["Script version"]["rich_text"] = text("v2 · x")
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

    def test_qa_evidence_binds_bytes_and_keeps_the_first_time(self):
        p = self.root / "check.json"
        first = autoedit.qa_evidence(p, {"problems": []}, self.out)
        self.assertEqual((first["sha256"], first["bytes"]), (SHA, len(BYTES)))
        p.write_text(json.dumps(dict(first, qa_passed_at="2026-01-01T00:00:00+00:00")))
        self.assertEqual(autoedit.qa_evidence(p, {"problems": []}, self.out)["qa_passed_at"], "2026-01-01T00:00:00+00:00")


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

    def test_release_copy_is_separate_and_a_retry_reuses_it(self):
        files, calls = {}, []

        def rclone(args):
            calls.append(args)
            done = lambda out="", code=0: subprocess.CompletedProcess(args, code, out, "")  # noqa: E731
            dst = args[-1]
            if args[0] == "copyto":
                files.setdefault(dst, "release-copy-id-000000001")
                return done()
            if dst not in files:
                return done(code=3)
            if args[0] == "md5sum":
                return done(hashlib.md5(BYTES).hexdigest() + "  x")
            if args[0] == "lsjson":
                return done(json.dumps({"ID": files[dst], "Name": self.out.name, "IsDir": False}))
            if len([c for c in calls if c[0] == "link"]) == 1:
                return done(code=1)
            return done(f"https://drive.google.com/open?id={files[dst]}")

        private = f"https://drive.google.com/file/d/{self.private}/view"
        with mock.patch.object(metricool_auto, "rclone", rclone):
            with self.assertRaisesRegex(RuntimeError, "^release copy:"):
                pd.release_copy(self.cfg, REF, self.synced, private)
            link = pd.release_copy(self.cfg, REF, self.synced, private)
        self.assertIn("release-copy-id-000000001", link)
        self.assertEqual(len(files), 1)
        shared = [c[-1] for c in calls if c[0] == "link"]
        self.assertTrue(all("Production automatic release/preview-" in x for x in shared))


if __name__ == "__main__":
    unittest.main()
