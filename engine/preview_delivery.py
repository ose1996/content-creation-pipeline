"""Private preview delivery (docs/preview-delivery.md): every finished, QA-passed render becomes privately playable on
its card. Off unless pipeline.json "preview_delivery" says "enabled": true.

Fixed code only: no model call, no render, no QA run, no Metricool call. The one private copy goes to the pinned Ready
folder (dot_drive's transport and checks) under an ID saved before the upload; the card's preview properties are written
with the Notion API and read back. data/preview.db keeps what was verified, so a repeat pass writes and uploads nothing
and a failed step is the only one tried again. Nothing here changes sharing, moves, replaces or deletes a Drive file,
and nothing here approves or schedules a post. release_copy() is the separate shared copy a release may use, after
release_gate() passes.

Usage: engine/preview_delivery.py <pipeline> run|pending"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import common
import logbook
import notion_api
from dot_requests import Blocked, seconds

WHAT = "delivering the private preview"
BACKOFF_MIN = (1, 5, 15, 60)
RELEASED = ("scheduled", "published", "gone")
READY, FAILED, SUPERSEDED = "Ready for review", "Delivery failed", "Superseded"
STATUSES = ("Pending upload", READY, FAILED, SUPERSEDED)
LINK = "Footage or edit"
ADDED = {"Preview status": "select", "Render version": "number", "Drive file ID": "rich_text", "QA result": "rich_text",
         "Render completed at": "date", "Render completed UTC": "rich_text", "Render SHA-256": "rich_text",
         "Preview error": "rich_text"}
_SECRET = re.compile(r"(?i)(bearer\s+|ya29\.|secret_|ntn_)[A-Za-z0-9._~+/=-]+")


class Held(Exception):
    """The card's own state says no preview is written now. Nothing is changed."""


class Failed(Exception):
    """A step failed; its text is safe to show."""


def active(cfg: dict) -> bool:
    s = cfg.get("preview_delivery")
    return isinstance(s, dict) and s.get("enabled") is True


def uploads_itself(cfg: dict) -> bool:
    """True when delivery uploads the MP4 itself, so no second copy goes into the synced Ready folder."""
    return active(cfg) and bool((cfg.get("env") or {}).get("RCLONE_REMOTE"))


def _utc(iso: str | None) -> str:
    t = seconds(iso)
    if t is None:
        raise Failed("the render's completion time isn't recorded")
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def _db(cfg: dict) -> sqlite3.Connection:
    db = sqlite3.connect(cfg["data"] / "preview.db")
    db.row_factory = sqlite3.Row
    db.execute("create table if not exists receipts (ref text, version int, sha text, card text, output text, "
               "size int, mtime int, file_id text, name text, bytes int, md5 text, verified int default 0, "
               "ready int default 0, superseded int default 0, completed_at text, qa text, error text, "
               "tries int default 0, next_at real default 0, await_notion int default 0, authority text, "
               "primary key (ref, version, sha))")
    db.execute("create table if not exists release_copies (ref text, sha text, folder text, file_id text, "
               "linked int default 0, primary key (ref, sha))")
    return db


def _set(db: sqlite3.Connection, row, **kw) -> None:
    db.execute(f"update receipts set {', '.join(k + ' = ?' for k in kw)} where ref = ? and version = ? and sha = ?",
               (*kw.values(), row["ref"], row["version"], row["sha"]))
    db.commit()


def _row(db: sqlite3.Connection, ref: str, version: int, sha: str):
    return db.execute("select * from receipts where ref = ? and version = ? and sha = ?", (ref, version, sha)).fetchone()


class Waiting(Failed):
    """Delivery waits for something already queued for the card."""


UNSENT = {"decision_applied", "at", "awaiting_copy", "asked", "problems", "preview_hold", "metricool"}


def unsent_draft(status: str | None, meta) -> bool:
    """A "draft" record the earlier sync left on a post it never sent (a Hold on a waiting record): a decision was
    applied, there are no Metricool entries, and nothing says a send was tried."""
    return status == "draft" and isinstance(meta, dict) and "decision_applied" in meta and set(meta) <= UNSENT \
        and meta.get("metricool", {}) == {}


def _authority(rec: dict) -> str:
    return common.digest([rec["card"], rec.get("plan_hash"), (rec.get("plan") or {}).get("approval_code")])


# ---------- what is finished on this Mac ----------

def _base(ref: str) -> str:
    return ref.split("#")[0]


def records(cfg: dict, problems: list | None = None) -> list[dict]:
    """The current finished renders, from production's own ledgers: rendered scripts with their ready draft, and
    rendered voiceover takes (whether or not anything was queued for Metricool). A ledger or entry that can't be read
    is added to problems as (what, reason); without that list it raises."""
    out, released = [], set()

    def bad(what: str, e: BaseException) -> None:
        if problems is None:
            raise Failed(f"{what} can't be read ({type(e).__name__}: {e})") from e
        problems.append((what, f"{what} can't be read ({type(e).__name__}: {str(e)[:200]})"))

    def query(con, sql: str, args=()) -> list:
        try:
            return con.execute(sql, args).fetchall()
        except sqlite3.OperationalError as e:
            if not str(e).startswith("no such table"):  # a new pipeline has none yet; anything else is a fault
                raise
            return []
    db = cfg["data"] / "studio.db"
    if db.exists():
        con = sqlite3.connect(db)
        try:
            released = {r[0] for r in query(
                con, f"select source_id from publish where status in ({','.join('?' * len(RELEASED))})", RELEASED)}
            for ref, version, card, at, output, plan, md in query(
                    con, "select s.source_id, s.version, s.page_url, s.updated_at, d.output, s.plan, s.markdown "
                         "from scripts s join drafts d on d.source_id = s.source_id where s.status = 'rendered' and "
                         "d.status = 'ready' and d.output is not null and s.page_url is not null"):
                try:
                    out.append({"ref": ref, "version": version, "card": card.split("?")[0], "rendered_at": at,
                                "output": output, "plan": json.loads(plan or "{}"), "markdown": md})
                except (ValueError, AttributeError) as e:
                    bad(ref, e)
        except sqlite3.Error as e:
            bad("studio.db", e)
        finally:
            con.close()
    takes = {}
    try:
        takes = json.loads((cfg["data"] / "voiceover.json").read_text())["takes"]
        takes.items
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        takes = {}
        bad("voiceover.json", e)
    for tid, t in takes.items():
        try:
            if t.get("status") != "rendered":
                continue
            out.append({"ref": tid, "version": int(t["version"]), "card": t["plan"]["card"]["url"].split("?")[0],
                        "rendered_at": t.get("rendered"), "output": str(t["output"]), "plan_hash": t["plan"]["hash"]})
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            bad(tid, e)
    for r in out:
        r["released"] = r["ref"] in released
    return out


def _work(cfg: dict, db: sqlite3.Connection) -> tuple[list[dict], list, list]:
    """(renders to reconcile, delivered previews no longer current, what couldn't be read)."""
    problems: list = []
    every = records(cfg, problems)
    current = {(r["ref"], r["version"]) for r in every}
    stale = [] if problems else [  # an unreadable ledger never makes a preview look old
        x for x in db.execute("select * from receipts where ready = 1 and superseded = 0").fetchall()
        if (x["ref"], x["version"]) not in current]
    return [r for r in every if not r["released"]], stale, problems


def pending(cfg: dict) -> int:
    if not active(cfg):
        return 0
    db = _db(cfg)
    try:
        return sum(map(len, _work(cfg, db)))
    finally:
        db.close()


# ---------- the card ----------

def _version(page: dict) -> int | None:
    m = re.match(r"\s*v(\d+)\b", notion_api.prop(page, "Script version") or "")
    return int(m.group(1)) if m else None


def _calendar(cfg: dict) -> str:
    db = (cfg.get("notion") or {}).get("calendar_db")
    if not db:
        raise Failed("notion.calendar_db isn't set in the profile")
    return notion_api.page_id(db)


def _source(page: dict) -> str:
    m = re.fullmatch(r"\s*v\d+ · (\S+)\s*", notion_api.prop(page, "Script version") or "")
    return m.group(1) if m else ""


def _card(cfg: dict, rec: dict) -> dict:
    """The card as it is now, only when it names this source and version and still carries this render's approval: the
    reviewer's own approval line for a live highlight, else Approved (and, for a voiceover, the same plan)."""
    page = notion_api.get(cfg, f"pages/{notion_api.page_id(rec['card'])}")
    parent = (page.get("parent") or {}).get("database_id")
    if not parent or notion_api.page_id(parent) != _calendar(cfg):
        raise Held("the card isn't a page of the content calendar")
    if page.get("archived") or page.get("in_trash"):
        raise Held("the card is archived")
    if _version(page) != rec["version"] or _source(page) != _base(rec["ref"]):
        raise Held("the card is on another source or script version")
    if notion_api.prop(page, "Publish decision") == "Bank":
        raise Held("the post is banked")
    review = notion_api.prop(page, "Pre-edit review")
    if "plan_hash" not in rec and common.one_pass(cfg, rec.get("plan")):
        from script import approval_problem, plan_code
        code = plan_code(rec["ref"], rec["version"], rec["plan"], rec.get("markdown"))
        if review == "Changes requested" or approval_problem(cfg, rec["card"], rec["version"], code):
            raise Held("this version doesn't carry its exact approval")
    elif review != "Approved":
        raise Held("this version isn't Approved on the card")
    elif "plan_hash" in rec and not any(f"plan {rec['plan_hash']}" in x["heading"]
                                        for x in notion_api.sections(cfg, rec["card"])):
        raise Held("the card doesn't show the approved voiceover plan")
    return page


def _guard(cfg: dict, rec: dict, row) -> dict:
    """Right before anything is written outside this Mac: the same render is still current, its bytes are the ones that
    passed, and the card still authorizes it. Returns the card."""
    from autoedit import file_sha256
    problems: list = []
    every = records(cfg, problems)
    ledgers = ("studio.db", rec["ref"], *(["voiceover.json"] if "plan_hash" in rec else []))
    if unread := [why for what, why in problems if what in ledgers]:
        raise Failed("whether this render was released can't be told: " + "; ".join(unread))
    now_ = [r for r in every if r["ref"] == rec["ref"]]
    keys = ("version", "card", "output", "plan_hash", "plan")
    if len(now_) != 1 or now_[0]["released"] or any(now_[0].get(k) != rec.get(k) for k in keys):
        raise Held("production's record of this render changed")
    out = Path(rec["output"])
    if not out.is_file() or file_sha256(out) != row["sha"]:
        raise Failed("the finished file is missing or changed since its playback check")
    check = logbook.export_check(cfg, rec["ref"], rec["version"]) or {}
    if check.get("problems") != [] or check.get("sha256") != row["sha"]:
        raise Failed("the passed playback check for these bytes is gone")
    return _card(cfg, rec)


def _matches(page: dict, want: dict) -> bool:
    for name, value in want.items():
        got = notion_api.prop(page, name)
        if ADDED.get(name) == "date":  # Notion keeps minutes
            a, b = seconds((got or {}).get("start")), seconds(value)
            if a is None or b is None or int(a // 60) != int(b // 60):
                return False
        elif name == "Render version":
            if got != value:
                return False
        elif (got or "") != value:
            return False
    return True


def _want(row) -> dict:
    return {LINK: f"https://drive.google.com/file/d/{row['file_id']}/view", "Preview status": READY,
            "Render version": row["version"], "Drive file ID": row["file_id"], "QA result": row["qa"],
            "Render completed at": row["completed_at"], "Render completed UTC": row["completed_at"],
            "Render SHA-256": row["sha"], "Preview error": ""}


def _release_only(cfg: dict, rec: dict, page: dict) -> bool:
    """The card says Blocked only because a release package had no Publish time: production's own record of exactly
    that block, its reason still the card's, and no other block on the card."""
    b = logbook.blocking(cfg)
    if notion_api.prop(page, "Production status") != b["status"]:
        return False
    st = logbook._state(cfg, "blocked.json")
    mine = st.get(rec["ref"]) or {}
    key = hashlib.sha1(f"{rec['ref']}\npackage the card has no Publish time".encode()).hexdigest()[:10]
    card = notion_api.page_id(rec["card"])

    def here(x) -> bool:
        return bool(x.get("card")) and notion_api.page_id(x["card"]) == card
    if mine.get("key") != key or not here(mine) or any(k != rec["ref"] and here(x) for k, x in st.items()):
        return False
    if not b["reason_property"]:
        return True
    said = (f"{str(mine.get('entry') or '').rstrip('.')}. The render is finished. Before it can be signed off:\n- "
            "the card has no Publish time To unblock: put all of it on the card; production reads it again every "
            f"{common.release_rules(cfg)['copy_recheck_min']:g} minutes.")
    return (notion_api.prop(page, b["reason_property"]) or "") == said


def _schema(cfg: dict) -> dict:
    """{property: type} of the calendar, with the preview properties added when missing. A property of the same name
    but another type or options stops delivery: nothing existing is ever changed."""
    memo = cfg.setdefault("_memo", {})
    if "preview_schema" in memo:
        return memo["preview_schema"]
    path = f"databases/{_calendar(cfg)}"

    def missing(props: dict) -> dict:
        if (props.get(LINK) or {}).get("type") != "url":
            raise Failed(f"the calendar's \"{LINK}\" property isn't a URL")
        add = {}
        for name, kind in ADDED.items():
            have = props.get(name)
            if have is None:
                if any(k.casefold() == name.casefold() for k in props):
                    raise Failed(f"the calendar has a property spelled differently from \"{name}\"")
                add[name] = {kind: {"options": [{"name": x} for x in STATUSES]} if kind == "select" else {}}
            elif have.get("type") != kind or (kind == "select" and not set(STATUSES) <= {
                    o.get("name") for o in (have.get("select") or {}).get("options") or []}):
                raise Failed(f"the calendar's \"{name}\" property has another type or options")
        return add
    props = notion_api.get(cfg, path).get("properties") or {}
    add = missing(props)
    if add:
        notion_api.write(cfg, path, {"properties": add})
        props = notion_api.get(cfg, path).get("properties") or {}
        if missing(props):
            raise Failed("the preview properties couldn't be added to the calendar")
    memo["preview_schema"] = {k: v.get("type") for k, v in props.items()}
    return memo["preview_schema"]


def _queued(cfg: dict, card: str) -> list[str]:
    """What is queued and unsent that would change the same card properties: log rows and card updates, as written."""
    try:
        lines = (cfg["data"] / "outbox.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return []
    page = notion_api.page_id(card)
    mine = {LINK, "Production status", *ADDED, logbook.blocking(cfg)["reason_property"]}

    def same(url) -> bool:
        try:
            return notion_api.page_id(url) == page
        except notion_api.NotionError:
            return False
    found = []
    for line in filter(str.strip, lines):
        item = json.loads(line)
        if "update" in item:
            props = item.get("props") or {}
            if same(item["update"]) and set(props) & mine:
                said = json.dumps({k: props[k] for k in sorted(set(props) & mine)}, ensure_ascii=False)
                found.append(f"card update {said[:200]}")
        elif item.get("prod_status") and same(item.get("card")):
            found.append(f"log row with Production status {item['prod_status']}")
    return found


def _flush(cfg: dict, card: str) -> bool:
    """Send what is queued first (the log's own API flush, no model). False while something for this card waits."""
    if not _queued(cfg, card):
        return True
    if (cfg.get("notion") or {}).get("log"):
        from sync import flush_by_api
        flush_by_api(cfg, cfg["data"] / "outbox.jsonl")
    return not _queued(cfg, card)


def _publish(cfg: dict, rec: dict, row) -> str:
    if not _flush(cfg, rec["card"]):  # the queue is left as it is
        raise Waiting("waiting: unsent queued updates for this card would overwrite the preview: "
                      + "; ".join(_queued(cfg, rec["card"])))
    types = _schema(cfg)
    page = _guard(cfg, rec, row)  # again, right before the write: a newer decision wins
    want = _want(row)
    if _release_only(cfg, rec, page):
        want["Production status"] = "Rendered"
        reason = logbook.blocking(cfg)["reason_property"]
        if reason:
            want[reason] = ""
    path = f"pages/{notion_api.page_id(rec['card'])}"
    error = None
    if not _matches(page, want):
        try:
            notion_api.write(cfg, path, {"properties": {k: notion_api.prop_value(types[k], v) for k, v in want.items()}})
        except notion_api.NotionError as e:  # it may have been applied: the readback decides
            error = e
    if not _matches(_card(cfg, rec), want):  # the readback: these values, on a card that still authorizes them
        raise error or Failed("the card doesn't read back with the preview properties")
    if "Production status" in want:
        logbook.unblocked(cfg, rec["ref"])
    return "ready"


# ---------- the private file ----------

def _route(cfg: dict):
    import dot_drive
    return dot_drive.Route(cfg, cfg.get("preview_delivery") or {}, standing=True)


def _file_record(row) -> dict:
    return {"file_id": row["file_id"], "name": row["name"], "sha256": row["sha"], "md5": row["md5"],
            "size": row["bytes"]}


def _verify(route, f: dict) -> None:
    route._verify(f)
    if (route.meta(f["file_id"]) or {}).get("mimeType") != "video/mp4":
        raise Blocked("remote-changed")


def _upload(cfg: dict, db: sqlite3.Connection, rec: dict, row):
    """The one private copy: an exact existing file of this name is used, else one is created under a saved ID."""
    import dot_drive
    route, out = _route(cfg), Path(rec["output"])
    _guard(cfg, rec, row)  # before an existing file is adopted or an ID reserved
    listed = route.preflight()
    size, md5 = dot_drive._digests(out)
    same = [x for x in listed if x["name"] == out.name]
    if len(same) > 1 or (row["file_id"] and any(x["id"] != row["file_id"] for x in same)):
        raise Blocked("collision")
    if not row["file_id"]:  # saved before anything is created
        _set(db, row, file_id=same[0]["id"] if same else route._new_id(), name=out.name, bytes=size, md5=md5)
        row = _row(db, row["ref"], row["version"], row["sha"])
    f = _file_record(row)
    if not same and route.meta(f["file_id"]) is None:
        try:
            route._create(out, f, lambda: _guard(cfg, rec, row))  # before the POST and before the PUT
        except Blocked:
            if route.meta(f["file_id"]) is None:  # it didn't arrive: the same ID is used next time
                raise
    _verify(route, f)
    _set(db, row, verified=1)
    return _row(db, row["ref"], row["version"], row["sha"])


# ---------- reconcile ----------

def _receipt(db: sqlite3.Connection, rec: dict):
    """This render's record. A repeat pass hashes only when the file's size or time changed; every write hashes again
    (_guard). Another card or plan for the same file is not delivered yet."""
    out = Path(rec["output"])
    st = out.stat() if out.is_file() else None
    row = db.execute("select * from receipts where ref = ? and version = ? and output = ? order by rowid desc",
                     (rec["ref"], rec["version"], str(out))).fetchone()
    if not row or (st and (row["size"], row["mtime"]) != (st.st_size, st.st_mtime_ns)):
        from autoedit import file_sha256
        sha = file_sha256(out) if st else ""
        db.execute("insert or ignore into receipts (ref, version, sha) values (?, ?, ?)",
                   (rec["ref"], rec["version"], sha))
        _set(db, {"ref": rec["ref"], "version": rec["version"], "sha": sha}, output=str(out),
             size=st.st_size if st else None, mtime=st.st_mtime_ns if st else None)
        row = _row(db, rec["ref"], rec["version"], sha)
    authority = _authority(rec)
    if (row["card"], row["authority"]) != (rec["card"], authority):
        _set(db, row, card=rec["card"], authority=authority, ready=0, superseded=0, await_notion=0)
        row = _row(db, row["ref"], row["version"], row["sha"])
    return row


def _evidence(cfg: dict, db: sqlite3.Connection, rec: dict, row):
    check = logbook.export_check(cfg, rec["ref"], rec["version"])
    if not Path(rec["output"]).is_file():
        raise Failed("the finished file isn't on this Mac")
    if not check or check.get("problems") != [] or check.get("sha256") != row["sha"]:
        raise Failed(f"there is no passed playback check bound to these exact bytes (render v{rec['version']})")
    _set(db, row, completed_at=_utc(check.get("qa_passed_at") or rec.get("rendered_at")), qa=logbook.playback(check, cfg))
    return _row(db, row["ref"], row["version"], row["sha"])


def _safe(e: BaseException) -> str:
    if isinstance(e, Blocked):
        text = e.category + (f" ({e.detail})" if getattr(e, "detail", None) else "")
    elif isinstance(e, (Failed, notion_api.NotionError)):
        text = str(e)
    else:
        text = f"{type(e).__name__}: {e}"
    return _SECRET.sub("[redacted]", text)[:500]


def _fail(cfg: dict, db: sqlite3.Connection, rec: dict, row, stage: str, e: BaseException) -> None:
    error = f"{stage}: {_safe(e)}"
    tries = row["tries"] + 1
    if error != row["error"]:
        print(f"{rec['ref']}: preview not delivered: {error}")
    _set(db, row, error=error, tries=tries, ready=0,
         next_at=time.time() + 60 * BACKOFF_MIN[min(tries, len(BACKOFF_MIN)) - 1])
    try:  # on the card when it can be written, and only for the version it is on
        page = _card(cfg, rec)
        want = {"Preview status": FAILED, "Preview error": error}
        if not _matches(page, want) and not _queued(cfg, rec["card"]):
            types = _schema(cfg)
            notion_api.write(cfg, f"pages/{notion_api.page_id(rec['card'])}",
                             {"properties": {k: notion_api.prop_value(types[k], v) for k, v in want.items()}})
    except Exception:  # noqa: BLE001  (kept here and in the trouble record)
        pass
    logbook.trouble(cfg, f"preview:{rec['ref']}", WHAT, error, contact_class="technical")


def _deliver(cfg: dict, db: sqlite3.Connection, rec: dict) -> str:
    row = _receipt(db, rec)
    if row["next_at"] > time.time():
        return "waiting"
    stage = "card"
    try:
        page = _card(cfg, rec)
        if not row["completed_at"] or not row["verified"]:
            stage = "qa"
            row = _evidence(cfg, db, rec, row)
        matches = row["verified"] and _matches(page, _want(row)) and not _release_only(cfg, rec, page)
        if not (matches and row["ready"]):
            stage = "drive"
            # after a verified file only the card's write is left: Drive isn't asked again. A delivered preview whose
            # card went stale is verified again first.
            if not row["verified"]:
                row = _upload(cfg, db, rec, row)
            elif not row["await_notion"]:
                _verify(_route(cfg), _file_record(row))
            _set(db, row, await_notion=1)
            stage = "notion"
            if _publish(cfg, rec, row) != "ready":
                return "waiting"
            _set(db, row, ready=1, superseded=0, error=None, tries=0, next_at=0, await_notion=0)
            print(f"{rec['ref']}: private preview v{rec['version']} is on its card")
    except Held:
        return "held"
    except Waiting as e:
        _fail(cfg, db, rec, _row(db, row["ref"], row["version"], row["sha"]), stage, e)
        return "waiting"
    except Exception as e:  # noqa: BLE001  (this post only; only the failed step is tried again)
        _fail(cfg, db, rec, _row(db, row["ref"], row["version"], row["sha"]), stage, e)
        return "failed"
    logbook.trouble_cleared(cfg, f"preview:{rec['ref']}", WHAT)
    return "ready"


def _supersede(cfg: dict, db: sqlite3.Connection, row) -> None:
    """The card moved to a later version of the same source while still showing this preview: it says so. Nothing else
    is touched."""
    path = f"pages/{notion_api.page_id(row['card'])}"
    old = {"Drive file ID": row["file_id"], "Render version": row["version"], "Preview status": READY}

    def later() -> dict | None:
        page = notion_api.get(cfg, path)
        parent = (page.get("parent") or {}).get("database_id")
        ok = parent and notion_api.page_id(parent) == _calendar(cfg) and not page.get("archived") \
            and _source(page) == _base(row["ref"]) and (_version(page) or 0) > row["version"]
        return page if ok else None
    page = later()
    if not page:
        return
    if _matches(page, old):
        if not _flush(cfg, row["card"]):
            return
        types = _schema(cfg)
        page = later()  # again, right before the write
        if not page or not _matches(page, old):
            return
        notion_api.write(cfg, path, {"properties": {
            "Preview status": notion_api.prop_value(types["Preview status"], SUPERSEDED)}})
        if not _matches(notion_api.get(cfg, path), {**old, "Preview status": SUPERSEDED}):
            raise Failed("the old preview's status doesn't read back")
    _set(db, row, superseded=1)


@contextlib.contextmanager
def _lock(cfg: dict):
    with open(cfg["data"] / ".preview.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _trouble(cfg: dict, key: str, error: str) -> None:
    print(f"{key}: preview not reconciled: {error}")
    logbook.trouble(cfg, f"preview:{key}", WHAT, error, contact_class="technical")


def reconcile(cfg: dict, only: str | None = None) -> None:
    """One pass over the finished renders (or one post, right after its render). Never raises into the caller."""
    if not active(cfg):
        return
    try:
        with _lock(cfg) as mine:
            if not mine:
                return
            db = _db(cfg)
            try:
                todo, stale, problems = _work(cfg, db)
                for what, error in problems:
                    _trouble(cfg, f"inventory:{what}", error)
                if not problems:
                    for key in list(logbook._state(cfg, "trouble.json")):
                        if key.startswith("preview:inventory:"):
                            logbook.trouble_cleared(cfg, key.split("|")[0], WHAT)
                for row in stale:
                    if only in (None, row["ref"]):
                        try:
                            _supersede(cfg, db, row)
                        except Exception as e:  # noqa: BLE001
                            _trouble(cfg, row["ref"], f"supersede: {_safe(e)}")
                for rec in todo:
                    if only in (None, rec["ref"]):
                        try:
                            _deliver(cfg, db, rec)
                        except Exception as e:  # noqa: BLE001
                            _trouble(cfg, rec["ref"], f"record: {_safe(e)}")
            finally:
                db.close()
    except Exception as e:  # noqa: BLE001
        _trouble(cfg, "inventory:pass", f"reconcile: {_safe(e)}")


# ---------- release: a separate copy, never the private original ----------

def release_gate(cfg: dict, ref: str, card: str | None, out: Path) -> tuple[str | None, bool, str | None]:
    """(why this render may not be shared for release, or None; whether the card says Schedule; the private link).
    Required before anything is shared or sent for a legacy talking head or voiceover: the legacy release's own
    conditions (engine/release.py), on the exact file that passed."""
    from autoedit import file_sha256
    from release import signoff_problem, size_problem, slot_problem, voiceover_draft, voiceover_problems
    if not card or not out.is_file():
        return "the post has no card or finished file", False, None
    c = notion_api.card(cfg, card)
    scheduled = c["decision"] == "Schedule"

    def no(why: str):
        return why, scheduled, None
    if c["archived"] or not scheduled:
        return no("the card is archived or its Publish decision isn't Schedule")
    if (cfg.get("approval") or {}).get("render_signoff") is not True:
        return no('release checks need "approval": {"render_signoff": true} in pipeline.json')
    if why := slot_problem(cfg, c["publish_time"]):
        return no(why)
    sha = file_sha256(out)
    problems: list = []
    found = [r for r in records(cfg, problems) if r["ref"] == ref]
    rec = found[0] if len(found) == 1 else None
    if rec is None or rec["released"] or rec["card"] != card.split("?")[0] or str(Path(rec["output"])) != str(out):
        return no("the render isn't production's current, unreleased record for this card and file"
                  + "".join(f"; {why}" for _, why in problems))
    db = _db(cfg)
    try:
        row = db.execute("select * from receipts where ref = ? and version = ? and sha = ? and card = ? and output = ? "
                         "and authority = ? and ready = 1 and superseded = 0",
                         (ref, rec["version"], sha, rec["card"], str(out), _authority(rec))).fetchone()
    finally:
        db.close()
    if not row:
        return no("there is no verified private preview of this exact file yet")

    def current() -> dict:  # the card as it is now, still showing exactly this preview
        page = _guard(cfg, rec, row)
        if not _matches(page, _want(row)):
            raise Held("the card doesn't show this exact private preview")
        return page
    render = {"version": row["version"], "file": out.name, "drive_id": row["file_id"], "sha256": sha}
    try:
        current()
        con = sqlite3.connect(cfg["data"] / "studio.db")
        try:
            vd = voiceover_draft(con, ref)
        finally:
            con.close()
        why = "; ".join(voiceover_problems(cfg, ref, render, vd)) if vd else None
        why = why or signoff_problem(cfg, card, render)
        c = notion_api.card_of(current())  # read last: the decision, time and size it gives are the ones acted on
    except (Held, Failed) as e:
        return no(str(e))
    scheduled = c["decision"] == "Schedule"
    if c["archived"] or not scheduled:
        return no("the card is archived or its Publish decision isn't Schedule")
    why = why or slot_problem(cfg, c["publish_time"]) or (None if vd else size_problem(rec.get("plan") or {}, c,
                                                                                       common.creator(cfg)))
    if why:
        return no(why)
    return None, True, _want(row)[LINK]


def release_copy(cfg: dict, ref: str, out: Path, private_link: str, gate=lambda: None) -> str:
    """The separate shared copy of a gated render, in a folder of its own that is saved before anything is made. One
    file of this name, these bytes and (once seen) this ID: an exact earlier copy is never copied again, and its ID is
    saved before it is shared. gate() is asked right before the copy and right before the share. Raises
    "release copy: ..."."""
    import metricool_auto as ma
    fp = logbook.fingerprint(out)
    remote, root = (cfg.get("env") or {}).get("RCLONE_REMOTE"), (cfg.get("env") or {}).get("DRIVE_ROOT")
    rdir = common.ready_dir(cfg)
    if not (remote and root and rdir):
        raise RuntimeError("release copy: RCLONE_REMOTE, DRIVE_ROOT or the ready folder isn't set")

    def ran(*args) -> str:
        r = ma.rclone(list(args))
        if r is None or r.returncode:
            raise RuntimeError(f"release copy: rclone {args[0]} failed")
        return r.stdout or ""
    with open(cfg["data"] / ".preview-release.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("release copy: another run is making one") from None
        db = _db(cfg)
        try:
            key = (ref, fp["sha256"])
            db.execute("insert or ignore into release_copies (ref, sha, folder) values (?, ?, ?)",
                       (*key, f"{ma.FOLDER}/preview-{uuid.uuid4().hex}"))
            db.commit()
            row = db.execute("select * from release_copies where ref = ? and sha = ?", key).fetchone()
            folder = f"{remote}:{row['folder']}"
            dst = f"{folder}/{out.name}"

            def there() -> list[dict]:
                r = ma.rclone(["lsjson", "--files-only", folder])
                if r is not None and (r.returncode in (3, 4) or (r.returncode and "not found" in (r.stderr or ""))):
                    return []
                if r is None or r.returncode:
                    raise RuntimeError("release copy: Drive couldn't be asked about an earlier copy")
                try:
                    return [x for x in json.loads(r.stdout or "[]") if x["Name"] == out.name]
                except (ValueError, KeyError, TypeError):
                    raise RuntimeError("release copy: the folder's listing can't be read") from None
            same = there()
            if not same:
                if row["file_id"]:
                    raise RuntimeError("release copy: the earlier copy is gone; a person decides")
                gate()
                r = ma.rclone(["copyto", f"{remote}:{(rdir / out.name).relative_to(root)}", dst])
                same = there()  # whatever the answer was, the folder says what arrived
                if not same:
                    raise RuntimeError("release copy: the copy couldn't be made")
            fid = same[0].get("ID") if len(same) == 1 else None
            if not fid or not ma.DRIVE_ID.fullmatch(fid) or fid == logbook.drive_id_of(private_link) \
                    or (row["file_id"] and fid != row["file_id"]):
                raise RuntimeError("release copy: not exactly one separate copy with the recorded ID")
            if (ran("md5sum", dst).split() or [""])[0] != fp["md5"]:
                raise RuntimeError("release copy: the copy isn't this exact file")
            db.execute("update release_copies set file_id = ? where ref = ? and sha = ?", (fid, *key))
            db.commit()
            if not row["linked"]:
                gate()
                said = ran("link", dst)
                if fid not in said or "drive.google.com" not in said:
                    raise RuntimeError("release copy: the public link couldn't be confirmed")
                db.execute("update release_copies set linked = 1 where ref = ? and sha = ?", key)
                db.commit()
            return f"https://drive.google.com/file/d/{fid}/view"
        finally:
            db.close()


class ReleaseHeld(RuntimeError):
    """A release condition no longer holds at the point of sharing or sending."""


def release_boundary(cfg: dict, ref: str, card: str | None, out: Path, private_link: str, same=lambda: True):
    """A gate() for the moments something is shared or sent: every release condition, asked again. same(): the copy
    being sent is still the approved one."""
    def gate() -> None:
        try:
            why, _, private = release_gate(cfg, ref, card, out)
            if not why and private != private_link:
                why = "the private preview changed"
            if not why and not same():
                why = "the approved post copy changed"
        except Exception as e:  # noqa: BLE001
            why = f"the release checks couldn't be read ({_safe(e)[:200]})"
        if why:
            raise ReleaseHeld(why)
    return gate


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["run", "pending"])
    a = ap.parse_args()
    cfg = common.pipeline(a.pipeline)
    if a.cmd == "pending":
        print(pending(cfg))
        return
    with common.single_writer(cfg) as mine:
        if mine:
            reconcile(cfg)


if __name__ == "__main__":
    sys.exit(main())
