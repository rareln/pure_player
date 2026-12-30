"""r-safety unit tests: the Qt-free (urllib + daemon job-queue)
logo fetcher, the None-tolerant API-row trimmer, and the
search-state / lock regressions.  Fully offline: no external
network, no mirrors — responses are local stand-ins injected
through the module's single opener entry point."""
from __future__ import annotations

import inspect
import threading

import pytest

from pure_player.core import radio
from pure_player.core.library_db import LibraryDB

# conftest stubs server() on the module; bind the REAL function at
# import time (before the autouse fixture runs) so the threading
# regression below can exercise it.
from pure_player.core.radio import server as REAL_SERVER


def _tmpdb(tmp_path):
    return LibraryDB(str(tmp_path / "safety.db"))


@pytest.fixture
def page(tmp_path, qtbot):
    from pure_player.ui import radio_view as rv
    from pure_player.ui.styles import spec_for
    pg = rv.RadioPage(_tmpdb(tmp_path), spec_for("100"))
    qtbot.addWidget(pg)
    yield pg


class _Headers:
    def __init__(self, ct: str):
        self._ct = ct

    def get_content_type(self) -> str:
        return self._ct


class _Resp:
    """Minimal urlopen-response stand-in (chunked reads)."""

    def __init__(self, ct: str = "image/png", chunks=None,
                 repeat: bytes | None = None):
        self.headers = _Headers(ct)
        self._chunks = list(chunks or [])
        self._repeat = repeat
        self.reads = 0

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def read(self, n: int) -> bytes:
        self.reads += 1
        if self._chunks:
            return self._chunks.pop(0)
        if self._repeat:
            return self._repeat
        return b""


# ------------------------------------------------------ URL scheme
def test_non_http_urls_skipped_without_network(page, monkeypatch):
    from pure_player.ui import radio_view as rv
    hits = []

    def boom(req, timeout):
        hits.append(req)
        raise AssertionError("_url_open must not be called")

    monkeypatch.setattr(rv, "_url_open", boom)
    for bad in ("file:///etc/passwd", "ftp://x.example/logo.png",
                "javascript:alert(1)", "data:image/png;base64,AAAA",
                "mailto:x@example.com", "", None, 123):
        assert page._fetch_logo_bytes(bad) is None
    assert hits == []
    # case-insensitive scheme acceptance for real URLs
    assert rv._http_url_ok("HTTP://Example.COM/a.png")
    assert rv._http_url_ok("https://x.example/logo")


# ------------------------------------------------- size hard cap
def test_oversized_response_aborted_and_discarded(page,
                                                  monkeypatch):
    from pure_player.ui import radio_view as rv
    resp = _Resp(repeat=b"x" * rv.LOGO_CHUNK)
    monkeypatch.setattr(rv, "_url_open",
                        lambda req, timeout: resp)
    # never returned: the transfer is cut as soon as 1.5 MiB is
    # crossed, so no memory spike from huge files / stream URLs
    assert page._fetch_logo_bytes("https://x.example/big.png") \
        is None
    assert resp.reads == rv.LOGO_MAX_BYTES // rv.LOGO_CHUNK + 1
    assert rv.LOGO_MAX_BYTES == 1_572_864


# -------------------------------------------------- SVG / corrupt
SVG_BODY = (b'<?xml version="1.0"?><svg '
            b'xmlns="http://www.w3.org/2000/svg" '
            b'viewBox="0 0 10 10">' + b"<rect/>" * 40 + b"</svg>")


def test_svg_and_corrupt_payloads_skipped(page, monkeypatch):
    from pure_player.ui import radio_view as rv
    # Content-Type image/svg+xml → skip
    monkeypatch.setattr(
        rv, "_url_open",
        lambda req, timeout: _Resp(ct="image/svg+xml",
                                   chunks=[SVG_BODY]))
    assert page._fetch_logo_bytes("https://x.example/l.png") is None
    # lying Content-Type but <svg payload → skip
    monkeypatch.setattr(
        rv, "_url_open",
        lambda req, timeout: _Resp(ct="image/png",
                                   chunks=[SVG_BODY, b"<svg/>",
                                          b"</svg>"]))
    assert page._fetch_logo_bytes("https://x.example/l.png") is None
    # a .svg URL never even opens
    calls = []

    def track(req, timeout):
        calls.append(1)
        return _Resp(chunks=[SVG_BODY])

    monkeypatch.setattr(rv, "_url_open", track)
    assert page._fetch_logo_bytes("https://x.example/l.svg") is None
    assert calls == []
    # the shared validator gate rejects the same payloads, and a
    # cache write never happens for them
    assert not rv.valid_image(SVG_BODY)
    assert not rv.valid_image(b"corrupt" * 100)
    assert not rv.valid_image(b"")
    assert page._cache_logo_image("https://x.example/l.svg",
                                  SVG_BODY) is False
    assert rv.logo_cached_path("https://x.example/l.svg") == ""
    # transport errors (TLS / refused / timeout) → silent None
    def refused(req, timeout):
        raise OSError("connection refused")
    monkeypatch.setattr(rv, "_url_open", refused)
    assert page._fetch_logo_bytes("https://x.example/l.png") is None


# --------------------------------------- cache: downscale + PNG
def test_large_image_downscaled_png_cached(page, tmp_path):
    from PySide6.QtGui import QImage

    from pure_player.ui import radio_view as rv
    img = QImage(600, 600, QImage.Format.Format_RGB32)
    img.fill(0xFF34D399)
    src = str(tmp_path / "src.png")   # tmp_path: no /tmp leak
    assert img.save(src)
    with open(src, "rb") as fh:
        data = fh.read()
    url = "https://x.example/huge.png"
    assert page._cache_logo_image(url, data) is True
    path = rv.logo_cached_path(url)
    assert path.endswith(".png")
    out = QImage(path)
    assert not out.isNull()
    assert max(out.width(), out.height()) <= rv.LOGO_MAX_SIDE
    # extension / _logo_file / logo_cached_path all agree: the
    # stored bytes really are PNG
    with open(path, "rb") as fh:
        assert fh.read(8) == b"\x89PNG\r\n\x1a\n"


# --------------------------------------------- trim_rows None
def test_trim_rows_none_values_normalized():
    full = {k: None for k in radio._ROW_FIELDS}
    full["url"] = "http://x/stream"
    out = radio.trim_rows([full])
    assert len(out) == 1
    for k in radio._ROW_FIELDS:
        v = out[0][k]
        if k == "url":
            # present values keep their payload; only None → ""
            assert v == "http://x/stream"
        elif k in radio._ROW_INT_FIELDS:
            assert v == 0 and isinstance(v, int)
        else:
            assert v == ""
    # unconvertible numerics fall back to 0, no exception
    out2 = radio.trim_rows([{
        "url_resolved": "http://x/y", "bitrate": "abc",
        "clickcount": "", "name": None, "tags": None,
        "country": None}])
    assert out2[0]["bitrate"] == 0
    assert out2[0]["clickcount"] == 0
    assert out2[0]["name"] == ""
    assert out2[0]["country"] == ""
    # real numeric strings stay numeric
    out3 = radio.trim_rows([{
        "url_resolved": "http://x/z", "bitrate": "320",
        "clickcount": 7, "name": "N"}])
    assert out3[0]["bitrate"] == 320
    assert out3[0]["clickcount"] == 7


# ----------------------------------- QtNetwork fully removed
def test_radio_view_has_no_qt_network_left():
    from pure_player.ui import radio_view as rv
    src = inspect.getsource(rv)
    for name in ("QNetworkAccessManager", "QNetworkRequest",
                 "QNetworkReply"):
        assert name not in src, name + " still referenced"


# --------------------------------- search generation / flag
def _row(uuid: str, name: str) -> dict:
    return {"stationuuid": uuid, "name": name, "url": "",
            "url_resolved": f"http://x/{uuid}", "homepage": "",
            "favicon": "", "tags": "rock", "country": "T",
            "countrycode": "TT", "codec": "MP3", "bitrate": 128,
            "clickcount": 1}


def test_stale_search_dropped_flag_isolated(page):
    page._searching = True
    page._search_gen = 7
    # stale text-search arrival: rows dropped, flag untouched
    page._api_batch(["txt:old", [_row("u-old", "Old")], 6])
    assert page._searching is True
    assert page._api_raw == []
    # region-filter arrival (no generation): may merge, but must
    # NOT clear the text-search flag (the old r43 bug)
    page._api_batch(["cc:ZZ", [_row("u-cc", "Region")]])
    assert page._searching is True
    assert any(r["stationuuid"] == "u-cc" for r in page._api_raw)
    # current-generation arrival merges and clears the flag
    page._api_batch(["txt:now", [_row("u-new", "Now")], 7])
    assert page._searching is False
    assert any(r["stationuuid"] == "u-new" for r in page._api_raw)


def test_do_filter_advances_generation(page, monkeypatch):
    monkeypatch.setattr(
        radio, "search_rows",
        lambda *a, **k: [_row("u-s", "Searched")])
    page.editSearch.setText("search me")
    page._do_filter()
    gen1 = page._search_gen
    assert gen1 == 1 and page._searching is True
    page._do_filter()
    assert page._search_gen == gen1 + 1
    # only the NEWEST generation may clear the flag / merge
    page._api_batch(["txt:search me", [_row("u-old", "Old")],
                     gen1])
    assert page._searching is True
    assert not any(r["stationuuid"] == "u-old"
                   for r in page._api_raw)
    page._api_batch(["txt:search me", [], page._search_gen])
    assert page._searching is False


def test_debounce_timer_is_reused(page):
    timer = page._debounce_timer
    page._filter_debounced("a")
    page._filter_debounced("ab")
    assert page._debounce_timer is timer
    timer.stop()


# --------------------------------- shutdown / worker lifecycle
def test_shutdown_goes_gone_and_drains_queue(page):
    dicts = [{"sid": "s1", "name": "X",
              "logo_url": "https://x.example/l.png"}]
    page._pool = dicts
    page._start_logos(dicts)
    page.shutdown()
    assert page._gone is True
    # v1.1.0: the ThreadPoolExecutor became a daemon job queue.
    # shutdown() DRAINS the pending jobs; later submits are
    # REJECTED (False, never RuntimeError) and workers are
    # never joined — the window closes with a host mid-request.
    assert page._logo_q == []
    assert page._jobs.qsize() == 0
    assert page._submit_job(lambda: None) is False
    # late starts/pumps after shutdown never touch state again
    page._logo_tried.clear()
    page._start_logos(dicts)
    page._pump_logos()
    assert page._logo_tried == {}
    assert page._logo_q == []


def test_logo_workers_are_daemon_bounded(page):
    """Bounded 6-parallel daemon worker pool (r5B-2):
    Python's atexit must never wait for a hung favicon host."""
    assert page.MAX_INFLIGHT == 6
    page._ensure_workers()
    assert len(page._workers) == page.MAX_INFLIGHT
    assert all(t.daemon for t in page._workers)
    page._ensure_workers()      # idempotent: stays at the cap
    assert len(page._workers) == page.MAX_INFLIGHT


# ---------------------------------- _server_cache thread safety
def test_server_cache_lock_protected(monkeypatch):
    def fake_get(url, timeout=8.0):
        if url.endswith("/json/servers"):
            return [{"name": "m1", "url":
                     "https://m1.api.radio-browser.info/"}]
        raise OSError(url)

    monkeypatch.setattr(radio, "_get", fake_get)
    assert isinstance(radio._server_lock, type(threading.Lock()))
    radio.server_reset()
    outs = set()
    threads = [threading.Thread(
        target=lambda: outs.add(REAL_SERVER()))
        for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5.0)
    assert outs == {"https://m1.api.radio-browser.info"}
    radio.server_reset()


# ===================================================================
# task round: Regions (NO/SE/NL/BR/IT) + logo-fetch normalisation
# ===================================================================

# ------------------------------------------------- Regions (5 countries)
def test_new_country_regions_defined(page):
    wanted = {"Norway": "cc:NO", "Sweden": "cc:SE",
              "Netherlands": "cc:NL", "Brazil": "cc:BR",
              "Italy": "cc:IT"}
    data = {}
    for i in range(page.comboRegion.count()):
        v = page.comboRegion.itemData(i)
        if v is not None:
            data[page.comboRegion.itemText(i)] = v
    for label, val in wanted.items():
        assert data.get(label) == val
    # group consistency: the new countries stay inside Europe /
    # South America exactly as before
    groups = {label: set(v.split(","))
              for label, v in data.items() if "," in (v or "")}
    assert {"NO", "SE", "NL", "IT"} <= groups["Europe"]
    assert "BR" in groups["South America"]


def test_new_country_regions_filter_the_pool(page):
    ccs = ("NO", "SE", "NL", "BR", "IT", "JP", "DE")
    page._pool = [{"sid": "s-" + c, "name": "Station " + c,
                   "cc": c, "streams": []} for c in ccs]
    for c in ("NO", "SE", "NL", "BR", "IT"):
        idx = page.comboRegion.findData("cc:" + c)
        assert idx >= 0, c
        page.comboRegion.setCurrentIndex(idx)
        rows = page._visible()
        assert [r["cc"] for r in rows] == [c], c
    page.comboRegion.setCurrentIndex(0)
    assert len(page._visible()) == len(ccs)


def test_region_labels_never_widen_the_combo():
    """Layout guard (100% scale): the region combo width is set by
    its longest item — the added countries must not exceed the
    pre-existing 'United Kingdom' anchor, so the filter bar cannot
    grow / collide."""
    from pure_player.ui import radio_view as rv
    labels = [label for label, val in rv.REGIONS if val is not None]
    assert max(len(s) for s in labels) <= len("United Kingdom")


# ------------------------------------------------ logo URL normalisation
def test_normalize_logo_url_repairs_browser_fields():
    from pure_player.ui import radio_view as rv
    assert rv.normalize_logo_url(
        "  https://x.example/f.ico ") == "https://x.example/f.ico"
    assert rv.normalize_logo_url("//cdn.example/f.png") \
        == "https://cdn.example/f.png"
    assert rv.normalize_logo_url("http://a/b") == "http://a/b"
    for bad in (None, 123, "", "   "):
        assert rv.normalize_logo_url(bad) == ""


def test_logo_candidates_priority_and_normalisation():
    from pure_player.ui import radio_view as rv
    row = {"name": "X", "homepage": "https://stat.example/",
           "favicon": "  //cdn.stat.example/fav.ico  "}
    c = rv.logo_candidates(row)
    # the station's own favicon stays FIRST and is now fetchable
    assert c[0] == "https://cdn.stat.example/fav.ico"
    # homepage-discovered icons: after declared ones, before the
    # google / duckduckgo domain icons
    row2 = {"homepage": "https://stat.example/", "favicon": "",
            "logo_home_candidates":
                ["https://stat.example/touch.png"]}
    c2 = rv.logo_candidates(row2)
    assert c2[0] == "https://stat.example/touch.png"
    assert c2.index("https://stat.example/touch.png") < next(
        i for i, u in enumerate(c2) if "s2/favicons" in u)
    # include_external=False: the domain fallbacks wait (probe pending)
    c3 = rv.logo_candidates(row2, include_external=False)
    assert not any("s2/favicons" in u or "duckduckgo" in u
                   for u in c3)


# ------------------------------------------------- redirect chain cap
def test_logo_redirect_chain_is_capped():
    import email.message
    import urllib.error
    import urllib.request

    from pure_player.ui import radio_view as rv
    assert rv.LOGO_MAX_REDIRECTS == 4
    # the real fetch path routes through the capped opener
    assert any(isinstance(h, rv._CappedRedirectHandler)
               for h in rv._LOGO_OPENER.handlers)
    h = rv._CappedRedirectHandler()
    hdrs = email.message.Message()
    req = urllib.request.Request("http://a.example/1")
    n1 = h.redirect_request(req, None, 301, "Moved", hdrs,
                            "http://a.example/2")
    assert n1 is not None and n1._pp_redirects == 1
    deep = urllib.request.Request("http://a.example/deep")
    deep._pp_redirects = rv.LOGO_MAX_REDIRECTS
    with pytest.raises(urllib.error.HTTPError):
        h.redirect_request(deep, None, 301, "Moved", hdrs,
                           "http://a.example/loop")


# ------------------------------------- tiny placeholder images skipped
def test_tiny_placeholder_logos_not_cached(page, tmp_path):
    from PySide6.QtGui import QImage

    from pure_player.ui import radio_view as rv
    assert rv.LOGO_MIN_SIDE == 32
    for side in (1, 16, 31):
        img = QImage(side, side, QImage.Format.Format_RGB32)
        img.fill(0xFFD4A359)
        f = str(tmp_path / f"t{side}.png")
        assert img.save(f)
        with open(f, "rb") as fh:
            data = fh.read()
        url = f"https://x.example/{side}.png"
        assert page._cache_logo_image(url, data) is False, side
        # never cached → the caller falls through to the next cand.
        assert rv.logo_cached_path(url) == ""
    img = QImage(48, 48, QImage.Format.Format_RGB32)
    img.fill(0xFFD4A359)
    f = str(tmp_path / "ok.png")
    assert img.save(f)
    with open(f, "rb") as fh:
        data = fh.read()
    assert len(data) >= 64
    url = "https://x.example/ok.png"
    assert page._cache_logo_image(url, data) is True
    assert rv.logo_cached_path(url) != ""


# --------------------------------------- cache key: one URL, one file
def test_logo_cache_key_canonical_and_unambiguous():
    from pure_player.ui import radio_view as rv
    # a padded / protocol-relative field and its canonical URL share
    # exactly one cache entry (candidates normalise before fetching)
    c = rv.logo_candidates({"favicon": "  //x.example/f.ico  ",
                           "homepage": ""})
    assert c[0] == "https://x.example/f.ico"
    assert rv._logo_file(c[0]) == rv._logo_file(
        "https://x.example/f.ico")
    assert rv._logo_file(c[0]).endswith(".png")
    # different hosts never collide, even with the same path
    assert rv._logo_file("https://a.example/f.ico") != \
        rv._logo_file("https://b.example/f.ico")


# ---------------------------------- homepage <head> icon discovery
HOME_HTML = """<html><head>
<link rel="icon" type="image/svg+xml" href="/logo.svg">
<link rel="icon" sizes="16x16" href="/tiny.png">
<link rel="apple-touch-icon" sizes="180x180"
      href="/apple-touch-icon-precomposed.png">
<link rel="apple-touch-icon" href="//cdn.example/touch.png">
<link rel="icon" sizes="96x96" href="/icon-96.png">
<meta property="og:image" content="/fb-card.png">
<meta name="description" content="radio &amp; more">
</head><body><a href="/x">x</a></body></html>"""


def test_homepage_icon_links_best_first():
    from pure_player.ui import radio_view as rv
    urls = rv.homepage_icon_links(HOME_HTML, "https://stat.example/")
    # apple-touch-icon first, larger declared size first
    assert urls[0] == ("https://stat.example/"
                       "apple-touch-icon-precomposed.png")
    assert "https://cdn.example/touch.png" in urls
    # then sized <link rel=icon>, og:image strictly last
    assert urls.index("https://stat.example/icon-96.png") < \
        urls.index("https://stat.example/fb-card.png")
    # svg + declared 16px tiles are skipped HERE, before fetching
    assert not any(u.endswith(".svg") or "tiny" in u for u in urls)
    assert all(u.startswith("https://") for u in urls)
    assert len(urls) <= rv.HOME_ICON_MAX


def test_home_html_probe_guards(page, monkeypatch):
    from pure_player.ui import radio_view as rv
    body = (b'<html><head><link rel="apple-touch-icon" '
            b'href="/a.png">')
    # non-HTML host (e.g. a stream URL posing as homepage): no read
    monkeypatch.setattr(
        rv, "_url_open",
        lambda req, timeout: _Resp(ct="application/octet-stream",
                                   chunks=[body]))
    assert page._fetch_home_html("https://stat.example/") is None
    monkeypatch.setattr(
        rv, "_url_open",
        lambda req, timeout: _Resp(ct="text/html",
                                   chunks=[body]))
    got = page._fetch_home_html("https://stat.example/")
    assert got and "apple-touch-icon" in got

    def refused(req, timeout):
        raise OSError("connection refused")

    monkeypatch.setattr(rv, "_url_open", refused)
    assert page._fetch_home_html("https://stat.example/") is None
    assert page._fetch_home_html("ftp://stat.example/") is None


# ------------------------- full offline chain: favicon fail -> homepage
def test_home_probe_feeds_candidate_chain(page, qtbot, monkeypatch,
                                          tmp_path):
    """Station without a declared favicon: the queue pump probes the
    station's OWN homepage first, finds apple-touch-icon, downloads
    it through the unchanged guards and resolves it — the google /
    duckduckgo domain icons are never even requested."""
    from PySide6.QtGui import QImage

    from pure_player.ui import radio_view as rv

    img = QImage(64, 64, QImage.Format.Format_RGB32)
    img.fill(0xFF34D399)
    f = str(tmp_path / "logo.png")
    assert img.save(f)
    with open(f, "rb") as fh:
        png = fh.read()
    home = (b'<html><head><link rel="apple-touch-icon" '
            b'href="/good.png"></head></html>')
    seen: list = []

    def opener(req, timeout):
        url = req.full_url
        seen.append(url)
        if url == "https://stat.example/":
            return _Resp(ct="text/html", chunks=[home])
        if url == "https://stat.example/good.png":
            return _Resp(ct="image/png", chunks=[png])
        raise OSError("unexpected url " + url)

    monkeypatch.setattr(rv, "_url_open", opener)
    page._api_add_rows([{
        "stationuuid": "u-home", "name": "Home FM",
        "url": "", "url_resolved": "http://x/stream",
        "homepage": "https://stat.example/", "favicon": "",
        "tags": "rock", "country": "Test", "countrycode": "TT",
        "codec": "MP3", "bitrate": 128, "clickcount": 1}])

    def resolved():
        row = page._find_row("u-home")
        return bool(row and row.get("logo_resolved"))

    qtbot.waitUntil(resolved, timeout=10000)
    row = page._find_row("u-home")
    assert row["logo_resolved"] == "https://stat.example/good.png"
    # for THIS station the google/duckduckgo domain icons were never
    # even requested (other demo-preset stations share the pump)
    assert not any("domain=stat.example" in u
                   or "ip3/stat.example" in u for u in seen), seen
