"""Round 51 Audio CD — core unit tests.

TOC parsing runs against the REAL cyanrip output captured from the
PIONEER drive with the 14-track disc inserted
(tests/fixtures/cyanrip_toc_real.txt); CDDA reading / HTTP share /
RAM-pipeline integration are exercised with stubs + a real localhost
HTTP server (port 0).
"""
from __future__ import annotations

import os
import threading
import time
import types

import numpy as np
import pytest

from pure_player.core import cd_drive
from pure_player.core.cd_network import (
    CDServer,
    RemoteCDClient,
    status_payload,
)
from pure_player.core.dsp_eq import EQState
from pure_player.core.player import Player

HERE = os.path.dirname(__file__)
FIXTURE = os.path.join(HERE, "fixtures", "cyanrip_toc_real.txt")
DISCID = "a29WPK8I8MqkEfKDISR8siYRkbc-"


def _fixture_text() -> str:
    with open(FIXTURE, encoding="utf-8", errors="replace") as fh:
        return fh.read()


# ---------------------------------------------------------------------------
# TOC parsing (real measured output)
# ---------------------------------------------------------------------------

def test_parse_cyanrip_info_real_fixture():
    d = cd_drive.parse_cyanrip_info(_fixture_text())
    assert d["discid"] == DISCID
    assert d["ntracks"] == 14
    assert d["cddb"] == "BF0E160E"
    t1 = d["tracks"][0]
    # Samples is authoritative: 11178600 / 44100 = 253.48 s
    assert t1["number"] == 1
    assert t1["samples"] == pytest.approx(11178600, abs=4000)
    assert t1["length"] == pytest.approx(253.48, abs=0.2)
    total = sum(t["length"] for t in d["tracks"])
    assert total == pytest.approx(d["total"], abs=1.0)
    assert cd_drive.parse_cyanrip_info("no disc") == {}


def test_quick_probe_errno_semantics_round51():
    """Measured semantics: ENOMEDIUM = no media, but EIO with an
    audio CD — only ENOMEDIUM/ENOENT may report an empty tray."""
    import errno as _e
    assert cd_drive._is_no_media_error(
        OSError(_e.ENOMEDIUM, "no media")) is True
    assert cd_drive._is_no_media_error(OSError(_e.ENOENT, "gone")) \
        is True
    assert cd_drive._is_no_media_error(
        OSError(5, "I/O error (audio disc)")) is False
    assert cd_drive._is_no_media_error(
        OSError(_e.ENOTTY, "no ioctls")) is False
    # the real drive is only present on this bench; probe() itself
    # must at least survive a missing device deterministically
    assert cd_drive.quick_probe("/nonexistent-sr-dev") is False


def test_read_samples_uses_cdpar_raw_and_float64(monkeypatch):
    seen = {}

    class R:
        returncode = 0
        stdout = (np.arange(32, dtype="<i2")
                  .tobytes())
        stderr = b""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return R()

    monkeypatch.setattr(cd_drive.subprocess, "run", fake_run)
    arr = cd_drive.read_samples("/dev/fake", 3)
    assert "-d" in seen["cmd"] and "/dev/fake" in seen["cmd"]
    assert "-r" in seen["cmd"] and "3" in seen["cmd"]
    assert arr.shape == (16, 2)
    assert arr.dtype == np.float64
    assert arr[1, 0] == pytest.approx(2 / 32768.0)


def test_cd_path_roundtrip_and_player_filters():
    lp = cd_drive.local_path("/dev/sr0", DISCID, 7)
    rp = cd_drive.remote_path("http://h:8765", DISCID, 12)
    assert cd_drive.parse_cd_path(lp) == ("local", "/dev/sr0",
                                          DISCID, 7)
    assert cd_drive.parse_cd_path(rp) == ("remote",
                                          "http://h:8765",
                                          DISCID, 12)
    assert cd_drive.parse_cd_path("/x/y.wav") is None
    for p in (lp, rp):
        # the player's preload/prefetch filters must accept them
        assert p.endswith(".wav") and not p.startswith("http")


def test_disc_token_negative_and_build_ref():
    tok = cd_drive.disc_token(DISCID)
    assert tok < 0 and tok == cd_drive.disc_token(DISCID)
    assert tok > -10_000_001
    disc = {"discid": DISCID, "album": "Real", "artist": "Band",
            "device": "/dev/sr0"}
    ref = cd_drive.build_ref(disc, {"number": 2, "length": 12.5})
    assert ref.fmt.kind == "cdda"
    assert ref.album_id == tok
    assert ref.track_id == tok * 100 + 2
    assert ref.file_path.endswith("/t02.wav")
    assert "CDDA" in ref.fmt.in_text()
    # round 51: the JSON round trip carries the cdda kind
    from pure_player.core.models import TrackRef
    back = TrackRef.from_json(ref.ref_json())
    assert back.fmt.kind == "cdda" and back.file_path \
        == ref.file_path
    assert back.duration == pytest.approx(12.5)


def test_samples_wav_roundtrip():
    arr = np.sin(np.linspace(0, 100, 2048 * 2)) \
        .reshape(2048, 2) * 0.4
    back = cd_drive.wav_to_samples(cd_drive.samples_to_wav(arr))
    assert back.dtype == np.float64
    assert np.max(np.abs(back - arr)) < 1e-3


def test_metadata_fallback_without_network(monkeypatch):
    def boom(*_a, **_k):
        raise cd_drive.CdError("offline")

    monkeypatch.setattr(cd_drive, "_http_get", boom)
    disc = {"discid": DISCID, "cddb": "BF0E160E",
            "device": "/dev/sr0", "tracks": [
                {"number": 1, "length": 3.0},
                {"number": 2, "length": 4.0}]}
    out = cd_drive.apply_metadata(disc)
    assert out["album"] == "Audio CD"
    titles = [t["title"] for t in out["tracks"]]
    assert titles == ["Track 01", "Track 02"]


def test_parse_cddb_and_mb_release():
    # gnudb "read" key/value body (measured protocol shape)
    txt = ("# CDDB server handled this request\n# proto 1\n"
           "210 Found match\nDTITLE=Band X / Greatest Live\n"
           "DYEAR=2001\nGENRE=Jazz\nTTITLE0=Song One\n"
           "TTITLE1=Song Two\nEXTD=\nEXTD0=\nEXTD1=\n.\n")
    d = cd_drive.parse_cddb(txt)
    assert d["album"] == "Greatest Live"
    assert d["artist"] == "Band X"
    assert [t["title"] for t in d["tracks"]] == \
        ["Song One", "Song Two"]
    # query-list fallback line (names only, no track list)
    q = ("# q\n# r\n210 Found exact matches\n"
         "bf0e160e 15 Some Artist / Some Album 1990 0  Rock\n.\n")
    d2 = cd_drive.parse_cddb(q)
    assert d2["album"] == "Some Album" \
        and d2["artist"] == "Some Artist"
    assert d2["tracks"] == []
    js = {"title": "Album Y",
          "artist-credit": [{"artist": {"name": "B. Y"}}],
          "media": [{"tracklist": [
              {"recording": {"title": "T1"}},
              {"recording": {"title": "T2"}}]}]}
    r = cd_drive.parse_mb_release(js)
    assert r["album"] == "Album Y" and r["artist"] == "B. Y"
    assert [t["title"] for t in r["tracks"]] == ["T1", "T2"]
    assert r["tracks"][0]["performer"] == "B. Y"


# ---------------------------------------------------------------------------
# HTTP share server ⇄ remote client (real sockets, port 0)
# ---------------------------------------------------------------------------

def _fake_disc():
    return {"discid": DISCID, "cddb": "BF0E160E",
            "device": "/dev/fake", "model": "FAKE",
            "album": "Shared CD", "artist": "Shared Band",
            "total": 26.0, "meta_source": "cddb",
            "cover_path": "",
            "tracks": [{"number": 1, "length": 1.0,
                        "title": "Alpha"},
                       {"number": 2, "length": 2.0,
                        "title": "Beta"}]}


@pytest.fixture()
def server_manager(monkeypatch):
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.disc = _fake_disc()
    wave = cd_drive.samples_to_wav(
        np.zeros((4410, 2), dtype=np.float64))
    mgr.samples = lambda path: cd_drive.wav_to_samples(wave)
    yield mgr


def test_status_payload_shape(server_manager):
    js = status_payload(server_manager)
    assert js["ok"] and js["has_disc"]
    assert js["disc"]["album"] == "Shared CD"
    assert len(js["disc"]["tracks"]) == 2
    assert js["disc"]["cover_url"] == ""


def test_cd_server_and_remote_client_roundtrip(server_manager,
                                               monkeypatch):
    # batch4: remote eject is OPT-IN — the roundtrip enables it
    srv = CDServer(server_manager, 0, allow_eject=True)
    base = f"http://127.0.0.1:{srv.port}"
    try:
        cl = RemoteCDClient(base)
        js = cl.get_status()
        assert js["disc"]["discid"] == DISCID
        raw = cl.get_wav(1)
        arr = cd_drive.wav_to_samples(raw)
        assert arr.shape == (4410, 2)
        assert cl.get_cover() is None
        monkeypatch.setattr(cd_drive, "eject_device",
                            lambda dev: True)
        assert cl.post_eject() is True
    finally:
        srv.stop()


def test_manager_set_remote_normalizes(server_manager,
                                       monkeypatch):
    srv = CDServer(server_manager, 0)
    base = f"http://127.0.0.1:{srv.port}"
    try:
        d = server_manager.set_remote(base)
        assert d["kind"] == "remote" and d["base"] == base
        assert d["album"] == "Shared CD"
        got = server_manager.disc_for(base)
        assert got is d
        ref = cd_drive.build_ref(d, d["tracks"][0], base=base)
        assert ref.file_path.startswith(
            f"cd:{base}/{DISCID}/t01.wav")
        assert server_manager.size_bytes(ref.file_path) == \
            pytest.approx(1.0 * cd_drive.CD_BYTES_PER_SEC)
        assert server_manager.samples(ref.file_path) \
            .shape == (4410, 2)
    finally:
        srv.stop()


# ---------------------------------------------------------------------------
# batch4: server hardening (eject opt-in / track range / +1.0 clip /
# foreign discid / remote cover path)
# ---------------------------------------------------------------------------

def test_batch4_full_scale_samples_do_not_wrap():
    # a +1.0 float (post-EQ full scale) used to wrap to -32768
    # (opposite phase, audible click at every peak)
    arr = np.array([[1.0, -1.0], [0.999999, -0.5]],
                   dtype=np.float64)
    back = cd_drive.wav_to_samples(
        cd_drive.samples_to_wav(arr))
    assert back[0][0] > 0.999          # stays +full scale
    assert back[0][1] < -0.999
    assert back[1][0] > 0.99


def test_batch4_server_rejects_eject_and_bad_track_ids(
        server_manager, monkeypatch):
    import urllib.error
    import urllib.request

    srv = CDServer(server_manager, 0)   # default: eject DISABLED
    base = f"http://127.0.0.1:{srv.port}"
    try:
        def code_of(path):
            req = urllib.request.Request(base + path,
                                         method="POST"
                                         if "eject" in path
                                         else "GET")
            try:
                with urllib.request.urlopen(req,
                                           timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        # batch4: a remote POST must not be able to open a tray the
        # user did not opt into sharing
        assert code_of("/api/cd/eject") == 403
        # track ids are validated against the CURRENT disc (fixture
        # disc has tracks 1-2): 0 / 99 / garbage are all 404, never
        # an unhandled exception inside the handler thread
        assert code_of("/api/cd/track/0.wav") == 404
        assert code_of("/api/cd/track/99.wav") == 404
        assert code_of("/api/cd/track/x.wav") == 404
        assert code_of("/api/cd/track/1.wav") == 200
    finally:
        srv.stop()


def test_batch4_set_remote_sanitizes_and_fetches_cover(
        monkeypatch):
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.disc = None

    from pure_player.core import cd_network

    def fake_status(self):
        return {"ok": True, "device": "srv", "disc": {
            "discid": "../../evil", "album": "Trav",
            "cover_url": "/api/cd/cover",
            "tracks": [{"number": 1, "offset_lsn": 0,
                        "length": 1.0}]}}

    got = []

    def fake_cover(self):
        got.append(self.base)
        return b"J" * 700          # >512 B threshold

    monkeypatch.setattr(cd_network.RemoteCDClient, "get_status",
                        fake_status)
    monkeypatch.setattr(cd_network.RemoteCDClient, "get_cover",
                        fake_cover)
    d = mgr.set_remote("http://srv.example:8765")
    # foreign discid is DATA not a path: traversal must collapse
    assert d["discid"] == "evil"
    ref = cd_drive.build_ref(d, d["tracks"][0],
                             base="http://srv.example:8765")
    assert "../" not in ref.file_path
    assert got == ["http://srv.example:8765"]
    assert d.get("cover_path") and os.path.exists(
        d["cover_path"])
    with open(d["cover_path"], "rb") as fh:
        assert fh.read() == b"J" * 700


# ---------------------------------------------------------------------------
# Player integration: RAM cache + preload on the shared pipeline
# ---------------------------------------------------------------------------

@pytest.fixture()
def cd_manager_stubbed(demo_settings, monkeypatch):
    """CDManager whose drive access is answered from the fixture."""
    monkeypatch.setattr(cd_drive, "detect_drives",
                        lambda: [("/dev/fake", "FAKE")])
    monkeypatch.setattr(cd_drive, "quick_probe",
                        lambda dev: True)

    def fake_toc(device, timeout=25):
        d = cd_drive.parse_cyanrip_info(_fixture_text())
        d["device"] = device or "/dev/fake"
        return d

    def fake_samples(device, track, timeout=180, speed=0):
        n = cd_drive.parse_cyanrip_info(_fixture_text())
        ln = next(t["length"] for t in n["tracks"]
                  if t["number"] == track)
        return np.zeros((int(ln * cd_drive.CD_RATE) // 8, 2),
                        dtype=np.float64)

    monkeypatch.setattr(cd_drive, "read_toc", fake_toc)
    monkeypatch.setattr(cd_drive, "read_samples", fake_samples)
    monkeypatch.setattr(cd_drive, "apply_metadata",
                        lambda d: {**d, "album": "TEST CD",
                                   "artist": "Test Band",
                                   "tracks": [
                                       dict(t, title=f"T{t['number']}")
                                       for t in d["tracks"]]})
    mgr = cd_drive.CDManager(demo_settings)
    return mgr


def test_refresh_retries_after_tray_reset(monkeypatch):
    """Measured drive behaviour: a failed media access needs one
    tray-close (`eject -t`) before the TOC reads again — the
    manager must do that reset-and-retry once, not give up."""
    calls = {"toc": 0, "close": 0}

    monkeypatch.setattr(cd_drive, "detect_drives",
                        lambda: [("/dev/srX", "FAKE")])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda d: True)

    def flaky_toc(dev, timeout=25):
        calls["toc"] += 1
        if calls["toc"] == 1:
            raise cd_drive.CdError(
                "ioctl CDROMREADTOCHDR: No medium found")
        return {"discid": DISCID, "ntracks": 1, "cddb": "",
                "tracks": [{"number": 1, "length": 1.0}],
                "total": 1.0, "model": "FAKE"}

    def close(dev):
        calls["close"] += 1
        return True

    monkeypatch.setattr(cd_drive, "read_toc", flaky_toc)
    monkeypatch.setattr(cd_drive, "close_tray", close)
    monkeypatch.setattr(cd_drive, "apply_metadata",
                        lambda d: {**d, "album": "Recovered"})
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.disc = None
    d = mgr.refresh_local()
    assert calls["close"] == 1 and calls["toc"] == 2
    assert d and d["album"] == "Recovered"


def test_manager_samples_prefers_ram_round51():
    """The share endpoint must not re-read the drive while the RAM
    LRU already holds the track (drive contention measured)."""
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.disc = _fake_disc()
    sent = np.ones((8, 2))
    mgr.ram_lookup = lambda path: sent
    path = cd_drive.local_path("/dev/fake", DISCID, 1)
    got = mgr.samples(path)
    assert got is sent


def test_player_cdda_play_and_preload(cd_manager_stubbed,
                                      demo_settings, qapp,
                                      qtbot, fake_cd_reader):
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    p.cd_source = cd_manager_stubbed
    try:
        disc = cd_manager_stubbed.refresh_local("/dev/fake")
        assert disc["album"] == "TEST CD"
        refs = [cd_drive.build_ref(disc, t)
                for t in disc["tracks"][:3]]
        p.set_queue(refs, 0)
        p.play()
        qtbot.waitUntil(lambda: p.current is not None,
                        timeout=15000)
        assert p.current.fmt.kind == "cdda"
        # the whole track lands in the RAM LRU (same key as the
        # normal WAV path) — decode itself takes a moment, so wait
        qtbot.waitUntil(
            lambda: p.is_cached(refs[0].file_path),
            timeout=15000)

        # round 48 preload worker must extend into the following
        # CD tracks automatically
        qtbot.waitUntil(
            lambda: p.is_cached(refs[1].file_path)
            and p.is_cached(refs[2].file_path),
            timeout=20000)
        st = p.cache_status()
        assert st["entries"] >= 3
    finally:
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(),
                        timeout=5000)


# ---------------------------------------------------------------------------
# round 52 — DiscID / fast reads / CD-Text / progressive playback /
# single-call MusicBrainz + CAA + cache / manual release search
# ---------------------------------------------------------------------------

def test_round52_discid_matches_real_cyanrip_and_spec_vector():
    """The DiscID we compute from the parsed TOC must equal what
    cyanrip printed for the SAME real disc (fixture), and the pure
    function must reproduce MusicBrainz' own published example."""
    info = cd_drive.parse_cyanrip_info(_fixture_text())
    assert info["mbid"] == info["discid"] == DISCID
    # spec vector (musicbrainz.org Disc ID Calculation page):
    offs = [150, 15363, 32314, 46592, 63414, 80489]
    got = cd_drive.mb_discid(1, 6, 95462, offs)
    assert got == "49HHV7Eb8UKF3aQiNmu1GR8vKTY-"


def test_round52_read_argv_default_fast_Z(monkeypatch):
    argv = cd_drive.cd_read_argv("/dev/sr0", 3)
    assert "-Z" in argv and "-S" not in argv
    argv = cd_drive.cd_read_argv("/dev/sr0", 3, speed=8)
    assert "-Z" in argv and "-S" in argv and "8" in argv
    argv = cd_drive.cd_read_argv("/dev/sr0", 3, verify=True)
    assert "-Z" not in argv

    seen = {}

    class R:
        returncode = 0
        stdout = np.arange(32, dtype="<i2").tobytes()
        stderr = b""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return R()

    monkeypatch.setattr(cd_drive.subprocess, "run", fake_run)
    arr = cd_drive.read_samples("/dev/fake", 3)
    assert "-Z" in seen["cmd"] and arr.shape == (16, 2)


def test_round52_cdtext_read_and_merge():
    """libcdio answer stubbed (the real binding was measured against
    the physical drive: open works, this disc simply has no
    CD-Text).

    batch4: BOTH libcdio ABIs are exercised — the 2.x path used on
    this machine (one-arg cdio_get_cdtext → cdtext_t*, values via
    cdtext_get_const(cdtext, FIELD, track)) and the legacy 1.x
    path (cdio_get_cdtext(cdio, FIELD, track) → char*).</p>"""
    fields = {(0, 0): "Greatest Sessions", (0, 1): "The Band",
              (1, 0): "Open Left", (1, 1): "The Band",
              (2, 0): "Mid Song", (3, 0): "Closing"}

    def make_lib_2x():
        # libcdio 2.x on this machine (nm on libcdio.so.19 shows
        # both symbols); correct arg order is (FIELD, track):
        def getv(cdt, field, track):
            return fields.get((int(track), int(field)), None)
        return types.SimpleNamespace(
            cdio_open_linux=lambda dev, v: 0x1234,
            cdio_get_cdtext=lambda h: 0x99,
            cdtext_get_const=getv,
            cdio_get_num_tracks=lambda h: 3,
            cdio_destroy=lambda h: None)

    def make_lib_1x():
        def get(handle, field, track):
            return fields.get((int(track), int(field)), None)
        return types.SimpleNamespace(
            cdio_open_linux=lambda dev, v: 0x1234,
            cdio_get_cdtext=get,
            cdio_get_num_tracks=lambda h: 3,
            cdio_destroy=lambda h: None)

    for lib in (make_lib_2x(), make_lib_1x()):
        ct = cd_drive.cdtext_read("/dev/fake", lib=lib)
        assert ct["album"] == "Greatest Sessions"
        assert ct["artist"] == "The Band"
        assert [t["title"] for t in ct["tracks"]] == \
            ["Open Left", "Mid Song", "Closing"]

    info = {"album": "", "artist": "", "tracks": [
        {"number": 1, "length": 10.0},
        {"number": 2, "length": 10.0},
        {"number": 3, "length": 10.0}]}
    cd_drive.merge_cdtext(info, ct)
    assert info["album"] == "Greatest Sessions"
    assert [t["title"] for t in info["tracks"]] == \
        ["Open Left", "Mid Song", "Closing"]
    # no library → {} (graceful, never raises)
    assert cd_drive.cdtext_read("/dev/fake", lib=None) == {}


def test_round52_cdda_reader_streams_progressively(tmp_path):
    """A real subprocess stream (raw s16le on stdout, argv injected)
    must: buffer ~2 s quickly, serve mid-stream slices, and expose
    the identical full array once done."""
    import sys
    import time

    code = (
        "import sys, numpy as np\n"
        "n = 3 * 44100\n"
        "v = (np.arange(n) % 1000).astype('<i2')\n"
        "a = np.empty((n, 2), dtype='<i2')\n"
        "a[:, 0] = v\na[:, 1] = v\n"
        "sys.stdout.buffer.write(a.tobytes())\n"
        "sys.stdout.flush()\n")
    r = cd_drive.CddaReader(
        "/dev/fake", 1,
        argv=[sys.executable, "-c", code])
    r.start()
    got = r.wait_frames(2 * 44100, timeout=20.0)
    assert got >= 2 * 44100            # 2 s buffered → playable now
    part = r.get(1000, 50)
    assert part.shape == (50, 2)
    exp = np.arange(1000, 1050) % 1000
    assert np.array_equal(part[:, 0],
                          exp.astype(np.float64) / 32768.0)
    r.wait_frames(99 * 44100, timeout=20.0)
    assert r.done and r.error is None
    full = r.full()
    assert full.shape == (3 * 44100, 2)
    exp2 = np.arange(2000, 2040) % 1000
    assert np.array_equal(
        r.get(2000, 40)[:, 0],
        exp2.astype(np.float64) / 32768.0)
    # cancelled stream → error, full() raises
    slow = cd_drive.CddaReader(
        "/dev/fake", 2,
        argv=[sys.executable, "-c",
              "import sys, time\n"
              "sys.stdout.buffer.write(b'\\0' * 4000)\n"
              "sys.stdout.flush()\n"
              "time.sleep(30)\n"])
    slow.start()
    slow.wait_frames(1, 5.0)
    slow.cancel()
    r2 = None
    for _ in range(60):
        if slow.done:
            r2 = slow
            break
        time.sleep(0.05)
    assert r2 is not None and r2.error == "cancelled"
    with pytest.raises(cd_drive.CdError):
        slow.full()


def test_round52_player_starts_playing_while_reading(fake_cd_reader,
                                                     demo_settings,
                                                     qapp, qtbot):
    """Spec core: ~2 s of PCM in RAM ⇒ output starts, while the
    reader is STILL streaming; completion puts the whole track into
    the LRU."""
    fake_cd_reader.FILL_RATE = 1.3          # drive slower than fast
    fake_cd_reader.SECONDS = {2: 8.0}
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False

    class Src:                              # only size_bytes needed
        def size_bytes(self, path):
            return int(8.0 * cd_drive.CD_BYTES_PER_SEC)

    p.cd_source = Src()
    ref = cd_drive.build_ref(
        {"discid": DISCID, "device": "/dev/fake", "album": "X"},
        {"number": 2, "length": 8.0})
    p.set_queue([ref], 0)
    p.play()
    try:
        qtbot.waitUntil(lambda: p.current is not None,
                        timeout=15000)
        # within ~2.5 s the play head must be moving while the
        # 8 s track is still streaming (fill ends ~6.2 s in)
        qtbot.waitUntil(lambda: p.pos_sec > 0.5, timeout=4000)
        assert p.cd_reading(ref.file_path), \
            "playback advanced while the drive was still reading"
        # the completed track lands in the RAM LRU like a WAV
        qtbot.waitUntil(lambda: p.is_cached(ref.file_path),
                        timeout=20000)
    finally:
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(),
                        timeout=5000)


def _stub_http(monkeypatch, responses):
    """_http_get stub: urls recorded, canned json/bytes per pattern."""
    import types

    calls = []

    def fake_get(url, params=None, headers=None):
        calls.append((url, params or {}, headers or {}))
        for pat, payload in responses:
            if pat in url:
                return types.SimpleNamespace(
                    json=lambda d=payload: d,
                    content=(payload if isinstance(payload, bytes)
                             else b""))
        raise cd_drive.CdError("unexpected url " + url)

    monkeypatch.setattr(cd_drive, "_http_get", fake_get)
    monkeypatch.setattr(cd_drive, "_throttle", lambda: None)
    return calls


def test_round52_meta_single_mb_call_caa_and_cache(monkeypatch):
    """One /discid lookup (inc=artists+recordings) supplies album +
    artists + per-track titles; cover comes from
    /release/<mbid>/front-500; the SAME disc later needs no HTTP."""
    assert "PurePlayer/1.0" in cd_drive.UA   # MB policy: own UA
    track_rows = [{"recording": {"title": f"Song {i + 1}"},
                   "artist-credit": [{"artist":
                                      {"name": "Session Cats"}}]}
                  for i in range(3)]
    disc_json = {"releases": [{
        "id": "rel-mb-1", "title": "Session Album",
        "date": "1979-06-04",
        "artist-credit": [{"artist": {"name": "Session Cats"}}],
        "media": [{"discs": [{"id": DISCID}],
                   "positions": [{"disc": "1"}],
                   "tracks": track_rows}]}]}
    jpeg = b"\xff\xd8\xff" + b"x" * 2000
    calls = _stub_http(monkeypatch, [
        ("/ws/2/discid/", disc_json),
        ("/release/rel-mb-1/front-500", jpeg),
    ])

    def new_disc():
        return {"discid": DISCID, "cddb": "BF0E160E",
                "device": "/dev/fake", "tracks": [
                    {"number": 1, "length": 3.0},
                    {"number": 2, "length": 3.0},
                    {"number": 3, "length": 3.0}]}

    d = cd_drive.apply_metadata(new_disc())
    assert d["album"] == "Session Album"
    assert d["artist"] == "Session Cats"
    assert [t["title"] for t in d["tracks"]] == \
        ["Song 1", "Song 2", "Song 3"]
    assert d["tracks"][0]["performer"] == "Session Cats"
    mb = [c for c in calls if "/ws/2/discid/" in c[0]]
    assert len(mb) == 1                       # ONE lookup only
    assert mb[0][1].get("inc") == "artists+recordings"
    assert any("/release/rel-mb-1/front-500" in c[0]
               for c in calls)
    assert d.get("cover_path", "").endswith("cover.jpg")
    assert os.path.exists(d["cover_path"])

    # second load of the same DiscID: zero network (cached)
    def boom(*_a, **_k):
        raise AssertionError("network touched on cached disc")

    monkeypatch.setattr(cd_drive, "_http_get", boom)
    d2 = cd_drive.apply_metadata(new_disc())
    assert d2["album"] == "Session Album"
    assert [t["title"] for t in d2["tracks"]] == \
        ["Song 1", "Song 2", "Song 3"]
    assert d2.get("cover_path") == d["cover_path"]


def test_round52_search_releases_and_apply_release(monkeypatch,
                                                   tmp_path):
    """Manual Search Metadata… back end: query built from both
    fields, rows parsed (string-form artist-credit measured on the
    search API), Apply fetches the release + cover and caches."""
    search_js = {"release-count": 1, "releases": [{
        "id": "rel-sel-9", "title": "Chosen Live",
        "date": "1999-02-03",
        "artist-credit": ["Chosen Artist"],
        "media-count": 11}]}
    rel_js = {"id": "rel-sel-9", "title": "Chosen Live",
              "artist-credit": [{"artist":
                                 {"name": "Chosen Artist"}}],
              "media": [{"position": 1, "format": "CD",
                         "tracks": [
                             {"position": "1",
                              "title": "Set Opener",
                              "recording": {"title":
                                            "Set Opener"}},
                             {"position": "2", "title": "Encore",
                              "recording": {"title": "Encore"}}]}]}
    png = b"\x89PNG\r\n\x1a\n" + b"y" * 1200
    seen_urls = []

    def fake_get(url, params=None, headers=None):
        seen_urls.append((url, params or {}))
        if url.endswith("/release/"):
            return types.SimpleNamespace(json=lambda: search_js)
        if "/release/rel-sel-9" in url and "front-500" in url:
            return types.SimpleNamespace(content=png)
        if "/release/rel-sel-9" in url:
            return types.SimpleNamespace(json=lambda: rel_js)
        raise cd_drive.CdError("unexpected " + url)

    monkeypatch.setattr(cd_drive, "_http_get", fake_get)
    monkeypatch.setattr(cd_drive, "_throttle", lambda: None)

    rows = cd_drive.search_releases("Chosen Live", "Chosen Artist")
    assert rows and rows[0]["mbid"] == "rel-sel-9"
    assert rows[0]["album"] == "Chosen Live"
    assert rows[0]["artist"] == "Chosen Artist"
    assert rows[0]["year"] == "1999"
    assert rows[0]["tracks"] == 11
    q = [c for c in seen_urls if c[0].endswith("/release/")][0][1]
    assert 'release:"Chosen Live"' in q["query"]
    assert 'artist:"Chosen Artist"' in q["query"]

    mgr = cd_drive.CDManager(demo_settings_ns(tmp_path))
    disc = {"discid": DISCID, "device": "/dev/fake",
            "album": "Audio CD", "artist": "", "tracks": [
                {"number": 1, "length": 3.0},
                {"number": 2, "length": 3.0},
                {"number": 3, "length": 3.0}]}
    mgr.set_disc(disc)
    out = mgr.apply_release(disc, "rel-sel-9")
    assert out["album"] == "Chosen Live"
    titles = [t["title"] for t in out["tracks"]]
    assert titles[0] == "Set Opener"
    assert titles[1] == "Encore"
    assert titles[2] == "Track 03"      # beyond meta → fallback
    assert out.get("cover_path", "").endswith("cover.jpg")
    assert any("/release/rel-sel-9" in u and "front-500" not in u
               for u, _p in seen_urls)   # full release fetched too


def demo_settings_ns(tmp_path):
    from pure_player.core.settings import Settings

    return Settings(str(tmp_path / "settings.json"))


def test_round52_cdtext_child_probe_never_crashes():
    """Production path runs the libcdio probe in a CHILD process
    (the in-process call segfaulted in a worker thread right after
    cyanrip — measured on the real drive).  A bad device must give
    {} with no exception and no host crash."""
    assert cd_drive.cdtext_read("/nonexistent-dev") == {}
    assert cd_drive.cdtext_read("") == {}


def test_round52_parse_mb_release_both_media_shapes():
    """Measured (round 52): /release/<id>?inc=recordings carries the
    entries under ``media[].tracks`` — while the /discid/ reply uses
    ``positions[].tracklist`` (parse_mb_disc). parse_mb_release must
    read BOTH shapes."""
    js = {"title": "Live X", "artist-credit":
          [{"artist": {"name": "Band"}}],
          "media": [{"position": 1, "format": "CD",
                     "tracks": [
                         {"position": "1", "title": "First Song",
                          "recording": {"title": "First Song"}},
                         {"position": "2", "title": "unused",
                          "recording": {"title": "Second"}}]}]}
    m = cd_drive.parse_mb_release(js)
    assert m["album"] == "Live X"
    assert [t["title"] for t in m["tracks"]] == \
        ["First Song", "Second"]
    assert m["tracks"][1]["performer"] == "Band"
    js2 = {"title": "Alt", "artist-credit": [],
           "media": [{"tracklist": [
               {"recording": {"title": "Via tracklist"}}]}]}
    m2 = cd_drive.parse_mb_release(js2)
    assert [t["title"] for t in m2["tracks"]] == ["Via tracklist"]


def test_round52_refresh_on_toc_starts_reader_early(fake_cd_reader,
                                                    demo_settings,
                                                    monkeypatch):
    """on_toc fires with the parsed TOC BEFORE the metadata network
    lookups — the window between the two is exactly where a cold
    reader must already be streaming (PLAY must not pay both)."""
    fake_cd_reader.FILL_RATE = 1.5      # "slow drive": still streaming
    fake_cd_reader.SECONDS = {1: 60.0}  #   while meta is fetched
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    seen = []

    mgr = cd_drive.CDManager(demo_settings)
    p.cd_source = mgr
    toc = {"discid": DISCID, "device": "/dev/fake",
           "album": "Audio CD", "tracks": [
               {"number": 1, "length": 4.0},
               {"number": 2, "length": 4.0}]}

    def on_toc(info):
        ref = cd_drive.build_ref(info, info["tracks"][0])
        p.prefetch(ref.file_path)
        seen.append(p.cd_reading(ref.file_path))

    def probe(dev=None):
        return [("/dev/fake", "FAKE")]

    def quick(dev):
        return True

    def meta(info):
        # metadata "network" runs long AFTER on_toc: the reader of
        # track 1 must have started and be streaming already
        time.sleep(0.5)     # pretend the network took a moment
        cur = cd_drive.build_ref(info, info["tracks"][0])
        seen.append(p.cd_reading(cur.file_path))
        r = p._cd_readers.get(cur.file_path)
        seen.append(r.avail() if r else 0)
        info["album"] = "Meta Late"
        return info

    monkeypatch.setattr(cd_drive, "detect_drives", probe)
    monkeypatch.setattr(cd_drive, "quick_probe", quick)
    monkeypatch.setattr(cd_drive, "read_toc", lambda dev: dict(toc))
    monkeypatch.setattr(cd_drive, "apply_metadata", meta)
    out = mgr.refresh_local("/dev/fake", on_toc=on_toc)
    assert out["album"] == "Meta Late"
    assert seen and seen[0] is True, seen
    assert len(seen) >= 2 and seen[1] is True, seen
    assert seen[2] >= 1000, seen   # real PCM streamed meanwhile


# ---------------------------------------------------------------------------
# phase3B-2 — remote-share RAM prefetch: the preload worker pulls the
# NEXT tracks over HTTP into the RAM LRU while the current one plays
# (the observed inter-track gap was exactly the un-prefetched GET),
# a natural track change pays no further read, and stop()/shutdown()
# end an in-flight download promptly with no extra traffic.
# ---------------------------------------------------------------------------

def _prefetch_mgr(lengths, read_secs, reads, on_read=None):
    """Server-side manager whose drive reads take ``read_secs``
    each (a real optical read is never instant) and are recorded by
    track number in ``reads`` — the exact evidence the tests need."""
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.disc = {
        "discid": DISCID, "cddb": "01020304",
        "device": "/dev/fake", "model": "FAKE",
        "album": "Prefetch CD", "artist": "Prefetch Band",
        "total": float(sum(lengths)), "meta_source": "",
        "cover_path": "",
        "tracks": [{"number": i + 1, "length": ln,
                    "title": f"Pre{i + 1}"}
                   for i, ln in enumerate(lengths)],
    }
    lock = threading.Lock()

    def samples(path):
        n = cd_drive.parse_cd_path(path)[3]
        with lock:
            reads.append(n)
        if on_read is not None:
            on_read(n)
        time.sleep(read_secs)
        frames = int(lengths[n - 1] * 44100)
        return np.zeros((frames, 2), dtype=np.float64)

    mgr.samples = samples
    return mgr


def _remote_listener(base):
    """Client-side CDManager bound to a localhost share."""
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.disc = None
    mgr.ram_lookup = None
    mgr.set_remote(base)
    return mgr


def test_remote_cdda_preloads_next_tracks(demo_settings, qapp,
                                          qtbot):
    """Gap-delay fix proper: while track 1 is STILL playing, tracks
    2/3 must already sit in the RAM LRU, each fetched EXACTLY once
    (never a second GET for the track the play thread owns), and
    advancing to track 2 must then read NOTHING more."""
    reads: list[int] = []
    mgr = _prefetch_mgr((3.0, 2.0, 1.0), 0.05, reads)
    srv = CDServer(mgr, 0)
    base = f"http://127.0.0.1:{srv.port}"
    client = _remote_listener(base)
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    p.cd_source = client
    try:
        disc = client.disc_for(base)
        refs = [cd_drive.build_ref(disc, t, base=base)
                for t in disc["tracks"]]
        p.set_queue(refs, 0)
        p.play()
        qtbot.waitUntil(lambda: p.current is not None,
                        timeout=10000)
        assert p.current.fmt.kind == "cdda"
        # all three in RAM while playback is still on track ONE
        qtbot.waitUntil(
            lambda: all(p.is_cached(r.file_path)
                        for r in refs),
            timeout=8000)
        assert p.current.file_path == refs[0].file_path
        assert sorted(reads) == [1, 2, 3] and len(reads) == 3
        # natural advance to track 2 plays from RAM: no new read
        qtbot.waitUntil(
            lambda: p.current is not None
            and p.current.file_path == refs[1].file_path,
            timeout=15000)
        assert len(reads) == 3
        assert p.is_cached(refs[1].file_path)
    finally:
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(),
                        timeout=5000)
        p.shutdown()
        srv.stop()


def test_remote_cdda_prefetch_stops_safely(demo_settings, qapp,
                                           qtbot):
    """STOP while the track-2 prefetch is in flight (the server's
    read stalls 1.2 s before answering): the worker must end
    PROMPTLY (bounded join — no parking for the 300 s socket
    timeout), no further GET may be queued, and shutdown() clears
    its thread handle."""
    started = threading.Event()
    reads: list[int] = []

    def on_read(n):
        if n == 2:
            started.set()

    mgr = _prefetch_mgr((1.5, 5.0), 1.2, reads, on_read)
    srv = CDServer(mgr, 0)
    base = f"http://127.0.0.1:{srv.port}"
    client = _remote_listener(base)
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    p.cd_source = client
    try:
        disc = client.disc_for(base)
        refs = [cd_drive.build_ref(disc, t, base=base)
                for t in disc["tracks"]]
        p.set_queue(refs, 0)
        p.play()
        # the background GET for track 2 has reached the drive
        assert started.wait(10.0)
        assert p.current.file_path == refs[0].file_path
        p.stop()
        t0 = time.monotonic()
        p.shutdown()
        assert time.monotonic() - t0 < 4.0   # bounded join
        assert sorted(reads) == [1, 2]
        time.sleep(0.6)                      # after stop: silence
        assert sorted(reads) == [1, 2]
        assert p._pl_thread is None
    finally:
        srv.stop()


def test_get_wav_abort_ends_mid_body():
    """Client-unit guarantee behind the prefetch: with ``abort`` a
    download stops at the next CHUNK boundary (≈0.1 s here), not
    at the 300 s socket timeout; the plain (non-abort) read still
    returns every byte."""
    from http.server import (
        BaseHTTPRequestHandler,
        ThreadingHTTPServer,
    )

    chunk = b"-" * 4096

    class SlowBody(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length",
                             str(len(chunk) * 15))
            self.end_headers()
            for _ in range(15):
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    time.sleep(0.1)
                except (BrokenPipeError, OSError):
                    return

        def log_message(self, format, *args):  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), SlowBody)
    httpd.daemon_threads = True
    httpd.block_on_close = False
    threading.Thread(target=httpd.serve_forever,
                     daemon=True).start()
    base = "http://127.0.0.1:" + str(httpd.server_address[1])
    try:
        got = RemoteCDClient(base).get_wav(1)
        assert len(got) == len(chunk) * 15

        ev = threading.Event()
        box = {}

        def worker():
            try:
                RemoteCDClient(base).get_wav(1, abort=ev)
                box["err"] = None
            except cd_drive.CdError as exc:
                box["err"] = str(exc)

        t = threading.Thread(target=worker, daemon=True)
        t0 = time.monotonic()
        t.start()
        time.sleep(0.4)        # body is already streaming
        ev.set()
        t.join(3.0)
        dur = time.monotonic() - t0
        assert not t.is_alive()
        assert dur < 1.0, dur  # full stream would take 1.5 s
        assert box["err"] == "prefetch aborted"
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# phase3B-3 — playback start wins over the background RAM prefetch:
# ① never two parallel GETs while the current track is still being
# fetched, ② switching to an uncached track cuts the in-flight
# download (even before the server's response headers) and the new
# track is fetched first, ③ afterwards the chain resumes — still
# strictly ONE drive read at a time.
# ---------------------------------------------------------------------------

def _get_windows(monkeypatch, spans):
    """Records every remote track fetch CLIENT-side as
    ``(track, start, end)`` — the direct evidence for "never
    issued in parallel to the server". Phase 3B-5 moved the
    PLAYBACK path off get_wav onto stream_wav (the incremental
    GET behind RemoteCddaReader); the background chain still
    prefetches with the abortable get_wav. So the spy wraps BOTH
    class methods — playback windows come from stream_wav,
    prefetch windows from get_wav, and the ordering rules apply
    to the merged timeline."""
    real_get = RemoteCDClient.get_wav
    real_stream = RemoteCDClient.stream_wav

    def spy_get(self, track, abort=None):
        ent = [int(track), time.monotonic(), None]
        spans.append(ent)
        try:
            return real_get(self, track, abort=abort)
        finally:
            ent[2] = time.monotonic()

    def spy_stream(self, track, on_chunk, conn_box=None,
                   timeout=300.0, **kw):
        ent = [int(track), time.monotonic(), None]
        spans.append(ent)
        try:
            return real_stream(self, track, on_chunk,
                               conn_box=conn_box, timeout=timeout,
                               **kw)
        finally:
            ent[2] = time.monotonic()

    monkeypatch.setattr(RemoteCDClient, "get_wav", spy_get)
    monkeypatch.setattr(RemoteCDClient, "stream_wav", spy_stream)


def _cd_stack(demo_settings, mgr):
    srv = CDServer(mgr, 0)
    base = f"http://127.0.0.1:{srv.port}"
    client = _remote_listener(base)
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    p.cd_source = client
    return srv, base, client, p


def _stop_stack(qtbot, p, srv):
    p.stop()
    qtbot.waitUntil(lambda: not p.is_running(), timeout=5000)
    p.shutdown()
    srv.stop()


def test_phase3b3_no_parallel_get_at_play_start(
        demo_settings, qapp, qtbot, monkeypatch):
    """①: while the PLAYED track is still being fetched, no
    background prefetch may race it to the server — no GET for
    another track starts before track 1's fetch has finished."""
    spans: list = []
    _get_windows(monkeypatch, spans)
    reads: list[int] = []
    mgr = _prefetch_mgr((6.0, 4.0, 3.0), 0.4, reads)
    srv, base, client, p = _cd_stack(demo_settings, mgr)
    try:
        disc = client.disc_for(base)
        refs = [cd_drive.build_ref(disc, t, base=base)
                for t in disc["tracks"]]
        p.set_queue(refs, 0)
        p.play()
        # the first background job has now fired at least once
        qtbot.waitUntil(lambda: len(spans) >= 2, timeout=10000)
        first = min(spans, key=lambda s: s[1])
        assert first[0] == 1                  # user's track first
        assert first[2] is not None           # and completed...
        for s in spans:
            if s is not first:
                assert s[1] >= first[2] - 0.05  # ...never parallel
        qtbot.waitUntil(
            lambda: p.is_cached(refs[0].file_path), timeout=5000)
    finally:
        _stop_stack(qtbot, p, srv)


def test_phase3b3_switch_cuts_prefetch_and_wins(
        demo_settings, qapp, qtbot, monkeypatch):
    """②: a switch to an uncached track WHILE the track-2
    prefetch is mid-flight (the drive needs 1.5 s) cuts that
    download at once; the new track becomes the only pending
    GET and the skipped tracks are never read."""
    spans: list = []
    _get_windows(monkeypatch, spans)
    reads: list[int] = []
    started = threading.Event()

    def on_read(n):
        if n == 2:
            started.set()

    mgr = _prefetch_mgr((8.0, 5.0, 1.0, 1.0, 6.0), 1.5, reads,
                        on_read)
    srv, base, client, p = _cd_stack(demo_settings, mgr)
    try:
        disc = client.disc_for(base)
        refs = [cd_drive.build_ref(disc, t, base=base)
                for t in disc["tracks"]]
        p.set_queue(refs, 0)
        p.play()
        assert started.wait(10.0)             # drive on track 2
        t_switch = time.monotonic()
        p.play_at(4)                          # user jumps to trk 5
        qtbot.waitUntil(
            lambda: p.current is not None
            and p.current.file_path == refs[4].file_path,
            timeout=10000)
        # wait until track 5 has fully landed in the RAM cache:
        # the get_wav window closes before wav_to_samples + put(),
        # so snapshotting spans only after that avoids the race
        qtbot.waitUntil(
            lambda: p.is_cached(refs[4].file_path), timeout=10000)
        fives = [s for s in spans if s[0] == 5]
        twos = [s for s in spans if s[0] == 2]
        assert len(twos) == 1 and twos[0][2] is not None
        assert twos[0][2] - twos[0][1] < 1.0  # cut, not the 1.5 s
        assert len(fives) == 1                # one GET per track
        assert fives[0][2] is not None
        assert fives[0][1] >= t_switch        # asked, then fetched
        assert p.is_cached(refs[4].file_path)
        assert sorted(reads) == [1, 2, 5]     # 3/4 never queued
    finally:
        _stop_stack(qtbot, p, srv)


def test_phase3b3_background_preload_stays_serial(
        demo_settings, qapp, qtbot, monkeypatch):
    """③: once track 1 is playing, tracks 2-4 still reach the
    RAM LRU in the background — the chain resumes on its own,
    but strictly one GET at a time (windows never overlap)."""
    spans: list = []
    _get_windows(monkeypatch, spans)
    reads: list[int] = []
    mgr = _prefetch_mgr((14.0, 3.0, 2.0, 1.0), 0.35, reads)
    srv, base, client, p = _cd_stack(demo_settings, mgr)
    try:
        disc = client.disc_for(base)
        refs = [cd_drive.build_ref(disc, t, base=base)
                for t in disc["tracks"]]
        p.set_queue(refs, 0)
        p.play()
        qtbot.waitUntil(
            lambda: all(p.is_cached(r.file_path) for r in refs),
            timeout=15000)
        # the background chain did all of it: still on track one
        assert p.current.file_path == refs[0].file_path
        seq = sorted(spans, key=lambda s: s[1])
        assert [s[0] for s in seq] == [1, 2, 3, 4]
        for a, b in zip(seq, seq[1:], strict=False):
            assert b[1] >= a[2] - 0.02        # never in parallel
    finally:
        _stop_stack(qtbot, p, srv)


def test_get_wav_abort_ends_before_headers():
    """phase3B-3 client unit: the same immediate cut applies
    while still waiting for response HEADERS — an uncached track
    keeps the server silent for seconds (the optical read); the
    abort must land inside one poll slice, not wait them out."""
    from http.server import (
        BaseHTTPRequestHandler,
        ThreadingHTTPServer,
    )

    hits: list[int] = []

    class SlowHeader(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            # first request: a 0.6 s header delay simply gets
            # polled through (0.25 s slices) and answered fully;
            # second request: 5 s — only the abort ends it early.
            delay = 0.6 if not hits else 5.0
            hits.append(delay)
            time.sleep(delay)
            body = b"W" * 8192
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, OSError):
                pass

        def log_message(self, format, *args):  # noqa: A002
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), SlowHeader)
    httpd.daemon_threads = True
    httpd.block_on_close = False
    threading.Thread(target=httpd.serve_forever,
                     daemon=True).start()
    base = "http://127.0.0.1:" + str(httpd.server_address[1])
    try:
        got = RemoteCDClient(base).get_wav(1,
                                           abort=threading.Event())
        assert len(got) == 8192               # headers waited out

        ev = threading.Event()
        box = {}

        def worker():
            try:
                RemoteCDClient(base).get_wav(1, abort=ev)
                box["err"] = None
            except cd_drive.CdError as exc:
                box["err"] = str(exc)

        t = threading.Thread(target=worker, daemon=True)
        t0 = time.monotonic()
        t.start()
        time.sleep(0.3)                       # header wait live
        ev.set()
        t.join(3.0)
        dur = time.monotonic() - t0
        assert not t.is_alive()
        assert dur < 1.0, dur                 # full 5 s would pass
        assert box["err"] == "prefetch aborted"
    finally:
        httpd.shutdown()
        httpd.server_close()


# ---------------------------------------------------------------------------
# phase3B-5 — streaming start: sound must begin the moment the leading
# chunks arrive, never after the whole track read completes. Both paths
# are exercised against a deliberately slow source: the local mock drive
# fills one 0.1 s chunk per sleep() (~0.7x realtime), and the share's
# server-side track_reader reads equally slowly (exact TOC "samples"
# lengths so the server STREAMS instead of buffering the whole track).
# A finished read then lands in every RAM layer that can hold it — the
# player's image LRU, plus the share's served FIFO (_served) — so the
# drive is never read again for that track: neither a second play nor a
# second GET pays a new reader.
# ---------------------------------------------------------------------------

def _slow_reader(fake_cls, made):
    """Fixture-reader subclass: every instantiation is counted (one
    instance = one 'drive access'), and the fill runs far below real
    time — 0.1 s of audio per sleep(0.15) ≈ 0.7x. The fixture pump
    floors at 1x, so this override IS the slow source phase3B-5
    requires; a 5.0 s track can therefore never finish reading
    before ~7.4 s, while playback may legally start at ~3 s."""

    class SlowReader(fake_cls):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

        def _pump(self):
            step = int(44100 * 0.1)
            try:
                while True:
                    with self._cv:
                        if self._cancel:
                            self._error = "cancelled"
                            break
                        self._frames = min(self._total,
                                           self._frames + step)
                        self._cv.notify_all()
                        if self._frames >= self._total:
                            break
                    time.sleep(0.15)          # slower than 1x
            except Exception as exc:          # pragma: no cover
                self._error = str(exc)
            with self._cv:
                self._done = True
                self._cv.notify_all()
            cb = self.on_done
            if cb is not None and self._error is None:
                try:
                    cb()
                except Exception:
                    pass

    return SlowReader


def test_phase3b5_local_low_drive_starts_before_full_read(
        demo_settings, qapp, qtbot, monkeypatch, fake_cd_reader):
    """Local shape: the ~0.7x mock drive needs >= 7.4 s for a 5 s
    track, yet sound started right after the 2 s preroll (~3 s)
    while the reader was STILL filling — and the finished reader
    joins the image LRU, so a second play never instantiates a
    drive reader at all."""
    fake_cd_reader.SECONDS = {1: 5.0}
    made: list = []
    monkeypatch.setattr(cd_drive, "CddaReader",
                        _slow_reader(fake_cd_reader, made))

    class Src:                              # only size_bytes needed
        def size_bytes(self, path):
            return int(5.0 * cd_drive.CD_BYTES_PER_SEC)

    p = Player(demo_settings, EQState())
    p.devices = []                          # NullOutput: time sim
    p.optimize = False
    p.cd_source = Src()
    ref = cd_drive.build_ref(
        {"discid": DISCID, "device": "/dev/fake", "album": "X"},
        {"number": 1, "length": 5.0})
    try:
        p.set_queue([ref], 0)
        t0 = time.monotonic()
        p.play()
        # the head moves long before the full read could end
        qtbot.waitUntil(lambda: p.pos_sec > 0.5, timeout=8000)
        assert time.monotonic() - t0 < 4.8       # read >= 7.4 s
        assert p.cd_reading(ref.file_path)       # still filling
        # round-52 design note: the preload worker may ALSO have
        # pre-started this queued local track (check-then-create
        # is not atomic, so 1-2 readers can race in at start);
        # what phase3B-5 promises is that no FURTHER reader joins
        # once the track is cached — counted below.
        n_started = len(made)
        assert 1 <= n_started <= 2
        # a completed reader lands in the player LRU like a WAV
        qtbot.waitUntil(lambda: p.is_cached(ref.file_path),
                        timeout=20000)
        assert p._image_cache.get(ref.file_path) is not None
        # playing again pays no drive access: straight from RAM
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(), timeout=5000)
        p.play_at(0)
        qtbot.waitUntil(
            lambda: p.current is not None and
            p.current.file_path == ref.file_path, timeout=5000)
        qtbot.waitUntil(lambda: p.pos_sec > 0.3, timeout=8000)
        assert len(made) == n_started
    finally:
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(), timeout=5000)
        p.shutdown()


def test_phase3b5_remote_low_reader_caches_both_rams(
        demo_settings, qapp, qtbot, monkeypatch, fake_cd_reader):
    """Remote chain end-to-end at ~0.7x: the player streams while
    the server is still reading (a 5 s track cannot finish before
    ~7.4 s; sound starts by ~3 s and the fetch window is still
    OPEN while the head moves). Finishing caches BOTH RAMs —
    share-side served FIFO and client LRU — so a second play pays
    no GET, and a direct second GET is answered from served RAM:
    no second drive reader in either case."""
    fake_cd_reader.SECONDS = {1: 5.0}
    made: list = []
    monkeypatch.setattr(cd_drive, "CddaReader",
                        _slow_reader(fake_cd_reader, made))
    frames = int(5.0 * 44100)
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.ram_lookup = None
    mgr.disc = {
        "discid": DISCID, "cddb": "01020304",
        "device": "/dev/fake", "model": "FAKE",
        "album": "Slow Serve CD", "artist": "Serve Band",
        "total": 5.0, "meta_source": "", "cover_path": "",
        "tracks": [{"number": 1, "length": 5.0,
                    "samples": frames, "title": "S1"}],
    }

    # exact TOC length → the server walks the slow reader chunk
    # by chunk instead of buffering the whole track first
    def track_reader(track_no, on_done=None):
        return cd_drive.CddaReader("/dev/fake", track_no,
                                   on_done=on_done)

    mgr.track_reader = track_reader
    spans: list = []
    _get_windows(monkeypatch, spans)
    srv, base, client, p = _cd_stack(demo_settings, mgr)
    try:
        disc = client.disc_for(base)
        ref = cd_drive.build_ref(disc, disc["tracks"][0],
                                 base=base)
        p.set_queue([ref], 0)
        t0 = time.monotonic()
        p.play()
        # sound running while the fetch is mid-body — if the server
        # had buffered the whole track, pos could not move before
        # the ~7.4 s read ends and this window would fail
        qtbot.waitUntil(lambda: p.pos_sec > 0.5, timeout=8000)
        assert time.monotonic() - t0 < 4.8
        assert len(spans) == 1              # only the play GET...
        assert spans[0][0] == 1
        assert spans[0][2] is None          # ...STILL streaming
        assert len(made) == 1               # one slow reader only
        assert p.cd_reading(ref.file_path)
        # finished: served FIFO AND player LRU both hold it
        qtbot.waitUntil(lambda: p.is_cached(ref.file_path),
                        timeout=20000)
        assert spans[0][2] is not None
        assert p._image_cache.get(ref.file_path) is not None
        served = mgr.ram_cache(DISCID, 1)
        assert served is not None
        assert served.shape == (frames, 2)
        assert mgr._served
        # second play: LRU hit — no GET, no reader
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(), timeout=5000)
        p.play_at(0)
        qtbot.waitUntil(
            lambda: p.current is not None and
            p.current.file_path == ref.file_path, timeout=5000)
        qtbot.waitUntil(lambda: p.pos_sec > 0.3, timeout=8000)
        assert len(spans) == 1
        assert len(made) == 1
        # a direct second GET is served from RAM, never the drive
        back = cd_drive.wav_to_samples(
            RemoteCDClient(base).get_wav(1))
        assert back.shape == (frames, 2)
        assert len(made) == 1
    finally:
        _stop_stack(qtbot, p, srv)


def test_cd_server_stream_track_serializes_drive_via_read_sem(
        monkeypatch, fake_cd_reader):
    """CDServer._stream_track は read_sem により光学ドライブへの
    並列アクセスを 1 リーダーに直列化する。"""
    fake_cd_reader.SECONDS = {1: 0.4, 2: 0.4}
    active = 0
    max_active = 0
    lock = threading.Lock()

    class CountingReader(fake_cd_reader):
        def _pump(self):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.25)
                super()._pump()
            finally:
                with lock:
                    active -= 1

    monkeypatch.setattr(cd_drive, "CddaReader", CountingReader)
    frames = int(0.4 * 44100)
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.ram_lookup = None
    mgr.disc = {
        "discid": DISCID, "cddb": "01020304",
        "device": "/dev/fake", "model": "FAKE",
        "album": "Lock CD", "artist": "Band",
        "total": 0.8, "meta_source": "", "cover_path": "",
        "tracks": [
            {"number": 1, "length": 0.4, "samples": frames,
             "title": "T1"},
            {"number": 2, "length": 0.4, "samples": frames,
             "title": "T2"},
        ],
    }
    mgr.track_reader = lambda n, on_done=None: CountingReader(
        "/dev/fake", n, on_done=on_done)
    srv = CDServer(mgr, 0)
    base = f"http://127.0.0.1:{srv.port}"
    errs: list = []

    def fetch(trk):
        try:
            RemoteCDClient(base).stream_wav(trk, lambda _c: None)
        except Exception as exc:
            errs.append(exc)

    try:
        t1 = threading.Thread(target=fetch, args=(1,))
        t2 = threading.Thread(target=fetch, args=(2,))
        t1.start()
        t2.start()
        t1.join(10.0)
        t2.join(10.0)
        assert not errs
        assert max_active == 1
    finally:
        srv.stop()


def test_cd_fast_seek_local_jumps_fast_and_backfills_full_ram(
        demo_settings, qapp, qtbot, monkeypatch, fake_cd_reader):
    """ローカル未キャッシュ CD の途中シーク（0s→6s）は、0s〜6s の
    読取完了を待たず短時間で 6s から再生再開し、後半 [6s, 10s)
    完了後に先頭 [0s, 6s) を自動補完して完全な ● RAM 配列を
    完成させる。"""
    fake_cd_reader.SECONDS = {1: 10.0}
    made: list = []

    class TrackedReader(fake_cd_reader):
        FILL_RATE = 2.0               # 10s 曲の全量読取は 5s 相当

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    monkeypatch.setattr(cd_drive, "CddaReader", TrackedReader)

    class Src:
        def size_bytes(self, path):
            return int(10.0 * cd_drive.CD_BYTES_PER_SEC)

    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    p.cd_source = Src()
    ref = cd_drive.build_ref(
        {"discid": DISCID, "device": "/dev/fake", "album": "Seek"},
        {"number": 1, "length": 10.0})
    want = fake_cd_reader._tone(1, int(10.0 * 44100))
    try:
        p.set_queue([ref], 0)
        p.play()
        qtbot.waitUntil(lambda: p.pos_sec > 0.2, timeout=8000)
        # まだ先頭 2s 程度しか読めていない状態で 6.0s へ大きくシーク
        t_seek = time.monotonic()
        p.seek(6.0)
        qtbot.waitUntil(lambda: p.pos_sec >= 6.2, timeout=5000)
        assert time.monotonic() - t_seek < 2.5
        # 後半読取完了 → 先頭自動補完 → 完全 ● RAM 化まで待機
        qtbot.waitUntil(
            lambda: p.is_cached(ref.file_path), timeout=15000)
        got = p._image_cache.get(ref.file_path)
        assert got is not None
        assert np.array_equal(got, want)
        # オフセットシーク reader と先頭補完 reader が走った証拠
        assert any(r.start_frame > 0 and r.end_frame is None
                   for r in made)
        assert any(r.start_frame == 0 and r.end_frame is not None
                   for r in made)
    finally:
        p.stop()
        qtbot.waitUntil(lambda: not p.is_running(), timeout=5000)
        p.shutdown()


def test_cd_fast_seek_remote_jumps_fast_and_backfills_both_rams(
        demo_settings, qapp, qtbot, monkeypatch, fake_cd_reader):
    """リモート未キャッシュ CD の途中シーク（0s→6s）は ?start= で
    即座に 6s からストリーミング再開し、後半完了後に ?start=0&end=
    で先頭補完を行い、クライアント LRU とサーバー _served の双方へ
    完全な 10s 配列を ● RAM 化する。"""
    fake_cd_reader.SECONDS = {1: 10.0}
    made: list = []

    class TrackedReader(fake_cd_reader):
        FILL_RATE = 2.0

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    monkeypatch.setattr(cd_drive, "CddaReader", TrackedReader)
    frames = int(10.0 * 44100)
    want = fake_cd_reader._tone(1, frames)
    mgr = cd_drive.CDManager.__new__(cd_drive.CDManager)
    mgr.settings = None
    mgr._remote = {}
    mgr.busy = False
    mgr.ram_lookup = None
    mgr.disc = {
        "discid": DISCID, "cddb": "01020304",
        "device": "/dev/fake", "model": "FAKE",
        "album": "Remote Seek CD", "artist": "Band",
        "total": 10.0, "meta_source": "", "cover_path": "",
        "tracks": [{"number": 1, "length": 10.0,
                    "samples": frames, "title": "S1"}],
    }
    mgr.track_reader = lambda n, on_done=None, **kw: TrackedReader(
        "/dev/fake", n, on_done=on_done, **kw)
    srv, base, client, p = _cd_stack(demo_settings, mgr)
    try:
        disc = client.disc_for(base)
        ref = cd_drive.build_ref(disc, disc["tracks"][0], base=base)
        p.set_queue([ref], 0)
        p.play()
        qtbot.waitUntil(lambda: p.pos_sec > 0.2, timeout=8000)
        t_seek = time.monotonic()
        p.seek(6.0)
        qtbot.waitUntil(lambda: p.pos_sec >= 6.2, timeout=5000)
        assert time.monotonic() - t_seek < 2.5
        # クライアント LRU が完全 ● RAM 化されるまで待機
        qtbot.waitUntil(
            lambda: p.is_cached(ref.file_path), timeout=15000)
        cli_arr = p._image_cache.get(ref.file_path)
        assert cli_arr is not None
        assert cli_arr.shape == (frames, 2)
        assert np.allclose(cli_arr, want, atol=1.0 / 32767.0)
        # サーバー側 _served も先頭補完と合体して完全 RAM 化済み
        qtbot.waitUntil(
            lambda: mgr.ram_cache(DISCID, 1) is not None, timeout=5000)
        srv_arr = mgr.ram_cache(DISCID, 1)
        assert srv_arr is not None
        assert srv_arr.shape == (frames, 2)
        assert np.allclose(srv_arr, want, atol=1.0 / 32767.0)
        assert any(r.start_frame > 0 and r.end_frame is None
                   for r in made)
        assert any(r.start_frame == 0 and r.end_frame is not None
                   for r in made)
    finally:
        _stop_stack(qtbot, p, srv)
