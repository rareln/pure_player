"""Round 51 Audio CD — GUI end-to-end (offscreen).

Side-bar Audio CD entry → full page (header segments inactive), the
6-column table, Play All through the real cdda→RAM pipeline (stub
drive), cache-column green ● RAM, share server on an ephemeral port,
+ Add Remote via the ask_text path, and the eject button.
"""
from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import Qt  # noqa: E402

from pure_player.core import cd_drive  # noqa: E402
from pure_player.ui import inputs  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402

DISCID = "a29WPK8I8MqkEfKDISR8siYRkbc-"


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    # deterministic: the autostart probe + 5 s ticker must not touch
    # the real /dev/sr0 drive of the test machine
    probed = []

    def detect_stub():
        probed.append(True)
        return []

    monkeypatch.setattr(cd_drive, "detect_drives", detect_stub)
    monkeypatch.setattr(cd_drive, "quick_probe",
                        lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1400, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning",
                                       False), timeout=20000)
    w._cd_timer.stop()
    w._cd_cache_timer.stop()
    # batch-1 fix: no fixed 2.1 s sleep — drain the 1.8 s autostart
    # probe deterministically (detect_drives called, worker idle).
    deadline = time.monotonic() + 8.0
    while not probed and time.monotonic() < deadline:
        qtbot.wait(50)
    while getattr(w, "_cd_worker_busy", False) and (
            time.monotonic() < deadline):
        qtbot.wait(20)
    assert probed, "CD autostart probe never ran"
    yield w
    # batch-1 teardown safety (same rationale as test_e2e_ui):
    # unhook UI signals, stop the player + drain queued signals
    # while widgets are alive.
    for _sig in ("trackChanged", "stateChanged",
                 "positionChanged", "pathChanged", "errorRaised",
                 "queueChanged", "icyChanged"):
        try:
            getattr(w.player, _sig).disconnect()
        except (RuntimeError, TypeError, AttributeError):
            pass
    try:
        w.player.stop()
        d2 = time.monotonic() + 15.0
        while w.player.is_running() and time.monotonic() < d2:
            qtbot.wait(20)
    except RuntimeError:
        pass
    qtbot.wait(60)


def _fake_disc(n=3):
    return {"discid": DISCID, "cddb": "BF0E160E",
            "device": "/dev/fake", "model": "FAKE",
            "album": "Live On Disc", "artist": "Test Band",
            "total": 15.0, "meta_source": "cddb",
            "cover_path": "",
            "tracks": [{"number": i + 1, "length": 4.0,
                        "title": f"CD Song {i + 1}"}
                       for i in range(n)]}


def _nav(w, key):
    tree = w.sidebar.tree
    for i in range(tree.topLevelItemCount()):
        top = tree.topLevelItem(i)
        for j in range(top.childCount()):
            c = top.child(j)
            if c.data(0, Qt.ItemDataRole.UserRole) == key:
                tree.setCurrentItem(c)
                return True
    return False


def test_round51_nav_and_empty_page(win, qtbot):
    assert _nav(win, "cd")
    qtbot.waitUntil(
        lambda: win.stack.currentIndex() == 5, timeout=3000)
    # header segments all inactive on a SOURCES page (round 39 rule)
    assert all(not b.isChecked() for b in win.header.view_btns)
    # no disc → guidance + empty 6-column table
    page = win.cdPage
    assert page._empty.isVisible()
    cols = [page.tracks.horizontalHeaderItem(i).text()
            for i in range(page.tracks.columnCount())]
    assert cols == ["# ", "Title", "Artist", "Time", "Format",
                    "Cache"]
    assert page.tracks.rowCount() == 0


def test_round51_disc_table_play_and_cache(win, qtbot,
                                           monkeypatch,
                                           fake_cd_reader):
    disc = _fake_disc()

    from pure_player.core import cd_drive as _cd
    monkeypatch.setattr(_cd, "detect_drives",
                        lambda: [("/dev/fake", "FAKE")])
    win._cd_loaded(disc, "")
    page = win.cdPage
    assert page.lblAlbum.text() == "Live On Disc"
    # round 51 fix: a loaded disc selects its drive row in the combo
    # (a bare "" selection made the loaded disc look like "no drive")
    assert page.drive.currentData() == "/dev/fake"
    assert "CDDA" in page.lblBadge.text()
    assert page.tracks.rowCount() == 3
    assert not page._empty.isVisible()
    fmt = page.tracks.item(
        0, 4).text()
    assert "16bit/44.1kHz" in fmt
    # sidebar badge reflects the disc (round 51)
    tree = win.sidebar.tree
    assert any(
        tree.topLevelItem(i).child(j).text(0) == "Live On Disc"
        for i in range(tree.topLevelItemCount())
        for j in range(tree.topLevelItem(i).childCount()))
    # the whole-list queue model: Play All starts track 1
    # batch7: the button carries the ▶ glyph label (user request)
    assert "\u25b6 Play All" in page.btnPlay.text()
    page.btnPlay.click()
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and getattr(win.player.current.fmt, "kind", "")
        == "cdda", timeout=15000)
    assert len(win.player.queue) == 3
    # green playing row on the table (track id match)
    qtbot.waitUntil(
        lambda: page.tracks._playing_id
        == win.player.current.track_id, timeout=5000)
    # RAM state column: the started track shows ● RAM
    qtbot.waitUntil(
        lambda: win.player.is_cached(
            win.player.current.file_path), timeout=15000)
    page.update_cache(win.player)
    assert "● RAM" in page.tracks.item(0, 5).text()
    assert "RAM preload:" in page.lblCache.text()
    win.player.stop()
    qtbot.waitUntil(lambda: win.player.current is None,
                    timeout=5000)


def test_round51_remote_add_share_eject(win, qtbot,
                                        monkeypatch):
    page = win.cdPage
    # DNS/HTTP to a fake host must not block the test worker for
    # its full timeout — stub it to fail fast (local 127.0.0.1
    # traffic still runs for real below).
    import requests as rq

    from pure_player.core import cd_network
    real_get = rq.get

    def fast_get(url, **kw):
        if "host.example" in url:
            raise rq.exceptions.ConnectionError("stubbed dns")
        return real_get(url, **kw)

    monkeypatch.setattr(cd_network.requests, "get", fast_get)

    # + Add Remote … (ask_text stub) → settings + combo entry
    monkeypatch.setattr(inputs, "ask_text",
                        lambda *a, **k: ("host.example:8765",
                                         True))
    page.btnAdd.click()
    remotes = win.settings.get("cd_remotes") or []
    assert "http://host.example:8765" in remotes
    combos = [page.drive.itemData(i)
              for i in range(page.drive.count())]
    assert "http://host.example:8765" in combos
    # the failed status probe converges (busy flag clears)
    qtbot.waitUntil(lambda: not win._cd_worker_busy,
                    timeout=5000)

    # Share Drive on Network → real HTTP server on an ephemeral port
    win.settings.set("cd_port", 0)
    page.share.setChecked(True)
    qtbot.waitUntil(lambda: win.cd_server is not None,
                    timeout=3000)
    port = win.cd_server.port
    assert port > 0
    from pure_player.core.cd_network import RemoteCDClient
    js = RemoteCDClient(f"http://127.0.0.1:{port}").get_status()
    assert js["ok"] is False and js["has_disc"] is False
    assert win.settings.get("cd_share") is True

    # Eject button reaches the manager (local path; no disc here)
    called = []
    monkeypatch.setattr(win.cdman, "eject_local",
                        lambda: called.append(1) or False)
    win._cd_loaded(_fake_disc(1), "")
    win.settings.set("cd_last", "/dev/fake")
    page.btnEject.click()
    # the actual eject runs on the worker thread (UI never blocks)
    qtbot.waitUntil(lambda: bool(called), timeout=3000)
    assert called == [1]

    page.share.setChecked(False)
    qtbot.waitUntil(lambda: win.cd_server is None, timeout=3000)


def test_round51_scale_other_views_unaffected(win, qtbot):
    # 100% scaling flows through without breaking other pages
    w = win
    w.apply_scale("100")
    w.show_view("albums")
    qtbot.waitUntil(
        lambda: w.stack.currentIndex() == 0, timeout=3000)
    assert w.pageAlbums.grid.model().rowCount() > 0
    w.show_view("cd")
    assert w.stack.currentIndex() == 5


def test_round52_search_metadata_flow(win, qtbot, monkeypatch,
                                      fake_cd_reader):
    """Search Metadata… → MusicBrainz candidates (stubbed) → select
    + Apply: header card, track table, sidebar label AND the live
    queue / playing title all update immediately (round 52)."""
    from pure_player.core import cd_drive as _cd
    monkeypatch.setattr(_cd, "detect_drives",
                        lambda: [("/dev/fake", "FAKE")])
    assert _nav(win, "cd")
    # batch5: page-open now auto-probes once; silence the monitor
    # so it cannot race the manually seeded disc (the real
    # detection chain is covered by test_round55_cd_detect_*)
    monkeypatch.setattr(win, "_cd_tick", lambda: None)
    monkeypatch.setattr(win, "_cd_poll_slot", lambda r, e: None)
    disc = _fake_disc()
    win.cdman.set_disc(disc)
    win._cd_loaded(disc, "")
    page = win.cdPage

    # play FIRST: applying metadata must reflow the live queue
    page.btnPlay.click()
    qtbot.waitUntil(lambda: win.player.current is not None,
                    timeout=15000)
    assert win.player.current.title == "CD Song 1"

    rows = [{"mbid": "m-rel-7", "album": "Hand Picked Live",
             "artist": "Picked Artist", "year": "1998",
             "tracks": 3}]
    monkeypatch.setattr(win.cdman, "search_releases",
                        lambda a, b: rows)

    def apply_fake(d, mbid):
        assert mbid == "m-rel-7"
        d["album"] = "Hand Picked Live"
        d["artist"] = "Picked Artist"
        for i, t in enumerate(d["tracks"]):
            t["title"] = f"HP Track {i + 1}"
            t["performer"] = "Picked Artist"
        return d

    monkeypatch.setattr(win.cdman, "apply_release", apply_fake)

    page.btnSearch.click()
    dlg = page.search_dialog()
    assert dlg.isVisible()
    # fields seeded with what the disc currently claims
    assert dlg.edAlbum.text() == "Live On Disc"
    assert dlg.edArtist.text() == "Test Band"
    dlg.edAlbum.setText("Hand Picked")
    dlg.btnGo.click()
    qtbot.waitUntil(lambda: dlg.table.rowCount() == 1,
                    timeout=5000)
    assert dlg.table.item(0, 0).text() == "Hand Picked Live"
    assert dlg.table.item(0, 2).text() == "1998"
    dlg.table.selectRow(0)
    assert dlg.btnApply.isEnabled()
    dlg.btnApply.click()

    qtbot.waitUntil(
        lambda: page.lblAlbum.text() == "Hand Picked Live",
        timeout=5000)
    assert page.tracks.item(0, 1).text() == "HP Track 1"
    assert page.tracks.item(0, 2).text() == "Picked Artist"
    # the PLAYING title reflows without restarting playback
    qtbot.waitUntil(
        lambda: win.player.current.title == "HP Track 1",
        timeout=5000)
    tree = win.sidebar.tree
    assert any(
        tree.topLevelItem(i).child(j).text(0)
        == "Hand Picked Live"
        for i in range(tree.topLevelItemCount())
        for j in range(tree.topLevelItem(i).childCount()))
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=5000)


def test_round53_search_dialog_selection_amber_round53(win, qtbot,
                                                       monkeypatch):
    """Round 53: the Search Metadata candidate table must use the
    studio dark theme for its selection row — dark amber band
    #2E281E + #D4A359 bold text, never the OS blue — and (offscreen
    windows are never "active") the same colors prove the :!active
    case.  Feature/search logic itself is unchanged."""
    from pure_player.core import cd_drive as _cd
    monkeypatch.setattr(_cd, "detect_drives",
                        lambda: [("/dev/fake", "FAKE")])
    assert _nav(win, "cd")
    # batch5: page-open now auto-probes once; silence the monitor
    # so it cannot race the manually seeded disc (the real
    # detection chain is covered by test_round55_cd_detect_*)
    monkeypatch.setattr(win, "_cd_tick", lambda: None)
    monkeypatch.setattr(win, "_cd_poll_slot", lambda r, e: None)
    disc = _fake_disc()
    win.cdman.set_disc(disc)
    win._cd_loaded(disc, "")
    page = win.cdPage
    rows = [{"mbid": f"m{i}", "album": f"Album {i}",
             "artist": f"Band {i}", "year": "1998",
             "tracks": 3} for i in range(4)]
    monkeypatch.setattr(win.cdman, "search_releases",
                        lambda a, b: rows)
    page.btnSearch.click()
    dlg = page.search_dialog()
    dlg.edAlbum.setText("Album")
    dlg.btnGo.click()
    qtbot.waitUntil(lambda: dlg.table.rowCount() == 4,
                    timeout=5000)
    dlg.table.setCurrentCell(2, 0)
    dlg.table.selectRow(2)

    def blue(r, g, b):
        # OS-highlight blue (#308cc6: b-r=150, g-r=92, low r) —
        # NOT the subpixel-AA fringes of light text (those have a
        # high red channel too, measured (133,193,238))
        return (b > 140 and b - r > 60 and g - r > 25
                and r < 120)

    def amber(r, g, b):
        return r > 140 and 90 < g < 200 and b < 140 and r > g > b

    def selbg(r, g, b):
        return (abs(r - 0x2E) < 20 and abs(g - 0x28) < 20
                and abs(b - 0x1E) < 20)

    vp = dlg.table.viewport()
    g = vp.grab().toImage()
    y0 = dlg.table.rowViewportPosition(2)
    y1 = dlg.table.rowViewportPosition(3)
    assert y1 > y0
    bp = ap = sp = 0
    for yy in range(max(0, y0), min(g.height(), y1)):
        for xx in range(0, g.width()):
            c = g.pixel(xx, yy)
            r, gg, bb = (c >> 16) & 255, (c >> 8) & 255, c & 255
            if blue(r, gg, bb):
                bp += 1
            if yy >= y0 + 2:
                if amber(r, gg, bb):
                    ap += 1
                if selbg(r, gg, bb):
                    sp += 1
    # No OS-blue FILL anywhere: a palette selection band would be
    # ~10k+ solid pixels; subpixel-AA fringes of light text add a
    # few hundred blue-tinted edge pixels (measured ~400 max) —
    # those are not a theme violation.
    assert bp < 600, f"OS-blue filled pixels: {bp}"
    # selected band: dark-amber background + amber bold text
    assert sp > 300, f"selbg pixels: {sp}"
    assert ap > 40, f"amber text pixels: {ap}"
    # an unselected row keeps plain theme colors (still no blue)
    z0 = dlg.table.rowViewportPosition(0)
    z1 = dlg.table.rowViewportPosition(1)
    zblue = 0
    for yy in range(max(0, z0), min(g.height(), z1)):
        for xx in range(0, g.width()):
            c = g.pixel(xx, yy)
            if blue((c >> 16) & 255, (c >> 8) & 255, c & 255):
                zblue += 1
    assert zblue < 150, f"blue in unselected row: {zblue}"
    # Apply stays enabled on the amber row (function intact)
    assert dlg.btnApply.isEnabled()
    assert dlg.selected_mbid() == "m2"
    page.search_dialog().hide()


def test_round_batch4_search_clears_previous_candidates(
        win, qtbot, monkeypatch):
    """batch4: starting a new Search Metadata query must CLEAR the
    previous candidate table (and disable Apply) immediately — the
    old rows stayed visible+selectable while the new query ran, so
    Apply could silently commit the PREVIOUS search's release."""
    import time

    from pure_player.core import cd_drive as _cd
    monkeypatch.setattr(_cd, "detect_drives",
                        lambda: [("/dev/fake", "FAKE")])
    assert _nav(win, "cd")
    # batch5: page-open now auto-probes once; silence the monitor
    # so it cannot race the manually seeded disc (the real
    # detection chain is covered by test_round55_cd_detect_*)
    monkeypatch.setattr(win, "_cd_tick", lambda: None)
    monkeypatch.setattr(win, "_cd_poll_slot", lambda r, e: None)
    disc = _fake_disc()
    win.cdman.set_disc(disc)
    win._cd_loaded(disc, "")
    page = win.cdPage
    calls = {"n": 0}

    def fake_search(a, b):
        calls["n"] += 1
        if calls["n"] == 2:
            time.sleep(0.4)          # second query stays in flight
        return [{"mbid": f"m{calls['n']}",
                 "album": f"Result {calls['n']}",
                 "artist": "X", "year": "2001", "tracks": 3}]

    monkeypatch.setattr(win.cdman, "search_releases", fake_search)
    page.btnSearch.click()
    dlg = page.search_dialog()
    dlg.edAlbum.setText("first")
    dlg.btnGo.click()
    qtbot.waitUntil(lambda: dlg.table.rowCount() == 1,
                    timeout=5000)
    dlg.table.selectRow(0)
    assert dlg.btnApply.isEnabled()
    assert dlg.selected_mbid() == "m1"

    dlg.edAlbum.setText("second")
    dlg.btnGo.click()
    # IMMEDIATE clear: old candidate gone, Apply dead, no selectable
    # mbid left to mis-apply while the new query is still running
    assert dlg.table.rowCount() == 0
    assert not dlg.btnApply.isEnabled()
    assert dlg.selected_mbid() == ""
    qtbot.waitUntil(lambda: dlg.table.rowCount() == 1,
                    timeout=5000)
    assert dlg.table.item(0, 0).text() == "Result 2"
    assert calls["n"] == 2


def test_round55_selfloop_cd_last_probes_local(win, qtbot,
                                               monkeypatch):
    """batch5 regression (実機 settings の cd_last=
    http://127.0.0.1:8765 で Audio CD が検出されなかった): a
    self-loop share URL is THIS machine's drive — the presence
    monitor must probe (and take over) the local device, not skip
    every probe as if a foreign remote were selected."""
    monkeypatch.setattr(cd_drive, "detect_drives",
                        lambda: [("/dev/sr9", "FAKE")])
    monkeypatch.setattr(cd_drive, "quick_probe",
                        lambda dev: True)
    win.settings.set("cd_last", "http://127.0.0.1:8765")
    assert win._is_local_share("http://localhost:8765")
    seen = []
    monkeypatch.setattr(
        win, "_cd_refresh",
        lambda prefer="", force=False: seen.append(prefer))
    win._cd_tick()
    qtbot.waitUntil(lambda: not win._cd_poll_busy,
                    timeout=5000)
    assert seen == ["/dev/sr9"]


def test_round55_foreign_remote_not_taken_over(win, qtbot,
                                              monkeypatch):
    """The batch-4 rule stays for FOREIGN remotes: no local
    takeover, no probing while http://10.x is selected."""
    probed = []
    monkeypatch.setattr(
        cd_drive, "detect_drives",
        lambda: (probed.append(True), [("/dev/sr9", "F")])[1])
    monkeypatch.setattr(cd_drive, "quick_probe",
                        lambda dev: True)
    win.settings.set("cd_last", "http://10.20.30.40:8765")
    seen = []
    monkeypatch.setattr(
        win, "_cd_refresh",
        lambda prefer="", force=False: seen.append(prefer))
    win._cd_tick()
    qtbot.wait(150)
    assert not win._cd_poll_busy
    assert seen == [] and probed == []


def test_round55_show_page_uses_actual_disc(win, qtbot,
                                           monkeypatch):
    """batch5 (Audio CD 表が空): with a locally loaded disc and a
    stale self-loop cd_last, the page must render the manager's
    disc (base "" for local) and normalize the stale setting —
    it used to query disc_for(http) and show nothing."""
    monkeypatch.setattr(cd_drive, "quick_probe",
                        lambda dev: False)
    win.cdman.set_disc(_fake_disc())
    win.cdman._remote["http://127.0.0.1:8765"] = _fake_disc()
    win.settings.set("cd_last", "http://127.0.0.1:8765")
    _nav(win, "cd")
    assert win.cdPage.tracks.rowCount() == 3
    assert not win._is_local_share(
        str(win.settings.get("cd_last") or ""))


def test_round55_eject_falls_back_to_local_device(win, qtbot,
                                                  monkeypatch):
    """batch5 (Eject 無反応): the share server answers POST eject
    with 403 by default — with a SELF-LOOP selection the button
    did nothing. It must ask the server which device it serves,
    eject THAT locally, drop the disc and forget the stale remote
    cache (a foreign server is not touched)."""
    from pure_player.core import cd_network

    win.settings.set("cd_last", "http://127.0.0.1:8765")
    win.cdman.set_disc(_fake_disc())
    win.cdman._remote["http://127.0.0.1:8765"] = _fake_disc()
    monkeypatch.setattr(cd_network.RemoteCDClient, "post_eject",
                        lambda self: False)
    monkeypatch.setattr(
        cd_network.RemoteCDClient, "get_status",
        lambda self: {"ok": True, "device": "/dev/sr0"})
    called = []

    def fake_eject(dev):
        called.append(dev)
        return True

    monkeypatch.setattr(cd_drive, "eject_device", fake_eject)
    win._cd_eject()
    qtbot.waitUntil(lambda: not win._cd_worker_busy,
                    timeout=8000)
    assert called == ["/dev/sr0"]
    assert win.cdman.disc is None
    assert "http://127.0.0.1:8765" not in win.cdman._remote


def test_batch7_footer_play_starts_selected_cd_track(
        win, qtbot, monkeypatch, fake_cd_reader):
    """Batch7 fix 6: while the Audio CD page is open and nothing is
    playing, the footer ▶ starts the SELECTED row (no selection →
    track 1); while playing it stays a plain pause/resume toggle."""
    from pure_player.core import cd_drive as _cd
    monkeypatch.setattr(_cd, "detect_drives",
                        lambda: [("/dev/fake", "FAKE")])
    disc = _fake_disc()
    assert _nav(win, "cd")
    qtbot.waitUntil(
        lambda: win.stack.currentIndex() == 5, timeout=3000)
    win._cd_loaded(disc, "")
    page = win.cdPage
    assert page.tracks.rowCount() == 3
    page.tracks.selectRow(1)           # second track selected
    win.bar.btnPlay.click()
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and "t02.wav" in win.player.current.file_path,
        timeout=15000)
    assert len(win.player.queue) == 3
    # playing: the button remains the pause/resume control
    win.bar.btnPlay.click()
    qtbot.wait(200)
    assert win.player._pause.is_set()
    win.bar.btnPlay.click()
    qtbot.wait(200)
    assert not win.player._pause.is_set()
    # a selection on a STOPPED disc re-arms per selection again
    win.player.stop()
    qtbot.waitUntil(lambda: not win.player.is_running(),
                    timeout=5000)
    page.tracks.selectRow(0)
    win.bar.btnPlay.click()
    qtbot.waitUntil(
        lambda: win.player.current is not None
        and "t01.wav" in win.player.current.file_path,
        timeout=15000)
