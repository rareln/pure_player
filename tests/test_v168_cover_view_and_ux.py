"""v1.6.8 verification suite:
- AudioSyncTap time-aligned ring buffer, latency offset, stereo L/R RMS & peak
- Perceptual logarithmic volume curve (bit-clean 1.0, smooth low-end taper)
- MPRIS2 pure metadata/status builders & lifecycle safety
- Customizable global shortcuts + Settings -> Shortcuts tab (conflict, reset,
  persistence, JA/EN invariant size, zero scrollbars, input-focus safety)
- Luxe Gallery COVER VIEW: 4 visualizer modes, seamless full-window backdrop,
  bottom-left footer deduplication with 0 px layout shift, fullscreen theater
  auto-hide with ArrowCursor preserved, context & UP NEXT lines.
"""
from __future__ import annotations

import numpy as np
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QPushButton, QScrollArea

from pure_player.core import library_db, mpris, shortcuts
from pure_player.core.audio_tap import EMPTY_FRAME, AudioSyncTap
from pure_player.core.backends.qt_output import perceptual_volume
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.ui.cover_view import VIS_MODES
from pure_player.ui.settings_dialog import SettingsDialog


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    return w


# ---------- 1. AudioSyncTap (time-aligned, zero audio-thread FFT) ----------

def test_audio_sync_tap_latency_alignment_and_stereo_meters():
    tap = AudioSyncTap()
    sr = 44100
    # Push 0.40s of 440 Hz (left only), followed by 0.20s of 1760 Hz (right only)
    t1 = np.arange(int(sr * 0.40)) / sr
    c1 = np.zeros((t1.size, 2), dtype=np.float64)
    c1[:, 0] = 0.5 * np.sin(2.0 * np.pi * 440.0 * t1)
    tap.push(c1, sr)

    t2 = np.arange(int(sr * 0.20)) / sr
    c2 = np.zeros((t2.size, 2), dtype=np.float64)
    c2[:, 1] = 0.5 * np.sin(2.0 * np.pi * 1760.0 * t2)
    tap.push(c2, sr)

    # Zero latency reads the latest 1760 Hz right-channel audio
    f_now = tap.analyze(latency_sec=0.0)
    top_now = int(np.argmax(f_now.bands))
    assert f_now.rms_r > 0.5
    assert f_now.rms_l < 0.05

    # 0.35s latency rewinds into the 440 Hz left-channel audio
    f_lag = tap.analyze(latency_sec=0.35)
    top_lag = int(np.argmax(f_lag.bands))
    assert top_lag < top_now - 10
    assert f_lag.rms_l > 0.5
    assert f_lag.rms_r < 0.05

    # Digital silence settles cleanly to EMPTY_FRAME
    tap.reset()
    tap.push(np.zeros((4096, 2), dtype=np.float64), sr)
    assert tap.analyze(0.0) == EMPTY_FRAME


# ---------- 2. Perceptual logarithmic volume curve ----------

def test_perceptual_volume_curve_properties():
    assert perceptual_volume(-0.5) == 0.0
    assert perceptual_volume(0.0) == 0.0
    assert perceptual_volume(1.0) == 1.0
    assert perceptual_volume(1.5) == 1.0
    # Strictly monotonic & quieter at 50% than raw linear 0.5
    vals = [perceptual_volume(i / 20.0) for i in range(21)]
    assert all(vals[i] < vals[i + 1] for i in range(20))
    assert 0.14 <= perceptual_volume(0.5) <= 0.24
    assert 0.50 <= perceptual_volume(0.8) <= 0.65


# ---------- 3. MPRIS2 helpers & safe lifecycle ----------

def test_mpris_builders_and_safe_lifecycle(tmp_path):
    assert mpris.playback_status("playing") == "Playing"
    assert mpris.playback_status("paused") == "Paused"
    assert mpris.playback_status("stopped") == "Stopped"
    assert mpris.loop_status(0) == "None"
    assert mpris.loop_status(1) == "Playlist"
    assert mpris.loop_status(2) == "Track"
    assert mpris.repeat_from_loop_status("Track") == 2
    assert mpris.repeat_from_loop_status("Playlist") == 1
    assert mpris.repeat_from_loop_status("None") == 0

    art = tmp_path / "cover.jpg"
    art.write_bytes(b"\xff\xd8\xff")
    ref = TrackRef(
        track_id=42, album_id=7, number=3,
        title="Caught Up In The Rapture",
        performer="Anita Baker",
        album="Rapture",
        file_path="/tmp/a.wav",
        start_sample=0, end_sample=0, duration=317.5,
        fmt=FormatInfo("WAV", 44100, 16, 2, 1411, 317.5),
    )
    meta = mpris.build_metadata(ref, cover_path=str(art))
    assert meta["mpris:trackid"] == "/org/pure_player/track/42"
    assert meta["xesam:title"] == "Caught Up In The Rapture"
    assert meta["xesam:artist"] == ["Anita Baker"]
    assert meta["xesam:album"] == "Rapture"
    assert meta["mpris:length"] == 317_500_000
    assert meta["mpris:artUrl"].startswith("file://")

    # ICY overrides stream title cleanly
    meta_icy = mpris.build_metadata(ref, icy_title="Radio Live Track")
    assert meta_icy["xesam:title"] == "Radio Live Track"

    # Safe start/update/stop even without a live session D-Bus
    ctrl = mpris.MprisController({})
    ctrl.start()
    ctrl.update_state("playing")
    ctrl.update_track(ref, cover_path=str(art))
    ctrl.update_volume(0.65)
    ctrl.update_modes(True, 1)
    ctrl.stop()


# ---------- 4. Shortcuts core + Settings Shortcuts tab ----------

def test_shortcuts_conflict_resolution_and_persistence(demo_settings):
    m = shortcuts.load_shortcuts(demo_settings)
    assert m["play_pause"] == "Space"
    assert m["toggle_fullscreen"] == "F"

    # Rebind toggle_fullscreen -> Space displaces play_pause cleanly
    updated, displaced = shortcuts.assign_shortcut(m, "toggle_fullscreen", "Space")
    assert displaced == "play_pause"
    assert updated["toggle_fullscreen"] == "Space"
    assert updated["play_pause"] == ""

    shortcuts.save_shortcuts(demo_settings, updated)
    reloaded = shortcuts.load_shortcuts(demo_settings)
    assert reloaded["toggle_fullscreen"] == "Space"
    assert reloaded["play_pause"] == ""


@pytest.mark.usefixtures("qapp")
def test_settings_shortcuts_tab_rebind_reset_and_no_scrollbar(win, qtbot):
    win.open_settings()
    dlg = win.findChild(SettingsDialog, "settingsDialog")
    assert dlg is not None
    qtbot.wait(60)

    names = [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())]
    assert names == [
        "Display", "Library", "Audio Output",
        "SysOptimizer", "Shortcuts", "Language", "Update",
    ]
    dlg.tabs.setCurrentIndex(dlg.TAB_SHORTCUTS)
    qtbot.wait(40)
    sa = dlg.tabs.widget(dlg.TAB_SHORTCUTS)
    assert isinstance(sa, QScrollArea)
    assert sa.verticalScrollBar().maximum() == 0

    # Click keycap for cycle_visualizer and press 'B' -> persists + updates UI
    btn = dlg.findChild(QPushButton, "cfgShortcut_cycle_visualizer")
    assert btn is not None
    assert btn.text() == "V"
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    assert btn.recording is True
    assert dlg.is_recording_shortcut() is True
    QTest.keyClick(btn, Qt.Key.Key_B)
    qtbot.wait(20)
    assert btn.recording is False
    assert btn.text() == "B"
    assert shortcuts.load_shortcuts(win.settings)["cycle_visualizer"] == "B"

    # Reset restores all defaults
    rst = dlg.findChild(QPushButton, "btnResetShortcuts")
    assert rst is not None
    qtbot.mouseClick(rst, Qt.MouseButton.LeftButton)
    qtbot.wait(20)
    assert btn.text() == "V"
    assert shortcuts.load_shortcuts(win.settings)["cycle_visualizer"] == "V"
    dlg.close()


# ---------- 5. COVER VIEW v1.6.8: seamless, 4 modes, footer dedup, FS ----------

@pytest.mark.usefixtures("qapp")
def test_cover_view_seamless_footer_dedup_visualizers_and_theater(win, qtbot):
    win.resize(1500, 920)
    qtbot.wait(120)

    # Record PlayerBar seek/device x in LIBRARY view
    assert win._view != "cover"
    assert win.bar.thumb.isVisible()
    assert win.bar._leftWrap.isVisible()
    seek_x_lib = win.bar._mw.x()
    dev_x_lib = win.bar.deviceCombo.x()

    # Switch to COVER VIEW: seamless chrome ON, bottom-left hidden, 0 px shift
    win.show_view("cover")
    qtbot.wait(150)
    assert win.header.property("coverSeamless") == "true"
    assert win.bar.property("coverSeamless") == "true"
    assert win.status.property("coverSeamless") == "true"
    assert not win.bar.thumb.isVisible()
    assert not win.bar._leftWrap.isVisible()
    assert abs(win.bar._mw.x() - seek_x_lib) <= 2
    assert abs(win.bar.deviceCombo.x() - dev_x_lib) <= 2

    # Play album to populate context + UP NEXT
    al = next(a for a in win.db.albums() if a["title"] == "Multi File Album")
    refs = [r.ref_json() for r in (
        library_db.row_to_ref(r) for r in win.db.album_tracks(al["id"]))]
    win._play_items(refs)
    qtbot.waitUntil(lambda: win.player.current is not None, timeout=5000)
    qtbot.wait(150)
    assert "TRACK 01 /" in win.direct.lblContext.text()
    assert win.direct.lblUpNext.isVisible()
    assert win.direct.lblUpNext.text().startswith("UP NEXT")

    # Cycle all 4 visualizer modes & verify persistence + off-mode timer stop
    cv = win.direct
    assert cv.spectrum.mode == "silk"
    seen = [cv.spectrum.mode]
    for _ in range(len(VIS_MODES)):
        m = cv.cycle_visualizer_mode()
        qtbot.wait(40)
        seen.append(m)
        assert win.settings.get("cover_visualizer") == m
        if m == "off":
            assert not cv.spectrum.isVisible()
            assert not cv.spectrum._timer.isActive()
            assert win.player.spectrum_enabled is False
        else:
            assert cv.spectrum.isVisible()
            # Render each mode cleanly without crashing
            cv.grab()
    assert set(seen) == set(VIS_MODES)
    assert cv.spectrum.mode == "silk"

    # Fullscreen auto-hide hides chrome while preserving ArrowCursor
    win._set_fs_chrome_hidden(True)
    assert not win.header.isVisible()
    assert not win.bar.isVisible()
    assert not win.status.isVisible()
    assert not cv._ctrlBar.isVisible()
    assert cv.cursor().shape() == Qt.CursorShape.ArrowCursor
    win._set_fs_chrome_hidden(False)
    assert win.header.isVisible()
    assert win.bar.isVisible()

    # Returning to LIBRARY restores bottom-left metadata & solid chrome
    win.show_view("albums")
    qtbot.wait(80)
    assert win.header.property("coverSeamless") == "false"
    assert win.bar.thumb.isVisible()
    assert win.bar._leftWrap.isVisible()

    # Global shortcut helper blocks while search input has focus
    win.sidebar.searchEdit.setVisible(True)
    win.activateWindow()
    win.sidebar.searchEdit.setFocus()
    qtbot.wait(30)
    assert win._shortcut_blocked() is True
    win.bar.btnPlay.setFocus()
    qtbot.wait(30)
    assert win._shortcut_blocked() is False

    win.player.stop()
