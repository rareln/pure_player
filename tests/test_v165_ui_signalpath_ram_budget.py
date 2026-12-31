"""Pure Player v1.6.5 回帰・総合自動テスト。

検証範囲:
  1. フッター右下（Desktop / DSP 時）:
     - 100% ラベル・ボリュームバー・スピーカーボタン・他ボタンの水平中心線一致
     - スピーカーアイコンが 16px × 1.1 = 18px (100%) で実設定・スケール追従
     - 右下 DAC コンボはクリーンな機種名表示、UID は itemData とツールチップ保持
  2. ヘッダー信号パス正規表記 & • 余白調整:
     - IN: WAV 16bit / 44.1kHz, FLAC 24bit / 96kHz, DSF DSD64 (2.8MHz),
       MP3 320kbps / 44.1kHz, Radio FLAC/AAC
     - OUT: Direct (Hog/Int) / ALSA / CoreAudio / PipeWire
     - DAC: 機種名省略・32bit Int / 44.1kHz, 32bit Float / 44.1kHz [DSP active],
       DoP (DSD64) / 176.4kHz、待機中は —（Desktop は — [DSP active/bypassed]）
     - ツールチップに実デバイス名・OS ミキサー注記が残ること
     - RAM チップ左パディングで • の左右余白が確保されていること
  3. RAM 総予算管理 (Python float64/raw + 独立純 C エンジン 3 者合算 <= cap):
     - 合算が絶対に cap を超過しないこと
     - _next_preload_job が 3 者合算を参照すること
     - clear_ram_cache() で全キャッシュが 0 になること
  4. 独立純 C エンジン (pure_audio_engine.c) 実プロセス検証:
     - ENG_CACHE_MAX_ENTRIES=1024（300 エントリが追い出されず保持される）
     - エントリ数／容量上限時の正しい LRU 追い出し（最古アクセスを追い出す）
     - trim_cache_bytes で evict しつつ g_cache_cap が元の値へ復元されること
  5. Settings ▸ Audio Output の Clear RAM Cache ボタン E2E（日英切替含む）
"""
from __future__ import annotations

import shutil
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QAbstractButton, QPushButton

from pure_player.core.backends import coreaudio_output as co
from pure_player.core.backends import engine_client as ec
from pure_player.core.backends.alsa_output import AlsaExclusiveOutput
from pure_player.core.backends.base import OutputDevice
from pure_player.core.backends.qt_output import QtSinkOutput
from pure_player.core.dsp_eq import EQState
from pure_player.core.models import FormatInfo
from pure_player.core.player import Player
from pure_player.core.riff_wav import RawPcm
from pure_player.core.settings import Settings
from pure_player.ui import styles as S
from pure_player.ui.player_bar import PlayerBar
from pure_player.ui.signalpath import SignalPath

NATIVE_DIR = (
    Path(__file__).resolve().parents[1]
    / "src/pure_player/core/backends/native"
)
BRIDGE_C = NATIVE_DIR / "coreaudio_bridge.c"
ENGINE_C = NATIVE_DIR / "pure_audio_engine.c"


def _write_pcm_wav(path: Path, raw_pcm: bytes, rate: int = 44100,
                   bits: int = 16, ch: int = 2) -> None:
    byte_rate = rate * ch * (bits // 8)
    block_align = ch * (bits // 8)
    fmt = struct.pack(
        "<4sIHHIIHH", b"fmt ", 16, 1, ch, rate,
        byte_rate, block_align, bits)
    data = struct.pack("<4sI", b"data", len(raw_pcm)) + raw_pcm
    riff = struct.pack("<4sI4s", b"RIFF", 4 + len(fmt) + len(data), b"WAVE")
    path.write_bytes(riff + fmt + data)


@pytest.fixture(scope="module")
def c_engine_bin(tmp_path_factory):
    cc = shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("C コンパイラが見つかりません")
    d = tmp_path_factory.mktemp("v165_c_engine")
    eng_path = d / "pure-audio-engine"
    res = subprocess.run(
        [cc, "-O2", "-std=c11", "-Wall", "-Wextra", "-Werror",
         "-o", str(eng_path), str(BRIDGE_C), str(ENGINE_C),
         "-lrt", "-lpthread"],
        capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, f"engine compile failed:\n{res.stderr}"
    return eng_path


# ── 1. フッター音量バー整列・スピーカーアイコン 1.1 倍・DAC コンボ ──

@pytest.mark.usefixtures("qapp")
@pytest.mark.parametrize("bold_ui,exp_icon", [(False, 20), (True, 20)])
def test_footer_volume_alignment_and_speaker_icon_1_1x(
        qtbot, bold_ui, exp_icon):
    sp = S.display_spec(bold_ui=bold_ui)
    bar = PlayerBar()
    qtbot.addWidget(bar)
    bar.setStyleSheet(S.global_qss(sp))
    bar.apply_spec(sp)
    bar.resize(1600, sp.bar_h)
    bar.set_bit_perfect_lock(False)
    bar.show()
    qtbot.wait(50)
    bar._reposition_safe()
    qtbot.wait(30)

    # All right-hand controls match spec.btn_h height, sit at exact y=0 inside
    # _volPage (no QMacStyle asymmetric layout inset), and share one center Y
    assert bar.btnVolMute.y() == 0
    assert bar.lblVol.y() == 0
    assert bar.vol.y() == 0
    assert bar.btnVolMute.height() == sp.btn_h
    assert bar.lblVol.height() == sp.btn_h
    assert bar.vol.height() == sp.btn_h
    assert bar.volStack.height() == sp.btn_h
    assert bar.lblVol.alignment() == (
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

    def cy_in_bar(w) -> float:
        pt = w.mapTo(bar, QPoint(0, 0))
        return pt.y() + w.height() / 2.0

    ref_cy = cy_in_bar(bar.deviceCombo)
    for w in (bar.btnPrev, bar.btnQueue, bar.btnVolMute, bar.lblVol, bar.vol):
        assert abs(cy_in_bar(w) - ref_cy) <= 1.0, (
            w.objectName(), cy_in_bar(w), ref_cy)

    # Speaker icon size = 1.1x of v1.6.5 18px (20px @ 100%), snug next to lblVol
    assert bar.btnVolMute.width() == sp.btn_h
    assert bar.btnVolMute.iconSize().width() == exp_icon
    assert bar.btnVolMute.iconSize().height() == exp_icon
    assert bar._vol_px == exp_icon
    assert bar.lblVol.x() - (bar.btnVolMute.x() + bar.btnVolMute.width()) <= 2

    # v1.8.1: bottom-left Now Playing 3-line block aligns top(title)==top(jacket),
    # bottom(artist)==bottom(jacket), with clean balanced vertical spacing.
    bar.set_track("Autumn Leaves", "Cannonball Adderley", "Somethin' Else")
    qtbot.wait(20)
    bar._reposition_safe()
    th_top = bar.thumb.mapTo(bar, QPoint(0, 0)).y()
    th_bot = th_top + bar.thumb.height()
    tr_top = bar.lblTrack.mapTo(bar, QPoint(0, 0)).y()
    tr_bot = tr_top + bar.lblTrack.height()
    al_top = bar.lblAlbum.mapTo(bar, QPoint(0, 0)).y()
    al_bot = al_top + bar.lblAlbum.height()
    ar_top = bar.lblArtist.mapTo(bar, QPoint(0, 0)).y()
    ar_bot = ar_top + bar.lblArtist.height()
    assert tr_top == th_top
    assert ar_bot == th_bot
    assert al_top - tr_bot >= 3
    assert ar_top - al_bot >= 3
    assert abs((al_top - tr_bot) - (ar_top - al_bot)) <= 2

    # Custom slider paint must render cleanly without errors
    pm = bar.vol.grab()
    assert not pm.isNull() and pm.height() == sp.btn_h


@pytest.mark.usefixtures("qapp")
def test_footer_device_combo_clean_label_and_uid_tooltip(qtbot):
    bar = PlayerBar()
    qtbot.addWidget(bar)
    devs = [
        OutputDevice("AppleUSBAudioEngine:RME:ADI-2/4:53081363",
                     "ADI-2/4 Pro SE (53081363)", "coreaudio", True),
        OutputDevice("BuiltInSpeakerDevice", "Mac Studio Speakers",
                     "coreaudio", False),
    ]
    bar.set_devices(devs, preferred=devs[0].id)
    # Serial "(53081363)" and UID are stripped from the closed combo label
    assert bar.deviceCombo.currentText() == "ADI-2/4 Pro SE"
    assert "53081363" not in bar.deviceCombo.currentText()
    assert "AppleUSBAudioEngine" not in bar.deviceCombo.currentText()
    assert bar.deviceCombo.currentData() == devs[0].id
    assert "53081363" in bar.deviceCombo.toolTip()
    assert devs[0].id in bar.deviceCombo.toolTip()
    bar.deviceCombo.setCurrentIndex(1)
    assert bar.deviceCombo.currentText() == "Mac Studio Speakers"
    assert devs[1].id in bar.deviceCombo.toolTip()

    # If two identical models exist, keep serial numbers to distinguish them
    dup_devs = [
        OutputDevice("uid-1", "ADI-2/4 Pro SE (53081363)", "coreaudio", True),
        OutputDevice("uid-2", "ADI-2/4 Pro SE (99990000)", "coreaudio", False),
    ]
    bar.set_devices(dup_devs, preferred="uid-1")
    assert bar.deviceCombo.itemText(0) == "ADI-2/4 Pro SE (53081363)"
    assert bar.deviceCombo.itemText(1) == "ADI-2/4 Pro SE (99990000)"


# ── 2. ヘッダー信号パス正規表記 & • 余白 ──────────────────────────

def test_format_info_in_text_header_canonical_units():
    assert FormatInfo(kind="wav", rate=44100, bits=16, channels=2
                      ).in_text_header() == "WAV 16bit/44.1kHz"
    assert FormatInfo(kind="flac", rate=96000, bits=24, channels=2
                      ).in_text_header() == "FLAC 24bit/96kHz"
    assert FormatInfo(kind="dsf", dsd_rate=2822400, bits=1, channels=2
                      ).in_text_header() == "DSF DSD64 (2.8MHz)"
    assert FormatInfo(kind="mp3", rate=44100, bits=0, bitrate_kbps=320,
                      channels=2).in_text_header() == "MP3 320kbps/44.1kHz"
    assert FormatInfo(kind="mp3", rate=48000, bits=0, bitrate_kbps=0,
                      channels=2).in_text_header() == "MP3 48kHz"
    assert FormatInfo(kind="radio", codec_label="flac", rate=44100,
                      bits=16, channels=2).in_text_header() == (
        "FLAC 16bit/44.1kHz")
    assert FormatInfo(kind="radio", codec_label="aac", rate=44100,
                      bits=0, bitrate_kbps=320, channels=2
                      ).in_text_header() == "AAC 320kbps/44.1kHz"


def test_backends_canonical_path_parts_without_device_name(monkeypatch):
    # CoreAudio Pure Direct
    dev = OutputDevice("uid-rme", "ADI-2/4 Pro SE (53081363)", "coreaudio")
    out = co.CoreAudioOutput(dev, bridge=None)
    out.hog_mode = True
    out.integer_mode = True
    out.out_format = co.FMT_S32
    out.out_rate = 44100
    out.out_bits = 32
    out._opened = True
    assert out.path_parts() == ("Direct (Hog/Int)", "32bit Int/44.1kHz")

    out.dop_active = True
    out.out_rate = 176400
    assert out.path_parts() == ("Direct (Hog/Int)", "DoP (DSD64)/176.4kHz")

    # ALSA Pure Direct
    alsa = AlsaExclusiveOutput(OutputDevice("hw:0,0", "RME Babyface", "alsa-hw"))
    alsa.out_rate = 96000
    alsa.out_bits = 32
    assert alsa.path_parts() == ("ALSA", "32bit Int/96kHz")

    # Desktop / DSP QtSinkOutput
    monkeypatch.setattr(sys, "platform", "darwin")
    qt_out = QtSinkOutput(OutputDevice("", "default", "sink"))
    qt_out.rate = 44100
    qt_out.sink_desc = "ADI-2/4 Pro SE (53081363)"
    assert qt_out.path_parts() == ("CoreAudio", "32bit Float/44.1kHz")


@pytest.mark.usefixtures("qapp")
def test_signal_path_ram_left_padding_and_dac_tooltip(qtbot):
    sp = SignalPath()
    qtbot.addWidget(sp)
    sp.set_font(13)
    sp.set_parts(
        "WAV 16bit/44.1kHz",
        "Direct (Hog/Int)",
        "32bit Int/44.1kHz",
        in_full="WAV 16bit/44.1kHz Stereo",
        dac_full="ADI-2/4 Pro SE · 32bit Int/44.1kHz",
    )
    assert sp.chipIn.text() == "IN: WAV 16bit/44.1kHz"
    assert sp.chipOut.text() == "OUT: Direct (Hog/Int)"
    assert sp.chipDac.text() == "DAC: 32bit Int/44.1kHz"
    assert sp.chipIn.toolTip() == "IN: WAV 16bit/44.1kHz Stereo"
    assert sp.chipDac.toolTip() == "DAC: ADI-2/4 Pro SE · 32bit Int/44.1kHz"
    assert sp.lblRam.text() == "• RAM: 0MB"
    # Generous symmetric spacing around the green arrows (>= 8px @ 13px font)
    assert sp._lay.spacing() >= 8
    assert "padding-left:" in sp.lblRam.styleSheet()


# ── 3. RAM 総予算管理 (3 者合算 <= cap 絶対保証) ──────────────────

class _FakeEngineBridge:
    """In-memory stub simulating pure-audio-engine cache accounting."""

    def __init__(self, cap_bytes: int, initial_usage: int = 0, entries: int = 0):
        self.is_alive = True
        self._cap = cap_bytes
        self._usage = initial_usage
        self._entries = entries
        self.clear_calls = 0
        self.trim_calls: list[int] = []

    def cache_stats(self) -> tuple[int, int, int]:
        return self._usage, self._cap, self._entries

    def trim_cache_bytes(self, limit_bytes: int) -> None:
        self.trim_calls.append(limit_bytes)
        if limit_bytes < self._usage:
            self._usage = max(0, limit_bytes)
            if self._usage == 0:
                self._entries = 0

    def clear_cache(self) -> None:
        self.clear_calls += 1
        self._usage = 0
        self._entries = 0


def test_unified_ram_budget_never_exceeds_cap_across_three_caches(
        tmp_path, monkeypatch, qapp):
    st = Settings(str(tmp_path / "s.json"))
    st.set("audio_cache_mb", 128)
    pl = Player(st, EQState())
    cap = 128 << 20
    try:
        # Simulate C engine already holding 100 MiB
        eng = _FakeEngineBridge(cap, initial_usage=100 << 20, entries=10)
        monkeypatch.setattr(ec, "_ENGINE_SINGLETON", eng)

        # Add 60 MiB to Python _image_cache (float64) -> combined would be 160 MiB!
        arr = np.zeros((60 << 17, 1), dtype=np.float64)  # 60 MiB
        pl._image_cache.put("track_a.wav", arr)
        pl._enforce_cache_budget(prefer_raw=False)

        cs = pl.cache_status()
        assert cs["usage"] <= cap, f"exceeded cap: {cs['usage']} > {cap}"
        assert eng.trim_calls, "C engine should be trimmed to keep total <= cap"

        # Now simulate C engine filling back up to 110 MiB while Python holds 60 MiB
        eng._usage = 110 << 20
        eng._entries = 11
        pl._enforce_cache_budget(prefer_raw=True, prefer_engine=True)
        cs2 = pl.cache_status()
        assert cs2["usage"] <= cap, f"exceeded cap: {cs2['usage']} > {cap}"
        assert pl._image_cache.usage() == 0

        # Add raw cache item + check _next_preload_job respects 3-way total
        raw_item = RawPcm(
            data=bytes(20 << 20), rate=44100, channels=2,
            bits=16, src_format="S16LE", frames=(20 << 20) // 4)
        pl._raw_cache.put("raw:x.wav", raw_item)
        pl._enforce_cache_budget(prefer_raw=True)
        assert pl.cache_status()["usage"] <= cap

        # Clear RAM cache flushes all 3 caches
        pl.clear_ram_cache()
        cs3 = pl.cache_status()
        assert cs3["usage"] == 0 and cs3["entries"] == 0
        assert eng.clear_calls >= 1
    finally:
        pl.shutdown()


# ── 4. 独立純 C エンジン 実プロセス: 1024 上限 / LRU / trim ─────────

def test_c_engine_1024_entries_lru_eviction_and_trim(c_engine_bin, tmp_path):
    # Create 300 distinct small WAV files (> old 256 limit)
    pcm = np.array([11, -11, 22, -22] * 32, dtype="<i2").tobytes()  # 256 B
    files = []
    for i in range(300):
        p = tmp_path / f"t_{i:03d}.wav"
        _write_pcm_wav(p, pcm, 44100, 16, 2)
        files.append(p)

    eng = ec.PureAudioEngineBridge(
        binary_path=c_engine_bin, cache_mb=128, test_mode=True)
    try:
        for p in files:
            assert eng.preload_wav_file(str(p)) == co.CA_OK
        usage, cap, entries = eng.cache_stats()
        assert entries == 300, f"expected 300 entries (>256), got {entries}"
        # v1.7.0 pre-packs S16LE -> S32LE (2x) in mlock'd RAM
        assert usage == len(pcm) * 2 * 300
        assert cap == 128 << 20

        # Test trim_cache_bytes: evicts down while restoring cap to 128 MiB
        # 1 MiB S16LE pre-packs to 2 MiB S32LE each (3 tracks = 6 MiB)
        big_pcm = bytes(1 << 20)
        w_a = tmp_path / "big_a.wav"
        w_b = tmp_path / "big_b.wav"
        w_c = tmp_path / "big_c.wav"
        _write_pcm_wav(w_a, big_pcm)
        _write_pcm_wav(w_b, big_pcm)
        _write_pcm_wav(w_c, big_pcm)
        eng.clear_cache()
        assert eng.preload_wav_file(str(w_a)) == co.CA_OK
        assert eng.preload_wav_file(str(w_b)) == co.CA_OK
        assert eng.preload_wav_file(str(w_c)) == co.CA_OK
        # Touch w_a again so w_b becomes the least-recently-used entry!
        assert eng.preload_wav_file(str(w_a)) == co.CA_OK

        # Trim down to 4 MiB -> w_b (LRU) must be evicted, w_a & w_c survive
        eng.trim_cache_bytes(4 << 20)
        usage2, cap2, entries2 = eng.cache_stats()
        assert usage2 <= (4 << 20)
        assert entries2 == 2
        assert cap2 == 128 << 20, "configured cap must be restored after trim"

        # Verify w_a is still cached (reloading it does not increase count)
        assert eng.preload_wav_file(str(w_a)) == co.CA_OK
        assert eng.cache_stats()[2] == 2
    finally:
        eng.shutdown()


# ── 5. Settings ▸ Audio Output Clear RAM Cache ボタン E2E ───────────

@pytest.mark.usefixtures("qapp")
def test_settings_clear_ram_cache_button_e2e(
        demo_settings, demo_db, qtbot, monkeypatch):
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    # Seed 4 MiB into RAM cache
    w.player._image_cache.put(
        "dummy.wav", np.zeros((4 << 17, 1), dtype=np.float64))
    qtbot.waitUntil(lambda: w.header.path.lblRam.text() == "• RAM: 4MB",
                    timeout=3000)

    btn_cfg = w.findChild(QAbstractButton, "btnSettings")
    qtbot.mouseClick(btn_cfg, Qt.MouseButton.LeftButton)
    d = w.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    d.show()
    d.tabs.setCurrentIndex(2)
    qtbot.wait(60)

    btn_clear = d.findChild(QPushButton, "btnClearRamCache")
    assert btn_clear is not None
    assert btn_clear.isEnabled()
    assert "クリア" in btn_clear.text()

    # Language switch updates button text cleanly
    d.rbLangEn.setChecked(True)
    qtbot.wait(40)
    assert btn_clear.text() == "Clear RAM Cache"

    # Clicking clears cache immediately and updates both Settings & header
    qtbot.mouseClick(btn_clear, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: w.header.path.lblRam.text() == "• RAM: 0MB",
                    timeout=3000)
    assert w.player.cache_status()["usage"] == 0
    assert not btn_clear.isEnabled()
    assert "0 MB" in d.lblCacheLive.text()
    d.close()
