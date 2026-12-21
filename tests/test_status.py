"""OF-014 status board from temporary records only."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import logbook  # noqa: E402
import notion_api  # noqa: E402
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
const els = {}; const el = () => ({innerHTML:"", textContent:"", hidden:false, dataset:{}, remove(){}});
globalThis.window = globalThis;
globalThis.document = {getElementById: i => els[i] ??= el(), querySelectorAll: () => [], createElement: el,
  body: {appendChild(){}}, title: ""};
globalThis.setInterval = () => 0;
"""


class Board(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.cfg = config(self.root)
        self.cfg["alerts"] = {"enabled": False}
        for target, value in (("status.running", lambda root: []), ("common.USAGE_LOG", self.root / "usage.jsonl"),
                              ("notion_api.get", mock.Mock(side_effect=AssertionError("no service call"))),
                              ("notion_api.query", mock.Mock(side_effect=AssertionError("no service call")))):
            p = mock.patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def test_off_has_no_board(self):
        self.cfg["dashboard"]["enabled"] = False
        self.assertNotIn("board", status.data(self.cfg))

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


if __name__ == "__main__":
    unittest.main()
