"""OF-003 activation readiness, offline: the readiness check (common.readiness) and the default-off release package write
gate (release.package_write_problems), on synthetic profiles and through the actual package path (publish → sign-off →
sync → release_package). Every external edge is guarded: a socket, a process other than the stand-in Drive commands,
a model call or a request other than to the in-memory Notion fails the test.

  python3 -B tests/test_production_activation.py --counts    prints each scenario's counters as JSON, then exits
"""
import contextlib
import copy
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_production_cost as tpc  # noqa: E402
import test_production_release as tpr  # noqa: E402  (module only: its test classes aren't collected here)
import common  # noqa: E402
import logbook  # noqa: E402
import notion_api  # noqa: E402
import release  # noqa: E402

SECRET = "SYNTHETIC-SECRET-VALUE"  # in every private value of a synthetic profile: it must never be printed
CAL, CAND, LOG = "c" * 31 + "2", "c" * 31 + "1", "c" * 31 + "3"


def no_external(*_a, **_k):
    raise AssertionError("an external call was attempted from an offline test")


def guards() -> list:
    """Patches that make any network or process call fail loudly (subprocess.run is replaced by each fixture itself)."""
    import http.client
    return [mock.patch.object(socket.socket, "connect", no_external), mock.patch.object(socket, "create_connection", no_external),
            mock.patch.object(http.client.HTTPConnection, "connect", no_external),
            mock.patch("subprocess.Popen", no_external), mock.patch("os.system", no_external)]


def start(case: unittest.TestCase, patches) -> None:
    for p in patches:
        p.start()
        case.addCleanup(p.stop)


# ---------- the readiness check, on a synthetic profile ----------

def ready_profile(d: Path) -> dict:
    """A synthetic profile that passes every readiness check. Its private values carry SECRET."""
    for k in ("data", "out"):
        (d / k).mkdir(parents=True, mode=0o700)
    (d / "drive" / "Ready").mkdir(parents=True)
    return {"name": "synthetic", "data": d / "data", "out": d / "out", "drive": {"ready": "Ready"},
            "env": {"NOTION_TOKEN": SECRET, "RCLONE_REMOTE": SECRET, "DRIVE_ROOT": str(d / "drive")},
            "production_review": {"enabled": True, "identities": {"creator": tpr.OSE_ID, "reviewer": tpr.DOT_ID},
                                  "timezone": "America/New_York", "package_writes": True},
            "metricool": {"timezone": "America/New_York", "brand_id": SECRET},
            "approval": {"render_signoff": True},
            "notion": {"calendar_db": CAL, "decisions_view": f"https://www.notion.so/{CAL}?v=2",
                       "log": f"collection://{LOG}", "log_open_view": f"https://www.notion.so/Production-Log-{LOG}?v=1"},
            "live": {"candidates_db": CAND}}


def stub_tools(d: Path) -> list:
    """Stand-in rclone and xattr on PATH, so the dependency check finds them; they are never run."""
    b = d / "bin"
    b.mkdir()
    for n in ("rclone", "xattr"):
        (b / n).write_text("#!/bin/sh\nexit 97\n")
        os.chmod(b / n, 0o700)
    return [mock.patch.dict(os.environ, {"PATH": str(b)})]


class Readiness(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        start(self, guards() + stub_tools(self.d))
        self.cfg = ready_profile(self.d)

    def assert_blocks(self, want: str):
        """The check reports it, never with a configured value, and the write gate stays shut."""
        got = common.readiness(self.cfg)
        self.assertTrue(any(want in w for w in got), got)
        self.assertNotIn(SECRET, "\n".join(got))
        self.assertTrue(release.package_write_problems(self.cfg))
        self.assertIn(want, release.package_write_problems(self.cfg)[0])

    def test_a_ready_profile_passes_and_opens_the_gate(self):
        self.assertEqual(common.readiness(self.cfg), [])
        self.assertEqual(release.package_write_problems(self.cfg), [])

    def test_package_writes_are_off_by_default(self):
        self.assertIs(common.REVIEW_DEFAULTS["package_writes"], False)
        for v in (None, False, "true", 1, "yes"):  # only the value true opens it
            with self.subTest(v=v):
                if v is None:
                    self.cfg["production_review"].pop("package_writes")
                else:
                    self.cfg["production_review"]["package_writes"] = v
                self.assertEqual(release.package_write_problems(self.cfg), [release.WRITES_OFF])

    def test_the_review_switched_off(self):
        self.cfg["production_review"]["enabled"] = False
        self.assert_blocks("production_review.enabled is not true")
        self.cfg.pop("production_review")
        self.assertIn("production_review.enabled is not true", common.readiness(self.cfg))
        self.assertEqual(release.package_write_problems(self.cfg), [release.WRITES_OFF])

    def test_missing_or_bad_identities_fail_closed(self):
        ids = self.cfg["production_review"]["identities"]
        for role in ("creator", "reviewer"):
            for bad, want in ((None, "is missing"), ("", "is missing"), ("   ", "is missing"), (7, "is missing"),
                              (SECRET, "is not a Notion user id"), ("ose-user", "is not a Notion user id"),
                              (tpr.OSE_ID[:-1], "is not a Notion user id"), (tpr.OSE_ID + "0", "is not a Notion user id"),
                              ("0a5e-0000-0000-4000-8000-0000000000a1", "is not a Notion user id"),
                              (f"https://www.notion.so/{tpr.OSE_ID}", "is not a Notion user id")):
                with self.subTest(role=role, bad=bad):
                    keep = dict(ids)
                    if bad is None:
                        ids.pop(role)
                    else:
                        ids[role] = bad
                    self.assert_blocks(f"production_review.identities.{role} {want}")
                    ids.clear(), ids.update(keep)
        self.cfg["production_review"]["identities"] = "not a mapping"
        self.assert_blocks("production_review.identities.creator is missing")

    def test_one_account_cannot_fill_both_roles_whatever_its_case_or_hyphens(self):
        ids = self.cfg["production_review"]["identities"]
        same = [tpr.OSE_ID, tpr.OSE_ID.upper(), tpr.OSE_ID.replace("-", ""), tpr.OSE_ID.replace("-", "").upper(),
                f"  {tpr.OSE_ID}  "]
        for a in same:
            for b in same:
                with self.subTest(creator=a, reviewer=b):
                    ids.update(creator=a, reviewer=b)
                    self.assert_blocks("are the same Notion account")
        ids.update(creator=tpr.OSE_ID.upper(), reviewer=tpr.DOT_ID.replace("-", ""))  # two accounts, any form
        self.assertEqual(common.readiness(self.cfg), [])

    def test_identities_are_given_in_notions_own_form(self):
        ids = self.cfg["production_review"]["identities"]
        for v in (tpr.OSE_ID.upper(), tpr.OSE_ID.replace("-", ""), f" {tpr.OSE_ID.replace('-', '').upper()} "):
            ids["creator"] = v
            self.assertEqual(common.identity(self.cfg, "creator"), tpr.OSE_ID)
        ids["creator"] = "ose-user"  # not an id: as written (it never matches a Notion account, and isn't ready)
        self.assertEqual(common.identity(self.cfg, "creator"), "ose-user")
        ids["creator"] = "  "
        self.assertIsNone(common.identity(self.cfg, "creator"))
        self.assertIsNone(common.identity({}, "creator"))

    def test_each_notion_mapping_is_required_and_names_one_id(self):
        for (sec, key), _ in common.READINESS_MAPPINGS:
            for bad, want in ((None, "is missing"), ("", "is missing"), ("collection://cal", "doesn't name a Notion id"),
                              (f"https://www.notion.so/{SECRET}?v=1", "doesn't name a Notion id"),
                              (CAL[:-2], "doesn't name a Notion id"), (["x"], "is missing")):
                with self.subTest(field=f"{sec}.{key}", bad=bad):
                    keep = copy.deepcopy(self.cfg[sec])
                    if bad is None:
                        self.cfg[sec].pop(key)
                    else:
                        self.cfg[sec][key] = bad
                    self.assert_blocks(f"{sec}.{key} (")
                    self.assertTrue(any(want in w for w in common.readiness(self.cfg)))
                    self.cfg[sec] = keep
        self.cfg.pop("live")
        self.assert_blocks("live.candidates_db (the Live candidates database) is missing")

    def test_mapping_ids_in_any_of_notions_forms(self):
        for v in (CAL, CAL.upper(), f"{CAL[:8]}-{CAL[8:12]}-{CAL[12:16]}-{CAL[16:20]}-{CAL[20:]}",
                  f"https://www.notion.so/{CAL}?v=2", f"https://www.notion.so/Content-Calendar-{CAL}?v=2",
                  f"collection://{CAL}", f"https://www.notion.so/ws/{CAL.upper()}"):
            self.assertEqual(common.notion_ref_uuid(v), common.notion_uuid(CAL), v)
        self.assertIsNone(common.notion_ref_uuid("https://www.notion.so/"))

    def test_the_timezone_must_be_set_real_and_the_planners(self):
        pr, mc = self.cfg["production_review"], self.cfg["metricool"]
        for review, planner, want in ((None, "America/New_York", "production_review.timezone is missing"),
                                      ("America/New_York", None, "metricool.timezone is missing (it would default to UTC)"),
                                      ("America/New_York", "UTC", "metricool.timezone isn't production_review.timezone"),
                                      ("America/New_York", "Europe/London", "isn't production_review.timezone"),
                                      ("Mars/Olympus", "Mars/Olympus", "production_review.timezone isn't a known timezone"),
                                      ("America/New_York", "../etc/passwd", "metricool.timezone isn't a known timezone")):
            with self.subTest(review=review, planner=planner):
                pr["timezone"], mc["timezone"] = review, planner
                self.assert_blocks(want)
        pr["timezone"], mc["timezone"] = "America/New_York", "America/New_York"
        self.assertEqual(common.readiness(self.cfg), [])

    def test_render_sign_off_must_be_on(self):
        self.cfg["approval"]["render_signoff"] = False
        self.assert_blocks("approval.render_signoff is not on")

    def test_private_output(self):
        for key, what in (("data", "data folder"), ("out", "output folder")):
            p = self.cfg[key]
            for mode in (0o755, 0o750, 0o705, 0o770, 0o701):
                with self.subTest(key=key, mode=oct(mode)):
                    os.chmod(p, mode)
                    self.assert_blocks(f"the workspace {what} can be read or written by other users")
            os.chmod(p, 0o700)
            link = self.d / f"{key}-link"
            link.symlink_to(p)
            self.cfg[key] = link
            self.assert_blocks(f"the workspace {what} isn't a real folder")
            self.cfg[key] = self.d / "missing"
            self.assert_blocks(f"the workspace {what} doesn't exist")
            self.cfg[key] = None
            self.assert_blocks(f"the workspace {what} isn't set")
            self.cfg[key] = p
        self.assertEqual(common.readiness(self.cfg), [])

    def test_missing_dependencies(self):
        for k in ("NOTION_TOKEN", "RCLONE_REMOTE", "DRIVE_ROOT"):
            with self.subTest(env=k):
                keep = self.cfg["env"].pop(k)
                self.assert_blocks(f"{k} (")
                self.cfg["env"][k] = "  "
                self.assert_blocks(f"{k} (")
                self.cfg["env"][k] = keep
        self.cfg["drive"].pop("ready")
        self.assert_blocks("drive.ready (the Drive ready folder) is missing")
        self.cfg["drive"]["ready"] = "Elsewhere"
        self.assert_blocks("the Drive ready folder (drive.ready under DRIVE_ROOT) isn't on this Mac")
        self.cfg["drive"]["ready"] = "Ready"
        with mock.patch.dict(os.environ, {"PATH": str(self.d / "nothing")}), \
                mock.patch.object(common, "READINESS_TOOLS", (("rclone", str(self.d / "none" / "rclone")),
                                                              ("xattr", str(self.d / "none" / "xattr")))):
            self.assert_blocks("rclone isn't installed on this Mac")
            self.assert_blocks("xattr isn't installed on this Mac")

    def test_nothing_it_says_carries_a_value(self):
        c = self.cfg
        c["production_review"]["identities"] = {"creator": SECRET, "reviewer": SECRET}
        c["production_review"]["timezone"] = SECRET
        c["metricool"]["timezone"] = SECRET
        c["notion"] = {k: f"https://{SECRET}/x" for k in c["notion"]}
        c["live"]["candidates_db"] = SECRET
        c["drive"]["ready"] = SECRET
        os.chmod(c["data"], 0o777)
        got = common.readiness(c)
        self.assertGreaterEqual(len(got), 10)
        ok, text = common.readiness_report(c, None)
        self.assertFalse(ok)
        for s in [*got, text, *release.package_write_problems(c)]:
            self.assertNotIn(SECRET, s)
            self.assertNotIn(str(self.d), s)

    def test_it_reads_only(self):
        """No service call and nothing made or changed: the folders it looks at are as they were."""
        before = sorted((str(p), p.stat().st_mode) for p in self.d.rglob("*"))
        with mock.patch("urllib.request.urlopen", no_external), mock.patch("common.claude_cli", no_external), \
                mock.patch("subprocess.run", no_external):
            common.readiness(self.cfg)
            common.readiness_report(self.cfg, None)
        self.assertEqual(sorted((str(p), p.stat().st_mode) for p in self.d.rglob("*")), before)

    def test_other_profiles_are_left_as_they_are(self):
        other = {"name": "other", "metricool": {"timezone": "Europe/London"}}
        self.assertFalse(common.one_pass(other))
        self.assertIsNone(common.identity(other, "creator"))
        self.assertEqual(release.package_write_problems(other), [release.WRITES_OFF])
        self.assertEqual(common.tz_name(other), "Europe/London")  # the review's timezone changes nothing else


class ReadinessCommand(unittest.TestCase):
    """`python3 -B engine/common.py readiness <name>`: on a synthetic pipelines folder, read only."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        start(self, guards() + stub_tools(self.d))
        pdir = self.d / "pipelines" / "syn"
        pdir.mkdir(parents=True)
        prof = ready_profile(self.d / "prof")
        self.ready = self.d / "drive" / "Ready"
        self.ready.mkdir(parents=True)
        js = {k: v for k, v in prof.items() if k not in ("name", "data", "out", "env")}
        (pdir / "pipeline.json").write_text(json.dumps(js))
        (pdir / "local.env").write_text(f"NOTION_TOKEN={SECRET}\nRCLONE_REMOTE={SECRET}\nDRIVE_ROOT={self.d / 'drive'}\n")
        start(self, [mock.patch.object(common, "ROOT", self.d), mock.patch.object(common, "PIPELINES", self.d / "pipelines")])

    def run_cmd(self, planner=None) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(release, "PLANNER", planner), contextlib.redirect_stdout(out):
            code = common.readiness_main("syn")
        return code, out.getvalue()

    def test_it_creates_nothing_and_prints_no_value(self):
        code, text = self.run_cmd()
        self.assertEqual(code, 1)
        self.assertFalse((self.d / "workspace").exists(), "the check made the workspace folders")
        self.assertIn("NOT READY: the workspace data folder doesn't exist", text)
        self.assertIn("package writes: on", text)
        self.assertIn("planner adapter: none installed", text)
        self.assertIn("result: no package can reach the planner", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(str(self.d), text)

    def test_ready_only_with_writes_on_every_check_passed_and_an_adapter(self):
        ws = self.d / "workspace" / "syn"
        for k in ("data", "out"):
            (ws / k).mkdir(parents=True, mode=0o700)
        code, text = self.run_cmd(None)
        self.assertEqual((code, "every readiness check passed" in text), (1, True))
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual(code, 0, text)
        self.assertIn("result: packages may be released", text)
        js = json.loads((self.d / "pipelines" / "syn" / "pipeline.json").read_text())
        js["production_review"]["package_writes"] = False
        (self.d / "pipelines" / "syn" / "pipeline.json").write_text(json.dumps(js))
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual(code, 1)
        self.assertIn("package writes: off", text)


# ---------- the gate on the actual package path ----------

class CountingPlanner(tpr.Planner):
    """The in-memory adapter contract, counting reads too."""

    def __init__(self):
        super().__init__()
        self.reads = 0

    def read(self, cfg):
        self.reads += 1
        return super().read(cfg)

    def tally(self) -> dict:
        return {"reads": self.reads, "creates": [c for c in self.calls if c[0] == "create"],
                "schedules": [c for c in self.calls if c[0] == "schedule"]}


def last_release(meta: dict) -> str | None:
    """The state the latest release attempt recorded for the post."""
    rel = list((meta.get("release") or {}).values())
    return rel[-1]["state"] if rel else None


class Path_(tpr.Post):
    """tpr.Post (the real publish → sign-off → sync → release_package path) with a counting adapter installed and every
    external edge guarded."""
    WRITES = False

    def setUp(self):
        start(self, guards())
        super().setUp()
        self.planner = CountingPlanner()
        start(self, [mock.patch.object(release, "PLANNER", self.planner),
                     mock.patch.object(release, "media_sha256", lambda url, cache: self.planner.shas.get(url))])

    def sh(self, cmd, **kw):
        """Only Drive reads, answered by the fixture's stand-ins (a file's ID, its checksum, a folder listing); anything
        else (sharing a link, moving a file, a model, another tool) is an external call."""
        name = Path(cmd[0]).name
        if not ((name == "xattr" and cmd[1] == "-p") or (name == "rclone" and cmd[1] in ("md5sum", "lsjson"))):
            raise AssertionError(f"an external call was attempted: {cmd[:2]}")
        return super().sh(cmd, **kw)

    def nothing_reached_the_planner(self):
        self.assertEqual(self.planner.tally(), {"reads": 0, "creates": [], "schedules": []})
        self.assertEqual(self.planner.posts, {})

    def writes_off(self) -> list:
        return [r for r in self.log("Blocked") if "release package writes are off" in r["entry"]]

    def counts(self) -> dict:
        return {**{k: (v if isinstance(v, int) else len(v)) for k, v in self.planner.tally().items()},
                "model_calls": len(self.w.model.calls), "notion_writes": len(self.w.notion.writes()),
                "state": self.row()[0], "log_rows": len(self.w.outbox())}


class GateShut(Path_):
    """Package writes off (the default): packages are still made for private review and signed off, but nothing reaches
    the planner, though a valid deterministic adapter is installed."""

    def test_cold(self):
        pk = self.signed()
        self.turn(self.sync)
        self.nothing_reached_the_planner()
        self.assertEqual(self.w.model.calls, [])
        st, meta = self.row()
        self.assertEqual(st, "package")
        self.assertEqual(last_release(meta), "disabled")
        b = self.writes_off()
        self.assertEqual(len(b), 1)
        self.assertEqual(b[0]["for"], "Ose")
        self.assertIn(f"Every check on the card passed for package {pk['digest'][:12]}", b[0]["details"])
        self.assertIn(release.WRITES_OFF, b[0]["details"])
        self.assertFalse([c for c in self.shell if "link" in c], "nothing is shared by link")
        self.assertEqual(self.heads(), [f"Release package v1 · {pk['digest'][:12]}"])  # private review goes on

    def test_unchanged(self):
        self.signed()
        self.turn(self.sync)
        for _ in range(3):
            self.turn(self.publish, lambda: self.w.run_check(self.ready), self.sync)
            self.assertEqual((self.w.model.calls, self.w.notion.writes()), ([], []))
        self.nothing_reached_the_planner()
        self.assertEqual(len(self.writes_off()), 1)  # reported once

    def test_one_edit(self):
        old = self.signed()
        self.turn(self.sync)
        self.w.notion.edit_line(self.pid, "The first set is the whole trick.", "Do the first set.", last=False)
        self.turn(self.publish)
        new = self.row()[1]["package"]
        self.assertNotEqual(new["digest"], old["digest"])
        self.turn(self.sync)
        self.assertIn("no sign-off for this package", self.log("Held")[-1]["details"])
        self.sign(new)
        self.turn(self.sync)
        self.nothing_reached_the_planner()
        self.assertEqual(len(self.writes_off()), 2)  # one report per package
        self.assertIn(new["digest"][:12], self.writes_off()[-1]["details"])

    def test_withdrawal(self):
        pk = self.signed()
        self.turn(self.sync)
        self.w.notion.set(self.pid, "Publish decision", "Hold")
        self.turn(self.sync)
        self.assertEqual(len([r for r in self.log("Held") if r["entry"].startswith("Hold:")]), 1)
        for b in [b for b in self.w.notion.blocks[self.pid] if self.w.notion.text(b) in
                  (release.package_line(self.w.cfg, pk), release.release_line(self.w.cfg, pk))]:
            self.w.notion.blocks[self.pid].remove(b)  # the creator takes the sign-off back
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.turn(self.sync)
        held = self.log("Held")[-1]["details"]  # the missing authority is reported, before the write gate
        self.assertIn("in the Founder sign-off section", held)
        self.assertNotIn(release.WRITES_OFF, held)
        self.assertEqual(len(self.writes_off()), 1)
        self.assertEqual(last_release(self.row()[1]), "blocked")
        self.nothing_reached_the_planner()

    def test_an_adapter_is_never_chosen_or_called(self):
        self.signed()
        for adapter in (self.planner, mock.Mock(deterministic=True), mock.Mock(deterministic=False), None):
            with self.subTest(adapter=adapter), mock.patch.object(release, "PLANNER", adapter):
                self.turn(self.sync)
                if isinstance(adapter, mock.Mock):
                    self.assertEqual(adapter.method_calls, [])
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        meta = self.row()[1]
        given = mock.Mock(deterministic=True)  # even an adapter handed in directly
        r = release.release_package(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", meta, adapter=given)
        con.close()
        self.assertEqual((r["state"], given.method_calls), ("disabled", []))
        self.nothing_reached_the_planner()


class GateOpen(Path_):
    """Package writes on and the profile ready: released exactly once. Any readiness error keeps it shut."""
    WRITES = True

    def test_cold_then_unchanged(self):
        self.signed()
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(self.planner.calls, [("create", "tiktok"), ("schedule", "tiktok"), ("create", "youtube"),
                                              ("schedule", "youtube")])
        self.planner.calls.clear()
        reads = self.planner.reads
        for _ in range(2):
            self.turn(self.publish, self.sync)
            self.assertEqual((self.w.model.calls, self.w.notion.writes()), ([], []))
        self.assertEqual((self.planner.calls, self.planner.reads), ([], reads))

    def test_identities_in_any_form_still_sign_off(self):
        self.w.cfg["production_review"]["identities"] = {"creator": tpr.OSE_ID.replace("-", "").upper(),
                                                         "reviewer": tpr.DOT_ID.upper()}
        self.signed()
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")

    BREAK = {  # one readiness error each, with what the check says
        "same account": (lambda c: c["production_review"]["identities"].update(reviewer=tpr.OSE_ID.upper()),
                         "are the same Notion account"),
        "bad creator id": (lambda c: c["production_review"]["identities"].update(creator="ose-user"),
                           "identities.creator is not a Notion user id"),
        "missing reviewer": (lambda c: c["production_review"]["identities"].pop("reviewer"), "identities.reviewer is missing"),
        "bad mapping": (lambda c: c["notion"].update(calendar_db="collection://cal"), "notion.calendar_db"),
        "missing mapping": (lambda c: c["live"].pop("candidates_db"), "live.candidates_db"),
        "timezone": (lambda c: c["production_review"].update(timezone="Europe/London"), "isn't production_review.timezone"),
        "no timezone": (lambda c: c["production_review"].pop("timezone"), "production_review.timezone is missing"),
        "shared output": (lambda c: os.chmod(c["out"], 0o755), "output folder can be read or written by other users"),
        "no rclone remote": (lambda c: c["env"].pop("RCLONE_REMOTE"), "RCLONE_REMOTE"),
        "writes off": (lambda c: c["production_review"].update(package_writes=False), release.WRITES_OFF),
    }

    def test_a_readiness_error_blocks_even_with_a_valid_adapter(self):
        base = copy.deepcopy({k: self.w.cfg[k] for k in ("production_review", "notion", "live", "env")})
        self.signed()
        for name, (brk, want) in self.BREAK.items():
            with self.subTest(name):
                brk(self.w.cfg)
                self.assertIn(want, release.package_write_problems(self.w.cfg)[0])
                self.turn(self.sync)
                self.nothing_reached_the_planner()
                self.assertEqual(self.w.model.calls, [])
                self.assertNotEqual(self.row()[0], "scheduled")
                for k, v in copy.deepcopy(base).items():
                    self.w.cfg[k] = v
                os.chmod(self.w.cfg["out"], 0o700)
        self.turn(self.sync)  # put right: released
        self.assertEqual(self.row()[0], "scheduled")

    def test_without_an_adapter_nothing_is_read_or_written(self):
        self.signed()
        with mock.patch.object(release, "PLANNER", None):
            self.turn(self.sync)
        self.nothing_reached_the_planner()
        self.assertEqual(last_release(self.row()[1]), "dependency")

    def shut_after_first_create(self, shut):
        def on_read():
            if self.planner.calls == [("create", "tiktok")]:
                shut(self.w.cfg)
        self.planner.on_read = on_read
        self.signed()
        self.turn(self.sync)
        return self.row()

    def test_the_gate_shut_after_a_create_stops_before_the_next_write(self):
        st, meta = self.shut_after_first_create(lambda c: c["production_review"].update(package_writes=False))
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertEqual(last_release(meta), "partial")
        self.assertIn(release.WRITES_OFF, self.log("Held")[-1]["details"])

    def test_a_readiness_error_after_a_create_stops_before_the_next_write(self):
        st, meta = self.shut_after_first_create(lambda c: os.chmod(c["data"], 0o755))
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("data folder can be read or written by other users", self.log("Held")[-1]["details"])
        os.chmod(self.w.cfg["data"], 0o700)


class LegacyDraft:
    """A live highlight that was already in Metricool before the review: held, whether package writes are on or off."""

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
        self.before = copy.deepcopy(self.planner.posts)

    def test_it_never_falls_through_to_sharing_swaps_or_scheduling(self):
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        with mock.patch("revise.swap_into_metricool") as swap, mock.patch("sync.release") as old_release, \
                mock.patch("sync.release_package") as package, mock.patch("sync.align_copy") as align, \
                mock.patch("sync.set_schedule") as move, mock.patch("publish.share_anyone_with_link") as share, \
                mock.patch("revise.share_anyone_with_link") as share_r:
            for decision in ("Schedule", "Hold", "Schedule"):
                self.w.notion.set(self.pid, "Publish decision", decision)
                self.turn(self.publish, lambda: self.w.run_check(self.ready), self.sync)
            self.assertEqual([m.call_count for m in (swap, old_release, package, align, move, share, share_r)], [0] * 7)
        self.assertEqual(len([r for r in self.log("Blocked") if r["entry"].startswith("Live highlight held")]), 1)
        self.assertEqual(self.planner.tally(), {"reads": 0, "creates": [], "schedules": []})
        self.assertEqual(self.planner.posts, self.before)
        self.assertEqual(self.w.model.calls, [])
        status, meta = self.row()
        self.assertEqual((status, meta.get("package")), ("draft", None))
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.assertEqual(logbook.live_route(self.w.cfg, con, self.key), "legacy")
        con.close()


class LegacyWritesOff(LegacyDraft, Path_):
    WRITES = False


class LegacyWritesOn(LegacyDraft, Path_):
    WRITES = True


# ---------- a reused format, through to its own package ----------

TALK_B = "My shoulders feel better since I slowed down every rep. I take three seconds on the way down. Nothing fancy at all."
REUSE = "Why I Slow Down Reps"


class ReusedFormat(Path_):
    """A clip that reuses the reviewer's approved format still gets its own exact plan, render, package and sign-off;
    with package writes off nothing of it reaches the planner, with them on it goes out once."""

    def setUp(self):
        found = copy.deepcopy(tpc.FOUND)
        found["candidates"].append({"kind": "Mindset", "title": REUSE, "start": 200.0, "end": 209.0, "set": None,
                                    "opening": "My shoulders feel better", "closing": "Nothing fancy at all.",
                                    "payoff": "a clear answer", "shown": "talking to camera", "others": None, "trims": []})
        start(self, [mock.patch.object(tpc, "WORDS", tpc.WORDS + tpc.talk(TALK_B, 200.0)),
                     mock.patch.object(tpc, "FOUND", found)])
        super().setUp()

    def reuse(self):
        w = self.w
        w.log_row("Format: talk", ref=self.key)
        self.turn(w.watch)
        fmt = next(p["id"] for p in w.notion.cards() if notion_api.prop(p, "Name").startswith("Reusable format: talk"))
        w.approve(fmt)
        self.turn(w.watch)
        row = next(p["id"] for p in w.notion.rows(tpc.CAND_DB) if REUSE in notion_api.prop(p, "Candidate"))
        w.notion.set(row, "Why", "format: talk v1")
        w.notion.set(row, "Decision", "Keep")
        self.turn(w.watch)
        plan = next(x for x in w.plans() if x["plan"]["title"] == REUSE)
        self.assertEqual(plan["plan"]["format_use"]["format"], "talk v1")
        self.pid, self.key = w.card(REUSE), plan["key"]
        w.approve(self.pid)
        self.turn(lambda: w.run_check(self.ready))
        self.assertEqual(next(x for x in w.plans() if x["key"] == self.key)["status"], "rendered")
        return self.signed()

    def test_writes_off(self):
        pk = self.reuse()
        self.turn(self.sync)
        self.nothing_reached_the_planner()
        self.assertEqual(self.row()[0], "package")
        self.assertIn(pk["digest"][:12], self.writes_off()[-1]["details"])

    def test_writes_on(self):
        self.w.cfg["production_review"]["package_writes"] = True
        self.reuse()
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.planner.tally()["schedules"]), 2)


# ---------- counters, for the report ----------

def counts() -> dict:
    """Each scenario's counters on the actual path, writes off and on: planner reads, creates and schedules and log rows
    over the whole story; model calls and Notion writes in its last step; the post's state at the end."""
    out = {}

    class Probe(Path_):
        def runTest(self):
            pass

    class ProbeFormat(ReusedFormat):
        def runTest(self):
            pass
    edit = "The first set is the whole trick.", "Do the first set."
    for writes in (False, True):
        for name, story, kind in (
                ("cold", lambda t: (t.signed(), t.turn(t.sync)), Probe),
                ("unchanged", lambda t: (t.signed(), t.turn(t.sync), t.turn(t.publish, t.sync)), Probe),
                ("one edit", lambda t: (t.signed(), t.w.notion.edit_line(t.pid, *edit, last=False), t.turn(t.publish),
                                        t.sign(), t.turn(t.sync)), Probe),  # a new package, signed off again
                ("reused format", lambda t: (t.reuse(), t.turn(t.sync)), ProbeFormat),
                ("withdrawal", lambda t: (t.signed(), t.w.notion.set(t.pid, "Publish decision", "Hold"), t.turn(t.sync)),
                 Probe)):
            kind.WRITES = writes
            t = kind()
            t.setUp()
            try:
                story(t)
                out[f"{name} · writes {'on' if writes else 'off'}"] = t.counts()
            finally:
                t.doCleanups()
    return out


if __name__ == "__main__" and "--counts" in sys.argv:
    print(json.dumps(counts(), indent=1))
    sys.exit()


if __name__ == "__main__":
    unittest.main()
