"""Release checks against fixture data only: Notion, Metricool and Drive are stubbed; nothing live is read or written.
Run: python3 -m unittest discover tests"""
import copy
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import notion_api  # noqa: E402
import release  # noqa: E402

WHEN = "2099-01-02T18:00:00.000-05:00"
FILE, DID, SHA = "2099-01-01_why-rack-pulls_abc1c2.mp4", "1sEYfmZDdYEIFvhKcMm145bnDRCe6h_Cs", "a" * 64
COPY = {"tiktok": {"title": "Why Rack Pulls Come First", "text": "Rack pulls first. #BuildMuscle #StayLean"},
        "youtube": {"title": "Why I Put Rack Pulls First", "description": "Rack pulls first, rows second.", "tags": []}}
CFG = {"env": {"NOTION_TOKEN": "test"}, "speaker": "Ose", "approval": {"render_signoff": True},
       "metricool": {"brand_id": 1, "timezone": "America/New_York"},
       "release": {"spacing_hours": 48}}  # a creator's own spacing guideline (the engine default is no spacing check)
SIGNOFF = f"Ose approved render v2 · {FILE} · Drive file ID {DID}"


def para(text, kind="paragraph"):
    return {"type": kind, "id": "b", "has_children": False, kind: {"rich_text": [{"plain_text": text}]}}


def heading(text, level=2):
    return {"type": f"heading_{level}", "id": "h", "has_children": False,
            f"heading_{level}": {"rich_text": [{"plain_text": text}]}}


class Fixture:
    def __init__(self):
        self.page = {"id": "p", "archived": False, "properties": {
            "Script version": {"type": "rich_text", "rich_text": [{"plain_text": "v2 · src_abc"}]},
            "Pre-edit review": {"type": "select", "select": {"name": "Approved"}},
            "Publish decision": {"type": "select", "select": {"name": "Schedule"}},
            "Publish time": {"type": "date", "date": {"start": WHEN}}}}
        self.blocks = [heading("Pre-edit script v2"), para("Ose approved render v1 · old.mp4 · Drive file ID "
                                                           "1oldoldoldoldoldoldoldold"),
                       heading("Founder sign-off"), para(SIGNOFF), heading("Dot's notes")]
        self.notion_fails = False
        media = "https://static.metricool.com/x.mp4"
        info = {n: release.expected(CFG, n, COPY[n]) for n in COPY}
        self.posts = {u: {"uuid": u, "networks": {n: {"status": "PENDING"}}, "media": media, "media_all": [media],
                          "full_text": info[n]["text"], "titles": {n: info[n]["title"]}, "draft": True,
                          "date": "2099-01-20T12:00:00", "autoPublish": True}
                      for u, n in (("u-tt", "tiktok"), ("u-yt", "youtube"))}
        self.shas = {media: SHA}
        self.writes = []
        self.readback_ignores = set()  # uuids whose write doesn't stick (to test partial results)

    def get(self, cfg, path):
        if self.notion_fails:
            raise notion_api.NotionError("Notion API 503")
        if path.startswith("pages/"):
            return self.page
        return {"results": self.blocks, "has_more": False}

    def planner(self, cfg, days_ahead=91):
        return copy.deepcopy(self.posts)

    def schedule(self, cfg, uuid, when, only_if_draft=False):
        self.writes.append(uuid)
        if uuid not in self.readback_ignores and (self.posts[uuid]["draft"] or not only_if_draft):
            self.posts[uuid].update(draft=False, date=f"{when:%Y-%m-%dT%H:%M:%S}")
        return {"status": "ok"}


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        for p in (mock.patch.object(notion_api, "get", lambda *a: self.f.get(*a)),  # put back after each test
                  mock.patch.object(release, "media_sha256", lambda url, cache: self.f.shas.get(url)),
                  mock.patch.object(release, "drive_check", lambda cfg, render: None)):
            p.start()
            self.addCleanup(p.stop)
        self.con = sqlite3.connect(":memory:")
        self.con.execute("create table scripts (source_id text, version int, status text, plan text)")
        self.con.execute("insert into scripts values ('ref', 2, 'rendered', ?)", (json.dumps({"copy": COPY}),))
        self.meta = {"per_network": True, "video": f"https://drive.google.com/file/d/{DID}/view",
                     "metricool": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}},
                     "render": {"version": 2, "file": FILE, "drive_id": DID, "sha256": SHA, "md5": "m"}}

    def run_release(self, when=WHEN):
        return release.release(CFG, self.con, "ref", "https://app.notion.com/p/" + "1" * 32,
                               {"date:Publish time:start": when}, self.meta, planner=self.f.planner,
                               schedule=self.f.schedule)

    def blocked(self, words):
        r = self.run_release()
        self.assertEqual(r["state"], "blocked", r)
        self.assertEqual(self.f.writes, [], "nothing may be written when a check fails")
        self.assertTrue(any(words in p for p in r["problems"]), r["problems"])
        return r

    def test_all_checks_pass_schedules_every_entry(self):
        r = self.run_release()
        self.assertEqual(r["state"], "scheduled", r["problems"])
        self.assertEqual(sorted(self.f.writes), ["u-tt", "u-yt"])
        self.assertEqual(r["nets"], {"tiktok": "queued", "youtube": "queued"})

    def test_no_signoff_section(self):
        self.f.blocks = [b for b in self.f.blocks if "sign-off" not in json.dumps(b) and SIGNOFF not in json.dumps(b)]
        self.blocked("no \"Founder sign-off\" section")

    def test_signoff_only_in_a_quote_does_not_count(self):
        self.f.blocks[3] = para(SIGNOFF, "quote")
        self.blocked("no line")

    def test_signoff_in_another_section_does_not_count(self):
        self.f.blocks = [heading("Founder sign-off"), heading("Dot's notes"), para(SIGNOFF)]
        self.blocked("no line")

    def test_conflicting_line_fails_closed(self):
        self.f.blocks.insert(4, para(f"Ose approved render v2 · other-file.mp4 · Drive file ID {DID}"))
        self.blocked("doesn't match it exactly")

    def test_someone_else_approving_does_not_count(self):
        self.f.blocks[3] = para(SIGNOFF.replace("Ose", "Dot"))
        self.blocked("doesn't match it exactly")

    def test_older_render_lines_are_history(self):
        self.f.blocks.insert(4, para("Ose approved render v1 · old.mp4 · Drive file ID 1oldoldoldoldoldoldoldold"))
        self.assertEqual(self.run_release()["state"], "scheduled")

    def test_change_request_on_current_version_blocks(self):
        self.f.page["properties"]["Pre-edit review"]["select"]["name"] = "Changes requested"
        self.blocked("not Approved")

    def test_newer_version_on_card_blocks(self):
        self.f.page["properties"]["Script version"]["rich_text"][0]["plain_text"] = "v3 · src_abc"
        self.blocked("the card is on script v3")

    def test_card_time_differs_from_what_production_read(self):
        self.f.page["properties"]["Publish time"]["date"]["start"] = "2099-01-02T19:00:00.000-05:00"
        self.blocked("doesn't match the one production read")

    def test_notion_unreachable_fails_closed(self):
        self.f.notion_fails = True
        self.blocked("couldn't read the card")

    def test_superseded_render_blocks(self):
        self.meta["render"]["superseded"] = "2099-01-01"
        self.blocked("superseded")

    def test_different_video_in_metricool_blocks(self):
        self.f.shas[self.f.posts["u-yt"]["media"]] = "b" * 64
        self.blocked("not byte-identical")

    def test_edited_text_blocks(self):
        self.f.posts["u-tt"]["full_text"] += " edited"
        self.blocked("text differs")

    def test_entry_for_two_networks_blocks(self):
        self.f.posts["u-tt"]["networks"]["instagram"] = {"status": "PENDING"}
        self.blocked("expected only tiktok")

    def test_entry_scheduled_at_another_time_blocks(self):
        self.f.posts["u-tt"].update(draft=False, date="2099-01-05T09:00:00")
        self.blocked("not the approved time")

    def test_published_entry_is_never_touched(self):
        self.f.posts["u-tt"]["networks"]["tiktok"]["status"] = "PUBLISHED"
        self.blocked("already published")

    def test_retry_only_schedules_the_missing_entry(self):
        self.f.posts["u-tt"].update(draft=False, date="2099-01-02T18:00:00")
        r = self.run_release()
        self.assertEqual(r["state"], "scheduled", r["problems"])
        self.assertEqual(self.f.writes, ["u-yt"])

    def test_write_that_does_not_stick_is_partial(self):
        self.f.readback_ignores.add("u-yt")
        r = self.run_release()
        self.assertEqual(r["state"], "partial")
        self.assertEqual(r["nets"], {"tiktok": "queued", "youtube": "draft"})

    def test_time_passed_asks_for_a_new_time(self):
        r = self.run_release("2000-01-01T18:00:00.000-05:00")
        self.assertEqual(r["state"], "expired")
        self.assertEqual(self.f.writes, [])


if __name__ == "__main__":
    unittest.main()
