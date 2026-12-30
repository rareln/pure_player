"""Batch-3 regression tests: scan/DB integrity, settings resilience,
tag/cover support, and the drop-import copy / relink rules.

Every measured bug from the batch-3 audit (AGENTS.md log) gets a
deterministic test here: FLAC-folder leaves, obsolete-album removal,
cover-aware fingerprints, CUE FILE-count pairing, per-disc
added_ts, playlist clamp / corrupt-JSON rows / URL-safe m3u8, the
new query helpers, XDG / atomic-save / corrupt-JSON settings,
tag text BOM rule, RIFF LIST alignment, FLAC/M4A tags + embedded
covers, and the drop-import identity rules.
"""
from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import time

import pytest

from pure_player.core import demo, drop_import, library_db, tagging
from pure_player.core import settings as st_mod

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg/ffprobe not installed")


def _flac(path: str, secs: float = 0.4) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={secs}",
         "-c:a", "flac", path],
        check=True, capture_output=True)


def _write_cover(path: str) -> None:
    from PySide6.QtGui import QColor, QImage
    img = QImage(48, 48, QImage.Format.Format_RGB32)
    img.fill(QColor("#D4A359"))
    img.save(path, "JPG", 90)


# ------------------------------------------------------------------
# Group 1 — scan / DB integrity
# ------------------------------------------------------------------

@needs_ffmpeg
def test_batch3_flac_folder_is_indexed(tmp_path):
    """Leaf detection and standalone indexing must cover ALL
    supported audio, not just .wav (the old .wav-only leaf test
    left FLAC folders invisible: Add-to-Library copies never came
    back registered)."""
    music = str(tmp_path / "Music")
    d = os.path.join(music, "FL Test", "Plain FLAC")
    os.makedirs(d)
    _flac(os.path.join(d, "01.one.flac"))
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    st = db.scan(music)
    assert st.albums == 1 and st.tracks == 1
    al = db.albums()[0]
    assert al["artist"] == "FL Test"
    rows = db.tracks_by_file(os.path.join(d, "01.one.flac"))
    assert len(rows) == 1 and rows[0]["kind"] == "flac"
    refs = db.match_registered(os.path.join(d, "01.one.flac"))
    assert refs and refs[0].track_id > 0


def test_batch3_obsolete_album_removed(tmp_path):
    """An album whose audio files were deleted (directory kept) MUST
    disappear on the next scan — the old `if os.path.isdir(gone):
    continue` guard kept such stale albums forever."""
    root = str(tmp_path)
    music = demo.build_demo_dir(root)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    before = db.count_albums()
    live = os.path.join(music, "Pure Demo Solo", "Live Takes")
    for f in os.listdir(live):
        os.remove(os.path.join(live, f))
    assert os.path.isdir(live)          # the dir itself STILL EXISTS
    st = db.scan(music)
    assert st.removed >= 1
    assert db.count_albums() == before - 1
    for r in db.albums():
        assert r["dir"] != live


def test_batch3_cover_change_reindexes(tmp_path):
    """Adding a cover.jpg changes the fingerprint → the album is
    re-indexed and gains its jacket. The old audio-only fingerprint
    SKIPPED the directory, so the jacket stayed missing forever."""
    root = str(tmp_path)
    music = demo.build_demo_dir(root)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    mf = [a for a in db.albums() if a["title"] == "Multi File Album"][0]
    assert (mf["cover_path"] or "") == ""
    _write_cover(os.path.join(mf["dir"], "cover.jpg"))
    db.scan(music)
    mf2 = [a for a in db.albums() if a["title"] == "Multi File Album"][0]
    assert mf2["cover_path"].endswith("cover.jpg")


def test_batch3_ghost_cue_pairs_by_file_count(tmp_path):
    """Multi-file CUE whose FILE names match no file on disk must be
    paired FILE-directive ↔ on-disk file by order. The old fallback
    condition compared the FILE count against the TRACK count of the
    FIRST FILE — this exact shape (2 FILEs, 1 track each, 2 WAVs)
    was refused and the album silently vanished."""
    music = str(tmp_path / "Music")
    d = os.path.join(music, "Ghost Test", "Ghost CUE")
    os.makedirs(d)
    for i, name in enumerate(("01.real.wav", "02.other.wav")):
        demo._write_wav(os.path.join(d, name),
                        demo._sine(1.0, 400.0 + 50 * i, 44100, 0.3),
                        44100, 16)
    cue = ['PERFORMER "Ghost Test"', 'TITLE "Ghost CUE"',
           'FILE "ghostA.wav" WAVE', "  TRACK 01 AUDIO",
           '    TITLE "G One"', "    INDEX 01 00:00:00",
           'FILE "ghostB.wav" WAVE', "  TRACK 02 AUDIO",
           '    TITLE "G Two"', "    INDEX 01 00:00:00"]
    with open(os.path.join(d, "album.cue"), "w",
              encoding="utf-8") as fh:
        fh.write("\n".join(cue) + "\n")
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    assert db.count_albums() == 1
    al = db.albums()[0]
    rows = db.album_tracks(al["id"])
    assert [r["title"] for r in rows] == ["G One", "G Two"]
    paths = {r["file_path"] for r in rows}
    assert paths == {os.path.join(d, "01.real.wav"),
                     os.path.join(d, "02.other.wav")}


def test_batch3_added_ts_is_per_album(tmp_path):
    """Multi-disc folder: each album's added_ts must come from ITS
    OWN referenced files — not from every WAV in the directory (the
    old max-of-all made the old disc "recently added")."""
    music = str(tmp_path / "Music")
    d = os.path.join(music, "Box Test", "Box Set")
    os.makedirs(d)
    for name in ("d1.wav", "d2.wav"):
        demo._write_wav(os.path.join(d, name),
                        demo._sine(1.0, 440.0, 44100, 0.3),
                        44100, 16)
    now = time.time()
    os.utime(os.path.join(d, "d1.wav"), (now - 200, now - 200))
    os.utime(os.path.join(d, "d2.wav"), (now - 9000, now - 9000))
    for cn, wn, tn in (("disc1.cue", "d1.wav", "Disc One"),
                       ("disc2.cue", "d2.wav", "Disc Two")):
        with open(os.path.join(d, cn), "w", encoding="utf-8") as fh:
            fh.write(f'PERFORMER "Box Test"\nTITLE "{tn}"\n'
                     f'FILE "{wn}" WAVE\n  TRACK 01 AUDIO\n'
                     '    TITLE "T One"\n    INDEX 01 00:00:00\n')
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    byt = {a["title"]: a for a in db.albums()}
    assert now - 201 <= byt["Disc One"]["added_ts"] <= now - 199
    assert now - 9001 <= byt["Disc Two"]["added_ts"] <= now - 8999


def test_batch3_query_helpers(demo_db):
    """New bulk helpers: artist_tracks (ONE query for the Artists
    ALL card), clear_playlist (one DELETE), album_by_id (indexed
    single row in the exact albums() shape)."""
    rows = demo_db.artist_tracks("Pure Demo Quartet")
    assert len(rows) == 4
    assert {r["album"] for r in rows} == {"Multi File Album"}
    assert demo_db.artist_tracks("Nope Nobody") == []

    al = [a for a in demo_db.albums()
          if a["title"] == "Multi File Album"][0]
    one = demo_db.album_by_id(al["id"])
    assert one is not None
    assert one["ntracks"] == al["ntracks"]
    assert one["title"] == "Multi File Album"
    assert demo_db.album_by_id(99999) is None

    pid = demo_db.create_playlist("clearme")
    items = [{"title": r["title"], "file_path": r["file_path"]}
             for r in demo_db.album_tracks(al["id"])]
    demo_db.add_items(pid, items)
    assert len(demo_db.playlist_items(pid)) == 4
    demo_db.clear_playlist(pid)
    assert demo_db.playlist_items(pid) == []


def test_batch3_add_items_index_clamp(demo_db):
    """A stale UI row index (at beyond the end / negative) must
    clamp to the real range instead of producing ords that make the
    item invisible in playlist_items ordering."""
    pid = demo_db.create_playlist("clamp")
    demo_db.add_items(pid, [{"t": i} for i in range(3)])
    demo_db.add_items(pid, [{"t": "tail"}], at=999)
    items = demo_db.playlist_items(pid)
    assert [i["t"] for i in items] == [0, 1, 2, "tail"]
    demo_db.add_items(pid, [{"t": "head"}], at=-7)
    items = demo_db.playlist_items(pid)
    assert items[0]["t"] == "head"
    assert len(items) == 5


def test_batch3_playlist_corrupt_rows_skipped(demo_db):
    """A non-JSON / non-dict stored row must be SKIPPED by
    playlist_items — not crash the page load (ValueError used to
    propagate through load(), leaving the WHOLE playlist empty)."""
    pid = demo_db.create_playlist("badrows")
    demo_db.add_items(pid, [{"title": "good"}])
    demo_db.db.execute(
        "INSERT INTO playlist_items(playlist_id,ord,item_json)"
        " VALUES(?,?,?)", (pid, 1, "NOT JSON {{{"))
    demo_db.db.execute(
        "INSERT INTO playlist_items(playlist_id,ord,item_json)"
        " VALUES(?,?,?)", (pid, 2, json.dumps([1, 2, 3])))
    demo_db.db.commit()
    items = demo_db.playlist_items(pid)
    assert items == [{"title": "good"}]


def test_batch3_m3u8_keeps_url_paths(tmp_path, demo_db):
    """Remote / pseudo paths (http://…, cd:…) must be exported
    VERBATIM — os.path.abspath corrupted them into
    '<cwd>/http:/…' entries."""
    pid = demo_db.create_playlist("urlmix")
    demo_db.add_items(pid, [
        {"title": "Remote", "performer": "X", "duration": 12.4,
         "file_path": "http://192.0.2.5:8765/disc/t01.wav"},
        {"title": "Cdda", "duration": 3.0,
         "file_path": "cd:local:/dev/sr0/abc/t02.wav"},
    ])
    out = str(tmp_path / "mix.m3u8")
    n = demo_db.export_playlist_m3u8(pid, out)
    assert n == 2
    body = open(out, encoding="utf-8").read()
    assert "http://192.0.2.5:8765/disc/t01.wav" in body
    assert "cd:local:/dev/sr0/abc/t02.wav" in body
    # no abspath corruption anywhere
    assert "http:/" not in body.replace("http://", "")


# ------------------------------------------------------------------
# Group 2 — settings resilience
# ------------------------------------------------------------------

def test_batch3_xdg_empty_falls_back(tmp_path, monkeypatch):
    """XDG_CONFIG_HOME must never resolve to "" (cwd-relative
    files); a "~" inside any supplied value is expanded."""
    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    d = st_mod._xdg_dir("XDG_CONFIG_HOME", "~/.config")
    assert d == os.path.join(os.path.expanduser("~"), ".config")
    monkeypatch.setenv("XDG_CONFIG_HOME", "~/xdg-alt")
    assert st_mod._xdg_dir("XDG_CONFIG_HOME", "~/.config") == \
        os.path.join(os.path.expanduser("~"), "xdg-alt")


def test_batch3_settings_expanduser_and_corrupt_json(tmp_path,
                                                     monkeypatch):
    """`~/…` paths expand (no literal ~ dir under cwd), and a
    non-dict JSON file falls back to defaults instead of raising
    TypeError on .update."""
    monkeypatch.setenv("HOME", str(tmp_path))
    s = st_mod.Settings("~/cfg/set.json")
    assert s.path == str(tmp_path / "cfg" / "set.json")
    assert not os.path.isdir(os.path.join(os.getcwd(), "~"))
    s.set("volume", 0.42)
    assert os.path.isfile(s.path)

    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2, 3]", encoding="utf-8")
    s2 = st_mod.Settings(str(bad))
    assert s2.data == dict(st_mod._DEFAULTS)
    bad2 = tmp_path / "bad2.json"
    bad2.write_text('"a string"', encoding="utf-8")
    assert st_mod.Settings(str(bad2)).get("scale") == "100"
    assert st_mod.Settings(str(bad2)).get("bold_ui") is False


def test_batch3_settings_atomic_save(tmp_path):
    """save() = temp file in the SAME dir + fsync + os.replace: a
    stale .tmp is never left behind, and rewrites stay complete."""
    p = tmp_path / "cfg" / "settings.json"
    s = st_mod.Settings(str(p))
    s.set("volume", 0.25)
    assert [f for f in os.listdir(p.parent)
            if f.endswith(".tmp")] == []
    assert json.loads(p.read_text(encoding="utf-8"))["volume"] == 0.25
    s.set("volume", 0.60)
    assert json.loads(p.read_text(encoding="utf-8"))["volume"] == 0.60


def test_batch3_librarydb_expanduser(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    db = library_db.LibraryDB("~/dbtest/x.db")
    assert db.path == str(tmp_path / "dbtest" / "x.db")
    assert os.path.isfile(db.path)
    db.close()


# ------------------------------------------------------------------
# Group 2 — tag text / RIFF / FLAC / M4A
# ------------------------------------------------------------------

def test_batch3_tag_text_bom_rule():
    """UTF-16 ONLY with an explicit BOM; otherwise the measured CUE
    chain utf-8 → CP932 → latin-1. The old unconditional
    utf-16-first turned CP932/Latin-1 bytes that merely happen to
    pair as UTF-16 into mojibake."""
    ja = "ルイジアナ・ママ"
    assert tagging.decode_id3_text(ja.encode("utf-16")) == ja
    assert tagging.decode_id3_text(
        b"\xff\xfe" + ja.encode("utf-16-le")) == ja
    assert tagging.decode_id3_text(ja.encode("utf-8")) == ja
    assert tagging.decode_id3_text(ja.encode("cp932")) == ja
    assert tagging.decode_id3_text(b"Pure Test") == "Pure Test"
    assert tagging.decode_id3_text(b"caf\xe9") == "caf\u00e9"


def test_batch3_riff_info_after_foreign_list(tmp_path):
    """A non-INFO LIST chunk before INFO must not shift the parse:
    a LIST's size INCLUDES its 4-byte list type, which the old code
    had ALREADY consumed when it seeked size+1 — every following
    chunk header was misread by 4 bytes and the INFO chunk lost."""
    p = str(tmp_path / "t.wav")
    adtl = b"ADTL" + b"\x00" * 12
    info_body = (b"INAM" + (6).to_bytes(4, "little") + b"Title\x00"
                 + b"IART" + (5).to_bytes(4, "little") + b"Band\x00")
    info = b"INFO" + info_body
    fmt = (b"fmt " + (16).to_bytes(4, "little") +
           b"\x01\x00\x02\x00" + (44100).to_bytes(4, "little") +
           (176400).to_bytes(4, "little") + b"\x04\x00\x10\x00")
    chunks = (b"LIST" + (len(adtl)).to_bytes(4, "little") + adtl +
              fmt +
              b"LIST" + (len(info)).to_bytes(4, "little") + info)
    data = b"data" + (0).to_bytes(4, "little")
    riff = (b"RIFF" +
            (4 + len(chunks) + len(data)).to_bytes(4, "little") +
            b"WAVE" + chunks + data)
    with open(p, "wb") as fh:
        fh.write(riff)
    tags = tagging.riff_info(p)
    assert tags.get("INAM") == "Title"
    assert tags.get("IART") == "Band"
    assert tagging.read_tags(p)["TIT2"] == "Title"


def test_batch3_riff_info_garbage_no_raise(tmp_path):
    """A 0xFFFFFFFF / garbage chunk size must degrade to 'no tags'
    (struct.error used to escape through the bare except-OSError)."""
    p = str(tmp_path / "garbage.wav")
    with open(p, "wb") as fh:
        fh.write(b"RIFF\x00\x00\x00\x00WAVE")
        fh.write(b"LIST" + (0xFFFFFFFF).to_bytes(4, "little"))
        fh.write(b"XXXXjunkjunkjunkjunk")
    assert isinstance(tagging.riff_info(p), dict)


@needs_ffmpeg
def test_batch3_flac_vorbis_tags_and_picture(tmp_path):
    """FLAC must be fully supported: Vorbis comment keys normalize
    to the TIT2/TPE1/… keys every caller uses, and the FLAC picture
    block must come out of embedded_cover (both were missing — FLAC
    albums showed Unknown Artist + placeholder jackets)."""
    from _tag_helpers import write_flac_metadata
    flac = str(tmp_path / "a.flac")
    cover = str(tmp_path / "c.jpg")
    _write_cover(cover)
    _flac(flac)
    with open(cover, "rb") as fh:
        jpeg = fh.read()
    write_flac_metadata(
        flac,
        tags={"title": "FLAC Title", "artist": "FLAC Band"},
        picture=jpeg,
        picture_type=3,
    )
    tags = tagging.read_tags(flac)
    assert tags.get("TIT2") == "FLAC Title"
    assert tags.get("TPE1") == "FLAC Band"
    data = tagging.embedded_cover(flac)
    assert data[:2] == b"\xff\xd8"
    assert len(data) == os.path.getsize(cover)


@needs_ffmpeg
def test_batch3_m4a_atoms_and_cover(tmp_path):
    """MP4/M4A ©nam/©ART atoms normalize to the same keys, and the
    covr atom (RAW bytes, not an APIC object) yields the embedded
    cover."""
    from _tag_helpers import write_m4a_metadata
    m4a = str(tmp_path / "a.m4a")
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi",
         "-i", "sine=frequency=300:duration=0.4",
         "-c:a", "aac", m4a],
        check=True, capture_output=True)
    cover = str(tmp_path / "c.jpg")
    _write_cover(cover)
    with open(cover, "rb") as fh:
        jpeg = fh.read()
    write_m4a_metadata(
        m4a,
        tags={b"\xa9nam": "M4A Title", b"\xa9ART": "M4A Band"},
        cover=jpeg,
    )
    tags = tagging.read_tags(m4a)
    assert tags.get("TIT2") == "M4A Title"
    assert tags.get("TPE1") == "M4A Band"
    assert tagging.embedded_cover(m4a) == jpeg


# ------------------------------------------------------------------
# Group 3 — drop-import expansion / copy / relink
# ------------------------------------------------------------------

def test_batch3_ghost_cue_unit_keeps_resolved_pairs(tmp_path):
    """A dropped ghost-named CUE unit must expand (same fixed
    pairing rule) AND keep the (CueFile, path) pairs — the plain
    audio list loses the written FILE names, which is what a copied
    .cue has to be re-pointed at."""
    d = str(tmp_path / "in")
    os.makedirs(d)
    for i, name in enumerate(("01.real.wav", "02.other.wav")):
        demo._write_wav(os.path.join(d, name),
                        demo._sine(1.0, 400.0 + 50 * i, 44100, 0.3),
                        44100, 16)
    with open(os.path.join(d, "album.cue"), "w",
              encoding="utf-8") as fh:
        fh.write('PERFORMER "Ghost Test"\nTITLE "Ghost CUE"\n'
                 'FILE "ghostA.wav" WAVE\n  TRACK 01 AUDIO\n'
                 '    TITLE "G One"\n    INDEX 01 00:00:00\n'
                 'FILE "ghostB.wav" WAVE\n  TRACK 02 AUDIO\n'
                 '    TITLE "G Two"\n    INDEX 01 00:00:00\n')
    units = drop_import.expand_paths([d])
    assert len(units) == 1 and units[0].kind == "cue"
    u = units[0]
    assert len(u.resolved) == 2
    assert [cf.name for cf, _ in u.resolved] == ["ghostA.wav",
                                                 "ghostB.wav"]
    assert [os.path.basename(p) for _, p in u.resolved] == \
        ["01.real.wav", "02.other.wav"]


def test_batch3_image_cue_temp_refs_per_track_duration(tmp_path):
    """TEMP refs of an image CUE: every FormatInfo must be its OWN
    copy — the old shared mutable instance made all earlier tracks
    display the LAST window's duration."""
    d = str(tmp_path / "in")
    os.makedirs(d)
    demo._write_wav(os.path.join(d, "img.wav"),
                    demo._sine(10.0, 440.0, 44100, 0.4), 44100, 16)
    cue = ['PERFORMER "X"', 'TITLE "Img"', 'FILE "img.wav" WAVE']
    for i, off in enumerate((0, 2, 5)):
        cue.append(f"  TRACK {i + 1:02d} AUDIO")
        cue.append(f'    TITLE "T{i + 1}"')
        mm, ss = divmod(off, 60)
        cue.append(f"    INDEX 01 {mm:02d}:{ss:02d}:00")
    with open(os.path.join(d, "a.cue"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(cue) + "\n")
    db = library_db.LibraryDB(str(tmp_path / "empty.db"))
    units = drop_import.expand_paths([d])
    refs, reg, tokens = drop_import.build_refs(db, units,
                                              drop_import.IdPool())
    assert reg == 0 and len(refs) == 3
    durs = [r.duration for r in refs]
    assert durs == pytest.approx([2.0, 3.0, 5.0], abs=0.05)
    assert [r.fmt.duration for r in refs] == pytest.approx(
        durs, abs=0.05)
    assert refs[0].fmt is not refs[1].fmt
    assert refs[2].end_sample == 0            # open end stays open


def test_batch3_pool_tokens_unique_within_one_session():
    """Two units in ONE session (one shared pool) must not collide —
    the persistent pool in MainWindow makes this the production path;
    the old per-drop pool could reuse tokens across drops."""
    pool = drop_import.IdPool()
    t1, t2 = pool.album(), pool.album()
    assert t1 != t2 and t1 < drop_import.IdPool.BASE + 1
    assert pool.track() not in (t1, t2)


def test_batch3_cue_never_clobbers_existing_cue(tmp_path):
    """When an audio member had to be renamed, the copied .cue is
    ALWAYS a fresh unique file: the old same-content shortcut reused
    an EXISTING same-named .cue in the target folder and then
    PATCHED THAT other album's cue in place (measured corruption)."""
    src = str(tmp_path / "in")
    os.makedirs(src)
    demo._write_wav(os.path.join(src, "a.wav"),
                    demo._sine(1.0, 440.0, 44100, 0.3), 44100, 16)
    cue_text = ('PERFORMER "X"\nTITLE "Y"\nFILE "a.wav" WAVE\n'
                "  TRACK 01 AUDIO\n    TITLE \"T\"\n"
                "    INDEX 01 00:00:00\n")
    with open(os.path.join(src, "album.cue"), "w",
              encoding="utf-8") as fh:
        fh.write(cue_text)

    music = str(tmp_path / "Music")
    dest = os.path.join(music, "X", "Y")
    os.makedirs(dest)
    # an UNRELATED album with identical cue text (would be "reused")
    # but a DIFFERENT same-named audio (forces the rename)
    with open(os.path.join(dest, "album.cue"), "w",
              encoding="utf-8") as fh:
        fh.write(cue_text)
    demo._write_wav(os.path.join(dest, "a.wav"),
                    demo._sine(1.0, 880.0, 44100, 0.3), 44100, 16)

    units = drop_import.expand_paths([src])
    new_units, mapped = drop_import.copy_units(units, music)
    assert len(new_units) == 1
    nu = new_units[0]
    assert nu.cue_path != os.path.join(dest, "album.cue")
    assert os.path.basename(nu.cue_path) == "album (2).cue"
    # the pre-existing cue is NOT touched
    assert open(os.path.join(dest, "album.cue"),
                encoding="utf-8").read() == cue_text
    # the fresh copy is re-pointed at the renamed audio
    new_text = open(nu.cue_path, encoding="utf-8").read()
    assert 'FILE "a (2).wav"' in new_text
    assert [os.path.basename(p) for p in nu.audio] == ["a (2).wav"]
    # resolved pairs travel with the new unit (cf.name preserved)
    assert [(cf.name, os.path.basename(p))
            for cf, p in nu.resolved] == [("a.wav", "a (2).wav")]
    assert (os.path.join(src, "album.cue"), nu.cue_path) in mapped


def test_batch3_same_is_full_content(tmp_path):
    """_same = samefile or byte-for-byte equal. The old 64 KiB
    prefix test called two WAVs of one concert 'the same' (shared
    header!) and silently dropped the real copy."""
    a, b = str(tmp_path / "a.wav"), str(tmp_path / "b.wav")
    head = os.urandom(70000)
    with open(a, "wb") as fh:
        fh.write(head)
    with open(b, "wb") as fh:
        fh.write(head[:-1] + b"\x01")
    assert not drop_import._same(a, b)
    with open(b, "wb") as fh:
        fh.write(head)
    assert drop_import._same(a, b)


def test_batch3_safe_component_byte_limit():
    """A long Japanese album name is legal characters but exceeds
    the 255-BYTE filesystem component limit — _safe must truncate
    at the UTF-8 byte limit, not at 100 chars."""
    ja = "アルバム名" * 40                      # 120 chars > 250 B
    n = drop_import._safe(ja, "Unknown Album")
    assert n and len(n.encode("utf-8")) <= 250
    assert os.path.join("/", n)           # usable as a component
    assert drop_import._safe("", "Unknown Album") == "Unknown Album"


def test_batch3_copy_rollback_leaves_nothing(tmp_path,
                                             monkeypatch):
    """A mid-copy failure must roll the WHOLE unit back (no half
    copied album), including the atomic temp files."""
    src = str(tmp_path / "in")
    os.makedirs(src)
    for name in ("a.wav", "b.wav"):
        demo._write_wav(os.path.join(src, name),
                        demo._sine(0.6, 440.0, 44100, 0.3),
                        44100, 16)
    music = str(tmp_path / "Music")
    calls = []
    real = drop_import._copy_to

    def _boom(s, d, created):
        calls.append(d)
        if len(calls) == 2:
            raise OSError("disk full (simulated)")
        return real(s, d, created)

    monkeypatch.setattr(drop_import, "_copy_to", _boom)
    units = [drop_import.DropUnit(kind="set", directory=src,
                                  audio=[os.path.join(src, "a.wav"),
                                         os.path.join(src, "b.wav")])]
    with pytest.raises(OSError):
        drop_import.copy_units(units, music)
    dest = os.path.join(music, "Unknown Artist", "Unknown Album")
    left = []
    if os.path.isdir(dest):
        left = os.listdir(dest)
    assert left == []


def test_batch3_relink_exact_triple_1to1(tmp_path):
    """Relink swaps each temporary item ONLY to the indexed row with
    the identical (path, start, end) triple. The old block-length
    shortcut replaced a 3-item run wholesale when only a subset had
    survived edits — titles landed on the wrong sample windows."""
    root = str(tmp_path)
    music = demo.build_demo_dir(root)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    al = [a for a in db.albums() if a["title"] == "Demo 統合アルバム"][0]
    canon = [library_db.row_to_ref(r)
             for r in db.album_tracks(al["id"])]
    assert len(canon) == 3
    temp = []
    for i, r in enumerate(canon):
        t = dataclasses.replace(
            r, track_id=-(10 ** 15) - i - 1, album_id=-(10 ** 15),
            is_unregistered=True)
        if i == 1:
            # one item edited: its window no longer matches anything
            t = dataclasses.replace(t, end_sample=r.end_sample - 37)
        temp.append(t)
    out = drop_import.relink_queue(db, temp)
    assert out[0].track_id > 0 and not out[0].is_unregistered
    assert out[2].track_id > 0 and not out[2].is_unregistered
    assert out[0].title == canon[0].title
    assert out[2].title == canon[2].title
    assert out[1].is_unregistered and out[1].end_sample == \
        canon[1].end_sample - 37
