"""Generated fixtures only. Set FRAME_PROBE_FFMPEG to a local FFmpeg executable."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
import frame_probe
from footage import render_lock

FFMPEG = Path(os.environ.get("FRAME_PROBE_FFMPEG", ROOT / "tools/bin/ffmpeg"))


class ProbeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.src = self.root / "fixture.mp4"

    def generate(self, video, audio=None):
        args = [str(FFMPEG), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", video]
        if audio:
            args += ["-f", "lavfi", "-i", audio, "-c:a", "aac"]
        with render_lock(self.root / "workspace"):
            subprocess.run([*args, "-c:v", "libx264", "-pix_fmt", "yuv420p", str(self.src)],
                           cwd=self.root, timeout=12, check=True)

    def test_video_and_audio_use_recording_clock(self):
        self.generate("testsrc2=size=180x320:rate=30:duration=4",
                      "sine=frequency=500:duration=4,volume=enable='lt(t,1.5)':volume=0")
        sample = frame_probe.probe(self.src, 0.5, 3.5, FFMPEG)
        frames = sample["frames"]
        self.assertEqual(len(frames), 18)
        self.assertTrue(all(0.5 <= t < 3.5 and data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")
                            for t, data in frames))
        self.assertEqual(sample["issues"], [])
        self.assertAlmostEqual(sample["audio"][0][0], 1.5, delta=0.11)
        self.assertAlmostEqual(sample["audio"][-1][1], 3.5, delta=0.01)
        jpeg = frames[0][1]
        offset = jpeg.index(b"\xff\xc0") + 5
        height = int.from_bytes(jpeg[offset:offset+2], "big")
        width = int.from_bytes(jpeg[offset+2:offset+4], "big")
        self.assertAlmostEqual(width / height, 9 / 16, delta=0.01)

    def test_frozen_cut_and_missing_track(self):
        self.generate("color=black:size=320x180:rate=24:duration=3,drawbox=color=white:t=fill:enable='gte(t,1.5)'")
        result = frame_probe.probe(self.src, 0, 3, FFMPEG)
        self.assertCountEqual(result["issues"], ["freeze", "scene_change", "no_audio_activity"])
        self.assertEqual(result["audio"], [])

    def test_partial_video_rejected_even_with_full_audio(self):
        self.generate("testsrc2=size=160x90:rate=30:duration=1", "sine=duration=3")
        with self.assertRaisesRegex(ValueError, "incomplete_decode"):
            frame_probe.probe(self.src, 0, 3, FFMPEG)

    def test_partial_audio_rejected_even_with_full_video(self):
        self.generate("testsrc2=size=160x90:rate=30:duration=3", "sine=duration=1")
        with self.assertRaisesRegex(ValueError, "incomplete_decode"):
            frame_probe.probe(self.src, 0, 3, FFMPEG)

    def test_bounds_and_missing_tools(self):
        self.src.write_bytes(b"not video")
        with self.assertRaisesRegex(ValueError, "tool_unavailable"):
            frame_probe.probe(self.src, 0, 1, self.root / "missing")
        for start, end in [(0, 121), (1, 1), (-1, 2), (0, float("nan"))]:
            with self.assertRaisesRegex(ValueError, "invalid_range"):
                frame_probe.probe(self.src, start, end, FFMPEG)
        with self.assertRaisesRegex(ValueError, "decode_failed"):
            frame_probe.probe(self.src, 0, 1, FFMPEG)
        with patch.object(frame_probe, "TIMEOUT", 0):
            with self.assertRaisesRegex(ValueError, "probe_limit"):
                frame_probe.probe(self.src, 0, 1, FFMPEG)
