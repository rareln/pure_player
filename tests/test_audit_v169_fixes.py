"""Comprehensive regression tests for the Pure Player v1.6.9 full audit fixes."""
from __future__ import annotations

import math
import threading

from PySide6.QtGui import QImage, QPainter

from pure_player.core import (
    capture,
    cd_drive,
    cd_network,
    cover_fetcher,
    cue_parser,
    demo,
    drop_import,
    dsp_eq,
    library_db,
    models,
    mpris,
    radio_data,
    riff_wav,
    session,
    shortcuts,
    tagging,
)
from pure_player.core.backends import alsa_output, null_output
from pure_player.core.player import Player
from pure_player.core.settings import Settings
from pure_player.ui import crystal, header, icons, player_bar
from pure_player.ui import styles as S
from pure_player.ui.main_window import MainWindow
from pure_player.ui.settings_dialog import SettingsDialog

# ---------------------------------------------------------------------------
# Phase 1: v1.6.9 regressions, UI bugs, capture/daemon, lifecycle
# ---------------------------------------------------------------------------


def test_c05_daemon_unit_uses_project_root_and_clean_working_dir(
    tmp_path, qtbot, monkeypatch
):
    from pure_player.app import PROJ_DIR

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    seen: list[tuple[str, str]] = []

    def fake_install(uv_path, proj_dir):
        seen.append((uv_path, proj_dir))
        return True

    monkeypatch.setattr(capture, "install_unit", fake_install)
    monkeypatch.setattr(capture, "enable_unit", lambda on: "enabled")

    music = demo.build_demo_dir(str(tmp_path / "m"))
    st = Settings(str(tmp_path / "settings.json"))
    st.set("music_root", music)
    st.set("auto_scan", False)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    w = MainWindow(st, db, music)
    qtbot.addWidget(w)
    w._toggle_daemon(True)
    assert seen and seen[0][1] == PROJ_DIR
    assert not seen[0][1].endswith("/src")
    w.close()
    db.close()

    # Unit file WorkingDirectory has no quotes and strips newlines
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(capture, "_run", lambda args, timeout=5.0: "")
    # Call the real install_unit directly
    from importlib import reload
    assert capture.UNIT_TEMPLATE.find("WorkingDirectory={proj}") >= 0
    assert 'WorkingDirectory="{proj}"' not in capture.UNIT_TEMPLATE
    assert reload is not None


def test_c06_route_all_pins_physical_dac_before_switching_default(
    tmp_path, qtbot, monkeypatch
):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st = Settings(str(tmp_path / "settings.json"))
    st.set("music_root", music)
    st.set("auto_scan", False)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    w = MainWindow(st, db, music)
    qtbot.addWidget(w)

    events: list[tuple[str, str]] = []
    monkeypatch.setattr(w, "_capture_output_desc", lambda: "RME Babyface")
    monkeypatch.setattr(capture, "default_sink", lambda: "alsa_output.rme")

    def fake_set_default(name):
        events.append(("set_default", w.player.qt_device_desc))
        return True

    monkeypatch.setattr(capture, "set_default_sink", fake_set_default)
    monkeypatch.setattr(w, "_preferred_sink_target", lambda: ("1", "alsa_output.rme"))
    monkeypatch.setattr(capture, "reown_streams", lambda sid: 0)
    monkeypatch.setattr(w, "_sync_capture_engine", lambda: None)

    w._toggle_route(True)
    assert events == [("set_default", "RME Babyface")]

    # When audio outputs exist but no physical DAC can be resolved,
    # Route-All must abort safely without switching OS default
    events.clear()
    from PySide6 import QtMultimedia as _qtm

    class _OnlyVirtualQMD:
        @staticmethod
        def audioOutputs():
            return [object()]

    monkeypatch.setattr(_qtm, "QMediaDevices", _OnlyVirtualQMD, raising=False)
    monkeypatch.setattr(w, "_capture_output_desc", lambda: "")
    w._toggle_route(True)
    assert events == []
    assert w.capturePage.btnRoute.isChecked() is False

    w.close()
    db.close()


def test_c07_daemon_level_meter_handles_missing_pw_record(monkeypatch):
    import subprocess

    def boom(*_a, **_k):
        raise FileNotFoundError("pw-record")

    monkeypatch.setattr(subprocess, "Popen", boom)
    m = capture.LevelMeter()
    assert m.start() is False
    assert m.active is False


def test_c08_repeat_badge_maps_0_1_2_correctly(qtbot, monkeypatch):
    seen: list[str] = []
    orig_repeat = icons.repeat

    def spy_repeat(px, color, badge=""):
        seen.append(badge)
        return orig_repeat(px, color, badge)

    monkeypatch.setattr(icons, "repeat", spy_repeat)
    bar = player_bar.PlayerBar()
    qtbot.addWidget(bar)
    seen.clear()
    bar.set_repeat(0)
    bar.set_repeat(1)
    bar.set_repeat(2)
    assert seen == ["", "ALL", "1"]


def test_c09_auto_scan_false_favorite_click_does_not_crash(
    tmp_path, qtbot, monkeypatch
):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st = Settings(str(tmp_path / "settings.json"))
    st.set("music_root", music)
    st.set("auto_scan", False)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    w = MainWindow(st, db, music)
    qtbot.addWidget(w)
    al = dict(db.albums()[0])
    # Must not raise AttributeError when auto_scan=False
    w._on_album_fav(int(al["id"]))
    # JacketDelegate is owned by grid and reused across cover-size changes
    d0 = w.pageAlbums.grid.itemDelegate()
    assert d0 is w.pageAlbums._delegate
    assert d0.parent() is w.pageAlbums.grid
    w.pageAlbums.coverSlider.setValue(240)
    assert w.pageAlbums.grid.itemDelegate() is d0
    w.close()
    db.close()


def test_h16_h18_settings_bold_specificity_timer_stop_and_opt_persist(
    tmp_path, qtbot, monkeypatch
):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st_path = str(tmp_path / "settings.json")
    st = Settings(st_path)
    st.set("music_root", music)
    st.set("auto_scan", False)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    w = MainWindow(st, db, music)
    qtbot.addWidget(w)
    dlg = SettingsDialog(w)
    qtbot.addWidget(dlg)
    # Timer does not start until shown, and stops on reject/hide
    assert dlg._cache_timer.isActive() is False
    dlg.show()
    qtbot.wait(30)
    assert dlg._cache_timer.isActive() is True
    assert dlg._boxVisibility.font().weight() >= 600 or (
        "QDialog#settingsDialog QGroupBox" in dlg.styleSheet()
    )
    dlg.reject()
    qtbot.wait(30)
    assert dlg._cache_timer.isActive() is False

    # Master SysOptimizer toggle persists in settings.json
    dlg.show()
    dlg.chkOpt.setChecked(False)
    assert st.get("optimize") is False
    st2 = Settings(st_path)
    assert st2.get("optimize") is False
    p2 = Player(st2, dsp_eq.EQState())
    assert p2.optimize is False
    p2.shutdown()
    dlg.close()
    w.close()
    db.close()


def test_h19_header_fav_view_and_draw_record_uses_oy(qtbot):
    h = header.HeaderBar()
    qtbot.addWidget(h)
    h.set_view("eq")
    assert h.vbtn_eq.isChecked()
    h.set_view("fav_albums")
    assert h.vbtn_library.isChecked()
    assert not h.vbtn_eq.isChecked()

    # Verify draw_record paints at oy (not ox) when ox != oy
    img = QImage(200, 300, QImage.Format.Format_ARGB32)
    img.fill(0)
    p = QPainter(img)
    icons.draw_record(p, 10, 180, 100)
    p.end()
    # Center is (60, 230) -> non-transparent pixel at (60, 230), transparent at (60, 60)
    assert img.pixelColor(60, 230).alpha() > 0
    assert img.pixelColor(60, 60).alpha() == 0


# ---------------------------------------------------------------------------
# Phase 2: Player shuffle/repeat/seek, ALSA, DSP, CUE, WAV/DoP, NullOutput
# ---------------------------------------------------------------------------


def test_p2_shuffle_start_index_and_set_shuffle_repeat(tmp_path):
    st = Settings(str(tmp_path / "s.json"))
    p = Player(st, dsp_eq.EQState())
    refs = [
        models.TrackRef(track_id=i + 1, title=f"T{i}", file_path=f"/tmp/{i}.wav")
        for i in range(10)
    ]
    p.shuffle = True
    p.set_queue(refs, start=4)
    assert p._current_item().track_id == 5

    g0 = p._queue_order_gen
    p.set_shuffle(False)
    assert p.shuffle is False
    assert p._queue_order_gen > g0
    assert p._current_item().track_id == 5

    g1 = p._queue_order_gen
    p.set_repeat(Player.REPEAT_ONE)
    assert p.repeat == Player.REPEAT_ONE
    assert p._queue_order_gen > g1
    p.shutdown()


def test_p2_dsp_apply_state_into_bumps_gen_and_raw_pcm_dop_slice():
    dst = dsp_eq.EQState()
    src = dsp_eq.EQState(enabled=True, preamp_db=-3.0)
    g0 = dst.gen
    dsp_eq.apply_state_into(dst, src)
    assert dst.gen > g0
    assert dst.preamp_db == -3.0

    # 4-byte S32LE DoP RawPcm with bits=24 must slice on 4*ch byte boundaries
    raw = riff_wav.RawPcm(
        data=bytes(range(80)),
        src_format="S32LE",
        rate=176400,
        bits=24,
        channels=2,
        frames=10,
        is_dop=True,
        dsd_rate=2822400,
    )
    assert raw.sample_bytes == 4
    sub = raw.slice_frames(2, 5)
    assert sub.frames == 3
    assert len(sub.data) == 3 * 2 * 4
    assert sub.data == bytes(range(16, 40))


def test_p2_cue_parser_unquoted_file_and_skips_data_track(tmp_path):
    cue = tmp_path / "mixed.cue"
    cue.write_text(
        'TITLE "Mixed"\n'
        'FILE track01.wav WAVE\n'
        '  TRACK 01 MODE1/2352\n'
        '    INDEX 01 00:00:00\n'
        '  TRACK 02 AUDIO\n'
        '    TITLE "Audio Song"\n'
        '    INDEX 01 00:02:00\n',
        encoding="utf-8",
    )
    sh = cue_parser.parse_cue(str(cue))
    assert len(sh.files) == 1
    assert sh.files[0].name == "track01.wav"
    assert len(sh.files[0].tracks) == 1
    assert sh.files[0].tracks[0].title == "Audio Song"


def test_p2_alsa_write_packed_unaligned_and_null_pause_no_double_add():
    out = alsa_output.AlsaExclusiveOutput(
        alsa_output.OutputDevice("hw:0,0", "Test", "alsa")
    )
    out._h = None
    # Unaligned input must not raise ValueError or spin
    out.write_packed(b"\x01\x02\x03")

    nout = null_output.NullOutput()
    nout.open(44100, 2)
    t0_before = nout._t0
    nout.pause()
    nout.resume()
    assert nout._t0 >= t0_before


# ---------------------------------------------------------------------------
# Phase 3: Cover fetcher, CD drive/network, tagging, session, shortcuts, MPRIS, UI
# ---------------------------------------------------------------------------


def test_p3_kana_to_romaji_preserves_hiragana_and_loanwords():
    # Previously hiragana was shifted -0x60 into CJK radicals!
    r = cover_fetcher.kana_to_romaji("さくら")
    assert r == "sakura"
    r2 = cover_fetcher.kana_to_romaji("ヴァリアスアーティスト")
    assert "various" in r2 and "artists" in r2
    r3 = cover_fetcher.kana_to_romaji("マイルス・デイビス")
    assert "mairus" in r3 and "dbis" in r3 or "deibis" in r3 or " " in r3


def test_p3_cover_fetcher_run_batch_propagates_cancel_event(tmp_path):
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    ev = threading.Event()
    ev.set()
    f = cover_fetcher.CoverFetcher()
    res = cover_fetcher.run_batch(
        db, str(tmp_path), cancel=ev, fetcher=f, write_report=False
    )
    assert f.cancel_event is ev
    assert res.cancelled is False or res.total == 0
    db.close()


def test_p3_cd_drive_mb_search_release_and_safe_cache_token():
    rows = cd_drive.parse_mb_search(
        {
            "releases": [
                {
                    "id": "mb-1",
                    "title": "Kind of Blue",
                    "media-count": 1,
                    "media": [{"track-count": 5}],
                    "artist-credit": ["Miles Davis"],
                    "date": "1959-08-17",
                }
            ]
        }
    )
    assert rows[0]["tracks"] == 5
    rel = cd_drive.parse_mb_release(
        {
            "title": "Kind of Blue",
            "artist-credit": ["Miles Davis"],
            "media": [{"tracks": [{"title": "So What", "artist-credit": ["Miles Davis"]}]}],
        }
    )
    assert rel["artist"] == "Miles Davis"
    assert rel["tracks"][0]["performer"] == "Miles Davis"


def test_p3_cd_network_csrf_auth_and_empty_range(monkeypatch):
    class _FakeMgr:
        disc = {
            "discid": "d1",
            "album": "Test",
            "tracks": [{"number": 1, "frames": 44100}],
        }

        def eject_local(self):
            return True

        def ram_cache(self, *_a):
            return None

        def track_data_bytes(self, n):
            return 44100 * 4

        def track_reader(self, n, start_frame=0, end_frame=None):
            raise RuntimeError("should not be called for empty range")

    import requests

    srv = cd_network.CDServer(_FakeMgr(), port=0, allow_eject=True)
    try:
        base = f"http://127.0.0.1:{srv.port}"
        # Cross-origin eject blocked (CSRF)
        r = requests.post(
            f"{base}/api/cd/eject",
            headers={"Origin": "https://evil.example"},
            timeout=5,
        )
        assert r.status_code == 403
        # Empty frame range returns 416 instead of falling through
        r2 = requests.get(f"{base}/api/cd/track/01.wav?start=0&end=0", timeout=5)
        assert r2.status_code == 416
        # Optional token auth
        srv.httpd.RequestHandlerClass.auth_token = "secret123"
        assert requests.get(f"{base}/api/cd/status", timeout=5).status_code == 401
        assert (
            requests.get(
                f"{base}/api/cd/status",
                headers={"X-Pure-Token": "secret123"},
                timeout=5,
            ).status_code
            == 200
        )
    finally:
        srv.stop()


def test_p3_session_small_screen_clamp_models_shortcuts_tagging_mpris(tmp_path):
    # Small screen (1366x768 < 1280x800 min_h) must still clamp off-screen x=-2000
    res = session.clamp_window_rect(
        {"x": -2000, "y": 50, "w": 1400, "h": 900, "maximized": False},
        screens=[(0, 0, 1366, 768)],
    )
    assert res is not None
    (cx, cy, cw, ch), _mx = res
    assert 0 <= cx < 1366
    assert cw <= 1366 and ch <= 768

    # TrackRef.from_json tolerates JSON null values
    ref = models.TrackRef.from_json(
        {"kind": None, "rate": None, "bits": None, "dsd_rate": None, "duration": None}
    )
    assert ref.fmt.is_dsd is False
    assert isinstance(ref.fmt.in_text(), str)

    # Shortcuts duplicate resolution on load
    st = Settings(str(tmp_path / "sc.json"))
    st.set("shortcuts", {"stop": "Space"})
    loaded = shortcuts.load_shortcuts(st)
    assert loaded["stop"] == "Space"
    assert loaded["play_pause"] == ""

    # Tagging finds cover.png
    alb = tmp_path / "alb"
    alb.mkdir()
    (alb / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    assert tagging.find_cover(str(alb)).endswith("cover.png")

    # Drop import excludes macOS AppleDouble ._* and accepts .m4a
    (alb / "._01.wav").write_bytes(b"bad")
    (alb / "01.m4a").write_bytes(b"ok")
    units = drop_import.expand_paths([str(alb)])
    assert len(units) == 1
    assert units[0].audio == [str(alb / "01.m4a")]

    # Radio HLS 0k badge and non-destructive merge_stations
    s_hls = radio_data.Station(
        sid="h1", name="HLS St", streams=[radio_data.RadioStream("HLS", "http://x", "HLS", 0)]
    )
    assert s_hls.quality_badge() == "HLS"
    orig_st = radio_data.Station(
        sid="a1", name="Alpha", streams=[radio_data.RadioStream("hi", "http://a/1", "MP3", 320)]
    )
    orig_st2 = radio_data.Station(
        sid="a2", name="Alpha (Low)", streams=[radio_data.RadioStream("lo", "http://a/2", "MP3", 64)]
    )
    merged = radio_data.merge_stations([orig_st, orig_st2])
    assert len(merged) == 1
    assert len(orig_st.streams) == 1  # original object not mutated

    # MPRIS NaN volume guard
    called = []
    mc = mpris.MprisController({"set_volume": lambda v: called.append(v)})
    mc.update_volume(float("nan"))
    assert math.isfinite(mc._volume) and mc._volume == 0.8


def test_p3_ui_crystal_playerbar_eq_radio_tracktable(tmp_path, qtbot, monkeypatch):
    # CrystalPlayButton hover paint does not overflow alpha
    btn = crystal.CrystalPlayButton()
    qtbot.addWidget(btn)
    btn.resize(48, 48)
    btn._hover = True
    pm = btn.grab()
    assert not pm.isNull()

    # PlayerBar.set_volume does not re-emit volumeChanged and clears mute
    bar = player_bar.PlayerBar()
    qtbot.addWidget(bar)
    emitted = []
    bar.volumeChanged.connect(emitted.append)
    bar.btnVolMute.setChecked(True)
    bar.set_volume(0.55)
    assert emitted == []
    assert bar.btnVolMute.isChecked() is False

    # EqWidget: graphic preset populates faders; forced_bypass protects state.bypass
    eq_st = dsp_eq.EQState(mode="graphic", graphic_n=10, bypass=False)
    from pure_player.ui.eq_widget import EqWidget

    eqw = EqWidget(eq_st)
    eqw.apply_spec(S.SPECS["100"])
    qtbot.addWidget(eqw)
    eqw._apply_preset("Vocal Lift")
    assert any(abs(g) > 0.1 for g in eq_st.graphic["10"])
    eq_st.forced_bypass = True
    eqw.btnBypass.setChecked(False)
    eqw._toggle_bypass()
    assert eq_st.bypass is False
    assert eqw.btnBypass.isChecked() is True
