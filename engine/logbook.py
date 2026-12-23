#!/usr/bin/env python3
"""Production log: every decision production makes is queued here and sent to the shared Notion "Production log"
(pipeline.json notion.log) by engine/sync.py, so the reviewer and the creator (pipeline.json "people") see what
happened and why.

emit() only appends to workspace/<name>/data/outbox.jsonl (cheap, no network); sync.py flushes it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import locker_room
from frame_coverage import QAError


# ---------- reviewer contact (pipeline.json "production_contact", off by default; docs/production-contact.md) ----------

CONTACT_CLASSES = ("operational", "technical", "owner-relay", "protected")  # closed: a call site names one or none
ROUTES = "contact-routes"  # data/: one file per routed row, named by its op
# a line of a relayed row's own Details: it only ever keeps that row open, and proves nothing about anyone
OWNER_MARK = "[owner-relay] A log reply doesn't close this."
# only ever makes a notice stay direct: safety, security, device and sign-in troubles reach the creator themselves
PROTECTED = re.compile(r"safety|security|sign(?:ed)?[ -]?in\b|logged[ -]in|log[ -]in to|\blogin\b|password|credential|token|"
                       r"unauthori[sz]ed|forbidden|\bapi 40[13]\b|permission denied|not permitted|access was refused|"
                       r"usage limit|quota|rate limit|setup-token|no space|disk space|\bdevice\b", re.I)


def _same(name: str) -> str:
    """A name compared whatever its case, spacing or dashes."""
    return re.sub(r"[\s_\-\u2010-\u2015\u2212]+", "", unicodedata.normalize("NFKC", name)).casefold()


def contact(cfg: dict) -> dict:
    """{"on": opted in, "reviewer": the follow-up contact's For name or None, "creator": name or None,
    "problem": why an opted-in profile can't route, or None}. Both names must be written in people (no default is ever
    guessed) and differ; Notion identities, when both are set, must be two different Notion IDs. One shared ID is allowed
    only with shared_account_roles exactly true and a valid delegated sign-off (common.delegated), and that switch also
    needs both identities. The names are For options, never proof of who anyone is."""
    sec = cfg.get("production_contact")
    out = {"on": isinstance(sec, dict) and sec.get("enabled") is True, "reviewer": None, "creator": None, "problem": None}
    if not out["on"]:
        return out

    def bad(why: str) -> dict:
        return dict(out, problem=why)

    people_ = cfg.get("people") if isinstance(cfg.get("people"), dict) else {}
    names = {}
    for role in ("creator", "reviewer"):
        v = people_.get(role)
        v = v.strip() if isinstance(v, str) else ""
        if not v or len(v) > 100 or "," in v or any(unicodedata.category(c)[0] == "C" for c in v) \
                or _same(v) in ("", "everyone", "production"):
            return bad(f"people.{role} isn't set to a usable name")
        names[role] = v
    if _same(names["creator"]) == _same(names["reviewer"]):
        return bad("people.reviewer is the creator")
    review = cfg.get("production_review")
    ids = review.get("identities") if isinstance(review, dict) else None
    shared, got = sec.get("shared_account_roles") is True, {}
    if ids is not None:
        import common
        if not isinstance(ids, dict):
            return bad("production_review.identities isn't a mapping")
        got = {r: ids.get(r) for r in ("creator", "reviewer") if ids.get(r)}
        if any(common.notion_uuid(v) is None for v in got.values()):
            return bad("a Notion identity isn't a Notion ID")
        if len(got) == 2 and common.notion_uuid(got["creator"]) == common.notion_uuid(got["reviewer"]) \
                and not (shared and common.delegated(cfg)):  # delegated() holds these same two IDs to one account
            return bad("the reviewer's Notion identity is the creator's")
    if shared and len(got) != 2:
        return bad("shared_account_roles needs both production_review.identities")
    return dict(out, **names)


def contact_for(cfg: dict, for_: str, cls: str | None, *text: str) -> str:
    """Who an unresolved notice goes to: the reviewer in place of the creator, only for a routed class of an opted-in,
    valid profile; otherwise for_ unchanged (unknown, unnamed and protected classes included). text: the notice itself,
    which can only keep it direct."""
    c = contact(cfg)
    if c["problem"]:
        _warn_contact(cfg, c["problem"])
    if not c["reviewer"] or for_ != c["creator"] or cls not in CONTACT_CLASSES or cls == "protected":
        return for_
    return for_ if PROTECTED.search("\n".join(str(t or "") for t in text)) else c["reviewer"]


def _write_route(cfg: dict, op: str, rec: dict) -> None:
    d = cfg["data"] / ROUTES
    d.mkdir(exist_ok=True)
    tmp = d / f"{op}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, d / f"{op}.json")


def _route(p: Path) -> dict | None:
    """A route record, whole and well formed, or None (the row is then unclassified)."""
    try:
        r = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    from dot_requests import seconds

    def text(k) -> bool:
        return isinstance(r.get(k), str) and bool(r[k].strip())

    ok = isinstance(r, dict) and re.fullmatch(r"[0-9a-f]{12}", p.stem) and r.get("op") == p.stem \
        and r.get("class") in CONTACT_CLASSES and text("to") and text("ref") and text("at") \
        and seconds(r["at"]) is not None \
        and (r.get("row") is None or (isinstance(r["row"], str) and re.fullmatch(r"[0-9a-f]{32}", r["row"])))
    return r if ok else None


def bind_route(cfg: dict, op: str, found: list) -> None:
    """Tie a route to its Notion row, from the API's own readback of the row that carries this op (exactly one). Best
    effort: it never raises, so it can't delay or repeat a notice."""
    try:
        r = _route(cfg["data"] / ROUTES / f"{op}.json")
        pid = str(found[0].get("id") or "").replace("-", "") if len(found) == 1 else ""
        if r and not r.get("row") and re.fullmatch(r"[0-9a-f]{32}", pid):
            _write_route(cfg, op, dict(r, row=pid))
    except Exception:  # noqa: BLE001
        print("log: a contact route couldn't be tied to its row; it stays unclassified")


def routes(cfg: dict) -> dict:
    """Notion row ID → its route record, for the rows that have a readable, bound one."""
    out = {}
    for p in (cfg["data"] / ROUTES).glob("*.json"):
        r = _route(p)
        if r and r.get("row"):
            out[r["row"]] = r
    return out


def plain_notion(text) -> str:
    """A row's text with Notion's markdown escapes taken out (the Claude read returns them)."""
    return re.sub(r"\\([\\_*#\[\]`~])", r"\1", str(text or ""))


def owner_relay_waiting(cfg: dict, row: dict) -> bool:
    """A production row whose owner relay a log reply may not close, whoever For names now: nothing production records
    shows the creator's decision, so it waits until a person closes it. Told from the row's own marker line, or from the
    route records by the row's ID or op; a record that can't be read counts too. This only ever leaves a row open."""
    if row.get("Who") != "Production":
        return False
    if OWNER_MARK in plain_notion(row.get("Details")).splitlines():
        return True
    pid = re.search(r"([0-9a-f]{32})(?![0-9a-f])", str(row.get("url") or "").split("?")[0].replace("-", ""))
    if pid and (routes(cfg).get(pid[1]) or {}).get("class") == "owner-relay":
        return True
    for op in re.findall(r"\[log ([0-9a-f]{12})\]", plain_notion(row.get("Details"))):
        p = cfg["data"] / ROUTES / f"{op}.json"
        if p.exists() and (_route(p) or {"class": "owner-relay"})["class"] == "owner-relay":
            return True
    return False


def _warn_contact(cfg: dict, problem: str) -> None:
    """Say once per distinct problem that an opted-in profile's notices stay with the creator."""
    p = cfg["data"] / ".contact-warning"
    try:
        if p.exists() and p.read_text() == problem:
            return
        p.write_text(problem)
    except OSError:
        return
    print(f"WARNING: production_contact is on but unusable ({problem}); notices go to the creator")


def emit(cfg: dict, ref: str, kind: str, entry: str, details: str = "", *, card: str | None = None,
         status: str = "Done", for_: str = "Everyone", prod_status: str | None = None,
         blocked_reason: str | None = None, contact_class: str | None = None) -> None:
    """Queue one log row. kind: a Type option of the log (Held, Rendered, Question, ...). status Open = needs an answer.
    for_: "creator" or "reviewer" (the profile's people, by name in the log) or a For option as is.
    prod_status: also set the card's "Production status" to this value. Any status but the blocked one clears the
    card's blocked reason (blocked() sets it), so a card that moves on never keeps an old reason."""
    if not (cfg.get("notion") or {}).get("log"):
        return
    if for_ in ("creator", "reviewer"):
        from common import people
        for_ = people(cfg)[for_]
    row = {"at": now_iso(), "ref": ref, "type": kind,
           "entry": entry[:180], "details": details[:1900], "card": card, "status": status, "for": for_,
           "prod_status": prod_status}
    if prod_status and card:
        row["blocked_reason"] = (blocked_reason or "")[:1900] if prod_status == blocking(cfg)["status"] else ""
        if prod_status != blocking(cfg)["status"]:
            st = _state(cfg, "blocked.json")
            if st.pop(ref, None) is not None:
                _save(cfg, "blocked.json", st)
    import common
    # a production_review that isn't a mapping is off, so it never loses a notice
    one_pass = isinstance(cfg.get("production_review") or {}, dict) and common.one_pass(cfg)
    routed = None
    if status == "Open":
        direct = row["for"]
        to = contact_for(cfg, direct, contact_class, entry, details)  # the whole notice, before it is shortened
        if to != direct:
            row["for"], row["contact"], routed = to, contact_class, to
    if routed or one_pass:  # the row's own id, written with it: an interrupted send is recognised, never repeated
        import uuid
        row["op"] = uuid.uuid4().hex[:12]
    if routed:  # recorded before the row can be created; a failure leaves it unclassified and never stops the notice
        try:
            _write_route(cfg, row["op"], {"op": row["op"], "class": contact_class, "to": routed, "ref": ref,
                                          "at": row["at"], "row": None})
        except OSError:
            print("log: a contact route couldn't be recorded; the row will be unclassified")
            if contact_class == "owner-relay":  # without its record a reply could close it: it stays with the creator
                row["for"] = direct
                row.pop("contact")
                if not one_pass:
                    row.pop("op")
    if row.get("contact") == "owner-relay":  # kept with the row itself, whatever becomes of the local record
        row["details"] = f"{details[:1899 - len(OWNER_MARK)]}\n{OWNER_MARK}"
    with open(cfg["data"] / "outbox.jsonl", "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def changed(cfg: dict, line: str) -> None:
    """One thing this run changed, for its single summary row (batch_done)."""
    cfg.setdefault("_changes", []).append(line)


def batch_done(cfg: dict, for_: str = "reviewer", what: str = "Live highlights: {n} change(s)") -> None:
    """One log row for everything a run changed; none when nothing did."""
    lines = cfg.pop("_changes", None) or []
    if lines:
        emit(cfg, "live-batch", "Note", what.replace("{n}", str(len(lines))), "- " + "\n- ".join(lines), for_=for_)


def live_route(cfg: dict, con: sqlite3.Connection, ref: str) -> str | None:
    """How a post goes out under the production review: "package" (a live highlight: one signed-off release package,
    release.py), "legacy" (a live highlight that already had Metricool drafts or a Metricool state before the review was
    switched on and no package: held for reconciliation, never shared, swapped, cleaned up, moved, scheduled or
    released by the old steps), or None (not a live highlight in one pass: every other post keeps its own steps)."""
    import common
    if not common.one_pass(cfg):
        return None
    try:
        r = con.execute("select plan from scripts where source_id = ?", (ref,)).fetchone()
        p = con.execute("select status, meta from publish where source_id = ?", (ref,)).fetchone()
    except sqlite3.OperationalError:
        return None
    try:
        plan = json.loads((r or [None])[0] or "{}")
    except ValueError:
        plan = {}
    if not r or not common.one_pass(cfg, plan):
        return None
    m = json.loads(p[1] or "{}") if p else {}
    if not p or m.get("package"):
        return "package"
    legacy = p[0] in ("draft", "scheduled", "published", "gone") or bool(m.get("metricool")) or bool(m.get("swap_pending"))
    return "legacy" if legacy else "package"


def packaged(cfg: dict, con: sqlite3.Connection, ref: str) -> bool:
    """A live highlight under the production review that goes out as one signed-off release package (release.py)."""
    return live_route(cfg, con, ref) == "package"


def legacy_live(cfg: dict, con: sqlite3.Connection, ref: str) -> bool:
    """A live highlight that was already in Metricool before the production review: held, see live_route()."""
    return live_route(cfg, con, ref) == "legacy"


PACKAGE_MARKS = ("package", "package_view")  # what package_post() writes into a publish record, whole or in part


def package_evidence(con: sqlite3.Connection, ref: str, meta: dict | None = None) -> bool:
    """Whether a post's publish record durably says the production review made it a release package, read from the
    record alone and never from the profile's current switches: its status is "package" (publish.package_post(), even
    before a package is complete), or its meta holds package metadata (PACKAGE_MARKS), whole or partial. meta: the
    record's meta as the caller holds it (it may be ahead of the database, or behind it): evidence in either one counts,
    so a caller's empty or stale meta never hides a package marker the database holds. A record that can't be read as a
    mapping is evidence when its text names a package (fail closed). A database that can't be read (any error but a
    missing publish table) is evidence (fail closed). No publish table and no marker in meta, or no record: none."""
    def marked(m) -> bool:
        if isinstance(m, dict):
            return any(k in m for k in PACKAGE_MARKS)
        return "package" in json.dumps(m, default=str)

    if meta is not None and marked(meta):
        return True
    try:
        row = con.execute("select status, meta from publish where source_id = ?", (ref,)).fetchone()
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):
            return False
        return True
    except Exception:  # noqa: BLE001  (a record that can't be read is evidence, never ordinary)
        return True
    if not row:
        return False
    if row[0] == "package":
        return True
    try:
        stored = json.loads(row[1] or "{}")
    except (ValueError, TypeError):
        return "package" in str(row[1])
    return marked(stored)


def package_held(cfg: dict, con: sqlite3.Connection, ref: str, meta: dict | None = None) -> bool:
    """A post with durable package evidence (package_evidence()) that live_route() doesn't route as a package now: the
    review was switched off or removed for the profile, the plan is no longer a live highlight's, the route can't be
    told, or the record can't be read. The one check every older step makes first: such a post is never shared, sent
    to Metricool, revised, swapped, released, scheduled, unscheduled, moved or cleaned up on those steps, and its
    record, assets, previews, approvals and planner IDs are left exactly as they are. A package that is routed as one
    (the review on, its plan a live highlight's) is never held. Posts without package evidence (every other profile's)
    are not affected."""
    try:
        if not package_evidence(con, ref, meta):
            return False
    except Exception:  # noqa: BLE001  (evidence that can't be read is held, never ordinary)
        return True
    try:
        return live_route(cfg, con, ref) != "package"
    except Exception:  # noqa: BLE001  (a route that can't be told is held, never ordinary)
        return True


def hold_package(cfg: dict, con: sqlite3.Connection, ref: str, what: str) -> None:
    """One reconciliation blocker for a post held by package_held(), whichever step met it first (the same one is
    never posted twice). It changes nothing else: no record, file, card section or planner entry."""
    import common
    try:
        card = card_for(con, ref)
    except Exception:  # noqa: BLE001  (a record that can't be read: the blocker goes in the log without the card)
        card = None
    if blocked(cfg, ref, "Release package held: production no longer handles it as a package",
               "This post has a release package from the production review, but production doesn't handle it as one now "
               "(the review is off for this profile, or the post is no longer a live highlight's). Production doesn't "
               "share, send, revise, swap copy or video into, release, schedule, unschedule, move or clean up it on the "
               "ordinary steps. Nothing was changed.", card=card, for_="reviewer", key="package-held",
               unblock=f"turn the production review back on for it, or {common.reviewer(cfg)} and {common.creator(cfg)} "
                       "finish or remove it in Metricool by hand; production leaves it exactly as it is."):
        print(f"{ref}: release package held (production no longer handles it as a package); not {what}")


def held_packages(cfg: dict, con: sqlite3.Connection) -> int:
    """How many publish records package_held() holds now (a count only, for reports: never which ones). No publish
    table: none. A database that can't be read raises: the caller says it couldn't be counted, never 0."""
    try:
        refs = [r for (r,) in con.execute("select source_id from publish")]
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e):
            raise
        return 0
    return sum(1 for r in refs if package_held(cfg, con, r))


def hold_legacy(cfg: dict, con: sqlite3.Connection, ref: str, what: str) -> None:
    """One reconciliation blocker for a held legacy live highlight (the same one is never posted twice)."""
    import common
    st = con.execute("select status from publish where source_id = ?", (ref,)).fetchone()
    if blocked(cfg, ref, "Live highlight held: it was in Metricool before the one-pass review",
            f"This live highlight already has Metricool drafts or a Metricool state from the old steps (publish state "
            f"{(st or ['none'])[0]}) and no release package. Production doesn't share, swap, clean up, move, schedule or "
            f"release it on the old steps, and doesn't make a package over it by itself. Nothing was changed.",
            card=card_for(con, ref), for_="reviewer", key="legacy-reconcile",
            unblock=f"{common.reviewer(cfg)} and {common.creator(cfg)} finish or remove it in Metricool by hand; "
                    "production leaves it exactly as it is."):
        print(f"{ref}: held for reconciliation (it was in Metricool before the production review); not {what}")


def beat(cfg: dict, name: str) -> None:
    """Note that something worked just now (the inbox was read, a reply was written, the watcher is alive). Each has
    its own stamp so the status page can say which one is old."""
    try:
        (cfg["data"] / f".beat-{name}").touch()
    except OSError:
        pass


def beat_at(cfg: dict, name: str) -> float | None:
    try:
        return (cfg["data"] / f".beat-{name}").stat().st_mtime
    except OSError:
        return None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _state(cfg: dict, name: str) -> dict:
    try:
        return json.loads((cfg["data"] / name).read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save(cfg: dict, name: str, st: dict) -> None:
    (cfg["data"] / name).write_text(json.dumps(st, indent=1, ensure_ascii=False))


def blocking(cfg: dict) -> dict:
    """pipeline.json notion.blocked: the card's Production status for "production can't do this" (default Blocked)
    and the card property its reason goes in (none by default: then the reason is only in the log row)."""
    b = (cfg.get("notion") or {}).get("blocked") or {}
    return {"status": b.get("status") or "Blocked", "reason_property": b.get("reason_property")}


def status_props(cfg: dict, row: dict) -> dict:
    """The card properties a log row sets: its Production status, and the blocked reason (empty unless blocked)."""
    props = {"Production status": row["prod_status"]}
    rp = blocking(cfg)["reason_property"]
    if rp and "blocked_reason" in row:
        props[rp] = row["blocked_reason"]
    return props


def blocked(cfg: dict, ref: str, entry: str, reason: str, *, card: str | None = None, for_: str = "reviewer",
            unblock: str = "", key: str | None = None, contact_class: str | None = None) -> bool:
    """Production can't do something. One Blocked log row (Open) and, on the card, Production status Blocked with the
    reason, so nobody has to dig for it. The same block is reported once; a different reason reports again.
    entry: what production couldn't do. reason: why. unblock: what would let it go on. Returns whether it reported."""
    k = hashlib.sha1(f"{ref}\n{key or entry + chr(10) + reason}".encode()).hexdigest()[:10]
    st = _state(cfg, "blocked.json")
    if (st.get(ref) or {}).get("key") == k:
        return False
    prev = None
    if card:  # the status before the block, so a cleared problem can put it back
        try:
            import notion_api
            prev = notion_api.prop(notion_api.get(cfg, f"pages/{notion_api.page_id(card)}"), "Production status")
        except Exception:  # noqa: BLE001
            prev = None
    details = reason.strip() + (f"\nTo unblock: {unblock.strip()}" if unblock else "")
    short = f"{entry.rstrip('.')}. {reason.strip()}"[:1400] + (f" To unblock: {unblock.strip()}" if unblock else "")
    emit(cfg, ref, "Blocked", entry, details, card=card, status="Open", for_=for_,
         prod_status=blocking(cfg)["status"] if card else None, blocked_reason=short, contact_class=contact_class)
    old = st.get(ref) or {}
    st[ref] = {"key": k, "at": now_iso(), "entry": entry[:180], "card": card,
               "prev": old.get("prev") if old.get("prev") else (prev if prev != blocking(cfg)["status"] else None)}
    _save(cfg, "blocked.json", st)
    return True


def unblocked(cfg: dict, ref: str) -> None:
    """What was in the way is settled: the same problem later is a new report."""
    st = _state(cfg, "blocked.json")
    if st.pop(ref, None) is not None:
        _save(cfg, "blocked.json", st)


def is_blocked(cfg: dict, ref: str) -> bool:
    return ref in _state(cfg, "blocked.json")


def trouble(cfg: dict, ref: str, what: str, error: str, *, card: str | None = None, for_: str = "creator",
            unblock: str = "", after_min: float = 30, after_tries: int = 3, contact_class: str | None = None) -> bool:
    """A step that failed for what may be a passing reason (Notion or Drive not ready, a time-out): kept quiet while
    it retries, then reported as blocked once it has failed after_tries times over at least after_min minutes.
    trouble_cleared() when the step works again. Returns whether it reported."""
    st = _state(cfg, "trouble.json")
    k = f"{ref}|{what}"
    if PROTECTED.search(str(error)):
        contact_class = "protected"
    rec = st.get(k) or {"first": now_iso(), "tries": 0}
    rec["tries"] += 1
    rec["last_error"] = str(error)[-500:]
    st[k] = rec
    since = (datetime.now(timezone.utc) - datetime.fromisoformat(rec["first"])).total_seconds() / 60
    report = not rec.get("reported") and rec["tries"] >= after_tries and since >= after_min
    if report:
        rec["reported"] = now_iso()
    _save(cfg, "trouble.json", st)
    if report:
        blocked(cfg, ref, f"Stuck: {what}", f"It has failed {rec['tries']} times since {rec['first'][:16].replace('T', ' ')} "
                f"UTC. Last error: {rec['last_error']}", card=card, for_=for_, key=what, contact_class=contact_class,
                unblock=unblock or "fix the cause. Production keeps retrying by itself and clears this once it works.")
    return report


def trouble_cleared(cfg: dict, ref: str, what: str) -> None:
    """The step works again: forget its failures, and if it had been reported, say so and put the card back."""
    st = _state(cfg, "trouble.json")
    rec = st.pop(f"{ref}|{what}", None)
    if rec is None:
        return
    _save(cfg, "trouble.json", st)
    if rec.get("reported"):
        b = _state(cfg, "blocked.json").get(ref) or {}
        card = b.get("card")
        emit(cfg, ref, "Note", f"Unblocked: {what}", "It works again; nothing else changed.", card=card,
             prod_status=b.get("prev") if card and b.get("prev") else None)
        if card and not b.get("prev"):  # no earlier status known: at least clear the reason
            rp = blocking(cfg)["reason_property"]
            if rp:
                queue_update(cfg, card, {rp: ""})
        st2 = _state(cfg, "blocked.json")
        if st2.pop(ref, None) is not None:
            _save(cfg, "blocked.json", st2)


def queue_update(cfg: dict, page: str, props: dict) -> None:
    """Queue property changes for a Notion page (a card or a log row); sync.py sends them with the log rows."""
    with open(cfg["data"] / "outbox.jsonl", "a") as f:
        f.write(json.dumps({"update": page, "props": props}, ensure_ascii=False) + "\n")


def render_of(con: sqlite3.Connection, ref: str) -> dict:
    """The current render of a post: its script version and file name (what the creator signs off on)."""
    v = con.execute("select version from scripts where source_id = ?", (ref,)).fetchone()
    o = con.execute("select output, meta from drafts where source_id = ?", (ref,)).fetchone()
    if not v and o:  # a voiceover render: its version is in the draft's meta
        v = [(json.loads(o[1] or "{}") or {}).get("version")]
    return {"version": v[0] if v else None, "file": (o[0] or "").rsplit("/", 1)[-1] if o else None}


def drive_id_of(link: str | None) -> str | None:
    m = re.search(r"/file/d/([A-Za-z0-9_-]{20,})", link or "")
    return m.group(1) if m else None


def fingerprint(path: Path) -> dict:
    """SHA-256 (compared with Metricool's copy) and MD5 (what Google Drive reports) of a file."""
    sha, md5 = hashlib.sha256(), hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
            md5.update(chunk)
    return {"sha256": sha.hexdigest(), "md5": md5.hexdigest(), "bytes": path.stat().st_size}


def _stamp(path: Path) -> tuple:
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def same_file_bytes(*paths: Path) -> dict | None:
    """fingerprint() of the bytes all these files hold, or None when they differ. OSError when one can't be read, or
    any of them changed while they were being read."""
    before = [_stamp(p) for p in paths]
    got = [fingerprint(p) for p in paths]
    if [_stamp(p) for p in paths] != before:
        raise OSError("a file changed while it was read")
    return got[0] if all(g["sha256"] == got[0]["sha256"] for g in got) else None


def render_record(cfg: dict, con: sqlite3.Connection, ref: str, link: str | None) -> dict:
    """The exact render the creator is shown: version, file, Drive file ID and fingerprints of the Drive copy."""
    from common import ready_dir
    r = render_of(con, ref)
    r["drive_id"], r["link"] = drive_id_of(link), link
    o = con.execute("select output from drafts where source_id = ?", (ref,)).fetchone()
    rdir = ready_dir(cfg)
    for f in ([rdir / r["file"]] if rdir and r.get("file") else []) + ([Path(o[0])] if o and o[0] else []):
        if f.is_file():
            r.update(fingerprint(f))
            break
    return r


def playback(check: dict | None, cfg: dict | None = None) -> str:
    """The playback check's result in one phrase, from the saved export check (autoedit.verify_export). With the
    profile (cfg), it also says when privacy is the creator's own check (common.manual_privacy)."""
    import common
    if note := common.privacy_note(cfg):
        return f"{playback(check)} · {note}"
    if not check:
        return "playback check: no record"
    if check.get("problems"):
        return "playback check at 1×: FAILED (" + "; ".join(check["problems"])[:160] + ")"
    bits = [f"captions {check['captions_match']:.0%} match the audio" if "captions_match" in check else None,
            "ending heard in full" if check.get("ending_match") is not None else None,
            "audio identical to the source" if "audio_match" in check else None]
    return "playback check at 1×: passed (" + ", ".join(b for b in bits if b) + ")"


def check_name(cfg: dict, tag: str, version) -> str:
    """A saved export check's file name. With the locker-room rule on it names the sampler, so code from before or
    after a sampler change never reads the other's evidence."""
    return f"export-check{tag}-v{version}{('.' + locker_room.SAMPLER) if locker_room.enabled(cfg) else ''}.json"


def save_export_check(cfg: dict, path: Path, check: dict, out: Path, expected_s=None) -> None:
    """Save one export check whole or not at all: written beside `path`, read back, checked, then moved into place. A
    failed check is saved as it is. A pass must name the bytes `out` has now (when it names any; under
    common.exact_export it must) and, with the locker-room rule on, be bound to them and to the approved length. Any
    failure raises and leaves what was there."""
    import common
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as f:
            f.write(json.dumps(check, indent=1))
            f.flush()
            os.fsync(f.fileno())
        got = json.loads(tmp.read_text())
        problems = got.get("problems")
        ok = isinstance(problems, list)
        if ok and not problems:
            strict = common.exact_export(cfg)
            sha = fingerprint(out)["sha256"] if "sha256" in got or strict else None
            ok = got.get("sha256") == sha if strict else got.get("sha256") in (None, sha)
            if locker_room.enabled(cfg):
                ok = ok and locker_room._length(expected_s) and locker_room.bound(got, float(expected_s))
        if not ok:
            raise QAError("QA failed: the export check doesn't match this file and its approved length, so it wasn't "
                          "saved", "unknown")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def evidence_detail(cfg: dict, ref: str, version, path: Path) -> str:
    """What to add to "no passed playback check" for a script render, when the saved records say more: the bytes changed
    since they were checked, or (locker-room rule on) the only pass is from before the current sampler. "" otherwise.
    Informational only: it never makes anything pass."""
    import common
    if not common.exact_export(cfg):
        return ""
    sid, _, cut = ref.partition("#")
    folder, tag = cfg["data"] / "drafts" / sid, f"-{cut}" if cut else ""
    now_, old = folder / check_name(cfg, tag, version), folder / f"export-check{tag}-v{version}.json"
    try:
        saved = now_ if now_.exists() else old
        if not saved.exists() and common.manual_privacy(cfg):
            saved = _sampled(old)
        check = json.loads(saved.read_text())
        sha = fingerprint(path)["sha256"]
        if check.get("sha256") and check["sha256"] != sha:
            return ": the file has changed since it was checked"
        if locker_room.enabled(cfg) and saved == old and check.get("problems") == [] and check.get("sha256") == sha:
            return (f": the file matches an earlier pass ({old.name}), but that pass is from before the current sampler "
                    "and is never accepted; this export needs a current check (docs/playback-coverage.md)")
    except (OSError, ValueError, AttributeError):
        pass
    return ""


def _sampled(path: Path) -> Path:
    """The name the same check has when saved with the locker-room rule on."""
    return path.with_name(f"{path.stem}.{locker_room.SAMPLER}.json")


def export_check(cfg: dict, ref: str, version) -> dict | None:
    sid, _, cut = ref.partition("#")
    f = cfg["data"] / "drafts" / sid / check_name(cfg, ('-' + cut) if cut else '', version)
    if not f.exists():  # a voiceover take keeps its export check with the take
        f = cfg["data"].parent / "voiceover" / sid / check_name(cfg, "", version)
    import common
    if common.manual_privacy(cfg):  # a render checked while the rule was on keeps its evidence under that name
        plain = [cfg["data"] / "drafts" / sid / check_name(cfg, ('-' + cut) if cut else '', version),
                 cfg["data"].parent / "voiceover" / sid / check_name(cfg, "", version)]
        f = next((p for p in plain + [_sampled(p) for p in plain] if p.exists()), f)
    try:
        check = json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(check, dict):
        return None
    # a failed check stays readable; a pass counts only for a whole export of the approved length, under this sampler
    if locker_room.enabled(cfg) and not check.get("problems"):
        approved = approved_length(cfg, ref, version)
        if approved is None or not locker_room.bound(check, approved):
            return None
    return check


def approved_length(cfg: dict, ref: str, version) -> float | None:
    """The approved cut length of this version of a post, from production's own records: the voiceover take's plan, or
    the script render's draft. None when neither says."""
    try:
        take = json.loads((cfg["data"] / "voiceover.json").read_text())["takes"].get(ref)
        if take and int(take["version"]) == int(version):
            return float(take["plan"]["voice"]["seconds"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:
        con = sqlite3.connect((cfg["data"] / "studio.db").resolve().as_uri() + "?mode=ro", uri=True)
        try:
            row = con.execute("select meta from drafts where source_id = ?", (ref,)).fetchone()
        finally:
            con.close()
        meta = json.loads(row[0] or "{}")
        made = meta.get("version") or (meta.get("meta") or {}).get("script_version")
        return float(meta["expected_s"]) if int(made) == int(version) else None
    except (sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        return None


def sha_problem(cfg: dict, ref: str, version, sha: str | None) -> str | None:
    """Asked at a release boundary, fresh each time: why the bytes with this SHA-256 may not go on. None when exact
    exports aren't required (common.exact_export) or a current pass names exactly them."""
    import common
    if not common.exact_export(cfg):
        return None
    try:
        check = export_check(cfg, ref, version)
        if sha and check and check.get("problems") == [] and check.get("sha256") == sha:
            return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    length = " and its approved length" if locker_room.enabled(cfg) else ""
    return f"there is no passed playback check for exactly this file{length} (render v{version})"


def evidence_problem(cfg: dict, ref: str, path: Path, version=None) -> str | None:
    """sha_problem() for a file on disk (version: by default the one production's records name)."""
    import common
    if not common.exact_export(cfg):
        return None
    try:
        sha = fingerprint(path)["sha256"]
    except OSError as e:
        return f"{path.name} couldn't be read, so it can't be matched to its playback check ({e.strerror or e})"
    try:
        if version is None:
            con = sqlite3.connect(cfg["data"] / "studio.db")
            try:
                version = render_of(con, ref)["version"]
            finally:
                con.close()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        version = None
    return sha_problem(cfg, ref, version, sha)


def file_problem(cfg: dict, path: Path) -> str | None:
    """evidence_problem() for a step that only has the Ready copy: it must hold the bytes of the one local render that
    goes by this name, and they must have a current pass."""
    import common
    if not common.exact_export(cfg):
        return None
    try:
        con = sqlite3.connect(cfg["data"] / "studio.db")
        try:
            rows = con.execute("select source_id, output from drafts").fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return "production's render records can't be read"
    found = [(r, Path(out)) for r, out in rows if out and Path(out).name == path.name]
    if len(found) != 1:
        return f"which render {path.name} is can't be told"
    ref, local = found[0]
    try:
        if not same_file_bytes(local, path):
            return f"the Ready copy of {path.name} doesn't have the local render's bytes"
    except OSError as e:
        return f"{path.name} and its local render couldn't both be read unchanged ({e.strerror or e})"
    return evidence_problem(cfg, ref, path)


def link_preview(cfg: dict, con: sqlite3.Connection, ref: str, link: str | None) -> dict:
    """Put the finished render's version, Drive file ID, preview link and playback-check result on the post's card,
    for the creator's sign-off."""
    r = render_record(cfg, con, ref, link)
    card = card_for(con, ref)
    import preview_delivery  # (it imports this module) when on, it alone writes the card's preview link
    if card and (cfg.get("notion") or {}).get("log") and not preview_delivery.active(cfg):
        queue_update(cfg, card, {"Footage or edit": f"Render v{r['version']} · {r['file']} · Drive file ID "
                                 f"{r.get('drive_id') or 'unknown'} · {link or 'Drive ready folder'} · "
                                 f"{playback(export_check(cfg, ref, r['version']), cfg)}"
                                 " · awaiting the creator's sign-off before any schedule"})
    return r


def card_for(con: sqlite3.Connection, ref: str) -> str | None:
    """The content-calendar card of a post (src_xxx#c1) or recording."""
    r = con.execute("select page_url from scripts where source_id = ? and page_url is not null", (ref,)).fetchone()
    if r:
        return r[0].split("?")[0]
    r = con.execute("select meta from publish where source_id = ?", (ref,)).fetchone()
    if r:
        b = (json.loads(r[0] or "{}") or {}).get("brief")
        if b:
            return b.split("?")[0]
    try:  # a voiceover render names its card in the draft's meta
        r = con.execute("select meta from drafts where source_id = ?", (ref,)).fetchone()
    except sqlite3.OperationalError:
        return None
    c = (json.loads((r or [None])[0] or "{}") or {}).get("card")
    return c.split("?")[0] if c else None


# ---------- resolved voiceover holds: eligibility only (off by default; nothing calls this and nothing is closed) ----------

HOLD_TYPES = {"voiceover-plan": ("Held", "Blocked"), "voiceover-qa": ("Blocked",)}  # the log Types each is posted as
HOLD_PLATFORMS = ("tiktok", "youtube", "instagram")  # the ones production publishes to (publish.NET_LABEL)
HOLD_FRESH_S = 60  # the row must have been read this recently


def hold_digest(entry: str, details: str) -> str:
    return hashlib.sha256(json.dumps([entry, details], ensure_ascii=False).encode()).hexdigest()


def hold_issue(kind: str, source: str, version: int) -> str:
    """The one name of a hold's issue: what it is, on which recording, at which failed version."""
    return f"{kind}:{source}:v{version}"


def hold_ineligible(cfg: dict, hold: dict, publication: dict, row: dict, outbox: list | None, now: float) -> str | None:
    """Why a voiceover plan or QA hold's log row may not be closed, or None when every proof is there. hold: the record
    kept when the row was posted. row: that row as just read. Pure: it reads only its arguments and the profile, and
    writes nothing. Anything missing, malformed or unreadable is a reason. Notion has no conditional update, so a
    person's edit between a read and a write can't be excluded: an eligible answer is not permission to write
    (docs/production-contact.md)."""
    from common import notion_uuid, people
    from dot_requests import page_id, seconds
    sec = cfg.get("production_contact")
    if not (isinstance(sec, dict) and sec.get("resolve_holds") is True):
        return "closing resolved holds is off"
    try:
        def version(v) -> bool:
            return type(v) is int and v > 0

        def ident(v) -> str:
            got = notion_uuid(v)
            if not got:
                raise ValueError("not a Notion ID")
            return got

        def at(v) -> float:
            got = seconds(v) if isinstance(v, str) else None
            if got is None:
                raise ValueError("not a dated time with a zone")
            return got

        kind, source, op = hold["kind"], hold["source"], hold["op"]
        ids = {k: ident(hold[k]) for k in ("row", "database", "card", "author")}
        if kind not in HOLD_TYPES or not re.fullmatch(r"[0-9a-f]{12}", op) \
                or not re.fullmatch(r"vo_[0-9a-f]+", source) or not version(hold["version"]) \
                or hold["issue"] != hold_issue(kind, source, hold["version"]) \
                or hold["type"] not in HOLD_TYPES[kind] or hold["for"] not in (people(cfg)["creator"],
                                                                              people(cfg)["reviewer"]) \
                or not re.fullmatch(r"[0-9a-f]{64}", hold["content_sha256"]):
            return "the hold has no exact identity"
        if publication["source"] != source or ident(publication["card"]) != ids["card"]:
            return "the publication is another source or card"
        if publication["resolves"] != hold["issue"]:
            return "nothing links the publication to this issue"
        if not version(publication["version"]) or publication["version"] <= hold["version"] \
                or not version(publication["render_version"]) or publication["render_version"] != publication["version"]:
            return "not an exact later version"
        if not at(hold["at"]) < at(publication["verified_at"]) <= now:
            return "the publication wasn't verified after the hold"
        intended, got = publication["intended"], publication["platform_ids"]
        if not isinstance(intended, list) or not intended or not isinstance(got, dict) \
                or any(n not in HOLD_PLATFORMS for n in intended) or len(set(intended)) != len(intended) \
                or set(got) != set(intended) \
                or not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_:.\-]{1,200}", v) for v in got.values()):
            return "not every intended platform is verified with an ID"
        log_db = ident(page_id((cfg.get("notion") or {}).get("log_open_view")))
        if not ids["database"] == ident(row["database"]) == log_db or ident(row["id"]) != ids["row"]:
            return "not the original row of the pinned log"
        if not 0 <= now - at(row["read_at"]) <= HOLD_FRESH_S:
            return "the row wasn't just read"
        if row["status"] != "Open" or row["who"] != "Production":
            return "the row isn't an open production row"
        if row["ref"] != source or row["type"] != hold["type"] or row["for"] != hold["for"] \
                or not isinstance(row["card"], list) or [ident(c) for c in row["card"]] != [ids["card"]]:
            return "the row's Ref, Type, For or Card changed"
        if row["details"].count(f"[log {op}]") != 1 \
                or hold_digest(row["entry"], row["details"]) != hold["content_sha256"]:
            return "the row's content changed"
        if row["reply"] != "" or row["comments"] != []:
            return "someone followed up on the row"
        if ident(row["created_by"]) != ids["author"] or ident(row["edited_by"]) != ids["author"] \
                or at(row["created_at"]) != at(hold["created_at"]) or at(row["edited_at"]) != at(hold["edited_at"]):
            return "the row was replaced or edited"
        if not isinstance(outbox, list):
            return "the outbox couldn't be read"
        marks = [ids["row"].replace("-", ""), ids["card"].replace("-", "")]
        for item in outbox:
            said = json.dumps(item).replace("-", "").lower()  # any field: a row, an update or a card relation
            if item.get("op") == op or item.get("ref") == source or any(m in said for m in marks):
                return "something for it is still unsent"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "evidence is missing or unreadable"
    return None
