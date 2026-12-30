"""Comprehensive tests for zero-dependency pure-Python tagging.py & DSF probe."""
from __future__ import annotations

import struct
import wave

from _tag_helpers import (
    build_id3v23,
    write_flac_metadata,
    write_m4a_metadata,
    write_mp3_id3,
    write_wav_id3,
)
from pure_player.core import decoder, library_db, tagging


def _blank_wav(path: str) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x00\x00\x00\x00" * 100)


def test_wav_id3_tags_and_embedded_cover_utf8_and_japanese(tmp_path):
    p = str(tmp_path / "jp.wav")
    _blank_wav(p)
    jpeg = b"\xff\xd8\xff\xe0FAKEJPEGDATA\xff\xd9"
    write_wav_id3(
        p,
        tags={
            "TIT2": "夜明けのメロディ",
            "TPE1": "テスト楽団",
            "TALB": "名盤コレクション",
            "TRCK": "3/12",
            "TPOS": "2/2",
            "TDRC": "2026",
            "TCON": "Jazz",
        },
        apic=jpeg,
        apic_type=3,
    )
    tags = tagging.read_tags(p)
    assert tags["TIT2"] == "夜明けのメロディ"
    assert tags["TPE1"] == "テスト楽団"
    assert tags["TALB"] == "名盤コレクション"
    assert tags["TRCK"] == "3/12"
    assert tags["TPOS"] == "2/2"
    assert tags["TDRC"] == "2026"
    assert tags["TCON"] == "Jazz"
    assert tagging.embedded_cover(p) == jpeg


def test_mp3_id3v2_and_id3v1_fallback(tmp_path):
    p = tmp_path / "track.mp3"
    p.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 200)
    write_mp3_id3(
        str(p),
        tags={"TIT2": "MP3 Song", "TPE1": "MP3 Artist", "TRCK": "5"},
        apic=b"\x89PNG\r\n\x1a\nFAKEPNG",
    )
    tags = tagging.read_tags(str(p))
    assert tags["TIT2"] == "MP3 Song"
    assert tags["TPE1"] == "MP3 Artist"
    assert tags["TRCK"] == "5"
    assert tagging.embedded_cover(str(p)) == b"\x89PNG\r\n\x1a\nFAKEPNG"

    # ID3v1-only fallback (no ID3v2 header)
    v1 = tmp_path / "v1.mp3"
    tail = (
        b"TAG"
        + b"Legacy Title".ljust(30, b"\x00")
        + b"Legacy Artist".ljust(30, b"\x00")
        + b"Legacy Album".ljust(30, b"\x00")
        + b"1999"
        + b"\x00" * 28
        + b"\x00\x07\x00"
    )
    v1.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 64 + tail)
    tags_v1 = tagging.read_tags(str(v1))
    assert tags_v1["TIT2"] == "Legacy Title"
    assert tags_v1["TPE1"] == "Legacy Artist"
    assert tags_v1["TRCK"] == "7"


def test_flac_vorbis_comment_and_picture_without_ffmpeg(tmp_path):
    # Minimal valid fLaC stream with STREAMINFO (34B) + audio stub
    flac = tmp_path / "s.flac"
    streaminfo = b"\x00" * 34
    flac.write_bytes(
        b"fLaC" + bytes([0x80 | 0]) + len(streaminfo).to_bytes(3, "big")
        + streaminfo + b"\xff\xf8"
    )
    jpeg = b"\xff\xd8\xff\xe0FLACJPG\xff\xd9"
    write_flac_metadata(
        str(flac),
        tags={"title": "Flac Track", "artist": "Flac Group", "discnumber": "1/2"},
        picture=jpeg,
        picture_type=3,
    )
    tags = tagging.read_tags(str(flac))
    assert tags["TIT2"] == "Flac Track"
    assert tags["TPE1"] == "Flac Group"
    assert tags["TPOS"] == "1/2"
    assert tagging.embedded_cover(str(flac)) == jpeg


def test_mp4_atoms_trkn_disk_and_cover(tmp_path):
    def box(t: bytes, body: bytes) -> bytes:
        return struct.pack(">I", 8 + len(body)) + t + body

    m4a = tmp_path / "s.m4a"
    m4a.write_bytes(box(b"ftyp", b"M4A \x00\x00\x00\x00M4A ") + box(b"moov", b""))
    png = b"\x89PNG\r\n\x1a\nMP4COVER"
    write_m4a_metadata(
        str(m4a),
        tags={
            b"\xa9nam": "ALAC Song",
            b"\xa9ART": "ALAC Band",
            b"\xa9alb": "ALAC Album",
            b"trkn": (4, 10),
            b"disk": (2, 3),
        },
        cover=png,
    )
    tags = tagging.read_tags(str(m4a))
    assert tags["TIT2"] == "ALAC Song"
    assert tags["TPE1"] == "ALAC Band"
    assert tags["TALB"] == "ALAC Album"
    assert tags["TRCK"] == "4/10"
    assert tags["TPOS"] == "2/3"
    assert tagging.embedded_cover(str(m4a)) == png


def test_dsf_trailing_id3_and_ffprobe_free_probe(tmp_path, monkeypatch):
    """DSF reads trailing ID3 tags AND probes format via dsd_dop without ffprobe."""
    id3 = build_id3v23({"TIT2": "DSD Direct", "TPE1": "DSD Trio"})
    # Minimal valid DSF header: DSD (28B) + fmt (52B) + data (12B) + ID3
    meta_off = 28 + 52 + 12
    total_size = meta_off + len(id3)
    dsd_chunk = struct.pack("<4sQQQ", b"DSD ", 28, total_size, meta_off)
    fmt_chunk = struct.pack(
        "<4sQIIIIIIQII",
        b"fmt ", 52, 1, 0, 2, 2, 2822400, 1, 2822400, 4096, 0,
    )
    data_chunk = struct.pack("<4sQ", b"data", 12)
    p = tmp_path / "test.dsf"
    p.write_bytes(dsd_chunk + fmt_chunk + data_chunk + id3)

    tags = tagging.read_tags(str(p))
    assert tags["TIT2"] == "DSD Direct"
    assert tags["TPE1"] == "DSD Trio"

    # Must succeed even if ffprobe is completely unavailable
    monkeypatch.setattr(
        decoder, "ffprobe",
        lambda _p: (_ for _ in ()).throw(AssertionError("ffprobe must not run for DSF")),
    )
    fmt = library_db.fmt_from_probe(str(p))
    assert fmt.is_dsd is True
    assert fmt.dsd_rate == 2822400
    assert fmt.channels == 2


def test_no_mutagen_import_in_src():
    """Verify runtime package has zero references to GPL mutagen."""
    from pathlib import Path
    src_root = Path(__file__).resolve().parents[1] / "src" / "pure_player"
    for py in src_root.rglob("*.py"):
        txt = py.read_text(encoding="utf-8")
        assert "import mutagen" not in txt, py
        assert "from mutagen" not in txt, py
