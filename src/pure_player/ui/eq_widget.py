"""64-bit EQ panel (v1.6.6 studio redesign).

Parametric: response curve with numbered draggable handles (drag =
freq/gain, wheel = Q, double-click = 0 dB) + six RME-inspired vertical
channel strips (Band 01..06 left-to-right, FREQ / GAIN / Q stacked
vertically inside each strip) with precision 270-degree metallic rotary
knobs whose LED arc tracks the pointer exactly (7:30->4:30, Shift-drag
fine-tune, wheel fine-tune, double-click reset, log Q scale).

Graphic: 10-band and 15-band bipolar vertical faders aligned to the
response curve's logarithmic frequency grid via GraphicFaderRack, with
recessed studio tracks, center-slit metallic fader caps, tight adjacent
dB ticks, and normalized 0.0 dB readouts.

All audio arithmetic stays in core.dsp_eq — untouched.
"""
from __future__ import annotations

import math

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pure_player.core.dsp_eq import (
    BAND_TYPES,
    GRAPHIC_10,
    GRAPHIC_15,
    BiquadBank,
    EQState,
    biquad,
    delete_preset,
    list_presets,
)
from pure_player.ui import styles as S
from pure_player.ui.inputs import ask_text

GAIN_MIN, GAIN_MAX = -15, 15
# round58 (user input spec): the parametric channels — curve drags,
# knobs AND the single integrated numeric box share 20 Hz..20 kHz,
# ±15 dB (identical to the Graphic fader scale) and Q 0.2..16.
# Preamp also uses a ±15 dB numeric entry beside the ordered bar.
PRE_MIN, PRE_MAX = -15.0, 15.0
FREQ_MIN, FREQ_MAX = 20.0, 20000.0
P_GAIN_MIN, P_GAIN_MAX = -15.0, 15.0
P_Q_MIN, P_Q_MAX = 0.2, 16.0
CURVE_DB = 18.0

TYPE_LABELS = {
    "peaking": "Peaking", "lowshelf": "Low Shelf",
    "highshelf": "High Shelf", "highpass": "High-pass",
    "lowpass": "Low-pass",
}


def _hz_label(hz: float) -> str:
    return f"{hz / 1000:g}k" if hz >= 1000 else f"{hz:g}"


def _fmt_gain_db(g: float) -> str:
    """Normalized graphic EQ readout: never emits '-0.0' or '+0.0'."""
    if abs(float(g)) < 0.05:
        return "0.0"
    return f"{float(g):+.1f}"


class _ResetLabel(QLabel):
    """Clickable/double-clickable value label (resets Graphic fader to 0)."""

    doubleClicked = Signal()

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        self.doubleClicked.emit()
        ev.accept()


class Knob(QWidget):
    """Precision studio rotary control (v1.6.6).

    - 270-degree travel from 7:30 (+225 deg in Qt coords) clockwise to
      4:30 (-45 deg), leaving the bottom 90 degrees open.
    - Unipolar (FREQ / Q): amber LED arc fills clockwise from 7:30
      exactly to the pointer tip.
    - Bipolar (GAIN): amber LED arc fills from 12:00 (0.0 dB) clockwise
      for boost (+) or counter-clockwise for cut (-) exactly to the
      pointer tip.
    - Vertical drag adjusts value; hold Shift for 5x fine precision;
      scroll wheel fine-tunes; double-click resets to default.
    """

    valueChanged = Signal(float)
    hoveredChanged = Signal(bool)
    draggingChanged = Signal(bool)

    ARC_START_DEG = 225.0   # 7:30 (bottom-left, minimum)
    ARC_SPAN_DEG = 270.0    # clockwise sweep to 4:30 (-45 deg, maximum)
    DRAG_PX = 140.0         # full travel vertical drag distance (px)
    FINE_FACTOR = 0.2       # Shift-drag precision multiplier

    def __init__(self, vmin, vmax, log=False, default=0.0,
                 bipolar=False, parent=None):
        super().__init__(parent)
        self.vmin, self.vmax = float(vmin), float(vmax)
        self.log = log
        self.bipolar = bipolar
        self.default = float(default)
        self._v = float(default)
        self._sync = False
        self._dimmed = False
        self._hovered = False
        self._dragging = False
        self._last_y = 0.0
        self.setMouseTracking(True)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

    # ----- value & state -----
    def value(self) -> float:
        return self._v

    def setValue(self, v: float) -> None:  # noqa: N802
        v = min(max(float(v), self.vmin), self.vmax)
        if v == self._v:
            return
        self._v = v
        self.update()
        if not self._sync:
            self.valueChanged.emit(v)

    def setValueSilent(self, v: float) -> None:  # noqa: N802
        self._sync = True
        self.setValue(v)
        self._sync = False

    def set_dimmed(self, dimmed: bool) -> None:
        dimmed = bool(dimmed)
        if dimmed != self._dimmed:
            self._dimmed = dimmed
            self.update()

    def is_dimmed(self) -> bool:
        return self._dimmed

    def _t(self) -> float:
        if self.log:
            lo, hi = math.log10(self.vmin), math.log10(self.vmax)
            return (math.log10(max(self._v, 1e-6)) - lo) / (hi - lo)
        return (self._v - self.vmin) / (self.vmax - self.vmin)

    def _from_t(self, t: float) -> float:
        t = min(max(t, 0.0), 1.0)
        if self.log:
            lo, hi = math.log10(self.vmin), math.log10(self.vmax)
            return 10.0 ** (lo + t * (hi - lo))
        return self.vmin + t * (self.vmax - self.vmin)

    def pointer_angle_deg(self) -> float:
        """Qt math angle (deg, 0=3 o'clock, +CCW) of the pointer."""
        return self.ARC_START_DEG - self.ARC_SPAN_DEG * self._t()

    def arc_angles_deg(self) -> tuple[float, float]:
        """Return (start_deg, span_deg) of the active value arc in Qt
        drawArc degree convention (negative span = clockwise)."""
        t = self._t()
        if self.bipolar:
            return (90.0, -self.ARC_SPAN_DEG * (t - 0.5))
        return (self.ARC_START_DEG, -self.ARC_SPAN_DEG * t)

    # ----- interaction -----
    def enterEvent(self, ev) -> None:  # noqa: N802
        self._hovered = True
        self.hoveredChanged.emit(True)
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev) -> None:  # noqa: N802
        self._hovered = False
        if not self._dragging:
            self.hoveredChanged.emit(False)
        self.update()
        super().leaveEvent(ev)

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if not self.isEnabled():
            return
        if ev.button() == Qt.MouseButton.LeftButton:
            self._last_y = float(ev.position().y())
            self._dragging = True
            self.draggingChanged.emit(True)
            self.update()
            ev.accept()

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        if not self._dragging or not self.isEnabled():
            return
        y = float(ev.position().y())
        dy = self._last_y - y
        self._last_y = y
        if dy == 0.0:
            return
        fine = bool(ev.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        scale = self.FINE_FACTOR if fine else 1.0
        dt = (dy * scale) / self.DRAG_PX
        self.setValue(self._from_t(self._t() + dt))
        ev.accept()

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        if self._dragging:
            self._dragging = False
            self.draggingChanged.emit(False)
            if not self._hovered:
                self.hoveredChanged.emit(False)
            self.update()
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:  # noqa: N802
        if not self.isEnabled():
            return
        step = ev.angleDelta().y() / 120.0
        fine = bool(ev.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        scale = self.FINE_FACTOR if fine else 1.0
        dt = step * (0.012 * scale)
        self.setValue(self._from_t(self._t() + dt))
        ev.accept()

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        if not self.isEnabled():
            return
        self.setValue(self.default)
        ev.accept()

    # ----- paint -----
    def sizeHint(self) -> QSize:  # noqa: N802
        d = self.width() or 56
        return QSize(d, d)

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        size = float(min(self.width(), self.height()))
        if size < 12.0:
            p.end()
            return

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        dimmed = self._dimmed or (not self.isEnabled())
        lit = (self._hovered or self._dragging) and not dimmed

        # Radial geometry (all float for crisp sub-pixel alignment)
        r_outer = size / 2.0 - 1.2
        tick_len = max(2.2, size * 0.048)
        arc_w = max(2.8, size * 0.056)
        r_arc = r_outer - tick_len - arc_w * 0.5 - 1.2
        r_body = r_arc - arc_w * 0.5 - max(2.6, size * 0.052)
        if r_body < 4.0:
            p.end()
            return

        # 1. Outer precision scale ticks (11 marks across 270 deg)
        n_ticks = 10
        for idx in range(n_ticks + 1):
            ang_deg = self.ARC_START_DEG - self.ARC_SPAN_DEG * (idx / n_ticks)
            rad = math.radians(ang_deg)
            is_center = (idx == n_ticks // 2)
            is_end = (idx in (0, n_ticks))
            if self.bipolar and is_center:
                # Crisp white 0.0 dB reference tick at 12 o'clock
                c_tick = QColor("#687082" if dimmed else "#ECEEF2")
                w_tick = max(1.6, size * 0.032)
                r0 = r_outer - tick_len * 1.15
                r1 = r_outer + 0.4
            else:
                c_tick = QColor("#303643" if dimmed else (
                    "#626B7E" if (is_end or is_center) else "#414858"))
                w_tick = max(1.0, size * 0.018)
                r0 = r_outer - (tick_len * (1.0 if (is_end or is_center)
                                            else 0.65))
                r1 = r_outer
            p.setPen(QPen(c_tick, w_tick, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap))
            p.drawLine(
                QPointF(cx + math.cos(rad) * r0, cy - math.sin(rad) * r0),
                QPointF(cx + math.cos(rad) * r1, cy - math.sin(rad) * r1),
            )

        # 2. Recessed 270-degree LED ring track (bottom 90 deg open)
        ring = QRectF(cx - r_arc, cy - r_arc, r_arc * 2.0, r_arc * 2.0)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor("#111318"), arc_w + 1.6,
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(ring, int(round(self.ARC_START_DEG * 16)),
                  -int(round(self.ARC_SPAN_DEG * 16)))
        p.setPen(QPen(QColor("#282D38" if dimmed else "#323846"), arc_w,
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(ring, int(round(self.ARC_START_DEG * 16)),
                  -int(round(self.ARC_SPAN_DEG * 16)))

        # 3. Value LED arc — strictly aligned with the pointer tip
        start_deg, span_deg = self.arc_angles_deg()
        accent = (QColor("#5C6475") if dimmed
                  else (QColor("#E7B96E") if lit else QColor(S.ACCENT)))
        if abs(span_deg) >= 0.4:
            if not dimmed:
                glow = QColor(accent)
                glow.setAlpha(60 if lit else 40)
                p.setPen(QPen(glow, arc_w + 3.0,
                              Qt.PenStyle.SolidLine,
                              Qt.PenCapStyle.RoundCap))
                p.drawArc(ring, int(round(start_deg * 16)),
                          int(round(span_deg * 16)))
            p.setPen(QPen(accent, arc_w, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap))
            p.drawArc(ring, int(round(start_deg * 16)),
                      int(round(span_deg * 16)))
        elif not self.bipolar and not dimmed:
            # Tiny origin dot at 7:30 when value is at minimum
            rad0 = math.radians(self.ARC_START_DEG)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(accent)
            dr = arc_w * 0.48
            p.drawEllipse(QPointF(cx + math.cos(rad0) * r_arc,
                                  cy - math.sin(rad0) * r_arc), dr, dr)

        # 4. Machined aluminum knob body (shadow + beveled disc + top cap)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 115))
        p.drawEllipse(QPointF(cx, cy + 1.4), r_body + 0.6, r_body + 0.6)

        body_grad = QLinearGradient(cx, cy - r_body, cx, cy + r_body)
        if dimmed:
            body_grad.setColorAt(0.0, QColor("#282C36"))
            body_grad.setColorAt(0.55, QColor("#1E222A"))
            body_grad.setColorAt(1.0, QColor("#161920"))
        else:
            body_grad.setColorAt(0.0, QColor("#3D4454" if lit else "#353C4A"))
            body_grad.setColorAt(0.50, QColor("#262B35"))
            body_grad.setColorAt(1.0, QColor("#181B22"))
        rim_col = (QColor("#2F3542") if dimmed
                   else (QColor(S.ACCENT) if lit else QColor("#4A5264")))
        p.setBrush(body_grad)
        p.setPen(QPen(rim_col, 1.2 if lit else 1.0))
        p.drawEllipse(QPointF(cx, cy), r_body, r_body)

        # Recessed machined top cap with subtle radial sheen
        r_cap = r_body * 0.78
        cap_grad = QRadialGradient(cx, cy - r_cap * 0.35, r_cap * 1.35)
        if dimmed:
            cap_grad.setColorAt(0.0, QColor("#242831"))
            cap_grad.setColorAt(1.0, QColor("#191C23"))
        else:
            cap_grad.setColorAt(0.0, QColor("#313744" if lit else "#2C313D"))
            cap_grad.setColorAt(1.0, QColor("#1D212A"))
        p.setBrush(cap_grad)
        p.setPen(QPen(QColor(255, 255, 255, 16 if dimmed else 26), 0.8))
        p.drawEllipse(QPointF(cx, cy), r_cap, r_cap)

        # 5. High-contrast studio pointer aligned exactly with arc tip
        ang = math.radians(self.pointer_angle_deg())
        ca, sa = math.cos(ang), math.sin(ang)
        r0 = r_body * 0.24
        r1 = r_body - 1.8
        p0 = QPointF(cx + ca * r0, cy - sa * r0)
        p1 = QPointF(cx + ca * r1, cy - sa * r1)
        pw = max(2.6, size * 0.052)

        # Subtle pointer groove shadow for contrast
        p.setPen(QPen(QColor(0, 0, 0, 140), pw + 1.2,
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(p0, p1)

        ptr_col = (QColor("#788094") if dimmed
                   else (QColor("#F3C97D") if lit else QColor("#E6B86A")))
        p.setPen(QPen(ptr_col, pw, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap))
        p.drawLine(p0, p1)

        # Bright tip highlight for instant readability from a distance
        if not dimmed:
            r_tip = r1 - pw * 0.15
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#FFF4DC"))
            tr = max(1.1, pw * 0.32)
            p.drawEllipse(QPointF(cx + ca * r_tip, cy - sa * r_tip), tr, tr)

        p.end()


class BipolarFader(QWidget):
    """Hand-painted studio bipolar slider (v1.6.6 refined):
    recessed track, 0 dB center line, amber fill from center to cap,
    machined metallic fader cap with center slit, and adjacent ticks.
    Wheel = fine (0.1 dB), Shift+drag = fine precision, double-click = 0 dB.
    Used for Graphic EQ bands (10/15-band, vertical) and Preamp (horizontal)."""

    valueChangedReal = Signal(float)

    def __init__(self, vmin, vmax,
                 orientation=Qt.Orientation.Vertical, parent=None):
        super().__init__(parent)
        self.vmin, self.vmax = float(vmin), float(vmax)
        self.horiz = orientation == Qt.Orientation.Horizontal
        self._v = 0.0
        self.ticks = None
        self._sync = False
        self._hovered = False
        self._dragging = False
        self._last_pos = 0.0
        self.setMouseTracking(True)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

    def value(self) -> float:
        return self._v

    def setValue(self, v: float) -> None:  # noqa: N802
        v = min(max(float(v), self.vmin), self.vmax)
        if abs(v) < 1e-9:
            v = 0.0
        if v == self._v:
            return
        self._v = v
        self.update()
        if not self._sync:
            self.valueChangedReal.emit(v)

    gain = value

    def setValueSilent(self, v: float) -> None:  # noqa: N802
        self._sync = True
        self.setValue(v)
        self._sync = False

    def set_gain(self, g: float) -> None:
        self.setValue(g)

    def _pad(self) -> float:
        return 7.0 if self.horiz else 9.0

    def _from_pos(self, pos) -> float:
        pad = self._pad()
        if self.horiz:
            span = max(1.0, self.width() - 2.0 * pad)
            t = (pos.x() - pad) / span
        else:
            span = max(1.0, self.height() - 2.0 * pad)
            t = 1.0 - (pos.y() - pad) / span
        t = min(max(t, 0.0), 1.0)
        return self.vmin + t * (self.vmax - self.vmin)

    def _pos_of(self, v: float) -> float:
        pad = self._pad()
        t = (v - self.vmin) / (self.vmax - self.vmin)
        if self.horiz:
            return pad + t * max(1.0, self.width() - 2.0 * pad)
        return pad + (1.0 - t) * max(1.0, self.height() - 2.0 * pad)

    def enterEvent(self, ev) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(ev)

    def leaveEvent(self, ev) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(ev)

    def mousePressEvent(self, ev) -> None:  # noqa: N802
        if ev.button() == Qt.MouseButton.LeftButton:
            self._dragging = True
            self._last_pos = (float(ev.position().x()) if self.horiz
                              else float(ev.position().y()))
            if not (ev.modifiers() & Qt.KeyboardModifier.ShiftModifier):
                self.setValue(self._from_pos(ev.position()))
            self.update()
            ev.accept()

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        if not self._dragging:
            return
        cur = (float(ev.position().x()) if self.horiz
               else float(ev.position().y()))
        if ev.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            delta = (cur - self._last_pos) if self.horiz else (
                self._last_pos - cur)
            span = max(1.0, (self.width() if self.horiz else self.height())
                       - 2.0 * self._pad())
            dv = (delta / span) * (self.vmax - self.vmin) * 0.2
            self.setValue(self._v + dv)
        else:
            self.setValue(self._from_pos(ev.position()))
        self._last_pos = cur
        ev.accept()

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        if self._dragging:
            self._dragging = False
            self.update()
        super().mouseReleaseEvent(ev)

    def wheelEvent(self, ev) -> None:  # noqa: N802
        step = ev.angleDelta().y() / 120.0 * 0.1
        self.setValue(self._v + step)
        ev.accept()

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        self.setValue(0.0)
        ev.accept()

    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        f = self.font().pixelSize()
        f = f if f > 0 else 11
        w, h = self.width(), self.height()
        lit = self._hovered or self._dragging
        nonzero = abs(self._v) >= 0.05

        if self.horiz:
            pad = self._pad()
            c = (h - 12) / 2.0
            track = QRectF(pad, c - 2.2, max(1.0, w - 2.0 * pad), 4.4)
            p.setPen(QPen(QColor("#2B303C"), 1.0))
            p.setBrush(QColor("#13151B"))
            p.drawRoundedRect(track, 2.2, 2.2)

            zero = self._pos_of(0.0)
            p.setPen(QPen(QColor("#596275"), 1.2))
            p.drawLine(QPointF(zero, c - 7.0), QPointF(zero, c + 7.0))

            v = self._pos_of(self._v)
            if abs(v - zero) >= 1.0:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor("#E5B76E" if lit else S.ACCENT))
                p.drawRoundedRect(
                    QRectF(min(zero, v), c - 1.6, abs(v - zero), 3.2),
                    1.6, 1.6)

            # Studio fader cap (horizontal)
            cap = QRectF(v - 4.5, c - 7.0, 9.0, 14.0)
            cg = QLinearGradient(cap.left(), cap.top(),
                                 cap.left(), cap.bottom())
            cg.setColorAt(0.0, QColor("#4A5263"))
            cg.setColorAt(0.5, QColor("#2D3340"))
            cg.setColorAt(1.0, QColor("#1E222B"))
            p.setBrush(cg)
            p.setPen(QPen(QColor(S.ACCENT if lit else "#596276"), 1.0))
            p.drawRoundedRect(cap, 2.5, 2.5)
            p.setPen(QPen(QColor(S.ACCENT if nonzero else "#ECEEF2"), 1.4))
            p.drawLine(QPointF(v, c - 4.5), QPointF(v, c + 4.5))

            if self.ticks:
                tf = QFont(S.mono_family())
                tf.setPixelSize(max(9, f - 3))
                S.apply_ui_weight(tf, bool(getattr(self, "_bold", False)))
                p.setFont(tf)
                p.setPen(QPen(QColor(S.TEXT_MED), 1))
                for tv in self.ticks:
                    x = int(round(self._pos_of(tv)))
                    p.drawLine(x, h - 13, x, h - 10)
                    lbl = f"{tv:+g}" if tv else "0"
                    if tv == self.vmin:
                        p.drawText(0, h - 11, 28, 11,
                                   int(Qt.AlignmentFlag.AlignLeft
                                       | Qt.AlignmentFlag.AlignVCenter),
                                   lbl)
                    elif tv == self.vmax:
                        p.drawText(max(0, w - 28), h - 11, 28, 11,
                                   int(Qt.AlignmentFlag.AlignRight
                                       | Qt.AlignmentFlag.AlignVCenter),
                                   lbl)
                    else:
                        tx = max(0, min(w - 28, x - 14))
                        p.drawText(tx, h - 11, 28, 11,
                                   int(Qt.AlignmentFlag.AlignHCenter
                                       | Qt.AlignmentFlag.AlignVCenter),
                                   lbl)
        else:
            pad = self._pad()
            cx = w / 2.0
            cap_w = max(13.0, min(18.0, w * 0.25))
            cap_h = max(10.0, min(14.0, f * 0.95))

            # Recessed vertical slot
            track = QRectF(cx - 2.5, pad, 5.0, max(1.0, h - 2.0 * pad))
            p.setPen(QPen(QColor("#2C3240"), 1.0))
            p.setBrush(QColor("#111318"))
            p.drawRoundedRect(track, 2.5, 2.5)

            # 0 dB center crosshair line
            z = self._pos_of(0.0)
            line_half = min(cx - 2.0, cap_w * 0.72)
            p.setPen(QPen(QColor("#4F576A"), 1.2))
            p.drawLine(QPointF(cx - line_half, z), QPointF(cx + line_half, z))

            # Active amber fill from 0 dB to handle
            hnd = self._pos_of(self._v)
            if abs(hnd - z) >= 1.0:
                col = QColor("#E7B96E" if lit else S.ACCENT)
                glow = QColor(col)
                glow.setAlpha(44)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(glow)
                p.drawRoundedRect(
                    QRectF(cx - 3.5, min(z, hnd), 7.0, abs(hnd - z)),
                    2.0, 2.0)
                p.setBrush(col)
                p.drawRoundedRect(
                    QRectF(cx - 1.8, min(z, hnd), 3.6, abs(hnd - z)),
                    1.8, 1.8)

            # Adjacent dB scale ticks hugging the slider axis (10 & 15 band)
            if self.ticks:
                tick_px = max(10, int(round(max(8, f - 3) * 1.2)))
                tf = QFont(S.mono_family())
                tf.setPixelSize(tick_px)
                S.apply_ui_weight(tf, bool(getattr(self, "_bold", False)))
                p.setFont(tf)
                tick_x0 = cx + cap_w * 0.5 + 1.5
                tick_x1 = tick_x0 + 2.5
                lbl_x = int(round(tick_x1 + 1.5))
                lbl_w = max(0, w - lbl_x)
                box_h = max(14, tick_px + 3)
                for tv in self.ticks:
                    y = self._pos_of(tv)
                    is_zero = (tv == 0)
                    p.setPen(QPen(QColor("#6E778B" if is_zero else "#4A5264"),
                                  1.0))
                    if tick_x1 < w - 1:
                        p.drawLine(QPointF(tick_x0, y), QPointF(tick_x1, y))
                    if lbl_w >= 11:
                        lbl = f"{tv:+g}" if tv else "0"
                        p.setPen(QPen(QColor(S.TEXT_MED), 1))
                        ty = int(max(0.0, min(h - box_h, y - box_h / 2.0)))
                        p.drawText(lbl_x, ty, lbl_w, box_h,
                                   int(Qt.AlignmentFlag.AlignLeft
                                       | Qt.AlignmentFlag.AlignVCenter),
                                   lbl)

            # Studio console metallic fader cap with center indicator slit
            cap = QRectF(cx - cap_w / 2.0, hnd - cap_h / 2.0, cap_w, cap_h)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(0, 0, 0, 110))
            p.drawRoundedRect(cap.translated(0.0, 1.3), 3.0, 3.0)

            cg = QLinearGradient(cap.left(), cap.top(),
                                 cap.left(), cap.bottom())
            cg.setColorAt(0.0, QColor("#4D5566" if lit else "#434B5B"))
            cg.setColorAt(0.45, QColor("#2D3340"))
            cg.setColorAt(0.55, QColor("#252A35"))
            cg.setColorAt(1.0, QColor("#1B1F28"))
            p.setBrush(cg)
            p.setPen(QPen(QColor(S.ACCENT if lit else "#596276"),
                          1.1 if lit else 1.0))
            p.drawRoundedRect(cap, 3.0, 3.0)

            # Center crisp horizontal indicator line
            slit_col = QColor("#F3C97D" if nonzero else "#ECEEF2")
            p.setPen(QPen(slit_col, 1.6, Qt.PenStyle.SolidLine,
                          Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(cap.left() + 3.0, hnd),
                       QPointF(cap.right() - 3.0, hnd))

        p.end()


class GraphicFaderRack(QWidget):
    """Positions 10-band or 15-band Graphic EQ fader columns cleanly across
    the full width while locking 31.5 Hz..16 kHz to ResponseCurve's exact
    logarithmic frequency axis (no left-clumping when 10-band is active)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._slots: list[QWidget] = []
        self._n = 10
        self._rate = 44100
        self._spec = S.spec_for(100)
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Expanding)

    def set_slots(self, slots: list[QWidget]) -> None:
        self._slots = list(slots)
        for s in self._slots:
            s.setParent(self)
        self._relayout()

    def set_params(self, n: int, rate: int, spec) -> None:
        self._n = 10 if int(n) == 10 else 15
        self._rate = max(8000, int(rate))
        self._spec = spec
        self.updateGeometry()
        self._relayout()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        fct = min(1.35, getattr(self._spec, "factor", 1.0))
        min_w = max(520, int(round(640 * fct)))
        min_h = max(140, int(round(self._spec.font * 9)))
        return QSize(min_w, min_h)

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.minimumSizeHint()

    def _x_of_freq(self, freq: float, width: float) -> float:
        fmax = min(20000.0, self._rate / 2.2)
        lo = math.log10(20.0)
        span = math.log10(max(fmax, 25.0)) - lo
        return (math.log10(max(freq, 20.0)) - lo) / span * width

    def _relayout(self) -> None:
        if not self._slots:
            return
        w = max(1, self.width())
        h = max(1, self.height())
        n = min(self._n, len(self._slots))
        fct = getattr(self._spec, "factor", 1.0)
        for idx, slot in enumerate(self._slots):
            slot.setVisible(idx < n)
        if n <= 0:
            return
        # Symmetrical full-width even distribution across all active bands:
        # eliminates left-side gap in both 10-band and 15-band modes while
        # keeping 10-band centers within ~1.6% of ResponseCurve's log grid
        # and giving 15-band full room for 1.2x dB tick labels.
        cell_w = float(w) / n
        max_slot = int(round((112 if n == 10 else 88) * fct))
        slot_w = max(34, min(max_slot, int(math.floor(cell_w))))
        half = slot_w / 2.0
        for idx in range(n):
            cx = cell_w * (idx + 0.5)
            x = int(round(cx - half))
            x = max(0, min(w - slot_w, x))
            self._slots[idx].setGeometry(x, 0, slot_w, h)

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._relayout()

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._relayout()


class ResponseCurve(QWidget):
    """Composite curve + numbered handles: drag = freq / gain,
    wheel = Q, double-click = 0 dB on that band. Supports linked
    band-highlight glow when hovering/dragging any strip knob."""

    def __init__(self, state: EQState, bank: BiquadBank, spec,
                 on_edit=None):
        super().__init__()
        self.state = state
        self.bank = bank
        self.spec = spec
        self.on_edit = on_edit
        self.rate = 44100
        self.setMinimumHeight(140)
        self._drag = -1
        self._active_band = -1
        self._hover_handle = -1
        self.setMouseTracking(True)

    def set_rate(self, rate: int) -> None:
        self.rate = max(8000, rate)
        self.update()

    def set_active_band(self, idx: int) -> None:
        idx = int(idx)
        if idx != self._active_band:
            self._active_band = idx
            self.update()

    # geometry helpers
    def _fmax(self) -> float:
        return min(20000.0, self.rate / 2.2)

    def _x_of(self, gx: float) -> float:
        w = self.width()
        fmax = self._fmax()
        span = math.log10(fmax) - math.log10(20)
        return (math.log10(max(gx, 20)) - math.log10(20)) \
            / span * w

    def _freq_of(self, x: float) -> float:
        fmax = self._fmax()
        span = math.log10(fmax) - math.log10(20)
        t = x / max(1, self.width())
        return 10.0 ** (math.log10(20) + t * span)

    def _y_of(self, v: float) -> float:
        return self.height() * (1.0 - (v + CURVE_DB)
                                / (2 * CURVE_DB))

    def _db_of(self, y: float) -> float:
        return (1.0 - y / max(1, self.height())) \
            * 2 * CURVE_DB - CURVE_DB

    def _r(self) -> float:
        return max(8.0, self.spec.font * 0.95)

    def handle_at(self, pos) -> int:
        if self.state.mode != "parametric":
            return -1
        for i, b in enumerate(self.state.bands):
            y = self._y_of(0.0 if b.kind in
                           ("highpass", "lowpass") else b.gain_db)
            dx = pos.x() - self._x_of(b.freq)
            dy = pos.y() - y
            if dx * dx + dy * dy <= (self._r() + 5) ** 2:
                return i
        return -1

    # ----- interaction -----
    def mousePressEvent(self, ev) -> None:  # noqa: N802
        i = self.handle_at(ev.position())
        if i >= 0:
            self._drag = i
            self.update()
            ev.accept()

    def mouseMoveEvent(self, ev) -> None:  # noqa: N802
        if self._drag < 0:
            h = self.handle_at(ev.position())
            if h != self._hover_handle:
                self._hover_handle = h
                self.setCursor(
                    QCursor(Qt.CursorShape.PointingHandCursor) if h >= 0
                    else QCursor(Qt.CursorShape.ArrowCursor))
                self.update()
            return
        b = self.state.bands[self._drag]
        b.freq = min(max(self._freq_of(ev.position().x()),
                         FREQ_MIN), FREQ_MAX)
        if b.kind not in ("highpass", "lowpass"):
            b.gain_db = round(min(max(self._db_of(
                ev.position().y()), P_GAIN_MIN), P_GAIN_MAX), 1)
        self._edited()

    def mouseReleaseEvent(self, ev) -> None:  # noqa: N802
        self._drag = -1
        self.update()

    def leaveEvent(self, ev) -> None:  # noqa: N802
        if self._hover_handle != -1:
            self._hover_handle = -1
            self.update()
        super().leaveEvent(ev)

    def wheelEvent(self, ev) -> None:  # noqa: N802
        i = self.handle_at(ev.position())
        if i < 0:
            return
        b = self.state.bands[i]
        b.q = min(max(b.q - ev.angleDelta().y() / 120.0 * 0.1,
                      P_Q_MIN), P_Q_MAX)
        self._edited()
        ev.accept()

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        i = self.handle_at(ev.position())
        if i < 0:
            return
        self.state.bands[i].gain_db = 0.0
        self._edited()

    def _edited(self) -> None:
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.update()
        if self.on_edit is not None:
            self.on_edit(self._drag if self._drag >= 0
                        else -1)

    def _single_band_db(self, band, fr: np.ndarray) -> np.ndarray:
        g = 0.0 if band.kind in ("highpass", "lowpass") else band.gain_db
        b0, b1, b2, a1, a2 = biquad(band.kind, band.freq, g, band.q,
                                    float(self.rate))
        z = np.exp(-2j * np.pi * fr / float(self.rate))
        z2 = z * z
        num = b0 + b1 * z + b2 * z2
        den = 1.0 + a1 * z + a2 * z2
        with np.errstate(divide="ignore"):
            return 20.0 * np.log10(np.abs(num / den) + 1e-30)

    # ----- paint -----
    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, hgt = self.width(), self.height()
        p.fillRect(0, 0, w, hgt, QColor(S.SURFACE))
        p.setPen(QPen(QColor(S.BORDER)))
        f = self.spec.font
        fmax = self._fmax()
        ticks = [50, 100, 200, 500, 1000, 2000, 5000, 10000,
                 20000]
        fr = np.logspace(math.log10(20), math.log10(fmax), 400)
        db = self.bank.response_db(fr, self.rate) \
            if self.bank.active else np.zeros_like(fr)
        for gy in (-12, -6, 0, 6, 12):
            yy = self._y_of(gy)
            p.drawLine(0, int(yy), w, int(yy))
        for gx in ticks:
            if gx < fmax:
                x = int(self._x_of(gx))
                p.drawLine(x, 0, x, hgt)
        p.setPen(QPen(QColor(S.TEXT_DIM), 1))
        ax_f = QFont(S.mono_family())
        ax_f.setPixelSize(max(9, f - 3))
        bold = bool(getattr(self.spec, "bold_ui", False))
        S.apply_ui_weight(ax_f, bold)
        p.setFont(ax_f)
        for gx in ticks:
            if gx < fmax:
                lbl = (f"{gx / 1000:g}k" if gx >= 1000
                       else f"{gx:g}")
                p.drawText(int(self._x_of(gx)) + 2, hgt - 3, lbl)
        for gy, lbl in ((-12, "-12"), (-6, "-6"), (0, "0dB"),
                        (6, "+6"), (12, "+12")):
            p.drawText(3, int(self._y_of(gy)) - 3, lbl)
        xs = np.array([self._x_of(g) for g in fr])

        # Highlighted band individual shaded curve (when hovering/dragging)
        hi_idx = (self._drag if self._drag >= 0
                  else (self._hover_handle if self._hover_handle >= 0
                        else self._active_band))
        if (self.state.mode == "parametric"
                and 0 <= hi_idx < len(self.state.bands)):
            hb = self.state.bands[hi_idx]
            if hb.enabled and hb.kind in BAND_TYPES:
                bdb = self._single_band_db(hb, fr)
                y0 = self._y_of(0.0)
                fill_path = QPainterPath()
                fill_path.moveTo(float(xs[0]), y0)
                for xi, vi in zip(xs, bdb, strict=True):
                    yv = min(max(self._y_of(float(vi)), -1000.0),
                             hgt + 1000.0)
                    fill_path.lineTo(float(xi), yv)
                fill_path.lineTo(float(xs[-1]), y0)
                fill_path.closeSubpath()
                fill_c = QColor(S.ACCENT)
                fill_c.setAlpha(38 if self.bank.active else 20)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(fill_c)
                p.drawPath(fill_path)

        path = QPainterPath()
        first = True
        for xi, vi in zip(xs, db, strict=True):
            yv = min(max(self._y_of(float(vi)), -1000),
                     hgt + 1000)
            if first:
                path.moveTo(float(xi), yv)
                first = False
            else:
                path.lineTo(float(xi), yv)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(S.ACCENT), max(2, f // 7)))
        p.drawPath(path)
        p.setPen(QPen(QColor(S.TEXT_DIM), 1, Qt.PenStyle.DotLine))
        p.drawLine(0, int(self._y_of(0)), w, int(self._y_of(0)))

        # Numbered handles
        if self.state.mode == "parametric":
            r = self._r()
            for i, b in enumerate(self.state.bands):
                x = self._x_of(b.freq)
                y = self._y_of(0.0 if b.kind in
                               ("highpass", "lowpass")
                               else b.gain_db)
                on = b.enabled and self.bank.active
                is_hi = (i == hi_idx)
                if is_hi:
                    halo = QColor(S.ACCENT if b.enabled else S.TEXT_DIM)
                    halo.setAlpha(75)
                    p.setBrush(halo)
                    p.setPen(QPen(QColor(S.ACCENT if b.enabled
                                         else S.TEXT_DIM), 1.5))
                    hr = r + 4.5
                    p.drawEllipse(QPointF(x, y), hr, hr)
                p.setBrush(QColor(S.ACCENT if on else S.SURFACE))
                p.setPen(QPen(QColor(S.ACCENT if on
                                     else S.TEXT_DIM), 2))
                p.drawEllipse(QPointF(x, y), r, r)
                p.setPen(QColor(S.BASE if on else S.TEXT))
                fnt = QFont()
                fnt.setPixelSize(max(9, int(r)))
                S.apply_ui_weight(fnt, bold, emphasis=True)
                p.setFont(fnt)
                p.drawText(QRectF(x - r, y - r, r * 2, r * 2),
                           int(Qt.AlignmentFlag.AlignCenter),
                           str(i + 1))
        p.end()


class EqSpin(QDoubleSpinBox):
    """Numeric readout+input under a parametric knob. Same range as
    the knob; typing / arrow keys / wheel edit, Enter/focus-out commits
    immediately, Tab moves focus; a DOUBLE-CLICK resets to default."""

    def __init__(self, lo: float, hi: float, dec: int,
                 step: float, reset: float | None = None,
                 suffix: str = "", parent=None):
        super().__init__(parent)
        self.setButtonSymbols(
            QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.setRange(lo, hi)
        self.setDecimals(dec)
        self.setSingleStep(step)
        if suffix:
            self.setSuffix(suffix)
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.setProperty("cls", "eq")
        self._reset = reset

    def mouseDoubleClickEvent(self, ev) -> None:  # noqa: N802
        if self._reset is not None and self.isEnabled():
            self.setValue(self._reset)
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)


class PresetListDialog(QDialog):
    """Multi-preset Load dialog — dark list of every saved preset
    (display name / PEQ-GEQ / saved date-time, newest first), Delete
    removes one file, double-click loads directly."""

    def __init__(self, eq: EqWidget):
        super().__init__(eq)
        self.eq = eq
        self.chosen = ""
        self.setObjectName("eqPresetDialog")
        self.setWindowTitle("Load EQ Preset")
        spec = eq.spec
        f = spec.font
        self.resize(max(560, int(f * 44)), max(360, int(f * 28)))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        title = QLabel("MY EQ PRESETS")
        title.setProperty("cls", "accent")
        title.setStyleSheet(
            f"font-weight:700; font-size:{int(f * 1.15)}px;")
        lay.addWidget(title)
        self.tbl = QTableWidget(0, 3)
        self.tbl.setObjectName("eqPresetList")
        self.tbl.setHorizontalHeaderLabels(
            ["Preset", "Mode", "Saved"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection)
        hh = self.tbl.horizontalHeader()
        for c in range(3):
            hh.setSectionResizeMode(c,
                                   QHeaderView.ResizeMode.Stretch)
        self.tbl.itemDoubleClicked.connect(
            lambda *_a: self._accept_pick())
        lay.addWidget(self.tbl, 1)
        self.tbl.setStyleSheet(f"""
QTableWidget#eqPresetList {{ background: {S.BASE};
    gridline-color: {S.BORDER}; border: 1px solid {S.BORDER};
    color: {S.TEXT}; font-size: {f}px; }}
QTableWidget#eqPresetList::item {{ color: {S.TEXT};
    padding: {max(4, int(f * 0.35))}px; }}
QTableWidget#eqPresetList::item:hover {{
    background: {S.SURFACE}; }}
QTableWidget#eqPresetList::item:selected {{
    background: #2E281E; color: {S.ACCENT};
    font-weight: 700; }}
QHeaderView::section {{ background: {S.PANEL}; color: {S.TEXT_MED};
    border: none; padding: {max(3, int(f * 0.3))}px;
    font-size: {f + 1}px; font-weight: 700; }}
""")
        row = QHBoxLayout()
        self.btnDel = QPushButton("Delete")
        self.btnDel.setObjectName("btnPresetDelete")
        self.btnDel.setProperty("cls", "pill")
        self.btnDel.clicked.connect(self._delete_one)
        row.addWidget(self.btnDel)
        row.addStretch(1)
        btnClose = QPushButton("Close")
        btnClose.setObjectName("btnPresetClose")
        btnClose.setProperty("cls", "pill")
        btnClose.clicked.connect(self.reject)
        row.addWidget(btnClose)
        self.btnOk = QPushButton("Load Selected")
        self.btnOk.setObjectName("btnPresetLoad")
        self.btnOk.setProperty("cls", "pill")
        self.btnOk.clicked.connect(self._accept_pick)
        row.addWidget(self.btnOk)
        lay.addLayout(row)
        self.reload()

    def _rows(self):
        from pure_player.core import settings
        return list_presets(settings.config_dir())

    def reload(self) -> None:
        rows = self._rows()
        self._files = [r["file"] for r in rows]
        self.tbl.setRowCount(len(rows))
        for i, r in enumerate(rows):
            for c, text in enumerate((r["name"], r["kind"],
                                      r["saved_ts"])):
                it = QTableWidgetItem(text)
                self.tbl.setItem(i, c, it)

    def _current_row(self) -> int:
        items = self.tbl.selectedItems()
        return items[0].row() if items else -1

    def _accept_pick(self) -> None:
        r = self._current_row()
        if 0 <= r < len(self._files):
            self.chosen = self._files[r]
            self.accept()

    def _delete_one(self) -> None:
        r = self._current_row()
        if not (0 <= r < len(self._files)):
            return
        from pure_player.core import settings
        delete_preset(settings.config_dir(), self._files[r])
        self.reload()
        self.eq.noticeRequested.emit("Preset deleted.")


class EqWidget(QWidget):
    noticeRequested = Signal(str)

    def __init__(self, eq_state: EQState, parent=None):
        super().__init__(parent)
        self.setObjectName("eqWidget")
        self.state = eq_state
        self.bank = BiquadBank(eq_state)
        self.spec = S.spec_for(100)
        self.presets = {
            "Flat": None,
            "Vocal Lift": "vocal",
            "Warm Vinyl": "warm",
            "Bright Air": "air",
        }
        self._strip_cards: list[QFrame] = []
        self._fader_slots: list[QWidget] = []
        self._fader_vals: list[QLabel] = []
        self._fader_caps: list[QLabel] = []
        self._build()
        self._sync_from_state()

    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(6)
        self.btnParam = QPushButton("Parametric EQ")
        self.btnParam.setObjectName("btnEqParam")
        self.btnParam.setProperty("cls", "seg")
        self.btnParam.setCheckable(True)
        self.btnGraphic = QPushButton("Graphic EQ")
        self.btnGraphic.setObjectName("btnEqGraphic")
        self.btnGraphic.setProperty("cls", "seg")
        self.btnGraphic.setCheckable(True)
        self.btnParam.clicked.connect(lambda: self._set_mode(
            "parametric"))
        self.btnGraphic.clicked.connect(lambda: self._set_mode(
            "graphic"))
        top.addWidget(self.btnParam)
        top.addWidget(self.btnGraphic)
        self.n10 = QPushButton("10-band")
        self.n10.setObjectName("btnEq10")
        self.n15 = QPushButton("15-band")
        self.n15.setObjectName("btnEq15")
        for b in (self.n10, self.n15):
            b.setProperty("cls", "seg")
            b.setCheckable(True)
        self.n10.clicked.connect(lambda: self._set_n(10))
        self.n15.clicked.connect(lambda: self._set_n(15))
        top.addWidget(self.n10)
        top.addWidget(self.n15)
        self.btnOn = QPushButton("EQ ON")
        self.btnOn.setObjectName("btnEqOn")
        self.btnOn.setProperty("cls", "pill")
        self.btnOn.setCheckable(True)
        self.btnOn.clicked.connect(self._toggle_on)
        top.addWidget(self.btnOn)
        self.btnBypass = QPushButton("BYPASS")
        self.btnBypass.setObjectName("btnEqBypass")
        self.btnBypass.setProperty("cls", "pill")
        self.btnBypass.setCheckable(True)
        self.btnBypass.clicked.connect(self._toggle_bypass)
        top.addWidget(self.btnBypass)
        prelab = QLabel("Preamp")
        prelab.setProperty("cls", "dim")
        top.addWidget(prelab)
        self.preamp = BipolarFader(PRE_MIN, PRE_MAX,
                                   Qt.Orientation.Horizontal)
        self.preamp.setObjectName("eqPreamp")
        self.preamp.ticks = (PRE_MIN, 0, PRE_MAX)
        self.preamp.setFixedWidth(int(self.spec.font * 10))
        self.preamp.setFixedHeight(int(self.spec.font * 2.2))
        self.preamp.valueChangedReal.connect(self._set_preamp)
        top.addWidget(self.preamp)
        self.preampSpin = EqSpin(PRE_MIN, PRE_MAX, 1, 0.1,
                                 reset=0.0, suffix=" dB")
        self.preampSpin.setObjectName("eqPreampSpin")
        self.preampSpin.valueChanged.connect(self._set_preamp)
        top.addWidget(self.preampSpin)
        # v1.6.6: "Reset" avoids the duplicate "Flat | Flat" label beside
        # the preset dropdown while keeping objectName "btnEqFlat".
        self.btnFlat = QPushButton("Reset")
        self.btnFlat.setObjectName("btnEqFlat")
        self.btnFlat.setProperty("cls", "pill")
        self.btnFlat.setToolTip("Reset all bands and preamp to 0.0 dB")
        self.btnFlat.clicked.connect(self._flat)
        top.addWidget(self.btnFlat)
        self.presetBox = QComboBox()
        self.presetBox.setObjectName("eqPresets")
        self.presetBox.addItems(list(self.presets.keys()))
        self.presetBox.currentTextChanged.connect(self._apply_preset)
        top.addWidget(self.presetBox)
        self.btnSave = QPushButton("Save…")
        self.btnSave.setObjectName("eqSave")
        self.btnSave.clicked.connect(self._save_preset)
        top.addWidget(self.btnSave)
        self.btnLoad = QPushButton("Load…")
        self.btnLoad.setObjectName("eqLoad")
        self.btnLoad.clicked.connect(self._open_preset_dialog)
        top.addWidget(self.btnLoad)
        top.addStretch(1)
        lay.addLayout(top)
        self._top_lay = top

        self.curve = ResponseCurve(self.state, self.bank,
                                   self.spec, self._sync_band)
        self.curve.setObjectName("eqCurve")
        lay.addWidget(self.curve, 3)

        self.stack = QWidget()
        self.par = QWidget()
        self.parLay = QGridLayout(self.par)
        self.parLay.setContentsMargins(0, 4, 0, 0)
        self.parLay.setSpacing(6)
        # v1.6.6: RME-inspired 6 vertical channel strips left-to-right (01..06)
        for c in range(6):
            self.parLay.setColumnStretch(c, 1)
        self.parLay.setRowStretch(0, 1)
        self.band_rows = []
        self._band_ctrl = {}   # (band, key) -> (knob, EqSpin)
        self.stackLay = QVBoxLayout(self.stack)
        self.stackLay.setContentsMargins(0, 0, 0, 0)
        self.stackLay.addWidget(self.par)
        self.gr = GraphicFaderRack()
        self.gr.setObjectName("eqGraphicRack")
        self.stackLay.addWidget(self.gr)
        self.gr.hide()
        lay.addWidget(self.stack, 6)
        self._build_param_strips()
        self._build_faders()
        self._lock_graphic_min_width()

    def _lock_graphic_min_width(self) -> None:
        """Keep the EQ panel's minimum width stable across Parametric <->
        Graphic toggles so the CURRENT QUEUE centerline never shifts."""
        was_n10 = self.n10.isVisibleTo(self)
        was_n15 = self.n15.isVisibleTo(self)
        was_par = self.par.isVisibleTo(self)
        was_gr = self.gr.isVisibleTo(self)
        self.setMinimumWidth(0)
        self.n10.setVisible(True)
        self.n15.setVisible(True)
        self.par.setVisible(False)
        self.gr.setVisible(True)
        self.layout().activate()
        gr_min = self.minimumSizeHint().width()
        self.n10.setVisible(was_n10)
        self.n15.setVisible(was_n15)
        self.par.setVisible(was_par)
        self.gr.setVisible(was_gr)
        self.layout().activate()
        if gr_min > 0:
            self.setMinimumWidth(gr_min)

    # ---------- parametric vertical channel strips (v1.6.6) ----------
    def _knob_px(self) -> int:
        # Target knob diameter by scale, dynamically clamped to available
        # vertical height in _fit_param_knobs() so 150%/200% scales never
        # crowd or overlap even on 1080p viewports.
        want = int(round(max(58, min(80, 64 * self.spec.factor))))
        avail_h = max(self.par.height(), self.stack.height())
        if avail_h > 120:
            _sw, sh = self._spin_geo()
            f = self.spec.font
            head_h = max(62, int(round(f * 4.8)))
            per_slot = (avail_h - head_h - 32) / 3.0
            max_k = int(per_slot - sh - (f + 8))
            want = max(36, min(want, max_k))
        return want

    def _spin_geo(self) -> tuple[int, int]:
        """Tappable numeric boxes under each knob — scaled with UI scale."""
        fct = self.spec.factor
        return (int(round(max(72, min(144, 78 * fct)))),
                int(round(max(24, min(32, 25 * min(fct, 1.35))))))

    def _fit_param_knobs(self) -> None:
        if not self.band_rows:
            return
        ksz = self._knob_px()
        for _chk, _typ, freq, gain, q in self.band_rows:
            for k in (freq, gain, q):
                if k.width() != ksz or k.height() != ksz:
                    k.setFixedSize(ksz, ksz)

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._fit_param_knobs()

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._fit_param_knobs()

    def _on_knob_highlight(self, band_i: int, active: bool) -> None:
        if active:
            self.curve.set_active_band(band_i)
        elif self.curve._active_band == band_i:
            self.curve.set_active_band(-1)

    def _build_param_strips(self) -> None:
        ksz = self._knob_px()
        sw, sh = self._spin_geo()
        for i in range(6):
            card = QFrame()
            card.setObjectName(f"eqStrip_{i}")
            card.setProperty("cls", "card")
            v = QVBoxLayout(card)
            v.setContentsMargins(8, 7, 8, 8)
            v.setSpacing(5)

            # Row 1: band badge (01..06) + ON toggle pill
            head = QHBoxLayout()
            head.setSpacing(6)
            num = QLabel(f"0{i + 1}")
            num.setObjectName(f"eqStripNum_{i}")
            num.setAlignment(Qt.AlignmentFlag.AlignCenter)
            num.setProperty("cls", "accent")
            head.addWidget(num)
            head.addStretch(1)
            chk = QPushButton("ON")
            chk.setObjectName(f"eqBandEn_{i}")
            chk.setProperty("cls", "pill")
            chk.setCheckable(True)
            chk.setChecked(True)
            head.addWidget(chk)
            v.addLayout(head)

            # Row 2: full-width filter type combo (never clips labels)
            typ = QComboBox()
            typ.setObjectName(f"eqBandType_{i}")
            for kind in BAND_TYPES:
                typ.addItem(TYPE_LABELS[kind], kind)
            typ.setCurrentIndex(0)
            v.addWidget(typ)

            # Divider between header and vertical parameter stack
            sep = QFrame()
            sep.setFrameShape(QFrame.Shape.HLine)
            sep.setFixedHeight(1)
            sep.setStyleSheet(f"background:{S.BORDER}; border:none;")
            v.addWidget(sep)

            # Vertical stack: FREQ -> GAIN -> Q (RME channel strip layout)
            ws = []
            for key, oname, spec_, bip in (
                    ("freq", "eqBandFreq",
                     (FREQ_MIN, FREQ_MAX, True, 1000.0), False),
                    ("gain", "eqBandGain",
                     (P_GAIN_MIN, P_GAIN_MAX, False, 0.0), True),
                    ("q", "eqBandQ",
                     (P_Q_MIN, P_Q_MAX, True, 1.0), False)):
                v.addStretch(1)
                sec = QVBoxLayout()
                sec.setContentsMargins(0, 0, 0, 0)
                sec.setSpacing(3)
                lab = QLabel(key.upper())
                lab.setObjectName(f"eqBandLab_{key}_{i}")
                lab.setProperty("cls", "dim")
                lab.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                k = Knob(spec_[0], spec_[1], log=spec_[2],
                         default=spec_[3], bipolar=bip)
                k.setObjectName(f"{oname}_{i}")
                k.setFixedSize(ksz, ksz)
                k.setToolTip(
                    "Drag vertically (Shift = fine) · Wheel = fine · "
                    "Double-click = reset")
                k.hoveredChanged.connect(
                    lambda on, b=i: self._on_knob_highlight(b, on))
                k.draggingChanged.connect(
                    lambda on, b=i: self._on_knob_highlight(b, on))
                dec = 0 if key == "freq" else (1 if key == "gain"
                                               else 2)
                stp = 1.0 if key == "freq" else (
                    0.1 if key == "gain" else 0.05)
                suf = {"freq": " Hz", "gain": " dB"}.get(key, "")
                sp = EqSpin(spec_[0], spec_[1], dec, stp,
                            reset=spec_[3], suffix=suf)
                sp.setObjectName(f"eqSpin_{key}_{i}")
                sp.setFixedSize(sw, sh)
                sec.addWidget(lab, 0, Qt.AlignmentFlag.AlignHCenter)
                sec.addWidget(k, 0, Qt.AlignmentFlag.AlignHCenter)
                sec.addWidget(sp, 0, Qt.AlignmentFlag.AlignHCenter)
                v.addLayout(sec)
                ws.append(k)
                self._band_ctrl[(i, key)] = (k, sp)
                sp.valueChanged.connect(
                    lambda _v, kk=k, k2=i: self._spin_edit(
                        kk, k2, _v))
            v.addStretch(1)

            freq, gain, q = ws
            self.parLay.addWidget(card, 0, i)
            self._strip_cards.append(card)
            self.band_rows.append((chk, typ, freq, gain, q))
            chk.toggled.connect(lambda _v, k=i: self._changed(k))
            typ.currentIndexChanged.connect(
                lambda _v, k=i: self._changed(k))
            for w_ in ws:
                w_.valueChanged.connect(
                    lambda _v, k=i: self._changed(k))
        self._style_strip_headers()

    def _style_strip_headers(self) -> None:
        f = self.spec.font
        bold = bool(getattr(self.spec, "bold_ui", False))
        w_hdr = S.ui_weight_css(bold, 700, emphasis=True)
        badge_h = max(20, int(round(f * 1.55)))
        badge_w = max(26, int(round(f * 2.05)))
        btn_h = max(22, int(round(f * 1.60)))
        for i in range(6):
            enabled = (self.state.bands[i].enabled
                       if i < len(self.state.bands) else True)
            num = self.findChild(QLabel, f"eqStripNum_{i}")
            if num is not None:
                num.setFixedSize(badge_w, badge_h)
                c_fg = S.ACCENT if enabled else S.TEXT_DIM
                num.setStyleSheet(
                    f"background:{S.BASE}; color:{c_fg};"
                    f" border:1px solid {S.BORDER};"
                    f" border-radius:{badge_h // 2}px;"
                    f" font-family:{S.mono_font()};"
                    f" font-size:{max(10, f - 1)}px; font-weight:{w_hdr};")
            chk = self.findChild(QPushButton, f"eqBandEn_{i}")
            if chk is not None:
                chk.setMinimumHeight(btn_h)
                chk.setMaximumHeight(btn_h + 2)
                chk.setStyleSheet(
                    f"QPushButton {{ min-height:{btn_h}px;"
                    f" padding:0px {max(8, int(f * 0.65))}px;"
                    f" border-radius:{btn_h // 2}px;"
                    f" font-size:{max(10, f - 1)}px; font-weight:{w_hdr}; }}"
                    f" QPushButton:checked {{ color:{S.ACCENT};"
                    f" background:{S.ACCENT_TINT};"
                    f" border:1px solid {S.ACCENT}; }}")

    # ---------- graphic faders (v1.6.6 full-width aligned rack) ----------
    def _build_faders(self) -> None:
        self.faders = []
        self._fader_slots = []
        self._fader_vals = []
        self._fader_caps = []
        for idx in range(15):
            slot = QWidget(self.gr)
            slot.setObjectName(f"eqFaderSlot_{idx}")
            col = QVBoxLayout(slot)
            col.setContentsMargins(0, 4, 0, 2)
            col.setSpacing(4)
            val = _ResetLabel("0.0")
            val.setObjectName(f"eqFaderVal_{idx}")
            val.setProperty("cls", "mono")
            val.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            val.setToolTip("Double-click to reset to 0.0 dB")
            sl = BipolarFader(GAIN_MIN, GAIN_MAX)
            sl.setObjectName(f"eqFader_{idx}")
            sl.ticks = (GAIN_MAX, 6, 0, -6, GAIN_MIN)
            sl.setMinimumWidth(max(28, int(self.spec.knob)))
            sl.setMinimumHeight(int(self.spec.font * 8))
            sl.setToolTip(
                "Drag vertically (Shift = fine) · Wheel = 0.1 dB · "
                "Double-click = 0.0 dB")
            sl.valueChangedReal.connect(
                lambda g, k=idx: self._fader(k, g))
            val.doubleClicked.connect(
                lambda k=idx: self.faders[k].setValue(0.0))
            cap = QLabel("")
            cap.setObjectName(f"eqFaderCap_{idx}")
            cap.setProperty("cls", "mono")
            cap.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            col.addWidget(val, 0)
            col.addWidget(sl, 1)
            col.addWidget(cap, 0)
            self._fader_slots.append(slot)
            self._fader_vals.append(val)
            self._fader_caps.append(cap)
            self.faders.append(sl)
        self.gr.set_slots(self._fader_slots)
        self._layout_faders()

    def _update_fader_val_label(self, idx: int, g: float) -> None:
        if not (0 <= idx < len(self._fader_vals)):
            return
        lbl = self._fader_vals[idx]
        lbl.setText(_fmt_gain_db(g))
        col = S.ACCENT if abs(float(g)) >= 0.05 else S.TEXT_MED
        lbl.setStyleSheet(
            f"color:{col}; font-family:{S.mono_font()};"
            f" font-size:{max(10, self.spec.font - 1)}px;")

    def _layout_faders(self) -> None:
        n = self.state.graphic_n
        centers = (GRAPHIC_10 if n == 10 else GRAPHIC_15)
        for idx, cap in enumerate(self._fader_caps):
            if idx < n:
                cap.setText(_hz_label(centers[idx]))
        self.gr.set_params(n, self.curve.rate, self.spec)

    # ---------- state sync ----------
    def _apply_mode_ui(self, mode: str) -> None:
        self.btnParam.setChecked(mode == "parametric")
        self.btnGraphic.setChecked(mode == "graphic")
        self.par.setVisible(mode == "parametric")
        self.gr.setVisible(mode == "graphic")
        self.n10.setVisible(mode == "graphic")
        self.n15.setVisible(mode == "graphic")
        if mode == "graphic":
            self._layout_faders()

    def _set_mode(self, mode: str) -> None:
        self.state.mode = mode
        self._apply_mode_ui(mode)
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _set_n(self, n: int) -> None:
        if n != self.state.graphic_n:
            self.state.graphic_n = n
            self._layout_faders()
            self._sync_graphic_from_state()
        self.n10.setChecked(n == 10)
        self.n15.setChecked(n == 15)
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _toggle_on(self) -> None:
        self.state.enabled = self.btnOn.isChecked()
        self.btnOn.setText(
            "EQ ON" if self.state.enabled else "EQ OFF")
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _toggle_bypass(self) -> None:
        if self.state.forced_bypass:
            # Pure Direct forces bit-perfect bypass: do not overwrite the
            # user's persisted Desktop bypass preference.
            self.btnBypass.blockSignals(True)
            self.btnBypass.setChecked(True)
            self.btnBypass.blockSignals(False)
            return
        self.state.bypass = self.btnBypass.isChecked()
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _set_preamp(self, v: float) -> None:
        self.state.preamp_db = float(v)
        sp = getattr(self, "preampSpin", None)
        if sp is not None:
            sp.blockSignals(True)
            sp.setValue(float(v))
            sp.blockSignals(False)
        self.preamp.setValueSilent(float(v))
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _flat(self) -> None:
        for b in self.state.bands:
            b.gain_db = 0.0
        for k in self.state.graphic:
            self.state.graphic[k] = [0.0] * len(
                self.state.graphic[k])
        self.state.preamp_db = 0.0
        self.presetBox.blockSignals(True)
        self.presetBox.setCurrentText("Flat")
        self.presetBox.blockSignals(False)
        self._sync_from_state()
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _spin_edit(self, knob, band_i: int, _v: float) -> None:
        knob.setValueSilent(float(_v))
        self._changed(band_i)

    def _changed(self, i: int) -> None:
        chk, typ, freq, gain, q = self.band_rows[i]
        b = self.state.bands[i]
        b.enabled = chk.isChecked()
        b.kind = str(typ.currentData())
        b.freq = float(freq.value())
        b.gain_db = round(float(gain.value()), 2)
        b.q = round(float(q.value()), 2)
        self._sync_band(i)
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _sync_band(self, i: int) -> None:
        """Reflect state -> strip controls (from graph drags too)."""
        if i < 0:
            for k in range(len(self.band_rows)):
                self._sync_band(k)
            return
        chk, typ, freq, gain, q = self.band_rows[i]
        b = self.state.bands[i]
        chk.blockSignals(True)
        chk.setChecked(b.enabled)
        chk.setText("ON" if b.enabled else "OFF")
        chk.blockSignals(False)
        idx = typ.findData(b.kind)
        if idx >= 0 and typ.currentIndex() != idx:
            typ.blockSignals(True)
            typ.setCurrentIndex(idx)
            typ.blockSignals(False)
        freq.setValueSilent(b.freq)
        gain.setValueSilent(b.gain_db)
        q.setValueSilent(b.q)

        # Visual dim when band is OFF, and disable unused GAIN on HPF/LPF
        band_dim = not b.enabled
        gain_unused = b.kind in ("highpass", "lowpass")
        freq.set_dimmed(band_dim)
        q.set_dimmed(band_dim)
        gain.set_dimmed(band_dim or gain_unused)
        gain.setEnabled(not gain_unused)
        num = self.findChild(QLabel, f"eqStripNum_{i}")
        if num is not None:
            f = self.spec.font
            w_hdr = S.ui_weight_css(
                bool(getattr(self.spec, "bold_ui", False)), 700,
                emphasis=True)
            badge_h = max(20, int(round(f * 1.55)))
            c_fg = S.ACCENT if b.enabled else S.TEXT_DIM
            num.setStyleSheet(
                f"background:{S.BASE}; color:{c_fg};"
                f" border:1px solid {S.BORDER};"
                f" border-radius:{badge_h // 2}px;"
                f" font-family:{S.mono_font()};"
                f" font-size:{max(10, f - 1)}px; font-weight:{w_hdr};")

        for key, val in (("freq", b.freq), ("gain", b.gain_db),
                         ("q", b.q)):
            pair = self._band_ctrl.get((i, key))
            if pair is None:
                continue
            sp = pair[1]
            sp.blockSignals(True)
            sp.setValue(float(val))
            sp.blockSignals(False)
            if key == "gain":
                sp.setEnabled(not gain_unused)

    def _fader(self, i: int, g: float) -> None:
        self._update_fader_val_label(i, g)
        n = self.state.graphic_n
        if i >= n:
            return
        lst = self.state.graphic.setdefault(str(n), [0.0] * n)
        if i < len(lst):
            lst[i] = g
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def sync_bypass(self) -> None:
        self.btnBypass.setChecked(self.state.effective_bypass())

    def _sync_from_state(self) -> None:
        self.state.parametric_defaults()
        self._apply_mode_ui(self.state.mode)
        self.n10.setChecked(self.state.graphic_n == 10)
        self.n15.setChecked(self.state.graphic_n == 15)
        self.btnOn.setChecked(self.state.enabled)
        self.btnOn.setText(
            "EQ ON" if self.state.enabled else "EQ OFF")
        self.btnBypass.setChecked(self.state.effective_bypass())
        self.preamp.setValueSilent(self.state.preamp_db)
        self.preampSpin.blockSignals(True)
        self.preampSpin.setValue(self.state.preamp_db)
        self.preampSpin.blockSignals(False)
        for i in range(len(self.band_rows)):
            self._sync_band(i)
        self._sync_graphic_from_state()
        self.curve.update()

    def _sync_graphic_from_state(self) -> None:
        lst = self.state.graphic.get(
            str(self.state.graphic_n), [0.0] * 15)
        for idx, (sl, g) in enumerate(zip(self.faders, lst, strict=False)):
            sl.setValueSilent(g)
            self._update_fader_val_label(idx, g)

    # ---------- presets ----------
    def _apply_preset(self, name: str) -> None:
        kind = self.presets.get(name)
        if kind is None:
            for b in self.state.bands:
                b.gain_db = 0.0
            for k in self.state.graphic:
                self.state.graphic[k] = [0.0] * len(
                    self.state.graphic[k])
            self.state.preamp_db = 0.0
        elif kind == "vocal":
            self._preset_gains([0, 0, 3, 5, 2, 0])
        elif kind == "warm":
            self._preset_gains([4, 3, 0, 0, -2, -4])
        elif kind == "air":
            self._preset_gains([-2, 0, 0, 1, 3, 5])
        self._sync_from_state()
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self.curve.update()

    def _preset_gains(self, gs) -> None:
        for b, g in zip(self.state.bands, gs, strict=False):
            b.gain_db = float(g)
            if b.kind == "highshelf":
                b.gain_db = float(gs[-1])
        # Also interpolate onto Graphic EQ 10/15-band sliders so presets
        # work seamlessly in Graphic EQ mode as well.
        arr = np.asarray([float(x) for x in gs], dtype=np.float64)
        if arr.size >= 2:
            src_x = np.linspace(0.0, 1.0, arr.size)
            for key, n in (("10", 10), ("15", 15)):
                dst_x = np.linspace(0.0, 1.0, n)
                self.state.graphic[key] = [
                    round(float(v), 1)
                    for v in np.interp(dst_x, src_x, arr)
                ]

    def _save_preset(self) -> None:
        import time as _time

        from pure_player.core import dsp_eq, settings
        from pure_player.ui import inputs
        auto = ("GEQ " if self.state.mode == "graphic"
                else "PEQ ") + _time.strftime("%Y-%m-%d-%H:%M")
        try:
            name, ok = ask_text(
                self, self.spec.font, "Save EQ Preset",
                "Preset name", auto)
        finally:
            inputs.reset_button_hover(self.btnSave)
        if not ok or not (name or "").strip():
            return
        try:
            fname = dsp_eq.save_preset(
                settings.config_dir(), name, self.state,
                kind=self.state.mode)
        except OSError as exc:
            self.noticeRequested.emit(
                f"Preset save failed: {exc}")
            return
        self.noticeRequested.emit(
            f"Preset saved: {name.strip()}  ({fname})")

    def _open_preset_dialog(self) -> None:
        from pure_player.ui import inputs
        dlg = PresetListDialog(self)
        try:
            ok = bool(dlg.exec())
        finally:
            inputs.reset_button_hover(self.btnLoad)
        if ok:
            self._apply_preset_file(dlg.chosen)

    def _apply_preset_file(self, fname: str) -> None:
        from pure_player.core import dsp_eq, settings
        if not fname:
            return
        st = dsp_eq.load_preset_state(settings.config_dir(), fname)
        if st is None:
            self.noticeRequested.emit(
                f"Preset load failed: {fname}")
            return
        dsp_eq.apply_state_into(self.state, st)
        self.state.bump()   # audio-side BiquadBank
        self.bank.reset()
        self._sync_from_state()
        self.curve.update()
        self.noticeRequested.emit(f"Preset loaded: {fname}")

    def set_rate(self, rate: int) -> None:
        self.curve.set_rate(rate)
        self.gr.set_params(self.state.graphic_n, self.curve.rate, self.spec)

    def apply_spec(self, spec) -> None:
        self.spec = spec
        bold = bool(getattr(spec, "bold_ui", False))
        self.curve.spec = spec
        self.curve.setMinimumHeight(int(140 * spec.factor))
        self.preamp._bold = bold
        self.preamp.setFixedWidth(int(spec.font * 10))
        self.preamp.setFixedHeight(int(spec.font * 2.2))
        self.preamp.update()
        ksz = self._knob_px()
        sw, sh = self._spin_geo()
        for i in range(6):
            _chk, _typ, freq, gain, q = self.band_rows[i]
            for k in (freq, gain, q):
                k.setFixedSize(ksz, ksz)
            for key in ("freq", "gain", "q"):
                self.findChild(
                    EqSpin, f"eqSpin_{key}_{i}").setFixedSize(
                        sw, sh)
        self.preampSpin.setFixedSize(sw, sh)
        self._style_strip_headers()
        for sl in self.faders:
            sl._bold = bold
            sl.setMinimumWidth(max(28, int(spec.knob)))
            sl.setMinimumHeight(int(spec.font * 8))
            sl.update()
        self._layout_faders()
        self._sync_graphic_from_state()
        self._sync_from_state()
        self._lock_graphic_min_width()
        self.curve.update()
