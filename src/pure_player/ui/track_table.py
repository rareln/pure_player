"""Track table widget, row background/play-mark delegate, and drag auto-scroller.

Extracted from ``library_view.py`` for modularity; all public symbols remain
re-exported from ``pure_player.ui.library_view`` for backward compatibility.
"""
from __future__ import annotations

import json
import os
import sys

from PySide6.QtCore import (
    QMimeData,
    QObject,
    QPoint,
    QPointF,
    QRect,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPolygonF,
)
from PySide6.QtWidgets import QAbstractItemView as QAI
from PySide6.QtWidgets import (
    QFrame,
    QHeaderView,
    QMenu,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
)

MIME_TRACK = "application/x-pure-track"


def _qmenu_cls():
    lv = sys.modules.get("pure_player.ui.library_view")
    return getattr(lv, "QMenu", QMenu) if lv is not None else QMenu


def _bitrate_text(it: dict) -> str:
    b = int(it.get("bitrate_kbps") or 0)
    if not b:
        bits = int(it.get("bits") or 0)
        rate = int(it.get("rate") or 0)
        ch = int(it.get("channels") or 0)
        if bits and rate and ch:
            b = int(bits * rate * ch / 1000)
    return f"{b} kbps" if b else "-"


def _file_type_text(it: dict) -> str:
    # user rule round 15: file discrimination → CueSheet/WAVE/Flac/MP3
    if int(it.get("is_image") or 0):
        return "CueSheet"
    kind = str(it.get("kind", ""))
    return {"wav": "WAVE", "flac": "Flac", "mp3": "MP3",
            "dsf": "DSF", "dff": "DFF", "radio": "Radio"}.get(
                kind, kind.upper() or "-")


HOVER_MARK_COLOR = "#B8C0D0"


def draw_play_pause_glyph(painter: QPainter, rect: QRect,
                          state: str, color: str,
                          font_px: int = 15) -> None:
    """Draw a crisp vector ▶ (playing/hover) or ❚❚ (paused) icon
    centered inside `rect` (shared across TrackTable, QueueTable,
    and EQUALIZER CURRENT QUEUE)."""
    if not state or not color:
        return
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    h = max(9.0, min(rect.height() * 0.44, float(font_px) * 0.72))
    cx = rect.x() + rect.width() / 2.0
    cy = rect.y() + rect.height() / 2.0
    if state == "paused":
        bw = max(2.2, h * 0.28)
        gap = max(2.0, h * 0.24)
        total_w = bw * 2.0 + gap
        x0 = cx - total_w / 2.0
        y0 = cy - h / 2.0
        r = min(1.0, bw * 0.35)
        painter.drawRoundedRect(
            int(round(x0)), int(round(y0)),
            int(round(bw)), int(round(h)), r, r)
        painter.drawRoundedRect(
            int(round(x0 + bw + gap)), int(round(y0)),
            int(round(bw)), int(round(h)), r, r)
    else:
        w = h * 0.86
        x0 = cx - w * 0.44
        tri = QPolygonF([
            QPointF(x0, cy - h / 2.0),
            QPointF(x0, cy + h / 2.0),
            QPointF(x0 + w, cy),
        ])
        path = QPainterPath()
        path.addPolygon(tri)
        painter.drawPath(path)
    painter.restore()


class RowBgDelegate(QStyledItemDelegate):
    """Paint the item's BackgroundRole brush first, then let the
    style draw text/selection on top. Without this, background
    colors set per item (striped rows / whole-row hover / selected
    row) are never rendered — measured on real xcb with the app
    QSS active, even after the `QTableView::item` rules were
    removed. (The view palette maps Selected to SURFACE+ACCENT, so
    the style layer agrees with our row colors.)

    round58 (user rule): columns listed in `pad_right_cols` are
    painted inside a rect shortened 10 px at the right — the
    right-aligned Time column keeps a visible gutter before the
    next column's text instead of the digits touching it.

    v1.6.2: when `mark_col` is set (col 0 on TrackTable / QueueTable),
    the cell is split into a fixed left glyph slot (vector ▶ / ❚❚) and
    a fixed right number slot so the track index never shifts horizontally
    across idle / hover / playing / paused states."""

    def __init__(self, parent=None, pad_right_cols=(),
                 mark_col: int | None = None):
        super().__init__(parent)
        self.pad_right_cols = tuple(pad_right_cols)
        self.mark_col = mark_col

    def _is_owner_playing(self, index) -> bool:
        owner = getattr(self, "table", None) or self.parent()
        fn = (getattr(owner, "is_playing_row", None)
              or getattr(owner, "_is_playing_row", None))
        if callable(fn):
            try:
                if fn(index.row()):
                    return True
            except Exception:
                pass
        return False

    def paint(self, painter, option, index):  # noqa: N802
        bg = index.data(Qt.ItemDataRole.BackgroundRole)
        if bg is not None:
            painter.save()
            painter.fillRect(option.rect, bg)
            painter.restore()
        if self.mark_col is not None and index.column() == self.mark_col:
            owner = getattr(self, "table", None) or self.parent()
            tpx = int(getattr(owner, "_text_px",
                              getattr(owner, "font_px", 15)) or 15)
            state, color = ("", "")
            fn = getattr(owner, "row_mark_state", None)
            if callable(fn):
                state, color = fn(index.row())
            r = option.rect
            mark_w = max(14, int(round(tpx * 1.15)))
            pad_l = 4
            if state and color:
                mrect = QRect(r.x() + pad_l, r.y(), mark_w, r.height())
                draw_play_pause_glyph(painter, mrect, state, color, tpx)
            num_text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
            trect = r.adjusted(pad_l + mark_w + 2, 0, -6, 0)
            painter.save()
            from pure_player.ui import styles as S
            f = QFont(option.font)
            f.setPixelSize(tpx)
            owner_bold = bool(getattr(owner, "_bold", False))
            if owner_bold:
                S.apply_ui_weight(
                    f, True, emphasis=self._is_owner_playing(index))
            painter.setFont(f)
            fg = index.data(Qt.ItemDataRole.ForegroundRole)
            if isinstance(fg, QBrush):
                painter.setPen(fg.color())
            elif isinstance(fg, QColor):
                painter.setPen(fg)
            else:
                painter.setPen(option.palette.text().color())
            painter.drawText(
                trect,
                int(Qt.AlignmentFlag.AlignRight
                    | Qt.AlignmentFlag.AlignVCenter),
                num_text)
            painter.restore()
            return
        playing = self._is_owner_playing(index)
        need_copy = (index.column() in self.pad_right_cols
                     or (playing and bool(option.state
                                          & QStyle.StateFlag.State_Selected)))
        if need_copy:
            opt = QStyleOptionViewItem(option)
            if index.column() in self.pad_right_cols:
                opt.rect = option.rect.adjusted(0, 0, -10, 0)
            if playing and (opt.state & QStyle.StateFlag.State_Selected):
                # v1.6.6: playing row keeps SUCCESS green across every
                # column even while selected (e.g. double-click to play),
                # while preserving the subtle row highlight background
                # painted above and keeping Qt's selection model intact.
                from PySide6.QtGui import QPalette as _QP

                from pure_player.ui import styles as S
                green = QColor(S.SUCCESS)
                for grp in (_QP.ColorGroup.Active, _QP.ColorGroup.Inactive):
                    opt.palette.setColor(
                        grp, _QP.ColorRole.HighlightedText, green)
                    opt.palette.setColor(grp, _QP.ColorRole.Text, green)
                opt.state &= ~QStyle.StateFlag.State_Selected
            super().paint(painter, opt, index)
            return
        super().paint(painter, option, index)


class _DragAutoScroller(QObject):
    """Gentle, speed-capped vertical auto-scroller during drag-and-drop.

    Shared by Playlist TrackTable and Play Queue QueueTable: when the
    drag cursor enters the top or bottom edge hot-zone of the viewport —
    or moves outside above/below the table frame while dragging — scrolls
    smoothly pixel-by-pixel without jumping too fast, and invokes
    `on_scrolled(pos)` after each step so the amber drop line stays locked
    to the exact row boundary under the cursor.
    """

    INTERVAL_MS = 30
    OUTSIDE_X_MARGIN = 48

    def __init__(self, table: QTableWidget, on_scrolled, on_stopped=None):
        super().__init__(table)
        self._table = table
        self._on_scrolled = on_scrolled
        self._on_stopped = on_stopped
        self._timer = QTimer(self)
        self._timer.setInterval(self.INTERVAL_MS)
        self._timer.timeout.connect(self._tick)
        self._pos: QPoint | None = None
        self._dir: int = 0       # -1 = up, +1 = down, 0 = idle
        self._step_px: int = 0
        self._outside: bool = False

    @staticmethod
    def _cursor_global_pos() -> QPoint:
        from PySide6.QtGui import QCursor
        return QCursor.pos()

    @staticmethod
    def _mouse_buttons():
        from PySide6.QtWidgets import QApplication
        return QApplication.mouseButtons()

    def _is_dragging(self) -> bool:
        if getattr(self._table, "_drag_rows", None):
            return True
        return bool(self._mouse_buttons() != Qt.MouseButton.NoButton)

    def _row_h(self) -> int:
        vh = self._table.verticalHeader()
        h = vh.defaultSectionSize() if vh is not None else 36
        return max(24, int(h or 36))

    def zone_px(self) -> int:
        vh = max(0, self._table.viewport().height())
        if vh <= 0:
            return 44
        raw = max(44, int(round(self._row_h() * 1.45)))
        return min(raw, max(24, vh // 3))

    def compute_step(self, pos_y: int) -> tuple[int, int]:
        """Return (direction, step_px) for viewport Y coordinate (including
        coordinates outside above y < 0 or below y > vh)."""
        vh = self._table.viewport().height()
        if vh <= 0:
            return (0, 0)
        zone = self.zone_px()
        vsb = self._table.verticalScrollBar()
        if vsb.maximum() <= vsb.minimum():
            return (0, 0)
        if pos_y < zone and vsb.value() > vsb.minimum():
            ratio = max(0.0, min(1.0, (zone - pos_y) / max(1, zone)))
            direction = -1
        elif pos_y > vh - zone and vsb.value() < vsb.maximum():
            ratio = max(0.0, min(1.0, (pos_y - (vh - zone)) / max(1, zone)))
            direction = 1
        else:
            return (0, 0)
        # Scale gently with row height (100%/150%/200%) and cap max speed
        # so dragging never shoots past the intended destination.
        sf = max(1.0, self._row_h() / 36.0)
        min_px = max(2.0, 2.0 * sf)
        max_px = max(8.0, 8.5 * sf)
        step = int(round(min_px + (max_px - min_px) * (ratio ** 1.6)))
        return (direction, max(1, step))

    def _clamped_pos(self, local: QPoint) -> QPoint:
        vp = self._table.viewport()
        vw = max(1, vp.width())
        vh = max(1, vp.height())
        return QPoint(
            max(0, min(vw - 1, local.x())),
            max(0, min(vh - 1, local.y())),
        )

    def update(self, pos: QPoint) -> None:
        self._outside = False
        self._pos = QPoint(pos)
        direction, step = self.compute_step(pos.y())
        self._dir = direction
        self._step_px = step
        if direction != 0:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def on_drag_leave(self) -> bool:
        """Keep auto-scrolling when the drag cursor moves outside above/below
        the viewport while staying horizontally aligned with the table.
        Returns True if scrolling continues outside; False if stopped."""
        if not self._table.isVisible() or not self._is_dragging():
            self.stop()
            return False
        vp = self._table.viewport()
        local = vp.mapFromGlobal(self._cursor_global_pos())
        vw = vp.width()
        if (local.x() < -self.OUTSIDE_X_MARGIN
                or local.x() > vw + self.OUTSIDE_X_MARGIN):
            self.stop()
            return False
        direction, step = self.compute_step(local.y())
        if direction == 0:
            self.stop()
            return False
        self._outside = True
        self._dir = direction
        self._step_px = step
        self._pos = self._clamped_pos(local)
        if not self._timer.isActive():
            self._timer.start()
        return True

    def stop(self, notify: bool = False) -> None:
        self._timer.stop()
        self._dir = 0
        self._step_px = 0
        self._pos = None
        self._outside = False
        if notify and callable(self._on_stopped):
            self._on_stopped()

    def is_active(self) -> bool:
        return self._timer.isActive()

    def _tick(self) -> None:
        if not self._table.isVisible():
            self.stop(notify=self._outside)
            return
        if self._outside:
            if not self._is_dragging():
                self.stop(notify=True)
                return
            vp = self._table.viewport()
            local = vp.mapFromGlobal(self._cursor_global_pos())
            if (local.x() < -self.OUTSIDE_X_MARGIN
                    or local.x() > vp.width() + self.OUTSIDE_X_MARGIN):
                self.stop(notify=True)
                return
            direction, step = self.compute_step(local.y())
            if direction == 0:
                self.stop(notify=True)
                return
            self._dir = direction
            self._step_px = step
            self._pos = self._clamped_pos(local)
        if self._dir == 0 or self._step_px <= 0:
            self.stop(notify=self._outside)
            return
        vsb = self._table.verticalScrollBar()
        old = vsb.value()
        new = max(vsb.minimum(),
                  min(vsb.maximum(), old + self._dir * self._step_px))
        if new == old:
            self.stop(notify=self._outside)
            return
        vsb.setValue(new)
        if self._pos is not None and callable(self._on_scrolled):
            self._on_scrolled(self._pos)


class TrackTable(QTableWidget):
    """Drag source + right-click actions + dbl-click play.

    Round 15: 8 columns (#,Title,Artist,AlbumTitle,Time,Format,
    Bitrate,FileType); Title/Artist/AlbumTitle share one default
    width; section boundaries are user-resizable and persist in
    settings ("track_col_widths") across restarts; optional manual
    alternating row colors (row0 dark, row1 gray …) so the table
    surface behind/under rows can stay SURFACE; the playing row gets
    a ▶ mark and full-row SUCCESS (#34D399) text.

    Round 30: in the PLAYLISTS view only, set_playlist_mode(True)
    adds a second numeric column: col0 = playback position 1,2,3…
    (renumbered immediately on every reorder) and col1 = the
    original track number from the metadata (never changes). Other
    views keep the single-column layout."""

    playRequested = Signal(list, int)     # item dicts, row
    pauseToggleRequested = Signal()       # v1.6.2: active row # click
    addQueueRequested = Signal(list)
    addPlaylistRequested = Signal(str)    # handled by main win
    removeRequested = Signal(list)        # row indices (playlist mode only)
    openGainRequested = Signal(str)
    editRipperRequested = Signal(str)

    COLS = ["# ", "Title", "Artist", "AlbumTitle", "Time",
            "Format", "Bitrate", "FileType"]
    COLS_PL = ["# ", "Trk", "Title", "Artist", "AlbumTitle",
               "Time", "Format", "Bitrate", "FileType"]
    # round 51 Audio CD view: # / Title / Artist / Time / Format /
    # Cache-state (the RAM LRU state of each CDDA track)
    COLS_CD = ["# ", "Title", "Artist", "Time", "Format", "Cache"]
    _FIX = {0: 4.2, 4: 4.6, 5: 10.2, 6: 6.8, 7: 7.4}
    _FIX_PL = {0: 3.8, 1: 3.4, 5: 4.6, 6: 10.2, 7: 6.8, 8: 7.4}
    # Format text is never elided/abbreviated (user rule) — the
    # column keeps the full "16bit/44.1kHz Stereo" on one line
    _FIX_CD = {0: 4.2, 3: 4.6, 4: 13.8, 5: 7.6}
    _TXT = {False: (1, 2, 3), True: (2, 3, 4)}

    def __init__(self, db=None, settings=None, font_px=13,
                 parent=None, width_key: str | None = None):
        self._pl_mode = False
        self._cd_mode = False
        self._custom_width_key = width_key
        self._headers = list(self.COLS)
        super().__init__(0, len(self._headers), parent)
        # one-line rows everywhere (measured: narrow columns wrapped
        # cell text and grew row heights — every column here has an
        # explicit width sized for its full text instead)
        self.setWordWrap(False)
        self.setObjectName("trackTable")
        self.db = db
        self.settings = settings
        self.font_px = font_px
        # Phase 2B (user rule): every song-list table reads +2px
        # larger.  The QSS bump lives in styles.py behind this very
        # property (QTableView[trackFont="up"]), so ONLY this class
        # grows — radio / queue / EQ-preset tables stay as they
        # were.  Rows and column widths below are computed from the
        # SAME _text_px, so nothing clips or crowds (no vertical
        # glyph cut, no tight rows).
        self._text_px = max(10, int(font_px) + 2)
        self.setProperty("trackFont", "up")
        self.items: list = []
        self._cells: list = []
        self._playing_id = 0
        self._playing_path = ""
        self._playing_start = 0
        self._playing_row_hint = -1
        self._paused = False
        self._alt = False
        self._hover_row = -1
        self._mark_cursor = False
        self._sel_rows: set = set()
        # PER-INSTANCE drag state (was a class attribute: two tables
        # — e.g. the playlist page and an inline album table — could
        # read each other's in-flight drag rows)
        self._drag_rows: list = []
        self._drop_target: int | None = None
        self._cols_done = False
        self._cols_load = False
        self._user_resized = False
        self._last_auto_w = 0
        self.setHorizontalHeaderLabels(list(self._headers))
        hdr = self.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        # v1.6.4: never auto-stretch the last section — Qt's stretchLastSection
        # inflated FileType/Cache to 700-1000px on wide windows, persisted that
        # inflated width via sectionResized, and forced permanent horizontal
        # scrollbars whenever the viewport narrowed or another column grew.
        hdr.setStretchLastSection(False)
        hdr.setMinimumSectionSize(32)
        hdr.sectionResized.connect(self._store_widths)
        hdr.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        hdr.customContextMenuRequested.connect(self._header_menu)
        self.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollMode(QAI.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAI.ScrollMode.ScrollPerPixel)
        self.setSelectionBehavior(
            QAI.SelectionBehavior.SelectRows)
        self.setSelectionMode(
            QAI.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAI.EditTrigger.NoEditTriggers)
        self.verticalHeader().setVisible(False)
        # v1.6.2: 1.2x row height (vertically centered text across all
        # song lists) sized from the +2px font metrics.
        self.verticalHeader().setDefaultSectionSize(self._row_height())
        self.setDragEnabled(True)
        self.setDragDropMode(QAI.DragDropMode.DragOnly)
        # measured: QTableWidget leaves showDropIndicator() True even
        # for DragOnly; make the non-reorderable views explicit
        # (only the playlist view enables it, see set_playlist_mode)
        self.setDropIndicatorShown(False)
        self.doubleClicked.connect(self._dbl)
        # row-wide hover highlight (QSS item:hover only paints the
        # hovered cell; the whole line must light up — round 20)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self.viewport().installEventFilter(self)
        self.itemSelectionChanged.connect(self._resel_paint)
        # context menu: connected ONCE (measured round 30: the old
        # hookup inside _set_hover meant the menu only existed after
        # a first real hover, and every hover change re-connected it)
        self.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)
        self.setItemDelegate(RowBgDelegate(self, mark_col=0))
        # round58 (user rule): Time columns (any column layout:
        # 8-col library, 9-col playlist, 6-col CD) read RIGHT with a
        # 10 px gutter — header labels and cells alike. Re-run on
        # every mode switch (setHorizontalHeaderLabels recreates
        # the header items with platform defaults).
        self._apply_header_align()
        # selection must read as the app palette (SURFACE + amber),
        # never the platform highlight blue (measured: #2e83c2)
        from PySide6.QtGui import QPalette as _QP

        from pure_player.ui import styles as S
        _pal = self.palette()
        for grp in (_QP.ColorGroup.Active, _QP.ColorGroup.Inactive):
            _pal.setColor(grp, _QP.ColorRole.Highlight,
                          QColor(S.ROW_LIT))
            _pal.setColor(grp, _QP.ColorRole.HighlightedText,
                          QColor(S.ACCENT))
        self.setPalette(_pal)
        # v1.5.1: bold 3px amber drop insertion line matching PLAY QUEUE
        # (replaces Qt's white default drop-indicator frame in playlists).
        self._dropLine = QFrame(self.viewport())
        self._dropLine.setObjectName("trackDropLine")
        self._dropLine.setFixedHeight(3)
        self._dropLine.setStyleSheet(
            f"background:{S.ACCENT}; border:none;")
        self._dropLine.hide()
        self._auto_scroll = _DragAutoScroller(
            self, self._on_auto_scrolled, on_stopped=self._clear_line)

    def _row_height(self) -> int:
        from pure_player.ui import styles as S
        tf = QFont()
        tf.setPixelSize(self._text_px)
        S.apply_ui_weight(tf, bool(getattr(self, "_bold", False)))
        return max(24, int(round((QFontMetrics(tf).height() + 8) * 1.2)))

    def apply_spec(self, spec) -> None:
        """Re-compute font metrics, 1.2x row height, and column widths when
        display settings (100% fixed + Bold Text) update."""
        new_f = int(spec.font)
        size_changed = (new_f != self.font_px)
        new_bold = bool(getattr(spec, "bold_ui", False))
        prev_bold = bool(getattr(self, "_bold", False))
        changed = size_changed or (new_bold != prev_bold)
        self.font_px = new_f
        self._bold = new_bold
        self._text_px = max(10, new_f + 2)
        self.verticalHeader().setDefaultSectionSize(self._row_height())
        if changed:
            if size_changed or not self._user_resized:
                self._cols_done = False
                self._last_auto_w = 0
                if self.isVisible() and self.viewport().width() >= 200:
                    self._apply_widths(self._default_widths())
        elif not self._cols_done and self.isVisible() and \
                self.viewport().width() >= 200:
            self._init_columns()
        self._paint_rows()
        self.viewport().update()

    def _resel_paint(self) -> None:
        rows = {i.row() for i in self.selectedIndexes()}
        stale = self._sel_rows
        self._sel_rows = rows
        for r in stale | rows:
            if 0 <= r < self.rowCount():
                self._paint_row(r)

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
                    if 0 <= row < len(self.items):
                        if self._is_playing_row(row):
                            self.pauseToggleRequested.emit()
                        else:
                            self.playRequested.emit(list(self.items), row)
                        ev.accept()
                        return True
            elif (t == QEvent.Type.MouseButtonDblClick
                  and ev.button() == Qt.MouseButton.LeftButton):
                idx = self.indexAt(ev.position().toPoint())
                if idx.isValid() and idx.column() == 0:
                    ev.accept()
                    return True
            elif t == QEvent.Type.Resize:
                self._on_viewport_resize()
        return super().eventFilter(obj, ev)

    def _set_hover(self, row: int) -> None:
        if row == self._hover_row:
            return
        old = self._hover_row
        self._hover_row = row
        for r in (old, row):
            if 0 <= r < self.rowCount():
                self._paint_row(r)
        self.viewport().update()

    # ---------- column widths (persist across restarts) ----------
    def set_playlist_mode(self, on: bool) -> None:
        """Round 30: playlist view = extra playback-position column.
        Rebuilding the header invalidates the persisted widths, so
        each mode keeps its own settings key."""
        on = bool(on)
        if on == self._pl_mode:
            return
        # v1.6.4: guard setColumnCount with _cols_load=True so Qt's
        # sectionResized during column-count changes never corrupts
        # track_col_widths_pl with stale 8-column widths.
        self._cols_load = True
        try:
            self._pl_mode = on
            self._headers = list(self.COLS_PL if on else self.COLS)
            self.setColumnCount(len(self._headers))
            self.setHorizontalHeaderLabels(list(self._headers))
            # v1.5.1: never show Qt's white frame drop indicator — playlist
            # reorder uses our custom 3px amber insertion line (_dropLine)
            # identical to PLAY QUEUE.
            self.setDropIndicatorShown(False)
            self._apply_header_align()
            self._cols_done = False
            self._user_resized = False
            self._last_auto_w = 0
        finally:
            self._cols_load = False
        if self.isVisible() and self.viewport().width() >= 200:
            self._init_columns()
        if self.items:
            self.set_items(self.items)

    def set_cd_mode(self, on: bool) -> None:
        """Round 51: Audio CD columns (#,Title,Artist,Time,Format,
        Cache).  Same mechanisms as the other views — zebra rows,
        full-row hover, green playing row, dbl-click full-list
        queueing; the player pipeline is shared, only columns are."""
        on = bool(on)
        if on == self._cd_mode:
            return
        self._cols_load = True
        try:
            self._cd_mode = on
            if on:
                self._pl_mode = False
            self._headers = list(self.COLS_CD if on else (
                self.COLS_PL if self._pl_mode else self.COLS))
            self.setColumnCount(len(self._headers))
            self.setHorizontalHeaderLabels(list(self._headers))
            self.setDropIndicatorShown(False)
            self._apply_header_align()
            self._cols_done = False
            self._user_resized = False
            self._last_auto_w = 0
        finally:
            self._cols_load = False
        if self.isVisible() and self.viewport().width() >= 200:
            self._init_columns()
        if self.items:
            self.set_items(self.items)

    def _width_key(self) -> str:
        if self._cd_mode:
            return "track_col_widths_cd"
        if self._pl_mode:
            return "track_col_widths_pl"
        if self._custom_width_key:
            return self._custom_width_key
        return "track_col_widths"

    def _fixed_map(self) -> dict[int, float]:
        return (self._FIX_CD if self._cd_mode else
                self._FIX_PL if self._pl_mode else self._FIX)

    def _stored_widths(self):
        if not self.settings:
            return None
        try:
            v = self.settings.get(self._width_key())
        except Exception:
            return None
        if not (isinstance(v, list) and len(v) == len(self._headers)):
            return None
        try:
            ws = [max(24, int(x)) for x in v]
        except (TypeError, ValueError):
            return None
        f = self._text_px
        min_c0 = max(44, int(f * 3.4))
        if ws and ws[0] < min_c0:
            ws[0] = min_c0
        # v1.6.4 migration guard 1: detect the legacy Playlist 1-column
        # shift corruption where Trk (col 1) was saved as >=120px and
        # AlbumTitle (col 4) as <=82px (old Time width).
        if (self._pl_mode and len(ws) == 9
                and ws[1] >= int(f * 8.0) and ws[4] <= int(f * 5.5)):
            self._clear_stored_widths()
            return None
        # v1.6.4 migration guard 2: legacy setStretchLastSection(True)
        # saved wildly inflated last-column widths (e.g. 400-1000px for
        # FileType / Cache).  Clamp only the corrupted last column back
        # to its natural fixed width so user-edited Title/Artist widths
        # survive while spurious horizontal scrollbars disappear.
        fixed_map = self._fixed_map()
        last_idx = len(ws) - 1
        if last_idx in fixed_map:
            def_last = max(30, int(f * fixed_map[last_idx]))
            if ws[last_idx] > max(int(def_last * 2.5), int(f * 16.0)):
                ws[last_idx] = def_last
                try:
                    self.settings.set(self._width_key(), list(ws))
                except Exception:
                    pass
        return ws

    def _clear_stored_widths(self) -> None:
        if not self.settings:
            return
        try:
            if hasattr(self.settings, "delete"):
                self.settings.delete(self._width_key())
            else:
                self.settings.set(self._width_key(), None)
        except Exception:
            pass

    def _default_widths(self, avail_w: int | None = None) -> list:
        # Phase 2B + v1.6.4: every fixed multiplier uses the table's ACTUAL
        # painted px (_text_px = font_px + 2).  Remaining viewport width is
        # distributed across the text columns so total width stays <= avail
        # (zero spurious horizontal scrollbar) unless the window itself is
        # too narrow to fit the minimum readable column widths.
        f = self._text_px
        fixed_map = self._fixed_map()
        fixed = {c: max(30, int(f * k))
                 for c, k in fixed_map.items()}
        others = sum(fixed.values())
        vp_w = avail_w if avail_w is not None else self.viewport().width()
        avail = vp_w if vp_w and vp_w >= 200 else 640
        txt_idx = ((1, 2) if self._cd_mode
                   else self._TXT[self._pl_mode])
        n_txt = max(1, len(txt_idx))
        min_txt = max(64, int(f * 5.0))
        rem = avail - others - 2
        each = rem // n_txt if rem >= min_txt * n_txt else min_txt
        w = [0] * len(self._headers)
        for c, v in fixed.items():
            w[c] = v
        # Title / Artist / AlbumTitle — one identical width (rule)
        for c in txt_idx:
            w[c] = each
        return w

    def _apply_widths(self, widths: list) -> None:
        self._cols_load = True
        try:
            for c, wv in enumerate(widths):
                self.setColumnWidth(c, wv)
            self._cols_done = True
            self._last_auto_w = self.viewport().width()
        finally:
            self._cols_load = False

    def _init_columns(self) -> None:
        stored = self._stored_widths()
        if stored is not None:
            self._user_resized = True
            self._apply_widths(stored)
        else:
            self._user_resized = False
            self._apply_widths(self._default_widths())

    def _on_viewport_resize(self) -> None:
        if self._cols_load:
            return
        vp_w = self.viewport().width()
        if vp_w < 200:
            return
        if not self._cols_done:
            self._init_columns()
            return
        # Plan B: until the user manually resizes a column, keep text columns
        # fitted cleanly to the current viewport width (tracks window resizes,
        # splitter drags, and vertical scrollbar appearance).
        if not self._user_resized and vp_w != self._last_auto_w:
            self._apply_widths(self._default_widths(vp_w))

    def _store_widths(self, *_a) -> None:
        if self._cols_load or not self._cols_done:
            return
        self._user_resized = True
        if not self.settings:
            return
        try:
            self.settings.set(
                self._width_key(),
                [self.columnWidth(c)
                 for c in range(len(self._headers))])
        except Exception:
            pass

    def reset_column_widths(self) -> None:
        """Reset columns to auto-fit the current viewport width and clear
        any manually saved widths for this view."""
        self._user_resized = False
        self._clear_stored_widths()
        vp_w = self.viewport().width()
        if vp_w >= 200:
            self._apply_widths(self._default_widths(vp_w))
        else:
            self._cols_done = False
            self._last_auto_w = 0

    def _header_menu(self, pos: QPoint) -> None:
        menu = _qmenu_cls()(self)
        act = menu.addAction("Reset Column Widths")
        act.triggered.connect(
            lambda: QTimer.singleShot(0, self.reset_column_widths))
        menu.exec(self.horizontalHeader().mapToGlobal(pos))

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        vp_w = self.viewport().width()
        if not self._cols_done:
            if vp_w >= 200:
                self._init_columns()
        elif not self._user_resized and vp_w >= 200 and vp_w != self._last_auto_w:
            self._apply_widths(self._default_widths(vp_w))

    def hideEvent(self, ev) -> None:  # noqa: N802
        self._auto_scroll.stop()
        super().hideEvent(ev)

    # ---------- alternating row colors + playing highlight ----------
    def set_alternate(self, on: bool) -> None:
        self._alt = bool(on)
        self._paint_rows()

    def set_playing(self, track_id, paused: bool | None = None,
                    ref=None, active_row: int | None = None) -> None:
        try:
            self._playing_id = int(track_id or 0)
        except (TypeError, ValueError):
            self._playing_id = 0
        if ref is not None:
            fp = str(getattr(ref, "file_path", "") or "")
            self._playing_path = os.path.normpath(fp) if fp else ""
            self._playing_start = int(getattr(ref, "start_sample", 0) or 0)
        elif not self._playing_id:
            self._playing_path = ""
            self._playing_start = 0
        if active_row is not None:
            self._playing_row_hint = int(active_row)
        elif not self._playing_id and not self._playing_path:
            self._playing_row_hint = -1
        if paused is not None:
            self._paused = bool(paused)
        elif not self._playing_id and not self._playing_path:
            self._paused = False
        self._paint_rows()
        self.viewport().update()

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)
        self._paint_rows()
        self.viewport().update()

    def _item_matches_active(self, it: dict) -> bool:
        tid = int(it.get("track_id") or 0)
        if self._playing_id != 0:
            return tid == self._playing_id
        if self._playing_path:
            fp = str(it.get("file_path") or "")
            if not fp:
                return False
            return (os.path.normpath(fp) == self._playing_path
                    and int(it.get("start_sample") or 0)
                    == self._playing_start)
        return False

    def _is_playing_row(self, row: int) -> bool:
        if not (0 <= row < len(self.items)):
            return False
        if self._playing_id == 0 and not self._playing_path:
            return False
        it = self.items[row]
        if (self._pl_mode and self._playing_row_hint >= 0
                and self._playing_row_hint < len(self.items)
                and self._item_matches_active(
                    self.items[self._playing_row_hint])):
            return row == self._playing_row_hint
        return self._item_matches_active(it)

    def row_mark_state(self, row: int) -> tuple[str, str]:
        """(glyph_state, color) for col 0's fixed left mark slot."""
        from pure_player.ui import styles as S
        if self._is_playing_row(row):
            return ("paused" if self._paused else "playing", S.SUCCESS)
        if row == self._hover_row:
            return ("hover", HOVER_MARK_COLOR)
        return ("", "")

    def _row_bg(self, row: int) -> QColor:
        from pure_player.ui import styles as S
        return QColor(S.ROW_EVEN if row % 2 == 0 else S.ROW_ODD)

    def _paint_rows(self) -> None:
        for row in range(self.rowCount()):
            self._paint_row(row)

    def _paint_row(self, row: int) -> None:
        from pure_player.ui import styles as S
        it = self.items[row] if row < len(self.items) else {}
        playing = self._is_playing_row(row)
        num = self._cells[row] if row < len(self._cells) else ""
        selected = row in self._sel_rows
        lit = row == self._hover_row or selected
        bg = QColor(S.ROW_LIT) if lit else self._row_bg(row)
        bold_ui = bool(getattr(self, "_bold", False))
        for col in range(self.columnCount()):
            wi = self.item(row, col)
            if wi is None:
                continue
            if col == 0 and wi.text() != num:
                wi.setText(num)
            if self._alt or lit:
                wi.setBackground(bg)
            elif wi.background() != QBrush():
                wi.setBackground(QBrush())
            if playing:
                wi.setForeground(QColor(S.SUCCESS))
            elif selected:
                wi.setForeground(QColor(S.ACCENT))
                wi.setData(Qt.ItemDataRole.BackgroundRole,
                           QColor(S.ROW_LIT))
            else:
                wi.setForeground(QColor(S.TEXT))
            if bold_ui and playing:
                f = QFont(self.font())
                f.setPixelSize(self._text_px)
                S.apply_ui_weight(f, True, emphasis=True)
                wi.setFont(f)
            elif wi.data(Qt.ItemDataRole.FontRole) is not None:
                wi.setData(Qt.ItemDataRole.FontRole, None)
            if (self._cd_mode and col == 5 and not playing
                    and not selected):
                cst = (it.get("_cache_state")
                       or ("cached" if it.get("_cached") else ""))
                if cst == "cached":
                    wi.setForeground(QColor(S.SUCCESS))
                elif cst == "loading":
                    wi.setForeground(QColor(S.ACCENT))
                else:
                    wi.setForeground(QColor(S.TEXT_DIM))

    def set_cached(self, idx: int, ok: bool | str) -> None:
        """Round 51: per-track RAM state in the Cache column of the
        CD table (● RAM green / … RAM amber / — dim).  Cheap single-row
        repaint; accepts bool (legacy) or 'cached' | 'loading' | ''."""
        if not (0 <= idx < len(self.items)):
            return
        it = self.items[idx]
        if isinstance(ok, bool):
            state = "cached" if ok else ""
        else:
            state = str(ok or "")
            if state not in ("cached", "loading"):
                state = ""
        prev = (it.get("_cache_state")
                or ("cached" if it.get("_cached") else ""))
        if prev == state:
            return
        it["_cached"] = (state == "cached")
        it["_cache_state"] = state
        if state == "cached":
            it["cache_state"] = "\u25cf RAM"
        elif state == "loading":
            it["cache_state"] = "\u2026 RAM"
        else:
            it["cache_state"] = "\u2014"
        wi = self.item(idx, 5)
        if wi is not None:
            wi.setText(it["cache_state"])
        self._paint_row(idx)

    def set_items(self, items: list) -> None:
        self._hover_row = -1
        self._sel_rows = set()
        self._set_mark_cursor(False)
        self.items = list(items)
        self.clearContents()
        self.setRowCount(len(items))
        self._cells = []
        tcols = self._time_cols()
        for row, it in enumerate(items):
            dur = it.get("duration", 0)
            raw = it.get("number")
            meta = str(raw).zfill(2) if raw else ""
            if self._pl_mode:
                # round 30: col0 = playback order (renumbered on
                # every reorder/reload), col1 = the ORIGINAL track
                # number from the metadata (kept as-is)
                num = str(row + 1)
                self._cells.append(num)
                cells = [num, meta,
                         it.get("title", ""),
                         it.get("performer", ""),
                         it.get("album", ""),
                         _fmt(dur), _fmts(it),
                         _bitrate_text(it), _file_type_text(it)]
            elif self._cd_mode:
                num = meta or str(row + 1).zfill(2)
                self._cells.append(num)
                cells = [num,
                         it.get("title", ""),
                         it.get("performer", ""),
                         _fmt(dur), _fmts(it),
                         it.get("cache_state", "")]
            else:
                num = meta or str(row + 1).zfill(2)
                self._cells.append(num)
                cells = [num,
                         it.get("title", ""),
                         it.get("performer", ""),
                         it.get("album", ""),
                         _fmt(dur), _fmts(it),
                         _bitrate_text(it), _file_type_text(it)]
            for col, text in enumerate(cells):
                wi = QTableWidgetItem(text)
                if col == 0:
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight
                        | Qt.AlignmentFlag.AlignVCenter)
                elif col == 1 and self._pl_mode:
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignCenter)
                elif col in tcols:
                    # round58 (user rule): Time right-aligned —
                    # the delegate adds the 10 px right gutter
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight
                        | Qt.AlignmentFlag.AlignVCenter)
                else:
                    wi.setTextAlignment(
                        Qt.AlignmentFlag.AlignLeft
                        | Qt.AlignmentFlag.AlignVCenter)
                self.setItem(row, col, wi)
        self._paint_rows()

    def _time_cols(self) -> tuple:
        """Indices of every current column layout named "Time"."""
        return tuple(i for i, h in enumerate(self._headers)
                     if str(h).strip() == "Time")

    def _apply_header_align(self) -> None:
        tcols = self._time_cols()
        for c in range(len(self._headers)):
            hi = self.horizontalHeaderItem(c)
            if hi is None:
                continue
            if c in tcols:
                hi.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight
                    | Qt.AlignmentFlag.AlignVCenter)
            else:
                hi.setTextAlignment(
                    Qt.AlignmentFlag.AlignLeft
                    | Qt.AlignmentFlag.AlignVCenter)
        d = self.itemDelegate()
        if isinstance(d, RowBgDelegate):
            d.pad_right_cols = tcols

    def mimeData(self, items):  # noqa: N802
        rows = sorted({i.row() for i in items})
        out = [self.items[r] for r in rows if r < len(self.items)]
        # measured fix (round 31): the base QTableWidget payload must
        # stay in the mime data. QAbstractItemView rejects its own
        # drag unless the model's internal format
        # ("application/x-qabstractitemmodeldatalist") is present —
        # with a fully custom payload the in-view reorder D&D never
        # got accepted. Keep it and ADD the JSON / app MIME used by
        # the sidebar playlist drop.
        md = super().mimeData(items)
        if md is None:          # empty selection -> base returns None
            md = QMimeData()
        md.setText(json.dumps(out, ensure_ascii=False))
        md.setData(MIME_TRACK, json.dumps(
            out, ensure_ascii=False).encode())
        return md

    def selected_items(self) -> list:
        rows = sorted({i.row() for i in
                       self.selectedIndexes()})
        return [self.items[r] for r in rows
                if r < len(self.items)]

    def select_rows(self, rows: list[int]) -> None:
        """Select a specific set of rows (used after playlist reorder)."""
        from PySide6.QtCore import QItemSelectionModel
        self.clearSelection()
        sm = self.selectionModel()
        if sm is None or self.columnCount() <= 0:
            return
        valid = [r for r in rows if 0 <= r < self.rowCount()]
        for r in valid:
            idx = self.model().index(r, 0)
            sm.select(
                idx,
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows)
        if valid:
            sm.setCurrentIndex(
                self.model().index(valid[0], 0),
                QItemSelectionModel.SelectionFlag.NoUpdate)

    drop_hook = None  # set per-instance by MainWindow (_pl_drop_hook)

    def startDrag(self, actions):  # noqa: N802
        self._drag_rows = sorted({i.row() for i in
                                  self.selectedIndexes()})
        super().startDrag(actions)
        # the drag has fully ended (dropped on the sidebar, cancelled
        # or dropped on self): no stale "internal move" state may
        # survive, otherwise a later external text-drop could be
        # misread as a reorder.
        self._auto_scroll.stop()
        self._drag_rows = []
        self._clear_line()

    def _on_auto_scrolled(self, pos: QPoint) -> None:
        if self.drop_hook:
            self._show_line(self._target_at(pos))

    def _target_at(self, pos) -> int:
        """Insertion boundary (0..n) matching QueueTable: above a row's
        vertical center inserts BEFORE it, below inserts AFTER it."""
        n = self.rowCount()
        if n <= 0:
            return 0
        row = self.rowAt(pos.y())
        if row < 0:
            if pos.y() < self.rowViewportPosition(0):
                return 0
            return n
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
        if not self.drop_hook:
            ev.ignore()
            return
        md = ev.mimeData()
        if self._drag_rows or md.hasFormat(MIME_TRACK):
            ev.acceptProposedAction()
            return
        if md.hasUrls():
            ev.ignore()
            return
        if md.hasText():
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragMoveEvent(self, ev):  # noqa: N802
        if not self.drop_hook:
            self._auto_scroll.stop()
            ev.ignore()
            return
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
        # round 31: real internal drops carry source() is self; but
        # QDropEvent.setSource does not exist in PySide6, and the
        # real-app drag flow must also work when we exercise it with
        # synthesized events (source None). _drag_rows is non-empty
        # only while THIS view's startDrag() is still blocked in the
        # drag exec, so it is a safe internal-move marker.
        internal = ev.source() is self or ev.source() is None
        if self.drop_hook and self._drag_rows and internal:
            self.drop_hook(list(self._drag_rows), target, None)
            # v1.5.1: accept as CopyAction so Qt's startDrag never
            # blanks out source rows via clearOrRemove().
            ev.setDropAction(Qt.DropAction.CopyAction)
            ev.accept()
        elif self.drop_hook and ev.mimeData().hasText():
            try:
                payload = json.loads(ev.mimeData().text())
            except ValueError:
                payload = None
            if (isinstance(payload, list)
                    and all(isinstance(x, dict) for x in payload)):
                self.drop_hook([], target, payload)
                ev.setDropAction(Qt.DropAction.CopyAction)
                ev.accept()

    def _dbl(self, idx) -> None:
        # measured fix (real GUI): the old code queued ONLY the
        # selected row → the queue held one track, so "up next"
        # could never happen and NEXT/PLAY appeared dead. Real
        # players queue the whole album/playlist view and start at
        # the double-clicked row.
        if not self.items:
            return
        row = idx.row() if idx.isValid() else 0
        row = max(0, min(row, len(self.items) - 1))
        self.playRequested.emit(list(self.items), row)

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        # Playlist mode only: Delete (Linux/PC) and Backspace (macOS delete
        # key) remove selected tracks from the playlist DB only (never touches
        # audio files on disk).
        if self._pl_mode and ev.key() in (
                Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            rows = sorted({i.row() for i in self.selectedIndexes()})
            if rows:
                self.removeRequested.emit(rows)
                ev.accept()
                return
        super().keyPressEvent(ev)

    def _menu(self, pos) -> None:
        row = self.rowAt(pos.y())
        if row >= 0 and self.item(row, 0) is not None \
                and not self.item(row, 0).isSelected():
            self.selectRow(row)
        if not self.selected_items():
            return
        # round 30: the action bodies run AFTER menu.exec() (and its
        # mouse grab) has returned — doing DB writes / list rebuilds
        # inside the nested exec loop left the menu painted on
        # screen and froze input. Selection is snapshotted now,
        # while the menu context is guaranteed.
        targets = self.selected_items()
        sel_rows = sorted({i.row() for i in
                           self.selectedIndexes()})
        menu = _qmenu_cls()(self)
        a1 = menu.addAction("Play Now")
        a2 = menu.addAction("Add to Queue")
        sub = menu.addMenu("Add to Playlist ▸")
        a1.triggered.connect(lambda: QTimer.singleShot(
            0, lambda: self._play_now(targets, sel_rows)))
        a2.triggered.connect(
            lambda: QTimer.singleShot(
                0, lambda: self.addQueueRequested.emit(targets)))
        for p in self._playlists():
            act = sub.addAction(p["name"])
            act.triggered.connect(
                lambda _c, name=p["name"], its=targets:
                QTimer.singleShot(
                    0, lambda: self.addPlaylistRequested.emit(
                        name)))
        if self._pl_mode:
            menu.addSeparator()
            a_rm = menu.addAction("Remove from Playlist")
            a_rm.triggered.connect(
                lambda _c=False, rows=list(sel_rows): QTimer.singleShot(
                    0, lambda: self.removeRequested.emit(rows)))
        menu.exec(self.mapToGlobal(pos))

    def _play_now(self, targets: list, sel_rows: list) -> None:
        if len(sel_rows) == 1 and self.items:
            # single selection → queue the whole list, start there
            self.playRequested.emit(list(self.items),
                                    sel_rows[0])
        else:
            self.playRequested.emit(list(targets), 0)

    def _playlists(self) -> list:
        return self.db.list_playlists() if self.db else []



def _fmt(sec: float) -> str:
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}"


def _fmt_total(sec: float) -> str:
    sec = max(0, int(round(sec or 0)))
    m, s = divmod(sec, 60)
    return f"{m}:{s:02d}"


def _fmts(it: dict) -> str:
    # full notation in every place (user rule 2026-11-29)
    from pure_player.core.models import dsd_name, pcm_text, rate_text
    kind = it.get("kind", "wav")
    if kind in ("dsf", "dff"):
        dsd = int(it.get("dsd_rate") or 0)
        return dsd_name(dsd) if dsd else "DSD"
    bits = int(it.get("bits") or 0)
    rate = int(it.get("rate") or 0)
    if bits > 0 and rate > 0:
        return pcm_text(bits, rate)
    if rate > 0:
        # Lossy formats (MP3 / M4A / AAC / OGG) have no integer bit depth
        return rate_text(rate)
    return "?"
