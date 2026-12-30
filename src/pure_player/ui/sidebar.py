"""Left sidebar: LIBRARY / SOURCES nav + PLAYLISTS with drag-drop
acceptance and right-click rename/delete (DESIGN.md §2-B)."""
from __future__ import annotations

import json
import sqlite3

from PySide6.QtCore import QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QIcon, QPalette, QPen
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pure_player.ui import icons, inputs
from pure_player.ui import styles as S

MIME_TRACK = "application/x-pure-track"
MIME_ALBUM = "application/x-pure-album"


class _DropRowDelegate(QStyledItemDelegate):
    """Round 30 + v1.5.1a: while a track drag hovers a playlist row,
    paint ONLY that exact drop-target row with the amber tint + frame.
    Other rows suppress hover styling during a drag so non-target
    playlists never turn amber."""

    def paint(self, painter, opt, index):  # noqa: N802
        lst = self.parent()
        drop_row = getattr(lst, "_drop_row", -1)
        if drop_row == index.row():
            painter.save()
            painter.fillRect(opt.rect, QColor(S.ACCENT_TINT))
            painter.setPen(QPen(QColor(S.ACCENT), 1))
            painter.drawRect(opt.rect.adjusted(0, 0, -1, -1))
            opt2 = QStyleOptionViewItem(opt)
            opt2.state &= ~QStyle.StateFlag.State_MouseOver
            opt2.palette.setColor(
                QPalette.ColorRole.Text, QColor(S.ACCENT))
            super().paint(painter, opt2, index)
            painter.restore()
            return
        if drop_row >= 0 and (opt.state & QStyle.StateFlag.State_MouseOver):
            opt2 = QStyleOptionViewItem(opt)
            opt2.state &= ~QStyle.StateFlag.State_MouseOver
            super().paint(painter, opt2, index)
            return
        super().paint(painter, opt, index)


class PlaylistList(QListWidget):
    """Accepts track/album drops from library views."""

    itemsDropped = Signal(int, list)     # playlist_id, item dicts
    playlistSelected = Signal(int)
    playlistRenamed = Signal()
    playlistDeleted = Signal(int)
    exportRequested = Signal(int)        # round 32: m3u8 export
    importRequested = Signal()           # v1.5.1: m3u8/m3u import
    noticeRequested = Signal(str)        # batch-3: user notices for
    #   failures the list itself cannot display (duplicate name…)

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.db = db
        self.setObjectName("playlistList")
        self.setAcceptDrops(True)
        self.setDragEnabled(False)
        self._drop_row = -1
        self.setItemDelegate(_DropRowDelegate(self))
        self.itemClicked.connect(
            lambda it: self.playlistSelected.emit(
                it.data(Qt.ItemDataRole.UserRole)))
        self.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._menu)

    def refresh(self) -> None:
        # measured bug (round 30): keeping the currentItem object and
        # touching it after clear() raised "Internal C++ object
        # already deleted" mid-loop → the list stayed half-built, i.e.
        # the other playlists appeared to vanish after "Add to
        # Playlist". Re-resolving the pid as an int before clear()
        # keeps the rebuild from ever breaking.
        cur_pid = None
        cur = self.currentItem()
        if cur is not None:
            cur_pid = cur.data(Qt.ItemDataRole.UserRole)
        self.clear()
        for p in self.db.list_playlists():
            it = QListWidgetItem(
                f"♪  {p['name']}  ({p['n']})")
            it.setData(Qt.ItemDataRole.UserRole, p["id"])
            self.addItem(it)
            if cur_pid is not None and cur_pid == p["id"]:
                self.setCurrentItem(it)

    def _drop_payload(self, event) -> list:
        md = event.mimeData()
        out = []
        if md.hasText():
            txt = md.text()
            try:
                data = json.loads(txt)
            except ValueError:
                return out
            # batch-3: only track-dict payloads are items. A plain
            # JSON string / number / list of non-dicts (foreign app,
            # or our own MIME when malformed) used to be stored as
            # "items" and crashed the playlist page later.
            if isinstance(data, dict):
                out.append(data)
            elif isinstance(data, list):
                out.extend(d for d in data if isinstance(d, dict))
        return out

    def dragEnterEvent(self, ev) -> None:  # noqa: N802
        md = ev.mimeData()
        if md.hasUrls() and not md.hasFormat(MIME_TRACK):
            # external file drop anywhere → MainWindow owns it
            # (round 54 whole-window D&D)
            ev.ignore()
            return
        if md.hasText() or md.hasFormat(MIME_TRACK):
            # v1.5.1a: never call setCurrentItem() during a drag —
            # doing so turned whichever playlist the cursor first
            # touched (or item 0 over blank space) amber/selected and
            # left it amber after moving to the real target.
            it = self.itemAt(ev.position().toPoint())
            self._set_drop_row(self.row(it) if it is not None else -1)
            ev.acceptProposedAction()

    def _set_drop_row(self, row: int) -> None:
        if row != self._drop_row:
            self._drop_row = row
            self.viewport().update()

    def dragMoveEvent(self, ev) -> None:  # noqa: N802
        # round 30 + v1.5.1a: highlight ONLY the playlist row directly
        # under the cursor; ignore blank space so non-target rows never
        # highlight or receive accidental drops.
        it = self.itemAt(ev.position().toPoint())
        self._set_drop_row(self.row(it) if it is not None else -1)
        if it is not None:
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragLeaveEvent(self, ev) -> None:  # noqa: N802
        self._set_drop_row(-1)
        ev.accept()

    def dropEvent(self, ev) -> None:  # noqa: N802
        items = self._drop_payload(ev)
        if 0 <= self._drop_row < self.count():
            it = self.item(self._drop_row)
        else:
            it = self.itemAt(ev.position().toPoint())
        self._set_drop_row(-1)
        if it and items:
            pid = it.data(Qt.ItemDataRole.UserRole)
            self.itemsDropped.emit(pid, items)
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def _menu(self, pos) -> None:
        it = self.itemAt(pos)
        menu = QMenu(self)
        if not it:
            act_imp = QAction("Import Playlist…", self)
            act_imp.triggered.connect(
                lambda: QTimer.singleShot(0, self.importRequested.emit))
            menu.addAction(act_imp)
            menu.exec(self.mapToGlobal(pos))
            return
        pid = it.data(Qt.ItemDataRole.UserRole)
        act_play = QAction("Open Playlist", self)
        act_ren = QAction("Rename Playlist", self)
        act_del = QAction("Delete Playlist", self)
        act_exp = QAction("Export Playlist…", self)
        act_imp = QAction("Import Playlist…", self)
        act_play.triggered.connect(lambda: QTimer.singleShot(
            0, lambda: self.playlistSelected.emit(pid)))
        act_ren.triggered.connect(
            lambda: QTimer.singleShot(0, lambda: self._rename(pid)))
        act_del.triggered.connect(
            lambda: QTimer.singleShot(0, lambda: self.delete(
                pid)))
        act_exp.triggered.connect(
            lambda: QTimer.singleShot(
                0, lambda: self.exportRequested.emit(pid)))
        act_imp.triggered.connect(
            lambda: QTimer.singleShot(0, self.importRequested.emit))
        for a in (act_play, act_ren, act_del, act_exp, act_imp):
            menu.addAction(a)
        menu.exec(self.mapToGlobal(pos))

    def delete(self, pid: int) -> None:
        self.db.delete_playlist(pid)
        self._set_drop_row(-1)
        self.refresh()
        self.playlistDeleted.emit(pid)

    def _rename(self, pid: int, it=None) -> None:
        f = getattr(self.parent(), "_f", 13)
        text, ok = inputs.ask_text(self, f, "Rename Playlist",
                                   "Name:", self._name(pid))
        if ok and text.strip():
            try:
                self.db.rename_playlist(pid, text.strip())
            except sqlite3.IntegrityError:
                # playlists.name is UNIQUE — the old bare call let
                # the exception escape the queued slot (menu frozen,
                # no feedback). Name collision = friendly notice, the
                # playlist keeps its old name.
                self.refresh()
                self.noticeRequested.emit(
                    f"Another playlist is already named “{text.strip()}” "
                    "(not renamed)")
                return
            self.refresh()
            self.playlistRenamed.emit()

    def _name(self, pid: int) -> str:
        for p in self.db.list_playlists():
            if p["id"] == pid:
                return p["name"]
        return ""


class SearchEdit(QLineEdit):
    """Search field opened by the magnifier icon (user rule round
    25). Escape clears + closes it; every keystroke re-filters the
    library live (the window connects textChanged)."""

    def close_requested(self) -> None:
        return

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        from PySide6.QtCore import Qt as _Qt
        if ev.key() == _Qt.Key.Key_Escape:
            self.clear()
            self.close_requested()
            return
        super().keyPressEvent(ev)


class Sidebar(QWidget):
    navRequested = Signal(str)           # albums|artists|recent|
    #                       radio|capture|playlist:<id>
    newPlaylist = Signal()
    importPlaylist = Signal()            # v1.5.1: import .m3u8/.m3u
    searchChanged = Signal(str)          # live search (round 25)

    def __init__(self, db, parent=None):
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.db = db
        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)
        # Phase 2D-3 (サイドバー上部余白・LIBRARY見出し消失の根治):
        # 上部は own 固定構造 — 検索行（btnSearch の実寸）+ 固定
        # ギャップを _topPad が確保し、LIBRARY 見出しは常にその直下
        # に上詰め表示される。アルバムジャケット上端など右ページへ
        # の実測追従は一切行わない（macOS 実測: ビュー切替や Audio CD
        # / System Capture の非表示化で動的 pad が変動・失敗し、
        # LIBRARY が見出しごと押し出されたり隠れたりした）。
        self._f = 13
        self._topPad = QWidget()
        self._topPad.setFixedHeight(self._fixed_top_pad())
        # this spacer must never absorb leftover height — an explicit
        # (Fixed, Fixed) policy keeps the Q-row→LIBRARY spacing
        # exactly the fixed value, even when nav rows (Audio CD /
        # System Capture) are hidden.  Extra space stays pooled at
        # the bottom (tree/playlists stretch slots below it).
        self._topPad.setSizePolicy(QSizePolicy.Policy.Fixed,
                                   QSizePolicy.Policy.Fixed)
        lay.addWidget(self._topPad)

        # search row (NOT in the layout): the magnifier is placed at
        # the top of the reserved band by apply_nav_layout — its left
        # edge = the LIBRARY text's left edge (both from the same
        # spec: viewport left + the QSS item padding); the opened
        # field sits to its right
        self.btnSearch = QPushButton(self)
        self.btnSearch.setObjectName("btnSearch")
        self.btnSearch.setProperty("cls", "icon")
        self.btnSearch.setCheckable(True)
        self.btnSearch.setToolTip("Search (artists, albums, tracks)")
        self.btnSearch.clicked.connect(self._toggle_search)
        self.btnSearch.setGeometry(8, 4, 30, 30)
        self.searchEdit = SearchEdit(self)
        self.searchEdit.setObjectName("sidebarSearch")
        self.searchEdit.setPlaceholderText("Search")
        self.searchEdit.setClearButtonEnabled(True)
        self.searchEdit.close_requested = self._close_search
        self.searchEdit.textChanged.connect(self.searchChanged)
        self.searchEdit.hide()

        self.tree = QTreeWidget()
        self.tree.setObjectName("navTree")
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(14)
        # no branch triangle on LIBRARY/SOURCES (round 25): the
        # top-level text then starts exactly at the viewport's left
        # edge + item padding, so the magnifier icon (placed at the
        # same x) and "LIBRARY" share one vertical line (user rule);
        # children keep their indentation via setIndentation.
        self.tree.setRootIsDecorated(False)
        # vector glyphs; the selected row is the flat SURFACE bar with
        # amber text via QSS item:selected — no border-left bar (it
        # provoked a palette-blue line at the row edge: Qt QSS quirk,
        # measured 2026-11-29). The icons stay grey.
        self._nav_icons = {
            "artists": icons.artists, "albums": icons.albums,
            "recent": icons.recent, "radio": icons.radio,
            "capture": icons.capture, "cd": icons.cd,
            # phase 3 (round 62): Favorite hierarchy shares the plain
            # album/radio glyphs; the section itself uses the same
            # heart as the jacket / radio-card toggles.
            "fav": icons.heart, "fav_albums": icons.albums,
            "fav_radio": icons.radio,
        }
        self._nav_icon_px = 20
        self._nav_widgets: dict = {}

        top = QTreeWidgetItem(["LIBRARY"])
        # v1.5.1: section headers (LIBRARY / SOURCES) must not be selectable
        top.setFlags(top.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        # round 36: the three section heads are one identical style —
        # the tree top-level text takes the base font (QSS global f px)
        # and is painted TEXT_DIM, matching the PLAYLISTS cap exactly
        top.setForeground(0, QColor(S.TEXT_DIM))
        for key, label in (("artists", "Artists"),
                           ("albums", "Albums"),
                           ("recent", "Recently Added")):
            c = QTreeWidgetItem([label])
            c.setData(0, Qt.ItemDataRole.UserRole, key)
            c.setIcon(0, QIcon(self._nav_icons[key](
                self._nav_icon_px, S.TEXT_DIM)))
            top.addChild(c)
            self._nav_widgets[key] = c
        self.tree.addTopLevelItem(top)

        # phase 3 (round 62): LIBRARY ▸ Favorite ▸ Albums / Internet
        # Radio. The heart icon matches the jacket / radio-card
        # toggles exactly; children stay visible like the other
        # library rows; clicking the parent itself resolves to the
        # favorite-albums view in MainWindow (never a dead click).
        fav = QTreeWidgetItem(["Favorite"])
        fav.setData(0, Qt.ItemDataRole.UserRole, "fav")
        fav.setIcon(0, QIcon(self._nav_icons["fav"](
            self._nav_icon_px, S.TEXT_DIM)))
        top.addChild(fav)
        self._nav_widgets["fav"] = fav
        for ckey, label in (("fav_albums", "Albums"),
                            ("fav_radio", "Internet Radio")):
            c = QTreeWidgetItem([label])
            c.setData(0, Qt.ItemDataRole.UserRole, ckey)
            c.setIcon(0, QIcon(self._nav_icons[ckey](
                self._nav_icon_px, S.TEXT_DIM)))
            fav.addChild(c)
            self._nav_widgets[ckey] = c

        src = QTreeWidgetItem(["SOURCES"])
        src.setFlags(src.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        src.setForeground(0, QColor(S.TEXT_DIM))
        for key, label in (("radio", "Internet Radio"),
                           ("capture", "System Capture"),
                           ("cd", "Audio CD")):
            c = QTreeWidgetItem([label])
            c.setData(0, Qt.ItemDataRole.UserRole, key)
            c.setIcon(0, QIcon(self._nav_icons[key](
                self._nav_icon_px, S.TEXT_DIM)))
            src.addChild(c)
            self._nav_widgets[key] = c
        self.tree.addTopLevelItem(src)
        self.tree.expandAll()
        self.tree.currentItemChanged.connect(self._nav)
        # round 33: clicking the ALREADY-current nav row emits no
        # currentItemChanged — the playlist→"Albums again" click did
        # nothing (user report). itemPressed fires for every press;
        # _cc_now marks the press whose selection already produced a
        # change-signal so the same press is never emitted twice.
        self._cc_now = None
        self.tree.itemPressed.connect(self._pressed)
        lay.addWidget(self.tree, 3)

        row = QHBoxLayout()
        row.setSpacing(4)
        cap = QLabel("PLAYLISTS")
        cap.setObjectName("sectionCap")   # styled identically to the
        # LIBRARY/SOURCES heads via QSS (round 36)
        self.btnNewPl = QPushButton("+New")
        self.btnNewPl.setObjectName("btnNewPlaylist")
        self.btnNewPl.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnNewPl.setToolTip("Create a new playlist")
        self.btnNewPl.setStyleSheet("padding: 2px 8px;")
        self.btnNewPl.clicked.connect(self.newPlaylist)
        self.btnImportPl = QPushButton("Import")
        self.btnImportPl.setObjectName("btnImportPlaylist")
        self.btnImportPl.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnImportPl.setToolTip("Import playlist (.m3u8 / .m3u)")
        self.btnImportPl.setStyleSheet("padding: 2px 8px;")
        self.btnImportPl.clicked.connect(self.importPlaylist)
        row.addWidget(cap)
        row.addStretch(1)
        row.addWidget(self.btnNewPl)
        row.addWidget(self.btnImportPl)
        lay.addLayout(row)

        self.playlists = PlaylistList(self.db)
        self.playlists.importRequested.connect(self.importPlaylist)
        lay.addWidget(self.playlists, 2)

    def _nav(self, cur, _prev) -> None:
        if cur is None:
            self._cc_now = None    # no current: next press always
            return                 # switches (round 33)
        key = cur.data(0, Qt.ItemDataRole.UserRole)
        if key:
            # mutual exclusion (round 33): the nav row and a
            # playlist row must never both look selected — the
            # currently shown view's entry alone carries the bar
            self.playlists.clearSelection()
            self.playlists.setCurrentItem(None)
            self._cc_now = str(key)
            self.navRequested.emit(str(key))

    def _pressed(self, item, _col) -> None:
        key = item.data(0, Qt.ItemDataRole.UserRole)
        if not key:
            return
        if self._cc_now == str(key):
            self._cc_now = None    # this press already emitted
            return
        self.playlists.clearSelection()
        self.playlists.setCurrentItem(None)
        self.navRequested.emit(str(key))

    def set_nav_label(self, key: str, text: str) -> None:
        """round 51: badge the Audio CD row with the disc album
        name when a disc is present ("" / unknown → plain label)."""
        it = self._nav_widgets.get(key)
        if it is not None:
            it.setText(0, text)

    def select_nav(self, key: str) -> None:
        """Programmatically select a nav entry (round 30: after a
        playlist delete the view must visibly move to Albums).
        round 62 (phase 3): favourites children are grandchildren —
        walk every depth so "fav_albums" / "fav_radio" resolve too."""
        def walk(it) -> bool:
            for j in range(it.childCount()):
                c = it.child(j)
                if c.data(0, Qt.ItemDataRole.UserRole) == key:
                    self.tree.setCurrentItem(c)
                    return True
                if walk(c):
                    return True
            return False

        walk(self.tree.invisibleRootItem())
        self._cc_now = None

    def sync_nav(self, key: str) -> None:
        """Visually sync sidebar highlight to ``key`` without re-emitting
        ``navRequested`` (used when MainWindow jumps programmatically, e.g.
        from PlayerBar album/artist/radio links or header shortcuts)."""
        if key == "playlist":
            return
        it = self._nav_widgets.get(key)
        if it is None:
            return
        self.playlists.blockSignals(True)
        try:
            self.playlists.clearSelection()
            self.playlists.setCurrentItem(None)
        finally:
            self.playlists.blockSignals(False)
        self.tree.blockSignals(True)
        try:
            parent = it.parent()
            while parent is not None:
                parent.setExpanded(True)
                parent = parent.parent()
            self.tree.setCurrentItem(it)
            it.setSelected(True)
        finally:
            self.tree.blockSignals(False)
        self._cc_now = None

    # ---------- search (round 25) ----------
    def _toggle_search(self) -> None:
        if self.searchEdit.isVisible():
            self._close_search()
        else:
            self._place_field()
            self.searchEdit.show()
            self.searchEdit.setFocus()

    def _close_search(self) -> None:
        self.searchEdit.clear()
        self.searchEdit.hide()
        self.btnSearch.setChecked(False)

    def _place_field(self) -> None:
        # the field opens to the RIGHT of the icon (user round 26:
        # a field under the icon covered the LIBRARY row — half the
        # row was hidden). The icon+field line stays on the
        # "Cover size" row, above the (padded-down) LIBRARY row.
        b = self.btnSearch.geometry()
        x = b.x() + b.width() + 6
        w = max(80, self.width() - x - 8)
        self.searchEdit.setGeometry(
            x, b.y() + (b.height()
                        - max(24, int(self._f * 2.0))) // 2,
            w, max(24, int(self._f * 2.0)))

    # ---------- Phase 2D-3: 上部固定構造 ----------

    def _nav_side_px(self) -> int:
        """拡大鏡ボタンの実寸（apply_spec の btnSearch と同一式）。"""
        return max(26, int(self._f * 1.8))

    def _fixed_top_pad(self) -> int:
        """_topPad の固定高さ = 検索行（拡大鏡ボタン実寸）+ 固定
        ギャップ。右ページ（アルバムジャケット等）の実測には一切
        依存しない — 画面切替や項目の非表示化でも Q〜LIBRARY 間の
        余白は常に同一。"""
        return self._nav_side_px() + max(10, int(self._f * 1.2))

    def apply_nav_layout(self) -> None:
        """Phase 2D-3: 拡大鏡を予約帯の先頭に固定配置し、tree の上に
        固定 pad を確保する。右ページ側の計測は一切行わない。
        冪等 — 変化が無ければレイアウト再計算をスキップする。"""
        changed = False
        pad = self._fixed_top_pad()
        if pad != self._topPad.height():
            self._topPad.setFixedHeight(pad)
            changed = True
        side = self._nav_side_px()
        vx = self.tree.viewport().mapTo(self, QPoint(0, 0)).x()
        want_x = vx + int(self._f * 0.35)
        cur_g = self.btnSearch.geometry()
        if (cur_g.x() != want_x or cur_g.y() != 8
                or cur_g.width() != side or cur_g.height() != side):
            self.btnSearch.setGeometry(want_x, 8, side, side)
            changed = True
        if changed:
            self.btnSearch.raise_()
            lay = self.layout()
            if lay is not None:
                lay.invalidate()
                lay.activate()
        if self.searchEdit.isVisible():
            self._place_field()

    def _nav_pad(self) -> int:
        return self._topPad.height()

    def refresh_playlists(self) -> None:
        self.playlists.refresh()

    def apply_spec(self, spec) -> None:
        self.setFixedWidth(spec.sidebar_w)
        self._f = spec.font
        self.tree.setMinimumHeight(int(220 * spec.factor))
        px = max(18, int(spec.font * 1.45))
        self._nav_icon_px = px
        side = max(26, int(spec.font * 1.8))
        self.btnSearch.setFixedSize(side, side)
        self.btnSearch.setIcon(QIcon(icons.search(
            int(side * 0.72), S.TEXT_DIM)))
        self.btnSearch.setIconSize(self.btnSearch.size())
        self.tree.setIconSize(QSize(px, px))

        def _walk_icons(parent_item) -> None:
            for idx in range(parent_item.childCount()):
                item = parent_item.child(idx)
                key = item.data(0, Qt.ItemDataRole.UserRole)
                fn = self._nav_icons.get(key)
                if fn is not None:
                    item.setIcon(0, QIcon(fn(px, S.TEXT_DIM)))
                _walk_icons(item)

        _walk_icons(self.tree.invisibleRootItem())
        # Phase 2D-3: the fixed top band follows the new scale —
        # magnifier size/position and the tree pad are re-asserted
        # from the same font-proportional constants (idempotent).
        self.apply_nav_layout()


