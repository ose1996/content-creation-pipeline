"""A daily snapshot of every post's numbers, read from Metricool by plain code (ADR-0030). Only the brand number, dates and metric names
are sent. Numbers are running totals; one that is missing stays missing, it is not zero.
"""
from datetime import datetime, timedelta, timezone
import json
from zoneinfo import ZoneInfo

from cards.creator import profile
from cards.media import account

POSTS = {
    "tiktok": {"TKPO02": "posted_at", "TKPO03": "url", "TKPO05": "caption", "TKPO06": "duration_s", "TKPO07": "views", "TKPO08": "likes",
               "TKPO09": "comments", "TKPO10": "shares", "TKPO11": "reach", "TKPO13": "watched_whole_rate", "TKPO14": "watched_s", "TKPO23": "saves"},
    "youtube": {"YTVP02": "posted_at", "YTVP05": "url", "YTVP17": "title", "YTVP06": "views", "YTVP07": "watched_min", "YTVP08": "average_watch_s",
                "YTVP09": "likes", "YTVP11": "comments", "YTVP12": "shares"},
    "instagram": {"IGRE02": "posted_at", "IGRE06": "url", "IGRE03": "caption", "IGRE26": "duration_s", "IGRE23": "views", "IGRE10": "likes",
                  "IGRE07": "comments", "IGRE21": "shares", "IGRE12": "saves", "IGRE11": "reach", "IGRE24": "average_watch_s", "IGRE30": "skipped_3s_percent"},
    "facebook": {"FBRE02": "posted_at", "FBRE06": "url", "FBRE05": "caption", "FBRE10": "views", "FBRE08": "likes", "FBRE11": "reach",
                 "FBRE12": "watched_s", "FBRE13": "average_watch_s"},
}
ACCOUNT = {"tiktok": {"TKEV07": "followers", "TKEV16": "gained", "TKEV17": "lost"}, "youtube": {"YTEV01": "followers", "YTEV05": "gained", "YTEV06": "lost"},
           "instagram": {"IGEV01": "followers", "IGEV43": "gained", "IGEV44": "lost"}, "facebook": {"FBEV17": "followers", "FBEV47": "gained", "FBEV48": "lost"}}
FACTS = ("posted_at", "url", "title", "caption", "duration_s")


def calls(cfg: dict, now: datetime) -> dict:
    """{name: arguments} of every read."""
    zone = ZoneInfo(cfg.get("timezone", "UTC"))
    now = now.astimezone(zone)

    def args(start: datetime, metrics) -> dict:
        return {"brandId": str(cfg["brand"]), "from": start.isoformat(timespec="seconds"),
                "to": now.replace(hour=23, minute=59, second=59, microsecond=0).isoformat(timespec="seconds"), "metrics": list(metrics)}
    since = datetime.fromisoformat(cfg.get("since", f"{now.year - 1}-01-01")).replace(tzinfo=zone)
    week = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    return {**{p: args(since, m) for p, m in POSTS.items()}, "account": args(week, [i for m in ACCOUNT.values() for i in m])}


def table(name: str, got: dict) -> list:
    """One answer as rows of {metric: value}. Anything incomplete is an error."""
    rows, at = [], 0
    try:
        for h in got["headers"]:
            rows += [dict(zip(h["columns"], row)) for row in got["rows"][at:at + h["rowCount"]]]
            at += h["rowCount"]
        whole = at == len(got["rows"])
    except (KeyError, TypeError):
        whole = False
    if not whole:
        raise ValueError(f"the {name} answer was not complete")
    return rows


def number(value):
    try:
        return None if value is None else float(value)
    except ValueError:
        return None


def posts(platform: str, rows: list) -> list:
    """Metricool gives the times in UTC, whatever zone was asked for: the ids of TikTok and Instagram posts hold the real time (ADR-0036)."""
    out = []
    for row in rows:
        x = {name: row.get(metric) for metric, name in POSTS[platform].items()}
        if not x["url"]:
            continue
        when = datetime.strptime(x["posted_at"], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat() if x["posted_at"] else None
        out.append({"url": x["url"], "title": x.get("title"), "caption": x.get("caption"), "posted_at": when, "duration_s": number(x.get("duration_s")),
                    "numbers": {k: number(v) for k, v in x.items() if k not in FACTS and number(v) is not None}})
    return out


def followers(platform: str, rows: list) -> dict | None:
    """The newest value of each number: the platforms report some of them a day late."""
    out = {}
    for row in sorted((r for r in rows if r.get("evdate")), key=lambda r: r["evdate"]):
        for metric, name in ACCOUNT[platform].items():
            if number(row.get(metric)) is not None:
                out[name], out[f"{name}_on"] = number(row[metric]), row["evdate"]
    return out or None


def snapshot(con) -> str:
    cfg = profile.load()["metricool"]
    if not cfg.get("brand"):
        raise ValueError("profile.json has no Metricool brand")
    try:
        read = {name: table(name, account.call("getAnalyticsDataByMetrics", args)) for name, args in calls(cfg, datetime.now().astimezone()).items()}
    except account.Unclear as e:                                  # reading changes nothing, so it is only tried again later
        raise ValueError(str(e)) from None
    told = []
    for platform in POSTS:
        rows = posts(platform, read[platform])
        about = followers(platform, read["account"])
        con.execute("select save_results(%s, %s::jsonb, %s::jsonb)", [platform, json.dumps(rows), about and json.dumps(about)])
        told.append(f"{platform} {len(rows)}")
    if (live := con.execute("select confirm_posts()").fetchone()[0]):
        told.append(f"{live} post(s) seen live")
    return ", ".join(told)
