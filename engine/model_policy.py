"""The owner's manual choice of model per engine task (docs/model-controls.md). Off unless the pipeline's pipeline.json
says "model_settings_enabled": true in its "dashboard" object (enabled()). Nothing here chooses, compares, alternates or schedules a model, probes one or
launches an extra call: it only reads what the owner saved and checks what the next ordinary call really used.

  resolve(cfg, task, executable, baseline=None) -> Pin    once per logical operation, then pass the same Pin to every
                                                          launch of it (publish.run_claude / common.claude_cli, pin=)
  choose(cfg, task, executable) -> Pin | None             resolve() for an existing caller: None (launch as before) when
                                                          the policy is off or the pipeline doesn't run the task
  inactive(cfg, task) -> str | None                       why this pipeline doesn't run the task (from cfg alone)
  check(pin, executable)                                  before a launch made some other way
  record_hold(pin, reason) -> bool                        after a launch made some other way failed its model check
  claim(pin, timeout) -> token | None                     the in-flight marker, committed before a launch
  settle(pin, token, hold=None) -> bool                   remove that marker once the outcome is known
  initialize(cfg) / save(cfg, task, model, expected_revision, retry=False) / snapshot(cfg, executable=None)

The store is one SQLite file per pipeline, <data>/model-settings/policy.sqlite3 (folder 0700, file 0600, this user's,
rollback journal). Only initialize() creates it. Preflight reads it read-only; a launch with an explicit model writes
its marker and, when that launch fails its model check, a hold."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import weakref
from dataclasses import dataclass
from pathlib import Path

import common

FLAG = "model_settings_enabled"
MODELS = ("claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-4-5-20251001")  # exact IDs only: no alias or variant
# The models each Claude Code version's own catalog lists. A version that isn't here holds every explicit choice.
# 2.1.357 installed catalog contains the same three approved exact model IDs.
CLI_CATALOG = {"2.1.353": MODELS, "2.1.357": MODELS}
PLANNER = "verified-planner-read"
BUSY_S = 0.5
MAX_TIMEOUT_S = 3600  # a marked call's longest timeout; model calls here use 300 to 1200 s
EARLIEST, SKEW_S = 1_700_000_000, 86400  # a marker's start: not before 2023, nor over a day ahead of the clock


@dataclass(frozen=True)
class Task:
    key: str
    label: str      # the "task" of its usage log rows
    title: str
    eligible: bool  # whether the owner may choose its model
    reason: str     # why it can or can't


_CHOOSE = "Its model may be chosen once its caller resolves a choice and handles a hold."
_DECIDES = "Fixed: the reply decides what production records or does next."
_COPY = "Fixed: approved text or what gets published depends on it."
_RELEASE = "Fixed: it reads or changes what is scheduled or published."
_EDIT = "Fixed: it directs an edit and no caller of it handles a model hold."
_STANDALONE = ("Fixed: direction outside a new talking-head Pending draft (manual drafts, cut planning, new versions of a "
               "script) stays on the default.")


def _rows() -> dict:
    eligible = ((PLANNER, "planner-read", "Verified planner read"),
                ("pending-edit-direction", "edit-direction", "Pending talking-head edit direction"),
                ("footage-look", "footage-look", "Footage look"),
                ("cut-plan", "cut-plan", "Cut plan"), ("broll-tag-refine", "broll-tag-refine", "B-roll tag refinement"),
                ("live-scan", "live-scan", "Livestream scan"), ("live-sets", "live-sets", "Livestream sets"),
                ("live-find", "live-find", "Livestream find"))
    locked = (
        (_DECIDES, "notion-read-fallback log-answer log-write-fallback notes-conflict card-review-read card-reconcile"),
        (_COPY, "brief-match script-post video-payoff-check script-edit-plan script-bank captions-legacy"),
        (_STANDALONE, "edit-direction"),
        (_EDIT, "broll-corrections still-check opener-cleanup voiceover-revision live-rework live-look "
                "live-rep-count live-ending live-verify-lift"),
        (_RELEASE, "legacy-metricool-draft legacy-media-swap legacy-planner-update legacy-notion-link "
                   "legacy-planner-read legacy-set-schedule compare-topics strict-release-read strict-release-check "
                   "strict-release-write strict-release-readback"),
        ("Fixed: a safety check.", "locker-room-safety"))
    out = {k: Task(k, label, title, True, _CHOOSE) for k, label, title in eligible}
    for reason, keys in locked:
        out.update({k: Task(k, k, k.replace("-", " ").capitalize(), False, reason) for k in keys.split()})
    out["edit-direction"] = Task("edit-direction", "edit-direction", "Standalone edit direction", False, _STANDALONE)
    return out


TASKS = _rows()
NO_MODEL = ("transcription", "drive-rclone", "notion-api", "renderer", "status-page")  # deterministic: no model at all

# Display only: how involved each task is and what is suggested, for the owner's page and the status page. Never saved,
# hashed, recorded or used to choose a model. A suggestion is a judgment, not measured quality or cost.
_SONNET = MODELS[0]
_JUDGMENT = ("Keep the existing fixed route. Sonnet 5.6 suits this judgment; Opus 5.6 only for exceptional ambiguity.")
_SIMPLE = "Keep the existing fixed route. For a simple lookup or text step, Haiku 4.5 is only an untested candidate."
_EDITING = "Stays on its fixed route. Edit and visual judgment suits Sonnet 5.6."
_GATE = "Keep the existing fixed route. Code checks authorization; no model approves anything."
# eligible: key → (complexity, suggested model, short reason)
_SUGGESTED = {
    PLANNER: ("Low", _SONNET, "Structured lookup. Sonnet 5.6 and Haiku 4.5 have verified planner reads."),
    "pending-edit-direction": ("Medium", _SONNET, "Creative edit judgment."),
    "footage-look": ("Medium", _SONNET, "Visual classification and edit judgment."),
    "cut-plan": ("Medium", _SONNET, "Creative edit judgment."),
    "broll-tag-refine": ("Medium", _SONNET, "Visual classification."),
    "live-scan": ("High", _SONNET, "A long video: context across many frames."),
    "live-sets": ("High", _SONNET, "Frame-by-frame visual precision."),
    "live-find": ("High", _SONNET, "Judgment over a whole livestream."),
}
# fixed: (complexity, guidance) → keys
_FIXED = {
    ("Low", _SIMPLE): "notion-read-fallback log-write-fallback card-review-read brief-match script-post script-bank",
    ("Medium", _JUDGMENT): "log-answer card-reconcile video-payoff-check script-edit-plan captions-legacy",
    ("High", _JUDGMENT): "notes-conflict",
    ("Low", _EDITING): "broll-corrections",
    ("Medium", _EDITING): ("edit-direction still-check opener-cleanup voiceover-revision live-rework live-look"),
    ("High", _EDITING): "live-rep-count live-ending live-verify-lift",
    ("Low", _GATE): ("legacy-metricool-draft legacy-media-swap legacy-planner-update legacy-notion-link "
                     "legacy-planner-read legacy-set-schedule strict-release-read strict-release-check "
                     "strict-release-write strict-release-readback"),
    ("Medium", _GATE): "compare-topics locker-room-safety",
}
_ADVICE = dict(_SUGGESTED, **{k: (c, None, note) for (c, note), keys in _FIXED.items() for k in keys.split()})


def advice(task: str) -> dict:
    """One listed task's display labels. control: fixed because approvals, approved text, release or safety depend on
    its exact output. recommended: an exact model ID for a selectable task, else None."""
    complexity, model, note = _ADVICE[task]
    return {"complexity": complexity, "control": TASKS[task].reason not in (_CHOOSE, _EDIT, _STANDALONE),
            "recommended": model, "note": note}

REASONS = {
    "policy_flag_malformed": "dashboard isn't an object, or its model_settings_enabled isn't true or false",
    "store_missing": "the model settings store hasn't been set up",
    "store_invalid": "the model settings store isn't valid or isn't private to this user",
    "store_unavailable": "the model settings store can't be read or written now",
    "model_not_allowed": "the configured model isn't one of the allowed exact IDs",
    "cli_unsupported": "this Claude Code version isn't in the model catalog",
    "conflicting_model_flag": "the command already sets a model or output format of its own",
    "invalid_pin": "the model choice didn't come from the policy",
    "model_unavailable": "Claude Code said the chosen model isn't available to this account",
    "access_denied": "access to the chosen model was denied",
    "receipt_mismatch": "another model answered, so the answer was discarded",
    "receipt_unverified": "which model answered couldn't be verified, so the answer was discarded",
    "in_progress": "a call for this choice is already in progress",
    "uncertain": "an earlier call's outcome was never recorded, so nothing launches until the owner retries",
    "selection_changed": "the choice changed after it was read, so nothing was launched",
}
HOLDS = ("model_unavailable", "access_denied", "receipt_mismatch", "receipt_unverified")  # stored until the owner acts


class ModelPolicyHold(Exception):
    """This task may not use a model now. Deliberately not a RuntimeError: an ordinary failure's retry or fallback must
    not take it. The message holds fixed words and identifiers only."""

    def __init__(self, task: str, reason: str, model: str | None = None, revision: int | None = None,
                 recorded: bool | None = None):
        self.task, self.reason, self.model, self.revision, self.recorded = task, reason, model, revision, recorded
        super().__init__(f"model hold for {task}: {REASONS.get(reason, reason)}"
                         + (" (the hold couldn't be saved)" if recorded is False else ""))


class StaleRevision(Exception):
    """The task's selection changed since it was read: nothing was saved."""

    def __init__(self, current: int):
        self.current = current
        super().__init__(f"the selection is at revision {current}: read it again")


class StoreError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(REASONS[reason])


@dataclass(frozen=True, eq=False)
class Pin:
    """One logical operation's model, fixed when resolved. model None: Claude Code's default (no --model). revision
    and store are None when the policy is off. source: "override", "baseline" or "default"."""
    task: str
    label: str
    pipeline: str | None
    model: str | None
    selection_revision: int | None
    store: Path | None
    source: str
    active: bool


_ISSUED: weakref.WeakSet = weakref.WeakSet()


def issued(pin) -> bool:
    """Whether resolve() made this very object (a copy or a hand-built one isn't)."""
    return type(pin) is Pin and pin in _ISSUED


def _invalid(pin) -> ModelPolicyHold:
    """The hold for something resolve() didn't make. It names a catalog task or "?", never other text it carries."""
    task = getattr(pin, "task", None)
    return ModelPolicyHold(task if type(task) is str and task in TASKS else "?", "invalid_pin")


def enabled(cfg: dict) -> bool | None:
    """The one switch, dashboard.model_settings_enabled (also what a settings or status page asks): True, False (also
    when the object or the flag is absent) or None when either is malformed. Nothing at the root counts."""
    section = cfg.get("dashboard", {})
    flag = section.get(FLAG, False) if isinstance(section, dict) else None
    return flag if flag is True or flag is False else None


def inactive(cfg: dict, task: str) -> str | None:
    """Why no ordinary run of this pipeline makes an eligible task's call (fixed words), or None when it does. Read from
    cfg alone: nothing is probed. A choice saved for an inactive task neither applies nor holds anything."""
    talking = cfg.get("inbox_lane") == "talking_head"
    if task == "pending-edit-direction":
        return None if talking else "inbox takes aren't talking heads (inbox_lane)"
    if task in ("footage-look", "cut-plan"):
        return "inbox takes are talking heads, so no cuts are planned (inbox_lane)" if talking else None
    if task == "broll-tag-refine":
        ok = cfg.get("broll") and (cfg.get("env") or {}).get("DRIVE_ROOT")
        return None if ok else "no B-roll folder is configured"
    if task.startswith("live-"):
        ok = cfg.get("live") and (cfg.get("drive") or {}).get("lives")
        return None if ok else "livestream highlights aren't configured"
    if task == PLANNER:
        section = cfg.get("routine_planner")
        ok = isinstance(section, dict) and section.get("verified_read") is True
        return None if ok else "the verified planner read is off (routine_planner.verified_read)"
    return None


# ---------- the CLI's version: read from its path, else asked once per process; never a model request ----------

_VERSIONS: dict = {}


def cli_version(executable: str) -> str | None:
    try:
        real = Path(os.path.realpath(shutil.which(executable) or executable))
        st = real.stat()
        if not stat.S_ISREG(st.st_mode):
            return None
        if (real.parent.name, real.parent.parent.name) == ("versions", "claude") and re.fullmatch(
                r"\d+\.\d+\.\d+", real.name):
            return real.name
        key = (str(real), st.st_mtime_ns, st.st_size)
        if key not in _VERSIONS:
            r = subprocess.run([str(real), "--version"], capture_output=True, text=True, timeout=15)
            m = re.match(r"(\d+\.\d+\.\d+) \(Claude Code\)", r.stdout.strip())
            if r.returncode or not m:
                return None
            _VERSIONS[key] = m.group(1)
        return _VERSIONS[key]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None


def supported(model: str, executable: str) -> bool:
    return model in CLI_CATALOG.get(cli_version(executable), ())


# ---------- the store ----------

SCHEMA = 2  # 1 is the same store without the in-flight markers; a writer adds them (_opened)
_LIST = ", ".join(f"'{m}'" for m in MODELS)
STATEMENTS = (
    "create table meta (id integer primary key check (id = 1), schema integer not null, pipeline text not null, "
    "revision integer not null)",
    f"create table selection (task text primary key, model text check (model is null or model in ({_LIST})), "
    "revision integer not null check (revision > 0), action text not null check (action in ('set', 'retry')))",
    "create table hold (task text not null, model text not null, revision integer not null, reason text not null, "
    "at text not null, primary key (task, model, revision))",
    "create table audit (seq integer primary key autoincrement, at text not null, task text not null, old_model text, "
    "new_model text, revision integer not null, action text not null)",
    "create trigger selection_added after insert on selection begin insert into audit (at, task, old_model, new_model, "
    "revision, action) values (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), new.task, null, new.model, new.revision, "
    "new.action); end",
    "create trigger selection_changed after update on selection begin insert into audit (at, task, old_model, "
    "new_model, revision, action) values (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), new.task, old.model, new.model, "
    "new.revision, new.action); end",
    "create trigger selection_kept before delete on selection begin select raise(abort, 'kept'); end",
    "create trigger audit_no_update before update on audit begin select raise(abort, 'append-only'); end",
    "create trigger audit_no_delete before delete on audit begin select raise(abort, 'append-only'); end",
    "create trigger hold_no_update before update on hold begin select raise(abort, 'append-only'); end",
    "create trigger hold_no_delete before delete on hold begin select raise(abort, 'append-only'); end",
)
_INFLIGHT = ("create table inflight (task text not null, model text not null, revision integer not null, "
             "token text not null, started real not null, timeout real not null, primary key (task, model, revision))")
_SCHEMA_1 = STATEMENTS
STATEMENTS += (_INFLIGHT,)


def store_path(cfg: dict) -> Path:
    return Path(cfg["data"]).absolute() / "model-settings" / "policy.sqlite3"


def _private(path: Path, folder: bool = False) -> None:
    """A real folder or file (no link) of this user's that no one else can use."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise StoreError("store_missing") from None
    except OSError:
        raise StoreError("store_unavailable") from None
    kind = stat.S_ISDIR if folder else stat.S_ISREG
    if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise StoreError("store_invalid")


def _normal(sql: str) -> list:
    return sql.lower().split()


def _validate(con: sqlite3.Connection, pipeline: str) -> int:
    """The store's schema version: exactly this one or the one before it. Anything else is invalid."""
    got = {tuple(_normal(sql)) for (sql,) in con.execute("select sql from sqlite_master where sql is not null")
           if not sql.lower().startswith("create table sqlite_")}
    version = next((v for v, statements in ((SCHEMA, STATEMENTS), (1, _SCHEMA_1))
                    if got == {tuple(_normal(s)) for s in statements}), None)
    if not version:
        raise StoreError("store_invalid")
    meta = con.execute("select schema, pipeline, revision from meta").fetchall()
    if len(meta) != 1 or meta[0][:2] != (version, pipeline) or type(meta[0][2]) is not int or meta[0][2] < 0:
        raise StoreError("store_invalid")
    for task, model, revision in con.execute("select task, model, revision from selection"):
        if not (task in TASKS and TASKS[task].eligible and (model is None or model in MODELS)
                and type(revision) is int and 0 < revision <= meta[0][2]):
            raise StoreError("store_invalid")
    if version == SCHEMA:
        latest = time.time() + SKEW_S
        for task, model, revision, token, started, timeout in con.execute(
                "select task, model, revision, token, started, timeout from inflight"):
            if not (task in TASKS and TASKS[task].eligible and model in MODELS
                    and type(revision) is int and 0 <= revision <= meta[0][2]
                    and type(token) is str and re.fullmatch(r"[0-9a-f]{32}", token)
                    and type(started) is float and EARLIEST <= started <= latest and _timeout_ok(timeout)):
                raise StoreError("store_invalid")
    return version


def _timeout_ok(timeout) -> bool:
    """A finite number of seconds above 0 and within MAX_TIMEOUT_S; never a bool."""
    return type(timeout) in (int, float) and 0 < timeout <= MAX_TIMEOUT_S


@contextlib.contextmanager
def _opened(path: Path, pipeline: str, write: bool):
    """The validated store in one transaction. mode=ro and mode=rw never create a file."""
    if not common.ident(pipeline):
        raise StoreError("store_invalid")
    _private(path.parent, folder=True)
    _private(path)
    for extra in ("-journal", "-wal", "-shm"):
        side = path.with_name(path.name + extra)
        if os.path.lexists(side):
            try:
                _private(side)
            except StoreError as e:
                if e.reason != "store_missing":  # a journal that was just finished with
                    raise
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?mode={'rw' if write else 'ro'}", uri=True, timeout=BUSY_S,
                              isolation_level=None)
        if con.execute("pragma journal_mode").fetchone()[0] != "delete":
            raise StoreError("store_invalid")
        if write:
            con.execute("pragma synchronous = full")  # a committed marker survives a power cut
        con.execute("begin immediate" if write else "begin")
        if _validate(con, pipeline) != SCHEMA and write:  # additive, and only if this transaction commits
            con.execute(_INFLIGHT)
            con.execute("update meta set schema = ?", (SCHEMA,))
        yield con
        con.execute("commit")
    except sqlite3.OperationalError as e:
        busy = "locked" in str(e) or "busy" in str(e)
        raise StoreError("store_unavailable" if busy else "store_invalid") from None
    except sqlite3.Error:
        raise StoreError("store_invalid") from None
    finally:
        if con is not None:
            con.close()  # an open transaction is rolled back


def initialize(cfg: dict) -> Path:
    """Create the empty store for an authorized setup. An existing one is only validated: never overwritten or reset."""
    path, pipeline = store_path(cfg), common.ident(cfg.get("name"))
    if not pipeline:
        raise StoreError("store_invalid")
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(path.parent, 0o700)
        os.chmod(path.parent, 0o700)
    except FileExistsError:
        pass
    _private(path.parent, folder=True)
    if not os.path.lexists(path):
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".new-", suffix=".sqlite3")  # 0600 from creation
        os.close(fd)
        try:
            with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as con:
                con.execute("pragma journal_mode = delete")
                con.execute("begin")
                for s in STATEMENTS:
                    con.execute(s)
                con.execute("insert into meta values (1, ?, ?, 0)", (SCHEMA, pipeline))
                con.execute("commit")
            with contextlib.suppress(FileExistsError):  # another setup got there first: validated below
                os.link(tmp, path)
        finally:
            os.unlink(tmp)
    with _opened(path, pipeline, write=False):
        pass
    return path


def _eligible(task: str) -> Task:
    t = TASKS.get(task)
    if not t or not t.eligible:
        raise ValueError("not a task whose model can be chosen")
    return t


def _row(con, task: str) -> tuple[str | None, int]:
    got = con.execute("select model, revision from selection where task = ?", (task,)).fetchone()
    return (got[0], got[1]) if got else (None, 0)


def _held(con, task: str, model: str, revision: int) -> str | None:
    got = con.execute("select reason from hold where task = ? and model = ? and revision = ?",
                      (task, model, revision)).fetchone()
    return None if not got else got[0] if got[0] in HOLDS else "store_invalid"


def _markers(con) -> dict:
    """(task, model, revision) → (started, timeout) of every marker. An older store that no writer has opened has none."""
    if not con.execute("select 1 from sqlite_master where type = 'table' and name = 'inflight'").fetchone():
        return {}
    return {(t, m, r): (at, timeout)
            for t, m, r, at, timeout in con.execute("select task, model, revision, started, timeout from inflight")}


def _running(started: float, timeout: float) -> str:
    """A marker's age changes only its label: it never removes it."""
    return "uncertain" if time.time() - started > timeout else "in_progress"


def _blocked(con, task: str, model: str, revision: int) -> str | None:
    """Why this task, model and selection revision may not launch: a saved hold, else a marker. The one rule for
    preflight and claim."""
    held = _held(con, task, model, revision)
    if held:
        return held
    marker = _markers(con).get((task, model, revision))
    return _running(*marker) if marker else None


def save(cfg: dict, task: str, model: str | None, expected_revision: int, retry: bool = False, *,
         before_commit=None) -> int:
    """The owner's choice for one task the pipeline runs (None: the default) → its revision. expected_revision: the
    task's revision as the owner saw it (0: never set), else StaleRevision. The same choice again changes nothing
    unless retry, which keeps the choice under a new revision and so lifts its hold. Launches nothing.
    before_commit: called last inside the write transaction, also when nothing changes. Raising refuses the save and
    rolls it all back; what it returns is ignored. It must not open a store."""
    _eligible(task)
    if inactive(cfg, task):
        raise ValueError("not a task this pipeline runs")
    if model is not None and model not in MODELS:
        raise ValueError("not an allowed model ID")
    if type(expected_revision) is not int or type(retry) is not bool:
        raise ValueError("a whole revision number and true or false")
    with _opened(store_path(cfg), cfg.get("name"), write=True) as con:
        old, current = _row(con, task)
        if expected_revision != current:
            raise StaleRevision(current)
        if retry and model != old:
            raise ValueError("a retry keeps the selection")
        if not retry and model == old:
            if before_commit:
                before_commit()
            return current
        con.execute("update meta set revision = revision + 1")
        revision = con.execute("select revision from meta").fetchone()[0]
        action = "retry" if retry else "set"
        if current:
            con.execute("update selection set model = ?, revision = ?, action = ? where task = ?",
                        (model, revision, action, task))
        else:
            con.execute("insert into selection values (?, ?, ?, ?)", (task, model, revision, action))
        if before_commit:
            before_commit()
    return revision


def resolve(cfg: dict, task: str, executable: str, baseline: str | None = None) -> Pin:
    """The model for one logical operation of an eligible task. baseline: the planner read's profile model
    (routine_planner.model), used when nothing is chosen; no other task has one. Raises ModelPolicyHold; ValueError for
    a task whose model can't be chosen. A verified planner read must not launch on a Pin with no model."""
    t = _eligible(task)
    baseline = baseline or None
    if baseline is not None and task != PLANNER:
        raise ValueError("only the verified planner read has a baseline model")
    if baseline is not None and baseline not in MODELS:
        raise ModelPolicyHold(task, "model_not_allowed")
    flag = enabled(cfg)
    pipeline = common.ident(cfg.get("name"))
    source = "baseline" if baseline else "default"
    if flag is False or inactive(cfg, task):
        return _issue(Pin(task, t.label, pipeline, baseline, None, None, source, False))
    if flag is None:
        raise ModelPolicyHold(task, "policy_flag_malformed")
    path = store_path(cfg)
    try:
        with _opened(path, pipeline, write=False) as con:
            chosen, revision = _row(con, task)
    except StoreError as e:
        raise ModelPolicyHold(task, e.reason) from None
    pin = _issue(Pin(task, t.label, pipeline, chosen or baseline, revision, path, "override" if chosen else source, True))
    check(pin, executable)
    return pin


def choose(cfg: dict, task: str, executable: str) -> Pin | None:
    """The Pin of one logical operation of an existing caller, or None when it launches as before (the policy is off or
    the pipeline doesn't run the task: the store isn't read). Raises ModelPolicyHold."""
    if inactive(cfg, task) or enabled(cfg) is False:
        return None
    return resolve(cfg, task, executable)


def _issue(pin: Pin) -> Pin:
    _ISSUED.add(pin)
    return pin


def check(pin: Pin, executable: str) -> None:
    """Raise ModelPolicyHold unless this Pin may launch now: the CLI lists its model and no hold or marker is saved for
    this task, model and selection revision. The choice itself isn't read again: a Pin stays as resolved."""
    if not issued(pin):
        raise _invalid(pin)
    if pin.model is None:
        return
    held = None
    if pin.active:
        try:
            with _opened(pin.store, pin.pipeline, write=False) as con:
                held = _blocked(con, pin.task, pin.model, pin.selection_revision)
        except StoreError as e:
            raise ModelPolicyHold(pin.task, e.reason, pin.model, pin.selection_revision) from None
    if held:
        raise ModelPolicyHold(pin.task, held, pin.model, pin.selection_revision)
    if not supported(pin.model, executable):
        raise ModelPolicyHold(pin.task, "cli_unsupported", pin.model, pin.selection_revision)


def record_hold(pin: Pin, reason: str) -> bool:
    """Save the hold of this Pin's task, model and selection revision. False: nothing to save it in (policy off or no
    model). Raises StoreError when it can't be saved: don't use the answer either way."""
    if not issued(pin) or reason not in HOLDS:
        raise ValueError("not a hold")
    if not pin.active or pin.model is None:
        return False
    with _opened(pin.store, pin.pipeline, write=True) as con:
        con.execute("insert or ignore into hold values (?, ?, ?, ?, ?)",
                    (pin.task, pin.model, pin.selection_revision, reason, time.strftime("%Y-%m-%dT%H:%M:%S%z")))
    return True


def claim(pin: Pin, timeout: float) -> str | None:
    """Mark this Pin's launch as in flight, committed before anything is launched → the marker's token, or None when
    there is nothing to mark (policy off or no model). In one write transaction the selection must still be the one the
    Pin was made from, with no hold and no marker. Raises ModelPolicyHold: don't launch."""
    if not issued(pin):
        raise _invalid(pin)
    if not _timeout_ok(timeout):
        raise ValueError("a timeout in seconds, above 0 and at most MAX_TIMEOUT_S")
    if not pin.active or pin.model is None:
        return None
    token = uuid.uuid4().hex
    try:
        with _opened(pin.store, pin.pipeline, write=True) as con:
            chosen, revision = _row(con, pin.task)
            same = revision == pin.selection_revision and chosen == (pin.model if pin.source == "override" else None)
            why = _blocked(con, pin.task, pin.model, revision) if same else "selection_changed"
            if why:
                raise ModelPolicyHold(pin.task, why, pin.model, pin.selection_revision)
            con.execute("insert into inflight values (?, ?, ?, ?, ?, ?)",
                        (pin.task, pin.model, revision, token, time.time(), timeout))
    except StoreError as e:
        raise ModelPolicyHold(pin.task, e.reason, pin.model, pin.selection_revision) from None
    return token


def settle(pin: Pin, token: str | None, hold: str | None = None) -> bool:
    """Remove the marker this token claimed, once the launch's outcome is known and its usage is recorded; with hold (a
    HOLDS reason) save that hold in the same transaction → True. A missing, wrong or already settled token does nothing
    and → False: no hold is saved and any other call's marker stays. Never call it for an outcome that isn't known.
    Raises StoreError: the marker stays."""
    if not issued(pin) or (hold is not None and hold not in HOLDS):
        raise ValueError("not an outcome of this Pin")
    if token is None:
        return False
    with _opened(pin.store, pin.pipeline, write=True) as con:
        own = con.execute("delete from inflight where task = ? and model = ? and revision = ? and token = ?",
                          (pin.task, pin.model, pin.selection_revision, token)).rowcount == 1
        if own and hold:  # only the call that owned a marker may hold its choice
            con.execute("insert or ignore into hold values (?, ?, ?, ?, ?)",
                        (pin.task, pin.model, pin.selection_revision, hold, time.strftime("%Y-%m-%dT%H:%M:%S%z")))
    return own


def access(task: str, model: str) -> str:
    """What is known about using this model for this task: a label for the owner, not a permission or a ranking."""
    if task == PLANNER and model in ("claude-sonnet-5-6", "claude-haiku-4-5-20251001"):
        return "observed on this task, 2026-12-22"
    return {"claude-sonnet-5-6": "not yet observed on this task",
            "claude-opus-5-6": "seen in engineering sessions only, not on this task",
            "claude-haiku-4-5-20251001": "listed by the installed Claude Code, not yet observed on this task"}[model]


def snapshot(cfg: dict, executable: str | None = None) -> dict:
    """Everything a settings page shows. Creates nothing; with the policy off the store isn't read. A task's
    "selected" None is the default; "problem" is why chosen models can't be read."""
    on = enabled(cfg)
    out = {"pipeline": common.ident(cfg.get("name")), "enabled": on,
           "problem": "policy_flag_malformed" if on is None else None, "store_revision": None,
           "cli_version": cli_version(executable) if executable else None, "no_model": list(NO_MODEL), "tasks": []}
    rows, holds, markers = {}, {}, {}
    if on:
        try:
            with _opened(store_path(cfg), cfg.get("name"), write=False) as con:
                out["store_revision"] = con.execute("select revision from meta").fetchone()[0]
                rows = {t: (m, r) for t, m, r in con.execute("select task, model, revision from selection")}
                holds = {(t, m, r): (why, at) for t, m, r, why, at in con.execute("select * from hold")}
                markers = _markers(con)
        except StoreError as e:
            out["problem"] = e.reason
    baseline = (cfg.get("routine_planner") or {}).get("model") if isinstance(cfg.get("routine_planner"), dict) else None
    for t in TASKS.values():
        row = {"key": t.key, "label": t.label, "title": t.title, "eligible": t.eligible, "reason": t.reason,
               "advice": advice(t.key)}
        if t.eligible:
            off = inactive(cfg, t.key)
            row.update(active=off is None, inactive_reason=off)
            chosen, revision = rows.get(t.key, (None, 0))
            own = baseline if t.key == PLANNER and baseline in MODELS else None
            held = None if off else holds.get((t.key, chosen or own, revision))
            mark = None if off else markers.get((t.key, chosen or own, revision))
            why = _running(*mark) if mark else None
            row.update(selected=chosen, baseline=own, revision=revision,
                       marker={"model": chosen or own, "reason": why, "message": REASONS[why],
                               "age_s": max(0, int(time.time() - mark[0]))} if mark else None,
                       hold={"model": chosen or own, "reason": held[0], "at": held[1]} if held else None,
                       models=[{"id": m, "access": access(t.key, m)} for m in MODELS])
        out["tasks"].append(row)
    return out


# ---------- a launch with a Pin (common.claude_cli) ----------

_FLAGS = ("--model", "--fallback-model")


def run(cmd: list, prompt: str, timeout: int, pin: Pin):
    """One launch of common.claude_cli with a Pin. With a model: stream-json, and an exit-0 answer is returned only
    from a whole stream ending in one successful result, when every main assistant message names exactly that model
    (helper models in modelUsage prove nothing). A reported error with exit 0 comes back as a failure, without its
    text.

    A marker is claimed before the launch and removed only when the outcome is known: a CLI that exited by itself and
    whose stream is whole and ends in its one result, a verified success or an error (is_error true with an error_
    subtype). A missing, torn or contradictory result, a timeout, a signal, an interruption or a failed write leaves
    it: there is no finally."""
    if not issued(pin):
        raise _invalid(pin)
    if any(isinstance(c, str) and (c in _FLAGS or c.startswith(tuple(f + "=" for f in _FLAGS))) for c in cmd):
        raise ModelPolicyHold(pin.task, "conflicting_model_flag", pin.model, pin.selection_revision)
    meta = {"task": pin.label, "pipeline": pin.pipeline, "policy_task": pin.task,
            "selection_revision": pin.selection_revision, "main_model": None, "policy_hold": None}
    if pin.model is None:
        return common.run_json(cmd, prompt, timeout, meta)
    if any(isinstance(c, str) and c.startswith("--output-format=") for c in cmd):
        raise ModelPolicyHold(pin.task, "conflicting_model_flag", pin.model, pin.selection_revision)
    check(pin, cmd[0])
    cmd = [("stream-json" if i and cmd[i - 1] == "--output-format" else c) for i, c in enumerate(cmd)]
    if "--output-format" not in cmd:
        cmd[2:2] = ["--output-format", "stream-json"]
    cmd += ([] if "--verbose" in cmd else ["--verbose"]) + ["--model", pin.model]
    cmd += common.trim_flags(cmd)
    token = claim(pin, timeout)
    t0 = time.time()
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
    except BaseException as e:
        problem = _partial(pin, e) if isinstance(e, subprocess.TimeoutExpired) else None
        meta.update(policy_hold=problem)
        common.count_model(common._record_attempt(cmd, t0, common._raised(e), None, True, meta))
        if problem:  # the wrong model or a refusal outranks the timeout
            raise _hold(pin, token, problem) from None
        if isinstance(e, OSError) and e.filename == cmd[0]:  # the executable itself couldn't be started
            _clear(pin, token)
        raise
    events, readable = _events(r.stdout)
    done = [e for e in events if e.get("type") == "result"]
    reply = done[-1] if done else None
    whole = readable and len(done) == 1 and events[-1] is done[0]
    reported = bool(reply and (reply.get("is_error") is True or str(reply.get("subtype") or "").startswith("error")))
    failed = bool(r.returncode) or reported
    success = bool(whole and reply.get("subtype") == "success" and reply.get("is_error") is False
                   and isinstance(reply.get("result"), str))
    main = [e for e in events if e.get("type") == "assistant" and not e.get("parent_tool_use_id")]
    said = [e["message"].get("model") if isinstance(e.get("message"), dict) else None for e in main]
    real = {m for m in said if common.model_name(m)}  # "<synthetic>" (the CLI's own error text) isn't a model ID
    problem = _refused(main, reply, r.stderr) if failed else None
    if not problem and real - {pin.model}:
        problem = "receipt_mismatch"
    if not problem and not failed and not (success and said and all(m == pin.model for m in said)):
        problem = "receipt_unverified"
    if not problem and failed and any(m not in (pin.model, "<synthetic>") for m in said):
        problem = "receipt_unverified"
    meta.update(main_model=next(iter(real)) if len(real) == 1 else None, policy_hold=problem)
    outcome = ("nonzero_exit" if r.returncode else "reported_error" if reported else
               "invalid_reply" if problem else "ok")
    common.count_model(common._record_attempt(cmd, t0, outcome, reply, outcome != "ok", meta))
    if problem:
        raise _hold(pin, token, problem)
    ended = whole and (success and not failed or reply.get("is_error") is True
                       and str(reply.get("subtype")).startswith("error_"))
    if ended and r.returncode >= 0:  # below 0: ended by a signal, so what it left running isn't known
        _clear(pin, token)
    if reported and not r.returncode:  # an ordinary failure, whatever the exit status says
        return subprocess.CompletedProcess(r.args, 1, stdout="", stderr="the model call reported an error")
    if reply is not None:
        text = reply.get("result") or ""
    else:  # a crash before the stream began says why in plain text; part of a stream is never passed on
        text = "" if r.stdout.lstrip().startswith("{") else r.stdout
    return subprocess.CompletedProcess(r.args, r.returncode, stdout=text, stderr=r.stderr)


def _hold(pin: Pin, token: str | None, reason: str) -> ModelPolicyHold:
    """Save the hold and remove the marker together → the exception to raise. A failed write keeps the marker."""
    try:
        recorded = settle(pin, token, hold=reason)
    except StoreError:
        recorded = False
    return ModelPolicyHold(pin.task, reason, pin.model, pin.selection_revision, recorded)


def _clear(pin: Pin, token: str | None) -> None:
    """Remove the marker of a launch whose outcome needs no hold. A failed write keeps it and says so: the outcome
    stands."""
    try:
        settle(pin, token)
    except StoreError:
        print(f"model choice for {pin.task}: the call's marker couldn't be removed, so the task stays blocked until "
              "the owner retries", file=sys.stderr)


def _partial(pin: Pin, e: subprocess.TimeoutExpired) -> str | None:
    """A HOLDS reason when what a timed-out launch had already printed shows another model or a refusal."""
    out, err = (x.decode(errors="replace") if isinstance(x, bytes) else x for x in (e.stdout, e.stderr))
    events, _ = _events(out)
    main = [x for x in events if x.get("type") == "assistant" and not x.get("parent_tool_use_id")]
    said = [x["message"].get("model") for x in main if isinstance(x.get("message"), dict)]
    real = {m for m in said if common.model_name(m)}  # filtered first: a malformed event may name a list or object
    refused = _refused(main, next((x for x in events if x.get("type") == "result"), None), err)
    return refused or ("receipt_mismatch" if real - {pin.model} else None)


def _events(out: str | None) -> tuple[list, bool]:
    """The stream's JSON objects, and whether there were any and every nonempty line was one."""
    events, ok = [], True
    for line in (out or "").splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            e = None
        if isinstance(e, dict):
            events.append(e)
        else:
            ok = False
    return events, ok and bool(events)


def _refused(main: list, reply: dict | None, stderr: str | None) -> str | None:
    """Whether a failed run failed because this account can't use the model. Anything else (sign-in, limits, network,
    budget) is an ordinary failure. Only bounded text is looked at, and none of it is kept."""
    status = (reply or {}).get("api_error_status")
    if status == 403:
        return "access_denied"
    if status == 404 or any(e.get("error") == "model_not_found" for e in main):
        return "model_unavailable"
    said = f"{str((reply or {}).get('result') or '')[:600]}\n{(stderr or '')[-600:]}".lower()
    if "issue with the selected model" in said or "may not have access to it" in said:
        return "model_unavailable"
    return None
