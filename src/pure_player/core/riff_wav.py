"""RIFF/WAV probe & decode (measured layout: fmt + data + LIST(INFO)).

AGENTS.md Step 0-①: 16/24/32-bit PCM found; float32 also present
(21 files @32bit may be int or IEEE float — probe distinguishes).
Decoding is lossless to float64; Pure Direct re-quantizes back to
S32 with a reversible left-shift (no scaling) for bit-perfect ALSA.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

import numpy as np

from pure_player.core.models import FormatInfo


@dataclass
class RawPcm:
    """Lossless raw integer PCM buffer (v1.5.0 Pure Direct zero-conversion).

    Holds interleaved little-endian signed integer bytes directly from
    WAV / FLAC / DoP without ever expanding into float64.
    """

    data: bytes
    src_format: str            # "S16LE" | "S24_3LE" | "S32LE"
    rate: int
    bits: int
    channels: int
    frames: int
    is_dop: bool = False
    dsd_rate: int = 0

    @property
    def nbytes(self) -> int:
        return len(self.data)

    @property
    def sample_bytes(self) -> int:
        fmt = (self.src_format or "").upper()
        if fmt in ("S32LE", "S24_4H", "S24_4L", "F32LE"):
            return 4
        if fmt in ("S24_3LE", "S24LE"):
            return 3
        if fmt in ("S16LE",):
            return 2
        return max(0, int(self.bits) // 8)

    def slice_frames(self, start: int = 0,
                     end: int | None = None) -> RawPcm:
        """Return a frame-aligned sub-window (for CUE images)."""
        bps = self.channels * self.sample_bytes
        if bps <= 0:
            return self
        s = max(0, min(int(start or 0), self.frames))
        e = self.frames if end in (None, 0) else min(int(end), self.frames)
        if e <= s:
            return RawPcm(b"", self.src_format, self.rate, self.bits,
                          self.channels, 0, self.is_dop, self.dsd_rate)
        if s == 0 and e == self.frames:
            return self
        return RawPcm(
            self.data[s * bps : e * bps],
            self.src_format, self.rate, self.bits, self.channels,
            e - s, self.is_dop, self.dsd_rate)


class WavError(Exception):
    pass


# WAVE_FORMAT_EXTENSIBLE sub-format GUIDs (little-endian byte order)
_GUID_PCM = (b"\x01\x00\x00\x00\x00\x00\x10\x00"
             b"\x80\x00\x00\xAA\x00\x38\x9B\x71")
_GUID_FLOAT = (b"\x03\x00\x00\x00\x00\x00\x10\x00"
               b"\x80\x00\x00\xAA\x00\x38\x9B\x71")


def _chunks(path: str):
    with open(path, "rb") as fh:
        head = fh.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise WavError(f"not RIFF/WAVE: {path}")
        pos = 12
        while True:
            hdr = fh.read(8)
            if len(hdr) < 8:
                return
            cid = hdr[:4]
            size = struct.unpack("<I", hdr[4:])[0]
            # batch2: the NEXT position is computed BEFORE the yield
            # — an earlier version trusted fh.tell() after the
            # consumer, and a consumer that read less than the full
            # chunk body desynchronized every following chunk (the
            # data chunk became "LIST", decode died with no-data).
            next_pos = pos + 8 + size + (size & 1)
            yield cid, size, fh
            pos = next_pos
            fh.seek(pos)


def frame_info(path: str) -> tuple[int, int, int]:
    """(frames, channels, bits) — header-only scan, no audio read.

    batch2: the Player's cache budget MUST be sized in expanded
    float64 bytes.  The old ``getsize(path) * 8`` heuristic assumed
    16-bit PCM: a 24-bit file was underestimated 33 %, a 32-bit one
    doubled, and whole-image fit decisions thrashed the LRU
    (measured 4 s re-decodes while switching CUE tracks)."""
    fmt: tuple[int, int] | None = None
    for cid, size, fh in _chunks(path):
        if cid == b"fmt ":
            body = fh.read(size)
            if len(body) < 16:
                raise WavError(f"short fmt chunk: {path}")
            _tag, chs, _rate, _br, _ba, bits = struct.unpack(
                "<HHIIHH", body[:16])
            fmt = (max(1, chs), bits)
        elif cid == b"data":
            if fmt is None:
                raise WavError(f"data before fmt: {path}")
            chs, bits = fmt
            if bits < 8 or chs <= 0:
                raise WavError(f"invalid wav format ({chs}ch/{bits}b): {path}")
            bps = chs * (bits // 8)
            return size // bps, chs, bits
    raise WavError(f"no data chunk: {path}")


def probe(path: str) -> FormatInfo:
    fmt = FormatInfo(kind="wav")
    for cid, size, fh in _chunks(path):
        if cid == b"fmt ":
            body = fh.read(size)
            if len(body) < 16:
                raise WavError(f"short fmt chunk: {path}")
            tag, chs, rate, _br, _ba, bits = struct.unpack(
                "<HHIIHH", body[:16])
            if tag == 0xFFFE:
                # WAVE_FORMAT_EXTENSIBLE: the real sub-format lives
                # in the 16-byte GUID (batch2: the previous test
                # sliced only 8 bytes of a mis-ordered constant, so
                # EXTENSIBLE PCM/Float files were mis-tagged)
                if len(body) >= 40:
                    guid = bytes(body[24:40])
                    if guid == _GUID_PCM:
                        tag = 1
                    elif guid == _GUID_FLOAT:
                        tag = 3
                    else:
                        tag = struct.unpack("<H", guid[:2])[0]
                else:
                    tag = struct.unpack("<H", body[24:26])[0] \
                        if len(body) >= 26 else 1
            fmt.rate, fmt.bits, fmt.channels = rate, bits, chs
            fmt.kind = "wav" + ("f" if tag == 3 else "")
            return fmt
    return fmt


def decode(path: str, start_sample: int = 0,
           end_sample: int | None = None) -> np.ndarray:
    """Return float64 array shape (frames, channels), lossless."""
    info = probe(path)
    if info.kind.startswith("wavf"):
        return _decode_float(path, info, start_sample, end_sample)
    return _decode_int(path, info, start_sample, end_sample)


def decode_raw_int(path: str, start_sample: int = 0,
                   end_sample: int | None = None) -> RawPcm | None:
    """Read integer PCM WAV bytes directly without float64 conversion.

    Returns None for IEEE-float WAVs or unsupported bit widths so callers
    can fall back cleanly to the float64 pipeline.
    """
    info = probe(path)
    if info.kind.startswith("wavf"):
        return None
    fmt_tag = {16: "S16LE", 24: "S24_3LE", 32: "S32LE"}.get(info.bits)
    if fmt_tag is None or info.channels <= 0 or info.rate <= 0:
        return None
    bps = info.channels * (info.bits // 8)
    raw = _read_data(path, bps, start_sample, end_sample)
    frames = len(raw) // bps if bps else 0
    return RawPcm(
        data=raw,
        src_format=fmt_tag,
        rate=info.rate,
        bits=info.bits,
        channels=info.channels,
        frames=frames,
    )


def _read_data(path: str, bps: int, start: int,
               end: int | None) -> bytes:
    with open(path, "rb") as fh:
        head = fh.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise WavError(f"not RIFF/WAVE: {path}")
        data_total = 0
        while True:
            hdr = fh.read(8)
            if len(hdr) < 8:
                raise WavError(f"no data chunk: {path}")
            cid = hdr[:4]
            size = struct.unpack("<I", hdr[4:])[0]
            if cid == b"data":
                data_total = size
                break
            fh.seek(size + (size & 1), 1)
        # measured real-world layout: some rips append LIST(INFO) *after*
        # data — read exactly the declared data chunk, in FRAMES units
        frames = data_total // bps
        s = max(0, start)
        e = frames if end in (0, None) else min(end, frames)
        if e <= s:
            return b""
        fh.seek(s * bps, 1)
        raw = fh.read((e - s) * bps)
        return raw[: len(raw) // bps * bps]


def _decode_int(path: str, info: FormatInfo, start: int,
                end: int | None) -> np.ndarray:
    if info.channels <= 0 or info.bits not in (16, 24, 32):
        raise WavError(f"unsupported wav params: {info.channels}ch/{info.bits}b")
    bps = info.channels * (info.bits // 8)
    raw = _read_data(path, bps, start, end)
    if not raw:
        return np.zeros((0, info.channels), dtype=np.float64)
    if info.bits == 16:
        a = np.frombuffer(raw, dtype="<i2").astype(np.float64) \
            / 32768.0
    elif info.bits == 24:
        u = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        v = (u[:, 0].astype(np.int64)
             | u[:, 1].astype(np.int64) << 8
             | u[:, 2].astype(np.int64) << 16)
        v = np.where(v >= 0x800000, v - 0x1000000, v)
        a = v.astype(np.float64) / 8388608.0
    elif info.bits == 32:
        a = np.frombuffer(raw, dtype="<i4").astype(np.float64) \
            / 2147483648.0
    else:
        raise WavError(f"unsupported bits {info.bits}")
    return a.reshape(-1, info.channels)


def _decode_float(path: str, info: FormatInfo, start: int,
                  end: int | None) -> np.ndarray:
    if info.channels <= 0 or info.bits not in (32, 64):
        raise WavError(f"unsupported float bits {info.bits}")
    bps = info.channels * (info.bits // 8)
    raw = _read_data(path, bps, start, end)
    if not raw:
        return np.zeros((0, info.channels), dtype=np.float64)
    # batch2: 64-bit float WAVs (rare, but the format the RIFF spec
    # actually recommends for float) decoded as float32 before —
    # half the bytes were reinterpreted as sound.
    dtype = {64: "<f8", 32: "<f4"}.get(info.bits)
    if dtype is None:
        raise WavError(f"unsupported float bits {info.bits}")
    a = np.frombuffer(raw, dtype=dtype)
    return a.astype(np.float64).reshape(-1, info.channels)


def bit_shift_to_s32(samples: np.ndarray, src_bits: int) -> np.ndarray:
    """Reversible left shift into the S32 top bits (measured: Babyface
    only speaks S32_LE; 16/24-bit data is bit-expanded, never scaled)."""
    x = np.clip(samples, -1.0, 1.0)
    if src_bits >= 32:
        # batch2: x = +1.0 rounds to 2147483648.0, which OVERFLOWS
        # to INT_MIN in astype("<i4") — full-scale samples played as
        # full-scale negative clicks.  Clip to the signed range.
        return np.clip(np.round(x * 2147483648.0),
                       -2147483648.0, 2147483647.0).astype("<i4")
    shift = 32 - src_bits
    q = np.round(x * (2 ** (src_bits - 1))).astype("<i4")
    q = np.clip(q, -(2 ** (src_bits - 1)), 2 ** (src_bits - 1) - 1)
    return (q << shift).astype("<i4")


def s32_left_shift_roundtrip_ok(samples: np.ndarray, bits: int) -> bool:
    """Verify the lossless property used for Bit-Perfect output."""
    q = bit_shift_to_s32(samples, bits)
    back = q.astype(np.float64) / (2 ** 31)
    ref = np.round(samples * 2 ** (bits - 1)) / 2 ** (bits - 1)
    return bool(np.max(np.abs(back - ref)) < 1e-9 if len(q) else True)
