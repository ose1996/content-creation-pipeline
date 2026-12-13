"""Scheduling a voiceover post from the card's Schedule decision, with publishing disabled: Notion, Metricool and Drive
are stubbed, the voiceover's render record, playback check and file are fixtures. Nothing live is read or written."""
import copy
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import notion_api  # noqa: E402
import release  # noqa: E402
import sync  # noqa: E402

WHEN = "2099-01-02T18:00:00.000-05:00"  # 6 PM ET
CARD = "https://app.notion.com/p/Two-Back-Lifts-" + "4" * 32
DID = "1atLq0Fp4yTITNuvs-udkPFXYD1Q946Mb"
COPY = {"tiktok": {"title": "Two Back Lifts, Two Jobs", "text": "Two lifts, two jobs.\nShort back day. #BuildMuscle"},
        "youtube": {"title": "Two Back Lifts With Two Jobs", "description": "Rack pulls, then rows.", "tags": []}}
MEDIA = "https://static.metricool.com/vo.mp4"


def para(text):
    return {"type": "paragraph", "id": "b", "has_children": False, "paragraph": {"rich_text": [{"plain_text": text}]}}


def heading(text):
    return {"type": "heading_2", "id": "h", "has_children": False, "heading_2": {"rich_text": [{"plain_text": text}]}}


def copy_blocks(c):
    return [heading("Approved post copy"), para("TikTok"), para(f"Title: {c['tiktok']['title']}"),
            *[para(("Caption: " if i == 0 else "") + ln) for i, ln in enumerate(c["tiktok"]["text"].split("\n"))],
            para("YouTube Shorts"), para(f"Title: {c['youtube']['title']}"),
            para(f"Description: {c['youtube']['description']}"), para("Tags:")]


class Fixture:
    """One voiceover post, v2, in Metricool as two unpublished drafts; the card says Schedule at 6 PM ET."""

    def __init__(self):
        root = Path(tempfile.mkdtemp())
        self.data = root / "data"
        self.data.mkdir()
        self.out = root / "out" / "2099-01-01_two-back-lifts-two-jobs-vo-v2_b8c98d.mp4"
        self.out.parent.mkdir()
        self.out.write_bytes(b"the approved render")
        self.sha = hashlib.sha256(b"the approved render").hexdigest()
        tdir = root / "voiceover" / "vo_b8c98d"
        tdir.mkdir(parents=True)
        (tdir / "export-check-v2.json").write_text(json.dumps({"problems": [], "captions_match": 0.97}))
        self.take = {"status": "rendered", "version": 2, "output": str(self.out), "local": str(tdir / "original.mp4")}
        (self.data / "voiceover.json").write_text(json.dumps({"takes": {"vo_b8c98d": self.take}}))
        self.cfg = {"name": "t", "data": self.data, "env": {"NOTION_TOKEN": "x"}, "speaker": "Ose",
                    "approval": {"render_signoff": True}, "notion": {},
                    "voiceover": {"release": {"skip_spacing": True}},
                    "metricool": {"brand_id": 1, "timezone": "America/New_York", "networks": ["tiktok", "youtube"]}}
        self.con = sqlite3.connect(self.data / "studio.db")
        self.con.execute("create table scripts (source_id text, version int, status text, plan text, page_url text)")
        self.con.execute("create table drafts (source_id text primary key, status text, title text, output text, "
                         "created_at text, meta text)")
        self.con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        self.con.execute("insert into drafts values ('vo_b8c98d', 'ready', 'Two Back Lifts, Two Jobs', ?, 'x', ?)",
                         (str(self.out), json.dumps({"mode": "voiceover", "version": 2, "card": CARD})))
        self.meta = {"per_network": True, "networks": ["tiktok", "youtube"], "brief": CARD, "captions": copy.deepcopy(COPY),
                     "video": f"https://drive.google.com/file/d/{DID}/view",
                     "metricool": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}},
                     "render": {"version": 2, "file": self.out.name, "drive_id": DID, "sha256": self.sha, "md5": "m"}}
        self.con.execute("insert into publish values ('vo_b8c98d', 'draft', 'x', ?)", (json.dumps(self.meta),))
        self.con.commit()
        self.page = {"id": "p", "archived": False, "properties": {
            "Script version": {"type": "rich_text", "rich_text": [{"plain_text": "v2 · voiceover plan"}]},
            "Pre-edit review": {"type": "select", "select": {"name": "Approved"}},
            "Publish decision": {"type": "select", "select": {"name": "Schedule"}},
            "Publish time": {"type": "date", "date": {"start": WHEN}}}}
        self.card_copy = copy.deepcopy(COPY)
        self.signoff = f"Ose approved render v2 · {self.out.name} · Drive file ID {DID}"
        exp = {n: release.expected(self.cfg, n, COPY[n]) for n in COPY}
        self.posts = {u: {"uuid": u, "networks": {n: {"status": "PENDING"}}, "media": MEDIA, "media_all": [MEDIA],
                          "full_text": exp[n]["text"], "titles": {n: exp[n]["title"]}, "draft": True,
                          "date": "2099-01-30T12:00:00", "autoPublish": False}
                      for u, n in (("u-tt", "tiktok"), ("u-yt", "youtube"))}
        self.shas = {MEDIA: self.sha}
        self.writes = []

    def get(self, cfg, path, body=None):
        if path.startswith("pages/"):
            return self.page
        return {"results": [heading("Founder sign-off"), para(self.signoff), *copy_blocks(self.card_copy)],
                "has_more": False}

    def planner(self, cfg, days_ahead=91):
        return copy.deepcopy(self.posts)

    def schedule(self, cfg, uuid, when, only_if_draft=False, **kw):
        """Publishing disabled: records the write and updates the fake planner, never Metricool."""
        self.writes.append(uuid)
        p = self.posts[uuid]
        if p["draft"] or not only_if_draft:
            p.update(draft=False, autoPublish=True, date=f"{when:%Y-%m-%dT%H:%M:%S}")
        return {"status": "ok"}


class VoiceoverRelease(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        for target, new in (("notion_api.get", self.f.get),
                            ("release.media_sha256", lambda url, cache: self.f.shas.get(url)),
                            ("release.drive_check", lambda cfg, render: None),
                            ("release.read_planner", self.f.planner),
                            ("release.set_schedule", self.f.schedule),
                            ("release.compare_topics", lambda *a: {"verdict": "distinct", "why": ""}),
                            ("sync.read_planner", self.f.planner),
                            ("sync.set_schedule", self.f.schedule),
                            ("sync.release", lambda *a, **k: release.release(
                                *a, **{"planner": self.f.planner, "schedule": self.f.schedule, **k})),
                            ("release.run_claude", self.no_live_calls),  # publishing disabled: Metricool is never
                            ("publish.run_claude", self.no_live_calls),  # reached, not even to read the planner
                            ("revise.swap_into_metricool", mock.MagicMock()),  # Drive/Metricool: never reached
                            ("common.ready_dir", lambda cfg: self.f.out.parent),
                            ("sync.emit", mock.MagicMock())):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)
        self.emit = sync.emit
        import revise
        self.swap = revise.swap_into_metricool

    @staticmethod
    def no_live_calls(*a, **k):
        raise AssertionError("a test tried to reach Metricool")

    def release(self, when=WHEN):
        return release.release(self.f.cfg, self.f.con, "vo_b8c98d", CARD, {"date:Publish time:start": when},
                               self.f.meta, planner=self.f.planner, schedule=self.f.schedule)

    def decide(self):
        """The card's decision as sync.py applies it (Publish decision = Schedule at the card's time)."""
        d = {"url": CARD, "Name": "Two Back Lifts, Two Jobs", "Publish decision": "Schedule",
             "date:Publish time:start": self.f.page["properties"]["Publish time"]["date"]["start"]}
        sync.apply_decision(self.f.cfg, self.f.con, d, {})
        return self.f.con.execute("select status, meta from publish where source_id = 'vo_b8c98d'").fetchone()

    def blocked(self, words, state="blocked"):
        r = self.release()
        self.assertEqual(r["state"], state, r)
        self.assertEqual(self.f.writes, [], "nothing may be written when a check fails")
        self.assertTrue(any(words in p for p in r["problems"]), r["problems"])
        return r

    # --- exact match ---
    def test_exact_match_schedules_each_platform_at_the_card_time(self):
        r = self.release()
        self.assertEqual(r["state"], "scheduled", r["problems"])
        self.assertEqual(sorted(self.f.writes), ["u-tt", "u-yt"])
        self.assertEqual(r["nets"], {"tiktok": "queued", "youtube": "queued"})
        self.assertEqual(f"{r['when']:%Y-%m-%d %H:%M}", "2099-01-02 18:00")  # 6 PM ET as on the card
        for p in self.f.posts.values():
            self.assertEqual((p["draft"], p["date"]), (False, "2099-01-02T18:00:00"))

    def test_card_decision_finds_the_voiceover_post_and_schedules_it(self):
        self.assertEqual(sync.ref_for_card(self.f.con, CARD), ["vo_b8c98d"])
        status, meta = self.decide()
        self.assertEqual(status, "scheduled")
        self.assertEqual(sorted(self.f.writes), ["u-tt", "u-yt"])
        self.assertEqual(self.emit.call_args[0][2], "Scheduled")

    # --- changed render ---
    def test_newer_voiceover_render_blocks(self):
        self.f.con.execute("update drafts set output = ?, meta = ?", (str(self.f.out.with_name("x-vo-v3.mp4")), json.dumps(
            {"mode": "voiceover", "version": 3, "card": CARD})))
        self.blocked("the voiceover's current render is v3")

    def test_voiceover_record_on_another_version_blocks(self):
        self.f.take.update(status="posted", version=3)
        (self.f.data / "voiceover.json").write_text(json.dumps({"takes": {"vo_b8c98d": self.f.take}}))
        self.blocked("the voiceover record is posted v3")

    def test_local_file_changed_blocks(self):
        self.f.out.write_bytes(b"something else")
        self.blocked("has changed since it went to Metricool")

    def test_different_video_in_a_platform_draft_blocks(self):
        self.f.shas[MEDIA] = "b" * 64
        self.blocked("not byte-identical to the approved render")

    def test_signoff_for_another_render_blocks(self):
        self.f.signoff = f"Ose approved render v1 · old-vo-v1.mp4 · Drive file ID {'1' * 25}"
        self.blocked("no line \"Ose approved render v2")

    def test_failed_playback_check_blocks(self):
        (Path(self.f.take["local"]).parent / "export-check-v2.json").write_text(
            json.dumps({"problems": ["ending cut short"]}))
        self.blocked("failed its playback check: ending cut short")

    def test_missing_playback_check_blocks(self):
        (Path(self.f.take["local"]).parent / "export-check-v2.json").unlink()
        self.blocked("no playback check on record")

    # --- wrong copy ---
    def test_metricool_text_differs_from_card_copy_blocks(self):
        self.f.card_copy["tiktok"]["text"] = "A different caption. #BuildMuscle"
        self.blocked("tiktok: its text differs from the approved copy")

    def test_metricool_title_differs_from_card_copy_blocks(self):
        self.f.card_copy["youtube"]["title"] = "Another title"
        self.blocked("youtube: its title differs from the approved copy")

    def test_no_approved_copy_on_the_card_blocks(self):
        self.f.get = lambda cfg, path, body=None: self.f.page if path.startswith("pages/") else {
            "results": [heading("Founder sign-off"), para(self.f.signoff)], "has_more": False}
        notion_api.get = self.f.get
        self.blocked("the card has no \"Approved post copy\" section")

    def test_a_platform_missing_from_card_copy_blocks(self):
        del self.f.card_copy["youtube"]["description"]
        self.f.card_copy["youtube"]["description"] = ""
        self.blocked("has no youtube description")

    def test_mismatch_is_logged_and_post_stays_unpublished(self):
        self.f.card_copy["tiktok"]["text"] = "A different caption. #BuildMuscle"
        status, meta = self.decide()
        self.assertEqual(status, "draft")
        self.assertEqual(self.f.writes, [])
        self.assertTrue(all(p["draft"] for p in self.f.posts.values()))
        kind, entry, details = self.emit.call_args[0][2:5]
        self.assertEqual(kind, "Held")
        self.assertIn("its text differs from the approved copy", details)

    # --- time ---
    def test_expired_slot_asks_for_a_new_time(self):
        past = "2020-01-02T18:00:00.000-05:00"
        self.f.page["properties"]["Publish time"]["date"]["start"] = past
        r = release.release(self.f.cfg, self.f.con, "vo_b8c98d", CARD, {"date:Publish time:start": past},
                            self.f.meta, planner=self.f.planner, schedule=self.f.schedule)
        self.assertEqual(r["state"], "expired")
        self.assertEqual(self.f.writes, [])

    def test_card_time_changed_after_it_was_read_blocks(self):
        self.f.page["properties"]["Publish time"]["date"]["start"] = "2099-01-02T19:00:00.000-05:00"
        self.blocked("doesn't match the one production read")

    # --- never replace a queued or live post ---
    def test_entry_queued_at_another_time_is_not_moved(self):
        self.f.posts["u-yt"].update(draft=False, autoPublish=True, date="2099-01-05T09:00:00")
        self.blocked("youtube: it is already scheduled for 2099-01-05T09:00:00")

    def test_published_entry_is_never_touched(self):
        self.f.posts["u-tt"]["networks"]["tiktok"]["status"] = "PUBLISHED"
        self.blocked("tiktok: already published")

    # --- no spacing for voiceovers ---
    def test_a_related_post_nearby_does_not_hold_a_voiceover(self):
        self.f.posts["u-near"] = {"uuid": "u-near", "networks": {"tiktok": {"status": "PUBLISHED"}}, "draft": False,
                                  "date": "2099-01-02T07:30:00", "title": "Why Rack Pulls Come First", "media": "x",
                                  "media_all": ["x"], "full_text": "rack pulls", "titles": {}, "autoPublish": True}
        with mock.patch("release.compare_topics") as cmp:
            r = self.release()
        self.assertEqual(r["state"], "scheduled", r["problems"])
        cmp.assert_not_called()

    # --- duplicate retry ---
    def test_retry_after_scheduling_writes_nothing_twice(self):
        self.assertEqual(self.release()["state"], "scheduled")
        self.assertEqual(len(self.f.writes), 2)
        r = self.release()  # the same decision again (e.g. a sync that ran before the status was saved)
        self.assertEqual(r["state"], "scheduled", r["problems"])
        self.assertEqual(len(self.f.writes), 2, "an entry already queued at the approved time is not written again")

    def test_retry_after_a_partial_schedules_only_the_missing_entry(self):
        self.f.posts["u-tt"].update(draft=False, autoPublish=True, date="2099-01-02T18:00:00")
        r = self.release()
        self.assertEqual(r["state"], "scheduled", r["problems"])
        self.assertEqual(self.f.writes, ["u-yt"])

    def test_decision_applied_twice_is_a_no_op(self):
        self.assertEqual(self.decide()[0], "scheduled")
        n = self.emit.call_count
        self.assertEqual(self.decide()[0], "scheduled")
        self.assertEqual(len(self.f.writes), 2)
        self.assertEqual(self.emit.call_count, n, "nothing logged twice")


class CopyAlignedAtRelease(VoiceoverRelease):
    """Drafts sent with other copy get the card's Approved post copy right before release, then release runs."""

    def setUp(self):
        super().setUp()
        self.f.meta["captions"] = {"tiktok": {"title": "Old", "text": "Written by production. #BuildMuscle"}}
        self.f.con.execute("update publish set meta = ?", (json.dumps(self.f.meta),))
        self.f.con.commit()

        def swap(cfg, con, ref, res, ready, new_copy=None):  # what the real swap records, Metricool stubbed
            m = json.loads(con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()[0])
            m["captions"] = new_copy
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(m), ref))
            con.commit()
        self.swap.side_effect = swap

    def test_card_copy_swapped_in_then_scheduled(self):
        status, meta = self.decide()
        self.swap.assert_called_once()
        self.assertEqual(self.swap.call_args.kwargs["new_copy"], COPY)
        self.assertEqual(status, "scheduled")
        self.assertEqual(json.loads(meta)["captions"], COPY, "the swap's record survives the release write")

    def test_drafts_already_on_card_copy_are_not_touched(self):
        self.f.con.execute("update publish set meta = ?", (json.dumps({**self.f.meta, "captions": COPY}),))
        self.f.con.commit()
        self.assertEqual(self.decide()[0], "scheduled")
        self.swap.assert_not_called()

    def test_no_card_copy_means_no_swap_and_a_hold(self):
        self.f.get = lambda cfg, path, body=None: self.f.page if path.startswith("pages/") else {
            "results": [heading("Founder sign-off"), para(self.f.signoff)], "has_more": False}
        notion_api.get = self.f.get
        status, _ = self.decide()
        self.swap.assert_not_called()
        self.assertEqual(status, "draft")

    def test_scheduled_post_is_never_swapped(self):
        self.f.con.execute("update publish set status = 'scheduled'")
        self.f.con.commit()
        from sync import align_copy
        align_copy(self.f.cfg, self.f.con, "vo_b8c98d", CARD, dict(self.f.meta))
        self.swap.assert_not_called()


class CardLinks(unittest.TestCase):
    def test_slug_ending_in_a_hex_letter_does_not_shift_the_page_id(self):
        pid = "4339a9fc328e81418bf9e38b78d20936"
        for url in (f"https://app.notion.com/p/Keep-Triceps-Work-Simple-{pid}", f"https://app.notion.com/p/{pid}",
                    f"https://app.notion.com/p/Keep-Triceps-Work-Simple-{pid}?pvs=204",
                    "4339a9fc-328e-8141-8bf9-e38b78d20936"):
            self.assertEqual(sync.page_id(url), pid, url)

    def test_a_voiceover_card_named_like_that_finds_its_post(self):
        f = Fixture()
        pid = "4339a9fc328e81418bf9e38b78d20936"
        f.con.execute("update drafts set meta = ?", (json.dumps(
            {"mode": "voiceover", "version": 2, "card": f"https://app.notion.com/p/Keep-Triceps-Work-Simple-{pid}"}),))
        self.assertEqual(sync.ref_for_card(f.con, f"https://app.notion.com/p/{pid}"), ["vo_b8c98d"])


class CardCopy(unittest.TestCase):
    def test_reads_blocks_and_multiline_captions(self):
        c = release.card_copy(["TikTok", "Title: A", "Caption: line one", "line two", "YouTube Shorts:",
                               "- Title: B", "Description: d", "Tags: x, y"])
        self.assertEqual(c, {"tiktok": {"title": "A", "text": "line one\nline two"},
                             "youtube": {"title": "B", "description": "d", "tags": ["x", "y"]}})


if __name__ == "__main__":
    unittest.main()
