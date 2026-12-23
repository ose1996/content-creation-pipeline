#!/usr/bin/env python3
"""The reviewer's routine requests from the Production log: recorded, traced and answered on the same row. Off unless a profile
sets "dot_requests": {"enabled": true} (docs/dot-requests.md).

sync.py only records a request (intake); this file's `run` (watch.sh, before the render lock is taken) does the work:
recorded facts, missing references, reconsideration evidence and one private excerpt. It never renders, publishes,
schedules, approves, banks or changes sharing. Free text is never interpreted: only the fields below are read, and
nothing in a row reaches a model. <reviewer> is the profile's reviewer name (people.reviewer).

    <reviewer> request: facts | references | reconsider | playback | confirm-playback
    <reviewer> request: creative-patterns | creative-pattern-review   (only when listed in "operations")
    Source: <approved recording ID or alias>
    Candidate: <candidate ID>
    Ref: <post or take ID>
    Interval: 00:27:12-00:28:25

Usage: python3 engine/dot_requests.py <pipeline> run|inventory|baseline
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import creative_library  # noqa: E402
import logbook  # noqa: E402

OPERATIONS = ("facts", "references", "reconsider", "playback")
CONFIRM = "confirm-playback"
OUTSIDE = ("publish", "schedule", "unschedule", "approve", "approval", "share", "access", "permission", "release",
           "delete", "metricool", "bank", "unbank", "post")
RETRY = {"tries": 5, "backoff_min": [1, 5, 15, 60]}
POLL_MIN = 10          # how often a row that waits on a person is read again
OURS = "— production"  # every line production writes into a Reply starts with this; the rest is the requester's
FIELD = re.compile(r"^\s*(source|candidate|ref|interval)\s*:\s*(.*?)\s*$", re.I)
CLOCK = r"(\d{1,2}):([0-5]\d):([0-5]\d(?:\.\d{1,3})?)"
INTERVAL = re.compile(rf"{CLOCK}\s*(?:-|–|—|to)\s*{CLOCK}$")
CONFIRMED = re.compile(r"^\s*playback confirmed\s*[.!]?\s*$", re.I)
_ID = re.compile(r"[A-Za-z0-9_.#-]{1,80}")

# What a failure means, who acts, and the fixed words shown for it (raw errors are never shown or replied).
BLOCKERS = {
    "storage": ("ose", "There isn't enough free disk space, or the private storage cap is reached",
                "free space or raise the cap; nothing is deleted to make room"),
    "destination": ("ose", "The approved private delivery destination is inaccessible or not owner-only",
                    "restore the pinned destination folder"),
    "expired": ("ose", "Access to the private delivery destination has expired", "renew the destination access"),
    "route": ("ose", "There is no approved private delivery route", "approve a delivery route"),
    "grant": ("ose", "This row, recording and interval aren't preauthorized for Drive delivery",
              "authorize exactly this delivery in the profile"),
    "sharing": ("ose", "The approved account, folder or file isn't provably owner-only",
                "restore owner-only access in Drive"),
    "collision": ("ose", "Another file in the delivery folder already uses the excerpt's name",
                  "look at it in Drive; nothing is replaced or removed"),
    "remote-changed": ("ose", "The copy sent to Drive changed or is gone", "check it in Drive"),
    "drive-unavailable": ("technical", "Drive couldn't be reached to confirm the delivery", "production checks again"),
    "source-approval": ("ose", "The recording isn't on the approved source list",
                        "add it to the profile's approved sources if it may be used"),
    "source-changed": ("ose", "The recording no longer matches its approved hash", "check the original recording"),
    "permission": ("ose", "Access was refused (permission or sign-in)", "restore access on the Mac or in Notion"),
    "quota": ("ose", "The model sign-in or usage limit stopped a check", "sign in again or wait for the limit to reset"),
    "outside": ("ose", "That is outside what this handler may do (publishing, scheduling, approval and access stay "
                       "with people)", "decide on it in the Production log row"),
    "input-missing": ("technical", "The original recording or its record is missing on this Mac",
                      "the technical queue restores it"),
    "media": ("technical", "The excerpt failed its length, audio or sync check", "the technical queue checks it"),
    "interrupted": ("technical", "An earlier excerpt or delivery was left unconfirmed",
                    "the technical queue reconciles it; nothing is removed by itself"),
    "unverified": ("technical", "The locker-room check couldn't verify the footage", "production checks again"),
    "delivery-unconfirmed": ("technical", "The reply on the row couldn't be confirmed", "production reads it back "
                             "and tries again"),
    "stale": ("technical", "The Production log couldn't be read", "production reads it again"),
    "planner-version": ("technical", "Installed Claude Code version needs model catalog verification",
                        "Production verifies the installed version before retrying"),
    "planner-scope": ("technical", "Metricool planner read failed its read-only scope verification",
                      "Production checks the connection's tool and permission scope"),
    "planner-read": ("technical", "Metricool planner read could not be verified",
                     "Production retries the verified read"),
    "error": ("technical", "A step failed for an unclassified reason", "the technical queue checks the watcher log"),
}


class Blocked(Exception):
    """A fixed blocker category. retry: worth trying again with backoff before it is reported."""

    def __init__(self, category: str, retry: bool = False):
        super().__init__(category)
        self.category, self.retry = category, retry


class Busy(Exception):
    """Another owner holds the render lock: not a failure and no retry is used up."""


class Changed(Exception):
    """The row or its authorization changed while the work was under way: nothing is delivered."""


def settings(cfg: dict) -> dict:
    s = cfg.get("dot_requests")
    return s if isinstance(s, dict) else {}


def enabled(cfg: dict) -> bool:
    return settings(cfg).get("enabled") is True


def creative(cfg: dict) -> tuple[str, ...]:
    """The creative-library operations that are on: the handler enabled and each named in a real list of names."""
    ops = settings(cfg).get("operations")
    if not enabled(cfg) or type(ops) not in (list, tuple) or not all(type(x) is str for x in ops):
        return ()
    return tuple(x for x in creative_library.OPERATIONS if x in ops)


def markers(cfg: dict, row: dict) -> list[str]:
    """Every request line's kind in the Entry and Details."""
    return [m[1].lower() for k in ("entry", "details") for line in str(row.get(k) or "").replace("\\", "").splitlines()
            if (m := marker(cfg).match(line))]


def family(cfg: dict, row: dict) -> str | None:
    """The creative operation a row's Entry or Details names, listed or not; None for every other row."""
    named = [x for x in markers(cfg, row) if x in creative_library.OPERATIONS]
    if not named:
        return None
    kind = request_kind(cfg, row)
    return kind if kind in creative_library.OPERATIONS else named[0]


def standing(cfg: dict) -> dict | None:
    """The standing-playback settings (OF-016) when that mode is fully on, else None. Needs a switch, a durable
    activation time with a zone, the profile's own reviewer and the existing Drive playback route. Anything missing
    or different leaves the mode off, and the fixed grants and pilot are untouched."""
    s = settings(cfg).get("standing")
    play = settings(cfg).get("playback") or {}
    dest = play.get("destination") if isinstance(play.get("destination"), dict) else {}
    if not enabled(cfg) or not isinstance(s, dict) or s.get("enabled") is not True or seconds(s.get("activated")) is None \
            or str(s.get("reviewer") or "") != common.reviewer(cfg) or play.get("enabled") is not True \
            or dest.get("adapter") != "drive":
        return None
    return s


def live(cfg: dict) -> dict:
    """The profile as it is on disk now. A long piece of work asks again at every point where something is sent, so a
    changed or withdrawn setting is seen at once. A profile that can't be read holds the work. A config without a
    profile folder (a test's) is its own current profile."""
    if not cfg.get("dir") or not cfg.get("name"):
        return cfg
    try:
        return common.pipeline(cfg["name"], create=False)
    except (SystemExit, Exception):  # noqa: BLE001
        raise Blocked("route") from None


def policy(cfg: dict) -> dict:
    """What a standing request was accepted under, compared again later: activation, reviewer, channel and the one
    destination. Caps and the locker-room setting are read fresh each time instead."""
    s = standing(cfg) or {}
    d = (settings(cfg).get("playback") or {}).get("destination")
    d = d if isinstance(d, dict) else {}
    return {"activated": s.get("activated"), "reviewer": s.get("reviewer"), "channel": channel(cfg),
            "folder_id": d.get("folder_id"), "folder_name": d.get("folder_name"),
            "owner": str(d.get("owner") or "").strip().casefold()}


def standing_rec(rec: dict) -> bool:
    return bool(rec.get("standing") or (rec.get("params") or {}).get("standing"))


def fixed_row(cfg: dict, pid: str) -> bool:
    """The one row a fixed Drive grant names: it stays on the fixed path, whatever the standing mode says."""
    dest = (settings(cfg).get("playback") or {}).get("destination") or {}
    grant = dest.get("grant") if isinstance(dest, dict) and isinstance(dest.get("grant"), dict) else {}
    return bool(pid) and page_id(str(grant.get("row") or "")) == pid


def request_kind(cfg: dict, row: dict) -> str:
    """The Entry's own request line decides; a later line in the Details can't re-route it (a standing request with
    one is asked about, see strict). Only without one in the Entry does the Details' decide."""
    for k in ("entry", "details"):
        kinds = [m[1].lower() for line in str(row.get(k) or "").replace("\\", "").splitlines()
                 if (m := marker(cfg).match(line))]
        if kinds:
            return kinds[0]
    return ""


def standing_row(cfg: dict, pid: str, row: dict) -> bool:
    """A playback request that the standing mode (not a fixed grant) answers."""
    return standing(cfg) is not None and not fixed_row(cfg, pid) and request_kind(cfg, row) == "playback"


def stamp(t: float | None = None) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds") if t is not None else logbook.now_iso()


def seconds(iso: str | None) -> float | None:
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.timestamp() if d.tzinfo else None


def now_s() -> float:
    return datetime.now(timezone.utc).timestamp()


def classify(e: BaseException) -> str:
    """A fixed category for an exception. The exception's text is only matched, never kept."""
    if isinstance(e, Blocked):
        return e.category
    if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT):
        return "storage"
    if isinstance(e, PermissionError):
        return "permission"
    text = str(e).lower()
    if "no space left" in text:
        return "storage"
    if any(x in text for x in ("usage limit", "quota", "setup-token", "not logged in", "rate limit")):
        return "quota"
    if any(x in text for x in ("api 401", "api 403", "operation not permitted", "permission denied", "unauthorized")):
        return "permission"
    return "error"


# ---------- the durable record ----------

def _private(p: Path) -> None:
    with contextlib.suppress(OSError):
        os.chmod(p, 0o600)


def database(cfg: dict) -> sqlite3.Connection:
    p = cfg["data"] / "dot-requests.db"
    con = sqlite3.connect(p, timeout=30)
    con.execute("create table if not exists requests (row text primary key, id text, data text)")
    con.execute("create table if not exists events (id text, at text, revision int, step text, note text)")
    con.commit()
    _private(p)
    return con


def save(con: sqlite3.Connection, rec: dict, step: str | None = None, note: str = "") -> None:
    """The record, and (with step) one line of its history, in one transaction. History is only ever added to."""
    rec["updated"] = stamp()
    if step:
        rec["last_step"] = step
        con.execute("insert into events values (?, ?, ?, ?, ?)",
                    (rec["id"], rec["updated"], rec["revision"], step, note[:300]))
    con.execute("insert or replace into requests values (?, ?, ?)",
                (rec["row"], rec["id"], json.dumps(rec, ensure_ascii=False)))
    con.commit()


def records(cfg: dict) -> list[dict]:
    """Every request with its history, read without creating anything."""
    p = cfg["data"] / "dot-requests.db"
    if not p.exists():
        return []
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
    try:
        out = [json.loads(d) for (d,) in con.execute("select data from requests")]
        for r in out:
            r["timeline"] = [dict(zip(("at", "revision", "step", "note"), e)) for e in con.execute(
                "select at, revision, step, note from events where id = ? order by rowid", (r["id"],))]
    finally:
        con.close()
    return out


def tracked(con: sqlite3.Connection, row: str) -> dict | None:
    r = con.execute("select data from requests where row = ?", (row,)).fetchone()
    return json.loads(r[0]) if r else None


@contextlib.contextmanager
def lock(cfg: dict):
    """One process works on requests at a time. False: another does; this one leaves them."""
    p = cfg["data"] / ".dot-requests.lock"
    with open(p, "a") as f:
        _private(p)
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


# ---------- reading a row (by code, never from a model's copy) ----------

def page_id(url: str | None) -> str:
    m = re.search(r"([0-9a-f]{32})(?![0-9a-f])", (url or "").split("?")[0].replace("-", ""))
    return m.group(1) if m else ""


def channel(cfg: dict) -> str:
    """The one preauthorized channel: the pinned Production log database. "" when the pin and the profile disagree."""
    pin = page_id(str((settings(cfg).get("channel") or {}).get("log_database") or ""))
    return pin if pin and pin == page_id((cfg.get("notion") or {}).get("log_open_view")) else ""


def read_row(cfg: dict, pid: str) -> dict:
    import notion_api
    p = notion_api.get(cfg, f"pages/{pid}")

    def text(k):
        v = notion_api.prop(p, k)
        return v if isinstance(v, str) else ""

    reply = text("Reply")
    return {"entry": text("Entry"), "details": text("Details"), "reply": reply, "status": text("Status"),
            "who": text("Who"), "ref": text("Ref"), "for": text("For"),
            "reply_user": "\n".join(x for x in reply.splitlines() if not x.lstrip().startswith(OURS)).strip(),
            "created": p.get("created_time"), "parent": page_id((p.get("parent") or {}).get("database_id")),
            "gone": bool(p.get("archived") or p.get("in_trash"))}


def marker(cfg: dict) -> re.Pattern:
    """The line that makes a row a request: "<reviewer> request: <kind>"."""
    return re.compile(rf"^\s*{re.escape(common.reviewer(cfg))} request\s*:\s*([a-z-]+)", re.I)


def is_request(cfg: dict, row: dict) -> bool:
    """A request line anywhere in the title or the details (a sync row's keys or a read row's)."""
    rx = marker(cfg)
    return any(rx.match(line) for k in ("Entry", "Details", "entry", "details")
               for line in str(row.get(k) or "").replace("\\", "").splitlines())


def request_rows(cfg: dict) -> set[str]:
    """The rows that are already tracked requests."""
    p = cfg["data"] / "dot-requests.db"
    if not p.exists():
        return set()
    con = sqlite3.connect(p, timeout=30)
    try:
        return {r for (r,) in con.execute("select row from requests")}
    finally:
        con.close()


def digest(row: dict) -> str:
    return hashlib.sha256(json.dumps([row["entry"], row["details"], row["reply_user"], row["ref"]]).encode()).hexdigest()


def interval(text: str) -> list[float] | None:
    """[start, end] in seconds of "HH:MM:SS-HH:MM:SS"; None when it isn't that or the end isn't after the start."""
    m = INTERVAL.match(text.strip())
    t = [int(m[i]) * 3600 + int(m[i + 1]) * 60 + float(m[i + 2]) for i in (1, 4)] if m else None
    return t if t and t[0] < t[1] else None


STRICT = re.compile(r"^(Source|Interval):[ ]*(\S.*?)[ ]*$")
STRICT_INTERVAL = re.compile(r"\d{2}:[0-5]\d:[0-5]\d-\d{2}:[0-5]\d:[0-5]\d")


def plain(text: str) -> bool:
    """Only printable characters, plain spaces and newlines: no tab, carriage return, other line or paragraph
    separators, odd spaces or invisible format characters that could make one line read two ways."""
    return all(c == "\n" or (unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp") and
                             (c == " " or unicodedata.category(c) != "Zs")) for c in text)


def strict(cfg: dict, row: dict, out: dict) -> None:
    """A standing playback request is read exactly or not at all: the Entry is "<reviewer> request: playback", the
    Details hold one "Source:" and one "Interval: HH:MM:SS-HH:MM:SS" line and nothing else, and a later Reply line of
    either kind corrects it. Nothing is guessed, merged, stripped or partly read (a backslash or a control character is
    a fault, never removed); the Reply can't change the kind. Each fault is a plain question for the row."""
    bad, got = [], {}
    want = f"{common.reviewer(cfg)} request: playback"
    if row["entry"].strip(" ") != want:
        bad.append(f"The Entry must be exactly \"{want}\"")
    if not plain(row["entry"]) or not plain(row["details"]):
        bad.append("The Entry and Details can't hold tabs, carriage returns or hidden characters")
    for block, where in ((row["details"], "Details"), (row["reply_user"], "Reply")):
        seen: dict = {}
        for line in block.split("\n"):
            text = line.strip(" ")
            m = STRICT.match(text)
            if not text or (where == "Reply" and not m):
                continue  # a reply may say anything else; only Source and Interval lines and the confirmation count
            if not m:
                bad.append("Details may hold only one \"Source: <ID or file name>\" line and one "
                           "\"Interval: HH:MM:SS-HH:MM:SS\" line")
                break
            if not plain(m[2]):
                bad.append(f"{m[1]} can't hold tabs, carriage returns or hidden characters")
                continue
            seen.setdefault(m[1], []).append(m[2])
        for k, values in seen.items():
            if len(values) > 1:
                bad.append(f"{where} has more than one {k} line")
            else:
                got[k] = values[0]
    src, span = got.get("Source"), got.get("Interval")
    if src is None:
        bad.append("Add \"Source: <ID or file name>\"")
    elif len(src) > 120 or re.search(r"[/\\\x00-\x1f]|://|\.\.", src):
        bad.append("Source must be a recording ID, alias or file name, not a path or a link")
        src = None
    if span is None:
        bad.append("Add \"Interval: HH:MM:SS-HH:MM:SS\"")
    elif not STRICT_INTERVAL.fullmatch(span) or interval(span) is None:
        bad.append("Interval must be HH:MM:SS-HH:MM:SS with the end after the start")
        span = None
    out.update(source=src, candidate=None, ref=None, kind="playback", problems=list(dict.fromkeys(bad)),
               confirm=any(CONFIRMED.match(x) for x in row["reply_user"].split("\n")),
               interval=interval(span) if span and STRICT_INTERVAL.fullmatch(span) else None)


def parse(cfg: dict, row: dict, pid: str | None = None) -> dict:
    """The explicit fields of a row. A later Reply overrides the request; conflicting values in one place are a
    problem, never a guess."""
    out = {"kind": None, "source": None, "candidate": None, "ref": None, "interval": None, "confirm": False,
           "problems": []}
    kinds = []
    for block in (f"{row['entry']}\n{row['details']}", row["reply_user"]):
        seen: dict = {}
        for line in block.replace("\\", "").splitlines():
            m = marker(cfg).match(line)
            if m:
                kinds.append(m[1].lower())
                continue
            if CONFIRMED.match(line):
                out["confirm"] = True
            f = FIELD.match(line)
            if f and f[2]:
                seen.setdefault(f[1].lower(), set()).add(f[2])
        for k, values in seen.items():
            if len(values) > 1:
                out["problems"].append(f"two different {k.title()} values")
                out[k] = None
            else:
                out[k] = values.pop()
    if kinds:
        out["kind"] = kinds[-1]
        if out["kind"] == CONFIRM:
            out["confirm"] = True
            out["kind"] = kinds[0]
    if not out["ref"] and _ID.fullmatch(row["ref"].replace("\\", "").strip()):
        out["ref"] = row["ref"].replace("\\", "").strip()
    for k in ("source", "candidate", "ref"):
        if out[k] is not None and not _ID.fullmatch(out[k]):
            out["problems"].append(f"{k.title()} isn't a plain ID")
            out[k] = None
    if out["interval"] is not None:
        out["interval"] = interval(out["interval"])
        if out["interval"] is None:
            out["problems"].append("Interval must be HH:MM:SS-HH:MM:SS with the end after the start")
    if standing(cfg) is not None and request_kind(cfg, row) not in ("", CONFIRM):
        out["kind"] = request_kind(cfg, row)  # the Entry's line, whatever a later line says
    if pid and standing_row(cfg, pid, row):
        strict(cfg, row, out)
        out["standing"] = True
    kind = family(cfg, row) or (out["kind"] if out["kind"] in creative(cfg) else None)  # a Reply never leaves it
    if kind:
        creative_fields(cfg, row, kind, out)
    return out


def creative_fields(cfg: dict, row: dict, kind: str, out: dict) -> None:
    """A creative-library request is read exactly or not at all, like a standing one: only its own field lines."""
    got, bad = creative_library.fields(kind, row["details"], row["reply_user"], marker(cfg))
    want = f"{common.reviewer(cfg)} request: {kind}"
    if row["entry"].strip(" ") != want:
        bad.insert(0, f"The Entry must be exactly \"{want}\"")
    if any(x != kind for x in markers(cfg, row)):
        bad.append("The Details name a different operation from the Entry")
    if not all(plain(row[k]) for k in ("entry", "details", "reply_user")):
        bad.append("The row can't hold tabs, carriage returns or hidden characters")
    out.update(kind=kind, source=None, candidate=None, ref=None, interval=None, confirm=False, problems=bad,
               creative=got)


def opted(cfg: dict, pid: str, row: dict) -> bool:
    """New (created on or after "since") or explicitly opted in. Everything older is left alone."""
    s = settings(cfg)
    if pid in {page_id(x) for x in s.get("opt_in_rows") or []}:
        return True
    since, made = seconds(s.get("since")), seconds(row.get("created"))
    return since is not None and made is not None and made >= since


def pin_creative(cfg: dict, rec: dict, row: dict) -> None:
    """A row once seen naming a creative operation, listed or not, well formed or not, stays creative: it can't be
    edited back into another kind of request."""
    if family(cfg, row):
        rec["creative"] = True


def refusal(cfg: dict, rec: dict, row: dict) -> tuple[str, str] | None:
    """Why this row may not be worked on or delivered to now; None when it may. Checked before every piece of work
    and every write, retries included. "closed": the request is over. "held": it waits for its authorization."""
    pin_creative(cfg, rec, row)
    if not channel(cfg) or row["parent"] != channel(cfg):
        return "held", "The row isn't in the authorized channel"
    if row["gone"] or row["status"] == "Done":
        return "closed", "Closed in the log"
    if not is_request(cfg, row):
        return "closed", "Withdrawn: the request line was removed"
    if row["status"] != "Open":
        return "held", "The row isn't Open"
    if rec.get("creative") or family(cfg, row):
        return creative_refusal(cfg, rec, row)
    if standing_rec(rec) or standing_row(cfg, rec["row"], row):
        # Standing mode never falls back to the fixed path: if it is off or changed, the request waits.
        s = standing(cfg)
        if s is None or fixed_row(cfg, rec["row"]) or "playback" not in (settings(cfg).get("operations") or []) \
                or request_kind(cfg, row) != "playback":
            return "held", "Standing playback is off or changed for this row; nothing falls back to another path"
        if rec.get("policy") and rec["policy"] != policy(cfg):
            return "held", "The activation, reviewer, channel or destination changed since this request was accepted"
        if row["who"] != s["reviewer"]:
            return "held", "The row isn't from the configured reviewer"
        if (seconds(row.get("created")) or 0) < seconds(s["activated"]):
            return "held", "The row was created before standing playback was activated"
        if row["for"] not in {"Production", rec.get("for_set")}:  # never Everyone; only a handoff this worker made
            return "held", "The row isn't addressed to production"
        return None
    if not opted(cfg, rec["row"], row):
        return "held", "The row isn't new or opted in"
    if row["for"] not in {"Production", "Everyone", rec.get("for_set")}:
        return "held", "The row isn't addressed to production"
    return None


def creative_refusal(cfg: dict, rec: dict, row: dict) -> tuple[str, str] | None:
    """A creative-library row (its channel and Open status already checked): listed, from the reviewer's label, new or
    opted in, and For production or whoever production itself last handed it to. The shared Notion account still means
    a label isn't proof of who wrote it."""
    kind = family(cfg, row)
    if kind is None:
        return "held", "The row is a creative library request and no longer names one"
    if kind not in creative(cfg):
        return "held", "The creative library operation isn't listed"
    if row["who"] != common.reviewer(cfg):
        return "held", "The row isn't from the configured reviewer"
    if not opted(cfg, rec["row"], row):
        return "held", "The row isn't new or opted in"
    if row["for"] not in {"Production", rec.get("for_set")}:
        return "held", "The row isn't addressed to production"
    return None


def new_record(cfg: dict, pid: str, row: dict) -> dict:
    p = parse(cfg, row, pid)
    at = stamp()
    extra = {"standing": True, "policy": policy(cfg)} if p.get("standing") else {}
    if family(cfg, row):
        extra["creative"] = True  # pinned: an edit can't turn the row into another kind of request
    return {**extra, "id": "dr-" + hashlib.sha256(pid.encode()).hexdigest()[:8], "row": pid, "revision": 1,
            "digest": digest(row), "kind": p["kind"], "params": p, "state": "queued", "owner": "production",
            "next_action": "answer on the next run", "created": row.get("created"), "received": at, "updated": at,
            "tries": 0, "next_try": None, "polled": at, "blocker": None, "pending_reply": None, "replies": 0,
            "evidence": {}, "result": "", "ack_at": None, "delivered_at": None, "confirmed_at": None, "done_at": None}


def confirmed_by_reviewer(cfg: dict, rec: dict, row: dict) -> bool:
    """A standing delivery is confirmed only by the reviewer's own "Playback confirmed" line written after the delivery
    marker that is actually on the row, for the revision that was delivered, with nothing waiting to be sent."""
    s, got, op = standing(cfg), rec["evidence"].get("delivery"), rec.get("delivery_op")
    if not (s and got and op and rec.get("delivered_revision") == rec["revision"] and rec["pending_reply"] is None
            and row["who"] == s["reviewer"] and op in row["reply"]):
        return False
    now = parse(cfg, row, rec["row"])  # the request as it reads now must be the one that was delivered
    if now["problems"] or now["kind"] != "playback" or now["source"] != rec["params"].get("source") \
            or now["interval"] != rec["params"].get("interval") or now["interval"] != (rec.get("pin") or {}).get("interval"):
        return False
    tail = row["reply"].split(op, 1)[1]
    return any(CONFIRMED.match(x) for x in tail.split("\n") if not x.lstrip().startswith(OURS))


def observe(cfg: dict, con: sqlite3.Connection, rec: dict, row: dict) -> None:
    """A row as it reads now. Changed content is a new revision: earlier history stays, unsent words are dropped."""
    rec["polled"] = stamp()
    pin_creative(cfg, rec, row)  # every path below saves the record
    pr = rec.get("pending_reply")
    if standing_rec(rec) and pr and pr.get("verify") and pr["op"] in row["reply"] and standing(cfg) is not None \
            and row["parent"] == channel(cfg) and row["who"] == standing(cfg)["reviewer"]:
        now = parse(cfg, row, rec["row"])  # a delivery link that did arrive (its read-back failed) is recorded first,
        if not now["problems"] and now["source"] == rec["params"].get("source") \
                and now["interval"] == rec["params"].get("interval") == pr["verify"].get("interval"):
            sent(cfg, rec)  # so a confirmation that follows it is read against it, once, before digest or Done logic
            save(con, rec, "replied", "the delivery link was found on the row")
    if (row["gone"] or row["status"] == "Done") and rec["state"] != "done":
        if rec["evidence"].get("delivery") and (confirmed_by_reviewer(cfg, rec, row) if standing_rec(rec)
                                                else parse(cfg, row, rec["row"])["confirm"]):
            rec["confirmed_at"] = stamp()
        rec["closed_by_hand"] = rec["state"] == "needs_ose"
        rec.update(state="done", owner="none", next_action="none", blocker=None, pending_reply=None,
                   done_at=stamp())
        save(con, rec, "closed in the log")
        return
    d = digest(row)
    if d == rec["digest"]:
        save(con, rec)
        return
    p = parse(cfg, row, rec["row"])
    old = rec["params"]
    same = all(p[k] is None or p[k] == old.get(k) for k in ("source", "candidate", "ref", "interval"))
    if standing_rec(rec) and rec["evidence"].get("delivery"):
        # nothing but the exact delivered request, confirmed after its marker, completes it; any other edit that leaves
        # the request as it was is only recorded, and a correction is a new revision
        same = not p["problems"] and p["source"] == old.get("source") and p["interval"] == old.get("interval")
        if same:
            rec["digest"] = d
            if confirmed_by_reviewer(cfg, rec, row):
                rec.update(state="confirming", owner="production", next_action="record the confirmed playback",
                           pending_reply=None, tries=0, next_try=None, blocker=None)
                rec.pop("unsent", None)
                save(con, rec, "confirmation read")
            else:
                save(con, rec, "edited; delivery unchanged")
            return
    rec.update(revision=rec["revision"] + 1, digest=d, pending_reply=None, tries=0, next_try=None,
               blocker=None)
    rec.pop("unsent", None)
    rec.pop("pin", None)  # a pin belongs to one revision; a changed row is pinned again before anything is made
    if p["confirm"] and same and rec["evidence"].get("delivery") and not standing_rec(rec):
        rec.update(state="confirming", owner="production", next_action="record the confirmed playback")
    else:
        rec.update(params=p, kind=p["kind"], state="queued", owner="production", next_action="answer on the next run",
                   evidence={}, result="", delivered_at=None, confirmed_at=None, done_at=None)
    save(con, rec, "revised")


def intake(cfg: dict, rows: list[dict]) -> list[dict]:
    """Record the requests among the inbox's rows; returns the rows every other step still handles. A request row or
    a tracked one is never passed on, whether or not it may be processed."""
    if not enabled(cfg):
        return rows
    known = request_rows(cfg)
    mine_, rest = [], []
    for r in rows:
        (mine_ if page_id(r.get("url")) in known or is_request(cfg, r) else rest).append(r)
    if not mine_ or not channel(cfg):
        return rest
    with lock(cfg) as mine:
        if not mine:
            return rest
        con = database(cfg)
        try:
            for r in mine_:
                pid = page_id(r.get("url"))
                if not pid:
                    continue
                try:
                    row = read_row(cfg, pid)
                except Exception:  # noqa: BLE001  (read again next sync)
                    continue
                rec = tracked(con, pid)
                if rec:
                    if row["parent"] == channel(cfg):  # recorded only; work() decides what may happen
                        observe(cfg, con, rec, row)
                elif refusal(cfg, {"row": pid}, row) is None:
                    save(con, new_record(cfg, pid, row), "received")
                    print("log: a request was recorded")
        finally:
            con.close()
    return rest


# ---------- recorded evidence ----------

def approved_source(cfg: dict, name: str | None) -> tuple[str, dict]:
    for sid, v in (settings(cfg).get("sources") or {}).items():
        v = v if isinstance(v, dict) else {}
        if name and name.lower() in {sid.lower(), *(str(a).lower() for a in v.get("aliases") or [])}:
            return sid, v
    raise Blocked("source-approval")


def _json(p: Path) -> dict:
    try:
        v = json.loads(p.read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        raise Blocked("error", retry=True) from None
    return v if isinstance(v, dict) else {}


def live_of(cfg: dict, sid: str) -> dict:
    return (_json(cfg["data"] / "live.json").get("lives") or {}).get(sid) or {}


def _rows_of(con: sqlite3.Connection, query: str, args: tuple) -> list:
    try:
        return con.execute(query, args).fetchall()
    except sqlite3.OperationalError:
        return []


def clock(t) -> str:
    try:
        t = float(t)
    except (TypeError, ValueError):
        return "?"
    if not math.isfinite(t):
        return "?"
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"


class Ask(Exception):
    """Something the reviewer has to say before this can be answered."""


def facts(cfg: dict, p: dict) -> str:
    ref = p["ref"]
    sid = approved_source(cfg, p["source"])[0] if p["source"] else None
    if not ref and not sid:
        raise Ask("Which recording, post or take? Add a line \"Source: <ID>\" or \"Ref: <ID>\".")
    key = ref or sid
    out = []
    db = cfg["data"] / "studio.db"
    if db.exists():
        con = sqlite3.connect(db)
        try:
            for r, v, st in _rows_of(con, "select source_id, version, status from scripts where source_id = ? or "
                                          "source_id like ?", (key, key + "#%")):
                out.append(f"script {r} v{v}: {st}")
            for r, st in _rows_of(con, "select source_id, status from publish where source_id = ? or source_id like ?",
                                  (key, key + "#%")):
                out.append(f"publish record {r}: {st}")
        finally:
            con.close()
    take = (_json(cfg["data"] / "voiceover.json").get("takes") or {}).get(key)
    if take:
        out.append(f"voiceover take {key}: {take.get('status')} v{take.get('version') or '-'}")
    lv = live_of(cfg, key)
    if lv:
        closed = sum(disposition(c, b).startswith("banked") for c, b in _candidates(lv))
        out.append(f"recording {key}: {lv.get('status')}, {len(lv.get('candidates') or [])} proposed, "
                   f"{len(lv.get('banked') or [])} not proposed, {closed} banked in the latest decisions")
    if not out:
        return f"Recorded facts for {key}: none on this Mac."
    return "Recorded facts: " + "; ".join(out[:20]) + "."


def _candidates(lv: dict) -> list[tuple[dict, bool]]:
    return [(c, False) for c in lv.get("candidates") or []] + [(c, True) for c in lv.get("banked") or []]


def _row_link(lv: dict, cid: str) -> str:
    r = (lv.get("rows") or {}).get(cid)
    return "https://app.notion.com/p/" + page_id(r) if page_id(r) else ""


def _cards(c: dict) -> list[str]:
    found = [h.get("card") for h in (c.get("handled") or {}).values()] + [(c.get("acted") or {}).get("card")]
    return list(dict.fromkeys(x.split("?")[0] for x in found if isinstance(x, str) and x.startswith("https://")))


def disposition(c: dict, listed: bool) -> str:
    """The final decision recorded for a candidate: "banked" (by the reviewer), "banked by production", "card" or
    "undecided". The latest handled decision wins; a rework reopens it. listed: production didn't propose it."""
    handled = [h for h in (c.get("handled") or {}).values() if isinstance(h, dict)]
    if handled:
        result = sorted(handled, key=lambda h: str(h.get("at") or ""))[-1].get("result")
        return result if result in ("banked", "banked by production", "card") else "undecided"
    act = (c.get("acted") or {}).get("result")
    if act in ("banked", "card"):
        return act
    return "banked by production" if listed or c.get("reason") else "undecided"


def references(cfg: dict, p: dict) -> str:
    if not p["source"]:
        raise Ask("Which recording? Add a line \"Source: <ID>\".")
    sid = approved_source(cfg, p["source"])[0]
    lv = live_of(cfg, sid)
    if not lv:
        raise Blocked("input-missing")
    lines = []
    for c, banked in _candidates(lv):
        if p["candidate"] and c.get("id") != p["candidate"]:
            continue
        said = {"banked": "banked", "banked by production": "not proposed", "card": "has a card",
                "undecided": "proposed"}[disposition(c, banked)]
        bits = [f"{c.get('id')} {clock(c.get('start'))}-{clock(c.get('end'))}", said]
        bits += [x for x in [_row_link(lv, c.get("id")), *_cards(c)] if x]
        lines.append(" · ".join(bits))
    if not lines:
        raise Ask(f"No candidate {p['candidate']} is recorded for {sid}. Which candidate ID?" if p["candidate"]
                  else f"No candidates are recorded for {sid} yet.")
    more = f"\n(+{len(lines) - 12} more; ask with \"Candidate: <ID>\")" if len(lines) > 12 else ""
    return f"References for recording {sid}:\n" + "\n".join(lines[:12]) + more


def reconsider(cfg: dict, p: dict) -> str:
    """The recorded reason and history of one candidate. Nothing is changed or revived."""
    if not p["source"] or not p["candidate"]:
        raise Ask("Which recording and candidate? Add \"Source: <ID>\" and \"Candidate: <ID>\".")
    sid = approved_source(cfg, p["source"])[0]
    lv = live_of(cfg, sid)
    if not lv:
        raise Blocked("input-missing")
    found = [(c, b) for c, b in _candidates(lv) if c.get("id") == p["candidate"]]
    if len(found) != 1:
        raise Ask(f"Candidate {p['candidate']} isn't recorded exactly once for {sid}. Which candidate ID?")
    c, banked = found[0]
    reason = str(c.get("reason") or "").strip()[:300]
    final = disposition(c, banked)
    if final == "banked":
        status = "explicitly banked by the reviewer"
    elif final == "banked by production":
        status = "banked by production after a Keep" if c.get("handled") else "not proposed by production"
    else:
        status = "already has a card" if final == "card" else "proposed, awaiting a decision"
    over = []
    for o, _ in _candidates(lv):
        try:
            if o is not c and max(c["start"], o["start"]) < min(c["end"], o["end"]):
                over.append(f"{o.get('id')} ({clock(o['start'])}-{clock(o['end'])})")
        except (KeyError, TypeError):
            continue
    gaps = evidence_gaps(cfg, sid, lv, p["candidate"])
    cards = _cards(c)
    lines = [f"Candidate {p['candidate']} of recording {sid} ({clock(c.get('start'))}-{clock(c.get('end'))}): {status}.",
             f"Original reason: {reason or 'none recorded'}",
             f"Overlaps: {', '.join(over[:8]) or 'none recorded'}",
             f"Prior use: {', '.join(cards) if cards else 'no card recorded; publication history is not known here'}",
             f"Evidence gaps: {', '.join(gaps[:6]) or 'none recorded'}"]
    row = _row_link(lv, p["candidate"])
    if final == "banked":
        lines.append("An explicit Bank closed this row; it isn't reopened from here.")
    elif row and lv.get("status") == "batched" and not cards and final != "card":
        lines.append(f"To have it looked at again, set Keep or Rework with a Why on {row}. Nothing is revived from here.")
    else:
        lines.append("This row can't reopen it" + (": it already has a card." if cards else
                                                   ": it has no eligible Live candidates row."))
    return "\n".join(lines)


def evidence_gaps(cfg: dict, sid: str, lv: dict, cid: str) -> list[str]:
    import moment_index
    man = _json(cfg["data"] / "sources" / sid / "manifest.json")
    if not man:
        return ["no recording manifest"]
    sha = str((settings(cfg).get("sources") or {}).get(sid, {}).get("sha256") or "")
    try:
        rows = moment_index.build(dict(lv, sid=sid, duration_s=lv.get("duration_s") or man.get("duration_s")),
                                  man, [], sha)
    except Exception:  # noqa: BLE001  (records too incomplete to index)
        return ["the recording's records can't be indexed"]
    return next((list(dict.fromkeys(str(i)[:120] for i in r["issues"])) for r in rows if r["id"] == cid), [])


def baseline(cfg: dict) -> dict:
    """The historical rows by their final decision, with duplicate banked ranges apart, and newer discoveries counted
    separately from undecided proposals. Historical: posted before "baseline_before" (default "since"). New: not yet
    posted, without a row, or posted after it. Read-only; nothing is acted on."""
    s = settings(cfg)
    cutoff = seconds(s.get("baseline_before") or s.get("since"))
    n = dict.fromkeys(("rows", "banked", "banked_explicitly", "banked_by_production", "carded",
                       "undecided_proposals", "duplicate_ranges", "distinct_banked", "new_discoveries"), 0)
    for lv in (_json(cfg["data"] / "live.json").get("lives") or {}).values():
        made, posted, seen = seconds(lv.get("batched")), lv.get("rows") or {}, set()
        for c, listed in _candidates(lv):
            if lv.get("status") != "batched" or (posted and c.get("id") not in posted) \
                    or (cutoff is not None and made is not None and made >= cutoff):
                n["new_discoveries"] += 1
                continue
            n["rows"] += 1
            final = disposition(c, listed)
            if final == "card":
                n["carded"] += 1
            elif final == "undecided":
                n["undecided_proposals"] += 1
            else:
                n["banked"] += 1
                n["banked_explicitly" if final == "banked" else "banked_by_production"] += 1
                rng = (c.get("start"), c.get("end"))
                n["duplicate_ranges"] += rng in seen
                seen.add(rng)
    n["distinct_banked"] = n["banked"] - n["duplicate_ranges"]
    return n


# ---------- answering ----------

def outcome(rec: dict, state: str, owner: str, next_action: str) -> None:
    rec.update(state=state, owner=owner, next_action=next_action, next_try=None)


def reply(cfg: dict, rec: dict, text: str, to: str, status: str = "Open", verify: dict | None = None,
          limit: int = 1700) -> None:
    """Queue words for the request's own row (sent by send()). verify: a delivery to check again right before."""
    rec["replies"] += 1
    who = {"dot": common.reviewer(cfg), "ose": common.creator(cfg), "production": "Production"}[to]
    rec["pending_reply"] = {"op": f"[{rec['id']}.r{rec['revision']}.{rec['replies']}]", "text": text[:limit],
                            "for": who, "status": status, **({"verify": verify} if verify else {})}


def block(cfg: dict, rec: dict, category: str) -> None:
    """A specific next step, told once per category on the row."""
    who, why, step = BLOCKERS[category]
    state = "needs_ose" if who == "ose" else "trouble"
    fresh = (rec.get("blocker") or {}).get("category") != category
    rec.update(blocker={"category": category, "since": stamp() if fresh else rec["blocker"]["since"]}, state=state,
               owner="ose" if who == "ose" else "technical", next_action=step, result=why)
    if fresh:
        reply(cfg, rec, f"Blocked: {why}. Next step: {step}.", "ose" if who == "ose" else "production")


def answer(cfg: dict, rec: dict, con: sqlite3.Connection | None = None) -> None:
    """Work one request out, from records only. Sets its state and queues its reply."""
    p, kind = rec["params"], rec["kind"]
    if rec["state"] == "confirming":
        rec.update(confirmed_at=stamp(), done_at=stamp(), result="Playback confirmed")
        outcome(rec, "done", "none", "none")
        reply(cfg, rec, "Playback confirmed. Nothing else is needed.", "dot", "Done")
        return
    if kind in OUTSIDE:
        block(cfg, rec, "outside")
        return
    known = (*OPERATIONS, *creative(cfg))
    if kind not in known or p["problems"]:
        wrong = "; ".join(p["problems"]) or (f"\"{common.reviewer(cfg)} request\" must be one of: "
                                           f"{', '.join(known)}")
        ask(cfg, rec, f"I need one detail: {wrong}.")
        return
    if kind not in (settings(cfg).get("operations") or []):
        block(cfg, rec, "outside")
        return
    if kind in creative(cfg):
        creative_answer(cfg, rec)
        return
    try:
        if kind == "playback":
            playback(cfg, rec, con)
            return
        text = {"facts": facts, "references": references, "reconsider": reconsider}[kind](cfg, p)
    except Ask as e:
        ask(cfg, rec, str(e))
        return
    rec.update(result=f"Answered: {kind}", done_at=stamp(), blocker=None)
    outcome(rec, "done", "none", "none")
    reply(cfg, rec, text, "dot", "Done")


def creative_answer(cfg: dict, rec: dict) -> None:
    """Read the private creative library, or add the reviewer's own version to it. Nothing else changes: no card, copy,
    edit, render, schedule or publication."""
    rec["creative"] = True
    got = rec["params"].get("creative") or {}

    def authorize():  # the profile and the row as they are at the moment of adding; the reply has its own check
        now = live(cfg)
        row = read_row(now, rec["row"])
        if refusal(now, rec, row) or digest(row) != rec["digest"]:
            raise Changed()

    try:
        if rec["kind"] == creative_library.READ:
            text, said = creative_library.read(cfg, got), f"Answered: {rec['kind']}"
        else:
            v, added = creative_library.record(cfg, got, rec["row"], f"{rec['id']}.r{rec['revision']}",
                                               common.reviewer(cfg), stamp(), authorize)
            said = f"Recorded {v['id']} version {v['version']}"
            refs = ", ".join(creative_library.cited(x) for x in v["evidence_refs"]) or "none"
            text = (f"{'Recorded' if added else 'Already recorded; nothing added:'} pattern {v['id']} version "
                    f"{v['version']} ({v['action']}) · status {v['status']} · confidence {v['confidence']}.\n"
                    f"Basis: {v['basis']}. Evidence: {refs}.\nNothing else was changed.")
    except creative_library.Refused as e:
        ask(cfg, rec, str(e))
        return
    except creative_library.Unreadable:
        raise Blocked("error") from None
    rec.update(result=said, done_at=stamp(), blocker=None)
    outcome(rec, "done", "none", "none")
    reply(cfg, rec, creative_library.bounded(text), "dot", "Done", limit=creative_library.REPLY_MAX)


def ask(cfg: dict, rec: dict, question: str) -> None:
    rec.update(result="Asked for a detail", blocker=None)
    outcome(rec, "waiting_dot", "dot", f"{common.reviewer(cfg)} answers on the same row")
    reply(cfg, rec, question, "dot")


def playback(cfg: dict, rec: dict, con: sqlite3.Connection | None = None) -> None:
    import dot_playback
    p = rec["params"]
    if standing_rec(rec):
        if standing(cfg) is None or fixed_row(cfg, rec["row"]) or not p.get("standing"):
            raise Blocked("route")  # never answered by the fixed path
        return standing_playback(cfg, rec, con)
    if not p["source"] or not p["interval"]:
        ask(cfg, rec, "Which recording and interval? Add \"Source: <ID>\" and \"Interval: HH:MM:SS-HH:MM:SS\".")
        return
    sid, source = approved_source(cfg, p["source"])

    def gate():  # right before anything is delivered
        row = read_row(cfg, rec["row"])
        if refusal(cfg, rec, row) or digest(row) != rec["digest"]:
            raise Changed()

    try:
        got = dot_playback.deliver(cfg, sid, source, *p["interval"], request=rec["id"], gate=gate, row=rec["row"])
    except dot_playback.OutOfBounds as e:
        ask(cfg, rec, str(e))
        return
    except dot_playback.Excluded:
        rec.update(result="Excluded by the locker-room rule", blocker=None)
        outcome(rec, "waiting_dot", "dot", f"{common.reviewer(cfg)} gives another interval")
        reply(cfg, rec, "This stretch can't be delivered: another person is visible in shirtless locker-room footage. "
                        "Give another interval.", "dot")
        return
    rec["evidence"]["delivery"] = got
    remote = got["adapter"] == "drive"
    rec.update(delivered_at=stamp(), result="Excerpt delivered, playback not yet confirmed")
    if not remote:  # a Drive blocker is cleared only once the verified reply is on the row, so it is told once
        rec["blocker"] = None
    outcome(rec, "delivered", "dot", f"{common.reviewer(cfg)} plays it and writes \"Playback confirmed\"")
    reply(cfg, rec, delivered_words(sid, p["interval"], got), "dot", verify=got if remote else None)


def standing_playback(cfg: dict, rec: dict, con: sqlite3.Connection | None) -> None:
    """OF-016: the source is found on demand among this pipeline's own recordings, and the exact file (full hash) and
    interval are pinned on the record, saved, before anything is made. A retry keeps that pin or is refused."""
    import dot_playback
    p = rec["params"]
    rec["standing"] = True
    try:
        pin = rec.get("pin")
        if pin:
            dot_playback.check_pin(cfg, pin, rec["row"], rec["revision"], p)
        else:
            pin = dot_playback.pin_standing(cfg, rec["row"], rec["revision"], p["source"], *p["interval"])
            rec["pin"] = pin
            if con is not None:
                save(con, rec, "pinned", f"{pin['source']} {pin['sha256'][:12]} {clock(pin['interval'][0])}-"
                                         f"{clock(pin['interval'][1])}")

        def gate():  # the profile and the row as they are at this moment
            now = live(cfg)
            row = read_row(now, rec["row"])
            if refusal(now, rec, row) or digest(row) != rec["digest"]:
                raise Changed()
            dot_playback.check_pin(now, pin, rec["row"], rec["revision"], p)

        got = dot_playback.deliver(cfg, pin["source"], {"path": pin["path"], "sha256": pin["sha256"]}, *pin["interval"],
                                   request=rec["id"], gate=gate, row=rec["row"], standing=pin)
    except dot_playback.OutOfBounds as e:
        ask(cfg, rec, str(e))
        return
    except dot_playback.Excluded:
        rec.update(result="Excluded by the locker-room rule", blocker=None)
        outcome(rec, "waiting_dot", "dot", f"{common.reviewer(cfg)} gives another interval")
        reply(cfg, rec, "This stretch can't be delivered: another person is visible in shirtless locker-room footage. "
                        "Give another interval.", "dot")
        return
    rec["evidence"]["delivery"] = got
    rec.update(delivered_at=stamp(), result="Excerpt delivered, playback not yet confirmed")
    outcome(rec, "delivered", "dot", f"{common.reviewer(cfg)} plays it and writes \"Playback confirmed\"")
    reply(cfg, rec, delivered_words(pin["source"], pin["interval"], got), "dot", verify=got)


def delivered_words(sid: str, span: list[float], got: dict) -> str:
    where = (f"verified owner-only in Drive: {got['link']}" if got["adapter"] == "drive"
             else f"{got['file']} in the approved private destination")
    return (f"Private excerpt of {sid} {clock(span[0])}-{clock(span[1])} ({got['seconds']:g} s, original audio, "
            f"{got['checks']['sync']} sync): {where}. Play it, then write \"Playback confirmed\" in Reply.")


# ---------- sending, retrying, the run ----------

def sent(cfg: dict, rec: dict) -> None:
    """The queued words are on the row."""
    rec["for_set"] = rec["pending_reply"]["for"]
    if rec["pending_reply"].get("verify"):
        rec["blocker"] = None
    if rec["pending_reply"].get("verify"):
        rec["delivery_op"], rec["delivered_revision"] = rec["pending_reply"]["op"], rec["revision"]
    rec["pending_reply"], rec["tries"] = None, 0
    rec.pop("unsent", None)
    rec["ack_at"] = rec["ack_at"] or stamp()
    logbook.beat(cfg, "reply-write")


def send(cfg: dict, rec: dict) -> bool:
    """The queued reply onto the request's row. The row is read first and read back after: words already there are
    never written twice, and nothing is written over a row that changed or is no longer authorized."""
    import notion_api
    pr = rec["pending_reply"]
    cfg = live(cfg)  # what was sent is judged on the profile as it is now
    row = read_row(cfg, rec["row"])
    if pr["op"] not in row["reply"]:
        if refusal(cfg, rec, row) or digest(row) != rec["digest"]:
            return False
        if pr.get("verify"):
            import dot_playback
            try:
                dot_playback.confirm(cfg, pr["verify"], rec["row"])
                cfg = live(cfg)  # the Drive checks are slow: the profile and the row are read again, now
                row = read_row(cfg, rec["row"])
                if pr["op"] in row["reply"]:
                    sent(cfg, rec)
                    return True
                if refusal(cfg, rec, row) or digest(row) != rec["digest"]:
                    return False
                dot_playback.authorized(cfg, pr["verify"], rec["row"])  # that read took time too
            except Blocked:  # the link is not sent; the delivery is checked again from the start
                rec["pending_reply"] = None
                rec["evidence"].pop("delivery", None)
                rec["delivered_at"] = None
                rec.update(state="retry", owner="production", next_action="check the delivery again")
                raise
        lines = [f"{OURS}: {x}" for x in pr["text"].splitlines() if x.strip()]
        lines[-1] += f" {pr['op']}"
        whole = "\n".join(x for x in [row["reply"].rstrip(), *lines] if x)
        props = {"Reply": {"rich_text": notion_api.rt(whole)}, "For": {"select": {"name": pr["for"]}},
                 "Status": {"select": {"name": pr["status"]}}}
        try:
            notion_api.write(cfg, f"pages/{rec['row']}", {"properties": props})
        except notion_api.NotionError:
            pass  # it may have arrived: the read below decides
        if pr["op"] not in read_row(cfg, rec["row"])["reply"]:
            raise Blocked("delivery-unconfirmed", retry=True)
    sent(cfg, rec)
    return True


def failed(cfg: dict, rec: dict, e: BaseException, now: float) -> str:
    """Capped backoff. Returns the category."""
    r = {**RETRY, **(settings(cfg).get("retry") or {})}
    category = classify(e)
    rec["tries"] += 1
    waits = r["backoff_min"] or [60]
    rec["next_try"] = stamp(now + 60 * waits[min(rec["tries"], len(waits)) - 1])
    rec["max_tries"] = r["tries"]
    return category


ANSWERABLE = ("queued", "retry", "confirming", "needs_ose", "trouble")


def admit(cfg: dict, con: sqlite3.Connection, rec: dict, row: dict, now: float) -> bool:
    """Apply refusal() to the record: close it, hold it, or let the work go on."""
    if rec["pending_reply"] and rec["pending_reply"]["op"] in row["reply"]:  # it arrived; only the answer was lost
        sent(cfg, rec)
        save(con, rec, "replied")
    no = refusal(cfg, rec, row)
    if no is None:
        if rec["state"] == "held":
            rec.update(rec.pop("held_from"))
        return True
    kind, words = no
    if kind == "closed":
        if rec["state"] != "done" or rec["pending_reply"]:
            rec.update(state="done", owner="none", next_action="none", pending_reply=None, blocker=None,
                       done_at=rec["done_at"] or stamp(), result=words, digest=digest(row))
            save(con, rec, "closed", words)
    elif rec["state"] != "done" or rec["pending_reply"]:
        rec["next_try"] = stamp(now + 60 * POLL_MIN)
        fresh = rec["state"] != "held"
        if fresh:
            rec["held_from"] = {k: rec[k] for k in ("state", "owner", "next_action", "result")}
            rec.update(state="held", owner="technical", next_action="restore the row or the profile's authorization",
                       result=words)
        save(con, rec, "held" if fresh else None, words)
    return False


def work(cfg: dict, con: sqlite3.Connection, rec: dict, now: float) -> None:
    due = seconds(rec.get("next_try"))
    if due is not None and now < due:
        return
    try:
        cfg = live(cfg)
    except Exception as e:  # noqa: BLE001
        category = failed(cfg, rec, e, now)
        save(con, rec, "profile not read", BLOCKERS[category][1])
        return
    if rec["state"] not in (*ANSWERABLE, "held") and not rec["pending_reply"]:
        polled = seconds(rec.get("polled"))
        if rec["state"] == "done" or (polled is not None and now - polled < POLL_MIN * 60):
            return
    try:  # the row as it is now: what is answered is its current revision
        row = read_row(cfg, rec["row"])
    except Exception as e:  # noqa: BLE001  (the request's state stands: a failed read never redoes finished work)
        category = failed(cfg, rec, e, now)
        rec["unread"] = True
        save(con, rec, "row not read", BLOCKERS[category][1])
        return
    if rec.pop("unread", None):
        rec["tries"] = 0
    try:
        observe(cfg, con, rec, row)
        if not admit(cfg, con, rec, row, now):
            return
        if rec["pending_reply"] is None and rec["state"] in ANSWERABLE:  # an unsent answer is sent, never redone
            before = (rec["state"], rec["result"])
            answer(cfg, rec, con)
            rec["tries"], rec["next_try"] = 0, None
            if rec["state"] in ("needs_ose", "trouble"):
                rec["next_try"] = stamp(now + 60 * POLL_MIN)
            changed = before != (rec["state"], rec["result"])
            save(con, rec, rec["state"] if changed else None, rec["result"])
        if rec["pending_reply"]:  # saved either way: a refused send may have pinned the row
            save(con, rec, "replied" if send(cfg, rec) else None)
    except Changed:
        save(con, rec, "changed before delivery")
    except Busy:
        rec.update(state="retry", owner="production", next_action="waits for the render in progress",
                   next_try=stamp(now + 60))
        save(con, rec, "waiting for the render lock")
    except Exception as e:  # noqa: BLE001
        category = failed(cfg, rec, e, now)
        retry = getattr(e, "retry", category in ("error", "quota"))
        if rec["pending_reply"]:  # the answer stands; only its sending is tried again
            rec["unsent"] = category
            save(con, rec, "reply not sent", BLOCKERS[category][1])
        elif retry and rec["tries"] < rec["max_tries"]:
            rec.update(state="retry", owner="production", next_action="try again", result=BLOCKERS[category][1])
            save(con, rec, "will retry", BLOCKERS[category][1])
        else:
            fresh = (rec.get("blocker") or {}).get("category") != category
            block(cfg, rec, category)
            save(con, rec, "blocked" if fresh else None, BLOCKERS[category][1])
            if rec["pending_reply"]:
                try:
                    if send(cfg, rec):
                        save(con, rec, "replied")
                except Exception:  # noqa: BLE001  (sent on a later run)
                    save(con, rec, "reply not sent")


def run(cfg: dict, now: float | None = None) -> int:
    """Work every request that is due. Returns how many records there are (0 when off or another run has them)."""
    if not enabled(cfg) or not channel(cfg):
        return 0
    with lock(cfg) as mine:
        if not mine:
            return 0
        con = database(cfg)
        try:
            recs = [json.loads(d) for (d,) in con.execute("select data from requests")]
            for rec in recs:
                work(cfg, con, rec, now if now is not None else now_s())
        finally:
            con.close()
    return len(recs)


def inventory(cfg: dict) -> dict:
    """The open rows that exist at rollout, listed locally and left alone."""
    import notion_api
    if not channel(cfg):
        sys.exit("dot_requests.channel.log_database must pin the Production log's database")
    out = []
    for p in notion_api.query(cfg, channel(cfg), {"filter": {"property": "Status", "select": {"equals": "Open"}}}):
        title = notion_api.prop(p, "Entry") or ""
        pid = page_id(p.get("id"))
        out.append({"row": pid, "request_marker": bool(marker(cfg).match(title)),
                    "processed": opted(cfg, pid, {"created": p.get("created_time")})})
    res = {"at": stamp(), "open": len(out), "rows": out}
    common.write_json(cfg["data"] / "dot-inventory.json", res)
    _private(cfg["data"] / "dot-inventory.json")
    return res


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[2] not in ("run", "inventory", "baseline"):
        sys.exit(__doc__)
    cfg = common.pipeline(sys.argv[1])
    if not enabled(cfg):
        return
    if sys.argv[2] == "run":
        run(cfg)
    elif sys.argv[2] == "inventory":
        res = inventory(cfg)
        print(f"{res['open']} open row(s) listed; none changed")
    else:
        print(json.dumps(baseline(cfg)))


if __name__ == "__main__":
    import dot_requests  # one copy of this module, so dot_playback's exceptions are the ones caught here
    dot_requests.main()
