"""Regression tests for Pure Player v1.5.1a fixes:
1. Footer play button starts a displayed Playlist from track 1.
2. Track-to-playlist drag only highlights the hovered target playlist (never
   selects/turns non-target playlists amber).
3. Settings > Library tab aligns the left edges of Music Folder buttons,
   Scan / Recently Added days combo, and Album Artwork Batch Fetch buttons.
4. Track-list zebra striping uses lifted odd-row brightness across views.
"""
from __future__ import annotations

import json

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QDragEnterEvent,
    QDragLeaveEvent,
    QDragMoveEvent,
    QDropEvent,
)

from pure_player.core import library_db
from pure_player.ui import styles as S

pytestmark = pytest.mark.usefixtures("qapp")


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1440, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    return w


def _demo_tracks(db, limit: int = 4) -> list[dict]:
    out = []
    for al in db.albums():
        for r in db.album_tracks(al["id"]):
            out.append(library_db.row_to_ref(r).ref_json())
            if len(out) >= limit:
                return out
    return out


def test_playlist_footer_play_button_starts_from_track_one(win, qtbot):
    """Item 1: pressing the bottom footer Play button while viewing a
    Playlist (stopped) plays that playlist from track 1, even if an album
    was previously selected; while running it pauses/resumes normally."""
    items = _demo_tracks(win.db, 4)
    assert len(items) >= 3
    pid = win.db.create_playlist("Footer Play Mix")
    win.db.add_items(pid, items)
    win.sidebar.refresh_playlists()

    # Select another album first to ensure _selected_album does not hijack
    # footer Play when the user switches to a Playlist.
    other_album = dict(win.db.albums()[0])
    win._remember_album(other_album)
    win._open_playlist(pid)
    qtbot.wait(80)
    assert win._view == "playlist"
    assert not win.player.is_running()

    win.bar.btnPlay.click()
    qtbot.waitUntil(
        lambda: win.player.is_running() and win.player.current is not None,
        timeout=4000,
    )
    assert win.player.current.title == items[0]["title"]
    assert win.player.current_queue_index() == 0
    assert len(win.player.queue) == len(items)

    # Playing -> pause -> resume (must not restart)
    win.bar.btnPlay.click()
    qtbot.wait(150)
    assert win.player._pause.is_set()
    win.bar.btnPlay.click()
    qtbot.wait(150)
    assert not win.player._pause.is_set()

    # Stop -> footer Play starts again from track 1
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(), timeout=4000)
    win.bar.btnPlay.click()
    qtbot.waitUntil(
        lambda: win.player.is_running() and win.player.current is not None,
        timeout=4000,
    )
    assert win.player.current.title == items[0]["title"]
    assert win.player.current_queue_index() == 0
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(), timeout=4000)


def test_drag_over_playlists_only_highlights_target_row(win, qtbot):
    """Item 2: dragging tracks onto the sidebar playlists must NOT change
    selection or leave non-target playlists highlighted amber when crossing
    other playlist rows or blank space."""
    pa = win.db.create_playlist("Alpha")
    pb = win.db.create_playlist("Beta")
    pc = win.db.create_playlist("Gamma")
    win.sidebar.refresh_playlists()
    win.sidebar.select_nav("albums")
    qtbot.wait(80)

    pls = win.sidebar.playlists
    pls.show()
    qtbot.wait(50)
    assert pls.count() == 3
    assert pls.selectedItems() == []
    assert pls.currentItem() is None

    payload = _demo_tracks(win.db, 1)
    md = QMimeData()
    md.setText(json.dumps(payload))
    md.setData("application/x-pure-track", json.dumps(payload).encode())

    r0 = pls.visualItemRect(pls.item(0))
    r2 = pls.visualItemRect(pls.item(2))

    # Enter over Alpha (row 0): must NOT select Alpha (no amber currentItem)
    ev_enter = QDragEnterEvent(
        r0.center(),
        Qt.DropAction.CopyAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pls.dragEnterEvent(ev_enter)
    assert ev_enter.isAccepted()
    assert pls._drop_row == 0
    assert pls.selectedItems() == []
    assert pls.currentItem() is None

    # Move to Gamma (row 2): only row 2 is drop-highlighted; row 0 stays clean
    ev_move = QDragMoveEvent(
        r2.center(),
        Qt.DropAction.CopyAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pls.dragMoveEvent(ev_move)
    assert ev_move.isAccepted()
    assert pls._drop_row == 2
    assert pls.selectedItems() == []
    assert pls.currentItem() is None

    # Check painted pixels: row 2 has amber drop frame, row 0 & row 1 do not
    img = pls.viewport().grab().toImage()
    for row_idx, expect_amber in ((0, False), (1, False), (2, True)):
        rect = pls.visualItemRect(pls.item(row_idx))
        amber_px = 0
        for x in range(rect.left(), rect.right()):
            for y in (rect.top(), rect.bottom() - 1):
                c = img.pixelColor(x, y)
                if (c.red(), c.green(), c.blue()) == (212, 163, 89):
                    amber_px += 1
        if expect_amber:
            assert amber_px >= 8
        else:
            assert amber_px == 0, f"non-target row {row_idx} painted amber"

    # Move over blank space below last playlist: highlight clears & ignored
    blank_pt = QPoint(r2.center().x(), r2.bottom() + 40)
    ev_blank = QDragMoveEvent(
        blank_pt,
        Qt.DropAction.CopyAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pls.dragMoveEvent(ev_blank)
    assert pls._drop_row == -1
    assert not ev_blank.isAccepted()

    # Move back over Gamma and drop
    pls.dragMoveEvent(ev_move)
    ev_drop = QDropEvent(
        QPointF(r2.center()),
        Qt.DropAction.CopyAction,
        md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    pls.dropEvent(ev_drop)
    qtbot.waitUntil(lambda: len(win.db.playlist_items(pc)) == 1, timeout=3000)
    assert win.db.playlist_items(pa) == []
    assert win.db.playlist_items(pb) == []
    assert pls._drop_row == -1
    # After refresh_playlists(), no playlist became selected while on Albums
    assert pls.selectedItems() == []
    assert pls.currentItem() is None

    # DragLeave also resets _drop_row cleanly
    pls.dragEnterEvent(ev_enter)
    assert pls._drop_row == 0
    pls.dragLeaveEvent(QDragLeaveEvent())
    assert pls._drop_row == -1


def test_settings_library_vertical_alignment_ja_and_en(win, qtbot):
    """Item 3: Music Folder button, Scan / Recently Added days combo, and
    Album Artwork Batch Fetch buttons share the exact same left x coordinate
    in both Japanese and English Settings languages."""
    win.open_settings()
    dlg = win._settings_dlg
    dlg.tabs.setCurrentIndex(1)
    dlg.show()
    qtbot.wait(100)

    for radio in (dlg.rbLangJa, dlg.rbLangEn):
        radio.setChecked(True)
        qtbot.wait(80)
        x_music = dlg.btnMusic.mapTo(dlg, QPoint(0, 0)).x()
        x_recent = dlg.cmbRecent.mapTo(dlg, QPoint(0, 0)).x()
        x_cover = dlg.btnCoverFetch.mapTo(dlg, QPoint(0, 0)).x()
        x_discogs = dlg.txtDiscogs.mapTo(dlg, QPoint(0, 0)).x()
        assert x_music == x_cover, (x_music, x_cover)
        assert x_recent == x_cover, (x_recent, x_cover)
        assert x_discogs == x_cover, (x_discogs, x_cover)

    # English "180 days" must fit inside cmbRecent without clipping
    idx180 = dlg.cmbRecent.findData(180)
    assert idx180 >= 0
    dlg.cmbRecent.setCurrentIndex(idx180)
    qtbot.wait(50)
    txt_w = dlg.cmbRecent.fontMetrics().horizontalAdvance(
        dlg.cmbRecent.currentText()
    )
    assert dlg.cmbRecent.width() >= txt_w + 20
    dlg.close()


def test_zebra_striping_brightness_across_track_views(win, qtbot):
    """Item 4: zebra odd-row stripe is slightly brighter than PANEL and
    applied consistently across track lists, queue drawer, and EQ queue."""
    c_panel = QColor(S.PANEL)
    c_odd = QColor(S.ROW_ODD)
    c_even = QColor(S.ROW_EVEN)
    c_lit = QColor(S.ROW_LIT)
    assert c_odd.lightness() > c_panel.lightness()
    assert c_odd.lightness() > c_even.lightness()
    assert c_lit.lightness() > c_odd.lightness()

    # Playlist table
    items = _demo_tracks(win.db, 3)
    pid = win.db.create_playlist("Stripe Check")
    win.db.add_items(pid, items)
    win._open_playlist(pid)
    qtbot.wait(60)
    pt = win.pagePlaylist.tracks
    assert pt.item(0, 2).background().color().name().lower() == S.ROW_EVEN.lower()
    assert pt.item(1, 2).background().color().name().lower() == S.ROW_ODD.lower()

    # Play Queue table
    win._play_from_playlist(items, 0)
    qtbot.waitUntil(lambda: len(win.player.queue) >= 3, timeout=3000)
    win.queuePanel.show()
    win.queuePanel.refresh()
    qtbot.wait(60)
    qt = win.queuePanel.table
    assert qt._row_bg(0).name().lower() == S.ROW_EVEN.lower()
    assert qt._row_bg(1).name().lower() == S.ROW_ODD.lower()
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(), timeout=4000)


def test_jacket_heart_and_play_hit_aligned_after_startup_and_scale_change(
    demo_settings, demo_db, qtbot, monkeypatch
):
    """Additional fix: saved cover_size + startup apply_scale / scale switch
    must keep JacketDelegate.spec and hit-test coordinates 1:1 with 0 px drift,
    and clicking any edge (incl. left edge) of the heart or play mark triggers."""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from pure_player.core import cd_drive
    from pure_player.ui.library_view import JacketDelegate
    from pure_player.ui.main_window import MainWindow

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    demo_settings.set("cover_size", 240)
    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1440, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    qtbot.wait(80)

    # Check startup + every scale: delegate spec == slider == _cur_spec
    for scale in (None, "150", "200", "100"):
        if scale is not None:
            w.apply_scale(scale)
            qtbot.wait(60)
        for pg in (
            w.pageAlbums,
            w.pageRecent,
            w.pageFavAlbums,
            w.pageArtists.gridPage,
        ):
            dlg = pg.grid.itemDelegate()
            assert pg.coverSlider.value() == 240
            assert dlg.spec.cover == 240
            assert pg._cur_spec().cover == 240

    # Real left-edge click tests on Albums card 0
    pg = w.pageAlbums
    idx = pg.model.index(0, 0)
    assert idx.isValid()
    rect = pg.grid.visualRect(idx)
    sp = pg.grid.itemDelegate().spec
    hx, hy, hs = JacketDelegate.heart_geo(rect, sp)
    cx, cy, d = JacketDelegate.mark_geo(rect, sp)
    r = d // 2

    # All 4 edges + center hit for heart and play mark; far left misses
    for pt in (
        QPoint(hx, hy + hs // 2),
        QPoint(hx + hs, hy + hs // 2),
        QPoint(hx + hs // 2, hy),
        QPoint(hx + hs // 2, hy + hs),
        QPoint(hx + hs // 2, hy + hs // 2),
    ):
        assert pg._heart_hit(idx, pt)
    assert not pg._heart_hit(idx, QPoint(hx - 15, hy + hs // 2))

    for pt in (
        QPoint(cx - r, cy),
        QPoint(cx + r, cy),
        QPoint(cx, cy - r),
        QPoint(cx, cy + r),
        QPoint(cx, cy),
    ):
        assert pg._play_hit(idx, pt)
    assert not pg._play_hit(idx, QPoint(cx - r - 15, cy))

    # Real hover + click on LEFT EDGE of heart toggles favorite
    vp = pg.grid.viewport()
    heart_left = QPoint(hx + 1, hy + hs // 2)
    QApplication.sendEvent(
        vp,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(heart_left),
            QPointF(vp.mapToGlobal(heart_left)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    qtbot.wait(30)
    assert pg.hover_row == 0
    assert vp.cursor().shape() == Qt.CursorShape.PointingHandCursor

    fav_hits: list[int] = []
    pg.favToggleRequested.connect(fav_hits.append)
    QApplication.sendEvent(
        vp,
        QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(heart_left),
            QPointF(vp.mapToGlobal(heart_left)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    qtbot.wait(50)
    assert len(fav_hits) == 1

    # Real click on LEFT EDGE of play mark triggers albumPlayRequested
    play_left = QPoint(cx - r + 1, cy)
    play_hits: list[dict] = []
    pg.albumPlayRequested.connect(play_hits.append)
    QApplication.sendEvent(
        vp,
        QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(play_left),
            QPointF(vp.mapToGlobal(play_left)),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    qtbot.wait(50)
    assert len(play_hits) == 1
    w.player.stop()
    qtbot.waitUntil(lambda: not w.player.is_running(), timeout=4000)


def test_radio_heart_hit_symmetric_on_all_edges(win, qtbot):
    """Internet Radio card heart hit region is symmetric around the painted
    heart (left/right/top/bottom edges all respond)."""
    from pure_player.ui.radio_view import StationCardDelegate

    win.show_view("radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1, timeout=5000)
    idx = page.model.index(0, 0)
    rect = page.grid.visualRect(idx)
    sp = page.grid.itemDelegate().spec
    rx, ry, rs = StationCardDelegate.heart_geo(rect, sp)
    for pt in (
        QPoint(int(rx), int(ry + rs / 2)),
        QPoint(int(rx + rs), int(ry + rs / 2)),
        QPoint(int(rx + rs / 2), int(ry)),
        QPoint(int(rx + rs / 2), int(ry + rs)),
        QPoint(int(rx + rs / 2), int(ry + rs / 2)),
    ):
        assert page._heart_hit(idx, pt)
    assert not page._heart_hit(idx, QPoint(int(rx - 15), int(ry + rs / 2)))

