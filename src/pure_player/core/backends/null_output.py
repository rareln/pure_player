"""Null backend: simulated clock so --demo / CI / offscreen test runs
behave like real playback (no device present)."""
from __future__ import annotations

import time

import numpy as np

from pure_player.core.backends.base import OutputBackend, OutputDevice

NULL_DEVICE = OutputDevice("null", "Null Sink (simulation)", "null")


class NullOutput(OutputBackend):
    lead_seconds = 0.0   # the pacing below IS the clock

    def __init__(self):
        super().__init__(NULL_DEVICE)
        self._t0 = 0.0
        self._sim_ms = 0.0
        self._closed = False
        self.paused_at: float | None = None

    def open(self, rate: int, channels: int) -> bool:
        self.rate, self.channels = rate, channels
        self._t0 = time.monotonic()
        self._frames_written = 0
        self._closed = False
        return True

    def write(self, samples: np.ndarray) -> None:
        if samples.size == 0 or self._closed:
            return
        # consume in real time (no device, but honest pacing).
        # batch2: close() must end a running write() at once — the
        # old loop slept for the full chunk even after stop().
        needed = (self._frames_written + samples.shape[0]) \
            / self.rate
        while time.monotonic() - self._t0 < needed - 0.02:
            if self._closed:
                return
            if self.paused_at is not None:
                time.sleep(0.01)
                continue
            time.sleep(0.01)
        if self._closed:
            return
        self._frames_written += samples.shape[0]

    @property
    def position_frames(self) -> int:
        return self._frames_written

    def pause(self) -> None:
        self.paused_at = time.monotonic()

    def resume(self) -> None:
        if self.paused_at is not None:
            self._t0 += time.monotonic() - self.paused_at
            self.paused_at = None

    def close(self) -> None:
        self._closed = True

    def out_text(self) -> str:
        return f"Null (simulated) {self.rate // 1000}k"

    def path_parts(self) -> tuple[str, str]:
        from pure_player.core.models import rate_text
        return ("Null", f"simulated {rate_text(self.rate)}")
