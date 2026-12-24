"""The listener: waits for events, starts one agent per event, and makes sure every run ends. There is no AI in it.

The database decides what needs doing and keeps the queue; a notification is only a wake-up. Everything outstanding is
looked at on start, after a reconnect and every 30 seconds.
"""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import psycopg

from . import launcher, server

SWEEP = 30          # seconds between looks at the queue when nothing wakes us
GRACE = 5           # seconds between asking a process group to stop and killing it
KEEP_LOGS = 300     # run logs kept
LOCK = 727401       # one listener per database
log = logging.getLogger("cards")


def started_at(pid: int) -> str:
    """When this process began, which tells it apart from a later one with the same number."""
    return subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


def signal_group(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):  # macOS says "not permitted" when only a zombie is left
        return False


def end_group(pgid: int, grace: float = GRACE) -> None:
    """Stop a whole process group. The leader must not have been reaped yet, so the number cannot have been reused."""
    if not signal_group(pgid, signal.SIGTERM):
        return
    until = time.monotonic() + grace
    while time.monotonic() < until and signal_group(pgid, 0):
        time.sleep(0.05)
    signal_group(pgid, signal.SIGKILL)


class Listener:
    def __init__(self):
        self.cfg = launcher.load()
        self.agents = {n: r["seconds"] for n, r in self.cfg["roles"].items()}
        self.jobs = {}           # run id -> {proc, job, deadline, log}
        self.stopping = False
        self.con = self.ears = None
        self.runs = server.home() / "runs"            # who is running, for the listener after a crash
        self.logs = server.home() / "logs" / "runs"
        for d in (self.runs, self.logs):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)

    # ------------------------------------------------------------ connection

    def open(self) -> None:
        self.close()
        server.start()
        self.con = server.connect("cards_listener")
        self.ears = server.connect("cards_listener")
        if not self.ears.execute("select pg_try_advisory_lock(%s)", [LOCK]).fetchone()[0]:
            self.close()
            raise RuntimeError("Another listener is already running")
        self.ears.execute("listen cards")
        if not self.jobs:
            self.recover()

    def close(self) -> None:
        for c in (self.con, self.ears):
            if c is not None:
                c.close()
        self.con = self.ears = None

    def recover(self) -> None:
        """Stop agents that outlived a crashed listener, then put their work back in the queue."""
        for f in self.runs.glob("*.json"):
            try:
                was = json.loads(f.read_text())
                if was["started"] and started_at(was["pid"]) == was["started"]:
                    log.warning("run %s was still going without a listener; stopping it", f.stem)
                    end_group(was["pid"])
            except (ValueError, KeyError):
                log.warning("unreadable run file %s", f.name)
            f.unlink()
        n = self.con.execute("select recover()").fetchone()[0]
        if n:
            log.info("put back %s interrupted run(s)", n)

    # ------------------------------------------------------------ work

    def step(self) -> None:
        """Close finished runs, start waiting ones."""
        self.reap()
        while not self.stopping and len(self.jobs) < self.cfg["max_runs"]:
            job = self.con.execute("select start_next_job(%s)", [psycopg.types.json.Jsonb(self.agents)]).fetchone()[0]
            if job is None:
                break
            self.launch(job)
        self.con.execute("select beat(%s)", [os.getpid()])

    def launch(self, job: dict) -> None:
        run = job["run"]
        path = self.logs / f"{run}-{job['agent']}.log"
        what = f"card #{job['card']} v{job['version']}" if job["card"] else f"source {job['source']}"
        try:
            argv, env = launcher.build(self.cfg["roles"][job["agent"]], job)
            fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as out:
                proc = subprocess.Popen(argv, env=env, cwd=launcher.ROOT, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            log.error("run %s: %s did not start: %s", run, job["agent"], e)
            self.finish(run, "crashed", f"it could not start ({e.strerror})", path)
            return
        (self.runs / f"{run}.json").write_text(json.dumps({"pid": proc.pid, "started": started_at(proc.pid)}))
        # The Mac stays awake exactly as long as the job runs, also if this listener dies first.
        awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(proc.pid)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.jobs[run] = {"proc": proc, "awake": awake, "job": job, "deadline": time.time() + job["seconds"], "log": path}
        log.info("run %s: %s for %s, attempt %s", run, job["agent"], what, job["attempt"])

    def reap(self) -> None:
        for run, j in list(self.jobs.items()):
            if j.get("ended") is None:
                pid = j["proc"].pid
                # Look without reaping, so the group number stays ours while we clear up anything it left behind.
                exited = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
                late = not exited and time.time() > j["deadline"]
                if not exited and not late:
                    continue
                end_group(pid, 0.5 if exited else GRACE)
                code = j["proc"].wait()
                self.let_sleep(j)
                if late:
                    j["ended"] = ("timeout", f"it ran out of time after {j['job']['seconds']} seconds")
                elif code == 0:
                    j["ended"] = ("ok", None)
                else:
                    j["ended"] = ("crashed", f"it was killed (signal {-code})" if code < 0 else f"it crashed (exit code {code})")
            self.finish(run, *j["ended"], j["log"])  # if the database is away, this is tried again after reconnecting
            del self.jobs[run]

    @staticmethod
    def let_sleep(j: dict) -> None:
        j["awake"].terminate()
        j["awake"].wait()

    def finish(self, run: int, status: str, detail: str | None, path: Path) -> None:
        result = self.con.execute("select finish_job(%s, %s, %s, null, null, %s)", [run, status, detail, str(path)]).fetchone()[0]
        (self.runs / f"{run}.json").unlink(missing_ok=True)
        log.info("run %s: %s, %s", run, detail or status, result)

    def shut_down(self) -> None:
        """Asked to stop: end the agents and put their work back, without counting it against them."""
        for j in self.jobs.values():
            if j.get("ended") is None:
                end_group(j["proc"].pid)
                j["proc"].wait()
                self.let_sleep(j)
                j["ended"] = ("interrupted", None)
        self.reap()
        self.close()

    # ------------------------------------------------------------ loop

    def wait(self) -> None:
        until = time.monotonic() + SWEEP
        while not self.stopping and time.monotonic() < until:
            for _ in self.ears.notifies(timeout=0.5 if self.jobs else 2, stop_after=1):
                return
            if self.jobs:
                return

    def run(self) -> None:
        log.info("listening; up to %s at once; roles on: %s", self.cfg["max_runs"], ", ".join(self.agents) or "none")
        while not self.stopping:
            try:
                if self.con is None:
                    self.open()
                self.step()
                self.wait()
            except psycopg.OperationalError as e:
                log.warning("lost the database (%s); reconnecting", str(e).strip().splitlines()[0] if str(e).strip() else "no detail")
                self.close()
                time.sleep(1)
        self.shut_down()
        log.info("stopped")

    def stop(self, *_) -> None:
        self.stopping = True


def prune_logs(folder: Path) -> None:
    for old in sorted(folder.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP_LOGS:]:
        old.unlink()


def main() -> None:
    os.umask(0o077)
    handler = RotatingFileHandler(server.home() / "logs/listener.log", maxBytes=2_000_000, backupCount=3)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        li = Listener()
        signal.signal(signal.SIGTERM, li.stop)
        signal.signal(signal.SIGINT, li.stop)
        prune_logs(li.logs)
        li.run()
    except Exception:
        log.exception("the listener failed")
        sys.exit(1)


if __name__ == "__main__":
    main()
