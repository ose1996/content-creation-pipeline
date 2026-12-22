#!/usr/bin/env python3
"""A report over local JSONL files named on the command line: model attempts, verified jobs, billing evidence and
intervention/triage events (row formats: docs/learning-metrics.md).

  python3 engine/learning_metrics.py FILE [FILE ...] [--job ID] [--task T] [--purpose P] [--cohort C] [--step S]
                                     [--pipeline N] [--model M] [--since YYYY-MM-DD] [--until YYYY-MM-DD]

It reads only those files and writes only to stdout: no default paths, no service or model calls, nothing on import.
An unknown is null, never 0. Problems are reported by file name and line number, never by content."""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path

from common import TOKEN_KEYS, amount, clean_models, ident, log_day, model_name

# What a trusted caller may offer as proof of a verified effect. A model's claim or an exit status is not proof.
RECEIPT_EVIDENCE = ("destination_readback", "operator_confirmation", "artifact_check")
BILLING_EVIDENCE = {"actual": ("invoice", "provider_console"), "subscription": ("subscription_record",)}
EVENT_KINDS, EVENT_SOURCES = ("intervention", "triage"), ("manual", "synthetic")
OUTCOMES = ("ok", "reported_error", "nonzero_exit", "invalid_reply", "timeout", "os_error", "exception", "interrupted")
FILTERS = ("job", "task", "purpose", "cohort", "step", "pipeline", "model", "since", "until")
_CATEGORY = r"[a-z0-9][a-z0-9_-]{0,39}"


def _attempt(r: dict, legacy: bool) -> dict:
    """An attempt row with only validated values; anything missing or malformed is None."""
    models = clean_models(r.get("models"))
    at = r.get("at")
    return {"at": at if isinstance(at, str) and re.match(r"\d{4}-\d{2}-\d{2}", at) else None,
            "step": ident(r.get("step")), "legacy": legacy,
            **{k: ident(r.get(k)) for k in ("purpose", "task", "job_id", "cohort", "assignment", "skill_version",
                                            "effort")},
            "cost": amount(r.get("cost_usd")), "seconds": amount(r.get("seconds")),
            **{k: amount(r.get(k), whole=True) for k in TOKEN_KEYS},
            "outcome": r.get("outcome") if r.get("outcome") in OUTCOMES else None,
            "error": r.get("error") if isinstance(r.get("error"), bool) else None,
            "billing": r.get("billing") if r.get("billing") in ("api", "subscription") else "unknown",
            "requested_model": model_name(r.get("requested_model")), "models": models,
            # only on rows of a launch with a model policy Pin (docs/model-controls.md)
            "pipeline": ident(r.get("pipeline")), "policy_task": ident(r.get("policy_task")),
            "selection_revision": amount(r.get("selection_revision"), whole=True),
            "main_model": model_name(r.get("main_model")), "policy_hold": ident(r.get("policy_hold"))}


def _paired(r: dict) -> bool:
    """Whether an attempt row's cost and basis agree: a number only as Claude Code's estimate, no number only as
    unknown. A charge or subscription use is a billing row, never an attempt's cost."""
    cost, basis = r.get("cost_usd"), r.get("cost_basis")
    if cost is None:
        return basis in (None, "unknown")
    return amount(cost) is not None and basis == "cli_estimate"


def _classify(r: dict) -> tuple[str, object, dict] | None:
    """(kind, identity, validated row), or None when the row isn't one of the supported formats."""
    if "row" not in r:  # the usage log from before attempts had ids: every line is its own attempt
        if "attempt_id" in r or "cost_basis" in r or not (isinstance(r.get("at"), str) and isinstance(r.get("step"), str)):
            return None
        return "legacy", None, _attempt(r, True)
    kind, schema = r.get("row"), r.get("schema")
    if type(schema) is not int or schema != (2 if kind == "attempt" else 1):
        return None
    if kind == "attempt":
        aid = ident(r.get("attempt_id"))
        return ("attempt", aid, _attempt(r, False)) if aid and _paired(r) else None
    if kind == "job_receipt":
        job, effect, rev = ident(r.get("job_id")), ident(r.get("effect_id")), r.get("revision")
        rev = rev if ident(rev) or amount(rev, whole=True) is not None else None
        if not (job and effect and rev is not None and r.get("evidence_type") in RECEIPT_EVIDENCE
                and ident(r.get("evidence_ref"))):
            return None
        return "receipt", (job, effect, str(rev)), {"job_id": job}
    if kind == "billing":
        aid, basis = ident(r.get("attempt_id")), r.get("basis")
        if not (aid and basis in ("actual", "subscription") and r.get("evidence") in BILLING_EVIDENCE[basis]):
            return None
        usd = amount(r.get("actual_usd"))
        if (usd is None) if basis == "actual" else (r.get("actual_usd") is not None):
            return None
        return "billing", aid, {"basis": basis, "usd": usd}
    if kind == "event":
        eid, event, cat = ident(r.get("event_id")), r.get("event"), r.get("category")
        if not (eid and event in EVENT_KINDS and r.get("source") in EVENT_SOURCES
                and isinstance(cat, str) and re.fullmatch(_CATEGORY, cat)
                and (r.get("job_id") is None or ident(r.get("job_id")))):
            return None
        return "event", eid, {"event": event, "category": cat, "source": r["source"], "job_id": r.get("job_id")}
    return None


def load(paths: list) -> dict:
    """Read the named files. An exact repeat of an id counts once; the same id with different content is a conflict and
    every copy is left out. Legacy rows are never merged by content. Raises ValueError for a repeated file."""
    resolved = [Path(p).resolve() for p in paths]
    if len(set(resolved)) != len(resolved):
        raise ValueError("the same file is named more than once")
    seen: dict = {}  # (kind, identity) -> (canonical row, validated row); None once in conflict
    out = {"legacy": [], "malformed": [], "torn_final_lines": [], "rejected": [], "conflicts": [], "duplicates": 0}
    for path in resolved:
        try:
            data = path.read_bytes()
        except OSError:
            raise ValueError(f"can't read {path.name}") from None
        lines = data.split(b"\n")
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            where = {"file": path.name, "line": n}
            try:
                r = json.loads(line.decode("utf-8"))
                if not isinstance(r, dict):
                    raise ValueError
                canonical = json.dumps(r, sort_keys=True)
            except (ValueError, RecursionError):
                out["torn_final_lines" if n == len(lines) else "malformed"].append(where)
                continue
            got = _classify(r)
            if got is None:
                out["rejected"].append(where)
                continue
            kind, key, row = got
            if kind == "legacy":
                out["legacy"].append(row)
            elif (kind, key) not in seen:
                seen[kind, key] = (canonical, row)
            elif seen[kind, key] is not None and seen[kind, key][0] == canonical:
                out["duplicates"] += 1
            else:
                seen[kind, key] = None
                out["conflicts"].append(where)
    for kind in ("attempt", "receipt", "billing", "event"):
        out[kind] = {key: v[1] for (k, key), v in seen.items() if k == kind and v is not None}
    return out


def _total(values: list, name: str = "total") -> dict:
    """A sum that is null unless every value is known."""
    known = [v for v in values if v is not None]
    add = math.fsum(known) if any(isinstance(v, float) for v in known) else sum(known)
    add = round(add, 6) if isinstance(add, float) else add
    return {name: add if values and len(known) == len(values) else None,
            f"known_{name}": add if known else None, "unknown": len(values) - len(known)}


def _spread(values: list) -> dict:
    """Median and 95th percentile by nearest rank (the value at position ceil(p * n) of the sorted list)."""
    v = sorted(values)
    at = lambda p: v[math.ceil(p * len(v) / 100) - 1] if v else None  # noqa: E731
    return {"n": len(v), "median": at(50), "p95": at(95)}


def _summary(rows: list) -> dict:
    timed_out = [a for a in rows if a["outcome"] == "timeout"]
    return {"attempts": len(rows),
            "failed": sum(1 for a in rows if a["error"] is True),
            "failure_unknown": sum(1 for a in rows if a["error"] is None),
            "tokens": {k: _total([a[k] for a in rows]) for k in TOKEN_KEYS},
            "cost_usd_estimate": _total([a["cost"] for a in rows]),
            "seconds": {"method": "nearest-rank",
                        **_spread([a["seconds"] for a in rows
                                   if a["outcome"] != "timeout" and a["seconds"] is not None]),
                        "unknown": sum(1 for a in rows if a["outcome"] != "timeout" and a["seconds"] is None),
                        "timeouts": {"attempts": len(timed_out), "lower_bound": True,
                                     **_spread([a["seconds"] for a in timed_out if a["seconds"] is not None])}}}


def _count(values) -> dict:
    out: dict = {}
    for v in values:
        out[v or "unknown"] = out.get(v or "unknown", 0) + 1
    return dict(sorted(out.items()))


def _grouped(rows: list) -> dict:
    """A group's summary, with attested billing kept apart from the estimate."""
    charges = [a["charge"] for a in rows]
    return {**_summary(rows),
            "billing": {"actual_usd": _total([c["usd"] if c and c["basis"] == "actual" else None for c in charges]),
                        "actual_attempts": sum(1 for c in charges if c and c["basis"] == "actual"),
                        "subscription_attempts": sum(1 for c in charges if c and c["basis"] == "subscription"),
                        "without_evidence_attempts": sum(1 for c in charges if not c)}}


def _group(rows: list, key) -> dict:
    groups: dict = {}
    for a in rows:
        groups.setdefault(key(a) or "unknown", []).append(a)
    return {k: _grouped(v) for k, v in sorted(groups.items())}


def _by_task_model_skill(rows: list) -> list:
    groups: dict = {}
    for a in rows:
        key = (a["task"] or "unknown", _actual_model(a) or "unknown", a["skill_version"] or "unknown")
        groups.setdefault(key, []).append(a)
    return [{"task": t, "model": m, "skill_version": s, **_grouped(v)} for (t, m, s), v in sorted(groups.items())]


def _actual_model(a: dict) -> str | None:
    """One group per attempt, so its count and time are never taken twice."""
    m = a["models"]
    return None if not m else next(iter(m)) if len(m) == 1 else "multiple"


def _per_model(rows: list) -> dict:
    """Each model's own share as Claude Code broke it down. Already inside the attempts' totals: never add the two."""
    used: dict = {}
    for a in rows:
        for name, u in (a["models"] or {}).items():
            used.setdefault(name, []).append(u)
    fields = {"input": "inputTokens", "cache_write": "cacheCreationInputTokens", "cache_read": "cacheReadInputTokens",
              "output": "outputTokens", "cost_usd_estimate": "costUSD"}
    return {name: {"attempts": len(v), **{k: _total([u.get(src) for u in v]) for k, src in fields.items()}}
            for name, v in sorted(used.items())}


def _matches(a: dict, f: dict) -> bool:
    day = (a["at"] or "")[:10]
    return (all(a[field] == f[name] for name, field in
                (("job", "job_id"), ("task", "task"), ("purpose", "purpose"), ("cohort", "cohort"), ("step", "step"),
                 ("pipeline", "pipeline"))
                if f.get(name))
            and (not f.get("model") or f["model"] in (a["models"] or {}))
            and (not f.get("since") or (day != "" and day >= f["since"]))
            and (not f.get("until") or (day != "" and day <= f["until"])))


def _per_job(attempts: list, verified: set, common_reasons: list, charges: list) -> dict:
    """Cost per verified job on each basis, or why it can't be given. Every attempt counts, the failed ones and those of
    jobs never verified included; the divisor is the distinct verified jobs."""
    reasons = list(common_reasons)
    if not verified:
        reasons.append("no_verified_jobs")
    if not attempts:
        reasons.append("no_attempts")
    if any(a["job_id"] is None for a in attempts):
        reasons.append("unlinked_attempts")
    if verified - {a["job_id"] for a in attempts}:
        reasons.append("verified_job_without_attempts")

    def per(values: list, extra: list) -> dict:
        why = reasons + extra
        return {"usd": None if why else round(math.fsum(values) / len(verified), 6), "unavailable": why}

    bases = {c["basis"] if c else "unknown" for c in charges}
    return {"estimate": per([a["cost"] for a in attempts if a["cost"] is not None],
                            ["unknown_estimate"] if any(a["cost"] is None for a in attempts) else []),
            "actual": per([c["usd"] for c in charges if c and c["basis"] == "actual"],
                          [] if bases <= {"actual"} else
                          ["mixed_basis" if len(bases) > 1 else f"{next(iter(bases))}_basis"])}


def report(paths: list, **filters) -> dict:
    unknown_filters = set(filters) - set(FILTERS)
    if unknown_filters:
        raise TypeError("unknown filter")
    f = {k: v for k, v in filters.items() if v}
    data = load(paths)
    everything = list(data["attempt"].items()) + [(None, a) for a in data["legacy"]]
    picked = [(i, a) for i, a in everything if _matches(a, f)]
    attempts = [a for _, a in picked]
    charges = [data["billing"].get(i) if i else None for i, _ in picked]
    orphans = sum(1 for i in data["billing"] if i not in data["attempt"])
    rows = [{**a, "charge": c} for a, c in zip(attempts, charges)]

    verified = {r["job_id"] for r in data["receipt"].values()}
    events = list(data["event"].values())
    if f:  # receipts and events carry no attempt fields: keep those of the jobs the filters kept
        jobs = {a["job_id"] for a in attempts if a["job_id"]}
        verified &= jobs
        events = [e for e in events if e["job_id"] in jobs]

    problems = {k: data[k] for k in ("malformed", "torn_final_lines", "rejected", "conflicts")}
    reasons = []
    if any(problems.values()) or orphans:
        reasons.append("incomplete_input")
    if f:
        reasons.append("filtered")

    by_basis = lambda basis: [c for c in charges if c and c["basis"] == basis]  # noqa: E731
    return {
        "report_schema": 1,
        "complete": not (any(problems.values()) or orphans),
        "filters": f,
        "input": {**problems, "duplicates_ignored": data["duplicates"], "billing_without_attempt": orphans},
        **_summary(attempts),
        "outcomes": _count(a["outcome"] for a in attempts),
        "billing": {
            "actual": {"attempts": len(by_basis("actual")),
                       "known_total_usd": round(math.fsum(c["usd"] for c in by_basis("actual")), 6)
                       if by_basis("actual") else None},
            "subscription": {"attempts": len(by_basis("subscription"))},
            "without_evidence": {"attempts": sum(1 for c in charges if not c),
                                 "inferred_unverified": _count(a["billing"] for a, c in zip(attempts, charges)
                                                               if not c)}},
        "jobs": {"verified": len(verified), "unlinked_attempts": sum(1 for a in attempts if not a["job_id"]),
                 "cost_per_verified_job": _per_job(attempts, verified, reasons, charges)},
        "events": {kind: {source: _count(e["category"] for e in events
                                         if e["event"] == kind and e["source"] == source) for source in EVENT_SOURCES}
                   for kind in EVENT_KINDS},
        **{f"by_{name}": _group(rows, lambda a, name=name: a[name])
           for name in ("step", "task", "purpose", "job_id", "skill_version", "cohort", "assignment",
                        "requested_model")},
        "by_actual_model": _group(rows, _actual_model),
        "by_task_model_skill": _by_task_model_skill(rows),
        "per_model_usage": _per_model(attempts),
    }


# The task codes the engine sets, as the status page names them; any other or none is shown as unclassified.
TASK_NAMES = {"planner-read": "Planner read (sync)", "notion-read-fallback": "Notion read fallback",
              "log-answer": "Production log reply", "log-write-fallback": "Log write fallback",
              "edit-direction": "Pending talking-head edit direction", "footage-look": "Footage look",
              "cut-plan": "Cut plan", "broll-tag-refine": "B-roll tag refinement",
              "live-scan": "Livestream scan", "live-sets": "Livestream sets", "live-find": "Livestream find"}


def usage_groups(path, today: str, since: str, pipeline: str | None = None) -> dict:
    """The status page's view of one usage log: attempts by task and actual model, for the day `today` and from the day
    `since` on. Holds no identifiers. An unknown is None, never 0. Raises ValueError when the file can't be read.
    pipeline: only the rows that name it; rows that name none are left out."""
    data = load([path])
    rows = [a for a in list(data["attempt"].values()) + data["legacy"]
            if pipeline is None or a["pipeline"] == pipeline]

    def groups(keep) -> list:
        by: dict = {}
        for a in rows:
            day = log_day(a["at"])
            if day and keep(day):
                key = (TASK_NAMES.get(a["task"], "Unclassified"), _actual_model(a) or "unknown")
                by.setdefault(key, []).append(a)
        out = []
        for (task, model), v in sorted(by.items()):
            s = _summary(v)
            tokens = [s["tokens"][k] for k in TOKEN_KEYS]
            known = [t["known_total"] for t in tokens if t["known_total"] is not None]
            out.append({"task": task, "model": model, "attempts": len(v),
                        "tokens": sum(known) if known else None, "tokens_incomplete": any(t["unknown"] for t in tokens),
                        "cost_usd": s["cost_usd_estimate"]["known_total"],
                        "cost_unknown": s["cost_usd_estimate"]["unknown"],
                        "seconds": s["seconds"]["median"], "seconds_n": s["seconds"]["n"],
                        "alternate": sum(1 for a in v if a["assignment"] == "alternate")})
        return out

    return {"today": groups(lambda day: day == today), "week": groups(lambda day: since <= day <= today),
            "skipped": sum(len(data[k]) for k in ("malformed", "torn_final_lines", "rejected", "conflicts"))}


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description="Report on explicit local metrics files (JSONL); prints JSON.")
    p.add_argument("files", nargs="+", metavar="FILE")
    for name in FILTERS:
        p.add_argument(f"--{name}")
    args = vars(p.parse_args(argv))
    files = args.pop("files")
    for name in ("since", "until"):
        if args[name] and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args[name]):
            p.error(f"--{name} must be YYYY-MM-DD")
    try:
        out = report(files, **args)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
