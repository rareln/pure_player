"""Playback controller: queue/repeat/shuffle logic + Null-output clock
+ CUE image slicing (gapless windows)."""
from __future__ import annotations

import shutil

import numpy as np
import pytest

from pure_player.core.dsp_eq import Band, EQState
from pure_player.core.models import FormatInfo, TrackRef
from pure_player.core.player import Player


@pytest.fixture()
def player(demo_settings, qapp):
    p = Player(demo_settings, EQState())
    p.devices = []
    p.optimize = False
    yield p
    p.stop()


def _refs(db, title):
    from pure_player.core import library_db
    al = next(a for a in db.albums() if a["title"] == title)
    return [library_db.row_to_ref(r) for r in
            db.album_tracks(al["id"])]


def test_null_playback_advances(demo_db, player, qtbot):
    refs = _refs(demo_db, "Live Takes")
    player.set_queue(refs, 0)
    seen = []
    player.positionChanged.connect(lambda p, d: seen.append(
        (p, d)))
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    assert player.current.title
    qtbot.waitUntil(
        lambda: bool(seen) and seen[-1][0] > 0.4,
        timeout=4000)
    player.stop()
    qtbot.waitUntil(lambda: player.current is None,
                    timeout=3000)
    assert max(d for _p, d in seen) == pytest.approx(
        6.0, abs=0.2)


def test_image_window_used(demo_db, player, qtbot):
    """The CUE image track 2 must play exactly samples 352800..617400
    (6.0 s) — the same RAM data sliced by INDEX."""
    refs = _refs(demo_db, "Demo 統合アルバム")
    t2 = refs[1]
    assert t2.start_sample == 8 * 44100
    assert t2.end_sample == 14 * 44100
    player.set_queue([t2], 0)
    durs = []
    player.positionChanged.connect(lambda p, d: durs.append(d))
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    qtbot.waitUntil(
        lambda: bool(durs) and max(durs) > 0, timeout=3000)
    player.stop()
    assert max(durs) == pytest.approx(6.0, abs=0.15)


def test_next_prev_repeat(demo_db, player):
    refs = _refs(demo_db, "Multi File Album")
    player.set_queue(refs, 0)
    assert player._current_item() is refs[0]
    player.next_track(False)
    assert player._current_item() is refs[1]
    player.prev_track()
    assert player._current_item() is refs[0]
    player._order_pos = 3
    player.repeat = Player.REPEAT_OFF
    player.next_track(auto=True)
    assert player._current_item() is None
    player.repeat = Player.REPEAT_ALL
    player._order_pos = 3
    player.next_track(auto=True)
    assert player._current_item() is refs[0]
    player.shuffle = True
    player._rebuild_order()
    assert sorted(player._order) == [0, 1, 2, 3]


def test_play_after_natural_end_restarts(demo_db, player):
    """Measured regression: after the album ends naturally,
    _order_pos == len(queue) made the PLAY button a silent no-op."""
    refs = _refs(demo_db, "Multi File Album")
    player.set_queue(refs, 0)
    player._order_pos = len(refs) - 1
    player.next_track(auto=True)          # past the end
    assert player._current_item() is None
    player.play()
    assert player._order_pos == 0
    player.stop()


def test_next_prev_clamp_invalid_position(demo_db, player):
    refs = _refs(demo_db, "Multi File Album")
    player.set_queue(refs, 0)
    player._order_pos = 99
    player.prev_track()
    assert 0 <= player._order_pos < len(refs)


def test_repeat_one_loops_without_backend(demo_db, player):
    """Measured regression: REPEAT ONE fell through to the next track
    because the backend is already torn down at natural end."""
    refs = _refs(demo_db, "Multi File Album")
    player.set_queue(refs, 0)
    player.repeat = Player.REPEAT_ONE
    player.backend = None
    player.next_track(auto=True)
    assert player._current_item() is refs[0]


def test_track_error_skips_and_continues(demo_db, player, qtbot):
    """A broken file must not stop the album: skip to the next track
    and report the error."""
    refs = _refs(demo_db, "Multi File Album")
    played = []
    errs = []
    tracks = []
    player.errorRaised.connect(errs.append)
    player.trackChanged.connect(lambda r: tracks.append(r.title))

    def fake(item):
        played.append(item.title)
        if len(played) == 1:
            raise RuntimeError("broken file")
        player.stop()

    player._play_item = fake
    player.set_queue(refs, 0)
    player.play()
    # cross-thread signals are queued: the wait must include them or
    # the asserts race the event queue under full-suite load (flake)
    qtbot.waitUntil(lambda: len(played) >= 2 and len(errs) >= 1
                    and len(tracks) >= 2, timeout=8000)
    assert any("broken file" in e for e in errs)
    assert tracks[0] == refs[0].title
    assert tracks[1] == refs[1].title
    player.stop()


def test_play_right_after_stop_restarts(demo_db, player, qtbot):
    """stop() only flags the worker; play() called with no pause
    must still start via the thread-end restart (measured race on
    the real library where decoding a large WAV outlasts any
    join())."""
    refs = _refs(demo_db, "Live Takes")
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    player.stop()
    player.play()                  # immediately, no wait
    qtbot.waitUntil(
        lambda: player.is_running() and player.current is not None,
        timeout=4000)


def test_stop_cancels_pending_restart(demo_db, player, qtbot):
    """STOP pressed again while a restart is pending must NOT
    auto-restart when the winding-down thread finally exits."""
    refs = _refs(demo_db, "Live Takes")
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    player.stop()
    player.play()
    player.stop()                  # STOP pressed again
    qtbot.waitUntil(lambda: not player.is_running(), timeout=4000)
    qtbot.wait(700)
    assert not player.is_running()
    assert player.current is None


def test_wav_cache_lru(demo_settings):
    from pure_player.core.player import _WavCache
    c = _WavCache(128 << 20)          # floor is 128MB
    a1 = np.zeros((1000, 2))          # 16KB
    a2 = np.ones((1000, 2))
    c.put("/x/one.wav", a1)
    c.put("/x/two.wav", a2)
    assert c.get("/x/two.wav") is not None
    # LRU floor keeps at least the newest entries
    c.max = 16384
    c.put("/x/three.wav", np.ones((1000, 2)))
    assert c.get("/x/one.wav") is None
    assert c.get("/x/three.wav") is not None


def test_prefetch_then_replay_uses_cache(demo_db, player,
                                         qtbot):
    """A prefetched WAV is already in the RAM cache, and replaying
    the SAME file reuses the cache (no re-decode) — the mechanism
    behind instant album-to-album revisits."""
    refs = _refs(demo_db, "Live Takes")
    path = refs[0].file_path
    assert player._image_cache.get(path) is None
    player.prefetch(path)
    qtbot.waitUntil(
        lambda: player._image_cache.get(path) is not None,
        timeout=3000)
    cached = player._image_cache.get(path)
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    qtbot.wait(150)
    assert player._image_cache.get(path) is cached
    player.stop()
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    qtbot.wait(120)
    assert player._image_cache.get(path) is cached
    player.stop()


def test_prefetch_single_file_albums_cached(demo_db, player,
                                           qtbot):
    """Plain (non-CUE) WAV tracks must also land in the LRU cache —
    previously only CUE images were stored, so revisiting any
    multi-file album re-paid the full decode every time."""
    refs = _refs(demo_db, "Multi File Album")
    paths = [r.file_path for r in refs]
    assert all(p.endswith(".wav") for p in paths)
    player.set_queue(refs[:1], 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    qtbot.wait(200)
    assert player._image_cache.get(paths[0]) is not None
    player.stop()


def test_midplay_mode_switch_restarts_engine(demo_db, player,
                                             qtbot, monkeypatch):
    """Round 26: switching Pure Direct ↔ Desktop while playing must
    restart the SAME track on the other engine (user: "ALSAに変えた
    のに OUT が PipeWire のまま／再生が続かない")."""
    monkeypatch.setattr(player, "alsa_devices", [])
    refs = _refs(demo_db, "Live Takes")
    player.set_queue(refs[:1], 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    qtbot.waitUntil(lambda: player.pos_sec > 1.0, timeout=4000)
    pos_at_switch = player.pos_sec
    errs = []
    player.errorRaised.connect(errs.append)
    player.set_mode("pure")     # no ALSA device → clean fallback
    assert player.mode == "pure"
    # playback must CONTINUE on the other engine (rebuilt backend),
    # resumed from (not before) the switch position
    qtbot.waitUntil(
        lambda: player.is_running()
        and player.pos_sec >= pos_at_switch - 0.1
        and player.pos_sec > pos_at_switch + 0.4,
        timeout=6000)
    # errorRaised is queued from the player thread: under load its
    # delivery can lag the position progress — wait for it rather
    # than race (same stabilisation pattern as the batch-5 fix).
    qtbot.waitUntil(
        lambda: any("ALSA 排他出力" in e for e in errs),
        timeout=3000)
    player.stop()
    assert player.mode == "pure"


def test_set_device_follows_output_and_path(demo_db, player,
                                            qtbot, monkeypatch):
    """Round 35: the output-selector choice must drive the ACTUAL
    target: _pick_alsa_dev (over settings priority), the standby
    predict_path, and a running engine (re-opened live at the same
    position via the _switch mechanism)."""
    from pure_player.core.backends.base import OutputDevice
    fake = [
        OutputDevice("hw:1,0", "RME Fake One", "alsa-hw"),
        OutputDevice("hw:2,0", "HDA Fake Two", "alsa-hw"),
    ]
    monkeypatch.setattr(player, "alsa_devices", fake)
    monkeypatch.setattr(player, "devices", [])
    seen = []
    player.pathChanged.connect(lambda: seen.append(1))
    player.mode = "pure"
    player.settings.set("priority_dac", "hw:1,0")
    # explicit choice beats settings priority, and clears back to it
    player.set_device("hw:2,0")
    assert player.device_override == "hw:2,0"
    assert seen, "pathChanged must fire for the header"
    assert player._pick_alsa_dev().id == "hw:2,0"
    # v1.6.5: idle DAC chip omits device name ("—"); active_dac_label() tracks it
    assert player.predict_path() == ("ALSA", "—")
    assert "HDA Fake Two" in player.active_dac_label()
    player.set_device("")
    assert player._pick_alsa_dev().id == "hw:1,0"
    # running playback re-opens on the new target and CONTINUES
    # (no ALSA hw for the fake ids → clean fallback, same as the
    # midplay-mode test contract)
    player.mode = "desktop"
    refs = _refs(demo_db, "Live Takes")
    player.set_queue(refs[:1], 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    qtbot.waitUntil(lambda: player.pos_sec > 1.0, timeout=4000)
    pos_at = player.pos_sec
    player.set_device("hw:2,0")
    qtbot.waitUntil(
        lambda: player.is_running()
        and player.pos_sec >= pos_at - 0.1
        and player.pos_sec > pos_at + 0.4,
        timeout=6000)
    assert player.device_override == "hw:2,0"
    player.stop()


class _FakeAlsaBackend:
    """Minimal stand-in for AlsaExclusiveOutput on a fake hw: id."""

    def __init__(self, dev, bits, buffer_us=500000):
        from pure_player.core.backends.base import OutputDevice
        self.device = OutputDevice(dev.id, dev.name, "alsa-hw")
        self._done = 0.0
        self.closed = False

    def open(self, rate, ch):
        self.rate, self.channels = rate, ch
        return True

    def set_source_bits(self, bits):
        pass

    def write(self, samples):
        self._done += samples.shape[0] / self.rate
        import time
        time.sleep(min(0.05, max(0.0, self._done)))

    def drain(self):
        pass

    def close(self):
        self.closed = True

    def flush(self):
        pass


def test_pure_switch_suspends_and_resumes_sink(demo_db, player,
                                               qtbot, monkeypatch):
    """Measured: PipeWire holds the DAC for seconds after our own
    stream closes (idle-suspend) and ignores suspend requests while
    a stream is connected. So the player must (a) suspend the sink
    AFTER closing the old stream, before opening hw:, and (b) resume
    it whenever the ALSA backend is released."""
    from pure_player.core.backends import alsa_output as amod
    from pure_player.core.backends import base as bmod
    calls = []
    monkeypatch.setattr(bmod, "suspend_sink_for_hw",
                        lambda hw, on: calls.append((hw, on)) or True)
    monkeypatch.setattr(amod, "AlsaExclusiveOutput",
                        _FakeAlsaBackend)
    from pure_player.core.backends.base import OutputDevice
    player.alsa_devices = [OutputDevice("hw:9,0", "Fake DAC",
                                       "alsa-hw")]
    refs = _refs(demo_db, "Live Takes")
    player.mode = "pure"
    player.set_queue(refs[:1], 0)
    player.play()
    qtbot.waitUntil(
        lambda: isinstance(player.backend, _FakeAlsaBackend),
        timeout=4000)
    assert ("hw:9,0", True) in calls
    player.stop()
    qtbot.waitUntil(lambda: player.current is None, timeout=3000)
    assert ("hw:9,0", False) in calls        # handed back to PipeWire


def test_find_sink_for_card_parses_c_locale():
    """Pure-function parser behind suspend_sink_for_hw; the ja locale
    prints 名前:/状態: instead (measured) which is why pactl runs get
    LC_ALL=C — the parser must then find nothing in localized output,
    and the right sink in C-locale output."""
    from pure_player.core.backends.base import find_sink_for_card
    c_out = """Sink #62
        State: RUNNING
        Name: alsa_output.usb-RME_Babyface.analog-stereo
        Driver: PipeWire
        Properties:
                alsa.card = "0"
                alsa.card_name = "Babyface (23380862)"
                api.alsa.card = "0"
        Sink #64
        State: SUSPENDED
        Name: alsa_output.pci-0000.hdmi-stereo
        Properties:
                alsa.card = "3"
"""
    assert find_sink_for_card(c_out, "0") == (
        "alsa_output.usb-RME_Babyface.analog-stereo")
    assert find_sink_for_card(c_out, "3") == (
        "alsa_output.pci-0000.hdmi-stereo")
    assert find_sink_for_card(c_out, "7") is None
    ja_out = ("シンク #62\n"
              "\t状態: RUNNING\n"
              "\t名前: alsa_output.usb-RME_Babyface"
              ".analog-stereo\n"
              '\t\talsa.card = "0"\n')
    assert find_sink_for_card(ja_out, "0") is None


def test_queue_panel_edit_anchors_round38(demo_db, player, qtbot):
    """Round 38 (core): insert/remove/move on the LIVE queue keep
    the position pointer on the playing track (the Play Queue panel
    edits in place; playback must never skip to the wrong song)."""
    refs = _refs(demo_db, "Demo 統合アルバム")
    assert len(refs) >= 3
    player.set_queue(refs, 0)
    player.play_at(1)
    qtbot.waitUntil(lambda: player.current is not None,
                   timeout=5000)
    assert player.current_queue_index() == 1
    ids = [r.track_id for r in player.queue]

    extra = _refs(demo_db, "Multi File Album")[0]
    player.insert_queue(2, [extra])
    assert [r.track_id for r in player.queue][2] == extra.track_id
    # inserted AFTER the playing row → the playing row (index 1)
    # is not shifted and the pointer must not move
    assert player.current_queue_index() == 1
    y = _refs(demo_db, "Multi File Album")[1]
    player.insert_queue(1, [y])
    # now the insertion point is before the playing row → shift
    assert player.current_queue_index() == 2
    assert player.queue[2].track_id == ids[1]
    # remove BOTH inserted rows at once (multi-row delete)
    player.remove_queue([1, 3])
    assert [r.track_id for r in player.queue] == ids
    assert player.current_queue_index() == 1

    # move a NON-playing row before the playing row ([2] -> before
    # row 1): the playing row shifts down by one — pointer follows
    player.move_queue_block([2], 1)
    new_ids = [r.track_id for r in player.queue]
    assert new_ids == [ids[0], ids[2], ids[1]]
    assert player.current_queue_index() == 2
    assert player.current.track_id == ids[1]

    # move the PLAYING row itself to the front
    player.move_queue_block([2], 0)
    new_ids = [r.track_id for r in player.queue]
    assert new_ids == [ids[1], ids[0], ids[2]]
    assert player.current_queue_index() == 0
    assert player.current.track_id == ids[1]
    player.move_queue_block([0], 3)
    assert player.current_queue_index() == 2

    # remove a row BEFORE the playing one → pointer shifts
    player.remove_queue([0])
    assert player.current_queue_index() == 1

    # removing the playing row itself: its successor (none here —
    # it was the last row) parks the pointer past the end so the
    # track that is already sounding simply ends the play (no
    # silent jump back to a previous track)
    was = player.current
    player.remove_queue([1])
    assert player.current is was
    assert player.current_queue_index() == -1
    assert len(player.queue) == len(refs) - 2

    player.clear_queue()
    assert player.queue == []
    assert player.current_queue_index() == -1
    player.stop()


def test_round48_wavcache_usage_lru_mlock(demo_settings,
                                          monkeypatch):
    """Round 48: exact byte usage for the live readout, optional
    mlock with munlock on LRU eviction, graceful no-privilege."""
    import pure_player.core.player as P
    from pure_player.core.player import _WavCache
    locked: list[int] = []
    unlocked: list[int] = []
    monkeypatch.setattr(
        P.optimizer, "try_mlock",
        lambda a: (locked.append(a.nbytes) or (True, "ok")))
    monkeypatch.setattr(
        P.optimizer, "unlock", lambda a: unlocked.append(a.nbytes))
    c = _WavCache(128 << 20)
    c.max = 24000
    a = np.zeros((512, 2))
    b = np.zeros((512, 2))
    d = np.zeros((512, 2))
    assert c.usage() == 0 and c.count() == 0 and c.locked_count() == 0
    c.put("x.wav", a, mlock=True)
    assert c.usage() == a.nbytes and c.locked_count() == 1
    assert c.get("x.wav") is a
    c.put("y.wav", b, mlock=True)
    assert c.usage() == 2 * b.nbytes
    c.put("z.wav", d)                    # over cap -> LRU drops x.wav
    assert c.count() == 2 and c.usage() == 2 * b.nbytes
    assert c.get("x.wav") is None and c.get("z.wav") is d
    assert unlocked == [a.nbytes]        # evicted pinned buffer munlocked
    assert locked == [a.nbytes, b.nbytes]
    assert c.locked_count() == 1
    # no OS privilege -> try_mlock False must not raise (graceful)
    monkeypatch.setattr(P.optimizer, "try_mlock",
                        lambda a: (False, "Operation not permitted"))
    c.put("w.wav", np.ones((512, 2)), mlock=True)
    assert c.get("w.wav") is not None


def test_round48_preload_fills_queue_cache(demo_db, player, qtbot):
    """Round 48: playing ONE track of a multi-file album triggers
    the background worker to decode the REST of the queue into the
    RAM cache (up to the cap), and cache_status reports it."""
    from pure_player.core import library_db
    al = next(a for a in demo_db.albums()
              if a["title"] == "Multi File Album")
    refs = [library_db.row_to_ref(r)
            for r in demo_db.album_tracks(al["id"])]
    assert len(refs) >= 3
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None, timeout=3000)
    qtbot.waitUntil(
        lambda: player._image_cache.count() >= len(refs),
        timeout=5000)
    st = player.cache_status()
    assert st["usage"] > 0 and st["cap"] == player._image_cache.max
    assert st["entries"] == len(refs) and st["locked"] == 0
    assert all(player._image_cache.get(r.file_path) is not None
               for r in refs)
    player.stop()


def test_round48_preload_cue_shares_one_image(demo_db, player, qtbot):
    """Round 48: the image-CUE album's preloaded tracks must NOT
    duplicate the decoded image — ONE cache entry, shared."""
    from pure_player.core import library_db
    al = next(a for a in demo_db.albums()
              if a["title"] == "Demo 統合アルバム")
    refs = [library_db.row_to_ref(r)
            for r in demo_db.album_tracks(al["id"])]
    assert refs[1].start_sample > 0
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None, timeout=3000)
    qtbot.waitUntil(
        lambda: player._image_cache.count() >= 1, timeout=5000)
    qtbot.wait(400)
    keys = list(player._image_cache._d.keys())
    assert all("#" not in k for k in keys)      # no per-track windows
    assert len(set(k.split("#")[0] for k in keys)) == 1
    arr = player._image_cache.get(refs[0].file_path)
    assert arr is not None
    data2, off2 = player._load_wav(refs[1].file_path,
                                   refs[1].start_sample,
                                   refs[1].end_sample)
    assert off2 == refs[1].start_sample
    assert np.may_share_memory(arr, data2)      # same RAM, no 2nd decode
    assert player._image_cache.count() == len(keys)  # unchanged
    player.stop()


def test_round49_spectrum_tap_from_playback(demo_db, player,
                                            qtbot):
    """Round 49: the COVER VIEW graphic reads REAL energies taken
    off the decoded play buffer (works for every backend).  The
    first Multi File demo track is TONE[2] = 392 Hz — the energy
    must land in the log band covering 392 Hz, not random bins."""
    refs = _refs(demo_db, "Multi File Album")
    assert len(refs) >= 1
    player.set_queue(refs[:1], 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=3000)
    bands: list = []

    def hot():
        bands[:] = player.spectrum()
        return sum(bands) > 0.3
    qtbot.waitUntil(hot, timeout=5000)
    assert len(bands) == 96            # round 50: 96 log bands
    top = max(range(96), key=lambda i: bands[i])
    assert 40 <= top <= 42           # 392 Hz lives in band 41
    assert all(v >= 0.0 for v in bands)
    assert player.is_audible() is True
    player.stop()
    qtbot.waitUntil(lambda: not player.is_audible(),
                    timeout=3000)


def test_round50_spectrum_gaps_tilt_agc(player):
    """Round 50 core: (1) 4096-pt + log-axis gap interpolation —
    a broadband input must light up ALL 96 bands, incl. the ones
    above Nyquist at low rates (no dead 'missing-teeth' bar),
    (2) the +14 dB visual tilt makes the right half of a flat
    (1/f-free) spectrum clearly taller than the left,
    (3) AGC lifts a whisper-quiet signal into a visible range."""
    from pure_player.core.player import SPEC_BANDS
    rng = np.random.default_rng(11)

    def tap(chunk, rate):
        player._spec_agc = -60.0
        player._spectrum_tap(chunk, rate)
        return np.asarray(player.spectrum())

    v = tap(rng.standard_normal((11025, 2)) * 0.2, 44100)
    assert len(v) == SPEC_BANDS == 96
    assert bool((v > 0).all())            # zero dead bands: none
    run = 0
    worst = 0
    for x in v:                          # no 3-band gap runs
        run = run + 1 if x <= 0.0 else 0
        worst = max(worst, run)
    assert worst < 3
    lo = float(v[:16].mean())
    hi = float(v[-16:].mean())
    assert hi > lo + 0.05                # tilt makes highs live

    quiet = tap(rng.standard_normal((11025, 2)) * 0.002, 44100)
    assert float(quiet.max()) > 0.2      # AGC normalizes the AGC

    lowrate = tap(rng.standard_normal((11025, 2)) * 0.2, 16000)
    assert bool((lowrate > 0).all())     # >Nyquist bands: filled

    t = np.arange(11025) / 44100.0
    tone = np.stack([0.4 * np.sin(2 * np.pi * 392.0 * t)] * 2,
                    axis=1)
    vt = tap(tone, 44100)
    assert 40 <= int(np.argmax(vt)) <= 42


# =====================================================================
# batch2 (final-audit round): engine continuity / open-ended CUE /
# shutdown joining / forced- vs user-bypass separation
# =====================================================================

def test_batch2_open_ended_cue_tail_plays(demo_db, player, qtbot):
    """C-01: a CUE image's LAST track has no end index; libraries
    store end_sample=0.  The old slicing made data[s0:0] — the final
    track of EVERY image album played nothing.  0/None now means
    "to the end" everywhere."""
    from pure_player.core import riff_wav

    refs = _refs(demo_db, "Demo 統合アルバム")
    last = refs[-1]
    assert not last.end_sample                 # open-ended tail
    assert player._norm_end(0) is None
    assert player._norm_end(None) is None
    assert player._norm_end(123) == 123
    arr, off = player._load_wav(last.file_path,
                                last.start_sample,
                                last.end_sample)
    total, _ch, _b = riff_wav.frame_info(last.file_path)
    assert off == last.start_sample
    assert arr.shape[0] == total - last.start_sample > 0

    seen = []
    player.positionChanged.connect(lambda p, d: seen.append(d))
    player.set_queue([last], 0)
    player.play()
    try:
        qtbot.waitUntil(lambda: bool(seen) and seen[-1] > 0.5,
                        timeout=6000)
    finally:
        player.stop()


def test_batch2_gapless_same_handle_and_no_filter_reset(
        demo_db, player, qtbot):
    """H-08: consecutive same-format tracks must NOT close/re-open
    the output (the re-open WAS the audible gap) and must not reset
    the BiquadBank state at the seam.  One track end → next track
    start: one live backend handle, zero filter resets."""
    import time as _t

    st = player.eq_state
    st.enabled = True
    st.bands = [Band("peaking", 1000, 6.0, 1.0)]
    st.bump()

    made = []
    orig_make = player._make_output

    def spy_make(rate, ch, item):
        out = orig_make(rate, ch, item)
        made.append((item.title, out))
        return out

    player._make_output = spy_make
    resets = []
    orig_reset = player.bank.reset

    def spy_reset():
        resets.append(_t.monotonic())
        orig_reset()

    player.bank.reset = spy_reset

    refs = _refs(demo_db, "Multi File Album")
    tracks = []
    player.trackChanged.connect(lambda r: tracks.append(
        r.title))
    player.set_queue(refs[:2], 0)
    player.play()
    try:
        qtbot.waitUntil(lambda: len(tracks) >= 2, timeout=15000)
        qtbot.waitUntil(lambda: player.pos_sec > 0.5,
                        timeout=6000)
        assert len(made) >= 2
        assert made[0][1] is not None
        assert made[1][1] is made[0][1], (
            "track 2 re-opened the engine (gap!)")
        # exactly one reset: the one the initial start performs;
        # the seam itself must not reset the filter state
        assert len(resets) <= 1
    finally:
        player.stop()


def test_batch2_midplay_engine_switch_continues_position(
        demo_db, player, qtbot):
    """H-05: switching the engine mid-track (here: into Pure Direct
    while NO ALSA device exists in the isolated env) must keep the
    SAME track playing from the SAME position, and the player must
    honestly mark the fallback (_alsa_failed) so the UI can show the
    effective engine."""
    refs = _refs(demo_db, "Live Takes")
    player.set_queue(refs, 0)
    player.play()
    try:
        qtbot.waitUntil(lambda: player.pos_sec >= 1.0,
                        timeout=8000)
        before = player.pos_sec
        errs = []
        player.errorRaised.connect(lambda m: errs.append(m))
        player.set_mode("pure")
        qtbot.waitUntil(
            lambda: player.pos_sec >= before + 0.8,
            timeout=8000)
        assert player.current is not None
        assert player.current.file_path == refs[0].file_path
        assert player._alsa_failed is True   # real state: ALSA gone
        assert player.eq_state.forced_bypass is False
        assert any("ALSA" in m for m in errs)
    finally:
        player.stop()


def test_batch2_forced_bypass_preserves_user_bypass(demo_settings,
                                                    qapp):
    """H-05 semantics: Pure Direct FORCES bit-perfect through
    forced_bypass only — the user's own EQ BYPASS (and its JSON
    persistence) survives a Pure⇄Desktop round trip untouched."""
    from pure_player.core.dsp_eq import EQState

    st = EQState()
    st.enabled = True
    st.bypass = True                     # the USER bypassed EQ
    p = Player(demo_settings, st)
    try:
        assert p.bank.active is False     # effective = user bypass
        p.set_mode("pure")
        assert p.eq_state.forced_bypass is True
        p.set_mode("desktop")
        assert p.eq_state.forced_bypass is False
        assert p.eq_state.bypass is True  # user intent intact
        st2 = EQState.from_json(p.eq_state.to_json())
        assert st2.bypass is True
        assert st2.forced_bypass is False
        assert st2.enabled is True
    finally:
        p.shutdown()


@pytest.mark.skipif(shutil.which("ffmpeg") is None,
                    reason="needs ffmpeg")
def test_batch2_shutdown_joins_all_workers_and_reaps_streams(
        demo_settings, qapp, tmp_path):
    """The final-audit exit contract: Player.shutdown() JOINs the
    playback + preload threads, terminates every ffmpeg child (no
    zombies), releases the RAM cache, and is idempotent."""
    import subprocess
    import threading

    from pure_player.core import decoder as dec

    kept = []

    class TrackingFF(dec.FFStream):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            kept.append(self)

    orig_ff = dec.FFStream
    dec.FFStream = TrackingFF
    fl = tmp_path / "99.shutdown probe.flac"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "sine=frequency=440:duration=6:sample_rate=44100",
         str(fl)], check=True)
    ref = TrackRef(
        track_id=999001, album_id=1, number=1,
        title="shutdown probe", performer="t",
        file_path=str(fl), start_sample=0, end_sample=0,
        duration=6.0,
        fmt=FormatInfo(kind="flac", rate=44100, bits=16,
                       channels=2))
    p = Player(demo_settings, EQState())
    try:
        before = set(threading.enumerate())
        p.set_queue([ref], 0)
        p.play()
        t0 = __import__("time").time()
        while __import__("time").time() - t0 < 8 and p.pos_sec < \
                1.0:
            qapp.processEvents()
            __import__("time").sleep(0.05)
        assert p.pos_sec >= 0.5, "ffmpeg stream must be running"
        p.shutdown(timeout=3.0)
        assert p._thread is None and p._pl_thread is None
        assert not p.is_running()
        leftover = set(threading.enumerate()) - before
        assert not leftover, f"threads leaked: {leftover}"
        for st_ in kept:
            assert st_._proc is None or \
                st_._proc.poll() is not None, "ffmpeg zombie"
            assert st_._err_thread is None
        p.shutdown()                        # idempotent
    finally:
        dec.FFStream = orig_ff


def test_batch2_get_tid_tracks_the_real_thread():
    """sys._current_frames-based: SCHED_FIFO must be applied to the
    PLAYBACK thread's kernel id — a wrong/mocked tid silently sets
    the GUI thread real-time instead (or fails). The gettid fallback
    (threading.get_native_id) must return the same kernel value."""
    import threading

    from pure_player.core import optimizer

    assert optimizer.get_tid() > 0
    got = {}

    def work():
        got["tid"] = optimizer.get_tid()
        got["native"] = threading.get_native_id()

    t = threading.Thread(target=work)
    t.start()
    t.join()
    assert got["tid"] == got["native"] == t.native_id
    # and NOT the main thread's id
    assert got["tid"] != threading.get_native_id()


def test_round55_sink_host_close_never_deadlocks(qapp,
                                                 monkeypatch):
    """batch5 (✕ pressed during playback froze the window): the
    closeEvent joins worker threads, and a worker in a backend
    teardown used to emit a close request that needed the GUI
    event loop to complete — the loop was frozen inside the join,
    so request_close() sat in _ev.wait(10.0), the join timed out,
    and the GUI then blocked on the same host lock.  SinkHost.
    begin_shutdown() must (a) release a worker already waiting,
    (b) make every later lifecycle request an immediate no-op,
    (c) refuse reopening even from the GUI thread, and be
    idempotent."""
    import threading
    import time as _t

    from pure_player.core.backends import qt_output

    host = qt_output.SinkHost()
    results = []

    def worker():
        results.append(host.open(44100, 2))

    th = threading.Thread(target=worker)
    th.start()
    _t.sleep(0.4)
    # No event processing on the GUI thread here: the queued
    # _openReq slot can run at all — the worker must still be
    # parked inside the handshake (this IS the freeze shape).
    assert th.is_alive()
    host.begin_shutdown()
    th.join(1.0)
    assert not th.is_alive(), "worker not released by shutdown"
    assert results == [False]

    # later requests are immediate no-ops (never wait again)
    t0 = _t.monotonic()
    assert host.request_close() is False
    assert host.open(48000, 2) is False
    assert _t.monotonic() - t0 < 0.5
    host.begin_shutdown()                     # idempotent

    # even a direct emit (same thread) must not open a stream
    # again after the app started closing
    host._openReq.emit(44100, 2, "", True)
    qapp.processEvents()
    assert host.backend is None


def test_round55_stream_output_paced_by_lead(qapp, monkeypatch,
                                             player):
    """batch5 (radio EQ changes audible only after 5-6 s): the
    stream loop fed the sink as fast as ffmpeg decoded, so the
    post-EQ queue grew without bound.  The wall-clock pacing
    (_lead) that the file path always had must cap the stream
    path too: after ~1 s of wall time, at most ~1.5 s of audio
    may have been written — while playback still advances."""
    import time as _t

    from pure_player.core import decoder
    from pure_player.core.models import FormatInfo

    class InfiniteStream:
        def __init__(self, url):
            self.rate = 44100
            self.channels = 2
            self.meta = {}

        def start(self):
            pass

        def wait_detected(self, timeout):
            return None

        def read(self):
            return np.zeros((4410, 2))   # 0.1 s per read

        def stop(self):
            pass

    monkeypatch.setattr(decoder, "FFStream", InfiniteStream)

    class PaceOut:
        lead_seconds = 0.25
        rate = 44100
        channels = 2

        def __init__(self):
            self.frames = 0

        def write(self, samples):
            self.frames += samples.shape[0]

        def flush(self):
            pass

        def close(self):
            pass

        def out_text(self):
            return "pace-out"

        def path_parts(self):
            return ("x", "y")

    out = PaceOut()
    monkeypatch.setattr(player, "_make_output",
                        lambda rate, ch, item: out)

    ref = TrackRef(file_path="http://example/stream",
                   title="paced", album_id=-1, track_id=-1,
                   fmt=FormatInfo(kind="radio", channels=2,
                                  rate=44100))
    errs = []
    player.errorRaised.connect(lambda m: errs.append(m))
    player.set_queue([ref], 0)
    t0 = _t.monotonic()
    player.play()
    qt_wait = _t.monotonic() + 1.3
    while _t.monotonic() < qt_wait:
        _t.sleep(0.05)
        qapp.processEvents()
    # Snapshot playback position & written frames BEFORE stop() — the
    # playback worker resets player.pos_sec = 0.0 as soon as it exits.
    elapsed = _t.monotonic() - t0
    pos_before_stop = player.pos_sec
    played = out.frames / 44100.0
    player.stop()
    assert played > 0.3, f"stream must still advance {errs}"
    assert played <= elapsed + 0.7, (
        f"post-EQ queue unbounded: wrote {played:.2f}s of audio "
        f"in {elapsed:.2f}s of wall time")
    assert pos_before_stop == pytest.approx(played, abs=0.2)


# ---------- Phase 2D-3: SleepGuard 統合（Player 経由の実経路） ------
#
# 単体（optimizer.SleepGuard 自体）の検証は test_macos_platform.py
# にある。ここでは Player の play / toggle_pause / stop / shutdown
# の実経路経由で、caffeinate 子の起動・回収・二重起動防止が
# 正しく効くことを検証する（darwin 模擬 / Linux 既定の両方）。

def _fake_sleep_popen(spawned):
    """subprocess.Popen の計測用スタンドイン（実プロセスを作らず
    argv と信号だけを記録）。"""

    class _Proc:
        def __init__(self, argv, **_kw):
            self.argv = list(argv)
            self.alive = True
            self.signals = []

        def poll(self):
            return None if self.alive else 0

        def terminate(self):
            self.signals.append("terminate")
            self.alive = False

        def kill(self):
            self.signals.append("kill")
            self.alive = False

        def wait(self, timeout=None):
            return 0

    def fake(argv, **kw):
        p = _Proc(argv, **kw)
        spawned.append(p)
        return p
    return fake


def test_sleep_guard_darwin_play_pause_resume_stop(demo_db, player,
                                                   qtbot,
                                                   monkeypatch):
    """darwin 模擬: 再生開始で caffeinate が起動し、pause で回収、
    resume で再稼働（新生子・二重起動なし）、stop / shutdown で
    確実な回収 — 統合経路の実測。"""
    import os as _os
    import sys as _sys

    import pure_player.core.optimizer as O
    spawned = []
    monkeypatch.setattr(O.subprocess, "Popen",
                        _fake_sleep_popen(spawned))
    monkeypatch.setattr(_sys, "platform", "darwin")
    # 最適化はスリープ抑止だけが効く状態にする（RT / mlock /
    # baloo の呼出系は本テストの対象外で決定性を上げる）
    player.optimize = True
    player.opt_rt = False
    player.opt_mlock = False
    player.opt_baloo = False
    player.opt_caf = True
    refs = _refs(demo_db, "Multi File Album")
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.sleep_guard.active is True,
                    timeout=5000)
    assert len(spawned) == 1
    assert spawned[0].argv == ["caffeinate", "-d", "-i", "-w",
                               str(_os.getpid())]
    # 再生中の追加 PLAYx2: スレッド再利用であり再起動しない
    player.play()
    player.play()
    qtbot.wait(300)
    assert len(spawned) == 1          # 二重起動なし
    # pause → 確実な回収
    player.toggle_pause()
    assert player.sleep_guard.active is False
    assert spawned[0].signals == ["terminate"]
    # resume → 再稼働（子は新生、_dead なものは再利用しない）
    player.toggle_pause()
    assert player.sleep_guard.active is True
    assert len(spawned) == 2
    assert spawned[0].signals == ["terminate"]   # 旧子は回収済み
    assert spawned[1].alive
    player.play()                     # resume 中の追加 PLAY
    qtbot.wait(200)
    assert len(spawned) == 2          # これ以上増えない
    # stop → 確実な回収（スレッド終了側の再 stop() も冪等）
    player.stop()
    assert player.sleep_guard.active is False
    assert spawned[1].signals == ["terminate"]
    assert all(not p.alive for p in spawned)
    # shutdown 後も残存子は無し（冪等な追加回収のみ）
    player.shutdown()
    assert player.sleep_guard.active is False
    assert len(spawned) == 2


def test_sleep_guard_never_spawned_on_linux_playback(demo_db,
                                                     player, qtbot,
                                                     monkeypatch):
    """Linux（既定のプラットフォーム）では play / pause / resume /
    stop の全経路で subprocess.Popen（caffeinate）を一度も起こさ
    ないこと。"""
    import pure_player.core.optimizer as O
    calls = []

    def spy(argv, **kw):
        calls.append(list(argv))
        raise AssertionError("Linux で caffeinate を起動しないこと")
    monkeypatch.setattr(O.subprocess, "Popen", spy)
    player.optimize = True
    player.opt_rt = False
    player.opt_mlock = False
    player.opt_baloo = False
    player.opt_caf = True
    refs = _refs(demo_db, "Multi File Album")
    player.set_queue(refs, 0)
    player.play()
    qtbot.waitUntil(lambda: player.current is not None,
                    timeout=5000)
    assert player.sleep_guard.active is False
    player.toggle_pause()             # pause
    assert player.sleep_guard.active is False
    player.toggle_pause()             # resume
    qtbot.wait(300)
    assert player.sleep_guard.active is False
    player.stop()
    assert player.sleep_guard.active is False
    assert calls == []
