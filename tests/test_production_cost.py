"""What one batch costs, counted on identical offline fixtures: Notion reads and writes, model calls, local audio
checks, renders, playback checks and plans. Everything external is an in-memory stand-in (Notion at the HTTP level, the
model at common.claude_cli, media functions at their edges), so the same scenario runs on any version of the engine:

  python3 -B tests/test_production_cost.py <engine folder>     prints the counts for that engine as JSON

These are counts from fixtures, never an estimate of a live month."""
import contextlib
import copy
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ENGINE = Path(os.environ.get("OF001_ENGINE") or Path(__file__).resolve().parents[1] / "engine")
sys.path.insert(0, str(ENGINE))
import autoedit as ae  # noqa: E402
import common  # noqa: E402
import live  # noqa: E402
import notion_api  # noqa: E402
import script  # noqa: E402
import sync  # noqa: E402

CAND_DB, CAL_DB, LOG_DB = "c" * 31 + "1", "c" * 31 + "2", "c" * 31 + "3"
BOT, DOT, OSE, CONNECTOR = "bot-user", "dot-user", "ose-user", "connector-user"
SID = "src_5717171717aa"
NOTION_GET = notion_api.get


# ---------- Notion, in memory, at the HTTP level ----------

class Reply(io.BytesIO):
    def __init__(self, body: dict, when: datetime):
        super().__init__(json.dumps(body).encode())
        self.headers = {"Date": when.strftime("%a, %d %b %Y %H:%M:%S GMT")}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def rich(text: str) -> list:
    return [{"type": "text", "plain_text": text, "text": {"content": text}}] if text else []


class FakeNotion:
    """Pages, blocks, comments and database queries. Times are rounded down to the minute, as Notion's are."""
    SCHEMAS = {
        CAND_DB: {"Candidate": "title", "Live": "select", "Source": "url", "Start": "rich_text", "End": "rich_text",
                  "Kind": "select", "Reps": "number", "Production's call": "select", "Decision": "select",
                  "Why": "rich_text", "Version": "number", "Status": "select", "Card": "url", "Live ID": "rich_text",
                  "Candidate ID": "rich_text"},
        CAL_DB: {"Name": "title", "Status": "status", "Platform": "multi_select", "Pre-edit review": "select",
                 "Script version": "rich_text", "Publish decision": "select", "Publish time": "date",
                 "Production status": "select", "Footage or edit": "rich_text", "Published post": "url",
                 "Height (confirmed)": "rich_text", "Shoot-day weight (confirmed)": "rich_text"},
        LOG_DB: {"Entry": "title", "Who": "select", "For": "select", "Type": "select", "Status": "select",
                 "Details": "rich_text", "Ref": "rich_text", "Reply": "rich_text", "Card": "relation"}}

    def __init__(self):
        self.now = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
        self.pages, self.blocks, self.comments = {}, {}, {}
        self.calls, self.cap, self.n = [], 100, 0
        self.faults = []      # [(when: "before"|"after", match(method, path, body), code or Exception)]: each used once
        self.hide_authors = False
        self.before = None    # called with (method, path) ahead of every request, e.g. to edit a card mid-run

    # -- bookkeeping
    def tick(self, minutes: float = 10):
        self.now += timedelta(minutes=minutes)

    def stamp(self) -> str:
        return self.now.replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def new_id(self) -> str:
        self.n += 1
        return f"{self.n:032x}"

    def who(self, user):
        return {} if self.hide_authors else {"object": "user", "id": user}

    def touch(self, pid, user):
        self.pages[pid].update(last_edited_time=self.stamp(), last_edited_by=self.who(user))

    # -- content
    def typed(self, db, props) -> dict:
        out = {}
        for k, t in self.SCHEMAS[db].items():
            v = copy.deepcopy((props.get(k) or {}).get(t))
            if t in ("title", "rich_text"):
                v = [dict(x, plain_text=x.get("plain_text") or x["text"]["content"]) for x in v or []]
            elif t in ("relation", "multi_select"):
                v = v or []
            out[k] = {"type": t, t: v}
        bad = set(props) - set(self.SCHEMAS[db])
        if bad:
            raise ValueError(f"no such property {bad}")
        return out

    def create(self, db, props, children=(), user=BOT) -> dict:
        pid = self.new_id()
        self.pages[pid] = {"object": "page", "id": pid, "url": f"https://www.notion.so/{pid}", "archived": False,
                           "parent": {"database_id": db}, "properties": self.typed(db, props), "created_time": self.stamp(),
                           "created_by": self.who(user)}
        self.blocks[pid], self.comments[pid] = [], []
        self.append(pid, children, user)
        self.touch(pid, user)
        return self.pages[pid]

    def append(self, pid, children, user=BOT) -> list:
        out = []
        for c in children:
            t = c["type"]
            bid = self.new_id()
            body = copy.deepcopy(c[t])
            kids = body.pop("children", [])
            body["rich_text"] = [dict(x, plain_text=x.get("plain_text") or x["text"]["content"])
                                 for x in body.get("rich_text") or []]
            b = {"object": "block", "id": bid, "type": t, t: body, "has_children": bool(kids),
                 "created_by": self.who(user), "last_edited_by": self.who(user),
                 "created_time": self.stamp(), "last_edited_time": self.stamp()}
            self.blocks.setdefault(pid, []).append(b)
            self.blocks[bid] = []
            if kids:
                self.append(bid, kids, user)
            out.append(b)
        return out

    def markdown(self, pid, md, user=CONNECTOR):
        """What the connector writes for a script's markdown (the base engine posts through it)."""
        kids = []
        for ln in md.splitlines():
            if not ln.strip():
                continue
            m = re.match(r"(#{1,3}) (.*)", ln)
            t, text = (f"heading_{len(m[1])}", m[2]) if m else ("bulleted_list_item", ln.strip()[2:]) \
                if ln.strip().startswith("- ") else ("paragraph", ln)
            kids.append({"type": t, t: {"rich_text": rich(re.sub(r"</?b>", "", text))}})
        self.append(pid, kids, user)

    # -- what people do in Notion
    def set(self, pid, name, value, user=DOT):
        t = self.pages[pid]["properties"][name]["type"]
        v = {"title": lambda: rich(value), "rich_text": lambda: rich(value), "number": lambda: value, "url": lambda: value,
             "date": lambda: {"start": value} if value else None}.get(t, lambda: {"name": value} if value else None)()
        self.pages[pid]["properties"][name] = {"type": t, t: v}
        self.touch(pid, user)

    def prop(self, pid, name):
        return notion_api.prop(self.pages[pid], name)

    def comment(self, pid, text, user=DOT) -> str:
        c = {"object": "comment", "id": self.new_id(), "created_by": self.who(user), "rich_text": rich(text),
             "created_time": self.stamp(), "last_edited_time": self.stamp()}
        self.comments[pid].append(c)  # a comment doesn't move the page's last_edited_time
        return c["id"]

    def edit_comment(self, pid, cid, text):
        c = next(x for x in self.comments[pid] if x["id"] == cid)
        c.update(rich_text=rich(text), last_edited_time=self.stamp())

    def text(self, b) -> str:
        return notion_api.plain((b.get(b["type"]) or {}).get("rich_text"))

    def lines(self, pid) -> list:
        return [self.text(b) for b in self.blocks[pid]]

    def edit_line(self, pid, old, new, user=DOT, last=True):
        hits = [b for b in self.blocks[pid] if old in self.text(b)]
        b = hits[-1 if last else 0]
        b[b["type"]]["rich_text"] = rich(self.text(b).replace(old, new))
        b.update(last_edited_time=self.stamp(), last_edited_by=self.who(user))
        self.touch(pid, user)

    def write_under(self, pid, heading, lines, user=DOT):
        """Lines a person types right under the last heading with this name (made at the end if there is none)."""
        bl = self.blocks[pid]
        at = [i for i, b in enumerate(bl) if b["type"].startswith("heading") and self.text(b).strip() == heading]
        kids = [{"type": "paragraph", "paragraph": {"rich_text": rich(x)}} for x in lines]
        if not at:
            self.append(pid, [{"type": "heading_2", "heading_2": {"rich_text": rich(heading)}}] + kids, user)
        else:
            new = self.append(pid, kids, user)
            del bl[-len(new):]
            bl[at[-1] + 1:at[-1] + 1] = new
        self.touch(pid, user)

    # -- queries
    def match(self, page, f) -> bool:
        if not f:
            return True
        if "and" in f:
            return all(self.match(page, x) for x in f["and"])
        if "or" in f:
            return any(self.match(page, x) for x in f["or"])
        if f["property"] not in page["properties"]:
            raise ValueError(f"Could not find property {f['property']}")
        v = notion_api.prop(page, f["property"])
        cond = next(v2 for k, v2 in f.items() if k != "property")
        op, want = next(iter(cond.items()))
        return {"equals": lambda: v == want, "is_not_empty": lambda: bool(v), "is_empty": lambda: not v,
                "contains": lambda: want in (v or ""), "starts_with": lambda: (v or "").startswith(want)}[op]()

    def paged(self, rows, cursor):
        a = int(cursor or 0)
        more = a + self.cap < len(rows)
        return {"results": copy.deepcopy(rows[a:a + self.cap]), "has_more": more,
                "next_cursor": str(a + self.cap) if more else None}

    # -- the wire
    def urlopen(self, req, timeout=None):
        if isinstance(req, str) or "api.notion.com" not in req.full_url:
            raise AssertionError(f"a live call was attempted: {req if isinstance(req, str) else req.full_url}")
        path = req.full_url.split("/v1/", 1)[1]
        method, body = req.get_method(), json.loads(req.data) if req.data else None
        if self.before:
            self.before(method, path)
        self.calls.append((method, path.split("?")[0], body))
        for i, (when, hit, err) in enumerate(self.faults):
            if hit(method, path, body):
                del self.faults[i]
                if when == "after":
                    self.handle(method, path, body)
                if isinstance(err, int):
                    raise urllib.error.HTTPError(req.full_url, err, "x", {"Retry-After": "0"}, io.BytesIO(b"{}"))
                raise err
        try:
            return Reply(self.handle(method, path, body), self.now)
        except (KeyError, ValueError, IndexError) as e:
            raise urllib.error.HTTPError(req.full_url, 400, str(e), {}, io.BytesIO(repr(e).encode())) from e

    def handle(self, method, path, body):
        path, _, q = path.partition("?")
        q = dict(x.split("=", 1) for x in q.split("&") if x)
        bits = path.split("/")
        bits = [b.replace("-", "") if len(b.replace("-", "")) == 32 else b for b in bits]
        if path == "users/me":
            return {"object": "user", "id": BOT, "type": "bot"}
        if bits[0] == "databases" and method == "GET":
            return {"properties": {k: {"type": t} for k, t in self.SCHEMAS[bits[1]].items()}}
        if bits[0] == "databases":
            rows = [p for p in self.pages.values() if p["parent"]["database_id"] == bits[1]
                    and self.match(p, body.get("filter"))]
            return self.paged(rows, body.get("start_cursor"))
        if bits[0] == "comments" and method == "GET":
            return self.paged(self.comments[q["block_id"]], q.get("start_cursor"))
        if bits[0] == "blocks" and method == "GET":
            return self.paged(self.blocks[bits[1]], q.get("start_cursor"))
        if bits[0] == "blocks":
            assert len(body["children"]) <= 100, "Notion takes at most 100 blocks a request"
            out = self.append(bits[1], body["children"])
            if bits[1] in self.pages:
                self.touch(bits[1], BOT)
            return {"results": out}
        if path == "pages":
            assert len(body.get("children") or []) <= 100, "Notion takes at most 100 blocks a request"
            return copy.deepcopy(self.create(body["parent"]["database_id"], body["properties"], body.get("children") or ()))
        if bits[0] == "pages" and method == "GET":
            return copy.deepcopy(self.pages[bits[1]])
        if bits[0] == "pages":
            p = self.pages[bits[1]]
            new = self.typed(p["parent"]["database_id"], body["properties"])
            p["properties"].update({k: new[k] for k in body["properties"]})
            self.touch(bits[1], BOT)
            return copy.deepcopy(p)
        raise ValueError(path)

    # -- counting
    def reads(self) -> int:
        return sum(1 for m, p, _ in self.calls if m == "GET" or p.endswith("/query"))

    def writes(self) -> list:
        return [(m, p, b) for m, p, b in self.calls if m != "GET" and not p.endswith("/query")]

    def cards(self) -> list:
        return [p for p in self.pages.values() if p["parent"]["database_id"] == CAL_DB]

    def rows(self, db) -> list:
        return [p for p in self.pages.values() if p["parent"]["database_id"] == db]


# ---------- the source: one synthetic live ----------

def talk(text: str, at: float) -> list:
    return [{"w": w, "start": round(at + 0.4 * i, 2), "end": round(at + 0.4 * i + 0.35, 2)} for i, w in enumerate(text.split())]


SPEECH = ("So people ask me how I keep going when the gym feels slow. I just show up and do the first set. "
          "That is the whole trick for me.")
WORDS = talk("Alright we are live from the gym today.", 5.0) + talk(SPEECH, 60.0) + talk("Anyway let me grab some water.", 80.0)


def one_set(n, exercise, at, done=6, tried=6, **kw) -> dict:
    return {"n": n, "exercise": exercise, "from": at - 4, "to": at + 36, "setup_at": at, "end_at": at + 28.0,
            "rep_ends": [at + 4 * (i + 1) for i in range(done)], "reps": done, "attempted": tried, "in_frame": True,
            "out_of_frame": [], "continuous": True, "others": None, "notes": "", **kw}


FOUND = {"candidates": [
    {"kind": "Mindset", "title": "How I Keep Going", "start": 60.0, "end": 71.5, "set": None, "opening": "So people ask me",
     "closing": "That is the whole trick for me.", "payoff": "show up for the first set", "shown": "talking to camera",
     "others": None, "trims": []},
    {"kind": "Lift", "title": "Six Clean Hammer Curls", "start": 120, "end": 148, "set": 1, "opening": "he grips the bells",
     "closing": "the bells are racked", "payoff": "a full clean set", "shown": "lifting", "others": None, "trims": []}],
    "banked": []}


class FakeModel:
    """Answers each prompt the engine sends as the fixture's truth would, and counts calls by what was asked."""
    KINDS = [("create card", "In the Notion data source"), ("post script", "Write a pre-edit script to the Notion page"),
             ("read card", "Read the Notion page"), ("reconcile", "A reviewer approved this pre-edit script"),
             ("bank or revise", "Decide what they ask production to do NOW"), ("revise", "You revise a pre-edit script"),
             ("conflict", "Two instructions for the same short-video cut"), ("find moments", "You find standalone short posts"),
             ("rework", "asked for a rework"), ("look", "In this stretch"), ("ending", "He is finishing a set of"),
             ("verify lift", "They are contact sheets of the exact clip"), ("count reps", "Count his reps"),
             ("answer log", "replying to a message in the shared"), ("flush log", "Write these items to Notion"),
             ("topics", "Compare their topics"), ("planner read", "Call the Metricool tool getScheduledPosts"),
             ("planner write", "In Metricool brand"), ("planner create", "createScheduledPost"),
             ("link card", "Update one Notion page")]

    def __init__(self, notion: FakeNotion):
        self.notion, self.calls, self.prompts, self.say = notion, [], [], {}

    def cli(self, cmd, prompt, timeout):
        kind = next((k for k, mark in self.KINDS if mark in prompt), "other")
        self.calls.append(kind)
        self.prompts.append(prompt)
        if hasattr(common, "count_model"):  # the engine counts its calls inside claude_cli, which this stands in for
            common.count_model({})
        out = self.say[kind](prompt) if kind in self.say else getattr(self, kind.replace(" ", "_"), lambda p: {})(prompt)
        if isinstance(out, Exception):
            raise out
        return subprocess.CompletedProcess(cmd, 0, stdout=out if isinstance(out, str) else json.dumps(out), stderr="")

    def create_card(self, p):
        n = self.notion
        name = json.loads(re.search(r'Name = (".*?(?<!\\)"), Status', p, re.S)[1])
        ver = re.search(r'"Script version" = "([^"]*)"', p)[1]
        pg = n.create(CAL_DB, {"Name": {"title": rich(name)}, "Status": {"status": {"name": "In review"}},
                               "Pre-edit review": {"select": {"name": "Pending"}}, "Script version": {"rich_text": rich(ver)}},
                      user=CONNECTOR)
        n.markdown(pg["id"], re.search(r"<<<MARKDOWN\n(.*)\nMARKDOWN>>>", p, re.S)[1])
        return pg["url"]

    def post_script(self, p):
        n, pid = self.notion, notion_api.page_id(re.search(r"Notion page (\S+)\. Do", p)[1])
        n.markdown(pid, re.search(r"<<<MARKDOWN\n(.*)\nMARKDOWN>>>", p, re.S)[1])
        n.set(pid, "Pre-edit review", "Pending", CONNECTOR)
        n.set(pid, "Script version", re.search(r'"Script version" to "([^"]*)"', p)[1], CONNECTOR)
        return "DONE"

    def read_card(self, p):
        n, pid = self.notion, notion_api.page_id(re.search(r"Notion page (\S+) \(", p)[1])
        v = n.prop(pid, "Script version")
        notes = notion_api.version_notes(sync_cfg[0], pid, int(re.match(r"v(\d+)", v)[1])) or {}
        return {"review": n.prop(pid, "Pre-edit review"), "version": v, "section": "\n".join(n.lines(pid)),
                "notes": "\n".join([notes.get("text") or ""] + [notion_api.plain(c["rich_text"]) for c in n.comments[pid]]).strip()}

    def reconcile(self, p):
        return {"changed": False}

    def bank_or_revise(self, p):
        return {"decision": "revise", "why": "asks for a change"}

    def revise(self, p):
        plan = json.loads(re.search(r"CURRENT PLAN \(JSON\): (.*)\nEARLIER VERSIONS", p, re.S)[1])
        t = re.search(r'title "([^"]+)"', p[p.index("WHY A NEW VERSION"):])
        return {"changed": True, "title": t[1] if t else plan["title"], "subtitle": None, "data_card_lines": None,
                "drop": [], "payoff_lands": {"kind": "spoken", "scene": 1, "promise": "x", "quote": "show up"}}

    def find_moments(self, p):
        return copy.deepcopy(FOUND)

    def look(self, p):
        return {"on_camera": True, "focus": "him", "private_chat": False, "shown": "talking to camera"}

    def ending(self, p):  # frames every 0.25 s from 3 s before the approved end: at rest 2 s in
        return {"settled": 9, "weight_first": "in_hands", "weight_last": "racked", "cut": None}

    def verify_lift(self, p):
        return {"setup": 2, "reps": [{"end": 16 * (i + 1), "completed": True} for i in range(6)], "in_frame": True,
                "out_of_frame": [], "cut": None, "others": None, "box": [0, 0, 1, 1]}

    def count_reps(self, p):
        return {"reps": [{"end": 16 * (i + 1), "completed": True} for i in range(6)]}

    def answer_log(self, p):
        return {"kind": "request", "answer": "Noted."}


sync_cfg = [None]  # the profile in play, for the fake model's card read


def approval_line(notion: FakeNotion, pid: str) -> str | None:
    """The approval line the card names last (a plan's newest version, or a format), or None."""
    got = re.findall(r"Approve (?:format \S+ )?v\d+ · [0-9a-f]{12}", "\n".join(notion.lines(pid)))
    return got[-1] if got else None


class World:
    """One profile in a temporary folder, with every external edge replaced and counted."""

    def __init__(self, one_pass=True, **over):
        self.d = Path(tempfile.mkdtemp())
        self.notion, self.local = FakeNotion(), []
        self.model = FakeModel(self.notion)
        self.heard = lambda a, b: [dict(w) for w in WORDS if w["end"] > a and w["start"] < b]
        self.playback = []
        ws = self.d / "ws"
        self.cfg = {
            "name": "t", "display_name": "T", "dir": self.d, "data": ws / "data", "out": ws / "out", "inbox": ws / "inbox",
            "lives": ws / "lives", "env": {"NOTION_TOKEN": "test"}, "speaker": "Ose", "theme": {"font": "Barlow"},
            "people": {"creator": "Ose", "reviewer": "Dot", "pronoun": "he"}, "approval": {"render_signoff": True},
            "drive": {"lives": "Lives"}, "metricool": {"brand_id": 1, "timezone": "America/New_York", "networks": ["tiktok"]},
            "release": {"spacing_hours": 48},
            "notion": {"calendar": "collection://cal", "calendar_db": CAL_DB, "log": "collection://" + LOG_DB,
                       "log_open_view": f"https://www.notion.so/{LOG_DB}?v=1",
                       "decisions_view": f"https://www.notion.so/{CAL_DB}?v=2"},
            "live": {"candidates_db": CAND_DB, "rules": "Ose is central."}}
        if one_pass:  # synthetic Notion accounts: whose words count for the creator's and the reviewer's own decisions
            self.cfg["production_review"] = {"enabled": True, "identities": {"creator": OSE, "reviewer": DOT}}
        self.cfg.update(over)
        sync_cfg[0] = self.cfg
        for k in ("data", "out", "inbox", "lives"):
            self.cfg[k].mkdir(parents=True)
        self.media = self.cfg["lives"] / "gym.mp4"
        self.media.write_bytes(b"live" * 1000)
        self.render_dir = self.d / "render"
        (self.render_dir / "src").mkdir(parents=True)
        for f in ("src/Short.tsx", "src/Root.tsx", "src/index.ts", "package-lock.json"):
            (self.render_dir / f).write_text("renderer " + f)
        self.con = sqlite3.connect(self.cfg["data"] / "studio.db")
        ae.db(self.cfg).close()
        script.table(self.con)
        self.con.execute("create table if not exists publish (source_id text primary key, status text, created_at text, meta text)")
        self.con.commit()
        self.lives({SID: self.live()})
        self.media_hashes = {}

    def live(self, sid=SID, sets=None, **kw) -> dict:
        src = self.cfg["data"] / "sources" / sid
        src.mkdir(parents=True, exist_ok=True)
        (src / "manifest.json").write_text(json.dumps({"source_id": sid, "path": str(self.media), "filename": "gym.mp4",
                                                       "duration_s": 600.0, "transcript": {"words": WORDS}}))
        return {"sid": sid, "local": str(self.media), "original": "gym.mp4", "drive_id": "D" * 24,
                "received": "2026-12-20T15:00:00+00:00", "status": "sets_checked", "tries": {}, "duration_s": 600.0,
                "words": len(WORDS), "sets": sets or {"0": one_set(1, "hammer curl", 120.0)}, **kw}

    def lives(self, d):
        (self.cfg["data"] / "live.json").write_text(json.dumps({"lives": d, "names": {"gym.mp4": SID}, "drive": {}}))

    def state(self) -> dict:
        return json.loads((self.cfg["data"] / "live.json").read_text())

    # -- the edges
    def cut_clip(self, src, rngs, out):
        self.local.append("cut")
        out.write_bytes(json.dumps(rngs).encode() * 50)

    def ingest_file(self, cfg, path, sid):
        self.local.append("clip transcription")
        a = float(json.loads(path.read_bytes().split(b"]]")[0] + b"]]")[0][0])
        b = float(json.loads(path.read_bytes().split(b"]]")[0] + b"]]")[0][1])
        words = [dict(w, start=round(w["start"] - a, 2), end=round(w["end"] - a, 2)) for w in self.heard(a, b)
                 if w["start"] >= a and w["end"] <= b + 0.01]
        man = {"source_id": sid, "path": str(path), "filename": path.name, "duration_s": round(b - a, 2), "width": 1080,
               "height": 1920, "orientation": "vertical", "created": None,
               "transcript": {"words": words, "text": " ".join(w["w"] for w in words), "word_count": len(words)}}
        return self.register(sid, man)

    def lift_manifest(self, cfg, path, sid):
        a, b = json.loads(path.read_bytes().split(b"]]")[0] + b"]]")[0]
        return self.register(sid, {"source_id": sid, "path": str(path), "filename": path.name, "duration_s": round(b - a, 2),
                                   "lift_only": True, "created": None, "transcript": {"words": [], "text": ""}})

    def register(self, sid, man):
        p = self.cfg["data"] / "sources" / sid
        p.mkdir(parents=True, exist_ok=True)
        (p / "manifest.json").write_text(json.dumps(man))
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        con.execute("insert or replace into sources (id, path, filename, duration_s, manifest) values (?,?,?,?,?)",
                    (sid, man["path"], man["filename"], man["duration_s"], str(p / "manifest.json")))
        con.commit()
        con.close()
        return man

    def window_words(self, cfg, src, a, b):
        self.local.append("boundary audio check")
        return self.heard(a, b)

    def render(self, cfg, job, props, out, post=None, title=None):
        self.local.append("render")
        (job / "job.json").write_text(json.dumps(props))
        out.write_bytes(json.dumps([props["hook"]["title"], props["durationInSeconds"], len(props["words"])]).encode() * 20)

    def verify(self, out, plan, man, words, listen=None):
        self.local.append("playback check")
        self.playback.append(Path(out).name)
        return {"file": Path(out).name, "heard": "", "captions": "", "problems": [], "captions_match": 1.0}

    def qa(self, *a, **k):
        self.local.append("picture check")
        return []

    @contextlib.contextmanager
    def on(self):
        import ingest
        sync_cfg[0] = self.cfg
        ps = [mock.patch.object(notion_api, "get", NOTION_GET),  # other test files replace it and leave it replaced
              mock.patch("urllib.request.urlopen", self.notion.urlopen),mock.patch("common.claude_cli", self.model.cli),
              mock.patch("time.sleep", lambda s: None),
              mock.patch("live.cut_clip", self.cut_clip), mock.patch("live.ingest_file", self.ingest_file),
              mock.patch("live.lift_manifest", self.lift_manifest), mock.patch("live.window_words", self.window_words),
              mock.patch("live.sheets", lambda *a, **k: [Path("sheet.jpg")]), mock.patch("live.count_reps", self.count_reps),
              mock.patch("autoedit.render", self.render), mock.patch("autoedit.qa_video", self.qa),
              mock.patch("autoedit.verify_export", self.verify), mock.patch("autoedit.RENDER", self.render_dir),
              mock.patch("autoedit.cut", lambda src, rngs, job, full=False: round(sum(b - a for a, b in rngs), 2)),
              mock.patch("autoedit.clips_cover", lambda p: []), mock.patch("autoedit.clear_progress", lambda: None),
              mock.patch("autoedit.audio_levels", lambda *a, **k: []),
              mock.patch("sync.pipeline", lambda n: self.cfg), mock.patch("script.broll_library", lambda c: {}),
              mock.patch.object(common, "USAGE_LOG", self.d / "usage.jsonl"), mock.patch.object(ingest, "FFMPEG", Path("/none"))]
        with contextlib.ExitStack() as st, contextlib.redirect_stdout(io.StringIO()) as out:
            for p in ps:
                st.enter_context(p)
            self.said = out
            yield self

    def count_reps(self, cfg, lv, c, a, b, box):
        self.model.calls.append("count reps")
        return 6

    # -- one watcher pass
    def run_live(self):
        live.run(self.cfg)

    def run_check(self, ready=None, **kw):
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        script.check_scripts(self.cfg, con, ready, None, **kw)
        con.commit()
        con.close()

    def run_sync(self):
        with mock.patch("sys.argv", ["sync.py", "t", "--force", "--no-metricool"]):
            sync.main()

    def watch(self, ready=None):
        self.run_check(ready)
        self.run_live()
        self.run_sync()

    def reset(self):
        self.notion.calls.clear(), self.model.calls.clear(), self.local.clear(), self.model.prompts.clear()

    def counts(self) -> dict:
        n = {k: self.local.count(k) for k in sorted(set(self.local))}
        m = {k: self.model.calls.count(k) for k in sorted(set(self.model.calls))}
        return {"model_calls": len(self.model.calls), "model_by_kind": m, "notion_reads": self.notion.reads(),
                "notion_writes": len(self.notion.writes()), "local": n}

    def row(self, cid) -> str:
        return next(p["id"] for p in self.notion.rows(CAND_DB) if notion_api.prop(p, "Candidate ID") == cid)

    def log_row(self, entry, details="", ref="", who="Dot", for_="Production", reply="") -> str:
        s = lambda v: {"select": {"name": v}}  # noqa: E731
        return self.notion.create(LOG_DB, {"Entry": {"title": rich(entry)}, "Details": {"rich_text": rich(details)},
                                           "Ref": {"rich_text": rich(ref)}, "Who": s(who), "For": s(for_), "Status": s("Open"),
                                           "Type": s("Question"), "Reply": {"rich_text": rich(reply)}}, user=DOT)["id"]

    def card(self, title) -> str:
        return next(p["id"] for p in self.notion.cards() if notion_api.prop(p, "Name") == title)

    def approve(self, pid, user=DOT, prop=True) -> str:
        """The reviewer's one approval: the exact line the card asks for (a plan version or a format), as a comment from
        their own account. prop: they set Pre-edit review to Approved as well, which by itself approves nothing."""
        line = approval_line(self.notion, pid)
        if line:  # an engine from before approval lines (the harness runs on older ones too) has the property only
            self.notion.comment(pid, line, user)
        if prop or not line:
            self.notion.set(pid, "Pre-edit review", "Approved", user)
        return line

    def plans(self) -> list:
        con = sqlite3.connect(self.cfg["data"] / "studio.db")
        out = [dict(zip(("key", "version", "status", "page", "plan", "note"), r)) for r in con.execute(
            "select source_id, version, status, page_url, plan, note from scripts order by source_id")]
        con.close()
        return [dict(x, plan=json.loads(x["plan"])) for x in out]

    def outbox(self) -> list:
        out = []
        for f in ("outbox-sent.jsonl", "outbox.jsonl"):
            p = self.cfg["data"] / f
            out += [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
        return out


def scenario(one_pass=True) -> dict:
    """The acceptance story, stage by stage, with what each stage cost."""
    w, out = World(one_pass), {}

    def stage(name, *steps):
        w.reset()
        w.notion.tick()
        before = len(w.notion.cards()), sum(x["version"] for x in w.plans())
        for s in steps:
            s()
        out[name] = dict(w.counts(), new_cards=len(w.notion.cards()) - before[0],
                         plan_versions=sum(x["version"] for x in w.plans()) - before[1])
    with w.on():
        stage("1 find and batch", w.run_live)
        for c in ("L1", "L2"):
            w.notion.set(w.row(c), "Decision", "Keep")
            w.notion.set(w.row(c), "Why", "Strong, keep it.")
        w.log_row("Keep this live clip: Six Clean Hammer Curls", "Please post it from 0:02:00 to 0:02:28.", ref=f"{SID}#L2")
        stage("2 keep two clips and a matching log row", w.watch)
        stage("3 first unchanged pass", w.watch)
        stage("4 unchanged pass", w.watch)
        pid = w.card("How I Keep Going")
        w.notion.edit_line(pid, 'Title: "How I Keep Going"', 'Title: "Just Show Up"')
        w.notion.set(pid, "Pre-edit review", "Changes requested")
        if not one_pass:  # the base engine acts on a note, not on the edited line alone
            w.notion.write_under(pid, "Dot's notes", ['Use the title "Just Show Up".'])
        stage("5 one edit on one card", w.watch)
        if one_pass:  # one line from the reviewer's own account approves the exact plan (the property alone doesn't)
            w.approve(w.card("Six Clean Hammer Curls"), prop=False)
        else:
            w.notion.set(w.card("Six Clean Hammer Curls"), "Pre-edit review", "Approved")
        stage("6 one approval", w.watch)
        stage("7 unchanged after the render", w.watch)
    return out


# What the engine at f5026d5 did on this story, counted before any change: (model calls, Notion reads, Notion writes) a stage.
BASELINE = [(2, 1, 2), (5, 9, 8), (2, 11, 0), (0, 9, 0), (4, 16, 2), (4, 17, 2), (0, 8, 0)]


class Cost(unittest.TestCase):
    def test_without_the_review_nothing_costs_anything_else_than_before(self):
        got = scenario(False)
        self.assertEqual([(s["model_calls"], s["notion_reads"], s["notion_writes"]) for s in got.values()], BASELINE)

    def test_the_acceptance_story(self):
        s = list(scenario().values())
        keep, first, same, edit, approve, after = s[1:]
        self.assertEqual((keep["model_calls"], keep["new_cards"], keep["plan_versions"]), (0, 2, 2))
        self.assertEqual(keep["local"], {"clip transcription": 1, "cut": 2})  # nothing checked before the batch is checked again
        for x in (first, same, after):  # freshness reads only
            self.assertEqual((x["model_calls"], x["notion_writes"], x["local"], x["plan_versions"]), (0, 0, {}, 0))
        self.assertEqual((edit["model_calls"], edit["plan_versions"], edit["local"]), (0, 1, {}))
        self.assertEqual((approve["model_calls"], approve["local"]), (0, {"picture check": 1, "playback check": 1, "render": 1}))
        self.assertLess(sum(x["model_calls"] for x in s), sum(b[0] for b in BASELINE))
        # the baseline's reads, plus exactly one read of the Production log again right before each new plan is posted
        # (an edited or new request after the first read is never planned or closed unseen)
        self.assertLessEqual(sum(x["notion_reads"] for x in s), sum(b[1] for b in BASELINE) + keep["new_cards"])


if __name__ == "__main__" and len(sys.argv) > 1 and Path(sys.argv[1]).is_dir():
    if str(ENGINE) != str(Path(sys.argv[1]).resolve()):  # import that engine, not this checkout's
        sys.exit(subprocess.run([sys.executable, "-B", __file__, str(Path(sys.argv[1]).resolve()), *sys.argv[2:]],
                                env={**os.environ, "OF001_ENGINE": str(Path(sys.argv[1]).resolve())}).returncode)
    print(json.dumps(scenario("--off" not in sys.argv), indent=1))
    sys.exit()


if __name__ == "__main__":
    unittest.main()
