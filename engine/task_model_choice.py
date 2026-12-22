"""Deterministic default/alternate assignment for tasks that are already authorized to run.

Standard library only, off by default, and not wired into any runtime call. It runs no model, schedules nothing,
reserves no quota and grants no permission: it compares supplied facts and records which configured arm an action
gets. See docs/task-model-choice.md.
"""

import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Optional

DEFAULT, ALTERNATE = "default", "alternate"
PASSED, FAILED, UNKNOWN = "passed", "failed", "unknown"

_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_MAX_INT = 2**63 - 1
_BUSY_SECONDS = 0.5
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS stop (id INTEGER PRIMARY KEY CHECK (id = 1))",
    """CREATE TABLE IF NOT EXISTS policies (
        task_type TEXT, policy_version TEXT, digest TEXT NOT NULL, admitted INTEGER NOT NULL,
        PRIMARY KEY (task_type, policy_version))""",
    """CREATE TABLE IF NOT EXISTS actions (
        action_id TEXT PRIMARY KEY, task_type TEXT NOT NULL, policy_version TEXT NOT NULL, digest TEXT NOT NULL,
        assigned TEXT NOT NULL, effective TEXT NOT NULL, compared INTEGER NOT NULL, reason TEXT NOT NULL,
        check_pin TEXT, default_model TEXT, default_skill TEXT, assigned_model TEXT, assigned_skill TEXT,
        requested_model TEXT, requested_skill TEXT, started INTEGER NOT NULL,
        verified TEXT NOT NULL DEFAULT 'unknown', actual_model TEXT, actual_skill TEXT, actual_check TEXT,
        fallback_model TEXT,
        cost INTEGER, latency_ms INTEGER)""",
)


@dataclass(frozen=True)
class Arm:
    model: str
    skill: str


@dataclass(frozen=True)
class Policy:
    task_type: str
    version: str
    default: Arm
    alternate: Arm
    check: str


@dataclass(frozen=True)
class ArmFacts:
    model: Optional[str] = None
    skill: Optional[str] = None
    entitled: bool = False
    skill_allowed: bool = False
    worst_cost: Optional[int] = None
    worst_quota: Optional[int] = None


@dataclass(frozen=True)
class Facts:
    check: Optional[str] = None
    max_cost: Optional[int] = None
    max_quota: Optional[int] = None
    default: Optional[ArmFacts] = None
    alternate: Optional[ArmFacts] = None


@dataclass(frozen=True)
class Decision:
    arm: Optional[str]  # None only on conflict
    compared: bool
    reason: str
    started: Optional[bool]  # None when it cannot be known


@dataclass(frozen=True)
class Start:
    first: bool  # True for exactly one caller per action; not permission to act
    arm: Optional[str]
    compared: bool
    reason: str


def _is_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _is_count(value):
    return type(value) is int and 0 <= value <= _MAX_INT


def _pin(arm):
    if isinstance(arm, Arm) and _is_id(arm.model) and _is_id(arm.skill):
        return [arm.model, arm.skill]
    return None


def _pins(policy):
    """The stable part of a policy, and whether every pin in it is usable."""
    pins = [_pin(policy.default), _pin(policy.alternate), policy.check if _is_id(policy.check) else None]
    return pins, None not in pins and pins[0] != pins[1]


def _digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def _unavailable(policy, facts):
    """The fixed reason the two arms cannot be compared on these facts, or None."""
    if not isinstance(facts, Facts) or facts.check != policy.check:
        return "check_unavailable"
    for arm, seen in ((policy.default, facts.default), (policy.alternate, facts.alternate)):
        if not isinstance(seen, ArmFacts) or seen.model != arm.model:
            return "identity_unavailable"
        if seen.entitled is not True:
            return "entitlement_unavailable"
        if seen.skill != arm.skill or seen.skill_allowed is not True:
            return "skill_not_allowed"
        for worst, maximum in ((seen.worst_cost, facts.max_cost), (seen.worst_quota, facts.max_quota)):
            if not (_is_count(worst) and _is_count(maximum) and worst <= maximum):
                return "limit_unavailable"
    return None


def _stopped(db):
    return db.execute("SELECT 1 FROM stop").fetchone() is not None


def _row(db, action_id):
    return db.execute("SELECT * FROM actions WHERE action_id = ?", (action_id,)).fetchone()


def _withdraw(db, reason, where, params):
    db.execute(
        "UPDATE actions SET effective = 'default', requested_model = default_model, "
        "requested_skill = default_skill, compared = 0, reason = ? "
        "WHERE started = 0 AND compared = 1 AND " + where,
        (reason, *params),
    )


def _decision(row):
    return Decision(row["effective"], bool(row["compared"]), row["reason"], bool(row["started"]))


def _result(record):
    ran = [(record["actual_" + name], record["requested_" + name]) for name in ("model", "skill")]
    if record["fallback_model"] or any(actual and actual != requested for actual, requested in ran):
        return "non_success"
    if record["actual_check"] != record["check_pin"]:  # a verdict from another or an unknown check does not count
        return UNKNOWN
    if record["verified"] == FAILED:
        return "non_success"
    if record["verified"] == PASSED and all(actual == requested for actual, requested in ran):
        return "success"
    return UNKNOWN


class Selector:
    """Each method is one SQLite transaction. While disabled, nothing is read or written."""

    def __init__(self, path, enabled=False):
        path = os.fspath(path)
        if not os.path.isabs(path):
            raise ValueError("an explicit absolute database path is required")
        self.path = path
        self.enabled = enabled is True

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=_BUSY_SECONDS, isolation_level=None)
        try:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                db.execute(statement)
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # rolls back anything uncommitted

    def decide(self, action_id, policy, facts=None, already_attempted=False):
        """Assign an arm to an action, or return the assignment it already has."""
        attempted = already_attempted is not False
        if not self.enabled:
            return Decision(DEFAULT, False, "disabled", attempted)
        if not (
            _is_id(action_id)
            and isinstance(policy, Policy)
            and _is_id(policy.task_type)
            and _is_id(policy.version)
        ):
            return Decision(DEFAULT, False, "invalid_request", True if attempted else None)
        try:
            with self._transaction() as db:
                decision = self._decide(db, action_id, policy, facts, attempted)
            return decision
        except (sqlite3.Error, OSError):
            return Decision(DEFAULT, False, "store_unavailable", True if attempted else None)

    def _decide(self, db, action_id, policy, facts, attempted):
        key = (policy.task_type, policy.version)
        pins, usable = _pins(policy)
        digest = _digest([*key, *pins])
        reason = _unavailable(policy, facts) if usable else "invalid_pins"

        row = _row(db, action_id)
        if row is not None:
            if row["digest"] != digest:
                return Decision(None, False, "conflict", True if attempted or row["started"] else None)
            if not row["started"]:
                cause = "already_attempted" if attempted else reason
                if cause:
                    _withdraw(db, cause, "action_id = ?", (action_id,))
                if attempted:
                    db.execute("UPDATE actions SET started = 1 WHERE action_id = ?", (action_id,))
            return _decision(_row(db, action_id))

        frozen = db.execute("SELECT * FROM policies WHERE task_type = ? AND policy_version = ?", key).fetchone()
        if usable and frozen is None:
            db.execute("INSERT INTO policies VALUES (?, ?, ?, 0)", (*key, _digest(pins)))
        elif frozen is not None and frozen["digest"] != _digest(pins):
            reason = "pins_changed"
        if attempted:
            reason = "already_attempted"
        elif reason is None and _stopped(db):
            reason = "stopped"

        arm, compared = DEFAULT, reason is None
        if compared:
            where = "task_type = ? AND policy_version = ?"
            admitted = db.execute("SELECT admitted FROM policies WHERE " + where, key).fetchone()[0]
            arm = ALTERNATE if admitted % 2 else DEFAULT
            db.execute("UPDATE policies SET admitted = admitted + 1 WHERE " + where, key)
        default_pin, alternate_pin, check_pin = pins
        default_model, default_skill = default_pin or (None, None)
        model, skill = alternate_pin if arm == ALTERNATE else (default_model, default_skill)
        values = {
            "action_id": action_id,
            "task_type": policy.task_type,
            "policy_version": policy.version,
            "digest": digest,
            "assigned": arm,
            "effective": arm,
            "compared": compared,
            "reason": reason or "assigned",
            "check_pin": check_pin,
            "default_model": default_model,
            "default_skill": default_skill,
            "assigned_model": model,
            "assigned_skill": skill,
            "requested_model": model,
            "requested_skill": skill,
            "started": attempted,
        }
        db.execute(  # column names are the fixed keys above
            f"INSERT INTO actions ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
            tuple(values.values()),
        )
        return _decision(_row(db, action_id))

    def mark_started(self, action_id):
        """Take the single start marker, before launching. A crash after this leaves the outcome unknown."""
        if not self.enabled:
            return Start(False, DEFAULT, False, "disabled")
        if not _is_id(action_id):
            return Start(False, None, False, "invalid_request")
        try:
            with self._transaction() as db:
                row = _row(db, action_id)
                if row is None:
                    result = Start(False, None, False, "unknown_action")
                elif row["started"]:
                    result = Start(False, row["effective"], bool(row["compared"]), "already_started")
                else:
                    if _stopped(db):
                        _withdraw(db, "stopped", "action_id = ?", (action_id,))
                    db.execute("UPDATE actions SET started = 1 WHERE action_id = ?", (action_id,))
                    row = _row(db, action_id)
                    result = Start(True, row["effective"], bool(row["compared"]), row["reason"])
            return result
        except (sqlite3.Error, OSError):
            return Start(False, None, False, "store_unavailable")

    def stop(self):
        """No new comparisons; every unstarted one is withdrawn to default. Started actions are untouched."""
        return self._set_stop(True)

    def release(self):
        """Resume assigning new actions. Withdrawn actions stay withdrawn. This authorizes nothing."""
        return self._set_stop(False)

    def _set_stop(self, stopped):
        if not self.enabled:
            return False
        try:
            with self._transaction() as db:
                if stopped:
                    db.execute("INSERT OR IGNORE INTO stop VALUES (1)")
                    _withdraw(db, "stopped", "1", ())
                else:
                    db.execute("DELETE FROM stop")
            return True
        except (sqlite3.Error, OSError):
            return False

    def record_outcome(
        self,
        action_id,
        verified=UNKNOWN,
        actual_model=None,
        fallback_model=None,
        cost=None,
        latency_ms=None,
        actual_skill=None,
        actual_check=None,
    ):
        """Fill in what is now known about a started action. A known value is never overwritten.

        Returns recorded, conflict, not_started, unknown_action, invalid_request, disabled or store_unavailable.
        """
        if not self.enabled:
            return "disabled"
        given = {
            "verified": None if verified == UNKNOWN else verified,
            "actual_model": None if actual_model == UNKNOWN else actual_model,
            "actual_skill": None if actual_skill == UNKNOWN else actual_skill,
            "actual_check": None if actual_check == UNKNOWN else actual_check,
            "fallback_model": fallback_model,
            "cost": cost,
            "latency_ms": latency_ms,
        }
        given = {name: value for name, value in given.items() if value is not None}
        valid = {
            "verified": lambda value: value in (PASSED, FAILED),
            "actual_model": _is_id,
            "actual_skill": _is_id,
            "actual_check": _is_id,
            "fallback_model": _is_id,
            "cost": _is_count,
            "latency_ms": _is_count,
        }
        if not _is_id(action_id) or not all(valid[name](value) for name, value in given.items()):
            return "invalid_request"
        try:
            with self._transaction() as db:
                row = _row(db, action_id)
                if row is None:
                    result = "unknown_action"
                elif not row["started"]:
                    result = "not_started"
                elif any(row[name] not in (None, UNKNOWN, value) for name, value in given.items()):
                    result = "conflict"
                else:
                    for name, value in given.items():  # names come from the fixed keys above
                        db.execute(f"UPDATE actions SET {name} = ? WHERE action_id = ?", (value, action_id))
                    result = "recorded"
            return result
        except (sqlite3.Error, OSError):
            return "store_unavailable"

    def record(self, action_id):
        """The stored record with its comparison result, or None if absent, disabled or unreadable."""
        if not self.enabled or not _is_id(action_id):
            return None
        try:
            with self._transaction() as db:
                row = _row(db, action_id)
            if row is None:
                return None
        except (sqlite3.Error, OSError):
            return None
        record = dict(row)
        del record["digest"]
        record["compared"], record["started"] = bool(record["compared"]), bool(record["started"])
        record["result"] = None  # not part of the comparison
        if record["compared"]:
            record["result"] = _result(record)
        return record
