"""Runs one agent job through its role's provider and says plainly how it ended (ADR-0013).

Work outside the agent's control (usage limit, signed out, outage, model not available, a full disk) is not a failure: it raises
Paused, and the listener holds everything it affects (ADR-0006). The model that answers must be the one that was asked for.
"""
from dataclasses import dataclass, field
import importlib
from pathlib import Path
from typing import Callable

PROVIDERS = {"claude_code": "cards.agents.providers.claude_code"}


class Paused(Exception):
    def __init__(self, kind: str, reason: str, retry_at: float | None = None):
        super().__init__(reason)
        self.kind, self.reason, self.retry_at = kind, reason, retry_at


@dataclass
class Job:
    task: str
    model: str
    system: Path                     # the role's prompt, skills and notes
    tools: Path                      # the MCP config with the role's own tool server, named "clip"
    budget: float                    # dollars; the provider stops the job beyond it
    folder: Path                     # where the conversation is kept, as <name>.jsonl
    name: str
    env: dict = field(default_factory=dict)          # for the provider's own process
    allowed: str = "mcp__clip"                        # the tools it may use: a whole MCP server, or one tool of it
    denied: list = field(default_factory=list)       # tools of the server that this job may not use
    keep_session: bool = True                         # False: nothing of it is kept by the provider for later
    stall: float = 5400                               # seconds without a word before it counts as an outage
    watch: Callable | None = None                     # called about every second; an exception from it ends the job


def run(job: Job, provider: str = "claude_code") -> dict:
    """{model, cost, tokens: {input, output, cache_read, cache_write}, turns, session, result, subtype, events, code}"""
    if provider not in PROVIDERS:
        raise ValueError(f"No provider called {provider}. Known: {', '.join(PROVIDERS)}")
    return importlib.import_module(PROVIDERS[provider]).run(job) | {"provider": provider}


def record(got: dict, model: str, ended: str, **more) -> dict:
    """One model call as the database's inference log takes it, whatever the provider."""
    t = got.get("tokens") or {}
    return {"model_asked": model, "model_used": got.get("model"), "input_tokens": t.get("input"), "output_tokens": t.get("output"),
            "cache_read_tokens": t.get("cache_read"), "cache_write_tokens": t.get("cache_write"), "cost_usd": got.get("cost"),
            "turns": got.get("turns"), "session_id": got.get("session"), "transcript": str(got["events"]) if got.get("events") else None,
            "ended": ended, "provider": got.get("provider"), **more}
