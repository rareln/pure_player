"""System Capture (Linux PipeWire virtual sink + macOS avfoundation) mixin."""
from __future__ import annotations

import os
import sys
import threading
import time

from pure_player.core import capture


class CaptureControllerMixin:
    """Linux PipeWire & macOS System Capture monitoring/routing."""

    # ---------- capture (round 44) ----------
    def _preferred_sink_name(self) -> str:
        """PipeWire sink name of the physical output the signal must
        end on (never the virtual sink).  Round 45: shared rule with
        the header — 優先 DAC → USB-DAC manufacturer pick → real OS
        default → first physical sink.  Route All (default flipped to
        PurePlayer) deliberately does NOT change the answer — and
        batch4 adds the saved route_backup as an explicit fallback so
        the header/card keep naming the real device even when the
        default was intentionally switched to the sink."""
        hw = (self.player.device_override
              or str(self.settings.get("priority_dac", "") or ""))
        return capture.physical_sink_name(
            hw, self.player.alsa_devices,
            fallback_sink=str(
                self.settings.get("route_backup", "") or ""))

    def _capture_output_desc(self, pref_override: str | None = None
                             ) -> str | None:
        """QAudioDevice description matching the wanted sink.
        Measured: QMediaDevices enumerates every PipeWire sink, so
        bridging sink-name tokens (name_tokens) to the device
        description pins the real DAC even when Route-All made the
        virtual sink the OS default (no self-loopback).
        Phase 4A Step C: macOS では QMediaDevices.audioOutputs() の
        物理デバイスだけから出力先を解決（仮想デバイスは必ず除外、
        ハウリング防止）。優先トークンは player.devices の id 一致
        名（未指定 Auto 時は自動選択 DAC 名）から生成。Linux は従来そのまま。"""
        from PySide6.QtMultimedia import QMediaDevices
        descs = [d.description() or "" for d
                 in QMediaDevices.audioOutputs()]
        if sys.platform == "darwin":
            # 仮想デバイスしか残らない場合 → 空文字（ハウリング防止）
            phys = [d for d in descs
                    if d.strip()
                    and not capture.is_virtual_audio_device(d)]
            if not phys:
                return ""
            if pref_override is not None:
                pref_id = pref_override
            else:
                pref_id = (self.player.device_override
                           or str(self.settings.get("priority_dac", "")
                                 or ""))
            if pref_id:
                target = next((d.name for d in self.player.devices
                               if d.id == pref_id), pref_id)
                prefer = capture.name_tokens(target)
            else:
                dev = self.player._pick_alsa_dev()
                target = (dev.name if dev is not None
                          else str(getattr(self.player, "dac_name", "") or ""))
                prefer = capture.name_tokens(target) if target else []
            return capture.match_device_desc(phys, prefer) or ""
        # Linux: 従来経路そのまま（PipeWire シンク名 → 物理 DAC）
        want = self._preferred_sink_name()
        prefer = capture.name_tokens(want) if want else []
        return capture.match_device_desc(descs, prefer)

    def _sync_capture_engine(self) -> None:
        if getattr(self, "_closing", False):
            return
        if sys.platform != "linux":
            # Mac Phase 1: the virtual sink / monitor engine needs
            # PipeWire + pactl — it never runs off Linux (the page
            # itself is already hidden by the sidebar guard).
            # Phase 4A Step C: macOS では Pure Direct 中のみ engine を
            # 停止（ffmpeg avfoundation 経路は Desktop / DSP モード限定）。
            # それ以外の非 Linux は従来通り即 return（起動時 1200ms
            # singleShot 等で不要なサブプロセスを一切起動しない）。
            if (sys.platform == "darwin"
                    and self.player.mode == "pure"
                    and self.cap_engine.active):
                self.cap_engine.stop()
                self.capturePage.set_meter_active(False)
                self._refresh_capture_status()
            return
        want = (capture.sink_loaded()
                and self.player.mode == "desktop")
        started = False
        if want and not self.cap_engine.active:
            ok = self.cap_engine.start(self._capture_output_desc())
            started = ok or self.cap_engine.active
            self.capturePage.set_meter_active(
                self.cap_engine.active)
            if not ok:
                self.status.showMessage(
                    f"System Capture start failed: "
                    f"{self.cap_engine.error}", 4000)
        elif not want and self.cap_engine.active:
            self.cap_engine.stop()
            self.capturePage.set_meter_active(False)
        self._refresh_capture_status()
        # batch5 (C-10 continued, 実測 pw-link -l): every call here
        # follows a default-sink / device / module change. An engine
        # that KEPT running across the change now records whatever
        # monitor became default — typically the physical DAC itself
        # (self-feed loop = double, distorted audio). Pull its input
        # back; a freshly started engine self-pins via _pin_watch.
        if self.cap_engine.active and not started:
            self._ensure_capture_pinned()

    def _ensure_capture_pinned(self) -> None:
        """Worker-thread call of CaptureEngine.reattach_input (pactl
        subprocesses never run on the GUI thread; result returns via
        the _CdWorkerDone bridge)."""
        eng = self.cap_engine
        if not getattr(eng, "active", False) or self._cap_pin_busy:
            return
        self._cap_pin_busy = True

        def wrap():
            try:
                ok = bool(eng.reattach_input(restart_on_fail=True))
                err = "" if ok else str(getattr(eng, "error", "")
                                        or "")
            except Exception as exc:            # noqa: BLE001
                ok, err = False, str(exc)
            try:
                self._cap_pin_done.done.emit(ok, err)
            except RuntimeError:
                pass

        threading.Thread(target=wrap, daemon=True).start()

    def _cap_pin_slot(self, ok, err) -> None:
        self._cap_pin_busy = False
        if getattr(self, "_closing", False):
            return
        if not ok and err:
            self.status.showMessage(
                f"System Capture input pin error: {err}", 5000)

    # ── Phase 4A Step C: macOS System Capture ハンドラ群 ──
    # Linux 経路は従来と完全同一。darwin 経路は ffmpeg avfoundation
    # 実測のみ（pactl / pw-metadata / systemctl は一切呼ばない）。

    def _toggle_capture_sink(self, on: bool) -> None:
        """btnSink ON/OFF のプラットフォーム別分岐。
        Linux: capture.ensure_sink()/remove_sink() + status refresh +
        engine sync（従来と完全同一）。
        macOS: _toggle_mac_capture（仮想入力→物理 DAC の ffmpeg
        avfoundation 経路、pactl 系は呼ばない）。"""
        if sys.platform == "darwin":
            self._toggle_mac_capture(on)
            return
        if on:
            capture.ensure_sink()
        else:
            capture.remove_sink()
        self._refresh_capture_status()
        self._sync_capture_engine()

    def _on_capture_refresh(self) -> None:
        """btnRefresh のプラットフォーム別分岐。
        Linux: _refresh_capture_status()（従来そのまま）。
        macOS: _refresh_capture_status(force=True)（ffmpeg
        avfoundation の devices 再実測、pactl 系は呼ばない）。"""
        if sys.platform == "darwin":
            self._refresh_capture_status(force=True)
            return
        self._refresh_capture_status()

    def _on_mac_capture_input_changed(self, name: str) -> None:
        """macOS 仮想入力コンボの選択変更（macInputChanged）。
        非 darwin は即 return（Linux 経路不变）。
        settings に mac_capture_input を保存し、engine が active なら
        _toggle_mac_capture(True) で再配線、さなければは status refresh
        のみ。"""
        if sys.platform != "darwin":
            return
        self.settings.set("mac_capture_input", name)
        if self.cap_engine.active:
            self._toggle_mac_capture(True)
        else:
            self._refresh_capture_status()

    def _toggle_mac_capture(self, on: bool) -> None:
        """macOS System Capture の ON/OFF 本体（ffmpeg avfoundation
        経路、pactl / pw-metadata / systemctl は一切呼ばない）。
        - OFF: engine stop + meter inactive + status refresh。
        - Pure Direct 中: btnSink を Capture OFF へ戻し、Desktop/DSP
          モード限定のガイド表示（engine は ffmpeg 経路のみ）。
        - 仮想入力未検出: btnSink を Capture OFF へ戻し、ガイド表示。
        - 検出済み: settings に mac_capture_input 保存、
          _capture_output_desc() で物理 DAC 出力先解決、
          cap_engine.start(out_desc, input_source=str(dev["index"]))。"""
        if not on:
            self.cap_engine.stop()
            self.capturePage.set_meter_active(False)
            self._refresh_capture_status()
            return
        if self.player.mode == "pure":
            self.capturePage.btnSink.blockSignals(True)
            self.capturePage.btnSink.setChecked(False)
            self.capturePage.btnSink.setText("Capture OFF")
            self.capturePage.btnSink.blockSignals(False)
            self.status.showMessage(
                "System Capture is only available in Desktop / DSP mode "
                "(disabled in Pure Direct)", 4000)
            self._refresh_capture_status()
            return
        devs = self._mac_cap_devices or capture.list_mac_input_devices()
        sel = (self.capturePage.selected_mac_input()
               or str(self.settings.get("mac_capture_input", "") or ""))
        dev = capture.pick_mac_virtual_input(devs, preferred=sel)
        if dev is None:
            self.capturePage.btnSink.blockSignals(True)
            self.capturePage.btnSink.setChecked(False)
            self.capturePage.btnSink.setText("Capture OFF")
            self.capturePage.btnSink.blockSignals(False)
            self.status.showMessage(
                "No virtual audio input (e.g., BlackHole 2ch) detected",
                5000)
            self._refresh_capture_status()
            return
        self.settings.set("mac_capture_input", dev["name"])
        out_desc = self._capture_output_desc() or ""
        ok = self.cap_engine.start(out_desc,
                                   input_source=str(dev["index"]))
        if not ok:
            self.capturePage.btnSink.blockSignals(True)
            self.capturePage.btnSink.setChecked(False)
            self.capturePage.btnSink.setText("Capture OFF")
            self.capturePage.btnSink.blockSignals(False)
            self.capturePage.set_meter_active(False)
            self.status.showMessage(
                self.cap_engine.error or "System Capture start failed", 5000)
        else:
            self.capturePage.set_meter_active(True)
            self.status.showMessage(
                f"System Capture started: {dev['name']} → {out_desc}", 4000)
        self._refresh_capture_status()

    def _toggle_route(self, on: bool) -> None:
        cur = capture.default_sink()
        if on:
            # batch4: Route-All streams desktop audio through the
            # capture engine, whose output is the physical DAC.  In
            # Pure Direct (ALSA exclusive) the engine is stopped by
            # design — routing everything into the sink would just
            # mute the desktop; refuse and keep the button honest.
            if self.player.mode == "pure":
                self.capturePage.btnRoute.blockSignals(True)
                self.capturePage.btnRoute.setChecked(False)
                self.capturePage.btnRoute.blockSignals(False)
                self.status.showMessage(
                    "System Capture is only available in Desktop / DSP mode "
                    "(disabled in Pure Direct)", 4000)
                return
            if cur and cur != capture.SINK_NAME:
                self.settings.set("route_backup", cur)
            # batch4 (C-10): resolve and pin physical DAC BEFORE flipping
            # the OS default to our virtual sink so the player can never
            # feed its own input (self-oscillation).
            phys_desc = self._capture_output_desc() or ""
            if phys_desc:
                self.player.qt_device_desc = phys_desc
            else:
                from PySide6.QtMultimedia import QMediaDevices
                if QMediaDevices.audioOutputs():
                    self.capturePage.btnRoute.blockSignals(True)
                    self.capturePage.btnRoute.setChecked(False)
                    self.capturePage.btnRoute.blockSignals(False)
                    self.status.showMessage(
                        "System Capture: cannot resolve physical DAC output; "
                        "not switching default to Pure Player "
                        "(loopback guard)", 5000)
                    return
            ok = capture.set_default_sink(capture.SINK_NAME)
            if ok:
                self._repin_player_output()
            else:
                self.player.qt_device_desc = ""
            phys_id, phys_name = self._preferred_sink_target()
            if phys_id:
                capture.reown_streams(phys_id)
            self.status.showMessage(
                "OS default output → Pure Player (all system audio "
                "routed via 64-bit EQ to DAC"
                + ("" if not phys_name else
                   f", output: {phys_name}")
                + ")"
                if ok else "Failed to switch default sink", 4000)
        else:
            self.player.qt_device_desc = ""
            back = str(self.settings.get("route_backup", "") or "")
            phys_id, phys_name = self._preferred_sink_target()
            if not back or back == capture.SINK_NAME:
                back = phys_name or back
            if back:
                capture.set_default_sink(back)
            # batch5 (Route All ON→OFF の二重再生): 仮想シンク内に
            # 残った stream（Route All の残骸・行ボタンで手動ピン
            # 留めしたもの）は engine が返し続ける一方、アプリ側
            # は既定へ別の経路を開くため、同一音声が2経路で厚く
            # 聞こえた。OFF = 全てを物理側へ戻す、が利用者の意図。
            if phys_id:
                try:
                    sink_id = next(
                        (s["id"] for s in capture.list_sinks()
                         if s["name"] == capture.SINK_NAME), "")
                    if sink_id:
                        for row in capture.list_sink_inputs():
                            if row.get("sink") == sink_id:
                                capture.move_sink_input(
                                    row["id"], phys_id)
                except Exception:                    # noqa: BLE001
                    pass
            self.status.showMessage(
                f"Restored OS default output: {back or '?'}", 3000)
        self._sync_capture_engine()

    def _repin_player_output(self) -> None:
        """batch4: while the OS default is our virtual sink (Route
        All ON) the Desktop engine must re-open on an explicit
        physical device (QtSinkOutput allow_default=False) instead
        of the default.  Measured on the real machine: the engine
        kept feeding the sink it had opened, and the loopback only
        bites on the NEXT track — so pin at every route change."""
        if sys.platform != "linux":
            # Mac Phase 1: the Route-All loopback guard is pure
            # PipeWire (virtual sink) machinery — off Linux the
            # engine never runs and qt_device_desc stays "" (the
            # default), same as this handler's else-branch.
            return
        if (self.player.mode == "desktop"
                and capture.default_sink() == capture.SINK_NAME):
            self.player.qt_device_desc = (
                self._capture_output_desc() or "")
            if not self.player.qt_device_desc:
                from PySide6.QtMultimedia import QMediaDevices
                if QMediaDevices.audioOutputs():
                    self.status.showMessage(
                        "System Capture: cannot resolve physical DAC output; "
                        "not switching default to Pure Player "
                        "(loopback guard)", 5000)
                    capture.set_default_sink(
                        capture.physical_sink_name(
                            str(self.settings.get("priority_dac", "")
                                or ""), self.player.alsa_devices,
                            fallback_sink=str(
                                self.settings.get("route_backup", "")
                                or ""))
                        or capture.SINK_NAME)
        else:
            self.player.qt_device_desc = ""

    def _preferred_sink_target(self) -> tuple[str, str]:
        name = self._preferred_sink_name()
        for s in capture.list_sinks():
            if s["name"] == name:
                return s["id"], s["name"]
        return capture.physical_sink_id()

    def _move_stream(self, sid: str, to_pure: bool) -> None:
        if to_pure:
            sinks = capture.list_sinks()
            tgt = next((s["id"] for s in sinks
                        if s["name"] == capture.SINK_NAME), "")
        else:
            tgt, _n = self._preferred_sink_target()
        if tgt and capture.move_sink_input(sid, tgt):
            if to_pure:
                self.status.showMessage(
                    "Routed app audio to Pure Player "
                    "(pactl move-sink-input)", 3000)
            else:
                self.status.showMessage(
                    "Returned app audio to DAC", 3000)
        self._refresh_capture_status()

    def _collect_capture_state(self) -> dict:
        """batch4: ALL subprocess reads in one place — safe to run
        on a worker thread (capture.* only touches settings/player
        attribute reads, no widgets)."""
        loaded = capture.sink_loaded()
        lat = capture.current_latency()
        if not lat:
            lat = int(self.settings.get("capture_latency", 0) or 0)
        route = capture.default_sink() == capture.SINK_NAME
        spec = capture.sink_spec() if loaded else ""
        sinks = capture.list_sinks()
        pure_id = next((s["id"] for s in sinks
                        if s["name"] == capture.SINK_NAME), "")
        rows = [r for r in capture.list_sink_inputs()
                if r.get("corked") != "yes"
                and not capture.is_own_stream(r)]
        return {
            "loaded": loaded,
            "lat": int(lat),
            "route": route,
            "default": capture.default_sink(),
            "spec": spec,
            "pure_id": pure_id,
            "rows": rows,
            "unit_en": capture.unit_enabled(),
            "unit_inst": capture.unit_installed(),
            "dac_name": self._preferred_sink_name(),
            "status_line": (
                f"Pure Player virtual sink: "
                f"{'ON' if loaded else 'OFF'} · "
                f"default={capture.default_sink() or '?'}"),
        }

    def _apply_capture_state(self, st: dict) -> None:
        self._cap_lat = st["lat"]
        rows = st["rows"]
        n_into = sum(1 for r in rows if r.get("sink")
                     == st["pure_id"])
        self.capturePage.capStatus.setText(st["status_line"])
        self.capturePage.set_badges(
            st["loaded"], self.cap_engine.active, st["route"],
            st["unit_en"], st["unit_inst"],
            self.player.bank.active, st["lat"],
            capture.sink_display_name(st["dac_name"]) or "–")
        spec = st["spec"]
        fmt = capture.spec_text(spec) if spec else (
            "48kHz / 32-bit Float Stereo" if st["loaded"] else "")
        self.capturePage.set_format(fmt, n_into)
        self.capturePage.rebuild_streams(
            rows, st["pure_id"], str(os.getpid()))

    # ── Phase 4A Step C: macOS ステータス収集・反映 ──
    def _collect_mac_capture_state(self, force: bool = False) -> dict:
        """macOS 仮想入力 device cache の収集（ffmpeg avfoundation
        実測、pactl / pw-metadata / systemctl は一切呼ばない）。"""
        devs = capture.list_mac_input_devices(force=force)
        pref = str(self.settings.get("mac_capture_input", "") or "")
        picked = capture.pick_mac_virtual_input(devs, preferred=pref)
        has_virt = any(d.get("is_virtual") for d in devs)
        return {"mac": True, "devices": devs,
                "selected": picked["name"] if picked else "",
                "has_virt": has_virt}

    def _apply_mac_capture_state(self, st: dict) -> None:
        """macOS ステータス反映（CaptureView の mac 分岐）。"""
        devs = st["devices"]
        self._mac_cap_devices = devs
        selected = st["selected"]
        has_virt = st["has_virt"]
        out_desc = self._capture_output_desc() or ""
        active = self.cap_engine.active
        self.capturePage.set_mac_devices(devs, selected)
        self.capturePage.set_badges(
            has_virt, active, False, False, False,
            self.player.bank.active, 0,
            out_desc or "Physical DAC not detected")
        self.capturePage.set_meter_active(active)
        self.capturePage.capStatus.setText(
            f"Virtual input: {selected or 'not detected'} · "
            f"output={out_desc or 'not detected'}")
        self.capturePage.set_format(
            "48kHz / 32-bit Float Stereo" if active else "",
            1 if active else 0)

    def _refresh_capture_status(self, force: bool = False) -> None:
        self._cap_poll_gen = getattr(self, "_cap_poll_gen", 0) + 1
        if sys.platform == "darwin":
            try:
                self._apply_mac_capture_state(
                    self._collect_mac_capture_state(force=force))
            except (OSError, RuntimeError, ValueError):
                pass
            return
        if sys.platform != "linux":
            # Mac Phase 1: every read in _collect_capture_state is
            # pactl/pw-metadata — never spawn it off Linux.
            return
        # immediate (user-initiated) path — cheap now that capture
        # read helpers are short-TTL cached; heavy periodic polling
        # goes through _start_capture_poll (worker) instead.
        try:
            self._apply_capture_state(self._collect_capture_state())
        except (OSError, RuntimeError, ValueError):
            pass

    def _start_capture_poll(self) -> None:
        if getattr(self, "_closing", False):
            return
        if sys.platform not in ("linux", "darwin"):
            # Mac Phase 1: the worker poll runs _collect_capture_state
            # (pactl/pw-metadata) — keep the 80 ms tick quiet.
            return
        if self._cap_poll_busy:
            return
        self._cap_poll_busy = True
        self._cap_poll_gen = getattr(self, "_cap_poll_gen", 0) + 1
        gen = self._cap_poll_gen

        def work() -> None:
            err = None
            data = None
            try:
                data = (self._collect_mac_capture_state()
                        if sys.platform == "darwin"
                        else self._collect_capture_state())
                if isinstance(data, dict):
                    data["_gen"] = gen
            except Exception as exc:            # noqa: BLE001
                err = str(exc)
            try:
                self._cap_poll_done.done.emit(data, err)
            except RuntimeError:
                pass

        threading.Thread(target=work, daemon=True).start()

    def _cap_poll_slot(self, data: object, err: object) -> None:
        self._cap_poll_busy = False
        if getattr(self, "_closing", False):
            return
        if err is not None or not isinstance(data, dict):
            return
        if data.get("_gen") != getattr(self, "_cap_poll_gen", 0):
            return
        self._cap_last_poll_ts = time.monotonic()
        try:
            if data.get("mac"):
                self._apply_mac_capture_state(data)
            else:
                self._apply_capture_state(data)
        except RuntimeError:      # window torn down
            pass

    def _cap_tick(self) -> None:
        if self.stack.currentIndex() != 4:
            return
        try:
            if self.cap_engine.active:
                self.capturePage.set_levels(
                    self.cap_engine.levels())
                self.capturePage.set_buffer_ms(
                    self.cap_engine.queue_ms(),
                    int(getattr(self, "_cap_lat", 0)))
            self._cap_div += 1
            if self._cap_div % 20 == 0:
                self._start_capture_poll()
        except RuntimeError:
            pass

    def _toggle_daemon(self, enable: bool) -> None:
        # batch4: never hardcode the launcher path — the desktop
        # file / systemd environment may lack ~/.local/bin in PATH.
        from pure_player.app import PROJ_DIR
        uv = capture.resolve_uv()
        capture.install_unit(uv, PROJ_DIR)
        state = capture.enable_unit(enable)
        self.settings.set("daemon_unit", enable)
        self.status.showMessage(
            f"pure-player-daemon {state}", 4000)
        self._sync_capture_engine()

