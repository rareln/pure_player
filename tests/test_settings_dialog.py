"""SettingsダイアログE2E: 歯車で開き、4タブ（Display/Library/
Audio Output/SysOptimizer — r46でSystem Captureタブは削除）の
全コントロールを実操作し、r46の新機構（スケールバッジ・RAM上限・
列の縦ぞろえ・OS権限バッジ/セットアップ）も検証する。"""
from __future__ import annotations

import sys

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QAbstractButton,
    QCheckBox,
    QComboBox,
    QLabel,
    QMessageBox,
    QWidget,
)

from pure_player.ui import styles as S  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402
from pure_player.ui.settings_dialog import (  # noqa: E402
    SettingsDialog,
)


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    # round 51 guard (see test_e2e_ui): keep Audio CD probes off
    # the real drive
    from pure_player.core import cd_drive
    monkeypatch.setattr(cd_drive, "detect_drives",
                    lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe",
                    lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning",
                                       False), timeout=20000)
    return w


def _open(qtbot, w):
    _click(qtbot, w, "btnSettings")
    d = w.findChild(SettingsDialog, "settingsDialog")
    assert d is not None
    d.show()
    return d


def _click(qtbot, w, objname, pos=None):
    b = w.findChild(QAbstractButton, objname)
    assert b is not None, f"missing {objname}"
    b.setVisible(True)
    if pos is None:
        qtbot.mouseClick(b, Qt.MouseButton.LeftButton)
    else:
        from PySide6.QtTest import QTest
        QTest.mouseClick(b, Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier, pos)
    return b


def _click_radio(qtbot, w, objname):
    from PySide6.QtCore import QPoint
    b = _click(qtbot, w, objname, pos=QPoint(12, 12))
    assert b.isChecked(), f"radio {objname} did not toggle"
    return b


def test_gear_opens_four_sections_no_capture(win, qtbot):
    d = _open(qtbot, win)
    # v1.8.0: seven tabs (Display, Library, Audio Output, SysOptimizer, Shortcuts, Language, Update)
    assert d.tabs.count() == 7
    for i, want in enumerate(("Display", "Library", "Audio Output",
                              "SysOptimizer", "Shortcuts", "Language",
                              "Update")):
        assert d.tabs.tabText(i) == want
    assert "System Capture" not in [d.tabs.tabText(i)
                                    for i in range(d.tabs.count())]
    for name in (
            "btnBoldOff", "btnBoldOn", "lblVisibilityNow",
            "cfgMusicRoot", "cfgMusicFolder", "cfgRescan",
            "cfgAutoScan", "cfgRecentDays", "cfgOutputMode",
            "cfgPriorityDac", "cfgPureBuffer", "cfgDsdMode",
            "cfgAudioCacheMb", "cfgPureBufferNote",
            "cfgOptEnable", "cfgOptRt", "cfgOptMlock",
            "cfgOptBaloo",
            "cfgBadgeRt", "cfgBadgeMlock", "cfgBadgeBaloo",
            "cfgBadgeMacBg",
            "btnOptSetup"):
        assert win.findChild(QWidget, name) is not None, name
    assert win.findChild(QComboBox, "cfgLatency") is None
    assert win.findChild(QCheckBox, "cfgDaemon") is None
    for i in range(4):
        d.tabs.setCurrentIndex(i)
        assert d.tabs.currentIndex() == i
    # second click must re-activate the SAME dialog (no duplicates)
    _click(qtbot, win, "btnSettings")
    assert len(win.findChildren(SettingsDialog)) == 1
    d.close()


def test_option_switches_apply(win, qtbot):
    d = _open(qtbot, win)
    # Library: Recently Added 期間が実際にビュー文言へ反映
    d.tabs.setCurrentIndex(1)
    days = win.findChild(QComboBox, "cfgRecentDays")
    days.setCurrentIndex(days.findData(180))
    assert win.settings.get("recent_days") == 180
    win.show_view("recent")
    assert "180" in win.pageRecent.lblCount.text()
    # Auto-scan toggle persists in settings
    chk = win.findChild(QCheckBox, "cfgAutoScan")
    chk.setChecked(False)
    assert win.settings.get("auto_scan") is False
    chk.setChecked(True)
    # SysOptimizer: sub-switches reach the player + settings
    d.tabs.setCurrentIndex(3)
    rt = win.findChild(QCheckBox, "cfgOptRt")
    rt.setChecked(False)
    assert win.player.opt_rt is False
    assert win.settings.get("opt_rt") is False
    rt.setChecked(True)
    ml = win.findChild(QCheckBox, "cfgOptMlock")
    ml.setChecked(False)
    assert win.player.opt_mlock is False
    ml.setChecked(True)
    master = win.findChild(QCheckBox, "cfgOptEnable")
    master.setChecked(False)
    assert win.player.optimize is False
    # design-finish round 1: the OPT badge reports state via its
    # TEXT/LED, not a checked flag (it is a status badge now)
    assert win.header.btnSysOpt.text().startswith("OPT OFF")
    assert not win.header.btnSysOpt.isChecked()
    master.setChecked(True)
    assert win.header.btnSysOpt.text().startswith("OPT ON")
    # Audio Output: buffer + DSD (pcm only) + priority combo filled
    d.tabs.setCurrentIndex(2)
    buf = win.findChild(QComboBox, "cfgPureBuffer")
    buf.setCurrentIndex(buf.findData(250000))
    assert win.settings.get("pure_buffer_us") == 250000
    buf.setCurrentIndex(buf.findData(500000))
    note = win.findChild(QLabel, "cfgPureBufferNote")
    assert "先読みバッファ時間" in note.text()
    # round 46: RAM preload cap — settings + live engine LRU limit
    ram = win.findChild(QComboBox, "cfgAudioCacheMb")
    assert ram.itemData(ram.findText("2 GB（推奨）")) == 2048
    ram.setCurrentIndex(ram.findData(4096))
    assert win.settings.get("audio_cache_mb") == 4096
    assert win.player._image_cache.max == 4096 << 20
    ram.setCurrentIndex(ram.findData(512))
    assert win.player._image_cache.max == 512 << 20
    ram.setCurrentIndex(ram.findData(2048))
    dsd = win.findChild(QComboBox, "cfgDsdMode")
    assert dsd.count() >= 1 and "PCM" in dsd.currentText()
    dac = win.findChild(QComboBox, "cfgPriorityDac")
    assert dac.count() >= 1  # "Auto" entry at minimum
    d.close()


def test_display_tab_auto_and_manual(win, qtbot):
    d = _open(qtbot, win)
    d.tabs.setCurrentIndex(0)
    # UI Scale is fixed at 100%; Display tab now controls Text Visibility (Bold UI)
    assert win.findChild(QWidget, "scaleAuto") is None
    assert win.findChild(QWidget, "btnScale_150") is None
    assert win.findChild(QWidget, "btnScale_200") is None
    badge = win.findChild(QLabel, "lblVisibilityNow")
    assert badge is not None
    txt = badge.text()
    assert "現在の文字表示" in txt and "標準" in txt and "適用中" in txt
    assert win.spec.mode == "100"
    assert win.sidebar.width() == 240
    _click_radio(qtbot, win, "btnBoldOn")
    assert win.settings.get("bold_ui") is True
    assert win.spec.bold_ui is True
    assert win.spec.mode == "100"
    assert win.sidebar.width() == 240
    assert "太字" in badge.text()
    _click_radio(qtbot, win, "btnBoldOff")
    assert win.settings.get("bold_ui") is False
    assert win.spec.bold_ui is False
    assert "標準" in badge.text()
    d.close()


def test_auto_scale_rule():
    # UI Scale is permanently fixed at 100% across all OSes and screen sizes.
    assert S.auto_scale_for(55.0, "darwin") == "100"
    assert S.auto_scale_for(40.0, "darwin") == "100"
    assert S.auto_scale_for(30.0, "darwin") == "100"
    assert S.auto_scale_for(55.0, "linux") == "100"
    assert S.auto_scale_for(27.0, "win32") == "100"
    assert S.resolve_scale("auto") == "100"
    assert S.resolve_scale("150") == "100"
    assert S.resolve_scale("200") == "100"
    assert S.spec_for(200).mode == "100"
    assert S.spec_for("auto").mode == "100"
    assert S.display_spec(bold_ui=True).bold_ui is True
    assert S.display_spec(bold_ui=False).bold_ui is False


def test_alsa_buffer_option_reaches_backend(tmp_path):
    # the selected pure-direct buffer target must reach set_params
    # (clamped; default keeps the measured 500 ms)
    from pure_player.core.backends.alsa_output import (
        AlsaExclusiveOutput,
    )
    from pure_player.core.backends.base import OutputDevice

    dev = OutputDevice("hw:9,9", "Fake", "alsa-hw")
    o = AlsaExclusiveOutput(dev, 16, buffer_us=250000)
    assert o.buffer_us == 250000
    o2 = AlsaExclusiveOutput(dev, 16, buffer_us=99_000_000)
    assert o2.buffer_us == 2_000_000
    assert AlsaExclusiveOutput(dev).buffer_us == 500000


def test_round46_audio_output_columns_aligned(win, qtbot):
    """round 46: every Audio Output combo (both group boxes) must
    start on the exact same vertical line (190px label column)."""
    d = _open(qtbot, win)
    d.tabs.setCurrentIndex(2)
    qtbot.wait(60)
    xs = []
    for name in ("cfgOutputMode", "cfgPriorityDac", "cfgPureBuffer",
                 "cfgAudioCacheMb", "cfgDsdMode"):
        c = win.findChild(QComboBox, name)
        assert c is not None, name
        xs.append(c.mapTo(d, QPoint(0, 0)).x())
    assert max(xs) - min(xs) <= 1, xs
    assert xs[0] >= 30  # actually after a label column
    d.close()


def test_round46_sysopt_badges_and_setup(win, qtbot, monkeypatch):
    """round 46: the OPT ON* reason is stated per privilege, and a
    one-click pkexec setup offers a copyable manual command."""
    from pure_player.core import optimizer as O
    monkeypatch.setattr(O, "rtprio_available", lambda: False)
    monkeypatch.setattr(O, "rtprio_limit", lambda: 0)
    monkeypatch.setattr(O, "memlock_kb", lambda: 8192)
    monkeypatch.setattr(O, "baloo_status", lambda: "disabled")
    d = _open(qtbot, win)
    d.tabs.setCurrentIndex(3)
    d.refresh_from_state()
    brt = win.findChild(QLabel, "cfgBadgeRt")
    bml = win.findChild(QLabel, "cfgBadgeMlock")
    bbl = win.findChild(QLabel, "cfgBadgeBaloo")
    assert "未設定" in brt.text() and "OPT ON*" in brt.text()
    assert "8192" in bml.text()
    assert "有効" in bbl.text()          # opt_baloo defaults on
    monkeypatch.setattr(O, "rtprio_available", lambda: True)
    monkeypatch.setattr(O, "rtprio_limit", lambda: 90)
    monkeypatch.setattr(O, "memlock_kb", lambda: -1)
    d.refresh_from_state()
    assert brt.text() == "有効: rtprio 90"
    assert bml.text() == "有効: unlimited"

    calls = []

    class _R:
        returncode = 0
        stderr = ""

    def fake_run(args, **kw):
        calls.append(args)
        return _R()
    import pure_player.ui.settings_dialog as sd
    monkeypatch.setattr(sd.subprocess, "run", fake_run)
    btn = win.findChild(QAbstractButton, "btnOptSetup")
    script = sd.SettingsDialog._setup_script()
    assert script.endswith("scripts/setup_optimizer.sh")
    btn.click()
    assert calls and calls[0][0] == "pkexec" \
        and calls[0][1] == "bash" and calls[0][2] == script
    box = d.findChild(QMessageBox, "cfgOptResult")
    assert box is not None
    assert "再ログイン" in box.text()
    info = box.informativeText()
    assert "pkexec" in info and "setup_optimizer.sh" in info
    assert (Qt.TextInteractionFlag.TextSelectableByMouse
            & box.textInteractionFlags())
    box.close()
    d.close()


def test_round46_ram_default_adopted(win, qtbot):
    """legacy audio_cache_mb=0 (auto) is migrated to the documented
    2 GB default when the dialog is opened."""
    win.settings.set("audio_cache_mb", 0)
    d = _open(qtbot, win)
    assert win.settings.get("audio_cache_mb") == 2048
    ram = win.findChild(QComboBox, "cfgAudioCacheMb")
    assert ram.currentData() == 2048
    d.close()


def test_round47_music_folder_rescan_buttons(win, qtbot,
                                             monkeypatch):
    """round 47 (measured): both Music Folder / Rescan buttons in
    the Library tab were inert (objectName only, never connected)."""
    import pure_player.ui.main_window as mw
    calls = []

    def fake_get(parent, title, start, **kw):
        calls.append((title, start))
        return ""     # cancelled
    monkeypatch.setattr(mw.QFileDialog, "getExistingDirectory",
                        fake_get)
    d = _open(qtbot, win)
    d.tabs.setCurrentIndex(1)
    _click(qtbot, win, "cfgMusicFolder")
    assert calls and calls[0][0] == "Music Folder"
    assert win.settings.get("music_root")  # unchanged on cancel

    scans = []
    monkeypatch.setattr(win, "start_scan", lambda: scans.append(1))
    _click(qtbot, win, "cfgRescan")
    assert scans


def test_round47_refresh_does_not_fire_selectors(win, qtbot,
                                                 monkeypatch):
    """round 47: opening the dialog must not live-switch the output
    mode (the combo created at index 0, refresh moved it → fired
    _set_mode on EVERY open); same for the buffer selector."""
    seen = []
    monkeypatch.setattr(win, "_set_mode", lambda m: seen.append(m))
    d = _open(qtbot, win)
    # opening itself must not have switched the mode
    assert seen == []
    d.tabs.setCurrentIndex(2)
    # a non-synced change DOES apply
    cmb = win.findChild(QComboBox, "cfgOutputMode")
    d._syncing = False
    cmb.setCurrentIndex(0 if cmb.currentIndex() else 1)
    assert seen and seen[0] in ("pure", "desktop")
    # a change while refreshing (syncing) does NOT
    n = len(seen)
    d._syncing = True
    cmb.setCurrentIndex(0 if cmb.currentIndex() else 1)
    assert len(seen) == n
    d._syncing = False
    d.close()


# ---------- Phase 2D-3: SysOptimizer のプラットフォーム分岐 -------
#
# darwin 模擬では SCHED_FIFO スイッチ（cfgOptRt）を非表示にし、
# 代わりにスリープ抑止スイッチ（cfgOptCaf）と macOS 実状の
# ステータス（mlock / CoreAudio IOProc / caffeinate）を表示する。
# Linux 側（既定）の表示・文言は一切変更しない回帰ガードも併せ
# もつ。


def test_darwin_sysopt_hides_rt_shows_caf_and_persists(win, qtbot,
                                                       monkeypatch):
    """darwin 模擬で開いた SysOptimizer: cfgOptRt 非表示、
    cfgOptCaf と macOS ステータス（mlock / IOProc / caffeinate）
    表示、切替は settings.json へ保存される。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    d = _open(qtbot, win)
    d.tabs.setCurrentIndex(3)      # SysOptimizer
    d.refresh_from_state()
    rt = win.findChild(QCheckBox, "cfgOptRt")
    caf = win.findChild(QCheckBox, "cfgOptCaf")
    assert rt is not None and caf is not None
    assert rt.isHidden() is True               # SCHED_FIFO は Linux 専用
    assert caf.isHidden() is False             # スリープ抑止は macOS で表示
    b_cp = win.findChild(QLabel, "cfgBadgeCaProc")
    b_cf = win.findChild(QLabel, "cfgBadgeCaf")
    assert b_cp is not None and b_cf is not None
    assert b_cp.isHidden() is False
    assert "自動適用済み" in b_cp.text()
    # 非再生中・スイッチ ON → 実状態は「再生開始時に自動適用」
    assert "再生開始時に自動適用" in b_cf.text()
    # v1.6.7 案A: 下部重複 4 行 (cfgOptStatus) を廃止し、上段に
    # バックグラウンド高負荷プロセス行 (cfgBadgeMacBg) を統合
    assert win.findChild(QLabel, "cfgOptStatus") is None
    b_bg = win.findChild(QLabel, "cfgBadgeMacBg")
    assert b_bg is not None and b_bg.isHidden() is False
    # 切替は Player へ即時反映され、設定ファイルへ保存される
    caf.setChecked(False)
    assert win.player.opt_caf is False
    assert win.settings.get("opt_caf") is False
    import json
    on_disk = json.loads(open(win.settings.path,
                              encoding="utf-8").read())
    assert on_disk["opt_caf"] is False
    d.refresh_from_state()
    assert "スイッチ無効" in b_cf.text()
    caf.setChecked(True)
    assert win.player.opt_caf is True
    assert win.settings.get("opt_caf") is True
    on_disk = json.loads(open(win.settings.path,
                              encoding="utf-8").read())
    assert on_disk["opt_caf"] is True
    # Linux ホストでの模擬なので caffeinate 実起動は起きない
    assert win.player.sleep_guard.active is False
    d.close()


def test_linux_sysopt_keeps_rt_hides_caf(win, qtbot):
    """回帰ガード: Linux（既定環境）では従来通り cfgOptRt が
    表示され、cfgOptCaf と macOS 専用のバッジ行は非表示、
    ステータス文言も rtprio / memlock / baloo のまま。"""
    d = _open(qtbot, win)
    d.tabs.setCurrentIndex(3)
    d.refresh_from_state()
    rt = win.findChild(QCheckBox, "cfgOptRt")
    caf = win.findChild(QCheckBox, "cfgOptCaf")
    assert rt is not None and caf is not None
    assert rt.isHidden() is False
    assert caf.isHidden() is True
    b_cp = win.findChild(QLabel, "cfgBadgeCaProc")
    b_cf = win.findChild(QLabel, "cfgBadgeCaf")
    assert b_cp is not None and b_cf is not None
    assert b_cp.isHidden() is True
    assert b_cf.isHidden() is True
    b_bg = win.findChild(QLabel, "cfgBadgeMacBg")
    assert b_bg is not None and b_bg.isHidden() is True
    assert win.findChild(QLabel, "cfgOptStatus") is None
    d.close()
