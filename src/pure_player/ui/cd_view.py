"""Audio CD page (round 51) — SOURCES ▸ Audio CD.

Same operation model as Internet Radio / System Capture: opened from
the sidebar, header segments inactive, and its track table is the
shared TrackTable (cd column mode) so zebra rows, full-row hover,
the green #34D399 playing line, double-click full-list queueing and
the bottom bar / COVER VIEW linkage are identical conventions.

Top bar: drive picker (local sr devices + registered remote CD
servers), + Add Remote CD…, Reload, Eject ⏏, "Search Metadata…"
(manual MusicBrainz release search dialog — round 52: picks album/
artist from a candidate list and applies titles + cover to the
loaded disc, cached per DiscID), "Share Drive on Network" (starts
the tiny HTTP API in core.cd_network).

Header card = jacket (or vinyl placeholder), album/artist, the
CDDA format badge, live RAM-preload progress (the player's real
cache state per track — ● RAM also while a track is being streamed
into RAM) and Play All.
"""
from __future__ import annotations

import sys

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from pure_player.core import cd_drive
from pure_player.ui import icons
from pure_player.ui import styles as S
from pure_player.ui.library_view import TrackTable, _fmt_total, load_cover


class CDPage(QWidget):
    playRequested = Signal(list, int)       # ref dicts, start row
    pauseToggleRequested = Signal()
    addQueueRequested = Signal(list)
    addPlaylistRequested = Signal(str)
    reloadRequested = Signal(str)           # drive id ("" = current)
    ejectRequested = Signal()
    shareToggled = Signal(bool)
    addRemoteRequested = Signal()
    removeRemoteRequested = Signal(str)     # selected remote base URL
    driveSelected = Signal(str)             # "" | local dev | base
    searchGoRequested = Signal(str, str)    # album, artist (round 52)
    applyMetaRequested = Signal(str)        # chosen release mbid

    def __init__(self, manager, settings, spec, parent=None, db=None):
        super().__init__(parent)
        self.setObjectName("cdPage")
        self.cdman = manager
        self.settings = settings
        self.spec = spec
        self.db = db
        self._disc: dict | None = None
        self._base = ""                     # selected remote base
        self._search_dlg = None             # Search Metadata… dlg
        self.setCursor(Qt.CursorShape.ArrowCursor)

        lay = QVBoxLayout(self)
        # design-finish round 1: unified page margins
        lay.setContentsMargins(*S.page_margins(spec))
        lay.setSpacing(8)

        # ---- top control bar -------------------------------------
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.drive = QComboBox()
        self.drive.setObjectName("cdDrive")
        bar.addWidget(self.drive, 3)
        self.btnAdd = QPushButton("+ Add Remote CD…")
        self.btnAdd.setObjectName("btnCdAdd")
        self.btnAdd.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bar.addWidget(self.btnAdd)
        self.btnRemove = QPushButton("Remove")
        self.btnRemove.setObjectName("btnCdRemove")
        self.btnRemove.setProperty("cls", "danger")
        self.btnRemove.setToolTip(
            "Remove the selected Remote CD server from the list")
        self.btnRemove.setVisible(False)
        bar.addWidget(self.btnRemove)
        self.btnReload = QPushButton("Reload")
        self.btnReload.setObjectName("btnCdReload")
        bar.addWidget(self.btnReload)
        self.btnEject = QPushButton("Eject ⏏")
        self.btnEject.setObjectName("btnCdEject")
        bar.addWidget(self.btnEject)
        self.btnSearch = QPushButton("Search Metadata…")
        self.btnSearch.setObjectName("btnCdSearch")
        self.btnSearch.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnSearch.setToolTip(
            "Search MusicBrainz by album/artist and apply titles "
            "and artwork to the current CD")
        bar.addWidget(self.btnSearch)
        self.share = QCheckBox("Share Drive on Network")
        self.share.setObjectName("cdShare")
        self.share.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        bar.addWidget(self.share)
        self._statusGap = QSpacerItem(
            max(20, int(spec.font * 1.6)), 0,
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        bar.addItem(self._statusGap)
        self.lblStatus = QLabel("")
        self.lblStatus.setObjectName("lblCdStatus")
        self.lblStatus.setMinimumWidth(max(100, int(spec.font * 8)))
        bar.addWidget(self.lblStatus, 1)
        lay.addLayout(bar)

        # ---- album header card ------------------------------------
        card = QFrame()
        card.setObjectName("cdHeaderCard")
        card.setProperty("cls", "card")
        card.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        cl = QHBoxLayout(card)
        cl.setContentsMargins(14, 12, 16, 12)
        cl.setSpacing(14)
        self.cover = QLabel()
        self.cover.setObjectName("cdCover")
        self.cover.setFixedSize(190, 190)
        self.cover.setAlignment(Qt.AlignmentFlag.AlignCenter)
        cl.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignVCenter)
        info = QVBoxLayout()
        info.setSpacing(5)
        self.lblAlbum = QLabel("No Audio CD")
        self.lblAlbum.setObjectName("cdAlbum")
        self.lblArtist = QLabel("")
        self.lblArtist.setObjectName("cdArtist")
        self.lblBadge = QLabel("")
        self.lblBadge.setObjectName("cdBadge")
        self.lblBadge.setProperty("cls", "mono")
        self.lblCache = QLabel("")
        self.lblCache.setObjectName("cdCache")
        info.addWidget(self.lblAlbum)
        info.addWidget(self.lblArtist)
        info.addSpacing(4)
        info.addWidget(self.lblBadge)
        self._cacheGap = QSpacerItem(
            0, max(14, int(round(spec.font * 1.15))),
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        info.addItem(self._cacheGap)
        info.addWidget(self.lblCache)
        info.addStretch(1)
        btns = QHBoxLayout()
        self.btnPlay = QPushButton("\u25b6 Play All")
        self.btnPlay.setObjectName("btnCdPlayAll")
        self.btnPlay.setEnabled(False)
        btns.addWidget(self.btnPlay)
        btns.addStretch(1)
        info.addLayout(btns)
        cl.addLayout(info, 1)
        lay.addWidget(card)

        # ---- track table (shared TrackTable, cd column mode) ------
        self.tracks = TrackTable(db, settings,
                                 font_px=int(spec.font))
        self.tracks.setObjectName("cdTracks")
        self.tracks.set_cd_mode(True)
        self.tracks.set_alternate(True)
        self.tracks.playRequested.connect(self.playRequested)
        self.tracks.pauseToggleRequested.connect(self.pauseToggleRequested)
        self.tracks.addQueueRequested.connect(self.addQueueRequested)
        self.tracks.addPlaylistRequested.connect(
            self.addPlaylistRequested)
        lay.addWidget(self.tracks, 1)

        self._empty = QLabel(
            "No Audio CD detected.\n\n"
            "Insert a CD and press Reload, or add a Remote CD "
            "server with + Add Remote CD…")
        self._empty.setObjectName("cdEmpty")
        self._empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty.setVisible(True)
        # the placeholder sits over the table area
        self._empty.setParent(self)

        self.drive.currentIndexChanged.connect(self._drive_picked)
        self.btnReload.clicked.connect(
            lambda: self.reloadRequested.emit(self._current_src()))
        self.btnEject.clicked.connect(self.ejectRequested)
        self.btnSearch.clicked.connect(self._open_search)
        self.share.toggled.connect(self.shareToggled)
        self.btnAdd.clicked.connect(self.addRemoteRequested)
        self.btnRemove.clicked.connect(self._remove_remote)
        self.btnPlay.clicked.connect(self._play_all)
        self.btnSearch.setEnabled(False)
        self.apply_spec(spec)

    # ---------- helpers ----------
    def _current_src(self) -> str:
        data = self.drive.currentData()
        return "" if data is None else str(data)

    def _sync_remote_btn(self) -> None:
        src = self._current_src()
        self.btnRemove.setVisible(src.startswith(("http://", "https://")))

    def _remove_remote(self) -> None:
        src = self._current_src()
        if src.startswith(("http://", "https://")):
            self.removeRemoteRequested.emit(src)

    def _drive_picked(self, _i) -> None:
        src = self._current_src()
        self._base = "" if src.startswith("/") else src
        self._sync_remote_btn()
        self.driveSelected.emit(src)

    def rebuild_drives(self, remotes: list, current: str = "",
                       drives: list | None = None) -> None:
        """combo = local sr devices + registered remote servers.
        Passing pre-detected `drives` avoids blocking the GUI thread on
        macOS drutil / Linux sysfs during page switches."""
        drv_list = (cd_drive.detect_drives() if drives is None
                    else list(drives))
        if (current and current.startswith("/")
                and not any(dev == current for dev, _ in drv_list)):
            drv_list.append((current, current))
        has_disc = bool(getattr(self.cdman, "disc", None) or self._disc)
        sig = (tuple(drv_list), tuple(remotes), str(current or ""), has_disc)
        if getattr(self, "_last_drives_sig", None) == sig:
            return
        self._last_drives_sig = sig
        self.drive.blockSignals(True)
        self.drive.clear()
        self.drive.addItem("— no drive —", "")
        for dev, model in drv_list:
            self.drive.addItem(f"{dev}  ({model})", dev)
        for base in remotes:
            self.drive.addItem(f"Remote — {base}", base)
        for i in range(self.drive.count()):
            if current and self.drive.itemData(i) == current:
                self.drive.setCurrentIndex(i)
                break
        else:
            current = ""  # re-enter block semantics (kept readable)
            # round 51: a disc is loaded but the user never picked
            # an explicit source → show the local drive that answers
            # it (the placeholder made the loaded disc look empty)
            if (getattr(self.cdman, "disc", None)
                    or self._disc):
                for i in range(self.drive.count()):
                    d = self.drive.itemData(i)
                    if isinstance(d, str) and d.startswith("/"):
                        self.drive.setCurrentIndex(i)
                        break
        self.drive.blockSignals(False)
        self._sync_remote_btn()

    def selected_items(self) -> list:
        # the shared _add_to_named_playlist reads sender().selected_items
        return self.tracks.selected_items()

    def _play_all(self) -> None:
        if not self._disc:
            return
        items = self.tracks.items
        if items:
            self.playRequested.emit(list(items), 0)

    # ---------- Search Metadata… (round 52) ----------
    def search_dialog(self):
        if self._search_dlg is None:
            self._search_dlg = CdSearchDialog(self, self.spec)
            self._search_dlg.goRequested.connect(
                self.searchGoRequested)
            self._search_dlg.applyRequested.connect(
                self.applyMetaRequested)
        return self._search_dlg

    def _open_search(self) -> None:
        if not self._disc:
            self.set_status("no disc loaded to search for")
            return
        dlg = self.search_dialog()
        if not dlg.edAlbum.text().strip() \
                and not dlg.edArtist.text().strip():
            # seed the fields with whatever the disc currently says
            dlg.edAlbum.setText((self._disc.get("album")
                                 or "").replace("Audio CD", ""))
            dlg.edArtist.setText(self._disc.get("artist") or "")
        dlg.set_info("")
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        from pure_player.ui import inputs
        inputs.reset_button_hover(self.btnSearch)

    def set_search_results(self, rows) -> None:
        self.search_dialog().set_results(rows or [])

    def set_search_info(self, msg: str) -> None:
        self.search_dialog().set_info(msg)

    # ---------- content ----------
    def set_status(self, text: str) -> None:
        self.lblStatus.setText(text)

    def current_base(self) -> str:
        """remote base of the shown disc ("" = local)."""
        return self._base

    def set_disc(self, disc: dict | None, base: str = "") -> None:
        prev_id = (self._disc or {}).get("discid", "")
        new_id = (disc or {}).get("discid", "")
        self._disc = disc
        self._base = base
        self._last_cache_sig = None
        if self._search_dlg is not None and (not disc or new_id != prev_id):
            self._search_dlg.edAlbum.clear()
            self._search_dlg.edArtist.clear()
            self._search_dlg.set_results([])
            self._search_dlg.set_info("")
        if not disc:
            self.cover.setPixmap(icons.vinyl(190))
            self.lblAlbum.setText("No Audio CD")
            self.lblArtist.setText("")
            self.lblBadge.setText("")
            self.lblCache.setText("")
            self.btnPlay.setEnabled(False)
            self.btnSearch.setEnabled(False)
            self.tracks.set_items([])
            self._sync_empty()
            return
        px = 190
        cov = disc.get("cover_path", "")
        if cov:
            from pure_player.ui.library_view import clear_cover_cache
            clear_cover_cache()
        pm = load_cover(cov, px)
        self.cover.setPixmap(pm if pm is not None and
                             not pm.isNull() else icons.vinyl(px))
        self.lblAlbum.setText(disc.get("album") or "Audio CD")
        self.lblArtist.setText(disc.get("artist") or "")
        tracks = disc.get("tracks", [])
        total_sec = float(disc.get("total") or 0.0)
        if total_sec <= 0.0:
            total_sec = sum(float(t.get("length") or 0.0) for t in tracks)
        total_part = (f" / {_fmt_total(total_sec)} total time"
                      if total_sec > 0.0 else "")
        self.lblBadge.setText(
            f"CDDA • 16bit/44.1kHz Stereo  "
            f"({len(tracks)} tracks{total_part})")
        self.btnPlay.setEnabled(bool(tracks))
        self.btnSearch.setEnabled(True)
        refs = []
        for t in tracks:
            ref = cd_drive.build_ref(disc, t, base=base)
            refs.append(ref.ref_json())
        self.tracks.set_items(refs)
        self._sync_empty()

    def _empty_hint(self) -> str:
        """空ガイドの文言。Linux は従来表示のまま一切変えない。
        Phase 3B-1: ローカル光学ドライブ機構の無いプラットフォーム
        では「リモート CD サーバーへ接続」という案内に切り替える
        （sys.platform は描画時に読む — 実行環境／テスト模擬の
        両方で正しい側が出る）。"""
        if sys.platform == "linux":
            return ("No Audio CD detected.\n\n"
                    "Insert a CD and press Reload, or add a Remote CD "
                    "server with + Add Remote CD…")
        return ("No local optical drive detected.\n\n"
                "Connect to a Remote CD server (PC with Share Drive enabled)\n"
                "via \"+ Add Remote CD…\" using host:port on your LAN.")

    def _sync_empty(self) -> None:
        show = not self._disc
        if show:
            # platform-correct guidance (Phase 3B-1); the Linux text
            # stays byte-identical, see _empty_hint().
            self._empty.setText(self._empty_hint())
        self._empty.setVisible(show)
        if show:
            self._empty.setGeometry(
                self.tracks.x(), self.tracks.y(),
                max(300, self.tracks.width()),
                max(120, self.tracks.height()))

    def update_cache(self, player) -> None:
        """RAM state per track (green ● RAM when the LRU holds it or
        actively streams into RAM, amber … RAM while remote prefetch
        downloads) + the shared RAM budget readout."""
        if not self._disc:
            return
        n_ok = 0
        n_loading = 0
        for i, it in enumerate(self.tracks.items):
            p = it.get("file_path", "")
            state = ""
            try:
                if bool(player.is_cached(p)):
                    state = "cached"
                elif callable(getattr(player, "cd_preloading", None)) and \
                        player.cd_preloading(p):
                    state = "loading"
                elif bool(player.cd_reading(p)):
                    # round 52: active playback track streaming into RAM
                    state = "cached"
            except (AttributeError, TypeError):
                pass
            if state == "cached":
                n_ok += 1
            elif state == "loading":
                n_loading += 1
            self.tracks.set_cached(i, state)
        st = player.cache_status()
        cap_mb = max(1, st["cap"] // (1 << 20))
        use_mb = st["usage"] // (1 << 20)
        total = len(self.tracks.items)
        f = int(self.spec.font)
        sig = (n_ok, n_loading, total, use_mb, cap_mb, f)
        if getattr(self, "_last_cache_sig", None) == sig:
            return
        self._last_cache_sig = sig
        loading_txt = " (preloading…)" if n_loading else ""
        self.lblCache.setText(
            f"RAM preload: {n_ok}/{total} tracks{loading_txt}   "
            f"cache {use_mb} MB / {cap_mb} MB (whole-disc RAM)")
        color = (S.SUCCESS if n_ok
                 else (S.ACCENT if n_loading else S.TEXT_DIM))
        cache_px = int(round(f * 0.85 * 1.2))
        w_css = (" font-weight:700;"
                 if bool(getattr(self.spec, "bold_ui", False)) else "")
        self.lblCache.setStyleSheet(
            f"color:{color};"
            f" font-size:{cache_px}px;{w_css}"
            " background: transparent;")

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._sync_empty()

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._sync_empty()

    # ---------- scaling (100% focus; keep it from breaking) ------
    def apply_spec(self, spec) -> None:
        self.spec = spec
        self._last_cache_sig = None
        f = int(spec.font)
        bold = bool(getattr(spec, "bold_ui", False))
        base = " background: transparent;"
        sub_px = int(round(f * 0.85 * 1.2))
        w_emph = S.ui_weight_css(bold, 700, emphasis=True)
        w_stat = S.ui_weight_css(bold, 600, emphasis=True)
        w_body = " font-weight:700;" if bold else ""
        self.lblAlbum.setStyleSheet(
            f"color:{S.TEXT}; font-size:{int(f * 1.5)}px;"
            f" font-weight:{w_emph};" + base)
        self.lblArtist.setStyleSheet(
            f"color:{S.ACCENT}; font-size:{int(round(f * 1.2))}px;"
            f"{w_body}" + base)
        self.lblBadge.setStyleSheet(
            f"color:{S.TEXT_SUB};"
            f" font-family:{S.mono_font()};"
            f" font-size:{sub_px}px;{w_body}" + base)
        self.lblCache.setStyleSheet(
            f"color:{S.TEXT_DIM};"
            f" font-size:{sub_px}px;{w_body}" + base)
        self._cacheGap.changeSize(
            0, max(14, int(round(f * 1.15))),
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.lblEmpty_css = (
            f"color:{S.TEXT_DIM};"
            f" font-size:{int(f * 1.2)}px;{w_body}" + base)
        self._empty.setStyleSheet(self.lblEmpty_css)
        self.lblStatus.setStyleSheet(
            f"color:{S.TEXT_MED}; font-size:{int(f * 1.05)}px;"
            f" font-weight:{w_stat};" + base)
        self._statusGap.changeSize(
            max(20, int(f * 1.6)), 0,
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum)
        self.lblStatus.setMinimumWidth(max(100, int(f * 8)))
        px = max(140, min(190, int(spec.cover)))
        self.cover.setFixedSize(px, px)
        self.tracks.apply_spec(spec)
        self._sync_empty()


class CdSearchDialog(QDialog):
    """Manual MusicBrainz release search for the loaded CD
    (round 52 — "Search Metadata…"): non-modal; the actual query
    runs in a MainWindow worker and answers via set_results(). The
    chosen row (album / artist / year / #tracks) emits its release
    MBID for apply."""

    goRequested = Signal(str, str)     # album query, artist query
    applyRequested = Signal(str)       # release mbid

    def __init__(self, parent, spec):
        super().__init__(parent)
        self.spec = spec
        self.setObjectName("cdSearchDialog")
        self.setWindowTitle("Search Metadata — MusicBrainz")
        self.setMinimumSize(720, 420)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.edAlbum = QLineEdit()
        self.edAlbum.setObjectName("cdSearchAlbum")
        self.edAlbum.setPlaceholderText("Album title")
        self.edArtist = QLineEdit()
        self.edArtist.setObjectName("cdSearchArtist")
        self.edArtist.setPlaceholderText("Artist name")
        self.btnGo = QPushButton("Search MusicBrainz")
        self.btnGo.setObjectName("btnCdSearchGo")
        for w in (self.edAlbum, self.edArtist):
            w.returnPressed.connect(self._go)
        self.btnGo.clicked.connect(self._go)
        row.addWidget(self.edAlbum, 3)
        row.addWidget(self.edArtist, 3)
        row.addWidget(self.btnGo)
        lay.addLayout(row)

        self.table = QTableWidget(0, 4)
        self.table.setObjectName("cdSearchResults")
        self.table.setHorizontalHeaderLabels(
            ["Album", "Artist", "Year", "# Tracks"])
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        hh = self.table.horizontalHeader()
        for col, mode in ((0, QHeaderView.ResizeMode.Stretch),
                          (1, QHeaderView.ResizeMode.Stretch),
                          (2, QHeaderView.ResizeMode.ResizeToContents),
                          (3, QHeaderView.ResizeMode
                           .ResizeToContents)):
            hh.setSectionResizeMode(col, mode)
        self.table.itemSelectionChanged.connect(self._sel)
        self.table.itemDoubleClicked.connect(lambda *_a: self._apply())
        lay.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        self.lblInfo = QLabel("")
        self.lblInfo.setObjectName("lblCdSearchInfo")
        self.btnApply = QPushButton("Apply to this CD")
        self.btnApply.setObjectName("btnCdSearchApply")
        self.btnApply.setEnabled(False)
        self.btnClose = QPushButton("Close")
        self.btnClose.setObjectName("btnCdSearchClose")
        self.btnApply.clicked.connect(self._apply)
        self.btnClose.clicked.connect(self.hide)
        bottom.addWidget(self.lblInfo, 1)
        bottom.addWidget(self.btnApply)
        bottom.addWidget(self.btnClose)
        lay.addLayout(bottom)
        self.apply_spec(spec)

    # ---------- actions ----------
    def _go(self) -> None:
        a = self.edAlbum.text().strip()
        b = self.edArtist.text().strip()
        if not a and not b:
            self.set_info("Enter an album title or artist name")
            return
        # batch4: a new search must CLEAR the previous candidates —
        # they were still visible (and the old row still selectable)
        # while the new query ran, so Apply could silently commit the
        # PREVIOUS search's release.
        self.table.setRowCount(0)
        self.table.clearSelection()
        self.btnApply.setEnabled(False)
        self.set_info("Searching MusicBrainz…")
        self.goRequested.emit(a, b)

    def _sel(self) -> None:
        self.btnApply.setEnabled(
            bool(self.table.currentRow() >= 0
                 and self.table.item(
                     self.table.currentRow(), 0)))

    def _apply(self) -> None:
        mbid = self.selected_mbid()
        if mbid:
            self.applyRequested.emit(mbid)

    def selected_mbid(self) -> str:
        r = self.table.currentRow()
        if r < 0:
            return ""
        it = self.table.item(r, 0)
        return "" if it is None else str(it.data(
            Qt.ItemDataRole.UserRole) or "")

    # ---------- content ----------
    def set_results(self, rows) -> None:
        self.table.setRowCount(0)
        for row in rows:
            r = self.table.rowCount()
            self.table.insertRow(r)
            cells = (str(row.get("album", "")),
                     str(row.get("artist", "")),
                     str(row.get("year", "")),
                     str(row.get("tracks", "")))
            for c, text in enumerate(cells):
                it = QTableWidgetItem(text)
                if c == 0:
                    it.setData(Qt.ItemDataRole.UserRole,
                               str(row.get("mbid", "")))
                self.table.setItem(r, c, it)
        if self.table.rowCount():
            self.table.selectRow(0)
            self.set_info(f"{self.table.rowCount()} "
                          "candidates — select and Apply")
        else:
            self.btnApply.setEnabled(False)
            self.set_info("no MusicBrainz match for that query")

    def set_info(self, msg: str) -> None:
        self.lblInfo.setText(msg)

    # ---------- scaling ----------
    def apply_spec(self, spec) -> None:
        self.spec = spec
        f = int(spec.font)
        base = " background: transparent;"
        self.edAlbum.setStyleSheet(
            f" font-size:{f}px;" + base)
        self.edArtist.setStyleSheet(
            f" font-size:{f}px;" + base)
        self.lblInfo.setStyleSheet(
            f"color:{S.TEXT_DIM}; font-size:{int(f * 0.85)}px;"
            + base)
        # round 53: candidate-table selection must match the studio
        # dark theme, not the OS-blue palette highlight.  QSS item
        # rules are state-agnostic for window activity, so the SAME
        # amber highlight holds unfocused (:!active) — verified by
        # pixel scan (offscreen windows are always inactive).
        selbg = "#2E281E"      # dark amber/charcoal (user spec)
        self.table.setStyleSheet(
            f"QTableWidget#cdSearchResults {{ background:"
            f"{S.BASE}; color:{S.TEXT};"
            f" gridline-color:{S.BORDER};"
            f" border:1px solid {S.BORDER}; font-size:{f}px; }}"
            f" QTableWidget#cdSearchResults::item {{"
            f" padding:{max(4, int(f * 0.3))}px; color:{S.TEXT};"
            " border:none; outline:none; }"
            f" QTableWidget#cdSearchResults::item:hover {{"
            f" background:{S.SURFACE}; color:{S.TEXT}; }}"
            f" QTableWidget#cdSearchResults::item:selected {{"
            f" background:{selbg}; color:{S.ACCENT};"
            f" font-weight:700; border:none; }}")
        self.resize(max(720, int(10 * f)), max(420, int(7 * f)))
