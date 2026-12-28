"""Drafts, the finished clip, the automatic checks, the render lock and the agents' tools, on generated pictures and tones.

Run: .venv/bin/python -m unittest tests.test_clip
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import critic_tools, editor_tools, look_tools, mcp
from cards.creator import profile
from cards.db import server
from cards.media import clip, media
from tests.test_cards import FFMPEG, film, sha

COPY = {p: {"title": "t", "caption": "c", "hashtags": []} for p in profile.PLATFORMS}
WORDS = [[1.0, 1.4, "Keep", 0.9], [1.5, 1.9, "the", 0.9], [2.0, 2.5, "heel", 0.3], [2.6, 3.0, "down.", 0.9],
         [5.0, 5.4, "And", 0.9], [5.5, 6.0, "then", 0.9], [6.1, 6.6, "push", 0.9], [6.7, 7.1, "up.", 0.9]]
LOUD = [[1.0, 3.0], [5.0, 7.1]]


def setUpModule():
    global temp, films
    if not FFMPEG.exists():
        raise unittest.SkipTest("no ffmpeg: set CARDS_FFMPEG")
    temp = tempfile.TemporaryDirectory()
    os.environ["CARDS_HOME"] = temp.name
    (Path(temp.name) / "logs").mkdir()
    server.helpers()
    films = {n: Path(temp.name) / f"{n}.mp4" for n in ("talk", "pose")}
    film(films["talk"], 12, "360x720")
    film(films["pose"], 10, "270x480", 700)
    for day, hour in (("2024-12-06", "17"), ("2026-12-21", "22")):                   # as an iPhone writes it, exported two days later
        films[day] = Path(temp.name) / f"{day}.mov"
        subprocess.run([FFMPEG, "-loglevel", "error", "-i", films["pose"], "-c", "copy", "-movflags", "use_metadata_tags", "-metadata",
                        "creation_time=2026-12-24T01:56:38Z", "-metadata", f"com.apple.quicktime.creationdate={day}T{hour}:02:33-0500", films[day]], check=True)


def tearDownModule():
    temp.cleanup()
    del os.environ["CARDS_HOME"]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=temp.name))
        self.studio = self.dir / "studio"
        (self.studio / "workspace").mkdir(parents=True)
        patch = mock.patch.object(media, "STUDIO", self.studio)       # the real render lock is never touched
        patch.start()
        self.addCleanup(patch.stop)
        self.sources = {str(i): {"path": str(films[n]), "sha256": media.sha256(films[n]), "origin": {}} for i, n in ((1, "talk"), (2, "pose"))}
        media.save(media.store(self.sources["1"]["sha256"]) / "words-0-12.json", {"start": 0, "end": 12, "words": WORDS, "sound": LOUD})
        self.card()

    def card(self, **more):
        media.save(self.dir / "card.json", {"source": 1, "near": [0, 9], "sources": self.sources, "stretches": [], "footage": [],
                                            "opener": [], "must_open": False, "platforms": list(profile.PLATFORMS), "keep_clip": None, **more})
        self.m = clip.Material(self.dir)
        return self.m

    def comparison(self):
        for i, n in ((4, "2024-12-06"), (5, "2026-12-21")):
            self.sources[str(i)] = {"path": str(films[n]), "sha256": media.sha256(films[n]), "origin": {}}
        row = {"kind": "bake", "start_s": 0, "end_s": 10, "view": "top", "label": "", "times_used": 0, "filmed_on": "2026-12-24", "details": {}}
        self.rows = [{**row, "footage": 40, "source": 4, "details": {"rise": 9}}, {**row, "footage": 50, "source": 5},
                     {**row, "footage": 51, "source": 5, "view": "side"}, {**row, "footage": 20, "source": 2}]
        self.card(type="first_vs_latest", footage=self.rows)
        self.old, self.new = {"footage": 40, "source": 4, "start": 1, "end": 4}, {"footage": 50, "source": 5, "start": 1, "end": 4}
        self.both = {**self.old, "end": 5.5, "beside": {"footage": 50, "source": 5, "start": 1}}
        self.shots = [{"start": 0.8, "end": 3.4}, self.old, self.new, self.both]
        self.voice = [{"start": 0.8, "end": 7.5, "at": 0}, {"start": 0.8, "end": 3.4, "at": 6.9}, {"start": 0.8, "end": 3.4, "at": 10.5}]

    def opener(self):
        return self.card(must_open=True, opener=[
            {"footage": 7, "source": 2, "start_s": 1, "end_s": 9, "view": "top", "label": "", "filmed_at": "2026-12-21", "times_used": 0}])


class Cuts(Base):
    def faults(self, *sound):
        return [f["why"] for f in clip.cut_faults(self.m, [dict(zip(("start", "end", "at"), s)) for s in sound], 60)]

    def test_whole_sentences_pass(self):
        self.assertEqual(self.faults((0.8, 3.4, 0)), [])
        self.assertEqual(self.faults((0.8, 3.4, 0), (4.8, 7.5, 2.6)), [])
        self.assertEqual(self.faults((0.8, 4, 0), (4, 7.5, 3.2)), [])          # one piece, only listed as two

    def test_cuts_inside_a_sentence_or_a_word_are_found(self):
        self.assertRegex(self.faults((0.8, 1.95, 0))[0], "cut off after")
        self.assertRegex(self.faults((5.45, 7.5, 0))[0], "starts partway")
        self.assertRegex(" ".join(self.faults((4.8, 6.85, 0))), "clipped")

    def test_a_sentence_end_may_be_known_only_from_the_stored_transcript(self):
        plain = [[*w[:2], w[2].rstrip("."), w[3]] for w in WORDS]
        plain[4][2] = "Now"                                                          # not a word a cut may stop before
        plain[4:] = [[w[0] - 1.2, w[1] - 1.2, *w[2:]] for w in plain[4:]]           # and too little quiet to tell
        store = media.store(self.sources["1"]["sha256"])
        media.save(store / "words-0-12.json", {"start": 0, "end": 12, "words": plain, "sound": [[1, 3], [3.8, 5.9]]})
        self.addCleanup((store / "transcript.json").unlink, missing_ok=True)
        self.assertRegex(self.faults((0.8, 3.4, 0))[0], "cut off after")
        media.save(store / "transcript.json", [[0, 3, "Keep the heel down."], [3, 6, "Now then push up."]])
        self.assertEqual(self.faults((0.8, 3.4, 0)), [])
        media.save(store / "transcript.json", [[0, 6, "Keep the heel down now then push up."]])
        self.assertRegex(self.faults((0.8, 3.4, 0))[0], "cut off after")

    def test_a_finished_thought_may_end_at_a_pause_before_but_and_or_so(self):
        store = media.store(self.sources["1"]["sha256"]) / "words-0-12.json"
        self.addCleanup(media.save, store, {"start": 0, "end": 12, "words": WORDS, "sound": LOUD})

        def cut(last, then, quiet):
            said = [[1, 1.4, "Keep", .9], [1.5, 1.9, "it", .9], [2, 2.5, last, .9], [2.6 + quiet, 3 + quiet, then, .9], [3.1 + quiet, 3.4 + quiet, "push", .9]]
            media.save(store, {"start": 0, "end": 12, "words": said, "sound": [[1, 2.5], [2.5 + quiet, 3.6 + quiet]]})
            turns = []
            return len(clip.cut_faults(self.m, [{"start": 0.8, "end": 2.55, "at": 0}], 60, turns)), len(turns)
        for word in ("but", "And", "so"):
            self.assertEqual(cut("down", word, 0.4), (0, 1), word)
        for wrong in (("down", "then", 0.4), ("because", "so", 0.4), ("down", "but", 0.1)):
            self.assertEqual(cut(*wrong), (1, 0), wrong)

    def test_the_sound_track_that_can_be_read_is_used(self):
        line = "  Stream #0:{0}[0x{0}](und): Audio: {1} (x / 0x1), 48000 Hz"
        for kinds, wanted in ((["aac", "none"], 0), (["none", "aac"], 1), (["pcm_s16le"], 0), ([], 0)):
            self.assertEqual(media._track("\n".join(line.format(i + 1, k) for i, k in enumerate(kinds))), wanted, kinds)

    def test_low_sound_is_not_speech(self):
        self.assertEqual(clip.speech([{"start": 1, "end": 2, "at": 0, "level": 0.1}]), [])

    def test_captions_take_corrections_only_where_the_word_is(self):
        plan = clip.planned(self.m, [{"start": 0.8, "end": 3.4, "at": 0}], 2.6)
        self.assertEqual([w[2] for w in clip.corrected(plan, [{"at": 1.2, "heard": "heel", "correct": "heels"}])], ["Keep", "the", "heels", "down."])
        with self.assertRaises(ValueError):
            clip.corrected(plan, [{"at": 1.2, "heard": "toe", "correct": "heel"}])

    def test_words_are_timed_once_and_only_where_nobody_asked(self):
        v = {**self.sources["2"]}
        folder = media.store(v["sha256"])
        with mock.patch.object(media, "words", return_value=[]) as timed, mock.patch.object(media, "loud", return_value=[]):
            for a, b in ((2, 4), (2, 4), (1, 5), (0, 99)):
                clip.words(v, a, b)
        self.assertEqual(timed.call_count, 5)
        self.assertEqual(sorted(f.name for f in folder.glob("words-*.json")),
                         ["words-0-1.json", "words-1-2.json", "words-2-4.json", "words-4-5.json", "words-5-10.json"])
        for f in folder.glob("words-*.json"):
            f.unlink()

    def test_a_version_keeps_the_speech_model_it_was_made_with(self):
        self.assertEqual(media.speech_model(), media.SMALL)
        models = server.home() / "models"
        models.mkdir()
        self.addCleanup(shutil.rmtree, models)
        (models / "ggml-large-v3-turbo.bin").touch()
        self.assertEqual(media.speech_model(), "large-v3-turbo")
        v, folder = {**self.sources["2"]}, media.store(self.sources["2"]["sha256"])
        self.addCleanup(lambda: [f.unlink() for n in ("words", "timed") for f in folder.glob(f"{n}-*.json")])
        with mock.patch.object(media, "words", side_effect=lambda sound, at, model: [[2.5, 2.7, model, 1]]), mock.patch.object(media, "loud", return_value=[]):
            self.assertEqual(clip.words(v, 2, 4)["words"][0][2], media.SMALL)                # made before: no model in its card.json
            self.assertEqual(clip.words({**v, "speech": "large-v3-turbo"}, 2, 4)["words"][0][2], "large-v3-turbo")
            self.assertEqual(clip.words(v, 2, 4)["words"][0][2], media.SMALL)


class Topics(Base):
    """A restricted topic (the example pack's nutrition) may only be talked about in a voiceover or over footage of its kinds."""

    def setUp(self):
        super().setUp()
        store = media.store(self.sources["1"]["sha256"]) / "words-0-12.json"
        talk = [[*w[:2], {"heel": "sugar"}.get(w[2], w[2]), w[3]] for w in WORDS]
        media.save(store, {"start": 0, "end": 12, "words": talk, "sound": LOUD})
        self.addCleanup(media.save, store, {"start": 0, "end": 12, "words": WORDS, "sound": LOUD})
        self.voice = [{"start": 0.8, "end": 3.4, "at": 0}]

    def talk(self, sound=None):
        return [(f["at"], f["word"]) for f in clip.topic_talk(self.m, sound or self.voice, 60)]

    def test_talk_about_it_from_a_live_is_not_a_voice(self):
        self.assertEqual(self.talk(), [(1.2, "sugar")])
        self.assertEqual(self.talk([{**self.voice[0], "level": 0.1}]), [])
        media.save(self.dir / "opening.json", {})
        with self.assertRaisesRegex(ValueError, "Leave these lines out: 1.2 s sugar \\(nutrition\\)"):
            editor_tools.Editor(self.dir).draft([{"start": 1, "end": 3.6}], self.voice, [])
        self.assertEqual(list(self.dir.glob("d1*")), [])

    def test_where_it_is_allowed(self):
        tasting = {"footage": 9, "source": 1, "kind": "tasting", "start_s": 0, "end_s": 4}
        kinds = {"1": {**self.sources["1"], "kind": "voiceover"}}
        for more in ({"footage": [tasting]}, {"sources": kinds}, {"topics_allowed": ["nutrition"]},
                     {"topics_free": [{"source": 1, "topic": "nutrition"}]}):
            self.card(**more)
            self.assertEqual(self.talk(), [], more)
        self.card(footage=[{**tasting, "start_s": 3}])
        self.assertEqual(self.talk(), [(1.2, "sugar")])
        self.card(footage=[{**tasting, "kind": "bake"}])                       # a kind the topic doesn't name
        self.assertEqual(self.talk(), [(1.2, "sugar")])

    def test_every_claim_and_amount_is_listed_to_confirm(self):
        faults = lambda facts, written="Calories in a slice": clip.facts_faults(self.m, "It has 200 calories and two grams of protein", written, facts)
        fact = {"at": 1, "fact": "200 calories", "said_or_shown": "said"}
        self.assertRegex(faults([])[0], "nutrition is in this clip, so list every ingredient")
        self.assertEqual(faults([fact]), ['facts leaves out "protein"', 'facts leaves out "two"'])
        both = [fact, {**fact, "fact": "Two grams of protein"}]
        self.assertEqual(faults(both), [])
        self.assertEqual(faults(both, "Calories and sugar"), ['facts leaves out "sugar"'])      # only in the copy
        self.assertEqual(faults(both, "A healthy loaf"), [])                                  # a plain word of the topic
        self.assertEqual(clip.facts_faults(self.m, "Three loaves of rye", "Rye", []), [])


class Comparison(Base):
    def setUp(self):
        super().setUp()
        self.comparison()

    def test_the_date_is_the_cameras_own_and_belongs_to_its_shot(self):
        self.assertEqual(clip.comparison_faults(self.m, self.shots, self.voice), [])
        labels = clip.date_labels(self.m, self.shots)
        self.assertEqual([(d["text"], d["size"], d.get("side"), round(d["from"], 2), round(d["to"], 2)) for d in labels],      # not the day of the export
                         [("Dec 6, 2024", "9 cm", None, 2.6, 5.6), ("Dec 21, 2026", "", None, 5.6, 8.6),
                          ("Dec 6, 2024", "9 cm", "left", 8.6, 13.1), ("Dec 21, 2026", "", "right", 8.6, 13.1)])
        self.assertEqual(clip.title_times(self.m, {"shots": self.shots, "title_seconds": 9, "duration": 13.1}), (0, 2.6))
        self.assertEqual([u["footage"] for u in clip.used(self.m, {"shots": [self.both], "sound": []})], [40, 50])
        self.rows[1]["details"] = {"rise": 12, "flour": 500}
        self.card(type="first_vs_latest", footage=self.rows)
        self.assertEqual(clip.date_labels(self.m, self.shots)[-1]["size"], "12 cm · 500 g")
        self.rows[1]["details"] = {"flour": 500}                                 # without the one that is needed, nothing
        self.card(type="first_vs_latest", footage=self.rows)
        self.assertEqual(clip.date_labels(self.m, self.shots)[-1]["size"], "")
        self.card(type="live_moment", footage=self.rows)
        self.assertEqual((clip.date_labels(self.m, self.shots), len(clip.comparison_faults(self.m, self.shots, self.voice))), ([], 1))

    def test_only_one_point_with_two_shots_passes(self):
        talk, old, new, both = self.shots
        back = {"footage": 51, "source": 5, "start": 1, "end": 4}
        for shots, why in (([talk, old, both], "Nothing else"), ([talk, old, new], "Nothing else"), ([old, new, both], "talk to the camera"),
                           ([talk, back, old, new, both], "Nothing else"), ([talk, old, new, both, talk], "Nothing else"),
                           ([{**talk, "end": 2}, old, new, both], "talk to the camera"), ([{**talk, "join_to_next": "fade"}, old, new, both], "plain cut"),
                           ([talk, {**old, "end": 2}, new, both], "older shot: 1.0 s"), ([talk, old, new, {**both, "end": 4}], "both: 3.0 s"),
                           ([talk, new, old, {**both, **new, "end": 5.5, "beside": {"footage": 40, "source": 4, "start": 1}}], "older one comes first"),
                           ([talk, old, back, {**both, "beside": {"footage": 51, "source": 5, "start": 1}}], "same kind of footage"),
                           ([talk, old, new, {**both, "beside": {"footage": 51, "source": 5, "start": 1}}], "same two again")):
            self.assertIn(why, "; ".join(clip.comparison_faults(self.m, shots, self.voice)))
        self.assertIn("two silent poses", "; ".join(clip.comparison_faults(self.m, self.shots, [])))

    def test_the_older_one_is_from_long_ago_and_only_it_may_be_a_photo(self):
        faults = lambda: "; ".join(clip.comparison_faults(self.m, self.shots, self.voice))
        for old, new, why in (({"filmed_on": "2026-12-06"}, {}, "15 days apart"), ({"photo": True}, {}, ""), ({}, {"photo": True}, "is a video, not a photo")):
            self.rows[0]["details"], self.rows[1]["details"] = old, new
            self.card(type="first_vs_latest", footage=self.rows)
            (self.assertIn if why else self.assertEqual)(why, faults())

    def test_without_a_date_it_asks_and_the_admin_can_answer(self):
        unknown = {"footage": 20, "source": 2, "start": 1, "end": 4}
        shots = [self.shots[0], unknown, self.new, {**self.both, "footage": 20, "source": 2}]
        e = editor_tools.Editor(self.dir)
        media.save(self.dir / "opening.json", {})
        with self.assertRaisesRegex(ValueError, "nobody knows when footage 20 .* cards filmed 20"):
            e.draft(shots, self.voice, [])
        self.rows[3]["details"] = {"filmed_on": "2024-12-01"}
        self.card(type="first_vs_latest", footage=self.rows)
        self.assertEqual(clip.date_labels(self.m, [unknown])[0]["text"], "Dec 1, 2024")

    def test_written_dates_and_measurements_match_the_shots(self):
        said = lambda text: clip.comparison_text_faults(self.m, [self.both], text)
        self.assertEqual(said("December 6 to Dec 21, 9 centimetres"), [])
        self.assertEqual(len(said("Dec 22 at 14 cm")), 2)


class Inset(Base):
    """The two side by side inside another clip, while the words the pack names are said ("heel down" in the example pack)."""

    def setUp(self):
        super().setUp()
        self.comparison()
        self.card(type="live_moment", footage=self.rows, inset=True)
        self.pair = {**self.old, "end": 5, "beside": {"footage": 50, "source": 5, "start": 1}, "join_to_next": "fade"}
        self.talk, self.after = {"start": 0.8, "end": 1.8, "join_to_next": "fade"}, {"start": 5, "end": 7.5}
        self.voice = [{"start": 0.8, "end": 7.5, "at": 0}]

    def faults(self, *shots, sound=None):
        return "; ".join(clip.comparison_faults(self.m, list(shots), sound or self.voice))

    def test_it_stands_there_once_while_the_words_are_said(self):
        self.assertEqual(self.faults(self.talk, self.pair, self.after), "")
        self.assertEqual(self.faults(self.pair, self.after), "")
        later = {"start": 0.8, "end": 6, "join_to_next": "fade"}
        for shots, why in (((self.talk, self.after), "side by side there, once"), ((self.pair, self.pair), "side by side there, once"),
                           ((later, self.pair), "on screen when they say"), ((self.talk, {**self.pair, "end": 2}, self.after), "side by side for 1.0 s"),
                           (({**self.talk, "join_to_next": "cut"}, self.pair, self.after), "come and go softly"),
                           ((self.talk, {**self.pair, "join_to_next": "dissolve"}, self.after), "come and go softly"),
                           ((self.talk, self.pair, self.new), "only for the two side by side"),
                           ((self.talk, {**self.new, "end": 4.5, "beside": {"footage": 40, "source": 4, "start": 1}}, self.after), "older one comes first"),
                           ((self.talk, {**self.pair, "beside": {"footage": 51, "source": 5, "start": 1}}, self.after), "same kind of footage")):
            self.assertIn(why, self.faults(*shots))
        self.assertIn("doesn't have", self.faults(self.talk, self.pair, sound=[{"start": 4.8, "end": 7.5, "at": 0}]))

    def test_it_fades_in_and_out_of_the_talk(self):
        out = self.dir / "soft.mp4"
        self.assertAlmostEqual(clip.draft(self.m, [self.talk, self.pair, self.after], [{"start": 0.8, "end": 7.5, "at": 0}], out), 7.5, places=1)
        self.assertAlmostEqual(media.shape(out)["duration"], 7.5, delta=0.1)
        edge = lambda at: subprocess.run([FFMPEG, "-loglevel", "error", "-ss", str(at), "-i", str(out),
                                          "-frames:v", "1", "-vf", "crop=iw:ih/8:0:0,scale=1:1,format=gray", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout[0]
        before, between, during = edge(0.8), edge(1.23), edge(3)                  # the page above the two is black
        self.assertTrue(during < between < before, (before, between, during))
        self.assertTrue(during < edge(5.23), "it goes softly too")

    def test_days_stand_above_it_and_the_title_keeps_its_own_time(self):
        shots = [self.talk, self.pair, self.after]
        self.assertEqual([(d["text"], d["side"], round(d["from"], 2), round(d["to"], 2)) for d in clip.date_labels(self.m, shots)],
                         [("Dec 6, 2024", "left", 1, 5), ("Dec 21, 2026", "right", 1, 5)])
        self.assertEqual(clip.title_times(self.m, {"shots": shots, "title_seconds": 5, "duration": 7}), (0, 5))
        self.assertIn("side by side", json.dumps([t[2] for t in editor_tools.tools(editor_tools.Editor(self.dir))]))


class Show(Base):
    def test_footage_the_words_ask_for_is_in_the_clip(self):
        """"push up" asks for a bake in the example pack."""
        self.comparison()
        voice, talk, cutaway = [{"start": 0.8, "end": 7.5, "at": 0}], {"start": 0.8, "end": 4.8, "join_to_next": "fade"}, {**self.new, "end": 5}
        faults = lambda *shots: "; ".join(clip.show_faults(self.m, list(shots), voice))
        self.card(type="live_moment", footage=self.rows, show=[{"words": r"\bpush\s+up\b", "kinds": ["bake"], "about": "how a loaf rises"}])
        self.assertIn('they say "push up": also show bake', faults({"start": 0.8, "end": 7.5}))
        self.assertRegex(faults(talk, {**cutaway, "end": 2}, {"start": 5.8, "end": 7.5}), "shot 2 is rushed: .*; .*shot 2 comes and goes softly")
        self.assertIn("softly", faults({**talk, "join_to_next": "cut"}, cutaway))
        self.assertEqual(faults(talk, cutaway), "")
        self.assertEqual(faults(talk), "")                                       # those words are not in this edit
        self.card(type="live_moment", footage=self.rows)
        self.assertEqual(faults({"start": 0.8, "end": 7.5}), "")

    def test_an_analogy_shows_each_kind(self):
        self.comparison()
        voice = [{"start": 0.8, "end": 7.5, "at": 0}]
        hands = {"footage": 60, "source": 2, "start": 1, "end": 5, "join_to_next": "fade"}
        self.card(type="live_moment", footage=[*self.rows, {**self.rows[3], "footage": 60, "kind": "process"}],
                  show=[{"kinds": ["process", "bake"], "about": "a comparison"}])
        faults = lambda *shots: "; ".join(clip.show_faults(self.m, list(shots), voice))
        self.assertRegex(faults({"start": 0.8, "end": 7.5}), "about a comparison: also show process .*about a comparison: also show bake")
        self.assertRegex(faults(hands, {"start": 0.8, "end": 5}), "^this clip is about a comparison: also show bake[^;]*$")
        self.assertEqual(faults(hands, {**self.new, "end": 5, "join_to_next": "fade"}, {"start": 0.8, "end": 3}), "")
        self.card(type="live_moment", footage=[*self.rows, {**self.rows[3], "footage": 60, "kind": "process"}],     # nobody said so before: the Editor is asked
                  judge=[{"kinds": ["process", "bake"], "about": "a comparison", "plan": "analogy", "judge": "what is compared with what"}])
        e, line = editor_tools.Editor(self.dir), {"said": "", "shown": "x"}
        tool = next(t for t in editor_tools.tools(e) if t[0] == "opening")
        self.assertIn("analogy", tool[2]["required"])
        plan = dict(strongest_line=line, why_it_matters=line, first_proof=line, considered="x")
        self.assertNotIn("process", e.opening(**plan, analogy={"what": " ", "adds": ["process"], "why": ""}))
        self.assertEqual(faults({"start": 0.8, "end": 7.5}), "")
        found = {"what": "Dough is compared with a muscle", "why": "the hands show the work"}
        with self.assertRaisesRegex(ValueError, "why"):
            e.opening(**plan, analogy={**found, "adds": [], "why": ""})
        self.assertNotIn("Show", e.opening(**plan, analogy={**found, "adds": []}))                # it adds nothing, so nothing is asked
        self.assertEqual(faults({"start": 0.8, "end": 7.5}), "")
        self.assertIn("Show process footage", e.opening(**plan, analogy={**found, "adds": ["process"]}))      # one of the two is enough
        self.assertEqual(faults(hands, {"start": 0.8, "end": 5}), "")
        self.assertIn("also show process", faults({"start": 0.8, "end": 7.5}))
        with self.assertRaisesRegex(ValueError, "also show process"):
            e.draft([{"start": 0.8, "end": 7.5}], voice, [])
        self.card(type="live_moment", footage=[], show=[{"kinds": ["process"], "about": "a comparison"}])
        self.assertEqual(faults({"start": 0.8, "end": 7.5}), "")                  # the library has none, so nothing holds the clip

    def test_the_newer_side_is_the_latest(self):
        self.comparison()
        old, new = self.shots[-1], self.shots[-1]["beside"]
        rows = [{**r, "filmed_on": "2026-12-20"} for r in self.rows]
        later = {**next(r for r in rows if r["footage"] == new["footage"]), "footage": 99, "filmed_on": "2026-12-27"}
        def said(extra):
            self.card(footage=[*rows, *extra])
            return "; ".join(clip._apart(self.m, old, new))
        with mock.patch.object(clip.pack, "kinds_that_are", return_value={"bake"}):
            self.assertIn("their latest from that side, filmed 2026-12-27", said([later]))
            self.assertNotIn("latest", said([]))
            self.assertNotIn("latest", said([{**later, "view": "another side"}]))

    def test_a_kind_that_varies(self):
        """process varies in the example pack."""
        self.comparison()
        row = lambda n, used, label="kneading by hand": {**self.rows[3], "footage": n, "kind": "process", "times_used": used, "label": label}
        rows = [row(60, 1), row(61, 0), row(62, 0, "scoring a baguette"), row(63, 2, "shaping a boule"), {**row(64, 3), "for_this": "it is what they talk about"}]
        want = {"type": "live_moment", "footage": rows, "show": [{"kinds": ["process"], "about": "a comparison"}]}
        clips = self.dir / "clips"
        mine, other = clips / "card1/v2", clips / "card2/v1"
        for d in (mine, other):
            d.mkdir(parents=True)
        self.card(**want)
        e = editor_tools.Editor(self.dir)
        e.dir = mine
        use = lambda n: e._varied([{"start": 0, "end": 4}, {"footage": n, "start": 1, "end": 5}])
        with self.assertRaisesRegex(ValueError, "footage 60: .*used least: 61 .*; 62 "):
            use(60)
        use(61)
        use(64)                                                                  # the Producer chose it for this clip
        (other / "picked.json").write_text("[61]")                               # another clip is being made with it
        with self.assertRaisesRegex(ValueError, "footage 61"):
            use(61)
        use(62)
        self.assertEqual(json.loads((mine / "picked.json").read_text()), [62])
        os.utime(other / "picked.json", (1, 1))                                  # that edit ended long ago
        use(61)
        self.card(**want, had=[60], note="Show me shaping there")                # a redo keeps its shot, or takes the one asked for
        e = editor_tools.Editor(self.dir)
        e.dir = mine
        use(60)
        use(63)
        self.card(type="live_moment", footage=rows)                              # no rule asked for it, so the words decide
        e = editor_tools.Editor(self.dir)
        e.dir = mine
        use(60)


class Opening(Base):
    def faults(self, sound, sets=(), shots=None, total=12):
        sound = [dict(zip(("start", "end", "at", "level"), s)) for s in sound]
        return [(f["at"], f["why"][-19:]) for f in clip.opening_faults(self.m, shots or [{"start": 0, "end": total}], sound, list(sets), total)]

    def test_slow_starts_and_long_silences_are_found(self):
        self.assertEqual(self.faults([(0.8, 7.5, 0)], total=7), [])                        # their own pause of 2 s
        self.assertEqual(self.faults([(0.8, 7.5, 3)], total=10)[0], (0, "so it starts slowly"))
        self.assertEqual(len(self.faults([(0.8, 3.4, 0), (4.8, 7.5, 6)], total=9)), 1)     # a gap the edit made
        self.assertEqual(len(self.faults([], total=9)), 1)                                 # nothing at all
        self.assertEqual(self.faults([(0.8, 3.4, 0), (4.8, 7.5, 20)], total=23)[0][0], 2.2)

    def test_a_whole_set_holds_attention(self):
        self.assertEqual(self.faults([(0.8, 3.4, 8)], [{"start": 0.5, "end": 8}], total=11), [])
        self.assertEqual(len(self.faults([(0.8, 3.4, 8)], [{"start": 4, "end": 8}], total=11)), 1)    # 4 s of nothing before it

    def test_a_silent_pose_does_not(self):
        self.comparison()
        self.assertEqual(len(self.faults([(0.8, 3.4, 0)], shots=self.shots, total=13.1)), 1)

    def test_no_draft_without_a_plan(self):
        e, shots, sound = editor_tools.Editor(self.dir), [{"start": 0.8, "end": 7.5}], [{"start": 0.8, "end": 7.5, "at": 0}]
        with self.assertRaisesRegex(ValueError, "plan the first 15 seconds"):
            e.draft(shots, sound, [])
        line = lambda said: {"said": said, "shown": "them"}
        e.opening(strongest_line=line("Then push up"), why_it_matters=line("Something else entirely"), first_proof=line(""), considered="one")
        told = e.said({"shots": shots, "sound": sound, "sets": [], "duration": 6.7})
        self.assertIn('strongest_line: "Then push up" starts at 4.7 s, planned before 3 s', told)
        self.assertIn('"Something else entirely" is not heard', told)


class Tools(Base):
    def setUp(self):
        super().setUp()
        self.e = editor_tools.Editor(self.dir)

    def test_the_editor_stays_with_its_moment_and_material(self):
        for source, a, b in ((None, 8, 11), (2, 1, 3), (3, 1, 2)):
            with self.assertRaises(ValueError):
                self.e.allowed(source, a, b)
        self.card(stretches=[{"source": 2, "start_s": 3, "end_s": 5, "use": "picture", "note": ""}])
        editor_tools.Editor(self.dir).allowed(2, 3, 5)

    def test_an_opener_has_the_right_length_and_fades(self):
        self.opener()
        e = editor_tools.Editor(self.dir)
        talk = {"start": 3, "end": 6}
        good = {"footage": 7, "start": 2, "end": 5, "join_to_next": "fade"}
        for shots in ([talk], [{**good, "join_to_next": "cut"}, talk], [{**good, "end": 4}, talk], [{**good, "end": 8.5}, talk], [{**good, "start": 0.5}, talk]):
            with self.assertRaises(ValueError):
                e._opener(e._named(shots))
        e._opener(e._named([good, talk]))
        face = {"start": 1, "end": 2.7, "join_to_next": "fade"}                      # their face may lead for a moment
        e._opener(e._named([face, good, talk]))
        for shots in ([{**face, "end": 3.5}, good, talk], [{**face, "join_to_next": "cut"}, good, talk], [face, {**good, "join_to_next": "dissolve"}, talk],
                      [face, talk, good]):
            with self.assertRaises(ValueError):
                e._opener(e._named(shots))
        edit = {"title_seconds": 1, "duration": 20}
        self.assertEqual(clip.title_times(e.m, {**edit, "shots": e._named([good, talk])}), (0, 3.5))
        self.assertEqual(clip.title_times(e.m, {**edit, "shots": e._named([face, good, talk])}), (1.7, 5.2))
        self.assertEqual(clip.title_times(e.m, {**edit, "shots": [talk]}), (0, 1))

    def test_library_footage_is_looked_at_without_a_draft(self):
        self.opener()
        e = editor_tools.Editor(self.dir)
        self.assertIn("picture 270x480", e.frames([2, 4], footage=7)["text"])
        for wrong in ({"footage": 8}, {"footage": 7, "times": [0.2]}):
            with self.assertRaises(ValueError):
                e.frames(**{"times": [2], **wrong})

    def test_a_hole_in_the_sound_keeps_its_time(self):
        live, out = self.dir / "live.mkv", self.dir / "live.wav"
        media.ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-af", "asetpts=PTS+if(gte(T\\,2)\\,1.5\\,0)/TB", "-c:a", "pcm_s16le", live)
        media.wav(live, 1, 4, out)
        sound = media.pcm(out)
        self.assertAlmostEqual(len(sound) / 16000, 4, delta=0.1)
        loud = lambda at: max(abs(x) for x in sound[int(at * 16000):int((at + 0.2) * 16000)]) > 500
        self.assertEqual([loud(at) for at in (0.3, 1.4, 2.1, 2.8)], [True, False, False, True])

    def test_a_copy_redo_offers_no_editing(self):
        self.card(keep_clip="/x/final-1.mp4")
        self.assertEqual([t[0] for t in editor_tools.tools(editor_tools.Editor(self.dir))], ["view", "clip_words", "submit", "stuck"])

    def test_only_a_redo_against_the_rules_may_change_nothing(self):
        names = lambda: {t[0]: t[2] for t in editor_tools.tools(editor_tools.Editor(self.dir))}
        self.assertNotIn("already_right", names())
        self.card(redo=True)
        self.assertNotIn("already_right", names())
        self.assertIn("what_changed", names()["submit"]["required"])
        self.card(redo=True, rules=True)
        self.assertIn("already_right", names())

    def test_an_incomplete_handover_is_refused_while_the_editor_can_still_fix_it(self):
        schema = next(t[2] for t in editor_tools.tools(self.e) if t[0] == "submit")
        good = {**{k: "x" for k in schema["required"]}, "with_them": [], "facts": [], "copy": COPY}
        self.assertIsNone(mcp.wrong(schema, good))
        less = {p: c for p, c in COPY.items() if p != "youtube"}
        self.assertEqual(mcp.wrong(schema, {**good, "copy": less}), "copy needs youtube")
        self.assertEqual(mcp.wrong(schema, {**good, "copy": {**COPY, "tiktok": {**COPY["tiktok"], "hashtags": "#a"}}}), "hashtags must be an array")
        rules = {"copy_from": {"facebook": "instagram"}, "hashtags": {"allowed": ["#a"], "most": {}}}
        media.save(self.dir / "edit.json", {"title": "t", "subheader": "s"})
        with (mock.patch.object(profile, "load", return_value=rules), mock.patch.object(self.e, "finished", return_value=self.dir / "final-1.mp4"),
              mock.patch.object(clip, "heard", return_value={"captions": []})):
            with self.assertRaisesRegex(ValueError, "#c is not on the list"):
                self.e.submit(facts=[], copy={**COPY, "tiktok": {**COPY["tiktok"], "hashtags": ["#c"]}})
            self.assertFalse((self.dir / "submit.json").exists())
            self.e.submit(facts=[], copy={p: c for p, c in COPY.items() if p != "facebook"})
        self.assertEqual(json.loads((self.dir / "submit.json").read_text())["copy"]["facebook"], COPY["instagram"])

    def test_every_tool_of_every_role_accepts_a_right_call(self):
        def example(schema):
            if "enum" in schema:
                return schema["enum"][0]
            kind = schema["type"]
            if kind == "object":
                return {k: example(x) for k, x in schema["properties"].items()}
            return [example(schema["items"])] if kind == "array" else {"string": "x", "number": 1.5, "integer": 1}[kind]
        clip_file = self.dir / "final-1.mp4"
        clip_file.write_bytes(b"x")
        media.save(Path(f"{clip_file}.words.json"), {"sha256": media.sha256(clip_file), "duration": 1, "words": [], "sound": [], "captions": []})
        env = {"VDIR": str(self.dir), "WHO": "test", "CLIP": str(clip_file), "VERDICT": str(self.dir / "verdict.json")}
        seen = {"editor": editor_tools.tools(self.e)}
        for role, module in (("critic", critic_tools), ("second look", look_tools)):
            with mock.patch.dict(os.environ, env), mock.patch.object(module, "serve", side_effect=lambda t, who, role=role: seen.update({role: t})):
                module.main()
        self.comparison()
        seen["then and now"] = editor_tools.tools(editor_tools.Editor(self.dir))
        self.assertIn("beside", json.dumps([t[2] for t in seen["then and now"]]))
        self.assertEqual(set(seen), {"editor", "critic", "second look", "then and now"})
        for role, some in seen.items():
            for name, _, schema, _ in some:
                self.assertIsNone(mcp.wrong(schema, example(schema)), f"{role} {name}")
                self.assertIsNotNone(mcp.wrong(schema, {"nonsense": 1}), f"{role} {name}")
        verdict = next(t for t in seen["critic"] if t[0] == "verdict")
        good = {**example(verdict[2]), "defects": [], "tangents": []}
        critic = {t[0]: t[3] for t in seen["critic"]}
        for early in (critic["words"], lambda: critic["view"]([0]), lambda: verdict[3](**good)):              # the opening is judged before the rest
            with self.assertRaisesRegex(ValueError, "judge the opening first"):
                early()
        with self.assertRaisesRegex(ValueError, "name the second"):
            critic["judge_opening"](stranger="scrolls_away", at_seconds=20, why="x")
        critic["judge_opening"](stranger="scrolls_away", at_seconds=0.5, why="Nothing happens")
        verdict[3](**good)
        self.assertEqual(json.loads((self.dir / "verdict.json").read_text())["result"], "pass")                     # a weak opening alone never sends it back
        self.assertEqual(json.loads((self.dir / "verdict.json").read_text())["opening"]["at_seconds"], 0.5)
        aside = {"tangents": [{"from_seconds": 20, "to_seconds": 39.5, "what": "the weather"}]}
        with self.assertRaisesRegex(ValueError, "pass has none"):
            verdict[3](**{**good, **aside})
        said = [{"at_seconds": 20.2, "what": "Tangent about the weather", "smallest_fix": "Cut it"}]                # named twice, kept once
        verdict[3](**{**good, **aside, "defects": said, "result": "would_send_back"})
        self.assertEqual(json.loads((self.dir / "verdict.json").read_text())["defects"],
                         [{"at_seconds": 20, "what": "Tangent: the weather", "smallest_fix": "Cut 20 to 39.5 s"}])
        self.assertIsNotNone(mcp.wrong(verdict[2], {**good, "scores": {**good["scores"], "captions": 6}}))

    def test_titles_and_tangents_are_settled_before_the_slow_render(self):
        media.save(self.dir / "d1.json", {"shots": [], "sound": [], "sets": [], "duration": 3})
        (self.dir / "d1.mp4").write_bytes(b"x")
        with mock.patch.object(clip, "finish") as render:
            for sub, parts, why in ((" ", [], "a title and a subheader"), ("x" * 43, [], "one short line"), ("heel DOWN", [], "doesn't say"),
                                    ("Then push", [{"from": 1, "to": 2, "what": "an aside", "point_lands_without_it": "yes"}], "1-2 s, an aside")):
                with self.assertRaisesRegex(ValueError, why):
                    self.e.finish(1, "Heel down", sub, parts)
        render.assert_not_called()

    def test_copy_rules_come_from_the_profile(self):
        with mock.patch.object(profile, "load", return_value={"hashtags": {"allowed": ["#a", "#b"], "most": {"tiktok": 1, "youtube": 0}}}):
            self.assertEqual(profile.copy_faults(COPY), [])
            copy = {**COPY, "tiktok": {**COPY["tiktok"], "hashtags": ["#a", "#c"]}}
            del copy["facebook"]
            self.assertEqual(profile.copy_faults(copy), ["tiktok: 2 hashtags, at most 1", "tiktok: #c is not on the list", "facebook is missing"])


class Lives(Base):
    TEXT = {"question": "Answering a viewer's question"}

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(profile, "load", return_value={"live": self.TEXT, "hashtags": {}, "copy_from": {}})
        patch.start()
        self.addCleanup(patch.stop)
        self.sources["1"]["kind"], self.sources["2"]["kind"] = "live", "broll"
        self.voice, self.low = [{"start": 0.8, "end": 3.4, "at": 0}], [{"start": 0.8, "end": 3.4, "at": 0, "level": 0.1}]

    def test_only_a_voice_from_a_live_counts(self):
        m = self.card()
        self.assertTrue(clip.from_live(m, self.voice))
        self.assertFalse(clip.from_live(m, self.low))
        self.assertFalse(clip.from_live(m, [{**self.voice[0], "source": 2}]))
        with mock.patch.object(profile, "load", return_value={"live": {}}):
            self.assertFalse(clip.from_live(m, self.voice))

    def test_the_question_line_needs_a_question(self):
        line = "Answering a viewer\u2019s question"
        self.assertIn("no viewer question", clip.question_faults(self.card(), self.voice, line)[0])
        self.assertEqual(clip.question_faults(self.m, self.voice, "Then push"), [])
        m = self.card(question="how do I keep my heel down?")
        self.assertEqual(clip.question_faults(m, self.voice, line), [])
        self.assertIn("a viewer asked", clip.question_faults(m, self.voice, "Then push")[0])

    def test_the_caption_need_not_mention_the_live(self):
        e = editor_tools.Editor(self.dir) if self.card() else None
        media.save(self.dir / "edit.json", {"title": "t", "subheader": "s", "sound": self.voice})
        with mock.patch.object(e, "finished", return_value=self.dir / "final-1.mp4"), mock.patch.object(clip, "heard", return_value={"captions": []}):
            e.submit(facts=[], copy=COPY)
        self.assertTrue((self.dir / "submit.json").exists())


class Photos(Base):
    def test_a_photo_moves_in_any_clip_also_through_a_fade(self):
        still = Path(temp.name) / "still.mov"
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-ss", "2", "-i", films["pose"], "-frames:v", "1", f"{still}.jpg"], check=True)
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-loop", "1", "-framerate", "30", "-i", f"{still}.jpg", "-t", "10", "-pix_fmt", "yuv420p", "-c:v", "libx264", still], check=True)
        self.sources["7"] = {"path": str(still), "sha256": media.sha256(still), "origin": {"photo": "IMG_1.JPG"}}
        self.card()
        photo, talk = {"source": 7, "start": 1, "end": 4, "join_to_next": "fade"}, {"start": 1, "end": 3}
        moving = {}
        for name, source in (("photo", 7), ("video", 2)):
            out = self.dir / f"{name}.mp4"
            self.assertAlmostEqual(clip.draft(self.m, [{**photo, "source": source}, talk], [{"start": 1, "end": 5, "at": 0}], out), 5, 1)
            self.assertEqual(clip._still(self.m, {**photo, "source": source}), name == "photo")
            moving[name] = len({clip._picture(out, t) for t in (0.1, 0.8, 1.5, 2.2, 2.9)})
        self.assertEqual(moving["photo"], 5)
        self.assertEqual(list(self.dir.glob("*.work")), [])


class Rendering(Base):
    def lock(self):
        return self.studio / "workspace/.render.lock"

    def test_one_render_at_a_time(self):
        going, most = [], []

        def render(i):
            with clip.render_turn("test", self.dir):
                going.append(i)
                most.append(len(going))
                self.assertTrue(self.lock().exists())
                time.sleep(0.05)
                going.remove(i)
        threads = [threading.Thread(target=render, args=(i,)) for i in range(5)]
        [t.start() for t in threads], [t.join() for t in threads]
        self.assertEqual((most, self.lock().exists()), ([1] * 5, False))

    def test_a_dead_renders_lock_is_cleared_only_if_it_was_ours(self):
        owner = Path(temp.name) / "render.owner"
        self.lock().mkdir()
        owner.write_text(str(self.lock().stat().st_ino))
        with clip.render_turn("test", self.dir):
            pass
        self.lock().mkdir()                                            # somebody else's
        owner.write_text("12345")
        done = threading.Event()

        def wait():
            with clip.render_turn("test", self.dir):
                done.set()
        t = threading.Thread(target=wait)
        t.start()
        self.assertFalse(done.wait(1))
        self.assertTrue(self.lock().exists())
        self.lock().rmdir()
        self.assertTrue(done.wait(5))
        t.join()

    def test_low_disk_pauses_and_blames_nobody(self):
        with mock.patch.object(clip, "MIN_FREE", 1e18), mock.patch.dict(os.environ, {"CARDS_DISK_WAIT": "0"}):
            with self.assertRaisesRegex(ValueError, "pausing"):
                with clip.render_turn("test", self.dir):
                    self.fail("it rendered")
        self.assertTrue((self.dir / "paused").exists())
        self.assertFalse(self.lock().exists())


class Whole(Base):
    """One clip all the way: opener, fade, talk, title, captions and the checks. Speech is planted; tones have none."""

    def text(self, video, at, top, height):
        """Is there text in this band? The generated films have no black-edged white letters in it."""
        raw = subprocess.run([FFMPEG, "-loglevel", "error", "-ss", str(at), "-i", video, "-frames:v", "1", "-vf", f"crop=700:{height}:190:{top},format=gray",
                              "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
        return sum(b > 245 for b in raw) > 0.02 * len(raw) and sum(b < 12 for b in raw) > 0.02 * len(raw)

    def test_from_draft_to_checked_clip(self):
        if not (media.ROOT / "render/node_modules").exists():
            self.skipTest("the renderer is not installed")
        self.sources["1"]["kind"] = "live"
        media.save(Path(temp.name) / "profile.json", {"live": Lives.TEXT})
        self.addCleanup((Path(temp.name) / "profile.json").unlink)
        self.opener()
        e = editor_tools.Editor(self.dir)
        media.save(self.dir / "opening.json", {k: {"said": "", "shown": ""} for k in editor_tools.OPENING})
        with mock.patch.object(media, "words", side_effect=lambda sound, offset=0.0, model=None: [[w[0] - 0.8, w[1] - 0.8, *w[2:]] for w in WORDS[:4]]):
            said = e.draft([{"footage": 7, "start": 2, "end": 4.6, "join_to_next": "fade"}, {"start": 3.4, "end": 4.4}],
                           [{"start": 0.8, "end": 4.4, "at": 0}], [])
            self.assertIn("draft 1, 3.60 s", said)
            self.assertIn("No cut lands", said)
            self.assertTrue(e.try_title(1, "Heel down", "Then push up", 700, 1)["image"])
            with self.assertRaises(ValueError):
                e.finish(1, "Heel down", "Then push up", [], title_top=100)
            with self.assertRaisesRegex(ValueError, "every part of the talk"):
                e.finish(1, "Heel down", "Then push up", [])
            parts = [{"from": 0, "to": 3, "what": "the cue", "point_lands_without_it": "no"}]
            look = e.finish(1, "Heel down", "Then push up", parts, 2)
            self.assertTrue(look["image"])
            first = media.sha256(self.dir / "final-1.mp4")
            e.finish(1, "Heel stays down", "Then push up", parts, 2, title_top=700)
        self.assertEqual(media.sha256(self.dir / "final-1.mp4"), first)          # a finished file never changes
        edit = json.loads((self.dir / "edit.json").read_text())
        self.assertEqual(edit["file"], "final-2.mp4")
        self.assertEqual(list(self.dir.glob("*.public")) + list(self.dir.glob("*.part*")), [])
        out, m = self.dir / "final-2.mp4", clip.Material(self.dir)
        r = clip.checks(m, out, edit, COPY, edit["sha256"])
        self.assertEqual({k: v["detail"] for k, v in r["checks"].items() if not v["ok"]}, {})
        self.assertEqual(r["flagged_words"][0]["word"], "heel")
        self.assertEqual(clip.used(m, edit)[0], {"source": 2, "footage": 7, "start_s": 2, "end_s": 4.6, "how": "picture"})

        def failing(changed, copy=COPY, sha=edit["sha256"]):
            return {k for k, v in clip.checks(m, out, {**edit, **changed}, copy, sha)["checks"].items() if not v["ok"]}
        heard = json.loads(Path(f"{out}.words.json").read_text())
        self.assertAlmostEqual(heard["titles"]["until"], 3.1)                    # opener 2.6 s and its fade, though 2 s was asked
        for y, sub in ((700, 65), (770, 45)):                                    # title, then subheader
            on = [self.text(out, t, y, sub) for t in (0, 1.5, 2.7, 3.05, 3.2)]
            self.assertTrue(all(on[:4]) and not on[4], on)
        self.assertEqual([self.text(out, t, 648, 40) for t in (0, 2.7, 3.2)], [False] * 3)               # nothing above the title
        media.save(Path(f"{out}.words.json"), {**heard, "titles": {**heard["titles"], "subheader": Lives.TEXT["question"]}})
        self.assertEqual(failing({}), {"live"})                                  # nobody asked anything
        for wrong in ({"until": 2.6}, {"subheader": ""}, {"from": 0.5}):
            media.save(Path(f"{out}.words.json"), {**heard, "titles": {**heard["titles"], **wrong}})
            self.assertEqual(failing({}), {"titles"})
        media.save(Path(f"{out}.words.json"), heard)
        hard = [{**edit["shots"][0], "join_to_next": "cut"}, edit["shots"][1]]
        self.assertEqual(failing({"shots": hard}), {"opener_fade"})
        self.assertEqual(failing({"sets": [{"start": 3, "end": 8}]}), {"set_unbroken"})
        self.assertEqual(failing({}, sha=sha("other")), {"hash"})
        self.assertIn("whole_sentences", failing({"sound": [{"start": 0.8, "end": 1.95, "at": 0}]}))

        old = self.dir / "full.mp4"                                              # the color range that did not play
        subprocess.run([FFMPEG, "-loglevel", "error", "-i", out, "-vf", "scale=in_range=tv:out_range=pc,format=yuvj420p", "-c:a", "copy", old], check=True)
        words = json.loads(Path(f"{out}.words.json").read_text())
        media.save(Path(f"{old}.words.json"), {**words, "sha256": media.sha256(old)})
        bad = clip.checks(m, old, edit, COPY, media.sha256(old))["checks"]
        self.assertFalse(bad["format"]["ok"], bad["format"])
        with open(out, "ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(ValueError, "changed after"):
            clip.heard(out)

    def test_dates_are_drawn_with_their_shots_and_checked(self):
        if not (media.ROOT / "render/node_modules").exists():
            self.skipTest("the renderer is not installed")
        self.comparison()
        photo = Path(temp.name) / "photo.mov"                                    # it comes in as a video that doesn't move
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-ss", "2", "-i", films["pose"], "-frames:v", "1", f"{photo}.jpg"], check=True)
        subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-loop", "1", "-framerate", "30", "-i", f"{photo}.jpg", "-t", "10", "-pix_fmt", "yuv420p", "-c:v", "libx264",
                        "-movflags", "use_metadata_tags", "-metadata", "com.apple.quicktime.creationdate=2024-12-06T17:02:33-0500", photo], check=True)
        self.sources["4"] = {"path": str(photo), "sha256": media.sha256(photo), "origin": {}}
        self.rows[0]["details"]["photo"] = True
        self.card(type="first_vs_latest", footage=self.rows)
        media.save(self.dir / "opening.json", {k: {"said": "", "shown": ""} for k in editor_tools.OPENING})
        e = editor_tools.Editor(self.dir)
        with mock.patch.object(media, "words", side_effect=lambda sound, offset=0.0, model=None: [[w[0] - 0.8, w[1] - 0.8, *w[2:]] for w in WORDS]
                               + [[w[0] + d, w[1] + d, *w[2:]] for d in (6.1, 9.7) for w in WORDS[:4]]):
            self.assertIn("left Dec 6, 2024 9 cm from 8.6 to 13.1 s", e.draft(self.shots, self.voice, []))
            e.finish(1, "First and latest", "Same loaf", [{"from": 0, "to": 13, "what": "all", "point_lands_without_it": "no"}], 1, title_top=300)
        out, edit = self.dir / "final-1.mp4", json.loads((self.dir / "edit.json").read_text())
        light = lambda t, x, y: max(subprocess.run([FFMPEG, "-loglevel", "error", "-ss", str(t), "-i", out, "-frames:v", "1", "-vf", f"crop=80:20:{x}:{y},format=gray",
                                                    "-f", "rawvideo", "-"], check=True, capture_output=True).stdout)
        self.assertEqual([self.text(out, t, 300, 65) for t in (0.1, 2.4)], [True, True])                    # the title, until the first compared shot
        self.assertTrue(light(3.5, 500, 330) > 200 and light(3.5, 500, 270) < 30 and light(3.5, 500, 700) > 30 and light(3.5, 500, 1700) < 30)
        for x in (100, 700):                                                          # both stand between black, dates above them
            self.assertEqual([light(10, x, y) > 30 for y in (500, 1000, 1412)], [False, True, False])
        for x in (230, 780):
            self.assertGreater(light(10, x, 545), 200)
        part = lambda t, x, wide: subprocess.run([FFMPEG, "-loglevel", "error", "-ss", str(t), "-i", out, "-frames:v", "1", "-vf",
            f"crop={wide}:740:{x}:650,scale=100:74,format=gray", "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
        moved = lambda a, b, x, wide: sum(abs(p - q) > 40 for p, q in zip(part(a, x, wide), part(b, x, wide)))
        self.assertTrue(all(n > 20 for n in (moved(9.5, 11, 10, 510), moved(9.5, 11, 556, 510), moved(3, 5, 10, 1060))))        # the photo too, by its slow zoom
        failing = lambda: {k: v["detail"] for k, v in clip.checks(self.m, out, edit, COPY, edit["sha256"])["checks"].items() if not v["ok"]}
        self.assertEqual(failing(), {})
        heard = json.loads(Path(f"{out}.words.json").read_text())
        heard["dates"][0]["text"] = "Dec 1, 2026"
        media.save(Path(f"{out}.words.json"), heard)
        self.assertEqual(set(failing()), {"dates"})


if __name__ == "__main__":
    unittest.main()
