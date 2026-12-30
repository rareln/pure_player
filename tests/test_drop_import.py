"""round 54: external file/folder D&D core (expand / temp refs /
library match / Add-to-Library copy + relink)."""
from __future__ import annotations

import os
import shutil

import pytest

from pure_player.core import demo, drop_import, library_db


def _tagged_wav(path, secs=3.0, f=510.0, title="Hidden Track",
                artist="Tagged Artist", album="Import Album"):
    demo._write_wav(str(path), demo._sine(secs, f, 44100, 0.3),
                    44100, 16)
    from _tag_helpers import write_wav_id3
    write_wav_id3(str(path), tags={"TALB": album, "TPE1": artist, "TIT2": title})


def _cue_image_dir(base, name="CueBand", album="Cue Album"):
    d = base / name
    d.mkdir(parents=True)
    secs = [5.0, 5.0, 5.0]
    parts = [demo._sine(s, 300 + 50 * i, 44100, 0.4)
             for i, s in enumerate(secs)]
    img = parts[0]
    for p in parts[1:]:
        import numpy as np
        img = np.concatenate([img, p], axis=0)
    demo._write_wav(str(d / "img.wav"), img, 44100, 16)
    cue = ['PERFORMER "CueBand"', 'TITLE "Cue Album"',
           'FILE "img.wav" WAVE']
    off = 0.0
    for i, sec in enumerate(secs):
        mm, ss = divmod(int(off), 60)
        cue.append(f"  TRACK {i + 1:02d} AUDIO")
        cue.append(f'    TITLE "Song {i + 1}"')
        cue.append(f"    INDEX 01 {mm:02d}:{ss:02d}:00")
        off += sec
    (d / "disc.cue").write_text("\n".join(cue) + "\n",
                                encoding="utf-8")
    (d / "cover.jpg").write_bytes(b"\xff\xd8fakejpeg\xff\xd9")
    return d


# ---------- expand: folders, dedup, unsupported -------------------

def test_expand_folder_cue_dedup_round54(tmp_path):
    ext = tmp_path / "incoming"
    a = ext / "AlbumA"
    a.mkdir(parents=True)
    demo._write_wav(str(a / "image.wav"),
                    demo._sine(10.0, 400, 44100, 0.3), 44100, 16)
    cue = ('PERFORMER "Dedup Band"\nTITLE "One Image"\n'
           'FILE "image.wav" WAVE\n'
           '  TRACK 01 AUDIO\n    TITLE "First"\n'
           "    INDEX 01 00:00:00\n"
           '  TRACK 02 AUDIO\n    TITLE "Second"\n'
           "    INDEX 01 00:05:00\n")
    (a / "disc.cue").write_text(cue, encoding="utf-8")
    demo._write_wav(str(a / "extra.wav"),
                    demo._sine(2.0, 500, 44100, 0.3), 44100, 16)
    demo._write_wav(str(ext / "lonely.wav"),
                    demo._sine(2.0, 600, 44100, 0.3), 44100, 16)
    (ext / "readme.txt").write_text("no")

    units = drop_import.expand_paths(
        [str(ext), str(ext / "lonely.wav")])
    assert units, "units expected"
    kinds = {(u.kind, os.path.basename(u.cue_path)) for u in units}
    assert ("cue", "disc.cue") in kinds
    all_audio = [p for u in units for p in u.audio]
    img = str(a / "image.wav")
    # CUE is the authority: the image WAV appears exactly ONCE
    assert all_audio.count(img) == 1
    # unsupported extensions never enter
    assert not any(p.endswith(".txt") for p in all_audio)
    # the duplicate drop of lonely.wav collapses to one entry
    assert all_audio.count(str(ext / "lonely.wav")) == 1
    for u in units:
        if u.kind == "cue":
            assert u.audio == [img]


# ---------- temporary refs (unregistered) ------------------------

def test_temp_refs_from_tags_and_filenames_round54(tmp_path):
    p = tmp_path / "downloads" / "99.Visitor Song.wav"
    p.parent.mkdir()
    _tagged_wav(p)
    pool = drop_import.IdPool()
    units = drop_import.expand_paths([str(p)])
    refs = drop_import.temp_refs(units, pool)
    assert len(refs) == 1
    r = refs[0]
    assert r.is_unregistered is True
    assert r.title == "Hidden Track"
    assert r.performer == "Tagged Artist"
    assert r.album == "Import Album"
    assert r.track_id <= drop_import.IdPool.BASE
    assert r.album_id <= drop_import.IdPool.BASE
    assert r.duration == pytest.approx(3.0, abs=0.05)

    q = tmp_path / "plain" / "02.Solo Thing.wav"
    q.parent.mkdir()
    demo._write_wav(str(q), demo._sine(2.0, 500, 44100, 0.3),
                    44100, 16)
    refs2 = drop_import.temp_refs(
        drop_import.expand_paths([str(q)]), pool)
    assert len(refs2) == 1
    r2 = refs2[0]
    assert r2.is_unregistered is True
    assert r2.title == "Solo Thing"       # number prefix stripped
    assert r2.fmt.kind == "wav" and r2.fmt.rate == 44100
    # ids never collide with the positive DB space
    assert r2.track_id < 0 and r2.track_id != r.track_id


def test_temp_refs_cue_image_windows_round54(tmp_path):
    d = _cue_image_dir(tmp_path)
    units = drop_import.expand_paths([str(d)])
    assert len(units) == 1 and units[0].kind == "cue"
    pool = drop_import.IdPool()
    tokens: dict = {}
    refs = drop_import.temp_refs(units, pool, tokens=tokens)
    assert len(refs) == 3
    assert all(r.is_unregistered for r in refs)
    assert all(r.is_image == 1 for r in refs)
    assert refs[0].start_sample == 0
    assert refs[1].start_sample == 5 * 44100
    assert refs[1].end_sample == 10 * 44100
    assert refs[2].end_sample == 0        # to end
    assert {refs[0].album_id} == {r.album_id
                                  for r in refs}
    assert set(tokens) == {refs[0].album_id}
    assert refs[0].title == "Song 1"
    assert refs[0].album == "Cue Album"


# ---------- library DB matching ----------------------------------

def test_match_registered_round54(demo_db, demo_root):
    _root, music = demo_root
    cue = os.path.join(music, "Pure Demo Artist",
                       "Demo 統合アルバム", "demo.cue")
    m = demo_db.match_registered(cue)
    assert m is not None and len(m) == 3
    assert all(not r.is_unregistered for r in m)
    assert all(r.track_id > 0 and r.album_id > 0 for r in m)
    assert m[0].title.startswith("第一の夜")
    # the shared image file maps to the WHOLE album
    img = os.path.join(music, "Pure Demo Artist",
                       "Demo 統合アルバム", "demo_image.wav")
    m2 = demo_db.match_registered(img)
    assert m2 is not None and len(m2) == 3
    # a normalized variant of the same path still matches
    m3 = demo_db.match_registered(
        os.path.join(music, "Pure Demo Artist", ".",
                     "Demo 統合アルバム", "demo_image.wav"))
    assert m3 is not None and len(m3) == 3
    # standalone single file → exactly that row
    solo = os.path.join(music, "Pure Demo Solo", "Live Takes",
                        "01.take1.wav")
    m4 = demo_db.match_registered(solo)
    assert m4 is not None and len(m4) == 1
    assert m4[0].album == "Live Takes"
    # unknown → None (caller builds a temp ref)
    assert demo_db.match_registered(
        "/somewhere/brand/new.wav") is None
    # multi-file CUE → its 4 tracks
    mcue = os.path.join(music, "Pure Demo Quartet",
                        "Multi File Album", "album.cue")
    m5 = demo_db.match_registered(mcue)
    assert m5 is not None and len(m5) == 4
    assert all(r.is_image == 0 for r in m5)


def test_build_refs_mixes_registered_and_temp(demo_db,
                                              demo_root,
                                              tmp_path):
    _root, music = demo_root
    reg_cue = os.path.join(music, "Pure Demo Artist",
                           "Demo 統合アルバム", "demo.cue")
    ext = tmp_path / "incoming"
    ext.mkdir()
    p = ext / "new.wav"
    demo._write_wav(str(p), demo._sine(1.0, 700, 44100, 0.3),
                    44100, 16)
    pool = drop_import.IdPool()
    units = drop_import.expand_paths([reg_cue, str(p)])
    refs, n_reg, tokens = drop_import.build_refs(
        demo_db, units, pool)
    assert len(refs) == 4               # 3 canonical + 1 temp
    assert n_reg == 3
    assert sum(1 for r in refs if r.is_unregistered) == 1
    assert len(tokens) == 1             # one temp unit token
    assert refs[0].track_id > 0


# ---------- Add to Library: copy + scan + relink -----------------

def test_copy_units_creates_artist_album_tree_round54(
        demo_root):
    _root, music = demo_root
    ext = os.path.join(_root, "downloads", "Deep Cuts")
    os.makedirs(ext, exist_ok=True)
    _tagged_wav(os.path.join(ext, "01.insider.wav"),
                title="Insider", artist="Movers Row",
                album="Moved Album")
    units = drop_import.expand_paths([ext])
    moved, mapped = drop_import.copy_units(units, music)
    dst = os.path.join(music, "Movers Row", "Moved Album",
                       "01.insider.wav")
    assert os.path.isfile(dst)
    assert (os.path.join(ext, "01.insider.wav"), dst) in mapped
    assert moved[0].audio == [dst]
    # the ORIGINAL remains (copy, not move)
    assert os.path.isfile(os.path.join(ext, "01.insider.wav"))
    # inside-units are returned unchanged, nothing copied again
    again, mapped2 = drop_import.copy_units(moved, music)
    assert again[0].audio == [dst]
    assert mapped2 == []


def test_copy_cue_unit_with_cover_and_rename_round54(tmp_path):
    music = tmp_path / "music"
    (music / "X" / "Y").mkdir(parents=True)
    d = _cue_image_dir(tmp_path / "ext")
    # a DIFFERENT file already owns the plain target name
    pre = music / "CueBand" / "Cue Album"
    pre.mkdir(parents=True)
    (pre / "img.wav").write_bytes(b"different" * 10000)
    units = drop_import.expand_paths([str(d)])
    moved, mapped = drop_import.copy_units(units, str(music))
    u = moved[0]
    assert u.kind == "cue"
    dst_img = u.audio[0]
    assert dst_img != str(d / "img.wav")
    assert os.path.basename(dst_img) != "img.wav"  # renamed
    assert os.path.isfile(u.cue_path)
    assert os.path.isfile(os.path.join(
        os.path.dirname(u.cue_path), "cover.jpg"))
    from pure_player.core import cue_parser
    sheet = cue_parser.parse_cue(u.cue_path)
    assert sheet.files[0].name == os.path.basename(dst_img)


def test_unit_names_unknown_fallback_round54(tmp_path):
    p = tmp_path / "d" / "loose.wav"
    p.parent.mkdir()
    demo._write_wav(str(p), demo._sine(0.5, 400, 44100, 0.3),
                    44100, 16)
    u = drop_import.expand_paths([str(p)])[0]
    a, al = drop_import.unit_names(u)
    assert a == "Unknown Artist" and al == "Unknown Album"
    safe = drop_import._safe('a/b:*?<>|c', "X")
    assert safe == "a_b" + "_" * 6 + "c"
    assert drop_import._safe("   ", "Unknown Album") == \
        "Unknown Album"


def test_relink_after_scan_round54(demo_root):
    from pathlib import Path
    root, music = demo_root
    db = library_db.LibraryDB(os.path.join(root, "lib2.db"))
    db.scan(music)
    d = _cue_image_dir(Path(root) / "ext")
    units = drop_import.expand_paths([str(d)])
    pool = drop_import.IdPool()
    queue = drop_import.temp_refs(units, pool)
    assert all(r.is_unregistered for r in queue)
    _moved, mapped = drop_import.copy_units(units, music)
    mp = dict(mapped)
    for r in queue:
        r.file_path = mp.get(r.file_path, r.file_path)
    db.scan(music)                     # indexes the new album
    relinked = drop_import.relink_queue(db, queue)
    assert len(relinked) == len(queue)
    assert all(not r.is_unregistered for r in relinked)
    assert all(r.track_id > 0 for r in relinked)
    # the canonical CUE windows survive
    assert relinked[1].start_sample == 5 * 44100
    assert relinked[0].title == "Song 1"
    # an unrescanable temp item stays as-is (still playable)
    gone_dir = os.path.join(root, "ext2")
    os.makedirs(gone_dir, exist_ok=True)
    gp = os.path.join(gone_dir, "gone.wav")
    demo._write_wav(gp, demo._sine(0.5, 400, 44100, 0.3),
                    44100, 16)
    keep = drop_import.temp_refs([drop_import.DropUnit(
        kind="set", directory=gone_dir, audio=[gp])],
        drop_import.IdPool())
    os.remove(gp)
    assert drop_import.relink_queue(db, keep) == keep


# ---------- round 54 hotfix: unregistered local FLAC/MP3 playback --

def test_round54_build_cmd_gates_http_options():
    """-reconnect/-user_agent/-headers are HTTP-protocol options:
    ffmpeg aborts a LOCAL file input with "Option reconnect not
    found" (exit 8, zero bytes) — measured cause of silent no-play
    for unregistered FLAC drops.  Radio (http) keeps them."""
    from pure_player.core import decoder

    local = decoder.build_cmd("/music/x.flac", 0.0)
    assert "-reconnect" not in local
    assert "-user_agent" not in local
    assert "-headers" not in local
    # exact tail (measured build_cmd): … -f f64le -
    assert local[-3:] == ["-f", "f64le", "-"]
    assert local.count("-f") == 1
    assert "-i" in local and "/music/x.flac" in local
    http = decoder.build_cmd("http://host/stream", 12.5)
    assert "-reconnect" in http
    assert "-headers" in http
    assert "-ss" in http and "12.500" in http
    # seek zero must NOT emit -ss (local files decode from head)
    assert "-ss" not in decoder.build_cmd("http://h/s", 0.0)


@pytest.mark.skipif(shutil.which("ffmpeg") is None,
                    reason="needs ffmpeg")
def test_round54_unregistered_flac_plays_round54(qapp,
                                                 demo_settings,
                                                 tmp_path):
    """End-to-end: an unregistered FLAC drop becomes a temp ref
    (probe kind=flac) and PLAYER plays it through the ffmpeg decode
    path with position advancing (was silently ending at once)."""
    import subprocess

    from pure_player.core.dsp_eq import EQState
    from pure_player.core.player import Player

    ext = tmp_path / "incoming"
    ext.mkdir()
    fl = ext / "05.Unregistered Song.flac"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=3:sample_rate=44100",
         str(fl)], check=True)
    refs = drop_import.temp_refs(drop_import.expand_paths(
        [str(fl)]), drop_import.IdPool())
    assert len(refs) == 1
    ref = refs[0]
    assert ref.is_unregistered and ref.fmt.kind == "flac"
    assert ref.title == "Unregistered Song"
    p = Player(demo_settings, EQState())
    p.set_mode("null")
    p.set_queue(list(refs), 0)
    p.play()
    try:
        import time

        t0 = time.time()
        while time.time() - t0 < 8 and p.pos_sec < 0.5:
            qapp.processEvents()
            time.sleep(0.05)
        # chunks land in 0.5 s units — first advance == 0.5
        assert p.pos_sec >= 0.5
    finally:
        p.stop()
