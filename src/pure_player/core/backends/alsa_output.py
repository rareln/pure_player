"""Pure Direct: exclusive ALSA hw: output, S32_LE (measured: the RME
Babyface speaks only S32_LE; 16/24-bit data is bit-expanded with a
reversible left shift — no scaling, no resampling)."""
from __future__ import annotations

import ctypes
import threading

import numpy as np

from pure_player.core import riff_wav
from pure_player.core.backends.base import OutputBackend, OutputDevice

SND_PCM_FORMAT_S32_LE = 10
SND_ACCESS_RW_INTERLEAVED = 3
_ENOSYS = -38    # pause/drop unsupported on some hw: streams


class AlsaLib:
    _lib: ctypes.CDLL | None = None
    _lock = threading.Lock()

    @classmethod
    def load(cls) -> ctypes.CDLL | None:
        if cls._lib is not None:
            return cls._lib
        with cls._lock:
            if cls._lib is None:
                try:
                    lib = ctypes.CDLL("libasound.so.2")
                except OSError:
                    return None
                # measured fix: snd_pcm_set_params takes unsigned int latency
                lib.snd_pcm_set_params.argtypes = [
                    ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                    ctypes.c_uint, ctypes.c_uint, ctypes.c_int,
                    ctypes.c_uint]
                lib.snd_pcm_set_params.restype = ctypes.c_int
                lib.snd_pcm_open.argtypes = [
                    ctypes.POINTER(ctypes.c_void_p), ctypes.c_char_p,
                    ctypes.c_int, ctypes.c_uint]
                lib.snd_pcm_open.restype = ctypes.c_int
                lib.snd_pcm_writei.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
                lib.snd_pcm_writei.restype = ctypes.c_long
                lib.snd_pcm_wait.argtypes = [ctypes.c_void_p,
                                             ctypes.c_int]
                lib.snd_pcm_wait.restype = ctypes.c_int
                lib.snd_pcm_recover.argtypes = [ctypes.c_void_p,
                                                ctypes.c_int,
                                                ctypes.c_int]
                lib.snd_pcm_recover.restype = ctypes.c_int
                for fn in ("snd_pcm_close", "snd_pcm_drop",
                           "snd_pcm_prepare", "snd_pcm_drain"):
                    getattr(lib, fn).argtypes = [ctypes.c_void_p]
                    getattr(lib, fn).restype = ctypes.c_int
                lib.snd_pcm_pause.argtypes = [ctypes.c_void_p,
                                              ctypes.c_int]
                lib.snd_pcm_pause.restype = ctypes.c_int
                cls._lib = lib
            return cls._lib


class AlsaExclusiveOutput(OutputBackend):
    """RAM-on-memory exclusive path; period ~50 ms (measured OK)."""

    # batch2: NO _lead() pacing — snd_pcm_writei on a blocking hw:
    # stream IS the backpressure (measured real-time 1:1). The old
    # 0.25 s "insurance" only added a cap that could never bite.
    lead_seconds = 0.0

    def __init__(self, device: OutputDevice, src_bits: int = 24,
                 buffer_us: int = 500000):
        super().__init__(device)
        self.lib = AlsaLib.load()
        self._h: ctypes.c_void_p | None = None
        self._oplk = threading.RLock()   # handle ops are serialized
        self._abort = threading.Event()  # unblocks write loops on stop/close
        self.src_bits = src_bits
        # latency target for snd_pcm_set_params (default = the
        # measured real-time-safe 500 ms)
        self.buffer_us = max(50000, min(int(buffer_us), 2000000))
        self.out_rate = 0
        self.out_bits = 0
        self.out_format = "S32LE"
        self.integer_mode = True
        self.dop_active = False
        self.last_error = ""
        self.last_open_rc = 0

    @property
    def bit_perfect(self) -> bool:
        return self._h is not None

    def open(self, rate: int, channels: int) -> bool:
        with self._oplk:
            self._close_unlocked()
            if self.lib is None:
                self.last_error = "libasound.so.2 not found"
                return False
            h = ctypes.c_void_p()
            rc_open = int(self.lib.snd_pcm_open(
                ctypes.byref(h), self.device.id.encode(), 0, 0))
            self.last_open_rc = rc_open
            if rc_open != 0:
                self.last_error = (
                    f"cannot open {self.device.id} (err {rc_open})")
                return False
            self._abort.clear()
            # measured rule (alsa_avail probe): (0, 500000) yields a
            # ~0.5 s buffer and perfect real-time consumption (single
            # writei of 6.0 s audio accepted in 5.49 s wall). Passing
            # a positive 6th argument collapses the buffer to 16
            # frames → stream dies instantly, so this exact pair is
            # kept.
            r = self.lib.snd_pcm_set_params(
                h, SND_PCM_FORMAT_S32_LE, SND_ACCESS_RW_INTERLEAVED,
                channels, rate, 0, self.buffer_us)
            if r != 0:
                self.lib.snd_pcm_close(h)
                self.last_error = f"{self.device.id} cannot do S32 " \
                                  f"@{rate} (err {r})"
                return False
            self._h = h
            self.rate = self.out_rate = rate
            self.channels = channels
            self.out_bits = 32
            self._frames_written = 0
            self.last_error = ""
            return True

    def set_source_bits(self, bits: int) -> None:
        self.src_bits = max(8, min(bits, 32))

    def set_dop_mode(self, active: bool) -> None:
        self.dop_active = bool(active)

    def latency_seconds(self) -> float:
        return max(0.0, float(self.buffer_us) / 1_000_000.0 * 0.5)

    def _write_flat_s32(self, flat: np.ndarray) -> None:
        ch = max(1, int(self.channels))
        usable = (flat.size // ch) * ch
        if usable <= 0:
            return
        if usable != flat.size:
            flat = np.ascontiguousarray(flat[:usable])
        holder = (ctypes.c_char * flat.nbytes).from_buffer(flat)
        base = ctypes.cast(holder, ctypes.c_void_p).value
        total = flat.size
        done = 0
        stall_iters = 0
        while done < total and not self._abort.is_set():
            frames_left = (total - done) // ch
            if frames_left <= 0:
                break
            with self._oplk:
                h = self._h
                if h is None or self._abort.is_set():
                    break
                n = self.lib.snd_pcm_writei(
                    h, base + done * 4, frames_left)
                if n == -11 or n == 0:
                    stall_iters += 1
                    if stall_iters > 50:  # ~5s zero progress (device gone)
                        break
                    self.lib.snd_pcm_wait(h, 50)
                    continue
                if n < 0:
                    if self.lib.snd_pcm_recover(h, n, 0) < 0:
                        break
                    continue
                stall_iters = 0
                done += n * ch
                self._frames_written += n

    def write_packed(self, data: bytes) -> None:
        """Write pre-packed S32_LE bytes directly to ALSA hw: (v1.5.0
        zero-float integer / DoP path)."""
        if not data or self._abort.is_set():
            return
        frame_bytes = 4 * max(1, int(self.channels))
        usable = (len(data) // frame_bytes) * frame_bytes
        if usable <= 0:
            return
        mv = memoryview(data)[:usable]
        arr = np.frombuffer(mv, dtype="<i4")
        flat = np.ascontiguousarray(arr).reshape(-1)
        self._write_flat_s32(flat)

    def can_reuse_for(self, src_bits: int, dop: bool = False) -> bool:
        """ALSA hw: always speaks S32_LE → 16/24/32-bit PCM and DoP
        can continue seamlessly without close/re-open at same rate."""
        if self._h is None:
            return False
        if dop:
            return self.out_bits >= 24
        return self.out_bits >= src_bits

    def write(self, samples: np.ndarray) -> None:
        if samples.size == 0 or self._abort.is_set():
            return
        s32 = riff_wav.bit_shift_to_s32(samples, self.src_bits)
        flat = np.ascontiguousarray(s32).reshape(-1)
        self._write_flat_s32(flat)

    def drain(self) -> None:
        with self._oplk:
            if self._h is not None:
                self.lib.snd_pcm_drain(self._h)

    def pause(self) -> None:
        with self._oplk:
            if self._h is not None:
                r = self.lib.snd_pcm_pause(self._h, 1)
                # batch2: many hw: streams answer -ENOSYS to pause —
                # keep the stream usable (drop/restart covers seeks)
                if r == _ENOSYS:
                    self.lib.snd_pcm_drop(self._h)

    def resume(self) -> None:
        self._abort.clear()
        with self._oplk:
            if self._h is not None:
                r = self.lib.snd_pcm_pause(self._h, 0)
                if r == _ENOSYS:
                    self.lib.snd_pcm_prepare(self._h)

    def drop(self) -> None:
        self._abort.set()
        with self._oplk:
            if self._h is not None:
                self.lib.snd_pcm_drop(self._h)

    def flush(self) -> None:
        # batch2: drop WITHOUT prepare leaves the stream in a broken
        # state (subsequent writei returns -EIO) — seek-while-
        # playing in Pure Direct silently died at the first write.
        # prepare puts it back to RUNNING, exactly what the measured
        # seek test needed.
        self._abort.set()
        with self._oplk:
            if self._h is None:
                return
            self.lib.snd_pcm_drop(self._h)   # -ENOSYS tolerated
            self.lib.snd_pcm_prepare(self._h)
            self._abort.clear()

    def close(self) -> None:
        self._abort.set()
        with self._oplk:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        if self._h is not None:
            self.lib.snd_pcm_close(self._h)
            self._h = None

    def out_text(self) -> str:
        short = self.device.name.split(" ")[0]
        ftag = "DoP" if self.dop_active else f"{self.out_bits}b"
        return (f"ALSA {self.device.id} [{short} "
                f"{ftag}/{self.out_rate // 1000}k] "
                f"[Bit-Perfect]")

    def path_parts(self) -> tuple[str, str]:
        from pure_player.core.models import dop_label, rate_text
        ftag = (dop_label(self.out_rate) if self.dop_active
                else "32bit Int")
        return ("ALSA",
                f"{ftag}/{rate_text(self.out_rate)}")
