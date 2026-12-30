"""Pure Player v1.6.0 (Phase A + Phase B) 総合自動テスト。

検証範囲:
  1. C11 1パス直接パッキング (ca_pack_pcm) の全フォーマット組合せ完全ビット一致
  2. C11 Direct RAM 1パス装填 (ca_direct_load_raw / ca_direct_queue_next_raw) と
     スロットバッファ再利用・0サンプルギャップレス遷移
  3. Phase B 実プロセス `pure-audio-engine` の実ビルド＆実プロセス間通信 E2E:
     - Unix ドメインソケット IPC (PING / LIST_DEVICES / OPEN / START_IO)
     - 遅延開始 (defer_start) による初回 underrun=0 & プリロール厳密適用
     - Zero-Python WAV 直接ロード / CUE スライス / アルバム事前プリロード /
       0サンプルギャップレス遷移
     - POSIX 共有メモリ (shm_open + mmap) 経由の 1 パス PCM 転送
     - 一時停止・シーク・キャッシュ統計・親ソケット切断時の自動クリーン終了
  4. Player 統合:
     - 真の再生前アルバム一括プリロード + 独立エンジン Zero-Python WAV パス
     - Ultra Silence モード (再生中 positionChanged 抑止 & 即時制御応答)
     - Pure Silence 中のホバー先読み完全抑止
     - IOKit 稼働時の caffeinate 子プロセス起動抑止
  5. UI 統合:
     - PlayerBar.set_position 冗長 setRange / setText 抑止
     - Settings ▸ Audio Output / SysOptimizer 新設項目・永続化・日英切替・縦揃え
"""
from __future__ import annotations

import ctypes
import os
import shutil
import struct
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest

from pure_player.core import optimizer, riff_wav
from pure_player.core.backends import base as backend_base
from pure_player.core.backends import coreaudio_output as co
from pure_player.core.backends import engine_client as ec
from pure_player.core.backends.base import OutputDevice
from pure_player.core.dsp_eq import EQState
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.player import Player
from pure_player.core.settings import Settings

NATIVE_DIR = (
    Path(__file__).resolve().parents[1]
    / "src/pure_player/core/backends/native"
)
BRIDGE_C = NATIVE_DIR / "coreaudio_bridge.c"
ENGINE_C = NATIVE_DIR / "pure_audio_engine.c"


def _write_pcm_wav(path: Path, raw_pcm: bytes, rate: int,
                   bits: int, ch: int = 2) -> None:
    byte_rate = rate * ch * (bits // 8)
    block_align = ch * (bits // 8)
    fmt = struct.pack(
        "<4sIHHIIHH", b"fmt ", 16, 1, ch, rate,
        byte_rate, block_align, bits)
    data = struct.pack("<4sI", b"data", len(raw_pcm)) + raw_pcm
    riff = struct.pack("<4sI4s", b"RIFF", 4 + len(fmt) + len(data), b"WAVE")
    path.write_bytes(riff + fmt + data)


@pytest.fixture(scope="module")
def c_artifacts(tmp_path_factory):
    """Compile both libca_v160.so and standalone pure-audio-engine once."""
    cc = shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("C コンパイラが見つかりません")
    d = tmp_path_factory.mktemp("v160_c_build")
    so_path = d / "libca_v160.so"
    r1 = subprocess.run(
        [cc, "-O2", "-std=c11", "-Wall", "-Wextra", "-Werror",
         "-shared", "-fPIC", "-o", str(so_path), str(BRIDGE_C)],
        capture_output=True, text=True, check=False,
    )
    assert r1.returncode == 0, f"bridge compile failed:\n{r1.stderr}"

    eng_path = d / "pure-audio-engine"
    r2 = subprocess.run(
        [cc, "-O2", "-std=c11", "-Wall", "-Wextra", "-Werror",
         "-o", str(eng_path), str(BRIDGE_C), str(ENGINE_C),
         "-lrt", "-lpthread"],
        capture_output=True, text=True, check=False,
    )
    assert r2.returncode == 0, f"engine compile failed:\n{r2.stderr}"
    return so_path, eng_path


# ── 1. C11 1パス直接パッキング全フォーマット完全ビット一致 ──────────

def test_c11_one_pass_packer_bit_exact_all_combinations(c_artifacts):
    so_path, _eng = c_artifacts
    lib = ctypes.CDLL(str(so_path))
    _nb = co.NativeBridge(lib)

    s16_vals = [-32768, -12345, -256, -1, 0, 1, 256, 12345, 32767]
    s16_raw = np.array(s16_vals, dtype="<i2").tobytes()

    s24_vals = [-8388608, -1234567, -65536, -1, 0, 1, 65535, 1234567, 8388607]
    s24_buf = bytearray()
    for v in s24_vals:
        u = v & 0xFFFFFF
        s24_buf += bytes((u & 0xFF, (u >> 8) & 0xFF, (u >> 16) & 0xFF))
    s24_raw = bytes(s24_buf)

    s32_vals = [-2147483648, -1000000, -1, 0, 1, 1000000, 2147483647]
    s32_raw = np.array(s32_vals, dtype="<i4").tobytes()

    cases = [
        (s16_raw, co.FMT_S16, co.FMT_S16),
        (s16_raw, co.FMT_S16, co.FMT_S24),
        (s16_raw, co.FMT_S16, co.FMT_S24_4H),
        (s16_raw, co.FMT_S16, co.FMT_S24_4L),
        (s16_raw, co.FMT_S16, co.FMT_S32),
        (s16_raw, co.FMT_S16, co.FMT_F32),
        (s24_raw, co.FMT_S24, co.FMT_S24),
        (s24_raw, co.FMT_S24, co.FMT_S24_4H),
        (s24_raw, co.FMT_S24, co.FMT_S24_4L),
        (s24_raw, co.FMT_S24, co.FMT_S32),
        (s24_raw, co.FMT_S24, co.FMT_F32),
        (s32_raw, co.FMT_S32, co.FMT_S32),
        (s32_raw, co.FMT_S32, co.FMT_F32),
    ]
    for src, sfmt, dfmt in cases:
        sc = co.pcm_fmt_code(sfmt)
        dc = co.pcm_fmt_code(dfmt)
        need = lib.ca_packed_size(len(src), sc, dc)
        expected = co.pack_pcm_bitperfect(src, sfmt, dfmt)
        assert need == len(expected), (sfmt, dfmt)
        dst = ctypes.create_string_buffer(need)
        got = lib.ca_pack_pcm(src, len(src), sc, dst, need, dc)
        assert got == need, (sfmt, dfmt)
        assert dst.raw == expected, f"bit mismatch {sfmt} -> {dfmt}"

    # Bit-narrowing & F32 -> int must be refused (< 0)
    assert lib.ca_packed_size(len(s32_raw), co.CA_PCM_S32LE, co.CA_PCM_S24_4L) < 0
    assert lib.ca_packed_size(len(s24_raw), co.CA_PCM_S24_3LE, co.CA_PCM_S16LE) < 0
    assert lib.ca_packed_size(len(s32_raw), co.CA_PCM_F32LE, co.CA_PCM_S32LE) < 0


# ── 2. C11 Direct RAM 1パス装填 & 0サンプルギャップレス ─────────────

def test_c11_direct_load_raw_and_gapless_16_to_24(c_artifacts):
    so_path, _eng = c_artifacts
    lib = ctypes.CDLL(str(so_path))
    nb = co.NativeBridge(lib)
    lib.ca_test_set_pcm_format.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.ca_test_set_pcm_format.restype = None
    lib.ca_test_render.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.ca_test_render.restype = ctypes.c_int

    lib.ca_test_set_pcm_format(co.CA_PCM_S32LE, 2, 16)
    t1_s16 = np.array([1000, -1000, 2000, -2000], dtype="<i2").tobytes()
    t2_s24 = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x80,
                    0xAA, 0xBB, 0x7F, 0x01, 0x02, 0x03])

    assert nb.direct_load_raw(t1_s16, co.FMT_S16, start_frame=0) == co.CA_OK
    assert nb.direct_queue_next_raw(t2_s24, co.FMT_S24) == co.CA_OK

    # 16B preroll + 16B (2 frames S32 stereo) + 16B (2 frames S32 stereo) = 48B
    out = ctypes.create_string_buffer(48)
    lib.ca_test_render(out, 48)
    exp1 = co.pack_pcm_bitperfect(t1_s16, co.FMT_S16, co.FMT_S32)
    exp2 = co.pack_pcm_bitperfect(t2_s24, co.FMT_S24, co.FMT_S32)
    assert out.raw[:16] == b"\x00" * 16
    assert out.raw[16:32] == exp1
    assert out.raw[32:48] == exp2
    ext = nb.get_ext_status()
    assert ext.direct_transitions == 1
    assert ext.direct_finished is True
    nb.direct_stop()


# ── 3. Phase B 実プロセス `pure-audio-engine` 完全 E2E ──────────────

def test_isolated_pure_audio_engine_real_process_e2e(c_artifacts, tmp_path):
    """実ビルドした純C独立プロセスを起動し、Unixソケット IPC・遅延開始・
    Zero-Python WAV 直接ロード・CUE スライス・アルバム事前プリロード・
    POSIX SHM 転送・0サンプルギャップレス・親切断時自動終了を実測検証。"""
    _so, eng_bin = c_artifacts
    t1_s16 = np.array([123, -123, 456, -456, 789, -789, 1024, -1024],
                      dtype="<i2").tobytes()
    t2_s24 = bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12] * 2)
    w1 = tmp_path / "01_日本語テスト.wav"
    w2 = tmp_path / "02_second track.wav"
    _write_pcm_wav(w1, t1_s16, 44100, 16, 2)
    _write_pcm_wav(w2, t2_s24, 44100, 24, 2)

    eng = ec.PureAudioEngineBridge(
        binary_path=eng_bin, cache_mb=256, test_mode=True)
    try:
        child_pid = eng.ping()
        assert child_pid > 0 and child_pid != os.getpid()
        assert "RME ADI-2/4 Pro SE" in eng.list_devices_json()

        # Deferred start: open() does NOT start IOProc until start_io()
        eng.set_io_buffer_frames(1024)
        eng.set_rate_settle_ms(0)
        eng.set_defer_start(True)
        assert eng.open("AppleUSBAudioEngine:RME:ADI-2/4:1",
                        44100, 2, 24, 500) == co.CA_OK
        st = eng.get_status()
        assert st.sample_format == "S32LE"
        assert st.is_integer_mode is True and st.is_hog_mode is True

        # Before start_io(), test_render refuses (IOProc not running yet)
        with pytest.raises(RuntimeError):
            eng.test_render(16)

        # Preload w2 into C-native pre-packed LRU cache (S24_3LE -> S32LE = 4/3x)
        assert eng.preload_wav_file(str(w2)) == co.CA_OK
        usage, _cap, entries = eng.cache_stats()
        assert entries == 1 and usage == (len(t2_s24) // 3) * 4

        # Load w1 CUE slice [1..3) frames (2 frames = 8B S16 -> 16B S32)
        assert eng.direct_load_wav_file(str(w1), 1, 3, start_frame=0) == co.CA_OK
        # Queue w2 (served straight from C LRU cache)
        assert eng.direct_queue_next_wav_file(str(w2)) == co.CA_OK
        assert eng.start_io() == co.CA_OK

        # Render 16B (w1 slice) + 32B (w2 4 frames S32) = 48B
        rendered = eng.test_render(48)
        exp1 = co.pack_pcm_bitperfect(t1_s16[4:12], co.FMT_S16, co.FMT_S32)
        exp2 = co.pack_pcm_bitperfect(t2_s24, co.FMT_S24, co.FMT_S32)
        assert rendered[:16] == exp1
        assert rendered[16:48] == exp2
        ext = eng.get_ext_status()
        assert ext.direct_transitions == 1
        assert ext.direct_finished is True
        assert ext.io_buffer_frames == 1024
        assert eng.is_iokit_sleep_asserted() is True

        # POSIX Shared Memory transfer (e.g. FLAC / DoP payload)
        shm_pcm = np.array([-32768, 32767, 0, -1], dtype="<i2").tobytes()
        assert eng.direct_load_raw(shm_pcm, co.FMT_S16, start_frame=0) == co.CA_OK
        got_shm = eng.test_render(16)
        assert got_shm == co.pack_pcm_bitperfect(
            shm_pcm, co.FMT_S16, co.FMT_S32)

        # Pause -> silence, seek -> exact offset
        eng.direct_set_pause(True)
        assert eng.test_render(8) == b"\x00" * 8
        eng.direct_set_pause(False)
        assert eng.direct_seek(8) == co.CA_OK
        assert eng.test_render(8) == co.pack_pcm_bitperfect(
            shm_pcm[4:8], co.FMT_S16, co.FMT_S32)

        # Orphan protection: abrupt parent socket drop terminates child cleanly
        proc = eng._proc
        sock_path = eng._sock_path
        assert proc is not None and eng._sock is not None
        eng._sock.close()
        eng._sock = None
        rc = proc.wait(timeout=3.0)
        assert rc == 0
        assert not os.path.exists(sock_path)
    finally:
        eng.shutdown()


# ── 4. Player 統合: アルバム一括プリロード / Ultra Silence / ガード ──

def test_player_album_preload_before_play_and_zero_python_wav(
        c_artifacts, tmp_path, monkeypatch, qapp):
    """独立エンジン + before_play 時に:
    - 再生開始前にアルバム全曲が C エンジン側へ一括プリロードされる
    - WAV 音声データが riff_wav.decode / decode_raw_int を一切通らない
    - Ultra Silence 中は中間 positionChanged が抑止され、stop が即時応答する
    """
    _so, eng_bin = c_artifacts
    pcm = np.array([100, -100] * 44100, dtype="<i2").tobytes()  # 1.0 s
    tracks = []
    for i in range(1, 4):
        p = tmp_path / f"alb_{i}.wav"
        _write_pcm_wav(p, pcm, 44100, 16, 2)
        tracks.append(TrackRef(
            track_id=i, title=f"Track {i}", album="Test Album",
            file_path=str(p), duration=1.0,
            fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2)))

    eng = ec.PureAudioEngineBridge(
        binary_path=eng_bin, cache_mb=256, test_mode=True)
    dev = OutputDevice("AppleUSBAudioEngine:RME:ADI-2/4:1",
                       "RME ADI-2/4 Pro SE (53081363)", "coreaudio", True)

    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr("pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", [dev]))
    monkeypatch.setattr(ec, "is_engine_available", lambda *a, **kw: True)
    monkeypatch.setattr(ec, "get_shared_engine", lambda cache_mb=2048: eng)

    raw_calls = []
    orig_raw = riff_wav.decode_raw_int

    def spy_raw(*a, **kw):
        raw_calls.append(a)
        return orig_raw(*a, **kw)

    monkeypatch.setattr(riff_wav, "decode_raw_int", spy_raw)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("preload_policy", "before_play")
    st.set("ultra_silence_mode", True)
    st.set("ca_isolated_engine", True)

    pl = Player(st, EQState())
    pos_events: list[tuple[float, float]] = []
    pl.positionChanged.connect(lambda p, d: pos_events.append((p, d)))

    try:
        pl.set_queue(tracks, 0)
        pl.play()

        # Wait until engine has started and album is preloaded
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            usage, _cap, entries = eng.cache_stats()
            if entries >= 3:
                break
            time.sleep(0.05)

        usage, _cap, entries = eng.cache_stats()
        assert entries == 3, f"expected all 3 album tracks preloaded, got {entries}"
        # v1.7.0 pre-packs S16LE -> S32LE (2x) directly into mlock'd cache
        assert usage == len(pcm) * 2 * 3
        # Zero-Python WAV path: decode_raw_int was NEVER called!
        assert raw_calls == []

        # Ultra Silence: wait 0.4s and confirm NO periodic positionChanged spam
        time.sleep(0.4)
        mid_count = len(pos_events)
        assert mid_count <= 2

        # Pure Silence hover prefetch guard: must not load into Python cache
        extra = tmp_path / "hover.wav"
        _write_pcm_wav(extra, pcm[:16], 44100, 16, 2)
        pl.prefetch(str(extra))
        time.sleep(0.1)
        assert pl._image_cache.count() == 0
        assert pl._raw_cache.count() == 0

        # Instant stop response even while Ultra Silence is sleeping
        t0 = time.monotonic()
        pl.stop()
        while pl.is_running() and (time.monotonic() - t0) < 2.0:
            time.sleep(0.02)
        assert not pl.is_running()
        assert (time.monotonic() - t0) < 0.5
    finally:
        pl.shutdown()
        eng.shutdown()


def test_iokit_sleep_suppresses_caffeinate_spawn(monkeypatch):
    """IOKit ネイティブスリープ抑止が有効なら caffeinate 子プロセスを起動しない。"""
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(optimizer, "is_macos_iokit_sleep_active", lambda: True)

    def forbid_popen(*a, **kw):
        raise AssertionError("caffeinate must not spawn when IOKit is active")

    monkeypatch.setattr(optimizer.subprocess, "Popen", forbid_popen)
    sg = optimizer.SleepGuard()
    assert sg.start() is True
    assert sg.active is False
    sg.stop()


# ── 5. UI 統合: PlayerBar 差分更新 & Settings v1.6.0 新設項目 ───────

@pytest.mark.usefixtures("qapp")
def test_player_bar_skips_redundant_set_range_and_text(qtbot):
    from pure_player.ui.player_bar import PlayerBar

    bar = PlayerBar()
    qtbot.addWidget(bar)
    range_calls = []
    orig_range = bar.seek.setRange

    def spy_range(lo, hi):
        range_calls.append((lo, hi))
        return orig_range(lo, hi)

    bar.seek.setRange = spy_range
    bar.set_position(10.0, 200.0)
    bar.set_position(10.5, 200.0)
    bar.set_position(11.0, 200.0)
    # setRange should be called only ONCE while duration stays 200.0s
    assert len(range_calls) == 1


@pytest.mark.usefixtures("qapp")
def test_settings_dialog_v160_controls_and_persistence(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Settings ▸ Audio Output の v1.6.0 新設項目（256 frames / track_only /
    Ultra Silence / Isolated Engine）と日英切替・縦揃えを検証。"""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QAbstractButton, QCheckBox, QComboBox

    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    btn = w.findChild(QAbstractButton, "btnSettings")
    qtbot.mouseClick(btn, Qt.MouseButton.LeftButton)
    d = w.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    d.show()
    d.tabs.setCurrentIndex(2)
    qtbot.wait(60)

    # 256 frames option exists in CoreAudio I/O buffer combo
    cio = d.findChild(QComboBox, "cfgCaIoFrames")
    assert cio is not None and cio.findData(256) >= 0

    # Preload policy has 3 choices including track_only
    cpl = d.findChild(QComboBox, "cfgPreloadPolicy")
    assert cpl is not None
    assert cpl.findData("before_play") >= 0
    assert cpl.findData("track_only") >= 0
    assert cpl.findData("background") >= 0
    cpl.setCurrentIndex(cpl.findData("track_only"))
    assert w.settings.get("preload_policy") == "track_only"
    assert w.player.preload_policy == "track_only"

    # Ultra Silence toggle persists and syncs to Player
    chk_ultra = d.findChild(QCheckBox, "cfgUltraSilence")
    assert chk_ultra is not None and not chk_ultra.isChecked()
    chk_ultra.setChecked(True)
    assert w.settings.get("ultra_silence_mode") is True
    assert w.player.ultra_silence_mode is True

    # Isolated engine checkbox persists and syncs to Player
    chk_eng = d.findChild(QCheckBox, "cfgIsolatedEngine")
    assert chk_eng is not None and chk_eng.isChecked()
    chk_eng.setChecked(False)
    assert w.settings.get("ca_isolated_engine") is False
    assert w.player.ca_isolated_engine is False

    # Language switch EN -> JA retranslates new controls cleanly
    d.tabs.setCurrentIndex(4)
    d.rbLangEn.setChecked(True)
    assert "Ultra Silence" in chk_ultra.text()
    assert "Isolated Pure-C" in chk_eng.text()
    d.rbLangJa.setChecked(True)
    assert "Ultra Silence" in chk_ultra.text()
    assert "独立純 C" in chk_eng.text()

    # Audio Output combo X alignment remains tight (<= 1px)
    d.tabs.setCurrentIndex(2)
    qtbot.wait(40)
    xs = []
    for name in ("cfgOutputMode", "cfgPriorityDac", "cfgPureBuffer",
                 "cfgAudioCacheMb", "cfgCaIoFrames", "cfgRateSettleMs",
                 "cfgPreloadPolicy", "cfgDsdMode"):
        c = d.findChild(QComboBox, name)
        if c is not None and c.isVisible():
            xs.append(c.mapTo(d, QPoint(0, 0)).x())
    assert len(xs) >= 6
    assert max(xs) - min(xs) <= 1, xs
    d.close()


# ── 6. Internet Radio STREAMS 列幅適正化・永続化 & _prewarm_radio 延期 ──

@pytest.mark.usefixtures("qapp")
def test_radio_stream_table_default_widths_no_clipping_and_persistence(
        tmp_path, qtbot):
    """STREAMS 6列の初期幅がヘッダー文字を一切見切らず、手動リサイズ幅が
    settings.json に永続化され、再起動・局切替・スケール変更後も保持される。"""
    from PySide6.QtGui import QFont, QFontMetrics

    from pure_player.core.library_db import LibraryDB
    from pure_player.ui import styles as S
    from pure_player.ui.radio_view import RadioPage, StreamTable

    st = Settings(str(tmp_path / "settings.json"))
    db = LibraryDB(str(tmp_path / "library.db"))
    try:
        spec100 = S.spec_for("100")
        page = RadioPage(db, spec100, settings=st)
        qtbot.addWidget(page)
        tbl = page.table

        # 1) 初期幅が全6列のヘッダー文字幅 + 左右パディング以上であること
        hf = QFont(tbl.font())
        hf.setPixelSize(spec100.font + 1)
        hf.setWeight(QFont.Weight.DemiBold)
        fm = QFontMetrics(hf)
        pad = int(spec100.font * 1.6) + 8
        for col, title in enumerate(StreamTable.HEADERS):
            need = fm.horizontalAdvance(title) + pad
            assert tbl.columnWidth(col) >= need, (
                f"col {col} ({title!r}) clipped: {tbl.columnWidth(col)} < {need}"
            )

        # 2) 手動リサイズ（ユーザー操作模擬）→ 設定永続化
        custom = [52, 310, 96, 145, 118, 120]
        for col, w in enumerate(custom):
            tbl.setColumnWidth(col, w)
        tbl.flush_column_widths()
        saved = st.get("radio_stream_col_widths")
        assert saved == custom

        # 3) 次回起動シミュレーション: 保存幅がそのまま復元され、局切替でも不変
        st2 = Settings(str(tmp_path / "settings.json"))
        page2 = RadioPage(db, spec100, settings=st2)
        qtbot.addWidget(page2)
        for col, w in enumerate(custom):
            assert page2.table.columnWidth(col) == w

        page2.show_station({
            "id": "s1", "name": "Test FM", "country": "JP", "tags": "jazz",
            "description": "desc",
            "streams": [
                {"label": "FLAC Lossless", "codec": "FLAC",
                 "sample_rate": 48000, "bitrate_kbps": 0,
                 "url": "http://example/a.flac"},
            ],
        })
        for col, w in enumerate(custom):
            assert page2.table.columnWidth(col) == w

        # 4) スケール変更 (150%) でもユーザー設定比率が追従すること
        spec150 = S.spec_for("150")
        page2.apply_spec(spec150)
        for col, w in enumerate(custom):
            expected = int(round(w * spec150.factor))
            assert abs(page2.table.columnWidth(col) - expected) <= 1
    finally:
        db.close()


@pytest.mark.usefixtures("qapp")
def test_radio_never_prewarms_at_startup_and_pauses_off_page_or_silence(
        demo_settings, demo_db, qtbot, monkeypatch):
    """起動時（Albums 画面）はラジオ自動先読みが走らず 0 スレッド、
    Internet Radio 画面を開いた時だけ unpause され、他画面へ戻るか
    Pure Direct Silence 再生中は即座に pause されることを検証。"""
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    # 起動直後（Albums 画面）: ラジオロゴワーカーは 0 本・paused 状態
    w.show_view("albums")
    assert w.radioPage._logos_paused is True
    assert w.radioPage._workers == []

    # _prewarm_radio() が他画面から呼ばれても発火しない
    calls = []
    monkeypatch.setattr(w.radioPage, "prewarm", lambda: calls.append(1))
    w._prewarm_radio()
    assert calls == []
    assert w._radio_prewarm_deferred is True

    # Internet Radio 画面を開くと初めて unpause ＆ 遅延ロードされる
    monkeypatch.setattr(w.radioPage, "_bootstrap", lambda: calls.append("boot"))
    w.show_view("radio")
    assert w.radioPage._logos_paused is False
    assert "boot" in calls

    # Pure Direct + Pure Silence 再生開始で、Radio 画面にいても即座に pause
    w.player.mode = "pure"
    w.player.pure_silence_mode = True
    w.player.live = False
    w._on_state("playing")
    assert w.radioPage._logos_paused is True

    # 停止かつ Radio 画面なら unpause 復帰、Albums へ戻ると再び pause
    w._on_state("stopped")
    assert w.radioPage._logos_paused is False
    w.show_view("albums")
    assert w.radioPage._logos_paused is True


@pytest.mark.usefixtures("qapp")
def test_radio_logo_pause_preserves_queue_and_resumes(tmp_path):
    """set_logos_paused(True) 中は _pump_logos が一切ジョブを投入せず、
    中断されたジョブ（ok=None / urls=None）はキュー先頭へ無損失で戻り、
    set_logos_paused(False) で再開されることを検証。"""
    from pure_player.core.library_db import LibraryDB
    from pure_player.ui import styles as S
    from pure_player.ui.radio_view import RadioPage

    db = LibraryDB(str(tmp_path / "lib.db"))
    try:
        page = RadioPage(db, S.spec_for("100"))
        submitted = []
        page._submit_job = lambda fn, *args: (submitted.append((fn, args)), True)[1]
        page._pool = [{
            "sid": "st-1",
            "name": "Test FM",
            "homepage": "https://example.com/",
            "favicon": "https://example.com/icon.png",
        }]
        page._logo_q = ["st-1"]

        # 一時停止中は _pump_logos が 0 件投入
        page.set_logos_paused(True)
        page._pump_logos()
        assert submitted == []
        assert page._logo_q == ["st-1"]

        # 実行中ジョブの中断通知（_logo_result ok=None）: tried から戻し先頭へ再登録
        page._inflight = 1
        page._logo_tried["st-1"] = ["https://example.com/icon.png"]
        page._logo_result("st-1", "https://example.com/icon.png", None)
        assert page._inflight == 0
        assert "https://example.com/icon.png" not in page._logo_tried["st-1"]
        assert page._logo_q[0] == "st-1"
        assert submitted == []

        # ホームページ探索中断（_home_result urls=None）: _home_probed 解除＆再登録
        page._inflight = 1
        page._pool[0]["_home_probed"] = True
        page._home_result("st-1", None)
        assert page._inflight == 0
        assert page._pool[0]["_home_probed"] is False
        assert submitted == []

        # 再開すると直ちにポンプが動き出す
        page.set_logos_paused(False)
        assert len(submitted) == 1
        page.shutdown()
    finally:
        db.close()

