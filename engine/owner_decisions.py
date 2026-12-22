"""Offline SQLite core for explicitly fictional owner decision records (OF-024).

Not an approval channel: nothing here is activated, integrated or authenticated. The caller injects the clock, the
current state and an authenticator (tests use a fake). Nothing is executed, sent or retried. Anyone who can write the
database file can change it; digests only detect mismatches. See docs/owner-decisions.md.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import secrets
import sqlite3

from decision_evidence import (SCHEMA_VERSION, EvidenceError, canonical, digest, fields, integer, items, parse,
                               safe_text, sha256_hex, token, utc)

_SHA = (r"[0-9a-f]{40}", "commit-review")
_REQUEST = (r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", None)
# action: (revision form, required review kind)
ACTIONS = {
    "scope": (_REQUEST[0], "plan-review"),
    "push-main": _SHA,
    "deploy": _SHA,
    "restart": _SHA,  # activates code
    "skill-activation": (r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)", "version-review"),
    "restart-no-code": _REQUEST,
    "spend": _REQUEST,
    "publication": _REQUEST,
    "routing-change": _REQUEST,
    "data-cleanup": _REQUEST,
    "live-access": _REQUEST,
}
CHOICES = ("approved", "declined")
OUTCOMES = {"started": ("uncertain", "verified", "failed"), "uncertain": ("verified", "failed")}

_TARGET = re.compile(r"[a-z0-9]+(?:[._/:-][a-z0-9]+)*")

_SCHEMA = (
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE proposals (proposal_id TEXT PRIMARY KEY, action TEXT NOT NULL, target TEXT NOT NULL,"
    " environment TEXT NOT NULL, revision TEXT NOT NULL, digest TEXT NOT NULL, payload TEXT NOT NULL,"
    " state TEXT NOT NULL, execution_id TEXT UNIQUE)",
    "CREATE UNIQUE INDEX one_binding ON proposals (action, target, environment, revision)"
    " WHERE state != 'superseded'",
    "CREATE TABLE nonces (nonce TEXT PRIMARY KEY, proposal_id TEXT NOT NULL, digest TEXT NOT NULL,"
    " principal TEXT NOT NULL)",
    "CREATE TABLE receipts (proposal_id TEXT PRIMARY KEY, receipt TEXT NOT NULL)",
    "CREATE TABLE journal (seq INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id TEXT NOT NULL, event TEXT NOT NULL,"
    " at TEXT NOT NULL, detail TEXT NOT NULL)",
    "CREATE TRIGGER proposal_fixed BEFORE UPDATE OF proposal_id, action, target, environment, revision, digest,"
    " payload ON proposals BEGIN SELECT RAISE(ABORT, 'immutable'); END",
    *(f"CREATE TRIGGER {table}_no_{verb} BEFORE {verb.upper()} ON {table} BEGIN SELECT RAISE(ABORT, 'immutable'); END"
      for table, verb in (("proposals", "delete"), ("receipts", "update"), ("receipts", "delete"),
                          ("journal", "update"), ("journal", "delete"))),
)


class DecisionError(ValueError):
    """A refused operation. The message is a fixed code and never echoes input."""


def _budget(value):
    if value is None:
        return
    fields(value, ("currency", "minor_units", "calls"))
    if type(value["currency"]) is not str or not re.fullmatch(r"[A-Z]{3}", value["currency"]):
        raise EvidenceError("bad-currency")
    integer(value["minor_units"])
    integer(value["calls"])


def _review(review, revision, kind):
    fields(review, ("kind", "reviewer", "author", "implementer", "verdict", "revision"))
    people = [token(review[name]).casefold() for name in ("reviewer", "author", "implementer")]
    if (review["kind"] != kind or review["verdict"] != "passed" or review["revision"] != revision
            or people[0] in people[1:]):
        raise DecisionError("review-invalid")


def validate_proposal(proposal):
    """Check shape and reserved-category rules. Returns the canonical payload text."""
    payload = canonical(proposal).decode("utf-8")
    fields(proposal, ("schema_version", "fictional", "proposal_id", "action", "target", "environment", "handoff",
                      "revision", "scope", "reason", "evidence", "expires_at", "coverage", "review", "budget",
                      "owner_id", "supersedes"))
    if type(proposal["schema_version"]) is not int or proposal["schema_version"] != SCHEMA_VERSION:
        raise DecisionError("bad-schema")
    if proposal["fictional"] is not True:
        raise DecisionError("not-fictional")
    for name in ("proposal_id", "environment", "handoff", "owner_id"):
        token(proposal[name])
    action = proposal["action"]
    if type(action) is not str or action not in ACTIONS:
        raise DecisionError("unknown-action")
    form, kind = ACTIONS[action]
    target = proposal["target"]
    if type(target) is not str or len(target) > 128 or not _TARGET.fullmatch(target):
        raise DecisionError("bad-target")
    revision = proposal["revision"]
    if type(revision) is not str or not re.fullmatch(form, revision):
        raise DecisionError("bad-revision")
    if not safe_text(proposal["scope"]).strip() or not safe_text(proposal["reason"]).strip():
        raise DecisionError("incomplete")
    seen = set()
    for item in items(proposal["evidence"]):
        fields(item, ("id", "digest"))
        sha256_hex(item["digest"])
        seen.add(token(item["id"]))
    if not seen or len(seen) != len(proposal["evidence"]):
        raise DecisionError("incomplete")
    utc(proposal["expires_at"])
    if proposal["coverage"] != "none":
        raise DecisionError("covered")
    if kind:
        _review(proposal["review"], revision, kind)
    elif proposal["review"] is not None:
        _review(proposal["review"], revision, "policy-review")
    _budget(proposal["budget"])
    if action == "spend" and proposal["budget"] is None:
        raise DecisionError("incomplete")
    if proposal["supersedes"] is not None and token(proposal["supersedes"]) == proposal["proposal_id"]:
        raise DecisionError("bad-supersedes")
    return payload


class OwnerDecisionStore:
    """One fictional database. Every argument is required; there is no default path, owner or authenticator.

    authenticator(credential) -> principal ID or None
    clock() -> aware UTC datetime
    current_state() -> {"fictional": True, "handoff", "environment",
                        "targets": {"<action> <target>": {"revision", "scope", "budget", "coverage"
                                                          [, "require_review"]}},
                        "evidence": {id: {"digest", "revision", "environment", "handoff", "captured_at",
                                          "expires_at"}}}
    """

    def __init__(self, path, *, owner_id, authenticator, clock, current_state, busy_timeout=5.0):
        name = os.fspath(path) if isinstance(path, (str, os.PathLike)) else None
        if not isinstance(name, str) or not name or name == ":memory:" or name.startswith("file:"):
            raise DecisionError("explicit-path-required")
        if not all(callable(f) for f in (authenticator, clock, current_state)):
            raise DecisionError("dependency-required")
        self._path = str(Path(name).absolute())
        self._owner = token(owner_id)
        self._authenticator, self._clock, self._current_state = authenticator, clock, current_state
        self._busy_timeout = busy_timeout
        expected = {"fictional": "true", "schema_version": str(SCHEMA_VERSION), "owner_id": self._owner}
        with self._transaction(create=True) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            if not tables:
                for statement in _SCHEMA:
                    db.execute(statement)
                db.executemany("INSERT INTO meta VALUES (?, ?)", expected.items())
            elif "meta" not in tables or dict(db.execute("SELECT key, value FROM meta")) != expected:
                raise DecisionError("not-this-fictional-store")

    @contextmanager
    def _transaction(self, create=False):
        """BEGIN IMMEDIATE ... COMMIT, rolled back on any exception."""
        try:
            uri = Path(self._path).as_uri() + ("?mode=rwc" if create else "?mode=rw")
            db = sqlite3.connect(uri, uri=True, timeout=self._busy_timeout, isolation_level=None)
            try:
                db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                    db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
            finally:
                db.close()
        except sqlite3.Error:
            raise DecisionError("storage-busy-or-failed") from None

    def _now(self):
        now = self._clock()
        if not isinstance(now, datetime) or now.utcoffset() != timedelta(0):
            raise DecisionError("bad-clock")
        return now

    def _authenticate(self, credential):
        try:
            principal = self._authenticator(credential)
        except Exception:
            raise DecisionError("unauthenticated") from None
        if type(principal) is not str or not principal:
            raise DecisionError("unauthenticated")
        if principal != self._owner:
            raise DecisionError("not-owner")
        return principal

    def _state(self):
        try:
            state = self._current_state()
            canonical(state)
            fields(state, ("fictional", "handoff", "environment", "targets", "evidence"))
            if state["fictional"] is not True or type(state["targets"]) is not dict \
                    or type(state["evidence"]) is not dict:
                raise DecisionError("state-unavailable")
        except Exception:
            raise DecisionError("state-unavailable") from None
        return state

    def _require_current(self, proposal):
        """Read the clock and current state now, and refuse anything that no longer matches the proposal."""
        now, state = self._now(), self._state()
        if proposal["handoff"] != state["handoff"]:
            raise DecisionError("stale-handoff")
        if proposal["environment"] != state["environment"]:
            raise DecisionError("wrong-environment")
        current = state["targets"].get(f"{proposal['action']} {proposal['target']}")
        try:
            fields(current, ("revision", "scope", "budget", "coverage"), ("require_review",))
            _budget(current["budget"])
        except EvidenceError:
            raise DecisionError("state-unavailable") from None
        if current["revision"] != proposal["revision"]:
            raise DecisionError("stale-revision")
        if current["scope"] != proposal["scope"]:
            raise DecisionError("scope-changed")
        if current["coverage"] != "none":
            raise DecisionError("covered")
        if current.get("require_review") and proposal["review"] is None:
            raise DecisionError("review-invalid")
        asked, cap = proposal["budget"], current["budget"]
        if asked is not None and (cap is None or asked["currency"] != cap["currency"]
                                  or asked["minor_units"] > cap["minor_units"] or asked["calls"] > cap["calls"]):
            raise DecisionError("over-budget")
        if now >= utc(proposal["expires_at"]):
            raise DecisionError("expired")
        for item in proposal["evidence"]:
            entry = state["evidence"].get(item["id"])
            try:
                fields(entry, ("digest", "revision", "environment", "handoff", "captured_at", "expires_at"))
                captured, expires = utc(entry["captured_at"]), utc(entry["expires_at"])
                live = (entry["digest"] == item["digest"]
                        and all(entry[name] == proposal[name] for name in ("revision", "environment", "handoff"))
                        and captured <= now and captured < expires and now < expires)
            except EvidenceError:
                live = False
            if not live:
                raise DecisionError("evidence-unavailable")

    def _journal(self, db, proposal_id, event, detail=None):
        db.execute("INSERT INTO journal (proposal_id, event, at, detail) VALUES (?, ?, ?, ?)",
                   (proposal_id, event, self._now().isoformat(), canonical(detail or {}).decode("utf-8")))

    def _load(self, db, proposal_id, supplied_digest=None):
        """Return (proposal, digest, state, execution_id), rechecking the stored payload against its digest."""
        row = db.execute("SELECT payload, digest, state, execution_id FROM proposals WHERE proposal_id = ?",
                         (token(proposal_id),)).fetchone()
        if row is None:
            raise DecisionError("unknown-proposal")
        payload, stored, state, execution_id = row
        try:
            proposal = parse(payload)
            intact = digest(proposal) == stored and proposal["proposal_id"] == proposal_id
        except (EvidenceError, KeyError, TypeError):
            intact = False
        if not intact or (supplied_digest is not None and supplied_digest != stored):
            raise DecisionError("digest-mismatch")
        return proposal, stored, state, execution_id

    def _move(self, db, proposal_id, old, new):
        """Compare-and-set the state."""
        if db.execute("UPDATE proposals SET state = ? WHERE proposal_id = ? AND state = ?",
                      (new, proposal_id, old)).rowcount != 1:
            raise DecisionError("conflict")

    def submit(self, proposal):
        """Store an immutable proposal. An identical resubmission returns the stored one without effect.

        A different payload under a stored ID never overwrites it: an undecided proposal becomes held, a decided one
        keeps its receipt, and both journal the conflict.
        """
        payload = validate_proposal(proposal)
        proposal = parse(payload)
        if proposal["owner_id"] != self._owner:
            raise DecisionError("not-owner")
        proposal_id, value = proposal["proposal_id"], digest(proposal)
        binding = tuple(proposal[name] for name in ("action", "target", "environment", "revision"))
        with self._transaction() as db:
            row = db.execute("SELECT digest, state FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
            if row is None:
                old_id = proposal["supersedes"]
                if old_id is not None:
                    old, _, state, _ = self._load(db, old_id)
                    if tuple(old[n] for n in ("action", "target", "environment", "revision")) != binding \
                            or state not in ("pending", "held"):
                        raise DecisionError("bad-supersedes")
                    if self._now() < utc(old["expires_at"]) and old["handoff"] == self._state()["handoff"]:
                        raise DecisionError("still-active")
                    self._require_current(proposal)
                    self._move(db, old_id, state, "superseded")
                    self._journal(db, old_id, "superseded", {"by": proposal_id})
                if db.execute("SELECT 1 FROM proposals WHERE action = ? AND target = ? AND environment = ?"
                              " AND revision = ? AND state != 'superseded'", binding).fetchone():
                    raise DecisionError("duplicate-binding")
                db.execute("INSERT INTO proposals VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL)",
                           (proposal_id, *binding, value, payload))
                self._journal(db, proposal_id, "submitted", {"digest": value})
                return {"proposal_id": proposal_id, "digest": value, "state": "pending"}
            stored, state = row
            if stored == value:
                return {"proposal_id": proposal_id, "digest": stored, "state": state}
            if state == "pending":
                self._move(db, proposal_id, "pending", "held")
            self._journal(db, proposal_id, "conflicting-payload", {"digest": value})
        raise DecisionError("conflict")  # after commit, so the hold and its audit entry remain

    def challenge(self, proposal_id, supplied_digest, credential):
        """Issue a random one-proposal nonce to the authenticated owner."""
        principal = self._authenticate(credential)
        sha256_hex(supplied_digest)
        with self._transaction() as db:
            _, stored, state, _ = self._load(db, proposal_id, supplied_digest)
            if state != "pending":
                raise DecisionError("not-pending")
            nonce = secrets.token_hex(32)
            db.execute("INSERT INTO nonces VALUES (?, ?, ?, ?)", (nonce, proposal_id, stored, principal))
        return nonce

    def decide(self, proposal_id, supplied_digest, choice, nonce, credential):
        """Record one decision. Repeating the identical request returns the original receipt, even after expiry."""
        principal = self._authenticate(credential)
        sha256_hex(supplied_digest)
        token(nonce)
        if choice not in CHOICES:
            raise DecisionError("bad-choice")
        request = {"proposal_id": token(proposal_id), "digest": supplied_digest, "choice": choice,
                   "nonce": nonce, "principal": principal}
        with self._transaction() as db:
            row = db.execute("SELECT receipt FROM receipts WHERE proposal_id = ?", (proposal_id,)).fetchone()
            if row is not None:
                receipt = parse(row[0])
                if all(receipt[name] == value for name, value in request.items()):
                    return receipt
                self._journal(db, proposal_id, "conflicting-decision", {"choice": choice})
            else:
                proposal, stored, state, _ = self._load(db, proposal_id, supplied_digest)
                if state != "pending":
                    raise DecisionError("held" if state == "held" else "not-pending")
                bound = db.execute("SELECT proposal_id, digest, principal FROM nonces WHERE nonce = ?",
                                   (nonce,)).fetchone()
                if bound != (proposal_id, stored, principal):
                    raise DecisionError("bad-nonce")
                self._require_current(proposal)
                receipt = dict(request, fictional=True, decided_at=self._now().strftime("%Y-%m-%dT%H:%M:%SZ"))
                db.execute("INSERT INTO receipts VALUES (?, ?)", (proposal_id, canonical(receipt).decode("utf-8")))
                self._move(db, proposal_id, "pending", choice)
                self._journal(db, proposal_id, choice, {"digest": stored})
                return receipt
        raise DecisionError("conflict")

    def start(self, proposal_id, supplied_digest, execution_id):
        """Journal a simulated start, once, after rechecking the approval. Nothing is run."""
        sha256_hex(supplied_digest)
        token(execution_id)
        with self._transaction() as db:
            proposal, _, state, _ = self._load(db, proposal_id, supplied_digest)
            if state != "approved":
                raise DecisionError("not-approved")
            self._require_current(proposal)
            if db.execute("SELECT 1 FROM proposals WHERE execution_id = ?", (execution_id,)).fetchone():
                raise DecisionError("execution-id-used")
            self._move(db, proposal_id, "approved", "started")
            db.execute("UPDATE proposals SET execution_id = ? WHERE proposal_id = ?", (execution_id, proposal_id))
            self._journal(db, proposal_id, "started", {"execution_id": execution_id})
        return {"proposal_id": proposal_id, "execution_id": execution_id, "state": "started"}

    def record_outcome(self, evidence):
        """Journal caller-attested outcome evidence bound to the exact proposal and execution. Never retries."""
        canonical(evidence)
        fields(evidence, ("fictional", "proposal_id", "digest", "revision", "execution_id", "outcome",
                          "observed", "attested_by"))
        if evidence["fictional"] is not True:
            raise DecisionError("not-fictional")
        token(evidence["attested_by"])
        if not safe_text(evidence["observed"]).strip():
            raise DecisionError("incomplete")
        sha256_hex(evidence["digest"])
        proposal_id = token(evidence["proposal_id"])
        with self._transaction() as db:
            proposal, _, state, execution_id = self._load(db, proposal_id, evidence["digest"])
            if execution_id is None or evidence["execution_id"] != execution_id \
                    or evidence["revision"] != proposal["revision"]:
                raise DecisionError("evidence-mismatch")
            outcome = evidence["outcome"]
            if outcome not in OUTCOMES.get(state, ()):
                raise DecisionError("bad-transition")
            self._move(db, proposal_id, state, outcome)
            self._journal(db, proposal_id, outcome, evidence)
        return {"proposal_id": proposal_id, "execution_id": execution_id, "state": outcome}

    def get(self, proposal_id):
        """The stored proposal, state, receipt and journal, labelled fictional."""
        with self._transaction() as db:
            proposal, value, state, execution_id = self._load(db, proposal_id)
            receipt = db.execute("SELECT receipt FROM receipts WHERE proposal_id = ?", (proposal_id,)).fetchone()
            journal = [{"event": event, "at": at, "detail": parse(detail)} for event, at, detail in db.execute(
                "SELECT event, at, detail FROM journal WHERE proposal_id = ? ORDER BY seq", (proposal_id,))]
        return {"fictional": True, "proposal": proposal, "digest": value, "state": state,
                "execution_id": execution_id, "receipt": parse(receipt[0]) if receipt else None, "journal": journal}
