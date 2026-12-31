"""Bottom player bar: transport, shuffle/repeat, a FIXED centered
progress area (seek + times, positioned by _reposition — user rule
round 5: constant center/width, not coupled to the right group;
round 25: lowered so the seek sits on the volume slider's line —
the IN/OUT signal path moved to the header), then right-anchored
device select + volume, all fixed-width so nothing shifts when
texts change."""
from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpacerItem,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from pure_player.ui import icons
from pure_player.ui import styles as S
from pure_player.ui.crystal import CrystalPlayButton

_VOL_DEFAULT = 80   # matches Player default (settings)

def _fmt_time(sec: float) -> str:
    sec = max(0, int(sec))
    if sec >= 3600:
        return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"
    return f"{sec // 60}:{sec % 60:02d}"


class _SeekSlider(QSlider):
    """Click anywhere on the groove jumps (players like VLC do
    this; the plain QSlider only pages by one step). A click is
    not a drag → sliderReleased never fires → the jump must be
    applied directly (measured: value changed but no seek
    happened)."""

    jump_cb = None

    def paintEvent(self, _ev) -> None:  # noqa: N802
        """Custom paint so the filled bar reaches the RIGHT edge of
        the handle (Qt's stylesheet fills stop at the handle's left
        edge — visually the volume bar ended ~8px short of the gear
        it should align with, user rule round 10; geometry itself was
        verified already aligned: vol right == gear right == W-12).
        Groove metrics still come from the stylesheet."""
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        sc = QStyle.SubControl
        gr = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, sc.SC_SliderGroove,
            self)
        hc = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, sc.SC_SliderHandle,
            self)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        h = max(gr.height(), 4)
        cy = self.height() / 2.0
        y = int(round(cy - h / 2.0))
        r = h / 2
        p.setBrush(QColor(S.SURFACE))
        p.drawRoundedRect(gr.x(), y, gr.width(), h, r, r)
        span = self.maximum() - self.minimum()
        if span and self.value() != self.minimum():
            frac = (self.value() - self.minimum()) / span
            end = gr.x() + int(frac * (gr.width() - hc.width()))
            end += hc.width()  # fill to the handle's RIGHT edge
            p.setBrush(QColor(S.ACCENT))
            p.drawRoundedRect(gr.x(), y, end - gr.x(), h, r, r)
        if hc.isValid():
            hh = min(hc.height(), self.height())
            hy = int(round(cy - hh / 2.0))
            hc_centered = QRect(hc.x(), hy, hc.width(), hh)
            p.setBrush(QColor(S.TEXT))
            p.drawRoundedRect(
                hc_centered, max(3, r), max(3, r))
        p.end()

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton:
            span = self.maximum() - self.minimum()
            # measured: a click at the far right edge used to give
            # 99% — round() so the end of the groove lands exactly on
            # the maximum (100%)
            x = min(max(ev.position().x(), 0),
                    max(self.width() - 1, 1))
            frac = x / max(self.width() - 1, 1)
            v = self.minimum() + int(round(span * frac))
            self.setValue(v)
            self.sliderMoved.emit(v)
            if self.jump_cb is not None:
                self.jump_cb(v)
        super().mousePressEvent(ev)


class _ElideLabel(QLabel):
    """Full text is kept, the visible string is elided to the real
    width (round 35: long titles/artists must degrade with …, not
    hard-cut or grow the layout's minimum)."""

    def set_full(self, text: str) -> None:
        self._full = text or ""
        self._render()

    def _render(self) -> None:
        full = getattr(self, "_full", "")
        if not full:
            QLabel.setText(self, "")
            return
        w = max(self.width(), 24)
        QLabel.setText(
            self,
            self.fontMetrics().elidedText(
                full, Qt.TextElideMode.ElideRight, w))

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        if getattr(self, "_full", ""):
            self._render()


class _LinkLabel(_ElideLabel):
    """Clickable line in the now-playing block (round 36): pointer
    cursor + underline/amber highlight on hover; clicks emit a bound
    Signal held in .link. Non-clickable renders as plain text."""

    link = None

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._clickable = False
        self._base_css = ""

    def set_base_css(self, css: str) -> None:
        self._base_css = css
        self.setStyleSheet(css)

    def set_clickable(self, ok: bool) -> None:
        ok = bool(ok)
        if self._clickable == ok:
            return
        self._clickable = ok
        self.setCursor(
            Qt.CursorShape.PointingHandCursor if ok
            else Qt.CursorShape.ArrowCursor)
        self.setStyleSheet(self._base_css)

    def enterEvent(self, ev) -> None:  # noqa: N802
        super().enterEvent(ev)
        if self._clickable:
            # later declarations win inside one block (measured)
            self.setStyleSheet(
                self._base_css
                + " text-decoration: underline;"
                + f" color:{S.ACCENT};")

    def leaveEvent(self, ev) -> None:  # noqa: N802
        super().leaveEvent(ev)
        if self._clickable:
            self.setStyleSheet(self._base_css)

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if (self._clickable
                and ev.button() == Qt.MouseButton.LeftButton):
            if self.link is not None:
                self.link.emit()
            ev.accept()
            return
        super().mousePressEvent(ev)


class PlayerBar(QWidget):
    playToggled = Signal()
    stopRequested = Signal()
    nextRequested = Signal()
    prevRequested = Signal()
    shuffleToggled = Signal()
    repeatCycled = Signal()
    seekRequested = Signal(float)
    deviceSelected = Signal(str)
    volumeChanged = Signal(float)
    jumpToCurrent = Signal()
    # round 36: jump from the now-playing block to the library views
    albumRequested = Signal()
    artistRequested = Signal()
    # round 38: Play Queue drawer toggle (right-side panel)
    queueRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("playerBar")
        self.setProperty("cls", "panel")
        self._seek_drag = False
        self._lay = QHBoxLayout(self)
        # v1.5.1: right margin aligns the volume bar / Bit-Perfect Fixed
        # label vertically with the right edge of album grids & track lists
        # (page_margins right=20px + scrollbar ~14px = 34px at 100%).
        self._right_margin = 34
        self._lay.setContentsMargins(12, 6, self._right_margin, 6)
        self._lay.setSpacing(10)

        # left: thumb + three text lines (title / album / artist —
        # enlarged + album line added, user round 36)
        self.thumb = QLabel()
        self.thumb.setObjectName("barThumb")
        self._lay.addWidget(self.thumb)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        self._leftLay = left
        # design-finish round 1: NO em-dash placeholder before the
        # first track — an idle bar shows empty text (user rule).
        self.lblTrack = _ElideLabel("")
        self.lblTrack.setObjectName("lblBarTitle")
        self.lblTrack.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.lblTrack.setStyleSheet("font-weight:700;")
        self.lblAlbum = _LinkLabel("")
        self.lblAlbum.setObjectName("lblBarAlbum")
        self.lblAlbum.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.lblAlbum.link = self.albumRequested
        self.lblArtist = _LinkLabel("")
        self.lblArtist.setObjectName("lblBarArtist")
        self.lblArtist.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom)
        self.lblArtist.link = self.artistRequested
        # v1.8.1: pin top of title to jacket top and bottom of artist
        # to jacket bottom, with equal vertical breathing room around album
        left.setSpacing(0)
        left.addWidget(self.lblTrack, 0, Qt.AlignmentFlag.AlignTop)
        left.addStretch(1)
        left.addWidget(self.lblAlbum, 0, Qt.AlignmentFlag.AlignVCenter)
        left.addStretch(1)
        left.addWidget(self.lblArtist, 0, Qt.AlignmentFlag.AlignBottom)
        self.lblTrack.mousePressEvent = (
            lambda _e: self.jumpToCurrent.emit())
        lw = QWidget()
        lw.setObjectName("barLeftWrap")
        lw.setLayout(left)
        lw.setSizePolicy(QSizePolicy.Policy.Expanding,
                        QSizePolicy.Policy.Preferred)
        lw.setMinimumWidth(10)
        self._leftWrap = lw
        for wdg in (self.thumb, self._leftWrap):
            sp = wdg.sizePolicy()
            sp.setRetainSizeWhenHidden(True)
            wdg.setSizePolicy(sp)
        self._cover_mode = False
        # keep the title column's stretch small (was 3): when idle the
        # title is short and the share became dead space that pushed
        # the progress bar away from the selector (measured, round 4)
        self._lay.addWidget(lw, 1)

        # centre: transport (QPainter vector icons, tooltips kept for
        # clarity; the amber is only used for the active state) + seek
        def tbtn(name: str, tip: str):
            b = QPushButton()
            b.setObjectName(name)
            b.setProperty("cls", "icon")
            b.setToolTip(tip)
            return b

        self.btnShuffle = tbtn("btnShuffle", "Shuffle")
        self.btnShuffle.setCheckable(True)
        self.btnShuffle.clicked.connect(self.shuffleToggled)
        self.btnShuffle.toggled.connect(
            lambda _c: self._paint_icons())
        self.btnPrev = tbtn("btnPrev", "Previous Track")
        self.btnPrev.clicked.connect(self.prevRequested)
        self.btnPlay = CrystalPlayButton("▶")
        self.btnPlay.setObjectName("btnPlay")
        self.btnPlay.setToolTip("Play / Pause")
        self.btnPlay.clicked.connect(self.playToggled)
        self.btnStop = tbtn("btnStop", "Stop")
        self.btnStop.clicked.connect(self.stopRequested)
        self.btnNext = tbtn("btnNext", "Next Track")
        self.btnNext.clicked.connect(self.nextRequested)
        self.btnRepeat = tbtn("btnRepeat", "Repeat: OFF")
        self.btnRepeat.clicked.connect(self.repeatCycled)
        for b in (self.btnShuffle, self.btnPrev, self.btnPlay,
                  self.btnStop, self.btnNext, self.btnRepeat):
            self._lay.addWidget(b)
        self._rep_mode = 0
        self._paint_icons()

        mid = QVBoxLayout()
        self.seek = _SeekSlider(Qt.Orientation.Horizontal)
        self.seek.setObjectName("seekSlider")
        self.seek.setRange(0, 0)
        self.seek.sliderPressed.connect(
            lambda: setattr(self, "_seek_drag", True))
        self.seek.sliderReleased.connect(self._seek_release)
        self.seek.sliderMoved.connect(
            lambda v: self.lblPos.setText(_fmt_time(v / 1000)))
        self.seek.jump_cb = lambda v: self.seekRequested.emit(
            v / 1000.0)
        mid.addWidget(self.seek)
        times = QHBoxLayout()
        self.lblPos = QLabel("0:00")
        self.lblPos.setObjectName("lblPos")
        self.lblPos.setProperty("cls", "mono")
        self.lblDur = QLabel("0:00")
        self.lblDur.setObjectName("lblDur")
        self.lblDur.setProperty("cls", "mono")
        self.lblLive = QLabel("● LIVE STREAM")
        self.lblLive.setObjectName("lblLive")
        self.lblLive.setProperty("cls", "accent")
        self.lblLive.setVisible(False)
        times.addWidget(self.lblPos)
        times.addStretch(1)
        times.addWidget(self.lblLive)
        times.addStretch(1)
        times.addWidget(self.lblDur)
        mid.addLayout(times)
        mid.setContentsMargins(0, 0, 0, 0)
        mid.setSpacing(4)
        # the IN/OUT signal path moved back to the HEADER center as a
        # three-chip cluster (user rule round 25: the sidebar took the
        # search slot, the center is free); the bar keeps only the
        # progress area, lowered onto the volume slider's line
        self._mw = QWidget(self)
        self._mw.setObjectName("barMidWrap")
        self._mw.setLayout(mid)
        self._mw.setMinimumWidth(10)
        self._schedule_reposition()
        # variable pad between transport and the right-anchored group;
        # its width is set by _reposition so the progress area can sit
        # at the bar center
        self._rightPad = QSpacerItem(
            0, 0, QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Minimum)
        self._lay.addItem(self._rightPad)

        # right: device, direct, volume
        # Play Queue toggle immediately LEFT of the output selector
        # (user layout rule round 38)
        # design-finish round 1 (user rule): the queue toggle does
        # NOT hug the DAC selector any more — _reposition_safe places
        # it at the EXACT midpoint between the progress area's right
        # edge and the selector's left edge (equal gaps both sides),
        # on the same centered line.  Therefore it is a free child,
        # not a layout item.
        self.btnQueue = QPushButton(self)
        self.btnQueue.setObjectName("btnQueue")
        self.btnQueue.setProperty("cls", "icon")
        self.btnQueue.setCheckable(True)
        self.btnQueue.setToolTip("Play Queue")
        self.btnQueue.clicked.connect(self.queueRequested)
        self.btnQueue.toggled.connect(lambda _c: self._paint_icons())
        px = getattr(self, "_icon_px", 26)
        self.btnQueue.setIcon(QIcon(icons.queue(px, S.TEXT_DIM,
                                               False)))
        self.deviceCombo = QComboBox()
        self.deviceCombo.setObjectName("deviceCombo")
        self.deviceCombo.currentIndexChanged.connect(self._on_device_changed)
        self._lay.addWidget(self.deviceCombo)
        # a clear gap between the selector and the speaker button
        # (user request round 5)
        self._devGap = QSpacerItem(
            30, 0, QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Minimum)
        self._lay.addItem(self._devGap)
        # right end: speaker icon + slider (design ref: speaker marks
        # the volume control; the PURE DIRECT pill lives only in the
        # header now, so it is removed here).
        # batch7 (user layout rule): the volume controls and the
        # bit-perfect label live in ONE fixed-width QStackedWidget —
        # page 0 = volume, page 1 = "Bit-Perfect Fixed".  The group's
        # outer width is IDENTICAL in both states, so switching
        # Desktop <-> Pure Direct never moves the DAC selector, the
        # queue toggle or the progress area (the old per-visibility
        # hide/show changed the right-group width → every control
        # on the right side jumped by tens of px).
        self.btnVolMute = QPushButton()
        self.btnVolMute.setObjectName("btnVolMute")
        self.btnVolMute.setProperty("cls", "gear")
        self.btnVolMute.setCheckable(True)
        self.btnVolMute.setToolTip("Mute ON / OFF")
        self.btnVolMute.clicked.connect(self._toggle_mute)
        self._unmuted = 80
        self.btnVolMute.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.lblVol = QLabel(f"{_VOL_DEFAULT}%")
        self.lblVol.setObjectName("lblVol")
        self.lblVol.setProperty("cls", "mono")
        self.lblVol.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.lblVol.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.vol = _SeekSlider(Qt.Orientation.Horizontal)
        self.vol.setObjectName("volSlider")
        self.vol.setRange(0, 100)
        self.vol.setValue(_VOL_DEFAULT)
        self.vol.setFixedWidth(140)
        self.vol.valueChanged.connect(self._vol)
        self.vol.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.lblLocked = QLabel("Bit-Perfect Fixed (0.0 dB)")
        self.lblLocked.setObjectName("lblVolLock")
        self.lblLocked.setProperty("cls", "ok")
        self.lblLocked.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.volStack = QStackedWidget()
        self.volStack.setObjectName("volStack")
        self._volPage = QWidget()
        self._volPage.setObjectName("volPage")
        # v1.6.5: place btnVolMute / lblVol / vol directly at y=0, h=btn_h
        # inside _volPage instead of QHBoxLayout so macOS QMacStyle's
        # asymmetric layout-item insets (QPushButton/QLabel vs QSlider)
        # cannot shift the speaker icon and "100%" downward by ~3px.
        self.btnVolMute.setParent(self._volPage)
        self.lblVol.setParent(self._volPage)
        self.vol.setParent(self._volPage)
        self._lockPage = QWidget()
        self._lockPage.setObjectName("lockPage")
        pl = QHBoxLayout(self._lockPage)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.addStretch(1)          # right-aligned (user: 右寄せ)
        pl.addWidget(self.lblLocked)
        self.volStack.addWidget(self._volPage)
        self.volStack.addWidget(self._lockPage)
        self._lay.addWidget(self.volStack)
        self._layout_vol_page()
        self._paint_vol()

    _SPEAKER_VOL_GAP = 0   # v1.8.1: snug gap next to "100%" (button has 7px inner pad)

    def _layout_vol_page(self) -> None:
        """Explicitly pin speaker / percentage / slider to identical y=0
        and height=volStack.height() so all three share one exact vertical
        center across macOS QMacStyle and Linux Fusion/Breeze.
        Right-aligned inside volStack so the speaker sits snugly next to
        the volume readout while the slider right edge stays fixed."""
        h = self.volStack.height() or self.btnVolMute.height() or 34
        sp = self._lay.spacing()
        bw = self.btnVolMute.width() or h
        lw = self.lblVol.width() or 40
        vw = self.vol.width() or 140
        total_w = self.volStack.width() or self._vol_group_w()
        vx = max(0, total_w - vw)
        lx = max(0, vx - sp - lw)
        bx = max(0, lx - self._SPEAKER_VOL_GAP - bw)
        self.btnVolMute.setGeometry(bx, 0, bw, h)
        self.lblVol.setGeometry(lx, 0, lw, h)
        self.vol.setGeometry(vx, 0, vw, h)

    def _vol_group_w(self) -> int:
        """Deterministic fixed width of the volume/lock group — the
        sum of the fixed-size volume controls (same in both modes,
        so nothing on the right side can shift on a mode change)."""
        sp = self._lay.spacing()
        w0 = (self.btnVolMute.width() + self._SPEAKER_VOL_GAP
              + self.lblVol.width() + sp + self.vol.width())
        w1 = self.lblLocked.sizeHint().width() + int(sp * 2)
        return max(w0, w1)

    def opt_anchor_x(self) -> int:
        """Bar-coordinate x of the volume VALUE label's left edge —
        the round-9 OPT alignment line, computed deterministically from
        the fixed right-aligned geometry (identical in Desktop and
        Bit-Perfect modes)."""
        try:
            sx = self.volStack.mapTo(self, QPoint(0, 0)).x()
        except RuntimeError:
            return 0
        if sx <= 0:
            return 0
        sp = self._lay.spacing()
        total_w = self.volStack.width() or self._vol_group_w()
        lw = self.lblVol.width() or 40
        vw = self.vol.width() or 140
        lx = max(0, total_w - vw - sp - lw)
        return sx + lx

    def _vol(self, v: int) -> None:
        self.lblVol.setText(f"{v}%")
        if v > 0:
            self._unmuted = v
            if self.btnVolMute.isChecked():
                self.btnVolMute.blockSignals(True)
                self.btnVolMute.setChecked(False)
                self.btnVolMute.blockSignals(False)
        self.volumeChanged.emit(v / 100.0)
        self._paint_vol()

    def _toggle_mute(self) -> None:
        if self.btnVolMute.isChecked():
            self._unmuted = self.vol.value() or self._unmuted
            self._apply_vol(0)
        else:
            self._apply_vol(self._unmuted or _VOL_DEFAULT)
        self._paint_vol()

    def _apply_vol(self, v: int) -> None:
        self.vol.blockSignals(True)
        self.vol.setValue(v)
        self.vol.blockSignals(False)
        self.lblVol.setText(f"{v}%")
        self.volumeChanged.emit(v / 100.0)

    def set_volume(self, lin: float) -> None:
        """External sync (player state → UI) without re-emitting volumeChanged."""
        v = int(round(min(max(float(lin), 0.0), 1.0) * 100))
        if v != self.vol.value():
            self.vol.blockSignals(True)
            self.vol.setValue(v)
            self.vol.blockSignals(False)
            self.lblVol.setText(f"{v}%")
        if v > 0 and self.btnVolMute.isChecked():
            self.btnVolMute.blockSignals(True)
            self.btnVolMute.setChecked(False)
            self.btnVolMute.blockSignals(False)
        self._paint_vol()

    def _paint_vol(self) -> None:
        px = getattr(self, "_vol_px", 18)
        muted = (self.btnVolMute.isChecked() or self.vol.value() == 0)
        self.btnVolMute.setIcon(QIcon(icons.speaker(
            px, S.TEXT_DIM, muted)))

    def _paint_icons(self) -> None:
        """Vector transport icons; colour only marks the ACTIVE
        state (SUBTRACT-AMBER design policy)."""
        px = getattr(self, "_icon_px", 26)
        dim, acc, fg = S.TEXT_DIM, S.ACCENT, S.TEXT
        self.btnShuffle.setIcon(QIcon(icons.shuffle(
            px, acc if self.btnShuffle.isChecked() else dim)))
        self.btnPrev.setIcon(QIcon(icons.prev(px, fg)))
        self.btnStop.setIcon(QIcon(icons.stop(px, fg)))
        self.btnNext.setIcon(QIcon(icons.next_(px, fg)))
        mode = getattr(self, "_rep_mode", 0)
        badge = ("", "ALL", "1")[mode % 3]
        self.btnRepeat.setIcon(QIcon(icons.repeat(
            px, acc if mode else dim, badge)))
        if hasattr(self, "btnQueue"):
            on = self.btnQueue.isChecked()
            self.btnQueue.setIcon(QIcon(icons.queue(
                px, acc if on else dim, on)))

    def _seek_release(self) -> None:
        self._seek_drag = False
        self.seekRequested.emit(self.seek.value() / 1000.0)

    # ---------- centered FIXED progress area (user rule round 5) ----
    def _schedule_reposition(self) -> None:
        QTimer.singleShot(0, self._reposition)

    def _left_extent(self) -> int:
        sp = self._lay.spacing()
        total = sp
        for w in (self.thumb, self.btnShuffle, self.btnPrev,
                  self.btnPlay, self.btnStop, self.btnNext,
                  self.btnRepeat):
            total += w.width() + sp
        return total + 10  # + title column minimum

    def _right_extent(self) -> int:
        sp = self._lay.spacing()
        # batch7: the right group = selector + gap + the FIXED-width
        # volume/lock stack. Deterministic in BOTH modes — the old
        # per-visibility sum changed when bit-perfect lock swapped
        # widgets, and the whole right side (and the header row that
        # anchors to it) jumped by tens of px (user report).
        gw = self.volStack.width() or self._vol_group_w()
        return (self.deviceCombo.width()
                + self._devGap.sizeHint().width() + gw + sp * 2)

    def _reposition(self) -> None:
        try:
            self._reposition_safe()
        except RuntimeError:
            return  # window already destroyed: stale queued timer

    def _reposition_safe(self) -> None:
        w, h = self.width(), self.height()
        f = getattr(self, "_spec_font", 13)
        m_l = 12
        m_r = getattr(self, "_right_margin", 34)
        if not (hasattr(self, "_mw") and hasattr(self, "_rightPad")
                and hasattr(self, "_devGap")):
            return  # still constructing
        if w < 300 or h < 40:
            return
        R = self._right_extent()
        q_reserve = (self.btnQueue.width() or int(f * 3)) + 16
        span_r = w - m_r - R - q_reserve  # right edge of free span (leaves room for btnQueue)
        # measure the progress area first: centered, width by the
        # signal-string target, reserved a readable minimum for the
        # title column (user rule round 5)
        # reserved readable width for the title column — raised to
        # ~20 chars at 100% (user round 35: long titles/artists
        # must not be needlessly cut off)
        tmin = int(f * 20)
        left_needed = max(self._left_extent() - 10 + tmin,
                         self._left_extent())
        avail = span_r - left_needed - m_l
        if avail < int(f * 24):  # very tight: drop the title reserve
            avail = span_r - self._left_extent() - m_l
        mw_w = max(int(f * 10),
                   min(getattr(self, "_wtarget", 320), avail))
        x = max((w - mw_w) // 2, self._left_extent() + m_l)
        x = min(x, span_r - mw_w)
        xc = (w - mw_w) // 2
        min_x = self._left_extent() + tmin + 14
        if xc >= self._left_extent() + m_l and xc < min_x:
            # centering is feasible but the title column would be
            # squeezed: shrink the PROGRESS area symmetrically so
            # both hold (round 35 user priority: names readable)
            mw2 = w - 2 * min_x
            if mw2 >= int(f * 20):
                mw_w = mw2
                x = (w - mw_w) // 2
        # transport hugs the progress area's left edge; the title
        # column (stretch) absorbs the rest and gets long again
        tgt = max(x - 14, self._left_extent())
        pad = max(6, (w - m_r - R) - tgt)
        self._rightPad.changeSize(
            pad, 0, QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Minimum)
        # the spacer hint change must redistribute synchronously —
        # offscreen (and occasionally real) runs otherwise measure
        # a stale title slot (round 33 sidebar lesson)
        self._lay.invalidate()
        self._lay.activate()
        self._layout_vol_page()
        # vertical (user rule round 25): the seek bar sits on the
        # SAME horizontal line as the volume slider — align the seek
        # groove's center Y with the volume slider's center Y, the
        # time labels below. mid has zero margins, so seek starts at
        # the _mw top.
        # round 37: in Pure Direct the volume widgets are hidden
        # (bit-perfect lock) and an un-shown widget carries no valid
        # layout geometry — anchoring on it pinned the progress area
        # to the bar's bottom edge on first launch (measured:
        # _mw.y=81/118). Fall back to the bar's center line, which
        # IS the volume line: the right group is vertically centered
        # in both modes (measured desktop: vol center == h // 2).
        need = self._mw.sizeHint().height()
        vol_cy = self._vol_line_y(h)
        y = vol_cy - self.seek.sizeHint().height() // 2
        y = max(2, min(y, h - need - 2))
        self._mw.setGeometry(x, y, mw_w, need)
        self._mw.raise_()
        # design-finish round 1: queue toggle = symmetric in the
        # remaining gap (user: "center of the interval between the
        # seek's right end and the DAC selector's left end"), same
        # center line as the volume/seek line (vol_cy).
        bw = self.btnQueue.width()
        bh = self.btnQueue.height()
        if bw > 0 and bh > 0:
            gap_l, gap_r = x + mw_w, self.deviceCombo.x()
            qx = (gap_l + gap_r) // 2 - bw // 2
            if gap_r - gap_l < bw + 12:
                qx = gap_r - bw - 6  # tight window: hug the combo
            qx = max(gap_l + 4, qx)
            qy = max(2, min(vol_cy - bh // 2, h - bh - 2))
            self.btnQueue.setGeometry(qx, qy, bw, bh)
            self.btnQueue.raise_()

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._schedule_reposition()

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._schedule_reposition()

    # ---------- updates ----------
    def set_track(self, title: str, artist: str, album: str = "",
                  pixmap=None, live: bool = False,
                  album_ok: bool = False,
                  artist_ok: bool = False) -> None:
        self.lblTrack.set_full(title)
        self.lblAlbum.set_full(album)
        self.lblAlbum.set_clickable(album_ok)
        self.lblArtist.set_full(artist)
        self.lblArtist.set_clickable(artist_ok)
        self.lblLive.setVisible(live)
        if pixmap is not None:
            self.thumb.setPixmap(pixmap)
        else:
            self.thumb.clear()

    def set_position(self, pos: float, dur: float) -> None:
        if not self._seek_drag:
            dur_ms = int(dur * 1000)
            pos_ms = int(pos * 1000)
            if self.seek.maximum() != dur_ms:
                self.seek.setRange(0, dur_ms)
            if self.seek.value() != pos_ms:
                self.seek.setValue(pos_ms)
        pos_txt = _fmt_time(pos)
        if self.lblPos.text() != pos_txt:
            self.lblPos.setText(pos_txt)
        # batch4: an unknown duration (live radio, dur == 0) must
        # CLEAR the label — the old value from the previous file
        # used to sit there forever ("LIVE • 3:41" nonsense).
        dur_txt = _fmt_time(dur) if dur else "0:00"
        if self.lblDur.text() != dur_txt:
            self.lblDur.setText(dur_txt)

    def set_playing(self, playing: bool) -> None:
        self.btnPlay.setText("❚❚" if playing else "▶")
        self.btnPlay.set_playing(playing)

    def set_cover_mode(self, on: bool) -> None:
        """v1.6.8: In COVER VIEW, hide duplicate bottom-left thumbnail &
        3-line track metadata (retaining layout geometry so transport &
        seek bar never shift) and enable seamless transparent chrome."""
        flag = bool(on)
        if flag == getattr(self, "_cover_mode", False):
            return
        self._cover_mode = flag
        self.thumb.setVisible(not flag)
        self._leftWrap.setVisible(not flag)
        self.setProperty("coverSeamless", "true" if flag else "false")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        st = self.style()
        if st is not None:
            st.unpolish(self)
            st.polish(self)
            for child in (self._leftWrap, self._mw, self.volStack,
                          self._volPage, self._lockPage, self.deviceCombo):
                st.unpolish(child)
                st.polish(child)
        self.update()

    def set_repeat(self, mode: int) -> None:
        self._rep_mode = mode % 3
        self.btnRepeat.setToolTip(
            f"Repeat: {['OFF', 'ALL', 'ONE'][self._rep_mode]}")
        self._paint_icons()

    def _sync_device_tooltip(self, idx: int) -> None:
        if idx < 0:
            self.deviceCombo.setToolTip("")
            return
        tip = self.deviceCombo.itemData(idx, Qt.ItemDataRole.ToolTipRole)
        self.deviceCombo.setToolTip(
            str(tip or self.deviceCombo.itemText(idx) or ""))

    def _on_device_changed(self, i: int) -> None:
        self._sync_device_tooltip(i)
        self.deviceSelected.emit(self.deviceCombo.itemData(i) or "")

    def set_devices(self, devices: list,
                    preferred: str = "") -> None:
        """The DAC row (preferred id) is preselected — the combo used
        to land on whatever card index 0 is (HDA onboard on this
        machine, user report round 7)."""
        from pure_player.core.backends.coreaudio_output import (
            short_device_name,
        )
        self.deviceCombo.blockSignals(True)
        self.deviceCombo.clear()
        short_names = [
            short_device_name(d.name)
            if getattr(d, "kind", "") == "coreaudio" else d.name
            for d in devices
        ]
        # Keep the raw serial suffix only if two devices share the same
        # short model name; otherwise strip "(53081363)" so the model name
        # fits cleanly inside the footer combo without clipping.
        counts: dict[str, int] = {}
        for sn in short_names:
            counts[sn] = counts.get(sn, 0) + 1
        idx = 0
        for i, (d, sn) in enumerate(zip(devices, short_names, strict=True)):
            label = d.name if counts.get(sn, 0) > 1 else sn
            self.deviceCombo.addItem(label, d.id)
            tip = (f"{d.name}  [{d.id}]"
                   if getattr(d, "id", "") else d.name)
            self.deviceCombo.setItemData(
                i, tip, Qt.ItemDataRole.ToolTipRole)
            if preferred and d.id == preferred:
                idx = i
        self.deviceCombo.setCurrentIndex(idx)
        self._sync_device_tooltip(idx)
        self.deviceCombo.blockSignals(False)

    def set_bit_perfect_lock(self, locked: bool) -> None:
        # batch7: page swap inside the fixed-width group — outer
        # geometry never changes (see the layout comment in __init__)
        self.volStack.setCurrentIndex(1 if locked else 0)
        self._schedule_reposition()

    def _vol_line_y(self, h: int) -> int:
        """Bar-coordinate center y of the volume line. The stack is
        a fixed-height box vertically centered in the right group,
        so its center is the SAME line whether the volume page or
        the bit-perfect page is active — the seek/queue controls
        anchor on it and never jump between modes (round 25/37
        intent made mode-independent by construction)."""
        if self.volStack.height() >= 12 and self.volStack.isVisible():
            return self.volStack.y() + (self.volStack.height() + 1) \
                // 2
        return h // 2

    def apply_spec(self, spec) -> None:
        self.setFixedHeight(spec.bar_h)
        # v1.5.1: align the right edge of the volume bar / Bit-Perfect Fixed
        # readout with the album grid & track list right edge (page_margins
        # right + scrollbar width).
        self._right_margin = spec.s(20) + int(spec.font * 1.1)
        self._lay.setContentsMargins(12, 6, self._right_margin, 6)
        # 64px 1:1 jacket at 100% (was 40) — user round 35; the
        # bar height (spec.bar_h) grew with it (styles.SPECS)
        size = int(64 * spec.factor)
        self.thumb.setFixedSize(size, size)
        self._leftWrap.setFixedHeight(size)
        # title 15-16px bold / album+artist 14px at 100% (user
        # round 35/36, colors per DESIGN: TEXT / TEXT_MED / TEXT_DIM).
        # v1.8.1: zero top/bottom padding so title top aligns with jacket
        # top and artist bottom aligns with jacket bottom, with balanced
        # vertical gaps distributed between the three lines.
        f = spec.font
        bold = bool(getattr(spec, "bold_ui", False))
        w_track = S.ui_weight_css(bold, 700, emphasis=True)
        w_sub = " font-weight:700;" if bold else ""
        self.lblTrack.setStyleSheet(
            f"font-weight:{w_track}; font-size:{int(f * 1.2)}px; "
            f"color:{S.TEXT}; padding:0px; margin:0px;")
        self.lblAlbum.set_base_css(
            f"font-size:{int(f * 1.1)}px;{w_sub} color:{S.TEXT_MED}; "
            f"padding:0px; margin:0px;")
        self.lblArtist.set_base_css(
            f"font-size:{int(f * 1.1)}px;{w_sub} color:{S.TEXT_DIM}; "
            f"padding:0px; margin:0px;")
        # Pin each line to a tight single-line height (~18-19px at 100%) so
        # the 64px wrap distributes ~4-5px of clean breathing room between
        # title/album/artist while keeping top(title)==top(jacket) and
        # bottom(artist)==bottom(jacket) without clipping descenders.
        line_h_top = max(18, int(round(f * 1.45)))
        line_h_sub = max(17, int(round(f * 1.38)))
        self.lblTrack.setFixedHeight(line_h_top)
        self.lblAlbum.setFixedHeight(line_h_sub)
        self.lblArtist.setFixedHeight(line_h_sub)
        self._leftLay.setSpacing(0)
        # crystal-ball play button: square footprint (circle), slightly
        # larger than the flat icon buttons (user request round 22)
        play_side = int(spec.btn_h * 1.4)
        self.btnPlay.setFixedSize(play_side, play_side)
        side = int(spec.btn_h * 1.15)
        self._icon_px = int(spec.btn_h * 0.72)
        for b in (self.btnShuffle, self.btnPrev, self.btnStop,
                  self.btnNext, self.btnRepeat, self.btnQueue):
            b.setFixedSize(side, spec.btn_h)
            b.setIconSize(QSize(side - 10, spec.btn_h - 10))
        self._paint_icons()
        # output selector width: compact but readable for long DAC
        # names (user request round 7: a little wider than font*13)
        self.deviceCombo.setFixedWidth(int(spec.font * 16))
        # gap between the output selector and the speaker button
        self._devGap.changeSize(
            int(spec.font * 3), 0, QSizePolicy.Policy.Fixed,
            QSizePolicy.Policy.Minimum)
        # the volume label must NOT grow its width at "100%" — fit
        # "100%" tightly so the speaker icon sits cleanly beside it
        # without shifting the right group (v1.8.1).
        from PySide6.QtGui import QFont, QFontMetrics
        vol_font = QFont(S.mono_family())
        vol_font.setPixelSize(spec.font)
        S.apply_ui_weight(vol_font, bold)
        vol_w = max(
            int(spec.font * 2.8),
            QFontMetrics(vol_font).horizontalAdvance("100%") + 4,
        )
        self.lblVol.setFixedWidth(vol_w)
        self.lblVol.setFixedHeight(int(spec.btn_h))
        self.vol.setFixedWidth(int(140 * spec.factor))
        self.vol.setFixedHeight(int(spec.btn_h))
        # target width of the centered progress area: a little wider
        # than the (old) full signal-path string — the user-approved
        # progress width stays identical even though the chips left
        # the bar (round 25). Measured with the REAL monospace font
        # (the widget's fontMetrics() ignores the stylesheet family —
        # it measured 60px too narrow)
        self._spec_font = spec.font
        ref = ("IN: WAV 16bit/44.1kHz Stereo  \u2794  OUT: "
               "PipeWire \u2192 default sink float32/44k "
               "[DSP active]")
        ref_font = QFont(S.mono_family())
        ref_font.setPixelSize(spec.font)
        S.apply_ui_weight(ref_font, bold)
        fm = QFontMetrics(ref_font)
        self._wtarget = fm.horizontalAdvance(ref) + int(
            spec.font * 1.2)
        self._schedule_reposition()
        vside = int(spec.btn_h)
        self.btnVolMute.setFixedSize(vside, vside)
        # v1.8.1: 1.1x enlargement over v1.6.5's 18px icon (20px at 100%,
        # scaled cleanly) while keeping the 34px button footprint unchanged.
        vol_icon_px = max(18, int(round(18 * 1.1 * spec.factor)))
        self._vol_px = vol_icon_px
        self.btnVolMute.setIconSize(QSize(vol_icon_px, vol_icon_px))
        self._paint_vol()
        # batch7: the volume/lock group is a fixed-width, fixed-
        # height stack in every scale — switching Pure<->Desktop
        # only changes the PAGE, never the group's box (the whole
        # right side + the header rows anchored to it stay put)
        self.volStack.setFixedWidth(self._vol_group_w())
        self.volStack.setFixedHeight(int(spec.btn_h))
        self._layout_vol_page()
