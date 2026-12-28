"""Everything code does to a clip: saved words, drafts, the finished render and the automatic checks. No AI.

One folder per version, clips/card<id>/v<n>/:
  card.json      what this version may use: its speech model, its videos, the moment, stretches, footage, what it must open on
  d1.mp4 ...     drafts, each with d1.json (the edit) and d1.mp4.wav (its sound)
  final-1.mp4    a finished clip. It is never changed or replaced: the next one gets the next number
  edit.json      the edit behind the newest finished clip
"""
import array
import contextlib
from datetime import date
import difflib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import wave

from cards.creator import pack, profile
from cards.db import server
from cards.media import drive, media
from cards.agents.mcp import note

FPS = 30
MIN_FREE = 15e9
RATE = 48000
VOICE = 0.6                                # sound at this level or above is meant to be heard as speech
REAL_PAUSE = 1.5                           # seconds of quiet that end a thought even without a full stop
JOINS = {"cut": 0, "dissolve": 8, "fade": 15}  # pictures
SUBHEADER = 38                             # characters that fit on one line
ALONE, PAIR = (3.0, 6.0), (4.5, 8.0)       # comparison: seconds each shot stays, and both beside each other
INSET, NEAR_WORDS = (4.0, 7.0), 2.0        # the two side by side inside another clip: seconds they stay, and how long after the words they may come
SHOWN = 4.0                                # seconds that footage a pack asks for stays at least, in one shot, so it can come and go calmly (ADR-0028)
ZOOM = 1.06                                # how much a photo grows while it is shown, so that it never stands still
TALK = 2.0                                 # comparison: seconds they talk to the camera at least before the first shot
SINGLE, HALF = (1080, 1200), (534, 760)    # comparison: pixels of one shot alone, and of each beside the other
SINGLE_AT, HALVES_AT = (0, 440), ((0, 640), (546, 640))   # from the top left. Short.tsx writes the dates above them
FIRST = 15.0                               # seconds that decide whether a stranger stays
SLOW, GAP, OWN_PAUSE = 1.0, 2.0, 3.5       # seconds of silence there: before the first word, made by the edit, their own pause
NODE = Path.home() / ".nvm/versions/node/v22.14.0/bin"


class Material:
    """The videos a version may use, by source number."""

    def __init__(self, folder: Path):
        self.folder, self.card = folder, json.loads((folder / "card.json").read_text())

    def video(self, source) -> dict:
        s = self.card["sources"].get(str(int(source or self.card["source"])))
        if s is None:
            raise ValueError(f"source {source} is not available for this clip")
        if not Path(s["path"]).exists():
            drive.bring_back(s)                                  # the Mac copy was removed (tidy.py); the original is in Drive
        return {**s, "speech": self.speech}

    @property
    def speech(self) -> str:
        """The model this version's words come from. A version keeps the one it was made with, so its captions can be checked again."""
        return self.card.get("speech", media.SMALL)


# ---------------------------------------------------------------- saved words, timed once per video (ADR-0004)

def _name(model: str) -> str:
    return "words" if model == media.SMALL else f"timed-{model}"


def _windows(sha: str, model: str) -> list:
    return sorted((json.loads(f.read_text()) for f in media.store(sha).glob(f"{_name(model)}-*.json")), key=lambda w: w["start"])


def words(video: dict, start: float, end: float) -> dict:
    """Saved words and sound stretches between two times. Only seconds nobody has asked for before are timed."""
    sha, folder, model = video["sha256"], media.store(video["sha256"]), video.get("speech", media.SMALL)
    end = min(end, media.meta(sha, video["path"])["duration"])
    with open(folder / "timing.lock", "w") as lock:             # two agents asking at once: the second reads what the first saved
        fcntl.flock(lock, fcntl.LOCK_EX)
        at = start
        for w in [*_windows(sha, model), {"start": end, "end": end}]:
            if at < end and w["start"] > at + 0.01:
                to = min(w["start"], end)
                sound = folder / f"new-{os.getpid()}.wav"
                try:
                    media.wav(video["path"], at, to - at, sound)
                    media.save(folder / f"{_name(model)}-{at:g}-{to:g}.json",
                               {"start": at, "end": to, "words": media.words(sound, at, model), "sound": media.loud(sound, at)})
                finally:
                    sound.unlink(missing_ok=True)
                note("words timed", video=sha[:8], start=at, end=to)
            at = max(at, w["end"])
        out, heard, at = [], [], float("-inf")
        for w in _windows(sha, model):
            out += [x for x in w["words"] if x[0] >= at]
            heard += [x for x in w["sound"] if x[0] >= at]
            at = max(at, w["end"])
    return {"words": [w for w in out if start - 1 <= w[0] <= end + 1], "sound": [s for s in heard if s[1] >= start - 1 and s[0] <= end + 1]}


# ---------------------------------------------------------------- rendering (ADR-0005)

@contextlib.contextmanager
def render_turn(what: str, folder: Path):
    asked = time.monotonic()
    with open(server.home() / "render.lock", "w") as mine:
        fcntl.flock(mine, fcntl.LOCK_EX)
        old = media.STUDIO / "workspace/.render.lock"            # the old pipeline's lock, kept while its code exists
        owner = server.home() / "render.owner"
        if owner.exists():                                       # we hold ours, so whoever wrote this is dead
            with contextlib.suppress(FileNotFoundError, ValueError, OSError):
                if old.stat().st_ino == int(owner.read_text()):  # and the old lock is provably the one it took
                    old.rmdir()
                    note("cleared a dead render's lock")
            owner.unlink()
        ident = None
        while old.parent.is_dir() and ident is None:
            try:
                old.mkdir()
                ident = old.stat()
                owner.write_text(str(ident.st_ino))
            except FileExistsError:
                time.sleep(2)
        began = time.monotonic()
        try:
            wait = float(os.environ.get("CARDS_DISK_WAIT") or 300)  # a short dip passes by itself
            while shutil.disk_usage(server.home()).free < MIN_FREE:
                if time.monotonic() - began >= wait:
                    (folder / "paused").write_text("disk")
                    raise ValueError("The system is pausing this job because the disk is low. Your work is saved. Stop here.")
                time.sleep(min(5, wait or 1))
            yield
        finally:
            if ident:
                with contextlib.suppress(FileNotFoundError):
                    if os.path.samestat(ident, old.stat()):
                        old.rmdir()
            owner.unlink(missing_ok=True)
            note("render", kind=what, waited=round(began - asked, 1), took=round(time.monotonic() - began, 1))


# ---------------------------------------------------------------- drafts

def span(start, end, longest) -> tuple[float, float]:
    a, b = float(start), float(end)
    if not 0 <= a < b or b - a > longest:
        raise ValueError(f"choose a stretch of up to {longest} seconds, start before end")
    return a, b


def _region(shot: dict, size: dict, shape: tuple = (9, 16)) -> tuple[int, int, int, int]:
    """The part of the source picture that is shown, 9:16 unless it is half of a pair: x, y, width, height."""
    across, down = shape
    w, h, crop = size["width"], size["height"], shot.get("crop")
    if not w:
        raise ValueError("this is a sound recording, it has no picture")
    if crop:
        x, y, cw = int(crop["x"]), int(crop["y"]), int(crop["width"]) // 2 * 2
        ch = cw * down // across // 2 * 2
        if cw < 240 or x < 0 or y < 0 or x + cw > w or y + ch > h:
            raise ValueError(f"the crop must stay inside {w}x{h}, be at least 240 wide, and is {across}:{down} (this one is {cw}x{ch})")
        return x, y, cw, ch
    cw = min(w, h * across // down) // 2 * 2
    ch = min(h, cw * down // across) // 2 * 2
    return (w - cw) // 2, (h - ch) // 2, cw, ch


def _framed(m: Material, shot: dict) -> bool:
    """In a comparison footage from the library stands on a black page, with the day above it. In another clip only the two side by side do."""
    return shot.get("footage") is not None and (is_comparison(m) or bool(m.card.get("inset") and shot.get("beside")))


def is_comparison(m: Material) -> bool:
    return bool((c := pack.comparison()) and m.card.get("type") == c["type"])


def _still(m: Material, shot: dict) -> bool:
    """Is it a photo? Those come into the library as a video that doesn't move."""
    if (m.card["sources"].get(str(shot.get("source") or m.card["source"]), {}).get("origin") or {}).get("photo"):
        return True
    return any((f.get("details") or {}).get("photo") for k in ("opener", "footage") for f in m.card.get(k, []) if f["footage"] == shot.get("footage"))


def _page(m: Material, shot: dict, count: int, encode: list, width: int, height: int, out: Path) -> None:
    """One compared shot running on black, or two beside each other, for this many pictures. In any other clip: one photo that fills the picture."""
    both = [shot, shot["beside"]] if shot.get("beside") else [shot]
    shape, spots = (HALF, HALVES_AT) if len(both) == 2 else (SINGLE, (SINGLE_AT,)) if _framed(m, shot) else ((1080, 1920), ((0, 0),))
    inputs, graph, last = ["-f", "lavfi", "-i", f"color=c=black:s=1080x1920:r={FPS}"], [], "0:v"
    for i, (s, at) in enumerate(zip(both, spots)):
        v = m.video(s.get("source"))
        size = media.meta(v["sha256"], v["path"])
        if float(s["start"]) + (count - 2) / FPS > size["duration"] and not _still(m, s):
            raise ValueError("a compared video ends before its shot does. Choose an earlier start")
        x, y, w, h = _region(s, size, shape)
        # A photo grows to ZOOM inside its own frame, drifting to one side; most of what is lost is at the bottom, so the head stays.
        grow = (f",zoompan=z='1+{ZOOM - 1}*on/{max(count - 1, 1)}':x='(iw-iw/zoom)*{0.25 if len(both) == 2 else 0.75}':y='(ih-ih/zoom)*0.15'"
                f":d=1:s={shape[0]}x{shape[1]}:fps={FPS}") if _still(m, s) else ""
        inputs += ["-ss", s["start"], "-i", v["path"]]
        graph.append(f"[{i + 1}:v]crop={w}:{h}:{x}:{y},scale={shape[0]}:{shape[1]},fps={FPS}{grow},tpad=stop_mode=clone:stop=-1,"   # one that ends early keeps its last picture
                     f"setpts=N/{FPS}/TB[s{i}];[{last}][s{i}]overlay={at[0]}:{at[1]}[p{i}]")
        last = f"p{i}"
    media.ffmpeg(*inputs, "-filter_complex", ";".join(graph) + f";[{last}]scale={width}:{height},format=yuv420p[out]", "-map", "[out]",
                 "-frames:v", count, *encode, out)


def draft(m: Material, shots: list, sound: list, out: Path) -> float:
    """Puts pictures and sound together, without title or captions. Returns the length."""
    if not 1 <= len(shots) <= 20 or not 1 <= len(sound) <= 40:
        raise ValueError("use 1 to 20 shots and 1 to 40 sound pieces")
    plan = []
    for i, s in enumerate(shots):
        a, b = span(s["start"], s["end"], 400)
        v = m.video(s.get("source"))
        size = media.meta(v["sha256"], v["path"])
        if b > size["duration"] + 0.05:
            raise ValueError(f"shot {i + 1} runs past the end of its video ({size['duration']:.1f} s)")
        plan.append({"path": v["path"], "at": a, "seconds": b - a, "duration": size["duration"], "region": None if _framed(m, s) else _region(s, size), "shot": s,
                     "join": JOINS[s.get("join_to_next", "cut")] if i < len(shots) - 1 else 0})
    width, height = (1080, 1920) if any(p["region"] is None or p["region"][2] >= 1000 for p in plan) else (720, 1280)
    for p in plan:
        if p["region"] is None:
            continue
        x, y, w, h = p["region"]
        p["filter"] = f"crop={w}:{h}:{x}:{y},scale={width}:{height}"
    total = sum(round(p["seconds"] * FPS) for p in plan) / FPS
    encode = ["-an", "-r", FPS, "-c:v", "libx264", "-preset", "ultrafast", "-crf", 12, "-pix_fmt", "yuv420p"]
    work = Path(f"{out}.work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        parts = []
        for i, p in enumerate(plan):                             # a photo is made to move first, with some to spare for a join
            if p["region"] is not None and _still(m, p["shot"]):
                _page(m, p["shot"], round(p["seconds"] * FPS) + max(JOINS.values()) + 1, encode, width, height, work / f"photo{i}.mp4")
                p.update(path=work / f"photo{i}.mp4", at=0, filter="null", duration=p["seconds"] + (max(JOINS.values()) + 1) / FPS)
            elif p["region"] is None and (p["join"] or i and plan[i - 1]["join"]):          # so is a black page that fades
                spare = p["join"] + 2 if p["join"] else 0
                _page(m, p["shot"], round(p["seconds"] * FPS) + spare, encode, width, height, work / f"page{i}.mp4")
                p.update(path=work / f"page{i}.mp4", at=0, filter="null", duration=p["seconds"] + spare / FPS, region=(0, 0, width, height))
        for i, p in enumerate(plan):
            lead = plan[i - 1]["join"] if i else 0               # the join before it already showed these pictures
            count = round(p["seconds"] * FPS) - lead
            if count < 5:
                raise ValueError(f"shot {i + 1} is too short")
            if p["region"] is None:
                _page(m, p["shot"], count, encode, width, height, work / f"{i}.mp4")
                parts.append(work / f"{i}.mp4")
                continue
            media.ffmpeg("-ss", p["at"] + lead / FPS, "-i", p["path"], "-vf", p["filter"], "-frames:v", count, *encode, work / f"{i}.mp4")
            parts.append(work / f"{i}.mp4")
            if n := p["join"]:
                after = plan[i + 1]                              # the outgoing shot runs on underneath, the next one shows through it
                if p["at"] + p["seconds"] > p["duration"] - 1 / FPS:
                    raise ValueError(f"shot {i + 1} ends where its video ends, so there is nothing to join with. End it earlier")
                each = f"fps={FPS},format=yuv420p,tpad=stop_mode=clone:stop={n},trim=end_frame={n},setpts=N/{FPS}/TB"
                media.ffmpeg("-ss", p["at"] + p["seconds"], "-i", p["path"], "-ss", after["at"], "-i", after["path"], "-filter_complex",
                             f"[0:v]{p['filter']},{each}[a];[1:v]{after['filter']},{each}[b];[a][b]blend=all_expr='A+(B-A)*(T*{FPS}+1)/{n + 1}'[out]",
                             "-map", "[out]", "-frames:v", n, *encode, work / f"j{i}.mp4")
                parts.append(work / f"j{i}.mp4")
        (work / "list").write_text("".join(f"file '{p}'\n" for p in parts))
        _mix(m, sound, total, work, Path(f"{out}.wav"))
        media.ffmpeg("-f", "concat", "-safe", 0, "-i", work / "list", "-i", f"{out}.wav", "-r", FPS, "-c:v", "libx264", "-preset",
                     "veryfast", "-crf", 18, "-pix_fmt", "yuv420p", "-color_range", "tv", "-c:a", "aac", "-ac", 2, "-b:a", "160k",
                     "-movflags", "+faststart", work / "out.mp4")
        (work / "out.mp4").replace(out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return total


def _mix(m: Material, sound: list, total: float, work: Path, out: Path) -> None:
    mix = [0.0] * int(total * RATE)
    for i, s in enumerate(sound):
        a, b = span(s["start"], s["end"], 400)
        level, at = max(0, min(1, float(s.get("level", 1)))), int(float(s["at"]) * RATE)
        if not 0 <= at < len(mix):
            raise ValueError(f"sound piece {i + 1} starts outside the clip ({total:.2f} s)")
        media.wav(m.video(s.get("source"))["path"], a, b - a, work / "piece.wav", RATE)
        x = media.pcm(work / "piece.wav")
        n, soft = min(len(x), len(mix) - at), int((0.03 if level >= VOICE else 0.25) * RATE)
        for k in range(n):
            mix[at + k] += x[k] * level * min(1, (k + 1) / soft, (n - k) / soft)
    data = array.array("h", (max(-32767, min(32767, int(v))) for v in mix))
    with wave.open(str(out), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(data.tobytes())


# ---------------------------------------------------------------- what is said in an edit, from the saved words

def speech(sound: list) -> list:
    """The voice pieces as [source, start, end, at], joined where the recording simply carries on."""
    out = []
    for s in sorted((s for s in sound if float(s.get("level", 1)) >= VOICE), key=lambda s: s["at"]):
        a, b, at = float(s["start"]), float(s["end"]), float(s["at"])
        if out and out[-1][0] == s.get("source") and abs(a - out[-1][2]) < 0.06 and abs(at - (out[-1][3] + out[-1][2] - out[-1][1])) < 0.06:
            out[-1][2] = b
        else:
            out.append([s.get("source"), a, b, at])
    return out


def planned(m: Material, sound: list, total: float) -> list:
    """The words this edit should contain, at their times in the clip."""
    out = []
    for source, a, b, at in speech(sound):
        b = min(b, a + total - at)
        out += [[round(at + w[0] - a, 2), round(min(at + w[1] - a, at + b - a), 2), w[2], w[3]]
                for w in words(m.video(source), a, b)["words"] if a - 0.05 <= w[0] < b - 0.05]
    return out


# Pixels from the top of a 1920 frame. The apps draw over the top 288 (the phone's clock, tabs, search) and, lower down, over the right side: there
# Short.tsx keeps the words 160 from the edge. Google's safe area for vertical video, read 2026-12-26. Below the title come the captions.
TITLE_TOP, TITLE_AREA = 330, (290, 900)
PAUSE = 0.25                                    # seconds of quiet that let a finished thought end before "but", "and" or "so"
TURNS, HANGING = {"but", "and", "so"}, set("a an and are as at because but by for from i if in into is like my of on or so than that the then this to was "
                                           "were when where which while who with you your".split())
ENDS = re.compile(r"[.?!][\"')]*$")


def _sentence_ends(video: dict, last: list, after: list) -> bool:
    """Is there a sentence end between these two neighbouring words? The word times sometimes come without any punctuation, so
    the stored transcript is asked too."""
    if ENDS.search(last[2]):
        return True
    f = media.store(video["sha256"]) / "transcript.json"
    said = [(x[0], w) for x in (json.loads(f.read_text()) if f.exists() else []) if x[1] > last[0] - 10 and x[0] < last[0] + 10
            for w in x[2].split()]
    same = [(abs(t - last[0]), w) for (t, w), (_, then) in zip(said, said[1:]) if (_plain(w), _plain(then)) == (_plain(last[2]), _plain(after[2]))]
    return bool(same) and bool(ENDS.search(min(same)[1]))


def cut_faults(m: Material, sound: list, total: float, turns: list | None = None) -> list[dict]:
    """Cuts that land inside a word or partway through a sentence: [{at, why}]. A cut at a real pause before "but", "and" or "so" is
    fine if the thought is complete; code can't judge that beyond the last word, so those are added to turns for the Editor to look at."""
    out = []
    for source, a, b, at in speech(sound):
        b = min(b, a + total - at)
        near = words(m.video(source), max(0, a - 8), b + 8)
        every, loud = near["words"], near["sound"]
        inside = [w for w in every if a - 0.05 <= w[0] < b - 0.05]
        if not inside:
            continue
        first, last = every.index(inside[0]), every.index(inside[-1])
        before, after = every[first - 1] if first else None, every[last + 1] if last + 1 < len(every) else None
        quiet = max((min(y[0], b + 3) - x[1] for x, y in zip(loud, loud[1:]) if x[1] <= b + 0.05 and y[0] >= b - 0.05), default=0)
        end = round(at + b - a, 2)
        if after and quiet < REAL_PAUSE and after[0] - b < 1.2 and not _sentence_ends(m.video(source), inside[-1], after):
            if quiet >= PAUSE and _plain(after[2]) in TURNS and _plain(inside[-1][2]) not in HANGING:
                if turns is not None:
                    turns.append({"at": end, "after": _text(inside[-6:]), "next": _text(every[last + 1:last + 6])})
            else:
                out.append({"at": end, "why": f'the sentence is cut off after "{_text(inside[-5:])}"; the voice goes on with "{_text(every[last + 1:last + 6])}"'})
        if before and inside[0][0] - before[0] < 0.8 and not _sentence_ends(m.video(source), before, inside[0]):
            out.append({"at": round(at, 2), "why": f'it starts partway through a sentence, at "{_text(inside[:5])}"; just before it: "{_text(every[max(0, first - 4):first])}"'})
        if any(s < b - 0.08 and e > b + 0.08 for s, e in loud) and b - inside[-1][0] < 0.3:
            out.append({"at": end, "why": f'the last word, "{inside[-1][2]}", is clipped'})
    return out


def _text(some: list) -> str:
    return " ".join(w[2] for w in some)


# ---------------------------------------------------------------- the finished clip

def corrected(plan: list, fixes: list) -> list:
    """The captions: the planned words with the Editor's corrections of misheard ones."""
    out = [list(w) for w in plan]
    for f in fixes:
        same = [w for w in out if abs(w[0] - float(f["at"])) < 1.5 and _plain(w[2]) == _plain(f["heard"])]
        if not same:
            raise ValueError(f'there is no caption word "{f["heard"]}" near {f["at"]} s')
        w = min(same, key=lambda w: abs(w[0] - float(f["at"])))
        w[2], w[3] = f["correct"], 1
    return [w for w in out if w[2].strip()]


def _plain(word: str) -> str:
    return re.sub(r"[^a-z0-9]", "", word.lower())


def _remotion(what: str, public: Path, props: dict, out: Path, *more) -> None:
    media.save(public / "props.json", props)
    p = subprocess.run([str(NODE / "npx"), "remotion", what, "src/index.ts", "Short", str(out), f"--props={public / 'props.json'}",
                        f"--public-dir={public}", "--timeout=120000", "--log=error", *more], cwd=media.ROOT / "render",
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, env={**os.environ, "PATH": f"{NODE}:/usr/bin:/bin:/usr/sbin:/sbin"})
    if p.returncode or not out.exists():
        raise ValueError(f"the renderer failed: {(p.stderr or p.stdout)[-400:]}")


def from_live(m: Material, sound: list) -> bool:
    """The voice comes from a live, and the profile has rules for that."""
    return "live" in {m.video(s[0]).get("kind") for s in speech(sound)} and bool(profile.load()["live"])


def question_faults(m: Material, sound: list, subheader: str) -> list[str]:
    """Only a clip that answers a viewer says so, and it always does."""
    line = profile.load()["live"].get("question", "")
    if not line:
        return []
    says, asked = _plain(subheader) == _plain(line), bool(m.card.get("question")) and from_live(m, sound)
    if asked and not says:
        return [f'a viewer asked this, so the subheader is "{line}"']
    return ["no viewer question is known for this clip, so the subheader can't say it answers one"] if says and not asked else []


def title_look(draft_file: Path, title: str, subheader: str, top: float, at: float, total: float, out: Path, dates=()) -> None:
    """One picture of a draft with its title, subheader and any date on, to place it before the slow render."""
    public = Path(f"{out}.public")
    public.mkdir()
    try:
        os.link(draft_file, public / "clip.mp4")
        _remotion("still", public, {"durationInSeconds": total, "theme": {"titleTop": top}, "hook": {"src": "clip.mp4", "end": total, "title": title, "subtitle": subheader, "dates": list(dates)},
                                    "shots": [], "words": []}, out, f"--frame={int(at * 30)}", "--image-format=jpeg")
    finally:
        shutil.rmtree(public, ignore_errors=True)


def title_times(m: Material, edit: dict) -> tuple[float, float]:
    """When title and subheader come and go. With an opener that isn't a choice: they come in with it, from the first frame unless
    their face leads, and stay until the fade after it is done."""
    face, opener = opener_shots(m, edit["shots"])
    if opener and len(face + opener) < len(edit["shots"]):
        pictures = [sum(round((s["end"] - s["start"]) * FPS) for s in some) for some in (face, face + opener)]
        return pictures[0] / FPS, (pictures[1] + JOINS["fade"]) / FPS
    if is_comparison(m) and (dates := date_labels(m, edit["shots"])):              # then the compared shots have the screen to themselves
        return 0, dates[0]["from"]
    return 0, min(float(edit["title_seconds"]), edit["duration"])


def finish(m: Material, draft_file: Path, edit: dict, out: Path) -> str:
    """Draws title, subheader and captions with the renderer, then transcribes the result once. Returns its SHA-256."""
    total = edit["duration"]
    captions = corrected(planned(m, edit["sound"], total), edit["caption_fixes"])
    title_starts, title_ends = title_times(m, edit)
    dates = date_labels(m, edit["shots"])
    public = Path(f"{out}.public")
    shutil.rmtree(public, ignore_errors=True)
    public.mkdir()
    part = out.with_suffix(".part.mp4")
    try:
        os.link(draft_file, public / "clip.mp4")
        os.link(f"{draft_file}.wav", public / "voice.wav")
        _remotion("render", public, {
            "durationInSeconds": total, "theme": {"titleTop": edit.get("title_top", TITLE_TOP)}, "voice": "voice.wav",
            "hook": {"src": "clip.mp4", "end": title_ends, "titleFrom": title_starts, "title": edit["title"], "subtitle": edit["subheader"], "dates": dates},
            "shots": [{"src": "clip.mp4", "at": title_ends, "startFrom": title_ends}] if title_ends < total - 0.1 else [],
            "words": [{"w": w[2], "start": w[0], "end": w[1]} for w in captions]}, part, "--concurrency=4", "--crf=20", "--color-space=bt709")
        sound = public / "heard.wav"
        media.wav(part, 0, total, sound)
        sha = media.sha256(part)
        media.save(Path(f"{out}.words.json"), {"sha256": sha, "duration": total, "words": media.words(sound, model=m.speech), "sound": media.loud(sound),
                                               "captions": captions, "caption_fixes": edit["caption_fixes"], "dates": dates,
                                               "titles": {"title": edit["title"], "subheader": edit["subheader"], "from": title_starts, "until": title_ends}})
        part.replace(out)
        note("finished clip transcribed", sha=sha[:8])
        return sha
    finally:
        part.unlink(missing_ok=True)
        shutil.rmtree(public, ignore_errors=True)


def heard(out: Path) -> dict:
    """The finished clip's one transcript. Refused if the file is not the one it was made from."""
    j = json.loads(Path(f"{out}.words.json").read_text())
    if j["sha256"] != media.sha256(out):
        raise ValueError("the clip changed after it was transcribed")
    return j


def used(m: Material, edit: dict) -> list:
    """The stretches of video and voice in an edit, for the use history."""
    main = m.card["source"]
    return ([{"source": int(s.get("source") or main), "footage": s.get("footage"), "start_s": s["start"], "end_s": s["end"], "how": "picture"}
             for x in edit["shots"] for s in (x, *([{**x["beside"], "end": x["beside"]["start"] + x["end"] - x["start"]}] if x.get("beside") else []))]
            + [{"source": int(source or main), "start_s": a, "end_s": b, "how": "voice"} for source, a, b, _ in speech(edit["sound"])])


def opener_shots(m: Material, shots: list) -> tuple[list, list]:
    """The shot of their face that may lead for a moment, and the shots after it that show the opener footage."""
    ours = {f["footage"] for f in m.card.get("opener", [])}
    shows = [s.get("footage") in ours for s in shots]
    face_first = (pack.opener() or {}).get("face_first", 2.0)
    lead = 1 if shows[:2] == [False, True] and shots[0]["end"] - shots[0]["start"] <= face_first + 0.05 else 0
    end = next((i for i in range(lead, len(shots)) if not shows[i]), len(shots))
    return (shots[:lead], shots[lead:end]) if end > lead else ([], [])


def opener_faults(m: Material, shots: list) -> list[str]:
    o = pack.opener() or {}
    kind, face_first, (least, most) = o.get("kind", "opener"), o.get("face_first", 2.0), o.get("seconds", (2.5, 6.0))
    face, opener = opener_shots(m, shots)
    if not opener:
        return [f"it should open on the {kind} footage: first, or after at most {face_first:g} s of their face"] if m.card.get("must_open") else []
    if len(face + opener) == len(shots):
        return []
    out, seconds = [], sum(s["end"] - s["start"] for s in opener)
    if not least - 0.05 <= seconds <= most + 0.05:
        out.append(f"the opener is {seconds:.1f} s; it lasts {least} to {most} s")
    if any(s.get("join_to_next") != "fade" for s in [*face, opener[-1]]):
        out.append("an opener always fades, in from their face and out into the next shot: join_to_next must be fade")
    return out


# ---------------------------------------------------------------- the comparison (ADR-0009)

def timeline(shots: list) -> list[tuple[int, int]]:
    """First and last picture of each shot in the clip. A join comes after the shot's last picture and takes the next one's first ones."""
    out, at = [], 0
    for s in shots:
        n = round((s["end"] - s["start"]) * FPS)
        out.append((at, at + n))
        at += n
    return out


def _library(m: Material, shot: dict) -> dict | None:
    return next((f for f in m.card.get("footage", []) if f["footage"] == shot.get("footage")), None) if shot.get("footage") is not None else None


def filmed_on(m: Material, shot: dict) -> date | None:
    """The day a library shot was filmed: the one the admin confirmed, else the camera's own. Never a guess from the file."""
    f = _library(m, shot)
    if not f:
        return None
    v = m.video(f["source"])
    day = (f.get("details") or {}).get("filmed_on") or media.camera_date(v["sha256"], v["path"])
    return date.fromisoformat(day) if day else None


def size(f: dict | None) -> str:
    """The measurements the admin confirmed for the day this footage was filmed, in the pack's order. Nothing without the needed
    ones: never a number from another day."""
    d, shown = (f or {}).get("details") or {}, []
    for x in (pack.comparison() or {}).get("measurements", []):
        if (v := d.get(x["name"])) is None:
            if x.get("needed"):
                return ""
            continue
        shown.append(f"{float(v):g} {x['unit']}" if isinstance(v, (int, float)) else str(v))
    return " · ".join(shown)


def date_labels(m: Material, shots: list) -> list[dict]:
    """What the renderer writes above each compared shot: [{text, size, from, to}], with a side when two stand beside each other."""
    out = []
    for s, (a, b) in zip(shots, timeline(shots)):
        if not _framed(m, s):
            continue
        for side, x in (("left", s), ("right", s["beside"])) if s.get("beside") else (("", s),):
            if (day := filmed_on(m, x)):
                out.append({"text": f"{day:%b} {day.day}, {day.year}", "size": size(_library(m, x)), **({"side": side} if side else {}), "from": a / FPS, "to": b / FPS,
                            **({"fade": JOINS["fade"] / FPS} if not is_comparison(m) else {})})
    return out


def _apart(m: Material, old: dict, new: dict) -> list[str]:
    """Why these two shots can't be compared: not the same view, a photo as the newer one, an unknown day, or too close in time."""
    least_days, out, days = pack.comparison().get("days", 0), [], {}
    a, b = _library(m, old), _library(m, new)
    if (a["kind"], a.get("view")) != (b["kind"], b.get("view")):
        out.append("both show the same kind of footage, from the same side")
    if _still(m, new):
        out.append("the newer one is a video, not a photo")
    for s in (old, new):
        days[s["footage"]] = filmed_on(m, s)
        if not days[s["footage"]]:
            out.append(f"nobody knows when footage {s['footage']} was filmed: the camera wrote no date in it. Say you are stuck and ask the admin for "
                       f"the day; the admin saves it with: cards filmed {s['footage']} YYYY-MM-DD")
    if all(days.values()) and not days[old["footage"]] < days[new["footage"]]:
        out.append("the older one comes first")
    elif b["kind"] in pack.kinds_that_are("latest") and (b.get("filmed_on") or "") < (last := max(
            f.get("filmed_on") or "" for f in m.card["footage"] if (f["kind"], f.get("view")) == (b["kind"], b.get("view")) and not (f.get("details") or {}).get("photo"))):
        out.append(f"the newer one is their latest from that side, filmed {last}")
    elif all(days.values()) and (days[new["footage"]] - days[old["footage"]]).days < least_days:
        out.append(f"they are {(days[new['footage']] - days[old['footage']]).days} days apart, and the older one is from {least_days} days or more before. "
                   "If the library has none, say you are stuck and ask the admin for an older one")
    return out


def _when_said(m: Material, sound: list, total: float, found: re.Pattern) -> list[tuple[float, str]]:
    """When the words a pack names are said in this edit: [(second, the words)]."""
    said, text, starts = planned(m, sound, total), "", []
    for w in said:
        starts.append(len(text))
        text += w[2] + " "
    return [(said[max(i for i, x in enumerate(starts) if x <= f.start())][0], f[0]) for f in found.finditer(text)]


def _fades(shots: list, i: int) -> bool:
    """Does this shot fade in and out? Where the clip itself starts or ends there is nothing to fade with."""
    return all(s.get("join_to_next") == "fade" for s in shots[max(0, i - 1):i + 1] if s is not shots[-1])


def how_to_show(want: dict) -> str:
    latest, varied = (" and ".join(k for k in want["kinds"] if k in pack.kinds_that_are(x)) for x in ("latest", "varied"))
    return (f"Show {' and '.join(want['kinds'])} footage from the library with it, each for {SHOWN:g} s or more in one shot, over the words it goes with. "
            + (f"The {latest} is always their latest. " if latest else "") + (f"For {varied}, take one that was used least, so each clip shows another one. " if varied else "")
            + "It fades in and fades out (join_to_next fade, also on the shot before it), and never feels rushed. The voice carries on, and their face still leads.")


def wanted(m: Material) -> list[dict]:
    """What the clip has to show: what its words ask for, and what the Editor decided in its plan adds to the point (ADR-0031, ADR-0033)."""
    f = m.folder / "opening.json"
    found = json.loads(f.read_text()).get("about") or {} if f.exists() else {}
    return [*(m.card.get("show") or []), *({**x, "kinds": adds} for x in m.card.get("judge") or [] if (adds := (found.get(x["plan"]) or {}).get("adds")))]


def show_faults(m: Material, shots: list, sound: list) -> list[str]:
    """A clip that says or does what the pack names also shows the footage that goes with it (ADR-0026, ADR-0027)."""
    out, total = [], timeline(shots)[-1][1] / FPS
    for want in wanted(m):
        why = f"this clip is about {want['about']}"
        if want.get("words"):
            if not (named := _when_said(m, sound, total, re.compile(want["words"], re.I))):
                continue                                          # those words were cut
            why = f'at {named[0][0]:.1f} s they say "{named[0][1]}"'
        for kind in want["kinds"]:
            ours = {f["footage"] for f in m.card.get("footage", []) if f["kind"] == kind}
            if (pack.opener() or {}).get("kind") == kind:
                ours |= {f["footage"] for f in m.card.get("opener", [])}
            shown = [i for i, s in enumerate(shots) if {s.get("footage"), (s.get("beside") or {}).get("footage")} & ours]
            if ours and not shown:
                out.append(f"{why}: also show {kind} footage from the library, for {SHOWN:g} s or more")
            for i in shown:
                if shots[i]["end"] - shots[i]["start"] < SHOWN - 0.05:
                    out.append(f"the {kind} footage in shot {i + 1} is rushed: let it stay {SHOWN:g} s or more")
                if not _fades(shots, i):
                    out.append(f"the {kind} footage in shot {i + 1} comes and goes softly: join_to_next is fade on it and on the shot before it")
    return list(dict.fromkeys(out))


def inset_faults(m: Material, shots: list, sound: list) -> list[str]:
    """In any other clip the two stand side by side while the words the pack names are said, and only then (ADR-0026)."""
    kind, pairs = pack.comparison()["kind"], [i for i, s in enumerate(shots) if s.get("beside")]
    times = timeline(shots)
    named = _when_said(m, sound, times[-1][1] / FPS, pack.inset()["found"])
    chosen = {f["footage"] for f in m.card.get("footage", []) if f["kind"] == kind and not f.get("for_this")}
    out = [f"the {kind} footage is only for the two side by side"] if not any(kind in x["kinds"] for x in wanted(m)) and any(s.get("footage") in chosen and not s.get("beside") for s in shots) else []
    if not named:
        return out + (["the two side by side belong to words this edit doesn't have"] if pairs else [])
    at, words_said = named[0]
    if len(pairs) != 1:
        return out + [f'at {at:.1f} s they say "{words_said}": show an older and a recent {kind} shot side by side there, once']
    i, s = pairs[0], shots[pairs[0]]
    if not _library(m, s) or not _library(m, s["beside"]) or {_library(m, s)["kind"], _library(m, s["beside"])["kind"]} != {kind}:
        return out + [f"both are {kind} footage from the library"]
    a, b = (x / FPS for x in times[i])
    if not any(a <= t + NEAR_WORDS and b >= t + 0.5 for t, _ in named):
        out.append(f'the two side by side are on screen when they say "{words_said}", at {at:.1f} s')
    if not INSET[0] - 0.05 <= s["end"] - s["start"] <= INSET[1] + 0.05:
        out.append(f"side by side for {s['end'] - s['start']:.1f} s, it is {INSET[0]:g} to {INSET[1]:g} s")
    if not _fades(shots, i):
        out.append("the two side by side come and go softly: join_to_next is fade on them and on the shot before them")
    return out + _apart(m, s, s["beside"])


def comparison_faults(m: Material, shots: list, sound: list) -> list[str]:
    """One point: they talk to the camera, the older shot, the newer one, then both beside each other. Nothing else."""
    if not is_comparison(m) and m.card.get("inset") and pack.inset():
        return inset_faults(m, shots, sound)
    if not is_comparison(m):
        return ["only a comparison puts two videos beside each other"] if any(s.get("beside") for s in shots) else []
    talk, poses = shots[:-3], shots[-3:]
    if (len(poses) < 3 or not all(_library(m, s) for s in poses) or any(s.get("footage") is not None for s in talk)
            or [bool(s.get("beside")) for s in poses] != [False, False, True] or not _library(m, poses[2]["beside"])):
        return ["the pictures are: the creator talking, the older shot, the newer one, then both (the older one with the newer under beside). Nothing else"]
    out = []
    if sum(s["end"] - s["start"] for s in talk) < TALK - 0.05:
        out.append(f"they talk to the camera for {TALK:g} s or more before the first compared shot")
    if not planned(m, sound, timeline(shots)[-1][1] / FPS):
        out.append("two silent poses are not a clip: their voice runs through all of it")
    if any(s.get("join_to_next", "cut") != "cut" for s in shots[len(talk) - 1:-1]):
        out.append("each compared shot comes in with a plain cut")
    for s, (least, most), name in zip(poses, (ALONE, ALONE, PAIR), ("the older shot", "the newer shot", "both")):
        if not least - 0.05 <= s["end"] - s["start"] <= most + 0.05:
            out.append(f"{name}: {s['end'] - s['start']:.1f} s, it is {least:g} to {most:g} s")
    old, new, both = poses
    if (old["footage"], new["footage"]) != (both["footage"], both["beside"]["footage"]):
        out.append("the last picture shows the same two again: the older one on the left, the newer one under beside")
    return out + _apart(m, old, new)


MONTH_DAY = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?!\d)", re.I)


def measured(text: str) -> list[tuple[str, str, float]]:
    """Each measurement written with one of its units: (as written, name, number)."""
    out = []
    for x in (pack.comparison() or {}).get("measurements", []):
        units = "|".join(re.escape(u) for u in sorted(x.get("say") or [x["unit"]], key=len, reverse=True))
        out += [(w[0], x["name"], float(w[1])) for w in re.finditer(rf"(?<![\w.])(\d+(?:\.\d+)?)\s*-?\s*(?:{units})(?!\w)", text, re.I)]
    return out


def comparison_text_faults(m: Material, shots: list, written: str) -> list[str]:
    """Days and measurements in a written line that are not the real ones."""
    if not is_comparison(m):
        return []
    shots = [x for s in shots for x in (s, s.get("beside")) if x]
    days = {d for s in shots if (d := filmed_on(m, s))}
    known = {(f"{d:%b}".lower(), d.day) for d in days}
    confirmed = {(k, float(v)) for s in shots if (f := _library(m, s)) for k, v in (f.get("details") or {}).items() if isinstance(v, (int, float))}
    return ([f'"{x[0]}" is not a day these shots were filmed' for x in MONTH_DAY.finditer(written) if (x[1].lower(), int(x[2])) not in known]
            + [f'nobody confirmed "{w}" for these shots' for w, name, v in measured(written) if (name, v) not in confirmed])


# ---------------------------------------------------------------- the first 15 seconds

def opening_faults(m: Material, shots: list, sound: list, sets: list, total: float) -> list[dict]:
    """A slow start or a long silence in the first 15 seconds: [{at, why}]. A set that is shown holds attention by itself; a
    silent pose doesn't."""
    main, times = m.card["source"], timeline(shots)
    said, held = planned(m, sound, total), []
    for x in sets:
        for s, (a, _) in zip(shots, times):
            if int(s.get("source") or main) == int(x.get("source") or main) and s["start"] <= x["start"] + 0.05 and s["end"] >= x["end"] - 0.05:
                held.append((a / FPS + x["start"] - s["start"], a / FPS + x["end"] - s["start"]))
    pieces = [(at, at + b - a) for _, a, b, at in speech(sound)]
    out, quiet = [], 0.0
    for start, end in [*((w[0], w[1]) for w in said), (total, total)]:
        if quiet >= min(FIRST, total):
            break
        alone = [(quiet, start)]                                  # the silence that nothing on screen carries
        for a, b in held:
            alone = [p for x, y in alone for p in ((x, min(y, a)), (max(x, b), y)) if p[1] > p[0]]
        own = any(a <= quiet and start <= b for a, b in pieces)
        limit = SLOW if quiet == 0 else OWN_PAUSE if own else GAP
        if start < total or not said or total - quiet > OWN_PAUSE:
            for a, b in alone:
                if b - a > limit and a < FIRST:
                    out.append({"at": round(a, 2), "why": f"nobody talks and no set is shown for {b - a:.1f} s"
                                + (", so it starts slowly" if a == 0 else "")})
        quiet = max(quiet, end)
    return out


def heard_at(said: list, line: str) -> float | None:
    """When a line starts among the planned words."""
    want, have = [x for w in line.split() if (x := _plain(w))][:6], [_plain(w[2]) for w in said]
    if not want:
        return None
    score, i = max(((sum(a == b for a, b in zip(want, have[i:])) / len(want), -i) for i in range(len(have))), default=(0, 0))
    return said[-i][0] if score >= 0.6 else None


# ---------------------------------------------------------------- restricted topics (ADR-0009)

def topic_talk(m: Material, sound: list, total: float) -> list[dict]:
    """Words of a restricted topic in the voice that come from anywhere it may be talked about: [{at, word, topic}]. The admin can allow a
    topic for a card by answering a question about it."""
    out, allowed = [], set(m.card.get("topics_allowed") or [])
    for t in pack.topics():
        if t["name"] in allowed:
            continue
        free = {x["source"] for x in m.card.get("topics_free") or [] if x["topic"] == t["name"]}
        over = [f for f in m.card.get("footage", []) if f["kind"] in t.get("kinds", [])]
        for source, a, b, at in speech(sound):
            number = int(source or m.card["source"])
            if number in free or t.get("voiceover") and m.card["sources"][str(number)].get("kind") == "voiceover":
                continue
            for w in words(m.video(source), a, b)["words"]:
                if (a - 0.05 <= w[0] < min(b, a + total - at) - 0.05 and t["found"].search(w[2])
                        and not any(f["source"] == number and f["start_s"] <= w[0] <= f["end_s"] for f in over)):
                    out.append({"at": round(at + w[0] - a, 2), "word": w[2], "topic": t["name"]})
    return out


def facts_faults(m: Material, spoken: str, written: str, facts: list) -> list[str]:
    """What is missing from the list of facts the admin confirms, for each topic that wants one."""
    out = []
    for t in pack.topics():
        if not t.get("facts"):
            continue
        mine = (pack.topic_of(m.card.get("type", "")) or {}).get("name") == t["name"]
        if not mine and not t["found"].search(f"{spoken} {written}") and not facts:
            continue
        if not facts:
            out.append(f"{t['name']} is in this clip, so list {t['facts']} in facts")
            continue

        def named(text, t=t):
            return {re.sub(r"(?<=..)s$", "", _plain(x[0])) for r in (t["found"], t["counted"]) if r for x in r.finditer(text)} - set(t.get("plain", []))
        listed = named(" ".join(f["fact"] for f in facts))
        out += [f'facts leaves out "{x}"' for x in sorted(named(f"{spoken} {written}") - listed)]
    return out


# ---------------------------------------------------------------- the automatic checks

def really_heard(plan: list, words: list) -> list:
    """The finished file's words without what the speech model makes up where nobody speaks: over gym noise it says one phrase again and
    again. Only words away from all planned speech go, and only as part of a phrase that comes back there at least three times."""
    away = [i for i, w in enumerate(words) if not any(p[0] - 0.5 <= w[0] <= p[1] + 0.1 for p in plan)]
    said, size, where = [_plain(words[i][2]) for i in away], 5, {}
    for k in range(len(said) - size + 1):
        where.setdefault(tuple(said[k:k + size]), []).append(k)
    made_up = {away[k + j] for starts in where.values() if len(starts) >= 3 for k in starts for j in range(size)}
    return [w for i, w in enumerate(words) if i not in made_up]


def plan_sha(edit: dict) -> str:
    """What the edit plan says beyond its frames: shots, sound and the sets it shows whole. The checks read the sets, so a set listed
    by mistake can be fixed without changing the video, and that still counts as a change."""
    plan = {k: edit.get(k, []) for k in ("shots", "sound", "sets")}
    return hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def checks(m: Material, out: Path, edit: dict, copy: dict, sha: str) -> dict:
    j, about, results = heard(out), media.about(out), {}
    total = j["duration"]

    def check(name, ok, detail=""):
        results[name] = {"ok": bool(ok), "detail": detail}

    check("opens", *media.plays(out))
    video = (re.search(r"Video: (.*)", about) or ["", ""])[1]
    check("format", "h264" in video and "yuv420p" in video and "(pc" not in video and "1080x1920" in video and "Audio: aac" in about, video[:90])
    check("audio_present", any(b - a > 0.2 for a, b in j["sound"]))
    length = media.shape(out)["duration"]
    check("lengths_match", abs(length - total) < 0.15, f"{length:.2f} s, planned {total:.2f}")
    check("motion", len({_picture(out, total * (i + 0.5) / 8) for i in range(8)}) == 8, "eight moments compared")
    check("hash", j["sha256"] == sha)

    plan = corrected(planned(m, edit["sound"], total), j["caption_fixes"])
    heard_words = really_heard(plan, j["words"])
    want, got = [_plain(x) for w in plan for x in w[2].split()], [_plain(w[2]) for w in heard_words]
    if plan:
        same = difflib.SequenceMatcher(None, want, got, False).ratio()
        check("planned_words", same >= 0.75, f"{same:.0%} of the planned words heard again in the finished file")
        check("last_word", want[-1] in got[-3:] and total - plan[-1][0] >= 0.6,
              f'planned "{plan[-1][2]}", heard "{_text(heard_words[-3:])}", the clip ends {total - plan[-1][0]:.1f} s after it starts')
    else:
        check("planned_words", True, "no speech planned")
        check("last_word", True, "no speech planned")
    faults = cut_faults(m, edit["sound"], total)
    check("whole_sentences", not faults, "; ".join(f"{f['at']} s: {f['why']}" for f in faults))
    check("captions", [w[:3] for w in j["captions"]] == [w[:3] for w in plan], f"{len(plan)} words, {len(j['caption_fixes'])} corrected by the Editor")

    main = m.card["source"]
    broken = [x for x in edit.get("sets", []) if not any(
        int(s.get("source") or main) == int(x.get("source") or main) and s["start"] <= x["start"] + 0.05 and s["end"] >= x["end"] - 0.05
        for s in edit["shots"])]
    check("set_unbroken", not broken, "; ".join(f"the set {x['start']} to {x['end']} is not inside one shot" for x in broken))
    wrong = opener_faults(m, edit["shots"]) + show_faults(m, edit["shots"], edit["sound"])
    check("opener_fade", not wrong, "; ".join(wrong))
    shown, (starts, until) = j.get("titles") or {}, title_times(m, edit)
    check("titles", (shown.get("title") or "").strip() and (shown.get("subheader") or "").strip() and shown.get("from", 0) <= starts + 0.01
          and shown["until"] >= until - 0.01,
          f"title and subheader on from {shown.get('from', 0):.2f} to {shown.get('until', 0):.2f} s, needed from {starts:.2f} to {until:.2f}")
    wrong = question_faults(m, edit["sound"], shown.get("subheader") or "")
    check("live", not wrong, "; ".join(wrong))
    wrong = comparison_faults(m, edit["shots"], edit["sound"]) + comparison_text_faults(m, edit["shots"], " ".join(
        [shown.get("title") or "", shown.get("subheader") or "", *(f"{c['title']} {c['caption']}" for c in copy.values())]))
    labels = date_labels(m, edit["shots"])
    if j.get("dates", []) != labels:
        wrong.append("the days or measurements on screen are not the ones known for these shots")
    check("dates", not wrong, "; ".join(wrong) or ", ".join(f"{d['text']} {d['size']} from {d['from']:.2f} to {d['to']:.2f} s" for d in labels))
    slow = opening_faults(m, edit["shots"], edit["sound"], edit.get("sets", []), total)
    check("opening", not slow, "; ".join(f"{f['at']} s: {f['why']}" for f in slow))
    talk = topic_talk(m, edit["sound"], total)
    check("topics", not talk, "talk about a restricted topic from where it may not come: " + ", ".join(f"{f['at']} s {f['word']} ({f['topic']})" for f in talk)
          if talk else "")
    wrong = profile.copy_faults(copy)
    check("copy_rules", not wrong, "; ".join(wrong))
    return {"video_sha256": sha, "checks": results, "flagged_words": [{"at": w[0], "word": w[2]} for w in j["captions"] if w[3] < 0.4]}


def _picture(video: Path, at: float) -> str:
    probe = Path(f"{video}.probe-{os.getpid()}.jpg")
    try:
        media.ffmpeg("-ss", at, "-i", video, "-frames:v", 1, "-vf", "scale=32:56", probe)
        return hashlib.md5(probe.read_bytes()).hexdigest()
    finally:
        probe.unlink(missing_ok=True)
