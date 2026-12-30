"""Pure Player v1.6.7 回帰・総合自動テスト。

検証範囲:
  1. フェーズ1 (Settings UI 改善):
     - Language 切替 (JA <-> EN) でダイアログの縦幅・横幅が 1px も変わらないこと
       (Linux / macOS 模擬の両方、全5タブ縦スクロールバー無し)
     - SysOptimizer 案A: 上段ステータスへバックグラウンド高負荷プロセス (cfgBadgeMacBg)
       を統合、下部重複 4 行 (cfgOptStatus) を廃止、IOKit / caffeinate 表記統一
     - Audio Output RAM キャッシュ表示: 左列見出し分離＋再生中・mlock固定・大桁数でも
       1 行に収まり Clear ボタンと重ならないこと (JA/EN)
     - DSD 説明文の汎用化 (特定機種名なし・指定文言一致)
  2. フェーズ2 (再生安定化):
     - Settings ボタン押下時に GUI スレッドで subprocess.run / db.albums() / 重複
       refresh_from_state が走らないこと (Desktop モード音切れ根治)
     - TrackRef.from_json() が fmt.duration を引き継ぐこと
     - decoder.decode_to_raw_int() の abort キャンセル
     - macOS Pure Direct before_play 時の MP3 アルバム即時開始 (1曲目のみ展開→即 start_io)
     - プリロード中断時の start_io() 誤発火防止
     - 非 WAV のバックグラウンド先読み (_next_preload_job) と展開サイズ見積もり
     - pure-audio-engine 起動 READY 待機タイムアウト保護
  3. 起動時即時表示 & 差分 0 件時リロード抑止
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QAbstractButton, QLabel, QPushButton, QScrollArea

from pure_player.core import decoder, optimizer
from pure_player.core.backends import engine_client as ec
from pure_player.core.dsp_eq import EQState
from pure_player.core.library_db import ScanStats
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.player import Player
from pure_player.core.settings import Settings


def _write_mp3(path: Path, seconds: float = 0.4, freq: int = 440) -> None:
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=44100:duration={seconds}",
        "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, timeout=20)
    assert res.returncode == 0, res.stderr.decode("utf-8", "replace")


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


# ── 1. Settings UI 改善 ──────────────────────────────────────────────

@pytest.mark.usefixtures("qapp")
@pytest.mark.parametrize("plat", ["linux", "darwin"])
def test_settings_dialog_size_invariant_across_language_toggles(
        win, qtbot, monkeypatch, plat):
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(sys, "platform", plat)
    monkeypatch.setattr(optimizer, "macos_background_noise_probes", lambda: [])
    win.open_settings()
    d = win.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    qtbot.wait(60)

    sz_ja = (d.width(), d.height())
    assert sz_ja[0] >= 980 and sz_ja[1] >= 720

    # Toggle JA -> EN -> JA -> EN: exact 0 px change every time
    d.tabs.setCurrentIndex(d.TAB_LANGUAGE)
    for rb in (d.rbLangEn, d.rbLangJa, d.rbLangEn, d.rbLangJa):
        rb.setChecked(True)
        qtbot.wait(30)
        assert (d.width(), d.height()) == sz_ja, (
            f"size drifted on {plat}: {(d.width(), d.height())} != {sz_ja}")

    # No tab needs a vertical scrollbar in either language
    for rb in (d.rbLangJa, d.rbLangEn):
        rb.setChecked(True)
        qtbot.wait(20)
        for i in range(d.tabs.count()):
            d.tabs.setCurrentIndex(i)
            qtbot.wait(20)
            sa = d.tabs.widget(i)
            assert isinstance(sa, QScrollArea)
            assert sa.verticalScrollBar().maximum() == 0
    d.close()


@pytest.mark.usefixtures("qapp")
def test_settings_ram_cache_single_line_when_playing_and_dsd_generic_note(
        win, qtbot):
    from pure_player.ui.settings_dialog import SettingsDialog

    # Simulate playing state with large RAM cache + mlock active
    win._play_state = "playing"
    win.player.cache_status = lambda poll_engine=True: {
        "usage": 16384 << 20,
        "cap": 16384 << 20,
        "entries": 120,
        "locked": 120,
    }
    win.open_settings()
    d = win.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    d.tabs.setCurrentIndex(2)  # Audio Output
    qtbot.wait(60)

    # Left column label aligned with other rows
    lbl_ram_cap = d._audio_rows["ram"][0]
    lbl_ram_live = d._audio_rows["ram_live"][0]
    assert lbl_ram_live.text() == "現在のRAMキャッシュ:"
    assert abs(lbl_ram_live.mapTo(d, QPoint(0, 0)).x()
               - lbl_ram_cap.mapTo(d, QPoint(0, 0)).x()) <= 1

    # Single-line check in both JA and EN even at max digits + mlock
    btn = d.findChild(QPushButton, "btnClearRamCache")
    assert btn is not None
    for rb, want_lbl in ((d.rbLangJa, "現在のRAMキャッシュ:"),
                         (d.rbLangEn, "Current RAM Cache:")):
        rb.setChecked(True)
        d._cache_live()
        qtbot.wait(30)
        assert lbl_ram_live.text() == want_lbl
        assert d.lblCacheLive.wordWrap() is False
        assert d.lblCacheLive.textFormat() == Qt.TextFormat.PlainText
        assert abs(btn.height() - d.cmbCache.height()) <= 1, (
            f"Clear button height {btn.height()} != combo {d.cmbCache.height()}")
        # Left label, value text, and Clear button sit directly on row 7 with
        # identical y, height, and horizontal centerline
        assert lbl_ram_live.mapTo(d, QPoint(0, 0)).y() == d.lblCacheLive.mapTo(d, QPoint(0, 0)).y()
        assert lbl_ram_live.height() == d.lblCacheLive.height() == btn.height()
        def _cy(w):
            return w.mapTo(d, QPoint(0, 0)).y() + w.height() / 2.0

        assert abs(_cy(lbl_ram_live) - _cy(d.lblCacheLive)) <= 0.5
        assert abs(_cy(lbl_ram_live) - _cy(btn)) <= 0.5
        # Must not overlap the Clear button
        lx = d.lblCacheLive.mapTo(d, QPoint(0, 0)).x()
        bx = btn.mapTo(d, QPoint(0, 0)).x()
        assert lx + d.lblCacheLive.width() <= bx + 1

    # DSD description is generic (no RME model name) in both JA and EN
    d.rbLangJa.setChecked(True)
    qtbot.wait(20)
    ja_note = d.lblDsdNote.text()
    assert "（24/32-bit・DSD64〜256対応DAC等）" in ja_note
    assert "RME ADI-2/4 Pro SE" not in ja_note

    d.rbLangEn.setChecked(True)
    qtbot.wait(20)
    en_note = d.lblDsdNote.text()
    assert "RME ADI-2/4 Pro SE" not in en_note
    assert "DSD64" in en_note and "256" in en_note
    d.close()


@pytest.mark.usefixtures("qapp")
def test_settings_open_nonblocking_and_async_macos_bg_probe(
        win, qtbot, monkeypatch):
    """Opening Settings during playback must NOT run subprocesses or full
    db.albums() queries on the GUI thread (fixes iMac Pro Desktop dropout)."""
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(sys, "platform", "darwin")
    main_tid = threading.get_ident()
    probe_threads: list[int] = []
    albums_calls: list[int] = []
    orig_albums = win.db.albums

    def _track_albums(*a, **k):
        albums_calls.append(1)
        return orig_albums(*a, **k)

    def _fake_bg_probes():
        probe_threads.append(threading.get_ident())
        return [("mds_stores", "Spotlight Indexer (12.3% CPU)")]

    monkeypatch.setattr(win.db, "albums", _track_albums)
    monkeypatch.setattr(optimizer, "macos_background_noise_probes",
                        _fake_bg_probes)

    # Opening Settings on Display tab: zero db.albums() calls, zero GUI-thread ps
    btn = win.findChild(QAbstractButton, "btnSettings")
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    d = win.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    qtbot.wait(40)
    assert albums_calls == [], "Settings open must use COUNT(*), never db.albums()"
    assert main_tid not in probe_threads, "ps probe ran on GUI thread!"

    # Switching to SysOptimizer triggers background probe on worker thread
    d.tabs.setCurrentIndex(d.TAB_SYSOPT)
    qtbot.waitUntil(
        lambda: "Spotlight Indexer" in d.findChild(QLabel, "cfgBadgeMacBg").text(),
        timeout=3000)
    assert probe_threads and all(t != main_tid for t in probe_threads)
    assert "IOKit / caffeinate" in d.chkCaf.text()
    assert d.findChild(QLabel, "cfgOptStatus") is None
    # SysOptimizer status badges must be left-aligned
    for bname in ("cfgBadgeMlock", "cfgBadgeCaProc", "cfgBadgeEngine",
                  "cfgBadgeCaf", "cfgBadgeMacBg"):
        b = d.findChild(QLabel, bname)
        assert b is not None
        assert b.alignment() == (
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    d.close()


# ── 2. 再生安定化 (MP3 / 非 WAV / エンジン起動タイムアウト) ──────────

def test_trackref_from_json_preserves_fmt_duration():
    ref = TrackRef(
        track_id=7, title="Song", file_path="/tmp/a.mp3", duration=245.5,
        fmt=FormatInfo(kind="mp3", rate=44100, bits=0, channels=2, duration=245.5),
    )
    restored = TrackRef.from_json(ref.ref_json())
    assert restored.duration == pytest.approx(245.5)
    assert restored.fmt.duration == pytest.approx(245.5)


def test_decoder_decode_to_raw_int_respects_abort(tmp_path):
    mp3_p = tmp_path / "abort_test.mp3"
    _write_mp3(mp3_p, seconds=0.5)
    fmt = decoder.ffprobe(str(mp3_p))
    ev = threading.Event()
    ev.set()
    assert decoder.decode_to_raw_int(str(mp3_p), fmt, abort=ev) is None
    # Normal decode still succeeds
    raw = decoder.decode_to_raw_int(str(mp3_p), fmt)
    assert raw is not None and raw.bits == 24 and raw.frames > 10000


def test_macos_pure_direct_before_play_mp3_starts_immediately_without_blocking_album(
        tmp_path, monkeypatch, qapp):
    """macOS Pure Direct + before_play (default) must decode ONLY the clicked
    MP3 track before start_io() — never serially decode all 5 album MP3s
    before starting playback."""
    tracks: list[TrackRef] = []
    for i in range(5):
        p = tmp_path / f"track_{i + 1:02d}.mp3"
        # > 4.0 s so immediate pre-stage for short clips does not trigger
        _write_mp3(p, seconds=4.5, freq=440 + i * 50)
        fmt = decoder.ffprobe(str(p))
        tracks.append(TrackRef(
            track_id=i + 1, title=f"Track {i + 1}", performer="Artist",
            album="MP3 Album", file_path=str(p), duration=fmt.duration, fmt=fmt,
        ))

    decoded_before_start: list[str] = []
    orig_decode = decoder.decode_to_raw_int

    class _FakeDirectOut:
        bit_perfect = True
        integer_mode = True
        out_bits = 24
        out_format = "S32LE"
        out_bytes_per_frame = 8
        iokit_sleep_asserted = True

        def __init__(self):
            self.started = False
            self._t0 = 0.0

        def supports_direct(self):
            return True

        def supports_direct_wav_file(self):
            return False

        def can_reuse_for(self, bits, dop=False):
            return True

        def set_source_bits(self, bits):
            pass

        def set_dop_mode(self, dop):
            pass

        def direct_load_raw_pcm(self, data, src_fmt, start_frame=0):
            return len(data) > 0

        def direct_queue_next_raw_pcm(self, data, src_fmt):
            return True

        def start_io(self):
            self.started = True
            self._t0 = time.monotonic()
            return True

        def ext_status(self):
            elapsed = time.monotonic() - self._t0
            done = elapsed >= 0.15

            class _St:
                direct_transitions = 0
                direct_finished = done
                direct_pos = int(min(elapsed, 0.15) * 44100) * 8

            return _St()

        def direct_stop(self):
            pass

        def drain(self):
            pass

        def close(self):
            pass

        def path_parts(self):
            return ("Direct (Hog/Int)", "32bit Int/44.1kHz")

    fake_out = _FakeDirectOut()

    def _tracked_decode(path, fmt, **kw):
        if not fake_out.started:
            decoded_before_start.append(Path(path).name)
        return orig_decode(path, fmt, **kw)

    monkeypatch.setattr("pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(decoder, "decode_to_raw_int", _tracked_decode)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("preload_policy", "before_play")
    pl = Player(st, EQState())
    pl._make_output = lambda rate, ch, item, **kw: (
        setattr(pl, "backend", fake_out) or fake_out)
    try:
        pl.set_queue(tracks, 0)
        pl.play()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not fake_out.started:
            qapp.processEvents()
            time.sleep(0.02)
        assert fake_out.started, "MP3 playback did not start"
        # ONLY track_01.mp3 was decoded before start_io() — album tracks 2..5
        # did NOT block startup!
        assert decoded_before_start == ["track_01.mp3"], decoded_before_start
    finally:
        pl.shutdown()


def test_background_preload_supports_non_wav_on_macos_pure(
        tmp_path, monkeypatch, qapp):
    mp3_p = tmp_path / "bg_next.mp3"
    _write_mp3(mp3_p, seconds=0.4)
    fmt = decoder.ffprobe(str(mp3_p))
    ref = TrackRef(
        track_id=1, title="BG MP3", performer="A", album="B",
        file_path=str(mp3_p), duration=fmt.duration, fmt=fmt,
    )
    monkeypatch.setattr("pure_player.core.player.is_macos", lambda: True)
    st = Settings(str(tmp_path / "s.json"))
    st.set("output_mode", "pure")
    st.set("preload_policy", "background")
    pl = Player(st, EQState())
    try:
        pl.set_queue([ref], 0)
        job = pl._next_preload_job()
        assert job is not None
        assert job[1] == str(mp3_p)
        assert job[4] is ref
    finally:
        pl.shutdown()


def test_engine_client_startup_timeout_does_not_hang(tmp_path, monkeypatch):
    """If pure-audio-engine hangs without emitting READY, _ensure_started
    must time out cleanly and reap the child process."""
    stall = tmp_path / "fake-stall-engine"
    stall.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
    stall.chmod(0o755)

    monkeypatch.setattr(ec, "_READY_TIMEOUT_S", 0.25)
    eng = ec.PureAudioEngineBridge(binary_path=stall, cache_mb=128)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="timed out"):
        eng._ensure_started()
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"startup timeout took too long: {elapsed:.2f}s"
    assert not eng.is_alive


# ── 3. 起動時即時表示 & 差分 0 件時リロード抑止 ─────────────────────

@pytest.mark.usefixtures("qapp")
def test_startup_renders_immediately_and_noop_scan_preserves_state(
        demo_settings, demo_db, qtbot, monkeypatch):
    from pure_player.core import cd_drive
    from pure_player.ui import main_window as mw

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    # Pre-populate DB before MainWindow creation
    demo_db.scan(demo_settings.get("music_root"))
    assert len(demo_db.albums()) > 0

    # Block background scan from starting during __init__ so we can verify
    # immediate initial rendering with auto_scan=True
    scans_started: list[int] = []
    monkeypatch.setattr(mw.MainWindow, "start_scan",
                        lambda self: scans_started.append(1))
    demo_settings.set("auto_scan", True)
    w = mw.MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.wait(30)
    assert scans_started == [1]
    assert w.pageAlbums.model.rowCount() == len(demo_db.albums())

    # No-op scan completion (0 new albums, 0 removed) must NOT clear cover
    # cache or reload the current view
    reloads: list[int] = []
    clears: list[int] = []
    monkeypatch.setattr(w, "_reload_current", lambda: reloads.append(1))
    monkeypatch.setattr(mw, "clear_cover_cache", lambda: clears.append(1))
    w._scan_done(ScanStats(dirs=3, albums=0, tracks=5, skipped=3, removed=0))
    assert reloads == []
    assert clears == []

    # Actual change (albums=1) DOES clear cache and reload
    w._scan_done(ScanStats(dirs=3, albums=1, tracks=6, skipped=2, removed=0))
    assert reloads == [1]
    assert clears == [1]
    w.close()
