"""Data models shared across core and UI (AGENTS.md §models)."""
from __future__ import annotations

from dataclasses import dataclass, field


def rate_text(hz: int) -> str:
    """Full sample-rate text, never abbreviated (user rule):
    44100 → '44.1kHz', 96000 → '96kHz', 2822400 → '2.8MHz'."""
    if hz >= 1_000_000:
        return f"{hz / 1e6:.1f}MHz"
    if hz and hz % 1000 == 0:
        return f"{hz // 1000}kHz"
    return f"{hz / 1000:g}kHz"


def pcm_text(bits: int, rate: int) -> str:
    return f"{bits}bit/{rate_text(rate)}"


def rate_compact(hz: int) -> str:
    """Phase 2D header-compact rate: the EXACT numbers of
    rate_text minus the 'Hz' unit suffix (44.1kHz → 44.1k,
    2.8MHz → 2.8M, 96kHz → 96k).  Values are never rounded or
    changed — only the unit letters are dropped."""
    t = rate_text(hz)
    if t.endswith("Hz"):
        return t[:-2]
    return t


def dsd_name(dsd_rate: int) -> str:
    return {2822400: "DSD64", 5644800: "DSD128",
            11289600: "DSD256"}.get(
                dsd_rate, f"DSD{dsd_rate // 44100}")


def dop_label(pcm_rate: int) -> str:
    """Canonical DoP v1.1 output format label from its PCM carrier rate."""
    dsd = {
        176400: "DSD64",
        352800: "DSD128",
        705600: "DSD256",
    }.get(int(pcm_rate or 0))
    return f"DoP ({dsd})" if dsd else "DoP"


@dataclass
class FormatInfo:
    """Measured format of one source (never guessed — probed from bytes)."""

    kind: str = ""          # wav | flac | mp3 | dsf | radio
    rate: int = 0
    bits: int = 0           # PCM bits; DSD uses 1 (DSD64 carries dsd_rate)
    channels: int = 0
    dsd_rate: int = 0
    bitrate_kbps: int = 0
    duration: float = 0.0
    codec_label: str = ""   # radio only: real codec measured at start

    @property
    def is_dsd(self) -> bool:
        return self.dsd_rate > 0

    def radio_text(self) -> str:
        """Radio stream text with units (round 42).  Lossless shows
        bit depth, lossy shows measured bitrate:
        'FLAC • 16bit/44.1kHz Stereo', 'AAC • 320kbps / 44.1kHz
        Stereo'."""
        c = (self.codec_label or self.kind or "RADIO").upper()
        if self.bits:
            return (f"{c} • {pcm_text(self.bits, self.rate)} "
                    f"{_ch(self.channels)}")
        return (f"{c} • {self.bitrate_kbps}kbps / "
                f"{rate_text(self.rate)} {_ch(self.channels)}")

    def in_text(self) -> str:
        """INPUT pill text (DESIGN.md §2 central area).  Full
        notation only — no abbreviations (user rule 2026-11-29)."""
        if self.kind == "radio":
            c = (self.codec_label or "RADIO").upper()
            if self.bits:
                return (f"{c} {pcm_text(self.bits, self.rate)} "
                        f"{_ch(self.channels)}")
            return (f"{c} {self.bitrate_kbps}kbps/"
                    f"{rate_text(self.rate)} {_ch(self.channels)}")
        if self.is_dsd:
            return (f"{self.kind.upper()} {dsd_name(self.dsd_rate)} "
                    f"1bit/{rate_text(self.dsd_rate)}")
        kind_u = (self.kind or "").upper()
        if not self.bits:
            # Lossy formats (MP3 / M4A / AAC / OGG) have no integer bit depth
            if self.bitrate_kbps and self.rate:
                return (f"{kind_u} {self.bitrate_kbps}kbps/"
                        f"{rate_text(self.rate)} {_ch(self.channels)}")
            if self.rate:
                return f"{kind_u} {rate_text(self.rate)} {_ch(self.channels)}"
            if self.bitrate_kbps:
                return f"{kind_u} {self.bitrate_kbps}kbps {_ch(self.channels)}"
            return f"{kind_u} {_ch(self.channels)}".strip()
        kbps = ""
        if self.bitrate_kbps:
            kbps = f" ({self.bitrate_kbps}kbps)"
        return (f"{kind_u} "
                f"{pcm_text(self.bits, self.rate)} "
                f"{_ch(self.channels)}{kbps}")

    def in_text_compact(self) -> str:
        """Phase 2D header INPUT pill — compact form: 'WAV 16/44.1k'
        / 'FLAC 24/96k' / 'DSF DSD64' / 'AAC 320k/44.1k'.  Channel
        count and bitrate parentheticals are dropped, 'kHz'/'MHz'
        lose the 'Hz' unit letters — every NUMBER stays exactly as
        measured.  The full notation stays on the chip tooltip
        (in_text())."""
        if self.kind == "radio":
            c = (self.codec_label or "RADIO").upper()
            if self.bits:
                return f"{c} {self.bits}/{rate_compact(self.rate)}"
            return (f"{c} {self.bitrate_kbps}k/"
                    f"{rate_compact(self.rate)}")
        if self.is_dsd:
            return f"{self.kind.upper()} {dsd_name(self.dsd_rate)}"
        kind_u = (self.kind or "").upper()
        if not self.bits:
            if self.bitrate_kbps and self.rate:
                return f"{kind_u} {self.bitrate_kbps}k/{rate_compact(self.rate)}"
            if self.rate:
                return f"{kind_u} {rate_compact(self.rate)}"
            if self.bitrate_kbps:
                return f"{kind_u} {self.bitrate_kbps}k"
            return kind_u
        return (f"{kind_u} "
                f"{self.bits}/{rate_compact(self.rate)}")

    def in_text_header(self) -> str:
        """v1.6.5 canonical header INPUT chip text (full units, no
        spaces around slash): 'WAV 16bit/44.1kHz', 'FLAC 24bit/96kHz',
        'DSF DSD64 (2.8MHz)', 'MP3 320kbps/44.1kHz'."""
        if self.kind == "radio":
            c = (self.codec_label or "RADIO").upper()
            if self.bits:
                return f"{c} {self.bits}bit/{rate_text(self.rate)}"
            if self.bitrate_kbps and self.rate:
                return f"{c} {self.bitrate_kbps}kbps/{rate_text(self.rate)}"
            if self.rate:
                return f"{c} {rate_text(self.rate)}"
            if self.bitrate_kbps:
                return f"{c} {self.bitrate_kbps}kbps"
            return c
        if self.is_dsd:
            return (f"{self.kind.upper()} {dsd_name(self.dsd_rate)} "
                    f"({rate_text(self.dsd_rate)})")
        kind_u = (self.kind or "").upper()
        if not self.bits:
            if self.bitrate_kbps and self.rate:
                return (f"{kind_u} {self.bitrate_kbps}kbps/"
                        f"{rate_text(self.rate)}")
            if self.rate:
                return f"{kind_u} {rate_text(self.rate)}"
            if self.bitrate_kbps:
                return f"{kind_u} {self.bitrate_kbps}kbps"
            return kind_u
        return f"{kind_u} {self.bits}bit/{rate_text(self.rate)}"


def _ch(n: int) -> str:
    return {1: "Mono", 2: "Stereo"}.get(n, f"{n}ch")


@dataclass
class TrackRef:
    """A playable unit: file (+sample window for CUE images) + metadata."""

    track_id: int = 0
    album_id: int = 0
    number: int = 0
    title: str = ""
    performer: str = ""
    album: str = ""
    file_path: str = ""
    start_sample: int = 0
    end_sample: int = 0          # 0 = to end of file
    duration: float = 0.0
    fmt: FormatInfo = field(default_factory=FormatInfo)
    is_image: int = 0           # shares a long image (CueSheet) file
    is_unregistered: bool = False   # dropped file, not in the Library DB

    def ref_json(self) -> dict:
        return {
            "track_id": self.track_id, "album_id": self.album_id,
            "number": self.number, "title": self.title,
            "performer": self.performer, "album": self.album,
            "file_path": self.file_path,
            "start_sample": self.start_sample,
            "end_sample": self.end_sample, "duration": self.duration,
            "kind": self.fmt.kind, "rate": self.fmt.rate,
            "bits": self.fmt.bits, "channels": self.fmt.channels,
            "dsd_rate": self.fmt.dsd_rate,
            "bitrate_kbps": self.fmt.bitrate_kbps,
            "is_image": self.is_image,
            "is_unregistered": bool(self.is_unregistered),
            "codec_label": self.fmt.codec_label,
        }

    @staticmethod
    def from_json(d: dict) -> TrackRef:
        def _int(key: str, default: int = 0) -> int:
            v = d.get(key, default)
            if v is None:
                return default
            try:
                return int(v)
            except (TypeError, ValueError):
                return default

        def _float(key: str, default: float = 0.0) -> float:
            v = d.get(key, default)
            if v is None:
                return default
            try:
                f = float(v)
                return f if (f == f and abs(f) != float("inf")) else default
            except (TypeError, ValueError):
                return default

        def _str(key: str, default: str = "") -> str:
            v = d.get(key, default)
            return default if v is None else str(v)

        dur = max(0.0, _float("duration", 0.0))
        fmt = FormatInfo(kind=_str("kind", ""), rate=_int("rate", 0),
                         bits=_int("bits", 0),
                         channels=_int("channels", 0),
                         dsd_rate=_int("dsd_rate", 0),
                         bitrate_kbps=_int("bitrate_kbps", 0),
                         duration=dur,
                         codec_label=_str("codec_label", ""))
        return TrackRef(
            track_id=_int("track_id", 0), album_id=_int("album_id", 0),
            number=_int("number", 0), title=_str("title", ""),
            performer=_str("performer", ""), album=_str("album", ""),
            file_path=_str("file_path", ""),
            start_sample=_int("start_sample", 0),
            end_sample=_int("end_sample", 0),
            duration=dur, fmt=fmt,
            is_image=_int("is_image", 0),
            is_unregistered=bool(d.get("is_unregistered", False)))


@dataclass
class PlayItem:
    """One decoded source: what the player thread consumes."""

    ref: TrackRef
    is_image: bool = False       # shares a long image WAV with siblings


@dataclass
class RadioStation:
    name: str
    url: str
    codec: str = ""
    bitrate: int = 0
    station_id: str = ""
    tags: str = ""
