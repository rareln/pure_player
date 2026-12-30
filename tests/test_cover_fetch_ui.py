"""フェーズ1 UI E2E: Settings → Library タブの Discogs トークン保存・
一括取得開始・キャンセル・進捗更新・Rescan 連携（offscreen）。

外部HTTPはすべて FakeSession でモック、実ファイルは conftest の
demo(tmp_path) 配下のみ（実ネットワーク・実Musicへ触れない）。
"""
from __future__ import annotations

import os
import time

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QDesktopServices  # noqa: E402

from pure_player.core import cd_drive  # noqa: E402
from pure_player.core import cover_fetcher as CF  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402
from test_cover_fetch_core import (  # noqa: E402
    FakeResp,
    FakeSession,
    itunes_payload,
    jpeg_bytes,
)


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    # test_e2e_ui と同じ隔離: 実ドライブ/実スキャンに触れない
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False),
                    timeout=20000)
    yield w
    for _sig in ("trackChanged", "stateChanged",
                 "positionChanged", "pathChanged", "errorRaised",
                 "queueChanged", "icyChanged"):
        try:
            getattr(w.player, _sig).disconnect()
        except (RuntimeError, TypeError, AttributeError):
            pass
    try:
        w.player.stop()
        deadline = time.monotonic() + 15.0
        while w.player.is_running() and time.monotonic() < deadline:
            qtbot.wait(20)
    except RuntimeError:
        pass
    qtbot.wait(60)


@pytest.fixture()
def fake_api(monkeypatch):
    """既定セッションをFakeSessionへ差替え、レート間隔も0に。
    test は box["routes"]/box["sleep"] をクリック前に設定する。"""
    for name in ("GAP_ITUNES", "GAP_MB", "GAP_DISCOGS"):
        monkeypatch.setattr(CF, name, 0.0)
    box = {"routes": None, "session": None, "sleep": 0.0}

    def factory():
        assert box["routes"] is not None
        s = FakeSession(box["routes"], handler_sleep=box["sleep"])
        box["session"] = s
        return s

    monkeypatch.setattr(CF, "default_session", factory)
    return box


def _open_library_tab(w):
    w.open_settings()
    dlg = w._settings_dlg
    for i in range(dlg.tabs.count()):
        if dlg.tabs.tabText(i) == "Library":
            dlg.tabs.setCurrentIndex(i)
            return dlg
    raise AssertionError("Library tab not found")


def _setup_itunes_routes(box, expected_pairs, side=700):
    """term(正規化送信語) → (artist, album) を反復するモック。"""
    img = jpeg_bytes(side, side)

    def itunes(url, params, headers):
        term = (params or {}).get("term", "")
        for artist, album, clean in expected_pairs:
            if term == clean:
                return FakeResp(200, itunes_payload(
                    [(artist, album)]))
        return FakeResp(200, itunes_payload([]))

    box["routes"] = [
        ("itunes.apple.com", itunes),
        ("mzstatic", FakeResp(200, content=img)),
    ]


def test_settings_library_token_save_and_batch_flow(
        qtbot, win, fake_api):
    targets = CF.collect_targets(win.db)
    assert len(targets) >= 1          # demo ライブラリの実測: 2件
    expected = [(t.artist, t.album,
                 f"{CF.clean_query(t.artist)} "
                 f"{CF.clean_query(t.album)}".strip())
                for t in targets]
    _setup_itunes_routes(fake_api, expected)
    fake_api["sleep"] = 0.12      # 「処理中」表示を実測で観測できる速度

    dlg = _open_library_tab(win)

    # --- Discogs トークン: マスク表示 → 編集で settings.json 保存 ---
    assert "Password" in dlg.txtDiscogs.echoMode().name
    dlg.btnDiscogsShow.setChecked(True)
    assert dlg.txtDiscogs.echoMode().name == "Normal"
    dlg.btnDiscogsShow.setChecked(False)
    assert "Password" in dlg.txtDiscogs.echoMode().name
    dlg.txtDiscogs.setText("tok-E2E")
    dlg.txtDiscogs.editingFinished.emit()
    assert win.settings.get("discogs_token") == "tok-E2E"
    from pure_player.core.settings import Settings
    again = Settings(win.settings.path)
    assert again.get("discogs_token") == "tok-E2E"

    # --- Fetch 実行: 開始→ボタン無効化→進行→完了 → Rescan 反映 ---
    assert dlg.btnCoverFetch.isEnabled()
    assert not dlg.btnCoverCancel.isEnabled()
    probes = []
    win.coverProgress.connect(
        lambda d, t, s, k, u, lab: probes.append((d, t, lab)))
    qtbot.mouseClick(dlg.btnCoverFetch, Qt.MouseButton.LeftButton)
    assert win._cover_running
    qtbot.waitUntil(lambda: not dlg.btnCoverFetch.isEnabled(),
                    timeout=10000)
    assert dlg.btnCoverCancel.isEnabled()
    # 進捗の実在（処理中 n / total…）を UI・シグナルのどちらかで確認
    seen_progress = []
    bar_progress = []

    def _observe():
        t = dlg.lblCoverStatus.text()
        if "処理中" in t:
            seen_progress.append(t)
            bar_progress.append((dlg.coverProgress.minimum(),
                                 dlg.coverProgress.maximum(),
                                 dlg.coverProgress.value()))
        return not win._cover_running

    qtbot.waitUntil(_observe, timeout=60000)
    assert probes and max(p[1] for p in probes) == len(targets)
    assert seen_progress or any(p[2] for p in probes), \
        "進捗行（処理中 x / y …）が一度も表示されない"
    # round63（修正3）: 稼働中のバーは確定モード 0..total で、
    # value が増加（琥珀ラインが左→右へ実際に伸びる）こと。
    assert any(mx == len(targets) and v > 0
               for _mn, mx, v in bar_progress), \
        "稼働中に 0..total の確定進捗（value>0）が一度も観測されない"
    assert "完了" in dlg.lblCoverStatus.text()
    # round63（修正3）: 完了後は未稼働と同じフラット（0..100/0）。
    # 不確定 (0,0) には絶対にしない。
    assert (dlg.coverProgress.minimum(), dlg.coverProgress.maximum(),
            dlg.coverProgress.value()) == (0, 100, 0)
    for t in targets:
        assert os.path.isfile(os.path.join(t.folder, "cover.jpg"))

    # --- Rescan 自動起動: ライブラリDBへ cover_path が付く ---
    qtbot.waitUntil(lambda: not getattr(win, "_scanning", False),
                    timeout=60000)
    covered = [a for a in win.db.albums()
               if str(a["cover_path"] or "").endswith("cover.jpg")]
    assert len(covered) >= len(targets)

    # --- レポート2ファイル → Open Last Report がブラウザ起動 ---
    out = os.path.dirname(os.path.abspath(win.settings.path))
    report = os.path.join(out, CF.REPORT_HTML)
    unmatched = os.path.join(out, CF.REPORT_CSV)
    assert os.path.isfile(report) and os.path.isfile(unmatched)
    opened = []
    orig = QDesktopServices.openUrl
    try:
        QDesktopServices.openUrl = (
            lambda url: opened.append(url.toString()) or True)
        qtbot.mouseClick(dlg.btnCoverReport,
                         Qt.MouseButton.LeftButton)
    finally:
        QDesktopServices.openUrl = orig
    assert opened and opened[0].endswith("cover_fetch_report.html")

    # 開き直しても進捗は再接続される（完了状態のまま）
    dlg2 = _open_library_tab(win)
    assert "完了" in dlg2.lblCoverStatus.text()


def test_cancel_mid_batch_and_safe_window_close(
        qtbot, win, fake_api):
    targets = CF.collect_targets(win.db)
    assert len(targets) >= 2
    expected = [(t.artist, t.album,
                 f"{CF.clean_query(t.artist)} "
                 f"{CF.clean_query(t.album)}".strip())
                for t in targets]
    _setup_itunes_routes(fake_api, expected)
    fake_api["sleep"] = 0.25          # 実行中のCancelを観測できる速度

    dlg = _open_library_tab(win)
    qtbot.mouseClick(dlg.btnCoverFetch, Qt.MouseButton.LeftButton)
    assert win._cover_running
    qtbot.waitUntil(lambda: dlg.btnCoverCancel.isEnabled(),
                    timeout=10000)
    qtbot.waitUntil(lambda: len(fake_api["session"].calls) >= 1,
                    timeout=10000)
    qtbot.mouseClick(dlg.btnCoverCancel, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: not win._cover_running, timeout=30000)

    assert "キャンセル" in dlg.lblCoverStatus.text()
    # 中断しても検品ファイルは出る（仕様: 途中キャンセル時も出力）
    out = os.path.dirname(os.path.abspath(win.settings.path))
    assert os.path.isfile(os.path.join(out, CF.REPORT_HTML))
    assert os.path.isfile(os.path.join(out, CF.REPORT_CSV))

    # --- closeEvent の cancel+join: 実行中に閉じても安全に回収 ---
    fake_api["session"] = None
    fake_api["sleep"] = 0.25
    assert win.start_cover_fetch()
    th = win._cover_thread
    assert th is not None
    win.close()
    assert not th.is_alive()
    assert not getattr(win, "_cover_running", False)
