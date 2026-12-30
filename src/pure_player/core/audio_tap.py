"""Time-synchronized audio tap for COVER VIEW visualizers (v1.6.8).

Architecture (audiophile-safe, zero playback-thread FFT):
- The playback worker thread ONLY copies incoming L/R samples into a
  pre-allocated float32 ring buffer (O(N) memcpy, microseconds, zero
  heap allocations, zero FFT on the audio thread -> eliminates audio
  dropout risk).
- The UI visualizer (60 fps) calls ``analyze(latency_sec)`` to read
  the exact 4096-sample window currently reaching the DAC/speakers
  (accounting for PipeWire/CoreAudio/ALSA output buffer latency) and
  computes:
    1. 96 log-spaced frequency bands (20 Hz .. 20 kHz, 0..1) with
       natural dynamics (no aggressive AGC pumping) and gap
       interpolation.
    2. True L/R stereo RMS & peak meters (dBFS and 0..1 normalized).
    3. 3-band musical energy (low / mid / high) for smooth organic
       visualizers.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

import numpy as np

SPEC_BANDS = 96
SPEC_N = 4096
_SPEC_WIN = np.hanning(SPEC_N).astype(np.float32)
_SPEC_WIN_SCALE = float(2.0 / np.sum(_SPEC_WIN))
_SPEC_EDGES = np.logspace(np.log10(20.0), np.log10(20000.0),
                          SPEC_BANDS + 1)
_SPEC_FC = np.sqrt(_SPEC_EDGES[:-1] * _SPEC_EDGES[1:])
# Gentle perceptual tilt (+0 dB @ 20 Hz -> +10 dB @ 16 kHz) so cymbals
# and air stay visible without over-boosting noise floors.
_SPEC_TILT = np.clip(
    10.0 * np.log10(_SPEC_FC / 20.0) / np.log10(16000.0 / 20.0),
    0.0, 12.0,
).astype(np.float32)

# 131072 stereo float32 frames (~1.0 MB fixed ring):
#   ~2.97 s @ 44.1 kHz, ~1.36 s @ 96 kHz, ~0.68 s @ 192 kHz.
RING_FRAMES = 131072
METER_WINDOW = 1024
METER_FLOOR_DB = -54.0


@dataclass(frozen=True)
class VisualizerFrame:
    """One time-aligned snapshot consumed by CoverView visualizers."""

    bands: list[float]       # 96 log bands (0..1)
    rms_l: float             # normalized 0..1 (-54..0 dBFS)
    rms_r: float             # normalized 0..1 (-54..0 dBFS)
    peak_l: float            # normalized 0..1 (-54..0 dBFS)
    peak_r: float            # normalized 0..1 (-54..0 dBFS)
    peak_l_db: float         # dBFS (-90..0)
    peak_r_db: float         # dBFS (-90..0)
    low: float               # sub/bass energy (20..250 Hz, 0..1)
    mid: float               # vocal/body energy (250..3200 Hz, 0..1)
    high: float              # brilliance/air (3200..16000 Hz, 0..1)


EMPTY_FRAME = VisualizerFrame(
    bands=[0.0] * SPEC_BANDS,
    rms_l=0.0,
    rms_r=0.0,
    peak_l=0.0,
    peak_r=0.0,
    peak_l_db=-90.0,
    peak_r_db=-90.0,
    low=0.0,
    mid=0.0,
    high=0.0,
)


def _db_to_norm(db: float, floor_db: float = METER_FLOOR_DB) -> float:
    if db <= floor_db:
        return 0.0
    if db >= 0.0:
        return 1.0
    return float((db - floor_db) / (-floor_db))


class AudioSyncTap:
    """Lock-minimal stereo ring buffer + on-demand time-aligned analyzer."""

    def __init__(self, capacity: int = RING_FRAMES) -> None:
        self._cap = int(capacity)
        self._buf = np.zeros((self._cap, 2), dtype=np.float32)
        self._lock = threading.Lock()
        self._write_total = 0
        self._write_ts = 0.0
        self._rate = 44100
        self._idx_cache: dict[int, tuple[np.ndarray, np.ndarray]] = {}
        # Soft reference ceiling in dBFS: preserves musical dynamics
        # while still lifting whisper-quiet classical passages gently.
        self.agc_db = -60.0
        self._last_bands = [0.0] * SPEC_BANDS

    def reset(self) -> None:
        """Clear ring state (stop / seek / track switch)."""
        with self._lock:
            self._write_total = 0
            self._write_ts = 0.0
            self.agc_db = -60.0
            self._last_bands = [0.0] * SPEC_BANDS

    def push(self, chunk: np.ndarray, rate: float) -> None:
        """Called on the audio thread: O(N) memcpy into fixed ring.

        Never allocates large buffers and never runs FFT.
        """
        if chunk is None or chunk.ndim != 2 or rate <= 0:
            return
        n = int(chunk.shape[0])
        if n <= 0:
            return
        ch = int(chunk.shape[1])
        if n >= self._cap:
            src = chunk[n - self._cap:]
            n = self._cap
        else:
            src = chunk
        if ch == 1:
            mono = np.asarray(src[:, 0], dtype=np.float32)
            pair = np.empty((n, 2), dtype=np.float32)
            pair[:, 0] = mono
            pair[:, 1] = mono
        else:
            pair = np.asarray(src[:, :2], dtype=np.float32)
        now = time.monotonic()
        with self._lock:
            pos = self._write_total % self._cap
            first = min(n, self._cap - pos)
            self._buf[pos:pos + first] = pair[:first]
            rem = n - first
            if rem > 0:
                self._buf[0:rem] = pair[first:]
            self._write_total += n
            self._write_ts = now
            self._rate = int(rate)

    def _band_map(self, rate: int) -> tuple[np.ndarray, np.ndarray]:
        r = max(1000, int(rate))
        got = self._idx_cache.get(r)
        if got is None:
            freqs = np.fft.rfftfreq(SPEC_N, 1.0 / r)
            idx = np.clip(
                np.digitize(freqs, _SPEC_EDGES) - 1, 0, SPEC_BANDS - 1)
            present = np.zeros(SPEC_BANDS, dtype=bool)
            present[idx] = True
            got = (idx, present)
            self._idx_cache[r] = got
        return got

    @staticmethod
    def _fill_gaps(db: np.ndarray) -> np.ndarray:
        good = np.isfinite(db)
        if bool(good.all()):
            return db
        if not bool(good.any()):
            return np.full_like(db, -120.0)
        x = np.arange(db.shape[0])
        out = db.copy()
        out[~good] = np.interp(x[~good], x[good], db[good])
        return out

    def _read_window(self, latency_sec: float) -> tuple[np.ndarray, int]:
        """Extract SPEC_N stereo frames ending at the estimated audible
        playback position (now = written - latency + elapsed)."""
        with self._lock:
            wt = self._write_total
            ts = self._write_ts
            rate = self._rate
            if wt <= 0:
                return np.empty((0, 2), dtype=np.float32), rate
            avail = min(wt, self._cap)
            if latency_sec > 0.0 and ts > 0.0:
                elapsed = max(0.0, time.monotonic() - ts)
                # Shift back by remaining output buffer latency.
                lag_sec = max(0.0, float(latency_sec) - elapsed)
                lag_frames = int(lag_sec * rate)
                # Never jump behind available ring history.
                lag_frames = min(lag_frames, max(0, avail - SPEC_N))
            else:
                lag_frames = 0
            end = wt - lag_frames
            take = min(SPEC_N, avail - lag_frames)
            if take <= 0:
                take = min(SPEC_N, avail)
                end = wt
            start = end - take
            s_idx = start % self._cap
            e_idx = end % self._cap
            if s_idx < e_idx:
                win = self._buf[s_idx:e_idx].copy()
            elif take > 0:
                win = np.concatenate(
                    (self._buf[s_idx:], self._buf[:e_idx]), axis=0)
            else:
                win = np.empty((0, 2), dtype=np.float32)
        return win, rate

    def analyze(self, latency_sec: float = 0.0) -> VisualizerFrame:
        """Compute time-aligned 96-band spectrum + stereo RMS/peak."""
        win, rate = self._read_window(latency_sec)
        n = int(win.shape[0])
        if n <= 0 or rate <= 0:
            return EMPTY_FRAME

        # --- 1. Stereo RMS & Peak on the freshest METER_WINDOW frames ---
        m_seg = win[-min(n, METER_WINDOW):]
        l_ch = m_seg[:, 0]
        r_ch = m_seg[:, 1]
        rms_l_lin = float(np.sqrt(np.mean(l_ch * l_ch) + 1e-12))
        rms_r_lin = float(np.sqrt(np.mean(r_ch * r_ch) + 1e-12))
        pk_l_lin = float(np.max(np.abs(l_ch)))
        pk_r_lin = float(np.max(np.abs(r_ch)))
        rms_l_db = 20.0 * float(np.log10(rms_l_lin + 1e-9))
        rms_r_db = 20.0 * float(np.log10(rms_r_lin + 1e-9))
        pk_l_db = max(-90.0, 20.0 * float(np.log10(pk_l_lin + 1e-9)))
        pk_r_db = max(-90.0, 20.0 * float(np.log10(pk_r_lin + 1e-9)))

        # Silence gate: true digital zero settles cleanly to 0.
        if pk_l_lin < 1e-6 and pk_r_lin < 1e-6:
            self._last_bands = [0.0] * SPEC_BANDS
            return EMPTY_FRAME

        # --- 2. Single 4096-pt Hann rFFT (takes ~0.1 ms in float32) ---
        mono = 0.5 * (win[:, 0] + win[:, 1])
        if n < SPEC_N:
            pad = np.zeros(SPEC_N, dtype=np.float32)
            pad[SPEC_N - n:] = mono
            spec_in = pad
        else:
            spec_in = mono[-SPEC_N:]
        mags = np.abs(np.fft.rfft(spec_in * _SPEC_WIN)) * _SPEC_WIN_SCALE
        idx, present = self._band_map(rate)
        bands = np.zeros(SPEC_BANDS, dtype=np.float32)
        np.maximum.at(bands, idx, mags)
        db = 20.0 * np.log10(bands + 1e-7)
        db[~present] = -np.inf
        db = self._fill_gaps(db)
        db_t = db + _SPEC_TILT

        peak = float(db_t.max())
        if not np.isfinite(peak):
            peak = -120.0
        # Dynamics-preserving gentle reference envelope:
        # fast upward capture on loud transients, very slow downward
        # release so quiet verses actually drop relative to choruses.
        agc = float(self.agc_db)
        if peak > agc:
            agc = peak + 5.0
        else:
            agc = max(peak + 5.0, agc - 0.18)
        self.agc_db = agc
        # Dynamic window: 60 dB below reference ceiling.
        floor = agc - 60.0
        v = np.clip((db_t - floor) / 60.0, 0.0, 1.0)
        bands_list = v.tolist()
        self._last_bands = bands_list

        # --- 3. 3-band musical energies for Silk Horizon ---
        # Band 0..34 (~20..250 Hz), 35..70 (~250..3.2 kHz), 71..95 (3.2..20k)
        low = float(np.mean(v[:35]))
        mid = float(np.mean(v[35:71]))
        high = float(np.mean(v[71:]))
        # Scale by actual acoustic loudness so whisper-quiet passages stay calm
        loud = max(_db_to_norm(rms_l_db, -62.0),
                   _db_to_norm(rms_r_db, -62.0))
        dyn = 0.25 + 0.75 * loud

        return VisualizerFrame(
            bands=bands_list,
            rms_l=_db_to_norm(rms_l_db),
            rms_r=_db_to_norm(rms_r_db),
            peak_l=_db_to_norm(pk_l_db),
            peak_r=_db_to_norm(pk_r_db),
            peak_l_db=pk_l_db,
            peak_r_db=pk_r_db,
            low=min(1.0, low * dyn),
            mid=min(1.0, mid * dyn),
            high=min(1.0, high * dyn),
        )
