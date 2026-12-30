"""Phase 5B Job 5B-3: radio search fallbacks, logo upscale caps,
homepage icon extraction and the low-res → HQ upgrade chain.

Fully offline: every network entry point (radio._api_get,
radio_view._url_open) is monkeypatched per test.  GUI tests always
addWidget() the page and shut it down in finally so the offscreen
run never crashes on teardown."""
from __future__ import annotations

import urllib.parse

from pure_player.core import radio as radio_api
from pure_player.core.library_db import LibraryDB
from pure_player.ui import radio_view as rv
from pure_player.ui.styles import spec_for


# ------------------------------------------------------------------
# helpers
# ------------------------------------------------------------------
def _row(uuid: str) -> dict:
    """One plausible radio-browser API row (all _ROW_FIELDS set)."""
    return {
        "stationuuid": uuid,
        "name": "Station " + uuid,
        "url_resolved": "http://s.example/" + uuid,
        "url": "",
        "homepage": "",
        "favicon": "",
        "tags": "",
        "country": "",
        "countrycode": "",
        "codec": "",
        "bitrate": 0,
        "clickcount": 0,
    }


def _qs(path_qs: str) -> dict:
    """parse_qs over the 'search?...' fragment _api_get receives."""
    return urllib.parse.parse_qs(path_qs.split("?", 1)[1])


def _make_png(path, side: int) -> bytes:
    """Solid red PNG of side×side px written to `path`; bytes back."""
    from PySide6.QtGui import QColor, QImage
    img = QImage(side, side, QImage.Format.Format_RGB32)
    img.fill(QColor("red"))
    assert img.save(str(path), "PNG")
    with open(str(path), "rb") as fh:
        return fh.read()


class _Headers:
    def __init__(self, ct: str):
        self._ct = ct

    def get_content_type(self) -> str:
        return self._ct


class _Resp:
    """Minimal urlopen-response stand-in (chunked reads)."""

    def __init__(self, ct: str, chunks):
        self.headers = _Headers(ct)
        self._chunks = list(chunks)

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, n: int = -1) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""


def _pool_row(sid: str, **kw) -> dict:
    """A Station.to_dict()-shaped pool row with sane defaults."""
    row = {
        "sid": sid,
        "name": kw.pop("name", "Station " + sid),
        "country": kw.pop("country", ""),
        "cc": kw.pop("cc", ""),
        "genres": kw.pop("genres", ""),
        "description": kw.pop("description", ""),
        "logo_url": kw.pop("logo_url", ""),
        "homepage": kw.pop("homepage", ""),
        "category": kw.pop("category", "world"),
        "api_uuid": kw.pop("api_uuid", ""),
        "streams": kw.pop("streams", []),
    }
    row.update(kw)
    return row


# ------------------------------------------------------------------
# 1. search_rows countrycode + search_stations_broad fallback chain
# ------------------------------------------------------------------
def test_radio_search_uses_countrycode_and_broad_fallback(
        monkeypatch):
    paths: list[str] = []
    batches = [
        [],                                   # search_rows probe
        [_row("a"), _row("b"), _row("c")],   # name=J-WAVE
        [_row("b"), _row("d"), _row("e")],   # name=J+WAVE
        [_row("e"), _row("f")],              # tag=j-wave
    ]
    calls = {"n": 0}

    def fake_api_get(path_qs, timeout=12.0):
        paths.append(path_qs)
        i = calls["n"]
        calls["n"] += 1
        return batches[i] if i < len(batches) else []

    monkeypatch.setattr(radio_api, "_api_get", fake_api_get)

    # --- search_rows: countrycode=JP (never cc=JP), limit=100 -----
    rows = radio_api.search_rows("J-WAVE", cc="jp")
    assert rows == []
    assert len(paths) == 1
    q = _qs(paths[0])
    assert q.get("countrycode") == ["JP"]
    assert q.get("limit") == ["100"]
    assert "cc" not in q

    # --- search_stations_broad: name → symbol-normalised → tag ----
    out = radio_api.search_stations_broad(
        "J-WAVE", limit=50, cc="jp")
    assert len(paths) == 4
    q0 = _qs(paths[1])
    assert q0.get("name") == ["J-WAVE"]
    assert q0.get("countrycode") == ["JP"]
    assert q0.get("limit") == ["50"]
    assert "cc" not in q0
    # symbol normalisation: '-' → ' ' → quote_plus 'J+WAVE'
    assert _qs(paths[2]).get("name") == ["J WAVE"]
    assert "name=J+WAVE" in paths[2]
    # scarce results (< 15) trigger the tag probe
    assert _qs(paths[3]).get("tag") == ["j-wave"]
    # merged, duplicate stationuuid removed, priority order kept
    uuids = [r["stationuuid"] for r in out]
    assert uuids == ["a", "b", "c", "d", "e", "f"]
    assert len(set(uuids)) == len(uuids)


# ------------------------------------------------------------------
# 2. logo_pixmap caps the upscale of a tiny cached source
# ------------------------------------------------------------------
def test_logo_pixmap_caps_upscale_for_tiny_source(
        tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    if QApplication.instance() is None:
        QApplication([])

    cache = tmp_path / "logos"
    cache.mkdir()
    monkeypatch.setattr(rv, "logo_cache_dir", lambda: str(cache))
    rv._LOGO_PIX.clear()

    # --- 40×40 source: outer canvas 200×200, red core ≤ 60px ------
    tiny_url = "https://tiny.example/logo.png"
    assert _make_png(rv._logo_file(tiny_url), 40)
    pm = rv.logo_pixmap({"logo_resolved": tiny_url}, 200)
    assert pm is not None
    assert (pm.width(), pm.height()) == (200, 200)
    img = pm.toImage()
    # the corners stay transparent — the tiny icon is NOT smeared
    assert img.pixelColor(5, 5).alpha() == 0
    assert img.pixelColor(194, 194).alpha() == 0
    # sharp centred core: int(round(40 * 1.5)) = 60 px (±2 tolerance)
    want = int(round(40 * rv.LOGO_MAX_UPSCALE))
    assert want == 60
    got = 0
    for x in range(200):
        c = img.pixelColor(x, 100)
        if c.alpha() > 100 and c.red() > 100:
            got += 1
    assert abs(got - want) <= 2
    centre = img.pixelColor(100, 100)
    assert centre.alpha() > 200 and centre.red() > 150

    # --- 256×256 source: fills the whole 200×200 canvas -----------
    big_url = "https://big.example/logo.png"
    assert _make_png(rv._logo_file(big_url), 256)
    pm2 = rv.logo_pixmap({"logo_resolved": big_url}, 200)
    assert (pm2.width(), pm2.height()) == (200, 200)
    im2 = pm2.toImage()
    for x, y in ((5, 5), (100, 100), (194, 194)):
        c = im2.pixelColor(x, y)
        assert c.alpha() == 255
        assert c.red() > 150


# ------------------------------------------------------------------
# 3. homepage_icon_links ordering / caps / SVG exclusion
# ------------------------------------------------------------------
def test_homepage_icon_links_extracts_twitter_and_tile_after_og():
    base = "https://jwave.example/"
    html = """<html><head>
<link rel="apple-touch-icon" sizes="180x180" href="/apple.png">
<link rel="icon" sizes="32x32" href="/fav32.png">
<link rel="icon" sizes="64x64" href="/fav64.png">
<link rel="icon" sizes="128x128" href="/fav128.png">
<link rel="icon" sizes="96x96" href="/fav96.png">
<link rel="icon" sizes="48x48" href="/fav48.png">
<link rel="icon" type="image/svg+xml" href="/icon.svg">
<link rel="apple-touch-icon" href="/apple.svg">
<meta property="og:image" content="/og.png">
<meta name="twitter:image" content="/tw.png">
<meta name="msapplication-TileImage" content="/tile.png">
<meta name="twitter:image" content="/tw2.png">
<meta name="msapplication-TileImage" content="/tile2.png">
</head><body></body></html>"""
    out = rv.homepage_icon_links(html, base)
    assert rv.HOME_ICON_MAX == 8
    # 11 valid candidates declared → capped at HOME_ICON_MAX
    assert len(out) == 8
    # apple-touch-icon first, then sized icons largest-first
    assert out[0] == base + "apple.png"
    assert [u[len(base):] for u in out[1:6]] == [
        "fav128.png", "fav96.png", "fav64.png", "fav48.png",
        "fav32.png"]
    # og:image before twitter:image / msapplication-TileImage
    assert out[6] == base + "og.png"
    assert out[7] == base + "tw.png"
    # SVG payloads never survive
    assert not any(".svg" in u for u in out)


# ------------------------------------------------------------------
# 4. 48×48 favicon auto-upgrades to the 180×180 homepage icon
# ------------------------------------------------------------------
def test_low_res_logo_upgrades_to_hq_from_homepage(
        qtbot, tmp_path, monkeypatch):
    cache = tmp_path / "logos"
    cache.mkdir()
    monkeypatch.setattr(rv, "logo_cache_dir", lambda: str(cache))
    rv._LOGO_PIX.clear()

    fav_url = "https://jwave.example/favicon.png"
    hq_url = "https://jwave.example/hq180.png"
    home_url = "https://jwave.example/"

    png48 = _make_png(tmp_path / "f48.png", 48)
    png180 = _make_png(tmp_path / "f180.png", 180)
    html = (
        "<html><head>"
        '<link rel="apple-touch-icon" sizes="180x180" '
        f'href="{hq_url}">'
        "</head><body></body></html>").encode()

    def fake_open(req, timeout=0.0):
        u = req.full_url
        if u == fav_url:
            return _Resp("image/png", [png48])
        if u == home_url:
            return _Resp("text/html", [html])
        if u == hq_url:
            return _Resp("image/png", [png180])
        raise OSError("unexpected url: " + u)

    monkeypatch.setattr(rv, "_url_open", fake_open)

    db = LibraryDB(str(tmp_path / "p5b.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    try:
        row = _pool_row(
            "jw-hq", name="J-WAVE", cc="JP", country="Japan",
            homepage=home_url, category="jp", favicon=fav_url)
        page._pool = [row]
        page._start_logos(page._pool)
        # favicon (48 < LOGO_HQ_SIDE) resolves first, then the
        # homepage probe discovers the 180×180 apple-touch-icon
        # and the chain upgrades logo_resolved to it automatically.
        qtbot.waitUntil(
            lambda: (page._find_row("jw-hq") or {}).get(
                "logo_resolved") == hq_url,
            timeout=10000)
        final = page._find_row("jw-hq")
        assert final["logo_resolved"] == hq_url
        assert rv.logo_cached_side(hq_url) == 180
        assert rv.logo_cached_side(fav_url) == 48
    finally:
        page.shutdown()
        page.close()


# ------------------------------------------------------------------
# 5. _start_logos has NO 200-row cap (220 dummy stations)
# ------------------------------------------------------------------
def test_start_logos_processes_beyond_200_stations(
        qtbot, tmp_path, monkeypatch):
    db = LibraryDB(str(tmp_path / "p5c.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    try:
        rows = [
            _pool_row(f"s{i}", name=f"Station {i}",
                      favicon=f"https://st{i}.example/f.png")
            for i in range(220)
        ]
        page._pool = rows
        # queue-only check: the pump itself must not run
        monkeypatch.setattr(page, "_pump_logos", lambda: None)
        page._start_logos(page._pool)
        q = set(page._logo_q)
        # the old rows[:200] cap is gone: station 201+ enqueued too
        assert "s200" in q
        assert "s205" in q
        assert "s219" in q
        assert len(page._logo_q) == 220
    finally:
        page.shutdown()
        page.close()


# ------------------------------------------------------------------
# 6. _visible() fuzzy matching + 2-char query → broad API search
# ------------------------------------------------------------------
def test_radio_visible_and_two_char_api_search(
        qtbot, tmp_path, monkeypatch):
    db = LibraryDB(str(tmp_path / "p5d.db"))
    page = rv.RadioPage(db, spec_for("100"))
    qtbot.addWidget(page)
    try:
        row = _pool_row(
            "jw", name="J-WAVE", cc="JP", country="Japan",
            genres="Hits", description="Tokyo hits music station",
            category="jp")
        page._pool = [row]

        # ① symbol-free / spaced / description-word queries all hit
        for query in ("jwave", "j wave", "tokyo"):
            page.editSearch.setText(query)
            vis = page._visible()
            assert any(p["sid"] == "jw" for p in vis), query

        # ② a 2-char query ("FM") triggers the broad API search
        called: list[tuple] = []

        def fake_broad(query, limit=100, cc=""):
            called.append((query, limit, cc))
            return []

        monkeypatch.setattr(radio_api, "search_stations_broad",
                            fake_broad)
        page.editSearch.setText("FM")
        page._do_filter()
        qtbot.waitUntil(lambda: bool(called), timeout=5000)
        assert called[0][0] == "FM"
    finally:
        page.shutdown()
        page.close()
