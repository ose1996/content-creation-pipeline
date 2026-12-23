"""One posting instruction (production_review.single_post_instruction): a new automatic package is released by one exact
line on the shared account, read through the Notion API alone, completely or not at all. Offline: synthetic Notion,
planner, Drive and models only."""
import hashlib
import io
import json
import sqlite3
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_metricool_auto as tm  # noqa: E402  (module only: its test classes aren't collected here)
import common  # noqa: E402
import logbook  # noqa: E402
import notion_api  # noqa: E402
import release  # noqa: E402
import script  # noqa: E402
import sync  # noqa: E402

tpr, tpc = tm.tpr, tm.tpr.tpc
ONE = "single_post_instruction"
HEAD = "Dot posting"  # derived from the package's final reviewer


def down(method, path):
    raise urllib.error.URLError("synthetic outage")


def when(match, fail=down):
    return lambda method, path: fail(method, path) if match(method, path) else None


def card_read(method, path):
    return method == "GET" and path.startswith(("pages/", "blocks/"))


class Base(tm.Auto):
    OPT_IN = True

    def setUp(self):
        super().setUp()
        if self.OPT_IN:
            self.w.cfg["production_review"][ONE] = True

    def url(self) -> str:
        return self.w.notion.pages[self.pid]["url"]

    def posting(self) -> list:
        """The card's headings of the posting section's name."""
        return [b for b in self.w.notion.blocks[self.pid]
                if b["type"].startswith("heading") and self.w.notion.text(b) == HEAD]

    def say(self, text, user=tpc.DOT, minutes=1) -> dict:
        """A line typed under the posting heading production made, this many minutes after what's there."""
        self.assertEqual([b["type"] for b in self.posting()], ["heading_1"])  # there before the fake could make one
        self.w.notion.tick(minutes)
        had = {b["id"] for b in self.w.notion.blocks[self.pid]}
        self.w.notion.write_under(self.pid, HEAD, [text], user)
        return next(b for b in self.w.notion.blocks[self.pid] if b["id"] not in had and self.w.notion.text(b) == text)

    def cmd(self) -> str:
        return release.post_line(self.w.cfg, self.pk)

    def order(self, say=True) -> dict:
        self.pk = self.packaged()
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        if say:
            self.block = self.say(self.cmd())
        return self.pk

    def why(self) -> str | None:
        return release.package_signoff(self.w.cfg, self.url(), self.pk, self.row()[1]["package_view"], {})

    def remove(self, block):
        self.w.notion.blocks[self.pid].remove(block)

    def nothing_sent(self):
        self.assertEqual((self.copies(), self.links(), self.writer.calls, self.cli.posts, self.w.model.calls),
                         ([], [], [], [], []))

    def claim(self) -> list:
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        try:
            return [r[0] for r in con.execute("select state from auto_release")]
        except sqlite3.OperationalError:
            return []
        finally:
            con.close()

    def said(self) -> str:
        return json.dumps(self.w.outbox())


class Instruction(Base):
    def test_one_instruction_schedules_once(self):
        pk = self.order()
        self.assertEqual(pk["post"], common.ONE_INSTRUCTION)
        lines = self.w.notion.lines(self.pid)
        self.assertIn(release.ONE_WORDING, lines)
        self.assertNotIn(release.package_line(self.w.cfg, pk), lines)
        self.assertNotIn(release.release_line(self.w.cfg, pk), lines)
        self.assertEqual(self.cmd(), f"Dot post {pk['digest']}")
        self.assertEqual(notion_api.section_lines(self.w.cfg, self.pid, HEAD), [self.cmd()])  # only what was typed
        self.assertIsNone(notion_api.section_lines(self.w.cfg, self.pid, "Founder sign-off"))
        self.turn(self.sync)
        self.assertEqual((self.row()[0], len(self.copies()), len(self.cli.posts)), ("scheduled", 1, 2))
        self.assertEqual(self.w.model.calls, [])
        self.nothing_more()

    def test_only_the_exact_fresh_line_of_the_shared_account_counts(self):
        self.order(say=False)
        cmd, d = self.cmd(), self.pk["digest"]
        self.assertIn("no posting instruction", self.why())  # Schedule and a preview are not an instruction
        bad = [f"Dot post {d[:12]}", "prepare the package", f"Ose said: {cmd}", f"\"{cmd}\"", f"do not {cmd}",
               f"Dot post {'0' * 64}"]
        for text in bad:
            with self.subTest(text=text):
                b = self.say(text)
                self.assertIsNotNone(self.why())
                self.remove(b)
        b = self.say(cmd, user=tpc.OSE)
        self.assertIn("another or an unknown author", self.why())
        self.remove(b)
        b = self.say(cmd, user=tpc.BOT)  # engine-authored
        self.assertIn("another or an unknown author", self.why())
        self.remove(b)
        b = self.say(cmd)
        self.assertIsNone(self.why())
        b["last_edited_by"] = self.w.notion.who(tpc.OSE)
        self.assertIn("last edited", self.why())
        self.remove(b)
        head = next(x for x in self.w.notion.blocks[self.pid] if self.w.notion.text(x).startswith("Release package"))
        b = self.say(cmd)
        b["created_time"] = "2020-01-01T00:00:00.000Z"
        self.assertIn("before this package", self.why())
        for stamp in (head["created_time"], head["created_time"].replace(":00.000Z", ":59.000Z")):
            b["created_time"] = stamp
            self.assertIn("same minute", self.why())
        self.remove(b)
        b = self.say(cmd)
        with mock.patch.object(notion_api, "bot_id", return_value=tpr.DOT_ID):
            self.assertIn("integration account", self.why())
        with mock.patch.object(notion_api, "bot_id", return_value=None), self.assertRaises(notion_api.NotionError):
            self.why()
        again = self.say(cmd)
        self.assertIn("2 blocks", self.why())
        self.remove(again)
        extra = self.say(f"hold off on package {d[:12]}")
        self.assertIn("2 blocks", self.why())
        self.remove(extra)
        for mark in ("strikethrough", "code"):
            b["paragraph"]["rich_text"][0]["annotations"] = {mark: True}
            self.assertIn("isn't exactly", self.why())
        del b["paragraph"]["rich_text"][0]["annotations"]
        b["has_children"] = True
        self.assertIn("isn't exactly", self.why())
        b["has_children"] = False
        body = b.pop("paragraph")
        for kind in ("to_do", "bulleted_list_item", "numbered_list_item", "quote"):
            b.pop(b["type"], None)
            b["type"], b[kind] = kind, body
            self.assertIn("isn't exactly", self.why(), kind)
        self.remove(b)
        for t in ("toggle", "synced_block"):
            self.w.notion.tick(1)
            made = self.w.notion.append(self.pid, [{"type": t, t: {"rich_text": [], "children": [
                {"type": "paragraph", "paragraph": {"rich_text": notion_api.rt(cmd)}}]}}], tpc.DOT)
            self.assertIn("isn't exactly", self.why())
            self.remove(made[0])
        self.w.notion.comment(self.pid, cmd)
        self.assertIn("no posting instruction", self.why())
        self.nothing_sent()

    def test_a_refusal_is_shown_once_with_its_fix_and_a_correction_works(self):
        self.order(say=False)
        bad = self.say(f"Dot post {self.pk['digest'][:12]}")
        self.turn(self.sync)
        self.turn(self.sync)
        self.nothing_sent()
        rows = [r for r in self.log("Held") if "release checks failed" in r["entry"]]
        self.assertEqual(len(rows), 1)
        self.assertIn("isn't exactly this package's instruction", rows[0]["details"])
        self.assertIn(HEAD, rows[0]["details"])
        self.assertNotIn("Founder sign-off", rows[0]["details"])
        self.assertIn(self.cmd(), rows[0]["details"])
        self.remove(bad)
        self.say(self.cmd())
        self.turn(self.sync)
        self.assertEqual(len(self.cli.posts), 2)

    def test_hold_bank_and_a_deleted_instruction_send_nothing(self):
        for decision in ("Hold", "Bank", None):
            with self.subTest(decision=decision):
                self.order()
                if decision:
                    self.w.notion.set(self.pid, "Publish decision", decision)
                else:
                    self.remove(self.block)
                self.turn(self.sync)
                self.nothing_sent()
                self.setUp_again()

    def test_a_changed_package_needs_its_own_instruction(self):
        self.order()
        self.w.notion.edit_line(self.pid, "The first set is the whole trick.", "Changed after the instruction.",
                                last=False)  # the approved copy, not the package's quote of it
        self.turn(self.sync)
        self.nothing_sent()
        self.turn(self.publish)
        new = self.row()[1]["package"]
        self.assertNotEqual(new["digest"], self.pk["digest"])
        self.pk = new
        self.assertIn("isn't exactly", self.why())  # the earlier package's instruction still stands there
        self.turn(self.sync)
        self.nothing_sent()
        self.assertEqual(len(self.posting()), 1)  # no second heading for the new package
        self.remove(self.block)
        self.say(self.cmd())
        self.turn(self.sync)
        self.assertEqual((self.row()[0], len(self.cli.posts)), ("scheduled", 2))
        self.nothing_more()

    def test_the_empty_heading_is_made_once_and_is_not_recreated_by_a_reading(self):
        self.order(say=False)
        top = self.w.notion.blocks[self.pid]
        head = self.posting()
        self.assertEqual(([b["type"] for b in head], top.index(head[0])), (["heading_1"], len(top) - 1))
        self.assertEqual(self.w.notion.blocks[head[0]["id"]], [])
        self.assertEqual(self.w.notion.lines(self.pid).count(HEAD), 1)
        self.remove(head[0])
        self.assertIn("Add one ordinary Heading 1", self.why())
        self.turn(self.sync)
        self.nothing_sent()
        self.assertEqual(self.posting(), [])

    def test_a_heading_already_there_is_used(self):
        self.fill()
        self.w.notion.append(self.pid, [{"type": "heading_1", "heading_1": {"rich_text": notion_api.rt(HEAD)}}], tpc.DOT)
        self.turn(self.publish)
        self.pk = self.row()[1]["package"]
        self.assertEqual(len(self.posting()), 1)
        self.w.notion.set(self.pid, "Publish decision", "Schedule")
        self.say(self.cmd())
        self.turn(self.sync)
        self.assertEqual((self.row()[0], len(self.cli.posts)), ("scheduled", 2))
        self.nothing_more()

    def test_a_hold_or_other_line_beside_the_instruction_conflicts(self):
        self.order()
        for text in ("hold", "cancel this post", "Dot post it tomorrow instead"):
            with self.subTest(text):
                b = self.say(text)
                self.assertIn("2 blocks", self.why())
                self.remove(b)
        sub = self.w.notion.append(self.pid, [{"type": "heading_2", "heading_2": {"rich_text": notion_api.rt("Hold")}}],
                                   tpc.DOT)[0]
        self.assertIn("2 blocks", self.why())  # a person's lower heading doesn't end the section
        self.turn(self.sync)
        self.nothing_sent()
        self.remove(sub)
        self.say("")  # a blank line is nothing
        self.w.notion.append(self.pid, [{"type": "heading_3", "heading_3": {"rich_text": notion_api.rt("Production note")}},
                                        {"type": "paragraph", "paragraph": {"rich_text": notion_api.rt("x")}}], tpc.BOT)
        self.assertIsNone(self.why())  # production's own later section is outside it
        self.turn(self.sync)
        self.assertEqual(len(self.cli.posts), 2)

    def test_delete_or_hold_between_claim_and_send_stops_it(self):
        for name, act in (("delete", lambda: self.remove(self.block)),
                          ("hold", lambda: self.w.notion.set(self.pid, "Publish decision", "Hold"))):
            with self.subTest(name):
                self.order()
                self.during_copy = act
                self.turn(self.sync)
                self.assertEqual((self.writer.calls, self.cli.posts, self.claim()), ([], [], ["stopped"]))
                self.setUp_again()

    def test_delete_after_the_first_send_stops_the_rest_and_never_replays(self):
        self.order()
        self.during_send = lambda: self.remove(self.block)
        self.turn(self.sync)
        self.say(self.cmd())
        self.turn(self.sync)
        self.assertEqual((len(self.writer.calls), len(self.cli.posts), self.claim()), (1, 1, ["stopped"]))


class Profile(Base):
    def test_a_malformed_option_fails_closed(self):
        self.order()
        for value in ("yes", 1, 0, {}):
            with self.subTest(value=value):
                self.w.cfg["production_review"][ONE] = value
                self.assertTrue(common.api_only(self.w.cfg))
                self.assertTrue(common.single_problems(self.w.cfg))
                self.turn(self.sync)
                self.nothing_sent()

    def test_turning_it_off_shuts_an_unclaimed_package_without_issuing_another(self):
        self.order()
        self.w.cfg["production_review"][ONE] = False
        self.turn(self.publish)
        self.turn(self.sync)
        self.nothing_sent()
        self.assertEqual((self.row()[1]["package"]["digest"], len(self.heads())), (self.pk["digest"], 1))
        self.assertIn("no longer on and valid", self.said())

    def test_a_package_from_before_keeps_its_two_lines(self):
        self.w.cfg["production_review"][ONE] = False
        self.go()
        self.w.cfg["production_review"][ONE] = True
        self.turn(self.publish)
        self.assertEqual((self.row()[1]["package"], len(self.heads())), (self.pk, 1))
        self.assertNotIn("post", self.pk)
        self.assertEqual(self.posting(), [])
        self.turn(self.sync)
        self.assertEqual((self.row()[0], len(self.cli.posts)), ("scheduled", 2))


class Reads(Base):
    def assert_blocked_read(self):
        with mock.patch.object(sync, "run_claude") as model:
            self.turn(self.sync)
        model.assert_not_called()
        self.nothing_sent()
        self.assertEqual(self.cli.calls, [])

    def test_no_model_and_nothing_sent_when_the_views_cannot_be_read(self):
        self.order()

        def limited(method, path):
            raise urllib.error.HTTPError(path, 429, "x", {"Retry-After": "0"}, io.BytesIO(b"{}"))
        for name, hook in (("outage", when(lambda m, p: p.endswith("/query"))),
                           ("rate limit", when(lambda m, p: p.endswith("/query"), limited)),
                           ("later page", when(lambda m, p: "start_cursor=" in p))):
            with self.subTest(name):
                self.w.notion.cap = 2 if name == "later page" else 100
                self.w.notion.before = hook
                self.assert_blocked_read()
        self.w.notion.before, self.w.notion.cap = None, 100
        self.turn(self.sync)
        self.assertEqual(len(self.cli.posts), 2)

    def test_a_renamed_property_is_a_failed_read(self):
        self.order()
        for name in ("Publish time", "Publish decision", "Pre-edit review"):
            with self.subTest(name):
                props = self.w.notion.pages[self.pid]["properties"]
                kept = props.pop(name)
                with self.assertRaises(notion_api.NotionError):
                    notion_api.card(self.w.cfg, self.url())
                self.assert_blocked_read()
                props[name] = kept

    def test_an_unknown_list_shape_is_never_an_empty_list(self):
        for shape in ({}, {"results": []}, {"results": [], "has_more": True}, {"results": None, "has_more": False}):
            with self.assertRaises(notion_api.NotionError):
                notion_api.complete(self.w.cfg, shape)
            self.assertIs(notion_api.complete({}, shape), shape)

    def test_a_failed_card_read_blocks_reports_once_and_later_releases(self):
        self.order()
        self.w.notion.before = when(card_read)
        for _ in range(3):
            self.turn(self.sync)
        self.nothing_sent()
        self.assertEqual(self.claim(), [])
        self.assertEqual(len([r for r in self.log("Held") if "release checks failed" in r["entry"]]), 1)
        self.w.notion.before = None
        self.turn(self.sync)
        self.assertEqual((len(self.cli.posts), self.claim()), (2, ["done"]))

    def test_a_read_failure_after_the_claim_keeps_it_and_retries_once(self):
        self.order()
        self.cli.on_call = lambda: setattr(self.w.notion, "before", when(card_read))
        self.turn(self.sync)
        self.nothing_sent()
        self.assertEqual(self.claim(), ["waiting"])
        self.w.notion.before = self.cli.on_call = None
        self.turn(self.sync)
        self.assertEqual((len(self.copies()), len(self.cli.posts), self.claim()), (1, 2, ["done"]))
        self.nothing_more()

    def test_a_read_failure_after_the_copy_or_a_send_is_never_resent(self):
        for point, entries in (("during_copy", 0), ("during_send", 1)):
            with self.subTest(point):
                self.order()
                setattr(self, point, lambda: setattr(self.w.notion, "before", when(card_read)))
                self.turn(self.sync)
                self.w.notion.before = None
                self.turn(self.sync)
                self.assertEqual((len(self.copies()), len(self.writer.calls), len(self.cli.posts), self.claim()),
                                 (1, entries, entries, ["stopped"]))
                self.setUp_again()

    def test_an_outage_past_the_slot_never_posts_late(self):
        self.order()
        self.w.notion.before = when(card_read)
        self.turn(self.sync)
        self.w.cfg["release"]["min_lead_min"] = 10 ** 8  # the slot has passed
        self.turn(self.sync)
        self.w.notion.before = None
        self.turn(self.sync)
        self.nothing_sent()
        self.assertIn("Need a new Publish time", self.said())


class Wording(Base):
    def test_the_script_says_the_edit_approval_only_renders(self):
        con = sqlite3.connect(self.w.cfg["data"] / "studio.db")
        plan = json.loads(con.execute("select plan from scripts where source_id = ?", (self.key,)).fetchone()[0])
        con.close()
        man = json.loads((self.w.cfg["data"] / "sources" / self.key.partition("#")[0] / "manifest.json").read_text())
        self.assertTrue(common.one_pass(self.w.cfg, plan))
        md = script.to_markdown(self.w.cfg, plan, man)
        self.assertIn("clears rendering only: Dot then posts the finished package with one instruction", md)
        self.assertIn("\"Dot posting\" section. No approval from Ose is needed.", md)
        self.assertNotIn("release needs", md)
        self.assertNotIn("Founder sign-off", md)
        self.w.cfg["production_review"][ONE] = False
        self.assertIn("release needs Ose's sign-off on the finished render under the card's Founder sign-off heading",
                      script.to_markdown(self.w.cfg, plan, man))

    def test_a_missed_slot_asks_the_reviewer_for_a_time_and_nobody_for_approval(self):
        self.order()
        self.w.cfg["release"]["min_lead_min"] = 10 ** 8  # the slot has passed
        self.turn(self.sync)
        self.nothing_sent()
        asked = [r for r in self.log("Question") if r["entry"].startswith("Need a new Publish time")]
        self.assertEqual(len(asked), 1)
        self.assertIn("Dot sets a new Publish time on the card", asked[0]["details"])
        self.assertIn("its own instruction", asked[0]["details"])
        self.assertNotIn("approved it", asked[0]["details"])


class ByteGate(Base):
    def test_the_heading_is_read_before_the_last_byte_check_and_only_the_write_follows(self):
        self.w.cfg["require_exact_export"] = True
        self.fill()
        base, _, cut = self.key.partition("#")
        saved = self.w.cfg["data"] / "drafts" / base / logbook.check_name(self.w.cfg, f"-{cut}" if cut else "", 1)
        saved.parent.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(Path(self.local_file()).read_bytes()).hexdigest()
        saved.write_text(json.dumps({"problems": [], "sha256": sha}))
        seen, real = [], logbook.same_file_bytes

        def checked(*a):
            got = real(*a)
            seen.append("bytes")
            return got
        self.w.notion.before = lambda method, path: seen.append(f"{method} {path.split('/')[0]}")
        with mock.patch.object(logbook, "same_file_bytes", checked):
            self.turn(self.publish)
        self.assertEqual(seen.count("bytes"), 1)
        at = seen.index("bytes")
        self.assertIn("GET blocks", seen[:at])
        self.assertEqual([x for x in seen[:at] if x.startswith(("PATCH blocks", "POST pages"))], [])
        self.assertEqual(seen[at + 1], "PATCH blocks")  # nothing read between the check and the package's write
        self.assertIn("Dot posting", self.w.notion.lines(self.pid))


class NotOptedIn(Base):
    OPT_IN = False

    def test_two_lines_and_the_model_fallback_are_unchanged(self):
        self.go()
        self.assertNotIn("post", self.pk)
        self.assertFalse(common.api_only(self.w.cfg))
        self.w.notion.before = when(lambda m, p: p.endswith("/query"))
        with mock.patch.object(sync, "run_claude", return_value='{"log": [], "decisions": []}') as model:
            self.turn(self.sync)
        model.assert_called()
        self.w.notion.before = None
        self.turn(self.sync)
        self.assertEqual(len(self.cli.posts), 2)


if __name__ == "__main__":
    unittest.main()
