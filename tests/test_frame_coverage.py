"""Sampling identities on synthetic numbered frames with the installed FFmpeg. The oracle is each frame's own number
and the timestamps it was written with, never a second decode. No model call, no creator file."""
import json
import math
from fractions import Fraction
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import auto_recheck
import frame_coverage as fc
import locker_room as room

FF = auto_recheck.installed_ffmpeg()
W, H = 90, 160
SKIP = {"shirtless": True, "locker_room": True, "other_person": True, "other_reflection": False}
ALLOW = dict(SKIP, other_person=False)


def ffmpeg(*args, **kw):
    return subprocess.run([str(FF), "-v", "error", "-y", *map(str, args)], check=True, capture_output=True, **kw)


def numbered(path: Path, frames: int, rate: int = 30, audio: float | None = None, red_last: bool = False,
             setpts: str | None = None, codec=("-bf", "0")):
    """Frame n is a flat colour that spells n."""
    raw = bytearray()
    for n in range(frames):
        colour = (250, 10, 250) if red_last and n == frames - 1 else (n % 16 * 16 + 8, n // 16 % 16 * 16 + 8,
                                                                      n // 256 * 16 + 8)
        raw += bytes(colour) * (W * H)
    sound = [] if audio is None else ["-f", "lavfi", "-i", f"sine=r=48000:d={audio}"]
    ffmpeg("-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", rate, "-i", "pipe:0", *sound,
           *(["-vf", f"setpts='{setpts}'", "-fps_mode", "vfr"] if setpts else []),
           "-c:v", "libx264", "-pix_fmt", "yuv444p", "-qp", "0", *codec, *(["-c:a", "aac"] if sound else []), path,
           input=bytes(raw))


def number(picture: bytes) -> int:
    at = (256 * 288 + 144) * 3
    r, g, b = (min(15, max(0, round((c - 8) / 16))) for c in picture[at:at + 3])
    return r + 16 * g + 256 * b


class Case(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)

    def file(self, name, frames, **kw) -> Path:
        path = self.dir / name
        numbered(path, frames, **kw)
        return path

    def sheets(self, path, start, end, **kw) -> list[list[int]]:
        """The frame numbers actually on each sheet, read off the decoded pictures."""
        cov, out, at = fc.Coverage(FF, path, start, end, **kw), [], start
        while at < end:
            pictures, count = cov.sheet(at)
            self.assertLessEqual(count, fc.SHEET)
            self.assertEqual(len(pictures), count * fc.FRAME_BYTES)
            out.append([number(pictures[i * fc.FRAME_BYTES:(i + 1) * fc.FRAME_BYTES]) for i in range(count)])
            at = min(at + 12, end)
        return out

    def held(self, path, start, end, words, **kw):
        with self.assertRaises(fc.QAError) as caught:
            self.sheets(path, start, end, **kw)
        self.assertEqual(caught.exception.qa_code, "coverage")
        self.assertRegex(str(caught.exception), words)


def oracle(times, start, end, stop):
    """times: when each frame comes on screen; stop: when the last one leaves."""
    visible = min(Fraction(str(end)), Fraction(stop))
    at = lambda t: max(i for i, x in enumerate(times) if x <= t)  # noqa: E731
    got = [at(Fraction(str(start)) + Fraction(k, 4))
           for k in range(math.ceil((visible - Fraction(str(start))) * 4))]
    final = max(i for i, x in enumerate(times) if x < visible)
    return got + ([final] if final > got[-1] else [])


class Timing(Case):
    def test_container_longer_than_picture_by_a_sound_tail(self):
        path = self.file("tail.mp4", 1890, audio=63.06)  # 63.00 s of picture in a 63.06 s container
        old = subprocess.run([str(FF), "-v", "error", "-nostdin", "-xerror", "-ss", "60", "-t", "3.06", "-i", str(path),
                              "-an", "-vf", "fps=4:start_time=0:round=up,scale=8:8", "-frames:v", "13", "-pix_fmt",
                              "rgb24", "-f", "rawvideo", "pipe:1"], capture_output=True, check=True)
        self.assertEqual(len(old.stdout) // 192, 12)  # the old request: 13 asked, 12 given, exit status 0
        line = fc.Timeline(FF, path)
        self.assertEqual((line.video_end, len(line.starts)), (63, 1890))
        self.assertGreater(line.container_end, Fraction("63.04"))
        times = [Fraction(n, 30) for n in range(1890)]
        sheets = self.sheets(path, 0.0, 63.06, whole=True, expected_s=63.0)
        self.assertEqual([len(s) for s in sheets], [48, 48, 48, 48, 48, 13])
        self.assertEqual(sum(sheets, []), oracle(times, 0, 63.06, 63))
        self.assertEqual(sheets[-1][-1], 1889)

    def test_quarter_seconds_and_short_clips(self):
        path = self.file("three.mp4", 90)
        times = [Fraction(n, 30) for n in range(90)]
        for start, end in ((0, 3.0), (0, 2.75), (0, 2.76), (0.25, 1.6), (1.3, 2.9), (0, 0.1), (2.95, 3.0)):
            self.assertEqual(sum(self.sheets(path, start, end), []), oracle(times, start, end, 3), (start, end))
        self.assertEqual(self.sheets(path, 0, 0.1), [[0, 2]])
        self.held(path, 0, 3.01, "no picture is shown")          # a target at 3.000 s: no picture, no sound
        self.held(path, 0, 3.1, "incomplete frame coverage")     # no sound to explain the excess
        self.held(path, 0, 3.0, "approved cut", expected_s=3.6)

    def test_twelve_second_boundaries_never_add_a_call(self):
        path = self.file("long.mp4", 363, audio=12.1)  # 12.10 s
        line = fc.Timeline(FF, path)
        with patch.object(fc.Timeline, "decode") as decode:
            # 48 targets and an uncovered final picture: a second call would be needed
            for start, end in ((0.0, 12.0), (0.1, 12.1), (0.0, 11.9)):
                self.held(path, start, end, "authorized visual calls")
            decode.assert_not_called()
        for end, sizes in ((11.5, [47]), (11.75, [48]), (12.1, [48, 2])):
            got = fc.plan(line, Fraction(0), fc.exact(end))
            self.assertEqual([len(s) for s in got if s], sizes, end)
            self.assertLessEqual(len(got), math.ceil(end / 12))
        # the next window exists but holds no picture: the final one goes there, still within two calls
        short = self.file("edge.mp4", 360, audio=12.02)
        got = fc.plan(fc.Timeline(FF, short), Fraction(0), Fraction("12.02"))
        self.assertEqual([[i for _, i in s] for s in got][1], [359])

    def test_variable_rate_and_nonzero_start(self):
        # ten frames a tenth apart, then three tenths apart: a long-held picture covers several targets
        times = [Fraction(n if n < 10 else 10 + (n - 10) * 3, 10) for n in range(30)]
        stop = times[-1] + Fraction(3, 10)
        path = self.file("vfr.mp4", 30, rate=10, setpts="round(if(lt(N,10),N,10+(N-10)*3)/10/TB)")
        line = fc.Timeline(FF, path)
        self.assertEqual(line.starts, times)
        end = float(line.video_end)
        self.assertEqual(sum(self.sheets(path, 0, end), []), oracle(times, 0, end, line.video_end))
        self.assertGreaterEqual(line.video_end, stop - Fraction(2, 10))
        plain = self.file("plain.mp4", 90, audio=3.0, codec=())
        moved = self.dir / "moved.mp4"
        ffmpeg("-i", plain, "-c", "copy", "-output_ts_offset", "5", moved)
        line = fc.Timeline(FF, moved)  # the sound's priming starts just before the first picture
        lead = 5 - line.origin
        self.assertTrue(Fraction(2, 100) < lead < Fraction(3, 100), lead)
        self.assertEqual(sum(self.sheets(moved, 0.5, 2.5), []),
                         oracle([lead + Fraction(n, 30) for n in range(90)], 0.5, 2.5, 3 + lead))

    def test_trimmed_edit_list_keeps_only_visible_pictures(self):
        path = self.file("src.mp4", 90, codec=("-g", "300"))
        cut = self.dir / "cut.mp4"
        ffmpeg("-ss", "0.5", "-i", path, "-c", "copy", cut)  # earlier packets stay, marked as not shown
        line = fc.Timeline(FF, cut)
        got = sum(self.sheets(cut, 0, float(line.video_end)), [])
        self.assertEqual(got, [15 + i for i in oracle([Fraction(n, 30) for n in range(75)], 0, 2.5, Fraction(5, 2))])

    def test_sound_tails(self):
        ok = self.file("small.mp4", 90, audio=3.2)
        self.assertEqual(sum(self.sheets(ok, 0, 3.2, whole=True), [])[-1], 89)
        long = self.file("cut-short.mp4", 90, audio=4.0)
        self.held(long, 0, 4.0, "the sound at", whole=True)
        self.held(long, 0, 4.0, "incomplete frame coverage")
        self.assertEqual(sum(self.sheets(long, 0, 2.0), [])[-1], 59)  # a range inside the picture is unaffected

    def test_truncated_and_corrupt_files_are_held(self):
        path = self.file("whole.mp4", 90, codec=("-bf", "0", "-g", "30", "-movflags", "+faststart"))
        data = path.read_bytes()
        cut = self.dir / "truncated.mp4"
        cut.write_bytes(data[:len(data) // 2])
        self.held(cut, 0, 3.0, "failed")
        self.held(cut, 0, 0.5, "failed")  # even a range before the damage
        bad = self.dir / "corrupt.mp4"
        start = data.index(b"mdat") + (len(data) - data.index(b"mdat")) // 3
        bad.write_bytes(data[:start] + b"\xff" * 600 + data[start + 600:])
        self.held(bad, 0, 3.0, "failed|incomplete")
        (self.dir / "junk.mp4").write_bytes(b"not a video")
        self.held(self.dir / "junk.mp4", 0, 1.0, "no container duration")


class Verdicts(Case):
    """locker_room.check end to end, the model replaced by a reader of the sheet itself."""

    def setUp(self):
        super().setUp()
        self.cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}
        self.sheets_seen = 0

    def model(self, prompt, tools):
        self.sheets_seen += 1
        sheet = prompt.split("contact sheet ")[1].split(" of a creator")[0]
        rgb = ffmpeg("-i", sheet, "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1").stdout
        magenta = sum(1 for i in range(0, len(rgb), 3 * 997) if rgb[i] > 200 and rgb[i + 1] < 60 and rgb[i + 2] > 200)
        return json.dumps(SKIP if magenta > 20 else ALLOW)

    def ask(self, path, reply=None, **kw):
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", side_effect=reply or self.model):
            return room.inspect(self.cfg, path, **kw)

    def test_exclusion_only_in_the_final_picture_is_found(self):
        path = self.file("end.mp4", 90, red_last=True, audio=3.1)
        with patch("ingest.probe", return_value={"duration_s": 3.1}):
            self.assertEqual(self.ask(path, expected_s=3.0), (False, room.EXCLUDE, "exclusion"))
        self.assertEqual(self.ask(path, start=0.0, end=2.5), (True, "", None))

    def test_undecided_unverified_stale_and_altered(self):
        path = self.file("a.mp4", 90)
        ok, why, code = self.ask(path, reply=lambda *a, **k: json.dumps(dict(ALLOW, other_person=None)),
                                 start=0.0, end=3.0)
        self.assertEqual((ok, why, code), (None, room.UNKNOWN, "unknown"))
        ok, why, code = self.ask(path, start=0.0, end=3.5)
        self.assertEqual((ok, code, self.sheets_seen), (None, "coverage", 0))
        # a range the earlier sampler answered is held: not reused, and not asked again
        s = path.stat()
        old = "locker:" + room.common.digest([str(path.resolve()), s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns,
                                             s.st_ctime_ns, 0.0, 3.0, room.VERSION], 48)
        (self.dir / "locker-room-checks.json").write_text(json.dumps({old: False}))
        for end in (3.0, 2.0):  # nor is another stretch of that file tried in its place
            ok, why, code = self.ask(path, start=0.0, end=end)
            self.assertEqual((ok, code, self.sheets_seen), (None, "coverage", 0))
            self.assertIn(room.EARLIER, why)
        numbered(path, 90)  # a new file isn't asked about either while earlier verdicts are on record
        self.assertEqual((self.ask(path, start=0.0, end=3.0)[0], self.sheets_seen), (None, 0))
        (self.dir / "locker-room-checks.json").unlink()  # a record with none of them
        self.assertIs(self.ask(path, start=0.0, end=3.0)[0], True)
        self.assertIs(self.ask(path, start=0.0, end=3.0)[0], True)
        self.assertEqual(self.sheets_seen, 1)
        numbered(path, 90, red_last=True)
        self.assertIs(self.ask(path, start=0.0, end=3.0)[0], False)

        def replaces(prompt, tools):
            path.write_bytes(path.read_bytes() + b"\0")
            return json.dumps(ALLOW)
        numbered(path, 60)
        self.assertEqual(self.ask(path, reply=replaces, start=0.0, end=2.0), (None, room.UNKNOWN, "coverage"))


class Hardening(Case):
    def setUp(self):
        super().setUp()
        self.cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}

    def inspect(self, path, reply, **kw):
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", side_effect=reply):
            return room.inspect(self.cfg, path, **kw)

    def test_every_window_is_verified_before_the_first_call(self):
        path = self.file("long.mp4", 390)
        events, shown, real = [], [], fc.Timeline.decode

        def decode(line, wanted):
            events.append("decode")
            return real(line, wanted)

        def reply(prompt, tools):
            events.append("call")
            shown.append(Path(prompt.split("contact sheet ")[1].split(" of a creator")[0]))
            self.assertTrue(shown[-1].is_file())
            return json.dumps(ALLOW)
        with patch.object(fc.Timeline, "decode", decode):
            self.assertIs(self.inspect(path, reply, start=0.0, end=13.0)[0], True)
        self.assertEqual(events, ["decode", "decode", "call", "call"])
        self.assertFalse(any(p.exists() for p in shown))

        def broken(line, wanted):  # only the last window is bad
            if wanted[0] >= 360:
                raise fc.QAError("frame coverage: bad tail", qa_facts={"expected_samples": 5, "decoded_samples": 4})
            return real(line, wanted)
        events.clear()
        known: dict = {}
        with patch.object(fc.Timeline, "decode", broken):
            ok, _, code = self.inspect(path, reply, start=0.25, end=13.0, known=known)
        self.assertEqual((ok, code, events), (None, "coverage", []))
        self.assertEqual(known["qa_facts"], {"expected_samples": 5, "decoded_samples": 4})

    def test_a_stretch_with_no_proven_picture_is_held(self):
        plain = self.file("plain.mp4", 90)
        gap = self.dir / "gap.mp4"  # frame 30 comes on a second after frame 29's stated time is over
        ffmpeg("-i", plain, "-c", "copy", "-bsf:v", r"setts=pts=PTS+gte(N\,30)*15360", gap)
        self.held(gap, 0, 4.0, "nothing is shown")
        self.held(gap, 0, 1.5, "nothing is shown")
        self.assertEqual(self.sheets(gap, 0, 1.0), [[0, 7, 15, 22, 29]])

    def test_nothing_is_taken_from_a_picture_not_yet_on_screen(self):
        plain = self.file("plain.mp4", 90)
        late = self.dir / "late.mp4"  # half a second of sound before the first picture
        ffmpeg("-itsoffset", "0.5", "-i", plain, "-f", "lavfi", "-i", "sine=r=48000:d=3.5", "-map", "0:v", "-map",
               "1:a", "-c:v", "copy", "-c:a", "aac", late)
        self.held(late, 0, 0.4, "no picture before")
        self.held(late, 0, 2.0, "no picture before")
        self.assertEqual(self.sheets(late, 0.5, 2.0), [[0, 7, 15, 22, 30, 37, 44]])

    def test_a_whole_export_shows_its_real_final_picture(self):
        path = self.file("fast.mp4", 500, rate=250)  # 2.000 s; the last picture comes on at 1.996
        line = fc.Timeline(FF, path)
        rounded = Fraction("1.996")
        self.assertEqual(fc.plan(line, Fraction(0), rounded)[0][-1][1], 498)
        self.assertEqual(fc.plan(line, Fraction(0), rounded, whole=True)[0][-1][1], 499)
        with self.assertRaisesRegex(fc.QAError, "outlasts"):
            fc.plan(line, Fraction(0), Fraction("1.9"), whole=True)

    def test_a_full_sequential_decode_agrees(self):
        path = self.file("b.mp4", 150, codec=("-qp", "12", "-bf", "3", "-b_strategy", "0"))
        rgb = ffmpeg("-i", path, "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1").stdout
        every = []
        for at in range((H // 2 * W + W // 2) * 3, len(rgb), W * H * 3):
            r, g, b = (round((c - 8) / 16) for c in rgb[at:at + 3])
            every.append(r + 16 * g + 256 * b)
        self.assertEqual(every, list(range(150)))
        listing = ffmpeg("-copyts", "-i", path, "-map", "0:v:0", "-fps_mode", "passthrough", "-enc_time_base",
                         "demux", "-f", "framecrc", "-").stdout.decode().splitlines()
        base = Fraction(next(x for x in listing if x.startswith("#tb 0:")).split(":")[1].strip())
        line = fc.Timeline(FF, path)
        self.assertEqual([int(x.split(",")[2]) * base - line.origin for x in listing if not x.startswith("#")],
                         line.starts)
        times = [Fraction(n, 30) for n in range(150)]
        self.assertEqual(sum(self.sheets(path, 0, 5.0), []), [every[i] for i in oracle(times, 0, 5.0, 5)])

    def test_resource_limits_stop_the_work(self):
        path = self.file("a.mp4", 300)
        with patch.object(fc, "MAX_TABLE_BYTES", 3000):
            self.held(path, 0, 1.0, "resource limit")
        with patch.object(fc, "MAX_PACKETS", 10):
            self.held(path, 0, 1.0, "too many frames")
        with patch.object(fc, "PREPARE_S", -1), self.assertRaisesRegex(fc.QAError, "took too long"):
            fc.Coverage(FF, path, 0.0, 1.0).card(0.0)
        with self.assertRaisesRegex(fc.QAError, "too much decoder output"):  # an endless stream is cut off as it runs
            fc._run([FF, "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x240", "-f", "rawvideo", "pipe:1"], 60,
                    100_000)

    def test_failures_carry_their_numbers(self):
        path = self.file("a.mp4", 90)
        for end, expected, want in (
                (3.1, None, {"expected_samples": 13, "decoded_samples": 12, "expected_s": 3.1, "decoded_s": 3.0}),
                (3.0, 3.6, {"expected_s": 3.6, "decoded_s": 3.0})):
            with self.assertRaises(fc.QAError) as caught:
                self.sheets(path, 0.0, end, expected_s=expected)
            self.assertEqual(caught.exception.qa_facts, want)


class BoundEndpoint(Case):
    def test_a_finished_export_records_where_its_picture_ends(self):
        cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}
        path = self.file("a.mp4", 90)
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", return_value=json.dumps(ALLOW)) as ask:
            first = room.finished(cfg, path, 3.0)
            again = room.finished(cfg, path, 3.0)  # from the cached verdict, with the same endpoint
        self.assertEqual(first, again)
        self.assertEqual(first[0], [])
        self.assertEqual((first[1]["picture_s"], first[1]["interval"]), (3.0, [0.0, 3.0]))
        ask.assert_called_once()

    def test_a_failed_preparation_leaves_no_sheet_folder(self):
        cov = fc.Coverage(FF, self.file("a.mp4", 30), 0.0, 1.0)
        made = []
        with patch.object(fc, "contact_sheet", side_effect=lambda ff, p, n, out: made.append(out) or (_ for _ in ()).throw(
                fc.QAError("no sheet"))):
            with self.assertRaises(fc.QAError):
                cov.prepare()
        self.assertFalse(made[0].parent.exists())
        self.assertIsNone(cov.folder)


class RoundedDuration(Case):
    def test_a_quarter_target_past_the_rounded_length_is_still_sampled(self):
        path = self.file("a.mp4", 313, rate=250)  # 1.252 s of picture, printed as 1.25
        cov = fc.Coverage(FF, path, 0.0, 1.25, expected_s=1.25, whole=True)
        cov._planned()
        self.assertEqual([t for t, _ in cov.sheets[0]], [Fraction(k, 4) for k in range(6)])
        self.assertEqual(len(cov.sheets), 1)

    def test_a_target_is_not_dropped_for_showing_the_same_picture(self):
        class Line:
            tick, video_end, container_end = Fraction(1, 1000), Fraction(12004, 1000), Fraction(12)
            starts = [Fraction(k, 4) for k in range(48)]
            ends = starts[1:] + [Fraction(12004, 1000)]
            audio_end = staticmethod(lambda: None)
            on_screen = fc.Timeline.on_screen
        with self.assertRaisesRegex(fc.QAError, "one more sheet"):
            fc.plan(Line(), Fraction(0), Fraction(12), whole=True)

    def test_it_never_takes_another_sheet(self):
        class Line:
            tick, video_end, container_end = Fraction(1, 1000), Fraction(12004, 1000), Fraction(12)
            starts = [Fraction(k, 4) for k in range(49)]
            ends = starts[1:] + [Fraction(12004, 1000)]
            audio_end = staticmethod(lambda: None)
            on_screen = fc.Timeline.on_screen
        with self.assertRaisesRegex(fc.QAError, "one more sheet"):
            fc.plan(Line(), Fraction(0), Fraction(12), whole=True)


class ContinuousDecode(Case):
    """30 fps over two sheets: the first ends on frame 352, the next starts on 360."""

    def test_a_missing_picture_between_two_sheets_holds(self):
        path = self.file("a.mp4", 450)
        real = fc._run

        def drops(cmd, timeout, limit=None):
            done = real(cmd, timeout, limit)
            if "scale=16:16" in cmd:
                first = 0
                if "-ss" in cmd:
                    first = math.ceil(float(cmd[cmd.index("-ss") + 1]) * 30)
                if first <= 355 < first + int(cmd[cmd.index("-frames:v") + 1]):
                    lines = done.stdout.decode().splitlines(True)
                    at = next(i for i, x in enumerate(lines) if not x.startswith("#")) + 355 - first
                    done.stdout = "".join(lines[:at] + lines[at + 1:]).encode()
            return done
        cov = fc.Coverage(FF, path, 0.0, 15.0)
        with patch.object(fc, "_run", drops), patch.object(fc, "contact_sheet") as drawn:
            for _ in range(2):  # and asking again doesn't skip it
                with self.assertRaisesRegex(fc.QAError, "expected 450 decoded frames"):
                    cov.prepare()
        drawn.assert_not_called()

    def test_a_corrupt_picture_between_two_sheets_costs_no_call(self):
        path = self.dir / "a.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=30", "-frames:v", 450, "-c:v", "mjpeg",
               "-pix_fmt", "yuvj420p", path)
        data = bytearray(path.read_bytes())
        starts, at = [], data.find(b"\xff\xd8\xff")
        while at >= 0:
            starts.append(at)
            at = data.find(b"\xff\xd8\xff", at + 3)
        self.assertEqual(len(starts), 450)
        data[starts[355]:starts[356]] = bytes(starts[356] - starts[355])
        path.write_bytes(bytes(data))
        cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", side_effect=AssertionError("a visual call")) as ask:
            ok, why, code = room.inspect(cfg, path, 0.0, 15.0)
        self.assertEqual((ok, code), (None, "coverage"), why)
        ask.assert_not_called()


class EveryTick(unittest.TestCase):
    """One tick (1/1000 s here) is never assumed to be covered."""
    TICK = Fraction(1, 1000)

    def line(self, starts, ends, video_end=None, sound=None):
        class Line:
            tick, on_screen = self.TICK, fc.Timeline.on_screen
            audio_end = staticmethod(lambda: sound)
        line = Line()
        line.heard = lambda a, b: sound is not None and sound >= b
        line.starts, line.ends = starts, ends
        line.video_end = video_end or ends[-1]
        line.container_end = line.video_end
        return line

    def held(self, line, start, end, words):
        with self.assertRaisesRegex(fc.QAError, words):
            fc.plan(line, Fraction(start), Fraction(end))

    def test_before_the_first_picture(self):
        line = self.line([self.TICK], [Fraction(1)])
        self.held(line, 0, 1, "no picture before")
        self.held(line, 0, self.TICK / 2, "no picture before")

    def test_a_gap_between_two_pictures(self):
        half = Fraction(1, 2)
        self.held(self.line([Fraction(0), half], [half - self.TICK, Fraction(1)]), 0, 1, "nothing is shown")
        self.assertTrue(fc.plan(self.line([Fraction(0), half], [half, Fraction(1)]), Fraction(0), Fraction(1)))

    def test_a_target_past_the_picture_without_sound(self):
        line = self.line([Fraction(0)], [1 - self.TICK])
        self.held(self.line([Fraction(0)], [Fraction(1, 2)]), 0, Fraction(51, 100), "no picture is shown")
        self.assertTrue(fc.plan(line, Fraction(0), Fraction(1)))  # no target lies in the last tick
        tail = self.line([Fraction(0)], [Fraction(1)], sound=Fraction(6, 5))
        self.assertTrue(fc.plan(tail, Fraction(0), Fraction(6, 5)))  # a verified audio-only tail


class SuppliedBoundaries(Case):
    """30 fps: frame n comes on screen at exactly n/30. A supplied time is never rounded onto the other side."""
    AT = 2 / 30
    BELOW, ABOVE = math.nextafter(AT, 0), math.nextafter(AT, 1)

    def test_floats_are_read_without_rounding(self):
        self.assertEqual((fc.exact(self.AT), fc.exact(0.1), fc.exact(63.06), fc.exact(Fraction(2, 30))),
                         (Fraction(1, 15), Fraction(1, 10), Fraction("63.06"), Fraction(1, 15)))
        self.assertLess(fc.exact(self.BELOW), Fraction(1, 15))
        self.assertGreater(fc.exact(self.ABOVE), Fraction(1, 15))
        for x in (self.AT, self.BELOW, self.ABOVE, 1 / 3, 12.000000000000002, 3599.999):
            self.assertEqual(float(fc.exact(x)), x)

    def test_an_end_on_or_beside_a_frame(self):
        path = self.file("a.mp4", 90)
        for end, want in ((self.BELOW, [0, 1]), (self.AT, [0, 1]), (Fraction(2, 30), [0, 1]), (self.ABOVE, [0, 2]),
                          (0.066667, [0, 2])):
            self.assertEqual(self.sheets(path, 0.0, end), [want], end)

    def test_a_start_on_or_beside_a_frame(self):
        path = self.file("a.mp4", 90)
        for start, first, second in ((self.BELOW, 1, 9), (self.AT, 2, 9), (self.ABOVE, 2, 9), (0.0333333, 0, 8),
                                     (0.0333334, 1, 8)):
            self.assertEqual(self.sheets(path, start, 0.5), [[first, second, 14]], start)

    def test_a_whole_file_keeps_its_boundaries_too(self):
        path = self.file("a.mp4", 90)
        for start, first in ((self.BELOW, 1), (self.AT, 2), (self.ABOVE, 2)):
            self.assertEqual(self.sheets(path, start, 3.0, whole=True, expected_s=3.0)[0][0], first, start)

    def test_source_windows_take_one_call_each_at_exact_boundaries(self):
        path = self.file("long.mp4", 750)  # 25 s
        cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}
        for start, end, calls in ((self.AT, 11.5 + self.AT, 1), (0.1, 23.6, 2), (0.0, 11.75, 1),
                                  (0.0, math.nextafter(12.0, 13), 2)):
            with patch("ingest.FFMPEG", FF), patch("publish.run_claude", return_value=json.dumps(ALLOW)) as ask:
                self.assertEqual(room.inspect(cfg, path, start, end)[:2], (True, ""), (start, end))
            length = fc.exact(end) - fc.exact(start)
            self.assertEqual((ask.call_count, math.ceil(length / 12)), (calls, calls), (start, end))
        # exactly 12 s, with a new picture in its last quarter second: held, not given a second call
        self.assertEqual(fc.exact(12 + self.AT) - fc.exact(self.AT), 12)
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", side_effect=AssertionError) as ask:
            ok, why, code = room.inspect(cfg, path, self.AT, 12 + self.AT)
        self.assertEqual((ok, code, ask.call_count), (None, "coverage", 0))
        self.assertIn("one more sheet", why)


class BaselineCap(Case):
    """Never more calls than the earlier sampler's float loop made for the same supplied values."""

    def setUp(self):
        super().setUp()
        self.cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}

    def held_without_a_call(self, path, start, end, words):
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", side_effect=AssertionError("a visual call")) as ask:
            ok, why, code = room.inspect(self.cfg, path, start, end)
        self.assertEqual((ok, code, ask.call_count), (None, "coverage", 0), why)
        self.assertIn(words, why)

    def test_the_cap_is_the_old_loop_on_the_values_as_given(self):
        for start, end, windows in ((0.3 - 0.2, 12.1, 1), (0.1, 12.1, 1), (0, 1, 1), (0, 24, 2), (0.0, 24.5, 3),
                                    (Fraction(1, 15), Fraction(181, 15), 1), (0, Fraction(121, 10), 2),
                                    (0.0, math.nextafter(12.0, 13), 2), (0, 3600, 300)):
            self.assertEqual(fc.baseline_windows(start, end), windows, (start, end))

    def test_exact_coverage_past_the_cap_is_held_before_any_call(self):
        path = self.file("long.mp4", 750)
        start = 0.3 - 0.2  # just under 0.1: start + 12 is 12.1 in floats, a little short of it exactly
        self.assertEqual((start + 12, math.ceil((fc.exact(12.1) - fc.exact(start)) / 12)), (12.1, 2))
        self.held_without_a_call(path, start, 12.1, "one more sheet")
        with self.assertRaisesRegex(fc.QAError, "one more sheet"):
            fc.Coverage(FF, path, start, 12.1).prepare()

    def test_windows_that_do_not_advance_are_held(self):
        start = float(2 ** 57)  # adding 12 changes nothing here
        with self.assertRaisesRegex(fc.QAError, "don't advance"):
            fc.baseline_windows(start, start + 64)
        self.held_without_a_call(self.file("a.mp4", 30), start, start + 64, "advance")

    def test_a_larger_cap_adds_no_sheet(self):
        line = fc.Timeline(FF, self.file("a.mp4", 90))
        self.assertEqual(len(fc.plan(line, Fraction(0), Fraction(3), cap=5)), 1)


class AudioTail(Case):
    """3.00 s of picture and 3.20 s of sound: only unbroken sound explains the time after the picture."""

    def made(self, name, keep=None) -> Path:
        path = self.dir / name
        ffmpeg("-i", self.file("picture.mp4", 90), "-f", "lavfi", "-i", "sine=r=48000:d=3.2",
               *(["-af", f"aselect='{keep}'"] if keep else []), "-map", "0:v", "-map", "1:a", "-c:v", "copy",
               "-c:a", "aac", path)
        return path

    def inspect(self, path, reply, *span):
        cfg = {"data": self.dir, "broll": {"locker_room_exclusion": True}}
        with patch("ingest.FFMPEG", FF), patch("publish.run_claude", side_effect=reply) as ask:
            return room.inspect(cfg, path, *span), ask.call_count

    def test_a_break_in_the_tail_holds_without_a_call(self):
        path = self.made("broken.mp4", "lt(t,2.95)+gte(t,3.15)")
        line = fc.Timeline(FF, path)
        self.assertEqual(len(line.audio_spans()), 2)
        self.assertFalse(line.heard(Fraction(3), Fraction(3)))  # nothing at the 3.00 s target
        self.assertGreater(line.audio_end(), Fraction("3.15"))
        for span in ((0.0, 3.2), ()):
            (ok, why, code), calls = self.inspect(path, AssertionError("a visual call"), *span)
            self.assertEqual((ok, code, calls), (None, "coverage", 0), why)

    def test_unbroken_sound_reaches_exactly_as_far_as_it_is_decoded(self):
        path = self.made("whole.mp4")
        line = fc.Timeline(FF, path)
        end = line.audio_end()
        self.assertTrue(line.heard(line.video_end, end))
        self.assertFalse(line.heard(line.video_end, end + Fraction(1, 48000)))
        self.assertTrue(fc.plan(line, Fraction(0), Fraction("3.2")))
        (ok, why, _), calls = self.inspect(path, lambda *a, **k: json.dumps(ALLOW), 0.0, 3.2)
        self.assertEqual((ok, calls), (True, 1), why)


if __name__ == "__main__":
    unittest.main()
