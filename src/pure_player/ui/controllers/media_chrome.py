"""Seamless COVER VIEW, theater fullscreen, shortcuts, and OS media callbacks."""
from __future__ import annotations

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeySequence, QPainter, QShortcut
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QKeySequenceEdit,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
)

from pure_player.core import shortcuts as _shortcuts


class MediaChromeControllerMixin:
    """Seamless COVER VIEW backdrop, fullscreen auto-hide, shortcuts & media keys."""

    # ---------- v1.6.8: seamless COVER VIEW / fullscreen / shortcuts / MPRIS ----------
    def paintEvent(self, ev) -> None:  # noqa: N802
        if getattr(self, "_view", "") == "cover":
            p = QPainter(self)
            self.direct.paint_ambient(p, self.rect())
            p.end()
            return
        super().paintEvent(ev)

    def _set_cover_seamless(self, on: bool) -> None:
        flag = bool(on)
        val = "true" if flag else "false"
        self.header.set_cover_mode(flag)
        self.bar.set_cover_mode(flag)
        for wdg in (self._central, self.stack, self.status):
            if wdg.property("coverSeamless") != val:
                wdg.setProperty("coverSeamless", val)
                wdg.setAttribute(
                    Qt.WidgetAttribute.WA_StyledBackground, True)
                st = wdg.style()
                if st is not None:
                    st.unpolish(wdg)
                    st.polish(wdg)
        self.update()

    def _on_cover_vis_mode(self, mode: str) -> None:
        from pure_player.ui.cover_view import VIS_LABELS
        self.settings.set("cover_visualizer", mode)
        self._sync_audiophile_silence()
        if self._settings_dlg is not None:
            self._settings_dlg.refresh_from_state()
        self.status.showMessage(
            f"Visualizer: {VIS_LABELS.get(mode, mode)}", 2500)

    def set_cover_fs_autohide(self, on: bool) -> None:
        flag = bool(on)
        self._cover_fs_autohide = flag
        self.settings.set("cover_fs_autohide", flag)
        if not flag:
            self._fs_hide_timer.stop()
            self._set_fs_chrome_hidden(False)
        elif self.isFullScreen() and self._view == "cover":
            self._fs_hide_timer.start(3000)

    def _refresh_cover_context(self) -> None:
        ref = self.player.current or self._last_bar_ref
        if ref is None:
            self.direct.set_context("STANDBY", "")
            return
        kind = getattr(ref.fmt, "kind", "")
        st = getattr(self, "_play_state", "stopped")
        prefix = ("PAUSED" if st == "paused"
                  else "NOW PLAYING" if st == "playing" else "READY")
        if kind == "radio" or self.player.live:
            self.direct.set_context(f"INTERNET RADIO  •  {prefix}", "")
            return
        pos, total = self.player.queue_progress()
        src = "AUDIO CD" if kind == "cdda" else prefix
        ctx = (f"{src}  •  TRACK {pos:02d} / {total:02d}"
               if total > 0 else src)
        nxt = self.player.next_track_ref()
        up_next = ""
        if nxt is not None and nxt is not ref:
            up_next = (nxt.title or "").strip()
            if nxt.performer:
                up_next = f"{up_next} — {nxt.performer}"
        self.direct.set_context(ctx, up_next)

    def toggle_fullscreen(self) -> None:
        self.set_fullscreen(not self.isFullScreen())

    def set_fullscreen(self, on: bool) -> None:
        flag = bool(on)
        if flag == self.isFullScreen():
            if not flag:
                self._fs_hide_timer.stop()
                self._set_fs_chrome_hidden(False)
            return
        if flag:
            self._was_maximized_before_fs = self.isMaximized()
            self.showFullScreen()
            self.direct.set_fullscreen_state(True)
            if self._view == "cover" and self._cover_fs_autohide:
                self._fs_hide_timer.start(3000)
        else:
            self._fs_hide_timer.stop()
            self._set_fs_chrome_hidden(False)
            self.direct.set_fullscreen_state(False)
            if self._was_maximized_before_fs:
                self.showMaximized()
            else:
                self.showNormal()

    def _set_fs_chrome_hidden(self, hidden: bool) -> None:
        flag = bool(hidden)
        if flag == getattr(self, "_fs_chrome_hidden", False):
            return
        self._fs_chrome_hidden = flag
        self.header.setVisible(not flag)
        self.bar.setVisible(not flag)
        self.status.setVisible(not flag)
        self.direct.set_chrome_visible(not flag)

    def _fs_auto_hide(self) -> None:
        if (self._cover_fs_autohide and self.isFullScreen()
                and self._view == "cover"):
            self._set_fs_chrome_hidden(True)

    def _on_escape_key(self) -> None:
        if self._shortcut_blocked():
            return
        if self.isFullScreen():
            self.set_fullscreen(False)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        t = ev.type()
        if (t in (QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress,
                  QEvent.Type.Wheel)
                and self.isFullScreen() and self._view == "cover"):
            if self._fs_chrome_hidden:
                self._set_fs_chrome_hidden(False)
            if self._cover_fs_autohide:
                self._fs_hide_timer.start(3000)
        return super().eventFilter(obj, ev)

    def _shortcut_blocked(self) -> bool:
        """Suppress global shortcuts while typing in text/spin inputs or
        recording a new shortcut key inside Settings."""
        dlg = getattr(self, "_settings_dlg", None)
        if (dlg is not None and dlg.isVisible()
                and hasattr(dlg, "is_recording_shortcut")
                and dlg.is_recording_shortcut()):
            return True
        fw = QApplication.focusWidget() or self.focusWidget()
        if isinstance(fw, (QLineEdit, QTextEdit, QPlainTextEdit,
                           QAbstractSpinBox, QKeySequenceEdit)):
            return True
        return False

    def reload_shortcuts(self) -> None:
        """Build / rebuild all customizable global QShortcuts from settings."""
        for sc in getattr(self, "_shortcuts", ()):
            try:
                sc.setEnabled(False)
                sc.deleteLater()
            except RuntimeError:
                pass
        self._shortcuts = []
        mapping = _shortcuts.load_shortcuts(self.settings)
        handlers = {
            "play_pause": self._play_toggle,
            "stop": self.player.stop,
            "prev_track": self.player.prev_track,
            "next_track": lambda: self.player.next_track(False),
            "seek_back": lambda: self._seek_relative(-5.0),
            "seek_forward": lambda: self._seek_relative(5.0),
            "vol_up": lambda: self._nudge_volume(0.05),
            "vol_down": lambda: self._nudge_volume(-0.05),
            "mute": self._shortcut_mute,
            "view_library": lambda: self.show_view("library"),
            "view_cover": lambda: self.show_view("cover"),
            "view_eq": lambda: self.show_view("eq"),
            "toggle_queue": self._toggle_queue,
            "toggle_fullscreen": self.toggle_fullscreen,
            "cycle_visualizer": self._shortcut_cycle_vis,
            "open_settings": self.open_settings,
        }
        for aid, fn in handlers.items():
            seq = mapping.get(aid, "")
            if aid == "open_settings" and getattr(self, "_act_prefs", None) is not None:
                # Avoid Ambiguous shortcut overload with the macOS native
                # PreferencesRole menu action: keep its shortcut in sync.
                self._act_prefs.setShortcut(QKeySequence(seq) if seq else QKeySequence())
                continue
            if not seq:
                continue
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(
                lambda _f=fn: None if self._shortcut_blocked() else _f())
            self._shortcuts.append(sc)

    def _on_seek(self, sec: float) -> None:
        pos = max(0.0, float(sec))
        self.player.seek(pos)
        if hasattr(self, "_mac_media"):
            self._mac_media.update_position(pos)
        if hasattr(self, "_mpris"):
            self._mpris.emit_seeked(pos)

    def _seek_relative(self, delta_sec: float) -> None:
        if self.player.live or self.player.current is None:
            return
        dur = float(getattr(self.player.current, "duration", 0.0) or 0.0)
        cur = float(getattr(self.player, "pos_sec", 0.0) or 0.0)
        target = max(0.0, cur + float(delta_sec))
        if dur > 0.0:
            target = min(target, dur)
        self._on_seek(target)

    def _nudge_volume(self, delta: float) -> None:
        if self.player.mode == "pure":
            return
        new_v = max(0.0, min(1.0, float(self.player.volume) + float(delta)))
        self.player.set_volume(new_v)
        self.bar.set_volume(new_v)
        self.settings.set("volume", new_v)
        if hasattr(self, "_mpris"):
            self._mpris.update_volume(new_v)

    def _shortcut_mute(self) -> None:
        if self.player.mode == "pure":
            return
        self.bar.btnVolMute.click()

    def _shortcut_cycle_vis(self) -> None:
        self.direct.cycle_visualizer_mode()

    # ---------- MPRIS2 action callbacks ----------
    def _mpris_play(self) -> None:
        if self.player.is_paused():
            self.player.toggle_pause()
        elif not self.player.is_running():
            self._play_toggle()

    def _mpris_pause(self) -> None:
        if self.player.is_running() and not self.player.is_paused():
            self.player.toggle_pause()

    def _mpris_set_volume(self, lin: float) -> None:
        if self.player.mode == "pure":
            return
        v = max(0.0, min(1.0, float(lin)))
        self.player.set_volume(v)
        self.bar.set_volume(v)
        self.settings.set("volume", v)
        if hasattr(self, "_mpris"):
            self._mpris.update_volume(v)

    def _mpris_set_shuffle(self, on: bool) -> None:
        want = bool(on)
        if self.bar.btnShuffle.isChecked() != want:
            self.bar.btnShuffle.setChecked(want)
            self._toggle_shuffle()

    def _mpris_set_repeat(self, mode: int) -> None:
        m = int(mode) % 3
        if self.player.repeat != m:
            self.player.set_repeat(m)
            self.bar.set_repeat(m)
            self._refresh_cover_context()
            if hasattr(self, "_mpris"):
                self._mpris.update_modes(self.player.shuffle, m)

    def _raise_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

