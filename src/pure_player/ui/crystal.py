"""Crystal-ball play button (user request, round 22).

A semi-transparent glass sphere with glossy specular highlights,
refraction rim and a soft drop shadow.  Stopped / paused = amber,
playing = green (user colour rule).  The glyph (▶ / ❚❚) stays as
button text so existing tests and accessibility keep working."""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QPushButton

from pure_player.ui import styles as S


def _toward(c: QColor, target: int, f: float) -> QColor:
    """Blend channel c toward white(255)/black(0) by factor f."""
    v = int(c + (target - c) * f)
    return max(0, min(255, v))


def _blend(c: QColor, target: int, f: float,
           alpha: int | None = None) -> QColor:
    out = QColor(_toward(c.red(), target, f),
                 _toward(c.green(), target, f),
                 _toward(c.blue(), target, f),
                 c.alpha() if alpha is None else alpha)
    return out


class CrystalPlayButton(QPushButton):
    """Round 3D 'crystal ball' transport button (custom paint)."""

    def __init__(self, text: str = "▶",
                 parent: QPushButton | None = None) -> None:
        super().__init__(text, parent)
        self._playing = False
        self._hover = False
        # no palette background fill: the sphere (incl. its soft
        # shadow and translucent glass) composites over the parent
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground,
                          True)
        self.setCursor(Qt.PointingHandCursor)

    def set_playing(self, playing: bool) -> None:
        if playing != self._playing:
            self._playing = playing
            self.update()

    def enterEvent(self, ev) -> None:  # type: ignore[override]
        self._hover = True
        super().enterEvent(ev)
        self.update()

    def leaveEvent(self, ev) -> None:  # type: ignore[override]
        self._hover = False
        super().leaveEvent(ev)
        self.update()

    # -- painting ----------------------------------------------------
    def paintEvent(self, _ev) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = float(self.width()), float(self.height())
        base = QColor(S.SUCCESS if self._playing else S.ACCENT)
        pressed = self.isDown()
        glow = self._hover and not pressed
        drop = 2.0 if pressed else 0.0
        pad = 3.0
        d = max(12.0, min(w, h) - 2.0 * pad)
        cx, cy = w / 2.0, h / 2.0 + drop
        r = d / 2.0
        p.setPen(Qt.PenStyle.NoPen)

        # 1) soft layered drop shadow under the sphere
        for scale, a in ((0.60, 28), (0.50, 40), (0.38, 50)):
            p.setBrush(QColor(0, 0, 0, a))
            p.drawEllipse(QPointF(cx, cy + r + r * (scale - 0.34)),
                          d * scale * 0.82, d * scale * 0.30)

        # 2) glass body: light enters from upper-left, far side dark
        g = QRadialGradient(QPointF(cx + r * 0.18, cy + r * 0.22),
                            r * 1.28,
                            QPointF(cx - r * 0.60, cy - r * 0.68))
        g.setColorAt(0.00, _blend(base, 255, 0.62, 245))
        g.setColorAt(0.35, _blend(base, 255, 0.10, 215))
        g.setColorAt(0.70, _blend(base, 0, 0.28, 225))
        g.setColorAt(0.93, _blend(base, 0, 0.48, 240))
        g.setColorAt(1.00, _blend(base, 0, 0.58, 250))
        p.setBrush(g)
        p.drawEllipse(QPointF(cx, cy), r, r)

        # 3) inner glass haze (translucent crystal core)
        g2 = QRadialGradient(QPointF(cx - r * 0.34, cy - r * 0.44),
                             r * 1.05)
        g2.setColorAt(0.0, QColor(255, 255, 255, 62))
        g2.setColorAt(0.55, QColor(255, 255, 255, 16))
        g2.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(g2)
        p.drawEllipse(QPointF(cx, cy), r, r)

        # 4) refraction rim: dark at the top, bright bounce at bottom
        lg = QLinearGradient(0.0, cy - r, 0.0, cy + r)
        lg.setColorAt(0.0, _blend(base, 0, 0.55, 120))
        lg.setColorAt(0.55, _blend(base, 0, 0.30, 80))
        lg.setColorAt(1.0, _blend(base, 255, 0.45, 200))
        pen_w = max(1.3, r * 0.07)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(lg, pen_w))
        p.drawEllipse(QPointF(cx, cy), r - pen_w / 2.0, r - pen_w / 2.0)

        # 5) specular highlights (main soft + sharp dot + floor bounce)
        sa = 1.0 if not pressed else 0.55
        sa *= 1.25 if glow else 1.0
        g3 = QRadialGradient(QPointF(cx - r * 0.34, cy - r * 0.56),
                             r * 0.62)
        g3.setColorAt(0.0, QColor(255, 255, 255, min(255, int(165 * sa))))
        g3.setColorAt(0.6, QColor(255, 255, 255, min(255, int(30 * sa))))
        g3.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(g3)
        p.drawEllipse(QRectF(cx - r * 0.95, cy - r * 1.02,
                             r * 1.25, r * 0.78))
        g4 = QRadialGradient(QPointF(cx - r * 0.50, cy - r * 0.60),
                             r * 0.16)
        g4.setColorAt(0.0, QColor(255, 255, 255, min(255, int(235 * sa))))
        g4.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(g4)
        p.drawEllipse(QRectF(cx - r * 0.66, cy - r * 0.76,
                             r * 0.36, r * 0.30))
        bl = QLinearGradient(cx - r * 0.62, 0, cx + r * 0.62, 0)
        bl.setColorAt(0.0, _blend(base, 255, 0.85, 0))
        bl.setColorAt(0.35, _blend(base, 255, 0.85, 0))
        bl.setColorAt(0.5, _blend(base, 255, 0.85, min(255, int(60 * sa))))
        bl.setColorAt(0.65, _blend(base, 255, 0.85, 0))
        bl.setColorAt(1.0, _blend(base, 255, 0.85, 0))
        p.setBrush(bl)
        p.drawEllipse(QRectF(cx - r * 0.60, cy + r * 0.62,
                             r * 1.20, r * 0.24))

        # 6) hover glow ring around the sphere
        if glow:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(_blend(base, 255, 0.2, 70), 1.5))
            p.drawEllipse(QPointF(cx, cy), r + 1.8, r + 1.8)

        # 7) glyph (etched into the glass: dark over the bright core)
        f = self.font()
        f.setPixelSize(max(10, int(r * 0.72)))
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor(16, 18, 22, 235))
        p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                   self.text())
        p.end()
