"""④ float64 EQ: measured gain vs FFT, analytic curve, presets,
graphic bands, chunk continuity (float64 everywhere)."""
from __future__ import annotations

import numpy as np

from pure_player.core.dsp_eq import (
    BAND_TYPES,
    GRAPHIC_10,
    GRAPHIC_15,
    Band,
    BiquadBank,
    EQState,
    biquad,
)

RATE = 44100


def _sine_at(f, n):
    t = np.arange(n) / RATE
    return np.stack([np.sin(2 * np.pi * f * t)] * 2, axis=1) * 0.4


def _rms_db(s):
    return 20 * np.log10(np.sqrt(np.mean(s[2000:] ** 2)) + 1e-12)


def test_peaking_measured_gain():
    st = EQState()
    st.enabled = True
    st.bands = [Band("peaking", 1000, 12.0, 1.0)]
    bank = BiquadBank(st)
    x = _sine_at(1000, RATE // 2)
    y = bank.process(x, RATE)
    assert y.dtype == np.float64
    assert abs((_rms_db(y[:, 0]) - _rms_db(x[:, 0]))
                - 12.0) < 0.15


def test_analytic_curve_matches_measurement():
    st = EQState()
    st.enabled = True
    st.bands = [
        Band("peaking", 1000, 8, 1.2),
        Band("lowshelf", 120, 4, 0.7),
        Band("highshelf", 8000, -5, 0.7),
        Band("highpass", 30, 0, 0.7),
    ]
    bank = BiquadBank(st)
    n = 8192
    imp = np.zeros((n, 2))
    imp[0, :] = 1.0
    y = bank.process(imp, RATE)
    fr = np.fft.rfftfreq(n, 1 / RATE)
    H = np.abs(np.fft.rfft(y[:, 0])) + 1e-12
    curve = bank.response_db(fr, RATE)
    m = (fr >= 40) & (fr <= 15000)
    assert float(np.max(np.abs(20 * np.log10(H[m])
                               - curve[m]))) < 0.5


def test_graphic_bands():
    st = EQState()
    st.enabled = True
    st.mode = "graphic"
    st.graphic_n = 15
    gains = [0.0] * 15
    gains[GRAPHIC_15.index(1000)] = 9.0
    st.graphic["15"] = gains
    bank = BiquadBank(st)
    x = _sine_at(1000, RATE // 2)
    y = bank.process(x, RATE)
    assert abs((_rms_db(y[:, 0]) - _rms_db(x[:, 0])) - 9.0) < 0.4
    # 10-band set also addresses 31Hz..16kHz
    assert GRAPHIC_10[0] == 31.5 and GRAPHIC_10[-1] == 16000
    assert GRAPHIC_15[0] == 31.5 and GRAPHIC_15[-1] == 16000


def test_chunk_state_continuity():
    st = EQState()
    st.enabled = True
    st.parametric_defaults()
    st.bands[0].gain_db = 6.0
    bank = BiquadBank(st)
    rng = np.random.RandomState(7)
    x = rng.uniform(-0.3, 0.3, (RATE, 2))
    a = bank.process(x[:8000], RATE)
    b = bank.process(x[8000:], RATE)
    bank.reset()
    whole = bank.process(x, RATE)
    assert np.max(np.abs(np.concatenate([a, b]) - whole)) < 1e-9


def test_bypass_and_enable():
    st = EQState()
    st.enabled = True
    st.bands = [Band("peaking", 1000, 12, 1)]
    bank = BiquadBank(st)
    x = _sine_at(1000, 4096)
    st.bypass = True
    assert bank.process(x, RATE) is x
    st.bypass = False
    st.enabled = False
    assert bank.process(x, RATE) is x


def test_state_roundtrip():
    st = EQState()
    st.enabled = True
    st.parametric_defaults()
    st.bands[2].gain_db = -4.5
    st.graphic["10"] = [1.0] * 10
    js = st.to_json()
    st2 = EQState.from_json(js)
    assert st2.bands[2].gain_db == -4.5
    assert st2.graphic["10"] == [1.0] * 10
    assert st2.enabled and len(st2.bands) == 6


def test_all_band_types_stable():
    for kind in BAND_TYPES:
        b = np.array(biquad(kind, 500, 6, 1.0, RATE))
        assert np.all(np.isfinite(b))
        # poles inside unit circle: |a1|<1+a2 etc.
        assert abs(b[3]) < 1 + b[4] + 1e-9


def test_preamp_round39():
    """Round 39: the Preamp trim (−12..+6) is applied by the same
    float64 engine and added to the analytic curve — never the DSP
    path when the bank is bypassed."""
    st = EQState()
    st.parametric_defaults()
    st.enabled = True
    st.preamp_db = -6.0
    bank = BiquadBank(st)
    x = np.ones((1000, 2), dtype=np.float64)
    out = bank.process(x, 44100)
    lin = 10.0 ** (-6.0 / 20.0)
    assert np.allclose(out[500:], lin, atol=1e-9)
    r = bank.response_db(np.array([1000.0, 8000.0]), 44100)
    assert abs(float(r[0]) + 6.0) < 0.2
    st.bypass = True
    bank.reset()
    out2 = bank.process(x, 44100)
    assert np.array_equal(out2, x)
    st2 = EQState()
    st2.preamp_db = -3.5
    assert "-3.5" in st2.to_json()
    assert EQState.from_json(st2.to_json()).preamp_db == -3.5


# =====================================================================
# batch2: live-edit visibility (generation counter), forced vs user
# bypass, and the SciPy SOS contract (6-column rows / axis-0 state)
# =====================================================================

def test_live_edit_is_heard_without_manual_reset():
    """The audio thread must pick up an EQ edit on the NEXT block
    (GUI edits bump() the generation; process() rebuilds on its
    own — no bank.reset() hand-shake that races threads)."""
    st = EQState()
    st.enabled = True
    st.bands = [Band("peaking", 1000, 0.0, 1.0)]
    bank = BiquadBank(st)
    x = _sine_at(1000, 8192)
    y1 = bank.process(x, RATE)
    assert abs(_rms_db(y1[:, 0]) - _rms_db(x[:, 0])) < 0.5

    st.bands[0].gain_db = 12.0          # live edit on the UI…
    st.bump()                            # …one bump, no bank.reset
    y2 = bank.process(x, RATE)
    assert abs((_rms_db(y2[:, 0]) - _rms_db(x[:, 0])) - 12.0) \
        < 0.2


def test_generation_rebuild_clears_stale_filter_state():
    """A changed filter MUST NOT keep the old recursion state — the
    pre-edit tail of a big boost would otherwise bleed into the
    post-edit block."""
    st = EQState()
    st.enabled = True
    st.bands = [Band("lowshelf", 120, 18.0, 0.7)]
    bank = BiquadBank(st)
    bank.process(_sine_at(60, 8192), RATE)
    assert bank._zi is not None
    st.bands = [Band("highshelf", 8000, -12.0, 0.7)]
    st.bump()
    x60 = _sine_at(60, 8192)
    y = bank.process(x60, RATE)
    # the old low-shelf state is gone: 60 Hz now passes flat
    assert abs(_rms_db(y[:, 0]) - _rms_db(x60[:, 0])) < 0.5
    assert bank._zi is not None
    assert bank._gen == st.gen


def test_forced_bypass_separate_from_user_bypass():
    st = EQState()
    st.enabled = True
    st.bands = [Band("peaking", 1000, 12.0, 1.0)]
    bank = BiquadBank(st)
    assert bank.active
    x = _sine_at(1000, 4096)

    st.forced_bypass = True              # Pure Direct rules
    assert not bank.active
    assert np.array_equal(bank.process(x, RATE), x)
    st.forced_bypass = False
    assert bank.active                   # user never bypassed

    st.bypass = True                     # the USER bypasses
    assert not bank.active
    txt = st.to_json()
    st2 = EQState.from_json(txt)
    assert st2.bypass is True
    assert st2.forced_bypass is False   # runtime-only, never stored
    assert st2.enabled is True


def test_sos_rows_are_scipy_standard_and_curve_agrees():
    """_sections() now emits SciPy-conform SOS rows
    ([b0,b1,b2,a0,a1,a2]) consumed by signal.sosfilt along TIME —
    the response curve reads the SAME rows, so curve and sound can
    never disagree (the old duplicate coefficient math could)."""
    st = EQState()
    st.enabled = True
    st.bands = [
        Band("peaking", 1000, 6, 1.1),
        Band("lowshelf", 150, 4, 0.7),
        Band("highpass", 40, 0, 0.7),
    ]
    bank = BiquadBank(st)
    sos = bank._sections(RATE)
    assert sos.shape[1] == 6
    assert np.allclose(sos[:, 3], 1.0)   # normalized a0
    n = 8192
    imp = np.zeros((n, 2))
    imp[0, :] = 1.0
    y = bank.process(imp, RATE)
    fr = np.fft.rfftfreq(n, 1 / RATE)
    H = np.abs(np.fft.rfft(y[:, 0])) + 1e-12
    curve = bank.response_db(fr, RATE)
    m = (fr >= 45) & (fr <= 15000)
    assert float(np.max(np.abs(20 * np.log10(H[m]) - curve[m]))) \
        < 0.5
