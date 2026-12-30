"""EQUALIZER view (round 39): the former CONSOLE screen with the
nested Internet Radio / System Capture tabs removed — those SOURCES
items are their own main-area pages now (ui/sources_view.py).

Left: now-playing art + CURRENT QUEUE.  The playing row is highlighted
green #34D399 like the library/playlist/Play-Queue tables (user rule
round 39).  Right: signal-path card + the 64-bit EQ panel, with an
explicit banner whenever the DSP is bypassed (Pure Direct / BYPASS)."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, Qt, Signal
from PySide6.QtGui import QColor, QCursor, QFont
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QSizePolicy,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from pure_player.ui import styles as S
from pure_player.ui.eq_widget import EqWidget
from pure_player.ui.library_view import (
    HOVER_MARK_COLOR,
    draw_play_pause_glyph,
)


class QueueTextDelegate(QStyledItemDelegate):
    """Fully custom paint (round 20 lesson: QSS ::item rules defeat
    model-level colors).  v1.6.2: fixed left vector ▶ / ❚❚ mark slot
    so track numbers never shift horizontally across idle / hover /
    playing / paused states (row height kept unchanged)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.playing = -1
        self.paused = False
        self.hover_row = -1
        self.font_px = 13

    def color_for(self, row: int) -> QColor:
        return QColor(S.SUCCESS) if row == self.playing \
            else QColor(S.TEXT)

    def mark_state_for(self, row: int) -> tuple[str, str]:
        if row == self.playing and row >= 0:
            return ("paused" if self.paused else "playing", S.SUCCESS)
        if row == self.hover_row:
            return ("hover", HOVER_MARK_COLOR)
        return ("", "")

    def mark_slot_width(self) -> int:
        return max(14, int(round(self.font_px * 1.15)))

    def click_zone_width(self) -> int:
        """Left hit region covering the mark slot + track number."""
        return 4 + self.mark_slot_width() + 4 + max(24, int(self.font_px * 2.4))

    def paint(self, painter, opt, index) -> None:  # noqa: N802
        try:
            row = index.row()
            playing = row == self.playing
            hover = row == self.hover_row
            if playing:
                bg = QColor(S.SUCCESS_TINT)
            elif hover:
                bg = QColor(S.ROW_LIT)
            else:
                bg = QColor(S.ROW_ODD) if row % 2 else QColor(S.ROW_EVEN)
            painter.fillRect(opt.rect, bg)
            mark_w = self.mark_slot_width()
            state, color = self.mark_state_for(row)
            if state and color:
                mrect = QRect(opt.rect.x() + 4, opt.rect.y(),
                              mark_w, opt.rect.height())
                draw_play_pause_glyph(
                    painter, mrect, state, color, self.font_px)
            text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
            f = QFont(opt.font)
            bold_ui = bool(getattr(self, "bold_ui", False))
            if bold_ui or playing:
                S.apply_ui_weight(f, bold_ui, emphasis=playing)
            painter.setFont(f)
            painter.setPen(self.color_for(row))
            painter.drawText(
                opt.rect.adjusted(4 + mark_w + 4, 0, -4, 0),
                int(Qt.AlignmentFlag.AlignVCenter
                    | Qt.AlignmentFlag.AlignLeft),
                text)
        except RuntimeError:
            return


class ConsoleView(QWidget):
    queuePlayAt = Signal(int)
    queuePauseToggle = Signal()
    queueRemove = Signal(list)
    eqNotice = Signal(str)   # batch7: preset save/load feedback

    def __init__(self, eq_state, spec, parent=None):
        super().__init__(parent)
        self.setObjectName("consoleView")
        self._spec = spec
        self._art_path = ""
        self._art_pix = None
        lay = QVBoxLayout(self)
        # design-finish round 1: unified page margins
        lay.setContentsMargins(*S.page_margins(spec))
        split = QHBoxLayout()
        lay.addLayout(split, 1)

        # ---- left pane (fixed ratio matching Graphic EQ layout) ----
        left = QFrame()
        left.setObjectName("consoleLeftPane")
        left.setProperty("cls", "card")
        left.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.leftPane = left
        ll = QVBoxLayout(left)
        self.art = QLabel()
        self.art.setObjectName("consoleArt")
        self.art.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        apx = self.art_px()
        self.art.setFixedSize(apx, apx)
        ll.addWidget(self.art, 0, Qt.AlignmentFlag.AlignLeft)
        self.lblNow = QLabel("Nothing playing")
        self.lblNow.setObjectName("consoleNow")
        self.lblNow.setProperty("cls", "big")
        self.lblMeta = QLabel("—")
        self.lblMeta.setObjectName("consoleMeta")
        self.lblMeta.setProperty("cls", "mono")
        self.lblMeta.setWordWrap(True)
        ll.addWidget(self.lblNow)
        ll.addWidget(self.lblMeta)
        cap = QLabel("CURRENT QUEUE")
        cap.setProperty("cls", "dim")
        ll.addWidget(cap)
        self.queueList = QListWidget()
        self.queueList.setObjectName("queueList")
        self._queue_delegate = QueueTextDelegate(self.queueList)
        self._queue_delegate.font_px = int(spec.font)
        self.queueList.setItemDelegate(self._queue_delegate)
        self.queueList.setMouseTracking(True)
        self.queueList.viewport().setMouseTracking(True)
        self.queueList.viewport().setAttribute(
            Qt.WidgetAttribute.WA_Hover, True)
        self._q_mark_cursor = False
        self.queueList.viewport().installEventFilter(self)
        # v1.5.1: double-clicking a track in CURRENT QUEUE plays it immediately
        self.queueList.itemDoubleClicked.connect(
            lambda it: self.queuePlayAt.emit(self.queueList.row(it)))
        ll.addWidget(self.queueList, 1)
        split.addWidget(left, 24)

        # ---- right pane (fixed Graphic EQ width / stretch 76) ----
        right_box = QWidget()
        right_box.setObjectName("consoleRightPane")
        self.rightPane = right_box
        right = QVBoxLayout(right_box)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(6)
        card = QFrame()
        card.setObjectName("signalCard")
        card.setProperty("cls", "card")
        cl = QHBoxLayout(card)
        self.srcChip = QLabel("SOURCE\n—")
        self.srcChip.setObjectName("pathSrc")
        self.dspChip = QLabel("64-bit FLOAT DSP\n—")
        self.dspChip.setObjectName("pathDsp")
        self.outChip = QLabel("DAC OUTPUT\n—")
        self.outChip.setObjectName("pathOut")
        for w in (self.srcChip, self.dspChip, self.outChip):
            w.setProperty("cls", "pathchip")
            w.setAlignment(Qt.AlignmentFlag.AlignCenter)
        arrow1 = QLabel("➜")
        arrow2 = QLabel("➜")
        for a in (arrow1, arrow2):
            a.setProperty("cls", "accent")
        cl.addWidget(self.srcChip, 1)
        cl.addWidget(arrow1)
        cl.addWidget(self.dspChip, 1)
        cl.addWidget(arrow2)
        cl.addWidget(self.outChip, 1)
        right.addWidget(card)

        # explicit bypass banner (round 39): Pure Direct never runs
        # the 64-bit DSP — say so on the EQ screen itself
        self.lblEqBlock = QLabel("")
        self.lblEqBlock.setObjectName("lblEqBlock")
        self.lblEqBlock.setVisible(False)
        right.addWidget(self.lblEqBlock)

        self.eq = EqWidget(eq_state)
        self.eq.noticeRequested.connect(self.eqNotice.emit)
        right.addWidget(self.eq, 1)
        split.addWidget(right_box, 76)

    def art_px(self) -> int:
        """v1.5.2: ~2x the previous player-bar thumbnail (~64px -> 136px
        at 100% scale), scaled cleanly across 100/150/200%."""
        return max(120, int(round(136 * self._spec.factor)))

    def _render_art(self) -> None:
        apx = self.art_px()
        self.art.setFixedSize(apx, apx)
        pm = None
        if self._art_path:
            from pure_player.ui.library_view import load_cover
            pm = load_cover(self._art_path, apx)
        if (pm is None or pm.isNull()) and self._art_pix is not None \
                and not self._art_pix.isNull():
            src = self._art_pix
            if src.width() == apx and src.height() == apx:
                pm = src
            else:
                scaled = src.scaled(
                    apx, apx,
                    Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                    Qt.TransformationMode.SmoothTransformation)
                pm = scaled.copy(
                    (scaled.width() - apx) // 2,
                    (scaled.height() - apx) // 2, apx, apx)
        if pm is not None and not pm.isNull():
            self.art.setPixmap(pm)
        else:
            from pure_player.ui import icons
            self.art.setPixmap(icons.vinyl(apx))

    # ---------- updates ----------
    def set_now(self, title: str, album: str, artist: str,
                fmt_text: str, pixmap=None, art_path: str = "") -> None:
        self.lblNow.setText(title or "—")
        self.lblMeta.setText(
            f"{artist} · {album}\n{fmt_text}")
        self._art_path = art_path or ""
        self._art_pix = pixmap
        self._render_art()

    def set_path(self, source: str, dsp: str, out: str) -> None:
        self.srcChip.setText(f"SOURCE\n{source}")
        self.dspChip.setText(f"64-bit FLOAT DSP\n{dsp}")
        self.outChip.setText(f"DAC OUTPUT\n{out}")

    def set_dsp_running(self, running: bool, reason: str = "") \
            -> None:
        """Round 39: visible indication when the EQ is not in the
        signal path (Pure Direct bit-perfect or BYPASS)."""
        if running:
            self.lblEqBlock.setVisible(False)
            return
        self.lblEqBlock.setText(
            "⛔ EQ BYPASSED — "
            + (reason or "64-bit EQ is not applied to the "
               "current output path"))
        self.lblEqBlock.setVisible(True)

    def set_queue(self, items: list) -> None:
        self.queueList.clear()
        for it in items:
            num = int(it.get("number") or 0)
            self.queueList.addItem(
                f"{num:02d} · "
                f"{it.get('title', '')}  "
                f"[{it.get('performer', '')}]")

    def _set_q_mark_cursor(self, on: bool) -> None:
        if on == self._q_mark_cursor:
            return
        self._q_mark_cursor = on
        if on:
            self.queueList.viewport().setCursor(
                QCursor(Qt.CursorShape.PointingHandCursor))
        else:
            self.queueList.viewport().unsetCursor()

    def eventFilter(self, obj, ev):  # noqa: N802
        if obj is self.queueList.viewport():
            d = self.queueList.itemDelegate()
            if isinstance(d, QueueTextDelegate):
                t = ev.type()
                if t in (QEvent.Type.MouseMove, QEvent.Type.HoverMove,
                         QEvent.Type.HoverEnter):
                    pos = ev.position().toPoint()
                    idx = self.queueList.indexAt(pos)
                    row = idx.row() if idx.isValid() else -1
                    if row != d.hover_row:
                        d.hover_row = row
                        self.queueList.viewport().update()
                    self._set_q_mark_cursor(
                        bool(idx.isValid() and pos.x() <= d.click_zone_width()))
                elif t in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                    if d.hover_row != -1:
                        d.hover_row = -1
                        self.queueList.viewport().update()
                    self._set_q_mark_cursor(False)
                elif (t == QEvent.Type.MouseButtonPress
                      and ev.button() == Qt.MouseButton.LeftButton):
                    pos = ev.position().toPoint()
                    idx = self.queueList.indexAt(pos)
                    if idx.isValid() and pos.x() <= d.click_zone_width():
                        row = idx.row()
                        if row == d.playing and row >= 0:
                            self.queuePauseToggle.emit()
                        else:
                            self.queuePlayAt.emit(row)
                        ev.accept()
                        return True
                elif (t == QEvent.Type.MouseButtonDblClick
                      and ev.button() == Qt.MouseButton.LeftButton):
                    pos = ev.position().toPoint()
                    idx = self.queueList.indexAt(pos)
                    if idx.isValid() and pos.x() <= d.click_zone_width():
                        ev.accept()
                        return True
        return super().eventFilter(obj, ev)

    def set_playing(self, index: int, paused: bool | None = None) -> None:
        d = self.queueList.itemDelegate()
        if isinstance(d, QueueTextDelegate):
            d.playing = index
            if paused is not None:
                d.paused = bool(paused)
            elif index < 0:
                d.paused = False
            self.queueList.viewport().update()

    def set_paused(self, paused: bool) -> None:
        d = self.queueList.itemDelegate()
        if isinstance(d, QueueTextDelegate):
            d.paused = bool(paused)
            self.queueList.viewport().update()

    def apply_spec(self, spec) -> None:
        self._spec = spec
        f = spec.font
        bold = bool(getattr(spec, "bold_ui", False))
        d = self.queueList.itemDelegate()
        if isinstance(d, QueueTextDelegate):
            d.font_px = int(f)
            d.bold_ui = bold
            self.queueList.viewport().update()
        self.eq.apply_spec(spec)
        self._render_art()
        w_blk = S.ui_weight_css(bold, 700, emphasis=True)
        self.lblEqBlock.setStyleSheet(
            f"QLabel#lblEqBlock {{ color: {S.ERROR};"
            f" font-size: {int(f * 1.05)}px;"
            f" font-weight: {w_blk}; padding: {int(f * 0.3)}px; }}")
