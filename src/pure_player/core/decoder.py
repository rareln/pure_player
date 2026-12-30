"""ffmpeg-based decode for FLAC / MP3 / DSF(DSD) / radio streams.

PCM sources stay native WAV; everything else is decoded to float64 via
an ffmpeg subprocess (measured: ffmpeg 8.0.1 present).  ICY radio
metadata is parsed from ffmpeg's stderr "Stream metadata:" lines.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import struct
import subprocess
import threading
import time
import urllib.request

import numpy as np

from pure_player.core.models import FormatInfo
from pure_player.core.riff_wav import RawPcm

CHUNK_SECONDS = 0.5
LOSSLESS_PCM_KINDS = frozenset({
    "flac", "alac", "aiff", "pcm_s16be", "pcm_s24be", "pcm_s32be",
    "wavpack", "ape", "tta",
})
LOSSY_DIRECT_PCM_KINDS = frozenset({
    "mp3", "mp3adu", "aac", "m4a", "ogg", "vorbis", "opus",
})
DIRECT_DECODE_PCM_KINDS = LOSSLESS_PCM_KINDS | LOSSY_DIRECT_PCM_KINDS


def _kill_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
    except OSError:
        pass


def _decode_to_int_pcm(path: str, fmt: FormatInfo, *,
                       allow_lossy: bool,
                       max_bytes: int = 512 << 20,
                       timeout: float = 120.0,
                       abort: threading.Event | None = None,
                       abort_check=None) -> RawPcm | None:
    if not path or is_http(path) or fmt.is_dsd:
        return None
    if (abort is not None and abort.is_set()) or (
            callable(abort_check) and abort_check()):
        return None
    kind = (fmt.kind or "").lower()
    allowed = DIRECT_DECODE_PCM_KINDS if allow_lossy else LOSSLESS_PCM_KINDS
    if kind not in allowed:
        return None
    rate = int(fmt.rate or 0)
    ch = int(fmt.channels or 0)
    bits = int(fmt.bits or 0)
    is_lossy = kind in LOSSY_DIRECT_PCM_KINDS
    if rate <= 0 or ch <= 0 or (not is_lossy and bits <= 0):
        probed = ffprobe(path)
        rate = rate or probed.rate
        ch = ch or probed.channels
        bits = bits or probed.bits
    if rate <= 0 or ch <= 0:
        return None
    # Lossy codecs decode internally in floating point; preserve full dynamic
    # range in 24-bit signed integer so the Direct RAM-to-DAC integer slot
    # keeps full precision without 16-bit truncation.
    if is_lossy:
        out_bits, codec, out_fmt, tag = 24, "pcm_s24le", "s24le", "S24_3LE"
    elif bits <= 16:
        out_bits, codec, out_fmt, tag = 16, "pcm_s16le", "s16le", "S16LE"
    elif bits <= 24:
        out_bits, codec, out_fmt, tag = 24, "pcm_s24le", "s24le", "S24_3LE"
    else:
        out_bits, codec, out_fmt, tag = 32, "pcm_s32le", "s32le", "S32LE"
    bps = ch * (out_bits // 8)
    if max_bytes > 0 and fmt.duration > 0:
        est = int(fmt.duration * rate) * bps
        if est > max_bytes:
            return None
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "error",
        "-i", path, "-map", "0:a:0", "-vn", "-sn", "-dn",
        "-ar", str(rate), "-ac", str(ch),
        "-acodec", codec, "-f", out_fmt, "-",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        return None
    chunks: list[bytes] = []
    total = 0
    aborted = False
    deadline = time.monotonic() + max(1.0, float(timeout))
    sel = selectors.DefaultSelector()
    try:
        assert proc.stdout is not None and proc.stderr is not None
        sel.register(proc.stdout, selectors.EVENT_READ, "out")
        sel.register(proc.stderr, selectors.EVENT_READ, "err")
        while sel.get_map():
            if (abort is not None and abort.is_set()) or (
                    callable(abort_check) and abort_check()):
                aborted = True
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                aborted = True
                break
            events = sel.select(timeout=min(0.05, rem))
            for key, _mask in events:
                try:
                    piece = os.read(key.fd, 65536)
                except OSError:
                    piece = b""
                if not piece:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "out":
                    chunks.append(piece)
                    total += len(piece)
                    if max_bytes > 0 and total > max_bytes:
                        aborted = True
                        break
            if aborted:
                break
    finally:
        sel.close()
        if aborted:
            _kill_proc(proc)
        else:
            try:
                proc.wait(timeout=max(0.5, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                aborted = True
                _kill_proc(proc)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    if aborted or proc.returncode != 0 or total <= 0:
        return None
    raw = b"".join(chunks)
    usable = (len(raw) // bps) * bps
    if usable <= 0 or (max_bytes > 0 and usable > max_bytes):
        return None
    if usable != len(raw):
        raw = raw[:usable]
    return RawPcm(
        data=raw,
        src_format=tag,
        rate=rate,
        bits=out_bits,
        channels=ch,
        frames=usable // bps,
    )


def decode_lossless_int(path: str, fmt: FormatInfo,
                        max_bytes: int = 512 << 20,
                        timeout: float = 120.0,
                        abort: threading.Event | None = None,
                        abort_check=None) -> RawPcm | None:
    """Decode a local lossless file (FLAC/ALAC/AIFF/...) once into a pure
    integer PCM RawPcm buffer, then terminate ffmpeg immediately.

    v1.5.0 Pure Direct: eliminates the live ffmpeg child process and pipe
    I/O during playback, giving FLAC the exact same zero-process Direct
    RAM-to-DAC path as WAV.  Returns None when the track is too large,
    non-lossless, or decode fails (caller falls back to streaming).
    """
    return _decode_to_int_pcm(
        path, fmt, allow_lossy=False, max_bytes=max_bytes, timeout=timeout,
        abort=abort, abort_check=abort_check)


def decode_to_raw_int(path: str, fmt: FormatInfo,
                      max_bytes: int = 512 << 20,
                      timeout: float = 120.0,
                      abort: threading.Event | None = None,
                      abort_check=None) -> RawPcm | None:
    """v1.6.2 Pure Direct: pre-decode local lossless OR lossy (MP3/M4A/AAC)
    files once into a pure integer PCM RawPcm buffer so macOS Direct
    RAM-to-DAC and Ultra Silence operate with zero live ffmpeg process."""
    return _decode_to_int_pcm(
        path, fmt, allow_lossy=True, max_bytes=max_bytes, timeout=timeout,
        abort=abort, abort_check=abort_check)


def _int0(value) -> int:
    """ffprobe JSON hands back None / "" for many fields — batch2:
    int(None) used to raise TypeError *outside* the try (some DSF /
    streamed files died mid-probe and the library row kept bogus
    zero-format metadata)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def ffprobe(target: str) -> FormatInfo:
    cmd = ["ffprobe", "-v", "quiet", "-print_format", "json",
           "-show_format", "-show_streams", target]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=15).stdout
        data = json.loads(out)
    except Exception:
        return FormatInfo(kind="unknown")
    fmt = FormatInfo()
    stream = {}
    for s in data.get("streams", []):
        if s.get("codec_type") == "audio":
            stream = s
            break
    fmt.kind = (stream.get("codec_name") or "").lower()
    if fmt.kind in ("dsd_lsbf", "dsd_msbf", "dsd_lsbf_planar",
                    "dsd_msbf_planar"):
        # Real-world ffprobe reports DSD byte-rate (352800 for DSD64)
        # instead of 1-bit DSD rate (2822400). Prefer the native DSF/DFF
        # header, falling back to *8 normalization when needed.
        sr = _int0(stream.get("sample_rate"))
        try:
            from pure_player.core import dsd_dop
            meta = dsd_dop.probe_dsd(target)
        except Exception:
            meta = None
        if meta is not None and meta.dsd_rate > 0:
            fmt.dsd_rate = meta.dsd_rate
        else:
            fmt.dsd_rate = sr * 8 if 0 < sr < 1_000_000 else sr
        fmt.bits = 1
        fmt.kind = "dsf"
    else:
        fmt.rate = _int0(stream.get("sample_rate"))
        fmt.bits = (_int0(stream.get("bits_per_raw_sample"))
                    or _int0(stream.get("bits_per_sample")))
    fmt.channels = _int0(stream.get("channels"))
    br = _int0(data.get("format", {}).get("bit_rate"))
    if not br:
        # batch2: the original guard was `if not fmt.rate:` — a
        # leftover typo.  A VBR MP3/FLAC HAS a rate but no container
        # bit_rate, so the per-stream value was never consulted and
        # the UI's bitrate column stayed blank.
        br = _int0(stream.get("bit_rate"))
    fmt.bitrate_kbps = br // 1000
    dur = (data.get("format", {}).get("duration")
           or stream.get("duration") or 0)
    try:
        fmt.duration = float(dur)
    except (TypeError, ValueError):
        fmt.duration = 0.0
    if fmt.kind in ("mp3", "mp3adu"):
        fmt.bits = 0
    return fmt


def is_http(url: str) -> bool:
    return (url or "").lower().startswith(("http://", "https://"))


def build_cmd(url: str, seek_sec: float = 0.0,
              out_rate: int = 0) -> list:
    """ffmpeg decode-to-f64 argv.

    Round 54 FIX (measured): ``-reconnect* / -user_agent / -headers``
    are HTTP-protocol options — with a LOCAL file input ffmpeg aborts
    with "Option reconnect not found. Error opening input file"
    (exit 8, zero bytes).  Only radio (http) ever used this path
    successfully, so unregistered local FLAC/MP3/DSD drops silently
    ended at once.  The HTTP block is therefore gated on the scheme.

    v1.7.1 FIX (measured): ffmpeg only emits live mid-stream ICY
    ``[http @ ...] Metadata update for StreamTitle: ...`` lines at
    ``-loglevel verbose`` (at ``info``, only the initial probe header
    is logged once and subsequent track changes are silently dropped).
    """
    http = is_http(url)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel",
           "verbose" if http else "info"]
    if http:
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "4",
                "-user_agent", "pure-player/1.0",
                "-headers", "Icy-MetaData: 1\r\n"]
    if seek_sec:
        cmd += ["-ss", f"{seek_sec:.3f}"]
    if http:
        cmd += ["-i", url, "-acodec", "pcm_f64le", "-vn"]
    else:
        cmd += ["-i", url, "-map", "0:a:0", "-acodec", "pcm_f64le",
                "-vn", "-sn", "-dn"]
    if out_rate > 0:
        cmd += ["-ar", str(int(out_rate))]
    cmd += ["-f", "f64le", "-"]
    return cmd


def _build_pipe_cmd(out_rate: int = 0) -> list:
    """ffmpeg decode-to-f64 argv reading a raw stream from stdin (used
    for Ogg-FLAC / Ogg-Vorbis / Ogg-Opus chained streams so Python can
    sniff Vorbis Comment metadata updates across track boundaries)."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "verbose",
           "-i", "pipe:0", "-acodec", "pcm_f64le", "-vn"]
    if out_rate > 0:
        cmd += ["-ar", str(int(out_rate))]
    cmd += ["-f", "f64le", "-"]
    return cmd


def _parse_vorbis_comment(payload: bytes) -> dict[str, str]:
    """Parse a standard Vorbis Comment block (used by Ogg-FLAC,
    Ogg-Vorbis, and Ogg-Opus) into lowercase key -> value pairs."""
    if len(payload) < 8:
        return {}
    pos = 0
    vlen = struct.unpack_from("<I", payload, pos)[0]
    pos += 4 + vlen
    if pos + 4 > len(payload):
        return {}
    count = struct.unpack_from("<I", payload, pos)[0]
    pos += 4
    out: dict[str, str] = {}
    for _ in range(min(count, 256)):
        if pos + 4 > len(payload):
            break
        clen = struct.unpack_from("<I", payload, pos)[0]
        pos += 4
        if clen <= 0 or pos + clen > len(payload):
            break
        raw = payload[pos:pos + clen].decode("utf-8", "replace")
        pos += clen
        if "=" in raw:
            k, v = raw.split("=", 1)
            kl = k.strip().lower()
            vs = v.strip()
            if kl and vs:
                out[kl] = vs
    return out


class OggMetadataSniffer:
    """Incremental, non-destructive Ogg page/packet sniffer.

    Extracts Vorbis Comment tags (ARTIST / TITLE / ALBUM / STREAMTITLE)
    from chained Ogg-FLAC, Ogg-Vorbis, and Ogg-Opus live streams whenever
    a new logical bitstream starts (every track change).
    """

    _MAX_BUF = 512 * 1024
    _MAX_PKT = 128 * 1024

    def __init__(self) -> None:
        self._buf = bytearray()
        self._pkt = bytearray()
        self._serial: int | None = None
        self._expect_comment = False

    def feed(self, chunk: bytes) -> list[dict[str, str]]:
        """Feed raw stream bytes and return any newly discovered tag
        dicts (usually 0, or 1 on each track boundary)."""
        if not chunk:
            return []
        self._buf.extend(chunk)
        found: list[dict[str, str]] = []
        while True:
            idx = self._buf.find(b"OggS")
            if idx < 0:
                # Keep trailing 3 bytes in case "OggS" splits a chunk.
                if len(self._buf) > 3:
                    del self._buf[:-3]
                break
            if idx > 0:
                del self._buf[:idx]
            if len(self._buf) < 27:
                break
            nseg = self._buf[26]
            hdr_len = 27 + nseg
            if len(self._buf) < hdr_len:
                break
            seg_table = self._buf[27:hdr_len]
            body_len = sum(seg_table)
            page_len = hdr_len + body_len
            if len(self._buf) < page_len:
                if len(self._buf) > self._MAX_BUF:
                    del self._buf[:4]
                    continue
                break
            hdr_type = self._buf[5]
            serial = struct.unpack_from("<I", self._buf, 14)[0]
            body = bytes(self._buf[hdr_len:page_len])
            del self._buf[:page_len]

            is_bos = bool(hdr_type & 0x02)
            is_cont = bool(hdr_type & 0x01)
            if is_bos or serial != self._serial:
                self._serial = serial
                self._pkt.clear()
                self._expect_comment = True
            elif not is_cont:
                self._pkt.clear()

            # Once we have moved past header pages of the current
            # logical stream, skip packet reassembly until next BOS.
            if not self._expect_comment:
                continue

            off = 0
            for seg_sz in seg_table:
                if len(self._pkt) + seg_sz <= self._MAX_PKT:
                    self._pkt.extend(body[off:off + seg_sz])
                off += seg_sz
                if seg_sz < 255:
                    tags = self._inspect_packet(bytes(self._pkt))
                    self._pkt.clear()
                    if tags:
                        found.append(tags)
                        self._expect_comment = False
                        break
        return found

    @staticmethod
    def _inspect_packet(pkt: bytes) -> dict[str, str]:
        if len(pkt) < 8:
            return {}
        # Ogg-Vorbis comment header: \x03vorbis
        if pkt.startswith(b"\x03vorbis"):
            return _parse_vorbis_comment(pkt[7:])
        # Ogg-Opus comment header: OpusTags
        if pkt.startswith(b"OpusTags"):
            return _parse_vorbis_comment(pkt[8:])
        # Ogg-FLAC metadata packet: 1-byte header (type & 0x7F == 4) +
        # 3-byte big-endian block length + Vorbis Comment payload
        if not pkt.startswith(b"\x7fFLAC") and (pkt[0] & 0x7F) == 4:
            blen = (pkt[1] << 16) | (pkt[2] << 8) | pkt[3]
            if 8 <= blen <= len(pkt) - 4:
                return _parse_vorbis_comment(pkt[4:4 + blen])
        return {}


def _is_hls_url(url: str) -> bool:
    low = (url or "").lower().split("?", 1)[0]
    return low.endswith((".m3u8", ".m3u"))


class FFStream:
    """Streaming float64 PCM from a file or URL, with ICY & Ogg-FLAC
    live metadata updates."""

    def __init__(self, url: str, seek_sec: float = 0.0,
                 channels_hint: int = 2, out_rate: int = 0):
        self.url = url
        self.channels_hint = channels_hint
        self.out_rate = int(out_rate or 0)
        self.meta: dict = {}
        self.rate = self.out_rate or 44100
        self.channels = channels_hint
        self._proc: subprocess.Popen | None = None
        self._err_thread: threading.Thread | None = None
        self._pump_thread: threading.Thread | None = None
        self._http_resp = None
        self._seek = seek_sec
        self.alive = False
        # round 42: measured stream facts (codec / rate / channels /
        # bitrate) parsed from ffmpeg's own INFO/VERBOSE output, plus an
        # explicit Icy-MetaData: 1 request header
        self.detected: dict = {}
        self._detected = threading.Event()
        self._meta_lock = threading.Lock()
        self._leftover = b""       # frame-aligned carry between reads

    def _probe_ogg_http(self):
        """Open a single HTTP GET to detect non-ICY Ogg streams
        (Ogg-FLAC / Ogg-Vorbis / Ogg-Opus).  Returns ``(resp, head)``
        when the stream should be pumped through ``OggMetadataSniffer``
        into ``ffmpeg -i pipe:0``; otherwise closes the probe response
        and returns ``None`` so standard ``ffmpeg -i <url>`` runs."""
        if not is_http(self.url) or _is_hls_url(self.url) or self._seek:
            return None
        req = urllib.request.Request(
            self.url,
            headers={
                "User-Agent": "pure-player/1.0",
                "Icy-MetaData": "1",
            },
        )
        resp = None
        try:
            resp = urllib.request.urlopen(req, timeout=5.0)
            ctype = (resp.headers.get("Content-Type") or "").lower()
            metaint = (resp.headers.get("icy-metaint") or "").strip()
            icy_name = (resp.headers.get("icy-name") or "").strip()
            # If the server provides standard ICY metadata intervals,
            # ffmpeg's own HTTP protocol handles ICY + reconnect natively.
            if metaint:
                resp.close()
                return None
            # Only inspect leading bytes when Content-Type indicates Ogg
            # or is generic/empty on a suspected FLAC/Ogg mount.
            url_low = self.url.lower()
            maybe_ogg = (
                "ogg" in ctype
                or any(tok in url_low
                       for tok in (".ogg", ".opus", "flacm", "/flac",
                                   "-flac", ".flac"))
            )
            if not maybe_ogg:
                resp.close()
                return None
            head = resp.read(4096)
            if not head or not head.startswith(b"OggS"):
                resp.close()
                return None
            if icy_name:
                with self._meta_lock:
                    self.meta["icy-name"] = icy_name
            return resp, head
        except Exception:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            return None

    def start(self) -> None:
        from pure_player.core import runtime
        if not runtime.has_ffmpeg():
            feat = "Internet Radio" if is_http(self.url) else "このフォーマットの再生"
            raise FileNotFoundError(runtime.ffmpeg_missing_message(feat))
        ogg_conn = self._probe_ogg_http()
        if ogg_conn is not None:
            resp, head = ogg_conn
            self._http_resp = resp
            cmd = _build_pipe_cmd(out_rate=self.out_rate)
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, bufsize=0)
            self.alive = True
            self._pump_thread = threading.Thread(
                target=self._pump_ogg_stream, args=(resp, head),
                daemon=True)
            self._pump_thread.start()
        else:
            cmd = build_cmd(self.url, self._seek, out_rate=self.out_rate)
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0)
            self.alive = True
        self._err_thread = threading.Thread(target=self._read_stderr,
                                           daemon=True)
        self._err_thread.start()

    def _apply_ogg_tags(self, tags: dict[str, str]) -> None:
        """Apply freshly sniffed Vorbis Comment tags from an Ogg chain."""
        st = (tags.get("streamtitle") or "").strip()
        artist = (tags.get("artist") or "").strip()
        title = (tags.get("title") or "").strip()
        with self._meta_lock:
            if st:
                self.meta["icy-title"] = st
            elif title:
                # Replace any previous track's artist/title cleanly so a
                # track without an artist tag never inherits the old artist.
                self.meta.pop("icy-title", None)
                self.meta["title"] = title
                if artist:
                    self.meta["artist"] = artist
                else:
                    self.meta.pop("artist", None)
            elif artist:
                self.meta.pop("icy-title", None)
                self.meta["artist"] = artist

    def _pump_ogg_stream(self, resp, head: bytes) -> None:
        """Pump HTTP Ogg stream bytes into ffmpeg stdin while sniffing
        Vorbis Comment updates on every track change."""
        sniffer = OggMetadataSniffer()
        proc = self._proc
        stdin = proc.stdin if proc is not None else None
        cur_resp = resp
        retries = 0
        try:
            if head and self.alive and stdin is not None:
                for tags in sniffer.feed(head):
                    self._apply_ogg_tags(tags)
                stdin.write(head)
            while self.alive and stdin is not None:
                try:
                    data = cur_resp.read(8192)
                except Exception:
                    data = b""
                if not data:
                    try:
                        cur_resp.close()
                    except Exception:
                        pass
                    if not self.alive or retries >= 5:
                        break
                    retries += 1
                    time.sleep(min(1.0 * retries, 4.0))
                    if not self.alive:
                        break
                    try:
                        req = urllib.request.Request(
                            self.url,
                            headers={"User-Agent": "pure-player/1.0"},
                        )
                        cur_resp = urllib.request.urlopen(req, timeout=8.0)
                        self._http_resp = cur_resp
                        continue
                    except Exception:
                        break
                retries = 0
                for tags in sniffer.feed(data):
                    self._apply_ogg_tags(tags)
                try:
                    stdin.write(data)
                except (BrokenPipeError, OSError, ValueError):
                    break
        finally:
            try:
                cur_resp.close()
            except Exception:
                pass
            if stdin is not None:
                try:
                    stdin.close()
                except OSError:
                    pass

    _RE_AUDIO = re.compile(
        r"Audio:\s+([\w\-\[\]]+)[^,]*,\s+(\d+)\s+Hz,"
        r"\s+([\w0-9.\+ ]+?),")
    _RE_BIT = re.compile(r"bitrate:\s*(\d+)\s*kb/s")
    _RE_META_UPDATE = re.compile(
        r"Metadata update for\s+([\w\-]+)\s*:\s*(.*)$", re.I)
    _RE_META = re.compile(r"^\s*([A-Za-z][\w\-]*)\s*:\s*(.*)$")
    _META_KEYS = ("streamtitle", "title", "artist")

    def wait_detected(self, timeout: float = 3.0) -> dict:
        """Block (worker thread only!) until ffmpeg's INFO header has
        been parsed, or `timeout` — the stream keeps flowing either
        way."""
        self._detected.wait(timeout)
        return self.detected

    def current_title(self) -> str:
        """Thread-safe Now Playing title resolved from live metadata."""
        with self._meta_lock:
            icy = (self.meta.get("icy-title") or "").strip()
            if icy:
                return icy
            title = (self.meta.get("title") or "").strip()
            artist = (self.meta.get("artist") or "").strip()
            if artist and title:
                return f"{artist} - {title}"
            if title:
                return title
            return (self.meta.get("icy-name") or "").strip()

    def _merge_meta_line(self, line: str) -> None:
        """ffmpeg prints ICY / Icecast station + Now-Playing metadata as:
        - ``[http @ 0x...] Metadata update for StreamTitle: Artist - Song``
          (live mid-stream updates emitted at ``-loglevel verbose``),
        - ``key : value`` lines (initial stream header dump), and
        - ``k=v;k=v`` blocks for the icecast demuxer — accept all three."""
        mu = self._RE_META_UPDATE.search(line)
        if mu:
            k = mu.group(1).strip().lower()
            v = mu.group(2).strip()
            if k.startswith("icy") or k in self._META_KEYS:
                if k == "streamtitle":
                    k = "icy-title"
                if v:
                    with self._meta_lock:
                        self.meta[k] = v
                        if k == "icy-title":
                            self.meta.pop("title", None)
                            self.meta.pop("artist", None)
            return
        m = self._RE_META.match(line)
        if m:
            k = m.group(1).strip().lower()
            v = m.group(2).strip()
            if k.startswith("icy") or k in self._META_KEYS:
                if k == "streamtitle":
                    k = "icy-title"
                if v:
                    with self._meta_lock:
                        # Avoid overwriting a fresher Ogg-sniffed tag on
                        # initial header flush if we already have one.
                        if self._pump_thread is not None and k in (
                                "title", "artist"):
                            self.meta.setdefault(k, v)
                        else:
                            self.meta[k] = v
            return
        if "=" in line and ";" in line:
            for part in line.lstrip("[").rstrip("]").split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    k = k.strip().lower()
                    if k.startswith("icy") or k in self._META_KEYS:
                        if k == "streamtitle":
                            k = "icy-title"
                        if v.strip():
                            with self._meta_lock:
                                self.meta[k] = v.strip()

    def _read_stderr(self) -> None:
        if not self._proc or not self._proc.stderr:
            self._detected.set()
            return
        # batch2: stop() closes the pipes — iteration must exit
        # quietly instead of dying with "I/O on closed file" in the
        # daemon thread (traceback noise in every seek of a stream)
        try:
            for raw in self._proc.stderr:
                line = raw.decode("utf-8", "replace").rstrip()
                if "Audio:" in line and not self.detected:
                    m = self._RE_AUDIO.search(line)
                    if m:
                        chs = m.group(3).strip().lower()
                        nch = (1 if chs in ("mono", "1 channels")
                               else 2)
                        if "5.1" in chs:
                            nch = 6
                        d = {"codec": m.group(1).split("[")[0]
                             .strip(),
                             "rate": int(m.group(2)),
                             "channels": nch}
                        mb = self._RE_BIT.search(line)
                        if mb:
                            d["bitrate_kbps"] = int(mb.group(1))
                        self.detected = d
                        self._detected.set()
                    continue
                if line.strip().startswith("Stream metadata"):
                    continue
                self._merge_meta_line(line)
        except (ValueError, OSError):
            pass
        finally:
            # Always release wait_detected() when ffmpeg exits early
            self._detected.set()

    def read(self) -> np.ndarray:
        """float64 (frames, channels) or empty array at EOF.

        batch2: bytes are buffered per FRAME (channels × 8 B).  The
        old code truncated at any 8-byte boundary and then re-halved
        the channels whenever the frame count was not divisible — a
        mid-frame pipe cut silently turned stereo audio into mono
        (heard as a downmixed radio stream after a slow network
        chunk).  Leftover tail bytes are carried to the next call."""
        proc = self._proc
        if not proc or not proc.stdout:
            return np.zeros((0, self.channels), np.float64)
        frame = self.channels * 8
        need = int(CHUNK_SECONDS * self.rate) * frame
        raw = self._leftover
        self._leftover = b""
        while len(raw) < need and self.alive:
            try:
                piece = proc.stdout.read(need - len(raw))
            except (OSError, ValueError):
                self.alive = False
                break
            if not piece:
                self.alive = False
                break
            raw += piece
        if not raw:
            return np.zeros((0, self.channels), np.float64)
        usable = (len(raw) // frame) * frame
        self._leftover = raw[usable:]
        if usable == 0:
            # a pipe fragment shorter than one frame while EOF hit:
            # drop it rather than mis-shaping (single-frame streams
            # like mono radio keep frame = 8 and never reach here)
            return np.zeros((0, self.channels), np.float64)
        return np.frombuffer(raw[:usable],
                             dtype="<f8").reshape(-1, self.channels)

    def stop(self) -> None:
        self.alive = False
        self._detected.set()
        resp = self._http_resp
        self._http_resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        # batch2: terminate/kill AND reap, plus close the pipes and
        # join the stderr pump — otherwise every FFmpeg track leaves
        # a zombie Popen + a live reader thread behind (fd + thread
        # leak across a 20-track album, measured at 40+ threads).
        if self._proc:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    try:
                        self._proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            for pipe in (self._proc.stdin, self._proc.stdout,
                         self._proc.stderr):
                try:
                    if pipe:
                        pipe.close()
                except OSError:
                    pass
        t = self._err_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)
        self._err_thread = None
        pt = self._pump_thread
        if pt is not None and pt is not threading.current_thread():
            pt.join(timeout=1.0)
        self._pump_thread = None
