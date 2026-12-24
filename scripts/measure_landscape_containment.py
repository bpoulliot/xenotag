#!/usr/bin/env python3
"""Census of the landscape (``Thumb``) badge layout: nothing crosses, overlaps or hides uncounted.

Roadmap U12, layout B. ``measure_pill_containment.py`` does this for posters; this
is the same three-way read (reported rectangles, pill text, painted pixels, all
through its ``check()``) of ``overlay.render_landscape_badges()``. One check is
added: on a landscape image several groups share a row, so EVERY pair of pills is
tested for overlap, not only pairs on different rows.

    python3 scripts/measure_landscape_containment.py --self-test
    python3 scripts/measure_landscape_containment.py                 # synthetic grid
    python3 scripts/measure_landscape_containment.py --db COPY.db --jobs 8

The grid is 4 tag sets x 6 canvases x 3 badge sizes x 16 corner pairs = 1,152
renders. ``--db`` renders every distinct tag set of a COPIED state.db (opened
read-only), default corners, at 1920x1080 and 1280x720, and weights each by the
items that carry it. It prints counts only, never a title. Both exit 1 on any
violation. Hiding is reported, not failed: two shared rows are the decided bound.
"""

from __future__ import annotations

import argparse
import itertools
import json
import multiprocessing
import sqlite3
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image  # noqa: E402

from app import overlay  # noqa: E402
from app.config import AppConfig, ImageConfig  # noqa: E402
from app.overlay import BadgeGroup  # noqa: E402
from app.pipeline import _make_badge_groups  # noqa: E402
from app.scanner import AudioTrack, MediaInfo, SubTrack  # noqa: E402
from scripts import measure_pill_containment as mpc  # noqa: E402

# The first two are the census's; 1000x562 is fanart.tv's size, 3840x2160 the
# largest seen; the last two (1000x426 scope, 640x480) are off 16:9 on purpose.
CANVASES = ((1920, 1080), (1280, 720), (1000, 562), (3840, 2160), (1000, 426), (640, 480))
CENSUS_CANVASES = CANVASES[:2]
VIOLATIONS = (*mpc.VIOLATIONS, "pair_overlap", "hook_mismatch")


def pair_overlaps(rects) -> int:
    return sum(mpc.intersects(a, b) for a, b in itertools.combinations(rects, 2))


def render(canvas, groups, rating, cfg) -> mpc.Render:
    """The real landscape render on a blank canvas, with what each pill says."""
    placed: list = []
    texts: list[tuple[str, str]] = []
    real = overlay._pill_tile

    def recording_tile(text, fill_hex, *rest):
        texts.append((text, fill_hex))
        return real(text, fill_hex, *rest)

    overlay._pill_tile = recording_tile
    try:
        blank = Image.new("RGBA", canvas, (0, 0, 0, 0))
        image = overlay.render_landscape_badges(blank, groups, rating, cfg, placed=placed)
    finally:
        overlay._pill_tile = real
    pills = [mpc.Pill(k, fill, text, tuple(r)) for (k, r), (text, fill) in zip(placed, texts, strict=True)]
    # The margin worked out here, by height, not read back from the renderer.
    margin = max(4, round(12 * round(canvas[1] * 1000 / 1080) / 1000))
    return mpc.Render(canvas, margin, pills, image, groups, rating)


def check(r: mpc.Render) -> dict:
    out = mpc.check(r)
    out["pair_overlap"] = pair_overlaps([p.rect for p in r.pills])
    out["tag_rows"] = len({p.rect[1] for p in r.pills if p.kind == "tags"})
    return out


def _grid_one(case) -> dict:
    canvas, size, bp, rp, tag_set = case
    cfg = ImageConfig(badge_size=size, badge_position=bp, rating_position=rp)
    groups, rating = mpc.badge_groups(mpc.TAG_SETS[tag_set], cfg)
    return {"canvas": canvas, "size": size, "weight": 1, **check(render(canvas, groups, rating, cfg))}


def grid_cases() -> list:
    return list(itertools.product(CANVASES, mpc.SIZES, mpc.CORNERS, mpc.CORNERS, mpc.TAG_SETS))


def _census_one(case) -> dict:
    canvas, size, labels, rating_labels, weight = case
    cfg = ImageConfig(badge_size=size)
    groups = [BadgeGroup(list(ls), fill) for ls, fill in labels]
    rating = BadgeGroup(list(rating_labels), cfg.rating_badge_color) if rating_labels else None
    return {"canvas": canvas, "size": size, "weight": weight, **check(render(canvas, groups, rating, cfg))}


def census_cases(db: str) -> list:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    cols = "resolution, video_codec, hdr_type, audio_tracks, subtitle_tracks, content_rating"
    sets: Counter = Counter()
    for row in con.execute(f"select {cols} from media_state"):  # noqa: S608 - constant columns
        info = MediaInfo(
            resolution=row["resolution"] or "unknown",
            languages=[],
            raw_audio_langs=[],
            video_codec=row["video_codec"],
            hdr_type=row["hdr_type"],
            audio_tracks=[
                AudioTrack(lang=t["lang"], codec=t["codec"]) for t in json.loads(row["audio_tracks"] or "[]")
            ],
            subtitle_tracks=[
                SubTrack(lang=t["lang"], format=t["format"], embedded=t.get("embedded", True))
                for t in json.loads(row["subtitle_tracks"] or "[]")
            ],
        )
        groups, rating = _make_badge_groups(info, row["content_rating"], AppConfig())
        key = (tuple((tuple(g.labels), g.fill_color) for g in groups), tuple(rating.labels) if rating else ())
        sets[key] += 1
    con.close()
    print(f"{sum(sets.values())} rows, {len(sets)} distinct tag sets")
    return [(c, s, labels, rl, n) for (labels, rl), n in sets.items() for c in CENSUS_CANVASES for s in mpc.SIZES]


def summarise(records: list[dict]) -> int:
    """Print one line per canvas and size; return how many renders violate anything."""
    print(f"renders: {len(records)}")
    for key in sorted({(r["canvas"], r["size"]) for r in records}):
        rs = [r for r in records if (r["canvas"], r["size"]) == key]
        total = lambda k, rs=rs: sum(r["weight"] * r[k] for r in rs)  # noqa: E731
        crossings = total("margin") + total("off_canvas") + total("drawn_margin")
        overlaps = total("pair_overlap") + total("rating_overlap")
        hiding = sum(r["weight"] for r in rs if r["tokens_hidden"])
        print(
            f"  {key[0][0]}x{key[0][1]} {key[1]:8s} items {sum(r['weight'] for r in rs):6d}  crossings {crossings}"
            f"  overlaps {overlaps}  miscounted {total('miscounted')}  items hiding {hiding}"
            f"  badges hidden {total('tokens_hidden')}/{total('tokens')}"
            f"  items losing a label {sum(r['weight'] for r in rs if r['dropped'])}"
            f"  most tag rows {max(r['tag_rows'] for r in rs)}"
        )
    bad = [r for r in records if any(r[k] for k in VIOLATIONS)]
    print(f"renders with a violation: {len(bad)}")
    if bad:
        print("first:", bad[0])
    return len(bad)


def self_test() -> int:
    failures = []

    def expect(cond: bool, msg: str) -> None:
        print(("  ok   " if cond else "  FAIL ") + msg)
        if not cond:
            failures.append(msg)

    cfg = ImageConfig()
    groups, rating = mpc.badge_groups(mpc.TAG_SETS["p50"], cfg)
    r = render((1920, 1080), groups, rating, cfg)
    c = check(r)
    expect(len(r.pills) == 5 and not any(c[k] for k in VIOLATIONS), f"a light tag set reads clean {c}")
    expect(check(render((1920, 1080), [], None, cfg))["pills"] == 0, "nothing to draw draws nothing")

    # Plants: each must be seen, and by the check that names it.
    def planted(**moved) -> dict:
        pills = [mpc.Pill(p.kind, p.fill, p.text, p.rect) for p in r.pills]
        for i, rect in moved.items():
            pills[int(i[1:])].rect = rect
        return check(mpc.Render(r.size, r.margin, pills, r.image, r.groups, r.rating))

    x, y, w, h = r.pills[1].rect
    expect(planted(p2=(x + 5, y, w, h))["pair_overlap"] > 0, "two pills overlapping on ONE row are seen")
    expect(planted(p1=(x - 1, y, w, h))["margin"] == 1, "a pill 1 px into the margin is seen")
    expect(planted(p3=(x, y - 200, w, h))["hook_mismatch"] > 0, "a rectangle where nothing was painted is seen")
    lost = check(mpc.Render(r.size, r.margin, r.pills[:-1], r.image, r.groups, r.rating))
    expect(lost["miscounted"] == 2, f"two badges missing with no +N are seen {lost['miscounted']}")
    groups, rating = mpc.badge_groups(mpc.TAG_SETS["max"], cfg)
    heavy = check(render((1920, 1080), groups, rating, cfg))
    expect(heavy["tokens_hidden"] > 0 and heavy["miscounted"] == 0, f"a heavy set hides, and counts it {heavy}")
    print("self-test:", "FAILED" if failures else "ok")
    return 1 if failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--db", default="", help="a COPY of state.db")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    one, cases = (_census_one, census_cases(args.db)) if args.db else (_grid_one, grid_cases())
    with multiprocessing.Pool(args.jobs) as pool:
        records = pool.map(one, cases, chunksize=32)
    return 1 if summarise(records) else 0


if __name__ == "__main__":
    raise SystemExit(main())
