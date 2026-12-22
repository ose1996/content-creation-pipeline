"""Fictional evidence records only; no media is opened or made."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import decision_evidence as evidence  # noqa: E402

NOW = datetime(2030, 1, 15, 12, tzinfo=timezone.utc)


def record(**overrides):
    base = {
        "schema_version": 1, "fictional": True, "evidence_id": "SYN-EV-1",
        "asset": {"id": "SYN-ASSET-01", "sha256": "a" * 64}, "revision": {"id": "SYN-REV-02", "sha256": "b" * 64},
        "capture": {"version": "v1", "captured_at": "2030-01-15T11:00:00Z", "captured_by": "syn-producer",
                    "environment": "sandbox", "handoff": "SYN-HANDOFF-1"},
        "access": "private", "expires_at": "2030-01-16T12:00:00Z",
        "timebase": {"fps": {"num": 30, "den": 1}, "speed": {"num": 1, "den": 1}, "tolerance_frames": 1},
        "segments": [{"source": [30, 90], "edit": [0, 60]}, {"source": [120, 180], "edit": [60, 120]}],
        "points": [{"id": "word", "source_frame": 132, "edit_frame": 72}],
        "comparisons": [{"id": "caption", "field": "caption", "source_frame": 132,
                         "before": "three sets today", "after": "two sets today"}],
        "waveform": "illustrative",
    }
    base.update(deepcopy(overrides))
    return base


def check(**overrides):
    return evidence.validate_evidence(record(**overrides), NOW)


def at(frame, claimed=None):
    return [{"id": "p", "source_frame": frame, "edit_frame": claimed}]


class DecisionEvidenceTest(unittest.TestCase):
    def test_consistent_is_never_verified_and_payload_claims_are_ignored(self):
        result = check(claimed_status="verified")
        self.assertEqual((result["status"], result["proof"], result["waveform"]),
                         ("consistent", "internal-consistency-only", "illustrative"))
        self.assertEqual(result["points"][0]["edit_frames"], [72])
        self.assertEqual(result["points"][0]["edit_seconds"], [{"num": 12, "den": 5}])
        self.assertEqual(result["comparisons"][0]["changes"],
                         [{"op": "replace", "before": [0, 1], "after": [0, 1],
                           "before_tokens": ["three"], "after_tokens": ["two"]}])
        with self.assertRaises(evidence.EvidenceError):
            check(waveform="verified")

    def test_tokens_are_not_normalized(self):
        self.assertEqual(evidence.token_changes("Two sets", "two sets")[0]["before_tokens"], ["Two"])
        self.assertEqual(evidence.token_changes("two sets", "two  sets")[0]["after_tokens"], [""])
        many = "a " * 250
        self.assertEqual(evidence.token_changes(many + "x", many + "y")[0]["before"], [250, 251])

    def test_cuts_gaps_and_reused_source(self):
        self.assertEqual(check(points=at(90))["status"], "missing")  # half-open end of the first segment
        self.assertEqual(check(points=at(120))["points"][0]["edit_frames"], [60])
        self.assertEqual(check(points=at(100))["points"][0]["status"], "missing")
        reused = check(segments=[{"source": [30, 90], "edit": [0, 60]}, {"source": [60, 90], "edit": [60, 90]}],
                       points=at(75), comparisons=[])
        self.assertEqual((reused["status"], reused["points"][0]["edit_frames"]), ("ambiguous", [45, 75]))

    def test_conflicts_expiry_and_speed(self):
        overlap = [{"source": [30, 90], "edit": [0, 60]}, {"source": [120, 180], "edit": [59, 119]}]
        self.assertIn("edit-overlap", check(segments=overlap)["findings"])
        short = [{"source": [120, 180], "edit": [0, 58]}]
        self.assertIn("duration-mismatch", check(segments=short)["findings"])
        self.assertEqual(check(points=at(132, 75))["status"], "conflicting")
        self.assertEqual(check(expires_at="2030-01-15T12:00:00Z")["status"], "expired")
        fast = check(segments=[{"source": [0, 120], "edit": [0, 60]}], points=at(60, 30), comparisons=[],
                     timebase={"fps": {"num": 30, "den": 1}, "speed": {"num": 2, "den": 1}, "tolerance_frames": 0})
        self.assertEqual((fast["status"], fast["points"][0]["edit_frames"]), ("consistent", [30]))

    def test_tolerance_never_extends_a_half_open_edit_segment(self):
        short = dict(segments=[{"source": [0, 31], "edit": [0, 30]}], comparisons=[])
        for claimed, status in ((30, "conflicting"), (29, "missing"), (None, "missing")):
            with self.subTest(claimed=claimed):
                result = check(points=at(30, claimed), **short)
                self.assertEqual((result["status"], result["points"][0]["edit_frames"]), (status, []))
        self.assertEqual(check(points=at(29, 30), **short)["status"], "conflicting")
        self.assertEqual(check(points=at(29, 29), **short)["status"], "consistent")
        later = dict(segments=[{"source": [30, 90], "edit": [10, 70]}], comparisons=[])
        self.assertEqual(check(points=at(30, 9), **later)["status"], "conflicting")

    def test_capture_context_and_chronology(self):
        entry = evidence.coverage_entry(record(), NOW)[1]
        self.assertEqual((entry["environment"], entry["handoff"], entry["captured_at"]),
                         ("sandbox", "SYN-HANDOFF-1", "2030-01-15T11:00:00Z"))
        for code, captured, expires in (("future-capture", "2030-01-15T12:00:01Z", "2030-01-16T12:00:00Z"),
                                        ("bad-capture-time", "2030-01-15T11:00:00Z", "2030-01-15T11:00:00Z")):
            capture = dict(record()["capture"], captured_at=captured)
            with self.subTest(code=code), self.assertRaisesRegex(evidence.EvidenceError, code):
                evidence.coverage_entry(record(capture=capture, expires_at=expires), NOW)

    def test_ntsc_rate_is_exact(self):
        result = check(timebase={"fps": {"num": 30000, "den": 1001}, "speed": {"num": 1, "den": 1},
                                 "tolerance_frames": 1})
        self.assertEqual(result["points"][0]["edit_seconds"], [{"num": 3003, "den": 1250}])

    def test_unsafe_or_malformed_values_are_rejected_without_echo(self):
        for value in ("/Users/someone/private.mp4", "see ~/clip.mov", "data:video/mp4;base64,AAAA",
                      "https://user:pw@example.test/x", "https://example.test/x?sig=abc", "bad\x00byte",
                      "A" * 200, "x" * 513, "password=hunter2"):
            with self.subTest(value=value[:20]), self.assertRaises(evidence.EvidenceError) as caught:
                check(comparisons=[{"id": "c", "field": "caption", "source_frame": 132,
                                    "before": value, "after": "ok"}])
            self.assertNotIn(value, str(caught.exception))
        for bad in ({"extra": 1}, {"fictional": False},
                    {"timebase": {"fps": {"num": 29.97, "den": 1}, "speed": {"num": 1, "den": 1},
                                  "tolerance_frames": 1}}):
            with self.subTest(bad=bad), self.assertRaises(evidence.EvidenceError):
                check(**bad)
        for text in ('{"a":1,"a":2}', '{"a":1.5}', '{"a":NaN}'):
            with self.subTest(text=text), self.assertRaises(evidence.EvidenceError):
                evidence.parse(text)

    def test_only_consistent_records_give_coverage(self):
        name, entry = evidence.coverage_entry(record(), NOW)
        self.assertEqual((name, entry["revision"], entry["digest"]),
                         ("SYN-EV-1", "SYN-REV-02", evidence.digest(record())))
        with self.assertRaises(evidence.EvidenceError):
            evidence.coverage_entry(record(points=at(100)), NOW)


if __name__ == "__main__":
    unittest.main()
