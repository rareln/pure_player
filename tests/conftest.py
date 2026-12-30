"""Shared fixtures: demo library (synchronous scan) + settings."""
from __future__ import annotations

import pytest

from pure_player.core import demo, library_db
from pure_player.core.settings import Settings


@pytest.fixture()
def demo_root(tmp_path):
    music = demo.build_demo_dir(str(tmp_path))
    return str(tmp_path), music


@pytest.fixture()
def demo_db(demo_root):
    root, music = demo_root
    db = library_db.LibraryDB(str(root) + "/library.db")
    db.scan(music)
    return db


@pytest.fixture()
def demo_settings(demo_root):
    root, music = demo_root
    s = Settings(str(root) + "/settings.json")
    s.set("music_root", music)
    s.set("scale", 100)
    return s


@pytest.fixture()
def fake_cd_reader(monkeypatch):
    """Round 52: CDDA playback is progressive through
    ``cd_drive.CddaReader``.  This fixture swaps that class for a
    deterministic in-memory streamer (fills at FILL_RATE × realtime;
    content = a per-track tone) so playback-start, mid-read state
    and the final RAM caching are all testable without hardware."""
    import threading
    import time as _time

    import numpy as np

    from pure_player.core import cd_drive

    class FakeCddaReader:
        FILL_RATE = 12.0            # × realtime (fast, like -Z)
        SECONDS: dict = {}          # track → seconds override

        def __init__(self, device, track, speed=0, verify=False,
                     argv=None, on_done=None, start_frame=0,
                     end_frame=None):
            self.track = int(track)
            self.on_done = on_done
            secs = self.SECONDS.get(self.track,
                                    2.0 * float(self.track))
            full_total = int(secs * 44100)
            full_arr = self._tone(self.track, full_total)
            s0 = min(max(0, int(start_frame or 0)), full_total)
            s1 = (full_total if end_frame is None
                  else min(max(s0, int(end_frame)), full_total))
            self.start_frame = s0
            self.end_frame = end_frame
            self._arr = full_arr[s0:s1]
            self._total = self._arr.shape[0]
            self._frames = 0
            self._done = False
            self._error = None
            self._cancel = False
            self._cv = threading.Condition()

        @staticmethod
        def _tone(track, n):
            t = np.arange(n)
            v = 0.5 * np.sin(
                2 * np.pi * (200.0 * (1 + track)) * t / 44100.0)
            a = np.empty((n, 2), dtype=np.float64)
            a[:, 0] = v
            a[:, 1] = v
            return a

        def start(self):
            threading.Thread(target=self._pump,
                             daemon=True).start()

        def _pump(self):
            rate = max(1.0, self.FILL_RATE)
            try:
                while True:
                    step = max(1, int(44100 * 0.02 * rate))
                    with self._cv:
                        if self._cancel:
                            self._error = "cancelled"
                            break
                        self._frames = min(self._total,
                                           self._frames + step)
                        self._cv.notify_all()
                        if self._frames >= self._total:
                            break
                    _time.sleep(0.02)
            except Exception as exc:      # pragma: no cover
                self._error = str(exc)
            with self._cv:
                self._done = True
                self._cv.notify_all()
            cb = self.on_done
            if cb is not None and self._error is None:
                try:
                    cb()
                except Exception:
                    pass

        def cancel(self):
            with self._cv:
                self._cancel = True
                self._cv.notify_all()

        @property
        def done(self):
            with self._cv:
                return self._done

        @property
        def error(self):
            with self._cv:
                return self._error

        def avail(self):
            with self._cv:
                return self._frames

        def wait_frames(self, n, timeout=30.0):
            deadline = _time.monotonic() + max(0.0, timeout)
            with self._cv:
                while self._frames < n and not self._done:
                    left = deadline - _time.monotonic()
                    if left <= 0:
                        break
                    self._cv.wait(min(left, 0.2))
                return self._frames

        def get(self, pos, count):
            with self._cv:
                if pos >= self._frames:
                    return np.zeros((0, 2), dtype=np.float64)
                end = min(pos + count, self._frames)
                return self._arr[pos:end].copy()

        def full(self):
            with self._cv:
                if not self._done:
                    raise cd_drive.CdError("still reading")
                if self._error:
                    raise cd_drive.CdError(self._error)
                return self._arr.copy()

    monkeypatch.setattr(cd_drive, "CddaReader", FakeCddaReader)
    return FakeCddaReader


class _NullDevice:
    """QMediaDevices stand-in for a machine with NO audio output:
    ``isNull()`` is True, so every QtSinkOutput.open() fails and the
    player falls back to NullOutput (no speaker sound during tests)."""

    def isNull(self):
        return True

    def description(self):
        return ""

    def isFormatSupported(self, fmt):       # noqa: N802
        return False

    def preferredFormat(self):             # noqa: N802
        from PySide6.QtMultimedia import QAudioFormat
        return QAudioFormat()


class _NoDevicesQMD:
    """Fake QMediaDevices: the test bench is "audio-less hardware".
    audioOutputs()=[] keeps the capture engine from ever binding a
    real PipeWire sink; defaultAudioOutput()=null drives the
    documented NullOutput fallback."""

    @staticmethod
    def defaultAudioOutput():              # noqa: N802
        return _NullDevice()

    @staticmethod
    def audioOutputs():                    # noqa: N802
        return []


@pytest.fixture(autouse=True)
def isolate_environment(tmp_path, monkeypatch, request):
    """Final-audit batch 1: the suite must never touch the real
    machine — no user config/DB/units, no pactl/pw-metadata/systemctl,
    no baloo/mlock/RT scheduling, no speaker sound, no radio server.
    Individual tests may still monkeypatch any of these on top (their
    own patching runs after this fixture, so their stubs win)."""
    # --- 1. config / DB / systemd-user paths → tmp only ----------
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" /
                                            "share"))

    # --- 2. OS / PipeWire / systemd command layer ----------------
    # capture._run is THE subprocess entry for pactl/pw-metadata/
    # systemctl: record, never execute. Every higher-level reader
    # (sink_loaded / list_sink_inputs / current_latency / unit_*)
    # then sees an empty, deterministic machine.
    # batch4: _run is now wrapped by a short-TTL text cache and an
    # rc-tracking global — reset both so a per-test fake_run state
    # machine is never served a previous test's cached output.
    from pure_player.core import capture
    capture.invalidate_cache()
    monkeypatch.setattr(capture, "_LAST_RC", 0)
    monkeypatch.setattr(
        capture, "_run", lambda args, timeout=5.0: "")
    # keep the cache empty even when a test monkeypatches _run
    # itself later (its result must not survive the test):
    request.addfinalizer(capture.invalidate_cache)

    # base runs its own pactl subprocesses (device listing / sink
    # binding): silence those too.
    from pure_player.core.backends import base as base_mod
    monkeypatch.setattr(base_mod, "_pactl_sinks",
                        lambda *a, **k: "")

    # --- 3. optimizer: baloo / mlock / RT never touch the OS -----
    from pure_player.core import optimizer
    monkeypatch.setattr(optimizer, "try_realtime",
                        lambda priority=80: (False, "isolated"))
    monkeypatch.setattr(optimizer, "try_mlock",
                        lambda samples, attempts=True:
                        (False, "isolated"))
    monkeypatch.setattr(optimizer, "unlock", lambda samples: None)
    monkeypatch.setattr(optimizer, "baloo",
                        lambda suspend: "isolated")
    monkeypatch.setattr(optimizer, "baloo_status",
                        lambda: "isolated (test)")
    monkeypatch.setattr(optimizer, "rtprio_available",
                        lambda: False)
    monkeypatch.setattr(optimizer, "rtprio_limit", lambda: 0)
    monkeypatch.setattr(optimizer, "memlock_kb", lambda: 8192)

    # --- 4. audio default → NullOutput ---------------------------
    # Player device discovery (real /proc/asound + pactl) sees no
    # hardware; the Qt path sees no QMediaDevices → documented
    # NullBackend fallback (time-simulated position).
    from pure_player.core import player as player_mod
    monkeypatch.setattr(player_mod, "detect_dac",
                        lambda: ("No audio device (isolated)", []))
    monkeypatch.setattr(player_mod, "pulse_sinks", lambda: [])
    monkeypatch.setattr(base_mod, "detect_dac",
                        lambda: ("", []))
    monkeypatch.setattr(base_mod, "pulse_sinks", lambda: [])
    monkeypatch.setattr(base_mod, "suspend_sink_for_hw",
                        lambda hw, on: False)
    from PySide6 import QtMultimedia as _qtm
    monkeypatch.setattr(_qtm, "QMediaDevices", _NoDevicesQMD,
                        raising=False)
    from pure_player.core.backends import qt_output as qo_mod
    monkeypatch.setattr(qo_mod, "QMediaDevices", _NoDevicesQMD)

    # --- 5. external HTTP (Radio Browser) never real -------------
    from pure_player.core import radio
    monkeypatch.setattr(radio, "_get",
                        lambda url, timeout=8.0: {})
    monkeypatch.setattr(radio, "_get_text",
                        lambda url, timeout=8.0, max_bytes=524_288: "")
    monkeypatch.setattr(radio, "_rows_get",
                        lambda path_qs, limit=0: [])
    monkeypatch.setattr(radio, "server",
                        lambda force=False: "http://radio.invalid")
    monkeypatch.setattr(radio, "click_counter",
                        lambda uuid: None)

    # r-safety: logo fetching moved to urllib + a worker pool
    # (no Qt network objects remain in radio_view).  The module's
    # single opener entry point is stubbed: every logo candidate
    # fails fast and the view's queue drains without any network I/O
    # (real logo tests inject their own fake _net and still run
    # unchanged).
    from pure_player.ui import radio_view as rv_mod

    def _no_open(req, timeout=0.0):
        raise OSError("network isolated in tests")

    monkeypatch.setattr(rv_mod, "_url_open", _no_open)
    yield
