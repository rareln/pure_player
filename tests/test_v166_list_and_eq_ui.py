"""v1.6.6 regression & feature tests:
- Phase 1: List UI playing row renders purely in SUCCESS green (#34D399)
  even while selected (e.g. double-clicked to play), keeping the subtle
  dark highlight background (#262B35) and Qt selection intact across
  TrackTable, QueueTable, and StreamTable.
- Phase 2:
  * Graphic EQ 10-band & 15-band full-width alignment synced to ResponseCurve
    log frequency axis, normalized 0.0 dB readouts (never -0.0 / +0.0),
    double-click label reset.
  * Parametric EQ RME-style 6 vertical channel strips (01..06 left-to-right,
    FREQ -> GAIN -> Q stacked vertically), logarithmic Q knob, Reset button.
  * Knob 270-degree geometry (7:30 -> 4:30 clockwise, bottom gap open),
    amber LED arc strictly matching pointer tip (unipolar from 7:30,
    bipolar GAIN from 12:00), Shift-drag fine precision, Band OFF dim,
    HPF/LPF unused GAIN disable, and ResponseCurve band highlight linkage.
"""
from __future__ import annotations

import math

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QColor, QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QComboBox, QFrame, QLabel, QWidget  # noqa: E402

from pure_player.core.dsp_eq import EQState  # noqa: E402
from pure_player.ui import styles as S  # noqa: E402
from pure_player.ui.eq_widget import (  # noqa: E402
    EqWidget,
    Knob,
    _fmt_gain_db,
)
from pure_player.ui.library_view import TrackTable  # noqa: E402
from pure_player.ui.radio_view import StreamTable  # noqa: E402


def _count_color(img, target_hex: str, tol: int = 36) -> int:
    tc = QColor(target_hex)
    tr, tg, tb = tc.red(), tc.green(), tc.blue()
    cnt = 0
    for y in range(img.height()):
        for x in range(img.width()):
            c = img.pixelColor(x, y)
            if (abs(c.red() - tr) <= tol
                    and abs(c.green() - tg) <= tol
                    and abs(c.blue() - tb) <= tol):
                cnt += 1
    return cnt


# ------------------------------------------------------------------
# Phase 1: Playing + Selected row stays pure SUCCESS green (no amber)
# ------------------------------------------------------------------
def test_v166_phase1_track_table_selected_playing_row_pure_green(qtbot):
    tbl = TrackTable(font_px=13)
    qtbot.addWidget(tbl)
    tbl.resize(900, 260)
    items = [
        {"track_id": 101, "number": 1, "title": "First Track",
         "performer": "Artist A", "album": "Album X", "duration": 200,
         "bits": 16, "rate": 44100, "channels": 2, "kind": "wav"},
        {"track_id": 102, "number": 2, "title": "Second Playing Track",
         "performer": "Artist A", "album": "Album X", "duration": 245,
         "bits": 24, "rate": 96000, "channels": 2, "kind": "flac"},
    ]
    tbl.set_alternate(True)
    tbl.set_items(items)
    tbl.set_playing(102, paused=False)
    tbl.selectRow(1)
    tbl.show()
    qtbot.wait(40)

    # Selection model remains intact
    assert {i.row() for i in tbl.selectedIndexes()} == {1}

    # Grab columns 1..7 of row 1 (Title..FileType) — must contain green text
    # and zero amber selection text, over subtle dark highlight ROW_LIT.
    vp = tbl.viewport()
    img = vp.grab().toImage()
    r_rect = tbl.visualRect(tbl.model().index(1, 1))
    row_img = img.copy(r_rect.x(), r_rect.y(),
                       max(1, vp.width() - r_rect.x() - 2), r_rect.height())
    green_px = _count_color(row_img, S.SUCCESS, tol=42)
    amber_px = _count_color(row_img, S.ACCENT, tol=36)
    lit_px = _count_color(row_img, S.ROW_LIT, tol=10)
    assert green_px >= 40, f"expected green glyphs, got {green_px}"
    assert amber_px == 0, f"unexpected amber selection bleed: {amber_px}px"
    assert lit_px >= 200, "subtle ROW_LIT background should remain (Option A)"

    # Non-playing selected row (row 0) still shows amber selection color
    tbl.selectRow(0)
    qtbot.wait(30)
    img0 = vp.grab().toImage()
    r0 = tbl.visualRect(tbl.model().index(0, 1))
    row0_img = img0.copy(r0.x(), r0.y(),
                         max(1, vp.width() - r0.x() - 2), r0.height())
    assert _count_color(row0_img, S.ACCENT, tol=42) >= 30


def test_v166_phase1_stream_table_selected_playing_row_pure_green(qtbot):
    st = StreamTable(font_px=13)
    qtbot.addWidget(st)
    st.resize(820, 220)
    station = {
        "name": "Test Radio",
        "streams": [
            {"label": "MP3 320k", "codec": "MP3", "sample_rate": 44100,
             "bitrate_kbps": 320, "url": "http://example/mp3"},
            {"label": "FLAC Lossless", "codec": "FLAC", "sample_rate": 48000,
             "bitrate_kbps": 0, "url": "http://example/flac"},
        ],
    }
    st.set_station(station, lambda *_a: None)
    st.set_playing("http://example/flac")
    st.selectRow(1)
    st.show()
    qtbot.wait(40)

    vp = st.viewport()
    img = vp.grab().toImage()
    r_rect = st.visualRect(st.model().index(1, 1))
    # Exclude col 5 Action button
    end_x = st.visualRect(st.model().index(1, 4)).right()
    row_img = img.copy(r_rect.x(), r_rect.y(),
                       max(1, end_x - r_rect.x()), r_rect.height())
    assert _count_color(row_img, S.SUCCESS, tol=42) >= 30
    assert _count_color(row_img, S.ACCENT, tol=36) == 0


# ------------------------------------------------------------------
# Phase 2-1: Graphic EQ alignment, 0.0 normalization, 10 & 15 band
# ------------------------------------------------------------------
def test_v166_phase2_graphic_eq_10_and_15_band_alignment(qtbot):
    state = EQState(enabled=True, mode="graphic", graphic_n=10)
    eq = EqWidget(state)
    qtbot.addWidget(eq)
    eq.resize(1160, 620)
    eq.show()
    qtbot.wait(50)

    # 10-band: slots 0..9 visible, 10..14 hidden
    slots = [eq.findChild(QWidget, f"eqFaderSlot_{i}") for i in range(15)]
    assert all(s.isVisibleTo(eq) for s in slots[:10])
    assert all(not s.isVisibleTo(eq) for s in slots[10:])

    # Full-width symmetrical spread (neither left-clumped nor left-gapped)
    rack_w = eq.gr.width()
    centers10 = [s.x() + s.width() / 2.0 for s in slots[:10]]
    assert centers10[-1] > rack_w * 0.85, (centers10[-1], rack_w)
    left_gap10 = slots[0].x()
    right_gap10 = rack_w - (slots[9].x() + slots[9].width())
    assert abs(left_gap10 - right_gap10) <= 2, (left_gap10, right_gap10)
    # Even spacing across all 10 bands
    gaps10 = [centers10[i + 1] - centers10[i] for i in range(9)]
    assert max(gaps10) - min(gaps10) <= 3.0, gaps10
    # Matches ResponseCurve log frequency coordinates closely
    for idx, hz in enumerate((31.5, 63, 125, 250, 500, 1000,
                              2000, 4000, 8000, 16000)):
        cx_curve = eq.curve._x_of(hz)
        assert abs(centers10[idx] - cx_curve) <= max(24.0, slots[0].width() * 0.5)

    # Normalized 0.0 readout (never -0.0 or +0.0) + double-click reset
    assert _fmt_gain_db(-0.0001) == "0.0"
    assert _fmt_gain_db(0.02) == "0.0"
    assert _fmt_gain_db(3.5) == "+3.5"
    assert _fmt_gain_db(-2.4) == "-2.4"
    eq.faders[9].setValue(-0.02)
    lbl9 = eq.findChild(QLabel, "eqFaderVal_9")
    assert lbl9.text() == "0.0"
    eq.faders[2].setValue(4.5)
    lbl2 = eq.findChild(QLabel, "eqFaderVal_2")
    assert lbl2.text() == "+4.5"
    lbl2.doubleClicked.emit()
    assert abs(eq.faders[2].value()) < 1e-6
    assert lbl2.text() == "0.0"

    # 15-band: all 15 visible, non-overlapping, evenly & symmetrically spread
    eq._set_n(15)
    qtbot.wait(30)
    assert all(s.isVisibleTo(eq) for s in slots)
    centers15 = [s.x() + s.width() / 2.0 for s in slots]
    assert centers15[-1] > rack_w * 0.85
    left_gap15 = slots[0].x()
    right_gap15 = rack_w - (slots[14].x() + slots[14].width())
    assert abs(left_gap15 - right_gap15) <= 2, (left_gap15, right_gap15)
    for i in range(14):
        assert slots[i].x() + slots[i].width() <= slots[i + 1].x() + 1


# ------------------------------------------------------------------
# Phase 2-2 & 2-3: Parametric EQ 6 vertical strips + precision Knob
# ------------------------------------------------------------------
def test_v166_phase2_knob_arc_pointer_alignment_and_shift_drag(qtbot):
    # Unipolar FREQ / Q knob: 7:30 (+225 deg) clockwise to 4:30 (-45 deg)
    k = Knob(20.0, 20000.0, log=True, default=1000.0, bipolar=False)
    qtbot.addWidget(k)
    k.setFixedSize(64, 64)
    k.show()

    k.setValue(20.0)
    assert abs(k.pointer_angle_deg() - 225.0) < 0.1
    st, sp = k.arc_angles_deg()
    assert abs(st - 225.0) < 0.1 and abs(sp) < 0.1

    # At midpoint (log midpoint = sqrt(20*20000) = 632.46 Hz) -> 12:00 (90 deg)
    k.setValue(math.sqrt(20.0 * 20000.0))
    assert abs(k.pointer_angle_deg() - 90.0) < 0.2
    st, sp = k.arc_angles_deg()
    assert abs(st - 225.0) < 0.1 and abs(sp + 135.0) < 0.2
    # End of arc == pointer angle!
    assert abs((st + sp) - k.pointer_angle_deg()) < 0.1

    # Pixel verification: at 50% (12 o'clock), amber arc is present on
    # left/upper-left (7:30..12:00) and ABSENT on right/bottom (12:00..6:00)
    qtbot.wait(20)
    img = k.grab().toImage()
    left_amber = _count_color(img.copy(0, 0, 30, 56), S.ACCENT, tol=55)
    bottom_gap = _count_color(img.copy(22, 54, 20, 10), S.ACCENT, tol=55)
    assert left_amber >= 12
    assert bottom_gap == 0

    # Bipolar GAIN knob (Option A): 12:00 (90 deg) origin
    g = Knob(-15.0, 15.0, log=False, default=0.0, bipolar=True)
    qtbot.addWidget(g)
    g.setFixedSize(64, 64)
    g.show()
    g.setValue(0.0)
    assert abs(g.pointer_angle_deg() - 90.0) < 0.1
    assert g.arc_angles_deg() == (90.0, 0.0)

    g.setValue(7.5)   # +50% boost -> 45 deg right of 12:00 -> 22.5 deg
    st_p, sp_p = g.arc_angles_deg()
    assert st_p == 90.0 and sp_p < 0.0
    assert abs((st_p + sp_p) - g.pointer_angle_deg()) < 0.1

    g.setValue(-7.5)  # -50% cut -> left of 12:00 (positive CCW span)
    st_n, sp_n = g.arc_angles_deg()
    assert st_n == 90.0 and sp_n > 0.0
    assert abs((st_n + sp_n) - g.pointer_angle_deg()) < 0.1

    # Shift-drag precision is 5x finer than normal drag
    g.setValue(0.0)
    p0 = QPointF(32.0, 32.0)
    p1 = QPointF(32.0, 12.0)   # 20px upward
    g.mousePressEvent(QMouseEvent(
        QEvent.Type.MouseButtonPress, p0, p0,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    g.mouseMoveEvent(QMouseEvent(
        QEvent.Type.MouseMove, p1, p1,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    g.mouseReleaseEvent(QMouseEvent(
        QEvent.Type.MouseButtonRelease, p1, p1,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier))
    normal_delta = g.value()

    g.setValue(0.0)
    g.mousePressEvent(QMouseEvent(
        QEvent.Type.MouseButtonPress, p0, p0,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.ShiftModifier))
    g.mouseMoveEvent(QMouseEvent(
        QEvent.Type.MouseMove, p1, p1,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.ShiftModifier))
    g.mouseReleaseEvent(QMouseEvent(
        QEvent.Type.MouseButtonRelease, p1, p1,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.ShiftModifier))
    fine_delta = g.value()
    assert normal_delta > 3.0
    assert abs(fine_delta - normal_delta * Knob.FINE_FACTOR) < 0.05


def test_v166_phase2_param_strips_off_dim_hpf_disable_and_curve_link(qtbot):
    state = EQState(enabled=True, mode="parametric")
    eq = EqWidget(state)
    qtbot.addWidget(eq)
    eq.resize(1160, 620)
    eq.show()
    qtbot.wait(50)

    # Reset button avoids "Flat | Flat" duplicate label
    assert eq.btnFlat.text() == "Reset"

    # 6 vertical strips in one horizontal row, FREQ -> GAIN -> Q vertical
    cards = [eq.findChild(QFrame, f"eqStrip_{i}") for i in range(6)]
    for i in range(5):
        assert abs(cards[i].y() - cards[i + 1].y()) <= 2
        assert cards[i + 1].x() > cards[i].x()
    for i in range(6):
        kf = eq.findChild(Knob, f"eqBandFreq_{i}")
        kg = eq.findChild(Knob, f"eqBandGain_{i}")
        kq = eq.findChild(Knob, f"eqBandQ_{i}")
        assert kf.y() < kg.y() < kq.y()
        assert kq.log is True

    # Band OFF dims all 3 knobs in that strip
    chk2 = eq.band_rows[2][0]
    chk2.setChecked(False)
    assert chk2.text() == "OFF"
    assert eq.findChild(Knob, "eqBandFreq_2").is_dimmed()
    assert eq.findChild(Knob, "eqBandGain_2").is_dimmed()
    assert eq.findChild(Knob, "eqBandQ_2").is_dimmed()

    # High-pass disables unused GAIN knob & spinbox
    typ0 = eq.findChild(QComboBox, "eqBandType_0")
    typ0.setCurrentIndex(typ0.findData("highpass"))
    kg0 = eq.findChild(Knob, "eqBandGain_0")
    sp_g0 = eq._band_ctrl[(0, "gain")][1]
    assert not kg0.isEnabled() and kg0.is_dimmed()
    assert not sp_g0.isEnabled()

    # Switching back to peaking re-enables GAIN
    typ0.setCurrentIndex(typ0.findData("peaking"))
    assert kg0.isEnabled() and not kg0.is_dimmed()
    assert sp_g0.isEnabled()

    # Knob hover links active band on ResponseCurve
    kf3 = eq.findChild(Knob, "eqBandFreq_3")
    kf3.hoveredChanged.emit(True)
    assert eq.curve._active_band == 3
    kf3.hoveredChanged.emit(False)
    assert eq.curve._active_band == -1
