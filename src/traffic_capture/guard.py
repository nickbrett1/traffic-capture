"""Camera-position guard: template-match two locked landmarks on the full frame.

The recorder already holds every full 4K frame in memory before the ffmpeg
road-band crop. The guard uses that frame (downscaled to the guard size,
1920x1080) to check that two fixed landmarks have not moved. Landmarks are
locked in Stage 0 in full-frame 3840x2160 coordinates:

    R2 (3183, 1497)   L1 (1091, 1481)

Both sit below the crop band (rows 940-1480), which is why the guard needs the
full frame. Coordinates here are converted to the guard frame (x0.5 for the
1920x1080 downscale).

No OpenCV: a small template patch around each landmark is matched inside a
search window around its expected position using FFT normalised
cross-correlation (numpy) on Sobel edge maps (so lighting changes do not move
the score), and Pillow decodes/encodes the JPEGs.
"""

from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

# Stage 0 locked landmarks in full-frame 3840x2160 coordinates. Both sit well
# below the road band (which ends at row 1480 at 4K) so the 160x160 template
# around them never overlaps moving traffic; the y sits at 960 (1080p) so the template
# stays inside the frame when the camera shifts slightly.
FULL_FRAME_SIZE = (3840, 2160)
LANDMARKS_4K = {
    "R2": (2400.0, 1920.0),
    "L1": (1160.0, 1920.0),
}

# Matching geometry in guard-frame (1920x1080) pixels: a 160x160 template
# around each landmark, searched +/-60 px (i.e. +/-120 px at 4K).
TEMPLATE_HALF = 80
SEARCH_RADIUS = 60
# Threshold on edge-map NCC. Calibrated on real frames: unrelated/noise patches
# score ~0.04 at the best offset in the search window, while the fixed
# structures at the landmarks score 0.95-0.99 across an hour of light change.
# 0.6 separates the two with plenty of headroom for dusk/dawn.
MIN_SCORE = 0.6


def landmarks_for(width: int, height: int) -> dict[str, tuple[float, float]]:
    """Landmarks in guard-frame coordinates for a `width` x `height` frame."""
    sx = width / FULL_FRAME_SIZE[0]
    sy = height / FULL_FRAME_SIZE[1]
    return {name: (x * sx, y * sy) for name, (x, y) in LANDMARKS_4K.items()}


def decode_image(data: bytes, width: int, height: int) -> Image.Image:
    """Decode a JPEG into an RGB PIL image scaled to the guard frame size."""
    img = Image.open(io.BytesIO(data))
    img = img.convert("RGB")
    if img.size != (width, height):
        img = img.resize((width, height), Image.BILINEAR)
    return img


def to_gray(img: Image.Image) -> np.ndarray:
    return np.asarray(img.convert("L"), dtype=np.float64)


def _blur(a: np.ndarray) -> np.ndarray:
    """Small 3x3 binomial blur to suppress sensor/JPEG noise before edges."""
    p = np.pad(a, 1, mode="edge")
    v = (p[:-2, :] + 2.0 * p[1:-1, :] + p[2:, :]) / 4.0
    return (v[:, :-2] + 2.0 * v[:, 1:-1] + v[:, 2:]) / 4.0


def edge_map(gray: np.ndarray) -> np.ndarray:
    """Sobel gradient magnitude: lighting-invariant structure for matching.

    Matching on luminance breaks when the light changes (dawn vs midday,
    headlights, glare). Edges stay in the same place, so the template match
    runs on this map instead of raw gray values.
    """
    b = _blur(gray)
    p = np.pad(b, 1, mode="edge")
    gx = (
        (p[:-2, 2:] - p[:-2, :-2])
        + 2.0 * (p[1:-1, 2:] - p[1:-1, :-2])
        + (p[2:, 2:] - p[2:, :-2])
    )
    gy = (
        (p[2:, :-2] - p[:-2, :-2])
        + 2.0 * (p[2:, 1:-1] - p[:-2, 1:-1])
        + (p[2:, 2:] - p[:-2, 2:])
    )
    return np.hypot(gx, gy)


def _integral(a: np.ndarray) -> np.ndarray:
    return np.pad(a, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)


def _match_one(
    ref: np.ndarray,
    frame: np.ndarray,
    cx: float,
    cy: float,
    template_half: int,
    search_radius: int,
) -> dict:
    """NCC template match of the reference patch at (cx, cy) in `frame`."""
    h, w = ref.shape
    icx, icy = int(round(cx)), int(round(cy))
    th = min(template_half, icx, icy, w - icx, h - icy)
    if th <= 4:
        return {"matched": False, "score": 0.0, "dx": 0, "dy": 0}
    y0, y1 = icy - th, icy + th
    x0, x1 = icx - th, icx + th
    tmpl = ref[y0:y1, x0:x1]
    tmpl0 = tmpl - tmpl.mean()
    tmpl_energy = float(np.sum(tmpl0 * tmpl0))
    if tmpl_energy <= 1e-6:
        return {"matched": False, "score": 0.0, "dx": 0, "dy": 0}

    # Search region centred on the expected position, clipped to the frame.
    sy0, sy1 = max(0, y0 - search_radius), min(h, y1 + search_radius)
    sx0, sx1 = max(0, x0 - search_radius), min(w, x1 + search_radius)
    region = frame[sy0:sy1, sx0:sx1]
    rh, rw = region.shape
    if rh < 2 * th or rw < 2 * th:
        return {"matched": False, "score": 0.0, "dx": 0, "dy": 0}

    # Circular cross-correlation via FFT; the valid (non-wrapping) outputs are
    # rows 0..rh-2th, cols 0..rw-2th.
    tpad = np.zeros_like(region)
    tpad[: 2 * th, : 2 * th] = tmpl0
    corr = np.fft.irfft2(
        np.fft.rfft2(region) * np.conj(np.fft.rfft2(tpad)), s=region.shape
    )
    vh, vw = rh - 2 * th + 1, rw - 2 * th + 1
    corr = corr[:vh, :vw]

    # Per-window mean and variance from integral images, for NCC.
    ii = _integral(region)
    ii2 = _integral(region * region)
    n = float((2 * th) ** 2)

    def window(i: np.ndarray) -> np.ndarray:
        return i[2 * th : 2 * th + vh, 2 * th : 2 * th + vw] - i[:vh, 2 * th : 2 * th + vw] - i[2 * th : 2 * th + vh, :vw] + i[:vh, :vw]

    s1 = window(ii)
    s2 = window(ii2)
    var = np.maximum(s2 - (s1 * s1) / n, 0.0)
    denom = np.sqrt(var * tmpl_energy)
    denom[denom < 1e-6] = 1e-6
    ncc = corr / denom

    idx = int(np.argmax(ncc))
    by, bx = divmod(idx, vw)
    score = float(ncc[by, bx])
    # Best match position in frame coordinates, relative to the template centre.
    # The patch top-left in the frame is (sx0 + bx, sy0 + by); the template's
    # top-left was (x0, y0).
    dx = (sx0 + bx) - x0
    dy = (sy0 + by) - y0
    return {
        "matched": score >= MIN_SCORE,
        "score": round(score, 4),
        "dx": int(dx),
        "dy": int(dy),
        "drift_px": round(math.hypot(dx, dy), 2),
        "x": icx + int(dx),
        "y": icy + int(dy),
    }


def check_frame(
    ref_gray: np.ndarray,
    frame_gray: np.ndarray,
    width: int,
    height: int,
    tolerance_px: float,
    template_half: int = TEMPLATE_HALF,
    search_radius: int = SEARCH_RADIUS,
) -> dict:
    """Compare `frame_gray` against `ref_gray` and classify the camera state.

    Both frames are converted to edge maps (Sobel gradient magnitude) before
    matching, so a change in lighting does not move the template score.

    Returns {"state": "ok"|"moved"|"unmatched", "drift_px": float|None,
             "landmark": str|None, "landmarks": {...}}.
    Drift is the Euclidean pixel offset of the worst-matched landmark, in
    guard-frame (1920x1080) pixels.
    """
    ref_edges = edge_map(ref_gray)
    frame_edges = edge_map(frame_gray)
    per = {}
    for name, (cx, cy) in landmarks_for(width, height).items():
        per[name] = _match_one(
            ref_edges, frame_edges, cx, cy, template_half, search_radius
        )

    matched = [m for m in per.values() if m["matched"]]
    unmatched = [name for name, m in per.items() if not m["matched"]]
    if matched:
        worst = max(matched, key=lambda m: m["drift_px"])
        drift = float(worst["drift_px"])
        worst_name = max(
            (name for name, m in per.items() if m["matched"]),
            key=lambda name: per[name]["drift_px"],
        )
    else:
        drift = None
        worst_name = None

    if unmatched:
        state = "unmatched"
    elif drift is not None and drift > tolerance_px:
        state = "moved"
    else:
        state = "ok"

    return {
        "state": state,
        "drift_px": drift,
        "landmark": worst_name,
        "landmarks": per,
    }


def save_jpeg(img: Image.Image, path: Path, quality: int = 85) -> int:
    """Atomically write `img` as JPEG to `path`; returns bytes written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    img.convert("RGB").save(tmp, "JPEG", quality=quality)
    tmp.replace(path)
    return path.stat().st_size


def write_evidence(
    ref_img: Image.Image, cur_img: Image.Image, path: Path, note: str = ""
) -> int:
    """Write a labelled side-by-side reference | current evidence still."""
    w, h = cur_img.size
    band = 36
    canvas = Image.new("RGB", (w * 2, h + band), (11, 18, 32))
    canvas.paste(ref_img.convert("RGB"), (0, band))
    canvas.paste(cur_img.convert("RGB"), (w, band))
    draw = ImageDraw.Draw(canvas)
    draw.text((10, 10), "baseline (camera where it should be)", fill=(226, 232, 240))
    draw.text((w + 10, 10), f"current check {note}".strip(), fill=(226, 232, 240))
    return save_jpeg(canvas, path, quality=80)
