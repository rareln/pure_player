"""Albumsスクロール軽量化＋音切れ耐性のガード（docs/ai/TASK.md）。

検証範囲はローカル軽量実行のみ:
    QT_QPA_PLATFORM=offscreen uv run pytest tests/test_albums_scroll_perf.py

1) グリッドの描画パス（data/DecorationRole）に同期I/O・同期デコードが
   残っていないこと。初帧はプレースホルダ、ワーカースレッドでの
   デコード完了後にLRUキャッシュへ格納され、2帧目からはキャッシュ
   ヒットのみで再デコードしないこと。
2) 同一パスの重複リクエスト排除、LRU上限（件数＋バイト予算）、
   存在しないファイルのsentinel処理が機能すること。
3) qt_output のバッファ算出が全サンプルレートで十分な余裕
   （150ms以上）を持ち、leadが操作応答を損なわない範囲であること。
"""
from __future__ import annotations

import inspect
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPixmap

pytestmark = pytest.mark.usefixtures("qapp")


def _wait_until(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _make_cover(tmp_path, name="cover.jpg", side=140, rgb=(220, 30, 30)):
    p = tmp_path / name
    img = QImage(side, side, QImage.Format.Format_RGB32)
    img.fill(QColor(*rgb))
    assert img.save(str(p), "JPG", 95)
    return str(p)


def _album_rows(path, n=1):
    return [{
        "id": 100 + i, "title": f"A{i}", "artist": "X",
        "fmt": "16bit/44.1kHz", "year": "", "genre": "",
        "cover_path": path, "has_cue": 0, "ntracks": 1,
    } for i in range(n)]


def _is_red(pm) -> bool:
    c = pm.toImage().pixelColor(pm.width() // 2, pm.height() // 2)
    return c.red() > 150 and c.green() < 120


DECOR = Qt.ItemDataRole.DecorationRole


def test_grid_defers_decode_then_lru_hit(qapp, tmp_path):
    """初帧=同期デコード無し（プレースホルダ）、完了後はLRUヒット。"""
    from pure_player.ui import library_view as lv

    path = _make_cover(tmp_path)
    model = lv.AlbumModel()
    model.set_rows(_album_rows(path), 64)
    loader = lv.get_cover_loader()
    before = loader.decoded

    # 旧実装ならここで赤ジャケットが「同期デコード済み」で返る。
    # 新しいdata()はディスクへ触れず、プレースホルダだけ返す。
    pm = model.data(model.index(0, 0), DECOR)
    assert not pm.isNull() and not _is_red(pm)

    painted = []
    model.dataChanged.connect(lambda *a: painted.append(a))

    def delivered():
        qapp.processEvents()
        hit, val = lv._cover_get((path, 64))
        return hit and val is not lv._COVER_MISSING

    assert _wait_until(delivered), "worker decode never reached LRU"
    assert painted, "完了時は該当行だけ dataChanged する"
    assert loader.decoded == before + 1

    # 2帧目以降: 純粋なLRUヒット（同一オブジェクト、再デコード0）
    pm2 = model.data(model.index(0, 0), DECOR)
    assert _is_red(pm2)
    assert pm2 is lv.COVER_LRU[(path, 64)]
    assert loader.decoded == before + 1


def test_repeated_queries_decode_exactly_once(qapp, tmp_path):
    """スクロール中の同セル重複問合せは1回だけデコードされる。"""
    from pure_player.ui import library_view as lv

    path = _make_cover(tmp_path, name="dup.jpg")
    model = lv.AlbumModel()
    model.set_rows(_album_rows(path, 3), 48)
    loader = lv.get_cover_loader()
    before = loader.decoded
    for _ in range(30):
        for r in range(3):
            model.data(model.index(r, 0), DECOR)

    def delivered():
        qapp.processEvents()
        return lv._cover_get((path, 48))[0]

    assert _wait_until(delivered)
    assert loader.decoded == before + 1
    assert loader.dropped >= 1  # in-flight排除が実際に発火している


def test_loader_inflight_dedup_and_counters(qapp, tmp_path):
    """in-flightセットで重複requestを止め、hot/coldを区別する。"""
    from pure_player.ui import library_view as lv

    path = _make_cover(tmp_path, name="solo.jpg")
    l2 = lv._CoverLoader()
    l2._decode = lambda p, px: (time.sleep(0.3), None)[1]
    accepted = [l2.request(path, 48, hot=True)]
    accepted += [l2.request(path, 48, hot=True) for _ in range(49)]
    assert sum(1 for a in accepted if a) == 1
    assert l2.dropped == 49
    assert _wait_until(lambda: l2.decoded == 1)


def test_cover_lru_entry_and_byte_caps(tmp_path):
    """LRUは件数とバイト予算の両方で境界される。"""
    from pure_player.ui import library_view as lv

    old_max = lv.COVER_LRU_MAX
    old_bytes = lv.COVER_LRU_BYTES_MAX
    try:
        lv.COVER_LRU_MAX = 8
        for i in range(25):
            pm = QPixmap(64, 64)
            pm.fill(QColor("#123456"))
            lv._cover_put((f"fake-path-{i:02d}", 64), pm)
        assert len(lv.COVER_LRU) <= 8
        assert lv._cover_bytes <= 8 * 64 * 64 * 4

        lv.COVER_LRU_MAX = 1024
        lv.COVER_LRU_BYTES_MAX = 100 * 1024  # 64px約6枚分
        for i in range(30):
            pm = QPixmap(64, 64)
            pm.fill(QColor("#654321"))
            lv._cover_put((f"fake-byte-{i:02d}", 64), pm)
        assert 0 < len(lv.COVER_LRU) < 30
        assert lv._cover_bytes <= 100 * 1024
    finally:
        lv.COVER_LRU_MAX = old_max
        lv.COVER_LRU_BYTES_MAX = old_bytes


def test_missing_path_records_sentinel(qapp, tmp_path):
    """欠損パスはsentinel記録で再リクエスト・再デコードが起きない。"""
    from pure_player.ui import library_view as lv

    missing = str(tmp_path / "absent-cover.jpg")
    model = lv.AlbumModel()
    model.set_rows(_album_rows(missing), 56)
    loader = lv.get_cover_loader()
    before = loader.decoded

    pm = model.data(model.index(0, 0), DECOR)
    assert not pm.isNull() and pm.width() == 56  # プレースホルダ即描画

    def delivered():
        qapp.processEvents()
        hit, val = lv._cover_get((missing, 56))
        return hit and val is lv._COVER_MISSING

    assert _wait_until(delivered)
    assert loader.decoded == before + 1
    for _ in range(10):
        model.data(model.index(0, 0), DECOR)
    assert loader.decoded == before + 1  # sentinelで再読み込みしない


def test_delegate_fonts_built_once(qapp):
    """JacketDelegateのQFont/QFontMetricsは1回だけ生成（見た目は同一）。"""
    from pure_player.ui import library_view as lv
    from pure_player.ui.styles import spec_for

    spec = spec_for(100)
    d = lv.JacketDelegate(spec)
    tools = d._text_tools()
    assert d._text_tools() is tools  # 同一タプル＝再生成ゼロ


def test_sink_buffer_headroom_all_rates():
    """全レートで150ms以上の余裕、上限は応答性を損なわない範囲。"""
    from pure_player.core.backends import qt_output as qo

    rates = (44100, 48000, 88200, 96000, 176400, 192000, 384000)
    for rate in rates:
        for ch in (1, 2):
            nbytes = qo.sink_buffer_bytes(rate, ch)
            ms = 1000.0 * nbytes / (rate * ch * 4)
            assert ms >= 150.0, f"{rate}Hz/{ch}chは{ms:.0f}msしかない"
            assert ms <= 1100.0, "上限が広すぎると停止/シークが遅れる"
    assert nbytes <= qo.BUFFER_MAX_BYTES
    assert 0.30 <= qo.LEAD_SECONDS <= 0.50

    # バックエンドがヘルパーと拡大leadを実際に使うこと
    src = inspect.getsource(qo.QtSinkOutput.open)
    assert "sink_buffer_bytes" in src
    assert "LEAD_SECONDS" in src
    rsrc = inspect.getsource(qo.RemoteSinkOutput.__init__)
    assert "LEAD_SECONDS" in rsrc


def test_pause_resume_suppresses_redundant_sink_calls():
    """pause/resume多重要求でGUI上のsuspend/resume連打を防ぐ。"""
    from pure_player.core.backends.base import OutputDevice
    from pure_player.core.backends.qt_output import QtSinkOutput

    class Stub:
        def __init__(self):
            self.susp = 0
            self.res = 0

        def suspend(self):
            self.susp += 1

        def resume(self):
            self.res += 1

    b = QtSinkOutput(OutputDevice("", "stub", "sink"))
    stub = Stub()
    b.sink = stub
    b.resume()  # 未再生: resume()は呼ばれない
    b.pause()
    b.pause()   # 重複pause無視
    b.resume()
    b.resume()  # 重複resume無視
    assert stub.susp == 1
    assert stub.res == 1
