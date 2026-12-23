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
cross-correlation (numpy) of the signed image gradients (gx, gy). Signed
gradients keep the edge *direction*, so the correlation peak is sharp in both
axes (the old gradient-magnitude map gave broad ridges along smooth edges,
where slight lighting/sensor changes could slide the peak tens of pixels).
NCC on gradients is invariant to global brightness/contrast scaling and
robust to gamma changes. A match whose peak is not clearly above the next
best offset (a ridge/aperture case) is treated as ambiguous rather than
trusted for drift. Pillow decodes/encodes the JPEGs.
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
    "R2": (3280.0, 1720.0),
    "L1": (780.0, 1720.0),
}

# Matching geometry in guard-frame (1920x1080) pixels: a 240x240 template
# around each landmark (top edge at row 740 = first row below the road band),
# searched +/-60 px (i.e. +/-120 px at 4K). 240 px captures enough context that
# the correlation peak is sharp in both axes.
TEMPLATE_HALF = 120
SEARCH_RADIUS = 60
# Threshold on signed-gradient NCC. Calibrated on real frames: daylight pairs
# score 0.52-0.86, but at night L1 (low-contrast, mostly dark) falls to ~0.32
# with a ~0.09 margin while unrelated patches still score well under 0.2. 0.30
# keeps the night-time L1 landmark trusted so a real drift there is not missed
# (an untrusted landmark is never allowed to produce an "ok" verdict).
MIN_SCORE = 0.30
# A peak is only trusted for drift when it beats the best score elsewhere in the
# search window by at least this much. Real landmarks have margins >= 0.11
# (0.34-0.6 for R2) across the day; a ridge/aperture patch has a margin of
# ~0.001, where slight light changes can slide the peak tens of pixels.
MIN_PEAK_MARGIN = 0.05
# Excluded neighbourhood (guard-frame px) around the peak when looking for the
# runner-up offset.
MARGIN_EXCLUSION_PX = 4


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


def grad_maps(gray: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Signed Sobel-less gradients (gx, gy): sharp, lighting-robust structure.

    Central differences on the (already somewhat smooth) guard frame. Signed
    gradients preserve edge orientation, unlike a gradient-magnitude map whose
    peaks are broad ridges along straight edges.
    """
    gx = np.zeros_like(gray)
    gy = np.zeros_like(gray)
    gx[:, 1:-1] = (gray[:, 2:] - gray[:, :-2]) * 0.5
    gy[1:-1, :] = (gray[2:, :] - gray[:-2, :]) * 0.5
    return gx, gy


def _integral(a: np.ndarray) -> np.ndarray:
    return np.pad(a, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)


def _match_one(
    ref_grad: tuple[np.ndarray, np.ndarray],
    frame_grad: tuple[np.ndarray, np.ndarray],
    cx: float,
    cy: float,
    template_half: int,
    search_radius: int,
) -> dict:
    """NCC template match of the reference patch at (cx, cy) in `frame_grad`."""
    rgx, rgy = ref_grad
    fgx, fgy = frame_grad
    h, w = rgx.shape
    icx, icy = int(round(cx)), int(round(cy))
    th = min(template_half, icx, icy, w - icx, h - icy)
    if th <= 4:
        return {"matched": False, "score": 0.0, "dx": 0, "dy": 0}
    y0, y1 = icy - th, icy + th
    x0, x1 = icx - th, icx + th
    tx = rgx[y0:y1, x0:x1].copy()
    ty = rgy[y0:y1, x0:x1].copy()
    tx -= tx.mean()
    ty -= ty.mean()
    tmpl_energy = float(np.sum(tx * tx + ty * ty))
    if tmpl_energy <= 1e-6:
        return {"matched": False, "score": 0.0, "dx": 0, "dy": 0}

    # Search region centred on the expected position, clipped to the frame.
    sy0, sy1 = max(0, y0 - search_radius), min(h, y1 + search_radius)
    sx0, sx1 = max(0, x0 - search_radius), min(w, x1 + search_radius)
    rx = fgx[sy0:sy1, sx0:sx1]
    ry = fgy[sy0:sy1, sx0:sx1]
    rh, rw = rx.shape
    if rh < 2 * th or rw < 2 * th:
        return {"matched": False, "score": 0.0, "dx": 0, "dy": 0}

    # Circular cross-correlation via FFT, summing both gradient channels;
    # valid outputs are rows 0..rh-2th, cols 0..rw-2th.
    px = np.zeros_like(rx)
    py = np.zeros_like(ry)
    px[: 2 * th, : 2 * th] = tx
    py[: 2 * th, : 2 * th] = ty
    corr = np.fft.irfft2(
        np.fft.rfft2(rx) * np.conj(np.fft.rfft2(px)), s=rx.shape
    ) + np.fft.irfft2(np.fft.rfft2(ry) * np.conj(np.fft.rfft2(py)), s=ry.shape)
    vh, vw = rh - 2 * th + 1, rw - 2 * th + 1
    corr = corr[:vh, :vw]

    # Per-window gradient energy from integral images, for NCC.
    energy = rx * rx + ry * ry
    ii = _integral(energy)

    def window(i: np.ndarray) -> np.ndarray:
        return (
            i[2 * th : 2 * th + vh, 2 * th : 2 * th + vw]
            - i[:vh, 2 * th : 2 * th + vw]
            - i[2 * th : 2 * th + vh, :vw]
            + i[:vh, :vw]
        )

    var = np.maximum(window(ii), 1e-6)
    ncc = corr / np.sqrt(var * tmpl_energy)

    idx = int(np.argmax(ncc))
    by, bx = divmod(idx, vw)
    score = float(ncc[by, bx])
    dx = (sx0 + bx) - x0
    dy = (sy0 + by) - y0

    # Runner-up outside the peak neighbourhood: detects ridge/aperture matches
    # where the peak position is not well constrained.
    masked = ncc.copy()
    ex = MARGIN_EXCLUSION_PX
    masked[max(0, by - ex) : by + ex + 1, max(0, bx - ex) : bx + ex + 1] = -2.0
    runner_up = float(masked.max()) if masked.size > (2 * ex + 1) ** 2 else 0.0
    margin = score - runner_up
    matched = score >= MIN_SCORE
    ambiguous = bool(matched and margin < MIN_PEAK_MARGIN)
    return {
        "matched": matched,
        "score": round(score, 4),
        "margin": round(margin, 4),
        "ambiguous": ambiguous,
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

    Both frames are converted to signed gradient maps (gx, gy) before matching,
    so lighting changes do not move the score. A landmark whose correlation
    peak is not clearly unique (ridge/aperture) or too weak is not trusted for
    drift.

    "ok" requires EVERY landmark to be trusted and within tolerance: a partial
    match (e.g. one landmark untrusted at night) must not report "ok", otherwise
    a drifted camera could look "back in place" just because the landmark that
    showed the drift is ignored. Any trusted landmark over tolerance -> "moved";
    else any untrusted landmark -> "unmatched".

    Returns {"state": "ok"|"moved"|"unmatched", "drift_px": float|None,
             "landmark": str|None, "landmarks": {...}}.
    Drift is the Euclidean pixel offset of the worst-trusted landmark, in
    guard-frame (1920x1080) pixels (None when not all landmarks are trusted and
    none is over tolerance).
    """
    ref_grad = grad_maps(ref_gray)
    frame_grad = grad_maps(frame_gray)
    per = {}
    for name, (cx, cy) in landmarks_for(width, height).items():
        per[name] = _match_one(
            ref_grad, frame_grad, cx, cy, template_half, search_radius
        )

    trusted = [
        (name, m) for name, m in per.items() if m["matched"] and not m.get("ambiguous")
    ]
    if trusted:
        worst_name, worst = max(trusted, key=lambda nm: nm[1]["drift_px"])
        drift = float(worst["drift_px"])
    else:
        drift = None
        worst_name = None

    if trusted and drift is not None and drift > tolerance_px:
        state = "moved"
    elif len(trusted) < len(per):
        # At least one landmark could not be trusted: refuse to certify "ok".
        state = "unmatched"
        drift = None
        worst_name = None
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
