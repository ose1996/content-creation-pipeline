"""Runs the listener, and the Telegram bot, as launchd LaunchAgents: they start at login and come back if they die."""
import os
from pathlib import Path
import plistlib
import subprocess
import time

from cards.db import server
from cards.media import media

ROOT = Path(__file__).resolve().parents[2]


def label(name: str = "listener") -> str:
    base = os.environ.get("CARDS_LABEL") or "com.contentagents.listener"
    return base if name == "listener" else f"{base}.{name}"


def _launchctl(*args) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True)


def _target(name: str = "listener") -> str:
    return f"gui/{os.getuid()}/{label(name)}"


def plist(name: str = "listener") -> dict:
    out = str(server.home() / ("logs/launchd.log" if name == "listener" else f"logs/{name}-launchd.log"))
    return {
        "Label": label(name),
        "ProgramArguments": [str(ROOT / ".venv/bin/python"), "-m", {"listener": "cards.runtime.listener", "telegram": "cards.interfaces.telegram"}[name]],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8",
                                 "PYTHONPATH": str(ROOT), "CARDS_HOME": str(server.home()), "CARDS_PORT": str(server.port()), "CARDS_STUDIO": str(media.STUDIO)},
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 10, "ExitTimeOut": 30,
        "ProcessType": "Interactive",             # "Background" made media work about 7 times slower
        "Umask": 0o077, "StandardOutPath": out, "StandardErrorPath": out,
    }


def loaded(name: str = "listener") -> bool:
    return _launchctl("print", _target(name)).returncode == 0


def start(name: str = "listener") -> None:
    if loaded(name):
        return
    path = Path.home() / "Library/LaunchAgents" / f"{label(name)}.plist"
    path.write_bytes(plistlib.dumps(plist(name)))
    done = _launchctl("bootstrap", f"gui/{os.getuid()}", str(path))
    if done.returncode:
        raise SystemExit(f"launchd would not start the {name}: {done.stderr.strip()}")


def stop(name: str = "listener") -> None:
    """Stops it now and at the next login. Running agents are ended and their work goes back in the queue."""
    _launchctl("bootout", _target(name))
    until = time.monotonic() + 35
    while loaded(name) and time.monotonic() < until:
        time.sleep(0.2)
    if loaded(name):
        raise SystemExit(f"The {name} did not stop")
    (Path.home() / "Library/LaunchAgents" / f"{label(name)}.plist").unlink(missing_ok=True)
