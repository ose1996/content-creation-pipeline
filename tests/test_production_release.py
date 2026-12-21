"""Release packages for live highlights: one per finished render, signed off as exactly that package, released only through
a deterministic planner adapter with every authority read again before each write. The adapter here is an in-memory
contract; no real one is installed, and without one nothing goes out. Package writes are off by default: these fixtures
opt in explicitly (make_ready) with a synthetic profile that passes the real readiness check. Offline fixtures only."""
import copy
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_production_cost as tpc  # noqa: E402
import common  # noqa: E402
import logbook  # noqa: E402
import notion_api  # noqa: E402
import publish  # noqa: E402
import release  # noqa: E402
import sync  # noqa: E402

SLOT, TITLE = "2099-01-02T18:00:00.000-05:00", "How I Keep Going"
# Synthetic Notion user ids, in Notion's own form: the fixture's people write as these accounts (make_ready)
OSE_ID, DOT_ID = "0a5e0000-0000-4000-8000-0000000000a1", "0d070000-0000-4000-8000-0000000000d2"


def make_ready(w, writes=True) -> list:
    """Opt the synthetic profile in to package writes, ready by the real check (common.readiness): the creator and
    reviewer as two Notion accounts (the fake Notion's Ose and Dot write as them), the timezone the review runs in, owner-
    only workspace folders and stand-in rclone and xattr on PATH (never run: subprocess.run is replaced). Returns the
    patches to start; call after the Drive folders are set."""
    pr = w.cfg["production_review"]
    pr.update(identities={"creator": OSE_ID, "reviewer": DOT_ID}, timezone="America/New_York", package_writes=writes)
    accounts, who = {tpc.OSE: OSE_ID, tpc.DOT: DOT_ID}, w.notion.who
    w.notion.who = lambda user: who(accounts.get(user, user))
    for k in ("data", "out"):
        os.chmod(w.cfg[k], 0o700)
    tools = w.d / "bin"
    tools.mkdir(exist_ok=True)
    for name in ("rclone", "xattr"):
        (tools / name).write_text("#!/bin/sh\nexit 97\n")
        os.chmod(tools / name, 0o700)
    return [mock.patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ.get('PATH', '')}"})]
COPY = ["TikTok", "Title: Just Show Up", "Caption: The first set is the whole trick.", "Second line, kept.",
        "YouTube Shorts", "Title: How To Keep Going", "Description: Show up and do the first set.", "Tags: gym, habit"]


class Planner:
    """The adapter contract, in memory."""
    deterministic = True

    def __init__(self):
        self.posts, self.ops, self.calls, self.shas = {}, {}, [], {}
        self.after_schedule = self.on_read = None
        self.lose, self.sticks, self.down = set(), True, False

    def add(self, uuid, net, sha, text="", title=None, draft=True, date="2099-02-01T12:00:00", status="PENDING", tags=None):
        """An entry as condense() gives it, text and tags exactly as the planner holds them."""
        url = f"https://static.metricool.com/{uuid}.mp4"
        self.shas[url] = sha
        self.posts[uuid] = {"uuid": uuid, "networks": {net: {"status": status}}, "media": url, "media_all": [url], "draft": draft,
                            "autoPublish": not draft, "date": date, "full_text": text, "text_exact": text, "title": title,
                            "titles": {net: title}, "tags": {"youtube": tags if net == "youtube" else None},
                            "flags": {"draft": draft, "autoPublish": not draft}}

    def read(self, cfg):
        if self.on_read:
            self.on_read()
        return None if self.down else copy.deepcopy(self.posts)

    def create(self, cfg, op, info, file):
        self.calls.append(("create", info["providers"][0]["network"]))
        if op not in self.ops:
            net = info["providers"][0]["network"]
            assert info["draft"] and not info["autoPublish"]
            self.ops[op] = f"u-{net}-{len(self.ops)}"
            self.add(self.ops[op], net, hashlib.sha256(Path(file).read_bytes()).hexdigest(), info["text"],
                     (info.get("tiktokData") or info.get("youtubeData") or {}).get("title"),
                     tags=(info.get("youtubeData") or {}).get("tags"))
        if "create" in self.lose:
            self.lose.remove("create")
            raise TimeoutError("no answer")
        return self.ops[op]

    def schedule(self, cfg, uuid, when):
        self.calls.append(("schedule", next(iter(self.posts[uuid]["networks"]))))
        assert self.posts[uuid]["draft"]
        if self.sticks:
            self.posts[uuid].update(draft=False, autoPublish=True, date=f"{when:%Y-%m-%dT%H:%M:%S}",
                                    flags={"draft": False, "autoPublish": True})
        if self.after_schedule:
            self.after_schedule()


class Post(unittest.TestCase):
    WRITES = True  # these fixtures opt in to package writes; production's default is off

    def setUp(self):
        self.w = w = tpc.World()
        root = w.d / "drive"
        self.ready = root / "Ready"
        self.ready.mkdir(parents=True)
        w.cfg["env"].update(DRIVE_ROOT=str(root), RCLONE_REMOTE="remote")
        w.cfg["drive"]["ready"] = "Ready"
        w.cfg["metricool"]["networks"] = ["tiktok", "youtube"]
        w.cfg["release"]["copy_recheck_min"] = 0
        ready = make_ready(w, self.WRITES)  # synthetic Notion users, and package writes on (or off) explicitly
        self.shell, self.ids, self.md5 = [], {}, {}
        self.planner = Planner()
        ctx = w.on()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        for p in (*ready, mock.patch("publish.pipeline", lambda n: w.cfg), mock.patch("subprocess.run", self.sh),
                  mock.patch("sync.metricool", lambda cfg, con, snap: snap), mock.patch.object(release, "PLANNER", self.planner),
                  mock.patch.object(release, "media_sha256", lambda url, cache: self.planner.shas.get(url))):
            p.start()
            self.addCleanup(p.stop)
        w.run_live()
        w.notion.set(w.row("L1"), "Decision", "Keep")
        self.turn(w.watch)
        self.pid = w.card(TITLE)
        w.approve(self.pid)
        self.turn(lambda: w.run_check(self.ready))
        self.key = w.plans()[0]["key"]

    def sh(self, cmd, **kw):
        """Drive's file ID and checksum commands."""
        self.shell.append(cmd)
        out = ""
        if cmd[0] == "xattr":
            out = self.ids.get(Path(cmd[-1]).name, "D" * 30)
        elif cmd[1] == "md5sum":
            f = self.ready / Path(cmd[-1]).name
            out = self.md5.get(f.name) or hashlib.md5(f.read_bytes()).hexdigest()
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    def turn(self, *steps):
        self.w.reset()
        self.w.notion.tick()
        for s in steps:
            s()

    def publish(self):
        with mock.patch("sys.argv", ["publish.py", "t", "--ready-dir", str(self.ready)]):
            publish.main()

    def sync(self):
        with mock.patch("sys.argv", ["sync.py", "t", "--force"]):
            sync.main()

    def row(self) -> tuple:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        r = con.execute("select status, meta from publish where source_id = ?", (self.key,)).fetchone()
        con.close()
        return (r[0], json.loads(r[1])) if r else (None, {})

    def put_meta(self, **kw):
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        m = {**self.row()[1], **kw}
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(m), self.key))
        con.commit()
        con.close()

    def fill(self):
        self.w.notion.write_under(self.pid, "Approved post copy", COPY)
        self.w.notion.set(self.pid, "Publish time", SLOT)

    def packaged(self) -> dict:
        self.fill()
        self.turn(self.publish)
        return self.row()[1]["package"]

    def sign(self, pk=None, user=tpc.OSE, release_too=True):
        """The creator's sign-off of the package and, on its own line, the release authorization."""
        pk = pk or self.row()[1]["package"]
        self.w.notion.write_under(self.pid, "Founder sign-off", [release.package_line(self.w.cfg, pk)]
                                  + ([release.release_line(self.w.cfg, pk)] if release_too else []), user)

    def signed(self) -> dict:
        pk = self.packaged()
        self.sign(pk)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        return pk

    def view(self) -> dict | None:
        """How the package was shown on the card, as the publish record keeps it."""
        return self.row()[1].get("package_view")

    def log(self, kind) -> list:
        return [r for r in self.w.outbox() if r.get("type") == kind]

    def heads(self) -> list:
        return [x for x in self.w.notion.lines(self.pid) if x.startswith("Release package")]


class Package(Post):
    def test_missing_copy_and_time_are_one_request_then_one_package(self):
        self.turn(self.publish)
        b = self.log("Blocked")
        self.assertEqual(len(b), 1)
        self.assertIn("Approved post copy", b[0]["details"])
        self.assertIn("no Publish time", b[0]["details"])
        self.turn(self.publish)
        self.assertEqual(len(self.log("Blocked")), 1)
        self.fill()
        self.turn(self.publish)
        pk = self.row()[1]["package"]
        self.assertEqual(self.heads(), [f"Release package v1 · {pk['digest'][:12]}"])
        self.assertEqual(pk["copy"]["tiktok"], {"title": "Just Show Up", "text": "The first set is the whole trick.\n"
                                                                                "Second line, kept."})
        lines = "\n".join(self.w.notion.lines(self.pid))
        for x in (pk["link"], pk["sha256"], pk["drive_id"], "Fri Jan 02 2099, 06:00 PM EST", release.package_line(self.w.cfg, pk)):
            self.assertIn(x, lines)
        self.assertEqual(self.w.model.calls, [])
        self.assertFalse([c for c in self.shell if "link" in c], "a private preview is never shared by link")
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(len([r for r in self.log("Note") if "sign-off" in r["entry"]]), 1)
        self.assertEqual(next(r for r in self.log("Note") if "sign-off" in r["entry"])["for"], "Ose")

    def test_an_unchanged_package_costs_reads_only(self):
        self.packaged()
        self.turn(self.publish, self.sync)
        self.turn(lambda: self.w.run_check(self.ready), self.publish, self.sync)
        self.assertEqual((self.w.notion.writes(), self.w.model.calls, self.w.local, self.planner.calls), ([], [], [], []))

    def test_productions_own_text_is_never_the_sign_off_or_the_copy(self):
        pk = self.packaged()
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.assertIn("Founder sign-off", release.package_signoff(self.w.cfg, f"https://x/{self.pid}", pk))
        self.w.notion.append(self.pid, [{"type": "heading_1", "heading_1": {"rich_text": tpc.rich("Founder sign-off")}}], tpc.OSE)
        self.turn(self.publish)
        self.assertIn("no line", release.package_signoff(self.w.cfg, f"https://x/{self.pid}", pk, self.view()))
        self.sign(pk, user=tpc.BOT)
        self.assertIn("wasn't written by Ose's own Notion account", release.package_signoff(self.w.cfg, f"https://x/{self.pid}",
                                                                                             pk, self.view()))

    def test_other_copy_is_another_package_with_its_own_sign_off(self):
        old = self.signed()
        self.w.notion.edit_line(self.pid, "The first set is the whole trick.", "Do the first set.", last=False)
        self.turn(self.sync)  # before the new package is made: the old one can't go out either
        self.assertEqual(self.planner.calls, [])
        self.assertIn("approved copy changed", self.log("Held")[-1]["details"])
        self.turn(self.publish)
        new = self.row()[1]["package"]
        self.assertNotEqual(new["digest"], old["digest"])
        self.assertIn(f"Replaces package {old['digest'][:12]}", "\n".join(self.w.notion.lines(self.pid)))
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertIn("no sign-off for this package", self.log("Held")[-1]["details"])
        self.sign(new)
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    def test_a_broken_off_write_leaves_one_package(self):
        self.fill()
        for when in ("after", "before"):
            self.w.notion.faults.append((when, lambda m, p, b: m == "PATCH" and p.endswith("/children"), TimeoutError("lost")))
        for _ in range(3):
            self.turn(self.publish)
        self.assertEqual(len(self.heads()), 1)
        self.assertEqual(self.w.notion.lines(self.pid).count("To sign off and release"), 1)

    def test_a_drive_copy_with_other_bytes_is_not_packaged(self):
        self.fill()
        f = next(self.ready.glob("*.mp4"))
        f.write_bytes(b"something else")
        self.turn(self.publish)
        self.assertEqual(self.heads(), [])
        self.assertIn("doesn't have the render's bytes", self.log("Blocked")[0]["details"])

    def copy_with(self, card_lines, nets=("tiktok",)):
        plan = {"copy": {"tiktok": {"title": "A", "text": "B"}, "youtube": {"title": "Y", "description": "D", "tags": ["a"]}}}
        with mock.patch("notion_api.section_lines", lambda *a: card_lines):
            return publish.package_copy(self.w.cfg, plan, "x", list(nets))

    def test_two_different_approved_texts_are_for_the_reviewer(self):
        got, why = self.copy_with(["TikTok", "Title: A", "Caption: C"])
        self.assertIsNone(got)
        self.assertIn("differs from the plan's copy in text", why[0])

    def test_a_partial_or_emptied_card_copy_never_falls_back_to_the_plan(self):
        both = ("tiktok", "youtube")
        self.assertEqual(self.copy_with(None, both)[0]["youtube"]["tags"], ["a"])  # no section on the card: the plan's copy
        self.assertEqual(self.copy_with(["TikTok", "Title: A", "Caption: B", "YouTube Shorts", "Title: Y",
                                         "Description: D", "Tags: a"], both)[1], [])
        for lines, want in ((["TikTok", "Title: A", "Caption: B"], "no youtube block"),  # one platform left out
                            (["TikTok", "Title: A", "Caption: B", "YouTube Shorts", "Title: Y", "Description: D"],
                             "for youtube leaves out tags"),  # a field removed
                            ([], "no tiktok block"),  # the section emptied
                            (["TikTok", "Title: A", "Caption: B", "Instagram", "Caption: x"], "copy for instagram")):
            got, why = self.copy_with(lines, both if "Instagram" not in lines else ("tiktok",))
            self.assertIsNone(got, lines)
            self.assertIn(want, " ".join(why))
        plan = {"copy": {"tiktok": {"title": "A"}}}  # the plan's own copy incomplete: never filled in from anywhere
        with mock.patch("notion_api.section_lines", lambda *a: None):
            got, why = publish.package_copy(self.w.cfg, plan, "x", ["tiktok"])
        self.assertIsNone(got)
        self.assertIn("tiktok text", why[0])

    def test_a_partial_plan_copy_is_still_compared_with_the_whole_card(self):
        card = ["TikTok", "Title: A", "Caption: B", "YouTube Shorts", "Title: Y", "Description: D", "Tags: a"]

        def with_plan(c):
            with mock.patch("notion_api.section_lines", lambda *a: card):
                return publish.package_copy(self.w.cfg, {"copy": c}, "x", ["tiktok", "youtube"])
        got, why = with_plan({"tiktok": {"title": "A"}})  # what the plan says agrees: the card's whole copy is the copy
        self.assertEqual(why, [])
        self.assertEqual((got["tiktok"]["text"], got["youtube"]["description"]), ("B", "D"))
        for c, want in (({"tiktok": {"title": "Other"}}, "for tiktok differs from the plan's copy in title"),
                        ({"youtube": {"description": "D "}}, "for youtube differs from the plan's copy in description"),
                        ({"youtube": {"tags": ["a", "b"]}}, "for youtube differs from the plan's copy in tags")):
            got, why = with_plan(c)
            self.assertIsNone(got, c)
            self.assertIn(want, " ".join(why))

    def test_the_card_copy_goes_into_the_package_exactly_as_typed(self):
        self.w.notion.write_under(self.pid, "Approved post copy", [
            "TikTok", "Title: Just Show Up", "Caption: The first set  is the whole trick. ", "", "Second paragraph.", "", "",
            "YouTube Shorts", "Title: How To Keep Going", "Description: Show up.", "", "", "Then do the first set.", "",
            "Tags: gym, habit"])
        self.w.notion.set(self.pid, "Publish time", SLOT)
        self.turn(self.publish)
        pk = self.row()[1]["package"]
        self.assertEqual(pk["copy"]["tiktok"]["text"], "The first set  is the whole trick. \n\nSecond paragraph.")
        self.assertEqual(pk["copy"]["youtube"]["description"], "Show up.\n\n\nThen do the first set.")
        self.assertEqual(pk["copy"]["youtube"]["tags"], ["gym", "habit"])
        self.sign(pk)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.turn(self.sync)  # read again from the card at every gate: the same exact text, so it goes out as typed
        self.assertEqual(self.row()[0], "scheduled")
        self.assertIn("The first set  is the whole trick. \n\nSecond paragraph.",
                      [p["text_exact"] for p in self.planner.posts.values()])

    def test_a_live_highlight_already_in_metricool_is_held_not_released_on_the_old_steps(self):
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        con.execute("insert into publish values (?, 'draft', 'x', ?)", (self.key, json.dumps({"metricool": {"tiktok": {"uuid": "u"}}})))
        self.assertEqual((logbook.packaged(self.w.cfg, con, self.key), logbook.legacy_live(self.w.cfg, con, self.key)),
                         (False, True))
        con.execute("delete from publish")
        self.assertTrue(logbook.packaged(self.w.cfg, con, self.key))
        self.w.cfg.pop("production_review")
        self.assertEqual(logbook.live_route(self.w.cfg, con, self.key), None)  # without the review: its own steps, as before
        con.close()


class Release(Post):
    def test_a_signed_package_is_released_once(self):
        self.signed()
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube"),
                                              ("schedule", "youtube")])
        self.assertEqual({(p["date"], p["draft"]) for p in self.planner.posts.values()}, {("2099-01-02T18:00:00", False)})
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.w.model.calls, [])
        self.planner.calls.clear()
        self.turn(self.publish, self.sync)
        self.turn(self.publish, self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls, self.w.notion.writes()), ([], [], []))

    def test_without_an_adapter_it_stops_with_the_reason_and_writes_nothing(self):
        self.signed()
        for adapter in (None, mock.Mock(deterministic=False), mock.Mock()):  # a model relay or a vague one isn't enough
            with mock.patch.object(release, "PLANNER", adapter):
                self.turn(self.sync)
            if adapter:
                self.assertEqual(adapter.method_calls, [])
        b = [r for r in self.log("Blocked") if "can't schedule it" in r["entry"]]
        self.assertEqual(len(b), 1)
        self.assertIn("no code-only access", b[0]["details"])
        self.assertEqual((self.w.model.calls, self.planner.calls, self.row()[0]), ([], [], "package"))

    def refused(self, want, **kw):
        """A check that fails before the first write: no planner write, no model, the reason on record."""
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(self.w.model.calls, [])
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertIn(want, "\n".join(r["details"] for r in self.w.outbox() if r.get("details")))

    def test_missing_authority(self):
        pk = self.packaged()
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.refused("no \"Founder sign-off\" section")
        self.sign({**pk, "version": 7})
        self.refused("doesn't match it exactly")

    def test_a_review_taken_back(self):
        self.signed()
        self.w.notion.set(self.pid, "Pre-edit review", "Changes requested")
        self.refused("is Changes requested, not Approved")

    def test_an_approval_line_removed_or_edited_by_someone_else(self):
        self.signed()
        self.w.notion.comments[self.pid].clear()  # the reviewer took their approval line back
        self.refused("v1 isn't approved for rendering: there is no \"Approve v1")
        self.w.notion.set(self.pid, "Pre-edit review", "Approved")  # the property alone is never enough
        self.refused("v1 isn't approved for rendering")
        self.w.approve(self.pid, user=tpc.OSE)  # the creator typing the reviewer's line
        self.refused("wasn't written by Dot's own Notion account")

    def test_another_version_on_the_card(self):
        self.signed()
        self.w.notion.set(self.pid, "Script version", "v2 · x")
        self.refused("the card is on script v2")

    def test_a_superseded_render(self):
        self.signed()
        self.put_meta(render={**self.row()[1]["render"], "superseded": "now"})
        self.refused("superseded")

    def test_another_time_on_the_card(self):
        self.signed()
        self.w.notion.set(self.pid, "Publish time", "2099-01-03T18:00:00.000-05:00")
        self.refused("but the package says 2099-01-02 18:00")

    def test_the_wrong_file(self):
        pk = self.signed()
        self.md5[pk["file"]] = "0" * 32
        self.refused("different bytes")
        self.md5.clear()
        self.ids[pk["file"]] = "E" * 30
        self.refused("Drive ID is EEE")
        self.ids.clear()
        out = self.w.cfg["out"] / pk["file"]
        out.write_bytes(b"edited afterwards")
        self.refused("isn't the package's")

    def test_a_tampered_record(self):
        pk = self.signed()
        self.put_meta(package={**pk, "slot": "2099-01-02T19:00"})
        self.refused("no intact package")

    def test_an_unreadable_planner(self):
        self.signed()
        self.planner.down = True
        self.refused("couldn't read the Metricool planner")

    def existing(self, **kw):
        pk = self.signed()
        want = release.expected(self.w.cfg, "tiktok", pk["copy"]["tiktok"])
        self.planner.add("u1", "tiktok", **{"sha": pk["sha256"], "text": want["text"], "title": want["title"], **kw})
        self.put_meta(per_network=True, metricool={"tiktok": {"uuid": "u1"}})

    def test_a_draft_that_is_already_published(self):
        self.existing(status="PUBLISHED")
        self.refused("already published")

    def test_a_draft_with_another_video(self):
        self.existing(sha="f" * 64)
        self.refused("not byte-identical")

    def test_a_draft_with_other_copy(self):
        self.existing(text="old words")
        self.refused("text isn't exactly the approved copy")

    def test_a_draft_someone_scheduled_for_another_time(self):
        self.existing(draft=False, date="2099-01-05T09:00:00")
        self.refused("nor queued at the approved time")

    def test_an_entry_that_is_gone(self):
        self.existing()
        self.planner.posts.clear()
        self.refused("not in the Metricool planner")

    def test_approval_taken_back_halfway_stops_the_rest_and_reverses_nothing(self):
        self.signed()

        def change():
            self.planner.after_schedule = None
            self.w.notion.set(self.pid, "Pre-edit review", "Changes requested")
        self.planner.after_schedule = change
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertEqual([p["draft"] for p in self.planner.posts.values()], [False])
        held = self.log("Held")[-1]
        self.assertIn("Partly scheduled", held["entry"])
        self.assertIn("tiktok", held["details"])
        self.assertIn("not Approved", held["details"])
        self.assertEqual(self.row()[0], "package")
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertIn("queued earlier and left as they are: tiktok", self.log("Held")[-1]["details"])
        self.w.notion.set(self.pid, "Pre-edit review", "Pending")  # the change request taken back; the approval line stands
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "youtube"), ("schedule", "youtube")])  # only what was missing
        self.assertEqual(self.row()[0], "scheduled")

    def test_a_change_right_after_the_last_schedule_is_partial_though_everything_reads_queued(self):
        self.signed()
        n = [0]

        def after():
            n[0] += 1
            if n[0] == 2:  # youtube's schedule, the last write
                self.w.notion.set(self.pid, "Publish decision", "Hold")
        self.planner.after_schedule = after
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube"),
                                              ("schedule", "youtube")])
        self.assertEqual([p["draft"] for p in self.planner.posts.values()], [False, False])  # nothing taken back
        held = self.log("Held")[-1]
        self.assertIn("Partly scheduled", held["entry"])
        self.assertIn("youtube: after queueing it, this no longer holds", held["details"])
        self.assertIn("Publish decision is Hold", held["details"])
        self.assertNotEqual(self.row()[0], "scheduled")

    def test_drive_drift_right_after_a_create_stops_before_its_schedule(self):
        pk = self.signed()
        real = self.planner.create

        def create(cfg, op, info, file):
            u = real(cfg, op, info, file)
            self.md5[pk["file"]] = "0" * 32
            return u
        self.planner.create = create
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertTrue(all(p["draft"] for p in self.planner.posts.values()))
        details = self.log("Held")[-1]["details"]
        self.assertIn("tiktok: after creating its draft, this no longer holds", details)
        self.assertIn("different bytes", details)

    def test_a_create_whose_answer_was_lost_makes_one_entry(self):
        self.signed()
        self.planner.lose.add("create")
        self.turn(self.sync)
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertIn("no answer", self.log("Held")[-1]["details"])
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.planner.posts), 2)

    def test_a_schedule_that_doesnt_stick_is_reported_as_it_is(self):
        self.signed()
        self.planner.sticks = False
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("doesn't read back as queued", self.log("Held")[-1]["details"])
        self.assertEqual(self.row()[0], "package")

    def test_a_planner_that_goes_away_after_a_write(self):
        self.signed()
        self.planner.after_schedule = lambda: setattr(self.planner, "down", True)
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("tiktok: not verified", self.log("Held")[-1]["details"])

    def test_spacing_rules_still_hold(self):
        self.signed()
        self.planner.add("other", "tiktok", "a" * 64, text="Show up", draft=False, date="2099-01-02T08:00:00")
        self.w.model.say["topics"] = lambda p: {"verdict": "similar", "why": "the same question"}
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], ["topics"]))
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))  # judged once
        q = [p for p in self.w.notion.rows(tpc.LOG_DB) if notion_api.prop(p, "Entry").startswith("Check spacing")]
        self.assertEqual(len(q), 1)
        self.w.notion.comment(q[0]["id"], sync.spacing_line(release.SPACING_MARK.search(notion_api.prop(q[0], "Details"))[1]))
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    def test_a_time_that_passed(self):
        self.fill()
        self.w.notion.set(self.pid, "Publish time", "2020-01-02T18:00:00.000-05:00")
        self.turn(self.publish)
        self.sign()
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.refused("has passed")
        self.assertTrue(self.log("Question")[-1]["entry"].startswith("Need a new Publish time"))

    def test_hold_after_it_was_queued_changes_nothing_by_itself(self):
        self.signed()
        self.turn(self.sync)
        self.planner.calls.clear()
        before = copy.deepcopy(self.planner.posts)
        self.w.notion.set(self.pid, "Publish decision", "Hold")
        self.turn(self.sync)
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls, self.planner.posts), ([], [], before))
        self.assertEqual(len([r for r in self.log("Blocked") if "after it was queued" in r["entry"]]), 1)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.turn(self.sync)
        self.assertEqual(len([r for r in self.log("Blocked") if "after it was queued" in r["entry"]]), 1)

    def test_hold_before_it_was_queued(self):
        self.packaged()
        self.w.notion.set(self.pid, "Publish decision", "Hold")
        self.turn(self.sync)
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertEqual(len([r for r in self.log("Held") if r["entry"].startswith("Hold:")]), 1)

    def test_revise_and_cleanup_leave_packages_alone(self):
        import revise
        self.signed()
        self.turn(self.sync)
        files = sorted(self.ready.iterdir())
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        con.execute("update publish set status = 'published'")
        con.commit()
        with mock.patch("sync.went_out", lambda *a: True):
            for _ in range(2):
                sync.clear_posted(self.w.cfg, con, {}, {})
        con.execute("update publish set status = 'draft'")
        con.commit()
        con.close()
        self.w.reset()
        with mock.patch("revise.pipeline", lambda n: self.w.cfg), \
                mock.patch("sys.argv", ["revise.py", "t", "--ready-dir", str(self.ready)]):
            revise.main()
        self.assertEqual((sorted(self.ready.iterdir()), self.w.notion.calls), (files, []))


class Authority(Post):
    """Whose words release a package (review finding 2) and when they are read (finding 3)."""

    def signoff(self, pk):
        return release.package_signoff(self.w.cfg, f"https://x/{self.pid}", pk, self.view())

    def test_only_the_creators_own_account_signs_off_and_authorizes(self):
        pk = self.packaged()
        self.sign(pk, user=tpc.DOT)  # the reviewer typing the creator's line
        self.assertIn("wasn't written by Ose's own Notion account", self.signoff(pk))
        self.w.notion.hide_authors = True  # Notion doesn't say who wrote it
        self.sign(pk)
        self.assertIn("wasn't written by Ose's own Notion account", self.signoff(pk))

    def test_a_line_edited_by_someone_else_no_longer_counts(self):
        pk = self.packaged()
        self.sign(pk)
        self.assertIsNone(self.signoff(pk))
        line = release.release_line(self.w.cfg, pk)
        self.w.notion.edit_line(self.pid, line, line, user=tpc.DOT)
        self.assertIn("release authorization line for this package wasn't written by Ose", self.signoff(pk))

    def test_no_configured_identity_never_signs_off(self):
        pk = self.packaged()
        self.sign(pk)
        self.w.cfg["production_review"]["identities"] = {"reviewer": DOT_ID}
        self.assertIn("no Notion account is set for Ose", self.signoff(pk))
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.refused_all("no Notion account is set for Ose")

    def test_a_sign_off_without_its_own_release_authorization_releases_nothing(self):
        pk = self.packaged()
        self.sign(pk, release_too=False)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.assertIn("no release authorization for this package", self.signoff(pk))
        self.refused_all("no release authorization")

    def test_lines_typed_before_the_package_was_posted_are_not_fresh(self):
        pk = self.packaged()
        self.sign(pk)
        head = next(b for b in self.w.notion.blocks[self.pid] if self.w.notion.text(b).startswith("Release package"))
        for b in self.w.notion.blocks[self.pid]:
            if self.w.notion.text(b) in (release.package_line(self.w.cfg, pk), release.release_line(self.w.cfg, pk)):
                b["created_time"] = "2026-01-01T00:00:00.000Z"
        self.assertLess("2026-01-01", head["created_time"])
        self.assertIn("written before this package was put on the card", self.signoff(pk))

    def refused_all(self, want):
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertIn(want, self.log("Held")[-1]["details"])

    def reads_then(self, after_n_reads, change):
        """Change something while the planner is being read (a slow read): the n-th read sees the old state, the
        write right after it must see the change."""
        n = [0]

        def on_read():
            n[0] += 1
            if n[0] == after_n_reads:
                change()
        self.planner.on_read = on_read

    def test_drive_drift_during_the_read_before_scheduling_stops_the_schedule(self):
        pk = self.signed()
        # reads: 1 preflight, 2 right before creating tiktok, 3 after creating it (read back), then the gate before
        # scheduling it
        self.reads_then(3, lambda: self.md5.__setitem__(pk["file"], "0" * 32))
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])  # created, never scheduled
        self.assertTrue(all(p["draft"] for p in self.planner.posts.values()))
        self.assertIn("different bytes", self.log("Held")[-1]["details"])
        self.assertEqual(len(self.planner.posts), 1)  # nothing taken back either

    def test_authority_taken_back_during_a_read_stops_the_next_create(self):
        self.signed()
        # read 4 is the read-back after scheduling tiktok: the card changes then, before youtube is created
        self.reads_then(4, lambda: self.w.notion.set(self.pid, "Publish decision", "Hold"))
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("Publish decision is Hold", self.log("Held")[-1]["details"])

    def test_the_local_file_changed_during_a_read_stops_the_write(self):
        pk = self.signed()
        out = self.w.cfg["out"] / pk["file"]
        self.reads_then(3, lambda: out.write_bytes(b"re-exported"))
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("isn't the package's", self.log("Held")[-1]["details"])


class Evidence(Post):
    """What the planner must affirmatively show before and after a write (finding 4)."""

    def entry(self, net="tiktok", **kw):
        pk = self.signed()
        c = pk["copy"][net]
        base = {"sha": pk["sha256"], "text": c.get("text") if net == "tiktok" else c.get("description"),
                "title": c.get("title"), "tags": c.get("tags")}
        self.planner.add(f"u-{net}", net, **{**base, **kw})
        self.put_meta(per_network=True, metricool={net: {"uuid": f"u-{net}"}})

    def refused(self, want):
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertIn(want, self.log("Held")[-1]["details"])

    def test_no_provider_status_or_an_unknown_one_is_not_unpublished(self):
        for status, want in (("", "provider status missing"), ("AWAITING_CONFIRMATION", "AWAITING_CONFIRMATION")):
            with self.subTest(status=status):
                self.entry(status=status)
                self.refused(want)

    def test_a_trailing_space_in_the_text_is_a_difference(self):
        pk = self.signed()
        self.planner.add("u-t", "tiktok", pk["sha256"], text=pk["copy"]["tiktok"]["text"] + " ",
                         title=pk["copy"]["tiktok"]["title"])
        self.put_meta(per_network=True, metricool={"tiktok": {"uuid": "u-t"}})
        self.refused("text isn't exactly the approved copy")

    def test_a_missing_title_or_text_is_unknown_not_equal(self):
        self.entry(title=None)
        self.refused("the planner doesn't show its title")
        self.planner.posts["u-tiktok"]["titles"]["tiktok"] = self.row()[1]["package"]["copy"]["tiktok"]["title"]
        self.planner.posts["u-tiktok"]["text_exact"] = None
        self.refused("the planner doesn't show its text")

    def test_youtube_tags_must_be_exactly_the_approved_ones(self):
        self.entry("youtube", tags=["gym"])
        self.refused("its tags aren't exactly the approved ones")
        self.planner.posts["u-youtube"]["tags"]["youtube"] = None
        self.refused("the planner doesn't show its tags")

    def test_a_draft_with_auto_publish_on_is_not_an_unpublished_draft(self):
        self.entry()
        self.planner.posts["u-tiktok"]["flags"]["autoPublish"] = True
        self.refused("neither an unpublished draft with auto-publish off")

    def test_flags_the_planner_doesnt_give_are_unknown_never_false(self):
        got = release.condense([{"uuid": "u", "providers": [{"network": "tiktok", "status": "PENDING"}]},
                                {"uuid": "v", "draft": "true", "autoPublish": 0},
                                {"uuid": "w", "draft": True, "autoPublish": False}])
        self.assertEqual([g["flags"] for g in got], [{"draft": None, "autoPublish": None}] * 2
                         + [{"draft": True, "autoPublish": False}])
        self.assertEqual([g["draft"] for g in got], [False, True, True])  # the older steps read them as before
        self.entry()
        for fl in ({"draft": None, "autoPublish": False}, {"draft": True, "autoPublish": None}, {}):
            self.planner.posts["u-tiktok"]["flags"] = fl
            self.refused("doesn't say whether it is a draft and whether it auto-publishes")

    def test_a_create_that_reads_back_different_stops_before_scheduling(self):
        self.signed()
        real = self.planner.create

        def sloppy(cfg, op, info, file):
            u = real(cfg, op, info, file)
            self.planner.posts[u]["text_exact"] = info["text"].strip() + "!"
            return u
        self.planner.create = sloppy
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("doesn't read back as an unpublished draft", self.log("Held")[-1]["details"])


class Spacing(Post):
    """A spacing answer counts for exactly the question it answers (finding 5)."""

    def setUp(self):
        super().setUp()
        self.signed()
        self.planner.add("other", "tiktok", "a" * 64, text="Show up", draft=False, date="2099-01-02T08:00:00")
        self.w.model.say["topics"] = lambda p: {"verdict": "similar", "why": "the same question"}
        self.turn(self.sync)

    def questions(self):
        return [p for p in self.w.notion.rows(tpc.LOG_DB) if notion_api.prop(p, "Entry").startswith("Check spacing")]

    def ok(self, q, user=tpc.DOT, text=None):
        """The reviewer's answer: exactly the line the question names, as a comment on its own row."""
        line = text or sync.spacing_line(release.SPACING_MARK.search(notion_api.prop(q, "Details"))[1])
        self.assertIn(f"\"{sync.spacing_line(release.SPACING_MARK.search(notion_api.prop(q, 'Details'))[1])}\"",
                      notion_api.prop(q, "Details"))  # the question says exactly what clears it
        return self.w.notion.comment(q["id"], line, user)

    def test_the_question_names_its_exact_package_and_neighbours(self):
        q = self.questions()
        self.assertEqual(len(q), 1)
        self.assertRegex(notion_api.prop(q[0], "Details"), r"\[spacing [0-9a-f]{24}\]")

    def test_an_unanswered_question_stays_open_and_costs_no_write(self):
        self.turn(self.sync)
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertEqual(notion_api.prop(self.questions()[0], "Status"), "Open")
        self.assertEqual(len(self.questions()), 1)

    def test_an_answer_from_someone_else_clears_nothing(self):
        self.ok(self.questions()[0], user=tpc.OSE)
        self.turn(self.sync)
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.calls, [])
        self.assertIn("wasn't written by Dot's own Notion account", notion_api.prop(self.questions()[0], "Reply"))

    def test_an_answer_whose_author_notion_doesnt_show_clears_nothing(self):
        self.w.notion.hide_authors = True
        self.ok(self.questions()[0])
        self.turn(self.sync)
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertIn("wasn't written by Dot's own Notion account", notion_api.prop(self.questions()[0], "Reply"))

    def test_a_reply_alone_or_words_that_only_contain_it_clear_nothing(self):
        q0 = self.questions()[0]
        line = sync.spacing_line(release.SPACING_MARK.search(notion_api.prop(q0, "Details"))[1])
        self.w.notion.set(q0["id"], "Reply", line)  # the exact words, but as the property: nobody can say who typed them
        self.turn(self.sync)
        self.assertEqual((notion_api.prop(q0, "Status"), self.row()[0]), ("Done", "package"))
        self.assertIn("has to be a comment on this row", notion_api.prop(q0, "Reply"))
        self.turn(self.sync)  # the next release attempt asks again, on a new row, about the same unchanged question
        q1 = self.questions()[-1]
        self.assertNotEqual(q1["id"], q0["id"])
        self.w.notion.comment(q1["id"], "Spacing OK? Please hold.")  # the reviewer's own, but not the command
        self.turn(self.sync)
        self.assertEqual((notion_api.prop(q1, "Status"), self.row()[0]), ("Open", "package"))
        self.w.notion.set(q1["id"], "Reply", "Spacing OK? Please hold.")
        self.w.notion.comment(q1["id"], line)  # the command, contradicted by the reply on the same row: not clear enough
        self.turn(self.sync)
        self.assertEqual((notion_api.prop(q1, "Status"), self.row()[0]), ("Done", "package"))
        self.assertIn("not exactly", notion_api.prop(q1, "Reply"))
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))

    def test_an_answer_naming_another_question_clears_nothing(self):
        self.ok(self.questions()[0], text="Spacing OK 0123456789ab")
        self.turn(self.sync)
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.calls, [])

    def test_an_answer_to_a_question_whose_neighbour_changed_is_stale(self):
        q = self.questions()[0]
        self.planner.posts["other"]["full_text"] = "Show up, a different post now"  # changed before the answer is used
        self.ok(q)
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertEqual(self.w.model.calls.count("topics"), 1)  # a changed neighbour is judged again, not reused
        new = [x for x in self.questions() if x["id"] != q["id"]]
        self.assertEqual(len(new), 1)  # and asked again, on its own row, with its own mark
        self.assertNotEqual(release.SPACING_MARK.search(notion_api.prop(new[0], "Details"))[1],
                            release.SPACING_MARK.search(notion_api.prop(q, "Details"))[1])
        self.ok(q)  # the old row answered again: still the old question
        self.w.notion.set(q["id"], "Status", "Open")
        self.turn(self.sync)
        self.assertIn("answers an earlier spacing question", notion_api.prop(q, "Reply"))
        self.assertNotEqual(self.row()[0], "scheduled")
        self.ok(new[0])
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    def test_a_moved_neighbour_is_a_new_question(self):
        q = self.questions()[0]
        self.planner.posts["other"]["date"] = "2099-01-02T09:00:00"  # still close, but not the post that was asked about
        self.ok(q)
        self.turn(self.sync)
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.questions()), 2)

    def test_the_package_and_each_neighbours_own_plan_are_part_of_the_question_and_verdict(self):
        from datetime import datetime
        pk, posts, asked = self.row()[1]["package"], self.planner.read(self.w.cfg), []

        def compare(cfg, n, a, b):
            asked.append(b)
            return {"verdict": "similar", "why": "x"}
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)  # never committed: rolled back on close
        meta = {}

        def check(p=pk):
            return release.package_spacing(self.w.cfg, con, self.key, p, set(), posts, datetime.fromisoformat(p["slot"]),
                                           meta, compare)["sig"]
        first = check()
        con.execute("insert into publish values ('n-ref', 'published', 'x', ?)",
                    (json.dumps({"metricool": {"tiktok": {"uuid": "other"}}}),))
        con.execute("insert into scripts (source_id, version, status, plan) values ('n-ref', 1, 'rendered', ?)",
                    (json.dumps({"title": "Show Up", "takeaway": "one"}),))
        second = check()  # the neighbour is production's: its approved plan is its topic now
        con.execute("update scripts set plan = ? where source_id = 'n-ref'", (json.dumps({"title": "Show Up", "takeaway": "two"}),))
        third = check()  # the same planner entry, another plan behind it
        self.assertEqual(check(), third)
        self.assertEqual(len({first, second, third}), 3)
        self.assertEqual(len(asked), 3)  # each topic judged once, never a verdict about another one
        self.assertIn("takeaway: two", asked[-1])
        other = check({**pk, "digest": "f" * 64})  # another package beside the same neighbour: its own question and verdict
        self.assertNotEqual(other, third)
        self.assertEqual(len(asked), 4)

    def test_the_reviewers_answer_to_this_question_releases_it(self):
        self.ok(self.questions()[0])
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.w.model.calls, [])  # the verdict was kept for this package and neighbour, not asked again


class Legacy(Post):
    """A live highlight already in Metricool from the old steps when the review was switched on (finding 1)."""

    def setUp(self):
        super().setUp()
        self.fill()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        con.execute("insert or replace into publish values (?, 'draft', 'x', ?)", (self.key, json.dumps(
            {"metricool": {"tiktok": {"uuid": "old-t"}}, "per_network": True, "networks": ["tiktok"],
             "swap_pending": {"output": "x.mp4"}})))
        con.commit()
        con.close()
        self.planner.add("old-t", "tiktok", "b" * 64, text="old", draft=True)

    def held(self):
        return [r for r in self.log("Blocked") if r["entry"].startswith("Live highlight held")]

    def test_it_is_held_with_one_blocker_and_nothing_on_the_old_steps_runs(self):
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        with mock.patch("revise.swap_into_metricool") as swap, mock.patch("release.release") as old_release, \
                mock.patch("sync.align_copy") as align, mock.patch("sync.set_schedule") as move:
            for _ in range(2):
                self.turn(self.publish, lambda: self.w.run_check(self.ready), self.sync)
            self.assertEqual((swap.call_count, old_release.call_count, align.call_count, move.call_count), (0, 0, 0, 0))
        self.assertEqual(len(self.held()), 1)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertFalse([c for c in self.shell if "link" in c], "nothing is shared by link")
        status, meta = self.row()
        self.assertEqual((status, meta.get("package")), ("draft", None))  # no package made over it

    def test_its_drafts_are_never_moved_or_cleaned_up(self):
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        posts = {"old-t": {"uuid": "old-t", "draft": True, "date": "2000-01-01T12:00:00", "networks": {"tiktok": {}}}}
        with mock.patch("sync.set_schedule") as move:
            sync.roll_placeholders(self.w.cfg, posts, {u: r for u, r in {"old-t": self.key}.items()
                                                       if logbook.live_route(self.w.cfg, con, r) is None})
        self.assertEqual(move.call_count, 0)
        con.execute("update publish set status = 'published'")
        con.commit()
        files = sorted(self.ready.iterdir())
        with mock.patch("sync.went_out", lambda *a: True):
            for _ in range(2):
                sync.clear_posted(self.w.cfg, con, {}, {})
        self.assertEqual(sorted(self.ready.iterdir()), files)
        con.close()

    def test_an_unrelated_profile_keeps_its_old_steps(self):
        self.w.cfg.pop("production_review")
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.assertIsNone(logbook.live_route(self.w.cfg, con, self.key))
        self.assertTrue(sync.planner_needed(self.w.cfg, con))
        con.close()


class IdlePlanner(Post):
    """The periodic planner read is a model call: an idle opted-in profile doesn't make it (finding 7)."""

    def test_no_planner_read_without_work_on_the_old_steps(self):
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.assertFalse(sync.planner_needed(self.w.cfg, con))  # a package reads the planner itself, by code, at release
        self.signed()
        self.assertFalse(sync.planner_needed(self.w.cfg, con))
        con.execute("insert into publish values ('src_other#c1', 'draft', 'x', ?)",
                    (json.dumps({"metricool": {"uuid": "u9"}}),))  # an ordinary post on the old steps
        self.assertTrue(sync.planner_needed(self.w.cfg, con))
        con.execute("update publish set status = 'published', meta = ? where source_id = 'src_other#c1'",
                    (json.dumps({"metricool": {"uuid": "u9"}, "ready_cleared": "x"}),))
        self.assertFalse(sync.planner_needed(self.w.cfg, con))
        con.close()

    def test_an_idle_sync_makes_no_model_call(self):
        reads = []
        with mock.patch("sync.metricool", side_effect=lambda cfg, con, snap: reads.append(1) or snap):
            with mock.patch("sys.argv", ["sync.py", "t", "--force"]):
                self.turn(sync.main)
        self.assertEqual((reads, self.w.model.calls), ([], []))
        self.assertTrue((self.w.cfg["data"] / ".sync-metricool").exists())  # stamped: the watcher doesn't retry every minute


class Titles(Post):
    """A title longer than its platform takes is never cut short: no package with it, nothing created or scheduled."""

    def fill_titles(self, tiktok, youtube):
        self.w.notion.write_under(self.pid, "Approved post copy", [
            "TikTok", f"Title: {tiktok}", "Caption: The first set is the whole trick.",
            "YouTube Shorts", f"Title: {youtube}", "Description: Show up and do the first set.", "Tags: gym, habit"])
        self.w.notion.set(self.pid, "Publish time", SLOT)

    def test_titles_at_the_limit_go_out_whole(self):
        tt, yt = "T" * 89 + "!", "Y" * 99 + "?"  # exactly 90 and 100 characters
        self.fill_titles(tt, yt)
        self.turn(self.publish)
        pk = self.row()[1]["package"]
        self.assertEqual((pk["copy"]["tiktok"]["title"], pk["copy"]["youtube"]["title"]), (tt, yt))
        self.sign(pk)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(sorted(p["titles"][next(iter(p["networks"]))] for p in self.planner.posts.values()), [tt, yt])

    def test_a_title_one_over_makes_no_package_and_asks_once(self):
        for tt, yt, want in (("T" * 91, "Y" * 100, "TikTok title is 91 characters, but TikTok takes at most 90"),
                             ("T" * 90, "Y" * 101, "YouTube Shorts title is 101 characters, but YouTube Shorts takes at "
                                                   "most 100")):
            with self.subTest(want=want):
                self.w.notion.blocks[self.pid] = [b for b in self.w.notion.blocks[self.pid]
                                                  if self.w.notion.text(b) != "Approved post copy"
                                                  and not self.w.notion.text(b).startswith(("TikTok", "YouTube", "Title:",
                                                                                            "Caption:", "Description:",
                                                                                            "Tags:"))]
                self.fill_titles(tt, yt)
                self.turn(self.publish)
                self.assertEqual(self.heads(), [])
                self.assertIn(want, self.log("Blocked")[-1]["details"])
                self.assertIn("never cuts approved copy", self.log("Blocked")[-1]["details"])
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))

    def test_a_package_with_a_long_title_already_made_writes_nothing(self):
        pk = self.signed()
        long = {**pk["copy"], "tiktok": {**pk["copy"]["tiktok"], "title": "T" * 91}}
        bad = release.make_package(self.w.cfg, pk["ref"], pk, pk["networks"], long, pk["slot"])  # intact, made before
        self.put_meta(package=bad)
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertIn("TikTok title is 91 characters", self.log("Held")[-1]["details"])
        self.assertNotEqual(self.row()[0], "scheduled")

    def test_the_card_copy_shortened_by_the_reviewer_is_another_package(self):
        self.fill_titles("T" * 91, "Y" * 10)
        self.turn(self.publish)
        self.assertEqual(self.heads(), [])
        self.w.notion.edit_line(self.pid, "Title: " + "T" * 91, "Title: " + "T" * 90)
        self.turn(self.publish)
        self.assertEqual(len(self.heads()), 1)
        self.assertEqual(self.row()[1]["package"]["copy"]["tiktok"]["title"], "T" * 90)

    def test_build_info_refuses_for_a_package_and_cuts_as_before_otherwise(self):
        caps = {"tiktok": {"title": "T" * 95, "text": "x"}}
        when = __import__("datetime").datetime(2099, 1, 2, 12)
        self.assertEqual(publish.build_info({}, caps, "", when, "UTC")["tiktokData"]["title"], "T" * 90)  # older steps
        self.assertEqual(publish.build_info({}, {"youtube": {"title": "Y" * 120}}, "", when, "UTC")["youtubeData"]["title"],
                         "Y" * 100)
        with self.assertRaisesRegex(ValueError, "TikTok title is 95 characters"):
            publish.build_info({}, caps, "", when, "UTC", exact=True)
        self.assertEqual(publish.build_info({}, {"tiktok": {"title": "T" * 90}}, "", when, "UTC", exact=True)["tiktokData"]
                         ["title"], "T" * 90)
        self.assertEqual(publish.title_problems({"tiktok": {"title": "T" * 89 + " "}, "youtube": {"title": " " * 100},
                                                 "instagram": {"title": "I" * 500}}), [])  # spaces count, as typed
        self.assertEqual(publish.copy_problems({}, {"tiktok": {"title": "T" * 200, "text": "x"}}), [])  # unchanged rules


class Display(Post):
    """The package on the card must be exactly what production posted before any sign-off counts (package finding 2)."""

    def setUp(self):
        super().setUp()
        self.pk = self.signed()
        self.bl = self.w.notion.blocks[self.pid]

    def block(self, start, kind=None) -> dict:
        return next(b for b in self.bl if self.w.notion.text(b).startswith(start) and (kind is None or b["type"] == kind))

    def put(self, at_block, kids, after=True):
        """Blocks a person adds right before or after one already on the card."""
        new = self.w.notion.append(self.pid, kids, tpc.DOT)
        del self.bl[-len(new):]
        i = self.bl.index(at_block) + (1 if after else 0)
        self.bl[i:i] = new
        return new

    def refused(self, want):
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertNotEqual(self.row()[0], "scheduled")
        self.assertIn(want, self.log("Held")[-1]["details"])
        self.assertIn("No sign-off counts while the card shows anything other than the package production posted",
                      self.log("Held")[-1]["details"])

    def set_rich(self, b, items):
        b[b["type"]]["rich_text"] = items

    def test_the_package_as_posted_releases(self):
        self.assertIsNone(release.package_signoff(self.w.cfg, f"https://x/{self.pid}", self.pk, self.view()))
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    def test_altered_copy(self):
        b = self.block("Text: The first set is the whole trick.", "quote")
        self.set_rich(b, tpc.rich(self.w.notion.text(b).replace("whole trick", "hole trick")))
        self.refused("has been changed or removed on the card")

    def test_a_space_added_to_the_copy_is_a_change(self):
        b = self.block("Title: How To Keep Going", "quote")
        self.set_rich(b, tpc.rich(self.w.notion.text(b) + " "))
        self.refused("has been changed or removed on the card")

    def test_a_preview_that_links_elsewhere(self):
        b = self.block("Private preview")
        t = self.w.notion.text(b)
        self.set_rich(b, [{"type": "text", "plain_text": t, "href": "https://example.com/other",
                           "text": {"content": t, "link": {"url": "https://example.com/other"}}}])
        self.refused("it links to https://example.com/other")

    def test_the_preview_linked_to_itself_is_still_the_package(self):
        b = self.block("Private preview")
        head, link = self.w.notion.text(b).split(self.pk["link"])[0], self.pk["link"]
        self.set_rich(b, tpc.rich(head) + [{"type": "text", "plain_text": link, "href": link,
                                            "text": {"content": link, "link": {"url": link}}}])
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    def test_the_preview_text_linked_to_its_own_address_but_shown_as_other_words(self):
        b = self.block("Private preview")
        link = self.pk["link"]
        self.set_rich(b, [{"type": "text", "plain_text": self.w.notion.text(b), "href": link,
                           "text": {"content": self.w.notion.text(b), "link": {"url": link}}}])
        self.refused("it links to")

    def test_a_mention_in_a_package_block(self):
        b = self.block("File:")
        self.set_rich(b, b[b["type"]]["rich_text"] + [{"type": "mention", "plain_text": "",
                                                       "mention": {"type": "page", "page": {"id": "x"}}}])
        self.refused("it holds a mention")

    def test_another_file_identity(self):
        b = self.block("File:")
        self.set_rich(b, tpc.rich(self.w.notion.text(b).replace(self.pk["sha256"], "0" * 64)))
        self.refused("has been changed or removed on the card")

    def test_another_time_shown(self):
        b = self.block("Goes out:")
        self.set_rich(b, tpc.rich(self.w.notion.text(b).replace("06:00 PM", "07:00 PM")))
        self.refused("has been changed or removed on the card")

    def test_a_removed_block(self):
        self.bl.remove(self.block("Tags: gym, habit", "quote"))
        self.refused("has been changed or removed on the card")

    def test_removed_heading(self):
        self.bl.remove(self.block("Release package v1", "heading_1"))
        self.refused("its heading is missing")

    def test_a_duplicate_heading_anywhere(self):
        self.w.notion.append(self.pid, [{"type": "heading_3", "heading_3": {"rich_text": tpc.rich(
            f"Release package v1 · {self.pk['digest'][:12]}")}}], tpc.DOT)
        self.refused("is on the card 2 times")

    def test_a_block_put_inside_the_package(self):
        self.put(self.block("Title: Just Show Up", "quote"),
                 [{"type": "quote", "quote": {"rich_text": tpc.rich("Text: buy my program")}}])
        self.refused("has been changed or removed on the card")

    def test_a_block_put_at_the_end_of_the_package(self):
        self.put(self.block(release.release_line(self.w.cfg, self.pk), "quote"),
                 [{"type": "paragraph", "paragraph": {"rich_text": tpc.rich("Also tag the brand")}}])
        self.refused("something was added at the end of the package")

    def test_something_nested_inside_a_package_block(self):
        b = self.block("Text: The first set is the whole trick.", "quote")
        self.w.notion.append(b["id"], [{"type": "paragraph", "paragraph": {"rich_text": tpc.rich("hidden")}}], tpc.DOT)
        b["has_children"] = True
        self.refused("has something added inside it")

    def test_a_copy_section_repeated_after_the_package(self):
        self.w.notion.append(self.pid, [{"type": "heading_3", "heading_3": {"rich_text": tpc.rich("Copy for TikTok, as approved")}},
                                        {"type": "quote", "quote": {"rich_text": tpc.rich("Title: Something Else")}}], tpc.DOT)
        self.refused("is on the card twice, right after it")
        self.bl[:] = self.bl[:-2]
        self.w.notion.append(self.pid, [{"type": "heading_2", "heading_2": {"rich_text": tpc.rich("Notes")}},
                                        {"type": "quote", "quote": {"rich_text": tpc.rich(
                                            "Title: " + self.pk["copy"]["tiktok"]["title"])}}], tpc.DOT)
        self.refused("is on the card twice, right after it")

    def test_unrelated_sections_and_older_packages_are_left_alone(self):
        self.w.notion.append(self.pid, [
            {"type": "heading_2", "heading_2": {"rich_text": tpc.rich("Notes")}},
            {"type": "paragraph", "paragraph": {"rich_text": tpc.rich("Lighting was fine. https://example.com")}},
            {"type": "heading_1", "heading_1": {"rich_text": tpc.rich("Release package v0 · 0123456789ab")}},
            {"type": "quote", "quote": {"rich_text": tpc.rich("Title: Just Show Up")}},
            {"type": "heading_1", "heading_1": {"rich_text": tpc.rich("Anything else")}},
            {"type": "quote", "quote": {"rich_text": tpc.rich("Text: The first set is the whole trick.")}}], tpc.DOT)
        self.put(self.block("Approved post copy"), [{"type": "paragraph", "paragraph": {"rich_text": tpc.rich("Draft idea")}}],
                 after=False)
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    def test_no_view_on_record(self):
        m = self.row()[1]
        m.pop("package_view")
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        con.execute("update publish set meta = ? where source_id = ?", (json.dumps(m), self.key))
        con.commit()
        con.close()
        self.refused("how this package was shown on the card isn't on record")

    def test_a_change_to_the_package_mid_release_stops_the_rest(self):
        real = self.planner.schedule

        def schedule(cfg, uuid, when):
            real(cfg, uuid, when)
            b = self.block("Description: Show up and do the first set.", "quote")  # youtube's, before its create
            self.set_rich(b, tpc.rich("Description: Something else."))
        self.planner.schedule = schedule
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        held = self.log("Held")[-1]
        self.assertIn("Partly scheduled", held["entry"])
        self.assertIn("tiktok: after queueing it, this no longer holds", held["details"])
        self.assertIn("has been changed or removed on the card", held["details"])
        self.assertEqual([p["draft"] for p in self.planner.posts.values()], [False])  # nothing taken back


class Refresh(Post):
    """The planner is read again and spacing compared right before each create, the second platform's too (package
    finding 3). Reads: 1 preflight; per platform 1 before its create, 1 after it, 1 after its schedule; 1 at the end."""

    def setUp(self):
        super().setUp()
        self.signed()
        self.reads = 0

    def at_read(self, n, change):
        def on_read():
            self.reads += 1
            if self.reads == n:
                change()
        self.planner.on_read = on_read

    def near(self, net, date="2099-01-02T17:00:00", uuid="near"):
        self.planner.add(uuid, net, "a" * 64, text="Show up", title="Show up", draft=False, date=date)

    def stopped_after_tiktok(self, want):
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        held = self.log("Held")[-1]
        self.assertIn("Partly scheduled", held["entry"])
        self.assertIn(want, held["details"])
        self.assertEqual(self.row()[0], "package")
        own = [p for p in self.planner.posts.values() if p["uuid"] != "near"]
        self.assertEqual([(next(iter(p["networks"])), p["draft"]) for p in own], [("tiktok", False)])  # left as it is

    def test_a_clean_release_reads_the_planner_before_each_create(self):
        self.at_read(0, lambda: None)
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual((self.reads, self.w.model.calls), (8, []))

    def test_a_neighbour_that_appears_before_the_second_create_stops_it(self):
        self.at_read(5, lambda: self.near("youtube"))  # read 5: right before youtube's create
        self.turn(self.sync)
        self.stopped_after_tiktok("youtube: the posts around this time changed while production was releasing it, so "
                                  "its draft isn't created")
        self.assertEqual(self.w.model.calls, [])  # a change is a stop, not a new verdict in the middle of a release

    def test_a_neighbour_that_appears_before_the_first_create_stops_everything(self):
        self.at_read(2, lambda: self.near("tiktok"))
        self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.w.model.calls), ([], []))
        self.assertIn("tiktok: the posts around this time changed", self.log("Held")[-1]["details"])
        self.assertEqual(self.planner.ops, {})

    def test_a_cleared_neighbour_that_moves_before_the_second_create_stops_it(self):
        self.near("youtube", date="2099-01-02T16:00:00")
        self.w.model.say["topics"] = lambda p: {"verdict": "similar", "why": "the same question"}
        self.turn(self.sync)
        q = [p for p in self.w.notion.rows(tpc.LOG_DB) if notion_api.prop(p, "Entry").startswith("Check spacing")]
        self.w.notion.comment(q[0]["id"], sync.spacing_line(release.SPACING_MARK.search(notion_api.prop(q[0], "Details"))[1]))
        self.reads = 0
        self.at_read(5, lambda: self.planner.posts["near"].update(date="2099-01-02T17:30:00"))
        self.turn(self.sync)
        self.stopped_after_tiktok("youtube: the posts around this time changed")
        self.assertEqual(self.w.model.calls, [])

    def test_an_unreadable_planner_before_the_second_create_stops_it(self):
        self.at_read(5, lambda: setattr(self.planner, "down", True))
        self.turn(self.sync)
        self.assertIn("youtube: couldn't read the Metricool planner right before creating its draft",
                      self.log("Held")[-1]["details"])
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])

    def test_a_planner_that_answers_nonsense_is_unreadable(self):
        real = self.planner.read

        def read(cfg):
            self.reads += 1
            return ["not", "a", "planner"] if self.reads == 5 else real(cfg)
        self.planner.read = read
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("youtube: couldn't read the Metricool planner right before creating its draft",
                      self.log("Held")[-1]["details"])

    def test_authority_taken_back_during_the_read_before_the_second_create(self):
        self.at_read(5, lambda: self.w.notion.set(self.pid, "Publish decision", "Hold"))  # a slow read; the gate follows it
        self.turn(self.sync)
        self.stopped_after_tiktok("Publish decision is Hold")

    def test_drive_drift_during_the_read_before_the_first_create_creates_nothing(self):
        pk = self.row()[1]["package"]
        self.at_read(2, lambda: self.md5.__setitem__(pk["file"], "0" * 32))
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertIn("different bytes", self.log("Held")[-1]["details"])

    def snapshot_at(self, n, make):
        """Read n answers make(what the planner holds) instead, once; the planner itself is left as it is."""
        real = self.planner.read

        def read(cfg):
            self.reads += 1
            got = real(cfg)
            return make(got) if self.reads == n else got
        self.planner.read = read

    def own(self, net) -> str:
        return next(u for u, p in self.planner.posts.items() if u != "near" and next(iter(p["networks"])) == net)

    def test_an_empty_planner_before_the_second_create_stops_it(self):
        self.snapshot_at(5, lambda got: {})  # read 5: right before youtube's create, after tiktok was queued
        self.turn(self.sync)
        self.stopped_after_tiktok("youtube: in the planner read right before creating its draft, tiktok's entry "
                                  f"{self.own('tiktok')}, verified as queued at the approved time, no longer holds (not in "
                                  "the Metricool planner)")
        self.assertEqual(list(self.planner.ops), [release.common.digest([self.row()[1]["package"]["digest"], "tiktok"], 24)])
        self.assertEqual(self.w.model.calls, [])

    def test_an_earlier_entry_altered_before_the_second_create_stops_it(self):
        self.at_read(5, lambda: self.planner.posts[self.own("tiktok")].update(text_exact="Edited in the planner"))
        self.turn(self.sync)
        self.stopped_after_tiktok("tiktok's entry")
        self.assertIn("its text isn't exactly the approved copy", self.log("Held")[-1]["details"])
        self.assertEqual(self.planner.posts[self.own("tiktok")]["text_exact"], "Edited in the planner")  # left as it is

    def test_an_earlier_entry_taken_back_to_a_draft_before_the_second_create_stops_it(self):
        self.at_read(5, lambda: self.planner.posts[self.own("tiktok")].update(
            draft=True, autoPublish=False, flags={"draft": True, "autoPublish": False}))
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("tiktok's entry", self.log("Held")[-1]["details"])
        self.assertIn("verified as queued at the approved time, has changed", self.log("Held")[-1]["details"])
        self.assertEqual(self.row()[0], "package")

    def test_an_earlier_entry_missing_before_the_second_schedule_stops_it(self):
        self.snapshot_at(6, lambda got: {u: p for u, p in got.items() if not u.startswith("u-tiktok")})  # youtube's readback
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube")])
        held = self.log("Held")[-1]
        self.assertIn("Partly scheduled", held["entry"])
        self.assertIn("youtube: in the planner read right before scheduling it, tiktok's entry", held["details"])
        self.assertEqual(sorted((next(iter(p["networks"])), p["draft"]) for p in self.planner.posts.values()),
                         [("tiktok", False), ("youtube", True)])  # nothing taken back

    def test_an_empty_planner_before_the_second_create_on_a_retry_stops_it(self):
        self.at_read(5, lambda: setattr(self.planner, "down", True))
        self.turn(self.sync)
        self.planner.down, self.planner.on_read = False, None
        self.planner.calls.clear()
        self.reads = 0
        self.snapshot_at(2, lambda got: {})  # the retry: tiktok verified queued at read 1, then gone at read 2
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertIn("youtube: in the planner read right before creating its draft, tiktok's entry",
                      self.log("Held")[-1]["details"])
        self.assertEqual(self.row()[0], "package")

    def test_an_empty_first_planner_is_still_released(self):
        self.assertEqual(self.planner.posts, {})
        self.at_read(0, lambda: None)
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube"),
                                              ("schedule", "youtube")])

    def test_after_a_stop_the_next_run_finishes_only_what_is_missing(self):
        self.at_read(5, lambda: setattr(self.planner, "down", True))
        self.turn(self.sync)
        self.planner.down, self.planner.on_read = False, None
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "youtube"), ("schedule", "youtube")])
        self.assertEqual(self.row()[0], "scheduled")


class CopyExact(unittest.TestCase):
    """A release package's copy is read exactly as typed; the older parser stays as it was."""

    def test_spaces_line_breaks_and_blank_lines_are_kept(self):
        got = release.card_copy_exact(["TikTok", "Title:  Two  spaces ", "Caption:", "First line ", "", "", "Third", "", "",
                                       "YouTube Shorts:", "Description: D", "line two", "Tags:  gym ,habit, ", "",
                                       "Instagram", "Text: x"])
        self.assertEqual(got, {"tiktok": {"title": "Two  spaces ", "text": "First line \n\n\nThird"},
                               "youtube": {"description": "D\nline two", "tags": ["gym", "habit"]},
                               "instagram": {"text": "x"}})

    def test_the_older_parser_is_unchanged(self):
        lines = ["TikTok", "Title: A ", "Caption: B", "", "C"]
        self.assertNotEqual(release.card_copy(lines), release.card_copy_exact(lines))
        self.assertEqual(release.card_copy_exact(lines)["tiktok"], {"title": "A ", "text": "B\n\nC"})


class Slots(unittest.TestCase):
    CFG = {"metricool": {"timezone": "America/New_York"}}

    def why(self, raw):
        return release.slot_problem(self.CFG, raw)

    def test_one_exact_moment(self):
        self.assertIsNone(self.why(SLOT))
        self.assertIsNone(self.why("2099-07-02T18:00:00"))
        self.assertIn("no Publish time", self.why(None))
        self.assertIn("no time of day", self.why("2099-01-02"))

    def test_the_hour_that_is_skipped(self):
        self.assertIn("doesn't exist", self.why("2026-03-08T02:30:00"))
        self.assertIsNone(self.why("2026-03-08T07:30:00.000Z"))  # 3:30 AM EDT, a real moment
        self.assertIsNone(self.why("2026-03-08T03:00:00"))

    def test_the_hour_that_comes_twice(self):
        for raw in ("2026-11-01T01:30:00", "2026-11-01T05:30:00.000Z", "2026-11-01T06:30:00.000Z"):
            self.assertIn("happens twice", self.why(raw))
        self.assertIsNone(self.why("2026-11-01T02:00:00"))


if __name__ == "__main__":
    unittest.main()
