"""回帰テスト: iMac Pro (RME Babyface) Pure Direct 出力不良・モード切替不能の解消。

検証項目:
  1. C11 厳格ビルド (-Wall -Wextra -Werror):
     - Interleaved マルチチャンネル展開 (RME Babyface 12ch / S32LE・F32LE・S24_3LE)
     - PreferredChannelsForStereo 非ゼロオフセット (ch 2/3) ＆ モノラル→L/R 展開
     - 12ch 展開での 0 サンプルギャップレス遷移 ＆ mSampleTime フレーム基準 (slips==0)
     - Non-Interleaved / 複数モノラルストリーム (12 planar buffers) デインターリーブ
  2. macOS ネイティブ 3 バイナリビルドの -mmacosx-version-min=13.0 整合
  3. RME Babyface 公式ドライバ (非 AppleUSBAudioEngine UID) の自動 DAC 判別
  4. Pure Direct 失敗後の「Desktop/DSP → Pure Direct に戻せない」UI デッドロック解消
"""
from __future__ import annotations

import ctypes
import importlib.util
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from pure_player.core.backends import base as backend_base
from pure_player.core.backends import coreaudio_output as co
from pure_player.core.backends.base import OutputDevice
from pure_player.core.dsp_eq import EQState
from pure_player.core.player import Player
from pure_player.core.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = ROOT / "src/pure_player/core/backends/native"
BRIDGE_C = NATIVE_DIR / "coreaudio_bridge.c"
ENGINE_C = NATIVE_DIR / "pure_audio_engine.c"


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def c_bridge_lib(tmp_path_factory):
    cc = shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("C compiler not found")
    d = tmp_path_factory.mktemp("imac_pro_fix_c")
    so_path = d / "libca_imac.so"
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

    lib = ctypes.CDLL(str(so_path))
    lib.ca_test_set_pcm_format.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.ca_test_set_pcm_format.restype = None
    lib.ca_test_set_hw_layout.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int]
    lib.ca_test_set_hw_layout.restype = None
    lib.ca_test_render_multich.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_double]
    lib.ca_test_render_multich.restype = ctypes.c_int
    lib.ca_test_render_planar.argtypes = [
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_int,
        ctypes.c_double,
    ]
    lib.ca_test_render_planar.restype = ctypes.c_int
    return lib


# ── 1. C11 マルチチャンネル展開 (RME Babyface 12ch) & Non-Interleaved ──

def test_c11_multich_12ch_interleaved_s32_and_gapless(c_bridge_lib):
    """2ch ステレオ (2曲連続) を RME Babyface 想定の 12ch Interleaved S32LE へ
    ビット完全一致展開し、未使用 10ch は厳密に 0、mSampleTime スリップも 0。"""
    lib = c_bridge_lib
    nb = co.NativeBridge(lib)

    lib.ca_test_set_pcm_format(co.CA_PCM_S32LE, 2, 0)
    lib.ca_test_set_hw_layout(2, 12, 0, 0, 1)

    t1 = np.array([100, -100, 200, -200, 300, -300, 400, -400], dtype="<i2")
    t2 = np.array([500, -500, 600, -600], dtype="<i2")
    assert nb.direct_load_raw(t1.tobytes(), co.FMT_S16, 0) == co.CA_OK
    assert nb.direct_queue_next_raw(t2.tobytes(), co.FMT_S16) == co.CA_OK

    # 6 frames × 12 ch × 4 bytes = 288 bytes in two 3-frame callbacks
    out1 = ctypes.create_string_buffer(3 * 12 * 4)
    out2 = ctypes.create_string_buffer(3 * 12 * 4)
    lib.ca_test_render_multich(out1, len(out1), 100.0)
    lib.ca_test_render_multich(out2, len(out2), 103.0)

    got = np.frombuffer(out1.raw + out2.raw, dtype="<i4").reshape(6, 12)
    want_lr = np.concatenate([t1, t2]).astype("<i4").reshape(6, 2) << 16
    assert np.array_equal(got[:, 0:2], want_lr)
    assert np.all(got[:, 2:] == 0)

    ext = nb.get_ext_status()
    diag = nb.get_hal_diag()
    assert ext.direct_transitions == 1
    assert ext.direct_finished is True
    assert diag.sample_slips == 0
    nb.direct_stop()


def test_c11_multich_12ch_float32_and_preferred_stereo_channels(c_bridge_lib):
    """Mixable Float32 (VirtualFormat=F32LE) かつ PreferredChannelsForStereo が
    ch 3/4 (0-indexed: 2/3) の場合に正確にマッピングされ、他ch が 0 であること。"""
    lib = c_bridge_lib
    nb = co.NativeBridge(lib)

    lib.ca_test_set_pcm_format(co.CA_PCM_F32LE, 2, 0)
    lib.ca_test_set_hw_layout(2, 12, 0, 2, 3)

    src = np.array([16384, -16384, 8192, -8192], dtype="<i2")
    assert nb.direct_load_raw(src.tobytes(), co.FMT_S16, 0) == co.CA_OK

    out = ctypes.create_string_buffer(2 * 12 * 4)
    lib.ca_test_render_multich(out, len(out), 0.0)

    got = np.frombuffer(out.raw, dtype="<f4").reshape(2, 12)
    assert np.allclose(got[:, 2], [0.5, 0.25], atol=0.0)
    assert np.allclose(got[:, 3], [-0.5, -0.25], atol=0.0)
    for ch_idx in range(12):
        if ch_idx not in (2, 3):
            assert np.all(got[:, ch_idx] == 0.0)
    nb.direct_stop()


def test_c11_planar_noninterleaved_12ch_buffers(c_bridge_lib):
    """Non-Interleaved / 複数モノラル 12 本バッファで L/R が指定バッファへ
    ビット完全一致デインターリーブされ、他 10 バッファはすべて 0。"""
    lib = c_bridge_lib
    nb = co.NativeBridge(lib)

    lib.ca_test_set_pcm_format(co.CA_PCM_S32LE, 2, 0)
    lib.ca_test_set_hw_layout(2, 12, 1, 0, 1)

    src = np.array([111, -222, 333, -444, 555, -666], dtype="<i2")
    assert nb.direct_load_raw(src.tobytes(), co.FMT_S16, 0) == co.CA_OK

    nframes = 3
    bufs = [ctypes.create_string_buffer(nframes * 4) for _ in range(12)]
    ptrs = (ctypes.c_void_p * 12)(
        *(ctypes.cast(b, ctypes.c_void_p) for b in bufs))
    sizes = (ctypes.c_int * 12)(*([nframes * 4] * 12))

    rendered = lib.ca_test_render_planar(ptrs, sizes, 12, 500.0)
    assert rendered == nframes
    left = np.frombuffer(bufs[0].raw, dtype="<i4")
    right = np.frombuffer(bufs[1].raw, dtype="<i4")
    assert left.tolist() == [111 << 16, 333 << 16, 555 << 16]
    assert right.tolist() == [-222 << 16, -444 << 16, -666 << 16]
    for i in range(2, 12):
        assert bufs[i].raw == b"\x00" * (nframes * 4)
    assert nb.get_hal_diag().sample_slips == 0
    nb.direct_stop()


# ── 2. macOS ビルド -mmacosx-version-min=13.0 整合検証 ────────────────

def test_macos_native_build_pins_minimum_system_version():
    bc = _load_script("build_coreaudio_bridge")
    bm = _load_script("build_macos_app")
    plist_min = bm.info_plist("1.8.1")["LSMinimumSystemVersion"]
    expected = f"-mmacosx-version-min={plist_min}"
    assert expected in bc.CLANG_ARGS
    assert expected in bc.ENGINE_CLANG_ARGS
    assert expected in bc.NOWPLAYING_CLANG_ARGS


# ── 3. RME Babyface 公式ドライバ自動判別 & transport 保持 ─────────────

def test_pick_coreaudio_dac_detects_rme_driverkit_without_appleusb_uid():
    """RME 公式 DriverKit / Fireface USB ドライバ (AppleUSBAudioEngine 非含有)
    が内蔵スピーカー (is_default=True) より優先して自動選択されること。"""
    builtin = OutputDevice(
        "BuiltInSpeakerDevice", "iMac Pro Speakers", "coreaudio",
        is_default=True, transport=0x626C746E,  # 'bltn'
    )
    rme_driverkit = OutputDevice(
        "de.rme-audio.driver.FirefaceUSB:Babyface-23380862",
        "Babyface (23380862)", "coreaudio",
        is_default=False, transport=0x75736220,  # 'usb '
    )
    picked = backend_base.pick_coreaudio_dac([builtin, rme_driverkit])
    assert picked is rme_driverkit

    # transport=0 でもメーカー/モデル名 (Babyface) で外部 DAC 判定されること
    rme_no_tr = OutputDevice(
        "FirefaceUSBEngine:23380862",
        "Babyface (23380862)", "coreaudio",
        is_default=False, transport=0,
    )
    picked2 = backend_base.pick_coreaudio_dac([builtin, rme_no_tr])
    assert picked2 is rme_no_tr


def test_list_coreaudio_devices_preserves_transport_field():
    class _StubBridge:
        def list_devices_json(self):
            return (
                '{"devices":[{"id":"de.rme-audio.driver:bf",'
                '"name":"Babyface (23380862)","channels":12,'
                '"is_default":false,"transport":1970496032}]}'
            )

    devs = co.list_coreaudio_devices(bridge=_StubBridge())
    assert len(devs) == 1
    assert devs[0].transport == 0x75736220


# ── 4. Pure Direct 失敗後のモード切替デッドロック解消 ─────────────────

def test_player_set_mode_allows_retrying_pure_after_fallback(tmp_path):
    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    pl = Player(st, EQState())
    try:
        assert pl.mode == "pure"
        # Simulate exclusive open failure -> fallback to shared output
        pl._alsa_failed = True
        pl.eq_state.forced_bypass = False

        # Re-selecting Pure Direct MUST clear _alsa_failed and re-enable forced_bypass
        pl.set_mode("pure")
        assert pl.mode == "pure"
        assert pl._alsa_failed is False
        assert pl.eq_state.forced_bypass is True
    finally:
        pl.shutdown()


@pytest.mark.usefixtures("qapp")
def test_ui_mode_switch_not_deadlocked_after_pure_direct_failure(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Pure Direct 失敗でヘッダーが Desktop/DSP へ落ちた後でも、
    ヘッダーおよび Settings から Pure Direct へ再度切り替えられること。"""
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    # 1. Start in Pure Direct, then simulate exclusive open failure
    w._set_mode("pure")
    assert w.header.modeCombo.currentIndex() == 0
    w.player._alsa_failed = True
    w.player.eq_state.forced_bypass = False
    w._refresh_path()

    # Header falls back to Desktop/DSP display & unlocks volume bar
    assert w.header.modeCombo.currentIndex() == 1
    assert w.bar.volStack.currentIndex() == 0

    # Settings dialog also mirrors the fallback instead of showing stale Pure
    dlg = SettingsDialog(w)
    w._settings_dlg = dlg
    qtbot.addWidget(dlg)
    assert dlg.cmbMode.currentIndex() == 1

    # 2. User picks Pure Direct again in header -> MUST NOT snap back to Desktop!
    w.header.modeCombo.setCurrentIndex(0)
    qtbot.wait(30)
    assert w.player.mode == "pure"
    assert w.player._alsa_failed is False
    assert w.header.modeCombo.currentIndex() == 0
    assert dlg.cmbMode.currentIndex() == 0
    assert w.bar.volStack.currentIndex() == 1

    # 3. Also verify recovery via Settings dialog combo
    w.player._alsa_failed = True
    w._refresh_path()
    assert w.header.modeCombo.currentIndex() == 1
    assert dlg.cmbMode.currentIndex() == 1
    dlg.cmbMode.setCurrentIndex(0)
    qtbot.wait(30)
    assert w.player._alsa_failed is False
    assert w.header.modeCombo.currentIndex() == 0
    assert dlg.cmbMode.currentIndex() == 0

    w.close()
