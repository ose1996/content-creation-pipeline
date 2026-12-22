"""OF-031 assignment core on temporary databases. No model, service or network is touched."""
import sqlite3
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
from task_model_choice import Arm, ArmFacts, Facts, Policy, Selector  # noqa: E402

POLICY = Policy("summary", "v1", Arm("model-a", "skill-1"), Arm("model-b", "skill-1"), "check-1")
SEEN_A = ArmFacts("model-a", "skill-1", True, True, 5, 5)
SEEN_B = ArmFacts("model-b", "skill-1", True, True, 5, 5)
FACTS = Facts("check-1", 10, 10, SEEN_A, SEEN_B)


class Choice(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)
        self.path = self.dir / "choice.sqlite3"
        self.selector = Selector(self.path, enabled=True)

    def decide(self, action, policy=POLICY, facts=FACTS, **kw):
        return self.selector.decide(action, policy, facts, **kw)

    def arms(self, *actions, **kw):
        return [self.decide(action, **kw).arm for action in actions]

    def test_disabled_by_default_touches_nothing(self):
        off = Selector(self.path)
        self.assertEqual(off.decide("a", POLICY, FACTS).reason, "disabled")
        self.assertTrue(off.decide("a", POLICY, FACTS, already_attempted=True).started)
        self.assertFalse(off.mark_started("a").first)
        self.assertFalse(off.stop())
        self.assertFalse(off.release())
        self.assertEqual(off.record_outcome("a", verified="passed"), "disabled")
        self.assertIsNone(off.record("a"))
        self.assertFalse(self.path.exists())
        with self.assertRaises(ValueError):
            Selector("relative.sqlite3")

    def test_alternates_per_task_and_policy_and_survives_restart(self):
        self.assertEqual(self.arms("a", "b", "c"), ["default", "alternate", "default"])
        self.assertEqual(self.decide("d", replace(POLICY, task_type="title")).arm, "default")
        self.assertEqual(self.decide("e", replace(POLICY, version="v2")).arm, "default")
        self.selector = Selector(self.path, enabled=True)
        self.assertEqual(self.arms("b", "f"), ["alternate", "alternate"])
        self.assertEqual(self.selector.record("b")["requested_model"], "model-b")

    def test_incomplete_eligibility_is_sticky_default_without_advance(self):
        cases = {
            "check_unavailable": replace(FACTS, check="other"),
            "identity_unavailable": replace(FACTS, alternate=replace(SEEN_B, model=None)),
            "entitlement_unavailable": replace(FACTS, alternate=replace(SEEN_B, entitled=False)),
            "skill_not_allowed": replace(FACTS, default=replace(SEEN_A, skill_allowed=False)),
            "limit_unavailable": replace(FACTS, alternate=replace(SEEN_B, worst_cost=11)),
        }
        for reason, facts in cases.items():
            decision = self.decide(reason, facts=facts)
            self.assertEqual((decision.arm, decision.compared, decision.reason), ("default", False, reason))
            self.assertEqual(self.decide(reason), decision)  # better facts do not upgrade it
        for number, bad in enumerate((None, True, -1, 1.0)):
            facts = replace(FACTS, alternate=replace(SEEN_B, worst_quota=bad))
            self.assertEqual(self.decide(f"n{number}", facts=facts).reason, "limit_unavailable")
        self.assertEqual(self.decide("same", replace(POLICY, alternate=POLICY.default)).reason, "pins_changed")
        self.assertEqual(self.decide("x y").reason, "invalid_request")
        self.assertIsNone(self.selector.record("x y"))
        self.assertEqual(self.arms("a", "b"), ["default", "alternate"])

    def test_replay_conflicts_and_frozen_pins(self):
        self.arms("a", "b")
        poorer = replace(FACTS, max_cost=20, max_quota=30)
        self.assertEqual(self.decide("b", facts=poorer).arm, "alternate")
        changed = replace(POLICY, alternate=Arm("model-c", "skill-1"))
        for policy in (changed, replace(POLICY, check="check-2"), replace(POLICY, task_type="title")):
            decision = self.decide("b", policy)
            self.assertEqual((decision.arm, decision.reason), (None, "conflict"))
        self.assertEqual(self.decide("c", changed).reason, "pins_changed")
        self.assertEqual(self.arms("d"), ["default"])
        self.assertTrue(self.selector.record("b")["compared"])

    def test_concurrent_connections_assign_atomically(self):
        results, barrier = [], threading.Barrier(8)

        def run(action):
            selector = Selector(self.path, enabled=True)
            barrier.wait()
            decision = selector.decide(action, POLICY, FACTS)
            results.append((action, decision.arm, selector.mark_started(action).first))

        threads = [threading.Thread(target=run, args=(f"a{n % 4}",)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 8)
        arms = {(action, arm) for action, arm, _ in results}
        self.assertEqual(sorted(arm for _, arm in arms), ["alternate"] * 2 + ["default"] * 2)
        self.assertEqual(sorted(action for action, _, first in results if first), ["a0", "a1", "a2", "a3"])

    def test_single_start_marker_stop_and_release(self):
        self.arms("a", "running", "c", "waiting")
        self.assertTrue(self.selector.mark_started("running").first)
        self.assertEqual(self.selector.mark_started("running").reason, "already_started")
        self.assertTrue(self.selector.stop())
        self.assertEqual(self.decide("new").reason, "stopped")
        self.assertEqual(self.decide("running").arm, "alternate")
        self.assertTrue(self.selector.release())
        waiting = self.selector.record("waiting")
        self.assertEqual(
            (waiting["assigned"], waiting["effective"], waiting["requested_model"], waiting["compared"]),
            ("alternate", "default", "model-a", False),
        )
        start = self.selector.mark_started("waiting")
        self.assertEqual((start.first, start.arm, start.reason), (True, "default", "stopped"))
        self.assertEqual(self.arms("e", "f"), ["default", "alternate"])
        self.assertEqual(self.selector.mark_started("missing").reason, "unknown_action")

    def test_lost_eligibility_withdraws_only_unstarted(self):
        self.arms("a", "waiting")
        self.selector.mark_started("a")
        lost = replace(FACTS, alternate=replace(SEEN_B, entitled=False))
        self.assertTrue(self.decide("a", facts=lost).compared)
        decision = self.decide("waiting", facts=lost)
        self.assertEqual((decision.arm, decision.compared, decision.reason), ("default", False, "entitlement_unavailable"))
        self.assertEqual(self.decide("waiting"), decision)
        self.assertIsNone(self.selector.record("waiting")["result"])

    def test_already_attempted_is_not_compared_or_restarted(self):
        decision = self.decide("a", already_attempted=True)
        self.assertEqual((decision.compared, decision.reason, decision.started), (False, "already_attempted", True))
        self.assertFalse(self.selector.mark_started("a").first)
        self.assertEqual(self.arms("b"), ["default"])
        self.assertEqual(self.decide("b", already_attempted=True).reason, "already_attempted")
        self.assertFalse(self.selector.mark_started("b").first)

    def test_outcomes_reconcile_without_overwriting(self):
        record = self.selector.record_outcome
        self.arms("a", "b", "c")
        self.assertEqual(record("a", verified="passed"), "not_started")
        for action in ("a", "b", "c"):
            self.selector.mark_started(action)
        self.assertEqual(record("a"), "recorded")
        self.assertEqual(self.selector.record("a")["result"], "unknown")
        self.assertEqual(record("a", verified="passed", actual_model="unknown"), "recorded")
        self.assertEqual(self.selector.record("a")["result"], "unknown")
        for _ in range(2):
            self.assertEqual(record("a", verified="passed", actual_model="model-a", cost=3), "recorded")
        self.assertEqual(self.selector.record("a")["result"], "success")
        self.assertEqual(record("a", verified="failed", latency_ms=9), "conflict")
        self.assertIsNone(self.selector.record("a")["latency_ms"])
        self.assertEqual(record("a", cost=True), "invalid_request")

        record("b", verified="passed", actual_model="model-a", fallback_model="model-a", cost=8, latency_ms=20)
        fallback = self.selector.record("b")
        self.assertEqual(
            (fallback["assigned"], fallback["compared"], fallback["requested_model"], fallback["verified"]),
            ("alternate", True, "model-b", "passed"),
        )
        self.assertEqual((fallback["result"], fallback["cost"], fallback["latency_ms"]), ("non_success", 8, 20))
        record("c", verified="passed", actual_model="model-z")
        self.assertEqual(self.selector.record("c")["result"], "non_success")

    def test_store_failures_grant_nothing(self):
        corrupt = self.dir / "corrupt"
        corrupt.write_bytes(b"not a database" * 100)
        holder = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN EXCLUSIVE")
        for path in (corrupt, self.path, self.dir / "missing" / "db"):
            selector = Selector(path, enabled=True)
            decision = selector.decide("a", POLICY, FACTS)
            self.assertEqual(
                (decision.arm, decision.compared, decision.reason, decision.started),
                ("default", False, "store_unavailable", None),
            )
            start = selector.mark_started("a")
            self.assertEqual((start.first, start.arm, start.reason), (False, None, "store_unavailable"))
            self.assertFalse(selector.stop())
            self.assertEqual(selector.record_outcome("a", cost=1), "store_unavailable")
            self.assertIsNone(selector.record("a"))


if __name__ == "__main__":
    unittest.main()
