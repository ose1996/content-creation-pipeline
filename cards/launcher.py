"""How a role becomes a process. The listener knows only this file, so another model could run a role later.

agents.json in the private folder switches roles on. A role that is not in it stays off, and its events wait:

  {"max_runs": 1, "roles": {"critic": {"command": ["/abs/path", "arg"], "seconds": 1800}}}

The process gets its run token in CARDS_TOKEN, and nothing else that is secret.
"""
import json
import os
from pathlib import Path

from . import server

ROOT = Path(__file__).resolve().parents[1]
ROLES = ("producer", "editor", "checks", "critic", "publisher")


def load() -> dict:
    path = server.home() / "agents.json"
    cfg = json.loads(path.read_text()) if path.exists() else {}
    roles, limit = cfg.get("roles", {}), cfg.get("max_runs", 1)
    if not isinstance(limit, int) or limit < 1:
        raise ValueError("agents.json: max_runs must be 1 or more")
    for name, role in roles.items():
        if name not in ROLES:
            raise ValueError(f'agents.json: there is no role "{name}"')
        if not role.get("command") or not os.path.isabs(role["command"][0]):
            raise ValueError(f"agents.json: {name} needs a command with an absolute path")
        if not isinstance(role.get("seconds"), int) or role["seconds"] < 1:
            raise ValueError(f"agents.json: {name} needs a time limit in seconds")
    return {"max_runs": limit, "roles": roles}


def build(role: dict, job: dict) -> tuple[list, dict]:
    env = {"PATH": f"{ROOT / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8",
           "CARDS_HOME": str(server.home()), "CARDS_PORT": str(server.port()), "CARDS_TOKEN": job["token"]}
    return role["command"], env
