"""OS abstraction for audio output (AGENTS.md §1: Linux implemented,
macOS CoreAudio swappable).  Measured facts used here are recorded in
AGENTS.md Step 0-② (RME Babyface = hw:0,0, S32_LE only)."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass

import numpy as np

MANUFACTURERS = ("RME", "Babyface", "Fireface", "M2TECH", "hiFace",
                 "Ferrum", "TEAC",
                 "Topping", "Focusrite", "MOTU", "Benchmark",
                 "AudioQuest", "DragonFly", "Holo", "Denon", "Marantz",
                 "Schiit", "SMSL", "Mola Mola", "Total Bit", "Mytek",
                 "Chord", "NuPrime", "IFI", "iFi", "PS Audio",
                 "Aurender", "Extron", "Weiss", "Esoteric", "dCS",
                 "Merging", "Lynx", "Antelope", "Prism")


def is_linux() -> bool:
    """Mac Phase 1 guard: /proc/asound, pactl and pw-metadata only
    exist on Linux.  Checked at CALL time (not import time) so tests
    can simulate darwin by monkeypatching sys.platform."""
    return sys.platform == "linux"


def is_macos() -> bool:
    """Phase 2A-2 mirror of is_linux(): the CoreAudio bridge path.
    Also evaluated at CALL time for the same test simulation."""
    return sys.platform == "darwin"


@dataclass
class OutputDevice:
    id: str                    # 'hw:0,0' / 'pulse:sinkname' / 'null'
    name: str                  # display name
    kind: str                  # 'alsa-hw' | 'sink' | 'null'
    is_default: bool = False   # macOS only: the system default output
                               # (Phase 2A-2 auto-pick fallback rule)
    transport: int = 0         # macOS CoreAudio transport fourcc (e.g. 'usb ')


CA_USB_UID_MARK = "AppleUSBAudioEngine"
# CoreAudio AudioDeviceTransportType fourcc codes for external DACs:
# 'usb ' (0x75736220), 'tblt' (0x74626C74), '1394' (0x31333934)
CA_EXTERNAL_TRANSPORTS = (0x75736220, 0x74626C74, 0x31333934)
_CA_BUILTIN_MARKS = ("builtin", "internal", "macbook", "imac", "studio display")


def _is_external_coreaudio_dac(dev) -> bool:
    """True for an external USB/Thunderbolt/FireWire or vendor-driver DAC
    (including DriverKit/Kext drivers like RME Fireface USB whose UID does
    not start with AppleUSBAudioEngine)."""
    uid_l = str(getattr(dev, "id", "") or "").lower()
    name_l = str(getattr(dev, "name", "") or "").lower()
    if CA_USB_UID_MARK.lower() in uid_l:
        return True
    if any(m in uid_l for m in _CA_BUILTIN_MARKS):
        return False
    tr = int(getattr(dev, "transport", 0) or 0)
    if tr in CA_EXTERNAL_TRANSPORTS:
        return True
    hay = f"{name_l} {uid_l}"
    return any(mk.lower() in hay for mk in MANUFACTURERS)


def coreaudio_devices() -> list[OutputDevice]:
    """Phase 2A-2: the darwin output-device list — the CoreAudio
    bridge is the /proc/asound counterpart here.  Without a dylib,
    off darwin, or on any parse failure: NEVER an exception, always
    a safe empty list (coreaudio_output keeps that contract)."""
    if not is_macos():
        return []
    try:
        from pure_player.core.backends import coreaudio_output as ca
        if ca.is_bridge_available():
            return list(ca.list_coreaudio_devices())
        from pure_player.core.backends import engine_client as ec
        if ec.is_engine_available():
            eng = ec.get_shared_engine()
            if eng is not None:
                return list(ca.list_coreaudio_devices(bridge=eng))
        return []
    except Exception:                    # pragma: no cover - defensive
        return []


def pick_coreaudio_dac(devices: list) -> OutputDevice | None:
    """Automatic CoreAudio DAC choice (Phase 2A-2 + v1.8.2 RME DriverKit):
    external USB/Thunderbolt/FireWire and vendor-driver DACs (AppleUSBAudioEngine,
    kAudioDeviceTransportTypeUSB, or known MANUFACTURERS such as RME Babyface)
    beat built-in speakers and HDMI/TV displays; vendor names break ties like
    pick_usb_dac does. No external DAC: system DEFAULT wins; nothing: None."""
    ext = [d for d in devices if _is_external_coreaudio_dac(d)]
    if ext:
        for mk in MANUFACTURERS:
            for d in ext:
                if mk.lower() in f"{d.name} {d.id}".lower():
                    return d
        return ext[0]
    for d in devices:
        if getattr(d, "is_default", False):
            return d
    return None


def auto_pick_device(devices: list) -> OutputDevice | None:
    """ONE auto-pick rule for player and both selector widgets:
    CoreAudio rows follow the AppleUSBAudioEngine/system-default
    rule, ALSA cards the round-7 vendor rule (kind decides, not the
    platform string, so mixed lists behave too)."""
    ca = [d for d in devices
          if getattr(d, "kind", "") == "coreaudio"]
    if ca:
        return pick_coreaudio_dac(ca)
    return pick_usb_dac(devices)


def detect_dac() -> tuple[str, list[OutputDevice]]:
    """Parse /proc/asound/cards (measured: line 1 has the card id, the
    indented line 2 carries the vendor long name, e.g. `RME Babyface
    (23380862) at usb-...`) — merge both, prefer USB-Audio.

    Mac Phase 1: off Linux there is no /proc/asound at all.
    Phase 2A-2: on darwin the CoreAudio bridge is the counterpart —
    enumerate its devices and apply the same external-DAC-first rule
    (see _detect_dac_macos)."""
    if is_macos():
        return _detect_dac_macos()
    if not is_linux():
        return "No USB DAC (onboard)", []
    devices: list[OutputDevice] = []
    try:
        with open("/proc/asound/cards", encoding="utf-8",
                  errors="replace") as f:
            text = f.read()
    except OSError:
        text = ""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"\s*(\d+)\s+\[(.+?)\]: (\S+) - (.+)", line)
        if not m:
            continue
        card, _short, driver, longname = m.groups()
        if (i + 1 < len(lines)
                and re.match(r"\s{20,}\S", lines[i + 1])):
            longname = lines[i + 1].strip()   # vendor-qualified name
        dev = OutputDevice(f"hw:{card},0", _pretty(longname),
                           "alsa-hw")
        if driver == "USB-Audio":
            dev.kind = "alsa-hw-usb"
        devices.append(dev)
    dac = pick_usb_dac(devices)
    if dac is not None:
        for mk in MANUFACTURERS:
            if mk.lower() in dac.name.lower():
                return _pretty(dac.name, mk), devices
        return _pretty(dac.name, ""), devices
    return "No USB DAC (onboard)", devices


def _detect_dac_macos() -> tuple[str, list[OutputDevice]]:
    """Phase 2A-2 (macOS): pick_coreaudio_dac's rule decides which
    device the header names — an AppleUSBAudioEngine UID (external
    USB DAC) outranks BuiltInSpeakerDevice / HDMI-TV, and with no
    USB DAC the SYSTEM DEFAULT output device is the answer.  No
    bridge / no devices: the same safe default string as Phase 1,
    never an exception."""
    devices = coreaudio_devices()
    if not devices:
        return "No USB DAC (onboard)", devices
    dac = pick_coreaudio_dac(devices)
    if dac is None:
        return "No USB DAC (onboard)", devices
    if _is_external_coreaudio_dac(dac):
        for mk in MANUFACTURERS:
            if mk.lower() in dac.name.lower():
                return _pretty(dac.name, mk), devices
        return _pretty(dac.name), devices
    return dac.name, devices


def pick_usb_dac(devices: list) -> OutputDevice | None:
    """The audio card to prefer for exclusive output AND the combo
    default. Measured pitfall (round 7): a PS5 controller is also
    "USB-Audio" on this machine — a bare USB-first pick grabbed it,
    so the vendor list decides first, then falls back to USB order."""
    usb = [d for d in devices if d.kind == "alsa-hw-usb"]
    for d in usb:
        for mk in MANUFACTURERS:
            if mk.lower() in d.name.lower():
                return d
    return usb[0] if usb else None


def _pretty(longname: str, mk: str = "") -> str:
    """`RME Babyface (23380862) at usb-...` → `RME Babyface Pro-ish`."""
    name = longname.split(" at ")[0].strip()
    name = re.sub(r"\(\d{6,}\)", "", name)          # serial numbers
    name = re.sub(r"\s+", " ", name).strip()
    return name or (mk or "Unknown DAC")


def pulse_sinks() -> list[OutputDevice]:
    """PipeWire/Pulse sink list (pactl). Off Linux: no pactl exists
    (Mac Phase 1) — return the empty list without spawning it."""
    if not is_linux():
        return []
    try:
        out = subprocess.run(
            ["pactl", "list", "short", "sinks"],
            capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    res = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            res.append(OutputDevice(f"pulse:{parts[1]}", parts[1],
                                   "sink"))
    return res


def sinks_for_card(pactl_list_sinks_output: str,
                   card: str) -> list[str]:
    """ALL sink names bound to an ALSA card (a card can expose
    analog + digital profile-sinks; batch2: freeing the card for an
    exclusive hw: open means suspending every one of them)."""
    out: list[str] = []
    cur = None
    for line in pactl_list_sinks_output.splitlines():
        s = line.strip()
        if s.startswith("Name: "):
            cur = s[6:].strip()
        elif s.startswith("alsa.card ="):
            val = s.split("=", 1)[1].strip().strip('"')
            if val == card and cur and cur not in out:
                out.append(cur)
    return out


def find_sink_for_card(pactl_list_sinks_output: str,
                       card: str) -> str | None:
    """First (primary profile) sink for the card — routing uses the
    PRIMARY sink, so a match must not be silently overwritten by a
    later profile-sink of the same card (batch2 fix)."""
    found = sinks_for_card(pactl_list_sinks_output, card)
    return found[0] if found else None


def find_card_for_sink(pactl_list_sinks_output: str,
                       sink: str) -> str | None:
    """Inverse of find_sink_for_card (round 35): the ALSA card a
    named PipeWire sink wraps — the `alsa.card` property inside that
    sink's own block."""
    cur = None
    for line in pactl_list_sinks_output.splitlines():
        s = line.strip()
        if s.startswith("Name: "):
            cur = s[6:].strip()
        elif s.startswith("alsa.card =") and cur == sink:
            return s.split("=", 1)[1].strip().strip('"')
    return None


def _pactl_sinks() -> str:
    if not is_linux():
        # Mac Phase 1: pactl is Linux/PipeWire-only — the empty
        # string is the "no sink info" value every caller already
        # handles (hw_for_pulse_sink / sink_for_hw_id return None).
        return ""
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        return subprocess.run(
            ["pactl", "list", "sinks"],
            capture_output=True, text=True, timeout=5,
            env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def hw_for_pulse_sink(sink: str) -> str | None:
    """Resolve the `hw:X,0` card behind a PipeWire sink name — used
    when the output selector chooses a SINK: the Pure Direct engine
    (and Settings ▸ 優先 DAC) must follow the same physical device
    (round 35)."""
    card = find_card_for_sink(_pactl_sinks(), sink)
    return f"hw:{card},0" if card is not None else None


def sink_for_hw_id(hw_id: str) -> str | None:
    """The PipeWire sink wrapping the ALSA card of a hw:X,Y id —
    used when the selector chooses an ALSA device while the engine
    is Desktop/PipeWire: routing follows via set-default-sink
    (round 35). None when the card exposes no sink (e.g. HDMI-only
    or bound devices)."""
    m = re.match(r"hw:(\d+)[,.]", hw_id or "")
    if not m:
        return None
    return find_sink_for_card(_pactl_sinks(), m.group(1))


def suspend_sink_for_hw(hw_id: str, on: bool) -> bool:
    """Suspend (True) / resume (False) the PipeWire sink bound to the
    ALSA card of a hw:X,Y id.  Measured (round 26): after our own
    stream closes, PipeWire keeps the hardware for seconds (idle
    suspend), so an immediate hw: open gets EBUSY — and a sink that
    still has a stream IGNORES the request until the stream is gone.
    The player therefore: close stream → suspend → retry open.

    Mac Phase 1: no PipeWire off Linux → False without spawning
    pactl."""
    if not is_linux():
        return False
    m = re.match(r"hw:(\d+)[,.]", hw_id or "")
    if not m:
        return False
    card = m.group(1)
    # measured (round 26): pactl localizes its keys ("名前:" "状態:")
    # under ja_JP.UTF-8 → parsing must pin the C locale.
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        out = subprocess.run(
            ["pactl", "list", "sinks"],
            capture_output=True, text=True, timeout=5,
            env=env).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    names = sinks_for_card(out, card)
    if not names:
        return False
    ok = False
    for name in names:
        # batch2: one card may carry several profile-sinks; hw: open
        # needs ALL of them released, not just the first match.
        try:
            subprocess.run(
                ["pactl", "suspend-sink", name, "1" if on else "0"],
                capture_output=True, text=True, timeout=5,
                env=env)
            ok = True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return ok


class OutputBackend(ABC):
    """Push float64 chunks; the backend converts for its target.

    batch2: the class default ``lead_seconds = 0.0`` means "the
    backend paces itself" (ALSA blocking writes, Null self-sleep).
    Only a non-blocking greedy sink (Qt/PipeWire) raises it so the
    Player applies a wall-clock ceiling (round 6/44). ``flush()`` is
    the seek hook — a real backend overrides it to drop its queued
    bytes and get back to RUNNING."""

    lead_seconds = 0.0

    def __init__(self, device: OutputDevice):
        self.device = device
        self.rate = 0
        self.channels = 2
        self._frames_written = 0

    @property
    def bit_perfect(self) -> bool:
        return False

    @property
    def position_frames(self) -> int:
        return self._frames_written

    @abstractmethod
    def open(self, rate: int, channels: int) -> bool: ...

    @abstractmethod
    def write(self, samples: np.ndarray) -> None: ...

    def drain(self) -> None:
        return

    def flush(self) -> None:
        """Seek hook: discard buffered output, keep the stream live.
        Default = no-op (self-pacing backends have no software
        queue). Qt overrides it to clear its push buffer."""
        return

    def close(self) -> None:
        return

    @abstractmethod
    def out_text(self) -> str: ...

    def path_parts(self) -> tuple[str, str]:
        """(OUT engine label, DAC-side description).  The header's
        signal-path cluster renders the two on separate chips — the
        user rule (round 25): OUT answers "which path" (PipeWire vs
        ALSA exclusive, i.e. the playback mode), DAC answers "which
        device/format the bytes actually leave through"."""
        return ("—", self.out_text())
