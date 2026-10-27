"""Draw the lesson page's app icons (src/corvo/data/web/icons/) without dependencies.

The mark is an ink raven (Corvo, after Odin's ravens) on the page's paper colour.
`any` icons are rounded squares;
the Apple touch icon and the maskable icon fill the square (iOS and Android round the
corners themselves), with the raven inside the maskable safe zone.

    uv run python scripts/make_icons.py
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "corvo" / "data" / "web" / "icons"
PAPER = (246, 244, 239)  # the page background and theme colour
INK = (28, 33, 30)
SS = 4  # supersampling per axis, for smooth edges


def _png(size: int, pixels: list[tuple[int, ...]]) -> bytes:
    """RGBA pixels, or RGB ones (no alpha channel: Apple's podcast artwork rule)."""
    rows = b"".join(
        b"\0" + b"".join(bytes(p) for p in pixels[y * size : (y + 1) * size]) for y in range(size)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    color_type = 6 if len(pixels[0]) == 4 else 2  # RGBA or RGB
    header = struct.pack(">IIBBBBB", size, size, 8, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(rows, 9))
        + chunk(b"IEND", b"")
    )


def _inside_rounded(x: float, y: float, radius: float) -> bool:
    """(x, y) in the unit square [0, 1]² with corners rounded by `radius`."""
    cx = min(max(x, radius), 1 - radius)
    cy = min(max(y, radius), 1 - radius)
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius**2


def _in_ellipse(x: float, y: float, cx: float, cy: float, rx: float, ry: float, deg: float) -> bool:
    a = math.radians(deg)
    dx, dy = x - cx, y - cy
    u = dx * math.cos(a) + dy * math.sin(a)
    v = -dx * math.sin(a) + dy * math.cos(a)
    return (u / rx) ** 2 + (v / ry) ** 2 <= 1


def _in_polygon(x: float, y: float, pts: list[tuple[float, float]]) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


# The raven, standing and facing left, in unit-square coordinates (y down): a flat
# crown, a heavy beak, shaggy throat hackles and a long wedge tail.
_HEAD = (0.30, 0.34, 0.075)
_EYE = (0.29, 0.325, 0.017)
_ELLIPSES = [
    (0.33, 0.325, 0.1, 0.065, 8.0),  # crown
    (0.38, 0.43, 0.1, 0.095, 40.0),  # neck
    (0.52, 0.53, 0.25, 0.13, 25.0),  # body
]
_POLYGONS = [
    [(0.28, 0.29), (0.17, 0.305), (0.09, 0.345), (0.17, 0.36), (0.27, 0.40)],  # beak
    [(0.26, 0.38), (0.28, 0.47), (0.31, 0.43), (0.335, 0.50), (0.38, 0.44)],  # hackles
    [(0.42, 0.45), (0.64, 0.46), (0.83, 0.62), (0.62, 0.645)],  # folded wing
    [(0.66, 0.58), (0.74, 0.53), (0.93, 0.70), (0.89, 0.765)],  # tail
    [(0.46, 0.62), (0.48, 0.62), (0.48, 0.77), (0.46, 0.77)],  # legs
    [(0.53, 0.63), (0.55, 0.63), (0.55, 0.77), (0.53, 0.77)],
    [(0.41, 0.755), (0.50, 0.755), (0.50, 0.78), (0.41, 0.78)],  # feet
    [(0.48, 0.755), (0.58, 0.755), (0.58, 0.78), (0.48, 0.78)],
]


def _in_mark(x: float, y: float, scale: float) -> bool:
    """The raven: an ink silhouette, with the eye cut out."""
    x, y = 0.5 + (x - 0.5) / scale, 0.5 + (y - 0.5) / scale
    ex, ey, er = _EYE
    if (x - ex) ** 2 + (y - ey) ** 2 <= er**2:
        return False
    hx, hy, hr = _HEAD
    return (
        (x - hx) ** 2 + (y - hy) ** 2 <= hr**2
        or any(_in_ellipse(x, y, *e) for e in _ELLIPSES)
        or any(_in_polygon(x, y, p) for p in _POLYGONS)
    )


def draw(size: int, *, rounded: bool, scale: float, ss: int = SS, opaque: bool = False) -> bytes:
    pixels = []
    n = ss * ss
    for py in range(size):
        for px in range(size):
            bg = mark = 0
            for sy in range(ss):
                for sx in range(ss):
                    x = (px + (sx + 0.5) / ss) / size
                    y = (py + (sy + 0.5) / ss) / size
                    if rounded and not _inside_rounded(x, y, 0.2):
                        continue
                    bg += 1
                    mark += _in_mark(x, y, scale)
            if not bg:
                pixels.append((0, 0, 0, 0))
                continue
            t = mark / bg
            rgb = tuple(round(g + (w - g) * t) for g, w in zip(PAPER, INK, strict=True))
            pixels.append((*rgb, round(255 * bg / n)))
    if opaque:
        pixels = [p[:3] for p in pixels]
    return _png(size, pixels)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    icons = {
        "icon-192.png": draw(192, rounded=True, scale=1.0),
        "icon-512.png": draw(512, rounded=True, scale=1.0),
        "maskable-512.png": draw(512, rounded=False, scale=0.8),
        "apple-touch-icon.png": draw(180, rounded=False, scale=0.9),
        # Podcast artwork (feed.py: itunes:image): a 1400-3000 px square, RGB, no alpha.
        "artwork-1400.png": draw(1400, rounded=False, scale=0.8, ss=2, opaque=True),
    }
    for name, data in icons.items():
        (OUT / name).write_bytes(data)
        print(f"wrote {OUT / name} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
