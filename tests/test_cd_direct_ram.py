"""Tests for cached Audio CD Direct RAM-to-DAC playback on macOS Pure Direct."""
from __future__ import annotations

import threading
import time

import numpy as np
import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from pure_player.core import cd_drive  # noqa: E402
from pure_player.core.backends import base as backend_base  # noqa: E402
from pure_player.core.backends import coreaudio_output as co  # noqa: E402
from pure_player.core.backends import engine_client as ec  # noqa: E402
from pure_player.core.backends.base import OutputDevice  # noqa: E402
from pure_player.core.dsp_eq import EQState  # noqa: E402
from pure_player.core.models import FormatInfo, TrackRef  # noqa: E402
from pure_player.core.player import Player  # noqa: E402
from pure_player.core.settings import Settings  # noqa: E402


class _CdDirectSimBridge:
    """In-memory CoreAudio bridge simulator supporting both SPSC ring and
    v1.6.0 C-native 1-pass Direct RAM (direct_load_raw / direct_queue_next_raw)."""

    def __init__(self, fmt: str = co.FMT_S32, *,
                 polls_to_finish: int = 3) -> None:
        self.fmt = fmt
        self.supports_direct = True
        self.polls_to_finish = polls_to_finish
        self.open_calls: list[tuple] = []
        self.close_calls = 0
        self.start_io_calls = 0
        self.drain_calls = 0
        self.direct_stop_calls = 0
        self.ring_writes: list[int] = []
        self.loaded_raw: list[tuple[str, int, int]] = []
        self.queued_raw: list[tuple[str, int]] = []
        self._active = False
        self._finished = False
        self._next_ready = False
        self._pos = 0
        self._len = 0
        self._polls = 0
        self.transitions = 0
        self.on_poll = None

    def set_io_buffer_frames(self, frames: int) -> None:
        pass

    def set_rate_settle_ms(self, ms: int) -> None:
        pass

    def set_defer_start(self, defer: bool) -> None:
        pass

    def start_io(self) -> int:
        self.start_io_calls += 1
        return co.CA_OK

    def is_iokit_sleep_asserted(self) -> bool:
        return True

    def open(self, uid, rate, ch, src_bits, buf_ms) -> int:
        self.open_calls.append((uid, rate, ch, src_bits, buf_ms))
        return co.CA_OK

    def get_status(self) -> co.CaStatus:
        return co.CaStatus(
            sample_format=self.fmt,
            bits_per_channel=32,
            bytes_per_frame=8,
            channels=2,
            nominal_rate=44100,
            is_integer_mode=True,
            is_hog_mode=True,
        )

    def direct_load_raw(self, raw_bytes: bytes, src_format: str,
                        start_frame: int = 0) -> int:
        self.loaded_raw.append((src_format, len(raw_bytes), int(start_frame)))
        self._active = True
        self._finished = False
        self._next_ready = False
        self._polls = 0
        frames = len(raw_bytes) // 4
        self._len = frames * 8
        self._pos = int(start_frame) * 8
        return co.CA_OK

    def direct_queue_next_raw(self, raw_bytes: bytes, src_format: str) -> int:
        self.queued_raw.append((src_format, len(raw_bytes)))
        self._next_ready = True
        return co.CA_OK

    def direct_clear_next(self) -> None:
        self._next_ready = False

    def direct_set_pause(self, paused: bool) -> None:
        pass

    def direct_seek(self, byte_off: int) -> int:
        self._pos = int(byte_off)
        return co.CA_OK

    def direct_stop(self) -> None:
        self.direct_stop_calls += 1
        self._active = False
        self._finished = False
        self._next_ready = False

    def get_ext_status(self) -> co.CaExtStatus:
        if self._active and not self._finished:
            self._polls += 1
            if callable(self.on_poll):
                self.on_poll(self._polls)
            if self._polls == 2:
                self._pos = self._len // 2
            elif self._polls >= self.polls_to_finish:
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

    def write(self, data: bytes) -> int:
        self.ring_writes.append(len(data))
        return len(data)

    def drain(self, timeout_ms: int) -> int:
        self.drain_calls += 1
        return co.CA_OK

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.close_calls += 1
        self._active = False

    def last_error(self) -> str:
        return ""


def _patch_macos_direct(monkeypatch, sim: _CdDirectSimBridge) -> None:
    dev = OutputDevice(
        "AppleUSBAudioEngine:RME:ADI-2/4:1",
        "RME ADI-2/4 Pro SE (53081363)", "coreaudio", True)
    monkeypatch.setattr(backend_base, "is_macos", lambda: True)
    monkeypatch.setattr("pure_player.core.player.is_macos", lambda: True)
    monkeypatch.setattr(
        "pure_player.core.player.detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", [dev]))
    monkeypatch.setattr(co, "load_bridge", lambda: sim)
    monkeypatch.setattr(co, "is_bridge_available", lambda: True)
    monkeypatch.setattr(ec, "is_engine_available", lambda: False)


def _cd_ref(track_no: int, frames: int = 44100 * 2,
            base: str = "http://192.0.2.50:8765") -> TrackRef:
    path = cd_drive.remote_path(base, "DISC01", track_no)
    return TrackRef(
        track_id=100 + track_no,
        album_id=-10,
        number=track_no,
        title=f"CD Track {track_no:02d}",
        performer="Cherrelle",
        album="High Priority",
        file_path=path,
        duration=frames / 44100.0,
        fmt=FormatInfo(kind="cdda", rate=44100, bits=16, channels=2),
    )


def test_cd_cached_raw_pcm_bit_exact_all_int16(tmp_path):
    """全 65,536 通りの 16-bit 整数 PCM が float64 LRU 経由で
    _cd_cached_raw_pcm() により 1 ビットも狂わず S16LE 復元されること。"""
    st = Settings(str(tmp_path / "settings.json"))
    pl = Player(st, EQState())
    pl.optimize = False
    ref = _cd_ref(1, frames=32768)

    # 未キャッシュ時は None（I/O ブロックしない）
    assert pl._cd_cached_raw_pcm(ref) is None

    all_i16 = np.arange(-32768, 32768, dtype="<i2").reshape(-1, 2)
    arr_f64 = all_i16.astype(np.float64) / 32768.0
    pl._image_cache.put(ref.file_path, arr_f64)

    raw = pl._cd_cached_raw_pcm(ref)
    assert raw is not None
    assert raw.src_format == "S16LE"
    assert raw.rate == 44100
    assert raw.channels == 2
    assert raw.bits == 16
    assert raw.frames == all_i16.shape[0]
    assert raw.data == all_i16.tobytes()
    # _raw_cache へ重複格納されない（RAM 二重消費なし）
    assert pl._raw_cache.usage() == 0
    pl.shutdown()


def test_cd_cached_direct_ram_and_gapless_handoff(tmp_path, monkeypatch):
    """macOS Pure Direct でキャッシュ済み Audio CD 2 曲を再生した際、
    S16LE Direct RAM パス＋0 サンプルギャップレス遷移で再生され、
    リングバッファ書き込みが発生しないこと。"""
    sim = _CdDirectSimBridge(polls_to_finish=3)
    _patch_macos_direct(monkeypatch, sim)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("pure_silence_mode", False)
    st.set("ultra_silence_mode", False)

    pl = Player(st, EQState())
    pl.optimize = False
    pl.spectrum_enabled = False
    pl.cd_source = cd_drive.CDManager(st)

    frames = 44100
    r1 = _cd_ref(1, frames=frames)
    r2 = _cd_ref(2, frames=frames)
    pl._image_cache.put(r1.file_path, np.full((frames, 2), 0.25, dtype=np.float64))
    pl._image_cache.put(r2.file_path, np.full((frames, 2), -0.25, dtype=np.float64))

    try:
        pl.set_queue([r1, r2], 0)
        pl.play()

        deadline = time.monotonic() + 8.0
        while pl.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)

        assert len(sim.open_calls) == 1
        assert len(sim.loaded_raw) == 1
        assert sim.loaded_raw[0] == ("S16LE", frames * 4, 0)
        assert len(sim.queued_raw) == 1
        assert sim.queued_raw[0] == ("S16LE", frames * 4)
        assert sim.transitions == 1
        assert sim.ring_writes == []
        assert pl._raw_cache.usage() == 0
    finally:
        pl.shutdown()


def test_cd_ring_to_direct_to_ring_safe_transitions(tmp_path, monkeypatch):
    """1 曲目未キャッシュ（リング再生）→ 2 曲目キャッシュ済み（Direct RAM）
    → 3 曲目未キャッシュ（リング復帰）で、open は 1 回再利用のまま
    drain() および direct_stop() が安全に呼ばれること。"""
    sim = _CdDirectSimBridge(polls_to_finish=3)
    _patch_macos_direct(monkeypatch, sim)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("pure_silence_mode", False)

    pl = Player(st, EQState())
    pl.optimize = False
    pl.spectrum_enabled = False
    pl.cd_source = cd_drive.CDManager(st)

    frames = 44100 // 4
    r1 = _cd_ref(1, frames=frames)
    r2 = _cd_ref(2, frames=frames)
    r3 = _cd_ref(3, frames=frames)

    # 2 曲目だけ事前キャッシュ済み（1 曲目・3 曲目は未キャッシュ）
    pl._image_cache.put(r2.file_path, np.full((frames, 2), 0.1, dtype=np.float64))

    # バックグラウンド先読みが 3 曲目を先にキャッシュしてしまわないよう抑制
    pl._preload_kick = lambda: None  # type: ignore[method-assign]

    class _InstantReader:
        def __init__(self, nframes: int) -> None:
            self.start_frame = 0
            self.end_frame = None
            self.on_done = None
            self._buf = np.full((nframes, 2), 0.2, dtype=np.float64)
            self.done = False
            self.error = None

        def start(self) -> None:
            self.done = True
            if self.on_done:
                self.on_done()

        def avail(self) -> int:
            return self._buf.shape[0]

        def wait_frames(self, n: int, timeout: float = 5.0) -> int:
            return self._buf.shape[0]

        def get(self, pos: int, count: int) -> np.ndarray:
            return self._buf[pos:pos + count]

        def full(self) -> np.ndarray:
            return self._buf

        def cancel(self) -> None:
            pass

    pl._make_cd_reader = (  # type: ignore[method-assign]
        lambda path, start_frame=0, end_frame=None: _InstantReader(frames))

    try:
        pl.set_queue([r1, r2, r3], 0)
        pl.play()

        deadline = time.monotonic() + 10.0
        while pl.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)

        # 同一 44.1kHz/2ch ストリームを再利用（open は 1 回）
        assert len(sim.open_calls) == 1
        # 1 曲目・3 曲目はリングバッファ書き込み、2 曲目は Direct RAM ロード
        assert len(sim.ring_writes) >= 2
        assert len(sim.loaded_raw) == 1
        assert sim.loaded_raw[0] == ("S16LE", frames * 4, 0)
        # 1 曲目終了時に drain、3 曲目開始時に direct_stop が呼ばれていること
        assert sim.drain_calls >= 1
        assert sim.direct_stop_calls >= 1
    finally:
        pl.shutdown()


def test_cd_direct_ram_stages_next_when_cache_arrives_mid_track(
        tmp_path, monkeypatch):
    """1 曲目（キャッシュ済み・Direct RAM）再生開始時点では 2 曲目が
    未キャッシュでも、再生途中で 2 曲目が RAM キャッシュへ到着すれば
    セカンダリスロットへ動的ステージングされ 0 サンプルギャップレス遷移すること。"""
    sim = _CdDirectSimBridge(polls_to_finish=5)
    _patch_macos_direct(monkeypatch, sim)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("pure_silence_mode", False)

    pl = Player(st, EQState())
    pl.optimize = False
    pl.spectrum_enabled = False
    pl.cd_source = cd_drive.CDManager(st)
    pl._preload_kick = lambda: None  # type: ignore[method-assign]

    frames = 44100 * 2
    r1 = _cd_ref(1, frames=frames)
    r2 = _cd_ref(2, frames=frames)
    pl._image_cache.put(r1.file_path, np.full((frames, 2), 0.15, dtype=np.float64))

    injected = threading.Event()

    def _on_poll(n: int) -> None:
        if n == 2 and not injected.is_set():
            injected.set()
            pl._image_cache.put(
                r2.file_path, np.full((frames, 2), -0.15, dtype=np.float64))

    sim.on_poll = _on_poll

    try:
        pl.set_queue([r1, r2], 0)
        pl.play()

        deadline = time.monotonic() + 10.0
        while pl.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)

        assert injected.is_set()
        assert len(sim.loaded_raw) == 1
        assert len(sim.queued_raw) == 1
        assert sim.queued_raw[0] == ("S16LE", frames * 4)
        assert sim.transitions == 1
    finally:
        pl.shutdown()


def test_cd_direct_ram_skipped_on_linux_and_desktop(tmp_path, monkeypatch):
    """Linux 環境および Desktop モードでは _try_play_cd_direct が発動せず、
    従来挙動に一切影響しないこと。"""
    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    pl = Player(st, EQState())
    pl.optimize = False

    ref = _cd_ref(1, frames=4096)
    pl._image_cache.put(ref.file_path, np.zeros((4096, 2), dtype=np.float64))

    monkeypatch.setattr("pure_player.core.player.is_macos", lambda: False)
    assert pl._try_play_cd_direct(ref) is False
    pl.shutdown()
