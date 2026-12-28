"""The creator pack (ADR-0009): what the engine's general ideas mean for this creator. A folder with pack.json and a notes file for
each agent that wants one, chosen by "pack" in profile.json (a folder in the private home); without it, packs/example.

pack.json
  kinds        {"name": {"about": "what the Labeler looks for", "views": ["front", ...], "keep": true, "dated": true}}: footage
               kinds. "other" is always there. views: the Labeler says which one each stretch is. keep: its Mac copy is never removed.
               dated: its day matters, so without the camera's date it has none until the admin gives it.
  opener       {"kind", "days", "seconds": [least, most], "face_first", "film_more"}: footage a type opens on, filmed in the last
               days; film_more is what the admin is told when there is none
  topics       {"name": {"words": regex, "amounts": regex, "kinds": [...], "voiceover": true, "away_from": [...], "facts": "what is listed", "plain": [...]}}:
               a subject only talked about over these footage kinds, in a voiceover, or in a video where none of the away_from kinds was
               seen (ADR-0026), found by its words. With facts, every one said
               or shown is listed for the admin to confirm; plain words, such as the topic's own name, need no listing.
  comparison   {"type", "kind", "days", "measurements": [{"name", "unit", "say": [...], "least", "most", "needed"}],
               "inset": {"words": regex, "about"}}: two shots of one kind at least days apart, labelled with their day and the
               measurements known for it. inset: any other clip shows the two side by side when these words are said (ADR-0026)
  kinds        {"name": {"about", "views", "keep", "dated", "latest", "varied"}}: footage. latest: clips always show what was filmed last, and may
               repeat it. varied: a clip shows one that was used least, and never one another clip is being made with (ADR-0032)
  show         [{"kinds": [...], "about", "words": regex, "plan": name, "asked": regex, "judge"}]: a clip in which these words are said also shows
               footage of each kind (ADR-0026). With plan instead, one whose plan has that field, because it takes judgment to see it;
               asked: words in the admin's note on a redo that say the same (ADR-0027). judge: what the Editor is asked
               when nobody said so before, for every edit (ADR-0031)
  types        {"name": {"about", "opener": "always" | "may" | "subject" | "never", "topic", "retired"}}: video types
"""
from functools import cache
import json
from pathlib import Path
import re

from cards.db import server

EXAMPLE = Path(__file__).parents[2] / "packs" / "example"
OPENS = ("always", "may", "subject", "never")


def folder() -> Path:
    f = server.home() / "profile.json"
    name = json.loads(f.read_text()).get("pack") if f.exists() else None
    return server.home() / name if name else EXAMPLE


@cache
def _read(path: Path, stamp: float) -> dict:
    p = json.loads((path / "pack.json").read_text())
    p.setdefault("kinds", {}).setdefault("other", {"about": "anything else worth keeping"})
    for k in ("topics", "types"):
        p.setdefault(k, {})
    for name, t in p["types"].items():
        t.setdefault("opener", "never")
        if t["opener"] not in OPENS:
            raise ValueError(f"pack: type {name}: opener is one of {', '.join(OPENS)}")
        if t.get("topic") and t["topic"] not in p["topics"]:
            raise ValueError(f"pack: type {name}: there is no topic {t['topic']}")
        if t["opener"] in ("always", "may", "subject") and not p.get("opener"):
            raise ValueError(f"pack: type {name} opens on footage, but the pack has no opener")
    for what in ("opener", "comparison"):
        if p.get(what) and p[what]["kind"] not in p["kinds"]:
            raise ValueError(f"pack: {what}: there is no footage kind {p[what]['kind']}")
    if p.get("comparison") and p["comparison"]["type"] not in p["types"]:
        raise ValueError(f"pack: comparison: there is no type {p['comparison']['type']}")
    for x in p.setdefault("show", []):
        if not set(x["kinds"]) <= set(p["kinds"]) or not (x.get("words") or x.get("plan") and x.get("judge")):
            raise ValueError("pack: show: kinds must be footage kinds, with words, or plan and judge, to say when")
        x["found"], x["in_note"] = (re.compile(x[k], re.I) if x.get(k) else None for k in ("words", "asked"))
    if (p.get("comparison") or {}).get("inset"):
        p["comparison"]["inset"]["found"] = re.compile(p["comparison"]["inset"]["words"], re.I)
    for name, t in p["topics"].items():
        t["found"] = re.compile(t["words"], re.I)
        t["counted"] = re.compile(t["amounts"], re.I) if t.get("amounts") else None
        if not {*t.get("kinds", []), *t.get("away_from", [])} <= set(p["kinds"]):
            raise ValueError(f"pack: topic {name}: kinds and away_from must be footage kinds")
    return p


def load() -> dict:
    path = folder()
    return _read(path, (path / "pack.json").stat().st_mtime)


def notes(role: str) -> tuple[str, Path] | None:
    f = folder() / f"{role}.md"
    return (f"pack-{role}", f) if f.exists() else None


def opener() -> dict | None:
    return load().get("opener")


def comparison() -> dict | None:
    return load().get("comparison")


def inset() -> dict | None:
    return (comparison() or {}).get("inset")


def show() -> list[dict]:
    return load()["show"]


def topic_of(type_name: str) -> dict | None:
    p = load()
    t = p["types"].get(type_name, {}).get("topic")
    return {"name": t, **p["topics"][t]} if t else None


def topics() -> list[dict]:
    return [{"name": n, **t} for n, t in load()["topics"].items()]


def sync(con) -> None:
    """Footage kinds, topics, video types and the opener in the database, as the pack says. A kind or type still in use is kept
    and marked retired, so old footage and cards keep their rows."""
    p = load()
    if folder() == EXAMPLE:                                       # the example stands in only where nothing real is yet
        used = con.execute("""select distinct kind from cards.footage where not (kind = any(%s)) union
                              select distinct type from cards.cards where not (type = any(%s))""", [list(p["kinds"]), list(p["types"])]).fetchall()
        if used:
            raise SystemExit(f"This database has footage or cards of {', '.join(sorted(r[0] for r in used))}, which the example pack doesn't "
                             "know. Put this creator's pack in the data folder and name it in profile.json (\"pack\") first. Nothing changed.")
    with con.transaction():
        for name, k in p["kinds"].items():
            con.execute("""insert into cards.footage_kinds (name, about, views, keep, dated, retired) values (%s, %s, %s, %s, %s, false)
                           on conflict (name) do update set about = excluded.about, views = excluded.views, keep = excluded.keep,
                                                            dated = excluded.dated, retired = false""",
                        [name, k.get("about", ""), k.get("views"), bool(k.get("keep")), bool(k.get("dated"))])
        con.execute("update cards.footage_kinds set retired = true where not (name = any(%s))", [list(p["kinds"])])
        for name, t in p["topics"].items():
            con.execute("""insert into cards.topics (name, kinds, voiceover, away_from) values (%s, %s, %s, %s)
                           on conflict (name) do update set kinds = excluded.kinds, voiceover = excluded.voiceover,
                                                            away_from = excluded.away_from""",
                        [name, t.get("kinds", []), bool(t.get("voiceover")), t.get("away_from", [])])
        for name, t in p["types"].items():
            con.execute("""insert into cards.video_types (name, about, opener, topic, retired) values (%s, %s, %s, %s, %s)
                           on conflict (name) do update set about = excluded.about, opener = excluded.opener, topic = excluded.topic,
                                                            retired = excluded.retired""",
                        [name, t["about"], t["opener"], t.get("topic"), bool(t.get("retired"))])
        con.execute("update cards.video_types set retired = true where not (name = any(%s))", [list(p["types"])])
        con.execute("""delete from cards.topics t where not (name = any(%s))
                         and not exists (select 1 from cards.video_types v where v.topic = t.name)""", [list(p["topics"])])
        o = p.get("opener") or {}
        con.execute("update cards.settings set opener_kind = %s, opener_days = %s, opener_missing = %s",
                    [o.get("kind"), o.get("days", 7), o.get("film_more", "There is no recent footage to open on")])


def kinds_that_are(what: str) -> set[str]:
    """The footage kinds marked latest or varied."""
    return {name for name, k in load()["kinds"].items() if k.get(what)}
