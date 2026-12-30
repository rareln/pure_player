"""ラウンド44: System Capture コア（pactl 解析・フォーマット表記・
シンク選定ロジック・CaptureEngine のレベル/EQ 検知）の単体検証。
すべて純関数または実測済み fixture 文字列で決定論的に実行する。"""
from __future__ import annotations

import sys

import numpy as np

from pure_player.core import capture as C
from pure_player.core.dsp_eq import BiquadBank, EQState

# 実測出力そのものの形 (2026-12-01, LC_ALL=C pactl list sink-inputs)
SINK_INPUTS_FIXTURE = """Sink Input #32945
\tDriver: PipeWire
\tClient: 32944
\tSink: 32026
\tSample Specification: s16le 2ch 48000Hz
\tChannel Map: front-left,front-right
\tFormat: pcm, format.sample_format = "\\"s16le\\""
\tCorked: no
\tMute: no
\tVolume: front-left: 65536 / 100% / 0.00 dB,   front-right: 65536 / 100% / 0.00 dB
\t        balance 0.00
\tProperties:
\t\tclient.api = "pipewire-pulse"
\t\tmedia.software = "Lavf62.3.100"
\t\tapplication.name = "paplay"
\t\tmedia.name = "/tmp/t43.wav"
\t\tapplication.process.id = "213232"
\t\tnode.latency = "8192/48000"
Sink Input #32950
\tDriver: PipeWire
\tClient: 32949
\tSink: 65
\tSample Specification: float32le 2ch 48000Hz
\tCorked: yes
\tProperties:
\t\tapplication.name = "firefox"
\t\tmedia.name = "Stream 3"
\t\tapplication.process.id = "991"
"""


def test_parse_sink_inputs_round44():
    rows = C._parse_sink_inputs(SINK_INPUTS_FIXTURE)
    assert len(rows) == 2
    a, b = rows
    assert a["id"] == "32945" and a["sink"] == "32026"
    assert a["app"] == "paplay" and a["media"] == "/tmp/t43.wav"
    assert a["spec"] == "s16le 2ch 48000Hz"
    assert a["pid"] == "213232" and a["latency"] == "8192/48000"
    assert a["corked"] == "no"
    assert b["corked"] == "yes" and b["app"] == "firefox"


def test_spec_text_and_tokens_round44():
    # 全表記ルール: 省略禁止
    assert C.spec_text("float32le 2ch 48000Hz") == \
        "48kHz / 32-bit Float Stereo"
    assert C.spec_text("s24_3le 2ch 96000Hz") == \
        "96kHz / 24-bit Int Stereo"
    assert C.spec_text("float32le 1ch 48000Hz") == \
        "48kHz / 32-bit Float Mono"
    toks = C.name_tokens(
        "alsa_output.usb-RME_Babyface__23380862__39D9703BDAD7BC8"
        "-00.analog-stereo")
    assert "babyface" in toks and "23380862" in toks
    assert "usb" not in toks and "analog" not in toks and "stereo" \
        not in toks
    # Qt の QMediaDevices 実測列挙 (2026-12-01) からの bridging
    descs = ["AD104 High Definition Audio Controller "
             "デジタルステレオ (HDMI)",
             "Babyface (23380862) アナログステレオ",
             "DualShock 4 [CUH-ZCT2x] アナログステレオ",
             "Pure"]
    pick = C.match_device_desc(descs, toks)
    assert pick == descs[1]
    # 仮想シンクは絶対選ばせない（Route All 中のループバック防止）
    assert "Pure" not in C.match_device_desc(descs, [])


def test_physical_and_sink_helpers(monkeypatch):
    state = {"cur": "alsa_output.usb-RME_Babyface"}

    def fake_run(args, timeout=5.0):
        if args[:4] == ["pactl", "list", "short", "sinks"]:
            return ("62\talsa_output.pci-HDMI\tPipeWire\t"
                    "s32le 2ch 48000Hz\tSUSPENDED\n"
                    "65\talsa_output.usb-RME_Babyface\tPipeWire\t"
                    "s32le 2ch 48000Hz\tSUSPENDED\n"
                    "32026\tPurePlayer\tPipeWire\t"
                    "float32le 2ch 48000Hz\tSUSPENDED\n")
        if args[:2] == ["pactl", "set-default-sink"]:
            state["cur"] = args[2]
            return ""
        if args[:2] == ["pactl", "move-sink-input"]:
            return ""
        if args[:2] == ["pactl", "info"]:
            return f"Default Sink: {state['cur']}\n"
        return ""
    monkeypatch.setattr(C, "_run", fake_run)
    assert [s["id"] for s in C.list_sinks()] == \
        ["62", "65", "32026"]
    assert C.sink_spec() == "float32le 2ch 48000Hz"
    assert C.physical_sink_id() == (
        "62", "alsa_output.pci-HDMI")
    assert C.default_sink() == "alsa_output.usb-RME_Babyface"
    assert C.set_default_sink("PurePlayer")
    assert C.default_sink() == "PurePlayer"
    assert C.move_sink_input("32945", "65")


def test_capture_engine_levels_and_eq_fp(monkeypatch):
    st = EQState()
    st.parametric_defaults()
    bank = BiquadBank(st)

    class _Host:
        backend = None

        def open(self, rate, ch, desc=None, allow_default=True):
            return True

        def request_close(self):
            return True

    eng = C.CaptureEngine(_Host(), bank)
    a = np.zeros((256, 2), dtype=np.float64)
    a[:, 0] = 0.5
    eng._set_levels(a)
    lp, rp, lrms, rrms = eng.levels()
    assert abs(lp - 0.5) < 1e-9 and rp == 0.0
    assert abs(lrms - 0.5) < 1e-9
    fp1 = eng._state_fp()
    assert eng._fp != fp1
    eng._fp = fp1
    st.bands[0].gain_db = 8.0
    assert eng._state_fp() != fp1      # 変更検知 → bank.reset 経路


def test_sink_display_name_round44():
    assert C.sink_display_name(
        "alsa_output.usb-RME_Babyface__23380862__39D9703BDAD7BC8"
        "-00.analog-stereo") == "RME Babyface"
    assert C.sink_display_name(
        "alsa_output.usb-Sony_Interactive_Entertainment_"
        "Wireless_Controller-00.analog-stereo") == \
        "Sony Interactive Entertainment Wireless Controller"
    assert C.sink_display_name("") == ""


def test_own_stream_exclusion_round45():
    own_name = {"app": "pure-player", "media": "output",
                "pid": "42"}
    assert C.is_own_stream(own_name, pid="1")
    own_media = {"app": "Firefox", "media": "Pure Player monitor",
                 "pid": "42"}
    assert C.is_own_stream(own_media, pid="1")
    underscore = {"app": "pure_player", "media": "", "pid": "42"}
    assert C.is_own_stream(underscore, pid="1")
    # 実測 shape: Qt の QAudioSink stream は application.name 無しで
    # media.name に applicationName が入る（probe r45 実測）
    qt_engine = {"app": "", "media": "pure-player", "pid": ""}
    assert C.is_own_stream(qt_engine, pid="1")
    me_pid = {"app": "python", "media": "", "pid": "99"}
    assert C.is_own_stream(me_pid, pid="99")
    foreign = {"app": "firefox", "media": "YouTube", "pid": "42"}
    assert not C.is_own_stream(foreign, pid="1")


def test_physical_sink_name_round45(monkeypatch):
    def fake_run(args, timeout=5.0):
        if args[:4] == ["pactl", "list", "short", "sinks"]:
            return ("65\talsa_output.usb-RME_Babyface\tPipeWire\t"
                    "s32le 2ch 48000Hz\tRUNNING\n"
                    "32026\tPurePlayer\tPipeWire\t"
                    "float32le 2ch 48000Hz\tSUSPENDED\n")
        if args[:2] == ["pactl", "info"]:
            # Route All 直後の OS 既定 = 仮想シンク
            return "Default Sink: PurePlayer\n"
        return ""
    monkeypatch.setattr(C, "_run", fake_run)
    # 既定が PurePlayer でも物理DAC名（最初の非仮想 sink）を返す
    assert C.physical_sink_name("", []) == \
        "alsa_output.usb-RME_Babyface"
    assert C.sink_display_name(
        C.physical_sink_name("", [])) == "RME Babyface"


C_OUT = """Sink #62
        State: SUSPENDED
        Name: alsa_output.pci-0000.hdmi-stereo
        Properties:
                alsa.card = "3"
Sink #65
        State: SUSPENDED
        Name: alsa_output.usb-RME_Babyface.analog-stereo
        Properties:
                alsa.card = "0"
                api.alsa.card = "0"
"""


def test_ensure_default_sink_round47(monkeypatch):
    """Round 47 (measured silence): the user's 優先 DAC was
    configured but the OS default had drifted to an HDMI sink —
    the Desktop engine feeds the default, so the app was silent
    while the header still advertised the DAC."""
    from pure_player.core.backends import base
    monkeypatch.setattr(base, "_pactl_sinks", lambda: C_OUT)
    state = {"d": "alsa_output.pci-0000.hdmi-stereo"}
    called = []

    def fake_run(args, timeout=5.0):
        if args[:2] == ["pactl", "info"]:
            return f"Default Sink: {state['d']}\n"
        if args[:2] == ["pactl", "set-default-sink"]:
            called.append(args[2])
            state["d"] = args[2]
            return ""
        return ""
    monkeypatch.setattr(C, "_run", fake_run)
    applied = C.ensure_default_sink("hw:0,0")
    assert applied == "alsa_output.usb-RME_Babyface.analog-stereo"
    assert called == [applied]
    # already the default → no-op
    assert C.ensure_default_sink("hw:0,0") is None
    assert called == [applied]
    # no 優先 DAC configured → no-op
    assert C.ensure_default_sink("") is None
    # hw without a PipeWire sink (e.g. HDMI-only card) → no-op
    assert C.ensure_default_sink("hw:9,0") is None


# ---------------- batch4: 自己ループバック拒否・rc 判定・
# 部分読み込み・quoted description ----------------

def test_round_batch4_quoted_sink_description(monkeypatch):
    """C-10: the description contains a space — without quotes pactl
    truncated it to "Pure" (measured). The call must register the
    quoted exact value, and after that match_device_desc sees the
    full "Pure Player" and can exclude it deterministically."""
    calls = []
    state = {"on": False}

    def fake_run(args, timeout=5.0):
        calls.append(list(args))
        if args[:4] == ["pactl", "list", "short", "sinks"]:
            if state["on"]:
                return ("32026\tPurePlayer\t@DEFAULT\tfloat32le "
                        "2ch 48000Hz\tIDLE\n")
            return ""
        if args[:2] == ["pactl", "load-module"]:
            state["on"] = True
        return ""
    C.invalidate_cache()
    monkeypatch.setattr(C, "_run", fake_run)
    assert C.ensure_sink()
    load = [c for c in calls if c[:2] == ["pactl", "load-module"]]
    assert load, "load-module must be attempted when sink missing"
    assert ('sink_properties=device.description="Pure Player"'
            in load[0])
    # the virtual sink must be excluded from every capture output
    # pick, while a real device whose model merely starts with the
    # same letters survives (batch4: no blanket startswith).
    descs = ["Pure Player", "Pure", "PureAudio One X",
             "RME Babyface アナログステレオ"]
    sel = C.match_device_desc(descs, ["babyface"])
    assert sel == "RME Babyface アナログステレオ"
    sel2 = C.match_device_desc(descs, [])
    assert sel2 == "PureAudio One X"   # NOT excluded any more
    assert sel2 not in ("Pure", "Pure Player")


def test_round_batch4_set_default_and_move_use_rc(monkeypatch):
    """pactl success = returncode 0, output text is irrelevant."""
    seen = []

    def fake_run(args, timeout=5.0):
        seen.append(list(args))
        # emulate the rc tracking of the real _run
        C._LAST_RC = 1 if "fail" in " ".join(args) else 0
        return ""
    monkeypatch.setattr(C, "_run", fake_run)
    C.invalidate_cache()
    assert not C.set_default_sink("fail-sink")
    assert C.set_default_sink("ok-sink")
    assert not C.move_sink_input("1", "fail-sink")
    assert C.move_sink_input("1", "ok-sink")
    # Route-All interlock (round 47 guard, batch4): while the OS
    # default IS the virtual sink, the 優先 DAC assert must NOT
    # overwrite the intentional route.
    def info_ok(args, timeout=5.0):
        return "Default Sink: PurePlayer\n"
    monkeypatch.setattr(C, "_run", info_ok)
    C.invalidate_cache()
    assert C.default_sink() == C.SINK_NAME
    assert C.ensure_default_sink("hw:0,0") is None


def test_round_batch4_loop_carry_and_engine_desc_guard():
    """H-09/H-10: partial pipe reads must not kill the worker
    (reshape ValueError), and start() without a resolved physical
    device must refuse (self-loopback guard)."""

    class _Host:
        backend = None

        def open(self, rate, ch, desc=None, allow_default=True):
            return True

        def request_close(self):
            return True

    st = EQState()
    st.parametric_defaults()
    eng = C.CaptureEngine(_Host(), BiquadBank(st))
    assert eng.start("") is False
    assert "物理" in eng.error or "DAC" in eng.error

    class _Stdout:
        # 10-byte buffer (odd stereo remainder → 2-byte carry), then
        # exactly the 6 bytes that complete one stereo frame
        chunks = [b"\x00" * 10, b"\x00\x00\x00\x00\x80\x3f", b""]
        i = 0

        def read(self, n):
            out = self.chunks[self.i]
            self.i = min(self.i + 1, len(self.chunks) - 1)
            return out

        def close(self):
            pass

    class _Proc:
        stdout = _Stdout()

        def poll(self):
            return None

    rec = []
    eng._set_levels = lambda a: rec.append(a.copy())
    eng._proc = _Proc()
    eng._stop = __import__("threading").Event()
    eng._loop()                      # must not raise (partial read)
    assert len(rec) >= 2
    assert rec[0].shape == (1, 2)
    assert rec[1].shape[1] == 2
    assert rec[1][-1][1] == 1.0      # carried frame decoded intact


def test_round_batch4_sink_display_name_keeps_models():
    """The old broad hex pattern deleted model names like D90; only
    PCI-address blocks / pure numbers may be stripped."""
    assert "D90" in C.sink_display_name(
        "alsa_output.usb-Topping_D90__239-0.analog-stereo")
    assert "RME Babyface" == C.sink_display_name(
        "alsa_output.usb-RME_Babyface__23380862__0x14.0."
        "analog-stereo")
    # PCI address block stripped entirely, not token-by-token
    # (HDA has no brand name → raw slot hex like "1f" must never
    # surface in the display name)
    assert "1f" not in C.sink_display_name(
        "alsa_output.pci-0000_00_1f.3.analog-stereo")


def test_round_batch4_daemon_once_keeps_foreign_sink(monkeypatch):
    """batch4: a one-shot daemon health check used to remove a sink
    the GUI (or another daemon) owns — killing the working desktop
    'Pure Player' device behind the user's back."""
    from pure_player import daemon

    st = {"loaded": True, "removed": 0}

    def _loaded():
        return st["loaded"]

    monkeypatch.setattr(C, "sink_loaded", _loaded)
    monkeypatch.setattr(C, "ensure_sink", lambda: True)
    monkeypatch.setattr(C, "remove_sink",
                        lambda: st.__setitem__("removed",
                                              st["removed"] + 1))
    monkeypatch.setattr(C, "default_sink", lambda: "PurePlayer")
    assert daemon.main(["--once"]) == 0
    assert st["removed"] == 0          # NOT ours → keep it
    # when THIS run created it, --once cleans up after itself
    st["loaded"] = False
    assert daemon.main(["--once"]) == 0
    assert st["removed"] == 1


def test_round55_engine_double_start_single_instance(monkeypatch):
    """batch5（Route All 往復で音量が二重に厚い）: CaptureEngine は
    常に単一インスタンスでなければならない — start() は先に自分
    自身の旧 ffmpeg/スレッドを確実に収束させる。二重 start() 後も
    稼働 ffmpeg は 1 本、生存ループスレッドは 1 本."""

    st = EQState()
    st.parametric_defaults()

    class _Host:
        backend = None

        def open(self, rate, ch, desc=None, allow_default=True):
            return True

        def request_close(self):
            return True

    procs = []

    class _Stdout:
        def read(self, n):
            return b""          # EOF: loop exits immediately

        def close(self):
            pass

    class _Proc:
        stdout = _Stdout()

        def __init__(self):
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True

    import subprocess as sp
    monkeypatch.setattr(
        sp, "Popen",
        lambda *a, **k: (procs.append(_Proc()), procs[-1])[1])

    eng = C.CaptureEngine(_Host(), BiquadBank(st))
    assert eng.start("RME Fake") is True
    th1 = eng._th
    assert eng.start("RME Fake") is True
    th2 = eng._th
    assert th1 is not th2
    th1.join(2.0)
    th2.join(2.0)
    assert not th1.is_alive() and not th2.is_alive()
    # every spawned child was reaped; only one engine object ever
    # held state, and stop() leaves nothing running
    assert len(procs) == 2
    eng.stop()
    assert all(p.terminated for p in procs)
    assert eng.active is False
    assert not eng._th or not eng._th.is_alive()


SO_TEXT_R56 = """Source Output #5336
	Driver: PipeWire
	Owner Module: n/a
	Client: 5300
	Source: 63
	Sample Specification: s32le 2ch 48000Hz
	Channel Map: front-left,front-right
	Corked: no
	Mute: no
	Properties:
		client.api = "pipewire-pulse"
		application.name = "Lavf62.3.100"
		application.process.id = "777"
		application.process.binary = "ffmpeg"
		media.name = "record"
		target.object = "PurePlayer"

Source Output #5340
	Driver: PipeWire
	Client: 5310
	Source: 90
	Properties:
		application.name = "VLC"
		application.process.id = "4242"
		media.name = "vlc-audio"

Source Output #5342
	Driver: PipeWire
	Client: 5320
	Source: 90
	Properties:
		application.name = "Lavf62.3.100"
		application.process.id = "777"
		application.process.binary = "ffmpeg"
		media.name = "record"
"""

SRC_TEXT_R56 = (
    "63\talsa_output.usb-RME_Babyface__23380862__X.analog-"
    "stereo.monitor\tPipeWire\ts32le 2ch 48000Hz\tSUSPENDED\n"
    "90\tPurePlayer.monitor\tPipeWire\tfloat32le 2ch 48000Hz\t"
    "SUSPENDED\n")


def _stub_pactl_r56(monkeypatch, move_fail=False):
    calls = []

    def fake_run(args, timeout=5.0):
        args = list(args)
        calls.append(args)
        rc = 0
        if args[:3] == ["pactl", "list", "source-outputs"]:
            out = SO_TEXT_R56
        elif args[:4] == ["pactl", "list", "short", "sources"]:
            out = SRC_TEXT_R56
        elif args[:2] == ["pactl", "move-source-output"]:
            out = ""
            rc = 1 if move_fail else 0
        else:
            out = ""
        C._LAST_RC = rc
        return out

    monkeypatch.setattr(C, "_run", fake_run)
    C.invalidate_cache()
    return calls


def test_round56_parse_source_outputs():
    rows = C.parse_source_outputs(SO_TEXT_R56)
    assert [(r["id"], r["source"], r["pid"], r["app"])
            for r in rows] == [
        ("5336", "63", "777", "Lavf62.3.100"),
        ("5340", "90", "4242", "VLC"),
        ("5342", "90", "777", "Lavf62.3.100")]


def test_round56_pin_capture_source_pulls_escaped_stream(
        monkeypatch):
    """The REAL-DEVICE fact (pw-link -l): after a default-sink
    change our ffmpeg input sat on the PHYSICAL DAC monitor
    (Source resolved via `list short sources` — `target.object`
    is stale). pin_capture_source must issue exactly
    `pactl move-source-output <id> PurePlayer.monitor` for OUR
    pid only — never touching foreign streams — and report the
    outcome."""
    calls = _stub_pactl_r56(monkeypatch)
    status = C.pin_capture_source(777)
    moves = [a for a in calls
             if a[:2] == ["pactl", "move-source-output"]]
    assert status == C.PIN_MOVED
    # 5342 is OUR stream but already on the right monitor — it
    # must NOT be moved; the foreign VLC stream never is.
    assert moves == [
        ["pactl", "move-source-output", "5336",
         "PurePlayer.monitor"],
    ]
    # a foreign pid never moves anything, and no stream -> GONE
    calls2 = _stub_pactl_r56(monkeypatch)
    assert C.pin_capture_source(999999) == C.PIN_GONE
    assert not [a for a in calls2
                if a[:2] == ["pactl", "move-source-output"]]
    # already on the right monitor -> PIN_PINNED, no move
    ok_text = SO_TEXT_R56.replace("Source: 63", "Source: 90")
    monkeypatch.setattr(
        C, "_run",
        lambda args, timeout=5.0: (
            setattr(C, "_LAST_RC", 0) or (
                ok_text if list(args)[:3] ==
                ["pactl", "list", "source-outputs"]
                else SRC_TEXT_R56)))
    C.invalidate_cache()
    assert C.pin_capture_source(777) == C.PIN_PINNED
    # pactl could not move it -> PIN_FAILED (engine restarts)
    calls3 = _stub_pactl_r56(monkeypatch, move_fail=True)
    assert C.pin_capture_source(777) == C.PIN_FAILED
    assert len([a for a in calls3
                if a[:2] == ["pactl", "move-source-output"]]) \
        == 1


def test_round56_engine_spawns_pinned_env_and_watchdog(
        monkeypatch):
    """Completion condition 1/2: ffmpeg must start with
    PULSE_SOURCE=PurePlayer.monitor + stream.dont-move + our app
    name (the relink HINT; measured: not sufficient alone), and
    the engine must carry the self-contained pin watchdog."""

    class _Host:
        backend = None

        def open(self, rate, ch, desc=None, allow_default=True):
            return True

        def request_close(self):
            return True

    class _Stdout:
        def read(self, n):
            return b""

        def close(self):
            pass

    class _Proc:
        pid = 777
        stdout = _Stdout()

        def poll(self):
            return None

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    pops = []

    def fake_popen(args, **kwargs):
        pops.append((args, kwargs))
        return _Proc()

    import subprocess as sp
    monkeypatch.setattr(sp, "Popen", fake_popen)
    monkeypatch.setattr(C, "pin_capture_source",
                        lambda *a, **k: C.PIN_PINNED)

    st = EQState()
    st.parametric_defaults()
    eng = C.CaptureEngine(_Host(), BiquadBank(st))
    assert eng.start("RME Fake") is True
    assert len(pops) == 1
    argv, kw = pops[0]
    assert "-i" in argv and "PurePlayer.monitor" in argv
    env = kw["env"]
    assert env["PULSE_SOURCE"] == "PurePlayer.monitor"
    assert "stream.dont-move=true" in env["PULSE_PROP"]
    assert "application.name=PurePlayerCapture" \
        in env["PULSE_PROP"]
    assert eng._pin_th is not None            # watchdog spawned
    eng.stop()
    assert not eng.active and eng._pin_th is None


# ---------------- Phase 4A: macOS System Capture コア ----------------


def test_is_virtual_audio_device():
    """ループバック防止ガードの判定: 仮想デバイス名は True、
    実ハードウェア（PureAudio One X 等）と空文字は False."""
    assert C.is_virtual_audio_device("BlackHole 2ch")
    assert C.is_virtual_audio_device("VB-Cable")
    assert C.is_virtual_audio_device("Loopback Audio")
    assert C.is_virtual_audio_device("Soundflower")
    assert C.is_virtual_audio_device("Pure Player")
    assert C.is_virtual_audio_device("PurePlayer")
    assert C.is_virtual_audio_device("Pure")
    # 実ハードウェアは除外しない（batch4 の要件を維持）
    assert not C.is_virtual_audio_device("ADI-2/4 Pro SE")
    assert not C.is_virtual_audio_device("MacBook Pro Speakers")
    assert not C.is_virtual_audio_device("PureAudio One X")
    assert not C.is_virtual_audio_device("")


AVF_FIXTURE = """\
[AVFoundation indev @ 0x7f8b9c004a80] AVFoundation video devices:
[AVFoundation indev @ 0x7f8b9c004a80] [0] MacBook Pro Camera
[AVFoundation indev @ 0x7f8b9c004a80] [1] FaceTime HD Camera
[AVFoundation indev @ 0x7f8b9c004a80] AVFoundation audio devices:
[AVFoundation indev @ 0x7f8b9c004a80] [0] BlackHole 2ch
[AVFoundation indev @ 0x7f8b9c004a80] [1] MacBook Pro Microphone
[AVFoundation indev @ 0x7f8b9c004a80] [2] ADI-2/4 Pro SE
"""


def test_parse_avfoundation_audio_devices():
    """audio セクション配下の `[<idx>] <name>` 行のみ抽出、
    video セクションは無視、is_virtual は判定関数で計算."""
    rows = C.parse_avfoundation_audio_devices(AVF_FIXTURE)
    assert len(rows) == 3
    assert rows[0] == {"index": "0", "name": "BlackHole 2ch",
                       "is_virtual": True}
    assert rows[1] == {"index": "1", "name": "MacBook Pro Microphone",
                       "is_virtual": False}
    assert rows[2] == {"index": "2", "name": "ADI-2/4 Pro SE",
                       "is_virtual": False}
    # video セクションの行は 1 本も拾わない
    assert not any("Camera" in r["name"] for r in rows)
    # 空文字 → 空列表
    assert C.parse_avfoundation_audio_devices("") == []


def test_list_mac_input_devices_platform_and_cache(monkeypatch):
    """非 darwin プラットフォームはサブプロセスを 1 本も起動しない;
    darwin では _run を 1 回呼んでキャッシュ、force=True で再取得."""
    calls = []

    def fake_run(args, timeout=5.0):
        calls.append(list(args))
        return AVF_FIXTURE

    monkeypatch.setattr(C, "sys", sys)  # 同一モジュールオブジェクト
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(C, "_run", fake_run)
    C.invalidate_cache()
    rows = C.list_mac_input_devices()
    assert rows == []
    assert len(calls) == 0          # サブプロセス未起動

    monkeypatch.setattr(sys, "platform", "darwin")
    rows1 = C.list_mac_input_devices()
    assert len(calls) == 1
    assert calls[0] == ["ffmpeg", "-hide_banner", "-f", "avfoundation",
                        "-list_devices", "true", "-i", ""]
    assert rows1 == C.parse_avfoundation_audio_devices(AVF_FIXTURE)
    # 2 回目（TTL 内）はキャッシュヒット → _run 追加しない
    rows2 = C.list_mac_input_devices()
    assert len(calls) == 1
    assert rows2 == rows1
    # force=True → 該当キャッシュ無効化 → 再取得
    rows3 = C.list_mac_input_devices(force=True)
    assert len(calls) == 2
    assert rows3 == rows1


def test_pick_mac_virtual_input():
    """preferred 指定の完全一致最優先、次に BlackHole 2ch 優先、
    次に他仮想デバイス、仮想デバイス無し（マイクのみ）で None."""
    devices = [
        {"index": "0", "name": "BlackHole 2ch", "is_virtual": True},
        {"index": "1", "name": "MacBook Pro Microphone",
         "is_virtual": False},
        {"index": "2", "name": "ADI-2/4 Pro SE", "is_virtual": False},
    ]
    # preferred 指定 → 大小文字無視の完全一致が最優先
    pick = C.pick_mac_virtual_input(devices, preferred="macbook pro microphone")
    assert pick == devices[1]
    # preferred 無し → 仮想デバイス中 BlackHole 2ch 優先
    pick2 = C.pick_mac_virtual_input(devices)
    assert pick2 == devices[0]
    # 複数仮想デバイスでも BlackHole 2ch が優先
    multi = [
        {"name": "VB-Cable", "is_virtual": True},
        {"name": "BlackHole 2ch", "is_virtual": True},
        {"name": "MacBook Pro Microphone", "is_virtual": False},
    ]
    assert C.pick_mac_virtual_input(multi) == multi[1]
    # BlackHole 2ch  absent → 先頭の仮想デバイス
    no_bh = [
        {"name": "VB-Cable", "is_virtual": True},
        {"name": "Loopback Audio", "is_virtual": True},
    ]
    assert C.pick_mac_virtual_input(no_bh) == no_bh[0]
    # 仮想デバイス無し（内蔵マイクのみ）→ None（勝手に選ばない）
    mics_only = [
        {"name": "MacBook Pro Microphone", "is_virtual": False},
        {"name": "MacBook Pro Speakers", "is_virtual": False},
    ]
    assert C.pick_mac_virtual_input(mics_only) is None


def test_mac_capture_argv_and_engine_darwin(monkeypatch):
    """mac_capture_argv の固定 argv、および darwin 経路の
    CaptureEngine: ループバック防止ガード、入力未指定拒否、
    物理 DAC + 明示入力での ffmpeg 起動（PULSE_SOURCE なし・
    _pin_th None）、拟似 PCM からレベル/EQ が動き stop で収束."""
    argv = C.mac_capture_argv("0", 48000)
    assert argv == ["ffmpeg", "-hide_banner", "-nostats", "-loglevel",
                    "error", "-f", "avfoundation", "-i", ":0",
                    "-f", "f32le", "-ar", "48000", "-ac", "2", "-"]
    # 任意の rate も str(int(rate) で埋込む
    assert "44100" in C.mac_capture_argv("1", 44100)

    monkeypatch.setattr(sys, "platform", "darwin")

    class _Host:
        backend = None
        err = ""

        def open(self, rate, ch, desc=None, allow_default=True):
            return True

        def request_close(self):
            return True

    st = EQState()
    st.parametric_defaults()
    bank = BiquadBank(st)
    eng = C.CaptureEngine(_Host(), bank)

    # ループバック防止ガード: 仮想デバイス名（BlackHole 2ch）は拒否
    assert eng.start("BlackHole 2ch", input_source="0") is False
    assert "ループバック" in eng.error or "拒否" in eng.error
    assert not eng.active

    # 入力デバイス未指定 → 拒否（物理 DAC でも）
    assert eng.start("ADI-2/4 Pro SE", input_source="") is False
    assert "キャプチャ入力" in eng.error or "BlackHole" in eng.error

    # 物理 DAC + 明示入力 → ffmpeg 起動経路
    pops = []
    written = []
    seen_levels = []

    class _Backend:
        def write(self, arr):
            written.append(arr.copy())

        def bytes_queued(self):
            return 0

        def flush(self):
            pass

    eng.host.backend = _Backend()
    st.enabled = True
    st.bypass = False
    st.preamp_db = -6.0  # 64-bit EQ が適用されたことを出力振幅で確認

    class _Stdout:
        # 擬似 PCM: 2 stereo frames の f32le（L=0.5, R=0.0）→ EOF
        chunks = [
            (b"\x00\x00\x00\x3f\x00\x00\x00\x00") * 4,
            b"",
        ]
        i = 0

        def read(self, n):
            out = self.chunks[self.i]
            self.i = min(self.i + 1, len(self.chunks) - 1)
            return out

        def close(self):
            pass

    class _Proc:
        def __init__(self):
            self.stdout = _Stdout()
            self.pid = 777
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True

    def fake_popen(args, **kwargs):
        p = _Proc()
        pops.append((args, kwargs, p))
        return p

    orig_set_levels = eng._set_levels

    def spy_levels(a):
        orig_set_levels(a)
        seen_levels.append(eng.levels())

    monkeypatch.setattr(eng, "_set_levels", spy_levels)

    import subprocess as sp
    monkeypatch.setattr(sp, "Popen", fake_popen)

    assert eng.start("ADI-2/4 Pro SE", input_source="0") is True
    assert len(pops) == 1
    argv2, kw, proc = pops[0]
    assert argv2 == C.mac_capture_argv("0", 48000)
    # Linux 専用の PULSE_SOURCE env は使わない
    assert "env" not in kw or "PULSE_SOURCE" not in kw.get("env", {})
    # Linux 専用の _pin_watch は起動しない
    assert eng._pin_th is None
    if eng._th is not None:
        eng._th.join(timeout=2.0)
    assert seen_levels, "擬似 PCM からレベルが算出されること"
    lp, rp, lrms, _rrms = seen_levels[0]
    assert abs(lp - 0.5) < 1e-6 and rp == 0.0
    assert abs(lrms - 0.5) < 1e-6
    assert written, "64-bit EQ を通して backend.write へ出力されること"
    assert written[0].dtype == np.float64
    # preamp -6dB が掛かり、入力 0.5 より減衰している
    assert 0.1 < float(np.max(np.abs(written[0][:, 0]))) < 0.4
    # stop() でプロセス終了・active False
    eng.stop()
    assert proc.terminated is True
    assert not eng.active
    assert eng._proc is None
    assert not eng._th or not eng._th.is_alive()
