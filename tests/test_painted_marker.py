"""Roadmap B36: a painted poster is never backed up as its own original.

apply_overlay() used to copy the poster to ``.orig`` whenever no ``.orig``
existed. If the backup was lost while the poster still carried pills, the
painted poster became the "original" and every later render drew new pills
over the old ones (production: 150 badged ``.orig`` files, 3 with none).
"""

from __future__ import annotations

import logging

from PIL import Image

from app import pipeline
from app.config import AppConfig, ImageConfig
from app.overlay import PAINTED_MARKER, apply_overlay, is_painted, restore_original
from app.scanner import AudioTrack, MediaInfo, SubTrack


def _groups():
    info = MediaInfo(
        resolution="1080p",
        languages=["EN"],
        raw_audio_langs=["eng"],
        video_codec="AV1",
        hdr_type=None,
        audio_tracks=[AudioTrack(lang="EN", codec="Opus")],
        subtitle_tracks=[SubTrack(lang="EN", format="PGS", embedded=True)],
    )
    return pipeline._make_badge_groups(info, "R", AppConfig())


def _poster(path, colour=(40, 80, 120)):
    Image.new("RGB", (400, 600), colour).save(path, "JPEG")


def test_a_painted_poster_carries_the_marker_and_its_backup_does_not(tmp_path):
    _poster(tmp_path / "poster.jpg")
    groups, rating = _groups()
    assert apply_overlay(tmp_path, groups, rating, ImageConfig()) == tmp_path / "poster.jpg"
    assert is_painted(tmp_path / "poster.jpg")
    assert not is_painted(tmp_path / "poster.jpg.orig")


def test_the_marker_survives_a_second_render(tmp_path):
    _poster(tmp_path / "poster.jpg")
    groups, rating = _groups()
    apply_overlay(tmp_path, groups, rating, ImageConfig())
    apply_overlay(tmp_path, groups, rating, ImageConfig())
    assert is_painted(tmp_path / "poster.jpg")
    assert not is_painted(tmp_path / "poster.jpg.orig")


def test_a_painted_poster_with_no_backup_is_not_backed_up_or_painted(tmp_path, caplog):
    _poster(tmp_path / "poster.jpg")
    groups, rating = _groups()
    apply_overlay(tmp_path, groups, rating, ImageConfig())
    (tmp_path / "poster.jpg.orig").unlink()  # the backup is lost
    painted = (tmp_path / "poster.jpg").read_bytes()

    with caplog.at_level(logging.WARNING, logger="app.overlay"):
        assert apply_overlay(tmp_path, groups, rating, ImageConfig()) is None

    assert not (tmp_path / "poster.jpg.orig").exists()
    assert (tmp_path / "poster.jpg").read_bytes() == painted
    assert "B36" in caplog.text and "backup poster.jpg.orig is missing" in caplog.text


def test_a_painted_backup_is_not_painted_over(tmp_path, caplog):
    _poster(tmp_path / "poster.jpg")
    groups, rating = _groups()
    apply_overlay(tmp_path, groups, rating, ImageConfig())
    # Something copied the painted poster over the backup.
    (tmp_path / "poster.jpg.orig").write_bytes((tmp_path / "poster.jpg").read_bytes())
    _poster(tmp_path / "poster.jpg", (200, 0, 0))
    before = (tmp_path / "poster.jpg").read_bytes()

    with caplog.at_level(logging.WARNING, logger="app.overlay"):
        assert apply_overlay(tmp_path, groups, rating, ImageConfig()) is None

    assert (tmp_path / "poster.jpg").read_bytes() == before
    assert "is itself a painted poster" in caplog.text


def test_a_painted_backup_is_not_restored(tmp_path):
    _poster(tmp_path / "poster.jpg")
    groups, rating = _groups()
    apply_overlay(tmp_path, groups, rating, ImageConfig())
    (tmp_path / "poster.jpg.orig").write_bytes((tmp_path / "poster.jpg").read_bytes())
    _poster(tmp_path / "poster.jpg", (200, 0, 0))
    assert restore_original(tmp_path, ImageConfig()) is None


def test_a_clean_poster_with_no_backup_is_still_backed_up(tmp_path):
    _poster(tmp_path / "poster.jpg")
    original = (tmp_path / "poster.jpg").read_bytes()
    groups, rating = _groups()
    apply_overlay(tmp_path, groups, rating, ImageConfig())
    assert (tmp_path / "poster.jpg.orig").read_bytes() == original


def test_the_png_fallback_is_marked_too(tmp_path, monkeypatch):
    Image.new("RGB", (400, 600), (40, 80, 120)).save(tmp_path / "poster.png", "PNG")
    real_save = Image.Image.save

    def jpeg_fails(self, fp, format=None, **kw):
        if format == "JPEG":
            raise OSError("no JPEG encoder")
        return real_save(self, fp, format, **kw)

    monkeypatch.setattr(Image.Image, "save", jpeg_fails)
    groups, rating = _groups()
    assert apply_overlay(tmp_path, groups, rating, ImageConfig()) == tmp_path / "poster.png"
    assert is_painted(tmp_path / "poster.png")


def test_unmarked_and_unreadable_files_are_not_painted(tmp_path):
    _poster(tmp_path / "clean.jpg")
    other = tmp_path / "other.jpg"
    Image.new("RGB", (10, 10)).save(other, "JPEG", comment=b"made by another tool")
    (tmp_path / "junk.jpg").write_bytes(b"not an image")
    assert not is_painted(tmp_path / "clean.jpg")
    assert not is_painted(other)
    assert not is_painted(tmp_path / "junk.jpg")
    assert not is_painted(tmp_path / "missing.jpg")
    assert PAINTED_MARKER == b"xenotag:painted"
