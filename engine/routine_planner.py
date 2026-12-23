"""The periodic planner read of engine/sync.py, with one switch that is off by default
(pipeline.json routine_planner, docs/task-model-choice.md):

  verified_read   read the planner over supervised.strict_call and take the server's own answer, checked here as a
                  whole, instead of a model's copy of it. It needs model (one of MODELS, set by hand: nothing chooses,
                  compares or alternates models), max_cost (the CLI's budget for the read, in whole US cents, 1 to
                  MAX_CENTS) and max_quota 1 (one launch per due run), else no call is made. A read that fails any
                  check is unreadable (None): sync keeps its snapshot, and no second or ordinary read is made. Each
                  launch has one receipt, written before it (RECEIPTS in the pipeline's data folder, no content)

With dashboard.model_settings_enabled true, the owner's saved choice for model_policy.PLANNER replaces model for the
next due run, a model that fails its check is held, and each launch is marked in flight from before it until its
outcome is known (docs/model-controls.md).

Only the periodic read comes through here: a release's reads, every write and every creative task are as before."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime

import common
import model_policy
import release
import supervised
from publish import PLANNER_LOOKBACK_DAYS, planner_day

TASK = "planner-read"
DAYS_AHEAD = 60
MODELS = model_policy.MODELS  # exact IDs only: no alias or variant
MAX_CENTS = 1000
RECEIPTS = "planner-read-receipts.sqlite3"
TABLE = """create table if not exists planner_read (
    action text primary key, requested_model text not null, actual_model text,
    status text not null check (status in ('started', 'verified', 'unknown')), reason text, latency_ms integer,
    estimated_cost_usd real, selection_revision integer)"""
STATES = ("PENDING", "PUBLISHED", "AWAITING_CONFIRMATION")  # the provider statuses the engine and its fixtures know


FAILURE_MESSAGES = {**supervised.REASONS, **model_policy.REASONS,
                    "not_scoped": "The planner session was outside its permitted read-only tool or permission scope",
                    "cli_unavailable": "Claude Code launch or communication failed; outcome unknown",
                    "ordinary_read_failed": "The ordinary planner read returned no answer",
                    "invalid_limits": "The verified planner read's limits are invalid",
                    "invalid_model": "The configured planner model is invalid",
                    "receipt_claim": "The planner read receipt could not be claimed",
                    "receipt_write": "The planner read receipt could not be saved",
                    "model_mismatch": "The actual model could not be verified",
                    "over_budget": "The planner read exceeded its configured budget",
                    "answer_check": "The planner answer failed verification"}


def read(cfg: dict, action: str | None, ordinary, failures: list[str] | None = None) -> dict | None:
    """The planner's entries by uuid, or None when unreadable. action: the stable opaque ID of this due run (None:
    there is none, so a verified read isn't launched). ordinary(): the read as it has always been made. failures:
    optional, receives the fixed reason code if no verified answer is available."""
    section = cfg.get("routine_planner")
    on = section.get("verified_read", False) if isinstance(section, dict) else None
    if on is not True:
        if section is not None and on is not False:
            print("metricool: routine_planner.verified_read isn't true or false; reading the planner as usual")
        with common.attempt_context(task=TASK, job_id=action):
            posts = ordinary()
        if posts is None and failures is not None:
            failures.append("ordinary_read_failed")
        return posts
    posts = _verified(cfg, section, action, failures)
    if posts is None:
        common.tally("planner reads failed")
    return posts


def _limits(section: dict) -> str | None:
    """The CLI's --max-budget-usd for one read, or None unless max_cost is a whole number of cents from 1 to MAX_CENTS
    and max_quota is exactly 1."""
    cents, quota = section.get("max_cost"), section.get("max_quota")
    if type(cents) is not int or not 0 < cents <= MAX_CENTS or type(quota) is not int or quota != 1:
        return None
    return f"{cents // 100}.{cents % 100:02d}"


def _verified(cfg: dict, section: dict, action: str | None, failures: list[str] | None = None) -> dict | None:
    def fail(reason: str):
        if failures is not None:
            failures.append(reason)
        return None

    budget = _limits(section)
    if not budget:
        print(f"metricool: routine_planner needs max_cost (whole US cents, 1 to {MAX_CENTS}) and max_quota 1 for a "
              "verified read; no call")
        return fail("invalid_limits")
    model = section.get("model")
    if not (isinstance(model, str) and model in MODELS):
        print(f"metricool: routine_planner.model must be one of {', '.join(MODELS)} for a verified read; no call")
        return fail("invalid_model")
    why = supervised.server_problem(cfg)
    if why:
        print(f"metricool: {supervised.REASONS[why]}")
        return fail(why)
    pin = None
    if model_policy.enabled(cfg) is not False:  # off: model stays the profile's, with no store or version check
        try:  # before the claim: a held choice uses up no receipt
            pin = model_policy.resolve(cfg, model_policy.PLANNER, supervised.common_claude(), baseline=model)
        except model_policy.ModelPolicyHold as e:
            print(f"metricool: {e}; no call")
            return fail(e.reason)
        model = pin.model  # fixed for this run, whatever is saved meanwhile
    receipts = cfg["data"].resolve() / RECEIPTS
    if not _claim(receipts, action, model, pin.selection_revision if pin else None):
        print("metricool: this run's planner read was already started, has no ID or its receipt can't be stored; "
              "no call")
        return fail("receipt_claim")
    want = {"brandId": cfg["metricool"]["brand_id"], "timezone": common.tz_name(cfg),
            "fromDate": planner_day(-PLANNER_LOOKBACK_DAYS), "toDate": planner_day(DAYS_AHEAD)}
    token = None
    if pin:  # after the receipt, so an action that can't launch touches no marker; committed before the launch
        try:
            token = model_policy.claim(pin, supervised.TIMEOUT_S)
        except model_policy.ModelPolicyHold as e:
            print(f"metricool: {e}; no call")
            _finish(receipts, action, e.reason, None, None, None)  # unsaved, it stays started: no call either way
            return fail(e.reason)
    t0 = time.monotonic()
    common.tally("planner reads (model)")  # an attempt, however it ends: not evidence that anything was spent
    with common.attempt_context(task=TASK, job_id=action):
        try:
            why, text, events = supervised.strict_call(want, model, budget)
        except Exception:  # noqa: BLE001
            why, text, events = "cli_failed", None, []
    ended = _ended(why, events)  # before the checks below replace why
    latency_ms = int((time.monotonic() - t0) * 1000)
    actual = _actual_model(events)
    cost = common.amount((_result(events) or {}).get("total_cost_usd"))  # Claude Code's estimate, not a charge
    if not why and not _whole(events):
        why = "unreadable_stream"
    if not why and not (actual == model and isinstance(_result(events)["modelUsage"][model], dict)):
        why = "model_mismatch"
    if not why and cost is not None and cost > section["max_cost"] / 100:
        why = "over_budget"
    posts = None if why else entries(text)
    if not why and posts is None:
        why = "answer_check"
    problem = _model_problem(model, why, events) if pin else None
    if problem:  # every problem comes with a why, so posts is None even when the hold can't be saved
        try:  # the hold and the marker's removal are one transaction, before the receipt
            held = model_policy.settle(pin, token, hold=problem)
        except model_policy.StoreError:
            held = False
        print(f"metricool: model held ({model_policy.REASONS[problem]})" if held else
              f"metricool: the model hold couldn't be saved ({model_policy.REASONS[problem]})")
    if not _finish(receipts, action, why, actual, latency_ms, cost):
        print("metricool: the planner read's receipt couldn't be saved, so the read isn't used")
        return fail("receipt_write")
    if pin and ended and not problem:  # only now that the receipt is saved; never in a finally
        _clear(pin, token)
    if why:
        print(f"metricool: the verified planner read failed ({why})")
        return fail(why)
    return posts


def _ended(why: str | None, events: list) -> bool:
    """Whether strict_call's launch is known to be over: the CLI exited with status 0, its stream is whole, and its one
    result, the last event, is a success or an error. why: strict_call's own reason. It keeps no exit status, so after
    a failed exit (perhaps a signal) nothing is known. Its cli_unavailable is any OSError of the launch, also one after
    the CLI started, so it doesn't show that nothing ran."""
    if why in ("cli_failed", "cli_unavailable", "timeout", "unreadable_stream"):
        return False
    end = _result(events)
    if not end:
        return False
    subtype, error = end.get("subtype"), end.get("is_error")
    return (subtype == "success" and error is False) or (error is True and str(subtype).startswith("error_"))


def _clear(pin: model_policy.Pin, token: str | None) -> None:
    """Remove this launch's own marker. When that can't be saved it stays, and the read's outcome stands."""
    try:
        model_policy.settle(pin, token)
    except model_policy.StoreError as e:
        print(f"metricool: the planner read's marker couldn't be removed ({model_policy.REASONS[e.reason]}), so it "
              "stays blocked until the owner retries")


def _actual_model(events: list) -> str | None:
    """The one model that every assistant message and the result's modelUsage name, else None (none, several, a
    message or usage that names none)."""
    said = [e["message"].get("model") if isinstance(e.get("message"), dict) else None
            for e in events if e.get("type") == "assistant"]
    used = (_result(events) or {}).get("modelUsage")
    if not said or not isinstance(used, dict) or not used:
        return None
    names = [*said, *used]
    return names[0] if all(common.model_name(n) and n == names[0] for n in names) else None


def _model_problem(model: str, why: str | None, events: list) -> str | None:
    """A model_policy.HOLDS reason when the run shows that the chosen model can't be used or wasn't verifiably the one
    that answered, else None: a timeout, API, network, shape or scope failure holds no model. Only the CLI's events are
    looked at (strict_call keeps no stderr)."""
    main = [e for e in events if e.get("type") == "assistant" and not e.get("parent_tool_use_id")]
    done = [e for e in events if e.get("type") == "result"]
    end = done[-1] if done else None
    if why == "cli_failed" or (end and (end.get("is_error") is True or str(end.get("subtype")).startswith("error"))):
        refused = model_policy._refused(main, end, None)
        if refused:
            return refused
    said = {e["message"].get("model") for e in main if isinstance(e.get("message"), dict)
            and common.model_name(e["message"].get("model"))}
    if said - {model}:
        return "receipt_mismatch"
    if why != "model_mismatch":
        return None
    used = end.get("modelUsage")
    return "receipt_mismatch" if isinstance(used, dict) and set(used) - {model} else "receipt_unverified"


def _claim(path, action: str | None, model: str, revision: int | None) -> bool:
    """True once per action: its receipt is on disk as started. False (no launch) for no ID, an action that already
    has one, or a store that can't be read or written."""
    if not common.ident(action):
        return False
    try:
        with closing(sqlite3.connect(path, timeout=0.5)) as con, con:
            con.execute("begin immediate")
            con.execute(TABLE)
            if "selection_revision" not in [c[1] for c in con.execute("pragma table_info(planner_read)")]:
                con.execute("alter table planner_read add column selection_revision integer")  # keeps every old row
            con.execute("insert into planner_read (action, requested_model, status, selection_revision) "
                        "values (?, ?, 'started', ?)", (action, model, revision))
    except (sqlite3.Error, OSError):
        return False
    return True


def _finish(path, action: str, why: str | None, actual: str | None, latency_ms: int | None,
            cost: float | None) -> bool:
    """Close the started receipt: verified, or unknown with why (one of this code's own reason names). False when it
    wasn't saved, so it stays started."""
    try:
        with closing(sqlite3.connect(path, timeout=0.5)) as con, con:
            done = con.execute(
                "update planner_read set status = ?, reason = ?, actual_model = ?, latency_ms = ?, "
                "estimated_cost_usd = ? where action = ? and status = 'started'",
                ("unknown" if why else "verified", why, actual, latency_ms, cost, action)).rowcount
    except (sqlite3.Error, OSError):
        return False
    return done == 1


def _result(events: list) -> dict | None:
    """The CLI's one result event when it is also the last one, else None."""
    done = [e for e in events if e.get("type") == "result"]
    return done[0] if len(done) == 1 and done[0] is events[-1] else None


def _whole(events: list) -> bool:
    """The stream ran to one successful end, and the one tool result in it is text from start to finish. Asked only of
    this periodic read: supervised.verified_result, which releases use, is unchanged."""
    end = _result(events)
    if not end or end.get("subtype") != "success" or end.get("is_error") is not False:
        return False
    got = [c for e in events if e.get("type") == "user" for c in supervised._content(e) if c.get("type") == "tool_result"]
    if len(got) != 1:
        return False
    c = got[0].get("content")
    return isinstance(c, str) or (isinstance(c, list) and bool(c) and all(
        isinstance(x, dict) and x.get("type") == "text" and isinstance(x.get("text"), str) for x in c))


def _unique(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a repeated key")
    return out


def _constant(name: str):
    raise ValueError("not a JSON number")


def _optional(d: dict, key: str, kind: type) -> bool:
    return d.get(key) is None or isinstance(d[key], kind)


def _entry(p) -> bool:
    """Every field sync reads from a planner entry is there and of its own kind. Other fields are ignored."""
    if not isinstance(p, dict) or not isinstance(p.get("uuid"), str) or not re.fullmatch(r"[0-9A-Za-z-]+", p["uuid"]):
        return False
    date = p.get("publicationDate")
    at = date.get("dateTime") if isinstance(date, dict) else None
    if not (isinstance(at, str) and "T" in at and _optional(date, "timezone", str)):
        return False
    try:
        if datetime.fromisoformat(at).tzinfo is not None:  # sync compares these with local times that have none
            return False
    except ValueError:
        return False
    if not (isinstance(p.get("draft"), bool) and isinstance(p.get("text"), str) and _optional(p, "autoPublish", bool)
            and _optional(p, "media", list) and all(isinstance(m, str) for m in p.get("media") or [])):
        return False
    if isinstance(p.get("id"), bool) or not (_optional(p, "id", int) or isinstance(p["id"], str)):
        return False
    providers = p.get("providers")
    if not isinstance(providers, list) or not providers:
        return False
    for x in providers:
        if not (isinstance(x, dict) and isinstance(x.get("network"), str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", x["network"]) and isinstance(x.get("status"), str)
                and x["status"] in STATES and _optional(x, "detailedStatus", str) and _optional(x, "publicUrl", str)):
            return False
    if len({x["network"] for x in providers}) != len(providers):
        return False
    for key in ("tiktokData", "youtubeData"):
        data = p.get(key)
        if data is not None and not (isinstance(data, dict) and _optional(data, "title", str)
                                     and _optional(data, "tags", list)):
            return False
    return True


def entries(text: str | None) -> dict | None:
    """The server's own answer → entries by uuid ({} for a complete, empty answer), or None unless the whole of it is
    one complete page of well-formed entries with no uuid or key twice."""
    try:
        got = json.loads(text, object_pairs_hook=_unique, parse_constant=_constant)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(got, dict) or not isinstance(got.get("data"), list) or not supervised.complete(got):
        return None
    if not all(_entry(p) for p in got["data"]) or len({p["uuid"] for p in got["data"]}) != len(got["data"]):
        return None
    return {p["uuid"]: p for p in release.condense(got["data"])}
