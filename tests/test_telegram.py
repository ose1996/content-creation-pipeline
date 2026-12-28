"""The Telegram bot, against stand-ins for Telegram's servers and for rclone. Nothing leaves the Mac."""
import hashlib
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

import psycopg
from psycopg.rows import dict_row

from cards.db import server
from cards.interfaces import cli, telegram
from cards.media import share
from tests import test_cards
from tests.test_cards import setUpModule, sha, tearDownModule  # noqa: F401  (unittest runs these)

TOKEN = "123:secret-token"
ADMIN, STRANGER = 1001, 2002

RCLONE = r'''#!{python}
import hashlib, json, os, shutil, sys
cloud = os.environ["FAKE_CLOUD"]
where = lambda remote: os.path.join(cloud, remote.split(":", 1)[1])
cmd, *rest = sys.argv[1:]
with open(os.path.join(cloud, "calls"), "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\n")
if cmd == "copyto":
    if os.environ.get("FAKE_FAIL"):
        sys.exit("ERROR : quota exceeded")
    if ":" in rest[1]:
        os.makedirs(os.path.dirname(where(rest[1])), exist_ok=True)
    shutil.copyfile(*[where(x) if ":" in x else x for x in rest[:2]])
    if os.environ.get("FAKE_SHORT"):
        open(where(rest[1]), "ab").truncate(10)
elif cmd == "lsjson":
    path = where(rest[-1])
    if not os.path.exists(path):
        sys.exit("ERROR : directory not found")
    listed = []
    for f in [os.path.join(path, n) for n in sorted(os.listdir(path))] if os.path.isdir(path) else [path]:
        data = open(f, "rb").read()
        listed.append({{"Name": os.path.basename(f), "Size": len(data),
                        "Hashes": {{"sha256": hashlib.sha256(data).hexdigest(), "md5": hashlib.md5(data).hexdigest()}}}})
    print(json.dumps(listed))
elif cmd == "link":
    print("https://drive.example/" + rest[0].split(":", 1)[1])
'''


class Telegram(http.server.ThreadingHTTPServer):
    """Answers like Telegram's Bot API, and remembers every call."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.calls, self.updates, self.next_id = [], [], 500

    def said(self, method="sendMessage"):
        return [p for m, p in self.calls if m == method]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        s = self.server
        _, bot, method = self.path.split("/")
        params = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if bot != f"bot{TOKEN}":
            return self.reply(401, {"ok": False, "description": "Unauthorized"})
        s.calls.append((method, params))
        result = {"getMe": {"username": "test_clips_bot"}, "getUpdates": s.updates[:]}.get(method, True)
        if method == "getUpdates":
            s.updates.clear()
        if method == "sendMessage":
            s.next_id += 1
            result = {"message_id": s.next_id}
        self.reply(200, {"ok": True, "result": result})

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Base(test_cards.Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.api = Telegram()
        threading.Thread(target=cls.api.serve_forever, daemon=True).start()
        cls.home = server.home()
        (cls.home / "profile.json").write_text(json.dumps({"drive": {"remote": "drive"}, "telegram": {"clips_folder": "Clips"}}))

    @classmethod
    def tearDownClass(cls):
        cls.api.shutdown()
        super().tearDownClass()

    def setUp(self):
        self.api.calls.clear()
        self.cloud = Path(tempfile.mkdtemp(dir="/tmp"))
        program = self.cloud / "rclone"
        program.write_text(RCLONE.format(python=sys.executable))
        program.chmod(0o700)
        env = {"CARDS_RCLONE": str(program), "FAKE_CLOUD": str(self.cloud)}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(telegram, "API", f"http://127.0.0.1:{self.api.server_port}")):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: [f.unlink() for f in sorted(self.cloud.rglob("*"), reverse=True) if f.is_file()])
        self.sql("delete from telegram_owner returning 1")
        server.save_secrets({"telegram_token": None, "telegram_claim": None})
        self.sql("update deliveries set state = 'done' where consumer = 'telegram' returning 1")
        self.sql("update messages set answered_at = now() where answered_at is null returning 1")
        self.tg = server.connect("cards_telegram", row_factory=dict_row)
        self.addCleanup(self.tg.close)
        self.bot = telegram.Bot(TOKEN)
        self.chat = telegram.Chat(self.tg, self.bot)

    def connect(self):
        with mock.patch.object(telegram.secrets, "token_hex", return_value="c0de"), mock.patch("builtins.print"):
            telegram.setup(TOKEN)
        self.update(text="/start c0de")
        self.api.calls.clear()

    def update(self, text=None, data=None, who=ADMIN, reply_to=None):
        if data:
            u = {"callback_query": {"id": "q", "from": {"id": who}, "data": data}}
        else:
            u = {"message": {"from": {"id": who}, "chat": {"id": who, "type": "private"}, "text": text,
                             **({"reply_to_message": {"message_id": reply_to}} if reply_to else {})}}
        self.chat.handle(u)

    def round(self):
        self.tg.execute("select telegram_take()")
        if (o := self.chat.owner()):
            telegram.send_due(self.tg, self.bot, o["chat_id"])

    def clip(self, video="video"):
        """A card waiting for the admin, with a real file behind it."""
        card = self.ready(video)
        f = self.cloud / f"clip{card}.mp4"
        f.write_bytes(os.urandom(2000))
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        self.sql("update card_versions set clip_path = %s, video_sha256 = %s, proposed_time = now() + interval '1 day' "
                 "where card_id = %s returning 1", str(f), digest, card)
        return card

    def message(self, card):
        return self.tg.execute("select * from messages where card_id = %s order by id desc limit 1", [card]).fetchone()


class Connecting(Base):
    def test_only_the_account_with_the_code_is_obeyed(self):
        self.update(text="/start c0de")                                                  # no code made yet
        self.assertIsNone(self.chat.owner())
        with mock.patch.object(telegram.secrets, "token_hex", return_value="c0de"):
            self.assertEqual(telegram.setup(TOKEN), ("test_clips_bot", "c0de"))
        self.assertEqual(server.passwords()["telegram_token"], TOKEN)
        self.assertEqual((server.home() / "secrets.json").stat().st_mode & 0o777, 0o600)
        said = lambda: next(d for name, _, d in cli.checks() if name == "Telegram")
        for running, what in ((False, "the bot is stopped. Run: cards telegram start"), (True, "waiting for /start <code> in Telegram")):
            with mock.patch.object(cli.service, "loaded", return_value=running):
                self.assertIn(what, said())                                              # set up, not connected yet
        self.update(text="/start wrong", who=STRANGER)
        self.update(text="/start", who=STRANGER)
        self.assertIsNone(self.chat.owner())
        self.update(text="/start c0de")
        self.assertEqual(self.chat.owner()["user_id"], ADMIN)
        self.assertNotIn("telegram_claim", server.passwords())                           # the code works once
        card = self.clip()
        self.round()
        m = self.message(card)
        self.update(data=f"m{m['id']}:pass", who=STRANGER)
        self.update(text="/start c0de", who=STRANGER)
        self.assertEqual(self.chat.owner()["user_id"], ADMIN)
        self.assertEqual(self.state(card)[:2], ("open", 6))
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.con["cards_telegram"].execute("delete from telegram_owner")

    def test_a_wrong_token_is_refused_and_never_shown(self):
        with self.assertRaises(telegram.Refused) as e:
            telegram.setup("999:other")
        self.assertNotIn("999:other", str(e.exception))
        self.assertFalse("telegram_token" in server.passwords())


class Clips(Base):
    def test_a_ready_clip_comes_as_a_checked_link_with_its_buttons(self):
        old = self.clip()                                                                # ready before Telegram was connected
        self.connect()
        card = self.clip()
        self.round()
        self.assertIsNone(self.message(old))
        m = self.message(card)
        text = self.api.said()[-1]["text"]
        keys = [k for row in self.api.said()[-1]["reply_markup"]["inline_keyboard"] for k in row]
        self.assertIn(f"https://drive.example/Clips/card{card}-v1-", text)
        self.assertEqual([k["text"] for k in keys], ["Approve", "Another time", "Redo", "Drop"])
        self.assertEqual(m["link"].split("/")[-1], text.split("\n")[1].split("/")[-1])
        uploaded = (self.cloud / m["link"].split("drive.example/")[1]).read_bytes()
        self.assertEqual(uploaded, Path(self.sql("select clip_path from card_versions where card_id = %s", card)[0][0]).read_bytes())
        self.round()
        self.assertEqual(len(self.api.said()), 1)                                        # sent once
        self.call("cards_admin", "telegram_send", old)
        self.round()
        self.assertIsNotNone(self.message(old)["sent_at"])
        with self.refused("already_sent"):
            self.call("cards_admin", "telegram_send", old)

    def test_approve_once_and_a_second_press_changes_nothing(self):
        self.connect()
        card = self.clip()
        self.round()
        m = self.message(card)
        self.update(data=f"m{m['id']}:pass")
        self.assertEqual(self.sql("select actor, via, result from punches where card_id = %s and step = 6", card), [("admin", "telegram", "pass")])
        self.assertIn("Posting is off", self.api.said()[-1]["text"])
        self.update(data=f"m{m['id']}:pass")
        self.assertIn("already answered", self.api.said()[-1]["text"])
        self.assertEqual(len(self.sql("select 1 from punches where card_id = %s and step = 6", card)), 1)

    def test_approve_without_a_post_time_asks_for_one(self):
        self.connect()
        card = self.clip()
        self.sql("update card_versions set proposed_time = null where card_id = %s returning 1", card)
        self.round()
        m = self.message(card)
        self.update(data=f"m{m['id']}:pass")
        self.assertIn("No post time is planned", self.api.said()[-1]["text"])
        self.update(text="tomorrow")
        self.assertIn("not a time", self.api.said()[-1]["text"])
        self.update(text="2099-01-02 19:00")
        self.assertEqual(self.sql("select proof ->> 'post_time' is not null from punches where card_id = %s and step = 6", card), [(True,)])

    def test_redo_takes_the_admins_words_exactly_as_typed(self):
        self.connect()
        card = self.clip()
        self.round()
        m = self.message(card)
        self.update(data=f"m{m['id']}:redo")
        scopes = self.api.said("editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"][1]
        self.assertEqual([k["text"] for k in scopes], ["The video", "Only the words", "Both"])
        self.update(data=f"m{m['id']}:copy")
        prompt = self.api.next_id
        words = "  The caption says PANTS, it should be gains.\nKeep the rest  "
        self.update(text=words, reply_to=prompt)
        self.assertEqual(self.sql("select actor, via, result, scope, reason from punches where card_id = %s and step = 6", card),
                         [("admin", "telegram", "redo", "copy", words)])
        self.assertEqual(self.state(card)[:2], ("open", 3))
        self.assertEqual(self.message(card)["answer"]["words"], words)

    def test_a_redo_against_the_rules_needs_no_words(self):
        self.connect()
        card = self.clip()
        self.round()
        m = self.message(card)
        self.update(data=f"m{m['id']}:redo")
        [[key], _] = self.api.said("editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(key["text"], "Update to my rules")
        self.update(data=key["callback_data"])
        self.assertIn("rules as they are now", self.api.said()[-1]["text"])
        self.assertEqual(self.state(card)[:2], ("open", 3))
        self.assertEqual(self.sql("select proof ? 'rules' from punches where card_id = %s and result = 'redo'", card), [(True,)])
        self.assertEqual(self.sql("select count(*) from feedback where card_id = %s", card), [(0,)])      # nobody said anything to learn from

    def test_a_press_is_answered_while_a_clip_uploads(self):
        self.connect()
        first = self.clip()
        self.round()
        self.clip("another")
        busy, go, stop = threading.Event(), threading.Event(), threading.Event()

        def slow(*_):
            busy.set()
            go.wait(20)
            return "https://drive.example/late"
        with mock.patch.object(telegram.share, "upload", slow):
            t = threading.Thread(target=telegram.sending, args=(self.bot, stop))
            t.start()
            try:
                self.assertTrue(busy.wait(10))
                self.update(data=f"m{self.message(first)['id']}:pass")
                self.assertEqual(self.sql("select result from punches where card_id = %s and step = 6", first), [("pass",)])
                self.assertFalse(go.is_set())
            finally:
                stop.set()
                go.set()
                t.join(20)
        self.assertIn("https://drive.example/late", self.api.said()[-1]["text"])

    def test_a_press_counts_even_when_it_is_too_old_to_answer(self):
        self.connect()
        card = self.clip()
        self.round()
        real = self.chat.bot

        def bot(method, **params):
            if method == "answerCallbackQuery":
                raise telegram.Refused("query is too old")
            return real(method, **params)
        with mock.patch.object(self.chat, "bot", bot), self.assertLogs("telegram", "WARNING"):
            self.update(data=f"m{self.message(card)['id']}:pass")
        self.assertEqual(self.sql("select result from punches where card_id = %s and step = 6", card), [("pass",)])

    def test_someone_in_the_clip_is_tagged_once_for_the_whole_video(self):
        self.connect()
        cards = [self.clip(), self.clip("other")]
        self.sql("update cards set source_id = (select source_id from cards where id = %s) where id = %s returning 1", cards[0], cards[1])
        con = self.con["postgres"]                                               # what the Editor handed over is history, which cannot change
        con.execute("alter table punches disable trigger user")
        self.addCleanup(con.execute, "alter table punches enable trigger user")
        con.execute("""update punches set proof = proof || '{"handover": {"with_them": ["The barber"]}}' where step = 3 and card_id = any (%s)""", [cards])
        self.round()
        said = self.api.said()[0]
        self.assertIn("With you: the barber", said["text"])
        self.assertEqual(said["reply_markup"]["inline_keyboard"][2][0]["text"], "Tag the barber")
        m = self.message(cards[0])
        self.update(data=f"m{m['id']}:tag0")
        prompt = self.api.next_id
        self.update(text="who knows, ask them", reply_to=prompt)
        self.assertIn("Send it like @name", self.api.said()[-1]["text"])
        self.update(text="@cuts.by_joe, tiktok @joecuts", reply_to=prompt)
        self.assertIn("@cuts.by_joe on Instagram, @joecuts on TikTok", self.api.said()[-1]["text"])
        self.assertIsNone(self.message(cards[0])["answered_at"])                 # the clip still waits
        for card in cards:
            self.update(data=f"m{self.message(card)['id']}:pass")
            self.assertEqual(self.sql("select proof -> 'tags' from punches where card_id = %s and step = 6", card),
                             [({"instagram": ["cuts.by_joe"], "tiktok": ["joecuts"]},)])

    def test_handles_are_read_as_people_write_them(self):
        for text, want in (("@joe", {"instagram": "joe"}), ("joe.cuts", {"instagram": "joe.cuts"}), ("No", {}), ("no tag please", {}), ("TikTok: @a and IG @b.", {"tiktok": "a", "instagram": "b"}),
                           ("I will ask them", None)):
            self.assertEqual(telegram.handles(text), want, text)

    def test_status_says_where_everything_is(self):
        self.connect()
        card = self.clip()
        self.round()
        for ask in ("status", "/status", "Where is the pipeline right now?"):
            self.update(text=ask)
            said = self.api.said()[-1]["text"]
            self.assertRegex(said, r"Waiting for you: \d+ clip\(s\)\n(- .*\n)*- #%s " % card)
            self.assertIn("Approved and planned", said)
        before = self.sql("select count(*) from feedback")[0][0]
        self.update(text="I like clips where the pose is steady")                  # a rule, not a question
        self.assertEqual(self.sql("select count(*) from feedback"), [(before + 1,)])

    def test_drop_needs_a_reason_and_keeps_it(self):
        self.connect()
        card = self.clip()
        self.round()
        m = self.message(card)
        self.update(data=f"m{m['id']}:drop")
        self.update(text="Not a strong moment")
        self.assertEqual(self.state(card)[0], "dropped")
        self.assertEqual(self.sql("select reason from punches where card_id = %s and result = 'drop'", card), [("Not a strong moment",)])

    def test_a_clip_that_moved_on_is_not_sent(self):
        self.connect()
        card = self.clip()
        self.decide(card, "pass")
        self.round()
        self.assertEqual(self.api.said(), [])
        self.assertIsNotNone(self.message(card)["answered_at"])

    def test_a_failed_upload_is_tried_three_times_then_told(self):
        self.connect()
        card = self.clip()
        with mock.patch.dict(os.environ, {"FAKE_SHORT": "1"}):
            for _ in range(4):
                self.round()
        clip = self.tg.execute("select * from messages where card_id = %s and kind = 'clip'", [card]).fetchone()
        self.assertEqual((clip["failures"], clip["sent_at"], clip["last_error"]), (3, None, "The copy on Drive is not complete"))
        self.assertIn("could not be sent", self.api.said()[-1]["text"])
        self.assertEqual(len(self.api.said()), 1)

    def test_a_changed_file_is_never_uploaded(self):
        self.connect()
        card = self.clip()
        Path(self.sql("select clip_path from card_versions where card_id = %s", card)[0][0]).write_bytes(b"other")
        self.round()
        self.assertEqual(self.message(card)["last_error"], f"clip{card}.mp4 is not the clip that was checked")
        calls = (self.cloud / "calls").read_text() if (self.cloud / "calls").exists() else ""
        self.assertNotIn("copyto", calls)


class Alerts(Base):
    def test_a_question_comes_at_once_and_the_answer_reopens_the_card(self):
        self.connect()
        card = self.pick()
        token = self.token("editor", card=card, version=1)
        self.con["cards_agent"].execute("select ask(%s, %s, 1, 'Which machine is this?')", [token, card])
        self.round()
        said = self.api.said()[-1]
        self.assertIn("Which machine is this?", said["text"])
        self.assertEqual([k["text"] for k in said["reply_markup"]["inline_keyboard"][0]], ["Answer", "Drop"])
        self.update(text="A Hoist chest press", reply_to=self.api.next_id)
        self.assertEqual(self.sql("select answer, answered_by from questions where card_id = %s", card), [("A Hoist chest press", "admin")])
        self.assertEqual(self.state(card)[0], "open")

    def test_work_that_stops_for_everyone_is_one_message_without_buttons(self):
        self.connect()
        self.call("cards_listener", "tell_admin", "Claude is signed out")
        self.round()
        self.round()
        self.assertEqual([s["text"] for s in self.api.said()], ["Claude is signed out"])
        self.assertNotIn("reply_markup", self.api.said()[0])

    def test_words_that_answer_nothing_are_kept_for_the_strategist(self):
        self.connect()
        self.update(text="Make the next one shorter")
        self.assertIn("Kept for the Strategist", self.api.said()[-1]["text"])
        self.assertEqual(self.sql("select kind, words, via from feedback order by id desc limit 1"), [("rule", "Make the next one shorter", "telegram")])


class Folder(unittest.TestCase):
    def test_without_a_folder_nothing_is_uploaded(self):
        with mock.patch.object(share.profile, "load", return_value={"drive": {"remote": "drive"}}):
            with self.assertRaisesRegex(ValueError, "clips_folder"):
                share.folder()


if __name__ == "__main__":
    unittest.main()
