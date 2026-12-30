"""Phase 5A Job 5A-2: library UI behaviour tests.

1. TrackTable right-click menu keeps the Phase-5A action set
   (Play Now / Add to Queue / Add to Playlist ▸) and must NOT
   expose the removed pure_gain / pure_ripper launch entries —
   the class must not even carry a ``_launch`` helper anymore.
2. The Albums inline track panel's × close button hides the
   panel, clears the grid selection, and scales up with the
   UI scale spec (apply_spec).
3. A left click on the blank grid area (outside any jacket
   card) closes the inline panel; clicking a card re-opens it.
4. Pages built with show_inline=False (Artists-style) have no
   inline panel at all and stay safe on blank clicks / direct
   close_inline() calls.
"""
from dataclasses import replace

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtWidgets import QMenu  # noqa: E402

from pure_player.ui import library_view as lv  # noqa: E402
from pure_player.ui.library_view import (  # noqa: E402
    AlbumGridPage,
    TrackTable,
)
from pure_player.ui.styles import SPECS  # noqa: E402


def _dummy_track():
    return {
        "title": "Dummy Song",
        "performer": "Dummy Artist",
        "album": "Dummy Album",
        "duration": 60,
        "number": 1,
    }


def test_track_table_context_menu_excludes_pure_gain_and_pure_ripper(
        qtbot, monkeypatch):
    table = TrackTable(db=None, settings=None, font_px=13)
    qtbot.addWidget(table)
    table.set_items([_dummy_track()])
    table.selectRow(0)

    made = []

    class _CaptureMenu(QMenu):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

        def exec(self, _pos=None):
            return 0

    monkeypatch.setattr(lv, "QMenu", _CaptureMenu)
    table._menu(QPoint(0, 5))

    assert made, "no context menu was constructed"
    texts = [a.text() for a in made[-1].actions()]
    assert "Play Now" in texts
    assert "Add to Queue" in texts
    assert "Add to Playlist ▸" in texts
    assert "Open in pure_gain" not in texts
    assert "Edit Tags in pure_ripper" not in texts
    assert not hasattr(TrackTable, "_launch")


def test_albums_inline_close_button_hides_panel(qtbot, tmp_path,
                                                demo_db):
    spec = SPECS["100"]
    page = AlbumGridPage(demo_db, spec, "albumsGrid",
                         show_inline=True)
    qtbot.addWidget(page)
    rows = demo_db.albums()
    assert rows, "demo library must contain albums"
    page.load(rows)
    page.resize(1000, 700)
    page.show()
    qtbot.waitExposed(page)

    page.show_album(dict(rows[0]))
    assert page.inline.isVisible()
    assert page.btnInlineClose is not None
    assert page.btnInlineClose.objectName() == \
        "albumsGrid_inlineClose"
    assert page.btnInlineClose.text() == "×"
    assert page.btnInlineClose.isVisible()

    qtbot.mouseClick(page.btnInlineClose,
                     Qt.MouseButton.LeftButton)
    assert not page.inline.isVisible()
    assert not page.grid.selectedIndexes()

    # 200%-class scale: the × button must grow with the spec.
    old_w = page.btnInlineClose.width()
    big = replace(spec, font=26)
    page.apply_spec(big)
    assert page.btnInlineClose.width() > old_w
    page.close()
    qtbot.wait(10)


def test_albums_blank_area_click_closes_inline_panel(qtbot,
                                                     demo_db):
    spec = SPECS["100"]
    page = AlbumGridPage(demo_db, spec, "albumsGrid",
                         show_inline=True)
    qtbot.addWidget(page)
    rows = demo_db.albums()[:2]
    assert rows, "demo library must contain albums"
    page.load(rows)
    page.resize(1200, 900)
    page.show()
    qtbot.waitExposed(page)

    page.show_album(dict(rows[0]))
    assert page.inline.isVisible()

    # blank area: bottom-right of the viewport, far from any card
    vp = page.grid.viewport()
    blank_pos = QPoint(vp.width() - 15, vp.height() - 15)
    assert page._card_at(blank_pos) is None

    qtbot.mouseClick(page.grid.viewport(),
                     Qt.MouseButton.LeftButton, pos=blank_pos)
    assert not page.inline.isVisible()

    # clicking the card body re-opens the inline panel
    card_pos = page.grid.visualRect(page.model.index(0, 0)).center()
    assert page._card_at(card_pos) is not None
    qtbot.mouseClick(page.grid.viewport(),
                     Qt.MouseButton.LeftButton, pos=card_pos)
    assert page.inline.isVisible()
    page.close()
    qtbot.wait(10)


def test_artists_page_without_inline_stays_safe_on_blank_click(
        qtbot, demo_db):
    spec = SPECS["100"]
    page = AlbumGridPage(demo_db, spec, "artistsGrid",
                         show_inline=False)
    qtbot.addWidget(page)
    assert page.inline is None
    assert page.btnInlineClose is None

    rows = demo_db.albums()[:2]
    page.load(rows)
    page.resize(1200, 900)
    page.show()
    qtbot.waitExposed(page)

    vp = page.grid.viewport()
    blank_pos = QPoint(vp.width() - 15, vp.height() - 15)
    qtbot.mouseClick(page.grid.viewport(),
                     Qt.MouseButton.LeftButton, pos=blank_pos)
    page.close_inline()  # must not raise even with no panel
    page.close()
    qtbot.wait(10)
