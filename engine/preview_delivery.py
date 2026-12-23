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
               "tries int default 0, next_at real default 0, primary key (ref, version, sha))")
    db.execute("create table if not exists release_copies (ref text, sha text, folder text, file_id text, "
               "primary key (ref, sha))")
    return db


def _set(db: sqlite3.Connection, row, **kw) -> None:
    db.execute(f"update receipts set {', '.join(k + ' = ?' for k in kw)} where ref = ? and version = ? and sha = ?",
               (*kw.values(), row["ref"], row["version"], row["sha"]))
    db.commit()


def _row(db: sqlite3.Connection, ref: str, version: int, sha: str):
    return db.execute("select * from receipts where ref = ? and version = ? and sha = ?", (ref, version, sha)).fetchone()


# ---------- what is finished on this Mac ----------

def records(cfg: dict) -> list[dict]:
    """The current finished renders, from production's own ledgers: rendered scripts with their ready draft, and
    rendered voiceover takes (whether or not anything was queued for Metricool)."""
    out, released = [], set()
    db = cfg["data"] / "studio.db"
    if db.exists():
        con = sqlite3.connect(db)
        try:
            with contextlib.suppress(sqlite3.OperationalError):
                released = {r[0] for r in con.execute(
                    f"select source_id from publish where status in ({','.join('?' * len(RELEASED))})", RELEASED)}
            with contextlib.suppress(sqlite3.OperationalError):
                for ref, version, card, at, output in con.execute(
                        "select s.source_id, s.version, s.page_url, s.updated_at, d.output from scripts s join drafts d "
                        "on d.source_id = s.source_id where s.status = 'rendered' and d.status = 'ready' "
                        "and d.output is not null and s.page_url is not null"):
                    out.append({"ref": ref, "version": version, "card": card, "rendered_at": at, "output": output})
        finally:
            con.close()
    try:
        takes = json.loads((cfg["data"] / "voiceover.json").read_text()).get("takes") or {}
    except (OSError, ValueError):
        takes = {}
    for tid, t in takes.items():
        card = ((t.get("plan") or {}).get("card") or {}).get("url")
        if t.get("status") == "rendered" and t.get("output") and card and t.get("version"):
            out.append({"ref": tid, "version": t["version"], "card": card, "rendered_at": t.get("rendered"),
                        "output": t["output"], "plan_hash": t["plan"].get("hash")})
    for r in out:
        r["card"] = r["card"].split("?")[0]
        r["released"] = r["ref"] in released
    return out


def _work(cfg: dict, db: sqlite3.Connection) -> tuple[list[dict], list]:
    """(renders to reconcile, delivered previews whose render is no longer the current one)."""
    every = records(cfg)
    current = {(r["ref"], r["version"]) for r in every}
    stale = [x for x in db.execute("select * from receipts where ready = 1 and superseded = 0").fetchall()
             if (x["ref"], x["version"]) not in current]
    return [r for r in every if not r["released"]], stale


def pending(cfg: dict) -> int:
    if not active(cfg):
        return 0
    db = _db(cfg)
    try:
        todo, stale = _work(cfg, db)
        return len(todo) + len(stale)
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


def _card(cfg: dict, rec: dict) -> dict:
    """The card as it is now, only when this exact render may be shown on it."""
    page = notion_api.get(cfg, f"pages/{notion_api.page_id(rec['card'])}")
    parent = (page.get("parent") or {}).get("database_id")
    if not parent or notion_api.page_id(parent) != _calendar(cfg):
        raise Held("the card isn't a page of the content calendar")
    if page.get("archived") or page.get("in_trash"):
        raise Held("the card is archived")
    if _version(page) != rec["version"]:
        raise Held("the card is on another script version")
    if notion_api.prop(page, "Pre-edit review") != "Approved":
        raise Held("this version isn't Approved on the card")
    if notion_api.prop(page, "Publish decision") == "Bank":
        raise Held("the post is banked")
    return page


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


def _release_only(cfg: dict, ref: str, page: dict) -> bool:
    """The card says Blocked only because a release package had no Publish time: production's own record of exactly
    that block, and nothing else."""
    if notion_api.prop(page, "Production status") != logbook.blocking(cfg)["status"]:
        return False
    key = hashlib.sha1(f"{ref}\npackage the card has no Publish time".encode()).hexdigest()[:10]
    return (logbook._state(cfg, "blocked.json").get(ref) or {}).get("key") == key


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


def _queued(cfg: dict, card: str) -> bool:
    """A queued log row or card update that would change the same card properties is still unsent."""
    try:
        lines = (cfg["data"] / "outbox.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return False
    page = notion_api.page_id(card)

    def same(url) -> bool:
        try:
            return notion_api.page_id(url) == page
        except notion_api.NotionError:
            return False
    for line in filter(str.strip, lines):
        item = json.loads(line)
        if "update" in item:
            if same(item["update"]) and set(item.get("props") or {}) & {LINK, "Production status", *ADDED}:
                return True
        elif item.get("prod_status") and same(item.get("card")):
            return True
    return False


def _flush(cfg: dict, card: str) -> bool:
    """Send what is queued first (the log's own API flush, no model). False while something for this card waits."""
    if not _queued(cfg, card):
        return True
    if (cfg.get("notion") or {}).get("log"):
        from sync import flush_by_api
        flush_by_api(cfg, cfg["data"] / "outbox.jsonl")
    return not _queued(cfg, card)


def _publish(cfg: dict, rec: dict, row) -> str:
    if not _flush(cfg, rec["card"]):
        return "waiting"
    types = _schema(cfg)
    page = _card(cfg, rec)  # again, right before the write: a newer decision wins
    want = _want(row)
    if _release_only(cfg, rec["ref"], page):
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
    if not _matches(notion_api.get(cfg, path), want):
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


def _upload(cfg: dict, db: sqlite3.Connection, rec: dict, row):
    """The one private copy: an exact existing file of this name is used, else one is created under a saved ID."""
    import dot_drive
    if rec.get("plan_hash") and not any(f"plan {rec['plan_hash']}" in s["heading"]
                                        for s in notion_api.sections(cfg, rec["card"])):
        raise Failed("the card doesn't show the approved voiceover plan")
    route, out = _route(cfg), Path(rec["output"])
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
            route._create(out, f, lambda: None)
        except Blocked:
            if route.meta(f["file_id"]) is None:  # it didn't arrive: the same ID is used next time
                raise
    route._verify(f)
    _set(db, row, verified=1)
    return _row(db, row["ref"], row["version"], row["sha"])


# ---------- reconcile ----------

def _receipt(db: sqlite3.Connection, rec: dict):
    """This render's record. The file is hashed only when its size or time changed."""
    out = Path(rec["output"])
    st = out.stat() if out.is_file() else None
    known = db.execute("select * from receipts where ref = ? and version = ? and output = ? order by rowid desc",
                       (rec["ref"], rec["version"], str(out))).fetchone()
    if known and (not st or (known["size"], known["mtime"]) == (st.st_size, st.st_mtime_ns)):
        return known
    from autoedit import file_sha256
    sha = file_sha256(out) if st else ""
    db.execute("insert or ignore into receipts (ref, version, sha) values (?, ?, ?)", (rec["ref"], rec["version"], sha))
    _set(db, {"ref": rec["ref"], "version": rec["version"], "sha": sha}, card=rec["card"], output=str(out),
         size=st.st_size if st else None, mtime=st.st_mtime_ns if st else None)
    return _row(db, rec["ref"], rec["version"], sha)


def _evidence(cfg: dict, db: sqlite3.Connection, rec: dict, row):
    check = logbook.export_check(cfg, rec["ref"], rec["version"])
    if not Path(rec["output"]).is_file():
        raise Failed("the finished file isn't on this Mac")
    if not check or check.get("problems") != [] or check.get("sha256") != row["sha"]:
        raise Failed(f"there is no passed playback check bound to these exact bytes (render v{rec['version']})")
    _set(db, row, completed_at=_utc(check.get("qa_passed_at") or rec.get("rendered_at")), qa=logbook.playback(check))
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
        if row["ready"] and _matches(page, _want(row)) and not _release_only(cfg, rec["ref"], page):
            return "ready"
        stage = "drive"
        if row["verified"]:
            route = _route(cfg)
            route._verify(_file_record(row))
        else:
            row = _upload(cfg, db, rec, row)
        stage = "notion"
        got = _publish(cfg, rec, row)
    except Held:
        return "held"
    except Exception as e:  # noqa: BLE001  (this post only; only the failed step is tried again)
        _fail(cfg, db, rec, _row(db, row["ref"], row["version"], row["sha"]), stage, e)
        return "failed"
    if got == "ready":
        if row["error"]:
            logbook.trouble_cleared(cfg, f"preview:{rec['ref']}", WHAT)
        _set(db, row, ready=1, superseded=0, error=None, tries=0, next_at=0)
        print(f"{rec['ref']}: private preview v{rec['version']} is on its card")
    return got


def _supersede(cfg: dict, db: sqlite3.Connection, row) -> None:
    """The card moved to a later version while still showing this preview: it says so. Nothing else is touched."""
    try:
        path = f"pages/{notion_api.page_id(row['card'])}"
        page = notion_api.get(cfg, path)
        if (_version(page) or 0) <= row["version"] or page.get("archived"):
            return
        if _matches(page, {"Drive file ID": row["file_id"], "Render version": row["version"], "Preview status": READY}):
            types = _schema(cfg)
            notion_api.write(cfg, path, {"properties": {
                "Preview status": notion_api.prop_value(types["Preview status"], SUPERSEDED)}})
        _set(db, row, superseded=1)
    except Exception as e:  # noqa: BLE001
        print(f"{row['ref']}: the old preview couldn't be marked superseded yet ({_safe(e)[:200]})")


@contextlib.contextmanager
def _lock(cfg: dict):
    with open(cfg["data"] / ".preview.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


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
                todo, stale = _work(cfg, db)
                for row in stale:
                    if only in (None, row["ref"]):
                        _supersede(cfg, db, row)
                for rec in todo:
                    if only in (None, rec["ref"]):
                        try:
                            _deliver(cfg, db, rec)
                        except Exception as e:  # noqa: BLE001
                            print(f"{rec['ref']}: preview not reconciled ({_safe(e)[:200]})")
            finally:
                db.close()
    except Exception as e:  # noqa: BLE001
        print(f"preview reconcile failed ({_safe(e)[:200]})")


# ---------- release: a separate copy, never the private original ----------

def release_gate(cfg: dict, ref: str, card: str | None, out: Path) -> tuple[str | None, bool, str | None]:
    """(why this render may not be shared for release, or None; whether the card says Schedule; the private link).
    Required before anything is shared or sent for a legacy talking head or voiceover."""
    from autoedit import file_sha256
    from release import signoff_problem, slot_problem
    if not card or not out.is_file():
        return "the post has no card or finished file", False, None
    c = notion_api.card(cfg, card)
    scheduled = c["decision"] == "Schedule"

    def no(why: str):
        return why, scheduled, None
    if c["archived"] or not scheduled:
        return no("the card is archived or its Publish decision isn't Schedule")
    if why := slot_problem(cfg, c["publish_time"]):
        return no(why)
    sha = file_sha256(out)
    db = _db(cfg)
    try:
        row = db.execute("select * from receipts where ref = ? and sha = ? and ready = 1 and superseded = 0 "
                         "order by version desc", (ref, sha)).fetchone()
    finally:
        db.close()
    if not row:
        return no("there is no verified private preview of this exact file yet")
    if c["review"] != "Approved" or c["script_version"] != row["version"] \
            or not any(r["ref"] == ref and r["version"] == row["version"] for r in records(cfg)):
        return no("the render isn't the card's current approved version")
    check = logbook.export_check(cfg, ref, row["version"]) or {}
    if check.get("problems") != [] or check.get("sha256") != sha:
        return no("there is no passed playback check for these exact bytes")
    render = {"version": row["version"], "file": out.name, "drive_id": row["file_id"]}
    if why := signoff_problem(cfg, card, render):
        return no(why)
    return None, True, _want(row)[LINK]


def release_copy(cfg: dict, ref: str, out: Path, private_link: str) -> str:
    """The separate shared copy of a gated render (metricool_auto.drive_copy). Its folder is saved before any upload
    and its ID once seen, so a retry reuses the same file or stops. Raises "release copy: ..."."""
    import metricool_auto as ma
    fp = logbook.fingerprint(out)
    remote = (cfg.get("env") or {}).get("RCLONE_REMOTE")
    if not remote:
        raise RuntimeError("release copy: RCLONE_REMOTE isn't set, so no separate copy can be made")
    db = _db(cfg)
    try:
        key = (ref, fp["sha256"])
        db.execute("insert or ignore into release_copies values (?, ?, ?, null)",
                   (*key, f"{ma.FOLDER}/preview-{uuid.uuid4().hex}"))
        db.commit()
        folder, saved = db.execute("select folder, file_id from release_copies where ref = ? and sha = ?", key).fetchone()
        dst = f"{remote}:{folder}/{out.name}"

        def keep(fid: str) -> None:
            db.execute("update release_copies set file_id = ? where ref = ? and sha = ?", (fid, *key))
            db.commit()
        r = ma.rclone(["lsjson", "--stat", dst])
        if r is None or (r.returncode and r.returncode not in (3, 4) and "not found" not in (r.stderr or "")):
            raise RuntimeError("release copy: Drive couldn't be asked about an earlier copy")
        there = None
        if not r.returncode:
            with contextlib.suppress(ValueError):
                there = json.loads(r.stdout)
        if there:  # never written over: the same bytes under the same ID, or nothing
            m = ma.rclone(["md5sum", dst])
            if m is None or m.returncode or (m.stdout.split() or [""])[0] != fp["md5"] \
                    or (saved and there.get("ID") != saved):
                raise RuntimeError("release copy: the earlier copy isn't this exact file")
        elif saved:
            raise RuntimeError("release copy: the earlier copy is gone; a person decides")
        fid, why = ma.drive_copy(cfg, {"file": out.name, "md5": fp["md5"],
                                       "drive_id": logbook.drive_id_of(private_link)}, folder)
        if not fid:
            raise RuntimeError("release copy: " + why)
        if saved and fid != saved:
            raise RuntimeError("release copy: the copy's ID changed")
        keep(fid)
        return f"https://drive.google.com/file/d/{fid}/view"
    finally:
        db.close()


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
