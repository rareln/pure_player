"""Album artwork batch-fetch and external file/folder D&D import mixin."""
from __future__ import annotations

import os
import sqlite3
import threading

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QDesktopServices

from pure_player.core import cover_fetcher, drop_import, library_db


class ImportCoverControllerMixin:
    """Cover-art batch fetching & whole-window external D&D import."""

    # ------------------------------------------------------------------
    # album artwork batch fetch (phase 1: Settings → Library)
    # ------------------------------------------------------------------

    def cover_summary(self) -> dict:
        """SettingsDialog 用: 現在の進捗コピー（開き直しの再接続に使う）。"""
        st = dict(getattr(self, "_cover_state", {}))
        st["running"] = bool(getattr(self, "_cover_running", False))
        return st

    def start_cover_fetch(self) -> bool:
        """裏側スレッドで一括取得を開始（再生・UIを一切ブロックしない）。
        実行中なら False。ScanWorker と同じ専用SQLite接続パターン。"""
        if getattr(self, "_cover_running", False):
            return False
        self._cover_running = True
        ev = threading.Event()
        self._cover_cancel = ev
        self._cover_state = {"done": 0, "total": 0, "saved": 0,
                             "skipped": 0, "unmatched": 0,
                             "label": "", "cancelled": False,
                             "finished": False}
        self.status.showMessage(
            "Album Artwork Batch Fetch started (running in background)…")
        th = threading.Thread(target=self._cover_work, args=(ev,),
                              daemon=True)
        self._cover_thread = th
        th.start()
        return True

    def _safe_emit(self, sig, *args) -> None:
        try:
            sig.emit(*args)
        except RuntimeError:            # window torn down (close race)
            pass

    def _cover_work(self, ev) -> None:
        """ワーカースレッド本体。QImage 検証は non-GUI スレッドでも
        安全（QGuiApplication 不要 — 実測）。"""
        wdb = None
        saved, cancelled = 0, ev.is_set()
        try:
            wdb = library_db.LibraryDB(self.db.path, read_only_worker=True)
            res = cover_fetcher.run_batch(
                wdb,
                os.path.dirname(os.path.abspath(self.settings.path)),
                discogs_token=str(
                    self.settings.get("discogs_token", "") or ""),
                on_progress=lambda *a: self._safe_emit(
                    self.coverProgress, *a),
                cancel=ev)
            saved = len(res.saved)
            cancelled = res.cancelled
            self._cover_report = res.html_path
        except Exception as exc:            # pragma: no cover
            self._cover_state["error"] = str(exc)
        finally:
            if wdb is not None:
                try:
                    wdb.close()
                except Exception:
                    pass
            self._safe_emit(self.coverDone, saved, cancelled)

    def _on_cover_progress(self, done, total, saved, skipped,
                           unmatched, label) -> None:
        # queued connection で GUI スレッドに届く（UI更新は安全）
        st = self._cover_state
        st.update(done=done, total=total, saved=saved,
                  skipped=skipped, unmatched=unmatched,
                  label=str(label))

    def _on_cover_done(self, saved, cancelled) -> None:
        self._cover_running = False
        st = self._cover_state
        st["cancelled"] = bool(cancelled)
        st["finished"] = True
        th = self._cover_thread
        self._cover_thread = None
        if th is not None and th is not threading.current_thread():
            try:
                th.join(timeout=2.0)
            except RuntimeError:
                pass
        if saved > 0 and not getattr(self, "_scanning", False) \
                and not getattr(self, "_closing", False):
            # Rescan で cover.jpg を反映（fingerprint は画像も含むため
            # 変更フォルダだけの差分再索引で済む — 実測済み設計）
            self.start_scan()
        if cancelled:
            self.status.showMessage("Album Artwork Batch Fetch: "
                                   "cancelled", 6000)
        else:
            self.status.showMessage(
                f"Album Artwork Batch Fetch complete: {saved} saved",
                8000)
        if self._settings_dlg is not None \
                and not getattr(self, "_closing", False):
            try:
                self._settings_dlg.refresh_from_state()
            except RuntimeError:
                pass

    def cancel_cover_fetch(self) -> None:
        ev = getattr(self, "_cover_cancel", None)
        if ev is not None:
            ev.set()

    def open_cover_report(self) -> bool:
        path = getattr(self, "_cover_report", "")
        if not path or not os.path.isfile(path):
            self.status.showMessage(
                "No report available yet (run a fetch first)",
                4000)
            return False
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        return True


    # ---------- external file / folder drop (round 54) ----------
    def dragEnterEvent(self, ev):  # noqa: N802
        if ev.mimeData().hasUrls():
            self._drop_hl(True)
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragMoveEvent(self, ev):  # noqa: N802
        if ev.mimeData().hasUrls():
            self._drop_hl(True)
            ev.acceptProposedAction()
        else:
            ev.ignore()

    def dragLeaveEvent(self, ev):  # noqa: N802
        self._drop_hl(False)
        super().dragLeaveEvent(ev)

    def dropEvent(self, ev):  # noqa: N802
        self._drop_hl(False)
        if not ev.mimeData().hasUrls():
            ev.ignore()
            return
        paths = [u.toLocalFile() for u in ev.mimeData().urls()
                 if u.isLocalFile()]
        self._handle_drop_paths(paths)
        ev.acceptProposedAction()

    def _drop_hl(self, on: bool) -> None:
        try:
            hl = self._dropHl
            if not on:
                hl.hide()
                return
            hl.setGeometry(self._central.rect())
            hl.raise_()
            hl.show()
        except RuntimeError:
            return

    def _open_queue_for_drop(self) -> None:
        if not self.bar.btnQueue.isChecked():
            self.bar.btnQueue.setChecked(True)
            self._toggle_queue()
        else:
            self.queuePanel.refresh()
            self._position_queue()

    def _handle_drop_paths(self, paths) -> None:
        """Expand + tag-probe + DB matching for a drop runs on a
        WORKER thread: ffprobe on many files (a whole dropped folder)
        froze the GUI for seconds, and the player's QAudioSink
        underran while the event loop was blocked.  The completion
        arrives via the queued _drop_done signal (round 51 rule).
        The session-wide _drop_pool keeps negative ids unique across
        successive drops."""
        if self._drop_busy:
            self.status.showMessage(
                "A previous drop is still being prepared…", 2500)
            return
        self._drop_busy = True
        self.status.showMessage("Preparing dropped files…")

        def work() -> None:
            res, err = None, None
            wdb = None
            try:
                wdb = library_db.LibraryDB(self.db.path, read_only_worker=True)
                units = drop_import.expand_paths(paths)
                refs, n_reg, tokens = drop_import.build_refs(
                    wdb, units, self._drop_pool)
                res = (units, refs, n_reg, tokens)
            except Exception as exc:
                err = exc
            finally:
                if wdb is not None:
                    try:
                        wdb.close()
                    except Exception:
                        pass
            self._safe_emit(self._drop_done.done, res, err)

        threading.Thread(target=work, daemon=True).start()

    def _drop_resolved(self, res, err) -> None:
        self._drop_busy = False
        if getattr(self, "_closing", False):
            return
        if err is not None:
            self.status.showMessage(
                "Drop ignored: no supported audio (.wav/.flac/"
                ".mp3/.dsf/.dff/.cue, or a folder to scan)", 6000)
            return
        units, refs, n_reg, tokens = res
        if not units:
            self.status.showMessage(
                "Drop ignored: no supported audio (.wav/.flac/"
                ".mp3/.dsf/.dff/.cue, or a folder to scan)", 6000)
            return
        if not refs:
            self.status.showMessage(
                "Drop ignored: nothing playable found", 5000)
            return
        self._drop_units.update(tokens)
        # the drop owns the queue — PLAY/SHUFFLE must not start a
        # previously selected album instead (round 18 rule)
        self._clear_selection()
        self._open_queue_for_drop()
        # batch5: a SECOND drop must append to an existing queue
        # and start playing from its first new item (measured: the
        # old path always set_queue, so the first drop's tracks —
        # including their amber flags and _drop_units bindings —
        # vanished).  An empty queue keeps the previous straight
        # play behaviour.
        existing = list(self.player.queue)
        if existing:
            self._ensure_output_route()
            self.player.live = (
                refs[0].fmt.kind == "radio" if refs else False)
            self.player.append_queue(refs)
            self.player.play_at(len(existing))
        else:
            self._play_items([r.ref_json() for r in refs], 0)
        n_un = len(refs) - n_reg
        note = (f" — {n_un} unregistered (Add to Library ready)"
                if n_un else " — all already in the Library")
        self.status.showMessage(
            f"Dropped {len(refs)} track(s): "
            + ("appended to the queue, playing the first new one"
               if existing else "playing now") + note,
            6000)

    def _add_to_library(self, rows=None) -> None:
        """Register dropped (unregistered) queue items: copy into
        the Settings music folder when outside (Artist/Album
        structure; cue + audio + covers together), run the normal
        library scan, then relink the queue 1:1 to the canonical
        DB refs (play never breaks — round 52 swap mechanism)."""
        try:
            q = list(self.player.queue)
        except RuntimeError:
            return
        if not q:
            self.status.showMessage("Queue is empty", 2500)
            return
        if not self.music_root or not os.path.isdir(
                self.music_root):
            self.status.showMessage(
                "Music Folder is not set (Settings ▸ Library)",
                6000)
            return
        idxs = (list(range(len(q))) if rows is None
                else [r for r in rows if 0 <= r < len(q)])
        tokens: dict = {}
        for i in idxs:
            r = q[i]
            if getattr(r, "is_unregistered", False):
                tokens.setdefault(r.album_id,
                                 []).append(r)
        if not tokens:
            self.status.showMessage(
                "No unregistered tracks in the queue", 3500)
            return
        units: list = []
        missing_paths: list = []
        for tok, refs in tokens.items():
            u = self._drop_units.get(tok)
            if u is None:
                # temp item restored from a saved playlist (no
                # session unit): rebuild plain units in the WORKER
                # from the files
                missing_paths.extend(sorted(
                    {r.file_path for r in refs if r.file_path}))
            else:
                units.append(u)
        if not units and not missing_paths:
            return
        if self._addlib_busy:
            self.status.showMessage(
                "A previous Add to Library is still running…", 2500)
            return
        # the actual file copies (potentially GBs + fsync) run on a
        # WORKER thread — on the GUI thread this froze playback
        # (QAudioSink underrun) for the whole copy (user spec
        # batch-3: worker + completion signal)
        self._addlib_busy = True
        self.status.showMessage(
            f"Add to Library: {len(units) + len(missing_paths)} "
            "unit(s) → copying files…", 4000)

        def work() -> None:
            res, err = None, None
            try:
                wu = list(units)
                if missing_paths:
                    wu.extend(drop_import.expand_paths(
                        missing_paths))
                _kept, mapped = drop_import.copy_units(
                    wu, self.music_root)
                res = (_kept, mapped, len(wu))
            except Exception as exc:
                err = exc
            self._safe_emit(self._addlib_done.done, res, err)

        threading.Thread(target=work, daemon=True).start()

    def _addlib_resolved(self, res, err) -> None:
        self._addlib_busy = False
        if getattr(self, "_closing", False):
            return
        if err is not None:
            self.status.showMessage(
                f"Add to Library failed: {err}", 6000)
            return
        _kept, mapped, n_units = res
        try:
            q = list(self.player.queue)
        except RuntimeError:
            return
        self._import_mapped = dict(mapped)
        if mapped:
            # point the temp queue items at their final location
            # (the scan then indexes/matches the copied paths)
            for r in q:
                if getattr(r, "is_unregistered", False):
                    newp = self._import_mapped.get(r.file_path)
                    if newp:
                        r.file_path = newp
            self.player.swap_queue_refs(q)
        self.status.showMessage(
            f"Add to Library: {n_units} album-unit(s) → "
            f"{self.music_root} — scanning…", 4000)
        self._do_import_scan()

    def _do_import_scan(self) -> None:
        if getattr(self, "_closing", False):
            return
        if getattr(self, "_scanning", False):
            # never race a running scan (it would miss the copies)
            QTimer.singleShot(500, self._do_import_scan)
            return
        self.start_scan()
        if getattr(self, "_scanning", False):
            self._scanw.done.connect(self._relink_after_import)

    def _relink_after_import(self) -> None:
        try:
            q = list(self.player.queue)
            new = drop_import.relink_queue(self.db, q)
        except (RuntimeError, sqlite3.Error):
            return
        changed = 0
        for old, nr in zip(q, new, strict=False):
            if (getattr(old, "is_unregistered", False)
                    and not getattr(nr, "is_unregistered",
                                    False)):
                changed += 1
        if changed:
            self.player.swap_queue_refs(new)
        try:
            self.queuePanel.refresh()
        except RuntimeError:
            pass
        still = sum(1 for r in list(self.player.queue)
                    if getattr(r, "is_unregistered", False))
        if changed:
            extra = (f" — {still} still temporary"
                     if still else "")
            self.status.showMessage(
                f"Added to Library: {changed} track(s) "
                f"registered{extra}", 8000)

