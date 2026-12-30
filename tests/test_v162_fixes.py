"""v1.6.2 comprehensive regression tests:

1. Fixed-slot play/pause mark in '#' column (no number shift), hover light-gray
   play mark, single-click play & pause/resume toggle across TrackTable,
   PLAY QUEUE (QueueTable), and EQUALIZER CURRENT QUEUE (ConsoleView), plus
   1.2x row height, VCenter alignment, and enlarged PLAY QUEUE font.
2. Same-folder mixed file types (WAV + MP3) separated into distinct albums with
   isolated favorite keys, plus lossy format notation (no '0bit/44.1kHz' or '?').
3. Album inline header: 1.2x format label + 'N tracks / MM:SS total time'.
4. UI polish ('Cover Size', sidebar 1.1x font) & full UI Scale (100/150/200%)
   propagation across all TrackTables, ConsoleView, RadioPage, CDPage, and
   Sidebar's 3rd-level Favorite children.
5. Non-CUE scan TRCK / TPOS priority (incl. M4A trkn/disk & WAV ITRK).
6. M3U8 playlist import external-file probe & tag resolution fix, plus
   playlist playing-row accuracy for track_id=0 and duplicate entries.
7. Ultra Silence Mode Option B: pre-decoded MP3/M4A Direct RAM-to-DAC on macOS
   and suppressed periodic positionChanged across all Pure Direct loops.
"""
from __future__ import annotations

import shutil
import subprocess
import time
import wave

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtTest import QTest

from pure_player.core import cd_drive, decoder, library_db, tagging
from pure_player.core.dsp_eq import EQState
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.player import Player
from pure_player.core.settings import Settings
from pure_player.ui import styles as S
from pure_player.ui.library_view import HOVER_MARK_COLOR, _fmts
from pure_player.ui.main_window import MainWindow


def _write_wav(path: str, seconds: float = 0.4, rate: int = 44100,
               sampwidth: int = 2) -> None:
    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        w.writeframes(b"\x00" * (int(rate * seconds) * 2 * sampwidth))


def _write_mp3(path: str, seconds: float = 0.5, *,
               title: str = "", artist: str = "", album: str = "",
               trck: str = "", tpos: str = "") -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
         "-ar", "44100", "-ac", "2", "-b:a", "192k", path],
        check=True,
    )
    if any((title, artist, album, trck, tpos)):
        from _tag_helpers import write_mp3_id3
        write_mp3_id3(
            path,
            tags={
                "TIT2": title,
                "TPE1": artist,
                "TALB": album,
                "TRCK": trck,
                "TPOS": tpos,
            },
        )


@pytest.fixture()
def win162(qapp, demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1400, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    yield w
    for _sig in ("trackChanged", "stateChanged", "positionChanged",
                 "pathChanged", "errorRaised", "queueChanged",
                 "icyChanged"):
        try:
            getattr(w.player, _sig).disconnect()
        except (RuntimeError, TypeError):
            pass
    try:
        w.player.stop()
    except RuntimeError:
        pass
    w.close()
    qtbot.waitUntil(lambda: not w.isVisible(), timeout=5000)


# ------------------------------------------------------------------
# 1. Mixed file types in same folder + favorites + lossy formatting
# ------------------------------------------------------------------
def test_mixed_wav_and_mp3_in_same_folder_split_into_separate_albums(tmp_path):
    music = tmp_path / "Music"
    alb_dir = music / "Jazz Quartet" / "Midnight Session"
    alb_dir.mkdir(parents=True)
    for i, name in enumerate(("Blue Dawn", "Velvet Mood"), start=1):
        _write_wav(str(alb_dir / f"0{i} {name}.wav"), seconds=0.4)
        _write_mp3(
            str(alb_dir / f"0{i} {name}.mp3"), seconds=0.5,
            title=name, artist="Jazz Quartet", album="Midnight Session",
            trck=f"{i}/2",
        )

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(music))

    albums = [dict(r) for r in db.albums()]
    assert len(albums) == 2

    wav_alb = next(a for a in albums if "16bit/44.1kHz" in a["fmt"])
    mp3_alb = next(a for a in albums if "MP3" in a["fmt"])
    assert "0bit" not in mp3_alb["fmt"]
    assert "44.1kHz" in mp3_alb["fmt"]

    wav_tracks = db.album_tracks(wav_alb["id"])
    mp3_tracks = db.album_tracks(mp3_alb["id"])
    assert [r["kind"] for r in wav_tracks] == ["wav", "wav"]
    assert [r["kind"] for r in mp3_tracks] == ["mp3", "mp3"]
    assert [r["number"] for r in mp3_tracks] == [1, 2]

    # Favorites for the two format groups in the same directory stay isolated
    assert db.toggle_album_favorite(mp3_alb["id"]) is True
    assert db.is_album_favorite(mp3_alb["id"]) is True
    assert db.is_album_favorite(wav_alb["id"]) is False
    assert [r["id"] for r in db.favorite_albums()] == [mp3_alb["id"]]

    # Relocating the music root preserves ONLY the favorited format group
    moved = tmp_path / "Moved" / "Music"
    shutil.copytree(music, moved)
    db.clear_library()
    db.scan(str(moved))
    after = [dict(r) for r in db.albums()]
    assert len(after) == 2
    wav_after = next(a for a in after if "16bit/44.1kHz" in a["fmt"])
    mp3_after = next(a for a in after if "MP3" in a["fmt"])
    assert db.is_album_favorite(mp3_after["id"]) is True
    assert db.is_album_favorite(wav_after["id"]) is False
    db.close()


def test_lossy_format_display_has_no_zero_bit_or_question_mark():
    mp3 = FormatInfo(kind="mp3", rate=44100, bits=0, channels=2,
                     bitrate_kbps=320)
    assert "0bit" not in mp3.in_text()
    assert mp3.in_text() == "MP3 320kbps/44.1kHz Stereo"
    assert mp3.in_text_compact() == "MP3 320k/44.1k"
    assert library_db._fmt_badge(mp3) == "MP3 320kbps/44.1kHz"
    assert _fmts({"kind": "mp3", "bits": 0, "rate": 44100}) == "44.1kHz"

    mp3_vbr = FormatInfo(kind="mp3", rate=48000, bits=0, channels=2,
                         bitrate_kbps=0)
    assert mp3_vbr.in_text() == "MP3 48kHz Stereo"
    assert mp3_vbr.in_text_compact() == "MP3 48k"
    assert library_db._fmt_badge(mp3_vbr) == "MP3 / 48kHz"


# ------------------------------------------------------------------
# 2. Non-CUE TRCK & TPOS priority + M4A trkn/disk parsing
# ------------------------------------------------------------------
def test_non_cue_scan_prefers_trck_and_tpos_over_filename(tmp_path):
    music = tmp_path / "Music"
    alb_dir = music / "Trio" / "Double Disc"
    alb_dir.mkdir(parents=True)
    # Filenames have NO leading numbers and sort alphabetically in reverse
    _write_mp3(str(alb_dir / "zebra.mp3"), title="Disc1 Track1",
               artist="Trio", album="Double Disc", trck="01/2", tpos="1/2")
    _write_mp3(str(alb_dir / "alpha.mp3"), title="Disc1 Track2",
               artist="Trio", album="Double Disc", trck="2/2", tpos="1/2")
    _write_mp3(str(alb_dir / "middle.mp3"), title="Disc2 Track1",
               artist="Trio", album="Double Disc", trck="1/2", tpos="2/2")
    _write_mp3(str(alb_dir / "beta.mp3"), title="Disc2 Track2",
               artist="Trio", album="Double Disc", trck="2/2", tpos="2/2")

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    db.scan(str(music))
    albums = db.albums()
    assert len(albums) == 1
    tracks = db.album_tracks(albums[0]["id"])
    assert [t["title"] for t in tracks] == [
        "Disc1 Track1", "Disc1 Track2", "Disc2 Track1", "Disc2 Track2"
    ]
    assert [(t["disc"], t["number"]) for t in tracks] == [
        (1, 1), (1, 2), (2, 1), (2, 2)
    ]
    db.close()


def test_tagging_first_text_extracts_mp4_trkn_and_disk_tuples():
    assert tagging._first_text([(3, 12)]) == "3/12"
    assert tagging._first_text([(2, 0)]) == "2"
    assert tagging._first_text([(0, 10)]) == ""
    assert tagging._first_text(b"\x01\x02") == ""


# ------------------------------------------------------------------
# 3. M3U8 import external-file probe & tag resolution fix
# ------------------------------------------------------------------
def test_m3u8_import_external_files_probes_format_and_reads_tags(tmp_path):
    ext_dir = tmp_path / "ExternalDir"
    ext_dir.mkdir()
    wav_p = str(ext_dir / "05 Sunset.wav")
    mp3_p = str(ext_dir / "unnumbered_cut.mp3")
    _write_wav(wav_p, seconds=0.6, rate=48000, sampwidth=3)
    _write_mp3(mp3_p, seconds=0.7, title="Tagged MP3 Title",
               artist="Tagged Artist", album="Tagged Album", trck="7/10")

    m3u = tmp_path / "ext.m3u8"
    m3u.write_text(
        "#EXTM3U\n"
        "#EXTINF:1,Fallback Art - Fallback Wav\n"
        f"{wav_p}\n"
        "#EXTINF:1,Fallback Art - Fallback Mp3\n"
        f"{mp3_p}\n",
        encoding="utf-8",
    )

    db = library_db.LibraryDB(str(tmp_path / "library.db"))
    pid, imported, skipped = db.import_playlist_m3u8(str(m3u))
    assert imported == 2 and skipped == 0
    items = db.playlist_items(pid)
    assert len(items) == 2

    w_it, m_it = items
    assert w_it["rate"] == 48000
    assert w_it["bits"] == 24
    assert w_it["channels"] == 2
    assert w_it["duration"] > 0.4
    assert w_it["number"] == 5

    assert m_it["rate"] == 44100
    assert m_it["channels"] == 2
    assert m_it["duration"] > 0.4
    assert m_it["title"] == "Tagged MP3 Title"
    assert m_it["performer"] == "Tagged Artist"
    assert m_it["album"] == "Tagged Album"
    assert m_it["number"] == 7
    db.close()


# ------------------------------------------------------------------
# 4. Track list marks, hover, click play/pause toggle, 1.2x height,
#    PLAY QUEUE enlarged font, EQUALIZER CURRENT QUEUE, inline header
# ------------------------------------------------------------------
def test_track_list_fixed_mark_hover_click_and_bottom_pause_sync(
    win162, qtbot, tmp_path
):
    win = win162
    win.show_view("albums")
    page = win.pageAlbums
    qtbot.waitUntil(lambda: page.model.rowCount() >= 1, timeout=4000)

    # Cover Size capitalization
    assert page.coverCap.text() == "Cover Size"

    # Open inline album panel for an album with >= 2 tracks
    alb = None
    for idx_i in range(page.model.rowCount()):
        cand = page.model.data(
            page.model.index(idx_i, 0), Qt.ItemDataRole.UserRole + 1)
        if cand and int(cand.get("ntracks") or 0) >= 2:
            alb = cand
            break
    assert alb is not None
    page.show_album(alb)
    qtbot.waitUntil(lambda: page.inline.isVisible(), timeout=4000)
    sub_txt = page.inlineSub.text()
    assert alb["fmt"] in sub_txt
    assert "tracks / " in sub_txt or "track / " in sub_txt
    assert "total time" in sub_txt
    assert f"font-size: {max(12, int(round(win.spec.font_sm * 1.2)))}px;" in (
        page.inlineSub.styleSheet()
    )

    tbl = page.tracks
    assert tbl.rowCount() >= 2
    qtbot.waitUntil(
        lambda: tbl.viewport().height() > 40
        and tbl.visualItemRect(tbl.item(1, 0)).height() > 10,
        timeout=4000,
    )

    # 1.2x row height check
    tf = QFont()
    tf.setPixelSize(tbl._text_px)
    old_h = QFontMetrics(tf).height() + 8
    assert tbl.verticalHeader().defaultSectionSize() == int(round(old_h * 1.2))
    assert tbl.item(0, 1).textAlignment() & Qt.AlignmentFlag.AlignVCenter

    # Hover row 1 -> light-gray play mark while number stays "02"
    r1_rect = tbl.visualItemRect(tbl.item(1, 0))
    QTest.mouseMove(tbl.viewport(), r1_rect.center())
    qtbot.waitUntil(lambda: tbl._hover_row == 1, timeout=3000)
    assert tbl.row_mark_state(1) == ("hover", HOVER_MARK_COLOR)
    assert tbl.item(1, 0).text() == "02"

    # Single-click '#' cell on row 1 -> starts playing row 1
    QTest.mouseClick(tbl.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, r1_rect.center())
    qtbot.waitUntil(
        lambda: tbl.row_mark_state(1) == ("playing", S.SUCCESS), timeout=6000)
    assert tbl.item(1, 0).text() == "02"  # number NEVER shifts / mutates

    # Open PLAY QUEUE drawer and verify enlarged font, 1.2x height, sync
    win.bar.btnQueue.click()
    qtbot.waitUntil(lambda: win.queuePanel.isVisible(), timeout=4000)
    qtable = win.queuePanel.table
    assert qtable._text_px == win.spec.font + 2
    assert qtable.verticalHeader().defaultSectionSize() == int(round(old_h * 1.2))
    qtbot.waitUntil(
        lambda: qtable._playing_row == 1
        and qtable.row_mark_state(1) == ("playing", S.SUCCESS),
        timeout=4000,
    )
    assert qtable.item(1, 0).text() == "2"

    # Click active row's '#' cell on TrackTable -> pauses across ALL views
    QTest.mouseClick(tbl.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, r1_rect.center())
    qtbot.waitUntil(
        lambda: tbl.row_mark_state(1) == ("paused", S.SUCCESS)
        and qtable.row_mark_state(1) == ("paused", S.SUCCESS)
        and win.console.queueList.itemDelegate().mark_state_for(1)
        == ("paused", S.SUCCESS),
        timeout=4000,
    )
    assert tbl.item(1, 0).text() == "02"
    assert qtable.item(1, 0).text() == "2"

    # Bottom Play/Pause button resumes -> all lists switch back to playing mark
    win.bar.btnPlay.click()
    qtbot.waitUntil(
        lambda: tbl.row_mark_state(1) == ("playing", S.SUCCESS)
        and qtable.row_mark_state(1) == ("playing", S.SUCCESS)
        and win.console.queueList.itemDelegate().mark_state_for(1)
        == ("playing", S.SUCCESS),
        timeout=4000,
    )

    # Click '#' cell on row 0 in PLAY QUEUE -> switches playback to row 0
    q0_rect = qtable.visualItemRect(qtable.item(0, 0))
    QTest.mouseClick(qtable.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, q0_rect.center())
    qtbot.waitUntil(
        lambda: qtable._playing_row == 0
        and qtable.row_mark_state(0) == ("playing", S.SUCCESS)
        and tbl.row_mark_state(0) == ("playing", S.SUCCESS),
        timeout=6000,
    )

    # EQUALIZER CURRENT QUEUE: hover + left-zone click toggles pause & plays
    win.bar.btnQueue.click()
    win.show_view("eq")
    qtbot.wait(80)
    ql = win.console.queueList
    qd = ql.itemDelegate()
    it0_rect = ql.visualItemRect(ql.item(0))
    QTest.mouseClick(ql.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier,
                     QPoint(12, it0_rect.center().y()))
    qtbot.waitUntil(
        lambda: qd.mark_state_for(0) == ("paused", S.SUCCESS)
        and tbl.row_mark_state(0) == ("paused", S.SUCCESS),
        timeout=4000,
    )
    from PySide6.QtCore import QEvent, QPointF
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    it1_rect = ql.visualItemRect(ql.item(1))
    mv_pt = QPointF(12.0, float(it1_rect.center().y()))
    ev_mv = QMouseEvent(
        QEvent.Type.MouseMove, mv_pt,
        QPointF(ql.viewport().mapToGlobal(mv_pt.toPoint())),
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QApplication.sendEvent(ql.viewport(), ev_mv)
    qtbot.waitUntil(lambda: qd.hover_row == 1, timeout=3000)
    assert qd.mark_state_for(1) == ("hover", HOVER_MARK_COLOR)
    QTest.mouseClick(ql.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier,
                     QPoint(12, it1_rect.center().y()))
    qtbot.waitUntil(
        lambda: qd.playing == 1
        and qd.mark_state_for(1) == ("playing", S.SUCCESS),
        timeout=6000,
    )
    win.player.stop()


def test_playlist_playing_row_accuracy_for_unregistered_and_duplicates(
    win162, qtbot, tmp_path
):
    win = win162
    p = str(tmp_path / "ext_dup.wav")
    _write_wav(p, seconds=2.0)
    ref = TrackRef(
        track_id=0, album_id=0, number=1, title="External Dup",
        performer="Ext Artist", album="Ext Album", file_path=p,
        duration=2.0,
        fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2,
                       duration=2.0),
    )
    pid = win.db.create_playlist("DupTest")
    win.db.add_items(pid, [ref.ref_json(), ref.ref_json()])
    win._open_playlist(pid)
    pt = win.pagePlaylist.tracks
    qtbot.waitUntil(lambda: pt.rowCount() == 2, timeout=4000)

    # Start playing row 1 (second copy of track_id=0 item)
    r1_rect = pt.visualItemRect(pt.item(1, 0))
    QTest.mouseClick(pt.viewport(), Qt.MouseButton.LeftButton,
                     Qt.KeyboardModifier.NoModifier, r1_rect.center())
    qtbot.waitUntil(
        lambda: pt.row_mark_state(1) == ("playing", S.SUCCESS), timeout=6000)
    # ONLY row 1 is highlighted, NOT row 0!
    assert pt.row_mark_state(0)[0] == ""
    win.player.stop()


# ------------------------------------------------------------------
# 5. Fixed 100% display spec + Bold Text propagation & sidebar 1.1x font
# ------------------------------------------------------------------
def test_ui_scale_propagates_to_all_tables_console_radio_cd_and_fav_icons(
    win162, qtbot
):
    win = win162
    win.apply_display_style(bold_ui=False)
    qtbot.wait(50)
    sp100 = S.SPECS["100"]
    qss100 = S.global_qss(sp100)
    assert "QTreeWidget#navTree, QListWidget#playlistList" in qss100
    assert f"font-size: {int(round(13 * 1.1))}px;" in qss100

    # Legacy apply_scale("200") stays safely clamped at 100%
    win.apply_scale("200")
    qtbot.wait(50)
    assert win.spec.mode == "100"
    for tbl in win._track_tables():
        assert tbl.font_px == sp100.font
        assert tbl._text_px == sp100.font + 2
    assert win.radioPage.spec.font == sp100.font
    assert win.cdPage.spec.font == sp100.font
    want_px = max(18, int(sp100.font * 1.45))
    for key in ("fav", "fav_albums", "fav_radio"):
        item = win.sidebar._nav_widgets[key]
        avail = item.icon(0).availableSizes()
        assert avail and avail[0].width() == want_px

    # Bold Text mode propagates to all tables, console, radio, and CD
    win.apply_display_style(bold_ui=True)
    qtbot.wait(50)
    for tbl in win._track_tables():
        assert tbl._bold is True
    assert win.radioPage.spec.bold_ui is True
    assert win.cdPage.spec.bold_ui is True
    assert "font-weight: 800;" in win.console.lblEqBlock.styleSheet()

    win.apply_display_style(bold_ui=False)


# ------------------------------------------------------------------
# 6. Ultra Silence Option B (MP3 pre-decode Direct RAM + all loops)
# ------------------------------------------------------------------
def test_decoder_decode_to_raw_int_handles_mp3_as_24bit(tmp_path):
    mp3_p = str(tmp_path / "tone.mp3")
    _write_mp3(mp3_p, seconds=0.5)
    fmt = decoder.ffprobe(mp3_p)
    assert fmt.kind == "mp3"
    assert fmt.bits == 0
    # decode_lossless_int still rejects lossy MP3
    assert decoder.decode_lossless_int(mp3_p, fmt) is None
    # decode_to_raw_int decodes MP3 to 24-bit integer RawPcm
    raw = decoder.decode_to_raw_int(mp3_p, fmt)
    assert raw is not None
    assert raw.bits == 24
    assert raw.src_format == "S24_3LE"
    assert raw.rate == 44100
    assert raw.channels == 2
    assert raw.frames > 15000


def test_ultra_silence_suppresses_seek_updates_for_mp3_in_fallback_and_samples(
    tmp_path, qapp
):
    """Ultra Silence ON + Pure Direct suppresses periodic positionChanged
    even when playback runs through _play_decoded (MP3 streaming) or
    _play_samples (Linux ALSA / fallback)."""
    mp3_p = str(tmp_path / "long_tone.mp3")
    _write_mp3(mp3_p, seconds=1.2)
    fmt = decoder.ffprobe(mp3_p)
    ref = TrackRef(
        track_id=1, title="Tone", performer="Test", album="Alb",
        file_path=mp3_p, duration=fmt.duration, fmt=fmt,
    )

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("ultra_silence_mode", True)
    pl = Player(st, EQState())
    # Force NullOutput via _make_output so no audio hardware is required
    from pure_player.core.backends.null_output import NullOutput

    def _null_out(rate, ch, item, **kw):
        nb = NullOutput()
        nb.open(rate, ch)
        pl.backend = nb
        return nb

    pl._make_output = _null_out
    events: list[tuple[float, float]] = []
    pl.positionChanged.connect(lambda p, d: events.append((p, d)))
    try:
        pl.set_queue([ref], 0)
        pl.play()
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and (
            pl.is_running() or not events
        ):
            qapp.processEvents()
            time.sleep(0.03)
        qapp.processEvents()
        # Only initial emit + final emit + stop-reset emit (no periodic spam)
        mid_emits = [p for p, d in events if 0.05 < p < (fmt.duration - 0.05)]
        assert mid_emits == [], f"unexpected mid-track position emits: {events}"
    finally:
        pl.shutdown()


def test_macos_pure_direct_mp3_uses_direct_ram_path_with_ultra_silence(
    tmp_path, monkeypatch, qapp
):
    """Option B: On macOS Pure Direct, MP3 is pre-decoded via
    decode_to_raw_int and played through _run_direct_ram_loop (zero live
    ffmpeg process and zero periodic seek-bar wakeups in Ultra Silence)."""
    mp3_p = str(tmp_path / "mac_direct.mp3")
    _write_mp3(mp3_p, seconds=0.6)
    fmt = decoder.ffprobe(mp3_p)
    ref = TrackRef(
        track_id=1, title="Mac MP3", performer="Test", album="Alb",
        file_path=mp3_p, duration=fmt.duration, fmt=fmt,
    )

    class _FakeDirectOut:
        bit_perfect = True
        integer_mode = True
        out_bits = 24
        out_format = "S32LE"
        out_bytes_per_frame = 8
        iokit_sleep_asserted = True

        def __init__(self):
            self.loaded_raw = False
            self.started = False
            self.stopped = False
            self._t0 = 0.0
            self._dur = 0.35

        def supports_direct(self):
            return True

        def supports_direct_wav_file(self):
            return False

        def direct_load_raw_pcm(self, data, src_fmt, start_frame=0):
            assert src_fmt == "S24_3LE"
            assert len(data) > 0
            self.loaded_raw = True
            return True

        def start_io(self):
            self.started = True
            self._t0 = time.monotonic()
            return True

        def ext_status(self):
            elapsed = time.monotonic() - self._t0
            done = elapsed >= self._dur
            pos_f = int(min(elapsed, self._dur) * 44100)

            class _St:
                direct_transitions = 0
                direct_finished = done
                direct_pos = pos_f * 8

            return _St()

        def direct_stop(self):
            self.stopped = True

        def drain(self):
            pass

        def close(self):
            pass

        def path_parts(self):
            return ("Direct (Hog/Int)", "FakeDAC")

    fake_out = _FakeDirectOut()
    monkeypatch.setattr("pure_player.core.player.is_macos", lambda: True)

    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("ultra_silence_mode", True)
    st.set("preload_policy", "track_only")
    pl = Player(st, EQState())
    pl._make_output = lambda rate, ch, item, **kw: fake_out

    events: list[tuple[float, float]] = []
    pl.positionChanged.connect(lambda p, d: events.append((p, d)))

    # Ensure _play_decoded (live ffmpeg streaming) is NEVER entered
    def _forbid_decoded(_item):
        raise AssertionError("MP3 should have taken Direct RAM path on macOS")

    pl._play_decoded = _forbid_decoded
    try:
        pl.set_queue([ref], 0)
        pl.play()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and pl.is_running():
            qapp.processEvents()
            time.sleep(0.03)
        qapp.processEvents()
        assert fake_out.loaded_raw is True
        assert fake_out.started is True
        mid_emits = [p for p, d in events if d > 0 and 0.05 < p < (d - 0.05)]
        assert mid_emits == []
    finally:
        pl.shutdown()
