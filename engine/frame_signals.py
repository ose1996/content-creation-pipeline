"""Local, ephemeral Vision signals for discovery only.

No identification, OCR, or persisted landmarks. Even a clean sample does not
clear privacy or establish who spoke, what was said, or editorial suitability.
"""
from __future__ import annotations

import math


CODES = {
    "visibility": {"face_visible", "face_missing", "people_ambiguous"},
    "framing": {"framed", "small_or_cropped"},
    "focus": {"central_subject", "focus_uncertain"},
    "obstruction": {"landmarks_visible", "possible_obstruction"},
    "privacy": {"possible_text", "privacy_unverified"},
    "speech": {"likely_speaking", "listening_uncertain", "landmarks_uncertain"},
    "role": {"talking_consistent", "exchange_possible", "role_uncertain"},
}


def _aperture(lips):
    """Inner lip height relative to width, projected normal to the widest chord."""
    if lips is None or not 4 <= lips.pointCount() <= 64:
        return None
    points = lips.normalizedPoints()
    if points is None:
        return None
    coords = [tuple(points[i]) for i in range(lips.pointCount())]
    if not all(math.isfinite(x) for point in coords for x in point):
        return None
    a, b = max(((a, b) for a in coords for b in coords), key=lambda pair: math.dist(*pair))
    dx, dy = b[0] - a[0], b[1] - a[1]
    width2 = dx * dx + dy * dy
    if width2 < 0.08**2:
        return None
    projection = [y * dx - x * dy for x, y in coords]
    return (max(projection) - min(projection)) / width2


def _observe(jpeg, vision, data):
    faces = vision.VNDetectFaceLandmarksRequest.alloc().init()
    people = vision.VNDetectHumanRectanglesRequest.alloc().init()
    text = vision.VNDetectTextRectanglesRequest.alloc().init()
    handler = vision.VNImageRequestHandler.alloc().initWithData_options_(
        data.dataWithBytes_length_(jpeg, len(jpeg)), {})
    ok, error = handler.performRequests_error_([faces, people, text], None)
    if not ok or error or any(r.results() is None for r in (faces, people, text)):
        raise ValueError("Vision request failed")
    boxes = faces.results()
    ambiguous = len(boxes) > 1 or len(people.results()) > 1
    possible_text = bool(text.results())
    if ambiguous or len(boxes) != 1:
        return ("people_ambiguous" if ambiguous else "face_missing"), False, False, None, possible_text

    face = boxes[0]
    (x, y), (w, h) = face.boundingBox()
    framed = (face.confidence() >= 0.65 and w >= 0.15 and h >= 0.12
              and min(x, y, 1 - x - w, 1 - y - h) >= 0.02)
    central = framed and abs(x + w / 2 - 0.5) <= 0.23 and 0.25 <= y + h / 2 <= 0.85
    landmarks = face.landmarks()
    gap = None
    if landmarks is not None and landmarks.confidence() >= 0.65:
        eyes = (landmarks.leftEye(), landmarks.rightEye())
        if all(eye is not None and eye.pointCount() >= 3 for eye in eyes):
            gap = _aperture(landmarks.innerLips())
    return "face_visible", framed, central, gap, possible_text


def _sample(frames):
    # At most 32 pairs at the native cadence, distributed from first to last.
    count = min(32, len(frames) // 2)
    starts = {round(i * (len(frames) - 2) / max(count - 1, 1)) for i in range(count)}
    indices = sorted(starts | {i + 1 for i in starts} | {len(frames) - 1})
    try:
        import objc
        import Vision
        from Foundation import NSData
        result = []
        for i in indices:
            with objc.autorelease_pool():
                result.append((i, frames[i][0], *_observe(frames[i][1], Vision, NSData)))
        return result
    except Exception:
        # Don't expose native error text or image data.
        raise ValueError("Local Vision unavailable or analysis failed") from None


def _intervals(intervals):
    for start, end in intervals:
        if not all(type(x) in (int, float) and math.isfinite(x) for x in (start, end)) or not 0 <= start <= end:
            raise ValueError("Invalid timing")


def _supported(start, end, audio, speech):
    # Require simultaneous word and audio coverage inside the same short pair.
    return any(min(end, b, y) - max(start, a, x) >= 0.04
               for a, b in audio if a < end and b > start
               for x, y in speech if x < end and y > start)


def assess(frames, audio, words, role):
    """Return fixed codes. All times use absolute seconds on the original source."""
    if role not in ("talking", "exchange") or not 2 <= len(frames) <= 720:
        raise ValueError("Invalid sample or role")
    try:
        speech = [(w["start"], w["end"]) for w in words]
        _intervals(audio)
        _intervals(speech)
        _intervals((t, t) for t, _ in frames)
        if any(not isinstance(jpeg, bytes) or not jpeg for _, jpeg in frames):
            raise ValueError("Missing JPEG")
        if any(t >= u for (t, _), (u, _) in zip(frames, frames[1:])):
            raise ValueError("Unordered frames")
    except (TypeError, KeyError, OverflowError):
        raise ValueError("Invalid signal data") from None

    samples = _sample(frames)
    visibility = {s[2] for s in samples}
    visible = ("people_ambiguous" if "people_ambiguous" in visibility else
               "face_missing" if "face_missing" in visibility else "face_visible")
    framed = all(s[3] for s in samples)
    central = all(s[4] for s in samples)
    clear = all(s[5] is not None for s in samples)
    text = any(s[6] for s in samples)
    cue, consistency = "landmarks_uncertain", "role_uncertain"
    if visible == "face_visible" and clear and framed and central:
        cue = "listening_uncertain"
        hits, last = 0, -1
        for left, right in zip(samples, samples[1:]):
            i, a, _, _, _, opening, _ = left
            j, b, _, _, _, closing, _ = right
            if (j == i + 1 and i > last and 0.08 <= b - a <= 0.25 and abs(opening - closing) >= 0.08
                    and _supported(a, b, audio, speech)):
                hits += 1
                last = j
        if hits >= 2:
            cue = "likely_speaking"
            consistency = "talking_consistent" if role == "talking" else "exchange_possible"
    return dict(visibility=visible, framing="framed" if framed else "small_or_cropped",
                focus="central_subject" if central else "focus_uncertain",
                obstruction="landmarks_visible" if clear else "possible_obstruction",
                privacy="possible_text" if text else "privacy_unverified",
                speech=cue, role=consistency)
