#!/usr/bin/env python3
"""Generate assets/pure_player.png (+64/128): dark rounded square,
amber EQ response curve over a play triangle — bit-perfect player."""
import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication

OUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "assets")


def draw(size: int) -> QImage:
    img = QImage(size, size, QImage.Format.Format_RGB32)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    s = size
    path = QPainterPath()
    path.addRoundedRect(0, 0, s, s, s * 0.18, s * 0.18)
    p.setClipPath(path)
    p.fillRect(0, 0, s, s, QColor("#121316"))
    # grid
    p.setPen(QPen(QColor("#2A2E37"), max(1, s // 128)))
    for i in range(1, 5):
        p.drawLine(int(s * i / 5), int(s * 0.18),
                   int(s * i / 5), int(s * 0.82))
    # play triangle (dim, centre-left)
    p.setBrush(QColor("#1F2229"))
    p.setPen(QPen(QColor("#D4A359"), max(2, s // 96)))
    tri = QPainterPath()
    tri.moveTo(s * 0.30, s * 0.30)
    tri.lineTo(s * 0.30, s * 0.70)
    tri.lineTo(s * 0.62, s * 0.50)
    tri.closeSubpath()
    p.drawPath(tri)
    # EQ curve
    curve = QPainterPath()
    pts = [(0.10, 0.62), (0.28, 0.60), (0.40, 0.42),
           (0.52, 0.30), (0.66, 0.52), (0.78, 0.36),
           (0.92, 0.34)]
    curve.moveTo(s * pts[0][0], s * pts[0][1])
    for (x0, y0), (x1, y1) in zip(pts, pts[1:], strict=False):
        cx = (x0 + x1) / 2
        curve.cubicTo(s * cx, s * y0, s * cx, s * y1,
                      s * x1, s * y1)
    p.setPen(QPen(QColor("#D4A359"), max(3, s // 48),
                  Qt.PenStyle.SolidLine,
                  Qt.PenCapStyle.RoundCap))
    p.drawPath(curve)
    # nodes
    p.setBrush(QColor("#34D399"))
    p.setPen(Qt.PenStyle.NoPen)
    for x, y in pts[1:-1]:
        p.drawEllipse(int(s * x - s * 0.018),
                      int(s * y - s * 0.018),
                      int(s * 0.036), int(s * 0.036))
    p.end()
    return img


def main() -> int:
    QApplication(sys.argv[:1])
    os.makedirs(OUT_DIR, exist_ok=True)
    for px in (256, 128, 64):
        img = draw(px)
        name = ("pure_player.png" if px == 256
                else f"pure_player_{px}.png")
        img.save(os.path.join(OUT_DIR, name), "PNG")
        print("wrote", os.path.join(OUT_DIR, name))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
