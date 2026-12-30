"""App entry: --demo instant library, --scale startup mode, real
library from settings.  Everything heavy runs in workers.

Debug aid (scripts/capture_audit.py visual audit): env
PP_VIEW=<albums|artists|recent|playlist|cover|eq|radio|capture|cd>,
PP_EQ=<parametric|graphic> and PP_QUEUE=1 force the initial view /
EQ mode / Play Queue drawer; PP_GRAB=<file> saves a widget.grab()
PNG of the whole window then exits (code 1 if nothing could be
written), PP_GRAB_MS adds extra ms before the grab (network pages).
--demo skips the single-instance QLocalServer guard and keeps its
settings/library in a throwaway temp dir, so an audit run never
competes with an already running pure-player.
"""
from __future__ import annotations

import argparse
import atexit
import os
import shutil
import sys
import tempfile

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from pure_player import __version__
from pure_player.core import demo as core_demo
from pure_player.core import library_db, runtime
from pure_player.core.settings import Settings

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(
    __file__)))   # .../src
PROJ_DIR = os.path.dirname(APP_ROOT)


def run(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pure-player")
    ap.add_argument("--demo", action="store_true",
                    help="load synthetic albums/playlists, no DAC")
    ap.add_argument("--music", default=None,
                    help="library root override")
    ap.add_argument("--scale", default=None,
                    help="deprecated (UI Scale is fixed at 100%%; ignored)")
    ap.add_argument("--cd-server", action="store_true",
                    help="share the local CD drive over HTTP "
                         "(Settings ▸ cd_share at startup)")
    ap.add_argument("--library-dir", default=None,
                    help="where to keep library.db (demo tmp)")
    args = ap.parse_args(argv)

    runtime.ensure_macos_tool_path()
    QApplication.setApplicationName("pure-player")
    QApplication.setApplicationDisplayName("Pure Player")
    QApplication.setApplicationVersion(__version__)
    QApplication.setDesktopFileName("pure_player")
    app = QApplication(sys.argv[:1])
    icon_path = str(runtime.asset_path("pure_player.png"))
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))

    single = None
    if not args.demo:
        proceed, single = _acquire_single_instance()
        if not proceed:
            return 0

    if args.demo:
        tmp = tempfile.mkdtemp(prefix="pure_player_demo_")
        # v1.1.0: --demo keeps settings/library/music in a
        # throwaway temp dir — audit and CI runs must not pile up
        # /tmp garbage.  atexit runs AFTER run() closed the DB, so
        # removing the whole tree is safe (ignore_errors).
        atexit.register(shutil.rmtree, tmp, ignore_errors=True)
        settings = Settings(os.path.join(tmp, "settings.json"))
        settings.set("music_root", core_demo.build_demo_dir(tmp))
        lib_path = os.path.join(
            args.library_dir or tmp, "library.db")
        music = settings.get("music_root")
    else:
        settings = Settings()
        music = args.music or settings.get("music_root")
        libdir = args.library_dir or os.path.dirname(settings.path)
        lib_path = os.path.join(libdir, "library.db")
        if args.music:
            settings.set("music_root", music)
    # --scale is accepted for backward compatibility with existing launchers
    # and scripts, but UI Scale is fixed at 100% across all environments.
    if args.cd_server:
        settings.set("cd_share", True)

    db = library_db.LibraryDB(lib_path)

    from pure_player.ui.main_window import MainWindow
    win = MainWindow(settings, db, music)
    if args.demo:
        core_demo_hook(db, win)
    view = os.environ.get("PP_VIEW")
    eqmode = os.environ.get("PP_EQ")
    qmode = os.environ.get("PP_QUEUE") == "1"
    grab_to = os.environ.get("PP_GRAB")
    if view or eqmode or qmode or grab_to:
        import threading as _th
        import time as _time

        from PySide6.QtCore import QTimer
        if view or eqmode or qmode:
            QTimer.singleShot(
                1200, lambda: _apply_debug_view(win, db, view, eqmode,
                                                qmode))
        if grab_to:
            try:
                extra = int(os.environ.get("PP_GRAB_MS", "0") or 0)
            except ValueError:
                extra = 0
            scanned = _th.Event()
            try:
                if db.albums():
                    scanned.set()
            except Exception:
                pass
            if not scanned.is_set():
                def _watch_scan() -> None:
                    # The scan runs on a worker thread whose done-signal
                    # is bound at construction, so app.py cannot hook it;
                    # poll through a dedicated read connection instead
                    # (WAL makes rows visible after each commit; a
                    # sqlite3.Connection is not shareable across threads).
                    pdb = None
                    try:
                        pdb = library_db.LibraryDB(lib_path)
                        while not scanned.is_set():
                            try:
                                if pdb.albums():
                                    scanned.set()
                                    return
                            except Exception:
                                pass
                            _time.sleep(0.1)
                    finally:
                        if pdb is not None:
                            try:
                                pdb.close()
                            except Exception:
                                pass

                _th.Thread(target=_watch_scan, daemon=True).start()

            def _grab_settled() -> None:
                # round 65 (measured): with --demo on a cold cache the
                # library build+scan can finish AFTER this timer, and
                # the grab captured empty pages. Wait (bounded) for the
                # scan to have produced content, then re-apply the
                # requested view state so the widgets show real data.
                end = _time.monotonic() + 20.0
                while not scanned.is_set() and _time.monotonic() < end:
                    _time.sleep(0.1)
                if view or eqmode or qmode:
                    app.processEvents()
                    _apply_debug_view(win, db, view, eqmode, qmode)
                    app.processEvents()
                _grab_and_quit(win, app, grab_to)

            QTimer.singleShot(1200 + max(600, extra), _grab_settled)
    if single is not None:
        def _activate_existing() -> None:
            conn = single.nextPendingConnection()
            if conn is not None:
                conn.deleteLater()
            if win.isMinimized():
                win.showNormal()
            else:
                win.show()
            win.raise_()
            win.activateWindow()
        single.newConnection.connect(_activate_existing)
    if not args.demo and getattr(win, "_start_maximized", False):
        win.showMaximized()
    else:
        win.show()
    rc = app.exec()
    # batch2: single ordered exit — close the shared SQLite handle
    # (WAL checkpoint) and release the single-instance socket name,
    # so an immediate relaunch never races on a locked/ghost server.
    try:
        db.close()
    except Exception:
        pass
    if single is not None:
        try:
            single.close()   # QLocalServer.close removes the name
        except Exception:
            pass
    return rc


def _acquire_single_instance() -> tuple[bool, object]:
    """(proceed, QLocalServer).  A second launch signals the first
    instance to raise its window and exits (prevents double scans
    racing on the same SQLite file)."""
    from PySide6.QtNetwork import QLocalServer, QLocalSocket
    name = f"pure-player-{os.getuid()}"
    probe = QLocalSocket()
    probe.connectToServer(name)
    if probe.waitForConnected(300):
        probe.write(b"ACTIVATE")
        probe.waitForBytesWritten(300)
        probe.disconnectFromServer()
        return (False, None)
    server = QLocalServer()
    if not server.listen(name):
        QLocalServer.removeServer(name)
        if not server.listen(name):
            return (True, None)
    return (True, server)


def core_demo_hook(db, win) -> None:
    """Create the demo playlist right after the first scan."""
    original = win._scan_done

    def wrapped(stats):
        original(stats)
        core_demo.ensure_demo_playlists(db)
        win.sidebar.refresh_playlists()
        rows = db.albums()
        if rows:
            win.show_view("albums")
            win.pageAlbums.show_album(dict(rows[0]))
        v, eq, q = _debug_target()
        if v or eq or q:
            # Re-assert the requested debug state after the forced
            # albums demo view: scans can finish after the 1.2s prep
            # timer, and _apply_debug_view is idempotent.
            _apply_debug_view(win, db, v, eq, q)
    win._scan_done = wrapped


def _debug_target() -> tuple:
    """Read the PP_VIEW / PP_EQ / PP_QUEUE debug hooks from env."""
    return (os.environ.get("PP_VIEW"), os.environ.get("PP_EQ"),
            os.environ.get("PP_QUEUE") == "1")


def _apply_debug_view(win, db, view, eqmode, qmode) -> None:
    """PP_VIEW / PP_EQ / PP_QUEUE hooks (visual-audit support).

    Idempotent: run both from the 1.2s prep timer and from the
    demo scan-done hook, so the requested state wins whichever
    runs last. PP_QUEUE fills the queue with the first album's
    tracks (append_queue = the only queue entry point that keeps
    existing items) and opens the Play Queue drawer."""
    if eqmode:
        win.show_view("console")
        win.console.eq._set_mode(eqmode)
        if not win.player.eq_state.enabled:
            win.console.eq.btnOn.click()
    if view == "playlist":
        rows = db.list_playlists()
        if rows:
            win._open_playlist(int(dict(rows[0])["id"]))
        else:
            win.show_view("playlist")
    elif view:
        win.show_view(view)
    if qmode:
        if not win.player.queue:
            albums = db.albums()
            if albums:
                refs = [
                    library_db.row_to_ref(t)
                    for t in db.album_tracks(
                        int(dict(albums[0])["id"]))
                ]
                if refs:
                    win.player.append_queue(refs)
        if not win.bar.btnQueue.isChecked():
            win.bar.btnQueue.click()


def _grab_and_quit(win, app, path: str) -> None:
    """PP_GRAB=<file>: render the full window with Qt's own
    widget.grab() — the project's canonical UI capture path; WM
    screenshots downsample on HiDPI — then exit the event loop
    with the save outcome as the exit code. Never raises: a
    broken hook must not hang the audit script."""
    ok = False
    try:
        pm = win.grab()
        ok = pm.width() > 0 and pm.height() > 0 and pm.save(path)
    except Exception as exc:
        print(f"PP_GRAB failed: {exc}", file=sys.stderr)
    if not ok:
        print(f"PP_GRAB: could not write {path}", file=sys.stderr)
    # v1.1.0 (exit-hang fix): go through win.close() BEFORE
    # app.exit() — MainWindow.closeEvent runs the full ordered
    # teardown (timers, radio workers, sinks, player).  A bare
    # app.exit() skipped those hooks, and the radio page's old
    # non-daemon pool then blocked interpreter exit.
    try:
        win.close()
    except Exception as exc:
        print(f"PP_GRAB close failed: {exc}", file=sys.stderr)
    app.exit(0 if ok else 1)


if __name__ == "__main__":
    raise SystemExit(run())
