"""One post into Metricool's planner: first a draft, which is never published by itself, checked against what was approved; then, only through
release, that same post set to publish at its time (ADR-0018, ADR-0020). Plain code makes each call (ADR-0030), and what was asked and what
Metricool answered are kept beside the clip. A call that may have gone through but can't be confirmed is Unclear: it is never made again blindly.
"""
from datetime import datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from cards.media import account, media

Unclear = account.Unclear


def _time(info: dict) -> datetime:
    when = info["publicationDate"]
    return datetime.fromisoformat(when["dateTime"]).replace(tzinfo=ZoneInfo(when["timezone"]))


def differences(post: dict, info: dict) -> list[str]:
    """What the server's copy of the post has otherwise than it was asked for."""
    out = [k for k in ("text", "draft", "autoPublish") if post.get(k) != info[k]]
    if {p["network"] for p in post.get("providers") or []} != {p["network"] for p in info["providers"]}:
        out.append("platform")
    if (post.get("publicationDate") or {}).get("dateTime") != info["publicationDate"]["dateTime"]:
        out.append("time")
    if len(post.get("media") or []) != len(info["media"]):
        out.append("video")
    for name, want in ((k, v) for k, v in info.items() if k.endswith("Data")):
        out += [f"{name}.{k}" for k, v in want.items() if (post.get(name) or {}).get(k) != v]
    return out


def _call(tool: str, args: dict, folder: Path, name: str) -> dict:
    """The post as Metricool gave it back. ValueError: nothing was made, or Metricool refused."""
    media.save(folder / f"{name}.asked.json", args)
    got = account.call(tool, args)
    media.save(folder / f"{name}.json", got)
    try:
        post = got.get("data", got)
        post = post[0] if isinstance(post, list) else post
        post["uuid"]
    except (KeyError, TypeError, IndexError, AttributeError):
        raise Unclear(f"Metricool's answer was not understood: {str(got)[:300]}") from None
    return post


def draft(send: dict, brand, folder: Path) -> dict:
    """Makes one draft from what publisher.build gives as "send". Returns {"post", "differences"}."""
    info = {**send, "draft": True, "autoPublish": False}
    post = _call("createScheduledPost", {"blogId": str(brand), "date": _time(info).isoformat(), "info": json.dumps(info, ensure_ascii=False)}, folder, "draft")
    return {"post": post, "differences": differences(post, info)}


def release(send: dict, made: dict, brand, folder: Path) -> dict:
    """Sets a checked draft to publish by itself at its time. made: the draft as the server gave it back. Returns what draft returns."""
    info = {**send, "draft": False, "autoPublish": True, "media": made["media"]}
    post = _call("updateScheduledPost", {"id": str(made["id"]), "uuid": str(made["uuid"]), "blogId": str(brand), "info": json.dumps(info, ensure_ascii=False)},
                 folder, "release")
    return {"post": post, "differences": differences(post, info) + (["uuid"] if str(post["uuid"]) != str(made["uuid"]) else [])}


def look(send: dict, brand) -> dict:
    """Is this post in the planner already, as a draft or scheduled? What was searched and what was found, as post_absent wants it."""
    at, network = _time(send), send["providers"][0]["network"]
    since, until = at - timedelta(days=1), at + timedelta(days=1)
    got = account.call("getScheduledPosts", {"brandId": str(brand), "fromDate": since.isoformat(), "toDate": until.isoformat(),
                                             "timezone": send["publicationDate"]["timezone"], "extendedRange": True})
    posts = got.get("data") if isinstance(got, dict) else None
    if not isinstance(posts, list):
        raise Unclear("Metricool's planner could not be read")
    same = [p for p in posts if network in {x["network"] for x in p.get("providers") or []} and (
        p.get("text") == send["text"] or (p.get("publicationDate") or {}).get("dateTime") == send["publicationDate"]["dateTime"])]
    return {"searched_from": since.isoformat(), "searched_to": until.isoformat(), "posts_seen": len(posts), "matches": len(same)}
