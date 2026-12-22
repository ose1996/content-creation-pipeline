"""Intake: bring new videos from the Drive inbox onto this Mac safely, and transcribe them, retrying failures.

  receive --drive-in DIR   for each video in the Drive inbox, keyed by its Drive file ID: copy it into the pipeline
                           inbox (fetch.py downloads online-only files), check the copy is complete (same size and same
                           content fingerprint as the original), record it, and only then move the original to
                           Processed. A copy already made for that Drive ID is reused, so a run interrupted between
                           copying and moving never makes a second copy. Prints RECEIVED=<n>.
  transcribe               transcribe (ingest.py) every video in the pipeline inbox that has no source record yet,
                           one at a time. After a failure it waits (5 min, then 30 min) before trying again; after 3
                           failures it stops and asks the creator in the Production log. Prints TRANSCRIBED=<n>,
                           FAILED=<n> and GAVE_UP=<n>.
  pending                  print how many inbox videos are due for transcription now (for watch.sh; cheap).

A video gets a card only after it is transcribed: script.py new picks sources without a script, and a source is
keyed by its content, so retries and restarts never create a second card or post.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import pipeline  # noqa: E402
from ingest import VIDEO_EXT, source_id  # noqa: E402

DRIVE_ID_ATTR = "com.google.drivefs.item-id#S"
BACKOFF_MIN = [5, 30]
MAX_TRIES = 3
ENGINE = Path(__file__).resolve().parent


def now() -> datetime:
    return datetime.now(timezone.utc)


def load(cfg: dict) -> dict:
    p = cfg["data"] / "intake.json"
    st = json.loads(p.read_text()) if p.exists() else {}
    st.setdefault("drive", {})
    st.setdefault("files", {})
    return st


def save(cfg: dict, st: dict) -> None:
    p = cfg["data"] / "intake.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1))
    tmp.replace(p)


def videos(d: Path) -> list[Path]:
    return sorted(f for f in d.iterdir() if f.is_file() and f.suffix.lower() in VIDEO_EXT and not f.name.startswith("."))


def drive_id(f: Path) -> str | None:
    r = subprocess.run(["xattr", "-p", DRIVE_ID_ATTR, str(f)], capture_output=True, text=True)
    return r.stdout.strip() or None


def complete(copy: Path, original: Path) -> bool:
    try:
        return copy.stat().st_size == original.stat().st_size and source_id(copy) == source_id(original)
    except OSError:
        return False


def receive(cfg: dict, drive_in: Path, fetch=None, dest: Path | None = None) -> int:
    """dest: where the copies go (default the pipeline inbox; live.py passes workspace/<name>/lives, which the
    talking-head steps never read)."""
    st, n = load(cfg), 0
    dest = dest or cfg["inbox"]
    dest.mkdir(parents=True, exist_ok=True)
    processed = drive_in / "Processed"
    processed.mkdir(parents=True, exist_ok=True)
    fetch = fetch or (lambda src, dst: subprocess.run([sys.executable, str(ENGINE / "fetch.py"), str(src), str(dst)]).returncode == 0)
    for f in videos(drive_in):
        did = drive_id(f)
        if not did:
            print(f"{f.name}: no Drive file ID yet (still uploading?); will retry")
            from logbook import trouble
            trouble(cfg, f"file:{f.name}", f"picking up {f.name} from the Drive inbox", "Drive shows no file ID yet",
                    after_min=60, unblock="check the upload finished in Drive. Production picks it up by itself.",
                    contact_class="operational")
            continue
        from logbook import trouble_cleared
        trouble_cleared(cfg, f"file:{f.name}", f"picking up {f.name} from the Drive inbox")
        rec = st["drive"].get(did)
        local = dest / rec["local"] if rec else None
        if not (local and local.exists() and complete(local, f)):  # not copied yet, or the copy is incomplete
            local = dest / f"drive_{datetime.now():%Y-%m-%d_%H%M%S}_{f.name}"
            if not fetch(f, local) or not complete(local, f):
                local.unlink(missing_ok=True)
                print(f"{f.name}: could not copy it completely yet; will retry")
                from logbook import trouble
                trouble(cfg, f"file:{f.name}", f"copying {f.name} from the Drive inbox", "the copy stays incomplete",
                        after_min=60, unblock="check the upload finished in Drive. Production picks it up by itself.",
                        contact_class="operational")
                continue
            trouble_cleared(cfg, f"file:{f.name}", f"copying {f.name} from the Drive inbox")
            st["drive"][did] = {"original": f.name, "local": local.name, "bytes": local.stat().st_size,
                                "sid": source_id(local), "received": now().isoformat(timespec="seconds")}
            save(cfg, st)  # recorded before the original moves: a restart reuses this copy
        dest = processed / f.name
        if dest.exists():
            dest = processed / f"{f.stem}_{did[:8]}{f.suffix}"
        shutil.move(str(f), str(dest))
        st["drive"][did]["moved"] = now().isoformat(timespec="seconds")
        save(cfg, st)
        n += 1
        print(f"received {f.name} (Drive file ID {did}) → {local.name}")
    print(f"RECEIVED={n}")
    return n


def known(cfg: dict) -> set:
    db = cfg["data"] / "studio.db"
    if not db.exists():
        return set()
    con = sqlite3.connect(db)
    try:
        return {r[0] for r in con.execute("select id from sources")}
    except sqlite3.OperationalError:
        return set()
    finally:
        con.close()


def due(cfg: dict, st: dict) -> list[Path]:
    """Inbox videos not transcribed yet whose next try is due."""
    have, out = known(cfg), []
    for f in videos(cfg["inbox"]):
        rec = st["files"].setdefault(f.name, {})
        if not rec.get("sid") or rec.get("bytes") != f.stat().st_size:
            rec.update(sid=source_id(f), bytes=f.stat().st_size)
        if rec["sid"] in have or rec.get("attempts", 0) >= MAX_TRIES:
            continue
        if rec.get("next_try") and datetime.fromisoformat(rec["next_try"]) > now():
            continue
        out.append(f)
    return out


def transcribe(cfg: dict, run_ingest=None) -> dict:
    st = load(cfg)
    todo = due(cfg, st)
    save(cfg, st)
    run_ingest = run_ingest or (lambda f: subprocess.run([sys.executable, str(ENGINE / "ingest.py"), cfg["name"], str(f)],
                                                         capture_output=True, text=True))
    res = {"TRANSCRIBED": 0, "FAILED": 0, "GAVE_UP": 0}
    for f in todo:
        rec = st["files"][f.name]
        r = run_ingest(f)
        out = ((r.stdout or "") + (r.stderr or ""))
        print(out.rstrip())
        if rec["sid"] in known(cfg):
            rec.update(done=now().isoformat(timespec="seconds"), error=None, next_try=None)
            res["TRANSCRIBED"] += 1
            print(f"transcribed {f.name} ({rec['sid']})")
        else:
            rec["attempts"] = rec.get("attempts", 0) + 1
            rec["error"] = out.strip()[-400:]
            if rec["attempts"] >= MAX_TRIES:
                res["GAVE_UP"] += 1
                print(f"TRANSCRIBE_GAVE_UP {f.name} after {rec['attempts']} tries")
                from logbook import emit
                emit(cfg, rec["sid"], "Question", f"Transcription failed {rec['attempts']} times: {f.name}",
                     f"Production stopped retrying. The copy is {cfg['inbox'] / f.name} on the Mac, and the original is in "
                     f"the Drive inbox's Processed folder. Last error: {rec['error'][-300:]}. Fix the cause, then reply "
                     "here or re-run intake.py transcribe; nothing else happens to this video meanwhile.",
                     status="Open", for_="creator", contact_class="technical")
            else:
                rec["next_try"] = (now() + timedelta(minutes=BACKOFF_MIN[min(rec["attempts"], len(BACKOFF_MIN)) - 1])
                                   ).isoformat(timespec="seconds")
                res["FAILED"] += 1
                print(f"TRANSCRIBE_FAILED {f.name} (try {rec['attempts']} of {MAX_TRIES}); next try {rec['next_try']}")
        save(cfg, st)
    for k, v in res.items():
        print(f"{k}={v}")
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pipeline")
    ap.add_argument("cmd", choices=["receive", "transcribe", "pending"])
    ap.add_argument("--drive-in", type=Path)
    a = ap.parse_args()
    cfg = pipeline(a.pipeline)
    if a.cmd == "receive":
        receive(cfg, a.drive_in)
    elif a.cmd == "transcribe":
        transcribe(cfg)
    else:
        st = load(cfg)
        print(len(due(cfg, st)))
        save(cfg, st)


if __name__ == "__main__":
    main()
