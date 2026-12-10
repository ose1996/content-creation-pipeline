#!/usr/bin/env python3
"""Shared config for every pipeline.

A pipeline is a folder pipelines/<name>/ holding:
  pipeline.json   who the creator is, sign-off, CTA rules, inbox/outbox folder names, and the look:
                  "preset": "tiktok-short-form" (presets/*.json) plus any "theme" overrides
  style-notes.md  plain-language editing rules the auto-editor follows (feedback gets appended here)
  local.env       this machine's settings for the pipeline (DRIVE_ROOT, NOTIFY_CMD…) — never committed
Machine-wide settings live in ./local.env (NODE_BIN, RENDER_BROWSER…) — never committed.
Working files (inbox, transcripts, database, drafts, renders) live in workspace/<name>/ — never committed.

CLI:  python3 engine/common.py shell <name>   → prints shell variables for the watcher
      python3 engine/common.py list           → pipeline names
"""
from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPELINES = ROOT / "pipelines"


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def names() -> list[str]:
    return sorted(p.name for p in PIPELINES.iterdir() if (p / "pipeline.json").exists() and p.name != "example")


def pipeline(name: str) -> dict:
    pdir = PIPELINES / name
    cfg_path = pdir / "pipeline.json"
    if not cfg_path.exists():
        sys.exit(f"no pipeline '{name}' (expected {cfg_path}); copy pipelines/example to start one")
    cfg = json.loads(cfg_path.read_text())
    if cfg.get("preset"):  # presets/<name>.json supplies defaults; the pipeline's own values win
        pre_path = ROOT / "presets" / f"{cfg['preset']}.json"
        if not pre_path.exists():
            sys.exit(f"pipeline '{name}' uses unknown preset '{cfg['preset']}' (expected {pre_path})")
        pre = json.loads(pre_path.read_text())
        pre.pop("description", None)
        theme = {**pre.get("theme", {}), **(cfg.get("theme") or {})}
        cfg = {**pre, **cfg, "theme": theme}
    cfg["name"] = name
    cfg["dir"] = pdir
    cfg["env"] = {**load_env(ROOT / "local.env"), **load_env(pdir / "local.env")}
    ws = ROOT / "workspace" / name
    cfg["inbox"], cfg["data"], cfg["out"] = ws / "inbox", ws / "data", ws / "out"
    for p in (cfg["inbox"], cfg["data"], cfg["out"]):
        p.mkdir(parents=True, exist_ok=True)
    return cfg


def ready_dir(cfg: dict) -> Path | None:
    """The pipeline's Drive ready folder on this Mac (DRIVE_ROOT/<drive.ready>), if it is there."""
    root, ready = cfg["env"].get("DRIVE_ROOT", ""), (cfg.get("drive") or {}).get("ready")
    d = Path(root) / ready if root and ready else None
    return d if d and d.is_dir() else None


def shell(name: str) -> str:
    c = pipeline(name)
    e = c["env"]
    drive = c.get("drive") or {}
    root = e.get("DRIVE_ROOT", "")
    v = {
        "P_NAME": name,
        "P_DISPLAY": c.get("display_name", name),
        "P_INBOX": str(c["inbox"]),
        "P_DATA": str(c["data"]),
        "DRIVE_ROOT": root,
        "DRIVE_IN": f"{root}/{drive['inbox']}" if root and drive.get("inbox") else "",
        "DRIVE_OUT": f"{root}/{drive['ready']}" if root and drive.get("ready") else "",
        "PHOTOS_ALBUM": (c.get("photos") or {}).get("album", "") if e.get("USE_PHOTOS", "0") == "1" else "",
        "NOTIFY_CMD": e.get("NOTIFY_CMD", ""),
    }
    out = [f"{k}={shlex.quote(val)}" for k, val in v.items()]
    if e.get("CLAUDE_CODE_OAUTH_TOKEN"):  # long-lived token from `claude setup-token`, for the headless claude calls
        out.append(f"export CLAUDE_CODE_OAUTH_TOKEN={shlex.quote(e['CLAUDE_CODE_OAUTH_TOKEN'])}")
    return "\n".join(out)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "shell":
        print(shell(sys.argv[2]))
    elif len(sys.argv) >= 2 and sys.argv[1] == "list":
        print("\n".join(names()))
    else:
        sys.exit(__doc__)
