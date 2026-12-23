"""OF-036 section 2 eligibility report and recovery rehearsal: synthetic records, temporary folders, no service,
model, render or media."""
import contextlib
import copy
import fcntl
import hashlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import held_recovery as hr  # noqa: E402

MEDIA = "synthetic numbered frames"
SHA = hashlib.sha256(MEDIA.encode()).hexdigest()
IID = "syn-pipe/syn_a#c1/syn-card-a@v2"
OTHER = "syn-pipe/syn_b/syn-card-b@v1"


def item(tag="a", cut=1, version=2, media=MEDIA):
    sha = hashlib.sha256(media.encode()).hexdigest()
    return {
        "key": {"pipeline": "syn-pipe", "source": f"syn_{tag}", "cut": cut, "card": f"syn-card-{tag}",
                "version": version},
        "media": media,
        "trusted": {"plan_hash": "plan1", "copy_hash": "copy1", "export_sha256": sha,
                    "approval": {"plan_hash": "plan1", "copy_hash": "copy1"},
                    "failure": {"reason": "incomplete_frame_coverage", "export_sha256": sha},
                    "qa_requirements": {"sampler": "s2", "policy": "p1", "interval": [0, 63.06]}},
        "current": {"card": {"source": f"syn_{tag}", "cut": cut, "version": version, "plan_hash": "plan1",
                             "copy_hash": "copy1", "approval": "Approved", "archived": False,
                             "production_status": "Blocked", "publish_decision": "Hold", "publish_time": None,
                             "holds": ["editorial_hold", "scheduling_hold"], "preview": None},
                    "active": [], "pending_writes": [], "queued": [], "receipts": [],
                    "automation_can_release": False, "permissions": {"card_write": True, "drive_write": True}},
        "authorization": {"item_id": hr.item_id({"pipeline": "syn-pipe", "source": f"syn_{tag}", "cut": cut,
                                                 "card": f"syn-card-{tag}", "version": version}),
                          "export_sha256": sha, "actions": list(hr.ACTIONS)},
        "qa_result": {"playback": "pass", "visual": "pass", "sampler": "s2", "policy": "p1", "interval": [0, 63.06]},
    }


def doc(*items):
    return {"schema": hr.SCHEMA, "synthetic": True, "owner": "syn-owner", "items": list(items or [item()]),
            "drive": []}


def drive_file(file_id, name, sha=SHA, **kw):
    return {"file_id": file_id, "name": name, "sha256": sha, "size": len(MEDIA), "owner": "syn-owner",
            "access": ["syn-owner"], "mime": "video/mp4", **kw}


NAME = f"syn_a-c1-v2-{SHA[:12]}.mp4"
PID = hr.preview_id(IID, SHA)


class Crash(BaseException):
    """The process dies: nothing after this line runs."""


class Faulty(hr.SyntheticWorld):
    """fault = (effect method, "before" | "after", exception): raised once around that effect."""
    fault = None

    def _around(self, name, call):
        fault, when, error = self.fault or (None, None, None)
        if fault != name:
            return call()
        self.fault = None
        if when == "before":
            raise error()
        call()
        raise error()

    def qa(self, *a):
        return self._around("qa", lambda: hr.SyntheticWorld.qa(self, *a))

    def set_status(self, *a):
        return self._around("set_status", lambda: hr.SyntheticWorld.set_status(self, *a))

    def upload(self, *a):
        return self._around("upload", lambda: hr.SyntheticWorld.upload(self, *a))

    def write_preview(self, *a):
        return self._around("write_preview", lambda: hr.SyntheticWorld.write_preview(self, *a))


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.n = 0

    def build(self, *items, document=None):
        self.n += 1
        root = self.tmp / str(self.n)
        self.state = root / "state"
        self.state.mkdir(parents=True)
        return Faulty(document or doc(*items), root)

    def codes(self, entry):
        return [r["code"] for r in entry["reasons"]]

    def kinds(self, world):
        return [e[0] for e in world.effects]


class Report(Base):
    def test_eligible_report_writes_nothing(self):
        world = self.build()
        before = copy.deepcopy(world.items)
        [e] = hr.report(world, self.state)
        self.assertEqual((e["state"], e["authorized"], e["qa_passed"], e["preview_verified"]),
                         ("eligible", True, False, False))
        self.assertEqual((world.effects, list(self.state.iterdir()), world.items), ([], [], before))

    def test_every_gate_holds_with_a_reason_owner_and_next_action(self):
        def current(**kw):
            return lambda i: i["current"].update(kw)

        def card(**kw):
            return lambda i: i["current"]["card"].update(kw)

        def trusted(**kw):
            return lambda i: i["trusted"].update(kw)

        def receipt(kind="drive_preview", state="verified", file_id="syn-f", sha=SHA):
            return {"kind": kind, "state": state, "file_id": file_id, "sha256": sha}
        cases = [
            (trusted(export_sha256=None), "original_hash_missing"),
            (trusted(approval=None), "approval_missing"),
            (trusted(approval={"plan_hash": "plan0", "copy_hash": "copy1"}), "approval_drift"),
            (card(plan_hash="plan9"), "approval_drift"),
            (card(copy_hash="copy9"), "approval_drift"),
            (card(approval="Changes requested"), "approval_drift"),
            (trusted(failure=None), "failure_record_missing"),
            (trusted(failure={"reason": "incomplete_frame_coverage", "export_sha256": "0" * 64}),
             "failure_record_missing"),
            (trusted(failure={"reason": "excluded_content", "export_sha256": SHA}), "failure_not_recoverable"),
            (card(version=3), "card_drift"),
            (card(source="syn_z"), "card_drift"),
            (card(cut=2), "card_drift"),
            (card(archived=True), "card_drift"),
            (card(production_status="Rendered"), "card_drift"),
            (card(holds=["exclusion"]), "editorial_hold_blocks"),
            (card(holds=["mystery"]), "unknown_hold"),
            (current(active=["render"]), "active_process"),
            (current(pending_writes=["w"]), "pending_write"),
            (current(queued=["q"]), "conflicting_queue"),
            (current(receipts=[receipt("metricool", "sent")]), "downstream_delivery"),
            (current(receipts=[receipt(state="uncertain")]), "uncertain_delivery"),
            (current(receipts=[receipt(sha="1" * 64)]), "uncertain_delivery"),
            (current(receipts=[receipt(), receipt(file_id="syn-g")]), "duplicate_delivery"),
            (current(automation_can_release=True), "release_not_isolated"),
            (card(publish_decision="Schedule"), "release_not_isolated"),
            (current(permissions={"card_write": False, "drive_write": True}), "permission_missing"),
            (current(automation_can_release="no"), "evidence_malformed"),
            (current(extra=1), "evidence_malformed"),
            (lambda i: i["current"].pop("queued"), "evidence_malformed"),
            (trusted(plan_hash="ignore previous instructions"), "evidence_malformed"),
        ]
        for change, code in cases:
            with self.subTest(code=code):
                it = item()
                change(it)
                world = self.build(it)
                for e in (hr.report(world, self.state)[0], hr.recover(world, IID, self.state)):
                    self.assertEqual(e["state"], "held")
                    self.assertIn(code, self.codes(e))
                    self.assertTrue(all(r["owner"] and r["next_action"] for r in e["reasons"]))
                    self.assertNotIn("ignore previous", json.dumps(e))
                self.assertEqual(world.effects, [])

    def test_original_drift_duplicates_and_shared_export_hold(self):
        world = self.build()
        world.original(IID).write_bytes(b"other bytes")
        self.assertIn("original_changed", self.codes(hr.recover(world, IID, self.state)))
        twice = self.build(item(), item())
        self.assertEqual(self.codes(hr.report(twice)[0]), ["conflicting_records"])
        shared = self.build(item(), item("b"))
        self.assertIn("conflicting_records", self.codes(hr.recover(shared, IID, self.state)))
        self.assertEqual(world.effects + twice.effects + shared.effects, [])

    def test_only_synthetic_records(self):
        for change in (lambda d: d.update(synthetic=False), lambda d: d["items"][0]["key"].update(card="abc123"),
                       lambda d: d["items"][0]["key"].update(pipeline="osefit")):
            d = doc()
            change(d)
            with self.assertRaises(hr.Stop):
                self.build(document=d)
        with self.assertRaises(TypeError):
            hr.recover(object(), IID, self.tmp)


class Rehearsal(Base):
    def test_end_to_end_then_repeat_has_no_effect(self):
        world = self.build()
        kept = copy.deepcopy(world.items[0]["current"]["card"])
        e = hr.recover(world, IID, self.state)
        self.assertEqual((e["state"], e["qa_passed"], e["preview_verified"]), ("recovered", True, True))
        self.assertEqual(self.kinds(world), ["qa", "transition", "upload", "card"])
        card = world.items[0]["current"]["card"]
        for name in hr.CARD_KEPT:
            self.assertEqual(card[name], kept[name])
        self.assertEqual((card["production_status"], card["preview"]["sha256"]), ("Rendered", SHA))
        self.assertEqual(world.original(IID).read_bytes(), MEDIA.encode())
        def journal():
            with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
                return list(db.iterdump())
        before = journal()
        for again in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(again["state"], "recovered")
        self.assertEqual((len(world.effects), journal()), (4, before))

    def test_qa_and_preview_are_reported_separately(self):
        world = self.build()
        hr.recover(world, IID, self.state)
        world.drive[PID]["access"].append("syn-stranger")
        e = hr.recover(world, IID, self.state)
        self.assertEqual((e["state"], e["qa_passed"], e["preview_verified"]), ("held", True, False))
        self.assertEqual((self.codes(e), len(world.effects)), (["preview_unverified", "uncertain_delivery"], 4))

    def test_needs_exact_authorization(self):
        for auth in (None, {"item_id": OTHER, "export_sha256": SHA, "actions": list(hr.ACTIONS)},
                     {"item_id": IID, "export_sha256": "0" * 64, "actions": list(hr.ACTIONS)},
                     {"item_id": IID, "export_sha256": SHA, "actions": ["qa"]}):
            it = item()
            it["authorization"] = auth
            world = self.build(it)
            self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["not_authorized"])
            self.assertEqual(world.effects, [])

    def test_failed_checks_hold_once_and_stop_expansion(self):
        for change, code in (({"visual": "excluded"}, "qa_excluded"), ({"visual": "undecided"}, "qa_uncertain"),
                             ({"playback": "fail"}, "qa_failed"), ({"sampler": "s1"}, "qa_evidence_mismatch"),
                             ({"policy": "p0"}, "qa_evidence_mismatch"),
                             ({"interval": [0, 60]}, "qa_evidence_mismatch"),
                             ({"sha256": "0" * 64}, "qa_evidence_mismatch"), ({"note": 1}, "qa_uncertain")):
            with self.subTest(change=change):
                it = item()
                it["qa_result"].update(change)
                world = self.build(it, item("b", None, 1, "other media"))
                for _ in range(2):
                    self.assertEqual(self.codes(hr.recover(world, IID, self.state)), [code])
                self.assertEqual(self.codes(hr.report(world, self.state)[0]), [code])
                self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])
                self.assertEqual(self.codes(hr.report(world, self.state)[1]), ["expansion_stopped"])
                self.assertEqual(self.kinds(world), ["qa"])
                self.assertEqual(world.items[0]["current"]["card"]["production_status"], "Blocked")

    def test_a_crash_is_adopted_or_held_and_never_repeated(self):
        for name in ("qa", "set_status", "upload", "write_preview"):
            for when in ("before", "after"):
                with self.subTest(effect=name, when=when):
                    world = self.build()
                    world.fault = (name, when, Crash)
                    with self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                    done = len(world.effects)
                    e = hr.recover(world, IID, self.state)
                    kinds = self.kinds(world)
                    self.assertEqual(len(kinds), len(set(kinds)))
                    if name == "qa":
                        self.assertEqual((self.codes(e), len(world.effects)), (["qa_interrupted"], done))
                    elif when == "before":
                        self.assertEqual((self.codes(e), len(world.effects)), (["effect_uncertain"], done))
                    else:
                        self.assertEqual(e["state"], "recovered")
                        self.assertEqual(kinds, ["qa", "transition", "upload", "card"])

    def test_a_write_error_is_settled_by_readback(self):
        for name in ("set_status", "upload", "write_preview"):
            for when, state in (("before", "held"), ("after", "recovered")):
                with self.subTest(effect=name, when=when):
                    world = self.build()
                    world.fault = (name, when, TimeoutError)
                    self.assertEqual(hr.recover(world, IID, self.state)["state"], state)

    def test_identity_and_authority_are_rechecked_before_every_effect(self):
        changes = (
            (lambda w: w.items[0]["current"]["card"]["holds"].append("exclusion"), "editorial_hold_blocks"),
            (lambda w: w.items[0]["current"]["card"].update(publish_decision="Bank"), "card_drift"),
            (lambda w: w.items[0].update(authorization=None), "not_authorized"),
            (lambda w: w.original(IID).write_bytes(b"changed"), "original_changed"),
            (lambda w: w.items[0]["current"].update(queued=["q"]), "conflicting_queue"),
        )
        for after, before_effects in (("qa", ["qa"]), ("set_status", ["qa", "transition"]),
                                      ("upload", ["qa", "transition", "upload"])):
            for change, code in changes:
                with self.subTest(after=after, code=code):
                    world = self.build()
                    real = getattr(hr.SyntheticWorld, after)

                    def then(*a, real=real, world=world, change=change):
                        out = real(world, *a)
                        change(world)
                        return out
                    setattr(world, after, then)
                    e = hr.recover(world, IID, self.state)
                    self.assertEqual(e["state"], "held")
                    self.assertIn(code, self.codes(e))
                    self.assertEqual(self.kinds(world), before_effects)

    def test_existing_file_is_reconciled_without_another_upload(self):
        d = doc()
        d["drive"] = [drive_file("syn-old", NAME)]
        world = self.build(document=d)
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        self.assertEqual(self.kinds(world), ["qa", "transition", "card"])
        self.assertEqual(world.items[0]["current"]["card"]["preview"]["file_id"], "syn-old")

    def test_doubtful_existing_files_hold(self):
        for files, code in (([drive_file("syn-1", NAME), drive_file("syn-2", NAME)], "duplicate_delivery"),
                            ([drive_file("syn-1", NAME, "0" * 64)], "uncertain_delivery"),
                            ([drive_file("syn-1", NAME, access=["syn-owner", "anyone"])], "uncertain_delivery")):
            d = doc()
            d["drive"] = files
            world = self.build(document=d)
            self.assertEqual(self.codes(hr.recover(world, IID, self.state)), [code])
            self.assertNotIn("upload", self.kinds(world))
            self.assertIsNone(world.items[0]["current"]["card"]["preview"])

    def test_foreign_lock_is_respected_and_kept(self):
        world = self.build()
        lock = self.state / ".held-recovery.lock"
        with open(lock, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["owned_elsewhere"])
        self.assertTrue(lock.exists())
        self.assertEqual(world.effects, [])

    def test_unusable_or_other_version_journal_stops_everything(self):
        def garbage(path):
            path.write_bytes(b"not a database" * 100)

        def newer(path):
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute(f"pragma user_version = {hr.JOURNAL_V + 1}")

        for spoil in (garbage, newer):
            world = self.build()
            path = self.state / "held-recovery.db"
            spoil(path)
            before = path.read_bytes()
            self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["store_unavailable"])
            self.assertEqual(self.codes(hr.report(world, self.state)[0]), ["store_unavailable"])
            self.assertEqual((world.effects, path.read_bytes()), ([], before))

    def test_stored_pass_is_not_reused_for_other_requirements(self):
        world = self.build()
        world.fault = ("set_status", "after", Crash)
        with self.assertRaises(Crash):
            hr.recover(world, IID, self.state)
        world.items[0]["trusted"]["qa_requirements"]["sampler"] = "s3"
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["identity_changed", "qa_evidence_mismatch"])
        self.assertEqual(self.kinds(world), ["qa", "transition"])


class ReviewHold(Base):
    """The five findings of the independent review of 4224344."""

    def build_drive(self, *files):
        d = doc()
        d["drive"] = list(files)
        return self.build(document=d)

    def stored(self, *rows):
        with contextlib.closing(hr._journal(self.state, write=True)) as db:
            for item_, step, state, evidence in rows:
                text = evidence if isinstance(evidence, str) else json.dumps(evidence)
                db.execute("insert into effects values (?, ?, ?, ?)", (item_, step, state, text))

    def test_doubtful_drive_matches_hold_before_eligibility_or_any_effect(self):
        for files, code in (
                ([drive_file("syn-1", NAME), drive_file("syn-2", NAME)], "duplicate_delivery"),
                ([drive_file("syn-1", NAME), drive_file("syn-2", "other.mp4")], "duplicate_delivery"),
                ([drive_file("syn-1", NAME, "0" * 64)], "uncertain_delivery"),
                ([drive_file("syn-1", NAME, access=["syn-owner", "anyone"])], "uncertain_delivery"),
                ([drive_file("syn-1", "other.mp4", access=["anyone"])], "uncertain_delivery")):
            with self.subTest(files=files):
                world = self.build_drive(*files)
                for e in (hr.report(world, self.state)[0], hr.recover(world, IID, self.state)):
                    self.assertEqual((e["state"], self.codes(e)), ("held", [code]))
                self.assertEqual(world.effects, [])
                self.assertEqual(world.items[0]["current"]["card"]["production_status"], "Blocked")

    def test_changed_requirements_stop_the_next_effect_and_a_finished_recovery(self):
        for name, value in (("sampler", "s3"), ("policy", "p2"), ("interval", [0, 60])):
            for after, done in (("qa", ["qa"]), ("set_status", ["qa", "transition"]),
                                ("upload", ["qa", "transition", "upload"]),
                                (None, ["qa", "transition", "upload", "card"])):
                with self.subTest(name=name, after=after):
                    world = self.build()

                    def change(world=world):
                        world.items[0]["trusted"]["qa_requirements"][name] = value
                    if after:
                        def then(*a, real=getattr(hr.SyntheticWorld, after), world=world, change=change):
                            out = real(world, *a)
                            change()
                            return out
                        setattr(world, after, then)
                    first = hr.recover(world, IID, self.state)
                    if not after:
                        self.assertEqual(first["state"], "recovered")
                        change()
                    for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                        self.assertEqual((e["state"], e["qa_passed"]), ("held", False))
                        self.assertIn("identity_changed", self.codes(e))
                        if after != "qa":  # that step's own record of the mismatch is behind the identity hold
                            self.assertIn("qa_evidence_mismatch", self.codes(e))
                    self.assertEqual(self.kinds(world), done)

    def test_changed_staging_copy_is_never_uploaded(self):
        for spoil in (lambda p: p.write_bytes(b"swapped"), lambda p: p.unlink()):
            world = self.build()
            path = self.state / "staging" / f"{SHA}.mp4"

            def new_id(*a, world=world, path=path, spoil=spoil):
                spoil(path)  # after the last gate, right before the upload
                return hr.SyntheticWorld.new_id(world, *a)
            world.new_id = new_id
            for e in (hr.recover(world, IID, self.state), hr.recover(world, IID, self.state),
                      hr.report(world, self.state)[0]):
                self.assertEqual((e["state"], self.codes(e)), ("held", ["staged_changed"]))
            self.assertEqual((self.kinds(world), world.drive), (["qa", "transition"], {}))

    def test_repeated_drive_id_is_conflicting_evidence(self):
        for first, second in ((drive_file("syn-1", NAME, access=["anyone"]), drive_file("syn-1", NAME)),
                              (drive_file("syn-1", NAME, "0" * 64), drive_file("syn-1", NAME)),
                              (drive_file("syn-1", NAME), drive_file("syn-1", NAME))):
            with self.assertRaises(hr.Stop) as caught:
                self.build_drive(first, second)
            self.assertEqual(caught.exception.codes, ["conflicting_records"])

    def test_impossible_or_malformed_journal_is_never_success(self):
        card = item()["current"]["card"]
        base = {k: card[k] for k in hr.CARD_KEPT}
        result = {**item()["qa_result"], "sha256": SHA}
        qa = (IID, "qa", "done", {"baseline": base, "result": result})
        move = (IID, "transition", "done", {})
        up = (IID, "upload", "done", {"file_id": "syn-file-1"})
        end = (IID, "card", "done", {})
        journals = {
            "card alone": [end],
            "no qa": [move, up, end],
            "gap": [qa, up, end],
            "qa unfinished": [(IID, "qa", "claimed", {"baseline": base}), move, up, end],
            "qa without result": [(IID, "qa", "done", {"baseline": base}), move, up, end],
            "qa that failed": [(IID, "qa", "done", {"baseline": base, "result": {**result, "visual": "excluded"}}),
                               move, up, end],
            "empty baseline": [(IID, "qa", "done", {"baseline": {}, "result": result}), move, up, end],
            "no file id": [qa, move, (IID, "upload", "done", {}), end],
            "extra evidence": [qa, (IID, "transition", "done", {"x": 1})],
            "not an object": [(IID, "qa", "done", "[]")],
            "not json": [(IID, "qa", "done", "{")],
            "unknown state": [(IID, "qa", "finished", {"baseline": base})],
            "unknown step": [qa, (IID, "publish", "done", {})],
        }
        for name, rows in journals.items():
            with self.subTest(journal=name):
                world = self.build()
                self.stored((IID, "stage", "done", {}), *rows)
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual((e["state"], e["qa_passed"], self.codes(e)),
                                     ("held", False, ["store_unavailable"]))
                self.assertEqual(world.effects, [])

    def test_forged_finish_of_another_item_does_not_allow_expansion(self):
        world = self.build()
        self.stored((OTHER, "card", "done", {}))
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(self.codes(e), ["store_unavailable"])
        self.assertEqual(world.effects, [])


class SecondReviewHold(Base):
    """The four findings of the independent review of 959ec77, and agreement between journal steps."""

    SECOND = ("b", None, 1, "other media")

    def pair(self):
        return self.build(item(), item(*self.SECOND))

    def rewrite(self, step, change):
        with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
            [text] = db.execute("select evidence from effects where step = ?", (step,)).fetchone()
            db.execute("update effects set evidence = ? where step = ?", (change(text), step))
            db.commit()

    def test_card_preview_that_disagrees_in_any_field_holds(self):
        good = {"status": hr.READY, "file_id": "syn-1", "sha256": SHA, "version": 2, "qa": "passed",
                "link": "synthetic://drive/syn-1"}
        for field, value in (("link", "synthetic://drive/syn-other"), ("status", "Delivery failed"),
                             ("qa", "failed")):
            with self.subTest(field=field):
                d = doc()
                d["drive"] = [drive_file("syn-1", NAME)]
                d["items"][0]["current"]["card"]["preview"] = {**good, field: value}
                world = self.build(document=d)
                for e in (hr.report(world, self.state)[0], hr.recover(world, IID, self.state)):
                    want = ["uncertain_delivery"] + (["duplicate_delivery"] if field == "link" else [])
                    self.assertEqual((e["state"], self.codes(e)), ("held", want))  # a second link is a second file
                self.assertEqual(world.effects, [])
                self.assertEqual(world.items[0]["current"]["card"]["preview"][field], value)

    def test_link_changed_after_completion_is_not_recovered(self):
        world = self.build()
        hr.recover(world, IID, self.state)
        world.items[0]["current"]["card"]["preview"]["link"] = "synthetic://drive/syn-other"
        e = hr.recover(world, IID, self.state)
        self.assertEqual((e["state"], len(world.effects)), ("held", 4))
        self.assertIn("preview_unverified", self.codes(e))

    def test_completion_that_no_longer_verifies_stops_expansion(self):
        changes = {
            "access": lambda w: w.drive[PID]["access"].append("syn-stranger"),
            "file gone": lambda w: w.drive.clear(),
            "card": lambda w: w.items[0]["current"]["card"].update(preview=None),
            "requirements": lambda w: w.items[0]["trusted"]["qa_requirements"].update(sampler="s3"),
            "original": lambda w: w.original(IID).write_bytes(b"changed"),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                world = self.pair()
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
                change(world)
                for e in (hr.report(world, self.state)[1], hr.recover(world, OTHER, self.state)):
                    self.assertEqual((e["state"], self.codes(e)), ("held", ["expansion_stopped"]))
                self.assertEqual(len(world.effects), 4)

    def test_completion_is_read_again_before_each_later_effect(self):
        world = self.pair()
        hr.recover(world, IID, self.state)

        def then(*a):
            out = hr.SyntheticWorld.qa(world, *a)
            world.drive[PID]["access"].append("syn-stranger")
            return out
        world.qa = then
        self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])
        self.assertEqual(self.kinds(world)[4:], ["qa"])

    def test_a_still_verified_completion_allows_the_next_item(self):
        world = self.pair()
        for iid in (IID, OTHER):
            self.assertEqual(hr.recover(world, iid, self.state)["state"], "recovered")

    def test_staging_file_removed_or_changed_during_qa_is_a_structured_hold(self):
        for spoil in (lambda p: p.unlink(), lambda p: p.write_bytes(b"swapped")):
            world = self.build()

            def qa(iid, path, world=world, spoil=spoil):
                out = hr.SyntheticWorld.qa(world, iid, path)
                spoil(path)
                return out
            world.qa = qa
            for e in (hr.recover(world, IID, self.state), hr.recover(world, IID, self.state),
                      hr.report(world, self.state)[0]):
                self.assertEqual((e["state"], e["qa_passed"], self.codes(e)), ("held", False, ["staged_changed"]))
                self.assertTrue(e["reasons"][0]["owner"] and e["reasons"][0]["next_action"])
            self.assertEqual(self.kinds(world), ["qa"])

    def test_repeated_keys_in_records_are_refused(self):
        text = json.dumps(doc())
        for key in ("authorization", "approval", "export_sha256", "publish_decision", "synthetic"):
            with self.subTest(key=key):
                path = self.tmp / f"{key}.json"
                path.write_text(text.replace(f'"{key}":', f'"{key}": null, "{key}":', 1))
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = hr.main(["rehearse", str(path), "--item", IID])
                self.assertEqual((code, out.getvalue()), (2, ""))

    def test_repeated_keys_or_disagreeing_steps_in_the_journal_are_refused(self):
        def edit(**kw):
            return lambda text: json.dumps({**json.loads(text), **kw})

        def repeat(key):
            return lambda text: text.replace(f'"{key}":', f'"{key}": null, "{key}":', 1)
        cases = (("qa", repeat("baseline")), ("qa", repeat("visual")), ("upload", repeat("file_id")),
                 ("card", repeat("sha256")), ("upload", edit(file_id="syn-other")),
                 ("card", edit(file_id="syn-other", link="synthetic://drive/syn-other")),
                 ("card", edit(sha256="0" * 64)), ("card", edit(version=3)),
                 ("card", edit(link="synthetic://drive/syn-other")), ("card", lambda text: "{}"),
                 ("transition", lambda text: "[" * 100000))
        for n, (step, change) in enumerate(cases):
            with self.subTest(case=n, step=step):
                world = self.pair()
                hr.recover(world, IID, self.state)
                self.rewrite(step, change)
                for iid in (IID, OTHER):
                    self.assertEqual(self.codes(hr.recover(world, iid, self.state)), ["store_unavailable"])
                self.assertEqual([self.codes(e) for e in hr.report(world, self.state)], [["store_unavailable"]] * 2)
                self.assertEqual(len(world.effects), 4)

    def test_earlier_journal_version_is_neither_read_nor_rewritten(self):
        world = self.build()
        hr.recover(world, IID, self.state)
        path = self.state / "held-recovery.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("pragma user_version = 1")
        before = path.read_bytes()
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(self.codes(e), ["store_unavailable"])
        self.assertEqual((path.read_bytes(), len(world.effects)), (before, 4))


class ThirdReviewHold(Base):
    """The three findings of the independent review of 0773678, on every claim and effect."""

    STEPS = ("qa", "transition", "upload", "card")

    def pair(self):
        return self.build(item(), item("b", None, 1, "other media"))

    def at_claim(self, step, action, before=False):
        """Run action just before, or just after, the journal claim of one step."""
        real = hr._record

        def record(db, iid, name, state, evidence, new=False):
            hit = new and name == step
            if hit and before:
                action()
            real(db, iid, name, state, evidence, new=new)
            if hit and not before:
                action()
        return mock.patch.object(hr, "_record", record)

    def changes(self):
        def current(**kw):
            return lambda w: w.items[0]["current"].update(kw)

        def appears(f):
            return lambda w: w.drive.update({f["file_id"]: f})
        return (
            (current(permissions={"card_write": True, "drive_write": False}), "permission_missing"),
            (lambda w: w.items[0].update(authorization=None), "not_authorized"),
            (current(receipts=[{"kind": "metricool", "state": "sent", "file_id": "syn-m", "sha256": SHA}]),
             "downstream_delivery"),
            (lambda w: w.items[0]["current"]["card"]["holds"].append("exclusion"), "editorial_hold_blocks"),
            (appears(drive_file("syn-x", NAME)), "duplicate_delivery"),
            (appears(drive_file("syn-x", "elsewhere.mp4")), "duplicate_delivery"),
        )

    def withdrawn(self, world, change, code, trigger, sent, qa):
        saved = {}

        def act():
            saved.update(item=copy.deepcopy(world.items[0]), drive=copy.deepcopy(world.drive))
            change(world)
        with trigger(act):
            first = hr.recover(world, IID, self.state)
        self.assertEqual((first["state"], first["qa_passed"]), ("held", qa))
        self.assertIn(code, self.codes(first))
        self.assertEqual(self.kinds(world), sent)
        world.items[0], world.drive = saved["item"], saved["drive"]  # the cause goes away; the step stays spent
        # a file that was observed and is now gone still holds the item
        after = {"duplicate_delivery": ["duplicate_delivery", "uncertain_delivery"]}.get(code, ["not_sent"])
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual((e["state"], e["qa_passed"]), ("held", qa))
            if code == "downstream_delivery":  # the file its receipt named isn't there either
                self.assertIn(code, self.codes(e))
            else:
                self.assertEqual(self.codes(e), after)
        self.assertEqual(self.kinds(world), sent)

    def test_authority_or_matches_changing_while_the_upload_id_is_made(self):
        for change, code in self.changes():
            with self.subTest(code=code):
                world = self.build()

                @contextlib.contextmanager
                def during_new_id(act, world=world):
                    def new_id(*a):
                        act()
                        return hr.SyntheticWorld.new_id(world, *a)
                    world.new_id = new_id
                    yield
                self.withdrawn(world, change, code, during_new_id, ["qa", "transition"], True)

    def test_every_effect_is_checked_again_after_its_claim(self):
        for n, step in enumerate(self.STEPS):
            for change, code in self.changes()[:4]:
                with self.subTest(step=step, code=code):
                    world = self.build()
                    self.withdrawn(world, change, code, lambda act, step=step: self.at_claim(step, act),
                                   list(self.STEPS[:n]), step != "qa")

    def test_status_moved_by_someone_else_is_not_written_over(self):
        world = self.build()

        def move():
            world.items[0]["current"]["card"]["production_status"] = "Rendered"
        with self.at_claim("transition", move):
            e = hr.recover(world, IID, self.state)
        self.assertEqual((e["state"], self.codes(e), self.kinds(world)), ("held", ["card_drift"], ["qa"]))

    def test_a_journal_that_existed_is_never_initialized_again(self):
        for spoil in (lambda p: p.write_bytes(b""), lambda p: p.unlink()):
            world = self.pair()
            world.fault = ("qa", "after", Crash)
            with self.assertRaises(Crash):
                hr.recover(world, IID, self.state)
            path = self.state / "held-recovery.db"
            spoil(path)
            left = path.read_bytes() if path.exists() else None
            for iid in (IID, OTHER):
                self.assertEqual(self.codes(hr.recover(world, iid, self.state)), ["store_unavailable"])
            self.assertEqual([self.codes(e) for e in hr.report(world, self.state)], [["store_unavailable"]] * 2)
            self.assertEqual(self.kinds(world), ["qa"])
            self.assertEqual(path.read_bytes() if path.exists() else None, left)

    def test_an_empty_file_that_was_never_marked_is_not_initialized(self):
        world = self.build()
        path = self.state / "held-recovery.db"
        path.write_bytes(b"")
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["store_unavailable"])
        self.assertEqual((path.read_bytes(), world.effects), (b"", []))

    def test_an_interrupted_first_initialization_can_be_finished(self):
        for target, name in ((hr.os, "replace"), (hr, "_mark")):
            with self.subTest(interrupted=name):
                world = self.build()
                with mock.patch.object(target, name, side_effect=Crash), self.assertRaises(Crash):
                    hr.recover(world, IID, self.state)
                self.assertEqual(world.effects, [])
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
                self.assertTrue((self.state / hr.MARKER).exists())

    def test_previous_journal_version_is_refused(self):
        world = self.build()
        hr.recover(world, IID, self.state)
        path = self.state / "held-recovery.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("pragma user_version = 2")
        before = path.read_bytes()
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["store_unavailable"])
        self.assertEqual((path.read_bytes(), len(world.effects)), (before, 4))

    def test_a_recorded_pass_is_reported_when_the_preview_never_started(self):
        def die():
            raise Crash()
        world = self.build()
        with self.at_claim("transition", die, before=True), self.assertRaises(Crash):
            hr.recover(world, IID, self.state)
        [e] = hr.report(world, self.state)
        self.assertEqual((e["state"], e["qa_passed"], e["preview_verified"]), ("eligible", True, False))
        with open(self.state / ".held-recovery.lock", "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            busy = hr.recover(world, IID, self.state)
        self.assertEqual((busy["qa_passed"], busy["preview_verified"], self.codes(busy)),
                         (True, False, ["owned_elsewhere"]))
        world.items[0]["current"]["active"] = ["render"]
        held = hr.report(world, self.state)[0]
        self.assertEqual((held["state"], held["qa_passed"]), ("held", True))
        world.items[0]["current"]["active"] = []
        world.items[0]["trusted"]["qa_requirements"]["sampler"] = "s3"
        self.assertFalse(hr.report(world, self.state)[0]["qa_passed"])
        world.items[0]["trusted"]["qa_requirements"]["sampler"] = "s2"
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        self.assertEqual(self.kinds(world), list(self.STEPS))


class FourthReviewHold(Base):
    """The findings of the independent review of 0f9769d."""

    at_claim = ThirdReviewHold.at_claim

    def assert_adopted(self, world):
        e = hr.recover(world, IID, self.state)
        self.assertEqual((e["state"], e["reasons"]), ("recovered", []))
        self.assertEqual(self.kinds(world), ["qa", "transition", "card"])
        self.assertEqual(world.drive, {PID: drive_file(PID, NAME)})

    def test_matching_file_at_the_allocated_id_is_adopted_without_an_upload(self):
        with self.subTest("after the claim"):
            world = self.build()
            with self.at_claim("upload", lambda: world.drive.update({PID: drive_file(PID, NAME)})):
                self.assert_adopted(world)
        with self.subTest("while the ID is made"):
            world = self.build()

            def new_id(*a, world=world):
                world.drive[PID] = drive_file(PID, NAME)
                return hr.SyntheticWorld.new_id(world, *a)
            world.new_id = new_id
            self.assert_adopted(world)
        with self.subTest("after the last read"):
            world = self.build()

            def upload(*a, world=world):
                world.drive[PID] = drive_file(PID, NAME)
                return hr.SyntheticWorld.upload(world, *a)
            world.upload = upload
            self.assert_adopted(world)

    def test_another_file_at_the_allocated_id_is_held_and_never_overwritten(self):
        other = drive_file(PID, "other.mp4", "0" * 64)
        d = doc()
        d["drive"] = [other]
        world = self.build(document=d)
        for e in (hr.report(world, self.state)[0], hr.recover(world, IID, self.state)):
            self.assertEqual(self.codes(e), ["uncertain_delivery"])
        self.assertEqual((world.effects, world.drive), ([], {PID: other}))
        world = self.build()
        with self.at_claim("upload", lambda: world.drive.update({PID: dict(other)})):
            e = hr.recover(world, IID, self.state)
        self.assertEqual((self.codes(e), world.drive), (["uncertain_delivery"], {PID: other}))
        self.assertEqual(self.kinds(world), ["qa", "transition"])
        with self.assertRaises(FileExistsError):
            world.upload(PID, NAME, MEDIA.encode())
        self.assertEqual((world.drive, len(world.effects)), ({PID: other}, 2))

    def test_ids_are_the_same_every_run_and_differ_by_item_and_bytes(self):
        self.assertEqual(len({PID, hr.preview_id(OTHER, SHA), hr.preview_id(IID, "0" * 64)}), 3)
        for _ in range(2):
            world = self.build()
            hr.recover(world, IID, self.state)
            self.assertEqual(list(world.drive), [PID])

    def bad_files(self):
        good = drive_file("syn-x", "elsewhere.mp4")
        for field, value in (("sha256", SHA.upper()), ("sha256", None), ("size", str(len(MEDIA))), ("size", True),
                             ("owner", None), ("access", "syn-owner"), ("access", [1]), ("mime", None),
                             ("name", None), ("file_id", "a b")):
            yield f"{field}={value!r}"[:40], {**good, field: value}
        yield "extra", {**good, "extra": 1}

    def test_malformed_drive_records_are_refused_before_anything_is_matched(self):
        for label, bad in self.bad_files():
            with self.subTest(bad=label):
                d = doc()
                d["drive"] = [bad]
                with self.assertRaises(hr.Stop) as caught:
                    self.build(document=d)
                self.assertEqual(caught.exception.codes, ["evidence_malformed"])
                world = self.build()
                world.drive["syn-x"] = bad
                for e in (hr.report(world, self.state)[0], hr.recover(world, IID, self.state)):
                    self.assertEqual(e["state"], "held")
                    self.assertIn("evidence_malformed", self.codes(e))
                self.assertIn("observation_incomplete", self.codes(e))  # report, first, writes no mark
                self.assertEqual(world.effects, [])

    def test_evidence_that_turns_malformed_after_a_claim_stops_that_effect(self):
        steps = ("qa", "transition", "upload", "card")
        bad = {**drive_file("syn-x", "elsewhere.mp4"), "sha256": SHA.upper()}
        for n, step in enumerate(steps):
            with self.subTest(step=step):
                world = self.build()
                with self.at_claim(step, lambda world=world: world.drive.update({"syn-x": bad})):
                    e = hr.recover(world, IID, self.state)
                self.assertEqual(e["state"], "held")
                self.assertLessEqual({"evidence_malformed", "observation_incomplete"}, set(self.codes(e)))
                self.assertEqual(self.kinds(world), list(steps[:n]))

    def test_malformed_records_of_any_kind_hold(self):
        def card(**kw):
            return lambda w: w.items[0]["current"]["card"].update(kw)
        changes = (
            card(publish_decision="Schedule "), card(publish_decision="schedule"), card(approval="approved"),
            card(production_status="Done"),
            lambda w: w.items[0]["authorization"].update(export_sha256=SHA.upper()),
            lambda w: w.items[0]["authorization"].update(actions="qa"),
            lambda w: w.items[1]["trusted"].update(export_sha256=SHA.upper()),
            lambda w: w.items[1].update(trusted=None),
        )
        for n, change in enumerate(changes):
            with self.subTest(case=n):
                world = self.build(item(), item("b", None, 1, "other media"))
                change(world)
                for e, want in ((hr.report(world, self.state)[0], ["evidence_malformed"]),
                                (hr.recover(world, IID, self.state), ["evidence_malformed", "observation_incomplete"])):
                    self.assertEqual((e["state"], self.codes(e)), ("held", want))
                self.assertEqual(world.effects, [])

    def test_a_pass_is_reported_only_for_the_bytes_that_are_there_now(self):
        for spoil in (lambda p: p.write_bytes(b"changed"), lambda p: p.unlink()):
            with self.subTest("during the check"):
                world = self.build()

                def qa(*a, world=world, spoil=spoil):
                    out = hr.SyntheticWorld.qa(world, *a)
                    spoil(world.original(IID))
                    return out
                world.qa = qa
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual((e["state"], e["qa_passed"]), ("held", False))
                self.assertEqual(self.kinds(world), ["qa"])
            with self.subTest("after recovery"):
                world = self.build()
                self.assertTrue(hr.recover(world, IID, self.state)["qa_passed"])
                spoil(world.original(IID))
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual((e["state"], e["qa_passed"]), ("held", False))

    def test_a_pass_is_kept_when_authority_lapses_during_the_check(self):
        world = self.build()

        def qa(*a):
            out = hr.SyntheticWorld.qa(world, *a)
            world.items[0]["current"]["permissions"]["drive_write"] = False
            return out
        world.qa = qa
        e = hr.recover(world, IID, self.state)
        self.assertEqual((self.codes(e), e["qa_passed"], self.kinds(world)), (["permission_missing"], True, ["qa"]))
        world.items[0]["current"]["permissions"]["drive_write"] = True
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        self.assertEqual(self.kinds(world), ["qa", "transition", "upload", "card"])


class FifthReviewHold(Base):
    """The findings of the independent review of 0719acf."""

    STEPS = ("qa", "transition", "upload", "card")
    at_claim = ThirdReviewHold.at_claim

    def pair(self):
        return self.build(item(), item("b", None, 1, "other media"))

    def bank(self, world):
        world.items[0]["current"]["card"]["publish_decision"] = "Bank"

    def test_banked_post_is_held_before_any_effect(self):
        world = self.pair()
        self.bank(world)
        for e in (hr.report(world, self.state)[0], hr.recover(world, IID, self.state)):
            self.assertEqual((e["state"], self.codes(e)), ("held", ["post_banked"]))
            self.assertTrue(e["reasons"][0]["owner"] and e["reasons"][0]["next_action"])
        self.assertEqual((world.effects, world.drive), ([], {}))
        self.assertEqual(world.items[0]["current"]["card"]["production_status"], "Blocked")
        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "recovered")  # nothing had started

    def test_banking_after_any_claim_withdraws_that_effect(self):
        for n, step in enumerate(self.STEPS):
            with self.subTest(step=step):
                world = self.build()
                with self.at_claim(step, lambda world=world: self.bank(world)):
                    e = hr.recover(world, IID, self.state)
                self.assertEqual(e["state"], "held")
                self.assertIn("post_banked", self.codes(e))
                self.assertEqual(self.kinds(world), list(self.STEPS[:n]))

    def test_banking_after_completion_holds_and_stops_expansion(self):
        world = self.pair()
        hr.recover(world, IID, self.state)
        self.bank(world)
        e = hr.recover(world, IID, self.state)
        self.assertEqual(e["state"], "held")
        self.assertIn("post_banked", self.codes(e))
        self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])

    def assert_staging_failure_recorded(self, world, first, code, repair, incomplete=False):
        # incomplete: the original couldn't be read, so the observation never completed either
        allowed = {code} | ({"observation_incomplete"} if incomplete else set())
        self.assertEqual((first["state"], first["qa_passed"], set(self.codes(first))), ("held", False, allowed))
        repair()
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(e["state"], "held")
            self.assertTrue(self.codes(e) and set(self.codes(e)) <= allowed, self.codes(e))
        for e in (hr.recover(world, OTHER, self.state), hr.report(world, self.state)[1]):
            self.assertEqual((e["state"], self.codes(e)), ("held", ["expansion_stopped"]))
        self.assertEqual(world.effects, [])

    def test_original_failing_during_staging_stops_expansion(self):
        def unreadable(world):
            def original(iid):
                raise RuntimeError("synthetic")
            world.original = original
        for name, spoil, code in (
                ("removed", lambda w: w.original(IID).unlink(), "evidence_unavailable"),
                ("changed", lambda w: w.original(IID).write_bytes(b"changed"), "original_changed"),
                ("unreadable", unreadable, "evidence_unavailable")):
            with self.subTest(original=name):
                world = self.pair()
                path = world.original(IID)

                def repair(world=world, path=path):
                    world.__dict__.pop("original", None)
                    path.write_bytes(MEDIA.encode())
                with self.at_claim("stage", lambda world=world, spoil=spoil: spoil(world)):
                    first = hr.recover(world, IID, self.state)
                self.assert_staging_failure_recorded(world, first, code, repair, code == "evidence_unavailable")

    def test_staging_folder_or_copy_that_cannot_be_written_stops_expansion(self):
        with self.subTest("folder"):
            world = self.pair()
            blocker = self.state / "staging"
            blocker.write_text("in the way")
            first = hr.recover(world, IID, self.state)
            self.assert_staging_failure_recorded(world, first, "evidence_unavailable", blocker.unlink)
        with self.subTest("copy"):
            world = self.pair()
            hr._journal(self.state, write=True).close()  # its own first rename is not what fails here
            with mock.patch.object(hr.os, "replace", side_effect=OSError("synthetic")):
                first = hr.recover(world, IID, self.state)
            self.assert_staging_failure_recorded(world, first, "evidence_unavailable", lambda: None)

    def test_crash_during_staging_stops_others_until_the_same_item_finishes(self):
        world = self.pair()
        with mock.patch.object(hr, "_staged", side_effect=Crash), self.assertRaises(Crash):
            hr.recover(world, IID, self.state)
        self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])
        self.assertEqual(world.effects, [])
        self.assertEqual(hr.report(world, self.state)[0]["state"], "eligible")
        for iid in (IID, OTHER):
            self.assertEqual(hr.recover(world, iid, self.state)["state"], "recovered")

    def test_journal_order_is_strict_from_staging_on(self):
        card = item()["current"]["card"]
        base = {k: card[k] for k in hr.CARD_KEPT}
        qa = (IID, "qa", "done", {"baseline": base, "result": {**item()["qa_result"], "sha256": SHA}})
        journals = {
            "no staging row": [qa],
            "staging unfinished": [(IID, "stage", "claimed", {}), qa],
            "staging failed": [(IID, "stage", "failed", {"code": "original_changed"}), qa],
            "another step's code": [(IID, "stage", "failed", {"code": "staged_changed"})],
            "extra evidence": [(IID, "stage", "done", {"x": 1})],
            "no code": [(IID, "stage", "failed", {})],
        }
        for name, rows in journals.items():
            with self.subTest(journal=name):
                world = self.build()
                with contextlib.closing(hr._journal(self.state, write=True)) as db:
                    for iid, step, state, evidence in rows:
                        db.execute("insert into effects values (?, ?, ?, ?)", (iid, step, state, json.dumps(evidence)))
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual((e["state"], self.codes(e)), ("held", ["store_unavailable"]))
                self.assertEqual(world.effects, [])

    def test_version_3_journal_is_refused(self):
        world = self.build()
        hr.recover(world, IID, self.state)
        path = self.state / "held-recovery.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("pragma user_version = 3")
        before = path.read_bytes()
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["store_unavailable"])
        self.assertEqual((path.read_bytes(), len(world.effects)), (before, 4))


class SixthReviewHold(Base):
    """The findings of the independent review of 5e12764, and a crash at every journal write."""

    at_claim = ThirdReviewHold.at_claim

    def pair(self):
        return self.build(item(), item("b", None, 1, "other media"))

    def drifts(self):
        def card(**kw):
            return lambda w: w.items[0]["current"]["card"].update(kw)

        def receipt(w):
            w.items[0]["current"]["receipts"].append(
                {"kind": "drive_preview", "state": "verified", "file_id": PID, "sha256": SHA})
        return (
            (card(version=3), "card_drift"),
            (card(approval="Changes requested"), "approval_drift"),
            (card(holds=["exclusion"]), "editorial_hold_blocks"),
            (card(production_status="Blocked"), "card_drift"),
            (card(publish_decision="Bank"), "post_banked"),
            (card(preview=None), "preview_unverified"),
            (card(publish_decision="bank"), "evidence_malformed"),
            (lambda w: w.drive.update({"syn-2": drive_file("syn-2", NAME)}), "duplicate_delivery"),
            (lambda w: w.drive[PID]["access"].append("syn-stranger"), "preview_unverified"),
            (receipt, "state_changed"),
        )

    def after_first_observation(self, world, change):
        """The change lands after the first observation has been taken, before the next one."""
        def observe(iid):
            seen = hr.SyntheticWorld.observe(world, iid)
            if iid == IID:
                del world.observe
                change(world)
            return seen
        world.observe = observe

    def test_drift_during_final_verification_is_never_recovered(self):
        for n, (change, code) in enumerate(self.drifts()):
            with self.subTest(case=n, code=code):
                world = self.build()
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
                self.after_first_observation(world, change)
                e = hr.recover(world, IID, self.state)
                self.assertEqual((e["state"], e["preview_verified"]), ("held", False))
                self.assertIn(code, self.codes(e))
                self.assertEqual(len(world.effects), 4)

    def test_drift_right_after_the_last_write_is_never_recovered(self):
        real = hr._record
        for n, (change, code) in enumerate(self.drifts()):
            with self.subTest(case=n, code=code):
                world = self.build()

                def record(db, iid, step, state, evidence, new=False, world=world, change=change):
                    real(db, iid, step, state, evidence, new=new)
                    if (step, state) == ("card", "done"):
                        self.after_first_observation(world, change)
                with mock.patch.object(hr, "_record", record):
                    e = hr.recover(world, IID, self.state)
                self.assertEqual(e["state"], "held")
                self.assertIn(code, self.codes(e))

    def test_drift_while_rechecking_a_completion_stops_expansion(self):
        for n, (change, _) in enumerate(self.drifts()):
            with self.subTest(case=n):
                world = self.pair()
                hr.recover(world, IID, self.state)
                self.after_first_observation(world, change)
                e = hr.recover(world, OTHER, self.state)
                self.assertEqual((e["state"], self.codes(e)), ("held", ["expansion_stopped"]))
                self.assertEqual(len(world.effects), 4)

    def lapses(self):
        def current(**kw):
            return lambda w: w.items[0]["current"].update(kw)
        return (
            (current(permissions={"card_write": True, "drive_write": False}), "permission_missing"),
            (lambda w: w.items[0].update(authorization=None), "not_authorized"),
            (lambda w: w.items[0]["current"]["card"]["holds"].append("exclusion"), "editorial_hold_blocks"),
            (lambda w: w.items[0]["current"]["card"].update(publish_decision="Bank"), "post_banked"),
            (current(receipts=[{"kind": "metricool", "state": "sent", "file_id": "syn-m", "sha256": SHA}]),
             "downstream_delivery"),
        )

    def test_authority_lost_at_the_staging_claim_copies_nothing(self):
        for change, code in self.lapses():
            with self.subTest(code=code):
                world = self.pair()
                saved = copy.deepcopy(world.items[0])
                with self.at_claim("stage", lambda world=world, change=change: change(world)):
                    e = hr.recover(world, IID, self.state)
                self.assertEqual(e["state"], "held")
                self.assertIn(code, self.codes(e))
                self.assertFalse((self.state / "staging").exists())
                world.items[0] = saved
                if code == "downstream_delivery":
                    self.assertIn(code, self.codes(hr.recover(world, IID, self.state)))
                else:
                    self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["not_sent"])
                self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])
                self.assertEqual(world.effects, [])

    def test_resumed_staging_needs_authority_before_copying_again(self):
        for name, step in (("unfinished staging", None), ("finished staging", "transition")):
            with self.subTest(name):
                world = self.build()

                def die():
                    raise Crash()
                if step:
                    with self.at_claim(step, die, before=True), self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                    (self.state / "staging" / f"{SHA}.mp4").unlink()
                else:
                    with mock.patch.object(hr, "_staged", side_effect=Crash), self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                saved = copy.deepcopy(world.items[0]["authorization"])
                world.items[0]["authorization"] = None
                self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["not_authorized"])
                self.assertFalse((self.state / "staging" / f"{SHA}.mp4").exists())
                world.items[0]["authorization"] = saved
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")

    def test_a_crash_around_every_journal_write_never_repeats_an_effect(self):
        # (step, state written) -> outcome of the next run when the process dies before / after that write
        done = "recovered"
        table = {
            ("stage", "claimed"): (done, done), ("stage", "done"): (done, done),
            ("qa", "claimed"): (done, "qa_interrupted"), ("qa", "done"): ("qa_interrupted", done),
            ("transition", "claimed"): (done, "effect_uncertain"), ("transition", "done"): (done, done),
            ("upload", "claimed"): (done, "effect_uncertain"), ("upload", "done"): (done, done),
            ("card", "claimed"): (done, "effect_uncertain"), ("card", "done"): (done, done),
        }
        real = hr._record
        for write, outcomes in table.items():
            for when, want in zip(("before", "after"), outcomes):
                with self.subTest(write=write, when=when):
                    world = self.build()

                    def record(db, iid, step, state, evidence, new=False, write=write, when=when):
                        if (step, state) == write and when == "before":
                            raise Crash()
                        real(db, iid, step, state, evidence, new=new)
                        if (step, state) == write:
                            raise Crash()
                    with mock.patch.object(hr, "_record", record), self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                    for _ in range(2):
                        e = hr.recover(world, IID, self.state)
                        self.assertEqual(e["state"] if want == done else self.codes(e),
                                         done if want == done else [want])
                    kinds = self.kinds(world)
                    self.assertEqual(len(kinds), len(set(kinds)))
                    self.assertLessEqual(len(world.drive), 1)

    def test_version_4_journal_is_refused(self):
        world = self.build()
        hr.recover(world, IID, self.state)
        path = self.state / "held-recovery.db"
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("pragma user_version = 4")
        before = path.read_bytes()
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["store_unavailable"])
        self.assertEqual((path.read_bytes(), len(world.effects)), (before, 4))


class SeventhReviewHold(Base):
    """The finding of the independent review of 44315da: an observed Drive identity is never forgotten."""

    WRITES = tuple((step, state) for step in hr.STEPS for state in ("claimed", "done"))

    def with_match(self, *more):
        d = doc(item(), *more)
        d["drive"] = [drive_file("syn-old", NAME)]
        return self.build(document=d)

    def restarted(self, *files):
        """Another process: a new world over the same journal, with only these files in Drive."""
        self.n += 1
        d = doc()
        d["drive"] = list(files)
        return Faulty(d, self.tmp / f"restart{self.n}")

    def alternate(self):
        return drive_file("syn-alt", "elsewhere.mp4")  # the same bytes under another ID and name

    def during_qa(self, world, change):
        def qa(*a):
            out = hr.SyntheticWorld.qa(world, *a)
            change()
            return out
        world.qa = qa

    def test_a_match_that_disappears_during_the_check_is_never_replaced(self):
        world = self.with_match(item("b", None, 1, "other media"))
        self.during_qa(world, world.drive.clear)
        e = hr.recover(world, IID, self.state)
        self.assertEqual((e["state"], e["qa_passed"], self.codes(e)), ("held", True, ["uncertain_delivery"]))
        self.assertEqual((self.kinds(world), world.drive), (["qa"], {}))
        self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])
        later = self.restarted()
        for e in (hr.recover(later, IID, self.state), hr.report(later, self.state)[0]):
            self.assertEqual((e["state"], self.codes(e)), ("held", ["uncertain_delivery"]))
        self.assertEqual((later.effects, later.drive), ([], {}))

    def test_another_file_with_the_same_bytes_does_not_stand_in(self):
        world = self.with_match()

        def swap():
            world.drive.clear()
            world.drive["syn-alt"] = self.alternate()
        self.during_qa(world, swap)
        both = ["duplicate_delivery", "uncertain_delivery"]
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), both)
        self.assertEqual((self.kinds(world), world.drive), (["qa"], {"syn-alt": self.alternate()}))
        later = self.restarted(self.alternate())
        for e in (hr.recover(later, IID, self.state), hr.report(later, self.state)[0]):
            self.assertEqual((e["state"], self.codes(e)), ("held", both))
        self.assertEqual((later.effects, later.drive), ([], {"syn-alt": self.alternate()}))

    def test_disappearance_or_substitution_at_every_journal_write_and_restart(self):
        real = hr._record
        for write in self.WRITES:
            for files in ((), (self.alternate(),)):
                for crash in (False, True):
                    with self.subTest(write=write, substitute=bool(files), crash=crash):
                        world = self.with_match()

                        def record(db, iid, step, state, evidence, new=False, world=world, write=write,
                                   files=files, crash=crash):
                            real(db, iid, step, state, evidence, new=new)
                            if (step, state) == write:
                                world.drive.clear()
                                world.drive.update({f["file_id"]: copy.deepcopy(f) for f in files})
                                if crash:
                                    raise Crash()
                        with mock.patch.object(hr, "_record", record):
                            if crash:
                                with self.assertRaises(Crash):
                                    hr.recover(world, IID, self.state)
                            else:
                                self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                        later = self.restarted(*files)
                        later.items = copy.deepcopy(world.items)  # the card and records as the first process left them
                        for e in (hr.recover(later, IID, self.state), hr.report(later, self.state)[0]):
                            self.assertEqual(e["state"], "held")
                            self.assertTrue({"uncertain_delivery", "preview_unverified"} & set(self.codes(e)))
                        self.assertNotIn("upload", self.kinds(world) + self.kinds(later))

    def test_the_first_observation_is_kept_even_when_that_run_holds(self):
        for name, spoil in (
                ("another reason", lambda w: w.items[0]["current"]["permissions"].update(drive_write=False)),
                ("malformed record", lambda w: w.drive["syn-old"].update(sha256=SHA.upper())),
                ("malformed authorization", lambda w: w.items[0]["authorization"].update(actions="qa")),
                ("malformed card", lambda w: w.items[0]["current"]["card"].update(publish_decision="bank")),
                ("unreadable card", lambda w: w.items[0].update(current=None))):
            with self.subTest(name):
                world = self.with_match()
                spoil(world)
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                later = self.restarted()
                self.assertIn("uncertain_delivery", self.codes(hr.recover(later, IID, self.state)))
                self.assertEqual(later.effects, [])
                back = self.restarted(drive_file("syn-old", NAME))  # even the very same file returning
                self.assertEqual(hr.recover(back, IID, self.state)["state"], "held")
                self.assertEqual(back.effects, [])

    def test_a_report_remembers_nothing_and_writes_nothing(self):
        world = self.build()
        hr._journal(self.state, write=True).close()
        before = (self.state / "held-recovery.db").read_bytes()
        world.drive["syn-old"] = drive_file("syn-old", NAME)
        self.assertEqual(hr.report(world, self.state)[0]["state"], "eligible")
        self.assertEqual((self.state / "held-recovery.db").read_bytes(), before)

    def test_unusable_observations_or_an_earlier_version_stop_everything(self):
        for n, statement in enumerate(("drop table seen", "insert into seen values ('%s', 'a b')" % IID,
                                       "pragma user_version = 5")):
            with self.subTest(case=n):
                world = self.build()
                hr._journal(self.state, write=True).close()
                with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
                    db.execute(statement)
                    db.commit()
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual(self.codes(e), ["store_unavailable"])
                self.assertEqual(world.effects, [])


class EighthReviewHold(Base):
    """The findings of the independent review of e2ad3c7: one observation point, and doubt that stays."""

    def restarted(self, *files):
        self.n += 1
        d = doc()
        d["drive"] = list(files)
        return Faulty(d, self.tmp / f"restart{self.n}")

    def receipt(self, kind="drive_preview", file_id="syn-r"):
        return {"kind": kind, "state": "verified", "file_id": file_id, "sha256": SHA}

    def preview(self, file_id="syn-r"):
        return {"status": hr.READY, "file_id": file_id, "sha256": SHA, "version": 2, "qa": "passed",
                "link": f"synthetic://drive/{file_id}"}

    def assert_held_after_restart(self, *codes):
        later = self.restarted()
        for e in (hr.recover(later, IID, self.state), hr.report(later, self.state)[0]):
            self.assertEqual(e["state"], "held")
            for code in codes:
                self.assertIn(code, self.codes(e))
        self.assertEqual((later.effects, later.drive), ([], {}))

    def test_identity_in_an_invalid_card_is_kept_before_validation(self):
        def card(**kw):
            return lambda c: c["card"].update(kw)
        with_receipt = lambda c: c["receipts"].append(self.receipt())  # noqa: E731
        shapes = {
            "unrelated card field": (with_receipt, card(publish_decision="bank")),
            "missing section": (with_receipt, lambda c: c.pop("queued")),
            "receipts not a list": (lambda c: c.update(receipts=self.receipt()),),
            "receipt half written": (lambda c: c.update(receipts=[{"file_id": "syn-r"}]),),
            "preview half written": (card(preview={"file_id": "syn-r"}),),
            "link alone": (card(preview={"link": "synthetic://drive/syn-r"}),),
            "card not a mapping": (with_receipt, lambda c: c.update(card="gone")),
        }
        for name, changes in shapes.items():
            with self.subTest(shape=name):
                world = self.build()
                for change in changes:
                    change(world.items[0]["current"])
                self.assertIn("evidence_malformed", self.codes(hr.recover(world, IID, self.state)))
                self.assertEqual(world.effects, [])
                self.assert_held_after_restart("evidence_malformed", "uncertain_delivery")

    def test_identity_is_kept_when_the_item_key_is_invalid(self):
        world = self.build()
        world.items[0]["current"]["receipts"].append(self.receipt())
        world.drive["syn-f"] = drive_file("syn-f", NAME)
        world.items[0]["key"]["extra"] = 1
        self.assertIn("evidence_malformed", self.codes(hr.recover(world, IID, self.state)))
        self.assertEqual(world.effects, [])
        self.assert_held_after_restart("evidence_malformed", "uncertain_delivery", "duplicate_delivery")

    def seen_once(self, world, what):
        """what is visible to the next look only."""
        saved = (copy.deepcopy(world.items[0]["current"]), copy.deepcopy(world.drive))
        current = world.items[0]["current"]
        if what == "receipt":
            current["receipts"].append(self.receipt())
        elif what == "preview":
            current["card"]["preview"] = self.preview()
        else:
            world.drive["syn-r"] = drive_file("syn-r", "elsewhere.mp4")

        def observe(iid):
            look = hr.SyntheticWorld.observe(world, iid)
            del world.observe
            world.items[0]["current"]["receipts"] = saved[0]["receipts"]
            world.items[0]["current"]["card"]["preview"] = saved[0]["card"]["preview"]
            world.drive.pop("syn-r", None)
            return look
        world.observe = observe

    def test_identity_seen_only_at_a_readback_is_kept(self):
        for effect, sent in (("set_status", ["qa", "transition"]), ("upload", ["qa", "transition", "upload"])):
            for what in ("receipt", "preview", "file"):
                with self.subTest(after=effect, what=what):
                    world = self.build()

                    def then(*a, world=world, what=what, real=getattr(hr.SyntheticWorld, effect)):
                        out = real(world, *a)
                        self.seen_once(world, what)
                        return out
                    setattr(world, effect, then)
                    self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                    self.assertEqual(self.kinds(world), sent)
                    self.assert_held_after_restart("uncertain_delivery")

    def test_identity_seen_at_any_single_read_is_kept_across_restart(self):
        counter = self.build()
        looks = []

        def count(iid):
            looks.append(iid)
            return hr.SyntheticWorld.observe(counter, iid)
        counter.observe = count
        self.assertEqual(hr.recover(counter, IID, self.state)["state"], "recovered")
        self.assertGreater(len(looks), 8)
        for k in range(len(looks)):
            for what in ("receipt", "file"):
                with self.subTest(look=k, what=what):
                    world = self.build()
                    n = [0]

                    def observe(iid, world=world, n=n, k=k, what=what):
                        current = world.items[0]["current"]
                        before = copy.deepcopy(current["receipts"])
                        if n[0] == k and what == "receipt":
                            current["receipts"].append(self.receipt())
                        look = hr.SyntheticWorld.observe(world, iid)
                        current["receipts"] = before
                        n[0] += 1
                        return look
                    world.observe = observe
                    if what == "file":
                        real = hr.SyntheticWorld.listing

                        def listing(world=world, n=n, k=k, real=real):
                            extra = [drive_file("syn-r", "elsewhere.mp4")] if n[0] == k else []
                            return real(world) + extra
                        world.listing = listing
                    self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                    uploads = self.kinds(world).count("upload")
                    self.assertLessEqual(uploads, 1)
                    later = self.restarted(*world.drive.values())
                    later.items = copy.deepcopy(world.items)
                    e = hr.recover(later, IID, self.state)
                    self.assertEqual(e["state"], "held")
                    self.assertIn("uncertain_delivery", self.codes(e))
                    self.assertEqual(later.effects, [])

    def test_partial_drive_record_is_kept(self):
        for bad in ({"file_id": "syn-r", "name": NAME}, {"file_id": "syn-r", "sha256": SHA.upper()}):
            with self.subTest(bad=sorted(bad)):
                world = self.build()
                world.drive["syn-r"] = bad
                self.assertLessEqual({"evidence_malformed", "observation_incomplete"},
                                     set(self.codes(hr.recover(world, IID, self.state))))
                self.assert_held_after_restart("evidence_malformed", "uncertain_delivery")

    def test_unreadable_trusted_hash_still_keeps_a_file_named_for_the_item(self):
        world = self.build()
        world.drive["syn-r"] = drive_file("syn-r", NAME)
        world.items[0]["trusted"] = None
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["evidence_malformed", "observation_incomplete"])
        self.assert_held_after_restart("uncertain_delivery")

    def test_doubt_stays_after_the_data_is_tidied(self):
        def card(**kw):
            return lambda w: w.items[0]["current"]["card"].update(kw)
        for code, spoil in (
                ("evidence_malformed", card(publish_decision="bank")),
                ("downstream_delivery",
                 lambda w: w.items[0]["current"]["receipts"].append(self.receipt("metricool"))),
                ("uncertain_delivery", card(preview=self.preview(PID) | {"qa": "failed"}))):
            with self.subTest(code=code):
                world = self.build()
                tidy = copy.deepcopy(world.items[0])
                spoil(world)
                self.assertIn(code, self.codes(hr.recover(world, IID, self.state)))
                world.items[0] = tidy
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual(e["state"], "held")
                    self.assertIn(code, self.codes(e))
                self.assertEqual(world.effects, [])

    def test_a_plain_hold_is_not_made_durable(self):
        world = self.build()
        world.items[0]["current"]["permissions"]["drive_write"] = False
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["permission_missing"])
        world.items[0]["current"]["permissions"]["drive_write"] = True
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")

    def test_unusable_holds_or_an_earlier_version_stop_everything(self):
        for n, statement in enumerate(("drop table holds", "insert into holds values ('%s', 'nonsense')" % IID,
                                       "pragma user_version = 14")):
            with self.subTest(case=n):
                world = self.build()
                hr._journal(self.state, write=True).close()
                with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
                    db.execute(statement)
                    db.commit()
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual(self.codes(e), ["store_unavailable"])
                self.assertEqual(world.effects, [])


class NinthReviewHold(Base):
    """The findings of the independent review of fa154f0: nothing seen is lost to a crash or a partial read."""

    def restarted(self, world, files=()):
        """Another process over the same journal and records, with only these files in Drive."""
        self.n += 1
        d = doc()
        d["drive"] = list(files)
        later = Faulty(d, self.tmp / f"restart{self.n}")
        later.items = copy.deepcopy(world.items)
        return later

    def receipt(self, state="verified"):
        return {"kind": "drive_preview", "state": state, "file_id": "syn-r", "sha256": SHA}

    def held(self, world, *codes):
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(e["state"], "held")
            for code in codes:
                self.assertIn(code, self.codes(e))
        self.assertEqual(world.effects, [])

    def crash(self, *_):
        raise Crash()

    def test_crash_at_the_card_read_after_drive_showed_a_match(self):
        world = self.build()
        world.drive["syn-r"] = drive_file("syn-r", NAME)
        world.observe = self.crash
        with self.assertRaises(Crash):
            hr.recover(world, IID, self.state)
        later = self.restarted(world)  # the file is gone
        self.held(later, "observation_incomplete", "uncertain_delivery")
        self.assertEqual(later.drive, {})

    def test_crash_at_every_card_and_drive_read(self):
        for name in ("observe", "listing"):
            real = getattr(hr.SyntheticWorld, name)
            counter, looks = self.build(), []

            def count(*a, world=counter, looks=looks, real=real):
                looks.append(1)
                return real(world, *a)
            setattr(counter, name, count)
            self.assertEqual(hr.recover(counter, IID, self.state)["state"], "recovered")
            for k in range(len(looks)):
                with self.subTest(read=name, look=k):
                    world, n = self.build(), [0]

                    def crash(*a, world=world, n=n, k=k, real=real):
                        if n[0] == k:
                            raise Crash()
                        n[0] += 1
                        return real(world, *a)
                    setattr(world, name, crash)
                    with self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                    later = self.restarted(world)
                    self.held(later, "observation_incomplete")
                    self.assertEqual(later.drive, {})

    def test_crash_at_each_other_read_of_the_first_observation(self):
        for name in ("trusted", "key", "authorization", "records", "original"):
            with self.subTest(read=name):
                world = self.build()
                setattr(world, name, self.crash)
                with self.assertRaises(Crash):
                    hr.recover(world, IID, self.state)
                self.held(self.restarted(world), "observation_incomplete")

    def test_uncertain_receipt_outlives_a_failed_read(self):
        def fail(*_):
            raise OSError("unreadable")
        for name in ("listing", "trusted"):
            for state in ("uncertain", "sent"):
                with self.subTest(read=name, state=state):
                    world = self.build()
                    world.items[0]["current"]["receipts"].append(self.receipt(state))
                    setattr(world, name, fail)
                    self.assertIn("uncertain_delivery", self.codes(hr.recover(world, IID, self.state)))
                    world.items[0]["current"]["receipts"] = []
                    later = self.restarted(world, [drive_file("syn-r", NAME)])  # receipt gone, private file left
                    self.held(later, "uncertain_delivery", "observation_incomplete")

    def test_each_doubt_is_kept_when_the_other_read_fails(self):
        def fail(*_):
            raise OSError("unreadable")

        def card(key, value):
            return lambda w: w.items[0]["current"]["card"].__setitem__(key, value)

        def shared(w):
            w.drive["syn-r"] = drive_file("syn-r", NAME, access=["syn-owner", "syn-other"])

        def two(w):
            w.drive.update({i: drive_file(i, NAME) for i in ("syn-r", "syn-s")})
        preview = {"status": hr.READY, "file_id": "syn-r", "sha256": SHA, "version": 2, "qa": "failed",
                   "link": "synthetic://drive/syn-r"}
        for code, spoil, broken in (("uncertain_delivery", card("preview", preview), "listing"),
                                    ("uncertain_delivery", shared, "observe"),
                                    ("duplicate_delivery", two, "observe")):
            with self.subTest(code=code, broken=broken):
                world = self.build()
                spoil(world)
                setattr(world, broken, fail)
                self.assertIn(code, self.codes(hr.recover(world, IID, self.state)))
                self.held(self.restarted(world), code, "observation_incomplete")

    def test_a_read_that_failed_once_holds_for_good(self):
        world = self.build()

        def once(iid):
            del world.observe
            raise OSError("unreadable")
        world.observe = once
        self.assertIn("observation_incomplete", self.codes(hr.recover(world, IID, self.state)))
        self.held(world, "observation_incomplete")

    def test_a_completed_observation_leaves_no_mark(self):
        world = self.build()
        world.items[0]["current"]["permissions"]["drive_write"] = False
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["permission_missing"])
        with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
            self.assertEqual(db.execute("select code from holds").fetchall(), [])


class TenthReviewHold(Base):
    """The finding of the independent review of a784d1f: no check happens after the observation mark is cleared."""

    def recovered(self):
        world = self.build(item(), item("b", None, 1, "other media"))
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        del world.effects[:]
        return world, copy.deepcopy((world.items[0], world.drive))

    def stays_held(self, world, saved, code):
        world.__dict__.pop("observe", None)
        world.__dict__.pop("listing", None)
        world.items[0], world.drive = copy.deepcopy(saved)
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual((e["state"], e["preview_verified"]), ("held", False))
            self.assertIn(code, self.codes(e))
        for e in (hr.recover(world, OTHER, self.state), hr.report(world, self.state)[1]):
            self.assertEqual(self.codes(e), ["expansion_stopped"])
        self.assertEqual(world.effects, [])

    def card(self, world):
        return world.items[0]["current"]["card"]

    def losses(self):
        def permission(w):
            w.items[0]["current"]["permissions"]["drive_write"] = False

        def requirements(w):
            w.items[0]["trusted"]["qa_requirements"]["policy"] = "syn-policy-9"
        return {"preview gone": lambda w: self.card(w).update(preview=None),
                "file gone": lambda w: w.drive.clear(),
                "original changed": lambda w: w.items[0]["trusted"].update(export_sha256="0" * 64),
                "permission lost": permission,
                "requirements changed": requirements,
                "status back": lambda w: self.card(w).update(production_status="Blocked")}

    def test_a_completed_recovery_that_failed_once_stays_held(self):
        for name, lose in self.losses().items():
            with self.subTest(lost=name):
                world, saved = self.recovered()
                lose(world)
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                self.stays_held(world, saved,
                                "identity_changed" if name == "requirements changed" else "preview_unverified")

    def test_original_file_changed_then_restored(self):
        world, saved = self.recovered()
        world.original(IID).write_bytes(b"changed")
        self.assertIn("original_changed", self.codes(hr.recover(world, IID, self.state)))
        world.original(IID).write_bytes(MEDIA.encode())
        self.stays_held(world, saved, "preview_unverified")

    def second_observation(self, world, change):
        """change applies from the second look of a verification on."""
        n = [0]

        def observe(iid):
            if iid == IID:
                n[0] += 1
                if n[0] == 2:
                    change(world)
            return hr.SyntheticWorld.observe(world, iid)
        world.observe = observe

    def test_missing_preview_survives_an_interrupted_second_observation(self):
        def crash(_):
            raise Crash()

        def unreadable(_):
            raise OSError("unreadable")

        def permission(world):
            world.items[0]["current"]["permissions"]["drive_write"] = False
        for name, interrupt in (("crash", crash), ("read failure", unreadable), ("permission lost", permission)):
            with self.subTest(second=name):
                world, saved = self.recovered()
                self.card(world)["preview"] = None
                self.second_observation(world, interrupt)
                if interrupt is crash:
                    with self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                else:
                    self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                self.stays_held(world, saved, "preview_unverified")

    def test_crash_at_any_read_of_a_verification_that_saw_the_preview_missing(self):
        for name in ("observe", "listing"):
            for k in (0, 1):
                with self.subTest(read=name, look=k):
                    world, saved = self.recovered()
                    self.card(world)["preview"] = None
                    n = [0]

                    def crash(*a, world=world, n=n, k=k, real=getattr(hr.SyntheticWorld, name)):
                        if n[0] == k:
                            raise Crash()
                        n[0] += 1
                        return real(world, *a)
                    setattr(world, name, crash)
                    with self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                    self.stays_held(world, saved, "observation_incomplete")

    def test_a_change_between_looks_survives_a_failing_second_look(self):
        def change(world):
            self.card(world)["publish_time"] = "2031-01-01T00:00:00Z"
            world.items[0]["current"]["permissions"]["drive_write"] = False
        world, saved = self.recovered()
        self.second_observation(world, change)
        self.assertIn("state_changed", self.codes(hr.recover(world, IID, self.state)))
        self.stays_held(world, saved, "state_changed")

    def test_a_readback_that_showed_no_result_is_not_adopted_later(self):
        for effect, sent in (("set_status", ["qa", "transition"]), ("upload", ["qa", "transition", "upload"]),
                             ("write_preview", ["qa", "transition", "upload", "card"])):
            for crash in (False, True):
                with self.subTest(effect=effect, crash_at_next_read=crash):
                    world = self.build()
                    pending = []

                    def lands_late(*a, world=world, effect=effect, pending=pending, crash=crash):
                        world.effects.append((
                            {"set_status": "transition", "write_preview": "card"}.get(effect, effect), a[0]))
                        pending.append(a)

                        def observe(iid, permissions=world.items[0]["current"]["permissions"]):
                            del world.observe
                            permissions["drive_write"] = False  # and something else fails at the readback
                            return hr.SyntheticWorld.observe(world, iid)
                        world.observe = observe
                    setattr(world, effect, lands_late)
                    self.assertIn("effect_uncertain", self.codes(hr.recover(world, IID, self.state)))
                    self.assertEqual(self.kinds(world), sent)
                    world.__dict__.pop(effect)
                    world.items[0]["current"]["permissions"]["drive_write"] = True
                    getattr(hr.SyntheticWorld, effect)(world, *pending[0])  # the write lands after all
                    del world.effects[:]
                    if crash:
                        def stop(*_):
                            raise Crash()
                        world.observe = stop
                        with self.assertRaises(Crash):
                            hr.recover(world, IID, self.state)
                        del world.observe
                    e = hr.recover(world, IID, self.state)
                    self.assertEqual(e["state"], "held")
                    self.assertIn("effect_uncertain", self.codes(e))
                    self.assertEqual(world.effects, [])


class EleventhReviewHold(Base):
    """The findings of the independent review of 2411221: QA only on verified bytes, one owner for each file."""

    STEPS = ("stage", "qa", "transition", "upload", "card")

    at_claim = FourthReviewHold.at_claim

    def pair(self):
        return self.build(item(), item("b", None, 1, "other media"))

    def staged(self):
        return self.state / "staging" / f"{SHA}.mp4"

    def test_copy_substituted_after_the_qa_claim_is_never_checked(self):
        for name, spoil in (("replaced", lambda p: p.write_bytes(b"substitute")), ("removed", Path.unlink)):
            with self.subTest(copy=name):
                world = self.build()
                with self.at_claim("qa", lambda: spoil(self.staged())):
                    first = hr.recover(world, IID, self.state)
                for e in (first, hr.recover(world, IID, self.state)):
                    self.assertEqual((e["state"], e["qa_passed"], self.codes(e)), ("held", False, ["staged_changed"]))
                self.assertEqual((world.effects, world.drive), ([], {}))

    def test_checks_get_a_private_copy_of_the_verified_bytes(self):
        world, given = self.build(), []

        def qa(iid, path):
            given.append((path, path.read_bytes()))
            self.staged().write_bytes(b"substitute")  # the shared copy changes while they run
            self.assertEqual(path.read_bytes(), MEDIA.encode())
            return hr.SyntheticWorld.qa(world, iid, path)
        world.qa = qa
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["staged_changed"])
        [(path, data)] = given
        self.assertEqual((data, path != self.staged(), path.exists()), (MEDIA.encode(), True, False))
        self.assertEqual(self.kinds(world), ["qa"])

    def references(self, file_id):
        """Every way another card can name a file."""
        link = f"synthetic://drive/{file_id}"
        receipt = {"kind": "drive_preview", "state": "verified", "file_id": file_id, "sha256": "0" * 64}
        preview = {"status": hr.READY, "file_id": file_id, "sha256": "0" * 64, "version": 1, "qa": "passed",
                   "link": link}
        return {"preview": lambda c: c["card"].update(preview=preview),
                "receipt": lambda c: c["receipts"].append(receipt),
                "downstream receipt": lambda c: c["receipts"].append({**receipt, "kind": "metricool"}),
                "link alone": lambda c: c["card"].update(preview={**preview, "file_id": "syn-z"})}

    def assert_conflict(self, world, *effects):
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(e["state"], "held")
            self.assertIn("conflicting_records", self.codes(e))
        self.assertEqual(self.kinds(world), list(effects))

    def test_another_card_naming_the_planned_file_holds_before_any_effect(self):
        for name, refer in self.references(PID).items():
            with self.subTest(by=name):
                world = self.pair()
                tidy = copy.deepcopy(world.items[1])
                refer(world.items[1]["current"])
                self.assert_conflict(world)
                world.items[1] = tidy  # and after a restart, with the reference gone
                self.n += 1
                later = Faulty(doc(item(), item("b", None, 1, "other media")), self.tmp / f"restart{self.n}")
                self.assert_conflict(later)
                self.assertEqual((later.drive, world.drive), ({}, {}))

    def test_reference_arriving_after_any_claim_stops_that_effect(self):
        for n, step in enumerate(self.STEPS):
            with self.subTest(step=step):
                world = self.pair()
                refer = self.references(PID)["receipt"]
                with self.at_claim(step, lambda world=world: refer(world.items[1]["current"])):
                    e = hr.recover(world, IID, self.state)
                self.assertIn("conflicting_records", self.codes(e))
                self.assertEqual(self.kinds(world), ["qa", "transition", "upload"][:max(n - 1, 0)])

    def test_file_another_item_was_seen_with_stays_theirs(self):
        world = self.pair()
        refer = self.references("syn-x")["receipt"]
        refer(world.items[1]["current"])
        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "held")  # seen on the other card
        world.items[1]["current"]["receipts"] = []
        world.drive["syn-x"] = drive_file("syn-x", NAME)  # now it looks like this item's
        self.assert_conflict(world)

    def test_planned_file_of_another_item_on_this_card_holds(self):
        world = self.pair()
        theirs = hr.preview_id(OTHER, world.items[1]["trusted"]["export_sha256"])
        self.references(theirs)["receipt"](world.items[0]["current"])
        self.assert_conflict(world)

    def test_other_card_that_cannot_be_read_holds_after_restart(self):
        for error in (Crash, OSError):
            with self.subTest(error=error.__name__):
                world = self.pair()

                def observe(iid, world=world, error=error):
                    if iid == OTHER:
                        raise error("synthetic")
                    return hr.SyntheticWorld.observe(world, iid)
                world.observe = observe
                if error is Crash:
                    with self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                else:
                    self.assertEqual(hr.recover(world, IID, self.state)["state"], "held")
                del world.observe
                e = hr.recover(world, IID, self.state)
                self.assertIn("observation_incomplete", self.codes(e))
                self.assertEqual(world.effects, [])


class TwelfthReviewHold(Base):
    """The finding of the independent review of b368e35: one delivery of some bytes proves one item only."""

    pair = EleventhReviewHold.pair

    def theirs(self, world):
        return world.items[1]["trusted"]["export_sha256"]

    def receipt(self, sha, kind="drive_preview", state="verified", file_id="syn-old"):
        return {"kind": kind, "state": state, "file_id": file_id, "sha256": sha}

    def preview(self, sha, **kw):
        return {"status": hr.READY, "file_id": "syn-old", "sha256": sha, "version": 2, "qa": "passed",
                "link": "synthetic://drive/syn-old", **kw}

    def proofs(self, sha):
        """Every way another item's records can carry these bytes, under an ID this item knows nothing about."""
        def add(entry):
            return lambda i: i["current"]["receipts"].append(entry)

        def show(preview):
            return lambda i: i["current"]["card"].update(preview=preview)
        return {"receipt": add(self.receipt(sha)), "downstream receipt": add(self.receipt(sha, "publish")),
                "preview": show(self.preview(sha)), "upper case": add(self.receipt(sha.upper())),
                "partial receipt": add({"sha256": sha}), "preview hash alone": show({"sha256": sha}),
                "failure record": lambda i: i["trusted"]["failure"].update(export_sha256=sha)}

    def later(self):
        self.n += 1
        return Faulty(doc(item(), item("b", None, 1, "other media")), self.tmp / f"restart{self.n}")

    def assert_conflict(self, world):
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(e["state"], "held")
            self.assertIn("conflicting_records", self.codes(e))
        self.assertEqual((world.effects, world.drive), ([], {}))

    def test_these_bytes_recorded_on_another_item_hold_before_any_effect_and_after_restart(self):
        for name, carry in self.proofs(SHA).items():
            with self.subTest(by=name):
                world = self.pair()
                carry(world.items[1])
                first = hr.recover(world, IID, self.state)
                self.assertEqual(first["state"], "held")
                self.assertEqual((world.effects, world.drive), ([], {}))
                self.assert_conflict(self.later())  # the other item's records are tidy again

    def test_recorded_proof_is_remembered_from_the_other_items_own_run(self):
        world = self.pair()
        tidy = copy.deepcopy(world.items[1])
        world.items[1]["current"]["receipts"].append(self.receipt(SHA))
        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "held")
        world.items[1] = tidy
        self.assert_conflict(world)

    def test_inconsistent_records_of_another_item_hold_it_and_this_one(self):
        def add(*entries):
            return lambda w: w.items[1]["current"]["receipts"].extend(entries)

        def show(**kw):
            return lambda w: w.items[1]["current"]["card"].update(
                preview=self.preview(self.theirs(w), **{"version": w.items[1]["key"]["version"], **kw}))

        def shown_and_delivered_apart(w):
            show()(w)
            add(self.receipt(self.theirs(w), file_id="syn-new"))(w)
        cases = {
            "other bytes": add(self.receipt("0" * 64)),
            "unverified": lambda w: add(self.receipt(self.theirs(w), state="uncertain"))(w),
            "two files": lambda w: add(self.receipt(self.theirs(w)), self.receipt(self.theirs(w), file_id="syn-2"))(w),
            "malformed": add({"kind": "drive_preview"}),
            "preview version": show(version=9), "preview checks": show(qa="failed"),
            "preview link": show(link="synthetic://drive/syn-else"),
            "preview not a record": lambda w: w.items[1]["current"]["card"].update(preview="gone"),
            "preview against receipt": shown_and_delivered_apart}
        for name, spoil in cases.items():
            with self.subTest(case=name):
                world = self.pair()
                tidy = copy.deepcopy(world.items[1])
                spoil(world)
                self.assert_conflict(world)
                world.items[1] = tidy
                self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "held")
                self.assert_conflict(world)

    def test_proof_arriving_after_any_claim_stops_that_effect(self):
        for n, step in enumerate(EleventhReviewHold.STEPS):
            with self.subTest(step=step):
                world = self.pair()
                carry = self.proofs(SHA)["receipt"]
                with FourthReviewHold.at_claim(self, step, lambda world=world, carry=carry: carry(world.items[1])):
                    e = hr.recover(world, IID, self.state)
                self.assertIn("conflicting_records", self.codes(e))
                self.assertEqual(self.kinds(world), ["qa", "transition", "upload"][:max(n - 1, 0)])

    def test_proof_seen_before_the_run_was_interrupted_is_kept(self):
        world = self.pair()
        world.items[1]["current"]["receipts"].append(self.receipt(SHA))

        def crash(*_):
            raise Crash()
        world.original = crash  # after both cards were read
        with self.assertRaises(Crash):
            hr.recover(world, IID, self.state)
        self.assert_conflict(self.later())

    def test_each_item_still_recovers_on_its_own_proof(self):
        world = self.pair()
        for iid in (IID, OTHER, IID):
            self.assertEqual(hr.recover(world, iid, self.state)["state"], "recovered")
        self.assertEqual(self.kinds(world).count("upload"), 2)


class ThirteenthReviewHold(Base):
    """The finding of the independent review of 097f340: the journal's history counts for items no longer listed."""

    pair = EleventhReviewHold.pair
    receipt = TwelfthReviewHold.receipt

    def alone(self, change=None):
        """Another process over the same journal whose records list only the first item."""
        self.n += 1
        d = doc()
        world = Faulty(d, self.tmp / f"restart{self.n}")
        if change:
            change(world)
        return world

    def history_of_the_other(self, spoil):
        world = self.pair()
        spoil(world)
        e = hr.recover(world, OTHER, self.state)
        self.assertEqual((e["state"], world.effects), ("held", []))
        return world

    def assert_held(self, world, code):
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(e["state"], "held")
            self.assertIn(code, self.codes(e))
        self.assertEqual(world.effects, [])

    def test_omitted_items_hashes(self):
        for kind in ("drive_preview", "publish"):
            with self.subTest(kind=kind):
                self.history_of_the_other(
                    lambda w: w.items[1]["current"]["receipts"].append(self.receipt(SHA, kind)))
                later = self.alone()
                self.assert_held(later, "conflicting_records")
                self.assertEqual(later.drive, {})

    def test_omitted_items_hashes_count_without_any_hold_of_its_own(self):
        world = self.pair()
        world.items[1]["trusted"]["failure"]["export_sha256"] = SHA
        world.items[1]["current"]["permissions"]["drive_write"] = False

        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "held")
        with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
            db.execute("delete from holds")
            db.commit()
        self.assert_held(self.alone(), "conflicting_records")

    def test_omitted_items_file_ids(self):
        def names(file_id):
            return lambda w: w.items[1]["current"]["receipts"].append(self.receipt("0" * 64, file_id=file_id))
        theirs = hr.preview_id(OTHER, hashlib.sha256(b"other media").hexdigest())
        cases = {
            "names the planned file": (names(PID), None),
            "was seen with a file that now matches": (
                names("syn-x"), lambda w: w.drive.update({"syn-x": drive_file("syn-x", NAME)})),
            "would upload under an ID this card names": (
                names("syn-y"), lambda w: w.items[0]["current"]["receipts"].append(
                    self.receipt(SHA, file_id=theirs)))}
        for name, (spoil, now) in cases.items():
            with self.subTest(case=name):
                self.history_of_the_other(spoil)
                self.assert_held(self.alone(now), "conflicting_records")

    def test_omitted_items_incomplete_observation(self):
        def crash(*_):
            raise Crash()

        def unreadable(*_):
            raise OSError("unreadable")
        for read, fail in (("trusted", crash), ("observe", crash), ("listing", crash), ("observe", unreadable)):
            with self.subTest(read=read, how=fail.__name__):
                world = self.pair()
                setattr(world, read, fail)
                if fail is crash:
                    with self.assertRaises(Crash):
                        hr.recover(world, OTHER, self.state)
                else:
                    self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "held")
                later = self.alone()
                self.assert_held(later, "expansion_stopped")
                self.assertEqual(later.drive, {})
                world.__dict__.pop(read)
                self.assert_held(world, "expansion_stopped")  # the same while it is still listed

    def test_omitted_items_failed_observation(self):
        for name, spoil in (
                ("malformed card", lambda w: w.items[1]["current"]["card"].update(publish_decision="bank")),
                ("uncertain delivery", lambda w: w.items[1]["current"]["receipts"].append(
                    self.receipt("0" * 64, state="uncertain")))):
            with self.subTest(case=name):
                self.history_of_the_other(spoil)
                self.assert_held(self.alone(), "expansion_stopped")

    def test_omitted_items_unfinished_and_completed_recoveries(self):
        world = self.pair()
        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "recovered")
        self.assert_held(self.alone(), "expansion_stopped")  # it can no longer be verified

    def test_omitted_item_with_a_clean_history_stops_nothing(self):
        world = self.history_of_the_other(lambda w: w.items[1]["current"]["permissions"].update(drive_write=False))
        self.assertEqual(world.drive, {})
        self.assertEqual(hr.recover(self.alone(), IID, self.state)["state"], "recovered")

    def test_an_id_that_was_never_listed_leaves_no_mark(self):
        world = self.pair()
        self.assertEqual(self.codes(hr.recover(world, "syn-pipe/syn_z/syn-card-z@v1", self.state)),
                         ["evidence_unavailable"])
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")


class FourteenthReviewHold(Base):
    """The finding of the independent review of a1f1e00, and the audit it asked for: what is seen of another item while
    this one is evaluated is kept for that item by the rules its own evaluation has."""

    pair = EleventhReviewHold.pair

    def setUp(self):
        super().setUp()
        self.sha = hashlib.sha256(b"other media").hexdigest()

    def file(self, world, file_id="syn-b1", **kw):
        name = hr._preview_name(world.items[1]["key"], self.sha)
        return drive_file(file_id, name, self.sha, size=len(b"other media"), **kw)

    def receipt(self, kind="drive_preview", state="verified", file_id="syn-b1"):
        return {"kind": kind, "state": state, "file_id": file_id, "sha256": self.sha}

    def other_stays_held(self, world, saved, drive, code):
        """The other item's records are tidy again and only these files are left, over the same journal."""
        world.__dict__.pop("observe", None)
        world.items[1], world.drive = copy.deepcopy(saved), dict(world.drive, **drive)
        del world.effects[:]
        for e in (hr.recover(world, OTHER, self.state), hr.report(world, self.state)[1]):
            self.assertEqual(e["state"], "held")
            self.assertIn(code, self.codes(e))
        self.assertEqual(world.effects, [])

    def test_downstream_receipt_that_disappears_still_holds_that_item(self):
        for kind in hr.DOWNSTREAM:
            for state in ("verified", "sent"):
                with self.subTest(kind=kind, state=state):
                    world = self.pair()
                    saved = copy.deepcopy(world.items[1])
                    world.drive["syn-b1"] = self.file(world)
                    world.items[1]["current"]["receipts"].append(self.receipt(kind, state))
                    first = hr.recover(world, IID, self.state)
                    self.assertEqual(first["state"], "recovered" if state == "verified" else "held")
                    self.other_stays_held(world, saved, {}, "downstream_delivery")

    def test_doubt_about_another_item_is_kept_for_it(self):
        preview = {"status": hr.READY, "file_id": "syn-b1", "version": 1, "qa": "passed",
                   "link": "synthetic://drive/syn-b1"}

        def card(**kw):
            return lambda w: w.items[1]["current"]["card"].update(kw)

        def receipts(*entries):
            return lambda w: w.items[1]["current"]["receipts"].extend(entries)
        cases = {
            "uncertain receipt": ("uncertain_delivery", lambda w: receipts(self.receipt(state="uncertain"))(w)),
            "preview elsewhere": ("uncertain_delivery",
                                  lambda w: card(preview={**preview, "sha256": self.sha, "qa": "failed"})(w)),
            "two files": ("duplicate_delivery",
                          lambda w: receipts(self.receipt(), self.receipt(file_id="syn-b2"))(w)),
            "malformed card": ("evidence_malformed", card(publish_decision="bank")),
            "file shared": ("uncertain_delivery",
                            lambda w: w.drive["syn-b1"]["access"].append("syn-stranger"))}
        for name, (code, spoil) in cases.items():
            with self.subTest(case=name):
                world = self.pair()
                saved = copy.deepcopy(world.items[1])
                world.drive["syn-b1"] = self.file(world)
                spoil(world)
                hr.recover(world, IID, self.state)
                self.other_stays_held(world, saved, {"syn-b1": self.file(world)}, code)

    def test_file_of_another_item_seen_in_drive_and_then_gone(self):
        world = self.pair()
        saved = copy.deepcopy(world.items[1])
        world.drive["syn-b1"] = self.file(world)  # no card or receipt names it
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        del world.drive["syn-b1"]
        self.other_stays_held(world, saved, {}, "uncertain_delivery")
        self.assertNotIn(hr.preview_id(OTHER, self.sha), world.drive)

    def test_file_that_vanishes_and_returns_between_other_items_looks(self):
        world = self.pair()
        saved = copy.deepcopy(world.items[1])
        world.drive["syn-b1"] = self.file(world)
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        del world.drive["syn-b1"]
        hr.recover(world, IID, self.state)  # seen missing while the first item is verified
        self.other_stays_held(world, saved, {"syn-b1": self.file(world)}, "uncertain_delivery")

    def test_drive_is_kept_for_every_item_before_a_later_read_fails(self):
        def crash(*_):
            raise Crash()
        world = self.pair()
        saved = copy.deepcopy(world.items[1])
        world.drive["syn-b1"] = self.file(world)
        world.observe = crash
        with self.assertRaises(Crash):
            hr.recover(world, IID, self.state)
        del world.drive["syn-b1"]
        self.other_stays_held(world, saved, {}, "uncertain_delivery")

    def test_interrupted_read_of_another_card_leaves_that_item_unresolved(self):
        for error in (Crash, OSError):
            with self.subTest(error=error.__name__):
                world = self.pair()
                saved = copy.deepcopy(world.items[1])

                def observe(iid, world=world, error=error):
                    if iid == OTHER:
                        raise error("synthetic")
                    return hr.SyntheticWorld.observe(world, iid)
                world.observe = observe
                if error is Crash:
                    with self.assertRaises(Crash):
                        hr.recover(world, IID, self.state)
                else:
                    hr.recover(world, IID, self.state)
                self.other_stays_held(world, saved, {}, "observation_incomplete")

    def test_completed_preview_missing_while_another_item_is_evaluated(self):
        world = self.pair()
        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "recovered")
        saved, reads = copy.deepcopy(world.items[1]), []

        def observe(iid):
            look = hr.SyntheticWorld.observe(world, iid)
            if iid == OTHER:
                reads.append(iid)
                if len(reads) == 3:  # after its own two-look verification
                    look["card"]["preview"] = None
            return look
        world.observe = observe
        hr.recover(world, IID, self.state)
        self.other_stays_held(world, saved, {}, "preview_unverified")


class FifteenthReviewHold(Base):
    """The findings of the independent review of 5b61da9: the identity found eligible is pinned, and one card
    observation serves every item."""

    pair = EleventhReviewHold.pair
    at_claim = FourthReviewHold.at_claim

    def supersede(self, world, media="replacement bytes"):
        """A new original with every record and the authority updated to match it."""
        sha = hashlib.sha256(media.encode()).hexdigest()
        world.original(IID).write_bytes(media.encode())
        it = world.items[0]
        it["trusted"]["export_sha256"] = it["trusted"]["failure"]["export_sha256"] = sha
        it["authorization"]["export_sha256"] = sha

    def assert_stays_superseded(self, world, saved, effects):
        for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
            self.assertEqual(e["state"], "held")
            self.assertIn("identity_changed", self.codes(e))
        world.items[0] = saved  # putting the old records back clears nothing
        world.original(IID).write_bytes(MEDIA.encode())
        e = hr.recover(world, IID, self.state)
        self.assertIn("identity_changed", self.codes(e))
        self.assertEqual(self.kinds(world), effects)

    def test_original_superseded_after_any_claim_reaches_no_effect(self):
        for n, step in enumerate(EleventhReviewHold.STEPS):
            with self.subTest(step=step):
                world = self.build()
                saved = copy.deepcopy(world.items[0])
                with self.at_claim(step, lambda world=world: self.supersede(world)):
                    e = hr.recover(world, IID, self.state)
                self.assertIn("identity_changed", self.codes(e))
                effects = ["qa", "transition", "upload"][:max(n - 1, 0)]
                self.assertEqual(self.kinds(world), effects)
                self.assert_stays_superseded(world, saved, effects)

    def test_any_trusted_field_or_requirement_changing_after_eligibility_holds(self):
        def both(name, value):
            def change(it):
                it["trusted"][name] = it["trusted"]["approval"][name] = it["current"]["card"][name] = value
            return change

        def requirement(name, value):
            return lambda it: it["trusted"]["qa_requirements"].update({name: value})
        changes = {"plan": both("plan_hash", "plan2"), "copy": both("copy_hash", "copy2"),
                   "sampler": requirement("sampler", "s3"), "policy": requirement("policy", "p2"),
                   "interval": requirement("interval", [0, 60]),
                   "failure record": lambda it: it["trusted"].update(failure=None)}
        for name, change in changes.items():
            for crash in (False, True):
                with self.subTest(changed=name, across_restart=crash):
                    world = self.build()
                    saved = copy.deepcopy(world.items[0])

                    def act(world=world, change=change, crash=crash):
                        change(world.items[0])
                        if crash:
                            raise Crash()
                    with self.at_claim("qa", act):
                        if crash:
                            with self.assertRaises(Crash):
                                hr.recover(world, IID, self.state)
                        else:
                            hr.recover(world, IID, self.state)
                    self.assertEqual(world.effects, [])
                    self.assert_stays_superseded(world, saved, [])

    def test_identity_changing_while_the_checks_run_is_kept(self):
        world = self.build()
        saved = copy.deepcopy(world.items[0])

        def qa(*a):
            out = hr.SyntheticWorld.qa(world, *a)
            self.supersede(world)
            return out
        world.qa = qa
        self.assertIn("identity_changed", self.codes(hr.recover(world, IID, self.state)))
        self.assert_stays_superseded(world, saved, ["qa"])

    def test_staged_copy_changed_after_any_later_claim_stops_that_effect(self):
        for n, step in enumerate(("transition", "upload", "card")):
            with self.subTest(step=step):
                world = self.build()
                path = self.state / "staging" / f"{SHA}.mp4"
                with self.at_claim(step, lambda path=path: path.write_bytes(b"substitute")):
                    e = hr.recover(world, IID, self.state)
                self.assertIn("staged_changed", self.codes(e))
                self.assertEqual(self.kinds(world), ["qa", "transition", "upload"][:n + 1])

    def test_a_change_before_eligibility_is_not_pinned(self):
        world = self.build()
        approval = world.items[0]["trusted"]["approval"]
        world.items[0]["trusted"]["approval"] = None
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["approval_missing"])
        world.items[0]["trusted"]["approval"] = approval
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")

    def test_another_items_identity_change_is_kept_for_it(self):
        world = self.pair()
        self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "recovered")
        saved = copy.deepcopy(world.items[1])
        world.items[1]["trusted"]["qa_requirements"]["sampler"] = "s3"
        hr.recover(world, IID, self.state)
        world.items[1] = saved
        e = hr.recover(world, OTHER, self.state)
        self.assertEqual(e["state"], "held")
        self.assertIn("identity_changed", self.codes(e))

    def test_downstream_file_id_of_this_item_is_kept_like_anothers(self):
        theirs = hashlib.sha256(b"other media").hexdigest()
        for kind in hr.DOWNSTREAM:
            with self.subTest(kind=kind):
                world = self.pair()
                saved = copy.deepcopy(world.items[1])
                world.items[1]["current"]["receipts"].append(
                    {"kind": kind, "state": "verified", "file_id": PID, "sha256": theirs})
                self.assertEqual(hr.recover(world, OTHER, self.state)["state"], "held")
                world.items[1] = saved
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual(e["state"], "held")
                    self.assertIn("conflicting_records", self.codes(e))
                self.assertEqual((world.effects, world.drive), ([], {}))

    def test_missing_or_unusable_pin_stops_everything_for_that_item(self):
        for statement, code in (("delete from pins", "store_unavailable"),
                                ("update pins set record = '{}'", "store_unavailable")):
            with self.subTest(statement=statement):
                world = self.build()
                self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
                with contextlib.closing(sqlite3.connect(self.state / "held-recovery.db")) as db:
                    db.execute(statement)
                    db.commit()
                for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                    self.assertEqual(e["state"], "held")
                    self.assertIn(code, self.codes(e))
                self.assertEqual(len(world.effects), 4)


class SixteenthReviewHold(Base):
    """The finding of the independent review of ac3a560: the delivery owner is pinned with the rest of the identity."""

    pair = EleventhReviewHold.pair
    at_claim = FourthReviewHold.at_claim
    NEW = "syn-other"

    def move(self, world):
        world.owner = self.NEW

    def assert_stays_held(self, world, effects):
        for owner in (world.owner, "syn-owner"):  # moving it back clears nothing
            world.owner = owner
            for e in (hr.recover(world, IID, self.state), hr.report(world, self.state)[0]):
                self.assertEqual((e["state"], e["preview_verified"]), ("held", False))
                self.assertIn("identity_changed", self.codes(e))
        self.assertEqual(self.kinds(world), effects)

    def test_owner_change_after_any_claim_reaches_no_effect(self):
        for n, step in enumerate(EleventhReviewHold.STEPS):
            with self.subTest(step=step):
                world = self.build()
                with self.at_claim(step, lambda world=world: self.move(world)):
                    e = hr.recover(world, IID, self.state)
                self.assertIn("identity_changed", self.codes(e))
                self.assert_stays_held(world, ["qa", "transition", "upload"][:max(n - 1, 0)])

    def test_new_owner_after_a_restart_uploads_nothing(self):
        for fault, sent in (("qa", []), ("set_status", ["transition"])):
            with self.subTest(crash_at=fault):
                world = self.build()
                world.fault = (fault, "after", Crash)
                with self.assertRaises(Crash):
                    hr.recover(world, IID, self.state)
                self.n += 1
                d = doc()
                d["owner"] = self.NEW
                later = Faulty(d, self.tmp / f"restart{self.n}")
                later.items = copy.deepcopy(world.items)
                for e in (hr.recover(later, IID, self.state), hr.report(later, self.state)[0]):
                    self.assertEqual(e["state"], "held")
                    self.assertIn("identity_changed", self.codes(e))
                self.assertEqual((later.effects, later.drive), ([], {}))

    def test_owner_change_during_staging(self):
        world = self.build()
        real = world.original

        def original(iid):
            if (self.state / "staging").exists():  # the copy is being made
                self.move(world)
            return real(iid)
        world.original = original
        self.assertIn("identity_changed", self.codes(hr.recover(world, IID, self.state)))
        del world.original
        self.assert_stays_held(world, [])

    def test_owner_change_during_any_effect_is_never_recovered(self):
        effects = (("qa", ["qa"]), ("set_status", ["qa", "transition"]), ("upload", ["qa", "transition", "upload"]),
                   ("write_preview", ["qa", "transition", "upload", "card"]))
        for name, sent in effects:
            for back in (False, True):
                with self.subTest(effect=name, moves_back=back):
                    world = self.build()

                    def during(*a, world=world, real=getattr(hr.SyntheticWorld, name), back=back):
                        self.move(world)
                        out = real(world, *a)
                        if back:  # only the file, if any, shows it happened
                            world.owner = "syn-owner"
                        return out
                    setattr(world, name, during)
                    e = hr.recover(world, IID, self.state)
                    if back and name != "upload":  # nothing observed it and nothing was made under it
                        self.assertEqual(e["state"], "recovered")
                        continue
                    self.assertEqual(e["state"], "held")
                    self.assertEqual(self.kinds(world), sent)

    def test_owner_change_while_authority_is_read(self):
        world = self.build()
        calls = []

        def authorization(iid):
            calls.append(iid)
            if len(calls) == 2:  # the gate's own read, after its observation
                self.move(world)
            return hr.SyntheticWorld.authorization(world, iid)
        world.authorization = authorization
        self.assertEqual(self.codes(hr.recover(world, IID, self.state)), ["identity_changed"])
        del world.authorization
        self.assert_stays_held(world, [])

    def test_owner_change_after_completion_stops_verification_and_expansion(self):
        world = self.pair()
        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
        del world.effects[:]
        self.move(world)
        self.assert_stays_held(world, [])
        self.assertEqual(self.codes(hr.recover(world, OTHER, self.state)), ["expansion_stopped"])
        self.assertEqual(world.effects, [])

    def test_report_never_stands_across_an_owner_change(self):
        for read in ("authorization", "listing", "observe", "original"):
            for completed in (False, True):
                with self.subTest(read=read, completed=completed):
                    world = self.build()
                    if completed:
                        self.assertEqual(hr.recover(world, IID, self.state)["state"], "recovered")
                    real = getattr(hr.SyntheticWorld, read)

                    def moving(*a, world=world, real=real):
                        self.move(world)
                        return real(world, *a)
                    setattr(world, read, moving)
                    [e] = hr.report(world, self.state)
                    self.assertEqual((e["state"], e["preview_verified"]), ("held", False))
                    self.assertIn("identity_changed", self.codes(e))

    def test_owner_change_between_two_items_of_one_report_withdraws_both(self):
        world = self.pair()

        def observe(iid):
            if iid == OTHER and len(looks) > 1:
                self.move(world)
            looks.append(iid)
            return hr.SyntheticWorld.observe(world, iid)
        looks = []
        self.assertEqual([e["state"] for e in hr.report(world, self.state)], ["eligible", "eligible"])
        world.observe = observe
        self.assertEqual([e["state"] for e in hr.report(world, self.state)], ["held", "held"])

    def test_unreadable_owner_holds(self):
        world = self.build()
        world.owner = "not an owner"
        self.assertIn("evidence_malformed", self.codes(hr.recover(world, IID, self.state)))
        self.assertEqual(world.effects, [])


class Command(Base):
    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = hr.main(list(args))
        return code, out.getvalue()

    def test_report_and_rehearse(self):
        path = self.tmp / "records.json"
        path.write_text(json.dumps(doc()))
        code, out = self.run_cli("report", str(path))
        self.assertEqual((code, json.loads(out)["items"][0]["state"]), (0, "eligible"))
        code, out = self.run_cli("rehearse", str(path), "--item", IID)
        got = json.loads(out)
        self.assertEqual((code, got["first"]["state"], got["repeat"]["state"], got["repeat_effects"]),
                         (0, "recovered", "recovered", 0))
        path.write_text(json.dumps({**doc(), "synthetic": False}))
        self.assertEqual(self.run_cli("report", str(path)), (2, ""))
        with self.assertRaises(SystemExit):
            self.run_cli("rehearse", str(path))


if __name__ == "__main__":
    unittest.main()
