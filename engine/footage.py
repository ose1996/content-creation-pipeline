"""Offline review of one analyzed recording. No watchers, credentials or service clients."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import html
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import autoedit
import moment_index
import review_packet

ROOT = Path(__file__).resolve().parents[1]


def proof_font():
    return Path(os.environ.get("FOOTAGE_FONT", "/System/Library/Fonts/Supplemental/Arial.ttf")).resolve()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def key(value):
    return hashlib.sha256(encode(value)).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


@contextmanager
def render_lock(workspace):
    workspace.mkdir(parents=True, exist_ok=True)
    lock = workspace / ".render.lock"
    lock.mkdir()
    identity = lock.stat()
    try:
        yield
    finally:
        if lock.exists() and os.path.samestat(identity, lock.stat()):
            lock.rmdir()


class Store:
    """One owned private directory per live. One writer. Never overwrite a disputed artifact."""

    def __init__(self, folder, limit):
        self.folder = folder
        self.limit = limit
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or folder.stat().st_uid != os.getuid() or folder.stat().st_mode & 0o077:
            raise PermissionError("Use an owner-only directory (0700)")
        if any(p.is_symlink() or not p.is_file() for p in folder.iterdir()):
            raise ValueError("Unexpected entry in private storage")

    def remaining(self):
        return self.limit - sum(p.stat().st_size for p in self.folder.iterdir())

    def put(self, name, data):
        dest = self.folder / name
        if dest.exists() and dest.read_bytes() == data:
            return
        if len(data) > self.remaining():
            raise ValueError("Storage limit reached before writing " + name)
        with tempfile.NamedTemporaryFile(dir=self.folder, delete=False) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name, dest)

    def media(self, source, plan, tools, *, source_hash, font_hash=None, proof=False):
        spec = {k: plan.get(k) for k in ("ranges", "audio", "captions", "overlays")}
        stem = ("proof-" if proof else "clip-") + key([spec, tools])
        path = self.folder / (stem + ".mp4")
        receipt = self.folder / (stem + ".json")
        if receipt.exists():
            digest = read(receipt)["sha256"]
            if not path.exists() or autoedit.file_sha256(path) != digest:
                raise ValueError("Missing or changed media. Reconcile " + stem)
        else:
            if path.exists():
                raise ValueError("Unconfirmed media. Reconcile " + stem)
            with render_lock(ROOT / "workspace"), tempfile.TemporaryDirectory() as tmp:
                before = source.stat()
                encode_clip(source, spec, path, self.remaining() - 128, Path(tmp), font_hash)
                expected = sum(b - a for a, b in spec["ranges"])
                if proof:
                    problems = autoedit.qa_video(path, expected)
                    if problems:
                        raise ValueError("Private proof failed checks: " + ", ".join(problems))
                else:
                    duration = autoedit.stream_seconds(path, "v")
                    if duration is None or abs(expected-duration) > 0.25:
                        raise ValueError("Preview length mismatch. Reconcile " + stem)
                digest = autoedit.file_sha256(path)
                # Never certify bytes from a different input under the original key.
                if autoedit.file_sha256(source) != source_hash or source.stat().st_ctime_ns != before.st_ctime_ns:
                    raise ValueError("Recording changed during encode. Reconcile " + stem)
                if proof and font_hash and autoedit.file_sha256(proof_font()) != font_hash:
                    raise ValueError("Font changed during encode. Reconcile " + stem)
                self.put(receipt.name, encode({"sha256": digest}))
        return {"file": path.name, "sha256": digest}


def encode_clip(source, spec, path, budget, tmp, font_hash):
    """Only numeric boundaries enter the graph. Text is literal and read from private files."""
    if budget <= 0:
        raise ValueError("No storage available for media")
    graph, streams = [], []
    for i, (a, b) in enumerate(spec["ranges"]):
        bounds = f"start={float(a):.9f}:end={float(b):.9f}"
        graph.append(f"[0:v:0]trim={bounds},setpts=PTS-STARTPTS[v{i}]")
        if spec["audio"] == "mute":
            graph.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={b-a:.9f}[a{i}]")
        else:
            graph.append(f"[0:a:0]atrim={bounds},asetpts=PTS-STARTPTS[a{i}]")
        streams.append(f"[v{i}][a{i}]")
    graph.append("".join(streams) + f"concat=n={len(streams)}:v=1:a=1[joined][audio]")
    filters = ["fps=30"]
    if spec["overlays"] or spec["captions"]:
        font_bytes = proof_font().read_bytes()
        if hashlib.sha256(font_bytes).hexdigest() != font_hash:
            raise ValueError("Font changed before proof generation")
        (tmp / "font.ttf").write_bytes(font_bytes)
    for lane, y in (("overlays", "0.12*h"), ("captions", "0.8*h")):
        for j, item in enumerate(spec[lane] or []):
            name = f"{lane}{j}.txt"
            (tmp / name).write_text(item["text"], encoding="utf-8")
            start, end = float(item["start"]), float(item["end"])
            filters.append(f"drawtext=fontfile=font.ttf:textfile={name}:expansion=none:fontsize=h/28:fontcolor=white:"
                           f"box=1:boxcolor=black@0.7:x=(w-text_w)/2:y={y}:"
                           f"enable='gte(t,{start})*lt(t,{end})'")
    graph.append("[joined]" + ",".join(filters) + "[picture]")
    args = [autoedit.FFMPEG, "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-i", source.resolve(),
            "-filter_complex", ";".join(graph), "-map", "[picture]", "-map", "[audio]", "-map_metadata", "-1",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "frag_keyframe+empty_moov+negative_cts_offsets",
            "-f", "mp4", "pipe:1"]
    with path.open("xb") as out, subprocess.Popen(args, cwd=tmp, stdout=subprocess.PIPE) as proc:
        try:
            while chunk := proc.stdout.read(65536):
                budget -= len(chunk)
                if budget < 0:
                    raise ValueError("Storage limit reached. Reconcile partial " + path.name)
                out.write(chunk)
        except BaseException:
            proc.kill()
            raise
        if proc.wait() or not out.tell():
            raise ValueError("Could not produce bounded footage. Reconcile " + path.name)
        out.flush()
        os.fsync(out.fileno())


def page(state):
    """Static local playback. No remote content, scripts or tracking."""
    esc = html.escape
    parts = ['<!doctype html><meta charset="utf-8"><title>Private edit review</title>',
             '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; media-src \'self\' file:; '
             'style-src \'unsafe-inline\'">',
             '<style>body{font:17px system-ui;max-width:760px;margin:auto;padding:2rem;color:#172b31}'
             'article{border-top:2px solid #007365;margin-top:2em}video{max-height:26rem;width:100%;'
             'background:#172b31}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px}'
             'summary{cursor:pointer;padding:12px 0}h1,h2{letter-spacing:-.03em}</style>',
             f'<h1>{esc(state["sid"])} · Private edit review</h1>',
             f'<p>{len(state["options"])} of 3 options · {state["shortfall"]} missing. '
             'Local simulation only. No publishing permission.</p>']

    def detail(value):
        return "<pre>" + esc(json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False)) + "</pre>"

    parts += ['<details><summary>Review metrics</summary>', detail(state['metrics']), '</details>']
    for option in state["options"]:
        row, plan = option["candidate"], option["plan"]
        parts += [f'<article><h2>{esc(row["purpose"].title())} · {esc(row["id"])} · v{option["version"]}</h2>',
                  f'<p>{esc(row["title"])} · Source {row["start"]}–{row["end"]} s</p>',
                  f'<video controls preload="none" src="{esc(row["preview"])}"></video>',
                  '<h3>Proposed cut</h3>', detail(plan), '<h3>Changes since last review</h3>',
                  detail(option["changes"]) if option["changes"] else '<p>No earlier changes.</p>',
                  '<details><summary>Evidence, transcript and checks</summary>', detail(row),
                  detail(option["checks"]), '</details>']
        if option["issues"]:
            parts += ['<strong>Needs review</strong>', detail(option["issues"])]
        else:
            parts += [f'<p>Private proof only · Approve v{option["version"]} · {esc(option["code"])}</p>',
                      detail({"digest": option["digest"], "posted_at": option["posted_at"]})]
        proof = state["proofs"].get(option["digest"])
        if proof:
            parts.append(f'<h3>Checked proof</h3><video controls src="{esc(proof["file"])}"></video>')
        parts.append('</article>')
    parts += ['<h2>Recording index</h2>']
    for row in state["rows"]:
        label = "Banked" if row["banked"] else "Ready" if row["ready"] else "Review"
        clip = state["clips"].get(row["id"])
        player = f'<video controls preload="none" src="{esc(clip["file"])}"></video>' if clip else ""
        parts += [f'<details><summary>{label} · {esc(str(row["id"]))} · {esc(row["title"])}</summary>',
                  player, detail(row), '</details>']
    return "\n".join(parts).encode()


def run(bundle, source, folder, approvals=None):
    """The source and bundle are explicit synthetic inputs, never a pipeline or queue."""
    if bundle.get("offline_review") is not True or bundle.get("access") != "private":
        raise PermissionError("Requires opt-in and restricted local access")
    if type(bundle["max_bytes"]) is not int or bundle["max_bytes"] <= 0:
        raise ValueError("Set a positive storage limit")
    if not source.is_file() or source.suffix.lower() not in (".mp4", ".mov", ".m4v"):
        raise ValueError("Expected a local recording")
    store = Store(folder, bundle["max_bytes"])
    with (folder / ".writer").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return assemble(bundle, source, store, approvals or {})


def assemble(bundle, source, store, approvals):
    started = datetime.now(timezone.utc)
    folder = store.folder
    live, manifest = bundle["live"], bundle["manifest"]
    saved = folder / "packet.json"
    old = read(saved) if saved.exists() else {}
    if old and (old["sid"] != live["sid"] or old["reviewer"] != bundle["reviewer"]):
        raise ValueError("Different live or reviewer in this directory")
    if old and old["source_hash"] != bundle["source_hash"]:
        raise ValueError("Use a new private folder for changed recording bytes")
    if approvals and (not old or not (folder / "review.html").exists()
                      or (folder / "review.html").read_bytes() != page(old)):
        raise ValueError("Review display missing or changed")
    sha = autoedit.file_sha256(source)
    if sha != bundle["source_hash"]:
        raise ValueError("Source changed. Refresh the recording evidence")
    font = proof_font()
    font_hash = autoedit.file_sha256(font) if font.is_file() else None
    if not font_hash and any(p and (p.get("captions") or p.get("overlays")) for p in bundle.get("plans", {}).values()):
        raise ValueError("Set FOOTAGE_FONT to a local font before reviewing text")
    tools = key([sha, font_hash, *(autoedit.file_sha256(Path(p)) for p in (
        __file__, autoedit.FFMPEG, autoedit.__file__, review_packet.__file__, review_packet.script.__file__))])
    uses = bundle.get("uses", [])
    index_id = key([sha, live, manifest, uses, autoedit.file_sha256(Path(moment_index.__file__)),
                    autoedit.file_sha256(Path(moment_index.highlights.__file__))])
    rows = old["rows"] if old.get("index_id") == index_id else moment_index.build(live, manifest, uses, sha)
    chosen = moment_index.select(rows)
    if approvals.keys() - {row["id"] for row in chosen}:
        raise ValueError("Approval refers to an absent option")
    checks, proofs = old.get("checks", {}).copy(), old.get("proofs", {}).copy()
    history = old.get("latest", {}).copy()
    options = []
    clips = {}
    for item in rows:
        if not item["ready"]:
            continue
        clips[item["id"]] = store.media(source, {"ranges": [[item["start"], item["end"]]],
                                       "audio": "mute" if manifest.get("has_audio") is False else "source"}, tools, source_hash=sha)
    for item in chosen:
        cid = item["id"]
        preview = clips[cid]
        row = dict(item, tools=tools, preview_hash=preview["sha256"], preview=preview["file"])
        plan = bundle.get("plans", {}).get(cid)
        if manifest.get("has_audio") is False and plan is not None and plan.get("audio") != "mute":
            raise ValueError("Silent input requires explicit mute")
        prior = history.get(cid)
        current = review_packet.prepare(row, plan, prior, checks)
        if cid in approvals:
            if not prior or not any(p == prior for p in old["options"]):
                raise ValueError("Review this option first")
            frozen = review_packet.authorize(prior, row, plan, approvals[cid], bundle["reviewer"], checks)
            proofs[current["digest"]] = store.media(
                source, frozen, tools, source_hash=sha, font_hash=font_hash, proof=True)
        elif current["digest"] in proofs:
            proof = proofs[current["digest"]]
            if autoedit.file_sha256(folder / proof["file"]) != proof["sha256"]:
                raise ValueError("Proof changed. Reconcile before review")
        history[cid] = current
        options.append(current)
    if autoedit.file_sha256(source) != sha:
        raise ValueError("Recording changed during processing")
    metrics = dict(usable_candidates=len(options),
                   first_review_seconds=old.get("metrics", {}).get("first_review_seconds"),
                   revisions={cid: option["version"] - 1 for cid, option in history.items()},
                   owner_minutes=bundle.get("owner_minutes"))
    if options and metrics["first_review_seconds"] is None:
        metrics["first_review_seconds"] = (datetime.now(timezone.utc) - started).total_seconds()
    state = dict(metrics=metrics, sid=live["sid"], source_hash=sha, reviewer=bundle["reviewer"], index_id=index_id, rows=rows,
                 clips=clips, checks=checks, options=options, latest=history, proofs=proofs, shortfall=3-len(chosen))
    data, display = encode(state), page(state)
    if store.remaining() < 0:
        raise ValueError("Storage already exceeds configured capacity")
    if not saved.exists() or saved.read_bytes() != data:
        if len(data) + len(display) > store.remaining():
            raise ValueError("Packet exceeds storage limit")
        store.put("packet.json", data)
    store.put("review.html", display)
    if saved.read_bytes() != data or (folder / "review.html").read_bytes() != display:
        raise ValueError("Packet readback failed")
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--approvals", type=Path)
    parser.add_argument("--search")
    args = parser.parse_args()
    if args.search is not None:
        state = read(args.folder / "packet.json")
        rows = [dict(row, preview=state["clips"].get(row["id"])) for row in state["rows"]]
        print(json.dumps(moment_index.search(rows, args.search), ensure_ascii=False, indent=2))
    else:
        if not args.source or not args.bundle:
            parser.error("Provide --bundle and --source")
        run(read(args.bundle), args.source, args.folder, read(args.approvals) if args.approvals else None)
        print(args.folder / "review.html")


if __name__ == "__main__":
    main()
