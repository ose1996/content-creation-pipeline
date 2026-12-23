"""The lock between Watcher cycles and the deployment worker, on temporary folders and a throwaway checkout only. The
shell test runs watch.sh's own guard lines under /bin/bash; nothing else of the Watcher is run."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "engine"))
import deployment_guard as guard  # noqa: E402

LINES = re.search(r'^GUARD=.*?shared 9 \|\| exit 0\n', (ROOT / "engine" / "watch.sh").read_text(), re.M | re.S)[0]


class Temp(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        (self.root / "engine").mkdir()
        shutil.copy(ROOT / "engine" / "deployment_guard.py", self.root / "engine")
        self.where = self.root / "workspace" / ".deploy-guard"

    def cycle(self, then="echo locked; read _"):
        """A shell holding the lock the way watch.sh does, until its input closes."""
        script = f'set -u\nROOT="{self.root}"\n{LINES}{then}\n'
        p = subprocess.Popen(["/bin/bash", "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.stdin.close(), p.wait(10), p.stdout.close(), p.stderr.close()))
        return p

    def finish(self, p):
        p.stdin.close()
        return p.wait(10)

    def free(self):
        with guard.exclusive(self.root, 0) as fd:
            return fd is not None


class Cycles(Temp):
    def test_passive_marker_read_does_not_create_the_guard_folder(self):
        self.assertIsNone(guard.read_marker(self.root))
        self.assertFalse((self.root / "workspace").exists())

    def test_initial_clear_guard_status_is_available_to_the_passive_page(self):
        where = guard.folder(self.root)
        guard.publish(self.root, "")
        self.assertIn('"paused": false', (where / "guard-status.js").read_text())

    def test_the_lock_outlives_the_helper_and_two_pipelines_share_it(self):
        self.assertFalse((self.root / "workspace").exists())  # a first run sets it up and goes on normally
        one = self.cycle()
        self.assertEqual(one.stdout.readline(), "locked\n")
        two = self.cycle()
        self.assertEqual(two.stdout.readline(), "locked\n")
        self.assertEqual(self.where.stat().st_mode & 0o777, 0o700)
        self.assertFalse(self.free())
        self.finish(one)
        self.assertFalse(self.free())
        self.finish(two)
        self.assertTrue(self.free())

    def test_a_child_left_behind_still_holds_it(self):
        p = self.cycle("sleep 2 >/dev/null 2>&1 &\necho locked")
        self.assertEqual((p.stdout.readline(), p.wait(10)), ("locked\n", 0))
        self.assertFalse(self.free())
        with guard.exclusive(self.root, 10, poll=0.1) as fd:
            self.assertIsNotNone(fd)

    def test_a_waiting_worker_makes_new_runs_stand_aside_and_is_not_starved(self):
        running = self.cycle()
        running.stdout.readline()
        seen = []

        def sleep(_):
            if not seen:
                late = self.cycle("echo ran")
                seen.append((late.wait(10), late.stdout.read()))
                self.finish(running)
            time.sleep(0.05)

        with guard.exclusive(self.root, 10, sleep=sleep) as fd:
            self.assertIsNotNone(fd)
            during = self.cycle("echo ran")
            self.assertEqual((during.wait(10), during.stdout.read()), (0, ""))
        self.assertEqual(seen, [(0, "")])
        after = self.cycle("echo ran")
        self.assertEqual((after.wait(10), after.stdout.read()), (0, "ran\n"))

    def test_an_inherited_descriptor_keeps_the_exclusive_lock(self):
        with guard.exclusive(self.root, 0) as fd:
            child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, pass_fds=(fd,),
                                     start_new_session=True)
        try:
            self.assertFalse(self.free())
        finally:
            child.communicate(b"\n", timeout=10)
        self.assertTrue(self.free())

    def test_links_and_loose_permissions_are_refused(self):
        guard.folder(self.root)
        (self.where / "lock").symlink_to(self.root / "elsewhere")
        p = self.cycle("echo ran")
        self.assertNotEqual((p.wait(10), p.stdout.read()), (0, "ran\n"))
        self.assertFalse((self.root / "elsewhere").exists())
        (self.where / "lock").unlink()
        os.chmod(self.where, 0o755)
        self.assertRaises(guard.GuardError, guard.folder, self.root)


class Startup(Temp):
    def test_the_watchers_own_opening_lines_load_the_profile_settings(self):
        """watch.sh up to its first use of the settings, with a stand-in for common.py: nothing else exists here."""
        head = (ROOT / "engine" / "watch.sh").read_text().split('LOG="$P_DATA/watch.log"')[0]
        (self.root / "engine" / "watch.sh").write_text(head + 'echo "loaded $P_DATA"\n')
        (self.root / "engine" / "common.py").write_text('import sys\nprint(f"P_DATA=synthetic-{sys.argv[2]}")\n')
        done = subprocess.run(["/bin/bash", str(self.root / "engine" / "watch.sh"), "p"], capture_output=True, text=True,
                              env={"HOME": str(self.root), "PATH": "/usr/bin:/bin"}, timeout=30)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "loaded synthetic-p\n", ""))


class Records(Temp):
    def setUp(self):
        super().setUp()
        (self.root / ".gitignore").write_text("workspace/\nengine/\n")
        (self.root / "a.txt").write_text("one\n")
        for args in (("init", "-q"), ("add", "-A"), ("commit", "-qm", "base")):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=self.root,
                           env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(self.root),
                                "GIT_CONFIG_NOSYSTEM": "1"}, check=True)

    def mark(self, state):
        guard.write_marker(self.root, {"state": state, "paths": ["a.txt", "added.txt"]})

    def run_cycle(self):
        p = self.cycle("echo ran")
        return p.wait(10), p.stdout.read(), p.stderr.read()

    def test_applying_refuses_runs_even_with_a_clean_checkout(self):
        self.mark("applying")
        code, out, err = self.run_cycle()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("paused", err)
        self.assertIn('"paused": true', (self.where / "guard-status.js").read_text())

    def test_mixed_resumes_only_when_the_recorded_paths_match_head(self):
        self.mark("mixed")
        (self.root / "added.txt").write_text("half\n")
        self.assertIn("Production recovery needed", self.run_cycle()[2])
        (self.root / "added.txt").unlink()
        (self.root / "a.txt").write_text("half\n")
        self.assertEqual(self.run_cycle()[1], "")
        (self.root / "a.txt").write_text("one\n")
        self.assertEqual(self.run_cycle()[:2], (0, "ran\n"))
        self.assertIsNone(guard.read_marker(self.root))
        self.assertIn('"paused": false', (self.where / "guard-status.js").read_text())

    def test_a_record_that_cannot_be_trusted_refuses(self):
        guard.folder(self.root)
        path = self.where / "state.json"
        for text in ("{", '{"state": "mixed", "paths": ["../x"]}', '{"state": "done", "paths": ["a"]}'):
            path.write_text(text)
            os.chmod(path, 0o600)
            self.assertEqual(guard.paused(self.root), guard.PAUSED["unsafe"], text)


if __name__ == "__main__":
    unittest.main()
