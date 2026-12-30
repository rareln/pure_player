"""Play Queue drawer — the right-side queue panel (round 38).

A ~1/3-window-wide panel opened by the queue button in the player
bar. It edits the LIVE playback queue (Player.insert_queue /
move_queue_block / remove_queue / clear_queue), never a copy, so
the transport keeps playing through every edit. Zebra rows follow
the Artists/Playlist style (manual BASE/PANEL painting via
RowBgDelegate — QSS item rules would kill them, round 20), and
every drop — from the library lists AND from inside the queue —
lands on the EXACT position shown by the amber 2px insertion line.
"""
from __future__ import annotations

import json
import math

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics
from PySide6.QtWidgets import (
    QAbstractItemView as QAI,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from pure_player.core.models import TrackRef
from pure_player.ui import styles as S
from pure_player.ui.library_view import (
    HOVER_MARK_COLOR,
    MIME_TRACK,
    RowBgDelegate,
    _DragAutoScroller,
)


class QueueTextDelegate(RowBgDelegate):
    """Row colors + fixed-slot play/pause mark in col 0 + the round-54
    NEW badge.  Unregistered (dropped) titles are ACCENT; the global
    playing display (▶/❚❚ + SUCCESS) wins over that color, and a playing
    UNREGISTERED row also gets a small amber NEW pill at the right of the
    title cell so the temporary state stays identifiable while green governs."""

    def __init__(self, table):
        super().__init__(table, mark_col=0)
        self.table = table

    def paint(self, painter, option, index):  # noqa: N802
        row = index.row()
        badge = (index.column() == 1
                 and row == self.table._playing_row
                 and self.table._unreg(row))
        if not badge:
            super().paint(painter, option, index)
            return
        f = int(getattr(self.table, "_text_px", self.table.font_px))
        # PySide6: option.font is a LIVE reference — mutating it in
        # place shrank the ROW TITLE itself (user screenshot: playing
        # unregistered row drawn at 0.75×).  The NEW-pill font must
        # be an independent copy.
        f2 = QFont(option.font)
        f2.setPixelSize(max(9, int(f * 0.75)))
        f2.setBold(True)
        fm2 = QFontMetrics(f2)
        bw = fm2.horizontalAdvance("NEW") + int(f * 0.8)
        bh = max(14, int(f * 1.15))
        opt2 = QStyleOptionViewItem(option)
        opt2.rect.setWidth(max(40,
                               option.rect.width() - bw - 8))
        super().paint(painter, opt2, index)
        x = option.rect.right() - bw - 4
        y = option.rect.center().y() - bh // 2
        painter.save()
        painter.setRenderHint(
            painter.RenderHint.Antialiasing)
        painter.setPen(QColor(S.ACCENT))
        painter.setBrush(QColor(212, 163, 89, 64))
        painter.drawRoundedRect(x, y, bw, bh, 3, 3)
        painter.setFont(f2)
        painter.setPen(QColor(S.ACCENT))
        painter.drawText(x, y, bw, bh,
                         Qt.AlignmentFlag.AlignCenter, "NEW")
        painter.restore()


def _fmt_dur(sec: float) -> str:
    sec = int(max(0, sec or 0))
    m, s = divmod(sec, 60)
    return f"{m}:{s:02d}"


class QueueTable(QTableWidget):
    """The queue list itself: zebra rows, amber playing indicator,
    drop insertion line (external + internal), internal reorder."""

    addPlaylistRequested = Signal(str)     # main win reuses the
    # existing _add_to_named_playlist(sender.selected_items()) flow
    addLibraryRequested = Signal(list)     # rows (round 54:
    # Add to Library for dropped/unregistered items)

    COLS = ["# ", "Title", "Artist", "Time"]

    def __init__(self, player, db, font_px: int = 13,
                 parent=None):
        self.player = player
        self.db = db
        self.font_px = font_px
        self._text_px = max(10, int(font_px) + 2)
        self._playing_row = -1
        self._paused = False
        self._hover_row = -1
        self._mark_cursor = False
        self._sel_rows: set = set()
        self._drop_target: int | None = None
        self._drag_rows: list = []
        super().__init__(0, len(self.COLS), parent)
        self.setObjectName("queueTable")
        self.setHorizontalHeaderLabels(list(self.COLS))
        for c in range(len(self.COLS)):
            hi = self.horizontalHeaderItem(c)
            if hi is None:
                continue
            if self.COLS[c].strip() == "Time":
                # round58 (user rule): Time column right-aligned
                # (cells + header), 10 px gutter via the delegate
                hi.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight
                    | Qt.AlignmentFlag.AlignVCenter)
            else:
                hi.setTextAlignment(
                    Qt.AlignmentFlag.AlignLeft
                    | Qt.AlignmentFlag.AlignVCenter)
        hdr = self.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # 1/3-window panel: #/Time fixed, Title & Artist split the
        # remaining width evenly and elide long names (never break
        # the layout — QStyledItemDelegate elides by default)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.setColumnWidth(0, max(48, int(self._text_px * 3.8)))
        self.setColumnWidth(3, int(self._text_px * 4.6))
        self.setSelectionBehavior(
            QAI.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAI.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAI.EditTrigger.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(self._row_height())
        self.setWordWrap(False)
        # DnD: source for reorder AND target for library drops.
        # Qt's own drop indicator stays off — the spec calls for a
        # custom amber 2px insertion line (below).
        self.setDragEnabled(True)
        self.setDragDropMode(QAI.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.viewport().setAcceptDrops(True)
        self.setDropIndicatorShown(False)
        self.setVerticalScrollMode(QAI.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollMode(QAI.ScrollMode.ScrollPerPixel)
        self.doubleClicked.connect(self._dbl)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.viewport().installEventFilter(self)
        self.itemSelectionChanged.connect(self._resel_paint)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.setItemDelegate(QueueTextDelegate(self))
        delg = self.itemDelegate()
        if isinstance(delg, RowBgDelegate):
            delg.pad_right_cols = (self.COLS.index("Time"),)
        from PySide6.QtGui import QPalette as _QP
        pal = self.palette()
        for grp in (_QP.ColorGroup.Active, _QP.ColorGroup.Inactive):
            pal.setColor(grp, _QP.ColorRole.Highlight, QColor(S.ROW_LIT))
            pal.setColor(grp, _QP.ColorRole.HighlightedText, QColor(S.ACCENT))
        self.setPalette(pal)
        # the amber drop line lives ON the viewport (v1.5.1: bold 3px
        # horizontal amber line at the exact insertion boundary)
        self._dropLine = QFrame(self.viewport())
        self._dropLine.setObjectName("queueDropLine")
        self._dropLine.setFixedHeight(3)
        self._dropLine.setStyleSheet(
            f"background:{S.ACCENT}; border:none;")
        self._dropLine.hide()
        self._auto_scroll = _DragAutoScroller(
            self, self._on_auto_scrolled, on_stopped=self._clear_line)

    # ---------- content ----------
    def _row_height(self) -> int:
        tf = QFont()
        tf.setPixelSize(self._text_px)
        S.apply_ui_weight(tf, bool(getattr(self, "_bold", False)))
        return max(24, int(round((QFontMetrics(tf).height() + 8) * 1.2)))

    def is_playing_row(self, row: int) -> bool:
        return row == self._playing_row and row >= 0

    def row_mark_state(self, row: int) -> tuple[str, str]:
        """(glyph_state, color) for col 0's fixed left mark slot."""
        if self.is_playing_row(row):
            return ("paused" if self._paused else "playing", S.SUCCESS)
        if row == self._hover_row:
            return ("hover", HOVER_MARK_COLOR)
        return ("", "")

    def row_ref(self, row: int):
        return self.player.queue[row] \
            if 0 <= row < len(self.player.queue) else None

    def _unreg(self, row: int) -> bool:
        ref = self.row_ref(row)
        return bool(ref and getattr(ref, "is_unregistered", False))

    def refresh(self) -> None:
        q = self.player.queue
        cur = self.player.active_queue_index()
        # keep the row a moved playing track sits on stable for
        # repaint purposes; clear highlight once playback stops
        self._playing_row = cur if 0 <= cur < len(q) else -1
        self._paused = (self.player.is_paused()
                        if self._playing_row >= 0 else False)
        self._hover_row = -1
        self._sel_rows = set()
        self.setRowCount(len(q))
        for row, ref in enumerate(q):
            num = str(row + 1)
            cells = [num, ref.title or "", ref.performer or "",
                     _fmt_dur(ref.duration)]
            for col, text in enumerate(cells):
                wi = QTableWidgetItem(text)
                if col == 0:
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight
                        | Qt.AlignmentFlag.AlignVCenter)
                elif self.COLS[col].strip() == "Time":
                    # round58: Time right-aligned like every other
                    # track table in the app
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight
                        | Qt.AlignmentFlag.AlignVCenter)
                else:
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignLeft
                        | Qt.AlignmentFlag.AlignVCenter)
                self.setItem(row, col, wi)
            self._paint_row(row)

    # ---------- row painting (zebra / playing / hover / sel) -----
    def _row_bg(self, row: int) -> QColor:
        return QColor(S.ROW_EVEN if row % 2 == 0 else S.ROW_ODD)

    def _paint_row(self, row: int) -> None:
        playing = row == self._playing_row
        selected = row in self._sel_rows
        lit = row == self._hover_row or selected
        bg = QColor(S.ROW_LIT) if lit else self._row_bg(row)
        bold_ui = bool(getattr(self, "_bold", False))
        for col in range(self.columnCount()):
            wi = self.item(row, col)
            if wi is None:
                continue
            wi.setBackground(bg)
            if playing:
                # global playing display (round 54 wording):
                # ▶/❚❚ + SUCCESS green everywhere (the NEW badge from
                # the delegate keeps unregistered state visible)
                wi.setForeground(QColor(S.SUCCESS))
            elif selected:
                wi.setForeground(QColor(S.ACCENT))
            elif col == 1 and self._unreg(row):
                # dropped, not yet in the Library → amber title
                wi.setForeground(QColor(S.ACCENT))
            else:
                wi.setForeground(QColor(S.TEXT if col in (1, 3)
                                         else S.TEXT_MED))
            if bold_ui and playing:
                f = QFont(self.font())
                f.setPixelSize(self._text_px)
                S.apply_ui_weight(f, True, emphasis=True)
                wi.setFont(f)
            elif wi.data(Qt.ItemDataRole.FontRole) is not None:
                wi.setData(Qt.ItemDataRole.FontRole, None)
        it = self.item(row, 0)
        if it is not None:
            want = str(row + 1)
            if it.text() != want:
                it.setText(want)

    def _resel_paint(self) -> None:
        new = {i.row() for i in self.selectedIndexes()}
        old, self._sel_rows = self._sel_rows, new
        for row in old - new:
            if row < self.rowCount():
                self._paint_row(row)
        for row in new - old:
            if row < self.rowCount():
                self._paint_row(row)

    def _set_mark_cursor(self, on: bool) -> None:
        if on == self._mark_cursor:
            return
        self._mark_cursor = on
        if on:
            from PySide6.QtGui import QCursor
            self.viewport().setCursor(
                QCursor(Qt.CursorShape.PointingHandCursor))
        else:
            self.viewport().unsetCursor()

    def eventFilter(self, obj, ev):  # noqa: N802
        from PySide6.QtCore import QEvent
        if obj is self.viewport():
            t = ev.type()
            if t in (QEvent.Type.MouseMove, QEvent.Type.HoverMove,
                     QEvent.Type.HoverEnter):
                idx = self.indexAt(ev.position().toPoint())
                self._set_hover(idx.row() if idx.isValid() else -1)
                self._set_mark_cursor(
                    bool(idx.isValid() and idx.column() == 0))
            elif t in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                self._set_hover(-1)
                self._set_mark_cursor(False)
            elif (t == QEvent.Type.MouseButtonPress
                  and ev.button() == Qt.MouseButton.LeftButton):
                idx = self.indexAt(ev.position().toPoint())
                if idx.isValid() and idx.column() == 0:
                    row = idx.row()
                    if 0 <= row < self.rowCount():
                        if row == self._playing_row:
                            self.player.toggle_pause()
                        else:
                            self.player.play_at(row)
                        ev.accept()
                        return True
            elif (t == QEvent.Type.MouseButtonDblClick
                  and ev.button() == Qt.MouseButton.LeftButton):
                idx = self.indexAt(ev.position().toPoint())
                if idx.isValid() and idx.column() == 0:
                    ev.accept()
                    return True
        return super().eventFilter(obj, ev)

    def _set_hover(self, row: int) -> None:
        if row == self._hover_row:
            return
        old, self._hover_row = self._hover_row, row
        for r in (old, row):
            if 0 <= r < self.rowCount():
                self._paint_row(r)
        self.viewport().update()

    # ---------- actions ----------
    def selected_items(self) -> list:
        """Payload compatible with the existing Add-to-Playlist
        flow (ref_json dicts)."""
        rows = sorted({i.row() for i in self.selectedIndexes()})
        return [ref.ref_json() for ref in
                (self.row_ref(r) for r in rows) if ref]

    def _dbl(self, idx) -> None:
        if idx.isValid():
            self.player.play_at(idx.row())

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        # Delete (Linux/PC) and Backspace (macOS Delete key) remove
        # selected rows from the live play queue (never touches files).
        if ev.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            rows = sorted({i.row() for i in self.selectedIndexes()})
            if rows:
                self.player.remove_queue(rows)
                ev.accept()
                return
        super().keyPressEvent(ev)

    def _menu(self, pos: QPoint) -> None:
        row = self.rowAt(pos.y())
        it0 = self.item(row, 0) if row >= 0 else None
        if it0 is not None and not it0.isSelected():
            self.selectRow(row)
        targets = self.selected_items()
        if not targets:
            return
        # round 30 lesson: run the action bodies AFTER menu.exec's
        # nested loop has closed (snapshot the selection now)
        sel_rows = sorted({i.row() for i in self.selectedIndexes()})
        menu = QMenu(self)
        a1 = menu.addAction("Play Now")
        a2 = menu.addAction("Remove from Queue")
        a3 = menu.addAction("Add to Library")
        has_unreg = any(self._unreg(r) for r in sel_rows)
        a3.setEnabled(has_unreg)
        a3.setToolTip("Add dropped unregistered tracks to your Music Folder")
        sub = menu.addMenu("Add to Playlist ▸")
        a1.triggered.connect(lambda: QTimer.singleShot(
            0, lambda: self._play_now_rows(sel_rows)))
        a2.triggered.connect(lambda: QTimer.singleShot(
            0, lambda: self.player.remove_queue(sel_rows)))
        a3.triggered.connect(lambda: QTimer.singleShot(
            0, lambda rows=list(sel_rows):
            self.addLibraryRequested.emit(rows)))
        for p in self._playlists():
            act = sub.addAction(p["name"])
            act.triggered.connect(
                lambda _c, name=p["name"]: QTimer.singleShot(
                    0, lambda n=name:
                    self.addPlaylistRequested.emit(n)))
        menu.exec(self.mapToGlobal(pos))

    def _play_now_rows(self, rows: list) -> None:
        if rows:
            self.player.play_at(rows[0])

    def _playlists(self) -> list:
        return list(self.db.list_playlists()) if self.db is not None else []

    # ---------- DnD: insertion line + exact-position insert ------
    def mimeData(self, items):  # noqa: N802
        # keep the base model format (internal D&D is rejected
        # without it — round 31) AND add a JSON payload carrying the
        # real TrackRef data for any receiver
        md = super().mimeData(items)
        if md is None:
            from PySide6.QtCore import QMimeData
            md = QMimeData()
        rows = sorted({i.row() for i in items})
        out = [self.row_ref(r) for r in rows if self.row_ref(r)]
        payload = json.dumps([r.ref_json() for r in out],
                             ensure_ascii=False)
        md.setText(payload)
        md.setData(MIME_TRACK, payload.encode())
        return md

    def startDrag(self, actions):  # noqa: N802
        self._drag_rows = sorted(
            {i.row() for i in self.selectedIndexes()})
        super().startDrag(actions)
        self._auto_scroll.stop()
        self._drag_rows = []
        self._clear_line()

    def _on_auto_scrolled(self, pos: QPoint) -> None:
        self._show_line(self._target_at(pos))

    def hideEvent(self, ev) -> None:  # noqa: N802
        self._auto_scroll.stop()
        super().hideEvent(ev)

    def _target_at(self, pos) -> int:
        """Insertion index (0..n) from the cursor Y: a point below
        a row's vertical center inserts AFTER that row, above it
        BEFORE that row; below/after the last row → append."""
        n = self.rowCount()
        idx = self.indexAt(pos)
        if not idx.isValid():
            if n and pos.y() >= self.rowViewportPosition(
                    n - 1) + self.rowHeight(n - 1) // 2:
                return n
            if n and pos.y() < self.rowViewportPosition(0):
                return 0
            return n
        row = idx.row()
        top = self.rowViewportPosition(row)
        return row + 1 if pos.y() > top + self.rowHeight(row) // 2 \
            else row

    def _show_line(self, target: int) -> None:
        n = self.rowCount()
        if n == 0:
            y = 0
        elif target >= n:
            y = self.rowViewportPosition(n - 1) + self.rowHeight(
                n - 1)
        else:
            y = self.rowViewportPosition(target)
        self._dropLine.setGeometry(
            0, max(0, y - 1), self.viewport().width(), 3)
        self._dropLine.raise_()
        self._dropLine.show()
        self._drop_target = target

    def _clear_line(self) -> None:
        self._dropLine.hide()
        self._drop_target = None

    def dragEnterEvent(self, ev):  # noqa: N802
        md = ev.mimeData()
        if self._drag_rows or md.hasFormat(MIME_TRACK):
            ev.acceptProposedAction()
            return
        if md.hasUrls():
            # external file/folder drag (real OS drags ALSO set
            # text/uri-list → hasText, so URLs decide first) —
            # let it bubble to the MainWindow handler (round 54)
            ev.ignore()
            return
        if md.hasText():
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragMoveEvent(self, ev):  # noqa: N802
        pos = ev.position().toPoint()
        self._show_line(self._target_at(pos))
        self._auto_scroll.update(pos)
        ev.acceptProposedAction()

    def dragLeaveEvent(self, ev):  # noqa: N802
        if not self._auto_scroll.on_drag_leave():
            self._clear_line()
        super().dragLeaveEvent(ev)

    def dropEvent(self, ev):  # noqa: N802
        self._auto_scroll.stop()
        target = self._drop_target
        if target is None:
            target = self._target_at(ev.position().toPoint())
        self._clear_line()
        if self._drag_rows and (ev.source() is self
                                or ev.source() is None):
            # reorder inside the queue — the playing track follows
            # its block (core API remaps the position pointer).
            # v1.5.1: accept as CopyAction (NOT MoveAction) so Qt's
            # QAbstractItemView::startDrag post-processing does NOT
            # run clearOrRemove() and blank out the source row after
            # move_queue_block() has already refreshed the table.
            self.player.move_queue_block(self._drag_rows, target)
            ev.setDropAction(Qt.DropAction.CopyAction)
            ev.accept()
            return
        text = ev.mimeData().text() if ev.mimeData().hasText() \
            else ""
        if not text:
            ev.ignore()
            return
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
        if not isinstance(payload, list):
            ev.ignore()
            return
        refs = []
        for d in payload:
            if isinstance(d, dict):
                refs.append(TrackRef.from_json(d))
        if refs:
            self.player.insert_queue(target, refs)
            ev.setDropAction(Qt.DropAction.CopyAction)
            ev.accept()

    # ---------- apply display spec (100% fixed + Bold Text) ------
    def apply_spec(self, spec_or_px) -> None:
        if hasattr(spec_or_px, "font"):
            self.font_px = int(spec_or_px.font)
            self._bold = bool(getattr(spec_or_px, "bold_ui", False))
        else:
            self.font_px = int(spec_or_px)
        self._text_px = max(10, self.font_px + 2)
        self.verticalHeader().setDefaultSectionSize(self._row_height())
        self.setColumnWidth(0, max(48, int(self._text_px * 3.8)))
        self.setColumnWidth(3, int(self._text_px * 4.6))
        for row in range(self.rowCount()):
            self._paint_row(row)
        self.viewport().update()


class QueuePanel(QFrame):
    """Right drawer: header (PLAY QUEUE + counts + Clear / Save…)
    and the live queue list. The window manager (MainWindow) sets
    the geometry — the panel never enters the main layout, so the
    library view stays visible beside it (user spec)."""

    saveRequested = Signal()
    infoChanged = Signal(str)          # header count text

    def __init__(self, player, db, spec, parent=None):
        super().__init__(parent)
        self.player = player
        self.db = db
        self.spec = spec
        self.setObjectName("queuePanel")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(int(spec.font * 0.8),
                              int(spec.font * 0.8),
                              int(spec.font * 0.8),
                              int(spec.font * 0.8))
        lay.setSpacing(int(spec.font * 0.5))
        self.cap = QLabel("PLAY QUEUE")
        self.cap.setObjectName("queueCap")
        lay.addWidget(self.cap)
        row = QHBoxLayout()
        row.setSpacing(int(spec.font * 0.6))
        self.lblInfo = QLabel("empty")
        self.lblInfo.setObjectName("queueInfo")
        self.btnClear = QPushButton("Clear")
        self.btnClear.setObjectName("btnQueueClear")
        self.btnClear.setProperty("cls", "danger")
        self.btnClear.setToolTip("Clear the play queue")
        self.btnSave = QPushButton("Save…")
        self.btnSave.setObjectName("btnQueueSave")
        self.btnSave.setToolTip(
            "Save the current queue as a new playlist")
        # round 54: register dropped (unregistered) songs into the
        # Library — pulses in ACCENT while any unregistered item is
        # queued, calm default style when none remain
        self.btnAddLib = QPushButton("Add to Library")
        self.btnAddLib.setObjectName("btnQueueAddLib")
        self.btnAddLib.setToolTip(
            "Add unregistered tracks in the queue to your Music Folder")
        self._lib_needs = False
        self._lib_phase = 0.0
        self._libTimer = QTimer(self)
        self._libTimer.setInterval(50)
        self._libTimer.timeout.connect(self._lib_pulse_tick)
        row.addWidget(self.lblInfo)
        row.addStretch(1)
        row.addWidget(self.btnAddLib)
        row.addWidget(self.btnClear)
        row.addWidget(self.btnSave)
        lay.addLayout(row)
        self.table = QueueTable(player, db, spec.font,
                                        self)
        lay.addWidget(self.table, 1)
        # batch-3: while the drawer is CLOSED every queueChanged used
        # to rebuild the full table anyway (invisible work, worst on
        # huge queues + during drops). Now changes only set _dirty;
        # the single rebuild + the unregistered-attention pulse
        # restart happen together in showEvent().
        self._dirty = False
        # live refresh: every queue mutation emits queueChanged,
        # playStarted/trackChanged mark the active row immediately, and
        # natural end / STOP clears the playing-row color via
        # stateChanged("stopped").
        player.queueChanged.connect(self.refresh)
        player.playStarted.connect(self._mark_playing)
        player.trackChanged.connect(self._on_track)
        player.stateChanged.connect(self._on_state)
        self.btnClear.clicked.connect(self._clear)
        self.btnSave.clicked.connect(self.saveRequested.emit)

    # ---------- Add to Library attention pulse (round 54) ---------
    def _lib_attention(self) -> bool:
        try:
            return any(getattr(r, "is_unregistered", False)
                       for r in self.player.queue)
        except RuntimeError:
            return False

    def refresh_attention(self) -> None:
        try:
            needs = self._lib_attention()
        except RuntimeError:
            return
        if needs == self._lib_needs:
            if needs and self.isVisible():
                if not self._libTimer.isActive():
                    self._libTimer.start()
                self._lib_pulse_tick()
            return
        self._lib_needs = needs
        if needs:
            if self.isVisible():
                self._libTimer.start()
                self._lib_pulse_tick()
        else:
            self._libTimer.stop()
            try:
                self.btnAddLib.setStyleSheet("")
            except RuntimeError:
                return

    def _lib_pulse_tick(self) -> None:
        try:
            if not self.isVisible():
                return
        except RuntimeError:
            return
        # smooth slow pulse: ~4 s full cycle (50 ms ticks)
        self._lib_phase = (self._lib_phase + 0.05) % (2 * math.pi)
        k = 0.5 + 0.5 * math.sin(self._lib_phase)
        a_bg = 0.06 + 0.26 * k
        a_bd = 0.35 + 0.65 * k
        try:
            self.btnAddLib.setStyleSheet(
                "QPushButton#btnQueueAddLib {"
                f" background: rgba(212,163,89,{a_bg:.3f});"
                f" border: 1px solid rgba(212,163,89,{a_bd:.3f});"
                f" color: {S.ACCENT}; }}")
        except RuntimeError:
            self._libTimer.stop()

    def _clear(self) -> None:
        self.player.clear_queue()

    def _on_track(self, _ref) -> None:
        self._mark_playing()

    def _on_state(self, state: str) -> None:
        if state == "stopped":
            self._mark_playing(stopped=True, paused=False)
        elif state == "paused":
            self._mark_playing(stopped=False, paused=True)
        elif state == "playing":
            self._mark_playing(stopped=False, paused=False)

    def _mark_playing(self, stopped: bool = False,
                      paused: bool | None = None) -> None:
        cur = -1 if stopped else self.player.active_queue_index()
        is_p = (False if cur < 0 else
                (self.player.is_paused() if paused is None
                 else bool(paused)))
        if not self.isVisible():
            self.table._playing_row = cur
            self.table._paused = is_p
            self._dirty = True
            return
        self.table._playing_row = cur
        self.table._paused = is_p
        for row in range(self.table.rowCount()):
            self.table._paint_row(row)
        self.table.viewport().update()
        self._info()

    def _info(self) -> None:
        q = self.player.queue
        if not q:
            self.lblInfo.setText("empty")
            return
        total = sum(float(r.duration or 0) for r in q)
        self.lblInfo.setText(
            f"{len(q)} tracks • {_fmt_dur(total)}")

    def refresh(self) -> None:
        if not self.isVisible():
            # closed drawer: remember, rebuild once on showEvent
            self._dirty = True
            return
        self._dirty = False
        self.table.refresh()
        self._info()
        self.refresh_attention()

    def apply_spec(self, spec) -> None:
        self.spec = spec
        m = int(spec.font * 0.8)
        self.layout().setContentsMargins(m, m, m, m)
        self.table.apply_spec(spec)
        self.refresh()

    def panel_width(self, win_w: int) -> int:
        # ~1/3 of the window (the user asked for 32–35%)
        return max(320, int(win_w * 0.34))

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        QTimer.singleShot(0, self.refresh)

    def hideEvent(self, ev) -> None:  # noqa: N802
        self._libTimer.stop()
        super().hideEvent(ev)
