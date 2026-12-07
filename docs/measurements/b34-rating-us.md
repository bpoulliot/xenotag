# B34 — the content rating, measured (2026-12-06)

Instrument: `scripts/measure_rating_normalise.py` (self-test: `--self-test`, in CI). Run in a throwaway container of the
v1.13.1 image with the working tree's `app/` mounted read-only, against a COPY of production `state.db` (9,047 rows,
copied with its WAL), Jellyfin and the five Sonarr/Radarr instances by GET only (every client behind the read-only transport,
which refused nothing), and TMDB by GET with the operator's key mounted read-only at `/run/secrets`. One lookup per
series/movie; 367 requests, 0 errors, 3 returned 404.

Sample: every one of the 9,047 items that has a row (all of Jellyfin's 9,047 listed items). The rule is applied to
Jellyfin's CURRENT `OfficialRating`; 28 items' rating differs from what their row last applied. Not determined:
whether TMDB's US entry is what Jellyfin's own provider would call right (it is the certificate the operator named).

| Outcome | items |
|---|---:|
| US certificate, unchanged | 6882 |
| Not-rated family -> `Not Rated`, no prefix | 590 |
| Blank (unchanged: no badge, no tag) | 1206 |
| Non-US, step (a) the *arr's US certification | **0** |
| Non-US, step (b) TMDB's US entry | **152** |
| Non-US, no US certificate: **no badge, no tag** | **217** |

Why step (a) settles nothing: of the 369 non-US items, 368 have a matched *arr object, and
that object's certification is itself non-US for 268 and blank for 101: the *arr
copies the same foreign certificate Jellyfin holds.

| Jellyfin `OfficialRating` | items | US via TMDB | no US certificate |
|---|---:|---:|---:|
| `MA15+` | 81 | 24 | 57 |
| `M` | 68 | 14 | 54 |
| `16` | 53 | 33 | 20 |
| `14` | 28 | 13 | 15 |
| `16+` | 24 | 21 | 3 |
| `12` | 21 | 9 | 12 |
| `-16` | 17 | 13 | 4 |
| `15` | 14 | 3 | 11 |
| `12+` | 12 | 8 | 4 |
| `18` | 9 | 3 | 6 |
| `MA 15+` | 5 | 0 | 5 |
| `-12` | 4 | 4 | 0 |
| `14+` | 4 | 1 | 3 |
| `18+` | 4 | 0 | 4 |
| `10` | 3 | 1 | 2 |
| `M18` | 3 | 0 | 3 |
| `NC16` | 3 | 1 | 2 |
| `13` | 2 | 0 | 2 |
| `19` | 2 | 0 | 2 |
| `6+` | 2 | 1 | 1 |
| `L` | 2 | 1 | 1 |
| `TP` | 2 | 0 | 2 |
| `-10` | 1 | 0 | 1 |
| `0+` | 1 | 1 | 0 |
| `15+` | 1 | 1 | 0 |
| `ALL` | 1 | 0 | 1 |
| `B-15` | 1 | 0 | 1 |
| `R18+` | 1 | 0 | 1 |
| **total** | **369** | **152** | **217** |

