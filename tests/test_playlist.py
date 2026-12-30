"""③ Playlist CRUD, positional insert, move (D&D backend)."""
from __future__ import annotations

from pure_player.core import library_db


def _items(db, n=2):
    out = []
    for row in db.db.execute(
            "SELECT id FROM tracks ORDER BY id LIMIT ?",
            (n,)):
        out.append(library_db.row_to_ref(
            db.track_row(row["id"])).ref_json())
    return out


def test_crud(demo_db):
    db = demo_db
    pid = db.create_playlist("Night")
    assert [p["name"] for p in db.list_playlists()] == ["Night"]
    db.rename_playlist(pid, "Night Two")
    assert db.list_playlists()[0]["name"] == "Night Two"
    db.add_items(pid, _items(db, 3))
    assert len(db.playlist_items(pid)) == 3
    db.remove_item(pid, 1)
    assert len(db.playlist_items(pid)) == 2
    db.delete_playlist(pid)
    assert db.list_playlists() == []


def test_insert_at_and_move(demo_db):
    db = demo_db
    pid = db.create_playlist("Ordered")
    db.add_items(pid, _items(db, 3))
    db.add_items(pid, _items(db, 1), at=1)
    got = db.playlist_items(pid)
    assert len(got) == 4
    assert got[1] == _items(db, 1)[0]
    db.move_item(pid, 0, 3)
    after = db.playlist_items(pid)
    assert after[3] == got[0]


def test_move_items_multi_row_round30(demo_db):
    """Round 30: several dragged rows move as one block and the new
    order is exactly what is persisted (ord re-numbered)."""
    db = demo_db
    pid = db.create_playlist("Block")
    base = _items(db, 3)
    db.add_items(pid, base)
    # drag rows 0 and 1 after the last row → [2,0,1] sequence
    db.move_items(pid, [0, 1], 3)
    got = db.playlist_items(pid)
    assert got == [base[2], base[0], base[1]]
    # a second block move restores the original order exactly
    db.move_items(pid, [1, 2], 0)
    assert db.playlist_items(pid) == base


def test_json_utf8(demo_db):
    """Japanese titles survive the JSON round-trip (UTF-8, no escape)."""
    db = demo_db
    pid = db.create_playlist("日本語")
    items = _items(db, 1)
    items[0]["title"] = "第一の夜 (Night One)"
    db.add_items(pid, items)
    assert db.playlist_items(
        pid)[0]["title"] == "第一の夜 (Night One)"


def test_export_m3u8_round32(demo_db, tmp_path):
    """Round 32: Audirvana/foobar-compatible .m3u8 — UTF-8 without
    BOM, #EXTM3U header, #EXTINF with integer seconds and
    "Artist - Title", ABSOLUTE paths, and no consecutive duplicate
    file paths for image-CUE tracks sharing one WAV. Japanese names
    survive."""
    db = demo_db
    pid = db.create_playlist("夜の Mix")
    base = _items(db, 2)
    a = dict(base[0])
    a.update(file_path=str(tmp_path / "第一.wav"),
             performer="漢 Artist", title="曲A", duration=12.7)
    b = dict(base[0])  # same WAV (image-CUE sibling)
    b.update(file_path=str(tmp_path / "第一.wav"),
             performer="漢 Artist", title="曲B", duration=5.2)
    c = dict(base[1])
    c.update(file_path=str(tmp_path / "日本語 dir" / "第二.wav"),
             performer="", title="曲C", duration=3)
    db.add_items(pid, [a, b, c])
    out = tmp_path / "out.m3u8"
    n = db.export_playlist_m3u8(pid, str(out))
    assert n == 3
    raw = out.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")   # no BOM
    text = raw.decode("utf-8")                    # valid UTF-8 JP
    lines = text.splitlines()
    assert lines[0] == "#EXTM3U"
    assert "#EXTINF:13,漢 Artist - 曲A" in lines
    assert "#EXTINF:5,漢 Artist - 曲B" in lines
    assert "#EXTINF:3,曲C" in lines
    assert lines[lines.index("#EXTINF:13,漢 Artist - 曲A") + 1] \
        == str(tmp_path / "第一.wav")
    # the shared WAV path appears exactly ONCE, never consecutively
    paths = [x for x in lines if x and not x.startswith("#")]
    assert paths.count(str(tmp_path / "第一.wav")) == 1
    for x, y in zip(paths, paths[1:], strict=False):
        assert x != y
