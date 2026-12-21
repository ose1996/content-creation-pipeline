"""No real media: mocked geometry and one generated blank JPEG."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import frame_signals as signals  # noqa: E402


FRAMES = [(20 + i / 6, b"fake") for i in range(6)]
AUDIO = [[20, 21]]
WORDS = [dict(start=20.0, end=21.0)]


class Signals(unittest.TestCase):
    def check(self, audio=AUDIO, words=WORDS, role="talking", **changes):
        observations = []
        for i, (t, _) in enumerate(FRAMES):
            row = dict(visibility="face_visible", framed=True, central=True, gap=(i % 2) * 0.2)
            if i == 3:
                row.update(changes)
            observations.append((i, t, *row.values()))
        with patch.object(signals, "_sample", return_value=observations):
            output = signals.assess(FRAMES, audio, words, role)
        self.assertEqual(output.keys(), signals.CODES.keys())
        for k, v in output.items():
            self.assertIn(v, signals.CODES[k])
        return output

    def test_cue_requires_aligned_audio_and_words(self):
        self.assertEqual(self.check()["speech"], "likely_speaking")
        self.assertEqual(self.check()["role"], "talking_consistent")
        self.assertEqual(self.check(role="exchange")["role"], "exchange_possible")
        for result in (self.check(words=[]), self.check(audio=[]), self.check(audio=[[19, 20]]),
                       self.check(audio=[[20, 20.1]], words=[dict(start=20.09, end=21)])):
            self.assertEqual(result["speech"], "listening_uncertain")
            self.assertEqual(result["role"], "role_uncertain")

    def test_any_ambiguity_prevents_attribution(self):
        for kwargs in (dict(visibility="people_ambiguous"), dict(visibility="face_missing"),
                       dict(gap=None), dict(framed=False), dict(central=False)):
            result = self.check(**kwargs)
            self.assertEqual(result["role"], "role_uncertain")
            self.assertEqual(result["speech"], "landmarks_uncertain")
        self.assertEqual(self.check(gap=None)["obstruction"], "possible_obstruction")

    def test_no_privacy_or_text_detection(self):
        """OF-013: no privacy code, and the local Vision pass never asks for text."""
        self.assertNotIn("privacy", signals.CODES)
        self.assertNotIn("privacy", self.check())
        vision = Mock()
        handler = vision.VNImageRequestHandler.alloc.return_value.initWithData_options_.return_value
        handler.performRequests_error_.return_value = (True, None)
        vision.VNDetectFaceLandmarksRequest.alloc.return_value.init.return_value.results.return_value = []
        vision.VNDetectHumanRectanglesRequest.alloc.return_value.init.return_value.results.return_value = []
        self.assertEqual(signals._observe(b"fake", vision, Mock()), ("face_missing", False, False, None))
        vision.VNDetectTextRectanglesRequest.alloc.assert_not_called()
        self.assertEqual(len(handler.performRequests_error_.call_args.args[0]), 2)

    def test_lip_geometry(self):
        lips = Mock()
        lips.pointCount.return_value = 4
        lips.normalizedPoints.return_value = [(0.3, 0.5), (0.5, 0.54), (0.7, 0.5), (0.5, 0.46)]
        self.assertAlmostEqual(signals._aperture(lips), 0.2)
        lips.pointCount.return_value = 0
        self.assertIsNone(signals._aperture(lips))

    def test_unavailable_or_bad_inputs(self):
        with patch.dict(sys.modules, {"Vision": None}), self.assertRaises(ValueError):
            signals.assess(FRAMES, AUDIO, WORDS, "talking")
        for frames in (FRAMES[::-1], FRAMES[:1], FRAMES * 121):
            with self.assertRaises(ValueError):
                signals.assess(frames, AUDIO, WORDS, "talking")

    @unittest.skipUnless(sys.platform == "darwin", "macOS Vision only")
    def test_local_vision_blank_frame(self):
        ffmpeg = Path(os.environ.get("TEST_FFMPEG", Path(__file__).resolve().parents[1] / "tools/bin/ffmpeg"))
        if not ffmpeg.is_file():
            self.skipTest("Local FFmpeg unavailable")
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "workspace"
            workspace.mkdir()
            lock = workspace / ".render.lock"
            lock.mkdir()
            identity = lock.stat()
            try:
                jpeg = subprocess.check_output(
                    [str(ffmpeg), "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=gray:s=320x240",
                     "-frames:v", "1", "-f", "mjpeg", "pipe:1"], cwd=workspace, timeout=15)
                output = signals.assess([(0, jpeg), (1/6, jpeg)], [], [], "talking")
                self.assertEqual(output["visibility"], "face_missing")
                self.assertEqual(output["role"], "role_uncertain")
            finally:
                if lock.exists() and os.path.samestat(lock.stat(), identity):
                    lock.rmdir()
