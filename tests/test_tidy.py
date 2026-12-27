"""Freeing the Mac of what Drive has (ADR-0022), against a stand-in for rclone.

Run: .venv/bin/python -m unittest tests.test_tidy
"""
import json
from pathlib import Path
from unittest import mock

from cards.db import server
from cards.media import media, share
from cards.runtime import launcher, listener, tidy
from tests import test_publisher
from tests.test_cards import setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)


class Tidy(test_publisher.Approved):
    def made(self, words="video"):
        """A clip on disk as the Editor leaves it, sent to the admin, so it is in Drive."""
        card = self.pick()
        folder = self.home / "clips" / f"card{card}" / "v1"
        folder.mkdir(parents=True, exist_ok=True)
        for name in ("final-1.mp4", "d1.mp4", "d1.mp4.wav"):
            (folder / name).write_bytes(words.encode())
        (folder / "edit.json").write_text(json.dumps({"file": "final-1.mp4", "sha256": sha(words)}))
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        self.punch("editor", card, 3, "pass", proof={"clip_path": str(folder / "final-1.mp4"), "video_sha256": sha(words), "edit_sha256": sha("plan"),
                   "duration_s": 28, "summary": "note", "copy": test_publisher.test_telegram.test_cards.COPY,
                   "used": [{"source": source, "start_s": 10, "end_s": 38, "how": "picture"}]})
        self.check(card)
        self.review(card)
        self.sql("update deliveries set state = 'done', lease_expires_at = null where consumer = 'agents' returning 1")
        return card, folder

    def send(self, card):
        self.connect()
        self.call("cards_admin", "telegram_send", card)
        self.round()
        return self.sql("select id from messages where card_id = %s and kind = 'clip'", card)[0][0]

    def tidy(self):
        self.sql("update runs set ended_at = now() where ended_at is null returning 1")
        with server.connect("cards_listener") as con:
            con.execute("select chore_started('tidy')")
            tidy.tidy(con)
            con.execute("select chore_ended('tidy')")
            return tidy.due(con)

    def left(self, folder):
        return sorted(f.name for f in folder.iterdir() if ".mp4" in f.name)

    def test_a_clip_leaves_the_mac_once_drive_has_it_and_its_edit_stays(self):
        card, folder = self.made()
        self.tidy()
        self.assertEqual(self.left(folder), ["d1.mp4", "d1.mp4.wav", "final-1.mp4"])            # Drive doesn't have it yet
        self.send(card)
        with server.connect("cards_listener") as con:
            self.assertTrue(tidy.due(con))                                                      # the upload itself starts it
        self.assertFalse(self.tidy())
        self.assertEqual(self.left(folder), [])
        self.assertTrue((folder / "edit.json").exists())
        share.bring_back(card, folder / "final-1.mp4")
        self.assertEqual(media.sha256(folder / "final-1.mp4"), sha("video"))

    def test_a_clip_that_differs_from_drives_copy_stays(self):
        card, folder = self.made()
        self.send(card)
        (folder / "final-1.mp4").write_bytes(b"other")
        self.tidy()
        self.assertIn("final-1.mp4", self.left(folder))

    def test_it_is_posted_from_drive_when_the_mac_copy_is_gone(self):
        card, folder = self.made()
        self.update(data=f"m{self.send(card)}:pass")
        self.tidy()
        self.assertEqual(self.left(folder), [])
        self.publish(self.job("publisher"))
        posts = self.sql("select posts from dry_runs where card_id = %s", card)[0][0]
        self.assertTrue(all(x["faults"] == [] and "drive.example" in x["send"]["media"][0] for x in posts.values()), posts)

    def test_a_copy_that_goes_back_for_new_words_is_kept_while_it_is_worked_on(self):
        card, folder = self.made()
        self.send(card)
        self.decide(card, "redo", scope="copy", reason="shorter caption")
        self.tidy()
        self.assertEqual(self.left(folder), ["d1.mp4", "d1.mp4.wav", "final-1.mp4"])

    def test_the_live_goes_when_every_clip_from_it_is_decided(self):
        live = self.home / "media/live/tidy.mp4"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_bytes(b"a whole live")
        card, _ = self.made()
        source = self.sql("select source_id from cards where id = %s", card)[0][0]
        before = self.sql("select path, content_hash from sources where id = %s", source)[0]
        self.sql("update sources set path = %s, content_hash = %s, producer_done_at = now(), kind = 'live' where id = %s returning 1", str(live), sha("a whole live"), source)
        self.addCleanup(self.sql, "update sources set path = %s, content_hash = %s where id = %s returning 1", *before, source)
        self.sql("update cards set status = 'dropped' where source_id = %s and id <> %s returning 1", source, card)
        with mock.patch.object(tidy.drive, "still_there", return_value=True):
            self.tidy()
            self.assertTrue(live.exists())
            self.update(data=f"m{self.send(card)}:pass")
            self.tidy()
        self.assertFalse(live.exists())

    def test_only_an_event_starts_it_and_only_when_it_is_on(self):
        self.sql("delete from chores where name = 'tidy' returning 1")
        self.send(self.made()[0])
        for on, wanted in ((False, None), (True, "tidy")):
            li = mock.Mock(chore=None, stopping=False, cfg={"chores": {}, "tidy": on}, logs=self.home)
            with server.connect("cards_listener") as li.con, mock.patch.object(launcher, "chore", side_effect=lambda n: ([n], {})):
                li.spawn.return_value = {}
                listener.Listener.start_chore(li)
                self.assertEqual(li.spawn.call_args and li.spawn.call_args.args[0], wanted)
        self.tidy()
        with server.connect("cards_listener") as con:
            self.assertFalse(tidy.due(con))
