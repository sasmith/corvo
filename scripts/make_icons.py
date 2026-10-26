"""Draw the lesson page's app icons (src/comenius/data/web/icons/) without dependencies.

The mark is a white "C" ring on the page's green. `any` icons are rounded squares;
the Apple touch icon and the maskable icon fill the square (iOS and Android round the
corners themselves), with the ring inside the maskable safe zone.

    uv run python scripts/make_icons.py
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "comenius" / "data" / "web" / "icons"
GREEN = (47, 125, 79)
WHITE = (255, 255, 255)
SS = 4  # supersampling per axis, for smooth edges


def _png(size: int, pixels: list[tuple[int, int, int, int]]) -> bytes:
    rows = b"".join(
        b"\0" + b"".join(bytes(p) for p in pixels[y * size : (y + 1) * size]) for y in range(size)
    )

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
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


def _in_mark(x: float, y: float, scale: float) -> bool:
    """The "C": a ring centred in the square, open on the right (±40°)."""
    dx, dy = (x - 0.5) / scale, (y - 0.5) / scale
    r = math.hypot(dx, dy)
    if not 0.2 <= r <= 0.33:
        return False
    angle = abs(math.degrees(math.atan2(dy, dx)))
    if angle >= 40:
        return True
    # round the ends of the ring
    for sign in (1, -1):
        ex = 0.265 * math.cos(math.radians(40))
        ey = sign * 0.265 * math.sin(math.radians(40))
        if math.hypot(dx - ex, dy - ey) <= 0.065:
            return True
    return False


def draw(size: int, *, rounded: bool, scale: float) -> bytes:
    pixels = []
    n = SS * SS
    for py in range(size):
        for px in range(size):
            bg = mark = 0
            for sy in range(SS):
                for sx in range(SS):
                    x = (px + (sx + 0.5) / SS) / size
                    y = (py + (sy + 0.5) / SS) / size
                    if rounded and not _inside_rounded(x, y, 0.2):
                        continue
                    bg += 1
                    mark += _in_mark(x, y, scale)
            if not bg:
                pixels.append((0, 0, 0, 0))
                continue
            t = mark / bg
            rgb = tuple(round(g + (w - g) * t) for g, w in zip(GREEN, WHITE, strict=True))
            pixels.append((*rgb, round(255 * bg / n)))
    return _png(size, pixels)


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    icons = {
        "icon-192.png": draw(192, rounded=True, scale=1.0),
        "icon-512.png": draw(512, rounded=True, scale=1.0),
        "maskable-512.png": draw(512, rounded=False, scale=0.8),
        "apple-touch-icon.png": draw(180, rounded=False, scale=0.9),
    }
    for name, data in icons.items():
        (OUT / name).write_bytes(data)
        print(f"wrote {OUT / name} ({len(data)} bytes)")


if __name__ == "__main__":
    main()
