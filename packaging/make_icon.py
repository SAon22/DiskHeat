"""Generate disklens/assets/disklens.ico (+ a PNG preview): a small squarified treemap.

Each icon size is rendered separately (4x supersampled, then downscaled) so small
sizes stay crisp: fewer tiles and thicker gaps at 16-24 px.
Run with the build environment's Python (needs Pillow): see build.ps1.
"""
import os
import sys

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from disklens.treemap import squarify  # noqa: E402  (same layout as the app)

OUT_DIR = os.path.join(ROOT, 'disklens', 'assets')
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
BG = (19, 23, 34)                     # app's dark background (#131722)
# Tile values (largest first) and colors: the app's accent blue plus brighter
# versions of its category palette, so the icon reads well on any wallpaper.
TILES = [(38, (41, 98, 255)), (22, (43, 181, 160)), (14, (232, 163, 61)),
         (10, (217, 86, 110)), (8, (140, 108, 240)), (5, (93, 107, 130)), (3, (74, 143, 163))]


def render(size):
    s = size * 4                                       # supersample
    img = Image.new('RGBA', (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    radius = round(s * 0.18) if size >= 32 else round(s * 0.12)
    d.rounded_rectangle((0, 0, s - 1, s - 1), radius=radius, fill=BG + (255,))
    tiles = TILES[:4] if size <= 24 else TILES        # keep tiny icons simple
    pad = s * (0.14 if size >= 32 else 0.12)
    gap = max(4, round(s * (0.035 if size >= 32 else 0.07)))
    rects = squarify([v for v, _ in tiles], pad, pad, s - 2 * pad, s - 2 * pad)
    for (_, color), (x, y, w, h) in zip(tiles, rects):
        d.rectangle((x + gap / 2, y + gap / 2, x + w - gap / 2 - 1, y + h - gap / 2 - 1), fill=color + (255,))
    return img.resize((size, size), Image.LANCZOS)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    images = [render(sz) for sz in SIZES]
    ico = os.path.join(OUT_DIR, 'disklens.ico')
    images[-1].save(ico, format='ICO', sizes=[(sz, sz) for sz in SIZES], append_images=images[:-1])
    images[-1].save(os.path.join(OUT_DIR, 'disklens.png'))
    print('wrote', ico)


if __name__ == '__main__':
    main()
