"""Phase 2A-1: CoreAudio 出力バックエンド単体テスト（Linux ホストで実行）。

実物の libcoreaudio_bridge.dylib は macOS にしか存在しないため、
NativeBridge と同一メソッド表面のモックブリッジを注入して検証する
（docs/ai/TASK.md §5）。

- .dylib 未存在時の安全な import / is_bridge_available()==False / []
- open() の Hog Mode / Integer Mode / レート切替パラメータ伝達
- close() の冪等性と、例外発生時の確実なブリッジ解放
- pack_pcm_bitperfect() の全パターン（ビット一致・ゼロコピー）
- リング満杯時のバックプレッシャ再試行と close() での中断応答性
- out_text() / path_parts() の表示フォーマット
"""
from __future__ import annotations

import threading
import time

import numpy as np
import pytest

from pure_player.core.backends import coreaudio_output as co
from pure_player.core.backends.base import OutputDevice

DEV = OutputDevice("builtin-out-uid", "Mac Speakers", "coreaudio")

S16 = co.FMT_S16
S24 = co.FMT_S24
S32 = co.FMT_S32
F32 = co.FMT_F32


def make_status(fmt=co.FMT_S32, bits=32, ch=2, rate=96000,
                integer=True, hog=True):
    return co.CaStatus(
        sample_format=fmt, bits_per_channel=bits,
        bytes_per_frame=ch * co._FMT_SIZE[fmt], channels=ch,
        nominal_rate=rate, is_integer_mode=integer,
        is_hog_mode=hog)


class MockBridge:
    """C ブリッジのダックタイプ代替（NativeBridge と同一の
    8 メソッド）。

    - accept_plan: write ごとに受理するバイト数を順に返す
      （使い切れば全量受理）。
    - blocked=True: 常に 0（=リング満杯）を返し続ける。
    """

    def __init__(self, status=None, devices_json="",
                 open_rc=co.CA_OK, accept_plan=None,
                 blocked=False, last_err=""):
        self.status = status if status is not None else make_status()
        self.devices_json = devices_json
        self.open_rc = open_rc
        self.accept_plan = list(accept_plan or [])
        self.blocked = blocked
        self.last_err = last_err
        self.open_args: list[tuple] = []
        self.written: list[bytes] = []
        self.write_calls = 0
        self.close_calls = 0
        self.flush_calls = 0
        self.drain_args: list[int] = []

    def list_devices_json(self):
        return self.devices_json

    def open(self, uid, rate, channels, bits, buffer_ms):
        self.open_args.append(
            (uid, rate, channels, bits, buffer_ms))
        if self.open_rc != co.CA_OK:
            return self.open_rc
        return co.CA_OK

    def write(self, data):
        self.write_calls += 1
        if self.blocked:
            return 0
        if self.accept_plan:
            take = self.accept_plan.pop(0)
        else:
            take = len(data)
        if take < 0:
            return take
        self.written.append(bytes(data)[:take])
        return take

    def drain(self, timeout_ms):
        self.drain_args.append(timeout_ms)
        return co.CA_OK

    def flush(self):
        self.flush_calls += 1

    def close(self):
        self.close_calls += 1

    def get_status(self):
        return self.status

    def last_error(self):
        return self.last_err


def opened_backend(mock=None, **kwargs):
    """モックブリッジを注入し、open() まで完了した backend。"""
    mock = mock if mock is not None else MockBridge()
    out = co.CoreAudioOutput(DEV, bridge=mock, **kwargs)
    assert out.open(96000, 2) is True
    return out, mock


# ── .dylib 未存在時の安全性 ─────────────────────────────────────────

def test_import_and_query_without_dylib():
    if co.bridge_path().exists():
        pytest.skip("このマシンにはビルズミ済み dylib がある")
    assert co.load_bridge() is None
    assert co.is_bridge_available() is False
    assert co.list_coreaudio_devices() == []


def test_open_without_bridge_fails_safely():
    if co.load_bridge() is not None:
        pytest.skip("このマシンにはブリッジが存在する")
    out = co.CoreAudioOutput(DEV)
    assert out.open(44100, 2) is False
    assert "build_coreaudio_bridge" in out.last_error
    assert out.is_open is False
    out.close()                      # 例外を出してはいけない


# ── デバイス列挙（モックブリッジ経由） ────────────────────────────

def test_list_devices_parses_bridge_json():
    js = (
        '{"devices":['
        '{"id":"uid-a","name":"RME ADI-2/4 Pro SE",'
        '"device_id":7,"channels":8,"rates":[44100,192000],'
        '"is_default":true,"transport":1684369512},'
        '{"id":"","name":"uid無視のデバイス"}]}')
    devs = co.list_coreaudio_devices(
        bridge=MockBridge(devices_json=js))
    assert [d.id for d in devs] == ["uid-a"]      # 無UIDは除外
    assert devs[0].kind == "coreaudio"
    assert "RME" in devs[0].name


def test_list_devices_bad_json_is_safe():
    assert co.list_coreaudio_devices(
        bridge=MockBridge(devices_json="{broken")) == []
    assert co.list_coreaudio_devices(
        bridge=MockBridge(devices_json="")) == []


# ── open()/close() のライフサイクル ───────────────────────────────

def test_open_passes_hog_rate_and_format_params():
    status = make_status(fmt=co.FMT_S32, bits=32, rate=88200,
                         integer=True, hog=True)
    mock = MockBridge(status=status)
    out = co.CoreAudioOutput(DEV, src_bits=24, buffer_ms=120,
                             bridge=mock)
    assert out.open(88200, 2) is True
    # UID / 実レート / ch / ソースビット / リング目標がそのまま伝達
    assert mock.open_args == [("builtin-out-uid", 88200, 2, 24,
                               120)]
    # ブリッジが実際に交渉した状態へ追従（レート追従の実装確認）
    assert out.out_rate == 88200
    assert out.out_format == co.FMT_S32
    assert out.integer_mode and out.hog_mode
    assert out.is_open is True
    assert out.device_name == "Mac Speakers"
    assert out.bit_perfect is True


def test_set_source_bits_and_buffer_clamp():
    mock = MockBridge()
    out = co.CoreAudioOutput(DEV, src_bits=16, buffer_ms=99999,
                             bridge=mock)
    assert out.buffer_ms == 4000           # C 側 clamp をミラー
    out.set_source_bits(32)
    assert out.open(96000, 2) is True
    assert mock.open_args[-1] == (
        "builtin-out-uid", 96000, 2, 32, 4000)


def test_open_refused_leaves_clean_state():
    mock = MockBridge(open_rc=co.CA_ERR_HOG,
                      last_err="hog mode refused")
    out = co.CoreAudioOutput(DEV, bridge=mock)
    assert out.open(44100, 2) is False
    assert out.is_open is False
    assert "hog mode refused" in out.last_error
    assert "-3" in out.last_error
    # 実測契約: C の ca_open は失敗経路で self-cleanup 済み →
    # Python 側で二重 close を呼ばない
    out.close()
    assert mock.close_calls == 0


def test_close_is_idempotent():
    out, mock = opened_backend()
    out.close()
    out.close()
    assert mock.close_calls == 1
    assert out.is_open is False
    # close 後の全操作は安全な no-op
    out.write(np.zeros((100, 2)))
    out.drain()
    out.flush()
    out.pause()
    out.resume()
    assert mock.write_calls == 0
    assert mock.drain_args == []
    assert mock.flush_calls == 0


def test_reopen_after_close():
    out, mock = opened_backend()
    out.close()
    assert out.open(96000, 2) is True      # 再 open 可能
    assert len(mock.open_args) == 2
    assert out.is_open is True
    out.close()
    assert mock.close_calls == 2


def test_exception_paths_release_bridge():
    class BoomStatus(MockBridge):
        def get_status(self):
            raise RuntimeError("status read failed")

    mock = BoomStatus()
    out = co.CoreAudioOutput(DEV, bridge=mock)
    assert out.open(96000, 2) is False
    assert "status read failed" in out.last_error
    assert mock.close_calls == 1           # 半分開けたら必ず閉じる
    assert out.is_open is False

    class BoomOpen(MockBridge):
        def open(self, uid, rate, channels, bits,
                 buffer_ms):
            raise RuntimeError("open exploded")

    mock2 = BoomOpen()
    out2 = co.CoreAudioOutput(DEV, bridge=mock2)
    assert out2.open(44100, 2) is False
    assert mock2.close_calls == 1          # 例外時も確実な解放
    assert out2.is_open is False
    out2.close()


def test_pause_resume_keep_stream_open():
    out, _mock = opened_backend()
    out.pause()
    assert out.is_open is True
    assert out._paused is True
    out.resume()
    assert out._paused is False
    out.close()
    out.pause()                            # close 後は安全 no-op
    out.resume()


# ── pack_pcm_bitperfect(): 全パターンのビット一致 ────────────────

def _s16(vals):
    return np.array(vals, dtype="<i2").tobytes()


def _s24(vals):
    out = bytearray()
    for v in vals:
        u = v & 0xFFFFFF               # 24-bit two's complement
        out += bytes((u & 0xFF, (u >> 8) & 0xFF,
                      (u >> 16) & 0xFF))
    return bytes(out)


def _s32(vals):
    return np.array(vals, dtype="<i4").tobytes()


def test_same_format_is_zero_copy():
    buf = _s16([-32768, -1, 0, 1, 32767])
    assert co.pack_pcm_bitperfect(buf, S16, "S16LE") is buf
    assert co.pack_pcm_bitperfect(buf, "S16", "s16le") is buf
    big = _s32([0, -2147483648, 2147483647])
    assert co.pack_pcm_bitperfect(big, S32, "S32") is big
    f = np.array([0.5, -1.0], dtype="<f4").tobytes()
    assert co.pack_pcm_bitperfect(f, F32, "F32LE") is f


def test_s16_to_s32_left_shift_exact():
    vals = [-32768, -256, -1, 0, 1, 256, 32767]
    got = co.pack_pcm_bitperfect(_s16(vals), S16, S32)
    assert got == _s32([v << 16 for v in vals])
    assert len(got) == 4 * len(vals)


def test_s16_to_s24_and_s24_to_s32():
    small = [1, -1, 32767]
    assert co.pack_pcm_bitperfect(_s16(small), S16, S24) \
        == _s24([v << 8 for v in small])
    vals = [-8388608, -65536, -1, 0, 1, 65535, 8388607]
    assert co.pack_pcm_bitperfect(_s24(vals), S24, S24) \
        == _s24(vals)                  # 同形式は恒等（同一object）
    assert co.pack_pcm_bitperfect(_s24(vals), S24, S32) \
        == _s32([v << 8 for v in vals])


def test_s32_to_s32_identity_bytes():
    buf = _s32([0, 2147483647, -2147483648, 123456])
    out = co.pack_pcm_bitperfect(buf, S32, "S32LE")
    assert out is buf                  # ゼロコピー通過
    assert len(out) == 16


def test_s16_to_f32_bit_exact():
    vals = [-32768, -1, 0, 1, 16384, 32767]
    got = np.frombuffer(
        co.pack_pcm_bitperfect(_s16(vals), S16, F32), dtype="<f4")
    expect = np.array([np.float32(v / 32768.0) for v in vals],
                      dtype=np.float32)
    assert np.array_equal(got.view(np.uint32),
                          expect.view(np.uint32))


def test_s24_to_f32_and_s32_to_f32_scale():
    s24 = [-8388608, -1, 0, 8388607]
    got = np.frombuffer(
        co.pack_pcm_bitperfect(_s24(s24), S24, F32), dtype="<f4")
    expect = np.array([np.float32(v / 8388608.0) for v in s24],
                      dtype=np.float32)
    assert np.array_equal(got.view(np.uint32),
                          expect.view(np.uint32))
    # 32-bit 源は 2^8 倍数（16-bit 相当）のみ → float32 で正確
    s32 = [-2147483648, -256 << 16, 0, 255 << 16]
    got32 = np.frombuffer(
        co.pack_pcm_bitperfect(_s32(s32), S32, F32), dtype="<f4")
    expect32 = np.array([np.float32(v / 2147483648.0)
                         for v in s32], dtype=np.float32)
    assert np.array_equal(got32.view(np.uint32),
                          expect32.view(np.uint32))


def test_lossy_directions_are_refused():
    for src, dst, data in (
        (S32, S16, _s32([0])),
        (S32, S24, _s32([0])),
        (S24, S16, _s24([0])),
        (F32, S32, np.array([0.5], dtype="<f4").tobytes()),
        (F32, S16, np.array([0.5], dtype="<f4").tobytes()),
    ):
        with pytest.raises(ValueError):
            co.pack_pcm_bitperfect(data, src, dst)


def test_truncated_or_unknown_format_refused():
    with pytest.raises(ValueError):
        co.pack_pcm_bitperfect(b"\x00\x01\x02", S16, S32)
    with pytest.raises(ValueError):
        co.pack_pcm_bitperfect(b"\x00" * 5, S32, S16)
    with pytest.raises(ValueError):
        co.pack_pcm_bitperfect(b"", "NOPE", S32)


# ── write(): パッキングとバックプレッシャ ─────────────────────────

def test_write_packs_float_to_s32_bitperfect():
    status = make_status(fmt=co.FMT_S32, bits=32, rate=44100)
    mock = MockBridge(status=status)
    out = co.CoreAudioOutput(DEV, src_bits=16, bridge=mock)
    assert out.open(44100, 2) is True
    vals = [0, 1, -1, 32767, -32768, 1234]
    x = np.array(vals, dtype=np.float64).reshape(3, 2) / 32768.0
    out.write(x)
    joined = b"".join(mock.written)
    expect = np.array(vals, dtype="<i4")
    expect <<= 16                      # 16-bit 源 → S32 は左16bit
    got = np.frombuffer(joined, dtype="<i4").tolist()
    assert got == expect.tolist()      # S16 とビットパーフェクト一致
    assert out.position_frames == 3


def test_write_retries_on_ring_full_then_flushes_all():
    status = make_status(fmt=co.FMT_S32, bits=32, rate=44100)
    # 0,0,16,0 → 満杯2回→16B受理→満杯 → 以降全量受理
    mock = MockBridge(status=status, accept_plan=[0, 0, 16, 0])
    out = co.CoreAudioOutput(DEV, src_bits=24, bridge=mock)
    assert out.open(44100, 2) is True
    x = np.zeros((8, 2), dtype=np.float64)
    x[:, 0] = np.linspace(-1.0, 1.0, 8)
    out.write(x)
    assert mock.write_calls >= 5       # 再試行が発生している
    assert sum(len(p) for p in mock.written) == 8 * 2 * 4
    assert out.position_frames == 8


def test_close_interrupts_full_ring_retry():
    status = make_status(rate=44100)
    mock = MockBridge(status=status, blocked=True)  # 常にリング満杯
    out = co.CoreAudioOutput(DEV, src_bits=16, bridge=mock)
    assert out.open(44100, 2) is True
    th = threading.Thread(
        target=out.write, args=(np.zeros((44100, 2)),))
    th.start()
    limit = time.monotonic() + 2.0
    while mock.write_calls < 1 and time.monotonic() < limit:
        time.sleep(0.005)
    assert mock.write_calls >= 1       # 再試行ループに入っている
    out.close()
    th.join(2.0)
    assert not th.is_alive()           # stop 設定で即時離脱
    assert b"".join(mock.written) == b""


def test_write_negative_code_stops_immediately():
    status = make_status(rate=44100)
    mock = MockBridge(status=status,
                      accept_plan=[co.CA_ERR_CLOSED])
    out = co.CoreAudioOutput(DEV, src_bits=16, bridge=mock)
    assert out.open(44100, 2) is True
    out.write(np.ones((8, 2)))
    assert mock.write_calls == 1       # 負コードでは暴走しない
    assert "-7" in out.last_error


def test_write_before_open_does_not_touch_bridge():
    mock = MockBridge()
    out = co.CoreAudioOutput(DEV, bridge=mock)
    out.write(np.ones((8, 2)))
    out.drain()
    out.flush()
    assert mock.write_calls == 0
    assert mock.drain_args == []
    assert mock.flush_calls == 0


def test_drain_uses_buffer_ms_margin():
    out, mock = opened_backend(buffer_ms=150)
    out.drain()
    assert mock.drain_args == [150 + 500]   # 残りリング+余裕
    out.drain(50)
    assert mock.drain_args == [650, 50]     # 明示値はそのまま


# ── 表示（Hog / Integer モードの正直なラベル） ────────────────────

def test_out_text_and_path_parts_show_hog_and_int():
    status = make_status(fmt=co.FMT_S32, bits=32, rate=96000,
                         integer=True, hog=True)
    out, _ = opened_backend(mock=MockBridge(status=status))
    txt = out.out_text()
    assert txt.startswith("CoreAudio Direct (Hog/Int)")
    assert "96k" in txt and "32b" in txt
    assert txt.endswith("[Bit-Perfect]")
    out_tag, dac = out.path_parts()
    # v1.6.5: DAC device name omitted from header chip; canonical full units
    assert out_tag == "Direct (Hog/Int)"
    assert dac == "32bit Int/96kHz"
    assert "[Bit-Perfect]" not in dac


def test_hog_without_integer_shows_hog_only():
    status = make_status(fmt=co.FMT_F32, bits=32, rate=48000,
                         integer=False, hog=True)
    out, _ = opened_backend(mock=MockBridge(status=status))
    assert out.out_text().startswith("CoreAudio Direct (Hog)")
    # Phase 2D-1: path_parts の compact タグは非 Integer 時 "Hog" のみ
    assert out.path_parts()[0] == "Direct (Hog)"
    # float32 + 24-bit 源は仍然正確 → Bit-Perfect を名乗れる
    assert out.bit_perfect is True
    assert "[Bit-Perfect]" not in out.path_parts()[1]


def test_integer_without_hog_shows_int_only():
    status = make_status(fmt=co.FMT_S32, bits=32, rate=44100,
                         integer=True, hog=False)
    out, _ = opened_backend(mock=MockBridge(status=status))
    assert out.out_text().startswith("CoreAudio Direct (Int)")


def test_float32_with_32bit_source_admits_loss():
    status = make_status(fmt=co.FMT_F32, bits=32, rate=48000,
                         integer=False, hog=False)
    out, _ = opened_backend(
        mock=MockBridge(status=status), src_bits=24)
    assert out.out_text().startswith("CoreAudio Direct (Float)")
    assert out.bit_perfect is True
    assert "lossy" not in out.out_text()
    out.set_source_bits(32)            # 32bit 源を float32 へ
    assert out.bit_perfect is False   # → 正直に lossy を示す
    assert "lossy" in out.out_text().lower()
    assert "lossy" in out.path_parts()[1].lower()


# ── Phase 2C: ヘッダーのコンパクト表記（シリアル除去・単位短縮） ──

def test_short_device_name_drops_numeric_serial():
    # 実測（Mac Studio）: CoreAudio が USB DAC 名にユニットの
    # シリアルを括弧で添えてくる — ヘッダーでは数値列のみ除去
    assert co.short_device_name(
        "RME ADI-2/4 Pro SE (53081363)") == "RME ADI-2/4 Pro SE"
    assert co.short_device_name("Mac Mini (5308 1363)") == "Mac Mini"
    assert co.short_device_name("Interface (12-3456)") == "Interface"
    # セリアルの為ではない括弧（ポート識別）は保持する
    assert co.short_device_name("LG C1 TV (HDMI)") == "LG C1 TV (HDMI)"
    assert co.short_device_name("Mac Speakers") == "Mac Speakers"
    # 短い数字列（4 字以下）は機種名の一部として保持
    assert co.short_device_name("SPDIF In (2)") == "SPDIF In (2)"


def test_path_parts_header_compact_serial_and_rate():
    dev = OutputDevice("adi-uid", "RME ADI-2/4 Pro SE (53081363)",
                       "coreaudio")
    status = make_status(fmt=co.FMT_S32, bits=32, rate=44100,
                         integer=True, hog=True)
    out = co.CoreAudioOutput(dev, bridge=MockBridge(status=status))
    assert out.open(44100, 2) is True
    out_tag, dac = out.path_parts()
    assert out_tag == "Direct (Hog/Int)"
    # v1.6.5: DAC device name omitted, canonical bit depth + sample rate
    assert dac == "32bit Int/44.1kHz"
    # 全文字（設定画面・ツールチップ側）は完全表記を維持
    assert "44k" in out.out_text()


def test_path_parts_keeps_non_serial_parenthetical():
    dev = OutputDevice("tv-uid", "LG C1 TV (HDMI)", "coreaudio")
    status = make_status(fmt=co.FMT_S24, bits=24, rate=48000,
                         integer=True, hog=False)
    out = co.CoreAudioOutput(dev, bridge=MockBridge(status=status))
    assert out.open(48000, 2) is True
    parts = out.path_parts()
    # Integer のみの状態は "Direct (Int)"、末尾 [Bit-Perfect] は省略
    assert parts[0] == "Direct (Int)"
    assert parts[1] == "24bit Int/48kHz"
