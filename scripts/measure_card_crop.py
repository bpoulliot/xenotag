#!/usr/bin/env python3
"""B35 probe: do production's posters keep their pills inside what a Jellyfin card shows?

Roadmap B35. Two questions, two instruments, both read-only:

``--files`` -- is any pill drawn across the edge of the image FILE? For each poster
    in the index (``media_state.image_path``) it rebuilds the base xenotag renders
    from (the ``.orig`` backup, padded to 2:3 exactly as ``apply_overlay()`` pads),
    diffs the live poster against it, keeps the changed pixels that sit within
    ``TOL`` of a pill fill colour, opens that mask 3x3 (a pill is a solid block;
    JPEG speckle in busy art is not), and counts pill pixels inside the edge band
    (half the layout margin). Needs numpy (not in the image: run it on the host).

``--cards`` -- does the card a client draws cut a pill? jellyfin-web (12.2 and 12.4,
    ``cardBuilder``: ``coverImage = |aspect - 2/3| / (2/3) <= 0.2``, CSS
    ``.coveredImage{background-size:cover; background-position:50%}``) shows any
    poster within 20% of 2:3 as a centred 2:3 crop. Pills sit ``margin`` px from the
    file's edge, so a crop wider than the margin cuts them. Geometry only: the file
    size and ``overlay._compute_layout_params()``'s margin. That is the layout every
    poster had before the B35 fix, which lays out inside the crop: run on a library
    repainted since, this counts the posters the fix moved, not posters still cut.

``--inset-cost`` -- for the posters ``--cards`` flags, how many would hide one more
    badge if the layout were laid out on the visible 2:3 region instead of the file
    (option a') or only inset into it, pill size unchanged (option a). Needs the app:
    run it in a throwaway container of the production image with the repo on
    PYTHONPATH (it imports ``measure_pill_containment``). It compares against the
    renderer it imports, so it needs one from before the B35 fix (v1.14.0 or older);
    on a fixed one "now" already is a'.

``--self-test`` -- plants a crossing and a clean poster for ``--files`` and a cut and
    an uncut card for ``--cards``, and hard-fails unless each is read both ways.

Library titles never reach stdout: rows are keyed by item id. The JSON written to
``--out`` holds file paths, so ``--out`` belongs in a run directory, not the repo.

    python3 scripts/measure_card_crop.py --self-test
    python3 scripts/measure_card_crop.py --cards --db COPY/state.db --media-map /media=/mnt/media --out RUN
    python3 scripts/measure_card_crop.py --files --db COPY/state.db --media-map /media=/mnt/media \\
        --config /path/config.yml --out RUN
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

# The fill colours this probe looks for: prod's, as read from its config.yml on
# 2026-12-06. ``--config`` replaces them with the file's own image.*_badge_color.
FILLS = {"video": "#203a30", "audio": "#312c4c", "sub": "#50532f", "rating": "#73485b"}
TOL = 18  # max per-channel |poster - fill| for a pill pixel (JPEG q92 noise)
DIFF = 30  # min summed |poster - base| for a changed pixel
CARD_ASPECT = 2 / 3
COVER_TOLERANCE = 0.2  # jellyfin-web: cover when |a - card| / card <= 0.2
PAD_TOLERANCE = 0.05  # apply_overlay(): normalize_portrait pads only when w/h > 2/3 + 0.05
GLOW_REACH = 4  # px of halo past the pill edge that reads as part of the badge (_GLOW_EXPAND)


def margin_for(width: int) -> int:
    """``overlay._compute_layout_params()``'s margin (``_REFERENCE_WIDTH`` 1000)."""
    return max(4, round(12 * width / 1000))


def _hex(c: str) -> tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


# ── --cards: geometry of the jellyfin-web card crop ─────────────────────────


def card_crop(width: int, height: int) -> tuple[str, float] | None:
    """(axis, px cropped per side) of a centred 2:3 cover crop; None when the card
    shows the poster contained (outside the 20% cover tolerance)."""
    a = width / height
    if abs(a - CARD_ASPECT) / CARD_ASPECT > COVER_TOLERANCE:
        return None
    if a > CARD_ASPECT:
        return "x", (width - height * CARD_ASPECT) / 2
    return "y", (height - width / CARD_ASPECT) / 2


def card_class(width: int, height: int) -> tuple[str, str, float]:
    """How the card treats the pills a file holds at the layout margin.

    fill_cut      the crop is wider than the margin: pill fill is cut off
    glow_cut      pill intact, its halo cut: the pill sits on the card's edge
    margin_eaten  the crop eats part of the margin, the halo survives
    ok            no crop (exact 2:3) or no cover
    """
    crop = card_crop(width, height)
    if crop is None:
        return "not_covered", "", 0.0
    axis, c = crop
    m = margin_for(width)
    if c > m:
        cls = "fill_cut"
    elif c > m - GLOW_REACH:
        cls = "glow_cut"
    elif c >= 1:
        cls = "margin_eaten"
    else:
        cls = "ok"
    return cls, axis, c


# ── --files: pill pixels at the edge of the file ────────────────────────────


def _pad_to_portrait(img: Image.Image) -> Image.Image:
    """A copy of ``overlay._pad_to_portrait()``, so ``--files`` runs without the app."""
    w, h = img.size
    th = round(w / CARD_ASPECT)
    if th <= h:
        return img
    ph = th - h
    sh = min(h, max(4, round(h * 0.05)))
    strip = img.crop((0, h - sh, w, h)).resize((w, ph), Image.LANCZOS)
    strip = strip.filter(ImageFilter.GaussianBlur(radius=max(8, ph // 6)))
    c = Image.new("RGBA", (w, th), (0, 0, 0, 255))
    c.paste(img, (0, 0))
    c.paste(strip, (0, h))
    return c


def _opening(m, k: int):
    """Morphological opening with a k x k square: keep pixels inside a fully-set window."""
    import numpy as np

    c = np.pad(m.astype(np.int32), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    full = (c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]) == k * k
    out = np.zeros_like(m)
    for dy in range(k):
        for dx in range(k):
            out[dy : dy + full.shape[0], dx : dx + full.shape[1]] |= full
    return out


def analyse(poster: Image.Image, base: Image.Image | None, fills: dict[str, str] = FILLS) -> dict:
    """Pill pixels in ``poster`` (RGB) that ``base`` (RGB, same size) does not have,
    and how many rows/columns of them sit in the edge band."""
    import numpy as np

    a = np.asarray(poster.convert("RGB"), np.int16)
    h, w = a.shape[:2]
    mg = margin_for(w)
    fm = np.zeros((h, w), bool)
    for col in fills.values():
        fm |= (np.abs(a - np.array(_hex(col), np.int16)) <= TOL).all(axis=2)
    res: dict = {"W": w, "H": h, "margin": mg, "changed_frac": None}
    if base is not None and base.size == poster.size:
        changed = np.abs(a - np.asarray(base.convert("RGB"), np.int16)).sum(axis=2) >= DIFF
        res["changed_frac"] = float(changed.mean())
        fm &= changed
    pm = _opening(fm, 3)
    res["pill_px"] = int(pm.sum())
    band = max(1, mg // 2)
    rows, cols = pm.sum(axis=1), pm.sum(axis=0)
    res["band_edges"] = {
        "left": int((cols[:band] >= 3).sum()),
        "right": int((cols[-band:] >= 3).sum()),
        "top": int((rows[:band] >= 3).sum()),
        "bottom": int((rows[-band:] >= 3).sum()),
    }
    ys, xs = np.nonzero(pm)
    if len(xs):
        res["dist"] = {
            "left": int(xs.min()),
            "top": int(ys.min()),
            "right": int(w - 1 - xs.max()),
            "bottom": int(h - 1 - ys.max()),
        }
    res["crossing"] = any(res["band_edges"].values())
    return res


def _probe_file(args: tuple[str, str, dict]) -> dict:
    item, path, fills = args
    try:
        poster = Image.open(path).convert("RGB")
        base = None
        if os.path.exists(path + ".orig"):
            o = Image.open(path + ".orig").convert("RGBA")
            if o.size[0] / o.size[1] > CARD_ASPECT + PAD_TOLERANCE:
                o = _pad_to_portrait(o)
            base = o.convert("RGB")
        r = analyse(poster, base, fills)
        r["has_orig"] = base is not None
    except Exception as exc:  # a broken file is a finding, not a crash
        r = {"error": repr(exc), "crossing": False}
    r["item"] = item
    return r


# ── index rows ──────────────────────────────────────────────────────────────


def _rows(db: Path, media_map: tuple[str, str]) -> list[tuple[str, str, str]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        q = "select item_id, image_path, last_scanned from media_state where image_path is not null and image_path != ''"
        out = []
        for item, path, last in con.execute(q):
            if media_map[0] and path.startswith(media_map[0]):
                path = media_map[1] + path[len(media_map[0]) :]
            out.append((item, path, last or ""))
        return out
    finally:
        con.close()


def _fills_from_config(path: Path) -> dict[str, str]:
    import yaml

    img = (yaml.safe_load(path.read_text()) or {}).get("image", {})
    keys = {"video": "video_badge_color", "audio": "audio_badge_color", "sub": "sub_badge_color"}
    keys["rating"] = "rating_badge_color"
    return {k: str(img.get(v, FILLS[k])).lower() for k, v in keys.items()}


def run_cards(db: Path, media_map: tuple[str, str], out: Path) -> None:
    records, counts = [], Counter()
    for item, path, last in _rows(db, media_map):
        try:
            with Image.open(path) as im:
                w, h = im.size
        except OSError:
            counts["unreadable"] += 1
            continue
        cls, axis, c = card_class(w, h)
        counts[cls] += 1
        if axis:
            counts[f"{cls}:{axis}"] += 1
        records.append(dict(item=item, path=path, W=w, H=h, cls=cls, axis=axis, crop_px=round(c, 1), last=last))
    (out / "card-crop.json").write_text(json.dumps(records))
    print(f"posters {len(records)}; " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


def run_files(db: Path, media_map: tuple[str, str], fills: dict[str, str], out: Path, workers: int) -> None:
    jobs = [(item, path, fills) for item, path, _ in _rows(db, media_map) if os.path.exists(path)]
    with ProcessPoolExecutor(workers) as ex:
        res = list(ex.map(_probe_file, jobs, chunksize=8))
    (out / "file-edge.json").write_text(json.dumps(res))
    c = Counter(
        "error" if "error" in r else "no_pill" if r["pill_px"] == 0 else "crossing" if r["crossing"] else "clean"
        for r in res
    )
    print(f"posters {len(res)}; " + ", ".join(f"{k} {v}" for k, v in sorted(c.items())))
    print("crossing items (verify each by eye; the band test is a screen, not a verdict):")
    for r in res:
        if r.get("crossing"):
            print(" ", r["item"], r["W"], r["H"], r["band_edges"])


def run_inset_cost(db: Path, out: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import measure_pill_containment as mpc  # noqa: E402  (needs the app on sys.path)

    from app.config import AppConfig, ImageConfig
    from app.pipeline import _make_badge_groups, _read_only_session, _tracks_from_row
    from app.scanner import MediaInfo
    from app.state import MediaState

    crop = {
        r["item"]: r for r in json.loads((out / "card-crop.json").read_text()) if r["cls"] not in ("ok", "not_covered")
    }
    cfg = ImageConfig(badge_size="desktop", badge_position="bottom-left", rating_position="top-left")
    session = _read_only_session(db)
    c = Counter()
    original = mpc.overlay._compute_layout_params
    for row in session.query(MediaState).filter(MediaState.item_id.in_(list(crop))).all():
        r = crop[row.item_id]
        w, h = r["W"], r["H"]
        vis = (round(h * CARD_ASPECT), h) if r["axis"] == "x" else (w, round(w / CARD_ASPECT))
        audio, subs = _tracks_from_row(row)
        info = MediaInfo(
            resolution=row.resolution or "",
            languages=[],
            raw_audio_langs=[],
            video_codec=row.video_codec,
            hdr_type=row.hdr_type,
            audio_tracks=audio,
            subtitle_tracks=subs,
        )
        groups, rating = _make_badge_groups(info, row.content_rating, AppConfig(image=cfg))
        if not groups and not rating:
            continue
        c["items"] += 1
        now = mpc.check(mpc.render((w, h), groups, rating, cfg))
        a_prime = mpc.check(mpc.render(vis, groups, rating, cfg))
        mpc.overlay._compute_layout_params = lambda _w, k, _full=w: original(_full, k)
        try:
            a_inset = mpc.check(mpc.render(vis, groups, rating, cfg))
        finally:
            mpc.overlay._compute_layout_params = original
        c["hiding_now"] += bool(now["tokens_hidden"] or now["dropped"])
        for name, x in (("a", a_inset), ("a_prime", a_prime)):
            c[f"hiding_{name}"] += bool(x["tokens_hidden"] or x["dropped"])
            c[f"hides_more_{name}"] += x["tokens_hidden"] > now["tokens_hidden"] or x["dropped"] > now["dropped"]
            c[f"violations_{name}"] += any(x[k] for k in mpc.VIOLATIONS)
    session.close()
    print(dict(c))


# ── self-test ───────────────────────────────────────────────────────────────


def self_test() -> int:
    fails: list[str] = []

    def check(name: str, ok: bool) -> None:
        print(("PASS " if ok else "FAIL ") + name)
        if not ok:
            fails.append(name)

    # --cards, both ways, on real production sizes.
    check("2:3 1000x1500 is ok", card_class(1000, 1500)[0] == "ok")
    check("2000x3000 is ok", card_class(2000, 3000)[0] == "ok")
    check("1000x1426 (0.701, unpadded) cuts the fill", card_class(1000, 1426)[:2] == ("fill_cut", "x"))
    check("932x1568 (0.594) cuts the fill top and bottom", card_class(932, 1568)[:2] == ("fill_cut", "y"))
    check("680x1000 (0.68) cuts the halo only", card_class(680, 1000)[0] == "glow_cut")
    check("16:9 is not covered", card_class(1920, 1080)[0] == "not_covered")
    check("0.5 is not covered", card_class(500, 1000)[0] == "not_covered")
    check("a padded 16:9 is 2:3 again", card_class(1920, 2880)[0] == "ok")

    try:
        import numpy as np
    except ImportError:
        print("SKIP --files self-test: numpy is not installed")
    else:
        rng = np.random.default_rng(7)
        w, h = 1000, 1500
        base = Image.fromarray(rng.integers(90, 255, (h, w, 3), dtype=np.uint8)).filter(ImageFilter.GaussianBlur(3))
        mg = margin_for(w)

        def jpeg(im: Image.Image) -> Image.Image:
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=92)
            buf.seek(0)
            return Image.open(buf).convert("RGB")

        def pills(rects, img: Image.Image) -> Image.Image:
            im = img.copy()
            d = ImageDraw.Draw(im)
            for x, y, pw, ph, kind in rects:
                d.rounded_rectangle([x, y, x + pw, y + ph], radius=7, fill=_hex(FILLS[kind]))
                d.text((x + 10, y + 10), "xt", fill=(255, 255, 255))
            return im

        clean = analyse(jpeg(pills([(mg, h - mg - 60, 180, 60, "video"), (mg, mg, 100, 60, "rating")], base)), base)
        check("--files: clean pills are found", clean["pill_px"] > 1000)
        check("--files: clean pills do not cross", not clean["crossing"])
        bottom = analyse(jpeg(pills([(mg, h - 40, 180, 60, "audio")], base)), base)
        check("--files: a pill across the bottom edge crosses", bottom["band_edges"]["bottom"] > 0)
        right = analyse(jpeg(pills([(w - 100, h - mg - 60, 180, 60, "sub")], base)), base)
        check("--files: a pill across the right edge crosses", right["band_edges"]["right"] > 0)
        same = analyse(jpeg(base), base)
        check("--files: a poster equal to its base has no pill pixels", same["pill_px"] == 0)
        art = jpeg(pills([(0, 0, w, 80, "video")], base))  # fill-coloured ART at the edge
        check("--files: fill-coloured art in the base is not a pill", analyse(jpeg(art), art)["pill_px"] == 0)
        both = analyse(jpeg(pills([(mg, h - mg - 60, 180, 60, "video")], art)), art)
        check("--files: art band + a clean pill does not cross", not both["crossing"] and both["pill_px"] > 1000)

    print("SELF-TEST " + ("FAILED" if fails else "OK"))
    return 1 if fails else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--cards", action="store_true")
    ap.add_argument("--files", action="store_true")
    ap.add_argument("--inset-cost", action="store_true")
    ap.add_argument("--db", type=Path, help="a COPY of state.db (opened read-only)")
    ap.add_argument("--media-map", default="", help="FROM=TO prefix rewrite for image_path, e.g. /media=/mnt/media")
    ap.add_argument("--config", type=Path, help="config.yml to read the fill colours from (--files)")
    ap.add_argument("--out", type=Path, help="run directory for the JSON (holds file paths: never the repo)")
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not (a.db and a.out):
        ap.error("--db and --out are required")
    a.out.mkdir(parents=True, exist_ok=True)
    mm = tuple(a.media_map.split("=", 1)) if a.media_map else ("", "")
    if a.cards:
        run_cards(a.db, mm, a.out)
    if a.files:
        run_files(a.db, mm, _fills_from_config(a.config) if a.config else FILLS, a.out, a.workers)
    if a.inset_cost:
        run_inset_cost(a.db, a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
