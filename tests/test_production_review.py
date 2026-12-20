"""The one-pass live review on the real paths: whose words count, what is checked once, how broken-off writes recover, and
what stays a question. Offline fixtures only (the in-memory Notion, model and media edges of test_production_cost)."""
import copy
import fcntl
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_production_cost as tpc  # noqa: E402
import autoedit as ae  # noqa: E402
import common  # noqa: E402
import live  # noqa: E402
import notion_api  # noqa: E402
import script  # noqa: E402

TALK, LIFT = "How I Keep Going", "Six Clean Hammer Curls"


class Review(unittest.TestCase):
    SETS = None

    def setUp(self):
        self.w = w = tpc.World()
        if self.SETS:
            w.lives({tpc.SID: w.live(sets=copy.deepcopy(self.SETS))})
        self.ready()
        ctx = w.on()
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        w.run_live()
        self.before = list(w.local)

    def ready(self):
        pass

    def turn(self, *steps, minutes=10):
        self.w.reset()
        self.w.notion.tick(minutes)
        for s in steps or (self.w.watch,):
            s()

    def keep(self, cid, why="Keep it."):
        pid = self.w.row(cid)
        self.w.notion.set(pid, "Why", why)
        self.w.notion.set(pid, "Decision", "Keep")
        return pid

    def carded(self, *cids):
        for c in cids or ("L1", "L2"):
            self.keep(c)
        self.turn()

    def blocks(self) -> list:
        return [r for r in self.w.outbox() if r.get("type") == "Blocked"]

    def plan(self, title) -> dict | None:
        return next((x for x in self.w.plans() if x["plan"]["title"] == title), None)

    def quiet(self):
        self.assertEqual((self.w.model.calls, self.w.notion.writes(), self.w.local), ([], [], []))


class WhoseWords(Review):
    def test_productions_own_note_is_not_news(self):
        self.carded()
        pid = self.w.card(TALK)
        self.w.notion.comment(pid, "Production: noted.", tpc.BOT)
        self.w.notion.append(pid, [{"type": "paragraph", "paragraph": {"rich_text": tpc.rich("A line from production")}}], tpc.BOT)
        self.w.notion.touch(pid, tpc.BOT)
        self.turn()
        self.quiet()
        self.turn()
        self.quiet()

    def test_a_comment_and_its_later_edit_both_count(self):
        pid = self.keep("L1", "from 0:07:00 to 0:07:20")  # nothing checked is there, and it isn't said there either
        with mock.patch.object(live, "backing", lambda *a: None):
            self.turn()
            self.assertEqual(len(self.blocks()), 1)
            cid = self.w.notion.comment(pid, "Let me look.")
            self.turn()
            self.turn()
            self.assertEqual(len(self.blocks()), 2)  # looked at again because of the comment, once
            self.w.notion.edit_comment(pid, cid, "Let me look again.")
            self.turn()
            self.assertEqual(len(self.blocks()), 3)
            self.turn()
            self.quiet()

    def test_a_comment_whose_author_is_unknown_counts_as_a_persons(self):
        self.carded("L1")
        pid = self.w.card(TALK)
        self.w.notion.hide_authors = True
        self.w.notion.comment(pid, "Please use another title.", tpc.DOT)
        self.w.notion.set(pid, "Pre-edit review", "Changes requested")
        self.w.model.say["revise"] = lambda p: {"changed": True, "title": "Another Title", "subtitle": None, "drop": [],
                                                "data_card_lines": None, "payoff_lands": {"kind": "spoken", "scene": 1,
                                                                                          "promise": "x", "quote": "show up"}}
        self.turn()
        self.assertEqual((self.w.model.calls, self.plan("Another Title")["version"]), (["revise"], 2))

    def test_unknown_authors_dont_turn_productions_text_into_edits(self):
        self.w.notion.hide_authors = True
        self.carded()
        self.turn()
        self.turn()
        self.quiet()

    def test_an_edit_in_the_same_minute_as_the_last_read_is_seen(self):
        self.carded("L1")  # edit times are whole minutes: the time alone can't show this change
        pid = self.w.card(TALK)
        at = self.w.notion.pages[pid]["last_edited_time"]
        self.w.notion.edit_line(pid, f'Title: "{TALK}"', 'Title: "Just Show Up"')
        self.w.notion.set(pid, "Pre-edit review", "Changes requested")
        self.assertEqual(self.w.notion.pages[pid]["last_edited_time"], at)
        self.turn(minutes=0)
        self.assertEqual(self.plan("Just Show Up")["version"], 2)

    def test_one_edit_leaves_the_sibling_alone(self):
        self.carded()
        self.turn()
        pid, other = self.w.card(TALK), self.w.card(LIFT)
        self.w.notion.edit_line(pid, f'Title: "{TALK}"', 'Title: "Just Show Up"')
        self.w.notion.set(pid, "Pre-edit review", "Changes requested")
        self.turn()
        self.assertFalse([p for _, p, b in self.w.notion.writes() if other in p or other in json.dumps(b)])
        self.assertEqual((self.plan(LIFT)["version"], self.plan("Just Show Up")["version"]), (1, 2))


class Ranges(Review):
    """Two sets of the same lift: the times in a note can point at the other one."""
    SETS = {"0": tpc.one_set(1, "hammer curl", 120.0), "1": tpc.one_set(2, "hammer curl", 300.0)}

    def test_two_checked_ranges_are_one_question_and_the_answer_decides(self):
        self.keep("L2", "Use 0:05:00 to 0:05:28.")
        self.keep("L1")
        self.turn()
        b = self.blocks()
        self.assertEqual(len(b), 1)
        self.assertIn("disagree", b[0]["details"])
        self.assertIsNone(self.plan(LIFT))
        self.assertIsNotNone(self.plan(TALK))  # the independent clip went on
        self.assertEqual(self.w.notion.prop(self.w.row("L2"), "Decision"), "Keep")  # production banks nothing
        self.turn()
        self.assertEqual(len(self.blocks()), 1)
        q = next(p["id"] for p in self.w.notion.rows(tpc.LOG_DB) if notion_api.prop(p, "Type") == "Blocked")
        self.w.notion.set(q, "Reply", "0:05:00 to 0:05:28")
        self.turn()
        self.turn()
        p = self.plan(LIFT)["plan"]["live"]
        self.assertTrue(299 <= p["start"] <= 300 and 328 <= p["end"] <= 330, p)
        self.assertEqual(len(self.blocks()), 1)

    def test_times_nothing_supports_are_named_not_guessed(self):
        self.keep("L2", "It was around 0:08:00 to 0:08:20 I think.")
        self.turn()
        p = self.plan(LIFT)["plan"]
        self.assertAlmostEqual(p["live"]["start"], 119.0, delta=1.5)
        self.assertIn("0:08:00", "\n".join(p["flags"]))
        self.assertEqual(self.w.model.calls, [])

    def test_clock_times_are_not_source_times(self):
        self.assertEqual(live.stated_ranges("post it 6:00 to 7:30 PM"), [])
        self.assertEqual(live.stated_ranges("0:02:00 to 0:02:28"), [(120.0, 148.0)])


class Audio(Review):
    def test_each_boundary_of_the_lift_is_heard_once(self):
        self.assertEqual(self.before.count("boundary audio check"), 4)  # two ends of two clips, before the batch
        self.carded()
        self.assertEqual(self.w.local.count("boundary audio check"), 0)
        self.assertEqual(self.w.model.calls, [])

    def test_other_rules_are_checked_again(self):
        self.keep("L2")
        with mock.patch.object(live, "CHECKS_V", live.CHECKS_V + "x"):
            self.turn()
        self.assertGreater(self.w.local.count("boundary audio check"), 0)


class Reps(Review):
    def ready(self):
        self.w.lives({tpc.SID: self.w.live(sets={"0": tpc.one_set(1, "hammer curl", 120.0, done=self.DONE, tried=self.DONE + 1)})})
        self.w.model.say["verify lift"] = lambda p: {
            "setup": 2, "reps": [{"end": 16 * (i + 1), "completed": i < self.DONE} for i in range(self.DONE + 1)], "in_frame": True,
            "out_of_frame": [], "cut": None, "others": None, "box": [0, 0, 1, 1]}
        self.w.count_reps = lambda *a: self.DONE


class FiveAndAnAttempt(Reps):
    DONE = 5

    def test_the_attempt_stays_in_the_clip_without_credit(self):
        self.carded("L2")
        p = self.plan(LIFT)["plan"]
        self.assertEqual(p["live"]["reps"], 5)
        self.assertIn("not counted as completed: 1 borderline attempt", "\n".join(p["flags"]))


class FourAndAnAttempt(Reps):
    DONE = 4

    def test_it_is_a_blocker_and_production_banks_nothing(self):
        row = self.w.row("B1")  # not proposed, and still the reviewer's to decide
        self.assertEqual((self.w.notion.prop(row, "Status"), self.w.notion.prop(row, "Candidate")),
                         ("Waiting on Dot", f"B1. {LIFT}"))
        self.keep("B1")
        self.turn()
        self.turn()
        self.assertIsNone(self.plan(LIFT))
        self.assertEqual((self.w.notion.prop(row, "Decision"), self.w.notion.prop(row, "Status")), ("Keep", "Waiting on Dot"))
        b = self.blocks()
        self.assertEqual(len(b), 1)
        self.assertIn("reps", b[0]["details"])


class BrokenOff(Review):
    def lose(self, when, hit, err=None):
        self.w.notion.faults.append((when, hit, err or TimeoutError("lost")))

    def test_a_card_whose_confirmation_was_lost_is_found_again(self):
        self.keep("L2")
        self.lose("after", lambda m, p, b: p == "pages" and tpc.CAL_DB in json.dumps(b))
        self.turn()
        self.turn()
        self.assertEqual((len(self.w.notion.cards()), self.plan(LIFT)["version"]), (1, 1))
        self.assertEqual(self.w.notion.prop(self.w.row("L2"), "Status"), "Card made")

    def test_a_card_that_never_arrived_is_made_once(self):
        self.keep("L2")
        self.lose("before", lambda m, p, b: p == "pages" and tpc.CAL_DB in json.dumps(b))
        self.turn()
        self.assertEqual(len(self.w.notion.cards()), 0)
        self.turn()
        self.assertEqual(len(self.w.notion.cards()), 1)

    def test_a_row_update_that_failed_doesnt_make_another_card(self):
        self.keep("L2")
        self.lose("before", lambda m, p, b: m == "PATCH" and self.w.row("L2") in p, 503)
        self.turn()
        self.turn()
        self.assertEqual(len(self.w.notion.cards()), 1)
        self.assertEqual(self.w.notion.prop(self.w.row("L2"), "Status"), "Card made")

    def test_a_half_written_new_version_is_finished_not_repeated(self):
        self.carded("L1")
        pid = self.w.card(TALK)
        self.w.notion.edit_line(pid, f'Title: "{TALK}"', 'Title: "Just Show Up"')
        self.w.notion.set(pid, "Pre-edit review", "Changes requested")
        self.lose("after", lambda m, p, b: p.endswith("/children") and m == "PATCH")
        self.turn()
        self.turn()
        heads = [x for x in self.w.notion.lines(pid) if x.startswith("Pre-edit script v2")]
        self.assertEqual((len(heads), self.plan("Just Show Up")["version"]), (1, 2))

    def test_a_log_row_whose_confirmation_was_lost_isnt_sent_twice(self):
        self.keep("L2", "Use 0:02:00 to 0:02:28.")
        self.lose("after", lambda m, p, b: p == "pages" and tpc.LOG_DB in json.dumps(b))
        self.turn()
        self.turn()
        rows = [notion_api.prop(p, "Entry") for p in self.w.notion.rows(tpc.LOG_DB)]
        self.assertEqual(len(rows), len(set(rows)))  # the lost one was found by its id, not sent again
        self.assertEqual(len([x for x in self.w.outbox() if x.get("type") == "Note" and x.get("ref") == "live-batch"]), 1)
        self.assertEqual(self.w.model.calls, [])

    def test_throttling_waits_and_goes_on(self):
        self.keep("L2")
        for m in ("GET", "POST", "PATCH"):
            self.lose("before", lambda a, p, b, m=m: a == m, 429)
        self.turn()
        self.assertEqual(len(self.w.notion.cards()), 1)
        self.assertEqual(self.w.notion.prop(self.w.row("L2"), "Status"), "Card made")

    def test_every_page_of_an_answer_is_read(self):
        self.w.notion.cap = 1
        self.carded()
        self.assertEqual(len(self.w.notion.cards()), 2)
        pid = self.w.card(TALK)
        for i in range(3):
            self.w.notion.comment(pid, f"note {i}", tpc.BOT)
        self.w.notion.comment(pid, 'format: one-off')  # a person's, on the last page
        self.w.notion.edit_line(pid, f'Title: "{TALK}"', 'Title: "Just Show Up"')
        self.w.notion.set(pid, "Pre-edit review", "Changes requested")
        self.turn()
        p = self.plan("Just Show Up")
        self.assertEqual(p["version"], 2)
        self.assertIn("a one-off", "\n".join(p["plan"]["flags"]))


class MidRun(Review):
    def test_a_row_changed_while_its_plan_is_made_is_read_again(self):
        pid = self.keep("L2")
        n = self.w.notion

        def change(method, path):
            if method == "POST" and path == "pages" or method == "GET" and path.startswith(f"pages/{pid}"):
                n.before = None
                n.set(pid, "Why", "Wait, hold on with this one.")
        n.before = change
        self.turn()
        self.assertEqual(len(n.cards()), 0)
        self.assertEqual(self.blocks(), [])
        self.turn()
        self.assertEqual(len(n.cards()), 1)
        self.assertIn("hold on", "\n".join(self.plan(LIFT)["plan"]["flags"]))

    def test_an_approval_taken_back_before_the_render_stops_it(self):
        self.carded("L2")
        pid, n = self.w.card(LIFT), self.w.notion
        n.set(pid, "Pre-edit review", "Approved")

        def change(method, path):
            if method == "GET" and path.startswith(f"pages/{pid}"):
                n.before = None
                n.set(pid, "Pre-edit review", "Pending")
        n.before = change
        self.turn()
        self.assertEqual((self.w.local.count("render"), self.plan(LIFT)["status"]), (0, "pending"))

    def test_a_second_run_leaves_the_work_to_the_first(self):
        self.keep("L2")
        with open(self.w.cfg["data"] / ".production-writer.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.turn()
            self.assertEqual((self.w.notion.calls, self.w.model.calls), ([], []))
        self.turn()
        self.assertEqual(len(self.w.notion.cards()), 1)


class Exports(Review):
    def check(self, f, words, **plan):
        man = {"path": str(self.w.media), "duration_s": 9.0, "source_id": "s"}
        with mock.patch.object(ae, "transcribe_file", lambda p: self.w.local.append("listened") or "heard", create=True):
            return ae.checked_export(self.w.cfg, f, {"mode": "full_take", "live": {"lift": False}, **plan}, man, words, 9.0, 0.0)

    def test_the_same_bytes_are_played_once_unless_something_else_is_expected(self):
        self.w.reset()
        a, b = self.w.d / "a.mp4", self.w.d / "b.mp4"
        a.write_bytes(b"export"), b.write_bytes(b"export")
        one, two = [{"w": "show"}], [{"w": "shows"}]
        self.check(a, one), self.check(b, one)
        self.assertEqual(self.w.local, ["picture check", "playback check"])
        self.check(b, two)  # other captions on identical bytes
        self.assertEqual(self.w.local.count("playback check"), 2)
        with mock.patch.object(ae, "EXPORT_V", "next"):
            self.check(b, two)
        self.assertEqual((self.w.local.count("playback check"), self.w.local.count("picture check")), (3, 2))
        b.write_bytes(b"other")
        self.check(b, two)
        self.assertEqual(self.w.local.count("playback check"), 4)

    def test_a_failed_check_is_never_remembered(self):
        self.w.reset()
        f = self.w.d / "a.mp4"
        f.write_bytes(b"export")
        bad = {"problems": ["frozen"], "file": "a.mp4"}
        with mock.patch.object(ae, "verify_export", lambda *a, **k: self.w.local.append("playback check") or bad):
            self.assertEqual(self.check(f, [])["problems"], ["frozen"])
            self.check(f, [])
        self.assertEqual(self.w.local.count("playback check"), 2)


class Derived(unittest.TestCase):
    def setUp(self):
        import tempfile
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.cfg = {"data": Path(t.name), "production_review": {"enabled": True, "cache_entries": 3}}
        self.made = []

    def get(self, part, version="1"):
        return common.cached(self.cfg, "k", version, [part], lambda: self.made.append(part) or {"of": part})

    def test_made_once_per_input_and_rules(self):
        self.get("a"), self.get("a")
        self.assertEqual(self.made, ["a"])
        self.get("a", "2")
        self.assertEqual(self.made, ["a", "a"])

    def test_old_and_damaged_files_are_misses(self):
        p = self.cfg["data"] / common.CACHE_FILE
        for text in ("not json", "[]", json.dumps({"k:x": {"of": "a"}}), json.dumps({"format": 0, "entries": {}}),
                     json.dumps({"format": 1, "entries": []})):
            self.made.clear()
            p.write_text(text)
            self.assertEqual(self.get("a"), {"of": "a"})
            self.assertEqual(self.made, ["a"], text)

    def test_it_stays_small(self):
        for x in "abcdef":
            self.get(x)
        self.assertEqual(len(json.loads((self.cfg["data"] / common.CACHE_FILE).read_text())["entries"]), 3)
        self.made.clear()
        self.get("f"), self.get("a")
        self.assertEqual(self.made, ["a"])

    def test_off_means_off(self):
        self.cfg["production_review"] = {"enabled": "yes"}  # only true switches it on
        self.get("a"), self.get("a")
        self.assertEqual(self.made, ["a", "a"])
        self.assertEqual(list(self.cfg["data"].iterdir()), [])


class Usage(unittest.TestCase):
    RATES = {"m": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5}}
    FULL = {"input": 1000, "output": 100, "cache_read": 0, "cache_write": 0, "billing": "api", "models": {
        "m": {"inputTokens": 1000, "outputTokens": 100, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}}

    def test_an_unknown_is_null_and_says_so(self):
        u = common.model_use([{"billing": "unknown"}], self.RATES)
        self.assertEqual((u["tokens"]["input"], u["tokens_status"], u["cost_usd_estimate"], u["cost_status"]),
                         (None, "unavailable", None, "unavailable"))
        u = common.model_use([self.FULL, {"billing": "api"}], self.RATES)
        self.assertEqual((u["tokens_status"], u["cost_usd_estimate"], u["calls_cost_unavailable"]), ("partial", None, 1))

    def test_a_cost_only_from_known_usage_and_rates(self):
        self.assertEqual(common.model_use([self.FULL], self.RATES)["cost_usd_estimate"], 0.003)
        self.assertIsNone(common.model_use([self.FULL], {})["cost_usd_estimate"])

    def test_the_subscription_is_counted_apart(self):
        u = common.model_use([{**self.FULL, "billing": "subscription"}], self.RATES)
        self.assertEqual((u["cost_status"], u["cost_usd_estimate"], u["calls_covered_by_subscription"]),
                         ("covered by subscription", None, 1))
        self.assertEqual(common.model_use([], {})["cost_status"], "none")


class Ledger(Review):
    def test_a_run_is_written_down_locally_and_sent_as_one_summary(self):
        self.carded()
        runs = [json.loads(x) for x in (self.w.cfg["data"] / common.RUNS_FILE).read_text().splitlines()]
        kept = [c for r in runs for c in r["clips"] if c["stage"] == "keep"]
        self.assertEqual([c["outcome"] for c in kept], ["done", "done"])
        self.assertTrue(all(r["counts"] or r["clips"] or r["model"]["calls"] for r in runs))
        notes = [r for r in self.w.outbox() if r.get("ref") == "live-batch"]
        self.assertLessEqual(len(notes), 1)


if __name__ == "__main__":
    unittest.main()
