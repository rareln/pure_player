"""Pure Player v1.5.0 極限ピュア・オーディオ化 総合自動テスト。

改善策 ①〜④ をすべて実測・実実行で検証する:
  1. C11 CoreAudio ブリッジ実コンパイル (gcc -Wall -Wextra -Werror) と
     Direct RAM-to-DAC ステートマシン（プリロール無音・0サンプル
     ギャップレス遷移・一時停止・瞬時シーク・停止後再利用）
  2. M2TECH hiFace Evo Two 等向け S24_4H / S24_4L (24-bit in 32-bit)
     ビットパーフェクト変換と DAC 優先選定
  3. 純整数 WAV (decode_raw_int) & FLAC オンメモリ整数展開
     (decode_lossless_int) の完全ビット一致
  4. DoP v1.1 (DSF LSB-first / DFF MSB-first → DSD64/128/256) エンコード
     と非 Pure Direct / Float32 時の安全インターロック
  5. Player 統合: Direct RAM 再生 (float64 decode 0回)・16↔24bit
     シームレス再利用・ダブルバッファギャップレス・GC 一時停止・FFT
     ゲート・先読み I/O 抑止
  6. UI 統合: Pure Silence タイマー停止＆復帰・Settings UI 新設全項目
"""
from __future__ import annotations

import ctypes
import gc
import shutil
import struct
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest

from pure_player.core import decoder, dsd_dop, riff_wav
from pure_player.core.backends import base as backend_base
from pure_player.core.backends import coreaudio_output as co
from pure_player.core.backends.base import OutputDevice
from pure_player.core.dsp_eq import EQState
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.player import Player
from pure_player.core.settings import Settings

BRIDGE_C = (
    Path(__file__).resolve().parents[1]
    / "src/pure_player/core/backends/native/coreaudio_bridge.c"
)


# ── ヘルパー: 合成 WAV / DSF / DFF ──────────────────────────────────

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


def _write_dsf(path: Path, ch_bytes: list[bytes], dsd_rate: int = 2822400,
               block_size: int = 4096, lsb_first: bool = True) -> None:
    ch = len(ch_bytes)
    nbytes = len(ch_bytes[0])
    sample_count = nbytes * 8
    nblocks = (nbytes + block_size - 1) // block_size
    payload = bytearray()
    for b in range(nblocks):
        s = b * block_size
        for c in range(ch):
            seg = ch_bytes[c][s : s + block_size]
            if len(seg) < block_size:
                seg += b"\x69" * (block_size - len(seg))
            payload += seg
    data_chunk = struct.pack("<4sQ", b"data", 12 + len(payload)) + payload
    fmt_chunk = struct.pack(
        "<4sQIIIIIIQII",
        b"fmt ", 52, 1, 0, 2 if ch == 2 else 1, ch,
        dsd_rate, 1 if lsb_first else 8, sample_count, block_size, 0,
    )
    total_size = 28 + len(fmt_chunk) + len(data_chunk)
    dsd_chunk = struct.pack("<4sQQQ", b"DSD ", 28, total_size, 0)
    path.write_bytes(dsd_chunk + fmt_chunk + data_chunk)


def _write_dff(path: Path, ch_bytes: list[bytes],
               dsd_rate: int = 5644800) -> None:
    ch = len(ch_bytes)
    n = len(ch_bytes[0])
    interleaved = bytearray()
    for i in range(n):
        for c in range(ch):
            interleaved.append(ch_bytes[c][i])
    fs = struct.pack(">4sQI", b"FS  ", 4, dsd_rate)
    chnl_body = struct.pack(">H", ch) + b"SLFTSRGT"[: ch * 4]
    chnl = struct.pack(">4sQ", b"CHNL", len(chnl_body)) + chnl_body
    cmpr = struct.pack(">4sQ4s", b"CMPR", 4, b"DSD ")
    prop_body = b"SND " + fs + chnl + cmpr
    prop = struct.pack(">4sQ", b"PROP", len(prop_body)) + prop_body
    dsd = struct.pack(">4sQ", b"DSD ", len(interleaved)) + interleaved
    body = b"DSD " + prop + dsd
    frm8 = struct.pack(">4sQ", b"FRM8", len(body)) + body
    path.write_bytes(frm8)


# ── 1. C11 CoreAudio ブリッジ実コンパイル＆ダイレクト再生検証 ────────

def test_c11_bridge_compiles_and_direct_gapless_works(tmp_path):
    """gcc -std=c11 -Wall -Wextra -Werror でビルドし、プリロール無音・
    Direct RAM 再生・0サンプルギャップレス・一時停止・シーク・停止を検証。"""
    cc = shutil.which("gcc") or shutil.which("clang")
    if not cc:
        pytest.skip("C コンパイラが見つかりません")
    so_path = tmp_path / "libca_test.so"
    res = subprocess.run(
        [cc, "-O2", "-std=c11", "-Wall", "-Wextra", "-Werror",
         "-shared", "-fPIC", "-o", str(so_path), str(BRIDGE_C)],
        capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, f"C compile failed:\n{res.stderr}"

    lib = ctypes.CDLL(str(so_path))
    nb = co.NativeBridge(lib)
    assert nb.supports_direct is True
    lib.ca_test_set_format.argtypes = [ctypes.c_int, ctypes.c_int]
    lib.ca_test_set_format.restype = None
    lib.ca_test_render.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.ca_test_render.restype = ctypes.c_int

    # フレーム = 8 bytes (stereo S32LE), クロック安定化プリロール = 32 bytes
    lib.ca_test_set_format(8, 32)
    t1 = bytes((i % 251) + 1 for i in range(64))
    t2 = bytes(((i * 7) % 251) + 1 for i in range(64))
    assert nb.direct_load(t1, 0) == co.CA_OK
    assert nb.direct_queue_next(t2) == co.CA_OK

    ext0 = nb.get_ext_status()
    assert ext0.direct_active is True
    assert ext0.direct_next_ready is True
    assert ext0.preroll_rem == 32

    # 1) プリロール 32B 無音 + t1 前半 32B を一括レンダリング
    out = ctypes.create_string_buffer(64)
    lib.ca_test_render(out, 64)
    assert out.raw[:32] == b"\x00" * 32
    assert out.raw[32:64] == t1[:32]

    # 2) 一時停止 → 完全無音 & カーソル不変
    nb.direct_set_pause(True)
    pbuf = ctypes.create_string_buffer(16)
    lib.ca_test_render(pbuf, 16)
    assert pbuf.raw == b"\x00" * 16
    assert nb.get_ext_status().direct_pos == 32
    nb.direct_set_pause(False)

    # 3) 残り t1 (32B) + t2 全量 (64B) + 末尾無音 (16B) → 0サンプルギャップレス!
    rest = ctypes.create_string_buffer(112)
    lib.ca_test_render(rest, 112)
    assert rest.raw[:32] == t1[32:64]
    assert rest.raw[32:96] == t2
    assert rest.raw[96:112] == b"\x00" * 16

    ext1 = nb.get_ext_status()
    assert ext1.direct_transitions == 1
    assert ext1.direct_finished is True
    assert ext1.direct_next_ready is False

    # 4) ロックフリー瞬時シーク（t2 のオフセット 16 へ）
    assert nb.direct_seek(16) == co.CA_OK
    sbuf = ctypes.create_string_buffer(24)
    lib.ca_test_render(sbuf, 24)
    assert sbuf.raw == t2[16:40]

    # 5) 停止・クリーン解放・再ロード可能
    nb.direct_stop()
    assert nb.get_ext_status().direct_active is False
    assert nb.direct_load(t1, 8) == co.CA_OK
    s2 = ctypes.create_string_buffer(16)
    lib.ca_test_render(s2, 16)
    assert s2.raw == t1[8:24]
    nb.direct_stop()


# ── 2. M2TECH hiFace Evo Two 対応: S24_4H / S24_4L & DAC 選定 ────────

def test_s24_in_s32_bitperfect_packing_high_and_low():
    """S24_4H (MSB詰め) / S24_4L (LSB符号拡張) の全エッジケース検証。"""
    s16_vals = [-32768, -256, -1, 0, 1, 256, 32767]
    s16_raw = np.array(s16_vals, dtype="<i2").tobytes()

    # S16 -> S24_4H: 32bit 上位詰め (<< 16)
    hi16 = co.pack_pcm_bitperfect(s16_raw, co.FMT_S16, co.FMT_S24_4H)
    assert np.frombuffer(hi16, dtype="<i4").tolist() == [
        v << 16 for v in s16_vals]

    # S16 -> S24_4L: 下位24bit内の上位16bit (<< 8, 符号拡張)
    lo16 = co.pack_pcm_bitperfect(s16_raw, co.FMT_S16, co.FMT_S24_4L)
    assert np.frombuffer(lo16, dtype="<i4").tolist() == [
        v << 8 for v in s16_vals]

    # S24_3LE -> S24_4H / S24_4L
    s24_vals = [-8388608, -65536, -1, 0, 1, 65535, 8388607]
    s24_raw = bytearray()
    for v in s24_vals:
        u = v & 0xFFFFFF
        s24_raw += bytes((u & 0xFF, (u >> 8) & 0xFF, (u >> 16) & 0xFF))
    s24_b = bytes(s24_raw)

    hi24 = co.pack_pcm_bitperfect(s24_b, co.FMT_S24, co.FMT_S24_4H)
    assert np.frombuffer(hi24, dtype="<i4").tolist() == [
        v << 8 for v in s24_vals]

    lo24 = co.pack_pcm_bitperfect(s24_b, co.FMT_S24, co.FMT_S24_4L)
    assert np.frombuffer(lo24, dtype="<i4").tolist() == s24_vals

    # 32-bit ソースを 24-bit コンテナへ縮小するのは拒否
    s32_b = np.array([1, 2], dtype="<i4").tobytes()
    with pytest.raises(ValueError):
        co.pack_pcm_bitperfect(s32_b, co.FMT_S32, co.FMT_S24_4L)


def test_m2tech_hiface_evo_two_dac_recognition():
    devs = [
        OutputDevice("BuiltInSpeaker", "Mac Studio Speakers",
                     "coreaudio", is_default=True),
        OutputDevice("AppleUSBAudioEngine:M2TECH:hiFace Evo Two:001",
                     "M2TECH hiFace Evo Two", "coreaudio"),
    ]
    picked = backend_base.pick_coreaudio_dac(devs)
    assert picked is not None
    assert "M2TECH" in picked.name


# ── 3. 純整数 WAV & FLAC オンメモリ整数展開 ─────────────────────────

def test_decode_raw_int_wav_and_cue_slice(tmp_path):
    """16/24-bit WAV が float64 変換ゼロで生バイト一致し、CUE スライスも正確。"""
    s16 = np.array([0, 1, -1, 32767, -32768, 1234, -4321, 777],
                   dtype="<i2").tobytes()
    p16 = tmp_path / "t16.wav"
    _write_pcm_wav(p16, s16, 44100, 16, 2)
    raw = riff_wav.decode_raw_int(str(p16))
    assert raw is not None
    assert raw.src_format == "S16LE" and raw.frames == 4
    assert raw.data == s16
    sub = raw.slice_frames(1, 3)
    assert sub.frames == 2 and sub.data == s16[4:12]

    # 24-bit PCM WAV
    u24 = bytes([1, 2, 3, 4, 5, 6, 0xFF, 0xFF, 0x7F, 0x00, 0x00, 0x80])
    p24 = tmp_path / "t24.wav"
    _write_pcm_wav(p24, u24, 96000, 24, 2)
    raw24 = riff_wav.decode_raw_int(str(p24))
    assert raw24 is not None
    assert raw24.src_format == "S24_3LE" and raw24.frames == 2
    assert raw24.data == u24


def test_decode_lossless_int_flac_bit_exact(tmp_path):
    """実 FLAC を ffmpeg 一括整数デコードして元 WAV と 1ビットも狂わないことを検証。"""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg がありません")
    rng = np.random.default_rng(42)
    pcm = rng.integers(-32768, 32767, size=(2048, 2), dtype="<i2").tobytes()
    wav_p = tmp_path / "src.wav"
    flac_p = tmp_path / "src.flac"
    _write_pcm_wav(wav_p, pcm, 44100, 16, 2)
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(wav_p), str(flac_p)],
        capture_output=True, check=False)
    assert r.returncode == 0
    fmt = FormatInfo(kind="flac", rate=44100, bits=16, channels=2,
                     duration=2048 / 44100)
    raw = decoder.decode_lossless_int(str(flac_p), fmt)
    assert raw is not None
    assert raw.src_format == "S16LE"
    assert raw.frames == 2048
    assert raw.data == pcm


# ── 4. DoP v1.1 (DSF / DFF ネイティブパーサ＆エンコーダ) ────────────

def test_dop_v11_dsf_lsb_first_and_dsd256_rates(tmp_path):
    """DSF (LSB-first) -> DoP v1.1 のビット反転・0x05/0xFA マーカー・705.6kHz 検証。"""
    # LSB-first 0x01 (=00000001) -> MSB-first 0x80 (=10000000)
    # LSB-first 0x03 (=00000011) -> MSB-first 0xC0 (=11000000)
    ch_l = bytes([0x01, 0x03, 0xF0, 0x0F])  # 2 DoP frames
    ch_r = bytes([0x80, 0x40, 0xAA, 0x55])
    dsf_p = tmp_path / "test_dsd256.dsf"
    _write_dsf(dsf_p, [ch_l, ch_r], dsd_rate=11289600,
               block_size=4096, lsb_first=True)

    raw = dsd_dop.encode_dop_file(str(dsf_p), dst_format="S32LE")
    assert raw is not None
    assert raw.is_dop is True
    assert raw.rate == 705600           # DSD256 -> 705.6 kHz
    assert raw.channels == 2 and raw.frames == 2

    # S32LE layout: [0x00, b_lo, b_hi, marker]
    u = np.frombuffer(raw.data, dtype=np.uint8).reshape(2, 2, 4)
    # Frame 0 (even): marker = 0x05, L: rev(0x01)=0x80, rev(0x03)=0xC0
    assert list(u[0, 0]) == [0x00, 0xC0, 0x80, 0x05]
    assert list(u[0, 1]) == [0x00, 0x02, 0x01, 0x05]
    # Frame 1 (odd): marker = 0xFA, L: rev(0xF0)=0x0F, rev(0x0F)=0xF0
    assert list(u[1, 0]) == [0x00, 0xF0, 0x0F, 0xFA]
    assert list(u[1, 1]) == [0x00, 0xAA, 0x55, 0xFA]

    # S24_4L (M2TECH LSB-aligned) でも下位 3 バイトが厳密一致 + 上位符号拡張
    raw_lo = dsd_dop.encode_dop_file(str(dsf_p), dst_format="S24_4L")
    assert raw_lo is not None
    ul = np.frombuffer(raw_lo.data, dtype=np.uint8).reshape(2, 2, 4)
    assert list(ul[0, 0]) == [0xC0, 0x80, 0x05, 0x00]
    assert list(ul[1, 0]) == [0xF0, 0x0F, 0xFA, 0xFF]


def test_dop_v11_dff_msb_first(tmp_path):
    """DFF (DSDIFF, MSB-first) -> DoP v1.1 (DSD128 -> 352.8 kHz) 検証。"""
    ch_l = bytes([0x12, 0x34, 0x56, 0x78])
    ch_r = bytes([0x9A, 0xBC, 0xDE, 0xF0])
    dff_p = tmp_path / "test_dsd128.dff"
    _write_dff(dff_p, [ch_l, ch_r], dsd_rate=5644800)

    raw = dsd_dop.encode_dop_file(str(dff_p), dst_format="S24_3LE")
    assert raw is not None
    assert raw.rate == 352800
    assert raw.frames == 2
    u = np.frombuffer(raw.data, dtype=np.uint8).reshape(2, 2, 3)
    assert list(u[0, 0]) == [0x34, 0x12, 0x05]
    assert list(u[0, 1]) == [0xBC, 0x9A, 0x05]
    assert list(u[1, 0]) == [0x78, 0x56, 0xFA]
    assert list(u[1, 1]) == [0xF0, 0xDE, 0xFA]


# ── 5. Player 統合: Direct RAM・16↔24bit 再利用・GC・FFT・DoP安全 ───

class _DirectSimBridge:
    """Direct RAM-to-DAC (v1.5.0) を模擬するテスト用ブリッジ。"""

    supports_direct = True

    def __init__(self, fmt=co.FMT_S32, integer=True, hog=True):
        self.fmt = fmt
        self.integer = integer
        self.hog = hog
        self.open_calls: list[tuple] = []
        self.io_frames_args: list[int] = []
        self.settle_args: list[int] = []
        self.loaded: list[bytes] = []
        self.queued: list[bytes] = []
        self.close_calls = 0
        self.transitions = 0
        self._active = False
        self._finished = False
        self._next_ready = False
        self._pos = 0
        self._len = 0
        self._rate = 44100
        self._ch = 2

    def list_devices_json(self):
        return (
            '{"devices":[{"id":"AppleUSBAudioEngine:RME:ADI-2/4:1",'
            '"name":"RME ADI-2/4 Pro SE (53081363)","device_id":1,'
            '"channels":2,"rates":[44100,176400,705600,768000],'
            '"is_default":true,"transport":0}]}'
        )

    def set_io_buffer_frames(self, frames):
        self.io_frames_args.append(frames)

    def set_rate_settle_ms(self, ms):
        self.settle_args.append(ms)

    def open(self, uid, rate, channels, bits, buffer_ms):
        self.open_calls.append((uid, rate, channels, bits, buffer_ms))
        self._rate = rate
        self._ch = channels
        return co.CA_OK

    def get_status(self):
        return co.CaStatus(
            sample_format=self.fmt,
            bits_per_channel=co._FMT_BITS[self.fmt],
            bytes_per_frame=self._ch * co._FMT_SIZE[self.fmt],
            channels=self._ch,
            nominal_rate=self._rate,
            is_integer_mode=self.integer,
            is_hog_mode=self.hog,
        )

    def direct_load(self, data, start_byte=0):
        b = bytes(data)
        self.loaded.append(b)
        self._active = True
        self._finished = False
        self._pos = start_byte
        self._len = len(b)
        self._polls = 0
        return co.CA_OK

    def direct_queue_next(self, data):
        b = bytes(data)
        self.queued.append(b)
        self._next_ready = True
        return co.CA_OK

    def direct_clear_next(self):
        self._next_ready = False

    def direct_set_pause(self, paused):
        pass

    def direct_seek(self, byte_offset):
        self._pos = byte_offset
        return co.CA_OK

    def direct_stop(self):
        self._active = False
        self._next_ready = False

    def get_ext_status(self):
        # 初回 (st0 基準読み取り) は 0 のまま、次ポーリングで進行→遷移/完了
        if self._active and not self._finished:
            self._polls = getattr(self, "_polls", 0) + 1
            if self._polls == 2:
                self._pos = self._len // 2
            elif self._polls >= 3:
                if self._next_ready:
                    self._next_ready = False
                    self.transitions += 1
                    self._pos = 0
                    self._polls = 1
                else:
                    self._pos = self._len
                    self._finished = True
        return co.CaExtStatus(
            io_buffer_frames=4096,
            direct_active=self._active,
            direct_finished=self._finished,
            direct_next_ready=self._next_ready,
            direct_mlocked=True,
            direct_transitions=self.transitions,
            direct_pos=self._pos,
            direct_len=self._len,
        )

    def write(self, data):
        return len(data)

    def drain(self, timeout_ms):
        return co.CA_OK

    def flush(self):
        pass

    def close(self):
        self.close_calls += 1
        self._active = False

    def last_error(self):
        return ""


def test_player_direct_ram_zero_float_and_16_to_24_reuse(
        tmp_path, monkeypatch, qapp):
    """macOS Pure Direct:
    - 16-bit WAV -> 24-bit WAV (同44.1kHz) で ca_open は 1回だけ
    - riff_wav.decode (float64) は 0回（完全純整数パス）
    - 2曲目は C層ギャップレス次曲スロットへ装填
    - 再生中 GC 停止 → 終了後 GC 確実復帰
    """
    p16 = tmp_path / "t16.wav"
    p24 = tmp_path / "t24.wav"
    s16 = np.array([100, -100] * 2048, dtype="<i2").tobytes()
    s24 = bytes([1, 2, 3, 4, 5, 6] * 2048)
    _write_pcm_wav(p16, s16, 44100, 16, 2)
    _write_pcm_wav(p24, s24, 44100, 24, 2)

    sim = _DirectSimBridge(fmt=co.FMT_S32, integer=True, hog=True)
    dev = OutputDevice("AppleUSBAudioEngine:RME:ADI-2/4:1",
                       "RME ADI-2/4 Pro SE (53081363)", "coreaudio", True)
    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", [dev]))
    monkeypatch.setattr(co, "load_bridge", lambda: sim)
    monkeypatch.setattr(co, "is_bridge_available", lambda: True)

    float_decode_calls = []
    orig_decode = riff_wav.decode

    def spy_decode(*a, **kw):
        float_decode_calls.append(a)
        return orig_decode(*a, **kw)

    monkeypatch.setattr(riff_wav, "decode", spy_decode)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("ca_io_buffer_frames", 4096)
    st.set("ca_rate_settle_ms", 200)
    st.set("opt_gc_pause", True)
    st.set("preload_policy", "before_play")

    pl = Player(st, EQState())
    pl.spectrum_enabled = False
    r1 = TrackRef(track_id=1, title="T16", file_path=str(p16),
                  duration=2048 / 44100,
                  fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2))
    r2 = TrackRef(track_id=2, title="T24", file_path=str(p24),
                  duration=2048 / 44100,
                  fmt=FormatInfo(kind="wav", rate=44100, bits=24, channels=2))

    gc_states_during_play = []
    orig_ext = sim.get_ext_status

    def spy_ext():
        gc_states_during_play.append(gc.isenabled())
        return orig_ext()

    sim.get_ext_status = spy_ext

    pl.set_queue([r1, r2], 0)
    pl.play()

    deadline = time.monotonic() + 5.0
    while pl.is_running() and time.monotonic() < deadline:
        time.sleep(0.05)
    pl.shutdown()

    # 1) float64 デコードは一切呼ばれていない
    assert float_decode_calls == []
    # 2) 16bit -> 24bit (同 44.1kHz) は同一 S32LE ストリーム再利用 → open 1回のみ
    assert len(sim.open_calls) == 1
    assert sim.io_frames_args == [4096]
    assert sim.settle_args == [200]
    # 3) 1曲目は direct_load、2曲目はギャップレス queue_next
    assert len(sim.loaded) == 1
    assert len(sim.queued) == 1
    assert sim.transitions == 1
    # 4) 再生中は GC 無効化され、終了後に必ず有効へ復帰している
    assert any(g is False for g in gc_states_during_play)
    assert gc.isenabled() is True


def test_dop_safety_interlock_rejects_float32_fallback(
        tmp_path, monkeypatch, qapp):
    """Float32 フォールバック時は DoP 送出を拒否して安全に PCM へ落ちる。"""
    dsf_p = tmp_path / "safe.dsf"
    _write_dsf(dsf_p, [b"\x69" * 64, b"\x69" * 64], dsd_rate=2822400)

    sim_f32 = _DirectSimBridge(fmt=co.FMT_F32, integer=False, hog=True)
    dev = OutputDevice("AppleUSBAudioEngine:RME:ADI-2/4:1",
                       "RME ADI-2/4 Pro SE (53081363)", "coreaudio", True)
    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", [dev]))
    monkeypatch.setattr(co, "load_bridge", lambda: sim_f32)
    monkeypatch.setattr(co, "is_bridge_available", lambda: True)

    st = Settings(str(tmp_path / "s.json"))
    st.set("output_mode", "pure")
    st.set("dsd_mode", "dop")
    pl = Player(st, EQState())
    item = TrackRef(
        track_id=1, title="DSD", file_path=str(dsf_p),
        fmt=FormatInfo(kind="dsf", dsd_rate=2822400, bits=1, channels=2))
    assert pl._try_play_dop(item) is False
    assert sim_f32.loaded == []
    pl.shutdown()


def test_dop_v11_direct_ram_playback_dsd256_on_integer_dac(
        tmp_path, monkeypatch, qapp):
    """Integer S32LE DAC で DSD256 DSF が 705.6kHz DoP として Direct RAM 送出。"""
    dsf_p = tmp_path / "hi.dsf"
    _write_dsf(dsf_p, [bytes([0x01, 0x03, 0xF0, 0x0F]),
                       bytes([0x80, 0x40, 0xAA, 0x55])],
               dsd_rate=11289600, lsb_first=True)

    sim = _DirectSimBridge(fmt=co.FMT_S32, integer=True, hog=True)
    dev = OutputDevice("AppleUSBAudioEngine:RME:ADI-2/4:1",
                       "RME ADI-2/4 Pro SE (53081363)", "coreaudio", True)
    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", [dev]))
    monkeypatch.setattr(co, "load_bridge", lambda: sim)
    monkeypatch.setattr(co, "is_bridge_available", lambda: True)

    st = Settings(str(tmp_path / "s2.json"))
    st.set("output_mode", "pure")
    st.set("dsd_mode", "dop")
    pl = Player(st, EQState())
    item = TrackRef(
        track_id=1, title="DSD256", file_path=str(dsf_p),
        fmt=FormatInfo(kind="dsf", dsd_rate=11289600, bits=1, channels=2))
    assert pl._try_play_dop(item) is True
    assert sim.open_calls[0][1] == 705600
    assert len(sim.loaded) == 1
    assert pl.backend.dop_active is True
    assert "DoP (DSD256)/705.6kHz" in pl.backend.path_parts()[1]
    pl.shutdown()


def test_flac_on_memory_direct_ram_without_live_ffstream(
        tmp_path, monkeypatch, qapp):
    """Pure Direct で FLAC が FFStream を使わずオンメモリ整数 Direct RAM 再生。"""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg がありません")
    pcm = np.array([500, -500] * 1024, dtype="<i2").tobytes()
    wav_p = tmp_path / "f.wav"
    flac_p = tmp_path / "f.flac"
    _write_pcm_wav(wav_p, pcm, 44100, 16, 2)
    assert subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(wav_p), str(flac_p)],
        capture_output=True, check=False).returncode == 0

    sim = _DirectSimBridge(fmt=co.FMT_S32, integer=True, hog=True)
    dev = OutputDevice("AppleUSBAudioEngine:RME:ADI-2/4:1",
                       "RME ADI-2/4 Pro SE (53081363)", "coreaudio", True)
    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", [dev]))
    monkeypatch.setattr(co, "load_bridge", lambda: sim)
    monkeypatch.setattr(co, "is_bridge_available", lambda: True)

    def forbid_ffstream(*a, **kw):
        raise AssertionError("FLAC Pure Direct must not spawn live FFStream")

    monkeypatch.setattr(decoder, "FFStream", forbid_ffstream)

    st = Settings(str(tmp_path / "s3.json"))
    st.set("output_mode", "pure")
    pl = Player(st, EQState())
    item = TrackRef(
        track_id=1, title="FLAC", file_path=str(flac_p),
        duration=1024 / 44100,
        fmt=FormatInfo(kind="flac", rate=44100, bits=16, channels=2))
    pl.set_queue([item], 0)
    pl.play()
    deadline = time.monotonic() + 5.0
    while pl.is_running() and time.monotonic() < deadline:
        time.sleep(0.05)
    pl.shutdown()
    assert len(sim.loaded) == 1
    expected = co.pack_pcm_bitperfect(pcm, co.FMT_S16, co.FMT_S32)
    assert sim.loaded[0] == expected


def test_spectrum_gate_skips_fft_when_disabled(tmp_path, qapp):
    """spectrum_enabled=False なら _spectrum_tap は一切更新しない。"""
    st = Settings(str(tmp_path / "s.json"))
    pl = Player(st, EQState())
    pl.spectrum_enabled = False
    before = list(pl.spectrum())
    pl._spectrum_tap(np.ones((4096, 2), dtype=np.float64) * 0.5, 44100)
    assert pl.spectrum() == before
    pl.shutdown()


# ── 6. UI 統合: Pure Silence タイマー停止＆Settings UI 全項目 ────────

@pytest.mark.usefixtures("qapp")
def test_pure_silence_stops_timers_and_spectrum_and_restores(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Pure Direct 再生中に FFT / スペクトラム / 全不要タイマーが止まり、
    停止時に復帰することを検証。"""
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)

    # 非 Capture / 非 CD ページではページ専用タイマーが起動していない
    assert not w._cap_timer.isActive()
    assert not w._cd_cache_timer.isActive()
    # 非 Cover View では FFT 無効
    assert w.player.spectrum_enabled is False

    # Cover View へ移動（Desktop モード）→ FFT 有効
    w.show_view("cover")
    assert w.player.spectrum_enabled is True
    assert w.direct.spectrum._silenced is False

    # Pure Direct + 再生中 → Pure Silence 発動!
    w.player.mode = "pure"
    w.player.pure_silence_mode = True
    w._on_state("playing")
    assert w.player.spectrum_enabled is False
    assert w.direct.spectrum._silenced is True
    assert not w.direct.spectrum._timer.isActive()
    assert not w._timer.isActive()
    assert not w._ram_timer.isActive()
    assert not w._cap_timer.isActive()
    assert not w._cd_timer.isActive()
    assert not w._cd_cache_timer.isActive()

    # 停止 → 正常復帰
    w._on_state("stopped")
    assert w.direct.spectrum._silenced is False
    assert w.player.spectrum_enabled is True
    assert w._timer.isActive()
    assert w._ram_timer.isActive()


@pytest.mark.usefixtures("qapp")
def test_settings_dialog_v150_audiophile_controls(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Settings ▸ Audio Output & SysOptimizer の新設全コントロールを操作し
    永続化・列揃えを検証。"""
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

    # 表示中の全コンボの X 座標が 1 本の縦線に揃う（Linux では CoreAudio 2行は非表示）
    xs = []
    for name in ("cfgOutputMode", "cfgPriorityDac", "cfgPureBuffer",
                 "cfgAudioCacheMb", "cfgCaIoFrames", "cfgRateSettleMs",
                 "cfgPreloadPolicy", "cfgDsdMode"):
        c = d.findChild(QComboBox, name)
        assert c is not None, name
        if c.isVisible():
            xs.append(c.mapTo(d, QPoint(0, 0)).x())
    assert len(xs) >= 6
    assert max(xs) - min(xs) <= 1, xs

    # 16 GB RAM 上限選択が設定とプレイヤーへ反映されること
    cram = d.findChild(QComboBox, "cfgAudioCacheMb")
    assert cram.findData(16384) >= 0
    cram.setCurrentIndex(cram.findData(16384))
    assert w.settings.get("audio_cache_mb") == 16384
    assert w.player._image_cache.max == 16384 << 20
    assert w.player._raw_cache.max == 16384 << 20

    # 各設定の反映と永続化
    cio = d.findChild(QComboBox, "cfgCaIoFrames")
    cio.setCurrentIndex(cio.findData(2048))
    assert w.settings.get("ca_io_buffer_frames") == 2048

    crs = d.findChild(QComboBox, "cfgRateSettleMs")
    crs.setCurrentIndex(crs.findData(500))
    assert w.settings.get("ca_rate_settle_ms") == 500

    cpl = d.findChild(QComboBox, "cfgPreloadPolicy")
    cpl.setCurrentIndex(cpl.findData("background"))
    assert w.settings.get("preload_policy") == "background"
    assert w.player.preload_policy == "background"

    chk_sil = d.findChild(QCheckBox, "cfgPureSilence")
    assert chk_sil is not None and chk_sil.isChecked()
    chk_sil.setChecked(False)
    assert w.settings.get("pure_silence_mode") is False
    assert w.player.pure_silence_mode is False

    cdsd = d.findChild(QComboBox, "cfgDsdMode")
    cdsd.setCurrentIndex(cdsd.findData("dop"))
    assert w.settings.get("dsd_mode") == "dop"

    # SysOptimizer タブの GC 一時停止スイッチ
    d.tabs.setCurrentIndex(3)
    chk_gc = d.findChild(QCheckBox, "cfgOptGcPause")
    assert chk_gc is not None and chk_gc.isChecked()
    chk_gc.setChecked(False)
    assert w.settings.get("opt_gc_pause") is False
    assert w.player.opt_gc_pause is False
    d.close()
    assert not d._cache_timer.isActive()
    # 再オープン時に RAM 監視タイマーが自動再開されること
    d.show()
    assert d._cache_timer.isActive()
    d.close()


def test_dop_precheck_skips_unsupported_rate_on_192k_ddc(
        tmp_path, monkeypatch, qapp):
    """M2TECH hiFace Evo Two (最大 192kHz) へ DSD128 (DoP 352.8kHz) を
    送る際、ca_open でデバイスを汚す前に DoP を安全スキップすること。"""
    dsf_p = tmp_path / "dsd128.dsf"
    _write_dsf(dsf_p, [b"\x69" * 64, b"\x69" * 64], dsd_rate=5644800)

    class _Ddc192Bridge(_DirectSimBridge):
        def list_devices_json(self):
            return (
                '{"devices":[{"id":"AppleUSBAudioEngine:M2TECH:EvoTwo:1",'
                '"name":"HiFace Evo Two","device_id":2,"channels":2,'
                '"rates":[44100,48000,88200,96000,176400,192000],'
                '"is_default":true,"transport":0}]}'
            )

    sim = _Ddc192Bridge(fmt=co.FMT_S24_4L, integer=True, hog=True)
    dev = OutputDevice("AppleUSBAudioEngine:M2TECH:EvoTwo:1",
                       "HiFace Evo Two", "coreaudio", True)
    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("HiFace Evo Two", [dev]))
    monkeypatch.setattr(co, "load_bridge", lambda: sim)
    monkeypatch.setattr(co, "is_bridge_available", lambda: True)

    st = Settings(str(tmp_path / "s_ddc.json"))
    st.set("output_mode", "pure")
    st.set("dsd_mode", "dop")
    pl = Player(st, EQState())
    item = TrackRef(
        track_id=1, title="DSD128", file_path=str(dsf_p),
        fmt=FormatInfo(kind="dsf", dsd_rate=5644800, bits=1, channels=2))
    assert pl._try_play_dop(item) is False
    assert sim.open_calls == []         # 非対応レートで ca_open を叩かない
    pl.shutdown()


def test_shared_ram_cache_budget_never_exceeds_cap(tmp_path, qapp):
    """_image_cache + _raw_cache の合計が audio_cache_mb 上限を超えない。"""
    st = Settings(str(tmp_path / "s_ram.json"))
    st.set("audio_cache_mb", 128)
    pl = Player(st, EQState())
    cap = pl._image_cache.max
    # 80 MiB を float64 キャッシュに投入
    big_f64 = np.zeros((10 << 20, 1), dtype=np.float64)  # 80 MiB
    pl._image_cache.put("a.wav", big_f64, mlock=False)
    # 80 MiB を RawPcm キャッシュに投入 → 合計が cap (128 MiB) 以下に自動調整
    big_raw = riff_wav.RawPcm(
        data=b"\x00" * (80 << 20), src_format="S32LE",
        rate=44100, bits=32, channels=2, frames=10 << 20)
    pl._raw_cache.put("raw:b.wav", big_raw)
    pl._enforce_cache_budget(prefer_raw=True)
    assert pl.cache_status()["usage"] <= cap
    pl.shutdown()


def test_ffprobe_normalizes_dsf_rate_and_build_cmd_out_rate(tmp_path):
    """DSF の ffprobe が 1-bit dsd_rate (2822400) を返し、build_cmd が
    -ar を正しく付与すること。"""
    dsf_p = tmp_path / "p.dsf"
    _write_dsf(dsf_p, [b"\x69" * 4096, b"\x69" * 4096], dsd_rate=2822400)
    if shutil.which("ffprobe"):
        info = decoder.ffprobe(str(dsf_p))
        assert info.is_dsd is True
        assert info.dsd_rate == 2822400
    cmd = decoder.build_cmd(str(dsf_p), out_rate=176400)
    idx = cmd.index("-ar")
    assert cmd[idx + 1] == "176400"
