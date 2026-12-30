"""64-bit EQ: RBJ biquad bank, Parametric(6) & Graphic(10/15) share it.

All arithmetic is numpy float64 (AGENTS.md §5).  Coefficients come from
the RBJ Audio-EQ Cookbook; the response curve is computed analytically
from the bilinear-transform coefficients and verified against FFT in
tests.  (scipy is used as the professional LTI filter runner — same
float64 coefficients, battle-tested direct-form II transposed, run via
``signal.sosfilt`` over the SECOND-ORDER-SECTIONS array along axis 0.)

Thread contract (final-audit round): EQState is edited on the GUI
thread (EQ page) and read on the audio thread (every chunk).  A
generation counter makes that safe: every UI edit ``bump()``s it, and
BiquadBank.process REBUILDS coefficients the moment the generation
moved — a slider moved mid-playback is audible on the next block,
with clean (un-clipping) filter state.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from dataclasses import dataclass, field

import numpy as np
from scipy import signal

BAND_TYPES = ("peaking", "lowshelf", "highshelf", "highpass", "lowpass")

# Graphic fader centers: measured ISO-style grids (31Hz..16kHz).
GRAPHIC_10 = [31.5, 63, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]
GRAPHIC_15 = [31.5, 50, 80, 125, 200, 315, 500, 800, 1000, 1600,
              2500, 4000, 6300, 10000, 16000]  # ISO 1/3 octave pts
GRAPHIC_Q = 1.41


@dataclass
class Band:
    kind: str = "peaking"
    freq: float = 1000.0
    gain_db: float = 0.0
    q: float = 1.0
    enabled: bool = True


def biquad(kind: str, f0: float, gain_db: float, q: float,
           rate: float) -> tuple[float, float, float, float, float]:
    """RBJ cookbook coefficients: (b0,b1,b2,a1,a2) normalised a0=1."""
    f0 = min(max(f0, 10.0), rate * 0.45)
    w0 = 2.0 * math.pi * f0 / rate
    cw, sw = math.cos(w0), math.sin(w0)
    alpha = sw / (2.0 * max(q, 0.05))
    A = 10.0 ** (gain_db / 40.0)
    if kind == "peaking":
        b0, b1, b2 = 1 + alpha * A, -2 * cw, 1 - alpha * A
        a0, a1, a2 = 1 + alpha / A, -2 * cw, 1 - alpha / A
    elif kind == "lowshelf":
        s = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1) - (A - 1) * cw + s)
        b1 = 2 * A * ((A - 1) - (A + 1) * cw)
        b2 = A * ((A + 1) - (A - 1) * cw - s)
        a0 = (A + 1) + (A - 1) * cw + s
        a1 = -2 * ((A - 1) + (A + 1) * cw)
        a2 = (A + 1) + (A - 1) * cw - s
    elif kind == "highshelf":
        s = 2.0 * math.sqrt(A) * alpha
        b0 = A * ((A + 1) + (A - 1) * cw + s)
        b1 = -2 * A * ((A - 1) + (A + 1) * cw)
        b2 = A * ((A + 1) + (A - 1) * cw - s)
        a0 = (A + 1) - (A - 1) * cw + s
        a1 = 2 * ((A - 1) - (A + 1) * cw)
        a2 = (A + 1) - (A - 1) * cw - s
    elif kind == "highpass":
        b0, b1, b2 = (1 + cw) / 2, -(1 + cw), (1 + cw) / 2
        a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
    elif kind == "lowpass":
        b0, b1, b2 = (1 - cw) / 2, 1 - cw, (1 - cw) / 2
        a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
    else:
        raise ValueError(kind)
    return (b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0)


@dataclass
class EQState:
    """Editable EQ document (persisted as JSON in QSettings).

    batch2: ``bypass`` is the USER's intent and is persisted;
    ``forced_bypass`` is a runtime-only override set while the ALSA
    bit-perfect engine rules — switching back to Desktop must NEVER
    erase what the user themselves had bypassed.  ``gen`` + ``lock()``
    make GUI-thread edits safely visible to the audio thread
    (BiquadBank.process watches the generation)."""

    enabled: bool = False
    bypass: bool = False             # user intent (persisted)
    forced_bypass: bool = False      # Pure Direct runtime override
    mode: str = "parametric"         # parametric | graphic
    bands: list[Band] = field(default_factory=list)
    graphic: dict[str, list[float]] = field(  # gains per band set
        default_factory=lambda: {"10": [0.0] * 10, "15": [0.0] * 15})
    graphic_n: int = 10
    preamp_db: float = 0.0           # -12..+6 output trim (UI bar)
    gen: int = field(default=0, repr=False, compare=False)
    _lock: threading.Lock = field(default_factory=threading.Lock,
                                 repr=False, compare=False)

    def lock(self) -> threading.Lock:
        """Guard for GUI-side mutations of bands/graphic/preamp."""
        return self._lock

    def bump(self) -> None:
        """Call after ANY edit of the document: the audio-side
        BiquadBank rebuilds on the next processed block."""
        with self._lock:
            self.gen += 1

    def effective_bypass(self) -> bool:
        return bool(self.bypass or self.forced_bypass)

    def parametric_defaults(self) -> None:
        if not self.bands:
            self.bands = [
                Band("peaking", 100.0, 0.0, 0.9),
                Band("peaking", 300.0, 0.0, 1.0),
                Band("peaking", 1000.0, 0.0, 1.0),
                Band("peaking", 3000.0, 0.0, 1.0),
                Band("peaking", 8000.0, 0.0, 0.9),
                Band("highshelf", 12000.0, 0.0, 0.7),
            ]

    def to_json(self) -> str:
        return json.dumps({
            "enabled": self.enabled, "mode": self.mode,
            "bypass": self.bypass,
            "graphic_n": self.graphic_n,
            "preamp_db": self.preamp_db,
            "graphic": {k: list(v) for k, v in self.graphic.items()},
            "bands": [b.__dict__ for b in self.bands],
        })

    @staticmethod
    def from_json(text: str) -> EQState:
        try:
            d = json.loads(text)
        except (ValueError, TypeError):
            d = {}
        st = EQState()
        st.enabled = bool(d.get("enabled", False))
        # persisted USER bypass survives app restarts (batch2);
        # forced_bypass is intentionally never stored
        st.bypass = bool(d.get("bypass", False))
        st.mode = d.get("mode", "parametric")
        st.graphic_n = int(d.get("graphic_n", 10))
        st.preamp_db = float(d.get("preamp_db", 0.0))
        for k in ("10", "15"):
            if k in d.get("graphic", {}):
                want = 10 if k == "10" else 15
                vals = [float(x) for x in d["graphic"][k]][:want]
                st.graphic[k] = vals + [0.0] * (want - len(vals))
        if d.get("bands"):
            st.bands = [Band(**{kk: bv[kk] for kk in
                                ("kind", "freq", "gain_db", "q",
                                 "enabled") if kk in bv})
                        for bv in d["bands"]]
        st.parametric_defaults()
        return st


# --------------------------------------------------------------------
# On-disk USER presets (batch7): unlimited named saves.
# One JSON file per preset under <config>/eq_presets/ — the old UI
# had a single "Custom (saved)" slot every save overwrote (user:
# "毎回上書きではなく複数保存"、Load は一覧から選択).
# Metadata carries the DISPLAY name verbatim (filenames are only
# sanitized); loading replaces the live EQState fields IN PLACE so
# the Player/engine's shared reference keeps working.
# --------------------------------------------------------------------
PRESET_SUB = "eq_presets"


def presets_dir(cfg_dir: str) -> str:
    d = os.path.join(cfg_dir, PRESET_SUB)
    os.makedirs(d, exist_ok=True)
    return d


def safe_preset_file(name: str) -> str:
    """Filesystem-safe base name; the display name itself is kept
    in the JSON, so this only needs to stay readable."""
    keep = [c if (c.isalnum() or c in " -_.()") else "_"
            for c in (name or "").strip()]
    s = "".join(keep).strip().strip(".") or "preset"
    return s[:80]


def save_preset(cfg_dir: str, name: str, state: EQState,
                kind: str = "parametric") -> str:
    """Write a NEW file (never overwrites an existing preset —
    duplicate display names get a ' (n)' suffix on disk). Returns
    the stored file name."""
    d = presets_dir(cfg_dir)
    base = safe_preset_file(name)
    fname = base + ".json"
    n = 2
    while os.path.exists(os.path.join(d, fname)):
        fname = f"{base} ({n}).json"
        n += 1
    meta = {
        "name": (name or "").strip() or base,
        "kind": kind,
        "saved_ts": time.strftime("%Y-%m-%d %H:%M"),
        "state": json.loads(state.to_json()),
    }
    tmp = os.path.join(d, fname + ".tmp")
    final = os.path.join(d, fname)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=1)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, final)
    return fname


def list_presets(cfg_dir: str) -> list[dict]:
    """All presets, newest first; corrupt files are skipped."""
    out: list[dict] = []
    try:
        names = os.listdir(presets_dir(cfg_dir))
    except OSError:
        return out
    for fn in names:
        if not fn.endswith(".json"):
            continue
        try:
            with open(os.path.join(presets_dir(cfg_dir), fn),
                      encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict) or "state" not in meta:
            continue
        out.append({
            "file": fn,
            "name": str(meta.get("name") or fn),
            "kind": str(meta.get("kind") or ""),
            "saved_ts": str(meta.get("saved_ts") or ""),
        })
    out.sort(key=lambda r: r["saved_ts"], reverse=True)
    return out


def load_preset_state(cfg_dir: str, fname: str) -> EQState | None:
    path = os.path.join(presets_dir(cfg_dir), os.path.basename(
        fname))
    try:
        with open(path, encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    return EQState.from_json(json.dumps(meta.get("state") or {}))


def delete_preset(cfg_dir: str, fname: str) -> bool:
    try:
        os.remove(os.path.join(presets_dir(cfg_dir),
                               os.path.basename(fname)))
        return True
    except OSError:
        return False


def apply_state_into(dst: EQState, src: EQState) -> None:
    """Copy the document fields of ``src`` onto the LIVE state
    ``dst`` (Player/engine hold dst — replacing the object would
    orphan them). forced_bypass (runtime) is never touched."""
    with dst.lock():
        dst.enabled = src.enabled
        dst.bypass = src.bypass
        dst.mode = src.mode
        dst.graphic_n = src.graphic_n
        dst.preamp_db = src.preamp_db
        dst.bands = [Band(b.kind, b.freq, b.gain_db, b.q, b.enabled)
                     for b in src.bands]
        dst.graphic = {k: list(v) for k, v in src.graphic.items()}
        dst.parametric_defaults()
        dst.gen += 1


class BiquadBank:
    """Applies the active EQ chain to float64 audio (state kept across
    chunks for gapless playback).

    batch2: the sections are a SciPy-standard second-order-sections
    array — rows ``[b0, b1, b2, a0, a1, a2]`` — and the filtering is
    ``scipy.signal.sosfilt(..., axis=0)`` over the TIME axis (no
    per-chunk transpose games).  Coefficients are rebuilt whenever
    the EQState generation moves, so live editing on the EQ page is
    heard immediately."""

    def __init__(self, state: EQState):
        self.state = state
        self._zi: np.ndarray | None = None
        self._sos: np.ndarray | None = None
        self._sos_rate: float = 0.0
        self._gen: int = -1          # forced first _ensure = build

    @property
    def active(self) -> bool:
        return bool(self.state.enabled
                    and not self.state.effective_bypass())

    def reset(self) -> None:
        self._zi = None
        self._sos = None
        self._gen = -1

    def _sections(self, rate: float) -> np.ndarray:
        rows: list[list[float]] = []
        if self.state.mode == "graphic":
            centers = (GRAPHIC_10 if self.state.graphic_n == 10
                       else GRAPHIC_15)
            gains = self.state.graphic.get(
                str(self.state.graphic_n), [0.0] * len(centers))
            for f0, g in zip(centers, gains, strict=False):
                if abs(g) < 1e-6:
                    continue
                b0, b1, b2, a1, a2 = biquad("peaking", f0, g,
                                            GRAPHIC_Q, rate)
                rows.append([b0, b1, b2, 1.0, a1, a2])
        else:
            for b in self.state.bands:
                if not b.enabled or b.kind not in BAND_TYPES:
                    continue
                if b.kind in ("highpass", "lowpass"):
                    bq = biquad(b.kind, b.freq, 0.0, b.q, rate)
                else:
                    bq = biquad(b.kind, b.freq, b.gain_db, b.q, rate)
                rows.append([bq[0], bq[1], bq[2], 1.0, bq[3], bq[4]])
        if not rows:
            return np.zeros((0, 6), dtype=np.float64)
        return np.asarray(rows, dtype=np.float64)

    def _ensure(self, rate: float) -> None:
        if self._sos is None or self._sos_rate != rate or \
                self._gen != self.state.gen:
            with self.state.lock():
                gen = self.state.gen
                self._sos = self._sections(rate)
            self._sos_rate = rate
            self._gen = gen
            self._zi = None          # a changed filter must not keep
            #                     old internal state across the edit

    def _preamp_lin(self) -> float:
        return 10.0 ** (self.state.preamp_db / 20.0)

    def process(self, samples: np.ndarray, rate: float) -> np.ndarray:
        """float64 (frames, ch) -> float64, filtering along TIME
        (axis 0) via one sosfilt call with persistent zi state."""
        if not self.active or samples.size == 0:
            self.reset()
            return samples
        pre = self._preamp_lin()
        self._ensure(rate)
        assert self._sos is not None
        if len(self._sos) == 0:
            if pre != 1.0:
                return samples * pre
            return samples
        ch = samples.shape[1]
        if (self._zi is None or self._zi.shape !=
                (len(self._sos), ch, 2)):
            self._zi = np.zeros((len(self._sos), ch, 2),
                                dtype=np.float64)
        x = np.ascontiguousarray(samples, dtype=np.float64)
        out, zi = signal.sosfilt(self._sos, x, axis=0, zi=self._zi)
        self._zi = zi
        if pre != 1.0:
            out = out * pre
        return out

    def response_db(self, freqs: np.ndarray, rate: float) -> np.ndarray:
        """Analytic magnitude response of the chain (curve drawing).
        Reads the SAME SOS rows the DSP runs — curve and sound can
        never disagree anymore."""
        self._ensure(rate)
        db = np.zeros_like(freqs, dtype=np.float64)
        if self.active:
            db += self.state.preamp_db
        if self._sos is None:
            return db
        z = np.exp(-2j * np.pi * freqs / rate)
        z2 = z * z
        for row in self._sos:
            num = row[0] + row[1] * z + row[2] * z2
            den = row[3] + row[4] * z + row[5] * z2
            with np.errstate(divide="ignore"):
                db += 20.0 * np.log10(np.abs(num / den) + 1e-30)
        return db

