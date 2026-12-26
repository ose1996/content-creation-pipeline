"""Runs one headless Claude job with only the tools it is given, and says plainly how it ended.

Work outside the agent's control (usage limit, signed out, outage, model not available) is not a failure: it raises
Paused, and the listener holds everything it affects. The model that answers must be the one that was asked for.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

CLAUDE = Path.home() / ".local/bin/claude"


class Paused(Exception):
    def __init__(self, kind: str, reason: str, retry_at: float | None = None):
        super().__init__(reason)
        self.kind, self.reason, self.retry_at = kind, reason, retry_at


def command(task: str, model: str, system: Path, mcp: Path, allowed: str, budget: float, extra_env: dict, more=()) -> list:
    # env -i: nothing of ours leaks in. The tag must be passed on, or its helpers could not be found later.
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "USER": Path.home().name,
           "DISABLE_AUTOUPDATER": "1", "MCP_TOOL_TIMEOUT": "3600000", **extra_env}
    if "CARDS_RUN" in os.environ:
        env["CARDS_RUN"] = os.environ["CARDS_RUN"]
    program = os.environ.get("CARDS_CLAUDE") or str(CLAUDE)
    return ["/usr/bin/env", "-i", *(f"{k}={v}" for k, v in env.items()), program, "-p", task, "--model", model,
            "--system-prompt-file", str(system), "--tools", "", "--strict-mcp-config", "--mcp-config", str(mcp),
            "--allowedTools", allowed, "--permission-mode", "dontAsk", "--restricted", "--setting-sources", "",
            "--disable-slash-commands", "--max-budget-usd", str(budget), "--output-format", "stream-json", "--verbose", *more]


def why(event: dict, limit: dict) -> Paused | None:
    """Does this event of the stream mean that work has to wait?"""
    text = " ".join(c.get("text", "") for c in (event.get("message") or {}).get("content") or [] if isinstance(c, dict))
    text = text or str(event.get("result") or "")
    error, status = str(event.get("error") or ""), event.get("api_error_status")
    if event.get("type") == "result" and not event.get("is_error"):
        return None
    if event.get("type") == "assistant" and not error:
        return None
    if error in ("rate_limit", "billing_error") or status == 429 or re.search(r"usage limit|hit your .*limit|credit balance", text, re.I):
        return Paused("usage_limit", text[:200] or "Claude's usage limit was reached", limit.get("resetsAt"))
    if error in ("authentication_failed", "oauth_org_not_allowed") or status in (401, 403) or re.search(r"not logged in|run /login|OAuth token", text, re.I):
        return Paused("signed_out", "Claude is signed out on this Mac. Sign in again by running: claude")
    if error == "model_not_found" or re.search(r"issue with the selected model|model.{0,40}not (exist|available)", text, re.I):
        return Paused("model", text[:200])
    if error in ("server_error", "overloaded") or (status or 0) >= 500 or re.search(
            r"overloaded|connection (error|refused|closed)|unable to connect|timed? ?out|ENOTFOUND|ECONN|internal server error", text, re.I):
        return Paused("outage", text[:200] or "Claude could not be reached")
    return None


def run(cmd: list, model: str, folder: Path, name: str, watch=None, stall: float = 5400) -> dict:
    """Returns {cost, session, turns, model, result, events}. The stream is kept in <name>.jsonl, errors in <name>.err.
    watch() is called about every second; an exception from it ends the job."""
    empty = folder / "empty"
    empty.mkdir(exist_ok=True)
    out, limit, held = {"model": None, "events": folder / f"{name}.jsonl"}, {}, []
    with open(out["events"], "w") as log, open(folder / f"{name}.err", "w") as err:
        p = subprocess.Popen(cmd, cwd=empty, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, text=True)
        last = [time.monotonic()]

        def read():
            for line in p.stdout:
                last[0] = time.monotonic()
                log.write(line)
                log.flush()
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "rate_limit_event" and (e.get("rate_limit_info") or {}).get("status") == "rejected":
                    limit.update(e["rate_limit_info"])
                answered = (e.get("message") or {}).get("model") if e.get("type") == "assistant" else None
                if answered and answered != "<synthetic>":
                    out["model"] = answered
                    if not answered.startswith(model):
                        held.append(Paused("model", f"{model} was asked for, but {answered} answered"))
                        p.terminate()
                if e.get("type") == "result":
                    u = e.get("usage") or {}
                    out.update(cost=e.get("total_cost_usd"), session=e.get("session_id"), turns=e.get("num_turns"),
                               result=str(e.get("result") or ""), subtype=e.get("subtype"),
                               tokens={"input": u.get("input_tokens"), "output": u.get("output_tokens"),
                                       "cache_read": u.get("cache_read_input_tokens"), "cache_write": u.get("cache_creation_input_tokens")})
                if (reason := why(e, limit)):
                    held.append(reason)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            while p.poll() is None:
                time.sleep(0.2)
                if watch:
                    watch()
                if time.monotonic() - last[0] > stall:   # a render inside a tool call may be silent for long
                    raise Paused("outage", "Claude stopped answering")
        finally:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()
            reader.join(10)
    # A hiccup that Claude recovered from is not a reason to wait: only a job that ended badly is.
    if held and (held[-1].kind == "model" or p.returncode or out.get("subtype") not in ("success", None)):
        held[-1].spent = out
        raise held[-1]
    out["code"] = p.returncode
    return out


def record(got: dict, model: str, ended: str, **more) -> dict:
    """One model call as the database's inference log takes it."""
    t = got.get("tokens") or {}
    return {"model_asked": model, "model_used": got.get("model"), "input_tokens": t.get("input"), "output_tokens": t.get("output"),
            "cache_read_tokens": t.get("cache_read"), "cache_write_tokens": t.get("cache_write"), "cost_usd": got.get("cost"),
            "turns": got.get("turns"), "session_id": got.get("session"), "transcript": str(got["events"]) if got.get("events") else None, "ended": ended, **more}
