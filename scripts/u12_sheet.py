#!/usr/bin/env python3
"""PROTOTYPE (roadmap U12): the 16:9 render sheet and the containment census.

    python3 scripts/u12_sheet.py census STATE_COPY.db CONFIG.yml OUT.json [--jobs N]
    python3 scripts/u12_sheet.py sheet  STATE_COPY.db CONFIG.yml PICKS.json CENSUS.json OUTDIR

* census -- every distinct tag set in a COPIED state.db (one render per distinct set:
  what a pill draws depends on nothing else), on blank 16:9 canvases, at every
  badge_size, through u12_layouts.render_16x9(), read three ways by
  measure_pill_containment.check() (rectangles, pill text, painted pixels).
* sheet -- PICKS.json lists ``{"file", "item_id"}``; each image is opened read-only,
  rendered at its own size under every option and written as JPEG beside sheet.html.
  Nothing is written to a library path.

CONFIG.yml supplies only its ``image:`` section (no secret lives there).
"""

from __future__ import annotations

import hashlib
import html
import itertools
import json
import multiprocessing
import os
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import measure_pill_containment as mpc  # noqa: E402
import u12_layouts as lay  # noqa: E402
import yaml  # noqa: E402
from PIL import Image  # noqa: E402

from app import overlay  # noqa: E402
from app.config import AppConfig, ImageConfig  # noqa: E402
from app.pipeline import _make_badge_groups  # noqa: E402
from app.scanner import AudioTrack, MediaInfo, SubTrack  # noqa: E402

SIZES = ("desktop", "tv", "tv_plus")
CANVASES = ((1920, 1080), (1280, 720))


def image_cfg(config_yml: str, **over) -> ImageConfig:
    img = (yaml.safe_load(open(config_yml)) or {}).get("image", {})
    img.update(over)
    return ImageConfig(**img)


def info_from_row(row: dict) -> MediaInfo:
    return MediaInfo(
        resolution=row["resolution"] or "unknown",
        languages=[],
        raw_audio_langs=[],
        video_codec=row["video_codec"],
        hdr_type=row["hdr_type"],
        audio_tracks=[AudioTrack(lang=t["lang"], codec=t["codec"]) for t in json.loads(row["audio_tracks"] or "[]")],
        subtitle_tracks=[
            SubTrack(lang=t["lang"], format=t["format"], embedded=t.get("embedded", True))
            for t in json.loads(row["subtitle_tracks"] or "[]")
        ],
    )


def load_rows(db: str) -> list[dict]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute("select * from media_state")]


def groups_for(row: dict, cfg: ImageConfig):
    return _make_badge_groups(info_from_row(row), row["content_rating"], AppConfig(image=cfg))


def signature(groups, rating) -> str:
    return hashlib.sha256(
        json.dumps([[g.labels, g.fill_color] for g in groups] + [rating.labels if rating else None]).encode()
    ).hexdigest()


# ── census ───────────────────────────────────────────────────────────────────


def render_checked(canvas, groups, rating, cfg, option):
    """One option's render with the rectangles, the pill text and the pixels read."""
    placed: list = []
    texts: list = []
    real = overlay._pill_tile

    def rec(text, fill_hex, *rest):
        texts.append((text, fill_hex))
        return real(text, fill_hex, *rest)

    overlay._pill_tile = rec
    try:
        image = lay.render_16x9(Image.new("RGBA", canvas, (0, 0, 0, 0)), groups, rating, cfg, option, placed)
    finally:
        overlay._pill_tile = real
    if len(texts) != len(placed):
        raise RuntimeError("hook and render disagree")
    pills = [mpc.Pill(k, f, t, tuple(r)) for (k, r), (t, f) in zip(placed, texts, strict=True)]
    margin = lay.layout_params(canvas[1], cfg)["margin"]
    c = mpc.check(mpc.Render(canvas, margin, pills, image, groups, rating))
    c["pair_overlap"] = pair_overlaps([r for _, r in placed])
    return c, placed


def pair_overlaps(rects) -> int:
    """Pairs of pills that intersect, ANY row. mpc.check() skips tag pills sharing a
    row (one group's pills sit side by side by construction); these layouts put
    several groups in one row, so that exemption would hide exactly the failure
    that matters (the first option C put its centre group on top of the right one)."""
    return sum(mpc.intersects(a, b) for a, b in itertools.combinations(rects, 2))


_WORK: dict = {}


def _census_one(args):
    sig, weight, rowdata, size, canvas, option = args
    cfg = _WORK["cfgs"][size]
    groups, rating = groups_for(rowdata, cfg)
    c, placed = render_checked(canvas, groups, rating, cfg, option)
    c.pop("hidden_by_fill", None)
    rows = len({r[1] for _, r in placed if _ == "tags"})
    c["tag_rows"] = rows
    tag_pills = [r for k, r in placed if k == "tags"]
    c["tag_bottom_band"] = max((r[1] + r[3] for r in tag_pills), default=0)
    return sig, weight, size, canvas, option, c


def _init(config_yml):
    _WORK["cfgs"] = {s: image_cfg(config_yml, badge_size=s, normalize_portrait=False) for s in SIZES}


def run_census(db: str, config_yml: str, out: str, jobs: int) -> None:
    rows = load_rows(db)
    cfg = image_cfg(config_yml, normalize_portrait=False)
    uniq: dict[str, tuple[int, dict]] = {}
    for r in rows:
        groups, rating = groups_for(r, cfg)
        s = signature(groups, rating)
        uniq[s] = (uniq[s][0] + 1, uniq[s][1]) if s in uniq else (1, r)
    print(f"{len(rows)} rows, {len(uniq)} distinct tag sets")
    tasks = [
        (sig, w, rd, size, canvas, opt)
        for (sig, (w, rd)), size, canvas, opt in itertools.product(uniq.items(), SIZES, CANVASES, lay.OPTIONS)
    ]
    with multiprocessing.Pool(jobs, initializer=_init, initargs=(config_yml,)) as pool:
        results = pool.map(_census_one, tasks, chunksize=64)
    records = [
        {"sig": s, "weight": w, "size": size, "canvas": list(canvas), "option": opt, **c}
        for s, w, size, canvas, opt, c in results
    ]
    json.dump({"rows": len(rows), "distinct": len(uniq), "records": records}, open(out, "w"))
    print("wrote", out, len(records))


VIOL = (
    "margin",
    "off_canvas",
    "rating_overlap",
    "tag_overlap",
    "pair_overlap",
    "drawn_margin",
    "miscounted",
    "ellipsis",
    "order",
)


def summarise_census(data: dict) -> dict:
    """Per (option, size, canvas): item counts weighted by how many rows share a set."""
    out: dict = {}
    cells: dict = defaultdict(list)
    for r in data["records"]:
        cells[(r["option"], r["size"], tuple(r["canvas"]))].append(r)
    for key, rs in cells.items():
        tot = sum(r["weight"] for r in rs)
        out[key] = {
            "items": tot,
            "violating": sum(r["weight"] for r in rs if any(r[k] for k in VIOL)),
            "crossings": sum(r["weight"] for r in rs if r["margin"] or r["off_canvas"] or r["drawn_margin"]),
            "overlaps": sum(r["weight"] for r in rs if r["rating_overlap"] or r["tag_overlap"] or r["pair_overlap"]),
            "miscounted": sum(r["weight"] for r in rs if r["miscounted"]),
            "hook_mismatch": sum(r["weight"] for r in rs if r["hook_mismatch"]),
            "hiding_items": sum(r["weight"] for r in rs if r["tokens_hidden"]),
            "dropped_items": sum(r["weight"] for r in rs if r["dropped"]),
            "badges": sum(r["weight"] * r["tokens"] for r in rs),
            "hidden": sum(r["weight"] * r["tokens_hidden"] for r in rs),
            "counted": sum(r["weight"] * r["counted"] for r in rs),
            "max_hidden": max((r["tokens_hidden"] for r in rs), default=0),
            "bottom_band_px_max": max((r["tag_bottom_band"] for r in rs), default=0),
            "tag_rows_max": max((r["tag_rows"] for r in rs), default=0),
        }
    return out


# ── the sheet ────────────────────────────────────────────────────────────────

THUMB_W = 640


def build_sheet(db, config_yml, picks_json, census_json, outdir):
    rows = {r["item_id"]: r for r in load_rows(db)}
    picks = json.load(open(picks_json))
    cfg = image_cfg(config_yml, normalize_portrait=False)
    out = Path(outdir)
    (out / "png").mkdir(parents=True, exist_ok=True)
    census = summarise_census(json.load(open(census_json)))
    body = []
    colstats = {o: {"pills": 0, "hidden": 0, "bad": 0} for o in lay.OPTIONS}
    for n, pk in enumerate(picks, 1):
        row = rows[pk["item_id"]]
        groups, rating = groups_for(row, cfg)
        with Image.open(pk["file"]) as src:  # read-only
            im = src.convert("RGB")
        w, h = im.size
        cells = []
        for opt in lay.OPTIONS:
            c, placed = render_checked((w, h), groups, rating, cfg, opt)
            base = im.convert("RGBA")
            render = lay.render_16x9(base, groups, rating, cfg, opt, [])
            name = f"{n:02d}-{opt}.jpg"
            big = render.convert("RGB")
            if big.width > 1920:
                big = big.resize((1920, round(1920 * big.height / big.width)), Image.LANCZOS)
            big.save(out / "png" / name, quality=90)
            sm = big.resize((THUMB_W, round(THUMB_W * big.height / big.width)), Image.LANCZOS)
            sm.save(out / "png" / f"{n:02d}-{opt}-s.jpg", quality=88)
            hidden = c["tokens_hidden"]
            ok = not any(c[k] for k in VIOL)
            colstats[opt]["pills"] += c["pills"]
            colstats[opt]["hidden"] += hidden
            colstats[opt]["bad"] += not ok
            cells.append(
                f'<td><a href="png/{name}"><img src="png/{n:02d}-{opt}-s.jpg" width="{THUMB_W}"></a>'
                f'<div class="cap">{c["pills"]} pills · {hidden} of {c["tokens"]} badges not drawn'
                f'{"" if hidden == c["counted"] else " (+N says " + str(c["counted"]) + ")"}'
                f' · crossings {c["margin"] + c["off_canvas"]}</div></td>'
            )
        subs = len(json.loads(row["subtitle_tracks"] or "[]"))
        aud = len(json.loads(row["audio_tracks"] or "[]"))
        title = html.escape(os.path.basename(os.path.dirname(pk["file"])))
        body.append(
            f'<tr><th><b>{n}</b><br>{html.escape(pk["note"])}<br>{pk["kind"]} {w}x{h}<br>'
            f"{subs} sub / {aud} audio tracks<br><small>{title}</small></th>{''.join(cells)}</tr>"
        )
    head = "".join(f"<th>{o}<br><small>{html.escape(lay.SPECS[o].title)}</small></th>" for o in lay.OPTIONS)
    foot = []
    for size in SIZES:
        for canvas in CANVASES:
            cells = []
            for o in lay.OPTIONS:
                s = census[(o, size, canvas)]
                cells.append(
                    f"<td>{s['items']} items: crossings {s['crossings']}, overlaps {s['overlaps']}, "
                    f"hiding {s['hiding_items']} ({s['hidden']}/{s['badges']} badges), "
                    f"+N miscounted {s['miscounted']}, most tag rows {s['tag_rows_max']}</td>"
                )
            foot.append(f"<tr><th>census · {size} · {canvas[0]}x{canvas[1]}</th>{''.join(cells)}</tr>")
    page = f"""<!doctype html><meta charset="utf-8"><title>U12 16:9 layout options</title>
<style>body{{font:13px sans-serif;background:#161616;color:#ddd}}table{{border-collapse:collapse}}
td,th{{vertical-align:top;padding:4px;border:1px solid #333}}th{{text-align:left;max-width:200px}}
.cap{{color:#9ab;font-size:12px}}img{{display:block}}small{{color:#888}}</style>
<h2>U12: pills on the 16:9 Thumb — layout options (prototype renders, nothing written to the library)</h2>
<p>badge_size {cfg.badge_size}, opacity {cfg.badge_opacity}, the production palette; pill size scaled to image
height. Click a cell for the full-size render. Census rows at the bottom: every distinct tag set in a copy of
production's state.db, rendered on blank 16:9 canvases.</p>
<table><tr><th></th>{head}</tr>{"".join(body)}{"".join(foot)}</table>"""
    (out / "sheet.html").write_text(page)
    json.dump({k: v for k, v in colstats.items()}, open(out / "colstats.json", "w"))
    print("wrote", out / "sheet.html")


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "census":
        jobs = int(sys.argv[sys.argv.index("--jobs") + 1]) if "--jobs" in sys.argv else 8
        run_census(sys.argv[2], sys.argv[3], sys.argv[4], jobs)
    elif cmd == "sheet":
        build_sheet(*sys.argv[2:7])
    else:
        raise SystemExit(__doc__)
