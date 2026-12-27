"""What the results say about when to post what (ADR-0018). Plain code counts; the Strategist judges.

Every post is measured at the same age, a week after it went up, and against the middle post of its own platform, so an old post doesn't win
by being old and a big platform doesn't drown a small one. 1.0 is a usual post there; 2.0 had twice its views.
"""
from collections import defaultdict
from datetime import datetime
from statistics import median
from zoneinfo import ZoneInfo

MIDDLE = 5                                                       # posts a platform needs before it has a usual post to compare with


def rows(posts: list[dict], zone: str) -> list[dict]:
    views = defaultdict(list)
    for p in posts:
        views[p["platform"]].append(p["views"])
    usual = {k: median(v) for k, v in views.items() if len(v) >= MIDDLE and median(v) > 0}
    out = []
    for p in posts:
        if p["platform"] in usual:
            at = datetime.fromisoformat(p["posted_at"]).astimezone(ZoneInfo(zone))
            out.append({"clip": p["clip"], "platform": p["platform"], "day": f"{at:%a}".lower(), "time": f"{at:%H}:00", "type": p["type"],
                        "about": p["about"], "made_for": p.get("made_for"), "views": p["views"], "against_usual": round(p["views"] / usual[p["platform"]], 2)})
    return out


def groups(found: list[dict], *by: str) -> list[dict]:
    """Per value of by: how many clips and posts, and their middle result."""
    together = defaultdict(list)
    for r in found:
        together[tuple(r[k] for k in by)].append(r)
    return [{**dict(zip(by, k)), "clips": len({r["clip"] for r in v}), "posts": len(v), "against_usual": round(median(r["against_usual"] for r in v), 2)}
            for k, v in sorted(together.items(), key=lambda x: str(x[0]))]


def summary(posts: list[dict], zone: str) -> dict:
    found = rows(posts, zone)
    return {"how": f"Views a week after posting, against the middle post of the same platform. Times are the hour in {zone}. type is null for posts "
                   "that were not made here; about says what they are.",
            "by_time": groups(found, "time"), "by_day": groups(found, "day"), "by_type_and_time": groups(found, "type", "time"),
            "by_type_and_day": groups(found, "type", "day"), "by_platform_and_type": groups(found, "platform", "type"),
            "by_made_for": groups([r for r in found if r["made_for"]], "made_for", "platform"), "posts": found}
