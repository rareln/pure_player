"""Header signal-path cluster (user rule round 25): three framed
chips — IN (source format) → OUT (output engine) → DAC (the actual
device/wire format) — with #D4A359 borders, a light amber tint fill
(ACCENT_TINT), and dimensional #34D399 arrows painted between them.

The widget reports its natural width so HeaderBar can center it in
the free space (the search field moved to the sidebar); when the
space is smaller than the natural width the IN/DAC chips elide their
text (measured pitfall round 3: a laid-out wide widget either
swallowed the header or collapsed the left group)."""
from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPolygonF,
)
from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

from pure_player.ui import styles as S


class SignalArrow(QWidget):
    """Right-pointing arrow with a vertical green gradient (bright
    top edge → SUCCESS core → dark underside) plus a top highlight —
    the "dimensional" look the user asked for."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("signalArrow")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet("background: transparent; border: none;")
        self._f = 13
        self._bold = False
        self._regeo()

    def set_font(self, f: int) -> None:
        self._f = max(10, int(f))
        self._regeo()
        self.update()

    def _regeo(self) -> None:
        f = self._f
        # round 27: chips are the segment text size now — the
        # arrows match that size (they were compacted with the old
        # 0.75f chips, which reads as a speck next to full text)
        self.setFixedSize(max(12, int(f)), max(12, int(f * 0.9)))

    def paintEvent(self, _ev) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        top = h * 0.26
        bot = h * 0.74
        neck = w * 0.52
        poly = QPolygonF([
            QPointF(1, top), QPointF(neck, top),
            QPointF(neck, h * 0.08), QPointF(w - 1, h / 2),
            QPointF(neck, h * 0.92), QPointF(neck, bot),
            QPointF(1, bot),
        ])
        # v1.5.1: clean emerald arrow with transparent background
        # (no dark rectangular widget fill or dark underside shadow).
        g = QLinearGradient(0, 0, 0, h)
        g.setColorAt(0.0, QColor("#7FF0C3"))
        g.setColorAt(0.5, QColor(S.SUCCESS))
        g.setColorAt(1.0, QColor("#25B883"))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(g)
        p.drawPolygon(poly)
        p.end()


class SignalPath(QWidget):
    """IN ─→ OUT ─→ DAC chips in one centered cluster.

    Phase 2C (ちらつき根絶): set_parts/set_ram are DIRTY-CHECKED —
    a state identical to the one on screen returns False WITHOUT a
    single setText/setToolTip/setVisible call, so the caller can
    skip its whole re-center pass.  The 1s RAM-progress and 0.4s
    tick timers hit this no-op path whenever nothing changed.
    The RAM label additionally keeps a constant reserved width
    (the widest "RAM: 8888 MB" form): a digit-count change during
    playback rewrites only that label's glyphs and never nudges
    the cluster or the neighbouring header controls."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setStyleSheet("background: transparent; border: none;")
        self._lay = QHBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(2)
        self.chipIn = QLabel("IN: —")
        self.chipOut = QLabel("OUT: —")
        self.chipDac = QLabel("DAC: —")
        for wdg in (self.chipIn, self.chipOut, self.chipDac):
            wdg.setProperty("cls", "sigchip")
        self.chipIn.setObjectName("chipIn")
        self.chipOut.setObjectName("chipOut")
        self.chipDac.setObjectName("chipDac")
        self.arr1 = SignalArrow()
        self.arr2 = SignalArrow()
        # round 48: the RAM-preload readout is the LAST element of
        # the signal path and is NEVER elided (fit() shortens the
        # DAC/IN chips before touching it); hidden when inactive,
        # so radio/capture never widen or move the cluster
        self.lblRam = QLabel("")
        self.lblRam.setObjectName("chipRam")
        self.lblRam.setProperty("cls", "sigchip")
        self._lay.addWidget(self.chipIn)
        self._lay.addWidget(self.arr1)
        self._lay.addWidget(self.chipOut)
        self._lay.addWidget(self.arr2)
        self._lay.addWidget(self.chipDac)
        self._lay.addWidget(self.lblRam)
        self._f = 13
        self._bold = False
        self._full = ("IN: —", "OUT: —", "DAC: —")
        # Phase 2D-1: chip TOOLTIPS may be fuller than the displayed
        # compact text (IN keeps in_text()); default = same text.
        self._tips = self._full
        self._ram_full = ""
        # v1.5.1: always show live cached RAM in the header (incl. 0MB at startup)
        self.set_ram("\u2022 RAM: 0MB")

    # ---------- content ----------
    # v1.5.1: reserve a compact width that grows only when digits cross
    # 4+ figures, so 0..999MB doesn't needlessly squeeze the DAC chip while
    # still avoiding per-MB pixel jitter during playback.
    _RAM_TEMPLATE_SHORT = "\u2022 RAM: 888MB"
    _RAM_TEMPLATE_LONG = "\u2022 RAM: 16,384MB"

    def _ram_pad_left(self, px: int | None = None) -> int:
        p = int(px if px is not None else getattr(self, "_cur_px", self._f))
        return max(2, int(round(p * 0.2)))

    def _ram_reserve_px(self) -> int:
        fm = self.lblRam.fontMetrics()
        cur = self._ram_full or ""
        tmpl = (self._RAM_TEMPLATE_LONG
                if len(cur) > len(self._RAM_TEMPLATE_SHORT)
                else self._RAM_TEMPLATE_SHORT)
        return (max(fm.horizontalAdvance(cur), fm.horizontalAdvance(tmpl))
                + self._ram_pad_left())

    def set_ram(self, text: str) -> bool:
        """Round 48: '• RAM: 486 MB' live at the tail of the path;
        an empty string hides it (radio / capture / cold cache).
        Returns True only when the state actually changed
        (Phase 2C dirty check)."""
        if text == self._ram_full:
            return False
        self._ram_full = text
        self.lblRam.setText(text)
        self.lblRam.setToolTip(text)
        self.lblRam.setMinimumWidth(self._ram_reserve_px()
                                   if text else 0)
        self.lblRam.setVisible(bool(text))
        return True

    def set_parts(self, in_text: str, engine: str,
                  dac_text: str, in_full: str | None = None,
                  dac_full: str | None = None) -> bool:
        """Returns True only when the chip state actually changed
        (Phase 2C dirty check — identical strings are a no-op).
        in_full / dac_full live on the IN / DAC chip tooltips while
        the header keeps clean canonical format notation."""
        texts = (f"IN: {in_text}", f"OUT: {engine}",
                 f"DAC: {dac_text}")
        tips = (f"IN: {in_full}" if in_full else texts[0],
                texts[1],
                f"DAC: {dac_full}" if dac_full else texts[2])
        if texts == self._full and tips == self._tips:
            return False
        self._full, self._tips = texts, tips
        self._apply()
        return True

    def _apply(self) -> None:
        # compact chip text (no ellipsis at normal widths) while the
        # complete string — incl. the hw: id dropped from the chip —
        # stays reachable via tooltip (round 26).  Phase 2C: an
        # identical text/tooltip is NOT re-set — each setText would
        # relayout the label and the centered cluster repaints as a
        # visible flicker on every status tick.
        for wdg, full, tip in zip((self.chipIn, self.chipOut,
                                   self.chipDac), self._full,
                                   self._tips, strict=True):
            if wdg.text() != full:
                wdg.setText(full)
            if wdg.toolTip() != tip:
                wdg.setToolTip(tip)

    # ---------- sizing / elide ----------
    # v1.5.1: 1.0x matches the header segment font cleanly and leaves
    # enough room for full IN -> OUT -> DAC + RAM strings on macOS & Linux.
    # fit() also steps down by up to 2px before eliding, so long formats
    # stay completely readable without truncation.
    CHIP_SCALE = 1.0

    def _chip_font_px(self) -> int:
        return max(11, int(self._f * self.CHIP_SCALE))

    def _apply_px(self, px: int) -> None:
        mono = QFont(S.mono_family())
        mono.setPixelSize(px)
        S.apply_ui_weight(mono, self._bold)
        w_css = " font-weight: 700;" if self._bold else ""
        for lbl in (self.chipIn, self.chipOut, self.chipDac):
            lbl.setFont(mono)
            lbl.setStyleSheet(f"font-size: {px}px;{w_css}")
        self.lblRam.setFont(mono)
        pad_l = self._ram_pad_left(px)
        self.lblRam.setStyleSheet(
            f"font-size: {px}px;{w_css} padding-left: {pad_l}px;")
        self.arr1.set_font(px)
        self.arr2.set_font(px)
        # v1.6.5: generous symmetric breathing room around the green arrows
        # ("IN: WAV 16bit/44.1kHz  →  OUT: CoreAudio  →  DAC: ...")
        self._lay.setSpacing(max(8, int(round(px * 0.72))))
        if self._ram_full:
            self.lblRam.setMinimumWidth(self._ram_reserve_px())

    def set_font(self, f: int, *, bold_ui: bool | None = None) -> None:
        self._f = max(10, int(f))
        if bold_ui is not None:
            self._bold = bool(bold_ui)
        self._cur_px = self._chip_font_px()
        self._apply_px(self._cur_px)
        self._apply()

    def natural_width(self) -> int:
        return self.sizeHint().width()

    def fit(self, avail: int) -> int:
        """Lay out the chips inside `avail`. Before truncating text with
        ellipses, try stepping the cluster font down by 1..2 px (floor 11px)
        so full IN -> OUT -> DAC + RAM strings remain completely legible
        on compact laptop/desktop widths."""
        base_px = self._chip_font_px()
        self._restore_full()
        if getattr(self, "_cur_px", base_px) != base_px:
            self._cur_px = base_px
            self._apply_px(base_px)
        total = self.sizeHint().width()
        if total > avail and base_px > 11:
            for try_px in range(base_px - 1, max(10, base_px - 3), -1):
                self._cur_px = try_px
                self._apply_px(try_px)
                total = self.sizeHint().width()
                if total <= avail:
                    return total
        over = total - avail
        if over <= 0:
            return total
        fm_font = QFont(S.mono_family())
        fm_font.setPixelSize(getattr(self, "_cur_px", base_px))
        S.apply_ui_weight(fm_font, self._bold)
        fm = QFontMetrics(fm_font)
        idx = {id(self.chipIn): 0, id(self.chipOut): 1,
               id(self.chipDac): 2}
        cur = {id(w): fm.horizontalAdvance(self._full[idx[id(w)]])
               for w in (self.chipIn, self.chipOut, self.chipDac)}
        f1 = max(16, int(self._f))
        f2 = max(20, int(self._f * 2))
        f4 = max(24, int(self._f * 4))
        if self._ram_full:
            # round 48: with the RAM tail element visible the
            # squeeze lands on IN FIRST, not DAC — the IN line's
            # info also lives in the player bar and the track
            # table, while the DAC line format is shown nowhere
            # else; the RAM label itself is never in the plan
            plan = [(self.chipIn, f4), (self.chipDac, f4),
                    (self.chipIn, f2), (self.chipDac, f2),
                    (self.chipIn, f1), (self.chipDac, f1),
                    (self.chipOut, max(30, int(self._f * 3)))]
        else:
            plan = [(self.chipDac, f4), (self.chipIn, f4),
                    (self.chipDac, f2), (self.chipIn, f2),
                    (self.chipDac, f1), (self.chipIn, f1),
                    (self.chipOut, max(30, int(self._f * 3)))]
        for lbl, floor in plan:
            if over <= 0:
                break
            w = cur[id(lbl)]
            cut = min(over, max(0, w - floor))
            if cut <= 0:
                continue
            cur[id(lbl)] = w - cut
            lbl.setText(fm.elidedText(self._full[idx[id(lbl)]],
                                      Qt.TextElideMode.ElideRight,
                                      cur[id(lbl)]))
            # Phase 2D-1: an elided chip still tooltips its FULL
            # (possibly even fuller than the compact) line.
            lbl.setToolTip(self._tips[idx[id(lbl)]])
            over -= cut
        return max(avail, self.sizeHint().width())

    def _restore_full(self) -> None:
        self._apply()

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._restore_full()
