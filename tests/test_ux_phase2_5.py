"""Tests for Phase 2-5 UX improvements:
2) Window geometry / position / maximized persistence & multi-screen clamping
3) Settings -> Display COVER VIEW visualizer & fullscreen auto-hide controls
4) macOS Now Playing & media key bridge (MacMediaController + native build hook)
5) Optional playback session resume in standby (no auto-play / no DAC grab)
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QCheckBox,
    QComboBox,
    QScrollArea,
)

from pure_player.core import (
    cd_drive,
    demo,
    library_db,
    macos_media,
    session,
)
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.settings import Settings
from pure_player.ui.main_window import MainWindow
from pure_player.ui.settings_dialog import SettingsDialog


# ------------------------------------------------------------------
# 2) Window geometry clamping & MainWindow save/restore
# ------------------------------------------------------------------
def test_clamp_window_rect_multi_monitor_and_unplugged_screen():
    screens = [(0, 0, 1920, 1080), (1920, 0, 2560, 1440)]

    # Valid rect on secondary screen stays on secondary screen
    res = session.clamp_window_rect(
        {"x": 2000, "y": 80, "w": 1600, "h": 950, "maximized": False},
        screens,
    )
    assert res == ((2000, 80, 1600, 950), False)

    # Oversized rect clamped to screen available bounds, preserving maximized
    res2 = session.clamp_window_rect(
        {"x": 100, "y": 100, "w": 4000, "h": 2200, "maximized": True},
        [(0, 0, 1920, 1080)],
    )
    assert res2 == ((0, 0, 1920, 1080), True)

    # Completely off-screen (unplugged external monitor) recenters on primary
    res3 = session.clamp_window_rect(
        {"x": 5000, "y": 200, "w": 1400, "h": 900, "maximized": False},
        [(0, 0, 1920, 1080)],
    )
    assert res3 == ((260, 90, 1400, 900), False)

    # Corrupt / missing dict returns None
    assert session.clamp_window_rect(None, screens) is None
    assert session.clamp_window_rect({"x": "bad"}, screens) is None


def test_main_window_persists_and_restores_geometry(
    tmp_path, qtbot, monkeypatch
):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st_path = str(tmp_path / "settings.json")
    st = Settings(st_path)
    st.set("music_root", music)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)

    w1 = MainWindow(st, db, music)
    qtbot.addWidget(w1)
    w1.show()
    qtbot.wait(60)
    w1.setGeometry(120, 90, 1440, 880)
    qtbot.wait(60)
    w1.close()

    saved = Settings(st_path).get("window_geometry")
    assert isinstance(saved, dict)
    assert saved["w"] == 1440
    assert saved["h"] == 880
    assert saved["maximized"] is False

    # Re-open with saved settings -> geometry restored cleanly
    st2 = Settings(st_path)
    w2 = MainWindow(st2, db, music)
    qtbot.addWidget(w2)
    assert w2.width() == 1440
    assert w2.height() == 880
    assert w2._start_maximized is False
    w2.close()
    db.close()


# ------------------------------------------------------------------
# 3) Settings -> Display COVER VIEW + Window/Startup controls
# ------------------------------------------------------------------
def test_display_tab_cover_view_and_startup_controls(
    tmp_path, qtbot, monkeypatch
):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st = Settings(str(tmp_path / "settings.json"))
    st.set("music_root", music)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)

    w = MainWindow(st, db, music)
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=15000)

    btn_cfg = w.findChild(QAbstractButton, "btnSettings")
    qtbot.mouseClick(btn_cfg, Qt.MouseButton.LeftButton)
    dlg = w.findChild(SettingsDialog, "settingsDialog")
    assert dlg is not None
    dlg.show()
    qtbot.wait(60)

    # All 6 tabs remain scrollbar-free in both JA and EN
    for lang_btn in (dlg.rbLangJa, dlg.rbLangEn, dlg.rbLangJa):
        lang_btn.setChecked(True)
        qtbot.wait(20)
        for i in range(dlg.tabs.count()):
            dlg.tabs.setCurrentIndex(i)
            qtbot.wait(15)
            sa = dlg.tabs.widget(i)
            assert isinstance(sa, QScrollArea)
            assert sa.verticalScrollBar().maximum() == 0, (
                f"tab {i} has vertical scrollbar"
            )

    dlg.tabs.setCurrentIndex(0)
    qtbot.wait(20)

    # Visualizer combo -> updates CoverView & persists
    cmb = dlg.findChild(QComboBox, "cfgCoverVis")
    assert cmb is not None
    cmb.setCurrentIndex(cmb.findData("meter"))
    assert w.direct.spectrum.mode == "meter"
    assert w.settings.get("cover_visualizer") == "meter"

    # Reverse sync: cycling CoverView updates Settings combo
    w.direct.set_visualizer_mode("bars")
    assert cmb.currentData() == "bars"

    # Fullscreen auto-hide toggle
    chk_fs = dlg.findChild(QCheckBox, "cfgCoverFsHide")
    assert chk_fs is not None and chk_fs.isChecked() is True
    chk_fs.setChecked(False)
    assert w._cover_fs_autohide is False
    assert w.settings.get("cover_fs_autohide") is False

    # Remember window geometry & resume session toggles
    chk_geo = dlg.findChild(QCheckBox, "cfgRememberGeo")
    chk_res = dlg.findChild(QCheckBox, "cfgResumeSession")
    assert chk_geo.isChecked() is True
    assert chk_res.isChecked() is False
    chk_geo.setChecked(False)
    chk_res.setChecked(True)
    assert w.settings.get("remember_window_geometry") is False
    assert w.settings.get("resume_session") is True

    dlg.close()
    w.close()
    db.close()


# ------------------------------------------------------------------
# 4) macOS Now Playing & media keys controller (mock dylib + build check)
# ------------------------------------------------------------------
def test_macos_media_payload_and_controller_dispatch(tmp_path, qtbot):
    art = tmp_path / "cover.jpg"
    art.write_bytes(b"\xff\xd8\xff\xd9")
    ref = TrackRef(
        track_id=7,
        album_id=2,
        title="Blue in Green",
        performer="Miles Davis",
        album="Kind of Blue",
        file_path=str(tmp_path / "t.wav"),
        duration=337.0,
        fmt=FormatInfo("WAV", 16, 44100, 2, 1411),
    )

    p = macos_media.build_now_playing_payload(
        ref, "playing", pos_sec=42.5, cover_path=str(art))
    assert p["title"] == "Blue in Green"
    assert p["artist"] == "Miles Davis"
    assert p["album"] == "Kind of Blue"
    assert p["art_path"] == str(art)
    assert p["duration"] == 337.0
    assert p["elapsed"] == 42.5
    assert p["rate"] == 1.0
    assert p["state"] == macos_media.NP_STATE_PLAYING

    # Mock native C library
    events: list[tuple] = []
    calls: list[tuple] = []

    class _FakeLib:
        def __init__(self):
            self.cb = None

        def np_init(self, cb):
            self.cb = cb
            events.append(("init",))
            return 0

        def np_update_info(self, t, a, al, artp, dur, el, rate, st):
            events.append((
                "update",
                t.decode(), a.decode(), al.decode(), artp.decode(),
                dur, el, rate, st,
            ))

        def np_clear(self):
            events.append(("clear",))

        def np_shutdown(self):
            events.append(("shutdown",))

    fake = _FakeLib()
    ctrl = macos_media.MacMediaController(
        callbacks={
            "play_pause": lambda: calls.append(("play_pause",)),
            "next_track": lambda: calls.append(("next_track",)),
            "seek_abs": lambda sec: calls.append(("seek_abs", sec)),
        },
        position_cb=lambda: 12.0,
        lib=fake,
    )
    assert ctrl.start() is True
    ctrl.update_track(ref, cover_path=str(art))
    ctrl.update_state("playing")
    ctrl.update_position(99.5)

    # Simulate native media key callbacks arriving from MediaPlayer.framework
    fake.cb(macos_media.NP_CMD_TOGGLE, 0.0)
    fake.cb(macos_media.NP_CMD_NEXT, 0.0)
    fake.cb(macos_media.NP_CMD_SEEK_ABS, 123.4)
    qtbot.wait(50)

    assert calls == [
        ("play_pause",),
        ("next_track",),
        ("seek_abs", 123.4),
    ]
    assert any(e[0] == "update" and e[6] == 99.5 for e in events)

    ctrl.stop()
    assert ctrl.active is False
    assert events[-1] == ("shutdown",)


def test_macos_nowplaying_native_source_and_build_script_wired():
    root = Path(__file__).resolve().parents[1]
    src = root / "src/pure_player/core/backends/native/macos_nowplaying.m"
    assert src.is_file()
    txt = src.read_text(encoding="utf-8")
    for sym in ("np_api_version", "np_init", "np_update_info",
                "np_clear", "np_shutdown",
                "MPNowPlayingInfoCenter", "MPRemoteCommandCenter"):
        assert sym in txt
    build_txt = (root / "scripts/build_coreaudio_bridge.py").read_text(
        encoding="utf-8")
    assert "macos_nowplaying.m" in build_txt
    assert "libmacos_nowplaying.dylib" in build_txt


# ------------------------------------------------------------------
# 5) Optional playback session resume in standby
# ------------------------------------------------------------------
def test_session_save_load_filters_missing_and_non_local_and_tail_reset(
    tmp_path
):
    f1 = tmp_path / "a.wav"
    f2 = tmp_path / "b.wav"
    f1.write_bytes(b"RIFF")
    f2.write_bytes(b"RIFF")

    r_radio = TrackRef(
        title="FM", file_path="http://example/live.flac",
        fmt=FormatInfo("radio", 0, 48000, 2, 0),
    )
    r1 = TrackRef(
        track_id=1, title="One", performer="Art", album="Alb",
        file_path=str(f1), duration=200.0,
        fmt=FormatInfo("WAV", 16, 44100, 2, 1411),
    )
    r2 = TrackRef(
        track_id=2, title="Two", performer="Art", album="Alb",
        file_path=str(f2), duration=180.0,
        fmt=FormatInfo("WAV", 16, 44100, 2, 1411),
    )
    spath = str(tmp_path / "session.json")
    assert session.save_session(spath, [r_radio, r1, r2], 2, 75.5) is True

    loaded = session.load_session(spath)
    assert loaded is not None
    refs, idx, pos = loaded
    assert [r.title for r in refs] == ["One", "Two"]
    assert idx == 1
    assert pos == 75.5

    # Track near end (<3s remaining) resets to 0.0
    session.save_session(spath, [r1], 0, 198.5)
    _refs, _idx, pos2 = session.load_session(spath)
    assert pos2 == 0.0

    # Deleted file is safely skipped
    os.unlink(f2)
    session.save_session(spath, [r1, r2], 1, 50.0)
    refs3, idx3, pos3 = session.load_session(spath)
    assert len(refs3) == 1 and refs3[0].title == "One"
    assert idx3 == 0 and pos3 == 0.0


def test_main_window_resumes_session_in_standby_without_autoplay(
    tmp_path, qtbot, monkeypatch
):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st_path = str(tmp_path / "settings.json")
    st = Settings(st_path)
    st.set("music_root", music)
    st.set("resume_session", True)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)

    albums = db.albums()
    tracks = db.album_tracks(albums[0]["id"])
    refs = [library_db.row_to_ref(t) for t in tracks]
    assert refs

    # Save session on close of window 1
    w1 = MainWindow(st, db, music)
    qtbot.addWidget(w1)
    w1.player.stage_session(refs, min(1, len(refs) - 1), 1.5)
    w1.close()

    spath = session.session_file_path(st_path)
    assert os.path.isfile(spath)

    # Window 2 restores queue & track in standby (not playing, no DAC opened)
    w2 = MainWindow(Settings(st_path), db, music)
    qtbot.addWidget(w2)
    w2.show()
    qtbot.wait(60)

    assert len(w2.player.queue) == len(refs)
    assert w2.player.is_running() is False
    assert w2.player.backend is None
    assert w2.player.current is not None
    assert w2.player.current.title == refs[min(1, len(refs) - 1)].title
    assert w2.player._seek_to == pytest.approx(1.5)
    assert w2.bar.lblTrack.text() == w2.player.current.title

    w2.close()
    db.close()
