"""When an approved clip is posted: the next free time in posting.json, in the private folder (ADR-0018). Plain code; the admin can always
name another time. Without the file no time is planned, and approving asks for one.

  {"times": ["07:30", "10:00"], "most_per_day": 3, "apart_minutes": 150, "lead_minutes": 30, "days": ["mon", ...],
   "for": {"meal": {"days": ["sun"], "times": ["12:00"]}}}

most_per_day and apart_minutes hold for all clips of a day together. days are the ones that may be used, all if left out. "for" narrows days
or times for one video type. The time zone is Metricool's.

Within a day the time used least so far comes first, so every time gets tried and the results can be compared. The Strategist may propose a
change to this file like a change to a skill; only the admin's yes writes it.
"""
from collections import Counter
from datetime import datetime, time, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from cards.creator import profile
from cards.db import server

NAME = "posting-times"                                           # what the Strategist and the admin know the file as
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
AHEAD = 366                                                      # days to look
NUMBERS = {"most_per_day": 1, "apart_minutes": 0, "lead_minutes": 0}                               # each with its lowest value


def path() -> Path:
    return server.home() / "posting.json"


def read(text: str) -> dict:
    """The settings, or a ValueError that says what is wrong with them."""
    cfg = json.loads(text)
    if not isinstance(cfg, dict) or set(cfg) - {"times", "days", "for", *NUMBERS} or not isinstance(cfg.get("for", {}), dict):
        raise ValueError(f"{NAME}: only times, days, for, {', '.join(NUMBERS)} can be set")
    if not cfg.get("times"):
        raise ValueError(f"{NAME}: at least one time is needed")
    for name, least in NUMBERS.items():
        if name in cfg and (type(cfg[name]) is not int or cfg[name] < least):
            raise ValueError(f"{NAME}: {name} is a whole number, {least} or more")
    for part in (cfg, *cfg.get("for", {}).values()):
        if part is not cfg and (not isinstance(part, dict) or not part or set(part) - {"times", "days"}):
            raise ValueError(f"{NAME}: a video type has its own times, days or both")
        for t in part.get("times", ["00:00"]) or [""]:
            if f"{datetime.strptime(t, '%H:%M'):%H:%M}" != t:
                raise ValueError(f"{NAME}: write {t} like 07:30")
        if not set(part.get("days", DAYS)) <= set(DAYS) or not part.get("days", DAYS):
            raise ValueError(f"{NAME}: days are {', '.join(DAYS)}")
    return cfg


def load() -> dict:
    return read(path().read_text()) if path().exists() else {}


def zone() -> ZoneInfo:
    return ZoneInfo(profile.load()["metricool"].get("timezone", "UTC"))


def planned(con) -> list[tuple[datetime, int, str]]:
    """(time, card, label) of every clip that is approved or posted, in order."""
    rows = con.execute("""select distinct on (c.id) (p.proof ->> 'post_time')::timestamptz as post_time, c.id, c.label
                            from cards c join punches p on p.card_id = c.id and p.version = c.current_version and p.step = 6 and p.result = 'pass'
                           where (c.status in ('open', 'stuck') and c.step = 7) or c.status = 'posted' order by c.id, p.id desc""").fetchall()
    rows = [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in rows]
    return sorted(r for r in rows if r[0])


def next_free(taken: list[datetime], now: datetime, kind: str | None = None) -> datetime | None:
    """The next free time for a clip of this video type. None when no times are set."""
    cfg, tz = load(), zone()
    own = {**cfg, **cfg.get("for", {}).get(kind, {})}
    times = [time.fromisoformat(t) for t in sorted(own.get("times", []))]
    apart, start = timedelta(minutes=cfg.get("apart_minutes", 0)), now.astimezone(tz) + timedelta(minutes=cfg.get("lead_minutes", 30))
    taken = [t.astimezone(tz) for t in taken]
    used = Counter(t.time() for t in taken)
    for n in range(AHEAD if times else 0):
        day = start.date() + timedelta(days=n)
        there = [t for t in taken if t.date() == day]
        if DAYS[day.weekday()] not in own.get("days", DAYS) or len(there) >= cfg.get("most_per_day", len(times)):
            continue
        free = [t for t in (datetime.combine(day, x, tz) for x in times) if t >= start and all(t != o and abs(t - o) >= apart for o in there)]
        if free:
            return min(free, key=lambda t: (used[t.time()], t))
    return None


def for_card(con, card: int, version: int) -> datetime | None:
    """The clip's own planned time if that is still to come, else the next free one."""
    row = con.execute("""select v.proposed_time, c.type from cards c join card_versions v on v.card_id = c.id and v.version = %s
                          where c.id = %s""", [version, card]).fetchone()
    if row is None:
        return None
    own, kind = tuple(row.values()) if isinstance(row, dict) else row
    now = datetime.now().astimezone()
    return own if own and own > now else next_free([t for t, *_ in planned(con)], now, kind)


def around(con, card: int) -> str:
    """The clips planned just before and after this one, so the admin sees two on the same subject. Code can't tell that."""
    rows = planned(con)
    at = next((i for i, r in enumerate(rows) if r[1] == card), None)
    if at is None:
        return ""
    near = [("Before it", r) for r in rows[max(0, at - 1):at]] + [("After it", r) for r in rows[at + 1:at + 2]]
    return "\n".join(f"{where}: {r[2]} ({r[0].astimezone(zone()):%a %d %b %H:%M})" for where, r in near)
