#!/usr/bin/env python3
"""Local health checks and macOS notifications. Off unless a profile sets "alerts": {"enabled": true}.

One notification per incident that only the creator can resolve; it rearms when the incident recovers or changes
materially. Everything else stays on the status page. No service calls and nothing is deleted or repaired.
watch.sh runs `check` every minute; engine/install-health.sh can install a second job that runs `check --monitor`,
which is what notices a watcher that has stopped.

Usage: python3 engine/watcher_health.py <pipeline> check [--monitor] | failure <message> | history | false-alert <id>
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common  # noqa: E402
import dot_requests  # noqa: E402
import logbook  # noqa: E402

DEFAULTS = {"min_free_gb": 2, "heartbeat_stale_min": 10, "grace_min": 10, "persist_min": 30}
MONITOR_EVERY_S = 300
FAILURE_FRESH_S = 3600  # a failure not seen for this long has stopped
# watch.sh's aggregate for scripts held at review, word for word: an editorial hold, not a fault or an owner's job
HELD_SUMMARY = ("{n} script(s) held: production couldn't make a version that does what {who} asked. The reasons are in "
                "the Production log.")


def rules(cfg: dict) -> dict:
    a = cfg.get("alerts")
    return {**DEFAULTS, **(a if isinstance(a, dict) else {})}


def enabled(cfg: dict) -> bool:
    return rules(cfg).get("enabled") is True


@contextlib.contextmanager
def state(cfg: dict):
    """data/health.json under its lock, saved owner-only when the block ends."""
    p = cfg["data"] / "health.json"
    with open(cfg["data"] / ".health.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        st = snapshot(cfg)
        yield st
        tmp = p.with_name(p.name + ".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump(st, out, ensure_ascii=False)
        os.replace(tmp, p)


def snapshot(cfg: dict) -> dict:
    try:
        v = json.loads((cfg["data"] / "health.json").read_text())
    except (OSError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def decisions(cfg: dict, open_rows: list[dict]) -> None:
    """The open log rows that are for the creator, as of the inbox read just made; with production_contact on, also
    the open rows its route records name (still assigned to the contact they were routed to)."""
    name, out, contacts = common.creator(cfg), {}, {}
    routed = logbook.routes(cfg) if logbook.contact(cfg)["on"] else {}
    requests = {r["row"] for r in dot_requests.records(cfg)}  # those have their own incident
    for r in open_rows:
        pid = dot_requests.page_id(r.get("url"))
        if pid and pid not in requests and r.get("For") == name and r.get("Status") in (None, "Open"):
            out[pid] = {"entry": str(r.get("Entry") or "")[:180]}
        rec = routed.get(pid)  # classified only while the row itself still shows it is that notice
        if rec and pid not in requests and r.get("Who") == "Production" and r.get("For") == rec["to"] \
                and r.get("Status") == "Open" and logbook.plain_notion(r.get("Ref")) == rec["ref"] \
                and f"[log {rec['op']}]" in logbook.plain_notion(r.get("Details")):
            contacts[pid] = {"entry": str(r.get("Entry") or "")[:180], "class": rec["class"], "to": rec["to"],
                             "since": dot_requests.seconds(rec.get("at"))}
    with state(cfg) as st:
        st.pop("contacts", None)
        if contacts:
            st["contacts"] = contacts
        old = st.get("decisions") or {}
        st["decisions"] = {k: dict(v, since=(old.get(k) or {}).get("since") or time.time()) for k, v in out.items()}


def note_failure(cfg: dict, message: str, now: float | None = None) -> None:
    """A failure the watcher reported. Alone it stays on the page; repeated over time it becomes an incident."""
    now = time.time() if now is None else now
    text = normalized(message)
    key = hashlib.sha256(text.encode()).hexdigest()[:10]
    with state(cfg) as st:
        fails = st.setdefault("failures", {})
        f = fails.get(key)
        if not f or now - f["last"] > FAILURE_FRESH_S:
            f = {"first": now, "count": 0, "text": text}
        f.update(last=now, count=f["count"] + 1)
        fails[key] = f


def resolution(cfg: dict, key: str) -> str:
    """How an alerted incident ended, from records only. "founder": a person closed its row or took it off the
    creator's queue. "recovered": it stopped; who or what fixed it isn't recorded."""
    if key.startswith("decision:"):
        return "founder"
    if key.startswith("request:") and any(r["id"] == key[8:] and r.get("closed_by_hand")
                                          for r in dot_requests.records(cfg)):
        return "founder"
    return "recovered"


def _close(st: dict, key: str, now: float, how: str) -> None:
    for h in st.get("history") or []:
        if h["key"] == key and "cleared_at" not in h:
            h.update(cleared_at=now, resolution=how)


def metrics(st: dict) -> dict:
    """alerts_sent; interventions: alerted incidents a person resolved; false_alerts: the ones marked false by hand
    (nothing infers that)."""
    history = st.get("history") or []
    return {"alerts_sent": st.get("sent", 0),
            "interventions": sum(h.get("resolution") == "founder" and not h.get("false") for h in history),
            "false_alerts": sum(bool(h.get("false")) for h in history)}


def mark_false(cfg: dict, alert_id: str) -> bool:
    """The creator says one sent alert was unnecessary."""
    with state(cfg) as st:
        found = [h for h in st.get("history") or [] if h["id"] == alert_id]
        for h in found:
            h["false"] = True
    return bool(found)


def normalized(message: str) -> str:
    return re.sub(r"\d+", "#", message)[:200]


def held_summary(cfg: dict, text: str) -> bool:
    """Whether a recorded failure is exactly the whole held-scripts aggregate. Anything added to it is a failure as
    before. A sentence too long to be recorded whole can't be told from one with more after it: an ordinary failure."""
    whole = re.sub(r"\d+", "#", HELD_SUMMARY.format(n=0, who=common.reviewer(cfg)))
    return len(whole) < 200 and text == whole


def holds(cfg: dict) -> list[dict] | None:
    """What production has recorded as blocked (data/blocked.json). Each has the log row of this very block (the same
    post, headline, card and a readable time, so an earlier block's row never counts): who it was addressed to and
    whether it went out ("sent", "queued", None: no record of it, or "unknown": the log records can't all be read, or
    they differ). None: the block record itself can't be read. The two records are stamped separately, so a block
    logged across a second boundary has no matching row."""
    try:
        st = json.loads((cfg["data"] / "blocked.json").read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict) or not all(isinstance(b, dict) and isinstance(b.get("entry"), str) for b in st.values()):
        return None
    def stamped(at) -> bool:
        try:  # some Pythons read %z as optional, so the offset is asked for by itself
            return datetime.strptime(at, "%Y-%m-%dT%H:%M:%S%z").tzinfo is not None
        except (TypeError, ValueError):
            return False
    rows, damaged = {}, set()
    for name, state_ in (("outbox-sent.jsonl", "sent"), ("outbox.jsonl", "queued")):  # still queued wins
        try:
            lines = (cfg["data"] / name).read_text().splitlines()
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            damaged.add(state_)
            continue
        for line in lines:
            try:
                r = json.loads(line)
                if r.get("type") == "Blocked" and stamped(r.get("at")):
                    # the row as logged; what sending adds to it doesn't make a different receipt
                    said = json.dumps([r.get(k) for k in ("status", "for", "details", "op")], sort_keys=True)
                    found = rows.setdefault(tuple(str(r.get(k)) for k in ("ref", "entry", "card", "at")), {})
                    found[said] = (r, state_)  # the outbox is read last: still queued wins
            except (ValueError, AttributeError):
                if line.strip():
                    damaged.add(state_)
    out = []
    for ref, b in st.items():
        key = (ref, b["entry"], str(b.get("card")), str(b.get("at")))
        found = rows.get(key, {}) if stamped(b.get("at")) else {}
        row, state_ = next(iter(found.values())) if len(found) == 1 else ({}, "unknown" if found else None)
        if "queued" in damaged or (state_ is None and damaged):
            state_ = "unknown"
        to = row.get("for")
        out.append({"ref": ref, "entry": b["entry"], "at": b.get("at"), "for": to if isinstance(to, str) else None,
                    "delivery": state_, "details": str(row.get("details") or "")})
    return out


def delivered_to(hold: dict) -> str | None:
    """Who is proven to have been sent this block, or None: then production still has to get it to them."""
    return hold["for"] if hold["delivery"] == "sent" and hold["for"] else None


def held_route(cfg: dict) -> tuple[str, str]:
    """(who acts next on the held scripts, one sentence saying so) from the recorded blocks and their log rows.
    Anything not proven sent is said first and stays with Production: nobody is assumed to be handling it."""
    recorded = holds(cfg)
    found = [h for h in recorded or [] if not h["entry"].startswith("Stuck:")]
    if not found:
        return "Production", ("NO ROUTE RECORDED: no hold reason or delivery can be read here, so nobody is confirmed "
                              "to be handling it. Next: Production checks the Production log.")
    sent = sorted({delivered_to(h) for h in found if delivered_to(h)})
    warn = []
    queued = [h for h in found if h["delivery"] == "queued"]
    if queued:
        to = " and ".join(sorted({h["for"] for h in queued if h["for"]})) or "an unrecorded addressee"
        warn.append(f"{len(queued)} hold(s) NOT SENT yet (queued for {to})")
    unknown = sum(not delivered_to(h) and h["delivery"] != "queued" for h in found)
    if unknown:
        warn.append(f"{unknown} hold(s) with NO DELIVERY RECORD that can be confirmed")
    who = "Production" if warn else " and ".join(sent)
    said = [*warn, *([f"Sent in the Production log to {' and '.join(sent)}"] if sent else []), f"Next: {who}"]
    return who, ". ".join(said) + "."


def trouble_items(cfg: dict) -> list[dict]:
    """Steps that keep failing (data/trouble.json), as a fixed category: the error text stays in the file."""
    try:
        t = json.loads((cfg["data"] / "trouble.json").read_text())
    except (OSError, ValueError):
        return []
    out = []
    for k, v in (t.items() if isinstance(t, dict) else []):
        if not isinstance(v, dict):
            continue
        error = str(v.get("last_error") or "")
        detail = ""
        if k == "metricool|reading the Metricool planner":
            from routine_planner import FAILURE_MESSAGES
            reason = error.removeprefix("planner verification: ")
            category = {"cli_unsupported": "planner-version", "not_scoped": "planner-scope",
                        "wrong_scope": "planner-scope", "unexpected_tool_use": "planner-scope"}.get(reason, "planner-read")
            detail = FAILURE_MESSAGES.get(reason, "")
        else:
            category = dot_requests.classify(RuntimeError(error))
        out.append({"key": k, "what": k.split("|", 1)[-1][:100], "category": category, "tries": v.get("tries"),
                    "since": dot_requests.seconds(v.get("first")), **({"detail": detail} if detail else {})})
    return out


def incidents(cfg: dict, st: dict, now: float, monitor: bool) -> list[dict]:
    """What is wrong now. needs: whether only the creator can resolve it. Messages are fixed words."""
    r, out = rules(cfg), []
    persist = r["persist_min"] * 60

    def add(key, message, digest="", needs=True, **more):
        out.append({"key": key, "message": message, "digest": digest or message, "needs": needs, **more})

    if shutil.disk_usage(cfg["data"]).free < r["min_free_gb"] * 1e9:
        add("disk", "The Mac is low on disk space. Free some space; details on the status page.", "low")
    beat = logbook.beat_at(cfg, "watch")
    silent = beat is None or now - beat > r["heartbeat_stale_min"] * 60
    if monitor and silent and now >= st.get("grace_until", 0):
        add("watcher", "The watcher has stopped. Check it in Terminal: engine/install-watcher.sh.", "silent")
    root = (cfg.get("env") or {}).get("DRIVE_ROOT")
    missing = st.get("drive_missing")
    if root and not os.path.isdir(root):
        missing = st["drive_missing"] = missing or now
        if now - missing >= persist:
            add("drive", "Google Drive isn't available on the Mac. Open Google Drive and sign in.", "missing")
    else:
        st.pop("drive_missing", None)
    for t in trouble_items(cfg):
        if t["since"] is None or now - t["since"] < persist:
            continue
        who, why, step = dot_requests.BLOCKERS[t["category"]]
        add("trouble:" + t["key"], f"{why}. Next step: {step}. See the status page.", t["category"], who == "ose")
    for k, f in (st.get("failures") or {}).items():
        if f["count"] >= 3 and now - f["first"] >= persist and now - f["last"] <= FAILURE_FRESH_S:
            if held_summary(cfg, str(f.get("text"))):
                who, said = held_route(cfg)
                add("failure:" + k, "Scripts held at review: production couldn't make the version asked. " + said, k,
                    False, owner=who, next="see the recorded reason; other work carries on", reclassified=True)
                continue
            add("failure:" + k, "A watcher step keeps failing. See Technical trouble on the status page.", k)
    for rec in dot_requests.records(cfg) if dot_requests.enabled(cfg) else []:
        if rec["state"] == "needs_ose":
            c = (rec.get("blocker") or {}).get("category") or "outside"
            add("request:" + rec["id"], f"Request {rec['id']} needs you: {dot_requests.BLOCKERS[c][2]}. "
                                        "Open the status page.", f"{rec['revision']}:{c}")
    for pid in st.get("decisions") or {}:
        add("decision:" + pid, "A decision is waiting for you in the Production log. Open the status page.", pid)
    return out


def notify_mac(title: str, message: str) -> bool:
    r = subprocess.run(["osascript", "-e", "on run argv", "-e",
                        "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
                        "--", title, message], capture_output=True, timeout=30)
    return r.returncode == 0


def test_alert(cfg: dict, send=None, now: float | None = None) -> bool:
    """One fixed notification to see that this Mac shows them. True: macOS accepted it, not that anyone saw it."""
    if not enabled(cfg):
        return False
    send = send or notify_mac
    try:
        ok = bool(send(str(cfg.get("display_name") or cfg.get("name")), "Test alert: private delivery check."))
    except Exception:  # noqa: BLE001
        ok = False
    with state(cfg) as st:
        st["test_alert"] = {"at": time.time() if now is None else now, "accepted": ok}
    return ok


def check(cfg: dict, monitor: bool = False, now: float | None = None, send=None) -> list[dict]:
    """Evaluate and alert. Returns the alerts sent by this call."""
    if not enabled(cfg):
        return []
    now = time.time() if now is None else now
    send = send or notify_mac
    r, sent = rules(cfg), []
    with state(cfg) as st:
        source = "monitor" if monitor else "watch"
        every = MONITOR_EVERY_S if monitor else 60
        seen = st.setdefault("checked", {})
        last = seen.get(source)
        # a first run, or a gap far longer than the interval (the Mac slept): silence proves nothing for a while.
        # The watcher's own long runs leave gaps too, so only the monitor's gap counts once it has started.
        if monitor and (last is None or now - last > max(3 * every, r["heartbeat_stale_min"] * 60)):
            st["grace_until"] = now + r["grace_min"] * 60
        seen[source] = now
        found = incidents(cfg, st, now, monitor)
        alerts = st.setdefault("alerts", {})
        live = {i["key"] for i in found}
        for i in found:  # an owner alert raised for what is now only a review hold ends here; the incident stays
            if i.get("reclassified") and i["key"] in alerts:
                _close(st, i["key"], now, "reclassified")
                del alerts[i["key"]]
        for key in list(alerts):
            # the watcher's own run proves it is back; the monitor concludes nothing during a grace period
            if key not in live and not (key == "watcher" and monitor and now < st.get("grace_until", 0)):
                _close(st, key, now, resolution(cfg, key))
                del alerts[key]
        for i in found:
            if not i["needs"]:
                continue
            a = alerts.get(i["key"])
            if a and a["digest"] == i["digest"] and (a["delivered"] or now - a["at"] < 900):
                continue
            try:
                ok = bool(send(str(cfg.get("display_name") or cfg.get("name")), i["message"]))
            except Exception:  # noqa: BLE001  (recorded below and tried again)
                ok = False
            alerts[i["key"]] = {"digest": i["digest"], "at": now, "delivered": ok, "message": i["message"]}
            if ok:
                _close(st, i["key"], now, "changed")
                st["history"] = [*(st.get("history") or []),
                                 {"id": f"{i['key']}@{int(now)}", "key": i["key"], "at": now}][-500:]
                st["sent"] = st.get("sent", 0) + 1
                sent.append(i)
        st["incidents"] = found
    return sent


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[2] not in ("check", "failure", "history", "false-alert"):
        sys.exit(__doc__)
    cfg = common.pipeline(sys.argv[1])
    if not enabled(cfg):
        return
    if sys.argv[2] == "history":
        for h in snapshot(cfg).get("history") or []:
            print(h["id"], h.get("resolution", "open"), "marked false" if h.get("false") else "")
    elif sys.argv[2] == "false-alert":
        if not mark_false(cfg, " ".join(sys.argv[3:])):
            sys.exit("no such alert; see `history`")
    elif sys.argv[2] == "failure":
        note_failure(cfg, " ".join(sys.argv[3:]))
    else:
        check(cfg, monitor="--monitor" in sys.argv[3:])


if __name__ == "__main__":
    main()
