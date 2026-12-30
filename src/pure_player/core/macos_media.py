"""macOS Now Playing & Media Key integration (MPNowPlayingInfoCenter /
MPRemoteCommandCenter via libmacos_nowplaying.dylib).

Design:
- Event-driven only (0 wakeups/s during Pure Silence / Ultra Silence playback):
  macOS advances elapsed playback time autonomously from `playbackRate = 1.0`,
  so we only push updates on track change, play/pause/stop state transitions,
  and explicit seeks.
- C callbacks from MediaPlayer.framework are marshaled onto the Qt GUI thread
  via a queued Qt Signal (`_cmdReceived`) before invoking app callbacks.
- On non-macOS platforms or when `libmacos_nowplaying.dylib` has not been
  built yet, `MacMediaController.start()` is a silent no-op and never raises.
"""
from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Qt, Signal

NP_CMD_PLAY = 1
NP_CMD_PAUSE = 2
NP_CMD_TOGGLE = 3
NP_CMD_STOP = 4
NP_CMD_NEXT = 5
NP_CMD_PREV = 6
NP_CMD_SEEK_ABS = 7

NP_STATE_STOPPED = 0
NP_STATE_PLAYING = 1
NP_STATE_PAUSED = 2

_CMD_MAP: dict[int, str] = {
    NP_CMD_PLAY: "play",
    NP_CMD_PAUSE: "pause",
    NP_CMD_TOGGLE: "play_pause",
    NP_CMD_STOP: "stop",
    NP_CMD_NEXT: "next_track",
    NP_CMD_PREV: "prev_track",
    NP_CMD_SEEK_ABS: "seek_abs",
}

_CB_TYPE = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_double)


def dylib_path() -> Path:
    from pure_player.core import runtime
    return runtime.native_binary_path("libmacos_nowplaying.dylib")


def command_name(cmd_id: int) -> str:
    return _CMD_MAP.get(int(cmd_id), "")


def state_code(state: str) -> int:
    s = (state or "").lower()
    if s == "playing":
        return NP_STATE_PLAYING
    if s == "paused":
        return NP_STATE_PAUSED
    return NP_STATE_STOPPED


def build_now_playing_payload(
    ref: Any,
    state: str,
    pos_sec: float = 0.0,
    cover_path: str = "",
    icy_title: str = "",
) -> dict[str, Any]:
    """Build normalized Now Playing fields (pure helper, unit-testable)."""
    st_code = state_code(state)
    rate = 1.0 if st_code == NP_STATE_PLAYING else 0.0
    if ref is None:
        return {
            "title": "Pure Player",
            "artist": "",
            "album": "",
            "art_path": "",
            "duration": 0.0,
            "elapsed": 0.0,
            "rate": 0.0,
            "state": NP_STATE_STOPPED,
        }
    title = (icy_title or getattr(ref, "title", "") or "").strip() or "Pure Player"
    artist = (getattr(ref, "performer", "") or "").strip()
    album = (getattr(ref, "album", "") or "").strip()
    dur = max(0.0, float(getattr(ref, "duration", 0.0) or 0.0))
    elapsed = max(0.0, float(pos_sec or 0.0))
    if dur > 0.0:
        elapsed = min(elapsed, dur)
    art = cover_path if (cover_path and os.path.isfile(cover_path)) else ""
    return {
        "title": title,
        "artist": artist,
        "album": album,
        "art_path": art,
        "duration": dur,
        "elapsed": elapsed,
        "rate": rate,
        "state": st_code,
    }


class MacMediaController(QObject):
    """Bridge between MainWindow playback state and macOS MediaPlayer."""

    _cmdReceived = Signal(int, float)

    def __init__(
        self,
        callbacks: dict[str, Callable[..., Any]],
        position_cb: Callable[[], float] | None = None,
        parent: QObject | None = None,
        lib: Any = None,
    ):
        super().__init__(parent)
        self._callbacks = dict(callbacks)
        self._position_cb = position_cb or (lambda: 0.0)
        self._lib = lib
        self._cb_ref: Any = None
        self._active = False
        self._ref: Any = None
        self._cover_path = ""
        self._icy_title = ""
        self._state = "stopped"
        self._cmdReceived.connect(
            self._dispatch_cmd, Qt.ConnectionType.QueuedConnection)

    @property
    def active(self) -> bool:
        return self._active

    def _load_lib(self) -> Any:
        if self._lib is not None:
            return self._lib
        if sys.platform != "darwin":
            return None
        p = dylib_path()
        if not p.is_file():
            return None
        try:
            lib = ctypes.CDLL(str(p))
            lib.np_init.argtypes = [_CB_TYPE]
            lib.np_init.restype = ctypes.c_int
            lib.np_update_info.argtypes = [
                ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p,
                ctypes.c_char_p, ctypes.c_double, ctypes.c_double,
                ctypes.c_double, ctypes.c_int,
            ]
            lib.np_update_info.restype = None
            lib.np_clear.argtypes = []
            lib.np_clear.restype = None
            lib.np_shutdown.argtypes = []
            lib.np_shutdown.restype = None
            self._lib = lib
            return lib
        except OSError:
            return None

    def start(self) -> bool:
        if self._active:
            return True
        lib = self._load_lib()
        if lib is None:
            return False

        def _on_c_cmd(cmd: int, arg: float) -> None:
            try:
                self._cmdReceived.emit(int(cmd), float(arg))
            except RuntimeError:
                pass

        self._cb_ref = _CB_TYPE(_on_c_cmd)
        try:
            rc = int(lib.np_init(self._cb_ref))
        except Exception:
            self._cb_ref = None
            return False
        self._active = (rc == 0)
        return self._active

    def stop(self) -> None:
        if not self._active:
            return
        self._active = False
        lib = self._lib
        if lib is not None:
            try:
                lib.np_shutdown()
            except Exception:
                pass
        self._cb_ref = None

    def _dispatch_cmd(self, cmd: int, arg: float) -> None:
        name = command_name(cmd)
        fn = self._callbacks.get(name)
        if not callable(fn):
            return
        try:
            if name == "seek_abs":
                fn(float(arg))
            else:
                fn()
        except Exception:
            pass

    def _push(self, pos_override: float | None = None) -> None:
        if not self._active or self._lib is None:
            return
        if self._ref is None:
            try:
                self._lib.np_clear()
            except Exception:
                pass
            return
        try:
            pos = (float(pos_override) if pos_override is not None
                   else float(self._position_cb()))
        except Exception:
            pos = 0.0
        payload = build_now_playing_payload(
            self._ref, self._state, pos,
            cover_path=self._cover_path, icy_title=self._icy_title)
        try:
            self._lib.np_update_info(
                payload["title"].encode("utf-8"),
                payload["artist"].encode("utf-8"),
                payload["album"].encode("utf-8"),
                payload["art_path"].encode("utf-8"),
                float(payload["duration"]),
                float(payload["elapsed"]),
                float(payload["rate"]),
                int(payload["state"]),
            )
        except Exception:
            pass

    def update_track(self, ref: Any, cover_path: str = "",
                     icy_title: str = "") -> None:
        self._ref = ref
        self._cover_path = cover_path or ""
        self._icy_title = icy_title or ""
        self._push()

    def update_state(self, state: str) -> None:
        self._state = (state or "stopped").lower()
        self._push()

    def update_position(self, pos_sec: float) -> None:
        """Push an updated elapsed timestamp after an explicit user seek."""
        self._push(pos_override=max(0.0, float(pos_sec or 0.0)))
