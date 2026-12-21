"""Release packages for live highlights: one per finished render, signed off as exactly that package, released only through
a planner adapter that declares the whole contract (release.PLANNER_CONTRACT: complete reads, private exact bytes,
idempotent creates with an authoritative operation lookup, a schedule conditional on the exact verified snapshot), with
every authority read again before each write and each write claimed durably before it is sent. The adapter here is an
in-memory contract; no real one is installed, and without one nothing goes out. Package writes are off by default: these
fixtures opt in explicitly (make_ready) with a synthetic profile that passes the real readiness check. Offline only."""
import contextlib
import copy
import hashlib
import io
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
    """The adapter contract (release.PLANNER_CONTRACT), in memory: complete reads of one brand in its timezone, each entry
    with a version and the hash of the bytes it holds; creates that take the file's bytes (never a link) and never make
    a second entry for one operation; an authoritative lookup by operation; and a schedule applied only to the exact
    version verified. lose: the answer to the next "create" or "schedule" is lost after it took effect."""
    contract = release.PLANNER_CONTRACT
    deterministic = True
    guarantees = release.PLANNER_GUARANTEES

    def __init__(self):
        self.posts, self.ops, self.calls, self.shas, self.lookups = {}, {}, [], {}, []
        self.sent = []  # every create and schedule request, by its operation: ("create", op) / ("schedule", uuid, version)
        self.after_schedule = self.on_read = None
        self.lose, self.sticks, self.down = set(), True, False

    def add(self, uuid, net, sha, text="", title=None, draft=True, date="2099-02-01T12:00:00", status="PENDING", tags=None):
        """An entry as condense() gives it, text and tags exactly as the planner holds them."""
        url = f"https://static.metricool.com/{uuid}.mp4"
        self.shas[url] = sha
        self.posts[uuid] = {"uuid": uuid, "networks": {net: {"status": status}}, "media": url, "media_all": [url], "draft": draft,
                            "autoPublish": not draft, "date": date, "full_text": text, "text_exact": text, "title": title,
                            "titles": {net: title}, "tags": {"youtube": tags if net == "youtube" else None},
                            "flags": {"draft": draft, "autoPublish": not draft}, "media_sha256": sha}

    @staticmethod
    def version(p) -> str:
        """The entry's revision: it changes whenever anything in it changes."""
        return common.digest({k: v for k, v in p.items() if k != "version"}, 16)

    def snapshot(self, cfg) -> dict:
        ents = copy.deepcopy(self.posts)
        for p in ents.values():
            p["version"] = self.version(p)
        return {"contract": release.PLANNER_CONTRACT, "complete": True, "brand": cfg["metricool"]["brand_id"],
                "timezone": release.tz_of(cfg), "entries": ents}

    def read(self, cfg):
        if self.on_read:
            self.on_read()
        return None if self.down else self.snapshot(cfg)

    def create(self, cfg, op, info, media):
        net = info["providers"][0]["network"]
        self.calls.append(("create", net))
        self.sent.append(("create", op))
        assert info["draft"] and not info["autoPublish"] and info["media"] == []  # no link: the bytes come with it
        if op not in self.ops:
            data = Path(media["path"]).read_bytes()
            assert (hashlib.sha256(data).hexdigest(), len(data)) == (media["sha256"], media["size"])
            self.ops[op] = f"u-{net}-{len(self.ops)}"
            self.add(self.ops[op], net, hashlib.sha256(data).hexdigest(), info["text"],
                     (info.get("tiktokData") or info.get("youtubeData") or {}).get("title"),
                     tags=(info.get("youtubeData") or {}).get("tags"))
        if "create" in self.lose:
            self.lose.remove("create")
            raise TimeoutError("no answer")
        return {"op": op, "uuid": self.ops[op]}

    def lookup(self, cfg, op):
        self.lookups.append(op)
        return {"op": op, "authoritative": True, "uuids": [self.ops[op]] if op in self.ops else []}

    def schedule(self, cfg, uuid, when, expected):
        cur = self.posts.get(uuid)
        self.calls.append(("schedule", next(iter(cur["networks"])) if cur else None))
        self.sent.append(("schedule", uuid, expected["version"]))
        if not cur or self.version(cur) != expected["version"] or cur["flags"]["draft"] is not True:
            return {"uuid": uuid, "result": "stale"}  # not the snapshot verified: nothing is changed
        if self.sticks:
            cur.update(draft=False, autoPublish=True, date=f"{when:%Y-%m-%dT%H:%M:%S}",
                       flags={"draft": False, "autoPublish": True})
        if self.after_schedule:
            self.after_schedule()
        if "schedule" in self.lose:
            self.lose.remove("schedule")
            raise TimeoutError("no answer")
        return {"uuid": uuid, "result": "applied"}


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

    def test_a_default_package_is_unchanged_by_the_delegated_option(self):
        pk = self.packaged()  # no delegated_final_signoff: the creator's own lines, the package as it always was
        self.assertNotIn("signoff", pk)
        self.assertEqual(pk["digest"], common.digest({k: v for k, v in pk.items() if k != "digest"}))
        self.assertTrue(release.package_line(self.w.cfg, pk).startswith(f"Ose approved render v{pk['version']} · "))
        self.assertEqual(release.release_line(self.w.cfg, pk), f"Ose authorizes release of package {pk['digest'][:12]}")
        self.assertIn("from their own Notion account", "\n".join(self.w.notion.lines(self.pid)))
        self.w.cfg["production_review"]["delegated_final_signoff"] = False  # set but off: still the default
        self.turn(self.publish)
        self.assertEqual(self.row()[1]["package"], pk)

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
        self.assertEqual(len(b), 2)  # once per reason: none installed, then one that doesn't declare the contract
        self.assertTrue(all("no code-only access" in r["details"] for r in b))
        self.assertIn("no planner adapter is installed", b[0]["details"])
        self.assertIn(f"doesn't declare the planner contract {release.PLANNER_CONTRACT}", b[1]["details"])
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

        def create(cfg, op, info, media):
            u = real(cfg, op, info, media)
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
        pk = self.signed()
        self.planner.lose.add("create")
        self.turn(self.sync)  # the planner's own record of the operation names the draft: it goes on from there
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.planner.posts), 2)
        self.assertEqual(self.planner.lookups, [common.digest([pk["digest"], "tiktok"], 24)])
        self.assertEqual([c for c in self.planner.calls if c[0] == "create"], [("create", "tiktok"), ("create", "youtube")])
        self.assertEqual(self.row()[1]["package_report"]["networks"]["tiktok"]["confirmed"],
                         ["draft_found_by_operation", "draft_verified", "schedule_applied", "queued_verified"])

    def test_a_schedule_that_doesnt_stick_is_reported_as_it_is(self):
        self.signed()
        self.planner.sticks = False  # the planner says "applied", but a fresh read shows a draft
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        details = self.log("Held")[-1]["details"]
        self.assertIn("tiktok: held for a person to check: the planner said it scheduled it, but a fresh read doesn't "
                      "show it queued at the approved time", details)
        self.assertEqual(self.row()[0], "package")
        self.planner.calls.clear()
        self.turn(self.sync)  # never a second schedule for it, and nothing else is written meanwhile
        self.assertEqual(self.planner.calls, [])
        self.assertEqual(self.row()[1]["package_report"]["networks"]["tiktok"]["next_step"], "human_check")

    def test_a_planner_that_goes_away_after_a_write(self):
        self.signed()
        self.planner.after_schedule = lambda: setattr(self.planner, "down", True)
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        details = self.log("Held")[-1]["details"]
        self.assertIn("tiktok: held for a person to check", details)
        self.assertIn("(couldn't be read back)", details)
        self.assertIn("tiktok: unknown", details)
        self.planner.down = False
        self.planner.after_schedule = None
        self.planner.calls.clear()
        self.turn(self.sync)  # the fresh read now shows it queued: settled without a second schedule, youtube goes on
        self.assertEqual(self.planner.calls, [("create", "youtube"), ("schedule", "youtube")])
        self.assertEqual(self.row()[0], "scheduled")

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

        def sloppy(cfg, op, info, media):
            u = real(cfg, op, info, media)
            self.planner.posts[u["uuid"]]["text_exact"] = info["text"].strip() + "!"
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
        pk, posts, asked = self.row()[1]["package"], self.planner.read(self.w.cfg)["entries"], []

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

        def schedule(cfg, uuid, when, expected):
            got = real(cfg, uuid, when, expected)
            b = self.block("Description: Show up and do the first set.", "quote")  # youtube's, before its create
            self.set_rich(b, tpc.rich("Description: Something else."))
            return got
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
            return {**got, "entries": make(got["entries"])} if self.reads == n and got else got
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


# ---------- OF-004 revision 2: the planner contract and the guards inside release_package ----------

SECRET = "SYNTHETIC-PLANNER-SECRET"  # in every error an adapter raises and in the brand: it must never be repeated


class Crash(BaseException):
    """The process dies in the middle of a request (not an Exception: nothing in production catches it)."""


def never(*_a, **_k):
    raise AssertionError("the adapter was called")


class Contract(unittest.TestCase):
    """contract_problem: only the adapter's declarations count, looked at statically, and nothing of it runs."""

    def adapter(self, drop=(), **over):
        attrs = {"contract": release.PLANNER_CONTRACT, "deterministic": True, "guarantees": release.PLANNER_GUARANTEES,
                 **{m: never for m in release.PLANNER_CALLS}, **over}
        for k in drop:
            attrs.pop(k)
        return type("Adapter", (), attrs)()

    def test_the_full_contract_passes(self):
        self.assertIsNone(release.contract_problem(self.adapter()))
        self.assertIsNone(release.contract_problem(Planner()))

    def test_nothing_is_installed_and_no_capability_is_assumed(self):
        self.assertIsNone(release.PLANNER)
        self.assertEqual(release.contract_problem(release.PLANNER), "no planner adapter is installed")

    def test_deterministic_alone_or_a_vague_object_is_not_enough(self):
        relay = type("Relay", (), {"deterministic": True, "read": never, "create": never, "schedule": never})()
        for a in (mock.Mock(), mock.Mock(deterministic=True), mock.MagicMock(deterministic=True), relay, object()):
            with self.subTest(a=a):
                self.assertIn(f"doesn't declare the planner contract {release.PLANNER_CONTRACT}",
                              release.contract_problem(a))
                if isinstance(a, mock.Mock):
                    self.assertEqual(a.method_calls, [])

    def test_each_guarantee_is_required(self):
        for g in sorted(release.PLANNER_GUARANTEES):
            with self.subTest(g):
                self.assertEqual(release.contract_problem(self.adapter(guarantees=release.PLANNER_GUARANTEES - {g})),
                                 f"the adapter doesn't guarantee {g}")

    def test_malformed_declarations(self):
        cases = {
            "an older contract": ({"contract": "osefit.planner-adapter/1"}, "doesn't declare the planner contract"),
            "contract as bytes": ({"contract": release.PLANNER_CONTRACT.encode()}, "doesn't declare the planner contract"),
            "contract as a str subclass": ({"contract": type("S", (str,), {})(release.PLANNER_CONTRACT)},
                                           "doesn't declare the planner contract"),
            "deterministic 1": ({"deterministic": 1}, "doesn't declare itself deterministic"),
            "deterministic text": ({"deterministic": "true"}, "doesn't declare itself deterministic"),
            "guarantees as text": ({"guarantees": "complete_reads"}, "aren't a set of names"),
            "guarantees as a mapping": ({"guarantees": dict.fromkeys(release.PLANNER_GUARANTEES, True)},
                                        "aren't a set of names"),
            "a guarantee that isn't text": ({"guarantees": [*release.PLANNER_GUARANTEES, 1]}, "aren't a set of names"),
            "an unknown guarantee": ({"guarantees": release.PLANNER_GUARANTEES | {"fast"}}, "doesn't define"),
            "a call that isn't callable": ({"lookup": "lookup"}, "lookup isn't callable"),
        }
        for name, (over, want) in cases.items():
            with self.subTest(name):
                self.assertIn(want, release.contract_problem(self.adapter(**over)))
        for k in ("contract", "deterministic", "guarantees", *release.PLANNER_CALLS):
            with self.subTest(missing=k):
                self.assertIsNotNone(release.contract_problem(self.adapter(drop=(k,))))

    def test_declarations_are_never_run(self):
        ran = []

        class Sly:
            @property
            def contract(self):
                ran.append("contract")
                return release.PLANNER_CONTRACT
            deterministic, guarantees = True, release.PLANNER_GUARANTEES
            read = create = lookup = schedule = never

        class Anything:
            def __getattr__(self, name):
                ran.append(name)
                return {"contract": release.PLANNER_CONTRACT, "deterministic": True,
                        "guarantees": release.PLANNER_GUARANTEES}.get(name, never)
        for a in (Sly(), Anything()):
            with self.subTest(a=type(a).__name__):
                self.assertIn("doesn't declare the planner contract", release.contract_problem(a))
        self.assertEqual(ran, [])

        class Raises:
            def __getattribute__(self, name):
                raise RuntimeError(SECRET)
        self.assertNotIn(SECRET, release.contract_problem(Raises()) or "")


class Snapshot(unittest.TestCase):
    """planner_snapshot: a complete read of the profile's own brand, in its timezone, under the contract, or nothing."""
    CFG = {"metricool": {"brand_id": 7, "timezone": "America/New_York"}}

    ENTRY = {"uuid": "u1", "version": "v1", "networks": {"tiktok": {"status": "PENDING"}}, "draft": False,
             "autoPublish": True, "flags": {"draft": False, "autoPublish": True}, "date": "2099-01-02T17:00:00"}

    def good(self, **entry) -> dict:
        return {"contract": release.PLANNER_CONTRACT, "complete": True, "brand": 7, "timezone": "America/New_York",
                "entries": {"u1": {**self.ENTRY, **entry}}}

    def test_a_complete_read_passes(self):
        self.assertEqual(release.planner_snapshot(self.CFG, self.good()), {"u1": self.ENTRY})
        self.assertEqual(release.planner_snapshot(self.CFG, {**self.good(), "entries": {}}), {})  # empty, but complete
        for fine in ({"date": "2099-01-02T22:00:00Z"}, {"date": "2099-01-02T17:00:00-05:00"}, {"date": "2099-01-02T17:00"},
                     {"date": "2099-01-02T17:00:00.000-05:00"}, {"networks": {"youtube": {}, "tiktok": {}}},
                     {"draft": True, "flags": {"draft": True, "autoPublish": False}, "date": None},
                     {"flags": {"draft": None, "autoPublish": None}}, {"flags": {}}, {"autoPublish": None}):
            with self.subTest(fine):  # flags the planner doesn't give stay unknown for the entry's own checks
                self.assertIsNotNone(release.planner_snapshot(self.CFG, self.good(**fine)))

    def test_scheduling_fields_spacing_cant_place_make_the_read_unreadable(self):
        cases = {  # a neighbour must never drop out of spacing because a field is missing or malformed
            "no networks": {"networks": None}, "networks empty": {"networks": {}},
            "networks as a list": {"networks": ["tiktok"]}, "a network that isn't a mapping": {"networks": {"tiktok": "x"}},
            "a network without a name": {"networks": {"": {}}},
            "draft as text": {"draft": "false"}, "draft as a number": {"draft": 0}, "no draft": {"draft": None},
            "flags not a mapping": {"flags": None}, "a flag as text": {"flags": {"draft": "false", "autoPublish": True}},
            "auto-publish as text": {"flags": {"draft": False, "autoPublish": "true"}},
            "flags contradicting draft": {"flags": {"draft": True, "autoPublish": True}},
            "auto-publish field as text": {"autoPublish": "yes"},
            "no time though queued": {"date": None}, "an empty time": {"date": ""},
            "an invalid time": {"date": "not a time"}, "a time that is a number": {"date": 1767398400},
            "an impossible date": {"date": "2099-02-30T17:00:00"},
            "a draft with an invalid time": {"draft": True, "flags": {"draft": True}, "date": "soon"},
            # rev 2 review, finding 3: a date without its time, and platforms not named canonically
            "a date alone": {"date": "2099-01-02"}, "a date alone with a zone": {"date": "2099-01-02Z"},
            "a date with its time missing": {"date": "2099-01-02T"}, "an hour alone": {"date": "2099-01-02T17"},
            "a compact time": {"date": "20990102T170000"}, "a space for the T": {"date": "2099-01-02 17:00:00"},
            "a draft dated with a date alone": {"draft": True, "flags": {"draft": True}, "date": "2099-01-02"},
            "a platform with a trailing space": {"networks": {"tiktok ": {}}},
            "a platform with a leading space": {"networks": {" tiktok": {}}},
            "a platform in mixed case": {"networks": {"TikTok": {}}}, "a platform in capitals": {"networks": {"TIKTOK": {}}},
            "one good platform and one odd": {"networks": {"tiktok": {}, "YouTube": {}}},
            "a platform that isn't text": {"networks": {1: {}}},
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.assertIsNone(release.planner_snapshot(self.CFG, self.good(**change)))
        e = {k: v for k, v in self.ENTRY.items() if k != "networks"}
        self.assertIsNone(release.planner_snapshot(self.CFG, {**self.good(), "entries": {"u1": e}}))

    def test_anything_less_is_unreadable(self):
        g = self.good

        def entry(**kw):
            return {**g(), "entries": kw}
        cases = {
            "not a read": ["u1"], "nothing": None, "older contract": {**g(), "contract": "osefit.planner-adapter/1"},
            "truncated": {**g(), "complete": False}, "a page": {**g(), "complete": "yes"},
            "completeness unknown": {k: v for k, v in g().items() if k != "complete"},
            "another brand": {**g(), "brand": 8}, "no brand": {**g(), "brand": None},
            "another timezone": {**g(), "timezone": "UTC"}, "entries as a list": {**g(), "entries": [{"uuid": "u1"}]},
            "no version": entry(u1={**self.ENTRY, "version": None}), "empty version": entry(u1={**self.ENTRY, "version": ""}),
            "a uuid that isn't its key": entry(u1={**self.ENTRY, "uuid": "u2"}),
            "a uuid with other characters": entry(**{"u 1": {**self.ENTRY, "uuid": "u 1"}}),
            "an entry that isn't one": entry(u1="u1"),
        }
        for name, got in cases.items():
            with self.subTest(name):
                self.assertIsNone(release.planner_snapshot(self.CFG, got))
        self.assertIsNone(release.planner_snapshot({"metricool": {"timezone": "America/New_York"}}, {**g(), "brand": None}))

    def test_neighbours_spacing_cant_place_are_named_on_their_own(self):
        """neighbour_problem holds even for entries that never went through planner_snapshot (rev 2 review, 3)."""
        own, nets = {"mine"}, ["tiktok"]
        q = {"networks": {"tiktok": {}}, "draft": False, "flags": {"draft": False}, "date": "2099-01-02T17:00:00"}
        self.assertIsNone(release.neighbour_problem({"n1": q}, own, nets))
        self.assertIsNone(release.neighbour_problem({"n1": {**q, "networks": {"youtube": {}}}}, own, nets))
        self.assertIsNone(release.neighbour_problem({"mine": {**q, "networks": {"TikTok": {}}}}, own, nets))
        self.assertIsNone(release.neighbour_problem(  # a plain draft is no neighbour, dated or not
            {"n1": {**q, "draft": True, "flags": {"draft": True}, "date": None}}, own, nets))
        for name, change in {"mixed case": {"networks": {"TikTok": {}}}, "trailing space": {"networks": {"tiktok ": {}}},
                             "another platform, odd case": {"networks": {"YouTube": {}}}, "no mapping": {"networks": None},
                             "a date alone": {"date": "2099-01-02"}, "its time missing": {"date": "2099-01-02T"},
                             "no time": {"date": None}}.items():
            with self.subTest(name):
                why = release.neighbour_problem({"n1": {**q, **change}}, own, nets)
                self.assertIsNotNone(why)
                self.assertIn("entry n1", why)


class Guards(Post):
    """release_package under the contract: durable operations, no blind repeat of an uncertain write, a schedule only on
    the exact snapshot verified, private bytes, and a redacted per-platform report (OF-004 revision 2)."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(release, "media_sha256", side_effect=AssertionError("a video was fetched by its link"))
        self.urlopen = p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        """Whatever happened: at most one request per operation, no model, no link fetched or shared."""
        from collections import Counter
        self.assertLessEqual(max(Counter(self.planner.sent).values(), default=0), 1, self.planner.sent)
        self.assertEqual(self.w.model.calls, [])
        self.assertEqual(self.urlopen.call_count, 0)
        self.assertFalse([c for c in self.shell if Path(c[0]).name == "rclone" and c[1] == "link"])

    def op(self, net) -> str:
        return common.digest([self.row()[1]["package"]["digest"], net], 24)

    def ops(self) -> list:
        """Every operation production recorded (none at all when it never got as far as recording one)."""
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            if not con.execute("select name from sqlite_master where name = 'release_ops'").fetchone():
                return []
            return [tuple(r) for r in con.execute("select net, kind, state from release_ops order by rowid").fetchall()]
        finally:
            con.close()

    def report(self) -> dict:
        return self.row()[1]["package_report"]

    def details(self) -> str:
        return self.log("Held")[-1]["details"]

    def sent(self, kind) -> list:
        return [s for s in self.planner.sent if s[0] == kind]

    def again(self, times=2):
        """More syncs: nothing more is sent."""
        before = list(self.planner.sent)
        for _ in range(times):
            self.turn(self.sync)
        self.assertEqual(self.planner.sent, before)

    # -- the whole release, once
    def test_a_clean_release_records_each_operation_once(self):
        self.signed()
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube"),
                                              ("schedule", "youtube")])
        self.assertEqual(self.ops(), [("tiktok", "create", "done"), ("tiktok", "schedule", "done"),
                                      ("youtube", "create", "done"), ("youtube", "schedule", "done")])
        self.assertEqual(self.planner.lookups, [])
        rep = self.report()
        self.assertEqual(json.loads(json.dumps(rep)), rep)
        self.assertEqual((rep["contract"], rep["state"]), (release.PLANNER_CONTRACT, "scheduled"))
        for n in ("tiktok", "youtube"):
            self.assertEqual(rep["networks"][n], {"state": "queued", "unknown": [], "next_step": "none",
                                                  "confirmed": ["draft_created", "draft_verified", "schedule_applied",
                                                                "queued_verified"],
                                                  "operation": rep["networks"][n]["operation"]})
        self.again()

    # -- the contract
    def test_any_missing_guarantee_reaches_nothing_through_sync(self):
        self.signed()
        touched = []
        for g in sorted(release.PLANNER_GUARANTEES):
            with self.subTest(g):
                a = Planner()
                for m in release.PLANNER_CALLS:
                    setattr(a, m, lambda *_a, _m=m, **_k: touched.append(_m))
                a.guarantees = release.PLANNER_GUARANTEES - {g}
                with mock.patch.object(release, "PLANNER", a):
                    self.turn(self.sync)
                self.assertEqual(list(self.row()[1]["release"].values())[-1]["state"], "dependency")
                self.assertIn(f"doesn't guarantee {g}", self.log("Blocked")[-1]["details"])
        self.assertEqual((touched, self.planner.calls, self.planner.lookups), ([], [], []))
        self.assertEqual(self.ops(), [])

    def test_a_contract_withdrawn_after_a_create_stops_before_the_schedule(self):
        self.signed()

        def on_read():
            if self.planner.calls == [("create", "tiktok")]:
                self.planner.guarantees = release.PLANNER_GUARANTEES - {"conditional_schedule"}
        self.planner.on_read = on_read
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("doesn't guarantee conditional_schedule", self.details())

    # -- an unknown create outcome
    def test_a_crash_after_the_create_took_effect_is_settled_by_its_operation_only(self):
        self.signed()
        real = self.planner.create

        def create(cfg, op, info, media):
            real(cfg, op, info, media)
            raise Crash()
        self.planner.create = create
        with self.assertRaises(Crash):
            self.turn(self.sync)
        self.assertEqual(self.ops(), [("tiktok", "create", "claimed")])  # on disk before the request went out
        self.assertEqual(self.row()[1]["metricool"]["tiktok"], {"op": self.op("tiktok")})
        del self.planner.create
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.lookups, [self.op("tiktok")])
        self.assertEqual(len(self.sent("create")), 2)  # one per platform: tiktok's was never sent again
        self.assertEqual(len(self.planner.posts), 2)
        self.assertEqual(self.report()["networks"]["tiktok"]["confirmed"][0], "draft_found_by_operation")

    def test_a_crash_before_the_create_took_effect_holds_for_a_person(self):
        pk = self.signed()

        def create(cfg, op, info, media):
            self.planner.sent.append(("create", op))
            raise Crash()
        self.planner.create = create
        with self.assertRaises(Crash):
            self.turn(self.sync)
        del self.planner.create
        c = pk["copy"]["tiktok"]  # a look-alike made by hand: same copy, same bytes; never adopted
        self.planner.add("lookalike", "tiktok", pk["sha256"], text=c["text"], title=c["title"])
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertIn("tiktok: held for a person to check: an earlier request to create its draft has no confirmed "
                      "outcome, and the planner's own record of that operation says it made no entry", self.details())
        self.assertNotIn("uuid", self.row()[1]["metricool"]["tiktok"])
        rep = self.report()["networks"]
        self.assertEqual((rep["tiktok"]["unknown"], rep["tiktok"]["next_step"], rep["tiktok"]["state"]),
                         (["create_outcome"], "human_check", "unknown"))
        self.assertEqual(rep["youtube"]["next_step"], "retry_when_checks_pass")
        self.again()
        self.assertEqual(len(self.planner.lookups), 3)  # one read-only lookup a run, never a second create

    def lost_create(self, lookup, effect=True):
        """tiktok's create raises (with a secret in its text) after it took effect or not; the lookup answers `lookup`."""
        self.signed()
        real = self.planner.create

        def create(cfg, op, info, media):
            if effect:
                real(cfg, op, info, media)
            else:
                self.planner.sent.append(("create", op))
            raise RuntimeError(f"429 rate limited {SECRET}")
        self.planner.create = create
        self.planner.lookup = lambda cfg, op: (self.planner.lookups.append(op), lookup(op))[1]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")] if effect else [])
        self.assertIn("tiktok: held for a person to check: the request to create its draft got no clear answer",
                      self.details())
        self.assertEqual(self.ops(), [("tiktok", "create", "uncertain")])
        self.assertNotIn(SECRET, out.getvalue() + repr(self.w.outbox()) + json.dumps(self.row()[1]))
        del self.planner.create
        self.again()
        return self.details()

    def test_a_lost_create_whose_lookup_is_unreadable(self):
        def boom(op):
            raise TimeoutError(SECRET)
        self.assertIn("record of that operation couldn't be read", self.lost_create(boom))

    def test_a_lost_create_whose_lookup_names_two_entries(self):
        self.assertIn("names more than one entry", self.lost_create(
            lambda op: {"op": op, "authoritative": True, "uuids": ["u-a", "u-b"]}))

    def test_a_lost_create_whose_lookup_isnt_authoritative(self):
        self.assertIn("couldn't be read", self.lost_create(lambda op: {"op": op, "authoritative": False, "uuids": ["u-a"]}))

    def test_a_lost_create_whose_lookup_is_about_another_operation(self):
        self.assertIn("couldn't be read", self.lost_create(lambda op: {"op": "other", "authoritative": True, "uuids": ["u-a"]}))

    def test_a_lost_create_whose_lookup_names_something_that_isnt_a_uuid(self):
        self.assertIn("couldn't be read", self.lost_create(
            lambda op: {"op": op, "authoritative": True, "uuids": [f"u {SECRET}"]}))

    def test_a_lost_create_whose_lookup_isnt_a_list(self):
        self.assertIn("couldn't be read", self.lost_create(lambda op: {"op": op, "authoritative": True, "uuids": "u-a"}))

    def test_a_rate_limited_create_that_made_nothing_is_never_retried(self):
        self.assertIn("says it made no entry", self.lost_create(
            lambda op: {"op": op, "authoritative": True, "uuids": []}, effect=False))
        self.assertEqual(self.planner.posts, {})

    def test_a_disagreement_between_the_records_about_an_entry_holds(self):
        pk = self.signed()
        real = self.planner.create

        def create(cfg, op, info, media):  # created, then the Drive copy drifts: stopped before its schedule
            u = real(cfg, op, info, media)
            self.md5[pk["file"]] = "0" * 32
            return u
        self.planner.create = create
        self.turn(self.sync)
        del self.planner.create
        self.md5.clear()
        self.put_meta(metricool={"tiktok": {"op": self.op("tiktok"), "uuid": "u-elsewhere"}})
        self.planner.calls.clear()
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [])
        self.assertIn("production's record names entry u-elsewhere, but the operation that created its draft made u-tiktok-0",
                      self.details())
        self.assertEqual(self.report()["networks"]["tiktok"]["unknown"], ["entry_conflict"])

    # -- an unknown schedule outcome
    def test_a_lost_schedule_answer_is_settled_by_a_fresh_read(self):
        self.signed()
        self.planner.lose.add("schedule")  # applied, then no answer
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.sent("schedule")), 2)
        self.assertEqual(self.report()["networks"]["tiktok"]["confirmed"],
                         ["draft_created", "draft_verified", "queued_verified"])

    def test_a_lost_schedule_that_isnt_queued_is_never_sent_again(self):
        self.signed()
        self.planner.lose.add("schedule")
        self.planner.sticks = False  # no answer, and the fresh read shows the draft
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("tiktok: held for a person to check: the request to schedule it got no clear answer, and a fresh "
                      "read doesn't show it queued", self.details())
        self.assertEqual(self.ops(), [("tiktok", "create", "done"), ("tiktok", "schedule", "uncertain")])
        self.again()
        u = self.row()[1]["metricool"]["tiktok"]["uuid"]  # the request lands late
        self.planner.posts[u].update(draft=False, autoPublish=True, date="2099-01-02T18:00:00",
                                     flags={"draft": False, "autoPublish": True})
        self.planner.sticks = True
        self.turn(self.sync)  # a fresh read settles it: no second schedule, youtube goes on
        self.assertEqual(self.row()[0], "scheduled", (self.ops(), self.details()))
        self.assertEqual([s[1] for s in self.sent("schedule")], [u, "u-youtube-1"])
        self.assertIn(("tiktok", "schedule", "done"), self.ops())

    def test_a_planner_change_between_verification_and_schedule_is_refused_not_overwritten(self):
        self.signed()
        real = self.planner.schedule

        def schedule(cfg, uuid, when, expected):  # someone edits the draft in the planner just before the request lands
            self.planner.posts[uuid]["text_exact"] = "Edited in the planner"
            return real(cfg, uuid, when, expected)
        self.planner.schedule = schedule
        self.turn(self.sync)
        del self.planner.schedule
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        p = next(iter(self.planner.posts.values()))
        self.assertEqual((p["text_exact"], p["flags"]["draft"]), ("Edited in the planner", True))  # left as it is
        self.assertIn("tiktok: held for a person to check: its entry changed after production verified it, so the planner "
                      "refused to schedule it and nothing was overwritten", self.details())
        rep = self.report()["networks"]["tiktok"]
        self.assertIn("schedule_refused_stale", rep["confirmed"])
        self.assertEqual((rep["unknown"], rep["next_step"]), (["schedule_refused"], "human_check"))
        self.assertEqual(self.ops()[-1], ("tiktok", "schedule", "refused"))
        # the refusal stays on record: the next runs hold it, whatever the draft looks like, and never send it again
        u = self.row()[1]["metricool"]["tiktok"]["uuid"]
        self.planner.posts[u]["text_exact"] = self.row()[1]["package"]["copy"]["tiktok"]["text"]  # put right as a draft
        self.planner.calls.clear()
        self.again()
        self.assertEqual(self.planner.calls, [])
        self.assertIn("tiktok: held for a person to check: the planner refused an earlier request to schedule it",
                      self.details())
        rep = self.report()["networks"]["tiktok"]
        self.assertEqual((rep["unknown"], rep["next_step"], rep["state"]), (["schedule_refused"], "human_check", "unknown"))
        # a person queues it by hand exactly as approved: a fresh read settles the refusal, and only youtube is written
        self.planner.posts[u].update(draft=False, autoPublish=True, date="2099-01-02T18:00:00",
                                     flags={"draft": False, "autoPublish": True})
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.calls, [("create", "youtube"), ("schedule", "youtube")])
        self.assertEqual([s[1] for s in self.sent("schedule")], [u, "u-youtube-1"])
        self.assertIn(("tiktok", "schedule", "done"), self.ops())

    def test_a_queued_entry_taken_back_is_never_queued_a_second_time(self):
        self.signed()
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        u = self.row()[1]["metricool"]["tiktok"]["uuid"]
        self.planner.posts[u].update(draft=True, autoPublish=False, flags={"draft": True, "autoPublish": False})
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")  # as if the release ran again on the package
        meta = json.loads(con.execute("select meta from publish where source_id = ?", (self.key,)).fetchone()[0])
        r = release.release_package(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", meta)
        con.close()
        self.assertEqual(len(self.sent("schedule")), 2)
        self.assertEqual(r["state"], "blocked")
        self.assertIn("tiktok: held for a person to check: production queued it earlier, and the planner no longer shows "
                      "that entry queued", r["problems"][0])
        self.assertEqual(r["report"]["networks"]["tiktok"]["unknown"], ["schedule_reverted"])

    # -- two runs at once, each on its own connection
    def other_run(self) -> dict:
        """A second release run on its own connection, with the record as it stands on disk."""
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            meta = json.loads(con.execute("select meta from publish where source_id = ?", (self.key,)).fetchone()[0])
            return release.release_package(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", meta)
        finally:
            con.close()

    def test_a_second_run_during_a_create_sends_nothing(self):
        self.signed()
        real, other = self.planner.create, []

        def create(cfg, op, info, media):
            if not other:
                other.append(self.other_run())
            return real(cfg, op, info, media)
        self.planner.create = create
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(other[0]["state"], "blocked")
        self.assertIn("tiktok: held for a person to check: an earlier request to create its draft has no confirmed "
                      "outcome", other[0]["problems"][0])
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube"),
                                              ("schedule", "youtube")])

    def test_a_second_run_during_a_schedule_sends_nothing(self):
        self.signed()
        real, other = self.planner.schedule, []

        def schedule(cfg, uuid, when, expected):
            if not other:
                other.append(self.other_run())
            return real(cfg, uuid, when, expected)
        self.planner.schedule = schedule
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertIn("tiktok: held for a person to check: an earlier request to schedule it has no confirmed outcome",
                      other[0]["problems"][0])
        self.assertEqual(len(self.sent("schedule")), 2)

    def test_a_second_run_after_the_create_landed_never_duplicates_anything(self):
        self.signed()
        real, other = self.planner.create, []

        def create(cfg, op, info, media):
            got = real(cfg, op, info, media)
            if not other:  # the draft exists, the first run hasn't recorded it yet: the second one finishes the release
                other.append(self.other_run())
            return got
        self.planner.create = create
        self.turn(self.sync)
        self.assertEqual(other[0]["state"], "scheduled")
        self.assertNotEqual(self.row()[0], "scheduled")  # the first run saw its draft already queued: it says so
        self.assertEqual(len(self.planner.posts), 2)  # one entry per platform
        self.assertEqual(sorted(s[0] for s in self.planner.sent), ["create", "create", "schedule", "schedule"])
        self.assertTrue(all(not p["draft"] for p in self.planner.posts.values()))
        del self.planner.create
        self.turn(self.sync)  # the operations on record settle it, though the first run's record overwrote the second's
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(sorted(s[0] for s in self.planner.sent), ["create", "create", "schedule", "schedule"])

    def test_one_operation_is_claimed_once_across_connections(self):
        self.signed()
        db = self.w.cfg["data"] / "studio.db"
        a, b = sqlite3.connect(db), sqlite3.connect(db)
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.execute(release.INTENTS)
        a.commit()
        row = ("op1", self.key, "d", "tiktok", "create", "claimed", "run-a", None, None, "t", "t")
        a.execute("insert into release_ops values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
        a.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            b.execute("insert into release_ops values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (*row[:6], "run-b", *row[7:]))

    # -- the stored record: never overwritten by an older copy, and read again before every claim (finding 1)
    def elsewhere(self, change):
        """Another connection rewrites the stored publish record (a new package, a change request), as another process
        would; returns what it wrote."""
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            m = json.loads(con.execute("select meta from publish where source_id = ?", (self.key,)).fetchone()[0])
            change(m)
            con.execute("update publish set meta = ? where source_id = ?", (json.dumps(m), self.key))
            con.commit()
            return m
        finally:
            con.close()

    def replaced(self, m):
        """Package B in place of A: another slot, so another digest."""
        b = {k: v for k, v in m["package"].items() if k != "digest"}
        b["slot"] = "2099-01-03T18:00"
        m["package"] = {**b, "digest": common.digest(b)}

    def test_a_package_replaced_during_a_create_is_never_overwritten(self):
        a, wrote = self.signed(), []
        real = self.planner.create

        def create(cfg, op, info, media):
            got = real(cfg, op, info, media)
            wrote.append(self.elsewhere(self.replaced))
            return got
        self.planner.create = create
        self.turn(self.sync)
        stored = self.row()[1]
        self.assertEqual(stored["package"], wrote[0]["package"])  # B stands: neither release_package nor sync wrote A back
        self.assertNotEqual(stored["package"]["digest"], a["digest"])
        self.assertNotIn("uuid", stored.get("metricool", {}).get("tiktok", {}))
        self.assertNotIn("package_report", stored)  # A's account isn't put on B's record
        self.assertEqual(self.planner.calls, [("create", "tiktok")])  # nothing more for A
        self.assertEqual(self.ops(), [("tiktok", "create", "done")])  # what A made stays on record, with its entry
        self.assertIn("changed while it was being released", self.details())

    def test_a_stale_copy_of_the_record_naming_another_package_writes_nothing(self):
        self.signed()
        meta_a = self.row()[1]
        b = self.elsewhere(self.replaced)
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            r = release.release_package(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", meta_a)
        finally:
            con.close()
        self.assertEqual(r["state"], "blocked")
        self.assertIn(release.REPLACED, r["problems"][0])
        self.assertEqual(meta_a, b)  # the caller's copy now is the record as stored, so saving it writes B back
        self.assertEqual(self.row()[1], b)
        self.assertEqual((self.planner.calls, self.ops()), ([], []))

    def test_a_render_superseded_on_another_connection_stops_before_the_schedule_and_stays_superseded(self):
        self.signed()

        def on_read():  # read 3: the read-back right after tiktok's create
            if self.planner.calls == [("create", "tiktok")] and not getattr(self, "_done", False):
                self._done = True
                self.elsewhere(lambda m: m.setdefault("render", {}).update(superseded=True))
        self.planner.on_read = on_read
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("was superseded by a change request", self.details())
        self.assertTrue(self.row()[1]["render"].get("superseded"))  # never written back by an older copy
        self.assertEqual(self.ops(), [("tiktok", "create", "done")])

    def test_a_record_changed_between_the_last_check_and_the_claim_claims_nothing(self):
        self.signed()
        real, n = release.drive_check, [0]

        def drive_check(cfg, pk):  # call 2: the last step of the checks right before tiktok's create
            n[0] += 1
            if n[0] == 2:
                self.elsewhere(lambda m: m.setdefault("render", {}).update(superseded=True))
            return real(cfg, pk)
        with mock.patch.object(release, "drive_check", drive_check):
            self.turn(self.sync)
        self.assertEqual((self.planner.calls, self.ops()), ([], []))  # the claim read the record again: no create
        self.assertIn("superseded", self.details())
        self.assertTrue(self.row()[1]["render"]["superseded"])

    # -- one schedule per package and platform, whatever version was verified (finding 2)
    def test_two_runs_that_verified_different_versions_schedule_once(self):
        self.signed()
        real, n, other, versions = release.drive_check, [0], [], []

        def drive_check(cfg, pk):  # call 4: the last check right before tiktok's schedule, after its version was read
            n[0] += 1
            if n[0] == 4 and not other:
                u = self.row()[1]["metricool"]["tiktok"]["uuid"]
                versions.append(self.planner.version(self.planner.posts[u]))  # what this run verified
                self.planner.posts[u]["note"] = "touched"  # a new version, still the approved draft
                versions.append(self.planner.version(self.planner.posts[u]))  # what the other run verifies
                other.append(self.other_run())  # it schedules that one
            return real(cfg, pk)
        with mock.patch.object(release, "drive_check", drive_check):
            self.turn(self.sync)
        self.assertEqual(other[0]["state"], "scheduled")
        self.assertNotEqual(*versions)
        u = self.row()[1]["metricool"]["tiktok"]["uuid"]
        # only the other run sent tiktok's schedule (on the version it verified); this run's claim on its own older
        # version found the platform already claimed and sent nothing, not even a request the planner would refuse
        self.assertEqual([s for s in self.sent("schedule") if s[1] == u], [("schedule", u, versions[1])])
        self.assertEqual([o for o in self.ops() if o[:2] == ("tiktok", "schedule")], [("tiktok", "schedule", "done")])
        # the other run also rewrote the record, so this run's claim stops on that first (rev 2 review, finding 2)
        self.assertIn(f"tiktok: {release.RECORD_CHANGED}, so it isn't scheduled", self.details())

    def test_a_schedule_another_run_claimed_is_never_sent_again(self):
        self.signed()
        real, n = release.drive_check, [0]

        def drive_check(cfg, pk):  # call 4: right before tiktok's schedule; another run claims it, the record unchanged
            n[0] += 1
            if n[0] == 4:
                m = self.row()[1]
                con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
                con.execute("insert into release_ops values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (common.digest([m["package"]["digest"], "tiktok", "schedule"], 24), self.key,
                             m["package"]["digest"], "tiktok", "schedule", "claimed", "run-elsewhere",
                             m["metricool"]["tiktok"]["uuid"], "v", "t", "t"))
                con.commit()
                con.close()
            return real(cfg, pk)
        with mock.patch.object(release, "drive_check", drive_check):
            self.turn(self.sync)
        self.assertEqual(self.sent("schedule"), [])
        self.assertIn("tiktok: another release run already started this operation, so it isn't scheduled", self.details())

    # -- the schedule claim compares the exact stored record with the one authority was checked on (rev 2 review, 2)
    def changed_before_the_schedule_claim(self, change):
        pk = self.signed()
        real, n, wrote = release.drive_check, [0], []

        def drive_check(cfg, p):  # call 4: the last check right before tiktok's schedule claim, after its gate passed
            n[0] += 1
            if n[0] == 4:
                wrote.append(self.elsewhere(change))
            return real(cfg, p)
        with mock.patch.object(release, "drive_check", drive_check):
            self.turn(self.sync)
        self.assertEqual(wrote[0]["package"]["digest"], pk["digest"])  # the same package all along
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertEqual(self.sent("schedule"), [])
        self.assertEqual(self.ops(), [("tiktok", "create", "done")])  # no schedule claimed either
        self.assertIn(f"tiktok: {release.RECORD_CHANGED}, so it isn't scheduled", self.details())
        stored = self.row()[1]
        for k in ("metricool", "package_view"):  # what the other writer put there stands
            self.assertEqual(stored.get(k), wrote[0].get(k))

    def test_another_entry_uuid_on_the_same_package_schedules_nothing(self):
        self.changed_before_the_schedule_claim(lambda m: m["metricool"]["tiktok"].update(uuid="u-elsewhere"))

    def test_display_evidence_removed_on_the_same_package_schedules_nothing(self):
        self.changed_before_the_schedule_claim(lambda m: m.pop("package_view"))

    def test_display_evidence_changed_on_the_same_package_schedules_nothing(self):
        self.changed_before_the_schedule_claim(lambda m: m["package_view"].update(checks="other checks"))

    # -- a stale caller copy never writes older fields back, in or outside the release fields (rev 2 review, 1)
    def similar(self, cfg, net, a, b):
        return {"verdict": "similar", "why": "the same question"}

    def release_with(self, meta) -> dict:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            return release.release_package(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", meta,
                                           compare=self.similar)
        finally:
            con.close()

    def test_a_revoked_spacing_clearance_in_a_stale_copy_writes_nothing(self):
        self.signed()
        self.planner.add("near", "tiktok", "a" * 64, text="Show up", title="Show up", draft=False,
                         date="2099-01-02T17:00:00")
        sig = self.release_with(self.row()[1])["spacing"]["sig"]
        self.elsewhere(lambda m: m.update(spacing_ok=sig))  # the reviewer cleared it ...
        stale = self.row()[1]  # ... a caller read the record then ...
        now = self.elsewhere(lambda m: (m.pop("spacing_ok"), m.update(note="newer", spacing_verdicts={"k": {"v": 1}})))
        r = self.release_with(stale)  # ... and the clearance was revoked before this run started
        self.assertEqual(r["state"], "spacing")
        self.assertEqual((self.planner.calls, self.planner.sent, self.ops()), ([], [], []))
        self.assertEqual(self.row()[1], now)  # nothing written back: still revoked, the newer fields kept
        self.assertNotIn("spacing_ok", stale)  # the caller's copy is the record now, so saving it can't revive it
        self.assertEqual((stale["note"], stale["spacing_verdicts"]["k"]), ("newer", {"v": 1}))

    def test_a_stale_copy_never_drops_newer_fields_when_it_writes(self):
        self.signed()
        stale = self.row()[1]
        now = self.elsewhere(lambda m: m.update(note="newer", spacing_verdicts={"k": {"v": 1}}))
        r = self.release_with(stale)
        self.assertEqual(r["state"], "scheduled")
        stored = self.row()[1]
        self.assertEqual((stored["note"], stored["spacing_verdicts"]["k"]), ("newer", {"v": 1}))
        self.assertEqual({k: stored[k] for k in now if k not in ("metricool", "per_network", "networks")},
                         {k: v for k, v in now.items() if k not in ("metricool", "per_network", "networks")})
        self.assertEqual(stale["note"], "newer")

    # -- the caller saves only over the record release_package checked, the interval after it returns included (2.1)
    def after_release(self, change=None, compare=None):
        """sync's release_package on sync's own connection; right after it returns, another connection (a second real
        sqlite3 connection, as another process would) reads the stored record and, with change, rewrites it once."""
        real, seen = sync.release_package, []

        def wrapped(cfg, con, ref, card, meta, **kw):
            r = real(cfg, con, ref, card, meta, **({"compare": compare} if compare else {}), **kw)
            other = sqlite3.connect(self.w.cfg["data"] / "studio.db")
            try:
                text = other.execute("select meta from publish where source_id = ?", (ref,)).fetchone()[0]
            finally:
                other.close()
            base = kw["record"][0]
            seen.append({"state": r["state"], "checked": base == text,
                         "leak": base in json.dumps(r, default=str) or base in json.dumps(meta.get("package_report"))})
            if change and len(seen) == 1:
                seen[0]["wrote"] = self.elsewhere(change)
            return r
        return mock.patch.object(sync, "release_package", wrapped), seen

    def test_a_scheduled_package_is_saved_and_marked_over_the_record_it_checked(self):
        self.signed()
        patch, seen = self.after_release()
        with patch:
            self.turn(self.sync)
        self.assertEqual([(s["state"], s["checked"], s["leak"]) for s in seen], [("scheduled", True, False)])
        status, stored = self.row()  # read on a third connection
        self.assertEqual(status, "scheduled")
        key = stored["decision_applied"]
        self.assertEqual(stored["release"][key]["state"], "scheduled")
        self.assertEqual(stored["package_report"]["state"], "scheduled")
        self.assertEqual(len(self.log("Scheduled")), 1)
        self.again()

    def conflict_after_release(self, change, compare=None) -> dict:
        """Another writer changes the record after release_package returned scheduled: its record stands exactly, nothing
        is marked scheduled or reported as such, and nothing more goes to the planner, now or on the next syncs. Returns
        the record after those syncs."""
        before = self.row()[1]
        patch, seen = self.after_release(change, compare)
        with patch:
            self.turn(self.sync)
            self.assertEqual([(s["state"], s["checked"], s["leak"]) for s in seen[:1]], [("scheduled", True, False)])
            self.assertEqual(len(self.planner.calls), 4)  # both platforms really were created and queued
            status, stored = self.row()
            self.assertEqual(stored, seen[0]["wrote"])  # the other writer's record, exactly: sync's copy wasn't saved
            self.assertNotEqual(status, "scheduled")
            self.assertEqual((stored.get("decision_applied"), stored.get("release")),
                             (before.get("decision_applied"), before.get("release")))
            self.assertEqual(self.log("Scheduled"), [])  # no false success
            self.again()  # later syncs read the record afresh: nothing more is sent
            self.assertNotEqual(self.row()[0], "scheduled")
            self.assertEqual(self.log("Scheduled"), [])
        return self.row()[1]

    def test_a_spacing_clearance_revoked_after_release_returns_is_never_overwritten_or_marked_scheduled(self):
        self.signed()
        self.planner.add("near", "tiktok", "a" * 64, text="Show up", title="Show up", draft=False,
                         date="2099-01-02T17:00:00")
        sig = self.release_with(self.row()[1])["spacing"]["sig"]
        self.put_meta(spacing_ok=sig)  # the reviewer's clearance, on record
        stored = self.conflict_after_release(lambda m: m.pop("spacing_ok"), self.similar)
        self.assertNotIn("spacing_ok", stored)  # still revoked: the next sync asks about spacing again
        self.assertEqual(list(stored["release"].values())[-1]["state"], "spacing")

    def test_an_entry_uuid_changed_after_release_returns_is_never_overwritten_or_marked_scheduled(self):
        self.signed()
        stored = self.conflict_after_release(lambda m: m["metricool"]["tiktok"].update(uuid="u-elsewhere"))
        self.assertEqual(stored["metricool"]["tiktok"]["uuid"], "u-elsewhere")  # never written back
        self.assertIn("entry_conflict", stored["package_report"]["networks"]["tiktok"]["unknown"])  # held for a person

    # -- one save for a scheduled package, its telemetry only after it (rev 2.1 review)
    def stages(self):
        """The release telemetry common.clip_stage gets, for this post (the real one still runs)."""
        real, got = common.clip_stage, []

        def rec(clip, stage, outcome, since=None):
            if clip == self.key and stage == "release":
                got.append(outcome)
            return real(clip, stage, outcome, since)
        return mock.patch.object(common, "clip_stage", rec), got

    def saves(self, fail=False):
        """Every save_package for this post, by the status it carries; with fail, the scheduled one meets a transient
        database error on its update (a real sqlite3 error, raised by sync's own connection)."""
        real, got = sync.save_package, []

        class Flaky:
            def __init__(self, con):
                self.con = con

            def execute(self, sql, *a):
                if sql.startswith("update publish"):
                    raise sqlite3.OperationalError("database is locked")
                return self.con.execute(sql, *a)

            def __getattr__(self, k):
                return getattr(self.con, k)

        def save(con, ref, meta, record, status=None):
            if ref == self.key:
                got.append(status)
            return real(Flaky(con) if fail and status == "scheduled" else con, ref, meta, record, status)
        return mock.patch.object(sync, "save_package", save), got

    def ordinary_first(self):
        """apply_decision reads the route as an ordinary post's, schedule_post then finds a package (the route changed
        in between): the other caller of schedule_post."""
        real = sync.live_route

        def route(cfg, con, ref):
            return None if sys._getframe(1).f_code.co_name == "apply_decision" else real(cfg, con, ref)
        return mock.patch.object(sync, "live_route", route)

    def failed_scheduled_save(self, caller):
        self.signed()
        before = self.row()
        p_save, saved = self.saves(fail=True)
        p_stage, stages = self.stages()
        with p_save, p_stage, caller:
            self.turn(self.sync)
        self.assertEqual(len(self.planner.calls), 4)  # both platforms created and queued
        self.assertEqual(saved, ["scheduled"])  # one save, the scheduled one: nothing saved again without its status
        self.assertEqual(stages, ["conflict"])  # never reported scheduled
        status, stored = self.row()
        self.assertEqual(status, before[0])
        self.assertEqual((stored.get("decision_applied"), stored.get("release")),
                         (before[1].get("decision_applied"), before[1].get("release")))
        self.assertEqual(self.log("Scheduled"), [])
        p_stage, stages = self.stages()
        with p_stage:
            self.again(1)  # the next sync reads it afresh: nothing more sent, and saved with its status this time
        self.assertEqual(stages, ["scheduled"])
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.log("Scheduled")), 1)

    def test_a_transient_error_on_the_scheduled_save_is_never_followed_by_a_save_without_its_status(self):
        self.failed_scheduled_save(contextlib.nullcontext())

    def test_the_same_through_an_ordinary_route_that_turns_out_a_package(self):
        self.failed_scheduled_save(self.ordinary_first())

    def scheduled_once(self, caller):
        self.signed()
        p_save, saved = self.saves()
        p_stage, stages = self.stages()
        with p_save, p_stage, caller:
            self.turn(self.sync)
        self.assertEqual((saved, stages, self.row()[0]), (["scheduled"], ["scheduled"], "scheduled"))
        self.assertEqual(len(self.log("Scheduled")), 1)

    def test_a_scheduled_package_is_saved_once_and_reported_after_the_save(self):
        self.scheduled_once(contextlib.nullcontext())

    def test_the_same_through_an_ordinary_route_that_turns_out_a_package_when_saved(self):
        self.scheduled_once(self.ordinary_first())

    def test_a_conflict_after_release_is_reported_as_one(self):
        self.signed()
        p_save, saved = self.saves()
        p_stage, stages = self.stages()
        with p_save, p_stage:
            self.conflict_after_release(lambda m: m["metricool"]["tiktok"].update(uuid="u-elsewhere"))
        self.assertEqual((saved[0], stages[0]), ("scheduled", "conflict"))  # the first sync: one refused save
        self.assertNotIn("scheduled", stages)

    # -- neighbours spacing can't place are refused, never skipped (finding 3)
    def test_a_neighbour_with_malformed_scheduling_fields_stops_everything(self):
        self.signed()
        cases = {  # a post an hour before the slot on tiktok, published or queued, as a planner might garble it
            "draft as the text false": (dict(draft="false"), "couldn't read the Metricool planner"),
            "no networks": (dict(networks=None), "couldn't read the Metricool planner"),
            "an invalid time": (dict(date="17:00 tomorrow"), "couldn't read the Metricool planner"),
            "no time though queued": (dict(date=None), "couldn't read the Metricool planner"),
            "whether it is a draft unknown": (dict(flags={"draft": None, "autoPublish": None}),
                                              "the planner doesn't say whether entry near on the same platform is a draft"),
            # rev 2 review, finding 3: never left out of spacing for a time or platform name it can't be placed by
            "a date alone": (dict(date="2099-01-02"), "couldn't read the Metricool planner"),
            "its time missing": (dict(date="2099-01-02T"), "couldn't read the Metricool planner"),
            "the platform with a trailing space": (dict(networks={"tiktok ": {"status": "PUBLISHED"}}),
                                                   "couldn't read the Metricool planner"),
            "the platform in mixed case": (dict(networks={"TikTok": {"status": "PUBLISHED"}}),
                                           "couldn't read the Metricool planner"),
        }
        for name, (change, want) in cases.items():
            with self.subTest(name):
                self.planner.add("near", "tiktok", "a" * 64, text="Show up", title="Show up", draft=False,
                                 date="2099-01-02T17:00:00")
                self.planner.posts["near"].update(change)
                self.turn(self.sync)  # never a crash, a skipped neighbour or a model call
                self.assertEqual((self.planner.calls, self.planner.lookups, self.w.model.calls), ([], [], []))
                self.assertIn(want, self.details())
                self.assertEqual(self.ops(), [])
        self.planner.posts["near"].update(networks={"tiktok": {"status": "PENDING"}}, draft=True, date=None,
                                          flags={"draft": True, "autoPublish": False})
        self.turn(self.sync)  # a plain draft is no neighbour: released
        self.assertEqual(self.row()[0], "scheduled")

    def test_a_neighbour_garbled_before_the_second_create_stops_it(self):
        self.signed()
        self.planner.add("near", "youtube", "a" * 64, text="Other", title="Other", draft=True, date=None)
        reads = [0]

        def on_read():  # read 5: right before youtube's create, a draft becomes a post spacing can't place
            reads[0] += 1
            if reads[0] == 5:
                self.planner.posts["near"].update(draft=False, flags={"draft": None, "autoPublish": None},
                                                  date="2099-01-02T17:00:00")
        self.planner.on_read = on_read
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok")])
        self.assertIn("youtube: the planner doesn't say whether entry near on the same platform is a draft, so the "
                      "spacing around this time can't be checked, so its draft isn't created", self.details())

    # -- outstanding operations are reported whoever started them, even when the planner can't be read (finding 4)
    def test_a_lost_schedule_then_an_unreadable_planner_is_still_held(self):
        self.signed()
        self.planner.lose.add("schedule")
        self.planner.sticks = False
        self.turn(self.sync)  # tiktok's schedule unanswered and not queued: held
        self.assertEqual(self.ops(), [("tiktok", "create", "done"), ("tiktok", "schedule", "uncertain")])
        for down in ("unreadable", "truncated"):
            with self.subTest(down):
                real = self.planner.read
                self.planner.read = (lambda cfg: None) if down == "unreadable" else (
                    lambda cfg: {**real(cfg), "complete": False})
                self.turn(self.sync)  # a later run, another owner: nothing is sent, and the hold is still reported
                self.planner.read = real
                rep = self.report()["networks"]["tiktok"]
                self.assertEqual((rep["state"], rep["unknown"], rep["next_step"]),
                                 ("unknown", ["schedule_outcome"], "human_check"))
                self.assertNotIn(rep["next_step"], ("retry_when_checks_pass",))
                self.assertIn("tiktok: held for a person to check: an earlier request to schedule it has no confirmed "
                              "outcome, and the planner couldn't be read", self.details())
                self.assertEqual(self.report()["networks"]["youtube"]["next_step"], "retry_when_checks_pass")
        self.assertEqual(len(self.sent("schedule")), 1)

    def test_a_refused_schedule_then_an_unreadable_planner_is_still_held(self):
        self.signed()
        real = self.planner.schedule

        def schedule(cfg, uuid, when, expected):
            self.planner.posts[uuid]["text_exact"] = "Edited in the planner"
            return real(cfg, uuid, when, expected)
        self.planner.schedule = schedule
        self.turn(self.sync)
        del self.planner.schedule
        self.planner.down = True
        self.turn(self.sync)
        rep = self.report()["networks"]["tiktok"]
        self.assertEqual((rep["state"], rep["unknown"], rep["next_step"]), ("unknown", ["schedule_refused"], "human_check"))
        self.assertIn("the planner refused an earlier request to schedule it", self.details())

    def test_another_runs_open_operation_is_reported_whatever_stopped_this_one(self):
        self.signed()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")  # an operation another run claimed and never settled
        con.execute(release.INTENTS)
        con.execute("insert into release_ops values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (common.digest([self.row()[1]["package"]["digest"], "youtube", "schedule"], 24), self.key,
                     self.row()[1]["package"]["digest"], "youtube", "schedule", "claimed", "run-elsewhere", "u-x", "v",
                     "t", "t"))
        con.commit()
        con.close()
        self.planner.down = True
        self.turn(self.sync)
        rep = self.report()["networks"]
        self.assertEqual((rep["youtube"]["unknown"], rep["youtube"]["next_step"]), (["schedule_outcome"], "human_check"))
        self.assertEqual(rep["tiktok"]["next_step"], "retry_when_checks_pass")
        self.assertEqual(self.planner.calls, [])

    # -- the bytes, the read and what is said
    def test_the_bytes_go_privately_and_must_read_back_exactly(self):
        self.signed()
        real = self.planner.create

        def create(cfg, op, info, media):  # the planner holds other bytes than it was given (a transcode)
            u = real(cfg, op, info, media)
            self.planner.posts[u["uuid"]]["media_sha256"] = "e" * 64
            return u
        self.planner.create = create
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("not byte-identical", self.details())
        del self.planner.create
        u = self.row()[1]["metricool"]["tiktok"]["uuid"]
        self.planner.posts[u].pop("media_sha256")
        self.turn(self.sync)
        self.assertIn("the planner doesn't say which bytes its video is", self.details())
        self.assertEqual(self.planner.calls, [("create", "tiktok")])

    def test_an_incomplete_or_foreign_read_is_never_nothing_there(self):
        self.signed()
        real = self.planner.read
        for name, change in (("truncated", lambda g: {**g, "complete": False}), ("another brand", lambda g: {**g, "brand": 2}),
                             ("another timezone", lambda g: {**g, "timezone": "UTC"}),
                             ("no versions", lambda g: {**g, "entries": {"x": {"uuid": "x"}}}),
                             ("expired authorization", lambda g: (_ for _ in ()).throw(PermissionError(SECRET)))):
            with self.subTest(name):
                self.planner.read = lambda cfg, c=change: c(real(cfg))
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.turn(self.sync)
                self.assertEqual((self.planner.calls, self.planner.lookups), ([], []))
                self.assertIn("couldn't read the Metricool planner", self.details())
                self.assertNotIn(SECRET, out.getvalue() + repr(self.w.outbox()))
        self.planner.read = real
        n = [0]

        def truncated_before_the_schedule(cfg):  # read 3 is the read-back after tiktok's create
            n[0] += 1
            g = real(cfg)
            return {**g, "complete": False} if n[0] == 3 else g
        self.planner.read = truncated_before_the_schedule
        self.turn(self.sync)
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("tiktok: the new entry couldn't be read back", self.details())

    def test_a_partial_multi_platform_state_is_reported_without_secrets(self):
        self.w.cfg["metricool"]["brand_id"] = SECRET  # the brand matches (the adapter reads the profile's own)
        self.signed()
        real = self.planner.create

        def create(cfg, op, info, media):
            if info["providers"][0]["network"] == "youtube":
                self.planner.sent.append(("create", op))
                raise ConnectionResetError(f"{SECRET} at /Users/someone/token")
            return real(cfg, op, info, media)
        self.planner.create = create
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.turn(self.sync)
        held = self.log("Held")[-1]
        self.assertIn("Partly scheduled", held["entry"])
        self.assertIn("youtube: held for a person to check", held["details"])
        rep = self.report()
        self.assertEqual(rep["state"], "partial")
        self.assertEqual(rep["networks"]["tiktok"]["next_step"], "none")
        self.assertEqual({k: rep["networks"]["youtube"][k] for k in ("state", "unknown", "next_step", "operation")},
                         {"state": "unknown", "unknown": ["create_outcome"], "next_step": "human_check",
                          "operation": self.op("youtube")[:12]})
        self.assertEqual(set(rep["networks"]["youtube"]), {"state", "confirmed", "unknown", "next_step", "operation"})
        everything = out.getvalue() + repr(self.w.outbox()) + json.dumps(self.row()[1]) + repr(self.ops())
        for s in (SECRET, "/Users/someone", "ConnectionResetError"):
            self.assertNotIn(s, everything)

    def test_an_answer_that_breaks_production_names_no_text_and_leaves_the_operation_unknown(self):
        self.signed()
        real = self.planner.create

        class Odd(dict):  # an answer that raises as production reads it, after the create took effect
            def get(self, *_a):
                raise ValueError(SECRET)
        self.planner.create = lambda cfg, op, info, media: Odd(real(cfg, op, info, media))
        self.turn(self.sync)
        details = self.details()
        self.assertIn("tiktok: production stopped on an unexpected error (ValueError)", details)
        self.assertNotIn(SECRET, details + json.dumps(self.row()[1]))
        self.assertEqual(self.report()["networks"]["tiktok"]["unknown"], ["create_outcome"])
        self.assertEqual(self.ops(), [("tiktok", "create", "claimed")])
        del self.planner.create
        self.turn(self.sync)  # settled by the planner's own record of the operation, never sent again
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.lookups, [self.op("tiktok")])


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
