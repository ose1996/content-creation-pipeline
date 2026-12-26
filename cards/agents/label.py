"""New B-roll and photos say what they are by themselves: a model looks at the pictures and names each stretch worth using, with its kind and times.

One small Claude run per video, once. Code checks the answer; the day comes from the camera, never from the model.
"""
import json
import os
from pathlib import Path
import sys

from psycopg.types.json import Jsonb

from cards.agents import runner
from cards.creator import pack, profile
from cards.db import server
from cards.media import media
from cards.media.clip import Material

AT_ONCE = 5                                # videos per run of the job, so that a big upload doesn't use up the plan at once
BUDGET = 1.0                               # dollars for one video


def label(con) -> str:
    done, failed = 0, []
    for source, path, sha, seconds, origin in con.execute("""select id, path, content_hash, duration_s, origin from sources
            where kind = 'broll' and labeled_at is null and label_tries < 3 order by label_tries, received_at desc limit %s""", [AT_ONCE]).fetchall():
        name = origin.get("photo") or Path(path).name
        try:                                                     # ADR-0006
            one(con, source, path, sha, float(seconds), origin)
            done += 1
        except runner.Paused:
            raise
        except Exception as e:
            con.execute("select label_failed(%s, %s, %s)", [source, name, str(e)[:300]])
            failed.append(f"{name}: {e}")
    if failed:
        raise ValueError("; ".join(failed))
    return f"{done} labelled"


def one(con, source: int, path: str, sha: str, seconds: float, origin: dict) -> None:
    folder = server.home() / "labels" / str(source)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    media.save(folder / "card.json", {"source": source, "near": [0, seconds], "photo": bool(origin.get("photo")),
                                      "sources": {str(source): {"path": path, "sha256": sha, "origin": origin, "kind": "broll"}}})
    Material(folder).video(source)                               # brings it back from Drive if the Mac copy is gone
    answer = folder / "answer.json"
    if not answer.exists():                                      # ADR-0004
        ask(con, folder, source, seconds, origin)
    if not answer.exists():
        raise ValueError("no answer was given")
    con.execute("select save_labels(%s, %s::jsonb, %s)", [source, json.dumps(rows(con, source, json.loads(answer.read_text()), origin)),
                                                         media.camera_date(sha, path) is not None])


def rows(con, source: int, said: list, origin: dict) -> list:
    """The answer as footage."""
    out = []
    for r in said:
        details = {k: r[k].strip() for k in ("outfit", "others", "question") if (r.get(k) or "").strip()}
        details |= {"photo": True} if origin.get("photo") else {}
        out.append({"kind": r["kind"], "start": r["start"], "end": r["end"], "label": ("PHOTO: " if origin.get("photo") else "") + r["label"].strip(),
                    "view": r.get("view"), "details": details})
    return out


def kinds() -> str:
    """The pack's footage kinds, for the Labeler's instructions (ADR-0009)."""
    lines = ["# Footage kinds"]
    for name, k in pack.load()["kinds"].items():
        lines.append(f"- {name}: {k.get('about', '')}" + (f" Say which view: {', '.join(k['views'])}; a turn starts a new entry." if k.get("views") else ""))
    return "\n".join(lines)


def ask(con, folder: Path, source: int, seconds: float, origin: dict) -> None:
    model, provider = con.execute("select current_model('labeler'), current_provider('labeler')").fetchone()
    system, config = folder / "system.md", folder / "mcp.json"
    skills = profile.skills("labeler")
    system.write_text("\n\n".join([skills[0][2], kinds(), *(s[2] for s in skills[1:])]).replace("{creator}", profile.load()["creator"]))
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "en_US.UTF-8", "PYTHONPATH": str(media.ROOT), "CARDS_HOME": str(server.home()),
           "CARDS_STUDIO": str(media.STUDIO), "WHO": f"labeler source{source}", "VDIR": str(folder), **{k: os.environ[k] for k in ("CARDS_RUN",) if k in os.environ}}
    media.save(config, {"mcpServers": {"clip": {"command": sys.executable, "args": ["-m", "cards.agents.label_tools"], "env": env}}})
    task = (f"This is a photo, stored as a video of {seconds:g} s that doesn't move. Label it." if origin.get("photo")
            else f"A new video of {seconds:.2f} s. Label what is in it.")
    log = lambda got, ended: con.execute("select log_inference(null, %s)", [Jsonb(runner.record(got, model, ended, role="labeler", source=source))])
    try:
        got = runner.run(runner.Job(task, model, system, config, BUDGET, folder, "labeler", keep_session=False, stall=600), provider or "claude_code")
    except runner.Paused as p:
        log(getattr(p, "spent", {}), f"paused: {p.kind}")
        raise
    log(got, got.get("subtype") or "ok")
