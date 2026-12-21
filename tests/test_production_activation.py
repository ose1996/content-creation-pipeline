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
import sync  # noqa: E402

REAL_METRICOOL = sync.metricool  # the fixtures stand in for the planner pass; the maintenance tests run the real one

SECRET = "SYNTHETIC-SECRET-VALUE"  # in every private value of a synthetic profile: it must never be printed
CAL, CAND, LOG = "c" * 31 + "2", "c" * 31 + "1", "c" * 31 + "3"


TRIPS: list = []  # every guard that fired, kept even when the code under test catches the error it raises


def no_external(*_a, **_k):
    TRIPS.append(_a[:1])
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
            for bad, want in ((None, "is missing"), ("", "is missing"), ("   ", "is missing"), (["x"], "is missing"),
                              (7, "is missing"), ({"id": CAL}, "is missing"),
                              ("collection://cal", "doesn't name a Notion id"),
                              (f"https://www.notion.so/{SECRET}?v=1", "doesn't name a Notion id"),
                              (CAL[:-2], "doesn't name a Notion id"), (CAL + "0", "doesn't name a Notion id")):
                with self.subTest(field=f"{sec}.{key}", bad=bad):
                    keep = copy.deepcopy(self.cfg[sec])
                    if bad is None:
                        self.cfg[sec].pop(key)
                    else:
                        self.cfg[sec][key] = bad
                    self.assert_blocks(f"{sec}.{key} {want}")
                    self.cfg[sec] = keep
        self.cfg.pop("live")
        self.assert_blocks("live.candidates_db is missing")

    def test_mapping_ids_in_any_of_notions_forms(self):
        """notion_ref_uuid names the one id a link names, whatever its form; readiness then requires production's own
        code to arrive at that same id (test_uppercase_mismatched_and_malformed_references)."""
        for v in (CAL, CAL.upper(), f"{CAL[:8]}-{CAL[8:12]}-{CAL[12:16]}-{CAL[16:20]}-{CAL[20:]}",
                  f"https://www.notion.so/{CAL}?v=2", f"https://www.notion.so/Content-Calendar-{CAL}?v=2",
                  f"collection://{CAL}", f"https://www.notion.so/ws/{CAL.upper()}"):
            self.assertEqual(common.notion_ref_uuid(v), common.notion_uuid(CAL), v)
        self.assertIsNone(common.notion_ref_uuid("https://www.notion.so/"))

    def test_accepted_references_are_read_by_productions_code_as_that_same_id(self):
        """Every form readiness accepts is read by the actual consumers (notion_api.page_id for a database or view,
        sync.page_id for a view, the text after "//" for the log's data source) as exactly the id readiness checked."""
        import sync
        hy = lambda h: f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"  # noqa: E731
        forms = {("notion", "calendar_db"): [CAL, hy(CAL), f"https://www.notion.so/{CAL}?v=2"],
                 ("notion", "decisions_view"): [f"https://www.notion.so/{CAL}?v=2",
                                                f"https://www.notion.so/Content-Calendar-{CAL}?v=2",
                                                f"https://www.notion.so/ws/{hy(CAL)}?v=2"],
                 ("notion", "log"): [f"collection://{LOG}", f"collection://{hy(LOG)}", LOG],
                 ("notion", "log_open_view"): [f"https://www.notion.so/{LOG}?v=1",
                                               f"https://www.notion.so/Production-Log-{hy(LOG)}?v=1"],
                 ("live", "candidates_db"): [CAND, hy(CAND), f"collection://{CAND}"]}
        kinds = dict(common.READINESS_MAPPINGS)
        for (sec, key), values in forms.items():
            want = {"calendar_db": CAL, "decisions_view": CAL, "log": LOG, "log_open_view": LOG, "candidates_db": CAND}[key]
            for v in values:
                with self.subTest(field=f"{sec}.{key}", v=v):
                    keep = self.cfg[sec][key]
                    self.cfg[sec][key] = v
                    self.assertEqual(common.readiness(self.cfg), [])
                    if kinds[(sec, key)] == "database":
                        self.assertEqual((notion_api.page_id(v), sync.page_id(v.split("?")[0])), (want, want))
                    else:
                        self.assertEqual(v.split("//")[-1].replace("-", ""), want)
                    self.cfg[sec][key] = keep

    def test_uppercase_mismatched_and_malformed_references(self):
        """A reference production's code would read as another id, or as none, fails closed; so does a view that isn't
        a view of its database, or two databases that are one."""
        usable = "isn't usable as production reads it"
        other = "e" * 32
        cases = (  # (field, value, what readiness says)
            (("notion", "calendar_db"), CAL.upper(), f"notion.calendar_db {usable}"),
            (("notion", "decisions_view"), f"https://www.notion.so/{CAL.upper()}?v=2", f"notion.decisions_view {usable}"),
            (("notion", "log"), f"collection://{LOG.upper()}", f"notion.log {usable}"),
            (("notion", "log_open_view"), f"https://www.notion.so/Production-Log-{LOG.upper()}?v=1",
             f"notion.log_open_view {usable}"),
            (("live", "candidates_db"), CAND.upper(), f"live.candidates_db {usable}"),
            (("notion", "calendar_db"), f"{CAL[:16].upper()}{CAL[16:]}", f"notion.calendar_db {usable}"),  # mixed case
            (("notion", "calendar_db"), f" {CAL}", f"notion.calendar_db {usable}"),  # spaces production would keep
            (("notion", "log"), f"collection://{LOG} ", f"notion.log {usable}"),
            (("notion", "log"), f"https://www.notion.so/{LOG}", f"notion.log {usable}"),  # not a data source reference
            (("notion", "decisions_view"), f"https://www.notion.so/{CAL}/{other}?v=2", f"notion.decisions_view {usable}"),
            (("notion", "decisions_view"), f"https://www.notion.so/{LOG}?v=2",
             "notion.decisions_view doesn't target notion.calendar_db"),
            (("notion", "log_open_view"), f"https://www.notion.so/{CAL}?v=1", "notion.log_open_view doesn't target notion.log"),
            (("notion", "log_open_view"), f"https://www.notion.so/{other}?v=1",
             "notion.log_open_view doesn't target notion.log"),
            (("live", "candidates_db"), CAL, "notion.calendar_db and live.candidates_db name the same Notion database"),
        )
        for (sec, key), v, want in cases:
            with self.subTest(field=f"{sec}.{key}", v=v):
                keep = self.cfg[sec][key]
                self.cfg[sec][key] = v
                self.assert_blocks(want)
                for s in common.readiness(self.cfg):
                    self.assertNotIn(CAL, s.lower()), self.assertNotIn(LOG, s.lower()), self.assertNotIn(other, s)
                self.cfg[sec][key] = keep
        self.cfg["notion"].update(log=f"collection://{CAL}", log_open_view=f"https://www.notion.so/{CAL}?v=1")
        self.assert_blocks("notion.calendar_db and notion.log name the same Notion database")
        self.cfg["notion"] = {k: v.upper() for k, v in ready_profile(self.d / "again")["notion"].items()}
        got = common.readiness(self.cfg)
        self.assertEqual(sorted(w for w in got if w.startswith("notion.")),
                         sorted(f"notion.{k} {usable} (one lowercase Notion id)" for k in self.cfg["notion"]))

    def test_the_timezone_must_be_eastern_time_for_both(self):
        pr, mc = self.cfg["production_review"], self.cfg["metricool"]
        et = "isn't Eastern Time (America/New_York)"
        for review, planner, want in ((None, "America/New_York", ["production_review.timezone is missing"]),
                                      ("America/New_York", None, ["metricool.timezone is missing"]),
                                      ("UTC", "UTC", [f"production_review.timezone {et}", f"metricool.timezone {et}"]),
                                      ("America/New_York", "UTC", [f"metricool.timezone {et}"]),
                                      ("Europe/London", "Europe/London", [f"production_review.timezone {et}",
                                                                          f"metricool.timezone {et}"]),
                                      ("US/Eastern", "America/New_York", [f"production_review.timezone {et}"]),
                                      ("America/New_York", "EST5EDT", [f"metricool.timezone {et}"]),
                                      (" America/New_York", "America/New_York", [f"production_review.timezone {et}"]),
                                      ("america/new_york", "America/New_York", [f"production_review.timezone {et}"]),
                                      ("Mars/Olympus", "America/New_York", [f"production_review.timezone {et}"]),
                                      ("America/New_York", "../etc/passwd", [f"metricool.timezone {et}"]),
                                      (["America/New_York"], "America/New_York", ["production_review.timezone is missing"])):
            with self.subTest(review=review, planner=planner):
                pr["timezone"], mc["timezone"] = review, planner
                for w in want:
                    self.assert_blocks(w)
                said = [w for w in common.readiness(self.cfg) if "timezone" in w]
                self.assertEqual(sorted(said), sorted(want))
                for s in said:  # never the value configured
                    for v in (review, planner):
                        if isinstance(v, str) and v.strip() != "America/New_York":
                            self.assertNotIn(v.strip(), s)
        pr["timezone"], mc["timezone"] = "America/New_York", "America/New_York"
        self.assertEqual(common.readiness(self.cfg), [])

    def test_without_eastern_time_zone_data_it_is_not_ready(self):
        def none(key):
            raise LookupError(key)
        with mock.patch("zoneinfo.ZoneInfo", none):
            self.assert_blocks("the time zone data for America/New_York isn't on this Mac")

    def test_render_sign_off_must_be_literally_true(self):
        for v in (False, None, "false", "true", "True", 1, "yes", [True], {"on": True}):
            with self.subTest(v=v):
                self.cfg["approval"]["render_signoff"] = v
                self.assert_blocks("approval.render_signoff is not true")
        self.cfg["approval"].pop("render_signoff")
        self.assert_blocks("approval.render_signoff is not true")
        self.cfg.pop("approval")
        self.assert_blocks("approval.render_signoff is not true")
        self.cfg["approval"] = {"render_signoff": True}
        self.assertEqual(common.readiness(self.cfg), [])

    def test_a_metricool_brand_is_required(self):
        for v in (None, "", "   ", 0, -3, False, True, [], {}, [SECRET]):
            with self.subTest(v=v):
                self.cfg["metricool"]["brand_id"] = v
                self.assert_blocks("metricool.brand_id is missing")
        self.cfg["metricool"].pop("brand_id")
        self.assert_blocks("metricool.brand_id is missing")
        for v in (SECRET, 4321):
            self.cfg["metricool"]["brand_id"] = v
            self.assertEqual(common.readiness(self.cfg), [])

    def test_malformed_sections_are_blockers_by_field_never_a_crash(self):
        for name in common.READINESS_SECTIONS:
            for bad in (SECRET, [SECRET], 7, True):
                with self.subTest(section=name, bad=bad):
                    keep = copy.deepcopy(self.cfg.get(name))
                    self.cfg[name] = bad
                    if name == "production_review":  # package_writes can't be true in it: the gate says writes are off
                        self.assertIn("production_review isn't a mapping", common.readiness(self.cfg))
                        self.assertEqual(release.package_write_problems(self.cfg), [release.WRITES_OFF])
                    else:
                        self.assert_blocks(f"{name} isn't a mapping")
                    self.assertNotIn(SECRET, "\n".join(release.package_write_problems(self.cfg)))
                    ok, text = common.readiness_report(self.cfg, mock.Mock(deterministic=True))
                    self.assertFalse(ok)
                    self.assertNotIn(SECRET, text)
                    self.cfg[name] = keep
        self.cfg["production_review"]["identities"] = [SECRET]
        self.assert_blocks("production_review.identities isn't a mapping")
        for bad in (None, [], SECRET, 7):
            want = ["the profile isn't a mapping"] if bad is not None else None
            got = common.readiness(bad)
            self.assertTrue(got)
            if want:
                self.assertEqual(got, want)
            self.assertEqual(release.package_write_problems(bad), [release.WRITES_OFF])
            self.assertFalse(common.readiness_report(bad, mock.Mock(deterministic=True))[0])

    def test_an_exception_in_a_check_is_a_blocker_by_field(self):
        def boom(*_a, **_k):
            raise RuntimeError(f"{SECRET} at {self.d}")
        for target, want in (("tool_path", "tools couldn't be checked"), ("notion_ref_uuid", "notion couldn't be checked"),
                             ("notion_uuid", "production_review couldn't be checked"),
                             ("_private_folder_problem", "the workspace folders couldn't be checked"),
                             ("ready_dir", "drive.ready couldn't be checked")):
            with self.subTest(target=target), mock.patch.object(common, target, boom):
                self.assert_blocks(want)
                ok, text = common.readiness_report(self.cfg, mock.Mock(deterministic=True))
                self.assertFalse(ok)
                self.assertIn(f"NOT READY: {want}", text)
                self.assertNotIn(SECRET, text), self.assertNotIn(str(self.d), text)
        with mock.patch.object(common, "readiness", boom):  # the gate's last guard
            self.assertEqual(release.package_write_problems(self.cfg), [release.NOT_READY + "readiness couldn't be checked"])
        planner = mock.Mock()
        type(planner).deterministic = mock.PropertyMock(side_effect=RuntimeError(SECRET))
        ok, text = common.readiness_report(self.cfg, planner)
        self.assertEqual((ok, "planner adapter: none installed" in text), (False, True))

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
                self.assert_blocks(f"{k} is missing from local.env")
                self.cfg["env"][k] = "  "
                self.assert_blocks(f"{k} is missing from local.env")
                self.cfg["env"][k] = keep
        self.cfg["drive"].pop("ready")
        self.assert_blocks("drive.ready is missing")
        self.cfg["drive"]["ready"] = ["Ready"]
        self.assert_blocks("drive.ready is missing")
        self.cfg["drive"]["ready"] = "Elsewhere"
        self.assert_blocks("drive.ready isn't on this Mac under DRIVE_ROOT")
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
        c["metricool"]["brand_id"] = f"  {SECRET}  "
        c["approval"]["render_signoff"] = SECRET
        c["name"], c["preset"] = f"{SECRET}-profile", f"{SECRET}-preset"
        os.chmod(c["data"], 0o777)
        got = common.readiness(c)
        self.assertGreaterEqual(len(got), 10)
        ok, text = common.readiness_report(c, None)
        self.assertFalse(ok)
        for s in [*got, text, *release.package_write_problems(c)]:
            self.assertNotIn(SECRET, s)
            self.assertNotIn(str(self.d), s)
        self.cfg = ready_profile(self.d / "named")
        self.cfg["name"] = "synthetic-profile-name"
        ok, text = common.readiness_report(self.cfg, mock.Mock(deterministic=True))
        self.assertTrue(ok)
        self.assertNotIn("synthetic-profile-name", text)
        self.assertEqual(text.splitlines()[0], "release package readiness (offline)")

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

    NAME = f"{SECRET}-profile"  # the profile's name is never printed either

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        start(self, guards() + stub_tools(self.d))
        self.pdir = pdir = self.d / "pipelines" / self.NAME
        pdir.mkdir(parents=True)
        prof = ready_profile(self.d / "prof")
        self.ready = self.d / "drive" / "Ready"
        self.ready.mkdir(parents=True)
        js = {k: v for k, v in prof.items() if k not in ("name", "data", "out", "env")}
        (pdir / "pipeline.json").write_text(json.dumps(js))
        (pdir / "local.env").write_text(f"NOTION_TOKEN={SECRET}\nRCLONE_REMOTE={SECRET}\nDRIVE_ROOT={self.d / 'drive'}\n")
        start(self, [mock.patch.object(common, "ROOT", self.d), mock.patch.object(common, "PIPELINES", self.d / "pipelines")])

    def run_cmd(self, planner=None, name=None) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(release, "PLANNER", planner), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = common.readiness_main(name or self.NAME)
        self.assertEqual(err.getvalue(), "")  # nothing on stderr: no traceback, no message from loading
        text = out.getvalue()
        for s in (SECRET, str(self.d), os.path.realpath(self.d), "Traceback", "/tmp/", "/var/", "/Users/", "local.env:"):
            self.assertNotIn(s, text)
        return code, text

    def edit(self, change):
        js = json.loads((self.pdir / "pipeline.json").read_text())
        change(js)
        (self.pdir / "pipeline.json").write_text(json.dumps(js))

    def failed_to_load(self, code, text):
        self.assertEqual(code, 1)
        self.assertEqual(text, "release package readiness (offline)\n"
                               f"NOT READY: {common.READINESS_UNREADABLE}\nresult: no package can reach the planner\n")

    def test_a_profile_that_cant_be_loaded_is_a_blocker_without_its_name_preset_or_path(self):
        self.failed_to_load(*self.run_cmd(mock.Mock(deterministic=True), name=f"{SECRET}-missing"))
        self.failed_to_load(*self.run_cmd(mock.Mock(deterministic=True), name=f"../{SECRET}"))
        self.edit(lambda js: js.update(preset=f"{SECRET}-preset"))  # an unknown preset: loading would name it and its path
        self.failed_to_load(*self.run_cmd(mock.Mock(deterministic=True)))
        (self.pdir / "pipeline.json").write_text("{" + SECRET)
        self.failed_to_load(*self.run_cmd(mock.Mock(deterministic=True)))
        (self.pdir / "pipeline.json").write_text(json.dumps([SECRET]))
        self.failed_to_load(*self.run_cmd(mock.Mock(deterministic=True)))
        self.assertFalse((self.d / "workspace").exists())

    def test_a_malformed_section_is_a_blocker_by_field_with_status_1(self):
        ws = self.d / "workspace" / self.NAME
        for k in ("data", "out"):
            (ws / k).mkdir(parents=True, mode=0o700)
        planner = mock.Mock(deterministic=True)
        for section in ("notion", "metricool", "approval", "live", "drive"):
            with self.subTest(section=section):
                keep = json.loads((self.pdir / "pipeline.json").read_text())
                self.edit(lambda js: js.update({section: [SECRET]}))
                code, text = self.run_cmd(planner)
                self.assertEqual(code, 1)
                self.assertIn(f"NOT READY: {section} isn't a mapping", text)
                self.assertIn("result: no package can reach the planner", text)
                (self.pdir / "pipeline.json").write_text(json.dumps(keep))
        self.edit(lambda js: js.update(production_review=SECRET))
        code, text = self.run_cmd(planner)
        self.assertEqual(code, 1)
        self.assertIn("NOT READY: production_review isn't a mapping", text)
        self.assertIn("package writes: off", text)
        self.assertEqual(planner.method_calls, [])  # the adapter is only looked at, never called

    def test_an_exception_while_checking_is_a_blocker_with_status_1(self):
        ws = self.d / "workspace" / self.NAME
        for k in ("data", "out"):
            (ws / k).mkdir(parents=True, mode=0o700)

        def boom(*_a, **_k):
            raise RuntimeError(f"{SECRET} {self.d}")
        with mock.patch.object(common, "tool_path", boom):
            code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual(code, 1)
        self.assertIn("NOT READY: tools couldn't be checked", text)
        with mock.patch.object(common, "readiness_report", boom):  # beyond the checks: still no traceback, status 1
            code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual((code, text), (1, "release package readiness (offline)\nNOT READY: readiness couldn't be "
                                           "checked\nresult: no package can reach the planner\n"))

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
        ws = self.d / "workspace" / self.NAME
        for k in ("data", "out"):
            (ws / k).mkdir(parents=True, mode=0o700)
        code, text = self.run_cmd(None)
        self.assertEqual((code, "every readiness check passed" in text), (1, True))
        adapter = mock.Mock(deterministic=True)
        code, text = self.run_cmd(adapter)
        self.assertEqual(code, 0, text)
        self.assertEqual(adapter.method_calls, [])
        self.assertEqual(text, "release package readiness (offline)\npackage writes: on (production_review.package_writes)\n"
                               "planner adapter: installed\nevery readiness check passed\n"
                               "result: packages may be released\n")
        self.edit(lambda js: js["production_review"].update(package_writes=False))
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual(code, 1)
        self.assertIn("package writes: off", text)
        for change, want in ((lambda js: js["metricool"].update(timezone="UTC") or js["production_review"].update(
                                 timezone="UTC", package_writes=True), "metricool.timezone isn't Eastern Time"),
                             (lambda js: js["approval"].update(render_signoff="false"), "approval.render_signoff is not true"),
                             (lambda js: js["metricool"].pop("brand_id"), "metricool.brand_id is missing")):
            self.edit(change)
            code, text = self.run_cmd(mock.Mock(deterministic=True))
            self.assertEqual(code, 1)
            self.assertIn(f"NOT READY: {want}", text)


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
        "timezone": (lambda c: c["production_review"].update(timezone="Europe/London"),
                     "production_review.timezone isn't Eastern Time"),
        "UTC for both": (lambda c: (c["production_review"].update(timezone="UTC"), c["metricool"].update(timezone="UTC")),
                         "metricool.timezone isn't Eastern Time"),
        "no timezone": (lambda c: c["production_review"].pop("timezone"), "production_review.timezone is missing"),
        "sign-off string false": (lambda c: c["approval"].update(render_signoff="false"),
                                  "approval.render_signoff is not true"),
        "no brand": (lambda c: c["metricool"].update(brand_id=""), "metricool.brand_id is missing"),
        "uppercase candidates": (lambda c: c["live"].update(candidates_db=c["live"]["candidates_db"].upper()),
                                 "live.candidates_db isn't usable as production reads it"),
        "candidates are the calendar": (lambda c: c["live"].update(candidates_db=c["notion"]["calendar_db"]),
                                        "notion.calendar_db and live.candidates_db name the same Notion database"),
        "shared output": (lambda c: os.chmod(c["out"], 0o755), "output folder can be read or written by other users"),
        "no rclone remote": (lambda c: c["env"].pop("RCLONE_REMOTE"), "RCLONE_REMOTE"),
        "a check that raises": (lambda c: c.update(_raise=True), "tools couldn't be checked"),
        "writes off": (lambda c: c["production_review"].update(package_writes=False), release.WRITES_OFF),
    }
    # refused by the card's own checks before the gate: whose words count changed, or the card's time read in UTC is no
    # longer the package's slot
    AUTHORITY_FIRST = {"same account", "bad creator id", "missing reviewer", "UTC for both"}

    def test_a_readiness_error_blocks_even_with_a_valid_adapter(self):
        keys = ("production_review", "notion", "live", "env", "metricool", "approval")
        base = copy.deepcopy({k: self.w.cfg[k] for k in keys})
        real_tool_path = common.tool_path

        def tool_path(*a):
            if self.w.cfg.get("_raise"):
                raise RuntimeError("a check that raises")
            return real_tool_path(*a)
        start(self, [mock.patch.object(common, "tool_path", tool_path)])
        self.signed()
        for name, (brk, want) in self.BREAK.items():
            with self.subTest(name):
                try:
                    brk(self.w.cfg)
                    self.assertIn(want, release.package_write_problems(self.w.cfg)[0])
                    self.turn(self.sync)
                    self.nothing_reached_the_planner()
                    self.assertEqual(self.w.model.calls, [])
                    self.assertNotEqual(self.row()[0], "scheduled")
                    if name in self.AUTHORITY_FIRST:  # the sign-off no longer counts: refused before the gate
                        self.assertEqual(last_release(self.row()[1]), "blocked")
                    else:  # stopped by the gate itself, which says why
                        self.assertEqual(last_release(self.row()[1]), "disabled")
                        self.assertIn(want, self.writes_off()[-1]["details"])
                finally:
                    for k, v in copy.deepcopy(base).items():
                        self.w.cfg[k] = v
                    self.w.cfg.pop("_raise", None)
                    os.chmod(self.w.cfg["out"], 0o700)
        self.turn(self.sync)  # put right: released
        self.assertEqual(self.row()[0], "scheduled")

    def test_an_error_inside_readiness_never_reaches_a_given_adapter(self):
        self.signed()
        meta, card = self.row()[1], f"https://www.notion.so/{self.pid}"

        def boom(*_a, **_k):
            raise RuntimeError("readiness broke")
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        for target in ("readiness", "tool_path", "notion_ref_uuid", "_private_folder_problem"):
            with self.subTest(target=target), mock.patch.object(common, target, boom):
                given = mock.Mock(deterministic=True)
                r = release.release_package(self.w.cfg, con, self.key, card, copy.deepcopy(meta), adapter=given)
                self.assertEqual((r["state"], given.method_calls), ("disabled", []))
                self.assertTrue(r["problems"][0].startswith(release.NOT_READY))
                self.assertIn("couldn't be checked", r["problems"][0])
        self.nothing_reached_the_planner()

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


class MalformedIdentities(Path_):
    """production_review.identities in a shape that can't be read (a nonempty list, text, a role that isn't text): the
    package is refused by field name before anything consumes the identities or reads the card, never with a crash, a
    guard tripped or an adapter called, and without saying that any of the card's checks passed."""
    WRITES = True
    BAD = {  # what the profile holds, and the field the refusal names
        "a list of the two ids": ([tpr.OSE_ID, tpr.DOT_ID], "production_review.identities isn't a mapping"),
        "a list of text": ([SECRET], "production_review.identities isn't a mapping"),
        "text": (SECRET, "production_review.identities isn't a mapping"),
        "a creator that is a list": ({"creator": [tpr.OSE_ID], "reviewer": tpr.DOT_ID},
                                     "production_review.identities.creator isn't text"),
        "a reviewer that is a mapping": ({"creator": tpr.OSE_ID, "reviewer": {"id": tpr.DOT_ID}},
                                         "production_review.identities.reviewer isn't text"),
    }

    def setUp(self):
        super().setUp()
        TRIPS.clear()
        self.addCleanup(TRIPS.clear)
        self.good = copy.deepcopy(self.w.cfg["production_review"]["identities"])

    def leaks(self, text: str) -> list:
        return [v for v in (SECRET, tpr.OSE_ID, tpr.DOT_ID, tpr.OSE_ID.replace("-", "")) if v in text]

    def test_identity_never_raises_and_never_guesses(self):
        for name, (bad, want) in self.BAD.items():
            with self.subTest(name):
                cfg = {"production_review": {"identities": bad}}
                self.assertEqual((common.identity(cfg, "creator"), common.identity(cfg, "reviewer")), (None, None))
                self.assertEqual(common.identity_problems(cfg), [want])
        self.assertEqual(common.identity_problems({"production_review": ["x"]}), ["production_review isn't a mapping"])
        self.assertIsNone(common.identity({"production_review": ["x"]}, "creator"))
        for fine in ({}, None, {"production_review": {}}, {"production_review": {"identities": {}}},
                     {"production_review": {"identities": {"creator": None}}}):
            self.assertEqual(common.identity_problems(fine), [])
        self.assertEqual(common.identity({"production_review": {"identities": {"creator": tpr.OSE_ID.upper()}}},
                                         "creator"), tpr.OSE_ID)

    def test_release_package_refuses_before_the_card_is_read(self):
        self.signed()
        meta, card = self.row()[1], f"https://www.notion.so/{self.pid}"
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        for name, (bad, want) in self.BAD.items():
            for adapter in (mock.Mock(deterministic=True), self.planner, None):
                with self.subTest(name, adapter=adapter), mock.patch.object(release, "PLANNER", adapter), \
                        mock.patch.object(notion_api, "card", side_effect=AssertionError("the card was read")) as read, \
                        mock.patch("script.approval_problem", side_effect=AssertionError("approval was read")) as ap:
                    self.w.cfg["production_review"]["identities"] = copy.deepcopy(bad)
                    given = adapter if isinstance(adapter, mock.Mock) else None
                    r = release.release_package(self.w.cfg, con, self.key, card, copy.deepcopy(meta), adapter=given)
                    self.assertEqual(r["state"], "blocked")
                    self.assertEqual(r["problems"], [release.UNCHECKED + want])
                    self.assertEqual((read.call_count, ap.call_count), (0, 0))
                    if given:
                        self.assertEqual(given.method_calls, [])
                    self.assertEqual(self.leaks("\n".join(r["problems"])), [])
        self.assertEqual(TRIPS, [])
        self.nothing_reached_the_planner()

    def through_sync(self, bad, planner) -> str:
        self.w.cfg["production_review"]["identities"] = copy.deepcopy(bad)
        out = io.StringIO()
        with mock.patch.object(release, "PLANNER", planner), contextlib.redirect_stdout(out):
            self.turn(self.sync)
        return out.getvalue()

    def test_end_to_end_through_sync(self):
        pk = self.signed()
        for name, (bad, want) in self.BAD.items():
            for planner in (self.planner, None):  # with the installed adapter and with none at all
                with self.subTest(name, planner=planner):
                    printed = self.through_sync(bad, planner)
                    self.assertNotIn("sync FAILED", printed)
                    self.assertNotIn("Traceback", printed)
                    self.assertEqual(TRIPS, [])
                    self.nothing_reached_the_planner()
                    self.assertEqual(self.w.model.calls, [])
                    st, meta = self.row()
                    self.assertEqual((st, last_release(meta)), ("package", "blocked"))
                    self.assertNotIn("sync|the Notion and Metricool sync", logbook._state(self.w.cfg, "trouble.json"))
                    held = self.log("Held")
                    self.assertTrue(held)
                    text = held[-1]["details"]
                    self.assertIn(release.UNCHECKED + want, text)
                    self.assertNotIn("Every check on the card passed", text)  # nothing says the checks passed
                    self.assertNotIn("isn't approved for rendering", text)  # nor that one was made and failed
                    self.assertEqual(self.leaks("\n".join(str(r) for r in self.w.outbox())), [])
                    self.assertFalse([r for r in self.log("Blocked") if "writes are off" in r["entry"]
                                      or "can't schedule it" in r["entry"]])
        self.w.cfg["production_review"]["identities"] = copy.deepcopy(self.good)  # put right: released once
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.planner.tally()["schedules"]), len(pk["networks"]))
        self.assertEqual(TRIPS, [])

    def test_identities_that_break_between_writes_stop_the_next_one(self):
        def on_read():
            if self.planner.calls == [("create", "tiktok")]:
                self.w.cfg["production_review"]["identities"] = [tpr.OSE_ID, tpr.DOT_ID]
        self.planner.on_read = on_read
        self.signed()
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            self.turn(self.sync)
        self.assertNotIn("sync FAILED", printed.getvalue())
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertEqual(last_release(self.row()[1]), "partial")
        self.assertIn("production_review.identities", self.log("Held")[-1]["details"])
        self.assertEqual(TRIPS, [])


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


# ---------- a package made under the review, after the review no longer routes it ----------

LATER = "2099-01-03T18:00:00.000-05:00"


def review_off(t):
    t.w.cfg["production_review"]["enabled"] = False


def review_removed(t):
    t.w.cfg.pop("production_review")


def plan_not_live(t):  # the review is still on, but this post's plan is no longer a live highlight's
    con = sqlite3.connect(t.w.cfg["data"] / "studio.db")
    plan = json.loads(con.execute("select plan from scripts where source_id = ?", (t.key,)).fetchone()[0])
    plan.pop("live", None)
    con.execute("update scripts set plan = ? where source_id = ?", (json.dumps(plan), t.key))
    con.commit()
    con.close()


OFF = {"review off": review_off, "review removed": review_removed, "plan no longer live": plan_not_live}


class PackageNoLongerRouted(Path_):
    """A post whose publish record carries a release package, with planner UUIDs, after live_route() stops calling it a
    package (the review switched off or removed, or its plan no longer a live highlight's). Nothing on the ordinary
    steps reaches it: no release, copy swap, unscheduling, placeholder move, adoption or ready-folder cleanup, and its
    record is left exactly as it is. Rows without package metadata (every other profile's) keep their own steps."""
    WRITES = True

    def released(self):
        self.signed()
        self.turn(self.sync)
        st, meta = self.row()
        self.assertEqual(st, "scheduled")
        return [str(e["uuid"]) for e in meta["metricool"].values()]

    def partial(self):
        def on_read():
            if self.planner.calls == [("create", "tiktok")]:
                self.w.cfg["production_review"]["package_writes"] = False
        self.planner.on_read = on_read
        self.signed()
        self.turn(self.sync)
        self.planner.on_read = None
        self.w.cfg["production_review"]["package_writes"] = True
        st, meta = self.row()
        self.assertEqual((st, last_release(meta)), ("package", "partial"))
        return [str(e["uuid"]) for e in meta["metricool"].values() if e.get("uuid")]

    def unreleased(self):
        self.signed()
        return []

    def edges(self) -> dict:
        """Every ordinary step that could act on it, counted (none may be called)."""
        names = ("sync.release", "sync.release_package", "sync.set_schedule", "revise.swap_into_metricool",
                 "autoedit.remove_previous", "publish.share_anyone_with_link", "revise.share_anyone_with_link")
        got = {}
        for n in names:
            p = mock.patch(n, side_effect=AssertionError(f"{n} was called"))
            got[n] = p.start()
            self.addCleanup(p.stop)
        return got

    def held_rows(self) -> list:
        return [r for r in self.log("Blocked") if r["entry"].startswith("Release package held")]

    def queued_snapshot(self, uuids):
        """The last planner snapshot says these entries are queued: what the ordinary Hold would unschedule."""
        (self.w.cfg["data"] / "metricool-snapshot.json").write_text(json.dumps(
            {u: {"date": "2099-01-02T18:00:00", "draft": False, "networks": {}} for u in uuids}))

    def decisions(self, stage, off):
        uuids = stage(self)
        self.assertEqual(bool(uuids), stage is not PackageNoLongerRouted.unreleased)
        self.queued_snapshot(uuids)
        before, posts, calls, reads = self.row(), copy.deepcopy(self.planner.posts), list(self.planner.calls), \
            self.planner.reads
        off(self)
        edges = self.edges()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.assertTrue(sync.package_held(self.w.cfg, con, self.key))
        con.close()
        for decision, when in (("Hold", SLOT_), ("Bank", SLOT_), ("Schedule", LATER), ("Schedule", SLOT_), ("Hold", LATER)):
            self.w.notion.set(self.pid, "Publish decision", decision)
            self.w.notion.set(self.pid, "Publish time", when)
            self.turn(self.sync)
            self.assertEqual(self.row(), before, f"{decision} {when}: the publish record changed")
        self.assertEqual({n: m.call_count for n, m in edges.items()}, {n: 0 for n in edges})
        self.assertEqual((self.planner.posts, self.planner.calls, self.planner.reads), (posts, calls, reads))
        self.assertEqual(len(self.held_rows()), 1)  # reported once
        self.assertFalse([r for r in self.log("Question") if r["entry"].startswith("Confirm unscheduling")])
        self.assertFalse([r for r in self.log("Unscheduled")])
        self.assertEqual(self.w.model.calls, [])
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        meta = copy.deepcopy(before[1])
        con.execute("update publish set status = 'draft' where source_id = ?", (self.key,))
        sync.align_copy(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", meta)  # straight in, too
        self.assertEqual(meta, before[1])
        con.rollback()
        con.close()

    def test_released_package_review_off(self):
        self.decisions(PackageNoLongerRouted.released, review_off)

    def test_released_package_review_removed(self):
        self.decisions(PackageNoLongerRouted.released, review_removed)

    def test_released_package_plan_no_longer_live(self):
        self.decisions(PackageNoLongerRouted.released, plan_not_live)

    def test_partly_released_package_review_off(self):
        self.decisions(PackageNoLongerRouted.partial, review_off)

    def test_partly_released_package_plan_no_longer_live(self):
        self.decisions(PackageNoLongerRouted.partial, plan_not_live)

    def test_signed_off_unreleased_package_review_off(self):
        self.decisions(PackageNoLongerRouted.unreleased, review_off)

    def test_a_decision_held_meanwhile_is_acted_on_once_it_is_a_package_again(self):
        self.signed()
        review_off(self)
        with mock.patch("sync.release", side_effect=AssertionError("ordinary release")):
            self.turn(self.sync)
        self.nothing_reached_the_planner()
        self.assertEqual(len(self.held_rows()), 1)
        self.w.cfg["production_review"]["enabled"] = True
        self.turn(self.sync)
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.planner.tally()["schedules"]), 2)

    def control_row(self, con, ref="ctl", old=None):
        """An ordinary post (no package metadata) with one planner draft: the ordinary steps still act on it."""
        con.execute("insert or replace into publish values (?, 'published', 'x', ?)", (ref, json.dumps(
            {"metricool": {"tiktok": {"uuid": f"{ref}-u"}}, "per_network": True, "networks": ["tiktok"],
             **({"all_live_at": old} if old else {})})))
        con.commit()

    def maintenance(self, off):
        from datetime import datetime, timedelta, timezone
        uuids = self.released()
        old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(timespec="seconds")
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        con.execute("update publish set status = 'published' where source_id = ?", (self.key,))
        con.commit()
        self.put_meta(all_live_at=old)
        self.control_row(con, old=old)
        before = self.row()
        off(self)
        soon = (datetime.now() + timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%S")
        media = {u: f"https://static.metricool.com/{u}.mp4" for u in [*uuids, "ctl-u"]}
        posts = {u: {"date": soon, "draft": True, "networks": {"tiktok": {"status": "PENDING"}}, "media": media[u],
                     "title": "t", "text": "x"} for u in [*uuids, "ctl-u"]}
        posts["new-u"] = {**posts[uuids[0]], "media": media[uuids[0]]}  # a planner entry made outside, same video
        snap = {u: {**posts[u], "date": soon} for u in [*uuids, "ctl-u"]}
        moved = mock.Mock(return_value={"status": "ok", "date": soon})
        removed = mock.Mock(return_value=[])
        with mock.patch("sync.read_planner", lambda cfg, days: copy.deepcopy(posts)), \
                mock.patch("sync.set_schedule", moved), mock.patch("autoedit.remove_previous", removed), \
                mock.patch("sync.went_out", lambda *a: True):
            for s in (snap, {}):
                REAL_METRICOOL(self.w.cfg, con, copy.deepcopy(s))
        self.assertEqual([c.args[1] for c in moved.call_args_list], ["ctl-u", "ctl-u"])  # only the ordinary draft
        self.assertEqual(removed.call_count, 0)
        self.assertEqual(self.row(), before)  # not adopted, cleared, moved or stamped
        ctl = json.loads(con.execute("select meta from publish where source_id = 'ctl'").fetchone()[0])
        self.assertIn("ready_cleared", ctl)  # the ordinary post's cleanup still ran
        sync.clear_posted(self.w.cfg, con, posts, snap)
        self.assertEqual(self.row(), before)
        con.close()

    def test_maintenance_review_off(self):
        self.maintenance(review_off)

    def test_maintenance_review_removed(self):
        self.maintenance(review_removed)

    def test_maintenance_plan_no_longer_live(self):
        self.maintenance(plan_not_live)

    def went_out_in_a_mixed_batch(self, off, held_gone_as_draft: bool):
        """One planner pass in which a held package's entries go out (one PUBLISHED, one gone from the planner) alongside
        ordinary posts doing the same. The held post's record and card are left exactly as they are (not marked
        published, no Published post link, no notice for it); the ordinary posts are handled as before."""
        from datetime import datetime, timedelta
        uuids = self.released()
        self.assertEqual(len(uuids), 2)
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        for ref in ("ctl", "ctl2"):
            self.control_row(con, ref)
            con.execute("update publish set status = 'scheduled' where source_id = ?", (ref,))
        con.commit()
        card = sync.card_for(con, self.key)
        self.assertTrue(card)
        before = self.row()
        off(self)
        self.assertTrue(sync.package_held(self.w.cfg, con, self.key))
        past = (datetime.now() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")

        def entry(u, status, draft=False):
            return {"date": past, "draft": draft, "networks": {"tiktok": {"status": status, "url": f"https://t/{u}"}},
                    "media": f"https://static.metricool.com/{u}.mp4", "title": "t", "text": "x"}
        went, gone, ctl, ctl2 = uuids[0], uuids[1], "ctl-u", "ctl2-u"
        snap = {went: entry(went, "PENDING"), gone: entry(gone, "PENDING", draft=held_gone_as_draft),
                ctl: entry(ctl, "PENDING"), ctl2: entry(ctl2, "PENDING", draft=True)}
        posts = {went: entry(went, "PUBLISHED"), ctl: entry(ctl, "PUBLISHED")}  # gone and ctl2 left the planner
        emitted, queued = mock.Mock(wraps=sync.emit), mock.Mock(wraps=sync.queue_update)
        printed = io.StringIO()
        with mock.patch("sync.read_planner", lambda cfg, days: copy.deepcopy(posts)), \
                mock.patch("sync.set_schedule", side_effect=AssertionError("a planner entry was moved")), \
                mock.patch("autoedit.remove_previous", return_value=[]), \
                mock.patch("sync.emit", emitted), mock.patch("sync.queue_update", queued), \
                contextlib.redirect_stdout(printed):
            REAL_METRICOOL(self.w.cfg, con, copy.deepcopy(snap))
        con.commit()
        self.assertEqual(self.row(), before)  # not marked published, adopted, stamped or cleared
        mine = [c for c in emitted.call_args_list if c.args[1] == self.key or c.kwargs.get("card") == card]
        self.assertEqual(mine, [], "a notice was posted for the held package")
        self.assertEqual([c for c in queued.call_args_list if c.args[1] == card], [], "the held card was changed")
        self.assertIn(f"{self.key}: release package held", printed.getvalue())
        # the ordinary posts, in the same pass, as before
        status = dict(con.execute("select source_id, status from publish where source_id in ('ctl', 'ctl2')").fetchall())
        self.assertEqual(status, {"ctl": "published", "ctl2": "scheduled"})
        kinds = sorted((c.args[1], c.args[2]) for c in emitted.call_args_list)
        self.assertEqual(kinds, [("ctl", "Published"), ("ctl2", "Changed outside pipeline")])
        self.assertEqual(TRIPS, [])
        self.assertEqual(self.w.model.calls, [])

    def test_went_out_in_a_mixed_batch_review_off(self):
        self.went_out_in_a_mixed_batch(review_off, held_gone_as_draft=False)

    def test_went_out_in_a_mixed_batch_review_removed(self):
        self.went_out_in_a_mixed_batch(review_removed, held_gone_as_draft=True)

    def test_went_out_in_a_mixed_batch_plan_no_longer_live(self):
        self.went_out_in_a_mixed_batch(plan_not_live, held_gone_as_draft=False)

    def test_the_periodic_planner_read_isnt_needed_for_a_held_package(self):
        self.released()
        plan_not_live(self)  # the review is still on: only then is the planner read skipped when idle
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        self.assertFalse(sync.planner_needed(self.w.cfg, con))
        self.control_row(con)
        con.execute("update publish set status = 'draft' where source_id = 'ctl'")
        con.commit()
        self.assertTrue(sync.planner_needed(self.w.cfg, con))  # an ordinary post's entries still need it

    def test_which_rows_are_held(self):
        self.released()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        self.control_row(con)
        held = lambda ref: sync.package_held(self.w.cfg, con, ref)  # noqa: E731
        self.assertEqual((held(self.key), held("ctl"), held("nothing")), (False, False, False))  # a package, as routed
        review_off(self)
        self.assertEqual((held(self.key), held("ctl"), held("nothing")), (True, False, False))
        self.w.cfg["production_review"]["enabled"] = True
        with mock.patch("sync.live_route", side_effect=RuntimeError("unreadable")):
            self.assertEqual((held(self.key), held("ctl")), (True, False))  # a route that can't be told is held
        self.assertFalse(sync.package_held(self.w.cfg, con, "x", {"metricool": {"tiktok": {"uuid": "u"}}}))
        self.assertFalse(sync.package_held({}, con, "ctl"))  # a profile without the review: its own steps, as before


SLOT_ = tpr.SLOT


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
