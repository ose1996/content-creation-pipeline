"""Finding and stopping everything a run started, also helpers that detached themselves or outlived the listener.

A run's processes are known in two ways, because neither is enough alone:
  the tag      CARDS_RUN=<home>.<run> in the environment, which children inherit. macOS hides the environment of its own
               programs (/bin/sh, /bin/sleep), so those cannot be found this way.
  the record   every descendant seen while the run was going, by process number and start time, saved in runs/<run>.json.
Only processes found one of these ways are ever stopped. What can still slip through: one of Apple's own programs that
detaches, and whose parent ends, between two looks (about 2 seconds).
"""
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

TAG = "CARDS_RUN"


def tag(home: Path, name) -> str:
    """The home folder is part of it, so the live system and a test copy never touch each other's processes."""
    return f"{hashlib.sha256(str(Path(home).resolve()).encode()).hexdigest()[:10]}.{name}"


def table() -> dict:
    """{pid: {parent, started, tag}} for every running process. A tag counts only in the environment, not in arguments."""
    def ps(*args):
        out = subprocess.run(["/bin/ps", "-axww", *args, "-o", "pid=,ppid=,stat=,lstart=,command="], capture_output=True, text=True,
                             errors="replace", env={"PATH": "/bin", "LC_ALL": "C"}).stdout
        for line in out.splitlines():
            m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(\w+\s+\w+\s+\d+\s+[\d:]+\s+\d+)\s?(.*)", line)
            if m and not m[3].startswith("Z"):
                yield int(m[1]), int(m[2]), " ".join(m[4].split()), m[5]
    plain = {(pid, started): command for pid, _, started, command in ps()}
    out = {}
    for pid, parent, started, command in ps("-E"):
        args = plain.get((pid, started))
        found = re.search(rf"(?:^|\s){TAG}=(\S+)", command[len(args):]) if args is not None and command.startswith(args) else None
        out[pid] = {"parent": parent, "started": started, "tag": found and found[1]}
    return out


def started_at(pid: int) -> str:
    out = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, env={"LC_ALL": "C"}).stdout
    return " ".join(out.split())


class Record:
    """What one run has started so far."""

    def __init__(self, path: Path, mark: str, pid: int | None = None, seen: dict | None = None):
        self.path, self.mark, self.pid = path, mark, pid
        self.seen = seen or {}               # {pid: start time}
        if pid and not self.seen:
            self.seen[pid] = started_at(pid)
        self.save()

    @classmethod
    def load(cls, path: Path):
        j = json.loads(path.read_text())
        return cls(path, j["tag"], j["pid"], {int(p): s for p, s in j["seen"].items()})

    def save(self) -> None:
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps({"tag": self.mark, "pid": self.pid, "seen": self.seen}))
        part.replace(self.path)

    def look(self, now: dict) -> dict:
        """Add new descendants, then return {pid: start time} of what is still running."""
        size = len(self.seen)
        for pid, p in now.items():
            if p["tag"] == self.mark:
                self.seen[pid] = p["started"]
        more = True
        while more:
            more = False
            for pid, p in now.items():
                parent = now.get(p["parent"])
                if pid not in self.seen and parent and self.seen.get(p["parent"]) == parent["started"]:
                    self.seen[pid] = p["started"]
                    more = True
        if len(self.seen) != size:
            self.save()
        return {pid: s for pid, s in self.seen.items() if pid in now and now[pid]["started"] == s}


def stop(who: dict, grace: float = 5) -> dict:
    """End these processes ({pid: start time}), politely first. Returns the ones that are still there."""
    def left():
        now = table()
        return {pid: s for pid, s in who.items() if pid in now and now[pid]["started"] == s and pid != os.getpid()}
    still = left()
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 3)):
        for pid in still:
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        until = time.monotonic() + wait
        while still and time.monotonic() < until:
            time.sleep(0.1)
            still = left()
        if not still:
            break
    return still


def tagged(home: Path, keep=()) -> dict:
    """Processes with this home's tag that belong to no run in keep: {pid: start time}."""
    ours, keep = tag(home, ""), {tag(home, k) for k in keep}
    return {pid: p["started"] for pid, p in table().items() if p["tag"] and p["tag"].startswith(ours) and p["tag"] not in keep}
