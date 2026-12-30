"""Phase 2: jacket right-click menu on the Albums / Artists /
Recently Added jacket grids.

Two menu items — "Add to Play Queue" and "Open Folder" — appear when
right-clicking an album jacket card (never on the blank grid area).
Open Folder resolves the album dir from the DB row (dir → CUE dir →
first track's parent), opens it via QDesktopServices.openUrl — the
mocked one in every test, so the real file manager (Dolphin) never
launches — and shows a Japanese status notice instead of crashing
when the folder is gone. Add to Play Queue appends the album's full
track list (disc/track order) to the END of the current queue via
Player.append_queue: the playing track and any existing entries —
including external unregistered D&D items — keep their order and
state; the open drawer and its total time refresh immediately, the
closed one rebuilds at next open (batch-3 dirty deferral).
"""
import os
import time

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QDesktopServices  # noqa: E402
from PySide6.QtWidgets import QMenu  # noqa: E402

from pure_player.core import library_db  # noqa: E402
from pure_player.core.models import FormatInfo, TrackRef  # noqa: E402
from pure_player.ui import library_view as lv  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402

# library_view imports the name into its module namespace — patching
# the module symbol is the proven recipe from test_e2e_ui's FakeMenu
# tests (main_window patches live ui modules the same way).


def _menu_texts(menu):
    return [a.text() for a in menu.actions()]


def _open_grid_menu(gp, row, monkeypatch, made, fire=None):
    """Emit the grid's right-click at the CENTER of card `row`.
    A FakeMenu records every constructed menu in `made` and fires
    the action whose text == `fire` inside exec()."""
    class FakeMenu(QMenu):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

        def exec(self, _pos):
            if fire:
                for a in self.actions():
                    if a.text() == fire:
                        a.trigger()
            return 0

    monkeypatch.setattr(lv, "QMenu", FakeMenu)
    gp.grid.customContextMenuRequested.emit(
        gp.grid.visualRect(gp.model.index(row, 0)).center())


def _emit_at(gp, pos, monkeypatch, made):
    class FakeMenu(QMenu):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

        def exec(self, _pos):
            return 0

    monkeypatch.setattr(lv, "QMenu", FakeMenu)
    gp.grid.customContextMenuRequested.emit(pos)


def _blank_grid_point(gp):
    """A viewport point contained by NO card rect (the grids hold a
    handful of demo albums → the lower area stays empty)."""
    rects = [gp.grid.visualRect(gp.model.index(i, 0))
             for i in range(gp.model.rowCount())]
    vp = gp.grid.viewport().size()
    for y in range(vp.height() - 2, 0, -7):
        for x in range(vp.width() - 2, 0, -7):
            p = QPoint(x, y)
            if not any(r.contains(p) for r in rects):
                return p
    raise AssertionError("no blank area inside the grid")


@pytest.fixture()
def open_urls(monkeypatch):
    """QDesktopServices.openUrl is ALWAYS mocked here: the real
    Dolphin must never spawn during the suite (the proven recipe:
    direct attribute assignment, see test_cover_fetch_ui)."""
    urls = []
    orig = QDesktopServices.openUrl

    def fake(url):
        urls.append(url.toLocalFile())
        return True

    QDesktopServices.openUrl = fake
    try:
        yield urls
    finally:
        QDesktopServices.openUrl = orig


@pytest.fixture()
def jwin(demo_settings, demo_db, qtbot, monkeypatch, open_urls):
    # round 51 guard (same as the shared e2e fixture): never touch
    # the real /dev/sr0 of this machine.
    from pure_player.core import cd_drive
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w._qtbot = qtbot
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False),
                    timeout=20000)
    yield w
    # batch-1 teardown safety (copied from the proven e2e recipe):
    # drain player signals while the window still exists.
    for _sig in ("trackChanged", "stateChanged", "positionChanged",
                 "pathChanged", "errorRaised", "queueChanged",
                 "icyChanged"):
        try:
            getattr(w.player, _sig).disconnect()
        except (RuntimeError, TypeError, AttributeError):
            pass
    try:
        w.player.stop()
        deadline = time.monotonic() + 15.0
        while w.player.is_running() and time.monotonic() < deadline:
            qtbot.wait(20)
    except RuntimeError:
        pass
    qtbot.wait(60)


def _albums(win):
    return [dict(a) for a in win.db.albums()]


def _artist_grid(win):
    win.show_view("artists")
    ap = win.pageArtists
    assert ap.select_artist(win.db.artists()[0]["artist"])
    # grid rows: [ALL pseudo-card, real album cards...]
    win._qtbot.waitUntil(
        lambda: ap.gridPage.model.rowCount() >= 2, timeout=8000)
    return ap.gridPage, 1


# ---------- 1: menu items on cards in ALL THREE views ----------
def test_jacket_menu_in_all_three_views(jwin, qtbot, monkeypatch,
                                        open_urls):
    win = jwin
    targets = []
    win.show_view("albums")
    qtbot.waitUntil(lambda: win.pageAlbums.model.rowCount() > 0,
                    timeout=8000)
    targets.append(("albums", win.pageAlbums, 0))
    g, r = _artist_grid(win)
    targets.append(("artists", g, r))
    win.show_view("recent")
    qtbot.waitUntil(lambda: win.pageRecent.model.rowCount() > 0,
                    timeout=8000)
    targets.append(("recent", win.pageRecent, 0))

    for view, gp, row in targets:
        made = []
        _open_grid_menu(gp, row, monkeypatch, made)
        assert made, f"no menu on the {view} jacket card"
        assert _menu_texts(made[-1]) == ["Add to Play Queue",
                                         "Open Folder"], view
    # merely opening a menu must NEVER spawn the file manager
    assert open_urls == []

    # the Artists "ALL" pseudo-card is not an album: no menu
    g, _ = _artist_grid(win)
    made = []
    _open_grid_menu(g, 0, monkeypatch, made)
    assert made == []


# ---------- 2: blank area right-click → no menu ----------
def test_blank_area_right_click_no_menu(jwin, qtbot, monkeypatch):
    win = jwin
    win.show_view("albums")
    qtbot.waitUntil(lambda: win.pageAlbums.model.rowCount() > 0,
                    timeout=8000)
    gp = win.pageAlbums
    made = []
    _emit_at(gp, _blank_grid_point(gp), monkeypatch, made)
    assert made == []


# ---------- 3: Open Folder via QDesktopServices (+missing) ----------
def test_open_folder_resolves_and_opens(jwin, qtbot, monkeypatch,
                                        open_urls):
    win = jwin
    win.show_view("albums")
    qtbot.waitUntil(lambda: win.pageAlbums.model.rowCount() > 0,
                    timeout=8000)
    albums = _albums(win)
    assert albums

    # (a) through the real right-click menu on card row 0
    made = []
    _open_grid_menu(win.pageAlbums, 0, monkeypatch, made,
                    fire="Open Folder")
    assert made and _menu_texts(made[-1])[1] == "Open Folder"
    assert len(open_urls) == 1
    assert open_urls[0] == albums[0]["dir"]
    assert os.path.isdir(open_urls[0])

    # (b) fallback branch: dir emptied → the CUE path's parent, or
    # the first track's parent, must be resolved instead.
    row = dict(albums[0])
    if row["cue_path"]:
        expect = os.path.dirname(row["cue_path"])
    else:
        t0 = list(win.db.album_tracks(row["id"]))[0]
        expect = os.path.dirname(t0["file_path"])
    win._open_album_folder(dict(row, dir=""))
    assert open_urls[-1] == expect
    assert os.path.isdir(expect)


def test_open_folder_missing_shows_notice(jwin, open_urls):
    win = jwin
    ghost = os.path.join(win.music_root, "_no_such_album_dir")
    assert not os.path.isdir(ghost)
    win._open_album_folder({"id": 987654, "title": "Ghost Album",
                            "dir": ghost})   # id not in the DB
    assert open_urls == []
    msg = win.status.currentMessage()
    assert msg.startswith("Folder not found:")
    assert ghost in msg
    # no crash: the window is still alive and usable
    assert win.isVisible()


# ---------- 4: Add to Play Queue (append at END, keep all) ----------
def _ext_ref(tag):
    """An external (D&D, unregistered) TrackRef — same shape the
    drop pool builds (negative ids, is_unregistered)."""
    return TrackRef(track_id=-100 - tag, album_id=0, number=1,
                    title=f"External Drop {tag}", performer="Nobody",
                    album="(temp)", file_path=f"/tmp/ext{tag}.wav",
                    duration=3.0, fmt=FormatInfo(
                        kind="WAV", rate=44100, bits=16, channels=2),
                    is_unregistered=True)


def test_add_queue_keeps_existing_order_and_flags(jwin, qtbot,
                                                  monkeypatch):
    win = jwin
    albums = _albums(win)
    assert len(albums) >= 2
    target = albums[1]
    want = list(win.db.album_tracks(target["id"]))
    assert want

    # a queue mixing an unregistered D&D item and a registered one
    reg = list(win.db.album_tracks(albums[0]["id"]))
    win.player.set_queue([_ext_ref(1), library_db.row_to_ref(reg[0])],
                         0)

    win.show_view("albums")
    qtbot.waitUntil(lambda: win.pageAlbums.model.rowCount() > 0,
                    timeout=8000)

    # drawer OPEN → list and total time update immediately
    win.bar.btnQueue.click()
    assert win.queuePanel.isVisible()
    table = win.queuePanel.table
    assert table.rowCount() == 2

    _open_grid_menu(win.pageAlbums, 1, monkeypatch, [],
                    fire="Add to Play Queue")
    qtbot.waitUntil(
        lambda: table.rowCount() == 2 + len(want), timeout=8000)

    # existing entries keep their order and flags
    assert table.row_ref(0).is_unregistered
    assert table.row_ref(0).title == "External Drop 1"
    assert not table.row_ref(1).is_unregistered
    # the album landed at the END, disc/track order intact
    tail = table.rowCount() - len(want)
    for i, tr in enumerate(want):
        ref = table.row_ref(tail + i)
        assert ref.title == tr["title"]
        assert ref.album_id == target["id"]

    msg = win.status.currentMessage()
    assert f"“{target['title']}”" in msg
    assert f"({len(want)} tracks)" in msg
    assert "to Play Queue" in msg

    # the drawer's total-time line reflects the new count at once
    assert win.queuePanel.lblInfo.text().startswith(
        f"{2 + len(want)} tracks • ")


def test_add_queue_while_playing_never_restarts(jwin, qtbot,
                                                monkeypatch):
    win = jwin
    albums = _albums(win)
    assert len(albums) >= 2
    playing, target = albums[0], albums[1]
    n_play = len(list(win.db.album_tracks(playing["id"])))
    n_add = len(list(win.db.album_tracks(target["id"])))

    win._play_album(dict(playing))
    qtbot.waitUntil(lambda: win.player.current_queue_index() >= 0,
                    timeout=8000)
    win.player.toggle_pause()          # paused = frozen position
    first = win.player.queue[0].title
    assert win.player.current_queue_index() == 0

    # drawer: open once so the table is populated, then close it.
    table = win.queuePanel.table
    win.bar.btnQueue.click()
    assert win.queuePanel.isVisible()
    qtbot.waitUntil(lambda: table.rowCount() == n_play,
                    timeout=8000)
    win.bar.btnQueue.click()           # close
    assert not win.queuePanel.isVisible()

    win.show_view("albums")
    qtbot.waitUntil(lambda: win.pageAlbums.model.rowCount() > 0,
                    timeout=8000)
    _open_grid_menu(win.pageAlbums, 1, monkeypatch, [],
                    fire="Add to Play Queue")
    qtbot.waitUntil(
        lambda: len(win.player.queue) == n_play + n_add,
        timeout=8000)

    # the playing track is untouched: same head, same index, still
    # paused (NOT interrupted, NOT restarted)
    assert win.player.queue[0].title == first
    assert win.player.current_queue_index() == 0

    # batch-3 deferral contract: the CLOSED drawer's table was NOT
    # rebuilt while hidden…
    qtbot.wait(150)
    assert table.rowCount() == n_play
    # …and rebuilds in one shot when next opened.
    win.bar.btnQueue.click()
    qtbot.waitUntil(
        lambda: table.rowCount() == n_play + n_add, timeout=8000)

    # zero-track album: a quiet notice, never an error/crash
    win._add_album_to_queue({"id": 999999, "title": "Empty"})
    assert "No tracks in this album" \
        in win.status.currentMessage()
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=3000)
