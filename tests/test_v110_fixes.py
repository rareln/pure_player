"""v1.1.0 release-audit regressions (docs/ai/TASK.md).

One light test per fixed code path — the RadioPage daemon
job-workers that replace the exit-hanging ThreadPoolExecutor,
SinkHost._request timeout honesty, clear_cover_cache() dropping
COVER_LRU + the _COVER_MISSING sentinel on rescan, trim_rows
non-dict tolerance, export_playlist_m3u8 keeping cd: pseudo
paths verbatim, and the SpectrumGraphic ticker only running
while the widget is visible.  Deliberately light: no full app
boot, everything network-isolated by the conftest fixture."""
from __future__ import annotations

import os
import threading
import time

import pytest

from pure_player.core import radio
from pure_player.core.library_db import LibraryDB


def _tmpdb(tmp_path):
    return LibraryDB(str(tmp_path / "v110.db"))


@pytest.fixture
def page(tmp_path, qtbot):
    from pure_player.ui import radio_view as rv
    from pure_player.ui.styles import spec_for
    pg = rv.RadioPage(_tmpdb(tmp_path), spec_for("100"))
    qtbot.addWidget(pg)
    return pg


# ------------- RadioPage: daemon job workers (exit hang) --------
def test_radio_logo_workers_are_daemon_bounded(page):
    """v1.1.0: the non-daemon ThreadPoolExecutor (atexit joined
    it → interpreter exit froze) is replaced by lazily started
    DAEMON threads sharing one job queue, capped at
    MAX_INFLIGHT exactly like the old pool."""
    assert page.MAX_INFLIGHT == 6
    assert page._workers == []
    assert page._submit_job(lambda: None) is True
    page._ensure_workers()          # idempotent: never above cap
    assert len(page._workers) == page.MAX_INFLIGHT
    assert all(t.daemon for t in page._workers)


def test_shutdown_drains_queue_and_rejects_jobs(page):
    """shutdown() = flag + drain, immediate, never a join."""
    page._logo_q = ["s1", "s2"]
    # jobs parked straight in the queue: the never-shown page
    # has no workers, so nothing can race them away
    page._jobs.put((lambda: None, ()))
    page._jobs.put((lambda: None, ()))
    assert page._jobs.qsize() == 2
    t0 = time.monotonic()
    page.shutdown()
    assert time.monotonic() - t0 < 1.0
    assert page._gone is True
    assert page._logo_q == []
    assert page._jobs.qsize() == 0          # queue cleared
    # later submits are REJECTED (False, never raises) and no
    # worker is ever started after the flag
    assert page._submit_job(lambda: None) is False
    assert page._workers == []


def test_shutdown_never_joins_hung_worker(page):
    """The measured release-audit failure: one favicon host
    stuck mid-transfer must not delay shutdown — worker threads
    are daemons and joined by nobody."""
    started = threading.Event()
    release = threading.Event()

    def hung():
        started.set()
        release.wait(30.0)

    assert page._submit_job(hung) is True
    assert started.wait(2.0)
    t0 = time.monotonic()
    page.shutdown()
    assert time.monotonic() - t0 < 1.0
    release.set()                           # let the daemon go


# ------------- SinkHost._request: timeout → False ---------------
class _EvStub:
    """threading.Event stand-in; wait() returns a fixed result
    (False = the GUI thread never answered within 10 s)."""

    def __init__(self, waited):
        self._waited = waited
        self.timeouts: list = []

    def clear(self):
        pass

    def set(self):
        pass

    def wait(self, timeout):
        self.timeouts.append(timeout)
        return self._waited


def test_sinkhost_request_timeout_returns_false(qtbot, monkeypatch):
    from pure_player.core.backends import qt_output as qo
    host = qo.SinkHost()
    stub_timeout = _EvStub(False)
    monkeypatch.setattr(qo.threading, "Event", lambda: stub_timeout)
    assert host._request(lambda: None) is False
    assert stub_timeout.timeouts == [10.0]
    assert "timed out" in host.err
    # a real handshake (event set with ok=True) returns True
    stub_ok = _EvStub(True)
    monkeypatch.setattr(qo.threading, "Event", lambda: stub_ok)

    def _succeed():
        slot = host._take_slot()
        host._finish_slot(slot, True, "")

    assert host._request(_succeed) is True
    # after begin_shutdown every request is an immediate False
    host.begin_shutdown()
    assert host._request(lambda: None) is False


# ------------- clear_cover_cache(): rescan coherence ------------
def test_clear_cover_cache_drops_pixmaps_and_sentinel(qtbot):
    """Manual / post-jacket-fetch Rescan must drop BOTH cached
    pixmaps and the _COVER_MISSING ghosts (both live in
    COVER_LRU), or stale art / 'no jacket' states survive the
    rescan until process restart."""
    from PySide6.QtGui import QColor, QPixmap

    from pure_player.ui import library_view as lv
    pm = QPixmap(32, 32)
    pm.fill(QColor("#D4A359"))
    k_pm, k_miss = ("album-a", 64), ("album-b", 64)
    lv._cover_put(k_pm, pm)
    lv._cover_put(k_miss, lv._COVER_MISSING)
    hit, got = lv._cover_get(k_pm)
    assert hit is True and got is pm
    hit, got = lv._cover_get(k_miss)
    assert hit is True and got is lv._COVER_MISSING
    lv.clear_cover_cache()
    assert len(lv.COVER_LRU) == 0
    assert lv._cover_bytes == 0
    assert lv._cover_get(k_pm)[0] is False
    assert lv._cover_get(k_miss)[0] is False
    # cache stays usable after invalidation (refill works)
    lv._cover_put(k_pm, pm)
    assert lv._cover_get(k_pm)[0] is True
    lv.clear_cover_cache()


# ------------- trim_rows: non-dict tolerance --------------------
def test_trim_rows_skips_non_dict_entries():
    good = {"url": "http://x/s", "name": "ok"}
    out = radio.trim_rows(["raw-string", 12, None, ["x"], good])
    assert len(out) == 1
    assert out[0]["name"] == "ok"


# ------------- export_playlist_m3u8: cd: preservation -----------
def test_export_m3u8_keeps_cd_pseudo_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = _tmpdb(tmp_path)
    pid = db.create_playlist("CD mix")
    db.add_items(pid, [
        {"file_path": "cd:disc1:02", "performer": "Artist",
         "title": "Track One", "duration": 61.6},
        {"file_path": "http://nas:8765/cd/03.wav",
         "title": "Remote", "duration": "12"},
        {"file_path": "rel/album/04.wav", "title": "Local",
         "duration": None},
    ])
    out = str(tmp_path / "mix.m3u8")
    assert db.export_playlist_m3u8(pid, out) == 3
    text = open(out, encoding="utf-8").read()
    assert text.splitlines()[0] == "#EXTM3U"
    # v1.1.0: 'cd:' pseudo paths carry no '://' — abspath() used
    # to turn them into junk; they must stay VERBATIM now.
    assert "\ncd:disc1:02\n" in text
    assert "#EXTINF:62,Artist - Track One" in text
    assert "http://nas:8765/cd/03.wav" in text
    assert "#EXTINF:12,Remote" in text
    # ordinary relative paths keep the documented abspath pass
    assert os.path.abspath("rel/album/04.wav") in text
    assert "#EXTINF:0,Local" in text


# ------------- SpectrumGraphic: timer while visible -------------
class _SilentPlayer:
    """Player stand-in: nothing audible, empty spectrum."""

    def is_audible(self):
        return False

    def spectrum(self):
        return [0.0] * 96


def test_spectrum_timer_only_while_visible(qtbot):
    from PySide6.QtCore import Qt

    from pure_player.ui.cover_view import SpectrumGraphic
    sp = SpectrumGraphic(_SilentPlayer())
    qtbot.addWidget(sp)
    # constructed but never shown: zero 30 fps wake-ups
    assert sp._timer.isActive() is False
    assert sp._timer.timerType() == Qt.TimerType.PreciseTimer
    sp.show()                    # COVER VIEW opened
    assert sp.isVisible()
    assert sp._timer.isActive() is True
    assert sp._timer.interval() == SpectrumGraphic.TICK_MS
    sp.hide()                    # page switch / window hidden
    assert sp._timer.isActive() is False
    sp.show()                    # back: the ticker resumes
    assert sp._timer.isActive() is True
