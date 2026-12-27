#!/usr/bin/env python3
"""Render the anysession GitHub social preview (1280x640 PNG).

Editable source for assets/anysession-og.png. Re-run after changing copy or colors:
    python3 assets/og-image/render.py
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1280, 640
OUT = Path(__file__).resolve().parent.parent / "anysession-og.png"

# Tokyo Night-ish palette pulled from the picker's fzf theme in __main__.py.
BG = "#1a1b26"
CARD = "#1f2335"
BORDER = "#3b4261"
FG = "#c0caf5"
DIM = "#565f89"
BLUE = "#7aa2f7"
PINK = "#f7768e"
GREEN = "#9ece6a"
YELLOW = "#e0af68"
SELECTED = "#283457"

TOOLS = {
    "claude": ("#ff5f87", "\u25cf"),
    "codex": ("#98c379", "\u25cf"),
    "opencode": ("#af87ff", "\u25cf"),
    "hermes": ("#ffd787", "\u25cf"),
    "cmd": ("#5fafff", "\u25cf"),
    "antigravity": ("#ff87ff", "\u25b2"),
}

MONO = "/System/Library/Fonts/SFNSMono.ttf"


def font(size):
    return ImageFont.truetype(MONO, size)


def tlen(draw, text, f):
    return draw.textlength(text, font=f)


def hline(draw, x1, x2, y, color, width=1):
    draw.line((x1, y, x2, y), fill=color, width=width)


def picker_rows(default_fg, default_bg, card_box):
    """Return a list of row dicts modelled on the real fzf picker output."""
    return [
        dict(
            tool="codex",
            time="2m ago",
            title=("Fix ", "flaky", " search test"),
            path="~/projects/anysession",
            selected=True,
        ),
        dict(
            tool="claude",
            time="1h ago",
            title=("Audit resume allow-list", None, ""),
            path="~/projects/anysession",
            selected=False,
        ),
        dict(
            tool="opencode",
            time="3h ago",
            title=("Read-only SQLite reader", None, ""),
            path="~/projects/anysession",
            selected=False,
        ),
        dict(
            tool="hermes",
            time="1d ago",
            title=("Draft provider docs", None, ""),
            path="~/projects/hermes",
            selected=False,
        ),
    ]


def main():
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)

    # ---- header -----------------------------------------------------------
    wordmark = font(60)
    d.text((64, 44), "anysession", font=wordmark, fill=BLUE,
           stroke_width=1, stroke_fill=BLUE)
    # little cursor block after the wordmark
    wx = 64 + tlen(d, "anysession", wordmark) + 10
    d.rounded_rectangle((wx, 58, wx + 16, 104), radius=2, fill=BLUE)

    tagline = font(27)
    d.text((66, 112),
           "One fzf picker over every resumable AI coding agent session",
           font=tagline, fill=FG)

    # right side of header: install line + repo URL
    small = font(23)
    d.text((W - 64 - tlen(d, "pip install anysession", small), 64),
           "pip install anysession", font=small, fill=BLUE)

    # ---- picker card ------------------------------------------------------
    cx1, cy1, cx2, cy2 = 64, 162, 1216, 584
    d.rounded_rectangle((cx1, cy1, cx2, cy2), radius=20,
                        fill=CARD, outline=BORDER, width=2)

    # prompt row
    prompt_font = font(30)
    px, py = 96, 188
    prompt = "search \u00bb "
    d.text((px, py), prompt, font=prompt_font, fill=YELLOW,
           stroke_width=1, stroke_fill=YELLOW)
    qx = px + tlen(d, prompt, prompt_font)
    query = "@codex flaky test"
    d.text((qx, py), query, font=prompt_font, fill=FG)
    qend = qx + tlen(d, query, prompt_font)
    # block cursor
    d.rounded_rectangle((qend + 3, py + 4, qend + 18, py + 38), radius=2,
                        fill=BLUE)

    # divider under prompt
    hline(d, 96, 1184, 240, BORDER, 2)

    # session rows
    row_font = font(26)
    title_font = font(26)
    small_font = font(20)
    rows = picker_rows(FG, BG, (cx1, cy1, cx2, cy2))
    row_top = 254
    row_h = 62
    for i, row in enumerate(rows):
        top = row_top + i * row_h
        mid_y = top + (row_h - 28) // 2
        if row["selected"]:
            d.rounded_rectangle((88, top - 2, 1192, top + row_h - 6),
                                radius=12, fill=SELECTED)

        color, glyph = TOOLS[row["tool"]]
        if row["selected"]:
            d.text((100, mid_y), "\u25b6", font=row_font, fill=PINK)
            d.text((132, mid_y), "\u2713", font=row_font, fill=GREEN)

        # badge
        d.text((166, mid_y), f"{glyph} {row['tool']}", font=row_font, fill=color)

        # relative time
        d.text((392, mid_y), row["time"], font=row_font, fill=DIM)

        # title (with optional highlighted search match)
        a, hl, b = row["title"]
        tx = 520
        d.text((tx, mid_y), a, font=title_font, fill=FG)
        tx += tlen(d, a, title_font)
        if hl:
            d.text((tx, mid_y), hl, font=title_font, fill=PINK,
                   stroke_width=1, stroke_fill=PINK)
            tx += tlen(d, hl, title_font)
            d.text((tx, mid_y), b, font=title_font, fill=FG)

        # path, right aligned
        path_w = tlen(d, row["path"], small_font)
        d.text((1184 - path_w, mid_y + 3), row["path"], font=small_font,
               fill=DIM)

    # footer hint inside card
    hline(d, 96, 1184, 522, BORDER, 1)
    hint = "ctrl-t isolate provider   \u00b7   enter resume   \u00b7   esc cancel"
    d.text((96, 536), hint, font=font(21), fill=DIM)

    # subtle corner accent: provider dots strip bottom-right
    size = 10
    dots = ["#ff5f87", "#98c379", "#af87ff", "#ffd787", "#5fafff", "#ff87ff"]
    start_x = 1216 - 64 - len(dots) * (size + 10) + 10
    for i, c in enumerate(dots):
        x = start_x + i * (size + 10)
        d.ellipse((x, 542, x + size, 542 + size), fill=c)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT, "PNG", optimize=True)
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes, {W}x{H})")


if __name__ == "__main__":
    main()
