"""Audio CD RAM Cache (Pure Direct / Pure Silence) & UI improvements tests."""
from __future__ import annotations

import re
import threading
import time

import numpy as np
import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtGui import QColor  # noqa: E402

from pure_player.core import cd_drive, cd_network  # noqa: E402
from pure_player.core.backends.null_output import NullOutput  # noqa: E402
from pure_player.core.dsp_eq import EQState  # noqa: E402
from pure_player.core.models import FormatInfo, TrackRef  # noqa: E402
from pure_player.core.player import Player  # noqa: E402
from pure_player.core.settings import Settings  # noqa: E402
from pure_player.ui import inputs  # noqa: E402
from pure_player.ui import styles as S  # noqa: E402
from pure_player.ui.cd_view import CDPage  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402


class _FakeServerManager:
    """Minimal CDManager stand-in serving synthetic 3-track disc over HTTP."""

    def __init__(self, ntracks: int = 3, frames: int = 44100 * 2) -> None:
        self.frames = frames
        self.disc = {
            "discid": "TESTPUREDIRECTCD01",
            "cddb": "11223344",
            "device": "/dev/sr0",
            "model": "FAKE-REMOTE-CD",
            "album": "Remote Pure Direct Test",
            "artist": "Cherrelle",
            "total": float(ntracks * frames) / 44100.0,
            "meta_source": "test",
            "cover_path": "",
            "tracks": [
                {
                    "number": i + 1,
                    "samples": frames,
                    "length": float(frames) / 44100.0,
                    "title": f"Track {i + 1:02d}",
                }
                for i in range(ntracks)
            ],
        }
        self._served: dict[str, np.ndarray] = {}

    def ram_cache(self, disc_id, track_no, path: str = ""):
        return self._served.get(f"{disc_id}#{int(track_no):02d}")

    def ram_store(self, disc_id, track_no, samples) -> None:
        self._served[f"{disc_id}#{int(track_no):02d}"] = samples

    def track_data_bytes(self, track_no: int) -> int:
        return self.frames * 4

    def samples(self, path: str) -> np.ndarray:
        return np.full((self.frames, 2), 0.1, dtype=np.float64)

    def track_reader(self, track_no: int, on_done=None,
                     start_frame: int = 0, end_frame: int | None = None):
        total = self.frames
        s0 = max(0, int(start_frame or 0))
        s1 = total if end_frame is None else min(int(end_frame), total)
        want = max(0, s1 - s0)

        class _FastReader:
            def __init__(self) -> None:
                self.start_frame = s0
                self.end_frame = end_frame
                self.on_done = on_done
                self._buf = np.full((want, 2), 0.05 * track_no, dtype=np.float64)
                self._avail = 0
                self.done = False
                self.error = None
                self._cond = threading.Condition()

            def start(self) -> None:
                def run() -> None:
                    with self._cond:
                        self._avail = want
                        self.done = True
                        self._cond.notify_all()
                    if self.on_done:
                        self.on_done()
                threading.Thread(target=run, daemon=True).start()

            def avail(self) -> int:
                with self._cond:
                    return self._avail

            def wait_frames(self, n: int, timeout: float = 5.0) -> int:
                end = time.monotonic() + timeout
                with self._cond:
                    while self._avail < n and not self.done:
                        rem = end - time.monotonic()
                        if rem <= 0:
                            break
                        self._cond.wait(min(rem, 0.05))
                    return self._avail

            def get(self, pos: int, count: int) -> np.ndarray:
                return self._buf[pos:pos + count]

            def full(self) -> np.ndarray:
                return self._buf

            def cancel(self) -> None:
                pass

        return _FastReader()


def test_pure_direct_before_play_sequentially_caches_remote_cd(tmp_path, qtbot):
    """Pure Direct + preload_policy='before_play' でも、リモート CD 再生中は
    1曲目完了後に 2曲目・3曲目が順次 RAM キャッシュされること。"""
    srv_mgr = _FakeServerManager(ntracks=3, frames=44100 * 2)
    srv = cd_network.CDServer(srv_mgr, port=0)
    base = f"http://127.0.0.1:{srv.port}"
    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("preload_policy", "before_play")
    st.set("pure_silence_mode", True)

    pl = Player(st, EQState())
    pl.optimize = False
    cdman = cd_drive.CDManager(st)
    disc = cdman.set_remote(base)
    pl.cd_source = cdman

    # テスト環境（DAC 無し）でも Pure Direct モードのままループを回す
    def _fake_out(rate, ch, item, **kw):
        nb = NullOutput()
        nb.open(rate, ch)
        pl.backend = nb
        pl._out_sig = ("null", "", rate, ch)
        pl._engine = "null"
        return nb

    pl._make_output = _fake_out  # type: ignore[method-assign]

    refs = [cd_drive.build_ref(disc, t, base=base) for t in disc["tracks"]]
    cache_events: list[bool] = []
    pl.cacheChanged.connect(lambda: cache_events.append(True))

    try:
        pl.set_queue(refs, 0)
        pl.play()

        # 1曲目だけでなく 2曲目・3曲目まで順次 RAM キャッシュされること
        qtbot.waitUntil(
            lambda: all(pl.is_cached(r.file_path) for r in refs),
            timeout=12000)
        qtbot.waitUntil(lambda: len(cache_events) >= 3, timeout=5000)
    finally:
        pl.shutdown()
        srv.stop()


def test_pure_direct_before_play_still_suppresses_local_wav_preload(tmp_path):
    """ローカル WAV のみのキューでは Pure Direct + before_play の再生中
    バックグラウンド先読み抑止（既存ポリシー）が維持されること。"""
    st = Settings(str(tmp_path / "settings.json"))
    st.set("output_mode", "pure")
    st.set("preload_policy", "before_play")
    pl = Player(st, EQState())
    pl.optimize = False

    wav_ref = TrackRef(
        track_id=1, title="Local", file_path=str(tmp_path / "a.wav"),
        duration=10.0,
        fmt=FormatInfo(kind="wav", rate=44100, bits=16, channels=2))
    pl.set_queue([wav_ref], 0)
    pl.is_running = lambda: True  # type: ignore[method-assign]
    pl._preload_kick()
    assert pl._pl_thread is None
    assert not pl._pl_evt.is_set()
    pl.shutdown()


def test_cd_header_layout_fonts_format_and_play_button_style(tmp_path, qtbot):
    """フォーマット表記（Stereo維持＋合計時間）、文字サイズ1.2倍、
    1行空きスペーサー、Play All ボタン案Aスタイル＆カード内ボタン統一。"""
    st = Settings(str(tmp_path / "settings.json"))
    cdman = cd_drive.CDManager(st)
    sp100 = S.spec_for("100")
    page = CDPage(cdman, st, sp100)
    qtbot.addWidget(page)

    # 無ディスク時は Play All / Search Metadata 無効
    assert not page.btnPlay.isEnabled()
    assert not page.btnSearch.isEnabled()

    # 13曲 / 50:01 (3001秒) のディスクをセット
    disc = {
        "discid": "CHERRELLE13",
        "device": "/dev/sr0",
        "album": "High Priority",
        "artist": "Cherrelle",
        "total": 3001.0,
        "cover_path": "",
        "tracks": [
            {"number": i + 1, "length": 230.8, "title": f"Song {i + 1}"}
            for i in range(13)
        ],
    }
    page.set_disc(disc, "")
    assert page.btnPlay.isEnabled()
    assert page.btnSearch.isEnabled()
    assert page.lblBadge.text() == (
        "CDDA • 16bit/44.1kHz Stereo  (13 tracks / 50:01 total time)")

    # total 未設定でも各トラック length 合計へフォールバックすること
    disc_no_total = dict(disc, total=0.0, tracks=[
        {"number": 1, "length": 180.0, "title": "A"},
        {"number": 2, "length": 125.0, "title": "B"},
    ])
    page.set_disc(disc_no_total, "")
    assert page.lblBadge.text() == (
        "CDDA • 16bit/44.1kHz Stereo  (2 tracks / 5:05 total time)")

    # 各スケールで 1.2倍フォントサイズと 1行空きスペーサーが追従すること
    for mode in ("100", "150", "200"):
        sp = S.spec_for(mode)
        page.apply_spec(sp)
        f = int(sp.font)
        want_artist = int(round(f * 1.2))
        want_sub = int(round(f * 0.85 * 1.2))

        m_art = re.search(r"font-size:(\d+)px", page.lblArtist.styleSheet())
        m_bdg = re.search(r"font-size:(\d+)px", page.lblBadge.styleSheet())
        m_cch = re.search(r"font-size:(\d+)px", page.lblCache.styleSheet())
        assert m_art and int(m_art.group(1)) == want_artist
        assert m_bdg and int(m_bdg.group(1)) == want_sub
        assert m_cch and int(m_cch.group(1)) == want_sub
        assert page._cacheGap.sizeHint().height() >= max(14, int(round(f * 1.15)))

    # QSS: 提案1（カード内ボタン）＋ 案A（Play All）
    qss = S.global_qss(sp100)
    assert 'QFrame[cls="card"] QPushButton:!checked' in qss
    assert "#292E38" in qss
    assert "QPushButton#btnCdPlayAll" in qss
    assert "#2D3340" in qss
    assert "#4E586B" in qss
    assert "#F3F5F9" in qss


def test_cd_preloading_progress_and_pure_silence_event_sync(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Pure Silence ON で _cd_cache_timer が止まっていても、cacheChanged
    起点で ● RAM（緑）と … RAM（琥珀・先読み中）が即時反映されること。"""
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1400, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    w._cd_timer.stop()
    w._cd_cache_timer.stop()

    try:
        base = "http://192.0.2.99:8765"
        disc = {
            "discid": "REMOTE99",
            "device": base,
            "base": base,
            "kind": "remote",
            "album": "Remote Album",
            "artist": "Remote Artist",
            "total": 600.0,
            "cover_path": "",
            "tracks": [
                {"number": 1, "length": 300.0, "title": "One"},
                {"number": 2, "length": 300.0, "title": "Two"},
            ],
        }
        w.cdman._remote[base] = disc
        w.stack.setCurrentIndex(5)
        w._cd_loaded(disc, base)

        # Pure Silence を模してタイマー停止状態を維持
        assert not w._cd_cache_timer.isActive()

        p1 = w.cdPage.tracks.items[0]["file_path"]
        p2 = w.cdPage.tracks.items[1]["file_path"]

        # Track 1 キャッシュ完了 + Track 2 バックグラウンド先読み中
        w.player._image_cache.put(p1, np.zeros((1024, 2), dtype=np.float64))
        w.player._prefetch[p2] = threading.Event()
        w.player._emit_cache_changed()

        qtbot.waitUntil(
            lambda: w.cdPage.tracks.item(0, 5).text() == "● RAM"
            and w.cdPage.tracks.item(1, 5).text() == "… RAM",
            timeout=5000)
        assert "(preloading…)" in w.cdPage.lblCache.text()
        assert w.cdPage.tracks.item(0, 5).foreground().color() == QColor(S.SUCCESS)
        assert w.cdPage.tracks.item(1, 5).foreground().color() == QColor(S.ACCENT)

        # Track 2 も完了したら両方 ● RAM かつ (preloading…) 解消
        w.player._prefetch.pop(p2, None)
        w.player._image_cache.put(p2, np.zeros((1024, 2), dtype=np.float64))
        qtbot.waitUntil(
            lambda: w.cdPage.tracks.item(1, 5).text() == "● RAM"
            and "(preloading…)" not in w.cdPage.lblCache.text(),
            timeout=5000)
        assert "RAM preload: 2/2 tracks" in w.cdPage.lblCache.text()
    finally:
        w.close()
        qtbot.wait(60)


def test_cd_remote_remove_button_and_chunk_size(
        demo_settings, demo_db, qtbot, monkeypatch):
    """登録済みリモート CD サーバーが UI の Remove Remote ボタンから
    削除でき、通常時は非表示・リモート選択時のみ表示されること。"""
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    import requests as rq
    monkeypatch.setattr(
        cd_network.requests, "get",
        lambda *a, **kw: (_ for _ in ()).throw(
            rq.exceptions.ConnectionError("stubbed")))

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1400, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    w._cd_timer.stop()
    w._cd_cache_timer.stop()

    try:
        w.stack.setCurrentIndex(5)
        page = w.cdPage
        assert not page.btnRemove.isVisible()

        monkeypatch.setattr(
            inputs, "ask_text",
            lambda *a, **k: ("imac-pro.local:8765", True))
        page.btnAdd.click()
        qtbot.waitUntil(lambda: not w._cd_worker_busy, timeout=5000)

        base = "http://imac-pro.local:8765"
        assert base in (w.settings.get("cd_remotes") or [])
        assert page.drive.currentData() == base
        assert page.btnRemove.isVisible()

        # Remove Remote クリックで登録解除
        page.btnRemove.click()
        assert base not in (w.settings.get("cd_remotes") or [])
        assert w.settings.get("cd_last") == ""
        assert not page.btnRemove.isVisible()
        combos = [page.drive.itemData(i) for i in range(page.drive.count())]
        assert base not in combos

        # cd_network チャンクサイズが 64KB (1 << 16) に拡大されていること
        import inspect
        src = inspect.getsource(cd_network.RemoteCDClient._get_wav_abortable)
        assert "1 << 16" in src
    finally:
        w.close()
        qtbot.wait(60)


def test_local_cd_background_preload_shows_loading_then_cached(
        demo_settings, demo_db, qtbot, monkeypatch):
    """ローカル CD ドライブ再生（iMac Pro 等）でも、バックグラウンド先読み中の
    トラックは琥珀色の … RAM と (preloading…) を表示し、完了後に緑の ● RAM へ
    切り替わること。また再生中のローカル読み込み中トラックは ● RAM になること。"""
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [("/dev/sr0", "DRIVE")])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    w = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.resize(1400, 900)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False), timeout=20000)
    w._cd_timer.stop()
    w._cd_cache_timer.stop()

    class _ActiveReader:
        done = False
        error = None

    try:
        disc = {
            "discid": "LOCALCD01",
            "device": "/dev/sr0",
            "kind": "local",
            "album": "Local CD Album",
            "artist": "Local Artist",
            "total": 600.0,
            "cover_path": "",
            "tracks": [
                {"number": 1, "length": 300.0, "title": "Track 01"},
                {"number": 2, "length": 300.0, "title": "Track 02"},
            ],
        }
        w.cdman.disc = disc
        w.stack.setCurrentIndex(5)
        # ディスク設定だけ行い、テスト側でリーダー状態を制御する
        w.cdPage.set_disc(disc, "")
        w.cdPage.update_cache(w.player)

        p1 = w.cdPage.tracks.items[0]["file_path"]
        p2 = w.cdPage.tracks.items[1]["file_path"]
        r1 = TrackRef.from_json(w.cdPage.tracks.items[0])

        # 1) 未再生時（ディスク挿入直後）の Track 1 先読み中 → … RAM（琥珀）
        w.player.current = None
        w.player._cd_readers[p1] = _ActiveReader()
        w.player._emit_cache_changed()
        qtbot.waitUntil(
            lambda: w.cdPage.tracks.item(0, 5).text() == "… RAM",
            timeout=5000)
        assert w.player.cd_preloading(p1) is True
        assert w.cdPage.tracks.item(0, 5).foreground().color() == QColor(S.ACCENT)
        assert "(preloading…)" in w.cdPage.lblCache.text()

        # 2) Track 1 を再生開始（まだ読み取り中）→ 再生中ストリーミングなので ● RAM
        w.player.current = r1
        w.player._emit_cache_changed()
        qtbot.waitUntil(
            lambda: w.cdPage.tracks.item(0, 5).text() == "● RAM",
            timeout=5000)
        assert w.player.cd_preloading(p1) is False

        # 3) Track 1 完了 + Track 2 バックグラウンド先読み開始 → T1 ● RAM(緑), T2 … RAM(琥珀)
        w.player._cd_readers.pop(p1, None)
        w.player._image_cache.put(p1, np.zeros((1024, 2), dtype=np.float64))
        w.player._cd_readers[p2] = _ActiveReader()
        w.player._emit_cache_changed()
        qtbot.waitUntil(
            lambda: w.cdPage.tracks.item(0, 5).text() == "● RAM"
            and w.cdPage.tracks.item(1, 5).text() == "… RAM",
            timeout=5000)
        assert w.player.cd_preloading(p2) is True
        assert w.cdPage.tracks.item(1, 5).foreground().color() == QColor(S.ACCENT)
        assert "RAM preload: 1/2 tracks (preloading…)" in w.cdPage.lblCache.text()

        # 4) Track 2 も完了 → 両方 ● RAM、(preloading…) 解消
        w.player._cd_readers.pop(p2, None)
        w.player._image_cache.put(p2, np.zeros((1024, 2), dtype=np.float64))
        qtbot.waitUntil(
            lambda: w.cdPage.tracks.item(1, 5).text() == "● RAM"
            and "(preloading…)" not in w.cdPage.lblCache.text(),
            timeout=5000)
        assert "RAM preload: 2/2 tracks" in w.cdPage.lblCache.text()
    finally:
        w.player._cd_readers.clear()
        w.close()
        qtbot.wait(60)

