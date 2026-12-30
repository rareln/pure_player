"""① CUE parsing: image / multi-file / UTF-8(BOM) / CP932 / INDEX math.

Uses the real measured encodings from AGENTS.md Step 0-①.
"""
from __future__ import annotations

from pure_player.core import cue_parser

IMG = (
    'REM GENRE Jazz\r\nPERFORMER "テスト作家"\r\n'
    'TITLE "統合テスト盤"\r\n'
    'FILE "image.wav" WAVE\r\n'
    "  TRACK 01 AUDIO\r\n    TITLE \"曲 一\"\r\n"
    '    INDEX 01 00:00:00\r\n'
    "  TRACK 02 AUDIO\r\n    TITLE \"第二の曲\"\r\n"
    '    INDEX 01 03:12:74\r\n'
)
CP932_BODY = (
    'PERFORMER "Boy"\r\nTITLE "American Pops"\r\n'
    'FILE "x.wav" WAVE\r\n  TRACK 01 AUDIO\r\n'
    '    TITLE "ルイジアナ・ママ"\r\n    INDEX 01 00:00:00\r\n'
)
MULTI = (
    'PERFORMER "MF Band"\r\nTITLE "Multi"\r\n'
    'FILE "01.a.wav" WAVE\r\n  TRACK 01 AUDIO\r\n'
    '    TITLE "A"\r\n    INDEX 01 00:00:00\r\n'
    'FILE "02.b.wav" WAVE\r\n  TRACK 02 AUDIO\r\n'
    '    TITLE "B"\r\n    INDEX 01 00:00:00\r\n'
)


def _write(tmp_path, name, data: bytes) -> str:
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


def test_image_bom(tmp_path):
    p = _write(tmp_path, "t.cue", b"\xef\xbb\xbf" + IMG.encode("utf-8"))
    s = cue_parser.parse_cue(p)
    assert s.performer == "テスト作家"
    assert s.title == "統合テスト盤"
    assert len(s.files) == 1
    assert s.files[0].name == "image.wav"
    trks = s.files[0].tracks
    assert [t.index01 for t in trks] == ["00:00:00", "03:12:74"]
    assert trks[1].title == "第二の曲"


def test_cp932_fallback(tmp_path):
    p = _write(tmp_path, "c.cue", CP932_BODY.encode("cp932"))
    s = cue_parser.parse_cue(p)
    assert s.files[0].tracks[0].title == "ルイジアナ・ママ"


def test_multi_file(tmp_path):
    p = _write(tmp_path, "m.cue", MULTI.encode("utf-8"))
    s = cue_parser.parse_cue(p)
    assert s.is_multifile
    assert [f.name for f in s.files] == ["01.a.wav", "02.b.wav"]
    assert all(f.tracks[0].file_index == i
               for i, f in enumerate(s.files))


def test_index_offset_samples():
    # 03:12:74 @44.1k: (3*60+12)*44100 + round(74/75*44100)
    got = cue_parser.CueTrack.offset_samples("03:12:74", 44100)
    assert got == 192 * 44100 + round(74 / 75 * 44100)
    assert cue_parser.CueTrack.offset_samples("00:00:00", 44100) == 0
    assert cue_parser.CueTrack.offset_samples("05:39:71", 44100) \
        == 339 * 44100 + 71 * 588


def test_file_case_insensitive_resolve(tmp_path):
    p = _write(tmp_path, "cue2.cue", IMG.encode("utf-8"))
    (tmp_path / "IMAGE.WAV").write_bytes(b"RIFF")
    s = cue_parser.parse_cue(p)
    hit = s.files[0].resolve(str(tmp_path))
    assert hit and hit.endswith("IMAGE.WAV")


def test_cp932_cue_smoke(tmp_path):
    """CP932-encoded CUE file decodes Japanese track titles accurately."""
    cue = (
        'PERFORMER "テスト楽団"\n'
        'TITLE "懐かしの名曲集 [Disc 2]"\n'
        'FILE "disc2.wav" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "夜明けのメロディ"\n'
        '    INDEX 01 00:00:00\n'
    )
    p = tmp_path / "disc2.cue"
    p.write_bytes(cue.encode("cp932"))
    (tmp_path / "disc2.wav").write_bytes(b"RIFF")
    s = cue_parser.parse_cue(str(p))
    assert s.files[0].tracks[0].title == "夜明けのメロディ"
