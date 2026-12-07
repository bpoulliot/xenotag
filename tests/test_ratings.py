"""Roadmap B34: the content rating xenotag shows and tags is a US certificate or "Not Rated".

The raw values in ``NON_US`` are the ones measured on production state.db on
2026-12-06 (366 rows, none of them a US certificate); ``NOT_RATED`` are the
not-rated family. Every fixture here is invented -- no title, id or path is real.
"""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app import config as config_module
from app import pipeline, ratings
from app.arr_sync import ArrTagSync
from app.clients.jellyfin import JellyfinClient
from app.config import AppConfig
from app.ratings import (
    NOT_RATED,
    RATING_RULE_VERSION,
    RatingResolver,
    TmdbRatings,
    normalise_rating,
    rating_badge_text,
    read_tmdb_key,
)
from app.scanner import MediaInfo
from app.state import Base, MediaState
from app.tagger import build_tags

US = ["G", "PG", "PG-13", "R", "NC-17", "TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G", "TV-PG", "TV-14", "TV-MA"]
NOT_RATED_RAW = ["NR", "Not Rated", "Unrated", "Approved", "nr", "NOT RATED"]
NON_US = [
    "MA15+",
    "MA 15+",
    "M",
    "R18+",
    "-16",
    "-12",
    "-10",
    "15",
    "19",
    "12",
    "L",
    "14",
    "16",
    "18",
    "10",
    "NC16",
    "M18",
    "16+",
    "12+",
    "14+",
    "18+",
    "6+",
    "0+",
    "13",
    "TP",
    "ALL",
    "B-15",
]


# --- normalise_rating -------------------------------------------------------
@pytest.mark.parametrize("raw", US)
def test_a_us_certificate_passes_through_and_never_asks_anyone(raw):
    def boom():
        raise AssertionError("TMDB must not be asked for a US value")

    assert normalise_rating(raw, "TV-MA", boom) == (f"Rated {raw}", raw)


def test_a_us_certificate_is_canonically_cased():
    assert normalise_rating(" tv-ma ") == ("Rated TV-MA", "TV-MA")
    assert normalise_rating("pg-13") == ("Rated PG-13", "PG-13")


@pytest.mark.parametrize("raw", NOT_RATED_RAW)
def test_the_not_rated_family_drops_the_prefix(raw):
    assert normalise_rating(raw) == ("Not Rated", NOT_RATED)
    assert rating_badge_text(NOT_RATED) == "Not Rated"


@pytest.mark.parametrize("raw", NON_US)
def test_a_non_us_value_with_no_us_certificate_anywhere_is_no_rating(raw):
    assert normalise_rating(raw) is None
    assert normalise_rating(raw, "", lambda: None) is None
    # An *arr certification that is itself not a US value settles nothing.
    assert normalise_rating(raw, "16", lambda: "MA15+") is None


@pytest.mark.parametrize("raw", NON_US)
def test_a_non_us_value_takes_the_arr_certification_first(raw):
    calls = []
    got = normalise_rating(raw, "TV-14", lambda: calls.append(1) or "R")
    assert got == ("Rated TV-14", "TV-14")
    assert calls == []  # step (a) settled it: TMDB not asked


@pytest.mark.parametrize("raw", NON_US)
def test_a_non_us_value_falls_to_tmdb_when_the_arr_has_nothing(raw):
    assert normalise_rating(raw, "", lambda: "TV-MA") == ("Rated TV-MA", "TV-MA")
    assert normalise_rating(raw, None, lambda: "R") == ("Rated R", "R")


def test_tmdb_not_configured_skips_step_b():
    assert normalise_rating("MA15+", "", None) is None


def test_a_tmdb_value_that_is_not_a_us_certificate_is_refused():
    assert normalise_rating("16", "", lambda: "12+") is None


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_a_blank_rating_stays_blank(raw):
    assert normalise_rating(raw, "R", lambda: "R") is None


def test_the_badge_and_the_tag_come_from_one_value():
    badge, tag = normalise_rating("Unrated")
    cfg = _rating_cfg().tags
    tags = build_tags("1080p", None, None, [], [], tag, cfg, "jellyfin")
    assert tags == ["xt-1080p", "xt-Not-Rated"]
    assert badge == "Not Rated"
    tags = build_tags("1080p", None, None, [], [], normalise_rating("TV-MA")[1], cfg, "jellyfin")
    assert "xt-TV-MA" in tags


# --- TMDB -------------------------------------------------------------------
def _tmdb(handler, **kw) -> TmdbRatings:
    return TmdbRatings("k" * 32, transport=httpx.MockTransport(handler), min_interval=0, **kw)


def _tv(results):
    return httpx.Response(200, json={"id": 1, "results": results})


def test_a_series_gets_its_us_content_rating():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return _tv([{"iso_3166_1": "GB", "rating": "15"}, {"iso_3166_1": "US", "rating": "TV-MA"}])

    t = _tmdb(handler)
    assert t.us_certificate("tv", "100") == "TV-MA"
    assert seen == ["/3/tv/100/content_ratings"]


def test_a_film_prefers_the_theatrical_us_certification():
    body = {
        "results": [
            {"iso_3166_1": "FR", "release_dates": [{"certification": "12", "type": 3}]},
            {
                "iso_3166_1": "US",
                "release_dates": [
                    {"certification": "", "type": 1},
                    {"certification": "NR", "type": 5},
                    {"certification": "PG-13", "type": 3},
                ],
            },
        ]
    }
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=body)

    assert _tmdb(handler).us_certificate("movie", "7") == "PG-13"
    assert seen == ["/3/movie/7/release_dates"]


def test_a_film_with_only_a_non_us_certificate_in_us_entry_is_none():
    body = {"results": [{"iso_3166_1": "US", "release_dates": [{"certification": "NR", "type": 3}]}]}
    assert _tmdb(lambda r: httpx.Response(200, json=body)).us_certificate("movie", "7") is None


def test_one_lookup_per_series_however_often_it_is_asked():
    n = []

    def handler(request):
        n.append(1)
        return _tv([{"iso_3166_1": "US", "rating": "TV-14"}])

    t = _tmdb(handler)
    series = {"Type": "Series", "ProviderIds": {"Tmdb": "100"}}
    r = RatingResolver(AppConfig(), tmdb=t)
    # The series, then again for each of its episodes' turns: one request.
    for _ in range(5):
        assert r.resolve(series, "16", None) == "TV-14"
    assert len(n) == 1


def test_an_episode_is_never_looked_up_by_its_own_tmdb_id():
    n = []
    t = _tmdb(lambda request: n.append(1) or _tv([]))
    r = RatingResolver(AppConfig(), tmdb=t)
    assert r.resolve({"Type": "Episode", "ProviderIds": {"Tmdb": "999"}}, "16", None) is None
    assert n == []


def test_a_404_is_not_found_and_not_asked_again():
    n = []

    def handler(request):
        n.append(1)
        return httpx.Response(404, json={"success": False})

    t = _tmdb(handler)
    assert t.us_certificate("tv", "5") is None
    assert t.us_certificate("tv", "5") is None
    assert len(n) == 1
    assert t.stats["not_found"] == 1


def test_a_timeout_and_a_500_are_not_found_with_a_count_and_never_raise(caplog):
    def handler(request):
        if request.url.path.endswith("/1/content_ratings"):
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(500)

    t = _tmdb(handler)
    with caplog.at_level(logging.WARNING, logger="app.ratings"):
        assert t.us_certificate("tv", "1") is None
        assert t.us_certificate("tv", "2") is None
    assert t.stats["errors"] == 2
    # Neither the key nor a URL carrying it is logged.
    assert "k" * 32 not in caplog.text and "api_key" not in caplog.text


def test_garbage_json_is_not_found():
    assert _tmdb(lambda r: httpx.Response(200, content=b"<html>")).us_certificate("tv", "3") is None


def test_the_resolver_with_no_tmdb_key_skips_step_b_and_counts_it():
    r = RatingResolver(AppConfig())
    assert r.tmdb is None
    assert r.resolve({"Type": "Series", "ProviderIds": {"Tmdb": "1"}}, "MA15+", None) is None
    assert r.stats["tmdb_off"] == 1 and r.stats["unresolved"] == 1


def test_the_resolver_counts_where_each_rating_came_from():
    class Arr:
        def __init__(self, cert):
            self.cert = cert

        def certification(self, item):
            return self.cert

    t = _tmdb(lambda request: _tv([{"iso_3166_1": "US", "rating": "TV-PG"}]))
    r = RatingResolver(AppConfig(), tmdb=t)
    series = {"Type": "Series", "ProviderIds": {"Tmdb": "1"}}
    assert r.resolve(series, "R", Arr("")) == "R"
    assert r.resolve(series, "NR", Arr("")) == NOT_RATED
    assert r.resolve(series, "16", Arr("TV-14")) == "TV-14"
    assert r.resolve(series, "16", Arr("")) == "TV-PG"
    assert r.resolve({"Type": "Series"}, "16", Arr("")) is None  # no Tmdb id at all
    assert r.resolve(series, "", Arr("")) is None
    assert dict(r.stats) == {
        "us": 1,
        "not_rated": 1,
        "arr": 1,
        "tmdb": 1,
        "unresolved": 1,
        "no_tmdb_id": 1,
        "blank": 1,
    }


# --- the key file (B25's rule) ----------------------------------------------
def _cfg_with_key_file(path) -> AppConfig:
    return AppConfig.model_validate({"tmdb": {"api_key_file": str(path)}})


def test_tmdb_is_off_by_default():
    assert AppConfig().tmdb.api_key_file == ""
    assert read_tmdb_key(AppConfig()) is None
    assert AppConfig.model_validate({"tmdb": {"api_key_file": None}}).tmdb.api_key_file == ""


def test_the_key_is_read_from_a_file_under_the_secrets_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "API_KEY_FILE_ROOT", tmp_path)
    f = tmp_path / "tmdb"
    f.write_text("abc123\n")
    assert read_tmdb_key(_cfg_with_key_file(f)) == "abc123"
    assert RatingResolver(_cfg_with_key_file(f)).tmdb is not None


def test_a_key_file_outside_the_root_is_refused(tmp_path, monkeypatch, caplog):
    root = tmp_path / "secrets"
    root.mkdir()
    monkeypatch.setattr(config_module, "API_KEY_FILE_ROOT", root)
    outside = tmp_path / "tmdb"
    outside.write_text("abc123")
    with caplog.at_level(logging.WARNING, logger="app.ratings"):
        assert read_tmdb_key(_cfg_with_key_file(outside)) is None
        assert read_tmdb_key(_cfg_with_key_file(root / ".." / "tmdb")) is None
    assert "abc123" not in caplog.text


def test_a_missing_or_empty_key_file_turns_tmdb_off_without_raising(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "API_KEY_FILE_ROOT", tmp_path)
    assert read_tmdb_key(_cfg_with_key_file(tmp_path / "absent")) is None
    (tmp_path / "empty").write_text("\n")
    assert read_tmdb_key(_cfg_with_key_file(tmp_path / "empty")) is None


# --- delivery: one full re-tag ----------------------------------------------
def test_the_rating_rule_version_is_part_of_the_tag_config_hash(monkeypatch):
    before = pipeline._tag_config_hash(AppConfig())
    monkeypatch.setattr(pipeline, "RATING_RULE_VERSION", RATING_RULE_VERSION + 1)
    assert pipeline._tag_config_hash(AppConfig()) != before
    monkeypatch.undo()
    assert pipeline._tag_config_hash(AppConfig()) == before


# --- the pipeline -----------------------------------------------------------
class FakeJellyfin:
    get_tags = JellyfinClient.get_tags

    def __init__(self):
        self.tags: dict[str, list[str]] = {}
        self.refreshed: list[str] = []
        self.fallbacks: list[str] = []

    def set_managed_tags(self, item_id, item, prefix, tags, fallback_rating="", legacy_prefixes=()):
        self.tags[item_id] = list(tags)
        self.fallbacks.append(fallback_rating)

    def get_current_tags(self, item_ids):
        return {i: self.tags[i] for i in item_ids if i in self.tags}

    def refresh_item(self, item_id):
        self.refreshed.append(item_id)


class FakeArr:
    def __init__(self, cert=""):
        self.cert = cert

    def fallback_rating(self, item):
        return ""

    def certification(self, item):
        return self.cert

    def sync_item(self, item, tags_by_kind):
        pass


def _rating_cfg() -> AppConfig:
    """The rating tag is written to Jellyfin only when ``tags.destinations.rating`` says so."""
    return AppConfig.model_validate({"tags": {"destinations": {"rating": ["poster", "jellyfin"]}}})


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _info(resolution="1080p"):
    return MediaInfo(resolution, [], [], None, None, [], [])


def _run(session, tmp_path, rating, *, arr_cert="", tmdb_rating=None, info=None, jf=None, item_id="a"):
    jf = jf or FakeJellyfin()
    folder = tmp_path / item_id
    folder.mkdir(exist_ok=True)
    item = {
        "Id": item_id,
        "Name": f"Film {item_id}",
        "Type": "Movie",
        "Path": str(folder / "f.mkv"),
        "OfficialRating": rating,
        "ProviderIds": {"Tmdb": "42"},
        "Tags": [],
    }
    t = None
    if tmdb_rating is not None:
        t = _tmdb(
            lambda r: httpx.Response(
                200,
                json={"results": [{"iso_3166_1": "US", "release_dates": [{"certification": tmdb_rating, "type": 3}]}]},
            )
        )
    resolver = RatingResolver(AppConfig(), tmdb=t)
    pipeline._process_one_item(
        jf,
        FakeArr(arr_cert),
        session,
        _rating_cfg(),
        item,
        str(folder / "f.mkv"),
        "",
        1.0,
        info or _info(),
        ratings=resolver,
    )
    return jf, folder, session.get(MediaState, f"jellyfin:{item_id}")


def test_a_non_us_rating_leaves_no_tag_and_no_rating_in_the_row(session, tmp_path):
    jf, _, row = _run(session, tmp_path, "MA15+")
    assert jf.tags["a"] == ["xt-1080p"]
    assert row.content_rating is None
    assert jf.fallbacks == [""]  # nothing is written back to OfficialRating


def test_a_non_us_rating_takes_tmdb_us_value_for_badge_and_tag(session, tmp_path):
    jf, _, row = _run(session, tmp_path, "16", tmdb_rating="R")
    assert jf.tags["a"] == ["xt-1080p", "xt-R"]
    assert json.loads(row.tags_applied) == ["xt-1080p", "xt-R"]
    assert row.content_rating == "R"
    assert jf.fallbacks == [""]


def test_a_non_us_rating_takes_the_arr_certification_first(session, tmp_path):
    jf, _, row = _run(session, tmp_path, "12+", arr_cert="TV-14", tmdb_rating="R")
    assert jf.tags["a"] == ["xt-1080p", "xt-TV-14"]


def test_not_rated_is_tagged_with_the_not_rated_spelling(session, tmp_path):
    jf, _, row = _run(session, tmp_path, "NR")
    assert jf.tags["a"] == ["xt-1080p", "xt-Not-Rated"]
    assert row.content_rating == "Not Rated"


def test_the_badge_text_for_the_normalised_value():
    from app.pipeline import _make_badge_groups

    _, rating = _make_badge_groups(_info(), "Not Rated", AppConfig())
    assert rating.labels == ["Not Rated"]
    _, rating = _make_badge_groups(_info(), "TV-MA", AppConfig())
    assert rating.labels == ["Rated TV-MA"]


# --- B34(6): the stale poster -----------------------------------------------
def _poster(path, colour):
    from PIL import Image

    Image.new("RGB", (200, 300), colour).save(path, format="JPEG")


def test_an_item_with_nothing_left_to_paint_gets_its_original_poster_back(session, tmp_path):
    # Its only badge was a rating: the folder holds the painted poster and its .orig.
    folder = tmp_path / "a"
    folder.mkdir()
    _poster(folder / "poster.jpg.orig", (10, 20, 30))
    _poster(folder / "poster.jpg", (200, 0, 0))
    jf, _, _ = _run(session, tmp_path, "MA15+", info=_info("unknown"))
    assert (folder / "poster.jpg").read_bytes() == (folder / "poster.jpg.orig").read_bytes()
    assert jf.refreshed == ["a"]
    assert (folder / "poster.jpg.orig").exists()  # the clean copy is kept


def test_a_clean_poster_is_not_rewritten_or_refreshed_every_scan(session, tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    _poster(folder / "poster.jpg.orig", (10, 20, 30))
    _poster(folder / "poster.jpg", (200, 0, 0))
    jf, _, _ = _run(session, tmp_path, "MA15+", info=_info("unknown"))
    jf2 = FakeJellyfin()
    _run(session, tmp_path, "MA15+", info=_info("unknown"), jf=jf2)
    assert jf2.refreshed == []


def test_an_item_with_no_backup_and_nothing_to_paint_is_left_alone(session, tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    _poster(folder / "poster.jpg", (200, 0, 0))
    before = (folder / "poster.jpg").read_bytes()
    jf, _, _ = _run(session, tmp_path, "MA15+", info=_info("unknown"))
    assert (folder / "poster.jpg").read_bytes() == before
    assert jf.refreshed == []


def test_an_item_that_still_has_a_badge_is_repainted_not_restored(session, tmp_path):
    folder = tmp_path / "a"
    folder.mkdir()
    _poster(folder / "poster.jpg.orig", (10, 20, 30))
    _poster(folder / "poster.jpg", (10, 20, 30))
    jf, _, _ = _run(session, tmp_path, "MA15+", info=_info("1080p"))
    assert (folder / "poster.jpg").read_bytes() != (folder / "poster.jpg.orig").read_bytes()
    assert jf.refreshed == ["a"]


def test_arrtagsync_certification_is_what_step_a_reads():
    """The real ArrTagSync has the method the resolver calls (FakeArr above mirrors it)."""
    assert callable(ArrTagSync.certification)
    assert ratings.US_RATINGS["TV-Y7-FV"] == "TV-Y7-FV"
