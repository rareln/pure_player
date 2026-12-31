"""Playback controller: queue / shuffle / repeat / gapless CUE slicing,
two output modes (Pure Direct ALSA exclusive, Desktop PipeWire+EQ)."""
from __future__ import annotations

import gc
import os
import random
import subprocess
import sys
import threading
import time

import numpy as np
from PySide6.QtCore import QObject, Signal

from pure_player.core import (
    cd_drive,
    cd_network,
    decoder,
    dsd_dop,
    optimizer,
    riff_wav,
)
from pure_player.core.audio_cache import (
    _RawPcmCache as _RawPcmCache,
)
from pure_player.core.audio_cache import (
    _WavCache as _WavCache,
)
from pure_player.core.audio_tap import (
    EMPTY_FRAME,
    AudioSyncTap,
    VisualizerFrame,
)
from pure_player.core.audio_tap import (
    SPEC_BANDS as SPEC_BANDS,
)
from pure_player.core.backends.base import (
    OutputDevice,
    auto_pick_device,
    detect_dac,
    is_macos,
    pulse_sinks,
)
from pure_player.core.backends.null_output import NullOutput
from pure_player.core.backends.qt_output import QtSinkOutput
from pure_player.core.dsp_eq import BiquadBank, EQState
from pure_player.core.models import TrackRef
from pure_player.core.settings import Settings


def _auto_cache_mb() -> int:
    """LRU budget by convention: 20% of RAM (clamped to 512MB..8GB);
    4GB when the probe fails.  Mac Phase 1: /proc/meminfo on Linux,
    `sysctl -n hw.memsize` (bytes) on macOS — identical ratio and
    limits, converted to the same kB unit before the same formula."""
    try:
        if sys.platform == "darwin":
            res = subprocess.run(["sysctl", "-n", "hw.memsize"],
                                 capture_output=True, text=True,
                                 timeout=5)
            kb = int((res.stdout or "").strip()) // 1024
            return max(512, min(8192, kb // 100 // 5))
        with open("/proc/meminfo") as fh:
            for ln in fh:
                if ln.startswith("MemTotal:"):
                    kb = int(ln.split()[1])
                    return max(512, min(8192, kb // 100 // 5))
    except (OSError, ValueError, IndexError,
            subprocess.TimeoutExpired):
        pass
    return 4096


class Player(QObject):
    trackChanged = Signal(object)        # TrackRef | None
    stateChanged = Signal(str)          # stopped|playing|paused
    playStarted = Signal()              # sync notify on play() launch
    positionChanged = Signal(float, float)   # pos_sec, dur_sec
    # (user rule round 25): the header renders IN / OUT / DAC as
    # three separate live chips — the backend's `path_parts()` is
    # the single source, recomputed on playback start/stop, mode or
    # device change, and EQ bypass.
    pathChanged = Signal()
    cacheChanged = Signal()    # v1.5.1: RAM cache usage changed (keeps header & Settings in sync)
    errorRaised = Signal(str)
    queueChanged = Signal()
    icyChanged = Signal(str)   # radio Now Playing (round 42)

    REPEAT_OFF, REPEAT_ALL, REPEAT_ONE = 0, 1, 2

    def __init__(self, settings: Settings, eq_state: EQState):
        super().__init__()
        self.settings = settings
        self.eq_state = eq_state
        self.bank = BiquadBank(eq_state)
        self.dac_name, self.alsa_devices = detect_dac()
        # explicit device chosen in the output selector (round 35,
        # "" = auto/priority_dac). The standby path AND the real
        # engine must follow it, not just the combo label.
        self.device_override = ""
        # batch4 (System Capture self-loopback guard): while Route
        # All System Audio is ON the OS default sink is our OWN
        # virtual sink — MainWindow pins the Desktop engine's output
        # to the physical DAC's QAudioDevice description here, and
        # the engine then refuses any default fallback (allow_default
        # =False).  "" = normal (default-sink) behaviour.
        self.qt_device_desc = ""
        # Phase 2A-2: coreaudio rows KEEP their kind (the selectors
        # and auto-pick rules key on it — squashing them into
        # "alsa-hw" hid every Mac device behind ALSA semantics).
        self.devices = (
            [OutputDevice(
                d.id, d.name,
                "coreaudio" if d.kind == "coreaudio" else "alsa-hw",
                bool(getattr(d, "is_default", False)),
                int(getattr(d, "transport", 0) or 0))
             for d in self.alsa_devices]
            + pulse_sinks())
        self.queue: list[TrackRef] = []
        self.shuffle = False
        self.repeat = self.REPEAT_OFF
        self._order: list[int] = []
        self._order_pos = 0
        self.mode = settings.get("output_mode", "desktop")
        self.volume = 0.8
        self.optimize = bool(settings.get("optimize", True))
        # sub-switches (Settings ▸ SysOptimizer); OS limits are still
        # probed live, so a disabled OS privilege degrades gracefully
        self.opt_rt = bool(settings.get("opt_rt", True))
        self.opt_mlock = bool(settings.get("opt_mlock", True))
        self.opt_baloo = bool(settings.get("opt_baloo", True))
        # Phase 2D-3 (macOS only): playback sleep-suppression via
        # `caffeinate -d -i -w <pid>`.  The guard itself re-checks
        # sys.platform at every call — Linux never spawns it.
        self.opt_caf = bool(settings.get("opt_caf", True))
        # v1.5.0 / v1.6.0 Audiophile Pure Direct switches
        self.opt_gc_pause = bool(settings.get("opt_gc_pause", True))
        self.pure_silence_mode = bool(
            settings.get("pure_silence_mode", True))
        self.ultra_silence_mode = bool(
            settings.get("ultra_silence_mode", False))
        self.ca_isolated_engine = bool(
            settings.get("ca_isolated_engine", True))
        self.preload_policy = str(
            settings.get("preload_policy", "before_play") or "before_play")
        # FFT tap gate: defaults True for standalone Player tests;
        # MainWindow turns it ON only when COVER VIEW is visible and
        # Pure Silence is not active (zero wasted FFTs during playback).
        self.spectrum_enabled = True
        self.sleep_guard = optimizer.SleepGuard()
        self.backend = None
        # callable (QCoreApplication.processEvents) driven from the
        # audio thread: a QAudioSink created here needs THIS thread to
        # dispatch its events or it silently pulls nothing (measured)
        self.pump = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._ctrl_evt = threading.Event()   # wakes Direct RAM monitor
        self._seek_to: float | None = None
        mb = int(self.settings.get("audio_cache_mb", 0))
        if mb <= 0:
            mb = _auto_cache_mb()
        self._image_cache = _WavCache(mb << 20, on_change=self._emit_cache_changed)
        self._raw_cache = _RawPcmCache(mb << 20, on_change=self._emit_cache_changed)
        self._direct_handed_off = False
        self._direct_staged_key = ""
        self._direct_staged_queue: list[str] = []
        self._direct_active_hint = False
        self._queue_order_gen = 0
        self._eng_preloaded: set[str] = set()
        self._prefetch: dict[str, threading.Event] = {}
        self._fit_cache: dict[str, bool] = {}
        # round 48: continuous background preload of the queue
        # (up to the RAM cap; LRU frees played tracks meanwhile)
        self._pl_evt = threading.Event()
        self._pl_thread: threading.Thread | None = None
        # phase3B-3: the track the user asked for wins against
        # the background RAM prefetch. _pl_active_key marks the
        # remote download currently in flight; _pl_abort cuts it
        # off the moment playback wants that drive slot (stop /
        # shutdown / a switch to a different uncached track).
        self._pl_abort = threading.Event()
        self._pl_active_key: str | None = None
        # v1.6.8: time-synchronized lock-minimal audio ring tap —
        # audio thread only copies samples (zero FFT on audio thread);
        # UI analyzes the exact window currently reaching the DAC.
        self._audio_tap = AudioSyncTap()
        # round 51 Audio CD: set by MainWindow to the CDManager; it
        # answers cd: pseudo-paths (local /dev/srX and remote HTTP)
        # exactly like this class's .wav RAM pipeline
        self.cd_source = None
        # round 52: live CddaReader streams (path → reader).  The
        # drive reads ~4× faster than the play head consumes, so
        # playback starts from a ~2 s buffer while the same reader
        # keeps filling RAM; the completed array lands in the LRU.
        self._cd_readers: dict = {}
        self._seek_lock = threading.Lock()
        self.current: TrackRef | None = None
        self.pos_sec = 0.0
        self.live = False            # radio mode
        self.sink_host = None        # SinkHost on GUI thread (set by UI)
        # batch2 (final code audit): one control lock for every
        # cross-thread decision (thread liveness vs stop, restart /
        # switch / seek requests) and one state lock for the queue /
        # order / CDDA-reader tables shared with UI and preload.
        self._ctl = threading.Lock()
        self._mtx = threading.RLock()
        self._user_stopped = False   # stop() (vs running out of queue)
        self._gapless = False        # same backend/bank continues
        self._out_sig = None         # (kind, dev, rate, ch, bits)
        self._suspended_hw = None    # sink we suspended for hw:
        self._baloo_suspended = False
        self._engine = None  # "alsa"|"coreaudio"|"qt"|"null" open時
        self._alsa_failed = False    # pure-mode open failed → fallback
        self._pf = 0                 # live decode-prefetch threads
        self._dims_cache: dict[str, tuple[int, int]] = {}
        # Pure Direct is bit-perfect BY DEFINITION: the user's EQ
        # intent (eq_state.bypass, persisted) stays untouched, the
        # forced flag only overrides it while the ALSA engine rules.
        self.eq_state.forced_bypass = (self.mode == "pure")

    def set_audio_cache_mb(self, mb: int) -> None:
        """Round 46: the Settings ▸ Audio Output RAM limit applies
        immediately (the LRU cap is re-read on every eviction).
        Round 48: raising the cap must also resume the preload.
        batch2: LOWERING the cap evicts (and munlocks) at once, and
        with the m-lock privilege off nothing may keep a pin."""
        self.settings.set("audio_cache_mb", int(mb))
        self._image_cache.set_max(int(mb) << 20)
        self._raw_cache.set_max(int(mb) << 20)
        if self.backend is not None and hasattr(self.backend, "configure"):
            try:
                self.backend.configure(cache_mb=int(mb))
            except Exception:
                pass
        try:
            from pure_player.core.backends import engine_client as ec
            if ec._ENGINE_SINGLETON is not None:
                ec._ENGINE_SINGLETON.set_cache_mb(int(mb))
        except Exception:
            pass
        self._enforce_cache_budget(prefer_raw=self.mode == "pure")
        self._fit_cache.clear()
        if not (self.optimize and self.opt_mlock):
            self._image_cache.unlock_all()
        self._preload_kick()

    def _engine_bridge(self):
        """Return the live isolated C-engine bridge if active, else None."""
        b = getattr(self.backend, "_bridge", None)
        if b is not None and callable(getattr(b, "cache_stats", None)):
            if getattr(b, "is_alive", True):
                return b
        try:
            from pure_player.core.backends import engine_client as ec
            if (ec._ENGINE_SINGLETON is not None
                    and ec._ENGINE_SINGLETON.is_alive):
                return ec._ENGINE_SINGLETON
        except Exception:
            pass
        return None

    def _engine_cache_stats(self, poll: bool = True) -> tuple[int, int, int]:
        """Return (usage_bytes, cap_bytes, entries) for the isolated C engine.
        When `poll=False`, uses the non-blocking cached snapshot so GUI
        refresh timers and Settings opens never stall on socket IPC."""
        if not poll:
            eng = self._engine_bridge()
            if eng is not None:
                fn = getattr(eng, "cached_stats", None)
                if callable(fn):
                    try:
                        return fn()
                    except Exception:
                        return 0, 0, 0
        if self.backend is not None and callable(
                getattr(self.backend, "engine_cache_stats", None)):
            try:
                return self.backend.engine_cache_stats()
            except Exception:
                return 0, 0, 0
        eng = self._engine_bridge()
        if eng is not None:
            try:
                return eng.cache_stats()
            except Exception:
                return 0, 0, 0
        return 0, 0, 0

    def _trim_engine_cache(self, limit_bytes: int) -> None:
        eng = self._engine_bridge()
        if eng is None:
            return
        lim = max(0, int(limit_bytes))
        try:
            if lim <= 0 and callable(getattr(eng, "clear_cache", None)):
                eng.clear_cache()
            elif callable(getattr(eng, "trim_cache_bytes", None)):
                eng.trim_cache_bytes(lim)
            elif callable(getattr(eng, "clear_cache", None)):
                eng.clear_cache()
        except Exception:
            pass

    def clear_ram_cache(self) -> None:
        """v1.6.5: Flush all RAM caches (Python float64/raw + isolated C
        engine) on user request from Settings ▸ Audio Output."""
        self._image_cache.clear()
        self._raw_cache.clear()
        self._eng_preloaded.clear()
        self._fit_cache.clear()
        eng = self._engine_bridge()
        if eng is not None and callable(getattr(eng, "clear_cache", None)):
            try:
                eng.clear_cache()
            except Exception:
                pass
        self._emit_cache_changed()

    def _enforce_cache_budget(self, prefer_raw: bool = True,
                              prefer_engine: bool = False) -> None:
        """Keep combined (_image_cache + _raw_cache + C-engine) usage <=
        audio_cache_mb so total RAM never exceeds the user's cap."""
        cap = self._image_cache.max
        eng_u, _eng_cap, _eng_n = self._engine_cache_stats()
        total = self._image_cache.usage() + self._raw_cache.usage() + eng_u
        if total <= cap:
            return
        if prefer_engine:
            rem = max(0, cap - eng_u)
            self._image_cache.trim_to(max(0, rem - self._raw_cache.usage()))
            if self._image_cache.usage() + self._raw_cache.usage() + eng_u > cap:
                self._raw_cache.trim_to(max(0, rem - self._image_cache.usage()))
            py_u = self._image_cache.usage() + self._raw_cache.usage()
            if py_u + eng_u > cap:
                self._trim_engine_cache(max(0, cap - py_u))
            return
        if prefer_raw:
            self._image_cache.trim_to(
                max(0, cap - self._raw_cache.usage() - eng_u))
            if self._image_cache.usage() + self._raw_cache.usage() + eng_u > cap:
                self._trim_engine_cache(
                    max(0, cap - self._image_cache.usage()
                        - self._raw_cache.usage()))
                eng_u, _, _ = self._engine_cache_stats()
            if self._image_cache.usage() + self._raw_cache.usage() + eng_u > cap:
                self._raw_cache.trim_to(
                    max(0, cap - self._image_cache.usage() - eng_u))
        else:
            self._raw_cache.trim_to(
                max(0, cap - self._image_cache.usage() - eng_u))
            if self._image_cache.usage() + self._raw_cache.usage() + eng_u > cap:
                self._trim_engine_cache(
                    max(0, cap - self._image_cache.usage()
                        - self._raw_cache.usage()))
                eng_u, _, _ = self._engine_cache_stats()
            if self._image_cache.usage() + self._raw_cache.usage() + eng_u > cap:
                self._image_cache.trim_to(
                    max(0, cap - self._raw_cache.usage() - eng_u))

    def release_pins(self) -> None:
        """SysOptimizer m-lock switch went OFF mid-session: release
        every held mlock immediately (the buffers stay cached)."""
        self._image_cache.unlock_all()

    # ---------- RAM preload (round 48) ----------
    def _emit_cache_changed(self) -> None:
        try:
            self.cacheChanged.emit()
        except RuntimeError:
            pass

    def cache_status(self, poll_engine: bool = True) -> dict:
        """Live bytes/entries for the Settings readout and the
        header • RAM: suffix (includes isolated C engine cache when live)."""
        c = self._image_cache
        r = self._raw_cache
        eng_u, _eng_cap, eng_n = self._engine_cache_stats(poll=poll_engine)
        return {"usage": c.usage() + r.usage() + eng_u, "cap": c.max,
                "entries": c.count() + r.count() + eng_n,
                "locked": c.locked_count()}

    def _queue_has_cd(self) -> bool:
        """True when the playing track or remaining queue holds any Audio CD
        pseudo-path (cd:). Audio CDs cannot use album-wide before_play preload
        so they must keep sequential background RAM caching even in Pure Direct."""
        with self._mtx:
            cur = self.current
            if cur is not None and (cur.file_path or "").startswith("cd:"):
                return True
            q = self.queue
            order = self._order
            pos = self._order_pos
            for idx in order[pos:]:
                if 0 <= idx < len(q):
                    if (q[idx].file_path or "").startswith("cd:"):
                        return True
        return False

    def _preload_kick(self) -> None:
        """Re-arm the preload worker (queue change, new track or a
        raised RAM cap).  v1.5.0/v1.6.0: in Pure Direct with 'before_play'
        or 'track_only' policy, suppress background disk I/O while music
        is playing so storage/memory bus spikes never disturb DAC playback.
        Audio CDs (cd:) are excluded from before_play album preload, so they
        always keep sequential RAM caching active."""
        if (self.mode == "pure"
                and self.preload_policy in ("before_play", "track_only")
                and self.is_running()
                and not self._queue_has_cd()):
            return
        self._pl_evt.set()
        t = self._pl_thread
        if t is None or not t.is_alive():
            self._pl_thread = threading.Thread(
                target=self._preload_worker, daemon=True)
            self._pl_thread.start()

    # --- phase3B-3: current-track-wins helpers ----------------------
    def _ref_key(self, ref) -> str | None:
        """RAM key of a TrackRef's audio — identical window math
        to _next_preload_job / _load_wav so the keys compare."""
        try:
            path = ref.file_path
        except AttributeError:
            return None
        if not path:
            return None
        s0 = int(ref.start_sample or 0)
        s1 = self._norm_end(ref.end_sample)
        if (s0 or s1) and self._whole_fits(path):
            s0, s1 = 0, None
        return self._wkey(path, s0, s1)

    def _ref_blocks_preload(self, ref) -> bool:
        """Single-ref view of the gate: True when this track is a
        REMOTE cd: pseudo-path still missing from the RAM LRU."""
        if ref is None:
            return False
        try:
            path = ref.file_path
        except AttributeError:
            return False
        if not path or not path.startswith("cd:") or \
                path.startswith("cd:local:"):
            return False
        return self._image_cache.get(path) is None

    def _current_blocks_preload(self) -> bool:
        """True while the requested track is a REMOTE cd: pseudo-
        path still missing from the RAM LRU: its own fetch owns
        the share and the drive, so the background chain must not
        fire a second parallel GET (the drive serialises them
        anyway and every later track pays the wait twice).

        phase3B-3: BOTH views gate — ``self.current`` (what the
        play thread is serving) and ``_current_item()`` (what the
        queue position points at right after play_at / next_track
        / set_queue, before ``_loop_once`` republishes
        ``current``).  Checking only ``current`` left a micro
        window where a prefetch for ANOTHER track restarted."""
        with self._mtx:
            cur = self.current
            item = self._current_item()
        return self._ref_blocks_preload(cur) or \
            self._ref_blocks_preload(item)

    def _stop_prefetch(self, target_key: str | None) -> None:
        """Cut off an in-flight background download UNLESS it is
        exactly what the new playback wants — then its result is
        awaited and reused via the _prefetch event instead of
        paying the drive read twice."""
        with self._mtx:
            active = self._pl_active_key
        if active is not None and active != target_key:
            self._pl_abort.set()
            # re-arm the worker: the gate + the abort-flag clear
            # happen under the lock inside _preload_worker, so a
            # switch racing in there cannot be swallowed
            self._pl_evt.set()

    @staticmethod
    def _is_direct_dec_ref(ref: TrackRef) -> bool:
        kind = (getattr(ref.fmt, "kind", "") or "").lower()
        return (not getattr(ref.fmt, "is_dsd", False)
                and kind in decoder.DIRECT_DECODE_PCM_KINDS)

    @staticmethod
    def _est_raw_decoded_bytes(ref: TrackRef) -> int:
        """Accurate expanded PCM byte estimate for non-WAV tracks so RAM
        budget checks never mistake compressed MP3/FLAC file sizes for
        their 10-15x larger decoded PCM footprint."""
        rate = int(getattr(ref.fmt, "rate", 0) or 44100)
        ch = int(getattr(ref.fmt, "channels", 0) or 2)
        kind = (getattr(ref.fmt, "kind", "") or "").lower()
        bits = int(getattr(ref.fmt, "bits", 0) or 0)
        if kind in decoder.LOSSY_DIRECT_PCM_KINDS:
            bps = ch * 3
        elif bits <= 16:
            bps = ch * 2
        elif bits <= 24:
            bps = ch * 3
        else:
            bps = ch * 4
        dur = float(getattr(ref, "duration", 0.0)
                    or getattr(ref.fmt, "duration", 0.0) or 0.0)
        if dur > 0:
            return int(dur * rate) * bps
        try:
            fsize = os.path.getsize(ref.file_path)
        except OSError:
            fsize = 0
        mult = 12 if kind in decoder.LOSSY_DIRECT_PCM_KINDS else 2
        return max(fsize * mult, 32 << 20)

    def _next_preload_job(self):
        """First not-yet-cached track window AFTER the current
        position (playback order), but only while its bytes fit
        the RAM LRU as-is — the cap is never exceeded.  Radio /
        stream pseudo-paths are skipped.

        v1.6.7: On macOS Pure Direct (background mode), also supports
        non-WAV tracks (FLAC / MP3 / M4A / ALAC) using expanded PCM byte
        estimates so RAM budgets are respected accurately.

        phase3B-3: while the REQUESTED track is an uncached
        remote CD cut there is no second job at all — the play
        thread owns the only share GET (see
        _current_blocks_preload); queueing more behind an
        uncancellable drive read only doubles every later
        track's wait."""
        if self._current_blocks_preload():
            return None
        q = self.queue
        try:
            with self._mtx:
                order = list(self._order)
                pos = self._order_pos
        except Exception:
            return None
        cap = self._image_cache.max
        for idx in order[pos:]:
            try:
                r = q[idx]
                path = r.file_path
            except IndexError:
                continue
            if not path or path.startswith("http"):
                continue
            is_wav = path.lower().endswith(".wav")
            is_nonwav_raw = (
                not is_wav and not path.startswith("cd:")
                and self.mode == "pure" and is_macos()
                and self._is_direct_dec_ref(r)
            )
            if not is_wav and not is_nonwav_raw:
                continue
            s0 = int(r.start_sample or 0) if is_wav else 0
            s1 = self._norm_end(r.end_sample) if is_wav else None
            if is_wav and (s0 or s1) and self._whole_fits(path):
                s0, s1 = 0, None     # share ONE decoded image
            key = self._wkey(path, s0, s1)
            raw_mode = (self.mode == "pure" and is_macos()
                        and not path.startswith("cd:"))
            if raw_mode:
                rkey = f"raw:{key}"
                if self._raw_cache.get(rkey) is not None or \
                        rkey in self._prefetch or key in self._prefetch:
                    continue
            elif self._image_cache.get(key) is not None or \
                    key in self._prefetch:
                continue
            try:
                if is_nonwav_raw:
                    size = self._est_raw_decoded_bytes(r)
                    if size > max(64 << 20, self._raw_cache.max // 2):
                        continue
                elif path.startswith("cd:"):
                    if self.cd_source is None:
                        continue
                    if path.startswith("cd:local:"):
                        # round 52: an in-flight CddaReader already
                        # IS the preload for this track; and ONE
                        # drive answers ONE reader (concurrent
                        # cdparanoia on the same tray EIO'd in
                        # measurement) — the chain continues from
                        # each reader's on_done
                        with self._mtx:
                            if path in self._cd_readers:
                                continue
                            if any(ro.error is None and not ro.done
                                   for ro in
                                   list(self._cd_readers.values())):
                                return None
                    else:
                        # phase3B-2 (remote RAM prefetch): a remote
                        # track arrives whole over HTTP, so the
                        # worker MAY cache it like a .wav — but the
                        # play thread owns the CURRENT track's fetch
                        # (never a second GET for the same track).
                        with self._mtx:
                            cur = self.current
                        if cur is not None and \
                                cur.file_path == path:
                            continue
                    size = self.cd_source.size_bytes(path) or 0
                    if not size:
                        continue
                elif s0 or s1:
                    # batch2: expanded-PCM math (frames × ch × 8),
                    # NOT ``getsize // 8`` — that unit-confused every
                    # 24/32-bit or stereo file (preload stopped far
                    # too early or overshot the cap)
                    total, ch = self._wav_dims(path)
                    end = total if s1 is None else min(s1, total)
                    size = max(0, end - s0) * ch * 8
                else:
                    size = self._expanded_bytes(path)
            except (OSError, ValueError):
                continue
            inflight = 0
            if self.cd_source is not None:
                with self._mtx:
                    readers = list(self._cd_readers.items())
                for p, ro in readers:
                    if ro.error is None and not ro.done:
                        try:
                            inflight += \
                                self.cd_source.size_bytes(p) or 0
                        except Exception:
                            continue
            eng_u, _, _ = self._engine_cache_stats()
            used_total = (self._image_cache.usage()
                          + self._raw_cache.usage() + eng_u)
            if used_total + size + inflight > cap:
                return None          # wait for the next track
            return key, path, s0, s1, (r if is_nonwav_raw else None)
        return None

    def _preload_worker(self) -> None:
        idle = 0
        while not self._stop.is_set() and idle < 20:
            if not self._pl_evt.wait(0.5):
                idle += 1
                continue
            idle = 0
            self._pl_evt.clear()
            while not self._stop.is_set():
                if self._current_blocks_preload():
                    # phase3B-3: the requested track owns the ONE
                    # allowed remote GET right now.  Poll instead
                    # of exiting the inner loop: when that fetch
                    # finally lands nothing else re-arms this
                    # worker, and the chain must resume the exact
                    # moment the gate opens.
                    self._pl_evt.wait(0.25)
                    self._pl_evt.clear()
                    continue
                job = self._next_preload_job()
                if job is None:
                    break
                if len(job) == 5:
                    _key, path, s0, s1, nonwav_ref = job
                else:
                    _key, path, s0, s1 = job
                    nonwav_ref = None
                if path.startswith("cd:local:"):
                    # round 52: the CddaReader IS the preload —
                    # streaming into RAM right now, caching itself
                    # on completion (which kicks this worker again)
                    try:
                        self._start_cd_reader(path)
                    except Exception:
                        pass
                    continue
                # register the in-flight key so a track change to
                # THIS window waits and reuses our result instead
                # of re-decoding (zero re-paid decode on switching)
                remote = path.startswith("cd:")
                ev = threading.Event()
                if remote:
                    # phase3B-3: re-check the current-track gate
                    # and clear the abort flag UNDER the lock a
                    # track switch raises it under — a switch
                    # racing in here must not be swallowed. The
                    # remote download then listens to _pl_abort,
                    # not just _stop, so switching tracks cuts
                    # it off within milliseconds.
                    with self._mtx:
                        if self._stop.is_set() or \
                                self._current_blocks_preload() or \
                                self._pl_active_key is not None:
                            break
                        self._pl_active_key = _key
                        self._pl_abort.clear()
                self._prefetch[_key] = ev
                if remote:
                    self._emit_cache_changed()
                try:
                    if (self.mode == "pure" and is_macos() and not remote):
                        rkey = f"raw:{_key}"
                        if self._raw_cache.get(rkey) is None:
                            if nonwav_ref is not None:
                                max_b = max(64 << 20, self._raw_cache.max // 2)
                                raw = decoder.decode_to_raw_int(
                                    path, nonwav_ref.fmt,
                                    max_bytes=max_b, abort=self._stop)
                            else:
                                raw = riff_wav.decode_raw_int(path, s0, s1)
                            if raw is not None:
                                self._raw_cache.put(rkey, raw)
                                self._enforce_cache_budget(prefer_raw=True)
                    elif self._image_cache.get(_key) is None:
                        self._decode_to_cache(
                            path, s0, s1,
                            abort=self._pl_abort if remote
                            else self._stop)
                except Exception:
                    pass
                finally:
                    self._prefetch.pop(_key, None)
                    if remote:
                        with self._mtx:
                            if self._pl_active_key == _key:
                                self._pl_active_key = None
                        self._emit_cache_changed()
                    ev.set()

    # ---------- queue control ----------
    def set_queue(self, items: list[TrackRef], start: int = 0) -> None:
        with self._mtx:
            self.queue = list(items)
            self._rebuild_order()
            start_ref = None
            if self.queue:
                idx = min(max(int(start), 0), len(self.queue) - 1)
                try:
                    self._order_pos = self._order.index(idx)
                except ValueError:
                    self._order_pos = idx
                start_ref = self.queue[self._order[self._order_pos]]
            self._queue_order_gen += 1
        if start_ref is not None and self.is_running():
            # phase3B-3: the newly requested track wins over any
            # remote download still in flight for another window
            self._stop_prefetch(self._ref_key(start_ref))
        self.queueChanged.emit()
        # user rule round 17: double-clicking another track / pressing
        # another album's jacket play-mark WHILE playing must start
        # that track immediately — flag the running loop to skip the
        # current track now (it re-reads the fresh queue/position)
        with self._ctl:
            self._gapless = False
            self._direct_handed_off = False
            self._direct_staged_key = ""
            self._direct_staged_queue.clear()
            was_paused = self._pause.is_set()
            self._pause.clear()
            b_resume = self.backend if was_paused else None
            if self._thread and self._thread.is_alive():
                self._switch = True
                self._ctrl_evt.set()
        if b_resume is not None:
            try:
                b_resume.resume()
            except Exception:
                pass

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def append_queue(self, items: list[TrackRef]) -> None:
        with self._mtx:
            self.queue.extend(items)
            self._rebuild_order()
        self.queueChanged.emit()

    # ---------- Play Queue panel edits (round 38) ----------
    # The worker re-reads _current_item() at every track boundary,
    # so list edits from the UI thread take effect at the next track
    # — exactly the existing set_queue/append pattern. The position
    # pointer is remapped to the (possibly moved) playing track so
    # the current playback never breaks or skips to the wrong song.
    def current_queue_index(self) -> int:
        """Queue-list index of the playing track (-1 when none)."""
        with self._mtx:
            if 0 <= self._order_pos < len(self._order):
                return int(self._order[self._order_pos])
        return -1

    def active_queue_index(self) -> int:
        """Queue-list index of the actively playing or paused track
        (-1 when stopped / idle)."""
        with self._ctl:
            live = bool(self._thread and self._thread.is_alive()
                        and not self._stop.is_set())
        if not live:
            return -1
        return self.current_queue_index()

    def is_paused(self) -> bool:
        """True when playback is actively paused (running, not stopping)."""
        with self._ctl:
            return bool(self._thread and self._thread.is_alive()
                        and not self._stop.is_set()
                        and self._pause.is_set())

    def _anchor_to(self, old_cur: int, new_cur: int) -> None:
        """Rebuild the play order after a queue mutation and keep
        the position pointer on the track that was playing before
        (new_cur = where it ended up; -1: it left the queue → the
        successor takes its place)."""
        self._rebuild_order()
        n = len(self.queue)
        if n == 0:
            self._order_pos = 0
            return
        if 0 <= new_cur < n:
            try:
                self._order_pos = self._order.index(new_cur)
            except ValueError:
                self._order_pos = min(self._order_pos, n - 1)
        else:
            # playing track removed: stay at the same position, which
            # now holds its successor (REPEAT/next semantics intact)
            self._order_pos = min(self._order_pos, n - 1)

    def insert_queue(self, at: int, items: list[TrackRef]) -> None:
        """Insert at an EXACT position (Play Queue drop-line,
        round 38) — not a simple append."""
        items = list(items)
        if not items:
            return
        with self._mtx:
            at = max(0, min(int(at), len(self.queue)))
            self.queue[at:at] = items
            cur = self.current_queue_index()
            new_cur = (cur + len(items)
                       if cur >= at and cur >= 0 else cur)
            self._anchor_to(cur, new_cur)
            self._queue_order_gen += 1
        self._ctrl_evt.set()
        self.queueChanged.emit()

    def remove_queue(self, rows) -> None:
        with self._mtx:
            cur = self.current_queue_index()
            rm = sorted({int(r) for r in rows if 0 <= int(r) <
                         len(self.queue)}, reverse=True)
            for i in rm:
                del self.queue[i]
            if cur < 0:
                self._anchor_to(cur, cur)
            elif cur in rm:
                # the playing row left the queue: its SUCCESSOR now
                # occupies the same position — keep the pointer there;
                # with no successor (it was the last row) park it just
                # past the end so the running track ends gracefully
                self._rebuild_order()
                n = len(self.queue)
                if n and self._order_pos < n:
                    pass
                else:
                    self._order_pos = n
            else:
                self._anchor_to(
                    cur, cur - sum(1 for i in rm if i < cur))
            self._queue_order_gen += 1
        self._ctrl_evt.set()
        self.queueChanged.emit()

    def move_queue_block(self, src, dst: int) -> None:
        """Reorder inside the queue (Play Queue D&D, round 38):
        block move with the classic stable-list mapping; the playing
        track follows its block so playback never changes."""
        with self._mtx:
            rows = sorted({int(s) for s in src if 0 <= int(s) <
                           len(self.queue)})
            if not rows:
                return
            moved = [self.queue[i] for i in rows]
            for i in reversed(rows):
                del self.queue[i]
            d = int(dst) - sum(1 for i in rows if i < dst)
            d = max(0, min(d, len(self.queue)))
            self.queue[d:d] = moved
            cur = self.current_queue_index()
            if cur < 0:
                self._anchor_to(cur, cur)
            elif cur in rows:
                self._anchor_to(cur, d + rows.index(cur))
            else:
                shifted = cur - sum(1 for i in rows if i < cur)
                new = (shifted + len(rows)
                       if shifted >= d else shifted)
                self._anchor_to(cur, new)
            self._queue_order_gen += 1
        self._ctrl_evt.set()
        self.queueChanged.emit()

    def sync_queue_order(self, items: list[TrackRef]) -> None:
        """Replace queue order from an actively playing playlist without
        interrupting the currently playing track."""
        items = list(items)
        with self._mtx:
            old_cur = self.current_queue_index()
            cur_ref = (self.queue[old_cur]
                       if 0 <= old_cur < len(self.queue) else self.current)
            self.queue = items
            new_cur = -1
            if cur_ref is not None:
                cur_tid = int(getattr(cur_ref, "track_id", 0) or 0)
                cur_fp = os.path.normpath(cur_ref.file_path or "") \
                    if cur_ref.file_path else ""
                cur_st = int(getattr(cur_ref, "start_sample", 0) or 0)
                for idx, r in enumerate(items):
                    if cur_tid and int(getattr(r, "track_id", 0) or 0) == cur_tid:
                        new_cur = idx
                        break
                    rfp = os.path.normpath(r.file_path or "") \
                        if r.file_path else ""
                    if (cur_fp and rfp == cur_fp
                            and int(getattr(r, "start_sample", 0) or 0) == cur_st):
                        new_cur = idx
                        break
            self._anchor_to(old_cur, new_cur)
            self._queue_order_gen += 1
        self._ctrl_evt.set()
        self.queueChanged.emit()

    def clear_queue(self) -> None:
        with self._mtx:
            self.queue = []
            self._order = []
            self._order_pos = 0
            self._queue_order_gen += 1
        self._ctrl_evt.set()
        self.queueChanged.emit()

    def set_shuffle(self, on: bool) -> None:
        """Toggle shuffle safely while keeping the currently playing track
        anchored and invalidating any pre-staged Direct RAM next slot."""
        flag = bool(on)
        with self._mtx:
            if self.shuffle == flag:
                return
            cur_idx = (self._order[self._order_pos]
                       if 0 <= self._order_pos < len(self._order)
                       else -1)
            self.shuffle = flag
            self._rebuild_order()
            if cur_idx >= 0 and self._order:
                try:
                    self._order_pos = self._order.index(cur_idx)
                except ValueError:
                    self._order_pos = 0
            self._queue_order_gen += 1
        self._ctrl_evt.set()

    def set_repeat(self, mode: int) -> None:
        """Update repeat mode (0=OFF, 1=ALL, 2=ONE) and re-evaluate any
        pre-staged Direct RAM next track."""
        m = int(mode) % 3
        with self._mtx:
            if self.repeat == m:
                return
            self.repeat = m
            self._queue_order_gen += 1
        self._ctrl_evt.set()

    def stage_session(self, refs: list[TrackRef], index: int = 0,
                      pos_sec: float = 0.0) -> TrackRef | None:
        """Restore a saved queue, track index, and seek position in standby
        without starting playback or claiming the DAC."""
        if not refs:
            return None
        with self._mtx:
            self.queue = list(refs)
            self._order = list(range(len(self.queue)))
            idx = max(0, min(int(index), len(self.queue) - 1))
            self._order_pos = idx
            cur = self.queue[idx]
            self.current = cur
            dur = float(getattr(cur, "duration", 0.0) or 0.0)
            pos = max(0.0, float(pos_sec or 0.0))
            if dur > 0.0:
                pos = min(pos, dur)
            self.pos_sec = pos
            self.dur_sec = dur
            self._seek_to = pos if pos > 0.5 else None
        self.queueChanged.emit()
        return cur

    def play_at(self, idx: int) -> None:
        """Play the queue index immediately (double-click / Play
        Now in the Play Queue panel, round 38)."""
        with self._mtx:
            if not self.queue:
                return
            idx = max(0, min(int(idx), len(self.queue) - 1))
            self._rebuild_order()
            try:
                self._order_pos = self._order.index(idx)
            except ValueError:
                self._order_pos = idx
            tgt = self.queue[self._order[self._order_pos]]
        # phase3B-3: the requested track wins over any remote
        # download still in flight for a different window
        self._stop_prefetch(self._ref_key(tgt))
        with self._ctl:
            self._gapless = False
            self._direct_handed_off = False
            self._direct_staged_key = ""
            self._direct_staged_queue.clear()
            was_paused = self._pause.is_set()
            self._pause.clear()
            b_resume = self.backend if was_paused else None
            if self._thread and self._thread.is_alive():
                if self._stop.is_set():
                    self._restart = True
                else:
                    self._switch = True
                self._seek_to = 0.0
                self._ctrl_evt.set()
        if b_resume is not None:
            try:
                b_resume.resume()
            except Exception:
                pass
        if not (self._thread and self._thread.is_alive()):
            self.play()

    def _rebuild_order(self) -> None:
        self._order = list(range(len(self.queue)))
        if self.shuffle:
            random.shuffle(self._order)

    # ---------- cover-view audio tap (v1.6.8 time-synced) ----------
    @property
    def _spec_agc(self) -> float:
        return self._audio_tap.agc_db

    @_spec_agc.setter
    def _spec_agc(self, val: float) -> None:
        self._audio_tap.agc_db = float(val)

    def is_audible(self) -> bool:
        """True while the worker is actively producing samples
        (thread alive, not stopping, not paused) — the visualizer's
        gate; stopped/paused decays cleanly to zero."""
        t = self._thread
        return bool(t is not None and t.is_alive()
                    and not self._stop.is_set()
                    and not self._pause.is_set())

    def _output_latency_sec(self) -> float:
        """Current output backend latency (sec) for time-aligned UI visuals."""
        b = self.backend
        if b is None:
            return 0.0
        fn = getattr(b, "latency_seconds", None)
        if callable(fn):
            try:
                return float(fn())
            except Exception:
                return 0.0
        return 0.0

    def _spectrum_tap(self, chunk, rate: float) -> None:
        """Audio-thread tap: copies L/R samples into the fixed ring buffer.

        Zero FFT work on the audio thread so playback stability and
        dropout immunity are never compromised.
        """
        if not self.spectrum_enabled:
            return
        try:
            self._audio_tap.push(chunk, rate)
        except Exception:
            pass

    def visualizer_frame(self) -> VisualizerFrame:
        """Return a time-aligned VisualizerFrame (bands, L/R meters, 3-band)."""
        if not self.spectrum_enabled:
            return EMPTY_FRAME
        try:
            lat = self._output_latency_sec() if self.is_audible() else 0.0
            return self._audio_tap.analyze(latency_sec=lat)
        except Exception:
            return EMPTY_FRAME

    def spectrum(self) -> list[float]:
        """Current 96 log-band levels 0..1 (backwards-compatible API)."""
        if not self.spectrum_enabled:
            return list(self._audio_tap._last_bands)
        return self.visualizer_frame().bands

    def queue_progress(self) -> tuple[int, int]:
        """Return (1-based current index, total queue length) for UI context."""
        with self._mtx:
            total = len(self._order)
            if total <= 0:
                return (0, 0)
            pos = min(max(self._order_pos, 0), total - 1)
            return (pos + 1, total)

    def next_track_ref(self) -> TrackRef | None:
        """Preview of the next track in playback order (for COVER VIEW UP NEXT)."""
        with self._mtx:
            n = len(self._order)
            if n <= 0:
                return None
            if self.repeat == self.REPEAT_ONE:
                idx = self._order[min(max(self._order_pos, 0), n - 1)]
                return self.queue[idx] if 0 <= idx < len(self.queue) else None
            nxt = self._order_pos + 1
            if nxt >= n:
                if self.repeat == self.REPEAT_ALL and n > 1:
                    nxt = 0
                else:
                    return None
            idx = self._order[nxt]
            return self.queue[idx] if 0 <= idx < len(self.queue) else None

    def play(self, at: int | None = None) -> None:
        with self._mtx:
            if not self.queue:
                return
            if at is not None:
                idx = min(max(int(at), 0), len(self.queue) - 1)
                if len(self._order) != len(self.queue):
                    self._rebuild_order()
                try:
                    self._order_pos = self._order.index(idx)
                except ValueError:
                    self._order_pos = idx
            if not 0 <= self._order_pos < len(self._order):
                self._order_pos = 0
        with self._ctl:
            # stop() only flags the worker; right after STOP the old
            # thread may still sit in an uninterruptible decode of a
            # large WAV (measured: join(1.0) cannot outlast it, so
            # PLAY/SHUFFLE right after STOP did nothing). Request a
            # restart at thread end instead.  The liveness check and
            # the restart request happen under ONE lock with the
            # worker's exit decision (batch2: the unguarded version
            # raced thread-exit).
            if self._thread and self._thread.is_alive():
                if self._stop.is_set():
                    self._restart = True
                if self._pause.is_set():
                    self._pause.clear()
                    b = self.backend
                    if b is not None:
                        try:
                            b.resume()
                        except Exception:
                            pass
                    self._ctrl_evt.set()
                self._user_stopped = False
                return
            self._stop.clear()
            self._restart = False
            self._user_stopped = False
            self._gapless = False
            self._thread = threading.Thread(target=self._loop,
                                            daemon=True)
            self._thread.start()
        self.playStarted.emit()

    def toggle_pause(self) -> None:
        with self._ctl:
            alive = bool(self._thread and self._thread.is_alive()
                         and not self._stop.is_set())
            b = self.backend
        if alive:
            if self._pause.is_set():
                self._pause.clear()
                if b is not None:
                    try:
                        b.resume()
                    except Exception:
                        pass
                if self._caf_wanted():
                    # Phase 2D-3: resumed playback re-arms the
                    # macOS sleep-suppression (no double-spawn).
                    self.sleep_guard.start()
                self._ctrl_evt.set()
                self.stateChanged.emit("playing")
            else:
                self._pause.set()
                if b is not None:
                    try:
                        b.pause()
                    except Exception:
                        pass
                # paused = not playing — release the sleep assertion
                self.sleep_guard.stop()
                self._ctrl_evt.set()
                self.stateChanged.emit("paused")
        else:
            self.play()

    def stop(self) -> None:
        with self._ctl:
            self._stop.set()
            self._restart = False   # cancel a pending post-STOP restart
            self._gapless = False
            self._direct_handed_off = False
            self._user_stopped = True
            was_paused = self._pause.is_set()
            self._pause.clear()
            b_resume = self.backend if was_paused else None
        self._ctrl_evt.set()
        # phase3B-3: STOP must also cut an in-flight remote
        # CD download — the play path checks _stop itself, the
        # background chain checks _pl_abort (both are set here).
        self._pl_abort.set()
        self._pl_evt.set()
        if b_resume is not None:
            try:
                b_resume.resume()
            except Exception:
                pass
        self.sleep_guard.stop()     # Phase 2D-3: idempotent reap
        self._audio_tap.reset()
        self.stateChanged.emit("stopped")

    def seek(self, sec: float) -> None:
        # batch2: lower bound only — the per-track loops clamp to
        # the actual sample/second range (total samples / duration)
        self._audio_tap.reset()
        with self._seek_lock:
            self._seek_to = max(0.0, float(sec))
        self._ctrl_evt.set()

    def _take_seek(self) -> float | None:
        with self._seek_lock:
            val = self._seek_to
            self._seek_to = None
            return val

    def next_track(self, auto: bool = False) -> None:
        if not self.queue:
            return
        # measured bug: the backend is already torn down when this is
        # called after a natural end → the old `and self.backend` test
        # fell through and skipped to the next track despite REPEAT ONE
        if self.repeat == self.REPEAT_ONE and auto:
            self._seek_to = 0.0
            return
        with self._mtx:
            n = len(self.queue)
            if not 0 <= self._order_pos < n:
                self._order_pos = n - 1      # +1 below wraps to 0
            # batch2 (unified end decision): with REPEAT_OFF the
            # pass ENDS at the end of the order — in shuffle order
            # too (the old ``% n`` wrapped forever, i.e. an endless
            # loop despite repeat=OFF).  REPEAT_ALL still wraps.
            self._order_pos += 1
            if self._order_pos >= n:
                if self.repeat == self.REPEAT_ALL:
                    self._order_pos = 0
                else:
                    self._stop.set()
                    self._ctrl_evt.set()
                    return
            nxt = self.queue[self._order[self._order_pos]]
            self._seek_to = 0.0
        if not auto or self.is_running():
            # phase3B-3: the requested next track wins over any
            # remote download still in flight for another window
            self._stop_prefetch(self._ref_key(nxt))
        with self._ctl:
            self._gapless = False
            if not auto:
                self._direct_handed_off = False
            # force track switch by killing current stream:
            self._switch = True
            self._ctrl_evt.set()
        self._start_if_idle()

    def prev_track(self) -> None:
        if self.pos_sec > 3.0 and not self.live:
            self.seek(0.0)
            return
        if not self.queue:
            return
        with self._mtx:
            n = len(self.queue)
            if not 0 <= self._order_pos < n:
                self._order_pos = 0         # -1 below wraps to last
            if self.shuffle:
                self._order_pos = (self._order_pos - 1) % n
            else:
                self._order_pos = max(0, self._order_pos - 1)
            prv = self.queue[self._order[self._order_pos]]
            self._seek_to = 0.0
        # phase3B-3: same current-track-wins rule as NEXT
        self._stop_prefetch(self._ref_key(prv))
        with self._ctl:
            self._gapless = False
            self._direct_handed_off = False
            self._switch = True
            self._ctrl_evt.set()
        self._start_if_idle()

    def _start_if_idle(self) -> None:
        """Conventional behavior: NEXT/PREV while nothing is playing
        (user stopped or a previous session ended) must actually
        start playback at the new position."""
        if self._thread is None or not self._thread.is_alive():
            self.play()

    _switch = False
    _restart = False

    # ---------- mode / device ----------
    def set_mode(self, mode: str) -> None:
        if mode == self.mode and not (mode == "pure" and self._alsa_failed):
            return
        with self._ctl:
            self.mode = mode
            self.settings.set("output_mode", mode)
            self._gapless = False
            self._alsa_failed = False
            # batch2: Pure Direct FORCES bit-perfect (no DSP) while it
            # rules, but only through ``forced_bypass`` — the user's
            # own EQ intent (``eq_state.bypass``, persisted in the EQ
            # JSON) must survive a Pure→Desktop round trip untouched.
            self.eq_state.forced_bypass = (mode == "pure")
            if mode != "pure" and not gc.isenabled():
                gc.enable()
            # measured (user report round 26): switching to ALSA while
            # playing kept the OLD PipeWire backend running — the
            # header still showed "OUT: PipeWire". The switch must
            # take effect immediately: _switch breaks the write loop
            # and the outer loop re-plays the SAME track (at the same
            # position) on the new engine (round 17 mechanism; live
            # streams cannot seek).
            if self._thread is not None and self._thread.is_alive() \
                    and not self._stop.is_set():
                if not self.live and self.pos_sec > 0.05:
                    self._seek_to = self.pos_sec
                self._direct_handed_off = False
                self._switch = True
                self._ctrl_evt.set()

    def set_device(self, dev_id: str) -> None:
        """Output selector choice (round 35): "" = auto again. The
        standby path (predict_path / _pick_alsa_dev) follows at once,
        and a RUNNING engine is re-opened on the new target live via
        the same _switch mechanism as set_mode (round 26) — the
        header DAC chip and the real output both follow immediately,
        idle or mid-play (user report: the selection changed nothing)."""
        self.device_override = (dev_id or "").strip()
        with self._ctl:
            self._gapless = False
            self._direct_handed_off = False
            self._alsa_failed = False
            if self._thread is not None and self._thread.is_alive() \
                    and not self._stop.is_set() \
                    and not self.live and self.backend is not None:
                if self.pos_sec > 0.05:
                    self._seek_to = self.pos_sec
                self._switch = True
                self._ctrl_evt.set()
        self.pathChanged.emit()

    def set_volume(self, lin: float) -> None:
        self.volume = min(max(lin, 0.0), 1.0)
        if self.backend is not None and hasattr(
                self.backend, "set_volume"):
            self.backend.set_volume(self.volume)

    # ---------- playback thread ----------
    def _current_item(self) -> TrackRef | None:
        with self._mtx:
            if 0 <= self._order_pos < len(self._order):
                return self.queue[self._order[self._order_pos]]
        return None

    def _loop(self) -> None:
        while True:
            self._loop_once()
            detached = None
            drain_on_close = False
            with self._ctl:
                restart = self._restart
                if restart:
                    self._restart = False
                    self._stop.clear()
                else:
                    # Detach backend references under _ctl, then run blocking
                    # drain/close/pactl OUTSIDE _ctl so GUI calls taking _ctl
                    # can never AB-BA deadlock with SinkHost.request_close().
                    drain_on_close = not self._user_stopped
                    detached = self._detach_backend_unlocked()
            if not restart:
                if detached is not None:
                    self._close_detached_backend(
                        detached, drain=drain_on_close)
                with self._ctl:
                    if self._restart:
                        self._restart = False
                        self._stop.clear()
                        continue
                # batch2: baloo resume is unconditional — the
                # opt_baloo sub-switch may have been switched OFF
                # mid-session; whatever we suspended we must undo
                # (skipped only when nothing was ever suspended).
                if self._baloo_suspended:
                    optimizer.baloo(False)
                    self._baloo_suspended = False
                # Phase 2D-3: unconditional reaper (same policy as
                # the baloo resume) — a started caffeinate child may
                # never outlive the playback thread.
                self.sleep_guard.stop()
                self._alsa_failed = False
                self.current = None
                self.pos_sec = 0.0
                self.stateChanged.emit("stopped")
                self.pathChanged.emit()
                self.positionChanged.emit(0.0, 0.0)
                return

    def _caf_wanted(self) -> bool:
        """True when the sleep guard SHOULD run right now:
        macOS-only machinery, master + sub-switch both on.
        (sys.platform is read at call time — the tests simulate
        darwin by patching it; the Linux path never starts a
        subprocess even if called by mistake.)"""
        return (sys.platform == "darwin" and self.optimize
                and self.opt_caf)

    def set_opt_caf(self, on: bool) -> None:
        """Settings ▸ SysOptimizer 「スリープ抑止」 switch: apply
        immediately — a live (unpaused) playback starts or stops
        the guard right away, otherwise it takes effect on the
        next play()."""
        self.opt_caf = bool(on)
        if not self.opt_caf:
            self.sleep_guard.stop()
            return
        with self._ctl:
            live = (self._thread is not None
                    and self._thread.is_alive()
                    and not self._stop.is_set()
                    and not self._pause.is_set())
        if live and self._caf_wanted():
            self.sleep_guard.start()

    def _loop_once(self) -> None:
        if self.optimize:
            if self.opt_rt:
                optimizer.try_realtime(80)
                if sys.platform == "darwin":
                    optimizer.try_macos_realtime_hint()
            if self.opt_baloo and not self._baloo_suspended:
                optimizer.baloo(True)
                self._baloo_suspended = True
            if sys.platform == "darwin" and self.opt_caf:
                # Phase 2D-3: display/system sleep stays suppressed
                # for the whole playback session (macOS ONLY — the
                # Linux branch never reaches this call).
                self.sleep_guard.start()
        gc_paused = False
        if self.mode == "pure" and self.optimize and self.opt_gc_pause:
            if gc.isenabled():
                gc.collect()
                gc.disable()
                gc_paused = True
        errors = 0
        try:
            while not self._stop.is_set():
                item = self._current_item()
                if item is None:
                    break
                self.current = item
                with self._ctl:
                    self._switch = False
                    gap = self._gapless
                    self._gapless = False
                    if self._seek_to not in (None, 0.0):
                        gap = False       # fresh start → clean filter
                        self._direct_handed_off = False
                if not gap:
                    self.bank.reset()
                self.trackChanged.emit(item)
                self._preload_kick()
                try:
                    self._play_item(item)
                    errors = 0
                except Exception as exc:      # skip track, keep playing
                    errors += 1
                    self._direct_handed_off = False
                    self.errorRaised.emit(
                        f"再生エラー（スキップ）: {exc}")
                    self._teardown_backend(drain=False)
                    if errors >= len(self.queue):
                        self.errorRaised.emit(
                            "全曲再生できませんでした: 停止")
                        self._stop.set()
                        self._ctrl_evt.set()
                        break
                    self.next_track(auto=True)
                    continue
                if self._stop.is_set():
                    break
                if not self._switch:
                    self.next_track(auto=True)
                    if not self._stop.is_set():
                        with self._ctl:
                            self._gapless = True
        finally:
            if gc_paused:
                gc.enable()

    def _detach_backend_unlocked(self):
        prev_engine = self._engine
        b = self.backend
        susp = self._suspended_hw
        self._out_sig = None
        self._engine = None
        self.backend = None
        self._suspended_hw = None
        if b is None and not susp:
            return None
        return (b, prev_engine, susp)

    def _close_detached_backend(self, detached, drain: bool = True) -> None:
        b, prev_engine, susp = detached
        dev = getattr(b, "device", None) if b is not None else None
        if b is not None:
            try:
                if drain:
                    b.drain()
                else:
                    drop = getattr(b, "drop", None)
                    if drop is not None:
                        drop()
            finally:
                b.close()
                if prev_engine == "coreaudio":
                    self._last_ca_close_ts = time.monotonic()
                    eng = getattr(b, "_bridge", None)
                    if (eng is not None
                            and getattr(eng, "is_isolated", False)
                            and not getattr(eng, "is_alive", True)):
                        self._eng_preloaded.clear()
                        self._emit_cache_changed()
        # releasing an ALSA-exclusive hw: must hand the device
        # back to PipeWire (resume the sink we suspended)
        dev_id = str(getattr(dev, "id", "") or "")
        target = dev_id if dev_id.startswith("hw:") else (susp or "")
        if target:
            from pure_player.core.backends.base import (
                suspend_sink_for_hw,
            )
            suspend_sink_for_hw(target, False)

    def _teardown_backend(self, drain: bool = True) -> None:
        """Close the live output.  batch2: ``drain`` flushes the
        remaining samples first (natural end of track/queue) vs an
        immediate ``drop()`` (user STOP / switch / seek-restart).
        Draining a PAUSED stream hangs until buffer_us elapsed
        (measured), and keeping a cut track's tail writes ghost
        audio into whatever starts next.  The PipeWire sink we
        suspended for an ``hw:`` open is always handed back."""
        with self._ctl:
            detached = self._detach_backend_unlocked()
        if detached is not None:
            self._close_detached_backend(detached, drain=drain)

    def _pick_alsa_dev(self):
        """Explicit output-selector choice first (round 35), then
        Settings ▸ Audio Output ▸ 優先 DAC ("" = auto), else the
        platform auto pick — USB-aware on both sides (ALSA name
        rules on Linux, AppleUSBAudioEngine UID rules on macOS via
        base.auto_pick_device, Phase 2A-2), finally the first card."""
        want = self.device_override or \
            str(self.settings.get("priority_dac", "") or "")
        if want:
            for d in self.alsa_devices:
                if d.id == want:
                    return d
        return auto_pick_device(self.alsa_devices) \
            or (self.alsa_devices[0] if self.alsa_devices
                else None)

    def predict_path(self) -> tuple[str, str]:
        """(OUT engine, DAC description) the player WOULD use right
        now (mode + selected device) — the header's standby display
        when nothing is playing.  v1.6.5: device names are omitted from
        the header DAC chip (shown in the footer selector & tooltip),
        so idle DAC shows '—' (with '[DSP active/bypassed]' in Desktop)."""
        if self.mode == "pure":
            if is_macos():
                dev = self._pick_alsa_dev()
                if dev is not None:
                    return ("Direct (Hog/Int)", "—")
                return ("Direct (Hog/Int)", "no CoreAudio device")
            dev = self._pick_alsa_dev()
            if dev is not None:
                return ("ALSA", "—")
            return ("ALSA", "no ALSA device")
        from pure_player.core.backends.qt_output import _shared_output_name
        return (_shared_output_name(), "—")

    def active_dac_label(self) -> str:
        """Human-readable physical DAC name (plus hw: id on Linux ALSA)
        for chip tooltips — never duplicated into the header DAC chip."""
        if self.backend is not None:
            dev = getattr(self.backend, "device", None)
            if self._engine == "coreaudio" and dev is not None:
                from pure_player.core.backends import coreaudio_output
                return coreaudio_output.short_device_name(dev.name)
            if self._engine == "alsa" and dev is not None:
                return f"{dev.name} ({dev.id}) [Bit-Perfect]"
            sdesc = getattr(self.backend, "sink_desc", "")
            if not sdesc and hasattr(self.backend, "_host"):
                hb = getattr(self.backend._host, "backend", None)
                sdesc = getattr(hb, "sink_desc", "") if hb is not None else ""
            if sdesc:
                from pure_player.core.backends.qt_output import (
                    _short_sink_name,
                )
                return _short_sink_name(sdesc)
        if self.mode == "pure":
            dev = self._pick_alsa_dev()
            if dev is None:
                return ""
            if is_macos():
                from pure_player.core.backends import coreaudio_output
                return coreaudio_output.short_device_name(dev.name)
            return f"{dev.name} ({dev.id})"
        from pure_player.core.backends.qt_output import (
            _short_sink_name,
            current_sink_name,
        )
        if is_macos() and getattr(self, "qt_device_desc", ""):
            return _short_sink_name(self.qt_device_desc)
        return current_sink_name()

    def _is_ultra_silence(self) -> bool:
        """v1.6.2: True when Pure Direct Ultra Silence is active (suppress
        periodic elapsed-time / seek-bar GUI updates across ALL local loops)."""
        return (bool(self.ultra_silence_mode)
                and self.mode == "pure" and not self.live)

    def _is_live_item(self, item: TrackRef | None) -> bool:
        """True when playback targets a live internet radio/HTTP stream
        (immune to transient ``self.live`` flag races on STOP->Radio)."""
        if self.live:
            return True
        if item is None:
            return False
        kind = (getattr(item.fmt, "kind", "") or "").lower()
        if kind in ("radio", "stream"):
            return True
        fp = str(getattr(item, "file_path", "") or "").lower()
        return fp.startswith(("http://", "https://"))

    def _output_sig(self, rate: int, ch: int,
                    item: TrackRef, *, dop: bool = False) -> tuple:
        """Identity of an openable output target.  Identical signature
        = the SAME engine/format → the live backend may be REUSED for
        the next track (gapless, batch2/H-08)."""
        raw_bits = int(getattr(item.fmt, "bits", 0) or 0)
        lossy_direct = (not raw_bits and (item.fmt.kind or "").lower()
                        in decoder.LOSSY_DIRECT_PCM_KINDS)
        bits = 24 if (dop or lossy_direct) else (raw_bits or 16)
        if self.mode == "pure" and not self._is_live_item(item):
            dev = self._pick_alsa_dev()
            kind = "coreaudio" if is_macos() else "alsa"
            return (kind, getattr(dev, "id", "") if dev else "",
                    rate, ch, bits)
        return ("qt", self.qt_device_desc or "", rate, ch)

    def _can_reuse_open_backend(self, sig: tuple, dop: bool = False,
                                *, live: bool = False) -> bool:
        """v1.5.0: allow seamless reuse across 16-bit <-> 24-bit tracks
        when the already-open physical stream (e.g. RME S32LE) matches
        engine/device/rate/channels and carries the new width losslessly."""
        if self.backend is None or self._out_sig is None:
            return False
        # Never stick to a silent NullOutput fallback across radio switches
        # (while keeping gapless reuse for local offscreen CI tests).
        if self._engine == "null" and live:
            return False
        if self._out_sig == sig:
            if dop:
                reuse_fn = getattr(self.backend, "can_reuse_for", None)
                return bool(reuse_fn and reuse_fn(24, dop=True))
            return True
        if len(sig) == 5 and len(self._out_sig) == 5:
            if sig[:4] == self._out_sig[:4]:
                reuse_fn = getattr(self.backend, "can_reuse_for", None)
                if callable(reuse_fn) and reuse_fn(sig[4], dop=dop):
                    return True
        return False

    def _make_output(self, rate: int, ch: int,
                     item: TrackRef, *, dop: bool = False,
                     defer_start: bool = False) -> object | None:
        live = self._is_live_item(item)
        sig = self._output_sig(rate, ch, item, dop=dop)
        if self._can_reuse_open_backend(sig, dop=dop, live=live):
            # If user changed CoreAudio I/O buffer size in Settings, reconfigure
            # in-place instead of reusing the old frame size silently.
            want_io = int(self.settings.get("ca_io_buffer_frames", 0))
            if (self._engine == "coreaudio"
                    and getattr(self.backend, "io_buffer_frames", want_io)
                    != want_io):
                pass
            else:
                prev_dop = bool(getattr(self.backend, "dop_active", False))
                if hasattr(self.backend, "set_source_bits") and len(sig) == 5:
                    self.backend.set_source_bits(sig[4])
                if hasattr(self.backend, "set_dop_mode"):
                    self.backend.set_dop_mode(dop)
                self._out_sig = sig
                if prev_dop != dop:
                    self.pathChanged.emit()
                return self.backend
        if self.backend is not None:
            # v1.5.0: in-place reconfigure on the SAME CoreAudio device
            # across sample-rate changes without releasing & re-acquiring
            # HogMode (prevents XMOS UAC2 / M2TECH hiFace Evo Two stalls).
            if (self._engine == "coreaudio"
                    and len(sig) == 5 and self._out_sig is not None
                    and len(self._out_sig) == 5
                    and sig[0] == "coreaudio"
                    and sig[:2] == self._out_sig[:2]
                    and callable(getattr(self.backend, "reconfigure", None))):
                self._direct_handed_off = False
                self._direct_staged_key = ""
                self._direct_staged_queue.clear()
                if hasattr(self.backend, "configure"):
                    self.backend.configure(
                        io_buffer_frames=int(
                            self.settings.get("ca_io_buffer_frames", 0)),
                        rate_settle_ms=int(
                            self.settings.get("ca_rate_settle_ms", 200)),
                        defer_start=defer_start,
                        cache_mb=self._raw_cache.max >> 20)
                if self.backend.reconfigure(rate, ch, sig[4]):
                    if hasattr(self.backend, "set_dop_mode"):
                        self.backend.set_dop_mode(dop)
                    if getattr(self.backend, "iokit_sleep_asserted", False):
                        self.sleep_guard.stop()
                    elif self._caf_wanted():
                        self.sleep_guard.start()
                    self._out_sig = sig
                    self._alsa_failed = False
                    self.eq_state.forced_bypass = True
                    self.pathChanged.emit()
                    return self.backend
            self._direct_handed_off = False
            self._direct_staged_key = ""
            self._direct_staged_queue.clear()
            self._teardown_backend(drain=not self._is_live_item(item))
        if self.mode == "pure" and not self._is_live_item(item):
            if is_macos():
                out = self._make_coreaudio_output(
                    sig, rate, ch, item, dop=dop, defer_start=defer_start)
                if out is not None:
                    return out
            else:
                from pure_player.core.backends.alsa_output import (
                    AlsaExclusiveOutput,
                )
                dev = self._pick_alsa_dev()
                if dev is not None:
                    buf = int(self.settings.get("pure_buffer_us",
                                               500000))
                    raw_bits = int(getattr(item.fmt, "bits", 0) or 0)
                    lossy_direct = (
                        not raw_bits and (item.fmt.kind or "").lower()
                        in decoder.LOSSY_DIRECT_PCM_KINDS)
                    req_bits = (
                        24 if (dop or lossy_direct) else (raw_bits or 16))
                    out = AlsaExclusiveOutput(dev, req_bits,
                                              buffer_us=buf)
                    from pure_player.core.backends.base import (
                        suspend_sink_for_hw,
                    )
                    suspend_sink_for_hw(dev.id, True)
                    self._suspended_hw = dev.id
                    ok = False
                    for i in range(12):
                        if out.open(rate, ch):
                            ok = True
                            break
                        if self._stop.is_set() or self._switch:
                            break
                        rc_open = int(getattr(out, "last_open_rc", 0) or 0)
                        if rc_open not in (0, -16):
                            break
                        if i == 3:
                            suspend_sink_for_hw(dev.id, True)
                        time.sleep(0.25)
                    if ok:
                        if hasattr(out, "set_dop_mode"):
                            out.set_dop_mode(dop)
                        self.backend = out
                        self._out_sig = sig
                        self._engine = "alsa"
                        self._alsa_failed = False
                        self.eq_state.forced_bypass = True
                        self.pathChanged.emit()
                        return out
                    suspend_sink_for_hw(dev.id, False)
                    self._suspended_hw = None
                self.errorRaised.emit(
                    "ALSA 排他出力を開けませんでした "
                    "（PipeWire 使用中か DAC 未接続の可能性）")
                self._alsa_failed = True
                self.eq_state.forced_bypass = False
        if dop:
            # Safety interlock: NEVER push DoP markers into shared/Qt sink!
            return None
        out = self._make_qt_output(rate, ch)
        if out is not None:
            self.pathChanged.emit()
        return out

    def _coreaudio_device_rates(self, dev_id: str) -> set[int]:
        """Reported hardware sample rates for a CoreAudio UID (empty = unknown)."""
        if not is_macos() or not dev_id:
            return set()
        try:
            from pure_player.core.backends import coreaudio_output as ca
            for d in ca.coreaudio_device_dicts():
                if str(d.get("id") or "") == dev_id:
                    rates = d.get("rates") or []
                    return {int(r) for r in rates if int(r) > 0}
        except Exception:
            pass
        return set()

    def _make_coreaudio_output(self, sig: tuple, rate: int, ch: int,
                               item: TrackRef, *, dop: bool = False,
                               defer_start: bool = False):
        """Pure Direct on macOS (Phase 2A-2 + v1.5.0 + v1.6.0 isolated engine)."""
        from pure_player.core.backends import coreaudio_output as ca
        from pure_player.core.backends import engine_client as ec
        dev = self._pick_alsa_dev()
        use_isolated = bool(self.ca_isolated_engine) and ec.is_engine_available()
        has_any_bridge = use_isolated or ca.is_bridge_available()
        if dev is None or not has_any_bridge:
            if dev is None:
                why = "出力デバイスが取得できません"
            else:
                why = ("libcoreaudio_bridge.dylib が未ビルド"
                       "（scripts/build_coreaudio_bridge.py）")
            self.errorRaised.emit(
                f"CoreAudio 排他出力を開けません（{why}） — "
                "共有出力へ切り替えます")
            self._alsa_failed = True
            self.eq_state.forced_bypass = False
            return None
        buf_ms = int(self.settings.get("pure_buffer_us",
                                       500000)) // 1000
        raw_bits = int(getattr(item.fmt, "bits", 0) or 0)
        lossy_direct = (not raw_bits and (item.fmt.kind or "").lower()
                        in decoder.LOSSY_DIRECT_PCM_KINDS)
        req_bits = 24 if (dop or lossy_direct) else (raw_bits or 16)
        cache_mb = max(128, self._raw_cache.max >> 20)
        if use_isolated:
            out = ca.CoreAudioOutput(
                dev, req_bits, buffer_ms=buf_ms,
                isolated_engine=True, cache_mb=cache_mb)
        else:
            out = ca.CoreAudioOutput(dev, req_bits, buffer_ms=buf_ms)
        if hasattr(out, "configure"):
            io_frames = int(self.settings.get("ca_io_buffer_frames", 0))
            settle_ms = int(self.settings.get("ca_rate_settle_ms", 200))
            out.configure(io_buffer_frames=io_frames,
                          rate_settle_ms=settle_ms,
                          defer_start=defer_start,
                          cache_mb=cache_mb)
        ok = out.open(rate, ch)
        if not ok and not (self._stop.is_set() or self._switch):
            err_s = str(getattr(out, "last_error", "") or "")
            # Retry once after short settle ONLY on transient HAL/Hog
            # collisions (-3 hog / -9 AudioDeviceStart), e.g. right after
            # releasing a shared QAudioSink or switching rates on XMOS DDCs.
            if any(tok in err_s for tok in ("(-3)", "(-9)", "AudioDeviceStart")):
                time.sleep(0.15)
                if not (self._stop.is_set() or self._switch):
                    ok = out.open(rate, ch)
        if ok:
            if hasattr(out, "set_dop_mode"):
                out.set_dop_mode(dop)
            # v1.6.0: Once native IOKit IOPMAssertion is active inside the
            # CoreAudio bridge/engine, release any external caffeinate child.
            if getattr(out, "iokit_sleep_asserted", False):
                self.sleep_guard.stop()
            self.backend = out
            self._out_sig = sig
            self._engine = "coreaudio"
            self._alsa_failed = False
            self.eq_state.forced_bypass = True
            self.pathChanged.emit()
            return out
        try:
            sys.stderr.write(
                f"[pure-player] CoreAudio Pure Direct open failed "
                f"(dev={dev.name!r} uid={dev.id!r} rate={rate} ch={ch} "
                f"bits={req_bits} isolated={use_isolated}): "
                f"{out.last_error}\n")
            sys.stderr.flush()
        except Exception:
            pass
        self.errorRaised.emit(
            "CoreAudio 排他出力を開けませんでした "
            f"（{out.last_error}） — 共有出力へ切り替えます")
        self._alsa_failed = True
        self.eq_state.forced_bypass = False
        return None

    def _reset_macos_audio_engine(self) -> bool:
        """Shut down any live isolated pure-audio-engine process so the macOS
        kernel immediately releases its CoreAudio HAL client session/HogMode.
        Returns True if a live engine process was shut down."""
        if not is_macos():
            return False
        stopped = False
        try:
            from pure_player.core.backends import engine_client as ec
            eng = ec._ENGINE_SINGLETON
            if eng is not None and eng.is_alive:
                stopped = True
            ec.shutdown_shared_engine()
        except Exception:
            pass
        if stopped:
            self._eng_preloaded.clear()
            self._emit_cache_changed()
        return stopped

    def _make_qt_output(self, rate: int, ch: int):
        try:
            if is_macos():
                dt = time.monotonic() - getattr(self, "_last_ca_close_ts", 0.0)
                if 0.0 <= dt < 0.50:
                    # Wait on the playback thread (never blocking GUI) after
                    # CoreAudio HogMode release + verified Mixable restore so
                    # coreaudiod's shared AUHAL mixer and QMediaDevices settle.
                    time.sleep(0.50 - dt)
            # batch4: while Route-All is active the OS default IS
            # the virtual sink — opening there would loop the
            # player's own output back into the capture input.  The
            # pinned physical-DAC description (set by MainWindow)
            # forbids the default fallback.
            desc = self.qt_device_desc or None
            # On macOS, qt_device_desc pins the user-selected DAC in Desktop
            # mode (preventing sound from falling back to built-in speakers);
            # allow_default stays True on macOS so unplugging the DAC degrades
            # safely instead of failing silent. On Linux Route-All, allow_default
            # stays False to prevent virtual-sink loopback.
            allow_default = (not self.qt_device_desc) or (
                sys.platform == "darwin")
            if getattr(self, "sink_host", None) is not None:
                from pure_player.core.backends.qt_output import (
                    RemoteSinkOutput,
                )
                out = RemoteSinkOutput(self.sink_host)
            else:
                out = QtSinkOutput(
                    self.devices[0] if self.devices else
                    OutputDevice("", "default", "sink"))
            opened = out.open(rate, ch, desc, allow_default=allow_default)
            if (not opened and is_macos()
                    and not (self._stop.is_set() or self._switch)):
                err_l = (out.last_error or "").lower()
                # If SinkHost already timed out (10 s) while the GUI thread
                # was busy inside CoreAudio, do NOT queue another blocking
                # open on top of it (prevents prolonged macOS beachball).
                if "timed out" not in err_l:
                    # On AudioOutputUnitStart EAGAIN (35) after Pure Direct,
                    # shut down the isolated pure-audio-engine process so the
                    # macOS kernel releases its CoreAudio HAL client session
                    # cleanly, wait for coreaudiod to settle, then retry ONCE.
                    was_eng = self._reset_macos_audio_engine()
                    try:
                        sys.stderr.write(
                            f"[pure-player] qt open failed "
                            f"({out.last_error}); "
                            f"engine_reset={was_eng}, retrying once\n")
                        sys.stderr.flush()
                    except Exception:
                        pass
                    time.sleep(0.60 if was_eng else 0.40)
                    if not (self._stop.is_set() or self._switch):
                        opened = out.open(
                            rate, ch, desc, allow_default=allow_default)
            if opened:
                out.set_volume(self.volume)
                self.backend = out
                self._out_sig = ("qt", desc or "", rate, ch)
                self._engine = "qt"
                return out
            if is_macos():
                try:
                    sys.stderr.write(
                        f"[pure-player] qt open fallback to NullOutput "
                        f"(rate={rate}, ch={ch}, desc={desc!r}, "
                        f"err={out.last_error})\n")
                    sys.stderr.flush()
                except Exception:
                    pass
            self.errorRaised.emit(out.last_error)
        except Exception as exc:
            self.errorRaised.emit(f"出力を開けません: {exc}")
        nb = NullOutput()
        if nb.open(rate, ch):
            self.backend = nb
            self._out_sig = ("qt", self.qt_device_desc or "", rate, ch)
            self._engine = "null"
            return nb
        return None

    def _play_item(self, item: TrackRef) -> None:
        if item.fmt.kind in ("radio", "stream") or \
                self.live and item.file_path.startswith("http"):
            self._play_stream(item)
        elif (self.mode == "pure" and not self.live
              and item.fmt.is_dsd
              and str(self.settings.get("dsd_mode", "pcm") or "pcm")
              == "dop"):
            if not self._try_play_dop(item):
                self._play_decoded(item)
        elif item.fmt.kind.startswith("wav"):
            if (self.mode == "pure" and not self.live
                    and not item.file_path.startswith("cd:")
                    and self._try_play_direct_raw(item)):
                return
            self._play_wav(item)
        elif item.fmt.kind == "cdda":
            if (self.mode == "pure" and not self.live
                    and self._try_play_cd_direct(item)):
                return
            if self._cd_streaming_ok(item.file_path):
                self._play_cdda(item)
            else:
                self._play_wav(item)
        elif item.fmt.is_dsd or item.fmt.kind in ("flac", "mp3", "m4a"):
            if (self.mode == "pure" and not self.live
                    and not item.fmt.is_dsd
                    and item.fmt.kind in decoder.DIRECT_DECODE_PCM_KINDS
                    and self._try_play_direct_raw(item)):
                return
            self._play_decoded(item)
        else:
            if (self.mode == "pure" and not self.live
                    and item.fmt.kind in decoder.DIRECT_DECODE_PCM_KINDS
                    and self._try_play_direct_raw(item)):
                return
            self._play_decoded(item)

    # ---------- v1.5.0 Direct RAM-to-DAC & DoP v1.1 ----------

    def _peek_next_item(self) -> TrackRef | None:
        """Next TrackRef that natural end would advance to (or None)."""
        if self.repeat == self.REPEAT_ONE:
            return self.current
        with self._mtx:
            n = len(self.queue)
            if n == 0 or not self._order:
                return None
            nxt_pos = self._order_pos + 1
            if nxt_pos >= n:
                if self.repeat == self.REPEAT_ALL:
                    nxt_pos = 0
                else:
                    return None
            idx = self._order[nxt_pos]
            if 0 <= idx < n:
                return self.queue[idx]
        return None

    def _raw_item_key(self, item: TrackRef, dop: bool = False) -> str:
        s0 = int(item.start_sample or 0)
        s1 = self._norm_end(item.end_sample)
        base = self._wkey(item.file_path, s0, s1)
        return f"dop:{base}" if dop else f"raw:{base}"

    def _load_raw_pcm(self, item: TrackRef,
                      *, dop: bool = False,
                      dst_format: str = "S32LE",
                      abort_check=None
                      ) -> riff_wav.RawPcm | None:
        """Load pure integer PCM (WAV / FLAC / MP3 / DoP) without float64."""
        path = item.file_path
        if not path or path.startswith(("http", "cd:")):
            return None
        key = self._raw_item_key(item, dop=dop)
        hit = self._raw_cache.get(key)
        if hit is not None:
            if not dop or hit.src_format == dst_format:
                return hit
        max_b = max(64 << 20, self._raw_cache.max // 2)
        if dop:
            raw = dsd_dop.encode_dop_file(
                path, dst_format=dst_format, max_bytes=max_b)
            if raw is not None:
                self._raw_cache.put(key, raw)
                self._enforce_cache_budget(prefer_raw=True)
            return raw
        if item.fmt.kind.startswith("wav"):
            s0 = int(item.start_sample or 0)
            s1 = self._norm_end(item.end_sample)
            if s0 or s1:
                whole_key = f"raw:{path}"
                whole = self._raw_cache.get(whole_key)
                if whole is None:
                    try:
                        fsize = os.path.getsize(path)
                    except OSError:
                        fsize = 0
                    if 0 < fsize <= self._raw_cache.max // 3:
                        whole = riff_wav.decode_raw_int(path, 0, None)
                        if whole is not None:
                            self._raw_cache.put(whole_key, whole)
                            self._enforce_cache_budget(prefer_raw=True)
                if whole is not None:
                    return whole.slice_frames(s0, s1)
            raw = riff_wav.decode_raw_int(path, s0, s1)
            if raw is not None:
                self._raw_cache.put(key, raw)
                self._enforce_cache_budget(prefer_raw=True)
            return raw
        if item.fmt.kind in decoder.LOSSLESS_PCM_KINDS:
            raw = decoder.decode_lossless_int(
                path, item.fmt, max_bytes=max_b,
                abort=self._stop, abort_check=abort_check)
            if raw is not None:
                self._raw_cache.put(key, raw)
                self._enforce_cache_budget(prefer_raw=True)
            return raw
        if item.fmt.kind in decoder.LOSSY_DIRECT_PCM_KINDS:
            raw = decoder.decode_to_raw_int(
                path, item.fmt, max_bytes=max_b,
                abort=self._stop, abort_check=abort_check)
            if raw is not None:
                self._raw_cache.put(key, raw)
                self._enforce_cache_budget(prefer_raw=True)
            return raw
        return None

    def hal_diag(self, poll: bool = False):
        """v1.7.0: Return latest CoreAudio HAL & zero-copy diagnostics."""
        from pure_player.core.backends.coreaudio_output import CaHalDiag
        b = self.backend
        if b is not None and callable(getattr(b, "hal_diag", None)):
            try:
                return b.hal_diag(poll=poll)
            except Exception:
                return CaHalDiag()
        eng = self._engine_bridge()
        if eng is not None:
            fn = getattr(
                eng, "get_hal_diag" if poll else "cached_hal_diag", None)
            if callable(fn):
                try:
                    return fn()
                except Exception:
                    return CaHalDiag()
        return CaHalDiag()

    @staticmethod
    def _est_prepacked_wav_bytes(path: str, ref: TrackRef, out) -> int:
        """Estimate pre-packed bytes in the DAC's physical format (e.g. S32LE
        doubles 16-bit WAV size and expands 24-bit WAV by 4/3)."""
        out_bpf = int(getattr(out, "out_bytes_per_frame", 0) or 0)
        try:
            total, ch, bits = riff_wav.frame_info(path)
            s0 = max(0, int(getattr(ref, "start_sample", 0) or 0))
            s1_raw = int(getattr(ref, "end_sample", 0) or 0)
            end = total if s1_raw <= 0 else min(s1_raw, total)
            frames = max(0, end - s0)
            bpf = out_bpf if out_bpf > 0 else (ch * 4)
            if frames > 0 and bpf > 0:
                return frames * bpf
        except Exception:
            pass
        try:
            fsize = os.path.getsize(path)
        except OSError:
            return 0
        bits = int(getattr(ref.fmt, "bits", 0) or 16)
        if bits <= 16:
            return fsize * 2
        if bits <= 24:
            return (fsize * 4) // 3
        return fsize

    def _preload_cue_image_if_shared(self, item: TrackRef, out) -> None:
        """v1.7.0: For a single-image CUE album on isolated pure-audio-engine,
        pre-pack & mlock the whole parent WAV ONCE before loading track 1 so
        all tracks stream from ONE contiguous physical RAM buffer (0 copies)."""
        if self.preload_policy != "before_play":
            return
        if not (callable(getattr(out, "supports_direct_wav_file", None))
                and out.supports_direct_wav_file()):
            return
        path = item.file_path or ""
        s0 = int(item.start_sample or 0)
        s1 = int(self._norm_end(item.end_sample) or 0)
        if not path or (s0 == 0 and s1 == 0):
            return
        whole_key = f"eng-whole:{path}"
        if whole_key in self._eng_preloaded:
            return
        with self._mtx:
            order = list(self._order)
            pos = self._order_pos
            q = list(self.queue)
        shared = False
        for idx in order[pos + 1:]:
            if 0 <= idx < len(q) and (q[idx].file_path or "") == path:
                shared = True
                break
        if not shared:
            return
        try:
            total, ch, _bits = riff_wav.frame_info(path)
            bpf = int(getattr(out, "out_bytes_per_frame", 0) or (ch * 4))
            need = total * bpf
        except Exception:
            return
        budget = max(64 << 20, (self._raw_cache.max * 3) // 4)
        eng_u, _eng_cap, _eng_n = self._engine_cache_stats()
        used = self._image_cache.usage() + self._raw_cache.usage() + eng_u
        if need <= 0 or used + need > budget:
            return
        if out.preload_wav_file(path, 0, 0):
            self._eng_preloaded.add(whole_key)
            for idx in order[pos:]:
                if 0 <= idx < len(q) and (q[idx].file_path or "") == path:
                    self._eng_preloaded.add(
                        self._raw_item_key(q[idx], dop=False))
            self._enforce_cache_budget(prefer_raw=True, prefer_engine=True)
            self._emit_cache_changed()

    def _preload_album_before_play(self, cur_item: TrackRef, out) -> None:
        """v1.6.0 / v1.6.7 / v1.7.0: True Preload-Before-Play for Pure Direct WAVs.

        Loads upcoming WAV tracks from the same album (or queue tail, up to
        24 tracks / 75% of RAM budget) BEFORE AudioDeviceStart() begins so
        mid-album WAV playback experiences ZERO disk I/O and ZERO RAM copies.

        v1.7.0:
          - Single-image CUE albums are pre-packed ONCE as (path, 0, 0) into
            one contiguous mlock'd buffer so all tracks slice at 0 bytes copy.
          - Budget accounting uses exact pre-packed output byte sizes.
        """
        if self.preload_policy != "before_play":
            return
        with self._mtx:
            order = list(self._order)
            pos = self._order_pos
            q = list(self.queue)
        if not order or pos < 0 or pos + 1 >= len(order):
            return
        cur_album = (cur_item.album or "").strip()
        budget = max(64 << 20, (self._raw_cache.max * 3) // 4)
        eng_u, _eng_cap, _eng_n = self._engine_cache_stats()
        used = self._image_cache.usage() + self._raw_cache.usage() + eng_u
        use_direct_wav = (
            callable(getattr(out, "supports_direct_wav_file", None))
            and out.supports_direct_wav_file()
        )
        cue_counts: dict[str, int] = {}
        if use_direct_wav:
            for idx in order[pos:]:
                if 0 <= idx < len(q):
                    r0 = q[idx]
                    if r0.fmt.kind == "wav" and (
                            int(r0.start_sample or 0) > 0
                            or int(self._norm_end(r0.end_sample) or 0) > 0):
                        fp = r0.file_path or ""
                        if fp:
                            cue_counts[fp] = cue_counts.get(fp, 0) + 1
        loaded_count = 0
        for idx in order[pos + 1:]:
            if self._stop.is_set() or self._switch:
                return
            if loaded_count >= 24 or used >= budget:
                break
            if not (0 <= idx < len(q)):
                continue
            r = q[idx]
            path = r.file_path or ""
            if not path or path.startswith(("http", "cd:")):
                continue
            if cur_album and (r.album or "").strip() != cur_album and \
                    loaded_count >= 1:
                break
            if r.fmt.kind != "wav":
                continue
            key = self._raw_item_key(r, dop=False)
            whole_key = f"eng-whole:{path}"
            if (self._raw_cache.get(key) is not None
                    or key in self._eng_preloaded
                    or whole_key in self._eng_preloaded):
                loaded_count += 1
                continue
            if use_direct_wav and cue_counts.get(path, 0) >= 2:
                try:
                    total, ch, _bits = riff_wav.frame_info(path)
                    bpf = int(getattr(out, "out_bytes_per_frame", 0)
                              or (ch * 4))
                    whole_need = total * bpf
                except Exception:
                    whole_need = 0
                if whole_need > 0 and used + whole_need <= budget:
                    if out.preload_wav_file(path, 0, 0):
                        self._eng_preloaded.add(whole_key)
                        self._eng_preloaded.add(key)
                        self._enforce_cache_budget(
                            prefer_raw=True, prefer_engine=True)
                        used += whole_need
                        loaded_count += 1
                        continue
            est_bytes = (
                self._est_prepacked_wav_bytes(path, r, out)
                if use_direct_wav
                else (os.path.getsize(path) if os.path.exists(path) else 0)
            )
            if est_bytes <= 0 or used + est_bytes > budget:
                break
            if use_direct_wav:
                s0 = int(r.start_sample or 0)
                s1 = int(self._norm_end(r.end_sample) or 0)
                if out.preload_wav_file(path, s0, s1):
                    self._eng_preloaded.add(key)
                    self._enforce_cache_budget(
                        prefer_raw=True, prefer_engine=True)
                    used += est_bytes
                    loaded_count += 1
                    continue
            raw = self._load_raw_pcm(r, dop=False)
            if raw is not None and raw.frames > 0:
                used += raw.nbytes
                loaded_count += 1
        if loaded_count > 0:
            self._emit_cache_changed()

    def _wav_window_frames(self, item: TrackRef) -> tuple[int, int] | None:
        """Header-only frame count & channels for a WAV (or CUE window)."""
        try:
            total, ch, bits = riff_wav.frame_info(item.file_path)
        except Exception:
            return None
        if bits not in (16, 24, 32) or total <= 0 or ch <= 0:
            return None
        s0 = max(0, int(item.start_sample or 0))
        s1_norm = self._norm_end(item.end_sample)
        e = total if s1_norm is None else min(s1_norm, total)
        if e <= s0:
            return None
        return e - s0, ch

    def _try_play_direct_raw(self, item: TrackRef) -> bool:
        """Pure Direct zero-conversion RAM-to-DAC playback for WAV/FLAC/MP3.

        v1.6.0 / v1.6.7:
          - For non-WAV files (MP3/FLAC/M4A), pre-decode the requested track
            FIRST (abortable on stop/switch) BEFORE touching CoreAudio Hog
            Mode so decode failures or rapid track switches never leave a
            deferred Hog handle dangling.
          - Opens CoreAudio with defer_start=True, loads/packs (and preloads
            WAV albums in 'before_play' mode) BEFORE AudioDeviceStart().
        """
        if not is_macos():
            return False
        rate = int(item.fmt.rate or 0)
        ch = int(item.fmt.channels or 0)
        is_int_wav = False
        if item.fmt.kind.startswith("wav"):
            try:
                p = riff_wav.probe(item.file_path)
                rate = rate or p.rate
                ch = ch or p.channels
                is_int_wav = (p.kind == "wav" and p.bits in (16, 24, 32))
            except Exception:
                return False
            if rate <= 0 or ch <= 0:
                return False
            out = self._make_output(
                rate, ch, item, dop=False, defer_start=True)
            if out is None or not (
                    callable(getattr(out, "supports_direct", None))
                    and out.supports_direct()):
                return False

            # v1.6.0 Phase B: Zero-Python WAV path when isolated engine is active
            if (is_int_wav
                    and callable(getattr(out, "supports_direct_wav_file", None))
                    and out.supports_direct_wav_file()):
                dims = self._wav_window_frames(item)
                if dims is not None:
                    nframes, nch = dims
                    return self._run_direct_ram_loop(
                        item, None, out,
                        already_packed=False,
                        direct_wav_meta=(rate, nch, nframes))

            raw = self._load_raw_pcm(item, dop=False)
            if raw is None or raw.frames <= 0:
                if self.backend is out and not getattr(out, "io_started", True):
                    self._teardown_backend(drain=False)
                return False
            ok = self._run_direct_ram_loop(
                item, raw, out, already_packed=False)
            if not ok and self.backend is out:
                self._teardown_backend(drain=False)
            return ok

        # Non-WAV (MP3 / FLAC / M4A / ALAC): decode current track first so
        # we know exact rate/channels and never open Hog Mode on failure/abort.
        raw = self._load_raw_pcm(
            item, dop=False, abort_check=lambda: self._switch)
        if self._stop.is_set() or self._switch:
            return True
        if raw is None or raw.frames <= 0:
            return False
        rate = raw.rate or rate
        ch = raw.channels or ch
        if rate <= 0 or ch <= 0:
            return False
        out = self._make_output(rate, ch, item, dop=False, defer_start=True)
        if out is None or not (
                callable(getattr(out, "supports_direct", None))
                and out.supports_direct()):
            return False
        return self._run_direct_ram_loop(item, raw, out, already_packed=False)

    def _try_play_dop(self, item: TrackRef) -> bool:
        """Pure Direct bit-perfect DoP v1.1 playback for DSF/DFF.

        Safety interlock: if the opened backend is NOT bit-perfect integer
        (>=24-bit), abort immediately and return False so the caller falls
        back safely to PCM decoding (preventing DoP noise bursts).
        """
        meta = dsd_dop.probe_dsd(item.file_path)
        if meta is None:
            return False
        pcm_rate = dsd_dop.dop_pcm_rate(meta.dsd_rate)
        if pcm_rate <= 0:
            return False
        # Pre-check device supported rates before attempting Hog/rate switch
        # so unsupported DoP rates (e.g. DSD128 352.8k on a 192k AES/EBU DDC)
        # fall back cleanly to PCM without disturbing hardware clock state.
        if is_macos():
            dev = self._pick_alsa_dev()
            dev_rates = self._coreaudio_device_rates(
                getattr(dev, "id", "") if dev else "")
            if dev_rates and pcm_rate not in dev_rates:
                return False
        out = self._make_output(
            pcm_rate, meta.channels, item, dop=True, defer_start=True)
        if out is None:
            return False
        if not (getattr(out, "bit_perfect", False)
                and getattr(out, "integer_mode", False)
                and getattr(out, "out_bits", 0) >= 24):
            self._teardown_backend(drain=False)
            return False
        out_fmt = getattr(out, "out_format", "S32LE") or "S32LE"
        raw = self._load_raw_pcm(item, dop=True, dst_format=out_fmt)
        if raw is None or raw.frames <= 0:
            self._teardown_backend(drain=False)
            return False
        if callable(getattr(out, "supports_direct", None)) and \
                out.supports_direct():
            return self._run_direct_ram_loop(item, raw, out,
                                             already_packed=True)
        if callable(getattr(out, "start_io", None)):
            out.start_io()
        if callable(getattr(out, "write_packed", None)):
            return self._run_packed_stream_loop(item, raw, out)
        self._teardown_backend(drain=False)
        return False

    def _prepare_ring_output(self, out) -> None:
        """Ensure a reused CoreAudio handle exits Direct RAM mode (and has
        IOProc running) before streaming chunks through the SPSC ring.
        Also snapshots HAL diagnostics once so SysOptimizer reflects live
        ring playback (e.g. uncached remote CDDA / streaming FLAC)."""
        self._direct_active_hint = False
        dstop = getattr(out, "direct_stop", None)
        if callable(dstop):
            try:
                dstop()
            except Exception:
                pass
        sio = getattr(out, "start_io", None)
        if callable(sio):
            try:
                sio()
            except Exception:
                pass
        ext_fn = getattr(out, "ext_status", None)
        if callable(ext_fn):
            try:
                ext_fn()
            except Exception:
                pass
        if getattr(out, "iokit_sleep_asserted", False):
            self.sleep_guard.stop()
        hdiag = getattr(out, "hal_diag", None)
        if callable(hdiag):
            try:
                hdiag(poll=True)
            except Exception:
                pass
        self.pathChanged.emit()

    def _cd_cached_raw_pcm(self, item: TrackRef) -> riff_wav.RawPcm | None:
        """Convert an already-RAM-cached Audio CD track (float64 LRU) into
        bit-exact S16LE RawPcm for macOS Pure Direct RAM-to-DAC playback.
        Never blocks on optical/network I/O — returns None if not cached."""
        path = item.file_path or ""
        if not path.startswith("cd:"):
            return None
        arr = self._image_cache.get(path)
        if arr is None or arr.ndim != 2 or arr.shape[0] <= 0:
            return None
        pcm = np.clip(arr, -1.0, 32767.0 / 32768.0)
        raw_bytes = np.rint(pcm * 32768.0).astype("<i2").tobytes()
        rate = int(item.fmt.rate or cd_drive.CD_RATE)
        ch = int(arr.shape[1] or item.fmt.channels or cd_drive.CD_CH)
        return riff_wav.RawPcm(
            data=raw_bytes,
            rate=rate,
            channels=ch,
            bits=16,
            src_format="S16LE",
            frames=int(arr.shape[0]),
        )

    def _try_play_cd_direct(self, item: TrackRef) -> bool:
        """macOS Pure Direct RAM-to-DAC path for RAM-cached Audio CD tracks.
        Plays straight from C-pinned integer slots (pure-audio-engine /
        CoreAudio bridge) with 0-sample gapless transitions and Pure/Ultra
        Silence support."""
        if not is_macos():
            return False
        raw = self._cd_cached_raw_pcm(item)
        if raw is None or raw.frames <= 0:
            return False
        out = self._make_output(
            raw.rate, raw.channels, item, dop=False, defer_start=True)
        if out is None or not (
                callable(getattr(out, "supports_direct", None))
                and out.supports_direct()):
            return False
        return self._run_direct_ram_loop(
            item, raw, out, already_packed=False)

    def _is_next_direct_cached(self, nxt: TrackRef | None) -> bool:
        """True when the next queue track is already resident in RAM for
        instant secondary-slot staging without disk/network I/O."""
        if nxt is None or not nxt.file_path:
            return False
        if nxt.file_path.startswith("cd:"):
            return self._image_cache.get(nxt.file_path) is not None
        nkey = self._raw_item_key(nxt)
        return (self._raw_cache.get(nkey) is not None
                or nkey in self._eng_preloaded)

    def _stage_next_direct(self, out, cur_rate: int,
                           cur_ch: int) -> str:
        """Pre-stage the next track into the C bridge's secondary slot for
        0-sample gapless handoff if format-compatible."""
        nxt = self._peek_next_item()
        if nxt is None or not nxt.file_path or \
                nxt.file_path.startswith("http"):
            return ""
        is_cd = nxt.file_path.startswith("cd:")
        nxt_dop = (not is_cd and nxt.fmt.is_dsd and str(
            self.settings.get("dsd_mode", "pcm") or "pcm") == "dop")
        if is_cd:
            if self._image_cache.get(nxt.file_path) is None:
                return ""
            n_rate = int(nxt.fmt.rate or cd_drive.CD_RATE)
            n_ch = int(nxt.fmt.channels or cd_drive.CD_CH)
            n_bits = 16
        elif nxt_dop:
            meta = dsd_dop.probe_dsd(nxt.file_path)
            if meta is None:
                return ""
            n_rate = dsd_dop.dop_pcm_rate(meta.dsd_rate)
            n_ch = meta.channels
            n_bits = 24
        elif nxt.fmt.kind.startswith("wav") or \
                nxt.fmt.kind in decoder.DIRECT_DECODE_PCM_KINDS:
            n_rate = int(nxt.fmt.rate or 0)
            n_ch = int(nxt.fmt.channels or 0)
            nb_raw = int(nxt.fmt.bits or 0)
            n_bits = (24 if (not nb_raw and (nxt.fmt.kind or "").lower()
                             in decoder.LOSSY_DIRECT_PCM_KINDS)
                      else (nb_raw or 16))
        else:
            return ""
        if n_rate != cur_rate or n_ch != cur_ch:
            return ""
        if not (callable(getattr(out, "can_reuse_for", None))
                and out.can_reuse_for(n_bits, dop=nxt_dop)):
            return ""
        # v1.6.0 Phase B: direct WAV staging inside isolated C process
        if (not is_cd and not nxt_dop and nxt.fmt.kind == "wav"
                and callable(getattr(out, "supports_direct_wav_file", None))
                and out.supports_direct_wav_file()):
            s0 = int(nxt.start_sample or 0)
            s1 = int(self._norm_end(nxt.end_sample) or 0)
            if out.direct_queue_next_wav_file(nxt.file_path, s0, s1):
                self._enforce_cache_budget(
                    prefer_raw=True, prefer_engine=True)
                self._emit_cache_changed()
                return self._raw_item_key(nxt, dop=False)
        if is_cd:
            nraw = self._cd_cached_raw_pcm(nxt)
        else:
            out_fmt = getattr(out, "out_format", "S32LE") or "S32LE"
            nraw = self._load_raw_pcm(nxt, dop=nxt_dop, dst_format=out_fmt)
        if nraw is None or nraw.frames <= 0:
            return ""
        if nxt_dop:
            if out.direct_queue_next_pcm(nraw.data):
                return self._raw_item_key(nxt, dop=True)
            return ""
        # v1.6.0: C-native 1-pass packing directly into secondary mlock slot
        if callable(getattr(out, "direct_queue_next_raw_pcm", None)):
            if out.direct_queue_next_raw_pcm(nraw.data, nraw.src_format):
                return self._raw_item_key(nxt, dop=False)
            return ""
        try:
            packed = out.pack_raw_for_output(nraw.data, nraw.src_format)
        except ValueError:
            return ""
        if out.direct_queue_next_pcm(packed):
            return self._raw_item_key(nxt, dop=False)
        return ""

    def _stage_upcoming_direct(self, out, cur_rate: int,
                               cur_ch: int) -> list[str]:
        """v1.7.0: Batch-enqueue all preloaded format-compatible upcoming WAV
        tracks into the C engine's 64-track lock-free ring BEFORE AudioDeviceStart
        so an entire album plays with 0 mid-album copies and 0 mid-album IPC."""
        if not (callable(getattr(out, "supports_multitrack_queue", None))
                and out.supports_multitrack_queue()
                and callable(getattr(out, "supports_direct_wav_file", None))
                and out.supports_direct_wav_file()):
            k = self._stage_next_direct(out, cur_rate, cur_ch)
            return [k] if k else []
        if self.repeat == self.REPEAT_ONE:
            k = self._stage_next_direct(out, cur_rate, cur_ch)
            return [k] if k else []
        with self._mtx:
            order = list(self._order)
            pos = self._order_pos
            q = list(self.queue)
        if not order or pos < 0:
            return []
        upcoming: list[TrackRef] = []
        for idx in order[pos + 1:]:
            if 0 <= idx < len(q):
                upcoming.append(q[idx])
        if not upcoming and self.repeat == self.REPEAT_ALL and order:
            if 0 <= order[0] < len(q):
                upcoming.append(q[order[0]])
        staged: list[str] = []
        for nxt in upcoming[:24]:
            if self._stop.is_set() or self._switch:
                break
            path = nxt.file_path or ""
            if not path or path.startswith(("http", "cd:")):
                break
            if nxt.fmt.kind != "wav":
                if not staged:
                    k = self._stage_next_direct(out, cur_rate, cur_ch)
                    if k:
                        staged.append(k)
                break
            n_rate = int(nxt.fmt.rate or 0)
            n_ch = int(nxt.fmt.channels or 0)
            n_bits = int(nxt.fmt.bits or 16)
            if n_rate != cur_rate or n_ch != cur_ch:
                break
            if not (callable(getattr(out, "can_reuse_for", None))
                    and out.can_reuse_for(n_bits, dop=False)):
                break
            nkey = self._raw_item_key(nxt, dop=False)
            whole_key = f"eng-whole:{path}"
            is_preloaded = (
                nkey in self._eng_preloaded
                or whole_key in self._eng_preloaded
            )
            if staged and not is_preloaded:
                break
            s0 = int(nxt.start_sample or 0)
            s1 = int(self._norm_end(nxt.end_sample) or 0)
            if out.direct_queue_next_wav_file(path, s0, s1):
                self._eng_preloaded.add(nkey)
                staged.append(nkey)
            else:
                break
        if staged:
            self._enforce_cache_budget(prefer_raw=True, prefer_engine=True)
            self._emit_cache_changed()
        return staged

    def _run_direct_ram_loop(self, item: TrackRef, raw: riff_wav.RawPcm | None,
                             out, *, already_packed: bool,
                             direct_wav_meta: tuple[int, int, int] | None = None
                             ) -> bool:
        """Play a whole track straight from C-pinned RAM (IOProc direct
        read) while keeping Python asleep between control events.

        v1.6.0:
          - Loads track + preloads album BEFORE starting CoreAudio IOProc
          - Uses C-native 1-pass packing (or Zero-Python WAV direct load)
          - Ultra Silence mode suppresses position polling & GUI repaints
            (0 wakeups/s during playback; instant wakeup on user control).
        """
        if direct_wav_meta is not None:
            rate, channels, total_frames = direct_wav_meta
            is_dop = False
        else:
            assert raw is not None
            rate = raw.rate
            channels = raw.channels
            total_frames = raw.frames
            is_dop = raw.is_dop
        duration = total_frames / float(rate)
        bpf = max(1, int(getattr(out, "out_bytes_per_frame", 0)
                         or (channels * 4)))
        my_key = self._raw_item_key(item, dop=is_dop)

        init_frame = 0
        if self._seek_to is not None:
            init_frame = min(
                self._clamp_sec(self._seek_to, duration, rate),
                total_frames)
            self._seek_to = None

        handed_in = (self._direct_handed_off
                     and init_frame == 0
                     and self._direct_staged_key == my_key)
        self._direct_handed_off = False
        self._direct_staged_key = ""
        self._queue_order_gen = 0

        if not handed_in:
            self._direct_staged_queue.clear()
            loaded_ok = False
            if direct_wav_meta is not None:
                # v1.7.0: If this is a single-image CUE album, pre-pack the
                # whole WAV once so track 1 + all subsequent tracks slice from
                # ONE contiguous mlock'd RAM buffer with 0 bytes copied.
                self._preload_cue_image_if_shared(item, out)
                s0 = int(item.start_sample or 0)
                s1 = int(self._norm_end(item.end_sample) or 0)
                loaded_ok = out.direct_load_wav_file(
                    item.file_path, s0, s1, start_frame=init_frame)
                if loaded_ok:
                    self._eng_preloaded.add(my_key)
                    self._enforce_cache_budget(
                        prefer_raw=True, prefer_engine=True)
                    self._emit_cache_changed()
                if not loaded_ok:
                    # Fallback cleanly to raw PCM buffer if WAV has unusual layout
                    raw = self._load_raw_pcm(item, dop=False)
                    if raw is None or raw.frames <= 0:
                        return False
                    direct_wav_meta = None
            if not loaded_ok:
                assert raw is not None
                if already_packed:
                    loaded_ok = out.direct_load_pcm(
                        raw.data, start_frame=init_frame)
                elif callable(getattr(out, "direct_load_raw_pcm", None)):
                    loaded_ok = out.direct_load_raw_pcm(
                        raw.data, raw.src_format, start_frame=init_frame)
                else:
                    try:
                        packed = out.pack_raw_for_output(
                            raw.data, raw.src_format)
                    except ValueError:
                        return False
                    loaded_ok = out.direct_load_pcm(
                        packed, start_frame=init_frame)
            if not loaded_ok:
                if self.backend is out:
                    self._teardown_backend(drain=False)
                return False

            # v1.6.0 / v1.7.0: True Preload-Before-Play — fill pre-packed
            # mlock'd RAM BEFORE AudioDeviceStart() so mid-album playback
            # experiences ZERO disk I/O and ZERO memory copies.
            if not self._stop.is_set() and not self._switch:
                self._preload_album_before_play(item, out)

        # v1.6.7: If the user stopped or switched tracks during loading /
        # preloading, abort cleanly before starting CoreAudio IOProc.
        if self._stop.is_set() or self._switch:
            out.direct_stop()
            self._direct_handed_off = False
            self._direct_staged_key = ""
            self._direct_staged_queue.clear()
            if self._stop.is_set():
                self._teardown_backend(drain=False)
            return True

        # Stage upcoming track(s) BEFORE starting IOProc.
        # v1.7.0: If handed_in and C multi-track ring ALREADY holds the next
        # track(s), reuse them with 0 IPC and 0 memory copies!
        queue_gen = self._queue_order_gen
        if handed_in and self._direct_staged_queue:
            staged_key = self._direct_staged_queue[0]
            stage_tried = True
        else:
            staged_key = ""
            stage_tried = False
            rem_init = max(0.0, duration - (init_frame / float(rate)))
            nxt0 = self._peek_next_item()
            nxt0_cached = self._is_next_direct_cached(nxt0)
            nxt0_cd = bool(nxt0 is not None
                           and (nxt0.file_path or "").startswith("cd:"))
            if not self._pause.is_set() and (
                    nxt0_cached or (not nxt0_cd and rem_init <= 4.0)):
                stage_tried = True
                staged_list = self._stage_upcoming_direct(out, rate, channels)
                self._direct_staged_queue = list(staged_list)
                staged_key = staged_list[0] if staged_list else ""

        # v1.6.0: Now that RAM slots are pinned and ready, start the DAC!
        if callable(getattr(out, "start_io", None)):
            if not out.start_io():
                self.errorRaised.emit(
                    f"CoreAudio 再生開始エラー: {getattr(out, 'last_error', '')}")
                self._teardown_backend(drain=False)
                return False

        self._direct_active_hint = True
        st0 = out.ext_status()
        if callable(getattr(out, "hal_diag", None)):
            try:
                out.hal_diag(poll=True)
            except Exception:
                pass
        if getattr(out, "iokit_sleep_asserted", False):
            self.sleep_guard.stop()
        self.stateChanged.emit("playing")
        self.pathChanged.emit()
        base_trans = st0.direct_transitions
        poll_s = 0.50 if self.pure_silence_mode else 0.20
        ultra = self._is_ultra_silence()
        self.pos_sec = min(init_frame / float(rate), duration)
        if ultra:
            # Emit initial position once; suppress periodic GUI repaints.
            self.positionChanged.emit(self.pos_sec, duration)

        while not self._stop.is_set() and not self._switch:
            sk = self._take_seek()
            if sk is not None:
                tgt = min(self._clamp_sec(sk, duration, rate),
                          total_frames)
                out.direct_seek_frame(tgt)
                self.pos_sec = tgt / float(rate)
                self.positionChanged.emit(
                    min(self.pos_sec, duration), duration)
                continue

            st = out.ext_status()
            if st.direct_transitions > base_trans:
                # C IOProc already transitioned with 0-sample gapless!
                self._direct_handed_off = True
                if self._direct_staged_queue:
                    self._direct_staged_key = self._direct_staged_queue.pop(0)
                else:
                    self._direct_staged_key = staged_key
                self.pos_sec = duration
                self.positionChanged.emit(duration, duration)
                return True
            if st.direct_finished:
                self._direct_staged_queue.clear()
                self.pos_sec = duration
                self.positionChanged.emit(duration, duration)
                return True

            pos_frames = st.direct_pos // bpf
            self.pos_sec = min(pos_frames / float(rate), duration)
            # Re-read ultra switch live so toggling in Settings applies at once
            ultra = self._is_ultra_silence()
            if not ultra:
                self.positionChanged.emit(self.pos_sec, duration)

            # Re-stage next track if queue order changed mid-track
            if self._queue_order_gen != queue_gen:
                queue_gen = self._queue_order_gen
                if staged_key or stage_tried or self._direct_staged_queue:
                    if callable(getattr(out, "direct_clear_next", None)):
                        try:
                            out.direct_clear_next()
                        except Exception:
                            pass
                    self._direct_staged_queue.clear()
                    staged_key = ""
                    stage_tried = False

            # Stage next track if not yet staged (e.g. track_only / background)
            rem_sec = max(0.0, duration - self.pos_sec)
            if not stage_tried and not self._pause.is_set():
                nxt = self._peek_next_item()
                nxt_cached = self._is_next_direct_cached(nxt)
                nxt_cd = bool(nxt is not None
                              and (nxt.file_path or "").startswith("cd:"))
                if nxt_cached or (not nxt_cd and rem_sec <= 4.0):
                    stage_tried = True
                    staged_list = self._stage_upcoming_direct(
                        out, rate, channels)
                    self._direct_staged_queue = list(staged_list)
                    staged_key = staged_list[0] if staged_list else ""

            if ultra:
                if self._pause.is_set():
                    wait_s = 60.0
                elif not stage_tried and rem_sec > 4.25:
                    wait_s = rem_sec - 4.0
                elif rem_sec > 0.35:
                    wait_s = rem_sec - 0.20
                else:
                    wait_s = 0.05
            else:
                wait_s = poll_s

            self._ctrl_evt.wait(wait_s)
            self._ctrl_evt.clear()

        if self._stop.is_set() or self._switch:
            out.direct_stop()
            self._direct_handed_off = False
            self._direct_staged_key = ""
            self._direct_staged_queue.clear()
            # Keep the CoreAudio handle alive across track switches on the
            # SAME device so _make_output() can reconfigure in-place without
            # releasing & re-acquiring HogMode.  NEVER keep HogMode alive
            # when switching to a live internet radio stream (which needs the
            # shared CoreAudio mixer immediately).
            keep_for_switch = (
                self._switch and not self._stop.is_set()
                and self.mode == "pure"
                and not self._is_live_item(self._current_item())
                and self._engine == "coreaudio"
                and self._out_sig is not None
                and len(self._out_sig) == 5
                and self._out_sig[1] == getattr(
                    self._pick_alsa_dev(), "id", "")
            )
            if not keep_for_switch:
                self._teardown_backend(drain=False)
        return True

    def _run_packed_stream_loop(self, item: TrackRef,
                                raw: riff_wav.RawPcm, out) -> bool:
        """Zero-float chunked playback for ALSA / ring backends (DoP)."""
        rate = raw.rate
        total_frames = raw.frames
        duration = total_frames / float(rate)
        bpf = max(1, len(raw.data) // max(1, total_frames))
        step_frames = max(int(rate * 0.25), 1)
        i = 0
        if self._seek_to is not None:
            i = min(self._clamp_sec(self._seek_to, duration, rate),
                    total_frames)
            self._seek_to = None
        self.stateChanged.emit("playing")
        self.pos_sec = min(i / float(rate), duration)
        self.positionChanged.emit(self.pos_sec, duration)
        mv = memoryview(raw.data)
        while i < total_frames and not self._stop.is_set() \
                and not self._switch:
            if self._pause.is_set():
                self._idle(0.15)
                continue
            if self._seek_to is not None:
                i = min(self._clamp_sec(self._seek_to, duration, rate),
                        total_frames)
                self._seek_to = None
                flush = getattr(out, "flush", None)
                if flush is not None:
                    flush()
                self.pos_sec = min(i / float(rate), duration)
                self.positionChanged.emit(self.pos_sec, duration)
                continue
            end_f = min(i + step_frames, total_frames)
            out.write_packed(bytes(mv[i * bpf : end_f * bpf]))
            i = end_f
            self.pos_sec = i / float(rate)
            if not self._is_ultra_silence():
                self.positionChanged.emit(
                    min(self.pos_sec, duration), duration)
        if self._stop.is_set() or self._switch:
            self._teardown_backend(drain=False)
        else:
            self.positionChanged.emit(duration, duration)
        return True

    def _play_stream(self, item: TrackRef) -> None:
        self.pos_sec = 0.0
        self._icy_title = ""
        # Release any exclusive backend (CoreAudio HogMode / ALSA hw:) BEFORE
        # connecting to the radio stream so the OS shared mixer settles in
        # parallel with network/ffprobe startup instead of colliding with
        # QAudioSink.open() on the GUI thread.
        if self.backend is not None and self._engine in ("coreaudio", "alsa"):
            self._teardown_backend(drain=False)
        if not gc.isenabled():
            gc.enable()
        st = decoder.FFStream(item.file_path)
        st.rate = item.fmt.rate or 44100
        st.channels = item.fmt.channels or 2
        st.start()
        try:
            self._play_stream_body(item, st)
        finally:
            # batch2: ANY exit path (error / stop / switch / EOF)
            # must terminate the ffmpeg child + join the stderr
            # reader — the previous layout leaked a live process on
            # every raised exception.
            st.stop()
            self._icy_title = ""
        if self._stop.is_set() or self._switch:
            self._teardown_backend(drain=False)
        # natural stream end: the backend stays open for the next
        # item (same format → reused; different → drained/replaced)

    def _play_stream_body(self, item: TrackRef,
                          st: decoder.FFStream) -> None:
        # round 42: take the REAL stream format from ffmpeg's INFO
        # header (measured, not declared) before opening the output;
        # bounded wait, then proceed with the declared hint.
        det = st.wait_detected(3.0)
        if det:
            if det.get("rate"):
                st.rate = det["rate"]
            if det.get("channels"):
                st.channels = det["channels"]
            if det.get("codec"):
                item.fmt.codec_label = det["codec"].upper()
            if det.get("rate"):
                item.fmt.rate = det["rate"]
            if det.get("bitrate_kbps"):
                item.fmt.bitrate_kbps = det["bitrate_kbps"]
            self.pathChanged.emit()
        out = self._make_output(st.rate, st.channels, item)
        if out is None:
            return
        self.stateChanged.emit("playing")
        # batch5 (radio EQ latency 5-6 s): the file path has paced
        # itself against wall-clock time since round 28 (``_lead``),
        # but this loop fed the Qt sink as fast as ffmpeg decoded —
        # the post-EQ queue in _PushDevice grew without bound, so
        # everything audible (including EQ changes) played back
        # seconds late.  Same anchor + same lead cap (≤0.4 s) here;
        # network jitter stays absorbed on the INPUT side (ffmpeg's
        # own buffering), never in our output queue.
        started = time.monotonic()
        last_icy = ""
        while not self._stop.is_set() and not self._switch:
            if self._pause.is_set():
                t0 = time.monotonic()
                self._idle(0.15)
                started += time.monotonic() - t0  # real pause time
                self._seek_to = None    # live stream: seek N/A
                continue
            chunk = st.read()
            if chunk.size == 0:
                break
            cur_fn = getattr(st, "current_title", None)
            if callable(cur_fn):
                t = cur_fn()
            else:
                meta = getattr(st, "meta", None) or {}
                t = meta.get("icy-title") or meta.get("icy-name", "")
            if t:
                if self.current is not None:
                    self.current.fmt.bitrate_kbps = item.fmt.bitrate_kbps
                self._icy_title = t
                # round 42 + v1.7.1: publish Now Playing on every live
                # ICY or Ogg-FLAC Vorbis Comment track change so the
                # inline panel, bottom bar, COVER VIEW, and OS media
                # controls all update immediately.
                if t != last_icy:
                    last_icy = t
                    self.icyChanged.emit(t)
            # batch2: the 64-bit EQ applies to EVERY audible path —
            # including radio (the old loop wrote raw PCM straight to
            # the sink; Desktop/DSP mode promises DSP on all sources)
            if self.bank.active:
                chunk = self.bank.process(chunk, st.rate)
            self._spectrum_tap(chunk, st.rate)
            out.write(chunk)
            self.pos_sec += chunk.shape[0] / st.rate
            self.positionChanged.emit(self.pos_sec, 0.0)
            self._lead(out, started)

    _icy_title = ""

    def _wav_dims(self, path: str) -> tuple[int, int]:
        """(frames, channels) from the WAV header — the cache budget
        must be measured in EXPANDED float64 bytes (batch2: the old
        ``getsize × 8`` rule assumed 16-bit and mis-sized every
        24/32-bit and stereo asset, both for fit decisions and for
        preload accounting)."""
        got = self._dims_cache.get(path)
        if got is None:
            frames, ch, _bits = riff_wav.frame_info(path)
            got = (frames, max(1, ch))
            self._dims_cache[path] = got
        return got

    def _expanded_bytes(self, path: str) -> int:
        frames, ch = self._wav_dims(path)
        return frames * ch * 8

    def _whole_fits(self, path: str) -> bool:
        """Decoded float64 data of the WHOLE file must fit in a
        third of the LRU budget; bigger images are cached per track
        window instead (measured: a 2.5GB image thrashed the cache
        and re-paid 4s of decode on every album switch)."""
        if path in self._fit_cache:
            return self._fit_cache[path]
        if path.startswith("cd:"):
            # one CD track is at most ~15 min ≈ 150 MB of float64 —
            # the whole-track path is always the right granularity
            self._fit_cache[path] = True
            return True
        try:
            fits = self._expanded_bytes(path) \
                <= self._image_cache.max // 3
        except (OSError, ValueError):
            fits = False
        self._fit_cache[path] = fits
        return fits

    @staticmethod
    def _wkey(path: str, s0: int, s1: int | None) -> str:
        if not s0 and not s1:
            return path
        return f"{path}#{s0}-{s1 or ''}"

    def _decode_to_cache(self, path: str, s0: int,
                        s1: int | None,
                        abort: threading.Event | None = None
                        ) -> np.ndarray:
        if path.startswith("cd:"):
            data = self._cd_whole(path, abort=abort)
        else:
            data = riff_wav.decode(path, s0, s1)
        # mlock (when the SysOptimizer privilege allows) is applied
        # by the cache itself and released on eviction (round 48)
        self._image_cache.put(
            self._wkey(path, s0, s1), data,
            mlock=self.optimize and self.opt_mlock)
        self._enforce_cache_budget(prefer_raw=False)
        return data

    def _load_window(self, path: str, s0: int,
                     s1: int | None) -> np.ndarray:
        key = self._wkey(path, s0, s1)
        data = self._image_cache.get(key)
        if data is not None:
            return data
        ev = self._prefetch.get(key)
        if ev is not None:         # hover-prefetch already running
            ev.wait(15.0)
            data = self._image_cache.get(key)
            if data is not None:
                return data
        if path.startswith("cd:") and \
                not path.startswith("cd:local:"):
            # phase3B-3: this GET owns the share and the drive
            # from here on — yield it to the track the user
            # asked for by cutting any background download of a
            # DIFFERENT window (same-window jobs were awaited
            # just above and get reused).
            self._stop_prefetch(key)
        return self._decode_to_cache(path, s0, s1)

    def _load_wav(self, path: str, s0: int = 0,
                  s1: int | None = None):
        """(data, offset_into_data) for the requested window."""
        s0 = int(s0 or 0)
        s1 = self._norm_end(s1)
        if s0 or s1:
            if not self._whole_fits(path):
                return self._load_window(path, s0, s1), s0
            data = self._load_window(path, 0, None)
            end = data.shape[0] if s1 is None \
                else min(s1, data.shape[0])
            return data[s0:end], s0
        return self._load_window(path, 0, None), 0

    def cached_array(self, path: str):
        """The decoded whole-file array when the RAM LRU holds it
        (round 51: lets CDManager serve /api/cd/track from RAM
        instead of re-reading the optical drive)."""
        return self._image_cache.get(self._wkey(path, 0, None))

    @staticmethod
    def _norm_end(s1) -> int | None:
        """C-01 (final audit): a CUE's LAST track carries no end
        index — libraries write that as ``end_sample = 0``.  Treating
        0 as a real bound sliced ``data[s0:0]`` (empty), so the last
        track of every image album silently played nothing.  0/None
        means "to the end" EVERYWHERE now (probe/decode/riff already
        follow this rule, see ``_read_data``)."""
        s1 = int(s1 or 0)
        return s1 if s1 > 0 else None

    def is_cached(self, path: str, s0: int = 0,
                  s1: int | None = None) -> bool:
        """True when this exact window already sits in the RAM LRU
        (UI shows per-track cache state — round 51 Audio CD)."""
        return self._image_cache.get(
            self._wkey(path, int(s0 or 0),
                       self._norm_end(s1))) is not None

    def prefetch(self, path: str, s0: int = 0,
                 s1: int | None = None) -> None:
        """Decode a not-yet-cached WAV (or CUE window) in the
        background so a later click starts without cold-decode.

        batch2: bounded concurrency — the Play Queue hover path may
        fire on every pixel of movement; unbounded threads used to
        pile up whole-album decodes (thrashing the very LRU they
        feed).  Three concurrent decode workers is plenty (one cold
        album pays ~1s)."""
        if not path or path.startswith("http") or \
                not path.lower().endswith(".wav"):
            return
        # v1.6.0: Never trigger hover disk I/O while Pure Direct Silence is playing
        if (self.mode == "pure" and self.pure_silence_mode
                and self.is_running()):
            return
        if path.startswith("cd:local:"):
            # round 52: a CDDA "prefetch" IS the progressive reader
            # — it starts streaming into RAM now and caches the
            # finished array itself; no extra thread here
            try:
                self._start_cd_reader(path)
            except Exception:
                pass
            return
        s0 = int(s0 or 0)
        s1 = self._norm_end(s1)
        if s0 or s1:
            if self._whole_fits(path):
                s0, s1 = 0, None
        raw_pref = (self.mode == "pure" and is_macos()
                    and not path.startswith("cd:"))
        key = self._wkey(path, s0, s1)
        pref_key = f"raw:{key}" if raw_pref else key
        with self._mtx:
            if raw_pref:
                if self._raw_cache.get(pref_key) is not None or \
                        pref_key in self._prefetch or self._pf >= 3:
                    return
            elif self._image_cache.get(key) is not None or \
                    key in self._prefetch or self._pf >= 3:
                return
            if path.startswith("cd:") and \
                    self._current_blocks_preload():
                # phase3B-3: remote GETs stay one-at-a-time —
                # while the current track is uncached the play
                # thread owns the only fetch; the background
                # chain continues once it is cached
                return
            self._pf += 1
            ev = threading.Event()
            self._prefetch[pref_key] = ev

        def work() -> None:
            try:
                if raw_pref:
                    if self._raw_cache.get(pref_key) is None:
                        raw = riff_wav.decode_raw_int(path, s0, s1)
                        if raw is not None:
                            self._raw_cache.put(pref_key, raw)
                            self._enforce_cache_budget(prefer_raw=True)
                elif self._image_cache.get(key) is None:
                    self._decode_to_cache(path, s0, s1)
            except Exception:
                pass
            finally:
                self._prefetch.pop(pref_key, None)
                with self._mtx:
                    self._pf -= 1
                ev.set()

        threading.Thread(target=work, daemon=True).start()

    # ---------- progressive CDDA streaming (round 52) ----------
    def cd_reading(self, path: str) -> bool:
        """A CDDA track is currently being streamed into RAM (UI:
        the Cache column shows ● RAM while data already flows)."""
        r = self._cd_readers.get(path)
        return bool(r and not r.done and r.error is None)

    def cd_preloading(self, path: str) -> bool:
        """True while a background prefetch is loading this CD track into RAM
        (UI: Cache column shows … RAM while transferring).

        Covers both:
        - Remote CD (cd:http...): active background download in _prefetch /
          _pl_active_key.
        - Local CD (cd:local:...): active CddaReader that is NOT the track
          currently being played (e.g., disc-insert Track 1 preload or
          next-track background preload while an earlier track plays)."""
        if not path or not path.startswith("cd:"):
            return False
        if self._image_cache.get(path) is not None:
            return False
        if path.startswith("cd:local:"):
            if not self.cd_reading(path):
                return False
            with self._mtx:
                cur = self.current
            return cur is None or cur.file_path != path
        with self._mtx:
            return (path in self._prefetch) or (self._pl_active_key == path)

    def cancel_cd_reads(self) -> int:
        """batch4: cancel every running CddaReader (EJECT must not
        fight the optical drive with a live cdparanoia)."""
        n = 0
        for ro in list(self._cd_readers.values()):
            try:
                ro.cancel()
                n += 1
            except Exception:
                pass
        if n:
            self._emit_cache_changed()
        return n

    def _cd_streaming_ok(self, path: str) -> bool:
        """Progressive-playback gate (phase3B-5).  A local reader
        always streams (round 52).  A remote share does once its
        client answers the 3B-5 served-RAM surface
        (``CDManager.ram_cache`` — every real client manager does,
        even the ``object.__new__`` stand-ins used in tests).
        Older/ad-hoc cd sources only answer the pre-3B-5 whole-
        array GET, so they keep _play_wav's blocking path — never
        a second protocol."""
        got = cd_drive.parse_cd_path(path)
        if got is None or self.cd_source is None:
            return False
        if got[0] == "local":
            return True
        return got[0] == "remote" and \
            hasattr(self.cd_source, "ram_cache")

    _CD_FAST_SEEK_GAP = 44100 * 3

    def _make_cd_reader(self, path: str, start_frame: int = 0,
                        end_frame: int | None = None):
        """Construct a local CddaReader or remote RemoteCddaReader
        for ``path``.  Omits range kwargs for full-track reads so
        legacy test doubles keep working unchanged."""
        got = cd_drive.parse_cd_path(path)
        if got is None or self.cd_source is None or \
                got[0] not in ("local", "remote"):
            return None
        speed = 0
        verify = False
        try:
            speed = int(self.settings.get("cd_read_speed", 0) or 0)
            verify = bool(self.settings.get("cd_verify", False))
        except (AttributeError, TypeError, ValueError):
            pass
        kw = {}
        if start_frame or end_frame is not None:
            kw["start_frame"] = int(start_frame or 0)
            kw["end_frame"] = end_frame
        if got[0] == "local":
            return cd_drive.CddaReader(
                got[1], got[3], speed=speed, verify=verify, **kw)
        return cd_network.RemoteCddaReader(got[1], got[3], **kw)

    def _start_cd_reader(self, path: str, force: bool = False,
                         start_frame: int = 0,
                         end_frame: int | None = None):
        """Get/create the CddaReader for one cd: track.  One drive
        answers one reader at a time (concurrent cdparanoia on the
        same tray EIO'd in measurement), so a PLAY start (``force``)
        cancels any OTHER active reader; a speculative prefetch
        never disturbs the reader serving the playing track — the
        preload chain continues via on_done instead.

        When ``start_frame > 0`` (fast mid-track seek), replaces
        even an in-flight reader for the same track so playback
        jumps directly to the target offset and backfills the
        missing prefix [0, start_frame) once the tail finishes."""
        got = cd_drive.parse_cd_path(path)
        if got is None or self.cd_source is None or \
                got[0] not in ("local", "remote"):
            return None
        if self._image_cache.get(path) is not None:
            return None                       # already whole in RAM
        s0 = max(0, int(start_frame or 0))
        r = self._cd_readers.get(path)
        if r is not None:
            r_start = int(getattr(r, "start_frame", 0) or 0)
            r_end = getattr(r, "end_frame", None)
            if (r.error is None and not r.done
                    and r_start == s0 and r_end == end_frame):
                if force:
                    self._emit_cache_changed()
                return r
            if s0 > 0 or force:
                if not r.done and r.error is None:
                    r.cancel()
            self._cd_readers.pop(path, None)
        if any(ro.error is None and not ro.done
               for ro in list(self._cd_readers.values())):
            if not force and s0 == 0:
                return None                   # drive busy preloading
            for other, ro in list(self._cd_readers.items()):
                if other == path:
                    continue
                if not ro.done and ro.error is None:
                    ro.cancel()
                self._cd_readers.pop(other, None)
        reader = self._make_cd_reader(
            path, start_frame=s0, end_frame=end_frame)
        if reader is None:
            return None
        if s0 > 0 and end_frame is None:
            reader.on_done = lambda: self._cd_tail_done(
                path, reader, s0)
        elif s0 == 0 and end_frame is None:
            reader.on_done = lambda: self._cd_cache_full(
                path, reader)
        self._cd_readers[path] = reader
        reader.start()
        self._emit_cache_changed()
        return reader

    def _cd_cache_full(self, path: str, reader) -> None:
        """Reader finished: the whole track joins the RAM LRU
        (mlock when the SysOptimizer privilege allows — round 48
        semantics), then the preload chain continues to the next
        track."""
        try:
            arr = reader.full()
        except Exception:
            if self._cd_readers.get(path) is reader:
                self._cd_readers.pop(path, None)
            self._emit_cache_changed()
            return
        if arr.size >= 16:
            self._image_cache.put(
                path, arr,
                mlock=self.optimize and self.opt_mlock)
            self._enforce_cache_budget(prefer_raw=False)
        if self._cd_readers.get(path) is reader:
            self._cd_readers.pop(path, None)
        self._emit_cache_changed()
        self._preload_kick()

    def _cd_tail_done(self, path: str, reader,
                      start_frame: int) -> None:
        """Mid-track seek tail [start_frame, EOF) finished reading:
        now that the optical drive is idle again, launch a targeted
        prefix reader for [0, start_frame) and stitch both halves
        into a complete ● RAM entry without interrupting playback."""
        try:
            tail = reader.full()
        except Exception:
            if self._cd_readers.get(path) is reader:
                self._cd_readers.pop(path, None)
            return
        if self._cd_readers.get(path) is reader:
            self._cd_readers.pop(path, None)
        if (tail.size < 16 or self._stop.is_set()
                or self._image_cache.get(path) is not None):
            return
        # Drive already claimed by a newer playback/seek reader?
        if any(ro.error is None and not ro.done
               for ro in list(self._cd_readers.values())):
            return
        try:
            head_reader = self._make_cd_reader(
                path, start_frame=0, end_frame=start_frame)
        except Exception:
            return
        if head_reader is None:
            return
        head_reader.on_done = lambda: self._cd_backfill_done(
            path, head_reader, start_frame, tail)
        self._cd_readers[path] = head_reader
        head_reader.start()

    def _cd_backfill_done(self, path: str, head_reader,
                          start_frame: int,
                          tail: np.ndarray) -> None:
        """Prefix backfill [0, start_frame) finished: concatenate
        with the already-read tail into a bit-perfect whole-track
        RAM entry (● RAM) and resume the background preload chain."""
        try:
            head = head_reader.full()
        except Exception:
            if self._cd_readers.get(path) is head_reader:
                self._cd_readers.pop(path, None)
            return
        if self._cd_readers.get(path) is head_reader:
            self._cd_readers.pop(path, None)
        if head.shape[0] == start_frame and tail.size >= 16:
            full = np.concatenate([head, tail], axis=0)
            self._image_cache.put(
                path, full,
                mlock=self.optimize and self.opt_mlock)
            self._enforce_cache_budget(prefer_raw=False)
            self._preload_kick()

    def _cd_whole(self, path: str,
                  abort: threading.Event | None = None
                  ) -> np.ndarray:
        """Blocking full-track array: reuses an in-flight reader
        instead of paying a SECOND cdparanoia pass, else asks the
        CDManager (remote share or plain read).  phase3B-2: a
        background RAM prefetch passes ``abort`` — a remote fetch
        then runs through the abortable client so stop()/shutdown()
        ends an in-flight body download instead of parking the
        worker for the full socket timeout."""
        r = self._cd_readers.get(path)
        if r is not None and r.error is None:
            r.wait_frames(99 * 60 * 44100, timeout=300.0)
            try:
                return r.full()
            except Exception:
                pass
        if self.cd_source is None:
            raise RuntimeError("no CD source configured")
        if abort is not None:
            got = cd_drive.parse_cd_path(path)
            if got is not None and got[0] == "remote":
                return cd_network.fetch_track_samples(
                    got[1], got[3], abort=abort)
        return self.cd_source.samples(path)

    def _play_cdda(self, item: TrackRef) -> None:
        """Progressive CDDA playback (round 52; phase3B-5 adds the
        REMOTE share): the reader (drive ≈4× realtime, or the
        share's chunk stream) starts, and sound begins the moment
        ~2 s are buffered — cold full reads measured 30+ s, and
        that wait was the complaint.  Seeks stay valid as plain
        array indexes while the producer keeps ahead of the play
        head (1×); on completion the reader's RAM joins the LRU
        exactly like the preload path — ● RAM for every later
        play."""
        path = item.file_path
        rate = item.fmt.rate or 44100
        bits = item.fmt.bits or 16
        hit = self._image_cache.get(path)
        if hit is not None:
            self._play_samples(hit, rate, bits, item)
            return
        got = cd_drive.parse_cd_path(path)
        remote = got is not None and got[0] == "remote"
        if remote:
            key = self._wkey(path, 0, None)
            # phase3B-3 gate (kept): this playback owns the share —
            # a background download of ANOTHER window is cut here,
            # while one for THIS exact window is awaited and its
            # result reused instead of paying the read twice.
            self._stop_prefetch(key)
            ev = self._prefetch.get(key)
            if ev is not None:
                ev.wait(15.0)
                hit = self._image_cache.get(path)
                if hit is not None:
                    self._play_samples(hit, rate, bits, item)
                    return
        timing = bool(os.environ.get("PURE_PLAYER_CD_TIMING"))
        t0 = time.monotonic() if timing else 0.0
        duration = float(item.duration or 0.0)
        init_seek = 0
        if self._seek_to is not None:
            init_seek = self._clamp_pos(
                self._seek_to, rate, duration)
            self._seek_to = None
        init_base = (cd_drive.align_cd_frame(init_seek)
                     if init_seek > self._CD_FAST_SEEK_GAP else 0)
        reader = self._start_cd_reader(
            path, force=True, start_frame=init_base)
        if reader is None:
            hit = self._image_cache.get(path)      # raced to cache
            if hit is None:
                self.errorRaised.emit(
                    "CD トラックを開けませんでした（ドライブ未接続）")
                return
            if init_seek:
                self._seek_to = init_seek / rate
            if (self.mode == "pure" and not self.live
                    and self._try_play_cd_direct(item)):
                return
            self._play_samples(hit, rate, bits, item)
            return
        base = int(getattr(reader, "start_frame", 0) or 0)
        MIN_START = int(1.0 * rate)   # ~1 s preroll (≈176 KB s16)
        if not reader.done:
            reader.wait_frames(MIN_START, 30.0)
        t_wait = time.monotonic() if timing else 0.0
        if reader.error is not None:
            if self._cd_readers.get(path) is reader:
                self._cd_readers.pop(path, None)
            if remote and base == 0:
                # defensive compat: a share that cannot answer the
                # streamed GET still serves the whole-array request
                # — the exact pre-3B-5 path, unchanged.
                self._play_wav(item)
                return
            self.errorRaised.emit(
                f"CD 読み取りに失敗: {reader.error}")
            self._teardown_backend(drain=False)
            return
        out = self._make_output(rate, item.fmt.channels or 2, item)
        if out is None:
            return
        self._prepare_ring_output(out)
        if timing:
            t_out = time.monotonic()
            sys.stderr.write(
                f"[cd-timing] play remote={remote} start={base} "
                f"wait={(t_wait - t0) * 1000:.0f}ms "
                f"out={(t_out - t_wait) * 1000:.0f}ms "
                f"avail={reader.avail()}\n")
            sys.stderr.flush()
        self.stateChanged.emit("playing")
        step = max(int(rate * 0.25), 1)
        i = init_seek if init_seek >= base else base
        if i:
            self.bank.reset()
        self.pos_sec = i / rate
        self.positionChanged.emit(
            min(self.pos_sec, duration) if duration else self.pos_sec,
            duration)
        # batch2 (C-02): rebase the wall-clock anchor to the ACTUAL
        # start position — ``started = now`` after an initial seek
        # made _lead believe we ran ahead by that many seconds
        # (measured: freeze right after seeking a streamed track).
        started = time.monotonic() - (i / rate)

        def _reopen_at(target_i: int):
            nonlocal reader, base
            seek_base = cd_drive.align_cd_frame(target_i)
            ts0 = time.monotonic() if timing else 0.0
            nr = self._start_cd_reader(
                path, force=True, start_frame=seek_base)
            if nr is None:
                return target_i
            if not nr.done:
                nr.wait_frames(MIN_START, 30.0)
            if nr.error is not None:
                if self._cd_readers.get(path) is nr:
                    self._cd_readers.pop(path, None)
                return target_i
            reader = nr
            base = int(getattr(nr, "start_frame", 0) or 0)
            if timing:
                sys.stderr.write(
                    f"[cd-timing] fast-seek remote={remote} "
                    f"start={base} "
                    f"wait={(time.monotonic() - ts0) * 1000:.0f}ms "
                    f"avail={nr.avail()}\n")
                sys.stderr.flush()
            return max(base, target_i)

        while not self._stop.is_set() and not self._switch:
            if self._pause.is_set():
                t0 = time.monotonic()
                self._idle(0.15)
                # batch2: add the REAL elapsed pause time (the old
                # fixed 0.05 drifted every pause)
                started += time.monotonic() - t0
                sk = self._take_seek()
                if sk is not None:
                    new_i = self._clamp_pos(sk, rate, duration)
                    self.bank.reset()
                    flush = getattr(out, "flush", None)
                    if flush is not None:
                        flush()
                    if self._image_cache.get(path) is None:
                        far = (new_i < base or (
                            not reader.done and
                            (new_i - (base + reader.avail()))
                            > self._CD_FAST_SEEK_GAP))
                        if far:
                            new_i = _reopen_at(new_i)
                    i = new_i
                    started = time.monotonic() - (i / float(rate))
                    self.pos_sec = min(i / float(rate), duration)
                    self.positionChanged.emit(self.pos_sec, duration)
                continue
            if self._seek_to is not None:
                new_i = self._clamp_pos(self._seek_to, rate,
                                        duration)
                self._seek_to = None
                self.bank.reset()
                flush = getattr(out, "flush", None)
                if flush is not None:
                    flush()
                if self._image_cache.get(path) is None:
                    far = (new_i < base or (
                        not reader.done and
                        (new_i - (base + reader.avail()))
                        > self._CD_FAST_SEEK_GAP))
                    if far:
                        new_i = _reopen_at(new_i)
                i = new_i
                started = time.monotonic() - (i / rate)
                self.pos_sec = i / rate
                self.positionChanged.emit(
                    min(self.pos_sec, duration) if duration else self.pos_sec,
                    duration)
                continue
            cached = self._image_cache.get(path)
            if cached is not None:
                if i >= cached.shape[0]:
                    break
                chunk = cached[i:i + step]
            else:
                rel = i - base
                if rel < 0:
                    i = _reopen_at(i)
                    started = time.monotonic() - (i / rate)
                    continue
                if rel >= reader.avail():
                    if reader.done or reader.error is not None:
                        break        # end of the streamed track
                    # wait for reader to catch up (short gap)
                    reader.wait_frames(rel + step, 30.0)
                    continue
                chunk = reader.get(rel, step)
            if chunk.shape[0] == 0:
                continue
            if self.bank.active:
                chunk = self.bank.process(chunk, rate)
            self._spectrum_tap(chunk, rate)
            out.write(chunk)
            i += chunk.shape[0]
            self._idle()
            self.pos_sec = i / rate
            if not self._is_ultra_silence():
                self.positionChanged.emit(
                    min(self.pos_sec, duration) if duration
                    else self.pos_sec, duration)
            self._lead(out, started)
        if self._stop.is_set() or self._switch:
            self._teardown_backend(drain=False)
        else:
            nxt = self._peek_next_item()
            if (is_macos() and self.mode == "pure"
                    and nxt is not None
                    and (nxt.file_path or "").startswith("cd:")
                    and self._image_cache.get(nxt.file_path) is not None
                    and callable(getattr(out, "supports_direct", None))
                    and out.supports_direct()):
                try:
                    out.drain()
                except Exception:
                    pass
            self.positionChanged.emit(
                duration if duration else self.pos_sec, duration)
        # natural end: the whole-track reader completed; the array
        # joined the LRU via on_done — the backend may be reused
        # gapless for the next CD track (same rate/ch → same sig).

    @staticmethod
    def _clamp_pos(sec, rate: int, duration: float) -> int:
        """Seek target in SAMPLES, hard-clamped to what this track
        can actually produce (batch2: the old code only clamped ≥ 0;
        an overshoot read past the end / restarted the stream with a
        bogus negative anchor)."""
        s = max(0.0, float(sec))
        if duration:
            s = min(s, max(0.0, float(duration)))
        return int(s * max(1, int(rate)))

    def swap_queue_refs(self, refs: list) -> None:
        """Replace the queue items 1:1 (metadata reflow after a
        Search Metadata apply): same length/order keeps _order and
        the playing position valid, the live current ref is swapped
        too so bar/COVER VIEW show the new names immediately."""
        if len(refs) != len(self.queue):
            return
        cur_idx = None
        if self.current is not None:
            for i, old in enumerate(self.queue):
                if old is self.current:
                    cur_idx = i
                    break
        self.queue = list(refs)
        if cur_idx is not None and cur_idx < len(refs):
            self.current = refs[cur_idx]
        self.queueChanged.emit()
        if self.current is not None:
            self.trackChanged.emit(self.current)

    def _play_wav(self, item: TrackRef) -> None:
        info = item.fmt
        rate = info.rate
        data, _off = self._load_wav(item.file_path,
                                    item.start_sample,
                                    item.end_sample)
        # phase3B-3: a cold remote CD fetch just finished — the
        # current-track gate above opens; restart the chain
        # right away so the following tracks stream in the
        # background while THIS track plays.
        self._preload_kick()
        self._play_samples(data, rate, info.bits, item)

    def _play_decoded(self, item: TrackRef) -> None:
        # batch2 (C-02): a mode/device switch hands the live position
        # over through _seek_to — do NOT zero it here (the old code
        # restarted every switched stream at 0 s, and the header
        # looked frozen while the FFmpeg subprocess re-read from the
        # top).  Only a genuinely fresh track starts at 0.
        if self._seek_to is not None:
            self.pos_sec = max(0.0, float(self._seek_to))
            self._seek_to = None
        else:
            self.pos_sec = 0.0
        while not self._stop.is_set() and not self._switch:
            base = self.pos_sec
            target_rate = int(item.fmt.rate or 0)
            out_rate = 0
            if item.fmt.is_dsd:
                # Real-world ffmpeg decodes DSD64 to 352.8 kHz PCM; match
                # an integer-multiple rate supported by the active DAC/DDC
                # (176.4 kHz works on both RME and 192 kHz AES/EBU DDCs).
                dev = self._pick_alsa_dev() if is_macos() else None
                dev_rates = self._coreaudio_device_rates(
                    getattr(dev, "id", "") if dev else "")
                if dev_rates:
                    out_rate = next(
                        (r for r in (176400, 88200, 352800, 44100)
                         if r in dev_rates),
                        min(dev_rates))
                else:
                    out_rate = 176400 if self.mode == "pure" else 88200
                target_rate = out_rate
            st = decoder.FFStream(item.file_path, seek_sec=base,
                                  out_rate=out_rate)
            st.rate = target_rate or 44100
            st.channels = item.fmt.channels or 2
            ended = False
            got_audio = False
            try:
                st.start()
                if not item.fmt.is_dsd and (
                        not target_rate or not item.fmt.channels):
                    det = st.wait_detected(2.0)
                    if det:
                        if det.get("rate") and not out_rate:
                            st.rate = det["rate"]
                        if det.get("channels"):
                            st.channels = det["channels"]
                out = self._make_output(st.rate, st.channels, item)
                if out is None:
                    return
                self._prepare_ring_output(out)
                self.stateChanged.emit("playing")
                self.positionChanged.emit(self.pos_sec, item.duration)
                # batch2 (C-02): the wall-clock anchor is REBASED to
                # the resume position — started=now would make _lead
                # wait base seconds before writing again (measured:
                # switch at 30 s → total stall).
                started = time.monotonic() - base
                while not self._stop.is_set() and not self._switch:
                    if self._pause.is_set():
                        t0 = time.monotonic()
                        self._idle(0.15)
                        # batch2: the REAL pause duration, not the
                        # previous fixed 0.05 s per iteration
                        started += time.monotonic() - t0
                        continue
                    sk = self._take_seek()
                    if sk is not None:
                        pos = max(0.0, float(sk))
                        if item.duration:
                            pos = min(pos, float(item.duration))
                        self.pos_sec = pos
                        self.bank.reset()
                        flush = getattr(out, "flush", None)
                        if flush is not None:
                            flush()
                        break            # outer loop restarts at pos
                    chunk = st.read()
                    if chunk.size == 0:
                        ended = True
                        break
                    got_audio = True
                    if self.bank.active:
                        chunk = self.bank.process(chunk, st.rate)
                    self._spectrum_tap(chunk, st.rate)
                    out.write(chunk)
                    self._idle()
                    self.pos_sec = base
                    base += chunk.shape[0] / st.rate
                    if not self._is_ultra_silence():
                        self.positionChanged.emit(
                            self.pos_sec, item.duration)
                    self._lead(out, started)
            finally:
                # batch2: every exit path (stop / switch / seek /
                # exception) must terminate the ffmpeg child
                st.stop()
            if self._stop.is_set() or self._switch:
                self._teardown_backend(drain=False)
            if ended:
                if not got_audio and not self._stop.is_set() \
                        and not self._switch:
                    self.errorRaised.emit(
                        f"デコードに失敗しました: "
                        f"{os.path.basename(item.file_path)}")
                self.positionChanged.emit(
                    item.duration if item.duration else self.pos_sec,
                    item.duration)
                break

    def _idle(self, sec: float = 0.05) -> None:
        """Sleep on the audio thread (sink lives on the GUI thread).
        batch2: wait branches call this with 0.1–0.2 s ticks — the
        stop/pause reaction stays snappy while the old 0.05 s
        heartbeat no longer spins every wait loop."""
        time.sleep(sec)

    def _lead(self, out, started: float) -> None:
        """Pace a greedy consumer (Qt sink) against wall-clock time;
        backends with blocking writes (ALSA) set no lead_seconds.

        batch2: never wait here while PAUSED (the pause branch owns
        the wall-clock correction) or while a SEEK is pending (the
        seek branch rebases the anchor) — waiting between those two
        owners is what froze the UI after slider use."""
        lead = getattr(out, "lead_seconds", 0.0)
        if not lead:
            return
        while not self._stop.is_set() and not self._switch and \
                not self._pause.is_set() and \
                self._seek_to is None and \
                (self.pos_sec - (time.monotonic() - started)) > lead:
            self._idle(0.1)

    def _play_samples(self, samples: np.ndarray, rate: int,
                      bits: int, item: TrackRef) -> None:
        if samples.size == 0:
            return
        total = samples.shape[0]
        out = self._make_output(rate, samples.shape[1], item)
        if out is None:
            return
        self._prepare_ring_output(out)
        self.stateChanged.emit("playing")
        duration = total / rate
        step = max(int(rate * 0.25), 1)
        i = 0
        if self._seek_to is not None:
            # batch2 (C-02): clamp to the ACTUAL range and rebase
            # the anchor — an initial/switch seek position must not
            # count as "already played" wall time.
            i = self._clamp_sec(self._seek_to, duration, rate)
            i = min(i, total)
        self._seek_to = None
        started = time.monotonic() - (i / rate)
        self.pos_sec = min(i / rate, duration)
        self.positionChanged.emit(self.pos_sec, duration)
        while i < total and not self._stop.is_set() \
                and not self._switch:
            if self._pause.is_set():
                t0 = time.monotonic()
                self._idle(0.15)
                started += time.monotonic() - t0   # real pause time
                sk = self._take_seek()
                if sk is not None:
                    i = self._clamp_sec(sk, duration, rate)
                    i = min(i, total)
                    started = time.monotonic() - (i / float(rate))
                    self.bank.reset()
                    flush = getattr(out, "flush", None)
                    if flush is not None:
                        flush()
                    self.pos_sec = min(i / rate, duration)
                    self.positionChanged.emit(self.pos_sec, duration)
                continue
            sk = self._take_seek()
            if sk is not None:
                # seek while playing: reposition + flush the sink queue
                # + rebase the wall-clock pacing anchor (measured:
                # without this the slider had no effect on WAV plays)
                new_i = self._clamp_sec(sk, duration, rate)
                new_i = min(new_i, total)
                started = time.monotonic() - (new_i / float(rate))
                i = new_i
                self.bank.reset()   # clean filter state at a seek
                flush = getattr(out, "flush", None)
                if flush is not None:
                    flush()
                self.pos_sec = min(i / rate, duration)
                self.positionChanged.emit(self.pos_sec, duration)
                continue
            chunk = samples[i:i + step]
            i += step
            if self.bank.active:
                chunk = self.bank.process(chunk, rate)
            self._spectrum_tap(chunk, rate)
            out.write(chunk)
            self._idle()
            self.pos_sec = i / rate
            if not self._is_ultra_silence():
                self.positionChanged.emit(
                    min(self.pos_sec, duration), duration)
            self._lead(out, started)
        if self._stop.is_set() or self._switch:
            self._teardown_backend(drain=False)
        else:
            self.positionChanged.emit(duration, duration)
        # natural end: KEEP the backend and the BiquadBank state
        # (batch2/H-08 gapless).  The old unconditional close/re-open
        # was the audible gap between CUE tracks of one image.

    @staticmethod
    def _clamp_sec(sec, duration: float, rate: int) -> int:
        s = max(0.0, float(sec))
        if duration:
            s = min(s, max(0.0, float(duration)))
        return int(s * max(1, int(rate)))

    # ---------- shutdown (final audit round) ----------
    def shutdown(self, timeout: float = 3.0) -> None:
        """Ordered full stop for app exit:

        1. cancel all background workers (CddaReader subprocesses,
           the preload loop, pending prefetched decodes),
        2. request the playback loop to stop and JOIN both threads,
        3. free the RAM cache (munlock every pinned buffer first),
        4. hand the DAC back to PipeWire and un-suspend baloo.

        Idempotent — safe after a plain stop(), and safe to call
        twice (closeEvent + test teardown)."""
        self._stop.set()
        self._ctrl_evt.set()
        # phase3B-3: a direct shutdown() (no prior stop()) must cut
        # an in-flight remote CD download exactly like stop() does
        self._pl_abort.set()
        self._pause.clear()
        with self._ctl:
            self._restart = False
            self._gapless = False
        for r in list(self._cd_readers.values()):
            try:
                r.cancel()
            except Exception:
                pass
        with self._mtx:
            self._cd_readers.clear()
        self._pl_evt.set()
        me = threading.current_thread()
        for th in (self._thread, self._pl_thread):
            if th is not None and th is not me and th.is_alive():
                try:
                    th.join(timeout)
                except RuntimeError:
                    pass
        if self.backend is not None:
            try:
                self.backend.close()
            except Exception:
                pass
            self.backend = None
        self._out_sig = None
        self._engine = None
        if self._suspended_hw:
            try:
                from pure_player.core.backends.base import (
                    suspend_sink_for_hw,
                )
                suspend_sink_for_hw(self._suspended_hw, False)
            except Exception:
                pass
            self._suspended_hw = None
        self._image_cache.clear()
        self._raw_cache.clear()
        self._eng_preloaded.clear()
        try:
            from pure_player.core.backends import engine_client as ec
            ec.shutdown_shared_engine()
        except Exception:
            pass
        if self._baloo_suspended:
            try:
                optimizer.baloo(False)
            except Exception:
                pass
            self._baloo_suspended = False
        # Phase 2D-3: the sleep-suppression child must never
        # survive app exit (stop()/thread-end already reap; this
        # covers a shutdown() called without any playback).
        try:
            self.sleep_guard.stop()
        except Exception:
            pass
        self._thread = None
        self._pl_thread = None
