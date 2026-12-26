"""Backups of what cannot be made again: the database, the brief, rules, skills and settings. Never passwords or footage.

  backups/<day-time>/cards.dump     the database
  backups/<day-time>/private.tar.gz profile, agents.json, plan, rules, skills, and the edit and verdict of every clip
Restoring goes into an empty folder, so it can never overwrite a working system.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

from . import server

KEEP = 14
PRIVATE = ("profile.json", "agents.json", "plan.md", "plan-gaps.md", "HANDOFF.md", "rules", "skills", "share")


def _pg(tool: str, *args) -> None:
    env = {**server._env(), "PGPASSWORD": server.passwords()["postgres"]}
    p = subprocess.run([str(server.BIN / tool), "-h", str(server.home()), "-p", str(server.port()), "-U", "postgres", *args], env=env,
                       capture_output=True, text=True)
    if p.returncode:
        raise ValueError(f"{tool} failed: {p.stderr.strip()[-300:]}")


def make() -> str:
    home, folder = server.home(), server.home() / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    name = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    part = folder / f".{name}.part"
    part.mkdir(mode=0o700)
    try:
        _pg("pg_dump", "-Fc", "-d", "cards", "-f", str(part / "cards.dump"))
        with tarfile.open(part / "private.tar.gz", "w:gz") as tar:
            some = [home / n for n in PRIVATE if (home / n).exists()]
            some += [f for n in ("edit", "card", "submit", "verdict", "checks") for f in (home / "clips").glob(f"card*/v*/{n}.json")]
            for f in some:
                tar.add(f, f.relative_to(home))
        for f in part.iterdir():
            f.chmod(0o600)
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
    schema = subprocess.run([str(server.BIN / "pg_restore"), "-s", "-f", "-", str(backup / "cards.dump")], env=server._env(),
                            capture_output=True, text=True, check=True).stdout
    server.roles(renamed={new for new, (old, _) in server.RENAMED.items() if f" {old};" not in schema and f" {old}," not in schema})
    _pg("pg_restore", "-d", "cards", "--exit-on-error", str(backup / "cards.dump"))
    with server.connect("postgres") as con:
        # Runs that were going when the backup was made are gone; the listener puts their work back when it starts.
        # A backup from before an update has fewer tables; cards setup brings it up to date.
        return {t: con.execute(f"select count(*) from {t}").fetchone()[0] for t in ("briefs", "sources", "cards", "punches", "published", "lines")
                if con.execute("select to_regclass(%s)", [t]).fetchone()[0]}
