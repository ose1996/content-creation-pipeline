"""Work the listener starts on a schedule, each as its own process: python -m cards.runtime.chores <name>

  fetch     new videos from Drive: copy, transcribe, add to the libraries
  label     what is in each new B-roll video or photo: the lift, pose or meal, and its times (label.py)
  results   a snapshot of every post's numbers, once a day
  backup    the database and the private rules, skills and settings
  cleanup   Mac copies that Drive also has, and working files that can be made again

agents.json switches them on: {"chores": {"fetch": 600, "results": 86400}} is name and seconds between runs.
"""
from datetime import datetime, timedelta
import gzip
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from cards.creator import profile
from cards.db import server
from cards.media import drive, media

NAMES = ("fetch", "label", "results", "backup", "cleanup")
VIDEO = (".mov", ".mp4", ".m4v")
PHOTO = (".jpg", ".jpeg", ".heic", ".png")   # in a B-roll folder
PHOTO_SECONDS = 10
SOUND = (".m4a", ".mp3", ".wav", ".aac")
MEAL = re.compile(r"\b(meal|food|breakfast|lunch|dinner|snack|cook\w*|rice|chicken|steak|eggs?|oats?|shake)\b", re.I)
KEEP_DAYS = 14
LOG_DAYS = 14                                # a model call's conversation is compressed this long after its card closed


def filmed_at(path: Path) -> str | None:
    """The camera's own date if there is one: the general one can be the day the file was exported."""
    text = media.about(path)
    found = re.search(r"com\.apple\.quicktime\.creationdate\s*:\s*(\S+)", text) or re.search(r"creation_time\s*:\s*(\S+)", text)
    return found and found[1]


def from_name(name: str) -> tuple[str, dict]:
    """What a file name says about footage: ("physique", {"weight": 185}) for "front 185.mov"."""
    stem = Path(name).stem
    details = {}
    if (view := re.search(r"\b(front|back|side)\b", stem, re.I)):
        details["view"] = view[1].lower()
    if (weight := re.search(r"(?<![\w.])(1\d\d|2\d\d)(?:\.\d)?\s*(?:lbs?)?$", stem, re.I)):
        details["weight"] = float(weight[0].lower().rstrip("lbs ").strip())
    if (when := re.search(r"\b(before|after)\b.*\b(training|workout|gym)\b", stem, re.I)):
        details["when"] = f"{when[1].lower()} training"
    if "view" in details or re.search(r"\b(physique|pose|posing|check.?in)\b", stem, re.I):
        return "physique", details
    return ("meal" if MEAL.search(stem) else "other"), details


def transcribe(con, source: int, sha: str, path: Path) -> int:
    """Once per video: the saved transcript, and each line of it in the library."""
    f = media.store(sha) / "transcript.json"
    if not f.exists():
        sound = media.store(sha) / "all.wav"
        try:
            media.wav(path, 0, media.meta(sha, path)["duration"], sound)
            media.save(f, media.transcribe(sound))
        finally:
            sound.unlink(missing_ok=True)
    con.execute("select set_transcript(%s, %s)", [source, str(f)])
    said = json.loads(f.read_text())
    return con.execute("select add_lines(%s, %s::jsonb)", [source, json.dumps(said)]).fetchone()[0]


def fetch(con) -> str:
    done = {r[0]: (r[1], r[2]) for r in con.execute("select drive_id, state, tries from arrivals")}
    added, failed = 0, []
    for folder in profile.load()["drive"].get("folders", []):
        for f in drive.files(folder["path"]):
            state, tries = done.get(f["ID"], (None, 0))
            suffix = Path(f["Name"]).suffix.lower()
            if state == "done" or tries >= 3 or suffix not in VIDEO + (PHOTO if folder["kind"] == "broll" else SOUND):
                continue
            if datetime.fromisoformat(f["ModTime"]) > datetime.now().astimezone() - timedelta(minutes=2):
                continue                                         # it may still be uploading
            source, error = None, None
            try:
                source = receive(con, folder, f)
                added += 1
            except Exception as e:                               # one bad file never holds up the rest
                error = str(e)[:300]
                failed.append(f"{f['Name']}: {error}")
                if tries == 2:
                    con.execute("select tell_admin(%s)", [f"{f['Name']} from Drive could not be added: {error}"])
            con.execute("select note_arrival(%s, %s, %s, %s, %s, %s)", [f["ID"], folder["path"], f["Name"], f["Size"], source, error])
    if failed:
        raise ValueError("; ".join(failed))
    return f"{added} new"


def still(photo: Path, sha: str) -> tuple[Path, str, dict]:
    """A photo comes in as a video that doesn't move, so everything that works with footage works with it. The original stays beside it."""
    out, upright = photo.with_name(f"{photo.name}.mov"), photo.with_name(f".{photo.name}.upright.jpg")
    out.unlink(missing_ok=True)
    try:
        p = subprocess.run([str(server.home() / "bin/photo"), str(photo), str(upright)], capture_output=True, text=True)
        if p.returncode:
            raise ValueError(f"{photo.name} is not a photo that can be read")
        taken = re.fullmatch(r"(\d{4}):(\d\d):(\d\d) (\S+)", p.stdout.strip())
        date = ("-metadata", "com.apple.quicktime.creationdate={}-{}-{}T{}".format(*taken.groups())) if taken else ()
        media.ffmpeg("-loop", 1, "-framerate", 30, "-i", upright, "-t", PHOTO_SECONDS, "-vf", "scale=in_range=pc:out_range=tv,format=yuv420p", "-c:v", "libx264",
                     "-preset", "medium", "-crf", 16, "-movflags", "use_metadata_tags", *date, out)
    finally:
        upright.unlink(missing_ok=True)
    out.chmod(0o400)
    return out, media.sha256(out), {"photo": photo.name.split("-", 1)[-1], "photo_sha256": sha}


def receive(con, folder: dict, f: dict) -> int:
    sha, kind = f.get("Hashes", {}).get("sha256"), folder["kind"]
    known = sha and con.execute("select id from sources where content_hash = %s or origin ->> 'photo_sha256' = %s", [sha, sha]).fetchone()
    if known:
        return known[0]
    path = server.home() / "media" / kind / f"{f['ID'][-8:]}-{f['Name']}"
    sha = drive.fetch(f"{folder['path']}/{f['Name']}", f["Size"], sha, path, f.get("Hashes", {}).get("md5"))
    known = con.execute("select id from sources where content_hash = %s", [sha]).fetchone()
    if known:
        path.unlink()
        return known[0]
    photo = path.suffix.lower() in PHOTO
    if photo:
        path, sha, about = still(path, sha)
    size = media.meta(sha, path)
    origin = {"drive_id": f["ID"], **about} if photo else {"drive_id": f["ID"], "path": f"{folder['path']}/{f['Name']}", "size": f["Size"]}
    if kind != "broll":                                          # ready before the Producer hears of it
        transcript = media.store(sha) / "transcript.json"
        if not transcript.exists():
            sound = media.store(sha) / "all.wav"
            try:
                media.wav(path, 0, size["duration"], sound)
                media.save(transcript, media.transcribe(sound))
            finally:
                sound.unlink(missing_ok=True)
    source = con.execute("select add_source(%s, %s, %s::numeric, null, %s, %s, %s::jsonb)",
                         [str(path), sha, size["duration"], kind, filmed_at(path) or (None if kind == "broll" else f["ModTime"]), json.dumps(origin)]).fetchone()[0]
    if kind == "broll":
        what, details = from_name(f["Name"])
        con.execute("select add_footage(%s, %s, 0, %s::numeric, %s, %s, null, %s::jsonb)",
                    [source, what, size["duration"], Path(f["Name"]).stem, details.pop("view", None), json.dumps({**details, "unlabelled": True, **({"photo": True} if photo else {})})])
    else:
        transcribe(con, source, sha, path)
    return source


def cleanup(con) -> str:
    """Only this system's own folders. Physique footage always stays, and so does anything an open clip needs."""
    home, freed = server.home(), 0

    def gone(path: Path, reason: str) -> int:
        size = path.stat().st_size
        path.unlink()
        with open(home / "logs/cleanup.log", "a") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M} {path} ({size / 1e6:.1f} MB): {reason}\n")
        return size

    for path, sha, origin in con.execute("""
            select s.path, s.content_hash, s.origin from sources s
             where s.received_at < now() - make_interval(days => %s)
               and case when s.kind = 'broll' then s.labeled_at else s.producer_done_at end is not null
               and not exists (select 1 from footage f where f.source_id = s.id and f.kind = 'physique')
               and not exists (select 1 from uses u where u.source_id = s.id and u.used_at > now() - make_interval(days => %s))
               and not exists (select 1 from cards c where c.status not in ('dropped', 'shelved', 'posted') and (c.source_id = s.id
                 or exists (select 1 from card_stretches x where x.card_id = c.id and x.source_id = s.id)))""", [KEEP_DAYS, KEEP_DAYS]).fetchall():
        path = Path(path)
        if path.is_relative_to(home / "media") and path.exists() and media.sha256(path) == sha and drive.still_there(origin, sha):
            freed += gone(path, "Drive has the identical file")
    closed = con.execute("""select c.id, v.version from cards c join card_versions v on v.card_id = c.id
        where (c.status in ('dropped', 'shelved', 'posted') or v.version < c.current_version)
          and coalesce((select max(created_at) from events e where e.card_id = c.id), c.created_at) < now() - interval '7 days'""").fetchall()
    for card, version in closed:
        folder = home / "clips" / f"card{card}" / f"v{version}"
        for path in [*folder.glob("d*.mp4"), *folder.glob("d*.mp4.wav")]:   # finished clips and every edit stay
            freed += gone(path, "a draft of a closed clip; its edit is saved")
    old = con.execute("""select c.id, v.version from cards c join card_versions v on v.card_id = c.id
        where (c.status in ('dropped', 'shelved', 'posted') or v.version < c.current_version)
          and coalesce((select max(created_at) from events e where e.card_id = c.id), c.created_at) < now() - make_interval(days => %s)""",
                      [LOG_DAYS]).fetchall()
    labelled = con.execute("select id from sources where labeled_at < now() - make_interval(days => %s)", [LOG_DAYS]).fetchall()
    folders = [home / "clips" / f"card{c}" / f"v{v}" for c, v in old] + [home / "labels" / str(s) for (s,) in labelled]
    for log in (log for folder in folders for log in folder.glob("*.jsonl")):
        freed += squeeze(log)
    return f"{freed / 1e9:.2f} GB freed"


def squeeze(log: Path) -> int:
    """A model call's whole conversation, compressed. Nothing of it is lost, and the inference log still names it."""
    packed = log.with_name(log.name + ".gz")
    with open(log, "rb") as f, gzip.open(packed.with_name(packed.name + ".part"), "wb") as g:
        shutil.copyfileobj(f, g)
    packed.with_name(packed.name + ".part").replace(packed)
    before = log.stat().st_size
    log.unlink()
    return before - packed.stat().st_size


def run(name: str) -> int:
    from cards.agents import label
    from cards.db import backup
    from cards.media import results
    work = {"fetch": fetch, "label": label.label, "results": results.snapshot, "backup": lambda con: backup.make(), "cleanup": cleanup}[name]
    with server.connect("cards_listener") as con:
        con.execute("select chore_started(%s)", [name])
        try:
            told = work(con)
        except Exception as e:
            con.execute("select chore_ended(%s, %s)", [name, f"{e}"[:500] or repr(e)])
            print(f"{name} failed: {e!r}", flush=True)
            return 1
        con.execute("select chore_ended(%s, null, %s)", [name, told])
        print(f"{name}: {told}", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1]))
