"""Fictional decisions in temporary databases; the authenticator, clock and current state are fakes."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import owner_decisions as od  # noqa: E402

START = datetime(2030, 1, 15, 12, tzinfo=timezone.utc)
OWNER = "syn-owner"


def proposal(**overrides):
    base = {
        "schema_version": 1, "fictional": True, "proposal_id": "SYN-DEC-01", "action": "spend",
        "target": "syn/quota", "environment": "sandbox", "handoff": "SYN-HANDOFF-1", "revision": "SYN-REV-02",
        "scope": "fictional captions", "reason": "fictional request", "evidence": [{"id": "SYN-EV-1",
                                                                                    "digest": "a" * 64}],
        "expires_at": "2030-01-15T12:15:00Z", "coverage": "none", "review": None,
        "budget": {"currency": "USD", "minor_units": 500, "calls": 20}, "owner_id": OWNER, "supersedes": None,
    }
    base.update(overrides)
    return base


def review(kind, revision, **overrides):
    base = {"kind": kind, "reviewer": "syn-reviewer", "author": "syn-author", "implementer": "syn-builder",
            "verdict": "passed", "revision": revision}
    base.update(overrides)
    return base


class OwnerDecisionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "fictional decisions.db"
        self.now = START
        self.state = {
            "fictional": True, "handoff": "SYN-HANDOFF-1", "environment": "sandbox",
            "targets": {"spend syn/quota": {"revision": "SYN-REV-02", "scope": "fictional captions",
                                            "budget": {"currency": "USD", "minor_units": 500, "calls": 20},
                                            "coverage": "none"}},
            "evidence": {"SYN-EV-1": {"digest": "a" * 64, "revision": "SYN-REV-02", "environment": "sandbox",
                                      "handoff": "SYN-HANDOFF-1", "captured_at": "2030-01-15T11:00:00Z",
                                      "expires_at": "2030-01-16T00:00:00Z"}},
        }
        self.store = self.open()

    def open(self, **overrides):
        args = dict(owner_id=OWNER, authenticator={"good": OWNER, "other": "syn-intruder"}.get,
                    clock=lambda: self.now, current_state=lambda: deepcopy(self.state))
        args.update(overrides)
        return od.OwnerDecisionStore(self.path, **args)

    def refused(self, code, call, *args):
        with self.assertRaises(ValueError) as caught:
            call(*args)
        self.assertEqual(str(caught.exception), code)

    def pending(self, **overrides):
        value = self.store.submit(proposal(**overrides))["digest"]
        identity = overrides.get("proposal_id", "SYN-DEC-01")
        return identity, value, self.store.challenge(identity, value, "good")

    def approved(self):
        identity, value, nonce = self.pending()
        self.store.decide(identity, value, "approved", nonce, "good")
        return identity, value

    def assert_undecided(self, state="pending"):
        record = self.store.get("SYN-DEC-01")
        self.assertEqual((record["state"], record["receipt"]), (state, None))

    def test_category_rules(self):
        sha = "c" * 40
        for action, revision, kind in (("scope", "PLAN-3", "plan-review"), ("push-main", sha, "commit-review"),
                                       ("deploy", sha, "commit-review"), ("restart", sha, "commit-review"),
                                       ("skill-activation", "1.2.3", "version-review")):
            with self.subTest(action=action):
                good = dict(action=action, revision=revision, budget=None)
                od.validate_proposal(proposal(review=review(kind, revision), **good))
                for bad in (None, review(kind, revision, reviewer="SYN-Author"),
                            review(kind, revision, reviewer="syn-builder"), review(kind, "d" * 40),
                            review(kind, revision, verdict="held"), review("other", revision)):
                    with self.assertRaises(ValueError):
                        od.validate_proposal(proposal(review=bad, **good))
        for action in ("restart-no-code", "publication", "routing-change", "data-cleanup", "live-access"):
            od.validate_proposal(proposal(action=action, budget=None))
        for bad in (dict(action="routine"), dict(action="restart"), dict(target="/syn"), dict(target="Syn"),
                    dict(coverage="covered"), dict(evidence=[]), dict(fictional=False), dict(budget=None),
                    dict(extra="x"), dict(budget={"currency": "USD", "minor_units": 1.5, "calls": 1})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                od.validate_proposal(proposal(**bad))

    def test_identity_digest_and_nonce(self):
        identity, value, nonce = self.pending()
        self.refused("unauthenticated", self.store.decide, identity, value, "approved", nonce, "forged")
        self.refused("not-owner", self.store.decide, identity, value, "approved", nonce, "other")
        self.refused("digest-mismatch", self.store.decide, identity, "0" * 64, "approved", nonce, "good")
        self.refused("bad-nonce", self.store.decide, identity, value, "approved", "f" * 64, "good")
        self.refused("not-owner", self.store.submit, proposal(proposal_id="x", owner_id="syn-intruder"))
        self.assert_undecided()

    def test_stored_payload_altered_outside_the_store(self):
        identity, value, nonce = self.pending()
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql("UPDATE proposals SET payload = replace(payload, '500', '900')")
        self.sql("DROP TRIGGER proposal_fixed")
        self.sql("UPDATE proposals SET payload = replace(payload, '500', '900')")
        self.refused("digest-mismatch", self.store.decide, identity, value, "approved", nonce, "good")

    def sql(self, statement):
        db = sqlite3.connect(self.path)
        try:
            with db:
                db.execute(statement)
        finally:
            db.close()

    def test_state_drift_refuses_without_effect(self):
        identity, value, nonce = self.pending()
        original = deepcopy(self.state)
        target = lambda: self.state["targets"]["spend syn/quota"]
        for code, change in (
                ("stale-handoff", lambda: self.state.update(handoff="SYN-HANDOFF-2")),
                ("wrong-environment", lambda: self.state.update(environment="other")),
                ("stale-revision", lambda: target().update(revision="SYN-REV-03")),
                ("scope-changed", lambda: target().update(scope="more")),
                ("covered", lambda: target().update(coverage="covered")),
                ("over-budget", lambda: target()["budget"].update(minor_units=499)),
                ("over-budget", lambda: target()["budget"].update(calls=19)),
                ("review-invalid", lambda: target().update(require_review=True)),
                ("evidence-unavailable", lambda: self.state["evidence"].clear()),
                ("evidence-unavailable", lambda: self.state["evidence"]["SYN-EV-1"].update(revision="SYN-REV-01")),
                ("evidence-unavailable", lambda: self.state["evidence"]["SYN-EV-1"].update(digest="b" * 64)),
                ("evidence-unavailable",
                 lambda: self.state["evidence"]["SYN-EV-1"].update(expires_at="2030-01-15T12:00:00Z")),
                ("state-unavailable", lambda: self.state.update(fictional=False))):
            with self.subTest(code=code):
                self.state = deepcopy(original)
                change()
                self.refused(code, self.store.decide, identity, value, "approved", nonce, "good")
                self.assert_undecided()
        self.state = original
        self.now = START + timedelta(minutes=15)
        self.refused("expired", self.store.decide, identity, value, "approved", nonce, "good")
        self.assert_undecided()

    def test_evidence_from_another_capture_context_never_satisfies(self):
        identity, value, nonce = self.pending()
        original = deepcopy(self.state)
        for name, wrong in (("environment", "other"), ("handoff", "SYN-HANDOFF-0"),
                            ("captured_at", "2030-01-15T12:00:01Z"), ("captured_at", "2030-01-16T00:00:00Z")):
            with self.subTest(name=name, wrong=wrong):
                self.state = deepcopy(original)
                self.state["evidence"]["SYN-EV-1"][name] = wrong
                self.refused("evidence-unavailable", self.store.decide, identity, value, "approved", nonce, "good")
                self.assert_undecided()
        # A new handoff needs new evidence, even for the same revision.
        self.state = deepcopy(original)
        self.state["handoff"] = "SYN-HANDOFF-2"
        self.refused("evidence-unavailable", self.store.submit,
                     proposal(proposal_id="SYN-DEC-02", supersedes=identity, handoff="SYN-HANDOFF-2"))

    def test_replay_and_conflict(self):
        identity, value, nonce = self.pending()
        second = self.store.challenge(identity, value, "good")
        receipt = self.store.decide(identity, value, "declined", nonce, "good")
        self.now = START + timedelta(days=1)
        self.assertEqual(self.open().decide(identity, value, "declined", nonce, "good"), receipt)
        self.refused("unauthenticated", self.store.decide, identity, value, "declined", nonce, "forged")
        self.refused("conflict", self.store.decide, identity, value, "approved", nonce, "good")
        self.refused("conflict", self.store.decide, identity, value, "declined", second, "good")
        record = self.store.get(identity)
        self.assertEqual((record["state"], record["receipt"]), ("declined", receipt))
        self.assertEqual([e["event"] for e in record["journal"]].count("conflicting-decision"), 2)
        self.refused("not-approved", self.store.start, identity, value, "SYN-RUN-1")

    def test_concurrent_opposite_clicks_leave_one_receipt(self):
        identity, value, nonce = self.pending()
        second = self.store.challenge(identity, value, "good")
        barrier, results = threading.Barrier(2), []

        def click(store, choice, number):
            barrier.wait()
            try:
                results.append(store.decide(identity, value, choice, number, "good")["choice"])
            except ValueError as error:
                results.append(str(error))

        threads = [threading.Thread(target=click, args=(self.open(), choice, number))
                   for choice, number in (("approved", nonce), ("declined", second))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        record = self.store.get(identity)
        self.assertEqual(sorted(results), sorted([record["receipt"]["choice"], "conflict"]))
        self.assertEqual(record["state"], record["receipt"]["choice"])

    def test_failure_inside_the_transaction_rolls_back(self):
        identity, value, nonce = self.pending()
        self.sql("CREATE TRIGGER fail BEFORE UPDATE OF state ON proposals BEGIN SELECT RAISE(ABORT, 'x'); END")
        self.refused("storage-busy-or-failed", self.store.decide, identity, value, "approved", nonce, "good")
        self.assert_undecided()

    def test_busy_database_refuses(self):
        identity, value, nonce = self.pending()
        store = self.open(busy_timeout=0)
        holder = sqlite3.connect(self.path, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            self.refused("storage-busy-or-failed", store.decide, identity, value, "approved", nonce, "good")
        finally:
            holder.close()
        self.assert_undecided()

    def test_duplicates_and_conflicting_payloads(self):
        identity, value, nonce = self.pending()
        self.assertEqual(self.store.submit(proposal())["digest"], value)
        self.refused("duplicate-binding", self.store.submit, proposal(proposal_id="SYN-DEC-02"))
        self.refused("conflict", self.store.submit, proposal(reason="changed"))
        self.assert_undecided("held")
        self.assertEqual(self.store.get(identity)["proposal"]["reason"], "fictional request")
        self.refused("held", self.store.decide, identity, value, "approved", nonce, "good")

    def test_decided_binding_stays_closed(self):
        identity, value = self.approved()
        self.refused("conflict", self.store.submit, proposal(reason="changed"))
        record = self.store.get(identity)
        self.assertEqual((record["state"], record["digest"]), ("approved", value))
        self.now = START + timedelta(hours=1)
        self.refused("bad-supersedes", self.store.submit,
                     proposal(proposal_id="SYN-DEC-02", supersedes=identity, expires_at="2030-01-15T14:00:00Z"))
        self.refused("duplicate-binding", self.store.submit, proposal(proposal_id="SYN-DEC-02"))

    def test_supersession_needs_expiry_or_lost_handoff(self):
        identity, value, nonce = self.pending()
        later = proposal(proposal_id="SYN-DEC-02", supersedes=identity, expires_at="2030-01-15T13:00:00Z")
        self.refused("still-active", self.store.submit, later)
        self.now = START + timedelta(minutes=15)
        self.refused("duplicate-binding", self.store.submit, dict(later, supersedes=None))
        self.store.submit(later)
        self.assertEqual(self.store.get(identity)["state"], "superseded")
        self.refused("not-pending", self.store.decide, identity, value, "approved", nonce, "good")
        self.state["handoff"] = "SYN-HANDOFF-2"
        self.state["evidence"]["SYN-EV-1"]["handoff"] = "SYN-HANDOFF-2"
        self.store.submit(proposal(proposal_id="SYN-DEC-03", supersedes="SYN-DEC-02", handoff="SYN-HANDOFF-2",
                                   expires_at="2030-01-15T13:00:00Z"))
        self.assertEqual(self.store.get("SYN-DEC-02")["state"], "superseded")

    def outcome(self, identity, value, kind, **overrides):
        base = {"fictional": True, "proposal_id": identity, "digest": value, "revision": "SYN-REV-02",
                "execution_id": "SYN-RUN-1", "outcome": kind, "observed": "fictional readback",
                "attested_by": "syn-caller"}
        base.update(overrides)
        return base

    def test_start_once_then_uncertain_then_verified(self):
        identity, value = self.approved()
        self.refused("evidence-mismatch", self.store.record_outcome, self.outcome(identity, value, "verified"))
        self.store.start(identity, value, "SYN-RUN-1")
        for run in ("SYN-RUN-1", "SYN-RUN-2"):
            self.refused("not-approved", self.store.start, identity, value, run)
        for bad in (dict(execution_id="SYN-RUN-2"), dict(revision="SYN-REV-01")):
            self.refused("evidence-mismatch", self.store.record_outcome,
                         self.outcome(identity, value, "verified", **bad))
        self.refused("digest-mismatch", self.store.record_outcome, self.outcome(identity, "0" * 64, "verified"))
        self.now = START + timedelta(days=1)  # a late readback is still recordable
        self.store.record_outcome(self.outcome(identity, value, "uncertain"))
        self.refused("not-approved", self.store.start, identity, value, "SYN-RUN-2")
        self.store.record_outcome(self.outcome(identity, value, "verified"))
        self.refused("bad-transition", self.store.record_outcome, self.outcome(identity, value, "failed"))
        self.assertEqual([e["event"] for e in self.store.get(identity)["journal"]],
                         ["submitted", "approved", "started", "uncertain", "verified"])

    def test_start_rechecks_current_state(self):
        identity, value = self.approved()
        self.state["handoff"] = "SYN-HANDOFF-2"
        self.refused("stale-handoff", self.store.start, identity, value, "SYN-RUN-1")
        self.state["handoff"] = "SYN-HANDOFF-1"
        self.state["targets"]["spend syn/quota"]["budget"]["calls"] = 1
        self.refused("over-budget", self.store.start, identity, value, "SYN-RUN-1")
        self.now = START + timedelta(minutes=15)
        self.state["targets"]["spend syn/quota"]["budget"]["calls"] = 20
        self.refused("expired", self.store.start, identity, value, "SYN-RUN-1")
        self.assertEqual(self.store.get(identity)["state"], "approved")

    def test_store_requires_explicit_fictional_database_and_dependencies(self):
        self.refused("not-this-fictional-store", lambda: self.open(owner_id="syn-someone-else"))
        self.refused("dependency-required", lambda: self.open(authenticator=None))
        with self.assertRaises(TypeError):
            od.OwnerDecisionStore(self.path)
        for path in ("", ":memory:", None):
            with self.subTest(path=path), self.assertRaises(od.DecisionError):
                od.OwnerDecisionStore(path, owner_id=OWNER, authenticator=str, clock=str, current_state=str)
        self.path = self.path.with_name("foreign.db")
        self.sql("CREATE TABLE unrelated (x)")
        self.refused("not-this-fictional-store", self.open)


if __name__ == "__main__":
    unittest.main()
