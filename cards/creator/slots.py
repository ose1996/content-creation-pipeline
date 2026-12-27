"""When an approved clip is posted: the next free time in posting.json, in the private folder (ADR-0018). Plain code; the admin can always
name another time. Without the file no time is planned, and approving asks for one.

  {"times": ["07:30", "10:00"], "most_per_day": 3, "apart_minutes": 150, "lead_minutes": 30, "days": ["mon", ...],
   "for": {"meal": {"days": ["sun"], "times": ["12:00"]}}, "daily": "physique", "same_lesson_days": 30}

most_per_day and apart_minutes hold for all clips of a day together. days are the ones that may be used, all if left out. "for" narrows days
or times for one video type. daily: a footage kind of the pack; one place a day is kept for a clip that shows it, and stays empty without one.
same_lesson_days: a clip whose lesson was posted, or is planned, less than that many days before waits until they are over; the Critic's run
finds the earlier one (agents/repeats.md). The time zone is Metricool's.

Within a day the time used least so far comes first, so every time gets tried and the results can be compared. The Strategist may propose a
change to this file like a change to a skill; only the admin's yes writes it.
"""
from collections import Counter
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from cards.creator import pack, profile
from cards.db import server

NAME = "posting-times"                                           # what the Strategist and the admin know the file as
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
AHEAD = 366                                                      # days to look
NUMBERS = {"most_per_day": 1, "apart_minutes": 0, "lead_minutes": 0, "same_lesson_days": 1}         # each with its lowest value


def path() -> Path:
    return server.home() / "posting.json"


def read(text: str) -> dict:
    """The settings, or a ValueError that says what is wrong with them."""
    cfg = json.loads(text)
    if not isinstance(cfg, dict) or set(cfg) - {"times", "days", "for", "daily", *NUMBERS} or not isinstance(cfg.get("for", {}), dict):
        raise ValueError(f"{NAME}: only times, days, for, daily, {', '.join(NUMBERS)} can be set")
    if not cfg.get("times"):
        raise ValueError(f"{NAME}: at least one time is needed")
    for name, least in NUMBERS.items():
        if name in cfg and (type(cfg[name]) is not int or cfg[name] < least):
            raise ValueError(f"{NAME}: {name} is a whole number, {least} or more")
    if "daily" in cfg and (cfg["daily"] not in pack.load()["kinds"] or cfg.get("most_per_day", len(cfg["times"])) < 2):
        raise ValueError(f"{NAME}: daily is one of {', '.join(pack.load()['kinds'])}, with most_per_day 2 or more")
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


SHOWS = """exists (select 1 from uses u join footage f on f.id = u.footage_id where u.card_id = c.id and u.version = v.version and u.how = 'picture'
                   and f.kind = %s)"""


def _tuples(rows) -> list[tuple]:
    return [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in rows]


def planned(con) -> list[tuple[datetime, int, str, bool]]:
    """(time, card, label, whether it shows the daily kind) of every clip that is approved or posted, in order."""
    rows = con.execute(f"""select distinct on (c.id) (p.proof ->> 'post_time')::timestamptz as post_time, c.id, c.label, {SHOWS} as shows
                             from cards c join card_versions v on v.card_id = c.id and v.version = c.current_version
                             join punches p on p.card_id = c.id and p.version = c.current_version and p.step = 6 and p.result = 'pass'
                            where (c.status in ('open', 'stuck') and c.step = 7) or c.status = 'posted' order by c.id, p.id desc""",
                       [load().get("daily")]).fetchall()
    return sorted(r for r in _tuples(rows) if r[0])


def next_free(taken: list[tuple[datetime, bool]], now: datetime, kind: str | None = None, shows: bool = False,
              by: date | None = None) -> datetime | None:
    """The next free time for a clip of this video type. taken: the times in use, each with whether its clip shows the daily kind, as shows
    says for this one. by: the last day it may be; the place kept for the daily kind may then be used too. None when nothing is free."""
    cfg, tz = load(), zone()
    own = {**cfg, **cfg.get("for", {}).get(kind, {})}
    times = [time.fromisoformat(t) for t in sorted(own.get("times", []))]
    apart, start = timedelta(minutes=cfg.get("apart_minutes", 0)), now.astimezone(tz) + timedelta(minutes=cfg.get("lead_minutes", 30))
    taken = [(t.astimezone(tz), s) for t, s in taken]
    used = Counter(t.time() for t, _ in taken)
    for n in range(AHEAD if times else 0):
        day = start.date() + timedelta(days=n)
        if by and day > by:
            return None
        there = [t for t, _ in taken if t.date() == day]
        has = any(s for t, s in taken if t.date() == day)
        most = cfg.get("most_per_day", len(times)) - ("daily" in cfg and not has and not shows and not by)          # the place kept for the daily kind
        if DAYS[day.weekday()] not in own.get("days", DAYS) or len(there) >= most or (shows and has):
            continue
        free = [t for t in (datetime.combine(day, x, tz) for x in times) if t >= start and all(t != o and abs(t - o) >= apart for o in there)]
        if free:
            return min(free, key=lambda t: (used[t.time()], t))
    return None


def held(con, card: int, version: int) -> dict | None:
    """The earlier post or planned clip with the same lesson, and until when this one waits: {"about", "on", "why", "until"}."""
    row = con.execute("""select proof -> 'close_to' as c from punches where card_id = %s and version = %s and step = 5 and proof -> 'close_to' ? 'on'
                          order by id desc limit 1""", [card, version]).fetchone()
    if row is None or not load().get("same_lesson_days"):
        return None
    near = _tuples([row])[0][0]
    until = datetime.combine(datetime.fromisoformat(near["on"]).date() + timedelta(days=load()["same_lesson_days"]), time(), zone())
    return {**near, "until": until} if until > datetime.now().astimezone() else None


def for_card(con, card: int, version: int) -> datetime | None:
    """The clip's own planned time if that is still to come and nothing holds it, else the next free one. A clip with a last day (ADR-0025)
    gets a time before it is over if there is one: a normal place first, then one kept for the daily kind."""
    row = con.execute(f"""select v.proposed_time, c.type, {SHOWS} as shows, c.post_by from cards c join card_versions v on v.card_id = c.id and v.version = %s
                           where c.id = %s""", [load().get("daily"), version, card]).fetchone()
    if row is None:
        return None
    own, kind, shows, by = _tuples([row])[0]
    start = datetime.now().astimezone()
    if (near := held(con, card, version)):
        start = near["until"]
    if own and own > start and not (by and own.astimezone(zone()).date() > by):
        return own
    taken = [(t, s) for t, _, _, s in planned(con)]
    at = next_free(taken, start, kind, shows)
    return next_free(taken, start, kind, shows, by) or at if by and at and at.date() > by else at


def too_late(con, card: int, at: datetime | None) -> str | None:
    """What to tell the admin when a clip with a last day would be posted after it."""
    by = _tuples([con.execute("select post_by from cards where id = %s", [card]).fetchone()])[0][0]
    return f"That is after {by:%a %d %b}, the last day it makes sense" if by and at and at.astimezone(zone()).date() > by else None


def around(con, card: int) -> str:
    """The clips planned just before and after this one, and the coming days that still miss the daily kind."""
    rows, cfg, now = planned(con), load(), datetime.now().astimezone()
    at = next((i for i, r in enumerate(rows) if r[1] == card), None)
    if at is None:
        return ""
    near = [("Before it", r) for r in rows[max(0, at - 1):at]] + [("After it", r) for r in rows[at + 1:at + 2]]
    lines = [f"{where}: {r[2]} ({r[0].astimezone(zone()):%a %d %b %H:%M})" for where, r in near]
    if "daily" in cfg:
        have = {r[0].astimezone(zone()).date() for r in rows if r[3]}
        week = [now.astimezone(zone()).date() + timedelta(days=n) for n in range(1, 8)]
        if (without := [d for d in week if d not in have]):
            lines.append(f"No {cfg['daily']} clip yet for: {', '.join(f'{d:%a}' for d in without)}")
    return "\n".join(lines)
