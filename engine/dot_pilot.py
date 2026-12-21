#!/usr/bin/env python3
"""One private excerpt for one existing Production log row at one pinned revision, from an isolated temporary config.
No profile is read or changed and no queue of the watcher's is touched (docs/dot-pilot.md).

Usage: python3 -B engine/dot_pilot.py --config <file.json> readback|dry-run|run|confirm|dashboard|alert

readback   the row as it reads now and its revision (reads Notion only)
dry-run    every check for the delivery; nothing is encoded, uploaded or written to the row
run        deliver, then append one line to the row's Reply; nothing else on the row is changed
confirm    record the reviewer's "Playback confirmed" (reads Notion only)
dashboard  write status.html in the state folder from local records, with the cleanup dry run
alert      one test notification on this Mac, then any that are due
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import autoedit  # noqa: E402
import common  # noqa: E402
import dot_cleanup  # noqa: E402
import dot_drive  # noqa: E402
import dot_playback  # noqa: E402
import dot_requests as dr  # noqa: E402
import footage  # noqa: E402
import ingest  # noqa: E402
import notion_api  # noqa: E402
import status  # noqa: E402
import watcher_health  # noqa: E402

COMMANDS = ("readback", "dry-run", "run", "confirm", "dashboard", "alert")


def load(path: Path) -> dict:
    m = os.stat(path)
    if m.st_uid != os.getuid() or m.st_mode & 0o022:
        sys.exit("the config must be your own file that nobody else can write")
    s = json.loads(path.read_text())
    missing = [k for k in ("state", "workspace", "env_files", "people", "channel", "row") if not s.get(k)]
    if missing:
        sys.exit("the config is missing: " + ", ".join(missing))
    return s


def config(s: dict) -> dict:
    """A profile made only of what the file says, keeping its records in its own owner-only state folder."""
    state, workspace = Path(s["state"]), Path(s["workspace"])
    if not workspace.is_absolute() or workspace.name != "workspace" or not workspace.is_dir():
        sys.exit("workspace must be the live checkout's workspace folder: its render lock is the one taken")
    if not state.is_absolute() or os.path.realpath(state) != str(state) or state.is_relative_to(workspace):
        sys.exit("state must be an absolute folder with no links, outside the workspace")
    state.mkdir(mode=0o700, exist_ok=True)
    (state / "data").mkdir(mode=0o700, exist_ok=True)
    for p in (state, state / "data"):
        m = os.lstat(p)
        if not stat.S_ISDIR(m.st_mode) or m.st_uid != os.getuid() or m.st_mode & 0o077:
            sys.exit("state must be a folder only you can read (mode 0700)")
    env: dict = {}
    for f in s["env_files"]:
        env.update(common.load_env(Path(f)))
    db = dr.page_id(str((s.get("channel") or {}).get("log_database") or ""))
    row = dr.page_id(str(s["row"]))
    if not db or not row:
        sys.exit("channel.log_database and row must be Notion IDs")
    src = s.get("source") or {}
    sid = str(src.get("id") or "")
    grant = {"row": row, "source": sid, "sha256": src.get("sha256"), "interval": s.get("interval")}
    return {"name": "dot-pilot", "display_name": "Private delivery", "data": state / "data", "env": env,
            "people": s.get("people") or {}, "notion": {"log_open_view": f"https://www.notion.so/{db}?v=1"},
            "broll": {"locker_room_exclusion": True},  # always on for a one-shot delivery
            "dashboard": {"enabled": True}, "alerts": {**(s.get("alerts") or {}), "enabled": True},
            "dot_requests": {"enabled": True, "channel": {"log_database": db}, "operations": ["playback"],
                             "sources": {sid: {"sha256": src.get("sha256"), "path": src.get("path")}},
                             "playback": {"enabled": True, "max_bytes": s.get("max_bytes"),
                                          "destination": {**(s.get("destination") or {}), "grant": grant}}}}


@contextlib.contextmanager
def live_tools(s: dict):
    """The live checkout's render lock and FFmpeg ("ffmpeg" in the file overrides it), not this copy's."""
    live = Path(s["workspace"]).parent
    ffmpeg = Path(s.get("ffmpeg") or live / "tools/bin/ffmpeg")
    old = footage.ROOT, autoedit.FFMPEG, ingest.FFMPEG
    footage.ROOT, autoedit.FFMPEG, ingest.FFMPEG = live, ffmpeg, ffmpeg
    try:
        yield
    finally:
        footage.ROOT, autoedit.FFMPEG, ingest.FFMPEG = old


# ---------- the row ----------

def read(cfg: dict, rid: str) -> dict:
    p = notion_api.get(cfg, f"pages/{rid}")

    def text(k):
        v = notion_api.prop(p, k)
        return v if isinstance(v, str) else ""

    reply = text("Reply")
    return {"entry": text("Entry"), "details": text("Details"), "reply": reply, "ref": text("Ref"),
            "status": text("Status"), "for": text("For"), "who": text("Who"), "type": text("Type"),
            "reply_user": "\n".join(x for x in reply.splitlines() if not x.lstrip().startswith(dr.OURS)).strip(),
            "rich": ((p.get("properties") or {}).get("Reply") or {}).get("rich_text") or [],
            "created": p.get("created_time"), "parent": dr.page_id((p.get("parent") or {}).get("database_id")),
            "gone": bool(p.get("archived") or p.get("in_trash"))}


def revision(row: dict) -> str:
    """Everything the row says, links and formatting of the earlier reply included."""
    rich = [[t.get("type"), t.get("plain_text"), t.get("href"), t.get("annotations")] for t in row["rich"]]
    return hashlib.sha256(json.dumps([row[k] for k in ("entry", "details", "ref", "status", "for", "who", "type",
                                                       "created", "parent")] + [rich],
                                     sort_keys=True).encode()).hexdigest()


def marker(cfg: dict, s: dict) -> str:
    what = [dr.page_id(s["row"]), (s.get("source") or {}).get("sha256"), s.get("interval"),
            (s.get("destination") or {}).get("folder_id") or (s.get("destination") or {}).get("path")]
    return f"[dp-{hashlib.sha256(json.dumps(what).encode()).hexdigest()[:10]}]"


def eligible(cfg: dict, s: dict, row: dict) -> list[str]:
    """Why the pinned row may not be answered now; empty when it may."""
    checks = (
        (row["parent"] == dr.channel(cfg), "the row isn't in the authorized log"),
        (not row["gone"], "the row is archived"),
        (row["status"] == "Open", "the row isn't Open"),
        (row["for"] == common.reviewer(cfg), "the row isn't a question for the reviewer"),
        (not row["ref"].strip(), "the row's Ref isn't empty"),
        (bool(row["reply"].strip()), "the row has no earlier reply"),
        (revision(row) == s.get("revision"), "the row isn't at the pinned revision"),
    )
    return [why for ok, why in checks if not ok]


def writable(t: dict) -> dict:
    """An existing piece of the reply in the form Notion takes back, so it is kept as it was."""
    kind = t.get("type")
    if kind is None:
        return {"type": "text", "text": {"content": t.get("plain_text", ""),
                                         **({"link": {"url": t["href"]}} if t.get("href") else {})}}
    if kind not in ("text", "mention", "equation") or kind not in t:
        raise dr.Blocked("error")
    body = t[kind]
    if kind == "mention" and body.get("type") == "user":
        body = {"type": "user", "user": {"id": body["user"]["id"]}}
    return {"type": kind, kind: body, **({"annotations": t["annotations"]} if t.get("annotations") else {})}


def post(cfg: dict, s: dict, rid: str, text: str, mark: str, got: dict) -> None:
    """Append one production line to Reply, keeping what is there, and read it back."""
    row = read(cfg, rid)
    if mark in row["reply"]:
        return
    if eligible(cfg, s, row):
        raise dr.Changed()
    rich = [writable(t) for t in row["rich"]] + notion_api.rt(f"\n{dr.OURS}: {text} {mark}")
    if len(rich) > 100:  # Notion's limit: never make room by rewriting the earlier reply
        raise dr.Blocked("delivery-unconfirmed")
    dot_playback.authorized(cfg, got, rid)  # expiry and grant, after the checks and the read above
    with contextlib.suppress(notion_api.NotionError):  # it may have arrived: the read below decides
        notion_api.write(cfg, f"pages/{rid}", {"properties": {"Reply": {"rich_text": rich}}})
    after = read(cfg, rid)["reply"]
    if mark not in after or not after.startswith(row["reply"]):
        raise dr.Blocked("delivery-unconfirmed", retry=True)


# ---------- the commands ----------

def readback(cfg: dict, s: dict) -> dict:
    row = read(cfg, dr.page_id(s["row"]))
    return {**{k: row[k] for k in ("entry", "details", "reply", "ref", "status", "for", "who", "type", "gone")},
            "in_authorized_log": row["parent"] == dr.channel(cfg), "revision": revision(row),
            "already_posted": marker(cfg, s) in row["reply"]}


def _asked(cfg: dict, s: dict) -> tuple[str, dict, list[float]]:
    (sid, source), = cfg["dot_requests"]["sources"].items()
    span = dr.interval(str(s.get("interval") or ""))
    if not sid or not span:
        sys.exit("source.id and interval (HH:MM:SS-HH:MM:SS) are required")
    return sid, source, span


def dry_run(cfg: dict, s: dict) -> dict:
    """Reads only: Notion, Drive and the recording."""
    sid, source, (a, b) = _asked(cfg, s)
    rules = cfg["dot_requests"]["playback"]
    dest, out = rules["destination"], {"mode": "dry-run", "seconds": b - a, "problems": [], "notes": []}
    row = read(cfg, dr.page_id(s["row"]))
    if marker(cfg, s) in row["reply"]:
        out["notes"].append("this delivery is already on the row")
    else:
        out["problems"] += eligible(cfg, s, row)

    def check(step) -> None:
        try:
            step()
        except (dr.Blocked, dot_playback.OutOfBounds) as e:
            out["problems"].append(dr.BLOCKERS[e.category][1] if isinstance(e, dr.Blocked) else str(e))

    def recording() -> None:
        path, man = dot_playback.recording(cfg, sid, source)
        if autoedit.file_sha256(path) != source.get("sha256"):
            raise dr.Blocked("source-changed")
        if b > float(man.get("duration_s") or 0) + 0.05 or b - a > dot_playback.media.MAX_SECONDS:
            raise dot_playback.OutOfBounds("The interval isn't inside the recording or is too long")

    def destination() -> None:
        if int(rules.get("max_bytes") or 0) <= 0:
            raise dr.Blocked("storage")
        if dest.get("adapter") == "drive":
            route = dot_drive.Route(cfg, dest)
            route.authorize(dr.page_id(s["row"]), sid, source.get("sha256"), a, b)
            out["destination"] = {"adapter": "drive", "verified": True, "files": len(route.preflight())}
        elif dest.get("adapter") == "local-test":
            dot_playback.local_test(cfg, dest)
            out["destination"] = {"adapter": "local-test", "verified": True}
        else:
            raise dr.Blocked("route")

    with live_tools(s):
        check(recording)
    check(destination)
    if shutil.disk_usage(cfg["data"]).free < float(cfg["alerts"].get("min_free_gb", 2)) * 1e9:
        out["problems"].append(dr.BLOCKERS["storage"][1])
    if (Path(s["workspace"]) / ".render.lock").exists():
        out["notes"].append("a render holds the lock: a run now would have to wait")
    out["notes"].append("the locker-room check is a model call and runs only with the delivery")
    out["ok"] = not out["problems"]
    common.write_json(cfg["data"] / "dot-pilot-dry-run.json", dict(out, at=dr.stamp()))
    return out


def run(cfg: dict, s: dict) -> dict:
    sid, source, span = _asked(cfg, s)
    rid, mark = dr.page_id(s["row"]), marker(cfg, s)
    with dr.lock(cfg) as mine:
        if not mine:
            return {"ok": False, "status": "another run is working"}
        con = dr.database(cfg)
        try:
            row = read(cfg, rid)
            rec = dr.tracked(con, rid)
            if mark in row["reply"]:
                if rec and rec["state"] not in ("delivered", "done"):
                    _delivered(cfg, rec)
                    dr.save(con, rec, "reply found on the row")
                return {"ok": True, "status": "already posted; nothing sent or written"}
            why = eligible(cfg, s, row)
            if why:
                return {"ok": False, "status": "nothing sent or written", "problems": why}
            if not rec:
                rec = dr.new_record(cfg, rid, row)
                rec.update(kind="playback", params={"source": sid, "interval": span})
                dr.save(con, rec, "one-shot started")

            def gate():  # before anything is sent and before the row is told
                if eligible(cfg, s, read(cfg, rid)):
                    raise dr.Changed()

            try:
                with live_tools(s):
                    got = dot_playback.deliver(cfg, sid, source, *span, request=rec["id"], gate=gate, row=rid)
                rec["evidence"]["delivery"] = got
                dr.save(con, rec, "delivery checked")
                gate()
                dot_playback.confirm(cfg, got, rid)
                post(cfg, s, rid, dr.delivered_words(sid, span, got), mark, got)
            except dot_playback.Excluded:
                return _stop(con, rec, "waiting_dot", "dot", "Excluded by the locker-room rule")
            except dot_playback.OutOfBounds as e:
                return _stop(con, rec, "waiting_dot", "dot", str(e))
            except dr.Busy:
                return _stop(con, rec, "retry", "production", "A render or another delivery is in progress")
            except dr.Changed:
                return _stop(con, rec, "held", "technical", "The row changed: read it back and pin it again")
            except Exception as e:  # noqa: BLE001  (a fixed category: raw errors are never shown)
                category = dr.classify(e)
                who, why_, step = dr.BLOCKERS[category]
                rec["blocker"] = {"category": category, "since": dr.stamp()}
                return _stop(con, rec, "needs_ose" if who == "ose" else "trouble",
                             "ose" if who == "ose" else "technical", why_, step)
            _delivered(cfg, rec)
            dr.save(con, rec, "replied")
            return {"ok": True, "status": "posted", "delivery": {k: got.get(k) for k in (
                "adapter", "file", "link", "seconds", "sha256", "verified_at")}, "checks": got["checks"]}
        finally:
            con.close()


def _delivered(cfg: dict, rec: dict) -> None:
    rec.update(blocker=None, delivered_at=rec.get("delivered_at") or dr.stamp(), ack_at=rec.get("ack_at") or dr.stamp(),
               result="Excerpt delivered, playback not yet confirmed")
    dr.outcome(rec, "delivered", "dot", f"{common.reviewer(cfg)} plays it and writes \"Playback confirmed\"")


def _stop(con, rec: dict, state: str, owner: str, why: str, step: str = "run again once it is resolved") -> dict:
    rec["result"] = why
    dr.outcome(rec, state, owner, step)
    dr.save(con, rec, state, why)
    return {"ok": False, "status": why, "next": step}


def confirm(cfg: dict, s: dict) -> dict:
    rid, mark = dr.page_id(s["row"]), marker(cfg, s)
    with dr.lock(cfg) as mine:
        if not mine:
            return {"ok": False, "status": "another run is working"}
        con = dr.database(cfg)
        try:
            rec = dr.tracked(con, rid)
            row = read(cfg, rid)
            if not rec or mark not in row["reply"] or not rec["evidence"].get("delivery"):
                return {"ok": False, "status": "no delivery of this run is on the row"}
            later = row["reply"].rsplit(mark, 1)[1]  # only words written after the delivery count
            said = any(dr.CONFIRMED.match(x) for x in later.splitlines() if not x.lstrip().startswith(dr.OURS))
            if not said:
                return {"ok": True, "status": "not yet confirmed"}
            if not rec.get("confirmed_at"):
                rec.update(confirmed_at=dr.stamp(), done_at=dr.stamp(), result="Playback confirmed")
                dr.outcome(rec, "done", "none", "none")
                dr.save(con, rec, "playback confirmed")
            return {"ok": True, "status": "confirmed"}
        finally:
            con.close()


def dashboard(cfg: dict, s: dict) -> dict:
    """Local records only: no Notion, Drive or model call."""
    items = dot_cleanup.inventory(cfg)
    ready = [x for x in items if x["status"] == "eligible"]
    cfg["_inventory"] = {"listed": len(items), "eligible": len(ready), "eligible_bytes": sum(x["bytes"] for x in ready)}
    base = cfg["data"].parent
    status.write(base / "status.html", status.PAGE)
    status.write(base / "status-data.js", "showStatus(" + json.dumps(status.data(cfg), ensure_ascii=False) + ");\n")
    return {"ok": True, "page": str(base / "status.html"), "cleanup_dry_run": cfg["_inventory"]}


def alert(cfg: dict, s: dict) -> dict:
    ok = watcher_health.test_alert(cfg)
    return {"ok": ok, "test_notification_accepted": ok, "due_alerts_sent": len(watcher_health.check(cfg))}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 3 or argv[0] != "--config" or argv[2] not in COMMANDS:
        sys.exit(__doc__)
    s = load(Path(argv[1]))
    cfg = config(s)
    command = {"readback": readback, "dry-run": dry_run, "run": run, "confirm": confirm, "dashboard": dashboard,
               "alert": alert}[argv[2]]
    try:
        res = command(cfg, s)
    except Exception as e:  # noqa: BLE001  (service errors are never printed: only their fixed category)
        res = {"ok": False, "status": dr.BLOCKERS[dr.classify(e)][1]}
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0 if res.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
