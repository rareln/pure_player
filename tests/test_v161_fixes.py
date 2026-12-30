"""v1.6.1 regression tests:

1. Same-title albums (same Artist & Album title, e.g. 16bit/44.1kHz vs
   24bit/96kHz) must never share an album_favorites key — toggling the
   heart on one must affect ONLY that edition across every view and
   across rescans / music-root relocations.
2. Play Queue (QueuePanel / QueueTable) must revert #, Title, Artist,
   Time text color AND the # cell text ("▶" -> row number) back to
   their normal idle appearance as soon as playback naturally finishes
   or is stopped, and must not re-highlight on redraw/reopen while
   stopped.
"""
from __future__ import annotations

import shutil
import wave

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from pure_player.core import cd_drive, library_db
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.settings import Settings
from pure_player.ui import styles as S
from pure_player.ui.library_view import JacketDelegate
from pure_player.ui.main_window import MainWindow


def _write_wav(path: str, seconds: float = 0.25, rate: int = 44100,
               sampwidth: int = 2) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        w.writeframes(b"\x00" * (int(rate * seconds) * 2 * sampwidth))


def _write_cue(path: str, audio_name: str, performer: str, title: str) -> None:
    text = (
        f'PERFORMER "{performer}"\n'
        f'TITLE "{title}"\n'
        f'FILE "{audio_name}" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Track One"\n'
        f'    PERFORMER "{performer}"\n'
        '    INDEX 01 00:00:00\n'
    )
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


# ------------------------------------------------------------------
# 1. Same-title album favorites isolation
# ------------------------------------------------------------------
def test_same_title_albums_nested_dirs_do_not_collide(tmp_path):
    """CD/Artist/Album (16bit/44.1kHz) vs HiRes/Artist/Album (24bit/96kHz):
    last-2 path components are identical ("bill evans/waltz for debby"),
    yet each edition must toggle independently."""
    music = tmp_path / "Music"
    cd_dir = music / "CD" / "Bill Evans" / "Waltz for Debby"
    hr_dir = music / "HiRes" / "Bill Evans" / "Waltz for Debby"
    cd_dir.mkdir(parents=True)
    hr_dir.mkdir(parents=True)
    _write_wav(str(cd_dir / "01 My Foolish Heart.wav"), rate=44100, sampwidth=2)
    _write_wav(str(hr_dir / "01 My Foolish Heart.wav"), rate=96000, sampwidth=3)

    db_path = str(tmp_path / "library.db")
    db = library_db.LibraryDB(db_path)
    db.scan(str(music))

    albums = [dict(r) for r in db.albums()]
    assert len(albums) == 2
    assert {a["artist"] for a in albums} == {"Bill Evans"}
    assert {a["title"] for a in albums} == {"Waltz for Debby"}

    cd_alb = next(a for a in albums if "CD" in a["dir"])
    hr_alb = next(a for a in albums if "HiRes" in a["dir"])
    assert cd_alb["id"] != hr_alb["id"]
    assert "44.1kHz" in cd_alb["fmt"]
    assert "96kHz" in hr_alb["fmt"]

    # Favorite ONLY the 24bit/96kHz edition
    assert db.toggle_album_favorite(hr_alb["id"]) is True
    assert db.is_album_favorite(hr_alb["id"]) is True
    assert db.is_album_favorite(cd_alb["id"]) is False

    # Every SQL query must reflect ONLY the 24bit edition
    for query_rows in (
        db.albums(),
        db.artist_albums("Bill Evans"),
        db.search_albums("Waltz"),
    ):
        by_id = {r["id"]: int(r["favorite"]) for r in query_rows}
        assert by_id[hr_alb["id"]] == 1
        assert by_id[cd_alb["id"]] == 0

    assert int(db.album_by_id(hr_alb["id"])["favorite"]) == 1
    assert int(db.album_by_id(cd_alb["id"])["favorite"]) == 0
    assert [r["id"] for r in db.favorite_albums()] == [hr_alb["id"]]

    # Relocating the entire Music root must preserve ONLY the 24bit favorite
    moved = tmp_path / "Volumes_SSD" / "Music"
    shutil.copytree(music, moved)
    db.clear_library()
    db.scan(str(moved))
    after = [dict(r) for r in db.albums()]
    assert len(after) == 2
    cd_after = next(a for a in after if "/CD/" in a["dir"])
    hr_after = next(a for a in after if "/HiRes/" in a["dir"])
    assert db.is_album_favorite(hr_after["id"]) is True
    assert db.is_album_favorite(cd_after["id"]) is False
    assert [r["id"] for r in db.favorite_albums()] == [hr_after["id"]]
    db.close()


def test_same_folder_multiple_cues_and_standalone_do_not_collide(tmp_path):
    """Two CUE editions in the same directory (or CUE + standalone WAVs)
    must never leak favorite state via a shared dir key."""
    music = tmp_path / "Music"
    alb_dir = music / "Miles Davis" / "Kind of Blue"
    alb_dir.mkdir(parents=True)
    _write_wav(str(alb_dir / "kob_16_44.wav"), rate=44100, sampwidth=2)
    _write_wav(str(alb_dir / "kob_24_96.wav"), rate=96000, sampwidth=3)
    _write_wav(str(alb_dir / "01 Extra.wav"), rate=48000, sampwidth=2)
    _write_cue(str(alb_dir / "kob_16_44.cue"), "kob_16_44.wav",
               "Miles Davis", "Kind of Blue")
    _write_cue(str(alb_dir / "kob_24_96.cue"), "kob_24_96.wav",
               "Miles Davis", "Kind of Blue")

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(music))
    albums = [dict(r) for r in db.albums()]
    assert len(albums) == 3

    a16 = next(a for a in albums if a["cue_path"].endswith("kob_16_44.cue"))
    a24 = next(a for a in albums if a["cue_path"].endswith("kob_24_96.cue"))
    ast = next(a for a in albums if not a["cue_path"])

    assert db.toggle_album_favorite(a24["id"]) is True
    assert db.is_album_favorite(a24["id"]) is True
    assert db.is_album_favorite(a16["id"]) is False
    assert db.is_album_favorite(ast["id"]) is False
    assert {r["id"] for r in db.favorite_albums()} == {a24["id"]}

    # Un-favorite in a single toggle
    assert db.toggle_album_favorite(a24["id"]) is False
    assert db.favorite_albums() == []

    # Standalone album in same dir also toggles independently
    assert db.toggle_album_favorite(ast["id"]) is True
    assert db.is_album_favorite(ast["id"]) is True
    assert db.is_album_favorite(a16["id"]) is False
    assert db.is_album_favorite(a24["id"]) is False
    db.close()


def test_legacy_favorite_migration_preserves_unique_and_drops_ambiguous(
    tmp_path,
):
    """Pre-v1.6.1 legacy `d:`/`c:` keys are migrated cleanly: unique
    albums keep their favorite, colliding legacy keys are cleared so they
    no longer cause duplicate hearts."""
    music = tmp_path / "Music"
    uniq = music / "Solo Artist" / "Only Edition"
    cd_dir = music / "CD" / "Dup Artist" / "Same Title"
    hr_dir = music / "HiRes" / "Dup Artist" / "Same Title"
    for d in (uniq, cd_dir, hr_dir):
        d.mkdir(parents=True)
    _write_wav(str(uniq / "01 A.wav"), rate=44100, sampwidth=2)
    _write_wav(str(cd_dir / "01 B.wav"), rate=44100, sampwidth=2)
    _write_wav(str(hr_dir / "01 B.wav"), rate=96000, sampwidth=3)

    db_path = str(tmp_path / "library.db")
    db = library_db.LibraryDB(db_path)
    db.scan(str(music))
    # Inject pre-v1.6.1 legacy keys directly into album_favorites
    db.db.execute(
        "INSERT INTO album_favorites(album_key, added_ts) VALUES (?, ?)",
        ("d:solo artist/only edition", 100.0))
    db.db.execute(
        "INSERT INTO album_favorites(album_key, added_ts) VALUES (?, ?)",
        ("d:dup artist/same title", 200.0))
    db.db.commit()
    db.close()

    # Re-open triggers _migrate_favorites()
    db2 = library_db.LibraryDB(db_path)
    albums = [dict(r) for r in db2.albums()]
    u_alb = next(a for a in albums if a["title"] == "Only Edition")
    d_albs = [a for a in albums if a["title"] == "Same Title"]
    assert len(d_albs) == 2

    assert db2.is_album_favorite(u_alb["id"]) is True
    assert all(not db2.is_album_favorite(a["id"]) for a in d_albs)
    # Re-favoriting one duplicate edition now sticks ONLY to that one
    assert db2.toggle_album_favorite(d_albs[0]["id"]) is True
    assert db2.is_album_favorite(d_albs[0]["id"]) is True
    assert db2.is_album_favorite(d_albs[1]["id"]) is False
    db2.close()


def test_same_title_albums_ui_heart_click_only_marks_clicked_edition(
    qapp, qtbot, tmp_path, monkeypatch
):
    """End-to-end UI check: two same-title/same-artist albums (16bit/44.1kHz
    and 24bit/96kHz) rendered in MainWindow; clicking the heart on one must
    mark ONLY that card across Albums, Favorite -> Albums, and Artists."""
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    music = tmp_path / "Music"
    cd_dir = music / "CD" / "Keith Jarrett" / "The Koln Concert"
    hr_dir = music / "HiRes" / "Keith Jarrett" / "The Koln Concert"
    cd_dir.mkdir(parents=True)
    hr_dir.mkdir(parents=True)
    _write_wav(str(cd_dir / "01 Part I.wav"), rate=44100, sampwidth=2)
    _write_wav(str(hr_dir / "01 Part I.wav"), rate=96000, sampwidth=3)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("music_root", str(music))
    st.set("mode", "desktop")
    st.set("device", "null")
    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(music))

    w = MainWindow(st, db, str(music))
    qtbot.addWidget(w)
    try:
        w.resize(1280, 800)
        w.show()
        qtbot.waitUntil(
            lambda: not getattr(w, "_scanning", False), timeout=20000)
        w.show_view("albums")
        page = w.pageAlbums
        qtbot.waitUntil(lambda: page.model.rowCount() == 2, timeout=5000)
        QTest.qWait(50)

        all_role = Qt.ItemDataRole.UserRole + 1
        rows = [page.model.data(page.model.index(i, 0), all_role)
                for i in range(2)]
        hr_row = next(i for i, r in enumerate(rows) if "96kHz" in r["fmt"])
        cd_row = 1 - hr_row
        hr_id = int(rows[hr_row]["id"])
        cd_id = int(rows[cd_row]["id"])

        idx = page.model.index(hr_row, 0)
        page.grid.scrollTo(idx)
        qtbot.waitUntil(lambda: page.grid.visualRect(idx).width() > 50,
                        timeout=4000)
        rect = page.grid.visualRect(idx)
        hx, hy, hs = JacketDelegate.heart_geo(rect, page._cur_spec())
        pos = QPoint(hx + hs // 2, hy + hs // 2)
        vp = page.grid.viewport()
        QTest.mouseMove(vp, pos)
        qtbot.waitUntil(lambda: page.hover_row == hr_row, timeout=4000)
        QTest.mousePress(vp, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier, pos)
        QTest.mouseRelease(vp, Qt.MouseButton.LeftButton,
                           Qt.KeyboardModifier.NoModifier, pos)
        qtbot.waitUntil(lambda: db.is_album_favorite(hr_id), timeout=4000)
        assert not db.is_album_favorite(cd_id)

        # Favorite -> Albums must show ONLY the 1 favorited edition
        w.show_view("fav")
        qtbot.waitUntil(
            lambda: w.pageFavAlbums.model.rowCount() == 1, timeout=4000)
        fav_row = w.pageFavAlbums.model.data(
            w.pageFavAlbums.model.index(0, 0), all_role)
        assert int(fav_row["id"]) == hr_id

        # Returning to Albums (even after forcing a fresh DB reload) keeps
        # ONLY the 24bit edition lit
        w._view_sig.clear()
        w.show_view("albums")
        qtbot.waitUntil(lambda: page.model.rowCount() == 2, timeout=4000)
        reloaded = {
            int(page.model.data(page.model.index(i, 0), all_role)["id"]):
            int(page.model.data(page.model.index(i, 0), all_role)["favorite"])
            for i in range(2)
        }
        assert reloaded == {hr_id: 1, cd_id: 0}
    finally:
        for _sig in ("trackChanged", "stateChanged", "positionChanged",
                     "pathChanged", "errorRaised", "queueChanged",
                     "icyChanged"):
            try:
                getattr(w.player, _sig).disconnect()
            except (RuntimeError, TypeError):
                pass
        try:
            w.player.stop()
        except RuntimeError:
            pass
        w.close()
        qtbot.waitUntil(lambda: not w.isVisible(), timeout=5000)
        db.close()


# ------------------------------------------------------------------
# 2. Play Queue colors & "#" marker reset when playback stops/finishes
# ------------------------------------------------------------------
@pytest.fixture()
def qwin(qapp, demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    yield w
    for _sig in ("trackChanged", "stateChanged", "positionChanged",
                 "pathChanged", "errorRaised", "queueChanged",
                 "icyChanged"):
        try:
            getattr(w.player, _sig).disconnect()
        except (RuntimeError, TypeError):
            pass
    try:
        w.player.stop()
    except RuntimeError:
        pass
    w.close()
    qtbot.waitUntil(lambda: not w.isVisible(), timeout=5000)


def _row_colors(table, row: int) -> list[str]:
    return [table.item(row, c).foreground().color().name().upper()
            for c in range(4)]


def test_queue_row_colors_and_marker_reset_on_natural_end_and_stop(
    qwin, qtbot, tmp_path
):
    """When playback naturally reaches the end of the Play Queue (or
    STOP is pressed), #, Title, Artist, Time must all revert from
    S.SUCCESS green back to their normal colors and '#' must return
    from '▶' to the 1-based track index."""
    win = qwin
    w1 = str(tmp_path / "short1.wav")
    w2 = str(tmp_path / "short2.wav")
    _write_wav(w1, seconds=0.18, rate=44100, sampwidth=2)
    _write_wav(w2, seconds=0.18, rate=44100, sampwidth=2)

    fmt = FormatInfo(kind="wav", rate=44100, bits=16, channels=2,
                     duration=0.18)
    r1 = TrackRef(track_id=101, title="First Cut", performer="Artist A",
                  album="Short", file_path=w1, duration=0.18, fmt=fmt)
    r2 = TrackRef(track_id=102, title="Second Cut", performer="Artist B",
                  album="Short", file_path=w2, duration=0.18, fmt=fmt,
                  is_unregistered=True)

    # Open Play Queue drawer
    win.bar.btnQueue.click()
    qp = win.queuePanel
    table = qp.table
    qtbot.waitUntil(lambda: qp.isVisible(), timeout=4000)

    # Queue loaded while stopped: NO row highlighted in green
    win.player.repeat = win.player.REPEAT_OFF
    win.player.set_queue([r1, r2], 0)
    qtbot.waitUntil(lambda: table.rowCount() == 2, timeout=4000)
    assert table._playing_row == -1
    assert table.item(0, 0).text() == "1"
    assert table.item(1, 0).text() == "2"
    idle_normal = [S.TEXT_MED.upper(), S.TEXT.upper(),
                   S.TEXT_MED.upper(), S.TEXT.upper()]
    idle_unreg = [S.TEXT_MED.upper(), S.ACCENT.upper(),
                  S.TEXT_MED.upper(), S.TEXT.upper()]
    assert _row_colors(table, 0) == idle_normal
    assert _row_colors(table, 1) == idle_unreg
    # EQUALIZER CURRENT QUEUE is also idle
    assert win.console.queueList.itemDelegate().playing == -1

    # Start playback -> row 0 turns green + fixed-slot play mark (number stays
    # fixed as "1"), then advances to row 1, then naturally finishes -> BOTH
    # rows return to normal colors & idle mark state.
    win.player.play()
    qtbot.waitUntil(
        lambda: table._playing_row >= 0
        and table.row_mark_state(table._playing_row) == ("playing", S.SUCCESS),
        timeout=6000)
    playing_idx = table._playing_row
    assert table.item(playing_idx, 0).text() == str(playing_idx + 1)
    assert _row_colors(table, playing_idx) == [S.SUCCESS.upper()] * 4

    # Wait for natural completion of both short tracks
    qtbot.waitUntil(
        lambda: win._play_state == "stopped"
        and not win.player.is_running(),
        timeout=10000)
    qtbot.waitUntil(lambda: table._playing_row == -1, timeout=4000)

    assert table.item(0, 0).text() == "1"
    assert table.item(1, 0).text() == "2"
    assert _row_colors(table, 0) == idle_normal
    assert _row_colors(table, 1) == idle_unreg
    assert win.console.queueList.itemDelegate().playing == -1

    # Re-opening the drawer while stopped must NOT restore green highlight
    win.bar.btnQueue.click()
    qtbot.waitUntil(lambda: not qp.isVisible(), timeout=4000)
    win.bar.btnQueue.click()
    qtbot.waitUntil(lambda: qp.isVisible(), timeout=4000)
    qtbot.wait(100)
    assert table._playing_row == -1
    assert table.item(0, 0).text() == "1"
    assert _row_colors(table, 0) == idle_normal

    # Manual STOP mid-track must also revert colors and "#" immediately
    w_long = str(tmp_path / "long.wav")
    _write_wav(w_long, seconds=3.0, rate=44100, sampwidth=2)
    r_long = TrackRef(
        track_id=103, title="Long Cut", performer="Artist C",
        album="Long", file_path=w_long, duration=3.0,
        fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2,
                       duration=3.0))
    win.player.set_queue([r_long, r1], 0)
    win.player.play()
    qtbot.waitUntil(
        lambda: table._playing_row == 0
        and table.row_mark_state(0) == ("playing", S.SUCCESS)
        and table.item(0, 0).text() == "1",
        timeout=6000)
    assert _row_colors(table, 0) == [S.SUCCESS.upper()] * 4

    win.player.stop()
    qtbot.waitUntil(lambda: table._playing_row == -1, timeout=4000)
    assert table.item(0, 0).text() == "1"
    assert table.item(1, 0).text() == "2"
    assert _row_colors(table, 0) == idle_normal
    assert _row_colors(table, 1) == idle_normal
    assert win.console.queueList.itemDelegate().playing == -1


# ------------------------------------------------------------------
# 3. v1.6.1 Improvements 1–5 regression tests
# ------------------------------------------------------------------
def test_artist_tracks_groups_same_title_albums_and_sort_is_stable(tmp_path):
    """Improvements 1 & 3: Artists -> ALL must never interleave tracks of
    same-year/same-title 16bit and 24bit editions (1,1,2,2,3,3), and
    album ordering across albums()/artist_albums()/search_albums() stays
    deterministic across rescans."""
    music = tmp_path / "Music"
    cd_dir = music / "CD" / "Bill Evans" / "Sunday at the Village Vanguard"
    hr_dir = music / "HiRes" / "Bill Evans" / "Sunday at the Village Vanguard"
    cd_dir.mkdir(parents=True)
    hr_dir.mkdir(parents=True)
    for i, name in enumerate(("Gloria's Step", "My Man's Gone Now",
                              "Solar"), start=1):
        _write_wav(str(cd_dir / f"0{i} {name}.wav"), rate=44100, sampwidth=2)
        _write_wav(str(hr_dir / f"0{i} {name}.wav"), rate=96000, sampwidth=3)

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(music))

    # Improvement 1: tracks must be grouped by album_id (no 1,1,2,2,3,3)
    rows = db.artist_tracks("Bill Evans")
    assert len(rows) == 6
    aids = [int(r["album_id"]) for r in rows]
    nums = [int(r["number"]) for r in rows]
    assert aids[:3] == [aids[0]] * 3
    assert aids[3:] == [aids[3]] * 3
    assert aids[0] != aids[3]
    assert nums == [1, 2, 3, 1, 2, 3]

    # Improvement 3: deterministic ordering by fmt/dir across rescans
    order_before = [r["fmt"] for r in db.albums()]
    assert order_before == [r["fmt"] for r in db.artist_albums("Bill Evans")]
    assert order_before == [r["fmt"] for r in db.search_albums("Sunday")]
    assert order_before[0] != order_before[1]

    db.clear_library()
    db.scan(str(music))
    assert [r["fmt"] for r in db.albums()] == order_before
    assert [r["fmt"] for r in db.artist_albums("Bill Evans")] == order_before
    db.close()


def test_fav_albums_page_tracks_playing_album_id(qwin, qtbot):
    """Improvement 2: Favorite -> Albums must receive playing_id just
    like Albums / Recent / Artists so the green play-mark lights up."""
    win = qwin
    albums = [dict(r) for r in win.db.albums()]
    assert albums
    aid = int(albums[0]["id"])
    win.db.set_album_favorite(aid, True)
    try:
        win.show_view("fav")
        qtbot.waitUntil(
            lambda: win.pageFavAlbums.model.rowCount() >= 1, timeout=4000)
        refs = [library_db.row_to_ref(r)
                for r in win.db.album_tracks(aid)]
        win.player.set_queue(refs, 0)
        win.player.play()
        qtbot.waitUntil(
            lambda: win.pageFavAlbums.playing_id == aid, timeout=6000)
        win.player.stop()
        qtbot.waitUntil(
            lambda: win.pageFavAlbums.playing_id is None, timeout=4000)
    finally:
        win.db.set_album_favorite(aid, False)


def test_queue_pause_marker_and_keyboard_delete(qwin, qtbot, tmp_path):
    """Improvement 4: Play Queue shows '❚❚' while paused (reverts to '▶'
    on resume and track number on stop), and Delete / Backspace removes
    selected rows from the queue without touching disk files."""
    win = qwin
    files = []
    refs = []
    for i in range(3):
        p = str(tmp_path / f"k{i}.wav")
        _write_wav(p, seconds=3.0, rate=44100, sampwidth=2)
        files.append(p)
        refs.append(TrackRef(
            track_id=200 + i, title=f"Track {i + 1}", performer="Art",
            album="Alb", file_path=p, duration=3.0,
            fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2,
                           duration=3.0)))

    win.bar.btnQueue.click()
    qp = win.queuePanel
    table = qp.table
    qtbot.waitUntil(lambda: qp.isVisible(), timeout=4000)

    win.player.set_queue(refs, 0)
    win.player.play()
    qtbot.waitUntil(
        lambda: table._playing_row == 0
        and table.row_mark_state(0) == ("playing", S.SUCCESS)
        and table.item(0, 0).text() == "1",
        timeout=6000)

    # Pause -> fixed-slot pause mark while keeping number "1" & green highlight
    win.player.toggle_pause()
    qtbot.waitUntil(
        lambda: table.row_mark_state(0) == ("paused", S.SUCCESS),
        timeout=4000)
    assert table._playing_row == 0
    assert table.item(0, 0).text() == "1"
    assert _row_colors(table, 0) == [S.SUCCESS.upper()] * 4

    # Resume -> back to playing mark
    win.player.toggle_pause()
    qtbot.waitUntil(
        lambda: table.row_mark_state(0) == ("playing", S.SUCCESS),
        timeout=4000)
    assert table.item(0, 0).text() == "1"

    # Delete key removes selected row 2
    table.selectRow(2)
    QTest.keyClick(table, Qt.Key.Key_Delete)
    qtbot.waitUntil(lambda: table.rowCount() == 2, timeout=4000)
    assert [r.title for r in win.player.queue] == ["Track 1", "Track 2"]

    # Backspace key (macOS Delete) removes selected row 1
    table.selectRow(1)
    QTest.keyClick(table, Qt.Key.Key_Backspace)
    qtbot.waitUntil(lambda: table.rowCount() == 1, timeout=4000)
    assert [r.title for r in win.player.queue] == ["Track 1"]

    # Audio files on disk must never be touched
    import os
    assert all(os.path.isfile(p) for p in files)
    win.player.stop()
    qtbot.waitUntil(lambda: table._playing_row == -1, timeout=4000)
    assert table.item(0, 0).text() == "1"


def test_playlist_preserved_and_relinked_on_music_folder_move(tmp_path):
    """Improvement 5: Changing Music Folder (set_music_root + clear_library
    + scan) must preserve playlist items and automatically relink them to
    the new file paths & track IDs — keeping same-title 16bit/24bit
    editions, image-CUE slices, and radio streams intact."""
    old_root = tmp_path / "OldSSD" / "Music"
    cd_dir = old_root / "CD" / "Miles Davis" / "Kind of Blue"
    hr_dir = old_root / "HiRes" / "Miles Davis" / "Kind of Blue"
    cue_dir = old_root / "Image" / "Art Blakey" / "Moanin"
    for d in (cd_dir, hr_dir, cue_dir):
        d.mkdir(parents=True)
    _write_wav(str(cd_dir / "01 So What.wav"), seconds=0.25,
               rate=44100, sampwidth=2)
    _write_wav(str(hr_dir / "01 So What.wav"), seconds=0.25,
               rate=96000, sampwidth=3)
    _write_wav(str(cue_dir / "moanin.wav"), seconds=4.0,
               rate=44100, sampwidth=2)
    (cue_dir / "moanin.cue").write_text(
        'PERFORMER "Art Blakey"\n'
        'TITLE "Moanin"\n'
        'FILE "moanin.wav" WAVE\n'
        '  TRACK 01 AUDIO\n'
        '    TITLE "Moanin"\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "Are You Real"\n'
        '    INDEX 01 00:02:00\n',
        encoding="utf-8")

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(old_root))

    albums = [dict(r) for r in db.albums()]
    cd_alb = next(a for a in albums if "/CD/" in a["dir"])
    hr_alb = next(a for a in albums if "/HiRes/" in a["dir"])
    cue_alb = next(a for a in albums if a["title"] == "Moanin")

    hr_ref = library_db.row_to_ref(db.album_tracks(hr_alb["id"])[0])
    cd_ref = library_db.row_to_ref(db.album_tracks(cd_alb["id"])[0])
    cue_tr2 = library_db.row_to_ref(db.album_tracks(cue_alb["id"])[1])
    radio_ref = TrackRef(
        track_id=0, title="Radio Paradise", performer="RP",
        album="Internet Radio",
        file_path="https://stream.radioparadise.com/flacm",
        duration=0.0, fmt=FormatInfo(kind="radio", codec_label="FLAC"))

    pid = db.create_playlist("Reference Mix")
    db.add_items(pid, [
        hr_ref.ref_json(),
        cd_ref.ref_json(),
        cue_tr2.ref_json(),
        radio_ref.ref_json(),
    ])
    assert len(db.playlist_items(pid)) == 4

    # Move entire Music tree to a new mount point (simulating Linux -> macOS)
    new_root = tmp_path / "Volumes" / "MacSSD" / "Music"
    shutil.copytree(old_root, new_root)
    db.set_music_root(str(new_root))
    db.clear_library()
    assert len(db.playlist_items(pid)) == 4  # never wiped on clear_library
    db.scan(str(new_root))

    items = db.playlist_items(pid)
    assert len(items) == 4
    # 0: 24bit/96kHz edition relinked to HiRes under new_root
    assert str(new_root) in items[0]["file_path"]
    assert "/HiRes/" in items[0]["file_path"]
    assert items[0]["rate"] == 96000
    assert db.track_row(items[0]["track_id"]) is not None
    # 1: 16bit/44.1kHz edition relinked to CD under new_root
    assert str(new_root) in items[1]["file_path"]
    assert "/CD/" in items[1]["file_path"]
    assert items[1]["rate"] == 44100
    assert db.track_row(items[1]["track_id"]) is not None
    # 2: Image CUE track 2 preserved its exact start_sample slice
    assert str(new_root) in items[2]["file_path"]
    assert items[2]["title"] == "Are You Real"
    assert items[2]["start_sample"] == cue_tr2.start_sample
    assert items[2]["start_sample"] > 0
    # 3: Radio stream untouched
    assert items[3]["file_path"] == "https://stream.radioparadise.com/flacm"
    db.close()


def _write_wav_with_info(path: str, title: str, artist: str, album: str,
                         seconds: float = 0.15, rate: int = 44100) -> None:
    """Write a valid PCM WAV carrying a RIFF LIST-INFO tag block."""
    import struct

    nframes = int(rate * seconds)
    pcm = b"\x00\x00" * (nframes * 2)
    fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 2, rate,
                            rate * 4, 4, 16)
    data_chunk = struct.pack("<4sI", b"data", len(pcm)) + pcm

    info_body = bytearray(b"INFO")
    for fourcc, val in ((b"INAM", title), (b"IART", artist), (b"IPRD", album)):
        raw = val.encode("utf-8") + b"\x00"
        info_body += struct.pack("<4sI", fourcc, len(raw)) + raw
        if len(raw) & 1:
            info_body += b"\x00"
    list_chunk = struct.pack("<4sI", b"LIST", len(info_body)) + bytes(info_body)
    body = b"WAVE" + fmt_chunk + data_chunk + list_chunk
    with open(path, "wb") as fh:
        fh.write(struct.pack("<4sI", b"RIFF", len(body)) + body)


def test_multi_artist_loose_folder_not_misattributed_to_first_artist(tmp_path):
    """Mac real-device regression: a loose folder containing tracks from
    multiple artists (starting alphabetically with '01 I.G.Y.' by Donald
    Fagen / The Nightfly) plus macOS AppleDouble '._*' files must be
    indexed as 'Various Artists' under the folder name — NEVER filed under
    Donald Fagen so Artists -> ALL stays clean."""
    music = tmp_path / "Music"
    df_dir = music / "Donald Fagen" / "The Nightfly"
    mix_dir = music / "Reference Best"
    solo_dir = music / "Steely Dan" / "Aja"
    for d in (df_dir, mix_dir, solo_dir):
        d.mkdir(parents=True)

    # Real Donald Fagen CUE album
    _write_wav(str(df_dir / "nightfly.wav"), seconds=0.4, rate=44100)
    _write_cue(str(df_dir / "nightfly.cue"), "nightfly.wav",
               "Donald Fagen", "The Nightfly")

    # Loose multi-artist folder where track 01 is Donald Fagen / The Nightfly
    _write_wav_with_info(str(mix_dir / "01 I.G.Y..wav"),
                         "I.G.Y.", "Donald Fagen", "The Nightfly")
    _write_wav_with_info(str(mix_dir / "01 Last Train Home.wav"),
                         "Last Train Home", "Pat Metheny Group",
                         "Still Life (Talking)")
    _write_wav_with_info(str(mix_dir / "01 More Than This.wav"),
                         "More Than This", "Roxy Music", "Avalon")
    # macOS AppleDouble garbage file must be completely ignored
    (mix_dir / "._01 I.G.Y..wav").write_bytes(b"\x00\x05\x16\x07junk")

    # Normal solo album with one guest-credited track keeps primary artist
    _write_wav_with_info(str(solo_dir / "01 Black Cow.wav"),
                         "Black Cow", "Steely Dan", "Aja")
    _write_wav_with_info(str(solo_dir / "02 Aja.wav"),
                         "Aja", "Steely Dan", "Aja")
    _write_wav_with_info(str(solo_dir / "03 Deacon Blues.wav"),
                         "Deacon Blues", "Steely Dan feat. Guest", "Aja")

    db_path = str(tmp_path / "library.db")
    db = library_db.LibraryDB(db_path)
    db.scan(str(music))

    # Donald Fagen -> ALL has ONLY his real album tracks (zero foreign artists)
    df_tracks = db.artist_tracks("Donald Fagen")
    assert len(df_tracks) == 1
    assert {r["performer"] for r in df_tracks} == {"Donald Fagen"}
    assert [a["title"] for a in db.artist_albums("Donald Fagen")] == [
        "The Nightfly"]

    # Loose folder is cleanly filed under Various Artists / Reference Best
    va_albums = db.artist_albums("Various Artists")
    assert len(va_albums) == 1
    assert va_albums[0]["title"] == "Reference Best"
    assert int(va_albums[0]["ntracks"]) == 3  # AppleDouble ._ file ignored

    # Solo album with majority artist keeps Steely Dan / Aja
    sd_albums = db.artist_albums("Steely Dan")
    assert len(sd_albums) == 1
    assert sd_albums[0]["title"] == "Aja"

    # Simulate legacy DB row (pre-fix fingerprint with wrong artist) and
    # confirm re-opening + scan() automatically repairs it once.
    db.db.execute(
        "UPDATE albums SET artist='Donald Fagen', title='The Nightfly' "
        "WHERE dir=?", (str(mix_dir),))
    db.db.execute("DELETE FROM meta WHERE k='wavset_artist_fix_v161'")
    db.db.commit()
    db.close()

    db2 = library_db.LibraryDB(db_path)
    db2.scan(str(music))
    assert {r["performer"] for r in db2.artist_tracks("Donald Fagen")} == {
        "Donald Fagen"}
    assert [a["title"] for a in db2.artist_albums("Various Artists")] == [
        "Reference Best"]
    db2.close()


