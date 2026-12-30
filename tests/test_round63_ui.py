"""ラウンド63/64（実機指摘 修正1〜3）の回帰テスト。

1. アルバムジャケットのハートは Internet Radio と同一の
   icons.draw_favorite_heart だけを使う（コピペ版の復活禁止）。
   表示条件 = 「登録済みは常に」「未登録はホバー中のみ」で、
   Albums / Artists / Recently Added / Favorite→Albums の全ビューで
   hover 追跡・leave クリア・viewport 再描画が正しく働く。
2. Settings→Library の進捗バーは不確定モード (0,0) を使わない:
   初期・未稼働・完了後は 0..100/0、稼働中のみ 0..total/value、
   QSS で #232834 トラック + #D4A359 chunk を明示。
3. 同タブの注意書きラベルは複数行でも上下 1px 切れず、進捗中の
   長いアルバム名は 1 行に elide され、ボタン行は潰れない
   （実寸法でクリッピング無しを検証）。

テストは conftest のサンドボックス（demo木・tmp_path）のみ。
実ネットワーク・実音楽ライブラリには触れない。
"""
from __future__ import annotations

import inspect

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QGroupBox, QLabel, QPushButton, QScrollArea

pytestmark = pytest.mark.usefixtures("qapp")

from pure_player.core import cd_drive  # noqa: E402
from pure_player.ui import icons, library_view, radio_view  # noqa: E402
from pure_player.ui.library_view import JacketDelegate  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402

ALL = Qt.ItemDataRole.UserRole + 1
DECOR = Qt.ItemDataRole.DecorationRole


@pytest.fixture()
def win(demo_settings, demo_db, qtbot, monkeypatch):
    """MainWindow over the sandboxed demo library (ui-test recipe)."""
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False),
                    timeout=20000)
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


# ------------------------------------------------------------- helpers
def _rows(page):
    return [page.model.data(page.model.index(i, 0), ALL)
            for i in range(page.model.rowCount())]


def _plain_row(page) -> int:
    """First non-ALL, not-yet-favorited album row. Safe for color
    detection: every demo cover is a CENTERED amber disc (no accent
    pixels at the jacket's upper-right corner), and the vinyl
    placeholder's label sits at the disc center too — the heart
    region stays unambiguous either way."""
    for i, d in enumerate(_rows(page)):
        if (isinstance(d, dict) and int(d.get("id", -1)) >= 0
                and not d.get("favorite")):
            return i
    return -1


def _heart_pix(page, row):
    """Count accent(#D4A359) / outline(#565E6E) pixels inside the
    EXACT painted heart region (heart_geo + small margin)."""
    vp = page.grid.viewport()
    rect = page.grid.visualRect(page.model.index(row, 0))
    hx, hy, hs = JacketDelegate.heart_geo(rect, page._cur_spec())
    img = vp.grab().copy(hx - 4, hy - 4, hs + 8, hs + 8).toImage()
    out = acc = 0
    for y in range(img.height()):
        for x in range(img.width()):
            p = img.pixel(x, y)
            r, g, b = (p >> 16) & 0xFF, (p >> 8) & 0xFF, p & 0xFF
            if abs(r - 0x56) < 32 and abs(g - 0x5E) < 32 \
                    and abs(b - 0x6E) < 36:
                out += 1
            if abs(r - 0xD4) < 36 and abs(g - 0xA3) < 36 \
                    and abs(b - 0x59) < 42:
                acc += 1
    return out, acc


def _send_move(page, pos: QPoint) -> None:
    """Real MouseMove via QApplication.sendEvent — the proven recipe
    in this environment (QTest.mouseMove delivery is unreliable
    offscreen; manual QMouseEvent always reaches the eventFilter)."""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    vp = page.grid.viewport()
    g = vp.mapToGlobal(pos)
    QApplication.sendEvent(vp, QMouseEvent(
        QEvent.Type.MouseMove, pos.toPointF(), g,
        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier))


def _hover(page, row):
    """Real cursor onto the middle of the card; wait until the
    page's hover tracking has ACTUALLY engaged."""
    rect = page.grid.visualRect(page.model.index(row, 0))
    _send_move(page, rect.center())
    for _ in range(50):
        if page.hover_row == row:
            return
        QTest.qWait(20)
    raise AssertionError("hover_row 追跡が効かない")


def _leave(page):
    """Cursor leaves the grid viewport → hover_row must clear."""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication
    vp = page.grid.viewport()
    QApplication.sendEvent(vp, QEvent(QEvent.Type.Leave))
    for _ in range(50):
        if page.hover_row == -1:
            return
        QTest.qWait(20)
    raise AssertionError("leaveEvent で hover_row が消えない")


def _click_at(page, pos: QPoint) -> None:
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication
    vp = page.grid.viewport()
    g = vp.mapToGlobal(pos)
    # press at the heart position IS real cursor movement onto the
    # card too — deliver a move first so hover is engaged, then the
    # press/release pair (real user order).
    _send_move(page, pos)
    QApplication.sendEvent(vp, QMouseEvent(
        QEvent.Type.MouseButtonPress, pos.toPointF(), g,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    QApplication.sendEvent(vp, QMouseEvent(
        QEvent.Type.MouseButtonRelease, pos.toPointF(), g,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier))
    QTest.qWait(80)


# ------------------------------------------------ 1. 単一のheart helper
def test_single_shared_heart_helper_everywhere():
    """radio_view と library_view は同一の icons.draw_favorite_heart
    を呼ぶ。radio 側の独自 _draw_heart は撤去済み、library 側の
    旧ポリゴン版は raise スタブで復活を禁止している。"""
    assert callable(getattr(icons, "draw_favorite_heart", None))
    r_src = inspect.getsource(radio_view)
    assert "icons.draw_favorite_heart" in r_src
    assert "def _draw_heart" not in r_src, \
        "radio_view 側に個別の心臓実装が復活している"
    jd_src = inspect.getsource(library_view.JacketDelegate)
    assert "icons.draw_favorite_heart" in jd_src
    stub = JacketDelegate.__new__(JacketDelegate)
    with pytest.raises(RuntimeError):
        stub._draw_heart(None, 0, 0, 10, None, False)


# --------------------------- 2. 表示条件（未登録=ホバーのみ／登録=常時）
def test_heart_visibility_rules_hover_only_and_always(win, qtbot):
    page = win.pageAlbums
    row = _plain_row(page)
    assert row >= 0, "無ジャケットのdemoアルバムを使う"
    aid = int(_rows(page)[row]["id"])

    # 未登録 + 非ホバー → 表示なし
    out, acc = _heart_pix(page, row)
    assert out == 0 and acc == 0, "未登録カードに常時ハートが出ている"

    # 未登録 + ホバー → アウトラインのみ表示（登録色ではない）
    _hover(page, row)
    out, acc = _heart_pix(page, row)
    assert out >= 10, "ホバー中に未登録ハートが描画されない"
    assert acc == 0

    # ホバーしたまま右上ハートをクリック → 登録できる
    rect = page.grid.visualRect(page.model.index(row, 0))
    hx, hy, hs = JacketDelegate.heart_geo(rect, page._cur_spec())
    _click_at(page, QPoint(hx + hs // 2, hy + hs // 2))
    qtbot.waitUntil(lambda: win.db.is_album_favorite(aid) is True,
                    timeout=5000)

    # カーソルを外す → 登録済みは常時表示（充填琥珀）、アウトライン無し
    _leave(page)
    assert page.hover_row == -1
    out, acc = _heart_pix(page, row)
    assert acc >= 20, "登録済みハートが非ホバーで消えている"

    # 当たり判定の非干渉: ホバー中は再生マーク（右下）も出るが、
    # 再生位置のクリックは favorite を変更しない
    _hover(page, row)
    mx, my, diam = JacketDelegate.mark_geo(rect, page._cur_spec())
    _click_at(page, QPoint(int(mx), int(my)))
    assert win.db.is_album_favorite(aid) is True


def test_hover_tracking_clears_in_every_album_view(win, qtbot):
    """Albums / Artists / Recently Added の各gridで、ホバー時のみ
    未登録ハートが出て leave で消える（4ビュー共通の実装契約）。"""
    win.show_view("albums")
    win.show_view("recent")
    qtbot.waitUntil(lambda: bool(_rows(win.pageRecent)),
                   timeout=10000)
    win.show_view("artists")
    qtbot.waitUntil(lambda: win.pageArtists.artistList.count() > 0,
                    timeout=10000)
    artist = None
    for i in range(win.pageArtists.artistList.count()):
        name = win.pageArtists.artistList.item(i).text()
        if name and name.upper() != "ALL":
            artist = name
            break
    assert artist, "demoにアーティストが居る"
    win.pageArtists._pick(artist)
    qtbot.waitUntil(lambda: bool(_rows(win.pageArtists.gridPage)),
                    timeout=10000)
    pages = [win.pageAlbums, win.pageArtists.gridPage, win.pageRecent]
    for page in pages:
        row = _plain_row(page)
        assert row >= 0
        _leave(page)
        out0, acc0 = _heart_pix(page, row)
        assert out0 == 0 and acc0 == 0, \
            f"{page.objectName()} 非ホバーでハート表示"
        _hover(page, row)
        out1, acc1 = _heart_pix(page, row)
        assert out1 >= 10, f"{page.objectName()} ホバーでハート不出"
        _leave(page)
        out2, acc2 = _heart_pix(page, row)
        assert out2 == 0 and acc2 == 0, \
            f"{page.objectName()} leave後に消えない"


def test_favorite_view_shows_heart_without_hover(win, qtbot):
    """Favorite → Albums のリスト（登録済みだけ）は、カーソル位置
    に関係なく全カード右上に同一ハートが常時表示。"""
    page = win.pageAlbums
    row = _plain_row(page)
    aid = int(_rows(page)[row]["id"])
    # ハートクリックで登録（全ビュー同期の実経路）…
    _hover(page, row)
    rect = page.grid.visualRect(page.model.index(row, 0))
    hx, hy, hs = JacketDelegate.heart_geo(rect, page._cur_spec())
    _click_at(page, QPoint(hx + hs // 2, hy + hs // 2))
    qtbot.waitUntil(lambda: win.db.is_album_favorite(aid) is True,
                    timeout=5000)
    _leave(page)                      # Albums側のカーソルも退避
    # …FavAlbums 側は一度もマウスを入れていない (hover_row=-1) ので
    # 「非ホバーでも常時表示」の検証になる
    win.show_view("fav_albums")
    fav = win.pageFavAlbums
    qtbot.waitUntil(lambda: fav.hover_row == -1
                    and any(d and d.get("id") == aid
                            for d in _rows(fav)), timeout=8000)
    for i, d in enumerate(_rows(fav)):
        if isinstance(d, dict) and d.get("id") == aid:
            out, acc = _heart_pix(fav, i)
            assert acc >= 20, "Favorite一覧の常時ハートが無い"
    win.db.set_album_favorite(aid, False)


# --------------------------------------------- 3. Settings のバー/収まり
def _open_library_tab(w):
    w.open_settings()
    dlg = w._settings_dlg
    for i in range(dlg.tabs.count()):
        if dlg.tabs.tabText(i) == "Library":
            dlg.tabs.setCurrentIndex(i)
            return dlg
    raise AssertionError("Library tab not found")


def _fake_summary(**kw):
    base = {"running": False, "total": 0, "done": 0, "saved": 0,
            "skipped": 0, "unmatched": 0, "label": "",
            "finished": False, "cancelled": False}
    base.update(kw)
    return base


def test_settings_progress_bar_always_determinate(win, qtbot):
    """修正3: 不確定 (0,0) を使わない。初期=0..100/0、稼働=
    0..total/value（valueが増加）、total=0でも(0,0)にしない、
    完了・キャンセル後は未稼働扱いでフラット。"""
    dlg = _open_library_tab(win)
    bar = dlg.coverProgress
    assert (bar.minimum(), bar.maximum(), bar.value()) == (0, 100, 0)
    assert bar.isTextVisible() is False

    # QSSでOS標準青を排除: トラック #232834 + chunk #D4A359
    qss = dlg.styleSheet()
    assert "QProgressBar#coverProgress" in qss
    assert "#232834" in qss
    assert "::chunk" in qss and "#D4A359" in qss

    # 稼働中: 0..total/value。value は進捗で増加（左→右へ伸びる）
    win.cover_summary = lambda: _fake_summary(
        running=True, total=10, done=5, saved=2, unmatched=3)
    dlg._cover_sync()
    assert (bar.minimum(), bar.maximum(), bar.value()) == (0, 10, 5)
    win.cover_summary = lambda: _fake_summary(
        running=True, total=10, done=9, saved=4, unmatched=5)
    dlg._cover_sync()
    assert bar.value() == 9

    # total==0 の稼働でも (0,0) には絶対しない
    win.cover_summary = lambda: _fake_summary(running=True, total=0)
    dlg._cover_sync()
    assert (bar.minimum(), bar.maximum()) != (0, 0)
    assert (bar.minimum(), bar.maximum()) == (0, 100)

    # 完了後 = 未稼働と同じフラット（0..100/0）+ 完了文言
    win.cover_summary = lambda: _fake_summary(
        total=10, done=10, saved=4, unmatched=5, finished=True)
    dlg._cover_sync()
    assert (bar.minimum(), bar.maximum(), bar.value()) == (0, 100, 0)
    assert "完了" in dlg.lblCoverStatus.text()

    # キャンセル後も同様にフラット
    win.cover_summary = lambda: _fake_summary(
        total=10, done=3, saved=1, unmatched=2, finished=True,
        cancelled=True)
    dlg._cover_sync()
    assert (bar.minimum(), bar.maximum(), bar.value()) == (0, 100, 0)
    assert "キャンセル" in dlg.lblCoverStatus.text()


def test_settings_library_tab_scroll_wrapped_no_squeeze(win, qtbot):
    """修正2: 各タブは QScrollArea で包まれ、Library の各要素は
    自身の sizeHint 高さを保つ（縦に潰されない）。"""
    dlg = _open_library_tab(win)
    names = [dlg.tabs.tabText(i)
             for i in range(dlg.tabs.count())]
    for i, nm in enumerate(names):
        assert isinstance(dlg.tabs.widget(i), QScrollArea), nm
    for nm in ("btnCoverFetch", "btnCoverCancel", "btnCoverReport"):
        b = dlg.findChild(QPushButton, nm)
        assert b is not None
        assert b.height() >= b.sizeHint().height(), \
            f"{nm} が縦に潰されている"


def test_settings_note_and_long_status_never_clipped(win, qtbot):
    """修正2: ①注意書きは wordWrap で上下1pxも見切れない
    ②進捗中、長いアルバム名でもステータスは必ず1行（elide）で、
    ボタン下部が見切れない — 全て実寸法で検証。"""
    dlg = _open_library_tab(win)
    dlg.resize(820, 560)
    dlg.show()
    qtbot.wait(300)

    # ① 注意書きラベル: 実widthでword-wrapした実測高さ ≤ 実widget高
    hint = dlg.findChild(QLabel, "cfgDiscogsHint")
    assert hint is not None and hint.wordWrap()
    fm = QFontMetrics(hint.font())
    need = fm.boundingRect(0, 0, hint.width(), 10000,
                           int(Qt.AlignmentFlag.AlignLeft
                               | Qt.TextFlag.TextWordWrap),
                           hint.text()).height()
    assert hint.height() >= need, \
        f"注意書きが上下見切れ: need={need} got={hint.height()}"

    # ② 進捗中 + 非常に長いアルバム名 → 1行に elided
    long_label = "非常に長いアルバム名 Very Long Album Name " * 20
    win.cover_summary = lambda: _fake_summary(
        running=True, total=10, done=5, saved=2, unmatched=3,
        label=long_label)
    dlg._cover_sync()
    lbl = dlg.lblCoverStatus
    assert lbl.wordWrap() is False
    line = lbl.fontMetrics().lineSpacing()
    assert lbl.height() <= line * 2, "ステータスが2行以上に伸びている"
    txt = lbl.text()
    assert long_label not in txt, "長いアルバム名が省略されず折り返す"
    assert "処理中 5 / 10" in txt

    # ボタン3つ: 実高が sizeHint 以上、かつ Album Artwork
    # グループ枠内に完全に収まる（下部見切りの排除）
    box = None
    for gb in dlg.findChildren(QGroupBox):
        if "Album Artwork" in gb.title():
            box = gb
            break
    assert box is not None
    for nm in ("btnCoverFetch", "btnCoverCancel", "btnCoverReport"):
        b = dlg.findChild(QPushButton, nm)
        assert b.height() >= b.sizeHint().height()
        row_w = b.parentWidget()
        assert row_w.height() >= b.height(), \
            f"{nm} を載せる行自体が潰れている"
    # Album Artwork グループ枠自身も縦に潰されていない
    # （= minimumSize 高さを保っている。スクロール担保の実効検証）
    assert box.height() >= box.layout().minimumSize().height()
