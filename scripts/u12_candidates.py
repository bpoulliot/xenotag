#!/usr/bin/env python3
"""PROTOTYPE (roadmap U12): list candidate landscape images with features, read-only.

For every row of a COPIED state.db whose folder holds a ``landscape.jpg`` (Jellyfin's
Thumb) or else a ``fanart.jpg`` (first backdrop), emit mean luminance, busyness (mean
absolute gradient) and the tag weight. Images are opened read-only and never written.

    python3 scripts/u12_candidates.py STATE_COPY.db OUT.json [--limit N]
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import sys

from PIL import Image, ImageFilter, ImageStat


def host_path(p: str) -> str:
    return p.replace("/media/", "/mnt/media/", 1)


def features(path: str) -> dict:
    with Image.open(path) as im:
        size = im.size
        g = im.convert("L").resize((160, 90))
    lum = ImageStat.Stat(g).mean[0]
    edges = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).mean[0]
    return {"size": list(size), "lum": round(lum, 1), "busy": round(edges, 2)}


def main() -> None:
    db, out = sys.argv[1], sys.argv[2]
    limit = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else 10**9
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute(
        "select item_id, image_path, audio_tracks, subtitle_tracks from media_state where image_path is not null"
    ).fetchall()
    random.Random(12).shuffle(rows)  # noqa: S311 - a seeded sample, not crypto
    cands, thumbs, fan = [], 0, 0
    for item_id, ip, at, st in rows:
        folder = os.path.dirname(host_path(ip))
        found = next(
            (
                (k, os.path.join(folder, n))
                for k, n in (("thumb", "landscape.jpg"), ("backdrop", "fanart.jpg"))
                if os.path.isfile(os.path.join(folder, n))
            ),
            None,
        )
        if found is None:
            continue
        kind, f = found
        if kind == "backdrop" and fan >= 300:
            continue
        if kind == "thumb":
            thumbs += 1
        else:
            fan += 1
        try:
            feat = features(f)
        except OSError:
            continue
        subs = len(json.loads(st or "[]"))
        auds = len(json.loads(at or "[]"))
        cands.append(
            {"item_id": item_id, "file": f, "kind": kind, "anime": "/anime" in ip, "subs": subs, "aud": auds, **feat}
        )
        if len(cands) >= limit:
            break
    json.dump(cands, open(out, "w"))
    print(len(cands), "candidates;", thumbs, "thumbs,", fan, "backdrops")


if __name__ == "__main__":
    main()
