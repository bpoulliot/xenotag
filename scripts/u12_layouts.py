#!/usr/bin/env python3
"""PROTOTYPE, not shipped: 16:9 layouts for pills on the landscape ``Thumb`` (roadmap U12).

``overlay.render_badge_groups()`` scales every size from the image WIDTH and lets a
tag group span the full width: right for a 2:3 poster, wrong for a 16:9 frame (a
1920px-wide thumb would draw a 110px-tall pill). This module is the layout half of
U12, rendered through the overlay's own helpers (``_pill_tile``, ``_composite_pill``,
``_flow_rows``, ``_layout_group``, ``_draw_rows``) so a pill looks exactly like a
poster pill. It exists to give the operator a render sheet of options (the 16:9
layout is a taste call); nothing imports it from ``app/``.

Four options, all with the pill size scaled to image HEIGHT (``REF_H``):

  A  tags: ONE row along the bottom-left (groups flow left to right, video, audio,
     subtitles), the rating top-right.
  B  tags: TWO rows bottom-left (the groups flow on, wrapping), the rating top-left.
  C  tags: one band along the bottom edge, full width, the three groups justified
     (video left, audio centre, subtitles right), the rating top-right.
  D  tags: a column on the right edge (``COLUMN_FRAC`` of the width), anchored bottom
     right, one stacked group per row block with the poster's own 2-row budget, the
     rating top-left.

Everything a row cannot hold is counted in a ``+N`` pill in the hidden group's colour
(roadmap P7, decision (d)). Nothing is ever dropped silently.

    python3 scripts/u12_layouts.py --self-test
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from PIL import Image  # noqa: E402

from app import overlay  # noqa: E402
from app.config import ImageConfig  # noqa: E402
from app.overlay import BadgeGroup, _Pill  # noqa: E402

# The pill size is the poster's size at a canvas whose WIDTH is 1000 * (H / REF_H).
# At REF_H = 1080 a 1080px-tall thumb gets the poster's reference pill (desktop 56px
# font, ~7% of the height): about the size on screen a poster card in the same row
# gives its pills, since a landscape card is ~0.8x as tall as a portrait one.
REF_H = 1080
COLUMN_FRAC = 0.28  # option D: the right column's share of the width

OPTIONS = ("A", "B", "C", "D")


@dataclass(frozen=True)
class Spec:
    name: str
    tags: str  # corner of the tag block
    rating: str  # corner of the rating
    mode: str  # "flow" | "band" | "column"
    rows: int = 1
    title: str = ""


SPECS = {
    "A": Spec("A", "bottom-left", "top-right", "flow", 1, "tags one row bottom-left · rating top-right"),
    "B": Spec("B", "bottom-left", "top-left", "flow", 2, "tags two rows bottom-left · rating top-left"),
    "C": Spec("C", "bottom-left", "top-right", "band", 1, "tags along the bottom, groups spread · rating top-right"),
    "D": Spec("D", "bottom-right", "top-left", "column", 2, "tags in a right-edge column · rating top-left"),
}


def layout_params(height: int, cfg: ImageConfig) -> dict:
    """The poster's size rules, driven by the image height."""
    return overlay._compute_layout_params(round(height * overlay._REFERENCE_WIDTH / REF_H), cfg)


# ── flow: several groups through R rows ─────────────────────────────────────


def _row_w(row: list[_Pill], col_gap: int) -> int:
    return sum(p[1] for p in row) + col_gap * max(0, len(row) - 1)


def flow_groups(
    groups: list[BadgeGroup], n_rows: int, row_w: int, font, pad_h: int, col_gap: int
) -> tuple[list[list[_Pill]], dict[str, int]]:
    """Flow ``groups`` in order through ``n_rows`` rows ``row_w`` wide, a row shared by
    pills of different groups. Returns the rows (each pill carrying its group's
    colours) and the badges that did not fit, per group fill colour.

    A group's pills keep the poster's rule (``_flow_rows``): a label is one pill
    while it fits, else it splits between its badges and continues on the next row.
    The last row is then closed with a ``+N`` pill per group that lost badges,
    trimming its own tail (the badges trimmed are counted in their own group).
    """
    rows: list[list[_Pill]] = [[]]
    hidden: dict[str, int] = {g.fill_color: 0 for g in groups}
    for g in groups:
        used = _row_w(rows[-1], col_gap)
        room = row_w - used - (col_gap if rows[-1] else 0)
        widths = [room] + [row_w] * (n_rows - len(rows))
        flowed, lost = overlay._flow_rows(g.labels, widths, font, pad_h, col_gap)
        hidden[g.fill_color] += lost
        for k, r in enumerate(flowed):
            if k:
                rows.append([])
            rows[-1].extend((" ".join(b), w, g.fill_color, g.text_color, b) for b, w in r)
    colours = {g.fill_color: g.text_color for g in groups}

    def tail() -> list[_Pill]:
        out = []
        for fill, n in hidden.items():
            if n:
                label = f"+{n}"
                out.append((label, overlay._pill_width(font, label, pad_h), fill, colours[fill], ()))
        return out

    last = rows[-1]
    while last and _row_w(last + tail(), col_gap) > row_w:
        _, _, fill, text_color, badges = last.pop()
        hidden[fill] += 1
        if len(badges) > 1:
            text = " ".join(badges[:-1])
            last.append((text, overlay._pill_width(font, text, pad_h), fill, text_color, badges[:-1]))
    closing = tail()
    while closing and _row_w(last + closing, col_gap) > row_w:
        closing.pop()  # a +N that fits nowhere: left uncounted, and the census reports it
    rows[-1] = last + closing
    return rows, hidden


# ── drawing ─────────────────────────────────────────────────────────────────


def _draw_row(
    base: Image.Image, row: list[_Pill], x: int, y: int, p: dict, placed: list | None, kind: str = "tags"
) -> Image.Image:
    overlay_layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    gm = overlay._GLOW_MARGIN
    pill_h = overlay._measure_group_height(p["font_size"], p["pad_v"])
    for text, w, fill, text_color, _ in row:
        overlay._place_pill(
            overlay_layer, (x - gm, y - gm), text, fill, text_color, p["alpha"], p["font_size"], p["pad_h"], p["pad_v"]
        )
        if placed is not None:
            placed.append((kind, (x, y, w, pill_h)))
        x += w + p["col_gap"]
    return Image.alpha_composite(base, overlay_layer)


def _justified_widths(needs: list[int], avail: int, gap: int) -> list[int]:
    """Per-group widths for the band: each group gets what it needs while the sum
    fits; otherwise the groups needing more than a fair share are cut to it."""
    room = avail - gap * max(0, len(needs) - 1)
    if sum(needs) <= room:
        return list(needs)
    widths = [0] * len(needs)
    left = set(range(len(needs)))
    while left:
        share = room // len(left)
        small = [i for i in left if needs[i] <= share]
        if not small:
            for i in left:
                widths[i] = share
            break
        for i in small:
            widths[i] = needs[i]
            room -= needs[i]
            left.discard(i)
    return widths


def render_16x9(
    base: Image.Image,
    groups: list[BadgeGroup],
    rating_group: BadgeGroup | None,
    cfg: ImageConfig,
    option: str,
    placed: list | None = None,
) -> Image.Image:
    spec = SPECS[option]
    W, H = base.size
    p = layout_params(H, cfg)
    result = base.convert("RGBA")
    font = overlay._load_font(p["font_size"])
    pill_h = overlay._measure_group_height(p["font_size"], p["pad_v"])
    pitch = pill_h + p["row_gap"]
    m, gap = p["margin"], p["col_gap"]
    avail_w = W - 2 * m
    draw = (p["alpha"], p["font_size"], p["pad_h"], p["pad_v"], p["col_gap"], p["row_gap"], p["margin"])

    if rating_group and rating_group.labels:
        rows, _ = overlay._layout_group(rating_group, 1, avail_w, None, 0, font, p["pad_h"], gap)
        result, rects = overlay._draw_rows(result, rows, spec.rating, *draw)
        if placed is not None:
            placed.extend(("rating", r) for r in rects)

    tag_groups = [g for g in groups if g.labels]
    if not tag_groups:
        return result
    slots = max(0, (H - 2 * m - pitch + p["row_gap"]) // pitch)  # one row kept for the rating's band

    if spec.mode == "flow":
        n = max(1, min(spec.rows, slots))
        rows, _ = flow_groups(tag_groups, n, avail_w, font, p["pad_h"], gap)
        for i, row in enumerate(rows):
            y = H - m - pill_h - (len(rows) - 1 - i) * pitch
            result = _draw_row(result, row, m, y, p, placed)

    elif spec.mode == "band":
        needs = []
        for g in tag_groups:
            flowed, _ = overlay._flow_rows(g.labels, [10**6], font, p["pad_h"], gap)
            needs.append(sum(w for _, w in flowed[0]) + gap * max(0, len(flowed[0]) - 1) if flowed[0] else 0)
        widths = _justified_widths(needs, avail_w, 2 * gap)
        y = H - m - pill_h
        laid = []
        for g, w in zip(tag_groups, widths, strict=True):
            rows, _ = overlay._layout_group(g, 1, w, None, 0, font, p["pad_h"], gap)
            laid.append(rows[0])
        n = len(laid)
        widths_now = [_row_w(r, gap) for r in laid]
        for i, row in enumerate(laid):
            rw = widths_now[i]
            if i == 0:
                x = m
            elif i == n - 1:
                x = W - m - rw
            else:
                # Centred on the frame, but never into a neighbour: the left group
                # ends at m + widths_now[0], the right one starts at W - m - widths_now[-1].
                lo = m + widths_now[0] + 2 * gap if n > 1 else m
                hi = W - m - widths_now[-1] - 2 * gap - rw
                x = max(lo, min((W - rw) // 2, hi))
            result = _draw_row(result, row, x, y, p, placed)

    elif spec.mode == "column":
        col_w = max(1, round(W * COLUMN_FRAC)) - m
        kept, dropped = tag_groups[:slots], tag_groups[slots:]
        spare = slots - len(kept)
        n_rows = []
        for g in kept:
            want = overlay._rows_wanted(g, col_w, None, 0, font, p["pad_h"], gap)
            extra = min(want - 1, spare)
            spare -= extra
            n_rows.append(1 + extra)
        pending = [(sum(len(overlay._atoms(lb)) for lb in g.labels), g.fill_color, g.text_color) for g in dropped]
        offset = 0
        for i in reversed(range(len(kept))):
            rows, pending = overlay._layout_group(
                kept[i], n_rows[i], col_w, None, 0, font, p["pad_h"], gap, counted=pending
            )
            result, rects = overlay._draw_rows(result, rows, spec.tags, *draw, y_offset=offset)
            if placed is not None:
                placed.extend(("tags", r) for r in rects)
            offset += n_rows[i] * pitch
    return result


# ── self-test: the options must differ, and the invariants must hold ─────────


def _self_test() -> int:
    from measure_pill_containment import TAG_SETS, badge_groups, check  # noqa: PLC0415

    cfg = ImageConfig(badge_size="desktop", normalize_portrait=False)
    fails = 0
    renders: dict[str, bytes] = {}
    for opt in OPTIONS:
        groups, rating = badge_groups(TAG_SETS["p50"], cfg)
        placed: list = []
        img = render_16x9(Image.new("RGBA", (1920, 1080), (60, 60, 60, 255)), groups, rating, cfg, opt, placed)
        renders[opt] = img.tobytes()
        print(f"{opt}: {len(placed)} pills, first rect {placed[0]}")
        if not placed or not any(k == "rating" for k, _ in placed):
            print(f"  FAIL: {opt} drew nothing or no rating")
            fails += 1
    if len(set(renders.values())) != len(OPTIONS):
        print("FAIL: two options rendered identically")
        fails += 1
    # Degenerate: no tags, no rating -> the base image unchanged.
    plain = Image.new("RGBA", (1920, 1080), (60, 60, 60, 255))
    for opt in OPTIONS:
        if render_16x9(plain, [], None, cfg, opt).tobytes() != plain.tobytes():
            print(f"FAIL: {opt} changed an image with nothing to draw")
            fails += 1
    # Scales with height, not width: a 1920x1080 and a 1280x720 frame draw the same
    # shape, 2/3 the size (rounded), and the same number of pills.
    groups, rating = badge_groups(TAG_SETS["p99"], cfg)
    for opt in OPTIONS:
        a: list = []
        b: list = []
        render_16x9(Image.new("RGBA", (1920, 1080)), groups, rating, cfg, opt, a)
        render_16x9(Image.new("RGBA", (1280, 720)), groups, rating, cfg, opt, b)
        if len(a) != len(b) or abs(a[0][1][3] * 2 / 3 - b[0][1][3]) > 2:
            print(f"FAIL: {opt} pill height {a[0][1][3]} @1080 vs {b[0][1][3]} @720 does not scale with height")
            fails += 1
    # No two pills of any option may intersect, any row (the band once overlapped).
    from itertools import combinations  # noqa: PLC0415

    from measure_pill_containment import intersects  # noqa: PLC0415

    for opt in OPTIONS:
        for name, spec in TAG_SETS.items():
            groups, rating = badge_groups(spec, cfg)
            placed = []
            render_16x9(Image.new("RGBA", (1920, 1080)), groups, rating, cfg, opt, placed)
            n = sum(intersects(a[1], b[1]) for a, b in combinations(placed, 2))
            if n:
                print(f"FAIL: option {opt} set {name}: {n} intersecting pill pairs")
                fails += 1
    # A probe that can fail: an impossible canvas must register as a violation.
    groups, rating = badge_groups(TAG_SETS["max"], cfg)
    from measure_pill_containment import Pill, Render  # noqa: PLC0415

    placed = []
    img = render_16x9(Image.new("RGBA", (120, 1080)), groups, rating, cfg, "B", placed)
    pills = [Pill(k, "#000000", "x", r) for k, r in placed]
    c = check(Render((120, 1080), layout_params(1080, cfg)["margin"], pills, img, groups, rating))
    if not (c["margin"] or c["off_canvas"] or c["tokens_hidden"]):
        print("FAIL: a 120x1080 canvas read as clean -- the census cannot detect a crossing or hiding")
        fails += 1
    # ...and the other direction: the same set on a real 16:9 frame reads clean.
    placed = []
    img = render_16x9(Image.new("RGBA", (1920, 1080)), groups, rating, cfg, "B", placed)
    pills = [Pill(k, "#000000", "x", r) for k, r in placed]
    c = check(Render((1920, 1080), layout_params(1080, cfg)["margin"], pills, img, groups, rating))
    if c["margin"] or c["off_canvas"] or c["rating_overlap"]:
        print("FAIL: option B on 1920x1080 reads as crossing:", c)
        fails += 1
    print("self-test:", "FAILED" if fails else "ok")
    return 1 if fails else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        raise SystemExit(_self_test())
    print(__doc__)
