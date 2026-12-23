#!/usr/bin/env python3
"""Shared config for every pipeline.

A pipeline is a folder pipelines/<name>/ holding:
  pipeline.json   who the creator is, sign-off, CTA rules, inbox/outbox folder names, and the look:
                  "preset": "tiktok-short-form" (presets/*.json) plus any "theme" overrides
  style-notes.md  plain-language editing rules the auto-editor follows (feedback gets appended here)
  local.env       this machine's settings for the pipeline (DRIVE_ROOT, NOTIFY_CMD…) — never committed
Machine-wide settings live in ./local.env (NODE_BIN, RENDER_BROWSER…) — never committed.
Working files (inbox, transcripts, database, drafts, renders) live in workspace/<name>/ — never committed.

CLI:  python3 engine/common.py shell <name>   → prints shell variables for the watcher
      python3 engine/common.py list           → pipeline names
      python3 -B engine/common.py readiness <name>
                                              → offline readiness of the production review's release packages: what
                                                is missing, by field name, never a value. Reads the profile and this
                                                machine only (no service call, nothing created or changed); exit 0
                                                only when ready
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import math
import os
import re
import shlex
import sys
import time
import uuid
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPELINES = ROOT / "pipelines"


def allow_cloud_downloads() -> bool:
    """Let this process (and what it starts) read "online-only" Google Drive / iCloud files. Background jobs
    (launchd) are refused by default: reads fail with EDEADLK ("Resource deadlock avoided") instead of downloading.
    Drive for desktop makes files in the ready folder online-only on its own, so every engine step turns this on."""
    if sys.platform != "darwin":
        return False
    try:
        import ctypes
        libc = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
        # IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, IOPOL_SCOPE_PROCESS, IOPOL_MATERIALIZE_DATALESS_FILES_ON
        return libc.setiopolicy_np(3, 0, 2) == 0
    except (OSError, AttributeError):
        return False


allow_cloud_downloads()

USAGE_LOG = ROOT / "workspace" / "claude-usage.jsonl"


def user_mcp_servers() -> dict:
    """MCP servers configured for this user in Claude Code (~/.claude.json), by name."""
    try:
        return json.loads((Path.home() / ".claude.json").read_text()).get("mcpServers") or {}
    except (OSError, ValueError):
        return {}


def trim_flags(cmd: list) -> list:
    """Flags that give a headless call only what its --allowedTools use. Measured Dec 11 2026: a call with no tools
    went from ~31k to ~4k tokens, a Metricool call from ~127k to ~21k, a Notion call from ~100k to ~44k.
      - built-in tools: only those allowed (none for a plain question). MCP calls keep ToolSearch, which loads MCP
        tools on demand (without it every server's tools are loaded up front and a server can be used before it
        has connected), and Read: Claude Code saves a large tool result (e.g. a long Notion page) to a file and
        reads it back with Read.
      - MCP servers: only locally configured ones the call names (e.g. metricool). claude.ai connectors (Notion,
        Drive...) can't be picked one by one, so a call that needs one keeps all of them (loaded on demand).
      - no skills or slash commands, no saved session.
    WATCH_CLAUDE_FULL=1 turns all of this off (every call as before)."""
    import os
    if os.environ.get("WATCH_CLAUDE_FULL") == "1":
        return []
    allowed = next((cmd[i + 1] for i, c in enumerate(cmd[:-1]) if c in ("--allowedTools", "--allowed-tools")), "")
    names = [t.strip() for t in allowed.split(",") if t.strip()]
    builtins = [t for t in names if not t.startswith("mcp__")]
    servers = {t.split("__")[1] for t in names if t.startswith("mcp__") and t.count("__") >= 2}
    flags = ["--disable-slash-commands", "--no-session-persistence",
             "--tools", ",".join(dict.fromkeys(builtins + (["ToolSearch", "Read"] if servers else [])))]
    local = user_mcp_servers()
    if not any(s.startswith("claude_ai_") for s in servers) and all(s in local for s in servers):
        flags += ["--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {s: local[s] for s in sorted(servers)}})]
    return flags


# ---------- attempt metadata: one bounded, content-free row per claude_cli launch (docs/learning-metrics.md) ----------

_ATTEMPT = contextvars.ContextVar("attempt_context", default={})
_IDENT = r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}"
_MODEL = r"[A-Za-z0-9][A-Za-z0-9._:@\[\]-]{0,99}"
MODEL_FIELDS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "costUSD")


def ident(v) -> str | None:
    """v if it is a short identifier (no spaces or slashes, so no prompt or path), else None."""
    return v if isinstance(v, str) and re.fullmatch(_IDENT, v) else None


def model_name(v) -> str | None:
    return v if isinstance(v, str) and re.fullmatch(_MODEL, v) else None


def amount(v, whole: bool = False):
    """A reported count or cost: a finite number from 0 to 1e15 (an integer when whole), never a bool; else None."""
    if isinstance(v, bool) or not isinstance(v, int if whole else (int, float)):
        return None
    return v if 0 <= v <= 1e15 else None  # NaN fails both comparisons


def clean_models(v) -> dict | None:
    """Claude Code's modelUsage cut down to model names and their valid numbers. An invalid number is left out; a name
    that can't be kept makes the whole breakdown unknown, so a cost is never worked out from part of it."""
    if not isinstance(v, dict) or not v or len(v) > 20:
        return None
    out = {}
    for name, u in v.items():
        if not model_name(name) or not isinstance(u, dict):
            return None
        out[name] = {k: u[k] for k in MODEL_FIELDS if amount(u.get(k), whole=k != "costUSD") is not None}
    return out


@contextlib.contextmanager
def attempt_context(job_id: str | None = None, task: str | None = None, skill_version: str | None = None,
                    effort: str | None = None, cohort: str | None = None, assignment: str | None = None):
    """What the caller explicitly knows about the model calls made inside; nothing is guessed or read from the
    environment. Values that aren't short identifiers are dropped. A nested context adds to the outer one."""
    given = {"job_id": job_id, "task": task, "skill_version": skill_version, "effort": effort, "cohort": cohort,
             "assignment": assignment}
    token = _ATTEMPT.set({**_ATTEMPT.get(), **{k: v for k, v in given.items() if ident(v)}})
    try:
        yield
    finally:
        _ATTEMPT.reset(token)


def _requested_model(cmd: list) -> str | None:
    """The model the command asks for (--model), if it names one."""
    found = None
    for i, c in enumerate(cmd):
        if c == "--model" and i + 1 < len(cmd):
            found = cmd[i + 1]
        elif isinstance(c, str) and c.startswith("--model="):
            found = c[len("--model="):]
    return model_name(found)


def _record_attempt(cmd: list, t0: float, outcome: str, reply: dict | None, error: bool,
                    extra: dict | None = None) -> dict:
    """Append one attempt to USAGE_LOG and return what count_model needs. Only numbers, fixed categories and short
    identifiers are kept. extra: a policy launch's own fields (model_policy.run), already validated. Never raises:
    metering must not block the work or replace its result or exception."""
    rec = {"error": error}
    try:
        d = reply or {}
        u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        tokens = {k: amount(u.get(src), whole=True) for k, src in zip(
            TOKEN_KEYS, ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"))}
        models = clean_models(d.get("modelUsage"))
        cost = amount(d.get("total_cost_usd"))  # Claude Code's estimate, not a charge
        rec.update(tokens, models=models)
        known = [v is not None for v in tokens.values()]
        context = _ATTEMPT.get()
        step = Path(sys.argv[0]).stem if sys.argv else ""
        row = {"row": "attempt", "schema": 2, "attempt_id": uuid.uuid4().hex,
               "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "step": step[:60] or "?", "purpose": ident(PURPOSE[-1]),
               **{k: context.get(k) for k in ("job_id", "task", "skill_version", "effort", "cohort", "assignment")},
               "cost_usd": cost, "cost_basis": "unknown" if cost is None else "cli_estimate", **tokens,
               "usage": "reported" if all(known) else "partial" if any(known) else "unavailable",
               "seconds": round(max(0.0, time.time() - t0), 1), "outcome": outcome, "error": error,
               "billing": billing(), "requested_model": _requested_model(cmd), "models": models,
               "actual_models": sorted(models) if models else None,
               "model_status": "unknown" if not models else "single" if len(models) == 1 else "multiple",
               **(extra or {})}
        line = json.dumps(row, allow_nan=False) + "\n"
        USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(USAGE_LOG, "a") as f:
            f.write(line)
    except Exception:  # noqa: BLE001
        pass
    return rec


def _raised(e: BaseException) -> str:
    """The outcome category of a launch that raised."""
    import subprocess
    return ("timeout" if isinstance(e, subprocess.TimeoutExpired) else "os_error" if isinstance(e, OSError) else
            "exception" if isinstance(e, Exception) else "interrupted")


def record_stream(cmd: list, t0: float, code: int | None = None, events: list | tuple = (), readable: bool = False,
                  exc: BaseException | None = None) -> None:
    """One attempt row for a `--output-format stream-json` launch. Only what the final result event reports is kept
    (message events are never added up); with no result event, usage and models are unknown. The ledger isn't counted
    here: the caller does that. Never raises and keeps nothing of the stream's content."""
    try:
        done = [e for e in events if e.get("type") == "result"]
        reply = done[-1] if done else None
        if exc is not None:
            outcome = _raised(exc)
        elif code:
            outcome = "nonzero_exit"
        elif not (readable and reply):
            outcome = "invalid_reply"
        else:
            failed = reply.get("is_error") or str(reply.get("subtype") or "").startswith("error")
            outcome = "reported_error" if failed else "ok"
        _record_attempt(cmd, t0, outcome, reply, outcome != "ok")
    except Exception:  # noqa: BLE001
        pass


def job_ref(*parts) -> str:
    """A stable opaque ID for one operation: a hash of what identifies it, holding none of it."""
    return "j-" + digest(list(parts), 24)


def claude_cli(cmd: list, prompt: str, timeout: int, pin=None):
    """Run headless Claude (`claude -p ...`) with only what the call uses (trim_flags) and record each attempt, failed
    ones included (tokens and Claude Code's estimated cost, null when not reported), in USAGE_LOG, for the status page
    and learning_metrics. Returns a CompletedProcess whose stdout is the reply text, as with --output-format text.
    pin: the model_policy.Pin of an eligible task (docs/model-controls.md), which may raise ModelPolicyHold."""
    if pin is not None:
        import model_policy
        return model_policy.run(cmd, prompt, timeout, pin)
    return run_json(cmd, prompt, timeout)


def run_json(cmd: list, prompt: str, timeout: int, extra: dict | None = None):
    """claude_cli's launch with the one-object JSON reply, the model left as the command has it."""
    import subprocess
    cmd = [("json" if i and cmd[i - 1] == "--output-format" else c) for i, c in enumerate(cmd)]
    if "--output-format" not in cmd:
        cmd[2:2] = ["--output-format", "json"]
    cmd += trim_flags(cmd)
    t0 = time.time()
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout)
    except BaseException as e:
        count_model(_record_attempt(cmd, t0, _raised(e), None, True, extra))  # it ran, and what it used isn't known
        raise
    text, reply = r.stdout, None
    try:
        d = json.loads(r.stdout)
        text = d.get("result") or ""
        reply = d
    except (ValueError, AttributeError, RecursionError):
        pass  # not a JSON object (an older CLI or a crash): the raw output is the reply
    error = bool(r.returncode or (reply or {}).get("is_error"))
    outcome = ("nonzero_exit" if r.returncode else "invalid_reply" if reply is None else
               "reported_error" if error else "ok")
    count_model(_record_attempt(cmd, t0, outcome, reply, error, extra))
    return subprocess.CompletedProcess(r.args, r.returncode, stdout=text, stderr=r.stderr)


def log_day(at) -> str | None:
    """The day a usage log row's time starts with, when it is a real YYYY-MM-DD date; else None."""
    if not isinstance(at, str) or not re.match(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:$|[T ])", at):
        return None
    try:
        date.fromisoformat(at[:10])
    except ValueError:
        return None
    return at[:10]


def usage_summary(now: float | None = None) -> dict:
    """Claude use recorded by the watcher: today (local), the last 7 days, and today's split by step. cost_usd and
    tokens add up only what calls reported; a call that reported no cost (or not every token count) is counted in
    cost_unknown (tokens_unknown) instead of being added as 0, and complete says whether the totals are whole."""
    import time
    from datetime import datetime, timedelta
    now_dt = datetime.fromtimestamp(now) if now else datetime.now()
    today, week = now_dt.strftime("%Y-%m-%d"), (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    blank = lambda: {"calls": 0, "cost_usd": 0.0, "tokens": 0, "cost_unknown": 0, "tokens_unknown": 0}  # noqa: E731
    out = {"today": blank(), "week": blank(), "steps": {}}

    def add(v: dict, r: dict) -> None:
        cost, toks = amount(r.get("cost_usd")), [amount(r.get(k), whole=True) for k in TOKEN_KEYS]
        v["calls"] += 1
        if cost is not None:
            v["cost_usd"] += cost
        else:
            v["cost_unknown"] += 1
        v["tokens"] += sum(x for x in toks if x is not None)
        v["tokens_unknown"] += any(x is None for x in toks)
    try:
        lines = USAGE_LOG.read_text(errors="replace").splitlines()
    except OSError:  # no log yet, or one that can't be read
        lines = []
    for ln in lines:
        try:
            r = json.loads(ln)
        except (ValueError, RecursionError):
            continue
        if not isinstance(r, dict):
            continue
        day = log_day(r.get("at"))
        if day is None:  # a row with no real date belongs to no period
            continue
        for key, ok in (("week", week <= day <= today), ("today", day == today)):
            if ok:
                add(out[key], r)
        if day == today:
            add(out["steps"].setdefault(ident(r.get("step")) or "?", blank()), r)
    for v in [out["today"], out["week"], *out["steps"].values()]:
        v["cost_usd"] = round(v["cost_usd"], 2)
        v["complete"] = not (v["cost_unknown"] or v["tokens_unknown"])
    return out


def load_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def names() -> list[str]:
    return sorted(p.name for p in PIPELINES.iterdir() if (p / "pipeline.json").exists() and p.name != "example")


def pipeline(name: str, create: bool = True) -> dict:
    """create=False: nothing is made on disk (the readiness check only looks)."""
    pdir = PIPELINES / name
    cfg_path = pdir / "pipeline.json"
    if not cfg_path.exists():
        sys.exit(f"no pipeline '{name}' (expected {cfg_path}); copy pipelines/example to start one")
    cfg = json.loads(cfg_path.read_text())
    if cfg.get("preset"):  # presets/<name>.json supplies defaults; the pipeline's own values win
        pre_path = ROOT / "presets" / f"{cfg['preset']}.json"
        if not pre_path.exists():
            sys.exit(f"pipeline '{name}' uses unknown preset '{cfg['preset']}' (expected {pre_path})")
        pre = json.loads(pre_path.read_text())
        pre.pop("description", None)
        theme = {**pre.get("theme", {}), **(cfg.get("theme") or {})}
        cfg = {**pre, **cfg, "theme": theme}
    cfg["name"] = name
    cfg["dir"] = pdir
    try:
        exact_export(cfg)
    except ValueError as e:
        sys.exit(f"pipeline '{name}': {e}")
    cfg["env"] = {**load_env(ROOT / "local.env"), **load_env(pdir / "local.env")}
    ws = ROOT / "workspace" / name
    cfg["inbox"], cfg["data"], cfg["out"] = ws / "inbox", ws / "data", ws / "out"
    cfg["lives"] = ws / "lives"  # livestreams (live.py): never the talking-head inbox; made when the first one arrives
    for p in (cfg["inbox"], cfg["data"], cfg["out"]) if create else ():
        p.mkdir(parents=True, exist_ok=True)
    return cfg


def ready_dir(cfg: dict) -> Path | None:
    """The pipeline's Drive ready folder on this Mac (DRIVE_ROOT/<drive.ready>), if it is there."""
    root, ready = cfg["env"].get("DRIVE_ROOT", ""), (cfg.get("drive") or {}).get("ready")
    d = Path(root) / ready if root and ready else None
    return d if d and d.is_dir() else None


RELEASE_DEFAULTS = {  # pipeline.json "release": how posts go out; neutral defaults, a profile sets its own
    "copy_heading": "Approved post copy",  # the card section the post copy is read from, one block per platform
    "spacing_hours": 0,       # hold a post this close to a related one on the same platform (0: no spacing check)
    "copy_recheck_min": 10,   # a post waiting for its copy: how often its card is read again
    "placeholder_days": 30,   # unpublished drafts carry a placeholder date this far ahead, at noon
    "min_lead_min": 10,       # never schedule closer to now than this
    "retry_tries": 3,         # a send that failed for a passing reason (Drive not ready) is tried this often
    "retry_gap_min": 30,      # minutes between those tries
}


def release_rules(cfg: dict | None) -> dict:
    return {**RELEASE_DEFAULTS, **((cfg or {}).get("release") or {})}


def tz_name(cfg: dict | None) -> str:
    """The profile's timezone (pipeline.json metricool.timezone): publish times on cards are read in it."""
    return ((cfg or {}).get("metricool") or {}).get("timezone") or "UTC"


SINGLE = "single_post_instruction"
ONE_INSTRUCTION = "one_instruction"  # a package's "post" when one instruction releases it (part of its digest)


def _single(cfg):
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    return pr.get(SINGLE) if isinstance(pr, dict) else None


def api_only(cfg) -> bool:
    """Publishing reads use the Notion API alone, completely or not at all: single_post_instruction is set to anything but
    false (a malformed value too, so it never loosens a read)."""
    v = _single(cfg)
    return v is not None and v is not False


def single_problems(cfg) -> list[str]:
    """Why production_review.single_post_instruction can't be used as set, by field name only; [] when off or valid."""
    v, f = _single(cfg), f"production_review.{SINGLE}"
    if v is None or v is False:
        return []
    if v is not True:
        return [f"{f} isn't true or false"]
    return [] if automatic_on(cfg) else [f"{f} needs production_review.{AUTO} on and set consistently"]


def post_mode(cfg) -> str | None:
    """How a new package is told to post: ONE_INSTRUCTION when the option is on and valid, else None (two lines)."""
    return ONE_INSTRUCTION if _single(cfg) is True and automatic_on(cfg) else None


# ---------- production review: one pass, opt-in (pipeline.json "production_review") ----------

REVIEW_DEFAULTS = {  # off unless a profile sets "enabled": true; it changes live highlights only
    "enabled": False,
    "cache_entries": 400,    # derived results kept (data/derived-cache.json); the least recently made are dropped first
    "max_clip_s": 180,       # a live clip longer than this is a blocker, not a plan
    "rates": {},             # API prices per million tokens: {"<model>": {"input", "output", "cache_read", "cache_write"}}
    "identities": {},        # Notion user ids: {"creator": "<id>", "reviewer": "<id>"}. A decision only that person
                             # makes (the creator's sign-off and release, the reviewer's bank, spacing and format calls)
                             # counts only when Notion says that user wrote it; without an id it is never assumed.
    "package_writes": False,  # a signed-off release package may reach the planner only when this is true AND the
                              # profile passes readiness() at that moment; off, nothing is read from or written to it
    "supervised_mcp": False,  # OF-004 rev 3: instead of package writes, a signed-off package gets one advisory read-only
                              # planner check (engine/supervised.py) and a handoff to a person, who schedules it in
                              # Metricool by hand. Never together with package_writes (both true: nothing goes anywhere)
    "delegated_final_signoff": False,  # OF-006 rev 2: the reviewer gives a fresh package's final sign-off and release
                              # from the one Notion account they share with the creator (identities.creator and .reviewer
                              # the same id). Only exactly true, with supervised_mcp true, package_writes false, enabled
                              # true and delegated_final_signoff_profile naming this very profile; otherwise it fails closed
    "delegated_final_signoff_profile": None,
    "automatic_release": False,  # OF-007 v1: a NEW package made with this on says so in its own text and digest, and once
                              # signed off and released production itself uploads a separate Drive copy and schedules it
                              # (engine/metricool_auto.py). Only exactly true, with supervised_mcp true, package_writes
                              # false, enabled true, automatic_release_profile naming this very profile and the delegated
                              # final sign-off on and valid (never a creator-only sign-off); else shut
    "automatic_release_profile": None,
    "single_post_instruction": False,  # a NEW automatic package made with this on needs one exact posting instruction on
                              # the shared account instead of the two sign-off lines (release.post_instruction). Only
                              # exactly true with automatic_release on and valid; anything but absent or false also makes
                              # the publishing reads strict: Notion API only, no model fallback
    "timezone": None,       # the timezone the review is run in; readiness() needs it to be READINESS_TIMEZONE, and
                              # the planner's (metricool.timezone) to be the same: card times are read in it
}


def review_rules(cfg: dict | None) -> dict:
    return {**REVIEW_DEFAULTS, **((cfg or {}).get("production_review") or {})}


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{32}"


def notion_uuid(v) -> str | None:
    """A Notion id (a user, page or database) in Notion's own form, lowercase 8-4-4-4-12, from either the hyphenated or
    the 32-digit form in any case; None for anything else."""
    import re
    s = v.strip() if isinstance(v, str) else ""
    if not re.fullmatch(_UUID, s):
        return None
    h = s.replace("-", "").lower()
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def notion_ref_uuid(v) -> str | None:
    """The id a Notion mapping names: a bare id, or the id that ends a link's path ("https://www.notion.so/<id>?v=…",
    "collection://<id>"). None when there isn't exactly one."""
    import re
    s = (v.strip() if isinstance(v, str) else "").split("?")[0].split("#")[0]
    if notion_uuid(s):
        return notion_uuid(s)
    tail = s.rstrip("/").rsplit("/", 1)[-1] if "/" in s else ""
    m = re.fullmatch(r"(?:.*-)?(" + _UUID + ")", tail)
    return notion_uuid(m[1]) if m else None


IDENTITY_ROLES = ("creator", "reviewer")


def identity_problems(cfg) -> list[str]:
    """Why production_review.identities can't be read as {role: text} at all, by field name only; [] when it can (an
    absent section, mapping or role is readable: it is simply not set). Checked before anything consumes the
    identities, so a malformed profile is refused by name instead of read in part. Never raises."""
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    if pr is None:
        return []
    if not isinstance(pr, dict):
        return ["production_review isn't a mapping"]
    ids = pr.get("identities")
    if ids is None:
        return []
    if not isinstance(ids, dict):
        return ["production_review.identities isn't a mapping"]
    return [f"production_review.identities.{role} isn't text" for role in IDENTITY_ROLES
            if ids.get(role) is not None and not isinstance(ids.get(role), str)]


def identity(cfg: dict | None, role: str) -> str | None:
    """The Notion user id of the profile's creator or reviewer (production_review.identities), or None. A Notion id is
    given in Notion's own form (notion_uuid), whatever its case or hyphens in the profile, so it compares with what
    Notion reports; anything else is returned as written and never passes readiness(). Identities that can't be read
    (identity_problems) give None, never a guess or an error: no one's words are taken as that person's."""
    if not isinstance(cfg, dict) or identity_problems(cfg):
        return None
    v = ((cfg.get("production_review") or {}).get("identities") or {}).get(role)
    return (notion_uuid(v) or v.strip()) if isinstance(v, str) and v.strip() else None


# ---------- readiness: may a release package reach the planner? (checked offline, before any adapter is chosen) ----------
# What readiness says names fields only (where in the profile, or the local.env key), never what they hold: no id, token,
# timezone, folder, path, profile or preset name. Anything it can't read is a blocker by field, never a pass or a crash.

READINESS_TIMEZONE = "America/New_York"  # this activation runs in Eastern Time: the review and the planner both
READINESS_SECTIONS = ("production_review", "notion", "live", "metricool", "approval", "drive", "env")  # each a mapping
READINESS_MAPPINGS = (  # where in the profile, and how production's code reads it: "database" through
    (("notion", "calendar_db"), "database"),      # notion_api.page_id (the last 32 lowercase hex digits of the path),
    (("notion", "decisions_view"), "database"),   # "source" as the text after "//" (sync.flush), whole, as it is
    (("notion", "log"), "source"),
    (("notion", "log_open_view"), "database"),
    (("live", "candidates_db"), "database"),
)
READINESS_TARGETS = (  # a view must be a view of the database it stands for
    (("notion", "decisions_view"), ("notion", "calendar_db")),
    (("notion", "log_open_view"), ("notion", "log")),
)
READINESS_DISTINCT = (("notion", "calendar_db"), ("notion", "log"), ("live", "candidates_db"))  # three databases
READINESS_LOG_PINS = ("notion", "log_pins")  # optional: {"database": <id>, "data_source": <id>}, the log's database and
READINESS_LOG_PIN_KEYS = ("database", "data_source")  # its data source, two distinct ids verified together beforehand
READINESS_ENV = ("NOTION_TOKEN", "RCLONE_REMOTE", "DRIVE_ROOT")
READINESS_TOOLS = (("rclone", "/usr/local/bin/rclone"), ("xattr", "/usr/bin/xattr"))
READINESS_UNREADABLE = "the profile couldn't be loaded (pipeline.json, its preset or local.env)"


def tool_path(name: str, fallback: str | None = None) -> str | None:
    """Where a command-line tool is on this Mac: on PATH, else at its usual place; None if neither is executable."""
    import shutil
    p = shutil.which(name)
    if p:
        return p
    return fallback if fallback and os.path.isfile(fallback) and os.access(fallback, os.X_OK) else None


def notion_read_id(v) -> str | None:
    """The database id production's code takes from a Notion mapping, exactly as notion_api.page_id does: the last 32
    lowercase hex digits of the link's path, hyphens left out. None where that code would find none."""
    import re
    m = re.search(r"([0-9a-f]{32})(?![0-9a-f])", (v if isinstance(v, str) else "").split("?")[0].replace("-", ""))
    return m.group(1) if m else None


_LOWER_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32}"


def _mapping(name: str, v, kind: str) -> tuple[str | None, str | None]:
    """(problem, id): the id production's code would read from this mapping, as 32 hex digits, or why it can't be used.
    It must name exactly one Notion id, and the code reading it must arrive at that same id: case, spaces or a second
    id in the link would send it elsewhere, so they fail closed instead of being tidied up here."""
    import re
    if not (isinstance(v, str) and v.strip()):
        return f"{name} is missing", None
    one = notion_ref_uuid(v)
    if not one:
        return f"{name} doesn't name a Notion id", None
    if kind == "source":
        tail = v.split("//")[-1]
        read = tail.replace("-", "") if re.fullmatch(_LOWER_UUID, tail) else None
    else:
        read = notion_read_id(v) if v == v.strip() else None
    if read != one.replace("-", ""):
        return f"{name} isn't usable as production reads it (one lowercase Notion id)", None
    return None, read


def _section(cfg: dict, name: str) -> dict | None:
    """A profile section: {} when absent, None when it is there but isn't a mapping."""
    v = cfg.get(name)
    return {} if v is None else (v if isinstance(v, dict) else None)


def readiness(cfg: dict | None) -> list[str]:
    """Why this profile's release packages may not reach the planner, by field name; [] when ready. Offline: it reads the
    profile and this Mac only (no service call, nothing made or changed), and never puts a configured value in what it
    says. Checked:
      - every section it reads is a mapping (READINESS_SECTIONS)
      - production_review.enabled is true
      - production_review.identities: the creator and the reviewer each a Notion user id, and two different accounts
        (compared in Notion's own form, as identity() gives them, so case and hyphens don't make one account two); one
        shared account only with production_review.delegated_final_signoff set consistently (delegation_problems)
      - every Notion mapping the package path uses is read by production's code as exactly the one id it names
        (READINESS_MAPPINGS); each view is a view of its database (READINESS_TARGETS); the calendar, the log and the
        Live candidates are three databases
      - the log's open view and its data source (notion.log) are one id, as before; or, when notion.log_pins is set,
        the view names exactly log_pins.database and notion.log exactly log_pins.data_source: a database and its data
        source have distinct ids, and only the one pair pinned there (verified together beforehand; readiness can't
        check the relation offline) is accepted. A malformed pin, or drift on either side, is a blocker
      - production_review.timezone and metricool.timezone are both Eastern Time (READINESS_TIMEZONE), whose zone data
        is on this Mac
      - metricool.brand_id is set
      - approval.render_signoff is true (release checks run only with it)
      - private output: the data and output folders are real folders that only their owner can read or write
      - dependencies: NOTION_TOKEN, RCLONE_REMOTE and DRIVE_ROOT in local.env, the Drive ready folder (drive.ready) on
        this Mac, rclone and xattr
    A check that fails in an unexpected way reports its field as one that couldn't be checked; it never raises.
    Whether a deterministic planner adapter is installed is the release step's own check, made after this one."""
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        return ["the profile isn't a mapping"]
    out: list[str] = []
    sec = {}
    for name in READINESS_SECTIONS:
        sec[name] = _section(cfg, name)
        if sec[name] is None:
            out.append(f"{name} isn't a mapping")
            sec[name] = {}
    for field, check in (("production_review", _review_problems), ("notion", _mapping_problems),
                         ("production_review.timezone", _timezone_problems), ("metricool.brand_id", _brand_problems),
                         ("approval.render_signoff", _signoff_problems), ("the workspace folders", _folder_problems),
                         ("local.env", _env_problems), ("drive.ready", _drive_problems), ("tools", _tool_problems)):
        try:
            out += check(cfg, sec)
        except Exception:  # noqa: BLE001  (unreadable is never ready, and says nothing it read)
            out.append(f"{field} couldn't be checked")
    return out


def _review_problems(cfg: dict, sec: dict) -> list[str]:
    pr, out = sec["production_review"], []
    if pr.get("enabled") is not True:
        out.append("production_review.enabled is not true")
    ids = pr.get("identities")
    if ids is not None and not isinstance(ids, dict):
        out.append("production_review.identities isn't a mapping")
    ids = ids if isinstance(ids, dict) else {}
    canon = {}
    for role in ("creator", "reviewer"):
        v = ids.get(role)
        if not (isinstance(v, str) and v.strip()):
            out.append(f"production_review.identities.{role} is missing")
        elif not notion_uuid(v):
            out.append(f"production_review.identities.{role} is not a Notion user id")
        else:
            canon[role] = notion_uuid(v)
    if len(canon) == 2 and canon["creator"] == canon["reviewer"] and not delegated(cfg):
        out.append("production_review.identities.creator and .reviewer are the same Notion account: the creator's "
                   "sign-off and the reviewer's approval must come from two different accounts")
    for k in ("package_writes", "supervised_mcp"):
        if pr.get(k) is not None and type(pr.get(k)) is not bool:
            out.append(f"production_review.{k} isn't true or false")
    if modes_conflict(cfg):
        out.append(MODES_CONFLICT)
    return out + delegation_problems(cfg) + automatic_problems(cfg) + single_problems(cfg)


def _mapping_problems(cfg: dict, sec: dict) -> list[str]:
    out, got = [], {}
    for path, kind in READINESS_MAPPINGS:
        why, rid = _mapping(".".join(path), sec[path[0]].get(path[1]), kind)
        if why:
            out.append(why)
        else:
            got[path] = rid
    log_view, log = ("notion", "log_open_view"), ("notion", "log")
    pinned = sec["notion"].get(READINESS_LOG_PINS[1]) is not None
    for view, db in READINESS_TARGETS:
        if pinned and (view, db) == (log_view, log):
            continue  # the pinned pair is checked on its own below
        if view in got and db in got and got[view] != got[db]:
            out.append(f"{'.'.join(view)} doesn't target {'.'.join(db)}")
    distinct = list(READINESS_DISTINCT)
    if pinned:
        why, pins = _log_pins(sec["notion"].get(READINESS_LOG_PINS[1]))
        out += why
        if pins:
            if log_view in got and got[log_view] != pins["database"]:
                out.append("notion.log_open_view doesn't target notion.log_pins.database")
            if log in got and got[log] != pins["data_source"]:
                out.append("notion.log isn't notion.log_pins.data_source")
        distinct.insert(2, log_view)  # with its own id, the log's database is one of the distinct databases too
    seen = [p for p in distinct if p in got]
    for i, a in enumerate(seen):
        for b in seen[i + 1:]:
            if {a, b} != {log, log_view} and got[a] == got[b]:  # the log and its own view: the pins' check
                out.append(f"{'.'.join(a)} and {'.'.join(b)} name the same Notion database")
    return out


def _log_pins(v) -> tuple[list[str], dict | None]:
    """(problems, {"database": hex, "data_source": hex}) for notion.log_pins, by field name only. Each pin is one Notion
    id, written exactly (lowercase, 32 digits or 8-4-4-4-12, nothing around it), and the two are different ids: anything
    else is malformed and fails closed, never tidied up or read in part."""
    import re
    name = ".".join(READINESS_LOG_PINS)
    if not isinstance(v, dict):
        return [f"{name} isn't a mapping"], None
    out, pins = [], {}
    if any(k not in READINESS_LOG_PIN_KEYS for k in v):
        out.append(f"{name} has a field other than {' and '.join(READINESS_LOG_PIN_KEYS)}")
    for k in READINESS_LOG_PIN_KEYS:
        p = v.get(k)
        if not (isinstance(p, str) and p.strip()):
            out.append(f"{name}.{k} is missing")
        elif not re.fullmatch(_LOWER_UUID, p):
            out.append(f"{name}.{k} isn't one lowercase Notion id")
        else:
            pins[k] = p.replace("-", "")
    if len(pins) == 2 and pins["database"] == pins["data_source"]:
        out.append(f"{name}.database and .data_source are the same id: a pinned pair is two distinct ids (leave "
                   f"{name} out when the log's view and data source share one)")
    return out, (None if out else pins)


def _timezone_problems(cfg: dict, sec: dict) -> list[str]:
    from zoneinfo import ZoneInfo
    out = []
    for name, v in (("production_review.timezone", sec["production_review"].get("timezone")),
                    ("metricool.timezone", sec["metricool"].get("timezone"))):
        if not (isinstance(v, str) and v.strip()):
            out.append(f"{name} is missing")
        elif v != READINESS_TIMEZONE:  # exactly: the planner and card times use it as written
            out.append(f"{name} isn't Eastern Time ({READINESS_TIMEZONE})")
    try:
        ZoneInfo(READINESS_TIMEZONE)
    except (ValueError, OSError, LookupError):
        out.append(f"the time zone data for {READINESS_TIMEZONE} isn't on this Mac")
    return out


def _brand_problems(cfg: dict, sec: dict) -> list[str]:
    v = sec["metricool"].get("brand_id")
    ok = (isinstance(v, str) and v.strip()) or (isinstance(v, int) and not isinstance(v, bool) and v > 0)
    return [] if ok else ["metricool.brand_id is missing"]


def _signoff_problems(cfg: dict, sec: dict) -> list[str]:
    return [] if sec["approval"].get("render_signoff") is True else ["approval.render_signoff is not true"]


def _folder_problems(cfg: dict, sec: dict) -> list[str]:
    out = []
    for key, what in (("data", "data folder"), ("out", "output folder")):
        out += _private_folder_problem(cfg.get(key), f"the workspace {what}")
    return out


def _env_problems(cfg: dict, sec: dict) -> list[str]:
    return [f"{k} is missing from local.env" for k in READINESS_ENV
            if not (isinstance(sec["env"].get(k), str) and sec["env"][k].strip())]


def _drive_problems(cfg: dict, sec: dict) -> list[str]:
    ready, root = sec["drive"].get("ready"), sec["env"].get("DRIVE_ROOT")
    if not (isinstance(ready, str) and ready.strip()):
        return ["drive.ready is missing"]
    if isinstance(root, str) and root.strip() and not ready_dir({"env": sec["env"], "drive": sec["drive"]}):
        return ["drive.ready isn't on this Mac under DRIVE_ROOT"]
    return []


def _tool_problems(cfg: dict, sec: dict) -> list[str]:
    return [f"{name} isn't installed on this Mac" for name, fallback in READINESS_TOOLS if not tool_path(name, fallback)]


def _private_folder_problem(p, what: str) -> list[str]:
    """[] when p is a real folder (not a link) owned by this user, with no access for anyone else."""
    import stat
    if not p:
        return [f"{what} isn't set"]
    try:
        st = os.lstat(p)
    except (OSError, TypeError, ValueError):
        return [f"{what} doesn't exist"]
    if not stat.S_ISDIR(st.st_mode):
        return [f"{what} isn't a real folder (it is a link or a file)"]
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        return [f"{what} belongs to another user"]
    if st.st_mode & 0o077:
        return [f"{what} can be read or written by other users (only its owner may have access)"]
    return []


def package_writes_on(cfg) -> bool:
    """production_review.package_writes is exactly true. Never raises: a profile or section that isn't a mapping is off."""
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    return isinstance(pr, dict) and pr.get("package_writes") is True


def supervised_on(cfg) -> bool:
    """production_review.supervised_mcp is exactly true (OF-004 rev 3). Never raises: anything else is off."""
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    return isinstance(pr, dict) and pr.get("supervised_mcp") is True


MODES_CONFLICT = ("production_review.package_writes and production_review.supervised_mcp are both true: only one of "
                  "them may be on, so neither is used and nothing reaches the planner")


def modes_conflict(cfg) -> bool:
    return package_writes_on(cfg) and supervised_on(cfg)


DELEGATED = "delegated_final_signoff"
DELEGATED_PIN = "delegated_final_signoff_profile"


def delegation_problems(cfg) -> list[str]:
    """Why production_review.delegated_final_signoff can't be used as set, by field name only (never a value); [] when
    it is off (absent or exactly false) or set consistently: exactly true, production_review.enabled true,
    supervised_mcp true, package_writes set to false, delegated_final_signoff_profile exactly this profile's name (a
    flag copied into another profile stays shut) and identities.creator and .reviewer one and the same Notion user id
    (the shared account). Anything else fails closed. Never raises."""
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    if not isinstance(pr, dict) or pr.get(DELEGATED) is None:
        return []
    f = f"production_review.{DELEGATED}"
    if type(pr[DELEGATED]) is not bool:
        return [f"{f} isn't true or false"]
    if pr[DELEGATED] is False:
        return []
    out = [f"{f} needs production_review.{k} {'set to false' if want is False else 'true'}"
           for k, want in (("enabled", True), ("supervised_mcp", True), ("package_writes", False)) if pr.get(k) is not want]
    pin, name = pr.get(DELEGATED_PIN), cfg.get("name")
    if not (isinstance(pin, str) and isinstance(name, str) and name and pin == name):
        out.append(f"production_review.{DELEGATED_PIN} doesn't name this profile")
    ids = pr.get("identities") if isinstance(pr.get("identities"), dict) else {}
    c, r = notion_uuid(ids.get("creator")), notion_uuid(ids.get("reviewer"))
    if not (c and r and c == r):
        out.append(f"{f} needs production_review.identities.creator and .reviewer to be one and the same Notion user "
                   "id (the shared account)")
    return out


def delegated(cfg) -> bool:
    """production_review.delegated_final_signoff is on and set consistently (delegation_problems). Never raises."""
    try:
        pr = cfg.get("production_review") if isinstance(cfg, dict) else None
        return isinstance(pr, dict) and pr.get(DELEGATED) is True and not delegation_problems(cfg)
    except Exception:  # noqa: BLE001
        return False


AUTO = "automatic_release"
AUTO_PIN = "automatic_release_profile"
AUTOMATIC = "automatic"  # a package's "release" when it was made for automatic release (part of its digest)


def automatic_problems(cfg) -> list[str]:
    """Why production_review.automatic_release can't be used as set, by field name only; [] when it is off (absent or
    exactly false) or set consistently: exactly true, enabled true, supervised_mcp true, package_writes set to false,
    automatic_release_profile exactly this profile's name (a flag copied into another profile stays shut) and
    delegated_final_signoff on and valid (delegated(): never a creator-only sign-off). Never raises."""
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    if not isinstance(pr, dict) or pr.get(AUTO) is None:
        return []
    f = f"production_review.{AUTO}"
    if type(pr[AUTO]) is not bool:
        return [f"{f} isn't true or false"]
    if pr[AUTO] is False:
        return []
    out = [f"{f} needs production_review.{k} {'set to false' if want is False else 'true'}"
           for k, want in (("enabled", True), ("supervised_mcp", True), ("package_writes", False)) if pr.get(k) is not want]
    pin, name = pr.get(AUTO_PIN), cfg.get("name")
    if not (isinstance(pin, str) and isinstance(name, str) and name and pin == name):
        out.append(f"production_review.{AUTO_PIN} doesn't name this profile")
    if not delegated(cfg):  # never on the creator's own sign-off alone: only the delegated, shared-account policy
        out.append(f"{f} needs production_review.{DELEGATED} on and set consistently (the delegated final sign-off on "
                   "the shared account); a creator-only sign-off is never released automatically")
    return out


def automatic_on(cfg) -> bool:
    """production_review.automatic_release is on and set consistently (automatic_problems). Never raises."""
    try:
        pr = cfg.get("production_review") if isinstance(cfg, dict) else None
        return isinstance(pr, dict) and pr.get(AUTO) is True and not automatic_problems(cfg)
    except Exception:  # noqa: BLE001
        return False


def release_mode(cfg) -> str | None:
    """How a new release package is released, made part of the package (and its digest): None by default (a person
    schedules it, or the package writes), AUTOMATIC with automatic_release on."""
    return AUTOMATIC if automatic_on(cfg) else None


def signoff_policy(cfg) -> dict | None:
    """Whose final sign-off a new release package asks for, made part of the package (and so of its digest): None by
    default (the creator's own account, separate from the reviewer's); with delegated_final_signoff on, the reviewer's
    final sign-off on the shared account, for this profile and these two people. The same profile gives the same policy
    on every run; any change in it is another package."""
    if not delegated(cfg):
        return None
    return {"mode": DELEGATED, "profile": cfg["name"], "final": reviewer(cfg), "for": creator(cfg),
            "account": digest(identity(cfg, "creator"), 16)}


def readiness_report(cfg, planner=None) -> tuple[bool, str]:
    """(ready, text) for the CLI: each check by field name, never a value (not even the profile's name). planner: the
    installed adapter, reported as its own line (release.PLANNER). ready means production itself may release packages;
    the supervised handoff (production_review.supervised_mcp) writes nothing, so it has its own result line and is
    never "ready" in that sense. Never raises."""
    why = readiness(cfg)
    on, sup = package_writes_on(cfg), supervised_on(cfg)
    try:
        has_planner = getattr(planner, "deterministic", False) is True
    except Exception:  # noqa: BLE001
        has_planner = False
    lines = ["release package readiness (offline)",
             f"package writes: {'on' if on else 'off'} (production_review.package_writes)",
             f"supervised handoff: {'on' if sup else 'off'} (production_review.supervised_mcp)",
             f"planner adapter: {'installed' if has_planner else 'none installed'}"]
    pr = cfg.get("production_review") if isinstance(cfg, dict) else None
    if isinstance(pr, dict) and pr.get(DELEGATED) is not None:  # only shown for a profile that sets it
        lines.insert(3, f"delegated final sign-off: {'on' if delegated(cfg) else 'off'} (production_review.{DELEGATED})")
    if isinstance(pr, dict) and pr.get(AUTO) is not None:  # only shown for a profile that sets it
        lines.insert(3, f"automatic release: {'on' if automatic_on(cfg) else 'off'} (production_review.{AUTO})")
    lines += [f"NOT READY: {w}" for w in why] or ["every readiness check passed"]
    ok = not why and on and not sup and has_planner
    if on and sup:
        result = "both modes are on, which conflict: no package can reach the planner"
    elif sup and automatic_on(cfg):
        result = ("automatic release of new packages made for it: production uploads a separate Drive copy and schedules "
                  "it in Metricool once signed off and released" if not why else "no package can be released automatically")
    elif sup:
        result = ("supervised handoff only: production makes one read-only planner check and a person schedules in "
                  "Metricool; production writes nothing" if not why else "no supervised handoff can be prepared")
    else:
        result = "packages may be released" if ok else "no package can reach the planner"
    lines.append("result: " + result)
    return ok, "\n".join(lines)


def one_pass(cfg: dict | None, plan: dict | None = None) -> bool:
    """The profile opted in; with a plan, that plan is also a live highlight's (no other post changes)."""
    return review_rules(cfg)["enabled"] is True and (plan is None or bool(plan.get("live")))


def digest(value, n: int = 64) -> str:
    """SHA-256 of a value's canonical JSON: the same content gives the same digest, whatever the key order."""
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                                     default=str).encode()).hexdigest()[:n]


def write_json(path: Path, value) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value, indent=1, ensure_ascii=False))
    tmp.replace(path)


def read_json(path: Path, default):
    try:
        v = json.loads(path.read_text())
    except (OSError, ValueError):
        return default
    return v if isinstance(v, type(default)) else default


CACHE_FILE, CACHE_FORMAT = "derived-cache.json", 1


def cached(cfg: dict, kind: str, version: str, parts, make, keep=lambda v: True):
    """make()'s result, made once per `parts` (everything it depends on) and `version` (the rules that made it). A
    missing, unreadable, older-format or other-version entry is a miss. Results keep() refuses aren't stored.
    Without the production review the result is simply made."""
    if not one_pass(cfg):
        return make()
    p, k = cfg["data"] / CACHE_FILE, f"{kind}:{digest(parts, 40)}"

    def entries() -> dict:
        c = read_json(p, {})
        e = c.get("entries") if c.get("format") == CACHE_FORMAT else None
        return e if isinstance(e, dict) else {}
    hit = entries().get(k)
    if isinstance(hit, dict) and hit.get("v") == version and "value" in hit:
        tally("cache hits")
        return hit["value"]
    v = make()
    if keep(v):
        e = entries()  # read again: make() may have stored results of its own
        e[k] = {"v": version, "at": time.time(), "value": v}
        most = int(review_rules(cfg)["cache_entries"])
        for old in sorted(e, key=lambda x: (e[x] or {}).get("at") or 0)[:max(0, len(e) - most)]:
            del e[old]
        write_json(p, {"format": CACHE_FORMAT, "entries": e})
    return v


def forget(cfg: dict, kind: str, parts) -> None:
    """Drop one cached() entry, e.g. a raw reply whose answer turned out to be a failed check."""
    if not one_pass(cfg):
        return
    p, k = cfg["data"] / CACHE_FILE, f"{kind}:{digest(parts, 40)}"
    c = read_json(p, {})
    if c.get("format") == CACHE_FORMAT and isinstance(c.get("entries"), dict) and c["entries"].pop(k, None) is not None:
        write_json(p, c)


_HELD: dict = {}


@contextlib.contextmanager
def single_writer(cfg: dict):
    """True while this process is the one writer for the profile; False when another run is (it carries on, this one
    leaves). The system drops the lock when a process ends, however it ends. Always True without the production review."""
    if not one_pass(cfg):
        yield True
        return
    import fcntl
    p = str(cfg["data"] / ".production-writer.lock")
    if p in _HELD:  # a step calling another in the same process
        yield True
        return
    f = open(p, "a")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        yield False
        return
    _HELD[p] = f
    try:
        yield True
    finally:
        _HELD.pop(p, None)
        f.close()


# ---------- what a run did and used (data/production-runs.jsonl; local only, never sent per call) ----------

TOKEN_KEYS = ("input", "cache_write", "cache_read", "output")
RUN: dict = {}
RUNS_FILE, RUNS_KEPT = "production-runs.jsonl", 2000
PURPOSE = ["other"]  # what the model calls made now are for (purpose()); discovery is reported apart


@contextlib.contextmanager
def purpose(what: str):
    """Model calls made inside are counted as `what`, e.g. "discovery" (finding moments in an unread recording: the
    one place a model is asked before anyone decided anything) apart from checks and review answers."""
    PURPOSE.append(what)
    try:
        yield
    finally:
        PURPOSE.pop()


def tally(what: str, n: int = 1) -> None:
    if RUN:
        RUN["counts"][what] = RUN["counts"].get(what, 0) + n


def clip_stage(clip: str, stage: str, outcome: str, since: float | None = None) -> None:
    """One clip's stage: outcome, elapsed and, when its start is known, the model calls made in it with what they
    reported (unknown tokens and cost stay null with their status, never 0)."""
    if RUN:
        rec = {"clip": clip, "stage": stage, "outcome": outcome[:200],
               "elapsed_s": None if since is None else round(time.time() - since, 2)}
        if since is not None:
            rec["model"] = model_use([c for c in RUN["model"] if c.get("t", 0) >= since], RUN.get("rates") or {})
        RUN["clips"].append(rec)


def billing() -> str:
    """How a model call is paid for: "api", "subscription" (Claude Code's sign-in token) or "unknown"."""
    return ("api" if os.environ.get("ANTHROPIC_API_KEY") else
            "subscription" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else "unknown")


def count_model(rec: dict) -> None:
    """One model call, with what its reply reported ({}: nothing known). A failed call counts as a call too."""
    if RUN:
        RUN["model"].append({**{k: rec.get(k) for k in (*TOKEN_KEYS, "models")}, "billing": billing(),
                             "purpose": PURPOSE[-1], "error": bool(rec.get("error")), "t": time.time()})


def api_cost(call: dict, rates: dict) -> float | None:
    """One call's API cost from its reported per-model tokens and the profile's rates; None if either isn't known."""
    total = 0.0
    for model, u in (call.get("models") or {}).items():
        r = (rates or {}).get(model) or {}
        for field, rate in (("inputTokens", "input"), ("outputTokens", "output"), ("cacheReadInputTokens", "cache_read"),
                            ("cacheCreationInputTokens", "cache_write")):
            if not isinstance((u or {}).get(field), (int, float)) or not isinstance(r.get(rate), (int, float)):
                return None
            total += u[field] * r[rate] / 1e6
    return total if call.get("models") else None


def model_use(calls: list[dict], rates: dict) -> dict:
    """Calls, tokens and cost, each with a status. An unknown is null, never 0; a call covered by the subscription
    has no API cost and is counted apart from one whose cost can't be known."""
    tokens = {}
    for k in TOKEN_KEYS:
        v = [c.get(k) for c in calls]
        tokens[k] = sum(v) if v and all(x is not None for x in v) else None
    some = any(c.get(k) is not None for c in calls for k in TOKEN_KEYS)
    covered = sum(1 for c in calls if c.get("billing") == "subscription")
    costs = [api_cost(c, rates) if c.get("billing") == "api" else None for c in calls
             if c.get("billing") != "subscription"]
    unknown = sum(1 for x in costs if x is None)
    by = {}
    for c in calls:
        by[c.get("purpose") or "other"] = by.get(c.get("purpose") or "other", 0) + 1
    return {"calls": len(calls), "tokens": tokens if calls else None,
            "tokens_status": ("none" if not calls else "reported" if all(v is not None for v in tokens.values()) else
                              "partial" if some else "unavailable"),
            "cost_usd_estimate": round(sum(costs), 4) if costs and not unknown else None,
            "cost_status": ("none" if not calls else "unavailable" if unknown else "estimated" if costs else
                            "covered by subscription"),
            "calls_covered_by_subscription": covered, "calls_cost_unavailable": unknown,
            "calls_failed": sum(1 for c in calls if c.get("error")), "by_purpose": by,
            "discovery_calls": by.get("discovery", 0)}


@contextlib.contextmanager
def ledger(cfg: dict, step: str):
    """Record one run: elapsed, service calls, model calls and what they reported, cache hits, reused checks, and each
    clip's stages. A run that did nothing isn't kept."""
    if not one_pass(cfg) or RUN:  # off, or inside a run already being recorded
        yield
        return
    t0, outcome = time.time(), "done"
    RUN.update(counts={}, model=[], clips=[], rates=review_rules(cfg)["rates"])
    cfg.pop("_memo", None)  # what was read once for the run before
    try:
        yield
    except BaseException as e:
        outcome = f"failed: {type(e).__name__}: {str(e)[-200:]}"
        raise
    finally:
        rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "step": step, "outcome": outcome,
               "elapsed_s": round(time.time() - t0, 2), "counts": dict(RUN["counts"]),
               "model": model_use(RUN["model"], review_rules(cfg)["rates"]), "clips": list(RUN["clips"])}
        RUN.clear()
        if rec["counts"] or rec["model"]["calls"] or rec["clips"] or outcome != "done":
            p = cfg["data"] / RUNS_FILE
            rows = p.read_text().splitlines()[-(RUNS_KEPT - 1):] if p.exists() else []
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text("\n".join(rows + [json.dumps(rec, ensure_ascii=False)]) + "\n")
            tmp.replace(p)


PRONOUN_FORMS = {  # template words (written for "he") → the profile's pronoun (people.pronoun)
    "she": {"he": "she", "He": "She", "him": "her", "his": "her", "His": "Her", "himself": "herself", "man": "woman",
            "he's": "she's", "he'd": "she'd"},
    "they": {"he": "they", "He": "They", "him": "them", "his": "their", "His": "Their", "himself": "themselves",
             "man": "person", "he's": "they're", "he'd": "they'd"},
}
THEY_VERBS = {"is": "are", "was": "were", "has": "have", "does": "do", "talks": "talk", "stays": "stay", "names": "name",
              "opens": "open", "speaks": "speak"}


def speak(cfg: dict | None, text: str) -> str:
    """A prompt or message TEMPLATE in the profile's pronoun (pipeline.json people.pronoun: he, she or they; default
    they; no profile at all: unchanged). Templates are written with he/his/him; apply this before any transcript, card or other quoted text goes in,
    so quoted words are never changed. With "he" the text is returned unchanged."""
    import re
    if cfg is None:  # no profile at hand: the template as written
        return text
    pr = (cfg.get("people") or {}).get("pronoun") or "they"
    forms = PRONOUN_FORMS.get(pr)
    if not forms:
        return text
    if pr == "they":
        text = re.sub(r"\b([Hh])e (" + "|".join(THEY_VERBS) + r")\b",
                      lambda m: ("They " if m[1] == "H" else "they ") + THEY_VERBS[m[2]], text)
    return re.sub(r"\b(he's|he'd|himself|He|he|him|His|his|man)\b", lambda m: forms.get(m[1], m[1]), text)


def physique_on(cfg: dict | None) -> bool:
    """The profile opens posts on shirtless physique footage (pipeline.json broll.physique_opener)."""
    return bool(((cfg or {}).get("broll") or {}).get("physique_opener"))


def physique(cfg: dict | None, text: str) -> str:
    """A piece of a prompt or message that only applies when the profile uses the physique opener; else empty."""
    return text if physique_on(cfg) else ""


def people(cfg: dict) -> dict:
    """Who the profile's people are (pipeline.json "people"): the creator on camera, the reviewer who approves edits,
    and the heading of the reviewer's notes on a card. Names are also the Production log's For/Who options."""
    p = cfg.get("people") or {}
    creator = p.get("creator") or cfg.get("speaker") or "Creator"
    reviewer = p.get("reviewer") or "Reviewer"
    return {"creator": creator, "reviewer": reviewer, "notes_heading": p.get("notes_heading") or f"{reviewer}'s notes"}


def creator(cfg: dict) -> str:
    return people(cfg)["creator"]


def exact_export(cfg: dict) -> bool:
    """Whether release steps hold a post to the exact bytes of a passed export check: the profile's
    "require_exact_export" (true or false; anything else is an error, never "off"), or its locker-room rule."""
    got = cfg.get("require_exact_export", False)
    if type(got) is not bool:
        raise ValueError('pipeline.json "require_exact_export" must be true or false')
    return got or (cfg.get("broll") or {}).get("locker_room_exclusion") is True


def manual_privacy(cfg: dict | None) -> bool:
    """Exact exports are required and the visual privacy rule is off: the creator checks privacy themselves."""
    return bool(cfg) and exact_export(cfg) and (cfg.get("broll") or {}).get("locker_room_exclusion") is not True


def privacy_note(cfg: dict | None) -> str:
    """What summaries of a technical check must say under manual_privacy(); "" otherwise."""
    return f"privacy not inspected by production: {creator(cfg)} checks it manually" if manual_privacy(cfg) else ""


def reviewer(cfg: dict) -> str:
    return people(cfg)["reviewer"]


def notes_heading(cfg: dict) -> str:
    return people(cfg)["notes_heading"]


def readiness_main(name: str) -> int:
    """`common.py readiness <name>`: prints readiness_report() for the profile; 0 when packages may be released. Loading
    the profile can fail (no such profile, an unknown preset, a file that isn't JSON): that is a blocker by field too,
    with no traceback, and whatever loading would have said (a name, a preset, a path) is never printed."""
    import contextlib
    import io
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import release  # the installed planner adapter (release.PLANNER); importing it calls nothing
            cfg, planner = pipeline(name, create=False), release.PLANNER
    except (Exception, SystemExit):  # noqa: BLE001
        print(_readiness_failed(READINESS_UNREADABLE))
        return 1
    try:
        ok, text = readiness_report(cfg, planner)
    except Exception:  # noqa: BLE001  (readiness_report never raises; this is the last guard)
        ok, text = False, _readiness_failed("readiness couldn't be checked")
    print(text)
    print(held_package_line(cfg))
    return 0 if ok else 1


def held_package_line(cfg) -> str:
    """How many release packages production holds for reconciliation now (logbook.package_held), as a count only: never
    which ones. Reads the profile's database read-only and creates nothing; never raises."""
    import io
    import sqlite3
    what = "release packages held for reconciliation"
    try:
        db = Path(cfg["data"]) / "studio.db"
        if not db.is_file():
            return f"{what}: 0"
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import logbook
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                n = logbook.held_packages(cfg, con)
        finally:
            con.close()
        return f"{what}: {int(n)}"
    except Exception:  # noqa: BLE001
        return f"{what}: couldn't be counted"


def _readiness_failed(why: str) -> str:
    return "\n".join(["release package readiness (offline)", f"NOT READY: {why}", "result: no package can reach the planner"])


def shell(name: str) -> str:
    c = pipeline(name)
    e = c["env"]
    drive = c.get("drive") or {}
    root = e.get("DRIVE_ROOT", "")
    v = {
        "P_NAME": name,
        "P_DISPLAY": c.get("display_name", name),
        "P_INBOX": str(c["inbox"]),
        "P_DATA": str(c["data"]),
        "DRIVE_ROOT": root,
        "DRIVE_IN": f"{root}/{drive['inbox']}" if root and drive.get("inbox") else "",
        "DRIVE_OUT": f"{root}/{drive['ready']}" if root and drive.get("ready") else "",
        "DRIVE_LIVES": f"{root}/{drive['lives']}" if root and drive.get("lives") and c.get("live") else "",
        "PHOTOS_ALBUM": (c.get("photos") or {}).get("album", "") if e.get("USE_PHOTOS", "0") == "1" else "",
        "NOTIFY_CMD": e.get("NOTIFY_CMD", ""),
        "P_CREATOR": creator(c),
        "P_REVIEWER": reviewer(c),
    }
    out = [f"{k}={shlex.quote(val)}" for k, val in v.items()]
    for flag, key in (("P_DOT", "dot_requests"), ("P_ALERTS", "alerts"),
                      ("P_PREVIEW", "preview_delivery")):  # off unless the profile turns them on
        if (c.get(key) or {}).get("enabled") is True:
            out.append(f"{flag}=1")
    if e.get("WATCH_NO_PUBLISH") == "1":  # test runs: set in the pipeline's local.env, read by watch.sh
        out.append("WATCH_NO_PUBLISH=1")
    if e.get("CLAUDE_CODE_OAUTH_TOKEN"):  # long-lived token from `claude setup-token`, for the headless claude calls
        out.append(f"export CLAUDE_CODE_OAUTH_TOKEN={shlex.quote(e['CLAUDE_CODE_OAUTH_TOKEN'])}")
    return "\n".join(out)


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "shell":
        print(shell(sys.argv[2]))
    elif len(sys.argv) >= 2 and sys.argv[1] == "list":
        print("\n".join(names()))
    elif len(sys.argv) >= 3 and sys.argv[1] == "readiness":
        sys.exit(readiness_main(sys.argv[2]))
    else:
        sys.exit(__doc__)


# ---------- shirtless openers: one people check and one start picker for voiceovers and talking heads ----------

STILL_EXT = {".jpg", ".jpeg", ".png", ".heic"}


def people_clear(cfg: dict, clip: str, a: float, b: float) -> tuple[bool | None, str]:
    """Check a candidate B-roll or opener range against the profile's locker-room rule."""
    import locker_room
    if not locker_room.enabled(cfg):
        return True, ""
    name = clip.split("#")[0]
    src = cfg["data"].parent / "broll-cache" / name
    if not src.exists() and src.suffix.lower() not in STILL_EXT:
        try:
            import autoedit as ae
            work = cfg["data"] / "people-checks"
            work.mkdir(parents=True, exist_ok=True)
            ae.broll_clip(cfg, name, a, min(b, a + 0.5), work / "fetch.mp4")
        except Exception as e:
            return None, f"{name} couldn't be downloaded: {str(e)[-120:]}"
    return locker_room.check(cfg, src, a, b)


OPENER_STEP = 0.5    # where an opener may start inside a pose, in steps of this many seconds
OPENER_TRIES = 4     # most opener ranges a voiceover checks for other people per plan (each new range is one check)


def used_openers(cfg: dict, takes: dict | None = None, but: str | None = None) -> list[tuple[str, float, float]]:
    """(clip, in, out) of every shirtless opener range other posts' current plans use: voiceovers (data/voiceover.json,
    or `takes` when the voiceover step has them in hand) and talking heads (the scripts table). `but` is the post
    being planned (a voiceover take id or a script's source id), left out."""
    import sqlite3
    out = []
    if takes is None:
        p = cfg["data"] / "voiceover.json"
        takes = (json.loads(p.read_text()).get("takes") or {}) if p.exists() else {}
    for tid, t in takes.items():
        tl = (t.get("plan") or {}).get("timeline") or []
        if tid != but and tl and str(tl[0].get("what", "")).startswith("physique front") and tl[0].get("clip"):
            out.append((tl[0]["clip"], float(tl[0]["in"]), float(tl[0]["out"])))
    db = cfg["data"] / "studio.db"
    if db.exists():
        con = sqlite3.connect(db)
        try:
            rows = con.execute("select source_id, plan from scripts where plan is not null").fetchall()
        except sqlite3.OperationalError:
            rows = []
        finally:
            con.close()
        for sid, plan in rows:
            if sid == but:
                continue
            try:
                op = (json.loads(plan) or {}).get("opener") or {}
            except ValueError:
                continue
            out += [(c["clip"], float(c["in"]), float(c["out"])) for c in op.get("clips") or []
                    if c.get("clip") and c.get("in") is not None and c.get("out") is not None]
    return out


def opener_starts(clip: str, ranges: list, length: float, used: list) -> list[float]:
    """Where an opener of `length` s may start inside the usable ranges [(a0, a1), …] of `clip` (a pose, or its
    mouth-closed stretches), best first: the least overlap with the openers other posts already use from this clip,
    then the farthest from them, then the earlier range in the list, then the earliest. With nothing used yet, the
    start of the first range comes first (as before)."""
    mine = [(u0, u1) for c, u0, u1 in used if c == clip]
    cand = []
    for i, (a0, a1) in enumerate(ranges):
        if a1 - a0 < length - 1e-6:
            continue
        n = int((a1 - length - a0) / OPENER_STEP + 1e-9)
        cand += [(i, round(a0 + j * OPENER_STEP, 2)) for j in range(n + 1)]

    def overlap(x):
        return sum(max(0.0, min(x + length, u1) - max(x, u0)) for u0, u1 in mine)

    def gap(x):
        return min((abs(x - u0) for u0, _ in mine), default=0.0)
    return [x for i, x in sorted(cand, key=lambda ix: (round(overlap(ix[1]), 2), -round(gap(ix[1]), 2), ix[0], ix[1]))]


def clear_start(cfg: dict, clip: str, ranges: list, length: float, used: list, why_not: list) -> float | None:
    """Where an opener of `length` s starts in `clip`: the best stretch of `ranges` (opener_starts order) that is
    eligible under the locker-room rule, trying up to OPENER_TRIES stretches. None if none is; each refused stretch is added to
    why_not. Voiceovers and talking heads both use this."""
    for x in opener_starts(clip, ranges, length, used)[:OPENER_TRIES]:
        clear, where = people_clear(cfg, clip, x, round(x + length, 2))
        if clear is True:
            return x
        why_not.append(f"{clip} {x:.2f}–{x + length:.2f} s: " + (f"another person is visible ({where})"
                       if clear is False else f"couldn't be checked for other people ({where})"))
    return None
