"""The content rating xenotag shows and tags (roadmap B34).

Jellyfin's ``OfficialRating`` is whatever country's certificate the metadata
provider held: ``MA15+``, ``-16``, ``NC16``, ``12+``. Painted as ``Rated 16`` on
a poster and written as a tag, it meant nothing to a US viewer, and a "not rated"
value read as a rating ("Rated Not Rated"). So every rating goes through
``normalise_rating()``, which badge and tag both use:

* a **US certificate** (``US_RATINGS``) passes through, canonically cased;
* the **not-rated family** (``NOT_RATED_VALUES``) becomes ``Not Rated`` with no
  "Rated " prefix;
* **anything else** is replaced by the item's US certificate -- the matched
  Sonarr/Radarr object's, when that is a US value, else TMDB's US entry -- or the
  item gets **no rating badge and no rating tag**. Nothing is ever mapped by
  guess: a ``16`` has no US equivalent xenotag can name.

The US value is never written back to Jellyfin (``OfficialRating`` is not
touched). Everything here is read-only against TMDB and the *arrs.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import httpx

from . import config as config_module

log = logging.getLogger(__name__)

# Bump when a change here alters what an existing item's badge or tag says.
# pipeline._tag_config_hash() folds it in, so the first scan after the release is
# a full re-tag: re-probe, rewrite the rating tags (the old ones leave through
# the normal drift path), look the US certificate up, repaint from ``.orig``.
# 1: this module (B34).
RATING_RULE_VERSION = 1

US_RATINGS: dict[str, str] = {
    r.upper(): r
    for r in ("G", "PG", "PG-13", "R", "NC-17", "TV-Y", "TV-Y7", "TV-Y7-FV", "TV-G", "TV-PG", "TV-14", "TV-MA")
}

NOT_RATED = "Not Rated"
NOT_RATED_VALUES = frozenset({"NR", "NOT RATED", "UNRATED", "APPROVED"})


def us_rating(value: str | None) -> str | None:
    """``value`` as a canonical US certificate, or None if it is not one."""
    return US_RATINGS.get((value or "").strip().upper())


def rating_badge_text(value: str) -> str:
    """The badge text for a normalised rating value (the tag value)."""
    return value if value == NOT_RATED else f"Rated {value}"


def normalise_rating(
    raw: str | None,
    arr_cert: str | None = None,
    tmdb: Callable[[], str | None] | None = None,
) -> tuple[str, str] | None:
    """``(badge_text, tag_value)`` for a rating, or None when there is nothing to show.

    ``raw`` is the rating the item carries; ``arr_cert`` is its matched
    Sonarr/Radarr certification; ``tmdb`` looks the TMDB US certificate up and is
    called only when ``raw`` is neither US nor not-rated and ``arr_cert`` did not
    settle it, so a library of US ratings makes no call.
    """
    value = (raw or "").strip()
    if not value:
        return None
    us = us_rating(value)
    if us is None and value.upper() in NOT_RATED_VALUES:
        return rating_badge_text(NOT_RATED), NOT_RATED
    if us is None:
        us = us_rating(arr_cert)
    if us is None and tmdb is not None:
        us = us_rating(tmdb())
    if us is None:
        return None
    return rating_badge_text(us), us


# --- TMDB -------------------------------------------------------------------

TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_TIMEOUT = 5.0
# TMDB allows roughly 50 requests a second; xenotag asks for at most 20.
TMDB_MIN_INTERVAL = 0.05


def read_tmdb_key(cfg: Any) -> str | None:
    """The TMDB key named by ``tmdb.api_key_file``, or None (unset, or not usable).

    B25's rule: the file must resolve under ``API_KEY_FILE_ROOT``. A bad file is
    logged and TMDB stays off -- an optional enrichment never fails a scan.
    """
    path = (cfg.tmdb.api_key_file or "").strip()
    if not path:
        return None
    resolved = os.path.realpath(path)
    root_prefix = os.path.join(os.path.realpath(config_module.API_KEY_FILE_ROOT), "")
    if not resolved.startswith(root_prefix):
        log.warning("tmdb.api_key_file %s does not resolve under %s; TMDB lookups are off", path, root_prefix)
        return None
    try:
        with open(resolved, encoding="utf-8") as fh:
            value = fh.read().strip()
    except OSError as exc:
        log.warning("tmdb.api_key_file could not be read (%s); TMDB lookups are off", type(exc).__name__)
        return None
    if not value:
        log.warning("tmdb.api_key_file %s is empty; TMDB lookups are off", path)
        return None
    return value


class TmdbRatings:
    """US certificates from TMDB, one lookup per series/movie per instance.

    A failure of any kind (HTTP error, timeout, no US entry, a value that is not
    a US certificate) is "not found", counted, and cached for the instance's life:
    one scan asks once, however many times an item or its episodes come back.
    The key travels in a query parameter, so no exception text or URL is logged.
    """

    def __init__(
        self,
        api_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = TMDB_TIMEOUT,
        min_interval: float = TMDB_MIN_INTERVAL,
        base: str = TMDB_BASE,
    ) -> None:
        # httpx logs every request URL at INFO, and a v3 key is part of it.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._key = api_key
        self._base = base
        self._client = httpx.Client(timeout=timeout, transport=transport)
        self._min_interval = min_interval
        self._last = 0.0
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str], str | None] = {}
        self.stats: Counter = Counter()

    def close(self) -> None:
        self._client.close()

    def us_certificate(self, kind: str, tmdb_id: str) -> str | None:
        """``kind`` is ``"tv"`` or ``"movie"``; returns a canonical US certificate or None."""
        key = (kind, str(tmdb_id))
        with self._lock:
            if key in self._cache:
                return self._cache[key]
            value = self._fetch(kind, str(tmdb_id))
            self._cache[key] = value
            return value

    def _fetch(self, kind: str, tmdb_id: str) -> str | None:
        wait = self._last + self._min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        path = f"/tv/{tmdb_id}/content_ratings" if kind == "tv" else f"/movie/{tmdb_id}/release_dates"
        self.stats["lookups"] += 1
        try:
            r = self._client.get(f"{self._base}{path}", params={"api_key": self._key})
            self._last = time.monotonic()
            if r.status_code == 404:
                self.stats["not_found"] += 1
                return None
            r.raise_for_status()
            body = r.json()
        except httpx.HTTPStatusError as exc:
            self.stats["errors"] += 1
            log.warning("TMDB lookup %s/%s failed: HTTP %s", kind, tmdb_id, exc.response.status_code)
            return None
        except (httpx.HTTPError, ValueError) as exc:
            self._last = time.monotonic()
            self.stats["errors"] += 1
            log.warning("TMDB lookup %s/%s failed: %s", kind, tmdb_id, type(exc).__name__)
            return None
        found = _us_entry(kind, body)
        self.stats["found" if found else "no_us"] += 1
        return found


def _us_entry(kind: str, body: object) -> str | None:
    results = body.get("results") if isinstance(body, dict) else None
    for entry in results if isinstance(results, list) else []:
        if not isinstance(entry, dict) or entry.get("iso_3166_1") != "US":
            continue
        if kind == "tv":
            return us_rating(entry.get("rating"))
        # A film has one entry per release type; theatrical (3) first, then any.
        releases = [r for r in entry.get("release_dates") or [] if isinstance(r, dict)]
        releases.sort(key=lambda r: r.get("type") != 3)
        for release in releases:
            found = us_rating(release.get("certification"))
            if found:
                return found
    return None


class RatingResolver:
    """One scan's rating decisions: ``normalise_rating()`` plus its inputs and its counts."""

    def __init__(self, cfg: Any, *, tmdb: TmdbRatings | None = None) -> None:
        if tmdb is None:
            key = read_tmdb_key(cfg)
            tmdb = TmdbRatings(key) if key else None
        self.tmdb = tmdb
        self.stats: Counter = Counter()

    def close(self) -> None:
        if self.tmdb is not None:
            self.tmdb.close()

    def resolve(self, item: dict, raw: str | None, arr: Any) -> str | None:
        """The normalised rating value (tag value) for ``item``, or None for no rating."""
        value = (raw or "").strip()
        if not value:
            self.stats["blank"] += 1
            return None
        if us_rating(value) or value.upper() in NOT_RATED_VALUES:
            result = normalise_rating(value)
            self.stats["us" if us_rating(value) else "not_rated"] += 1
            return result[1] if result else None
        # Not a US value and not "not rated": the item's own US certificate, if any.
        arr_cert = arr.certification(item) if arr is not None else ""
        source = ""

        def lookup() -> str | None:
            nonlocal source
            found = self._tmdb_lookup(item)
            source = "tmdb" if found else ""
            return found

        result = normalise_rating(value, arr_cert, lookup)
        if result is None:
            self.stats["unresolved"] += 1
            return None
        self.stats[source or "arr"] += 1
        return result[1]

    def _tmdb_lookup(self, item: dict) -> str | None:
        if self.tmdb is None:
            self.stats["tmdb_off"] += 1
            return None
        tmdb_id = ((item.get("ProviderIds") or {}).get("Tmdb") or "").strip()
        # A scan's items are Series and Movie, whose own Tmdb id is the one to ask for;
        # an Episode's id is not its series', so it is never looked up by it.
        kind = {"Series": "tv", "Movie": "movie"}.get(item.get("Type") or "")
        if not tmdb_id or kind is None:
            self.stats["no_tmdb_id"] += 1
            return None
        return self.tmdb.us_certificate(kind, tmdb_id)

    def summary(self) -> str:
        parts = [f"{k}={v}" for k, v in sorted(self.stats.items())]
        if self.tmdb is not None:
            parts += [f"tmdb.{k}={v}" for k, v in sorted(self.tmdb.stats.items())]
        return ", ".join(parts) or "no ratings"
