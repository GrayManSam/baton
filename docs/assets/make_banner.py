"""Draw the README banner: a relay hand-off on a track, saved checkpoints behind, and the wordmark.

Run from the repository root: python3 docs/assets/make_banner.py [OUT.png]
Needs Pillow. Writes docs/assets/banner.png by default.

The scene is what baton does: a runner whose usage meter is full passes the baton to a fresh one, and the
steps already run sit behind them as saved checkpoints. Same grid, scale and palette family as Firstchair's
banner, so the two READMEs sit well side by side.
"""

import sys

from PIL import Image, ImageDraw

W, H, S = 212, 42, 6
OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/assets/banner.png"
FLOOR = 35

BG = (22, 23, 26, 255)
CHALK = (244, 241, 234, 255)
EYE = (18, 18, 20, 255)
FLOOR_C = (226, 221, 210, 255)
LANE = (58, 60, 66, 255)
BRASS = (242, 170, 60, 255)
GREEN = (61, 200, 140, 255)
RED = (232, 92, 80, 255)
PURPLE = (124, 92, 230, 255)
BLUE = (66, 133, 244, 255)
TERRA = (217, 112, 80, 255)
SLATE = (120, 126, 140, 255)
DROP = (140, 200, 255, 255)


def shade(c, f):
    return tuple(max(0, min(255, int(v * f))) for v in c[:3]) + (255,)


px: dict[tuple[int, int], tuple] = {}


def put(x, y, c):
    if 0 <= x < W and 0 <= y < H:
        px[(x, y)] = c


def rect(x, y, w, h, c):
    for i in range(w):
        for j in range(h):
            put(x + i, y + j, c)


def sprite(x, y, rows, pal):
    for j, row in enumerate(rows):
        for i, ch in enumerate(row):
            if ch in pal:
                put(x + i, y + j, pal[ch])


# ---- runners: B body, D darker side, E eye, A arm. 12 x 13, feet on the floor.
PASS = [  # leaning into the hand-off, arm out in front
    "....BBBBBB....",
    "...BBBBBBBB...",
    "..BBBBBBBBBB..",
    "..BBBBBBEBBE..",
    "..BBBBBBEBBE..",
    "..BBBBBBBBBB..",
    "..BBBBBBBBBAAA",
    "..BBBBBBBBBAAA",
    "..DBBBBBBBBD..",
    "...DDDDDDDD...",
    "...BB....BB...",
    "..BB......BB..",
    ".BB........BB.",
]
TAKE = [  # off the mark, arm reaching back for the baton
    "....BBBBBB....",
    "...BBBBBBBB...",
    "..BBBBBBBBBB..",
    "..BBBBBBEBBE..",
    "..BBBBBBEBBE..",
    "..BBBBBBBBBB..",
    "AAABBBBBBBBB..",
    "AAABBBBBBBBB..",
    "..DBBBBBBBBD..",
    "...DDDDDDDD...",
    "...BB....BB...",
    "..BB......BB..",
    ".BB........BB.",
]
WAIT = [  # ready in the next lane
    "....BBBBBB....",
    "...BBBBBBBB...",
    "..BBBBBBBBBB..",
    "..BBBEBBEBBB..",
    "..BBBEBBEBBB..",
    "..BBBBBBBBBB..",
    ".ABBBBBBBBBBA.",
    ".ABBBBBBBBBBA.",
    "..DBBBBBBBBD..",
    "...DDDDDDDD...",
    "....BB..BB....",
    "....BB..BB....",
    "...BBB..BBB...",
]


def runner(x, rows, body):
    sprite(x, FLOOR - len(rows), rows, {"B": body, "D": shade(body, 0.75), "E": EYE, "A": shade(body, 0.9)})


def meter(x, y, frac, c):
    rect(x, y, 10, 3, LANE)
    rect(x + 1, y + 1, 8, 1, shade(LANE, 0.6))
    rect(x + 1, y + 1, round(8 * frac), 1, c)


# ---- the track
rect(4, FLOOR, 140, 1, FLOOR_C)
for x in range(6, 142, 8):
    rect(x, FLOOR + 3, 4, 1, LANE)

# ---- saved checkpoints behind the runners: little disks, each ticked
DISK = [  # a floppy: metal shutter on top, label below
    "########",
    "#mmmm.##",
    "#mmmm.##",
    "########",
    "#wwwwww#",
    "#wwwwww#",
    "########",
]
TICK = [(0, 2), (1, 3), (2, 2), (3, 1), (4, 0)]
for x in (8, 21, 34):
    sprite(x, FLOOR - 11, DISK, {"#": SLATE, "m": shade(SLATE, 0.55), "w": CHALK})
    for dx, dy in TICK:
        put(x + 2 + dx, FLOOR - 16 + dy, GREEN)
    rect(x + 3, FLOOR - 4, 2, 4, shade(SLATE, 0.5))  # post down to the track

# ---- the hand-off: tired runner (meter full, a drop of sweat) passes to a fresh one
TX, FX = 48, 68
runner(TX, PASS, PURPLE)
meter(TX + 2, FLOOR - 18, 1.0, RED)
put(TX + 1, FLOOR - 12, DROP)
put(TX + 1, FLOOR - 11, DROP)
put(TX, FLOOR - 11, DROP)
for j, x0 in enumerate((TX - 8, TX - 6, TX - 9)):  # speed lines
    rect(x0, FLOOR - 9 + j * 3, 4, 1, shade(PURPLE, 0.55))

runner(FX, TAKE, BLUE)
meter(FX + 2, FLOOR - 18, 0.12, GREEN)
for j, x0 in enumerate((FX + 15, FX + 17, FX + 14)):
    rect(x0, FLOOR - 9 + j * 3, 4, 1, shade(BLUE, 0.55))

# the baton, mid-air between the two hands, with a glint
BY = FLOOR - 7
rect(TX + 14, BY, 6, 2, BRASS)
rect(TX + 14, BY, 6, 1, shade(BRASS, 1.15))
for dx, dy in ((17, -3), (16, -2), (18, -2), (17, -1)):
    put(TX + dx, BY + dy, CHALK)

# ---- the next runners wait in their lanes, meters fresh
for x, body, frac in ((100, TERRA, 0.0), (118, GREEN, 0.25)):
    runner(x, WAIT, body)
    meter(x + 2, FLOOR - 18, frac, GREEN)

# ---- wordmark: chunky lowercase, 2-px stems, rows 0-9 (x-height rows 3-9)
G = {
    "b": ["##....", "##....", "##....", "#####.", "##..##", "##..##", "##..##", "##..##", "##..##", "#####."],
    "a": ["......", "......", "......", ".####.", "....##", ".#####", "##..##", "##..##", "##..##", ".#####"],
    "t": [".....", ".##..", ".##..", "#####", ".##..", ".##..", ".##..", ".##..", ".##..", "..###"],
    "o": ["......", "......", "......", ".####.", "##..##", "##..##", "##..##", "##..##", "##..##", ".####."],
    "n": ["......", "......", "......", "#####.", "##..##", "##..##", "##..##", "##..##", "##..##", "##..##"],
}
WORD = "baton"
gap = 1
width = sum(max(len(r) for r in G[ch]) for ch in WORD) + gap * (len(WORD) - 1)
WX = 146 + (W - 146 - 4 - width) // 2
WY = 14
shadow = set()
x = WX
for ch in WORD:
    rows = G[ch]
    for j, row in enumerate(rows):
        for i, c in enumerate(row):
            if c == "#":
                put(x + i, WY + j, CHALK)
                shadow.add((x + i + 1, WY + j + 1))
    x += max(len(r) for r in rows) + gap
for p in shadow:
    if p not in px:
        px[p] = (46, 44, 42, 255)
rect(WX, WY + 12, width, 1, BRASS)

# ---- render
img = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
mask = Image.new("L", img.size, 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, W * S - 1, H * S - 1], radius=30, fill=255)
base = Image.new("RGBA", img.size, BG)


def cells(layer, test, color):
    d = ImageDraw.Draw(layer)
    for gy in range(H):
        for gx in range(W):
            if test(gx, gy):
                d.rectangle([gx * S, gy * S, gx * S + S - 1, gy * S + S - 1], fill=color)


# a warm pool of light where the baton changes hands
hx, hy = TX + 17, 22
for r, al in ((18, 10), (13, 12), (9, 16)):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    cells(layer, lambda gx, gy, r=r: (gx - hx) ** 2 + (gy - hy) ** 2 <= r * r, (255, 205, 120, al))
    base = Image.alpha_composite(base, layer)
pool = Image.new("RGBA", img.size, (0, 0, 0, 0))
cells(pool, lambda gx, gy: ((gx - hx) / 20) ** 2 + ((gy - FLOOR) / 3) ** 2 <= 1, (255, 205, 120, 30))
base = Image.alpha_composite(base, pool)

d = ImageDraw.Draw(base)
for (gx, gy), c in px.items():
    d.rectangle([gx * S, gy * S, gx * S + S - 1, gy * S + S - 1], fill=c)
img.paste(base, (0, 0), mask)
img.save(OUT)
print(OUT, img.size)
