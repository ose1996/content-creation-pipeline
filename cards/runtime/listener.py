"""The listener: waits for events, starts one agent per event, and makes sure every run ends (ADR-0003).

The database decides what needs doing and keeps the queue; a notification is only a wake-up. Everything outstanding is
looked at on start, after a reconnect and every 30 seconds. It also runs the chores (chores.py), puts clips nobody answered
on the shelf, and clears up processes that a run left behind.

Time limits use a clock that stands still while the Mac sleeps, so sleep never makes a run late.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from cards.creator import skillbook, slots
from cards.db import server
from cards.runtime import launcher, procs, tidy

SWEEP = 30          # seconds between looks at the queue when nothing wakes us
LOOK = 2            # seconds between looks at what the runs have started
STRAYS = 180        # seconds between looks for processes that belong to no run
GRACE = 5           # seconds between asking a process group to stop and killing it
KEEP_LOGS = 300     # run logs kept
LOCK = 727401       # one listener per database
MIN_FREE = 16e9     # bytes free before a role that renders is started (ADR-0005)
PAUSED = 75         # exit code of a pause (ADR-0006)
CHORE_SECONDS = {"fetch": 4 * 3600}  # the others get half an hour
log = logging.getLogger("cards")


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
        self.agents = launcher.switches(self.cfg["roles"])
        self.jobs = {}           # run id -> {proc, awake, record, job, deadline, log, report}
        self.chore = None        # the same for the one chore that is running, with its name
        self.stopping = False
        self.con = self.ears = None
        self.due = {}            # when each periodic look is next, on the monotonic clock
        self.disk_low = None
        self.runs = server.home() / "runs"            # who is running, for the listener after a crash
        self.logs = server.home() / "logs" / "runs"
        for d in (self.runs, self.logs):
            d.mkdir(mode=0o700, parents=True, exist_ok=True)

    def every(self, name: str, seconds: float) -> bool:
        if time.monotonic() < self.due.get(name, 0):
            return False
        self.due[name] = time.monotonic() + seconds
        return True

    def open(self) -> None:
        self.close()
        server.start()
        self.con = server.connect("cards_listener")
        self.ears = server.connect("cards_listener")
        if not self.ears.execute("select pg_try_advisory_lock(%s)", [LOCK]).fetchone()[0]:
            self.close()
            raise RuntimeError("Another listener is already running")
        self.ears.execute("listen cards")
        if not self.jobs and not self.chore:
            self.recover()

    def close(self) -> None:
        for c in (self.con, self.ears):
            if c is not None:
                c.close()
        self.con = self.ears = None

    def recover(self) -> None:
        """Stop agents that outlived a crashed listener, then put their work back in the queue."""
        for f in self.runs.glob("*.json"):
            if f.name.endswith(".report.json"):
                f.unlink()
                continue
            try:
                left = procs.Record.load(f).look(procs.table())
                if left:
                    log.warning("run %s was still going without a listener; stopping it", f.stem)
                    self.stop_all(left)
            except (ValueError, KeyError):
                log.warning("unreadable run file %s", f.name)
            f.unlink()
        self.strays()
        n = self.con.execute("select recover()").fetchone()[0]
        if n:
            log.info("put back %s interrupted run(s)", n)

    def stop_all(self, who: dict, grace: float = GRACE) -> None:
        """Only ever given processes that a run of ours started. The admin hears of one that will not stop."""
        left = procs.stop(who, grace)
        if left:
            log.error("could not stop %s", left)
            self.con.execute("select tell_admin(%s)", [f"A leftover process could not be stopped: {', '.join(map(str, sorted(left)))}. "
                                                    "Restart the Mac when convenient"])

    def strays(self) -> None:
        busy = [*self.jobs, *([self.chore["name"]] if self.chore else [])]
        left = procs.tagged(server.home(), keep=busy)
        if left:
            log.warning("stopping %s leftover process(es): %s", len(left), sorted(left))
            self.stop_all(left)

    def step(self) -> None:
        """Close finished runs, start waiting ones."""
        self.reap()
        self.look()
        self.check_disk()
        while not self.stopping and len(self.jobs) < self.cfg["max_runs"]:
            job = self.con.execute("select start_next_job(%s)", [Jsonb(self.agents)]).fetchone()[0]
            if job is None:
                break
            self.launch(job)
        if self.every("sweep", SWEEP):
            self.con.execute("select remind_post_by()")          # ADR-0025
            n = self.con.execute("select shelve_unanswered()").fetchone()[0]
            if n:
                log.info("put %s clip(s) on the shelf after no answer", n)
            self.skills()
            self.start_chore()
        left = {str(run): max(1, int(j["deadline"] - time.monotonic())) for run, j in self.jobs.items()}
        self.con.execute("select beat(%s, %s)", [os.getpid(), Jsonb(left)])

    def skills(self) -> None:
        """Write a skill change the admin accepted, or put the old version back; offer a rollback when redos rose (ADR-0015)."""
        for p in self.con.cursor(row_factory=dict_row).execute(
                "select * from proposals where state in ('accepted', 'rollback_asked') order by id").fetchall():
            try:
                before, after = (skillbook.apply if p["state"] == "accepted" else skillbook.restore)(p)
            except (ValueError, KeyError, OSError) as e:
                self.con.execute("select tell_admin(%s)", [f"Skill change #{p['id']} could not be written: {e}"])
                continue
            self.con.execute("select skill_written(%s, %s, %s)", [p["id"], before, after])
            log.info("skill %s: %s -> %s (proposal %s, %s)", p["skill"], before, after, p["id"], p["state"])
        self.con.execute("select offer_rollbacks()")
        if slots.path().exists():
            self.con.execute("select review_timing()")                  # ADR-0018

    def look(self) -> None:
        """Note what the runs have started, end runs whose card was closed, and clear up what belongs to no run."""
        if (self.jobs or self.chore) and self.every("look", LOOK):
            now = procs.table()
            for j in [*self.jobs.values(), *([self.chore] if self.chore else [])]:
                j["record"].look(now)
            for (run,) in self.con.execute("select runs_to_stop(%s)", [list(self.jobs)]).fetchall():
                log.info("run %s: its card was closed, so it is stopped", run)
                self.end(self.jobs[run], GRACE)
                self.jobs[run]["ended"] = ("interrupted", "its card was closed")
        if self.every("strays", STRAYS):
            self.strays()

    def check_disk(self) -> None:
        low = shutil.disk_usage(server.home()).free < MIN_FREE
        if low and (not self.disk_low or self.every("disk", SWEEP)):
            self.con.execute("select pause_work('disk', %s)", [f"Less than {MIN_FREE / 1e9:.0f} GB is free on the Mac"])
        if not low and self.disk_low is not False:
            self.con.execute("select resume_work(array['disk'])")
        self.disk_low = low

    def spawn(self, name, argv: list, env: dict, path: Path) -> dict:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            proc = subprocess.Popen(argv, env=env, cwd=launcher.ROOT, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        record = procs.Record(self.runs / f"{name}.json", procs.tag(server.home(), name), proc.pid)
        # The Mac stays awake exactly as long as the job runs, also if this listener dies first.
        awake = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(proc.pid)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return {"name": name, "proc": proc, "awake": awake, "record": record, "log": path}

    def launch(self, job: dict) -> None:
        run = job["run"]
        path, report = self.logs / f"{run}-{job['agent']}.log", self.runs / f"{run}.report.json"
        what = f"card #{job['card']} v{job['version']}" if job["card"] else f"source {job['source']}"
        try:
            argv, env = launcher.build(self.cfg["roles"][job["agent"]], job, report)
            j = self.spawn(run, argv, env, path)
        except OSError as e:
            log.error("run %s: %s did not start: %s", run, job["agent"], e)
            self.finish(run, "crashed", f"it could not start ({e.strerror})", {"log": path, "report": report, "job": job})
            return
        self.jobs[run] = {**j, "job": job, "deadline": time.monotonic() + job["seconds"], "report": report}
        log.info("run %s: %s for %s, attempt %s, %s", run, job["agent"], what, job["attempt"], job["model"])

    def end(self, j: dict, grace: float) -> int:
        """End a run with everything it started. Returns its exit code."""
        j["record"].look(procs.table())
        end_group(j["proc"].pid, grace)
        code = j["proc"].wait()
        left = j["record"].look(procs.table())       # helpers that left the group
        if left:
            log.warning("%s left %s process(es) behind; stopping them", j["name"], len(left))
            self.stop_all(left, grace)
        j["awake"].terminate()
        j["awake"].wait()
        return code

    def ended(self, j: dict) -> tuple | None:
        """(exit code, whether it ran out of time) once it is over and cleared up."""
        # Look without reaping, so the group number stays ours while we clear up anything it left behind.
        exited = os.waitid(os.P_PID, j["proc"].pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        late = not exited and time.monotonic() > j["deadline"]
        if not exited and not late:
            return None
        return self.end(j, 0.5 if exited else GRACE), late

    def reap(self) -> None:
        for run, j in list(self.jobs.items()):
            if j.get("ended") is None:
                over = self.ended(j)
                if over is None:
                    continue
                code, late = over
                if late:
                    j["ended"] = ("timeout", f"it ran out of time after {j['job']['seconds']} seconds")
                elif code == 0:
                    j["ended"] = ("ok", None)
                elif code == PAUSED:
                    j["ended"] = ("paused", None)
                else:
                    j["ended"] = ("crashed", f"it was killed (signal {-code})" if code < 0 else f"it crashed (exit code {code})")
            self.finish(run, *j["ended"], j)      # if the database is away, this is tried again after reconnecting
            del self.jobs[run]
        if self.chore and (over := self.ended(self.chore)):
            c, self.chore = self.chore, None
            log.info("%s ended (%s)", c["name"], "out of time" if over[1] else over[0])
            if over[1] or over[0] not in (0, 1):  # otherwise it has said itself how it went
                self.con.execute("select chore_ended(%s, %s)", [c["name"], "it ran out of time" if over[1] else f"it crashed (exit code {over[0]})"])
            c["record"].path.unlink(missing_ok=True)

    def finish(self, run: int, status: str, detail: str | None, j: dict) -> None:
        report = {}
        try:
            report = json.loads(j["report"].read_text())
        except (FileNotFoundError, ValueError):
            pass
        why = report.pop("paused", None)
        if status == "paused" and not why:
            status, detail = "interrupted", "it stopped without saying why"
        if why and status == "paused":
            again = why.get("retry_at") and datetime.fromtimestamp(why["retry_at"], timezone.utc)
            self.con.execute("select pause_work(%s, %s, %s, %s)",
                             [why["kind"], why["reason"], j["job"]["model"] if why["kind"] == "model" else None, again])
            detail = why["reason"]
        if report.get("skills"):
            self.con.execute("select note_skills(%s, %s)", [run, report.pop("skills")])
        result = self.con.execute("select finish_job(%s, %s, %s, %s, %s)", [run, status, detail, str(j["log"]), Jsonb(report)]).fetchone()[0]
        for f in (self.runs / f"{run}.json", j["report"]):
            f.unlink(missing_ok=True)
        log.info("run %s: %s, %s", run, detail or status, result)

    def start_chore(self) -> None:
        if self.chore or self.stopping:
            return
        was = {r[0]: r[1:] for r in self.con.execute("select name, started_at, ok_at, failures from chores").fetchall()}
        after = {"tidy": 300} if self.cfg["tidy"] and (was.get("tidy", (None, None, 0))[2] or tidy.due(self.con)) else {}    # ADR-0022: an event starts it, at most every 5 minutes
        for name, seconds in {**self.cfg["chores"], **after}.items():
            started, ok, failures = was.get(name, (None, None, 0))
            wait = min(seconds, 300 * 2 ** min(failures - 1, 6)) if failures else seconds
            cut_off = started and not failures and (ok is None or ok < started)     # the last one never got to say how it went
            if started and not cut_off and datetime.now(timezone.utc) - started < timedelta(seconds=wait):
                continue
            argv, env = launcher.chore(name)
            self.chore = self.spawn(name, argv, env, self.logs / f"{name}.log")
            self.chore["deadline"] = time.monotonic() + CHORE_SECONDS.get(name, 1800)
            log.info("%s started", name)
            return

    def shut_down(self) -> None:
        """Asked to stop: end the agents and put their work back, without counting it against them."""
        busy = [j for j in [*self.jobs.values(), *([self.chore] if self.chore else [])] if j.get("ended") is None]
        for j in busy:
            j["record"].look(procs.table())
            signal_group(j["proc"].pid, signal.SIGTERM)   # all at once: launchd does not wait long
        for j in busy:
            self.end(j, GRACE)
            j["ended"] = ("interrupted", None)
        if self.chore:
            self.chore["record"].path.unlink(missing_ok=True)
            self.chore = None
        self.reap()
        self.close()

    def wait(self) -> None:
        until = time.monotonic() + SWEEP
        while not self.stopping and time.monotonic() < until:
            for _ in self.ears.notifies(timeout=0.5 if self.jobs or self.chore else 2, stop_after=1):
                return
            if self.jobs or self.chore:
                return

    def run(self) -> None:
        log.info("listening; up to %s at once; roles on: %s; chores on: %s", self.cfg["max_runs"], ", ".join(self.agents) or "none",
                 ", ".join(self.cfg["chores"]) or "none")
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
