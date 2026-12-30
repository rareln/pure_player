"""Top header: logo, view segments, and — centered in the free space
where the search field used to live — the signal-path cluster (IN →
OUT → DAC chips with 3D green arrows, user rule round 25: search
moved to the sidebar's magnifier icon).  Output mode, SysOptimizer
state + a gear that opens the Settings dialog.

The search field is NOT in the grid and neither is the path cluster:
grid columns made them either too wide or collapsed the logo/
segments to zero width (measured, round 3); _recenter positions the
cluster in the free span between the left and right groups.

At 150/200% the header wraps to two rows (row1: nav+path, row2:
status+mode+gear) so nothing is clipped at the 55" TV layout."""
from __future__ import annotations

import sys

from PySide6.QtCore import QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QGridLayout,
    QLabel,
    QPushButton,
    QWidget,
)

from pure_player.ui import icons
from pure_player.ui import styles as S
from pure_player.ui.signalpath import SignalPath


class SysOptBadge(QPushButton):
    """High-end-gear SysOptimizer status pill (design-finish round 1):
    a dark metallic gradient pill with a glowing LED dot at the LEFT
    of the text — #34D399 fully effective, #D4A359 when the OS
    permissions (rtprio/memlock) are not set up.  Clicking opens the
    Settings dialog directly on the SysOptimizer tab (user rule)."""

    def __init__(self, text="OPT OFF", parent=None):
        super().__init__(text, parent)
        self.setObjectName("btnSysOpt")
        self.setProperty("cls", "pill")
        self._led_ok = True
        self._enabled = False

    def set_led(self, available: bool, enabled: bool) -> None:
        self._led_ok = bool(available)
        self._enabled = bool(enabled)
        self.update()

    def paintEvent(self, ev) -> None:  # noqa: N802
        super().paintEvent(ev)
        h = self.height()
        d = max(7, int(h * 0.24))
        x = max(10, int(h * 0.36))
        y = (h - d) // 2
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._led_ok:
            col = QColor(S.SUCCESS)
            if not self._enabled:
                col.setAlpha(90)          # off: dim green, not lit
        else:
            col = QColor(S.ACCENT)       # OS permissions missing
        glow = QColor(col)
        glow.setAlpha(64)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QRectF(x - d * 0.45, y - d * 0.45,
                             d * 1.9, d * 1.9))
        p.setBrush(col)
        p.drawEllipse(QRectF(x, y, d, d))
        # specular point on the lens (upper-left), high-end LED look
        hi = QColor(255, 255, 255, 150 if self._led_ok else 60)
        p.setBrush(hi)
        p.drawEllipse(QRectF(x + d * 0.18, y + d * 0.12,
                             d * 0.34, d * 0.34))
        p.end()



class HeaderBar(QWidget):
    viewRequested = Signal(str)        # library|cover|eq
    modeRequested = Signal(str)        # pure|desktop
    settingsRequested = Signal()
    sysoptToggled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("header")
        self.setProperty("cls", "panel")
        self._lay = QGridLayout(self)
        self._lay.setContentsMargins(12, 4, 12, 4)
        self._lay.setSpacing(6)

        self.logo = QLabel("PURE PLAYER")
        self.logo.setProperty("cls", "logo")

        self.viewGroup = QButtonGroup(self)
        self.viewGroup.setExclusive(True)
        self.view_btns = []
        for key, text in (("library", "LIBRARY"),
                          ("cover", "COVER VIEW"),
                          ("eq", "EQUALIZER")):
            b = QPushButton(text)
            b.setObjectName(f"btnView_{key}")
            b.setProperty("cls", "seg")
            b.setCheckable(True)
            b.clicked.connect(
                lambda _c, k=key: self.viewRequested.emit(k))
            self.viewGroup.addButton(b)
            setattr(self, f"vbtn_{key}", b)
            self.view_btns.append(b)

        # the signal-path cluster is NOT in the grid: it is centered
        # (and elided when the free span is too small) by
        # _recenter().  The search field moved to the sidebar (user
        # rule round 25); the freed center space now shows IN → OUT →
        # DAC live chips.
        self.path = SignalPath()
        self.path.setObjectName("signalPath")

        # the DAC is shown in the player bar's output selector — no
        # duplicate badge in the header (user request 2026-11-29);
        # the IN/OUT signal-path chip lives in the player bar now
        # (user rule round 4: it sat behind the centered search)
        self.modeCombo = QComboBox()
        self.modeCombo.setObjectName("modeCombo")
        # measured pitfall: long item strings make the combo (and the
        # whole right group) wide enough to collapse the logo/segments
        # to zero width on smaller windows
        self.modeCombo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy
            .AdjustToMinimumContentsLengthWithIcon)
        self.modeCombo.setMinimumContentsLength(10)
        # Phase 2B (user rule): the two labels come from styles.
        # mode_texts — Linux strings VERBATIM as before, macOS
        # shows CoreAudio wording (no PipeWire / ALSA anywhere).
        self.modeCombo.addItems(list(S.mode_texts("short")))
        self.modeCombo.currentIndexChanged.connect(
            lambda i: self.modeRequested.emit(
                "pure" if i == 0 else "desktop"))

        self.btnSysOpt = SysOptBadge("OPT OFF")
        # design-finish round 1: this is a STATUS badge — clicking
        # opens the SysOptimizer settings tab (no direct on/off
        # toggle; the master switch lives in the dialog)
        self.btnSysOpt.clicked.connect(self.sysoptToggled)

        self.btnSettings = QPushButton()
        self.btnSettings.setObjectName("btnSettings")
        self.btnSettings.setProperty("cls", "gear")
        self._gear_base_tip = (
            "Settings (Display, Library, Audio Output, "
            "SysOptimizer, Shortcuts, Language, Update)"
        )
        self.btnSettings.setToolTip(self._gear_base_tip)
        self.btnSettings.clicked.connect(self.settingsRequested)

        # v1.8.0: amber-blinking update indicator on the gear icon
        # (pauses timer into steady amber glow during Pure Silence = 0 wakeups/s)
        self._upd_available = False
        self._upd_version = ""
        self._upd_blink_paused = False
        self._upd_phase = True
        self._gear_icon_px = 28
        self._upd_timer = QTimer(self)
        self._upd_timer.setInterval(700)
        self._upd_timer.timeout.connect(self._tick_update_blink)

        self._align_cb = None
        self._opt_cb = None
        self._seg_cb = None
        # round58: sticky nav-segment anchor (last valid value +
        # the font it was measured for) — COVER VIEW hides the
        # sidebar and the live caption position vanishes; keeping
        # the anchor is what pins the three buttons to the exact
        # LIBRARY position (zero px drift across view switches)
        self._seg_x_last = 0
        self._seg_x_font = 0
        self._two_row = None
        # Phase 2C: dirty caches for the status widgets — an
        # identical state must never re-set text/geometry
        self._sysopt_state = None
        self.relayout(13)

    def set_seg_align_cb(self, cb) -> None:
        """MainWindow hands us a callable returning the header-local x
        of the library page's "Cover size" caption; the LIBRARY /
        CONSOLE / PURE DIRECT segments start at that exact vertical
        line (user rule round 12) and share one identical width."""
        self._seg_cb = cb
        self._schedule_center()

    def set_mode_align_cb(self, cb) -> None:
        """MainWindow hands us a callable returning the x of the
        player bar's output selector; the mode combo's left edge is
        moved to that exact vertical line (user rule round 8)."""
        self._align_cb = cb
        self._schedule_center()

    def set_opt_align_cb(self, cb) -> None:
        """Same for the OPT pill: its left edge aligns with the
        player bar's volume value label (user rule round 9)."""
        self._opt_cb = cb
        self._schedule_center()

    # ---------- responsive rows ----------
    #   one row : logo | gap | LIBRARY CONSOLE PURE DIRECT | stretch |
    #             mode | sysopt | gear   (+ centered path cluster in
    #                                     the free span, laid out
    #                                     freely)
    #   two rows: same first row; row 2 = mode | gear (the path
    #             cluster stays centered on row 1)
    def relayout(self, font_px: int) -> None:
        self._font = font_px
        two = font_px >= 16
        if self._two_row == two:
            return
        self._two_row = two
        while self._lay.count():
            self._lay.takeAt(0)
        for w in (self.logo, *self.view_btns,
                  self.modeCombo, self.btnSysOpt,
                  self.btnSettings):
            w.setParent(self)
        self.path.setParent(self)
        self.path.show()
        self._lay.addWidget(self.logo, 0, 0)
        # a modest gap keeps the segments readable but NEVER reserves
        # a wide fixed column (that collapsed the left group at some
        # window sizes — measured)
        self._lay.setColumnMinimumWidth(1, int(font_px * 5))
        # the view segments are NOT in the grid either (round 12):
        # _align_segments places them so the LIBRARY box starts on the
        # library page's "Cover size" vertical line and all three get
        # one identical width. (Unlaid-out children float — the
        # aligners run on every reposition.)
        self._lay.setColumnStretch(5, 1)
        # mode combo and OPT pill are NOT in the grid:
        # _align_mode/_align_sysopt place them absolutely so their
        # left edges match the player bar's output selector and
        # volume label (user rules rounds 8-9). Only the gear stays
        # in the layout, anchored right. (Unlaid-out children float —
        # the aligners run on every reposition.)
        self._lay.addWidget(self.btnSettings, 1 if two else 0, 6)
        self._schedule_center()

    # ---------- centered signal-path cluster ----------
    def set_ram(self, text: str) -> None:
        # round 48: tail readout changes the cluster width →
        # re-center just like set_signal_path does.  Phase 2C:
        # an IDENTICAL state is a hard no-op — the 1 s RAM-progress
        # timer would otherwise relayout + raise_() the whole
        # cluster every tick (the flicker the user reported).
        if self.path.set_ram(text):
            self._schedule_center()

    def set_signal_path(self, in_text: str, engine: str,
                        dac_text: str,
                        in_full: str | None = None,
                        dac_full: str | None = None) -> None:
        # Phase 2C: the dirty check lives in SignalPath.set_parts —
        # when the 0.4 s tick recomputes the same strings, neither
        # the chips nor the re-center pass run at all.
        if self.path.set_parts(in_text, engine, dac_text,
                               in_full, dac_full):
            self._schedule_center()

    def _schedule_center(self) -> None:
        QTimer.singleShot(0, self._recenter)

    def _recenter(self) -> None:
        """Center the path cluster in the free space of the header
        row, between the left group and the right group (same row
        only). Natural width when it fits; elides the DAC/IN chips
        when the span is narrower (kept on one line — never wrapped,
        never overlapping the neighbours).

        Deferred (singleShot) slots may fire after a test window was
        destroyed — swallow the deleted-object RuntimeError (measured
        in the suite: a crashed sibling test left a queued timer)."""
        try:
            self._recenter_safe()
        except RuntimeError:
            return

    def _recenter_safe(self) -> None:
        w = self.width()
        f = getattr(self, "_font", 13)
        if w <= 40 or not self.path.isVisible():
            return
        self._align_segments()
        self._align_mode()
        self._align_sysopt()
        band = (self.height() if not self._two_row
                else int(self.height() * 0.5))
        left_b = 12
        for xw in (self.logo, *self.view_btns):
            if xw.y() < band:
                left_b = max(left_b, xw.x() + xw.width() + 8)
        right_b = w - 12
        for xw in (self.modeCombo, self.btnSysOpt,
                   self.btnSettings):
            if xw.y() < band and xw.x() > 0:
                right_b = min(right_b, xw.x() - 8)
        avail = right_b - left_b
        self._dbg_bounds = (left_b, right_b, avail)
        pw = self.path.fit(avail)
        pw = max(int(f * 10), min(pw, avail))
        ph = self.path.sizeHint().height()
        x = (w - pw) // 2
        x = min(max(x, left_b), max(left_b, right_b - pw))
        self.path.setGeometry(x, (band - ph) // 2, pw, ph)
        self.path.raise_()

    def _align_segments(self) -> None:
        """Round 12: LIBRARY / CONSOLE / PURE DIRECT — all three get
        one identical width, and the LIBRARY box's left edge sits on
        the exact x of the library page's "Cover size" caption (user
        rule). Falls back to right of the logo when no target."""
        btns = self.view_btns
        for b in btns:
            # release the previous fixed width first, otherwise
            # sizeHint() stays at the old (font) value after a scale
            # change and the longest label could be elided
            b.setMinimumWidth(0)
            b.setMaximumWidth(16777215)
        w = max(b.sizeHint().width() for b in btns)
        band = (self.height() if not self._two_row
                else int(self.height() * 0.5))
        x0 = None
        # round58 (user rule): the segment row must NEVER move when
        # COVER VIEW hides the sidebar — the live anchor only exists
        # while the sidebar is shown, so the LAST valid anchor is
        # kept (and only for the current font size: a scale change
        # re-measures on the next sidebar-visible pass).
        if self._seg_cb is not None:
            try:
                v = int(self._seg_cb())
                if v > int(self._font * 10):
                    x0 = self._seg_x_last = v
                    self._seg_x_font = self._font
            except Exception:
                x0 = None
        if (x0 is None and self._seg_x_font == self._font
                and self._seg_x_last > int(self._font * 10)):
            x0 = self._seg_x_last
        if x0 is None:
            x0 = self.logo.x() + self.logo.width() \
                + int(self._font * 3)
        end = x0 + 3 * w + 2 * self._lay.spacing()
        # never swallow the right group (mode/OPT/gear anchor right)
        limit = self.width() - int(self._font * 34)
        if end > max(x0 + w, limit):
            x0 = self.logo.x() + self.logo.width() \
                + int(self._font * 3)
        x = x0
        for b in btns:
            h = b.sizeHint().height()
            b.setFixedWidth(w)
            b.setGeometry(x, (band - h) // 2, w, h)
            b.show()
            b.raise_()
            x += w + self._lay.spacing()

    def _align_sysopt(self) -> None:
        # OPT pill left edge stays aligned with the volume value
        # label (round 9, 死守), and its WIDTH grows so that the gap
        # on its left (to the mode box) equals the gap on its right
        # (to the gear) — round 10. mode is placed before this runs.
        gear = self.btnSettings
        pill = self.btnSysOpt
        x0 = None
        if self._opt_cb is not None:
            try:
                v = int(self._opt_cb())
                if v > int(self._font * 10):
                    x0 = v
            except Exception:
                x0 = None
        if x0 is None:
            wid = max(pill.sizeHint().width(),
                      int(self._font * 4))
            x0 = gear.x() - self._lay.spacing() - wid
        else:
            mode_r = (self.modeCombo.x()
                      + self.modeCombo.width())
            gap = x0 - mode_r
            min_gap = int(self._font * 1.2)
            if gap < min_gap:
                # narrow window: the mode box would touch/overlap the
                # OPT pill (user report round 26) — shrink the mode
                # box (still readable) and keep the OPT anchor on the
                # volume label (round 9 rule wins over box width)
                mw = self.modeCombo
                new_w = max(int(self._font * 10),
                            x0 - min_gap - mw.x())
                mw.setFixedWidth(new_w)
                mode_r = mw.x() + new_w
                gap = min_gap
            wid = gear.x() - gap - x0
            wid = max(wid, pill.sizeHint().width(),
                      int(self._font * 4))
            wid = min(wid, gear.x() - self._lay.spacing() - x0)
        pill.setGeometry(
            x0,
            gear.y() + (gear.height()
                        - pill.sizeHint().height()) // 2,
            wid, pill.sizeHint().height())
        pill.show()
        pill.raise_()

    def _mode_combo_width(self, font_px: int | None = None) -> int:
        """Fit the longest OS mode label (e.g. 'Pure Direct (CoreAudio
        Exclusive)') without clipping, while preserving the Linux floor."""
        f = int(font_px or getattr(self, "_font", 13))
        base = int(f * 18)
        from PySide6.QtGui import QFont, QFontMetrics
        qf = QFont(self.modeCombo.font())
        qf.setPixelSize(f)
        S.apply_ui_weight(qf, bool(getattr(self, "_bold", False)))
        fm = QFontMetrics(qf)
        labels = [self.modeCombo.itemText(i)
                  for i in range(self.modeCombo.count())]
        if not labels:
            labels = list(S.mode_texts("short"))
        need = max((fm.horizontalAdvance(t) for t in labels), default=0)
        # padding + dropdown arrow + safety slack
        return max(base, need + int(f * 2.5))

    def _align_mode(self) -> None:
        """Absolute placement: the mode combo's left edge sits on the
        exact x of the player bar's output selector (user rule
        round 8), vertically on the OPT pill's row."""
        ref = self.btnSettings  # row anchor (in layout)
        mw = self.modeCombo
        mw.setFixedWidth(self._mode_combo_width())
        x0 = None
        if self._align_cb is not None:
            try:
                v = int(self._align_cb())
                if v > int(self._font * 10):
                    x0 = v
            except Exception:
                x0 = None
        if x0 is None:
            x0 = ref.x() - self._lay.spacing() - mw.width()
        x0 = min(x0, ref.x() - self._lay.spacing() - mw.width())
        mw.setGeometry(x0, ref.y() + (ref.height()
                                      - mw.sizeHint().height()) // 2,
                       mw.width(), mw.sizeHint().height())
        mw.show()
        mw.raise_()

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._schedule_center()

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._schedule_center()

    # ---------- updates ----------
    def apply_spec(self, spec) -> None:
        self.relayout(spec.font)
        self._font = spec.font
        self._bold = bool(getattr(spec, "bold_ui", False))
        rows = 2 if spec.font >= 16 else 1
        h = spec.header_h if rows == 1 else int(spec.header_h * 1.9)
        self.setFixedHeight(h)
        # the signal-path chip left the header (user rule round 4), so
        # the mode combo gets the freed room: wide enough to show
        # "Desktop / DSP (PipeWire)" fully, extending leftward
        self.modeCombo.setFixedWidth(self._mode_combo_width(spec.font))
        self.path.set_font(spec.font, bold_ui=self._bold)
        # design-finish round 1: all header controls sit on ONE
        # 34px (×scale) centered line — the gear matches the
        # mode/OPT/segment heights instead of being oversized
        side = int(spec.btn_h)
        self.btnSettings.setFixedSize(side, side)
        self._gear_icon_px = int(side * 0.86)
        self._refresh_gear_icon()
        self.btnSettings.setIconSize(self.btnSettings.size())
        self._schedule_center()

    @property
    def has_update(self) -> bool:
        return bool(self._upd_available)

    def set_update_available(self, available: bool, version: str = "") -> None:
        """Enable or clear the amber update blink on the Settings gear icon."""
        flag = bool(available)
        ver = str(version or "").strip()
        self._upd_available = flag
        self._upd_version = ver if flag else ""
        if flag:
            tip = (
                f"Update available ({ver}) — click to open Settings ▸ Update"
                if ver else
                "Update available — click to open Settings ▸ Update"
            )
            self.btnSettings.setToolTip(tip)
            self._upd_phase = True
            if self._upd_blink_paused:
                self._upd_timer.stop()
            elif not self._upd_timer.isActive():
                self._upd_timer.start()
        else:
            self._upd_timer.stop()
            self._upd_phase = False
            self.btnSettings.setToolTip(self._gear_base_tip)
        self._refresh_gear_icon()

    def set_update_blink_paused(self, paused: bool) -> None:
        """Pause blink timer during Pure Silence (steady amber glow, 0 wakeups/s)."""
        flag = bool(paused)
        if flag == self._upd_blink_paused:
            return
        self._upd_blink_paused = flag
        if not self._upd_available:
            return
        if flag:
            self._upd_timer.stop()
            self._upd_phase = True
            self._refresh_gear_icon()
        else:
            if not self._upd_timer.isActive():
                self._upd_timer.start()

    def _tick_update_blink(self) -> None:
        if not self._upd_available or self._upd_blink_paused:
            self._upd_timer.stop()
            return
        self._upd_phase = not self._upd_phase
        self._refresh_gear_icon()

    def _refresh_gear_icon(self) -> None:
        from PySide6.QtGui import QIcon
        if self._upd_available:
            color = "#F4C26B" if self._upd_phase else S.ACCENT
            glow = "bright" if self._upd_phase else "dim"
        else:
            color = S.TEXT_DIM
            glow = ""
        self.btnSettings.setIcon(
            QIcon(icons.gear(self._gear_icon_px, color)))
        if self.btnSettings.property("updateGlow") != glow:
            self.btnSettings.setProperty("updateGlow", glow)
            st = self.btnSettings.style()
            if st is not None:
                st.unpolish(self.btnSettings)
                st.polish(self.btnSettings)
            self.btnSettings.update()

    def set_mode(self, mode: str) -> None:
        self.modeCombo.blockSignals(True)
        self.modeCombo.setCurrentIndex(0 if mode == "pure" else 1)
        self.modeCombo.blockSignals(False)

    def set_sysopt(self, enabled: bool, detail: str = "",
                   available: bool = True) -> None:
        # short label only — the full rtprio/memlock/baloo state is
        # long Japanese text and a wide pill collapses the header
        # left group at small widths (measured); details go to the
        # tooltip instead.  The LED (green = fully effective,
        # amber = OS permissions missing) carries the state now.
        text = (f"OPT {'ON' if enabled else 'OFF'}"
                + ("" if available else "*"))
        # Phase 2C dirty check: identical pill state = no repaint
        if (text, detail, bool(available)) == self._sysopt_state:
            return
        self._sysopt_state = (text, detail, bool(available))
        self.btnSysOpt.setText(text)
        self.btnSysOpt.set_led(available, enabled)
        tip = detail or ""
        if not available:
            # Phase 2B: the * only appears when the OS lacks a
            # privilege — name the RIGHT one per platform (macOS
            # never keys off rtprio; see main_window badge rules).
            if sys.platform == "linux":
                tip = ("rtprio not configured (scripts/setup_optimizer.sh)\n"
                       + tip)
            else:
                tip = ("OS privilege not configured — automatically "
                       "disabled when applied\n" + tip)
        self.btnSysOpt.setToolTip(tip)

    def set_view(self, view: str) -> None:
        # round 39: SOURCES screens (radio/capture) are standalone
        # views — no header segment is active while they are shown.
        # Legacy view keys (console/direct) still resolve.
        base = {"albums": "library", "artists": "library",
                "recent": "library", "playlist": "library",
                "fav": "library", "fav_albums": "library",
                "fav_radio": None,
                "radio": None, "capture": None,
                "cd": None}.get(view, view)
        base = {"console": "eq", "direct": "cover"}.get(
            view, base)
        if base is None:
            self.viewGroup.setExclusive(False)
            for b in self.view_btns:
                b.setChecked(False)
            self.viewGroup.setExclusive(True)
            return
        b = getattr(self, f"vbtn_{base}", None)
        if b is not None:
            b.setChecked(True)

    def set_cover_mode(self, on: bool) -> None:
        """v1.6.8: seamless translucent chrome while COVER VIEW is active."""
        flag = bool(on)
        if flag == getattr(self, "_cover_mode", False):
            return
        self._cover_mode = flag
        self.setProperty("coverSeamless", "true" if flag else "false")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        st = self.style()
        if st is not None:
            st.unpolish(self)
            st.polish(self)
            for child in (*self.view_btns, self.modeCombo, self.btnSysOpt):
                st.unpolish(child)
                st.polish(child)
        self.update()
