"""Roadmap B35, decision (a'): pills are laid out inside what a Jellyfin card shows.

jellyfin-web shows a poster within 20% of 2:3 as a centred 2:3 crop, so a pill at
the FILE's margin was cut off on a poster that is not exactly 2:3. The layout now
belongs to that crop. The crop boxes below are worked out by hand, not read from
the renderer; the probe's ``check()`` judges each pill against its own copy of
jellyfin-web's rule (``scripts/measure_card_crop.py``).
"""

from __future__ import annotations

import itertools

import pytest
from PIL import Image, ImageChops

from app.config import ImageConfig
from app.overlay import apply_overlay, render_badge_groups
from scripts.measure_pill_containment import CORNERS, SIZES, TAG_SETS, VIOLATIONS, badge_groups, check, render

# Production's layout settings when B35 was measured.
PROD = {"badge_size": "desktop", "badge_position": "bottom-left", "rating_position": "top-left"}

# (file size, the box of it a card shows)
CROPPED = [
    ((1000, 1426), (24, 0, 951, 1426)),  # 0.701, unpadded by normalize_portrait: 24.67 px a side
    ((932, 1568), (0, 85, 932, 1398)),  # 0.594: the bottom row sat wholly below the card
    ((680, 1000), (6, 0, 667, 1000)),  # TVDB's size: the halo was cut
]


def _art(w: int, h: int) -> Image.Image:
    """Synthetic art that differs everywhere, light on top and dark below."""
    ramp = Image.linear_gradient("L").resize((w, h))
    return Image.merge("RGB", (ImageChops.invert(ramp), ramp.rotate(180), ramp)).convert("RGBA")


@pytest.mark.parametrize("tag_set", list(TAG_SETS))
@pytest.mark.parametrize("size,box", CROPPED)
def test_every_pill_is_inside_the_card(size, box, tag_set):
    cfg = ImageConfig(**PROD)
    groups, rating = badge_groups(TAG_SETS[tag_set], cfg)
    r = render(size, groups, rating, cfg)
    c = check(r)
    assert r.pills
    assert not {k: c[k] for k in (*VIOLATIONS, "hook_mismatch") if c[k]}, c
    # Not merely inside: the card keeps the margin a 2:3 poster of its size has.
    x0, y0, w, h = box
    for p in r.pills:
        x, y, pw, ph = p.rect
        assert x >= x0 + r.margin and x + pw <= x0 + w - r.margin, p
        assert y >= y0 + r.margin and y + ph <= y0 + h - r.margin, p


@pytest.mark.parametrize("adapt", [False, True])
@pytest.mark.parametrize("size,box", CROPPED)
def test_the_card_shows_what_a_2x3_poster_shows(size, box, adapt):
    """Cropped to the card, the file is byte-identical to a render of the cropped art."""
    x0, y0, w, h = box
    crop = (x0, y0, x0 + w, y0 + h)
    art = _art(*size)
    for (bp, rp), badge_size in itertools.product(itertools.product(CORNERS, CORNERS), SIZES):
        cfg = ImageConfig(
            badge_size=badge_size,
            badge_position=bp,
            rating_position=rp,
            adapt_badge_colors=adapt,
            badge_opacity=0.65 if adapt else 1.0,
        )
        groups, rating = badge_groups(TAG_SETS["p99"], cfg)
        got = render_badge_groups(art.copy(), groups, rating, cfg)
        assert got.size == size
        want = render_badge_groups(art.crop(crop), groups, rating, cfg)
        assert got.crop(crop).tobytes() == want.tobytes(), (bp, rp, badge_size)


@pytest.mark.parametrize(
    "size",
    [
        (1000, 1500),
        (2000, 3000),
        (853, 1280),  # 2:3 rounded to whole pixels: under 1 px a side is no crop
        (500, 1000),  # 0.5 and 1:1: outside the 20%, the card shows the whole file
        (1000, 1000),
    ],
)
def test_a_poster_no_card_crops_keeps_the_file_margin(size):
    cfg = ImageConfig(**PROD, normalize_portrait=False)
    groups, rating = badge_groups(TAG_SETS["p50"], cfg)
    r = render(size, groups, rating, cfg)
    margin = max(4, round(12 * size[0] / 1000))
    assert min(p.rect[0] for p in r.pills) == margin
    assert min(p.rect[1] for p in r.pills) == margin
    assert max(p.rect[1] + p.rect[3] for p in r.pills) == size[1] - margin


@pytest.mark.parametrize("size,box", CROPPED)
def test_apply_overlay_paints_inside_the_card_and_keeps_the_art(tmp_path, size, box):
    """The scan's own path. On a white poster the white halo leaves no trace, so
    every changed pixel is a pill's."""
    poster = tmp_path / "poster.jpg"
    Image.new("RGB", size, "white").save(poster, quality=95)
    original = poster.read_bytes()
    cfg = ImageConfig(**PROD)
    groups, rating = badge_groups(TAG_SETS["p99"], cfg)
    assert apply_overlay(tmp_path, groups, rating, cfg) == poster
    assert (tmp_path / "poster.jpg.orig").read_bytes() == original
    with Image.open(poster) as im:
        assert im.size == size
        painted = im.convert("L").point(lambda v: 255 if v < 200 else 0).getbbox()
    x0, y0, w, h = box
    assert painted is not None
    assert painted[0] >= x0 and painted[1] >= y0 and painted[2] <= x0 + w and painted[3] <= y0 + h, painted
