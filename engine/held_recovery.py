"""OF-036 section 2: held-render eligibility report and recovery rehearsal (docs/held-recovery.md).

Synthetic records only. There is no live adapter here: no Notion, Drive, rclone, Metricool, model or renderer call,
nothing imports this module at run time, and a record that isn't marked synthetic is refused. A live recovery needs its
own authorization and adapter.

Usage: engine/held_recovery.py report <records.json>
       engine/held_recovery.py rehearse <records.json> --item <item id>"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

SCHEMA = "held-recovery/1"
JOURNAL_V = 15  # 15: the delivery owner is part of the pinned identity
DOWNSTREAM = ("metricool", "publish", "release")
LINK = "synthetic://drive/"
# seen once, these hold the item for good: a later tidy read can't show what the doubtful one meant
DURABLE = ("evidence_malformed", "conflicting_records", "uncertain_delivery", "duplicate_delivery",
           "downstream_delivery", "preview_unverified", "state_changed", "observation_incomplete",
           "effect_uncertain", "identity_changed")
MARKER = ".held-recovery.initialized"
RECOVERABLE = ("incomplete_frame_coverage",)  # every other failure needs its own evidence and scope
ACTIONS = ("qa", "transition", "upload", "card")  # what an authorization names
STEPS = ("stage", *ACTIONS)  # the journal's only order
STAGE_CODES = ("original_changed", "evidence_unavailable")
KEPT_HOLDS = ("editorial_hold", "scheduling_hold")  # left as they are; they don't stop a private preview
DOT_HOLDS = ("exclusion", "editorial_conflict")
CARD_KEPT = ("publish_decision", "publish_time", "holds", "plan_hash", "copy_hash", "approval")
READY = "Ready for review"

# reason -> (who is responsible, the next action). Nothing from a record is ever repeated in a report.
REASONS = {
    "evidence_malformed": ("engineering", "Fix the record; it doesn't have the exact expected structure."),
    "evidence_unavailable": ("engineering", "Make the missing record readable, then inspect again."),
    "conflicting_records": ("engineering", "Reconcile the trusted records that disagree."),
    "original_hash_missing": ("production", "Don't reuse the file. A fresh render needs its own authorization."),
    "approval_missing": ("Dot", "Don't reuse the file. Approve the plan and copy, then authorize a fresh render."),
    "approval_drift": ("Dot", "Confirm which plan, copy and version are approved."),
    "failure_record_missing": ("engineering", "Find the recorded failure for these exact bytes."),
    "failure_not_recoverable": ("engineering", "Diagnose this failure separately, with its own evidence and scope."),
    "original_changed": ("engineering", "Keep the file and evidence; find out what changed the original."),
    "card_drift": ("Dot", "Confirm the card's source, cut and version."),
    "editorial_hold_blocks": ("Dot", "Decide the exclusion or editorial conflict; the hold stays."),
    "unknown_hold": ("engineering", "Identify the hold before anything changes."),
    "post_banked": ("Dot", "The post is banked. Leave it held; no preview is delivered for a banked post."),
    "active_process": ("production", "Wait for the process to finish. Don't remove its lock."),
    "pending_write": ("production", "Let the pending writes settle, then inspect again."),
    "conflicting_queue": ("production", "Reconcile the queued work for this card."),
    "downstream_delivery": ("Ose", "Something was already delivered downstream; decide how to handle it."),
    "uncertain_delivery": ("engineering", "Reconcile the delivery by its stable ID. Don't send again."),
    "duplicate_delivery": ("engineering", "Reconcile the duplicate files by ID. Delete nothing without authorization."),
    "release_not_isolated": ("Ose", "Isolate the item from ordinary release automation first."),
    "permission_missing": ("Ose", "Decide whether to grant the missing write permission."),
    "not_authorized": ("Ose", "Authorize recovery of this exact item and file, or leave it held."),
    "owned_elsewhere": ("production", "Another recovery holds the lock. Wait for it."),
    "store_unavailable": ("engineering", "Restore the recovery journal. Nothing is done without it."),
    "expansion_stopped": ("engineering", "Resolve the unfinished recovery before starting another item."),
    "qa_failed": ("engineering", "Keep the hold; examine the failed check."),
    "qa_excluded": ("Dot", "The visual check excluded the file; decide on the material."),
    "qa_uncertain": ("engineering", "The check couldn't decide. Keep the hold; don't run it again unasked."),
    "qa_interrupted": ("engineering", "A check started and left no result. It counts as spent."),
    "qa_evidence_mismatch": ("engineering", "The pass isn't bound to these bytes, interval, policy and sampler."),
    "staged_changed": ("engineering", "The staging copy changed or went missing. Nothing was sent."),
    "not_sent": ("engineering", "A claimed step was withdrawn before anything was sent. It counts as spent."),
    "effect_uncertain": ("engineering", "Reconcile by stable ID. Don't repeat the write."),
    "state_changed": ("engineering", "The records moved while they were verified. Inspect again."),
    "preview_unverified": ("engineering", "Check the private file and the card by ID."),
    "identity_changed": ("engineering", "The trusted identity or requirements changed. Reconcile what was checked."),
    "observation_incomplete": ("engineering", "An observation never completed. Reconcile what it may have shown."),
}
_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")
_HASH = re.compile(r"[0-9a-f]{64}")
CARD_VALUES = {"approval": ("Approved", "Changes requested", "Pending"), "production_status": ("Blocked", "Rendered"),
               "publish_decision": ("", "Hold", "Schedule", "Bank")}  # a near-miss spelling is never "not Schedule"


class Stop(Exception):
    def __init__(self, *codes: str):
        super().__init__(", ".join(codes))
        self.codes = list(dict.fromkeys(codes))


# ---------- strict structures ----------

def _unique(pairs: list) -> dict:
    """A repeated JSON key would silently drop one of two conflicting statements."""
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError("repeated key")
    return dict(pairs)


def _json(text: str):
    return json.loads(text, object_pairs_hook=_unique)


def _need(ok: bool) -> None:
    if not ok:
        raise Stop("evidence_malformed")


def _keys(value, names: str) -> dict:
    _need(isinstance(value, dict) and set(value) == set(names.split()))
    return value


def _ident(value) -> str:
    _need(isinstance(value, str) and bool(_ID.match(value)))
    return value


def _sha(value) -> str:
    _need(isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value)))
    return value


def _num(value) -> bool:
    return type(value) in (int, float) and 0 <= value < 1e9


def _list(value) -> list:
    _need(isinstance(value, list))
    return value


def _interval(value) -> None:
    _need(len(_list(value)) == 2 and all(map(_num, value)) and value[0] < value[1])


def item_id(key: dict) -> str:
    cut = "" if key["cut"] is None else f"#c{key['cut']}"
    return f"{key['pipeline']}/{key['source']}{cut}/{key['card']}@v{key['version']}"


def check_key(key) -> dict:
    _keys(key, "pipeline source cut card version")
    for name, prefix in (("pipeline", "syn"), ("source", "syn_"), ("card", "syn-card-")):
        _need(_ident(key[name]).startswith(prefix))  # synthetic identities only
    _need(key["cut"] is None or (type(key["cut"]) is int and key["cut"] > 0))
    _need(type(key["version"]) is int and key["version"] > 0)
    return key


def check_trusted(t) -> dict:
    _keys(t, "plan_hash copy_hash export_sha256 approval failure qa_requirements")
    _ident(t["plan_hash"]), _ident(t["copy_hash"])
    if t["export_sha256"] is not None:
        _sha(t["export_sha256"])
    if t["approval"] is not None:
        _keys(t["approval"], "plan_hash copy_hash")
        _ident(t["approval"]["plan_hash"]), _ident(t["approval"]["copy_hash"])
    if t["failure"] is not None:
        _keys(t["failure"], "reason export_sha256")
        _ident(t["failure"]["reason"]), _sha(t["failure"]["export_sha256"])
    q = _keys(t["qa_requirements"], "sampler policy interval")
    _ident(q["sampler"]), _ident(q["policy"]), _interval(q["interval"])
    return t


def check_current(c) -> dict:
    _keys(c, "card active pending_writes queued receipts automation_can_release permissions")
    card = _keys(c["card"], "source cut version plan_hash copy_hash approval archived production_status "
                            "publish_decision publish_time holds preview")
    _ident(card["source"]), _ident(card["plan_hash"]), _ident(card["copy_hash"])
    _need(card["cut"] is None or type(card["cut"]) is int)
    _need(type(card["version"]) is int and type(card["archived"]) is bool)
    for name, values in CARD_VALUES.items():
        _need(isinstance(card[name], str) and card[name] in values)
    _need(card["publish_time"] is None or isinstance(card["publish_time"], str))
    for h in _list(card["holds"]):
        _ident(h)
    if card["preview"] is not None:
        p = _keys(card["preview"], "status file_id sha256 version qa link")
        _ident(p["file_id"]), _sha(p["sha256"])
        _need(all(isinstance(p[k], str) for k in ("status", "qa", "link")))
        _need(type(p["version"]) is int)
    for name in ("active", "pending_writes", "queued"):
        _list(c[name])
    for r in _list(c["receipts"]):
        _keys(r, "kind state file_id sha256")
        _need(r["kind"] in ("metricool", "publish", "release", "drive_preview"))
        _need(r["state"] in ("sent", "verified", "uncertain"))
        _ident(r["file_id"]), _sha(r["sha256"])
    _need(type(c["automation_can_release"]) is bool)
    p = _keys(c["permissions"], "card_write drive_write")
    _need(all(type(v) is bool for v in p.values()))
    return c


def check_qa(r) -> dict:
    _keys(r, "sha256 playback visual sampler policy interval")
    _sha(r["sha256"]), _ident(r["sampler"]), _ident(r["policy"]), _interval(r["interval"])
    _need(r["playback"] in ("pass", "fail", "unknown") and r["visual"] in ("pass", "excluded", "undecided"))
    return r


def check_authorization(a):
    if a is not None:
        _keys(a, "item_id export_sha256 actions")
        _need(isinstance(a["item_id"], str))
        _sha(a["export_sha256"])
        for action in _list(a["actions"]):
            _ident(action)
    return a


def check_drive_file(f) -> dict:
    _keys(f, "file_id name sha256 size owner access mime")
    _ident(f["file_id"]), _sha(f["sha256"]), _ident(f["owner"])
    _need(isinstance(f["name"], str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", f["name"])))
    _need(type(f["size"]) is int and f["size"] >= 0)
    for who in _list(f["access"]):
        _ident(who)
    _need(isinstance(f["mime"], str) and bool(re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", f["mime"])))
    return f


def check_listing(files) -> dict:
    """{ID: record} of every private file, each one valid before any is matched: a bad one can't hide from a search."""
    by_id = {}
    for f in _list(files):
        if check_drive_file(f)["file_id"] in by_id:  # neither record may hide the other
            raise Stop("conflicting_records")
        by_id[f["file_id"]] = f
    return by_id


def preview_id(iid: str, sha: str) -> str:
    """One ID for one item's exact bytes, the same on every run."""
    return "syn-file-" + hashlib.sha256(f"{iid}\n{sha}".encode()).hexdigest()[:48]


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- the only world there is: a synthetic one ----------

class SyntheticWorld:
    """Stand-in for the trusted ledgers, Notion, Drive and the playback and visual checks, built from one synthetic
    records document. Every outside effect of the rehearsal lands here and is counted in .effects."""

    def __init__(self, doc: dict, root: Path):
        _keys(doc, "schema synthetic owner items drive")
        _need(doc["schema"] == SCHEMA and doc["synthetic"] is True)
        self.owner = _ident(doc["owner"])
        self.items = copy.deepcopy(_list(doc["items"]))
        self.drive = copy.deepcopy(check_listing(doc["drive"]))
        self.effects: list[tuple] = []
        originals = Path(root) / "originals"
        originals.mkdir(parents=True, exist_ok=True)
        self.paths = []
        for n, it in enumerate(self.items):
            _keys(it, "key media trusted current authorization qa_result")
            check_key(it["key"])
            _need(isinstance(it["media"], str))
            path = originals / f"{n}.mp4"
            path.write_bytes(it["media"].encode())
            self.paths.append(path)

    def ids_listed(self) -> list[str]:
        return list(dict.fromkeys(item_id(i["key"]) for i in self.items))

    def _index(self, iid: str) -> int:
        found = [n for n, i in enumerate(self.items) if item_id(i["key"]) == iid]
        if not found:
            raise Stop("evidence_unavailable")
        if len(found) > 1:
            raise Stop("conflicting_records")
        return found[0]

    def _item(self, iid: str) -> dict:
        return self.items[self._index(iid)]

    # reads
    def key(self, iid):
        return copy.deepcopy(self._item(iid)["key"])

    def trusted(self, iid):
        return copy.deepcopy(self._item(iid)["trusted"])

    def records(self) -> list:
        """Every item's (key, trusted record)."""
        return [(copy.deepcopy(i["key"]), copy.deepcopy(i["trusted"])) for i in self.items]

    def observe(self, iid):
        return copy.deepcopy(self._item(iid)["current"])

    def original(self, iid) -> Path:
        return self.paths[self._index(iid)]

    def authorization(self, iid):
        return copy.deepcopy(self._item(iid)["authorization"])

    def listing(self) -> list:
        return [copy.deepcopy(f) for f in self.drive.values()]

    def new_id(self, iid, sha) -> str:
        return preview_id(iid, sha)

    def qa(self, iid, path: Path):
        self.effects.append(("qa", iid))
        r = copy.deepcopy(self._item(iid)["qa_result"])
        return {**r, "sha256": file_sha256(path)} if isinstance(r, dict) and "sha256" not in r else r

    # effects
    def set_status(self, iid, status: str) -> None:
        self.effects.append(("transition", iid))
        self._item(iid)["current"]["card"]["production_status"] = status

    def upload(self, file_id: str, name: str, data: bytes) -> None:
        """Conditional create: an ID that exists is refused and left exactly as it is."""
        if file_id in self.drive:
            raise FileExistsError("that ID exists")
        self.effects.append(("upload", file_id))
        self.drive[file_id] = {"file_id": file_id, "name": name, "sha256": hashlib.sha256(data).hexdigest(),
                               "size": len(data), "owner": self.owner, "access": [self.owner],
                               "mime": "video/mp4"}

    def write_preview(self, iid, preview: dict) -> None:
        self.effects.append(("card", iid))
        self._item(iid)["current"]["card"]["preview"] = copy.deepcopy(preview)


# ---------- eligibility (reads only) ----------

def _read(call, check=None):
    try:
        value = call()
        return check(value) if check else value
    except Stop:
        raise
    except Exception as e:  # noqa: BLE001  (unreadable is a reason, its text is never repeated)
        raise Stop("evidence_unavailable") from e


def _preview_name(key: dict, sha: str) -> str:
    return f"{key['source']}-c{key['cut'] or 0}-v{key['version']}-{sha[:12]}.mp4"


def _existing(iid: str, key: dict, sha: str, c: dict, files: dict) -> set:
    """Every private file that may be this render: named by the receipts or the card, matching by name or bytes, or
    sitting at the ID it would be created under."""
    ids = {r["file_id"] for r in c["receipts"] if r["kind"] == "drive_preview"}
    if c["card"]["preview"]:
        ids.add(c["card"]["preview"]["file_id"])
    name, own = _preview_name(key, sha), preview_id(iid, sha)
    return ids | {i for i, f in files.items() if f["name"] == name or f["sha256"] == sha or i == own}


class _Seen:
    """Every Drive identity ever observed for each item. recover keeps a new one durably before going on; report only
    reads them."""

    def __init__(self, db, keep: bool):
        self.db, self.keep = db, keep

    def add(self, iid: str, ids: set) -> set:
        """ids together with all that were observed before."""
        return self._union("seen", "file_id", _ID, iid, ids)

    def content(self, iid: str, hashes: set) -> set:
        """hashes together with every content hash ever recorded in this item's evidence."""
        return self._union("content", "sha256", _HASH, iid, hashes)

    def pinned(self, iid: str):
        """The key, trusted record and owner this item was first found eligible with, or None."""
        if self.db is None:
            return None
        try:
            row = self.db.execute("select record from pins where item = ?", (iid,)).fetchone()
            record = None if row is None else _json(row[0])
            if record is not None:
                _keys(record, "key trusted owner")
                _ident(record["owner"])
        except (sqlite3.Error, ValueError, TypeError, RecursionError, Stop) as e:
            raise Stop("store_unavailable") from e
        return record

    def pin(self, iid: str, record: dict) -> None:
        """Set once; nothing replaces it."""
        if self.db is None or not self.keep:
            return
        try:
            self.db.execute("insert or ignore into pins (item, record) values (?, ?)",
                            (iid, json.dumps(record, sort_keys=True)))
        except sqlite3.Error as e:
            raise Stop("store_unavailable") from e

    def history(self, iid: str) -> tuple[set, set, dict]:
        """What the journal keeps on every other item, listed now or not: (file IDs it was seen with or would upload
        under, content hashes, {item: its durable holds})."""
        if self.db is None:
            return set(), set(), {}
        try:
            ids, hashes, items = set(), set(), []
            for other, value in self.db.execute("select item, file_id from seen where item != ?", (iid,)):
                if not (isinstance(value, str) and _ID.fullmatch(value)):
                    raise Stop("store_unavailable")
                ids.add(value)
            for other, value in self.db.execute("select item, sha256 from content where item != ?", (iid,)):
                if not (isinstance(other, str) and isinstance(value, str) and _HASH.fullmatch(value)):
                    raise Stop("store_unavailable")
                hashes.add(value)
                ids.add(preview_id(other, value))
            items = [r[0] for r in self.db.execute("select distinct item from holds where item != ?", (iid,))]
            if not all(isinstance(v, str) for v in items):
                raise Stop("store_unavailable")
        except sqlite3.Error as e:
            raise Stop("store_unavailable") from e
        return ids, hashes, {other: self.holds(other) for other in items}

    def _union(self, table: str, column: str, shape, iid: str, values: set) -> set:
        if self.db is None:
            return set(values)
        try:
            known = {r[0] for r in self.db.execute(f"select {column} from {table} where item = ?", (iid,))}
            if not all(isinstance(v, str) and shape.fullmatch(v) for v in known):
                raise Stop("store_unavailable")
            if self.keep:
                for value in sorted(set(values) - known):
                    self.db.execute(f"insert into {table} (item, {column}) values (?, ?)", (iid, value))
        except sqlite3.Error as e:
            raise Stop("store_unavailable") from e
        return known | values

    def holds(self, iid: str) -> list:
        if self.db is None:
            return []
        try:
            codes = [r[0] for r in self.db.execute("select code from holds where item = ? order by rowid", (iid,))]
        except sqlite3.Error as e:
            raise Stop("store_unavailable") from e
        if not all(code in DURABLE for code in codes):
            raise Stop("store_unavailable")
        return codes

    def begin(self, iid: str) -> bool:
        """Durably marks an observation as under way. False: nothing to remove later, either because nothing is
        written here or because an earlier observation never completed and its mark stays."""
        if self.db is None or not self.keep:
            return False
        try:
            return self.db.execute("insert or ignore into holds (item, code) values (?, 'observation_incomplete')",
                                   (iid,)).rowcount == 1
        except sqlite3.Error as e:
            raise Stop("store_unavailable") from e

    def end(self, iid: str, mine: bool) -> None:
        if mine:
            try:
                self.db.execute("delete from holds where item = ? and code = 'observation_incomplete'", (iid,))
            except sqlite3.Error as e:
                raise Stop("store_unavailable") from e

    def hold(self, iid: str, codes) -> None:
        if self.db is None or not self.keep:
            return
        try:
            for code in codes:
                if code in DURABLE:
                    self.db.execute("insert or ignore into holds (item, code) values (?, ?)", (iid, code))
        except sqlite3.Error as e:
            raise Stop("store_unavailable") from e


def _dicts(raw):
    """Every mapping anywhere inside raw, whatever shape the rest of it is in."""
    stack = [raw]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            yield value
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)


def _identity(value) -> bool:
    return isinstance(value, str) and bool(_ID.match(value))


def _references(card) -> set:
    """Every file ID a card names, in any shape: receipts, preview and links."""
    ids = set()
    for d in _dicts(card):
        if _identity(d.get("file_id")):
            ids.add(d["file_id"])
        ids.update(v[len(LINK):] for v in d.values()
                   if isinstance(v, str) and v.startswith(LINK) and _identity(v[len(LINK):]))
    return ids


def _hashes(raw) -> set:
    """Every content hash recorded in raw, in any shape."""
    return {v.lower() for d in _dicts(raw) for name in ("sha256", "export_sha256")
            if isinstance(v := d.get(name), str) and _HASH.fullmatch(v.lower())}


def _inconsistent(card, sha, version) -> bool:
    """Whether another item's receipts or preview fail to agree with its own record and with each other."""
    delivered, shown = set(), set()
    for d in _dicts(card):
        if "kind" in d:
            if not sha or d.get("state") != "verified" or d.get("sha256") != sha:
                return True
            if d.get("kind") == "drive_preview":
                delivered.add(str(d.get("file_id")))
        p = d.get("preview")
        if p is None:
            continue
        if not sha or not isinstance(p, dict) or tuple(p.get(n) for n in ("status", "qa", "version", "sha256", "link")) \
                != (READY, "passed", version, sha, f"{LINK}{p.get('file_id')}"):
            return True
        shown.add(str(p.get("file_id")))
    return len(delivered) > 1 or bool(delivered and shown - delivered)


def _doubts(card, sha) -> set:
    """What the card shows as unsettled, readable on its own even when the rest of the observation isn't."""
    found = set()
    for d in _dicts(card):
        if d.get("kind") in DOWNSTREAM:
            found.add("downstream_delivery")
        elif d.get("state") in ("sent", "uncertain") or d.get("kind") == "drive_preview" and (
                d.get("state") != "verified" or sha and d.get("sha256") != sha):
            found.add("uncertain_delivery")
        p = d.get("preview")
        if isinstance(p, dict) and (p.get("status") != READY or p.get("qa") != "passed"
                                    or p.get("link") != f"{LINK}{p.get('file_id')}" or sha and p.get("sha256") != sha):
            found.add("uncertain_delivery")
    return found


def _matches(world, iid: str, sha, listing) -> tuple[set, set]:
    """(IDs, doubts): the files in a raw listing that may be this item's, and whether any of them isn't as it should."""
    # from the item's ID, not its key record: that hasn't been validated yet, and may not pass
    m = re.fullmatch(r"[^/]+/([^/#]+)(?:#c(\d+))?/[^/]+@v(\d+)", iid)
    key = {"source": m[1], "cut": int(m[2] or 0), "version": int(m[3])} if m else None
    prefix = _preview_name(key, "").removesuffix(".mp4") if key else None
    ids, doubts = set(), set()
    for f in _dicts(listing):
        name, file_id = f.get("name"), f.get("file_id")
        if sha:
            match = (key and name == _preview_name(key, sha)) or str(f.get("sha256")).lower() == sha \
                or file_id == preview_id(iid, sha)
        else:  # the hash can't be read: any file named for this source, cut and version
            match = bool(prefix) and isinstance(name, str) and name.startswith(prefix)
        if match:
            if _identity(file_id):
                ids.add(file_id)
            if (f.get("owner"), f.get("access"), f.get("mime")) != (world.owner, [world.owner], "video/mp4") \
                    or sha and f.get("sha256") != sha:
                doubts.add("uncertain_delivery")
    return ids, doubts


def _keep(seen: _Seen, iid: str, ids: set, doubts: set) -> set:
    """What one read showed about one item, this one or another, made durable. Every identity it ever had."""
    known = seen.add(iid, ids)
    seen.hold(iid, sorted(doubts | ({"duplicate_delivery"} if len(known) > 1 else set())))
    return known


def _keep_card(seen: _Seen, iid: str, card, sha, doubts=frozenset()) -> set:
    """The one way a card is observed, this item's or another's: every hash, every file ID (downstream receipts'
    included) and every doubt in it, made durable."""
    seen.content(iid, _hashes(card))
    return _keep(seen, iid, _references(card), _doubts(card, sha) | doubts)


def _export(trusted):
    sha = trusted.get("export_sha256") if isinstance(trusted, dict) else None
    return sha.lower() if isinstance(sha, str) and _HASH.fullmatch(sha.lower()) else None


def _observe(world, iid: str, seen: _Seen) -> tuple:
    """This item's card, and the only read of Drive and of the records. What each read shows, for this item and every
    other, is kept before the next read and before anything is validated, from partial or invalid data too.
    (trusted, card, listing, records, this item's identities)."""
    got, failed, known = {}, [], set()

    def read(name, call):
        try:
            got[name] = call()
        except Exception as e:  # noqa: BLE001  (what the other reads show is still kept)
            got[name] = None
            failed.append(e)
        return got[name]

    trusted = read("trusted", lambda: world.trusted(iid))
    seen.content(iid, _hashes(trusted))
    sha = _export(trusted)

    exports = {}  # every other item the records name, with its export hash
    records = read("records", world.records)
    for entry in records if isinstance(records, list) else []:
        try:
            k, x = entry
            other = item_id(k)
        except (KeyError, TypeError, ValueError):
            continue  # it can't be attributed, and won't pass validation
        seen.content(other, _hashes(x))
        if other != iid:
            exports[other] = _export(x)

    listing = read("listing", world.listing)
    known |= _keep(seen, iid, *_matches(world, iid, sha, listing))
    for other, theirs in exports.items():
        _keep(seen, other, *_matches(world, other, theirs, listing))

    card = read("card", lambda: world.observe(iid))
    known |= _keep_card(seen, iid, card, sha)

    if failed:
        raise failed[0] if isinstance(failed[0], Stop) else Stop("evidence_unavailable")
    return got["trusted"], got["card"], got["listing"], got["records"], known


def _observe_other(world, other: str, x: dict, version: int, files: dict, seen: _Seen) -> tuple:
    """Another item's card, held to the rules this item's own is: marked while it is read, every doubt and downstream
    delivery kept as that item's, and every file it was ever seen with still there. The caller validates the card after
    keeping what this shows, then ends the mark. (identities, hashes, unsettled, card, mark)."""
    mark = seen.begin(other)
    card = _read(lambda: world.observe(other))
    sha = x["export_sha256"]
    unsettled = _inconsistent(card, sha, version)
    named = _keep_card(seen, other, card, sha, {"uncertain_delivery"} if unsettled else set())
    recorded = seen.content(other, set())
    done = _steps(seen.db, other).get("card", {})
    done = done["evidence"] if done.get("state") == "done" else None
    lost = "preview_unverified" if done else "uncertain_delivery"
    shown = card.get("card") if isinstance(card, dict) else None
    if done and (not isinstance(shown, dict) or shown.get("preview") != done):
        seen.hold(other, [lost])
    for file_id in named:
        f = files.get(file_id)
        if f is None or (f["sha256"], f["owner"], f["access"], f["mime"]) \
                != (sha, world.owner, [world.owner], "video/mp4"):
            seen.hold(other, [lost])
    return named, recorded, unsettled, card, mark


def _evaluate(world, iid: str, steps: dict, seen: _Seen, expect=None, looks: int = 1) -> tuple:
    """Observe and judge, inside one sentinel hold. It is written before the first read and removed only once every
    look has been read and validated, every check made and every finding persisted. A crash, a failed read or an
    invalid record leaves it. expect: the readback an effect needs. looks: 2 to verify a completed recovery, whose
    observations must also match and whose every failure is kept."""
    mine = seen.begin(iid)
    completed = steps.get("card", {}).get("state") == "done"
    why, snapshots, result = [], [], None

    def found(codes) -> None:
        if completed and codes and not set(codes) & set(DURABLE):  # it verified once: losing that is never forgotten
            codes = [*codes, "preview_unverified"]
        seen.hold(iid, codes)
        why.extend(codes)

    for _ in range(looks):
        try:
            observed = _collect(world, iid, seen)
        except Stop as e:
            if "store_unavailable" in e.codes:  # nothing more can be read from it or kept
                raise
            found(e.codes)
            raise Stop(*why, *seen.holds(iid)) from e
        if completed:
            saved = steps["upload"]["evidence"]["file_id"]
            snapshots.append((observed["t"], observed["c"], observed["files"].get(saved)))
        try:
            result = _judge(world, iid, steps, observed, expect)
        except Stop as e:
            found(e.codes)
        else:
            # before anything is done with it
            seen.pin(iid, {"key": result[0], "trusted": result[1], "owner": observed["owner"]})
    if any(one != snapshots[0] for one in snapshots):
        found(["state_changed"])
    seen.end(iid, mine)
    if why or seen.holds(iid):
        raise Stop(*why, *seen.holds(iid))
    return result


def _collect(world, iid: str, seen: _Seen) -> dict:
    """Every read an evaluation needs, all of it validated before any of it is used."""
    held_by = getattr(world, "owner", None)  # whose Drive these reads are
    t_raw, c_raw, raw, records, known = _observe(world, iid, seen)  # before anything is validated
    owner = _read(lambda: held_by, _ident)
    key = _read(lambda: world.key(iid), check_key)
    t = _read(lambda: t_raw, check_trusted)
    c = _read(lambda: c_raw, check_current)
    _read(lambda: world.authorization(iid), check_authorization)
    files = _read(lambda: check_listing(raw))
    others = _read(lambda: records, lambda all_: [(check_key(k), check_trusted(x)) for k, x in all_])
    # what every other item plans, shows or has ever shown, kept card by card
    mine = known | ({preview_id(iid, t["export_sha256"])} if t["export_sha256"] else set())
    theirs, their_content, doubtful = set(), set(), False
    for k, x in others:
        other = item_id(k)
        if other == iid:
            continue
        pin = seen.pinned(other)
        if pin is not None and pin != {"key": k, "trusted": x, "owner": owner}:
            seen.hold(other, ["identity_changed"])
        named, recorded, unsettled, card, mark = _observe_other(world, other, x, k["version"], files, seen)
        if x["export_sha256"]:
            named = named | {preview_id(other, x["export_sha256"])}
        recorded = recorded | seen.content(other, _hashes(x))
        if named & mine or t["export_sha256"] in recorded or unsettled:
            seen.hold(iid, ["conflicting_records"])
        theirs |= named
        their_content |= recorded
        doubtful = doubtful or unsettled
        try:
            _read(lambda: card, check_current)
        except Stop as e:
            seen.hold(other, e.codes)
            raise
        seen.end(other, mark)
    # and what the journal remembers, of items the records no longer list too
    listed = {item_id(k) for k, _ in others}
    old_ids, old_content, held = seen.history(iid)
    if old_ids & mine or t["export_sha256"] in old_content:
        seen.hold(iid, ["conflicting_records"])
    theirs |= old_ids
    their_content |= old_content
    # an observation that never completed may hide anything; an unlisted item's doubt can't be looked at again
    unresolved = any("observation_incomplete" in codes or other not in listed for other, codes in held.items())
    original = size = None
    if t["export_sha256"]:
        path = _read(lambda: world.original(iid))
        original, size = _read(lambda: file_sha256(path)), _read(lambda: path.stat().st_size)
    return {"key": key, "t": t, "c": c, "files": files, "others": others, "known": known, "theirs": theirs,
            "their_content": their_content, "doubtful": doubtful,
            "unresolved": unresolved, "pin": seen.pinned(iid), "owner": owner,
            "original": original, "size": size}


def _judge(world, iid: str, steps: dict, observed: dict, expect=None) -> tuple[dict, dict, dict, dict]:
    """(key, trusted, current, files), or Stop with every reason found. Reads nothing. steps: this item's journal,
    which says how far a recovery already got (and so what the card may show)."""
    key, t, c, files, others, known = (observed[k] for k in ("key", "t", "c", "files", "others", "known"))
    card, why = c["card"], []
    sha = t["export_sha256"]
    if any(item_id(k) != iid and (k["card"] == key["card"] or (sha and x["export_sha256"] == sha)) for k, x in others):
        why.append("conflicting_records")
    planned = {preview_id(iid, sha)} if sha else set()
    saved_id = steps.get("upload", {}).get("evidence", {}).get("file_id")
    if observed["theirs"] & (known | planned | ({saved_id} if saved_id else set())):  # one file, two owners
        why.append("conflicting_records")
    if sha in observed["their_content"] or observed["doubtful"]:  # one delivery proves one item only
        why.append("conflicting_records")
    if observed["unresolved"] and steps.get("card", {}).get("state") != "done":  # verifying expands nothing
        why.append("expansion_stopped")
    pin = observed["pin"]
    owner = observed["owner"] if pin is None else pin["owner"]  # the one delivery is, and stays, private to
    if item_id(key) != iid or world.owner != owner \
            or (pin is not None and pin != {"key": key, "trusted": t, "owner": observed["owner"]}):
        why.append("identity_changed")
    if pin is None and steps:  # effects were recorded for an identity that isn't
        why.append("store_unavailable")
    if sha is None:
        why.append("original_hash_missing")
    if t["approval"] is None:
        why.append("approval_missing")
    elif (t["approval"]["plan_hash"], t["approval"]["copy_hash"]) != (t["plan_hash"], t["copy_hash"]):
        why.append("approval_drift")
    if (card["plan_hash"], card["copy_hash"], card["approval"]) != (t["plan_hash"], t["copy_hash"], "Approved"):
        why.append("approval_drift")
    failure = t["failure"]
    if failure is None or (sha and failure["export_sha256"] != sha):
        why.append("failure_record_missing")
    elif failure["reason"] not in RECOVERABLE:
        why.append("failure_not_recoverable")
    if sha and observed["original"] != sha:
        why.append("original_changed")
    if card["archived"] or (card["source"], card["cut"], card["version"]) != (key["source"], key["cut"], key["version"]):
        why.append("card_drift")
    moved = steps.get("transition", {}).get("state")
    allowed = {None: ("Blocked",), "claimed": ("Blocked", "Rendered"), "done": ("Rendered",),
               "failed": ("Blocked",)}[moved]
    if card["production_status"] not in allowed:
        why.append("card_drift")
    baseline = steps.get("qa", {}).get("evidence", {}).get("baseline")
    if baseline and baseline != {k: card[k] for k in CARD_KEPT}:
        why.append("card_drift")
    for hold in card["holds"]:
        if hold in DOT_HOLDS:
            why.append("editorial_hold_blocks")
        elif hold not in KEPT_HOLDS:
            why.append("unknown_hold")
    for name, code in (("active", "active_process"), ("pending_writes", "pending_write"),
                       ("queued", "conflicting_queue")):
        if c[name]:
            why.append(code)
    previews = [r for r in c["receipts"] if r["kind"] == "drive_preview"]
    if any(r["kind"] != "drive_preview" for r in c["receipts"]):
        why.append("downstream_delivery")
    if any(r["state"] != "verified" or r["sha256"] != sha for r in previews):
        why.append("uncertain_delivery")
    if len({r["file_id"] for r in previews}) > 1:
        why.append("duplicate_delivery")
    shown = card["preview"]
    elsewhere = shown and shown != _wanted(world, iid, key, sha, shown["file_id"])
    if steps.get("card", {}).get("state") == "done":  # exactly the recorded preview and its private file
        done = steps["card"]["evidence"]
        if elsewhere or shown != done:
            why.append("preview_unverified")
        f = files.get(done["file_id"])
        if f is None or (f["sha256"], f["owner"], f["access"], f["mime"]) \
                != (done["sha256"], owner, [owner], "video/mp4"):
            why.append("preview_unverified")
    elif elsewhere:  # a link elsewhere is conflicting evidence
        why.append("uncertain_delivery")
    if sha and "original_changed" not in why:  # before anything moves, not only when it is time to upload
        upload = steps.get("upload", {})
        saved, delivered = upload.get("evidence", {}).get("file_id"), upload.get("state") == "done"
        found = _existing(iid, key, sha, c, files)
        if len(known | found | ({saved} if saved else set())) > 1:  # a substitute counts beside what vanished
            why.append("duplicate_delivery")
        size = observed["size"]
        for file_id in sorted(known | found):  # anything ever observed must still be there, unchanged
            if not _file_ok(files, owner, file_id, sha, size):
                why.append("preview_unverified" if delivered and file_id == saved else "uncertain_delivery")
        if delivered and saved not in known | found:
            why.append("preview_unverified")
    qa = steps.get("qa", {})
    if qa.get("state") == "done" and not _qa_bound(qa["evidence"], t):  # other requirements now: never reused
        why.append("qa_evidence_mismatch")
    if card["publish_decision"] == "Bank":  # preview_delivery holds these too
        why.append("post_banked")
    if c["automation_can_release"] or card["publish_decision"] == "Schedule":
        why.append("release_not_isolated")
    if not all(c["permissions"].values()):
        why.append("permission_missing")
    if expect and (code := expect(key, t, c, files)):
        why.append(code)
    if why:
        raise Stop(*why)
    return key, t, c, files


def _authorized(world, iid: str, sha: str) -> bool:
    a = _read(lambda: world.authorization(iid), check_authorization)
    return a is not None and a["item_id"] == iid and a["export_sha256"] == sha \
        and sorted(a["actions"]) == sorted(ACTIONS)


# ---------- journal ----------

def _sync(folder: Path) -> None:
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mark(folder: Path) -> None:
    """From here on a journal has existed in this folder. Written before the first claim can be."""
    with open(folder / MARKER, "a") as f:
        os.fsync(f.fileno())
    _sync(folder)


def _create(path: Path) -> None:
    """A first journal is built aside and renamed into place whole."""
    tmp = path.with_name(f"{path.name}.new")
    tmp.unlink(missing_ok=True)  # left by an interrupted first run; it is never read
    with contextlib.closing(sqlite3.connect(tmp, isolation_level=None)) as db:
        db.execute("pragma synchronous = full")
        db.executescript("begin immediate; create table effects (item text, step text, state text not null, "
                         "evidence text not null, primary key (item, step)); create table seen (item text, "
                         "file_id text, primary key (item, file_id)); create table holds (item text, code text, "
                         "primary key (item, code)); create table content (item text, sha256 text, "
                         "primary key (item, sha256)); create table pins (item text primary key, record text not null); "
                         f"pragma user_version = {JOURNAL_V}; commit;")
    os.replace(tmp, path)


def _journal(state: Path, write: bool):
    """The effect journal, or None when reading and there is none. One row per (item, step), claimed before the step."""
    path = Path(state) / "held-recovery.db"
    try:
        if not path.exists():
            if (Path(state) / MARKER).exists():  # it was here: what it recorded is lost
                raise Stop("store_unavailable")
            if not write:
                return None
            _create(path)
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={'rw' if write else 'ro'}", uri=True,
                             isolation_level=None)
        try:
            # an empty, damaged or other version's journal is never initialized, read as this one's, or rewritten
            if db.execute("pragma user_version").fetchone()[0] != JOURNAL_V:
                raise Stop("store_unavailable")
            db.execute("select item, step, state, evidence from effects limit 1")
            db.execute("select item, file_id from seen limit 1")
            db.execute("select item, code from holds limit 1")
            db.execute("select item, sha256 from content limit 1")
            db.execute("select item, record from pins limit 1")
            if write:
                db.execute("pragma synchronous = full")
                _mark(Path(state))
        except BaseException:
            db.close()
            raise
        return db
    except (sqlite3.Error, OSError) as e:
        raise Stop("store_unavailable") from e


def _check_row(step: str, state: str, ev) -> None:
    """Exactly what this module writes for that step and state; anything else raises."""
    if state == "failed":
        codes = {"qa": ("qa_failed", "qa_excluded", "qa_uncertain", "qa_evidence_mismatch", "staged_changed"),
                 "upload": ("staged_changed",)}.get(step, ())
        codes = (*(STAGE_CODES if step == "stage" else codes), "not_sent")
        _need(isinstance(ev, dict) and ev.get("code") in codes)
    if step == "qa":
        _keys(ev, "baseline" + {"claimed": "", "done": " result", "failed": " code"}[state])
        base = _keys(ev["baseline"], " ".join(CARD_KEPT))
        _need(all(isinstance(base[k], str) for k in ("publish_decision", "plan_hash", "copy_hash", "approval")))
        _need(base["publish_time"] is None or isinstance(base["publish_time"], str))
        for hold in _list(base["holds"]):
            _ident(hold)
        if state == "done":
            r = check_qa(ev["result"])
            _need(r["playback"] == "pass" and r["visual"] == "pass")
    elif step == "upload":
        _keys(ev, "file_id code" if state == "failed" else "file_id")
        _ident(ev["file_id"])
    elif step in ("stage", "transition"):
        _keys(ev, "code" if state == "failed" else "")
    else:  # card: the preview as it was written
        _keys(ev, "status file_id sha256 version qa link" + (" code" if state == "failed" else ""))
        _ident(ev["file_id"]), _sha(ev["sha256"])
        _need(type(ev["version"]) is int and (ev["status"], ev["qa"]) == (READY, "passed")
              and ev["link"] == f"synthetic://drive/{ev['file_id']}")


def _steps(db, iid: str) -> dict:
    if db is None:
        return {}
    try:
        rows = db.execute("select step, state, evidence from effects where item = ?", (iid,)).fetchall()
        steps = {s: {"state": st, "evidence": _json(ev)} for s, st, ev in rows}
        order = STEPS[:len(steps)]  # no step without every earlier one, each of them done
        if len(rows) != len(steps) or set(steps) != set(order) \
                or any(steps[s]["state"] != "done" for s in order[:-1]):
            raise ValueError("impossible journal")
        for name, row in steps.items():
            if row["state"] not in ("claimed", "done", "failed"):
                raise ValueError("unknown journal state")
            _check_row(name, row["state"], row["evidence"])
        if "card" in steps:  # the completion names the file uploaded, the bytes that passed and this version
            done = steps["card"]["evidence"]
            if (done["file_id"], done["sha256"]) != (steps["upload"]["evidence"]["file_id"],
                                                     steps["qa"]["evidence"]["result"]["sha256"]) \
                    or not iid.endswith(f"@v{done['version']}"):
                raise ValueError("steps disagree")
        return steps
    except (sqlite3.Error, ValueError, TypeError, RecursionError, Stop) as e:
        raise Stop("store_unavailable") from e


def _record(db, iid: str, step: str, state: str, evidence: dict, new: bool = False) -> None:
    text = json.dumps(evidence, sort_keys=True)
    try:
        if new:  # the primary key makes a second claim impossible
            db.execute("insert into effects (item, step, state, evidence) values (?, ?, ?, ?)", (iid, step, state, text))
        else:
            db.execute("update effects set state = ?, evidence = ? where item = ? and step = ?", (state, text, iid, step))
    except sqlite3.Error as e:
        raise Stop("store_unavailable") from e


@contextlib.contextmanager
def _owned(state: Path):
    """Exclusive ownership. The lock file is never removed; the lock goes with its process."""
    try:
        f = open(Path(state) / ".held-recovery.lock", "a")
    except OSError as e:
        raise Stop("store_unavailable") from e
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise Stop("owned_elsewhere") from e
        yield


# ---------- the report ----------

def _entry(iid: str, state: str, codes=(), qa: bool = False, preview: bool = False, **extra) -> dict:
    return {"item": iid, "state": state, "qa_passed": qa, "preview_verified": preview,
            "reasons": [{"code": c, "owner": REASONS[c][0], "next_action": REASONS[c][1]} for c in codes], **extra}


def _wanted(world, iid: str, key: dict, sha: str, file_id: str) -> dict:
    return {"status": READY, "file_id": file_id, "sha256": sha, "version": key["version"], "qa": "passed",
            "link": f"synthetic://drive/{file_id}"}


def _file_ok(files: dict, owner: str, file_id: str, sha: str, size: int) -> bool:
    f = files.get(file_id)
    return f is not None and (f["sha256"], f["size"], f["owner"], f["access"], f["mime"]) \
        == (sha, size, owner, [owner], "video/mp4")


def _verify(world, iid: str, steps: dict, seen: _Seen) -> None:
    """A journal row alone proves nothing. Everything is read and judged twice; the second, complete observation must
    pass every gate, match the first, and itself show the delivered file and the card's preview."""
    _evaluate(world, iid, steps, seen, looks=2)


def _qa_current(world, iid: str, steps: dict) -> bool:
    """The recorded pass still matches the requirements and the original's bytes as they are now."""
    qa = steps.get("qa", {})
    if qa.get("state") != "done":
        return False
    try:
        t = _read(lambda: world.trusted(iid), check_trusted)
        return _qa_bound(qa["evidence"], t) \
            and _read(lambda: file_sha256(world.original(iid))) == t["export_sha256"]
    except Stop:
        return False


def _recorded(state: Path, iid: str) -> dict:
    """This item's journal rows, read only, for reporting; nothing when they can't be trusted."""
    try:
        db = _journal(state, write=False)
        try:
            return _steps(db, iid)
        finally:
            if db is not None:
                db.close()
    except Stop:
        return {}


def _same_owner(world, owner: str) -> None:
    if world.owner != owner:
        raise Stop("identity_changed")


def _finished(world, iid: str, steps: dict, seen: _Seen) -> dict:
    """The report entry of a recovery whose last step is recorded. Reads only."""
    try:
        owner = world.owner
        _verify(world, iid, steps, seen)
        pin = seen.pinned(iid)
        _same_owner(world, owner if pin is None else pin["owner"])  # still, as it is reported
    except Stop as e:
        seen.hold(iid, e.codes)
        return _entry(iid, "held", e.codes, qa=_qa_current(world, iid, steps))
    return _entry(iid, "recovered", qa=True, preview=True)


def _unfinished(world, db, iid: str, seen: _Seen) -> None:
    """Another item's recovery that didn't finish, or no longer verifies, stops any expansion."""
    if db is None:
        return
    try:
        others = db.execute("select distinct item from effects where item != ?", (iid,)).fetchall()
    except sqlite3.Error as e:
        raise Stop("store_unavailable") from e
    for (other,) in others:
        steps = _steps(db, other)
        if steps.get("card", {}).get("state") != "done" or _finished(world, other, steps, seen)["state"] != "recovered":
            raise Stop("expansion_stopped")


def _spent(steps: dict) -> None:
    """A check that left no result, or any step that failed or was withdrawn, is never run again."""
    if steps.get("qa", {}).get("state") == "claimed":
        raise Stop("qa_interrupted")
    for row in steps.values():
        if row["state"] == "failed":
            raise Stop(row["evidence"]["code"])


def report(world, state: Path | None = None) -> list[dict]:
    """Every listed item's eligibility. Writes nothing: no journal, lock, staging copy, check or card."""
    out, owner = [], world.owner
    for iid in world.ids_listed():
        steps: dict = {}
        try:
            db = _journal(state, write=False) if state else None
            try:
                steps, seen = _steps(db, iid), _Seen(db, keep=False)
                if steps.get("card", {}).get("state") == "done":
                    out.append(_finished(world, iid, steps, seen))
                    continue
                _unfinished(world, db, iid, seen)
                _, t, _, _ = _evaluate(world, iid, steps, seen)
                _spent(steps)
                if any(v["state"] != "done" for name, v in steps.items() if name != "stage"):  # staging may be redone
                    raise Stop("effect_uncertain")
                entry = _entry(iid, "eligible", qa=_qa_current(world, iid, steps),
                               authorized=_authorized(world, iid, t["export_sha256"]))
                pin = seen.pinned(iid)
                _same_owner(world, owner if pin is None else pin["owner"])
                out.append(entry)
            finally:
                if db is not None:
                    db.close()
        except Stop as e:
            out.append(_entry(iid, "held", e.codes, qa=_qa_current(world, iid, steps)))
    if world.owner != owner:  # it moved during the report: nothing above stands
        out = [e if e["state"] == "held" else _entry(e["item"], "held", ["identity_changed"], qa=e["qa_passed"])
               for e in out]
    return out


# ---------- the rehearsal ----------

def _staged(world, iid: str, state: Path, sha: str) -> Path:
    """A verified copy to check and deliver; the original is only ever read. Every failure is a Stop."""
    folder = Path(state) / "staging"
    path = folder / f"{sha}.mp4"
    try:
        folder.mkdir(exist_ok=True)
        if not path.is_file() or file_sha256(path) != sha:
            tmp = folder / f"{sha}.{os.getpid()}.tmp"
            tmp.write_bytes(world.original(iid).read_bytes())
            os.replace(tmp, path)
        if file_sha256(path) != sha:
            raise Stop("original_changed")
    except Stop:
        raise
    except Exception as e:  # noqa: BLE001  (whatever went wrong, the recovery has failed and is recorded)
        raise Stop("evidence_unavailable") from e
    return path


def _intact(path: Path, sha: str) -> bool:
    try:
        return file_sha256(path) == sha
    except OSError:
        return False


def _qa_bound(evidence: dict, t: dict) -> bool:
    want = {**t["qa_requirements"], "sha256": t["export_sha256"], "playback": "pass", "visual": "pass"}
    return evidence.get("result") == want


def recover(world, iid: str, state: Path) -> dict:
    """Recover one named item, at most once per step. There is no bulk form. Every step is claimed in the journal
    before it runs; a claim found unfinished is adopted only when the world shows exactly its result, else held."""
    if not isinstance(world, SyntheticWorld):
        raise TypeError("only a synthetic world can be rehearsed")
    steps: dict = {}
    try:
        with _owned(state):
            db = _journal(state, write=True)
            try:
                steps, seen = _steps(db, iid), _Seen(db, keep=True)
                if not steps and iid not in world.ids_listed() and not seen.holds(iid):
                    raise Stop("evidence_unavailable")  # nothing was ever here: leave no mark that stops the others
                if steps.get("card", {}).get("state") == "done":
                    return _finished(world, iid, steps, seen)
                try:
                    _run(world, iid, Path(state), db, steps, seen)
                except Stop as e:
                    seen.hold(iid, e.codes)
                    raise
                return _finished(world, iid, _steps(db, iid), seen)
            finally:
                db.close()
    except Stop as e:
        return _entry(iid, "held", e.codes, qa=_qa_current(world, iid, steps or _recorded(state, iid)))


def _run(world, iid: str, state: Path, db, steps: dict, seen: _Seen) -> None:
    def gate() -> tuple[dict, dict, dict, dict]:
        """Identity, records, holds and authority as they are right now: before every effect."""
        _unfinished(world, db, iid, seen)
        key, t, c, files = _evaluate(world, iid, steps, seen)
        if not _authorized(world, iid, t["export_sha256"]):
            raise Stop("not_authorized")
        _same_owner(world, seen.pinned(iid)["owner"])  # after the last read, right before what follows
        return key, t, c, files

    def claim(step: str, evidence: dict) -> None:
        _record(db, iid, step, "claimed", evidence, new=True)
        steps[step] = {"state": "claimed", "evidence": evidence}

    def settle(step: str, state_: str, evidence: dict) -> None:
        _record(db, iid, step, state_, evidence)
        steps[step] = {"state": state_, "evidence": evidence}

    def attempt(effect) -> None:
        """An error from a write doesn't say whether it landed; the readback that follows decides."""
        with contextlib.suppress(Exception):
            effect()

    def send(step: str, evidence: dict, effect, still=None):
        """Claim, then read records, authority and matches again, then the effect with nothing in between. A step
        that no longer passes is recorded as withdrawn."""
        claim(step, evidence)
        try:
            _, _, now, files = gate()
            if still and not still(now):
                raise Stop("card_drift")
            if not _intact(staged, sha):  # the staged bytes are still the pinned ones
                raise Stop("staged_changed")
        except Stop as e:
            code = "staged_changed" if e.codes[0] == "staged_changed" and step in ("qa", "upload") else "not_sent"
            settle(step, "failed", {**evidence, "code": code})
            raise
        return effect(now, files)

    key, t, c, _ = gate()
    _spent(steps)
    sha, trusted, owner = t["export_sha256"], t, seen.pinned(iid)["owner"]

    # 0. the staging copy. Recorded first, so a failure or a crash here also stops any other item. A crash leaves
    # nothing outside this folder, so the same item may stage again.
    if "stage" not in steps:
        claim("stage", {})
    try:
        gate()  # right before any copy, on a first run and on a resume
        staged = _staged(world, iid, state, sha)
    except Stop as e:
        if steps["stage"]["state"] == "claimed":
            code = e.codes[0] if e.codes[0] in STAGE_CODES else "not_sent"
            settle("stage", "failed", {"code": code})
        raise
    if steps["stage"]["state"] == "claimed":
        settle("stage", "done", {})

    # 1. every playback and visual check, on the staging copy
    if "qa" not in steps:
        key, t, c, _ = gate()
        baseline = {k: c["card"][k] for k in CARD_KEPT}

        def check(*_):
            """(result, intact). The checks get a private copy written from the bytes just hashed."""
            try:
                data = staged.read_bytes()
                if hashlib.sha256(data).hexdigest() != sha:
                    return None, False
                with tempfile.TemporaryDirectory(dir=staged.parent) as private:
                    copy_ = Path(private) / staged.name
                    copy_.write_bytes(data)
                    try:
                        result = _read(lambda: world.qa(iid, copy_), check_qa)
                    except Stop:
                        result = None
                    return result, _intact(copy_, sha) and _intact(staged, sha)
            except OSError:
                return None, False
        result, intact = send("qa", {"baseline": baseline}, check)
        if not intact:
            settle("qa", "failed", {"baseline": baseline, "code": "staged_changed"})
            raise Stop("staged_changed")
        if result is None:
            settle("qa", "failed", {"baseline": baseline, "code": "qa_uncertain"})
            raise Stop("qa_uncertain")
        t = _read(lambda: world.trusted(iid), check_trusted)
        if t != trusted:  # what was checked is no longer what is trusted
            settle("qa", "failed", {"baseline": baseline, "code": "qa_evidence_mismatch"})
            raise Stop("identity_changed", "qa_evidence_mismatch")
        code = None
        if result["visual"] == "excluded":
            code = "qa_excluded"
        elif result["playback"] == "fail":
            code = "qa_failed"
        elif result["playback"] != "pass" or result["visual"] != "pass":
            code = "qa_uncertain"
        elif not _qa_bound({"result": result}, t):
            code = "qa_evidence_mismatch"
        if code:
            settle("qa", "failed", {"baseline": baseline, "code": code})
            raise Stop(code)
        settle("qa", "done", {"baseline": baseline, "result": result})
        _same_owner(world, owner)  # a move while the checks ran is kept even if it moves back
    if not _qa_bound(steps["qa"]["evidence"], t):  # other bytes, interval, policy or sampler: never reused
        raise Stop("qa_evidence_mismatch")

    # 2. the guarded state transition
    step = steps.get("transition")
    if step is None:
        gate()
        send("transition", {}, lambda *_: attempt(lambda: world.set_status(iid, "Rendered")),
             still=lambda now: now["card"]["production_status"] == "Blocked")
    if steps["transition"]["state"] != "done":
        _evaluate(world, iid, steps, seen, expect=lambda _k, _t, now, _f:
                  None if now["card"]["production_status"] == "Rendered" else "effect_uncertain")
        settle("transition", "done", {})

    # 3. one private file, under an ID saved before the upload
    size = _read(lambda: world.original(iid).stat().st_size)
    name = _preview_name(key, sha)
    step = steps.get("upload")
    if step is None:
        _, _, c, files = gate()
        existing = _existing(iid, key, sha, c, files)
        if len(existing) > 1:
            raise Stop("duplicate_delivery")
        if existing:  # reconcile what is there; never upload beside it
            file_id = existing.pop()
            if not _file_ok(files, owner, file_id, sha, size):
                raise Stop("uncertain_delivery")
            claim("upload", {"file_id": file_id})
        else:
            file_id = _read(lambda: world.new_id(iid, sha), _ident)
            try:
                data = staged.read_bytes()
            except OSError:
                data = None
            if data is None or hashlib.sha256(data).hexdigest() != sha:
                claim("upload", {"file_id": file_id})
                settle("upload", "failed", {"file_id": file_id, "code": "staged_changed"})
                raise Stop("staged_changed")

            def create(_, now_files):
                if file_id not in now_files:  # the gate passed, so a file already there is this one: adopted
                    attempt(lambda: world.upload(file_id, name, data))
            send("upload", {"file_id": file_id}, create)
    file_id = steps["upload"]["evidence"]["file_id"]
    missing = "effect_uncertain" if steps["upload"]["state"] != "done" else "preview_unverified"
    _evaluate(world, iid, steps, seen, expect=lambda _k, _t, _c, now:
              None if _file_ok(now, owner, file_id, sha, size) else missing)
    if steps["upload"]["state"] != "done":
        settle("upload", "done", {"file_id": file_id})

    # 4. the card: only the preview fields
    want = _wanted(world, iid, key, sha, file_id)
    step = steps.get("card")
    if step is None:
        gate()

        def write(now, _):
            if now["card"]["preview"] != want:
                attempt(lambda: world.write_preview(iid, want))
        send("card", want, write)
    _evaluate(world, iid, steps, seen, expect=lambda _k, _t, now, _f:  # holds, decision, time and copy as they were
              None if now["card"]["preview"] == want else "effect_uncertain")
    settle("card", "done", want)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=("report", "rehearse"))
    ap.add_argument("records", type=Path)
    ap.add_argument("--item")
    a = ap.parse_args(argv)
    if (a.command == "rehearse") != bool(a.item):
        ap.error("rehearse takes exactly one --item; report takes none")
    with tempfile.TemporaryDirectory(prefix="held-recovery-") as tmp:  # nothing outlives the rehearsal
        state = Path(tmp) / "state"
        state.mkdir()
        try:
            doc = _json(a.records.read_text())
            world = SyntheticWorld(doc, Path(tmp))
            if a.command == "report":
                out = {"synthetic": True, "items": report(world)}
            else:
                first = recover(world, a.item, state)
                before = len(world.effects)
                again = recover(world, a.item, state)
                out = {"synthetic": True, "first": first, "repeat": again,
                       "repeat_effects": len(world.effects) - before}
        except (OSError, ValueError, RecursionError, Stop):
            print("the records can't be read as synthetic held-recovery records", file=sys.stderr)
            return 2
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
