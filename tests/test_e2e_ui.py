"""⑥ 全操作E2E: GUI上のすべてのボタン・タブ・スケール切替・スライダー・
ドロップダウンを実際にクリック/操作して検証する（offscreen）。"""
from __future__ import annotations

import json
import os
import time

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QComboBox,
    QLabel,
    QSlider,
    QTabWidget,
)

from pure_player.core import library_db  # noqa: E402
from pure_player.ui import styles as S  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402
from pure_player.ui.settings_dialog import (  # noqa: E402
    SettingsDialog,
)


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    # round 51 guard: the Audio CD autostart/probe must not touch
    # the real /dev/sr0 drive of the test machine (real cyanrip
    # subprocesses raced with capture-page assertions)
    from pure_player.core import cd_drive
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning",
                                       False), timeout=20000)
    yield w
    # batch-1 teardown safety: the playback worker may still be
    # alive and queued-emit to widgets (status bar!) that Qt is
    # about to delete.  Disconnect the UI wiring, stop the worker
    # and drain events WHILE the window still exists — otherwise a
    # delayed statusChanged raises "Internal C++ object already
    # deleted" during teardown.
    for _sig in ("trackChanged", "stateChanged",
                 "positionChanged", "pathChanged", "errorRaised",
                 "queueChanged", "icyChanged"):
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


def _click(qtbot, w, objname, pos=None):
    b = w.findChild(QAbstractButton, objname)
    assert b is not None, f"missing {objname}"
    b.setVisible(True)
    if pos is None:
        qtbot.mouseClick(b, Qt.MouseButton.LeftButton)
    else:
        # (this pytest-qt has no position= keyword)
        from PySide6.QtTest import QTest
        QTest.mouseClick(b, Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier, pos)
    return b


def _click_radio(qtbot, w, objname):
    """Measured offscreen quirk (like the QTest dbl-flag one): a
    QRadioButton does NOT toggle when clicked on its label centre —
    the click must hit the indicator, so tests aim at x≈12px."""
    from PySide6.QtCore import QPoint
    b = _click(qtbot, w, objname, pos=QPoint(12, 12))
    assert b.isChecked(), f"radio {objname} did not toggle"
    return b


def _nav(w, key):
    for i in range(w.sidebar.tree.topLevelItemCount()):
        top = w.sidebar.tree.topLevelItem(i)
        for j in range(top.childCount()):
            c = top.child(j)
            if c.data(0, Qt.ItemDataRole.UserRole) == key:
                w.sidebar.tree.setCurrentItem(c)
                return
    raise AssertionError(f"nav {key} missing")


def test_views_all_tabs(win, qtbot):
    for key in ("artists", "albums", "recent", "radio",
                "capture"):
        _nav(win, key)
        qtbot.wait(30)
    _click(qtbot, win, "btnView_eq")
    assert win.stack.currentIndex() == 1
    _click(qtbot, win, "btnView_cover")
    assert win.stack.currentIndex() == 2
    assert not win.sidebar.isVisible()
    _click(qtbot, win, "btnView_library")
    assert win.stack.currentIndex() == 0
    assert win.sidebar.isVisible()
    # round 39: SOURCES items open their own pages directly and
    # leave ALL header segments inactive (no nested tabs anywhere)
    _nav(win, "radio")
    assert win.stack.currentIndex() == 3
    assert win.stack.currentWidget() is win.radioPage
    assert not any(b.isChecked()
                   for b in win.header.view_btns)
    _nav(win, "capture")
    assert win.stack.currentIndex() == 4
    assert win.stack.currentWidget() is win.capturePage
    assert not any(b.isChecked()
                   for b in win.header.view_btns)
    # and the EQUALIZER page itself carries no tab widget anymore
    _click(qtbot, win, "btnView_eq")
    assert win.stack.currentIndex() == 1
    assert win.header.vbtn_eq.isChecked()
    assert not any(
        b.isChecked() for b in (win.header.vbtn_cover,
                                win.header.vbtn_library))
    assert win.findChild(QTabWidget, "consoleTabs") is None


def _open_settings(qtbot, w):
    """The header no longer carries 100/150/200 pills — the gear
    opens the Settings dialog, and the same objectNames exist there
    (with a new Auto option)."""
    _click(qtbot, w, "btnSettings")
    dlg = w.findChild(SettingsDialog, "settingsDialog")
    assert dlg is not None, "settings dialog missing"
    dlg.show()
    return dlg


def test_scale_switch_all_modes(win, qtbot):
    # UI Scale is permanently fixed at 100%; Display tab controls Bold Text
    assert win.findChild(QAbstractButton, "btnScale_150") is None
    dlg = _open_settings(qtbot, win)
    assert win.findChild(QAbstractButton, "btnScale_150") is None
    assert win.findChild(QAbstractButton, "btnScale_200") is None
    h0 = win.header.height()
    _click_radio(qtbot, win, "btnBoldOn")
    assert win.settings.get("bold_ui") is True
    assert win.spec.bold_ui is True
    assert win.header.height() == h0
    assert win.sidebar.width() == 240
    # header widgets must not be clipped (DESIGN §3.2)
    for name in ("btnView_eq", "btnSysOpt", "btnSettings"):
        b = win.findChild(QAbstractButton, name)
        assert b.width() > 20 and b.height() > 20
    # the search field left the header (round 25); the signal-path
    # cluster is what occupies the center — it must stay visible and wide
    win.resize(1900, 1000)
    qtbot.wait(250)
    from PySide6.QtWidgets import QLineEdit
    assert win.header.findChild(QLineEdit, "searchEdit") is None
    assert win.header.path.width() > int(win.spec.font * 14)
    _click_radio(qtbot, win, "btnBoldOff")
    assert win.header.height() == h0
    assert win.settings.get("bold_ui") is False
    dlg.close()


def test_header_and_bar_compactness(win, qtbot):
    """User-requested layout fixes (rounds 2-5, 25): no DAC chip in
    the header (the bar's selector owns it), no PURE DIRECT pill in
    the bar, the signal-path cluster centered in the header's free
    space (search moved to the sidebar), speaker button + label
    always in sync, and a click at the groove's right edge lands
    exactly on 100% (was 99%)."""
    from PySide6.QtWidgets import QWidget
    assert win.findChild(QWidget, "lblDac") is None
    assert win.findChild(QWidget, "dacChip") is None
    assert win.findChild(QAbstractButton, "btnFullDirect") is None
    assert win.findChild(QAbstractButton, "btnVolMute") is not None
    assert win.bar.lblVol.text() == "80%"
    # path cluster: reasonably wide AND centered in the header
    # (free-space positioning, not a grid column), never overlapping
    # the nav segments or the mode combo
    hdr = win.header
    win.resize(1900, 1000)
    qtbot.wait(250)
    ph = hdr.path
    assert ph.width() >= int(win.spec.font * 14)
    center = ph.x() + ph.width() // 2
    assert abs(center - hdr.width() // 2) <= 60, (
        ph.x(), ph.width(), hdr.width())
    last_seg = hdr.view_btns[-1]
    assert ph.x() > last_seg.x() + last_seg.width()
    assert ph.x() + ph.width() <= hdr.modeCombo.x()
    # logo and the three view segments are always visible
    assert hdr.logo.width() > 50
    for b in hdr.view_btns:
        assert b.width() > 50 and b.height() > 20
    v = win.bar.vol
    v.setValue(100)
    assert win.bar.lblVol.text() == "100%"
    assert win.player.volume == 1.0
    # real click at the far right edge → exactly 100
    from PySide6.QtCore import QEvent, QPoint
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    v.setValue(30)
    v.resize(400, 22)
    p = QPoint(399, v.height() // 2)
    for typ in (QEvent.Type.MouseButtonPress,
                QEvent.Type.MouseButtonRelease):
        e = QMouseEvent(typ, p.toPointF(), v.mapToGlobal(p),
                       Qt.MouseButton.LeftButton,
                       Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(v, e)
    qtbot.wait(50)
    assert v.value() == 100, v.value()
    assert win.bar.lblVol.text() == "100%"
    # mute button zeroes then restores the real value
    btn = win.findChild(QAbstractButton, "btnVolMute")
    btn.setVisible(True)
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    assert win.player.volume == 0.0
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    assert win.player.volume == 1.0


def test_format_text_never_abbreviated():
    """Full notation everywhere (user rule): 16bit/44.1kHz etc."""
    from pure_player.ui.library_view import _fmts
    assert _fmts({"kind": "wav", "bits": 16,
                  "rate": 44100}) == "16bit/44.1kHz"
    assert _fmts({"kind": "flac", "bits": 24,
                  "rate": 96000}) == "24bit/96kHz"
    assert _fmts({"kind": "dsf",
                  "dsd_rate": 2822400}) == "DSD64"


def test_search_and_album_select(win, qtbot):
    """Round 25: search opens from the sidebar magnifier icon and
    re-filters live on every keystroke (artists/albums/tracks via
    db.search_albums); Escape closes and clears it."""
    assert win.findChild(QAbstractButton, "btnSearch") is not None
    assert win.header.findChild(QLabel, "searchEdit") is None
    win.sidebar.searchEdit.hide()
    qtbot.mouseClick(win.sidebar.btnSearch,
                     Qt.MouseButton.LeftButton)
    assert win.sidebar.searchEdit.isVisible()
    # round 26: the field opens to the RIGHT of the icon — it must
    # never cover the LIBRARY row below (it was half hidden before)
    side = win.sidebar
    assert (side.searchEdit.x()
            >= side.btnSearch.x() + side.btnSearch.width())
    top_it = side.tree.topLevelItem(0)
    row_top = side.tree.viewport().mapTo(
        side, side.tree.visualItemRect(top_it).topLeft()).y()
    assert (side.searchEdit.y() + side.searchEdit.height()
            <= row_top), (side.searchEdit.y(), row_top)
    win.sidebar.searchEdit.setText("Multi")
    qtbot.wait(150)
    n = win.pageAlbums.model.rowCount()
    assert 1 <= n <= 2
    win.sidebar.searchEdit.setText("")
    qtbot.wait(150)
    rows = win.db.albums()
    win.pageAlbums.show_album(dict(rows[0]))
    assert win.pageAlbums.inline.isVisible()
    assert win.pageAlbums.tracks.rowCount() >= 1
    assert win.pageAlbums.tracks.columnCount() == 8
    # Escape closes the field and clears the search
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QKeyEvent
    key = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape,
                    Qt.KeyboardModifier.NoModifier)
    win.sidebar.searchEdit.keyPressEvent(key)
    assert not win.sidebar.searchEdit.isVisible()
    assert win.sidebar.searchEdit.text() == ""
    assert win.pageAlbums.model.rowCount() == len(rows)


def test_rescan_coverslider(win, qtbot):
    # v1.5.1: Rescan Library / Music Folder buttons live in Settings > Library
    assert win.findChild(QAbstractButton, "albumsGrid_rescan") is None
    assert win.findChild(QAbstractButton, "albumsGrid_musicFolder") is None
    win.start_scan()
    qtbot.waitUntil(lambda: not getattr(win, "_scanning",
                                        False), timeout=20000)
    s = win.findChild(QSlider, "albumsGrid_coverSize")
    s.setValue(300)
    assert win.pageAlbums.grid.gridSize().width() >= 300


def test_music_folder_pick(win, qtbot, monkeypatch, tmp_path):
    from pure_player.core import demo
    from pure_player.ui import main_window as mw
    music = demo.build_demo_dir(str(tmp_path / "altbase"))
    monkeypatch.setattr(
        mw.QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: music))
    win.open_music_folder()
    qtbot.waitUntil(lambda: not getattr(win, "_scanning",
                                        False), timeout=20000)
    rows = win.db.albums()
    root = os.path.realpath(music)
    assert rows and all(r["dir"].startswith(root) for r in rows)
    assert win.settings.get("music_root") == root


def test_music_folder_cancel_keeps_library(win, qtbot,
                                           monkeypatch):
    from pure_player.ui import main_window as mw
    monkeypatch.setattr(
        mw.QFileDialog, "getExistingDirectory",
        staticmethod(lambda *a, **k: ""))
    before = len(win.db.albums())
    win.open_music_folder()
    assert len(win.db.albums()) == before


def test_playlist_full_flow(win, qtbot):
    monkey = win.settings  # noqa
    # new playlist through the name dialog (ask_text is the
    # round-29 dialog helper, not the raw QInputDialog.getText)
    from pure_player.ui import inputs
    monkeypatched = inputs.ask_text
    inputs.ask_text = lambda *a, **k: ("テストplaylist", True)
    try:
        _click(qtbot, win, "btnNewPlaylist")
    finally:
        inputs.ask_text = monkeypatched
    names = [p["name"] for p in win.db.list_playlists()]
    assert "テストplaylist" in names
    pid = next(p["id"] for p in win.db.list_playlists()
               if p["name"] == "テストplaylist")
    # D&D drop (sidebar signal path used by dropEvent)
    it = next(iter(win.db.db.execute(
        "SELECT id FROM tracks LIMIT 1")))
    item = library_db.row_to_ref(win.db.track_row(
        it["id"])).ref_json()
    win.sidebar.playlists.itemsDropped.emit(pid, [item])
    assert len(win.db.playlist_items(pid)) >= 1
    # open + play all + stop
    _nav(win, "albums")
    win.sidebar.playlists.playlistSelected.emit(pid)
    assert win.lib.currentWidget() is win.pagePlaylist
    win.pagePlaylist.load(pid)
    _click(qtbot, win, "plPlayAll")
    t0 = time.time()
    while win.player.current is None and time.time() - t0 < 3:
        time.sleep(0.02)
    assert win.player.current is not None
    _click(qtbot, win, "btnStop")
    # internal reorder hook + removal
    win.pagePlaylist.tracks.drop_hook([0], 0, None)
    _click(qtbot, win, "plClear")
    assert len(win.db.playlist_items(pid)) == 0


def test_transport_and_controls(win, qtbot):
    _nav(win, "albums")
    rows = win.db.albums()
    win.pageAlbums.show_album(dict(rows[0]))
    tr = win.db.album_tracks(rows[0]["id"])
    items = [library_db.row_to_ref(r).ref_json() for r in tr]
    win.pageAlbums.tracks.playRequested.emit(items, 0)
    t0 = time.time()
    while win.player.current is None and time.time() - t0 < 3:
        time.sleep(0.02)
    assert win.player.current is not None
    _click(qtbot, win, "btnShuffle")
    assert win.player.shuffle
    _click(qtbot, win, "btnRepeat")
    assert win.player.repeat == 1
    _click(qtbot, win, "btnRepeat")
    assert win.player.repeat == 2
    _click(qtbot, win, "btnNext")
    _click(qtbot, win, "btnPrev")
    _click(qtbot, win, "btnPlay")  # pause
    _click(qtbot, win, "btnPlay")  # resume
    seek = win.findChild(QSlider, "seekSlider")
    seek.setValue(0)
    vol = win.findChild(QSlider, "volSlider")
    vol.setValue(45)
    assert win.player.volume == 0.45
    _click(qtbot, win, "btnStop")
    _click(qtbot, win, "btnShuffle")


def test_mode_and_sysopt(win, qtbot):
    mode = win.findChild(QComboBox, "modeCombo")
    mode.setCurrentIndex(0)  # pure direct
    assert win.player.mode == "pure"
    assert win.bar.lblLocked.isVisible()
    mode.setCurrentIndex(1)
    assert win.player.mode == "desktop"
    # design-finish round 1: the OPT badge is a status LED, not a
    # toggle — clicking it opens the SysOptimizer settings tab
    before = win.player.optimize
    _click(qtbot, win, "btnSysOpt")
    assert win._settings_dlg is not None
    assert win._settings_dlg.tabs.currentIndex() == 3
    win._settings_dlg.close()
    assert win.player.optimize == before   # click never toggles
    _click(qtbot, win, "btnSysOpt")
    assert win._settings_dlg.tabs.currentIndex() == 3
    win._settings_dlg.close()
    dev = win.findChild(QComboBox, "deviceCombo")
    # batch-1: the isolated bench has NO real devices — seed the
    # same simulated list a real machine would have produced, then
    # the selector must show entries and preselect the given pref.
    from pure_player.core.backends.base import OutputDevice
    fake = [OutputDevice("hw:9,0", "Fake USB DAC", "alsa-hw-usb"),
            OutputDevice("pulse:0", "Fake Sink", "sink")]
    win.player.devices = fake
    win.bar.set_devices(fake, "hw:9,0")
    assert dev.count() == 2
    assert dev.currentData() == "hw:9,0"


def test_eq_all_controls(win, qtbot, monkeypatch):
    from pure_player.ui.eq_widget import BipolarFader, Knob
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqOn")          # enable
    assert win.player.eq_state.enabled
    _click(qtbot, win, "btnEqGraphic")
    assert win.player.eq_state.mode == "graphic"
    fader = win.findChild(BipolarFader, "eqFader_4")
    fader.setValue(8.0)                    # +8.0 dB
    assert abs(win.player.eq_state.graphic["10"][4]
               - 8.0) < 0.11
    _click(qtbot, win, "btnEq15")
    assert win.player.eq_state.graphic_n == 15
    assert win.findChild(BipolarFader, "eqFader_14") is not None
    _click(qtbot, win, "btnEqParam")
    assert win.player.eq_state.mode == "parametric"
    typ = win.findChild(QComboBox, "eqBandType_0")
    typ.setCurrentIndex(typ.findData("lowshelf"))
    fq = win.findChild(Knob, "eqBandFreq_0")
    fq.setValue(120)
    gn = win.findChild(Knob, "eqBandGain_0")
    gn.setValue(-3.5)
    q = win.findChild(Knob, "eqBandQ_0")
    q.setValue(0.8)
    b = win.player.eq_state.bands[0]
    assert b.kind == "lowshelf" and b.freq == 120 \
        and abs(b.gain_db + 3.5) < 1e-6
    pre = win.findChild(BipolarFader, "eqPreamp")
    pre.setValue(-4.0)
    assert abs(win.player.eq_state.preamp_db + 4.0) < 0.05
    # batch7: Save… now writes a NAMED file (multi-save, never a
    # single overwritten slot) — the name dialog is stubbed; the
    # on-disk preset must really appear
    monkeypatch.setattr(
        "pure_player.ui.eq_widget.ask_text",
        lambda *a, **k: ("Legacy Save Check", True))
    _click(qtbot, win, "eqSave")
    from pure_player.core import dsp_eq, settings
    rows = dsp_eq.list_presets(settings.config_dir())
    assert any(r["name"] == "Legacy Save Check" for r in rows)
    preset = win.findChild(QComboBox, "eqPresets")
    preset.setCurrentText("Vocal Lift")
    assert win.player.eq_state.bands[2].gain_db == 3.0
    _click(qtbot, win, "btnEqFlat")       # full reset incl preamp
    assert all(b.gain_db == 0
               for b in win.player.eq_state.bands)
    assert win.player.eq_state.preamp_db == 0.0
    _click(qtbot, win, "btnEqBypass")     # bypass ON
    assert win.player.eq_state.bypass
    _click(qtbot, win, "btnEqBypass")     # back
    _click(qtbot, win, "btnEqOn")         # disable


def test_round42_radio_grid_inline_play_bar(win, qtbot, monkeypatch):
    import time as _t

    import numpy as _np
    from PySide6.QtWidgets import QApplication as _QA

    from pure_player.core import decoder as _dec

    _orig_ff = _dec.FFStream

    class _FakeLiveStream:
        def __init__(self, path, seek_sec=0.0, out_rate=0):
            self.path = path
            self.rate = 44100
            self.channels = 2
            self.alive = False
            self.meta = {}
            self.detected = {}

        def start(self):
            self.alive = True

        def wait_detected(self, timeout=3.0):
            return self.detected

        def read(self):
            if not self.alive:
                return _np.zeros((0, 2), _np.float64)
            _t.sleep(0.05)
            return _np.zeros((2205, 2), _np.float64)

        def stop(self):
            self.alive = False

    def _ff_factory(path, *a, **kw):
        if str(path).startswith(("http://", "https://")):
            return _FakeLiveStream(path, *a, **kw)
        return _orig_ff(path, *a, **kw)

    monkeypatch.setattr(_dec, "FFStream", _ff_factory)

    def _pump(n=6):
        a = _QA.instance()
        for _ in range(n):
            a.processEvents()
            _t.sleep(0.005)

    """Station grid + inline stream table + Play → radio ref with the
    three-line bar (title / format / station) and live ICY."""
    from PySide6.QtWidgets import QPushButton

    _nav(win, "radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 18,
                   timeout=5000)
    assert "stations" in page.lblCount.text()
    # open the flagship multi-stream station
    i = next(n for n in range(page.model.rowCount())
             if page.model.row_dict(n).get("sid") == "rp-main")
    page._selected(page.model.index(i))
    assert page.inline.isVisible()
    assert "Radio Paradise" in page.inlineTitle.text()
    tbl = page.table
    assert tbl.columnCount() == 6 and tbl.rowCount() >= 2
    hdrs = [tbl.horizontalHeaderItem(c).text()
            for c in range(6)]
    assert hdrs[0] == "#" and "Stream" in hdrs[1] \
        and hdrs[2] == "Codec" and hdrs[5] == "Action"
    # zebra model colours (round 20 rule: BackgroundRole + delegate)
    r0 = tbl.item(0, 0).data(Qt.ItemDataRole.BackgroundRole)
    r1 = tbl.item(1, 0).data(Qt.ItemDataRole.BackgroundRole)
    assert r0 != r1
    seen = []
    win.player.trackChanged.connect(lambda r: seen.append(r))
    flac_row = next(
        n for n in range(tbl.rowCount())
        if tbl.item(n, 2).text() == "FLAC")
    btn = win.findChild(QPushButton, f"btnStreamPlay_{flac_row}")
    btn.click()
    qtbot.waitUntil(lambda: bool(seen), timeout=5000)
    ref = seen[0]
    assert ref.fmt.kind == "radio"
    assert "stream.radioparadise.com" in ref.file_path
    assert win.player.live
    _pump(6)
    # three-line bottom block (round 42 spec)
    assert "Radio Paradise" in (
        win.bar.lblTrack._full or "")
    line2 = win.bar.lblAlbum._full or ""
    assert "FLAC" in line2 and "44.1kHz" in line2
    assert "Radio Paradise" in (win.bar.lblArtist._full or "")
    # inline: playing stream row goes SUCCESS-green
    assert page.table._playing_url == ref.file_path
    # live ICY → bar line 1 + Now Playing label
    win.player.icyChanged.emit("Artist - Song Title")
    _pump(6)
    assert win.bar.lblTrack._full == "Artist - Song Title"
    assert "Song Title" in page.lblNow.text()
    _click(qtbot, win, "btnStop")
    _pump(20)


def test_round42_filters_tabs_and_favourites(win, qtbot):
    _nav(win, "radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 18,
                   timeout=5000)
    all_n = page.model.rowCount()
    # Local tab → only OS-locale country stations (e.g. JP or US)
    lcc = (page._local_cc or "JP").upper()
    _click(qtbot, win, "btnRTab_jp")
    rows = [page.model.row_dict(n)
            for n in range(page.model.rowCount())]
    assert 1 <= len(rows) < all_n
    assert all(r.get("cc") == lcc for r in rows)
    # FLAC tab → every card has a lossless variant
    _click(qtbot, win, "btnRTab_flac")
    rows = [page.model.row_dict(n)
            for n in range(page.model.rowCount())]
    assert len(rows) >= 5
    for r in rows:
        assert any(s.get("codec") == "FLAC"
                   for s in r.get("streams", []))
    # Quality combo (High 256k+) + Region combo (Japan)
    page._set_tab("all")
    page.comboQuality.setCurrentText("High 256k+")
    rows = [page.model.row_dict(n)
            for n in range(page.model.rowCount())]
    assert rows and all(
        any(s.get("codec") == "FLAC"
            or int(s.get("bitrate_kbps") or 0) >= 256
            for s in r.get("streams", []))
        for r in rows)
    page.comboQuality.setCurrentIndex(0)
    jidx = page.comboRegion.findText(
        "Japan", Qt.MatchFlag.MatchExactly)
    assert jidx > 0
    page.comboRegion.setCurrentIndex(jidx)
    # (the Japan entry appears twice; currentData must still filter)
    rows = [page.model.row_dict(n)
            for n in range(page.model.rowCount())]
    assert rows and all(r.get("cc") == "JP" for r in rows)
    page.comboRegion.setCurrentIndex(0)
    # live text filter
    page.editSearch.setText("ottava")
    page._do_filter()
    rows = [page.model.row_dict(n)
            for n in range(page.model.rowCount())]
    assert rows and all("ottava" in r.get("name", "").lower()
                        for r in rows)
    page.editSearch.setText("")
    page._do_filter()
    # favourites: heart toggle persists to DB + fav tab
    st = page.model.row_dict(0)
    sid = st.get("sid")
    page._toggle_fav(st)
    assert sid in page.fav_sids
    assert len(win.db.radio_favs()) == 1
    _click(qtbot, win, "btnRTab_fav")
    assert page.model.rowCount() == 1
    page._toggle_fav(page.model.row_dict(0))
    assert win.db.radio_favs() == []


def test_round42_api_search_and_add_url(win, qtbot,
                                        monkeypatch):
    """API rows are fetched through a worker, grouped, and merged;
    the Add URL dialog persists a custom station and starts it."""
    import time as _t

    from PySide6.QtWidgets import QApplication as _QA
    from PySide6.QtWidgets import QDialog

    def _pump(n=6):
        a = _QA.instance()
        for _ in range(n):
            a.processEvents()
            _t.sleep(0.005)


    import pure_player.ui.radio_view as rv

    rows = [
        {"name": "Test FLAC Station",
         "url_resolved": "http://example.org/high.mp3",
         "codec": "MP3", "bitrate": 320, "stationuuid": "u-9",
         "country": "Testland", "countrycode": "TL",
         "tags": "jazz", "homepage": "https://t.example/",
         "favicon": ""},
        {"name": "Test FLAC Station HQ",
         "url_resolved": "http://example.org/lo.mp3",
         "codec": "MP3", "bitrate": 96, "stationuuid": "u-10",
         "country": "", "countrycode": "", "tags": "",
         "homepage": "http://www.t.example/", "favicon": ""},
    ]
    monkeypatch.setattr(rv.radio_api, "search_rows",
                        lambda *a, **k: rows)
    _nav(win, "radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 18,
                   timeout=5000)
    page.editSearch.setText("test flac")
    page._do_filter()
    qtbot.waitUntil(
        lambda: any(
            page.model.row_dict(n).get("name", "").startswith(
                "Test FLAC")
            for n in range(page.model.rowCount())),
        timeout=8000)
    # the two API rows grouped into ONE station with two streams
    idxs = [n for n in range(page.model.rowCount())
            if page.model.row_dict(n).get("name", "").startswith(
                "Test FLAC")]
    assert len(idxs) == 1
    st = page.model.row_dict(idxs[0])
    assert len(st["streams"]) == 2

    class FakeLine:
        def __init__(self, t):
            self._t = t

        def text(self):
            return self._t

    class FakeDlg:
        def __init__(self, parent=None):
            self.url = FakeLine("http://my.example/stream.mp3")
            self.name = FakeLine("My Custom Radio")
            self.genre = FakeLine("test")
            self.country = FakeLine("JP")
            self.logo = FakeLine("")

        def exec(self):
            return QDialog.DialogCode.Accepted

    monkeypatch.setattr(rv, "AddStationDialog", FakeDlg)
    seen = []
    win.player.trackChanged.connect(lambda r: seen.append(r))
    page._add_url()
    assert len(win.db.radio_customs()) == 1
    qtbot.waitUntil(
        lambda: any("my.example" in
                    page.model.row_dict(n).get(
                        "streams", [{}])[0].get("url", "")
                    for n in range(page.model.rowCount())),
        timeout=5000)
    qtbot.waitUntil(lambda: bool(seen), timeout=5000)
    assert seen[0].file_path == "http://my.example/stream.mp3"
    assert win.player.live
    _click(qtbot, win, "btnStop")
    _pump(20)


def test_capture_panel(win, qtbot, monkeypatch):
    """Batch-1 rewrite: the page must be fully verifiable WITHOUT
    the real host (pw-metadata / pactl / systemctl).  The capture
    module's state is reproduced in-memory and every UI action has
    to reflect in it — and the read-back (current_latency) has to
    drive the segment checked-state back into the UI."""
    from pure_player.core import capture
    st = {"lat": 20000, "sink": False, "unit": False,
          "inst": False, "set_calls": []}

    def ensure():
        st["sink"] = True
        return True

    def remove():
        st["sink"] = False
        return True

    def setlat(us):
        st["lat"] = int(us)
        st["set_calls"].append(int(us))
        return True

    def enable(on):
        st["unit"] = bool(on)
        return "enabled" if st["unit"] else "disabled"

    monkeypatch.setattr(capture, "ensure_sink", ensure)
    monkeypatch.setattr(capture, "remove_sink", remove)
    monkeypatch.setattr(capture, "sink_loaded", lambda: st["sink"])
    monkeypatch.setattr(capture, "set_latency", setlat)
    monkeypatch.setattr(capture, "current_latency",
                        lambda: st["lat"])
    monkeypatch.setattr(capture, "unit_installed",
                        lambda: st["inst"])
    monkeypatch.setattr(capture, "unit_enabled", lambda: st["unit"])
    monkeypatch.setattr(
        capture, "install_unit",
        lambda uv, proj: st.__setitem__("inst", True) or True)
    monkeypatch.setattr(capture, "enable_unit", enable)

    _nav(win, "capture")
    assert win.stack.currentIndex() == 4
    assert win.stack.currentWidget() is win.capturePage

    # round 44: latency = segment buttons — clicking 50 ms must
    # call set_latency(50000) and the read-back flips the checked
    # segment (round-trip through the mocked module state)
    _click(qtbot, win, "btnLat_50")
    assert st["set_calls"] == [50000]
    seg50 = win.findChild(QAbstractButton, "btnLat_50")
    win._refresh_capture_status()
    assert seg50.isChecked()
    assert "50 ms" in win.capturePage.lblLatInfo.text() or \
        "50 ms" in win.capturePage.lblDaemonInfo.text()

    # sink ON/OFF round-trips through the state machine + page
    _click(qtbot, win, "btnSinkToggle")
    assert st["sink"] is True
    assert "ON" in win.capturePage.capStatus.text()
    _click(qtbot, win, "btnSinkToggle")
    assert st["sink"] is False
    assert "OFF" in win.capturePage.capStatus.text()

    # daemon: first press installs + enables, second disables
    _click(qtbot, win, "btnDaemonToggle")
    assert st["inst"] is True and st["unit"] is True
    _click(qtbot, win, "btnDaemonToggle")
    assert st["unit"] is False
    win._refresh_capture_status()
    assert not win.findChild(QAbstractButton,
                             "btnDaemonToggle").isChecked()
    # leave the real machine untouched (all pactl/systemctl calls
    # were the conftest no-op stub — verify nothing was executed)
    from pure_player.core import capture as _c
    assert _c._run(["pactl", "info"]) == ""


def test_round49_cover_view_no_inpage_seek(win, qtbot):
    """Round 49: the big in-page seek slider is GONE — transport is
    consolidated in the bottom player bar; the bottom seek still
    drives the player."""
    _click(qtbot, win, "btnView_cover")
    assert win.findChild(QSlider, "directSeek") is None
    assert win.stack.currentWidget() is win.direct
    sb = win.findChild(QSlider, "seekSlider")
    assert sb is not None and sb.isVisible()
    assert sb.parent() is win.bar._mw


def test_play_button_state_mapping(win, qtbot):
    """Measured regression: the raw state string was passed to
    set_playing(), so the button showed ❚❚ while paused and looked
    dead. Also PLAY after a natural end must actually start again."""
    win.player.stateChanged.emit("paused")
    assert win.bar.btnPlay.text() == "▶"
    win.player.stateChanged.emit("playing")
    assert win.bar.btnPlay.text() == "❚❚"
    win.player.stateChanged.emit("stopped")
    assert win.bar.btnPlay.text() == "▶"
    # the play button itself must revive playback from an invalid
    # end-of-queue position
    refs = [library_db.row_to_ref(r)
            for r in win.db.album_tracks(
                next(a["id"] for a in win.db.albums()
                     if a["title"] == "Multi File Album"))]
    win.player.set_queue(refs, 0)
    win.player._order_pos = len(refs)
    _click(qtbot, win, "btnPlay")
    assert win.player._order_pos == 0
    th = win.player._thread
    assert th is not None and th.is_alive()
    win.player.stop()


def test_doubleclick_queues_whole_album_from_row(win, qtbot):
    """Measured real-GUI regression: double-clicking a track row
    queued ONLY that one row → auto-advance impossible and NEXT/PLAY
    looked dead. The whole view must be queued, starting at the
    clicked row."""
    al = next((a for a in win.db.albums()
               if len(win.db.album_tracks(a["id"])) >= 3), None)
    assert al is not None
    win.pageAlbums.show_album(dict(al))
    tt = win.pageAlbums.tracks
    n = tt.rowCount()
    assert n >= 2
    seen = []
    tt.playRequested.connect(
        lambda items, start: seen.append((items, start)))
    # emit the REAL signal (same path as a genuine double click,
    # whose synthetic QTest flag is broken on this PySide6 — verified
    # on DISPLAY=:0 with manual DblClick events)
    tt.doubleClicked.emit(tt.model().index(2, 0))
    assert len(seen) == 1 and len(seen[0][0]) == n
    assert seen[0][1] == 2
    # the full queue must actually reach the player
    win._play_items(*seen[0])
    assert len(win.player.queue) == n
    assert win.player._order_pos == 2
    win.player.stop()


def test_seek_slider_click_jumps(win, qtbot):
    """Measured real-GUI regression: a plain QSlider click only
    pages (value moved but no seek applied). The groove must jump
    AND fire seekRequested."""
    from PySide6.QtCore import QEvent, QPoint
    from PySide6.QtGui import QMouseEvent

    win.bar.seek.setRange(0, 100000)
    win.bar.seek.resize(400, 20)
    got = []
    win.bar.seekRequested.connect(got.append)
    p = QPoint(360, 10)  # ≈90%
    tgt = win.bar.seek

    def send(typ):
        e = QMouseEvent(typ, p.toPointF(),
                       tgt.mapToGlobal(p),
                       Qt.MouseButton.LeftButton,
                       Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier)
        from PySide6.QtWidgets import QApplication
        QApplication.sendEvent(tgt, e)

    send(QEvent.Type.MouseButtonPress)
    send(QEvent.Type.MouseButtonRelease)
    qtbot.wait(50)
    assert got and 85.0 <= got[0] <= 95.0, got


def test_signal_path_in_header_and_seek_on_volume_line(win, qtbot):
    """User rules round 5 (fixed centered progress area, decoupled
    from the right group) + round 25 (the IN/OUT/DAC cluster moved
    to the header center as three amber-framed chips; the bar keeps
    no signal text; the seek sits on the volume slider's line)."""
    from pure_player.ui import styles as S
    hdr = win.header
    # the three chips live in the header center; the bar has none
    for nm in ("chipIn", "chipOut", "chipDac"):
        assert hdr.path.findChild(QLabel, nm) is not None
    assert win.bar.findChild(QLabel, "lblSignal") is None
    assert win.bar.findChild(QLabel, "pathChip") is None
    qss = S.global_qss(win.spec)
    blk = qss.split('QLabel[cls="sigchip"]')[1][:300]
    # round 27: framed boxes removed — transparent, no border, the
    # text is SUCCESS #34D399; round 28: the font is one step
    # larger than the segment text (×1.2)
    assert S.SUCCESS in blk and "transparent" in blk
    assert "border: none" in blk
    assert S.ACCENT_TINT not in blk
    from pure_player.ui.signalpath import SignalPath
    expected_px = int(win.spec.font * SignalPath.CHIP_SCALE)
    assert f"font-size: {expected_px}px" in blk
    assert 11 <= win.header.path.chipOut.font().pixelSize() <= expected_px
    win.resize(1600, 900)
    qtbot.wait(250)
    # seek centered on the bar, on the SAME horizontal line as the
    # volume slider (user rule round 25). NB: seek is a child of the
    # un-laid-out _mw — its y() is _mw-relative, so compare in the
    # BAR frame via the _mw origin (measured trap).
    mw = win.bar._mw
    center = mw.geometry().center().x()
    assert abs(center - win.bar.width() // 2) <= 12, (
        center, win.bar.width())
    seek_cy = (mw.y() + win.bar.seek.y()
               + win.bar.seek.height() // 2)
    vol_cy = win.bar._vol_line_y(win.bar.height())
    assert abs(seek_cy - vol_cy) <= 2, (seek_cy, vol_cy)
    assert mw.width() >= int(win.spec.font * 20)
    end = mw.geometry().right()
    assert win.bar.deviceCombo.x() - end >= 8
    # header: wide mode combo + wide OPT pill
    assert hdr.modeCombo.width() >= int(win.spec.font * 17)
    assert hdr.btnSysOpt.width() >= int(win.spec.font * 6)
    # round 8: mode combo's left edge aligns with the output
    # selector's left edge (one vertical line)
    assert hdr.modeCombo.y() < win.bar.y()
    assert abs(hdr.modeCombo.x()
               - win.bar.deviceCombo.x()) <= 2, (
        hdr.modeCombo.x(), win.bar.deviceCombo.x())
    # round 9: OPT pill's left edge aligns with the volume value
    # label, and a clear gap separates it from the gear
    # batch7: OPT anchors on the bar's mode-independent value-label
    # line (the raw child x() is page-local inside the fixed stack)
    assert abs(hdr.btnSysOpt.x() - win.bar.opt_anchor_x()) <= 2, (
        hdr.btnSysOpt.x(), win.bar.opt_anchor_x())
    gap_opt_gear = (hdr.btnSettings.x()
                    - (hdr.btnSysOpt.x() + hdr.btnSysOpt.width()))
    assert gap_opt_gear >= 20, gap_opt_gear
    # round 10: the gaps left and right of the OPT pill are EQUAL
    # (its width is computed for that; left edge alignment with the
    # volume label is preserved — asserted above)
    gap_mode_opt = (hdr.btnSysOpt.x()
                    - (hdr.modeCombo.x() + hdr.modeCombo.width()))
    assert abs(gap_mode_opt - gap_opt_gear) <= 2, (
        gap_mode_opt, gap_opt_gear)
    # gap between the output selector and the speaker button
    sp_gap = (win.bar.volStack.x()
              - win.bar.deviceCombo.x()
              - win.bar.deviceCombo.width())
    assert sp_gap >= int(win.spec.font * 2)
    # round 26: narrow window + Pure Direct lock (the volume group
    # shrinks away): the "Pure Direct (ALSA)" box and the OPT pill
    # must NEVER overlap — the mode box shrinks instead
    win._set_mode("pure")
    win.resize(1280, 720)
    qtbot.wait(400)
    win.resize(1200, 700)
    qtbot.wait(400)
    mode_r = hdr.modeCombo.x() + hdr.modeCombo.width()
    assert mode_r <= hdr.btnSysOpt.x() - 4, (
        mode_r, hdr.btnSysOpt.x())
    assert (hdr.btnSysOpt.x() + hdr.btnSysOpt.width()
            <= hdr.btnSettings.x() - 4)
    win._set_mode("desktop")
    win.resize(1600, 900)
    qtbot.wait(300)
    # decoupling: volume → 100% must not move anything
    before = (win.bar.deviceCombo.x(), win.bar.deviceCombo.width(),
              mw.x(), mw.width())
    win.bar.vol.setValue(100)
    qtbot.wait(120)
    assert (win.bar.deviceCombo.x(), win.bar.deviceCombo.width(),
            win.bar._mw.x(), win.bar._mw.width()) == before


def test_bar_lines_jump_to_views_round36(win, qtbot):
    """Round 36 items 1-2: the now-playing block shows THREE lines
    (title / album / artist); with a library track both extra lines
    are clickable (pointing cursor) and jump: album → Albums view,
    selected + inline expanded; artist → Artists view, artist
    selected with its grid/tracks loaded. Radio-style refs stay
    inert."""
    from PySide6.QtTest import QTest

    from pure_player.core import library_db as ldb
    albums = list(win.db.albums())
    a = next(x for x in albums if x["ntracks"] >= 2)
    refs = [ldb.row_to_ref(r)
            for r in win.db.album_tracks(a["id"])]
    win.player.set_queue(refs[:1], 0)
    win.player.play()
    qtbot.waitUntil(
        lambda: win.bar.lblAlbum.text() == a["title"],
        timeout=6000)
    # three lines with the right content
    assert win.bar.lblTrack.text() == refs[0].title
    assert win.bar.lblArtist.text() == refs[0].performer
    # clickable affordances only for real library targets
    hand = Qt.CursorShape.PointingHandCursor
    assert win.bar.lblAlbum.cursor().shape() == hand
    assert win.bar.lblArtist.cursor().shape() == hand
    win.player.stop()
    qtbot.wait(400)
    # the window must be fully shown/laid out before the jump asserts
    # inline visibility (offscreen parent chains settle late)
    from PySide6.QtWidgets import QApplication as _QA
    app = _QA.instance()
    for _ in range(40):
        app.processEvents()

    # --- album line click → Albums view, selected + inline ------
    QTest.mouseClick(win.bar.lblAlbum, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: win._view == "albums", timeout=3000)
    page = win.pageAlbums
    assert page.inline.isVisible()
    assert page.inlineTitle.text() == a["title"]
    assert page.tracks.rowCount() == a["ntracks"]
    m = page.model
    cur = page.grid.currentIndex()
    assert cur.isValid()
    d = m.data(cur, Qt.ItemDataRole.UserRole + 1)
    assert d and d.get("id") == a["id"]
    assert win._selected_album
    assert win._selected_album["id"] == a["id"]

    # --- artist line click → Artists view, artist selected ------
    QTest.mouseClick(win.bar.lblArtist, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: win._view == "artists", timeout=3000)
    ap = win.pageArtists
    row = ap.artistList.currentRow()
    assert row >= 0
    assert ap.artistList.item(row).text() == refs[0].performer
    assert not ap.chooseHint.isVisible()
    assert ap.gridPage.model.rowCount() >= 2  # ALL + ≥1 album
    assert ap.tracks.items != []

    # --- radio-style refs: no target → lines stay inert ---------
    from pure_player.core.models import TrackRef
    radio = TrackRef(track_id=0, album_id=0, title="Live Mix",
                     performer="Radio Host", album="Stream Feed")
    win._on_track(radio)
    assert win.bar.lblAlbum.text() == "Stream Feed"
    assert win.bar.lblAlbum.cursor().shape() \
        == Qt.CursorShape.ArrowCursor
    assert win.bar.lblArtist.cursor().shape() \
        == Qt.CursorShape.ArrowCursor
    before_view = win._view
    QTest.mouseClick(win.bar.lblAlbum, Qt.MouseButton.LeftButton)
    QTest.mouseClick(win.bar.lblArtist, Qt.MouseButton.LeftButton)
    qtbot.wait(200)
    assert win._view == before_view  # nothing changed, no crash


def test_sidebar_section_heads_identical_round36(win, qtbot):
    """Round 36 items 3-4: LIBRARY / SOURCES / PLAYLISTS heads are
    ONE identical style — same TEXT_DIM color, same base font size,
    same weight. The two tree heads get TEXT_DIM via the item
    foreground; the PLAYLISTS cap is a QLabel styled by the exact
    QSS rule; both resolve to the app's base spec.font px."""
    from pure_player.ui import styles as S
    spec = win.spec
    tree = win.sidebar.tree
    for i in range(tree.topLevelItemCount()):
        fg = tree.topLevelItem(i).foreground(0)
        assert fg.color().name().lower() == S.TEXT_DIM.lower(), i
    # v1.6.2: sidebar menu font is 1.1x base font; LIBRARY / SOURCES /
    # PLAYLISTS heads remain identical in color, size, and weight.
    want_nav_px = int(round(spec.font * 1.1))
    assert tree.font().pixelSize() == want_nav_px
    for i in range(tree.topLevelItemCount()):
        assert tree.topLevelItem(i).data(
            0, Qt.ItemDataRole.FontRole) is None
    cap = win.findChild(QLabel, "sectionCap")
    assert cap is not None and cap.text() == "PLAYLISTS"
    # QSS applied to the widget's font → identical pixel size
    assert cap.font().pixelSize() == want_nav_px
    assert not cap.font().bold()
    qss = S.global_qss(spec)
    blk = qss.split("QLabel#sectionCap")[1][:220]
    assert S.TEXT_DIM in blk
    assert f"font-size: {want_nav_px}px" in blk
    # old style (cls=dim → font_sm) is gone from that label
    assert cap.property("cls") is None


def test_progress_line_fixed_under_bit_perfect_lock_round37(
        win, qtbot):
    """Round 37: at first launch with Pure Direct the volume widgets
    are hidden by the bit-perfect lock; the old vertical anchor read
    their (hidden, invalid) geometry and pinned the progress area to
    the bar's BOTTOM edge. The seek line must stay on the fixed
    center (volume) row — IDENTICAL in both modes."""
    from PySide6.QtWidgets import QApplication as _QA
    app = _QA.instance()

    def pump(n=40):
        for _ in range(n):
            app.processEvents()

    win.resize(1600, 900)
    qtbot.wait(300)
    pump()
    bar = win.bar

    def seek_cy():
        return bar._mw.y() + bar.seek.y() + bar.seek.height() // 2

    base = seek_cy()
    # round 25 invariant holds (center of the volume row)
    vol_cy = bar._vol_line_y(bar.height())
    assert abs(base - vol_cy) <= 2, (base, vol_cy)

    # bit-perfect lock (what Pure Direct does at startup):
    bar.set_bit_perfect_lock(True)
    pump()
    qtbot.wait(150)
    pump()
    assert not bar.vol.isVisible() and bar.lblLocked.isVisible()
    after = seek_cy()
    assert after == base, (base, after)
    # NOT clamped to the bottom of the bar (the measured r37 bug:
    # y=81 of a 118px bar) — it sits on the center line. The bar is
    # a fixed 76px now (design-finish round 1) so the clearance
    # bound is the bar's own bottom padding, not the old 118px.
    assert abs(after - bar.height() // 2) <= 2
    assert bar._mw.y() <= bar.height() - bar._mw.height() - 8

    # unlocking (desktop) returns to the identical line
    bar.set_bit_perfect_lock(False)
    pump()
    qtbot.wait(150)
    pump()
    assert seek_cy() == base


def test_mode_lock_never_moves_right_group_batch7(win, qtbot):
    """Batch7 fix 1 (user: 「右側のコントロール群の位置と間隔が
    1pxもズレない」): the bit-perfect lock (what Pure Direct shows)
    swaps PAGES inside one fixed-width stack — the outer box of the
    volume group is identical in both states, therefore the DAC
    selector, the queue toggle, the centered progress area AND the
    header rows anchored to them (mode combo / OPT pill / gear)
    keep EXACTLY the same geometry across the swap."""
    win.resize(1600, 900)
    qtbot.wait(300)
    bar, hdr = win.bar, win.header
    assert bar.volStack.width() > 0

    def geo():
        return (
            bar.deviceCombo.x(), bar.deviceCombo.width(),
            bar.volStack.x(), bar.volStack.width(),
            bar.btnQueue.x(),
            bar._mw.x(), bar._mw.width(),
            hdr.modeCombo.x(), hdr.modeCombo.width(),
            hdr.btnSysOpt.x(), hdr.btnSysOpt.width(),
            hdr.btnSettings.x(),
        )

    base = geo()
    assert bar.volStack.currentIndex() == 0
    assert bar.vol.isVisible() and not bar.lblLocked.isVisible()
    bar.set_bit_perfect_lock(True)
    qtbot.wait(200)
    assert bar.volStack.currentIndex() == 1
    assert not bar.vol.isVisible() and bar.lblLocked.isVisible()
    got = geo()
    assert got == base, list(zip(base, got, strict=True))
    bar.set_bit_perfect_lock(False)
    qtbot.wait(200)
    assert geo() == base


def test_signal_path_semantics_live(win, qtbot, monkeypatch):
    """Round 25 semantics (user question, confirmed):
    IN  = the decoded source format,
    OUT = the output ENGINE — genuinely switches with the mode,
    DAC = the real device/wire format — follows the output selection.
    Verified against stub backends so it is deterministic offscreen."""
    class _Stub:
        def __init__(self, parts):
            self._p = parts

        def path_parts(self):
            return self._p

        def out_text(self):
            return " ".join(self._p)

    win.player.current = None
    win.player.live = False
    hdr = win.header
    # (a) live ALSA backend (Pure Direct playing)
    win.player.backend = _Stub(
        ("ALSA", "RME Babyface (hw:3,0) s32/44.1kHz [Bit-Perfect]"))
    win._refresh_path()
    qtbot.wait(150)
    assert hdr.path.chipOut.text() == "OUT: ALSA"
    assert "RME Babyface" in hdr.path.chipDac.text()
    assert "[Bit-Perfect]" in hdr.path.chipDac.text()
    # v1.5.2: Cover View pill shows format only (badgeOut hidden)
    assert win.direct.badgeOut.text() == "ALSA"
    assert not win.direct.badgeOut.isVisible()
    # (b) live PipeWire backend with the real sink name (Desktop)
    win.player.backend = _Stub(
        ("PipeWire", "alsa_output.usb-RME_Babyface "
         "float32/44.1kHz"))
    win._refresh_path()
    qtbot.wait(150)
    assert hdr.path.chipOut.text() == "OUT: PipeWire"
    assert "alsa_output.usb-RME_Babyface" in \
        hdr.path.chipDac.text()
    tag = ("[DSP active]" if win.player.bank.active
           else "[DSP bypassed]")
    assert tag in hdr.path.chipDac.text()
    # (c) mode switch while idle: OUT flips ALSA ⇄ PipeWire
    win.player.backend = None
    win._set_mode("pure")
    qtbot.wait(150)
    assert hdr.path.chipOut.text() == "OUT: ALSA"
    win._set_mode("desktop")
    qtbot.wait(150)
    assert hdr.path.chipOut.text() == "OUT: PipeWire"
    # (d) device selection updates the DAC chip immediately (the old
    # label stayed "default sink" forever — user report). Patched:
    # QMediaDevices follows pactl asynchronously; the unit of this
    # assertion is that _refresh_path consults the CURRENT sink name.
    from pure_player.core.backends import qt_output
    monkeypatch.setattr(qt_output, "current_sink_name",
                        lambda: "alsa_output.test-sink")
    win._select_device("pulse:alsa_output.test-sink")
    qtbot.wait(250)
    # v1.6.5: idle DAC chip shows "— [DSP ...]", physical sink lives in tooltip
    assert hdr.path.chipDac.text().startswith("DAC: — [DSP ")
    assert "test-sink" in hdr.path.chipDac.toolTip()


def test_player_bar_left_block_round35(win, qtbot):
    """Round 35 (user request): the bottom-left jacket / title /
    artist block must be one step larger — 64px square jacket,
    ~15-16px bold TEXT title, 13px TEXT_DIM artist with a real line
    gap, a wider title column (no needless cutoff). Design-finish
    round 1: the footer is a FIXED 76px line (user spec) — the 64px
    jacket and the 3 text lines still fit inside it, so the size
    assertions now check the 76px contract, not the old 118px bar."""
    win.resize(1600, 900)
    qtbot.wait(250)
    spec = win.spec
    assert spec.bar_h == 76
    assert win.bar.minimumHeight() == spec.bar_h
    assert win.bar.thumb.width() == int(64 * spec.factor)
    assert win.bar.thumb.height() == int(64 * spec.factor)
    ts = win.bar.lblTrack.styleSheet()
    as_ = win.bar.lblArtist.styleSheet()
    tsize = int(spec.font * 1.2)
    assert tsize >= 15, tsize          # user example: 15-16px @100%
    assert f"font-size:{tsize}px" in ts and "font-weight:700" in ts
    assert f"color:{S.TEXT}" in ts
    asize = int(spec.font * 1.1)
    assert f"font-size:{asize}px" in as_     # 1.1x (14px @100%, v1.7.1)
    assert f"color:{S.TEXT_DIM}" in as_
    # v1.8.1: balanced stretch spacing pins top(title)==top(jacket) and
    # bottom(artist)==bottom(jacket) with >=3px real vertical gap between lines
    gap1 = win.bar.lblAlbum.y() - (
        win.bar.lblTrack.y() + win.bar.lblTrack.height())
    gap2 = win.bar.lblArtist.y() - (
        win.bar.lblAlbum.y() + win.bar.lblAlbum.height())
    assert gap1 >= 3 and gap2 >= 3, (gap1, gap2)
    # a long title still gets a wide column (no hard cutoff at
    # 1600px: ~20 glyphs reserved; overflow degrades with …)
    win.bar.set_track(
        "Enter the长久名曲タイトル That Must Not Be Cut Off At All",
        "Some Artist Name With Length")
    qtbot.wait(250)
    assert win.bar.lblTrack.width() >= int(spec.font * 19)
    assert "…" in win.bar.lblTrack.text()  # graceful elide


def test_dac_combo_switch_updates_path_and_settings(win, qtbot,
                                                    monkeypatch):
    """Round 35 (user report): switching the bottom-right output
    combo to another device (e.g. HDA) changed NOTHING — neither the
    header `DAC:` chip nor the actual output. Now the choice must
    apply immediately: pactl routing in Desktop mode, the ALSA
    target in Pure Direct, the header chip (idle AND playing), the
    bottom combo row AND Settings ▸ 優先 DAC stay in sync (both
    directions)."""
    import subprocess

    from pure_player.core.backends import base as B
    from pure_player.core.backends.base import OutputDevice

    real_run = subprocess.run
    calls = []

    def fake_run(cmd, *a, **k):
        if isinstance(cmd, list) and \
                cmd[:2] == ["pactl", "set-default-sink"]:
            calls.append(list(cmd))
            return real_run("true", capture_output=True)
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(B, "sink_for_hw_id",
                        lambda hw: "alsa_output.pci-fake")
    monkeypatch.setattr(B, "hw_for_pulse_sink",
                        lambda s: "hw:7,0")
    from pure_player.core.backends import qt_output
    monkeypatch.setattr(
        qt_output, "current_sink_name",
        lambda: "alsa_output.pci-fake")
    fake = [
        OutputDevice("hw:1,0", "RME Fake One", "alsa-hw"),
        OutputDevice("hw:2,0", "HDA Fake Two", "alsa-hw"),
    ]
    monkeypatch.setattr(win.player, "alsa_devices", fake)
    win.player.devices = list(fake)
    win.bar.set_devices(win.player.devices, "hw:1,0")
    hdr = win.header
    win._set_mode("desktop")
    qtbot.wait(150)

    # (a) desktop: choosing the HDA row re-routes via pactl AND the
    # header chip + settings + player override follow immediately
    win.bar.deviceSelected.emit("hw:2,0")
    qtbot.wait(250)
    assert ["pactl", "set-default-sink",
            "alsa_output.pci-fake"] in calls
    assert win.settings.get("priority_dac") == "hw:2,0"
    assert win.player.device_override == "hw:2,0"
    assert "pci-fake" in hdr.path.chipDac.toolTip()
    # the bottom combo keeps showing the chosen row
    assert win.bar.deviceCombo.currentData() == "hw:2,0"

    # (b) idle + Pure Direct: the DAC chip shows the chosen ALSA
    # device instantly (user: 停止中でも即座)
    win._set_mode("pure")
    qtbot.wait(250)
    assert hdr.path.chipOut.text() == "OUT: ALSA"
    # v1.6.5: idle DAC chip shows "—"; chosen ALSA device & hw id live in tooltip
    assert hdr.path.chipDac.text() == "DAC: —"
    assert "HDA Fake Two" in hdr.path.chipDac.toolTip()
    assert "hw:2,0" in hdr.path.chipDac.toolTip()
    assert "[Bit-Perfect]" not in hdr.path.chipDac.toolTip()

    # (c) the Settings dialog mirrors the current choice…
    dlg = _open_settings(qtbot, win)
    assert dlg.cmbDac.currentData() == "hw:2,0"
    # (d) …and changing 優先 DAC there drives engine + combo back
    i = dlg.cmbDac.findData("hw:1,0")
    assert i >= 0
    dlg.cmbDac.setCurrentIndex(i)
    qtbot.wait(300)
    assert win.player.device_override == "hw:1,0"
    assert win.settings.get("priority_dac") == "hw:1,0"
    assert win.bar.deviceCombo.currentData() == "hw:1,0"
    assert "RME Fake One" in hdr.path.chipDac.toolTip()


def test_volume_persists_across_launch(demo_settings, demo_db,
                                       qtbot, monkeypatch):
    """User rule round 4: the launch volume is the last used value."""
    from pure_player.core import cd_drive
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False),
                    timeout=20000)
    assert w.bar.vol.value() == 80
    w.bar.vol.setValue(55)
    assert demo_settings.get("volume") == pytest.approx(0.55)
    w.close()
    w2 = MainWindow(demo_settings, demo_db,
                    demo_settings.get("music_root"))
    qtbot.addWidget(w2)
    assert w2.player.volume == pytest.approx(0.55)
    assert w2.bar.vol.value() == 55
    assert w2.bar.lblVol.text() == "55%"


def test_output_selector_defaults_to_dac(win, qtbot):
    """User report round 7: at startup the output combo landed on
    card index 0 (HDA Intel PCH). It must preselect the DAC (explicit
    priority_dac or the USB audio card, same rule as Pure Direct),
    and the box is a little wider.  Batch-1: the isolated bench has
    no real ALSA/pactl — inject the exact simulated machine the
    startup rule would see, and the same pick rule must select it."""
    combo = win.bar.deviceCombo
    assert combo.width() >= int(win.spec.font * 15)
    from pure_player.core.backends.base import OutputDevice, pick_usb_dac
    sim = [OutputDevice("hw:0,0", "HDA Intel PCH", "alsa-hw"),
           OutputDevice("hw:1,0", "RME Babyface Fake",
                        "alsa-hw-usb")]
    win.player.alsa_devices = sim
    win.player.devices = list(sim)
    dac = pick_usb_dac(win.player.devices)
    assert dac is not None and dac.id == "hw:1,0"
    win.bar.set_devices(win.player.devices, dac.id)
    assert combo.currentData() == "hw:1,0"
    win.player.alsa_devices = []
    win.player.devices = []


def test_align_settles_on_first_show(win, qtbot):
    """Round 9: the header columns must align with the bar right
    group WITHOUT any user resize — the first show needed one more
    (delayed) sync pass because the bar settles on a queued timer."""
    qtbot.wait(400)
    assert abs(win.header.btnSysOpt.x()
               - win.bar.opt_anchor_x()) <= 2
    assert abs(win.header.modeCombo.x()
               - win.bar.deviceCombo.x()) <= 2


def test_nav_segments_aligned_and_equal_width(win, qtbot):
    """Round 12: the LIBRARY/CONSOLE/PURE DIRECT boxes share one
    identical width and the LIBRARY box's left edge sits on the exact
    vertical line of the library page's "Cover size" caption."""
    from PySide6.QtCore import QPoint
    qtbot.wait(400)
    segs = win.header.view_btns
    ws = [b.width() for b in segs]
    assert len(set(ws)) == 1, ws
    assert ws[0] > 50 and segs[0].height() > 20
    # strictly ordered, no overlap
    assert segs[1].x() > segs[0].x() + ws[0] - 1
    assert segs[2].x() > segs[1].x() + ws[0] - 1
    cap = win.pageAlbums.coverCap
    gx = cap.mapTo(win.header, QPoint(0, 0)).x()
    assert abs(segs[0].x() - gx) <= 2, (segs[0].x(), gx)
    # still clear of the logo and the header path cluster
    assert segs[0].x() > win.header.logo.width()
    assert win.header.path.x() > segs[2].x() + segs[2].width()


def test_sidebar_fixed_top_band_survives_view_switch(win, qtbot):
    """Phase 2D-3 (round 25 のジャケット上端動的整列に代わる新仕様):
    サイドバー上部は own 固定構造（_fixed_top_pad）。ビュー切替
    (albums ↔ artists ↔ radio ↔ playlist) を繰り返しても Q 行〜
    LIBRARY 間の余白は一定で、LIBRARY 見出しは可視のまま隠れない。"""
    from PySide6.QtCore import QPoint
    qtbot.wait(500)
    side = win.sidebar
    tree = side.tree
    fixed = side._fixed_top_pad()
    assert side._topPad.height() == fixed

    pid = win.db.create_playlist("R4D Fixed Top")
    side.playlists.refresh()

    def lib_text_y():
        r = tree.visualItemRect(tree.topLevelItem(0))
        assert r.isValid()
        f0 = win.spec.font
        padq = int(f0 * 0.35)
        th = tree.fontMetrics().height()
        off = padq + max(0, (r.height() - 2 * padq - th) // 2)
        return tree.viewport().mapTo(win, r.topLeft()).y() + off

    base_y = lib_text_y()
    base_btn = side.btnSearch.mapTo(win, QPoint(0, 0))
    for key in ("artists", "albums", "radio"):
        _nav(win, key)
        qtbot.waitUntil(lambda k=key: win._view == k,
                       timeout=3000)
        qtbot.wait(150)
        assert side._topPad.height() == fixed
        assert abs(lib_text_y() - base_y) <= 1
        assert side.btnSearch.mapTo(win, QPoint(0, 0)) == base_btn
    side.playlists.playlistSelected.emit(pid)
    qtbot.waitUntil(lambda: win._view == "playlist", timeout=2000)
    qtbot.wait(150)
    assert side._topPad.height() == fixed
    assert abs(lib_text_y() - base_y) <= 1
    # LIBRARY 見出しは viewport 内に可視 — 行頭の itemAt が命中する
    r = tree.visualItemRect(tree.topLevelItem(0))
    vp = tree.viewport()
    assert r.isValid() and vp.rect().contains(r.topLeft())
    assert tree.itemAt(r.topLeft()) is tree.topLevelItem(0)
    # 拡大鏡の左端は LIBRARY テキスト左端と同一（同一 spec から算出）
    f = win.spec.font
    txt_x = (tree.viewport().mapTo(win, QPoint(0, 0)).x()
             + int(f * 0.35))
    btn_pt = side.btnSearch.mapTo(win, QPoint(0, 0))
    assert abs(btn_pt.x() - txt_x) <= 2, (btn_pt.x(), txt_x)
    # 拡大鏡は LIBRARY の上にあり、両者は固定予約帯に収まる
    assert lib_text_y() > base_btn.y() + side.btnSearch.height()


def _nav_row(w, key):
    tree = w.sidebar.tree
    for i in range(tree.topLevelItemCount()):
        top = tree.topLevelItem(i)
        for j in range(top.childCount()):
            c = top.child(j)
            if c.data(0, Qt.ItemDataRole.UserRole) == key:
                return c
    raise AssertionError(f"nav row {key} missing")


def test_nav_top_band_ignores_grid_scroll_and_view(win, qtbot):
    """Phase 2D-3 (round 33 のスクロールアンカー修正に代わる新仕様):
    _topPad は _fixed_top_pad() の固定高さになった — アルバムグリッド
    をスクロールしても、ビュー切替 (albums ↔ artists ↔ radio) を
    繰り返しても、サイドバー上部の余白は一切動かず LIBRARY 見出しは
    可視のまま保たれる。"""
    from PySide6.QtCore import QPoint
    qtbot.wait(500)
    side = win.sidebar
    tree = side.tree
    grid = win.pageAlbums.grid
    assert grid.model().rowCount() > 0
    fixed = side._fixed_top_pad()

    def lib_text_y():
        r = tree.visualItemRect(tree.topLevelItem(0))
        top = tree.viewport().mapTo(win, r.topLeft()).y()
        f0 = win.spec.font
        padq = int(f0 * 0.35)
        th = tree.fontMetrics().height()
        off = padq + max(0, (r.height() - 2 * padq - th) // 2)
        return top + off

    base = lib_text_y()
    grid.verticalScrollBar().setValue(200)
    qtbot.wait(150)
    win._sync_nav_align()          # スクロール中の再実行も冪等
    qtbot.wait(100)
    assert side._topPad.height() == fixed
    assert abs(lib_text_y() - base) <= 1
    for key in ("artists", "albums", "radio"):
        _nav(win, key)
        qtbot.waitUntil(lambda k=key: win._view == k,
                       timeout=3000)
        qtbot.wait(120)
        assert side._topPad.height() == fixed
        assert abs(lib_text_y() - base) <= 1
    # LIBRARY テキストはアイコン行の下にあり、viewport 内で隠れない
    btn = side.btnSearch.mapTo(win, QPoint(0, 0))
    assert lib_text_y() > btn.y() + side.btnSearch.height()
    r = tree.visualItemRect(tree.topLevelItem(0))
    vp = tree.viewport()
    assert r.isValid() and vp.rect().contains(r.topLeft())
    assert tree.itemAt(r.topLeft()) is tree.topLevelItem(0)


def test_nav_playlist_selection_is_exclusive(win, qtbot):
    """Round 33 (user screenshot): while a Playlist page is shown,
    the previously-selected LIBRARY row must NOT stay highlighted
    (two rows looked active at once). Conversely, navigating via
    the tree clears the playlist row's selection."""
    pid = win.db.create_playlist("R33 Mutual")
    win.sidebar.playlists.refresh()
    win.sidebar.playlists.playlistSelected.emit(pid)
    qtbot.wait(120)
    assert win._view == "playlist"
    tree = win.sidebar.tree
    assert tree.currentItem() is None
    assert not tree.selectedItems()
    _nav(win, "artists")
    qtbot.wait(120)
    assert win._view == "artists"
    assert win.sidebar.playlists.currentItem() is None
    assert not win.sidebar.playlists.selectedItems()


def test_nav_click_current_row_switches_from_playlist(win, qtbot):
    """Round 33 (user report): with a Playlist open and Albums still
    the tree's current item, a click on "Albums" emitted NOTHING
    (currentItemChanged never fires for an already-current row) —
    the view stayed on the playlist. itemPressed must carry such a
    click through; a genuine mouse click must switch the view."""
    from PySide6.QtTest import QTest
    pid = win.db.create_playlist("R33 Click")
    win.sidebar.playlists.playlistSelected.emit(pid)
    qtbot.wait(120)
    assert win._view == "playlist"
    tree = win.sidebar.tree
    row = _nav_row(win, "albums")
    # simulate a stale current WITHOUT going through _open_playlist
    # (e.g. the keyboard had selected it earlier)
    tree.blockSignals(True)
    tree.setCurrentItem(None)
    tree.setCurrentItem(row)
    tree.blockSignals(False)
    assert win._view == "playlist"
    vp = tree.viewport()
    QTest.mouseClick(vp, Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier,
                     tree.visualItemRect(row).center())
    qtbot.waitUntil(lambda: win._view == "albums", timeout=2000)
    assert win.lib.currentWidget() is win.pageAlbums


def test_sidebar_selection_has_no_palette_lines(win, qtbot):
    """Round 14: selecting any sidebar nav entry must draw only the
    flat SURFACE row (amber text) — no palette-blue line/bar and no
    amber border-left bar at the row edges. Measured Qt QSS quirk:
    border-left (and even a bare border-radius) on ::item drew blue
    (#308cc6, the palette highlight) corners/edges for the row."""
    from PySide6.QtTest import QTest
    QTest.qWaitForWindowExposed(win)

    def blue_pixels(img, x0, x1, y0, y1):
        bad = []
        for y in range(max(0, y0), min(img.height(), y1)):
            for x in range(max(0, x0), min(img.width(), x1)):
                c = img.pixelColor(x, y)
                if (abs(c.red() - 0x30) < 40
                        and abs(c.green() - 0x8C) < 40
                        and abs(c.blue() - 0xC6) < 40):
                    bad.append((x, y))
        return bad

    tree = win.sidebar.tree
    w = tree.width()
    for idx in (0, 1, 2):
        it = tree.topLevelItem(0).child(idx)
        tree.setCurrentItem(it)
        qtbot.wait(120)
        img = tree.grab().toImage()
        r = tree.visualItemRect(it)
        strip = (blue_pixels(img, 0, 8, r.top() - 3,
                             r.bottom() + 4)
                 + blue_pixels(img, w - 8, w, r.top() - 3,
                               r.bottom() + 4))
        assert not strip, (idx, strip[:6])


def test_nav_segment_frame_colors(win, qtbot):
    """Round 13: unselected nav segments show a #1F2229 framed
    interior with a #2A2E37 border (user rule, refined same day),
    while the checked segment keeps its existing amber styling."""
    from PySide6.QtGui import QColor
    from PySide6.QtTest import QTest
    QTest.qWaitForWindowExposed(win)

    def near(c, hexc, tol=40):
        t = QColor(hexc)
        return (abs(c.red() - t.red()) <= tol
                and abs(c.green() - t.green()) <= tol
                and abs(c.blue() - t.blue()) <= tol)

    b = win.header.vbtn_eq
    assert not b.isChecked()
    img = b.grab().toImage()
    mid_y = b.height() // 2
    assert any(near(img.pixelColor(x, mid_y), "#2A2E37")
               for x in range(0, 4)), "no border found"
    assert not any(near(img.pixelColor(x, mid_y), "#8E95A5", 30)
                   for x in range(0, 6)), "old dim border still on"
    assert near(img.pixelColor(6, mid_y), "#1F2229", 12), "fill"
    sel = win.header.vbtn_library
    assert sel.isChecked()
    simg = sel.grab().toImage()
    assert any(near(simg.pixelColor(x, sel.height() // 2), S.ACCENT)
               for x in range(0, 4)), "checked border lost"


def test_volume_bar_fill_reaches_right_edge(win, qtbot):
    """Round 10: the filled (accent) part of the volume bar must
    extend to the right edge of the handle when at 100% — the
    stylesheet default stopped at the handle's LEFT edge, making the
    bar look short of the gear column it aligns with."""
    from PySide6.QtTest import QTest
    QTest.qWaitForWindowExposed(win)
    v = win.bar.vol
    v.setValue(100)
    qtbot.wait(80)
    img = v.grab().toImage()
    # just left of the handle = accent, not groove gray
    col = img.pixelColor(v.width() - 10, v.height() // 2)
    assert col.name().lower() == S.ACCENT.lower(), col.name()


def test_artists_round15_banner_all_and_columns(win, qtbot):
    """Round 15: Artists page — 8 columns with the default order,
    Title/Artist/AlbumTitle equal widths, ALL pseudo-card leading
    the grid (ALL = every album of the artist in jacket order),
    banner shows Albums + bold amber title, no inline card,
    alternating row colors, CueSheet/WAVE file types + kbps."""
    from PySide6.QtCore import QPoint

    from pure_player.ui import styles as S
    win.show_view("artists")
    qtbot.wait(150)
    page = win.pageArtists
    # banner exists with the header color scheme
    assert page.banner.findChild(QLabel, "artistBannerHead")
    assert page.banner.property("cls") == "hsec"
    # select the demo artist with the CUE image album
    row = None
    for i in range(page.artistList.count()):
        if page.artistList.item(i).text() == "Pure Demo Artist":
            row = i
            break
    assert row is not None
    page.artistList.setCurrentRow(row)
    qtbot.wait(200)
    gp = page.gridPage
    # ALL card leads the grid
    assert gp.model.index(0, 0).data(
        Qt.ItemDataRole.UserRole + 1).get("all") is True
    # default = ALL → all albums' tracks, banner shows no title
    assert page.bannerTitle.text() == ""
    total = sum(len(win.db.album_tracks(a["id"]))
                for a in win.db.artist_albums("Pure Demo Artist"))
    assert page.tracks.rowCount() == total
    # top of artist list aligns with top of the jacket grid
    ay = page.artistList.mapTo(win, QPoint(0, 0)).y()
    gy = gp.grid.mapTo(win, QPoint(0, 0)).y()
    assert abs(ay - gy) <= 2, (ay, gy)
    # columns + equal widths
    hdr = page.tracks.horizontalHeader()
    labels = [page.tracks.horizontalHeaderItem(c).text()
              for c in range(8)]
    assert labels == ["# ", "Title", "Artist", "AlbumTitle",
                      "Time", "Format", "Bitrate", "FileType"]
    assert hdr.sectionsClickable()
    w1 = page.tracks.columnWidth(1)
    assert w1 == page.tracks.columnWidth(2)
    assert w1 == page.tracks.columnWidth(3)
    assert w1 >= int(win.spec.font * 10)
    # CueSheet + bitrate (24bit/44.1k/2ch → 2116 kbps)
    first = page.tracks.item(0, 7).text()
    assert first == "CueSheet"
    assert page.tracks.item(0, 6).text() == "2116 kbps"
    # alternating row colors (row0 even, row1 lifted odd stripe)
    assert page.tracks.item(0, 1).background().color().name(
    ).lower() == S.ROW_EVEN.lower()
    assert page.tracks.item(1, 1).background().color().name(
    ).lower() == S.ROW_ODD.lower()
    # select a specific album card → only its tracks + amber title
    album_row = None
    for i in range(1, gp.model.rowCount()):
        d = gp.model.index(i, 0).data(Qt.ItemDataRole.UserRole + 1)
        if not d.get("all"):
            album_row = i
            album = d
            break
    gp.grid.setCurrentIndex(gp.model.index(album_row, 0))
    gp._selected(gp.model.index(album_row, 0))
    qtbot.wait(120)
    assert page.bannerTitle.text() == album["title"]
    assert page.tracks.rowCount() == album["ntracks"]
    # no inline panel in the artists grid page
    assert gp.inline is None


def test_artists_playing_row_green_and_col_widths_persist(
        win, qtbot, demo_settings, tmp_path, demo_root):
    """Round 15: the playing track's row shows ▶ + SUCCESS (#34D399)
    full-row text, moves with next_track, resets on stop; user column
    widths persist to a new session."""
    from pure_player.ui import styles as S
    from pure_player.ui.main_window import MainWindow as MW
    root, music = demo_root
    win.show_view("artists")
    qtbot.wait(120)
    page = win.pageArtists
    for i in range(page.artistList.count()):
        if page.artistList.item(i).text() == "Pure Demo Artist":
            page.artistList.setCurrentRow(i)
            break
    qtbot.wait(200)
    items = page.tracks.items
    win._play_items(items, 0)
    qtbot.waitUntil(
        lambda: page.tracks.row_mark_state(0) == ("playing", S.SUCCESS))
    assert page.tracks.item(0, 0).text() == "01"
    for c in range(8):
        col = page.tracks.item(0, c).foreground().color()
        assert col.name().lower() == S.SUCCESS.lower(), (c, col)
    win.player.next_track()
    qtbot.waitUntil(
        lambda: page.tracks.row_mark_state(1) == ("playing", S.SUCCESS))
    assert page.tracks.row_mark_state(0)[0] == ""
    assert page.tracks.item(0, 0).text() == "01"
    assert page.tracks.item(1, 0).text() == "02"
    fg0 = page.tracks.item(0, 1).foreground().color()
    assert fg0.name().lower() != S.SUCCESS.lower()
    win.player.stop()
    qtbot.wait(150)
    assert page.tracks.row_mark_state(1)[0] == ""
    # column width persistence across a second session
    hdr = page.tracks.horizontalHeader()
    hdr.resizeSection(1, 300)
    hdr.resizeSection(4, 80)
    qtbot.wait(100)
    stored = demo_settings.get("track_col_widths")
    assert isinstance(stored, list) and len(stored) == 8
    assert stored[1] == 300
    win2 = MW(demo_settings, win.db, music)
    win2.resize(1400, 900)
    win2.show()
    qtbot.addWidget(win2)
    win2.show_view("artists")
    qtbot.wait(250)
    assert win2.pageArtists.tracks.columnWidth(1) == 300
    assert win2.pageArtists.tracks.columnWidth(4) == 80
    win2.close()


def test_jacket_playmark_hover_press_and_green(win, qtbot):
    """Round 16: hovering an album jacket shows a play mark at its
    lower-right inside (gear-sized, #8E95A5); pressing it starts
    playback (green #34D399 while playing); a normal card click
    still just selects; ALL cards get no mark."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QColor, QHoverEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from pure_player.ui import styles as S
    from pure_player.ui.library_view import JacketDelegate as JD
    albums = list(win.db.albums())[:4]
    win.pageAlbums.load(albums, "4 albums")
    qtbot.wait(250)
    gp = win.pageAlbums
    vp = gp.grid.viewport()
    idx = gp.model.index(0, 0)
    rect = gp.grid.visualRect(idx)
    assert rect.isValid() and rect.width() > 50
    cx, cy, d = JD.mark_geo(rect, win.spec)
    want = int(win.spec.btn_h * 1.25)
    assert abs(d - want) <= 2, (d, want)
    assert (rect.x() < cx < rect.right()) and \
        (rect.y() < cy < rect.bottom())

    def send(typ, pos, button=Qt.MouseButton.NoButton):
        g = vp.mapToGlobal(pos)
        e = QMouseEvent(typ, pos.toPointF(), g, button,
                       Qt.MouseButton.NoButton,
                       Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(vp, e)

    def mark_counts():
        img = vp.grab().toImage()
        out = {"dim": 0, "green": 0}
        for yy in range(max(0, cy - d // 2),
                        min(img.height(), cy + d // 2 + 1)):
            for xx in range(max(0, cx - d // 2),
                            min(img.width(), cx + d // 2 + 1)):
                c = img.pixelColor(xx, yy)
                for key, hx in (("dim", S.TEXT_DIM),
                                ("green", S.SUCCESS)):
                    t = QColor(hx)
                    if (abs(c.red() - t.red()) <= 30
                            and abs(c.green() - t.green()) <= 30
                            and abs(c.blue() - t.blue()) <= 30):
                        out[key] += 1
        return out

    states: list = []
    win.player.stateChanged.connect(states.append)
    # no hover → no mark
    assert mark_counts() == {"dim": 0, "green": 0}
    # hover → gray mark
    send(QEvent.Type.MouseMove, QPoint(cx, cy))
    qtbot.wait(150)
    assert mark_counts()["dim"] >= 8
    # press the mark → play; the track list switches to this album
    # (inline panel), round 17
    send(QEvent.Type.MouseButtonPress, QPoint(cx, cy),
         Qt.MouseButton.LeftButton)
    send(QEvent.Type.MouseButtonRelease, QPoint(cx, cy),
         Qt.MouseButton.LeftButton)
    qtbot.wait(300)
    assert "playing" in states, states
    assert gp.inline.isVisible()
    assert gp.inlineTitle.text() == albums[0]["title"]
    # while playing: the mark is green (still under the cursor)
    qtbot.waitUntil(lambda: mark_counts()["green"] >= 8,
                    timeout=2000)
    # normal click elsewhere on the card → select only
    before = list(states)
    send(QEvent.Type.MouseButtonPress,
         QPoint(rect.x() + 20, rect.y() + 20),
         Qt.MouseButton.LeftButton)
    send(QEvent.Type.MouseButtonRelease,
         QPoint(rect.x() + 20, rect.y() + 20),
         Qt.MouseButton.LeftButton)
    qtbot.wait(250)
    assert states == before  # no new playback
    assert gp.inline.isVisible()
    win.player.stop()
    qtbot.wait(200)
    # leave → no mark (green gone after stop)
    e = QHoverEvent(QEvent.Type.Leave, QPointF(-5, -5),
                    QPointF(-5, -5))
    QApplication.sendEvent(vp, e)
    qtbot.wait(150)
    assert mark_counts() == {"dim": 0, "green": 0}


def test_selected_album_play_and_shuffle_start(win, qtbot):
    """Round 17: with an album selected and nothing queued, the
    player-bar PLAY starts that album; pressing SHUFFLE starts
    playback without pressing PLAY."""
    albums = list(win.db.albums())[:3]
    win.show_view("albums")
    win.pageAlbums.load(albums, "3 albums")
    qtbot.wait(250)
    gp = win.pageAlbums
    # select (single click, not the mark) → remember
    idx = gp.model.index(0, 0)
    gp._selected(idx)
    qtbot.wait(150)
    assert win._selected_album is not None
    assert win.player.queue == []
    win._selected_album = dict(albums[0])
    win.player.set_queue([], 0)
    # PLAY on the bar starts the selected album
    _click(qtbot, win, "btnPlay")
    qtbot.wait(250)
    assert len(win.player.queue) == albums[0]["ntracks"]
    assert win.player.is_running()
    win.player.stop()
    qtbot.wait(150)
    assert not win.player.is_running()


def test_selected_album_shuffle_starts(win, qtbot):
    """Round 17: SHUFFLE alone starts playback of the selected
    album (shuffle mode on)."""
    albums = list(win.db.albums())[:3]
    win.pageAlbums.load(albums, "3 albums")
    qtbot.wait(250)
    gp = win.pageAlbums
    gp._selected(gp.model.index(1, 0))
    qtbot.wait(150)
    win.player.set_queue([], 0)
    _click(qtbot, win, "btnShuffle")
    qtbot.wait(300)
    assert win.player.shuffle is True
    assert win.player.is_running()
    assert len(win.player.queue) == albums[1]["ntracks"]
    win.player.stop()


def test_playback_switches_immediately(win, qtbot):
    """Round 17: double-clicking another track while playing, or
    pressing another album's jacket play-mark, starts it AT ONCE
    (no waiting for the current track to finish); the visible track
    list follows the playing album."""
    from PySide6.QtCore import QEvent, QPoint, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from pure_player.ui.library_view import JacketDelegate as JD
    allal = list(win.db.albums())
    a = next(x for x in allal if x["ntracks"] >= 2)
    b = next(x for x in allal if x["id"] != a["id"])
    albums = [a, b]
    assert len(albums) >= 2
    win.show_view("albums")
    win.pageAlbums.load(albums, "2 albums")
    qtbot.wait(250)
    gp = win.pageAlbums
    vp = gp.grid.viewport()

    def send(typ, pos, button=Qt.MouseButton.NoButton):
        g = vp.mapToGlobal(pos)
        e = QMouseEvent(typ, pos.toPointF(), g, button,
                       Qt.MouseButton.NoButton,
                       Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(vp, e)

    # start album A via its jacket mark
    idxA = gp.model.index(0, 0)
    rectA = gp.grid.visualRect(idxA)
    cxA, cyA, dA = JD.mark_geo(rectA, win.spec)
    send(QEvent.Type.MouseMove, QPoint(cxA, cyA))
    send(QEvent.Type.MouseButtonPress, QPoint(cxA, cyA),
         Qt.MouseButton.LeftButton)
    send(QEvent.Type.MouseButtonRelease, QPoint(cxA, cyA),
         Qt.MouseButton.LeftButton)
    # batch-1 flakiness fix: no fixed sleeps — wait on STATE
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.album == a["title"],
        timeout=8000)
    t0 = win.player.current.title
    win.player.next_track()  # stay in album A but move off track 1
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.album == a["title"]
        and win.player.current.title != t0,
        timeout=8000)
    first_title = win.player.current.title if win.player.current \
        else ""
    assert first_title and win.player.is_running()
    # now press album B's jacket mark WHILE playing → immediate
    idxB = gp.model.index(1, 0)
    rectB = gp.grid.visualRect(idxB)
    cxB, cyB, dB = JD.mark_geo(rectB, win.spec)
    send(QEvent.Type.MouseButtonPress, QPoint(cxB, cyB),
         Qt.MouseButton.LeftButton)
    send(QEvent.Type.MouseButtonRelease, QPoint(cxB, cyB),
         Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.title != first_title, timeout=8000)
    assert win.player.current.album == albums[1]["title"]
    assert gp.inlineTitle.text() == albums[1]["title"]
    assert win.pageAlbums.tracks.rowCount() == \
        len(win.db.album_tracks(albums[1]["id"]))
    # double-click another track of a DIFFERENT album → immediate
    from pure_player.core import library_db as _ldb
    itemsB = [_ldb.row_to_ref(r).ref_json()
              for r in win.db.album_tracks(albums[0]["id"])]
    win.pageAlbums.tracks.set_items(itemsB)
    row = 1 if len(itemsB) > 1 else 0
    win.pageAlbums.tracks.playRequested.emit(itemsB, row)
    # batch-1 flakiness fix: wait on the actual switch, not a fixed
    # 200 ms (the switch is immediate by design but the queued
    # signal + chunk boundary take a little longer under load)
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.title == itemsB[row]["title"],
        timeout=8000)
    cur = win.player.current
    assert cur is not None and cur.title == itemsB[row]["title"]
    win.player.stop()


def test_stale_queue_not_replayed_after_selecting_other(win,
                                                        qtbot):
    """STOP an album, select ANOTHER album, press PLAY → the newly
    selected album must start, not the stale queue of the first
    (measured user report)."""
    allal = list(win.db.albums())
    a = next(x for x in allal if x["ntracks"] >= 1)
    b = next(x for x in allal if x["id"] != a["id"])
    win.show_view("albums")
    win.pageAlbums.load([a, b], "2 albums")
    qtbot.wait(250)
    # play A, then STOP
    win._play_album(dict(a))
    qtbot.wait(250)
    assert win.player.current is not None
    win.player.stop()
    qtbot.wait(200)
    assert win.player.queue  # stale queue of A intentionally kept
    # select B by clicking its card (not the play mark)
    gp = win.pageAlbums
    idxB = gp.model.index(1, 0)
    gp._selected(idxB)
    qtbot.wait(150)
    assert win._selected_album["id"] == b["id"]
    # player-bar PLAY must start B, not the leftover A queue
    _click(qtbot, win, "btnPlay")
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.album_id == b["id"], timeout=2000)
    assert len(win.player.queue) == b["ntracks"]
    win.player.stop()
    # same selection + STOP again + SHUFFLE → B starts shuffled,
    # never the stale queue of A
    _click(qtbot, win, "btnShuffle")
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.album_id == b["id"], timeout=2000)
    win.player.stop()


def test_hover_jacket_prefetches_album(win, qtbot):
    """Hovering a jacket (≥400ms steady) must prefetch that
    album's first WAV into the RAM cache so clicking its play-mark
    starts without the cold-decode lag (round 19)."""
    from PySide6.QtCore import QEvent, QPoint, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    allal = list(win.db.albums())
    win.show_view("albums")
    win.pageAlbums.load(allal, "albums")
    qtbot.wait(300)
    gp = win.pageAlbums
    vp = gp.grid.viewport()
    idx = gp.model.index(2, 0)
    r = gp.grid.visualRect(idx)
    p = QPoint(r.x() + r.width() // 2, r.y() + r.height() // 2)
    g = vp.mapToGlobal(p)
    e = QMouseEvent(QEvent.Type.MouseMove, p.toPointF(), g,
                   Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                   Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(vp, e)
    d = gp.model.data(idx, Qt.ItemDataRole.UserRole + 1)
    from pure_player.core import library_db as _ldb
    first = _ldb.row_to_ref(
        list(win.db.album_tracks(d["id"]))[0])
    # wait for the FULL completion of the prefetch worker: the
    # cache put happens microseconds before its _prefetch.pop, so
    # polling only the cache races under load (measured flake,
    # full-suite 2026-12-02)
    def done() -> bool:
        cached = win.player._image_cache.get(
            first.file_path) is not None
        return cached and first.file_path not in win.player._prefetch

    qtbot.waitUntil(done, timeout=3000)
    # play-mark press now hits the cache (no _prefetch pending)
    assert first.file_path not in win.player._prefetch


def test_hover_lights_whole_track_row(win, qtbot):
    """Round 20: hovering ANY column (e.g. Artist) must highlight
    the WHOLE row (#,Title,…,FileType) in SURFACE, not just the
    cell under the cursor; leaving restores the striped pattern."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from pure_player.ui import styles as S
    albums = list(win.db.albums())
    next(a for a in albums if a["ntracks"] >= 2)
    win.show_view("artists")
    qtbot.wait(150)
    ap = win.pageArtists
    row = None
    for i in range(ap.artistList.count()):
        if ap.artistList.item(i).text() == "Pure Demo Artist":
            row = i
            break
    assert row is not None
    ap.artistList.setCurrentRow(row)
    qtbot.wait(250)
    tbl = ap.tracks
    assert tbl.rowCount() >= 2

    def move(row, col):
        r = tbl.visualItemRect(tbl.item(row, col))
        p = QPoint(r.center().x(), r.center().y())
        vp = tbl.viewport()
        g = vp.mapToGlobal(p)
        e = QMouseEvent(QEvent.Type.MouseMove, p.toPointF(), g,
                       Qt.MouseButton.NoButton,
                       Qt.MouseButton.NoButton,
                       Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(vp, e)

    # hover over the Artist column of row 1 → every cell of row 1
    move(1, 2)
    qtbot.wait(100)
    assert tbl._hover_row == 1
    for col in range(len(tbl.COLS)):
        bg = tbl.item(1, col).background()
        assert bg.color().name().lower() == S.ROW_LIT.lower(), (
            col, bg.color().name())
    # row 0 keeps its alternating color (ROW_EVEN)
    assert (tbl.item(0, 0).background().color().name().lower()
            == S.ROW_EVEN.lower())
    # moving within the row keeps it lit; Leave restores stripes
    move(1, 6)
    assert (tbl.item(1, 0).background().color().name().lower()
            == S.ROW_LIT.lower())
    vp = tbl.viewport()
    from PySide6.QtCore import QEvent as QE
    e = QMouseEvent(QE.Type.Leave, QPointF(vp.width() - 2,
                                          vp.height() - 2),
                   vp.mapToGlobal(QPoint(vp.width() - 2,
                                        vp.height() - 2)),
                   Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                   Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(vp, e)
    qtbot.wait(50)
    assert tbl._hover_row == -1
    assert (tbl.item(1, 0).background().color().name().lower()
            == S.ROW_ODD.lower())


def test_row_selection_uses_app_colors(win, qtbot):
    """Regression (round 20): selecting a track row (click /
    keyboard / selectRow) must recolor the whole row via item
    roles — SURFACE background + ACCENT text — so the delegate
    renders the app palette, never highlight blue."""
    win.show_view("artists")
    qtbot.wait(150)
    ap = win.pageArtists
    row = None
    for i in range(ap.artistList.count()):
        if ap.artistList.item(i).text() == "Pure Demo Artist":
            row = i
            break
    ap.artistList.setCurrentRow(row)
    qtbot.wait(250)
    from pure_player.ui import styles as S
    tbl = ap.tracks
    assert tbl.rowCount() >= 3
    tbl.selectRow(2)
    qtbot.wait(100)
    assert tbl._sel_rows == {2}
    for col in range(len(tbl.COLS)):
        wi = tbl.item(2, col)
        assert wi.background().color().name().lower() == \
            S.ROW_LIT.lower()
        assert wi.foreground().color().name().lower() == \
            S.ACCENT.lower()
    # moving the selection to an odd row: the old row goes back to
    # its stripe color (ROW_EVEN for even), the new one lights up
    tbl.selectRow(1)
    qtbot.wait(100)
    assert tbl.item(2, 0).background().color().name().lower() == \
        S.ROW_EVEN.lower()
    assert tbl.item(1, 0).background().color().name().lower() == \
        S.ROW_LIT.lower()
    assert tbl.item(2, 1).foreground().color().name().lower() == \
        "#eceef2"


def test_vinyl_placeholder_unit():
    """Round 21: the shared vinyl-record placeholder (same art as
    pure_ripper/pure_vinyl CoverArtFrame) — dark disc, groove rings,
    amber label with a spindle hole — renders via
    JacketDelegate._draw_vinyl."""
    from PySide6.QtGui import QColor, QImage, QPainter

    from pure_player.ui.library_view import JacketDelegate as JD
    img = QImage(200, 200, QImage.Format.Format_RGB32)
    img.fill(QColor("#1F2229"))
    p = QPainter(img)
    JD._draw_vinyl(p, 0, 0, 200)
    p.end()
    c = QColor(img.pixelColor(108, 100))  # label ring (hole r=4)
    assert c.name().lower() == "#d4a359"
    disc = QColor(img.pixelColor(100, 100 - 50))  # inside disc
    assert disc.name().lower() == "#171a20"
    outside = QColor(img.pixelColor(5, 5))
    assert outside.name().lower() == "#1f2229"


def test_missing_jacket_shows_vinyl(win, qtbot):
    """Albums without cover art must show the vinyl placeholder,
    not an empty box (user rule round 21)."""
    from PySide6.QtGui import QColor

    from pure_player.ui import styles as S
    albums = list(win.db.albums())
    target = albums[0]
    win.db.db.execute(
        "UPDATE albums SET cover_path='' WHERE id=?",
        (target["id"],))
    win.db.db.commit()
    fresh = [dict(a) for a in win.db.albums()]
    win.show_view("albums")
    win.pageAlbums.load(fresh, "albums")
    qtbot.wait(300)
    idx = next(
        i for i in range(win.pageAlbums.model.rowCount())
        if (win.pageAlbums.model.data(
            win.pageAlbums.model.index(i, 0),
            Qt.ItemDataRole.UserRole + 1) or {}).get("id")
        == target["id"])
    model = win.pageAlbums.model
    rect = win.pageAlbums.grid.visualRect(model.index(idx, 0))
    shot = win.pageAlbums.grab().toImage()
    sp = win.spec
    from PySide6.QtCore import QPoint as _QP
    base = win.pageAlbums.grid.mapTo(win.pageAlbums, _QP(0, 0))
    cx = base.x() + rect.x() + 10 + (sp.cover - 20) // 2
    cy = base.y() + rect.y() + 10 + (sp.cover - 20) // 2
    dpr = shot.width() / win.pageAlbums.width()
    # sample on the label (the spindle hole sits exactly at center)
    lab = QColor(shot.pixelColor(int((cx + 12) * dpr),
                                 int(cy * dpr)))
    assert lab.name().lower() == S.ACCENT.lower(), lab.name()


def test_all_card_hover_mark_and_play(win, qtbot):
    """Round 21: the Artists ALL card gets the hover play-mark too;
    pressing it starts every track currently listed for the artist."""
    from PySide6.QtCore import QEvent, QPoint, Qt
    from PySide6.QtGui import QColor, QMouseEvent
    from PySide6.QtWidgets import QApplication

    from pure_player.ui.library_view import JacketDelegate as JD
    win.show_view("artists")
    qtbot.wait(150)
    ap = win.pageArtists
    row = None
    for i in range(ap.artistList.count()):
        if ap.artistList.item(i).text() == "Pure Demo Artist":
            row = i
            break
    ap.artistList.setCurrentRow(row)
    qtbot.wait(250)
    gp = ap.gridPage
    vp = gp.grid.viewport()
    idx0 = gp.model.index(0, 0)
    assert gp.model.data(idx0, Qt.ItemDataRole.UserRole + 1)\
        .get("all") is True
    rect = gp.grid.visualRect(idx0)
    cx, cy, d = JD.mark_geo(rect, win.spec)
    p = QPoint(cx, cy)
    g = vp.mapToGlobal(p)

    def send(typ, btn=Qt.MouseButton.NoButton):
        e = QMouseEvent(typ, p.toPointF(), g, btn,
                       Qt.MouseButton.NoButton,
                       Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(vp, e)

    send(QEvent.Type.MouseMove)
    qtbot.wait(120)
    assert gp.hover_row == 0
    # mark pixels present in TEXT_DIM gray inside the mark disc
    # (viewport grab = same coordinate system as visualRect)
    shot = vp.grab().toImage()
    found = 0
    from pure_player.ui import styles as S
    tcol = QColor(S.TEXT_DIM)
    for yy in range(max(0, cy - d // 2),
                    min(shot.height(), cy + d // 2 + 1)):
        for xx in range(max(0, cx - d // 2),
                        min(shot.width(), cx + d // 2 + 1)):
            c = shot.pixelColor(xx, yy)
            if (abs(c.red() - tcol.red()) <= 30
                    and abs(c.green() - tcol.green()) <= 30
                    and abs(c.blue() - tcol.blue()) <= 30):
                found += 1
    assert found >= 8, found
    # press the mark → the whole artist list starts
    send(QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton)
    send(QEvent.Type.MouseButtonRelease, Qt.MouseButton.LeftButton)
    qtbot.wait(300)
    expected = ap.tracks.rowCount()
    assert expected >= 2
    assert len(win.player.queue) == expected
    win.player.stop()


def test_choose_artist_hint(win, qtbot):
    """Round 21: opening the Artists view with nothing selected
    shows a quiet 'Choose Artist' centered over the jacket/track
    area; selecting an artist hides it."""
    win.show_view("artists")
    qtbot.wait(200)
    ap = win.pageArtists
    assert ap.chooseHint.text() == "Choose Artist"
    assert ap.chooseHint.isVisible()
    hint = ap.chooseHint
    # (hint is a child of the right container → local coordinates)
    assert hint.width() >= ap._right.width() - 8
    assert abs(hint.x() + hint.width() // 2
               - ap._right.width() // 2) <= 4
    # it spans the area below the banner (jacket + track list)
    assert hint.y() >= ap.banner_h
    assert hint.y() + hint.height() >= \
        ap._right.height() - 16
    row = None
    for i in range(ap.artistList.count()):
        if ap.artistList.item(i).text() == "Pure Demo Artist":
            row = i
            break
    ap.artistList.setCurrentRow(row)
    qtbot.wait(150)
    assert not ap.chooseHint.isVisible()


def test_play_button_crystal_sphere(win, qtbot):
    """Round 22: the play button is a crystal ball — circular with
    transparent corners, glossy 3D shading (upper-left highlight,
    dark lower rim), amber while stopped/paused and green while
    playing (user colour rule)."""
    btn = win.bar.btnPlay
    assert btn.width() == btn.height()
    from PySide6.QtGui import QColor
    qtbot.wait(150)
    img = btn.grab().toImage()
    w = btn.width()
    # corners outside the sphere stay unpainted (transparent)
    assert img.pixelColor(1, 1).alpha() < 40
    assert img.pixelColor(w - 2, 1).alpha() < 40
    base = QColor(S.ACCENT)
    px = img.pixelColor(w // 2, int(w * 0.62))
    assert abs(px.red() - base.red()) <= 60
    assert abs(px.green() - base.green()) <= 60

    def lum(x, y):
        c = img.pixelColor(x, y)
        return 0.30 * c.red() + 0.59 * c.green() + 0.11 * c.blue()

    assert (lum(int(w * 0.38), int(w * 0.28))
            > lum(int(w * 0.66), int(w * 0.68)) + 40)
    # playing state = green crystal
    win.bar.set_playing(True)
    assert btn.text() == "❚❚"
    qtbot.wait(100)
    img2 = btn.grab().toImage()
    g = QColor(S.SUCCESS)
    px2 = img2.pixelColor(w // 2, int(w * 0.62))
    assert abs(px2.green() - g.green()) <= 70
    assert px2.green() > px2.red()
    win.bar.set_playing(False)
    assert btn.text() == "▶"


def test_play_mark_press_is_immediate(win, qtbot):
    """Round 23 robustness: the play mark acts on the PRESS itself
    (inside the event filter) — a press without a matching release
    (WM quirks, cursor jitter between press and release) must still
    start playback, and real hover events (HoverMove) drive the
    mark display too."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QHoverEvent, QMouseEvent
    from PySide6.QtWidgets import QApplication

    albums = list(win.db.albums())[:3]
    win.pageAlbums.load(albums, "3 albums")
    qtbot.wait(250)
    gp = win.pageAlbums
    vp = gp.grid.viewport()
    from pure_player.ui.library_view import JacketDelegate as JD
    idx = gp.model.index(1, 0)
    rect = gp.grid.visualRect(idx)
    cx, cy, d = JD.mark_geo(rect, win.spec)

    def send(typ, pos, button=Qt.MouseButton.NoButton):
        g = vp.mapToGlobal(pos)
        e = QMouseEvent(typ, pos.toPointF(), g, button,
                       Qt.MouseButton.NoButton,
                       Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(vp, e)

    # HoverMove (the real cursor path) must set hover_row
    he = QHoverEvent(QEvent.Type.HoverMove, QPointF(cx, cy),
                     QPointF(cx, cy))
    QApplication.sendEvent(vp, he)
    qtbot.wait(80)
    assert gp.hover_row == 1

    states: list = []
    win.player.stateChanged.connect(states.append)
    # press only — no release event at all
    send(QEvent.Type.MouseButtonPress, QPoint(cx, cy),
         Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "playing" in states, timeout=3000)
    cur = win.player.current
    assert cur is not None
    win.player.stop()


def test_signal_path_green_text_green_arrows(win, qtbot):
    """Round 27 (chips = plain green text, no frames) — arrows were
    amber then; design-finish round 1 moves the arrows to #34D399
    as well. Pixel scan now: green inside the chip rects AND inside
    the arrow widgets, amber nowhere (a framed chip would leak an
    amber ring)."""


    win.resize(1600, 900)
    qtbot.wait(400)
    path = win.header.path
    assert path.isVisible() and path.width() > 50
    img = path.grab().toImage()

    def green(c):
        r, g, b = c.red(), c.green(), c.blue()
        return g > 150 and r < 120 and 90 < b < 200

    def amber(c):
        r, g, b = c.red(), c.green(), c.blue()
        return r > 140 and 80 < g < 190 and b < 120 and r > g > b

    def counts(x0, y0, x1, y1):
        g = a = 0
        for y in range(max(0, y0), min(img.height(), y1)):
            for x in range(max(0, x0), min(img.width(), x1)):
                c = img.pixelColor(x, y)
                if c.alpha() < 100:
                    continue
                if green(c):
                    g += 1
                elif amber(c):
                    a += 1
        return g, a

    green_total = 0
    for lbl in (path.chipIn, path.chipOut, path.chipDac):
        if lbl.text() in ("", "IN: —"):
            continue
        g, a = counts(lbl.x(), lbl.y(),
                      lbl.x() + lbl.width(),
                      lbl.y() + lbl.height())
        assert g >= 20, (lbl.objectName(), g)
        assert a <= 3, (lbl.objectName(), a)
        green_total += g
    for arr in (path.arr1, path.arr2):
        g, a = counts(arr.x(), arr.y(),
                      arr.x() + arr.width(),
                      arr.y() + arr.height())
        assert g >= 20, (a, g)
        assert a <= 3, (a,)
        green_total += g
    assert green_total >= 100
    # v1.5.1: signal-path text scales cleanly from base font (1.0x) and
    # steps down to 11px in tight windows so full IN/OUT/DAC+RAM stay legible.
    from pure_player.ui.signalpath import SignalPath
    expected_px = int(win.spec.font * SignalPath.CHIP_SCALE)
    assert 11 <= path.chipOut.font().pixelSize() <= expected_px


def test_new_playlist_dialog_is_wide(qtbot):
    """Round 29: the name dialog used by + New Playlist / Rename was
    ~190 px wide (measured default); it must be roughly twice that
    and scale with the UI. setMinimumWidth alone does NOT widen a
    QInputDialog (measured) — showEvent resize does."""
    from PySide6.QtWidgets import QLineEdit

    from pure_player.ui.inputs import WideInputDialog
    want = int(13 * 34)
    dlg = WideInputDialog(None, want)
    dlg.setWindowTitle("New Playlist")
    dlg.setLabelText("Playlist name:")
    qtbot.addWidget(dlg)
    dlg.show()
    qtbot.wait(50)
    assert dlg.width() >= want
    le = dlg.findChild(QLineEdit)
    assert le is not None and le.width() >= want - 60


def test_new_playlist_and_rename_flow_via_dialog(win, qtbot,
                                                 monkeypatch):
    """The actual button/menu flows route through ask_text; verify
    creation + rename end-to-end (the modal is stubbed)."""
    from pure_player.ui import inputs
    calls = []

    def fake(parent, f, title, label, initial=""):
        calls.append((title, initial))
        return ("Road Trip Mix", True) if title == (
            "New Playlist") else ("Summer Drive", True)
    monkeypatch.setattr(inputs, "ask_text", fake)

    qtbot.mouseClick(win.sidebar.btnNewPl,
                     Qt.MouseButton.LeftButton)
    def names():
        return [win.sidebar.playlists.item(i).text()
                for i in range(
                    win.sidebar.playlists.count())]
    qtbot.waitUntil(
        lambda: any("Road Trip Mix" in t for t in names()),
        timeout=3000)
    assert calls and calls[0][0] == "New Playlist"

    it = win.sidebar.playlists.item(0)
    win.sidebar.playlists._rename(
        it.data(Qt.ItemDataRole.UserRole), it)
    qtbot.waitUntil(
        lambda: any("Summer Drive" in t for t in names()),
        timeout=3000)
    assert not any("Road Trip Mix" in t for t in names())


# ---------- round 30: playlist fixes / features ----------

def _first_tracks(db, n):
    out = []
    for al in db.albums():
        rows = list(db.album_tracks(al["id"]))
        if len(rows) >= n:
            out = rows[:n]
            break
    return [library_db.row_to_ref(r).ref_json() for r in out]


def test_add_to_playlist_keeps_all_playlists(win, qtbot):
    """Round-30 regression: after an Add-to-Playlist the sidebar
    must not shrink — refresh() used to keep the currentItem object
    across clear() and crashed mid-rebuild (the other playlists
    'disappeared' until restart)."""
    win.db.create_playlist("Alpha")
    pb = win.db.create_playlist("Beta")
    win.sidebar.refresh_playlists()
    pls = win.sidebar.playlists
    assert pls.count() == 2
    _nav(win, "albums")
    pls.setCurrentItem(pls.item(0))  # exercise refresh() with an active currentItem
    tt = win.pageAlbums.tracks
    items = _first_tracks(win.db, 2)
    assert len(items) == 2
    tt.set_items(items)
    tt.selectRow(0)
    tt.addPlaylistRequested.emit("Beta")
    qtbot.waitUntil(
        lambda: len(win.db.playlist_items(pb)) == 1, timeout=3000)
    names = [pls.item(i).text() for i in range(pls.count())]
    assert pls.count() == 2
    assert any("Alpha" in t for t in names)
    assert any("Beta" in t for t in names)
    assert pls.currentItem() is not None


def test_playlist_right_click_menu_labels_and_delete(win, qtbot,
                                                     monkeypatch):
    """① right-click menu offers Open/Rename/Delete Playlist; the
    action body is deferred (still not executed when the menu call
    has returned) and delete removes DB rows + items and (when the
    playlist is open) switches to Albums.

    Measured: QMenu.exec() on the offscreen platform blocks a nested
    loop that never processes timers, AND monkeypatching QMenu.exec
    has no effect (Shiboken binds the method on instances, not the
    class) → patch the QMenu symbol in the sidebar module with a
    Python subclass whose exec captures + triggers the action."""
    from PySide6.QtWidgets import QMenu

    from pure_player.ui import sidebar as sidebar_mod
    pid = win.db.create_playlist("Doomed Mix")
    win.db.add_items(pid, _first_tracks(win.db, 1))
    win.sidebar.refresh_playlists()
    pls = win.sidebar.playlists
    pls.playlistSelected.emit(pid)
    assert win.lib.currentWidget() is win.pagePlaylist
    idx = next(i for i in range(pls.count())
               if pls.item(i).data(Qt.ItemDataRole.UserRole)
               == pid)
    captured = {}

    class FakeMenu(QMenu):
        def exec(self, _pos):
            captured["texts"] = [a.text() for a in self.actions()]
            for a in self.actions():
                if a.text() == "Delete Playlist":
                    a.trigger()
            return 0
    monkeypatch.setattr(sidebar_mod, "QMenu", FakeMenu)
    pls.customContextMenuRequested.emit(
        pls.visualItemRect(pls.item(idx)).center())
    assert sorted(captured.get("texts", [])) == [
        "Delete Playlist", "Export Playlist…", "Import Playlist…",
        "Open Playlist", "Rename Playlist"]
    # deferred (round 30 "menu stays open → freeze" fix): the menu
    # path must NOT have mutated anything synchronously yet
    assert any(p["id"] == pid for p in win.db.list_playlists())
    qtbot.waitUntil(
        lambda: all(p["id"] != pid
                    for p in win.db.list_playlists()),
        timeout=3000)
    assert win.db.playlist_items(pid) == []
    assert pls.count() == 0
    # the open playlist vanished → view must move to Albums
    assert win.lib.currentWidget() is win.pageAlbums
    assert win.pagePlaylist.pid is None
    cur = win.sidebar.tree.currentItem()
    assert cur is not None
    assert cur.data(0, Qt.ItemDataRole.UserRole) == "albums"


def test_drag_tracks_onto_sidebar_playlist_row(win, qtbot):
    """② dropping track rows adds them to the highlighted row's
    playlist, and the drag hover paints an amber drop-target."""
    import json

    from PySide6.QtCore import QMimeData, QPointF
    from PySide6.QtGui import QDropEvent
    pa = win.db.create_playlist("Alpha")
    pb = win.db.create_playlist("Target")
    win.sidebar.refresh_playlists()
    pls = win.sidebar.playlists
    pls.show()
    assert pls.count() == 2
    # drag hover over row 1 → highlight state + painted amber ring
    pls._set_drop_row(1)
    assert pls._drop_row == 1
    vp = pls.viewport()
    img = vp.grab().toImage()
    r = pls.visualItemRect(pls.item(1))
    accent = 0
    for x in range(r.left(), r.right()):
        for y in (r.top(), r.bottom() - 1):
            c = img.pixelColor(x, y)
            if (c.red(), c.green(), c.blue()) == (212, 163, 89):
                accent += 1
    assert accent >= 8, f"no amber drop-target frame ({accent})"
    # the drop must land on the hovered row, not the selected one
    pls.setCurrentItem(pls.item(0))
    md = QMimeData()
    md.setText(json.dumps(_first_tracks(win.db, 1)))
    ev = QDropEvent(QPointF(r.center()), Qt.DropAction.CopyAction,
                    md, Qt.MouseButton.LeftButton,
                    Qt.NoModifier)
    # measured: synthetic drops through sendEvent never reach a
    # scroll-area's dropEvent (Qt routes them to the viewport); the
    # real QAbstractItemView drag session also can't run offscreen,
    # so drive the handler itself — that is where the round-30
    # target-row selection logic lives.
    pls.dropEvent(ev)
    qtbot.waitUntil(
        lambda: len(win.db.playlist_items(pb)) == 1,
        timeout=3000)
    assert win.db.playlist_items(pa) == []
    assert pls._drop_row == -1  # highlight cleared after drop


def test_playlist_numbering_columns_and_reorder(win, qtbot):
    """⑤⑥ the playlist view shows playback order (col 1) plus the
    ORIGINAL track number (col 2); a D&D reorder re-numbers col 1
    immediately, keeps col 2 with the item, and persists order."""
    pid = win.db.create_playlist("Numbered")
    items = _first_tracks(win.db, 3)
    assert len(items) == 3
    win.db.add_items(pid, items)
    win.sidebar.playlists.playlistSelected.emit(pid)
    tt = win.pagePlaylist.tracks
    assert tt.columnCount() == 9
    hdr = [tt.horizontalHeaderItem(c).text()
           for c in range(9)]
    assert hdr == ["# ", "Trk", "Title", "Artist", "AlbumTitle",
                   "Time", "Format", "Bitrate", "FileType"]
    col0 = [tt.item(r, 0).text() for r in range(3)]
    col1 = [tt.item(r, 1).text() for r in range(3)]
    assert col0 == ["1", "2", "3"]
    assert col1 == ["01", "02", "03"]  # meta numbers preserved
    titles = [tt.item(r, 2).text() for r in range(3)]
    # real reorder path: drag row 0 behind row 2 (drop hook)
    tt.selectRow(0)
    tt.drop_hook([0], 3, None)
    got = [tt.item(r, 2).text() for r in range(3)]
    assert got == [titles[1], titles[2], titles[0]]
    col0 = [tt.item(r, 0).text() for r in range(3)]
    assert col0 == ["1", "2", "3"]  # renumbered instantly
    col1 = [tt.item(r, 1).text() for r in range(3)]
    assert col1 == ["02", "03", "01"]  # original no. travels with
    # the order is persisted (reopen reads the same order)
    assert [i["title"] for i in
            win.db.playlist_items(pid)] == got
    # other views keep the single-number 8-column layout
    _nav(win, "albums")
    assert win.pageAlbums.tracks.columnCount() == 8
    assert win.pageAlbums.tracks._pl_mode is False


def test_playlist_dnd_internal_drag_formats(win, qtbot):
    """Round-31 regression: QAbstractItemView refuses its OWN drag
    unless the mime data still carries the QTableWidget internal
    model format — with the fully custom payload only, in-view
    reorder D&D was never accepted (user report: reordering in the
    playlist view does nothing). Also: the reorder affordance
    (DragDrop + drop indicator) exists ONLY in the playlist view."""
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QDragEnterEvent
    from PySide6.QtWidgets import QAbstractItemView

    from pure_player.ui.library_view import MIME_TRACK
    pid = win.db.create_playlist("DND Fmt")
    win.db.add_items(pid, _first_tracks(win.db, 3))
    win.sidebar.playlists.playlistSelected.emit(pid)
    tt = win.pagePlaylist.tracks
    assert tt.dragDropMode() == QAbstractItemView.DragDropMode.DragDrop
    # v1.5.1: Qt's white default drop indicator is disabled in favour of
    # our custom 3px amber insertion line (trackDropLine, matching QueueTable).
    assert tt.showDropIndicator() is False
    assert tt._dropLine is not None
    tt.selectRow(0)
    md = tt.mimeData([tt.item(0, c)
                      for c in range(tt.columnCount())])
    assert md.hasFormat(
        "application/x-qabstractitemmodeldatalist"), \
        "internal table format lost -> Qt rejects self-drops"
    assert md.hasFormat(MIME_TRACK)
    r = tt.visualItemRect(tt.item(2, 0))
    ev = QDragEnterEvent(QPointF(r.center()),
                         Qt.DropAction.MoveAction, md,
                         Qt.MouseButton.LeftButton, Qt.NoModifier)
    tt.dragEnterEvent(ev)
    assert ev.isAccepted(), "the view rejected its own drag"
    # normal album/artist views stay non-reorderable
    _nav(win, "albums")
    ta = win.pageAlbums.tracks
    rows = win.db.albums()
    win.pageAlbums.show_album(dict(rows[0]))
    assert ta.rowCount() > 0
    md2 = ta.mimeData([ta.item(0, c) for c in range(8)])
    assert md2.hasFormat(
        "application/x-qabstractitemmodeldatalist")
    assert ta.dragDropMode() == QAbstractItemView.DragDropMode.DragOnly
    assert ta.showDropIndicator() is False


def test_playlist_dnd_drop_handler_internal_move(win, qtbot):
    """Round-31: the PRODUCTION dropEvent path (not the raw hook)
    must treat this table's own in-flight drag (_drag_rows set by
    startDrag; QDropEvent.setSource is unavailable in PySide6 so a
    synthesized event has source=None) as a reorder, and persist it."""
    from PySide6.QtCore import QMimeData, QPointF
    from PySide6.QtGui import QDropEvent
    pid = win.db.create_playlist("DND Move")
    win.db.add_items(pid, _first_tracks(win.db, 3))
    win.sidebar.playlists.playlistSelected.emit(pid)
    tt = win.pagePlaylist.tracks
    before = [i["title"] for i in win.db.playlist_items(pid)]
    assert len(before) == 3
    tt.selectRow(0)
    tt._drag_rows = [0]          # exactly what startDrag() sets
    md = tt.mimeData(tt.selectedItems())
    r = tt.visualItemRect(tt.item(2, 0))
    ev = QDropEvent(QPointF(r.center()), Qt.DropAction.MoveAction,
                    md, Qt.MouseButton.LeftButton, Qt.NoModifier)
    tt.dropEvent(ev)
    assert ev.isAccepted()
    # drop ON the middle of row 2 → insert before that row
    after = [i["title"] for i in win.db.playlist_items(pid)]
    assert after == [before[1], before[0], before[2]], after
    ui = [tt.item(r0, 2).text() for r0 in range(3)]
    assert ui == after
    assert [tt.item(r0, 0).text() for r0 in range(3)] == \
        ["1", "2", "3"]
    # no stale internal state may leak into an external text drop
    tt._drag_rows = []
    md2 = QMimeData()
    md2.setText("plain text from outside")
    ev2 = QDropEvent(QPointF(r.center()), Qt.DropAction.MoveAction,
                     md2, Qt.MouseButton.LeftButton, Qt.NoModifier)
    tt.dropEvent(ev2)
    assert [i["title"] for i in
            win.db.playlist_items(pid)] == after


def test_playlist_zebra_striping_matches_artists(win, qtbot):
    """Round 32 item 1: the playlist table must carry the exact
    same zebra striping configuration as the Artists view table
    (manual alternate painting, row0 BASE / row1 PANEL)."""
    from pure_player.ui import styles as S
    pid = win.db.create_playlist("Zebra Mix")
    win.db.add_items(pid, _first_tracks(win.db, 3))
    win.sidebar.playlists.playlistSelected.emit(pid)
    tt = win.pagePlaylist.tracks
    assert tt._alt is True
    assert tt.item(0, 2).background().color().name().lower() \
        == S.ROW_EVEN.lower()
    assert tt.item(1, 2).background().color().name().lower() \
        == S.ROW_ODD.lower()
    assert tt.item(2, 2).background().color().name().lower() \
        == S.ROW_EVEN.lower()
    # same settings as the Artists reference table
    assert win.pageArtists.tracks._alt is True
    # columns + reorder stay intact (round 30/31 contract)
    assert tt.columnCount() == 9
    assert [tt.item(r, 0).text() for r in range(3)] == ["1", "2", "3"]
    tt.selectRow(0)
    tt.drop_hook([0], 3, None)
    assert [tt.item(r, 0).text() for r in range(3)] == ["1", "2", "3"]


def test_albums_inline_zebra_round34(win, qtbot):
    """Round 34 (user request): the inline track table opened under
    an album card in the Albums view (and Recently Added, same
    widget) must carry the exact same zebra striping as the
    Artists/Playlist tables — row0 BASE / row1 PANEL via the same
    delegate painting (QSS alternate-background-color was measured,
    round 20, not to fill BackgroundRole while item rules exist).
    Columns/context-menu/DnD contracts stay untouched."""
    from pure_player.ui import styles as S
    win.show_view("albums")
    qtbot.wait(120)
    rows = win.db.albums()
    target = None
    for r in rows:
        if len(win.db.album_tracks(r["id"])) >= 3:
            target = r
            break
    assert target is not None, "no demo album with >=3 tracks"
    win.pageAlbums.show_album(dict(target))
    qtbot.wait(120)
    assert win.pageAlbums.inline.isVisible()
    tt = win.pageAlbums.tracks
    assert tt._alt is True
    assert tt.columnCount() == 8
    got = [tt.item(r, 1).background().color().name().lower()
           for r in range(3)]
    assert got == [S.ROW_EVEN.lower(), S.ROW_ODD.lower(), S.ROW_EVEN.lower()]
    # the Recently Added page uses the identical mechanism
    assert win.pageRecent.tracks._alt is True
    # existing interactions stay wired (double-click play /
    # context menu / sidebar DnD signal on the same table)
    assert tt._pl_mode is False
    assert callable(tt.startDrag) and callable(tt.mimeData)
    assert hasattr(tt, "customContextMenuRequested")


def test_export_playlist_button_and_menu(win, qtbot, tmp_path,
                                        monkeypatch):
    """Round 32 item 2: Export… in the playlist page top bar AND
    "Export Playlist…" in the sidebar context menu both open the
    save dialog (default <name>.m3u8, m3u8/m3u filter) and write a
    valid UTF-8 M3U8; the status bar reports completion. The image
    CUE demo album exercises the duplicate-path suppression."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMenu

    from pure_player.ui import main_window as mw_mod
    from pure_player.ui import sidebar as sidebar_mod
    pid = win.db.create_playlist("Night Mix")
    items = _first_tracks(win.db, 3)
    win.db.add_items(pid, items)
    win.sidebar.playlists.playlistSelected.emit(pid)
    calls = []

    class FakeDlg:
        @staticmethod
        def getSaveFileName(_parent, title, default, filt):
            calls.append((title, default, filt))
            return (str(tmp_path / f"out{len(calls)}.m3u8"),
                    "Extended M3U8 Playlist (*.m3u8)")
    monkeypatch.setattr(mw_mod, "QFileDialog", FakeDlg)
    btn = win.pagePlaylist.btnExport
    assert win.findChild(QAbstractButton, "btnPlExport") is not None
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    assert len(calls) == 1
    assert calls[0][0] == "Export Playlist"
    assert calls[0][1].endswith("Night Mix.m3u8")
    assert calls[0][2] == ("Extended M3U8 Playlist (*.m3u8);;"
                           "M3U Playlist (*.m3u)")
    f1 = tmp_path / "out1.m3u8"
    assert f1.exists()
    raw = f1.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    lines = raw.decode("utf-8").splitlines()
    assert lines[0] == "#EXTM3U"
    ext = [x for x in lines if x.startswith("#EXTINF:")]
    assert len(ext) == 3
    assert all(x.split(",")[0].startswith("#EXTINF:")
               and x.split(":")[1].split(",")[0].isdigit()
               for x in ext)
    # demo album = image CUE: all 3 tracks share one WAV → the path
    # line must be emitted exactly once (consecutive duplicates are
    # suppressed), while all 3 #EXTINF lines stay
    expected_paths = []
    for i in items:
        if not expected_paths or expected_paths[-1] != i["file_path"]:
            expected_paths.append(i["file_path"])
    paths = [x for x in lines if x and not x.startswith("#")]
    assert paths == expected_paths
    for x, y in zip(paths, paths[1:], strict=False):
        assert x != y          # image-CUE duplicate suppression
    assert "exported" in win.status.currentMessage().lower()

    # second entry point: sidebar context menu
    win.sidebar.refresh_playlists()
    pls = win.sidebar.playlists
    idx = next(i for i in range(pls.count())
               if pls.item(i).data(Qt.ItemDataRole.UserRole)
               == pid)

    class FakeMenu(QMenu):
        def exec(self, _pos):
            for a in self.actions():
                if a.text() == "Export Playlist…":
                    a.trigger()
            return 0
    monkeypatch.setattr(sidebar_mod, "QMenu", FakeMenu)
    pls.customContextMenuRequested.emit(
        pls.visualItemRect(pls.item(idx)).center())
    qtbot.waitUntil(lambda: len(calls) == 2, timeout=3000)
    assert (tmp_path / "out2.m3u8").exists()
    # cancelled dialog = no file, status note only
    monkeypatch.setattr(
        mw_mod, "QFileDialog",
        type("X", (), {"getSaveFileName":
                       staticmethod(lambda *a: ("", ""))}))
    win._export_playlist(pid)
    assert "cancelled" in win.status.currentMessage().lower()


# ---------- Play Queue drawer (round 38) ------------------------------

def _queue_seed(win, n=4):
    albums = [a for a in win.db.albums() if a["ntracks"] >= 2]
    a = max(albums, key=lambda x: x["ntracks"])
    rows = win.db.album_tracks(a["id"])[:n]
    return a, [library_db.row_to_ref(r) for r in rows]


def _open_queue(win, qtbot):
    btn = win.bar.btnQueue
    if not win.queuePanel.isVisible():
        qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: win.queuePanel.isVisible(),
                   timeout=3000)
    return win.queuePanel


def test_queue_drawer_toggle_round38(win, qtbot):
    """Round 38-1: the queue button toggles a right drawer ~1/3 of
    the window; the library view stays fully visible beside it;
    clicking again closes it. Design-finish round 1 (user rule):
    the button is now EXACTLY centered in the gap between the
    progress area's right edge and the DAC selector's left edge."""
    win.resize(1600, 900)
    qtbot.wait(300)
    qp = win.queuePanel
    assert not qp.isVisible()
    btn = win.bar.btnQueue
    assert btn.x() + btn.width() <= win.bar.deviceCombo.x() - 4
    gap_l = win.bar._mw.x() + win.bar._mw.width()
    gap_r = win.bar.deviceCombo.x()
    assert gap_r - gap_l >= btn.width() + 12
    mid = (gap_l + gap_r) // 2
    assert abs((btn.x() + btn.width() // 2) - mid) <= 8, (
        btn.x(), mid, gap_l, gap_r)
    # same center line as the volume slider
    assert abs((btn.y() + btn.height() // 2)
               - win.bar._vol_line_y(win.bar.height())) <= 4
    qp = _open_queue(win, qtbot)
    root = qp.parent()
    assert btn.isChecked()
    frac = qp.width() / root.width()
    assert 0.30 <= frac <= 0.36, frac
    assert qp.x() + qp.width() == root.width()
    assert qp.y() == win.header.height()
    assert (qp.y() + qp.height()
            <= root.height() - win.bar.height() + 2)
    # the main view remains visible and usable beside the drawer
    assert win.lib.isVisible() and win.pageAlbums.isVisible()
    assert win.stack.isVisible() and win.header.isVisible()
    assert win.bar.isVisible()
    assert qp.cap.text() == "PLAY QUEUE"
    # closing
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not qp.isVisible(), timeout=3000)
    assert not btn.isChecked()


def test_queue_drop_inserts_at_exact_row_round38(win, qtbot):
    """Round 38-3: a library-style drag payload lands at the EXACT
    position indicated by the amber drop line (between two rows),
    not simply appended."""
    from PySide6.QtCore import QMimeData, QPointF
    from PySide6.QtGui import QDropEvent

    win.resize(1600, 900)
    qtbot.wait(300)
    qp = _open_queue(win, qtbot)
    table = qp.table
    a, refs = _queue_seed(win, 4)
    win.player.set_queue(refs, 0)
    qtbot.waitUntil(
        lambda: table.rowCount() == len(refs), timeout=3000)
    others = [r for r in win.db.album_tracks(a["id"])
              if r["id"] not in
              {x.track_id for x in refs}]
    if others:
        extra = library_db.row_to_ref(others[0])
    else:
        _, more = _queue_seed(win, 1)
        extra = more[0]
    md = QMimeData()
    md.setText(json.dumps([extra.ref_json()],
                          ensure_ascii=False))
    y = table.rowViewportPosition(2) + 1   # above row 2's center
    ev = QDropEvent(
        QPointF(30, y), Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier)
    table.dragMoveEvent(ev)
    assert table._drop_target == 2, table._drop_target
    assert table._dropLine.isVisible()
    table.dropEvent(ev)
    assert [r.track_id for r in win.player.queue][2] == \
        extra.track_id
    assert not table._dropLine.isVisible()
    # the panel shows the live queue: 5 rows
    qtbot.waitUntil(lambda: table.rowCount() == len(refs) + 1,
                    timeout=3000)


def test_queue_internal_reorder_and_dbl_jump_round38(win, qtbot):
    """Round 38-3/4: dragging rows INSIDE the queue reorders with
    the playing track following its block (playback continues on
    the same song); double-click jumps immediately to that row."""
    from PySide6.QtCore import QMimeData, QPointF
    from PySide6.QtGui import QDropEvent

    win.resize(1600, 900)
    qtbot.wait(300)
    qp = _open_queue(win, qtbot)
    table = qp.table
    _, refs = _queue_seed(win, 4)
    win.player.set_queue(refs, 0)
    win.player.play_at(0)

    def _pump(n=60):
        from PySide6.QtWidgets import QApplication as _QA
        a = _QA.instance()
        for _ in range(n):
            a.processEvents()
            time.sleep(0.01)
    _pump()
    qtbot.waitUntil(
        lambda: table.item(0, 0) is not None
        and table._playing_row == 0
        and table.row_mark_state(0)[0] == "playing"
        and table.item(0, 0).text() == "1", timeout=6000)
    n = len(refs)
    md = QMimeData()
    md.setText(json.dumps([r.ref_json() for r in refs[:1]],
                          ensure_ascii=False))
    y = table.rowViewportPosition(n - 1) + table.rowHeight(n - 1)
    table._drag_rows = [0]
    ev = QDropEvent(
        QPointF(30, y), Qt.DropAction.MoveAction, md,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier)
    table.dragMoveEvent(ev)
    assert table._drop_target == n
    table.dropEvent(ev)
    table._drag_rows = []
    # the playing track followed its row to the END (playback of
    # that same song continues — current identity unchanged)
    assert win.player.current_queue_index() == n - 1
    assert win.player.current.track_id == refs[0].track_id
    qtbot.waitUntil(
        lambda: table.item(n - 1, 0) is not None
        and table._playing_row == n - 1
        and table.row_mark_state(n - 1)[0] == "playing"
        and table.item(n - 1, 0).text() == str(n), timeout=3000)
    # double-click row 1 → immediate jump
    table._dbl(table.model().index(1, 0))
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.track_id
        == win.player.queue[1].track_id, timeout=6000)
    assert win.player.current_queue_index() == 1
    win.player.stop()


def test_queue_menu_remove_clear_round38(win, qtbot, monkeypatch):
    """Round 38-4: the right-click menu offers Play Now / Remove
    from Queue / Add to Playlist▸ (deferred execution, round 30
    pattern); Remove drops exactly the selected rows; Clear empties
    everything (core API — the engine itself is untouched)."""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QMenu

    from pure_player.ui import queue_view as qv_mod

    win.resize(1600, 900)
    qtbot.wait(300)
    qp = _open_queue(win, qtbot)
    table = qp.table
    _, refs = _queue_seed(win, 4)
    win.player.set_queue(refs, 0)
    qtbot.waitUntil(
        lambda: table.rowCount() == len(refs), timeout=3000)
    win.db.create_playlist("Mix Q")
    win.sidebar.refresh_playlists()
    captured = {}

    class FakeMenu(QMenu):
        def exec(self, _pos):
            captured["texts"] = [a.text() for a in self.actions()]
            subs = [a.menu() for a in self.actions()
                    if a.menu() is not None]
            captured["sub"] = ([m.text() for m in
                                subs[0].actions()]
                               if subs else None)
            for a in self.actions():
                if a.text() == "Remove from Queue":
                    a.trigger()
            return 0
    monkeypatch.setattr(qv_mod, "QMenu", FakeMenu)
    table.selectRow(1)
    table._menu(QPoint(30, table.rowViewportPosition(1) + 4))
    assert "Play Now" in captured["texts"]
    assert "Remove from Queue" in captured["texts"]
    assert any(a == "Add to Playlist ▸"
               for a in captured["texts"])
    assert "Mix Q" in (captured["sub"] or [])
    # deferred: not removed yet right after the menu call
    assert table.rowCount() == len(refs)
    qtbot.waitUntil(
        lambda: len(win.player.queue) == len(refs) - 1,
        timeout=3000)
    remain = [r.track_id for r in win.player.queue]
    assert refs[1].track_id not in remain
    # Clear button empties the live queue and the panel
    qtbot.mouseClick(qp.btnClear, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: win.player.queue == []
        and table.rowCount() == 0
        and qp.lblInfo.text() == "empty", timeout=3000)


def test_queue_save_as_playlist_round38(win, qtbot, monkeypatch):
    """Round 38-2: Save… stores the CURRENT queue as a new
    playlist (exact order) and it appears in the sidebar."""
    from pure_player.ui import main_window as mw_mod

    win.resize(1600, 900)
    qtbot.wait(300)
    qp = _open_queue(win, qtbot)
    _, refs = _queue_seed(win, 4)
    win.player.set_queue(refs, 0)
    qtbot.waitUntil(
        lambda: qp.table.rowCount() == len(refs), timeout=3000)
    assert " • " in qp.lblInfo.text()   # N tracks • total time
    monkeypatch.setattr(
        mw_mod.inputs, "ask_text",
        lambda *a, **k: ("Saved Queue", True))
    qtbot.mouseClick(qp.btnSave, Qt.MouseButton.LeftButton)
    pl = next((p for p in win.db.list_playlists()
               if p["name"] == "Saved Queue"), None)
    assert pl is not None
    items = win.db.playlist_items(pl["id"])
    assert [i["title"] for i in items] == [r.title
                                           for r in refs]
    names = [win.sidebar.playlists.item(i).text()
             for i in range(win.sidebar.playlists.count())]
    assert any("Saved Queue" in n for n in names)


# ---------- round 39 ----------

def test_round39_header_names_and_sources_inactive(win, qtbot):
    """Header = LIBRARY / COVER VIEW / EQUALIZER (no CONSOLE /
    PURE DIRECT).  A sidebar SOURCES item transitions to its own
    page and leaves ALL header segments unchecked; re-selecting a
    segment activates only that one."""
    from PySide6.QtWidgets import QPushButton
    assert [b.text() for b in win.header.view_btns] == [
        "LIBRARY", "COVER VIEW", "EQUALIZER"]
    assert win.findChild(QPushButton, "btnView_cover")
    assert win.findChild(QPushButton, "btnView_eq")
    assert win.header.findChild(
        QPushButton, "btnView_console") is None
    _nav(win, "radio")
    assert win.stack.currentWidget() is win.radioPage
    assert win.radioPage.isVisible()
    assert not any(b.isChecked()
                   for b in win.header.view_btns)
    _nav(win, "capture")
    assert win.stack.currentWidget() is win.capturePage
    assert not any(b.isChecked()
                   for b in win.header.view_btns)
    _click(qtbot, win, "btnView_cover")
    assert win.stack.currentWidget() is win.direct
    checked = [b.objectName()
               for b in win.header.view_btns if b.isChecked()]
    assert checked == ["btnView_cover"]


def test_round39_eq_screen_structure_and_pure_direct_banner(
        win, qtbot):
    """The EQUALIZER screen is the old CONSOLE without any tab
    widget, and Pure Direct shows an explicit on-screen banner:
    the 64-bit EQ is not in the path."""
    _click(qtbot, win, "btnView_eq")
    assert win.console.findChildren(QTabWidget) == []
    assert win.console.lblEqBlock is not None
    assert not win.console.lblEqBlock.isVisible()
    # unit-level behaviour of the banner
    win.console.set_dsp_running(False, "x")
    assert win.console.lblEqBlock.isVisible()
    win.console.set_dsp_running(True)
    assert not win.console.lblEqBlock.isVisible()
    # real wiring: switching to Pure Direct surfaces the banner…
    mode = win.findChild(QComboBox, "modeCombo")
    mode.setCurrentIndex(0)
    qtbot.wait(200)
    assert win.console.lblEqBlock.isVisible()
    assert "Pure Direct" in win.console.lblEqBlock.text()
    # …and Desktop hides it again (the ON/BYPASS buttons already
    # show a plain EQ OFF — the banner is for the engine bypass)
    mode.setCurrentIndex(1)
    qtbot.wait(200)
    assert not win.console.lblEqBlock.isVisible()


def test_round39_current_queue_playing_row_green(win, qtbot):
    """The CURRENT QUEUE list on the EQ screen marks ONLY the
    playing row in SUCCESS #34D399 (+▶), like every track table."""

    from pure_player.core import library_db as ldb
    albums = list(win.db.albums())
    a = next(x for x in albums if x["ntracks"] >= 3)
    refs = [ldb.row_to_ref(r)
            for r in win.db.album_tracks(a["id"])]
    _click(qtbot, win, "btnView_eq")
    win.player.set_queue(refs, 0)
    win.player.play()
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.console.queueList.count() == len(refs),
        timeout=8000)
    idx = win.player.current_queue_index()
    assert idx == 0
    lst = win.console.queueList
    assert lst.itemDelegate().playing == idx
    img = lst.viewport().grab().toImage()
    rect = lst.visualItemRect(lst.item(idx))
    def green(x, y):
        c = img.pixelColor(x, y)
        # hue-based SUCCESS green (subpixel AA fringes on gray
        # text are blue-dominant: rejected by the g>b condition)
        return (c.green() > 120 and c.green() > c.red() + 40
                and c.green() > c.blue() + 15
                and c.red() < 120)
    gx0, gy0 = rect.x(), rect.y()
    gpx = sum(1 for y in range(gy0 + 2, min(gy0 + rect.height() - 2,
                                            img.height()))
              for x in range(gx0 + 20, min(gx0 + 320, img.width()))
              if green(x, y))
    assert gpx >= 20, gpx
    # a non-playing row has no green text
    r2 = lst.visualItemRect(lst.item(idx + 1))
    g2 = sum(1 for y in range(r2.y() + 2,
                              min(r2.y() + r2.height() - 2,
                                  img.height()))
             for x in range(r2.x() + 20, min(r2.x() + 320,
                                             img.width()))
             if green(x, y))
    assert g2 <= 3, g2
    win.player.stop()
    qtbot.waitUntil(
        lambda: lst.itemDelegate().playing == -1,
        timeout=3000)


def test_round39_curve_handles_knobs_bipolar_round39(win, qtbot):
    """Graph handle drag = freq/gain (strip labels follow), double-
    click = 0 dB, wheel = Q; knob double-click resets; bipolar
    fader double-click returns to 0 dB."""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent, QWheelEvent
    from PySide6.QtWidgets import QApplication

    from pure_player.ui.eq_widget import BipolarFader, Knob
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqOn")
    _click(qtbot, win, "btnEqParam")
    curve = win.console.eq.curve
    qtbot.waitUntil(lambda: curve.width() > 100
                    and curve.height() > 80, timeout=3000)
    st = win.player.eq_state
    b0 = st.bands[0]
    f0 = b0.freq
    p0 = QPointF(curve._x_of(f0), curve._y_of(0.0))
    QApplication.sendEvent(curve, QMouseEvent(
        QEvent.Type.MouseButtonPress, p0, p0,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier
        .NoModifier))
    p1 = QPointF(p0.x() + 60, p0.y() - 40)
    QApplication.sendEvent(curve, QMouseEvent(
        QEvent.Type.MouseMove, p1, p1,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier
        .NoModifier))
    QApplication.sendEvent(curve, QMouseEvent(
        QEvent.Type.MouseButtonRelease, p1, p1,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier
        .NoModifier))
    assert b0.freq != f0
    assert abs(b0.gain_db) > 0.5
    from PySide6.QtWidgets import QDoubleSpinBox
    sp = win.findChild(QDoubleSpinBox, "eqSpin_freq_0")
    assert sp.text() not in ("", "—")
    assert abs(sp.value() - b0.freq) < 1.0
    # double-click on the handle -> that band back to 0 dB
    p2 = QPointF(curve._x_of(b0.freq),
                 curve._y_of(b0.gain_db))
    QApplication.sendEvent(curve, QMouseEvent(
        QEvent.Type.MouseButtonDblClick, p2, p2,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier
        .NoModifier))
    assert abs(b0.gain_db) < 1e-9
    # wheel over the handle adjusts Q
    q0 = b0.q
    p2 = QPointF(curve._x_of(b0.freq),
                 curve._y_of(b0.gain_db))
    pw = QWheelEvent(p2, p2, QPoint(0, 0), QPoint(0, 120),
                     Qt.MouseButton.NoButton,
                     Qt.KeyboardModifier.NoModifier,
                     Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(curve, pw)
    assert b0.q != q0
    # knob double-click resets (gain knob default 0.0)
    gn = win.findChild(Knob, "eqBandGain_0")
    gn.setValue(6.0)
    assert abs(b0.gain_db - 6.0) < 0.01
    pc = QPointF(gn.width() / 2, gn.height() / 2)
    QApplication.sendEvent(gn, QMouseEvent(
        QEvent.Type.MouseButtonDblClick, pc, pc,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier
        .NoModifier))
    assert gn.value() == 0.0 and abs(b0.gain_db) < 1e-9
    # graphic bipolar fader: double-click -> 0 dB
    _click(qtbot, win, "btnEqGraphic")
    fader = win.findChild(BipolarFader, "eqFader_2")
    fader.setValue(9.0)
    assert abs(st.graphic["10"][2] - 9.0) < 1e-6
    pf = QPointF(fader.width() / 2,
                 fader._pos_of(3.0))
    QApplication.sendEvent(fader, QMouseEvent(
        QEvent.Type.MouseButtonDblClick, pf, pf,
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier
        .NoModifier))
    assert fader.value() == 0.0
    assert st.graphic["10"][2] == 0.0
    # the preamp is an ordered-bar bipolar with range ±15 dB
    # (round58: aligned with the Parametric GAIN range)
    pre = win.findChild(BipolarFader, "eqPreamp")
    assert pre.vmin == -15.0 and pre.vmax == 15.0


def test_round40_param_grid_units_and_knob_size(win, qtbot):
    """v1.6.6 (evolved from round 40): parametric strips are six RME-style
    vertical channel strips (01..06 left-to-right in a single row, equal
    widths, FREQ -> GAIN -> Q stacked vertically inside each strip),
    large metallic knobs, and unit-bearing numeric boxes directly below
    each knob mirroring both ways."""
    from PySide6.QtWidgets import QDoubleSpinBox, QFrame

    from pure_player.ui.eq_widget import Knob
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqParam")
    eq = win.console.eq

    cards = [win.findChild(QFrame, f"eqStrip_{i}") for i in range(6)]
    assert all(c is not None for c in cards)
    for c in cards:
        assert c.isVisibleTo(eq)
    # 6 vertical strips in one row, left-to-right, equal widths & heights
    for i in range(5):
        assert abs(cards[i].y() - cards[i + 1].y()) <= 2
        assert cards[i + 1].x() > cards[i].x()
    assert abs(cards[0].width() - cards[5].width()) <= 3
    assert abs(cards[0].height() - cards[5].height()) <= 2

    # large metallic knobs, FREQ -> GAIN -> Q stacked vertically
    k = win.findChild(Knob, "eqBandFreq_0")
    g = win.findChild(Knob, "eqBandGain_0")
    qk = win.findChild(Knob, "eqBandQ_0")
    assert 44 <= k.width() <= 80 and k.width() == k.height()
    assert g.y() > k.y() and qk.y() > g.y()
    assert g.bipolar is True
    assert k.bipolar is False
    assert qk.log is True

    # unit-bearing numeric boxes under the knobs, driven by knobs
    sp_f = win.findChild(QDoubleSpinBox, "eqSpin_freq_0")
    sp_g = win.findChild(QDoubleSpinBox, "eqSpin_gain_0")
    sp_q = win.findChild(QDoubleSpinBox, "eqSpin_q_0")
    assert sp_f is not None and sp_g is not None and sp_q \
        is not None
    assert sp_f.suffix() == " Hz" and sp_g.suffix() == " dB"
    assert sp_q.suffix() == ""
    assert 24 <= sp_f.height() <= 32 and sp_f.width() >= 68
    k.setValue(1000.0)
    assert sp_f.text() == "1000 Hz"
    k.setValue(12000.0)
    assert sp_f.text() == "12000 Hz"
    k.setValue(100.0)
    assert sp_f.text() == "100 Hz"
    g.setValue(-6.0)
    assert sp_g.text() == "-6.0 dB"
    g.setValue(3.0)
    assert sp_g.text() == "3.0 dB"
    g.setValue(0.0)
    assert sp_g.text() == "0.0 dB"
    qk.setValue(1.0)
    assert sp_q.text() == "1.00"
    qk.setValue(0.9)
    assert sp_q.text() == "0.90"

    # the numeric box sits directly under the knob (tight cluster)
    assert sp_f.parent() is cards[0] and k.parent() is cards[0]
    gap = sp_f.y() - (k.y() + k.height())
    assert 0 <= gap <= 14


def test_round41_knob_groove_rim_and_zero_tick(win, qtbot):
    """round 41: the knob always shows the 270-degree groove
    (#323744) under the amber arc, the disc has the lighter metal
    body (#252932) + light rim, and the bipolar GAIN knob carries a
    white 0 dB reference tick at 12 o'clock."""
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqParam")

    def scan(knob, near):
        img = knob.grab().toImage()
        w, h = img.width(), img.height()
        cnt = 0
        for yy in range(h):
            for xx in range(w):
                c = img.pixelColor(xx, yy)
                if (abs(c.red() - near[0]) <= 12
                        and abs(c.green() - near[1]) <= 12
                        and abs(c.blue() - near[2]) <= 12):
                    cnt += 1
        return cnt

    from pure_player.ui.eq_widget import Knob
    freq = win.findChild(Knob, "eqBandFreq_0")
    gain = win.findChild(Knob, "eqBandGain_0")
    # movement-range groove painted even where the value arc is not
    assert scan(freq, (0x32, 0x37, 0x44)) >= 30
    # lighter metallic disc body
    assert scan(freq, (0x25, 0x29, 0x32)) >= 200
    # white 0 dB tick at the top of the bipolar (GAIN) knob only
    def top_white(knob):
        img = knob.grab().toImage()
        w, h = img.width(), img.height()
        cx = w // 2
        cnt = 0
        for yy in range(0, max(1, h // 2)):
            for xx in range(cx - 5, cx + 5):
                c = img.pixelColor(xx, yy)
                if (c.red() > 210 and c.green() > 210
                        and c.blue() > 210):
                    cnt += 1
        return cnt

    assert top_white(gain) >= 6
    assert top_white(freq) == 0


def test_batch7_eq_numeric_entry(win, qtbot):
    """Batch7 fix 2: button-less numeric input boxes sit below the
    parametric FREQ/GAIN/Q boxes AND the Preamp box; they cover the
    SAME ranges as the knobs (20Hz..20kHz, ±15 dB, Q 0.2..16,
    Preamp ±15 dB), sync BOTH ways (typing → state/knob,
    knob drag → box), keep the unit suffix inside the box (round58:
    the old separate unit label was merged into the box itself),
    and double-click resets (gain→0.0, Q→1.00)."""
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDoubleSpinBox

    from pure_player.ui.eq_widget import (
        FREQ_MAX,
        P_GAIN_MAX,
        P_Q_MAX,
        Knob,
    )
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqParam")
    eq = win.console.eq
    sp_f = win.findChild(QDoubleSpinBox, "eqSpin_freq_0")
    sp_g = win.findChild(QDoubleSpinBox, "eqSpin_gain_0")
    sp_q = win.findChild(QDoubleSpinBox, "eqSpin_q_0")
    sp_pre = win.findChild(QDoubleSpinBox, "eqPreampSpin")
    assert sp_f is not None and sp_g is not None
    assert sp_q is not None and sp_pre is not None
    assert (sp_f.buttonSymbols()
            == QDoubleSpinBox.ButtonSymbols.NoButtons)
    assert (sp_f.minimum(), sp_f.maximum()) == (20.0, FREQ_MAX)
    assert (sp_g.minimum(), sp_g.maximum()) == (-15.0, P_GAIN_MAX)
    assert (sp_q.minimum(), sp_q.maximum()) == (0.2, P_Q_MAX)
    assert (sp_pre.minimum(), sp_pre.maximum()) == (-15.0, 15.0)
    assert sp_f.suffix() == " Hz" and sp_g.suffix() == " dB"
    assert sp_pre.suffix() == " dB" and sp_q.suffix() == ""
    assert sp_f.property("cls") == "eq"
    # typing → state + knob mirror (the box itself shows "3500 Hz")
    sp_f.setValue(3500.0)
    sp_g.setValue(-6.5)
    sp_q.setValue(4.0)
    qtbot.wait(60)
    b = eq.state.bands[0]
    assert abs(b.freq - 3500.0) < 0.01
    assert abs(b.gain_db + 6.5) < 0.01
    assert abs(b.q - 4.0) < 0.01
    assert sp_f.text() == "3500 Hz"
    assert sp_g.text() == "-6.5 dB"
    assert sp_q.text() == "4.00"
    knob = win.findChild(Knob, "eqBandGain_0")
    assert abs(float(knob.value()) + 6.5) < 0.01
    # knob drag (existing pipeline) → the box re-mirrors
    knob.setValueSilent(-14.0)
    eq._changed(0)
    qtbot.wait(60)
    assert abs(sp_g.value() + 14.0) < 0.01
    # Preamp input reaches the state (float64 linear gain path)
    sp_pre.setValue(-3.0)
    qtbot.wait(30)
    assert abs(eq.state.preamp_db + 3.0) < 0.01
    # double-click reset: gain → 0.0 dB, Q → 1.00 (the same dbl
    # behaviour as the knobs; PySide6 mouseDClick needs args)
    from PySide6.QtCore import Qt
    QTest.mouseDClick(sp_g, Qt.MouseButton.LeftButton)
    QTest.mouseDClick(sp_q, Qt.MouseButton.LeftButton)
    qtbot.wait(60)
    assert abs(sp_g.value()) < 0.01
    assert abs(eq.state.bands[0].gain_db) < 0.01
    assert abs(sp_q.value() - 1.0) < 0.01
    assert abs(eq.state.bands[0].q - 1.0) < 0.01


def test_batch7_eq_presets_multi_save_and_load(win, qtbot,
                                               monkeypatch):
    """Batch7 fix 3: Save… writes unlimited named presets (PEQ/GEQ
    default names), and Load picks a state from the on-disk list —
    applying it lands on the LIVE eq_state (Player/engine share it)
    and mirrors the knobs; Delete removes only that file."""
    from pure_player.core import dsp_eq, settings
    from pure_player.ui.eq_widget import Knob, PresetListDialog
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqParam")
    eq = win.console.eq
    notices = []
    win.console.eqNotice.connect(notices.append)

    names = iter(["PEQ Alpha", "GEQ Beta"])
    monkeypatch.setattr(
        "pure_player.ui.eq_widget.ask_text",
        lambda *a, **k: (next(names), True))

    def set_gain0(v):
        k = win.findChild(Knob, "eqBandGain_0")
        k.setValue(v)
        eq._changed(0)

    # --- save #1 (parametric): band0 gain +7.5 -------------------
    set_gain0(7.5)
    _click(qtbot, win, "eqSave")
    # --- save #2 (graphic mode + fader value) --------------------
    _click(qtbot, win, "btnEqGraphic")
    eq.state.graphic["10"][3] = 9.0
    eq.state.bump()
    _click(qtbot, win, "eqSave")

    rows = dsp_eq.list_presets(settings.config_dir())
    assert len(rows) >= 2
    got = {r["name"] for r in rows}
    assert {"PEQ Alpha", "GEQ Beta"} <= got, got
    kinds = {r["name"]: r["kind"] for r in rows}
    assert kinds["PEQ Alpha"] == "parametric"
    assert kinds["GEQ Beta"] == "graphic"
    assert all(r["saved_ts"] for r in rows)
    assert any("saved" in n.lower() or "Saved" in n
               for n in notices)

    # --- the Load dialog lists them, delete drops one ------------
    dlg = PresetListDialog(eq)
    assert dlg.tbl.rowCount() == len(rows)
    dlg.tbl.selectRow(0)
    dlg._delete_one()
    assert dlg.tbl.rowCount() == len(rows) - 1
    left = {r["name"] for r in dsp_eq.list_presets(
        settings.config_dir())}
    assert len(left) == len(rows) - 1

    # --- pick the remaining parametric preset via the dialog -----
    keep = [i for i, r in enumerate(rows)
            if r["name"] == "PEQ Alpha"]
    assert keep, rows
    # the deleted row was index 0 — recompute against the LIVE list
    live = dsp_eq.list_presets(settings.config_dir())
    pi = next(i for i, r in enumerate(live)
              if r["name"] == "PEQ Alpha")
    dlg.tbl.selectRow(pi)
    dlg._accept_pick()
    assert dlg.chosen == live[pi]["file"]

    # zero the live state first, then apply through the same path
    # the UI runs (Load Selected → _apply_preset_file)
    set_gain0(0.0)
    eq._apply_preset_file(dlg.chosen)
    qtbot.wait(80)
    b = win.player.eq_state.bands[0]
    assert abs(b.gain_db - 7.5) < 0.05
    # mirrored back into the knob (live state replaced in place —
    # Player.eq_state is THE SAME object, never swapped)
    assert win.player.eq_state is eq.state
    assert abs(float(win.findChild(
        Knob, "eqBandGain_0").value()) - 7.5) < 0.05
    assert any("loaded" in n.lower() for n in notices)


def test_batch7_radio_inline_half_split(win, qtbot):
    """Batch7 fix 4: the inline STREAMS panel is a FIXED 1:1
    half-split (text-info | stream table) — a 300-char description
    wraps inside the left half and NEVER moves the center; the
    table never gets squeezed below its column minimum."""
    _nav(win, "radio")
    qtbot.wait(250)
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QLabel
    page = win.radioPage
    st = {
        "sid": "batch7-half", "name": "Half Split Probe",
        "country": "JP", "cc": "JP", "genres": "test",
        "description": ("A long description probe sentence. "
                        * 11)[:300],   # ~300 chars, wraps
        "streams": [
            {"label": "flac high", "codec": "FLAC",
             "sample_rate": 44100, "bitrate_kbps": 0,
             "url": "http://x/a.flac"},
            {"label": "mp3 320k", "codec": "MP3",
             "sample_rate": 44100, "bitrate_kbps": 320,
             "url": "http://x/b.mp3"},
        ],
    }
    page.show_station(st)
    qtbot.wait(120)
    assert page.inline.isVisible()
    tbl = page.table
    desc = win.findChild(QLabel, "radioInlineDesc")
    assert desc.wordWrap()
    # the center: left text column and the table column are the
    # two equal grid columns of the inline card
    half = page.inline.width() // 2
    assert abs(tbl.x() - half) <= 6, (tbl.x(), half)
    assert tbl.minimumWidth() <= tbl.width()
    assert tbl.width() >= tbl.minimumWidth()
    # the wrapped 300-char text stays INSIDE its half — no
    # overlap past the center line
    de = desc.mapTo(page.inline, QPoint(0, 0))
    assert de.x() < half
    assert desc.width() <= half - 4
    # short description: same split (does not re-balance)
    page.show_station({**st, "description": "short"})
    qtbot.wait(120)
    assert abs(page.table.x() - half) <= 6, (page.table.x(), half)


# ---------------------------------------------------------------- r43
def _fake_rows(prefix, n, cc="", tags="rock", urls=None):
    out = []
    for i in range(n):
        u = (urls or [f"http://api.example/{prefix}{i}.mp3"])[0] \
            if urls else f"http://api.example/{prefix}{i}.mp3"
        out.append({
            "stationuuid": f"u-{prefix}-{i}", "name":
                f"{prefix}{i} Internet Radio", "url": u,
            "url_resolved": u,
            "homepage": f"http://h{prefix}.example/", "favicon": "",
            "tags": tags, "country": "Test", "countrycode": cc,
            "codec": "MP3", "bitrate": 128, "clickcount": 10 - i})
    return out


def test_round43_autoload_and_filter_queries(win, qtbot,
                                             monkeypatch):
    """Opening the page auto-loads hundreds of stations (stubbed
    endpoints), and region / genre changes fire targeted queries."""
    import pure_player.ui.radio_view as rv

    calls = {"top": [], "cc": [], "tag": [], "codec": []}

    lcc = (win.radioPage._local_cc or "JP").upper()

    def top(limit=220):
        calls["top"].append(limit)
        return _fake_rows("TOP", 40, cc="FR")
    def bycc(c, limit=150):
        calls["cc"].append((c, limit))
        if c == "DE":
            return _fake_rows("DE", 25, cc="DE", tags="rock")
        if c == lcc:
            return _fake_rows("LOC", 30, cc=lcc, tags="jpop")
        return []
    def bytag(t, limit=150):
        calls["tag"].append(t)
        if t == "jazz":
            return _fake_rows("JZ", 25, cc="US", tags="jazz")
        return []
    def codec(c, limit=90):
        calls["codec"].append(c)
        return _fake_rows("FL", 10, cc="US", tags="rock")

    monkeypatch.setattr(rv.radio_api, "rows_top", top)
    monkeypatch.setattr(rv.radio_api, "rows_country", bycc)
    monkeypatch.setattr(rv.radio_api, "rows_tag", bytag)
    monkeypatch.setattr(rv.radio_api, "rows_codec", codec)
    monkeypatch.setattr(rv.radio_api, "search_rows",
                        lambda *a, **k: [])

    _nav(win, "radio")
    page = win.radioPage
    base_n = 22
    # bootstrap: top + FLAC + Japan queries, pool grows past presets
    qtbot.waitUntil(
        lambda: page.model.rowCount() >= base_n + 70,
        timeout=15000)
    assert calls["top"] and calls["top"][0] >= 150
    assert calls["codec"] == ["FLAC"]
    assert any(c == lcc and lim >= 200 for c, lim in calls["cc"])
    # DB cache written by the worker (separate connection)
    qtbot.waitUntil(
        lambda: bool(win.db.radio_api_get("top")), timeout=5000)
    # region → targeted country query
    di = page.comboRegion.findText(
        "Germany", Qt.MatchFlag.MatchExactly)
    assert di > 0
    page.comboRegion.setCurrentIndex(di)
    qtbot.waitUntil(
        lambda: any(c == "DE" and lim >= 150 for c, lim in calls["cc"]),
        timeout=8000)
    qtbot.waitUntil(
        lambda: sum(1 for n in range(page.model.rowCount())
                    if page.model.row_dict(n).get("cc") == "DE")
        >= 20, timeout=5000)
    # genre → targeted tag query (region reset first)
    page.comboRegion.setCurrentIndex(0)
    qtbot.waitUntil(
        lambda: page.model.rowCount() >= base_n + 70,
        timeout=5000)
    gi = page.comboGenre.findText("Jazz", Qt.MatchFlag.MatchExactly)
    assert gi > 0
    page.comboGenre.setCurrentIndex(gi)
    qtbot.waitUntil(lambda: "jazz" in calls["tag"], timeout=8000)
    qtbot.waitUntil(
        lambda: sum(1 for n in range(page.model.rowCount())
                    if page.model.row_dict(n).get("name", "")
                    .startswith("JZ")) >= 20, timeout=5000)
    page.comboGenre.setCurrentIndex(0)


def test_round43_channel_split_in_grid(win, qtbot, monkeypatch):
    """API '(Mellow)'/'(rock)' twins of a built-in family produce
    separately-titled cards (r43 item 3)."""
    import pure_player.ui.radio_view as rv

    def top(limit=220):
        return [{"stationuuid": "u-mel", "name":
                 "Radio Paradise (Mellow)",
                 "url": "http://s/mel", "url_resolved":
                 "http://s/mel",
                 "homepage": "https://radioparadise.com/",
                 "favicon": "", "tags": "mellow", "country": "US",
                 "countrycode": "US", "codec": "MP3",
                 "bitrate": 192, "clickcount": 5},
                {"stationuuid": "u-maindup",
                 "name": "Radio Paradise (flac)",
                 "url": "https://stream.radioparadise.com/flac",
                 "url_resolved": "https://stream.radioparadise.com/flac",
                 "homepage": "https://radioparadise.com/",
                 "favicon": "", "tags": "rock", "country": "US",
                 "countrycode": "US", "codec": "FLAC", "bitrate": 0,
                 "clickcount": 9}]
    monkeypatch.setattr(rv.radio_api, "rows_top", top)
    for k in ("rows_country", "rows_tag"):
        monkeypatch.setattr(rv.radio_api, k,
                            lambda *a, **k2: [])
    monkeypatch.setattr(rv.radio_api, "rows_codec",
                        lambda *a, **k2: [])
    monkeypatch.setattr(rv.radio_api, "search_rows",
                        lambda *a, **k2: [])
    _nav(win, "radio")
    page = win.radioPage
    names = set()

    def collect():
        names.clear()
        names.update(page.model.row_dict(n).get("name", "")
                     for n in range(page.model.rowCount()))
        return "Radio Paradise - Mellow" in names
    qtbot.waitUntil(collect, timeout=8000)
    assert "Radio Paradise - Main" in names
    # the API FLAC twin folded into the -Main card, not a new one
    assert not any(n.strip() == "Radio Paradise" for n in names)


def test_round43_stream_table_no_os_blue(win, qtbot):
    """The inline stream table must never show the OS-blue
    selection band; selected row = dark SURFACE + amber text,
    playing row stays SUCCESS-green (r43 item 4)."""
    from PySide6.QtGui import QImage, QPalette  # noqa: F401

    _nav(win, "radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 18,
                    timeout=5000)
    i = next(n for n in range(page.model.rowCount())
             if page.model.row_dict(n).get("sid") == "rp-main")
    page._selected(page.model.index(i))
    tbl = page.table
    assert tbl.rowCount() >= 2
    # mark one row as playing (green), then select ANOTHER row
    play_url = tbl.item(0, 1).data(Qt.ItemDataRole.UserRole)["url"]
    tbl.set_playing(play_url)
    tbl.setCurrentCell(1, 0)
    qtbot.wait(150)
    img = tbl.viewport().grab().toImage()
    w = img.width()

    def band(y0, y1):
        def is_blue(px):
            r, g, b = (px >> 16) & 255, (px >> 8) & 255, px & 255
            return b > r + 30 and b > g + 30
        surf = blue = 0
        xw = int(w * 0.55)
        for y in range(max(0, y0), min(img.height(), y1), 2):
            for x in range(0, xw - 4, 2):
                c = img.pixel(x, y)
                r, g, b = (c >> 16) & 255, (c >> 8) & 255, \
                    c & 255
                if abs(r - 0x1F) <= 8 and abs(g - 0x22) <= 8 \
                        and abs(b - 0x29) <= 8:
                    surf += 1
                if is_blue(c) and is_blue(img.pixel(x + 2, y)) \
                        and is_blue(img.pixel(x + 4, y)):
                    blue += 1
        return surf, blue

    def band_of(row):
        y0 = tbl.rowViewportPosition(row)
        y1 = y0 + tbl.rowHeight(row)
        return band(y0 + 3, y1 - 3)

    surf0, blue0 = band_of(0)   # playing row
    surf1, blue1 = band_of(1)   # selected row
    assert blue0 == 0 and blue1 == 0
    assert surf1 >= 60, f"selected band {surf1}"
    # playing row: SUCCESS-green text pixels (hue test)
    y0 = tbl.rowViewportPosition(0)
    y1 = y0 + tbl.rowHeight(0)
    green = 0
    for y in range(y0, min(img.height(), y1)):
        for x in range(0, w, 2):
            c = img.pixel(x, y)
            r, g, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
            if g > r + 40 and g > b + 15 and g > 150:
                green += 1
    assert green >= 20, f"green {green}"


def test_round44_capture_view(win, qtbot, monkeypatch):
    """System Capture 再設計: 4カード構造 + STREAMS 一覧（stub pactl
    実測形状）+ 行単位 move + Route All トグル + 大型メーター緑描画。"""
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QPushButton

    from pure_player.core import capture
    _nav(win, "capture")
    pg = win.capturePage
    for name in ("btnSinkToggle", "btnDaemonToggle", "btnRouteAll",
                 "btnLat_10", "btnLat_20", "btnLat_50",
                 "btnRefreshStreams", "captureLevel", "lblInFormat",
                 "lblCaptureStatus", "streamsTable"):
        assert win.findChild(object, name) is not None, name
    assert pg.tree.columnCount() == 5
    hdr = pg.tree.headerItem()
    assert hdr.text(0) == "App"
    assert hdr.text(4) == "Route"
    # round 51: stub BEFORE asserting the empty state — a QAudioSink
    # stream from a previous test may still be closing on PipeWire
    # (real list raced non-deterministically otherwise)
    monkeypatch.setattr(capture, "list_sink_inputs", lambda: [])
    win._refresh_capture_status()
    assert pg.lblGuide.isVisible()          # 空 = 日本語ガイド
    # ---- stub: 実測 fixture と同じ形 ─────────────────────────────
    rows = [
        {"id": "701", "sink": "65", "spec": "s16le 2ch 48000Hz",
         "app": "firefox", "media": "YouTube", "corked": "no",
         "pid": "991", "latency": ""},
        {"id": "702", "sink": "32026",
         "spec": "float32le 2ch 48000Hz", "app": "vlc",
         "media": "mix.mp3", "corked": "no", "pid": "992",
         "latency": ""},
        # round 45: Pure Player 自身の stream は一覧から除外される
        {"id": "703", "sink": "32026",
         "spec": "float32le 2ch 48000Hz", "app": "pure-player",
         "media": "pure-player output", "corked": "no",
         "pid": "1", "latency": ""},
    ]
    sinks = [{"id": "65", "name": "alsa_output.usb-RME_Babyface",
              "spec": "s32le 2ch 48000Hz", "state": "SUSPENDED"},
             {"id": "32026", "name": capture.SINK_NAME,
              "spec": "float32le 2ch 48000Hz", "state": "RUNNING"}]
    monkeypatch.setattr(capture, "list_sink_inputs", lambda: rows)
    monkeypatch.setattr(capture, "list_sinks", lambda: sinks)
    monkeypatch.setattr(capture, "sink_loaded", lambda: True)
    monkeypatch.setattr(capture, "sink_spec",
                        lambda name=None: "float32le 2ch 48000Hz")
    monkeypatch.setattr(capture, "current_latency", lambda: 20000)
    monkeypatch.setattr(capture, "unit_enabled", lambda: False)
    monkeypatch.setattr(capture, "unit_installed", lambda: False)
    win._refresh_capture_status()
    assert pg.tree.topLevelItemCount() == 2
    assert not pg.lblGuide.isVisible()
    names = [pg.tree.topLevelItem(i).text(0)
             for i in range(pg.tree.topLevelItemCount())]
    assert "pure-player" not in names and "vlc" in names
    it0 = pg.tree.topLevelItem(0)
    it1 = pg.tree.topLevelItem(1)
    assert it0.text(0) == "firefox"
    assert it1.text(3) == "Pure Player"
    assert it1.foreground(3).color() == QColor(S.SUCCESS)
    # ゼブラ（round20 方式: モデル背景 BASE/PANEL 交互）
    def _name(v):
        c = v.color() if hasattr(v, "color") else v
        return QColor(c).name()
    assert _name(it0.data(0, Qt.ItemDataRole.BackgroundRole)) \
        == S.BASE.lower()
    assert _name(it1.data(0, Qt.ItemDataRole.BackgroundRole)) \
        == S.PANEL.lower()
    assert "32-bit Float Stereo" in pg.lblInFormat.text()
    assert pg.lblStreamCount.text().startswith("1 active stream")
    # ---- 行の move トグル → 実 move 呼び出し（stub）───────────
    moved: list[tuple] = []
    monkeypatch.setattr(
        capture, "move_sink_input",
        lambda sid, tgt: moved.append((sid, str(tgt))) or True)
    b0 = pg.tree.itemWidget(it0, 4)
    assert isinstance(b0, QPushButton)
    assert b0.text() == "Send to Pure Player"
    b0.click()
    qtbot.waitUntil(lambda: bool(moved), timeout=3000)
    assert moved[0][0] == "701" and moved[0][1] == "32026"
    # ---- Route All トグル: 既定→PurePlayer→既定へ往復 ─────────
    state = {"d": "alsa_output.usb-RME_Babyface"}
    monkeypatch.setattr(capture, "default_sink",
                        lambda: state["d"])
    monkeypatch.setattr(
        capture, "set_default_sink",
        lambda n: state.__setitem__("d", n) or True)
    monkeypatch.setattr(capture, "reown_streams",
                        lambda sid, pid=None: 0)
    _click(qtbot, win, "btnRouteAll")
    assert state["d"] == capture.SINK_NAME
    assert pg.btnRoute.isChecked()
    # v1.6.5: default=PurePlayer でもヘッダー DAC ツールチップとカードは
    # 物理 DAC 名を維持（チップ本体は機種名省略の "DAC: — [DSP ...]"）
    from pure_player.core.backends import qt_output
    monkeypatch.setattr(qt_output, "current_sink_name",
                        lambda: "Pure")
    win._refresh_path()
    chip = win.header.findChild(QLabel, "chipDac")
    dtxt = chip.text()
    dtip = chip.toolTip()
    assert "Pure" not in dtxt
    assert "Pure" not in dtip
    assert "RME" in dtip or "Babyface" in dtip, dtip
    assert "RME Babyface" in pg.lblDac.text(), \
        pg.lblDac.text()
    _click(qtbot, win, "btnRouteAll")
    assert state["d"] == "alsa_output.usb-RME_Babyface"
    assert not pg.btnRoute.isChecked()
    # ---- latency セグメントが set_badges  read-back で点く ────
    pg.set_badges(True, False, False, False, False, False,
                  20000, "RME Babyface")
    assert pg.latBtns[20].isChecked()
    assert not pg.latBtns[10].isChecked()
    # ---- 大型メーター: 0.5 の信号で #34D399 緑が描かれる ─────
    # (実機では engine 起動中に _cap_tick が実レベルで上書きする。
    #  test の stub 値を保持するため engine 供給だけ止めて検証)
    monkeypatch.setattr(win.cap_engine, "active", False)
    pg.level.apply_spec(win.spec)
    pg.level.set_active(True)
    pg.level.set_levels(0.5, 0.5, 0.2, 0.2)
    qtbot.wait(60)
    img = pg.level.grab().toImage()
    green = 0
    for y in range(0, img.height(), 3):
        for x in range(0, img.width(), 3):
            c = img.pixel(x, y)
            r, g, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
            if g > r + 40 and g > b + 15 and g > 150:
                green += 1
    assert green >= 60, f"green={green}"


def test_round48_ram_readout_header_and_settings(win, qtbot):
    """Round 48: while a local file plays, the header DAC chip
    grows a live • RAM: suffix, the Settings ▸ Audio Output tab
    shows the real usage line (green, 待機中 when stopped), and
    Internet Radio playback must not show any RAM suffix."""
    from pure_player.core.models import FormatInfo, TrackRef
    al = next(a for a in win.db.albums()
              if a["title"] == "Multi File Album")
    refs = [r.ref_json() for r in (
        library_db.row_to_ref(r)
        for r in win.db.album_tracks(al["id"]))]
    win._play_items(refs)
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=3000)
    qtbot.waitUntil(
        lambda: win.player.cache_status()["usage"] > 0,
        timeout=5000)
    win._refresh_path()
    ram = win.header.findChild(QLabel, "chipRam")
    chip = win.header.findChild(QLabel, "chipDac")
    assert ram is not None and ram.isVisible()
    assert "RAM:" in ram.text() and "MB" in ram.text()
    assert "RAM:" not in (chip.text() or "")
    dlg = _open_settings(qtbot, win)
    dlg.tabs.setCurrentIndex(2)          # Audio Output
    lab = dlg.findChild(QLabel, "cfgCacheStatus")
    assert lab is not None
    dlg._cache_live()
    assert "現在のRAMキャッシュ" in dlg._audio_rows["ram_live"][0].text()
    assert "MB" in lab.text() and "曲" in lab.text()
    win.player.stop()
    qtbot.waitUntil(lambda: win.player.current is None,
                    timeout=3000)
    dlg._cache_live()
    assert "待機中" in lab.text()
    dlg.close()
    # v1.5.1: header ALWAYS shows actual cached RAM (unified with Settings)
    win.player.live = True
    win.player.current = TrackRef(
        file_path="http://example/stream",
        fmt=FormatInfo(kind="radio", codec_label="FLAC"))
    win._refresh_path()
    assert ram.isVisible() and "RAM:" in ram.text() and "MB" in ram.text()
    win.player.current = None
    win.player.live = False


def test_round48_signalpath_ram_survives_elision(qapp):
    """Round 48: fit() must elide DAC/IN chips BEFORE touching the
    RAM tail element — the user rule is that the RAM readout stays
    fully readable while local playback runs."""
    from pure_player.ui.signalpath import SignalPath
    sp = SignalPath()
    sp.set_font(15)
    sp.set_parts("WAV 16bit/44.1kHz Stereo", "PipeWire",
                 "Babyface float32/44.1kHz [DSP active]")
    sp.set_ram("•  RAM: 486 MB")
    sp.show()
    qapp.processEvents()
    assert sp.lblRam.isVisible()
    nat = sp.natural_width()
    sp.fit(nat - 320)                 # force overflow on purpose
    qapp.processEvents()
    assert "RAM: 486 MB" in sp.lblRam.text()
    assert "…" not in sp.lblRam.text()
    cut = [w for w in (sp.chipDac, sp.chipIn) if "…" in w.text()]
    assert cut, "DAC/IN must absorb the squeeze instead"
    sp.set_ram("")
    assert not sp.lblRam.isVisible()
    assert sp.natural_width() < nat
    sp.deleteLater()


def test_round49_palette_extraction_and_default_dark_bg(qapp):
    """Round 49: dominant-colour extraction is clamped into the
    dark band (V 18-32 %) so white text stays readable; a jacket
    split red/blue returns both hues; no image -> [] and the view
    falls back to the charcoal/amber/slate default (also dark)."""
    from PySide6.QtGui import QColor, QImage

    from pure_player.ui.cover_view import DEFAULT_PALETTE, extract_palette
    img = QImage(64, 64, QImage.Format.Format_RGB32)
    img.fill(QColor(0, 0, 0))
    for x in range(64):
        for y in range(64):
            img.setPixel(x, y, QColor(210, 40, 40).rgb()
                         if x < 32 else QColor(40, 40, 225).rgb())
    pal = extract_palette(img, 3)
    assert len(pal) >= 2
    for c in pal:
        assert 0.16 <= c.valueF() <= 0.34
    h0 = pal[0].hslHue()
    assert 0 <= h0 < 40 or h0 > 320          # red family first
    h1 = pal[1].hslHue()
    assert 180 < h1 < 280                   # blue family second
    assert extract_palette(None) == []
    assert extract_palette(QImage()) == []
    for c in DEFAULT_PALETTE:               # fallback is dark too
        assert 0.10 <= c.valueF() <= 0.35


def test_round49_cover_view_layout_typography_cursor(win, qtbot):
    """Round 49: 2-column layout (jacket 320-360 px left, left-
    aligned 34/21/17/13px typography right), the pointer is NEVER
    blank, and playing a real track fills the lines + extracts a
    palette from the jacket."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QWidget
    _click(qtbot, win, "btnView_cover")
    win.resize(1400, 900)
    qtbot.wait(200)
    cv = win.direct
    # spec 4: no BlankCursor anywhere in the page
    assert cv.cursor().shape() == Qt.CursorShape.ArrowCursor
    blanks = [w for w in cv.findChildren(QWidget)
              if w.cursor().shape() == Qt.CursorShape.BlankCursor]
    assert blanks == []
    # layout: hero rounded jacket (v1.6.8 Luxe Gallery: up to 560 px) + bottom visualizer
    side = cv.art.width() - 2 * cv.art.PAD
    assert 280 <= side <= 560
    assert cv.spectrum.height() >= 115
    assert cv.spectrum.y() > cv.art.y()      # visualizer below
    # typography (v1.6.8 Luxe Gallery: 38-44 / 24 / 19 / 13 px)
    assert ("font-size:44px" in cv.lblTitle.styleSheet()
            or "font-size:38px" in cv.lblTitle.styleSheet())
    assert "#F8FAFC" in cv.lblTitle.styleSheet()
    assert "font-size:24px" in cv.lblArtist.styleSheet()
    assert "#D4A359" in cv.lblArtist.styleSheet()
    assert "font-size:19px" in cv.lblAlbum.styleSheet()
    assert "#CBD5E1" in cv.lblAlbum.styleSheet()
    assert "13px" in cv.badgeIn.styleSheet()
    assert "#CBD5E1" in cv.badgeIn.styleSheet()
    # live content: play the real demo album
    al = next(a for a in win.db.albums()
              if a["title"] == "Multi File Album")
    refs = [r.ref_json() for r in (
        library_db.row_to_ref(r)
        for r in win.db.album_tracks(al["id"]))]
    win._play_items(refs)
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=5000)
    qtbot.wait(300)
    cur = win.player.current
    assert cv.lblTitle.text() == cur.title
    assert cur.performer in cv.lblArtist.text()
    assert cv.badgeIn.text().startswith("WAV 16bit")
    assert not cv.badgeOut.isVisible()
    assert not cv.art._raw.isNull()          # jacket loaded
    assert len(cv._palette) >= 1             # colors extracted
    assert cv.art._palette == cv._palette
    # spectrum graphic accumulates the player's measured levels
    g = cv.spectrum
    g._tick()
    assert sum(g._cur) > 0
    win.player.stop()


def test_round49_cover_view_default_bg_without_artwork(win,
                                                       qtbot):
    """Round 49: without artwork the view keeps an EMPTY palette —
    the charcoal/dark-amber/slate default paints, and the widget
    still grabs cleanly (no crash, dark result)."""
    from PySide6.QtGui import QColor
    _click(qtbot, win, "btnView_cover")
    win.resize(1400, 900)
    qtbot.wait(200)
    cv = win.direct
    cv.set_track("Ghost Title", "Nobody", "",
                 "—", "…", None, art_path="")
    assert cv._palette == []
    win.grab().save("/tmp/round49_cover_nocover.png")
    img = cv.grab().toImage()
    dark = 0
    tot = 0
    for y in range(10, img.height() - 200, 17):
        for x in range(10, img.width() - 10, 17):
            c = QColor(img.pixel(x, y))
            tot += 1
            if c.value() < 120:
                dark += 1
    assert tot > 0
    assert dark / tot > 0.9                # background stays dark


def test_round50_spectrum_density_gaps_and_peaks(win, qtbot):
    """Round 50 / v1.6.8: 96 core bands (1:1 with AudioSyncTap),
    48 refined minimal bars in 'bars' mode with zero dead gaps,
    peak-hold caps that decay smoothly, and palette accent tracking."""
    from PySide6.QtGui import QColor

    from pure_player.core.player import SPEC_BANDS
    _click(qtbot, win, "btnView_cover")
    win.resize(1400, 900)
    qtbot.wait(200)
    cv = win.direct
    g = cv.spectrum
    g.set_mode("bars")
    qtbot.wait(50)
    assert g.BARS == SPEC_BANDS == 96     # core bands 1:1
    assert g.DISP_BARS == 48              # refined minimal bars
    assert g.sizeHint().height() >= 120
    # accent from a chromatic jacket palette (blue -> blue wave)
    g.set_palette([QColor("#20365E"), QColor("#15161A")])
    hue = g._accent.hslHue()
    assert 180 < hue < 280
    g.set_palette([])                     # no art -> house amber
    assert abs(g._accent.hslHue() - 37) < 12
    # deterministic physics (NOT simulated visuals): the test
    # drives the SAME _apply the ticker uses
    ramp = [0.25 + 0.70 * i / (g.BARS - 1)
            for i in range(g.BARS)]
    for _ in range(8):
        g._apply(ramp, True)
    assert all(c > 0.2 for c in g._cur)   # every band alive
    assert all(c > 0.2 for c in g._disp)  # every display bar alive
    g._apply([0.0] * g.BARS, False)       # note ends: peaks float
    g._tick()
    img = g.grab().toImage()
    w, h = g.width(), g.height()
    assert h >= 120

    def lit(x: int, y: int) -> bool:      # warm/luminous bar pixel
        if not (0 <= x < w and 0 <= y < h):
            return False
        c = img.pixel(x, y)
        r, gg, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
        return (r + gg + b) > 120

    span_w = min(float(w) * 0.88, 1280.0)
    x0 = (w - span_w) / 2.0
    slot = span_w / g.DISP_BARS
    dead = 0
    for i in range(1, g.DISP_BARS - 1):
        x = int(x0 + (i + 0.5) * slot)
        found = False
        for y in range(h - 8, max(0, h - 120), -1):
            if lit(x, y) or lit(x - 1, y) or lit(x + 1, y):
                found = True
                break
        if not found:
            dead += 1
    assert dead == 0, f"missing-teeth bars: {dead}"
    # slow gravity: peaks decay smoothly
    first = max(g._pk)
    for _ in range(8):
        g._apply([0.0] * g.BARS, False)
    assert 0.0 < max(g._pk) < first       # falling, not gone
    for _ in range(300):
        g._apply([0.0] * g.BARS, False)
    assert max(g._pk) < 0.05              # finally settled
    g.set_mode("silk")
    win.player.stop()


def test_round50_format_pill_and_typography(win, qtbot):
    """Round 50 / v1.6.8: the format line lives in a dark-glass pill badge
    (bordered, rounded), and the typography follows Luxe Gallery scale."""
    _click(qtbot, win, "btnView_cover")
    win.resize(1400, 900)
    qtbot.wait(200)
    cv = win.direct
    pill = cv.pill
    assert pill.objectName() == "coverFormatPill"
    ps = pill.styleSheet()
    assert "border: 1px" in ps and "border-radius" in ps
    assert cv.badgeIn.parent() is pill
    st = cv.lblTitle.styleSheet()
    assert ("font-size:44px" in st or "font-size:38px" in st) and "#F8FAFC" in st
    assert "font-size:24px" in cv.lblArtist.styleSheet()
    assert "font-size:19px" in cv.lblAlbum.styleSheet()
    assert "font-size:13px" in cv.badgeIn.styleSheet()
    assert "monospace" in cv.badgeIn.styleSheet().lower()
    # v1.5.2: format only (header already shows IN -> OUT -> DAC)
    cv.set_paths("WAV 16bit/44.1kHz Stereo", "ALSA")
    assert cv.badgeIn.text() == "WAV 16bit/44.1kHz Stereo"
    assert not cv.badgeOut.isVisible()


# ---------- external file/folder D&D + Add to Library (round 54) --

def test_round54_external_drop_and_add_library(win, qtbot,
                                               tmp_path):
    """Whole-window drop → queue drawer opens, the track plays
    immediately with an ACCENT (unregistered) title; Add to
    Library copies it into the music root (Unknown Artist / Unknown
    Album), the scan re-indexes, the queue relinks to the DB row
    (normal color) and the button pulse stops."""
    from PySide6.QtCore import QMimeData, QPointF, QUrl
    from PySide6.QtGui import QDropEvent

    from pure_player.core import demo as _demo

    win.resize(1600, 900)
    qtbot.wait(300)
    # a FOLDER drop: two untagged WAVs (folder scanning is part
    # of the requirement; row0 plays, row1 shows the unregistered
    # ACCENT color — the playing row itself stays #34D399 by spec)
    ext = tmp_path / "incoming"
    ext.mkdir()
    _demo._write_wav(str(ext / "99.Visitor.wav"),
                     _demo._sine(3.0, 510.0, 44100, 0.3),
                     44100, 16)
    _demo._write_wav(str(ext / "88.Second.wav"),
                     _demo._sine(3.0, 610.0, 44100, 0.3),
                     44100, 16)
    music = win.music_root

    # NOTE (round 30 lineage): QDropEvent does NOT own its
    # QMimeData — the payload must stay referenced in this scope
    # or the event dangles (measured segfault otherwise).
    def _drop_data():
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(str(ext))])
        return md

    def _drop_ev(md):
        return QDropEvent(
            QPointF(500, 400), Qt.DropAction.CopyAction, md,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier)

    # 1) drag-enter shows the amber frame (urls ONLY)
    md1 = _drop_data()
    win.dragEnterEvent(_drop_ev(md1))
    assert win._dropHl.isVisible()
    from PySide6.QtGui import QDragLeaveEvent
    win.dragLeaveEvent(QDragLeaveEvent())
    assert not win._dropHl.isVisible()
    # the app's internal D&D (text payload, no urls) must NOT
    # trigger the overlay
    md2 = QMimeData()
    md2.setText(json.dumps([{"title": "internal"}]))
    ev2 = QDropEvent(
        QPointF(500, 400), Qt.DropAction.MoveAction, md2,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier)
    win.dragEnterEvent(ev2)
    assert not win._dropHl.isVisible()

    # 2) drop → drawer auto-opens, first track starts immediately
    md3 = _drop_data()
    win.dragEnterEvent(_drop_ev(md3))
    win.dropEvent(_drop_ev(md3))
    qp = win.queuePanel
    table = qp.table
    qtbot.waitUntil(lambda: qp.isVisible()
                    and table.rowCount() == 2, timeout=6000)
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=6000)
    assert win.player.current.is_unregistered
    assert table.row_ref(0).is_unregistered
    assert table.row_ref(1).is_unregistered
    # expand_paths sorts deterministically: 88.Second, 99.Visitor
    assert table.item(0, 1).text() == "Second"   # prefix stripped
    assert table.item(1, 1).text() == "Visitor"
    # playing row: green marker wins; idle unregistered: ACCENT
    assert table.item(1, 1).foreground().color().name().upper() \
        == S.ACCENT.upper()
    assert table._playing_row == 0
    assert qp.btnAddLib.text() == "Add to Library"
    assert qp.btnAddLib.isVisible()
    qtbot.waitUntil(lambda: qp._lib_needs
                    and qp._libTimer.isActive(), timeout=3000)
    # the NEW badge path is exercised by this very row paint
    # (playing + unregistered delegate branch) — no crash, and
    # the row's playing marker wins over the amber color
    assert table._playing_row == 0 or \
        win.player.current_queue_index() == 0

    # 3) Add to Library → copy + scan + relink + attention off
    qtbot.mouseClick(qp.btnAddLib, Qt.MouseButton.LeftButton)

    msgs: list = []
    _real_sm = win.status.showMessage

    def _spy_msg(text, timeout=0):
        msgs.append(str(text))
        return _real_sm(text, timeout)

    win.status.showMessage = _spy_msg

    def _done() -> bool:
        if getattr(win, "_scanning", False):
            return False
        if table.rowCount() != 2:
            return False
        return all(
            (r := table.row_ref(i)) is not None
            and not r.is_unregistered
            for i in (0, 1))

    qtbot.waitUntil(_done, timeout=20000)
    dst = os.path.join(music, "Unknown Artist", "Unknown Album",
                       "99.Visitor.wav")
    assert os.path.isfile(dst)
    assert os.path.isfile(os.path.join(music, "Unknown Artist",
                                       "Unknown Album",
                                       "88.Second.wav"))
    ref = table.row_ref(1)
    assert ref.file_path.endswith("99.Visitor.wav")
    assert ref.file_path.startswith(music)
    assert ref.track_id > 0 and ref.album_id > 0
    # idle registered row → normal TEXT color again
    wi = table.item(1, 1)
    assert wi.foreground().color().name().upper() == S.TEXT.upper()
    assert not qp._lib_needs
    assert not qp._libTimer.isActive()
    assert qp.btnAddLib.styleSheet() == ""
    assert any("Added to Library" in m for m in msgs), msgs
    # original untouched (copy, not move)
    assert os.path.isfile(str(ext / "99.Visitor.wav"))
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=3000)


def test_round54_queue_menu_add_library_rows(win, qtbot,
                                             tmp_path,
                                             monkeypatch):
    """Right-click "Add to Library" exists in the queue menu and is
    enabled only when the selected rows include unregistered
    (dropped) items."""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QMenu

    from pure_player.core import demo as _demo
    from pure_player.core import drop_import
    from pure_player.ui import queue_view as qv_mod

    win.resize(1600, 900)
    qtbot.wait(300)
    qp = _open_queue(win, qtbot)
    table = qp.table
    _a, refs = _queue_seed(win, 1)          # registered
    ext = tmp_path / "ext54"
    ext.mkdir()
    p = ext / "01.New Song.wav"
    _demo._write_wav(str(p),
                     _demo._sine(2.0, 620.0, 44100, 0.3),
                     44100, 16)
    temp = drop_import.temp_refs(
        drop_import.expand_paths([str(p)]),
        drop_import.IdPool())
    win.player.set_queue(list(refs) + list(temp), 0)
    qtbot.waitUntil(lambda: table.rowCount() == 2, timeout=3000)
    assert table._unreg(1) and not table._unreg(0)
    captured: dict = {}

    class FakeMenu(QMenu):
        def exec(self, _pos):
            acts = {a.text(): a for a in self.actions()}
            captured["has"] = "Add to Library" in acts
            if captured["has"]:
                captured["en"] = \
                    acts["Add to Library"].isEnabled()
            return 0
    monkeypatch.setattr(qv_mod, "QMenu", FakeMenu)

    table.selectRow(1)                     # unregistered row
    table._menu(QPoint(30,
                       table.rowViewportPosition(1) + 4))
    assert captured.get("has") is True
    assert captured.get("en") is True

    captured.clear()
    table.selectRow(0)                     # registered only
    table._menu(QPoint(30,
                       table.rowViewportPosition(0) + 4))
    assert captured.get("has") is True
    assert captured.get("en") is False
    win.player.stop()


def test_round54_playing_title_keeps_full_font(win, qtbot,
                                               tmp_path):
    """The NEW pill's small font must NOT leak into the row title:
    glyph height of the PLAYING (green) title == the idle
    unregistered (amber) title height (user screenshot regression)."""
    from pure_player.core import demo as _demo
    from pure_player.core import drop_import

    win.resize(1600, 900)
    qtbot.wait(300)
    ext = tmp_path / "fonts55"
    ext.mkdir()
    _demo._write_wav(str(ext / "01.Tall Title.wav"),
                     _demo._sine(3.0, 510.0, 44100, 0.3),
                     44100, 16)
    _demo._write_wav(str(ext / "02.Tall Title.wav"),
                     _demo._sine(3.0, 610.0, 44100, 0.3),
                     44100, 16)
    qp = _open_queue(win, qtbot)
    table = qp.table
    refs = drop_import.temp_refs(
        drop_import.expand_paths([str(ext)]),
        drop_import.IdPool())
    win.player.set_queue(list(refs), 0)
    win.player.play()
    qtbot.waitUntil(lambda: table.rowCount() == 2, timeout=3000)
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=6000)
    assert table._playing_row == 0
    assert table.item(1, 1).text() == "Tall Title"

    dpr = win.devicePixelRatioF()
    img = table.viewport().grab().toImage()
    cx0 = int(table.columnViewportPosition(1) * dpr) + 4
    cx1 = int((table.columnViewportPosition(1)
               + table.columnWidth(1)) * dpr) - 4

    def green(r, g, b):
        return g > 150 and g > r + 40 and g > b + 15

    def amber(r, g, b):
        return r > 140 and 80 < g < 190 and b < 120 and r > g > b

    def glyph_height(row, hue):
        y0 = table.rowViewportPosition(row)
        h = table.rowHeight(row)
        top = bot = None
        for yy in range(int(y0 * dpr) + 3,
                        int((y0 + h) * dpr) - 3):
            cnt = 0
            for xx in range(cx0, cx1):
                c = img.pixel(xx, yy)
                if hue((c >> 16) & 255, (c >> 8) & 255, c & 255):
                    cnt += 1
            if cnt >= 2:
                if top is None:
                    top = yy
                bot = yy
        return 0 if top is None else bot - top + 1

    h_play = glyph_height(0, green)     # playing row title = green
    h_idle = glyph_height(1, amber)    # idle unregistered = amber
    assert h_idle > 10 and h_play > 10
    assert abs(h_play - h_idle) <= 2, f"{h_play} vs {h_idle}"
    # the NEW pill is still drawn on the playing row (amber band)
    assert h_play > 0 and glyph_height(0, amber) > 0
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=3000)


# ---------------------------------------------------------------------------
# design-finish round 1 (2026-12-02): layout / line unification
# ---------------------------------------------------------------------------

def test_round1_idle_bar_has_no_em_dash(win, qtbot):
    """User rule: before any playback the bottom-left block shows
    EMPTY text — the '—' placeholder is gone (the r11 signal-path
    '—' chips in the header are a different, unaffected element)."""
    for lbl in (win.bar.lblTrack, win.bar.lblAlbum,
                win.bar.lblArtist):
        assert lbl.text() not in ("—", "-", "–")
    assert win.bar.lblTrack.text() == ""


def test_round1_header_and_footer_single_lines(win, qtbot):
    """User spec: header is a FIXED 56px line, footer a FIXED 76px
    line; every control on them is one uniform 34px row sharing the
    exact same vertical center."""
    win.resize(1600, 900)
    qtbot.wait(350)
    spec = win.spec
    assert spec.header_h == 56 and spec.bar_h == 76
    hdr, bar = win.header, win.bar
    assert hdr.height() == 56
    hcy = hdr.height() // 2
    for wgt in (list(hdr.view_btns) + [hdr.modeCombo,
                                       hdr.btnSysOpt,
                                       hdr.btnSettings]):
        assert wgt.height() >= spec.btn_h - 1, wgt.objectName()
        assert abs((wgt.y() + wgt.height() // 2) - hcy) <= 2, (
            wgt.objectName(), wgt.y(), wgt.height())
    bcy = bar.height() // 2
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QSlider

    def center_in_bar(w):
        # widgets may live inside the fixed volume stack (page-
        # local y) — compare in ONE frame (bar coords)
        return w.mapTo(bar, QPoint(0, w.height() // 2)).y()

    for wgt in (bar.btnPrev, bar.btnStop, bar.btnNext,
                bar.vol, bar.deviceCombo, bar.btnQueue,
                bar.btnVolMute):
        if not wgt.isVisible():
            continue
        if not isinstance(wgt, QSlider):
            # sliders are thin by nature — only their CENTER must
            # join the line; buttons/combos are the 34px controls
            assert wgt.height() >= spec.btn_h - 1, wgt.objectName()
        assert abs(center_in_bar(wgt) - bcy) <= 2, (
            wgt.objectName(), wgt.y(), wgt.height())
    # batch7: the volume slider now lives INSIDE the fixed-width
    # stack page (its y() is page-local) — assert the shared line
    # itself instead: identical in both pages, on the bar center.
    assert bar.volStack.height() == spec.btn_h
    assert abs(bar._vol_line_y(bar.height()) - bcy) <= 2
    assert abs((bar.volStack.y()
                + bar.volStack.height() // 2) - bcy) <= 2


def test_round1_sysopt_badge_gradient_and_led(win, qtbot):
    """User spec: OPT badge = dark metallic gradient pill
    (#1E222B→#161920, border #323846) + status LED — green when
    fully effective, amber when the OS permissions are missing."""
    from PySide6.QtCore import QRect
    b = win.header.btnSysOpt
    assert b.objectName() == "btnSysOpt"
    assert not b.isCheckable()          # status badge, not a toggle
    b.set_led(True, True)
    qtbot.wait(50)
    img = b.grab().toImage()

    def near(c, hexv, tol=14):
        r0, g0, b0 = (int(hexv[i:i + 2], 16)
                      for i in (1, 3, 5))
        return (abs(c.red() - r0) <= tol and abs(c.green() - g0) <= tol
                and abs(c.blue() - b0) <= tol)

    rect = QRect(0, 0, img.width(), img.height())
    body = 0
    green = 0
    for y in range(rect.height()):
        for x in range(rect.width()):
            c = img.pixelColor(x, y)
            if near(c, "#1E222B") or near(c, "#161920"):
                body += 1
            r, g, bl = c.red(), c.green(), c.blue()
            if g > 150 and r < 120 and 90 < bl < 200:
                green += 1
    assert body >= 60, body            # metallic gradient fill
    assert green >= 6, green          # LED lit green
    b.set_led(False, True)            # OS permissions missing
    qtbot.wait(50)
    img = b.grab().toImage()
    amber = 0
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            r, g, bl = c.red(), c.green(), c.blue()
            if r > 140 and 80 < g < 190 and bl < 120 and r > g > bl:
                amber += 1
    assert amber >= 6, amber          # LED turns amber


def test_round2_status_band_fixed_blend(win, qtbot):
    """design-finish round 2 (replaces the round-1 hide/show
    toggle, which re-flowed the window on every notification):
    the status band is ALWAYS present at a fixed 22px height,
    blended into the player bar (identical dark background, no
    border/grip per QSS), and a notification only writes TEXT that
    is cleared after 4 s — the band and the whole window layout
    NEVER move."""
    from pure_player.ui import styles as S

    qss = S.global_qss(win.spec)
    i = qss.find("QStatusBar {")
    assert i >= 0, "no QStatusBar rule in global QSS"
    body = " ".join(qss[i:qss.find("}", i)].split())
    assert f"background: {S.BASE}" in body          # = bar base
    assert "border: none" in body
    assert "color: #A2ABC0" in body                 # muted text (v1.5.1 brightened)
    assert "QStatusBar::item { border: none; background: transparent; }" in qss  # noqa: E501
    assert "QStatusBar::sizeGrip { width: 0px; height: 0px" in qss               # noqa: E501
    assert win.status.isVisible()
    assert win.status.height() == 22
    assert not win.status.isSizeGripEnabled()
    h0, bar0 = win.height(), win.bar.y()
    win.status.showMessage("temporary user notice")
    assert win.status.isVisible()
    assert win.status.currentMessage().startswith("temporary")
    assert (win.height(), win.bar.y()) == (h0, bar0)  # no shift
    qtbot.waitUntil(lambda: not win.status.currentMessage(),
                    timeout=6000)
    # text cleared — the BAND itself remains, fixed, visible
    assert win.status.isVisible()
    assert win.status.height() == 22
    assert (win.height(), win.bar.y()) == (h0, bar0)


def test_round1_all_pages_share_content_margins(win, qtbot):
    """User rule: the CONTENT of every page begins at the exact
    same lines — top 16px / sides 20px (scaled), one shared
    constant, so switching views never shifts the top edge."""
    from pure_player.ui import styles as S

    want = S.page_margins(win.spec)
    pages = {
        "albums": win.pageAlbums, "recent": win.pageRecent,
        "artists": win.pageArtists, "playlist": win.pagePlaylist,
        "radio": win.radioPage, "audio cd": win.cdPage,
        "capture": win.capturePage, "equalizer": win.console,
        "cover": win.direct,
    }
    for name, pg in pages.items():
        lay = pg.layout()
        assert lay is not None, name
        m = lay.contentsMargins()
        assert (m.left(), m.top(), m.right(), m.bottom()) == want, (
            name, m, want)


def _cover_demo_tracks(win, db):
    albums = [a for a in (dict(x) for x in db.albums())
              if a.get("ntracks", 0) >= 2]
    assert albums, "demo albums missing"
    rows = db.album_tracks(albums[0]["id"])[:2]
    win._play_items([library_db.row_to_ref(r).ref_json()
                     for r in rows])


def test_round2_cover_no_frames_and_left_line(win, qtbot, demo_db):
    """design-finish round 2 (user spec): COVER VIEW shows NO
    rectangular panel/frame around the jacket or behind the text
    block (the layered rounded-rect shadows + widget-rectangle
    bloom are gone — only the edgeless page-level glow remains),
    and the four text lines (title / artist / album / format pill)
    share ONE straight left edge (all margins/padding zero)."""
    _click(qtbot, win, "btnView_cover")
    _cover_demo_tracks(win, demo_db)
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=8000)
    cv = win.direct
    qtbot.wait(400)

    def lx(w):
        return w.mapTo(cv, w.pos()).x()

    xs = [lx(cv.lblTitle), lx(cv.lblArtist), lx(cv.lblAlbum),
          lx(cv.pill)]
    assert max(xs) - min(xs) <= 1, xs
    # the label stylesheets must carry EXPLICIT zero margins and
    # zero padding (round-2 design: left edges on one line — an
    # absent declaration would inherit the global QSS and shift)
    for lbl in (cv.lblTitle, cv.lblArtist, cv.lblAlbum):
        css = lbl.styleSheet().replace(" ", "")
        assert "margin:0px" in css, (lbl.objectName(), css)
        assert "padding:0px" in css, (lbl.objectName(), css)
    panel = cv.findChild(object, "coverTextPanel")
    assert panel is not None
    m = panel.contentsMargins()
    assert (m.left(), m.top(), m.right(), m.bottom()) == (
        0, 0, 0, 0)
    cssp = panel.styleSheet().replace(" ", "")
    assert "background:transparent" in cssp
    assert "border:none" in cssp

    # no rectangular plate around the jacket: sampling the strip
    # just INSIDE the coverArt widget's top border vs just
    # OUTSIDE it must be continuous (the old widget-rectangle
    # background/glow produced a hard step at that border)
    art = cv.art
    img = cv.grab().toImage()
    xm = art.x() + art.width() // 2
    yb = art.y()
    inside = img.pixelColor(xm, yb + 4)
    outside = img.pixelColor(xm, yb - 4)
    d = max(abs(inside.red() - outside.red()),
            abs(inside.green() - outside.green()),
            abs(inside.blue() - outside.blue()))
    assert d <= 18, (inside.name(), outside.name(), d)
    # and the left border of the art widget likewise
    yl = art.y() + art.height() // 2
    il = img.pixelColor(art.x() + 4, yl)
    ol = img.pixelColor(art.x() - 4, yl)
    d2 = max(abs(il.red() - ol.red()), abs(il.green() - ol.green()),
             abs(il.blue() - ol.blue()))
    assert d2 <= 18, (il.name(), ol.name(), d2)


# ------------------------------------------------------------------
# Batch-3: async drop / add-library, duplicate names, single
# double-click path, cover-size restore & hit-test, bounded caches,
# deferred queue rebuilds.
# ------------------------------------------------------------------

def test_batch3_drop_runs_on_worker_with_busy_guard(win, qtbot,
                                                    tmp_path):
    """The expansion + build_refs work moved OFF the GUI thread; the
    busy flag must block a second drop while one is in flight, and
    the worker must use its OWN DB connection (self.db is
    GUI-thread-only)."""
    from pure_player.core import demo as _demo
    ext = tmp_path / "dropsrc"
    ext.mkdir()
    _demo._write_wav(str(ext / "01.drop one.wav"),
                     _demo._sine(2.0, 420.0, 44100, 0.3), 44100, 16)
    win._handle_drop_paths([str(ext)])
    assert win._drop_busy                      # set BEFORE returning
    win._handle_drop_paths([str(ext)])         # must be ignored
    table = win.queuePanel.table
    qtbot.waitUntil(lambda: not win._drop_busy
                    and table.rowCount() == 1, timeout=8000)
    assert table.row_ref(0).is_unregistered
    assert win._drop_pool._n >= 2          # persistent pool survives
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=3000)


def test_batch3_add_to_library_busy_and_relink(win, qtbot,
                                               tmp_path):
    """Add-to-Library (copy + scan + relink) runs in a worker; the
    click must latch _addlib_busy synchronously and the relink must
    land on the exact registered rows."""
    from pure_player.core import demo as _demo
    ext = tmp_path / "addlib"
    ext.mkdir()
    _demo._write_wav(str(ext / "07.late song.wav"),
                     _demo._sine(2.0, 450.0, 44100, 0.3), 44100, 16)
    win._handle_drop_paths([str(ext)])
    table = win.queuePanel.table
    qtbot.waitUntil(lambda: not win._drop_busy
                    and table.rowCount() == 1, timeout=8000)
    assert not win._addlib_busy
    win._add_to_library()
    assert win._addlib_busy                    # latched synchronously
    win._add_to_library()                      # ignored while busy

    def _done():
        if win._addlib_busy or getattr(win, "_scanning", False):
            return False
        r = table.row_ref(0)
        return r is not None and not r.is_unregistered

    qtbot.waitUntil(_done, timeout=20000)
    dst = os.path.join(win.music_root, "Unknown Artist",
                       "Unknown Album", "07.late song.wav")
    assert os.path.isfile(dst)
    ref = table.row_ref(0)
    assert ref.file_path == dst and ref.track_id > 0


def test_batch3_duplicate_playlist_name_and_rename_notice(win,
                                                         qtbot,
                                                         monkeypatch):
    """Creating two playlists with the same name must NOT insert a
    second row (IntegrityError → friendly notice), and a sidebar
    rename onto an existing name keeps the old name and emits
    noticeRequested (previously the whole list refresh blew up or
    silently swallowed)."""
    import pure_player.ui.main_window as mw
    import pure_player.ui.sidebar as sb
    monkeypatch.setattr(mw.inputs, "ask_text",
                        lambda *a, **k: ("Dup Name", True))
    win._new_playlist()
    win._new_playlist()
    names = [p["name"] for p in win.db.list_playlists()]
    assert names.count("Dup Name") == 1

    got = []
    win.sidebar.playlists.noticeRequested.connect(got.append)
    other = win.db.create_playlist("Other List")
    win.sidebar.playlists.refresh()
    monkeypatch.setattr(sb.inputs, "ask_text",
                        lambda *a, **k: ("Dup Name", True))
    win.sidebar.playlists._rename(other)
    assert any("already named" in g for g in got), got
    assert [p["name"] for p in win.db.list_playlists()].count(
        "Dup Name") == 1


def test_batch3_playlist_doubleclick_single_emit(win, qtbot):
    """The page-level viewport filter duplicated the double-click
    path (TrackTable.doubleClicked already queues the whole list
    from the row). Exactly ONE playRequested per real double-click."""
    pid = win.db.create_playlist("dbl-one")
    win.db.add_items(pid, [{"title": "one", "file_path": "/x/1.wav"},
                           {"title": "two", "file_path": "/x/2.wav"}])
    win.pagePlaylist.load(pid)
    tt = win.pagePlaylist.tracks
    qtbot.waitUntil(lambda: tt.rowCount() == 2, timeout=4000)
    seen = []
    tt.playRequested.connect(lambda items, start: seen.append(
        (len(items), start)))
    tt.doubleClicked.emit(tt.model().index(1, 0))
    assert len(seen) == 1, seen          # no duplicated path
    assert seen[0] == (2, 1)


def test_batch3_cover_size_restored_next_session(demo_settings,
                                                 demo_db, qtbot,
                                                 monkeypatch):
    """Cover size persisted in settings must be APPLIED at start-up
    (the slider used to reset to the scale default every launch)."""
    from pure_player.core import cd_drive
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    demo_settings.set("cover_size", 240)
    w2 = MainWindow(demo_settings, demo_db,
                    demo_settings.get("music_root"))
    qtbot.addWidget(w2)
    w2.show()
    qtbot.waitUntil(lambda: not getattr(w2, "_scanning", False),
                    timeout=20000)
    for pg in (w2.pageAlbums, w2.pageRecent,
               w2.pageArtists.gridPage):
        assert pg.coverSlider.value() == 240
    assert w2.pageAlbums.grid.gridSize().width() >= 240
    w2.close()


def test_batch3_playmark_hit_follows_slider(win, qtbot):
    """After moving the Cover-size slider the play-mark HIT circle
    must follow the drawn mark (the delegate uses the slider size;
    self.spec still carries the scale default)."""
    from PySide6.QtCore import QPointF

    from pure_player.ui.library_view import JacketDelegate, _shrink
    win.show_view("albums")
    gp = win.pageAlbums
    qtbot.waitUntil(lambda: gp.model.rowCount() > 0, timeout=8000)
    gp.coverSlider.setValue(300)
    qtbot.waitUntil(lambda: gp.grid.gridSize().width() >= 300,
                    timeout=4000)
    qtbot.wait(150)
    idx = gp.model.index(0, 0)
    assert idx.isValid()
    rect = gp.grid.visualRect(idx)
    cur = _shrink(gp.spec, 300)
    cx, cy, _diam = JacketDelegate.mark_geo(rect, cur)
    assert gp._play_hit(idx, QPointF(cx, cy))
    # stale default-size position must NOT hit (this is the exact
    # regression the fix removes; skip if the two happen to overlap)
    ox, oy, od = JacketDelegate.mark_geo(rect, gp.spec)
    if abs(ox - cx) + abs(oy - cy) > od / 2.0 + 4.0:
        assert not gp._play_hit(idx, QPointF(ox, oy))
    gp.coverSlider.setValue(190)


def test_batch3_cover_caches_are_bounded(qapp, tmp_path):
    """The cover pixmap cache and the ALL-card art cache are LRU
    with caps (they used to grow unboundedly for a 1,400-album
    library)."""
    from PySide6.QtGui import QColor, QImage

    from pure_player.ui import library_view as lv
    paths = []
    for i in range(300):
        p = tmp_path / f"c{i:03d}.jpg"
        img = QImage(32, 32, QImage.Format.Format_RGB32)
        img.fill(QColor(20 + (i % 200), 40, 60))
        img.save(str(p), "JPG", 70)
        paths.append(str(p))
    for p in paths:
        assert not lv.load_cover(p, 64).isNull()
    assert 0 < len(lv.COVER_LRU) <= lv.COVER_LRU_MAX
    # an evicted entry still loads correctly afterwards
    assert not lv.load_cover(paths[0], 64).isNull()
    for px in range(60, 260):
        lv._all_artwork(px)
    assert len(lv._ALL_ART) <= lv._ALL_ART_MAX


def test_batch3_queue_panel_defers_rebuild_while_closed(win,
                                                        qtbot):
    """A hidden Play Queue must NOT rebuild (dirty flag); opening
    it applies the pending update in one pass."""
    qp = win.queuePanel
    table = qp.table
    win.bar.btnQueue.click()                  # open
    qtbot.waitUntil(lambda: qp.isVisible(), timeout=3000)
    refs = []
    for a in win.db.albums():
        rows = win.db.album_tracks(a["id"])
        if len(rows) >= 2:
            refs = [__import__("pure_player.core.library_db",
                               fromlist=["row_to_ref"])
                    .row_to_ref(r) for r in rows[:2]]
            break
    assert len(refs) == 2
    win.player.set_queue(refs)
    qtbot.waitUntil(lambda: table.rowCount() == 2, timeout=5000)
    win.bar.btnQueue.click()                  # close
    qtbot.waitUntil(lambda: not qp.isVisible(), timeout=3000)
    more = []
    for a in win.db.albums():
        rows = win.db.album_tracks(a["id"])
        if len(rows) >= 2 and rows[0]["id"] != refs[0].track_id:
            more = [__import__("pure_player.core.library_db",
                               fromlist=["row_to_ref"])
                    .row_to_ref(r) for r in rows[:2]]
            break
    assert len(more) == 2
    win.player.set_queue(refs + more)
    qtbot.wait(400)
    assert table.rowCount() == 2              # DEFERRED (dirty)
    win.bar.btnQueue.click()                  # open again
    qtbot.waitUntil(lambda: table.rowCount() == 4, timeout=5000)
    assert not qp._dirty
    win.player.stop()


def test_batch3_sidebar_drop_payload_validated(win):
    """A JSON list of non-dicts / malformed text must yield NO items
    (foreign MIME payloads used to be stored raw and crashed the
    playlist page on load)."""
    from PySide6.QtCore import QMimeData

    class _Ev:
        def __init__(self, text):
            self._t = text

        def mimeData(self):
            md = QMimeData()
            md.setText(self._t)
            return md

    pls = win.sidebar.playlists
    assert pls._drop_payload(_Ev("[1, 2, 3]")) == []
    assert pls._drop_payload(_Ev("not json {{")) == []
    assert pls._drop_payload(_Ev('{"title": "x"}')) == [
        {"title": "x"}]
    assert pls._drop_payload(
        _Ev('[{"title": "a"}, "junk"]')) == [{"title": "a"}]


def test_round_batch4_radio_to_file_clears_stream_state(win, qtbot, monkeypatch):
    """batch4: source switching must leave no stale radio state —
    starting a FILE clears the stream-row highlight / NOW-PLAYING /
    player.live, and STOPPING a stream clears the highlight too
    (a stopped stream kept looking like the live one in the table).
    Also: an unknown duration (dur == 0, live) no longer keeps the
    PREVIOUS track's total on the bar."""
    import time as _t

    import numpy as _np
    from PySide6.QtWidgets import QApplication as _QA
    from PySide6.QtWidgets import QPushButton

    from pure_player.core import decoder as _dec

    _orig_ff = _dec.FFStream

    class _FakeLiveStream:
        def __init__(self, path, seek_sec=0.0, out_rate=0):
            self.path = path
            self.rate = 44100
            self.channels = 2
            self.alive = False
            self.meta = {}
            self.detected = {}

        def start(self):
            self.alive = True

        def wait_detected(self, timeout=3.0):
            return self.detected

        def read(self):
            if not self.alive:
                return _np.zeros((0, 2), _np.float64)
            _t.sleep(0.05)
            return _np.zeros((2205, 2), _np.float64)

        def stop(self):
            self.alive = False

    def _ff_factory(path, *a, **kw):
        if str(path).startswith(("http://", "https://")):
            return _FakeLiveStream(path, *a, **kw)
        return _orig_ff(path, *a, **kw)

    monkeypatch.setattr(_dec, "FFStream", _ff_factory)

    def _pump(n=8):
        a = _QA.instance()
        for _ in range(n):
            a.processEvents()
            _t.sleep(0.005)

    _nav(win, "radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 18,
                   timeout=5000)
    i = next(n for n in range(page.model.rowCount())
             if page.model.row_dict(n).get("sid") == "rp-main")
    page._selected(page.model.index(i))
    tbl = page.table
    flac_row = next(
        n for n in range(tbl.rowCount())
        if tbl.item(n, 2).text() == "FLAC")
    win.findChild(QPushButton, f"btnStreamPlay_{flac_row}").click()
    qtbot.waitUntil(
        lambda: bool(page._playing_url) and win.player.live,
        timeout=5000)
    win.player.icyChanged.emit("Someone - Something")
    _pump(6)
    assert page._now_text == "Someone - Something"
    assert win.player.live

    # --- switch to a LOCAL album: everything radio-only clears ----
    albs = [dict(a) for a in win.db.albums()]
    assert albs
    win._play_album(albs[0])
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and win.player.current.fmt.kind != "radio",
        timeout=15000)
    # the page-side clear runs in the main_window handlers — queued
    # cross-thread signals that can lag the player-side state under
    # suite load (same stabilisation pattern as the batch-5 fix).
    qtbot.waitUntil(
        lambda: page._playing_url == "" and page._now_text == "",
        timeout=5000)
    assert not win.player.live

    # --- stop a LIVE stream: the highlight must not survive ------
    win.findChild(QPushButton, f"btnStreamPlay_{flac_row}").click()
    qtbot.waitUntil(
        lambda: bool(page._playing_url) and win.player.live,
        timeout=5000)
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=5000)
    qtbot.waitUntil(lambda: page._playing_url == "", timeout=5000)
    assert not win.player.live

    # --- dur == 0 must RESET the total label, not keep it --------
    win.bar.set_position(3.0, 120.0)
    assert win.bar.lblDur.text() == "2:00"
    win.bar.set_position(5.0, 0.0)          # live / unknown length
    assert win.bar.lblDur.text() == "0:00"
    win.player.stop()


def test_round_batch4_capture_refresh_does_not_re_fire_toggles(
        win, qtbot, monkeypatch):
    """batch4: _refresh_capture_status syncs the checkable buttons
    programmatically — the old setChecked re-fired routeRequested /
    sink toggles EVERY poll (the panel fought itself; a poll could
    even flip the routing while the user watched it)."""
    from pure_player.core import capture

    _nav(win, "capture")
    pg = win.capturePage
    state = {"d": capture.SINK_NAME}       # Route-All is ON
    monkeypatch.setattr(capture, "default_sink",
                        lambda: state["d"])
    seen = []
    pg.btnRoute.toggled.connect(seen.append)
    pg.btnSink.toggled.connect(seen.append)
    pg.btnDaemon.toggled.connect(seen.append)
    win._refresh_capture_status()
    qtbot.wait(50)
    # state IS reflected…
    assert pg.btnRoute.isChecked() is True
    # …without emitting a single toggle signal
    assert seen == []
    # a REAL user click still works (signals restored)
    monkeypatch.setattr(
        capture, "set_default_sink",
        lambda n: state.__setitem__("d", n) or True)
    monkeypatch.setattr(capture, "reown_streams",
                        lambda sid, pid=None: 0)
    monkeypatch.setattr(capture, "physical_sink_id",
                        lambda: ("65", "alsa_output.usb-RME"))
    pg.btnRoute.click()                    # OFF -> physical
    assert state["d"] == "alsa_output.usb-RME"
    assert seen == [False]
    pg.btnRoute.click()                    # ON again
    assert state["d"] == capture.SINK_NAME
    assert seen == [False, True]


    # batch4: the L / R / dBFS caption row is RESERVED INSIDE the
    # bar area (measured round 44: the labels painted off-edge
    # and were clipped).  Structural: min-height reserves the
    # metrics caption band + gap; real paint: the bottom band
    # contains grey text pixels, not bars.  (Task round: the
    # hard floor dropped from 13.5*f to caption-safe-only so the
    # widget can be squeezed inside its card at 150/200% in the
    # fixed 2048x1152 window without the labels being painted
    # over by the card below — the full meter body is layout
    # stretch, verified at ≥13.5*f height by the caption band.)
    m = win.findChild(object, "captureLevel")
    assert m.minimumHeight() >= (m._cap_h() + m._cap_gap())
    assert m.height() >= int(m._f * 13.5)
    m.set_levels(0.5, 0.4, 0.2, 0.2)
    qtbot.wait(80)
    img = m.grab().toImage()
    cap_h = max(int(m._f * 1.2), 14)

    def grey(x, y):
        c = img.pixel(x, y)
        r, g, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
        return (abs(r - 0x8E) < 70 and abs(g - 0x95) < 70
                and abs(b - 0xA5) < 70)

    gp = 0
    for y in range(img.height() - cap_h + 3, img.height()):
        for x in range(img.width()):
            if grey(x, y):
                gp += 1
    assert gp > 40, f"caption text pixels: {gp}"


def test_capture_meter_squeezes_into_card_at_150(win, qtbot):
    """Capture meter stays inside its card with metrics-sized captions
    under both Standard and Bold Text modes."""
    _open_settings(qtbot, win)
    _click_radio(qtbot, win, "btnBoldOn")
    qtbot.wait(300)
    m = win.findChild(object, "captureLevel")
    card = win.findChild(object, "capCard_input")
    assert card is not None
    pm = m.mapTo(win, m.rect().topLeft())
    pc = card.mapTo(win, card.rect().topLeft())
    assert m.width() <= card.width()
    assert pm.y() + m.height() <= pc.y() + card.height(), (
        f"meter bottom {pm.y() + m.height()} exceeds card "
        f"bottom {pc.y() + card.height()}")
    assert m.height() >= m._cap_h() + m._cap_gap()
    img = m.grab().toImage()

    def grey(x, y):
        c = img.pixel(x, y)
        r, g, b = (c >> 16) & 255, (c >> 8) & 255, c & 255
        return (abs(r - 0x8E) < 70 and abs(g - 0x95) < 70
                and abs(b - 0xA5) < 70)

    gp = 0
    for y in range(img.height() - m._cap_h() + 3, img.height()):
        for x in range(img.width()):
            if grey(x, y):
                gp += 1
    assert gp > 40, f"caption text pixels in Bold Text mode: {gp}"
    _click_radio(qtbot, win, "btnBoldOff")


def test_round55_close_during_playback_is_instant(win, qtbot,
                                                  monkeypatch):
    """batch5: closing the window with ✕ while playing must not
    freeze (one press, <1 s, full teardown).  The conftest forces
    a null device, so force the REAL QAudioSink bridge path:
    QtSinkOutput.open is faked to succeed with a live
    _PushDevice — exactly the shape whose close handshake used
    to deadlock the first ✕."""
    import time as _t

    from pure_player.core.backends import qt_output

    def fake_open(self, rate, ch, device_desc=None,
                  allow_default=True):
        self.close()
        self.io = qt_output._PushDevice()
        self.sink_desc = "Fake Babyface"
        self.rate, self.channels = rate, ch
        self.lead_seconds = 0.25
        self._frames_written = 0
        return True

    monkeypatch.setattr(qt_output.QtSinkOutput, "open",
                        fake_open)
    tr = win.db.album_tracks(win.db.albums()[0]["id"])
    items = [library_db.row_to_ref(r).ref_json() for r in tr]
    win._play_items(items, 0)
    qtbot.waitUntil(lambda: win.player.pos_sec > 0.3,
                    timeout=6000)
    assert win.player.is_running()
    t0 = _t.monotonic()
    win.close()
    spent = _t.monotonic() - t0
    assert spent < 2.0, f"close took {spent:.2f} s (deadlock?)"
    assert not win.player.is_running()
    th = win.player._thread
    assert th is None or not th.is_alive()


def test_round55_route_off_returns_sink_streams(win, qtbot,
                                                monkeypatch):
    """batch5 (ON→OFF 二重再生): Route All を切ったら、仮想シンク
    に残った stream（Route All 残骸・手動ピン留め）は物理側へ
    戻す。既定シンクの復元だけだと、同じ音声が engine 経由と
    直接の2経路で厚くなる（実測）。"""
    from pure_player.core import capture

    win.settings.set("route_backup", "RME Fake Sink")
    called = []
    monkeypatch.setattr(capture, "set_default_sink",
                        lambda n: called.append(n) or True)
    monkeypatch.setattr(
        capture, "list_sinks",
        lambda: [{"id": "100", "name": capture.SINK_NAME},
                 {"id": "7", "name": "RME Fake Sink"}])
    monkeypatch.setattr(
        capture, "list_sink_inputs",
        lambda: [{"id": "50", "sink": "100", "app": "vlc",
                  "media": "vlc-stream", "corked": "no",
                  "pid": "4242", "spec": "", "latency": ""},
                 {"id": "60", "sink": "7", "app": "x",
                  "media": "y", "corked": "no", "pid": "9",
                  "spec": "", "latency": ""}])
    moved = []
    monkeypatch.setattr(
        capture, "move_sink_input",
        lambda sid, tgt: moved.append((sid, tgt)) or True)
    monkeypatch.setattr(win, "_preferred_sink_target",
                        lambda: ("7", "RME Fake Sink"))
    win._toggle_route(False)
    assert called and called[0] == "RME Fake Sink"
    assert moved == [("50", "7")]


def test_round55_second_drop_appends(win, qtbot, tmp_path):
    """batch5: a SECOND external D&D must not replace the first
    queue — it appends and starts from the first NEW track, while
    the first batch's items (amber unregistered flags +
    _drop_units bindings) stay intact."""
    from PySide6.QtCore import QMimeData, QPointF, QUrl
    from PySide6.QtGui import QDropEvent

    from pure_player.core import demo as _demo

    def _write(folder, name):
        folder.mkdir(exist_ok=True)
        _demo._write_wav(
            str(folder / name),
            _demo._sine(3.0, 510.0, 44100, 0.3), 44100, 16)

    fa = tmp_path / "batchA"
    fb = tmp_path / "batchB"
    _write(fa, "01.Alpha Song.wav")
    _write(fb, "02.Beta Song.wav")

    def _drop(folder):
        md = QMimeData()
        md.setUrls([QUrl.fromLocalFile(str(folder))])
        ev = QDropEvent(
            QPointF(500, 400), Qt.DropAction.CopyAction, md,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier)
        win.dragEnterEvent(ev)
        win.dropEvent(ev)
        return md

    keep1 = _drop(fa)
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and "Alpha" in win.player.current.title, timeout=8000)
    first_title = win.player.current.title
    tokens1 = len(win._drop_units)
    assert tokens1 >= 1

    keep2 = _drop(fb)
    table = win.queuePanel.table
    qtbot.waitUntil(
        lambda: table.rowCount() == 2, timeout=8000)
    assert table.row_ref(0).title == first_title
    assert table.row_ref(0).is_unregistered, \
        "first batch must KEEP its unregistered (amber) binding"
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and "Beta" in win.player.current.title, timeout=8000)
    assert win.player.current_queue_index() == 1
    assert len(win._drop_units) >= tokens1 + 1
    assert keep1 is not None and keep2 is not None


def test_round56_route_toggles_repin_capture_input(win, qtbot,
                                                   monkeypatch):
    """batch5 (Route All ON→OFF で二重音量・異常音の真因): the
    live ffmpeg capture input gets RE-LINKED by WirePlumber onto
    the monitor of whatever sink became default (measured with
    pw-link -l) — a self-feeding loop off the physical DAC. Every
    route change (OFF AND ON) must therefore trigger the engine's
    re-pinning (worker thread, restart-on-fail allowed) while an
    engine is running."""
    import types as _types

    from pure_player.core import capture

    win.settings.set("route_backup", "RME Fake Sink")
    monkeypatch.setattr(capture, "set_default_sink",
                        lambda n: True)
    monkeypatch.setattr(capture, "list_sinks",
                        lambda: [{"id": "100",
                                  "name": capture.SINK_NAME},
                                 {"id": "7",
                                  "name": "RME Fake Sink"}])
    monkeypatch.setattr(capture, "list_sink_inputs", lambda: [])
    monkeypatch.setattr(capture, "move_sink_input",
                        lambda sid, tgt: True)
    monkeypatch.setattr(win, "_preferred_sink_target",
                        lambda: ("7", "RME Fake Sink"))

    rec = []

    def rec_reattach(restart_on_fail=None):
        rec.append(restart_on_fail)
        return True

    win.cap_engine = _types.SimpleNamespace(
        active=True, error="", reattach_input=rec_reattach,
        stop=lambda: None, start=lambda d: False,
        levels=lambda: (0.0, 0.0, 0.0, 0.0),
        queue_ms=lambda: 0)
    win._toggle_route(False)
    qtbot.waitUntil(lambda: bool(rec), timeout=4000)
    win._toggle_route(True)
    qtbot.waitUntil(lambda: len(rec) >= 2, timeout=4000)
    assert all(a is True for a in rec[:2]), (
        "re-pin must run with restart-on-fail allowed")


def test_batch7_footer_play_follows_radio_selection(win, qtbot, monkeypatch):
    """Batch7 fix 6: on the Internet Radio page while stopped the
    footer ▶ starts the selected station (its best stream — or the
    inline-selected quality); with nothing selected, the first grid
    station. While playing, ▶ stays pause/resume."""
    import numpy as _np

    from pure_player.core import decoder, radio_data

    class _StubStream:
        def __init__(self, url, **_kw):
            self.url = url
            self.rate = 44100
            self.channels = 2
            self.meta = {}
            self.detected = {"codec": "FLAC", "rate": 44100, "channels": 2}
            self.alive = False

        def start(self):
            self.alive = True

        def wait_detected(self, _timeout=0.0):
            return dict(self.detected)

        def read(self):
            if not self.alive:
                return None
            return _np.zeros((4410, 2), dtype=_np.float64)

        def stop(self):
            self.alive = False

    monkeypatch.setattr(decoder, "FFStream", _StubStream)

    _nav(win, "radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 18,
                    timeout=5000)
    assert not win.player.is_running()
    # select a station with several streams and start via the bar
    row = None
    for r in range(page.model.rowCount()):
        st = page.model.row_dict(r)
        if len(st.get("streams") or []) >= 1:
            row = r
            break
    assert row is not None
    st = page.model.row_dict(row)
    page.grid.setCurrentIndex(
        page.model.index(row, 0))
    win.bar.btnPlay.click()
    qtbot.waitUntil(lambda: win.player.current is not None
                    and win.player.live, timeout=4000)
    urls = {s["url"] for s in st["streams"]}
    assert win.player.current.file_path in urls, (
        win.player.current.file_path, urls)
    best = radio_data.Station.from_dict(st).best_stream()
    assert win.player.current.file_path == best.url
    # playing → pause → resume (never a restart)
    pos0 = win.player.pos_sec
    win.bar.btnPlay.click()
    qtbot.wait(250)
    assert win.player._pause.is_set()
    win.bar.btnPlay.click()
    qtbot.wait(250)
    assert not win.player._pause.is_set()
    assert abs(win.player.pos_sec - pos0) < 2.0
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=4000)
    # with NO grid selection: the first station starts (fallback)
    from PySide6.QtCore import QModelIndex
    page.grid.clearSelection()
    page.grid.setCurrentIndex(QModelIndex())
    first = page.model.row_dict(0)
    win.bar.btnPlay.click()
    qtbot.waitUntil(lambda: win.player.current is not None
                    and win.player.live, timeout=4000)
    assert win.player.current.file_path in {
        s["url"] for s in first["streams"]}
    win.player.stop()


# ------------------------------------------------------------------
# round 58 (2026-12-04): four visual fixes found on the real
# machine — integrated visible EQ boxes, pinned header segments,
# COVER VIEW no mid-word cutting, Time columns right everywhere.
# ------------------------------------------------------------------

def test_round58_eq_numeric_boxes_visible_and_editable(win, qtbot):
    """round58 fix 1 (user rule): every Parametric FREQ/GAIN/Q box
    AND the Preamp box is one integrated readout+entry widget:
    it MUST be visible with real painted pixels (the batch-7 bug:
    a QSS-styled NoButtons spin renders an EMPTY frame — Qt drops
    the text area unless the up/down-button subcontrols exist at
    zero size), keeps the unit suffix inside the box, is at least
    ~24x64 px at 100% scale, and typing GAIN=0.0 through the
    keyboard reaches the knob AND the live EQState."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDoubleSpinBox

    from pure_player.ui.eq_widget import Knob
    _click(qtbot, win, "btnView_eq")
    _click(qtbot, win, "btnEqParam")
    eq = win.console.eq
    sp_g = win.findChild(QDoubleSpinBox, "eqSpin_gain_0")
    sp_f = win.findChild(QDoubleSpinBox, "eqSpin_freq_0")
    sp_pre = win.findChild(QDoubleSpinBox, "eqPreampSpin")
    assert sp_g is not None and sp_f is not None
    assert sp_pre is not None
    for sp in (sp_g, sp_f, sp_pre):
        assert sp.isVisibleTo(win)
    assert 24 <= sp_g.height() <= 26
    assert sp_g.width() >= 64 and sp_f.width() >= 64
    # unit suffix lives inside the box (merged readout)
    assert sp_f.suffix() == " Hz" and sp_g.suffix() == " dB"
    assert sp_pre.suffix() == " dB"
    # THE regression guard: real text pixels rendered. With the old
    # QSS (no ::up-button/::down-button declaration) the frame drew
    # ZERO bright pixels.
    sp_g.setValue(-7.5)
    qtbot.wait(60)
    img = sp_g.grab().toImage()
    bright = 0
    for yy in range(img.height()):
        for xx in range(img.width()):
            c = img.pixelColor(xx, yy)
            if min(c.red(), c.green()) > 190 and c.blue() > 170:
                bright += 1
    assert bright >= 20, f"numeric box renders no text ({bright})"
    # keyboard entry: select-all, type 0.0, Enter → state + knob
    sp_g.setFocus(Qt.FocusReason.OtherFocusReason)
    qtbot.wait(50)
    QTest.keyClick(sp_g, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(sp_g, "0.0")
    QTest.keyClick(sp_g, Qt.Key.Key_Return)
    qtbot.wait(120)
    assert abs(eq.state.bands[0].gain_db) < 0.01
    knob = win.findChild(Knob, "eqBandGain_0")
    assert abs(float(knob.value())) < 0.01
    # Preamp box: typed -2.5 dB reaches the DSP preamp value
    sp_pre.setFocus(Qt.FocusReason.OtherFocusReason)
    QTest.keyClick(sp_pre, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClicks(sp_pre, "-3")
    QTest.keyClick(sp_pre, Qt.Key.Key_Return)
    qtbot.wait(120)
    assert abs(eq.state.preamp_db + 3.0) < 0.01
    assert sp_pre.text() == "-3.0 dB"


def test_round58_header_segments_never_move(win, qtbot):
    """round58 fix 2 (user rule): the LIBRARY / COVER VIEW /
    EQUALIZER header buttons keep the EXACT same x positions (and
    widths) across every view switch — COVER VIEW hides the
    sidebar, where the live 'Cover size' anchor does not exist,
    so the header keeps its last valid anchor (sticky) instead of
    sliding to the logo fallback."""
    hdr = win.header

    def snap():
        return tuple((int(b.x()), int(b.width()))
                     for b in hdr.view_btns)

    win.show_view("albums")
    qtbot.wait(400)                      # align settle (80 ms chain)
    base = snap()
    f = int(win.header._font)
    assert base[0][0] > f * 10, "not anchored on the sidebar column"
    for view_btn in ("btnView_cover", "btnView_eq",
                     "btnView_library"):
        _click(qtbot, win, view_btn)
        qtbot.wait(400)
        assert snap() == base, (view_btn, snap(), base)
    # widths identical among the three buttons (r12 rule intact)
    assert len({w for _, w in base}) == 1


def test_round58_cover_text_wraps_without_cutting(win, qtbot,
                                                  demo_db):
    """round58 fix 3 (user rule): COVER VIEW never cuts long
    titles mid-word — the text column is >= 520 px on a normal
    window, the labels word-wrap, the full string stays in the
    label (no elide ellipsis), and the block is capped at two
    lines."""
    win.resize(1600, 900)
    _click(qtbot, win, "btnView_cover")
    _cover_demo_tracks(win, demo_db)
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=8000)
    win.player.stop()
    qtbot.wait(200)
    cv = win.direct
    long_title = "What You're Missing"
    long_artist = ("A Very Long Artist Display Name That Should "
                   "Never Be Truncated Mid Word Because Complete "
                   "Text Is Required Everywhere In This Player")
    cv.set_track(long_title, long_artist, "Some Album",
                 "FLAC 16bit/44.1kHz Stereo", "PipeWire")
    qtbot.wait(300)
    # the whole (short) title is present — nothing cut, no "…"
    assert cv.lblTitle.text() == long_title
    assert "\u2026" not in cv.lblTitle.text()
    # a 4-line monster artist string: the first two FULL lines are
    # shown word-wrapped, the overflow is marked by a trailing … at
    # a word boundary — never a hard mid-word cut or half-row.
    assert cv.lblArtist.text().startswith(long_artist[:40])
    assert (cv.lblArtist.text() == long_artist
            or cv.lblArtist.text().endswith("\u2026"))
    assert not hasattr(cv.lblTitle, "_full")
    # wide text column + word wrap, bounded at two lines
    assert cv._tw.width() >= 520
    assert cv.lblTitle.width() >= 520
    assert cv.lblTitle.wordWrap() and cv.lblArtist.wordWrap()
    assert cv.lblTitle.maximumHeight() > 0
    assert cv.lblTitle.height() <= cv.lblTitle.maximumHeight()
    # the short title renders complete (its full pixel footprint)
    from PySide6.QtCore import QPoint as _QP
    img = cv.grab().toImage()
    dpr = img.devicePixelRatioF()
    p0 = cv.lblTitle.mapTo(cv, _QP(0, 0))   # page coords
    x0 = int(p0.x() * dpr)
    x1 = int((p0.x() + cv.lblTitle.width()) * dpr)
    y0 = int(p0.y() * dpr)
    y1 = int((p0.y() + cv.lblTitle.height()) * dpr)
    white = 0
    for yy in range(max(0, y0), min(img.height(), y1)):
        for xx in range(max(0, x0), min(img.width(), x1)):
            c = img.pixelColor(xx, yy)
            if min(c.red(), c.green(), c.blue()) > 210:
                white += 1
    assert white >= 200, f"title glyphs not rendered ({white})"


def test_round58_time_columns_right_aligned_everywhere(win, qtbot):
    """round58 fix 4 (user rule): EVERY track list right-aligns
    its Time column — header labels AND cells — with the 10 px
    right gutter baked into the paint rect: Artists (8 cols,
    inline zebra), Playlists (9 cols incl. the reorder column),
    Audio CD (6 cols) and the Play Queue drawer."""
    from PySide6.QtCore import Qt

    from pure_player.ui.library_view import RowBgDelegate
    ALIGN_R = int(Qt.AlignmentFlag.AlignRight)

    def check(tbl, want_rows):
        assert tbl.rowCount() >= want_rows
        ti = tbl._time_cols()
        assert ti, "no Time column in this layout"
        for c in ti:
            hi = tbl.horizontalHeaderItem(c)
            assert int(hi.textAlignment()) & ALIGN_R, (
                tbl, c, hi.textAlignment())
            d = tbl.itemDelegate()
            assert isinstance(d, RowBgDelegate)
            assert c in d.pad_right_cols
            for r in range(tbl.rowCount()):
                it = tbl.item(r, c)
                if it is None:
                    continue
                got = int(it.data(
                    Qt.ItemDataRole.TextAlignmentRole) or 0)
                assert got & ALIGN_R, (tbl, r, c, got)

    # 1) Artists view (TrackTable, 8-col layout)
    win.show_view("artists")
    qtbot.wait(250)
    page = win.pageArtists
    for i in range(page.artistList.count()):
        if page.artistList.item(i).text() == "Pure Demo Artist":
            page.artistList.setCurrentRow(i)
            break
    qtbot.wait(300)
    check(page.tracks, 3)
    assert page.tracks._time_cols() == (4,)   # COLS: Time at 4

    # 2) Playlists (COLS_PL: Time at 5)
    pid = win.db.create_playlist("AlignCheck")
    win.db.add_items(pid, _first_tracks(win.db, 3))
    win.sidebar.playlists.playlistSelected.emit(pid)
    qtbot.wait(300)
    check(win.pagePlaylist.tracks, 3)
    assert win.pagePlaylist.tracks._time_cols() == (5,)

    # 3) Audio CD page (COLS_CD: Time at 3) — header after the
    # mode switch, cells via a direct set_items pass
    win.show_view("cd")
    qtbot.wait(250)
    cdt = win.cdPage.tracks
    assert cdt._cd_mode
    check(cdt, 0)
    assert cdt._time_cols() == (3,)
    cdt.set_items([{"title": "T", "performer": "A",
                    "duration": 65.0, "number": 1,
                    "kind": "cdda", "bits": 16, "rate": 44100,
                    "cache_state": "\u25cf RAM"}])
    assert int(cdt.item(0, 3).data(
        Qt.ItemDataRole.TextAlignmentRole)) & ALIGN_R

    # 4) Play Queue (QueueTable: Time at 3, right like the rest)
    refs = [library_db.row_to_ref(r)
            for r in win.db.album_tracks(
                next(a["id"] for a in win.db.albums()
                     if a["title"] == "Multi File Album"))][:3]
    assert len(refs) == 3
    win.player.set_queue(refs, 0)
    qp = _open_queue(win, qtbot)
    qtbot.waitUntil(lambda: qp.table.rowCount() == 3,
                    timeout=4000)
    qt = qp.table
    hi = qt.horizontalHeaderItem(3)
    assert int(hi.textAlignment()) & ALIGN_R
    for r in range(3):
        got = int(qt.item(r, 3).data(
            Qt.ItemDataRole.TextAlignmentRole) or 0)
        assert got & ALIGN_R, (r, got)
    d = qt.itemDelegate()
    assert isinstance(d, RowBgDelegate)
    assert 3 in d.pad_right_cols
    win.player.stop()
