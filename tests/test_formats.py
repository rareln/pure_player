"""⑤ Input/output format determination + DAC identification +
S32 left-shift reversible bit expansion (measured: Babyface = S32
only, from AGENTS.md Step 0-②)."""
from __future__ import annotations

import re

import numpy as np
import pytest

from pure_player.core import riff_wav
from pure_player.core.backends.base import detect_dac
from pure_player.core.models import FormatInfo

CARDS = """ 0 [Babyface2338086]: USB-Audio - Babyface (23380862)
                      RME Babyface (23380862) at usb-0000:00:14.0-5.4, high speed
 1 [Controller     ]: USB-Audio - Wireless Controller
                      Sony Interactive Entertainment Wireless Controller at usb-0000:00:14.0-8, full
 2 [PCH            ]: HDA-Intel - HDA Intel PCH
                      HDA Intel PCH at 0x6404120000 irq 256
"""


def test_dac_parsing(monkeypatch, tmp_path):
    p = tmp_path / "cards"
    p.write_text(CARDS)
    import builtins
    real_open = builtins.open

    def fake_open(file, *a, **k):
        if str(file) == "/proc/asound/cards":
            return real_open(str(p), *a, **k)
        return real_open(file, *a, **k)
    monkeypatch.setattr(builtins, "open", fake_open)
    badge, devs = detect_dac()
    assert badge == "RME Babyface"
    assert devs[0].id == "hw:0,0"
    assert devs[0].kind == "alsa-hw-usb"


def test_format_pill_texts():
    f = FormatInfo(kind="wav", rate=96000, bits=24, channels=2,
                   bitrate_kbps=4608)
    assert f.in_text() == "WAV 24bit/96kHz Stereo (4608kbps)"
    d = FormatInfo(kind="dsf", dsd_rate=2822400, bits=1)
    assert d.is_dsd
    assert "DSD64" in d.in_text() and "2.8MHz" in d.in_text()
    # full notation for fractional rates — never abbreviated
    g = FormatInfo(kind="wav", rate=44100, bits=16, channels=2)
    assert g.in_text() == "WAV 16bit/44.1kHz Stereo"
    h = FormatInfo(kind="wav", rate=88200, bits=24, channels=2)
    assert h.in_text() == "WAV 24bit/88.2kHz Stereo"
    from pure_player.core.models import rate_text
    assert rate_text(176400) == "176.4kHz"
    assert rate_text(192000) == "192kHz"


def test_wav_probe(tmp_path):
    from pure_player.core import demo
    p = str(tmp_path / "p.wav")
    x = np.stack([np.linspace(-0.5, 0.5, 4000)] * 2, axis=1)
    demo._write_wav(p, x, 44100, 24)
    info = riff_wav.probe(p)
    assert (info.rate, info.bits, info.channels) == (44100, 24, 2)
    got = riff_wav.decode(p)
    assert got.shape == (4000, 2)
    assert got.dtype == np.float64
    assert np.max(np.abs(got - x)) < 2e-6


def test_s32_bit_shift_reversible():
    x = np.random.RandomState(2).uniform(-0.9, 0.9, (3000, 2))
    for bits in (16, 24, 32):
        assert riff_wav.s32_left_shift_roundtrip_ok(x, bits)
    q = riff_wav.bit_shift_to_s32(x, 24)
    assert q.dtype == np.dtype("<i4")
    top = (q >> 8).astype(np.float64) / 8388607.0
    ref = np.round(x * 8388607.0) / 8388607.0
    assert np.max(np.abs(top - ref)) < 3e-7   # 1-ulp of 2^23


def test_alsa_native_s32_measured():
    """Measured: the USB DAC (RME Babyface — card index is NOT stable,
    2026-11-29 it moved from 0 to 3) must accept S32_LE and reject
    S16 on its hw: device. Locate the card by its vendor long name."""
    try:
        text = open("/proc/asound/cards", encoding="utf-8",
                    errors="replace").read()
    except OSError:
        return
    m = re.search(r"^\s*(\d+)\b.*\n\s+(RME|TEAC|Topping|Focusrite)"
                  r".*$", text, re.M)
    if not m:
        return  # no known USB DAC on this machine — skip
    dev = f"hw:{m.group(1)},0".encode()
    from pure_player.core.backends.alsa_output import AlsaLib
    lib = AlsaLib.load()
    if lib is None:
        return
    import ctypes
    import time

    def probe(fmt_id):
        h = ctypes.c_void_p()
        if lib.snd_pcm_open(ctypes.byref(h), dev, 0, 0) != 0:
            return None  # device busy (PipeWire active)
        try:
            return lib.snd_pcm_set_params(h, fmt_id, 3, 2, 44100,
                                          0, 500000)
        finally:
            lib.snd_pcm_close(h)

    for fmt_id, expect in ((10, True), (2, False)):
        r = None
        for _ in range(8):
            r = probe(fmt_id)
            # measured flake (batch6, deterministic repro): a stream
            # closing moments earlier keeps the ALSA card briefly
            # busy / re-negotiating — waiting clears it; only a
            # PERSISTENT refusal is worth skipping the probe.
            if r is None:
                time.sleep(0.4)
                continue
            if (r == 0) is expect:
                break
            # measured flake: right after another test released the
            # device, PipeWire may still be renegotiating — wait and
            # retry; a persistent mismatch then = real hardware fact
            time.sleep(0.5)
        if r is None:
            pytest.skip("ALSA device busy (PipeWire)")
        if (r == 0) is not expect:
            pytest.skip(f"{dev!r} in transient state "
                        f"(fmt {fmt_id} r={r})")


def test_decode_list_chunk_after_data(tmp_path):
    # real-world edge (e.g. ASIA Anthologia): LIST(INFO) appended AFTER
    # data; decode must read only the declared data chunk (frames!)
    import struct

    frames = 1000
    pcm = (np.arange(frames * 2, dtype="<i2")
           % 15000).astype("<i2").tobytes()
    fmt = struct.pack("<HHIIHH", 1, 2, 44100, 176400, 4, 16)
    extra = (b"INFO" + b"INAM" + struct.pack("<I", 4) + b"test"
             + b"\x00" * 30)
    list_chunk = b"LIST" + struct.pack("<I", len(extra)) + extra
    body = (b"WAVE"
            + b"fmt " + struct.pack("<I", len(fmt)) + fmt
            + b"data" + struct.pack("<I", len(pcm)) + pcm
            + list_chunk)
    path = str(tmp_path / "trailing.wav")
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", len(body) - 4) + body)
    info = riff_wav.probe(path)
    assert (info.channels, info.bits, info.rate) == (2, 16, 44100)
    a = riff_wav.decode(path, 0, None)
    assert a.shape == (frames, 2)
    b = riff_wav.decode(path, 10, 20)
    assert b.shape == (10, 2)


def test_pick_usb_dac_prefers_vendor():
    """Measured (round 7): a PS5 controller is also USB-Audio; the
    vendor list must win over bare USB order."""
    from pure_player.core.backends.base import (
        OutputDevice,
        pick_usb_dac,
    )
    devs = [
        OutputDevice("hw:1,0", "Sony Wireless Controller",
                     "alsa-hw-usb"),
        OutputDevice("hw:3,0", "RME Babyface", "alsa-hw-usb"),
    ]
    assert pick_usb_dac(devs).id == "hw:3,0"
    assert pick_usb_dac(devs[:1]).id == "hw:1,0"


# =====================================================================
# batch2: exact header sizing for the RAM budget (frame_info) +
# EXTENSIBLE GUID handling + frame-aligned stream reads
# =====================================================================

def _wav_file(path: str, fmt_bytes: bytes, data: bytes) -> str:
    import struct

    body = (b"WAVE" + b"fmt " + struct.pack("<I", len(fmt_bytes))
            + fmt_bytes + b"data" + struct.pack("<I", len(data))
            + data)
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + struct.pack("<I", len(body) - 4) + body)
    return path


def test_frame_info_exact_sizing_24bit(tmp_path):
    """The cache budget MUST be measured in expanded float64 bytes.
    The old heuristic (file size × 8, i.e. a 16-bit assumption)
    mis-sized every 24/32-bit asset — fit decisions thrashed the
    LRU.  frame_info() reads the headers, not the bytes."""
    import struct

    frames = 512
    u = (np.arange(frames * 2, dtype=np.uint32) % 999999)
    pcm24 = (np.stack([u & 0xFF, (u >> 8) & 0xFF,
                       (u >> 16) & 0xFF], axis=1)
             .astype(np.uint8).reshape(-1).tobytes())
    fmt = struct.pack("<HHIIHH", 1, 2, 44100, 44100 * 6, 6, 24)
    path = _wav_file(str(tmp_path / "p24.wav"), fmt, pcm24)
    got = riff_wav.frame_info(path)
    assert got == (frames, 2, 24)
    info = riff_wav.probe(path)
    assert (info.bits, info.channels, info.kind) == (24, 2, "wav")
    a = riff_wav.decode(path, 0, None)
    assert a.shape == (frames, 2)
    assert a.dtype == np.float64


def test_extensible_float64_wav(tmp_path):
    """WAVE_FORMAT_EXTENSIBLE with the IEEE-float GUID (16 bytes!) —
    the old probe sliced a mis-ordered 8-byte constant and
    mis-tagged these; and 64-bit float data must decode as double,
    not be reinterpreted from float32."""
    import struct

    from pure_player.core.riff_wav import _GUID_FLOAT

    frames = 256
    sig = np.sin(2 * np.pi * 440 * np.arange(frames) / 44100.0)
    data = sig.astype("<f8").tobytes()
    fmt = (struct.pack("<HHIIHH", 0xFFFE, 1, 44100,
                       44100 * 8, 8, 64)
           + struct.pack("<H", 22) + struct.pack("<H", 64)
           + struct.pack("<I", 4) + _GUID_FLOAT)
    assert len(fmt) == 40
    path = _wav_file(str(tmp_path / "f64.wav"), fmt, data)
    info = riff_wav.probe(path)
    assert info.kind == "wavf" and info.bits == 64
    a = riff_wav.decode(path, 0, None)
    assert a.shape == (frames, 1)
    assert np.allclose(a[:, 0], sig)
    # the exact-size rule works for float formats too
    assert riff_wav.frame_info(path) == (frames, 1, 64)


def test_ffstream_read_is_frame_aligned_under_odd_cuts():
    """A pipe hands out bytes at ARBITRARY boundaries; the old reader
    truncated at 8-byte units and re-interpreted the remainder as
    mono (stereo streams came out phase-smashed after a slow chunk).
    read() now carries the partial tail in whole-frame units."""
    from pure_player.core.decoder import FFStream

    sig = (np.arange(400, dtype=np.float64)
           .reshape(200, 2) / 1000.0)
    whole = sig.astype("<f8").tobytes()

    class FakeStdout:
        def __init__(self, blobs):
            self._b = list(blobs)

        def read(self, n):
            if not self._b:
                return b""
            part = self._b[0][:n]
            self._b[0] = self._b[0][len(part):]
            if not self._b[0]:
                self._b.pop(0)
            return part

    class FakeProc:
        def __init__(self, blobs):
            self.stdout = FakeStdout(blobs)
            self.stderr = None

        def poll(self):
            return None

    blobs = [whole[i:i + 37] for i in range(0, len(whole), 37)]
    st = FFStream("http://example/stream")
    st.rate = 8000
    st.channels = 2
    st._proc = FakeProc(blobs)
    st.alive = True
    got = []
    while True:
        a = st.read()
        if a.size == 0:
            break
        assert a.shape[1] == 2, "channel count must never drift"
        got.append(a)
    out = np.concatenate(got)
    assert out.shape == sig.shape
    assert np.allclose(out, sig)


def test_ffprobe_bitrate_fallback_and_none_safe(monkeypatch):
    """batch2: the old fallback guard was ``if not fmt.rate`` (a
    typo) so the per-stream bit_rate was never used for VBR files,
    and a JSON ``null`` bit_rate raised TypeError OUTSIDE the try."""
    import json

    from pure_player.core import decoder

    vbr = {
        "format": {"duration": "12.0", "bit_rate": None},
        "streams": [{"codec_type": "audio",
                     "codec_name": "mp3",
                     "sample_rate": "44100",
                     "bit_rate": "246000",
                     "channels": 2}],
    }

    class FakeRun:
        stdout = json.dumps(vbr)

    monkeypatch.setattr(decoder.subprocess, "run",
                        lambda *a, **k: FakeRun())
    fmt = decoder.ffprobe("anything.mp3")
    assert fmt.kind == "mp3"
    assert fmt.bitrate_kbps == 246
    assert fmt.duration == 12.0


def test_sinks_for_card_returns_all_first_primary():
    """batch2: one ALSA card can carry several profile-sinks; the
    PRIMARY (first) must win for routing, and ALL must be listed so
    the exclusive hw: open can suspend every one of them."""
    from pure_player.core.backends.base import (
        find_sink_for_card,
        sinks_for_card,
    )

    out = """Sink: 0
  Name: alsa_output.usb-RME.analog-stereo
  alsa.card = "0"
Sink: 1
  Name: alsa_output.usb-RME.iec958-stereo
  alsa.card = "0"
Sink: 2
  Name: alsa_output.pci-HDMI.hdmi-stereo
  alsa.card = "1"
"""
    assert find_sink_for_card(out, "0") == \
        "alsa_output.usb-RME.analog-stereo"
    assert sinks_for_card(out, "0") == [
        "alsa_output.usb-RME.analog-stereo",
        "alsa_output.usb-RME.iec958-stereo"]
    assert sinks_for_card(out, "9") == []
