"""round 42 unit tests: preset stations, API-row grouping, DB
persistence of favourites / custom stations, stream→TrackRef."""

from pure_player.core import radio_data
from pure_player.core.library_db import LibraryDB


def _tmpdb(tmp_path):
    return LibraryDB(str(tmp_path / "r42.db"))


def test_presets_categories_and_streams():
    sts = radio_data.preset_stations()
    assert len(sts) >= 18
    cats = {s.category for s in sts}
    assert {"hq", "jp", "world"} <= cats
    jp = [s for s in sts if s.category == "jp"]
    assert len(jp) >= 5
    assert all(s.cc == "JP" for s in jp)
    flac = [s for s in sts if s.has_flac()]
    assert len(flac) >= 5
    for s in sts:
        assert s.name and s.sid
        assert s.streams and all(x.url.startswith("http")
                                 for x in s.streams)
    # Radio Paradise is the flagship multi-stream group
    rp = [s for s in sts if s.sid == "rp-main"][0]
    codecs = {x.codec for x in rp.streams}
    assert "FLAC" in codecs and "AAC" in codecs
    assert rp.best_stream().codec == "FLAC"
    assert rp.quality_badge() == "FLAC"


def test_group_same_station_multi_quality():
    rows = [
        {"name": "Test FM", "url_resolved": "http://x/high.mp3",
         "codec": "MP3", "bitrate": 320, "stationuuid": "u1",
         "country": "Xland", "countrycode": "XL", "tags": "rock",
         "homepage": "https://testfm.example/", "favicon": ""},
        {"name": "Test FM (Low)", "url_resolved":
         "http://x/low.mp3",
         "codec": "MP3", "bitrate": 64, "stationuuid": "u2",
         "country": "", "countrycode": "", "tags": "",
         "homepage": "http://www.testfm.example/index.html",
         "favicon": ""},
        {"name": "Other", "url_resolved": "http://y/a.flac",
         "codec": "FLAC", "bitrate": 0, "stationuuid": "u3",
         "homepage": "https://other.example/"},
    ]
    sts = radio_data.merge_stations(
        [radio_data.row_to_station(r) for r in rows])
    test = [s for s in sts if "Test FM" in s.name]
    assert len(test) == 1
    assert len(test[0].streams) == 2          # grouped qualities
    assert test[0].streams[0].bitrate_kbps == 320
    assert test[0].quality_badge() == "320k"
    other = [s for s in sts if s.name == "Other"]
    assert len(other) == 1


def test_hls_row_marked_as_hls():
    st = radio_data.row_to_station(
        {"name": "HLS St", "url_resolved":
         "https://h/x.stream/program.m3u8",
         "codec": "MP4", "bitrate": 320})
    assert st.streams[0].codec == "HLS"


def test_fav_and_custom_persistence(tmp_path):
    db = _tmpdb(tmp_path)
    st = radio_data.Station(sid="cx1", name="My Radio", cc="JP",
                            category="custom",
                            streams=[radio_data.RadioStream(
                                label="s", url="http://z/s.mp3",
                                codec="MP3", bitrate_kbps=96)])
    db.add_radio_custom("cx1", st.to_dict())
    db.add_radio_fav("rp-main", radio_data.preset_stations()[0]
                     .to_dict())
    # fresh connection on the same file must see both
    db2 = _tmpdb(tmp_path)
    customs = db2.radio_customs()
    assert len(customs) == 1
    assert customs[0]["streams"][0]["url"] == "http://z/s.mp3"
    assert len(db2.radio_favs()) == 1
    assert db2.is_radio_fav("rp-main")
    db2.remove_radio_fav("rp-main")
    db2.remove_radio_custom("cx1")
    assert db2.radio_favs() == [] and db2.radio_customs() == []


def test_stream_to_ref_round42():
    st = [s for s in radio_data.preset_stations()
          if s.sid == "rp-main"][0]
    flac = [x for x in st.streams if x.codec == "FLAC"][0]
    ref = radio_data.stream_to_ref(st, flac)
    assert ref.fmt.kind == "radio"
    assert ref.file_path == flac.url
    it = ref.ref_json()
    assert it["codec_label"] == "FLAC"
    t2 = radio_data.TrackRef.from_json(it)
    assert t2.fmt.codec_label == "FLAC"
    # negative id keeps it clear of library track ids
    assert ref.track_id < 0


def test_logo_requests_start_without_api_error(tmp_path, qtbot):
    """round 42 regression: QNetworkRequest header enum name (a wrong
    attribute crashed _start_logos silently -> 0 logos on the grid)."""
    from pure_player.ui.radio_view import RadioPage
    from pure_player.ui.styles import spec_for

    page = RadioPage(_tmpdb(tmp_path), spec_for("100"))
    qtbot.addWidget(page)
    calls = []

    class _FakeNet:
        def get(self, req):
            calls.append(req.url().toString())
            return None

    page._net = _FakeNet()
    rows = radio_data.preset_stations()
    dicts = [{"sid": s.sid, "logo_url":
              f"https://x.example/{i}", "name": s.name}
             for i, s in enumerate(rows)]
    page._pool = dicts
    page._start_logos(dicts)
    assert len(calls) >= 8


def test_round43_channel_split_merge():
    """'Radio Paradise' + (flac)/(Mellow)/(rock)/Mellow variants merge
    per CHANNEL and get distinct '- Main / - Mellow / - Rock' titles."""
    def st(n, u):
        return radio_data.Station(
            sid="s" + u, name=n,
            streams=[radio_data.RadioStream("x", u)])
    inp = [
        st("Radio Paradise", "u1"),
        st("Radio Paradise (flac)", "u2"),
        st("Radio Paradise Mellow", "u3"),
        st("Radio Paradise (rock)", "u4"),
        st("Radio Paradise (320k)", "u5"),
        st("Jazz Sakura", "u6"),
        st("Classic FM", "u7"),
    ]
    out = {s.name: [x.url for x in s.streams]
           for s in radio_data.merge_stations(inp)}
    assert sorted(out) == [
        "Classic FM", "Jazz Sakura", "Radio Paradise - Main",
        "Radio Paradise - Mellow", "Radio Paradise - Rock"]
    assert sorted(out["Radio Paradise - Main"]) == ["u1", "u2", "u5"]
    assert out["Radio Paradise - Mellow"] == ["u3"]
    assert out["Jazz Sakura"] == ["u6"]  # not split (no trailing ch)


def test_round43_presets_survive_merge():
    """The built-in set stays complete through the new merge."""
    ms = radio_data.merge_stations(radio_data.preset_stations())
    assert len(ms) >= len(radio_data.PRESET_STATIONS)
    names = "\n".join(s.name for s in ms)
    for frag in ("Radio Paradise - Main", "Radio Paradise - Mellow",
                 "Radio Paradise - Rock", "Radio Paradise - Global"):
        assert frag in names
    assert not any(s.name.strip() == "Radio Paradise" for s in ms)


def test_round43_logo_candidates_fallback():
    """No/failed favicon → google s2 + duckduckgo domain icons."""
    from pure_player.ui.radio_view import logo_candidates
    row = {"name": "X", "homepage": "https://www.example.com/radio",
           "favicon": ""}
    c = logo_candidates(row)
    assert ("https://www.google.com/s2/favicons?domain=example.com"
            "&sz=256") in c
    assert ("https://icons.duckduckgo.com/ip3/example.com.ico"
            in c)
    row2 = {"favicon": "https://x.example/fav.ico",
            "homepage": "http://x.example/"}
    assert logo_candidates(row2)[0] == "https://x.example/fav.ico"
    assert "s2/favicons" in logo_candidates(row2)[1]


def test_round43_valid_image_rejects_corrupt(tmp_path):
    from PySide6.QtGui import QImage

    from pure_player.ui.radio_view import valid_image
    assert not valid_image(b"")
    assert not valid_image(b"not an image" * 20)
    img = QImage(16, 16, QImage.Format.Format_RGB32)
    img.fill(0xFF34D399)
    f = str(tmp_path / "probe.png")   # tmp_path: no /tmp leak
    assert img.save(f)
    with open(f, "rb") as fh:
        assert valid_image(fh.read())


def test_round43_api_cache_table(tmp_path):
    db = _tmpdb(tmp_path)
    rows = [{"stationuuid": "u1", "name": "A",
             "url_resolved": "http://a/1", "junk": "x" * 500}]
    db.radio_api_set("top", rows)
    got = db.radio_api_get("top")
    assert got and got[0]["name"] == "A"
    assert db.radio_api_get("top", max_age=-1) is None  # TTL expired
    assert db.radio_api_get("missing") is None


def test_round43_trim_rows_fields():
    from pure_player.core.radio import trim_rows
    out = trim_rows([{"stationuuid": "u", "name": "A",
                      "url_resolved": "http://a",
                      "reimplementation": "huge", "ggg": 1}])
    assert out == [{"stationuuid": "u", "name": "A",
                    "url": None, "url_resolved": "http://a",
                    "homepage": None, "favicon": None,
                    "tags": None, "country": None,
                    "countrycode": None, "state": None,
                    "codec": None, "bitrate": None,
                    "clickcount": None}]
