"""What an approved clip becomes on each platform (ADR-0018). Plain code: it takes the approved words and video as they are and decides nothing.

build() makes exactly what Metricool's createScheduledPost would be given, and says what is wrong with it. send() posts it, and only runs while
posting is on.
"""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cards.media import metricool

# Seconds, characters and bytes a video post may have there. Metricool's requirements and scheduling pages and Meta's Reels API, read 2026-12-26.
LIMITS = {
    "tiktok": {"seconds": (3, 600), "text": 2000, "title": 90},
    "instagram": {"seconds": (3, 900), "text": 2200, "tags": 30},
    "facebook": {"seconds": (4, 90), "text": 16192},
    "youtube": {"seconds": (1, 180), "text": 5000, "title": 100, "bytes": 500_000_000},
}


def text(copy: dict, tags: list = ()) -> str:
    return "\n\n".join(filter(None, [copy["caption"].strip(), "With " + " and ".join(f"@{t}" for t in tags) if tags else "", " ".join(copy.get("hashtags") or [])]))


def network(platform: str, copy: dict) -> dict:
    return {
        "tiktok": {"tiktokData": {"title": copy["title"], "privacyOption": "PUBLIC_TO_EVERYONE"}},
        "instagram": {"instagramData": {"type": "REEL", "showReelOnFeed": True}},
        "facebook": {"facebookData": {"type": "REEL", "title": copy["title"]}},
        "youtube": {"youtubeData": {"title": copy["title"], "type": "short", "privacy": "public", "madeForKids": False}},
    }[platform]


def faults(platform: str, copy: dict, seconds: float, size: int, when: datetime, now: datetime, tags: list = ()) -> list[str]:
    most, out = LIMITS[platform], []
    low, high = most["seconds"]
    if not low <= seconds <= high:
        out.append(f"the clip is {seconds:.0f} s; it takes {low} to {high} s")
    if len(text(copy, tags)) > most["text"]:
        out.append(f"the text is {len(text(copy, tags))} characters, at most {most['text']}")
    if "title" in most and not 0 < len(copy["title"]) <= most["title"]:
        out.append(f"the title is {len(copy['title'])} characters; it needs 1 to {most['title']}")
    if len(copy.get("hashtags") or []) > most.get("tags", 1000):
        out.append(f"more than {most['tags']} hashtags")
    if size > most.get("bytes", size):
        out.append(f"the file is {size / 1e6:.0f} MB, at most {most['bytes'] / 1e6:.0f}")
    if when <= now:
        out.append("the post time has passed")
    return out


def build(approved: dict, link: str, seconds: float, size: int, zone: str, now: datetime, wrong: list[str] = ()) -> dict:
    """{platform: {"send": what Metricool would be given, "faults": [...]}}. approved: the proof of the admin's approval. wrong: about the file itself."""
    when = datetime.fromisoformat(approved["post_time"]).astimezone(ZoneInfo(zone))
    out = {}
    for p in approved["platforms"]:
        copy, tags = approved["copy"][p], (approved.get("tags") or {}).get(p) or []
        out[p] = {"send": {"providers": [{"network": p}], "text": text(copy, tags), "media": [link] if link else [], "autoPublish": True, "draft": False,
                           "publicationDate": {"dateTime": f"{when:%Y-%m-%dT%H:%M:%S}", "timezone": zone}, **network(p, copy)},
                  "faults": [*wrong, *faults(p, copy, seconds, size, when, now, tags)]}
    return out


def told(posts: dict, zone: str) -> str:
    """The dry run as the admin reads it. Platforms with the same words are named together."""
    first = next(iter(posts.values()))["send"]
    when = datetime.fromisoformat(first["publicationDate"]["dateTime"])
    lines = [f"Dry run, nothing was posted. This would go out {when:%a %d %b %H:%M} ({zone}):", *first["media"]]
    same: dict = {}
    for p, x in posts.items():
        title = next((v["title"] for v in x["send"].values() if isinstance(v, dict) and "title" in v), "")
        same.setdefault((title, x["send"]["text"]), []).append(p.capitalize())
    for (title, words), names in same.items():
        lines += ["", f"{' and '.join(names)}:", *filter(None, [title, words])]
    bad = [f"{p.capitalize()}: {f}" for p, x in posts.items() for f in x["faults"]]
    return "\n".join([*lines, "", *(["Would not go through:", *bad] if bad else ["Nothing is in the way on any platform."])])


def send(posts: dict, begin, update, brand, folder: Path) -> list[str]:
    """Each platform by itself: a draft, compared with what was approved, then set to publish at its time. One failing never holds another.
    begin and update write down each step in the database first (ADR-0001). A post that may be there already is unclear and is never sent
    again blindly. Returns a line for the admin per platform."""
    out = []
    for p, x in posts.items():
        try:
            begin(p)                                              # refused while posting is off, or when it was sent before
        except (ValueError, metricool.Unclear) as e:              # a failed one that can't be looked up, or that is there after all
            out.append(f"{p.capitalize()}: not sent again. {e}")
            continue
        where = folder / p
        where.mkdir(mode=0o700, parents=True, exist_ok=True)
        made = None
        try:
            made = metricool.draft(x["send"], brand, where)
            if made["differences"]:
                raise metricool.Unclear(f"the draft differs from what was approved in: {', '.join(made['differences'])}. It stays a draft")
            done = metricool.release(x["send"], made["post"], brand, where)
            if done["differences"]:
                raise metricool.Unclear(f"the scheduled post differs from what was approved in: {', '.join(done['differences'])}. Look at it before its time")
        except ValueError as e:                                   # refused, so nothing was made; a draft that was made is there
            update(p, "unclear" if made else "failed", made and str(made["post"]["uuid"]), str(e))
            out.append(f"{p.capitalize()}: not scheduled. {'A draft was made, but ' if made else ''}{e}")
        except metricool.Unclear as e:
            update(p, "unclear", made and str(made["post"]["uuid"]), str(e))
            out.append(f"{p.capitalize()}: check it in Metricool. {e}")
        else:
            update(p, "scheduled", str(done["post"]["uuid"]), None)
            out.append(f"{p.capitalize()}: scheduled")
    return out
