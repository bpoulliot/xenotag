#!/usr/bin/env python3
"""Where do episode images live, how many are there, and what would painting them cost (roadmap U13).

Two read-only modes.

``--db COPY`` -- the census (host side, stdlib only).  Reads a COPY of Jellyfin's
``jellyfin.db`` (cp it with its ``-wal`` and ``-shm``; never open the live file) and the
library definitions under ``data/root/default/<library>/`` (``options.xml`` for the
"save artwork into media folders" switch, ``*.mblink`` for the library's folders).  Per
library it counts episodes, how many have a ``Primary`` image (the 16:9 frame every
client shows for an episode), and where that image's file sits:

* ``beside-thumb``  ``<episode stem>-thumb.<ext>`` in the episode's own folder: a file
  xenotag can back up (``.orig``) and own, exactly as it does a poster;
* ``beside-other``  beside the episode, any other name;
* ``other-dir``     a media folder, but not the episode's;
* ``metadata-dir``  Jellyfin's own metadata directory: not a media folder, and Jellyfin
  rewrites it on any refresh.

It also stats each file on disk (``--media-map /media=/mnt/media``) so a DB row whose
file is gone is counted as missing, and totals the bytes and the aspect ratios.

``--render-sample`` -- the cost (inside a throwaway container of the production image,
media mounted ``:ro``, no network).  Picks N episodes at random (seeded) that have a
``-thumb`` sidecar, times ``scanner.probe_file`` (ffprobe, on the scan's 4 threads) and
the 16:9 render (``u12_layouts.render_16x9``, to bytes: no file is written), and
prints per-episode medians/p95 and the projection to the whole library.

    python3 scripts/measure_episode_thumbs.py --self-test
    python3 scripts/measure_episode_thumbs.py --db COPY --options-root .../data/root/default \\
        --media-map /media=/mnt/media --meta-map /config/data/metadata=.../jellyfin/metadata \\
        [--sample-out FILE] [--out FILE]
    python3 scripts/measure_episode_thumbs.py --render-sample FILE --layouts scripts/u12_layouts.py ...

The output holds NO titles (library names, folder classes and counts only). The
``--sample-out`` file holds episode PATHS, which hold titles: keep it out of the repo.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import statistics
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

EPISODE = "MediaBrowser.Controller.Entities.TV.Episode"
PRIMARY = 0  # BaseItemImageInfos.ImageType of Jellyfin's ImageType.Primary
KINDS = ("beside-thumb", "beside-other", "other-dir", "metadata-dir", "none")
ASPECTS = [("16:9 (1.70-1.85)", 1.70, 1.85), ("4:3 (1.25-1.40)", 1.25, 1.40)]


# --------------------------------------------------------------------------- classification


def classify_image(image_path: str | None, episode_path: str | None, meta_prefix: str) -> str:
    """Where an episode's Primary image file sits, relative to the episode file."""
    if not image_path:
        return "none"
    if image_path.startswith(meta_prefix.rstrip("/") + "/"):
        return "metadata-dir"
    if not episode_path:
        return "other-dir"
    idir, iname = os.path.split(image_path)
    edir, ename = os.path.split(episode_path)
    if idir != edir:
        return "other-dir"
    stem = os.path.splitext(ename)[0]
    if iname.startswith(stem + "-thumb."):
        return "beside-thumb"
    return "beside-other"


def to_host(path: str, maps: list[tuple[str, str]]) -> str:
    for src, dst in maps:
        if path == src or path.startswith(src.rstrip("/") + "/"):
            return dst.rstrip("/") + path[len(src.rstrip("/")) :]
    return path


def aspect_bucket(w: int | None, h: int | None) -> str:
    if not w or not h:
        return "unknown"
    r = w / h
    for name, lo, hi in ASPECTS:
        if lo <= r <= hi:
            return name
    return "other"


# --------------------------------------------------------------------------- libraries


def read_libraries(root: Path) -> list[dict]:
    """``[{name, save_local, savers, folders, episode_fetchers}]`` from ``data/root/default``."""
    out = []
    for opt in sorted(root.glob("*/options.xml")):
        r = ET.parse(opt).getroot()  # noqa: S314 - the operator's own Jellyfin options.xml
        folders = [
            ln.strip()
            for f in sorted(opt.parent.glob("*.mblink"))
            for ln in [f.read_text().strip()]
            if ln and not ln.startswith("%")
        ]
        ms = r.find("MetadataSavers")
        savers = [s.text for s in ms] if ms is not None else []
        fetchers: list[str] = []
        for t in r.iter("TypeOptions"):
            if t.findtext("Type") == "Episode":
                imf = t.find("ImageFetchers")
                fetchers = [s.text for s in imf] if imf is not None else []
        out.append(
            {
                "name": opt.parent.name,
                "save_local": (r.findtext("SaveLocalMetadata") or "").lower() == "true",
                "savers": savers,
                "folders": folders,
                "episode_image_fetchers": fetchers,
            }
        )
    return out


def library_of(folder_path: str | None, libs: list[dict]) -> str:
    """The library whose folder is ``folder_path`` (a TopParentId item's Path)."""
    for lib in libs:
        for f in lib["folders"]:
            if folder_path and folder_path.rstrip("/") == f.rstrip("/"):
                return lib["name"]
    return "(no library)"


# --------------------------------------------------------------------------- census


def census(
    db: Path,
    libs: list[dict],
    maps: list[tuple[str, str]],
    meta_prefix: str,
    check_disk: bool = True,
    episodes_out: list | None = None,
) -> dict:
    c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = c.execute(
        """
        select b.Id, b.Path, b.IsVirtualItem, p.Path, i.Path, i.Width, i.Height
        from BaseItems b
        left join BaseItems p on p.Id = b.TopParentId
        left join BaseItemImageInfos i on i.ItemId = b.Id and i.ImageType = ?
        where b.Type = ?
        """,
        (PRIMARY, EPISODE),
    ).fetchall()
    per: dict[str, dict] = defaultdict(
        lambda: {
            "episodes": 0,
            "virtual": 0,
            "no_file_path": 0,
            "with_primary": 0,
            "kinds": Counter(),
            "missing_on_disk": Counter(),
            "bytes": Counter(),
            "aspects": Counter(),
            "ext": Counter(),
        }
    )
    seen: set[str] = set()
    for eid, epath, virt, top, ipath, w, h in rows:
        lib = library_of(top, libs)
        d = per[lib]
        if eid in seen:  # an episode with two Primary rows: count the episode once
            d["extra_primary_rows"] = d.get("extra_primary_rows", 0) + 1
            continue
        seen.add(eid)
        d["episodes"] += 1
        d["virtual"] += int(bool(virt))
        d["no_file_path"] += int(not epath)
        kind = classify_image(ipath, epath, meta_prefix)
        d["kinds"][kind] += 1
        if kind == "none":
            continue
        d["with_primary"] += 1
        d["aspects"][aspect_bucket(w, h)] += 1
        d["ext"][os.path.splitext(ipath)[1].lower()] += 1
        if check_disk:
            try:
                d["bytes"][kind] += os.stat(to_host(ipath, maps)).st_size
            except OSError:
                d["missing_on_disk"][kind] += 1
        if episodes_out is not None and kind == "beside-thumb":
            episodes_out.append({"lib": lib, "episode": epath, "image": ipath, "w": w, "h": h})
    return {"libraries": {k: _plain(v) for k, v in sorted(per.items())}}


def _plain(d: dict) -> dict:
    return {k: (dict(v) if isinstance(v, Counter) else v) for k, v in d.items()}


def totals(res: dict) -> dict:
    t: dict = {"episodes": 0, "with_primary": 0, "kinds": Counter(), "missing_on_disk": Counter(), "bytes": Counter()}
    for d in res["libraries"].values():
        t["episodes"] += d["episodes"]
        t["with_primary"] += d["with_primary"]
        for k in ("kinds", "missing_on_disk", "bytes"):
            t[k].update(d[k])
    return {k: (dict(v) if isinstance(v, Counter) else v) for k, v in t.items()}


def render_census(res: dict, libs: list[dict]) -> str:
    by_name = {lib["name"]: lib for lib in libs}
    lines = [
        "| library | save artwork into media folders | episodes | with Primary | beside `-thumb` | beside other | other dir | metadata dir | no image | file missing on disk | thumb bytes (MiB) |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, d in res["libraries"].items():
        k = d["kinds"]
        lib = by_name.get(name, {})
        lines.append(
            f"| {name} | {'yes' if lib.get('save_local') else 'no'} | {d['episodes']} | {d['with_primary']} | "
            f"{k.get('beside-thumb', 0)} | {k.get('beside-other', 0)} | {k.get('other-dir', 0)} | "
            f"{k.get('metadata-dir', 0)} | {k.get('none', 0)} | {sum(d['missing_on_disk'].values())} | "
            f"{sum(d['bytes'].values()) / 2**20:.0f} |"
        )
    t = totals(res)
    k = t["kinds"]
    lines.append(
        f"| **all** | | {t['episodes']} | {t['with_primary']} | {k.get('beside-thumb', 0)} | {k.get('beside-other', 0)} | "
        f"{k.get('other-dir', 0)} | {k.get('metadata-dir', 0)} | {k.get('none', 0)} | {sum(t['missing_on_disk'].values())} | "
        f"{sum(t['bytes'].values()) / 2**20:.0f} |"
    )
    return "\n".join(lines)


# --------------------------------------------------------------------------- render sample


def pctl(xs: list[float], p: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def pick_sample(episodes: list[dict], n: int, seed: int) -> list[dict]:
    """``n`` episodes, proportional per library, seeded (the same census -> the same sample)."""
    rnd = random.Random(seed)  # noqa: S311 - a seeded sample, not crypto
    by_lib: dict[str, list[dict]] = defaultdict(list)
    for e in episodes:
        by_lib[e["lib"]].append(e)
    total = len(episodes)
    out: list[dict] = []
    for lib in sorted(by_lib):
        k = max(1, round(n * len(by_lib[lib]) / total))
        out.extend(rnd.sample(by_lib[lib], min(k, len(by_lib[lib]))))
    rnd.shuffle(out)
    return out[:n]


def render_sample(
    sample_file: Path, layouts: Path, option: str, threads: int, out: Path | None, preview_dir: Path | None = None
) -> int:
    """Time probe + 16:9 render for each sampled episode. Runs INSIDE the throwaway container."""
    import importlib.util
    from concurrent.futures import ThreadPoolExecutor

    from PIL import Image, ImageChops

    from app.config import ImageConfig
    from app.overlay import BadgeGroup
    from app.scanner import probe_file

    spec = importlib.util.spec_from_file_location("u12_layouts", layouts)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["u12_layouts"] = mod
    spec.loader.exec_module(mod)

    sample = json.loads(sample_file.read_text())
    cfg = ImageConfig()

    # Self-test of the instrument, both directions, before any number is reported: a render that
    # draws a pill must change the frame, and a render with no groups must not.
    probe_im = Image.new("RGB", (640, 360), (90, 90, 90))
    pg = [BadgeGroup(["1080p", "HEVC"], cfg.video_badge_color, cfg.badge_text_color, cfg.backup_video_badge_color)]
    if (
        ImageChops.difference(probe_im, mod.render_16x9(probe_im, pg, None, cfg, option).convert("RGB")).getbbox()
        is None
    ):
        print("REFUSING: the 16:9 render drew nothing on a flat frame")
        return 2
    if (
        ImageChops.difference(probe_im, mod.render_16x9(probe_im, [], None, cfg, option).convert("RGB")).getbbox()
        is not None
    ):
        print("REFUSING: the 16:9 render changed a frame it had no groups for")
        return 2

    def probe(e: dict):
        t0 = time.perf_counter()
        info = probe_file(e["episode"])
        return info, time.perf_counter() - t0

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=threads) as pool:
        probed = list(pool.map(probe, sample))
    probe_wall = time.perf_counter() - t0
    probe_each = [p[1] for p in probed]

    open_t, render_t, encode_t, size_in, size_out = [], [], [], [], []
    failed = drawn = 0
    for e, (info, _) in zip(sample, probed, strict=True):
        if info is None:
            failed += 1
            continue
        t = time.perf_counter()
        with Image.open(e["image"]) as im:
            im.load()
            base = im.convert("RGB")
        open_t.append(time.perf_counter() - t)
        labels = [x for x in (info.resolution, info.video_codec, info.hdr_type) if x and x != "unknown"]
        groups = [BadgeGroup(labels, cfg.video_badge_color, cfg.badge_text_color, cfg.backup_video_badge_color)]
        if info.audio_tracks:
            alabels = sorted({t_.codec for t_ in info.audio_tracks if getattr(t_, "codec", None)} | set())
            if alabels:
                groups.append(
                    BadgeGroup(alabels, cfg.audio_badge_color, cfg.badge_text_color, cfg.backup_audio_badge_color)
                )
        t = time.perf_counter()
        out_im = mod.render_16x9(base, groups, None, cfg, option)
        render_t.append(time.perf_counter() - t)
        drawn += int(ImageChops.difference(base, out_im.convert("RGB")).getbbox() is not None)
        if preview_dir is not None and len(render_t) <= 6:
            out_im.convert("RGB").save(preview_dir / f"render-{len(render_t)}.jpg", "JPEG", quality=90)
        t = time.perf_counter()
        import io

        buf = io.BytesIO()
        out_im.convert("RGB").save(buf, "JPEG", quality=cfg.jpeg_quality if hasattr(cfg, "jpeg_quality") else 92)
        encode_t.append(time.perf_counter() - t)
        size_in.append(os.stat(e["image"]).st_size)
        size_out.append(buf.tell())

    def row(name: str, xs: list[float]) -> dict:
        return {
            "n": len(xs),
            "median_ms": round(1000 * statistics.median(xs), 1),
            "p95_ms": round(1000 * pctl(xs, 95), 1),
            "mean_ms": round(1000 * statistics.mean(xs), 1),
        }

    res = {
        "n_sample": len(sample),
        "probe_failed": failed,
        "renders_that_changed_the_frame": drawn,
        "threads": threads,
        "probe_each": row("probe", probe_each),
        "probe_wall_s": round(probe_wall, 2),
        "probe_wall_per_episode_ms": round(1000 * probe_wall / len(sample), 1),
        "image_open": row("open", open_t),
        "render": row("render", render_t),
        "encode": row("encode", encode_t),
        "image_bytes_in_median": int(statistics.median(size_in)),
        "image_bytes_out_median": int(statistics.median(size_out)),
        "dims": dict(Counter(f"{e['w']}x{e['h']}" for e in sample).most_common(8)),
    }
    print(json.dumps(res, indent=1))
    if out:
        out.write_text(json.dumps(res, indent=1))
    return 0


# --------------------------------------------------------------------------- self-test


def self_test() -> int:
    import tempfile

    bad: list[str] = []

    def check(cond: bool, msg: str) -> None:
        if not cond:
            bad.append(msg)

    meta = "/config/data/metadata"
    ep = "/media/x/tv/Show/Season 1/Show - S01E01.mkv"
    cases = [
        ("/media/x/tv/Show/Season 1/Show - S01E01-thumb.jpg", "beside-thumb"),
        ("/media/x/tv/Show/Season 1/Show - S01E01-thumb.png", "beside-thumb"),
        ("/media/x/tv/Show/Season 1/Show - S01E01.jpg", "beside-other"),
        ("/media/x/tv/Show/Season 1/Show - S01E02-thumb.jpg", "beside-other"),  # another episode's
        ("/media/x/tv/Show/Season 1/folder.jpg", "beside-other"),
        ("/media/x/tv/Show/poster.jpg", "other-dir"),
        ("/config/data/metadata/library/ab/0123/poster.jpg", "metadata-dir"),
        ("/config/data/metadata-old/x.jpg", "other-dir"),  # a prefix match must end at a "/"
        (None, "none"),
        ("", "none"),
    ]
    for p, want in cases:
        got = classify_image(p, ep, meta)
        check(got == want, f"classify {p!r}: {got} != {want}")
    check(classify_image("/media/a.jpg", None, meta) == "other-dir", "no episode path")
    check(to_host("/media/x/y", [("/media", "/mnt/media")]) == "/mnt/media/x/y", "map")
    check(to_host("/mediax/y", [("/media", "/mnt/media")]) == "/mediax/y", "map prefix boundary")
    check(aspect_bucket(1920, 1080) == "16:9 (1.70-1.85)", "aspect 16:9")
    check(aspect_bucket(640, 480) == "4:3 (1.25-1.40)", "aspect 4:3")
    check(aspect_bucket(1000, 1000) == "other", "aspect square")
    check(aspect_bucket(None, 1) == "unknown", "aspect unknown")

    with tempfile.TemporaryDirectory() as td:
        t = Path(td)
        # libraries
        for name, save, folder in (("TV A", "true", "/media/x/tv/a"), ("TV B", "false", "/media/x/tv/b")):
            d = t / "root" / name
            d.mkdir(parents=True)
            (d / "options.xml").write_text(
                f"<LibraryOptions><SaveLocalMetadata>{save}</SaveLocalMetadata><MetadataSavers/></LibraryOptions>"
            )
            (d / "f.mblink").write_text(folder)
        libs = read_libraries(t / "root")
        check({lib["name"]: lib["save_local"] for lib in libs} == {"TV A": True, "TV B": False}, "options.xml read")
        check(library_of("/media/x/tv/b", libs) == "TV B", "library_of")
        check(library_of("/media/x/tv/zzz", libs) == "(no library)", "library_of miss")

        # fixture db: 3 episodes in A (thumb on disk, thumb missing, none), 2 in B (metadata, two Primary rows)
        media = t / "mnt"
        (media / "x" / "tv" / "a").mkdir(parents=True)
        (media / "x" / "tv" / "a" / "e1-thumb.jpg").write_bytes(b"x" * 100)
        db = t / "j.db"
        c = sqlite3.connect(db)
        c.executescript("""create table BaseItems (Id text, Type text, Path text, IsVirtualItem int, TopParentId text);
               create table BaseItemImageInfos (ItemId text, ImageType int, Path text, Width int, Height int);""")
        c.executemany(
            "insert into BaseItems values (?,?,?,?,?)",
            [
                ("TA", "folder", "/media/x/tv/a", 0, None),
                ("TB", "folder", "/media/x/tv/b", 0, None),
                ("1", EPISODE, "/media/x/tv/a/e1.mkv", 0, "TA"),
                ("2", EPISODE, "/media/x/tv/a/e2.mkv", 0, "TA"),
                ("3", EPISODE, "/media/x/tv/a/e3.mkv", 0, "TA"),
                ("4", EPISODE, "/media/x/tv/b/e4.mkv", 0, "TB"),
                ("5", EPISODE, "/media/x/tv/b/e5.mkv", 1, "TB"),
                ("6", "movie", "/media/x/tv/b/m.mkv", 0, "TB"),  # not an episode
            ],
        )
        c.executemany(
            "insert into BaseItemImageInfos values (?,?,?,?,?)",
            [
                ("1", 0, "/media/x/tv/a/e1-thumb.jpg", 1920, 1080),
                ("2", 0, "/media/x/tv/a/e2-thumb.jpg", 640, 480),  # file absent on disk
                ("3", 5, "/media/x/tv/a/e3-landscape.jpg", 1, 1),  # not a Primary: ignored
                ("4", 0, "/config/data/metadata/library/aa/4/poster.jpg", 320, 180),
                ("4", 0, "/config/data/metadata/library/aa/4/other.jpg", 320, 180),  # second Primary row
                ("6", 0, "/media/x/tv/b/m-thumb.jpg", 1, 1),
            ],
        )
        c.commit()
        c.close()
        eps: list = []
        res = census(db, libs, [("/media", str(media))], meta, episodes_out=eps)
        a, b = res["libraries"]["TV A"], res["libraries"]["TV B"]
        check(a["episodes"] == 3 and b["episodes"] == 2, f"episode counts {a['episodes']} {b['episodes']}")
        check(a["with_primary"] == 2 and b["with_primary"] == 1, "with_primary")
        check(a["kinds"] == {"beside-thumb": 2, "none": 1}, f"A kinds {a['kinds']}")
        check(b["kinds"] == {"metadata-dir": 1, "none": 1}, f"B kinds {b['kinds']}")
        check(a["missing_on_disk"] == {"beside-thumb": 1}, f"A missing {a['missing_on_disk']}")
        check(a["bytes"] == {"beside-thumb": 100}, f"A bytes {a['bytes']}")
        check(b["virtual"] == 1 and b.get("extra_primary_rows") == 1, "virtual / extra primary row")
        check(
            len(eps) == 2 and {e["image"] for e in eps} == {"/media/x/tv/a/e1-thumb.jpg", "/media/x/tv/a/e2-thumb.jpg"},
            "episodes_out",
        )
        # degenerate input -> degenerate output (a probe that always says "fine" fails here)
        empty = t / "e.db"
        ec = sqlite3.connect(empty)
        ec.executescript("""create table BaseItems (Id text, Type text, Path text, IsVirtualItem int, TopParentId text);
               create table BaseItemImageInfos (ItemId text, ImageType int, Path text, Width int, Height int);""")
        ec.commit()
        ec.close()
        check(census(empty, libs, [], meta)["libraries"] == {}, "empty db -> no libraries")
        tt = totals(res)
        check(tt["episodes"] == 5 and tt["kinds"]["beside-thumb"] == 2, f"totals {tt}")
        # sampling: seeded, proportional, a subset
        pool = [{"lib": "A", "episode": f"/a/{i}"} for i in range(90)] + [
            {"lib": "B", "episode": f"/b/{i}"} for i in range(10)
        ]
        s1, s2 = pick_sample(pool, 20, 7), pick_sample(pool, 20, 7)
        check(s1 == s2, "sample not reproducible")
        check(len(s1) == 20 and len({e["episode"] for e in s1}) == 20, "sample size/dupes")
        check(
            Counter(e["lib"] for e in s1) == {"A": 18, "B": 2},
            f"sample not proportional {Counter(e['lib'] for e in s1)}",
        )
        check(pick_sample(pool, 20, 8) != s1, "a different seed must give a different sample")
    check(pctl([1, 2, 3, 4, 100], 95) == 100 and pctl([1, 2, 3, 4, 100], 50) == 3, "pctl")
    if bad:
        print("SELF-TEST FAILED:\n  " + "\n  ".join(bad))
        return 1
    print("self-test ok")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--db", type=Path, help="a COPY of jellyfin.db (with -wal/-shm beside it)")
    ap.add_argument("--options-root", type=Path, help="jellyfin data/root/default")
    ap.add_argument("--media-map", action="append", default=[], help="JELLYFIN_PREFIX=HOST_PREFIX, repeatable")
    ap.add_argument("--meta-map", help="/config/data/metadata=HOST_DIR (the metadata dir, as Jellyfin names it)")
    ap.add_argument("--no-disk", action="store_true", help="skip the stat of each image file")
    ap.add_argument(
        "--sample-out", type=Path, help="write a seeded sample of sidecar episodes (PATHS: keep out of the repo)"
    )
    ap.add_argument("--sample-n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=20261206)
    ap.add_argument("--out", type=Path, help="census JSON")
    ap.add_argument("--render-sample", type=Path, help="sample file; run inside the throwaway container")
    ap.add_argument("--layouts", type=Path, help="u12_layouts.py (the 16:9 prototype)")
    ap.add_argument("--option", default="A")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--preview-dir", type=Path, help="write the first 6 renders here (a scratch dir)")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    if a.render_sample:
        if not a.layouts:
            ap.error("--render-sample needs --layouts")
        return render_sample(a.render_sample, a.layouts, a.option, a.threads, a.out, a.preview_dir)
    if not (a.db and a.options_root):
        ap.error("--db and --options-root (or --render-sample / --self-test)")
    maps = [tuple(m.split("=", 1)) for m in a.media_map]
    meta_prefix = "/config/data/metadata"
    if a.meta_map:
        src, dst = a.meta_map.split("=", 1)
        maps.append((src, dst))
        meta_prefix = src
    libs = read_libraries(a.options_root)
    eps: list = []
    res = census(a.db, libs, maps, meta_prefix, check_disk=not a.no_disk, episodes_out=eps)
    res["library_options"] = [{k: v for k, v in lib.items() if k != "folders"} for lib in libs]
    print(render_census(res, libs))
    if a.out:
        a.out.write_text(json.dumps(res, indent=1))
    if a.sample_out:
        a.sample_out.write_text(json.dumps(pick_sample(eps, a.sample_n, a.seed)))
        print(f"sample of {a.sample_n} from {len(eps)} sidecar episodes -> {a.sample_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
