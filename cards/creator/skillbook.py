"""The skills the Strategist may change, and writing a change the admin accepted (ADR-0015).

Changeable: each role's private skills (profile.json "skills"), the pack's notes for a role, and the post times (ADR-0018). The roles' own prompts in agents/
belong to the engine and change only through code review. Every version that is replaced is kept, under versions/<hash>.md beside
the file, so a change can always be rolled back.
"""
import hashlib
import re
from pathlib import Path

from cards.creator import pack, profile, slots
from cards.db import server

ROLES = ("producer", "editor", "critic", "labeler")


def editable() -> dict[str, dict]:
    """{name: {"path": Path, "roles": [...]}} as profile.skills names them."""
    out: dict[str, dict] = {}
    for role in sorted(set(ROLES) | set(profile.load()["skills"])):
        found = [pack.notes(role)] if pack.notes(role) else []
        for f in profile.load()["skills"].get(role, []):
            path = server.home() / f
            found.append((path.parent.name if path.name == "SKILL.md" else path.stem, path))
        for name, path in found:
            out.setdefault(name, {"path": Path(path), "roles": []})["roles"].append(role)
    if slots.path().exists():
        out[slots.NAME] = {"path": slots.path(), "roles": ["publisher"]}
    return out


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:10]


def label(text: str) -> str:
    """The version as the skill says it, and its hash: "0.3 1a2b3c4d5e"."""
    v = re.search(r"^\s*version:\s*[\"']?([\w.]+)", text, re.M)
    return f"{v[1] if v else '-'} {digest(text)}"


def changed(text: str, old: str, new: str) -> str:
    """The text with old replaced by new. old must be there exactly once; an empty old adds new at the end."""
    if not old:
        return text.rstrip("\n") + "\n\n" + new.strip("\n") + "\n"
    if text.count(old) != 1:
        raise ValueError("the old wording must appear exactly once in the skill" if old not in text else
                         "the old wording appears more than once: quote more of it")
    return text.replace(old, new)


def _bump(text: str) -> str:
    """A higher minor version in the front matter, if it has one."""
    def up(m):
        major, _, minor = m[2].partition(".")
        return f"{m[1]}{major}.{int(minor or 0) + 1}" if (minor or "0").isdigit() and major.isdigit() else m[0]
    return re.sub(r"^(\s*version:\s*[\"']?)([\d.]+)", up, text, count=1, flags=re.M)


def _keep(path: Path, text: str) -> None:
    kept = path.parent / "versions" / f"{digest(text)}.md"
    kept.parent.mkdir(mode=0o700, exist_ok=True)
    if not kept.exists():
        kept.write_text(text)


def apply(p: dict) -> tuple[str, str]:
    """Write an accepted proposal. Returns the labels before and after."""
    path = editable()[p["skill"]]["path"]
    before = path.read_text()
    if p["skill"] == slots.NAME:
        slots.read(changed(before, p["old_text"], p["new_text"]))
    after = _bump(changed(before, p["old_text"], p["new_text"]))
    _keep(path, before)
    path.write_text(after)
    return label(before), label(after)


def restore(p: dict) -> tuple[str, str]:
    """Put back the version from before an applied proposal. Returns the labels before and after."""
    path = editable()[p["skill"]]["path"]
    now = path.read_text()
    old = (path.parent / "versions" / f"{p['version_before'].split()[-1]}.md").read_text()
    _keep(path, now)
    path.write_text(old)
    return label(now), label(old)
