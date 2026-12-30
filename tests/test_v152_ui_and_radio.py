"""v1.5.2 regression & feature tests covering all 11 UI and Internet Radio
improvements."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPixmap
from PySide6.QtWidgets import QLabel

from pure_player.core import radio as radio_api
from pure_player.core import radio_data
from pure_player.core.dsp_eq import EQState
from pure_player.core.library_db import LibraryDB
from pure_player.ui import radio_view as rv
from pure_player.ui.console_view import ConsoleView
from pure_player.ui.cover_view import CoverView
from pure_player.ui.library_view import (
    ArtistsPage,
    _grid_text_h,
)
from pure_player.ui.styles import global_qss, spec_for


# ------------------------------------------------------------------
# 1. Tighter card bottom margins (Album & Radio cards) across scales
# ------------------------------------------------------------------
def test_card_heights_tightened_without_clipping():
    for mode in ("100", "150", "200"):
        sp = spec_for(mode)
        # Album card: 3 single-line elided rows
        th = _grid_text_h(sp)
        card_h = sp.cover + th
        px = sp.cover - 20
        last_baseline = 14 + px + sp.font * 3 + 9
        card_bottom = card_h - 4
        # Descender room >= 8px, and bottom gap stays compact (<= 22px)
        gap = card_bottom - last_baseline
        assert 8 <= gap <= 22, (mode, gap)

        # Radio card: 2 single-line elided rows
        dlg = rv.StationCardDelegate(sp, None)
        r_h = dlg.sizeHint(None, None).height()
        r_last_base = 10 + px + 4 + sp.font * 2 + 4
        r_gap = (r_h - 4) - r_last_base
        assert 8 <= r_gap <= 22, (mode, r_gap)
        # Radio card (2 lines) must be noticeably shorter than Album card (3 lines)
        assert r_h < card_h


# ------------------------------------------------------------------
# 2. Artists page left-pane Artist banner matching right Albums banner
# ------------------------------------------------------------------
def test_artists_page_left_artist_banner_matches_albums(demo_db, qtbot):
    sp = spec_for("100")
    page = ArtistsPage(demo_db, sp)
    qtbot.addWidget(page)
    page.resize(1200, 700)
    page.show()
    page.load()
    qtbot.wait(50)

    assert page.artistBanner.height() == page.banner.height()
    assert page.artistBanner.property("cls") == page.banner.property("cls")
    ahead = page.artistBanner.findChild(QLabel, "artistLeftBannerHead")
    assert ahead is not None and ahead.text() == "Artist"

    # Select artists -> left banner always matches selected artist name
    assert page.artistList.count() >= 1
    for idx in range(min(2, page.artistList.count())):
        want = page.artistList.item(idx).text()
        page.artistList.setCurrentRow(idx)
        qtbot.wait(30)
        assert page.artistBannerTitle.text() == want

    # Stylesheet applies identical ACCENT / bold / font-size to both titles
    qss = global_qss(sp)
    assert "QLabel#artistBannerTitle, QLabel#artistLeftBannerTitle" in qss
    page.close()


# ------------------------------------------------------------------
# 3. Internet Radio: Local button + OS locale detection
# ------------------------------------------------------------------
def test_radio_local_tab_uses_os_locale(tmp_path, qtbot, monkeypatch):
    monkeypatch.setattr(rv, "detect_local_country", lambda: "BR")
    db = LibraryDB(str(tmp_path / "loc.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    try:
        assert page.tabs["jp"].text() == "Local"
        assert page._local_cc == "BR"
        page._rebuild_pool()
        page._set_tab("jp")
        rows = [page.model.row_dict(i)
                for i in range(page.model.rowCount())]
        assert rows, "Brazil preset (1.FM Love Classics) should appear"
        assert all((r.get("cc") or "").upper() == "BR" for r in rows)
    finally:
        page.shutdown()
        page.close()


# ------------------------------------------------------------------
# 4. Internet Radio inline close button + blank-area click to close
# ------------------------------------------------------------------
def test_radio_inline_close_button_and_blank_click(tmp_path, qtbot):
    db = LibraryDB(str(tmp_path / "inline.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    page.resize(1200, 800)
    page.show()
    try:
        page.refresh()
        qtbot.wait(50)
        assert page.model.rowCount() > 0
        st = page.model.row_dict(0)
        page.show_station(st)
        assert page.inline.isVisible()

        # 1) Close via top-right × button
        assert page.btnInlineClose.objectName() == "radioInlineClose"
        qtbot.mouseClick(page.btnInlineClose, Qt.MouseButton.LeftButton)
        assert not page.inline.isVisible()

        # 2) Reopen, then close by clicking blank area in grid viewport
        page.show_station(st)
        assert page.inline.isVisible()
        vp = page.grid.viewport()
        # Pick bottom-right corner below/outside all cards
        blank = QPoint(vp.width() - 5, vp.height() - 5)
        if page.grid.indexAt(blank).isValid():
            # Force narrow 1-row pool so bottom of viewport is guaranteed blank
            page.model.set_rows([st], page.spec.cover)
            qtbot.wait(20)
            blank = QPoint(vp.width() - 5, vp.height() - 5)
        assert not page.grid.indexAt(blank).isValid()
        ev = QMouseEvent(
            QEvent.Type.MouseButtonPress, blank, blank,
            Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier)
        page.eventFilter(vp, ev)
        assert not page.inline.isVisible()
    finally:
        page.shutdown()
        page.close()


# ------------------------------------------------------------------
# 5. Internet Radio: hit rate, FLAC/high-bitrate, presets & TuneIn
# ------------------------------------------------------------------
def test_radio_presets_and_flac_high_bitrate_detection():
    presets = radio_data.preset_stations()
    names = [s.name.lower() for s in presets]
    assert any("love classics" in n for n in names)
    assert any("booty fm" in n for n in names)
    # FLAC stations include new verified lossless additions
    flac_count = sum(1 for s in presets if s.has_flac())
    assert flac_count >= 10

    # Ogg-FLAC (codec=OGG, 1411k) and HLS-FLAC are recognized as FLAC
    ogg_flac = radio_data.row_to_station({
        "stationuuid": "u1",
        "name": "Pure Lounge Radio FLAC",
        "url_resolved": "https://mscp4.live-streams.nl:8142/lounge.ogg",
        "codec": "OGG",
        "bitrate": 1411,
    })
    assert ogg_flac.has_flac()
    assert ogg_flac.quality_badge() == "FLAC"

    # bps-misreported bitrate (320000 -> 320 kbps) normalized cleanly
    bps_row = radio_data.row_to_station({
        "stationuuid": "u2",
        "name": "Soma FM Groove Salad 320K",
        "url_resolved": "https://hls.somafm.com/320k/program.m3u8",
        "codec": "MP4",
        "bitrate": 320000,
    })
    assert bps_row.streams[0].bitrate_kbps == 320


def test_radio_broad_search_core_global_and_tunein_fallback(monkeypatch):
    rb_calls: list[str] = []

    def fake_api_get(path_qs, timeout=12.0):
        rb_calls.append(path_qs)
        if "name=Love+Classics" in path_qs and "countrycode=" not in path_qs:
            return [{
                "stationuuid": "rb-lc",
                "name": "1.FM - Love Classics Radio",
                "url_resolved": "https://strmreg.1.fm/loveclassics_mobile_mp3",
                "codec": "MP3",
                "bitrate": 256,
                "country": "Switzerland",
                "countrycode": "CH",
            }]
        return []

    monkeypatch.setattr(radio_api, "_api_get", fake_api_get)
    out = radio_api.search_stations_broad(
        "Love Classics Radio Brazil", limit=20, cc="BR")
    assert any(r["stationuuid"] == "rb-lc" for r in out)

    # TuneIn OPML station parser excludes podcasts ('p...') & upgrades logoq->logog
    sample_opml = """<?xml version="1.0" encoding="UTF-8"?>
    <opml version="1"><body>
      <outline type="audio" item="station" guide_id="s8138"
        text="Shonan Beach FM" subtext="Jazz"
        bitrate="128" formats="mp3"
        image="http://cdn-profiles.tunein.com/s8138/images/logoq.png?t=1"
        URL="https://opml.radiotime.com/Tune.ashx?id=s8138"/>
      <outline type="audio" item="topic" guide_id="p999"
        text="Some Podcast" bitrate="64" formats="mp3"
        image="http://cdn-profiles.tunein.com/p999/images/logoq.png"
        URL="https://opml.radiotime.com/Tune.ashx?id=p999"/>
    </body></opml>"""
    parsed = radio_api._parse_tunein_stations(sample_opml)
    assert len(parsed) == 1
    assert parsed[0]["guide_id"] == "s8138"
    assert "/images/logog.png" in parsed[0]["logo"]


# ------------------------------------------------------------------
# 6. Internet Radio: crisp HQ logo URL upgrade, manifest & just-fit
# ------------------------------------------------------------------
def test_radio_logo_hq_upgrade_manifest_and_just_fit(tmp_path, monkeypatch):
    # TuneIn logoq -> logog (600x600) + NRJ embedded proxy extraction
    assert "/images/logog.png" in rv._upgrade_logo_url(
        "http://cdn-profiles.tunein.com/s1/images/logoq.png?t=2")
    nrj = ("https://img.nrj.fr/abc=/80x80/"
           "https%3A%2F%2Fplayers.nrjaudio.fm%2F640x640%2Flogo.png")
    cands = rv.logo_candidates({"favicon": nrj})
    assert cands[0] == "https://players.nrjaudio.fm/640x640/logo.png"

    # Web App Manifest parsing picks largest square raster first
    html = '<head><link rel="manifest" href="/app.webmanifest"></head>'
    murl = rv.homepage_manifest_url(html, "https://radio.example/")
    assert murl == "https://radio.example/app.webmanifest"
    mjson = ('{"icons": ['
             '{"src": "/i192.png", "sizes": "192x192", "type": "image/png"},'
             '{"src": "/i512.png", "sizes": "512x512", "type": "image/png"},'
             '{"src": "/vec.svg", "sizes": "any", "type": "image/svg+xml"}]}')
    micons = rv.manifest_icon_links(mjson, murl)
    assert micons == [
        "https://radio.example/i512.png",
        "https://radio.example/i192.png",
    ]

    # Just-fit: high-res near-square (300x260, aspect 1.15) fills 200x200 edge-to-edge
    cache = tmp_path / "logos"
    cache.mkdir()
    monkeypatch.setattr(rv, "logo_cache_dir", lambda: str(cache))
    rv._LOGO_PIX.clear()
    url = "https://hq.example/squareish.png"
    img = QImage(300, 260, QImage.Format.Format_RGB32)
    img.fill(QColor("#D4A359"))
    assert img.save(rv._logo_file(url), "PNG")
    pm = rv.logo_pixmap({"logo_resolved": url}, 200)
    assert pm is not None and (pm.width(), pm.height()) == (200, 200)
    out_img = pm.toImage()
    # All corners filled (no black letterbox stripes)
    for x, y in ((2, 2), (197, 2), (2, 197), (197, 197)):
        assert out_img.pixelColor(x, y).alpha() == 255
        assert out_img.pixelColor(x, y).red() > 150


# ------------------------------------------------------------------
# 7 & 8. Regions no separators (macOS gap fix) & hover-only combos
# ------------------------------------------------------------------
def test_radio_regions_no_separators_and_hover_only_combos(tmp_path, qtbot):
    db = LibraryDB(str(tmp_path / "combo.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    page.show()
    try:
        # No None / separator items in REGIONS or comboRegion
        assert all(val is not None for _lbl, val in rv.REGIONS)
        labels = [page.comboRegion.itemText(i)
                  for i in range(page.comboRegion.count())]
        assert "" not in labels
        idx_all = labels.index("All Regions")
        assert labels[idx_all + 1] == "Japan"
        idx_af = labels.index("Africa")
        assert labels[idx_af + 1] == "Japan"

        # Combos use NoFocus and clear WA_UnderMouse on hidePopup
        for combo in (page.comboRegion, page.comboGenre, page.comboQuality):
            assert combo.focusPolicy() == Qt.FocusPolicy.NoFocus
            combo.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
            combo.hidePopup()
            qtbot.wait(20)
            assert not combo.hasFocus()
    finally:
        page.shutdown()
        page.close()


# ------------------------------------------------------------------
# 9. COVER VIEW: descender headroom, Title->Album->Artist, format-only
# ------------------------------------------------------------------
def test_cover_view_order_descender_and_format_only(qtbot):
    class _DummyPlayer:
        def is_audible(self):
            return False

        def spectrum(self):
            return [0.0] * 96

    sp = spec_for("100")
    cv = CoverView(_DummyPlayer())
    qtbot.addWidget(cv)
    cv.resize(1400, 900)
    cv.apply_spec(sp)
    cv.set_track(
        "Playing Long Song With g y p j",
        "The Great Gig Album gypj",
        "Singing Artist gypj",
        "WAV 16bit/44.1kHz Stereo",
        "CoreAudio",
    )
    cv.show()
    qtbot.wait(50)

    # Order top-to-bottom: Title -> Album -> Artist
    assert cv.lblTitle.y() < cv.lblAlbum.y() < cv.lblArtist.y()

    # Maximum height leaves descender headroom beyond bare 2*lineSpacing
    for lbl in (cv.lblTitle, cv.lblAlbum, cv.lblArtist):
        fm = lbl.fontMetrics()
        assert lbl.maximumHeight() >= 2 * fm.lineSpacing() + fm.descent()

    # Format pill shows format ONLY (no 'IN ', no arrow, no 'OUT ...')
    assert cv.badgeIn.text() == "WAV 16bit/44.1kHz Stereo"
    assert not cv.badgeOut.isVisible()
    arrow = cv.findChild(QLabel, "coverPathArrow")
    assert arrow is None or not arrow.isVisible()

    # v1.5.2 round-2: Title must align cleanly on the same left vertical line
    # as Album & Artist (no Qt auto-indent shift from non-zero bottom padding)
    for lbl in (cv.lblTitle, cv.lblAlbum, cv.lblArtist):
        assert lbl.indent() == 0
        assert lbl.margin() == 0
    cv.set_track(
        "Playing Song", "Pink Floyd", "The Great Gig",
        "WAV 16bit/44.1kHz Stereo", "CoreAudio",
    )
    qtbot.wait(30)

    def _first_ink_x(lbl: QLabel) -> int:
        im = lbl.grab().toImage()
        best = 9999
        for y in range(im.height()):
            for x in range(min(80, im.width())):
                c = im.pixelColor(x, y)
                if c.red() > 80 or c.green() > 80 or c.blue() > 80:
                    if x < best:
                        best = x
                    break
        return best

    tx = _first_ink_x(cv.lblTitle)
    lx = _first_ink_x(cv.lblAlbum)
    ax = _first_ink_x(cv.lblArtist)
    assert max(tx, lx, ax) - min(tx, lx, ax) <= 1, (tx, lx, ax)

    # Round-3 optical alignment check: 42px 'O' vs 18/24px 'A' ("One Step Closer" / "Asia")
    cv.set_track(
        "One Step Closer", "Asia", "Asia",
        "WAV 24bit/44.1kHz Stereo", "PipeWire",
    )
    qtbot.wait(30)
    tx2 = _first_ink_x(cv.lblTitle)
    lx2 = _first_ink_x(cv.lblAlbum)
    ax2 = _first_ink_x(cv.lblArtist)
    assert max(tx2, lx2, ax2) - min(tx2, lx2, ax2) <= 1, (tx2, lx2, ax2)
    cv.close()


def test_macos_detect_local_country_handles_region_override_and_tz(monkeypatch):
    monkeypatch.setattr(rv.sys, "platform", "darwin")

    # 1) macOS English UI + Japan Region -> AppleLocale = 'en_US@rg=jpzzzz'
    monkeypatch.setattr(rv, "_read_macos_apple_locale",
                        lambda: "en_US@rg=jpzzzz")
    assert rv.detect_local_country() == "JP"

    # 2) macOS standard Japanese locale -> 'ja_JP'
    monkeypatch.setattr(rv, "_read_macos_apple_locale", lambda: "ja_JP")
    assert rv.detect_local_country() == "JP"

    # 3) macOS English UI + Japan region -> 'en_JP'
    monkeypatch.setattr(rv, "_read_macos_apple_locale", lambda: "en_JP")
    assert rv.detect_local_country() == "JP"

    # 4) macOS default 'en_US' with Tokyo timezone -> 'JP'
    monkeypatch.setattr(rv, "_read_macos_apple_locale", lambda: "en_US")
    monkeypatch.setattr(rv.os.path, "realpath",
                        lambda p: "/var/db/timezone/zoneinfo/Asia/Tokyo")
    assert rv.detect_local_country() == "JP"

    # 5) Genuine US macOS ('en_US' + America/Los_Angeles) -> 'US'
    monkeypatch.setattr(rv, "_read_macos_apple_locale", lambda: "en_US")
    monkeypatch.setattr(
        rv.os.path, "realpath",
        lambda p: "/var/db/timezone/zoneinfo/America/Los_Angeles")
    assert rv.detect_local_country() == "US"


def test_radio_combo_popups_wide_enough_for_longest_item(tmp_path, qtbot):
    db = LibraryDB(str(tmp_path / "pop.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    page.resize(1400, 820)
    page.show()
    qtbot.wait(30)
    try:
        for combo in (page.comboRegion, page.comboGenre, page.comboQuality):
            fm = combo.view().fontMetrics()
            max_txt = max(
                (fm.horizontalAdvance(combo.itemText(i))
                 for i in range(combo.count())),
                default=0,
            )
            combo.showPopup()
            qtbot.wait(20)
            assert combo.view().textElideMode() == Qt.TextElideMode.ElideNone
            assert combo.view().minimumWidth() >= max_txt + 48
            box = combo.view().window()
            if box is not None and box is not page.window():
                assert box.width() >= max_txt + 48
            combo.hidePopup()
            qtbot.wait(10)
    finally:
        page.shutdown()
        page.close()


# ------------------------------------------------------------------
# 10 & 11. EQUALIZER: 2x left-aligned art & fixed centerline
# ------------------------------------------------------------------
def test_equalizer_large_left_art_and_fixed_centerline(qtbot):
    sp = spec_for("100")
    cv = ConsoleView(EQState(), sp)
    qtbot.addWidget(cv)
    cv.setStyleSheet(global_qss(sp))
    cv.resize(1600, 800)
    cv.show()
    qtbot.wait(50)

    # Art is ~2x previous thumbnail (~136px at 100%) and left-aligned
    pix = QPixmap(300, 300)
    pix.fill(QColor("#D4A359"))
    cv.set_now("Track", "Album", "Artist", "WAV 16bit/44.1kHz", pix)
    qtbot.wait(20)
    assert cv.art.width() >= 128 and cv.art.height() >= 128
    assert bool(cv.art.alignment() & Qt.AlignmentFlag.AlignLeft)
    # Left edge sits at left pane's inner margin (not centered)
    assert cv.art.x() < 30

    # Centerline stays 100% fixed across Parametric <-> Graphic switches
    for w in (1360, 1600, 1920):
        cv.resize(w, 800)
        qtbot.wait(30)
        cv.eq._set_mode("parametric")
        qtbot.wait(20)
        p_left = cv.leftPane.width()
        p_rx = cv.rightPane.x()
        cv.eq._set_mode("graphic")
        qtbot.wait(20)
        g_left = cv.leftPane.width()
        g_rx = cv.rightPane.x()
        assert p_left == g_left, (w, p_left, g_left)
        assert p_rx == g_rx, (w, p_rx, g_rx)
    cv.close()
