import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import autoedit  # noqa: E402

PS = """  100     1 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome about:blank --headless=old --user-data-dir=/T/puppeteer_dev_chrome_profile-Ab
  101   100 /Applications/Google Chrome.app/Contents/Frameworks/Helper --type=renderer --user-data-dir=/T/puppeteer_dev_chrome_profile-Ab --headless
  200   555 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome about:blank --headless=old --user-data-dir=/T/puppeteer_dev_chrome_profile-Cd
  300     1 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome
"""


class ReapTest(unittest.TestCase):
    def test_only_orphaned_renderer_browsers_are_ended(self):
        killed = []
        with mock.patch.object(autoedit.subprocess, "run", return_value=mock.Mock(stdout=PS)), \
                mock.patch.object(autoedit.os, "kill", side_effect=lambda pid, sig: killed.append(pid)), \
                mock.patch.object(autoedit.time, "sleep"):
            self.assertEqual(autoedit.reap_render_browsers(), 1)
        self.assertEqual(set(killed), {100})  # not a live render's browser (200), not the user's Chrome (300)


if __name__ == "__main__":
    unittest.main()
