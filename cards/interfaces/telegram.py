"""The Telegram bot: python -m cards.interfaces.telegram, kept running by launchd (cards telegram start). Plain code, no AI (ADR-0003).

It sends each clip that is ready as a Drive link with Approve, Redo and Drop, and anything waiting for the admin as soon as it
happens. Only the account that connected with the setup code is obeyed. What the admin types back goes on exactly as typed.
The token is in secrets.json, never in the database or a log.
"""
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

import psycopg
from psycopg.rows import dict_row

from cards.creator import slots
from cards.db import server
from cards.media import share

API = os.environ.get("CARDS_TELEGRAM_API") or "https://api.telegram.org"
POLL = 10                                  # seconds Telegram may hold a request open while nothing happens; new work waits at most this
SCOPES = {"edit": "The video", "copy": "Only the words", "both": "Both"}
log = logging.getLogger("telegram")


class Refused(Exception):
    """Telegram said no: the reason is its own description, never the address, which holds the token."""


class Bot:
    def __init__(self, token: str):
        self.token = token

    def __call__(self, method: str, **params):
        req = urllib.request.Request(f"{API}/bot{self.token}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=POLL + 15) as r:
                got = json.load(r)
        except urllib.error.HTTPError as e:
            got = json.load(e) if e.headers.get_content_type() == "application/json" else {"description": f"HTTP {e.code}"}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Refused(f"Telegram could not be reached: {getattr(e, 'reason', e)}") from None
        if not got.get("ok"):
            raise Refused(got.get("description") or "Telegram refused")
        return got["result"]


# ---------------------------------------------------------------- setup, from the terminal

def setup(token: str) -> str:
    """Check the token, keep it, and make the code that connects the admin's account. Returns the bot's name and the code."""
    me = Bot(token)("getMe")
    code = secrets.token_hex(4)
    server.save_secrets({"telegram_token": token, "telegram_claim": hashlib.sha256(code.encode()).hexdigest()})
    with server.connect("cards_admin") as con:
        con.execute("select telegram_reset()")
    return me["username"], code


# ---------------------------------------------------------------- messages

def buttons(rows) -> dict:
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


def clip_people(con, m: dict) -> dict:
    return con.execute("select clip_people(%s, %s) p", [m["card_id"], m["version"]]).fetchone()["p"]


def clip_text(con, m: dict) -> str | None:
    """None when the clip is no longer waiting for this decision."""
    c = con.execute("""select c.label, c.plan, c.post_by, c.post_by_why, c.status, c.step, c.current_version, v.copy, v.proposed_time, v.critic_not_satisfied, v.duration_s,
                                (select proof -> 'handover' ->> 'what_changed' from punches where card_id = c.id and version = v.version and step = 3 and result = 'pass'
                                  order by id desc limit 1) what_changed
                         from cards c join card_versions v on v.card_id = c.id and v.version = %s where c.id = %s""",
                    [m["version"], m["card_id"]]).fetchone()
    if not c or c["status"] != "open" or c["step"] != 6 or c["current_version"] != m["version"]:
        return None
    lines = [f"#{m['card_id']} v{m['version']}: {c['label']}", m["link"], ""]
    if c["what_changed"]:
        lines += [f"What changed: {c['what_changed']}", ""]
    for x in (about := clip_people(con, m))["people"]:
        if not x["asked"]:
            lines += [f"With you: {x['who']}. Tag lets you send their @.", ""]
    if c["plan"].get("made_for"):
        lines += [f"Made for {c['plan']['made_for'].capitalize()}: {c['plan']['made_for_why']}", ""]
    for platform, copy in sorted((c["copy"] or {}).items()):
        lines.append(f"{platform.capitalize()}: {copy['title']}\n{copy['caption']} {' '.join(copy.get('hashtags') or [])}".strip())
    lines += [f"Tagged on {_names([p])}: {' '.join('@' + h for h in some)}" for p, some in sorted(about["tags"].items())]
    when = slots.for_card(con, m["card_id"], m["version"])
    lines += ["", f"Post time if you approve now: {when.astimezone(slots.zone()):%a %d %b %H:%M}" if when else "Post time: none planned yet"]
    if c["post_by"]:
        lines.append(f"Post by {c['post_by']:%a %d %b}: {c['post_by_why']}")
    if (late := slots.too_late(con, m["card_id"], when)):
        lines.append(f"{late}, and nothing is free before it. Another time lets you choose a time yourself.")
    if (near := slots.held(con, m["card_id"], m["version"])):
        lines.append(f"It waits until then: the same lesson was in \"{near['about'][:120]}\" ({near['on'][:10]}). Another time sends it sooner.")
    if c["critic_not_satisfied"]:
        lines.append(f"The Critic would send it back: {c['critic_not_satisfied']}")
    return "\n".join(lines)


CHECKS = {                                 # what a failed automatic check means, for someone who only sees the clip
    "opens": "the video file does not play to the end", "format": "the video file has the wrong format", "audio_present": "the video has no sound",
    "lengths_match": "the video is longer or shorter than planned", "motion": "the picture seems to stand still", "hash": "the video file changed after it was made",
    "planned_words": "not all of your words were heard in the finished video", "last_word": "your last words were not heard at the end",
    "whole_sentences": "it starts or ends in the middle of a sentence", "captions": "the subtitles don't match your words",
    "set_unbroken": "a set is cut in the middle", "opener_fade": "the opening footage is not right", "titles": "the title is missing or leaves too early",
    "live": "it doesn't say that you are answering a viewer", "dates": "the days or measurements on screen may be wrong",
    "opening": "the opening is not right", "topics": "it talks about something you keep out of clips", "copy_rules": "a title or caption breaks a rule"}


def plain(reason: str) -> str:
    """A failed check's reason in plain words. Anything else is already a sentence."""
    parts = [p.partition(":")[0].strip() for p in reason.split("; ")]
    known = [CHECKS[p] for p in parts if p in CHECKS]
    return "The automatic check says " + " and ".join(known) if known and parts[0] in CHECKS else reason


def _names(platforms: list[str]) -> str:
    names = [{"tiktok": "TikTok", "youtube": "YouTube"}.get(p, p.capitalize()) for p in sorted(platforms)]
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


def alert_text(con, m: dict) -> tuple[str, dict | None]:
    if not m["card_id"]:
        return m["reason"] or "Something needs you", None
    c = con.execute("""select c.label, c.status, c.step, c.stuck_owner, c.redo_limit_hit, (select reason from punches where card_id = c.id and version = c.current_version and result = 'stuck'
                         and proof ? 'wanted_scope' order by id desc limit 1) held from cards c where id = %s""", [m["card_id"]]).fetchone()
    text = f"#{m['card_id']}{' needs you' if c['status'] == 'stuck' else ''}: {c['label']}\n\n{plain(m['reason'] or 'It is waiting for an answer')}"
    if c["redo_limit_hit"] and c["held"] and plain(c["held"]) not in text:
        text += f"\n\nWhy it was held: {plain(c['held'])}. The Editor tried again and it still says so. The clip itself may be fine."
    if m["link"]:
        text += f"\n\nWatch it: {m['link']}"
    q = con.execute("select question from questions where card_id = %s and answer is null order by id desc limit 1", [m["card_id"]]).fetchone()
    if q and q["question"] not in text:
        text += f"\n\nQuestion: {q['question']}"
    if c["status"] != "stuck" or c["stuck_owner"] != "admin":
        return text, None
    if c["step"] == 7:                                            # approved, but it could not be posted (ADR-0024)
        others, rows = _names(m["fits"] or []), [[("Try again", f"m{m['id']}:again"), ("Drop", f"m{m['id']}:drop")]]
        if others:
            text += f"\n\nPost to the others: it goes to {others} at the time you approved, with the same video and captions."
            rows.insert(0, [("Post to the others", f"m{m['id']}:others")])
        return text + "\n\nTry again: only helps once the problem above is solved. Drop: it is not posted anywhere.", buttons(rows)
    return text + "\n\nAnswer: say if it is good or what is wrong, and it goes on with your words. Drop: it is not made.", buttons([[("Answer", f"m{m['id']}:answer"), ("Drop", f"m{m['id']}:drop")]])


STATUS = re.compile(r"^\W*(status\b|where('?s| is| are)\b.*\b(pipeline|clips?)\b)", re.I)
WORK = {"editor": "being edited", "checks": "in the automatic checks", "critic": "with the Critic", "publisher": "being scheduled", "strategist": "with the Strategist",
        "producer": "being looked at by the Producer"}
NAMES = {"instagram": "instagram", "insta": "instagram", "ig": "instagram", "tiktok": "tiktok", "facebook": "facebook", "fb": "facebook", "youtube": "youtube"}


def handles(text: str) -> dict | None:
    """{platform: handle} from what the admin wrote, {} for no tag, None when it can't be read. Without a platform it is Instagram."""
    if re.fullmatch(r"\W*(no|none|nope|skip)\b.*", text.strip(), re.I | re.S):
        return {}
    found = re.findall(r"(?:\b(instagram|insta|ig|tiktok|facebook|fb|youtube)\b\W*)?@([A-Za-z0-9._-]{1,40})", text, re.I)
    if not found and re.fullmatch(r"[A-Za-z0-9._-]{2,40}", text.strip()):
        found = [("", text.strip())]
    return {NAMES[(p or "instagram").lower()]: h.rstrip(".") for p, h in found} or None


def status_text(con) -> str:
    """Where everything is, read from the database: no agent, no cost (ADR-0036)."""
    rows = lambda q: con.execute(q).fetchall()
    day = lambda t: f"{t.astimezone(slots.zone()):%a %d %b %H:%M}"
    now = datetime.now().astimezone()
    lines = []
    if (p := rows("select reason from pauses where ended_at is null limit 1")):
        lines += [f"Paused: {p[0]['reason']}", ""]
    work = rows("""select r.agent, coalesce(c.label, 'a new video') as what from runs r left join cards c on c.id = r.card_id where r.ended_at is null order by r.id""")
    lines += ["Working on now:" if work else "Nothing is being worked on right now.", *(f"- {w['what']}: {WORK.get(w['agent'], w['agent'])}" for w in work)]
    if rows("select 1 from chores where name = 'fetch' and started_at > coalesce(ok_at, 'epoch') and started_at > now() - interval '6 hours'"):
        lines.append("- a new video is being fetched and written out")
    if (later := rows("""select label from cards c where status = 'open' and step between 3 and 5
                          and not exists (select 1 from runs where card_id = c.id and ended_at is null) order by id""")):
        lines += ["", "Next in line:", *(f"- {x['label']}" for x in later)]
    waiting = rows("""select c.id, c.label from cards c where c.status = 'open' and c.step = 6 and exists (select 1 from messages m
                       where m.card_id = c.id and m.version = c.current_version and m.kind = 'clip' and m.sent_at is not null and m.answered_at is null) order by c.id""")
    lines += ["", f"Waiting for you: {len(waiting)} clip(s)", *(f"- #{x['id']} {x['label']}" for x in waiting)]
    lines += [f"- #{x['id']} {x['label']}: it needs an answer" for x in rows("select id, label from cards where status = 'stuck' and stuck_owner = 'admin' order by id")]
    if (n := rows("select count(*) n from messages where kind in ('question', 'proposal') and sent_at is not null and answered_at is null")[0]["n"]):
        lines.append(f"- {n} question(s) above")
    ahead = [(t, label) for t, _, label, *_ in slots.planned(con) if t > now]
    lines += ["", f"Approved and planned: {len(ahead)} clip(s)" + (f", the last on {day(ahead[-1][0])}" if ahead else ""), *(f"- {day(t)}: {label}" for t, label in ahead[:3])]
    bad = rows("""select c.label, string_agg(p.platform, ',' order by p.platform) on_, p.state from posts p join cards c on c.id = p.card_id
                   where p.state in ('failed', 'unclear') group by c.id, c.label, p.state order by c.id""")
    lines += [f"- {b['label']}: {'not scheduled' if b['state'] == 'failed' else 'to be confirmed'} on {_names(b['on_'].split(','))}" for b in bad]
    lines.append(f"Live so far: {rows('select count(distinct card_id) n from posts where state = $$live$$')[0]['n']} clip(s)")
    return "\n".join(lines)


def review_text(con, m: dict) -> str:
    """What became of one video: the clips being made, what was set aside and why, and the footage kept."""
    s = con.execute("select kind, filmed_at, duration_s from sources where id = %s", [m["source_id"]]).fetchone()
    cards = con.execute("select label from cards where source_id = %s order by id", [m["source_id"]]).fetchall()
    shelf = con.execute("select * from shelf where source_id = %s and card_id is null order by id", [m["source_id"]]).fetchall()
    day = f" from {s['filmed_at'].astimezone(slots.zone()):%a %d %b}" if s["filmed_at"] else ""
    lines = [f"Your {s['kind']}{day} ({float(s['duration_s']) / 60:.0f} min) has been reviewed.", "",
             "Clips being made:" if cards else "No clips from this one.", *(f"- {c['label']}" for c in cards)]
    aside = [h for h in shelf if h["state"] == "shelved" and h["kind"] != "footage"]
    for title, some, key in (("Set aside, and what would make it work:", aside, "rescue"), ("Left out:", [h for h in shelf if h["state"] == "dropped"], "reason")):
        if some:
            lines += ["", title, *(f"- {h['label']}: {(h[key] or h['reason'])[:220]}" for h in some)]
    if (footage := [h["label"] for h in shelf if h["state"] == "shelved" and h["kind"] == "footage"]):
        lines += ["", "Footage kept for later: " + ", ".join(footage)]
    return "\n".join(lines)


def question_text(con, m: dict) -> tuple[str, dict]:
    h = con.execute("select question, use_by from shelf where id = %s", [m["shelf_id"]]).fetchone()
    return (f"A question about your video:\n\n{h['question']}" + (f"\n\nIt is kept until {h['use_by']:%a %d %b}." if h["use_by"] else "")
            + "\n\nAnswer: your words go to the Producer, who looks at it again. No: it stays set aside.",
            buttons([[("Answer", f"m{m['id']}:answer"), ("No", f"m{m['id']}:no")]]))


def _quote(text: str, most: int = 700) -> str:
    text = text.strip()
    return f'"{text[:most]}…"' if len(text) > most else f'"{text}"'


def _side(s: dict | None) -> str:
    if not s:
        return "none"
    critic = s.get("critic") or {}
    out = [f"v{s['version']}", s.get("link") or "(no link)", f"checks {s.get('checks') or '-'}", f"Critic {critic.get('result') or '-'}"]
    if s.get("admin"):
        out.append(f"you: {s['admin']['result']}")
    return ", ".join(out)


def proposal_text(con, m: dict) -> tuple[str, dict]:
    """A tried skill change and how it did, or an offer to roll an applied one back (ADR-0015)."""
    p = con.execute("select * from proposals where id = %s", [m["proposal_id"]]).fetchone()
    if m["reason"]:
        return (f"Skill change #{p['id']} to {p['skill']}: {m['reason']}\nRoll back puts {p['skill']} back as it was before it.",
                buttons([[("Roll back", f"m{m['id']}:rollback"), ("Keep it", f"m{m['id']}:keep")]]))
    t = p["trial"] or {}
    lines = [f"Skill change #{p['id']} to {p['skill']}", f"Why: {p['why']}", "",
             f"Was: {_quote(p['old_text'])}" if p["old_text"] else "Added at the end:", f"Now: {_quote(p['new_text'])}", "",
             "A post time can't be tried on old clips. The next weeks' posts will show it." if p["skill"] == slots.NAME else
             f"Tried on {len(t.get('clips', []))} clip(s), ${p['cost_usd'] or 0:.2f}" + (f", {t['stopped']}" if t.get("stopped") else "") + ":"]
    for c in t.get("clips", []):
        about = f"your words {_quote(c['words'], 200)}" if c["why"] == "feedback" else "approved before, edited again"
        lines += [f"#{c['card']} ({about})", f"  before: {_side(c.get('old'))}", f"  after: {_side(c.get('new'))}" + (
                  f" ({c['status']})" if c["status"] != "open" else "")]
    lines += [*(f"Not tried: {x}" for x in t.get("left_out", [])), "",
              "Yes writes it into the skill and keeps the old version. Reply to this message to tell the Strategist why."]
    return "\n".join(lines), buttons([[("Yes", f"m{m['id']}:yes"), ("No", f"m{m['id']}:no")]])


def watch(con, m: dict) -> str | None:
    """A link to the clip an alert is about. The alert goes out without one when there is no clip, or it can't be uploaded."""
    v = con.execute("""select v.clip_path, v.video_sha256 from cards c join card_versions v on v.card_id = c.id and v.version = c.current_version
                        where c.id = %s and c.status = 'stuck' and c.stuck_owner = 'admin' and v.video_sha256 is not null""", [m["card_id"]]).fetchone()
    try:
        if not v or not Path(v["clip_path"]).exists():
            return None
        link = share.upload(m["card_id"], m["version"], Path(v["clip_path"]), v["video_sha256"])
        con.execute("select telegram_linked(%s, %s)", [m["id"], link])
        return link
    except (ValueError, OSError) as e:
        log.warning("message %s goes without its clip: %s", m["id"], e)
        return None


def send_due(con, bot: Bot, chat: int) -> None:
    for m in con.execute("""select * from messages where sent_at is null and answered_at is null and failures < 3
                             order by id""").fetchall():
        try:
            if m["kind"] == "clip":
                if not m["link"]:
                    v = con.execute("select clip_path, video_sha256 from card_versions where card_id = %s and version = %s",
                                    [m["card_id"], m["version"]]).fetchone()
                    if clip_text(con, m | {"link": ""}) is None:
                        con.execute("select telegram_skip(%s, 'it moved on before it was sent')", [m["id"]])
                        continue
                    m["link"] = share.upload(m["card_id"], m["version"], Path(v["clip_path"]), v["video_sha256"])
                    con.execute("select telegram_linked(%s, %s)", [m["id"], m["link"]])
                text, keys = clip_text(con, m), buttons([[("Approve", f"m{m['id']}:pass"), ("Another time", f"m{m['id']}:time")],
                                                         [("Redo", f"m{m['id']}:redo"), ("Drop", f"m{m['id']}:drop")],
                                                         *([(f"Tag {x['who']}"[:40], f"m{m['id']}:tag{i}")] for i, x in enumerate(clip_people(con, m)["people"]))])
                if text is None:
                    con.execute("select telegram_skip(%s, 'it moved on before it was sent')", [m["id"]])
                    continue
            elif m["kind"] == "proposal":
                text, keys = proposal_text(con, m)
            elif m["kind"] == "review":
                text, keys = review_text(con, m), None
            elif m["kind"] == "question":
                text, keys = question_text(con, m)
            else:
                m["link"] = m["link"] or watch(con, m)
                text, keys = alert_text(con, m)
            sent = bot("sendMessage", chat_id=chat, text=text[:4000], **({"reply_markup": keys} if keys else {}))
            con.execute("select telegram_sent(%s, %s)", [m["id"], sent["message_id"]])
        except (Refused, ValueError, OSError) as e:
            n = con.execute("select telegram_failed(%s, %s) n", [m["id"], str(e)]).fetchone()["n"]
            log.warning("message %s not sent (%s of 3): %s", m["id"], n, e)


# ---------------------------------------------------------------- what the admin does

class Chat:
    def __init__(self, con, bot: Bot):
        self.con, self.bot = con, bot

    def owner(self):
        return self.con.execute("select * from telegram_owner").fetchone()

    def say(self, chat: int, text: str, **more):
        return self.bot("sendMessage", chat_id=chat, text=text, **more)

    def handle(self, u: dict) -> None:
        o = self.owner()
        if "callback_query" in u:
            q = u["callback_query"]
            if not o or q["from"]["id"] != o["user_id"]:
                return
            log.info("pressed %s", q.get("data"))
            try:
                self.bot("answerCallbackQuery", callback_query_id=q["id"])       # first, so the button never seems to hang
            except Refused as e:                                  # pressed too long ago to answer; it still counts
                log.warning("%s", e)
            self.press(o["chat_id"], q)
        elif "message" in u and "text" in u["message"]:
            msg = u["message"]
            if not o:
                self.claim(msg)
            elif msg["from"]["id"] == o["user_id"] and msg["chat"]["id"] == o["chat_id"]:
                self.words(o["chat_id"], msg)

    def claim(self, msg: dict) -> None:
        want = server.passwords().get("telegram_claim")
        parts = msg["text"].split()
        if not want or len(parts) != 2 or parts[0] != "/start" or msg["chat"]["type"] != "private":
            return
        if hashlib.sha256(parts[1].encode()).hexdigest() != want:
            return
        self.con.execute("select telegram_claim(%s, %s)", [msg["from"]["id"], msg["chat"]["id"]])
        server.save_secrets({"telegram_claim": None})
        self.say(msg["chat"]["id"], "Connected. Only this account is obeyed here. Clips that are ready and anything that waits for you "
                                    "will come to this chat.")

    def message(self, mid: int):
        return self.con.execute("select * from messages where id = %s", [mid]).fetchone()

    def answer(self, chat: int, m, result: str, **kw) -> None:
        if result == "pass" and m["kind"] == "clip" and not kw.get("time"):
            kw["time"] = slots.for_card(self.con, m["card_id"], m["version"])
        try:
            r = self.con.execute("select telegram_answer(%s, %s, %s, %s, %s) r",
                                 [m["id"], result, kw.get("scope"), kw.get("words"), kw.get("time")]).fetchone()["r"]
        except psycopg.errors.RaiseException as e:
            if e.diag.message_detail == "bad_proof" and result == "pass" and "post time" in (e.diag.message_primary or ""):
                self.ask(chat, m, {"for": "time"}, "No post time is planned. Send one, like 2026-12-27 19:00")
                return
            self.say(chat, f"#{m['card_id']}: {e.diag.message_primary}")
            return
        if m["chat_message_id"]:
            try:
                self.bot("editMessageReplyMarkup", chat_id=chat, message_id=m["chat_message_id"], reply_markup={"inline_keyboard": []})
            except Refused:
                pass
        done = {"pass": self.approved(m) if result == "pass" else "",
                "redo": "Back to the Editor, which holds it against your rules as they are now" if kw.get("scope") == "rules" else "Sent back to the Editor with your words", "drop": "Dropped", "answer": "Answered. It goes on", "others": f"{self.approved(m)}\nOnly on {_names(m['fits'] or [])}" if result == "others" else "",
                "yes": "Accepted. It is written into the skill in a minute", "no": "It stays set aside" if m["kind"] == "question" else "Turned down", "keep": "Kept",
                "rollback": "The old version goes back in a minute"}[result]
        head = f"Skill change #{m['proposal_id']}" if m["kind"] == "proposal" else "Your answer" if m["kind"] == "question" else f"#{m['card_id']} v{r.get('version', m['version'])}"
        self.say(chat, f"{head}: {done}.")

    def approved(self, m) -> str:
        at = next((t for t, card, *_ in slots.planned(self.con) if card == m["card_id"]), None)
        off = not self.con.execute("select posting_enabled p from settings").fetchone()["p"]
        around = "\n".join(x for x in (slots.too_late(self.con, m["card_id"], at), slots.around(self.con, m["card_id"])) if x)
        return (f"Approved for {at.astimezone(slots.zone()):%a %d %b %H:%M}" if at else "Approved") + (
            ". Posting is off, so nothing is posted" if off else "") + (f".\n{around}" if around else "")

    def ask(self, chat: int, m, waiting: dict, text: str, keys: dict | None = None) -> None:
        prompt = self.say(chat, text, reply_markup=keys or {"force_reply": True, "input_field_placeholder": "Your words"})
        self.con.execute("select telegram_wait(%s, %s)", [m["id"], json.dumps(waiting | {"prompt": prompt["message_id"]})])

    def press(self, chat: int, q: dict) -> None:
        mid, _, action = q.get("data", "").partition(":")
        m = self.message(int(mid[1:])) if mid[1:].isdigit() else None
        if not m:
            return
        if m["answered_at"]:
            self.say(chat, f"#{m['card_id']}: this was already answered.")
            return
        if action in ("yes", "no", "rollback", "keep") and m["kind"] == "proposal" or action == "no" and m["kind"] == "question":
            self.answer(chat, m, action)
        elif action == "pass":
            self.answer(chat, m, "pass")
        elif action == "others" and m["fits"]:
            self.answer(chat, m, "others")
        elif action == "again" and m["kind"] == "alert":
            self.answer(chat, m, "answer", words="Try again")
        elif action == "time" and m["kind"] == "clip":
            self.ask(chat, m, {"for": "time"}, f"#{m['card_id']}: when should it be posted? Like 2026-12-27 19:00. That approves it.")
        elif action == "redo":
            self.bot("editMessageReplyMarkup", chat_id=chat, message_id=m["chat_message_id"],
                     reply_markup=buttons([[("Update to my rules", f"m{m['id']}:rules")], [(text, f"m{m['id']}:{key}") for key, text in SCOPES.items()]]))
        elif action == "rules" and m["kind"] == "clip":
            self.answer(chat, m, "redo", scope="rules")
        elif action in SCOPES:
            self.ask(chat, m, {"for": "redo", "scope": action}, f"#{m['card_id']}: what is wrong? Your words go to the Editor exactly as "
                                                                 "you write them.")
        elif action == "drop":
            self.ask(chat, m, {"for": "drop"}, f"#{m['card_id']}: why drop it? Your words are kept with the card.")
        elif action.startswith("tag") and action[3:].isdigit() and m["kind"] == "clip":
            people = clip_people(self.con, m)["people"]
            if int(action[3:]) < len(people):
                who = people[int(action[3:])]["who"]
                self.ask(chat, m, {"for": "tag", "who": who}, f"What is the Instagram of {who}? Like @name. For another platform write it too, like: tiktok @name. "
                                                              "Write no if they are not to be tagged.")
        elif action == "answer":
            self.ask(chat, m, {"for": "answer"}, "Your answer:" if m["kind"] == "question" else f"#{m['card_id']}: your answer:")

    def words(self, chat: int, msg: dict) -> None:
        text, to = msg["text"], (msg.get("reply_to_message") or {}).get("message_id")
        if not to and STATUS.search(text):
            self.say(chat, status_text(self.con)[:4000])
            return
        if text.startswith("/"):
            self.say(chat, "Use the buttons under a clip or a question, or write status. Anything else you write is kept for the Strategist.")
            return
        m = None
        if to and (p := self.con.execute("select * from messages where kind = 'proposal' and chat_message_id = %s", [to]).fetchone()):
            self.con.execute("select reply_to_proposal(%s, %s)", [p["proposal_id"], text])
            self.say(chat, f"Skill change #{p['proposal_id']}: your words go to the Strategist.")
            return
        if to:
            m = self.con.execute("""select * from messages where answered_at is null and (chat_message_id = %s
                                     or (waiting ->> 'prompt')::bigint = %s) order by id desc limit 1""", [to, to]).fetchone()
        m = m or self.con.execute("select * from messages where waiting is not null and answered_at is null").fetchone()
        if not m:
            self.con.execute("select note_rule(%s)", [text])
            self.say(chat, "Kept for the Strategist, exactly as you wrote it. It looks at it with the next clips.")
            return
        waiting = m["waiting"] or ({"for": "answer"} if m["kind"] in ("alert", "question") else {})
        kind = waiting.get("for")
        if kind == "redo":
            self.answer(chat, m, "redo", scope=waiting["scope"], words=text)
        elif kind == "drop":
            self.answer(chat, m, "drop", words=text)
        elif kind == "tag":
            tags = handles(text)
            if tags is None:
                self.say(chat, "Send it like @name, or write no.")
                return
            self.con.execute("select telegram_tag(%s, %s, %s)", [m["id"], waiting["who"], json.dumps(tags)])
            self.say(chat, (f"Saved: {waiting['who']} is " + ", ".join(f"@{h} on {_names([p])}" for p, h in tags.items()) if tags else f"Saved: {waiting['who']} is not tagged")
                     + ". It counts for every clip of this video that you approve from now on. The clip still waits for your decision.")
        elif kind == "answer":
            self.answer(chat, m, "answer", words=text)
        elif kind == "time":
            try:
                when = datetime.fromisoformat(text.strip())
                when = when if when.tzinfo else when.replace(tzinfo=slots.zone())
            except ValueError:
                self.say(chat, "That is not a time. Send one like 2026-12-27 19:00")
                return
            self.answer(chat, m, "pass", time=when)
        else:
            self.say(chat, f"#{m['card_id']}: use the buttons under it: Approve, Redo or Drop.")


# ---------------------------------------------------------------- running

def sending(bot: Bot, stop: threading.Event) -> None:
    """Uploads and sends what is due, beside the listening: an upload takes minutes, and a press has to be answered at once (ADR-0035)."""
    wait = 1
    while not stop.is_set():
        try:
            with server.connect("cards_telegram", row_factory=dict_row) as con:
                while not stop.is_set():
                    con.execute("select telegram_take()")
                    if (o := con.execute("select chat_id from telegram_owner").fetchone()):
                        send_due(con, bot, o["chat_id"])
                    wait = 1
                    stop.wait(POLL)
        except Exception as e:                                    # whatever it is, sending goes on; the bot must not go quiet
            log.warning("sending: %s; trying again in %s s", e, wait)
            stop.wait(wait)
            wait = min(wait * 2, 300)


def main() -> int:
    logging.basicConfig(filename=server.home() / "logs/telegram.log", level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    token = server.passwords().get("telegram_token")
    if not token:
        log.error("no token: run cards telegram setup")
        return 1
    bot, offset, wait = Bot(token), None, 1
    threading.Thread(target=sending, args=(bot, threading.Event()), daemon=True).start()
    log.info("listening")
    while True:
        try:
            with server.connect("cards_telegram", row_factory=dict_row) as con:
                chat = Chat(con, bot)
                while True:
                    for u in bot("getUpdates", timeout=POLL, allowed_updates=["message", "callback_query"],
                                 **({"offset": offset} if offset else {})):
                        offset = u["update_id"] + 1
                        try:
                            chat.handle(u)
                        except (Refused, psycopg.errors.RaiseException) as e:
                            log.warning("update %s: %s", u["update_id"], e)
                    wait = 1
        except (Refused, psycopg.OperationalError) as e:
            log.warning("%s; trying again in %s s", e, wait)
            time.sleep(wait)
            wait = min(wait * 2, 300)


if __name__ == "__main__":
    sys.exit(main())
