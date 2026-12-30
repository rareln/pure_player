"""v1.5.1 comprehensive verification:
- Phase 1: visibility/brightness, transparent signal arrows, Graphic/Preamp
  fader ticks, Albums/Recent/Fav header cleanup + albums/tracks counts,
  macOS English mode labels, System Capture English wording, Audio CD status
  spacing, non-selectable LIBRARY/SOURCES, no persistent combo focus border,
  PlayerBar right-margin alignment.
- Phase 2: Settings 200% large-screen TV, Language tab (ja/en inside Settings
  only, English tab names), OS-scoped Audio Output rows, scrollbar-free
  dialog sizing, unified RAM cache display (header always visible incl. 0 MB).
- Phase 3: Cover prefetch + disk thumbnail + 2048 LRU, PLAY QUEUE D&D
  no-blank-row fix, Playlist amber insertion-line D&D.
- Phase 4: Playlist import (.m3u8/.m3u, image-CUE roundtrip, cross-OS suffix
  matching, CP932 fallback, sidebar +New / Import buttons).
"""
from __future__ import annotations

import os
import sys
import time

import numpy as np
import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QDragMoveEvent, QDropEvent, QImage
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QPushButton,
    QRadioButton,
    QScrollArea,
)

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


# ===================== Phase 1 =====================

def test_phase1_visibility_palette_and_no_combo_focus_border(win):
    from pure_player.ui import styles as S

    # Brightened TEXT_DIM / TEXT_MED / QHeaderView
    assert S.TEXT_DIM == "#AEB6C8"
    assert S.TEXT_MED == "#CDD3E0"
    qss = S.global_qss(win.spec)
    assert f"QHeaderView::section {{ background: {S.PANEL}; color: {S.TEXT_MED};" in qss
    # QComboBox:focus must NOT paint an accent border; hover only
    assert "QComboBox:focus" not in qss
    assert f"QComboBox:hover {{ border: 1px solid {S.ACCENT}; }}" in qss
    # Signal arrows have transparent background
    for arr in (win.header.path.arr1, win.header.path.arr2):
        assert arr.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        assert "transparent" in arr.styleSheet()


def test_phase1_bipolar_fader_ticks_visible(qapp):
    from pure_player.ui import styles as S
    from pure_player.ui.eq_widget import BipolarFader

    target = QColor(S.TEXT_MED)
    for orient, sz in ((Qt.Orientation.Vertical, (46, 180)),
                       (Qt.Orientation.Horizontal, (180, 38))):
        fader = BipolarFader(-15, 15, orient)
        fader.ticks = (-15, -6, 0, 6, 15)
        fader.resize(*sz)
        fader.show()
        qapp.processEvents()
        img = fader.grab().toImage()
        hits = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixelColor(x, y)
                if (abs(c.red() - target.red()) <= 35
                        and abs(c.green() - target.green()) <= 35
                        and abs(c.blue() - target.blue()) <= 35):
                    hits += 1
        assert hits >= 20, f"fader ticks too dim ({orient}): {hits}"
        fader.close()


def test_phase1_albums_header_and_sidebar_non_selectable(win, qtbot):
    # No Music Folder / Rescan buttons on Albums / Recent / Fav-Albums
    for page in (win.pageAlbums, win.pageRecent, win.pageFavAlbums):
        assert not hasattr(page, "btnMusic")
        assert not hasattr(page, "btnRescan")

    win.show_view("albums")
    txt = win.pageAlbums.lblCount.text()
    assert "albums / " in txt and "tracks" in txt
    assert "14px" in win.pageAlbums.lblCount.styleSheet()
    assert "14px" in win.pageAlbums.coverCap.styleSheet()

    win.show_view("recent")
    rtxt = win.pageRecent.lblCount.text()
    assert "albums / " in rtxt and "tracks" in rtxt

    win.show_view("fav_albums")
    ftxt = win.pageFavAlbums.lblCount.text()
    assert "albums / " in ftxt and "tracks" in ftxt

    # LIBRARY and SOURCES headers must NOT be selectable
    tree = win.sidebar.tree
    for i in range(tree.topLevelItemCount()):
        top = tree.topLevelItem(i)
        assert top.text(0) in ("LIBRARY", "SOURCES")
        assert not (top.flags() & Qt.ItemFlag.ItemIsSelectable)


def test_phase1_capture_cd_playerbar_and_macos_labels(win, monkeypatch):
    from pure_player.ui import styles as S

    # System Capture English text & no VLC mention
    win.show_view("capture")
    cp = win.capturePage
    assert "Browsers, Media Players, etc." in cp.lblApps.text()
    assert "VLC" not in cp.lblApps.text()
    assert "VLC" not in cp.lblGuide.text()
    assert "Live format entering the virtual sink" in cp.lblMeterNote.text()

    # Audio CD status spacing + larger brighter style
    win.show_view("cd")
    cd = win.cdPage
    cd.set_status("no disc")
    assert cd.lblStatus.x() >= cd.share.x() + cd.share.width() + 16
    assert S.TEXT_MED in cd.lblStatus.styleSheet()

    # PlayerBar right margin shifted left to align with content right edge
    assert win.bar._right_margin >= 30

    # macOS mode labels
    monkeypatch.setattr(sys, "platform", "darwin")
    assert S.mode_texts("short") == (
        "Pure Direct (CoreAudio Exclusive)",
        "Desktop / DSP (CoreAudio)",
    )
    assert S.mode_texts("long") == (
        "Pure Direct (CoreAudio Exclusive)",
        "Desktop / DSP (CoreAudio)",
    )


# ===================== Phase 2 =====================

def test_phase2_settings_language_sizing_and_os_audio(win, qtbot, monkeypatch):
    from pure_player.ui.settings_dialog import SettingsDialog

    btn = win.findChild(QAbstractButton, "btnSettings")
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    d = win.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    d.show()
    qtbot.wait(80)

    # 7 tabs (v1.8.0 added Update), all English names
    tab_names = [d.tabs.tabText(i) for i in range(d.tabs.count())]
    assert tab_names == [
        "Display", "Library", "Audio Output", "SysOptimizer",
        "Shortcuts", "Language", "Update",
    ]

    # Display: Text Visibility (Standard / Bold Text; UI Scale fixed at 100%)
    b_std = d.findChild(QRadioButton, "btnBoldOff")
    b_bold = d.findChild(QRadioButton, "btnBoldOn")
    assert b_std is not None and b_bold is not None
    assert d.findChild(QRadioButton, "btnScale_200") is None
    assert "太字" in b_bold.accessibleName()

    # Dialog large enough that NO tab needs a vertical scrollbar
    assert d.width() >= 940
    assert d.height() >= 680
    for i in range(d.tabs.count()):
        d.tabs.setCurrentIndex(i)
        qtbot.wait(30)
        sa = d.tabs.widget(i)
        assert isinstance(sa, QScrollArea)
        assert sa.verticalScrollBar().maximum() == 0, (
            f"tab {tab_names[i]} has scrollbar max={sa.verticalScrollBar().maximum()}"
        )

    # Linux Audio Output hides CoreAudio-only combos
    d.tabs.setCurrentIndex(2)
    qtbot.wait(20)
    assert d.cmbCaIoFrames.isHidden()
    assert d.cmbRateSettle.isHidden()
    assert not d.cmbBuffer.isHidden()

    # Language tab: default JA -> switch to EN -> Settings text becomes English,
    # tab names remain English, persisted to settings
    d.tabs.setCurrentIndex(d.TAB_LANGUAGE)
    qtbot.wait(20)
    assert d.rbLangJa.isChecked()
    d.rbLangEn.setChecked(True)
    qtbot.wait(20)
    assert win.settings.get("settings_lang") == "en"
    assert [d.tabs.tabText(i) for i in range(d.tabs.count())] == tab_names
    assert "Current Text Visibility" in d.lblVisibilityNow.text()
    assert "Bold Text" in b_bold.accessibleName()
    assert "Auto-scan library" in d.chkAutoScan.text()
    assert d._boxAudioOut.title() == "Playback Mode / Output"
    assert d._audio_rows["ram_live"][0].text() == "Current RAM Cache:"
    assert "Standby" in d.lblCacheLive.text()

    # Switch back to Japanese
    d.rbLangJa.setChecked(True)
    qtbot.wait(20)
    assert win.settings.get("settings_lang") == "ja"
    assert "現在の文字表示" in d.lblVisibilityNow.text()
    assert d._audio_rows["ram_live"][0].text() == "現在のRAMキャッシュ:"
    assert "待機中" in d.lblCacheLive.text()
    d.close()


def test_phase2_ram_display_always_visible_and_unified(win, qtbot):
    from pure_player.ui.settings_dialog import SettingsDialog

    # Even at startup (0 MB cached), header shows "• RAM: 0MB"
    assert win.header.path.lblRam.isVisible()
    assert win.header.path.lblRam.text() == "• RAM: 0MB"

    # Put 4 MB into _image_cache while stopped (standby) -> both header and
    # Settings must agree on 4 MB immediately via cacheChanged signal
    arr = np.zeros((256 * 1024, 2), dtype=np.float64)  # 4 MiB exact
    win.player._image_cache.put("/fake/ram_test.wav", arr)
    qtbot.waitUntil(lambda: win.header.path.lblRam.text() == "• RAM: 4MB",
                    timeout=3000)

    win.open_settings()
    d = win.findChild(SettingsDialog, "settingsDialog")
    d.show()
    d._cache_live()
    assert "4 MB" in d.lblCacheLive.text()
    assert "待機中" in d.lblCacheLive.text()
    d.close()

    # Cleanup
    win.player._image_cache.clear()
    qtbot.waitUntil(lambda: win.header.path.lblRam.text() == "• RAM: 0MB",
                    timeout=3000)


# ===================== Phase 3 =====================

def test_phase3_cover_prefetch_and_disk_thumb(qapp, tmp_path, monkeypatch):
    from pure_player.ui import library_view as lv

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert lv.COVER_LRU_MAX >= 2048
    assert lv.COVER_LRU_BYTES_MAX >= 384 * 1024 * 1024

    # Large 600x600 cover triggers disk thumbnail creation + fast prefetch
    src = tmp_path / "big_cover.jpg"
    img = QImage(600, 600, QImage.Format.Format_RGB32)
    img.fill(QColor(30, 180, 90))
    assert img.save(str(src), "JPG", 92)

    lv.clear_cover_cache()
    model = lv.AlbumModel()
    model.set_rows([{
        "id": 1, "title": "Big", "artist": "Art",
        "fmt": "16bit/44.1kHz", "year": "", "genre": "",
        "cover_path": str(src), "has_cue": 0, "ntracks": 1,
    }], 190)
    queued = model.prefetch_range(0, 1)
    assert queued == 1

    end = time.monotonic() + 8.0
    while time.monotonic() < end:
        qapp.processEvents()
        if lv._cover_get((str(src), 190))[0]:
            break
        time.sleep(0.01)
    assert lv._cover_get((str(src), 190))[0]
    tpath = lv._thumb_path(str(src))
    assert tpath is not None and os.path.isfile(tpath)


def test_phase3_queue_and_playlist_dnd_amber_line_and_no_blank(win, qtbot):
    from pure_player.core import library_db

    # 1) PLAY QUEUE internal drop accepts CopyAction (prevents blank source row)
    rows = [library_db.row_to_ref(r) for r in win.db.db.execute(
        "SELECT t.*, a.title AS album FROM tracks t "
        "LEFT JOIN albums a ON a.id = t.album_id LIMIT 4"
    ).fetchall()]
    assert len(rows) >= 3
    win.player.set_queue(rows, 0)
    win.bar.btnQueue.setChecked(True)
    win._toggle_queue()
    qtbot.wait(60)
    qt = win.queuePanel.table
    assert qt.rowCount() == len(rows)

    qt._drag_rows = [0]
    md = QMimeData()
    pos = QPointF(20, qt.rowViewportPosition(2) + qt.rowHeight(2) - 2)
    ev = QDropEvent(
        pos, Qt.DropAction.MoveAction | Qt.DropAction.CopyAction,
        md, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    qt.dropEvent(ev)
    assert ev.isAccepted()
    assert ev.dropAction() == Qt.DropAction.CopyAction
    # Every cell in title column stays non-empty
    for r in range(qt.rowCount()):
        assert qt.item(r, 1).text().strip() != ""

    # 2) Playlist TrackTable uses custom 3px amber line (no Qt white frame)
    pid = win.db.create_playlist("DnD Test")
    win.db.add_items(pid, [r.ref_json() for r in rows])
    win._open_playlist(pid)
    qtbot.wait(60)
    pt = win.pagePlaylist.tracks
    assert pt.showDropIndicator() is False
    drop_line = pt.findChild(QFrame, "trackDropLine")
    assert drop_line is not None
    assert drop_line.height() == 3

    pt._drag_rows = [0]
    dm = QDragMoveEvent(
        QPoint(20, pt.rowViewportPosition(2) + pt.rowHeight(2) - 2),
        Qt.DropAction.MoveAction | Qt.DropAction.CopyAction,
        md, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    pt.dragMoveEvent(dm)
    assert drop_line.isVisible()

    de = QDropEvent(
        QPointF(20, pt.rowViewportPosition(2) + pt.rowHeight(2) - 2),
        Qt.DropAction.MoveAction | Qt.DropAction.CopyAction,
        md, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    pt.dropEvent(de)
    assert de.isAccepted()
    assert de.dropAction() == Qt.DropAction.CopyAction
    assert not drop_line.isVisible()
    # Row 0 moved after original row 2 (index 2 in reordered list)
    assert win.pagePlaylist.order[2]["title"] == rows[0].title


# ===================== Phase 4 =====================

def test_phase4_playlist_import_roundtrip_cross_os_and_ui(
        win, qtbot, tmp_path, monkeypatch):
    import pure_player.ui.main_window as mw
    from pure_player.core import library_db

    # Sidebar has compact +New and Import buttons side by side
    b_new = win.sidebar.findChild(QPushButton, "btnNewPlaylist")
    b_imp = win.sidebar.findChild(QPushButton, "btnImportPlaylist")
    assert b_new is not None and b_new.text() == "+New"
    assert b_imp is not None and b_imp.text() == "Import"

    # Build a playlist with both multi-file tracks and image-CUE tracks
    all_rows = [library_db.row_to_ref(r) for r in win.db.db.execute(
        "SELECT t.*, a.title AS album FROM tracks t "
        "LEFT JOIN albums a ON a.id = t.album_id "
        "ORDER BY t.album_id, t.number"
    ).fetchall()]
    assert len(all_rows) >= 3
    src_pid = win.db.create_playlist("Export Source")
    win.db.add_items(src_pid, [r.ref_json() for r in all_rows])

    m3u = tmp_path / "Export Source.m3u8"
    n_exp = win.db.export_playlist_m3u8(src_pid, str(m3u))
    assert n_exp == len(all_rows)

    # 1) Direct round-trip (including image-CUE consecutive tracks!)
    imp_pid, imp_n, skip_n = win.db.import_playlist_m3u8(str(m3u))
    assert imp_n == len(all_rows)
    assert skip_n == 0
    imp_items = win.db.playlist_items(imp_pid)
    assert [it["title"] for it in imp_items] == [r.title for r in all_rows]
    # Duplicate name auto-disambiguated
    names = {p["id"]: p["name"] for p in win.db.list_playlists()}
    assert names[imp_pid] == "Export Source (2)"

    # 2) Cross-OS path migration: rewrite /mnt/... -> /Volumes/MacSSD/Music/...
    #    plus one missing file -> matched by Artist/Album/File suffix!
    orig_txt = m3u.read_text(encoding="utf-8")
    root = os.path.realpath(win.music_root)
    mac_txt = orig_txt.replace(root, "/Volumes/MacSSD/Music")
    mac_txt += "#EXTINF:123,Ghost - Missing Track\n/Volumes/MacSSD/Music/NoSuch/Album/missing.flac\n"
    mac_m3u = tmp_path / "Mac Export.m3u8"
    mac_m3u.write_text(mac_txt, encoding="utf-8")

    # Test via GUI _import_playlist flow
    monkeypatch.setattr(
        mw.QFileDialog, "getOpenFileName",
        staticmethod(lambda *a, **k: (str(mac_m3u), "")),
    )
    qtbot.mouseClick(b_imp, Qt.MouseButton.LeftButton)
    qtbot.wait(60)
    assert win.pagePlaylist.pid is not None
    assert len(win.pagePlaylist.order) == len(all_rows)
    assert [it["title"] for it in win.pagePlaylist.order] == [
        r.title for r in all_rows
    ]
    assert "1 skipped" in win.status.currentMessage()

    # 3) CP932 encoded .m3u fallback
    cp_m3u = tmp_path / "cp932_list.m3u"
    first = all_rows[0]
    cp_body = f"#EXTM3U\n#EXTINF:100,テスト - {first.title}\n{first.file_path}\n"
    cp_m3u.write_bytes(cp_body.encode("cp932", errors="replace"))
    cp_pid, cp_n, cp_skip = win.db.import_playlist_m3u8(str(cp_m3u))
    assert cp_n == 1 and cp_skip == 0
    assert win.db.playlist_items(cp_pid)[0]["file_path"] == first.file_path


# ===================== Round 2 Real-Device Feedback =====================

def test_round2_macos_pure_to_desktop_pins_selected_dac(
        win, qtbot, monkeypatch):
    from PySide6 import QtMultimedia

    from pure_player.core.backends.base import OutputDevice

    class _Dev:
        def __init__(self, d):
            self._d = d

        def description(self):
            return self._d

    class _FakeMedia:
        @staticmethod
        def audioOutputs():
            return [_Dev("Mac Studio Speakers"),
                    _Dev("ADI-2/4 Pro SE (53081363)")]

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(QtMultimedia, "QMediaDevices", _FakeMedia)

    dac = OutputDevice("AppleUSBAudioEngine:RME:ADI24:53081363",
                       "ADI-2/4 Pro SE (53081363)", "coreaudio")
    spk = OutputDevice("BuiltInSpeakerDevice", "Mac Studio Speakers",
                       "coreaudio")
    win.player.alsa_devices = [spk, dac]
    win.player.devices = [spk, dac]
    win.player.dac_name = dac.name
    win.player.device_override = ""
    win.settings.set("priority_dac", "")

    # Pure Direct -> Desktop must pin qt_device_desc to the USB DAC,
    # NOT fall back to Mac Studio Speakers
    win._set_mode("pure")
    win._set_mode("desktop")
    assert win.player.qt_device_desc == "ADI-2/4 Pro SE (53081363)"
    assert win.player.predict_path() == ("CoreAudio", "—")
    assert win.player.active_dac_label() == "ADI-2/4 Pro SE"

    # Explicit device switch also updates qt_device_desc
    win._select_device(spk.id)
    assert win.player.qt_device_desc == "Mac Studio Speakers"
    win._select_device(dac.id)
    assert win.player.qt_device_desc == "ADI-2/4 Pro SE (53081363)"


def test_round2_signal_path_no_clipping_and_bigger_table_headers(win, qtbot):
    from pure_player.ui import styles as S

    win.resize(1920, 960)
    win.header.set_signal_path(
        "CDDA 16/44.1k", "Direct (Hog/Int)", "ADI-2/4 Pro SE s32/44.1k")
    win.header.set_ram("\u2022 RAM: 14,792 MB")
    qtbot.wait(100)
    win.bar._reposition()
    win.header._recenter_safe()
    p = win.header.path
    for lbl in (p.chipIn, p.chipOut, p.chipDac, p.lblRam):
        assert "\u2026" not in lbl.text(), (lbl.objectName(), lbl.text())

    # Column header font size bumped (+1px above base font, bold 600)
    qss = S.global_qss(win.spec)
    hdr_blk = qss.split("QHeaderView::section")[1][:220]
    assert f"font-size: {win.spec.font + 1}px" in hdr_blk
    assert "font-weight: 600" in hdr_blk


def test_round2_sidebar_switch_nonblocking_and_cached(
        win, qtbot, monkeypatch):
    from pure_player.core import cd_drive

    # 1) show_view("cd") never calls cd_drive.detect_drives on GUI thread
    gui_thread_calls = []
    import threading
    main_tid = threading.get_ident()
    orig_detect = cd_drive.detect_drives

    def tracked_detect():
        if threading.get_ident() == main_tid:
            gui_thread_calls.append("detect_drives")
        return []

    monkeypatch.setattr(cd_drive, "detect_drives", tracked_detect)
    win.show_view("cd")
    assert gui_thread_calls == []
    monkeypatch.setattr(cd_drive, "detect_drives", orig_detect)

    # 2) show_view("capture") switches stack immediately (async poll)
    win.show_view("capture")
    assert win.stack.currentIndex() == 4

    # 3) Revisiting unchanged library views skips redundant reloads
    win.show_view("albums")
    win.show_view("artists")
    loads = []
    orig_load = win.pageArtists.load
    monkeypatch.setattr(
        win.pageArtists, "load",
        lambda *a, **k: (loads.append(1), orig_load(*a, **k)))
    win.show_view("albums")
    win.show_view("artists")
    assert loads == []


def test_round2_settings_library_form_and_en_to_ja_no_clip(win, qtbot):
    from PySide6.QtWidgets import QFormLayout, QGridLayout

    win.open_settings()
    dlg = win._settings_dlg
    qtbot.wait(80)

    # Library tab uses aligned QGridLayouts whose right column stretches
    # (macOS fix + v1.5.1a vertical alignment across all 3 group boxes),
    # and every remaining QFormLayout enforces ExpandingFieldsGrow.
    lib_body = dlg._tab_bodies[1]
    grids = lib_body.findChildren(QGridLayout)
    assert len(grids) >= 3
    for gr in grids:
        assert gr.columnStretch(1) >= 1
    for fl in dlg.findChildren(QFormLayout):
        assert fl.fieldGrowthPolicy() == (
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

    # Toggle Language JA -> EN -> JA while on Language tab, then open Library
    dlg.tabs.setCurrentIndex(dlg.TAB_LANGUAGE)
    dlg.rbLangEn.setChecked(True)
    qtbot.wait(40)
    assert dlg.lblCoverStatus.text() == "Not run yet."
    dlg.rbLangJa.setChecked(True)
    qtbot.wait(40)
    dlg.tabs.setCurrentIndex(1)
    qtbot.wait(60)
    assert dlg.lblCoverStatus.text() == "まだ実行していません。"
    assert "..." not in dlg.lblCoverStatus.text()
    assert "\u2026" not in dlg.lblCoverStatus.text()
    dlg.close()


def test_round2_albums_inline_artist_amber_and_format_line(win, qtbot):
    from pure_player.ui import styles as S

    win.show_view("albums")
    qtbot.wait(60)
    albums = [dict(r) for r in win.db.albums()]
    assert albums
    alb = albums[0]
    win.pageAlbums.show_album(alb)
    qtbot.wait(40)

    assert win.pageAlbums.inline.isVisible()
    assert win.pageAlbums.inlineTitle.text() == alb["title"]
    assert win.pageAlbums.inlineArtist.text() == alb["artist"]
    assert S.ACCENT in win.pageAlbums.inlineArtist.styleSheet()
    # Format line no longer duplicates the artist name
    if alb["artist"]:
        assert alb["artist"] not in win.pageAlbums.inlineSub.text()
    assert alb["fmt"] in win.pageAlbums.inlineSub.text()


def test_round2_equalizer_queue_double_click_plays_track(
        win, qtbot, monkeypatch):
    from pure_player.core import library_db

    rows = [library_db.row_to_ref(r) for r in win.db.db.execute(
        "SELECT t.*, a.title AS album FROM tracks t "
        "LEFT JOIN albums a ON a.id = t.album_id "
        "ORDER BY t.album_id, t.number LIMIT 3"
    ).fetchall()]
    assert len(rows) >= 2
    win.player.set_queue(rows, 0)
    win.show_view("eq")
    qtbot.wait(60)

    played = []
    monkeypatch.setattr(win.player, "play_at", lambda r: played.append(r))
    it = win.console.queueList.item(1)
    assert it is not None
    win.console.queueList.itemDoubleClicked.emit(it)
    qtbot.wait(30)
    assert played == [1]


# ===================== Round 3 macOS Desktop Audio & Nav Polish =====================

def test_round3_macos_qt_push_mode_and_frame_alignment(qtbot, monkeypatch):
    import numpy as np

    from pure_player.core.backends import qt_output as qo
    from pure_player.core.backends.base import OutputDevice

    # 1) Pull-mode _PushDevice never splits a float32 stereo frame (8 bytes)
    dev = qo._PushDevice(frame_bytes=8)
    samples = np.array([[0.25, -0.25], [0.5, -0.5]], dtype=np.float32)
    raw = samples.tobytes(order="C")
    assert len(raw) == 16
    dev.feed(raw)
    part1 = dev.readData(13)  # unaligned request -> clamped to 8 bytes
    assert len(part1) == 8
    part2 = dev.readData(8)
    assert len(part2) == 8
    restored = np.frombuffer(part1 + part2, dtype="<f4").reshape(-1, 2)
    assert np.allclose(restored, samples)
    dev.stop()

    # 2) macOS QtSinkOutput uses native C++ push mode (sink.start() 0-arg)
    monkeypatch.setattr(sys, "platform", "darwin")

    class _FakeNativeIO:
        def __init__(self):
            self.written = bytearray()
            self.chunks: list[int] = []

        def write(self, data: bytes) -> int:
            self.written.extend(data)
            self.chunks.append(len(data))
            return len(data)

    class _FakeErr:
        name = "NoError"

    class _FakeSink:
        def __init__(self, _dev, _fmt):
            self.buf_sz = 65536
            self.start_args = None
            self.native_io = _FakeNativeIO()
            self.closed = False

        def error(self):
            return _FakeErr()

        def setBufferSize(self, n):
            self.buf_sz = int(n)

        def bufferSize(self):
            return self.buf_sz

        def bytesFree(self):
            return 21  # intentionally unaligned -> must round down to 16

        def start(self, *args):
            self.start_args = args
            return self.native_io

        def stop(self):
            self.closed = True

        def reset(self):
            pass

        def deleteLater(self):
            pass

    class _FakeAudioDev:
        def isNull(self):
            return False

        def description(self):
            return "ADI-2/4 Pro SE (53081363)"

        def isFormatSupported(self, _fmt):
            return True

    class _FakeMedia:
        @staticmethod
        def audioOutputs():
            return [_FakeAudioDev()]

        @staticmethod
        def defaultAudioOutput():
            return _FakeAudioDev()

    monkeypatch.setattr(qo, "QMediaDevices", _FakeMedia)
    monkeypatch.setattr(qo, "QAudioSink", _FakeSink)

    out = qo.QtSinkOutput(OutputDevice("dac", "ADI-2/4 Pro SE", "coreaudio"))
    assert out.open(44100, 2, "ADI-2/4 Pro SE (53081363)", allow_default=True)
    assert out.io is None
    assert out._native_io is not None
    assert out._pumper is not None
    assert out.sink.start_args == ()  # push mode (0-arg start)

    # Write 4 stereo frames (32 bytes); first drain writes 16 bytes (aligned)
    block = np.ones((4, 2), dtype=np.float64) * 0.5
    out.write(block)
    out._drain_push_queue()
    assert len(out.sink.native_io.written) == 16
    assert out.sink.native_io.chunks == [16]
    out._drain_push_queue()
    assert len(out.sink.native_io.written) == 32
    assert out.sink.native_io.chunks == [16, 16]
    out.close()
    assert out._pumper is None
    assert out.sink is None


def test_round3_capture_and_cd_dirty_checks_avoid_redundant_churn(
        win, qtbot, monkeypatch):
    # CDPage.rebuild_drives dirty check skips repeated clear()
    clears = []
    orig_clear = win.cdPage.drive.clear
    monkeypatch.setattr(
        win.cdPage.drive, "clear",
        lambda: (clears.append(1), orig_clear()))
    win.cdPage.rebuild_drives(["http://192.0.2.26:8765"], "", drives=[])
    n1 = len(clears)
    win.cdPage.rebuild_drives(["http://192.0.2.26:8765"], "", drives=[])
    assert len(clears) == n1

    # CaptureView.set_badges dirty check skips repeated setStyleSheet()
    css_calls = []
    orig_css = win.capturePage.lblSinkBadge.setStyleSheet
    monkeypatch.setattr(
        win.capturePage.lblSinkBadge, "setStyleSheet",
        lambda s: (css_calls.append(s), orig_css(s)))
    win.capturePage.set_badges(True, False, False, False, False, False, 0, "DAC")
    c1 = len(css_calls)
    win.capturePage.set_badges(True, False, False, False, False, False, 0, "DAC")
    assert len(css_calls) == c1


def test_round4_playlist_remove_via_context_menu_and_delete_key_preserves_files(
        win, qtbot, monkeypatch):
    from PySide6.QtCore import QItemSelectionModel, QPoint
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QMenu

    from pure_player.core import library_db
    from pure_player.ui import library_view as lv

    # Build a playlist with 5 real demo tracks whose files exist on disk
    all_rows = [library_db.row_to_ref(r) for r in win.db.db.execute(
        "SELECT t.*, a.title AS album FROM tracks t "
        "LEFT JOIN albums a ON a.id = t.album_id "
        "ORDER BY t.album_id, t.number LIMIT 5"
    ).fetchall()]
    assert len(all_rows) == 5
    paths = [r.file_path for r in all_rows]
    for p in paths:
        assert os.path.isfile(p)

    pid = win.db.create_playlist("Removable List")
    win.db.add_items(pid, [r.ref_json() for r in all_rows])
    win.sidebar.refresh_playlists()
    win._open_playlist(pid)
    qtbot.wait(50)

    tbl = win.pagePlaylist.tracks
    assert tbl.rowCount() == 5

    # Intercept QMenu inside library_view to inspect actions & trigger Remove
    captured: list[dict] = []

    class _FakeMenu(QMenu):
        def exec(self, *a, **k):
            acts = [act for act in self.actions() if act.text()]
            captured.append({"labels": [a.text() for a in acts], "acts": acts})
            for a in acts:
                if a.text() == "Remove from Playlist":
                    a.trigger()
                    break
            return None

    monkeypatch.setattr(lv, "QMenu", _FakeMenu)

    # 1) Single-row right-click on unselected row 1 -> removes ONLY row 1
    tbl.clearSelection()
    y1 = tbl.rowViewportPosition(1) + 4
    tbl._menu(QPoint(20, max(2, y1)))
    qtbot.wait(50)
    assert captured and "Remove from Playlist" in captured[-1]["labels"]
    assert tbl.rowCount() == 4
    assert [it["title"] for it in win.pagePlaylist.order] == [
        all_rows[0].title, all_rows[2].title,
        all_rows[3].title, all_rows[4].title,
    ]
    # Playback order renumbered 1..4
    assert [tbl.item(r, 0).text() for r in range(4)] == ["1", "2", "3", "4"]
    # Real audio file on disk MUST remain untouched!
    for p in paths:
        assert os.path.isfile(p)

    # 2) Multi-row selection (rows 0 and 2) + right-click -> removes both
    tbl.clearSelection()
    sm = tbl.selectionModel()
    for r in (0, 2):
        sm.select(
            tbl.model().index(r, 0),
            QItemSelectionModel.SelectionFlag.Select
            | QItemSelectionModel.SelectionFlag.Rows,
        )
    y0 = tbl.rowViewportPosition(0) + 4
    tbl._menu(QPoint(20, max(2, y0)))
    qtbot.wait(50)
    assert tbl.rowCount() == 2
    assert [it["title"] for it in win.pagePlaylist.order] == [
        all_rows[2].title, all_rows[4].title,
    ]
    for p in paths:
        assert os.path.isfile(p)

    # 3) Delete key removes selected row (Linux/PC)
    tbl.selectRow(0)
    ev_del = QKeyEvent(
        QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete,
        Qt.KeyboardModifier.NoModifier)
    tbl.keyPressEvent(ev_del)
    qtbot.wait(40)
    assert tbl.rowCount() == 1
    assert win.pagePlaylist.order[0]["title"] == all_rows[4].title

    # 4) Backspace key removes selected row (macOS Delete key)
    tbl.selectRow(0)
    ev_bs = QKeyEvent(
        QKeyEvent.Type.KeyPress, Qt.Key.Key_Backspace,
        Qt.KeyboardModifier.NoModifier)
    tbl.keyPressEvent(ev_bs)
    qtbot.wait(40)
    assert tbl.rowCount() == 0
    assert win.db.playlist_items(pid) == []
    # Every single real audio file MUST STILL exist on disk!
    for p in paths:
        assert os.path.isfile(p)

    # 5) Non-playlist TrackTable (Albums inline) NEVER shows Remove or deletes
    win.show_view("albums")
    albs = [dict(r) for r in win.db.albums()]
    win.pageAlbums.show_album(albs[0])
    qtbot.wait(40)
    atbl = win.pageAlbums.tracks
    n_before = atbl.rowCount()
    assert n_before > 0
    atbl.selectRow(0)
    captured.clear()
    atbl._menu(QPoint(20, 4))
    assert captured and "Remove from Playlist" not in captured[-1]["labels"]
    atbl.keyPressEvent(QKeyEvent(
        QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete,
        Qt.KeyboardModifier.NoModifier))
    qtbot.wait(30)
    assert atbl.rowCount() == n_before
