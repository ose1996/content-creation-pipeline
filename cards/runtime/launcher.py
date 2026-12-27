"""How a role becomes a process. The listener knows only this file, so another model could run a role later.

agents.json in the private folder switches things on. A role that is not in it stays off, and its events wait:

  {"max_runs": 3,
   "roles": {"editor": {"seconds": 7200}, "critic": {"seconds": 1800, "command": ["/abs/path", "arg"]},
             "producer": {"seconds": 900, "passes": ["second_look"]}},
   "chores": {"fetch": 600, "results": 86400},
   "tidy": true}

passes: switch on only these of a role's passes (ADR-0010). Without it, all of the role's work is on.

A role without a command runs cards/agent.py. The process gets its run token in CARDS_TOKEN, and nothing else that is secret.
Which model a role uses is kept in the database (cards model), because only the admin changes it.
"""
import json
import os
from pathlib import Path
import sys

from cards.db import server
from cards.media import media
from cards.runtime import chores, procs

ROOT = Path(__file__).resolve().parents[2]
ROLES = ("producer", "editor", "checks", "critic", "publisher", "strategist", "trial")
PASSES = {"producer": ("picture", "words", "match", "review", "second_look"),   # review is the Producer's main run (ADR-0016)
          "strategist": ("platform", "skills")}                                 # skills: what the admin's words change (ADR-0015); platform: ADR-0021
MAIN = ("review", "skills")
DEFAULT = {"producer": ("second_look",)}                        # on when no passes are named: the passes that find are switched on by name


def load() -> dict:
    path = server.home() / "agents.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    roles, limit, chore = cfg.get("roles", {}), cfg.get("max_runs", 1), cfg.get("chores", {})
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("agents.json: max_runs must be 1 or more")
    for name, role in roles.items():
        if name not in ROLES:
            raise ValueError(f'agents.json: there is no role "{name}"')
        passes = role.get("passes")
        if passes is not None and (not passes or not set(passes) <= set(PASSES.get(name, ()))):
            raise ValueError(f"agents.json: the {name}'s passes are {', '.join(PASSES.get(name, ())) or 'none'}")
        if "command" in role and not (role["command"] and os.path.isabs(role["command"][0])):
            raise ValueError(f"agents.json: {name} needs a command with an absolute path")
        if not isinstance(role.get("seconds"), int) or role["seconds"] < 1:
            raise ValueError(f"agents.json: {name} needs a time limit in seconds")
    for name, every in chore.items():
        if name not in chores.NAMES or not isinstance(every, int) or every < 60:
            raise ValueError(f"agents.json: chores are {', '.join(chores.NAMES)}, each with 60 seconds or more between runs")
    if not isinstance(cfg.get("tidy", False), bool):
        raise ValueError("agents.json: tidy is true or false")
    return {"max_runs": limit, "roles": roles, "chores": chore, "tidy": cfg.get("tidy", False)}


def switches(roles: dict) -> dict:
    """What the database is told is on, with its time limit: a role and all its passes, or only the passes named for it."""
    on = {}
    for name, role in roles.items():
        for p in role["passes"] if "passes" in role else [None, *DEFAULT.get(name, ())]:
            on[f"{name}.{p}" if p and p not in MAIN else name] = role["seconds"]
    return on


def _env(name) -> dict:
    return {"PATH": f"{ROOT / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "PYTHONPATH": str(ROOT),
            "CARDS_HOME": str(server.home()), "CARDS_PORT": str(server.port()), "CARDS_STUDIO": str(media.STUDIO),
            procs.TAG: procs.tag(server.home(), name),
            **{k: os.environ[k] for k in ("CARDS_CLAUDE", "CARDS_RCLONE", "CARDS_DISK_WAIT", "CARDS_FFMPEG") if k in os.environ}}


def build(role: dict, job: dict, report: Path) -> tuple[list, dict]:
    return (role.get("command") or [sys.executable, "-m", "cards.agents.agent"],
            {**_env(job["run"]), "CARDS_TOKEN": job["token"], "CARDS_REPORT": str(report)})


def chore(name: str) -> tuple[list, dict]:
    return [sys.executable, "-m", "cards.runtime.chores", name], _env(name)
