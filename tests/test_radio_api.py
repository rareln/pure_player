"""batch4 unit tests: Radio Browser API client hardening.

server() had NO cache and returned DIR_SERVERS[0] when the mirror
list failed — one unreachable all.api.* froze every search forever.
search_rows() iterated a dict error body (keys have no .get).
click_counter() blocked the UI thread up to 4 s inside _play_radio.
"""
from __future__ import annotations

import threading
import time

import pytest

from pure_player.core import radio

# conftest stubs server/_get/click_counter on the module; bind the
# REAL functions at import time (before the autouse fixture runs) so
# these tests can exercise them.
from pure_player.core.radio import click_counter as REAL_CLICK
from pure_player.core.radio import server as REAL_SERVER


@pytest.fixture
def clean_server(monkeypatch):
    monkeypatch.setattr(radio, "server", REAL_SERVER)
    monkeypatch.setattr(radio, "click_counter", REAL_CLICK)
    radio.server_reset()
    yield
    radio.server_reset()


def test_server_falls_back_to_mirrors(clean_server, monkeypatch):
    calls = []

    def fake_get(url, timeout=8.0):
        calls.append(url)
        if "all.api" in url:
            raise OSError("mirror down")
        if "statistics" in url:
            return {"stations": 1}
        raise OSError("unexpected")

    monkeypatch.setattr(radio, "_get", fake_get)
    base = radio.server()
    assert base == radio.DIR_SERVERS[1]
    # batch4: the result is CACHED — a second call must not re-query
    n = len(calls)
    assert radio.server() == base
    assert len(calls) == n
    radio.server_reset()


def test_server_from_directory_list(clean_server, monkeypatch):
    def fake_get(url, timeout=8.0):
        if url.endswith("/json/servers"):
            return [{"name": "nl1.example", "url":
                     "https://nl1.api.radio-browser.info/"}]
        raise OSError(url)

    monkeypatch.setattr(radio, "_get", fake_get)
    # batch4: trailing slash must not survive (double // in paths)
    assert radio.server() == "https://nl1.api.radio-browser.info"
    radio.server_reset()


def test_search_rows_dict_error_body_is_empty(clean_server,
                                              monkeypatch):
    monkeypatch.setattr(
        radio, "server", lambda force=False: "http://api.test")

    def fake_get(url, timeout=8.0):
        return {"code": 500, "message": "server busy"}

    monkeypatch.setattr(radio, "_get", fake_get)
    # the old code iterated the dict → AttributeError on str.get
    assert radio.search_rows("jazz") == []
    assert radio.search("jazz") == []
    radio.server_reset()


def test_click_counter_is_async(clean_server, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    seen = []

    def fake_get(url, timeout=8.0):
        seen.append(url)
        started.set()
        release.wait(2.0)
        return {}

    monkeypatch.setattr(radio, "_get", fake_get)
    monkeypatch.setattr(radio, "server",
                        lambda force=False: "http://api.test")
    t0 = time.monotonic()
    radio.click_counter("station-uuid")
    elapsed = time.monotonic() - t0
    assert started.wait(1.0)
    release.set()
    # the UI thread returns immediately (<200 ms) even for a slow
    # mirror — the click POST belongs to a background thread
    assert elapsed < 0.2
    assert "http://api.test/json/url/station-uuid" in seen


def test_best_stream_does_not_rank_opus_lossless():
    from pure_player.core import radio_data as RD

    st = RD.Station(name="X", sid="x")
    st.streams = [
        RD.RadioStream(label="opus 320", url="http://o",
                       codec="OPUS", bitrate_kbps=320),
        RD.RadioStream(label="mp3 320", url="http://m",
                       codec="MP3", bitrate_kbps=320),
        RD.RadioStream(label="flac", url="http://f",
                       codec="FLAC", bitrate_kbps=0),
    ]
    # FLAC (true lossless) wins even with a lower nominal bitrate;
    # batch4: OPUS must not tie FLAC in the lossless tier
    assert st.best_stream().url == "http://f"
    st.streams = [s for s in st.streams if s.codec != "FLAC"]
    assert st.best_stream().url in ("http://o", "http://m")
