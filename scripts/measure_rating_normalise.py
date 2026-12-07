#!/usr/bin/env python3
"""Roadmap B34 measurement: what the US-rating rule does to a real library. Writes nothing to it.

Reads a COPY of production's state.db, Jellyfin's items by GET, every Sonarr/Radarr
object by GET (all clients sit behind the read-only transport), and TMDB by GET,
one lookup per series/movie. For every item that has a row it asks what the new
rule shows and tags, against what the row says xenotag last applied:

  * where each rating came from: a US value as it stands, the not-rated family,
    step (a) the matched *arr's US certification, step (b) TMDB's US entry, or
    nothing (no badge, no rating tag);
  * how many items change badge text or tag (the re-tag the release causes);
  * how many painted posters would have no badge left and so be restored from
    ``.orig`` (roadmap B34 point 6).

Usage (from the repo root, inside a container that can reach the services):

    python3 scripts/measure_rating_normalise.py --config CONFIG.yml --db state.db --out DIR
    python3 scripts/measure_rating_normalise.py --self-test

The TMDB key comes from ``tmdb.api_key_file`` in CONFIG.yml, which must resolve under
/run/secrets. Output holds Jellyfin ids and rating values, never titles or the key.
"""

from __future__ import annotations

import argparse
import filecmp
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
import yaml  # noqa: E402

from app import pipeline  # noqa: E402
from app.arr_sync import MODE_DRY_RUN, ArrTagSync  # noqa: E402
from app.config import AppConfig  # noqa: E402
from app.ratings import NOT_RATED_VALUES, RatingResolver, TmdbRatings, us_rating  # noqa: E402
from app.scanner import MediaInfo  # noqa: E402
from app.state import MediaState, read_only_session  # noqa: E402
from app.tagger import tag_label  # noqa: E402


def old_rating_value(row: MediaState) -> str:
    return (row.content_rating or "").strip()


def classify(items, rows, resolver, arr, cfg, orig_differs=None) -> dict:
    """The report for ``items`` against ``rows`` ({jellyfin item id: MediaState-like}).

    ``orig_differs(image_path)`` says whether a painted poster has a ``.orig`` that differs from it.
    """
    orig_differs = orig_differs or (lambda _path: False)
    prefix = cfg.tags.managed_prefix
    by_raw: dict[str, Counter] = {}
    outcomes: Counter = Counter()
    changed_badge = changed_tag = no_row = 0
    stale: list[str] = []
    lost_all = 0
    arr_diag: Counter = Counter()
    per_item: list[dict] = []
    jf_vs_row = 0
    for item in items:
        item_id = item.get("Id", "")
        row = rows.get(item_id)
        if row is None:
            no_row += 1
            continue
        raw = (item.get("OfficialRating") or "").strip()
        before = dict(resolver.stats)
        new = resolver.resolve(item, raw, arr)
        gained = {
            k: resolver.stats[k] - before.get(k, 0) for k in resolver.stats if resolver.stats[k] != before.get(k, 0)
        }
        if us_rating(raw):
            kind = "us"
        elif raw.upper() in NOT_RATED_VALUES:
            kind = "not_rated"
        elif not raw:
            kind = "blank"
        elif "arr" in gained:
            kind = "non_us_resolved_by_arr"
        elif "tmdb" in gained:
            kind = "non_us_resolved_by_tmdb"
        else:
            kind = "non_us_unresolved"
        outcomes[kind] += 1
        if kind.startswith("non_us"):
            # Why step (a) did or did not settle it: is there an owner, and what does it hold?
            cert = arr.certification(item)
            arr_diag["owned" if arr.owned(item) else "no_owner"] += 1
            arr_diag["cert_us" if us_rating(cert) else ("cert_non_us" if cert else "cert_blank")] += 1
        if kind.startswith("non_us"):
            by_raw.setdefault(raw, Counter())[kind] += 1
        old = old_rating_value(row)
        if old != (raw or ""):
            jf_vs_row += 1  # Jellyfin's rating moved since the row was written
        old_tag = f"{prefix}{tag_label(old)}" if old else None
        new_tag = f"{prefix}{tag_label(new)}" if new else None
        old_badge = f"Rated {old}" if old else None
        new_badge = pipeline_badge(new)
        changed_tag += old_tag != new_tag
        changed_badge += old_badge != new_badge
        # B34(6): a painted poster whose only badge was the rating.
        if row.image_path:
            info = MediaInfo(row.resolution or "unknown", [], [], row.video_codec, row.hdr_type, *_tracks(row))
            old_groups, old_rating = pipeline._make_badge_groups(info, old or None, cfg)
            new_groups, new_rating = pipeline._make_badge_groups(info, new, cfg)
            if (old_groups or old_rating) and not (new_groups or new_rating):
                lost_all += 1
                if orig_differs(row.image_path):
                    stale.append(item_id)
        per_item.append({"id": item_id, "raw": raw, "old": old, "new": new, "kind": kind})
    return {
        "items_with_rows": len(per_item),
        "items_without_row": no_row,
        "outcomes": dict(outcomes),
        "jellyfin_rating_differs_from_row": jf_vs_row,
        "changed_badge": changed_badge,
        "changed_tag": changed_tag,
        "painted_items_left_with_no_badge": lost_all,
        "stale_posters_restored": len(stale),
        "step_a_diagnosis_for_non_us": dict(arr_diag),
        "stale_poster_ids": stale,
        "by_raw_value": {k: dict(v) for k, v in sorted(by_raw.items())},
        "resolver": dict(resolver.stats),
        "tmdb": dict(resolver.tmdb.stats) if resolver.tmdb else None,
        "per_item": per_item,
    }


def pipeline_badge(new: str | None) -> str | None:
    from app.ratings import rating_badge_text

    return rating_badge_text(new) if new else None


def _tracks(row):
    audio, subs = pipeline._tracks_from_row(row)
    return audio, subs, row.field_order


class _ArrView:
    """ArrTagSync plus ``owned()``: does the item have a matched Sonarr/Radarr object."""

    def __init__(self, sync):
        self._sync = sync

    def certification(self, item):
        return self._sync.certification(item)

    def owned(self, item):
        return bool(self._sync._resolve(item))


def run(config_path: Path, db_path: Path, out: Path) -> dict:
    cfg = AppConfig.model_validate(yaml.safe_load(config_path.read_text()) or {})
    guards: list = []
    jf, sonarrs, radarrs = pipeline._clients_from_config(cfg, read_only=True, guards=guards)
    sync = ArrTagSync(cfg, sonarrs, radarrs, mode=MODE_DRY_RUN, source="measure")
    arr = _ArrView(sync)
    resolver = RatingResolver(cfg)
    session = read_only_session(db_path)
    try:
        sync.prepare()
        items = pipeline._filter_items(jf.get_items(cfg.jellyfin.library_ids or None), cfg)
        sync.resolve_all(items)
        rows = {r.item_id.removeprefix("jellyfin:"): r for r in session.query(MediaState).all()}

        def orig_differs(image_path: str) -> bool:
            img = Path(image_path)
            backup = img.with_name(img.name + cfg.image.backup_suffix)
            return img.is_file() and backup.is_file() and not filecmp.cmp(img, backup, shallow=False)

        report = classify(items, rows, resolver, arr, cfg, orig_differs)
    finally:
        session.close()
        resolver.close()
        pipeline._close_clients(jf, sonarrs, radarrs)
    report["jellyfin_items"] = len(items)
    report["arr_instances"] = {
        label: {"objects": st.objects, "available": st.available} for label, st in sync.stats.items()
    }
    report["tmdb_configured"] = resolver.tmdb is not None
    report["sent"] = {m: n for g in guards for m, n in g.sent.items()}
    report["blocked"] = [b for g in guards for b in g.blocked]
    out.mkdir(parents=True, exist_ok=True)
    (out / "rating-normalise.json").write_text(json.dumps(report, indent=1, default=str))
    return report


# --- self-test: must fail in both directions ---------------------------------
class _Row:
    def __init__(self, rating, image_path=None):
        self.content_rating = rating
        self.image_path = image_path
        self.resolution = "unknown"
        self.video_codec = None
        self.hdr_type = None
        self.audio_tracks = "[]"
        self.subtitle_tracks = "[]"
        self.field_order = None


class _Arr:
    def __init__(self, certs):
        self.certs = certs

    def certification(self, item):
        return self.certs.get(item["Id"], "")

    def owned(self, item):
        return item["Id"] in self.certs


def self_test() -> int:
    cfg = AppConfig()
    tmdb_calls: list[str] = []

    def handler(request):
        tmdb_calls.append(request.url.path)
        if "/tv/20/" in request.url.path:
            return httpx.Response(200, json={"results": [{"iso_3166_1": "US", "rating": "TV-14"}]})
        return httpx.Response(404)

    def item(i, raw, tmdb=None):
        return {"Id": i, "Type": "Series", "OfficialRating": raw, "ProviderIds": {"Tmdb": tmdb} if tmdb else {}}

    items = [
        item("us", "TV-MA"),
        item("nr", "NR"),
        item("arr", "MA15+"),
        item("tmdb", "16", "20"),
        item("none", "16", "21"),
        item("blank", ""),
        item("painted", "M"),
    ]
    rows = {
        "us": _Row("TV-MA"),
        "nr": _Row("NR"),
        "arr": _Row("MA15+"),
        "tmdb": _Row("16"),
        "none": _Row("16"),
        "blank": _Row(""),
        "painted": _Row("M", image_path="/x/poster.jpg"),
    }
    resolver = RatingResolver(cfg, tmdb=TmdbRatings("k", transport=httpx.MockTransport(handler), min_interval=0))
    rep = classify(items, rows, resolver, _Arr({"arr": "R"}), cfg, orig_differs=lambda p: True)
    want = {
        "us": 1,
        "not_rated": 1,
        "non_us_resolved_by_arr": 1,
        "non_us_resolved_by_tmdb": 1,
        "non_us_unresolved": 2,
        "blank": 1,
    }
    assert rep["outcomes"] == want, rep["outcomes"]
    new = {p["id"]: p["new"] for p in rep["per_item"]}
    assert new == {
        "us": "TV-MA",
        "nr": "Not Rated",
        "arr": "R",
        "tmdb": "TV-14",
        "none": None,
        "blank": None,
        "painted": None,
    }, new
    # Things that must differ do differ: the US row and the blank row are untouched, the rest change.
    assert rep["changed_tag"] == 5 and rep["changed_badge"] == 5, (rep["changed_tag"], rep["changed_badge"])
    # Only the painted row had a badge and now has none.
    assert rep["painted_items_left_with_no_badge"] == 1 and rep["step_a_diagnosis_for_non_us"]["owned"] == 1
    assert rep["stale_posters_restored"] == 1 and rep["stale_poster_ids"] == ["painted"]
    # One TMDB lookup per id asked (20 and 21; "painted" has no Tmdb id), none for US/NR/arr-settled items.
    assert sorted(tmdb_calls) == ["/3/tv/20/content_ratings", "/3/tv/21/content_ratings"], tmdb_calls
    # Degenerate input gives a degenerate report: nothing to classify, nothing changes.
    empty = classify([], rows, RatingResolver(cfg), _Arr({}), cfg)
    assert empty["items_with_rows"] == 0 and empty["changed_tag"] == 0 and empty["outcomes"] == {}
    # The probe notices a wrong expectation: with TMDB off the tmdb item is unresolved instead.
    off = classify(items, rows, RatingResolver(cfg), _Arr({"arr": "R"}), cfg)
    assert off["outcomes"].get("non_us_resolved_by_tmdb", 0) == 0 and off["outcomes"]["non_us_unresolved"] == 3
    print("self-test OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--config", type=Path)
    ap.add_argument("--db", type=Path)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    if args.self_test:
        return self_test()
    if not (args.config and args.db and args.out):
        ap.error("--config, --db and --out are required")
    report = run(args.config, args.db, args.out)
    summary = {k: v for k, v in report.items() if k not in ("per_item", "stale_poster_ids", "by_raw_value")}
    print(json.dumps(summary, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
