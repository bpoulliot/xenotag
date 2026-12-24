"""Roadmap U12, layout B: badges on the series/movie landscape image (Jellyfin's ``Thumb``).

Opt-in through ``image.targets``. Tags share two rows bottom-left, the rating is
top-left, and pills are sized by the image's height. The census the layout was
chosen on is a test here: no pill crosses the margin, none overlap, and every
hidden badge is counted by a ``+N``. All images are synthetic.
"""

from __future__ import annotations

import itertools
import logging
import random

import pytest
import yaml
from PIL import Image

from app import overlay as ov
from app import pipeline
from app.config import AppConfig, ImageConfig
from app.overlay import (
    BadgeGroup,
    apply_landscape_overlay,
    apply_overlay,
    is_painted,
    render_landscape_badges,
    restore_landscape,
)
from app.scanner import AudioTrack, MediaInfo, SubTrack
from scripts import measure_landscape_containment as census
from scripts.measure_pill_containment import CORNERS, SIZES, TAG_SETS, badge_groups

THUMB = ImageConfig(targets=["poster", "thumb"])


def _art(path, size=(1280, 720), colour=(40, 80, 120)) -> bytes:
    Image.new("RGB", size, colour).save(path)
    return path.read_bytes()


def _groups(tag_set="p50", cfg=THUMB):
    return badge_groups(TAG_SETS[tag_set], cfg)


# ── the setting ──────────────────────────────────────────────────────────────


def test_the_default_paints_posters_only():
    cfg = ImageConfig()
    assert not cfg.paints_thumb
    assert cfg.poster_targets == ["poster.jpg", "poster.png", "folder.jpg", "folder.png"]
    assert ImageConfig(targets=["poster"]).poster_targets == cfg.poster_targets
    assert not ImageConfig(targets=["poster"]).paints_thumb


def test_thumb_is_added_to_words_or_to_filenames():
    words = ImageConfig(targets=["poster", "Thumb"])
    names = ImageConfig(targets=["poster.jpg", "thumb"])
    assert words.paints_thumb and names.paints_thumb
    assert words.poster_targets == ImageConfig().poster_targets
    assert names.poster_targets == ["poster.jpg"]
    assert ImageConfig(targets=["thumb"]).poster_targets == []


def test_the_setting_survives_a_save():
    dumped = yaml.safe_load(yaml.safe_dump(AppConfig(image=THUMB).model_dump()))
    assert AppConfig(**dumped).image.paints_thumb


def test_an_unknown_word_is_reported(caplog):
    with caplog.at_level(logging.WARNING, logger="app.config"):
        ImageConfig(targets=["poster", "thumbs"])
    assert "'thumbs'" in caplog.text


# ── the census ───────────────────────────────────────────────────────────────


def _clean(canvas, groups, rating, cfg):
    r = census.render(canvas, groups, rating, cfg)
    c = census.check(r)
    assert not {k: c[k] for k in census.VIOLATIONS if c[k]}, c
    assert c["counted"] == c["tokens_hidden"]
    assert c["tag_rows"] <= 2
    return r, c


@pytest.mark.parametrize("canvas", census.CENSUS_CANVASES)
@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("tag_set", list(TAG_SETS))
def test_census_at_16x9(canvas, size, tag_set):
    cfg = ImageConfig(badge_size=size)
    _clean(canvas, *badge_groups(TAG_SETS[tag_set], cfg), cfg)


@pytest.mark.parametrize("bp,rp", list(itertools.product(CORNERS, CORNERS)))
def test_census_at_every_corner_pair(bp, rp):
    for size, tag_set in itertools.product(SIZES, ("p99", "max")):
        cfg = ImageConfig(badge_size=size, badge_position=bp, rating_position=rp)
        _clean((1000, 562), *badge_groups(TAG_SETS[tag_set], cfg), cfg)


def test_census_over_random_tag_sets():
    rng = random.Random(12)  # noqa: S311 - seeded sample
    langs = "EN JA DE FR ES IT PT NL SV NO DA FI PL CS HU RO".split()
    hid = 0
    for _ in range(150):
        cfg = ImageConfig(badge_size=rng.choice(SIZES))
        spec = {
            "video": (rng.choice(["4K", "1080p", "SD"]), rng.choice(["AV1", "H.265"]), rng.choice([None, "HDR10"])),
            "audio": [("TrueHD Atmos", rng.sample(langs, rng.randint(1, 4))), ("AAC", rng.sample(langs, 2))],
            "subs": [(f, rng.sample(langs, rng.randint(1, 16))) for f in rng.sample(["PGS", "SRT", "ASS"], 2)],
            "rating": rng.choice(["R", "Not Rated"]),
        }
        _, c = _clean((1000, 562), *badge_groups(spec, cfg), cfg)
        hid += bool(c["tokens_hidden"])
    assert 0 < hid < 150  # the sample exercises both a full layout and a +N


def test_the_census_probe_can_fail():
    assert census.self_test() == 0


# ── layout B ─────────────────────────────────────────────────────────────────


def test_tags_share_two_rows_bottom_left_and_the_rating_is_top_left():
    cfg = ImageConfig(badge_size="desktop")
    r, c = _clean((1920, 1080), *_groups("p99", cfg), cfg)
    rating = [p.rect for p in r.pills if p.kind == "rating"]
    tags = [p for p in r.pills if p.kind == "tags"]
    assert rating[0][:2] == (12, 12)
    assert c["tokens_hidden"] == 0 and c["tag_rows"] == 2
    assert min(p.rect[0] for p in tags) == 12
    assert max(p.rect[1] + p.rect[3] for p in tags) == 1080 - 12
    first_row = [p.fill for p in tags if p.rect[1] == min(q.rect[1] for q in tags)]
    assert len(set(first_row)) > 1  # groups share a row; a poster never does this


def test_a_light_tag_set_takes_one_row():
    _, c = _clean((1920, 1080), *_groups(), THUMB)
    assert c["tag_rows"] == 1


@pytest.mark.parametrize("size", SIZES)
def test_pills_scale_with_the_height_not_the_width(size):
    cfg = ImageConfig(badge_size=size)
    heights = {}
    for canvas in ((1920, 1080), (1400, 1080), (1280, 720)):
        r, _ = _clean(canvas, *_groups("p50", cfg), cfg)
        heights[canvas] = r.pills[0].rect[3]
    p = ov._compute_layout_params(1000, cfg)  # what a 1000px-wide poster draws
    assert heights[1920, 1080] == heights[1400, 1080] == ov._measure_group_height(p["font_size"], p["pad_v"])
    assert abs(heights[1280, 720] - heights[1920, 1080] * 2 / 3) <= 2


def test_counts_too_wide_to_sit_side_by_side_become_one():
    groups = [BadgeGroup(["LONGLABEL"] * 40, f"#{i}2b3c") for i in (11, 22, 33)]
    r = census.render((260, 1080), groups, None, ImageConfig())
    assert [p.text for p in r.pills] == ["+120"]


def test_adaptive_colours_follow_the_landscape_art():
    cfg = ImageConfig(adapt_badge_colors=True, badge_opacity=0.65)
    groups = [BadgeGroup(["1080p"], cfg.video_badge_color, backup_fill_color=cfg.backup_video_badge_color)]
    plain = [BadgeGroup(["1080p"], cfg.video_badge_color)]
    backup = [BadgeGroup(["1080p"], cfg.backup_video_badge_color)]
    white, black = (Image.new("RGBA", (1280, 720), c) for c in ("white", "black"))

    def px(base, gs):
        return render_landscape_badges(base, gs, None, cfg).tobytes()

    assert px(white, groups) == px(white, backup) != px(white, plain)
    assert px(black, groups) == px(black, plain) != px(black, backup)


def test_nothing_to_draw_leaves_the_art_alone():
    base = Image.new("RGBA", (1280, 720), (9, 8, 7, 255))
    assert render_landscape_badges(base, [], None, THUMB).tobytes() == base.tobytes()


# ── which file ───────────────────────────────────────────────────────────────


def test_the_file_jellyfin_shows_is_the_one_painted(tmp_path):
    order = ["Film-landscape.jpg", "landscape.png", "landscape.jpg", "Film-thumb.jpg", "thumb.jpg"]
    for name in order:
        _art(tmp_path / name)
    for name in order:
        assert apply_landscape_overlay(tmp_path, "Film", *_groups(), THUMB) == tmp_path / name
        (tmp_path / name).unlink()
        (tmp_path / f"{name}.orig").unlink()
    assert apply_landscape_overlay(tmp_path, "Film", *_groups(), THUMB) is None
    assert list(tmp_path.iterdir()) == []


def test_an_empty_file_is_not_a_landscape_image(tmp_path):
    (tmp_path / "landscape.jpg").touch()
    assert apply_landscape_overlay(tmp_path, None, *_groups(), THUMB) is None
    assert not (tmp_path / "landscape.jpg.orig").exists()


# ── backup and restore ───────────────────────────────────────────────────────


def test_the_backup_is_taken_once_and_every_paint_starts_from_it(tmp_path):
    path = tmp_path / "landscape.jpg"
    original = _art(path)
    assert apply_landscape_overlay(tmp_path, None, *_groups(), THUMB) == path
    first = path.read_bytes()
    assert (tmp_path / "landscape.jpg.orig").read_bytes() == original
    assert is_painted(path) and first != original
    with Image.open(path) as im:
        assert im.size == (1280, 720)  # never padded to portrait
    apply_landscape_overlay(tmp_path, None, *_groups(), THUMB)
    assert path.read_bytes() == first
    assert (tmp_path / "landscape.jpg.orig").read_bytes() == original


def test_a_painted_image_that_lost_its_backup_is_not_backed_up(tmp_path):
    path = tmp_path / "landscape.jpg"
    _art(path)
    apply_landscape_overlay(tmp_path, None, *_groups(), THUMB)
    (tmp_path / "landscape.jpg.orig").unlink()
    painted = path.read_bytes()
    assert apply_landscape_overlay(tmp_path, None, *_groups(), THUMB) is None
    assert path.read_bytes() == painted
    assert not (tmp_path / "landscape.jpg.orig").exists()


def test_restore_puts_the_original_back_once(tmp_path):
    path = tmp_path / "landscape.jpg"
    original = _art(path)
    apply_landscape_overlay(tmp_path, None, *_groups(), THUMB)
    assert restore_landscape(tmp_path, None, THUMB) == path
    assert path.read_bytes() == original
    assert (tmp_path / "landscape.jpg.orig").read_bytes() == original
    assert restore_landscape(tmp_path, None, THUMB) is None


def test_restore_reaches_an_image_jellyfin_no_longer_shows(tmp_path):
    original = _art(tmp_path / "landscape.jpg")
    apply_landscape_overlay(tmp_path, None, *_groups(), THUMB)
    _art(tmp_path / "landscape.png")  # arrives later and wins
    assert restore_landscape(tmp_path, None, THUMB) == tmp_path / "landscape.jpg"
    assert (tmp_path / "landscape.jpg").read_bytes() == original


def test_restore_leaves_art_it_did_not_paint(tmp_path):
    path = tmp_path / "landscape.jpg"
    _art(path)
    apply_landscape_overlay(tmp_path, None, *_groups(), THUMB)
    replaced = _art(path, colour=(200, 0, 0))
    assert restore_landscape(tmp_path, None, THUMB) is None
    assert path.read_bytes() == replaced


# ── the scan's own path ──────────────────────────────────────────────────────


class _Jellyfin:
    def __init__(self):
        self.refreshed = []

    def set_managed_tags(self, *a, **kw):
        pass

    def refresh_item(self, item_id):
        self.refreshed.append(item_id)


class _Arr:
    def fallback_rating(self, item):
        return ""

    def sync_item(self, item, tags):
        pass


INFO = MediaInfo(
    "1080p",
    ["EN"],
    ["eng"],
    "AV1",
    None,
    [AudioTrack(lang="EN", codec="Opus")],
    [SubTrack(lang="EN", format="PGS", embedded=True)],
)
BARE = MediaInfo("unknown", [], [], None, None, [], [])


@pytest.fixture
def scan(monkeypatch):
    monkeypatch.setattr(pipeline, "_warn_tag_drift", lambda *a: None)

    def run(path, targets, *, kind="Movie", media=None, info=INFO):
        jf, pending = _Jellyfin(), []
        item = {"Id": "a", "Name": "A", "Type": kind, "Path": str(path), "Tags": []}
        cfg = AppConfig(image={"targets": targets} if targets else {})
        changed = pipeline._process_one_item(
            jf, _Arr(), None, cfg, item, str(media or path), str(path), 1.0, info, pending=pending
        )
        assert len(jf.refreshed) == changed  # one refresh, however many images
        return changed, pending[0].record["image_path"]

    return run


def _files(folder):
    return {p.name: p.read_bytes() for p in folder.iterdir()}


def test_by_default_the_landscape_image_is_untouched(tmp_path, scan):
    _art(tmp_path / "poster.jpg", (400, 600))
    landscape = _art(tmp_path / "landscape.jpg")
    assert scan(tmp_path / "Film.mkv", None) == (True, str(tmp_path / "poster.jpg"))
    assert set(_files(tmp_path)) == {"poster.jpg", "poster.jpg.orig", "landscape.jpg"}
    assert (tmp_path / "landscape.jpg").read_bytes() == landscape


def test_opting_in_paints_the_landscape_and_leaves_the_poster_as_it_was(tmp_path, scan):
    poster = tmp_path / "poster.jpg"
    _art(poster, (400, 600))
    landscape = _art(tmp_path / "landscape.jpg")
    scan(tmp_path / "Film.mkv", None)
    before = poster.read_bytes()
    assert scan(tmp_path / "Film.mkv", ["poster", "thumb"]) == (True, str(poster))
    assert poster.read_bytes() == before
    assert is_painted(tmp_path / "landscape.jpg")
    assert (tmp_path / "landscape.jpg.orig").read_bytes() == landscape


def test_an_item_with_no_landscape_image_gets_none(tmp_path, scan):
    _art(tmp_path / "poster.jpg", (400, 600))
    scan(tmp_path / "Film.mkv", ["poster", "thumb"])
    assert set(_files(tmp_path)) == {"poster.jpg", "poster.jpg.orig"}


def test_a_landscape_image_alone_is_painted_and_refreshed(tmp_path, scan):
    _art(tmp_path / "Film-thumb.jpg")
    assert scan(tmp_path / "Film.mkv", ["poster", "thumb"]) == (True, None)
    assert is_painted(tmp_path / "Film-thumb.jpg")


@pytest.mark.parametrize("targets,info", [(["poster"], INFO), (None, INFO), (["poster", "thumb"], BARE)])
def test_turning_it_off_or_losing_every_badge_restores(tmp_path, scan, targets, info):
    original = _art(tmp_path / "landscape.jpg")
    scan(tmp_path / "Film.mkv", ["poster", "thumb"])
    assert is_painted(tmp_path / "landscape.jpg")
    assert scan(tmp_path / "Film.mkv", targets, info=info)[0]
    assert (tmp_path / "landscape.jpg").read_bytes() == original
    assert not scan(tmp_path / "Film.mkv", targets, info=info)[0]


def test_a_series_never_paints_an_episode_or_season_image(tmp_path, scan):
    series, season = tmp_path / "Show", tmp_path / "Show" / "Season 01"
    season.mkdir(parents=True)
    episode = _art(series / "Show S01E01-thumb.jpg")
    season_art = _art(season / "landscape.jpg")
    _art(series / "landscape.jpg")
    media = season / "Show S01E01.mkv"
    scan(series, ["poster", "thumb"], kind="Series", media=media)
    assert is_painted(series / "landscape.jpg")
    # The series folder is not there: the pipeline falls back to the season's.
    scan(tmp_path / "gone", ["poster", "thumb"], kind="Series", media=media)
    assert (series / "Show S01E01-thumb.jpg").read_bytes() == episode
    assert (season / "landscape.jpg").read_bytes() == season_art


def test_a_landscape_failure_does_not_lose_the_poster(tmp_path, scan, monkeypatch, caplog):
    _art(tmp_path / "poster.jpg", (400, 600))
    _art(tmp_path / "landscape.jpg")

    def boom(*a):
        raise OSError("disk full")

    monkeypatch.setattr(pipeline, "apply_landscape_overlay", boom)
    with caplog.at_level(logging.WARNING, logger="app.pipeline"):
        assert scan(tmp_path / "Film.mkv", ["poster", "thumb"]) == (True, str(tmp_path / "poster.jpg"))
    assert "disk full" in caplog.text


def test_the_poster_word_paints_exactly_what_the_filenames_do(tmp_path):
    out = []
    for i, targets in enumerate((None, ["poster"], ["poster", "thumb"])):
        folder = tmp_path / str(i)
        folder.mkdir()
        _art(folder / "poster.jpg", (400, 600))
        cfg = ImageConfig(**({"targets": targets} if targets else {}))
        apply_overlay(folder, *_groups(cfg=cfg), cfg)
        out.append((folder / "poster.jpg").read_bytes())
    assert out[0] == out[1] == out[2]
