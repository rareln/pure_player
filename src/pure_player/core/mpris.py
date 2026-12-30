"""Linux KDE Plasma / freedesktop MPRIS2 D-Bus integration (v1.6.8).

Exposes ``org.mpris.MediaPlayer2.pure_player`` on the session D-Bus so
hardware media keys, KDE Plasma media controller widgets, and lock-screen
controls work natively on Linux (Kubuntu).

Design:
- Pure helper functions (``build_metadata``, ``playback_status``,
  ``loop_status``) are completely QtDBus-free so unit tests verify them
  on any platform or headless CI.
- On macOS or whenever no session D-Bus is connected (offscreen tests,
  containers), ``MprisController.start()`` is a silent no-op and never
  raises or spawns subprocesses.
"""
from __future__ import annotations

import math
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import ClassInfo, Property, QObject, Slot

MPRIS_SERVICE = "org.mpris.MediaPlayer2.pure_player"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
IFACE_ROOT = "org.mpris.MediaPlayer2"
IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
IFACE_PROPS = "org.freedesktop.DBus.Properties"


def playback_status(state: str) -> str:
    """Map internal Player state ('playing'|'paused'|'stopped') to MPRIS2."""
    s = (state or "").lower()
    if s == "playing":
        return "Playing"
    if s == "paused":
        return "Paused"
    return "Stopped"


def loop_status(repeat_mode: int) -> str:
    """Map Player REPEAT_OFF/ALL/ONE (0/1/2) to MPRIS2 LoopStatus."""
    if repeat_mode == 2:
        return "Track"
    if repeat_mode == 1:
        return "Playlist"
    return "None"


def repeat_from_loop_status(status: str) -> int:
    """Inverse of ``loop_status``."""
    s = (status or "").lower()
    if s == "track":
        return 2
    if s == "playlist":
        return 1
    return 0


def build_metadata(ref: Any, cover_path: str = "",
                   icy_title: str = "") -> dict[str, Any]:
    """Build an MPRIS2 Metadata dictionary for a TrackRef (or None)."""
    if ref is None:
        return {}
    tid = int(getattr(ref, "track_id", 0) or 0)
    if tid > 0:
        track_path = f"/org/pure_player/track/{tid}"
    elif tid < 0:
        track_path = f"/org/pure_player/track/n{abs(tid)}"
    else:
        track_path = "/org/pure_player/track/current"
    title = (icy_title or getattr(ref, "title", "") or "").strip()
    artist = (getattr(ref, "performer", "") or "").strip()
    album = (getattr(ref, "album", "") or "").strip()
    dur = float(getattr(ref, "duration", 0.0) or 0.0)
    meta: dict[str, Any] = {
        "mpris:trackid": track_path,
        "xesam:title": title or "Pure Player",
    }
    if artist:
        meta["xesam:artist"] = [artist]
    if album:
        meta["xesam:album"] = album
    if dur > 0.0:
        meta["mpris:length"] = int(round(dur * 1_000_000))
    if cover_path and os.path.isfile(cover_path):
        try:
            meta["mpris:artUrl"] = Path(cover_path).resolve().as_uri()
        except Exception:
            pass
    return meta


try:
    from PySide6.QtDBus import (
        QDBusAbstractAdaptor,
        QDBusConnection,
        QDBusMessage,
        QDBusObjectPath,
    )
    _HAS_DBUS = True
except Exception:  # pragma: no cover
    _HAS_DBUS = False


if _HAS_DBUS:

    @ClassInfo({"D-Bus Interface": IFACE_ROOT})
    class _RootAdaptor(QDBusAbstractAdaptor):
        def __init__(self, ctrl: MprisController):
            super().__init__(ctrl)
            self._ctrl = ctrl

        @Property(bool)
        def CanQuit(self) -> bool:  # noqa: N802
            return True

        @Property(bool)
        def CanRaise(self) -> bool:  # noqa: N802
            return True

        @Property(bool)
        def HasTrackList(self) -> bool:  # noqa: N802
            return False

        @Property(str)
        def Identity(self) -> str:  # noqa: N802
            return "Pure Player"

        @Property(str)
        def DesktopEntry(self) -> str:  # noqa: N802
            return "pure_player"

        @Property("QStringList")
        def SupportedUriSchemes(self) -> list[str]:  # noqa: N802
            return []

        @Property("QStringList")
        def SupportedMimeTypes(self) -> list[str]:  # noqa: N802
            return []

        @Slot()
        def Raise(self) -> None:  # noqa: N802
            self._ctrl._call("raise_window")

        @Slot()
        def Quit(self) -> None:  # noqa: N802
            self._ctrl._call("quit_app")


    @ClassInfo({"D-Bus Interface": IFACE_PLAYER})
    class _PlayerAdaptor(QDBusAbstractAdaptor):
        def __init__(self, ctrl: MprisController):
            super().__init__(ctrl)
            self._ctrl = ctrl

        @Property(str)
        def PlaybackStatus(self) -> str:  # noqa: N802
            return self._ctrl._status

        @Property(str)
        def LoopStatus(self) -> str:  # noqa: N802
            return self._ctrl._loop

        @LoopStatus.setter
        def LoopStatus(self, val: str) -> None:  # noqa: N802
            self._ctrl._call("set_repeat", repeat_from_loop_status(val))

        @Property(float)
        def Rate(self) -> float:  # noqa: N802
            return 1.0

        @Property(bool)
        def Shuffle(self) -> bool:  # noqa: N802
            return self._ctrl._shuffle

        @Shuffle.setter
        def Shuffle(self, on: bool) -> None:  # noqa: N802
            self._ctrl._call("set_shuffle", bool(on))

        @Property("QVariantMap")
        def Metadata(self) -> dict[str, Any]:  # noqa: N802
            out = dict(self._ctrl._meta)
            tid = out.get("mpris:trackid")
            if isinstance(tid, str):
                out["mpris:trackid"] = QDBusObjectPath(tid)
            return out

        @Property(float)
        def Volume(self) -> float:  # noqa: N802
            return self._ctrl._volume

        @Volume.setter
        def Volume(self, val: float) -> None:  # noqa: N802
            try:
                fv = float(val)
            except (TypeError, ValueError):
                return
            if not math.isfinite(fv):
                return
            self._ctrl._call("set_volume", max(0.0, min(1.0, fv)))

        @Property("qlonglong")
        def Position(self) -> int:  # noqa: N802
            return self._ctrl._position_us()

        @Property(float)
        def MinimumRate(self) -> float:  # noqa: N802
            return 1.0

        @Property(float)
        def MaximumRate(self) -> float:  # noqa: N802
            return 1.0

        @Property(bool)
        def CanGoNext(self) -> bool:  # noqa: N802
            return True

        @Property(bool)
        def CanGoPrevious(self) -> bool:  # noqa: N802
            return True

        @Property(bool)
        def CanPlay(self) -> bool:  # noqa: N802
            return True

        @Property(bool)
        def CanPause(self) -> bool:  # noqa: N802
            return True

        @Property(bool)
        def CanSeek(self) -> bool:  # noqa: N802
            return self._ctrl._can_seek

        @Property(bool)
        def CanControl(self) -> bool:  # noqa: N802
            return True

        @Slot()
        def Next(self) -> None:  # noqa: N802
            self._ctrl._call("next_track")

        @Slot()
        def Previous(self) -> None:  # noqa: N802
            self._ctrl._call("prev_track")

        @Slot()
        def Pause(self) -> None:  # noqa: N802
            self._ctrl._call("pause")

        @Slot()
        def PlayPause(self) -> None:  # noqa: N802
            self._ctrl._call("play_pause")

        @Slot()
        def Stop(self) -> None:  # noqa: N802
            self._ctrl._call("stop")

        @Slot()
        def Play(self) -> None:  # noqa: N802
            self._ctrl._call("play")

        @Slot("qlonglong")
        def Seek(self, offset_us: int) -> None:  # noqa: N802
            if not self._ctrl._can_seek:
                return
            self._ctrl._call("seek_rel", float(offset_us) / 1_000_000.0)

        @Slot(QDBusObjectPath, "qlonglong")
        def SetPosition(self, tid: QDBusObjectPath,
                        pos_us: int) -> None:  # noqa: N802
            if not self._ctrl._can_seek:
                return
            want_tid = self._ctrl._meta.get("mpris:trackid", "")
            got_tid = tid.path() if hasattr(tid, "path") else str(tid or "")
            if want_tid and got_tid != want_tid:
                return
            if pos_us < 0:
                return
            length_us = int(self._ctrl._meta.get("mpris:length", 0) or 0)
            if length_us > 0 and pos_us > length_us:
                return
            self._ctrl._call("seek_abs", float(pos_us) / 1_000_000.0)


class MprisController(QObject):
    """Lifecycle-safe MPRIS2 session bus publisher (Linux only)."""

    def __init__(self, callbacks: dict[str, Callable[..., Any]],
                 position_cb: Callable[[], float] | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._cbs = dict(callbacks)
        self._pos_cb = position_cb
        self._status = "Stopped"
        self._loop = "None"
        self._shuffle = False
        self._volume = 0.8
        self._can_seek = True
        self._meta: dict[str, Any] = {}
        self._registered = False
        self._service_name = MPRIS_SERVICE
        self._bus = None
        self._root_ad = None
        self._player_ad = None

    @property
    def active(self) -> bool:
        return self._registered

    def _call(self, name: str, *args: Any) -> None:
        fn = self._cbs.get(name)
        if fn is not None:
            try:
                fn(*args)
            except Exception:
                pass

    def _position_us(self) -> int:
        if self._pos_cb is None:
            return 0
        try:
            return max(0, int(round(float(self._pos_cb()) * 1_000_000)))
        except Exception:
            return 0

    def start(self) -> bool:
        """Register on the Linux session D-Bus if available."""
        if sys.platform != "linux" or not _HAS_DBUS or self._registered:
            return False
        try:
            bus = QDBusConnection.sessionBus()
            if not bus.isConnected():
                return False
            self._root_ad = _RootAdaptor(self)
            self._player_ad = _PlayerAdaptor(self)
            if not bus.registerObject(MPRIS_PATH, self):
                return False
            svc = MPRIS_SERVICE
            if not bus.registerService(svc):
                svc = f"{MPRIS_SERVICE}.instance{os.getpid()}"
                if not bus.registerService(svc):
                    bus.unregisterObject(MPRIS_PATH)
                    return False
            self._bus = bus
            self._service_name = svc
            self._registered = True
            return True
        except Exception:
            return False

    def stop(self) -> None:
        """Cleanly unregister on shutdown."""
        if not self._registered or self._bus is None:
            return
        try:
            self._bus.unregisterObject(MPRIS_PATH)
            self._bus.unregisterService(self._service_name)
        except Exception:
            pass
        for ad in (self._root_ad, self._player_ad):
            if ad is not None:
                try:
                    ad.deleteLater()
                except RuntimeError:
                    pass
        self._root_ad = None
        self._player_ad = None
        self._registered = False
        self._bus = None

    def emit_seeked(self, pos_sec: float) -> None:
        if not self._registered or self._bus is None:
            return
        try:
            fv = float(pos_sec)
            if not math.isfinite(fv):
                return
            us = max(0, int(round(fv * 1_000_000)))
            msg = QDBusMessage.createSignal(
                MPRIS_PATH, IFACE_PLAYER, "Seeked")
            msg.setArguments([us])
            self._bus.send(msg)
        except Exception:
            pass

    def _emit_props(self, changed: dict[str, Any]) -> None:
        if not self._registered or self._bus is None or not changed:
            return
        try:
            msg = QDBusMessage.createSignal(
                MPRIS_PATH, IFACE_PROPS, "PropertiesChanged")
            payload = dict(changed)
            if "Metadata" in payload and isinstance(payload["Metadata"], dict):
                m = dict(payload["Metadata"])
                tid = m.get("mpris:trackid")
                if isinstance(tid, str):
                    m["mpris:trackid"] = QDBusObjectPath(tid)
                payload["Metadata"] = m
            msg.setArguments([IFACE_PLAYER, payload, []])
            self._bus.send(msg)
        except Exception:
            pass

    def update_state(self, state: str) -> None:
        st = playback_status(state)
        if st != self._status:
            self._status = st
            self._emit_props({"PlaybackStatus": st})

    def update_track(self, ref: Any, cover_path: str = "",
                     icy_title: str = "", live: bool = False) -> None:
        meta = build_metadata(ref, cover_path=cover_path, icy_title=icy_title)
        can_seek = not bool(live) and ref is not None
        changed: dict[str, Any] = {}
        if meta != self._meta:
            self._meta = meta
            changed["Metadata"] = meta
        if can_seek != self._can_seek:
            self._can_seek = can_seek
            changed["CanSeek"] = can_seek
        self._emit_props(changed)

    def update_volume(self, lin: float) -> None:
        try:
            fv = float(lin)
        except (TypeError, ValueError):
            return
        if not math.isfinite(fv):
            return
        v = max(0.0, min(1.0, fv))
        if abs(v - self._volume) > 1e-3:
            self._volume = v
            self._emit_props({"Volume": v})

    def update_modes(self, shuffle: bool, repeat_mode: int) -> None:
        sh = bool(shuffle)
        lp = loop_status(repeat_mode)
        changed: dict[str, Any] = {}
        if sh != self._shuffle:
            self._shuffle = sh
            changed["Shuffle"] = sh
        if lp != self._loop:
            self._loop = lp
            changed["LoopStatus"] = lp
        self._emit_props(changed)
