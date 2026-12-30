"""System Capture as a studio routing console (round 44).

Four cards, dark metal like the EQ screen — no OS-blue anywhere
(rounds 13/14/20 palette rules; zebra rows via RowBgDelegate):
1. SIGNAL PATH   System Apps ➔ Pure Player sink ➔ 64-bit DSP ➔ DAC
2. VIRTUAL SINK & DAEMON   sink power + badge, systemd daemon,
   Route-All (pactl set-default-sink), 10/20/50 ms latency segments
3. INPUT LEVEL METER   large L/R meter, dB ticks −60/−36/−24/−12/
   −6/−3/0, green→amber→red, peak-hold, detected format line
4. ACTIVE AUDIO STREAMS   live `pactl list sink-inputs` bookkeeping
   with a per-row "Send to Pure Player" move (pactl move-sink-input)

All objectNames the main window / tests rely on are kept:
capturePanel, lblCaptureStatus, btnSinkToggle, btnDaemonToggle,
captureLevel. The latency combo became segment buttons (btnLat_*),
which the updated test drives instead.
"""
from __future__ import annotations

import html
import math

from PySide6.QtCore import QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pure_player.ui import styles as S
from pure_player.ui.library_view import RowBgDelegate
from pure_player.ui.signalpath import SignalArrow

TICKS = (0, -3, -6, -12, -24, -36, -60)


def _badge_css(kind: str, f: int) -> str:
    col = {"on": S.SUCCESS, "off": S.TEXT_DIM, "warn": S.ERROR,
           "amber": S.ACCENT}.get(kind, S.TEXT_DIM)
    return (f"QLabel {{ color: {col}; border: 1px solid {col};"
            f" border-radius: {max(3, f // 2)}px;"
            f" padding: 2px {int(f * 0.6)}px; font-weight: 700;"
            f" font-size: {f}px; }}")


class StereoLevelMeter(QWidget):
    """Two studio-style vertical bars with dB scale, peak-hold and
    RMS ticks; green → amber (#D4A359) → red near 0 dBFS.

    Label-overlap fix (docs/ai/TASK.md round): every label row is
    sized from ScaleSpec `f` + QFontMetrics instead of fixed px —
    * the L / R / dBFS caption row reserves fm.height() pinned to
      the bottom edge, so glyphs never clip at 100/150/200%;
    * dB scale labels stay INSIDE the scale area (bottom-clamped),
      right-aligned a font-scaled inset away from the tick marks,
      so "-60" can never touch "dBFS" nor cross a bar;
    * a tick label overlapping the one above is skipped (studio
      major-tick behaviour); every tick LINE of 0/-3/-6/-12/-24/
      -36/-60 is still drawn.
    * the vertical size policy is Expanding/Ignored and the hard
      minimum is caption-safe only (top pad + gap + metrics
      caption row): the app window is a fixed 2048x1152 and at
      150/200% UI scale the four cards need more vertical px
      than the viewport.  With a hard ≥13.5*f minimum QWidget
      refused to shrink, the meter overflowed its card and the
      card below painted over the caption row (measured at 150%:
      L/R/dBFS hidden).  The layout now squeezes the meter into
      its card; the comfortable 13.5*f body is what the stretch
      distribution hands it whenever the page fits (unchanged at
      100%), and paintEvent drops the scale part before ever
      touching the captions.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._f = 13
        self._bold = False
        self._peak = [0.0, 0.0]     # linear, decaying peak-hold
        self._rms = [0.0, 0.0]
        self._sig = (0.0, 0.0)
        self.active = False
        self.setMinimumSize(220, 170)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                          QSizePolicy.Policy.Ignored)

    # -- fonts / reserved rows (ScaleSpec + metrics, no fixed px) --
    def _tick_font(self) -> QFont:
        qf = QFont(S.mono_family())
        qf.setPixelSize(max(10, int(self._f * 0.85)))
        S.apply_ui_weight(qf, bool(getattr(self, "_bold", False)))
        return qf

    def _cap_font(self) -> QFont:
        qf = QFont(self.font().family())
        qf.setPixelSize(max(10, int(self._f * 0.92)))
        S.apply_ui_weight(qf, bool(getattr(self, "_bold", False)))
        return qf

    def _cap_h(self) -> int:
        """Caption row box (L / R / dBFS) height from real metrics.
        Measured 100%: the old max(1.2*f, 14) box was 15px against
        21px font height → crushed/clipped captions."""
        return (QFontMetrics(self._cap_font()).height()
                + max(4, int(self._f * 0.4)))

    def _cap_gap(self) -> int:
        """Clear band between the scale area and the caption row."""
        return max(3, int(self._f * 0.3))

    def apply_spec(self, spec) -> None:
        self._f = spec.font
        self._bold = bool(getattr(spec, "bold_ui", False))
        f = self._f
        # HARD floor = caption-safe only (top pad + gap + metrics
        # caption row).  A ≥13.5*f hard floor cannot be honoured
        # in the fixed 2048x1152 window at 150/200%: QWidget
        # refuses to shrink below minimumSize, the meter then
        # overflowed its card and the card below painted over
        # the labels (measured).  The full comfortable meter
        # (13.5*f) is what the layout hands this expansive
        # widget whenever the page fits — unchanged at 100% —
        # and paintEvent degrades the scale part first, never
        # the captions.
        self.setMinimumSize(
            int(f * 15),
            int(f * 0.4) + self._cap_gap() + self._cap_h())
        self.update()

    def set_levels(self, lp: float, rp: float, lrms: float,
                   rrms: float) -> None:
        for i, v in ((0, lp), (1, rp)):
            self._peak[i] = max(v, self._peak[i] * 0.86 - 1e-4)
        self._rms = [lrms, rrms]
        self._sig = (lp, rp)
        self.update()

    def set_active(self, on: bool) -> None:
        self.active = bool(on)
        if not on:
            self._peak = [0.0, 0.0]
            self._rms = [0.0, 0.0]
            self._sig = (0.0, 0.0)
        self.update()

    @staticmethod
    def _lin_to_y(v: float, h: int) -> float:
        if v <= 1e-6:
            return float(h)
        db = max(-60.0, 20.0 * math.log10(v))
        return (60.0 - (db + 60.0)) / 60.0 * h

    @staticmethod
    def _seg_color(db: float) -> QColor:
        if db < -12.0:
            return QColor(S.SUCCESS)
        if db < -3.0:
            return QColor(S.ACCENT)
        return QColor(S.ERROR)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        f = self._f
        p.fillRect(0, 0, w, h, QColor(S.BASE))
        # Columns: [scale labels | tick marks | two bars | right
        # pad]. The caption row (L / R / dBFS) is a metrics-sized
        # band pinned to the bottom edge; the scale area stops a
        # _cap_gap() clear band above it (measured: -60 and dBFS
        # overlapped and L/R clipped at exactly this boundary).
        lab_w = int(f * 3.2)
        lab_pad = max(3, int(f * 0.45))   # label -> tick-mark gap
        x0 = lab_w + int(f * 0.6)
        bar_area = w - lab_w - int(f * 2.6)
        gap = max(6, int(f * 0.8))
        bw = (bar_area - gap) // 2
        top = int(f * 0.4)
        cap_h = self._cap_h()
        cap_top = h - cap_h
        bh = cap_top - self._cap_gap() - top
        # Squeezed windows (fixed app window at high UI scale):
        # the scale part needs a mini-meter at least (2*f px of
        # bar body) to stay meaningful, so it degrades away —
        # while the metrics-sized caption band (dBFS / L / R) is
        # always drawn pinned inside the widget, never over the
        # frame nor the bars.
        scale_ok = bh >= int(f * 2)
        if not scale_ok:
            bh = max(0, bh)
        # dB scale: short tick marks beside the bars (never under
        # the text any more).  Labels sit in the scale column,
        # centred on their tick, clamped INSIDE the scale area so
        # "-60" can never reach the caption row; a label that
        # would overlap the one above is skipped while its tick
        # line stays drawn (studio major-tick behaviour).
        tick_font = self._tick_font()
        cap_font = self._cap_font()
        th = QFontMetrics(tick_font).height()
        p.setFont(tick_font)
        txt_w = lab_w - lab_pad
        prev_bottom = -(1 << 30)
        if scale_ok:
            for db in TICKS:
                y = int(top + (60.0 - (db + 60.0)) / 60.0 * bh)
                col = QColor(S.BORDER) if db != 0 else QColor(
                    S.TEXT_DIM)
                p.setPen(col)
                p.drawLine(lab_w + 1, y, max(lab_w + 1, x0 - 2), y)
                box_top = min(max(y - th // 2, top),
                              top + bh - th - max(2, int(f * 0.2)))
                if box_top >= prev_bottom + 2:
                    p.setPen(QColor(S.TEXT_DIM))
                    p.drawText(QRect(0, box_top, txt_w, th),
                               Qt.AlignmentFlag.AlignRight
                               | Qt.AlignmentFlag.AlignVCenter,
                               str(db))
                    prev_bottom = box_top + th
        for i in range(2):
            bx = x0 + i * (bw + gap)
            if scale_ok:
                p.fillRect(bx, top, bw, bh, QColor(S.SURFACE))
                p.setPen(QColor(S.BORDER))
                p.drawRect(bx, top, bw, bh)
                # peak-hold bar: thin bright column from the top
                pk = self._peak[i] if self.active else 0.0
                rms = self._rms[i] if self.active else 0.0
                sig = self._sig[i] if self.active else 0.0
                # segment blocks (30 steps): signal up to its
                # level in the band color, RMS underneath as a
                # dim fill
                n = 30
                seg_h = bh / n
                dbv = (20.0 * math.log10(sig)
                       if sig > 1e-6 else -90.0)
                dbr = ((20.0 * math.log10(rms))
                       if rms > 1e-6 else -90.0)
                for k in range(n):
                    dbk = -60.0 + (k + 1) * 60.0 / n
                    y = top + bh - int((k + 1) * seg_h)
                    hgt = max(1, int(seg_h) - 2)
                    if dbv >= dbk:
                        col = self._seg_color(dbk)
                        a = 255 if dbv - dbk < 6.0 else 205
                        p.fillRect(bx + 2, y, bw - 4, hgt,
                                   QColor(col.red(), col.green(),
                                          col.blue(), a))
                    elif dbr >= dbk:
                        p.fillRect(bx + 2, y, bw - 4, hgt,
                                   QColor(S.SUCCESS).darker(160))
                ypk = self._lin_to_y(pk, bh)
                if pk > 1e-6:
                    yline = top + int(ypk)
                    p.setPen(QColor(S.ERROR if pk >= 0.985
                                    else S.TEXT))
                    p.drawLine(bx + 1, yline, bx + bw - 2, yline)
            # channel caption inside the full metrics band below
            # the bars — never cut off, never touching the frame
            p.setPen(QColor(S.TEXT_DIM))
            p.setFont(cap_font)
            p.drawText(QRect(bx, cap_top, bw, cap_h),
                       Qt.AlignmentFlag.AlignHCenter
                       | Qt.AlignmentFlag.AlignVCenter, "LR"[i])
        # unit caption: same band, same right edge as the dB
        # labels, a full _cap_gap() clear of the "-60" label
        p.setPen(QColor(S.TEXT_DIM))
        p.setFont(cap_font)
        p.drawText(QRect(0, cap_top, txt_w, cap_h),
                   Qt.AlignmentFlag.AlignRight
                   | Qt.AlignmentFlag.AlignVCenter, "dBFS")
        p.end()


class CaptureView(QWidget):
    routeRequested = Signal(bool)
    latencyRequested = Signal(int)          # µs
    refreshRequested = Signal()
    streamMoveRequested = Signal(str, bool)  # sink-input id, to_pure
    macInputChanged = Signal(str)            # macOS input device name

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("capturePanel")
        self._f = 13
        self._bold = False
        self._lat = 0
        # macOS display mode state (Linux default view stays 1px
        # unchanged: these widgets start hidden, _mac_mode False)
        self._mac_mode = False
        self._mac_selected = ""
        self._mac_devices: list[dict] = []
        lay = QVBoxLayout(self)
        # design-finish round 1: unified page margins (real spec is
        # applied via apply_scale→apply_spec; constructor uses the
        # 100% default until then — CaptureView() takes no spec)
        lay.setContentsMargins(*S.page_margins(S.SPECS["100"]))
        lay.setSpacing(10)

        # -- card 1: signal path ----------------------------------------
        self.cardPath, v1 = self._card(lay, "SIGNAL PATH")
        row = QHBoxLayout()
        self.pathRow = row
        # round 45: enlarged step text (14px bold main / 12px sub)
        # and 16px amber arrows — readability per user request
        row.setSpacing(max(8, int(self._f * 1.0)))
        self.lblApps = self._step("System Apps",
                                  "Browsers, Media Players, etc.")
        self.ar1 = SignalArrow()
        self.lblSink = self._step("Pure Player Virtual Sink", "–")
        self.ar2 = SignalArrow()
        self.lblDsp = self._step("64-bit Float DSP (EQ)", "–")
        self.ar3 = SignalArrow()
        self.lblDac = self._step("DAC Output", "–")
        self.lblDac.setObjectName("lblPathDac")
        for ar in (self.ar1, self.ar2, self.ar3):
            ar.set_font(self._arrow_px())
        for wdg in (self.lblApps, self.ar1, self.lblSink, self.ar2,
                    self.lblDsp, self.ar3, self.lblDac):
            row.addWidget(wdg, 1 if isinstance(wdg, QLabel) else 0,
                          Qt.AlignmentFlag.AlignVCenter)
        v1.addLayout(row)
        sub = QHBoxLayout()
        self.capStatus = QLabel("Pure Player virtual sink: –")
        self.capStatus.setObjectName("lblCaptureStatus")
        self.capStatus.setProperty("cls", "mono")
        self.lblSinkBadge = self._badge("OFF", "off")
        self.lblEngineBadge = self._badge("ENGINE IDLE", "off")
        sub.addWidget(self.capStatus)
        sub.addSpacing(int(self._f * 2))
        sub.addWidget(self.lblSinkBadge)
        sub.addWidget(self.lblEngineBadge)
        sub.addStretch(1)
        v1.addLayout(sub)

        # ---- card 2: virtual sink & daemon ------------------------
        self.cardCtl, v2 = self._card(
            lay, "VIRTUAL SINK & DAEMON")
        row2 = QHBoxLayout()
        # macOS widgets at the head of row2 (before btnSink); both
        # start hidden so the Linux layout is untouched
        self.lblMacInput = QLabel("Input device")
        self.lblMacInput.setProperty("cls", "dim")
        self.lblMacInput.setVisible(False)
        self.cmbMacInput = QComboBox()
        self.cmbMacInput.setObjectName("cmbMacCaptureInput")
        self.cmbMacInput.setMinimumWidth(220)
        self.cmbMacInput.setVisible(False)
        self.cmbMacInput.currentIndexChanged.connect(
            self._on_mac_combo_changed)
        row2.addWidget(self.lblMacInput)
        row2.addWidget(self.cmbMacInput)
        self.btnSink = QPushButton("Sink ON")
        self.btnSink.setObjectName("btnSinkToggle")
        self.btnSink.setProperty("cls", "pill")
        self.btnSink.setCheckable(True)
        self.btnSink.setToolTip(
            "Create or remove the Pure Player virtual sink")
        self.btnDaemon = QPushButton("Background daemon")
        self.btnDaemon.setObjectName("btnDaemonToggle")
        self.btnDaemon.setProperty("cls", "pill")
        self.btnDaemon.setCheckable(True)
        self.btnDaemon.setToolTip(
            "Enable or disable the pure-player-daemon systemd --user service")
        self.btnRoute = QPushButton("Route All System Audio")
        self.btnRoute.setObjectName("btnRouteAll")
        self.btnRoute.setProperty("cls", "pill")
        self.btnRoute.setCheckable(True)
        self.btnRoute.setToolTip(
            "Switch OS default output to Pure Player "
            "(pactl set-default-sink)")
        self.btnRoute.toggled.connect(self.routeRequested)
        for b in (self.btnSink, self.btnDaemon, self.btnRoute):
            row2.addWidget(b)
        row2.addStretch(1)
        v2.addLayout(row2)
        lat = QHBoxLayout()
        cap = QLabel("Latency target")
        cap.setProperty("cls", "dim")
        self.lblLatCap = cap          # hidden in macOS mode
        lat.addWidget(cap)
        self._latgrp = QButtonGroup(self)
        self._latgrp.setExclusive(True)
        self.latBtns: dict[int, QPushButton] = {}
        for ms in (10, 20, 50):
            b = QPushButton(f"{ms} ms")
            b.setObjectName(f"btnLat_{ms}")
            b.setProperty("cls", "seg")
            b.setCheckable(True)
            self._latgrp.addButton(b)
            self.latBtns[ms] = b
            lat.addWidget(b)
            b.clicked.connect(
                lambda _c, m=ms: self.latencyRequested.emit(
                    m * 1000))
        self.lblLatInfo = QLabel("now: –")
        self.lblLatInfo.setProperty("cls", "mono")
        lat.addWidget(self.lblLatInfo)
        lat.addStretch(1)
        v2.addLayout(lat)
        self.lblDaemonInfo = QLabel("daemon: –")
        self.lblDaemonInfo.setProperty("cls", "mono")
        v2.addWidget(self.lblDaemonInfo)

        # ---- card 3: input level meter ----------------------------
        hrow = QHBoxLayout()
        lay.addLayout(hrow, 1)
        self.cardMeter, v3 = self._card(
            hrow, "INPUT LEVEL METER", 1)
        mrow = QHBoxLayout()
        self.level = StereoLevelMeter()
        self.level.setObjectName("captureLevel")
        mrow.addWidget(self.level, 1)
        info = QVBoxLayout()
        self.lblInFormat = QLabel("No Signal")
        self.lblInFormat.setObjectName("lblInFormat")
        self.lblInFormat.setProperty("cls", "big")
        self.lblStreamCount = QLabel("0 active streams")
        self.lblStreamCount.setProperty("cls", "dim")
        note = QLabel(
            "Live format entering the virtual sink.\n"
            "With Sink ON + Desktop/DSP mode, audio is processed "
            "through the 64-bit EQ and routed to the DAC.")
        note.setWordWrap(True)
        note.setProperty("cls", "dim")
        self.lblMeterNote = note      # macOS mode swaps its text
        info.addWidget(self.lblInFormat)
        info.addWidget(self.lblStreamCount)
        info.addStretch(1)
        info.addWidget(note)
        mrow.addLayout(info, 1)
        v3.addLayout(mrow)

        # ---- card 4: active streams -------------------------------
        self.cardStreams, v4 = self._card(
            lay, "ACTIVE AUDIO STREAMS")
        self.tree = QTreeWidget()
        self.tree.setObjectName("streamsTable")
        self.tree.setColumnCount(5)
        self.tree.setHeaderLabels(
            ["App", "Stream", "Format", "Output", "Route"])
        self.tree.setRootIsDecorated(False)
        # measured (round 43): a transparent palette Highlight keeps
        # the OS blue on real xcb — pin SURFACE+ACCENT explicitly
        from PySide6.QtGui import QPalette
        pal = self.tree.palette()
        pal.setColor(QPalette.ColorRole.Highlight,
                     QColor(S.SURFACE))
        pal.setColor(QPalette.ColorRole.HighlightedText,
                     QColor(S.ACCENT))
        self.tree.setPalette(pal)
        self.tree.setItemDelegate(RowBgDelegate(self.tree))
        hh = self.tree.header()
        hh.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(
            4, QHeaderView.ResizeMode.Fixed)
        hh.resizeSection(4, int(self._f * 16))
        v4.addWidget(self.tree)
        self.lblGuide = QLabel(
            "No applications are currently streaming to Pure Player.\n"
            "Select \"Pure Player\" as the output device in your apps "
            "(browsers, media players, etc.) or click \"Route All "
            "System Audio\" to list active streams here.")
        self.lblGuide.setProperty("cls", "dim")
        self.lblGuide.setWordWrap(True)
        self.lblGuide.setAlignment(
            Qt.AlignmentFlag.AlignHCenter
            | Qt.AlignmentFlag.AlignVCenter)
        self.btnRefresh = QPushButton("Refresh")
        self.btnRefresh.setObjectName("btnRefreshStreams")
        self.btnRefresh.clicked.connect(
            self.refreshRequested.emit)
        v4.addWidget(self.lblGuide)
        v4.addWidget(self.btnRefresh, 0,
                     Qt.AlignmentFlag.AlignHCenter)

    # -- helpers ----------------------------------------------------
    def _card(self, parent_lay, title: str,
              stretch: int = 0) -> tuple[QFrame, QVBoxLayout]:
        fr = QFrame()
        fr.setObjectName(
            "capCard_" + title.split()[0].lower())
        fr.setProperty("cls", "card")
        v = QVBoxLayout(fr)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)
        cap = QLabel(title)
        cap.setProperty("cls", "cap")
        fr._title = cap
        v.addWidget(cap)
        parent_lay.addWidget(fr, stretch)
        return fr, v

    def _arrow_px(self) -> int:
        return max(16, int(self._f * 1.25))

    def _step(self, main: str, sub: str) -> QLabel:
        lb = QLabel()
        lb.setObjectName("lblPathStep")
        lb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lb.setProperty("cls", "pathstep")
        lb.setText(self._step_html(main, sub, False))
        return lb

    def _step_html(self, main: str, sub: str,
                   sub_active: bool = False) -> str:
        """Round 45: main line ~14px bold #ECEEF2, sub line 12px
        #B0B7C6 (green #34D399 when that stage is ACTIVE)."""
        f1 = max(13, int(self._f * 1.15))
        f2 = max(12, int(self._f * 0.93))
        bold = bool(getattr(self, "_bold", False))
        w1 = S.ui_weight_css(bold, 700, emphasis=True)
        w2 = S.ui_weight_css(bold, 400)
        subc = S.SUCCESS if sub_active else S.TEXT_SUB
        return (
            '<div align="center">'
            f'<span style="font-size:{f1}px;font-weight:{w1};'
            f'color:{S.TEXT};">{html.escape(main)}</span><br>'
            f'<span style="font-size:{f2}px;font-weight:{w2};color:{subc};">'
            f'{html.escape(sub)}</span></div>')

    def _badge(self, text: str, kind: str) -> QLabel:
        lb = QLabel(text)
        lb.setObjectName("lblCapBadge")
        return lb

    # -- macOS display mode --------------------------------------
    def _on_mac_combo_changed(self, idx: int) -> None:
        data = self.cmbMacInput.itemData(idx)
        name = str(data or "").strip()
        if name:
            self._mac_selected = name
            self.macInputChanged.emit(name)

    def selected_mac_input(self) -> str:
        idx = self.cmbMacInput.currentIndex()
        data = self.cmbMacInput.itemData(idx) if idx >= 0 else ""
        return str(data or self._mac_selected or "").strip()

    def _update_mac_guide(self) -> None:
        has_virt = any(d.get("is_virtual") for d in self._mac_devices)
        if not has_virt:
            # BlackHole 2ch not installed yet — install guide
            self.lblGuide.setText(
                "BlackHole 2ch is not installed.\n"
                "1. Run `brew install blackhole-2ch` in Terminal\n"
                "2. Reboot your Mac or restart CoreAudio\n"
                "3. Click Refresh below to update the device list\n"
                "4. Grant microphone access to Pure Player (or Terminal) "
                "in macOS System Settings > Privacy & Security > Microphone")
        else:
            # installed — media player / browser routing guide
            self.lblGuide.setText(
                "BlackHole 2ch detected — Routing Guide:\n"
                "1. Media Players: set Audio Output Device to \"BlackHole 2ch\"\n"
                "2. Browsers / System Audio: System Settings > Sound > Output > \"BlackHole 2ch\"\n"
                "3. Enable Capture ON above: output is locked to the physical DAC\n"
                "   (loopback protection keeps virtual input routed only to physical DAC)")

    def set_mac_mode(self, enabled: bool) -> None:
        self._mac_mode = bool(enabled)
        mac = self._mac_mode
        self.lblMacInput.setVisible(mac)
        self.cmbMacInput.setVisible(mac)
        self.btnDaemon.setVisible(not mac)
        self.btnRoute.setVisible(not mac)
        self.lblLatCap.setVisible(not mac)
        self.lblLatInfo.setVisible(not mac)
        self.lblDaemonInfo.setVisible(not mac)
        for b in self.latBtns.values():
            b.setVisible(not mac)
        if mac:
            self.cardCtl._title.setText("VIRTUAL INPUT & CAPTURE")
            self.cardStreams._title.setText("ROUTING GUIDE")
            self.btnSink.setText(
                "Capture ON" if self.btnSink.isChecked()
                else "Capture OFF")
            self.btnSink.setToolTip(
                "Start or stop virtual audio input capture")
            self.lblSink.setText(self._step_html(
                "Virtual Audio Input",
                self._mac_selected or "BlackHole 2ch not detected",
                self.btnSink.isChecked()))
            self.lblMeterNote.setText(
                "Live format from the virtual audio input (e.g., BlackHole 2ch).\n"
                "With Capture ON, audio is processed through the 64-bit EQ "
                "and routed to the physical DAC.")
            self.tree.setVisible(False)
            self.lblGuide.setVisible(True)
            self.btnRefresh.setVisible(True)
            self._update_mac_guide()
        else:
            self.cardCtl._title.setText("VIRTUAL SINK & DAEMON")
            self.cardStreams._title.setText("ACTIVE AUDIO STREAMS")
            self.btnSink.setText("Sink ON")
            self.btnSink.setToolTip(
                "Create or remove the Pure Player virtual sink")

    def set_mac_devices(self, devices: list[dict],
                        selected: str = "") -> None:
        devs = list(devices or [])
        sel = (selected or "").strip()
        sig = (
            tuple((d.get("index"), d.get("name"), bool(d.get("is_virtual")))
                  for d in devs),
            sel,
            bool(self._mac_mode),
        )
        if getattr(self, "_last_mac_devs_sig", None) == sig:
            return
        self._last_mac_devs_sig = sig
        self._mac_devices = devs
        self._mac_selected = sel
        self.cmbMacInput.blockSignals(True)
        self.cmbMacInput.clear()
        has_virt = any(d.get("is_virtual") for d in self._mac_devices)
        if not self._mac_devices or not has_virt:
            self.cmbMacInput.addItem("BlackHole 2ch not detected", "")
            for d in self._mac_devices:
                name = str(d.get("name", "") or "").strip()
                if name:
                    self.cmbMacInput.addItem(name, name)
            self.cmbMacInput.setEnabled(bool(self._mac_devices))
            idx = 0
            if self._mac_selected:
                for i in range(1, self.cmbMacInput.count()):
                    if self.cmbMacInput.itemData(i) == self._mac_selected:
                        idx = i
                        break
            self.cmbMacInput.setCurrentIndex(idx)
            self._mac_selected = str(
                self.cmbMacInput.itemData(idx) or "").strip()
        else:
            for d in self._mac_devices:
                name = str(d.get("name", "") or "").strip()
                self.cmbMacInput.addItem(name, name)
            self.cmbMacInput.setEnabled(True)
            idx = 0
            for i, d in enumerate(self._mac_devices):
                name = str(d.get("name", "") or "").strip()
                if name == self._mac_selected:
                    idx = i
                    break
            else:
                # fall back to the first virtual device, else 0
                for i, d in enumerate(self._mac_devices):
                    if d.get("is_virtual"):
                        idx = i
                        break
            self.cmbMacInput.setCurrentIndex(idx)
            self._mac_selected = str(
                self._mac_devices[idx].get("name", "") or "").strip()
        self.cmbMacInput.blockSignals(False)
        sub = self._mac_selected if (has_virt or self._mac_selected) else (
            "BlackHole 2ch not detected")
        self.lblSink.setText(self._step_html(
            "Virtual Audio Input", sub, self.btnSink.isChecked()))
        if self._mac_mode:
            self._update_mac_guide()

    # -- state ------------------------------------------------------
    def set_badges(self, sink_on: bool, engine_on: bool,
                   route_on: bool, daemon_enabled: bool,
                   daemon_installed: bool, dsp_active: bool,
                   latency_us: int, dac_text: str) -> None:
        # NOTE: the DSP step's ACTIVE state follows the ENGINE (the
        # 64-bit float pipeline is in the signal chain whenever the
        # capture engine runs); the EQ ON/BYPASS itself is already
        # conveyed by the header tag / EQ page (round 39 logic).
        _ = dsp_active
        sig = (
            bool(self._mac_mode), self._f, bool(sink_on), bool(engine_on),
            bool(route_on), bool(daemon_enabled), bool(daemon_installed),
            int(latency_us), str(dac_text or ""),
            str(getattr(self, "_mac_selected", "")),
        )
        if getattr(self, "_last_badges_sig", None) == sig:
            return
        self._last_badges_sig = sig
        if self._mac_mode:
            f = self._f
            self.lblSinkBadge.setText(
                "INPUT READY" if sink_on else "NO VIRTUAL INPUT")
            self.lblSinkBadge.setStyleSheet(
                _badge_css("on" if sink_on else "off", f))
            self.lblEngineBadge.setText(
                "CAPTURE ACTIVE" if engine_on else "CAPTURE OFF")
            self.lblEngineBadge.setStyleSheet(
                _badge_css("on" if engine_on else "off", f))
            self.btnSink.blockSignals(True)
            self.btnSink.setChecked(engine_on)
            self.btnSink.setText(
                "Capture ON" if engine_on else "Capture OFF")
            self.btnSink.blockSignals(False)
            self.lblSink.setText(self._step_html(
                "Virtual Audio Input",
                (self._mac_selected if (sink_on or self._mac_selected)
                 else "BlackHole 2ch not detected"),
                engine_on))
            self.lblDsp.setText(self._step_html(
                "64-bit Float DSP (EQ)",
                "ACTIVE" if engine_on else "BYPASS", engine_on))
            self.lblDac.setText(self._step_html(
                "DAC Output", dac_text or "–"))
            self.lblDac.setToolTip(dac_text or "")
            return
        f = self._f
        self.lblSinkBadge.setText("SINK ACTIVE" if sink_on
                                  else "SINK OFF")
        self.lblSinkBadge.setStyleSheet(
            _badge_css("on" if sink_on else "off", f))
        self.lblEngineBadge.setText(
            "ENGINE ACTIVE" if engine_on else "ENGINE IDLE")
        self.lblEngineBadge.setStyleSheet(
            _badge_css("on" if engine_on else "off", f))
        # batch4: programmatic state refresh must NOT re-emit the
        # user toggles — setChecked here re-fired routeRequested /
        # daemon toggles during periodic refresh, which on the real
        # machine produced a route/daemon flip loop.
        for b in (self.btnRoute, self.btnDaemon, self.btnSink):
            b.blockSignals(True)
        self.btnRoute.setChecked(route_on)
        self.btnDaemon.setChecked(daemon_enabled)
        self.btnSink.setChecked(sink_on)
        for b in (self.btnRoute, self.btnDaemon, self.btnSink):
            b.blockSignals(False)
        dstate = ("enabled" if daemon_enabled else
                  ("installed (disabled)" if daemon_installed
                   else "not installed"))
        ms = latency_us // 1000
        self.lblDaemonInfo.setText(
            f"daemon: {dstate}  ·  latency target: "
            + (f"{ms} ms" if latency_us else "auto (server)"))
        for k, b in self.latBtns.items():
            b.blockSignals(True)
            b.setChecked(k == ms)
            b.blockSignals(False)
        self.lblLatInfo.setText(
            f"now: {ms} ms" if latency_us else
            "now: auto (server)")
        self.lblSink.setText(self._step_html(
            "Pure Player Virtual Sink",
            "float32 / 48 kHz" if sink_on else "–", sink_on))
        self.lblDsp.setText(self._step_html(
            "64-bit Float DSP (EQ)",
            "ACTIVE" if engine_on else "BYPASS", engine_on))
        self.lblDac.setText(self._step_html(
            "DAC Output", dac_text or "–"))
        self.lblDac.setToolTip(dac_text or "")

    def set_format(self, fmt: str, n_streams: int) -> None:
        sig = (str(fmt or ""), int(n_streams))
        if getattr(self, "_last_fmt_sig", None) == sig:
            return
        self._last_fmt_sig = sig
        self.lblInFormat.setText(fmt or "No Signal")
        self.lblStreamCount.setText(
            f"{n_streams} active stream" +
            ("s" if n_streams != 1 else ""))

    def set_levels(self, levels) -> None:
        lp, rp, lrms, rrms = levels
        self.level.set_levels(lp, rp, lrms, rrms)

    def set_buffer_ms(self, ms: int, lat_us: int) -> None:
        base = (f"now: {lat_us // 1000} ms" if lat_us
                else "now: auto (server)")
        self.lblLatInfo.setText(f"{base} · buffer: {ms} ms")

    def set_meter_active(self, on: bool) -> None:
        self.level.set_active(on)

    def rebuild_streams(self, rows: list[dict],
                       pure_id: str, our_pid: str) -> None:
        if self._mac_mode:
            return
        sig = (
            tuple((r.get("id"), r.get("app"), r.get("media"),
                   r.get("spec"), r.get("sink"), r.get("pid"))
                  for r in rows),
            str(pure_id), str(our_pid),
        )
        if getattr(self, "_last_streams_sig", None) == sig:
            return
        self._last_streams_sig = sig
        self.tree.clear()
        self.tree.setVisible(bool(rows))
        self.lblGuide.setVisible(not rows)
        self.btnRefresh.setVisible(not rows)
        for i, r in enumerate(rows):
            it = QTreeWidgetItem([
                r.get("app") or "unknown",
                r.get("media") or "-",
                r.get("spec") or "-",
                ("Pure Player" if r.get("sink") == pure_id
                 else f"sink #{r.get('sink', '?')}"),
                ""])
            base = S.BASE if i % 2 == 0 else S.PANEL
            for c in range(5):
                it.setBackground(c, QColor(base))
            if r.get("sink") == pure_id:
                it.setForeground(3, QColor(S.SUCCESS))
            self.tree.addTopLevelItem(it)
            btn = QPushButton("Direct" if r.get("pid") == our_pid
                              else ("↩ DAC" if r.get("sink")
                                    == pure_id else
                                    "Send to Pure Player"))
            btn.setObjectName("btnStreamMove")
            btn.setProperty("cls", "pill")
            btn.setEnabled(r.get("pid") != our_pid)
            to_pure = r.get("sink") != pure_id
            btn.clicked.connect(
                lambda _c, sid=r["id"], tp=to_pure:
                self.streamMoveRequested.emit(sid, tp))
            self.tree.setItemWidget(it, 4, btn)

    # -- scale ------------------------------------------------------
    def apply_spec(self, spec) -> None:
        self._f = spec.font
        self._bold = bool(getattr(spec, "bold_ui", False))
        self.level.apply_spec(spec)
        self.level.update()
        for a in (self.ar1, self.ar2, self.ar3):
            a.set_font(self._arrow_px())
        self.pathRow.setSpacing(max(8, int(self._f * 1.0)))
        self.cmbMacInput.setMinimumWidth(max(220, int(spec.font * 16)))
        self.tree.header().resizeSection(4, int(spec.font * 16))
