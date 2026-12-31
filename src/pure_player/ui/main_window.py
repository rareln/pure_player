"""MainWindow: wires header/sidebar/views/player bar + scaling + scan."""
from __future__ import annotations

import os
import platform as _py_platform
import re
import sqlite3
import sys
import threading
import time
import warnings

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from pure_player import __version__
from pure_player.core import (
    capture,
    cd_drive,
    drop_import,
    library_db,
    macos_media,
    mpris,
    optimizer,
    radio_data,
    session,
)
from pure_player.core.backends.qt_output import (
    SinkHost,
    _shared_output_name,
)
from pure_player.core.dsp_eq import BiquadBank, EQState
from pure_player.core.models import TrackRef
from pure_player.core.player import Player
from pure_player.core.radio import click_counter
from pure_player.ui import inputs
from pure_player.ui import styles as S
from pure_player.ui.capture_view import CaptureView
from pure_player.ui.cd_view import CDPage
from pure_player.ui.console_view import ConsoleView
from pure_player.ui.controllers import (
    CaptureControllerMixin,
    CdControllerMixin,
    ImportCoverControllerMixin,
    MediaChromeControllerMixin,
)
from pure_player.ui.cover_view import CoverView
from pure_player.ui.header import HeaderBar
from pure_player.ui.library_view import (
    AlbumGridPage,
    ArtistsPage,
    PlaylistPage,
    clear_cover_cache,
)
from pure_player.ui.player_bar import PlayerBar
from pure_player.ui.queue_view import QueuePanel
from pure_player.ui.radio_view import (
    RadioPage,
    logo_pixmap,
    station_placeholder,
)
from pure_player.ui.settings_dialog import SettingsDialog
from pure_player.ui.sidebar import Sidebar


class ScanWorker(QObject):
    """Runs db.scan on its own SQLite connection (connections are
    not shareable across threads; WAL lets the UI read after commit)."""

    done = Signal(object)
    progress = Signal(str)

    def __init__(self, db_path: str):
        super().__init__()
        self.db_path = db_path

    def run(self, root: str) -> None:
        wdb = None
        try:
            wdb = library_db.LibraryDB(self.db_path)
            stats = wdb.scan(root, progress=self.progress.emit)
        except Exception as exc:      # scan must never crash the UI
            stats = exc
        finally:
            # batch2: close the dedicated connection — the old code
            # leaked one fd per scan (rapid Rescan clicks piled up
            # file handles until EMFILE).
            if wdb is not None:
                try:
                    wdb.close()
                except Exception:
                    pass
        self.done.emit(stats)


class _CdWorkerDone(QObject):
    """round 51: worker-thread → GUI callback bridge.

    QTimer.singleShot(0, …) from a thread WITHOUT an event dispatcher
    never fires (measured); a Signal is queued to the GUI thread and
    always runs."""
    done = Signal(object, object)   # (result, error-or-None)


def _install_status_blend(status: QStatusBar) -> None:
    """design-finish round 2 (user rule, replaces the round-1
    hide/show toggle — showing/hiding the band re-flowed the whole
    window and the view jumped up/down at every notification):
    the status band is ALWAYS shown at a fixed height and styled to
    be invisible (identical dark background as the player bar, no
    borders/grip — see styles.global_qss); a notification only puts
    TEXT in it, and after 4 s ONLY THE TEXT is cleared
    (clearMessage) — the band itself never moves, so the layout
    never shifts.

    MEASURED: overriding showMessage() in a QStatusBar SUBCLASS
    aborts the process (PySide6 binds the C++ method on the
    instance and the Python override shadow breaks its signal
    plumbing) — so the hook wraps the instance attribute instead,
    which every Python caller (self.status.showMessage) goes
    through."""

    real = status.showMessage
    timer = QTimer(status)
    timer.setSingleShot(True)
    timer.timeout.connect(status.clearMessage)

    def show_message(text, timeout: int = 0) -> None:
        if not text:
            return
        real(text, timeout)
        status.show()
        timer.start(4000)

    status.showMessage = show_message


class MainWindow(
    CdControllerMixin,
    CaptureControllerMixin,
    ImportCoverControllerMixin,
    MediaChromeControllerMixin,
    QMainWindow,
):
    # フェーズ1 (Settings → Library): ジャケット一括取得の進捗。
    # ワーカーが投げるを介でGUIスレッドに届く（再生/UIをブロックしない）。
    coverProgress = Signal(int, int, int, int, int, str)
    coverDone = Signal(int, bool)
    _startupUpdChecked = Signal(object)

    def __init__(self, settings, db: library_db.LibraryDB,
                 music_root: str):
        super().__init__()
        self.settings = settings
        self.db = db
        self.music_root = music_root
        if music_root:
            self.db.set_music_root(music_root)
        eq_state = EQState.from_json(
            settings.get("eq") or "")
        self.player = Player(settings, eq_state)
        # volume persists across launches (user request round 4)
        self.player.set_volume(float(
            settings.get("volume", self.player.volume)))
        # QAudioSink must live on a thread with an event dispatcher
        # (the GUI thread); the player thread only feeds bytes
        self.sink_host = SinkHost()
        self.player.sink_host = self.sink_host
        # round 51 Audio CD: cd: pseudo-paths are answered by the
        # CDManager inside the player thread (RAM cache/mlock/preload
        # are the existing pipeline — the CD is "just another .wav")
        self.cdman = cd_drive.CDManager(self.settings)
        self.cdman.ram_lookup = self.player.cached_array
        self.player.cd_source = self.cdman
        # UI Scale is permanently fixed at 100%; optional Bold Text mode
        # boosts legibility across the main UI without touching audio.
        self._scale_mode = "100"
        self._bold_ui = bool(settings.get("bold_ui", False))
        self.spec = S.display_spec(bold_ui=self._bold_ui)
        self._settings_dlg = None
        # フェーズ1: アルバムジャケット一括取得（Settings → Library）。
        # 実行状態は window が保持し、ダイアログは表示時にここへ再接続
        # する（閉じても裏で継続 — MainWindow.closeEvent で必ず回収）。
        self._cover_thread = None
        self._cover_cancel = None
        self._cover_running = False
        self._cover_state = {"done": 0, "total": 0, "saved": 0,
                             "skipped": 0, "unmatched": 0,
                             "label": "", "cancelled": False,
                             "finished": False}
        self._cover_report = ""
        # AutoConnection: 発火はworker thread → receiverはGUI thread なので
        # queued で届く（スレッド横断でもUI更新は安全）。
        self.coverProgress.connect(self._on_cover_progress)
        self.coverDone.connect(self._on_cover_done)
        # round 44: live capture engine (monitor → float64 EQ → DAC).
        # The SinkHost lives on the GUI thread exactly like the
        # player's; the engine thread only feeds bytes.
        self.cap_sink_host = SinkHost()
        self.cap_engine = capture.CaptureEngine(
            self.cap_sink_host, BiquadBank(eq_state))
        self._cap_div = 0
        self._cap_poll_gen = 0
        self._cap_last_poll_ts = 0.0
        self._cd_last_probe_ts = 0.0
        # Phase 4A Step C: macOS virtual-input device cache (fed by
        # _collect_mac_capture_state; never spawned off darwin).
        self._mac_cap_devices: list[dict] = []
        self._radio_ctx: dict = {}   # stream url -> station dict (r42)
        self._radio_icy = ""
        self.setObjectName("purePlayerMainWindow")
        self.setWindowTitle("Pure Player")
        self.setWindowIcon(
            QApplication.windowIcon())
        self.setMinimumSize(1280, 800)
        self.resize(2048, 1152)
        self._normal_geo = None
        self._start_maximized = False
        self._cover_fs_autohide = bool(settings.get("cover_fs_autohide", True))
        self._restore_window_geometry()

        root = QWidget()
        root.setObjectName("centralRoot")
        self.setCentralWidget(root)
        vbox = QVBoxLayout(root)
        vbox.setContentsMargins(0, 0, 0, 0)
        vbox.setSpacing(0)

        self.header = HeaderBar()
        vbox.addWidget(self.header)

        mid = QHBoxLayout()
        mid.setContentsMargins(0, 0, 0, 0)
        mid.setSpacing(0)
        self.sidebar = Sidebar(db)
        mid.addWidget(self.sidebar)
        # Mac Phase 1: System Capture is PipeWire/systemd dependent —
        # its nav row is never shown off Linux (Linux: no change).
        # Phase 3B-1: Audio CD はリモート CD 利用のため macOS でも
        # 常時表示（LAN 内の Share Drive サーバーへ接続できれば
        # ローカル光学ドライブは不要。cd_drive.detect_drives() は
        # darwin で空リストを返し、ページは安全に空ガイドを出す）。
        # Phase 4A Step C: macOS では System Capture ナビを表示解禁
        # （ffmpeg avfoundation 実測のみ、pactl/pw-metadata/systemctl
        # は一切呼ばない）。
        if sys.platform not in ("linux", "darwin"):
            cap_nav = self.sidebar._nav_widgets.get("capture")
            if cap_nav is not None:
                cap_nav.setHidden(True)

        self.stack = QStackedWidget()
        self.stack.setObjectName("mainStack")
        # library stack
        self.lib = QStackedWidget()
        self.pageAlbums = AlbumGridPage(db, self.spec,
                                        "albumsGrid",
                                        settings=settings)
        self.pageRecent = AlbumGridPage(db, self.spec, "recentGrid",
                                        settings=settings)
        # round 62 (Phase 3): favorite-albums grid — a plain
        # AlbumGridPage with the exact same behaviour as Albums
        # (inline expand, play-mark, jacket menu, D&D, cover size,
        # heart toggle); it is only ever fed db.favorite_albums().
        self.pageFavAlbums = AlbumGridPage(db, self.spec,
                                           "favAlbumsGrid",
                                           settings=settings)
        self.pageArtists = ArtistsPage(db, self.spec,
                                       settings=settings)
        self.pagePlaylist = PlaylistPage(db, self.spec,
                                         settings=settings)
        for pg in (self.pageAlbums, self.pageRecent,
                   self.pageFavAlbums,
                   self.pageArtists, self.pagePlaylist):
            self.lib.addWidget(pg)
        self.console = ConsoleView(eq_state, self.spec)
        vis_mode = str(settings.get("cover_visualizer", "silk") or "silk")
        self.direct = CoverView(self.player, vis_mode=vis_mode)
        self.direct.set_seamless_host(True)
        self.direct.ambientUpdated.connect(self.update)
        self.direct.visualizerModeChanged.connect(self._on_cover_vis_mode)
        self.direct.fullscreenRequested.connect(self.toggle_fullscreen)
        # round 39: SOURCES items are their own main-area pages
        self.cdPage = CDPage(self.cdman, self.settings, self.spec, db=self.db)
        self.radioPage = RadioPage(
            self.db, self.spec, settings=self.settings)
        self._radio_prewarm_deferred = False
        self.capturePage = CaptureView()
        # Phase 4A Step C: macOS では CaptureView を mac モードに
        # 設定（仮想入力コンボ・ガイド表示、Linux は従来そのまま）。
        self.capturePage.set_mac_mode(sys.platform == "darwin")
        self.stack.addWidget(self.lib)
        self.stack.addWidget(self.console)
        self.stack.addWidget(self.direct)
        self.stack.addWidget(self.radioPage)
        self.stack.addWidget(self.capturePage)
        self.stack.addWidget(self.cdPage)
        mid.addWidget(self.stack, 1)
        vbox.addLayout(mid, 1)

        self.bar = PlayerBar()
        vbox.addWidget(self.bar)
        # Play Queue drawer (round 38): a CHILD of the central
        # widget positioned by _position_queue — never part of the
        # layouts, so the library view beside it stays visible and
        # no existing alignment machinery is touched.
        self._central = root
        self.queuePanel = QueuePanel(self.player, db, self.spec,
                                     root)
        self.queuePanel.setVisible(False)
        self.queuePanel.saveRequested.connect(
            self._save_queue_playlist)
        self.queuePanel.table.addPlaylistRequested.connect(
            self._add_to_named_playlist)
        # round 54: register dropped (unregistered) songs — the
        # panel button registers everything, the context menu only
        # the selected rows
        self.queuePanel.table.addLibraryRequested.connect(
            self._add_to_library)
        self.queuePanel.btnAddLib.clicked.connect(
            lambda: self._add_to_library(None))
        self._import_mapped: dict = {}
        # ---------- whole-window external D&D (round 54) ---------
        # OS file/folder drops are accepted ANYWHERE regardless of
        # the visible page; judgement is hasUrls() ONLY so the app's
        # internal queue/playlist D&D (text + MIME_TRACK) never
        # conflicts.  An amber dashed frame shows the target.
        self._drop_units: dict = {}
        # ONE id pool for the whole session: a fresh pool per drop
        # re-used the same negative album ids, so two dropped units
        # became indistinguishable to Add-to-Library / relink (and
        # _drop_units entries overwrote each other).
        self._drop_pool = drop_import.IdPool()
        self._scanning = False
        self._closing = False
        self._drop_busy = False
        self._addlib_busy = False
        # worker-thread → GUI bridges (round 51 lesson: QTimer from a
        # thread without a dispatcher never fires; a queued Signal
        # always runs).  (result, error) payloads.
        self._drop_done = _CdWorkerDone(self)
        self._drop_done.done.connect(self._drop_resolved)
        self._addlib_done = _CdWorkerDone(self)
        self._addlib_done.done.connect(self._addlib_resolved)
        self.setAcceptDrops(True)
        self._dropHl = QFrame(root)
        self._dropHl.setObjectName("dropOverlay")
        self._dropHl.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._dropHl.setStyleSheet(
            # QSS rgba() takes 0-255, NOT 0-1 (measured parse
            # warning) — 8-digit #AARRGGBB is valid Qt QSS
            f"QFrame#dropOverlay {{ border: 3px dashed {S.ACCENT};"
            " border-radius: 8px;"
            " background: #0DD4A359; }")
        self._dropHl.hide()
        # align the header's mode combo / OPT pill left edges with
        # the output selector / volume label (user rules rounds 8-9).
        # In Pure Direct the volume controls are replaced by the
        # Bit-Perfect label INSIDE the same fixed-width group
        # (batch7) — the OPT anchor is the (mode-independent) value-
        # label line computed by the bar; it never moves between
        # modes, so the header row is pixel-stable on switching.
        self.header.set_mode_align_cb(self.bar.deviceCombo.x)
        self.header.set_opt_align_cb(self.bar.opt_anchor_x)

        # header nav segments start on the library page's "Cover
        # size" vertical line (user rule round 12). round58: while
        # COVER VIEW hides the sidebar there is no caption position
        # to measure — return 0 (invalid) so the header keeps its
        # sticky anchor and the three buttons never drift.
        def _seg_x():
            if not self.sidebar.isVisible():
                return 0
            cap = self.pageAlbums.coverCap
            hx = self.header.mapTo(self, QPoint(0, 0)).x()
            return cap.mapTo(self, QPoint(0, 0)).x() - hx
        self.header.set_seg_align_cb(_seg_x)

        self._selected_album = None
        self._playing_playlist_pid: int | None = None
        # last track shown in the player bar (round 36 jump lines
        # must work after stop, while the bar text still stands)
        self._last_bar_ref = None
        self._view = "albums"
        self._view_sig: dict[str, tuple] = {}
        self._cd_drives_cache: list | None = None
        self._play_state = "stopped"
        # design-finish round 2 (user rule): the status band is a
        # FIXED, always-present strip styled to blend into the
        # player bar (no border/grip) — notifications only change
        # its TEXT (cleared after 4 s), never the window layout.
        self.status = self.statusBar()
        self.status.setSizeGripEnabled(False)
        self.status.setFixedHeight(22)
        _install_status_blend(self.status)

        self._wire()
        self.apply_display_style(self._bold_ui, first=True)
        # default selection = the DAC: explicit priority_dac, else
        # the platform auto pick (Linux: USB audio card, macOS:
        # AppleUSBAudioEngine UID rule — Phase 2A-2, same rule as
        # the Pure Direct path)
        pref = str(self.settings.get("priority_dac", "") or "")
        if not pref:
            from pure_player.core.backends.base import (
                auto_pick_device,
            )
            dac = auto_pick_device(self.player.alsa_devices)
            if dac is not None:
                pref = dac.id
        self.bar.set_devices(self.player.devices, pref)
        self.bar.set_volume(self.player.volume)
        self.header.set_mode(self.player.mode)
        self.bar.set_bit_perfect_lock(
            self.player.mode == "pure")
        self._update_sysopt_badge()
        self.sidebar.refresh_playlists()
        self._sync_mac_qt_output()
        self._refresh_path()   # header shows the standby path now
        # v1.6.8: Fullscreen theater auto-hide (3s idle hides header/bar/
        # status in COVER VIEW fullscreen; cursor stays visible always).
        self._fs_chrome_hidden = False
        self._was_maximized_before_fs = False
        self._fs_hide_timer = QTimer(self)
        self._fs_hide_timer.setSingleShot(True)
        self._fs_hide_timer.timeout.connect(self._fs_auto_hide)
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.installEventFilter(self)

        # v1.6.8: Customizable global keyboard shortcuts + Esc exit FS
        self._shortcuts: list[QShortcut] = []
        self._act_prefs = None
        self._init_menu_bar()
        self._esc_sc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_sc.setContext(Qt.ShortcutContext.WindowShortcut)
        self._esc_sc.activated.connect(self._on_escape_key)
        self.reload_shortcuts()

        # v1.6.8: Linux KDE Plasma / freedesktop MPRIS2 D-Bus bridge
        # (silent no-op on macOS or when session D-Bus is absent).
        media_cbs = {
            "play": self._mpris_play,
            "pause": self._mpris_pause,
            "play_pause": self._play_toggle,
            "stop": self.player.stop,
            "next_track": lambda: self.player.next_track(False),
            "prev_track": self.player.prev_track,
            "seek_rel": self._seek_relative,
            "seek_abs": self._on_seek,
            "set_volume": self._mpris_set_volume,
            "set_shuffle": self._mpris_set_shuffle,
            "set_repeat": self._mpris_set_repeat,
            "raise_window": self._raise_window,
            "quit_app": self.close,
        }
        pos_cb = lambda: float(getattr(self.player, "pos_sec", 0.0))  # noqa: E731
        self._mpris = mpris.MprisController(
            callbacks=media_cbs,
            position_cb=pos_cb,
            parent=self,
        )
        self._mpris.start()
        self._mpris.update_volume(self.player.volume)
        self._mpris.update_modes(self.player.shuffle, self.player.repeat)

        # macOS Now Playing & Media Keys bridge (silent no-op off macOS or
        # when libmacos_nowplaying.dylib is not built).
        self._mac_media = macos_media.MacMediaController(
            callbacks=media_cbs,
            position_cb=pos_cb,
            parent=self,
        )
        self._mac_media.start()

        self._reload_current()

        if self.settings.get("resume_session", False):
            self._restore_playback_session()

        if self.settings.get("auto_scan", True):
            self.start_scan()

        # v1.8.0: background startup update check (skipped in offscreen/demo)
        self._latest_update_check = None
        self._startupUpdChecked.connect(self._on_startup_update_checked)
        self._upd_boot_timer = QTimer(self)
        self._upd_boot_timer.setSingleShot(True)
        self._upd_boot_timer.timeout.connect(self._start_startup_update_check)
        if self._should_auto_check_updates():
            self._upd_boot_timer.start(4000)

    # ---------- scanning ----------
    def start_scan(self) -> None:
        if getattr(self, "_scanning", False):
            return
        self._scanning = True
        self.status.showMessage("Scanning library…")
        self._scanw = ScanWorker(self.db.path)
        self._scanw.done.connect(self._scan_done)
        self._scanw.progress.connect(
            lambda d: self.status.showMessage(
                f"Scanning: {os.path.basename(d)}", 200))
        threading.Thread(
            target=self._scanw.run, args=(self.music_root,),
            daemon=True).start()

    def _scan_done(self, stats) -> None:
        self._scanning = False
        if isinstance(stats, Exception):
            self.status.showMessage(f"scan error: {stats}")
            changed = True
        else:
            extra = (f", errors {stats.errors}"
                     if getattr(stats, "errors", 0) else "")
            self.status.showMessage(
                f"Library: {stats.albums} albums / "
                f"{stats.tracks} tracks (skipped "
                f"{stats.skipped}, removed {stats.removed}"
                f"{extra})", 8000)
            changed = bool(
                getattr(stats, "albums", 0)
                or getattr(stats, "removed", 0)
                or (self.pageAlbums.model.rowCount() == 0
                    and getattr(stats, "tracks", 0) > 0)
            )
        if changed:
            clear_cover_cache()
            self.sidebar.refresh_playlists()
            self._reload_current()
        if self._settings_dlg is not None and not getattr(self, "_closing", False):
            try:
                self._settings_dlg.refresh_from_state()
            except RuntimeError:
                pass

    def _reload_current(self) -> None:
        self._view_sig.clear()
        key = getattr(self, "_view", "albums")
        self.show_view(key)

    def _db_fingerprint(self) -> tuple:
        """Fast (<0.1ms) album + favorites state token used by show_view()
        so switching between unchanged library views skips full SQLite
        re-queries and QAbstractItemModel resets."""
        try:
            a = self.db.db.execute(
                "SELECT COUNT(*) c, COALESCE(MAX(id), 0) m, "
                "COALESCE(MAX(added_ts), 0) a FROM albums"
            ).fetchone()
            f = self.db.db.execute(
                "SELECT COUNT(*) fc, COALESCE(MAX(added_ts), 0) ft, "
                "COALESCE(SUM(LENGTH(album_key)), 0) fl "
                "FROM album_favorites"
            ).fetchone()
            return (int(a["c"]), int(a["m"]), float(a["a"]),
                    int(f["fc"]), float(f["ft"]), int(f["fl"]))
        except Exception:
            return (0, 0, 0.0, 0, 0.0, 0)

    # ---------- music folder ----------
    def open_music_folder(self) -> None:
        """Pick the music root manually and rebuild the library."""
        start = self.music_root or os.path.expanduser("~")
        d = QFileDialog.getExistingDirectory(
            self, "Music Folder", start)
        if not d:
            return
        new = os.path.realpath(d)
        old = os.path.realpath(self.music_root or "")
        if new == old:
            self.status.showMessage("Music folder unchanged", 3000)
            return
        self.music_root = new
        self.settings.set("music_root", new)
        self.db.set_music_root(new)
        self.db.clear_library()
        self._reload_current()
        self.status.showMessage(f"Music folder set: {new}")
        if self._settings_dlg is not None and not getattr(self, "_closing", False):
            try:
                self._settings_dlg.refresh_from_state()
            except RuntimeError:
                pass
        self.start_scan()

    # ---------- views ----------
    def show_view(self, key: str) -> None:
        # Mac Phase 1: System Capture is Linux-only — any request
        # for it off Linux falls back to Albums (Linux: unchanged).
        # Phase 4A Step C: macOS では System Capture ページを直接開く
        # （ffmpeg avfoundation 実測のみ、pactl 系は呼ばない）。
        if sys.platform not in ("linux", "darwin") and key == "capture":
            key = "albums"
        # round 39: CONSOLE→EQUALIZER (no nested tabs), PURE DIRECT→
        # COVER VIEW, SOURCES items open their own pages directly;
        # legacy keys from old settings/PP_VIEW still resolve.
        key = {"console": "eq", "direct": "cover"}.get(key, key)
        if key == "library":
            key = "albums"
        self._view = key
        was_sb_hidden = not self.sidebar.isVisible()
        if key in ("albums", "recent", "artists", "playlist"):
            self.stack.setCurrentIndex(0)
            self.sidebar.setVisible(True)
        elif key == "eq":
            self.stack.setCurrentIndex(1)
            self.sidebar.setVisible(True)
        elif key == "radio":
            # round 62 (Phase 3): returning from Favorite → Internet
            # Radio must drop the favorites-only lock (no stale state)
            self.stack.setCurrentIndex(3)
            self.sidebar.setVisible(True)
            self.radioPage.set_logos_paused(False)
            self.radioPage.show_all()
            if not getattr(self.radioPage, "_pool", None) \
                    or not getattr(self.radioPage, "_boot", False):
                self.radioPage.refresh()
        elif key == "capture":
            self.stack.setCurrentIndex(4)
            self.sidebar.setVisible(True)
            # Non-blocking page switch: skip redundant poll if already fresh
            if time.monotonic() - getattr(self, "_cap_last_poll_ts", 0.0) > 2.5:
                self._start_capture_poll()
        elif key == "cd":
            # round 51: SOURCES ▸ Audio CD — same pattern as the
            # other sources (full page, header segments inactive)
            self.stack.setCurrentIndex(5)
            self.sidebar.setVisible(True)
            self._cd_show_page()
        elif key == "cover":
            self.stack.setCurrentIndex(2)
            self.sidebar.setVisible(False)
        if key == "albums":
            self.lib.setCurrentWidget(self.pageAlbums)
            sig = (self._db_fingerprint(),
                   self.sidebar.searchEdit.text().strip())
            if self._view_sig.get("albums") != sig:
                self._load_albums()
                self._view_sig["albums"] = sig
        elif key == "recent":
            self.lib.setCurrentWidget(self.pageRecent)
            days = int(self.settings.get("recent_days", 90))
            sig = (self._db_fingerprint(), days)
            if self._view_sig.get("recent") != sig:
                rows = self.db.albums(recent_days=days, sort="added")
                n_tr = sum(int(r["ntracks"] or 0) for r in rows)
                self.pageRecent.load(
                    rows, f"{len(rows)} albums / {n_tr} tracks "
                    f"(last {days} days)")
                self._view_sig["recent"] = sig
        elif key == "artists":
            self.lib.setCurrentWidget(self.pageArtists)
            sig = (self._db_fingerprint(),)
            if self._view_sig.get("artists") != sig:
                self.pageArtists.load()
                self._view_sig["artists"] = sig
        elif key in ("fav", "fav_albums"):
            # the sidebar parent "Favorite" must never be a dead
            # click: it resolves to its first child (favorite
            # albums).
            self.lib.setCurrentWidget(self.pageFavAlbums)
            self.stack.setCurrentIndex(0)
            self.sidebar.setVisible(True)
            sig = (self._db_fingerprint(),)
            if self._view_sig.get("fav_albums") != sig:
                self._load_fav_albums()
                self._view_sig["fav_albums"] = sig
        elif key == "fav_radio":
            # reuse the full RadioPage, locked to favorites; leaving
            # to SOURCES→radio restores the all-stations view
            # (show_view's "radio" branch calls show_all()).
            self.stack.setCurrentIndex(3)
            self.sidebar.setVisible(True)
            self.radioPage.set_logos_paused(False)
            self.radioPage.show_favorites_only()
        elif key == "playlist":
            self.lib.setCurrentWidget(self.pagePlaylist)
        self.header.set_view(key)
        if key in ("albums", "recent", "artists", "radio", "capture",
                   "cd", "fav_albums", "fav_radio"):
            self.sidebar.sync_nav(key)
        elif key == "fav":
            self.sidebar.sync_nav("fav_albums")
        self._set_cover_seamless(key == "cover")
        if key == "cover":
            self._refresh_cover_context()
            if self.isFullScreen():
                self._fs_hide_timer.start(3000)
        else:
            self._fs_hide_timer.stop()
            self._set_fs_chrome_hidden(False)
        self._sync_audiophile_silence()
        if was_sb_hidden and self.sidebar.isVisible():
            QTimer.singleShot(0, self._sync_nav_align)

    def _load_albums(self) -> None:
        text = self.sidebar.searchEdit.text().strip()
        if text and self._view != "albums":
            # live search always renders into the album grid (user
            # rule round 25: one keystroke → matching albums appear)
            self.show_view("albums")
            return
        if text:
            rows = self.db.search_albums(text)
            n_tr = sum(int(r["ntracks"] or 0) for r in rows)
            self.pageAlbums.load(
                rows, f"{len(rows)} albums / {n_tr} tracks")
        else:
            rows = self.db.albums()
            self.pageAlbums.load(rows)
        QTimer.singleShot(0, self._sync_nav_align)

    def _load_fav_albums(self) -> None:
        # round 62 (Phase 3): Favorite → Albums — only favorited
        # albums, with the standard empty-state message in the grid
        # centre when there are none.
        rows = self.db.favorite_albums()
        n_tr = sum(int(r["ntracks"] or 0) for r in rows)
        self.pageFavAlbums.load(
            rows,
            f"{len(rows)} albums / {n_tr} tracks" if rows else "0 albums / 0 tracks",
            empty_text="No favorite albums yet. "
            "Click the heart icon on an album cover to add one.")

    # ---------- wiring ----------
    def _wire(self) -> None:
        h, p, bar = self.header, self.player, self.bar
        h.viewRequested.connect(self.show_view)
        # live search lives in the sidebar (magnifier icon, round 25)
        self.sidebar.searchChanged.connect(
            lambda _t: self._load_albums())
        h.settingsRequested.connect(self.open_settings)
        h.modeRequested.connect(self._set_mode)
        # batch7: EQ preset save/load/delete feedback on the status
        # line (the EQ screen has none of its own)
        self.console.eqNotice.connect(
            lambda t: self.status.showMessage(t, 5000))
        # design-finish round 1: the OPT badge is a status LED —
        # clicking it opens Settings directly on SysOptimizer
        h.sysoptToggled.connect(self._open_sysopt_settings)
        self.sidebar.navRequested.connect(self.show_view)
        self.sidebar.newPlaylist.connect(self._new_playlist)
        self.sidebar.importPlaylist.connect(self._import_playlist)
        self.sidebar.playlists.playlistSelected.connect(
            self._open_playlist)
        self.sidebar.playlists.itemsDropped.connect(
            lambda pid, items: (
                self.db.add_items(pid, items),
                self.sidebar.refresh_playlists(),
                self.status.showMessage(
                    f"Added {len(items)} items to playlist", 3000)))
        self.sidebar.playlists.playlistDeleted.connect(
            self._playlist_deleted)
        self.sidebar.playlists.playlistRenamed.connect(
            lambda: self.pagePlaylist.load(
                self.pagePlaylist.pid)
            if self.pagePlaylist.pid is not None else None)
        # round 32: Audirvana/foobar-compatible .m3u8 export from
        # two entry points: the playlist-page top bar button and the
        # sidebar playlist context menu
        self.sidebar.playlists.exportRequested.connect(
            self._export_playlist)
        self.sidebar.playlists.noticeRequested.connect(
            lambda t: self.status.showMessage(t, 5000))
        self.pagePlaylist.btnExport.clicked.connect(
            lambda: self._export_playlist(
                self.pagePlaylist.pid))

        self._syncing_cover = False

        def _on_cover_size_changed(v: int, src=None) -> None:
            if self._syncing_cover:
                return
            self._syncing_cover = True
            try:
                self.settings.set("cover_size", v)
                for gp in (self.pageAlbums, self.pageRecent,
                           self.pageArtists.gridPage,
                           self.pageFavAlbums):
                    if gp is not src and gp.coverSlider.value() != v:
                        gp.coverSlider.setValue(v)
            finally:
                self._syncing_cover = False
            QTimer.singleShot(150, self._sync_nav_align)

        for page in (self.pageAlbums, self.pageRecent,
                     self.pageFavAlbums):
            page.tracks.playRequested.connect(self._play_items)
            page.tracks.pauseToggleRequested.connect(
                self.player.toggle_pause)
            page.tracks.addQueueRequested.connect(
                lambda items: (self.player.append_queue(
                    [TrackRef.from_json(i) for i in items]),
                 self.status.showMessage(
                     f"Queued {len(items)} tracks", 2000)))
            page.tracks.addPlaylistRequested.connect(
                self._add_to_named_playlist)
            page.coverSizeChanged.connect(
                lambda v, p=page: _on_cover_size_changed(v, p))
        # batch-3: RESTORE the persisted Cover size at start-up. The
        # slider always started at the scale default (190) and the
        # saved value only became effective once the user touched the
        # slider again. Apply to every grid page (the Artists grid
        # keeps the same card size as Albums — round 15 layout rule).
        try:
            saved_cover = int(self.settings.get("cover_size") or 0)
        except (TypeError, ValueError):
            saved_cover = 0
        if 120 <= saved_cover <= 420:
            for gp in (self.pageAlbums, self.pageRecent,
                       self.pageArtists.gridPage,
                       self.pageFavAlbums):
                if gp.coverSlider.value() != saved_cover:
                    gp.coverSlider.setValue(saved_cover)
        # jacket play-mark (round 16): any grid page can start an
        # album directly
        for gp in (self.pageAlbums, self.pageRecent,
                   self.pageArtists.gridPage, self.pageFavAlbums):
            gp.albumPlayRequested.connect(self._play_album)
            gp.albumActivated.connect(self._remember_album)
            gp.albumHovered.connect(self._prefetch_album)
            # round 60 (Phase 2): jacket right-click menu on all three
            # album-card views (Albums / Artists grid / Recently Added)
            gp.queueAlbumRequested.connect(self._add_album_to_queue)
            gp.openFolderRequested.connect(self._open_album_folder)
            # round 60 (Phase 3): jacket heart = favorite toggle only
            gp.favToggleRequested.connect(self._on_album_fav)
        self.pageArtists.tracks.playRequested.connect(
            self._play_items)
        self.pageArtists.tracks.pauseToggleRequested.connect(
            self.player.toggle_pause)
        self.pageArtists.tracks.addQueueRequested.connect(
            lambda items: self.player.append_queue(
                [TrackRef.from_json(i) for i in items]))
        self.pageArtists.tracks.addPlaylistRequested.connect(
            self._add_to_named_playlist)
        self.pagePlaylist.tracks.playRequested.connect(
            self._play_from_playlist)
        self.pagePlaylist.tracks.pauseToggleRequested.connect(
            self.player.toggle_pause)
        self.pagePlaylist.tracks.addQueueRequested.connect(
            lambda items: (self.player.append_queue(
                [TrackRef.from_json(i) for i in items]),
             self.status.showMessage(
                 f"Queued {len(items)} tracks", 2000)))
        self.pagePlaylist.tracks.addPlaylistRequested.connect(
            self._add_to_named_playlist)
        self.pagePlaylist.tracks.removeRequested.connect(
            self._pl_remove_rows)
        self.pagePlaylist.btnPlayAll.clicked.connect(
            lambda: self._play_from_playlist(
                self.pagePlaylist.order, 0))
        self.pagePlaylist.btnRemoveSel.clicked.connect(
            self._pl_remove_sel)
        self.pagePlaylist.btnClear.clicked.connect(self._pl_clear)
        self.pagePlaylist.tracks.drop_hook = (
            self._pl_drop_hook)

        # player → UI
        p.trackChanged.connect(self._on_track)
        # measured bug: passing the raw state string made the button
        # show ❚❚ while paused (looked like a dead play button)
        p.stateChanged.connect(self._on_state)
        p.playStarted.connect(self._on_play_started)
        p.positionChanged.connect(self._on_position)
        p.pathChanged.connect(self._refresh_path)
        p.cacheChanged.connect(self._refresh_ram_only)
        p.errorRaised.connect(
            lambda m: self.status.showMessage(m, 6000))
        p.queueChanged.connect(
            lambda: (self.console.set_queue(
                [i.ref_json() for i in p.queue]),
             self.console.set_playing(
                 p.active_queue_index(), paused=p.is_paused()),
             self._refresh_cover_context()))

        bar.playToggled.connect(self._play_toggle)
        bar.stopRequested.connect(p.stop)
        bar.nextRequested.connect(lambda: p.next_track(False))
        bar.prevRequested.connect(p.prev_track)
        bar.shuffleToggled.connect(self._toggle_shuffle)
        bar.repeatCycled.connect(self._cycle_repeat)
        bar.seekRequested.connect(self._on_seek)
        bar.volumeChanged.connect(p.set_volume)
        bar.volumeChanged.connect(
            lambda v: (self.settings.set("volume", v),
                       self._mpris.update_volume(v)
                       if hasattr(self, "_mpris") else None))
        bar.deviceSelected.connect(self._select_device)
        # round 36: the album/artist lines of the now-playing block
        # jump to the matching library views
        bar.albumRequested.connect(self._goto_bar_album)
        bar.artistRequested.connect(self._goto_bar_artist)
        # round 38: Play Queue drawer toggle
        bar.queueRequested.connect(self._toggle_queue)
        # round 49: the COVER VIEW no longer carries its own seek
        # (transport is consolidated in the bottom player bar)
        # console controls
        self.console.eq.btnOn.clicked.connect(
            lambda: (self.settings.set("eq",
                                       p.eq_state.to_json()),
                     self._refresh_path()))
        self.console.eq.btnBypass.clicked.connect(
            lambda: (self.settings.set("eq",
                                       p.eq_state.to_json()),
                     self._refresh_path()))
        # round 42: full station-browser (cards + inline stream table)
        self.radioPage.stationPlayRequested.connect(
            self._play_radio)
        self.radioPage.stationNotice.connect(
            lambda t: self.status.showMessage(t, 4000))
        self.player.icyChanged.connect(self._on_icy)
        # round 51 Audio CD — table signals reuse the exact library
        # play/queue/playlist slots; control bar has its own handlers
        self.cdPage.playRequested.connect(self._cd_play)
        self.cdPage.pauseToggleRequested.connect(self.player.toggle_pause)
        self.cdPage.addQueueRequested.connect(
            lambda items: (self.player.append_queue(
                [TrackRef.from_json(i) for i in items]),
             self.status.showMessage(
                 f"Queued {len(items)} CD tracks", 2000)))
        self.cdPage.addPlaylistRequested.connect(
            self._add_to_named_playlist)
        self.cdPage.reloadRequested.connect(self._cd_reload)
        self.cdPage.ejectRequested.connect(self._cd_eject)
        self.cdPage.shareToggled.connect(self._cd_share)
        self.cdPage.addRemoteRequested.connect(self._cd_add_remote)
        self.cdPage.removeRemoteRequested.connect(self._cd_remove_remote)
        self.cdPage.driveSelected.connect(self._cd_pick)
        # round 52: manual Search Metadata… (dialog → workers)
        self.cdPage.searchGoRequested.connect(self._cd_search_go)
        self.cdPage.applyMetaRequested.connect(self._cd_apply_meta)
        # Phase 4A Step C: btnSink / refresh はプラットフォーム別
        # ハンドラ経由（Linux 経路は従来と完全同一、macOS は
        # _toggle_mac_capture / force=True 更新のみ）。
        self.capturePage.btnSink.toggled.connect(
            self._toggle_capture_sink)
        self.capturePage.btnDaemon.toggled.connect(
            self._toggle_daemon)
        # round 44: latency = segment buttons (10/20/50 ms) instead
        # of the old combo; the read-back comes from pw-metadata
        self.capturePage.latencyRequested.connect(
            lambda us: (capture.set_latency(us),
                        self._refresh_capture_status()))
        self.capturePage.routeRequested.connect(self._toggle_route)
        self.capturePage.refreshRequested.connect(
            self._on_capture_refresh)
        self.capturePage.streamMoveRequested.connect(
            self._move_stream)
        # Phase 4A Step C: macOS 仮想入力コンボの選択変更信号
        self.capturePage.macInputChanged.connect(
            self._on_mac_capture_input_changed)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(400)
        # round 44: meter feed needs ~12 fps while the page is open
        # round 48: the RAM: suffix must grow live while the
        # background preload fills the cache (1 s cadence)
        self._ram_timer = QTimer(self)
        self._ram_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._ram_timer.timeout.connect(self._ram_tick)
        self._ram_timer.start(1000)
        # v1.5.0: page-scoped timers — _cap_timer (80ms) and
        # _cd_cache_timer (1000ms) run ONLY while their page is active
        # (zero background wakeups when listening to music).
        self._cap_timer = QTimer(self)
        self._cap_timer.timeout.connect(self._cap_tick)
        # batch4: the periodic status poll (pactl/pw-metadata reads
        # for the streams table etc.) runs on a WORKER thread — the
        # 80 ms UI timer must never block on subprocesses even with
        # the short-TTL cache in capture.py.
        self._cap_poll_busy = False
        self._cap_poll_done = _CdWorkerDone(self)
        self._cap_poll_done.done.connect(self._cap_poll_slot)
        # batch5: re-pin the ffmpeg capture INPUT after any default-
        # sink change (Route All / device select). worker + Signal
        # bridge — pactl must never block the GUI thread.
        self._cap_pin_busy = False
        self._cap_pin_done = _CdWorkerDone(self)
        self._cap_pin_done.done.connect(self._cap_pin_slot)
        # v1.6.0: Never pre-warm Radio Browser API + 6-thread HTTPS logo
        # scraping at app startup (measured 25-39% CPU for 3-4 min on
        # Mac Studio right after launch even when only playing local WAVs).
        # Radio loads lazily from SQLite cache on first visit to Internet Radio.
        # round 44: the capture path is always-on while its
        # conditions hold (virtual sink loaded + Desktop mode)
        self._defer_once(1200, self._sync_capture_engine)
        # Pre-warm capture status and pre-polish hidden stack pages early
        # so the very first click on System Capture / Audio CD / Artists
        # never pays first-time QSS polish or initial probe latency.
        self._defer_once(250, self._start_capture_poll)
        self._defer_once(350, self._prewarm_views)
        # round 47: if a 優先 DAC is configured, assert it as the
        # OS default on Desktop mode (measured silence when the
        # default had drifted to an HDMI sink)
        self._defer_once(1200, self._ensure_output_route)
        # round 51 Audio CD: share-server if configured (--cd-server
        # or the page toggle persisted), drive presence polled at 5 s
        self.cd_server = None
        self._cd_worker_busy = False
        self._cd_done_sig = _CdWorkerDone(self)
        self._cd_done_sig.done.connect(self._cd_done_slot)
        self._cd_pending = None
        # batch4: the 5 s presence poll (detect_drives + quick_probe
        # open() calls) runs on a worker too — the GUI thread used to
        # block on the optical drive every 5 seconds.
        self._cd_poll_busy = False
        self._cd_poll_done = _CdWorkerDone(self)
        self._cd_poll_done.done.connect(self._cd_poll_slot)
        self._defer_once(1800, self._cd_autostart)
        self._cd_timer = QTimer(self)
        self._cd_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._cd_timer.timeout.connect(self._cd_tick)
        if sys.platform == "linux":
            self._cd_timer.start(5000)
        self._cd_cache_timer = QTimer(self)
        self._cd_cache_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._cd_cache_timer.timeout.connect(self._cd_cache_tick)
        self._sync_audiophile_silence()
        self.console.queuePlayAt.connect(self._play_queue_at)
        self.console.queuePauseToggle.connect(self.player.toggle_pause)

    # ---------- playlists ----------
    def _create_playlist_safe(self, name: str) -> int | None:
        """playlists.name is UNIQUE: creating / saving with an
        existing name used to raise sqlite3.IntegrityError straight
        out of a clicked button (crash dialog, playlist half-built).
        Now: friendly notice, no new playlist (batch-3 spec)."""
        try:
            return self.db.create_playlist(name)
        except sqlite3.IntegrityError:
            self.status.showMessage(
                f"A playlist named “{name}” already exists",
                5000)
            return None

    def _new_playlist(self) -> None:
        try:
            name, ok = inputs.ask_text(self, self.spec.font,
                                       "New Playlist",
                                       "Playlist name:")
        finally:
            inputs.reset_button_hover(self.sidebar.btnNewPl)
        if ok and name.strip():
            pid = self._create_playlist_safe(name.strip())
            if pid is None:
                return
            self.sidebar.refresh_playlists()
            self._open_playlist(pid)

    def _open_playlist(self, pid: int) -> None:
        # round 33: while a playlist is shown its row is the ONLY
        # highlighted entry — the nav tree keeps no current/selected
        # item (both-highlighted looked broken). Clearing current
        # also makes every later nav-row click a real selection
        # change again.
        t = self.sidebar.tree
        t.clearSelection()
        t.setCurrentItem(None)
        self.show_view("playlist")
        self.pagePlaylist.load(pid)
        self._sync_playlist_playing(pid)

    def _sync_playlist_playing(self, pid: int | None,
                               active_row_override: int | None = None
                               ) -> None:
        cur = self.player.current
        if cur is not None and self._play_state in ("playing", "paused"):
            if active_row_override is not None:
                active_row = active_row_override
            elif self._playing_playlist_pid == pid:
                active_row = self.player.active_queue_index()
            else:
                active_row = -1
            self.pagePlaylist.tracks.set_playing(
                cur.track_id, paused=(self._play_state == "paused"),
                ref=cur, active_row=active_row)

    def _pl_remove_rows(self, rows: list[int]) -> None:
        """Remove tracks from the current playlist (DB list entries only;
        audio files on disk are NEVER touched)."""
        pid = self.pagePlaylist.pid
        if pid is None:
            return
        uniq = sorted({int(r) for r in rows if int(r) >= 0}, reverse=True)
        if not uniq:
            return
        tbl = self.pagePlaylist.tracks
        prev_scroll = tbl.verticalScrollBar().value()
        total_before = len(self.pagePlaylist.order)
        for r in uniq:
            self.db.remove_item(pid, r)
        self.pagePlaylist.load(pid)
        if (self._playing_playlist_pid == pid
                and len(self.player.queue) == total_before):
            self.player.remove_queue(uniq)
        vsb = tbl.verticalScrollBar()
        vsb.setValue(min(prev_scroll, vsb.maximum()))
        self._sync_playlist_playing(pid)
        self.sidebar.refresh_playlists()
        n = len(uniq)
        self.status.showMessage(
            f"Removed {n} track{'s' if n != 1 else ''} from playlist", 3000)

    def _pl_remove_sel(self) -> None:
        if self.pagePlaylist.pid is None:
            return
        rows = sorted({i.row() for i in
                       self.pagePlaylist.tracks.selectedIndexes()})
        self._pl_remove_rows(rows)

    def _pl_clear(self) -> None:
        if self.pagePlaylist.pid is None:
            return
        # bulk DELETE (the old per-item remove_item(0) loop was one
        # DELETE + renumbering UPDATE per item for a single click)
        self.db.clear_playlist(self.pagePlaylist.pid)
        self.pagePlaylist.load(self.pagePlaylist.pid)
        self.sidebar.refresh_playlists()

    def _pl_drop_hook(self, src_rows, target, payload) -> None:
        pid = self.pagePlaylist.pid
        if pid is None:
            return
        tbl = self.pagePlaylist.tracks
        prev_scroll = tbl.verticalScrollBar().value()
        total_before = len(self.pagePlaylist.order)
        sel_after: list[int] = []
        moved_sel: list[int] = []
        if payload:
            ins = max(0, min(int(target), total_before))
            self.db.add_items(pid, payload, at=target)
            sel_after = list(range(ins, ins + len(payload)))
        elif src_rows:
            # round 30: multiple dragged rows are moved together
            moved_sel = sorted({r for r in src_rows if 0 <= r < total_before})
            ins = max(
                0,
                min(int(target) - sum(1 for r in moved_sel if r < int(target)),
                    total_before - len(moved_sel)))
            self.db.move_items(pid, list(src_rows), target)
            sel_after = list(range(ins, ins + len(moved_sel)))
        self.pagePlaylist.load(pid)
        # Keep the live Play Queue in sync when editing the playing playlist
        if self._playing_playlist_pid == pid:
            if payload and len(self.player.queue) == total_before:
                refs = [TrackRef.from_json(d) for d in payload
                        if isinstance(d, dict)]
                if refs:
                    self.player.insert_queue(int(target), refs)
            elif moved_sel:
                if len(self.player.queue) == total_before:
                    self.player.move_queue_block(moved_sel, int(target))
                elif self.player.is_running():
                    refs = [TrackRef.from_json(d)
                            for d in self.pagePlaylist.order]
                    self.player.sync_queue_order(refs)
        if sel_after:
            tbl.select_rows(sel_after)
        vsb = tbl.verticalScrollBar()
        vsb.setValue(min(prev_scroll, vsb.maximum()))
        self._sync_playlist_playing(pid)

    def _playlist_deleted(self, pid: int) -> None:
        """Round 30: deleting the playlist that is currently open
        must clear the page and move the app to Albums (the user
        asked for exactly this fallback)."""
        if self.pagePlaylist.pid != pid:
            return
        self.pagePlaylist.pid = None
        self.pagePlaylist.order = []
        self.pagePlaylist.tracks.set_items([])
        self.pagePlaylist.lblName.setText("")
        self.pagePlaylist.lblInfo.setText("")
        self.sidebar.select_nav("albums")
        self.status.showMessage("Playlist deleted", 2500)

    def _export_playlist(self, pid) -> None:
        """Round 32: save the playlist as an Audirvana/foobar2000
        compatible .m3u8 (UTF-8, #EXTM3U/#EXTINF, absolute paths,
        no duplicated consecutive WAV of image-CUE tracks)."""
        if pid is None:
            return
        name = ""
        for p in self.db.list_playlists():
            if p["id"] == pid:
                name = p["name"]
                break
        safe = re.sub(r'[\\/:*?"<>|]', " ", name).strip() or \
            "playlist"
        default = os.path.join(os.path.expanduser("~"),
                               f"{safe}.m3u8")
        path, _flt = QFileDialog.getSaveFileName(
            self, "Export Playlist", default,
            "Extended M3U8 Playlist (*.m3u8);;"
            "M3U Playlist (*.m3u)")
        if not path:
            self.status.showMessage("Export cancelled", 2500)
            return
        try:
            n = self.db.export_playlist_m3u8(pid, path)
        except OSError as exc:
            self.status.showMessage(f"Export failed: {exc}", 5000)
            return
        self.status.showMessage(
            f"Playlist exported ({n} entries): {path}", 6000)

    def _import_playlist(self) -> None:
        """v1.5.1: Import an .m3u8 / .m3u playlist (with DB + cross-OS
        path matching and image-CUE track resolution)."""
        start = os.path.expanduser("~")
        try:
            path, _flt = QFileDialog.getOpenFileName(
                self, "Import Playlist", start,
                "Playlist Files (*.m3u8 *.m3u);;All Files (*)")
        finally:
            inputs.reset_button_hover(self.sidebar.btnImportPl)
        if not path:
            self.status.showMessage("Import cancelled", 2500)
            return
        try:
            pid, imported, skipped = self.db.import_playlist_m3u8(path)
        except OSError as exc:
            self.status.showMessage(f"Import failed: {exc}", 5000)
            return
        self.sidebar.refresh_playlists()
        self._open_playlist(pid)
        pl_name = next(
            (p["name"] for p in self.db.list_playlists() if p["id"] == pid),
            os.path.splitext(os.path.basename(path))[0],
        )
        skip_note = f", {skipped} skipped" if skipped else ""
        self.status.showMessage(
            f"Playlist imported: “{pl_name}” ({imported} tracks{skip_note})",
            6000)

    def _add_to_named_playlist(self, name: str) -> None:
        sender = self.sender()
        items = sender.selected_items() if hasattr(
            sender, "selected_items") else []
        for p in self.db.list_playlists():
            if p["name"] == name:
                self.db.add_items(p["id"], items)
                self.sidebar.refresh_playlists()
                self.status.showMessage(
                    f"Added {len(items)} to “{name}”", 3000)
                return

    # ---------- playback ----------
    def _prefetch_album(self, album: dict) -> None:
        if album.get("all") or album.get("id", -1) < 0:
            return
        # v1.6.0: Zero hover DB/disk activity during Pure Direct Silence playback
        if (self.player.mode == "pure"
                and self.player.pure_silence_mode
                and self._play_state == "playing"):
            return
        try:
            rows = list(self.db.album_tracks(album["id"]))
        except sqlite3.Error:
            return
        if not rows:
            return
        try:
            ref = library_db.row_to_ref(rows[0])
            self.player.prefetch(ref.file_path,
                                 ref.start_sample,
                                 ref.end_sample)
        except (OSError, ValueError):
            return

    def _play_from_playlist(self, items: list, start: int = 0
                            ) -> None:
        self._clear_selection()
        self._playing_playlist_pid = self.pagePlaylist.pid
        self._play_items(items, start, keep_playlist_pid=True)

    def _play_album(self, album: dict) -> None:
        if album.get("all"):
            # ALL play-mark (round 21): start everything currently
            # listed in the Artists track table (the artist's whole
            # discography, in jacket order)
            items = list(self.pageArtists.tracks.items)
            if items:
                self._play_items(items, 0)
                self.status.showMessage("Playing: ALL", 2500)
            return
        rows = self.db.album_tracks(album["id"])
        items = [r.ref_json() for r in
                 (library_db.row_to_ref(x) for x in rows)]
        self._play_items(items, 0)
        self.status.showMessage(
            f"Playing: {album.get('title', '')}", 3000)

    # ---------- jacket context menu (round 60, Phase 2) ----------
    def _resolve_album_folder(self, album: dict) -> str:
        """Safe folder resolution: the album dir kept in the DB
        first, then the directory of the CUE, then of the first
        track (albums.dir is empty for multi-file CUEs — measured).
        Returns '' when nothing resolves."""
        try:
            d = str(album.get("dir") or "").strip()
            if d and os.path.isdir(d):
                return d
            # TrackRef carries no CUE path — the album row's own
            # cue_path column comes first, then the first track.
            for src in (str(album.get("cue_path") or ""),):
                if src:
                    parent = os.path.dirname(src)
                    if parent and os.path.isdir(parent):
                        return parent
            rows = list(self.db.album_tracks(album["id"]))
            if rows:
                ref = library_db.row_to_ref(rows[0])
                for src in (ref.file_path,):
                    if src:
                        parent = os.path.dirname(str(src))
                        if parent and os.path.isdir(parent):
                            return parent
        except (OSError, sqlite3.Error, KeyError, TypeError,
                ValueError):
            pass
        return ""

    def _open_album_folder(self, album: dict) -> None:
        """Open the album folder in the OS file manager.  Qt's
        QDesktopServices (Linux: Dolphin via xdg-mime; macOS:
        Finder) — never a direct xdg-open subprocess.  A missing
        folder (unmounted drive / moved) only shows a status note;
        no crash, no DB write (the user drops a cover.jpg there and
        presses Rescan Library instead — round 59 flow)."""
        if not isinstance(album, dict) or album.get("all") \
                or int(album.get("id", -1)) < 0:
            return
        target = self._resolve_album_folder(album)
        if not target:
            raw = ""
            for key in ("dir", "dir_path", "cue_path"):
                raw = str(album.get(key) or "")
                if raw:
                    break
            self.status.showMessage(
                f"Folder not found: {raw or album.get('title', '')}",
                4000)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(target))

    def _on_album_fav(self, album_id: int) -> None:
        # round 60 (Phase 3): the heart toggles ONLY the favorite —
        # never a card expand, never a play. All grid pages share the
        # flag through model.set_flag so every view repaints at once.
        if self._scanning or getattr(self, "_closing", False):
            return
        now = self.db.toggle_album_favorite(album_id)
        for page in (self.pageAlbums, self.pageRecent,
                     self.pageArtists.gridPage, self.pageFavAlbums):
            page.model.set_flag(album_id, "favorite", now)
        if self._view in ("fav", "fav_albums"):
            # round 62 (Phase 3): the favorites list itself rebuilds
            # immediately — an un-favorite drops the card, and load()
            # safely closes a still-open inline panel.
            self._load_fav_albums()
        self.status.showMessage(
            "Added album to favorites" if now
            else "Removed album from favorites", 4000)

    def _add_album_to_queue(self, album: dict) -> None:
        """Append this album's full track list (disc/track order —
        album_tracks is ORDER BY disc,number) to the END of the
        current queue.  Player.append_queue extends in place and
        emits queueChanged: the playing track is never interrupted
        or restarted, existing items — including external
        unregistered D&D entries, whose TrackRef objects are reused
        untouched — keep order and flags.  The open drawer and the
        total time refresh immediately; while closed the batch-3
        dirty deferral rebuilds at next open.  Zero tracks is a
        quiet notice, not an error."""
        if not isinstance(album, dict) or album.get("all") \
                or int(album.get("id", -1)) < 0:
            return
        try:
            rows = list(self.db.album_tracks(album["id"]))
        except (OSError, sqlite3.Error, KeyError, TypeError,
                ValueError):
            rows = []
        if not rows:
            self.status.showMessage(
                "No tracks in this album", 3000)
            return
        refs = [library_db.row_to_ref(r) for r in rows]
        self.player.append_queue(refs)
        self.status.showMessage(
            f"Added “{album.get('title', '')}” ({len(refs)} tracks) "
            "to Play Queue", 4000)

    def _play_items(self, items: list, start: int = 0,
                    keep_playlist_pid: bool = False) -> None:
        if not keep_playlist_pid:
            self._playing_playlist_pid = None
        self._ensure_output_route()
        refs = [TrackRef.from_json(i) for i in items]
        self.player.live = all(
            r.fmt.kind == "radio" for r in refs)
        self.player.set_queue(refs, start)
        self.player.play()

    def _play_queue_at(self, row: int) -> None:
        """Play the chosen row in CURRENT QUEUE immediately (works both
        while stopped and while another track is already playing)."""
        self._ensure_output_route()
        self.player.play_at(row)

    def _remember_album(self, album: dict) -> None:
        # round 17: remember the selected album so the player bar's
        # PLAY / SHUFFLE can start it when nothing is queued
        if album.get("all") or album.get("id", -1) < 0:
            self._selected_album = None
        else:
            self._selected_album = dict(album)

    def _clear_selection(self) -> None:
        # a playlist (or any non-album) queue invalidates the album
        # that PLAY/SHUFFLE would otherwise start
        self._selected_album = None

    def _want_selected_album(self) -> bool:
        """PLAY/SHUFFLE while stopped must start the album the user
        just selected — not a stale queue left from a previous
        album (measured: STOP → select another album → PLAY played
        the old queue's track)."""
        sel = getattr(self, "_selected_album", None)
        if not sel or self.player.is_running():
            return False
        if not self.player.queue:
            return True
        return (getattr(self.player.queue[0], "album_id", -1)
                != sel["id"])

    def _start_from_current_source(self) -> bool:
        """Batch7 fix 6 + v1.5.1a: the footer ▶ pressed while STOPPED
        starts what the current page is showing —
        Playlist: plays the displayed playlist from track 1 (index 0);
        Audio CD: the SELECTED row of the loaded disc (no selection
        → track 1, i.e. the disc's ▶ Play All semantics);
        Internet Radio: the stream selected in the open inline, else
        the station's best stream (FLAC/最高ビットレート), else the
        first station in the grid. While anything is (still)
        running this returns False — the normal pause/resume toggle
        rules. Library album pages keep the round 17/18 resume/album
        behaviour untouched."""
        if self.player.is_running():
            return False
        view = getattr(self, "_view", "")
        if view == "playlist":
            items = list(getattr(self.pagePlaylist, "order", []) or [])
            if not items:
                return False
            self._play_from_playlist(items, 0)
            return True
        if view == "cd":
            page = self.cdPage
            if not getattr(page, "_disc", None):
                return False
            items = list(getattr(page.tracks, "items", []) or [])
            if not items:
                return False
            row = page.tracks.currentRow()
            start = row if 0 <= row < len(items) else 0
            self._cd_play(items, start)
            return True
        if view == "radio":
            page = self.radioPage
            model = page.model
            if model.rowCount() == 0:
                return False
            st = None
            idx = page.grid.currentIndex()
            if idx.isValid() and idx.row() < model.rowCount():
                st = model.row_dict(idx.row())
            if st is None and getattr(page, "_shown_sid", ""):
                for r in range(model.rowCount()):
                    cand = model.row_dict(r)
                    if cand.get("sid") == page._shown_sid:
                        st = cand
                        break
            if st is None:
                st = model.row_dict(0)
            streams = st.get("streams") or []
            if not streams:
                return False
            chosen = None
            if (page.inline.isVisible()
                    and page._shown_sid == st.get("sid")):
                sel = page.table._sel_row
                if 0 <= sel < len(streams):
                    chosen = streams[sel]
            if chosen is None:
                best = radio_data.Station.from_dict(
                    st).best_stream()
                chosen = best.to_dict() if best.url else None
            if not chosen:
                return False
            self._play_radio(st, chosen)
            return True
        return False

    def _play_toggle(self) -> None:
        if self._start_from_current_source():
            return
        if self._want_selected_album():
            self._play_album(self._selected_album)
            return
        self._ensure_output_route()
        self.player.toggle_pause()

    def _toggle_shuffle(self) -> None:
        self.player.set_shuffle(self.bar.btnShuffle.isChecked())
        self.status.showMessage(
            "Shuffle ON" if self.player.shuffle else
            "Shuffle OFF", 2000)
        self._refresh_cover_context()
        if hasattr(self, "_mpris"):
            self._mpris.update_modes(self.player.shuffle, self.player.repeat)
        # round 17: pressing SHUFFLE starts playback by itself
        if not self.player.is_running():
            if self._want_selected_album():
                self._play_album(self._selected_album)
            elif self.player.queue:
                self._ensure_output_route()
                self.player.play()

    def _cycle_repeat(self) -> None:
        self.player.set_repeat((self.player.repeat + 1) % 3)
        self.bar.set_repeat(self.player.repeat)
        self._refresh_cover_context()
        if hasattr(self, "_mpris"):
            self._mpris.update_modes(self.player.shuffle, self.player.repeat)

    def _set_mode(self, mode: str) -> None:
        # round 44: release the shared PipeWire output BEFORE the
        # player re-opens the ALSA exclusive device — the capture
        # engine's stream would keep the sink RUNNING and make the
        # hw: open fail (r26 same rule)
        if mode == "pure" and self.cap_engine.active:
            self.cap_engine.stop()
            self.capturePage.set_meter_active(False)
            if sys.platform == "darwin":
                self._refresh_capture_status()
        # On macOS, pin qt_device_desc to the selected physical DAC BEFORE
        # switching into Desktop mode so QtSinkOutput opens the DAC instead
        # of falling back to the Mac Studio built-in speaker.
        if mode == "desktop":
            self._sync_mac_qt_output()
        self.player.set_mode(mode)
        self.bar.set_bit_perfect_lock(mode == "pure")
        self.header.set_mode(mode)
        if self._settings_dlg is not None:
            self._settings_dlg.sync_mode_choice()
        # batch2: the engine owns the RUNTIME EQ bypass now — mirror
        # the effective state onto the EQ page button
        self.console.eq.sync_bypass()
        self._refresh_path()   # OUT chip switches ALSA ⇄ PipeWire
        # batch4: re-pin/unpin the desktop engine output to the
        # physical DAC (Route-All interlock, self-loopback guard)
        self._repin_player_output()
        # round 44: the capture path exists only on the shared
        # (PipeWire) engine — Pure Direct takes the DAC exclusively
        self._sync_capture_engine()
        if mode == "desktop":
            self._ensure_output_route()
        pure_t, desk_t = S.mode_texts("status")
        self.status.showMessage(
            pure_t if mode == "pure" else desk_t, 3000)
        self._sync_audiophile_silence()

    def _sync_audiophile_silence(self) -> None:
        """v1.5.0 Pure Silence: gate FFT tap, 30 fps spectrum painter,
        and non-essential QTimers so Pure Direct playback runs with
        near-zero CPU/UI wakeups."""
        idx = self.stack.currentIndex()
        in_silence = (
            self.player.mode == "pure"
            and bool(self.player.pure_silence_mode)
            and self._play_state == "playing"
            and not self.player.live
        )
        # FFT runs ONLY while COVER VIEW is visible and not silenced
        self.player.spectrum_enabled = (
            idx == 2 and not in_silence and self.direct.spectrum.mode != "off")
        self.direct.set_silenced(in_silence)

        # Page-scoped timers (never tick off-page or during silence)
        # v1.6.0: Pause Radio's 6-thread logo/homepage scraper whenever off
        # the Internet Radio page or during Pure Direct Silence playback so
        # local album playback hits 0.0% CPU immediately from second 0.
        self.radioPage.set_logos_paused(in_silence or idx != 3)

        if idx == 4 and not in_silence:
            if not self._cap_timer.isActive():
                self._cap_timer.start(80)
        else:
            self._cap_timer.stop()

        if idx == 5 and not in_silence:
            if not self._cd_cache_timer.isActive():
                self._cd_cache_timer.start(1000)
        else:
            self._cd_cache_timer.stop()

        # Housekeeping timers: paused during Pure Silence playback
        self.header.set_update_blink_paused(in_silence)
        if self._settings_dlg is not None:
            self._settings_dlg.set_update_blink_paused(in_silence)
        if in_silence:
            self._timer.stop()
            self._ram_timer.stop()
            self._cd_timer.stop()
        else:
            if not self._timer.isActive():
                self._timer.start(400)
            if not self._ram_timer.isActive():
                self._ram_timer.start(1000)
            if (sys.platform == "linux" or idx == 5) and \
                    not self._cd_timer.isActive():
                self._cd_timer.start(5000)
            elif sys.platform != "linux" and idx != 5:
                self._cd_timer.stop()

    def _open_sysopt_settings(self) -> None:
        """design-finish round 1: OPT badge click = open the Sys-
        Optimizer settings tab (the on/off master switch lives in the
        dialog; the badge itself only reports state via its LED)."""
        self.open_settings(tab=SettingsDialog.TAB_SYSOPT)

    def _update_sysopt_badge(self) -> None:
        if sys.platform == "linux":
            ok = optimizer.rtprio_available()
            detail = (f"rtprio={'ok' if ok else 'not set'}, "
                      f"memlock={optimizer.memlock_kb()}KiB, "
                      f"baloo={optimizer.baloo_status()}\n"
                      "Setup script: scripts/setup_optimizer.sh")
        else:
            # Phase 2B (user rule): rtprio / baloo are Linux-only
            # machinery — on macOS they must NEVER turn the badge
            # into OPT ON*.  The one privilege that exists here is
            # mlock (RLIMIT_MEMLOCK): unlimited or a ≥2 GiB budget
            # = fully effective, LED green, no asterisk.
            mk = optimizer.memlock_kb()
            ok = mk < 0 or mk >= 2 * 1024 * 1024
            mk_t = "unlimited" if mk < 0 else f"{mk}KiB"
            # Phase 2D-3: the sleep-suppression state is part of
            # the honest macOS optimizer picture (live child).
            caf_t = "on" if self.player.sleep_guard.active else (
                "standby" if self.player.opt_caf else "off")
            detail = (f"memlock={mk_t}, caffeinate={caf_t}\n"
                      "macOS: SCHED_FIFO (rtprio) / baloo not applicable "
                      "(CoreAudio manages real-time playback)")
        self.header.set_sysopt(
            self.player.optimize, detail, available=ok)

    def _sync_mac_qt_output(self, dev_id: str | None = None) -> None:
        """macOS Desktop/DSP output routing: keep player.qt_device_desc
        pinned to the selected (or auto-picked USB) physical DAC so
        switching Pure Direct -> Desktop never falls back to the Mac
        Studio built-in speaker."""
        if sys.platform != "darwin":
            return
        try:
            self.player.qt_device_desc = (
                self._capture_output_desc(pref_override=dev_id) or "")
        except Exception:
            pass

    def _defer_once(self, ms: int, fn) -> QTimer:
        """Single-shot child QTimer owned by MainWindow so closeEvent()
        cancels it cleanly (prevents stale startup callbacks firing after
        window teardown or leaking across tests)."""
        t = QTimer(self)
        t.setSingleShot(True)

        def _fire() -> None:
            t.deleteLater()
            if getattr(self, "_closing", False):
                return
            fn()

        t.timeout.connect(_fire)
        t.start(int(ms))
        return t

    def _ensure_output_route(self) -> None:
        if getattr(self, "_closing", False):
            return
        """Round 47: with an explicit 優先 DAC, the Desktop engine
        feeds whatever the OS default sink is (QMediaDevices) — if
        that drifted to another device (measured: HDMI) the app was
        silent even though the header correctly showed the DAC. The
        declared priority DAC must therefore BE the default while
        Desktop playback starts."""
        if sys.platform == "darwin":
            # Avoid synchronous QMediaDevices.audioOutputs() on the GUI thread
            # while pure-audio-engine holds CoreAudio HogMode (prevents macOS
            # beachball when switching WAV Pure Direct -> Internet Radio).
            if (self.player._engine == "coreaudio"
                    and self.player.qt_device_desc):
                return
            self._sync_mac_qt_output()
            return
        if sys.platform != "linux":
            return
        hw = str(self.settings.get("priority_dac", "") or "")
        if not hw or self.player.mode == "pure":
            return
        # batch4: while Route-All is ON the OS default is
        # INTENTIONALLY our virtual sink (the user routed desktop
        # audio through the EQ) — writing the 優先 DAC back would
        # silently undo the routing on the next track. The capture
        # engine pins the physical DAC itself (qt_device_desc).
        if capture.default_sink() == capture.SINK_NAME:
            return
        applied = capture.ensure_default_sink(hw)
        if applied:
            self.status.showMessage(
                f"Default sink → {applied} (matched priority DAC)",
                4000)
            QTimer.singleShot(600, self._refresh_path)

    def _select_device(self, dev_id: str) -> None:
        """Output selector / Settings ▸ 優先 DAC choice (round 35):
        the choice must be APPLIED, not just displayed — the header
        DAC chip, the settings value, the OTHER selector widget, and
        the actual engine (idle path or a live re-open via
        player.set_device) all follow immediately.

        Semantics measured per engine:
        - pulse:<sink>        → pactl set-default-sink (PipeWire
          routing) + resolve the wrapped hw:X,0 for the Pure Direct
          engine / Settings sync (may be None for virtual sinks).
        - hw:X,0 (ALSA row)   → Pure Direct uses it directly; in
          Desktop mode the matching PipeWire sink (if any) becomes
          the default so real playback follows too."""
        dev_id = (dev_id or "").strip()
        import subprocess

        from pure_player.core.backends.base import (
            hw_for_pulse_sink,
            sink_for_hw_id,
        )

        def _pactl(args: list[str]) -> None:
            if sys.platform != "linux":
                # Mac Phase 1: pactl is Linux/PipeWire-only.  The
                # rest of this handler (settings, selectors, the
                # DAC chip) still applies — only the command itself
                # must never spawn off Linux.  Linux: unchanged.
                return
            # batch4: every pactl call gets a hard timeout — a hung
            # PipeWire used to freeze this UI-thread handler forever
            try:
                subprocess.run(args, capture_output=True,
                               timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                self.status.showMessage(
                    "pactl did not respond (check PipeWire status)",
                    4000)

        if not dev_id:
            self.settings.set("priority_dac", "")
            self._sync_mac_qt_output("")
            self.player.set_device("")
            self.status.showMessage(
                "Reset to Auto (select USB DAC automatically)", 3000)
        elif dev_id.startswith("pulse:"):
            sink = dev_id.split("pulse:", 1)[1]
            _pactl(["pactl", "set-default-sink", sink])
            hw = hw_for_pulse_sink(sink)
            self.settings.set("priority_dac", hw or "")
            self.player.set_device(hw or "")
            self.status.showMessage(
                f"Default sink → {sink}"
                + (f" (applied to Pure Direct as {hw})"
                   if hw else " (virtual sink: auto physical output)"),
                4000)
        elif any(d.id == dev_id and d.kind == "coreaudio"
                 for d in self.player.devices):
            # Phase 2A-2 (macOS): a CoreAudio UID row — no pactl /
            # PipeWire involvement; the choice drives the
            # Pure Direct hog-mode target AND Desktop QtSinkOutput.
            self.settings.set("priority_dac", dev_id)
            self._sync_mac_qt_output(dev_id)
            self.player.set_device(dev_id)
            name = next((d.name for d in self.player.devices
                         if d.id == dev_id), dev_id)
            self.status.showMessage(
                f"CoreAudio output target: {name}", 4000)
        else:
            self.settings.set("priority_dac", dev_id)
            note = f"ALSA exclusive target: {dev_id}"
            if self.player.mode != "pure":
                sink = sink_for_hw_id(dev_id)
                if sink:
                    _pactl(["pactl", "set-default-sink", sink])
                    note = f"Output for {dev_id} → {sink}"
                else:
                    note = (f"{dev_id}: no matching PipeWire sink "
                            "(available for Pure Direct exclusive)")
            self.player.set_device(dev_id)
            self.status.showMessage(note, 4000)
        # keep the two selectors (bottom combo + Settings dialog)
        # showing the device actually in use (user: 同期すること)
        self._sync_output_selectors(dev_id)
        # the DAC chip must reflect the new output immediately, not
        # stay "default sink" (user round 25: 出力先を変えても表示が
        # 変わっていなかった → pactl 実行後に再評価; round 35: ALSA
        # rows were inert entirely)
        self._refresh_path()
        # measured (round 35 real machine): QMediaDevices follows a
        # pactl set-default-sink with a short delay — one immediate
        # pass plus one settling pass (~0.6 s) converges on the
        # real sink description (same pattern as round 9's header).
        QTimer.singleShot(600, self._refresh_path)
        # round 44: the capture engine follows the same target rules
        # (batch4: the desktop engine's output pin follows too)
        self._repin_player_output()
        self._sync_capture_engine()

    def _sync_output_selectors(self, raw: str = "") -> None:
        """Re-select the matching row in the bottom combo AND the
        Settings ▸ Audio ▸ 優先 DAC list (both blockSignals inside
        their setter, so no signal echo)."""
        pref = raw
        if not pref or not any(
                d.id == pref for d in self.player.devices):
            pref = str(self.settings.get("priority_dac", "") or "")
        if not pref:
            from pure_player.core.backends.base import (
                auto_pick_device,
            )
            dac = auto_pick_device(self.player.alsa_devices)
            if dac is not None:
                pref = dac.id
        self.bar.set_devices(self.player.devices, pref)
        if self._settings_dlg is not None:
            self._settings_dlg.sync_dac_choice()

    def _on_play_started(self) -> None:
        self.console.set_playing(
            self.player.active_queue_index(),
            paused=self.player.is_paused())

    # ---------- player signals ----------
    def _on_state(self, state: str) -> None:
        self._play_state = state
        self.bar.set_playing(state == "playing")
        if state == "stopped":
            # playing-row color returns to normal (round 15)
            self._set_all_playing(None)
            self.console.set_playing(-1, paused=False)
            # batch4: a stopped stream must not keep the radio page
            # in its "playing" look — highlight + ICY are LIVE-only,
            # and player.live itself is a MainWindow-managed flag.
            # Guard against a delayed "stopped" signal from a previous
            # worker clobbering a newly started radio stream (while still
            # clearing immediately on an explicit STOP).
            really_stopped = (
                not self.player.is_running()
                or (self.player._stop.is_set()
                    and not getattr(self.player, "_restart", False))
            )
            if self.player.live and really_stopped:
                self.player.live = False
                self.radioPage.set_playing_stream("")
                self.radioPage.set_now_playing("")
        elif state in ("playing", "paused"):
            paused = (state == "paused")
            for t in self._track_tables():
                t.set_paused(paused)
            self.console.set_paused(paused)
        self._sync_audiophile_silence()
        self._refresh_cover_context()
        if hasattr(self, "_mpris"):
            self._mpris.update_state(state)
        if hasattr(self, "_mac_media"):
            self._mac_media.update_state(state)
        self.status.showMessage(
            {"playing": "Playing", "paused": "Paused",
             "stopped": "Stopped"}.get(state, state), 2000)

    def _track_tables(self) -> list:
        tables = [self.pageArtists.tracks, self.pagePlaylist.tracks,
                  self.cdPage.tracks]
        for pg in (self.pageAlbums, self.pageRecent,
                   self.pageFavAlbums):
            if pg.tracks is not None:
                tables.append(pg.tracks)
        return tables

    def _set_all_playing(self, track_id, album_id=None,
                         ref=None, paused: bool | None = None) -> None:
        pl_active_row = (
            self.player.active_queue_index()
            if (self._playing_playlist_pid is not None
                and self._playing_playlist_pid == self.pagePlaylist.pid
                and (track_id or ref is not None))
            else -1
        )
        for t in self._track_tables():
            if t is self.pagePlaylist.tracks:
                t.set_playing(track_id, paused=paused, ref=ref,
                              active_row=pl_active_row)
            else:
                t.set_playing(track_id, paused=paused, ref=ref)
        # the jacket play-mark turns green for the playing album
        for gp in (self.pageAlbums, self.pageRecent,
                   self.pageArtists.gridPage, self.pageFavAlbums):
            gp.set_playing_album(album_id)

    def _on_track(self, ref) -> None:
        if ref is None:
            self._set_all_playing(None)
            self.console.set_playing(-1, paused=False)
            self.radioPage.set_playing_stream("")
            return
        # the bar keeps showing this track after stop/pause — the
        # round 36 jump lines must resolve to the SAME track the
        # text shows, not to a cleared player.current
        self._last_bar_ref = ref
        # the green ▶/❚❚ mark + SUCCESS row text (round 15 / v1.6.2) —
        # every open track table marks the playing track; the album's
        # jacket shows the green play-mark (round 16)
        paused = self.player.is_paused()
        self._set_all_playing(ref.track_id,
                              getattr(ref, "album_id", None),
                              ref=ref, paused=paused)
        # round 39: the CURRENT QUEUE list marks the playing row in
        # SUCCESS green, same convention as every track table
        self.console.set_playing(
            self.player.active_queue_index(), paused=paused)
        # round 42: mark the playing stream row in the radio inline
        # (batch4: switching source radio→file must CLEAR the old
        # station's playing-row highlight and stale ICY text)
        if getattr(ref.fmt, "kind", "") == "radio":
            self.radioPage.set_playing_stream(ref.file_path)
            self.radioPage.set_now_playing(self._radio_icy or "")
        else:
            if self.player.live:
                self.player.live = False
            self.radioPage.set_playing_stream("")
            self.radioPage.set_now_playing("")
        self._update_bar(ref)
        line1, cover, pix2 = self._bar_texts(ref)
        console_pix = pix2
        if getattr(ref.fmt, "kind", "") == "radio":
            st = self._radio_ctx.get(ref.file_path) or {}
            st_name = st.get("name") or ref.title
            apx = self.console.art_px()
            console_pix = (logo_pixmap(st, apx)
                           or station_placeholder(st_name, apx))
        self.console.set_now(
            line1, ref.album, ref.performer,
            ref.fmt.in_text(), console_pix, art_path=cover)
        self.direct.set_track(
            line1, ref.performer, ref.album,
            self._cover_in_text(), "…", pix2,
            art_path=cover)
        self._refresh_cover_context()
        if hasattr(self, "_mpris"):
            self._mpris.update_track(
                ref, cover_path=cover,
                icy_title=self._radio_icy if self.player.live else "",
                live=self.player.live)
        if hasattr(self, "_mac_media"):
            self._mac_media.update_track(
                ref, cover_path=cover,
                icy_title=self._radio_icy if self.player.live else "")

    def _cover_in_text(self) -> str:
        """COVER VIEW 4th line IN part: full measured format for
        files, real codec label for streams (round 42 rules)."""
        ref = self.player.current
        if ref is None:
            return "—"
        if self.player.live or \
                getattr(ref.fmt, "kind", "") == "radio":
            return ("RADIO • "
                    + (getattr(ref.fmt, "codec_label", "")
                       or "STREAM"))
        return ref.fmt.in_text()

    def _bar_texts(self, ref):
        """(line1 text, cover path|'', thumbnail pixmap) — the radio
        branch (round 42) uses the station logo + ICY title; library
        tracks keep jacket artwork."""
        tpx = self.bar.thumb.width() or int(self.spec.factor * 64)
        from pure_player.ui.icons import vinyl
        if getattr(ref.fmt, "kind", "") == "radio":
            st = self._radio_ctx.get(ref.file_path) or {}
            st_name = st.get("name") or ref.title
            line1 = self._radio_icy or st_name
            pix = logo_pixmap(st, tpx) \
                or station_placeholder(st_name, tpx)
            return line1, "", pix
        row = self.db.track_row(ref.track_id) if ref.track_id \
            else None
        cover = ""
        if getattr(ref.fmt, "kind", "") == "cdda":
            # round 51: the Audio CD page's cached cover serves the
            # bar/COVER VIEW too (there is no DB row for a CD)
            cover = self.cdman.cover_path_for(ref.file_path)
            pix = (cover_pixmap(cover, tpx)
                   if cover else vinyl(tpx))
            return ref.title, cover, pix
        if row:
            cover = row["cover_path"] or ""
        if not cover and ref.file_path:
            cover = library_tagging_cover(ref.file_path)
        pix = (cover_pixmap(cover, tpx)
               if cover else vinyl(tpx))
        return ref.title, cover, pix

    def _update_bar(self, ref) -> None:
        if ref is None:
            return
        if getattr(ref.fmt, "kind", "") == "radio":
            st = self._radio_ctx.get(ref.file_path) or {}
            st_name = st.get("name") or ref.title
            line1 = self._radio_icy or st_name
            tpx = self.bar.thumb.width() or int(
                self.spec.factor * 64)
            pix = logo_pixmap(st, tpx) \
                or station_placeholder(st_name, tpx)
            # spec order: title / FORMAT line / station line
            self._last_radio_fmt_text = ref.fmt.radio_text()
            self.bar.set_track(line1, st_name,
                               self._last_radio_fmt_text, pix,
                               live=True,
                               album_ok=False,
                               artist_ok=bool(ref.file_path))
            return
        line1, cover, pix = self._bar_texts(ref)
        aid = int(getattr(ref, "album_id", 0) or 0)
        album_ok = bool(aid) and bool(self.db.album_tracks(aid))
        performer = ref.performer or ""
        artist_ok = bool(performer) and self.db.artist_exists(
            performer)
        self.bar.set_track(
            line1, performer, ref.album, pix,
            live=self.player.live,
            album_ok=album_ok, artist_ok=artist_ok)

    def _on_icy(self, text: str) -> None:
        """Round 42: live ICY StreamTitle → bar line 1 + the inline
        panel's Now Playing."""
        self._radio_icy = text or ""
        ref = self.player.current or self._last_bar_ref
        if ref is not None and getattr(ref.fmt, "kind", "") \
                == "radio":
            self._update_bar(ref)
            st = self._radio_ctx.get(ref.file_path) or {}
            st_name = st.get("name") or ref.title
            pix_lg = logo_pixmap(st, 560) or station_placeholder(st_name, 560)
            pix_sm = logo_pixmap(st, 136) or station_placeholder(st_name, 136)
            title = self._radio_icy or ref.title
            self.direct.set_track(
                title,
                ref.performer, ref.album,
                self._cover_in_text(), "…",
                pix_lg, art_path="")
            self.console.set_now(
                title, ref.album, ref.performer,
                ref.fmt.radio_text(), pix_sm, art_path="")
            if hasattr(self, "_mpris"):
                self._mpris.update_track(
                    ref, icy_title=self._radio_icy, live=True)
            if hasattr(self, "_mac_media"):
                self._mac_media.update_track(
                    ref, icy_title=self._radio_icy)
        self.radioPage.set_now_playing(text or "")

    def _find_album_index(self, page, album_id: int):
        m = page.model
        for i in range(m.rowCount()):
            idx = m.index(i, 0)
            d = m.data(idx, Qt.ItemDataRole.UserRole + 1)
            if d and d.get("id") == album_id:
                return idx
        return None

    def _goto_bar_album(self) -> None:
        """Round 36: the bar's album line → Albums view, that album
        selected + revealed, inline track list expanded."""
        ref = self.player.current or getattr(
            self, "_last_bar_ref", None)
        if ref is None:
            return
        aid = int(getattr(ref, "album_id", 0) or 0)
        if not aid:
            return
        # single indexed lookup (this used to linear-scan every
        # album row — 1,473 rows on the real library)
        hit = self.db.album_by_id(aid)
        row = dict(hit) if hit is not None else None
        if row is None:
            self.status.showMessage(
                "Album not found in library", 2000)
            return
        self.show_view("albums")
        page = self.pageAlbums
        idx = self._find_album_index(page, aid)
        if idx is None and \
                self.sidebar.searchEdit.text().strip():
            # the live-search filter hid it — clear and retry
            self.sidebar.searchEdit.clear()
            idx = self._find_album_index(page, aid)
        if idx is not None:
            page.grid.setCurrentIndex(idx)
            page.grid.scrollTo(
                idx, QAbstractItemView.ScrollHint.PositionAtCenter)
        # expands the inline track list and emits albumActivated
        # (→ _remember_album)
        page.show_album(row)
        self.status.showMessage(
            f"Jumped to album: {row.get('title', '')}", 2000)

    def _goto_bar_artist(self) -> None:
        """Round 36 + v1.7.1: the bar's 3rd line jumps to Artists for
        local tracks, or to Internet Radio with that station selected
        and its inline detail expanded for radio streams."""
        ref = self.player.current or getattr(
            self, "_last_bar_ref", None)
        if ref is None:
            return
        if getattr(ref.fmt, "kind", "") == "radio":
            self._goto_bar_radio(ref)
            return
        if not ref.performer:
            return
        self.show_view("artists")
        if self.pageArtists.select_artist(ref.performer):
            self.status.showMessage(
                f"Jumped to artist: {ref.performer}", 2000)
        else:
            self.status.showMessage(
                "Artist not found in library",
                2000)

    def _goto_bar_radio(self, ref) -> None:
        """Jump from the player bar's 3rd line (station name) to Internet
        Radio, select that station card, and expand its inline detail."""
        url = str(getattr(ref, "file_path", "") or "")
        st = self._radio_ctx.get(url)
        sid = str((st or {}).get("sid") or "")
        name = str((st or {}).get("name") or getattr(ref, "title", "") or "")
        self.show_view("radio")
        if self.radioPage.select_and_show_station(
                sid=sid, url=url, fallback=st):
            self.status.showMessage(
                f"Jumped to station: {name}", 2000)
        else:
            self.status.showMessage(
                "Station not found in Internet Radio", 2000)

    # ---------- Play Queue drawer (round 38) ----------
    def _toggle_queue(self) -> None:
        on = self.bar.btnQueue.isChecked()
        self.queuePanel.setVisible(on)
        if on:
            self.queuePanel.refresh()
        self._position_queue()

    def _position_queue(self) -> None:
        p = self.queuePanel
        if p is None or not p.isVisible():
            return
        try:
            root = p.parent()
            pw = p.panel_width(root.width())
            y = self.header.height()
            h = root.height() - y - self.bar.height()
            p.setGeometry(root.width() - pw, y, pw, max(100, h))
            p.raise_()
        except RuntimeError:
            return  # stale queued call after teardown

    def _save_queue_playlist(self) -> None:
        refs = list(self.player.queue)
        if not refs:
            self.status.showMessage(
                "Queue is empty — nothing to save", 2000)
            return
        name, ok = inputs.ask_text(
            self, self.spec.font, "Save Queue as Playlist",
            "Playlist name:",
            time.strftime("Queue %Y-%m-%d %H:%M"))
        if not ok or not name.strip():
            return
        pid = self._create_playlist_safe(name.strip())
        if pid is None:
            return
        self.db.add_items(pid, [r.ref_json() for r in refs])
        self.sidebar.refresh_playlists()
        self.status.showMessage(
            f"Queue saved as playlist “{name.strip()}” "
            f"({len(refs)} tracks)", 3000)

    def _on_position(self, pos: float, dur: float) -> None:
        self.bar.set_position(pos, dur)

    def _refresh_path(self) -> None:
        """IN / OUT / DAC — three separate live chips in the header
        center (user rule round 25).  IN = decoded source; OUT = the
        output ENGINE in use, which genuinely changes with the mode
        (PipeWire in Desktop, ALSA exclusive in Pure Direct); DAC =
        the device/line format actually written (real sink name in
        Desktop mode — changes when the output selector switches the
        PipeWire default sink; s32 bit-perfect in Pure Direct).
        While idle the same fields show the STANDBY path the player
        would open for the current mode/selection."""
        p = self.player
        item = p.current
        if item is not None:
            # v1.6.5: canonical full-unit header notation (no abbreviations,
            # e.g. "WAV 16bit / 44.1kHz"); full channel/bitrate details stay
            # on the IN chip's tooltip and in EQUALIZER / COVER views.
            in_t = item.fmt.in_text_header()
            in_full = item.fmt.in_text()
        else:
            in_t = in_full = "—"
        if p.backend is not None:
            try:
                engine, dac = p.backend.path_parts()
            except Exception:
                engine, dac = "—", "—"
        else:
            engine, dac = p.predict_path()
        shared = _shared_output_name()
        ca_direct = (engine == "CoreAudio Direct"
                     or engine.startswith("Direct ("))
        if engine == shared:
            tag = ("[DSP active]" if p.bank.active
                   else "[DSP bypassed]")
            dac = f"{dac} {tag}"
        # Build detailed DAC tooltip (physical device name + hw id + OS mixer note)
        dev_label = p.active_dac_label()
        if (sys.platform == "linux" and engine == shared
                and "pure" in (dev_label or "").lower()):
            want = self._preferred_sink_name()
            if want:
                dev_label = capture.sink_display_name(want) or dev_label
        if dev_label:
            dac_full = f"{dev_label} · {dac}"
        else:
            dac_full = dac
        if engine == shared:
            dac_full = (
                f"{dac_full} "
                "(OS shared mixer; DAC rate depends on OS settings)")
        ram = self._ram_text()
        self.header.set_signal_path(in_t, engine, dac, in_full, dac_full)
        self.header.set_ram(ram)
        dsp = ("BYPASS (Bit-Perfect)" if not p.bank.active
               else "EQ ACTIVE")
        self.console.set_path(in_full, dsp, f"{engine} · {dac}")
        # round 39: on the EQUALIZER screen itself, make it visible
        # when the engine bypasses the 64-bit DSP (Pure Direct is
        # bit-perfect by definition; plain EQ OFF/BYPASS is already
        # shown by the ON/BYPASS buttons)
        blocked = engine == "ALSA" or ca_direct
        self.console.set_dsp_running(
            not blocked,
            ("Pure Direct (ALSA exclusive) — bit-perfect, "
             "the 64-bit EQ is not applied")
            if engine == "ALSA"
            else ("Pure Direct (CoreAudio exclusive) — bit-perfect, "
                  "the 64-bit EQ is not applied")
            if blocked else "")
        self.direct.set_paths(self._cover_in_text(), engine)
        # batch2 (H-05) + v1.8.2: if the exclusive open FAILED at track
        # start, the engine runs shared output — sync header, volume lock,
        # and Settings mode selector so the user sees reality AND can retry
        # switching back to Pure Direct without getting deadlocked.
        if getattr(p, "_alsa_failed", False) and p.mode == "pure":
            self.header.set_mode("desktop")
            self.bar.set_bit_perfect_lock(False)
            if self._settings_dlg is not None:
                self._settings_dlg.sync_mode_choice()
        elif p.mode == "pure":
            self.header.set_mode("pure")
            self.bar.set_bit_perfect_lock(True)
            if self._settings_dlg is not None:
                self._settings_dlg.sync_mode_choice()
        self.console.eq.sync_bypass()
        if (item is not None
                and getattr(item.fmt, "kind", "") == "radio"
                and item.fmt.radio_text()
                != getattr(self, "_last_radio_fmt_text", "")):
            self._update_bar(item)

    # ---------- radio (round 42) ----------
    def _play_radio(self, st_dict: dict, stream: dict) -> None:
        self._ensure_output_route()
        st = radio_data.Station.from_dict(st_dict)
        s_ = radio_data.RadioStream.from_dict(stream)
        if not s_.url:
            return
        ref = radio_data.stream_to_ref(st, s_)
        self._radio_ctx[ref.file_path] = st_dict
        self._radio_icy = ""
        self._selected_album = None
        self._playing_playlist_pid = None
        self.player.live = True
        self.player.set_queue([ref])
        self.player.play()
        self.statusBar().showMessage(
            f"Radio: {st.name} — {s_.label}")
        if st_dict.get("api_uuid"):
            click_counter(st_dict["api_uuid"])

    def _ram_text(self) -> str:
        try:
            try:
                cs = self.player.cache_status(poll_engine=False)
            except TypeError:
                cs = self.player.cache_status()
            mb = int(cs.get("usage", 0) or 0) >> 20
        except Exception:
            mb = 0
        return f"• RAM: {mb:,}MB"

    def _refresh_ram_only(self) -> None:
        if getattr(self, "_closing", False):
            return
        try:
            self.header.set_ram(self._ram_text())
            if self.stack.currentIndex() == 5:
                self.cdPage.update_cache(self.player)
            dlg = getattr(self, "_settings_dlg", None)
            if dlg is not None and dlg.isVisible():
                dlg._cache_live()
        except RuntimeError:
            pass

    def _ram_tick(self) -> None:
        self._refresh_ram_only()

    def _prewarm_views(self) -> None:
        """Pre-polish hidden stack pages once after startup so the first
        click on System Capture / Audio CD / Artists / Radio switches in
        one frame without first-time Qt stylesheet polish overhead."""
        try:
            for pg in (self.pageArtists, self.pageRecent,
                       self.pageFavAlbums, self.capturePage,
                       self.cdPage, self.radioPage, self.console):
                pg.ensurePolished()
        except RuntimeError:
            pass

    def _prewarm_radio(self) -> None:
        # v1.6.0: Radio prewarm is lazy (only when Internet Radio is active
        # and not during Pure Direct Silence) — never spawn 6 HTTPS logo
        # threads while listening to local albums.
        if self.stack.currentIndex() != 3:
            self._radio_prewarm_deferred = True
            return
        if (self.player.mode == "pure"
                and bool(self.player.pure_silence_mode)
                and self._play_state == "playing"
                and not self.player.live):
            self._radio_prewarm_deferred = True
            return
        try:
            self.radioPage.prewarm()
        except RuntimeError:
            pass

    def _tick(self) -> None:
        if self.player.live and self.player._icy_title:
            self.radioPage.set_now_playing(
                self.player._icy_title)

    # ---------- display style (100% fixed + Bold Text) ----------
    def apply_display_style(self, bold_ui: bool | None = None,
                            first: bool = False) -> None:
        """Apply the fixed 100% layout tokens and Text Visibility (Bold UI)
        setting across all main UI components without interrupting audio or
        reloading the library."""
        if bold_ui is not None:
            self._bold_ui = bool(bold_ui)
        self._scale_mode = "100"
        self.spec = S.display_spec(bold_ui=self._bold_ui)
        sp = self.spec
        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(S.global_qss(sp))
        self.header.apply_spec(sp)
        self.sidebar.apply_spec(sp)
        self.bar.apply_spec(sp)
        for pg in (self.pageAlbums, self.pageRecent,
                   self.pageFavAlbums):
            pg.apply_spec(sp)
        self.pageArtists.apply_spec(sp)
        self.pagePlaylist.apply_spec(sp)
        self.queuePanel.apply_spec(sp)
        self._position_queue()
        self.direct.apply_spec(sp)
        self.console.apply_spec(sp)
        self.cdPage.apply_spec(sp)
        self.cdPage.update_cache(self.player)
        self.radioPage.apply_spec(sp)
        self.capturePage.apply_spec(sp)
        # design-finish round 1 (user rule): the CONTENT of every
        # page must begin at the exact same lines — one shared
        # margin constant (top 16 / side 20 at 100%).
        for pg in (self.pageAlbums, self.pageRecent,
                   self.pageFavAlbums, self.pageArtists,
                   self.pagePlaylist, self.radioPage, self.cdPage,
                   self.capturePage, self.console, self.direct):
            lay = pg.layout()
            if lay is not None:
                lay.setContentsMargins(*S.page_margins(sp))
        self.status.setFixedHeight(22)
        if not first:
            self.settings.set("bold_ui", self._bold_ui)
            label = "Bold Text" if self._bold_ui else "Standard"
            self.status.showMessage(f"Text Visibility → {label}", 2500)
        if self._settings_dlg is not None:
            self._settings_dlg.refresh_from_state()
        self._sync_header_align()

    def apply_scale(self, mode="100", first: bool = False) -> None:
        """Backward-compatible wrapper: UI Scale is fixed at 100%."""
        self.apply_display_style(self._bold_ui, first=first)

    def _should_auto_check_updates(self) -> bool:
        if os.environ.get("PURE_PLAYER_NO_UPDATE_CHECK") == "1":
            return False
        if os.environ.get("PP_GRAB"):
            return False
        if (os.environ.get("QT_QPA_PLATFORM") or "").lower() == "offscreen":
            return False
        if "pure_player_demo_" in (self.music_root or ""):
            return False
        return True

    def _start_startup_update_check(self) -> None:
        if getattr(self, "_closing", False):
            return
        from pure_player.core import updater

        def _work() -> None:
            res = updater.check_github_release()
            try:
                self._startupUpdChecked.emit(res)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _on_startup_update_checked(self, res: object) -> None:
        if getattr(self, "_closing", False):
            return
        from pure_player.core import updater
        if not isinstance(res, updater.ReleaseCheckResult):
            return
        self._latest_update_check = res
        if res.success and res.has_update:
            self.header.set_update_available(True, res.latest_tag)
            in_silence = (
                self.player.mode == "pure"
                and bool(self.player.pure_silence_mode)
                and self._play_state == "playing"
                and not self.player.live
            )
            self.header.set_update_blink_paused(in_silence)
        else:
            self.header.set_update_available(False)
        if self._settings_dlg is not None:
            self._settings_dlg.apply_update_check_result(res)

    def open_settings(self, *, tab: int | None = None,
                      auto_check_update: bool = False) -> None:
        if self._settings_dlg is None:
            self._settings_dlg = SettingsDialog(self)
        else:
            self._settings_dlg.refresh_from_state()
        target_tab = tab
        if target_tab is None and self.header.has_update:
            target_tab = SettingsDialog.TAB_UPDATE
        if target_tab is not None:
            self._settings_dlg.tabs.setCurrentIndex(target_tab)
        in_silence = (
            self.player.mode == "pure"
            and bool(self.player.pure_silence_mode)
            and self._play_state == "playing"
            and not self.player.live
        )
        self._settings_dlg.set_update_blink_paused(in_silence)
        if self._latest_update_check is not None:
            self._settings_dlg.apply_update_check_result(
                self._latest_update_check
            )
        elif self.header.has_update:
            self._settings_dlg.set_update_available(
                True, self.header._upd_version
            )
        self._settings_dlg.show()
        self._settings_dlg.raise_()
        self._settings_dlg.activateWindow()
        if auto_check_update:
            self._settings_dlg.check_updates_async()

    # ---------- macOS global menu bar & About dialog ----------
    def _init_menu_bar(self) -> None:
        """Build the native global menu bar on macOS (identical pattern
        to Pure Gain & Pure Ripper) without consuming window height on
        Linux."""
        if sys.platform != "darwin":
            return

        mb = self.menuBar()

        # App menu (Qt merges AboutRole / PreferencesRole / QuitRole into
        # macOS's system "Pure Player" menu)
        app_menu = mb.addMenu("Pure Player")
        act_about = QAction("About Pure Player", self)
        act_about.setMenuRole(QAction.MenuRole.AboutRole)
        act_about.triggered.connect(self._show_about)
        app_menu.addAction(act_about)

        act_upd = QAction("Check for Updates…", self)
        act_upd.setMenuRole(QAction.MenuRole.ApplicationSpecificRole)
        act_upd.triggered.connect(
            lambda: self.open_settings(
                tab=SettingsDialog.TAB_UPDATE, auto_check_update=True
            )
        )
        app_menu.addAction(act_upd)

        act_prefs = QAction("Settings…", self)
        act_prefs.setMenuRole(QAction.MenuRole.PreferencesRole)
        act_prefs.setShortcut(QKeySequence.StandardKey.Preferences)
        act_prefs.triggered.connect(self.open_settings)
        app_menu.addAction(act_prefs)
        self._act_prefs = act_prefs

        act_quit = QAction("Quit Pure Player", self)
        act_quit.setMenuRole(QAction.MenuRole.QuitRole)
        act_quit.setShortcut(QKeySequence.StandardKey.Quit)
        # Route through MainWindow.close() so closeEvent cleanly releases
        # CoreAudio exclusive/hog mode, stops the pure-audio-engine process,
        # and persists window geometry & session state.
        act_quit.triggered.connect(self.close)
        app_menu.addAction(act_quit)

        file_menu = mb.addMenu("File")
        act_folder = QAction("Open Music Folder…", self)
        act_folder.triggered.connect(self.open_music_folder)
        file_menu.addAction(act_folder)

        act_rescan = QAction("Rescan Library", self)
        act_rescan.setShortcut(QKeySequence("Ctrl+R"))
        act_rescan.triggered.connect(self.start_scan)
        file_menu.addAction(act_rescan)

        file_menu.addSeparator()
        act_new_pl = QAction("New Playlist…", self)
        act_new_pl.triggered.connect(self._new_playlist)
        file_menu.addAction(act_new_pl)

        act_imp_pl = QAction("Import Playlist…", self)
        act_imp_pl.triggered.connect(self._import_playlist)
        file_menu.addAction(act_imp_pl)

        view_menu = mb.addMenu("View")
        for title, vkey in (
            ("Albums", "albums"),
            ("Artists", "artists"),
            ("Recently Added", "recent"),
        ):
            act = QAction(title, self)
            act.triggered.connect(lambda _=False, k=vkey: self.show_view(k))
            view_menu.addAction(act)
        view_menu.addSeparator()
        for title, vkey in (
            ("Internet Radio", "radio"),
            ("Audio CD", "cd"),
            ("System Capture", "capture"),
        ):
            act = QAction(title, self)
            act.triggered.connect(lambda _=False, k=vkey: self.show_view(k))
            view_menu.addAction(act)
        view_menu.addSeparator()
        for title, vkey in (
            ("Cover View", "cover"),
            ("Equalizer", "eq"),
        ):
            act = QAction(title, self)
            act.triggered.connect(lambda _=False, k=vkey: self.show_view(k))
            view_menu.addAction(act)
        act_queue = QAction("Toggle Play Queue", self)
        act_queue.triggered.connect(lambda: self.bar.btnQueue.click())
        view_menu.addAction(act_queue)
        view_menu.addSeparator()
        act_fs = QAction("Toggle Fullscreen", self)
        act_fs.triggered.connect(self.toggle_fullscreen)
        view_menu.addAction(act_fs)

        play_menu = mb.addMenu("Playback")
        act_play = QAction("Play / Pause", self)
        act_play.triggered.connect(self._play_toggle)
        play_menu.addAction(act_play)
        act_stop = QAction("Stop", self)
        act_stop.triggered.connect(self.player.stop)
        play_menu.addAction(act_stop)
        play_menu.addSeparator()
        act_prev = QAction("Previous Track", self)
        act_prev.triggered.connect(self.player.prev_track)
        play_menu.addAction(act_prev)
        act_next = QAction("Next Track", self)
        act_next.triggered.connect(lambda: self.player.next_track(False))
        play_menu.addAction(act_next)
        play_menu.addSeparator()
        act_shuf = QAction("Toggle Shuffle", self)
        act_shuf.triggered.connect(lambda: self.bar.btnShuffle.click())
        play_menu.addAction(act_shuf)
        act_rep = QAction("Cycle Repeat Mode", self)
        act_rep.triggered.connect(self._cycle_repeat)
        play_menu.addAction(act_rep)

        win_menu = mb.addMenu("Window")
        act_min = QAction("Minimize", self)
        act_min.setShortcut(QKeySequence("Ctrl+M"))
        act_min.triggered.connect(self.showMinimized)
        win_menu.addAction(act_min)
        act_close = QAction("Close Window", self)
        act_close.setShortcut(QKeySequence.StandardKey.Close)
        act_close.triggered.connect(self.close)
        win_menu.addAction(act_close)

    def _show_about(self) -> None:
        arch = _py_platform.machine()
        pure_lbl, desk_lbl = S.mode_texts("short")
        mode_lbl = pure_lbl if self.player.mode == "pure" else desk_lbl
        dac_lbl = self.player.active_dac_label() or "Auto"
        extra_lines = [
            f"Architecture: {arch} &nbsp;|&nbsp; Mode: {mode_lbl}",
            f"Active DAC: {dac_lbl}",
        ]
        if sys.platform == "darwin":
            try:
                from pure_player.core.backends import coreaudio_output as cao
                from pure_player.core.backends import engine_client as ec
                bridge_st = ("available" if cao.is_bridge_available()
                             else "not built")
                eng_st = ("available" if ec.is_engine_available()
                          else "not built")
                extra_lines.append(
                    f"CoreAudio Bridge: {bridge_st} &nbsp;|&nbsp; "
                    f"Pure Audio Engine: {eng_st}"
                )
            except Exception:
                pass
        else:
            extra_lines.append("Audio Backend: ALSA Exclusive / PipeWire")
        QMessageBox.about(
            self,
            "About Pure Player",
            f"<b>Pure Player {__version__}</b><br><br>"
            "Audiophile bit-perfect library player &amp; 64-bit DSP "
            "console.<br>"
            "Direct RAM-to-DAC · 64-bit Float EQ · CUE Gapless · "
            "DSD DoP v1.1 · Internet Radio · Audio CD.<br><br>"
            "<span style='color:#8E95A5; font-size:11px;'>"
            + "<br>".join(extra_lines)
            + "</span>",
        )

    def showEvent(self, ev) -> None:  # noqa: N802
        super().showEvent(ev)
        self._sync_header_align()
        self._position_queue()

    def moveEvent(self, ev) -> None:  # noqa: N802
        super().moveEvent(ev)
        self._record_normal_geometry()

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        self._record_normal_geometry()
        self._sync_header_align()
        self._position_queue()

    def _record_normal_geometry(self) -> None:
        if (self.isVisible() and not self.isMaximized()
                and not self.isFullScreen()):
            self._normal_geo = self.geometry()

    def _restore_window_geometry(self) -> None:
        if not bool(self.settings.get("remember_window_geometry", True)):
            return
        saved = self.settings.get("window_geometry")
        if not isinstance(saved, dict):
            return
        from PySide6.QtGui import QGuiApplication
        screens = []
        if QGuiApplication.platformName() != "offscreen":
            for scr in QGuiApplication.screens():
                ag = scr.availableGeometry()
                if ag.isValid():
                    screens.append((ag.x(), ag.y(), ag.width(), ag.height()))
        res = session.clamp_window_rect(
            saved, screens,
            min_w=self.minimumWidth(), min_h=self.minimumHeight())
        if res is None:
            return
        (x, y, w, h), maximized = res
        self.setGeometry(x, y, w, h)
        self._normal_geo = self.geometry()
        self._start_maximized = bool(maximized)

    def _save_window_geometry(self) -> None:
        if not bool(self.settings.get("remember_window_geometry", True)):
            return
        g = self._normal_geo
        if g is None:
            ng = self.normalGeometry()
            g = ng if (ng.isValid() and ng.width() >= 320
                       and ng.height() >= 240) else self.geometry()
        maximized = (bool(self._was_maximized_before_fs)
                     if self.isFullScreen() else bool(self.isMaximized()))
        self.settings.set("window_geometry", {
            "x": int(g.x()),
            "y": int(g.y()),
            "w": int(g.width()),
            "h": int(g.height()),
            "maximized": maximized,
        })

    def _save_playback_session(self) -> None:
        spath = session.session_file_path(self.settings.path)
        if not bool(self.settings.get("resume_session", False)):
            session.clear_session(spath)
            return
        q = list(self.player.queue)
        if not q:
            session.clear_session(spath)
            return
        idx = self.player.current_queue_index()
        if idx < 0:
            idx = 0
        pos = float(getattr(self.player, "pos_sec", 0.0) or 0.0)
        session.save_session(spath, q, idx, pos)

    def _restore_playback_session(self) -> bool:
        """Restore saved local playback queue and position in standby mode
        (never starts playback or grabs the DAC automatically)."""
        if self.player.queue:
            return False
        spath = session.session_file_path(self.settings.path)
        loaded = session.load_session(spath)
        if loaded is None:
            return False
        refs, idx, pos = loaded
        cur = self.player.stage_session(refs, idx, pos)
        if cur is None:
            return False
        self._last_bar_ref = cur
        self._update_bar(cur)
        line1, cover, _pix = self._bar_texts(cur)
        dur = float(getattr(cur, "duration", 0.0) or 0.0)
        self.bar.set_position(pos, dur)
        pix2 = cover_pixmap(cover, 560) if cover else None
        self.direct.set_track(
            line1, cur.performer, cur.album,
            self._cover_in_text(), "…", pix2, art_path=cover)
        self.console.set_now(
            line1, cur.album, cur.performer,
            cur.fmt.in_text(), _pix, art_path=cover)
        self._refresh_cover_context()
        self._refresh_path()
        self.queuePanel.refresh()
        return True

    def _sync_header_align(self) -> None:
        """The header aligns its mode/OPT columns to the player
        bar's fixed right group — but the bar's own reposition runs
        on a queued timer too. Chaining one more pass (delayed) makes
        the header read the SETTLED bar geometry: measured, the very
        first show left the OPT pill ~77px off because it read the
        label position before the bar layout settled."""
        QTimer.singleShot(0, self.bar._schedule_reposition)
        QTimer.singleShot(80, self.header._schedule_center)
        QTimer.singleShot(0, self._sync_nav_align)
        # settling guard (round 9 lesson): the first pass can read
        # not-yet-activated layouts; one delayed pass re-measures the
        # settled geometry and converges to zero delta.
        QTimer.singleShot(150, self._sync_nav_align)

    def _sync_nav_align(self) -> None:
        """Phase 2D-3 (サイドバー上部余白・LIBRARY見出し消失の根治):
        round 25 の「ジャケット上端を実測して _topPad を伸縮させる
        動的追従」は廃止。macOS ではビュー切替 (albums/artists/
        radio/playlist) や Audio CD / System Capture の非表示化で
        実測パスが失敗・遅延し、Q〜LIBRARY 間の余白が変動して
        LIBRARY 見出しが押し出されたりスクロールで隠れたりした
        (Phase 2C のクランプでも根治しなかった)。
        側バー自体が own 固定構造 (_fixed_top_pad: 検索行の実寸 +
        固定ギャップ) を持つので、ここでは同一値を再主張するだけ
        (冪等)。既存のタイマー接続はそのまま安全に動く。"""
        try:
            self.sidebar.apply_nav_layout()
        except RuntimeError:
            return  # window destroyed: stale queued timer

    def changeEvent(self, ev) -> None:  # noqa: N802
        super().changeEvent(ev)
        if (ev is not None
                and ev.type() == QEvent.Type.WindowStateChange
                and not getattr(self, "_closing", False)):
            if not self.isFullScreen():
                t = getattr(self, "_fs_hide_timer", None)
                if t is not None:
                    t.stop()
                self._set_fs_chrome_hidden(False)
                if hasattr(self, "direct"):
                    self.direct.set_fullscreen_state(False)
            if hasattr(self, "direct"):
                self.direct.set_window_minimized(self.isMinimized())
                self._sync_audiophile_silence()

    _PLAYER_SIGNALS = ("trackChanged", "stateChanged", "playStarted",
                       "positionChanged", "pathChanged",
                       "errorRaised", "queueChanged",
                       "icyChanged", "cacheChanged")

    def closeEvent(self, ev) -> None:  # noqa: N802
        # フェーズ1: 以後のqueuedスロット（Rescan自動起動など）を止め、
        # ジャケット一括取得ワーカは下記で cancel→join する。
        self._closing = True
        if getattr(self, "_closed_once", False):
            ev.accept()
            return
        self._closed_once = True
        # batch2: ORDERED full teardown — the old closeEvent only
        # stopped the player; every worker thread, timer and sink
        # stream then had to survive the interpreter teardown by
        # luck (measured: QMediaPlayer/QAudioSink cleanup warnings,
        # queued ticks hitting deleted widgets, ffmpeg zombies).
        # 1) every QTimer in the window tree (transport/queue
        #    blink/meters/CD/cache/ICY…) is stopped FIRST,
        for t in self.findChildren(QTimer):
            try:
                t.stop()
            except RuntimeError:
                continue
        # 2) cut all Player signals so late worker emits can never
        #    reach a half-destroyed GUI (conftest does the same —
        #    TypeError = already disconnected, tolerated),
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", "libpyside: Failed to disconnect", RuntimeWarning
            )
            for sig in self._PLAYER_SIGNALS:
                try:
                    getattr(self.player, sig).disconnect()
                except (RuntimeError, TypeError):
                    pass
            for bridge_name in ("_drop_done", "_addlib_done", "_cd_done_sig",
                                "_cd_poll_done", "_cap_poll_done",
                                "_cap_pin_done"):
                br = getattr(self, bridge_name, None)
                if br is not None:
                    try:
                        br.done.disconnect()
                    except (RuntimeError, TypeError):
                        pass
        # 3) persist window geometry, optional playback session, and EQ state,
        #    then run a JOINING shutdown (audio thread + preload + CD + mlock),
        try:
            self._save_window_geometry()
        except Exception:
            pass
        try:
            self._save_playback_session()
        except Exception:
            pass
        try:
            self.settings.set("eq",
                              self.player.eq_state.to_json())
        except Exception:
            pass
        # batch4: the radio page's API/logo workers must stop
        # emitting into this window from here on,
        try:
            self.radioPage.shutdown()
        except Exception:
            pass
        try:            # フェーズ1: 一括取得ワーカは確実に回収して終わる
            cev = getattr(self, "_cover_cancel", None)
            if cev is not None:
                cev.set()
            th = getattr(self, "_cover_thread", None)
            if th is not None and th.is_alive():
                th.join(timeout=15.0)
            # queued の coverDone スロットを待たず、状態はここで確定させる
            # （_closing で Rescan 自動起動等はすでに抑止済み）
            self._cover_running = False
            self._cover_thread = None
        except Exception:
            pass
        # batch5 (✕ during playback froze the window): release the
        # QAudioSink streams on the GUI thread FIRST — a worker in
        # backend teardown would otherwise wait for a GUI event
        # loop that only resumes after the joins below (and the
        # GUI would then block on the host lock inside the
        # joining shutdown).  begin_shutdown is idempotent and
        # non-blocking; every later request_close() is a no-op.
        for host in (self.cap_sink_host, self.sink_host):
            try:
                host.begin_shutdown()
            except Exception:
                pass
        try:
            self.player.shutdown(timeout=3.0)
        except Exception:
            pass
        # 4) capture engine + its QAudioSink host, CD share server
        try:
            self.cap_engine.stop()
        except Exception:
            pass
        for host in (self.cap_sink_host, self.sink_host):
            try:
                host.close()
            except Exception:
                pass
        try:
            if getattr(self, "cd_server", None) is not None:
                self.cd_server.stop()
                self.cd_server = None
        except Exception:
            pass
        # v1.6.8: unregister MPRIS2, macOS MediaPlayer, and mouse filter cleanly
        try:
            if hasattr(self, "_mpris"):
                self._mpris.stop()
        except Exception:
            pass
        try:
            if hasattr(self, "_mac_media"):
                self._mac_media.stop()
        except Exception:
            pass
        try:
            app_inst = QApplication.instance()
            if app_inst is not None:
                app_inst.removeEventFilter(self)
        except Exception:
            pass
        # (the SQLite handle belongs to the app — closed once in
        #  app.run() after exec(), not here: tests keep querying
        #  win.db after close())
        super().closeEvent(ev)


def cover_pixmap(path: str, px: int):
    from PySide6.QtGui import QPixmap
    return QPixmap(path).scaled(
        px, px, Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation)


def library_tagging_cover(path: str) -> str:
    from pure_player.core import tagging
    return tagging.find_cover(os.path.dirname(path))
