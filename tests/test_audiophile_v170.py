"""Pure Player v1.7.0 (Zero-Copy Pre-Packed RAM-to-USB Engine) 総合自動テスト。

実測根拠（Mac Studio M4 Max / RME ADI-2/4 Pro SE / M2TECH hiFace Evo Two）に基づく
v1.7.0 の 5 本柱を C11 実ビルド＆実プロセス E2E で完全検証する:
  1. C11 ゼロコピー参照 API (ca_direct_load_ref / ca_direct_enqueue_ref) と
     64 曲ロックフリー連続リングキュー + ref_release_cb 厳密回収（リーク/二重解放 0）
  2. inOutputTime->mSampleTime 連続性監視（0 コスト sample_slips 計器）
  3. 実プロセス pure-audio-engine E2E:
     - F_NOCACHE + 1 MiB ストリーミング 1 パス直接変換 → プレパック固定 RAM プール
     - 再生中 pack_ops_during_io == 0 / zero_copy_active == True / queued_tracks 検証
     - 単一イメージ CUE の連続 1 枚キャッシュ＆オフセット 0 バイトスライス参照
     - 再生中 clear_cache() の遅延安全解放（refcount 保護）
  4. Player 統合:
     - アルバム一括マルチトラック連続装填（start_io 前に後続全曲 C キュー登録）
     - 単一イメージ CUE アルバムの一括 1 枚ロード＆ゼロコピー連続再生
  5. Settings UI 統合:
     - CoreAudio I/O バッファ 64 / 128 frames 追加（既定 Auto-Max 維持）
     - SysOptimizer タブの CoreAudio HAL / Zero-Copy 診断バッジ（日英切替・実測表示）
"""
from __future__ import annotations

import ctypes
import shutil
import struct
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest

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
def c_artifacts_v170(tmp_path_factory):
    """Compile libca_v170.so and pure-audio-engine with -Werror."""
    cc = shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("C コンパイラが見つかりません")
    d = tmp_path_factory.mktemp("v170_c_build")
    so_path = d / "libca_v170.so"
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


# ── 1. C11 ゼロコピー参照 API & 64曲リングキュー & ref回収 ─────────

def test_c11_zero_copy_multitrack_ring_and_ref_release(c_artifacts_v170):
    so_path, _eng = c_artifacts_v170
    lib = ctypes.CDLL(str(so_path))
    nb = co.NativeBridge(lib)

    release_cb_t = ctypes.CFUNCTYPE(None, ctypes.c_ulonglong)
    lib.ca_direct_set_ref_release_cb.argtypes = [release_cb_t]
    lib.ca_direct_set_ref_release_cb.restype = None
    lib.ca_direct_load_ref.argtypes = [
        ctypes.c_void_p, ctypes.c_longlong, ctypes.c_longlong,
        ctypes.c_int, ctypes.c_ulonglong]
    lib.ca_direct_load_ref.restype = ctypes.c_int
    lib.ca_direct_enqueue_ref.argtypes = [
        ctypes.c_void_p, ctypes.c_longlong,
        ctypes.c_int, ctypes.c_ulonglong]
    lib.ca_direct_enqueue_ref.restype = ctypes.c_int
    lib.ca_direct_reclaim.argtypes = []
    lib.ca_direct_reclaim.restype = None
    lib.ca_test_set_pcm_format.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.ca_test_set_pcm_format.restype = None
    lib.ca_test_render.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.ca_test_render.restype = ctypes.c_int

    released: list[int] = []
    cb = release_cb_t(lambda tok: released.append(int(tok)))
    lib.ca_direct_set_ref_release_cb(cb)
    lib.ca_test_set_pcm_format(co.CA_PCM_S32LE, 2, 0)

    # 4 tracks × 2 frames S32LE stereo (16 bytes each)
    tracks = [
        np.array([i * 1000, -i * 1000, i * 2000, -i * 2000],
                 dtype="<i4").tobytes()
        for i in range(1, 5)
    ]
    c_bufs = [ctypes.create_string_buffer(t, len(t)) for t in tracks]

    assert lib.ca_direct_load_ref(c_bufs[0], len(tracks[0]), 0, 1, 101) == co.CA_OK
    assert lib.ca_direct_enqueue_ref(c_bufs[1], len(tracks[1]), 1, 102) == co.CA_OK
    assert lib.ca_direct_enqueue_ref(c_bufs[2], len(tracks[2]), 1, 103) == co.CA_OK
    assert lib.ca_direct_enqueue_ref(c_bufs[3], len(tracks[3]), 1, 104) == co.CA_OK

    diag0 = nb.get_hal_diag()
    assert diag0.zero_copy_active is True
    assert diag0.queued_tracks == 3
    assert diag0.zero_copy_handoffs == 0

    # Render all 4 tracks in one continuous 64-byte callback
    out = ctypes.create_string_buffer(64)
    lib.ca_test_render(out, 64)
    assert out.raw == b"".join(tracks)

    ext = nb.get_ext_status()
    diag1 = nb.get_hal_diag()
    assert ext.direct_transitions == 3
    assert ext.direct_finished is True
    assert diag1.zero_copy_handoffs == 3
    assert diag1.queued_tracks == 0

    # Reclaim retires tracks 1..3; direct_stop retires track 4
    lib.ca_direct_reclaim()
    assert released == [101, 102, 103]
    nb.direct_stop()
    assert released == [101, 102, 103, 104]

    # Verify ca_direct_clear_next() releases all staged tracks (2..4) safely
    released.clear()
    assert lib.ca_direct_load_ref(c_bufs[0], len(tracks[0]), 0, 1, 201) == co.CA_OK
    assert lib.ca_direct_enqueue_ref(c_bufs[1], len(tracks[1]), 1, 202) == co.CA_OK
    assert lib.ca_direct_enqueue_ref(c_bufs[2], len(tracks[2]), 1, 203) == co.CA_OK
    nb.direct_clear_next()
    assert released == [202, 203]
    assert nb.get_hal_diag().queued_tracks == 0
    nb.direct_stop()
    assert released == [202, 203, 201]
    lib.ca_direct_set_ref_release_cb(release_cb_t(0))


# ── 2. inOutputTime->mSampleTime 連続性監視 (スリップ検知) ──────────

def test_c11_sample_time_slip_detection(c_artifacts_v170):
    so_path, _eng = c_artifacts_v170
    lib = ctypes.CDLL(str(so_path))
    nb = co.NativeBridge(lib)
    lib.ca_test_set_pcm_format.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.ca_test_set_pcm_format.restype = None

    # S32LE stereo = 8 bytes/frame -> 16 bytes = 2 frames per callback
    lib.ca_test_set_pcm_format(co.CA_PCM_S32LE, 2, 0)
    pcm = np.array([10, -10] * 16, dtype="<i2").tobytes()
    assert nb.direct_load_raw(pcm, co.FMT_S16, 0) == co.CA_OK

    buf = ctypes.create_string_buffer(16)
    # Contiguous hardware timestamps: 1000 -> 1002 -> 1004 (0 slips)
    lib.ca_test_render_ex(buf, 16, 1000.0)
    lib.ca_test_render_ex(buf, 16, 1002.0)
    lib.ca_test_render_ex(buf, 16, 1004.0)
    assert nb.get_hal_diag().sample_slips == 0

    # Inject a 4-frame hardware slip (expected 1006, got 1010) -> 1 slip
    lib.ca_test_render_ex(buf, 16, 1010.0)
    assert nb.get_hal_diag().sample_slips == 1

    # Next contiguous callback (1012) must NOT increment slips further
    lib.ca_test_render_ex(buf, 16, 1012.0)
    assert nb.get_hal_diag().sample_slips == 1
    nb.direct_stop()


# ── 3. 実プロセス pure-audio-engine ゼロコピー・単一CUE・遅延解放 ──

def test_engine_v170_zero_copy_album_cue_and_safe_cache_clear(
        c_artifacts_v170, tmp_path):
    _so, eng_bin = c_artifacts_v170

    # Part A: 3 individual WAV tracks staged before start_io -> 0 pack ops during IO
    raw_tracks = [
        np.array([k * 111, -k * 111, k * 222, -k * 222],
                 dtype="<i2").tobytes()
        for k in range(1, 4)
    ]
    paths = []
    for i, r in enumerate(raw_tracks, 1):
        p = tmp_path / f"track_{i}.wav"
        _write_pcm_wav(p, r, 44100, 16, 2)
        paths.append(p)

    # Part B: 1 single-image CUE WAV (6 frames total = 3 tracks × 2 frames)
    cue_pcm = np.array(
        [10, -10, 20, -20, 30, -30, 40, -40, 50, -50, 60, -60],
        dtype="<i2").tobytes()
    cue_wav = tmp_path / "album_image.wav"
    _write_pcm_wav(cue_wav, cue_pcm, 44100, 16, 2)

    eng = ec.PureAudioEngineBridge(
        binary_path=eng_bin, cache_mb=256, test_mode=True)
    try:
        eng.set_io_buffer_frames(64)
        eng.set_rate_settle_ms(0)
        eng.set_defer_start(True)
        assert eng.open("AppleUSBAudioEngine:RME:ADI-2/4:1",
                        44100, 2, 16, 500) == co.CA_OK

        # Stage all 3 tracks BEFORE start_io()
        assert eng.direct_load_wav_file(str(paths[0]), 0, 0, 0) == co.CA_OK
        assert eng.direct_queue_next_wav_file(str(paths[1]), 0, 0) == co.CA_OK
        assert eng.direct_queue_next_wav_file(str(paths[2]), 0, 0) == co.CA_OK
        assert eng.start_io() == co.CA_OK

        d0 = eng.get_hal_diag()
        assert d0.zero_copy_active is True
        assert d0.queued_tracks == 2
        assert d0.stream_usage_applied is True
        assert d0.power_hint_applied is True
        assert d0.safety_offset_frames == 13
        assert d0.pack_ops_during_io == 0

        # Render 3 tracks continuously with valid sample timestamps
        out = eng.test_render_ts(48, 0)
        expected = b"".join(
            co.pack_pcm_bitperfect(r, co.FMT_S16, co.FMT_S32)
            for r in raw_tracks)
        assert out == expected

        d1 = eng.get_hal_diag()
        assert d1.zero_copy_handoffs == 2
        assert d1.sample_slips == 0
        assert d1.pack_ops_during_io == 0

        # Part B: Single-image CUE loaded ONCE as (path, 0, 0), sliced 3 ways
        eng.clear_cache()
        eng.close()
        assert eng.open("AppleUSBAudioEngine:RME:ADI-2/4:1",
                        44100, 2, 16, 500) == co.CA_OK
        assert eng.preload_wav_file(str(cue_wav), 0, 0) == co.CA_OK
        usage, _cap, entries = eng.cache_stats()
        assert entries == 1 and usage == len(cue_pcm) * 2

        assert eng.direct_load_wav_file(str(cue_wav), 0, 2, 0) == co.CA_OK
        assert eng.direct_queue_next_wav_file(str(cue_wav), 2, 4) == co.CA_OK
        assert eng.direct_queue_next_wav_file(str(cue_wav), 4, 6) == co.CA_OK
        # Still ONE contiguous cache entry!
        assert eng.cache_stats()[2] == 1
        assert eng.start_io() == co.CA_OK

        # Clear cache WHILE tracks are playing/queued — refcount MUST protect
        # the pinned buffer so playback finishes bit-exact without crash!
        eng.clear_cache()
        assert eng.cache_stats()[2] == 0

        cue_out = eng.test_render_ts(48, 0)
        assert cue_out == co.pack_pcm_bitperfect(
            cue_pcm, co.FMT_S16, co.FMT_S32)
        d2 = eng.get_hal_diag()
        assert d2.zero_copy_handoffs == 2
        assert d2.pack_ops_during_io == 0
        assert d2.sample_slips == 0
    finally:
        eng.shutdown()


# ── 4. Player 統合: マルチトラック一括装填 & 単一CUE 1枚連続ロード ─

def test_player_v170_multitrack_batch_stage_and_single_cue_image(
        c_artifacts_v170, tmp_path, monkeypatch, qapp):
    """単一イメージ CUE アルバム（3トラック）を Player で再生すると:
    - 親 WAV 全体が 1 エントリとして連続プレパック＆mlock 固定される
    - start_io 前に後続 2 トラックまで C 側リングキューへ一括ゼロコピー装填される
    - 再生中の pack_ops_during_io == 0、zero_copy_active == True である
    """
    _so, eng_bin = c_artifacts_v170
    # 3 seconds total = 3 × 1.0 s CUE slices inside ONE WAV
    pcm = np.array([500, -500] * (44100 * 3), dtype="<i2").tobytes()
    img_wav = tmp_path / "single_cue_album.wav"
    _write_pcm_wav(img_wav, pcm, 44100, 16, 2)

    tracks = [
        TrackRef(
            track_id=i + 1, title=f"CUE Track {i + 1}", album="Single Image",
            file_path=str(img_wav), duration=1.0,
            start_sample=i * 44100, end_sample=(i + 1) * 44100,
            fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2))
        for i in range(3)
    ]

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

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("preload_policy", "before_play")
    st.set("ultra_silence_mode", True)
    st.set("ca_isolated_engine", True)

    pl = Player(st, EQState())
    try:
        pl.set_queue(tracks, 0)
        pl.play()

        deadline = time.monotonic() + 5.0
        diag = co.CaHalDiag()
        while time.monotonic() < deadline:
            diag = eng.get_hal_diag()
            if diag.zero_copy_active and diag.queued_tracks == 2:
                break
            time.sleep(0.05)

        usage, _cap, entries = eng.cache_stats()
        assert entries == 1, f"single CUE image must stay 1 contiguous entry, got {entries}"
        assert usage == len(pcm) * 2
        assert diag.zero_copy_active is True
        assert diag.queued_tracks == 2
        assert diag.pack_ops_during_io == 0
        assert diag.sample_slips == 0
        assert len(pl._direct_staged_queue) == 2

        pl.stop()
        t0 = time.monotonic()
        while pl.is_running() and (time.monotonic() - t0) < 2.0:
            time.sleep(0.02)
        assert not pl.is_running()
    finally:
        pl.shutdown()
        eng.shutdown()


# ── 5. Settings UI 統合: 64/128 frames & HAL 診断バッジ ─────────────

@pytest.mark.usefixtures("qapp")
def test_settings_v170_io_buffer_64_128_and_hal_diag_badge(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Settings ▸ Audio Output に 64 / 128 frames が存在（既定 Auto-Max 維持）、
    macOS SysOptimizer に HAL/Zero-Copy 診断バッジが表示され日英切替と
    実測ステータス反映が正常動作することを検証。"""
    import sys

    from PySide6.QtWidgets import QComboBox, QLabel

    from pure_player.core import cd_drive, optimizer
    from pure_player.ui.main_window import MainWindow
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        optimizer, "macos_background_noise_probes", lambda: [])

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    d = SettingsDialog(w)
    qtbot.addWidget(d)
    d.show()

    # 1) 64 / 128 frames exist, default remains 0 (Auto-Max)
    cio = d.findChild(QComboBox, "cfgCaIoFrames")
    assert cio is not None
    assert cio.currentData() == 0
    assert cio.findData(64) >= 0
    assert cio.findData(128) >= 0
    cio.setCurrentIndex(cio.findData(64))
    assert w.settings.get("ca_io_buffer_frames") == 64

    # 2) SysOptimizer HAL diag badge: standby -> live active -> JA/EN
    d.tabs.setCurrentIndex(SettingsDialog.TAB_SYSOPT)
    qtbot.wait(40)
    b_hal = d.findChild(QLabel, "cfgBadgeHalDiag")
    assert b_hal is not None and b_hal.isVisible()
    assert "待機中" in b_hal.text()

    live_diag = co.CaHalDiag(
        actual_sample_rate=44100.0,
        device_latency_frames=13,
        safety_offset_frames=13,
        stream_usage_applied=True,
        power_hint_applied=True,
        zero_copy_active=True,
        queued_tracks=5,
        sample_slips=0,
    )
    monkeypatch.setattr(w.player, "is_running", lambda: True)
    monkeypatch.setattr(w.player, "hal_diag", lambda poll=False: live_diag)
    d._opt_status()
    assert "Zero-Copy" in b_hal.text()
    assert "44.100 kHz" in b_hal.text()
    assert "Safety 13f" in b_hal.text()
    assert "スリップ 0" in b_hal.text()

    # Switch language JA -> EN and check dialog size invariance
    sz_ja = d.size()
    d.tabs.setCurrentIndex(SettingsDialog.TAB_LANGUAGE)
    d.rbLangEn.setChecked(True)
    assert d.size() == sz_ja
    assert "Slips 0" in b_hal.text()
    d.rbLangJa.setChecked(True)
    assert d.size() == sz_ja

    # 3) Direct RAM vs CoreAudio Direct (uncached remote CDDA / ring) labels
    ring_diag = co.CaHalDiag(
        actual_sample_rate=44100.0,
        device_latency_frames=13,
        safety_offset_frames=13,
        stream_usage_applied=True,
        power_hint_applied=True,
        zero_copy_active=False,
        queued_tracks=0,
        sample_slips=0,
    )
    monkeypatch.setattr(w.player, "hal_diag", lambda poll=False: ring_diag)
    w.player._direct_active_hint = True
    d._opt_status()
    assert "Direct RAM" in b_hal.text()

    w.player._direct_active_hint = False
    d._opt_status()
    assert "CoreAudio Direct" in b_hal.text()
    assert "44.100 kHz" in b_hal.text()
    assert "Safety 13f" in b_hal.text()
    d.close()


# ── 6. Mac Studio 実機フィードバック回帰テスト ───────────────────────

def test_v170_close_resets_hal_diag_and_ring_output_polls_diag(
        c_artifacts_v170, tmp_path, qapp):
    """engine_client.close() が古い Zero-Copy 診断を残留させず、
    _prepare_ring_output()（リモートCD未キャッシュ再生等）が hal_diag(poll=True)
    を 1 回取得して _direct_active_hint=False へ切替えることを検証。"""
    _so, eng_bin = c_artifacts_v170
    eng = ec.PureAudioEngineBridge(
        binary_path=eng_bin, cache_mb=64, test_mode=True)
    try:
        assert eng.open("AppleUSBAudioEngine:RME:ADI-2/4:1",
                        44100, 2, 16, 500) == co.CA_OK
        d_open = eng.get_hal_diag()
        assert d_open.actual_sample_rate > 0.0
        assert eng.cached_hal_diag().actual_sample_rate > 0.0

        eng.close()
        d_closed = eng.cached_hal_diag()
        assert d_closed.actual_sample_rate == 0.0
        assert d_closed.zero_copy_active is False
    finally:
        eng.shutdown()

    # _prepare_ring_output must poll hal_diag and clear _direct_active_hint
    st = Settings(str(tmp_path / "settings_ring.json"))
    pl = Player(st, EQState())
    try:
        pl._direct_active_hint = True
        calls: list[str] = []

        class _FakeOut:
            def direct_stop(self):
                calls.append("direct_stop")

            def start_io(self):
                calls.append("start_io")

            def hal_diag(self, poll: bool = False):
                calls.append(f"hal_diag:{poll}")
                return co.CaHalDiag(actual_sample_rate=44100.0)

        pl._prepare_ring_output(_FakeOut())
        assert pl._direct_active_hint is False
        assert calls == ["direct_stop", "start_io", "hal_diag:True"]
    finally:
        pl.shutdown()


def test_v170_make_output_reconfigures_on_io_buffer_change(tmp_path, qapp):
    """同一デバイス・同一レート(44.1kHz)でも Settings で ca_io_buffer_frames
    を変更した場合は既存ハンドルをそのまま再利用せず reconfigure() すること。"""
    st = Settings(str(tmp_path / "settings_iobuf.json"))
    st.set("output_mode", "pure")
    st.set("ca_io_buffer_frames", 64)
    pl = Player(st, EQState())
    try:
        events: list[tuple] = []

        class _FakeCaOut:
            def __init__(self):
                self.io_buffer_frames = 64
                self.dop_active = False

            def configure(self, **kw):
                events.append(("configure", kw.get("io_buffer_frames")))
                if kw.get("io_buffer_frames") is not None:
                    self.io_buffer_frames = int(kw["io_buffer_frames"])

            def reconfigure(self, rate, ch, bits):
                events.append(("reconfigure", rate, ch, bits))
                return True

            def set_source_bits(self, bits):
                events.append(("set_source_bits", bits))

            def set_dop_mode(self, dop):
                self.dop_active = bool(dop)

            def close(self):
                pass

        fake = _FakeCaOut()
        item = TrackRef(
            track_id=1, title="CD Track 1", album="Remote CD",
            file_path="cd:http://imac:8765/track/1", duration=10.0,
            fmt=FormatInfo(kind="cdda", rate=44100, bits=16, channels=2))

        pl.backend = fake
        pl._engine = "coreaudio"
        pl._out_sig = ("coreaudio", "dev-rme", 44100, 2, 16)
        pl._output_sig = lambda r, c, it, dop=False: (
            "coreaudio", "dev-rme", r, c, 16)

        # Same buffer (64 == 64): reuse without reconfigure
        out1 = pl._make_output(44100, 2, item)
        assert out1 is fake
        assert ("reconfigure", 44100, 2, 16) not in events

        # User changes buffer to 128 in Settings: must reconfigure in-place
        st.set("ca_io_buffer_frames", 128)
        out2 = pl._make_output(44100, 2, item)
        assert out2 is fake
        assert ("configure", 128) in events
        assert ("reconfigure", 44100, 2, 16) in events
        assert fake.io_buffer_frames == 128
    finally:
        pl.shutdown()


def test_v170_posixshmem_arm64_abi_safe_and_iokit_sync_and_direct_stop_diag(
        c_artifacts_v170, tmp_path):
    """ARM64 macOS の ctypes variadic shm_open ABI バグ対策（_posixshmem 使用・
    resource_tracker 未ロード）、SHM 経由の MP3/FLAC/CDDA 転送、direct_stop 後
    の zero_copy_active=False、および open/reconfigure 直後の IOKit 抑止同期を検証。"""
    import sys

    _so, eng_bin = c_artifacts_v170
    _open_fn, _unlink_fn, is_py_ext = ec._posix_shm_ops()
    assert is_py_ext is True
    assert "multiprocessing.resource_tracker" not in sys.modules

    eng = ec.PureAudioEngineBridge(
        binary_path=eng_bin, cache_mb=64, test_mode=True)
    dev = OutputDevice("AppleUSBAudioEngine:M2Tech:HiFace:1",
                       "HiFace Evo Two", "coreaudio", True)
    try:
        out = co.CoreAudioOutput(dev, 24, bridge=eng)
        out.configure(rate_settle_ms=0)
        assert out.open(192000, 2) is True
        # open() must synchronize IOKit sleep assertion immediately even
        # before any direct loop or ext_status() call (fixes remote CD badge)
        assert out.iokit_sleep_asserted is True

        # 1) SHM Direct RAM load (MP3 / FLAC 24-bit/192kHz path) + bit-exact verify
        pcm24 = bytes([0x11, 0x22, 0x33, 0x44, 0x55, 0x66] * 16)
        assert out.direct_load_raw_pcm(pcm24, co.FMT_S24, start_frame=0)
        d_raw = out.hal_diag(poll=True)
        assert d_raw.actual_sample_rate == 192000.0
        assert d_raw.zero_copy_active is False
        rendered = eng.test_render(len(pcm24) // 3 * 4)
        assert rendered == co.pack_pcm_bitperfect(
            pcm24, co.FMT_S24, co.FMT_S32)

        # 2) Direct WAV zero-copy followed by direct_stop() -> zero_copy must clear
        wav_path = tmp_path / "z.wav"
        _write_pcm_wav(
            wav_path, np.array([100, -100] * 16, dtype="<i2").tobytes(),
            44100, 16, 2)
        assert out.reconfigure(44100, 2, 16) is True
        assert out.iokit_sleep_asserted is True
        assert out.direct_load_wav_file(str(wav_path), 0, 0, 0) is True
        assert out.hal_diag(poll=True).zero_copy_active is True

        out.direct_stop()
        assert out.hal_diag(poll=True).zero_copy_active is False

        # 3) SHM queue-next path (2nd track via _posixshmem)
        assert out.direct_load_raw_pcm(pcm24, co.FMT_S24, start_frame=0)
        assert out.direct_queue_next_raw_pcm(pcm24, co.FMT_S24) is True

        # 4) close() resets IOKit & HAL diag; subsequent open() restores IOKit
        out.close()
        assert out.iokit_sleep_asserted is False
        assert out.open(44100, 2) is True
        assert out.iokit_sleep_asserted is True
    finally:
        eng.shutdown()


@pytest.mark.usefixtures("qapp")
def test_v170_settings_sysopt_live_updates_on_track_and_path_change(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Settings ▸ SysOptimizer を開いたまま曲切替 (pathChanged / stateChanged)
    が起きたとき、HAL 診断レート・モードとスリープ抑止バッジが即座に追従すること。"""
    import sys

    from PySide6.QtWidgets import QLabel

    from pure_player.core import cd_drive, optimizer
    from pure_player.ui.main_window import MainWindow
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        optimizer, "macos_background_noise_probes", lambda: [])

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    d = SettingsDialog(w)
    qtbot.addWidget(d)
    d.show()
    d.tabs.setCurrentIndex(SettingsDialog.TAB_SYSOPT)
    qtbot.wait(30)

    b_hal = d.findChild(QLabel, "cfgBadgeHalDiag")
    b_caf = d.findChild(QLabel, "cfgBadgeCaf")
    assert b_hal is not None and b_caf is not None

    state = {
        "diag": co.CaHalDiag(
            actual_sample_rate=44100.0, safety_offset_frames=13,
            zero_copy_active=True, sample_slips=0),
        "iokit": True,
    }
    monkeypatch.setattr(w.player, "is_running", lambda: True)
    monkeypatch.setattr(w.player, "hal_diag", lambda poll=False: state["diag"])
    monkeypatch.setattr(
        optimizer, "is_macos_iokit_sleep_active", lambda: state["iokit"])

    w.player.pathChanged.emit()
    assert "Zero-Copy" in b_hal.text()
    assert "44.100 kHz" in b_hal.text()
    assert "IOKit" in b_caf.text()

    # Switch to 192 kHz FLAC (Direct RAM) while Settings stays open
    state["diag"] = co.CaHalDiag(
        actual_sample_rate=192000.0, safety_offset_frames=13,
        zero_copy_active=False, sample_slips=0)
    w.player._direct_active_hint = True
    w.player.pathChanged.emit()
    assert "Direct RAM" in b_hal.text()
    assert "192.000 kHz" in b_hal.text()

    # Switch to uncached remote CD (CoreAudio Direct ring)
    state["diag"] = co.CaHalDiag(
        actual_sample_rate=44100.0, safety_offset_frames=13,
        zero_copy_active=False, sample_slips=0)
    w.player._direct_active_hint = False
    w.player.pathChanged.emit()
    assert "CoreAudio Direct" in b_hal.text()
    assert "44.100 kHz" in b_hal.text()
    d.close()
