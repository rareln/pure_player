"""CoreAudio Direct: exclusive (Hog Mode) CoreAudio output through
the C bridge in native/ (Phase 2A-1 + v1.5.0 Audiophile).

Two data paths share the same Hog/Integer CoreAudio stream:
  1. Direct RAM-to-DAC (v1.5.0): pre-packed integer PCM track buffers
     are loaded once into 16 KiB-aligned + mlock'd C memory and read
     directly by AudioDeviceIOProc with double-buffered 0-sample gapless
     handoff (zero Python wakeups / zero float64 conversion during play).
  2. Streaming ring (Phase 2A-1 fallback / mock-compatible): float64 or
     packed integer chunks fed into the lock-free SPSC ring via ca_write.

Supports S16LE, S24_3LE, S24_4H (MSB-aligned 24-in-32), S24_4L
(LSB-aligned 24-in-32, e.g. M2TECH hiFace Evo Two), S32LE, and F32LE.
"""
from __future__ import annotations

import ctypes
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from pure_player.core.backends.base import OutputBackend, OutputDevice

# result codes mirrored from native/coreaudio_bridge.h
CA_OK = 0
CA_ERR_UNSUPPORTED = -1
CA_ERR_DEVICE = -2
CA_ERR_HOG = -3
CA_ERR_RATE = -4
CA_ERR_FORMAT = -5
CA_ERR_NOMEM = -6
CA_ERR_CLOSED = -7
CA_ERR_TIMEOUT = -8
CA_ERR_INTERNAL = -9

# stream-format tags exactly as the bridge reports them
FMT_S16 = "S16LE"
FMT_S24 = "S24_3LE"
FMT_S24_4H = "S24_4H"    # 24-bit MSB-aligned in 32-bit container
FMT_S24_4L = "S24_4L"    # 24-bit LSB-aligned in 32-bit container (DDCs)
FMT_S32 = "S32LE"
FMT_F32 = "F32LE"

_FMT_ALIAS = {
    "S16": FMT_S16, "S16LE": FMT_S16,
    "S24": FMT_S24, "S24LE": FMT_S24, "S24_3LE": FMT_S24,
    "S24_4H": FMT_S24_4H, "S24_4LE_HI": FMT_S24_4H,
    "S24_4L": FMT_S24_4L, "S24_4LE_LO": FMT_S24_4L,
    "S32": FMT_S32, "S32LE": FMT_S32,
    "F32": FMT_F32, "F32LE": FMT_F32,
}
_FMT_BITS = {
    FMT_S16: 16,
    FMT_S24: 24,
    FMT_S24_4H: 24,
    FMT_S24_4L: 24,
    FMT_S32: 32,
    FMT_F32: 32,
}
_FMT_SIZE = {
    FMT_S16: 2,
    FMT_S24: 3,
    FMT_S24_4H: 4,
    FMT_S24_4L: 4,
    FMT_S32: 4,
    FMT_F32: 4,
}

RETRY_SLEEP_S = 0.003   # ring-full retry pacing (kept for streaming path)


# v1.6.0 numeric format codes mirrored from native/coreaudio_bridge.h
CA_PCM_PACKED = 0
CA_PCM_S16LE = 1
CA_PCM_S24_3LE = 2
CA_PCM_S24_4H = 3
CA_PCM_S24_4L = 4
CA_PCM_S32LE = 5
CA_PCM_F32LE = 6

_PCM_CODE = {
    "PACKED": CA_PCM_PACKED,
    FMT_S16: CA_PCM_S16LE,
    FMT_S24: CA_PCM_S24_3LE,
    FMT_S24_4H: CA_PCM_S24_4H,
    FMT_S24_4L: CA_PCM_S24_4L,
    FMT_S32: CA_PCM_S32LE,
    FMT_F32: CA_PCM_F32LE,
}


def pcm_fmt_code(name: str) -> int:
    """Map a format name or 'PACKED' to its C CA_PCM_* code."""
    s = str(name).strip().upper()
    if s == "PACKED":
        return CA_PCM_PACKED
    return _PCM_CODE[normalize_fmt(s)]


def normalize_fmt(name: str) -> str:
    """Canonical bridge tag for a format name; unknown raises ValueError."""
    try:
        return _FMT_ALIAS[str(name).strip().upper()]
    except KeyError:
        raise ValueError(f"unknown PCM format: {name!r}") from None


@dataclass
class CaStatus:
    """Python mirror of the C CaStatus struct (ABI-frozen)."""

    sample_format: str = ""
    bits_per_channel: int = 0
    bytes_per_frame: int = 0
    channels: int = 0
    nominal_rate: int = 0
    is_integer_mode: bool = False
    is_hog_mode: bool = False
    device_gone: bool = False
    underrun_count: int = 0
    bytes_written: int = 0
    bytes_consumed: int = 0


@dataclass
class CaExtStatus:
    """Python mirror of the v1.5.0 C CaExtStatus struct."""

    io_buffer_frames: int = 0
    io_buffer_min: int = 0
    io_buffer_max: int = 0
    ring_mlocked: bool = False
    direct_active: bool = False
    direct_paused: bool = False
    direct_finished: bool = False
    direct_next_ready: bool = False
    direct_mlocked: bool = False
    direct_transitions: int = 0
    align_high: bool = True
    app_nap_disabled: bool = False
    direct_pos: int = 0
    direct_len: int = 0
    preroll_rem: int = 0


@dataclass
class CaHalDiag:
    """Python mirror of the v1.7.0 C CaHalDiag / EngHalDiagWire struct."""

    actual_sample_rate: float = 0.0
    device_latency_frames: int = 0
    safety_offset_frames: int = 0
    stream_latency_frames: int = 0
    stream_usage_applied: bool = False
    power_hint_applied: bool = False
    zero_copy_active: bool = False
    queued_tracks: int = 0
    cache_mlocked_entries: int = 0
    sample_slips: int = 0
    zero_copy_handoffs: int = 0
    pack_ops_during_io: int = 0


# ── bit-perfect packing (pure functions, zero float where possible) ──

def _unpack_int(data: bytes | memoryview, fmt: str) -> np.ndarray:
    """Raw little-endian bytes -> int64 sample values (true signed range)."""
    if fmt == FMT_S16:
        return np.frombuffer(data, dtype="<i2").astype(np.int64)
    if fmt == FMT_S32:
        return np.frombuffer(data, dtype="<i4").astype(np.int64)
    if fmt == FMT_S24_4H:
        return (np.frombuffer(data, dtype="<i4").astype(np.int64)) >> 8
    if fmt == FMT_S24_4L:
        v = np.frombuffer(data, dtype="<i4").astype(np.int64) & 0xFFFFFF
        return np.where(v >= 0x800000, v - 0x1000000, v)
    u = np.frombuffer(data, dtype=np.uint8).reshape(-1, 3)
    v = (u[:, 0].astype(np.int64)
         | (u[:, 1].astype(np.int64) << 8)
         | (u[:, 2].astype(np.int64) << 16))
    return np.where(v >= 0x800000, v - 0x1000000, v)


def _pack_int(v: np.ndarray, fmt: str, shift: int) -> bytes:
    """int64 sample values -> packed bytes at `fmt` after lossless `shift`."""
    v = v.astype(np.int64)
    if shift:
        v = v << shift
    if fmt == FMT_S16:
        return (v & 0xFFFF).astype("<u2").tobytes()
    if fmt in (FMT_S32, FMT_S24_4H):
        return v.astype("<i4").tobytes()
    if fmt == FMT_S24_4L:
        # Signed 24-bit value placed in the low 24 bits of a 32-bit LE slot
        # with arithmetic sign extension in the upper 8 bits.
        return v.astype("<i4").tobytes()
    u = np.empty((v.size, 3), dtype=np.uint8)
    u[:, 0] = (v & 0xFF).astype(np.uint8)
    u[:, 1] = ((v >> 8) & 0xFF).astype(np.uint8)
    u[:, 2] = ((v >> 16) & 0xFF).astype(np.uint8)
    return u.tobytes()


def _pack_float32(v: np.ndarray, src_bits: int) -> bytes:
    """Two's-complement int -> float32 (exact power-of-two scale <=24b)."""
    scaled = v.astype(np.float64) / float(1 << (src_bits - 1))
    return scaled.astype("<f4").tobytes()


def pack_pcm_bitperfect(data: bytes, src_format: str,
                        dst_format: str) -> bytes:
    """Repack raw packed PCM bytes into another bridge format with
    zero sample-value change: no dither, no gain, no resample.

    Rules (the bridge's Integer-Mode policy):
      - same format    -> the SAME object back (zero-copy passthrough)
      - S16 -> S32     -> left shift 16
      - S24 -> S32     -> left shift 8
      - S16 -> S24_4H  -> left shift 16 (MSB-aligned in 32-bit slot)
      - S24 -> S24_4H  -> left shift 8  (MSB-aligned in 32-bit slot)
      - S16 -> S24_4L  -> left shift 8  (LSB-aligned 24-bit signed in 32-bit)
      - S24 -> S24_4L  -> shift 0       (LSB-aligned 24-bit signed in 32-bit)
      - int -> F32     -> exact power-of-two rescale (<=24-bit lossless)
      - narrower int, or F32 -> int -> refused (ValueError)
    """
    s = normalize_fmt(src_format)
    d = normalize_fmt(dst_format)
    if s == d:
        return data
    if s == FMT_F32:
        raise ValueError("F32 source cannot repack to integers "
                         "without a gain change")
    size = _FMT_SIZE[s]
    if len(data) % size:
        raise ValueError(f"{s}: {len(data)} bytes is not a whole "
                         "number of frames")
    v = _unpack_int(data, s)
    if d == FMT_F32:
        return _pack_float32(v, _FMT_BITS[s])
    src_bits = _FMT_BITS[s]
    dst_bits = _FMT_BITS[d]
    if dst_bits < src_bits:
        raise ValueError(f"{s} -> {d} would drop bits")
    if d == FMT_S24_4H:
        # Container is 32-bit MSB-aligned: full-scale sits at bit 31
        shift = 32 - src_bits
    elif d == FMT_S24_4L:
        # Container is 24-bit LSB-aligned signed in 32-bit: full-scale bit 23
        shift = 24 - src_bits
    else:
        shift = dst_bits - src_bits
    return _pack_int(v, d, shift)


# ── ctypes bridge ────────────────────────────────────────────────────

class _CaStatusC(ctypes.Structure):
    """Field-for-field mirror of CaStatus in coreaudio_bridge.h."""

    _fields_ = [
        ("sample_format", ctypes.c_char * 8),
        ("bits_per_channel", ctypes.c_int),
        ("bytes_per_frame", ctypes.c_int),
        ("channels", ctypes.c_int),
        ("nominal_rate", ctypes.c_int),
        ("is_integer_mode", ctypes.c_int),
        ("is_hog_mode", ctypes.c_int),
        ("device_gone", ctypes.c_int),
        ("underrun_count", ctypes.c_int),
        ("bytes_written", ctypes.c_longlong),
        ("bytes_consumed", ctypes.c_longlong),
    ]


class _CaExtStatusC(ctypes.Structure):
    """Field-for-field mirror of CaExtStatus in coreaudio_bridge.h."""

    _fields_ = [
        ("io_buffer_frames", ctypes.c_int),
        ("io_buffer_min", ctypes.c_int),
        ("io_buffer_max", ctypes.c_int),
        ("ring_mlocked", ctypes.c_int),
        ("direct_active", ctypes.c_int),
        ("direct_paused", ctypes.c_int),
        ("direct_finished", ctypes.c_int),
        ("direct_next_ready", ctypes.c_int),
        ("direct_mlocked", ctypes.c_int),
        ("direct_transitions", ctypes.c_int),
        ("align_high", ctypes.c_int),
        ("app_nap_disabled", ctypes.c_int),
        ("direct_pos", ctypes.c_longlong),
        ("direct_len", ctypes.c_longlong),
        ("preroll_rem", ctypes.c_longlong),
    ]


def _status_from_c(c: _CaStatusC) -> CaStatus:
    tag = bytes(c.sample_format).split(b"\x00", 1)[0]
    return CaStatus(
        sample_format=tag.decode("utf-8", "replace"),
        bits_per_channel=int(c.bits_per_channel),
        bytes_per_frame=int(c.bytes_per_frame),
        channels=int(c.channels),
        nominal_rate=int(c.nominal_rate),
        is_integer_mode=bool(c.is_integer_mode),
        is_hog_mode=bool(c.is_hog_mode),
        device_gone=bool(c.device_gone),
        underrun_count=int(c.underrun_count),
        bytes_written=int(c.bytes_written),
        bytes_consumed=int(c.bytes_consumed),
    )


class _CaHalDiagC(ctypes.Structure):
    """Field-for-field mirror of CaHalDiag in coreaudio_bridge.h."""

    _fields_ = [
        ("actual_sample_rate", ctypes.c_double),
        ("device_latency_frames", ctypes.c_int),
        ("safety_offset_frames", ctypes.c_int),
        ("stream_latency_frames", ctypes.c_int),
        ("stream_usage_applied", ctypes.c_int),
        ("power_hint_applied", ctypes.c_int),
        ("zero_copy_active", ctypes.c_int),
        ("queued_tracks", ctypes.c_int),
        ("sample_slips", ctypes.c_longlong),
        ("zero_copy_handoffs", ctypes.c_longlong),
    ]


def _hal_diag_from_c(c: _CaHalDiagC) -> CaHalDiag:
    return CaHalDiag(
        actual_sample_rate=float(c.actual_sample_rate),
        device_latency_frames=int(c.device_latency_frames),
        safety_offset_frames=int(c.safety_offset_frames),
        stream_latency_frames=int(c.stream_latency_frames),
        stream_usage_applied=bool(c.stream_usage_applied),
        power_hint_applied=bool(c.power_hint_applied),
        zero_copy_active=bool(c.zero_copy_active),
        queued_tracks=int(c.queued_tracks),
        sample_slips=int(c.sample_slips),
        zero_copy_handoffs=int(c.zero_copy_handoffs),
    )


def _ext_status_from_c(c: _CaExtStatusC) -> CaExtStatus:
    return CaExtStatus(
        io_buffer_frames=int(c.io_buffer_frames),
        io_buffer_min=int(c.io_buffer_min),
        io_buffer_max=int(c.io_buffer_max),
        ring_mlocked=bool(c.ring_mlocked),
        direct_active=bool(c.direct_active),
        direct_paused=bool(c.direct_paused),
        direct_finished=bool(c.direct_finished),
        direct_next_ready=bool(c.direct_next_ready),
        direct_mlocked=bool(c.direct_mlocked),
        direct_transitions=int(c.direct_transitions),
        align_high=bool(c.align_high),
        app_nap_disabled=bool(c.app_nap_disabled),
        direct_pos=int(c.direct_pos),
        direct_len=int(c.direct_len),
        preroll_rem=int(c.preroll_rem),
    )


def _buf_ptr(
    data: bytes | bytearray | memoryview,
) -> tuple[ctypes.c_void_p, int, object]:
    """Zero-copy raw pointer + length + keepalive owner object."""
    mv = memoryview(data)
    owner: object = data
    if not mv.c_contiguous:
        owner = bytes(mv)
        mv = memoryview(owner)
    n = mv.nbytes
    if n == 0:
        return ctypes.c_void_p(0), 0, owner
    if isinstance(owner, bytes) and mv.obj is owner and len(owner) == n:
        c_p = ctypes.c_char_p(owner)
        return ctypes.cast(c_p, ctypes.c_void_p), n, (owner, c_p)
    if isinstance(owner, bytearray) and mv.obj is owner and len(owner) == n:
        c_arr = (ctypes.c_char * n).from_buffer(owner)
        return ctypes.cast(c_arr, ctypes.c_void_p), n, (owner, c_arr)
    arr = np.frombuffer(mv, dtype=np.uint8)
    return ctypes.c_void_p(int(arr.ctypes.data)), n, (owner, mv, arr)


class NativeBridge:
    """ctypes facade over libcoreaudio_bridge.dylib.

    Core Phase 2A-1 symbols are always bound; v1.5.0 extensions are bound
    optionally via hasattr() so older compiled dylibs still load cleanly.
    """

    def __init__(self, lib: ctypes.CDLL):
        self.lib = lib
        self._cs = _CaStatusC()
        self._ext = _CaExtStatusC()
        lib.ca_list_devices.argtypes = [ctypes.c_char_p, ctypes.c_int]
        lib.ca_list_devices.restype = ctypes.c_int
        lib.ca_open.argtypes = ([ctypes.c_char_p] + [ctypes.c_int] * 4)
        lib.ca_open.restype = ctypes.c_int
        lib.ca_write.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.ca_write.restype = ctypes.c_int
        lib.ca_drain.argtypes = [ctypes.c_int]
        lib.ca_drain.restype = ctypes.c_int
        lib.ca_flush.argtypes = []
        lib.ca_flush.restype = None
        lib.ca_close.argtypes = []
        lib.ca_close.restype = None
        lib.ca_get_status.argtypes = [ctypes.POINTER(_CaStatusC)]
        lib.ca_get_status.restype = None
        lib.ca_last_error.argtypes = []
        lib.ca_last_error.restype = ctypes.c_char_p

        # v1.5.0 optional extensions
        self._has_direct = False
        if hasattr(lib, "ca_set_io_buffer_frames"):
            lib.ca_set_io_buffer_frames.argtypes = [ctypes.c_int]
            lib.ca_set_io_buffer_frames.restype = None
        if hasattr(lib, "ca_set_rate_settle_ms"):
            lib.ca_set_rate_settle_ms.argtypes = [ctypes.c_int]
            lib.ca_set_rate_settle_ms.restype = None
        if hasattr(lib, "ca_direct_load") and \
                hasattr(lib, "ca_get_ext_status"):
            lib.ca_direct_load.argtypes = [
                ctypes.c_void_p, ctypes.c_longlong, ctypes.c_longlong]
            lib.ca_direct_load.restype = ctypes.c_int
            lib.ca_direct_queue_next.argtypes = [
                ctypes.c_void_p, ctypes.c_longlong]
            lib.ca_direct_queue_next.restype = ctypes.c_int
            lib.ca_direct_clear_next.argtypes = []
            lib.ca_direct_clear_next.restype = None
            lib.ca_direct_set_pause.argtypes = [ctypes.c_int]
            lib.ca_direct_set_pause.restype = None
            lib.ca_direct_seek.argtypes = [ctypes.c_longlong]
            lib.ca_direct_seek.restype = ctypes.c_int
            lib.ca_direct_stop.argtypes = []
            lib.ca_direct_stop.restype = None
            lib.ca_get_ext_status.argtypes = [
                ctypes.POINTER(_CaExtStatusC)]
            lib.ca_get_ext_status.restype = None
            self._has_direct = True
        if hasattr(lib, "ca_begin_realtime_activity"):
            lib.ca_begin_realtime_activity.argtypes = []
            lib.ca_begin_realtime_activity.restype = ctypes.c_int
            lib.ca_end_realtime_activity.argtypes = []
            lib.ca_end_realtime_activity.restype = None
            lib.ca_set_thread_qos.argtypes = []
            lib.ca_set_thread_qos.restype = ctypes.c_int
        # v1.6.0 optional extensions (1-pass C pack, deferred start, IOKit)
        self._has_raw_direct = False
        if hasattr(lib, "ca_set_defer_start") and hasattr(lib, "ca_start_io"):
            lib.ca_set_defer_start.argtypes = [ctypes.c_int]
            lib.ca_set_defer_start.restype = None
            lib.ca_start_io.argtypes = []
            lib.ca_start_io.restype = ctypes.c_int
        if (hasattr(lib, "ca_direct_load_raw")
                and hasattr(lib, "ca_direct_queue_next_raw")):
            lib.ca_direct_load_raw.argtypes = [
                ctypes.c_void_p, ctypes.c_longlong,
                ctypes.c_int, ctypes.c_longlong]
            lib.ca_direct_load_raw.restype = ctypes.c_int
            lib.ca_direct_queue_next_raw.argtypes = [
                ctypes.c_void_p, ctypes.c_longlong, ctypes.c_int]
            lib.ca_direct_queue_next_raw.restype = ctypes.c_int
            self._has_raw_direct = True
        if hasattr(lib, "ca_pack_pcm") and hasattr(lib, "ca_packed_size"):
            lib.ca_packed_size.argtypes = [
                ctypes.c_longlong, ctypes.c_int, ctypes.c_int]
            lib.ca_packed_size.restype = ctypes.c_longlong
            lib.ca_pack_pcm.argtypes = [
                ctypes.c_void_p, ctypes.c_longlong, ctypes.c_int,
                ctypes.c_void_p, ctypes.c_longlong, ctypes.c_int]
            lib.ca_pack_pcm.restype = ctypes.c_longlong
        if hasattr(lib, "ca_is_iokit_sleep_asserted"):
            lib.ca_is_iokit_sleep_asserted.argtypes = []
            lib.ca_is_iokit_sleep_asserted.restype = ctypes.c_int
        # v1.7.0 optional extensions (HAL diagnostics, multi-track ring)
        self._has_hal_diag = False
        if hasattr(lib, "ca_get_hal_diag"):
            lib.ca_get_hal_diag.argtypes = [ctypes.POINTER(_CaHalDiagC)]
            lib.ca_get_hal_diag.restype = None
            self._has_hal_diag = True
        if hasattr(lib, "ca_test_render_ex"):
            lib.ca_test_render_ex.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_double]
            lib.ca_test_render_ex.restype = ctypes.c_int

    @property
    def supports_multitrack_queue(self) -> bool:
        return self._has_hal_diag

    @property
    def supports_direct(self) -> bool:
        return self._has_direct

    def list_devices_json(self) -> str:
        n = self.lib.ca_list_devices(None, 0)
        if n < 0:
            return ""
        buf = ctypes.create_string_buffer(n + 1)
        if self.lib.ca_list_devices(buf, n + 1) != CA_OK:
            return ""
        return (buf.value or b"").decode("utf-8", "replace")

    def set_io_buffer_frames(self, frames: int) -> None:
        if hasattr(self.lib, "ca_set_io_buffer_frames"):
            self.lib.ca_set_io_buffer_frames(int(frames))

    def set_rate_settle_ms(self, ms: int) -> None:
        if hasattr(self.lib, "ca_set_rate_settle_ms"):
            self.lib.ca_set_rate_settle_ms(int(ms))

    def set_defer_start(self, defer: bool) -> None:
        if hasattr(self.lib, "ca_set_defer_start"):
            self.lib.ca_set_defer_start(1 if defer else 0)

    def start_io(self) -> int:
        if hasattr(self.lib, "ca_start_io"):
            return int(self.lib.ca_start_io())
        return CA_OK

    def is_iokit_sleep_asserted(self) -> bool:
        if hasattr(self.lib, "ca_is_iokit_sleep_asserted"):
            return bool(self.lib.ca_is_iokit_sleep_asserted())
        return False

    def direct_load_raw(self, data: bytes | memoryview, src_format: str,
                        start_frame: int = 0) -> int:
        if not self._has_raw_direct:
            return CA_ERR_UNSUPPORTED
        ptr, n, _keep = _buf_ptr(data)
        code = pcm_fmt_code(src_format)
        return int(self.lib.ca_direct_load_raw(
            ptr, int(n), int(code), max(0, int(start_frame))))

    def direct_queue_next_raw(self, data: bytes | memoryview,
                              src_format: str) -> int:
        if not self._has_raw_direct:
            return CA_ERR_UNSUPPORTED
        ptr, n, _keep = _buf_ptr(data)
        code = pcm_fmt_code(src_format)
        return int(self.lib.ca_direct_queue_next_raw(
            ptr, int(n), int(code)))

    def open(self, uid: str, rate: int, channels: int,
             bits: int, buffer_ms: int) -> int:
        return self.lib.ca_open(uid.encode("utf-8"), int(rate),
                                int(channels), int(bits),
                                int(buffer_ms))

    def write(self, data: bytes | memoryview) -> int:
        ptr, n, _keep = _buf_ptr(data)
        if n == 0:
            return 0
        return self.lib.ca_write(ptr, n)

    def drain(self, timeout_ms: int) -> int:
        return self.lib.ca_drain(int(timeout_ms))

    def flush(self) -> None:
        self.lib.ca_flush()

    def close(self) -> None:
        self.lib.ca_close()

    def get_status(self) -> CaStatus:
        cs = _CaStatusC()
        self.lib.ca_get_status(ctypes.byref(cs))
        return _status_from_c(cs)

    def get_ext_status(self) -> CaExtStatus:
        if not self._has_direct:
            return CaExtStatus()
        ext = _CaExtStatusC()
        self.lib.ca_get_ext_status(ctypes.byref(ext))
        return _ext_status_from_c(ext)

    def get_hal_diag(self) -> CaHalDiag:
        if not self._has_hal_diag:
            return CaHalDiag()
        d = _CaHalDiagC()
        self.lib.ca_get_hal_diag(ctypes.byref(d))
        return _hal_diag_from_c(d)

    def direct_load(self, data: bytes | memoryview,
                    start_byte: int = 0) -> int:
        if not self._has_direct:
            return CA_ERR_UNSUPPORTED
        ptr, n, _keep = _buf_ptr(data)
        return int(self.lib.ca_direct_load(ptr, int(n), int(start_byte)))

    def direct_queue_next(self, data: bytes | memoryview) -> int:
        if not self._has_direct:
            return CA_ERR_UNSUPPORTED
        ptr, n, _keep = _buf_ptr(data)
        return int(self.lib.ca_direct_queue_next(ptr, int(n)))

    def direct_clear_next(self) -> None:
        if self._has_direct:
            self.lib.ca_direct_clear_next()

    def direct_set_pause(self, paused: bool) -> None:
        if self._has_direct:
            self.lib.ca_direct_set_pause(1 if paused else 0)

    def direct_seek(self, byte_offset: int) -> int:
        if not self._has_direct:
            return CA_ERR_UNSUPPORTED
        return int(self.lib.ca_direct_seek(int(byte_offset)))

    def direct_stop(self) -> None:
        if self._has_direct:
            self.lib.ca_direct_stop()

    def begin_realtime_activity(self) -> int:
        if hasattr(self.lib, "ca_begin_realtime_activity"):
            return int(self.lib.ca_begin_realtime_activity())
        return CA_ERR_UNSUPPORTED

    def end_realtime_activity(self) -> None:
        if hasattr(self.lib, "ca_end_realtime_activity"):
            self.lib.ca_end_realtime_activity()

    def set_thread_qos(self) -> int:
        if hasattr(self.lib, "ca_set_thread_qos"):
            return int(self.lib.ca_set_thread_qos())
        return CA_ERR_UNSUPPORTED

    def last_error(self) -> str:
        msg = self.lib.ca_last_error()
        if isinstance(msg, bytes):
            return msg.decode("utf-8", "replace")
        return ""


_BRIDGE: NativeBridge | None = None
_BRIDGE_TRIED = False
_BRIDGE_LOAD_ERROR = ""


def bridge_path() -> Path:
    from pure_player.core import runtime
    return runtime.native_binary_path("libcoreaudio_bridge.dylib")


def bridge_load_error() -> str:
    return _BRIDGE_LOAD_ERROR


def load_bridge() -> NativeBridge | None:
    global _BRIDGE, _BRIDGE_TRIED, _BRIDGE_LOAD_ERROR
    if _BRIDGE_TRIED:
        return _BRIDGE
    _BRIDGE_TRIED = True
    path = bridge_path()
    if not path.exists():
        _BRIDGE_LOAD_ERROR = f"not found: {path}"
        return None
    try:
        _BRIDGE = NativeBridge(ctypes.CDLL(str(path)))
        _BRIDGE_LOAD_ERROR = ""
    except (OSError, AttributeError) as exc:
        _BRIDGE = None
        _BRIDGE_LOAD_ERROR = str(exc)
        try:
            import sys as _sys
            _sys.stderr.write(
                f"[pure-player] libcoreaudio_bridge.dylib load failed "
                f"({path}): {exc}\n")
            _sys.stderr.flush()
        except Exception:
            pass
    return _BRIDGE


def is_bridge_available() -> bool:
    return load_bridge() is not None


def load_preferred_bridge(isolated: bool = True, cache_mb: int = 2048):
    """Return the isolated pure-audio-engine bridge when requested and built,
    falling back seamlessly to the in-process libcoreaudio_bridge.dylib."""
    if isolated:
        try:
            from pure_player.core.backends import engine_client as ec
            if ec.is_engine_available():
                eng = ec.get_shared_engine(cache_mb=cache_mb)
                if eng is not None:
                    return eng
        except Exception:
            pass
    return load_bridge()


def coreaudio_device_dicts(bridge=None) -> list[dict]:
    b = bridge if bridge is not None else load_bridge()
    if b is None:
        return []
    try:
        parsed = json.loads(b.list_devices_json() or "null")
    except (ValueError, AttributeError):
        return []
    if not isinstance(parsed, dict):
        return []
    devices = parsed.get("devices")
    if not isinstance(devices, list):
        return []
    return [d for d in devices if isinstance(d, dict) and d.get("id")]


def list_coreaudio_devices(bridge=None) -> list[OutputDevice]:
    return [
        OutputDevice(str(d["id"]),
                     str(d.get("name") or "CoreAudio device"),
                     "coreaudio", bool(d.get("is_default")),
                     int(d.get("transport") or 0))
        for d in coreaudio_device_dicts(bridge)
    ]


# ── header display helpers ───────────────────────────────────────────

_SERIAL_TAIL = re.compile(r"\s*\(\d[\d\-: ]{4,}\)\s*$")


def short_device_name(name: str) -> str:
    return _SERIAL_TAIL.sub("", str(name)).strip() or str(name)


def _fmt_tag(fmt: str) -> str:
    return {
        FMT_S16: "16bit Int",
        FMT_S24: "24bit Int",
        FMT_S24_4H: "24bit Int",
        FMT_S24_4L: "24bit Int",
        FMT_S32: "32bit Int",
        FMT_F32: "32bit Float",
    }.get(fmt, fmt)


# ── the backend ──────────────────────────────────────────────────────

class CoreAudioOutput(OutputBackend):
    """Pure Direct equivalent on macOS: exclusively held (Hog Mode) device
    fed bit-perfect integer PCM — either via Direct RAM-to-DAC (v1.5.0) or
    the lock-free SPSC ring."""

    lead_seconds = 0.0

    def __init__(self, device: OutputDevice, src_bits: int = 24,
                 buffer_ms: int = 500, bridge=None,
                 isolated_engine: bool = False, cache_mb: int = 2048):
        super().__init__(device)
        if bridge is not None:
            self._bridge = bridge
        elif isolated_engine:
            self._bridge = load_preferred_bridge(
                isolated=True, cache_mb=cache_mb)
        else:
            self._bridge = load_bridge()
        self._oplk = threading.RLock()
        self._stop = threading.Event()
        self._opened = False
        self._paused = False
        self.src_bits = max(8, min(int(src_bits), 32))
        self.buffer_ms = max(50, min(int(buffer_ms), 4000))
        self.io_buffer_frames = 0        # 0 = Auto-Max (<=4096)
        self.rate_settle_ms = 200        # PLL clock-lock pre-roll ms
        self.defer_start = False         # v1.6.0: load track before IO start
        self.cache_mb = max(128, int(cache_mb))
        self.dop_active = False          # True when sending DoP v1.1
        self.out_rate = 0
        self.out_bits = 0
        self.out_format = ""
        self.out_bytes_per_frame = 0
        self.integer_mode = False
        self.hog_mode = False
        self.last_error = ""
        self._frac_bytes = 0

    def configure(self, io_buffer_frames: int | None = None,
                  rate_settle_ms: int | None = None,
                  defer_start: bool | None = None,
                  cache_mb: int | None = None) -> None:
        """Apply optional v1.5.0 / v1.6.0 HAL tuning before open()."""
        if io_buffer_frames is not None:
            self.io_buffer_frames = int(io_buffer_frames)
        if rate_settle_ms is not None:
            self.rate_settle_ms = max(0, min(int(rate_settle_ms), 2000))
        if defer_start is not None:
            self.defer_start = bool(defer_start)
        if cache_mb is not None:
            self.cache_mb = max(128, int(cache_mb))
            set_cm = getattr(self._bridge, "set_cache_mb", None)
            if callable(set_cm):
                try:
                    set_cm(self.cache_mb)
                except Exception:
                    pass

    @property
    def is_isolated_engine(self) -> bool:
        return bool(getattr(self._bridge, "is_isolated", False))

    @property
    def iokit_sleep_asserted(self) -> bool:
        fn = getattr(self._bridge, "is_iokit_sleep_asserted", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    # ── state ──────────────────────────────────────────────────

    @property
    def is_open(self) -> bool:
        return self._opened

    @property
    def device_name(self) -> str:
        return self.device.name

    @property
    def bit_perfect(self) -> bool:
        if not self._opened:
            return False
        if self.dop_active:
            return self.integer_mode and self.out_bits >= 24
        return not (self.out_format == FMT_F32 and self.src_bits > 24)

    def supports_direct(self) -> bool:
        """True when the underlying bridge exposes v1.5.0 Direct RAM API."""
        b = self._bridge
        if b is None:
            return False
        return bool(getattr(b, "supports_direct", False))

    def set_source_bits(self, bits: int) -> None:
        self.src_bits = max(8, min(bits, 32))

    def set_dop_mode(self, active: bool) -> None:
        self.dop_active = bool(active)

    def can_reuse_for(self, src_bits: int, dop: bool = False) -> bool:
        """True when the already-open physical stream can carry a track
        with `src_bits` / `dop` losslessly without closing & reopening
        CoreAudio (e.g. 16-bit <-> 24-bit on an S32LE stream)."""
        if not self._opened:
            return False
        if dop:
            return self.integer_mode and self.out_bits >= 24
        if self.out_format == FMT_F32:
            return src_bits <= 24
        return self.out_bits >= src_bits

    @staticmethod
    def _bridge_error(bridge) -> str:
        try:
            return bridge.last_error() or ""
        except Exception:
            return ""

    def _release_locked(self) -> None:
        bridge = self._bridge
        self._opened = False
        if bridge is None:
            return
        try:
            bridge.close()
        except Exception:
            pass

    # ── lifecycle ──────────────────────────────────────────────

    def open(self, rate: int, channels: int) -> bool:
        with self._oplk:
            self._close_unlocked()
            return self._open_unlocked(rate, channels)

    def reconfigure(self, rate: int, channels: int,
                    src_bits: int | None = None) -> bool:
        """In-place stream reconfigure on the SAME CoreAudio device while
        keeping HogMode held (avoids dropping & re-acquiring USB Audio
        devices like M2TECH hiFace Evo Two across sample-rate changes)."""
        with self._oplk:
            if src_bits is not None:
                self.set_source_bits(src_bits)
            return self._open_unlocked(rate, channels)

    def _open_unlocked(self, rate: int, channels: int) -> bool:
        bridge = self._bridge
        if bridge is None:
            detail = bridge_load_error()
            suffix = f" ({detail})" if detail else ""
            self.last_error = (
                "libcoreaudio_bridge.dylib 未ビルド/読込不可 — macOS 上で "
                f"scripts/build_coreaudio_bridge.py を実行してください{suffix}")
            return False
        uid = self.device.id or ""
        if not uid:
            self.last_error = "CoreAudio 出力デバイスが未選択"
            return False
        self._stop.clear()
        set_io = getattr(bridge, "set_io_buffer_frames", None)
        if callable(set_io):
            try:
                set_io(self.io_buffer_frames)
            except Exception:
                pass
        set_st = getattr(bridge, "set_rate_settle_ms", None)
        if callable(set_st):
            try:
                set_st(self.rate_settle_ms)
            except Exception:
                pass
        set_df = getattr(bridge, "set_defer_start", None)
        if callable(set_df):
            try:
                set_df(self.defer_start)
            except Exception:
                pass
        try:
            rc = bridge.open(uid, int(rate), int(channels),
                             self.src_bits, self.buffer_ms)
        except Exception as exc:
            self.last_error = f"ca_open raised {exc}"
            self._release_locked()
            return False
        if rc != CA_OK:
            self.last_error = (
                f"ca_open failed ({rc}): "
                f"{self._bridge_error(bridge)}")
            self._opened = False
            return False
        try:
            st = bridge.get_status()
        except Exception as exc:
            self.last_error = f"ca_get_status raised {exc}"
            self._release_locked()
            return False
        try:
            fmt = normalize_fmt(st.sample_format)
        except ValueError:
            self.last_error = (
                f"bridge reported no usable format: "
                f"{st.sample_format!r}")
            self._release_locked()
            return False
        self._opened = True
        self._paused = False
        self.rate = st.nominal_rate or int(rate)
        self.channels = st.channels or int(channels)
        self.out_rate = self.rate
        self.out_bits = st.bits_per_channel or _FMT_BITS[fmt]
        self.out_format = fmt
        self.out_bytes_per_frame = (
            st.bytes_per_frame
            or self.channels * _FMT_SIZE[fmt])
        self.integer_mode = bool(st.is_integer_mode)
        self.hog_mode = bool(st.is_hog_mode)
        self._frames_written = 0
        self._frac_bytes = 0
        self.last_error = ""
        # Synchronize IOKit sleep assertion / extended telemetry immediately
        # on open & reconfigure so ring-mode playback (e.g. remote CDDA) and
        # Settings SysOptimizer always see the live IOKit assertion state.
        get_ext = getattr(bridge, "get_ext_status", None)
        if callable(get_ext):
            try:
                get_ext()
            except Exception:
                pass
        return True

    # ── Direct RAM-to-DAC API (v1.5.0) ─────────────────────────

    def pack_raw_for_output(self, raw_bytes: bytes,
                            src_format: str) -> bytes:
        """Convert raw integer PCM bytes directly to this device's exact
        negotiated physical format (zero float64)."""
        return pack_pcm_bitperfect(raw_bytes, src_format, self.out_format)

    def start_io(self) -> bool:
        """Start CoreAudio IOProc after deferred open + track load (v1.6.0).
        No-op (True) on legacy bridges without deferred start."""
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened:
                return False
            fn = getattr(bridge, "start_io", None)
            if not callable(fn):
                return True
            rc = fn()
            if rc != CA_OK:
                self.last_error = (
                    f"ca_start_io failed ({rc}): "
                    f"{self._bridge_error(bridge)}")
                return False
            return True

    def direct_load_raw_pcm(self, raw_bytes: bytes, src_format: str,
                            start_frame: int = 0) -> bool:
        """v1.6.0: single-pass C-native bit-perfect packing directly into the
        mlock'd C slot (falls back to Python packing on older bridges/mocks)."""
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened or not self.supports_direct():
                return False
            fn = getattr(bridge, "direct_load_raw", None)
            if callable(fn):
                rc = fn(raw_bytes, src_format, max(0, int(start_frame)))
                if rc == CA_OK:
                    self._paused = False
                    return True
                if rc != CA_ERR_UNSUPPORTED:
                    self.last_error = (
                        f"ca_direct_load_raw failed ({rc}): "
                        f"{self._bridge_error(bridge)}")
                    return False
        try:
            packed = self.pack_raw_for_output(raw_bytes, src_format)
        except ValueError:
            return False
        return self.direct_load_pcm(packed, start_frame=start_frame)

    def direct_queue_next_raw_pcm(self, raw_bytes: bytes,
                                  src_format: str) -> bool:
        """v1.6.0: single-pass C-native packing into secondary gapless slot."""
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened or not self.supports_direct():
                return False
            fn = getattr(bridge, "direct_queue_next_raw", None)
            if callable(fn):
                rc = fn(raw_bytes, src_format)
                if rc == CA_OK:
                    return True
                if rc != CA_ERR_UNSUPPORTED:
                    return False
        try:
            packed = self.pack_raw_for_output(raw_bytes, src_format)
        except ValueError:
            return False
        return self.direct_queue_next_pcm(packed)

    def supports_direct_wav_file(self) -> bool:
        """True when the isolated C engine can read WAV files straight from
        SSD into its own mlock'd RAM without passing audio through Python."""
        b = self._bridge
        return bool(b is not None and callable(
            getattr(b, "direct_load_wav_file", None)))

    def direct_load_wav_file(self, path: str, start_sample: int = 0,
                             end_sample: int = 0,
                             start_frame: int = 0) -> bool:
        with self._oplk:
            bridge = self._bridge
            if (bridge is None or not self._opened
                    or not self.supports_direct_wav_file()):
                return False
            rc = bridge.direct_load_wav_file(
                path, start_sample, end_sample, start_frame)
            if rc != CA_OK:
                self.last_error = (
                    f"engine load_wav_file failed ({rc}): "
                    f"{self._bridge_error(bridge)}")
                return False
            self._paused = False
            return True

    def direct_queue_next_wav_file(self, path: str, start_sample: int = 0,
                                   end_sample: int = 0) -> bool:
        with self._oplk:
            bridge = self._bridge
            if (bridge is None or not self._opened
                    or not self.supports_direct_wav_file()):
                return False
            return bridge.direct_queue_next_wav_file(
                path, start_sample, end_sample) == CA_OK

    def preload_wav_file(self, path: str, start_sample: int = 0,
                         end_sample: int = 0) -> bool:
        bridge = self._bridge
        if bridge is None:
            return False
        fn = getattr(bridge, "preload_wav_file", None)
        if not callable(fn):
            return False
        return fn(path, start_sample, end_sample) == CA_OK

    def engine_cache_stats(self) -> tuple[int, int, int]:
        bridge = self._bridge
        fn = getattr(bridge, "cache_stats", None)
        if callable(fn):
            try:
                return fn()
            except Exception:
                pass
        return 0, 0, 0

    def direct_load_pcm(self, packed_bytes: bytes,
                        start_frame: int = 0) -> bool:
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened or not self.supports_direct():
                return False
            bpf = max(1, self.out_bytes_per_frame)
            start_byte = max(0, int(start_frame)) * bpf
            rc = bridge.direct_load(packed_bytes, start_byte)
            if rc != CA_OK:
                self.last_error = (
                    f"ca_direct_load failed ({rc}): "
                    f"{self._bridge_error(bridge)}")
                return False
            self._paused = False
            return True

    def direct_queue_next_pcm(self, packed_bytes: bytes) -> bool:
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened or not self.supports_direct():
                return False
            return bridge.direct_queue_next(packed_bytes) == CA_OK

    def direct_clear_next(self) -> None:
        with self._oplk:
            bridge = self._bridge
            if bridge is not None and self.supports_direct():
                bridge.direct_clear_next()

    def direct_seek_frame(self, frame: int) -> bool:
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened or not self.supports_direct():
                return False
            bpf = max(1, self.out_bytes_per_frame)
            return bridge.direct_seek(max(0, int(frame)) * bpf) == CA_OK

    def direct_stop(self) -> None:
        with self._oplk:
            bridge = self._bridge
            if bridge is not None and self.supports_direct():
                bridge.direct_stop()

    def ext_status(self) -> CaExtStatus:
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self.supports_direct():
                return CaExtStatus()
            try:
                return bridge.get_ext_status()
            except Exception:
                return CaExtStatus()

    def supports_multitrack_queue(self) -> bool:
        """True when the bridge implements v1.7.0 multi-track C direct ring."""
        b = self._bridge
        return bool(b is not None and getattr(
            b, "supports_multitrack_queue", False))

    def hal_diag(self, poll: bool = True) -> CaHalDiag:
        """v1.7.0: Real-time HAL & zero-copy diagnostics."""
        with self._oplk:
            bridge = self._bridge
            if bridge is None:
                return CaHalDiag()
            if not poll:
                fn_c = getattr(bridge, "cached_hal_diag", None)
                if callable(fn_c):
                    try:
                        return fn_c()
                    except Exception:
                        return CaHalDiag()
            fn = getattr(bridge, "get_hal_diag", None)
            if not callable(fn):
                return CaHalDiag()
            try:
                return fn()
            except Exception:
                return CaHalDiag()

    # ── streaming ring data path (Phase 2A-1, zero-copy view) ──

    @staticmethod
    def _quantize(x: np.ndarray, bits: int) -> np.ndarray:
        scale = float(1 << (bits - 1))
        return np.clip(np.round(x * scale), -scale,
                       scale - 1.0).astype(np.int64)

    def _pack_output(self, samples: np.ndarray) -> bytes:
        fmt = normalize_fmt(self.out_format)
        x = np.clip(np.asarray(samples, dtype=np.float64),
                    -1.0, 1.0).reshape(-1)
        if fmt == FMT_F32:
            eff = min(self.src_bits, 32)
            return _pack_float32(self._quantize(x, eff), eff)
        bits = _FMT_BITS[fmt]
        eff = min(self.src_bits, bits)
        q = self._quantize(x, eff)
        if fmt == FMT_S24_4H:
            shift = 32 - eff
        elif fmt == FMT_S24_4L:
            shift = 24 - eff
        else:
            shift = bits - eff
        return _pack_int(q, fmt, shift)

    def _count_written(self, nbytes: int) -> None:
        bpf = self.out_bytes_per_frame
        if bpf <= 0:
            return
        self._frac_bytes += nbytes
        self._frames_written += self._frac_bytes // bpf
        self._frac_bytes %= bpf

    def write_packed(self, data: bytes) -> None:
        """Write already-packed hardware-format bytes into the ring
        using a zero-copy memoryview (no bytes[off:] copies)."""
        if not data:
            return
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened:
                return
            mv = memoryview(data)
            total = mv.nbytes
            off = 0
            while off < total:
                if self._stop.is_set():
                    break
                try:
                    n = bridge.write(mv[off:])
                except Exception as exc:
                    self.last_error = f"ca_write raised {exc}"
                    break
                if n < 0:
                    self.last_error = (
                        f"ca_write failed ({n}): "
                        f"{self._bridge_error(bridge)}")
                    break
                if n == 0:
                    if self._stop.wait(RETRY_SLEEP_S):
                        break
                    continue
                self._count_written(n)
                off += n

    def write(self, samples: np.ndarray) -> None:
        if samples.size == 0:
            return
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened:
                return
            data = self._pack_output(samples)
        if data:
            self.write_packed(data)

    def drain(self, timeout_ms: int | None = None) -> None:
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened:
                return
            if timeout_ms is None:
                timeout_ms = self.buffer_ms + 500
            try:
                rc = bridge.drain(int(timeout_ms))
            except Exception as exc:
                self.last_error = f"ca_drain raised {exc}"
                return
            if rc not in (CA_OK, CA_ERR_TIMEOUT):
                self.last_error = (
                    f"ca_drain failed ({rc}): "
                    f"{self._bridge_error(bridge)}")

    def flush(self) -> None:
        with self._oplk:
            bridge = self._bridge
            if bridge is None or not self._opened:
                return
            try:
                bridge.flush()
            except Exception as exc:
                self.last_error = f"ca_flush raised {exc}"
                return
            self._frac_bytes = 0

    def pause(self) -> None:
        with self._oplk:
            if self._opened:
                self._paused = True
                if self.supports_direct():
                    self._bridge.direct_set_pause(True)

    def resume(self) -> None:
        with self._oplk:
            self._paused = False
            if self._opened and self.supports_direct():
                self._bridge.direct_set_pause(False)

    def close(self) -> None:
        self._stop.set()
        with self._oplk:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        bridge = self._bridge
        was_open = self._opened
        self._opened = False
        self._paused = False
        self.dop_active = False
        self.out_rate = 0
        self.out_bits = 0
        self.out_format = ""
        self.out_bytes_per_frame = 0
        self.integer_mode = False
        self.hog_mode = False
        self._frac_bytes = 0
        if bridge is not None and was_open:
            try:
                bridge.close()
            except Exception as exc:
                self.last_error = f"ca_close raised {exc}"

    # ── honest labels ──────────────────────────────────────────

    def _mode_tag(self) -> str:
        if self.hog_mode and self.integer_mode:
            return "Hog/Int"
        if self.hog_mode:
            return "Hog"
        if self.integer_mode:
            return "Int"
        return "Float"

    def out_text(self) -> str:
        short = self.device.name.split(" ")[0] or "CoreAudio"
        tail = "[Bit-Perfect]" if self.bit_perfect else "[lossy]"
        fmt = "DoP" if self.dop_active else f"{self.out_bits}b"
        return (f"CoreAudio Direct ({self._mode_tag()}) "
                f"[{short} {fmt}/"
                f"{self.out_rate // 1000}k] {tail}")

    def path_parts(self) -> tuple[str, str]:
        from pure_player.core.models import dop_label, rate_text
        tail = " [lossy f32]" if not self.bit_perfect else ""
        ftag = (dop_label(self.out_rate) if self.dop_active
                else _fmt_tag(self.out_format))
        return (f"Direct ({self._mode_tag()})",
                f"{ftag}/{rate_text(self.out_rate)}{tail}")
