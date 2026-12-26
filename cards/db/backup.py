"""Backups of what cannot be made again: the database, the brief, rules, skills and settings. Never passwords or footage.

  backups/<day-time>/cards.dump     the database
  backups/<day-time>/private.tar.gz profile, post times, agents.json, plan, rules, skills, the creator pack, and the edit and verdict of every clip
Restoring goes into an empty folder, so it can never overwrite a working system.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

from cards.creator import pack
from cards.db import server

KEEP = 14
PRIVATE = ("profile.json", "posting.json", "versions", "agents.json", "plan.md", "plan-gaps.md", "HANDOFF.md", "rules", "skills", "share")


def _pg(tool: str, *args) -> None:
    env = {**server._env(), "PGPASSWORD": server.passwords()["postgres"]}
    p = subprocess.run([str(server.BIN / tool), "-h", str(server.home()), "-p", str(server.port()), "-U", "postgres", *args], env=env,
                       capture_output=True, text=True)
    if p.returncode:
        raise ValueError(f"{tool} failed: {p.stderr.strip()[-300:]}")


def dump(into: Path) -> None:
    """The database and the private files, into a folder that exists and is empty. A trial makes its copy from this too."""
    home = server.home()
    _pg("pg_dump", "-Fc", "-d", "cards", "-f", str(into / "cards.dump"))
    with tarfile.open(into / "private.tar.gz", "w:gz") as tar:
        some = [home / n for n in PRIVATE if (home / n).exists()]
        if (f := pack.folder()) != pack.EXAMPLE and f.is_dir() and f.is_relative_to(home):     # ADR-0009
            some.append(f)
        some += [f for n in ("edit", "card", "submit", "verdict", "checks") for f in (home / "clips").glob(f"card*/v*/{n}.json")]
        for f in some:
            tar.add(f, f.relative_to(home))
    for f in into.iterdir():
        f.chmod(0o600)


def make() -> str:
    folder = server.home() / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    name = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    part = folder / f".{name}.part"
    part.mkdir(mode=0o700)
    try:
        dump(part)
        part.rename(folder / name)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    for old in sorted(d for d in folder.iterdir() if d.is_dir() and d.name[0].isdigit())[:-KEEP]:
        shutil.rmtree(old)
    size = sum(f.stat().st_size for f in (folder / name).iterdir())
    return f"{name}, {size / 1e6:.1f} MB"


def restore(backup: Path) -> dict:
    """Into CARDS_HOME, which must not exist yet or be empty. Returns how many rows each main table has."""
    home = server.home()
    if home.exists() and any(home.iterdir()):
        raise SystemExit(f"{home} is not empty. Set CARDS_HOME to a new folder; nothing was changed")
    if not (backup / "cards.dump").exists():
        raise SystemExit(f"{backup} is not a backup")
    server.create()
    with tarfile.open(backup / "private.tar.gz") as tar:
        tar.extractall(home, filter="data")
    server.start()
    server.roles()
    _pg("pg_restore", "-d", "cards", "--exit-on-error", str(backup / "cards.dump"))
    with server.connect("postgres") as con:
        # Runs that were going when the backup was made are gone; the listener puts their work back when it starts.
        # A backup from before an update has fewer tables; cards setup brings it up to date.
        return {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ("briefs", "sources", "cards", "punches", "published", "lines")
                if con.execute("select to_regclass(%s)", [t]).fetchone()[0]}
