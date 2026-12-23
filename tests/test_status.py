"""OF-014 status board from temporary records only."""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import logbook  # noqa: E402
import notion_api  # noqa: E402
import render_incidents  # noqa: E402
import status  # noqa: E402
import watcher_health  # noqa: E402
from test_dot_requests import ROW, config  # noqa: E402

def node():
    """A node that runs on this machine and understands the page's and the fake page's syntax (15 or newer)."""
    found = [shutil.which("node"), *map(str, sorted(Path.home().glob(".nvm/versions/node/v*/bin/node"), reverse=True))]
    for n in filter(None, found):
        r = subprocess.run([n, "--version"], capture_output=True, text=True)
        if not r.returncode and int(r.stdout.lstrip("v").split(".")[0]) >= 15:
            return n
    return None


NODE = node()

# just enough of a page to run its script: every element is a plain object, the data is handed over directly
FAKE_PAGE = """
const els = {}; const el = () => ({innerHTML:"", textContent:"", hidden:false, dataset:{}, remove(){},
  addEventListener(type, f){ this.on = f; }});
globalThis.window = globalThis;
globalThis.document = {getElementById: i => els[i] ??= el(), querySelectorAll: () => [], createElement: el,
  body: {appendChild(){}}, title: ""};
globalThis.setInterval = () => 0;
"""


def run_page(test, body: str):
    """The page's own script on the fake page, then `body`, which prints one JSON value."""
    script = status.PAGE.split("<script>")[1].split("</script>")[0]
    r = subprocess.run([NODE, "-"], input=FAKE_PAGE + script + "\n" + body, capture_output=True, text=True,
                       timeout=30, cwd=test.root)
    test.assertEqual(r.returncode, 0, r.stderr)
    return json.loads(r.stdout)


def snapshot(**over) -> dict:
    d = {"name": "Generic", "updated": "8:00:00 PM", "at": int(time.time()), "now": [], "busy": False,
         "progress": None, "beat": [], "posts": [], "voiceovers": [], "lives": [], "ready": [], "broll": [],
         "activity": [], "usage": None}
    d.update(over)
    return d


def item(key, bucket, **over) -> dict:
    d = {"id": key, "bucket": bucket, "title": "title " + key, "owner": "Sam", "next": "do " + key, "result": "",
         "age": None, "attempt": "", "revision": None, "link": "", "timeline": [], "proof": "", "alert": False}
    d.update(over)
    return d


def board(items) -> dict:
    return {"names": {"needs": "Needs Sam", "working": "Working", "waiting": "Waiting for Kit",
                      "trouble": "Technical trouble", "done": "Completed"},
            "items": items, "sources": [], "reviews": {"posts": 0, "candidates": 0}, "baseline": None,
            "cleanup": None, "remote": [], "inventory": None, "test_alert": None, "metrics": {}}


# just enough of the DOM for morph(): elements with attributes, text nodes, ordered children
FAKE_NODES = """
const text = d => ({nodeType: 3, nodeName: "#text", data: d, childNodes: []});
const node = (name, attrs = {}, ...kids) => {
  const n = {nodeType: 1, nodeName: name, attrs: {...attrs}, childNodes: [],
    getAttribute(k) { return this.attrs[k] ?? null; }, setAttribute(k, v) { this.attrs[k] = v; },
    removeAttribute(k) { delete this.attrs[k]; }, hasAttribute(k) { return k in this.attrs; },
    get attributes() { return Object.entries(this.attrs).map(([name, value]) => ({name, value})); },
    removeChild(c) { this.childNodes.splice(this.childNodes.indexOf(c), 1); },
    insertBefore(c, ref) { const i = this.childNodes.indexOf(c); if (i >= 0) this.childNodes.splice(i, 1);
      this.childNodes.splice(ref ? this.childNodes.indexOf(ref) : this.childNodes.length, 0, c); }};
  n.childNodes.push(...kids);
  return n;
};
"""


@unittest.skipUnless(NODE, "node is needed to run the page's script")
class Page(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)

    def test_only_https_links_and_hostile_strings_stay_text(self):
        bad = ["javascript:alert(1)", "data:text/html,x", "http://plain.example", '"><img src=x>']
        posts = [{"id": str(i), "v": 1, "title": "<b>t</b>", "status": "s", "tone": '"><x', "file": "",
                  "updated": "", "card": u} for i, u in enumerate(bad + ["https://ok.example/card"])]
        items = [item("a", "needs", link="https://elsewhere.example/p/1"),
                 item("b", "needs", link="https://app.notion.com/p/abc", title="</script><img>")]
        out = run_page(self, f"window.showStatus({json.dumps(snapshot(posts=posts, board=board(items)))});\n"
                             "console.log(JSON.stringify([els.posts.innerHTML, els.items.innerHTML]));")
        html = "".join(out)
        self.assertEqual(sorted(re.findall(r'href="([^"]*)"', html)),
                         ["https://app.notion.com/p/abc", "https://ok.example/card"])
        self.assertEqual(html.count('rel="noopener noreferrer"'), 2)
        for raw in ("<img", "<b>t", "<x", "<script"):
            self.assertNotIn(raw, html)

    def test_current_tasks_and_progress_widgets_are_above_summary_and_history(self):
        running = snapshot(now=[{"what": "Checking cards", "since": "12:00"}],
                           progress={"post": "src_x", "pct": 42, "label": "Encoding"},
                           posts=[{"id": "src_x", "v": 1, "title": "Current edit", "status": "Rendering",
                                   "tone": "wait", "file": "", "updated": "", "card": ""}],
                           lives=[{"id": "live-x", "title": "Current live <clip>", "status": "Scanning", "tone": "wait",
                                   "updated": "", "progress": {"pct": 29, "label": "Checking frames"}},
                                  {"id": "old", "title": "Finished live", "status": "Decided", "tone": "ok", "updated": ""}],
                           board=board([item("pending", "working"), item("old", "done")]))
        idle = snapshot()
        actual = run_page(self, f"window.showStatus({json.dumps(running)});\n"
                          "const active = els.now.innerHTML;\n"
                          f"window.showStatus({json.dumps(idle)});\n"
                          "console.log(JSON.stringify([active, els.now.innerHTML]));")
        active, empty = actual
        for val in ("Current edit", "42%", "Current live &lt;clip&gt;", "29%", "Checking cards", "title pending"):
            self.assertIn(val, active)
        self.assertNotIn("Finished live", active)
        self.assertNotIn("title old", active)
        self.assertNotIn("Idle", active)
        self.assertIn("Idle", empty)
        self.assertNotIn("Current edit", empty)
        self.assertLess(status.PAGE.index("id=apps"), status.PAGE.index("id=now"))
        self.assertLess(status.PAGE.index("id=now"), status.PAGE.index("id=over"))
        self.assertLess(status.PAGE.index("id=s-deploy"), status.PAGE.index("id=over"))
        self.assertLess(status.PAGE.index("id=now"), status.PAGE.index("id=s-live"))

    def test_unfinished_lives_stay_visible_beyond_the_history_limit(self):
        data = self.root / "data"
        data.mkdir()
        history = {f"old-{i}": {"original": f"Old {i}", "received": f"2026-12-22T10:{i:02d}:00+00:00",
                                "status": "batched"} for i in range(7)}
        history["old-1"]["candidates"] = [{"id": "review", "title": "Still waiting for review"}]
        live_now = {"older-active": {"original": "Still transcribing", "received": "2026-12-20T10:00:00+00:00",
                                     "status": "received"}}
        (data / "live.json").write_text(json.dumps({"lives": {**history, **live_now}}))
        rows = status.lives(data)
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[0]["id"], "older-active")
        self.assertIsNotNone(rows[0]["progress"])
        self.assertEqual([r["id"] for r in rows[1:]], [f"old-{i}" for i in range(6, 0, -1)])
        self.assertTrue(rows[-1]["candidates"][0]["open"])

    def test_deployment_jobs_and_guard_status_show_without_creating_approval(self):
        d = snapshot(deployment_guard={"paused": True, "reason": "Paused for recovery."},
                     auto_deploy={"paused": "", "problem": None,
                                 "jobs": [{"state": "blocked", "candidate": "abcdef1234567890",
                                           "reason": "A check failed <unsafe>", "next": "Production checks",
                                           "at": "now", "refresh": False}]},
                     engineering={"pending": 0, "problem": None, "link": "file:///x/open.html"})
        found = run_page(self, f"""
window.showStatus({json.dumps(d)});
const blocked = [els.deployguard.hidden, els.deployguard.textContent, els.deployjobs.innerHTML, els.apps.hidden];
window.showGuard({{paused:false, reason:""}});
console.log(JSON.stringify([blocked, els.deployguard.hidden]));
""")
        row, cleared = found
        self.assertEqual((row[0], row[1], row[3], cleared), (False, "Paused for recovery.", True, True))
        self.assertIn("abcdef123456", row[2])
        self.assertIn("&lt;unsafe&gt;", row[2])
        self.assertNotIn("<unsafe>", row[2])

    def test_untrusted_or_missing_time_and_failed_loads_are_said(self):
        out = run_page(self, f"""
const seen = [], say = () => seen.push(els.alarm.textContent), good = {json.dumps(snapshot())};
const real = Date.now;
window.showStatus({{...good, at: undefined}}); say();
window.showStatus({{...good, at: "soon"}}); say();
window.showStatus({{...good, at: good.at + 3600}}); say();
window.showStatus(good); say();
Date.now = () => real() + 600000;
window.showStatus(good); say(); seen.push(els.upd.textContent);
console.log(JSON.stringify(seen));
""")
        self.assertTrue(all("UNKNOWN AGE" in x for x in out[:3]), out)
        self.assertIn("no valid timestamp", out[0])
        self.assertIn("future", out[2])
        self.assertEqual(out[3], "")
        self.assertIn("STALE", out[4])
        self.assertIn("10 min old", out[5])
        script = status.PAGE.split("<script>")[1].split("</script>")[0]
        js = (FAKE_PAGE + "const made = [], timers = []; document.body.appendChild = s => made.push(s);\n"
              "globalThis.setInterval = f => timers.push(f);\n" + script
              + "\nmade[0].onerror(); const a = els.alarm.textContent;\n"
              + f"window.showStatus({json.dumps(snapshot())}); const b = els.alarm.textContent;\n"
              + "timers[0](); made.filter(x => x.src.includes('status-data.js')).at(-1).onload(); console.log(JSON.stringify([a, b, els.alarm.textContent]));\n")
        r = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True, timeout=30, cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        first, then, again = json.loads(r.stdout)
        self.assertIn("UNAVAILABLE", first)
        self.assertEqual(then, "")
        self.assertIn("RELOAD FAILED", again)  # an onload that delivered nothing counts as a failure

    def test_unrecorded_values_are_unknown_not_zero(self):
        calls = {"calls": 2, "cost_usd": 0, "tokens": 40, "cost_unknown": 2, "tokens_unknown": 1}
        b = board([item("n", "needs")])
        b["remote"] = [{"name": "clip", "bytes": 0, "state": "verified", "verified_at": None}]
        out = run_page(self, f"""
window.showStatus({json.dumps(snapshot(board=b))});
const none = [els.use.innerHTML, els.items.innerHTML, els.bank.innerHTML, els.remote.innerHTML, els.totals.innerHTML];
window.showStatus({json.dumps(snapshot(usage={"today": calls, "week": calls, "steps": {}}))});
console.log(JSON.stringify([...none, els.use.innerHTML, els.board.hidden, els.work.className]));
""")
        use, items, bank, remote, totals, partial, hidden, work = out
        self.assertIn("unknown", use)
        self.assertNotIn("$0", use)
        self.assertIn("age unknown", items)
        self.assertIn("Unknown", bank)
        self.assertIn("size unknown", remote)
        self.assertIn("not measured", totals)
        self.assertIn("unknown", partial)
        self.assertIn("at least 40 tokens", partial)
        self.assertEqual((hidden, work), (True, "work noboard"))  # a snapshot without a board

    def test_bank_bar_and_pilot_fields(self):
        b = board([])
        b.update(baseline={"rows": 103, "banked": 91, "carded": 3, "undecided_proposals": 9, "banked_explicitly": 90,
                           "banked_by_production": 1, "duplicate_ranges": 0, "new_discoveries": 2},
                 inventory={"eligible": 1, "eligible_bytes": 2_500_000, "listed": 3}, test_alert={"accepted": True})
        out = run_page(self, f"window.showStatus({json.dumps(snapshot(board=b))});\n"
                             "console.log(JSON.stringify([els.bank.innerHTML, els.cleanup.innerHTML, els.totals.innerHTML]));")
        self.assertIn('aria-label="91 banked, 3 carded, 9 undecided"', out[0])
        self.assertIn("2.5 MB eligible", out[1])
        self.assertIn("accepted by macOS", out[2])

    def test_refresh_patches_in_place(self):
        out = run_page(self, FAKE_NODES + """
const li = (k, t, extra = {}) => node("LI", {"data-k": k, ...extra}, node("DETAILS", {}, text(t)));
const a = node("UL", {}, li("a", "one"), li("b", "two"), li("c", "three"));
const [, b, c] = a.childNodes, details = b.childNodes[0], words = c.childNodes[0].childNodes[0];
details.attrs.open = "";
window.morph(a, node("UL", {}, li("b", "two, later", {hidden: ""}), li("c", "three"), li("d", "four")));
console.log(JSON.stringify([a.childNodes.map(n => n.attrs["data-k"]), a.childNodes[0] === b, b.childNodes[0] === details,
  "open" in details.attrs, details.childNodes[0].data, "hidden" in b.attrs, c.childNodes[0].childNodes[0] === words]));
""")
        self.assertEqual(out, [["b", "c", "d"], True, True, True, "two, later", True, True])


class Records(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.cfg = config(self.root)
        self.cfg["alerts"] = {"enabled": False}
        for target, value in (("status.running", lambda root: []), ("common.USAGE_LOG", self.root / "usage.jsonl"),
                              ("approved_deploy.guard_status", lambda: {"paused": False, "reason": ""}),
                              ("notion_api.get", mock.Mock(side_effect=AssertionError("no service call"))),
                              ("notion_api.query", mock.Mock(side_effect=AssertionError("no service call")))):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)


class ActiveWork(unittest.TestCase):
    def test_only_actual_canonical_python_invocations_are_work(self):
        root = Path("/repo/content-studio")
        start = "Tue Dec 22 21:10:00 2026 "
        commands = [
            "/usr/bin/python3 /repo/content-studio/engine/live.py t run",
            "/usr/bin/python3 -B /repo/content-studio/engine/ingest.py t",
            "/usr/bin/python3 /repo/content-studio/engine/preview_delivery.py t run",
            "/usr/bin/python3 /repo/content-studio/engine/voiceover.py t run",
            "claude -p review /repo/content-studio/engine/approved_deploy.py t",
            "/usr/bin/python3 /private/tmp/worktree/engine/live.py t run /repo/content-studio",
            "/usr/bin/python3 /repo/content-studio/engine/approved_deploy.py t",
        ]
        with mock.patch("status.subprocess.run", return_value=mock.Mock(
                stdout="\n".join(start + command for command in commands))):
            self.assertEqual([x["what"] for x in status.running(root)],
                             ["Working on a livestream", "Transcribing a video", "Delivering private previews", "Processing voiceovers"])

    def test_lock_held_for_other_work_does_not_invent_render_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / "workspace" / ".render.lock"
            lock.mkdir(parents=True)
            job = root / "render" / "public" / "jobs" / "t" / "old" / "job.json"
            job.parent.mkdir(parents=True)
            job.write_text('{"durationInSeconds": 60}')
            self.assertIsNone(status.progress(root))
            record = lock.parent / ".render-progress.json"
            record.write_text(json.dumps({"pid": os.getpid(), "updated": time.time(),
                                          "stage": "checking", "post": "t"}))
            self.assertEqual(status.progress(root)["label"], "Rendered · checking playback")
            record.unlink()
            self.assertIsNone(status.progress(root))


class Board(Records):
    def test_off_has_no_board(self):
        self.cfg["dashboard"]["enabled"] = False
        self.assertNotIn("board", status.data(self.cfg))

    def test_planner_trouble_shows_a_verified_reason_without_raw_error_text(self):
        path = self.cfg["data"] / "trouble.json"
        for reason, heading, detail in (("not_scoped", "read-only scope verification", "permitted read-only tool"),
                                        ("cli_unsupported", "model catalog verification", "isn't in the model catalog"),
                                        ("cli_unavailable", "could not be verified", "outcome unknown"),
                                        ("secret-value", "could not be verified", "")):
            path.write_text(json.dumps({"metricool|reading the Metricool planner": {
                "first": "2026-12-01T00:00:00+00:00", "tries": 1,
                "last_error": f"planner verification: {reason}"}}))
            rows = [x for x in status.data(self.cfg)["board"]["items"] if x["id"].startswith("trouble-metricool")]
            self.assertEqual(len(rows), 1)
            self.assertIn(heading, rows[0]["title"])
            self.assertIn(detail, rows[0]["result"])
            self.assertEqual(rows[0]["bucket"], "trouble")
            self.assertNotIn("secret-value", json.dumps(rows))

    def test_board_sorts_by_who_acts_and_omits_raw_errors(self):
        watcher_health.decisions(self.cfg, [{"url": "https://app.notion.com/p/" + ROW, "For": "Ose",
                                             "Entry": "<img src=x>"}])
        (self.cfg["data"] / "trouble.json").write_text(json.dumps({"x|reading the log": {
            "first": "2026-12-01T00:00:00+00:00", "tries": 4, "last_error": "boom secret-token"}}))
        (self.cfg["data"] / "watch.log").write_text("first\n2026-12-20 10:00:00 sync FAILED secret-token\n")
        out = status.data(self.cfg)
        board = out["board"]
        self.assertEqual({x["bucket"] for x in board["items"]}, {"needs", "trouble"})
        self.assertNotIn("secret-token", json.dumps(out))
        states = {s["what"]: s["state"] for s in board["sources"]}
        self.assertEqual((states["Production log read"], states["Watcher heartbeat"]), ("unavailable", "unavailable"))
        logbook.beat(self.cfg, "watch")
        os.utime(self.cfg["data"] / ".beat-watch", (1, 1))
        states = {s["what"]: s["state"] for s in status.data(self.cfg)["board"]["sources"]}
        self.assertEqual(states["Watcher heartbeat"], "stale")

    def test_data_file_cannot_break_out_and_is_written_whole(self):
        hostile = "</script><!--&\u2028\u2029"
        text = status.encode({"a": hostile, "b": "é"})
        for c in "<>&\u2028\u2029":
            self.assertNotIn(c, text)
        self.assertEqual(json.loads(text[len("showStatus("):-len(");\n")]), {"a": hostile, "b": "é"})
        target = self.root / "status-data.js"
        with self.assertRaises(UnicodeEncodeError):
            status.write(target, "\ud800")
        self.assertEqual(list(self.root.glob(".status*")), [])
        self.assertFalse(target.exists())

    def test_building_the_snapshot_calls_no_service_or_process(self):
        (self.cfg["data"] / "health.json").write_text(json.dumps({"alerts": {"k": {"message": "m"}}}))
        no = mock.Mock(side_effect=AssertionError("no service or process"))
        with mock.patch("subprocess.run", no), mock.patch("subprocess.Popen", no), mock.patch("socket.socket", no):
            out = status.data(self.cfg)
        no.assert_not_called()
        self.assertEqual([x["alert"] for x in out["board"]["items"] if x["id"] == "alert-k"], [True])
        self.assertEqual(re.findall(r"fetch\(|XMLHttpRequest|WebSocket|sendBeacon|<link|@import|url\(|http://",
                                    status.PAGE), [])

    def test_files_are_owner_only_and_a_full_disk_keeps_the_last_snapshot(self):
        with mock.patch("status.pipeline", return_value=self.cfg), mock.patch.object(sys, "argv", ["status.py", "t"]):
            status.main()
        snap = self.root / "status-data.js"
        for p in (snap, self.root / "status.html"):
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        before = snap.read_text()
        with mock.patch("os.replace", side_effect=OSError(28, "No space left")), self.assertRaises(OSError):
            status.write(snap, "new")
        self.assertEqual(snap.read_text(), before)
        self.assertEqual(list(self.root.glob(".status*")), [])

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_page_escapes_content_and_calls_old_data_stale(self):
        watcher_health.decisions(self.cfg, [{"url": "https://app.notion.com/p/" + ROW, "For": "Ose",
                                             "Entry": "<img src=x onerror=alert(1)>"}])
        d = status.data(self.cfg)
        d["at"] -= 3600
        script = status.PAGE.split("<script>")[1].split("</script>")[0]
        js = (FAKE_PAGE + script + f"\nwindow.showStatus({json.dumps(d)});\n"
              "console.log(JSON.stringify([els.items.innerHTML, els.alarm.textContent]));\n")
        r = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True, timeout=30,
                           cwd=self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        items, alarm = json.loads(r.stdout)
        self.assertNotIn("<img", items)
        self.assertIn("&lt;img", items)
        self.assertIn("STALE", alarm)


class ModelSettings(unittest.TestCase):
    """The passive model settings panel: recorded choices and holds, and a link that holds only a path."""
    setUp = Board.setUp

    def test_off_reads_no_policy_and_on_shows_recorded_holds_and_a_path_only_link(self):
        import model_policy
        with mock.patch("model_policy.snapshot", side_effect=AssertionError("read")) as read:
            self.assertNotIn("models", status.data(self.cfg))
            self.cfg["dashboard"] = {"enabled": True, "model_settings_enabled": False}
            self.assertNotIn("models", status.data(self.cfg))
        read.assert_not_called()
        with mock.patch("model_policy.snapshot", side_effect=AssertionError("read")) as read:
            self.cfg["dashboard"] = {"enabled": False, "model_settings_enabled": True}
            self.assertNotIn("models", status.data(self.cfg))
            self.cfg["dashboard"] = {"enabled": True, "model_settings_enabled": "yes"}
            got = status.data(self.cfg)["models"]
        read.assert_not_called()
        self.assertEqual((got["problem"], got["link"], got["tasks"]),
                         (model_policy.REASONS["policy_flag_malformed"], "", []))

        self.cfg.update(dashboard={"model_settings_enabled": True}, inbox_lane="talking_head",
                        broll={"drive_folder": "B"}, env={"DRIVE_ROOT": "d"})
        model_policy.initialize(self.cfg)
        opus = model_policy.MODELS[1]
        model_policy.save(self.cfg, "broll-tag-refine", opus, 0)
        with mock.patch.object(model_policy, "supported", return_value=True):
            model_policy.record_hold(model_policy.resolve(self.cfg, "broll-tag-refine", "unused"), "access_denied")
        with mock.patch("subprocess.run", side_effect=AssertionError("a process")), \
                mock.patch.object(status, "running", return_value=[]):
            got = status.data(self.cfg)["models"]
        self.assertTrue(got["link"].startswith("file:///") and got["link"].endswith("/t/open.html"), got["link"])
        self.assertNotIn("#", got["link"])
        rows = {x["title"]: x for x in got["tasks"]}
        self.assertEqual(rows["B-roll tag refinement"]["model"], opus)
        self.assertIn("access to the chosen model was denied", rows["B-roll tag refinement"]["state"])
        self.assertNotIn("Cut plan", rows)
        self.assertIn("unknown", got["broll"])
        row = rows["B-roll tag refinement"]
        self.assertEqual((row["complexity"], row["recommended"], row["actual"]),
                         ("Medium", model_policy.MODELS[0], "not recorded"))  # the choice is never taken as the actual
        other = {x["title"]: x for x in got["other"]}
        self.assertEqual((other["Cut plan"]["why"][:5], other["Script post"]["why"]), ("inbox", "fixed"))
        self.assertEqual((other["Cut plan"]["model"], "model" in other["Script post"]), ("Claude Code default", False))
        self.assertEqual(len(got["tasks"]) + len(got["other"]), len(model_policy.TASKS))
        (self.cfg["data"].parent / "usage.jsonl").write_text(json.dumps({
            "row": "attempt", "schema": 2, "attempt_id": "a1", "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "pipeline": "t", "policy_task": "broll-tag-refine", "task": "broll-tag-refine",
            "main_model": model_policy.MODELS[2], "outcome": "ok", "error": False}) + "\n")
        with mock.patch("subprocess.run", side_effect=AssertionError("a process")), \
                mock.patch.object(model_policy, "cli_version", side_effect=AssertionError("a version check")), \
                mock.patch.object(status, "running", return_value=[]):
            got = status.data(self.cfg)["models"]
        self.assertIn(model_policy.MODELS[2], {x["title"]: x for x in got["tasks"]}["B-roll tag refinement"]["actual"])
        if NODE:  # this snapshot, then one from before the labels
            old = {"generated": "now", "link": "", "problem": None, "broll": "",
                   "tasks": [{"title": "Cut plan", "model": "Claude Code default", "state": ""}]}
            shown = run_page(self, "".join(f"window.showStatus({json.dumps(snapshot(models=m))});\n"
                                           f"const s{i} = els.models.innerHTML;\n" for i, m in enumerate((got, old)))
                             + "console.log(JSON.stringify([s0, s1]));")
            for text in ("Complexity: Medium", "Suggested: claude-sonnet-5-6", "Chosen: ", "Last recorded actual",
                         "availability not checked here",
                         "control-sensitive, fixed", "No model: transcription"):
                self.assertIn(text, shown[0])
            self.assertIn("Chosen: Claude Code default", shown[1])
            self.assertNotIn("undefined", shown[1])
        log = self.cfg["data"] / "watch.log"
        log.write_text("2020-01-02 03:04:05 scripts wait: 3 B-roll clip(s) still being tagged\n")
        self.assertRegex(status.data(self.cfg)["models"]["broll"], r": 3 \(stale")
        log.write_text(time.strftime("%F %T") + " scripts wait: 2 B-roll clip(s) still being tagged\n")
        self.assertRegex(status.data(self.cfg)["models"]["broll"], r": 2\.$")

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_the_panel_links_only_the_local_page_and_escapes(self):
        m = {"generated": "now", "link": "file:///Users/x/Library/Application%20Support/a/open.html", "problem": None,
             "tasks": [{"title": "<b>t</b>", "model": "m", "state": "Held: h"}], "broll": ""}
        out = run_page(self, f"""
window.showStatus({json.dumps(snapshot(models=m))});
const a = [els["s-models"].hidden, els.models.innerHTML];
window.showStatus({json.dumps(snapshot(models={**m, "link": "javascript:alert(1)/open.html"}))});
a.push(els.models.innerHTML);
window.showStatus({json.dumps(snapshot())});
a.push(els["s-models"].hidden);
console.log(JSON.stringify(a));
""")
        hidden, html, bad, after = out
        self.assertEqual((hidden, after), (False, True))
        self.assertIn(f'href="{m["link"]}"', html)
        self.assertIn("configured", html)
        self.assertNotIn("<b>t", html)
        self.assertNotIn("href=", bad)


class SkillApprovals(unittest.TestCase):
    """The passive skill approvals count: a number or "unavailable", no names, and a link that holds only a path."""
    setUp = Board.setUp

    def test_off_reads_no_store_and_on_shows_a_count_or_unavailable(self):
        import owner_approvals
        with mock.patch("owner_approvals.summary", side_effect=AssertionError("read")) as read:
            for section in ({"enabled": True}, {"owner_approvals_enabled": "yes"},
                            {"enabled": False, "owner_approvals_enabled": True}):
                self.cfg["dashboard"] = section
                self.assertNotIn("approvals", status.data(self.cfg))
        read.assert_not_called()
        self.cfg["dashboard"] = {"owner_approvals_enabled": True}
        got = status.data(self.cfg)["approvals"]  # no lead record or store here: unavailable, never zero
        self.assertEqual((got["pending"], got["problem"]), (None, "unavailable"))
        self.assertTrue(got["link"].startswith("file:///") and got["link"].endswith("/t/open.html"), got["link"])
        with mock.patch.object(owner_approvals, "summary", return_value={"pending": 2, "problem": None}):
            self.assertEqual(status.data(self.cfg)["approvals"]["pending"], 2)

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_the_panel_says_the_count_and_links_only_the_local_page(self):
        a = {"pending": 2, "problem": None, "link": "file:///Users/x/a/open.html"}
        out = run_page(self, f"""
const a = [];
for (const d of {json.dumps([a, {"pending": None, "problem": "unavailable", "link": "https://x/open.html"}])}) {{
  window.showStatus({{...{json.dumps(snapshot())}, approvals: d}}); a.push(els.approvals.innerHTML);
}}
window.showStatus({json.dumps(snapshot())});
a.push(els["s-approvals"].hidden);
console.log(JSON.stringify(a));
""")
        count, unavailable, hidden = out
        self.assertIn(">2</b> waiting", count)
        self.assertIn(f'href="{a["link"]}"', count)
        self.assertIn("Unavailable", unavailable)
        self.assertNotIn("waiting</p>", unavailable)
        self.assertNotIn("href=", unavailable)
        self.assertTrue(hidden)


class EngineeringApprovals(unittest.TestCase):
    """The passive engineering count: recorded pending or "unavailable", off unless its own switch is on."""
    setUp = Board.setUp

    def test_off_reads_nothing_and_on_shows_a_recorded_count_or_unavailable(self):
        import engineering_approvals
        with mock.patch("engineering_approvals.summary", side_effect=AssertionError("read")) as read:
            for section in ({"enabled": True}, {"owner_approvals_enabled": True},
                            {"enabled": False, "engineering_approvals_enabled": True}):
                self.cfg["dashboard"] = section
                self.assertNotIn("engineering", status.data(self.cfg))
        read.assert_not_called()
        self.cfg["dashboard"] = {"engineering_approvals_enabled": True}
        got = status.data(self.cfg)
        self.assertNotIn("approvals", got)
        self.assertEqual((got["engineering"]["pending"], got["engineering"]["problem"]), (None, "unavailable"))
        with mock.patch.object(engineering_approvals, "summary", return_value={"pending": 2, "problem": None}):
            self.assertEqual(status.data(self.cfg)["engineering"]["pending"], 2)

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_the_panel_says_recorded_and_links_only_the_local_page(self):
        a = {"pending": 3, "problem": None, "link": "file:///Users/x/a/open.html"}
        out = run_page(self, f"""
const a = [];
for (const d of {json.dumps([a, {"pending": None, "problem": "unavailable", "link": "https://x/open.html"}])}) {{
  window.showStatus({{...{json.dumps(snapshot())}, engineering: d}}); a.push(els.engineering.innerHTML);
}}
window.showStatus({json.dumps(snapshot())});
a.push(els["s-engineering"].hidden);
console.log(JSON.stringify(a));
""")
        count, unavailable, hidden = out
        self.assertIn(">3</b> recorded as pending", count)
        self.assertIn(f'href="{a["link"]}"', count)
        self.assertIn("Unavailable", unavailable)
        self.assertNotIn("href=", unavailable)
        self.assertTrue(hidden)


class OwnerView(unittest.TestCase):
    """The same page inside the owner's signed-in service (model_controls.py)."""

    def test_the_static_page_is_the_fallback_and_needs_no_style_attribute(self):
        self.assertIn('s.src = "status-data.js?t="', status.PAGE)
        self.assertNotIn("data-snapshot=", status.PAGE)
        self.assertNotIn('style="', status.PAGE)
        self.assertNotIn("fetch(", status.PAGE)
        page = status.owner_page("N0nce", "<header>TABS</header>", ".extra{}", 'Say "this"')
        for part in ('<style nonce="N0nce">', ".extra{}</style>", '<script nonce="N0nce">', "<header>TABS</header>",
                     'data-signin="Say &quot;this&quot;"', 'data-snapshot="/overview.json"'):
            self.assertIn(part, page)
        self.assertNotIn("<h1 id=title>", page)

    def test_the_data_file_is_read_as_bounded_data_only(self):
        with tempfile.TemporaryDirectory() as t:
            path = Path(t) / "status-data.js"
            self.assertIsNone(status.snapshot(path))
            status.write(path, status.encode({"a": "</script>", "n": float("nan")}))
            self.assertEqual(status.snapshot(path), {"a": "</script>", "n": None})
            path.chmod(0o622)
            self.assertIsNone(status.snapshot(path))
            path.chmod(0o600)
            with mock.patch.object(status, "SNAPSHOT_MAX", 10):
                self.assertIsNone(status.snapshot(path))
            self.assertIsNone(status.snapshot(Path(t)))

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_signed_in_it_fetches_data_links_tabs_and_says_when_signed_out(self):
        data = snapshot(engineering={"pending": 2, "problem": None, "link": "/engineering"},
                        approvals={"pending": None, "problem": "unavailable", "link": "/approvals"},
                        progress={"pct": 40, "label": "x", "post": ""}, now=[{"what": "w", "since": "s"}])
        script = status.PAGE.split("<script>")[1].split("</script>")[0]
        js = (FAKE_PAGE + 'document.body.dataset = {snapshot: "/overview.json", signin: "Use the shortcut."};\n'
              "const asked = []; let code = 200;\n"
              "globalThis.fetch = async (url, o) => { asked.push([url, o.credentials]);\n"
              f"  return {{status: code, ok: code === 200, json: async () => ({json.dumps(data)})}}; }};\n"
              "const timers = []; globalThis.setInterval = f => timers.push(f);\n"
              + status.OWNER_SCRIPT + script +
              "\nsetTimeout(() => { const a = [els.apps.innerHTML, els.engineering.innerHTML, els['n-engineering'].innerHTML,\n"
              "  els['n-skills'].innerHTML, els.now.innerHTML, els.alarm.textContent];\n"
              "  code = 401; timers[0](); setTimeout(() => { timers[0]();\n"
              "    console.log(JSON.stringify([...a, els.alarm.textContent, asked])); }, 5); }, 5);\n")
        r = subprocess.run([NODE, "-"], input=js, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        apps, engineering, badge, unknown, now, before, after, asked = json.loads(r.stdout)
        self.assertIn('href="/engineering"', apps)
        self.assertIn('href="/approvals"', apps)
        self.assertIn('href="/engineering"', engineering)
        self.assertNotIn("then Engineering", engineering)
        self.assertEqual(badge, "2<span class=sr> waiting</span>")
        self.assertIn("count unavailable", unknown)
        self.assertIn('<rect width="40%"', now)
        self.assertNotIn("SIGNED OUT", before)
        self.assertEqual(after, "SIGNED OUT: this view has stopped updating. Use the shortcut.")
        self.assertEqual(asked, [["/overview.json", "same-origin"]] * 2)  # none once signed out


class Review(unittest.TestCase):
    """OF-017 review fixes: alerts under filters, unrecorded counters, render titles, mobile usage labels."""
    setUp = Board.setUp

    def test_decision_and_request_incidents_mark_their_rows(self):
        rec = {"id": "R1", "state": "needs_ose", "kind": "facts", "owner": "ose", "next_action": "n", "result": "",
               "revision": 1, "row": ROW, "tries": 0, "timeline": []}
        incidents = [{"key": k, "message": "message " + k, "needs": True}
                     for k in ("decision:p1", "request:R1", "decision:gone", "disk")]
        (self.cfg["data"] / "health.json").write_text(json.dumps(
            {"decisions": {"p1": {"entry": "E", "since": 1}}, "incidents": incidents}))
        (self.cfg["data"] / "broll-library.json").write_text(json.dumps(
            {"clips": [{"file": "a"}, {"file": "b", "segments": []}]}))
        with mock.patch("dot_requests.records", return_value=[rec]):
            out = status.data(self.cfg)
        got = {x["id"]: (x["alert"], x["system"]) for x in out["board"]["items"]}
        self.assertEqual(got, {"decision-p1": (True, False), "R1": (True, False), "decision:gone": (True, True),
                               "disk": (True, True)})
        self.assertEqual([c["usable"] for c in out["broll"]], [0, None])
        with mock.patch("dot_requests.records", side_effect=ValueError("unreadable")):
            out = status.data(self.cfg)
        self.assertIsNone(out["board"]["metrics"]["unresolved"])
        self.assertIn("request:R1", [x["id"] for x in out["board"]["items"] if x["alert"]])

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_filters_show_matches_only_and_the_alert_summary_stays(self):
        items = [item(f"d{i}", "needs", alert=True) for i in range(13)]
        items += [item("disk", "needs", alert=True, system=True), item("w", "working")]
        out = run_page(self, f"""
window.showStatus({json.dumps(snapshot(board=board(items)))});
const shown = () => [...els.items.innerHTML.matchAll(/<li class="q[^"]*" data-k="i:([^"]+)"( hidden)?>/g)]
  .filter(m => !m[2]).map(m => m[1]);
const state = () => [shown(), els.shown.textContent, els.alerts.innerHTML, els.items.innerHTML, els.alerts.hidden];
const press = (id, sel, data) => els[id].on({{target: {{closest: s => s === sel ? {{dataset: data}} : null}}}});
press("filters", "[data-f]", {{f: "working"}});
const out = [state()];
els.q.on({{target: {{value: "nothing like it"}}}});
out.push(state());
press("alerts", "[data-alerts]", {{}});
out.push(state());
console.log(JSON.stringify(out));
""")
        working, none, affected = out
        self.assertEqual(working[0], ["w"])
        self.assertIn("1 match of 15", working[1])
        self.assertEqual(none[0], [])
        self.assertIn("No items match", none[3])
        self.assertIn("Clear filter", none[3])
        for _, _, summary, _, hidden in out:
            self.assertFalse(hidden)
            self.assertIn("14 alerts", summary)
            self.assertIn("title disk", summary)
            self.assertNotIn("title d0", summary)  # decisions are counted, not repeated
        self.assertIn("14 not in these results", none[2])
        self.assertEqual(sorted(affected[0]), sorted([f"d{i}" for i in range(13)] + ["disk"]))

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_titles_in_progress_and_zero_counters_say_what_was_recorded(self):
        b = board([])
        b["metrics"] = {"alerts_sent": 0, "unresolved": None, "interventions": 2, "false_alerts": 0}
        zero = {"calls": 0, "cost_usd": 0, "tokens": 0, "cost_unknown": 0, "tokens_unknown": 0}
        d = snapshot(board=b, progress={"post": "src_abc123", "pct": 40, "label": "Encoding"},
                     posts=[{"id": "src_abc123", "v": 1, "title": "Cable row", "status": "s", "tone": "wait",
                             "file": "", "updated": "", "card": ""}],
                     broll=[{"file": "a", "what": "x", "usable": None}],
                     usage={"today": zero, "week": zero, "steps": {}})
        out = run_page(self, f"window.showStatus({json.dumps(d)});\n"
                             "console.log(JSON.stringify(['now','use','totals','backlog','remote','broll']"
                             ".map(i => els[i].innerHTML)));")
        now, use, totals, backlog, remote, broll = out
        self.assertIn("Cable row", now)
        self.assertNotIn("src_abc123", now)
        self.assertIn("none recorded", use)
        self.assertNotIn("$0", use)
        for text in ("Notifications sent</dt><dd>none recorded", "Unresolved requests</dt><dd>unknown",
                     "Founder interventions</dt><dd>2 recorded"):
            self.assertIn(text, totals)
        self.assertIn("none recorded", backlog)
        self.assertIn("none recorded", remote)
        self.assertIn("usable ranges unknown", broll)
        self.assertIn("#steps thead{display:table-header-group}", status.PAGE)  # column names stay on a phone


class Overview(Records):
    """The first screen from local records: who acts, what is held and why; unknown is never zero."""

    def records(self):
        data = self.cfg["data"]
        self.cfg["live"] = {"max_candidates": 3}
        con = sqlite3.connect(data / "studio.db")
        con.execute("create table scripts (source_id text, version int, status text, page_url text, plan text, "
                    "updated_at text, note text)")
        con.execute("create table drafts (source_id text, output text)")
        con.execute("create table publish (source_id text, status text, created_at text, meta text)")
        for sid, st, note in (("review", "pending", ""), ("blocked", "pending", ""), ("package", "rendered", ""),
                              ("sent", "rendered", ""), ("banked", "held", "banked by the reviewer")):
            con.execute("insert into scripts values (?, 1, ?, null, ?, '2026-12-21T10:00:00+00:00', ?)",
                        (sid, st, json.dumps({"title": f"<b>{sid}</b> post"}), note))
        con.execute("insert into publish values ('package', 'package', '', ?)", (json.dumps({"at": "x"}),))
        con.execute("insert into publish values ('sent', 'published', '', '{}')")
        con.commit()
        con.close()
        block = {"entry": "Not rendered after approval: blocked v1", "card": None, "at": "2026-12-21T11:00:00+00:00"}
        (data / "blocked.json").write_text(json.dumps({"blocked": block}))
        (data / "outbox-sent.jsonl").write_text(json.dumps(dict(block, ref="blocked", type="Blocked", **{
            "for": "Dot", "details": "The card's \"Approved post copy\" has no tiktok title. token=sk-SECRET at "
                                     "https://x.test/a and /Users/me/private.mp4"})) + "\n")
        (data / "live.json").write_text(json.dumps({"lives": {}}))
        logbook.beat(self.cfg, "watch")

    def test_counts_reasons_and_next_actor(self):
        self.records()
        out = status.data(self.cfg)
        o = out["overview"]
        self.assertEqual(o["waiting"], {"reviews": 1, "candidates": 0, "holds": 1})
        self.assertEqual({k: o["ready"][k] for k in ("package", "published", "rendered")},
                         {"package": 1, "published": 1, "rendered": 0})
        rows = {a["id"]: a for a in o["actions"]}
        self.assertEqual(sorted(rows), ["blocked", "package"])
        self.assertEqual((rows["blocked"]["who"], rows["blocked"]["note"]), ("Dot", "sent in the Production log to Dot"))
        self.assertEqual(rows["blocked"]["why"], "Not rendered after approval: the approval asks for something "
                                                 "production can't do (TikTok title missing)")
        for private in ("SECRET", "x.test", "private.mp4"):
            self.assertNotIn(private, json.dumps(out))
        self.assertEqual(rows["package"]["why"], "Release package not made yet: publish time unknown")
        self.assertIsNone(o["needs"]["count"], "no current log read: not a zero")
        self.assertEqual(o["limit"], 3)
        self.assertEqual(o["work"]["heartbeat"], "ok")
        self.assertIn("Held at review", next(p["status"] for p in out["posts"] if p["id"] == "blocked"))
        logbook.beat(self.cfg, "inbox-read")
        self.assertEqual(status.data(self.cfg)["overview"]["needs"]["count"], 0)

    def test_a_package_counts_as_current_only_when_exact(self):
        self.records()
        base = {"ref": "package", "version": 1, "slot": "2099-01-02T09:30", "timezone": "America/New_York"}

        def row(pk):
            con = sqlite3.connect(self.cfg["data"] / "studio.db")
            con.execute("update publish set meta = ? where source_id = 'package'", (json.dumps({"package": pk}),))
            con.commit()
            con.close()
            return next(a for a in status.data(self.cfg)["overview"]["actions"] if a["id"] == "package")

        def sealed(**more):
            pk = dict(base, **more)
            return dict(pk, digest=common.digest(pk))
        got = row(sealed())
        self.assertEqual((got["who"], got["why"]), ("Ose", "Release package posted: no release recorded yet"))
        self.assertIn("Jan 2", got["note"])
        for pk in (sealed(version=2), sealed(ref="other"), sealed(slot="soon"), dict(sealed(), digest="0" * 64),
                   sealed(signoff={"final": "Dot"}), "damaged"):
            with self.subTest(pk=pk):
                self.assertEqual(row(pk)["why"], "The release package record can't be verified")
        self.assertIn("has passed", row(sealed(slot="2020-01-02T09:30"))["why"])

    def test_voiceovers_count_once_with_their_own_records(self):
        self.records()
        takes = {f"vo_{n}": {"status": st, "original": f"{n}.m4a", "version": 1, "why": "raw secret words",
                             "rendered": "2026-12-22T09:00:00+00:00" if st == "rendered" else None}
                 for n, st in (("done", "rendered"), ("live", "rendered"), ("review", "posted"), ("lost", "unmatched"))}
        (self.cfg["data"] / "voiceover.json").write_text(json.dumps({"takes": takes}))
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        con.execute("insert into publish values ('vo_live', 'scheduled', '', '{}')")
        con.commit()
        con.close()
        o = status.data(self.cfg)["overview"]
        self.assertEqual((o["ready"]["rendered"], o["ready"]["scheduled"], o["waiting"]["reviews"]), (1, 1, 2))
        self.assertIn("Dec 22", o["ready"]["latest"])
        lost = next(a for a in o["actions"] if a["id"] == "vo_lost")
        self.assertNotIn("secret", json.dumps(lost))

    def test_unproven_delivery_is_productions_and_not_waiting_on_the_reviewer(self):
        self.records()
        data = self.cfg["data"]
        (data / "outbox-sent.jsonl").rename(data / "outbox.jsonl")
        o = status.data(self.cfg)["overview"]
        row = next(a for a in o["actions"] if a["id"] == "blocked")
        self.assertEqual((row["who"], row["note"]), ("Production", "NOT SENT yet (queued, for Dot)"))
        self.assertEqual(o["waiting"]["holds"], 0)
        (data / "outbox.jsonl").write_text("{half")
        o = status.data(self.cfg)["overview"]
        self.assertIsNone(o["waiting"]["holds"])
        self.assertIn("Log delivery records", o["unreadable"])

    def test_a_torn_or_wrong_typed_render_queue_is_unknown_beside_readable_posts(self):
        self.records()
        queue = self.cfg["data"] / "render-queue.json"
        self.assertEqual(status.data(self.cfg)["overview"]["ready"]["queued"], 0)  # no file yet: an empty queue
        for text in ('{"review": 1', "[1]", '{"review": "1"}', '{"review": true}'):
            with self.subTest(text=text):
                queue.write_text(text)
                out = status.data(self.cfg)
                o = out["overview"]
                self.assertEqual((o["ready"]["queued"], o["waiting"]["reviews"], o["ready"]["published"]),
                                 (None, None, 1))
                self.assertIn("Render queue", o["unreadable"])
                self.assertIn("approval state unknown", next(p["status"] for p in out["posts"] if p["id"] == "review"))

    def test_a_hold_with_no_recorded_post_gets_a_fixed_title(self):
        self.records()
        (self.cfg["data"] / "blocked.json").write_text(json.dumps({"stray": {
            "entry": "Post copy incomplete: token=sk-SECRET /Users/me/private.mp4", "card": None,
            "at": "2026-12-21T11:00:00+00:00"}}))
        o = status.data(self.cfg)["overview"]
        row = next(a for a in o["actions"] if a["id"] == "stray")
        self.assertEqual((row["title"], row["why"]), ("Item without a recorded title", "Post copy incomplete"))
        self.assertNotIn("SECRET", json.dumps(o))

    def test_damaged_database_and_queue_are_unknown_and_the_page_is_still_written(self):
        self.records()
        (self.cfg["data"] / "studio.db").write_text("not a database")
        (self.cfg["data"] / "render-queue.json").write_text("[1]")
        (self.cfg["data"] / "broll-library.json").write_text("{")
        out = status.data(self.cfg)
        self.assertIn("posts", out["unread"])
        self.assertIsNone(out["overview"]["ready"]["published"])
        self.assertIsNone(out["overview"]["waiting"]["reviews"])

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_approvals_lead_the_page_until_every_count_is_known_zero(self):
        link = "file:///x/open.html"
        cases = [({"pending": 2, "problem": None, "link": link}, {"pending": 0, "problem": None, "link": link}),
                 ({"pending": None, "problem": "unavailable", "link": link}, None),
                 ({"pending": 0, "problem": None, "link": link}, None)]
        d = status.data(self.cfg)
        body = "".join(f"window.showStatus({json.dumps(dict(d, engineering=e, approvals=a))});\n"
                       f"const r{i} = [els.apps.hidden, els.apps.innerHTML, els['o-needs'].innerHTML];\n"
                       for i, (e, a) in enumerate(cases))
        two, lost, none = run_page(self, body + "console.log(JSON.stringify([r0, r1, r2]));")
        self.assertEqual(two[0], False)
        self.assertIn("2 engineering approvals", two[1])
        self.assertNotIn("skill", two[1])
        self.assertIn(link, two[1])
        self.assertIn("engineering count unavailable", lost[1])
        self.assertIn("unknown", lost[2])
        self.assertNotIn("nothing recorded", lost[2])
        self.assertEqual(none[0], True)
        self.assertLess(status.PAGE.index("id=apps"), status.PAGE.index("id=over"))
        for panel in ("s-posts", "s-vo", "s-live"):
            self.assertIn(f'id={panel}><details><summary>', status.PAGE)


    def test_missing_or_damaged_records_are_unknown(self):
        (self.cfg["data"] / "blocked.json").write_text("{")
        (self.cfg["data"] / "live.json").write_text("{")
        o = status.data(self.cfg)["overview"]
        self.assertEqual(o["waiting"], {"reviews": None, "candidates": None, "holds": None})
        self.assertIsNone(o["ready"]["rendered"])
        self.assertIsNone(o["bank"])
        self.assertIsNone(o["limit"])
        self.assertEqual(o["unreadable"], ["Posts", "Lives", "Recorded holds"])

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_collapsed_records_show_unavailable_and_delivery_uncertainty(self):
        self.records()
        d = status.data(self.cfg)
        d["unread"] = ["posts", "voiceovers"]
        d["posts"] = []
        d["voiceovers"] = []
        d["lives"] = []
        d["overview"]["actions"] = [{"id": "test", "title": "Post", "why": "Held", "who": "Production",
                                     "note": "DELIVERY CAN'T BE CONFIRMED from the log records"}]
        result = run_page(self, f"window.showStatus({json.dumps(d)});" +
                          'console.log(JSON.stringify([els["n-posts"].textContent, els["n-vo"].textContent, '
                          'els["n-live"].textContent, els["o-actions"].innerHTML]));')
        self.assertEqual(result[:3], ["Unavailable", "Unavailable", "0"])
        self.assertIn("Delivery unconfirmed", result[3])
        self.assertIn("DELIVERY CAN&#39;T BE CONFIRMED", result[3])

    @unittest.skipUnless(NODE, "node is needed to run the page's script")
    def test_the_first_screen_escapes_and_says_unknown(self):
        self.records()
        got = run_page(self, f"window.showStatus({json.dumps(status.data(self.cfg))});" + """
console.log(JSON.stringify(Object.fromEntries(["o-needs", "o-wait", "o-ready", "o-actions", "o-bank", "o-work"]
  .map(i => [i, els[i].innerHTML]))));""")
        self.assertIn("unknown", got["o-needs"])
        self.assertIn("&lt;b&gt;blocked&lt;/b&gt; post", got["o-actions"])
        self.assertNotIn("<b>blocked", got["o-actions"])
        self.assertIn("Next: Dot", got["o-actions"])
        self.assertIn("publish time unknown", got["o-actions"])
        self.assertIn("max 3/live", got["o-bank"])
        self.assertIn("Heartbeat current", got["o-work"])


class RenderIncidents(unittest.TestCase):
    """OF-036: held renders on the board, from their own records, without writing any."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.cfg = config(Path(t.name).resolve())
        self.cfg["render_diagnosis"] = {"enabled": True}
        error = RuntimeError("QA failed: <secret>")
        error.qa_code = "coverage"
        render_incidents.render_failed(self.cfg, "src_a", 1, {}, error)

    def board(self):
        return status.board(self.cfg, [{"id": "src_a", "title": "Smith squat"}], [], time.time())

    def test_impact_evidence_next_step_and_owner_are_listed_and_nothing_is_written(self):
        before = (self.cfg["data"] / render_incidents.STORE).read_bytes()
        [row] = [x for x in self.board()["items"] if x["id"].startswith("render-")]
        self.assertEqual((row["bucket"], row["owner"], row["alert"]), ("trouble", "Engineering", True))
        self.assertEqual(row["title"], "Smith squat v1: incomplete frame coverage")
        self.assertIn("isn't delivered", row["result"])
        self.assertIn("evidence:", row["result"])
        self.assertIn("not acknowledged", row["result"])
        self.assertTrue(row["next"])
        self.assertNotIn("secret", json.dumps(row))
        self.assertEqual((self.cfg["data"] / render_incidents.STORE).read_bytes(), before)

    def test_off_hides_them_and_an_unreadable_store_is_said(self):
        self.cfg["render_diagnosis"] = {"enabled": False}
        self.assertEqual([x for x in self.board()["items"] if x["id"].startswith("render-")], [])
        self.cfg["render_diagnosis"] = {"enabled": True}
        (self.cfg["data"] / render_incidents.STORE).write_bytes(b"not a database" * 100)
        self.assertIn(("Render incidents", "unavailable"),
                      [(x["what"], x["state"]) for x in self.board()["sources"]])


class RenderHandoffs(unittest.TestCase):
    """OF-036: an owner's decision is listed under what needs them, the reviewer's under waiting."""

    def test_buckets_follow_who_decides(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        cfg = config(Path(t.name).resolve())
        cfg["render_diagnosis"] = {"enabled": True}
        for job, reason in (("src_a", PermissionError("x")), ("src_b", "conflict")):
            render_incidents.render_blocked(cfg, job, 1, {}, reason)
        rows = [x for x in status.board(cfg, [], [], time.time())["items"] if x["id"].startswith("render-")]
        self.assertEqual(sorted((x["bucket"], x["owner"]) for x in rows), [("needs", "Ose"), ("waiting", "Dot")])


if __name__ == "__main__":
    unittest.main()
