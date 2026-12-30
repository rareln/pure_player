"""Native DSF / DFF parser and DoP v1.1 (DSD over PCM) encoder (v1.5.0).

Bit-perfect 1-bit DSD playback over integer PCM (CoreAudio Integer Mode /
ALSA S32_LE) for DACs such as RME ADI-2/4 Pro SE (DSD64 / DSD128 / DSD256).

DoP v1.1 wire format:
  - PCM sample rate = dsd_rate / 16
      DSD64  ( 2.8224 MHz) -> 176.4 kHz
      DSD128 ( 5.6448 MHz) -> 352.8 kHz
      DSD256 (11.2896 MHz) -> 705.6 kHz
  - Each 24-bit PCM sample carries:
      MSB (bits 23..16): alternating DoP marker 0x05 (even frame) / 0xFA (odd)
      MID (bits 15.. 8): first 8 DSD bits (MSB-first in playback order)
      LSB (bits  7.. 0): next  8 DSD bits (MSB-first in playback order)
  - Strictly NO volume scaling, EQ, dither, or resampling may touch DoP
    frames — callers MUST gate DoP on Pure Direct bit-perfect integer output.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass

import numpy as np

from pure_player.core.riff_wav import RawPcm

# 256-entry lookup table reversing bit order within each byte (DSF stores
# DSD bits LSB-first when bits_per_sample == 1; DoP requires MSB-first).
_BITREV_LUT = np.array(
    [int(f"{i:08b}"[::-1], 2) for i in range(256)], dtype=np.uint8)

SUPPORTED_DSD_RATES = (2822400, 5644800, 11289600)


class DsdError(Exception):
    pass


@dataclass
class DsdMeta:
    kind: str                  # "dsf" | "dff"
    dsd_rate: int
    channels: int
    sample_count: int          # 1-bit samples per channel
    data_offset: int
    data_size: int
    block_size: int = 0        # DSF block size per channel (typically 4096)
    lsb_first: bool = False    # DSF bits_per_sample == 1 -> True


def dop_pcm_rate(dsd_rate: int) -> int:
    """Return the DoP carrier PCM sample rate, or 0 if unsupported."""
    if dsd_rate in SUPPORTED_DSD_RATES:
        return dsd_rate // 16
    return 0


def probe_dsd(path: str) -> DsdMeta | None:
    """Inspect a DSF or DFF (DSDIFF) file header without reading audio."""
    try:
        with open(path, "rb") as fh:
            magic = fh.read(4)
            fh.seek(0)
            if magic == b"DSD ":
                return _probe_dsf(fh)
            if magic == b"FRM8":
                return _probe_dff(fh)
    except (OSError, struct.error, DsdError):
        return None
    return None


def _probe_dsf(fh) -> DsdMeta:
    # DSD chunk (28 bytes): 'DSD ', chunk_size(8), file_size(8), meta_ptr(8)
    hdr = fh.read(28)
    if len(hdr) < 28 or hdr[:4] != b"DSD ":
        raise DsdError("invalid DSF header")
    dsd_chunk_size = struct.unpack("<Q", hdr[4:12])[0]
    if dsd_chunk_size > 28:
        fh.seek(dsd_chunk_size)

    # fmt chunk (52 bytes)
    fmt = fh.read(52)
    if len(fmt) < 52 or fmt[:4] != b"fmt ":
        raise DsdError("missing DSF fmt chunk")
    fmt_size = struct.unpack("<Q", fmt[4:12])[0]
    # Exact DSF spec offsets inside fmt chunk:
    #   0..3   'fmt '
    #   4..11  chunk size (52)
    #   12..15 format version (1)
    #   16..19 format ID (0 = DSD raw)
    #   20..23 channel type
    #   24..27 channel num
    #   28..31 sampling frequency
    #   32..35 bits per sample (1 = LSB first, 8 = MSB first)
    #   36..43 sample count (per channel)
    #   44..47 block size per channel (4096)
    #   48..51 reserved
    fmt_id, _ch_type, ch_num, sr, bps = struct.unpack("<IIIII", fmt[16:36])
    sample_cnt, blk_size = struct.unpack("<QI", fmt[36:48])
    if fmt_id != 0 or ch_num <= 0 or blk_size <= 0:
        raise DsdError("unsupported DSF fmt parameters")
    if fmt_size > 52:
        fh.seek(dsd_chunk_size + fmt_size)

    # data chunk header (12 bytes): 'data', chunk_size(8)
    dhdr = fh.read(12)
    if len(dhdr) < 12 or dhdr[:4] != b"data":
        raise DsdError("missing DSF data chunk")
    dchunk_size = struct.unpack("<Q", dhdr[4:12])[0]
    data_off = fh.tell()
    data_size = max(0, dchunk_size - 12)
    return DsdMeta(
        kind="dsf",
        dsd_rate=int(sr),
        channels=int(ch_num),
        sample_count=int(sample_cnt),
        data_offset=data_off,
        data_size=data_size,
        block_size=int(blk_size),
        lsb_first=(bps == 1),
    )


def _probe_dff(fh) -> DsdMeta:
    # DSDIFF is big-endian: 'FRM8', size(8), 'DSD '
    top = fh.read(16)
    if len(top) < 16 or top[:4] != b"FRM8" or top[12:16] != b"DSD ":
        raise DsdError("invalid DFF header")
    total_end = 12 + struct.unpack(">Q", top[4:12])[0]

    sr = 0
    ch_num = 0
    compressed = False
    data_off = 0
    data_size = 0

    while fh.tell() + 12 <= total_end:
        chdr = fh.read(12)
        if len(chdr) < 12:
            break
        cid = chdr[:4]
        csize = struct.unpack(">Q", chdr[4:12])[0]
        cstart = fh.tell()
        if cid == b"PROP":
            ptype = fh.read(4)
            if ptype == b"SND ":
                prop_end = cstart + csize
                while fh.tell() + 12 <= prop_end:
                    shdr = fh.read(12)
                    if len(shdr) < 12:
                        break
                    sid = shdr[:4]
                    ssize = struct.unpack(">Q", shdr[4:12])[0]
                    sstart = fh.tell()
                    if sid == b"FS  " and ssize >= 4:
                        sr = struct.unpack(">I", fh.read(4))[0]
                    elif sid == b"CHNL" and ssize >= 2:
                        ch_num = struct.unpack(">H", fh.read(2))[0]
                    elif sid == b"CMPR" and ssize >= 4:
                        cmpr = fh.read(4)
                        compressed = (cmpr != b"DSD ")
                    fh.seek(sstart + ssize + (ssize & 1))
        elif cid == b"DSD ":
            data_off = cstart
            data_size = int(csize)
            break
        fh.seek(cstart + csize + (csize & 1))

    if compressed or sr <= 0 or ch_num <= 0 or data_size <= 0:
        raise DsdError("unsupported or compressed DFF stream")

    sample_cnt = (data_size // ch_num) * 8
    return DsdMeta(
        kind="dff",
        dsd_rate=int(sr),
        channels=int(ch_num),
        sample_count=int(sample_cnt),
        data_offset=data_off,
        data_size=data_size,
        block_size=0,
        lsb_first=False,
    )


def _read_dsd_interleaved(path: str, meta: DsdMeta) -> np.ndarray:
    """Return MSB-first DSD bytes shaped (dop_frames, channels, 2)."""
    ch = meta.channels
    # Number of valid DSD bytes per channel (2 bytes = 16 bits = 1 DoP frame)
    valid_bytes_per_ch = meta.sample_count // 8
    dop_frames = valid_bytes_per_ch // 2
    if dop_frames <= 0:
        return np.zeros((0, ch, 2), dtype=np.uint8)
    need_bytes_per_ch = dop_frames * 2

    with open(path, "rb") as fh:
        fh.seek(meta.data_offset)
        raw = fh.read(meta.data_size)

    if meta.kind == "dsf":
        blk = meta.block_size
        stride = blk * ch
        nblocks = len(raw) // stride
        if nblocks <= 0:
            return np.zeros((0, ch, 2), dtype=np.uint8)
        arr = np.frombuffer(raw[: nblocks * stride], dtype=np.uint8)
        # (nblocks, ch, blk) -> (nblocks, blk, ch) -> (nblocks*blk, ch)
        arr = arr.reshape(nblocks, ch, blk).transpose(0, 2, 1)
        arr = arr.reshape(-1, ch)
        if arr.shape[0] < need_bytes_per_ch:
            dop_frames = arr.shape[0] // 2
            need_bytes_per_ch = dop_frames * 2
        arr = arr[:need_bytes_per_ch]
        if meta.lsb_first:
            arr = _BITREV_LUT[arr]
        # (dop_frames, 2, ch) -> (dop_frames, ch, 2)
        return arr.reshape(dop_frames, 2, ch).transpose(0, 2, 1)

    # DFF: byte-interleaved across channels, MSB-first
    total_byte_frames = len(raw) // ch
    dop_frames = min(dop_frames, total_byte_frames // 2)
    if dop_frames <= 0:
        return np.zeros((0, ch, 2), dtype=np.uint8)
    arr = np.frombuffer(raw[: dop_frames * 2 * ch], dtype=np.uint8)
    return arr.reshape(dop_frames, 2, ch).transpose(0, 2, 1)


def pack_dop_frames(dsd_pairs: np.ndarray,
                    dst_format: str = "S32LE") -> bytes:
    """Pack (dop_frames, channels, 2) MSB-first DSD bytes into DoP v1.1 PCM.

    Supports S32LE, S24_4H (MSB-aligned in 32-bit), S24_4L (LSB-aligned in
    32-bit), and S24_3LE (packed 3-byte).
    """
    nframes, ch, _two = dsd_pairs.shape
    if nframes == 0:
        return b""
    fmt = dst_format.strip().upper()
    if fmt == "S24LE":
        fmt = "S24_3LE"

    # Alternating DoP v1.1 markers per PCM frame: 0x05 (even), 0xFA (odd)
    markers = np.empty((nframes, 1), dtype=np.uint8)
    markers[0::2, 0] = 0x05
    markers[1::2, 0] = 0xFA
    marker_bc = np.broadcast_to(markers, (nframes, ch))

    b_hi = dsd_pairs[:, :, 0]   # first 8 DSD bits  -> bits 15..8
    b_lo = dsd_pairs[:, :, 1]   # second 8 DSD bits -> bits  7..0

    if fmt == "S24_3LE":
        out = np.empty((nframes, ch, 3), dtype=np.uint8)
        out[:, :, 0] = b_lo
        out[:, :, 1] = b_hi
        out[:, :, 2] = marker_bc
        return out.tobytes()

    if fmt in ("S32LE", "S32", "S24_4H"):
        # MSB-aligned 24-bit in 32-bit LE: [0x00, b_lo, b_hi, marker]
        out = np.empty((nframes, ch, 4), dtype=np.uint8)
        out[:, :, 0] = 0
        out[:, :, 1] = b_lo
        out[:, :, 2] = b_hi
        out[:, :, 3] = marker_bc
        return out.tobytes()

    if fmt == "S24_4L":
        # LSB-aligned 24-bit signed in 32-bit LE: [b_lo, b_hi, marker, sign]
        out = np.empty((nframes, ch, 4), dtype=np.uint8)
        out[:, :, 0] = b_lo
        out[:, :, 1] = b_hi
        out[:, :, 2] = marker_bc
        out[:, :, 3] = np.where(marker_bc >= 0x80, 0xFF, 0x00).astype(
            np.uint8)
        return out.tobytes()

    raise DsdError(f"DoP requires >=24-bit integer format, got {dst_format}")


def encode_dop_file(path: str, dst_format: str = "S24_3LE",
                    max_bytes: int = 0) -> RawPcm | None:
    """Read DSF/DFF and produce a DoP v1.1 RawPcm ready for bit-perfect output.

    Returns None when the file is unreadable, unsupported (e.g. DST
    compressed DFF or unsupported DSD rate), or exceeds `max_bytes`.
    """
    if not path or not os.path.isfile(path):
        return None
    meta = probe_dsd(path)
    if meta is None:
        return None
    pcm_rate = dop_pcm_rate(meta.dsd_rate)
    if pcm_rate <= 0:
        return None
    est_frames = (meta.sample_count // 8) // 2
    slot_bytes = 3 if dst_format.upper() in ("S24_3LE", "S24LE") else 4
    est_out = est_frames * meta.channels * slot_bytes
    if max_bytes > 0 and est_out > max_bytes:
        return None
    try:
        pairs = _read_dsd_interleaved(path, meta)
        packed = pack_dop_frames(pairs, dst_format=dst_format)
    except (OSError, DsdError, ValueError):
        return None
    if not packed:
        return None
    norm_fmt = "S24_3LE" if dst_format.upper() in ("S24_3LE", "S24LE") \
        else dst_format.upper()
    return RawPcm(
        data=packed,
        src_format=norm_fmt,
        rate=pcm_rate,
        bits=24,
        channels=meta.channels,
        frames=pairs.shape[0],
        is_dop=True,
        dsd_rate=meta.dsd_rate,
    )
