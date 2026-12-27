"""A proposed skill change, tried for real in a copy of the whole system that is thrown away afterwards (ADR-0015). No AI here.

The copy is made from a backup of this moment, with its own database server and its own listener running only the Editor, the
checks and the Critic. In it, each clip behind the admin's words goes back to the version the words were about and gets the same
words again; a few approved clips nobody complained about are edited again. The new skill is in place before anything starts, so
the old side is what really happened. Nothing in the copy can reach the real cards, Telegram or posting. What it costs counts
toward the proposal's limit; a run that is going when the limit is reached still finishes, so the total can pass it by one run.
"""
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from psycopg.rows import dict_row

from cards.creator import skillbook, slots
from cards.db import backup, server
from cards.media import media, share
from cards.runtime import launcher

AGAIN = "Edit this clip again from the start."   # in the copy only: what an approved clip is redone with
HOURS = 8
LOOK = 30                                         # seconds between looks at the copy


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def inside(home: Path, port: int):
    """Everything in here works on the copy."""
    keep = {k: os.environ.get(k) for k in ("CARDS_HOME", "CARDS_PORT", "CARDS_LABEL")}
    os.environ.update(CARDS_HOME=str(home), CARDS_PORT=str(port), CARDS_LABEL=f"com.contentagents.{home.parent.name}")
    try:
        yield
    finally:
        for k, v in keep.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def rewind(con, card: int, version: int) -> None:
    """In the copy only: back to the moment the admin had this version in front of them. History guards are off for this."""
    con.execute("set session_replication_role = replica")
    try:
        for q in ("delete from feedback where card_id = %(c)s", "delete from messages where card_id = %(c)s",
                  "delete from punches where card_id = %(c)s and (version > %(v)s or (version = %(v)s and step >= 6))",
                  "delete from card_versions where card_id = %(c)s and version > %(v)s",
                  """update cards set current_version = %(v)s, step = 6, status = 'open', stuck_owner = null, stuck_reason = null,
                            redo_limit_hit = false where id = %(c)s"""):
            con.execute(q, {"c": card, "v": version})
    finally:
        con.execute("set session_replication_role = origin")


def finished(row, version: int) -> bool:
    return row["status"] in ("stuck", "dropped", "shelved") or (row["current_version"] > version and row["step"] >= 6)


def side(con, card: int, version: int) -> dict:
    """One version of a clip: where it is, the checks, the Critic, and what the admin decided, if anyone did."""
    v = con.execute("select clip_path, video_sha256 from card_versions where card_id = %s and version = %s", [card, version]).fetchone()
    said = {r["step"]: r for r in con.execute("""select distinct on (step) step, actor, result, reason from punches
                                                 where card_id = %s and version = %s and step in (4, 5, 6) order by step, id desc""",
                                              [card, version]).fetchall()}
    return {"version": version, "clip_path": v and v["clip_path"], "sha256": v and v["video_sha256"],
            "checks": said.get(4, {}).get("result"), "critic": said.get(5) and {"result": said[5]["result"], "reason": said[5]["reason"]},
            "admin": said.get(6) and said[6]["actor"] == "admin" and {"result": said[6]["result"], "words": said[6]["reason"]} or None}


def run(a) -> None:
    j, real = a.job, server.home()
    p, limit = j["proposal"], float(j["limit_usd"])
    if p["skill"] == slots.NAME:                                  # ADR-0018: only posting shows whether a time is better
        a.ask("trial_done", {"clips": []}, 0)
        return
    picks = [{"card": f["card"], "version": f["version"], "scope": f["scope"] or "both", "words": f["words"], "why": "feedback"}
             for f in j["feedback"] if f["kind"] == "redo"]
    picks += [{"card": o["card"], "version": o["version"], "scope": "edit", "words": AGAIN, "why": "other"} for o in j["others"]]
    left_out = [f"card {f['card']}: a {f['kind']} is not tried again" for f in j["feedback"] if f["kind"] != "redo"]
    if not picks:
        a.ask("trial_done", {"clips": [], "left_out": left_out, "stopped": "there was no clip to try it on"}, 0)
        return
    work = real / "trials" / f"p{p['id']}"
    shutil.rmtree(work, ignore_errors=True)
    (work / "copy").mkdir(mode=0o700, parents=True)
    (work / "clips").mkdir(mode=0o700)
    seconds = launcher.load()["roles"]
    with contextlib.suppress(ValueError):                         # the copy has no bin/ffmpeg of its own
        os.environ["CARDS_FFMPEG"] = media.tool()
    backup.dump(work / "copy")
    # Its own folder, owner-only and short: the database's socket lives in it, and a socket's path may not be long.
    home, port, li, spent, stopped, got = Path(tempfile.mkdtemp(prefix=f"cards-trial{p['id']}-", dir="/tmp")) / "h", _port(), None, 0.0, "", []
    try:
        with inside(home, port):
            backup.restore(work / "copy")
            (home / "logs").mkdir(exist_ok=True)
            if (real / "store").is_dir():
                (home / "store").symlink_to(real / "store")    # saved words and frames are the same for the same video
            if (real / "models").is_dir():
                (home / "models").symlink_to(real / "models")
            server.migrate()
            skill = skillbook.editable()[p["skill"]]["path"]
            skill.write_text(skillbook.changed(skill.read_text(), p["old_text"], p["new_text"]))
            media.save(home / "agents.json", {"max_runs": 2, "chores": {}, "roles": {          # as the real ones are set, nothing else
                r: seconds.get(r) or {"seconds": s} for r, s in (("editor", 7200), ("checks", 1200), ("critic", 1800))}})
            with server.connect("postgres", row_factory=dict_row) as con:
                con.execute("update deliveries set state = 'done', lease_expires_at = null where state <> 'done'")   # nothing old reruns
                before = float(con.execute("select coalesce(sum(cost_usd), 0) s from inference").fetchone()["s"])
                for k in picks:
                    rewind(con, k["card"], k["version"])
            with server.connect("cards_admin") as con:
                for k in picks:
                    con.execute("select decide(%s, %s, 'redo', %s, '{}', %s)", [k["card"], k["version"], k["scope"], k["words"]])
            with open(work / "listener.out", "w") as out:
                li = subprocess.Popen([sys.executable, "-m", "cards.runtime.listener"], env={**os.environ, "PYTHONPATH": str(media.ROOT)},
                                      stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            end = time.monotonic() + HOURS * 3600
            with server.connect("postgres", row_factory=dict_row) as con:
                while True:
                    spent = float(con.execute("select coalesce(sum(cost_usd), 0) s from inference").fetchone()["s"]) - before
                    rows = {r["id"]: r for r in con.execute("select id, status, step, current_version from cards where id = any(%s)",
                                                            [[k["card"] for k in picks]]).fetchall()}
                    if all(finished(rows[k["card"]], k["version"]) for k in picks):
                        break
                    stopped = (f"stopped at the ${limit:g} limit" if spent >= limit else "its listener stopped" if li.poll() is not None
                               else f"stopped after {HOURS} hours" if time.monotonic() > end else "")
                    if stopped:
                        break
                    time.sleep(LOOK)
                for k in picks:
                    row = rows[k["card"]]
                    new = side(con, k["card"], row["current_version"]) if row["current_version"] > k["version"] else None
                    if new and new["clip_path"] and Path(new["clip_path"]).exists():
                        keep = work / "clips" / f"card{k['card']}-v{new['version']}.mp4"
                        shutil.copy(new["clip_path"], keep)
                        new["clip_path"] = str(keep)
                    got.append({**k, "status": row["status"], "new": new})
    finally:
        if li and li.poll() is None:
            os.killpg(li.pid, signal.SIGTERM)
            try:
                li.wait(60)
            except subprocess.TimeoutExpired:
                os.killpg(li.pid, signal.SIGKILL)
        with inside(home, port):
            if server.running():
                server.stop()
        shutil.rmtree(home.parent, ignore_errors=True)
        shutil.rmtree(work / "copy", ignore_errors=True)

    with server.connect("cards_listener", row_factory=dict_row) as con:       # the real system, read only
        for g in got:
            old = g["version"] + 1 if g["why"] == "feedback" else g["version"]  # what the old skill made from the same words
            g["old"] = side(con, g["card"], old) if con.execute("select 1 from card_versions where card_id = %s and version = %s",
                                                                 [g["card"], old]).fetchone() else None
            for name, s in (("old", g["old"]), ("new", g["new"])):
                if s and s["clip_path"] and s["sha256"] and (name == "old" or Path(s["clip_path"]).exists()):
                    try:
                        s["link"] = (share.upload(g["card"], s["version"], Path(s["clip_path"]), media.sha256(s["clip_path"]),
                                                  f"trial{p['id']}-" if name == "new" else "") if Path(s["clip_path"]).exists()
                                     else share.there(g["card"], s["sha256"])[0])
                    except (ValueError, OSError) as e:
                        s["link"] = None
                        s["link_error"] = str(e)[:200]
    a.write_report(cost=round(spent, 4))
    a.ask("trial_done", {"clips": got, "left_out": left_out, "stopped": stopped}, round(spent, 4))


if __name__ == "__main__":
    sys.exit("the trial runs as a job: cards.agents.agent")
