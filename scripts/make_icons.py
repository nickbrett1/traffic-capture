#!/usr/bin/env python3
"""Generate the status page's icon set (favicon, iOS touch icon, PWA icons).

Pure standard library: a tiny SDF-ish rasteriser with 4x4 supersampling and a
minimal PNG encoder, so the repo needs no Pillow and the Docker build needs no
extra packages. The mark is a traffic light in the house palette:

    slate ground  #0b1220    cyan housing  #38bdf8
    red lamp      #f87171    amber lamp    #fcd34d   green lamp #34d399

The same geometry is written to favicon.svg so the tab icon and the raster
icons never drift.

Usage: python3 scripts/make_icons.py
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "traffic_capture" / "static"

BG = "#0b1220"
LINE = "#1e293b"
CYAN = "#38bdf8"
RED = "#f87171"
AMBER = "#fcd34d"
GREEN = "#34d399"

# Geometry in a 64x64 coordinate space: (kind, args..., colour).
# Kinds: ("rrect", x, y, w, h, r, colour) / ("circle", cx, cy, r, colour).
MARK = [
    ("rrect", 18.5, 5.5, 27.0, 53.0, 11.0, CYAN),
    ("rrect", 20.2, 7.2, 23.6, 49.6, 9.3, BG),
    ("circle", 32.0, 20.0, 5.0, RED),
    ("circle", 32.0, 32.0, 5.0, AMBER),
    ("circle", 32.0, 44.0, 5.0, GREEN),
]
TILE = [
    ("rrect", 0.0, 0.0, 64.0, 64.0, 14.0, LINE),
    ("rrect", 0.65, 0.65, 62.7, 62.7, 13.35, BG),
]
FULL = [("rrect", 0.0, 0.0, 64.0, 64.0, 0.0, BG)]


def _rgb(hex_colour: str) -> tuple[int, int, int]:
    h = hex_colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _inside_rrect(
    x: float, y: float, rx: float, ry: float, w: float, h: float, r: float
) -> bool:
    if x < rx or y < ry or x > rx + w or y > ry + h:
        return False
    r = min(r, w / 2, h / 2)
    cx = min(max(x, rx + r), rx + w - r)
    cy = min(max(y, ry + r), ry + h - r)
    dx, dy = x - cx, y - cy
    return dx * dx + dy * dy <= r * r


def _paint(shapes, x: float, y: float, scale: float, offset: float):
    colour = None
    for shape in shapes:
        if shape[0] == "rrect":
            _, sx, sy, w, h, r, c = shape
        else:
            _, cx, cy, rad, c = shape
            sx, sy, w, h, r = cx - rad, cy - rad, rad * 2, rad * 2, rad
        px = (sx - offset) * scale
        py = (sy - offset) * scale
        if _inside_rrect(x, y, px, py, w * scale, h * scale, r * scale):
            colour = _rgb(c)
    return colour


def render_png(
    size: int,
    base: list,
    mark: list = MARK,
    *,
    transparent_corners: bool = False,
    mark_scale: float = 1.0,
) -> bytes:
    """Rasterise `base` then `mark` into an RGBA PNG at `size` x `size`."""
    subs = 4
    n = subs * subs
    scale = size / 64.0
    # mark_scale < 1 shrinks the mark around the centre (maskable safe zone)
    m_s = scale * mark_scale
    m_off = 32.0 - 32.0 / mark_scale

    rows = bytearray()
    for py in range(size):
        rows.append(0)  # filter type 0
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(subs):
                fy = py + (sy + 0.5) / subs
                for sx in range(subs):
                    fx = px + (sx + 0.5) / subs
                    c = _paint(base, fx, fy, scale, 0.0)
                    if c is not None:
                        m = _paint(mark, fx, fy, m_s, m_off)
                        if m is not None:
                            c = m
                    if c is None:
                        continue
                    acc[0] += c[0]
                    acc[1] += c[1]
                    acc[2] += c[2]
                    acc[3] += 1
            a = acc[3]
            if a == 0:
                rows += b"\x00\x00\x00\x00"
            elif transparent_corners:
                # premultiplied colour with real alpha
                rows += bytes(
                    (
                        round(acc[0] / a),
                        round(acc[1] / a),
                        round(acc[2] / a),
                        round(255 * a / n),
                    )
                )
            else:
                rows += bytes(
                    (
                        round(acc[0] / a),
                        round(acc[1] / a),
                        round(acc[2] / a),
                        255,
                    )
                )
    return _png(size, size, rows)


def _png(width: int, height: int, raw: bytes) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def svg() -> str:
    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64" role="img" aria-label="traffic-capture">',
        "  <title>traffic-capture</title>",
    ]
    for kind, *args in TILE + MARK:
        if kind == "rrect":
            x, y, w, h, r, c = args
            out.append(
                f'  <rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{r}" fill="{c}" />'
            )
        else:
            cx, cy, r, c = args
            out.append(f'  <circle cx="{cx}" cy="{cy}" r="{r}" fill="{c}" />')
    out.append("</svg>")
    return "\n".join(out) + "\n"


def main() -> None:
    STATIC.mkdir(parents=True, exist_ok=True)
    (STATIC / "favicon.svg").write_text(svg(), encoding="utf-8")
    (STATIC / "favicon.png").write_bytes(
        render_png(32, TILE, transparent_corners=True)
    )
    (STATIC / "favicon-64.png").write_bytes(
        render_png(64, TILE, transparent_corners=True)
    )
    # iOS masks the icon itself and composites it on black: must be opaque,
    # full-bleed, no transparency.
    (STATIC / "apple-touch-icon.png").write_bytes(render_png(180, FULL))
    (STATIC / "icon-192.png").write_bytes(
        render_png(192, TILE, transparent_corners=True)
    )
    (STATIC / "icon-512.png").write_bytes(
        render_png(512, TILE, transparent_corners=True)
    )
    (STATIC / "icon-maskable-512.png").write_bytes(
        render_png(512, FULL, mark_scale=0.78)
    )
    print(f"wrote icons to {STATIC}")


if __name__ == "__main__":
    main()
