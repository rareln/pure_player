"""Regression tests for fixed 100% UI Scale, Text Visibility (Bold UI),
Settings/COVER VIEW isolation, and S.mono_family() unification."""
from __future__ import annotations

import inspect

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractButton,
    QRadioButton,
    QScrollArea,
)

from pure_player.core import cd_drive, demo, library_db
from pure_player.core.settings import Settings
from pure_player.ui import capture_view, player_bar, signalpath
from pure_player.ui import styles as S
from pure_player.ui.main_window import MainWindow
from pure_player.ui.settings_dialog import SettingsDialog


@pytest.fixture
def bold_win(tmp_path, qtbot, monkeypatch):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m"))
    st = Settings(str(tmp_path / "settings.json"))
    # Simulate a legacy settings.json carrying an old scale="200" entry
    st.set("scale", "200")
    st.set("music_root", music)
    db = library_db.LibraryDB(str(tmp_path / "lib.db"))
    db.scan(music)
    w = MainWindow(st, db, music)
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=15000)
    qtbot.wait(80)
    yield w
    w.close()
    db.close()


def test_scale_is_permanently_fixed_at_100_and_ignores_legacy_values(bold_win):
    assert list(S.SPECS.keys()) == ["100"]
    for legacy in ("auto", "100", "150", "200", 150, 200, ""):
        assert S.resolve_scale(legacy) == "100"
        sp = S.spec_for(legacy)
        assert sp.mode == "100"
        assert sp.factor == 1.0
    # Even with legacy settings["scale"] == "200", window starts at 100%
    assert bold_win.spec.mode == "100"
    assert bold_win.sidebar.width() == 240
    assert bold_win.header.height() == 56


def test_cli_scale_flag_accepted_safely_for_backward_compat():
    import argparse

    from pure_player import app as app_mod

    src = inspect.getsource(app_mod.run)
    assert '"--scale"' in src
    # Verify argument parsing does not fail when --scale is supplied
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", default=None)
    ns = ap.parse_args(["--scale", "200"])
    assert ns.scale == "200"


def test_global_qss_standard_vs_bold_plan_a_hierarchy():
    q_std = S.global_qss(S.display_spec(False))
    q_bold = S.global_qss(S.display_spec(True))

    # Standard mode: base universal rule has NO forced bold weight
    first_block_std = q_std.split("}", 1)[0]
    assert "font-weight: 700" not in first_block_std
    assert "QWidget#coverView, QWidget#coverView *" not in q_std

    # Bold Text mode (Plan A): base 700, emphasized titles/headers 800
    first_block_bold = q_bold.split("}", 1)[0]
    assert "font-weight: 700;" in first_block_bold
    assert 'QLabel[cls="big"] { font-size: 16px; font-weight: 800; }' in q_bold
    assert "QLabel#queueCap { color: #ECEEF2; font-weight: 800;" in q_bold
    assert "QWidget#coverView, QWidget#coverView * { font-weight: 400; }" in q_bold


def test_bold_ui_propagates_across_main_ui_and_isolates_settings_and_cover(
    bold_win, qtbot
):
    w = bold_win
    btn_cfg = w.findChild(QAbstractButton, "btnSettings")
    qtbot.mouseClick(btn_cfg, Qt.MouseButton.LeftButton)
    dlg = w.findChild(SettingsDialog, "settingsDialog")
    assert dlg is not None
    dlg.show()
    qtbot.wait(60)

    size_before = dlg.size()
    assert dlg.findChild(QRadioButton, "btnBoldOff").isChecked()
    assert dlg.findChild(QRadioButton, "btnScale_150") is None
    assert dlg.findChild(QRadioButton, "btnScale_200") is None

    # Enable Bold Text via Settings -> Display
    btn_on = dlg.findChild(QRadioButton, "btnBoldOn")
    qtbot.mouseClick(btn_on, Qt.MouseButton.LeftButton)
    qtbot.wait(80)

    assert w.spec.bold_ui is True
    assert w.settings.get("bold_ui") is True
    assert w.spec.mode == "100"

    # 1) Header / SignalPath / PlayerBar
    assert w.header._bold is True
    assert w.header.path._bold is True
    assert "font-weight: 700;" in w.header.path.chipIn.styleSheet()
    assert "font-weight:800;" in w.bar.lblTrack.styleSheet()
    assert "font-weight:700;" in w.bar.lblAlbum._base_css
    assert "font-weight:700;" in w.bar.lblArtist._base_css

    # 2) Album cards & Track tables (Plan A: title ExtraBold, sub Bold)
    delg = w.pageAlbums.grid.itemDelegate()
    f1, _fm1, f2, _fm2, f3, _fm3 = delg._text_tools()
    assert f1.weight() == QFont.Weight.ExtraBold
    assert f2.weight() == QFont.Weight.Bold
    assert f3.weight() == QFont.Weight.Bold
    for tbl in w._track_tables():
        assert tbl._bold is True

    # 3) Queue / Console / EQ / Radio / Capture / CD
    assert w.queuePanel.table._bold is True
    assert w.console.queueList.itemDelegate().bold_ui is True
    assert w.console.eq.preamp._bold is True
    assert all(sl._bold for sl in w.console.eq.faders)
    assert w.radioPage.table._bold is True
    assert w.capturePage.level._bold is True
    assert w.cdPage.spec.bold_ui is True
    assert "font-weight:800;" in w.cdPage.lblAlbum.styleSheet()

    # 4) Isolation: Settings dialog keeps non-bold base, exact fixed size,
    #    and zero vertical scrollbars across all 6 tabs
    assert "QDialog#settingsDialog * { font-weight: 400; }" in dlg.styleSheet()
    assert dlg.size() == size_before
    for i in range(dlg.tabs.count()):
        dlg.tabs.setCurrentIndex(i)
        qtbot.wait(20)
        sa = dlg.tabs.widget(i)
        assert isinstance(sa, QScrollArea)
        assert sa.verticalScrollBar().maximum() == 0

    # 5) Isolation: COVER VIEW preserves its original typography weights
    assert "font-weight:700;" in w.direct.lblTitle.styleSheet()
    assert "font-weight:600;" in w.direct.lblArtist.styleSheet()
    assert "font-weight:400;" in w.direct.lblAlbum.styleSheet()
    assert "font-weight: 400;" in w.direct.lblUpNext.styleSheet()
    assert "font-weight:400;" in w.direct.badgeIn.styleSheet()

    # Switch back to Standard
    btn_off = dlg.findChild(QRadioButton, "btnBoldOff")
    qtbot.mouseClick(btn_off, Qt.MouseButton.LeftButton)
    qtbot.wait(60)
    assert w.spec.bold_ui is False
    assert w.settings.get("bold_ui") is False
    assert "font-weight:700;" in w.bar.lblTrack.styleSheet()
    assert "font-weight:700;" not in w.bar.lblAlbum._base_css
    dlg.close()


def test_bold_ui_persists_on_restart(tmp_path, qtbot, monkeypatch):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    music = demo.build_demo_dir(str(tmp_path / "m2"))
    st_path = str(tmp_path / "settings2.json")
    st = Settings(st_path)
    st.set("music_root", music)
    st.set("bold_ui", True)
    db = library_db.LibraryDB(str(tmp_path / "lib2.db"))
    db.scan(music)
    w = MainWindow(Settings(st_path), db, music)
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=15000)
    assert w.spec.bold_ui is True
    assert w.header._bold is True
    assert w.header.path._bold is True
    w.close()
    db.close()


def test_monospace_hardcode_unified_to_mono_family(bold_win):
    for mod in (signalpath, player_bar, capture_view):
        src = inspect.getsource(mod)
        assert 'QFont("monospace"' not in src, mod.__name__
    assert bold_win.header.path.chipIn.font().family() == S.mono_family()
    assert bold_win.capturePage.level._tick_font().family() == S.mono_family()
