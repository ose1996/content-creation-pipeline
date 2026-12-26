"""Several moments of a video on one picture, for an agent to look at. Uses only what macOS has."""
import base64
from pathlib import Path
import struct
import subprocess
import tempfile

from cards.media.media import ffmpeg

ACROSS = 8


def _rows(path: Path) -> tuple[int, list[bytes]]:
    """Width and rows (top first, three bytes per pixel) of a picture."""
    bmp = path.with_suffix(".bmp")
    subprocess.run(["/usr/bin/sips", "-s", "format", "bmp", str(path), "--out", str(bmp)], capture_output=True, check=True)
    data = bmp.read_bytes()
    start, = struct.unpack_from("<I", data, 10)
    w, h = struct.unpack_from("<ii", data, 18)
    size = struct.unpack_from("<H", data, 28)[0] // 8
    stride = (w * size + 3) // 4 * 4
    rows = []
    for y in range(abs(h)):
        row = data[start + y * stride:start + y * stride + w * size]
        rows.append(b"".join(row[i:i + 3] for i in range(0, len(row), 4)) if size == 4 else row)
    return w, rows[::-1] if h > 0 else rows


def sheet(video, times: list, width=190) -> dict:
    if not 1 <= len(times) <= 24:
        raise ValueError("ask for 1 to 24 times")
    with tempfile.TemporaryDirectory() as tmp:
        pictures = []
        for i, t in enumerate(times):
            f = Path(tmp) / f"{i:02d}.jpg"
            ffmpeg("-ss", float(t), "-i", video, "-frames:v", 1, "-vf", f"scale={width}:-2", f)
            if not f.exists():
                raise ValueError(f"there is no picture at {t} s")
            pictures.append(_rows(f))
        w, h = pictures[0][0], min(len(p[1]) for p in pictures)
        body = []
        for i in range(0, len(pictures), ACROSS):
            line = pictures[i:i + ACROSS]
            blank = b"\x30" * (w * 3 * (ACROSS - len(line)))
            body += [b"".join(p[1][y] for p in line) + blank for y in range(h)] + [b"\0" * (w * 3 * ACROSS)]
        pad = b"\0" * (-w * 3 * ACROSS % 4)
        data = b"".join(row + pad for row in reversed(body))
        bmp, jpg = Path(tmp) / "sheet.bmp", Path(tmp) / "sheet.jpg"
        bmp.write_bytes(b"BM" + struct.pack("<IHHI", 54 + len(data), 0, 0, 54)
                        + struct.pack("<IiiHHIIiiII", 40, w * ACROSS, len(body), 1, 24, 0, len(data), 0, 0, 0, 0) + data)
        subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "75", str(bmp), "--out", str(jpg)],
                       capture_output=True, check=True)
        return {"image": base64.b64encode(jpg.read_bytes()).decode(),
                "text": "left to right, top to bottom: " + ", ".join(f"{float(t):.1f}" for t in times)}
