"""What belongs to this creator, not to the engine: profile.json in the private folder. Every setting is optional.

  creator            the name agents use
  pack               the creator pack's folder in the private home (ADR-0009); without it, packs/example
  skills             {"editor": ["skills/edit-clips/SKILL.md", ...]}: instructions added to a role, from the private folder
  hashtags           {"allowed": [...], "most": {"tiktok": 3, ...}}
  copy_from          {"facebook": "instagram"}: a platform that gets another one's copy
  drive              {"remote": "name", "folders": [{"path": "Lives", "kind": "live"}, ...]}
  live               {"question": "Answering a viewer's question"}: the subheader when a viewer asked. With this set, the
                     captions of a clip with a live's voice also say that they go live
  metricool          {"brand": 123, "timezone": "America/New_York", "since": "2026-01-01"}
  telegram           {"clips_folder": "Clips for review"}: the Drive folder, on the drive remote, that finished clips are linked from
"""
import json
import re

from cards.creator import pack
from cards.db import server
from cards.media import media

PLATFORMS = ("tiktok", "youtube", "instagram", "facebook")


def load() -> dict:
    f = server.home() / "profile.json"
    p = json.loads(f.read_text()) if f.exists() else {}
    return {"creator": "the creator", "skills": {}, "copy_from": {}, "hashtags": {}, "live": {}, "drive": {}, "metricool": {}, **p}


def skills(role: str) -> list[tuple[str, str, str]]:
    """(name, "name version hash", text) of the role's own prompt, the pack's notes for it (ADR-0009) and each private skill."""
    files = [(role, media.ROOT / "agents" / f"{role}.md"), *filter(None, [pack.notes(role)])]
    for f in load()["skills"].get(role, []):
        path = server.home() / f
        files.append((path.parent.name if path.name == "SKILL.md" else path.stem, path))
    out = []
    for name, path in files:
        text = path.read_text()
        version = re.search(r"^\s*version:\s*[\"']?([\w.]+)", text, re.M)
        out.append((name, f"{name} {version[1] if version else '-'} {media.hashlib.sha256(text.encode()).hexdigest()[:10]}", text))
    return out


def complete(copy: dict) -> dict:
    """Add the platforms that take another one's copy."""
    return {**{platform: copy[other] for platform, other in load()["copy_from"].items() if other in copy}, **copy}


def copy_faults(copy: dict) -> list[str]:
    tags = load()["hashtags"]
    allowed, most, out = tags.get("allowed"), tags.get("most", {}), []
    for platform, c in copy.items():
        n = len(c["hashtags"])
        if platform in most and n > most[platform]:
            out.append(f"{platform}: {n} hashtags, at most {most[platform]}")
        out += [f"{platform}: {t} is not on the list" for t in c["hashtags"] if allowed and t not in allowed]
    return out + [f"{p} is missing" for p in PLATFORMS if p not in copy]
