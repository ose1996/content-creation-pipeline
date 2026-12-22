"""The periodic planner read of engine/sync.py, with two switches that are both off by default
(pipeline.json routine_planner, docs/task-model-choice.md):

  verified_read   read the planner over supervised.strict_call and take the server's own answer, checked here as a
                  whole, instead of a model's copy of it. A read that fails any check is unreadable (None): sync keeps
                  its snapshot, and no second read is made. It needs max_cost (the CLI's budget for the read, in whole
                  US cents) and max_quota 1 (one launch per due run), else no call is made
  model_choice    with verified_read, alternate two configured Claude models across the reads that were going to run
                  (engine/task_model_choice.py). Anything incomplete or not allowed: the ordinary default model

Only the periodic read comes through here: a release's reads, every write and every creative task are as before."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime

import common
import release
import supervised
import task_model_choice as choice
from publish import PLANNER_LOOKBACK_DAYS, planner_day

TASK = "planner-read"
CHECK = "planner-raw-v1"  # the objective check below; a changed check gets a new name
SKILL = "none"            # the strict command loads no skill
DAYS_AHEAD = 60
STORE = "model-choice.sqlite3"
MODEL_FAULTS = ("no_read", "wrong_scope", "unexpected_tool_use")  # the model didn't make the one call it was told to
HELD = object()
STATES = ("PENDING", "PUBLISHED", "AWAITING_CONFIRMATION")  # the provider statuses the engine and its fixtures know


def claude_model(v) -> bool:
    """Whether v is a full Claude model ID that names one fixed model: claude-<family>-<version> with its date, or,
    from version 4.6 on, without one. Aliases (sonnet, ...-4-5, ...-latest) and other vendors' models aren't."""
    if not isinstance(v, str):
        return False
    if re.fullmatch(r"claude-3(-[57])?-(opus|sonnet|haiku)-[0-9]{8}", v):
        return True
    m = re.fullmatch(r"claude-(?:fable|opus|sonnet|haiku)-([0-9])(?:-([0-9]{1,2}))?(-[0-9]{8})?", v)
    return bool(m) and (m[3] is not None or (int(m[1]), int(m[2] or 0)) >= (4, 6))


def read(cfg: dict, action: str | None, ordinary) -> dict | None:
    """The planner's entries by uuid, or None when unreadable. action: the stable opaque ID of this due run (None:
    there is none, so no model is chosen). ordinary(): the read as it has always been made."""
    section = cfg.get("routine_planner")
    on = section.get("verified_read", False) if isinstance(section, dict) else None
    if on is not True:
        if section is not None and on is not False:
            print("metricool: routine_planner.verified_read isn't true or false; reading the planner as usual")
        with common.attempt_context(task=TASK, job_id=action):
            return ordinary()
    common.tally("planner reads (model)")
    posts = _verified(cfg, section, action)
    if posts is None:
        common.tally("planner reads failed")
    return posts


def _limits(section: dict) -> str | None:
    """The CLI's --max-budget-usd for one read, or None unless max_cost is a whole number of cents above 0 and
    max_quota is exactly 1."""
    cents, quota = section.get("max_cost"), section.get("max_quota")
    if type(cents) is not int or cents <= 0 or type(quota) is not int or quota != 1:
        return None
    return f"{cents // 100}.{cents % 100:02d}"


def _verified(cfg: dict, section: dict, action: str | None) -> dict | None:
    budget = _limits(section)
    if not budget:
        print("metricool: routine_planner needs max_cost (whole US cents above 0) and max_quota 1 for a verified read; "
              "no call")
        return None
    why = supervised.server_problem(cfg)
    if why:
        print(f"metricool: {supervised.REASONS[why]}")
        return None
    assigned = _assign(cfg, section, action)
    if assigned is HELD:
        print("metricool: this run's planner read was already started, or whether it was can't be known; no call")
        return None
    selector, model, arm, version = assigned
    want = {"brandId": cfg["metricool"]["brand_id"], "timezone": common.tz_name(cfg),
            "fromDate": planner_day(-PLANNER_LOOKBACK_DAYS), "toDate": planner_day(DAYS_AHEAD)}
    t0 = time.monotonic()
    with common.attempt_context(task=TASK, job_id=action, assignment=arm, cohort=version):
        try:
            why, text, events = supervised.strict_call(want, model, budget)
        except Exception:  # noqa: BLE001
            why, text, events = "cli_failed", None, []
    if not why and not _whole(events):
        why = "unreadable_stream"
    posts = None if why else entries(text)
    if why or posts is None:
        print(f"metricool: the verified planner read failed ({why or 'the answer failed its check'})")
    if selector:
        _record(selector, action, why, posts, events, int((time.monotonic() - t0) * 1000))
    return posts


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


def _assign(cfg: dict, section: dict, action: str | None):
    """(the selector that holds this started action or None, the model to ask for or None for the ordinary one, the
    arm and policy version when this run is compared), or HELD when this action was already started."""
    none = (None, None, None, None)
    conf = section.get("model_choice")
    if not action or not isinstance(conf, dict) or conf.get("enabled") is not True:
        return none
    try:
        arms = [conf["default"], conf["alternate"]]
        if not all(claude_model(a["model"]) for a in arms):
            print("metricool: routine_planner.model_choice needs full Claude model IDs; reading with the ordinary model")
            return none
        policy = choice.Policy(TASK, conf["policy_version"], *[choice.Arm(a["model"], SKILL) for a in arms],
                               conf["check"])
        facts = choice.Facts(CHECK, section["max_cost"], section["max_quota"], *[
            choice.ArmFacts(a["model"], SKILL, a.get("entitled") is True, True, a.get("worst_cost"),
                            a.get("worst_quota")) for a in arms])
    except (KeyError, TypeError, AttributeError):
        print("metricool: routine_planner.model_choice is incomplete; reading with the ordinary model")
        return none
    selector = choice.Selector(cfg["data"].resolve() / STORE, enabled=True)
    decision = selector.decide(action, policy, facts)
    if decision.reason == "invalid_request":  # settings the store never takes: nothing was looked up or kept
        print("metricool: routine_planner.model_choice is incomplete; reading with the ordinary model")
        return none
    if decision.arm is None or decision.reason == "store_unavailable":  # whether it already ran can't be known
        return HELD
    start = selector.mark_started(action)  # on disk before the launch
    if not start.first:  # already started, or the start couldn't be stored: no launch either way
        return HELD
    if not start.compared:
        print(f"metricool: the models aren't compared ({start.reason}); reading with the ordinary model")
        return selector, None, None, None
    pinned = policy.alternate if start.arm == choice.ALTERNATE else policy.default
    return selector, pinned.model, start.arm, policy.version


def _record(selector, action: str, why: str | None, posts: dict | None, events: list, latency_ms: int) -> None:
    """What this read showed. Only the model not making its one call counts against it: a provider, sign-in, network,
    timeout or data problem leaves the verdict unknown. Cost isn't recorded here (the attempt log has the estimate)."""
    reply = _result(events) or {}
    used = common.clean_models(reply.get("modelUsage"))
    actual = next(iter(used)) if used and len(used) == 1 else None
    failed = why in MODEL_FAULTS and reply.get("is_error") is False
    verdict = choice.PASSED if posts is not None else choice.FAILED if failed else choice.UNKNOWN
    started = any(e.get("type") == "system" and e.get("subtype") == "init" for e in events)
    known = {"verified": verdict, "latency_ms": latency_ms, "actual_skill": SKILL if started else None,
             "actual_check": None if verdict == choice.UNKNOWN else CHECK}
    selector.record_outcome(action, **known)
    if actual:  # on its own: a model name the store can't keep never loses the rest
        selector.record_outcome(action, actual_model=actual)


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
