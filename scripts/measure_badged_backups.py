#!/usr/bin/env python3
"""B36 probe: which poster backups (``.orig``) already carry xenotag's pills?

Roadmap B36. ``apply_overlay()`` renders from ``<poster>.orig``. If that backup
was taken from a poster xenotag had already painted, every render draws new
pills over the old ones for good. Since B36's fix xenotag marks what it paints
(``overlay.PAINTED_MARKER``) and refuses such a backup; this probe finds the
ones made before the marker existed, by their pixels. Read-only.

For each poster in the index (``media_state.image_path``) it reads the backup,
or the poster itself when there is no backup, and measures the share of pixels
within ``TOL`` of each pill fill: the video, audio and subtitle fills in the
bottom band (rows 80-100 %, columns 0-60 %), the rating fill in the top band
(rows 0-8 %, columns 0-50 %). A file is flagged when at least ``MIN_FILLS`` of
the four bands each pass ``MIN_SHARE``. One fill alone is not enough: poster
art can hold one solid colour, it does not hold three of xenotag's at once.
Measured on production 2026-12-07: 150 of 8,968 backups flagged, and every one
was badged by eye; raising MIN_SHARE from 0.005 to 0.02 changes the count by 6.

Fills come from ``--config`` (``image.*_badge_color``), else ImageConfig's
defaults. A file painted with other colours (an older palette) is missed.
Pillow only, so it runs in the production image or on the host.

``--self-test`` paints a synthetic poster with the real ``apply_overlay()`` and
hard-fails unless the painted poster is flagged, its clean backup is not, and
art holding one fill colour is not.

Library titles never reach stdout. The JSON written to ``--out`` holds file
paths, so ``--out`` belongs in a run directory, not the repo.

    python3 scripts/measure_badged_backups.py --self-test
    python3 scripts/measure_badged_backups.py --db COPY/state.db --media-map /media=/mnt/media \\
        --config /path/config.yml --out RUN
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageChops  # noqa: E402

TOL = 6
MIN_SHARE = 0.01
MIN_FILLS = 2
FILL_KEYS = ("video_badge_color", "audio_badge_color", "sub_badge_color", "rating_badge_color")


def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def fills_from(config: Path | None) -> list[tuple[int, int, int]]:
    from app.config import ImageConfig

    img = ImageConfig()
    if config is not None:
        import yaml

        img = ImageConfig(**(yaml.safe_load(config.read_text()) or {}).get("image", {}))
    return [_hex(getattr(img, k)) for k in FILL_KEYS]


def shares(path: Path, fills: list[tuple[int, int, int]]) -> list[float]:
    """Share of pixels near each fill, in that fill's band (rating: top; the rest: bottom)."""
    im = Image.open(path).convert("RGB")
    w, h = im.size
    bottom = im.crop((0, int(h * 0.8), int(w * 0.6), h))
    top = im.crop((0, 0, int(w * 0.5), int(h * 0.08)))
    out = []
    for i, f in enumerate(fills):
        band = top if i == 3 else bottom
        diff = ImageChops.difference(band, Image.new("RGB", band.size, f))
        r, g, b = diff.split()
        near = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v <= TOL else 0)
        out.append(near.histogram()[255] / (band.size[0] * band.size[1]))
    return out


def badged(s: list[float]) -> bool:
    return sum(x > MIN_SHARE for x in s) >= MIN_FILLS


def _one(job):
    image_path, local, fills = job
    p = Path(local)
    backup = p.with_name(p.name + ".orig")
    target = backup if backup.exists() else p
    try:
        s = shares(target, fills)
    except Exception as exc:  # unreadable: report, never flag
        return {"image_path": image_path, "file": str(target), "error": type(exc).__name__}
    return {
        "image_path": image_path,
        "file": str(target),
        "has_orig": backup.exists(),
        "shares": s,
        "badged": badged(s),
    }


def census(db: Path, media_map: str, fills, workers: int) -> list[dict]:
    src, _, dst = media_map.partition("=")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    paths = sorted({r[0] for r in con.execute("select image_path from media_state where image_path is not null")})
    jobs = []
    for ip in paths:
        local = dst + ip[len(src) :] if src and ip.startswith(src) else ip
        if Path(local).exists():
            jobs.append((ip, local, fills))
    with Pool(workers) as pool:
        return pool.map(_one, jobs, chunksize=20)


def self_test() -> int:
    from app import pipeline
    from app.config import AppConfig, ImageConfig
    from app.overlay import apply_overlay
    from app.scanner import AudioTrack, MediaInfo, SubTrack

    fills = fills_from(None)
    info = MediaInfo(
        resolution="1080p",
        languages=["EN"],
        raw_audio_langs=["eng"],
        video_codec="H.265",
        hdr_type=None,
        audio_tracks=[AudioTrack(lang="EN", codec="AAC")],
        subtitle_tracks=[SubTrack(lang="EN", format="SRT", embedded=False)],
    )
    groups, rating = pipeline._make_badge_groups(info, "R", AppConfig())
    ok = True
    with tempfile.TemporaryDirectory() as d:
        folder = Path(d)
        Image.new("RGB", (1000, 1500), (200, 190, 180)).save(folder / "poster.jpg", "JPEG")
        apply_overlay(folder, groups, rating, ImageConfig())
        cases = {
            "painted poster": (folder / "poster.jpg", True),
            "its clean backup": (folder / "poster.jpg.orig", False),
        }
        art = Image.new("RGB", (1000, 1500), (200, 190, 180))
        art.paste(fills[0], (0, 1200, 600, 1500))  # art in ONE fill colour across the whole band
        art.save(folder / "art.jpg", "JPEG")
        cases["art in one fill colour"] = (folder / "art.jpg", False)
        for name, (path, want) in cases.items():
            s = shares(path, fills)
            got = badged(s)
            print(f"{'ok  ' if got == want else 'FAIL'} {name}: badged={got} shares={[round(x, 4) for x in s]}")
            ok &= got == want
    print("self-test", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--db", type=Path, help="a COPY of state.db (opened read-only)")
    ap.add_argument("--media-map", default="", help="FROM=TO prefix rewrite for image_path, e.g. /media=/mnt/media")
    ap.add_argument("--config", type=Path, help="config.yml to read the fill colours from")
    ap.add_argument("--out", type=Path, help="run directory for the JSON (holds file paths: never the repo)")
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if not (a.db and a.out):
        ap.error("--db and --out are required (or --self-test)")
    rows = census(a.db, a.media_map, fills_from(a.config), a.workers)
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "badged_backups.json").write_text(json.dumps(rows, indent=1))
    flagged = [r for r in rows if r.get("badged")]
    print(f"files read: {len(rows)}  errors: {sum('error' in r for r in rows)}")
    print(
        f"badged: {len(flagged)}  (backup badged: {sum(r['has_orig'] for r in flagged)}, "
        f"no backup and poster badged: {sum(not r['has_orig'] for r in flagged)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
