"""v1.6.4 regression tests:
1. TrackTable horizontal scrollbar suppression & Plan-B auto-fit across
   Albums, Artists, Playlist, and Audio CD (plus vertical scrollbar
   adaptation and manual-expand horizontal scrollbar trigger).
2. Separate column-width persistence for Albums vs Artists, header
   Reset Column Widths, legacy stretched-last-column sanitization, and
   legacy Playlist 1-column shift auto-repair.
3. Gentle, speed-capped vertical auto-scrolling during drag-and-drop
   (both up and down) for Playlist TrackTable and Play Queue QueueTable.
4. Playlist UX polish: preserve scroll position, moved-row selection,
   and active playing highlight across reorder/remove, plus total time
   readout in the Playlist header.
"""
from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import QDragLeaveEvent, QDragMoveEvent, QDropEvent

from pure_player.core import library_db
from pure_player.core.models import TrackRef
from pure_player.ui.library_view import MIME_TRACK
from pure_player.ui.main_window import MainWindow


@pytest.fixture
def win(qtbot, demo_settings, demo_db, demo_root):
    _, music = demo_root
    w = MainWindow(demo_settings, demo_db, music)
    w.resize(1360, 860)
    w.show()
    qtbot.addWidget(w)
    qtbot.wait(80)
    yield w
    w.close()


def _make_tracks(win, count: int) -> list[dict]:
    """Build `count` synthetic playlist/queue ref dicts from the demo DB."""
    base = []
    for al in win.db.albums():
        for r in win.db.album_tracks(al["id"]):
            base.append(library_db.row_to_ref(r).ref_json())
    assert base
    out = []
    for i in range(count):
        item = dict(base[i % len(base)])
        item["title"] = f"Track {i + 1:02d} — {item.get('title', '')}"
        item["duration"] = 185.0
        out.append(item)
    return out


def test_v164_all_four_views_no_spurious_hscroll_and_autofit(win, qtbot):
    """Plan B: all 4 TrackTable views auto-fit the viewport width without
    spurious horizontal scrollbars at 1360px and 1920px, even with a
    vertical scrollbar visible; widening a column past the frame shows the
    horizontal scrollbar and narrowing back hides it."""
    pid = win.db.create_playlist("LongList")
    tracks = _make_tracks(win, 40)
    win.db.add_items(pid, tracks)
    al = dict(list(win.db.albums())[0])

    for win_w in (1360, 1920, 1360):
        win.resize(win_w, 860)
        qtbot.wait(80)

        # Albums inline
        win.show_view("albums")
        win.pageAlbums.show_album(al)
        qtbot.wait(60)
        for name, tbl in (("Albums", win.pageAlbums.tracks),):
            ws = [tbl.columnWidth(c) for c in range(tbl.columnCount())]
            assert sum(ws) <= tbl.viewport().width(), (name, win_w, ws)
            assert tbl.horizontalScrollBar().maximum() == 0
            assert not tbl.horizontalScrollBar().isVisible()

        # Artists
        win.show_view("artists")
        win.pageArtists.artistList.setCurrentRow(0)
        qtbot.wait(60)
        tbl = win.pageArtists.tracks
        ws = [tbl.columnWidth(c) for c in range(tbl.columnCount())]
        assert sum(ws) <= tbl.viewport().width(), ("Artists", win_w, ws)
        assert tbl.horizontalScrollBar().maximum() == 0
        assert not tbl.horizontalScrollBar().isVisible()

        # Playlist (40 rows -> vertical scrollbar active)
        win._open_playlist(pid)
        qtbot.wait(60)
        tbl = win.pagePlaylist.tracks
        assert tbl.verticalScrollBar().maximum() > 0
        ws = [tbl.columnWidth(c) for c in range(tbl.columnCount())]
        assert sum(ws) <= tbl.viewport().width(), ("Playlist", win_w, ws)
        assert tbl.horizontalScrollBar().maximum() == 0
        assert not tbl.horizontalScrollBar().isVisible()
        # Playlist Trk col (col 1) must stay compact (no legacy 1-col shift)
        assert ws[1] < 90, ws

        # Audio CD
        win.show_view("cd")
        qtbot.wait(60)
        tbl = win.cdPage.tracks
        ws = [tbl.columnWidth(c) for c in range(tbl.columnCount())]
        assert sum(ws) <= tbl.viewport().width(), ("AudioCD", win_w, ws)
        assert tbl.horizontalScrollBar().maximum() == 0
        assert not tbl.horizontalScrollBar().isVisible()

    # Manually widening Title past viewport width brings up horizontal scrollbar
    win.show_view("albums")
    qtbot.wait(60)
    tbl = win.pageAlbums.tracks
    tbl.horizontalHeader().resizeSection(1, tbl.viewport().width())
    qtbot.wait(60)
    assert tbl.horizontalScrollBar().maximum() > 0
    assert tbl.horizontalScrollBar().isVisible()

    # Narrowing Title back inside frame hides horizontal scrollbar again
    tbl.horizontalHeader().resizeSection(1, 160)
    qtbot.wait(60)
    assert tbl.horizontalScrollBar().maximum() == 0
    assert not tbl.horizontalScrollBar().isVisible()


def test_v164_separate_albums_artists_keys_and_reset(win, qtbot):
    """Albums and Artists persist column widths under separate keys;
    reset_column_widths() restores Plan-B viewport auto-fitting."""
    win.resize(1360, 860)
    qtbot.wait(60)

    al = dict(list(win.db.albums())[0])
    win.show_view("albums")
    win.pageAlbums.show_album(al)
    qtbot.wait(60)
    win.pageAlbums.tracks.horizontalHeader().resizeSection(1, 260)
    qtbot.wait(40)

    win.show_view("artists")
    win.pageArtists.artistList.setCurrentRow(0)
    qtbot.wait(60)
    win.pageArtists.tracks.horizontalHeader().resizeSection(1, 195)
    qtbot.wait(40)

    al_saved = win.settings.get("track_col_widths_albums")
    ar_saved = win.settings.get("track_col_widths")
    assert isinstance(al_saved, list) and al_saved[1] == 260
    assert isinstance(ar_saved, list) and ar_saved[1] == 195

    # Reset restores auto-fit and clears persisted widths
    win.pageArtists.tracks.reset_column_widths()
    qtbot.wait(50)
    assert win.settings.get("track_col_widths") is None
    assert win.pageArtists.tracks._user_resized is False
    w_before = win.pageArtists.tracks.columnWidth(1)
    win.resize(1800, 860)
    qtbot.wait(80)
    assert win.pageArtists.tracks.columnWidth(1) > w_before
    assert win.pageArtists.tracks.horizontalScrollBar().maximum() == 0


def test_v164_legacy_corrupted_widths_auto_repaired(
        demo_settings, win, qtbot):
    """Legacy settings corrupted by setStretchLastSection(True) (700-1000px
    last column) and Playlist 1-col shift are automatically sanitized."""
    music = win.music_root
    # Inject legacy corrupted values into settings
    demo_settings.set(
        "track_col_widths_albums",
        [63, 210, 150, 150, 69, 153, 102, 850],
    )
    demo_settings.set(
        "track_col_widths_pl",
        [63, 150, 220, 150, 69, 153, 102, 111, 680],
    )
    demo_settings.set(
        "track_col_widths_cd",
        [63, 220, 150, 69, 207, 980],
    )

    win2 = MainWindow(demo_settings, win.db, music)
    win2.resize(1360, 860)
    win2.show()
    qtbot.addWidget(win2)
    qtbot.wait(80)

    # Albums: user Title width (210) kept, bloated last col (850) clamped
    al = dict(list(win.db.albums())[0])
    win2.show_view("albums")
    win2.pageAlbums.show_album(al)
    qtbot.wait(60)
    al_tbl = win2.pageAlbums.tracks
    assert al_tbl.columnWidth(1) == 210
    assert al_tbl.columnWidth(7) < 200
    assert al_tbl.horizontalScrollBar().maximum() == 0

    # Playlist: legacy 1-col shift detected and cleanly reset to auto-fit
    pid = win.db.create_playlist("RepairTest")
    win.db.add_items(pid, _make_tracks(win, 5))
    win2._open_playlist(pid)
    qtbot.wait(60)
    pl_tbl = win2.pagePlaylist.tracks
    assert pl_tbl.columnWidth(1) < 90
    assert pl_tbl.columnWidth(8) < 200
    assert pl_tbl.horizontalScrollBar().maximum() == 0

    # Audio CD: bloated Cache col (980) clamped
    win2.show_view("cd")
    qtbot.wait(60)
    cd_tbl = win2.cdPage.tracks
    assert cd_tbl.columnWidth(5) < 200
    assert cd_tbl.horizontalScrollBar().maximum() == 0
    win2.close()


def test_v164_playlist_and_queue_drag_autoscroll(win, qtbot):
    """Dragging near the top or bottom edge of Playlist TrackTable and
    QueueTable scrolls gently in both directions (speed-capped) and stops
    cleanly on center move / dragLeave / drop."""
    win.resize(1360, 760)
    qtbot.wait(60)

    pid = win.db.create_playlist("ScrollPL")
    tracks = _make_tracks(win, 45)
    win.db.add_items(pid, tracks)
    win._open_playlist(pid)
    qtbot.wait(60)

    pt = win.pagePlaylist.tracks
    vsb = pt.verticalScrollBar()
    assert vsb.maximum() > 200
    mid = vsb.maximum() // 2
    vsb.setValue(mid)
    qtbot.wait(30)

    md = QMimeData()
    md.setData(MIME_TRACK, json.dumps([tracks[20]]).encode())
    md.setText(json.dumps([tracks[20]]))
    pt._drag_rows = [20]

    # 1) Drag near top edge -> scrolls UP gently
    top_pos = QPoint(40, 8)
    d_up, step_up = pt._auto_scroll.compute_step(top_pos.y())
    assert d_up == -1 and 1 <= step_up <= 12
    ev_top = QDragMoveEvent(
        top_pos, Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    pt.dragMoveEvent(ev_top)
    assert pt._auto_scroll.is_active()
    qtbot.wait(160)
    after_up = vsb.value()
    assert after_up < mid
    # Speed sanity: ~5 ticks at <=12px/tick -> should not jump to top instantly
    assert mid - after_up < 160
    assert pt._dropLine.isVisible()

    # 2) Move to middle -> stops auto-scroll immediately
    mid_pos = QPoint(40, pt.viewport().height() // 2)
    ev_mid = QDragMoveEvent(
        mid_pos, Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    pt.dragMoveEvent(ev_mid)
    assert not pt._auto_scroll.is_active()

    # 3) Drag near bottom edge -> scrolls DOWN gently
    val_before_down = vsb.value()
    bot_pos = QPoint(40, pt.viewport().height() - 8)
    d_dn, step_dn = pt._auto_scroll.compute_step(bot_pos.y())
    assert d_dn == 1 and 1 <= step_dn <= 12
    ev_bot = QDragMoveEvent(
        bot_pos, Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    pt.dragMoveEvent(ev_bot)
    assert pt._auto_scroll.is_active()
    qtbot.wait(160)
    assert vsb.value() > val_before_down

    # 4) dragLeave while cursor is far to the side (e.g. sidebar) stops scrolling
    pt._auto_scroll._cursor_global_pos = (
        lambda: pt.viewport().mapToGlobal(QPoint(-120, 8))
    )
    pt.dragLeaveEvent(QDragLeaveEvent())
    assert not pt._auto_scroll.is_active()
    assert not pt._dropLine.isVisible()

    # 4b) dragLeave while cursor goes OUTSIDE above/below keeps scrolling!
    vsb.setValue(mid)
    qtbot.wait(20)
    pt._auto_scroll._cursor_global_pos = (
        lambda: pt.viewport().mapToGlobal(QPoint(40, -35))
    )
    pt.dragLeaveEvent(QDragLeaveEvent())
    assert pt._auto_scroll.is_active()
    qtbot.wait(160)
    assert vsb.value() < mid
    assert pt._dropLine.isVisible()

    # Outside below keeps scrolling DOWN
    val_out_dn = vsb.value()
    pt._auto_scroll._cursor_global_pos = (
        lambda: pt.viewport().mapToGlobal(
            QPoint(40, pt.viewport().height() + 35))
    )
    qtbot.wait(160)
    assert vsb.value() > val_out_dn

    # Moving horizontally away while outside stops scrolling and clears line
    pt._auto_scroll._cursor_global_pos = (
        lambda: pt.viewport().mapToGlobal(QPoint(-120, -35))
    )
    qtbot.wait(80)
    assert not pt._auto_scroll.is_active()
    assert not pt._dropLine.isVisible()
    pt._drag_rows = []

    # 5) QueueTable shares the same gentle up/down & outside auto-scroll
    win.player.set_queue([TrackRef.from_json(t) for t in tracks])
    win.bar.btnQueue.click()
    qtbot.wait(100)
    qt = win.queuePanel.table
    qvsb = qt.verticalScrollBar()
    assert qvsb.maximum() > 200
    qmid = qvsb.maximum() // 2
    qvsb.setValue(qmid)
    qt._drag_rows = [15]
    q_ev = QDragMoveEvent(
        QPoint(30, 8), Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    qt.dragMoveEvent(q_ev)
    assert qt._auto_scroll.is_active()
    qtbot.wait(160)
    assert qvsb.value() < qmid
    # Outside above keeps QueueTable scrolling too
    val_q_before = qvsb.value()
    qt._auto_scroll._cursor_global_pos = (
        lambda: qt.viewport().mapToGlobal(QPoint(30, -30))
    )
    qt.dragLeaveEvent(QDragLeaveEvent())
    assert qt._auto_scroll.is_active()
    qtbot.wait(160)
    assert qvsb.value() < val_q_before
    # Moving away stops it cleanly
    qt._auto_scroll._cursor_global_pos = (
        lambda: qt.viewport().mapToGlobal(QPoint(-120, -30))
    )
    qtbot.wait(80)
    assert not qt._auto_scroll.is_active()
    qt._drag_rows = []
    win.bar.btnQueue.click()


def test_v164_playlist_reorder_preserves_scroll_selection_playing_and_total(
        win, qtbot):
    """Reordering or removing in a scrolled playlist preserves vertical
    scroll position, selects moved rows, keeps active playing highlight,
    and shows total duration in the Playlist header."""
    win.resize(1360, 760)
    qtbot.wait(60)

    pid = win.db.create_playlist("UxPL")
    tracks = _make_tracks(win, 35)
    win.db.add_items(pid, tracks)
    win._open_playlist(pid)
    qtbot.wait(60)

    # Header shows ONLY track count + total duration (no reorder hint),
    # 1.3x font size, bottom-aligned with playlist name, wider gap
    info = win.pagePlaylist.lblInfo.text()
    assert info == "35 tracks / 107:55 total time"
    assert "drag & drop" not in info
    want_px = max(12, int(round(win.spec.font_sm * 1.3)))
    assert f"font-size: {want_px}px;" in win.pagePlaylist.lblInfo.styleSheet()
    name_geo = win.pagePlaylist.lblName.geometry()
    info_geo = win.pagePlaylist.lblInfo.geometry()
    assert abs(name_geo.bottom() - info_geo.bottom()) <= 1
    assert info_geo.left() - name_geo.right() >= 18

    # Start playing track 5 from this playlist
    win._play_from_playlist(list(win.pagePlaylist.order), 5)
    qtbot.wait(120)
    pt = win.pagePlaylist.tracks
    assert pt.row_mark_state(5)[0] in ("playing", "paused")
    assert win.player.active_queue_index() == 5

    # Scroll down to the middle and move row 20 up to index 12 via dropEvent
    vsb = pt.verticalScrollBar()
    assert vsb.maximum() > 200
    target_scroll = vsb.maximum() // 2
    vsb.setValue(target_scroll)
    qtbot.wait(30)

    md = QMimeData()
    md.setData(MIME_TRACK, json.dumps([tracks[20]]).encode())
    md.setText(json.dumps([tracks[20]]))
    pt._drag_rows = [20]
    pt._drop_target = 12
    de = QDropEvent(
        QPointF(40, 40), Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    pt.dropEvent(de)
    qtbot.wait(60)

    # Vertical scroll position preserved (not reset to 0)
    assert abs(vsb.value() - target_scroll) <= 4
    # Moved row is selected at its new index (12)
    sel_rows = sorted({i.row() for i in pt.selectedIndexes()})
    assert sel_rows == [12]
    assert win.pagePlaylist.order[12]["title"] == tracks[20]["title"]
    # Live Play Queue stays synced to the reordered playlist!
    assert [r.title for r in win.player.queue] == [
        d["title"] for d in win.pagePlaylist.order
    ]
    assert win.player.active_queue_index() == 5
    # Playing highlight remains visible on track 5
    assert pt.row_mark_state(5)[0] in ("playing", "paused")

    # Moving the CURRENTLY PLAYING track (row 5 -> row 2) updates BOTH
    # Play Queue order AND active_queue_index without stopping playback
    playing_title = win.pagePlaylist.order[5]["title"]
    pt._drag_rows = [5]
    pt._drop_target = 2
    pt.dropEvent(QDropEvent(
        QPointF(40, 40), Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    ))
    qtbot.wait(60)
    assert win.pagePlaylist.order[2]["title"] == playing_title
    assert [r.title for r in win.player.queue] == [
        d["title"] for d in win.pagePlaylist.order
    ]
    assert win.player.active_queue_index() == 2
    assert pt.row_mark_state(2)[0] in ("playing", "paused")

    # Removing a row also preserves scroll position, playing highlight,
    # and syncs Play Queue
    win._pl_remove_rows([15])
    qtbot.wait(60)
    assert abs(vsb.value() - min(target_scroll, vsb.maximum())) <= 4
    assert pt.row_mark_state(2)[0] in ("playing", "paused")
    assert len(win.player.queue) == 34
    assert [r.title for r in win.player.queue] == [
        d["title"] for d in win.pagePlaylist.order
    ]
    assert win.pagePlaylist.lblInfo.text().startswith("34 tracks / ")
    win.player.stop()
    qtbot.wait(100)
