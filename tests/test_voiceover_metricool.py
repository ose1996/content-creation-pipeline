"""Voiceover renders go to Metricool: queued as ready drafts for publish.py, swapped in when a newer version renders."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import logbook  # noqa: E402
import voiceover as vo  # noqa: E402


def setup(version: int = 2, still: bool = False):
    root = Path(tempfile.mkdtemp())
    data, ready, out = root / "data", root / "ready", root / "out"
    for d in (data, ready, out):
        d.mkdir()
    tdir = root / "voiceover" / "vo_abc"
    tdir.mkdir(parents=True)
    (tdir / "transcript.json").write_text(json.dumps({"text": "If I'm keeping back day short."}))
    (tdir / f"export-check-v{version}.json").write_text(json.dumps({"problems": [], "captions_match": 0.98}))
    f = out / f"2026-12-11_two-back-lifts-vo-v{version}_abc.mp4"
    f.write_bytes(b"video")
    (ready / f.name).write_bytes(b"video")
    first = {"from": 0.0, "to": 2.5, **({"still_of": "IMG_1.MOV"} if still else {})}
    take = {"original": "rec.m4a", "status": "rendered", "version": version, "output": str(f),
            "local": str(tdir / "original.mp4"), "transcript": str(tdir / "transcript.json"),
            "plan": {"title": "Two Back Lifts, Two Jobs", "card": {"url": "https://app.notion.com/p/Two-Back?pvs=4"},
                     "voice": {"seconds": 41.19}, "timeline": [first]}}
    cfg = {"name": "t", "data": data, "metricool": {"brand_id": "1", "networks": ["tiktok"]}}
    return cfg, {"takes": {"vo_abc": take}}, ready


def rows(cfg):
    con = sqlite3.connect(cfg["data"] / "studio.db")
    return con, con.execute("select source_id, status, title, output, meta from drafts").fetchall()


class QueueForMetricool(unittest.TestCase):
    def test_rendered_take_becomes_a_ready_draft(self):
        cfg, st, ready = setup(still=True)
        vo.queue_for_metricool(cfg, st, ready)
        _, r = rows(cfg)
        self.assertEqual(len(r), 1)
        sid, status, title, output, meta = r[0]
        self.assertEqual((sid, status, title), ("vo_abc", "ready", "Two Back Lifts, Two Jobs"))
        self.assertEqual(output, st["takes"]["vo_abc"]["output"])
        m = json.loads(meta)
        self.assertEqual(m["mode"], "voiceover")
        self.assertEqual(m["version"], 2)
        self.assertEqual(m["card"], "https://app.notion.com/p/Two-Back")
        self.assertEqual(m["expected_s"], 41.19)
        self.assertEqual(m["still_until"], 2.5)

    def test_queued_once(self):
        cfg, st, ready = setup()
        vo.queue_for_metricool(cfg, st, ready)
        vo.queue_for_metricool(cfg, st, ready)
        _, r = rows(cfg)
        self.assertEqual(len(r), 1)

    def test_nothing_without_metricool_or_ready_copy(self):
        cfg, st, ready = setup()
        cfg["metricool"] = {}
        vo.queue_for_metricool(cfg, st, ready)
        self.assertFalse((cfg["data"] / "studio.db").exists())
        cfg, st, ready = setup()
        for f in ready.iterdir():
            f.unlink()
        vo.queue_for_metricool(cfg, st, ready)
        self.assertEqual(rows(cfg)[1], [])

    def test_unrendered_takes_are_not_queued(self):
        cfg, st, ready = setup()
        st["takes"]["vo_abc"]["status"] = "posted"
        vo.queue_for_metricool(cfg, st, ready)
        self.assertEqual(rows(cfg)[1], [])

    def test_new_version_in_metricool_is_swapped_in(self):
        cfg, st, ready = setup(version=2)
        con = sqlite3.connect(cfg["data"] / "studio.db")
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        con.execute("insert into publish values ('vo_abc', 'draft', 'x', ?)",
                    (json.dumps({"render": {"version": 1, "file": "old-v1.mp4"}}),))
        con.commit()
        with mock.patch("publish.drive_link", return_value="https://drive.google.com/file/d/" + "a" * 25 + "/view"), \
                mock.patch("revise.swap_into_metricool") as swap:
            vo.queue_for_metricool(cfg, st, ready)
        swap.assert_called_once()
        self.assertEqual(swap.call_args[0][2], "vo_abc")
        self.assertEqual(swap.call_args[0][3]["output"], st["takes"]["vo_abc"]["output"])
        # the draft row now points at v2, so publish.py doesn't send it a second time (it has a publish row)
        self.assertEqual(rows(cfg)[1][0][3], st["takes"]["vo_abc"]["output"])

    def test_swap_waits_for_drive_and_skips_current_or_scheduled(self):
        cfg, st, ready = setup(version=2)
        name = Path(st["takes"]["vo_abc"]["output"]).name
        con = sqlite3.connect(cfg["data"] / "studio.db")
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        con.execute("insert into publish values ('vo_abc', 'draft', 'x', ?)", (json.dumps({"render": {"file": "old"}}),))
        con.commit()
        with mock.patch("publish.drive_link", return_value=None), mock.patch("revise.swap_into_metricool") as swap:
            vo.queue_for_metricool(cfg, st, ready)  # Drive hasn't got it yet: no swap, no wait
        swap.assert_not_called()
        for status, meta in (("draft", {"render": {"file": name}}), ("scheduled", {"render": {"file": "old"}})):
            con.execute("update publish set status = ?, meta = ?", (status, json.dumps(meta)))
            con.commit()
            with mock.patch("publish.drive_link", return_value="x"), mock.patch("revise.swap_into_metricool") as swap:
                vo.queue_for_metricool(cfg, st, ready)
            swap.assert_not_called()


class LogbookForVoiceover(unittest.TestCase):
    def test_render_card_and_export_check_come_from_the_draft(self):
        cfg, st, ready = setup(version=2)
        vo.queue_for_metricool(cfg, st, ready)
        con = sqlite3.connect(cfg["data"] / "studio.db")
        con.execute("create table scripts (source_id text primary key, version int, page_url text)")
        r = logbook.render_of(con, "vo_abc")
        self.assertEqual(r, {"version": 2, "file": Path(st["takes"]["vo_abc"]["output"]).name})
        self.assertEqual(logbook.card_for(con, "vo_abc"), "https://app.notion.com/p/Two-Back")
        self.assertEqual(logbook.export_check(cfg, "vo_abc", 2)["captions_match"], 0.98)
        self.assertIsNone(logbook.card_for(con, "src_unknown#c1"))


HT = {"core": {"muscle": ["#BuildMuscle", "#StayLean"]}, "topic": ["#BackTraining", "#ArmTraining"], "notes": "n",
      "max_per_platform": {"tiktok": 3, "instagram": 4, "youtube": 0}}
GOOD = {"tiktok": {"title": "Two Back Lifts", "text": "Two lifts, two jobs. #BuildMuscle #StayLean #BackTraining"}}
BAD = {"tiktok": {"title": "Two Back Lifts", "text": "Two lifts. #BuildMuscle #StayLean #Triceps"}}


def card_lines(copy):
    """A card's "Approved post copy" section as Notion lines (None: no such section)."""
    if copy is None:
        return None
    out = []
    for n, c in copy.items():
        out += [{"tiktok": "TikTok", "youtube": "YouTube Shorts"}[n]] + [f"{'Caption' if k == 'text' else k.title()}: {v}"
                                                                        for k, v in c.items()]
    return out


class SendToMetricool(unittest.TestCase):
    """Only approved copy goes to Metricool; production asks Dot for it and never writes it. Drive copies that are
    online-only are read (downloaded) and checked byte for byte; only Drive read failures are retried on their own."""

    def setUp(self):
        import publish
        self.pub = publish
        self.cfg, self.st, self.ready = setup(version=2)
        self.cfg["hashtags"] = HT
        self.cfg["dir"] = self.cfg["data"]
        vo.queue_for_metricool(self.cfg, self.st, self.ready)
        self.con = sqlite3.connect(self.cfg["data"] / "studio.db")
        self.con.execute("create table sources (id text primary key, manifest text)")
        self.con.execute("create table scripts (source_id text primary key, version int, page_url text)")
        self.con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
        self.con.commit()
        out = Path(self.st["takes"]["vo_abc"]["output"])
        (self.ready / out.name).write_bytes(out.read_bytes())  # the Drive copy has the render's bytes

    def send(self, card_copy=GOOD, qa=(), fingerprint_error=None):
        from logbook import fingerprint as real_fp

        def fp(path):
            if fingerprint_error and Path(path).parent == self.ready:
                raise fingerprint_error
            return real_fp(path)

        def no_writing(*a, **k):
            raise AssertionError("production must not write post copy")
        with mock.patch.object(self.pub, "pipeline", return_value=self.cfg), \
                mock.patch.object(sys, "argv", ["publish.py", "t", "--ready-dir", str(self.ready)]), \
                mock.patch.object(self.pub, "drive_link", return_value="https://drive.google.com/file/d/" + "a" * 25 + "/view"), \
                mock.patch.object(self.pub, "share_anyone_with_link"), \
                mock.patch.object(self.pub, "run_claude", side_effect=no_writing), \
                mock.patch.object(self.pub, "propose_captions", side_effect=no_writing), \
                mock.patch("notion_api.section_lines", return_value=card_lines(card_copy)) as sl, \
                mock.patch("logbook.fingerprint", side_effect=fp), \
                mock.patch("autoedit.qa_video", return_value=list(qa)) as qa_m, \
                mock.patch.object(self.pub, "metricool_draft", return_value={"uuid": "u1", "plannerUrl": "p"}) as md, \
                mock.patch.object(self.pub, "link_in_notion", return_value="linked") as lin, \
                mock.patch.object(self.pub, "link_preview", return_value={"version": 2, "file": "f"}), \
                mock.patch.object(self.pub, "emit") as em, \
                mock.patch.object(self.pub, "blocked") as bl, \
                mock.patch("release.placeholder", return_value=__import__("datetime").datetime(2027, 1, 1, 9)):
            self.pub.main()
        self.sl, self.qa, self.lin, self.bl = sl, qa_m, lin, bl
        row = self.con.execute("select status, meta from publish where source_id = 'vo_abc'").fetchone()
        return row[0], json.loads(row[1]), md, em

    def age(self, meta):
        meta["at"] = "2000-01-01T00:00:00+00:00"
        self.con.execute("update publish set meta = ?", (json.dumps(meta),))
        self.con.commit()

    def test_card_copy_goes_to_metricool_verbatim(self):
        status, meta, md, em = self.send()
        self.assertEqual((status, meta["captions"]), ("draft", GOOD))
        md.assert_called_once()
        self.assertEqual(self.sl.call_args[0][1], "https://app.notion.com/p/Two-Back")
        self.assertEqual(self.qa.call_args[0][1], 41.19)
        self.assertEqual(self.lin.call_args[0][0]["page_url"], "https://app.notion.com/p/Two-Back")
        self.assertEqual(em.call_args.kwargs["card"], "https://app.notion.com/p/Two-Back")
        self.assertEqual(meta["brief"], "https://app.notion.com/p/Two-Back")

    def test_no_copy_on_the_card_asks_dot_once_and_sends_nothing(self):
        status, meta, md, em = self.send(card_copy=None)
        self.assertEqual(status, "copy")
        md.assert_not_called()
        kind, entry, details = em.call_args[0][2:5]
        self.assertEqual((kind, em.call_args.kwargs["for_"], em.call_args.kwargs["status"]), ("Question", "reviewer", "Open"))
        self.assertIn("Need approved post copy", entry)
        self.assertIn("Approved post copy", details)
        self.assertEqual(self.pub.pending(self.con), 0, "the card isn't read again straight away")
        self.age(meta)
        self.assertEqual(self.pub.pending(self.con), 1)
        status, meta, md, em = self.send(card_copy=None)  # still nothing on the card
        self.assertEqual(status, "copy")
        em.assert_not_called()  # not asked twice

    def test_copy_added_later_is_picked_up(self):
        status, meta, _, _ = self.send(card_copy=None)
        self.age(meta)
        status, meta, md, _ = self.send(card_copy=GOOD)
        self.assertEqual((status, meta["captions"]), ("draft", GOOD))
        md.assert_called_once()

    def test_a_platform_missing_from_card_copy_waits(self):
        self.cfg["metricool"]["networks"] = ["tiktok", "youtube"]
        status, meta, md, em = self.send(card_copy=GOOD)
        self.assertEqual(status, "copy")
        md.assert_not_called()
        self.assertIn("no youtube title or description", em.call_args[0][4])

    def test_approved_copy_breaking_hashtag_rules_goes_back_to_dot(self):
        status, meta, md, em = self.send(card_copy=BAD)
        self.assertEqual(status, "copy")
        md.assert_not_called()
        self.assertIn("#Triceps", em.call_args[0][4])
        self.assertEqual(em.call_args.kwargs["for_"], "reviewer")

    def test_online_only_copy_that_cannot_be_read_is_retried_not_sent(self):
        status, meta, md, em = self.send(fingerprint_error=OSError(11, "Resource deadlock avoided"))
        self.assertEqual(status, "failed")
        md.assert_not_called()
        self.assertIn("couldn't be read", meta["error"])
        self.assertIn("retrying", em.call_args[0][3])
        self.assertTrue(self.pub.retry_due({**meta, "at": "2000-01-01T00:00:00+00:00"}))

    def test_drive_copy_with_other_bytes_is_not_sent(self):
        out = Path(self.st["takes"]["vo_abc"]["output"])
        (self.ready / out.name).write_bytes(b"older upload")
        status, meta, md, _ = self.send()
        self.assertEqual(status, "failed")
        md.assert_not_called()
        self.assertIn("doesn't have the render's bytes", meta["error"])

    def test_todays_missing_picture_failure_is_retried(self):
        self.con.execute("insert or replace into publish values ('vo_abc', 'failed', 'x', ?)",
                         (json.dumps({"error": "QA failed before Metricool: missing picture"}),))
        self.con.commit()
        self.assertEqual(self.pub.pending(self.con), 1)
        status, meta, md, _ = self.send()
        self.assertEqual(status, "draft")

    def test_retries_are_spaced_and_limited_and_the_last_is_logged_open(self):
        err = OSError(11, "Resource deadlock avoided")
        status, meta, _, _ = self.send(fingerprint_error=err)
        self.assertEqual(meta["tries"], 1)
        self.assertEqual(self.pub.pending(self.con), 0, "not again before the gap has passed")
        for n in (2, 3):
            self.age(meta)
            status, meta, md, em = self.send(fingerprint_error=err)
            self.assertEqual(meta["tries"], n)
        self.bl.assert_called_once()  # production gave up: reported as blocked, with the reason
        self.assertIn("after 3 tries", self.bl.call_args[0][2])
        self.assertIn("deadlock", self.bl.call_args[0][3])
        self.assertFalse(self.pub.retry_due({**meta, "at": "2000-01-01T00:00:00+00:00"}), "no fourth try")

    def test_only_drive_failures_retry_and_never_after_entries_exist(self):
        self.assertFalse(self.pub.retry_due({"error": "copy check failed before Metricool"}))
        self.assertFalse(self.pub.retry_due({"error": DRIVE, "metricool": {"tiktok": {}}}))
        self.assertFalse(self.pub.retry_due({"error": "Metricool did not create the draft"}))

    def test_real_playback_failure_is_not_retried(self):
        status, meta, md, _ = self.send(qa=["picture is 40 s but sound is 41 s (speed/sync problem)"])
        self.assertEqual(status, "failed")
        self.assertFalse(self.pub.retry_due({**meta, "at": "2000-01-01T00:00:00+00:00"}))


DRIVE = "the Drive ready copy couldn't be read: x"


class VoiceoverStepLeavesCopyAlone(unittest.TestCase):
    """Copy in existing Metricool drafts is the release step's job (sync.align_copy), not the voiceover step's."""

    def test_other_copy_in_drafts_does_not_make_the_voiceover_step_swap(self):
        cfg, st, ready = setup(version=2)
        vo.queue_for_metricool(cfg, st, ready)
        con = sqlite3.connect(cfg["data"] / "studio.db")
        con.execute("insert or replace into publish values ('vo_abc', 'draft', 'x', ?)", (json.dumps(
            {"networks": ["tiktok"], "captions": BAD, "render": {"file": Path(st["takes"]["vo_abc"]["output"]).name}}),))
        con.commit()
        with mock.patch("notion_api.section_lines") as sl, mock.patch("revise.swap_into_metricool") as swap:
            vo.queue_for_metricool(cfg, st, ready)
        swap.assert_not_called()
        sl.assert_not_called()  # no card reads for posts already in Metricool


class RealSwapWritesTheCardCopy(unittest.TestCase):
    """revise.swap_into_metricool itself (only Drive and Metricool stubbed): the card's copy reaches every platform
    draft and is recorded. A mocked swap hid a name clash here once."""

    def test_card_copy_goes_into_each_draft(self):
        import revise
        cfg, st, ready = setup(version=2)
        cfg["metricool"]["networks"] = ["tiktok", "youtube"]
        vo.queue_for_metricool(cfg, st, ready)
        con = sqlite3.connect(cfg["data"] / "studio.db")
        con.execute("create table scripts (source_id text primary key, version int, page_url text, plan text)")
        con.execute("insert into publish values ('vo_abc', 'draft', 'x', ?)", (json.dumps(
            {"per_network": True, "networks": ["tiktok", "youtube"], "captions": {"tiktok": BAD["tiktok"]},
             "metricool": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}}}),))
        con.commit()
        card = {"tiktok": GOOD["tiktok"], "youtube": {"title": "Two Back Lifts With Two Jobs",
                                                       "description": "Rack pulls, then rows.", "tags": []}}
        sha = "c" * 64
        with mock.patch.object(revise, "drive_link", return_value="https://drive.google.com/file/d/" + "a" * 25 + "/view"), \
                mock.patch.object(revise, "share_anyone_with_link"), \
                mock.patch("logbook.render_record", return_value={"version": 2, "sha256": sha}), \
                mock.patch("release.drive_check", return_value=None), \
                mock.patch.object(revise, "swap_media", side_effect=lambda *a, uuid=None, **k: {"status": "updated", "uuid": uuid}) as sm, \
                mock.patch("release.read_planner", return_value={u: {"media": "m"} for u in ("u-tt", "u-yt")}), \
                mock.patch("release.media_sha256", return_value=sha), \
                mock.patch("logbook.link_preview", return_value={"version": 2}), \
                mock.patch("logbook.emit") as em:
            revise.swap_into_metricool(cfg, con, "vo_abc", {"output": st["takes"]["vo_abc"]["output"], "title": "T"},
                                       ready, new_copy=card)
        sent = {c.kwargs["uuid"]: c.kwargs["copy"] for c in sm.call_args_list}
        self.assertEqual(sent["u-tt"]["text"], GOOD["tiktok"]["text"])
        self.assertEqual(sent["u-tt"]["tiktok_title"], GOOD["tiktok"]["title"])
        self.assertEqual(sent["u-yt"]["youtube_title"], "Two Back Lifts With Two Jobs")
        meta = json.loads(con.execute("select meta from publish").fetchone()[0])
        self.assertEqual(meta["captions"], card)
        self.assertFalse(meta.get("swap_pending"))
        self.assertEqual(em.call_args[0][2], "Note")  # "Metricool drafts updated"

    def test_scripted_swap_retry_leaves_voiceover_posts_alone(self):
        import script
        cfg, st, ready = setup(version=2)
        vo.queue_for_metricool(cfg, st, ready)
        con = sqlite3.connect(cfg["data"] / "studio.db")
        con.execute("create table scripts (source_id text primary key, version int, status text, page_url text)")
        con.execute("insert into publish values ('vo_abc', 'draft', 'x', ?)",
                    (json.dumps({"swap_pending": {"output": "/old.mp4"}}),))
        con.commit()
        with mock.patch("revise.swap_into_metricool") as swap:
            script.retry_swaps(cfg, con, ready)
        swap.assert_not_called()
        self.assertEqual(json.loads(con.execute("select meta from publish").fetchone()[0])["swap_pending"],
                         {"output": "/old.mp4"})

if __name__ == "__main__":
    unittest.main()
