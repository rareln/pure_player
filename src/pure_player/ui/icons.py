"""QPainter vector icons (no external image assets): transport,
gear, sidebar glyphs, record-disc placeholder.  Monochrome glyphs are
drawn in a single colour so checked/active states just re-render in
accent — matching the 'subtract the amber' policy (design ref
docs/ui_reference.jpeg): colour only marks the active thing."""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)

from pure_player.ui import styles as S

_CACHE: dict = {}


def _canvas(px: int) -> tuple:
    pm = QPixmap(px, px)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    return pm, p


def _get(key, draw, px):
    if key not in _CACHE:
        _CACHE[key] = draw(px)
    return _CACHE[key]


# ---------- transport ----------

def prev(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        bar = QPolygonF([QPointF(5 * u, 5 * u), QPointF(7 * u, 5 * u),
                         QPointF(7 * u, 19 * u), QPointF(5 * u, 19 * u)])
        p.drawPolygon(bar)
        tri = QPolygonF([QPointF(16.5 * u, 5 * u),
                         QPointF(9.5 * u, 12 * u),
                         QPointF(16.5 * u, 19 * u)])
        p.drawPolygon(tri)
        p.end()
        return pm
    return _get(("prev", px, color), draw, px)


def next_(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        tri = QPolygonF([QPointF(7.5 * u, 5 * u),
                         QPointF(14.5 * u, 12 * u),
                         QPointF(7.5 * u, 19 * u)])
        p.drawPolygon(tri)
        bar = QPolygonF([QPointF(17 * u, 5 * u),
                         QPointF(19 * u, 5 * u),
                         QPointF(19 * u, 19 * u),
                         QPointF(17 * u, 19 * u)])
        p.drawPolygon(bar)
        p.end()
        return pm
    return _get(("next", px, color), draw, px)


def stop(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(6 * u, 6 * u, 12 * u, 12 * u,
                          2 * u, 2 * u)
        p.end()
        return pm
    return _get(("stop", px, color), draw, px)


def shuffle(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        pen = QPen(QColor(color), max(1.6 * u, 1.2))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolyline(QPolygonF([QPointF(4 * u, 6 * u),
                                  QPointF(8 * u, 6 * u),
                                  QPointF(16 * u, 18 * u),
                                  QPointF(20 * u, 18 * u)]))
        p.drawPolyline(QPolygonF([QPointF(4 * u, 18 * u),
                                  QPointF(8 * u, 18 * u),
                                  QPointF(16 * u, 6 * u),
                                  QPointF(20 * u, 6 * u)]))
        for tip in (QPointF(20 * u, 18 * u),
                    QPointF(20 * u, 6 * u)):
            p.setBrush(QColor(color))
            p.setPen(Qt.PenStyle.NoPen)
            d = 2.6 * u
            up = -1 if tip.y() < 12 * u else 1
            p.drawPolygon(QPolygonF([
                tip + QPointF(0, 0),
                tip + QPointF(-d, up * d * 0.9),
                tip + QPointF(-d, -up * d * 0.9)]))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(pen)
        p.end()
        return pm
    return _get(("shuffle", px, color), draw, px)


def repeat(px: int, color: str, badge: str = "") -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        pen = QPen(QColor(color), max(1.6 * u, 1.2))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        rect = QRectF(5 * u, 5.5 * u, 14 * u, 12 * u)
        p.drawArc(rect, 50 * 16, 250 * 16)
        # arrow head at the arc exit (left-top)
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        a = math.radians(50)
        cx, cy, rx, ry = 12 * u, 11.5 * u, 7 * u, 6 * u
        hx, hy = cx + rx * math.cos(a), cy - ry * math.sin(a)
        d = 2.4 * u
        p.drawPolygon(QPolygonF([
            QPointF(hx, hy),
            QPointF(hx - d, hy - d * 0.6),
            QPointF(hx + d * 0.4, hy - d)]))
        if badge:
            p.setPen(QPen(QColor(color)))
            f = p.font()
            f.setPixelSize(max(int(7.5 * u), 8))
            f.setBold(True)
            p.setFont(f)
            p.drawText(int(7 * u), int(15 * u), int(10 * u),
                       int(8 * u),
                       int(Qt.AlignmentFlag.AlignCenter), badge)
        p.end()
        return pm
    return _get(("repeat", px, color, badge), draw, px)


def speaker(px: int, color: str, muted: bool = False) -> QPixmap:
    """Speaker glyph (design ref shows it left of the volume slider).
    muted=True draws an X instead of the sound arcs."""
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        p.drawPolygon(QPolygonF([
            QPointF(3.5 * u, 9.5 * u), QPointF(8 * u, 9.5 * u),
            QPointF(12.5 * u, 5 * u), QPointF(12.5 * u, 19 * u),
            QPointF(8 * u, 14.5 * u), QPointF(3.5 * u, 14.5 * u)]))
        if muted:
            pen = QPen(c, max(1.8 * u, 1.2))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(QPointF(15.5 * u, 9 * u),
                       QPointF(21 * u, 15 * u))
            p.drawLine(QPointF(21 * u, 9 * u),
                       QPointF(15.5 * u, 15 * u))
        else:
            pen = QPen(c, max(1.6 * u, 1.1))
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(11 * u, 8.2 * u, 6.5 * u, 7.6 * u),
                      -60 * 16, 120 * 16)
            p.drawArc(QRectF(11 * u, 5.4 * u, 11.5 * u, 13.2 * u),
                      -55 * 16, 110 * 16)
        p.end()
        return pm
    return _get(("speaker", px, color, muted), draw, px)


def queue(px: int, color: str, active: bool = False) -> QPixmap:
    """Play Queue glyph (round 38): three list lines + play triangle.
    active=True fills the triangle (drawer open)."""
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        pen = QPen(c, max(1.8 * u, 1.2))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        for yy in (6.5, 11.0, 15.5):
            p.drawLine(QPointF(3.2 * u, yy * u),
                       QPointF(13.0 * u, yy * u))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c if active else Qt.BrushStyle.NoBrush)
        if not active:
            tri_pen = QPen(c, max(1.5 * u, 1.0))
            tri_pen.setJoinStyle(
                Qt.PenJoinStyle.RoundJoin)
            p.setPen(tri_pen)
        p.drawPolygon(QPolygonF([
            QPointF(15.5 * u, 6.5 * u),
            QPointF(21.5 * u, 11.0 * u),
            QPointF(15.5 * u, 15.5 * u)]))
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(QRectF(3.2 * u, 18.6 * u, 5.5 * u, 1.8 * u))
        p.end()
        return pm
    return _get(("queue", px, color, active), draw, px)


def gear(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        cx = cy = 12 * u
        for i in range(8):
            p.save()
            p.translate(cx, cy)
            p.rotate(i * 45)
            p.drawRoundedRect(-1.9 * u, -11 * u, 3.8 * u,
                              6.4 * u, 1 * u, 1 * u)
            p.restore()
        pen = QPen(c, max(2.6 * u, 1.4))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(pen)
        p.drawEllipse(QPointF(cx, cy), 7.2 * u, 7.2 * u)
        p.end()
        return pm
    return _get(("gear", px, color), draw, px)


# ---------- sidebar glyphs ----------

def artists(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(QPen(c, max(1.6 * u, 1.2)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(12 * u, 8.6 * u), 3.6 * u, 3.6 * u)
        p.drawArc(QRectF(4.5 * u, 14 * u, 15 * u, 12 * u),
                  0, 180 * 16)
        p.end()
        return pm
    return _get(("artists", px, color), draw, px)


def search(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        pen = QPen(c, max(2.1 * u, 1.4))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(10.4 * u, 10.4 * u), 5.6 * u, 5.6 * u)
        p.drawLine(QPointF(14.6 * u, 14.6 * u),
                   QPointF(20.2 * u, 20.2 * u))
        p.end()
        return pm
    return _get(("search", px, color), draw, px)


def albums(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(QPen(c, max(1.5 * u, 1.1)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(12 * u, 12 * u), 9 * u, 9 * u)
        p.drawEllipse(QPointF(12 * u, 12 * u), 2.2 * u, 2.2 * u)
        p.end()
        return pm
    return _get(("albums", px, color), draw, px)


def recent(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        pen = QPen(c, max(1.5 * u, 1.1))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(12 * u, 12 * u), 8.6 * u, 8.6 * u)
        p.drawLine(QPointF(12 * u, 12 * u),
                   QPointF(12 * u, 6.8 * u))
        p.drawLine(QPointF(12 * u, 12 * u),
                   QPointF(16 * u, 14.4 * u))
        p.end()
        return pm
    return _get(("recent", px, color), draw, px)


def radio(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(QPen(c, max(1.5 * u, 1.1)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setBrush(c)
        p.drawEllipse(QPointF(12 * u, 14 * u), 2.1 * u, 2.1 * u)
        p.setBrush(Qt.BrushStyle.NoBrush)
        for r in (5.2, 8.4):
            rect = QRectF((12 - r) * u, (14 - r) * u,
                          2 * r * u, 2 * r * u)
            p.drawArc(rect, 205 * 16, 110 * 16)
            p.drawArc(rect, -125 * 16, 110 * 16)
        p.end()
        return pm
    return _get(("radio", px, color), draw, px)


def cd(px: int, color: str) -> QPixmap:
    """compact disc outline + center hole + shine arc (Audio CD)."""
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(QPen(c, max(1.6 * u, 1.1)))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(12 * u, 12 * u), 8.6 * u, 8.6 * u)
        p.drawEllipse(QPointF(12 * u, 12 * u), 2.4 * u, 2.4 * u)
        pen2 = QPen(c, max(1.4 * u, 1.0))
        pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen2)
        r = 5.6 * u
        rect = QRectF(12 * u - r, 12 * u - r, 2 * r, 2 * r)
        p.drawArc(rect, 55 * 16, 70 * 16)
        p.end()
        return pm
    return _get(("cd", px, color), draw, px)


def capture(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        p.setPen(QPen(QColor(color), max(1.8 * u, 1.2)))
        pen = p.pen()
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        heights = (4, 9, 14, 8, 5)
        for i, hgt in enumerate(heights):
            x = (5 + i * 3.5) * u
            p.drawLine(QPointF(x, (12 - hgt / 2) * u),
                       QPointF(x, (12 + hgt / 2) * u))
        p.end()
        return pm
    return _get(("capture", px, color), draw, px)


def playlist(px: int, color: str) -> QPixmap:
    def draw(n):
        pm, p = _canvas(n)
        u = n / 24.0
        c = QColor(color)
        p.setPen(QPen(c, max(1.5 * u, 1.1)))
        pen = p.pen()
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        for yy in (6.5, 11, 15.5):
            p.drawLine(QPointF(4 * u, yy * u),
                       QPointF(14.5 * u, yy * u))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(c)
        stem = QPolygonF([QPointF(17.4 * u, 7 * u),
                          QPointF(18.6 * u, 7 * u),
                          QPointF(18.6 * u, 15.4 * u),
                          QPointF(17.4 * u, 15.4 * u)])
        p.drawPolygon(stem)
        p.drawEllipse(QPointF(16.2 * u, 16.2 * u),
                      2.4 * u, 1.8 * u)
        p.end()
        return pm
    return _get(("playlist", px, color), draw, px)


def draw_record(painter, ox: int, oy: int, side: int) -> None:
    """The shared no-jacket vinyl artwork — identical to
    pure_ripper / pure_vinyl CoverArtFrame._draw_record_placeholder
    (dark disc + groove rings + amber label + spindle hole).
    One single source for placeholders in grids, tables and cover
    frames (round 21)."""
    cx = ox + side / 2
    cy = oy + side / 2
    r_out = side * 0.30
    painter.setBrush(QColor("#171a20"))
    painter.setPen(QPen(QColor("#3a404d"), 1))
    painter.drawEllipse(QRect(int(cx - r_out), int(cy - r_out),
                              int(r_out * 2), int(r_out * 2)))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    for g in range(9):
        r = r_out * (0.42 + g * 0.062)
        painter.setPen(QPen(QColor(255, 255, 255, 26 + g * 7), 1))
        painter.drawEllipse(QRect(int(cx - r), int(cy - r),
                                  int(r * 2), int(r * 2)))
    r_lbl = r_out * 0.30
    painter.setBrush(QColor(S.ACCENT))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(QRect(int(cx - r_lbl), int(cy - r_lbl),
                              int(r_lbl * 2), int(r_lbl * 2)))
    painter.setBrush(QColor(S.BASE))
    hole = max(3, int(side * 0.02))
    painter.drawEllipse(QRect(int(cx - hole), int(cy - hole),
                              hole * 2, hole * 2))


def vinyl(px: int) -> QPixmap:
    """'No jacket' placeholder pixmap = the shared vinyl record."""
    def draw(n):
        pm, p = _canvas(n)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QColor(S.SURFACE))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRect(0, 0, n, n)
        draw_record(p, 0, 0, n)
        p.end()
        return pm
    return _get(("vinyl", px), draw, px)


def draw_favorite_heart(painter, x, y, s, color, filled):
    """THE favorite-heart shape (round 63) — copied VERBATIM from
    radio_view.RadioCardDelegate._draw_heart: two cubicTo lobes with
    tip at (x+w/2, y+h*0.92), 2 px stroke when unfilled, flat fill
    with no pen when filled. ui/radio_view.py AND ui/library_view.py
    (Albums / Artists / Recently Added / Favorite→Albums) all call
    this single function, so the mark is 1px / 1-color identical
    everywhere. color accepts a hex str or a QColor."""
    path = QPainterPath()
    w, h = s, s
    path.moveTo(x + w / 2, y + h * 0.92)
    path.cubicTo(x - w * 0.10, y + h * 0.55,
                 x - w * 0.05, y - h * 0.10,
                 x + w * 0.50, y + h * 0.22)
    path.cubicTo(x + w * 1.05, y - h * 0.10,
                 x + w * 1.10, y + h * 0.55,
                 x + w / 2, y + h * 0.92)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    if filled:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawPath(path)
    else:
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(color), 2))
        painter.drawPath(path)


def heart(px: int, color: str, filled: bool = False) -> QPixmap:
    """Heart outline (unselected) / filled heart (favorite ON).

    Identical normalized bezier shape to radio_view.RadioCardDelegate.
    _draw_heart so the sidebar Favorite entry matches the jacket /
    radio-card hearts everywhere (round 62)."""
    def draw(p: QPainter, n: int) -> None:
        path = QPainterPath()
        w = float(n)
        h = float(n)
        top = h * 0.30
        path.moveTo(w * 0.5, h * 0.88)
        path.cubicTo(w * 0.05, h * 0.55, w * 0.05, top - h * 0.12,
                     w * 0.28, top - h * 0.02)
        path.cubicTo(w * 0.42, top - h * 0.10, w * 0.5, top + h * 0.02,
                     w * 0.5, top + h * 0.06)
        path.cubicTo(w * 0.5, top + h * 0.02, w * 0.58, top - h * 0.10,
                     w * 0.72, top - h * 0.02)
        path.cubicTo(w * 0.95, top - h * 0.12, w * 0.95, h * 0.55,
                     w * 0.5, h * 0.88)
        path.closeSubpath()
        pen = QPen(QColor(color))
        pen.setWidthF(max(1.6, n * 0.075))
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        if filled:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color))
        else:
            p.setPen(pen)
            p.setBrush(QColor("#141519"))
        p.drawPath(path)
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    draw(p, px)
    p.end()
    return pm


def icon(pix: QPixmap) -> QIcon:
    return QIcon(pix)

