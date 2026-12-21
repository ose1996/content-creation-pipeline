"""OF-011 source review on synthetic inputs modeled on the pilot. Every file lives in a temporary root."""
import copy
import os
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
                privacy_checks=[dict(range=[0, 200], media=SHA, private_chat=False, sensitive_audio=False)],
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
        self.assertEqual(m["excerpt"], dict(start=7, end=28, before=3, after=3, proposed=[3, 18]))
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
        record = review.decide(list(self.m.values()), [], dict(type="verify", moment="hammer", reviewer="dot"), 200)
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

    def test_privacy_blocks_either_margin(self):
        cases = [("advisory", [dict(start=46.5, end=47.5, automatic=dict(signals=dict(privacy="possible_text")))],
                  "smith", "Possible private chat", "context after"),
                 ("sensitive_audio", [[8, 9]], "pullup", "Sensitive audio", "context before")]
        for field, value, mid, label, part in cases:
            bundle = snapshot()
            bundle[field] = value
            m = analyze(bundle)[mid]
            self.assertEqual(m["playback"]["status"], "blocked")
            self.assertTrue(any(label in r and part in r for r in m["playback"]["reasons"]), m["playback"])
            self.assertTrue(all(w.get("withheld") and "w" not in w for w in m["transcript"]["words"]))
        bundle = snapshot()
        bundle["live"]["banked"].append(dict(id="chat", kind="Insight", start=66, end=68,
                                             reason="Private chat is readable on screen"))
        self.assertTrue(any("Prior privacy hold" in r and "context before" in r
                            for r in analyze(bundle)["cardio"]["playback"]["reasons"]))
        bundle = snapshot()
        bundle["privacy_checks"][0]["range"] = [0, 100]
        reasons = analyze(bundle)["squat-talk"]["playback"]["reasons"]
        self.assertIn("Privacy not checked for [[100.0, 113.0]] (source seconds)", reasons)
        self.assertEqual(analyze(bundle)["hammer"]["playback"]["status"], "pending")
        with self.assertRaisesRegex(ValueError, "blocked"):
            review.decide(review.analyze(bundle, SHA, [], tools="fixture"), [],
                          dict(type="verify", moment="squat-talk", reviewer="dot"), 200)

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
                           policy="p1", analyzer="a1", privacy_checks=[dict(range=[0, 30], media=sha,
                                                                            private_chat=False, sensitive_audio=False)],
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

        with self.assertRaisesRegex(ValueError, "Play the current excerpt"):
            self.bundle["privacy_checks"][0]["range"] = [0, 15]
            self.run_review(action=dict(type="verify", moment="lift", reviewer="dot"))
        self.bundle["privacy_checks"][0]["range"] = [0, 30]
        verified = self.run_review(action=dict(type="verify", moment="lift", reviewer="dot"))
        self.assertEqual(verified["moments"][0]["transcript"]["label"], "exact: verified against audio v1")

        # Interrupted write: everything stops until reconciled; reconciliation removes only the pending file.
        pending = self.folder / "report.json.pending"
        pending.write_bytes(b"partial")
        with self.assertRaisesRegex(ValueError, "Interrupted"):
            self.run_review()
        recovered = self.run_review(reconciling=True)
        self.assertEqual(recovered["removed"], ["report.json.pending"])
        self.assertTrue((self.folder / "decisions.json").exists())

        # A stale revision gets a new excerpt; the old one is listed and kept until explicitly pruned.
        self.bundle["live"]["candidates"][0]["end"] = 19
        revised = self.run_review()
        self.assertNotEqual(revised["moments"][0]["playback"]["file"], clip.name)
        self.assertIn(clip.name, revised["stale_files"])
        self.assertFalse(self.run_review(prune_stale=True)["stale_files"])
        self.assertFalse(clip.exists())

    def test_privacy_margin_never_encodes_and_storage_is_owner_only(self):
        self.bundle["sensitive_audio"] = [[19, 20]]
        with patch.object(footage, "encode_clip", side_effect=AssertionError):
            m = self.run_review()["moments"][0]
        self.assertEqual(m["playback"]["status"], "blocked")
        self.assertIn("context after", m["playback"]["reasons"][0])
        self.assertFalse(list(self.folder.glob("excerpt-*")))
        self.folder.chmod(0o755)
        with self.assertRaises(PermissionError):
            self.run_review()
        self.folder.chmod(0o700)
        del self.bundle["source_review"]
        with self.assertRaises(PermissionError):
            self.run_review()
        # A cap too small for the excerpt blocks playback and leaves no partial file.
        self.bundle.update(source_review=True, max_bytes=265_000)
        del self.bundle["sensitive_audio"]
        small = self.run_review()["moments"][0]["playback"]
        self.assertEqual(small["status"], "blocked")
        self.assertIn("storage", small["reasons"][0].lower())
        self.assertFalse(list(self.folder.glob("*.pending*")))


if __name__ == "__main__":
    unittest.main()
