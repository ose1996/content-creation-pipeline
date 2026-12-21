"""OF-011 source review on synthetic inputs modeled on the pilot. Every file lives in a temporary root."""
import copy
import fcntl
import json
import os
import select
import time
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import auto_recheck
import footage
import profiles
import source_review as review

SHA = "a" * 64
OSEFIT = profiles.osefit(source_review={"min_standalone_reps": 5})


def say(*timed):
    """Each word lasts 0.25 s from its start. An optional third item adds fields such as confidence."""
    return [dict(w=item[0], start=item[1], end=round(item[1] + 0.25, 3), **(item[2] if len(item) > 2 else {}))
            for item in timed]


def snapshot():
    def lift(cid, n, a, b, **more):
        return dict(id=cid, kind="Lift", set=n, start=a, end=b, **more)

    def checked(n, reps, setup, ends, end_at, exercise):
        return dict(n=n, reps=reps, setup_at=setup, rep_ends=ends, end_at=end_at, continuous=True,
                    in_frame=True, exercise=exercise)

    def seen(a, b):
        return dict(range=[a, b], ok=True, media=SHA)

    sets = {"0": checked(1, 6, 11, [13, 15, 17, 19, 20.5, 21.5], 24, "pull-up"),
            "1": checked(2, 7, 30.5, [32, 34, 36, 38, 40, 42, 43.5], 44, "smith squat"),
            "2": checked(3, 3, 104.5, [106, 108, 110], 112, "split squat"),
            "3": checked(4, 4, 120.5, [122, 124, 126, 128], 129, "lateral raise"),
            "4": checked(5, 5, 140.5, [142, 143, 144, 145, 146], 147, "bench press"),
            "5": checked(6, 6, 160.5, [162, 163, 164, 165, 166, 167], 168, "cable row")}
    attempts = [dict(at=t, status="completed", by="frame review") for t in (13, 15, 17, 19, 20.5, 21.5)]
    attempts.append(dict(at=23, status="disputed", by="frame review: chin below bar"))
    candidates = [
        lift("pullup", 1, 10, 22, ranking=1, references=[dict(start=11, end=24, by="reviewer notes")],
             counts=[dict(value=7, by="model"), dict(value=6, by="reviewer notes")], attempts=attempts,
             release_at=24.5, settle_at=25),
        lift("smith", 2, 30, 42, ranking=2, rack_at=45, settle_at=46),
        dict(id="hammer", kind="Insight", start=50, end=58, ranking=3, seen=seen(50, 58),
             speakers=[dict(range=[50, 58], role="creator")]),
        dict(id="cardio", kind="Q&A", start=70, end=74, ranking=4, seen=seen(70, 74),
             speakers=[dict(range=[70, 80], role="creator")]),
        dict(id="squat-talk", kind="Insight", start=100, end=110, ranking=5, seen=seen(100, 110),
             links=[dict(id="squat-broll", sid="live-2", source_hash="b" * 64, role="supporting"),
                    dict(id="squat-set", role="supporting")]),
        lift("squat-set", 3, 104, 113, role="supporting", unusable="lens fogged", links=[dict(id="squat-talk")]),
        lift("lateral", 4, 120, 130),
        lift("bench", 5, 140, 148),
        lift("row", 6, 160, 169),
    ]
    banked = [dict(id="old-bank", kind="Insight", start=180, end=190, reason="prior use")]
    words = say(("Hammah", 50.2, dict(confidence=0.2)), ("[inaudible]", 50.8), ("curls", 51.5), ("build", 52),
                ("your", 52.5), ("brachialis.", 53),
                ("Someone", 70), ("asked", 70.4), ("how", 70.8), ("much", 71.1), ("cardio", 71.4),
                ("should", 71.8), ("I", 72.1), ("do?", 72.4),
                ("Two", 73), ("sessions", 73.3), ("a", 73.6), ("week.", 73.9), ("Keep", 74.5), ("them", 74.8),
                ("easy,", 75.1), ("about", 75.5), ("thirty", 75.9), ("minutes,", 76.3), ("then", 76.8),
                ("lift.", 77.1), ("Recovery", 77.8), ("matters.", 78.75), ("Okay.", 83),
                ("Split", 101), ("squats", 101.5), ("load", 102), ("the", 102.5), ("front", 103), ("leg.", 103.5))
    publications = dict(complete=False, records=[
        dict(id="p1", status="published", platform="tiktok", date="2026-11-02", url="https://example.invalid/p1",
             segments=[dict(source_hash=SHA, range=[33, 38], at=0), dict(source_hash="c" * 64, range=[5, 9], at=5),
                       dict(source_hash=SHA, range=[40, 41], at=9)]),
        dict(id="p2", status="unpublished", segments=[dict(source_hash=SHA, range=[75, 77])]),
        dict(id="p3", status="published", platform="instagram", date="2026-10-01",
             segments=[dict(source_hash=SHA, range=[52, 53])])])
    return dict(source_review=True, access="private", max_bytes=50_000_000, source_hash=SHA,
                policy="p1", analyzer="a1", profile=OSEFIT, batch_limit=5, publications=publications,
                live=dict(sid="synthetic", duration_s=200, sets=sets, candidates=candidates, banked=banked),
                manifest=dict(source_id="synthetic", duration_s=200, transcript=dict(words=words)))


def analyze(bundle, records=()):
    return {m["id"]: m for m in review.analyze(bundle, SHA, list(records), tools="fixture")}


def codes(moment):
    return [r["code"] for r in moment["reasons"]]


class Analysis(unittest.TestCase):
    def setUp(self):
        self.bundle = snapshot()
        self.m = analyze(self.bundle)

    def test_disputed_pullup_keeps_conflicts_and_never_invents_a_count(self):
        m = self.m["pullup"]
        self.assertEqual([p["range"] for p in m["proposals"]], [[10, 22], [11, 24]])
        self.assertEqual(m["range"]["status"], "provisional")
        self.assertEqual(m["range"]["value"], [10, 25])
        self.assertIn("Unresolved: proposed ranges conflict", m["flags"])
        c = m["counts"]
        self.assertEqual(c["completed"], 6)
        self.assertEqual([a["at"] for a in c["disputed"]], [23])
        self.assertEqual([r["value"] for r in c["reported"]], [6, 7, 6])
        self.assertTrue(c["status"].startswith("unresolved"))
        names = [x["name"] for x in m["markers"]]
        self.assertEqual(names, ["setup", "first_rep", "last_attempt", "release", "settle"])
        excerpt = dict(m["excerpt"])
        self.assertRegex(excerpt.pop("key"), r"^[0-9a-f]{64}$")   # cache key: binds the current evidence
        self.assertEqual(excerpt, dict(start=7, end=28, before=3, after=3, proposed=[3, 18]))
        self.assertEqual(next(x for x in m["markers"] if x["name"] == "last_attempt")["excerpt"], 16)
        with self.assertRaisesRegex(ValueError, "cut"):
            review.decide(list(self.m.values()), [], dict(type="confirm", moment="pullup", range=[10, 22],
                                                         reviewer="dot"), 200)
        first = review.decide(list(self.m.values()), [], dict(type="confirm", moment="pullup", range=[10, 25],
                                                             reviewer="dot"), 200)
        after = analyze(self.bundle, [first])["pullup"]
        self.assertEqual(after["range"], dict(status="confirmed", value=[10, 25], version=1, by="dot", at=first["at"]))
        self.assertNotIn("Unresolved: proposed ranges conflict", after["flags"])
        # A local correction is versioned and invalidates the confirmation made on the old markers.
        fix = review.decide(list(analyze(self.bundle, [first]).values()), [first],
                            dict(type="correct", moment="pullup", field="attempt:6", value="completed",
                                 reviewer="dot"), 200)
        corrected = analyze(self.bundle, [first, fix])["pullup"]
        self.assertEqual(corrected["counts"]["completed"], 7)
        self.assertEqual(corrected["counts"]["attempts"][6]["by"], "corrected v1")
        self.assertEqual(corrected["range"]["status"], "provisional")
        self.assertTrue(any("Confirmation v1 is stale" in f for f in corrected["flags"]))

    def test_smith_keeps_all_seven_reps_and_the_rack(self):
        m = self.m["smith"]
        self.assertEqual(m["counts"]["completed"], 7)
        self.assertEqual(m["counts"]["status"], "consistent")
        self.assertEqual(m["range"]["value"], [30, 46])
        self.assertIn(45, [x["source"] for x in m["markers"] if x["name"] == "rack"])
        self.assertTrue(any("through release and settle" in f for f in m["flags"]))
        moved = review.decide(list(self.m.values()), [], dict(type="correct", moment="smith",
                                                              field="marker:rack", value="47", reviewer="dot"), 200)
        self.assertEqual(analyze(self.bundle, [moved])["smith"]["range"]["value"], [30, 47])

    def test_garbled_opener_stays_uncertain_after_verification(self):
        m = self.m["hammer"]
        words = m["transcript"]["words"]
        self.assertTrue(words[0]["uncertain"] and words[0]["w"] == "Hammah")
        self.assertTrue(words[1]["inaudible"] and "w" not in words[1])
        self.assertEqual({w["role"] for w in words}, {"creator"})
        self.assertEqual(m["transcript"]["label"], "machine transcript, not verified against audio")
        record = review.decide(list(self.m.values()), [], dict(
            type="verify", moment="hammer", reviewer="dot", revision=m["revision"],
            interval=[m["excerpt"]["start"], m["excerpt"]["end"]]), 200)
        label = analyze(self.bundle, [record])["hammer"]["transcript"]["label"]
        self.assertIn("uncertain or withheld spans remain", label)
        self.assertNotIn("exact", label)

    def test_cardio_answer_recovered_beyond_short_detection_without_rep_rules(self):
        m = self.m["cardio"]
        self.assertEqual(m["range"]["value"], [70, 79])
        self.assertTrue(any("complete answer" in f for f in m["flags"]))
        self.assertIsNone(m["counts"])
        self.assertFalse(any("minimum" in f or "Rep" in f for f in m["flags"]))
        self.assertEqual([(x["name"], x["source"]) for x in m["markers"]], [("question", 70), ("answer", 73)])
        self.assertIn("unpublished edit", [x["kind"] for x in m["history"]["matches"]])

    def test_split_squat_sessions_and_independent_reasons(self):
        talk, footage_ = self.m["squat-talk"], self.m["squat-set"]
        other = next(link for link in talk["links"] if link["id"] == "squat-broll")
        self.assertEqual(other["session"], "different session")
        self.assertEqual(talk["excerpt"]["end"], 113)  # the other session's footage is never merged in
        self.assertIn("linked_overlap", codes(talk))
        self.assertTrue({"batch_deferred", "linked_overlap", "unusable_source"} <= set(codes(footage_)))
        self.assertFalse(any("minimum" in f for f in footage_["flags"]))
        self.assertEqual(self.m["old-bank"]["reasons"][0], dict(code="banked", evidence=dict(reason="prior use")))

    def test_sixth_deferred_set_is_searchable_and_minimum_is_profile_only(self):
        row = self.m["row"]
        self.assertEqual(row["playback"]["status"], "deferred")
        found = review.search(dict(moments=list(self.m.values())), "deferred cable row")
        self.assertEqual([x["id"] for x in found], ["row"])
        self.assertIn("batch_deferred", [r["code"] for r in found[0]["reasons"]])
        self.assertTrue(any("below this profile's minimum: 4" in f for f in self.m["lateral"]["flags"]))
        del self.bundle["profile"]
        self.assertFalse(any("minimum" in f for f in analyze(self.bundle)["lateral"]["flags"]))

    def test_publication_history(self):
        smith = self.m["smith"]["history"]
        self.assertEqual([(x["kind"], x["interval"], x.get("post_interval")) for x in smith["matches"]],
                         [("partial reuse", [33, 38], [0, 5]), ("partial reuse", [40, 41], [9, 10])])
        self.assertEqual(smith["matches"][0]["url"], "https://example.invalid/p1")
        self.assertEqual(self.m["hammer"]["history"]["matches"][0]["kind"], "unverified record")
        self.assertTrue(self.m["bench"]["history"]["freshness"].startswith("unknown"))
        self.bundle["publications"]["complete"] = True
        self.assertTrue(analyze(self.bundle)["bench"]["history"]["freshness"].startswith("no matching"))
        self.assertIn("candidate overlap", [x["kind"] for x in self.m["squat-talk"]["history"]["matches"]])

    def test_privacy_never_blocks_either_margin(self):
        """OF-013: known private chat, possible text and sensitive audio change nothing, core or margins."""
        cases = [("advisory", [dict(start=46.5, end=47.5, automatic=dict(signals=dict(privacy="possible_text")))],
                  "smith"),
                 ("sensitive_audio", [[8, 9]], "pullup"),
                 ("sensitive_audio", [[112, 113]], "squat-talk")]
        for field, value, mid in cases:
            bundle = snapshot()
            bundle[field] = value
            self.assertEqual(analyze(bundle), self.m, field)
            m = analyze(bundle)[mid]
            self.assertEqual(m["playback"], dict(status="pending", reasons=[]))
            self.assertFalse(any(w.get("withheld") for w in m["transcript"]["words"]))

    def test_stale_inputs_and_missing_audio(self):
        record = review.decide(list(self.m.values()), [], dict(type="confirm", moment="smith", range=[30, 46],
                                                               reviewer="dot"), 200)
        self.assertEqual(analyze(self.bundle, [record])["smith"]["range"]["status"], "confirmed")
        for change in ("policy", "transcript", "tools"):
            bundle = snapshot()
            if change == "policy":
                bundle["policy"] = "p2"
            elif change == "transcript":
                bundle["manifest"]["transcript"]["words"][2]["w"] = "curl"
            m = (review.analyze(bundle, SHA, [record], tools="newer") if change == "tools"
                 else review.analyze(bundle, SHA, [record], tools="fixture"))
            smith = next(x for x in m if x["id"] == "smith")
            self.assertEqual(smith["range"]["status"], "provisional", change)
            self.assertTrue(any("stale" in f for f in smith["flags"]))
        self.bundle["manifest"]["has_audio"] = False
        silent = analyze(self.bundle)
        self.assertIn("Recording has no audio track. The excerpt carries silence", silent["cardio"]["flags"])
        self.assertIn("unusable_source", codes(silent["cardio"]))
        self.assertNotIn("unusable_source", codes(silent["smith"]))

    def test_opt_in_and_access(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        source = Path(temp.name) / "x.mp4"
        source.write_bytes(b"x")
        for change in (dict(source_review=None), dict(access="public")):
            with self.assertRaises(PermissionError):
                review.check_source(dict(self.bundle, **change), source)
        with self.assertRaisesRegex(ValueError, "does not match"):
            review.check_source(self.bundle, source)


def ffmpeg():
    for candidate in (os.environ.get("FIXTURE_FFMPEG"), footage.autoedit.FFMPEG, auto_recheck.installed_ffmpeg()):
        if candidate and Path(candidate).is_file():
            return Path(candidate).resolve()
    return None


@unittest.skipUnless(ffmpeg(), "FFmpeg with lavfi is required for the media test")
class Media(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ffmpeg = ffmpeg()
        for mock in (patch.object(review, "ROOT", self.root), patch.object(footage, "ROOT", self.root),
                     patch.object(footage.autoedit, "FFMPEG", self.ffmpeg)):
            mock.start()
            self.addCleanup(mock.stop)
        self.source = self.root / "synthetic.mp4"
        # A white flash and a beep start together at 12 s; a second beep at 16 s.
        with footage.render_lock(self.root / "workspace"):
            subprocess.run([self.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                            "color=c=black:s=160x120:r=30:d=30,drawbox=x=0:y=0:w=iw:h=ih:color=white:t=fill:"
                            "enable='between(t,12,12.3)'", "-f", "lavfi", "-i",
                            "aevalsrc='0.5*sin(2*PI*440*t)*(between(t,12,12.3)+between(t,16,16.4))':s=48000:d=30",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", self.source],
                           check=True)
        sha = footage.autoedit.file_sha256(self.source)
        sets = {"0": dict(n=1, reps=3, setup_at=10.5, rep_ends=[12, 14, 16], end_at=17, continuous=True, in_frame=True)}
        self.bundle = dict(source_review=True, access="private", max_bytes=20_000_000, source_hash=sha,
                           policy="p1", analyzer="a1",
                           live=dict(sid="media", duration_s=30, sets=sets,
                                     candidates=[dict(id="lift", kind="Lift", set=1, start=10, end=18)]),
                           manifest=dict(source_id="media", duration_s=30, transcript=dict(words=[])))
        self.folder = self.root / "workspace/example/data/source-review"

    def run_review(self, **kw):
        return review.run(self.bundle, self.source, "example", **kw)

    def test_excerpt_seek_sync_and_recovery(self):
        first = self.run_review()
        lift = first["moments"][0]
        self.assertEqual(lift["playback"]["status"], "ready", lift["playback"])
        self.assertEqual(lift["excerpt"]["start"], 7)
        self.assertEqual(lift["playback"]["checks"]["sync"], "verified")
        clip = self.folder / lift["playback"]["file"]
        self.assertEqual(oct(clip.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(self.folder.stat().st_mode & 0o777), "0o700")
        marker = next(m for m in lift["markers"] if m["name"] == "first_rep")
        self.assertEqual(marker["excerpt"], 5)
        # Seek accuracy: the beep at the marker is at the marker's excerpt time.
        audio = review.media.frame_probe.probe(clip, 0, 14, self.ffmpeg)["audio"]
        self.assertAlmostEqual(audio[0][0], marker["excerpt"], delta=0.15)
        # Audio sync: the flash starts with the beep.
        log = subprocess.run([self.ffmpeg, "-hide_banner", "-i", clip, "-vf", "blackdetect=d=0.03:pix_th=0.1",
                              "-an", "-f", "null", "-"], capture_output=True, text=True).stderr
        flash = float(re.findall(r"black_end:([\d.]+)", log)[0])
        self.assertAlmostEqual(flash, audio[0][0], delta=0.1)
        page = (self.folder / "review.html").read_text()
        self.assertIn('data-seek="5.0"', page)
        self.assertIn("script-src 'sha256-", page)
        self.assertNotRegex(page, r'src="https?:')

        with patch.object(footage, "encode_clip", side_effect=AssertionError):
            self.assertEqual(self.run_review()["moments"][0]["playback"]["file"], clip.name)
            clip.chmod(0)
            blocked = self.run_review()["moments"][0]["playback"]
            clip.chmod(0o600)
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("inaccessible", blocked["reasons"][0])
            original = clip.read_bytes()
            clip.write_bytes(b"changed")
            self.assertIn("changed", self.run_review()["moments"][0]["playback"]["reasons"][0])
            clip.write_bytes(original)
            clip.chmod(0o600)

        self.bundle["sensitive_audio"] = [[19, 20]]   # OF-013: ignored, the same checked excerpt plays
        with patch.object(footage, "encode_clip", side_effect=AssertionError):
            ignored = self.run_review()["moments"][0]["playback"]
        self.assertEqual((ignored["status"], ignored["file"]), ("ready", clip.name))
        del self.bundle["sensitive_audio"]

        # Interrupted write: everything stops until reconciled; reconciliation removes only the pending file.
        pending = self.folder / "report.json.pending"
        pending.write_bytes(b"partial")
        with self.assertRaisesRegex(ValueError, "Interrupted"):
            self.run_review()
        recovered = self.run_review(reconciling=True)
        self.assertEqual(recovered["removed"], ["report.json.pending"])
        self.assertEqual(recovered["moments"][0]["playback"]["file"], clip.name)

        # A stale revision gets a new excerpt; the old one is listed and kept until explicitly pruned.
        self.bundle["live"]["candidates"][0]["end"] = 19
        revised = self.run_review()
        self.assertNotEqual(revised["moments"][0]["playback"]["file"], clip.name)
        self.assertIn(clip.name, revised["stale_files"])
        self.assertFalse(self.run_review(prune_stale=True)["stale_files"])
        self.assertFalse(clip.exists())

    def test_storage_is_owner_only_and_capped(self):
        # A cap too small for the excerpt blocks playback and leaves no partial file.
        cap = self.bundle["max_bytes"]
        self.bundle["max_bytes"] = 265_000
        small = self.run_review()["moments"][0]["playback"]
        self.assertEqual(small["status"], "blocked")
        self.assertIn("storage", small["reasons"][0].lower())
        self.assertFalse(list(self.folder.glob("*.pending*")))
        self.assertFalse(list(self.folder.glob("excerpt-*")))
        self.bundle["max_bytes"] = cap
        self.folder.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.run_review()
        self.folder.chmod(0o700)
        del self.bundle["source_review"]
        with self.assertRaises(PermissionError):
            self.run_review()


# ---------------------------------------------------------------- regressions for review of 3e64e23

class ReviewFixes(unittest.TestCase):
    def test_malformed_legacy_privacy_inputs_are_ignored_not_fatal(self):
        """OF-013: privacy-only inputs no longer stop a run, however they are written."""
        base = analyze(snapshot())
        breaks = [
            lambda b: b.update(privacy_checks=[dict(range=[5, "x"], media=SHA, private_chat=True)]),
            lambda b: b.update(privacy_checks=[dict(range=[5, 6], media=SHA, private_chat="no")]),
            lambda b: b.update(privacy_checks=[dict(range=[5, 6], media="not-a-hash", private_chat=True)]),
            lambda b: b.update(privacy_checks=[dict(range=[5, 260], media="b" * 64, private_chat=True)]),
            lambda b: b.update(privacy_checks={"range": [0, 200]}),
            lambda b: b.update(sensitive_audio=[[5]]),
            lambda b: b.update(advisory=[dict(start=None, end=5, automatic=dict(signals=dict(privacy="possible_text")))]),
            lambda b: b.update(advisory=[dict(start=1, end=5, automatic="possible_text")]),
        ]
        for n, mutate in enumerate(breaks):
            bundle = snapshot()
            mutate(bundle)
            self.assertEqual(analyze(bundle), base, n)

    def test_excerpt_key_binds_current_evidence(self):
        def keys(bundle, **kw):
            return {m["id"]: (m["excerpt"]["key"], m["revision"])
                    for m in review.analyze(bundle, SHA, [], tools="fixture", **kw)}

        base = keys(snapshot())
        cleared = snapshot()   # OF-013: privacy records are not evidence and never change a key
        cleared["privacy_checks"] = [dict(range=[8, 9], media=SHA, private_chat=True, sensitive_audio=True)]
        self.assertEqual(keys(cleared), base)
        changed = snapshot()
        changed["live"]["candidates"][0]["counts"].append(dict(value=8, by="later note"))
        self.assertNotEqual(keys(changed)["pullup"][0], base["pullup"][0])
        self.assertNotEqual(keys(snapshot(), mtools="other")["bench"][0], base["bench"][0])

    def test_verification_requires_displayed_revision_interval_words_and_audio(self):
        bundle = snapshot()
        moments = review.analyze(bundle, SHA, [], tools="fixture")
        m = next(x for x in moments if x["id"] == "hammer")
        good = dict(type="verify", moment="hammer", reviewer="dot", revision=m["revision"],
                    interval=[m["excerpt"]["start"], m["excerpt"]["end"]])
        for change, message in ((dict(revision="0" * 24), "Stale or unknown revision"), (dict(revision=None), "Stale"),
                                (dict(interval=[47.5, 61]), "exactly the displayed"), (dict(interval=None), "exactly")):
            with self.assertRaisesRegex(ValueError, message):
                review.decide(moments, [], dict(good, **change), 200)
        smith = next(x for x in moments if x["id"] == "smith")
        with self.assertRaisesRegex(ValueError, "Empty transcript"):
            review.decide(moments, [], dict(good, moment="smith", revision=smith["revision"],
                                            interval=[smith["excerpt"]["start"], smith["excerpt"]["end"]]), 200)
        with self.assertRaisesRegex(ValueError, "deferred"):
            review.decide(moments, [], dict(good, moment="bench"), 200)
        record = review.decide(moments, [], good, 200)
        self.assertEqual(record["interval"], [47, 61])
        verified = {x["id"]: x for x in review.analyze(bundle, SHA, [record], tools="fixture")}
        self.assertIn("verified against audio v1", verified["hammer"]["transcript"]["label"])
        legacy = {k: v for k, v in record.items() if k not in ("revision", "interval")}
        self.assertTrue(analyze(bundle, [legacy])["hammer"]["transcript"]["label"].startswith("machine"))
        bundle["manifest"]["transcript"]["words"][2]["w"] = "curl"
        stale = analyze(bundle, [record])["hammer"]
        self.assertNotEqual(stale["revision"], m["revision"])
        self.assertTrue(stale["transcript"]["label"].startswith("machine"))
        silent = snapshot()
        silent["manifest"]["has_audio"] = False
        quiet = review.analyze(silent, SHA, [], tools="fixture")
        q = next(x for x in quiet if x["id"] == "hammer")
        with self.assertRaisesRegex(ValueError, "silent"):
            review.decide(quiet, [], dict(good, revision=q["revision"]), 200)

    def test_page_shows_every_word_time_and_mapped_post_interval(self):
        bundle = snapshot()
        bundle["sensitive_audio"] = [[50, 54]]   # OF-013: ignored, hammer's words stay shown
        bundle["live"]["candidates"][4]["end"] = 230   # squat-talk: an excerpt over 120 s is held, words withheld
        bundle["live"]["duration_s"] = bundle["manifest"]["duration_s"] = 250
        moments = review.analyze(bundle, SHA, [], tools="fixture")
        text = review.page(dict(sid="synthetic", command="cmd", moments=moments)).decode()
        for m in moments:
            for w in m["transcript"]["words"]:
                self.assertIn(f"<td>{review._clock(w['start'])}–{review._clock(w['end'])}</td>", text)
        self.assertIn("<td>0:50.20–0:50.45</td><td>0:03.20–0:03.45</td>", text)       # garbled opener
        self.assertIn("<td>0:50.80–0:51.05</td><td>0:03.80–0:04.05</td><td><span class=\"inaudible\">", text)
        self.assertIn("<td>0:51.50–0:51.75</td><td>0:04.50–0:04.75</td><td><span>curls</span>", text)
        self.assertIn("<td>1:41.00–1:41.25</td><td>0:04.00–0:04.25</td><td><span class=\"withheld\">", text)
        talk = next(m for m in moments if m["id"] == "squat-talk")
        self.assertTrue(all(w.get("withheld") and "w" not in w for w in talk["transcript"]["words"]))
        squat_set = next(m for m in moments if m["id"] == "squat-set")   # its margin is not held by privacy
        self.assertIn("Split", [w.get("w") for w in squat_set["transcript"]["words"]])
        self.assertIn("source 0:33.00–0:38.00 · post 0:00.00–0:05.00 · tiktok", text)
        self.assertIn("source 0:40.00–0:41.00 · post 0:09.00–0:10.00 · tiktok", text)
        hammer = next(m for m in moments if m["id"] == "hammer")
        self.assertIn(f"--verify-transcript hammer {hammer['revision']} 47.0 61.0", text)


def chrome():
    path = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    return path if path.is_file() else None


class Browser:
    """Headless Chrome over a CDP pipe: no debugging port, a throwaway profile, sandbox on, network blackholed."""

    def __init__(self, profile):
        to_chrome, self.writer = os.pipe()
        self.reader, from_chrome = os.pipe()
        # Close-on-exec copies above fd 10; only the child's fds 3 and 4 (CDP pipe convention) reach Chrome.
        high_in = fcntl.fcntl(to_chrome, fcntl.F_DUPFD_CLOEXEC, 10)
        high_out = fcntl.fcntl(from_chrome, fcntl.F_DUPFD_CLOEXEC, 10)

        def fds():
            os.dup2(high_in, 3)
            os.dup2(high_out, 4)

        args = [chrome(), "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={profile}",
                "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                "--disable-component-update", "--disable-sync", "--disable-extensions", "--disable-default-apps",
                "--use-mock-keychain", "--password-store=basic", "--host-resolver-rules=MAP * ~NOTFOUND",
                "--proxy-server=http://127.0.0.1:9", "--autoplay-policy=no-user-gesture-required", "--mute-audio",
                "about:blank"]
        self.proc = subprocess.Popen(args, close_fds=False, preexec_fn=fds, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for fd in (high_in, high_out, to_chrome, from_chrome):
            os.close(fd)
        self.buffer, self.n, self.session = b"", 0, None
        target = self.call("Target.createTarget", url="about:blank")["targetId"]
        self.session = self.call("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]

    def call(self, method, **params):
        self.n += 1
        message = dict(id=self.n, method=method, params=params)
        if self.session:
            message["sessionId"] = self.session
        os.write(self.writer, json.dumps(message).encode() + b"\0")
        deadline = time.monotonic() + 30
        while True:
            while b"\0" in self.buffer:
                raw, self.buffer = self.buffer.split(b"\0", 1)
                reply = json.loads(raw)
                if reply.get("id") == self.n:
                    if "error" in reply:
                        raise AssertionError(reply["error"])
                    return reply["result"]
            if not select.select([self.reader], [], [], max(0, deadline - time.monotonic()))[0]:
                raise AssertionError(f"Chrome did not answer {method}")
            self.buffer += os.read(self.reader, 1 << 20)

    def js(self, expression):
        result = self.call("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in result:
            raise AssertionError(result["exceptionDetails"])
        return result["result"].get("value")

    def open(self, uri):
        """Navigate, then wait until the file page itself (not about:blank) has loaded."""
        self.call("Page.navigate", url=uri)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if self.js(f"location.href === {json.dumps(uri)} && document.readyState === 'complete'"):
                    return
            except AssertionError:
                pass   # the old document's context was replaced mid-call
            time.sleep(0.1)
        raise AssertionError("Page did not load")

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=20)
        os.close(self.writer)
        os.close(self.reader)


@unittest.skipUnless(ffmpeg(), "FFmpeg with lavfi is required for the media test")
class MediaFixes(unittest.TestCase):
    setUp = Media.setUp
    run_review = Media.run_review

    def mode(self, path):
        return stat_mode(path)

    def test_old_page_and_held_media_revoked_without_touching_unrelated_files(self):
        first = self.run_review()["moments"][0]
        clip, page = self.folder / first["playback"]["file"], self.folder / "review.html"
        unrelated = {self.folder / "unrelated.mp4": b"keep", self.folder / "notes.json": b"{}", self.root / "keep.mp4": b"x"}
        for path, data in unrelated.items():
            path.write_bytes(data)
            path.chmod(0o600)

        def held():
            self.assertFalse(page.exists())
            self.assertEqual(self.mode(clip), 0o200)
            self.assertFalse(os.access(clip, os.R_OK))

        # Malformed input: the old page goes and the excerpt is held before the snapshot is even read.
        self.bundle["manifest"]["has_audio"] = 0
        with self.assertRaisesRegex(ValueError, "has_audio"):
            self.run_review()
        held()
        del self.bundle["manifest"]["has_audio"]
        self.assertEqual(self.run_review()["moments"][0]["playback"]["file"], clip.name)
        self.assertEqual(self.mode(clip), 0o600)

        # OF-013: privacy records are ignored, malformed or not; the same excerpt stays playable.
        self.bundle["sensitive_audio"] = [[8, 9]]
        self.bundle["privacy_checks"] = [dict(range=[1, "x"], media=self.bundle["source_hash"], private_chat=True)]
        same = self.run_review()["moments"][0]
        self.assertEqual((same["playback"]["status"], same["playback"]["file"]), ("ready", clip.name))
        self.assertIn("<video", page.read_text())
        self.assertEqual(sorted(p.name for p in self.folder.glob("excerpt-*.mp4")), [clip.name])
        del self.bundle["sensitive_audio"], self.bundle["privacy_checks"]

        # A verification error on a new revision holds both the old and the failed excerpt.
        self.bundle["live"]["candidates"][0]["end"] = 19
        with patch.object(review.media.frame_probe, "probe", side_effect=ValueError("decode_failed")):
            failed = self.run_review()["moments"][0]["playback"]
        self.assertEqual(failed["status"], "blocked")
        self.assertIn("decode_failed", failed["reasons"][0])
        self.assertEqual(self.mode(clip), 0o200)
        self.assertEqual(sorted(p.name for p in self.folder.glob("excerpt-*")),
                         sorted([clip.name, clip.with_suffix(".json").name]))

        # Any failure after excerpts were re-opened holds them again and leaves no page.
        self.bundle["live"]["candidates"][0]["end"] = 18
        with patch.object(review, "page", side_effect=RuntimeError("page failed")):
            with self.assertRaises(RuntimeError):
                self.run_review()
        held()
        for path, data in unrelated.items():
            self.assertEqual((path.read_bytes(), self.mode(path)), (data, 0o600))

    def test_verification_needs_the_current_playable_audible_revision(self):
        self.bundle["manifest"]["transcript"]["words"] = [dict(w="Up.", start=12.0, end=12.25)]
        lift = self.run_review()["moments"][0]
        good = dict(type="verify", moment="lift", reviewer="dot", revision=lift["revision"],
                    interval=[lift["excerpt"]["start"], lift["excerpt"]["end"]])
        with self.assertRaisesRegex(ValueError, "exactly"):
            self.run_review(action=dict(good, interval=[7.5, 21]))
        done = self.run_review(action=good)["moments"][0]
        self.assertEqual(done["transcript"]["label"], "exact: verified against audio v1")
        self.assertEqual(done["playback"]["status"], "ready")
        self.bundle["policy"] = "p2"
        stale = self.run_review()["moments"][0]
        self.assertTrue(stale["transcript"]["label"].startswith("machine"))
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.run_review(action=good)
        self.bundle["policy"] = "p1"
        self.bundle["manifest"]["transcript"]["words"] = []
        empty = self.run_review()["moments"][0]
        with self.assertRaisesRegex(ValueError, "Empty transcript"):
            self.run_review(action=dict(good, revision=empty["revision"]))

        # A silent audio track plays but cannot verify words.
        with footage.render_lock(self.root / "workspace"):
            subprocess.run([self.ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=160x120:r=30:d=30",
                            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "30", "-c:v", "libx264",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", self.source], check=True)
        sha = footage.autoedit.file_sha256(self.source)
        self.bundle.update(source_hash=sha)
        self.bundle["manifest"]["transcript"]["words"] = [dict(w="Up.", start=12.0, end=12.25)]
        quiet = self.run_review()["moments"][0]
        self.assertEqual(quiet["playback"]["checks"]["sync"], "not measurable: no audible activity in the source interval")
        with self.assertRaisesRegex(ValueError, "no audible"):
            self.run_review(action=dict(good, revision=quiet["revision"]))
        self.assertEqual(self.mode(self.folder / quiet["playback"]["file"]), 0o200)

    @unittest.skipUnless(chrome(), "Google Chrome is required for the browser check")
    def test_chrome_plays_the_page_and_markers_seek_by_click_and_keyboard(self):
        lift = self.run_review()["moments"][0]
        self.assertEqual(lift["playback"]["status"], "ready")
        browser = Browser(self.root / "chrome-profile")
        self.addCleanup(browser.close)
        browser.open((self.folder / "review.html").as_uri())
        loaded = browser.js("""new Promise((ok, fail) => {
            const start = Date.now();
            (function wait() {
              const v = document.querySelector('video');
              if (v && v.readyState >= 1) return ok([v.duration, v.videoWidth, v.videoHeight]);
              if (v && v.error) return fail(new Error('media error ' + v.error.code));
              if (Date.now() - start > 10000) return fail(new Error('no metadata'));
              setTimeout(wait, 50);
            })();
          })""")
        self.assertAlmostEqual(loaded[0], 14, delta=0.1)
        self.assertEqual(loaded[1:], [160, 120])
        clicked = browser.js("""(async () => {
            const v = document.querySelector('video');
            const b = [...document.querySelectorAll('button[data-seek]')].find(x => x.textContent.startsWith('First Rep'));
            const seeked = new Promise(r => v.addEventListener('seeked', r, {once: true}));
            b.click(); await seeked;
            return [v.currentTime, document.querySelector('.clock').textContent];
          })()""")
        self.assertAlmostEqual(clicked[0], 5.0, delta=0.001)
        self.assertEqual(clicked[1], "Source 0:12.00 · Excerpt 0:05.00 · Proposed range")
        browser.js("""(() => {
            const v = document.querySelector('video');
            window.keyed = new Promise(r => v.addEventListener('seeked',
              () => r([v.currentTime, document.querySelector('.clock').textContent]), {once: true}));
            [...document.querySelectorAll('button[data-seek]')].find(x => x.textContent.startsWith('Last Attempt')).focus();
          })()""")
        for kind in ("keyDown", "keyUp"):
            browser.call("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13,
                         **({"text": "\r"} if kind == "keyDown" else {}))
        keyed = browser.js("window.keyed")
        self.assertAlmostEqual(keyed[0], 9.0, delta=0.001)
        self.assertEqual(keyed[1], "Source 0:16.00 · Excerpt 0:09.00 · Proposed range")
        played = browser.js("""(async () => {
            const v = document.querySelector('video');
            v.currentTime = 0.5;
            await new Promise(r => v.addEventListener('seeked', r, {once: true}));
            const context = document.querySelector('.clock').textContent;
            await v.play();
            await new Promise(r => setTimeout(r, 1500));
            v.pause();
            return [v.currentTime, v.webkitAudioDecodedByteCount, v.webkitVideoDecodedByteCount, v.error, context];
          })()""")
        self.assertGreater(played[0], 1.2)
        self.assertGreater(played[1], 0)
        self.assertGreater(played[2], 0)
        self.assertIsNone(played[3])
        self.assertEqual(played[4], "Source 0:07.50 · Excerpt 0:00.50 · Context (outside the proposed range)")


def stat_mode(path):
    return path.stat().st_mode & 0o777


# ---------------------------------------------------------------- regressions for review of 237e590

ENGINE = Path(__file__).resolve().parents[1] / "engine"
PARTS = ("workspace", "example", "data", "source-review")


class SecondReviewFixes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "repo"
        self.outside = self.base / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        mock = patch.object(review, "ROOT", self.root)
        mock.start()
        self.addCleanup(mock.stop)
        self.folder = self.root.joinpath(*PARTS)

    def published(self, folder):
        """What a previous successful run leaves: a page and a readable excerpt with its receipt."""
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        for name, data in (("review.html", b'<video src="excerpt-k.mp4">'), ("excerpt-k.mp4", b"media"),
                           ("excerpt-k.json", b"{}")):
            (folder / name).write_bytes(data)
            (folder / name).chmod(0o600)

    def untouched(self, folder):
        self.assertEqual((folder / "review.html").read_bytes(), b'<video src="excerpt-k.mp4">')
        self.assertEqual(stat_mode(folder / "excerpt-k.mp4"), 0o600)

    def test_cli_revokes_before_reading_the_snapshot_or_parsing_numbers(self):
        good, bad, recording = self.outside / "snapshot.json", self.outside / "bad.json", self.outside / "r.mp4"
        good.write_text("{}")
        bad.write_text("{not json")
        recording.write_bytes(b"x")
        code = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import source_review as r; "
                "r.ROOT = Path(sys.argv[2]); sys.argv = ['source_review.py'] + sys.argv[3:]; r.main()")
        cases = [([self.outside / "missing.json", recording], "FileNotFoundError"),
                 ([bad, recording], "JSONDecodeError"),
                 ([good, recording, "--confirm", "pullup", "ten", "25"], "could not convert"),
                 ([good, recording, "--verify-transcript", "hammer", "rev", "47", "x"], "could not convert")]
        for args, error in cases:
            self.published(self.folder)
            proc = subprocess.run([sys.executable, "-B", "-c", code, ENGINE, self.root, "example", *args],
                                  capture_output=True, text=True, timeout=120)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(error, proc.stderr)
            self.assertFalse((self.folder / "review.html").exists(), error)
            self.assertEqual(stat_mode(self.folder / "excerpt-k.mp4"), 0o200, error)
            self.assertEqual(((self.folder / "excerpt-k.json").read_bytes(), stat_mode(self.folder / "excerpt-k.json")),
                             (b"{}", 0o600))

    def test_flags_accept_only_real_booleans_and_privacy_flags_are_ignored(self):
        breaks = [(lambda b: b["manifest"].update(has_audio=0), "has_audio"),
                  (lambda b: b["manifest"]["transcript"]["words"][0].update(uncertain=1), "flags")]
        for mutate, message in breaks:
            bundle = snapshot()
            mutate(bundle)
            with self.assertRaisesRegex(ValueError, message):
                review.analyze(bundle, SHA, [], tools="fixture")
        base = analyze(snapshot())
        for mutate in (lambda b: b.update(privacy_checks=[dict(range=[8, 9], media=SHA, private_chat=1)]),
                       lambda b: b.update(privacy_checks=[dict(range=[8, 9], media=SHA, private_chat=True)]),
                       lambda b: b.update(privacy_checks=[dict(range=[8, 9], media=SHA, sensitive_audio=1)])):
            bundle = snapshot()
            mutate(bundle)
            self.assertEqual(analyze(bundle), base)

    def test_advisory_signals_are_ignored(self):
        full = dict(visibility="face_visible", framing="framed", focus="central_subject",
                    obstruction="landmarks_visible", speech="likely_speaking", role="talking_consistent")
        base = analyze(snapshot())
        for automatic in (dict(signals=dict(privacy="possible text")), dict(signals=dict(privacy=True)),
                          dict(status="weird"), dict(status="review"),
                          dict(status="review", signals=dict(full, privacy="possible_text")),
                          dict(status="review", priority="inspect_privacy", signals=full, issues=[])):
            bundle = snapshot()
            bundle["advisory"] = [dict(start=46.5, end=47.5, automatic=automatic)]
            self.assertEqual(analyze(bundle), base, automatic)

    def test_linked_ancestors_are_refused_before_anything_is_touched(self):
        for level in range(len(PARTS)):
            root = self.base / f"repo{level}"
            real = self.outside / f"real{level}"
            self.published(real.joinpath(*PARTS))
            root.joinpath(*PARTS[:level]).mkdir(parents=True, exist_ok=True)
            root.joinpath(*PARTS[:level + 1]).symlink_to(real.joinpath(*PARTS[:level + 1]), target_is_directory=True)
            with patch.object(review, "ROOT", root):
                with self.assertRaisesRegex(PermissionError, f"Link or non-directory .* at {PARTS[level]}"):
                    review.revoke("example")
                with self.assertRaises(PermissionError):
                    with review.private_store("example", 10_000):
                        self.fail("opened a linked store")
            self.untouched(real.joinpath(*PARTS))
        self.published(self.folder)
        self.root.joinpath(*PARTS[:3]).chmod(0o777)
        with self.assertRaisesRegex(PermissionError, "writable by others"):
            review.revoke("example")
        self.root.joinpath(*PARTS[:3]).chmod(0o755)
        self.untouched(self.folder)

    def test_linked_entries_are_never_followed_or_changed(self):
        self.published(self.folder)
        page, hard, soft = self.outside / "page.html", self.outside / "hard.mp4", self.outside / "soft.mp4"
        for path in (page, hard, soft):
            path.write_bytes(b"outside")
            path.chmod(0o600)
        (self.folder / "review.html").unlink()
        (self.folder / "review.html").symlink_to(page)
        os.link(hard, self.folder / "excerpt-h.mp4")
        (self.folder / "excerpt-s.mp4").symlink_to(soft)
        with self.assertRaisesRegex(PermissionError, "excerpt-h.mp4.*excerpt-s.mp4.*review.html"):
            review.revoke("example")
        self.assertEqual(stat_mode(self.folder / "excerpt-k.mp4"), 0o200)   # safe entries are still held
        self.assertTrue((self.folder / "review.html").is_symlink())
        for path in (page, hard, soft):
            self.assertEqual((path.read_bytes(), stat_mode(path)), (b"outside", 0o600))
        self.assertEqual(hard.stat().st_nlink, 2)
        with self.assertRaisesRegex(PermissionError, "Unsafe entry"):
            with review.private_store("example", 10_000):
                self.fail("opened a store with linked entries")

        # A checked excerpt reached through a link is never reused, even with a matching receipt.
        folder = self.outside / "media"
        folder.mkdir()
        target = self.outside / "checked.mp4"
        target.write_bytes(b"bytes")
        receipt = review.media._receipt("k", footage.autoedit.file_sha256(target), {})
        for make in (lambda p: p.symlink_to(target), lambda p: os.link(target, p)):
            (folder / "excerpt-k.json").write_bytes(receipt)
            make(folder / "excerpt-k.mp4")
            with self.assertRaisesRegex(review.media.Unplayable, "linked or not a plain"):
                review.media.reuse(folder, "k")
            (folder / "excerpt-k.mp4").unlink()


# ---------------------------------------------------------------- regression for review of 9b6f1fc

class ReadOnlyClipRevocation(unittest.TestCase):
    setUp = SecondReviewFixes.setUp

    def clips(self):
        self.folder.mkdir(parents=True)
        self.folder.chmod(0o700)
        for name, mode in (("review.html", 0o600), ("excerpt-a.mp4", 0o400), ("excerpt-b.mp4", 0o600)):
            (self.folder / name).write_bytes(b"x")
            (self.folder / name).chmod(mode)

    def test_owner_read_only_clip_and_second_clip_are_both_revoked(self):
        self.clips()
        review.revoke("example")
        self.assertFalse((self.folder / "review.html").exists())
        self.assertEqual([stat_mode(self.folder / n) for n in ("excerpt-a.mp4", "excerpt-b.mp4")], [0o200, 0o200])
        with review.private_store("example", 10_000) as store:
            review._grant(store, "b")   # a held 0200 clip is re-opened write-only
        self.assertEqual(stat_mode(self.folder / "excerpt-b.mp4"), 0o600)

    def test_one_failure_does_not_stop_the_rest_and_is_reported(self):
        self.clips()
        real = review.Store.chmod

        def chmod(store, name, mode):
            if name == "excerpt-a.mp4":
                raise PermissionError("simulated")
            return real(store, name, mode)

        with patch.object(review.Store, "chmod", chmod):
            with self.assertRaisesRegex(PermissionError, r"Could not revoke: \['excerpt-a.mp4: simulated'\]"):
                review.revoke("example")
        self.assertFalse((self.folder / "review.html").exists())
        self.assertEqual(stat_mode(self.folder / "excerpt-b.mp4"), 0o200)
        self.assertEqual(stat_mode(self.folder / "excerpt-a.mp4"), 0o400)


# ---------------------------------------------------------------- OF-013: no content privacy checks or holds

CHAT = "Private chat is readable on screen"
PARTS_OF_HAMMER = (("context before", [47.5, 48]), ("proposed range", [53, 53.5]), ("context after", [59.5, 60]))
LEGACY_CONCERNS = [
    dict(issues=["Sensitive audio"]), dict(reason="Possible on-screen text"), dict(issues=["possible_text"]),
    dict(why=["Text on screen is readable"]), dict(reason="private_chat"), dict(seen=dict(reason="Private-chat visible")),
    dict(acted=dict(why=["Sensitive-audio hold"])), dict(visual=dict(status="failed", reason="Readable text in frame")),
    dict(sensitive_audio=True), dict(seen=dict(private_chat=True)), dict(private_chat="no"), dict(reason=5),
    dict(automatic=dict(status="held", reason="possible_text")),
    dict(automatic=dict(status="review", signals=dict(privacy="possible_text"))),
]


class NoPrivacyGate(unittest.TestCase):
    def test_known_private_material_plays_in_the_core_and_both_margins(self):
        base = analyze(snapshot())
        for change in LEGACY_CONCERNS:
            for part, span in PARTS_OF_HAMMER:
                bundle = snapshot()
                bundle["advisory"] = [dict(dict(id="adv", start=span[0], end=span[1], issues=[],
                                                automatic=dict(status="held")), **change)]
                bundle["sensitive_audio"] = [span]
                bundle["privacy_checks"] = [dict(range=span, media=SHA, private_chat=True, sensitive_audio=True)]
                self.assertEqual(analyze(bundle), base, (change, part))
        hammer = base["hammer"]
        self.assertEqual(hammer["playback"], dict(status="pending", reasons=[]))
        self.assertIn("curls", [w.get("w") for w in hammer["transcript"]["words"]])
        self.assertFalse(any(w.get("withheld") for m in base.values() for w in m["transcript"]["words"]))
        # Transcript verification is still an explicit, separate human step on the displayed revision.
        record = review.decide(list(base.values()), [], dict(
            type="verify", moment="hammer", reviewer="dot", revision=hammer["revision"],
            interval=[hammer["excerpt"]["start"], hammer["excerpt"]["end"]]), 200)
        self.assertIn("verified against audio v1", analyze(snapshot(), [record])["hammer"]["transcript"]["label"])

    def test_old_privacy_bank_reason_is_history_not_a_hold_or_a_promotion(self):
        bundle = snapshot()
        bundle["live"]["banked"].append(dict(id="chat", kind="Insight", start=66, end=68, reason=CHAT))
        bundle["live"]["candidates"][2]["history"] = [dict(start=52, end=53, reason=CHAT)]
        bundle["live"]["candidates"][2]["acted"] = dict(result="blocked", why=["unrelated", CHAT])
        before = copy.deepcopy(bundle)
        moments = analyze(bundle)
        self.assertEqual(bundle, before)
        self.assertEqual(moments["cardio"]["playback"], dict(status="pending", reasons=[]))
        self.assertEqual(moments["hammer"]["playback"], dict(status="pending", reasons=[]))
        chat = moments["chat"]
        self.assertTrue(chat["banked"])
        self.assertIn(dict(code="banked", evidence=dict(reason=CHAT)), chat["reasons"])
        self.assertFalse(any("privacy" in r.lower() for m in moments.values() for r in m["playback"]["reasons"]))

    def test_only_nonprivacy_blockers_remain_and_withhold_words(self):
        long = snapshot()
        long["live"]["candidates"][2]["end"] = 190
        long["sensitive_audio"] = [[0, 200]]
        hammer = analyze(long)["hammer"]
        self.assertEqual(hammer["playback"]["status"], "blocked")
        self.assertEqual(len(hammer["playback"]["reasons"]), 1)
        self.assertIn("exceed", hammer["playback"]["reasons"][0])
        self.assertTrue(all(w.get("withheld") and "w" not in w for w in hammer["transcript"]["words"]))

    def test_page_has_no_privacy_warning(self):
        bundle = snapshot()
        bundle["sensitive_audio"] = [[8, 9]]
        moments = review.analyze(bundle, SHA, [], tools="fixture")
        text = review.page(dict(sid="synthetic", command="cmd", moments=moments)).decode()
        for phrase in ("Unverified", "class=unverified", "not cleared", "Playback blocked", "private chat"):
            self.assertNotIn(phrase, text)
        self.assertNotIn(".unverified{", review.TEMPLATE.read_text())
        self.assertFalse(any("warnings" in m["playback"] for m in moments))


@unittest.skipUnless(ffmpeg(), "FFmpeg with lavfi is required for the media test")
class PrivacyIgnoredPlayback(unittest.TestCase):
    setUp = Media.setUp
    run_review = Media.run_review

    def test_excerpt_plays_with_known_private_material_and_keeps_owner_only_storage(self):
        first = self.run_review()
        lift = first["moments"][0]
        self.assertEqual(lift["playback"]["status"], "ready", lift["playback"])
        self.assertNotIn("warnings", lift["playback"])
        self.assertEqual(first["metrics"]["playable"], 1)
        self.assertNotIn("unverified", first["metrics"])
        clip, page = self.folder / lift["playback"]["file"], self.folder / "review.html"
        self.assertEqual(stat_mode(clip), 0o600)
        self.assertEqual(stat_mode(self.folder), 0o700)
        concerns = [("sensitive_audio", [[19, 20]]),
                    ("advisory", [dict(id="old", start=8, end=9, issues=["Readable private chat reported."],
                                       automatic=dict(status="held"))]),
                    ("privacy_checks", [dict(range=[10, 18], media=self.bundle["source_hash"], private_chat=True)])]
        for field, value in concerns:
            self.bundle[field] = value
            with patch.object(footage, "encode_clip", side_effect=AssertionError):
                again = self.run_review()
            m = again["moments"][0]
            self.assertEqual((m["playback"]["status"], m["playback"]["file"]), ("ready", clip.name), field)
            self.assertEqual(stat_mode(clip), 0o600)
            text = page.read_text()
            self.assertIn("<video", text)
            self.assertNotIn("Unverified", text)
            del self.bundle[field]


if __name__ == "__main__":
    unittest.main()
