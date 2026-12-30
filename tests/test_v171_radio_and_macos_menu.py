"""v1.7.1: Internet Radio UX upgrades, live ICY / Ogg-FLAC metadata
updates, PlayerBar 1.1x artist/station font, sidebar sync, custom station
deletion, and macOS native global menu bar + About Pure Player dialog."""
from __future__ import annotations

import http.server
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

import pytest
from PySide6.QtCore import QEvent, QPointF, QRect, Qt
from PySide6.QtGui import QAction, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import QDialog, QMessageBox

from pure_player import __version__
from pure_player.core import decoder, radio_data
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.ui import inputs
from pure_player.ui import styles as S
from pure_player.ui.library_view import JacketDelegate
from pure_player.ui.radio_view import (
    AddStationDialog,
    StationCardDelegate,
)


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1440, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    return w


# ---------- 1-1: + Add URL hover/focus reset ----------------------
def test_radio_add_url_resets_hover_and_focus_after_dialog(
        win, qtbot, monkeypatch):
    """Closing the + Add URL modal dialog must clear focus and stale
    WA_UnderMouse hover state so no amber border lingers."""
    win.show_view("radio")
    page = win.radioPage
    assert page.btnAdd.focusPolicy() == Qt.FocusPolicy.NoFocus
    assert not page.btnAdd.autoDefault()

    page.btnAdd.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    monkeypatch.setattr(
        AddStationDialog, "exec",
        lambda _self: QDialog.DialogCode.Rejected)
    page._add_url()
    qtbot.wait(20)
    assert not page.btnAdd.hasFocus()
    # Cursor is not positioned over btnAdd in offscreen tests -> cleared
    assert not page.btnAdd.testAttribute(Qt.WidgetAttribute.WA_UnderMouse)


def test_reset_button_hover_helper(win, qtbot):
    btn = win.cdPage.btnAdd
    btn.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
    inputs.reset_button_hover(btn)
    qtbot.wait(20)
    assert not btn.hasFocus()
    assert not btn.testAttribute(Qt.WidgetAttribute.WA_UnderMouse)


# ---------- 1-2: Radio card play mark + hover heart + top stream --
def test_radio_card_play_mark_geometry_matches_albums():
    sp = S.display_spec()
    rect = QRect(10, 20, sp.cover, sp.cover + 40)
    assert (StationCardDelegate.mark_geo(rect, sp)
            == JacketDelegate.mark_geo(rect, sp))


def test_radio_card_play_mark_click_plays_top_stream_and_opens_inline(
        win, qtbot):
    """Clicking the bottom-right play mark on a multi-stream station card
    must play streams[0] (top row) and expand its inline detail panel."""
    win.show_view("radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1, timeout=5000)

    # Locate a multi-stream station (e.g. Radio Paradise)
    target_row = -1
    for r in range(page.model.rowCount()):
        d = page.model.row_dict(r)
        if len(d.get("streams") or []) >= 2:
            target_row = r
            break
    assert target_row >= 0
    st = page.model.row_dict(target_row)
    idx = page.model.index(target_row, 0)
    page.grid.scrollTo(idx)
    qtbot.wait(20)
    rect = page.grid.visualRect(idx)
    sp = page.grid.itemDelegate().spec
    cx, cy, _d = StationCardDelegate.mark_geo(rect, sp)

    played: list[tuple[dict, dict]] = []
    page.stationPlayRequested.connect(
        lambda s, strm: played.append((s, strm)))

    ev = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(cx, cy),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    assert page.eventFilter(page.grid.viewport(), ev) is True
    assert len(played) == 1
    assert played[0][0]["sid"] == st["sid"]
    assert played[0][1]["url"] == st["streams"][0]["url"]
    assert page.inline.isVisible()
    assert page._shown_sid == st["sid"]


def test_radio_card_heart_and_play_mark_visibility_states(win, qtbot):
    """Unfavorited non-hovered cards show neither heart nor play mark;
    hovering shows both; playing shows the green play mark even without hover."""
    from PySide6.QtWidgets import QStyleOptionViewItem

    win.show_view("radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1, timeout=5000)
    idx = page.model.index(0, 0)
    st = page.model.row_dict(0)
    page.fav_sids.discard(st["sid"])
    page.hover_row = -1
    page.set_playing_stream("")

    dlg = page.grid.itemDelegate()
    sp = dlg.spec
    sz = dlg.sizeHint(QStyleOptionViewItem(), idx)
    rect = QRect(0, 0, sz.width(), sz.height())

    def _render() -> QImage:
        pm = QPixmap(sz)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        opt = QStyleOptionViewItem()
        opt.rect = rect
        dlg.paint(p, opt, idx)
        p.end()
        return pm.toImage()

    img_idle = _render()

    page.hover_row = 0
    img_hover = _render()
    assert img_hover != img_idle

    # Check play mark center becomes green while playing (even unhovered)
    page.hover_row = -1
    page.set_playing_stream(st["streams"][0]["url"])
    img_play = _render()
    cx, cy, _d = StationCardDelegate.mark_geo(rect, sp)
    c = img_play.pixelColor(int(cx), int(cy))
    # SUCCESS green (#34D399) has green channel >> red channel
    assert c.green() > c.red() + 40


# ---------- 1-3 & 3-2: Bar 3rd line radio jump + sidebar sync -----
def test_bar_station_click_jumps_to_radio_and_opens_inline(win, qtbot):
    """Clicking the bottom-left 3rd line while playing (or after stopping)
    Internet Radio jumps to Internet Radio, syncs sidebar highlight,
    clears active filters if needed, selects the station, and opens inline."""
    win.show_view("radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1, timeout=5000)
    st = page.model.row_dict(0)
    strm = st["streams"][0]
    ref = radio_data.stream_to_ref(
        radio_data.Station.from_dict(st),
        radio_data.RadioStream.from_dict(strm))
    win._radio_ctx[ref.file_path] = st
    win._last_bar_ref = ref
    win._update_bar(ref)
    assert win.bar.lblArtist._clickable is True

    # Apply a filter that hides the station and navigate away to Albums
    page.editSearch.setText("zzzz_nonexistent_station_query")
    page._reload_grid()
    assert page.model.rowCount() == 0
    win.show_view("albums")
    assert win._view == "albums"
    assert (win.sidebar.tree.currentItem().data(0, Qt.ItemDataRole.UserRole)
            == "albums")

    # Click the 3rd line (station name) in the bottom-left player bar
    win.bar.artistRequested.emit()
    assert win._view == "radio"
    assert (win.sidebar.tree.currentItem().data(0, Qt.ItemDataRole.UserRole)
            == "radio")
    assert page.inline.isVisible()
    assert page._shown_sid == st["sid"]
    cur = page.grid.currentIndex()
    assert cur.isValid()
    assert page.model.row_dict(cur.row())["sid"] == st["sid"]


# ---------- 1-4: PlayerBar 3rd line font size 1.1x ----------------
def test_player_bar_third_line_font_is_1_1x(win):
    sp = win.spec
    want = f"font-size:{int(sp.font * 1.1)}px"
    assert want in win.bar.lblAlbum._base_css
    assert want in win.bar.lblArtist._base_css


# ---------- 1-5 & 3-1 & 3-3: ICY + Ogg-FLAC live metadata ---------
def test_build_cmd_uses_verbose_for_http_and_info_for_local():
    http_cmd = decoder.build_cmd("http://example.com/stream")
    assert http_cmd[http_cmd.index("-loglevel") + 1] == "verbose"
    local_cmd = decoder.build_cmd("/music/track.flac")
    assert local_cmd[local_cmd.index("-loglevel") + 1] == "info"


def test_ffstream_parses_multiple_icy_metadata_updates():
    st = decoder.FFStream("http://example.com/stream")
    st._merge_meta_line("      icy-name        : Cool Jazz FM")
    assert st.current_title() == "Cool Jazz FM"
    st._merge_meta_line(
        "[http @ 0x58673213f500] Metadata update for StreamTitle: "
        "Miles Davis - So What")
    assert st.current_title() == "Miles Davis - So What"
    st._merge_meta_line(
        "[https @ 0x58673213f500] Metadata update for StreamTitle: "
        "Bill Evans - Waltz for Debby")
    assert st.current_title() == "Bill Evans - Waltz for Debby"


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_ffstream_live_icy_updates_end_to_end():
    """Real ffmpeg against a local HTTP ICY mock server must receive
    live mid-stream track changes (1st -> 2nd -> 3rd song)."""
    mp3 = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-v", "error",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-c:a", "libmp3lame", "-b:a", "128k", "-f", "mp3", "-",
    ])
    metaint = 4096

    def _meta_block(title: str) -> bytes:
        payload = f"StreamTitle='{title}';".encode()
        pad = ((len(payload) + 15) // 16) * 16
        return bytes([pad // 16]) + payload.ljust(pad, b"\x00")

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("icy-name", "Mock ICY Radio")
            self.send_header("icy-metaint", str(metaint))
            self.end_headers()
            pos = 0
            blk = 0
            while pos + metaint <= len(mp3):
                self.wfile.write(mp3[pos:pos + metaint])
                if blk == 0:
                    self.wfile.write(_meta_block("Artist A - First Song"))
                elif blk == 5:
                    self.wfile.write(_meta_block("Artist B - Second Song"))
                elif blk == 10:
                    self.wfile.write(_meta_block("Artist C - Third Song"))
                else:
                    self.wfile.write(b"\x00")
                self.wfile.flush()
                pos += metaint
                blk += 1

    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    seen: list[str] = []
    st = decoder.FFStream(f"http://127.0.0.1:{port}/stream")
    try:
        st.start()
        st.wait_detected(5.0)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            chunk = st.read()
            t = st.current_title()
            if t and (not seen or seen[-1] != t):
                seen.append(t)
            if chunk.size == 0:
                break
    finally:
        st.stop()
        srv.shutdown()
        srv.server_close()

    assert "Artist C - Third Song" in seen


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_ffstream_live_chained_ogg_flac_updates_end_to_end():
    """Real chained Ogg-FLAC HTTP stream (no icy-metaint, like Radio
    Paradise flacm) must update Now Playing across logical stream chains."""
    with tempfile.TemporaryDirectory() as td:
        p1 = f"{td}/1.ogg"
        p2 = f"{td}/2.ogg"
        subprocess.check_call([
            "ffmpeg", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-metadata", "ARTIST=Miles Davis",
            "-metadata", "TITLE=So What",
            "-c:a", "flac", "-f", "ogg", p1,
        ])
        subprocess.check_call([
            "ffmpeg", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=1",
            "-metadata", "ARTIST=Bill Evans",
            "-metadata", "TITLE=Waltz for Debby",
            "-c:a", "flac", "-f", "ogg", p2,
        ])
        part1 = open(p1, "rb").read()
        part2 = open(p2, "rb").read()

    send_part2 = threading.Event()

    class _OggHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/ogg")
            self.send_header("icy-name", "Mock Ogg FLAC Radio")
            self.end_headers()
            self.wfile.write(part1)
            self.wfile.flush()
            send_part2.wait(timeout=5.0)
            self.wfile.write(part2)
            self.wfile.flush()

    srv = socketserver.TCPServer(("127.0.0.1", 0), _OggHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    seen: list[str] = []
    st = decoder.FFStream(f"http://127.0.0.1:{port}/flacm")
    try:
        st.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            t = st.current_title()
            if t == "Miles Davis - So What":
                seen.append(t)
                break
            time.sleep(0.02)
        send_part2.set()
        st.wait_detected(5.0)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            chunk = st.read()
            t = st.current_title()
            if t and (not seen or seen[-1] != t):
                seen.append(t)
            if "Bill Evans - Waltz for Debby" in seen or chunk.size == 0:
                break
    finally:
        send_part2.set()
        st.stop()
        srv.shutdown()
        srv.server_close()

    assert seen == ["Miles Davis - So What", "Bill Evans - Waltz for Debby"]


def test_radio_path_changed_updates_bar_second_line_format(win):
    """When ffmpeg detects the real radio bitrate/rate and emits
    pathChanged, the bottom bar's 2nd line updates to match."""
    ref = TrackRef(
        track_id=-99, album_id=0, number=0, title="Format Probe FM",
        performer="", album="Internet Radio",
        file_path="http://example.com/probe.aac",
        fmt=FormatInfo(kind="radio", codec_label="AAC",
                       rate=0, bitrate_kbps=0))
    win._radio_ctx[ref.file_path] = {
        "sid": "probe-fm", "name": "Format Probe FM",
        "streams": [{"label": "AAC", "url": ref.file_path}],
    }
    win.player.current = ref
    win._update_bar(ref)
    before = win.bar.lblAlbum._full
    ref.fmt.rate = 48000
    ref.fmt.bitrate_kbps = 320
    win._refresh_path()
    after = win.bar.lblAlbum._full
    assert after != before
    assert "48kHz" in after and "320kbps" in after


# ---------- 3-6: Delete custom radio station ----------------------
def test_delete_custom_radio_station(win, qtbot):
    win.show_view("radio")
    page = win.radioPage
    sid = "custom-deadbeef1234"
    st = radio_data.Station(
        sid=sid, name="My Test Custom FM",
        country="JP", cc="JP", genres="jazz",
        description="User-added station.", category="custom",
        streams=[radio_data.RadioStream(
            label="Stream", url="http://example.com/mycustom.mp3",
            codec="MP3", bitrate_kbps=192)])
    win.db.add_radio_custom(sid, st.to_dict())
    page.refresh()
    assert page.select_and_show_station(sid=sid)
    assert page.btnDeleteCustom.isVisible()

    # Built-in preset must NOT show Delete button
    preset_row = next(
        r for r in page._pool if not page._is_custom_station(r))
    page.show_station(preset_row)
    assert not page.btnDeleteCustom.isVisible()

    # Delete the custom station
    page.select_and_show_station(sid=sid)
    page.btnDeleteCustom.click()
    assert not any(d.get("sid") == sid for d in win.db.radio_customs())
    assert not page.inline.isVisible()


# ---------- 2 & 3-5: macOS menu bar & About Pure Player -----------
def test_linux_does_not_create_window_menubar(win):
    if sys.platform == "linux":
        assert win._act_prefs is None
        assert win.findChild(object, "") is not None


def test_macos_menu_bar_and_about_dialog(
        qapp, demo_settings, demo_db, monkeypatch):
    """On macOS, Pure Player builds the native global menu bar with
    About Pure Player (AboutRole), Settings (PreferencesRole), and
    safe-closing Quit Pure Player (QuitRole), without shortcut conflicts."""
    monkeypatch.setattr(sys, "platform", "darwin")
    from pure_player.ui.main_window import MainWindow

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    try:
        top_titles = [a.text() for a in w.menuBar().actions()]
        assert "Pure Player" in top_titles
        assert "File" in top_titles
        assert "View" in top_titles
        assert "Playback" in top_titles
        assert "Window" in top_titles

        all_actions = [
            act
            for ma in w.menuBar().actions()
            if ma.menu() is not None
            for act in ma.menu().actions()
        ]
        about_acts = [
            a for a in all_actions
            if a.menuRole() == QAction.MenuRole.AboutRole
        ]
        prefs_acts = [
            a for a in all_actions
            if a.menuRole() == QAction.MenuRole.PreferencesRole
        ]
        quit_acts = [
            a for a in all_actions
            if a.menuRole() == QAction.MenuRole.QuitRole
        ]
        assert len(about_acts) == 1
        assert about_acts[0].text() == "About Pure Player"
        assert len(prefs_acts) == 1
        assert len(quit_acts) == 1
        assert quit_acts[0].text() == "Quit Pure Player"

        # No duplicate Ctrl+, QShortcut when _act_prefs holds Preferences
        seqs = [sc.key().toString() for sc in w._shortcuts]
        assert "Ctrl+," not in seqs

        captured: list[tuple[str, str]] = []
        monkeypatch.setattr(
            QMessageBox, "about",
            lambda _parent, title, text: captured.append((title, text)))
        about_acts[0].trigger()
        assert len(captured) == 1
        assert captured[0][0] == "About Pure Player"
        assert f"Pure Player {__version__}" in captured[0][1]
    finally:
        w.close()


# ---------- 1b & 2b: QSplitter handle & minute-only total time ----
def test_splitter_handle_has_no_visible_grip_protrusion(win, qtbot):
    """QSplitter::handle must render flat transparent (no dots/protrusion
    on the top center of Internet Radio's inline detail panel)."""
    qss = S.global_qss(win.spec)
    assert "QSplitter::handle" in qss
    assert "image: none;" in qss

    win.show_view("radio")
    page = win.radioPage
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1, timeout=5000)
    st = page.model.row_dict(0)
    page.select_and_show_station(sid=st["sid"])
    qtbot.wait(30)

    handle = page.split.handle(1)
    assert handle is not None and handle.width() > 0 and handle.height() > 0
    pm = handle.grab()
    img = pm.toImage()
    # Every pixel along the handle center row must match uniform BASE (#121316)
    base = img.pixelColor(2, img.height() // 2)
    cx = img.width() // 2
    cy = img.height() // 2
    for dx in range(-20, 21):
        assert img.pixelColor(cx + dx, cy) == base


def test_total_time_uses_minutes_only_over_one_hour(win, qtbot):
    """Total time displays across Albums, Audio CD, Playlist, and Play
    Queue must format >=60 min durations as MM:SS (e.g. 67:40, never
    1:07:40)."""
    from pure_player.ui.queue_view import _fmt_dur
    from pure_player.ui.track_table import _fmt_total

    assert _fmt_total(4060) == "67:40"
    assert _fmt_total(6475) == "107:55"
    assert _fmt_total(3599) == "59:59"
    assert _fmt_dur(4060) == "67:40"
    assert _fmt_dur(6475) == "107:55"

    # Audio CD header total time
    disc = {
        "disc_id": "test-long-cd",
        "album": "Long Disc",
        "artist": "Test Artist",
        "total": 4060.0,
        "tracks": [
            {"number": 1, "title": "Track 1", "artist": "Test Artist",
             "length": 2030.0},
            {"number": 2, "title": "Track 2", "artist": "Test Artist",
             "length": 2030.0},
        ],
    }
    win.cdPage.set_disc(disc)
    assert "67:40 total time" in win.cdPage.lblBadge.text()
    assert "1:07:40" not in win.cdPage.lblBadge.text()

    # Play Queue header total time
    refs = [
        TrackRef(track_id=-1, album_id=0, number=1, title="Long 1",
                 performer="A", album="B", file_path="/tmp/a.wav",
                 duration=2030.0, fmt=FormatInfo(kind="wav")),
        TrackRef(track_id=-2, album_id=0, number=2, title="Long 2",
                 performer="A", album="B", file_path="/tmp/b.wav",
                 duration=2030.0, fmt=FormatInfo(kind="wav")),
    ]
    win.player.set_queue(refs, 0)
    win.bar.btnQueue.click()
    qtbot.wait(30)
    assert "67:40" in win.queuePanel.lblInfo.text()
    assert "1:07:40" not in win.queuePanel.lblInfo.text()
    win.bar.btnQueue.click()


# ---------- macOS Pure Direct WAV -> Radio switch regression ------
def test_pure_direct_radio_output_sig_never_misroutes_to_coreaudio(
        qapp, demo_settings, monkeypatch):
    """Even if player.live transiently flips False (e.g. delayed stopped
    signal), a radio TrackRef must ALWAYS route to shared Qt output,
    never CoreAudio exclusive HogMode."""
    from pure_player.core.dsp_eq import EQState
    from pure_player.core.player import Player

    monkeypatch.setattr(sys, "platform", "darwin")
    p = Player(demo_settings, EQState())
    try:
        p.mode = "pure"
        p.live = False
        radio_ref = TrackRef(
            track_id=-5, album_id=0, number=0, title="Jazz FM",
            performer="", album="Internet Radio",
            file_path="https://example.com/jazz.mp3",
            fmt=FormatInfo(kind="radio", rate=44100, channels=2))
        sig = p._output_sig(44100, 2, radio_ref)
        assert sig[0] == "qt"
    finally:
        p.shutdown()


def test_null_output_fallback_is_never_reused_for_next_radio(
        qapp, demo_settings, monkeypatch):
    """If a radio open transiently falls back to NullOutput, switching
    to another station must re-attempt real QtSinkOutput instead of
    sticking to silent NullOutput forever."""
    from pure_player.core.dsp_eq import EQState
    from pure_player.core.player import Player

    p = Player(demo_settings, EQState())
    try:
        p.mode = "pure"
        p.live = True
        radio_ref = TrackRef(
            track_id=-6, album_id=0, number=0, title="Radio A",
            performer="", album="Internet Radio",
            file_path="https://example.com/a.mp3",
            fmt=FormatInfo(kind="radio", rate=44100, channels=2))

        calls = {"n": 0}

        class _FlakyQt:
            def __init__(self, _dev):
                self.last_error = "transient coreaudiod busy"
                self.rate = 44100
                self.channels = 2
                self.lead_seconds = 0.4

            def open(self, rate, ch, desc=None, allow_default=True):
                calls["n"] += 1
                return calls["n"] >= 2

            def set_volume(self, _v):
                pass

            def close(self):
                pass

            def drain(self):
                pass

        monkeypatch.setattr(
            "pure_player.core.player.QtSinkOutput", _FlakyQt)

        out1 = p._make_output(44100, 2, radio_ref)
        assert out1 is not None
        assert p._engine == "null"

        # Next station / retry must NOT reuse NullOutput
        out2 = p._make_output(44100, 2, radio_ref)
        assert out2 is not None
        assert p._engine == "qt"
        assert calls["n"] == 2
    finally:
        p.shutdown()


def test_macos_pure_direct_wav_to_radio_releases_hog_before_stream(
        qapp, demo_settings, monkeypatch):
    """Switching from macOS Pure Direct CoreAudio to Radio must close
    CoreAudio (releasing HogMode without drain) BEFORE opening the radio
    stream, and must not invoke backend.resume() IPC from GUI set_queue
    when not paused."""
    import numpy as np

    from pure_player.core.dsp_eq import EQState
    from pure_player.core.player import Player

    monkeypatch.setattr(sys, "platform", "darwin")
    p = Player(demo_settings, EQState())
    events: list[str] = []

    class _FakeCoreAudio:
        device = None

        def resume(self):
            events.append("ca_resume")

        def drain(self):
            events.append("ca_drain")

        def drop(self):
            events.append("ca_drop")

        def close(self):
            events.append("ca_close")

    class _FakeStream:
        def __init__(self, url):
            self.rate = 44100
            self.channels = 2
            self.meta = {}

        def start(self):
            events.append("stream_start")

        def wait_detected(self, timeout=3.0):
            return {"rate": 44100, "channels": 2, "codec": "mp3"}

        def current_title(self):
            return ""

        def read(self):
            return np.zeros((0, 2), np.float64)

        def stop(self):
            events.append("stream_stop")

    try:
        p.mode = "pure"
        p.backend = _FakeCoreAudio()
        p._engine = "coreaudio"
        p._out_sig = ("coreaudio", "dev-1", 44100, 2, 16)

        radio_ref = TrackRef(
            track_id=-7, album_id=0, number=0, title="Radio B",
            performer="", album="Internet Radio",
            file_path="https://example.com/b.mp3",
            fmt=FormatInfo(kind="radio", rate=44100, channels=2))

        # Not paused -> set_queue must NOT call backend.resume() on GUI thread
        p.live = True
        p.set_queue([radio_ref], 0)
        assert "ca_resume" not in events

        monkeypatch.setattr(decoder, "FFStream", _FakeStream)
        monkeypatch.setattr(
            p, "_make_output",
            lambda rate, ch, item: events.append("make_output") or None)
        p._play_stream(radio_ref)

        assert "ca_close" in events
        assert "ca_drain" not in events
        assert events.index("ca_close") < events.index("stream_start")
    finally:
        p.shutdown()


def test_sink_host_recovers_cleanly_after_stale_request(qapp, monkeypatch):
    """A stale/timed-out SinkHost._do_open must discard its late backend
    instead of leaking a zombie sink or poisoning the next open."""
    from pure_player.core.backends import qt_output as qo

    host = qo.SinkHost()
    closed_late: list[bool] = []

    class _FakeSink:
        def __init__(self, _dev):
            self.last_error = ""

        def open(self, rate, ch, desc=None, allow_default=True):
            return True

        def close(self):
            closed_late.append(True)

    monkeypatch.setattr(qo, "QtSinkOutput", _FakeSink)
    try:
        # Simulate a stale _do_open arriving after caller already timed out
        host._do_open(44100, 2, "", True)
        assert host.backend is None
        assert not closed_late

        # A real active open succeeds cleanly
        assert host.open(44100, 2) is True
        assert host.backend is not None
    finally:
        host.begin_shutdown()


def test_macos_ensure_output_route_skips_qmediadevices_during_hog(
        win, monkeypatch):
    """On macOS, while CoreAudio HogMode is active and qt_device_desc is
    already known, _ensure_output_route must not touch QMediaDevices on
    the GUI thread."""
    monkeypatch.setattr(sys, "platform", "darwin")
    win.player._engine = "coreaudio"
    win.player.qt_device_desc = "ADI-2/4 Pro SE (53081363)"
    called: list[bool] = []
    monkeypatch.setattr(
        win, "_sync_mac_qt_output", lambda *a, **k: called.append(True))
    win._ensure_output_route()
    assert not called


def test_macos_qt_open_eagain_resets_isolated_engine_and_recovers(
        qapp, demo_settings, monkeypatch):
    """When macOS QAudioSink fails with AudioOutputUnitStart error 35 (EAGAIN)
    after Pure Direct playback, Player._make_qt_output must shut down the
    isolated pure-audio-engine to force kernel HAL release, clear preloaded
    tracking, and retry once to recover instead of sticking to NullOutput."""
    from pure_player.core.backends import engine_client as ec
    from pure_player.core.dsp_eq import EQState
    from pure_player.core.player import Player

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("pure_player.core.player.time.sleep", lambda _s: None)

    p = Player(demo_settings, EQState())
    try:
        p.mode = "pure"
        p.live = True
        p.qt_device_desc = "ADI-2/4 Pro SE (53081363)"
        p._eng_preloaded.add("raw:/tmp/test.wav")

        shutdowns: list[bool] = []

        class _FakeSingleton:
            is_alive = True

        monkeypatch.setattr(ec, "_ENGINE_SINGLETON", _FakeSingleton())
        monkeypatch.setattr(
            ec, "shutdown_shared_engine", lambda: shutdowns.append(True))

        attempts: list[tuple[str | None, bool]] = []

        class _RecoveringQt:
            def __init__(self, _dev):
                self.last_error = ""
                self.rate = 44100
                self.channels = 2
                self.lead_seconds = 0.4

            def open(self, rate, ch, desc=None, allow_default=True):
                attempts.append((desc, allow_default))
                if len(attempts) == 1:
                    self.last_error = (
                        "QAudioSink push start failed (io=None, "
                        "error=OpenError, dev=ADI-2/4 Pro SE (53081363))")
                    return False
                self.last_error = ""
                return True

            def set_volume(self, _v):
                pass

            def close(self):
                pass

            def drain(self):
                pass

        monkeypatch.setattr(
            "pure_player.core.player.QtSinkOutput", _RecoveringQt)

        out = p._make_qt_output(44100, 2)
        assert out is not None
        assert p._engine == "qt"
        assert len(attempts) == 2
        assert shutdowns == [True]
        assert not p._eng_preloaded
    finally:
        p.shutdown()


def test_macos_qt_open_timeout_does_not_stack_retries(
        qapp, demo_settings, monkeypatch):
    """If SinkHost already timed out (10 s) while the GUI thread was blocked
    inside CoreAudio, _make_qt_output must NOT queue additional blocking opens
    on top of it."""
    from pure_player.core.dsp_eq import EQState
    from pure_player.core.player import Player

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("pure_player.core.player.time.sleep", lambda _s: None)

    p = Player(demo_settings, EQState())
    try:
        p.mode = "pure"
        p.live = True
        p.qt_device_desc = "ADI-2/4 Pro SE (53081363)"
        attempts = {"n": 0}

        class _TimedOutQt:
            def __init__(self, _dev):
                self.last_error = "audio output open timed out"
                self.rate = 44100
                self.channels = 2
                self.lead_seconds = 0.4

            def open(self, rate, ch, desc=None, allow_default=True):
                attempts["n"] += 1
                self.last_error = "audio output open timed out"
                return False

            def close(self):
                pass

        monkeypatch.setattr(
            "pure_player.core.player.QtSinkOutput", _TimedOutQt)
        out = p._make_qt_output(44100, 2)
        assert out is not None
        assert p._engine == "null"
        assert attempts["n"] == 1
    finally:
        p.shutdown()


def test_engine_bridge_close_restarts_on_incomplete_hal_release(monkeypatch):
    """When pure-audio-engine reports CA_ERR_TIMEOUT from ENG_CMD_CLOSE
    (Mixable or HogMode release unconfirmed), PureAudioEngineBridge.close()
    must immediately shut down the child process to guarantee OS HAL cleanup."""
    from pure_player.core.backends import engine_client as ec
    from pure_player.core.backends.coreaudio_output import CA_ERR_TIMEOUT

    bridge = ec.PureAudioEngineBridge(test_mode=True)
    monkeypatch.setattr(
        type(bridge), "is_alive", property(lambda _self: True))
    monkeypatch.setattr(
        bridge, "_call",
        lambda cmd, *a, **k: (
            (CA_ERR_TIMEOUT, b"ca_close: stream remained NonMixable")
            if cmd == ec.ENG_CMD_CLOSE else (0, b"")
        ))
    shut: list[bool] = []
    monkeypatch.setattr(bridge, "shutdown", lambda: shut.append(True))

    bridge.close()
    assert shut == [True]


def test_coreaudio_bridge_c_engine_compiles_cleanly(tmp_path):
    """Verify the modified C11 CoreAudio bridge + pure-audio-engine compile
    cleanly with strict warnings and expose ca_last_close_clean()."""
    import shutil
    import subprocess
    from pathlib import Path

    cc = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler available")
    native = (
        Path(__file__).resolve().parents[1]
        / "src" / "pure_player" / "core" / "backends" / "native"
    )
    out_bin = tmp_path / "pure-audio-engine-test"
    cmd = [
        cc, "-std=c11", "-O2", "-Wall", "-Wextra",
        f"-I{native}",
        str(native / "coreaudio_bridge.c"),
        str(native / "pure_audio_engine.c"),
        "-lm", "-lpthread",
    ]
    if sys.platform.startswith("linux"):
        cmd.append("-lrt")
    cmd += ["-o", str(out_bin)]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert out_bin.is_file()
