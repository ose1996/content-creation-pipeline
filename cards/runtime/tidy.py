"""Frees the Mac of what Drive has (ADR-0022). Plain code, no model. An upload to Drive or a decision about a clip starts it, never a clock.

  a finished clip   once Drive has the identical file and nobody is working on it. Its rough cuts go with it; its edit stays
  a live            once every clip from it is approved, dropped or put on the shelf
  other footage     when no clip needs it and none used it lately. Never a kind the pack keeps
  conversations     of closed clips and old labels: compressed, never deleted

Nothing is deleted in Drive. Whoever needs a file again gets it from there (share.bring_back, drive.bring_back).
"""
from datetime import datetime
import gzip
from pathlib import Path
import shutil

from cards.creator import profile
from cards.db import server
from cards.media import drive, media, share

UNUSED_DAYS = 14                             # footage for any clip stays this long after it came or was last used
LOG_DAYS = 14
STARTS = ("clip.uploaded", "clip.approved", "clip.dropped", "clip.shelved", "clip.posted")
CLOSED = "('dropped', 'shelved', 'posted')"


def due(con) -> bool:
    """Did something happen since the last time that may have freed a file?"""
    return con.execute("""select exists (select 1 from events where type = any (%s) and created_at >
                          coalesce((select started_at from chores where name = 'tidy'), '-infinity'))""", [list(STARTS)]).fetchone()[0]


def gone(path: Path, reason: str) -> int:
    size = path.stat().st_size
    path.unlink()
    with open(server.home() / "logs/tidy.log", "a") as log:
        log.write(f"{datetime.now():%Y-%m-%d %H:%M} {path} ({size / 1e6:.1f} MB): {reason}\n")
    return size


def clips(con) -> int:
    freed, files = 0, share.listed() if (profile.load().get("telegram") or {}).get("clips_folder") else []      # no folder: nothing was uploaded
    for card, version, path, sha, past in con.execute(f"""
            select c.id, v.version, v.clip_path, v.video_sha256, c.status in {CLOSED} or v.version < c.current_version
              from cards c join card_versions v on v.card_id = c.id
             where not exists (select 1 from runs r where r.card_id = c.id and r.ended_at is null)
               and (c.status in {CLOSED} or c.step >= 6 or v.version < c.current_version
                    and v.clip_path is distinct from (select n.clip_path from card_versions n where n.card_id = c.id and n.version = c.current_version))
             order by c.id, v.version""").fetchall():
        folder, final = server.home() / "clips" / f"card{card}" / f"v{version}", Path(path) if path else None
        saved = final is not None and (not final.exists() or final.is_relative_to(server.home() / "clips") and share.has(card, final, sha, files))
        if saved and final.exists():
            freed += gone(final, "Drive has the identical clip")
        if saved or past:
            for f in [*folder.glob("d*.mp4"), *folder.glob("d*.mp4.wav")]:
                freed += gone(f, "a rough cut; its edit is saved")
    return freed


def footage(con) -> int:
    freed = 0
    for path, sha, origin in con.execute(f"""
            select s.path, s.content_hash, s.origin from sources s
             where not exists (select 1 from footage f join footage_kinds k on k.name = f.kind where f.source_id = s.id and k.keep)
               and not exists (select 1 from runs r where r.source_id = s.id and r.ended_at is null)
               and not exists (select 1 from cards c where c.status not in {CLOSED} and not (c.status = 'open' and c.step = 7) and (c.source_id = s.id
                 or exists (select 1 from card_stretches x where x.card_id = c.id and x.source_id = s.id)))
               and case when s.kind <> 'broll' then s.producer_done_at is not null
                        else s.labeled_at is not null and s.received_at < now() - make_interval(days => %s)
                             and not exists (select 1 from uses u where u.source_id = s.id and u.used_at > now() - make_interval(days => %s)) end""",
                                          [UNUSED_DAYS, UNUSED_DAYS]).fetchall():
        path = Path(path)
        if path.is_relative_to(server.home() / "media") and path.exists() and drive.still_there(origin or {}, sha) and media.sha256(path) == sha:
            freed += gone(path, "Drive has the identical file")
    return freed


def conversations(con) -> int:
    home, freed = server.home(), 0
    old = con.execute(f"""select c.id, v.version from cards c join card_versions v on v.card_id = c.id
        where (c.status in {CLOSED} or v.version < c.current_version)
          and coalesce((select max(created_at) from events e where e.card_id = c.id), c.created_at) < now() - make_interval(days => %s)""",
                      [LOG_DAYS]).fetchall()
    labelled = con.execute("select id from sources where labeled_at < now() - make_interval(days => %s)", [LOG_DAYS]).fetchall()
    for folder in [home / "clips" / f"card{c}" / f"v{v}" for c, v in old] + [home / "labels" / str(s) for (s,) in labelled]:
        for log in folder.glob("*.jsonl"):
            freed += squeeze(log)
    return freed


def squeeze(log: Path) -> int:
    """A model call's whole conversation, compressed. Nothing of it is lost, and the inference log still names it."""
    packed = log.with_name(log.name + ".gz")
    with open(log, "rb") as f, gzip.open(packed.with_name(packed.name + ".part"), "wb") as g:
        shutil.copyfileobj(f, g)
    packed.with_name(packed.name + ".part").replace(packed)
    before = log.stat().st_size
    log.unlink()
    return before - packed.stat().st_size


def tidy(con) -> str:
    return f"{(clips(con) + footage(con) + conversations(con)) / 1e9:.2f} GB freed"
