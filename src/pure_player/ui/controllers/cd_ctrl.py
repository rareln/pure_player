"""Audio CD (local drive + HTTP share server + remote client + metadata) mixin."""
from __future__ import annotations

import threading
import time

from pure_player.core import cd_drive
from pure_player.ui import inputs


class CdControllerMixin:
    """Audio CD detection, playback, sharing, and MusicBrainz metadata."""

    # ---------- round 51 Audio CD ----------
    @staticmethod
    def _is_local_share(base: str) -> bool:
        """A ``http://127.0.0.1:8765``-style source is a SELF-LOOP
        of this machine's own Share Drive (left over from earlier
        testing).  Treating it as a foreign remote is what made the
        real /dev/sr0 drive undetectable (batch5 regression): the
        presence monitor skipped every probe and the page asked
        ``disc_for(http)`` while the local manager held the disc.
        Such a source must behave as the local drive everywhere."""
        if not str(base).startswith("http"):
            return False
        from urllib.parse import urlparse
        host = (urlparse(str(base)).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1")

    def _cd_autostart(self) -> None:
        if getattr(self, "_closing", False):
            return
        try:
            remotes = list(self.settings.get("cd_remotes") or [])
            cur = str(self.settings.get("cd_last") or "")
            if self._is_local_share(cur):
                # batch5: migrate the stale self-loop selection to
                # the local drive it actually points at
                cur = ""
                self.settings.set("cd_last", "")
            self.cdPage.share.blockSignals(True)
            self.cdPage.share.setChecked(
                bool(self.settings.get("cd_share")))
            self.cdPage.share.blockSignals(False)
            if self.settings.get("cd_share"):
                self._start_cd_server(silent=True)
            self.cdPage.rebuild_drives(
                remotes, cur, drives=self._cd_drives_cache or [])
            self._cd_refresh(prefer=cur)
        except Exception:
            pass

    def _start_cd_server(self, silent: bool = False) -> None:
        if self.cd_server is not None:
            return
        from pure_player.core.cd_network import CDServer
        port = int(self.settings.get("cd_port", 8765))
        try:
            self.cd_server = CDServer(self.cdman, port)
            if not silent:
                self.status.showMessage(
                    f"CD drive shared on the network (port "
                    f"{self.cd_server.port})", 4000)
        except OSError as exc:
            self.cd_server = None
            self.status.showMessage(
                f"CD share failed: port {port} busy", 5000)
            self.cdPage.set_status(f"share failed: {exc}")

    def _stop_cd_server(self) -> None:
        if self.cd_server is not None:
            try:
                self.cd_server.stop()
            except Exception:
                pass
            self.cd_server = None

    def _cd_share(self, on: bool) -> None:
        self.settings.set("cd_share", bool(on))
        if on:
            self._start_cd_server()
        else:
            self._stop_cd_server()
            self.status.showMessage("CD network share off", 3000)

    def _cd_show_page(self) -> None:
        remotes = list(self.settings.get("cd_remotes") or [])
        cur = str(self.settings.get("cd_last") or "")
        if self._is_local_share(cur):
            cur = ""
            self.settings.set("cd_last", "")
        # batch5: the page must show whatever the manager actually
        # holds — a locally loaded disc queried under an http base
        # (stale self-loop cd_last) rendered as an empty list
        disc = self.cdman.disc
        if disc is not None:
            # the page `base` argument stays "" for a LOCAL disc
            # (remote-only semantics: current_base()/disc_for and
            # the cd: pseudo-path builder all key off it); the
            # combo selection is a separate value = the device
            if disc.get("kind") == "remote":
                src = str(disc.get("base") or "")
                combo_src = src
            else:
                src = ""
                combo_src = str(disc.get("device") or "")
        else:
            src = cur if cur.startswith("http") else ""
            combo_src = cur
            disc = self.cdman.disc_for(src)
        self.cdPage.rebuild_drives(
            remotes, combo_src, drives=self._cd_drives_cache or [])
        if (getattr(self.cdPage, "_disc", None) is not disc
                or getattr(self.cdPage, "_base", None) != src):
            self.cdPage.set_disc(disc, src)
        self.cdPage.update_cache(self.player)
        need_probe = (
            (disc is None or self._cd_drives_cache is None)
            and (time.monotonic() - getattr(self, "_cd_last_probe_ts", 0.0)
                 > 4.0)
            and not (self._cd_worker_busy or self._cd_poll_busy)
        )
        if need_probe:
            # Non-blocking probe on worker thread (never stalls GUI).
            self._cd_tick()

    def _cd_pick(self, src: str) -> None:
        self.settings.set("cd_last", src)
        if src.startswith("http"):
            self._cd_run(lambda: self.cdman.set_remote(src),
                         lambda d: self._cd_loaded(d, src))
        else:
            self._cd_refresh(prefer=src)

    def _cd_add_remote(self) -> None:
        try:
            text, ok = inputs.ask_text(
                self, self.spec.font, "Remote CD server",
                "http://host:8765 (this app's Share Drive on "
                "Network)", "http://")
        finally:
            inputs.reset_button_hover(self.cdPage.btnAdd)
        if not ok or not text.strip():
            return
        base = text.strip().rstrip("/")
        if not base.startswith("http"):
            base = "http://" + base
        remotes = list(self.settings.get("cd_remotes") or [])
        if base not in remotes:
            remotes.append(base)
            self.settings.set("cd_remotes", remotes)
        self.cdPage.rebuild_drives(
            remotes, base, drives=self._cd_drives_cache or [])
        self.settings.set("cd_last", base)
        self._cd_run(lambda: self.cdman.set_remote(base),
                     lambda d: self._cd_loaded(d, base))

    def _cd_remove_remote(self, base: str) -> None:
        target = (base or "").strip().rstrip("/")
        if not target:
            return
        remotes = [r for r in (self.settings.get("cd_remotes") or [])
                   if str(r).strip().rstrip("/") != target]
        self.settings.set("cd_remotes", remotes)
        self.cdman.clear_remote(target)
        cur_play = self.player.current
        if (cur_play is not None
                and str(cur_play.file_path or "").startswith(
                    f"cd:{target}/")):
            self.player.stop()
        cur_last = str(self.settings.get("cd_last") or "").strip().rstrip("/")
        next_src = ""
        if cur_last == target:
            self.settings.set("cd_last", "")
            if self.cdPage.current_base().rstrip("/") == target:
                self.cdPage.set_disc(None, "")
                self.sidebar.set_nav_label("cd", "Audio CD")
        else:
            next_src = cur_last
        self.cdPage.rebuild_drives(
            remotes, next_src, drives=self._cd_drives_cache or [])
        self.cdPage.set_status("remote removed")
        self.status.showMessage(
            f"Removed remote CD server: {target}", 3500)

    def _cd_loaded(self, disc, base: str = "") -> None:
        self.cdPage.set_disc(disc, base)
        # round 51: reflect the loaded source in the drive combo
        # (an untouched "— no drive —" made a loaded disc look empty)
        remotes = list(self.settings.get("cd_remotes") or [])
        cur = base or (disc or {}).get("base") \
            or (disc or {}).get("device", "")
        self.cdPage.rebuild_drives(
            remotes, cur, drives=self._cd_drives_cache)
        if disc:
            # batch5: persist the source that actually served this
            # disc — otherwise a stale cd_last (self-loop http)
            # keeps poisoning page switches and the tick monitor
            self.settings.set("cd_last", cur)
        else:
            self.settings.set("cd_last", base)
        self.sidebar.set_nav_label(
            "cd", (disc.get("album") or "Audio CD")
            if disc else "Audio CD")
        # round 51: a cold CDDA extraction is paid once (measured
        # ~2.0x realtime on this drive) — start track 1 into RAM as
        # soon as the TOC is known, so the first PLAY is instant
        if disc and not base:
            try:
                trs = disc.get("tracks") or []
                if trs:
                    ref = cd_drive.build_ref(disc, trs[0])
                    self.player.prefetch(ref.file_path)
            except Exception:
                pass
        if disc:
            self.cdPage.update_cache(self.player)
            self.status.showMessage(
                f"Audio CD ready: {disc.get('album', '')} "
                f"({len(disc.get('tracks', []))} tracks)", 5000)

    def _cd_reload(self, src: str) -> None:
        if src.startswith("http"):
            self._cd_run(lambda: self.cdman.set_remote(src),
                         lambda d: self._cd_loaded(d, src))
        else:
            self._cd_refresh(prefer=src, force=True)

    def _cd_eject(self) -> None:
        # batch4: stop playback and cancel any running cdparanoia
        # BEFORE opening the tray — ejecting mid-read raced the
        # reader (EIO / half-opened tray / the reader kept the drive
        # busy so eject failed silently).
        cur = self.player.current
        if cur is not None and getattr(cur.fmt, "kind", "") == "cdda":
            self.player.stop()
        self.player.cancel_cd_reads()

        def work():
            from pure_player.core.cd_network import RemoteCDClient
            base = str(self.settings.get("cd_last") or "")
            if base.startswith("http"):
                ok = False
                try:
                    ok = RemoteCDClient(base).post_eject()
                except Exception:                    # noqa: BLE001
                    ok = False
                if ok:
                    return True
                # batch5: the share server rejects eject by default
                # (403 opt-in), so a self-loop selection made the
                # Eject button do nothing at all.  Ask the server
                # which device it serves and eject THAT honestly.
                try:
                    js = RemoteCDClient(base).get_status()
                    dev = str(js.get("device") or "")
                except Exception:                    # noqa: BLE001
                    dev = ""
                if dev and not self._is_local_share(base):
                    return False        # foreign server, no right
                                        # to yank its tray
                if dev:
                    ok = cd_drive.eject_device(dev)
                    if ok:
                        self.cdman.set_disc(None)
                        self.cdman.clear_remote(base)
                return ok
            return self.cdman.eject_local()

        if self._cd_run(work,
                        lambda _ok: self._cd_loaded(None, "")):
            self.status.showMessage("Eject requested", 2500)
        else:
            self.status.showMessage(
                "Drive is busy reading — try Eject again", 3000)

    def _cd_play(self, items: list, start: int = 0) -> None:
        self._selected_album = None
        self._play_items(items, start)

    def _cd_refresh(self, prefer: str = "",
                    force: bool = False) -> None:
        if self._cd_worker_busy:
            return
        dev = prefer if prefer.startswith("/") else ""

        def kick(dinfo: dict) -> None:
            # round 52: the progressive reader for track 1 starts
            # right when the TOC is parsed — the metadata network
            # lookups then run in parallel instead of before it, so
            # the first PLAY never pays cold-read + lookup together
            try:
                trs = (dinfo or {}).get("tracks") or []
                if trs:
                    ref = cd_drive.build_ref(dinfo, trs[0])
                    self.player.prefetch(ref.file_path)
            except Exception:
                pass

        def work():
            self._cd_drives_cache = cd_drive.detect_drives()
            return self.cdman.refresh_local(dev or None,
                                            on_toc=kick)
        self._cd_run(work, lambda d: self._cd_loaded(
            d if d else self.cdman.disc, ""))

    def _cd_run(self, work, done,
                status: str = "reading drive…") -> bool:
        if self._cd_worker_busy:
            return False
        self._cd_worker_busy = True
        self._cd_pending = done
        self.cdPage.set_status(status)

        def wrap():
            err = None
            try:
                out = work()
            except Exception as exc:      # CdError etc.
                out, err = None, str(exc)
            try:
                self._cd_done_sig.done.emit(out, err)
            except RuntimeError:
                pass                      # window torn down

        threading.Thread(target=wrap, daemon=True).start()
        return True

    def _cd_done_slot(self, out, err) -> None:
        self._cd_worker_busy = False
        if getattr(self, "_closing", False):
            self._cd_pending = None
            return
        self.cdPage.set_status(
            err if err else
            ("disc loaded" if out else "no disc"))
        done, self._cd_pending = self._cd_pending, None
        if done is None:
            return
        try:
            done(out)
        except RuntimeError:
            pass                          # window closed already

    # ---------- Search Metadata… (round 52) ----------
    def _cd_search_go(self, album: str, artist: str) -> None:
        def work():
            try:
                return {"rows": self.cdman.search_releases(
                    album, artist)}
            except cd_drive.CdError as exc:
                return {"err": str(exc)}
            except Exception as exc:
                return {"err": str(exc)}

        def done(res):
            res = res or {"rows": []}
            if res.get("err"):
                self.cdPage.set_search_info(
                    f"search failed: {res['err']}")
            else:
                self.cdPage.set_search_results(res.get("rows"))
        self._cd_run(work, done,
                     status="searching MusicBrainz…")

    def _cd_apply_meta(self, mbid: str) -> None:
        base = self.cdPage.current_base()
        disc = self.cdman.disc_for(base)
        if not disc:
            self.cdPage.set_search_info("no disc loaded")
            return

        def work():
            try:
                self.cdman.apply_release(disc, mbid)
                return {"ok": True,
                        "album": disc.get("album", "")}
            except cd_drive.CdError as exc:
                return {"err": str(exc)}
            except Exception as exc:
                return {"err": str(exc)}

        def done(res):
            if not res or res.get("err"):
                self.cdPage.set_search_info(
                    f"apply failed: {(res or {}).get('err', '?')}")
                return
            # reflect immediately: page header card + track table,
            # sidebar label, and (if playing) bar / COVER VIEW via
            # the reflowed queue refs
            self.cdPage.set_disc(disc, base)
            self.cdPage.set_search_info(
                f"Applied: {res.get('album', '')}")
            self.sidebar.set_nav_label(
                "cd", disc.get("album") or "Audio CD")
            self._cd_reflow_queue(disc, base)
            try:
                self.cdPage.update_cache(self.player)
            except RuntimeError:
                pass
            self.status.showMessage(
                f"CD metadata applied: {disc.get('album', '')}",
                5000)
        self._cd_run(work, done, status="fetching release…")

    def _cd_reflow_queue(self, disc: dict, base: str) -> None:
        """Rebuild queue items 1:1 for the (renamed) CD tracks so
        the bottom bar / COVER VIEW / Play Queue show the new
        titles at once, without interrupting playback (round 52)."""
        token = cd_drive.disc_token(disc.get("discid", ""))
        q = list(self.player.queue)
        if not q:
            return
        by_no: dict[int, dict] = {}
        for t in disc.get("tracks", []):
            try:
                by_no[int(t.get("number", 0))] = t
            except (TypeError, ValueError):
                continue
        new = []
        changed = False
        for old in q:
            if getattr(old, "album_id", None) == token:
                try:
                    t = by_no.get(int(old.number or 0))
                except (TypeError, ValueError):
                    t = None
                if t is not None:
                    new.append(cd_drive.build_ref(disc, t,
                                                  base=base))
                    changed = True
                    continue
            new.append(old)
        if changed:
            self.player.swap_queue_refs(new)

    def _cd_tick(self) -> None:
        """Media presence monitor (5 s): when nothing is playing
        from the CD, probe /dev/srX; disc appeared → full refresh,
        disc gone → clear.

        batch4: the busy guard was inert (a bare ``pass`` — the
        probe ran even while a refresh worker owned the drive), the
        probe itself (detect_drives / quick_probe open()) now runs
        on a WORKER thread, and a REMOTE selection (cd_last = http)
        is never taken over by a locally appearing drive."""
        if self._cd_worker_busy or self._cd_poll_busy:
            return
        cur = self.player.current
        kind = getattr(cur.fmt, "kind", "") if cur else ""
        if kind == "cdda" or self.cdman.busy:
            return
        last = str(self.settings.get("cd_last") or "")
        if last.startswith("http") and not self._is_local_share(
                last):
            return          # a FOREIGN remote is selected (batch4
                            # rule kept); a SELF-LOOP is probed as
                            # the local drive it really is (batch5)
        dev_hint = last if last.startswith("/") else ""

        def probe():
            drives = cd_drive.detect_drives()
            self._cd_drives_cache = list(drives)
            dev = dev_hint or (drives[0][0] if drives else "")
            if not dev:
                return ("", False)
            return (dev, cd_drive.quick_probe(dev))

        self._cd_poll_busy = True

        def wrap():
            out, err = None, None
            try:
                out = probe()
            except Exception as exc:              # noqa: BLE001
                err = str(exc)
            try:
                self._cd_poll_done.done.emit(out, err)
            except RuntimeError:
                pass

        threading.Thread(target=wrap, daemon=True).start()

    def _cd_poll_slot(self, res, err) -> None:
        self._cd_poll_busy = False
        self._cd_last_probe_ts = time.monotonic()
        if getattr(self, "_closing", False):
            return
        if err or res is None:
            return
        dev, present = res
        if self.stack.currentIndex() == 5 and self._cd_drives_cache is not None:
            remotes = list(self.settings.get("cd_remotes") or [])
            disc = self.cdman.disc
            cur = (str(disc.get("base") or disc.get("device") or "")
                   if disc else str(self.settings.get("cd_last") or ""))
            self.cdPage.rebuild_drives(
                remotes, cur, drives=self._cd_drives_cache)
        if not dev:
            return
        have = bool(self.cdman.disc)
        if present and not have:
            self._cd_refresh(prefer=dev)
        elif not present and have:
            self.cdman.set_disc(None)
            if self.stack.currentIndex() == 5:
                self.cdPage.set_disc(None)
            self.sidebar.set_nav_label("cd", "Audio CD")

    def _cd_cache_tick(self) -> None:
        if self.stack.currentIndex() != 5:
            return
        try:
            self.cdPage.update_cache(self.player)
        except RuntimeError:
            pass

