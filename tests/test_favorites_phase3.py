"""Round 62 (Phase 3): album favorites.

Covers the five completion conditions of the Phase-3 spec:

1. favorite toggles persist in SQLite and survive a Rescan Library
   (album_favorites keyed by normalized disk identity, never by the
   rebuilt albums.id);
2. in Albums / Artists / Recently Added the jacket upper-right heart
   toggles ONLY — never an inline expand, never a play — and every
   view reflects the change at once;
3. after a Cover-size slider move the heart hit geometry follows the
   painted size exactly (same measured-size rule as the play mark);
4. sidebar Favorite → Albums lists ONLY favorited albums, with the
   Phase-2 context menu, playback and immediate removal on un-heart
   (plus the spec's empty-state message);
5. Favorite → Internet Radio lists only favorite stations, un-faving
   is immediate, and returning to SOURCES → Internet Radio restores
   the normal (All) station list.

Runs fully inside the tests/conftest.py sandbox: demo tree, stubbed
radio endpoints, no real library, no real network, no real DAC.
"""
from __future__ import annotations

import wave

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QMenu

from pure_player.core import cd_drive, library_db
from pure_player.ui import library_view as lv
from pure_player.ui.library_view import JacketDelegate
from pure_player.ui.main_window import MainWindow

ALL = Qt.ItemDataRole.UserRole + 1
NO_MOD = Qt.KeyboardModifier.NoModifier
LEFT = Qt.MouseButton.LeftButton


# ---------------------------------------------------------------- helpers
def _rows(page) -> list:
    return [page.model.data(page.model.index(i, 0), ALL)
            for i in range(page.model.rowCount())]


def _ids(page) -> set:
    out = set()
    for d in _rows(page):
        if isinstance(d, dict) and int(d.get("id", -1)) >= 0:
            out.add(int(d["id"]))
    return out


def _row_index(page, album_id: int) -> int:
    for i, d in enumerate(_rows(page)):
        if isinstance(d, dict) and d.get("id") == album_id:
            return i
    return -1


def _heart_pos(page, row: int) -> QPoint:
    """Center of the heart EXACTLY as painted (visualRect + the
    current slider-derived spec — the common measured-size rule)."""
    rect = page.grid.visualRect(page.model.index(row, 0))
    hx, hy, hs = JacketDelegate.heart_geo(rect, page._cur_spec())
    return QPoint(hx + hs // 2, hy + hs // 2)


def _click_at(page, pos: QPoint) -> None:
    vp = page.grid.viewport()
    QTest.qWait(10)
    QTest.mousePress(vp, LEFT, NO_MOD, pos)
    QTest.mouseRelease(vp, LEFT, NO_MOD, pos)


def _click_heart(page, row: int) -> QPoint:
    pos = _heart_pos(page, row)
    # round 63: an unregistered heart only exists (and is only
    # clickable) while the cursor hovers the card — a real user first
    # moves onto the jacket, so send that MouseMove before the press.
    QTest.mouseMove(page.grid.viewport(), pos)
    QTest.qWait(20)
    _click_at(page, pos)
    return pos


def _play_pos(page, row: int) -> QPoint:
    rect = page.grid.visualRect(page.model.index(row, 0))
    cx, cy, _diam = JacketDelegate.mark_geo(rect, page._cur_spec())
    return QPoint(int(cx), int(cy))


def _connect_counter(page, calls: dict) -> None:
    page.favToggleRequested.connect(
        lambda _i: calls.__setitem__(
            "fav", calls["fav"] + 1))
    page.albumActivated.connect(
        lambda *_a: calls.__setitem__(
            "act", calls["act"] + 1))
    page.albumPlayRequested.connect(
        lambda *_a: calls.__setitem__(
            "play", calls["play"] + 1))


def _write_wav(path: str, seconds: float = 0.4, rate: int = 8000) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(rate * seconds) * 2)


class FakeMenu(QMenu):
    """Records every constructed menu (QMenu.exec blocks the loop —
    same recipe as the Phase-2 tests)."""

    made: list = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        FakeMenu.made.append(self)

    def exec(self, _pos):
        return 0


# ---------------------------------------------------------------- fixtures
@pytest.fixture()
def favwin(qapp, demo_settings, demo_db, qtbot, monkeypatch):
    """MainWindow over the sandboxed demo library (jwin recipe)."""
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    FakeMenu.made = []
    monkeypatch.setattr(lv, "QMenu", FakeMenu)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False),
                    timeout=20000)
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


# ------------------------------------------------- 1. persistence & rescan
def test_album_favorite_persists_across_rescan(tmp_path):
    music = tmp_path / "music"
    a = music / "Artist A" / "Album One"
    b = music / "Artist B" / "Album Two"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    _write_wav(str(a / "01 One.wav"))
    _write_wav(str(b / "01 Two.wav"))

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(music))
    albums = [dict(r) for r in db.albums()]
    assert len(albums) == 2
    aid = [x for x in albums if x["title"] == "Album One"][0]["id"]

    assert db.is_album_favorite(aid) is False
    assert db.toggle_album_favorite(aid) is True
    assert db.is_album_favorite(aid) is True
    assert [dict(r)["id"] for r in db.favorite_albums()] == [aid]
    row = [dict(r) for r in db.albums() if dict(r)["id"] == aid][0]
    assert int(row["favorite"]) == 1

    # reopening the same file keeps the favorite (SQLite persistence)
    again = library_db.LibraryDB(str(tmp_path / "library.db"))
    assert again.is_album_favorite(aid) is True

    # Rescan Library: albums rows are rebuilt and ids can shift —
    # the favorite is keyed by disk identity, so it must survive.
    db.clear_library()
    db.scan(str(music))
    after = [dict(r) for r in db.albums()]
    assert len(after) == 2
    new = [x for x in after if x["title"] == "Album One"][0]
    assert db.is_album_favorite(new["id"]) is True
    assert int(new["favorite"]) == 1
    assert {dict(r)["id"] for r in db.favorite_albums()} == \
        {new["id"]}

    # toggling the other album too, then a normal incremental rescan
    bid = [x for x in after if x["title"] == "Album Two"][0]["id"]
    db.set_album_favorite(bid, True)
    db.scan(str(music))
    assert db.is_album_favorite(new["id"]) is True
    assert db.is_album_favorite(bid) is True
    db.toggle_album_favorite(new["id"])
    assert db.is_album_favorite(new["id"]) is False


# ------------------------------- 2. heart toggles ONLY + cross-view sync
def test_heart_toggles_only_and_syncs_across_views(favwin, qtbot):
    win = favwin
    db = win.db

    win.show_view("albums")
    win.show_view("recent")
    qtbot.waitUntil(lambda: bool(_ids(win.pageRecent)),
                    timeout=10000)
    common = _ids(win.pageAlbums) & _ids(win.pageRecent)
    assert common, "demo library must appear in Albums AND Recent"

    # an album that is also reachable under its artist grid
    aid = None
    artist = None
    for cand in sorted(common):
        name = dict(db.album_by_id(cand) or {})["artist"]
        if not name:
            continue
        aid, artist = cand, name
        break
    assert aid is not None

    pages = (("albums", win.pageAlbums), ("recent", win.pageRecent),
             (None, win.pageArtists.gridPage))
    # heart is a TOGGLE: click in each of the 3 views and assert the
    # flip lands, ONLY the favorite changes, and all views sync
    state = False
    try:
        for view, page in pages + ((None, None),):
            if page is None:
                # favorites view reflects the current state
                win.show_view("fav")
                qtbot.waitUntil(
                    lambda expect=int(state): win.pageFavAlbums
                    .model.rowCount() == expect, timeout=4000)
                continue
            if view is None:
                win.show_view("artists")
                assert win.pageArtists.select_artist(artist)
                qtbot.waitUntil(
                    lambda p=page: _row_index(p, aid) >= 0,
                    timeout=10000)
            else:
                win.show_view(view)
                qtbot.waitUntil(
                    lambda p=page: _row_index(p, aid) >= 0,
                    timeout=10000)
            row = _row_index(page, aid)
            assert row >= 0, f"album missing from view {view}"

            want = not state
            calls = {"fav": 0, "act": 0, "play": 0}
            _connect_counter(page, calls)
            if page.inline is not None:
                assert not page.inline.isVisible()
            _click_heart(page, row)
            qtbot.waitUntil(
                lambda w=want: db.is_album_favorite(aid) is w,
                timeout=4000)
            state = want
            # toggled ONLY: no inline expand, no instant playback
            assert calls == {"fav": 1, "act": 0, "play": 0}
            if page.inline is not None:
                assert not page.inline.isVisible()
            # every grid page's model row updated at once
            for other in (win.pageAlbums, win.pageRecent,
                          win.pageArtists.gridPage,
                          win.pageFavAlbums):
                i2 = _row_index(other, aid)
                if i2 >= 0:
                    assert int(_rows(other)[i2]["favorite"]) == \
                        int(want)
            page.favToggleRequested.disconnect()
            page.albumActivated.disconnect()
            page.albumPlayRequested.disconnect()
    finally:
        win.db.set_album_favorite(aid, False)


# ----------------------------------- 3. Cover-size slider follows hit
def test_heart_hit_follows_cover_size_slider(favwin, qtbot):
    win = favwin
    win.show_view("albums")
    page = win.pageAlbums
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1,
                    timeout=10000)
    row = 0
    aid = int(_rows(page)[row]["id"])
    try:
        before = _heart_pos(page, row)

        slider = page.coverSlider
        slider.setValue(420)
        rect_big = page.grid.visualRect(page.model.index(row, 0))
        assert rect_big.width() > 200
        after = _heart_pos(page, row)
        # the drawn position really moved — the test is meaningful
        assert (after.x() - before.x()) ** 2 + \
            (after.y() - before.y()) ** 2 > 100

        # hover over the heart → pointing hand cursor
        vp = page.grid.viewport()
        QTest.mouseMove(vp, after)
        QTest.qWait(20)
        assert vp.cursor().shape() == Qt.CursorShape.PointingHandCursor

        calls = {"fav": 0, "act": 0, "play": 0}
        _connect_counter(page, calls)
        _click_at(page, after)  # exactly the recomputed center
        qtbot.waitUntil(lambda: db_on(win, aid) is True,
                        timeout=4000)
        assert calls == {"fav": 1, "act": 0, "play": 0}
        if page.inline is not None:
            assert not page.inline.isVisible()

        # shrink back: the hit point moves again and still toggles
        slider.setValue(150)
        small = _heart_pos(page, row)
        _click_at(page, small)
        qtbot.waitUntil(lambda: db_on(win, aid) is False,
                        timeout=4000)
    finally:
        win.db.set_album_favorite(aid, False)


def db_on(win, aid):
    return win.db.is_album_favorite(aid)


# --------------------------------------- 4. Favorite -> Albums behavior
def test_favorite_albums_view_lists_only_favorites(favwin, qtbot,
                                                   monkeypatch):
    win = favwin
    win.show_view("fav")
    assert win._view in ("fav", "fav_albums")
    page = win.pageFavAlbums

    # empty state = English guide, centred (v1.5.1)
    assert page.model.rowCount() == 0
    hints = [w for w in page.findChildren(QLabel)
             if "No favorite albums yet" in w.text()]
    assert hints and hints[0].isVisible()
    assert "No favorite albums yet." in hints[0].text()
    assert "Click the heart icon on an album cover to add one." in \
        hints[0].text()

    albums = [dict(r) for r in win.db.albums()]
    assert len(albums) >= 2
    a1, a2 = albums[0]["id"], albums[1]["id"]
    win.db.set_album_favorite(a1, True)
    win.db.set_album_favorite(a2, True)
    win.show_view("albums")
    win.show_view("fav")
    qtbot.waitUntil(lambda: page.model.rowCount() == 2,
                    timeout=5000)
    assert _ids(page) == {a1, a2}  # ONLY the favorites

    # Phase-2 context menu works here too
    FakeMenu.made = []
    page.grid.customContextMenuRequested.emit(
        page.grid.visualRect(page.model.index(0, 0)).center())
    assert FakeMenu.made
    texts = [a.text() for a in FakeMenu.made[-1].actions()]
    assert "Add to Play Queue" in texts
    assert "Open Folder" in texts

    # play mark on a favorite card starts playback (normal ops kept)
    calls = {"play": 0}
    page.albumPlayRequested.connect(
        lambda *_a: calls.__setitem__("play", calls["play"] + 1))
    _click_at(page, _play_pos(page, 0))
    qtbot.waitUntil(lambda: calls["play"] == 1, timeout=4000)
    page.albumPlayRequested.disconnect()

    # un-heart → removed from the favorites list immediately
    _click_heart(page, 0)
    qtbot.waitUntil(lambda: page.model.rowCount() == 1,
                    timeout=5000)
    assert page.model.rowCount() == 1
    _click_heart(page, 0)
    qtbot.waitUntil(lambda: page.model.rowCount() == 0,
                    timeout=5000)
    assert win.db.is_album_favorite(a1) is False or \
        win.db.is_album_favorite(a2) is False
    assert [w for w in page.findChildren(QLabel)
            if "No favorite albums yet" in w.text() and w.isVisible()]


# ----------------------------- 5. Favorite -> Internet Radio + restore
def test_favorite_radio_view_and_return_to_all(favwin, qtbot):
    win = favwin
    page = win.radioPage

    # open Favorite → Internet Radio: locked to favorites, empty guide
    win.show_view("fav_radio")
    assert page._fav_only is True
    assert page._tab == "fav"
    assert page.model.rowCount() == 0  # zero favorites
    hints = [w for w in page.findChildren(QLabel)
             if "No favorite stations yet" in w.text()]
    assert hints and hints[0].isVisible()
    assert "No favorite stations yet." in hints[0].text()

    # take two stations from the normal list and favorite them
    win.show_view("radio")
    assert page._fav_only is False
    assert page._tab != "fav"
    qtbot.waitUntil(lambda: page.model.rowCount() >= 3,
                    timeout=20000)
    full = page.model.rowCount()
    picks = [page.model.row_dict(0), page.model.row_dict(1)]
    sids = [p["sid"] for p in picks]
    assert len(set(sids)) == 2
    for p in picks:
        win.db.add_radio_fav(p["sid"], dict(p))

    # Favorite → Internet Radio lists ONLY those two stations
    win.show_view("fav_radio")
    assert page._fav_only is True
    qtbot.waitUntil(lambda: page.model.rowCount() == 2,
                    timeout=10000)
    assert {page.model.row_dict(i)["sid"]
            for i in range(2)} == set(sids)

    # un-faving right there reflects into the list immediately
    page._toggle_fav(page.model.row_dict(0))
    qtbot.waitUntil(lambda: page.model.rowCount() == 1,
                    timeout=5000)
    page._toggle_fav(page.model.row_dict(0))
    qtbot.waitUntil(lambda: page.model.rowCount() == 0,
                    timeout=5000)

    # back to SOURCES → Internet Radio: no "favorites-only" lock left
    win.show_view("radio")
    assert page._fav_only is False
    assert page._tab != "fav"
    qtbot.waitUntil(lambda: page.model.rowCount() >= full,
                    timeout=10000)
