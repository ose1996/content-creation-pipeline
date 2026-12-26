"""What the listener does around the agents: leftover processes, pauses, chores, Drive, results, backup and cleanup.
Claude, Drive and Metricool are replaced by stand-ins; nothing leaves the Mac.

Run: .venv/bin/python -m unittest tests.test_upkeep
"""
import contextlib
from datetime import date, datetime, timedelta, timezone
import gzip
import io
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from PIL import ExifTags, Image
import pillow_heif

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cards.agents import label, label_tools, runner
from cards.agents.providers import claude_code
from cards.db import backup, server
from cards.interfaces import cli
from cards.media import drive, media, results
from cards.runtime import chores, launcher, listener, procs, service
from tests import test_cards, test_listener

from tests.test_cards import FFMPEG, film, setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)
from tests.test_listener import alive

pillow_heif.register_heif_opener()


class Base(test_listener.Base):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(dir=self.home))
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", str(self.tmp)])
        for f in ("detached", "profile.json"):
            (self.home / f).unlink(missing_ok=True)

    def program(self, name, text):
        f = self.tmp / name
        f.write_text(f"#!{sys.executable}\n{text}")
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
        return str(f)


class Leftovers(Base):
    def pids(self):
        return [int(p) for p in (self.home / "detached").read_text().split()]

    def test_helpers_that_detach_are_found_and_stopped(self):
        self.roles(only=["editor"])
        self.plan(editor=["detach"])
        card = self.pick()
        li = self.listen()
        self.until(lambda: (self.home / "detached").exists() and len(self.pids()) == 2, step=li.step)
        self.assertTrue(all(map(alive, self.pids())))
        self.idle(li)
        self.assertEqual(self.state(card), ("open", 4, 1))
        self.assertFalse(any(map(alive, self.pids())))

    def test_only_processes_with_our_tag_are_stopped(self):
        li = self.listen()
        sleep = [sys.executable, "-c", "import time; time.sleep(60)"]
        ours = subprocess.Popen(sleep, env={**os.environ, procs.TAG: procs.tag(self.home, 999)}, start_new_session=True)
        others = [subprocess.Popen(sleep, start_new_session=True),
                  subprocess.Popen(sleep, env={**os.environ, procs.TAG: procs.tag(Path("/another/home"), 999)}, start_new_session=True),
                  subprocess.Popen([*sleep, f"{procs.TAG}={procs.tag(self.home, 999)}"], start_new_session=True)]   # only mentions it
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in (ours, *others)])
        time.sleep(0.3)
        li.strays()
        self.assertEqual(ours.wait(5), -15)
        self.assertEqual([p.poll() for p in others], [None] * 3)

    def test_the_admin_hears_of_one_that_will_not_stop(self):
        li = self.listen()
        with mock.patch.object(procs, "stop", return_value={4242: "x"}):
            li.stop_all({4242: "x"})
        self.assertIn("4242", self.sql("select payload ->> 'reason' from events where type = 'needs.admin' order by id desc limit 1")[0][0])

    def test_dropping_a_clip_ends_its_agent(self):
        self.roles(only=["editor"], seconds=60)
        self.plan(editor=["hang"])
        card = self.pick()
        li = self.listen()
        self.until((self.home / "hung").exists, step=li.step)
        pids = [int(p) for p in (self.home / "hung").read_text().split()]
        self.decide(card, "drop")
        with mock.patch.object(listener, "GRACE", 0.5):
            self.until(lambda: not li.jobs, 15, li.step)
        self.assertFalse(any(map(alive, pids)))
        self.assertEqual((self.state(card)[0], self.runs(card)), ("dropped", [("editor", "interrupted")]))


class Pausing(Base):
    def test_a_usage_limit_puts_the_work_back(self):
        self.roles(only=["editor"])
        self.plan(editor=["limit", "punch"])
        card = self.pick()
        li = self.listen()
        self.idle(li)
        self.assertEqual((self.state(card), self.runs(card)), (("open", 3, 1), [("editor", "paused")]))
        with server.connect("cards_admin", row_factory=cli.dict_row) as con:
            self.assertIn("Out of usage", str(cli.alerts(con)))
        self.call("cards_admin", "resume_now")
        self.idle(li)
        self.assertEqual(self.state(card), ("open", 4, 1))

    def test_low_disk_holds_the_editor_until_there_is_room(self):
        self.roles(only=["editor"])
        card = self.pick()
        li = self.listen()
        with mock.patch.object(listener, "MIN_FREE", 1e18):
            li.step()
            self.assertEqual((li.jobs, self.state(card)), ({}, ("open", 3, 1)))
        self.idle(li)
        self.assertEqual(self.state(card), ("open", 4, 1))

    def test_a_missing_brief_is_said(self):
        class NoBrief:
            def execute(self, q, *_):
                return mock.Mock(fetchone=lambda: {"n": 0, "daily_runs": 40}, fetchall=list, __iter__=lambda s: iter(())) if "briefs" in q or "runs_today" in q else Empty()

        class Empty(list):
            def fetchone(self):
                return None
        self.assertIn("no brief", str(cli.alerts(NoBrief())))

    def test_the_listener_runs_media_work_at_full_speed(self):
        self.assertEqual(service.plist()["ProcessType"], "Interactive")


class Runner(Base):
    """The runner and its Claude Code provider against a stand-in that prints what Claude Code 2.1.358 really printed, or is documented to print."""

    def run_(self, *events, code=0, model="claude-opus-5-6"):
        lines = "\n".join(json.dumps(e) for e in events)
        program = self.program("claude", f"import sys\nprint({lines!r})\nsys.exit({code})")
        with mock.patch.dict(os.environ, {"CARDS_CLAUDE": program}):
            return runner.run(runner.Job("task", model, self.tmp / "s", self.tmp / "m", 1, self.tmp, "x"))

    def said(self, text="hi", model="claude-opus-5-6", **more):
        return {"type": "assistant", "message": {"model": model, "content": [{"type": "text", "text": text}]}, **more}

    END = {"type": "result", "subtype": "success", "is_error": False, "result": "ok", "total_cost_usd": 0.2, "num_turns": 4, "session_id": "s"}
    BAD = {**END, "is_error": True}

    def test_a_good_run_reports_model_cost_and_turns(self):
        got = self.run_(self.said(), self.END)
        self.assertEqual((got["model"], got["cost"], got["turns"]), ("claude-opus-5-6", 0.2, 4))

    def test_a_run_reports_its_tokens_for_the_log(self):
        usage = {"input_tokens": 12, "output_tokens": 2584, "cache_read_input_tokens": 92436, "cache_creation_input_tokens": 24036}
        logged = runner.record(self.run_(self.said(), {**self.END, "usage": usage}), "claude-opus-5-6", "success")
        self.assertEqual([logged[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "model_used", "cost_usd")],
                         [12, 2584, 92436, 24036, "claude-opus-5-6", 0.2])
        self.assertTrue(logged["transcript"].endswith("x.jsonl"))

    def test_causes_outside_the_agent_are_told_apart(self):
        fake = "<synthetic>"
        reset = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1798168800}}
        cases = {"signed_out": [self.said("Not logged in · Please run /login", fake, error="authentication_failed")],
                 "model": [self.said("There's an issue with the selected model (x).", fake, error="model_not_found")],
                 "usage_limit": [reset, self.said("You've hit your limit", fake, error="rate_limit")],
                 "outage": [self.said("API Error: 529 Overloaded", fake, error="server_error")]}
        for kind, events in cases.items():
            with self.assertRaises(runner.Paused) as e:
                self.run_(*events, self.BAD, code=1)
            self.assertEqual(e.exception.kind, kind)
            self.assertEqual(e.exception.retry_at, 1798168800 if kind == "usage_limit" else None)

    def test_another_model_answering_is_never_accepted(self):
        with self.assertRaises(runner.Paused) as e:
            self.run_(self.said(model="claude-sonnet-5-6"), self.END)
        self.assertEqual(e.exception.kind, "model")

    def test_a_hiccup_it_recovered_from_and_an_ordinary_crash_are_not_pauses(self):
        self.run_(self.said("Overloaded", "<synthetic>", error="server_error"), self.said(), self.END)
        self.assertEqual(self.run_(self.said(), {**self.BAD, "subtype": "error_max_budget_usd", "result": ""}, code=1)["code"], 1)

    def test_an_unknown_provider_is_refused(self):
        with self.assertRaisesRegex(ValueError, "No provider called"):
            runner.run(runner.Job("task", "m", Path("s"), Path("c"), 1, self.tmp, "x"), provider="nobody")

    def test_the_agent_gets_nothing_but_its_tools(self):
        with mock.patch.dict(os.environ, {procs.TAG: "t", "SECRET": "x"}):
            cmd = claude_code.command(runner.Job("task", "m", Path("s"), Path("c"), 1, Path("f"), "x"))
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn(f"{procs.TAG}=t", cmd)
        self.assertNotIn("SECRET", " ".join(cmd))


class Drive(Base):
    RCLONE = """
import json, shutil, sys, os
root = {root!r}
a = [x for x in sys.argv[1:] if not x.startswith('--')]
open(root + '/calls', 'a').write(' '.join(sys.argv[1:]) + '\\n')
here = root + '/' + a[1].split(':', 1)[1]
if a[0] == 'lsjson':
    print(open(here + '/list.json').read())
elif a[0] == 'copyto':
    shutil.copy(here, a[2])
else:
    sys.exit(9)
"""

    def setUp(self):
        super().setUp()
        self.cloud = self.tmp / "cloud"
        for d in ("Lives", "Broll"):
            (self.cloud / d).mkdir(parents=True)
            (self.cloud / d / "list.json").write_text("[]")
        (self.home / "profile.json").write_text(json.dumps({"drive": {"remote": "r", "folders": [
            {"path": "Lives", "kind": "live"}, {"path": "Broll", "kind": "broll"}]}}))
        patch = mock.patch.dict(os.environ, {"CARDS_RCLONE": self.program("rclone", self.RCLONE.format(root=str(self.cloud)))})
        patch.start()
        self.addCleanup(patch.stop)
        if not FFMPEG.exists():
            self.skipTest("no ffmpeg: set CARDS_FFMPEG")
        self.speech = mock.patch.object(media, "transcribe", return_value=[[0, 1, "Keep the heel down"]])
        self.heard = self.speech.start()
        self.addCleanup(self.speech.stop)

    def put(self, folder, name, tone, minutes_ago=60, **wrong):
        f = self.cloud / folder / name
        film(f, 2, tone=tone)
        listed = json.loads((self.cloud / folder / "list.json").read_text())
        when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
        listed.append({"ID": f"id-{name}", "Name": name, "Path": name, "Size": f.stat().st_size, "ModTime": when.isoformat(),
                       "Hashes": {"sha256": media.sha256(f)}, **wrong})
        (self.cloud / folder / "list.json").write_text(json.dumps(listed))
        return media.sha256(f)

    def fetch(self):
        with server.connect("cards_listener") as con:
            return chores.fetch(con)

    def test_new_videos_are_fetched_once_transcribed_and_added(self):
        live, pose = self.put("Lives", "a.mp4", 300), self.put("Broll", "top 185.mp4", 400)
        self.put("Lives", "uploading.mp4", 500, minutes_ago=0)
        self.assertEqual(self.fetch(), "2 new")
        self.assertEqual(self.fetch(), "0 new")
        (source, kind, path), = self.sql("select id, kind, path from sources where content_hash = %s", live)
        self.assertEqual(kind, "live")
        self.assertEqual(Path(path).stat().st_mode & 0o222, 0)       # an original is never written to
        self.assertEqual(self.sql("select words from lines where source_id = %s", source), [("Keep the heel down",)])
        self.assertEqual(self.sql("select type from events where source_id = %s", source), [("source.received",)])
        self.assertEqual(self.sql("select f.kind, f.view, f.details from footage f join sources s on s.id = f.source_id where s.content_hash = %s", pose),
                         [("other", None, {"unlabelled": True})])     # a file's name says nothing: the Labeler looks
        self.assertEqual(self.sql("select e.type from events e join sources s on s.id = e.source_id where s.content_hash = %s", pose), [("source.added",)])
        self.assertEqual(self.heard.call_count, 1)
        self.assertNotRegex((self.cloud / "calls").read_text(), r"(?m)^(?!lsjson|copyto).")

    def test_a_broken_file_is_tried_three_times_and_holds_nothing_up(self):
        self.put("Lives", "bad.mp4", 310, Hashes={"sha256": "0" * 64})
        self.put("Lives", "good.mp4", 320)
        for _ in range(3):
            with self.assertRaisesRegex(ValueError, "bad.mp4 did not arrive complete"):
                self.fetch()
        self.assertEqual(self.fetch(), "0 new")
        self.assertEqual(self.sql("select state from arrivals where name = 'good.mp4'"), [("done",)])
        self.assertIn("bad.mp4", self.sql("select payload ->> 'reason' from events where type = 'needs.admin' order by id desc limit 1")[0][0])

    def test_cleanup_removes_only_what_drive_has_and_never_a_kind_it_keeps(self):
        shas = {n: self.put("Broll", n, tone) for n, tone in (("bench.mp4", 610), ("back.mp4", 620), ("gone.mp4", 630), ("needed.mp4", 640))}
        self.fetch()
        rows = {n: self.sql("select id, path from sources where content_hash = %s", h)[0] for n, h in shas.items()}
        listed = [f for f in json.loads((self.cloud / "Broll/list.json").read_text()) if f["Name"] != "gone.mp4"]
        (self.cloud / "Broll/list.json").write_text(json.dumps(listed))
        self.pick(plan={**test_cards.PLAN, "stretches": [{"source": rows["needed.mp4"][0], "start_s": 0, "end_s": 1, "use": "picture"}]})
        self.sql("select cards.add_footage(%s, 'bake', 0, 1, 'a round loaf', 'top')", rows["back.mp4"][0])         # the pack keeps bakes

        def clean():
            with server.connect("cards_listener") as con:
                chores.cleanup(con)
            return {n: Path(p).exists() for n, (_, p) in rows.items()}
        self.assertEqual(set(clean().values()), {True})              # too new
        self.sql("update sources set received_at = now() - interval '30 days' returning 1")
        self.assertEqual(set(clean().values()), {True})              # nobody has looked at them yet
        self.sql("update sources set labeled_at = now() where kind = 'broll' returning 1")
        self.assertEqual(clean(), {"bench.mp4": False, "back.mp4": True, "gone.mp4": True, "needed.mp4": True})
        self.assertIn("bench.mp4", (self.home / "logs/cleanup.log").read_text())
        path, origin = self.sql("select path, origin from sources where id = %s", rows["bench.mp4"][0])[0]
        drive.bring_back({"path": path, "sha256": shas["bench.mp4"], "origin": origin})
        self.assertEqual(media.sha256(path), shas["bench.mp4"])

    CLAUDE = """
import json, sys
a = sys.argv
env = json.load(open(a[a.index('--mcp-config') + 1]))['mcpServers']['clip']['env']
open({log!r}, 'a').write(env['WHO'] + '\\n')
said = json.load(open({plan!r}))
if said == 'limit':
    print(json.dumps({{"type": "assistant", "error": "rate_limit", "message": {{"model": "<synthetic>", "content": [{{"type": "text", "text": "You have hit your usage limit"}}]}}}}))
    sys.exit(1)
if said:
    open(env['VDIR'] + '/answer.json', 'w').write(json.dumps(said))
"""

    def label(self, said):
        (self.tmp / "said.json").write_text(json.dumps(said))
        program = self.program("claude", self.CLAUDE.format(log=str(self.tmp / "asked"), plan=str(self.tmp / "said.json")))
        with mock.patch.dict(os.environ, {"CARDS_CLAUDE": program}), server.connect("cards_listener") as con:
            return label.label(con)

    def rows(self, sha256):
        return self.sql("""select f.id, f.kind, f.start_s::float, f.end_s::float, f.label, f.view, f.details, f.filmed_at from footage f
                           join sources s on s.id = f.source_id where s.content_hash = %s order by f.start_s""", sha256)

    def test_new_footage_is_labelled_once_and_the_admin_answers_what_is_unclear(self):
        self.sql("update sources set labeled_at = now() where kind = 'broll' returning 1")
        pose = self.put("Broll", "IMG_0777.mov", 710)
        self.fetch()
        with self.assertRaises(runner.Paused):                       # out of usage: it waits, and nobody failed
            self.label("limit")
        with self.assertRaisesRegex(ValueError, "no answer was given"):
            self.label(None)
        self.assertEqual(self.sql("select label_tries from sources where content_hash = %s", pose), [(1,)])
        front = {"kind": "bake", "start": 0, "end": 1, "label": "round loaf on a board", "view": "top", "outfit": "grey apron", "others": "none"}
        press = {"kind": "process", "start": 1, "end": 2, "label": "kneading", "outfit": "", "others": "none", "question": "Which flour is this?"}
        self.assertEqual(self.label([front, press]), "1 labelled")
        self.assertEqual(self.label([front]), "0 labelled")
        a, b = self.rows(pose)
        self.assertEqual(a[1:7], ("bake", 0, 1, "round loaf on a board", "top", {"outfit": "grey apron", "others": "none"}))
        self.assertEqual((b[1:6], b[6]["question"]), (("process", 1, 2, "kneading", None), "Which flour is this?"))
        self.assertIsNone(a[7])                                      # the upload day is not the day it was filmed
        source = self.sql("select id from sources where content_hash = %s", pose)[0][0]
        calls = self.sql("select ended from inference where role = 'labeler' and source_id = %s order by id", source)
        self.assertEqual(len(calls), 3)                              # the pause too; the fourth time nothing was asked
        self.assertTrue(calls[0][0].startswith("paused"))

        def told():
            with server.connect("cards_admin", row_factory=cli.dict_row) as con:
                return [t for _, t in cli.alerts(con) if "IMG_0777" in t]
        self.assertEqual(len(told()), 2)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_label(mock.Mock(footage=b[0], label="Kneading rye"))
            cli.cmd_filmed(mock.Mock(footage=a[0], day=date(2019, 5, 30)))
        self.assertEqual(told(), [])
        a, b = self.rows(pose)
        self.assertEqual((a[7].date(), a[6]["filmed_on"], b[4], "question" in b[6]), (date(2019, 5, 30), "2019-05-30", "Kneading rye", False))

    def test_a_photo_is_turned_the_right_way_up(self):
        f, out, exif = self.home / "turned.jpg", self.home / "upright.jpg", Image.Exif()
        exif[ExifTags.Base.Orientation] = 6                       # as a phone held upright writes it
        Image.new("RGB", (321, 240), "red").save(f, exif=exif)
        self.assertEqual(chores._upright(f, out), "")
        with Image.open(out) as im:
            self.assertEqual(im.size, (240, 320))                 # and even sides
        f.write_bytes(b"not a photo")
        with self.assertRaisesRegex(ValueError, "not a photo that can be read"):
            chores._upright(f, out)

    def test_a_photo_comes_in_as_footage_with_the_day_it_was_taken(self):
        self.sql("update sources set labeled_at = now() where kind = 'broll' returning 1")
        for name, when in (("IMG_1.JPG", "2019:05:30 10:23:49"), ("IMG_2.HEIC", None)):
            f = self.cloud / "Broll" / name
            subprocess.run([FFMPEG, "-loglevel", "error", "-y", "-ss", "0.5", "-i", self.film(when), "-frames:v", "1", f"{f}.jpg"], check=True)
            if when:                                                 # the camera's date, as an iPhone writes it in the photo
                tag = lambda n, kind, count, value: struct.pack("<HHII", n, kind, count, value)
                exif = b"II*\0" + struct.pack("<IH", 8, 1) + tag(0x8769, 4, 1, 26) + bytes(4) + struct.pack("<H", 1) + tag(0x9003, 2, 20, 44) + bytes(4) + when.encode() + b"\0"
                raw = Path(f"{f}.jpg").read_bytes()
                f.write_bytes(raw[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 8) + b"Exif\0\0" + exif + raw[2:])
            else:
                with Image.open(f"{f}.jpg") as im:
                    im.save(f, format="HEIF")
            listed = json.loads((self.cloud / "Broll/list.json").read_text())
            listed.append({"ID": f"id-{name}", "Name": name, "Path": name, "Size": f.stat().st_size, "ModTime": "2026-12-25T21:09:10Z", "Hashes": {"sha256": media.sha256(f)}})
            (self.cloud / "Broll/list.json").write_text(json.dumps(listed))
            (self.cloud / "Lives/list.json").write_text(json.dumps([{**listed[0], "ID": "elsewhere"}]))           # only B-roll takes photos
        self.assertEqual((self.fetch(), self.fetch()), ("2 new", "0 new"))
        got = {o["photo"]: (h, p) for h, p, o in self.sql("select content_hash, path, origin from sources where origin ? 'photo'")}
        self.assertEqual({n: media.camera_date(*x) for n, x in got.items()}, {"IMG_1.JPG": "2019-05-30", "IMG_2.HEIC": None})
        self.assertEqual({round(media.shape(p)["duration"]) for _, p in got.values()}, {chores.PHOTO_SECONDS})
        said = {"kind": "bake", "start": 0, "end": 10, "label": "round loaf on a board", "view": "top", "outfit": "", "others": "none"}
        self.assertEqual(self.label([said]), "2 labelled")
        row, = self.rows(got["IMG_1.JPG"][0])
        self.assertEqual((row[4], row[6]["photo"], str(row[7].date())), ("PHOTO: round loaf on a board", True, "2019-05-30"))
        self.assertIsNone(self.rows(got["IMG_2.HEIC"][0])[0][7])

    def film(self, tone):
        f = self.tmp / "picture.mp4"
        film(f, 2, tone=300 if tone else 900, size="270x480" if tone else "360x640")
        return f

    def test_answers_that_cannot_be_right_are_refused(self):
        lift = {"kind": "process", "start": 1, "end": 5, "label": "shaping"}
        for rows, photo, why in (([lift], False, None), ([], False, "1 to 20"), ([{**lift, "end": 11}], False, "between 0 and 10.0"), ([{**lift, "label": " "}], False, "no label"),
                                 ([{**lift, "kind": "bake"}], False, "say which view it is: top, side, cut"), ([{**lift, "view": "top"}], False, "has no view"),
                                 ([{**lift, "kind": "dance"}], False, "the kind is one of"), ([lift, {**lift, "start": 4, "end": 8}], False, "overlap"),
                                 ([lift], True, "this is a photo")):
            got = "; ".join(label_tools.faults(rows, 10, photo))
            self.assertTrue(why in got if why else not got, (rows, got))


class Results(Base):
    WANT = {"tiktok": {"brandId": "1", "from": "a", "to": "b", "metrics": ["TKPO02"]}}

    def stream(self, tools=(results.READ,), args=None, rows=(["20261223200435", "https://www.tiktok.com/@x/video/77?utm=1"],), count=1):
        f = self.tmp / "s.jsonl"
        answer = json.dumps({"headers": [{"columns": ["TKPO02", "TKPO03"], "rowCount": count}], "rows": list(rows)})
        f.write_text("\n".join(json.dumps(e) for e in (
            {"type": "system", "subtype": "init", "tools": list(tools)},
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "1", "name": results.READ, "input": args or self.WANT["tiktok"]}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "1", "content": [{"type": "text", "text": answer}]}]}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "The views are 1,000,000"}]}})))
        return f

    def test_numbers_come_from_the_servers_answer_only(self):
        rows = results.answers(self.stream(), self.WANT)["tiktok"]
        post, = results.posts("tiktok", rows, "America/New_York")
        self.assertEqual((post["posted_at"], post["numbers"]), ("2026-12-23T20:04:35-05:00", {}))

    def test_anything_unexpected_is_refused(self):
        for bad in ({"tools": (results.READ, "mcp__metricool__createScheduledPost")}, {"args": {**self.WANT["tiktok"], "brandId": "2"}}, {"count": 2}):
            with self.assertRaises(ValueError):
                results.answers(self.stream(**bad), self.WANT)
        with self.assertRaisesRegex(ValueError, "no answer for: youtube"):
            results.answers(self.stream(), {**self.WANT, "youtube": {}})

    def test_the_newest_reported_follower_count_is_used(self):
        rows = [{"TKEV07": "1318.0", "TKEV16": None, "evdate": "20261223"}, {"TKEV07": None, "TKEV16": "0.0", "evdate": "20261224"}]
        self.assertEqual(results.account("tiktok", rows), {"followers": 1318.0, "followers_on": "20261223", "gained": 0.0, "gained_on": "20261224"})


class Chores(Base):
    def test_a_chore_runs_on_time_and_a_failure_is_tried_again_later(self):
        (self.home / "agents.json").write_text('{"chores": {"results": 3600}}')          # there is no profile, so it fails
        self.sql("delete from chores returning 1")
        li = self.listen()

        def once():
            li.due.clear()
            li.step()
            self.until(lambda: not li.chore, step=li.step)
            return self.sql("select failures, error from chores where name = 'results'")[0]
        self.assertEqual(once(), (1, "profile.json has no Metricool brand"))
        self.assertEqual(once()[0], 1)                                                    # not yet
        for n in (2, 3):
            self.sql("update chores set started_at = now() - interval '30 minutes' returning 1")
            self.assertEqual(once()[0], n)
        self.assertIn("results job failed 3 times", str(self.sql("select payload from events where type = 'needs.admin' order by id desc limit 1")))

    def test_old_conversations_are_compressed_and_kept(self):
        source = self.source()
        self.sql("update sources set labeled_at = now() - interval '20 days' where id = %s returning 1", source)
        fresh = source + 1000                                                             # labelled just now, or not at all
        logs = []
        for s in (source, fresh):
            (self.home / "labels" / str(s)).mkdir(parents=True, exist_ok=True)
            logs.append(self.home / "labels" / str(s) / "labeler.jsonl")
            logs[-1].write_text('{"type": "result"}\n' * 500)
        with server.connect("cards_listener") as con:
            chores.cleanup(con)
        self.assertFalse(logs[0].exists())
        with gzip.open(f"{logs[0]}.gz", "rt") as f:
            self.assertEqual(f.read(), '{"type": "result"}\n' * 500)
        self.assertTrue(logs[1].exists())

    def test_usage_adds_up_calls_tokens_and_cost(self):
        with server.connect("cards_listener") as con:
            for role, cost in (("labeler", 0.5), ("labeler", 0.25), ("results", 1)):
                con.execute("select log_inference(null, %s)", [test_cards.Jsonb({"role": role, "model_asked": "m", "ended": "success",
                                                                                 "input_tokens": 10, "cache_read_tokens": 5, "cache_write_tokens": 1,
                                                                                 "output_tokens": 100, "cost_usd": cost})])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.cmd_usage(mock.Mock(by="role", days=7))
        rows = [line.split() for line in out.getvalue().splitlines()[1:]]
        self.assertEqual(rows, [["labeler", "2", "32", "200", "0.75"], ["results", "1", "16", "100", "1.00"], ["all", "3", "48", "300", "1.75"]])

    def test_broken_settings_are_refused(self):
        for bad in ({"chores": {"dance": 600}}, {"chores": {"fetch": 5}}, {"roles": {"publisher": {"seconds": 5}}}, {"roles": {"editor": {}}},
                    {"roles": {"second_look": {"seconds": 900}}}, {"roles": {"producer": {"seconds": 900, "passes": ["dance"]}}},
                    {"roles": {"editor": {"seconds": 900, "passes": ["second_look"]}}}, {"roles": {"producer": {"seconds": 900, "passes": []}}}):
            (self.home / "agents.json").write_text(json.dumps(bad))
            with self.assertRaises(ValueError, msg=bad):
                launcher.load()
        (self.home / "agents.json").write_text(json.dumps({"roles": {"producer": {"seconds": 900, "passes": ["second_look"]}}}))
        self.assertEqual(launcher.switches(launcher.load()["roles"]), {"producer.second_look": 900})
        (self.home / "agents.json").unlink()


class Backup(Base):
    def test_a_backup_restores_into_a_new_folder(self):
        card = self.ready("backed up")
        (self.home / "rules").mkdir(exist_ok=True)
        (self.home / "rules/words.md").write_text("Let the words breathe")
        backup.make()
        saved = max((self.home / "backups").iterdir())
        with subprocess.Popen(["/usr/bin/tar", "tzf", str(saved / "private.tar.gz")], stdout=subprocess.PIPE, text=True) as p:
            self.assertNotIn("secrets", p.stdout.read())
        want = self.sql("select (select count(*) from punches), (select count(*) from events)")
        with self.assertRaisesRegex(SystemExit, "not empty"):
            backup.restore(saved)
        with tempfile.TemporaryDirectory(dir="/tmp") as new, mock.patch.dict(os.environ, {"CARDS_HOME": new}):
            try:
                backup.restore(saved)
                self.assertEqual(server.pending(), [])
                self.assertEqual((Path(new) / "rules/words.md").read_text(), "Let the words breathe")
                with server.connect("postgres") as con:
                    self.assertEqual(con.execute("select (select count(*) from punches), (select count(*) from events)").fetchall(), want)
                with server.connect("cards_admin") as con:                                  # and it still works, with its rules
                    con.execute("select decide(%s, 1, 'pass')", [card])
                    with self.assertRaises(test_cards.psycopg.errors.InsufficientPrivilege):
                        con.execute("delete from punches")
            finally:
                server.stop()


class Baseline(unittest.TestCase):
    """ADR-0012: a database made by the migrations before the baseline is marked as at it only when its tables are the same as a new
    one's. Each test has a server of its own: the baseline alone, recorded under the old names, is such a database."""
    AFTER = [f.name for f in sorted(server.MIGRATIONS.glob("*.sql")) if f.name != server.BASELINE]

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        patch = mock.patch.dict(os.environ, {"CARDS_HOME": folder.name})
        patch.start()
        self.addCleanup(patch.stop)
        server.create()
        server.start()
        self.addCleanup(server.stop)
        server.migrate(upto=server.BASELINE)
        self.sql("delete from public.migrations")
        for name in server.BEFORE_BASELINE:
            self.sql("insert into public.migrations (name) values (%s)", name)
        self.sql("create function cards.set_model(p_role text, p_model text) returns void language sql as 'select'")

    def sql(self, q, *args):
        with server.connect("postgres") as con:
            cur = con.execute(q, list(args))
            return cur.fetchall() if cur.description else None

    def recorded(self):
        return {r[0] for r in self.sql("select name from public.migrations")}

    def test_the_same_database_is_marked_and_brought_up_to_date(self):
        self.assertEqual(server.migrate(), self.AFTER)
        self.assertIn(server.BASELINE, self.recorded())
        mine = server.schema()
        fresh = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(fresh.cleanup)
        with mock.patch.dict(os.environ, {"CARDS_HOME": fresh.name}):
            server.create()
            server.start()
            try:
                server.migrate()
                new = server.schema()
            finally:
                server.stop()
        self.assertEqual(mine, new)

    def test_a_different_database_is_not_marked_and_nothing_changes(self):
        self.sql("alter table cards.settings add column extra int")
        with self.assertRaisesRegex(SystemExit, "differs from the baseline(.|\\n)*extra integer"):
            server.migrate()
        self.assertNotIn(server.BASELINE, self.recorded())
        self.assertEqual(self.sql("select count(*) from pg_proc where proname = 'set_model' and pronargs = 2"), [(1,)])   # untouched

    def test_the_same_tables_in_another_order_are_the_same(self):
        def dump(*names, end=True):
            text = "SET x = 0;\n\n" + "".join(f"--\n-- Name: {n}; Type: TABLE; Schema: cards; Owner: cards_owner\n--\n\nCREATE TABLE cards.{n} (\n    a int\n);\n\n" for n in names)
            text += "--\n-- Name: f(); Type: FUNCTION; Schema: cards; Owner: cards_owner\n--\n\nCREATE FUNCTION cards.f() RETURNS int\n"
            return mock.Mock(stdout=text + ("--\n-- PostgreSQL database dump complete\n--\n" if end else ""))
        with mock.patch.object(server.subprocess, "run", side_effect=[dump("a", "b"), dump("b", "a", end=False), dump("a", "c")]):
            one, other, third = (server.schema(tables_only=True) for _ in range(3))
        self.assertEqual(one, other)          # how a database made by the old migrations dumped its tables
        self.assertNotEqual(one, third)
        self.assertNotIn("FUNCTION", "".join(one))

    def test_a_database_older_than_the_baseline_is_refused(self):
        self.sql("delete from public.migrations where name = '0012_telegram.sql'")
        with self.assertRaisesRegex(SystemExit, "older than the baseline"):
            server.migrate()

    def test_the_functions_in_the_database_are_the_ones_in_the_files(self):
        import re
        server.migrate()
        files = {m.lower() for f in server.FUNCTIONS.glob("*.sql") for m in re.findall(r"^CREATE OR REPLACE FUNCTION cards\.(\w+)\(", f.read_text(), re.M)}
        have = {r[0] for r in self.sql("""select p.proname from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'cards'""")}
        self.assertEqual(have, files)


if __name__ == "__main__":
    unittest.main()
