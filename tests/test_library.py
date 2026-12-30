"""② Library scan: CUE-wins dedup, 90-day recent filter, incremental."""
from __future__ import annotations

import os

from pure_player.core import library_db


def _albums(db):
    return {a["title"]: a for a in db.albums()}


def test_librarydb_creates_missing_parent_dir(tmp_path):
    path = os.path.join(str(tmp_path), "pure_player", "library.db")
    db = library_db.LibraryDB(path)
    assert os.path.exists(path)
    db.db.close()


def test_clear_library(demo_db):
    assert demo_db.albums()
    demo_db.clear_library()
    assert not demo_db.albums()
    n = demo_db.db.execute(
        "SELECT COUNT(*) c FROM tracks").fetchone()
    assert n["c"] == 0


def test_busy_timeout_enabled(demo_db):
    # concurrent instances must wait, not fail "database is locked"
    v = demo_db.db.execute("PRAGMA busy_timeout").fetchone()
    assert v[0] >= 30000


def test_multidisc_cue_same_dir(tmp_path):
    # one folder with several image CUEs (box set) must index as
    # separate albums without an IntegrityError (regression: the
    # real "Beautiful Classical Melodies" CD1-3 folders)
    from pure_player.core import demo

    d = tmp_path / "box"
    d.mkdir()
    for disc in (1, 2):
        demo._write_wav(str(d / f"img{disc}.wav"),
                        demo._sine(0.05, 440 + disc, 44100),
                        44100, 16)
        (d / f"cd{disc}.cue").write_text(
            f'PERFORMER "Box Artist"\nTITLE "Box Disc {disc}"\n'
            f'FILE "img{disc}.wav" WAVE\n'
            '  TRACK 01 AUDIO\n'
            '    TITLE "Song One"\n'
            '    INDEX 01 00:00:00\n',
            encoding="utf-8")
    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    stats = db.scan(str(tmp_path))
    assert stats.errors == 0
    al = {a["title"] for a in db.albums()}
    assert al == {"Box Disc 1", "Box Disc 2"}
    # rescan must not duplicate rows (drop-by-dir handles all)
    stats2 = db.scan(str(tmp_path))
    assert len(db.albums()) == 2
    assert stats2.skipped >= 1


def test_albums_present(demo_db):
    al = _albums(demo_db)
    assert "Demo 統合アルバム" in al
    assert "Multi File Album" in al
    assert "Live Takes" in al
    assert "Archive Session" in al
    assert len(al) == 4


def test_cue_dedup(demo_db):
    """A CUE-referenced WAV never becomes a standalone album."""
    for a in demo_db.albums():
        if a["has_cue"]:
            # no other album shares the same directory
            dupes = [b for b in demo_db.db.execute(
                "SELECT id FROM albums WHERE dir=?",
                (a["dir"],))]
            assert len(dupes) == 1
    # every track of the image CUE is inside the CUE album only
    img = demo_db.db.execute(
        "SELECT COUNT(*) c FROM tracks t JOIN albums a "
        "ON a.id=t.album_id WHERE a.has_cue=1 "
        "AND t.file_path LIKE '%demo_image.wav'").fetchone()
    assert img["c"] == 3


def test_recent_90d_filter(demo_db):
    rec = {a["title"] for a in
           demo_db.albums(recent_days=library_db.RECENT_DAYS)}
    assert "Archive Session" not in rec      # backdated 120 days
    assert "Demo 統合アルバム" in rec
    assert len(rec) == 3


def test_incremental_skip(demo_db, demo_root):
    _, music = demo_root
    st = demo_db.scan(music)
    assert st.skipped == 4
    assert st.albums == 0


def test_removal_on_delete(demo_db, demo_root):
    _, music = demo_root
    import shutil
    shutil.rmtree(os.path.join(music, "Pure Demo Solo",
                               "Live Takes"))
    st = demo_db.scan(music)
    assert "Live Takes" not in _albums(demo_db)
    assert st.removed == 1


def test_image_track_windows(demo_db):
    """INDEX offsets → exact sample windows (gapless data)."""
    al = _albums(demo_db)["Demo 統合アルバム"]
    rows = demo_db.album_tracks(al["id"])
    assert [r["start_sample"] for r in rows] == [
        0, 8 * 44100, 14 * 44100]
    assert rows[0]["end_sample"] == 8 * 44100
    assert rows[1]["end_sample"] == 14 * 44100
    assert rows[2]["end_sample"] == 0        # to EOF
    assert rows[2]["is_image"] == 1


def test_format_badges(demo_db):
    al = _albums(demo_db)["Demo 統合アルバム"]
    assert al["fmt"] == "24bit/44.1kHz"
    plain = _albums(demo_db)["Live Takes"]
    assert plain["fmt"] == "16bit/44.1kHz"


def _jpeg_bytes() -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QImage
    img = QImage(30, 30, QImage.Format.Format_RGB32)
    img.fill(QColor("#34D399"))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert img.save(buf, "JPEG", 95)
    data = bytes(buf.data())
    buf.close()
    assert data[:2] == b"\xff\xd8"
    return data


def _embed_cover(path: str, data: bytes) -> None:
    from _tag_helpers import write_wav_id3
    write_wav_id3(path, apic=data, apic_mime="image/jpeg", apic_type=3)


def test_embedded_cover_roundtrip(tmp_path):
    """Round 24: .REC analog rips carry the jacket only as an
    ID3 APIC inside the WAV — tagging.embedded_cover must return
    those bytes, and b"" for files without embedded art."""
    from pure_player.core import demo, tagging

    p = str(tmp_path / "t.wav")
    demo._write_wav(p, demo._sine(0.02, 440, 44100), 44100, 16)
    _embed_cover(p, jpeg := _jpeg_bytes())
    assert tagging.embedded_cover(p) == jpeg

    p2 = str(tmp_path / "plain.wav")
    demo._write_wav(p2, demo._sine(0.02, 330, 44100), 44100, 16)
    assert tagging.embedded_cover(p2) == b""


def test_scan_indexes_embedded_cover(tmp_path, monkeypatch):
    """The scan falls back to embedded APIC when no cover.jpg /
    folder.jpg exists, caching it under XDG_CACHE_HOME; an external
    cover file keeps priority."""
    from pure_player.core import demo, library_db

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    music = tmp_path / "music" / "ATart20_TempestSR"
    (music / "Ambrosia_One Eighty").mkdir(parents=True)
    d = music / "Ambrosia_One Eighty"
    for i in (1, 2):
        demo._write_wav(str(d / f"0{i}.Track.wav"),
                        demo._sine(0.05, 440 * i, 44100), 44100, 16)
    jpeg = _jpeg_bytes()
    _embed_cover(str(d / "01.Track.wav"), jpeg)
    (music / "WithExternal").mkdir()
    demo._write_wav(str(music / "WithExternal" / "01.A.wav"),
                    demo._sine(0.05, 500, 44100), 44100, 16)
    (music / "WithExternal" / "cover.jpg").write_bytes(jpeg)
    _embed_cover(str(music / "WithExternal" / "01.A.wav"),
                 _jpeg_bytes())

    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(str(tmp_path / "music"))
    by = _albums(db)
    emb = by["Ambrosia_One Eighty"]
    assert emb["cover_path"].endswith(".jpg")
    with open(emb["cover_path"], "rb") as fh:
        assert fh.read() == jpeg
    ext = by["WithExternal"]
    assert ext["cover_path"].endswith("cover.jpg")
    # external file wins; intent = NOT the extracted XDG art-cache copy.
    # (measured: a blanket `"cache" not in path` guard breaks when the
    # pytest tmp root itself contains "cache" — e.g. Hermes scratch.)
    assert ext["cover_path"] == os.path.join(
        str(music / "WithExternal"), "cover.jpg")
    db.db.close()
