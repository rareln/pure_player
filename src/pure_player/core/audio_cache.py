"""Bounded LRU RAM caches with optional physical mlock pinning for audio playback.

Extracted from ``player.py``; ``_WavCache`` and ``_RawPcmCache`` remain
re-exported from ``pure_player.core.player`` for backward compatibility.
"""
from __future__ import annotations

import threading
from collections import OrderedDict

import numpy as np

from pure_player.core import optimizer, riff_wav


class _WavCache:
    """LRU RAM cache of decoded float64 WAV data (measured: first
    play of an album pays 1.2s+ of decode; revisits and hover
    prefetch then switch in <50ms like same-album tracks).

    Round 48: exact usage accounting for the live RAM readout, and
    optional mlock pinning of the buffers (munlock happens on LRU
    eviction — without it the memlock budget leaks permanently once
    the OS privilege is granted; without the privilege try_mlock
    simply fails and the cache behaves as plain RAM)."""

    def __init__(self, max_bytes: int, on_change=None) -> None:
        self.max = max(max_bytes, 128 << 20)
        self._d: OrderedDict[str, np.ndarray] = OrderedDict()
        self._locked: set[str] = set()
        self._usage = 0
        self._lock = threading.Lock()
        self._on_change = on_change

    def _notify(self) -> None:
        cb = self._on_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def get(self, path: str) -> np.ndarray | None:
        with self._lock:
            a = self._d.get(path)
            if a is not None:
                self._d.move_to_end(path)
            return a

    @staticmethod
    def _release(evicted: list[tuple[str, np.ndarray, bool]]) -> None:
        """munlock ONLY buffers that were actually pinned: a munlock
        on un-locked memory is meaningless work (and hides book-
        keeping bugs — measured audit round: every eviction paid it)."""
        for _k, victim, was_locked in evicted:
            if was_locked:
                optimizer.unlock(victim)

    def _pop_locked(self, key: str,
                    evicted: list[tuple[str, np.ndarray, bool]]
                    ) -> np.ndarray:
        victim = self._d.pop(key)
        self._usage -= victim.nbytes
        was = key in self._locked
        self._locked.discard(key)
        evicted.append((key, victim, was))
        return victim

    def put(self, path: str, arr: np.ndarray,
            mlock: bool = False) -> None:
        evicted: list[tuple[str, np.ndarray, bool]] = []
        with self._lock:
            if path in self._d:
                self._pop_locked(path, evicted)
            self._d[path] = arr
            self._d.move_to_end(path)
            self._usage += arr.nbytes
            while self._usage > self.max and len(self._d) > 1:
                k, _v = next(iter(self._d.items()))
                self._pop_locked(k, evicted)
        if mlock:
            ok, _msg = optimizer.try_mlock(arr)
            if ok:
                with self._lock:
                    if self._d.get(path) is arr:
                        self._locked.add(path)
                    else:
                        evicted.append((path, arr, True))
        self._release(evicted)
        self._notify()

    def set_max(self, new_max: int) -> None:
        """Resize the budget AND evict down to it immediately
        (lowering the Settings RAM limit must free memory at once —
        not only on the next put)."""
        evicted: list[tuple[str, np.ndarray, bool]] = []
        with self._lock:
            self.max = max(int(new_max), 128 << 20)
            while self._usage > self.max and len(self._d) > 1:
                k, _v = next(iter(self._d.items()))
                self._pop_locked(k, evicted)
        self._release(evicted)
        self._notify()

    def trim_to(self, target_bytes: int) -> None:
        """Evict oldest entries (incl. last if needed) until usage <= target."""
        limit = max(0, int(target_bytes))
        evicted: list[tuple[str, np.ndarray, bool]] = []
        with self._lock:
            while self._usage > limit and self._d:
                k, _v = next(iter(self._d.items()))
                self._pop_locked(k, evicted)
        self._release(evicted)
        self._notify()

    def unlock_all(self) -> None:
        """Drop every mlock pin (Settings ▸ SysOptimizer m-lock went
        OFF mid-session): buffers stay cached, only the OS pin goes."""
        with self._lock:
            items = [self._d[k] for k in list(self._locked)
                     if k in self._d]
            self._locked.clear()
        for arr in items:
            optimizer.unlock(arr)
        self._notify()

    def clear(self) -> None:
        """Full flush (app shutdown): munlock every pinned buffer,
        then drop every array."""
        with self._lock:
            items = [(k, a) for k, a in self._d.items()]
            locked = set(self._locked)
            self._d.clear()
            self._locked.clear()
            self._usage = 0
        for k, arr in items:
            if k in locked:
                optimizer.unlock(arr)
        self._notify()

    def usage(self) -> int:
        with self._lock:
            return self._usage

    def count(self) -> int:
        with self._lock:
            return len(self._d)

    def locked_count(self) -> int:
        with self._lock:
            return len(self._locked)


class _RawPcmCache:
    """v1.5.0 Pure Direct integer-PCM LRU cache (no float64 expansion).

    Stores RawPcm objects directly in native WAV/FLAC integer width (2B–4B
    per sample instead of 8B float64), cutting RAM footprint by up to 4x.
    """

    def __init__(self, max_bytes: int, on_change=None) -> None:
        self.max = max(max_bytes, 128 << 20)
        self._d: OrderedDict[str, riff_wav.RawPcm] = OrderedDict()
        self._usage = 0
        self._lock = threading.Lock()
        self._on_change = on_change

    def _notify(self) -> None:
        cb = self._on_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def get(self, key: str) -> riff_wav.RawPcm | None:
        with self._lock:
            item = self._d.get(key)
            if item is not None:
                self._d.move_to_end(key)
            return item

    def put(self, key: str, item: riff_wav.RawPcm) -> None:
        with self._lock:
            old = self._d.pop(key, None)
            if old is not None:
                self._usage -= old.nbytes
            self._d[key] = item
            self._d.move_to_end(key)
            self._usage += item.nbytes
            while self._usage > self.max and len(self._d) > 1:
                _k, victim = self._d.popitem(last=False)
                self._usage -= victim.nbytes
        self._notify()

    def set_max(self, new_max: int) -> None:
        with self._lock:
            self.max = max(int(new_max), 128 << 20)
            while self._usage > self.max and len(self._d) > 1:
                _k, victim = self._d.popitem(last=False)
                self._usage -= victim.nbytes
        self._notify()

    def trim_to(self, target_bytes: int) -> None:
        limit = max(0, int(target_bytes))
        with self._lock:
            while self._usage > limit and self._d:
                _k, victim = self._d.popitem(last=False)
                self._usage -= victim.nbytes
        self._notify()

    def clear(self) -> None:
        with self._lock:
            self._d.clear()
            self._usage = 0
        self._notify()

    def usage(self) -> int:
        with self._lock:
            return self._usage

    def count(self) -> int:
        with self._lock:
            return len(self._d)

