"""A stand-in for every agent. It does what $CARDS_HOME/fake.json says, one entry per run of a role:
{"editor": ["crash", "punch"]}. The last entry repeats. Without an entry a role punches.

punch  do the job through the cards CLI, like a real agent     crash    exit with an error before punching
hang   ignore a polite stop, with a child that does too        nothing  exit cleanly without punching
late   do the job, then crash                                  none     (Producer) say nothing is worth posting
limit    stop for a usage limit, as cards/agent.py does         detach   start a helper that leaves, then do the job
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

HOME = Path(os.environ["CARDS_HOME"])
CLI = Path(__file__).resolve().parents[1] / "bin/cards"
COPY = {"youtube": {"title": "t", "caption": "c", "hashtags": []}}


def cards(*args) -> dict:
    return json.loads(subprocess.run([CLI, *map(str, args)], check=True, capture_output=True, text=True).stdout)


def mode(role: str) -> str:
    with open(HOME / "fake.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        f = HOME / "fake.json"
        plan = json.loads(f.read_text()) if f.exists() else {}
        steps = plan.get(role) or ["punch"]
        if len(steps) > 1:
            plan[role] = steps[1:]
            f.write_text(json.dumps(plan))
        return steps[0]


def work(role: str) -> None:
    j = cards("job")
    card, version, step = j["job"]["card"], j["job"]["version"], j["job"]["step"]
    if role == "producer" and card is None:
        for i in (1, 2):
            cards("pick", "--label", f"Clip {i}", "--start", i, "--end", i + 1, "--point", "p", "--why", "w",
                  "--type", "live_moment", "--plan", '{"hook": "h", "stay": "s"}')
        return
    if role == "producer":
        cards("decide", card, "drop", "Not worth another try")
        return
    video = hashlib.sha256(f"{card} {version}".encode()).hexdigest()
    names = ("opens", "format", "audio_present", "lengths_match", "motion", "last_word", "hash", "captions", "copy_rules",
             "whole_sentences", "planned_words", "set_unbroken", "opener_fade", "titles", "topics",
          "live", "dates", "opening")
    proof = {"editor": {"clip_path": "/tmp/c.mp4", "video_sha256": video, "edit_sha256": video, "duration_s": 1, "summary": "s", "copy": COPY,
                        "used": [{"source": (j["source"] or {}).get("id"), "start_s": 1, "end_s": 2, "how": "voice"}]},
             "checks": {"video_sha256": video, "checks": {n: {"ok": True} for n in names}, "flagged_words": []},
             "critic": {"scores": dict.fromkeys(("opens_strong", "one_point", "fits_brief", "captions", "ends_cleanly", "copy_matches"), 4)}}[role]
    cards("punch", card, version, step, "pass", "--proof", json.dumps(proof), "--reason", "good")


def main() -> None:
    role = sys.argv[1]
    m = mode(role)
    print(role, m, flush=True)
    if m == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # the child inherits this
        child = subprocess.Popen(["/bin/sleep", "300"])
        (HOME / "hung").write_text(f"{os.getpid()} {child.pid}")
        time.sleep(300)
    if m == "limit":
        Path(os.environ["CARDS_REPORT"]).write_text(json.dumps({"paused": {"kind": "usage_limit", "reason": "Out of usage", "retry_at": None}}))
        sys.exit(75)
    if m == "detach":  # one of ours carries the tag; Apple's sleep hides it and is only known from the record
        for helper in ([sys.executable, "-c", "import time; time.sleep(300)"], ["/bin/sleep", "300"]):
            p = subprocess.Popen(helper, start_new_session=True)
            with open(HOME / "detached", "a") as f:
                f.write(f"{p.pid} ")
        time.sleep(3)
    if m in ("punch", "late", "detach"):
        work(role)
    if m == "none":
        cards("done", "Nothing makes one complete point")
    if m in ("crash", "late"):
        sys.exit(3)


main()
