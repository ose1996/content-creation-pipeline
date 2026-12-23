"""Intake reuses what it saved: inventory Analysis from cached transcripts and tags, Drive-file-ID matching first,
a footage check before plans, one grouped question per batch, narrow revision calls, and a second run of the same
batch that adds no rows and makes no transcription or model calls. Fixture data only: nothing live is read or
written (Notion, Drive, Whisper and Claude are stubbed and counted)."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "engine"))
import inventory as inv  # noqa: E402
import notion_api  # noqa: E402
import publish  # noqa: E402
import script  # noqa: E402
import voiceover as vo  # noqa: E402
import common  # noqa: E402
import cuts  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from profiles import OSEFIT, osefit  # noqa: E402,F401


def setUpModule():
    vo.configure(OSEFIT)  # these tests are about a fitness creator's voiceover rules (tests/profiles.py)



CFG = osefit()
READ = ("I keep back day short. I start with rack pulls, then T-bar rows. That's how I make the time count. "
        "Good luck on your journey.")
ROW = {"file": "IMG_0222.MOV", "captured": "2026-12-06T17:25:06-05:00", "exercise": "chest-supported T-bar row",
       "shirtless": False, "segments": [{"in": 24.25, "out": 41.25, "kind": "T-bar row set 1, first pull to setting it down"}],
       "excluded": [{"in": 0, "out": 19, "why": "walking in, loading, setting up"}]}
RACK = {"file": "IMG_0245.MOV", "exercise": "rack pull (barbell)", "shirtless": False,
        "segments": [{"in": 46.0, "out": 69.75, "kind": "rack pull set, first pull through the last rep"}]}
CURL = {"file": "IMG_0249.MOV", "exercise": "standing EZ-bar curl", "shirtless": False,
        "segments": [{"in": 14.25, "out": 37.75, "kind": "full set, reps only"}]}
FRONT = {"file": "IMG_0252.MOV", "shirtless": True, "view": "front",
         "segments": [{"in": 15.5, "out": 32.25, "kind": "relaxed front pose"}]}
BACKP = {"file": "IMG_0252.MOV#back", "shirtless": True, "view": "back",
         "segments": [{"in": 34.75, "out": 52.5, "kind": "relaxed back pose"}]}
LIB = [ROW, RACK, CURL, FRONT, BACKP]


def words_of(text: str) -> list[dict]:
    return [{"w": w, "start": round(k * 0.4, 2), "end": round(k * 0.4 + 0.35, 2)} for k, w in enumerate(text.split())]


def take(text: str = READ, name: str = "New Recording 1.m4a", drive_id: str | None = None, **kw) -> dict:
    d = Path(tempfile.mkdtemp())
    (d / "transcript.json").write_text(json.dumps({"words": words_of(text)}))
    return dict({"original": name, "transcript": str(d / "transcript.json"), "local": str(d / name), "kind": "voice memo",
                 "drive_id": drive_id, "status": "prepared"}, **kw)


def card(url, title, lifts, **kw):
    return dict({"url": url, "title": title, "hook": None, "lifts": lifts, "recordings": [], "drive_ids": [],
                 "template": "gym-decision-v1", "notes_hash": "n1", "version": None}, **kw)


class Calls:
    """Counts every transcription and model call (both refuse to run: a test must never reach them)."""
    def __init__(self, test):
        self.whisper, self.claude = [], []
        for target, sink in (("voiceover.whisper", self.whisper), ("publish.run_claude", self.claude),
                              ("script.run_claude", self.claude)):
            p = mock.patch(target, side_effect=lambda *a, _s=sink, **k: _s.append(a) or "{}")
            p.start()
            test.addCleanup(p.stop)


# ---------- 1. Analysis ----------

class AnalysisTest(unittest.TestCase):
    def test_speech(self):
        a = inv.speech_analysis(words_of(READ), "Two Back Lifts, Two Jobs")
        self.assertIn('Hook: "I keep back day short."', a)
        self.assertIn("Topic: Two Back Lifts, Two Jobs", a)
        self.assertIn("Complete thoughts (4):", a)
        self.assertIn('on "…Good luck on your journey."', a)
        self.assertNotIn("mid-thought", a)

    def test_speech_that_stops_mid_thought_says_so_and_unknown_topic_stays_blank(self):
        a = inv.speech_analysis(words_of("I start with rack pulls. Then I go to"))
        self.assertIn("(stops mid-thought)", a)
        self.assertIn("Topic: \n", a)

    def test_lifting(self):
        a = inv.lifting_analysis([ROW])
        self.assertIn("Lifting: chest-supported T-bar row.", a)
        self.assertIn("Usable at normal speed: full set 0:24.2–0:41.2.", a)
        self.assertIn("Not usable: 0:00.0–0:19.0 walking in", a)

    def test_physique(self):
        a = inv.physique_analysis([FRONT, BACKP], "2026-12-10T21:00:00Z")
        self.assertEqual(a, "Physique. Moving poses: front 0:15.5–0:32.2; back 0:34.8–0:52.5.\nUploaded 2026-12-10.")

    def test_rows_get_it_from_the_cache_only(self):
        t = take(drive_id="DRIVE1", status="posted", match={"status": "matched", "card_title": "Two Back Lifts"})
        f = {"id": "DRIVE1", "name": t["original"], "size": 5, "lane": "Voiceover"}
        self.assertIn("Topic: Two Back Lifts", inv.analysis(f, {"vo_1": t}, None, LIB))
        self.assertEqual(inv.analysis(dict(f, id="OTHER", name="unknown.m4a"), {"vo_1": t}, None, LIB), "")
        ref = {"id": "R", "name": "IMG_0252.MOV", "lane": "Reference footage", "uploaded": "2026-12-10T21:00:00Z"}
        self.assertTrue(inv.analysis(ref, {}, None, LIB).startswith("Physique."))
        self.assertTrue(inv.analysis(dict(ref, name="IMG_0222.MOV"), {}, None, LIB).startswith("Lifting:"))


# ---------- 5. the same batch twice ----------

class FakeNotion:
    """The inventory database in memory: rows by Drive file ID, every create and write counted."""
    def __init__(self):
        self.rows, self.creates, self.writes = [], 0, 0

    def query(self, cfg, db, body=None):
        return self.rows

    def create_page(self, cfg, db, props, paragraphs=None):
        self.creates += 1
        self.rows.append({"id": f"row{len(self.rows)}", "created_time": str(len(self.rows)),
                          "properties": self.as_read(props)})
        return {"url": "u"}

    def write(self, cfg, path, body, method="PATCH"):
        self.writes += 1
        r = next(r for r in self.rows if r["id"] == path.split("/")[1])
        r["properties"].update(self.as_read(body["properties"]))
        return {}

    @staticmethod
    def as_read(props):
        out = {}
        for k, v in props.items():
            if "title" in v:
                out[k] = {"type": "title", "title": [{"plain_text": x["text"]["content"]} for x in v["title"]]}
            elif "rich_text" in v:
                out[k] = {"type": "rich_text", "rich_text": [{"plain_text": x["text"]["content"]} for x in v["rich_text"]]}
            elif "select" in v:
                out[k] = {"type": "select", "select": v["select"]}
            elif "relation" in v:
                out[k] = {"type": "relation", "relation": v["relation"]}
            elif "url" in v:
                out[k] = {"type": "url", "url": v["url"]}
            elif "date" in v:
                out[k] = {"type": "date", "date": v["date"]}
        return out


class SameBatchTwice(unittest.TestCase):
    def setUp(self):
        self.calls = Calls(self)
        self.d = Path(tempfile.mkdtemp())
        self.cfg = {"data": self.d, "notion": {"inventory_db": "db", "calendar_db": "cal", "log": "log"},
                    "env": {}, "signoff": "Good luck on your journey"}
        (self.d / "broll-library.json").write_text(json.dumps({"clips": LIB}))
        self.notion = FakeNotion()
        for target, new in (("notion_api.query", self.notion.query), ("notion_api.create_page", self.notion.create_page),
                            ("notion_api.write", self.notion.write), ("notion_api.card", lambda cfg, url: {}),
                            ("broll.library_path", lambda cfg: self.d / "broll-library.json")):
            p = mock.patch(target, new)
            p.start()
            self.addCleanup(p.stop)

    def outbox(self) -> list[dict]:
        p = self.d / "outbox.jsonl"
        return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []

    def test_inventory_second_run_adds_and_changes_nothing(self):
        t = take(drive_id="D1", status="posted", version=1, match={"status": "matched", "card_title": "Back",
                                                                 "card": "https://app.notion.com/p/4339a9fc328e81c99bbec5bd04fdc022"})
        (self.d / "voiceover.json").write_text(json.dumps({"takes": {"vo_1": t}}))
        files = [{"id": "D1", "name": t["original"], "size": 0, "folder": "Voiceover / Processed", "lane": "Voiceover",
                  "top": False, "uploaded": "2026-12-11T17:00:00Z"},
                 {"id": "D2", "name": "IMG_0222.MOV", "size": 0, "folder": "OseFit B-roll", "lane": "Reference footage",
                  "top": False, "uploaded": "2026-12-06T22:00:00Z"},
                 {"id": "D3", "name": "IMG_0252.MOV", "size": 0, "folder": "OseFit B-roll", "lane": "Reference footage",
                  "top": False, "uploaded": "2026-12-10T21:00:00Z"}]
        with mock.patch("inventory.drive_files", lambda cfg: files):
            first = inv.sync(self.cfg)
            second = inv.sync(self.cfg)
        self.assertEqual(first["created"], 3)
        self.assertEqual(second, {"created": 0, "updated": 0, "unchanged": 3, "duplicates": 0})
        self.assertEqual((self.notion.creates, self.notion.writes), (3, 0))
        self.assertEqual(len(self.notion.rows), 3, "no duplicate rows")
        self.assertTrue(all(r["properties"]["Analysis"]["rich_text"] for r in self.notion.rows))
        self.assertEqual((self.calls.whisper, self.calls.claude), ([], []))

    def test_voiceover_batch_twice_makes_no_new_calls_or_rows(self):
        st = {"takes": {"a": take(drive_id="DA", name="a.m4a"),
                        "b": take("I start with squats today. Good luck on your journey.", name="b.m4a", drive_id="DB"),
                        "c": take("Something unrelated about coffee. Good luck on your journey.", name="c.m4a")}}
        cards = [card("u-back", "Two Back Lifts", ["rack pull", "row"], hook="I keep back day short."),
                 card("u-squat", "Squat Day", ["squat"], hook="I start with squats today.")]
        built = []

        def build(cfg, t, c, lib, **k):
            built.append(t["original"])
            return {"blockers": [], "hash": "h"}

        def post(cfg, t, plan, version):
            t.update(status="posted", version=version, plan=plan)

        with mock.patch("voiceover.prepare", lambda *a: None), mock.patch("voiceover.build_plan", build), \
                mock.patch("voiceover.post", post), mock.patch("voiceover.measurements", lambda cfg: {}), \
                mock.patch("voiceover.to_markdown", lambda *a: ""):
            for _ in range(2):
                vo.match_all(self.cfg, st, cards)
                vo.plan_takes(self.cfg, st, cards, True)
                if _ == 0:
                    rows_after_first, built_first = len(self.outbox()), list(built)
        self.assertEqual(st["takes"]["a"]["status"], "posted")
        self.assertEqual(st["takes"]["b"]["status"], "blocked")  # no saved squat footage
        self.assertEqual(st["takes"]["c"]["status"], "unmatched")
        self.assertEqual(built_first, ["a.m4a"])
        self.assertEqual(built, ["a.m4a"], "the second run plans nothing again")
        self.assertEqual(len(self.outbox()), rows_after_first, "the second run logs nothing new")
        self.assertEqual((self.calls.whisper, self.calls.claude), ([], []))

    def test_a_transcript_on_disk_is_never_transcribed_again(self):
        t = take()
        Path(t["local"]).write_bytes(b"x")
        (Path(t["local"]).parent / "narration.m4a").write_bytes(b"x")
        with mock.patch("autoedit.stream_seconds", lambda *a: 10.0), mock.patch("voiceover.source_id", lambda p: "s"):
            vo.prepare(self.cfg, "a", t)
            vo.prepare(self.cfg, "a", t)
        self.assertEqual(self.calls.whisper, [])

# ---------- 2. footage before plans ----------

class FootageCheck(unittest.TestCase):
    def test_gaps_from_saved_ranges(self):
        self.assertEqual(vo.footage_gaps(["rack pull", "row", "squat"], LIB), ["squat"])
        self.assertEqual(vo.footage_gaps(["rack pull"], [dict(RACK, segments=[])]), ["rack pull"])
        self.assertEqual(vo.footage_gaps(["rack pull"], [dict(RACK, shirtless=True)]), ["rack pull"])

    def test_gaps_are_one_question_and_the_rest_keep_moving(self):
        d = Path(tempfile.mkdtemp())
        cfg = {"data": d, "notion": {"log": "log"}}
        st = {"takes": {k: take(name=f"{k}.m4a", status="matched", match={"status": "matched", "card": u})
                        for k, u in (("a", "u1"), ("b", "u2"), ("c", "u3"))}}
        cards = [card("u1", "Squats", ["squat"]), card("u2", "Lunges", ["lunge"]), card("u3", "Back", ["row"])]
        built = []
        with mock.patch("voiceover.library", lambda cfg: LIB), mock.patch("voiceover.measurements", lambda cfg: {}), \
                mock.patch("voiceover.build_plan", lambda cfg, t, c, lib, **k: built.append(c["title"]) or {"blockers": []}), \
                mock.patch("voiceover.post", lambda cfg, t, plan, v: t.update(status="posted", version=v)), \
                mock.patch("voiceover.to_markdown", lambda *a: ""), \
                mock.patch("broll.library_path", lambda cfg: d / "none.json"):
            vo.plan_takes(cfg, st, cards, True)
        self.assertEqual(built, ["Back"])
        self.assertEqual([st["takes"][k]["status"] for k in "abc"], ["blocked", "blocked", "posted"])
        rows = [json.loads(x) for x in (d / "outbox.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertIn("Squats (a.m4a): squat", rows[0]["details"])
        self.assertIn("Lunges (b.m4a): lunge", rows[0]["details"])


# ---------- 3. the hook decides, never the file or its Drive file ID ----------

class HookOnly(unittest.TestCase):
    def test_a_drive_id_or_file_name_on_a_card_never_decides(self):
        named = card("u-name", "Rack Pull Notes", ["rack pull"], recordings=["a.m4a"])
        by_id = card("u-id", "Two Back Lifts", ["row"], drive_ids=["DA"])
        m = vo.match_take(CFG, take(name="a.m4a", drive_id="DA"), [named, by_id])
        self.assertEqual(m["status"], "unmatched")
        m = vo.match_take(CFG, take(name="a.m4a", drive_id="DA"), [named, dict(by_id, hook="I keep back day short.")])
        self.assertEqual((m["status"], m["card"], m["by"]), ("matched", "u-id", "hook"))

    def test_card_ids_are_read_but_never_from_the_sign_off(self):
        secs = [{"heading": "Voiceover recording", "paras": [
                    {"text": "Recording: Drive file ID 1HczkyrXHQCoTffRDXWq16bcR19pazyge", "bold": False}]},
                {"heading": "Founder sign-off", "paras": [
                    {"text": "Ose approved render v2 · x.mp4 · Drive file ID 1atLq0Fp4yTITNuvs-udkPFXYD1Q946Mb",
                     "bold": False}]},
                {"heading": "Shots", "paras": [{"text": "gym-decision-v1. Rack pulls, then rows.", "bold": False}]}]
        with mock.patch("notion_api.sections", lambda cfg, page: secs):
            c = vo.card_script({}, "p")
        self.assertEqual(c["drive_ids"], ["1HczkyrXHQCoTffRDXWq16bcR19pazyge"])
        self.assertIsNone(c["hook"], "a recording note is not the script")

    def test_unsure_recordings_in_one_batch_are_one_question(self):
        d = Path(tempfile.mkdtemp())
        cfg = dict(CFG, data=d, notion={"log": "log"})
        st = {"takes": {k: take("Something unrelated about coffee. Good luck on your journey.", name=f"{k}.m4a")
                        for k in "ab"}}
        st["takes"]["c"] = take(name="c.m4a")
        with mock.patch("voiceover.prepare", lambda *a: None):
            vo.match_all(cfg, st, [card("u", "Back", ["row"], hook="I keep back day short.")])
        rows = [json.loads(x) for x in (d / "outbox.jsonl").read_text().splitlines()]
        qs = [r for r in rows if r["type"] == "Question"]
        self.assertEqual(len(qs), 1)
        self.assertIn("a.m4a", qs[0]["details"])
        self.assertIn("b.m4a", qs[0]["details"])
        self.assertEqual(st["takes"]["c"]["status"], "matched", "the matched recording keeps moving")

    def test_recordings_with_no_card_make_no_card(self):
        d = Path(tempfile.mkdtemp())
        cfg = dict(CFG, data=d, notion={"log": "log"})
        text = "Today I did rack pulls with a pause. Good luck on your journey."
        st = {"takes": {"a": take(text, name="a.m4a"), "b": take(text, name="b.m4a")}}
        with mock.patch("voiceover.prepare", lambda *a: None), \
                mock.patch("notion_api.create_page", side_effect=AssertionError("no card is ever created")):
            vo.match_all(cfg, st, [card("u", "Rack Pulls", ["rack pull"])])
        self.assertEqual({t["status"] for t in st["takes"].values()}, {"unmatched"})


# ---------- 4. revisions see only what changed ----------

PLAN = {"title": "Back Day", "subtitle": None, "drop": [], "broll": [{"scenes": [2], "clip": "IMG_0222.MOV"}],
        "flags": ["x" * 3000], "checks": ["y" * 3000], "copy": {"tiktok": {"text": "z"}},
        "scenes": [{"n": 1, "spoken": "Alright so today I trained back and did some cardio after.", "src_in": 0, "src_out": 4},
                   {"n": 2, "spoken": "I start with rack pulls because they load the whole back.", "src_in": 4, "src_out": 9},
                   {"n": 3, "spoken": "Then I finish with curls and call it a day honestly.", "src_in": 9, "src_out": 13}]}
LIBRARY = {c["file"]: c for c in LIB}


class NarrowRevisions(unittest.TestCase):
    def test_only_the_note_scene_and_clips_go_to_claude(self):
        sent = []
        with mock.patch("script.run_claude", lambda prompt, **k: sent.append(prompt) or json.dumps(
                {"changed": True, "payoff_lands": {"kind": "none"}})):
            script.revise_call(PLAN, 'Cut "did some cardio after" from scene 1.', "(none)", LIBRARY)
        p = sent[0]
        self.assertIn("did some cardio after", p)
        self.assertNotIn("because they load", p, "an untouched scene is shown by its first and last words only")
        self.assertIn("I start with rack pulls", p)
        self.assertNotIn("x" * 50, p)
        self.assertNotIn("y" * 50, p)
        self.assertIn("IMG_0222.MOV", p, "a clip already in the cut stays visible")
        for other in ("IMG_0245.MOV", "IMG_0249.MOV", "IMG_0252.MOV"):
            self.assertNotIn(other, p, "the whole footage library is never sent for one note")

    def test_a_note_naming_a_lift_gets_that_lifts_clips(self):
        lib = script.relevant_library(LIBRARY, PLAN, "Put the rack pull set over the second line.")
        self.assertEqual(sorted(lib), ["IMG_0222.MOV", "IMG_0245.MOV"])

    def test_the_rest_of_the_plan_stays_intact(self):
        view = script.revision_view(PLAN, "Change the title to Short Back Day")
        self.assertEqual({k for k in view}, {"title", "subtitle", "drop", "broll", "scenes"})
        self.assertEqual(PLAN["flags"], ["x" * 3000])  # the plan itself is never trimmed

    def test_a_new_post_from_scratch_still_sees_everything(self):
        sent = []
        with mock.patch("script.run_claude", lambda prompt, **k: sent.append(prompt) or json.dumps(
                {"changed": True, "payoff_lands": {"kind": "none"}})):
            script.revise_call(PLAN, "NEW POST", "(none)", LIBRARY, whole=True)
        self.assertIn("load the whole back", sent[0])
        self.assertIn("IMG_0249.MOV", sent[0])

    def test_voiceover_notes_send_only_their_caption_lines(self):
        plan = {"captions": [{"w": w} for w in "I start with rack pulls. Then T-bar rows. Good luck on your journey.".split()],
                "timeline": []}
        self.assertEqual(vo.caption_lines_for(plan, 'It says "rack pole", should be rack pull'),
                         "I start with rack pulls.")
        self.assertIn("none of the captions", vo.caption_lines_for(plan, "Use a newer opener clip"))



LIFT_ONLY = {"title": "Curls", "mode": "full_take", "start_at": 0.0, "format": "title_only", "scenes": [], "drop": [],
             "duration_s": 63.0, "source": {"filename": "private-gym.mp4", "duration_s": 63.0},
             "live": {"file": "private live.mp4", "start": 1637.0, "end": 1700.0, "lift": True}}


class FullTakeView(unittest.TestCase):
    def test_a_revision_sees_what_the_renderer_will_play(self):
        v = script.revision_view(LIFT_ONLY, "Keep the gym sound.")
        self.assertEqual({k: v[k] for k in ("mode", "format", "start_at", "planned_duration_s", "source_duration_s")},
                         {"mode": "full_take", "format": "title_only", "start_at": 0.0, "planned_duration_s": 63.0,
                          "source_duration_s": 63.0})
        self.assertEqual(v["live"], {"start": 1637.0, "end": 1700.0, "lift": True})
        self.assertIn("to the end of the recording", v["renders"])
        self.assertNotIn("private", json.dumps(v))
        self.assertNotIn("audio", v, "a setting the plan doesn't state isn't invented")
        self.assertEqual(script.full_take_view(PLAN), {}, "other plans' prompts and cache keys are unchanged")

    def test_a_reading_is_whole_only_with_fields_of_their_own_kind(self):
        ok = {"changed": False, "unsupported": []}
        fix = {"scene": 1, "from": "a", "to": "b"}
        self.assertTrue(script.full_take_answer(dict(ok, drop=[], caption_fixes=[], full_take=True)))
        self.assertEqual(script.needs_scenes(dict(ok, drop=[], caption_fixes=[], full_take=True,
                                                  scene_times=[{"scene": 1, "start_at": None, "end_at": None}])), [])
        for bad in ({"drop": [True]}, {"drop": ["1"]}, {"drop": [1.0]}, {"drop": 1}, {"caption_fixes": ["a"]},
                    {"caption_fixes": [dict(fix, scene=True)]}, {"caption_fixes": [dict(fix, to=None)]},
                    {"caption_fixes": [{"scene": 1, "to": "b"}]}, {"cut_words": [{"scene": "1", "text": "a"}]},
                    {"scene_times": [{"scene": 1, "start_at": "2"}]}, {"full_take": "false"}):
            with self.subTest(bad=bad):
                self.assertFalse(script.full_take_answer(dict(ok, **bad)))
        for asked in ({"drop": [9]}, {"caption_fixes": [fix]}, {"cut_words": [{"scene": 1, "text": "a"}]},
                      {"scene_times": [{"scene": 1, "end_at": 2}]}, {"full_take": False}):
            with self.subTest(asked=asked):
                self.assertTrue(script.full_take_answer(dict(ok, **asked)))
                self.assertEqual(len(script.needs_scenes(dict(ok, **asked))), 1)

    def test_lengths_agree_to_a_frame_from_the_start_trim(self):
        plan = dict(LIFT_ONLY, start_at=5.0, duration_s=58.0)
        self.assertIsNone(script.full_take_mismatch(plan, {"duration_s": 63.0}))
        self.assertIsNone(script.full_take_mismatch(plan, {"duration_s": 63.03}))
        self.assertIn("planned length", script.full_take_mismatch(dict(plan, duration_s=63.0), {"duration_s": 63.0}))
        self.assertIn("source length", script.full_take_mismatch(plan, {"duration_s": 62.5}))
        nan = float("nan")
        for man in ({}, {"duration_s": None}, {"duration_s": "63"}, {"duration_s": 0}, {"duration_s": nan},
                    {"duration_s": True}, {"duration_s": float("inf")}):
            with self.subTest(man=man), self.assertRaisesRegex(RuntimeError, "can't verify.*manifest"):
                script.full_take_mismatch(plan, man)
        for change in ({"duration_s": None}, {"duration_s": nan}, {"duration_s": "58"}, {"source": None},
                       {"source": {}}, {"source": {"duration_s": nan}}, {"source": {"duration_s": False}},
                       {"start_at": nan}, {"start_at": -1.0}, {"start_at": "5"}, {"start_at": 63.0}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "can't verify.*the plan"):
                script.full_take_mismatch(dict(plan, **change), {"duration_s": 63.0})


if __name__ == "__main__":
    unittest.main()


# ---------- render checks: the audio shift, and a held render retried after a check fix ----------

class AudioShiftIsFoundTo10ms(unittest.TestCase):
    """An untouched voice whose export is shifted 70 ms (between the old 50 ms steps) passes; cuts still fail."""

    def setUp(self):
        import array
        import autoedit as ae
        import random
        self.ae = ae
        rnd = random.Random(7)
        sr, out = 16000, array.array("h")
        for k in range(40):  # 20 s of "speech": bursts of different loudness, with quiet gaps
            amp = rnd.choice([0, 0, 2000, 6000, 12000, 20000])
            out.extend(int(amp * rnd.uniform(-1, 1)) for _ in range(sr // 2))
        self.src = out

    def run_with(self, export):
        with mock.patch("autoedit._samples", side_effect=lambda p, a=None, b=None: export if p == "e" else self.src):
            return self.ae.audio_alike("e", "s", 0.0, 20.0)

    def test_untouched_voice_at_70ms_passes(self):
        import array
        shifted = array.array("h", [0] * (16 * 70)) + self.src
        alike, shift = self.run_with(shifted)
        self.assertEqual(shift, 70)
        self.assertGreater(alike, 0.97)

    def test_a_cut_still_fails(self):
        import array
        cut = array.array("h", [0] * (16 * 70)) + self.src[:16000 * 8] + self.src[16000 * 8 + 6400:]  # 0.4 s gone
        self.assertLess(self.run_with(cut)[0], 0.97)

    def test_too_short_is_not_compared(self):
        import array
        with mock.patch("autoedit._samples", return_value=array.array("h", [0] * 8000)):
            self.assertIsNone(self.ae.audio_alike("e", "s", 0.0, 0.5))


class HeldRenderIsRetriedAfterACheckFix(unittest.TestCase):
    def test_once_per_checks_version(self):
        st = {"takes": {
            "old": {"status": "held", "version": 2, "original": "a.mp4", "why": "QA failed: full take audio differs"},
            "new": {"status": "held", "version": 2, "original": "b.mp4", "why": "QA failed: x", "qa_version": vo.QA_VERSION},
            "other": {"status": "held", "version": 1, "original": "c.mp4", "why": "the card doesn't show plan abc"}}}
        self.assertEqual(vo.retry_after_check_fix(st), ["old"])
        self.assertEqual(st["takes"]["old"]["status"], "posted", "rendered again only through check_posted's approvals")
        self.assertEqual([st["takes"][k]["status"] for k in ("new", "other")], ["held", "held"])
        self.assertEqual(vo.retry_after_check_fix(st), [])

    def test_the_watcher_wakes_for_it(self):
        d = Path(tempfile.mkdtemp())
        (d / "voiceover.json").write_text(json.dumps({"takes": {"old": {
            "status": "held", "version": 2, "original": "a.mp4", "why": "QA failed: x"}}}))
        with mock.patch("voiceover.listing", lambda cfg: []):
            self.assertEqual(vo.pending(osefit(data=d)), (0, 1))


class StuckRendersGoToDot(unittest.TestCase):
    def test_a_voiceover_render_that_fails_its_checks_is_reported_to_dot(self):
        d = Path(tempfile.mkdtemp())
        cfg = osefit(data=d, notion={"log": "log"})
        plan = {"card": {"url": "u", "notes_hash": "n"}, "overlay": {"label": ["x"]}, "hash": "h1", "title": "Rack Pulls"}
        st = {"takes": {"t": {"status": "posted", "version": 2, "plan": plan, "original": "a.mp4"}}}
        with mock.patch("notion_api.card", lambda cfg, u: {"script_version": 2, "review": "Approved"}), \
                mock.patch("voiceover.card_script", lambda cfg, u: {"notes_hash": "n"}), \
                mock.patch("voiceover.latest_label", lambda cfg: (["x"], None)), \
                mock.patch("notion_api.sections", lambda cfg, u: [{"heading": "Plan v2 · plan h1"}]), \
                mock.patch("voiceover.render", side_effect=RuntimeError("QA failed: audio differs")):
            vo.check_posted(cfg, st, True, None)
        row = json.loads((d / "outbox.jsonl").read_text().splitlines()[0])
        self.assertEqual((row["type"], row["for"], row["status"], row["prod_status"]), ("Blocked", "Dot", "Open", "Blocked"))
        self.assertTrue(row["entry"].startswith("Render failed its checks: Rack Pulls v2"))
        self.assertIn("tell Ose", row["details"])
        self.assertIn("audio differs", row["blocked_reason"], "the reason goes on the card too")
        self.assertEqual(st["takes"]["t"]["qa_version"], vo.QA_VERSION)

    def test_a_repeating_crash_is_counted_per_post_and_version(self):
        d = Path(tempfile.mkdtemp())
        cfg = {"data": d}
        self.assertEqual([script.render_failed_again(cfg, "s#c1", 3, "boom") for _ in range(4)], [1, 2, 3, 4])
        self.assertEqual(script.render_failed_again(cfg, "s#c1", 4, "boom"), 1, "a new version starts again")
        self.assertEqual(script.RENDER_STUCK_AFTER, 3)


class OpenersUseDifferentStretches(unittest.TestCase):
    """One picker (common.opener_starts) for voiceover and talking-head openers: the least-used stretch (Ose, Dec 12)."""

    def test_the_first_post_starts_at_the_pose(self):
        self.assertEqual(common.opener_starts("F.MOV", [(15.5, 32.25)], 5.0, [])[0], 15.5)

    def test_later_posts_spread_across_the_pose(self):
        used = [("F.MOV", 15.5, 21.0)]
        picks = []
        for _ in range(3):
            x = common.opener_starts("F.MOV", [(15.5, 32.25)], 5.0, used)[0]
            picks.append(x)
            used.append(("F.MOV", x, x + 5.0))
        self.assertEqual(picks[0], 27.0)
        self.assertEqual(len(set(picks)), 3)
        self.assertTrue(all(15.5 <= x and x + 5.0 <= 32.25 for x in picks), "always inside the pose")

    def test_other_clips_dont_count(self):
        self.assertEqual(common.opener_starts("F.MOV", [(15.5, 32.25)], 5.0, [("OTHER.MOV", 15.5, 21.0)])[0], 15.5)

    def test_a_pose_just_long_enough_has_one_start(self):
        self.assertEqual(common.opener_starts("F.MOV", [(15.5, 20.5)], 5.0, [("F.MOV", 15.5, 20.5)]), [15.5])

    def test_only_ranges_long_enough_are_used(self):
        self.assertEqual(common.opener_starts("F.MOV", [(10.0, 13.0), (20.0, 25.0)], 5.0, []), [20.0])


class SharedUsedOpeners(unittest.TestCase):
    """Voiceovers and talking heads see each other's openers; the post being planned is left out."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.cfg = {"data": self.d}
        (self.d / "voiceover.json").write_text(json.dumps({"takes": {
            "vo_a": {"plan": {"timeline": [{"what": "physique front (moving)", "clip": "F.MOV", "in": 15.5, "out": 20}]}},
            "vo_b": {"plan": {}}}}))
        con = sqlite3.connect(self.d / "studio.db")
        con.execute("create table scripts (source_id text, plan text)")
        con.execute("insert into scripts values (?, ?)", ("src_1#c1", json.dumps({"opener": {"clips": [
            {"clip": "F.MOV", "in": 27.0, "out": 32.0}, {"clip": "F.MOV#back", "in": 40.0, "out": 45.0}]}})))
        con.execute("insert into scripts values (?, ?)", ("src_1#c2", json.dumps({"opener": None})))
        con.commit()
        con.close()

    def test_both_kinds_are_collected(self):
        self.assertEqual(sorted(common.used_openers(self.cfg)),
                         [("F.MOV", 15.5, 20.0), ("F.MOV", 27.0, 32.0), ("F.MOV#back", 40.0, 45.0)])

    def test_the_post_being_planned_is_left_out(self):
        self.assertNotIn(("F.MOV", 15.5, 20.0), common.used_openers(self.cfg, but="vo_a"))
        self.assertNotIn(("F.MOV", 27.0, 32.0), common.used_openers(self.cfg, but="src_1#c1"))

    def test_the_voiceover_step_passes_its_takes_in_hand(self):
        takes = {"vo_new": {"plan": {"timeline": [{"what": "physique front", "clip": "F.MOV", "in": 22.0, "out": 27.0}]}}}
        got = common.used_openers(self.cfg, takes, "vo_x")
        self.assertIn(("F.MOV", 22.0, 27.0), got)
        self.assertNotIn(("F.MOV", 15.5, 20.0), got, "the takes in hand replace the saved file")

    def test_a_voiceover_avoids_a_talking_heads_opener(self):
        used = common.used_openers(self.cfg, but="vo_a")  # only the talking head's 27–32 is in use
        self.assertLessEqual(common.opener_starts("F.MOV", [(15.5, 32.25)], 5.0, used)[0] + 5.0, 27.0)


class OnePeopleCheck(unittest.TestCase):
    """common.people_clear: one Claude read per file and range, for both kinds of post."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp()) / "data"
        self.d.mkdir()
        (self.d.parent / "broll-cache").mkdir()
        (self.d.parent / "broll-cache" / "F.MOV").write_bytes(b"x")
        self.cfg = {"data": self.d, "broll": {"locker_room_exclusion": True}}
        self.calls = []

    def test_asked_once_then_cached(self):
        with mock.patch("locker_room._sample", return_value=True) as sample:
            self.assertEqual(common.people_clear(self.cfg, "F.MOV", 15.5, 20.5), (True, ""))
            self.assertEqual(common.people_clear(self.cfg, "F.MOV#front", 15.5, 20.5), (True, ""), "a view is the file")
        sample.assert_called_once()

    def test_unreadable_frames_are_not_a_pass(self):
        bad = mock.Mock(returncode=1, stderr="moov atom not found")
        with mock.patch("subprocess.run", return_value=bad), mock.patch("publish.run_claude", side_effect=AssertionError):
            clear, why = common.people_clear(self.cfg, "F.MOV", 15.5, 20.5)
        self.assertIsNone(clear)
        self.assertIn("moov atom", why)
        self.assertEqual(self.calls, [])

    def test_talking_head_preflight_uses_it(self):
        seen = []

        class Stop(Exception):
            pass
        plan = {"sid": "s", "opener": {"clips": [{"clip": "F.MOV", "in": 15.5, "out": 20.5}]}, "flags": []}
        with mock.patch("common.people_clear", lambda cfg, c, a, b: seen.append((c, a, b)) or (False, "left mirror")), \
                mock.patch("script.visual_timeline", side_effect=Stop):
            with self.assertRaises(Stop):
                script.preflight(self.cfg, plan, {})
        self.assertEqual(seen, [("F.MOV", 15.5, 20.5)])
        self.assertIsNone(plan["opener"], "a person in the opener drops it, as before")
        self.assertTrue(any("left mirror" in f for f in plan["flags"]))

    def test_a_voiceover_skips_a_stretch_with_someone_in_it(self):
        checked = []

        def people(cfg, clip, a, b):
            checked.append(a)
            return (False, "a person at 1.0 s") if a == 27.0 else (True, "")
        why_not = []
        with mock.patch("common.people_clear", people):
            a = common.clear_start(self.cfg, "F.MOV", [(15.5, 32.25)], 5.0, [("F.MOV", 15.5, 21.0)],
                                      why_not)
        self.assertEqual(checked[0], 27.0)
        self.assertEqual(a, checked[1])
        self.assertIn("another person is visible", why_not[0])

    def test_a_voiceover_gives_up_after_the_tries(self):
        why_not = []
        with mock.patch("common.people_clear", lambda cfg, c, a, b: (False, "someone")):
            self.assertIsNone(common.clear_start(self.cfg, "F.MOV", [(15.5, 32.25)], 5.0, [], why_not))
        self.assertEqual(len(why_not), common.OPENER_TRIES)


class TalkingHeadOpeners(unittest.TestCase):
    def test_front_uses_mouth_closed_stretches_only(self):
        d = Path(tempfile.mkdtemp()) / "data"
        d.mkdir()
        (d.parent / "broll-cache").mkdir()
        (d.parent / "broll-cache" / "F.MOV").write_bytes(b"x")
        (d / "opener-checks.json").write_text(json.dumps({"F.MOV@15.5-32.25": [[15.5, 22.0], [25.0, 32.0]]}))
        cfg = {"data": d}
        lib = [{"file": "F.MOV", "segments": [{"in": 15.5, "out": 32.25}]}]

        def pick(used):
            op = {"clips": [{"clip": "F.MOV", "in": 15.5, "out": 20.5}]}
            with mock.patch("cuts.library", lambda cfg: lib):
                got, why = script.clean_front(cfg, {"sid": "s"}, op, used)
            self.assertIsNone(why)
            return got["clips"][0]
        first = pick([])
        self.assertEqual((first["in"], first["out"]), (25.0, 30.0), "nothing used: the longest clean stretch, as before")
        c = pick([("F.MOV", 25.0, 30.0)])
        self.assertTrue(15.5 <= c["in"] and c["out"] <= 22.0 or 25.0 <= c["in"] and c["out"] <= 32.0,
                        "mouth-closed stretches only")
        self.assertGreaterEqual(c["in"], 30.0 - 1e-6) if c["in"] >= 25.0 else self.assertLessEqual(c["out"], 22.0)
        self.assertNotEqual((c["in"], c["out"]), (25.0, 30.0))

    def test_back_pose_varies_too(self):
        front = {"file": "A.MOV", "view": "front", "segments": [{"in": 10.0, "out": 30.0}]}
        back = {"file": "A.MOV#back", "view": "back", "segments": [{"in": 40.0, "out": 55.0}]}
        cfg = {"min_clip_s": 4.0}
        fresh = cuts.opener(cfg, [back, front], target=10, weight="200")
        self.assertEqual(fresh["clips"][1]["in"], 40.0, "nothing used: as before")
        op = cuts.opener(cfg, [back, front], target=10, weight="200", used=[("A.MOV#back", 40.0, 45.0)])
        b = op["clips"][1]
        self.assertEqual(b["clip"], "A.MOV#back")
        self.assertGreaterEqual(b["in"], 45.0)
        self.assertLessEqual(b["out"], 55.0)
        self.assertAlmostEqual(b["out"] - b["in"], 5.0)


class RevisionPlansShareOneUsedList(unittest.TestCase):
    def test_both_plan_builds_get_the_same_used_openers(self):
        got = []
        st = {"takes": {
            "vo_1": {"status": "rendered", "version": 1, "original": "x.mp4",
                     "plan": {"hash": "old", "card": {"url": "u", "title": "T"},
                              "timeline": [{"what": "physique front", "clip": "F.MOV", "in": 15.5, "out": 20.0}]}},
            "vo_2": {"status": "rendered", "version": 1, "original": "y.mp4",
                     "plan": {"card": {"url": "u2", "title": "U"},
                              "timeline": [{"what": "physique front", "clip": "F.MOV", "in": 27.0, "out": 32.0}]}}}}

        def build(cfg, t, c, lib, revision=None, used=None):
            got.append(used)
            return {"hash": "old", "blockers": ["stop here"]}
        with mock.patch("notion_api.card", lambda cfg, u: {"archived": False, "decision": None, "script_version": 1,
                                                           "review": "Changes requested"}), \
                mock.patch("notion_api.version_notes", lambda cfg, u, v: {"text": "Use a different opener"}), \
                mock.patch("voiceover.build_plan", build), \
                mock.patch("voiceover.revision_requests", lambda cfg, n, p, card=None, lib=None: {}), \
                mock.patch("voiceover.blocker_on_card", lambda *a: None), mock.patch("voiceover.log", lambda *a, **k: None), \
                mock.patch("voiceover.library", lambda cfg: []), \
                mock.patch("common.used_openers", lambda cfg, takes=None, but=None: [
                    x for k, t in takes.items() if k != but for x in [(t["plan"]["timeline"][0]["clip"],
                                                                      t["plan"]["timeline"][0]["in"],
                                                                      t["plan"]["timeline"][0]["out"])]]):
            vo.revise_requested({"voiceover": {}, "data": Path(tempfile.mkdtemp())}, st, [{"url": "u", "title": "T"}])
        self.assertEqual(len(got), 2)
        self.assertEqual(got[0], got[1])
        self.assertEqual(got[0], [("F.MOV", 27.0, 32.0)], "the other voiceover's opener, not this take's own")


class TalkingHeadOpenerMovesPastAPerson(unittest.TestCase):
    """A person in the talking-head opener's stretch: the next best stretch (same shared function), else dropped."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp()) / "data"
        self.d.mkdir()
        self.cfg = {"data": self.d}
        (self.d / "opener-checks.json").write_text(json.dumps({"F.MOV@15.5-32.25": [[15.5, 22.0], [25.0, 32.0]]}))
        self.lib = [{"file": "F.MOV", "segments": [{"in": 15.5, "out": 32.25}]},
                    {"file": "F.MOV#back", "segments": [{"in": 40.0, "out": 55.0}]}]

    def preflight(self, people):
        class Stop(Exception):
            pass
        plan = {"sid": "s", "flags": [], "opener": {"clips": [{"clip": "F.MOV", "in": 25.0, "out": 30.0}]}}
        out = []
        with mock.patch("cuts.library", lambda cfg: self.lib), mock.patch("common.people_clear", people), \
                mock.patch("common.used_openers", lambda cfg, takes=None, but=None: []), \
                mock.patch("script.visual_timeline", side_effect=Stop), \
                mock.patch("script.mmss", lambda t: f"{t:.1f}"):
            try:
                out = script.preflight(self.cfg, plan, {}, "s#c1")
            except Stop:
                pass
        return plan

    def test_the_next_clear_mouth_closed_stretch_is_used(self):
        plan = self.preflight(lambda cfg, c, a, b: (False, "left mirror") if a == 25.0 else (True, ""))
        c = plan["opener"]["clips"][0]
        self.assertNotEqual(c["in"], 25.0)
        self.assertAlmostEqual(c["out"] - c["in"], 5.0)
        self.assertTrue(15.5 <= c["in"] and c["out"] <= 22.0 or 25.0 <= c["in"] and c["out"] <= 32.0,
                        "still a mouth-closed stretch")

    def test_dropped_as_before_when_every_stretch_has_someone(self):
        plan = self.preflight(lambda cfg, c, a, b: (False, "someone"))
        self.assertIsNone(plan["opener"])
        self.assertTrue(any(str(f).startswith("Opener: not used") for f in plan["flags"]))

    def test_where_each_kind_of_opener_may_move(self):
        with mock.patch("cuts.library", lambda cfg: self.lib):
            self.assertEqual(script.opener_ranges(self.cfg, "F.MOV"), [(25.0, 32.0), (15.5, 22.0)],
                             "front: mouth-closed stretches only, longest first")
            self.assertEqual(script.opener_ranges(self.cfg, "F.MOV#back"), [(40.0, 55.0)])
            self.assertEqual(script.opener_ranges(self.cfg, "F still 18.00.jpg"), [], "a still has nowhere to move")
