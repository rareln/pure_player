"""Desktop / DSP path: QtMultimedia QAudioSink (float32 → PipeWire →
DAC, coexists with other apps; on macOS the same class maps to
CoreAudio, satisfying the AGENTS.md §1 swappability requirement)."""
from __future__ import annotations

import sys
import threading
import time
from collections import deque

import numpy as np
from PySide6.QtCore import QIODevice, QObject, Qt, QTimer, Signal
from PySide6.QtMultimedia import (
    QAudioFormat,
    QAudioSink,
    QMediaDevices,
)

from pure_player.core.backends.base import OutputBackend, OutputDevice

SampleFormat = QAudioFormat.SampleFormat

# ── Buffer headroom (Albums-scroll round) ──────────────────────
# Measured: the old 256 KiB cap holds only ~85 ms at 384 kHz — a
# GUI-thread stutter (album grid painting) drained it and the
# running stream underran (音切れ). The sink buffer is now sized
# from the ACTUAL rate: ~0.75 s of float32 for every rate 44.1k…
# 384k, never below 0.25 s / 64 KiB, never above 4 MiB; the
# player's lead grows 0.25 -> 0.4 s. Position/seek math reads
# bytes_queued() directly, seek uses flush() and STOP closes the
# sink (sink.stop()), so operation response stays immediate while
# transient GUI load no longer starves the stream.
LEAD_SECONDS = 0.4
BUFFER_TARGET_SECONDS = 0.75
BUFFER_MIN_SECONDS = 0.25
BUFFER_MAX_BYTES = 4 * 1024 * 1024
_VOL_GAMMA = 2.4


def perceptual_volume(lin: float) -> float:
    """Map UI slider 0..1 to perceptual logarithmic-like linear gain.

    QAudioSink.setVolume() takes linear amplitude: a raw linear slider
    drops only -6 dB at 50% and collapses sharply below 20%. Raising
    to power 2.4 matches audio A-taper pots closely (1.0 -> 0.0 dB
    bit-clean, 0.8 -> -4.7 dB, 0.5 -> -14.5 dB, 0.1 -> -48 dB, 0 -> 0).
    """
    v = max(0.0, min(float(lin), 1.0))
    if v <= 0.0:
        return 0.0
    if v >= 1.0:
        return 1.0
    return float(v ** _VOL_GAMMA)


def sink_buffer_bytes(rate: int, channels: int) -> int:
    """QAudioSink buffer size for any rate 44.1k…384k: ~0.75 s of
    float32 output, floored at 0.25 s / 64 KiB and capped at
    4 MiB — headroom without unbounded stop/seek latency."""
    rate = max(1, int(rate))
    frame = max(1, int(channels)) * 4
    want = int(rate * frame * BUFFER_TARGET_SECONDS)
    floor = max(64 * 1024, int(rate * frame * BUFFER_MIN_SECONDS))
    return max(floor, min(want, BUFFER_MAX_BYTES))


def _short_sink_name(desc: str) -> str:
    """User rule round 26: the header DAC chip must not carry the
    model-number parenthetical or the role suffix — "Babyface
    (23380862) アナログステレオ" would elide the whole chip;
    "Babyface" fits and still names the device."""
    import re
    s = re.sub(r"\s*\([^)]*\)", "", desc)
    s = re.sub(r"\s*(アナログステレオ|アナログ出力|アナログモノラル|"
               r"デジタルステレオ|デジタル出力|ステレオ出力|"
               r"ヘッドホン出力|ステレオ|analog( stereo| output)*"
               r"|digital( stereo| output)*|stereo( duplex)?"
               r"|surround.*|hdmi.*|headphones?)\s*$",
               "", s, flags=re.IGNORECASE)
    return s.strip() or desc.strip()


def _shared_output_name() -> str:
    """Name of the shared Desktop/DSP engine per OS (Mac Phase 1):
    PipeWire on Linux (unchanged wording), CoreAudio on macOS —
    QAudioSink maps to CoreAudio there — and a generic label
    anywhere else.  Checked at call time so tests can simulate the
    platform via sys.platform."""
    if sys.platform == "linux":
        return "PipeWire"
    if sys.platform == "darwin":
        return "CoreAudio"
    return "System Audio"


def current_sink_name() -> str:
    """Description of the OS default output (PipeWire sink).  The
    device dropdown runs `pactl set-default-sink`, and QMediaDevices
    follows that instantly — so the header's DAC chip can show the
    REAL target even while nothing is playing (user point round 25:
    the DAC label used to say "default sink" forever)."""
    try:
        dev = QMediaDevices.defaultAudioOutput()
        if not dev.isNull():
            return _short_sink_name(dev.description()
                                    or "default sink")
    except Exception:
        pass
    return "default sink"


class _PushDevice(QIODevice):
    """Feed bytes into QAudioSink at the rate the sink requests.

    Measured (Qt FFmpeg backend): readData must NOT return an empty
    chunk while the stream is alive — an empty read is treated as EOF
    and the sink silently stops pulling (no sound at all).  So we
    block here until the player thread feeds data, and close() ends
    the stream explicitly."""

    def __init__(self, chunk_bytes: int = 16384, frame_bytes: int = 8):
        super().__init__()
        # measured: QAudioSink only pulls from devices that are
        # actually opened for reading (missing this = silent output)
        self.open(QIODevice.OpenModeFlag.ReadOnly
                  | QIODevice.OpenModeFlag.Unbuffered)
        self._cond = threading.Condition()
        self._pieces: list[bytes] = []
        self._pending = b""
        self._active = True
        self.chunk = chunk_bytes
        self._frame_bytes = max(4, int(frame_bytes))

    def feed(self, data: bytes) -> None:
        with self._cond:
            self._pieces.append(data)
            self._cond.notify_all()

    def bytesAvailable(self) -> int:  # noqa: N802
        # measured: QIODevice's default returns -1 for sequential
        # devices, so the Qt FFmpeg pump never calls readData and
        # the stream plays silence forever.  Must report real data.
        with self._cond:
            return len(self._pending) + sum(len(p)
                                            for p in self._pieces)

    def stop(self) -> None:
        """End the stream: pending data is flushed, then EOF."""
        with self._cond:
            self._active = False
            self._cond.notify_all()

    def readData(self, maxlen: int) -> bytes:  # noqa: N802
        # measured rule: while active, never return a short/empty
        # chunk (Qt reads that as EOF) — wait briefly, then pad with
        # silence; real underruns cannot happen because the player
        # loop keeps a positive lead against wall-clock time.
        # batch2: the wait cap was 0.5 s — at every PAUSE the GUI
        # pump sat inside readData half a second (slow resume, slow
        # close). 30 ms covers one 48 kHz float32-stereo period;
        # beyond that the silence padding keeps the stream alive.
        with self._cond:
            fb = self._frame_bytes
            want = (maxlen // fb) * fb if maxlen >= fb else maxlen
            if want <= 0:
                return b""
            end = time.monotonic() + 0.03
            while len(self._pending) < want and self._active:
                if self._pieces:
                    self._pending += self._pieces.pop(0)
                    continue
                remaining = end - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(min(0.01, remaining))
            out = self._pending[:want]
            self._pending = self._pending[want:]
            if self._active and len(out) < want:
                out += b"\x00" * (want - len(out))
            return out

    def writeData(self, data: bytes) -> int:  # noqa: N802
        self.feed(bytes(data))
        return len(data)


class _MacPushPumper(QObject):
    """GUI-thread pumper for macOS Qt6 QAudioSink native C++ push mode.

    On macOS (QDarwinAudioSink), pull mode invokes a Python QIODevice's
    readData() override directly from CoreAudio's realtime HAL callback
    thread — acquiring the Python GIL inside the realtime audio callback
    and causing severe crackling/distortion.  In push mode (`sink.start()`
    with no argument), CoreAudio reads 100% inside Qt's native C++ ring
    buffer with zero Python calls on the realtime thread, while this
    lightweight GUI-thread pumper feeds frame-aligned chunks into it.
    """

    _kick = Signal()

    def __init__(self, owner: QtSinkOutput):
        super().__init__()
        self._owner = owner
        self._kick.connect(self.drain, Qt.ConnectionType.QueuedConnection)
        self._timer = QTimer(self)
        self._timer.setInterval(15)
        self._timer.timeout.connect(self.drain)

    def start(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def stop(self) -> None:
        self._timer.stop()

    def kick(self) -> None:
        try:
            self._kick.emit()
        except RuntimeError:
            pass

    def drain(self) -> None:
        self._owner._drain_push_queue()


class QtSinkOutput(OutputBackend):
    """float64 in → float32 out through QAudioSink (PipeWire / CoreAudio)."""

    #: batch4 (C-10): descriptions of our OWN virtual sink — opening
    #: the player/capture output there would feed the signal back
    #: into its own input (self-loopback / oscillation).
    VIRTUAL_DESCS = {"pure player", "pureplayer", "pure"}

    @classmethod
    def _is_virtual_desc(cls, desc: str) -> bool:
        return (desc or "").strip().lower() in cls.VIRTUAL_DESCS

    def __init__(self, device: OutputDevice):
        super().__init__(device)
        self.sink: QAudioSink | None = None
        self.io: _PushDevice | None = None
        self._native_io: QIODevice | None = None
        self._pumper: _MacPushPumper | None = None
        self._push_lock = threading.Lock()
        self._push_q: deque[bytes] = deque()
        self._push_pending = b""
        self._push_queued_bytes = 0
        self._frame_bytes = 8
        self.sink_desc = ""
        self.last_error = ""
        self._paused = False

    def open(self, rate: int, channels: int,
             device_desc: str | None = None,
             allow_default: bool = True) -> bool:
        self.close()
        fmt = QAudioFormat()
        fmt.setChannelCount(channels)
        fmt.setSampleRate(rate)
        fmt.setSampleFormat(SampleFormat.Float)
        # measured API: format probing lives on QAudioDevice, NOT on
        # QAudioSink (isFormatSupported does not exist there).  The
        # target is chosen via `pactl set-default-sink` (System
        # Capture / device dropdown); defaultAudioOutput follows it.
        # Round 44: `device_desc` pins an explicit QAudioDevice —
        # measured QMediaDevices enumerates every PipeWire sink
        # (RME/HDMI/controller/Pure), so the capture engine can keep
        # feeding the real DAC even when the default becomes Pure
        # Player (Route All) — no loopback.
        # batch4: `allow_default=False` (capture engine, and the
        # player while Route-All is ON) FORBIDS the implicit default
        # and the virtual sink — an unresolved/unmatched explicit
        # target fails safely instead of oscillating into the sink.
        dev = None
        if device_desc:
            want_l = device_desc.strip().lower()
            outs = list(QMediaDevices.audioOutputs())
            for d in outs:
                if (d.description() or "") == device_desc:
                    dev = d
                    break
            if dev is None:
                for d in outs:
                    dl = (d.description() or "").strip().lower()
                    if dl and (dl == want_l or want_l in dl or dl in want_l):
                        dev = d
                        break
        if dev is None or dev.isNull():
            if not allow_default:
                self.last_error = (
                    "指定された出力先が見つかりません "
                    "（既定フォールバック禁止: ループバック回避）")
                return False
            dev = QMediaDevices.defaultAudioOutput()
        if dev.isNull():
            self.last_error = "no default audio output"
            return False
        if (self._is_virtual_desc(dev.description())
                and not allow_default):
            self.last_error = ("仮想シンク (Pure Player) への出力は"
                               "拒否しました（ループバック回避）")
            return False
        self.sink_desc = dev.description() or "default sink"
        if not dev.isFormatSupported(fmt):
            # On macOS (e.g. immediately after releasing CoreAudio HogMode at
            # a high sample rate), fall back to the OS default shared output
            # if allowed so radio/shared playback does not silently drop to
            # NullOutput.
            if allow_default and device_desc:
                fb = QMediaDevices.defaultAudioOutput()
                if not fb.isNull() and fb.isFormatSupported(fmt):
                    dev = fb
                    self.sink_desc = dev.description() or "default sink"
            if not dev.isFormatSupported(fmt):
                pref = dev.preferredFormat()
                self.last_error = (
                    f"format {rate}Hz float rejected by "
                    f"{dev.description()} "
                    f"(prefers {pref.sampleRate()}Hz/"
                    f"{pref.channelCount()}ch/"
                    f"{pref.sampleFormat().name})")
                return False
        self.sink = QAudioSink(dev, fmt)
        if getattr(self.sink.error(), "name", "") != "NoError":
            self.last_error = (
                f"QAudioSink error {self.sink.error().name}")
            self.sink = None
            return False
        # measured: default internal buffer pulls far slower than the
        # stream rate (queue grows unbounded, delayed+partial output).
        # sink_buffer_bytes keeps the sink pulling ahead of the
        # player's pacing at EVERY rate — the old 256 KiB cap was
        # ~85 ms at 384 kHz (the measured Albums-scroll 音切れ).
        self._frame_bytes = max(4, int(channels) * 4)
        buf_sz = sink_buffer_bytes(rate, channels)
        buf_sz = (buf_sz // self._frame_bytes) * self._frame_bytes
        try:
            self.sink.setBufferSize(buf_sz)
        except Exception:
            pass
        if sys.platform == "darwin":
            # Native C++ push mode on macOS: zero Python callbacks on
            # CoreAudio's realtime IOProc thread (eliminates GIL crackling).
            with self._push_lock:
                self._push_q.clear()
                self._push_pending = b""
                self._push_queued_bytes = 0
            self.io = None
            self._native_io = self.sink.start()
            err_name = getattr(self.sink.error(), "name", "NoError")
            if self._native_io is None or err_name != "NoError":
                first_desc = self.sink_desc
                self.last_error = (
                    f"QAudioSink push start failed "
                    f"(io={'ok' if self._native_io is not None else 'None'}, "
                    f"error={err_name}, dev={first_desc})")
                self.close()
                # Only fall back to the OS default device if it is genuinely
                # a DIFFERENT device — retrying the exact same DAC here would
                # just repeat AudioOutputUnitStart(EAGAIN) and double GUI lag.
                if allow_default and device_desc:
                    fb = QMediaDevices.defaultAudioOutput()
                    fb_desc = (fb.description() or "") if not fb.isNull() else ""
                    if (fb_desc and fb_desc != first_desc
                            and fb.isFormatSupported(fmt)):
                        self.sink_desc = fb_desc
                        self.sink = QAudioSink(fb, fmt)
                        if getattr(self.sink.error(), "name", "") == "NoError":
                            try:
                                self.sink.setBufferSize(buf_sz)
                            except Exception:
                                pass
                            self._native_io = self.sink.start()
                            fb_err = getattr(
                                self.sink.error(), "name", "NoError")
                            if (self._native_io is not None
                                    and fb_err == "NoError"):
                                self.last_error = ""
                            else:
                                self.last_error = (
                                    f"QAudioSink fallback start failed "
                                    f"(error={fb_err}, dev={fb_desc})")
                                self.close()
                                return False
                        else:
                            self.sink = None
                            return False
                    else:
                        return False
                else:
                    return False
            self._pumper = _MacPushPumper(self)
            self._pumper.start()
        else:
            self._native_io = None
            self._pumper = None
            self.io = _PushDevice(frame_bytes=self._frame_bytes)
            self.sink.start(self.io)
        self.rate, self.channels = rate, channels
        self._frames_written = 0
        self._paused = False
        # the player loop paces itself against this lead (the Qt sink
        # greedily buffers available bytes: no implicit backpressure).
        # 0.25 -> 0.4 s under GUI load; response stays snappy: seek
        # flushes the queue and STOP closes the sink immediately.
        self.lead_seconds = LEAD_SECONDS
        return True

    def _drain_push_queue(self) -> None:
        """GUI-thread drain into Qt's native C++ ring buffer (macOS)."""
        sink = self.sink
        nio = self._native_io
        if sink is None or nio is None or self._paused:
            return
        fb = self._frame_bytes
        try:
            free = int(sink.bytesFree())
        except Exception:
            return
        avail = (free // fb) * fb
        if avail <= 0:
            return
        chunk = b""
        with self._push_lock:
            if not self._push_pending and not self._push_q:
                return
            buf = self._push_pending
            while len(buf) < avail and self._push_q:
                buf += self._push_q.popleft()
            take = min(len(buf), avail)
            take = (take // fb) * fb
            if take > 0:
                chunk = buf[:take]
                self._push_pending = buf[take:]
                self._push_queued_bytes = max(
                    0, self._push_queued_bytes - take)
            else:
                self._push_pending = buf
        if chunk:
            try:
                written = int(nio.write(chunk))
            except Exception:
                return
            if 0 <= written < len(chunk):
                rem = chunk[written:]
                with self._push_lock:
                    self._push_pending = rem + self._push_pending
                    self._push_queued_bytes += len(rem)

    def set_volume(self, lin: float) -> None:
        if self.sink is not None:
            try:
                self.sink.setVolume(perceptual_volume(lin))
            except Exception:
                pass

    def write(self, samples: np.ndarray) -> None:
        # batch2: local references — close() runs on the GUI thread
        # while this method runs on the player thread; re-reading
        # self.io after a None-assignment raced (AttributeError on
        # .feed at STOP exactly mid-write, seen in shutdown stress)
        sink, io, nio = self.sink, self.io, self._native_io
        if sink is None:
            return
        f32 = np.clip(samples, -1.0, 1.0).astype("<f4")
        raw = f32.tobytes(order="C")
        if nio is not None:
            with self._push_lock:
                self._push_q.append(raw)
                self._push_queued_bytes += len(raw)
            pumper = self._pumper
            if pumper is not None:
                pumper.kick()
            self._frames_written += samples.shape[0]
            return
        if io is None:
            return
        io.feed(raw)
        self._frames_written += samples.shape[0]

    def bytes_queued(self) -> int:
        if self._native_io is not None:
            with self._push_lock:
                py_q = self._push_queued_bytes
            sink = self.sink
            qt_q = 0
            if sink is not None:
                try:
                    qt_q = max(0, int(sink.bufferSize()) - int(sink.bytesFree()))
                except Exception:
                    qt_q = 0
            return py_q + qt_q
        if self.io is None:
            return 0
        with self.io._cond:
            return (sum(len(p) for p in self.io._pieces)
                    + len(self.io._pending))

    def latency_seconds(self) -> float:
        """Estimated audio latency from write() to audible output (sec)."""
        rate = max(1, int(self.rate or 44100))
        ch = max(1, int(self.channels or 2))
        queued_sec = self.bytes_queued() / float(rate * ch * 4)
        # Qt's internal ring buffer adds ~bufferSize when using _PushDevice
        if self._native_io is None and self.sink is not None:
            try:
                qt_q = max(0, int(self.sink.bufferSize())
                           - int(self.sink.bytesFree()))
                queued_sec += qt_q / float(rate * ch * 4)
            except Exception:
                pass
        hw_pad = 0.025 if sys.platform == "linux" else 0.020
        return max(0.0, min(queued_sec + hw_pad, 1.8))

    @property
    def position_frames(self) -> int:
        return self._frames_written - max(
            0, self.bytes_queued() // (self.channels * 4))

    def flush(self) -> None:
        """Drop queued bytes (used on seek)."""
        if self._native_io is not None:
            with self._push_lock:
                self._push_q.clear()
                self._push_pending = b""
                self._push_queued_bytes = 0
                self._frames_written = 0
            return
        if self.io is not None:
            with self.io._cond:
                self.io._pieces.clear()
                self.io._pending = b""
                self._frames_written = 0

    def reset_push_sink(self) -> None:
        """GUI-thread flush of Qt's native push ring buffer on seek (macOS)."""
        if self.sink is None or self._native_io is None:
            return
        with self._push_lock:
            self._push_q.clear()
            self._push_pending = b""
            self._push_queued_bytes = 0
            self._frames_written = 0
        try:
            self.sink.reset()
            self._native_io = self.sink.start()
            if self._paused:
                self.sink.suspend()
        except Exception:
            pass

    def pause(self) -> None:
        # the signals fire on every pause()/resume() request; the
        # state is owned here so redundant suspend()/resume() calls
        # on the GUI thread are suppressed (SinkHost整理)
        if self.sink is not None and not self._paused:
            self._paused = True
            self.sink.suspend()

    def resume(self) -> None:
        if self.sink is not None and self._paused:
            self._paused = False
            self.sink.resume()
            if self._pumper is not None:
                self._pumper.kick()

    def close(self) -> None:
        if self._pumper is not None:
            try:
                self._pumper.stop()
                self._pumper.deleteLater()
            except Exception:
                pass
            self._pumper = None
        with self._push_lock:
            self._push_q.clear()
            self._push_pending = b""
            self._push_queued_bytes = 0
        self._native_io = None
        if self.io is not None:
            self.io.stop()      # end stream first: unblocks readData
            try:
                self.io.close()
            except Exception:
                pass
        if self.sink is not None:
            try:
                self.sink.stop()
            except Exception:
                pass
            try:
                # Explicitly release the underlying macOS CoreAudio
                # AudioUnit handle immediately (with GC paused in Pure
                # Direct, waiting for Python GC left the shared unit
                # alive and blocked subsequent Hog/AudioDeviceStart).
                self.sink.reset()
            except Exception:
                pass
            try:
                self.sink.deleteLater()
            except Exception:
                pass
            self.sink = None
        self.io = None

    def out_text(self) -> str:
        return (f"{_shared_output_name()} → default sink "
                f"float32/{self.rate // 1000}k [DSP active]")

    def path_parts(self) -> tuple[str, str]:
        from pure_player.core.models import rate_text
        return (_shared_output_name(),
                f"32bit Float/{rate_text(self.rate)}")


class SinkHost(QObject):
    """Owns the real QAudioSink on the GUI thread.

    Measured: a QAudioSink created on a raw Python thread never pulls
    data (no Qt event dispatcher exists on such threads → the stream
    node exists but outputs silence).  The player thread therefore only
    feeds bytes; every sink lifecycle call is executed here (GUI)."""

    _openReq = Signal(int, int, str, bool)
    _closeReq = Signal()
    _pauseReq = Signal()
    _resumeReq = Signal()
    _volReq = Signal(float)
    _flushReq = Signal()

    def __init__(self):
        super().__init__()
        self.backend: QtSinkOutput | None = None
        self._rq = threading.Lock()   # serialize lifecycle requests
        self._state_lk = threading.Lock()
        self._active_slot: tuple[threading.Event, list] | None = None
        self._res = False
        self.err = ""
        # batch5: once the app is closing, a request_close() from a
        # player/capture worker must NOT wait for the GUI event
        # loop — during closeEvent the GUI thread is joining those
        # very workers, so the handshake could never complete.
        self._down = False
        self._openReq.connect(self._do_open)
        self._closeReq.connect(self._do_close)
        self._pauseReq.connect(self._do_pause)
        self._resumeReq.connect(self._do_resume)
        self._volReq.connect(self._do_vol)
        self._flushReq.connect(self._do_flush)

    def begin_shutdown(self) -> None:
        """GUI-thread, non-blocking, idempotent: close the stream
        NOW and make every later/queued lifecycle request a no-op.
        closeEvent calls this on both hosts BEFORE joining any
        worker — the sink is released first, workers can only ever
        find a closed (or closing) host, never a hanging handshake."""
        self._down = True
        self.close()
        with self._state_lk:
            slot = self._active_slot
            self._active_slot = None
        if slot is not None:
            ev, res_box = slot
            res_box[0] = False
            ev.set()

    def _take_slot(self):
        with self._state_lk:
            slot = self._active_slot
            self._active_slot = None
            return slot

    def _finish_slot(self, slot, ok: bool, err: str = "") -> bool:
        """Complete the current request slot. Returns True if a caller was
        still waiting for it, False if the request had already timed out."""
        self._res = ok
        if err:
            self.err = err
        elif ok:
            self.err = ""
        if slot is None:
            return False
        ev, res_box = slot
        res_box[0] = ok
        res_box[1] = err
        ev.set()
        return True

    def _do_open(self, rate: int, ch: int, desc: str = "",
                 allow_default: bool = True) -> None:
        slot = self._take_slot()
        if self._down:
            self._finish_slot(slot, False, "アプリを終了中です")
            return
        if slot is None:
            # Stale queued open whose caller already timed out (or direct
            # stray emit after timeout): never open a zombie sink.
            return
        self.close()
        b = QtSinkOutput(OutputDevice("", "default", "sink"))
        ok = b.open(rate, ch, desc or None,
                    allow_default=allow_default)
        err = b.last_error
        if ok:
            ev, res_box = slot
            if res_box[2]:
                # Caller timed out while QtSinkOutput.open() was blocked:
                # discard the late sink immediately instead of leaking it.
                b.close()
                return
            self.backend = b
            self._finish_slot(slot, True, "")
        else:
            self._finish_slot(slot, False, err)

    def _do_close(self) -> None:
        slot = self._take_slot()
        self.close()
        self._finish_slot(slot, True, "")

    def _do_pause(self) -> None:
        if self.backend is not None:
            self.backend.pause()

    def _do_resume(self) -> None:
        if self.backend is not None:
            self.backend.resume()

    def _do_vol(self, v: float) -> None:
        if self.backend is not None:
            self.backend.set_volume(v)

    def _do_flush(self) -> None:
        slot = self._take_slot()
        if self.backend is not None:
            self.backend.reset_push_sink()
        self._finish_slot(slot, True, "")

    def close(self) -> None:
        if self.backend is not None:
            self.backend.close()
            self.backend = None

    def _request(self, emit) -> bool:
        with self._rq:
            if self._down:
                return False
            ev = threading.Event()
            # res_box = [ok, err, timed_out]
            res_box: list = [False, "", False]
            slot = (ev, res_box)
            with self._state_lk:
                if self._down:
                    return False
                self._active_slot = slot
            emit()
            # v1.1.0 + v1.7.1: per-request Event + timed_out flag guarantees
            # a timed-out open never poisons the next request or leaks a sink.
            waited = ev.wait(10.0)
            if not waited:
                res_box[2] = True
                with self._state_lk:
                    if self._active_slot is slot:
                        self._active_slot = None
                self.err = "audio output open timed out"
                return False
            self.err = res_box[1]
            return bool(res_box[0])

    def open(self, rate: int, ch: int,
             device_desc: str | None = None,
             allow_default: bool = True) -> bool:
        return self._request(lambda: self._openReq.emit(
            rate, ch, device_desc or "", bool(allow_default)))

    def request_close(self) -> bool:
        return self._request(self._closeReq.emit)

    def request_flush(self) -> bool:
        return self._request(self._flushReq.emit)

    def pause(self) -> None:
        self._pauseReq.emit()

    def resume(self) -> None:
        self._resumeReq.emit()


class RemoteSinkOutput(OutputBackend):
    """Player-thread facade over SinkHost (lifecycle on GUI thread,
    thread-safe byte feeding from this thread)."""

    def __init__(self, host: SinkHost):
        super().__init__(OutputDevice("", "default", "sink"))
        self._host = host
        self.last_error = ""
        self.lead_seconds = LEAD_SECONDS

    def open(self, rate: int, channels: int,
             device_desc: str | None = None,
             allow_default: bool = True) -> bool:
        ok = self._host.open(rate, channels, device_desc,
                             allow_default)
        self.last_error = self._host.err
        if ok:
            self.rate, self.channels = rate, channels
        return ok

    def write(self, samples: np.ndarray) -> None:
        b = self._host.backend
        if b is not None and samples.size:
            b.write(samples)

    def bytes_queued(self) -> int:
        b = self._host.backend
        return b.bytes_queued() if b is not None else 0

    def latency_seconds(self) -> float:
        b = self._host.backend
        return b.latency_seconds() if b is not None else 0.0

    @property
    def position_frames(self) -> int:
        b = self._host.backend
        return b.position_frames if b is not None else 0

    def flush(self) -> None:
        b = self._host.backend
        if b is not None:
            b.flush()
            if getattr(b, "_native_io", None) is not None:
                self._host.request_flush()

    def pause(self) -> None:
        self._host.pause()

    def resume(self) -> None:
        self._host.resume()

    def close(self) -> None:
        self._host.request_close()

    def set_volume(self, lin: float) -> None:
        self._host._volReq.emit(max(0.0, min(lin, 1.0)))

    def out_text(self) -> str:
        b = self._host.backend
        if b is not None:
            return b.out_text()
        return f"{_shared_output_name()} (inactive)"

    def path_parts(self) -> tuple[str, str]:
        b = self._host.backend
        if b is not None:
            return b.path_parts()
        return (_shared_output_name(), "—")
