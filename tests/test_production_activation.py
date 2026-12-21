"""OF-003 activation readiness, offline: the readiness check (common.readiness) and the default-off release package write
gate (release.package_write_problems), on synthetic profiles and through the actual package path (publish → sign-off →
sync → release_package), including OF-006's pinned log database and data source pair (notion.log_pins). Every external
edge is guarded: a socket, a process other than the stand-in Drive commands,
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
import publish  # noqa: E402
import release  # noqa: E402
import sync  # noqa: E402

REAL_METRICOOL = sync.metricool  # the fixtures stand in for the planner pass; the maintenance tests run the real one

SECRET = "SYNTHETIC-SECRET-VALUE"  # in every private value of a synthetic profile: it must never be printed
CAL, CAND, LOG = "c" * 31 + "2", "c" * 31 + "1", "c" * 31 + "3"
SRC = "c" * 31 + "5"  # a synthetic data source id of the log database LOG, distinct from it (OF-006)


def hy(h: str) -> str:
    """A 32-digit id in Notion's 8-4-4-4-12 form."""
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def pin_log(cfg: dict, database: str = LOG, source: str = SRC) -> dict:
    """The log's open view on its database and the log read through its own data source id, with that verified pair
    pinned (notion.log_pins)."""
    cfg["notion"].update(log_open_view=f"https://www.notion.so/Production-Log-{database}?v=1",
                         log=f"collection://{source}", log_pins={"database": database, "data_source": source})
    return cfg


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

    def test_one_shared_account_only_with_the_delegated_final_signoff_pinned_here(self):
        pr = self.cfg["production_review"]
        pr["identities"]["reviewer"] = tpr.OSE_ID.upper()  # by default two accounts, always
        self.assert_blocks("are the same Notion account")
        self.assertIsNone(common.signoff_policy(self.cfg))
        self.assertNotIn("delegated final sign-off", common.readiness_report(self.cfg)[1])
        pr.update(package_writes=False, supervised_mcp=True, delegated_final_signoff=True,
                  delegated_final_signoff_profile="synthetic")
        self.assertEqual(common.readiness(self.cfg), [])
        self.assertTrue(common.delegated(self.cfg))
        self.assertIn("delegated final sign-off: on (production_review.delegated_final_signoff)",
                      common.readiness_report(self.cfg)[1])
        self.assertEqual(common.signoff_policy(self.cfg), common.signoff_policy(copy.deepcopy(self.cfg)))  # stable
        copied = dict(self.cfg, name="another")  # the same flags copied into another profile stay shut
        self.assertIn("production_review.delegated_final_signoff_profile doesn't name this profile",
                      common.readiness(copied))
        self.assertIn("are the same Notion account", "\n".join(common.readiness(copied)))
        self.assertFalse(common.delegated(copied))
        pr["identities"]["reviewer"] = tpr.DOT_ID  # two accounts with the flag on: inconsistent, shut
        self.assertFalse(common.delegated(self.cfg))
        self.assertTrue(any("one and the same Notion user id" in w for w in common.readiness(self.cfg)))
        self.assertNotIn("synthetic", "\n".join(common.readiness(copied)))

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

    # ---------- OF-006: the log's database and its data source, distinct ids, as one pinned pair ----------

    def assert_no_ids(self, *extra):
        """Nothing readiness or the gate says carries a configured id or SECRET."""
        for s in [*common.readiness(self.cfg), *release.package_write_problems(self.cfg),
                  common.readiness_report(self.cfg, mock.Mock(deterministic=True))[1]]:
            for v in (SECRET, CAL, CAND, LOG, SRC, hy(LOG), hy(SRC), *extra):
                self.assertNotIn(v, s.lower() if v.islower() else s)

    def test_a_distinct_log_database_and_data_source_pass_only_as_the_pinned_pair(self):
        pin_log(self.cfg)
        self.assertEqual(common.readiness(self.cfg), [])
        self.assertEqual(release.package_write_problems(self.cfg), [])
        self.assertTrue(common.readiness_report(self.cfg, mock.Mock(deterministic=True))[0])
        self.cfg["notion"].pop("log_pins")  # the same pair, unpinned: the existing check refuses it
        self.assert_blocks("notion.log_open_view doesn't target notion.log")
        self.cfg["notion"]["log_pins"] = None  # an empty pin is no pin
        self.assert_blocks("notion.log_open_view doesn't target notion.log")
        self.assert_no_ids()

    def test_pinned_pairs_in_every_accepted_form(self):
        """Either pin in Notion's lowercase forms, and the view and data source in every form production reads as that
        same id (test_accepted_references_are_read_by_productions_code_as_that_same_id)."""
        views = (f"https://www.notion.so/{LOG}?v=1", f"https://www.notion.so/Production-Log-{hy(LOG)}?v=1",
                 f"https://www.notion.so/ws/{LOG}?v=1")
        logs = (f"collection://{SRC}", f"collection://{hy(SRC)}", SRC)
        for database in (LOG, hy(LOG)):
            for source in (SRC, hy(SRC)):
                for view in views:
                    for log in logs:
                        with self.subTest(database=database, source=source, view=view, log=log):
                            pin_log(self.cfg, database, source)
                            self.cfg["notion"].update(log_open_view=view, log=log)
                            self.assertEqual(common.readiness(self.cfg), [])
                            self.assertEqual((notion_api.page_id(view), sync.page_id(view.split("?")[0])), (LOG, LOG))
                            self.assertEqual(log.split("//")[-1].replace("-", ""), SRC)

    def test_the_same_id_behaviour_is_unchanged(self):
        """Unpinned, a view and data source with one id pass exactly as before; a pinned pair is never one id."""
        self.assertNotIn("log_pins", self.cfg["notion"])
        self.assertEqual(common.readiness(self.cfg), [])
        self.cfg["notion"]["log_pins"] = None
        self.assertEqual(common.readiness(self.cfg), [])
        for database, source in ((LOG, LOG), (LOG, hy(LOG)), (hy(LOG), LOG)):
            with self.subTest(database=database, source=source):
                self.cfg["notion"]["log_pins"] = {"database": database, "data_source": source}
                self.assert_blocks("notion.log_pins.database and .data_source are the same id")
                self.assertNotIn("doesn't target", "\n".join(common.readiness(self.cfg)))
        pin_log(self.cfg)  # a pinned distinct pair on a profile whose view and log still share one id: drift
        self.cfg["notion"]["log"] = f"collection://{LOG}"
        self.assertEqual(common.readiness(self.cfg), ["notion.log isn't notion.log_pins.data_source"])
        self.assert_no_ids()

    def test_malformed_pins_fail_closed(self):
        bad_maps = (SECRET, [LOG, SRC], (LOG, SRC), 7, True, f"{LOG}:{SRC}")
        for bad in bad_maps:
            with self.subTest(pins=bad):
                pin_log(self.cfg)["notion"]["log_pins"] = bad
                self.assert_blocks("notion.log_pins isn't a mapping")
                self.assert_no_ids()
        malformed = "isn't one lowercase Notion id"
        values = ((None, "is missing"), ("", "is missing"), ("   ", "is missing"), (7, "is missing"),
                  (True, "is missing"), ([SRC], "is missing"), ({"id": SRC}, "is missing"),
                  (SECRET, malformed), ("e" * 31, malformed), ("e" * 33, malformed), ("g" * 32, malformed),
                  (lambda x: x.upper(), malformed), (lambda x: x[:-1] + "-", malformed),
                  (lambda x: f" {x}", malformed), (lambda x: f"{x} ", malformed), (lambda x: f"{x}\n", malformed),
                  (lambda x: x.replace("c", "C", 1), malformed), (lambda x: f"collection://{x}", malformed),
                  (lambda x: f"https://www.notion.so/{x}", malformed), (lambda x: f"https://www.notion.so/{x}?v=1", malformed),
                  (lambda x: f"{x}-", malformed), (lambda x: f"-{x}", malformed), (lambda x: x + x, malformed),
                  (lambda x: hy(x).upper(), malformed), (lambda x: hy(x)[:9] + hy(x)[10:], malformed),
                  (lambda x: hy(x).replace("-", "_"), malformed), (lambda x: f" {hy(x)}", malformed))
        for key, real in (("database", LOG), ("data_source", SRC)):
            for bad, want in values:
                bad = bad(real) if callable(bad) else bad
                with self.subTest(key=key, bad=bad):
                    pin_log(self.cfg)
                    if bad is None:
                        self.cfg["notion"]["log_pins"].pop(key)
                    else:
                        self.cfg["notion"]["log_pins"][key] = bad
                    self.assert_blocks(f"notion.log_pins.{key} {want}")
                    self.assert_no_ids(real.upper())
        pin_log(self.cfg)["notion"]["log_pins"]["view"] = LOG  # a field it doesn't know: never read past
        self.assert_blocks("notion.log_pins has a field other than database and data_source")
        self.cfg["notion"]["log_pins"] = {}
        self.assertEqual(sorted(common.readiness(self.cfg)),
                         ["notion.log_pins.data_source is missing", "notion.log_pins.database is missing"])

    def test_drift_on_either_side_fails_closed(self):
        other = "e" * 32
        log_drift = "notion.log isn't notion.log_pins.data_source"
        view_drift = "notion.log_open_view doesn't target notion.log_pins.database"
        cases = (  # (change, what readiness says, exactly)
            (lambda n: n.update(log_open_view=f"https://www.notion.so/{other}?v=1"), [view_drift]),
            (lambda n: n.update(log=f"collection://{other}"), [log_drift]),
            (lambda n: n["log_pins"].update(database=other), [view_drift]),
            (lambda n: n["log_pins"].update(data_source=other), [log_drift]),
            (lambda n: n.update(log=f"collection://{LOG}"), [log_drift]),  # the database given as its own source
            (lambda n: n.update(log_open_view=f"https://www.notion.so/{SRC}?v=1"), [view_drift]),  # and the reverse
            (lambda n: n.update(log_pins={"database": SRC, "data_source": LOG}), [view_drift, log_drift]),  # swapped
            (lambda n: n.update(log_open_view=f"https://www.notion.so/{other}?v=1", log=f"collection://{other}"),
             [view_drift, log_drift]),
            (lambda n: n.update(log_open_view=f"https://www.notion.so/{CAL}?v=1"),
             [view_drift, "notion.calendar_db and notion.log_open_view name the same Notion database"]),
        )
        for change, want in cases:
            with self.subTest(want=want):
                pin_log(self.cfg)
                change(self.cfg["notion"])
                self.assertEqual(sorted(common.readiness(self.cfg)), sorted(want))
                self.assert_blocks(want[0])
                self.assert_no_ids(other)
        pin_log(self.cfg)["notion"]["log_open_view"] = f"https://www.notion.so/{LOG.upper()}?v=1"  # unreadable: says so,
        self.assertEqual(common.readiness(self.cfg),  # not drift
                         ["notion.log_open_view isn't usable as production reads it (one lowercase Notion id)"])

    def test_a_pinned_log_database_is_one_of_the_distinct_databases(self):
        for database, want in ((CAL, "notion.calendar_db and notion.log_open_view name the same Notion database"),
                               (CAND, "notion.log_open_view and live.candidates_db name the same Notion database")):
            with self.subTest(want=want):
                pin_log(self.cfg, database=database)
                self.assertEqual(common.readiness(self.cfg), [want])
        for source, want in ((CAL, "notion.calendar_db and notion.log name the same Notion database"),
                             (CAND, "notion.log and live.candidates_db name the same Notion database")):
            with self.subTest(want=want):
                pin_log(self.cfg, source=source)
                self.assertEqual(common.readiness(self.cfg), [want])

    def test_an_exception_in_the_pin_check_is_a_blocker_by_field(self):
        def boom(*_a, **_k):
            raise RuntimeError(f"{SECRET} {LOG} {SRC}")
        pin_log(self.cfg)
        with mock.patch.object(common, "_log_pins", boom):
            self.assertEqual(common.readiness(self.cfg), ["notion couldn't be checked"])
            self.assert_no_ids()
        self.cfg["notion"].pop("log_pins")  # unpinned profiles never reach it
        self.cfg["notion"]["log"] = f"collection://{LOG}"
        with mock.patch.object(common, "_log_pins", boom):
            self.assertEqual(common.readiness(self.cfg), [])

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
        c["notion"]["log_pins"] = {"database": SECRET, "data_source": f" {SECRET} ", SECRET: SECRET}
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
                                           "checked\nresult: no package can reach the planner\n" + NONE_HELD))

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
                               "supervised handoff: off (production_review.supervised_mcp)\n"
                               "planner adapter: installed\nevery readiness check passed\n"
                               "result: packages may be released\n" + NONE_HELD)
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

    def test_a_pinned_log_pair_is_read_from_the_profile_as_written(self):
        """notion.log_pins in pipeline.json, loaded as production loads it: the exact pair passes; drift or a malformed
        pin is a blocker by field, with status 1 and no id printed."""
        ws = self.d / "workspace" / self.NAME
        for k in ("data", "out"):
            (ws / k).mkdir(parents=True, mode=0o700)
        self.edit(lambda js: pin_log(js))
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual(code, 0, text)
        self.assertIn("every readiness check passed", text)
        for change, want in ((lambda js: js["notion"].update(log=f"collection://{'e' * 32}"),
                              "notion.log isn't notion.log_pins.data_source"),
                             (lambda js: js["notion"].update(log_open_view=f"https://www.notion.so/{'e' * 32}?v=1"),
                              "notion.log_open_view doesn't target notion.log_pins.database"),
                             (lambda js: js["notion"]["log_pins"].update(database=LOG.upper()),
                              "notion.log_pins.database isn't one lowercase Notion id"),
                             (lambda js: js["notion"].update(log_pins=[LOG, SRC]), "notion.log_pins isn't a mapping"),
                             (lambda js: js["notion"].pop("log_pins"), "notion.log_open_view doesn't target notion.log")):
            with self.subTest(want=want):
                self.edit(lambda js: pin_log(js))
                self.edit(change)
                code, text = self.run_cmd(mock.Mock(deterministic=True))
                self.assertEqual(code, 1)
                self.assertIn(f"NOT READY: {want}", text)
                for v in (LOG, SRC, "e" * 32):
                    self.assertNotIn(v, text.lower())

    def test_held_packages_are_a_count_only_read_without_changing_anything(self):
        """The command counts the release packages production holds for reconciliation (logbook.package_held) from the
        profile's database, opened read-only: a count, never which posts, and the database is left byte for byte."""
        ws = self.d / "workspace" / self.NAME
        for k in ("data", "out"):
            (ws / k).mkdir(parents=True, mode=0o700)
        db = ws / "data" / "studio.db"
        con = sqlite3.connect(db)
        con.execute("create table scripts (source_id text primary key, plan text)")
        con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        refs = {f"src_{SECRET}#c{i}": st for i, st in enumerate(("package", "scheduled", "draft"))}
        for ref, st in refs.items():  # two packages (one partial) and one ordinary post
            meta = {} if st == "package" else {"package": {"digest": "d" * 64}} if st == "scheduled" else {"metricool": {}}
            con.execute("insert into scripts values (?, ?)", (ref, json.dumps({"live": {"source": "x"}})))
            con.execute("insert into publish values (?, ?, 'x', ?)", (ref, st, json.dumps(meta)))
        con.commit()
        con.close()
        before = db.read_bytes(), sorted(p.name for p in db.parent.iterdir())
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertIn(NONE_HELD, text)  # routed as packages while the review is on
        self.edit(lambda js: js["production_review"].update(enabled=False))
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertEqual(code, 1)
        self.assertTrue(text.endswith("release packages held for reconciliation: 2\n"), text)
        self.assertNotIn("src_", text)
        self.assertEqual((db.read_bytes(), sorted(p.name for p in db.parent.iterdir())), before)
        db.write_bytes(b"not a database " + SECRET.encode())
        code, text = self.run_cmd(mock.Mock(deterministic=True))
        self.assertTrue(text.endswith("release packages held for reconciliation: couldn't be counted\n"), text)


NONE_HELD = "release packages held for reconciliation: 0\n"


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
                "schedules": [c for c in self.calls if c[0] == "schedule"], "lookups": list(self.lookups)}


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
        self.assertEqual(self.planner.tally(), {"reads": 0, "creates": [], "schedules": [], "lookups": []})
        self.assertEqual(self.planner.posts, {})

    def writes_off(self) -> list:
        return [r for r in self.log("Blocked") if "release package writes are off" in r["entry"]]

    def counts(self) -> dict:
        return {**{k: (v if isinstance(v, int) else len(v)) for k, v in self.planner.tally().items()},
                "model_calls": len(self.w.model.calls), "notion_writes": len(self.w.notion.writes()),
                "state": self.row()[0], "log_rows": len(self.w.outbox()),
                "shared_by_link": len([c for c in self.shell if Path(c[0]).name == "rclone" and c[1] == "link"]),
                "held_blockers": len([r for r in self.log("Blocked") if r["entry"].startswith("Release package held")])}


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


class GateOpenContract(Path_):
    """Package writes on and the profile ready, on the actual path: an adapter must also declare the whole planner
    contract (release.PLANNER_CONTRACT, OF-004 revision 2). `deterministic = True` alone, a relay shaped like the older
    contract or one missing any guarantee is never called: no read, lookup, create or schedule, nothing shared."""
    WRITES = True

    def refused(self, adapter, want):
        with mock.patch.object(release, "PLANNER", adapter):
            self.turn(self.sync)
        self.assertEqual(last_release(self.row()[1]), "dependency")
        self.assertIn(want, self.log("Blocked")[-1]["details"])
        self.assertIn("no code-only access", self.log("Blocked")[-1]["details"])
        self.nothing_reached_the_planner()
        self.assertEqual((self.w.model.calls, TRIPS), ([], []))

    def test_deterministic_alone_is_not_the_contract_though_readiness_lists_it(self):
        self.signed()
        adapter = mock.Mock(deterministic=True)
        ok, text = common.readiness_report(self.w.cfg, adapter)  # the offline report only looks for the flag
        self.assertIn("planner adapter: installed", text)
        self.refused(adapter, f"doesn't declare the planner contract {release.PLANNER_CONTRACT}")
        self.assertEqual(adapter.method_calls, [])

    def test_a_relay_shaped_like_the_older_contract_is_refused(self):
        self.signed()
        calls = []
        relay = type("Relay", (), {"deterministic": True, **{m: (lambda *a, _m=m, **k: calls.append(_m))
                                                              for m in ("read", "create", "schedule")}})()
        self.refused(relay, "doesn't declare the planner contract")
        self.assertEqual(calls, [])

    def test_each_missing_guarantee_reaches_nothing(self):
        self.signed()
        for g in sorted(release.PLANNER_GUARANTEES):
            with self.subTest(g):
                self.planner.guarantees = release.PLANNER_GUARANTEES - {g}
                self.refused(self.planner, f"doesn't guarantee {g}")
        del self.planner.guarantees
        self.turn(self.sync)  # the whole contract again: released once
        self.assertEqual(self.row()[0], "scheduled")
        self.assertEqual(len(self.planner.tally()["creates"]), 2)


class GateOpenPinnedLog(GateOpen):
    """GateOpen again on the actual package path, with the log read through its own data source id (distinct from its
    database's, as Notion gives them) and that pair pinned in notion.log_pins (OF-006). Drift on either side, or a
    malformed pin, shuts the gate before anything reaches the planner."""

    def setUp(self):
        super().setUp()
        pin_log(self.w.cfg, database=tpc.LOG_DB, source=SRC)
        self.assertNotEqual(tpc.LOG_DB, SRC)
        self.assertEqual(release.package_write_problems(self.w.cfg), [])

    BREAK = {**GateOpen.BREAK,
             "log source drifted": (lambda c: c["notion"].update(log=f"collection://{'e' * 32}"),
                                    "notion.log isn't notion.log_pins.data_source"),
             "log view drifted": (lambda c: c["notion"].update(log_open_view=f"https://www.notion.so/{'e' * 32}?v=1"),
                                  "notion.log_open_view doesn't target notion.log_pins.database"),
             "pins swapped": (lambda c: c["notion"].update(log_pins={"database": SRC, "data_source": tpc.LOG_DB}),
                              "notion.log_open_view doesn't target notion.log_pins.database"),
             "pin malformed": (lambda c: c["notion"]["log_pins"].update(data_source=SRC.upper()),
                               "notion.log_pins.data_source isn't one lowercase Notion id"),
             "pins not a mapping": (lambda c: c["notion"].update(log_pins=SRC), "notion.log_pins isn't a mapping"),
             "pins one id": (lambda c: c["notion"]["log_pins"].update(data_source=tpc.LOG_DB),
                             "notion.log_pins.database and .data_source are the same id"),
             "pins removed": (lambda c: c["notion"].pop("log_pins"), "notion.log_open_view doesn't target notion.log")}

    def test_a_pin_drifting_after_a_create_stops_before_the_next_write(self):
        st, meta = self.shut_after_first_create(lambda c: c["notion"].update(log=f"collection://{'e' * 32}"))
        self.assertEqual(self.planner.calls, [("create", "tiktok")])
        self.assertIn("notion.log isn't notion.log_pins.data_source", self.log("Held")[-1]["details"])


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
        self.assertEqual(self.planner.tally(), {"reads": 0, "creates": [], "schedules": [], "lookups": []})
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
        with mock.patch("logbook.live_route", side_effect=RuntimeError("unreadable")):
            self.assertEqual((held(self.key), held("ctl")), (True, False))  # a route that can't be told is held
        self.assertFalse(sync.package_held(self.w.cfg, con, "x", {"metricool": {"tiktok": {"uuid": "u"}}}))
        self.assertFalse(sync.package_held({}, con, "ctl"))  # a profile without the review: its own steps, as before


# ---------- OF-003 revision 2: a stored package is held on every older step, not only in sync ----------

DOWN = publish.DRIVE_UNREADABLE  # a failed send the older publish step retries by itself
HELD_ENTRY = "Release package held"
NOTE = "Make the title shorter."
CTL = "ctl_0001#c1"  # an ordinary finished post of the same profile: no package evidence of any kind


def set_record(t, status=None, **meta):
    """The post's publish record rewritten in place: its status, and its meta with these keys set (None removes one)."""
    con = sqlite3.connect(t.w.cfg["data"] / "studio.db")
    st, m = t.row()
    m = {k: v for k, v in {**m, **meta}.items() if v is not None}
    con.execute("update publish set status = ?, meta = ? where source_id = ?", (status or st, json.dumps(m), t.key))
    con.commit()
    con.close()


def output_of(t) -> str:
    con = sqlite3.connect(t.w.cfg["data"] / "studio.db")
    out = con.execute("select output from drafts where source_id = ?", (t.key,)).fetchone()[0]
    con.close()
    return out


def released_once(stage):
    """A stage that needs the package to have gone (partly) to the planner: package writes on while it is made, then
    back to the class's own setting (writes off is the default)."""
    def run(t):
        t.w.cfg["production_review"]["package_writes"] = True
        try:
            return stage(t)
        finally:
            t.w.cfg["production_review"]["package_writes"] = t.WRITES
    return run


STAGES = {  # what production has stored for the post, whole or partial, when its route goes away
    "signed off, not released": lambda t: t.signed(),
    "partly released": released_once(lambda t: PackageNoLongerRouted.partial(t)),
    "released": released_once(lambda t: PackageNoLongerRouted.released(t)),
    "made, not signed off": lambda t: t.packaged(),
    "package view only": lambda t: (t.packaged(), set_record(t, package=None)),
    "package status only": lambda t: (t.packaged(), set_record(t, package=None, package_view=None, render=None)),
    "view on a draft record, swap pending": lambda t: (
        t.packaged(), t.planner.add("old-t", "tiktok", "b" * 64, text="old", draft=True),
        set_record(t, "draft", package=None, metricool={"tiktok": {"uuid": "old-t"}},
                   swap_pending={"output": output_of(t), "title": tpr.TITLE, "tries": 1})),
    "failed send due a retry": lambda t: (
        t.packaged(), set_record(t, "failed", error=f"{DOWN}: x", tries=1, at="2000-01-01T00:00:00+00:00")),
}


class StoredPackageBase(Path_):
    """A post whose record durably says it was made a release package (its package, its package view or its package
    status, whole or partial), after the route that authorized it went away: the review switched off or removed, or
    its plan no longer a live highlight's. Every older step (publish, forced publish, retries, the card check and its
    revisions, revise, a manual new version, swaps, cleanup and sync) holds it with one reconciliation blocker: nothing
    is shared, sent, swapped, revised, rendered, moved, scheduled or written, no model is asked, and its record, files,
    card sections and planner entries stay exactly as they were. An ordinary post in the same run goes on as before."""
    WRITES = True

    EDGES = ("publish.share_anyone_with_link", "revise.share_anyone_with_link", "publish.metricool_draft",
             "publish.package_post", "revise.swap_media", "sync.release", "sync.release_package", "sync.set_schedule",
             "autoedit.remove_previous", "script.render_plan", "script.post_new_version", "script.supersede",
             "script.plan_draft", "script.revise_call")

    def setUp(self):
        super().setUp()
        TRIPS.clear()
        self.addCleanup(TRIPS.clear)
        self.edge_patches = []
        self.addCleanup(self.edges_off)
        start(self, [mock.patch("revise.pipeline", lambda n: self.w.cfg)])

    # -- what a held post must keep
    def edges(self, allow=None) -> dict:
        """Every older step's action, counted; each fails the test if it is reached for the held post. allow: an
        ordinary post's own calls that go on as usual (name → function returning False when the call isn't the
        ordinary post's), counted apart."""
        got, self.ordinary = {}, []
        for n in self.EDGES:
            ok = (allow or {}).get(n)

            def side(*a, _n=n, _ok=ok, **k):
                r = _ok(*a, **k) if _ok else False
                if r is False:
                    raise AssertionError(f"{_n} was called")
                self.ordinary.append(_n)
                return r
            m = mock.Mock(side_effect=side)
            p = mock.patch(n, m)
            p.start()
            self.edge_patches.append(p)
            got[n] = m
        return got

    def edges_off(self):
        while self.edge_patches:
            self.edge_patches.pop().stop()

    def held_calls(self, edges) -> dict:
        return {n: m.call_count - self.ordinary.count(n) for n, m in edges.items() if m.call_count - self.ordinary.count(n)}

    def records(self) -> dict:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            return {t: con.execute(f"select * from {t} where source_id = ?", (self.key,)).fetchall()
                    for t in ("publish", "scripts", "drafts")}
        finally:
            con.close()

    def files(self) -> list:
        return sorted((str(p.relative_to(self.ready)), p.stat().st_size) for p in self.ready.rglob("*") if p.is_file())

    def card(self) -> str:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            return sync.card_for(con, self.key)
        finally:
            con.close()

    def about_it(self) -> tuple:
        """What the log and the card updates say about the post: (rows by type and entry, card property updates)."""
        from collections import Counter
        pid = notion_api.page_id(self.card())
        rows = Counter((r.get("type"), r.get("entry")) for r in self.w.outbox() if r.get("ref") == self.key)
        ups = Counter(json.dumps(i["props"], sort_keys=True) for i in self.w.outbox()
                      if "update" in i and notion_api.page_id(i["update"]) == pid)
        return rows, ups

    def kept(self) -> dict:
        return {"records": self.records(), "files": self.files(), "card": list(self.w.notion.lines(self.pid)),
                "planner": (copy.deepcopy(self.planner.posts), list(self.planner.calls), self.planner.reads),
                "said": self.about_it()}

    def assert_kept(self, before: dict):
        now = self.kept()
        for k in ("records", "files", "card", "planner"):
            self.assertEqual(now[k], before[k], f"the held post's {k} changed")
        self.assertTrue(Path(output_of(self)).is_file(), "the local render is gone")
        rows, ups = now["said"][0] - before["said"][0], now["said"][1] - before["said"][1]
        self.assertEqual(dict(rows), {("Blocked", HELD_ENTRY + ": production no longer handles it as a package"): 1})
        self.assertEqual({k for u in ups for k in json.loads(u)}, {"Production status"} if ups else set())
        self.assertTrue(all(json.loads(u)["Production status"] == "Blocked" for u in ups))

    def held(self) -> bool:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            return logbook.package_held(self.w.cfg, con, self.key)
        finally:
            con.close()

    # -- every older step, as the watcher and a person would run them
    def publish_only(self):
        with mock.patch("sys.argv", ["publish.py", "t", "--ready-dir", str(self.ready), "--only", self.key]):
            publish.main()

    def revise_only(self):
        import revise
        with mock.patch("sys.argv", ["revise.py", "t", "--ready-dir", str(self.ready), "--only", self.key]):
            revise.main()

    def new_version(self):
        import script
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            script.new_version_for(self.w.cfg, con, self.key, "manual request")
        finally:
            con.close()

    def every_step(self, rounds=3):
        """Publish, forced publish, the card check (its revision, swap retry and cleanup), revise, a manual new version and
        sync, with Schedule, Hold and Schedule again on the card: three rounds, no model call in any."""
        steps = (self.publish, self.publish_only, lambda: self.w.run_check(self.ready), self.revise_only, self.new_version,
                 self.sync)
        for i, decision in zip(range(rounds), ("Schedule", "Hold", "Schedule")):
            self.w.notion.set(self.pid, "Publish decision", decision)
            for s in steps:
                self.turn(s)
                self.assertEqual(self.w.model.calls, [], f"round {i + 1}: a model was asked")

    def ask_for_changes(self):
        """The reviewer asks for changes on the card: what the older card check turns into a revision."""
        self.w.notion.set(self.pid, "Pre-edit review", "Changes requested")
        self.w.notion.comment(self.pid, NOTE)

    def through_every_step(self, stage, off):
        STAGES[stage](self)
        self.ask_for_changes()
        off(self)
        self.assertTrue(self.held())
        before = self.kept()
        edges = self.edges()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.every_step()
        self.assertEqual(self.held_calls(edges), {})
        self.assert_kept(before)
        self.assertNotIn("Traceback", out.getvalue())
        self.assertEqual(TRIPS, [])
        self.assertFalse([c for c in self.shell if Path(c[0]).name == "rclone" and c[1] == "link"])
        return before

    # -- the route comes back: the package path again, never a permanent hold
    def back_on(self, off):
        if off is plan_not_live:
            con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
            plan = json.loads(con.execute("select plan from scripts where source_id = ?", (self.key,)).fetchone()[0])
            con.execute("update scripts set plan = ? where source_id = ?", (json.dumps({**plan, "live": self.live}), self.key))
            con.commit()
            con.close()
        else:
            self.w.cfg["production_review"] = copy.deepcopy(self.review)

    def remember_route(self):
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.live = json.loads(con.execute("select plan from scripts where source_id = ?", (self.key,)).fetchone()[0])["live"]
        con.close()
        self.review = copy.deepcopy(self.w.cfg["production_review"])


# Package evidence alongside the old steps' own Metricool state, with no package: ambiguous, so it stays held even with
# the review back on (live_route calls it legacy). Every other stage is a package routed as one again: never held.
AMBIGUOUS = {"view on a draft record, swap pending"}


def _every_step_test(stage, off_name):
    def test(self):
        self.remember_route()
        self.through_every_step(stage, OFF[off_name])
        self.back_on(OFF[off_name])
        if stage in AMBIGUOUS:
            con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
            self.addCleanup(con.close)
            self.assertEqual((self.held(), logbook.live_route(self.w.cfg, con, self.key)), (True, "legacy"))
        else:
            self.assertFalse(self.held(), "a package routed as one again is held")
    test.__doc__ = f"{stage}; {off_name}: held on every older step, and routed as a package again once it is back"
    return test


class StoredPackage(StoredPackageBase):
    """Every stored stage × every way the route goes away, through every older step (package writes on)."""


class StoredPackageEveryStepWritesOff(StoredPackage):
    """The same with package writes off (the default): what holds it is the stored package, never the write gate."""
    WRITES = False


for _stage in STAGES:
    for _off in OFF:
        setattr(StoredPackage, f"test_every_step · {_stage} · {_off}", _every_step_test(_stage, _off))


class StoredPackageCases(StoredPackageBase):
    """The single cases: a mixed run, the route changing right before an action, each older step on its own, malformed
    records, repeated holds and a re-enabled review that still needs a fresh sign-off."""

    def control_post(self) -> str:
        """An ordinary finished post with approved copy: the older publish step shares it and sends it as unpublished
        drafts (stand-ins), in the same run as the held post."""
        w = self.w
        man = w.d / "ctl-manifest.json"
        man.write_text(json.dumps({"transcript": {"text": "x", "words": []}}))
        out = w.cfg["out"] / "ctl_short.mp4"
        out.write_bytes(b"an ordinary render " * 64)
        (self.ready / out.name).write_bytes(out.read_bytes())
        (w.cfg["data"] / "drafts" / "ctl_0001").mkdir(parents=True, exist_ok=True)
        (w.cfg["data"] / "drafts" / "ctl_0001" / "plan-c1.json").write_text(json.dumps({"approved": True, "copy": {
            "tiktok": {"title": "Control", "text": "control"}, "youtube": {"title": "Control", "description": "c"}}}))
        con = sqlite3.connect(w.cfg["data"] / "studio.db")
        con.execute("insert or replace into sources (id, path, filename, duration_s, manifest) values (?,?,?,?,?)",
                    ("ctl_0001", str(out), out.name, 10.0, str(man)))
        con.execute("insert or replace into drafts values (?, 'ready', 'Control', ?, 'x', '{}')", (CTL, str(out)))
        con.commit()
        con.close()
        return out.name

    def ctl_row(self) -> tuple:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        r = con.execute("select status, meta from publish where source_id = ?", (CTL,)).fetchone()
        con.close()
        return (r[0], json.loads(r[1])) if r else (None, {})

    def test_reproduced_review_off_publish_never_shares_or_asks_a_model_for_drafts(self):
        """The case found offline on the previous commit: a signed-off package, the review then switched off, and the
        ordinary publish run shared it by link and asked a model to create Metricool drafts. Now: held, with an ordinary
        post in the same run shared and sent as before."""
        self.signed()
        name = self.control_post()
        review_off(self)
        before = self.kept()
        edges = self.edges({"publish.share_anyone_with_link": lambda cfg, copy, *a, **k: None if copy.name == name else False,
                            "publish.metricool_draft": lambda brand, info, when: {
                                "uuid": f"ctl-{info['providers'][0]['network']}", "plannerUrl": "https://example.invalid/p",
                                "reply": ""}})
        for _ in range(3):
            self.turn(self.publish, self.publish_only)
            self.assertEqual(self.w.model.calls, [])
        self.assertEqual(self.held_calls(edges), {})
        self.assert_kept(before)
        st, meta = self.ctl_row()  # the ordinary post: shared once and sent as one draft per platform, as before
        self.assertEqual((st, sorted(meta["metricool"])), ("draft", ["tiktok", "youtube"]))
        self.assertEqual(self.ordinary.count("publish.share_anyone_with_link"), 1)
        self.assertEqual(self.ordinary.count("publish.metricool_draft"), 2)

    def test_the_route_changes_right_before_publish_acts(self):
        """The review is on when the publish run starts and is switched off while it waits for Drive: the post is
        looked at again right before anything is made, shared or written for it."""
        self.signed()
        self.w.notion.edit_line(self.pid, "The first set is the whole trick.", "Do the first set.", last=False)
        before = self.kept()
        real = publish.drive_link

        def link_then_off(copy_, wait):
            review_off(self)
            return real(copy_, wait)
        edges = self.edges()
        with mock.patch("publish.drive_link", link_then_off):
            self.turn(self.publish)
        self.assertEqual(self.held_calls(edges), {})
        self.assert_kept(before)

    def test_each_older_step_on_its_own(self):
        """Each step called directly, as a person or another step would, with the review off."""
        import revise
        import script
        self.signed()
        review_off(self)
        # a newer version pending (what the cleanup moves a render out for), on a draft record with a swap pending
        set_record(self, "draft", swap_pending={"output": output_of(self), "title": tpr.TITLE})
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        con.execute("update scripts set status = 'pending' where source_id = ?", (self.key,))
        con.commit()
        before = self.kept()
        edges = self.edges()
        meta, card = self.row()[1], f"https://www.notion.so/{self.pid}"
        with mock.patch.object(notion_api, "card", side_effect=AssertionError("the card was read")):
            self.assertEqual(release.release(self.w.cfg, con, self.key, card, {}, copy.deepcopy(meta))["state"], "held")
        self.assertEqual(script.clear_rejected(self.w.cfg, con, self.ready), 0)
        res = {"output": output_of(self), "title": tpr.TITLE}
        revise.swap_into_metricool(self.w.cfg, con, self.key, res, self.ready)
        revise.swap_into_metricool(self.w.cfg, con, self.key, res, self.ready, new_copy={"tiktok": {"title": "x", "text": "y"}})
        script.new_version_for(self.w.cfg, con, self.key, "manual request")
        script.retry_swaps(self.w.cfg, con, self.ready, self.key)  # its render replaced: would drop the pending swap
        con.execute("update scripts set status = 'rendered' where source_id = ?", (self.key,))
        con.commit()
        script.retry_swaps(self.w.cfg, con, self.ready)  # its render current: would share and swap it
        con.execute("update scripts set status = 'pending' where source_id = ?", (self.key,))
        con.commit()
        sync.align_copy(self.w.cfg, con, self.key, card, copy.deepcopy(meta))
        con.commit()
        self.assertEqual(self.held_calls(edges), {})
        self.assertEqual(self.w.model.calls, [])
        self.assert_kept(before)  # one blocker in all, from the first step that met it

    def test_publish_pending_doesnt_count_a_held_package(self):
        self.packaged()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        self.assertEqual(publish.pending(con, self.w.cfg), 1)  # a package due another read of its card
        review_off(self)
        self.assertEqual(publish.pending(con, self.w.cfg), 0)
        self.w.cfg["production_review"]["enabled"] = True
        self.assertEqual(publish.pending(con, self.w.cfg), 1)

    MALFORMED = {  # a record whose evidence can't be read: held when it names a package, whatever its status
        "not JSON, naming a package": ("draft", '{"package": {"digest": '),
        "a list naming a package": ("failed", json.dumps(["package"])),
        "a package that isn't a mapping": ("scheduled", json.dumps({"package": "?", "metricool": {"tiktok": {"uuid": "u1"}},
                                                                   "per_network": True})),
        "a package view that isn't a mapping": ("draft", json.dumps({"package_view": 7, "swap_pending": {"output": "x"}})),
    }

    def test_malformed_records_are_held_never_a_crash(self):
        self.signed()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        review_off(self)
        for name, (status, raw) in self.MALFORMED.items():
            with self.subTest(name):
                con.execute("update publish set status = ?, meta = ? where source_id = ?", (status, raw, self.key))
                con.commit()
                self.assertTrue(logbook.package_held(self.w.cfg, con, self.key))
                before = self.records()
                edges = self.edges()
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    for s in (self.publish, self.publish_only, lambda: self.w.run_check(self.ready), self.sync):
                        self.turn(s)
                    with mock.patch("sync.read_planner", lambda cfg, days: {}):
                        REAL_METRICOOL(self.w.cfg, con, {})
                self.assertEqual(self.held_calls(edges), {})
                self.assertEqual(self.records(), before)
                self.assertNotIn("sync FAILED", out.getvalue())
                self.assertNotIn("Traceback", out.getvalue())
                self.assertEqual(self.w.model.calls, [])
        held = [r for r in self.log("Blocked") if r["entry"].startswith(HELD_ENTRY)]
        self.assertEqual(len(held), 1)  # the same post, held once however its record broke
        self.assertEqual(TRIPS, [])

    def test_a_malformed_ordinary_record_isnt_held_and_crashes_nothing(self):
        """A record with no package in it that can't be read: not a package, so not held, and no sync step crashes on
        it or acts on it as an ordinary post."""
        self.signed()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        con.execute("insert into publish values ('other', 'draft', 'x', '{oops')")
        con.commit()
        self.assertFalse(logbook.package_held(self.w.cfg, con, "other"))
        self.assertFalse(sync.planner_needed(self.w.cfg, con))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with mock.patch("sync.read_planner", lambda cfg, days: {}):
                REAL_METRICOOL(self.w.cfg, con, {})
            sync.clear_posted(self.w.cfg, con, {}, {})
        self.assertEqual(con.execute("select meta from publish where source_id = 'other'").fetchone()[0], "{oops")

    def test_repeated_holds_are_one_blocker_and_a_new_one_after_it_was_settled(self):
        self.signed()
        review_off(self)
        for _ in range(3):
            self.turn(self.publish, lambda: self.w.run_check(self.ready), self.sync)
        held = lambda: [r for r in self.log("Blocked") if r["entry"].startswith(HELD_ENTRY)]  # noqa: E731
        self.assertEqual(len(held()), 1)
        self.assertEqual(held()[0]["for"], "Dot")
        self.assertNotIn(self.key, held()[0]["entry"])
        self.w.cfg["production_review"]["enabled"] = True
        self.turn(self.sync)
        if self.WRITES:  # routed as a package again: released by the package path (or stopped at its gate)
            self.assertEqual(self.row()[0], "scheduled")
        else:
            self.assertEqual(last_release(self.row()[1]), "disabled")
        logbook.unblocked(self.w.cfg, self.key)  # settled; held again later is a new report
        review_off(self)
        for _ in range(2):
            self.turn(self.publish, self.sync)
        self.assertEqual(len(held()), 2)

    def test_re_enabled_after_a_card_edit_needs_a_fresh_sign_off(self):
        """While held, a card edit makes no new package and nothing goes out. With the review back on, the edit is a new
        package that needs its own sign-off: the old one doesn't carry over."""
        old = self.signed()
        review_off(self)
        self.w.notion.edit_line(self.pid, "The first set is the whole trick.", "Do the first set.", last=False)
        before = self.kept()
        edges = self.edges()
        for _ in range(2):
            self.turn(self.publish, lambda: self.w.run_check(self.ready), self.sync)
        self.assertEqual(self.held_calls(edges), {})
        self.assert_kept(before)
        self.edges_off()
        self.w.cfg["production_review"]["enabled"] = True
        self.assertFalse(self.held())
        self.turn(self.publish)
        new = self.row()[1]["package"]
        self.assertNotEqual(new["digest"], old["digest"])
        self.turn(self.sync)
        self.assertIn("no sign-off for this package", self.log("Held")[-1]["details"])
        self.nothing_reached_the_planner()
        self.sign(new)
        self.turn(self.sync)
        if self.WRITES:
            self.assertEqual(self.row()[0], "scheduled")
            self.assertEqual(len(self.planner.tally()["schedules"]), len(new["networks"]))
        else:
            self.assertEqual(last_release(self.row()[1]), "disabled")
            self.nothing_reached_the_planner()

    def outside(self, off):
        """One planner pass in which the held package's entries are changed outside production (rescheduled, edited,
        a new entry made with its video) alongside an ordinary post's: nothing is posted for, or set on, the held card."""
        from datetime import datetime, timedelta
        uuids = released_once(lambda t: PackageNoLongerRouted.released(t))(self)
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        PackageNoLongerRouted.control_row(self, con, "ctl")
        con.execute("update publish set status = 'draft' where source_id = 'ctl'")
        con.commit()
        card = self.card()
        off(self)
        before = self.kept()
        later = (datetime.now() + timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%S")
        soon = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S")

        def entry(u, date, text="x", draft=False):
            return {"date": date, "draft": draft, "networks": {"tiktok": {"status": "PENDING"}},
                    "media": f"https://static.metricool.com/{u}.mp4", "title": "t", "text": text}
        snap = {u: entry(u, soon) for u in [*uuids, "ctl-u"]}
        posts = {uuids[0]: entry(uuids[0], later), uuids[1]: entry(uuids[1], soon, text="edited outside"),
                 "ctl-u": entry("ctl-u", later), "new-u": {**entry(uuids[0], soon, draft=True)}}
        emitted, queued = mock.Mock(wraps=sync.emit), mock.Mock(wraps=sync.queue_update)
        out = io.StringIO()
        with mock.patch("sync.read_planner", lambda cfg, days: copy.deepcopy(posts)), \
                mock.patch("sync.set_schedule", side_effect=AssertionError("a planner entry was moved")), \
                mock.patch("sync.emit", emitted), mock.patch("sync.queue_update", queued), contextlib.redirect_stdout(out):
            REAL_METRICOOL(self.w.cfg, con, copy.deepcopy(snap))
        con.commit()
        self.assertEqual(self.records(), before["records"])
        self.assertEqual([c for c in emitted.call_args_list if c.args[1] == self.key or c.kwargs.get("card") == card], [])
        self.assertEqual([c for c in queued.call_args_list if c.args[1] == card], [])
        self.assertIn(f"{self.key}: release package held; its planner entry", out.getvalue())
        self.assertEqual(sorted((c.args[1], c.args[2]) for c in emitted.call_args_list),
                         [("ctl", "Changed outside pipeline")])  # the ordinary post, as before
        self.assertEqual(TRIPS, [])

    def test_changed_outside_in_a_mixed_batch_review_off(self):
        self.outside(review_off)

    def test_changed_outside_in_a_mixed_batch_review_removed(self):
        self.outside(review_removed)

    def test_changed_outside_in_a_mixed_batch_plan_no_longer_live(self):
        self.outside(plan_not_live)

    def test_a_held_answer_on_the_log_changes_nothing_and_stays_open(self):
        """Production's question rows answered while the package is held (an unscheduling confirmation, a spacing
        answer): nothing is recorded from them, and they stay open for when it is a package again."""
        self.signed()
        review_off(self)
        before = self.records()
        for entry in ("Confirm unscheduling: x", "Check spacing: x"):
            row = self.w.log_row(entry, ref=self.key, who="Production", reply="Unschedule. Spacing OK")
            self.turn(self.sync)
            self.assertEqual(self.records(), before)
            self.assertEqual(self.w.notion.prop(row, "Status"), "Open")
            self.assertEqual(self.w.model.calls, [])


class StoredPackageWritesOff(StoredPackageCases):
    """The same, with package writes off (the default): the write gate is never what holds it."""
    WRITES = False


SLOT_ = tpr.SLOT


# ---------- revision 2 corrections: the four verified defects ----------

BAD_TIME = "not a time"


class HeldCorrections(StoredPackageBase):
    """The card check holds before it dispatches to either the live-card step or the older steps; publish leaves held
    records out before it reads their retry or recheck times; sync reads only well-formed planner entries and keeps a
    held package's valid ones; package evidence reads the stored record even when the caller holds an empty meta."""

    # -- (1) the card check: held before dispatch, review on included
    def live_rows_seen(self, rounds=2) -> list:
        import script
        seen = mock.Mock(wraps=script.check_live)
        with mock.patch("script.check_live", seen):
            for _ in range(rounds):
                self.turn(lambda: self.w.run_check(self.ready))
        return [r[0] for c in seen.call_args_list for r in c.args[2]]

    def view_only_draft(self, status="draft"):
        """The review on, the plan a live highlight's, and the record a draft holding only the package view: package
        evidence that live_route() reads as legacy, so it is held."""
        self.signed()
        set_record(self, status, package=None)
        self.ask_for_changes()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        self.assertTrue(self.w.cfg["production_review"]["enabled"])
        self.assertEqual(logbook.live_route(self.w.cfg, con, self.key), "legacy")
        self.assertTrue(self.held())

    def check_holds_before_dispatch(self, status, selected=True):
        """selected: whether the card check's own query picks the post up at all (a scheduled one isn't open for
        changes: nothing is read or said about it)."""
        self.view_only_draft(status)
        before = self.kept()
        edges = self.edges()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            live = self.live_rows_seen()
            self.turn(lambda: self.w.run_check(self.ready, no_render=True))
        self.assertNotIn(self.key, live, "a held package was dispatched to the live-card step")
        self.assertEqual(self.held_calls(edges), {})
        self.assertEqual(self.w.model.calls, [])
        if selected:
            self.assert_kept(before)
        else:
            now = self.kept()
            self.assertEqual({k: now[k] for k in ("records", "files", "card", "planner", "said")},
                             {k: before[k] for k in ("records", "files", "card", "planner", "said")})
        self.assertNotIn("Traceback", out.getvalue())
        self.assertEqual(TRIPS, [])

    def test_check_holds_a_view_only_draft_with_the_review_on(self):
        self.check_holds_before_dispatch("draft")

    def test_check_leaves_a_view_only_scheduled_record_alone_with_the_review_on(self):
        self.check_holds_before_dispatch("scheduled", selected=False)

    def test_check_still_dispatches_a_package_routed_as_one(self):
        """The control: a signed-off package with the review on is not held and still goes to the live-card step."""
        self.signed()
        self.ask_for_changes()
        self.assertFalse(self.held())
        self.assertIn(self.key, self.live_rows_seen(rounds=1))
        self.assertEqual([r for r in self.log("Blocked") if r["entry"].startswith(HELD_ENTRY)], [])

    # -- (2) publish: held rows left out before retry_due and copy_due
    def sent_ctl(self):
        return {"publish.share_anyone_with_link": lambda cfg, copy, *a, **k: None if copy.name == self.ctl_name else False,
                "publish.metricool_draft": lambda brand, info, when: {
                    "uuid": f"ctl-{info['providers'][0]['network']}", "plannerUrl": "https://example.invalid/p", "reply": ""}}

    def publish_ref(self, ref):
        with mock.patch("sys.argv", ["publish.py", "t", "--ready-dir", str(self.ready), "--only", ref]):
            publish.main()

    def malformed_time_mixed_batch(self, status, **meta):
        self.signed()
        self.ctl_name = StoredPackageCases.control_post(self)
        review_off(self)
        set_record(self, status, at=BAD_TIME, **meta)
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        for ref, st, m in (("odd-failed", "failed", {"error": f"{DOWN}: x", "tries": 1, "at": BAD_TIME}),
                           ("odd-copy", "copy", {"at": BAD_TIME})):  # ordinary records with a malformed time: not sent
            con.execute("insert into publish values (?, ?, 'x', ?)", (ref, st, json.dumps(m)))
        con.commit()
        self.assertTrue(self.held())
        before = self.kept()
        edges = self.edges(self.sent_ctl())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.turn(lambda: self.publish_ref(CTL))  # forced, the unrelated post: it goes on
            st, m = StoredPackageCases.ctl_row(self)
            self.assertEqual((st, sorted(m.get("metricool") or {})), ("draft", ["tiktok", "youtube"]))
            for _ in range(2):
                self.turn(self.publish, self.publish_only)  # an ordinary run, and the held post forced
            self.assertIsInstance(publish.pending(con, self.w.cfg), int)
        self.assertEqual(self.held_calls(edges), {})
        self.assertEqual(self.ordinary.count("publish.share_anyone_with_link"), 1)
        self.assertEqual(self.ordinary.count("publish.metricool_draft"), 2)
        self.assertEqual(self.w.model.calls, [])
        self.assert_kept(before)
        self.assertNotIn("Traceback", out.getvalue())
        self.assertEqual(TRIPS, [])
        for ref in ("odd-failed", "odd-copy"):  # left exactly as they were
            self.assertEqual(json.loads(con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()[0])
                             ["at"], BAD_TIME)
        self.w.cfg["production_review"]["enabled"] = True  # routed as a package again: its bad time is never a crash
        self.assertIsInstance(publish.pending(con, self.w.cfg), int)

    def test_publish_skips_a_held_package_record_with_a_malformed_time(self):
        self.malformed_time_mixed_batch("package")

    def test_publish_skips_a_held_failed_record_with_a_malformed_time(self):
        self.malformed_time_mixed_batch("failed", error=f"{DOWN}: x", tries=1)

    # -- (3) sync: nested planner entries validated, held ownership kept
    def test_malformed_planner_entries_keep_held_ownership_and_other_rows(self):
        from datetime import datetime, timedelta
        uuids = released_once(lambda t: PackageNoLongerRouted.released(t))(self)
        st, meta = self.row()
        self.assertTrue(meta.get("per_network"))
        set_record(self, metricool={**meta["metricool"], "instagram": "junk", "x": {"uuid": ["bad"]}})
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        PackageNoLongerRouted.control_row(self, con, "ctl")
        con.execute("update publish set status = 'draft' where source_id = 'ctl'")
        for ref, m in (("bad-str", {"metricool": "u-str"}), ("bad-str-pn", {"metricool": "u-str", "per_network": True}),
                       ("bad-nets", {"metricool": {"tiktok": "x", "youtube": ["y"], "ig": None}, "per_network": True}),
                       ("bad-list", {"metricool": ["a"], "per_network": True})):
            con.execute("insert into publish values (?, 'draft', 'x', ?)", (ref, json.dumps(m)))
        con.commit()
        card = self.card()
        review_off(self)
        self.assertTrue(self.held())
        before = self.kept()
        others = {r: v for r, v in con.execute("select source_id, meta from publish where source_id like 'bad-%'")}
        later = (datetime.now() + timedelta(days=9)).strftime("%Y-%m-%dT%H:%M:%S")
        soon = (datetime.now() + timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%S")

        def entry(u, date, text="x", nets=None):
            return {"date": date, "draft": False, "networks": nets or {"tiktok": {"status": "PENDING"}},
                    "media": f"https://static.metricool.com/{u}.mp4", "title": "t", "text": text}
        snap = {**{u: entry(u, soon) for u in [*uuids, "ctl-u"]}, "odd-u": entry("odd-u", soon, nets={"tiktok": 5})}
        posts = {uuids[0]: entry(uuids[0], later), uuids[1]: entry(uuids[1], soon, text="edited outside"),
                 "ctl-u": entry("ctl-u", later), "odd-u": entry("odd-u", soon, nets={"tiktok": "PUBLISHED", "x": None}),
                 "junk-u": "not a mapping"}
        emitted, queued = mock.Mock(wraps=sync.emit), mock.Mock(wraps=sync.queue_update)
        out = io.StringIO()
        with mock.patch("sync.read_planner", lambda cfg, days: copy.deepcopy(posts)), \
                mock.patch("sync.set_schedule", side_effect=AssertionError("a planner entry was moved")), \
                mock.patch("sync.emit", emitted), mock.patch("sync.queue_update", queued), contextlib.redirect_stdout(out):
            new = REAL_METRICOOL(self.w.cfg, con, copy.deepcopy(snap))
            self.assertIsInstance(sync.planner_needed(self.w.cfg, con), bool)
            self.assertIn('"bad-nets"', sync.records(con, self.w.cfg))
            sync.clear_posted(self.w.cfg, con, posts, snap)
        con.commit()
        self.assertNotIn("junk-u", new)
        self.assertEqual(self.records(), before["records"])  # the held record, its invalid entries included, as it was
        self.assertEqual({r: v for r, v in con.execute("select source_id, meta from publish where source_id like 'bad-%'")},
                         others)
        for u in uuids:  # its valid entries are still its own: recognised as the held package's, never as anyone else's
            self.assertIn(f"{self.key}: release package held; its planner entry {u}", out.getvalue())
        self.assertEqual([c for c in emitted.call_args_list if c.args[1] == self.key or c.kwargs.get("card") == card], [])
        self.assertEqual([c for c in queued.call_args_list if c.args[1] == card], [])
        self.assertEqual(sorted((c.args[1], c.args[2]) for c in emitted.call_args_list),
                         [("ctl", "Changed outside pipeline")])  # the ordinary post goes on, as before
        self.assertNotIn("Traceback", out.getvalue())
        self.assertEqual(TRIPS, [])

    # -- (4) package evidence with an empty caller meta, through the actual release step
    def test_schedule_with_an_empty_caller_meta_still_holds_a_stored_package(self):
        released_once(lambda t: PackageNoLongerRouted.released(t))(self)
        self.assertEqual(self.row()[0], "scheduled")
        review_off(self)
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        self.assertTrue(logbook.package_held(self.w.cfg, con, self.key, {}))
        before = self.kept()
        edges = self.edges()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sync.schedule_post(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", {"Name": "x"}, {}, "k", {})
            sync.align_copy(self.w.cfg, con, self.key, f"https://www.notion.so/{self.pid}", {})
            con.commit()
        self.assertEqual(self.held_calls(edges), {})
        self.assertEqual(self.w.model.calls, [])
        self.assert_kept(before)

    def test_an_empty_caller_meta_never_holds_a_package_routed_as_one(self):
        self.signed()
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        self.addCleanup(con.close)
        self.assertFalse(logbook.package_held(self.w.cfg, con, self.key, {}))


class HeldCorrectionsWritesOff(HeldCorrections):
    """The same with package writes off (the default)."""
    WRITES = False


class PackageEvidence(unittest.TestCase):
    """logbook.package_evidence on a bare synthetic database: the stored record counts whatever meta the caller holds,
    and a database that can't be read is evidence (only a missing publish table is none)."""

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")

    def put(self, ref, status, meta):
        self.con.execute("insert into publish values (?, ?, 'x', ?)", (ref, status, meta if isinstance(meta, str)
                                                                          else json.dumps(meta)))

    def test_stored_markers_count_with_an_empty_or_stale_caller_meta(self):
        self.put("p", "scheduled", {"package": {"digest": "d"}, "metricool": {"tiktok": {"uuid": "u"}}, "per_network": True})
        self.put("v", "scheduled", {"package_view": {"v": 1}})
        self.put("s", "package", {})
        for ref in ("p", "v", "s"):
            for caller in ({}, {"metricool": {}}, None):
                with self.subTest(ref=ref, caller=caller):
                    self.assertTrue(logbook.package_evidence(self.con, ref, caller))

    def test_caller_markers_count_ahead_of_the_database(self):
        self.put("o", "draft", {"metricool": {"uuid": "u"}})
        self.assertTrue(logbook.package_evidence(self.con, "o", {"package_view": {}}))
        self.assertTrue(logbook.package_evidence(self.con, "none", {"package": {}}))

    def test_ordinary_records_are_no_evidence(self):
        self.put("o", "scheduled", {"metricool": {"uuid": "u"}})
        for ref, caller in (("o", {}), ("o", None), ("o", {"metricool": {}}), ("missing", {}), ("missing", None)):
            with self.subTest(ref=ref, caller=caller):
                self.assertFalse(logbook.package_evidence(self.con, ref, caller))

    def test_no_publish_table_is_no_evidence_unless_the_caller_holds_a_marker(self):
        con = sqlite3.connect(":memory:")
        self.addCleanup(con.close)
        self.assertFalse(logbook.package_evidence(con, "x", {}))
        self.assertFalse(logbook.package_evidence(con, "x"))
        self.assertTrue(logbook.package_evidence(con, "x", {"package_view": {}}))

    def test_a_database_that_cant_be_read_is_evidence_and_held(self):
        self.put("o", "scheduled", {"metricool": {"uuid": "u"}})
        self.put("p", "scheduled", {"package": {}})
        self.con.commit()
        cfg = {"production_review": {"enabled": True}}
        self.con.set_authorizer(lambda a, b, *r: sqlite3.SQLITE_DENY if b == "publish" else sqlite3.SQLITE_OK)
        for ref in ("o", "p"):
            for caller in ({}, None):
                with self.subTest(ref=ref, caller=caller):
                    self.assertTrue(logbook.package_evidence(self.con, ref, caller))
                    self.assertTrue(logbook.package_held(cfg, self.con, ref, caller))
        with self.assertRaises(sqlite3.DatabaseError):  # counted as "couldn't be counted", never as 0
            logbook.held_packages(cfg, self.con)

    def test_other_read_errors_are_evidence(self):
        class Broken:
            def execute(self, *_a, **_k):
                raise sqlite3.OperationalError("disk I/O error")
        self.assertTrue(logbook.package_evidence(Broken(), "x", {}))
        self.assertTrue(logbook.package_evidence(Broken(), "x"))


# ---------- ready-folder cleanup: complete, unfiltered planner coverage before the keep timer or a removal ----------

class ReadyFolderCoverage(unittest.TestCase):
    """sync.clear_posted on a bare synthetic database and a temporary ready folder. The keep timer starts, and the files
    are removed, only when every planner entry of the record reads as complete (no malformed or missing entry, valid
    distinct ids, one for every expected platform) and each has gone out everywhere. A record mixing valid and malformed
    entries keeps its files whether its timer is missing or expired; ordinary records still go on, and entries() still
    gives a record's valid entries to planner maintenance."""

    NETS = ("tiktok", "youtube")

    def setUp(self):
        from datetime import datetime, timedelta, timezone
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.rdir = self.tmp / "ready"
        self.rdir.mkdir()
        self.cfg = {"data": self.tmp}
        start(self, [*guards(), mock.patch("common.ready_dir", lambda cfg: self.rdir),
                     mock.patch("sync.emit", lambda *a, **k: None)])
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.execute("create table publish (source_id text primary key, status text, created_at text, meta text)")
        self.con.execute("create table drafts (source_id text, output text)")
        self.con.execute("create table scripts (source_id text, status text, page_url text)")
        self.expired = (datetime.now(timezone.utc) - timedelta(hours=sync.READY_KEEP_H + 1)).isoformat(timespec="seconds")
        self.recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        self.future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(timespec="seconds")
        self.n = 0

    def put(self, meta, timer=None):
        """A published ordinary record with one render in the ready folder; its ref."""
        self.n += 1
        ref, tag = f"r{self.n}", f"t{self.n:05d}"
        (self.rdir / f"2026-12-09_a_{tag}.mp4").write_text("x")
        self.con.execute("insert into drafts values (?, ?)", (ref, f"/out/2026-12-09_a_{tag}.mp4"))
        self.con.execute("insert into scripts values (?, 'rendered', null)", (ref,))
        m = meta if not isinstance(meta, dict) else {**meta, **({"all_live_at": timer} if timer else {})}
        self.con.execute("insert into publish values (?, 'published', 'x', ?)", (ref, m if isinstance(m, str) else json.dumps(m)))
        return ref

    def file(self, ref):
        return self.rdir / f"2026-12-09_a_t{int(ref[1:]):05d}.mp4"

    def meta(self, ref):
        return self.con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()[0]

    def clear(self, posts, snap=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sync.clear_posted(self.cfg, self.con, posts, snap or {})
        self.assertNotIn("Traceback", out.getvalue())
        self.assertEqual(TRIPS, [])

    def per_net(self, ents, nets=NETS):
        return {"per_network": True, "networks": list(nets), "metricool": ents}

    def valid(self):
        return self.per_net({"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}})

    # the platform each synthetic planner entry is for, so an entry is only ever shown out on its own platform
    PLATFORM = {"u-tt": "tiktok", "u-yt": "youtube", "u-1": "tiktok", "7": "tiktok", "c-tt": "tiktok", "c-yt": "youtube",
                "u-ad": "youtube"}

    @staticmethod
    def out(*nets, status="PUBLISHED"):
        """A planner entry (or its snapshot) showing each of nets with status."""
        return {"networks": {n: {"status": status} for n in nets}}

    def posts(self, *uuids):
        """Each entry PUBLISHED on its own platform (PLATFORM), never on another one."""
        return {u: self.out(self.PLATFORM[u]) for u in uuids}

    def kept(self, meta, posts, snap=None, timers=(None, "expired")):
        """meta's files stay and its record is unchanged (no timer started, nothing stamped) for each timer state."""
        for timer in timers:
            with self.subTest(timer=timer or "missing"):
                ref = self.put(copy.deepcopy(meta), timer=self.expired if timer == "expired" else timer)
                before = self.meta(ref)
                self.clear(copy.deepcopy(posts), copy.deepcopy(snap))
                self.assertTrue(self.file(ref).exists())
                self.assertEqual(self.meta(ref), before)

    def cleared(self, meta, posts, snap=None):
        """meta's timer starts when missing, and its files go once it has expired."""
        ref = self.put(copy.deepcopy(meta))
        self.clear(copy.deepcopy(posts), copy.deepcopy(snap))
        self.assertTrue(self.file(ref).exists())
        self.assertIn("all_live_at", json.loads(self.meta(ref)))
        ref = self.put(copy.deepcopy(meta), timer=self.expired)
        self.clear(copy.deepcopy(posts), copy.deepcopy(snap))
        self.assertFalse(self.file(ref).exists())
        self.assertIn("ready_cleared", json.loads(self.meta(ref)))

    BAD = {  # every expected platform must have one well-formed entry with its own usable id
        "mixed string": {"tiktok": {"uuid": "u-tt"}, "youtube": "u-yt"},
        "mixed list id": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": ["u-yt"]}},
        "mixed empty id": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": ""}},
        "mixed no id": {"tiktok": {"uuid": "u-tt"}, "youtube": {}},
        "mixed null": {"tiktok": {"uuid": "u-tt"}, "youtube": None},
        "mixed flag id": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": True}},
        "missing platform": {"tiktok": {"uuid": "u-tt"}},
        "repeated id": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-tt"}},
        "repeated id, number and text": {"tiktok": {"uuid": 7}, "youtube": {"uuid": "7"}},
        "extra malformed": {"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}, "x": ["junk"]},
    }

    def test_valid_control_starts_its_timer_then_is_removed_once_expired(self):
        ref = self.put(self.valid())
        self.clear(self.posts("u-tt", "u-yt"))
        self.assertTrue(self.file(ref).exists())
        self.assertIn("all_live_at", json.loads(self.meta(ref)))  # missing timer: started, files kept
        ref2 = self.put(self.valid(), timer=self.recent)
        ref3 = self.put(self.valid(), timer=self.expired)
        self.clear(self.posts("u-tt", "u-yt"))
        self.assertTrue(self.file(ref2).exists())
        self.assertFalse(self.file(ref3).exists())
        self.assertIn("ready_cleared", json.loads(self.meta(ref3)))

    def test_valid_legacy_records_are_still_cleared(self):
        shared = self.put({"metricool": {"uuid": "u-all"}}, timer=self.expired)  # one entry for every network
        listed = self.put({"metricool": {"uuid": "u-all2"}, "networks": ["tiktok", "youtube"]}, timer=self.expired)
        no_list = self.put({"per_network": True, "metricool": {"tiktok": {"uuid": "u-1"}}}, timer=self.expired)
        self.clear({"u-all": self.out("tiktok", "youtube"), "u-all2": self.out("tiktok", "youtube"),
                    **self.posts("u-1")})
        for ref in (shared, listed, no_list):
            with self.subTest(ref=ref):
                self.assertFalse(self.file(ref).exists())

    def test_incomplete_coverage_starts_no_timer_and_removes_nothing(self):
        for name, ents in self.BAD.items():
            for timer in (None, self.expired):
                with self.subTest(case=name, timer="expired" if timer else "missing"):
                    ref = self.put(self.per_net(ents), timer=timer)
                    before = self.meta(ref)
                    self.clear(self.posts("u-tt", "u-yt", "7"))
                    self.assertTrue(self.file(ref).exists())
                    self.assertEqual(self.meta(ref), before)  # no timer started, nothing stamped

    def test_unreadable_records_and_platform_lists_keep_their_files(self):
        cases = {
            "metricool a string": {"metricool": "u-tt"},
            "metricool a string, per network": {"metricool": "u-tt", "per_network": True},
            "metricool a list": {"metricool": ["u-tt"], "per_network": True},
            "metricool empty": {"metricool": {}, "per_network": True},
            "no metricool": {"per_network": True, "networks": ["tiktok"]},
            "shared entry without an id": {"metricool": {"uuid": None}},
            "shared entry with a list id": {"metricool": {"uuid": ["u-tt"]}},
            "networks a string": {"per_network": True, "networks": "tiktok", "metricool": {"tiktok": {"uuid": "u-tt"}}},
            "networks with a non-name": {"per_network": True, "networks": ["tiktok", 5],
                                         "metricool": {"tiktok": {"uuid": "u-tt"}}},
        }
        for name, meta in cases.items():
            for timer in (None, self.expired):
                with self.subTest(case=name, timer="expired" if timer else "missing"):
                    ref = self.put(meta, timer=timer)
                    before = self.meta(ref)
                    self.clear(self.posts("u-tt"))
                    self.assertTrue(self.file(ref).exists())
                    self.assertEqual(self.meta(ref), before)
        for raw in ("not json", "[1, 2]"):
            with self.subTest(meta=raw):
                ref = self.put(raw)
                self.clear(self.posts("u-tt"))
                self.assertTrue(self.file(ref).exists())
                self.assertEqual(self.meta(ref), raw)

    def test_every_platform_needs_its_own_proof(self):
        ref = self.put(self.valid(), timer=self.expired)
        before = self.meta(ref)
        tt = self.out("tiktok")
        for posts, snap in (({"u-tt": tt}, {}),  # one platform's entry not seen anywhere
                            ({"u-tt": tt, "u-yt": self.out("youtube", status="PENDING")}, {}),
                            ({"u-tt": tt, "u-yt": {"networks": {"youtube": "PUBLISHED"}}}, {}),
                            ({"u-tt": tt}, {"u-yt": {"networks": {"youtube": "PUBLISHED", "x": None}}}),
                            ({"u-tt": tt}, {"u-yt": {"networks": "PUBLISHED"}}),
                            ({"u-tt": tt}, {"u-yt": {"draft": False, "date": "not a time", "networks": {}}})):
            with self.subTest(posts=posts, snap=snap):
                self.clear(copy.deepcopy(posts), copy.deepcopy(snap))
                self.assertTrue(self.file(ref).exists())
                self.assertEqual(self.meta(ref), before)
        self.clear({"u-tt": tt}, {"u-yt": self.out("youtube")})  # out, then gone
        self.assertFalse(self.file(ref).exists())

    def test_a_timer_that_cant_be_read_keeps_the_files(self):
        for timer in ("not a time", "2026-12-01T00:00:00", "", None, 0, [], self.future):
            # unreadable, without its UTC offset, there but empty, or later than now: never restarted, never expired
            with self.subTest(timer=timer):
                ref = self.put({**self.valid(), "all_live_at": timer})
                before = self.meta(ref)
                self.clear(self.posts("u-tt", "u-yt"))
                self.assertTrue(self.file(ref).exists())
                self.assertEqual(self.meta(ref), before)

    def test_a_cleared_mark_that_is_there_is_never_cleared_again(self):
        for mark in ("", None, 0):
            with self.subTest(mark=mark):
                ref = self.put({**self.valid(), "ready_cleared": mark}, timer=self.expired)
                before = self.meta(ref)
                self.clear(self.posts("u-tt", "u-yt"))
                self.assertTrue(self.file(ref).exists())
                self.assertEqual(self.meta(ref), before)

    # ---- each platform's own positive proof, through exact ids ----

    def test_an_entry_out_on_another_platform_proves_nothing(self):
        """The record ties each id to its platform: an entry shown out only on another platform keeps the files."""
        cases = {
            "youtube entry out on tiktok": {"u-tt": self.out("tiktok"), "u-yt": self.out("tiktok")},
            "platforms swapped": {"u-tt": self.out("youtube"), "u-yt": self.out("tiktok")},
            "tiktok entry out on youtube": {"u-tt": self.out("youtube"), "u-yt": self.out("youtube")},
            "own platform pending, another out": {"u-tt": self.out("tiktok"),
                                                  "u-yt": {"networks": {"youtube": {"status": "PENDING"},
                                                                        "tiktok": {"status": "PUBLISHED"}}}},
            "status not text": {"u-tt": self.out("tiktok"), "u-yt": {"networks": {"youtube": {"status": ["PUBLISHED"]}}}},
        }
        for name, posts in cases.items():
            with self.subTest(case=name):
                self.kept(self.valid(), posts)
        for name, posts in cases.items():  # the same, once the entries left the planner (from the last snapshot)
            with self.subTest(case=name, source="snapshot"):
                self.kept(self.valid(), {}, posts)

    def test_padded_or_inexact_ids_never_match(self):
        """Only the exact stored id (as ownership keys it) is matched: padded, numeric or odd ids keep the files, even
        when the planner shows an entry under either spelling as out on the right platform."""
        posts = {**self.posts("u-tt", "u-yt"), " u-yt": self.out("youtube"), "u-yt ": self.out("youtube"),
                 "u-yt\n": self.out("youtube"), "42": self.out("youtube"), "u yt": self.out("youtube"),
                 "u_yt": self.out("youtube"), "U-YT": self.out("youtube")}
        for bad in (" u-yt", "u-yt ", "u-yt\n", "\tu-yt", 42, 42.0, "u yt", "u_yt", "u-yt/x"):
            with self.subTest(id=bad):
                self.kept(self.per_net({"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": bad}}), posts)
        for bad in (" u-all", "u-all ", 42):  # one shared entry for every network
            with self.subTest(shared=bad):
                self.kept({"metricool": {"uuid": bad}}, {"u-all": self.out("tiktok"), " u-all": self.out("tiktok"),
                                                         "u-all ": self.out("tiktok"), "42": self.out("tiktok")})
        self.kept(self.per_net({"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "U-YT"}}), self.posts("u-tt", "u-yt"))

    def test_partial_or_stale_snapshots_prove_nothing(self):
        """Once an entry has left the planner only its last snapshot showing it PUBLISHED on its own platform, and on
        every network it was for, proves it went out. Its scheduled time having passed never does."""
        from datetime import datetime, timedelta
        past = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%S")
        tt = self.posts("u-tt")
        stale = {
            "scheduled, time passed": {"draft": False, "date": past, **self.out("youtube", status="SCHEDULED")},
            "time passed, no networks": {"draft": False, "date": past},
            "time passed, networks empty": {"draft": False, "date": past, "networks": {}},
            "time passed, networks null": {"draft": False, "date": past, "networks": None},
            "only another network out": {"draft": False, "date": past, **self.out("tiktok")},
            "one of its networks out": {"draft": False, "date": past,
                                        "networks": {"youtube": {"status": "PUBLISHED"}, "tiktok": {"status": "PENDING"}}},
            "a status that isn't one": {"draft": False, "date": past, "networks": {"youtube": {}}},
            "empty snapshot": {},
            "not a mapping": "PUBLISHED",
        }
        for name, old in stale.items():
            with self.subTest(case=name):
                self.kept(self.valid(), tt, {"u-yt": old})
        with self.subTest(case="the planner as it is now wins over an older snapshot"):
            self.kept(self.valid(), {**tt, "u-yt": self.out("youtube", status="PENDING")}, {"u-yt": self.out("youtube")})
        with self.subTest(case="snapshot of another id only"):
            self.kept(self.valid(), tt, {" u-yt": self.out("youtube"), "u-yt2": self.out("youtube")})
        with self.subTest(case="current entry, time passed, not published"):
            self.kept(self.valid(), {**tt, "u-yt": {"draft": False, "date": past,
                                                     **self.out("youtube", status="SCHEDULED")}})

    def test_shared_legacy_entries_need_every_platform(self):
        """One entry for every network (older records): every platform the record lists, and every network the entry
        shows, must be PUBLISHED; a malformed platform list keeps the files."""
        listed = {"metricool": {"uuid": "u-all"}, "networks": ["tiktok", "youtube"]}
        for name, entry in {"only one listed platform out": self.out("tiktok"),
                            "one out, one pending": {"networks": {"tiktok": {"status": "PUBLISHED"},
                                                                  "youtube": {"status": "PENDING"}}},
                            "no networks": {"draft": False, "date": "2026-12-01T10:00:00"}}.items():
            with self.subTest(case=name):
                self.kept(listed, {"u-all": entry})
                self.kept(listed, {}, {"u-all": entry})
        for name, meta in {"unlisted, one pending": {"metricool": {"uuid": "u-all"}},
                           "platform repeated": {**listed, "networks": ["tiktok", "tiktok"]},
                           "platform padded": {**listed, "networks": ["tiktok ", "youtube"]},
                           "platform list a string": {**listed, "networks": "tiktok"}}.items():
            with self.subTest(case=name):
                self.kept(meta, {"u-all": {"networks": {"tiktok": {"status": "PUBLISHED"},
                                                        "youtube": {"status": "PENDING"}}}})
        with self.subTest(case="valid control"):
            self.cleared(listed, {"u-all": self.out("tiktok", "youtube")})
        with self.subTest(case="valid control, from the snapshot"):
            self.cleared(listed, {}, {"u-all": self.out("tiktok", "youtube")})

    def test_blank_padded_or_malformed_network_keys_prove_nothing(self):
        """Every network an entry (or its last snapshot) shows must be a plain platform name: a blank, padded or
        malformed key is never proof, even on a shared legacy row without a platform list, in either timer state."""
        keys = ("", " ", "tiktok ", " tiktok", "\ttiktok", "tiktok\n", "tiktok+youtube", "tiktok*", "*")
        unlisted = {"metricool": {"uuid": "u-all"}}
        listed = {**unlisted, "networks": ["tiktok", "youtube"]}
        for key in keys:
            alone = {"networks": {key: {"status": "PUBLISHED"}}}
            beside = {"networks": {"tiktok": {"status": "PUBLISHED"}, "youtube": {"status": "PUBLISHED"},
                                   key: {"status": "PUBLISHED"}}}
            for name, meta, entry in (("shared, unlisted, only that key", unlisted, alone),
                                      ("shared, unlisted, beside published platforms", unlisted, beside),
                                      ("shared, listed, beside published platforms", listed, beside)):
                with self.subTest(key=key, case=name):
                    self.kept(meta, {"u-all": entry})
                with self.subTest(key=key, case=name, source="snapshot"):
                    self.kept(meta, {}, {"u-all": entry})
            yt = {"networks": {"youtube": {"status": "PUBLISHED"}, key: {"status": "PUBLISHED"}}}
            with self.subTest(key=key, case="per network, beside its own platform"):
                self.kept(self.valid(), {**self.posts("u-tt"), "u-yt": yt})
            with self.subTest(key=key, case="per network, beside its own platform", source="snapshot"):
                self.kept(self.valid(), self.posts("u-tt"), {"u-yt": yt})
        with self.subTest(case="valid control, shared and unlisted"):
            self.cleared(unlisted, {"u-all": self.out("tiktok", "youtube")})
        with self.subTest(case="valid control, shared and unlisted, from the snapshot"):
            self.cleared(unlisted, {}, {"u-all": self.out("tiktok")})

    def test_an_adopted_entry_keeps_its_platform(self):
        """An entry adopted from outside production ("<platforms>*<id end>") is tied to the platforms in its key."""
        meta = self.per_net({"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}, "youtube*u-ad": {"uuid": "u-ad"}})
        with self.subTest(case="out on another platform"):
            self.kept(meta, {**self.posts("u-tt", "u-yt"), "u-ad": self.out("tiktok")})
        for key in ("*u-ad", "youtube*", "+youtube*u-ad", "you tube*u-ad"):
            with self.subTest(key=key):
                self.kept(self.per_net({"tiktok": {"uuid": "u-tt"}, "youtube": {"uuid": "u-yt"}, key: {"uuid": "u-ad"}}),
                          self.posts("u-tt", "u-yt", "u-ad"))
        with self.subTest(case="valid control"):
            self.cleared(meta, self.posts("u-tt", "u-yt", "u-ad"))

    def test_valid_controls_in_both_timer_states(self):
        """Each entry shown out on its own platform, now or in its last snapshot: the timer starts, then the files go."""
        for name, (posts, snap) in {"planner now": (self.posts("u-tt", "u-yt"), {}),
                                    "one gone, from its snapshot": (self.posts("u-tt"), {"u-yt": self.out("youtube")}),
                                    "both gone": ({}, {"u-tt": self.out("tiktok"), "u-yt": self.out("youtube")})}.items():
            with self.subTest(case=name):
                self.cleared(self.valid(), posts, snap)

    def test_mixed_batch_through_the_planner_pass(self):
        """The actual maintenance pass (sync.metricool, which ends in clear_posted): the mixed record keeps its files
        and its valid entry's planner ownership; the valid control in the same pass is cleared."""
        mixed = self.put(self.per_net(self.BAD["mixed string"]), timer=self.expired)
        missing = self.put(self.per_net(self.BAD["missing platform"]), timer=self.expired)
        ctl = self.put(self.per_net({"tiktok": {"uuid": "c-tt"}, "youtube": {"uuid": "c-yt"}}), timer=self.expired)
        before = {r: self.meta(r) for r in (mixed, missing)}
        self.assertEqual(sorted(sync.entries(json.loads(before[mixed]))), ["tiktok"])  # its valid entry, still its own
        posts = {u: {"date": "2026-12-01T10:00:00", "draft": False, **self.out(self.PLATFORM[u]),
                     "media": f"https://static.metricool.com/{u}.mp4", "title": "t", "text": "x"}
                 for u in ("u-tt", "u-yt", "c-tt", "c-yt")}  # each published on its own platform only
        cfg = {**self.cfg, "metricool": {"brand_id": "b"}}
        with mock.patch("sync.read_planner", lambda cfg, days: copy.deepcopy(posts)), \
                mock.patch("sync.trouble_cleared", lambda *a, **k: None), \
                mock.patch("sync.set_schedule", side_effect=AssertionError("a planner entry was moved")), \
                contextlib.redirect_stdout(io.StringIO()):
            for snap in ({}, copy.deepcopy(posts)):
                REAL_METRICOOL(cfg, self.con, snap)
        for r in (mixed, missing):
            self.assertTrue(self.file(r).exists())
            self.assertEqual(self.meta(r), before[r])
        self.assertFalse(self.file(ctl).exists())
        self.assertIn("ready_cleared", json.loads(self.meta(ctl)))
        self.assertEqual(TRIPS, [])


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
                 Probe),
                # OF-004 revision 2: an answer lost after the request took effect, then two more syncs
                ("lost create answer", lambda t: (t.signed(), t.planner.lose.add("create"), t.turn(t.sync), t.turn(t.sync),
                                                  t.turn(t.sync)), Probe),
                ("lost schedule answer", lambda t: (t.signed(), t.planner.lose.add("schedule"), t.turn(t.sync),
                                                    t.turn(t.sync), t.turn(t.sync)), Probe),
                ("lost schedule, not queued", lambda t: (t.signed(), t.planner.lose.add("schedule"),
                                                         setattr(t.planner, "sticks", False), t.turn(t.sync),
                                                         t.turn(t.sync), t.turn(t.sync)), Probe),
                ("contract missing a guarantee", lambda t: (t.signed(), setattr(t.planner, "guarantees", frozenset(
                    release.PLANNER_GUARANTEES - {"operation_lookup"})), t.turn(t.sync)), Probe),
                ("held, review off", lambda t: (t.signed(), review_off(t), [t.turn(
                    t.publish, lambda: t.w.run_check(t.ready), t.sync) for _ in range(3)]), Probe)):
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
