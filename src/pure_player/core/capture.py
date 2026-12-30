"""System Capture: the `Pure Player` PipeWire virtual sink + the
`pure-player-daemon` systemd --user unit + live level metering +
(round 44) the live capture engine: monitor PCM → float64 EQ →
physical DAC, and the ACTIVE AUDIO STREAMS bookkeeping
(`pactl list sink-inputs` / `move-sink-input`).

Measured (AGENTS.md Step 0-②): `pactl load-module module-null-sink`
creates the float32 sink on PipeWire 1.6.2; monitor source follows it.
Round 44 measurements (2026-12-01, same machine):
- `pw-record --target <null-sink>.monitor` connects but records
  silence (Pulse-adapter port is not a native source — round 25);
  `parecord --file=-` rejects the pseudo-name ("unknown format").
  **`ffmpeg -f pulse -i PurePlayer.monitor` delivers real signal**
  (997 Hz test tone, monitor peak 0.088 measured) → capture input.
- Output via subprocess (`pw-play`/`paplay --raw`/`ffmpeg -f pulse`
  write) all failed or hung on raw stdin/FIFO targets → the engine
  outputs through the app's proven QAudioSink (SinkHost) instead.
- `pactl move-sink-input <id> <sink-id>` verified: moved a paplay
  stream PurePlayer(32026) → RME(65) while playing.
- pactl property parsing must run with LC_ALL=C (round 26 lesson) —
  enforced in `_run` below.
"""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time

import numpy as np

SINK_NAME = "PurePlayer"
SINK_DESC = "Pure Player"
UNIT_NAME = "pure-player-daemon.service"

# batch4 (H-10): the periodic UI pollers (capture page refresh,
# RAM tick path) used to fire 6-8 pactl/pw-metadata subprocesses
# per pass, several times per second.  Read-only queries are
# short-TTL cached; every mutating op (load/unload module,
# set-default, move, latency write) invalidates the whole cache.
_CACHE_TTL = 1.5
_cache: dict = {}
_cache_lock = threading.RLock()
_run_lock = threading.RLock()
# the return code of the LAST _run call (0 = ok).  Tests / conftest
# stub _run itself; _run_ok resets it before delegating, so stubbed
# environments deterministically see "success".
_LAST_RC = 0


def invalidate_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _run(args: list[str], timeout: float = 5.0) -> str:
    # measured (round 26): pactl/pw tools localize their property
    # keys under ja_JP.UTF-8 → parsing needs the C locale
    global _LAST_RC
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        r = subprocess.run(args, capture_output=True, text=True,
                           timeout=timeout, env=env)
        _LAST_RC = r.returncode
        return (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired):
        _LAST_RC = 1
        return ""


def _run_ok(args: list[str], timeout: float = 5.0) -> bool:
    """batch4: pactl/systemctl success is judged by returncode == 0,
    never by grepping output text (serialized via _run_lock)."""
    global _LAST_RC
    with _run_lock:
        _LAST_RC = 0
        _run(args, timeout)
        return _LAST_RC == 0


def _run_cached(args: list[str], ttl: float = _CACHE_TTL,
                timeout: float = 5.0) -> str:
    key = tuple(args)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit is not None and now - hit[0] < ttl:
            return hit[1]
    out = _run(args, timeout)
    with _cache_lock:
        _cache[key] = (now, out)
    return out


def sink_loaded() -> bool:
    out = _run_cached(["pactl", "list", "short", "sinks"])
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1] == SINK_NAME:
            return True
    return False


def ensure_sink() -> bool:
    if sink_loaded():
        return True
    # batch4: the description value contains a space — WITHOUT the
    # quotes pactl's property parser truncated it to "Pure" on the
    # real machine; the quoted form registers "Pure Player" exactly
    # (and lets the loopback guard match it deterministically).
    invalidate_cache()
    _run(["pactl", "load-module", "module-null-sink",
          f"sink_name={SINK_NAME}",
          'sink_properties=device.description="Pure Player"'])
    invalidate_cache()
    return sink_loaded()


def remove_sink() -> bool:
    invalidate_cache()
    mods = _run(["pactl", "list", "short", "modules"])
    needle = f"sink_name={SINK_NAME}"
    for line in mods.splitlines():
        if "module-null-sink" in line and (
                needle in line or SINK_NAME in line.split()):
            mid = line.split()[0]
            _run(["pactl", "unload-module", mid])
    invalidate_cache()
    return not sink_loaded()


def default_sink() -> str:
    out = _run_cached(["pactl", "info"])
    for line in out.splitlines():
        if "Default Sink" in line:
            return line.split(":", 1)[1].strip()
    return ""


def set_latency(latency_us: int) -> bool:
    """Engine high-latency hint (10/20/50 ms options in UI)."""
    invalidate_cache()
    return _run_ok(["pw-metadata", "-n", "settings", "0",
                    "engine.high-latency", str(latency_us)])


def current_latency() -> int:
    """Read back engine.high-latency (µs) from the settings metadata;
    0 when unset (PipeWire then uses its own heuristic)."""
    out = _run_cached(["pw-metadata", "-n", "settings", "0",
                       "engine.high-latency"])
    for line in out.splitlines():
        m = re.search(
            r"key:'?engine\.high-latency'?\s+value:'?(-?\d+)'?",
            line)
        if m:
            return max(0, int(m.group(1)))
    return 0


# ---------------- sinks / streams (round 44) ----------------

_GENERIC_TOKENS = {
    "alsa", "output", "input", "usb", "pci", "hdmi", "stereo",
    "mono", "analog", "digital", "duplex", "surround", "audio",
    "controller", "interactive", "entertainment", "00", "1", "2",
}

_FORMAT_NAMES = {
    "float32le": "32-bit Float", "float32be": "32-bit Float",
    "float32": "32-bit Float", "float64le": "64-bit Float",
    "s16le": "16-bit Int", "s16be": "16-bit Int",
    "s24_3le": "24-bit Int", "s24le": "24-bit Int",
    "s32le": "32-bit Int", "ulaw": "μ-law", "alaw": "A-law",
}


def list_sinks() -> list[dict]:
    """`pactl list short sinks` → [{id,name,spec,state}]."""
    out = _run_cached(["pactl", "list", "short", "sinks"])
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 5:
            rows.append({"id": parts[0], "name": parts[1],
                         "spec": parts[3], "state": parts[4]})
    return rows


def sink_spec(name: str = SINK_NAME) -> str:
    for s in list_sinks():
        if s["name"] == name:
            return s["spec"]
    return ""


def spec_text(spec: str) -> str:
    """'float32le 2ch 48000Hz' → '48.0 kHz / 32-bit Float Stereo'
    (user rule: full notation, no elision)."""
    from pure_player.core.models import rate_text
    m = re.match(r"(\S+)\s+(\d+)ch\s+(\d+)Hz", spec or "")
    if not m:
        return spec or ""
    fmt, ch, rate = m.group(1), int(m.group(2)), int(m.group(3))
    fm = _FORMAT_NAMES.get(fmt.lower(), fmt)
    chs = {1: "Mono", 2: "Stereo"}.get(ch, f"{ch} ch")
    return f"{rate_text(rate)} / {fm} {chs}"


def name_tokens(sink_name: str) -> list[str]:
    """Distinctive tokens bridging a PipeWire sink name to a Qt
    QAudioDevice description ('alsa_output.usb-RME_Babyface__23…'
    ↔ 'Babyface (23380862) アナログステレオ').  Measured both sides
    share the vendor/model tokens; generic plumbing words are dropped."""
    toks = [t for t in re.split(r"[^a-z0-9]+", sink_name.lower())
            if len(t) >= 2 and t not in _GENERIC_TOKENS]
    return sorted(set(toks), key=lambda t: (-len(t), t))


VIRTUAL_AUDIO_TOKENS = ("blackhole", "vb-cable", "loopback",
                        "soundflower", "pure player", "pureplayer")


def is_virtual_audio_device(name: str) -> bool:
    """Loopback guard: virtual audio devices (BlackHole / VB-Cable /
    Loopback / Soundflower / our own Pure Player sink) must never be
    picked as a capture OUTPUT target.  Real hardware whose model
    merely starts with the same letters (PureAudio One X etc.) is
    NOT virtual — exact token matching, no blanket prefix rule."""
    s = (name or "").strip().lower()
    if not s:
        return False
    return s == "pure" or any(tok in s for tok in VIRTUAL_AUDIO_TOKENS)


def match_device_desc(descriptions: list[str], prefer: list[str]
                      ) -> str | None:
    """Pick the QAudioDevice description for the capture output.
    Excludes virtual devices (loopback guard — Pure Player / Pure /
    BlackHole 2ch etc.), prefers devices containing the distinctive
    tokens of the wanted sink."""
    ok = []
    for d in descriptions:
        dl = (d or "").strip().lower()
        if not dl or is_virtual_audio_device(d):
            continue
        ok.append(d)
    if not ok:
        return None
    best, best_n = None, 0
    for d in ok:
        dl = (d or "").lower()
        n = sum(1 for t in prefer if t in dl)
        if n > best_n:
            best, best_n = d, n
    return best or ok[0]


def parse_avfoundation_audio_devices(text: str) -> list[dict]:
    """Parse `ffmpeg -hide_banner -f avfoundation -list_devices true
    -i ""` output: ONLY the `[<idx>] <name>` lines under the
    'AVFoundation audio devices:' section (the video section is
    ignored).  Returns [{"index", "name", "is_virtual"}] rows."""
    rows: list[dict] = []
    in_audio = False
    for line in (text or "").splitlines():
        if "AVFoundation audio devices:" in line:
            in_audio = True
            continue
        if "AVFoundation video devices:" in line:
            in_audio = False
            continue
        if in_audio:
            m = re.search(r"\[(\d+)\]\s+(.+?)\s*$", line)
            if m:
                name = m.group(2).strip()
                rows.append({"index": m.group(1), "name": name,
                             "is_virtual": is_virtual_audio_device(name)})
    return rows


def list_mac_input_devices(force: bool = False) -> list[dict]:
    """macOS input device enumeration via ffmpeg avfoundation.
    Non-darwin platforms return [] without spawning ANY subprocess.
    force=True invalidates the cached entry first, then re-runs."""
    if sys.platform != "darwin":
        return []
    args = ["ffmpeg", "-hide_banner", "-f", "avfoundation",
            "-list_devices", "true", "-i", ""]
    if force:
        _cache.pop(tuple(args), None)
    return parse_avfoundation_audio_devices(_run_cached(args, ttl=15.0))


def pick_mac_virtual_input(devices: list[dict],
                           preferred: str = "") -> dict | None:
    """Choose the capture INPUT device on macOS.  Priority: exact
    `preferred` name (case-insensitive), then virtual devices with
    'blackhole 2ch' in the name, then the first virtual device.
    No virtual device → None (built-in mics are never auto-picked)."""
    if preferred:
        p = preferred.strip().lower()
        for d in devices:
            if (d.get("name", "") or "").strip().lower() == p:
                return d
    virtuals = [d for d in devices
                if d.get("is_virtual")
                or is_virtual_audio_device(d.get("name", ""))]
    if not virtuals:
        return None
    for d in virtuals:
        if "blackhole 2ch" in (d.get("name", "") or "").lower():
            return d
    return virtuals[0]


def mac_capture_argv(device_index: str, rate: int = 48000) -> list[str]:
    """ffmpeg avfoundation capture argv for a macOS input device
    index (`:0` etc.) — f32le stereo at the given rate, stdout."""
    return ["ffmpeg", "-hide_banner", "-nostats", "-loglevel",
            "error", "-f", "avfoundation", "-i",
            f":{device_index}", "-f", "f32le", "-ar",
            str(int(rate)), "-ac", "2", "-"]


def sink_display_name(name: str) -> str:
    """Human-readable DAC label from a PipeWire sink name
    ('alsa_output.usb-RME_Babyface__23380862__…' → 'RME Babyface').
    The full string stays available in the raw fields — this is only
    for the signal-path card (round 44)."""
    if not name:
        return ""
    s = re.sub(r"^alsa_output\.", "", name)
    s = re.sub(r"-\d+\.[a-z-]+$", "", s)
    # batch4: strip PCI address blocks (0000_00_1f.3 / 0000:01:00.1)
    # wholesale, then drop ONLY pure-digit tokens (serial / bus /
    # slot numbers).  The old broad "looks like hex" pattern also
    # deleted real model names such as "D90".
    s = re.sub(r"\b[0-9a-f]{4}[:_][0-9a-f]{2}[:_][0-9a-f]{2}\."
               r"[0-9]", "", s, flags=re.IGNORECASE)
    s = s.split("__")[0]
    toks = [t for t in re.split(r"[-_.]+", s) if t]
    toks = [t for t in toks
            if not re.match(r"^(usb|pci|soc|acp|platform|hdmi"
                            r"|alsa|analog|digital|stereo|mono"
                            r"|output|surround\d*|21|51)$",
                            t.lower())
            and not t.isdigit()]
    if not toks:
        # batch4: never surface raw plumbing (the old code returned
        # the whole alsa_output.pci-0000_00_1f.3… string once the
        # broad hex filter stripped everything) — fall back to a
        # neutral, honest label.
        return "Internal Audio"
    return " ".join(t.upper() if len(t) <= 3 else t.title()
                    for t in toks)


def physical_sink_id() -> tuple[str, str]:
    """Numeric id + name of the first real (non-Pure) sink — used
    as the move target and the route-restore fallback."""
    for s in list_sinks():
        if s["name"] != SINK_NAME:
            return s["id"], s["name"]
    return "", ""


def set_default_sink(name: str) -> bool:
    invalidate_cache()
    ok = _run_ok(["pactl", "set-default-sink", name])
    invalidate_cache()
    return ok


def _parse_sink_inputs(out: str) -> list[dict]:
    rows: list[dict] = []
    cur: dict | None = None
    for line in out.splitlines():
        m = re.match(r"Sink Input #(\d+)", line)
        if m:
            if cur:
                rows.append(cur)
            cur = {"id": m.group(1), "sink": "", "spec": "",
                   "app": "", "media": "", "corked": "no",
                   "pid": "", "latency": ""}
            continue
        if cur is None:
            continue
        m = re.match(r"\t([A-Za-z][^:\n]*): (.*)$", line)
        if m:
            k, v = m.group(1).strip(), m.group(2).strip()
            if k == "Sink":
                cur["sink"] = v.split("#")[-1].strip()
            elif k == "Sample Specification":
                cur["spec"] = v
            elif k == "Corked":
                cur["corked"] = v.lower()
            continue
        m = re.match(r'\t\t([\w.]+) = "(.*)"', line)
        if m:
            k, v = m.group(1), m.group(2)
            if k == "application.name":
                cur["app"] = v
            elif k == "media.name":
                cur["media"] = v
            elif k == "application.process.id":
                cur["pid"] = v
            elif k == "node.latency":
                cur["latency"] = v
    if cur:
        rows.append(cur)
    return rows


def list_sink_inputs() -> list[dict]:
    """Full `pactl list sink-inputs` parse (C locale, see _run).
    Returns one dict per stream: id, sink, spec, app, media, corked,
    pid, latency ('8192/48000')."""
    return _parse_sink_inputs(_run_cached(["pactl", "list",
                                          "sink-inputs"]))


def move_sink_input(sid: str, sink_id: str) -> bool:
    # batch4: success = pactl returncode, not output grepping
    invalidate_cache()
    ok = _run_ok(["pactl", "move-sink-input", str(sid),
                  str(sink_id)])
    invalidate_cache()
    return ok


SOURCE_MONITOR = f"{SINK_NAME}.monitor"
CAPTURE_APP = "PurePlayerCapture"

# batch5 (C-10 continued, 実測 `pw-link -l`): changing the default
# sink (Route All ON/OFF, device select, ensure_default_sink) makes
# WirePlumber RE-LINK the LIVE ffmpeg capture input onto the NEW
# default sink's monitor.  The engine then records the physical
# DAC's OWN output — a self-feeding loop (double / distorted
# audio, the virtual sink drops to SUSPENDED).  The stream must be
# pinned to PurePlayer.monitor and pulled back whenever it drifts.
PIN_PINNED = "pinned"     # our stream already reads the monitor
PIN_MOVED = "moved"       # drifted -> move-source-output ok
PIN_GONE = "gone"         # no source-output for our pid (yet/ended)
PIN_FAILED = "failed"     # found, but pactl could not move it


def capture_env() -> dict[str, str]:
    """Environment for the ffmpeg capture child: PULSE_SOURCE pins
    the connection target at connect time, PULSE_PROP requests
    stream.dont-move (relink hint) and names the stream.
    NOTE (measured 2026-12-03, PipeWire 1.6.2/WirePlumber): these
    hints do NOT prevent the default-sink relink by themselves —
    pin_capture_source() is the authoritative enforcement."""
    return dict(os.environ, LC_ALL="C", LANG="C",
                PULSE_SOURCE=SOURCE_MONITOR,
                PULSE_PROP=("stream.dont-move=true application.name"
                            f"={CAPTURE_APP}"))


def parse_source_outputs(text: str) -> list[dict]:
    """`pactl list source-outputs` (C locale) -> one dict per
    stream: id, source (numeric node id), source_name (resolved
    by list_source_outputs), pid, app, media.  Measured: the REAL
    link target is the numeric `Source:` (resolve via
    `pactl list short sources`); the `target.object` PROPERTY
    stays stale after a relink and must not be trusted."""
    rows = []
    for blk in re.split(r"\n\s*\n", text or ""):
        m0 = re.search(r"Source Output #(\d+)", blk)
        if not m0:
            continue
        ms = re.search(r"^\s*Source:\s*(\S+)", blk, re.M)
        props = dict(re.findall(r'^\s+([\w.]+) = "([^"]*)"',
                                blk, re.M))
        rows.append({"id": m0.group(1),
                     "source": ms.group(1) if ms else "",
                     "source_name": "",
                     "pid": props.get("application.process.id",
                                     ""),
                     "app": props.get("application.name", ""),
                     "media": props.get("media.name", "")})
    return rows


def _short_source_names() -> dict[str, str]:
    out = {}
    for line in _run_cached(["pactl", "list", "short",
                             "sources"]).splitlines():
        p = line.split("\t")
        if len(p) >= 2:
            out[p[0]] = p[1]
    return out


def list_source_outputs() -> list[dict]:
    rows = parse_source_outputs(_run(["pactl", "list",
                                      "source-outputs"]))
    names = _short_source_names()
    for r in rows:
        r["source_name"] = names.get(r["source"], r["source"])
    return rows


def move_source_output(sid: str, source: str) -> bool:
    invalidate_cache()
    ok = _run_ok(["pactl", "move-source-output", str(sid),
                  str(source)])
    invalidate_cache()
    return ok


def pin_capture_source(pid: int | str,
                      monitor: str | None = None) -> str:
    """Pull OUR ffmpeg capture input (strictly by
    application.process.id) back onto the virtual sink's monitor.
    Returns PIN_PINNED / PIN_MOVED / PIN_GONE / PIN_FAILED.
    Measured on the real machine: `pactl move-source-output <id>
    PurePlayer.monitor` (rc 0) re-pins immediately — while the
    stream is RUNNING and while idle — and it then STAYS pinned,
    so no engine restart is normally required."""
    target = monitor or SOURCE_MONITOR
    rows = list_source_outputs()
    mine = [r for r in rows if str(r.get("pid")) == str(pid)]
    if not mine:
        return PIN_GONE
    moved = failed = False
    for r in mine:
        if r["source_name"] == target:
            continue
        if move_source_output(r["id"], target):
            moved = True
        else:
            failed = True
    if failed:
        return PIN_FAILED
    return PIN_MOVED if moved else PIN_PINNED


OWN_TOKENS = ("pure-player", "pure_player", "pure player")


def is_own_stream(row: dict, pid: str | None = None) -> bool:
    """Round 45: this app's own playback streams must never appear
    in the ACTIVE AUDIO STREAMS list — routing our own output into
    the virtual sink again would be a self-feeding loop.  Matched by
    process id AND by app/stream names containing pure-player /
    pure_player / Pure Player."""
    me = str(pid if pid is not None else os.getpid())
    if me and str(row.get("pid", "")) == me:
        return True
    hay = f"{row.get('app', '')} {row.get('media', '')}".lower()
    return any(t in hay for t in OWN_TOKENS)


def ensure_default_sink(hw_id: str) -> str | None:
    """Round 47: with an explicit 優先 DAC configured, the OS default
    sink (what the Desktop engine actually feeds, via QMediaDevices)
    must be that DAC — measured: the default had drifted to an HDMI
    sink and the app played 'silently' while the header still showed
    the RME. Returns the sink name when the fix was applied.
    batch4: while Route-All is ON (default == our own virtual sink)
    the default is INTENTIONALLY the sink — never write it back."""
    from pure_player.core.backends.base import sink_for_hw_id
    if not hw_id:
        return None
    if default_sink() == SINK_NAME:
        return None
    name = sink_for_hw_id(str(hw_id))
    if not name or default_sink() == name:
        return None
    if not set_default_sink(name):
        return None
    return name if default_sink() == name else None


def physical_sink_name(priority_hw: str = "",
                       alsa_devices: list | None = None,
                       fallback_sink: str = "") -> str:
    """Name of the physical output sink the signal ends on — never
    the virtual sink.  Priority: explicit 優先 DAC (hw:X,0 → its
    wrapped PipeWire sink, same rule as round 35), then the USB DAC
    picked by the manufacturer rule (round 7), then the OS default
    when it is real, then batch4's `fallback_sink` (the saved
    route_backup — with Route-All ON the default is deliberately the
    virtual sink, and the header/card must still name the physical
    device that was current before routing), then the first physical
    sink.  Used by the header DAC chip and the capture card (round
    45: Route All must not rewrite the displayed/actual physical
    target to 'Pure')."""
    from pure_player.core.backends.base import (
        pick_usb_dac,
        sink_for_hw_id,
    )
    if priority_hw:
        name = sink_for_hw_id(str(priority_hw))
        if name:
            return name
    if alsa_devices:
        dev = pick_usb_dac(list(alsa_devices))
        if dev is not None:
            name = sink_for_hw_id(dev.id)
            if name:
                return name
    d = default_sink()
    if d and d != SINK_NAME:
        return d
    fb = (fallback_sink or "").strip()
    if fb and fb != SINK_NAME:
        return fb
    _i, name = physical_sink_id()
    return name or ""


def reown_streams(sink_id: str, pid: str | None = None) -> int:
    """Move this app's own streams (pid or pure-player name match,
    see is_own_stream) to `sink_id` — used when Route-All makes
    PurePlayer the default so the player output does not loop
    through its own capture."""
    if not sink_id:
        return 0
    me = str(pid or os.getpid())
    n = 0
    for r in list_sink_inputs():
        if is_own_stream(r, me) and r["sink"] != sink_id:
            if move_sink_input(r["id"], sink_id):
                n += 1
    return n


# ---------------- live capture engine (round 44) ----------------

class CaptureEngine:
    """Monitor PCM → float64 EQ → physical DAC, while the virtual
    sink is ON and the player is in Desktop/DSP mode.

    Measured round 44: `ffmpeg -f pulse -i PurePlayer.monitor` is the
    only subprocess capture that actually delivers signal on this
    machine (pw-record target = silent, parecord raw-to-stdout not
    supported); raw-stdin output tools (pw-play/paplay/ffmpeg -f
    pulse write) failed, so output goes through the app's proven
    QAudioSink via the injected SinkHost (GUI-thread lifecycle,
    thread-safe byte feeding — same bridge as the player)."""

    RATE = 48000
    CHUNK = 480          # 10 ms of 48 kHz
    # measured (round 44): the pulse demuxer's default server
    # buffering adds ~1 s to the chain — ffmpeg exposes it as
    # -fragment_size (bytes). 50 ms frag + 10 ms frame keeps the
    # monitor path responsive (matches CHUNK = 3840 B of f32 stereo)
    FRAG_BYTES = 19200
    FRAME_BYTES = 3840
    MAX_LEAD_BYTES = 48000 * 2 * 4 // 2   # cap queue at 0.5 s
    MONITOR = SOURCE_MONITOR                # the ONLY legal input

    def __init__(self, sink_host, bank):
        self.host = sink_host        # core.backends.qt_output.SinkHost
        self.bank = bank             # BiquadBank on the shared EQState
        self._proc: subprocess.Popen | None = None
        self._th: threading.Thread | None = None
        self._pin_th: threading.Thread | None = None
        self._device_desc = ""
        self.active = False
        self.error = ""
        self._lv_lock = threading.Lock()
        self._levels = (0.0, 0.0, 0.0, 0.0)   # l peak, r peak, l rms, r rms
        self._stop = threading.Event()
        self._fp: tuple | None = None

    def levels(self) -> tuple[float, float, float, float]:
        with self._lv_lock:
            return self._levels

    def queue_ms(self) -> int:
        """Live output backlog (ms) — the UI shows it as buffer info;
        in steady state this stays small, GUI stalls make it spike
        before the drop/resync guard (measured round 44)."""
        b = self.host.backend
        if b is None:
            return 0
        try:
            return int(b.bytes_queued() / (self.RATE * 2 * 4)
                       * 1000)
        except Exception:
            return 0

    def _state_fp(self) -> tuple:
        st = self.bank.state
        return (st.enabled, st.bypass, st.mode, st.preamp_db,
                st.graphic_n,
                tuple(tuple(v) for v in st.graphic.values()),
                tuple((b.kind, b.freq, b.gain_db, b.q, b.enabled)
                      for b in st.bands))

    def _set_levels(self, a: np.ndarray) -> None:
        pk = [float(np.max(np.abs(a[:, c]))) if a.size else 0.0
              for c in (0, 1)]
        rms = [float(np.sqrt(np.mean(a[:, c] ** 2))) if a.size else
               0.0 for c in (0, 1)]
        with self._lv_lock:
            self._levels = (pk[0], pk[1], rms[0], rms[1])

    def start(self, device_desc: str, input_source: str = "") -> bool:
        self.stop()
        # batch4 (C-10 loopback guard): the engine must be PINNED to
        # a real DAC.  Without an explicit device description the
        # output would fall back to the OS default — which is the
        # PurePlayer sink exactly while Route-All is ON — and the
        # engine would feed its own input (self-oscillation).
        # Phase 4A: the guard now covers EVERY OS — a virtual device
        # name (BlackHole 2ch / VB-Cable / Loopback / Soundflower /
        # Pure Player) is refused as an output target too.
        if not device_desc or is_virtual_audio_device(device_desc):
            if is_virtual_audio_device(device_desc):
                self.error = ("物理 DAC の出力先が解決できません "
                              "（仮想デバイスへの出力はループバック"
                              "防止のため拒否）")
            else:
                self.error = ("物理 DAC の出力先が解決できません "
                              "（System Capture は安全のため停止）")
            return False
        if sys.platform == "darwin":
            # Phase 4A (macOS System Capture): the input device must
            # be given explicitly (BlackHole 2ch etc.) — no auto
            # pick of built-in mics.  Validate before opening host so
            # we never leak an open audio sink on missing input.
            src = str(input_source or "").strip()
            if not src:
                self.error = ("キャプチャ入力デバイスが指定されていません "
                              "（BlackHole 2ch 等を選択してください）")
                return False
            if not self.host.open(self.RATE, 2, device_desc,
                                  allow_default=False):
                self.error = self.host.err or "output open failed"
                return False
            try:
                self._proc = subprocess.Popen(
                    mac_capture_argv(src, self.RATE),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError as exc:
                self.error = f"ffmpeg capture: {exc}"
                self.host.request_close()
                return False
            self.error = ""
            self._stop.clear()
            self._device_desc = device_desc
            self.active = True
            self._th = threading.Thread(target=self._loop, daemon=True)
            self._th.start()
            self._pin_th = None
            return True
        if not self.host.open(self.RATE, 2, device_desc,
                              allow_default=False):
            self.error = self.host.err or "output open failed"
            return False
        try:
            # batch5 (C-10 continued, 実測 pw-link -l): a default-
            # sink change RE-LINKS this live input onto the new
            # default sink's monitor -> the engine would record the
            # physical DAC's own output (self-feed loop, double/
            # distorted sound). PULSE_SOURCE/PULSE_PROP pin the
            # connection at startup (hint — measured: WirePlumber
            # still relinks); _pin_watch() is the enforcement.
            self._proc = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-nostats",
                 "-loglevel", "error", "-f", "pulse",
                 "-fragment_size", str(self.FRAG_BYTES),
                 "-frame_size", str(self.FRAME_BYTES),
                 "-i", f"{SINK_NAME}.monitor", "-f", "f32le",
                 "-ar", str(self.RATE), "-ac", "2", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=capture_env())
        except OSError as exc:
            self.error = f"ffmpeg capture: {exc}"
            self.host.request_close()
            return False
        self.error = ""
        self._stop.clear()
        self._device_desc = device_desc
        self.active = True
        self._th = threading.Thread(target=self._loop, daemon=True)
        self._th.start()
        self._pin_th = threading.Thread(target=self._pin_watch,
                                        daemon=True)
        self._pin_th.start()
        return True

    def reattach_input(self, restart_on_fail: bool = True) -> bool:
        """batch5: pull the ffmpeg capture INPUT back onto
        PurePlayer.monitor (strictly by our child pid — the
        `target.object` property goes stale after a relink,
        measured).  `pactl move-source-output` re-pins instantly
        and it stays pinned (measured, running AND idle); if pactl
        could not move the stream, restart the engine once (fresh
        stream + PULSE_SOURCE env).  Never call from the read
        loop (restart joins it).  Phase 4A: Linux-only — pactl
        never runs on macOS."""
        if sys.platform != "linux":
            return False
        if not self.active or self._proc is None:
            return False
        status = pin_capture_source(self._proc.pid, self.MONITOR)
        if status in (PIN_PINNED, PIN_MOVED):
            return True
        if status == PIN_FAILED and restart_on_fail \
                and self._device_desc:
            self.error = ("System Capture 入力の再ピン留めに pactl "
                          "で失敗したため、キャプチャを再開始しました")
            self.stop()
            self.start(self._device_desc)
            return self.active
        return False

    def _pin_watch(self) -> None:
        """Self-contained watchdog (works headless / daemon mode
        too, independent of which page is shown): re-pin shortly
        after start (short wait for the stream to APPEAR, retry
        up to ~6 s), then every 3 s while running.  Safety net:
        if the virtual sink itself is gone, stop cleanly."""
        try:
            first, t0 = True, time.monotonic()
            while not self._stop.wait(0.6 if first else 3.0):
                if not self.active:
                    return
                status = (pin_capture_source(self._proc.pid,
                                            self.MONITOR)
                          if self._proc else PIN_GONE)
                if status in (PIN_PINNED, PIN_MOVED):
                    first = False
                    continue
                if status == PIN_FAILED and first:
                    self.reattach_input(restart_on_fail=True)
                    return          # restart spawns a fresh watch
                if first and time.monotonic() - t0 > 6.0:
                    first = False
                if status == PIN_GONE and not first \
                        and not sink_loaded():
                    self.error = ("PurePlayer 仮想シンクが消失した"
                                  "ため System Capture を停止しました")
                    self.stop()
                    return
        except Exception as exc:                    # noqa: BLE001
            # a dead watcher must never crash or hang the engine
            self.error = f"capture pin-watch: {exc}"

    def _loop(self) -> None:
        assert self._proc and self._proc.stdout
        nbytes = self.CHUNK * 2 * 4
        carry = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = self._proc.stdout.read(nbytes)
                except (OSError, ValueError):
                    break
                # batch4: EOF (or stop) ends the stream even with a
                # dangling partial frame in carry — the old shape of
                # `raw = carry + read(...)` + `if not raw` would
                # spin forever on the leftover bytes.
                if not chunk:
                    break
                raw = carry + chunk
                # batch4: a pipe read may return a PARTIAL buffer —
                # the old code then did reshape(-1, 2) on an odd
                # sample count (ValueError → thread death, silent
                # stop of the whole capture path).  Keep whole
                # stereo frames, carry the rest.
                use = (len(raw) // 8) * 8
                carry = raw[use:]
                if not use:
                    continue
                a = np.frombuffer(raw[:use], dtype="<f4")
                a = a.reshape(-1, 2).astype(np.float64)
                self._set_levels(a)
                if self._fp != self._state_fp():
                    # the EQ page edits the shared EQState directly;
                    # BiquadBank caches SOS until reset — re-detect
                    # cheaply every chunk and rebuild on change
                    self._fp = self._state_fp()
                    self.bank.reset()
                if self.bank.active:
                    a = self.bank.process(a, float(self.RATE))
                b = self.host.backend
                if b is None:
                    continue
                b.write(a)
                # live passthrough: never stall the capture read.
                # When the GUI thread stalls the Qt sink stops
                # pulling (measured round 44) — dropping the stale
                # backlog (resync) is better than unbounded delay;
                # normal operation keeps the queue near-empty
                if b.bytes_queued() > self.MAX_LEAD_BYTES:
                    b.flush()
        finally:
            self.active = False
            with self._lv_lock:
                self._levels = (0.0, 0.0, 0.0, 0.0)

    def stop(self) -> None:
        self._stop.set()
        th, self._th = self._th, None
        # batch4: deterministic child teardown — terminate → wait →
        # kill → wait → join the worker → close the pipe (closing
        # stdout first could leave the worker blocked and the join
        # would time out with the process still alive).
        p, self._proc = self._proc, None
        if p is not None:
            try:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        try:
                            p.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
            finally:
                try:
                    if p.stdout is not None:
                        p.stdout.close()
                except Exception:
                    pass
        if th is not None and th is not threading.current_thread():
            th.join(timeout=3)
        pth, self._pin_th = self._pin_th, None
        if pth is not None and pth is not threading.current_thread():
            pth.join(timeout=2)
        self.host.request_close()
        self.active = False


class LevelMeter:
    """RMS/peak of the virtual sink monitor via pw-record (float32)."""

    def __init__(self, rate: int = 8000):
        self.rate = rate
        self.level = 0.0
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.active = False

    def start(self) -> bool:
        self.stop()
        src = f"{SINK_NAME}.monitor"
        try:
            self._proc = subprocess.Popen(
                ["pw-record", "--rate", str(self.rate), "--channels", "2",
                 "--format", "f32", "--target", src, "-"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            self._proc = None
            self.active = False
            return False
        self.active = True
        self._thread = threading.Thread(target=self._loop,
                                        daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self.active = False
            return
        nbytes = self.rate // 10 * 2 * 4   # 100 ms
        carry = b""
        try:
            while self.active:
                chunk = proc.stdout.read(nbytes)
                if not chunk:
                    break
                raw = carry + chunk
                # batch4: 4-byte frame alignment with carry (a partial
                # buffer would make struct.unpack raise and kill the
                # thread — the meter then froze forever at its last
                # value)
                use = (len(raw) // 4) * 4
                carry = raw[use:]
                if not use:
                    continue
                n = use // 4
                vals = struct.unpack(f"<{n}f", raw[: n * 4])
                a = np.asarray(vals, dtype=np.float64)
                self.level = float(np.sqrt(np.mean(a * a))) \
                    if len(a) else 0.0
        except (OSError, ValueError, struct.error):
            pass
        finally:
            self.active = False

    def stop(self) -> None:
        self.active = False
        th, self._thread = self._thread, None
        # batch4: same deterministic teardown as CaptureEngine
        # (terminate → wait → kill → wait → join → close pipe)
        p, self._proc = self._proc, None
        if p is not None:
            try:
                if p.poll() is None:
                    p.terminate()
                    try:
                        p.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        try:
                            p.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
            finally:
                try:
                    if p.stdout is not None:
                        p.stdout.close()
                except Exception:
                    pass
        if th is not None and th is not threading.current_thread():
            try:
                th.join(timeout=3)
            except RuntimeError:
                pass
        self.level = 0.0


def unit_dir() -> str:
    """batch4: resolve the systemd --user unit directory AT CALL
    TIME (an empty XDG_CONFIG_HOME falls back to ~/.config — the
    module constant evaluated once at import used the "" → relative
    path bug like settings did)."""
    xdg = (os.environ.get("XDG_CONFIG_HOME", "") or "").strip()
    if not xdg:
        xdg = os.path.expanduser("~/.config")
    return os.path.join(os.path.expanduser(xdg), "systemd", "user")


UNIT_TEMPLATE = """[Unit]
Description=Pure Player background DSP (System Capture sink)
After=pipewire.service wireplumber.service

[Service]
ExecStart="{uv}" run --directory "{proj}" pure-player-daemon
Restart=on-failure
WorkingDirectory={proj}

[Install]
WantedBy=default.target
"""


def resolve_uv() -> str:
    """batch4: the interpreter/uv path must not be hardcoded — the
    desktop launcher may run with a PATH that lacks ~/.local/bin."""
    for cand in (os.environ.get("PURE_PLAYER_UV"),
                 shutil.which("uv"),
                 os.path.expanduser("~/.local/bin/uv"),
                 "/usr/local/bin/uv", "/usr/bin/uv"):
        if cand and os.path.exists(cand):
            return cand
    return "uv"


def unit_installed() -> bool:
    return os.path.exists(os.path.join(unit_dir(), UNIT_NAME))


def install_unit(uv_path: str, proj_dir: str) -> bool:
    d = unit_dir()
    os.makedirs(d, exist_ok=True)
    # Strip quotes and control/newline characters so a path can never
    # inject extra systemd unit directives.
    clean_uv = "".join(
        c for c in str(uv_path) if c not in '"\r\n')
    clean_proj = "".join(
        c for c in str(proj_dir) if c not in '"\r\n')
    with open(os.path.join(d, UNIT_NAME), "w",
              encoding="utf-8") as fh:
        fh.write(UNIT_TEMPLATE.format(uv=clean_uv, proj=clean_proj))
    _run(["systemctl", "--user", "daemon-reload"])
    return True


def unit_enabled() -> bool:
    out = _run_cached(["systemctl", "--user", "is-enabled",
                       UNIT_NAME], ttl=5.0)
    return out.strip() in ("enabled", "enabled-runtime")


def enable_unit(enable: bool) -> str:
    invalidate_cache()
    cmd = (["systemctl", "--user", "enable" if enable else "disable",
            UNIT_NAME])
    _run(cmd)
    if enable:
        _run(["systemctl", "--user", "restart", UNIT_NAME])
    else:
        _run(["systemctl", "--user", "stop", UNIT_NAME])
    invalidate_cache()
    return "enabled" if unit_enabled() else "disabled"
