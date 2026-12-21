#!/usr/bin/env python3
"""Production log: every decision production makes is queued here and sent to the shared Notion "Production log"
(pipeline.json notion.log) by engine/sync.py, so the reviewer and the creator (pipeline.json "people") see what
happened and why.

emit() only appends to workspace/<name>/data/outbox.jsonl (cheap, no network); sync.py flushes it.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def emit(cfg: dict, ref: str, kind: str, entry: str, details: str = "", *, card: str | None = None,
         status: str = "Done", for_: str = "Everyone", prod_status: str | None = None,
         blocked_reason: str | None = None) -> None:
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
    if common.one_pass(cfg):  # the row's own id, written with it: an interrupted send is recognised, never repeated
        import uuid
        row["op"] = uuid.uuid4().hex[:12]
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
            unblock: str = "", key: str | None = None) -> bool:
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
         prod_status=blocking(cfg)["status"] if card else None, blocked_reason=short)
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
            unblock: str = "", after_min: float = 30, after_tries: int = 3) -> bool:
    """A step that failed for what may be a passing reason (Notion or Drive not ready, a time-out): kept quiet while
    it retries, then reported as blocked once it has failed after_tries times over at least after_min minutes.
    trouble_cleared() when the step works again. Returns whether it reported."""
    st = _state(cfg, "trouble.json")
    k = f"{ref}|{what}"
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
                f"UTC. Last error: {rec['last_error']}", card=card, for_=for_, key=what,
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


def playback(check: dict | None) -> str:
    """The playback check's result in one phrase, from the saved export check (autoedit.verify_export)."""
    if not check:
        return "playback check: no record"
    if check.get("problems"):
        return "playback check at 1×: FAILED (" + "; ".join(check["problems"])[:160] + ")"
    bits = [f"captions {check['captions_match']:.0%} match the audio" if "captions_match" in check else None,
            "ending heard in full" if check.get("ending_match") is not None else None,
            "audio identical to the source" if "audio_match" in check else None]
    return "playback check at 1×: passed (" + ", ".join(b for b in bits if b) + ")"


def export_check(cfg: dict, ref: str, version) -> dict | None:
    sid, _, cut = ref.partition("#")
    f = cfg["data"] / "drafts" / sid / f"export-check{('-' + cut) if cut else ''}-v{version}.json"
    if not f.exists():  # a voiceover take keeps its export check with the take
        f = cfg["data"].parent / "voiceover" / sid / f"export-check-v{version}.json"
    try:
        return json.loads(f.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def link_preview(cfg: dict, con: sqlite3.Connection, ref: str, link: str | None) -> dict:
    """Put the finished render's version, Drive file ID, preview link and playback-check result on the post's card,
    for the creator's sign-off."""
    r = render_record(cfg, con, ref, link)
    card = card_for(con, ref)
    if card and (cfg.get("notion") or {}).get("log"):
        queue_update(cfg, card, {"Footage or edit": f"Render v{r['version']} · {r['file']} · Drive file ID "
                                 f"{r.get('drive_id') or 'unknown'} · {link or 'Drive ready folder'} · "
                                 f"{playback(export_check(cfg, ref, r['version']))}"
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
