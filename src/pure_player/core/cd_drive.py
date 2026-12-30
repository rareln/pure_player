"""Audio CD (CDDA) support — ported from the proven pure_ripper stack.

Detection/TOC: sysfs ``/sys/class/block/sr*`` + ``cyanrip -I -N`` output
(pure_ripper core/drive.py + tocparse.py — same toolchain, verified here
against a real PIONEER BDR-X13U /dev/sr0, 14 tracks).

Reads (round 52): ``cdparanoia -d DEV -r <track> -`` streams the exact
16-bit little-endian PCM samples (pure_ripper core/audio.py protocol).
Playback defaults to FAST mode ``-Z`` (paranoia verification off):
measured on this PIONEER BDR-X13U, ``-S <n>`` speed forcing is ignored
by the drive (constant ~31 s per 20 MB ≈ 3.7× regardless) while ``-Z``
reaches ~4.2× realtime vs ~2.0× fully verified — and for every test
disc the produced bytes were IDENTICAL with md5 across -Z / -Y / full
verification, so fast reads stay bit-identical on this hardware.
``settings["cd_verify"]=True`` restores full paranoia (archive-grade).
``CddaReader`` fills a growing float64 RAM buffer in the background
while playback consumes its first seconds (progressive start — sound
begins ~2 s after the seek, the whole track ends up in the RAM LRU).

Samples are converted to the same float64 representation the RAM LRU
cache uses, so mlock / cache_status / preload / EQ / ALSA-PipeWire
output work unchanged.

Metadata (round 52): CD-Text via libcdio (ctypes; installed here), the
MusicBrainz DiscID computed EXACTLY per spec (HEX-ASCII SHA-1 + custom
Base64 — verified against this disc's cyanrip DiscID), one
``/discid/<id>?inc=artists+recordings`` call (proper ``PurePlayer/…``
User-Agent per MB policy) → album/artist/per-track titles, Cover Art
Archive ``/release/<mbid>/front-500`` (redirect-following), a
CDDB (gnudb) fallback for discs MB does not know, manual
``search_releases`` / ``release_meta`` for the Search Metadata dialog,
and everything cached on disk per discid (second load = no network).
Offline/unmatched → ``Audio CD`` / ``Track 01`` fallbacks (spec).

Paths are pseudo-files so Player's .wav RAM pipeline handles them:
  local : ``cd:local:/dev/sr0/<discid>/t03.wav``
  remote: ``cd:http://host:8765/<discid>/t03.wav``

macOS (Phase 3B-2): the same API answers the local drive through
``drutil`` (status / toc / tray) plus the per-track AIFF files macOS
auto-mounts under /Volumes for an Audio CD (2ch 16-bit 44.1 kHz
Redbook data; measured on a real cddafs mount in Phase 3B-4, those
are FORM/AIFC with codec 'sowt' = little-endian, classic AIFF
mounts stay big-endian).  Missing tools, empty trays and permission
errors degrade to []/False/CdError like the Linux paths.
"""
from __future__ import annotations

import base64
import ctypes
import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import zlib

import numpy as np
import requests

CD_RATE = 44100
CD_CH = 2
# float64 bytes of one second of CD audio (RAM cache size accounting)
CD_BYTES_PER_SEC = CD_RATE * CD_CH * 8

# MusicBrainz usage policy requires a distinctive, contactable UA
# (round 52 spec).  Same string for the CAA / gnudb calls.
UA = "PurePlayer/1.0 ( https://github.com/local/pure_player )"


def _cache_dir() -> str:
    base = os.environ.get(
        "XDG_CACHE_HOME",
        os.path.expanduser("~/.cache"))
    d = os.path.join(base, "pure_player", "cd")
    os.makedirs(d, exist_ok=True)
    return d


class CdError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# drives + TOC
# ---------------------------------------------------------------------------

def detect_drives() -> list[tuple[str, str]]:
    """[(/dev/srX, model)] via sysfs (pure_ripper drive.py logic);
    on macOS the drutil status table instead (Phase 3B-2)."""
    if sys.platform == "darwin":
        return _mac_detect_drives()
    import glob
    out: list[tuple[str, str]] = []
    for syspath in sorted(glob.glob("/sys/class/block/sr*")):
        name = os.path.basename(syspath)
        dev = f"/dev/{name}"
        if not os.path.exists(dev):
            continue
        model = ""
        for key in ("device/model", "device/vendor"):
            try:
                with open(os.path.join(syspath, key)) as fh:
                    val = fh.read().strip()
                if val:
                    model = f"{model} {val}".strip() if model else val
            except OSError:
                pass
        out.append((dev, model or name))
    return out


# Linux asm errno: ENOMEDIUM = 123 ("No medium found") — resolved
# from the errno module so the platform value is authoritative
# (measured on this kernel via errno.ENOMEDIUM).
_ENOMEDIUM = getattr(errno, "ENOMEDIUM", 123)


def _is_no_media_error(exc: OSError) -> bool:
    """Pure decision half of :func:`quick_probe` (unit-testable):
    ENOMEDIUM/ENOENT say "no media"; EIO with an open tray or an
    audio medium says a disc is there (measured)."""
    return exc.errno in (_ENOMEDIUM, errno.ENOENT)


def quick_probe(dev: str) -> bool:
    """Cheap "is a disc in?" test (worker thread only).

    Measured on this machine's PIONEER drive: opening + a 1-byte read
    of the raw block device answers **ENOMEDIUM (159)** when the tray
    is empty, but **EIO (5)** with an AUDIO CD inserted — audio sectors
    are not raw-block readable even though the disc is there.  So the
    errno, not the success, is the signal; only ENOMEDIUM/ENOENT mean
    "no media"."""
    if sys.platform == "darwin":
        return _mac_probe(dev)
    try:
        fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        try:
            os.read(fd, 2)
            return True                      # data media present
        except BlockingIOError:
            return True
        except OSError as exc:
            return not _is_no_media_error(exc)
    finally:
        os.close(fd)


_RE_DISCID = re.compile(r"DiscID:\s+(\S+)")
_RE_CDDB = re.compile(r"CDDB ID:\s+(\S+)")
_RE_MODEL = re.compile(r"Device model:\s+(.+)")
_RE_TOTAL = re.compile(r"Total time:\s+(?:(\d+):)?(\d+):(\d+)")
_RE_TRACK = re.compile(r"^Track (\d+) info:")
_RE_DUR = re.compile(r"Duration:\s+(?:(\d+):)?(\d+):(\d+)")
_RE_SAMPLES = re.compile(r"Samples:\s+(\d+)")
_RE_FRAMES = re.compile(r"Frames:\s+(\d+)")
_RE_STARTLSN = re.compile(r"Start LSN:\s+(\d+)")


def _hms(m: re.Match) -> float:
    h, mm, ss = m.groups()
    sec = int(mm) * 60 + int(ss)
    if h:
        sec += int(h) * 3600
    return float(sec)


def parse_cyanrip_info(text: str) -> dict:
    """cyanrip -I -N stdout → {discid,cddb,model,total,tracks:[…]} or
    an empty dict when no disc.  (Ported/reduced from pure_ripper
    tocparse.py — frames/CRC/AccurateRip not needed for playback.)"""
    if "DiscID:" not in text:
        return {}
    d: dict = {}
    m = _RE_DISCID.search(text)
    d["discid"] = m.group(1) if m else ""
    m = _RE_CDDB.search(text)
    d["cddb"] = m.group(1) if m else ""
    m = _RE_MODEL.search(text)
    d["model"] = m.group(1).strip() if m else ""
    m = _RE_TOTAL.search(text)
    d["total"] = _hms(m) if m else 0.0
    tracks: list[dict] = []
    cur: dict | None = None
    for line in text.splitlines():
        m = _RE_TRACK.match(line)
        if m:
            cur = {"number": int(m.group(1))}
            tracks.append(cur)
            continue
        if cur is None:
            continue
        m = _RE_DUR.search(line)
        if m and "length" not in cur:
            cur["length"] = _hms(m)
            continue
        m = _RE_SAMPLES.search(line)
        if m:
            # Samples is exact (44100/s); the printed Duration drops
            # the fraction — prefer the sample count for the length
            cur["samples"] = int(m.group(1))
            cur["length"] = int(m.group(1)) / float(CD_RATE)
            continue
        m = _RE_FRAMES.search(line)
        if m:
            cur["frames"] = int(m.group(1))
            continue
        m = _RE_STARTLSN.search(line)
        if m:
            cur["start_lsn"] = int(m.group(1))
            continue
    d["tracks"] = tracks
    d["ntracks"] = len(tracks)
    # MusicBrainz DiscID from the TOC (round 52 — exact spec:
    # frame offsets = LBA+150, leadout = last start + last frames):
    # the fixture disc's computed value equals the DiscID cyanrip
    # itself printed, which is the strongest possible verification.
    offs = [int(t["start_lsn"]) + 150 for t in tracks
            if t.get("start_lsn") is not None]
    if tracks and len(offs) == len(tracks):
        last = tracks[-1]
        frames = int(last.get("frames") or 0)
        if frames:
            d["leadout"] = int(last["start_lsn"]) + frames + 150
            d["offs"] = offs
            try:
                d["mbid"] = mb_discid(
                    int(tracks[0].get("number", 1)),
                    int(last.get("number", len(tracks))),
                    d["leadout"], offs)
            except ValueError:
                pass
    return d


def mb_discid(first: int, last: int, leadout: int,
              offsets: list) -> str:
    """MusicBrainz DiscID, per the official algorithm: SHA-1 over the
    uppercase-HEX-ASCII text ``"%02X%02X"`` (first/last track) + 100
    ``"%08X"`` frame offsets (offset[0]=lead-out, offset[n]=track n
    start LBA+150, zeros pad to 100), then Base64 with ``+/`` → ``._``
    and ``=`` → ``-``.  (The hash input is ASCII hex text — measured:
    hashing the raw integers instead NEVER reproduces a real DiscID;
    the fixture's cyanrip value is the regression test.)"""
    fo = [0] * 100
    fo[0] = int(leadout) & 0xFFFFFFFF
    base = int(first)
    for i, off in enumerate(offsets):
        idx = base + i
        if 0 < idx < 100:
            fo[idx] = int(off) & 0xFFFFFFFF
    s = f"{int(first) & 0xFF:02X}{int(last) & 0xFF:02X}"
    for v in fo:
        s += format(int(v), "08X")
    digest = hashlib.sha1(s.encode("ascii")).digest()
    b64 = base64.b64encode(digest).decode("ascii")
    return (b64.replace("+", ".").replace("/", "_")
            .replace("=", "-"))


def read_toc(device: str, timeout: int = 25) -> dict:
    """Run cyanrip -I -N (proven pure_ripper TOC source); raises
    CdError when the drive is missing / no disc.  macOS: drutil toc
    instead — same output dict shape (Phase 3B-2)."""
    if sys.platform == "darwin":
        return _mac_read_toc(device, timeout=timeout)
    cmd = ["cyanrip", "-I", "-N"]
    if device:
        cmd += ["-d", device]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout)
    except FileNotFoundError as exc:
        raise CdError("cyanrip is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise CdError("cyanrip -I timed out") from exc
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    info = parse_cyanrip_info(text)
    if not info:
        detail = ""
        for line in text.splitlines():
            if "WARN" in line or "error" in line.lower():
                detail = line.strip()
                break
        raise CdError(detail or "no audio CD detected")
    info["device"] = device
    # our own DiscID is authoritative when cyanrip printed none
    if not info.get("discid") and info.get("mbid"):
        info["discid"] = info["mbid"]
    return info


def close_tray(device: str) -> bool:
    """`eject -t` (tray close / drive reset) — the measured recovery
    for a drive stuck answering 'No medium' after a failed access.
    batch4: success is the exit code, not "the command ran"."""
    if sys.platform == "darwin":
        return _mac_tray("close")
    try:
        r = subprocess.run(["eject", "-t", device], timeout=8,
                           capture_output=True)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def eject_device(device: str) -> bool:
    if sys.platform == "darwin":
        return _mac_tray("eject")
    # batch4: honest success = eject's OWN exit code — the old code
    # returned True whenever the process merely ran, so a failure to
    # open the tray still showed " ejected" in the UI.
    try:
        r = subprocess.run(["eject", device], capture_output=True,
                           timeout=10)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------------------
# CD-Text via libcdio (round 52).  The cd-info / icedax CLIs are not
# installed on this system, but libcdio's SHARED LIBRARY is
# (libcdio19t64, measured) — ctypes answers the same CD-Text queries
# without shipping or requiring a CLI.  Verified against the real
# drive: open succeeds / track count matches; this disc carries no
# CD-Text (all fields None) → {} and the normal fallbacks apply.
# ---------------------------------------------------------------------------

_CT_TITLE = 0        # CDTEXT_FIELD_TITLE (album for track 0, song for n)
_CT_ARTIST = 1       # CDTEXT_FIELD_ARTIST (album artist / song artist)


_CDTEXT_CHILD = r'''
import ctypes, json, sys


def probe(dev):
    lib = None
    for name in ("libcdio.so.23", "libcdio.so.22", "libcdio.so.21",
                 "libcdio.so.20", "libcdio.so.19", "libcdio.so",
                 "libcdio.dylib"):
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    if lib is None:
        return {}
    opener = "cdio_open_osx" if sys.platform == "darwin" \
        else "cdio_open_linux"
    fopen = getattr(lib, opener)
    fopen.restype = ctypes.c_void_p
    fopen.argtypes = [ctypes.c_char_p, ctypes.c_int]
    handle = fopen(os.fsencode(dev), 0)
    if not handle:
        return {}
    try:
        # batch4 (measured against /usr/lib/x86_64-linux-gnu/
        # libcdio.so.19 = the 2.x API): cdio_get_cdtext takes ONE
        # argument and returns a cdtext_t*, values come from
        # cdtext_get_const(cdtext, field, track).  The old 3-arg
        # char* call is the pre-2.0 signature — wrong ABI here.
        if hasattr(lib, "cdtext_get_const"):
            getcd = lib.cdio_get_cdtext
            getcd.restype = ctypes.c_void_p
            getcd.argtypes = [ctypes.c_void_p]
            cdt = getcd(handle)
            if not cdt:
                return {}
            getv = lib.cdtext_get_const
            getv.restype = ctypes.c_char_p
            getv.argtypes = [ctypes.c_void_p, ctypes.c_int,
                             ctypes.c_int]

            def field(track, what):
                return getv(cdt, int(what), int(track))
        else:
            get = lib.cdio_get_cdtext
            get.restype = ctypes.c_char_p
            get.argtypes = [ctypes.c_void_p, ctypes.c_int,
                            ctypes.c_int]

            def field(track, what):
                return get(handle, int(what), int(track))

        def clean(raw):
            if not raw:
                return ""
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", "replace")
            return str(raw).strip()

        def f(track, what):
            return clean(field(track, what))

        album = f(0, 0)               # cdtext_field TITLE
        artist = f(0, 1)              # cdtext_field ARTIST
        ntr = -1
        try:
            cnt = lib.cdio_get_num_tracks
            cnt.restype = ctypes.c_int
            cnt.argtypes = [ctypes.c_void_p]
            ntr = int(cnt(handle))
        except Exception:
            ntr = -1
        if ntr <= 0 or ntr > 99:
            ntr = min(max(ntr, 0), 99) or 99
        tracks = []
        for n in range(1, ntr + 1):
            t = f(n, 0)
            p = f(n, 1)
            if t or p:
                tracks.append({"number": n, "title": t,
                               "performer": p})
        if not album and not tracks:
            return {}
        return {"album": album, "artist": artist, "tracks": tracks}
    finally:
        try:
            lib.cdio_destroy(ctypes.c_void_p(handle))
        except Exception:
            pass


import os
try:
    print(json.dumps(probe(sys.argv[1]) or {}))
except Exception:
    print("{}")
'''


def cdtext_read(device: str, lib=None) -> dict:
    """CD-Text (album / artist / per-track titles) or {} — never
    raises: no library, no drive or no CD-Text all give {}.

    Round 52 (measured): calling libcdio in-process from a worker
    thread right after cyanrip touched the drive SEGFAULTS inside
    the C library — uncatchable, kills the app.  So the production
    probe runs in a child process; a crashed child simply means
    "no CD-Text".  Passing `lib` runs the ctypes path in-process
    (unit-test seam)."""
    if lib is not None:
        return _cdtext_inprocess(device, lib)
    if not device or not os.path.exists(device):
        return {}
    try:
        out = subprocess.run([sys.executable, "-c", _CDTEXT_CHILD,
                              device], capture_output=True,
                             timeout=15)
    except (OSError, subprocess.SubprocessError):
        return {}
    if out.returncode != 0:
        return {}
    try:
        data = json.loads(out.stdout.decode("utf-8", "replace"))
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _cdtext_field_getter(lib, handle):
    """batch4: build field(track, what) → raw c_char_p for the two
    real libcdio ABIs (verified on this machine against
    libcdio.so.19 = 2.x: one-arg cdio_get_cdtext + cdtext_get_const
    (cdtext, field, track); pre-2.0: cdio_get_cdtext(cdio, field,
    track)).  argtypes/restype are declared for every entry so the
    64-bit pointers never go through default int marshalling."""
    if hasattr(lib, "cdtext_get_const"):
        getcd = lib.cdio_get_cdtext
        getcd.restype = ctypes.c_void_p
        getcd.argtypes = [ctypes.c_void_p]
        cdt = getcd(handle)
        if not cdt:
            return None
        getv = lib.cdtext_get_const
        getv.restype = ctypes.c_char_p
        getv.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        return lambda track, what: getv(cdt, int(what), int(track))
    get = lib.cdio_get_cdtext
    get.restype = ctypes.c_char_p
    get.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    return lambda track, what: get(handle, int(what), int(track))


def _cdtext_inprocess(device: str, lib) -> dict:
    handle = None
    try:
        fopen = getattr(lib, "cdio_open_osx" if sys.platform
                       == "darwin" else "cdio_open_linux")
        fopen.restype = ctypes.c_void_p
        fopen.argtypes = [ctypes.c_char_p, ctypes.c_int]
        handle = fopen(os.fsencode(device), 0)
        if not handle:
            return {}
        field = _cdtext_field_getter(lib, handle)
        if field is None:
            return {}

        def clean(raw):
            if not raw:
                return ""
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8", "replace")
            return str(raw).strip()

        album = clean(field(0, _CT_TITLE))
        artist = clean(field(0, _CT_ARTIST))
        ntr = -1
        try:
            cnt = lib.cdio_get_num_tracks
            cnt.restype = ctypes.c_int
            cnt.argtypes = [ctypes.c_void_p]
            ntr = int(cnt(handle))
        except (AttributeError, TypeError, ValueError):
            ntr = -1
        if ntr <= 0 or ntr > 99:
            ntr = min(max(ntr, 0), 99) or 99
        tracks = []
        for n in range(1, ntr + 1):
            title = clean(field(n, _CT_TITLE))
            perf = clean(field(n, _CT_ARTIST))
            if title or perf:
                tracks.append({"number": n, "title": title,
                               "performer": perf})
        if not album and not tracks:
            return {}
        return {"album": album, "artist": artist, "tracks": tracks}
    except (AttributeError, OSError, ValueError):
        return {}
    finally:
        if handle:
            try:
                lib.cdio_destroy(ctypes.c_void_p(handle))
            except (AttributeError, OSError, TypeError):
                pass


def merge_cdtext(info: dict, cdtext: dict) -> dict:
    """Apply CD-Text into a TOC dict (round 52 order: CD-Text first;
    online MusicBrainz/CDDB lookups may still refine it later)."""
    if not cdtext:
        return info
    if cdtext.get("album"):
        info["album"] = cdtext["album"]
    if cdtext.get("artist"):
        info["artist"] = cdtext["artist"]
    info["cdtext"] = True
    by_no = {int(t.get("number", 0)): t
             for t in cdtext.get("tracks", [])}
    for t in info.get("tracks", []):
        src = by_no.get(int(t.get("number", 0)))
        if not src:
            continue
        if src.get("title"):
            t["title"] = src["title"]
        if src.get("performer"):
            t["performer"] = src["performer"]
    return info


CD_SECTOR_FRAMES = 588


def align_cd_frame(frame: int) -> int:
    """Round a sample frame offset down to the nearest CD sector
    boundary (588 frames = 1/75 s) so Linux cdparanoia, macOS
    cddafs and remote HTTP range reads agree bit-for-bit."""
    f = max(0, int(frame or 0))
    return (f // CD_SECTOR_FRAMES) * CD_SECTOR_FRAMES


def _cdparanoia_msf(frame: int) -> str:
    sec = max(0, int(frame)) // CD_SECTOR_FRAMES
    ff = sec % 75
    tot = sec // 75
    mm = tot // 60
    ss = tot % 60
    return f"{mm:02d}:{ss:02d}.{ff:02d}"


def cd_read_argv(device: str, track: int, speed: int = 0,
                 verify: bool = False, start_frame: int = 0,
                 end_frame: int | None = None) -> list:
    """cdparanoia argv (round 52): default FAST — ``-Z`` disables the
    paranoia re-read verification, which was the only thing making
    reads slow here (the drive already runs at its own full speed;
    ``-S n`` forcing is ignored by this PIONEER — measured).  md5
    comparison across -Z / -Y / full-verify of the same real track
    was identical, so -Z remains bit-identical on this hardware.

    When ``start_frame > 0`` or ``end_frame is not None``, uses
    cdparanoia's track-relative span syntax (``T[mm:ss.ff]`` or
    ``T[mm:ss.ff]-T[mm:ss.ff]``) for fast mid-track seeks and
    prefix backfills."""
    t = int(track)
    s0 = max(0, int(start_frame or 0))
    if s0 == 0 and end_frame is None:
        span = str(t)
    elif end_frame is None:
        span = f"{t}[{_cdparanoia_msf(s0)}]"
    else:
        e_sec = max(s0 // CD_SECTOR_FRAMES,
                    (int(end_frame) + CD_SECTOR_FRAMES - 1)
                    // CD_SECTOR_FRAMES)
        span = (f"{t}[{_cdparanoia_msf(s0)}]-"
                f"{t}[{_cdparanoia_msf(e_sec * CD_SECTOR_FRAMES)}]")
    cmd = ["cdparanoia", "-d", device, "-r", span, "-"]
    try:
        sp = int(speed or 0)
    except (TypeError, ValueError):
        sp = 0
    if sp > 0:
        cmd[1:1] = ["-S", str(sp)]
    if not verify:
        cmd[1:1] = ["-Z"]
    return cmd


def read_samples(device: str, track: int,
                 timeout: int = 180, speed: int = 0,
                 verify: bool = False) -> np.ndarray:
    """Bit-perfect CDDA → float64 stereo (cdparanoia raw little-endian
    PCM; pure_ripper audio.py protocol).  Round 52: fast mode is the
    default (see :func:`cd_read_argv` — measured ~4.2× realtime on
    this PIONEER drive vs ~2.0× fully verified, byte-identical
    output); ``verify=True`` restores full read verification.
    macOS (Phase 3B-2): the same geometry is already on disk — the
    mounted per-track AIFF is decoded straight to float64."""
    if sys.platform == "darwin":
        return _mac_read_samples(device, int(track))
    cmd = cd_read_argv(device, track, speed=speed, verify=verify)
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,
                              timeout=timeout)
    except FileNotFoundError as exc:
        raise CdError("cdparanoia is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise CdError("cdparanoia read timed out") from exc
    raw = proc.stdout or b""
    if len(raw) < 32 or proc.returncode != 0:
        raise CdError(f"cdparanoia produced no audio "
                      f"(exit {proc.returncode})")
    n = len(raw) // 2
    pcm = np.frombuffer(raw[:n * 2], dtype="<i2")
    return pcm.astype(np.float64).reshape(-1, CD_CH) / 32768.0


class CddaReader:
    """One CDDA track read into a GROWING float64 RAM buffer while a
    consumer plays its first seconds (round 52 progressive playback:
    audio starts once ~2 s are buffered — the drive fills at 4×+ and
    the play head consumes at 1×, so seeks are plain indexes into
    what has been buffered; the full array lands in the player's RAM
    LRU through ``on_done`` when the read completes).

    Owns exactly one producer (cdparanoia subprocess on Linux; the
    mounted AIFF file on macOS — Phase 3B-2, no cdparanoia there);
    :meth:`cancel` stops it.  All public methods are thread-safe.
    ``argv`` may be replaced for tests (any command emitting raw
    s16le stereo frames on stdout)."""

    _READ_BYTES = 16384 * 4      # 16 k frames per read — snappy fill

    def __init__(self, device: str, track: int, speed: int = 0,
                 verify: bool = False, argv: list | None = None,
                 on_done=None, start_frame: int = 0,
                 end_frame: int | None = None) -> None:
        self.start_frame = max(0, int(start_frame or 0))
        self.end_frame = (
            max(self.start_frame, int(end_frame))
            if end_frame is not None else None)
        self._cmd = (list(argv) if argv else cd_read_argv(
            device, track, speed=speed, verify=verify,
            start_frame=self.start_frame,
            end_frame=self.end_frame))
        self._device = str(device)
        self._track = int(track)
        # Phase 3B-2: macOS has no cdparanoia.  With the default
        # argv the producer decodes this track's mounted AIFF file
        # instead — same growing-buffer / cancel / progress contract,
        # and cd_network shares it through the very same API.
        self._mac = argv is None and sys.platform == "darwin"
        self.on_done = on_done
        self._cond = threading.Condition()
        self._chunks: list = []
        self._frames = 0
        self._done = False
        self._error: str | None = None
        self._cancel = False
        self._proc = None
        # batch4: guard the subprocess handle itself — cancel() that
        # arrives between start() and the Popen assignment used to
        # find None and the read kept running (one unintended
        # optical drive access per race).
        self._proc_lock = threading.Lock()
        self._thread = None

    # ----- lifecycle -----
    def start(self) -> None:
        self._thread = threading.Thread(target=self._pump,
                                        daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel = True
        with self._proc_lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    @property
    def done(self) -> bool:
        with self._cond:
            return self._done

    @property
    def error(self) -> str | None:
        with self._cond:
            return self._error

    # ----- consumer side (player thread) -----
    def avail(self) -> int:
        """Frames currently buffered."""
        with self._cond:
            return self._frames

    def wait_frames(self, n: int, timeout: float = 30.0) -> int:
        """Block until ``n`` frames are buffered, the read ends, or
        ``timeout`` passes.  Returns the frames available now."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._frames < n and not self._done:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(min(left, 0.5))
            return self._frames

    def get(self, pos: int, count: int) -> np.ndarray:
        """Frames ``[pos, pos+count)`` as buffered (may be shorter;
        empty array when past the fill point)."""
        with self._cond:
            start = max(0, int(pos))
            if start >= self._frames:
                return np.zeros((0, CD_CH), dtype=np.float64)
            end = min(start + int(count), self._frames)
            out = np.empty((end - start, CD_CH), dtype=np.float64)
            done = 0
            off = 0
            for c in self._chunks:
                cl = c.shape[0]
                if off + cl <= start:
                    off += cl
                    continue
                a = max(0, start - off)
                b = cl
                if off + cl >= end:
                    b = end - off
                take = b - a
                out[done:done + take] = c[a:b]
                done += take
                off += cl
                if off >= end:
                    break
            return out

    def full(self) -> np.ndarray:
        """The complete array once the read finished successfully."""
        with self._cond:
            if not self._done:
                raise CdError("CddaReader still reading")
            if self._error:
                raise CdError(self._error)
            if not self._chunks:
                return np.zeros((0, CD_CH), dtype=np.float64)
            if len(self._chunks) == 1:
                return self._chunks[0]
            return np.concatenate(self._chunks, axis=0)

    # ----- producer thread -----
    def _pump(self) -> None:
        err: str | None = None
        if self._mac:
            self._pump_mac()
            return
        proc = None
        try:
            proc = subprocess.Popen(self._cmd,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
            with self._proc_lock:
                self._proc = proc
                if self._cancel:      # cancelled before we began
                    try:
                        proc.terminate()
                    except OSError:
                        pass
            read = getattr(proc.stdout, "read", None)
            limit = (max(0, self.end_frame - self.start_frame)
                     if self.end_frame is not None else None)
            carry = b""
            frame_bytes = CD_CH * 2
            while True:
                if limit is not None and self._frames >= limit:
                    break
                chunk = read(self._READ_BYTES) if read else b""
                if not chunk:
                    break
                raw = carry + chunk
                use = (len(raw) // frame_bytes) * frame_bytes
                carry = raw[use:]
                if use <= 0:
                    continue
                pcm = np.frombuffer(raw[:use], dtype="<i2")
                frames = pcm.reshape(-1, CD_CH).astype(
                    np.float64) / 32768.0
                if limit is not None:
                    rem = limit - self._frames
                    if rem <= 0:
                        break
                    if frames.shape[0] > rem:
                        frames = frames[:rem]
                with self._cond:
                    if self._cancel:
                        break
                    self._chunks.append(frames)
                    self._frames += frames.shape[0]
                    self._cond.notify_all()
                if limit is not None and self._frames >= limit:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                    break
            try:
                rc = proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    rc = proc.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    rc = -1
            reached_limit = (limit is not None and self._frames >= limit)
            if not self._cancel and not reached_limit and rc != 0:
                err = f"cdparanoia exit {rc}"
        except FileNotFoundError:
            err = "cdparanoia is not installed"
        except (OSError, ValueError) as exc:
            err = str(exc)
        finally:
            # batch4: the child is ALWAYS reaped (terminate → wait →
            # kill → close stdout) even when the read raised or was
            # cancelled mid-stream — an unreaped cdparanoia kept the
            # optical drive busy and blocked the next access.
            try:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                if proc is not None and proc.stdout is not None:
                    proc.stdout.close()
            except (OSError, ValueError):
                pass
            with self._proc_lock:
                self._proc = None
        if self._cancel:
            err = "cancelled"
        with self._cond:
            self._error = err
            self._done = True
            self._cond.notify_all()
        cb = self.on_done
        if cb is not None and err is None:
            try:
                cb()
            except Exception:
                pass

    def _pump_mac(self) -> None:
        """macOS producer (Phase 3B-2; TRUE chunk reading since
        Phase 3B-5): there is no cdparanoia on that platform, so
        only the AIFF header (FORM/COMM/SSND) is parsed up front,
        then fixed groups of ``_MAC_STREAM_FRAMES`` frames (1 s)
        are read with the file and converted per chunk into the
        growing buffer — nothing waits for the whole file;
        progressive start, index-only seeks and cancel() (which
        abandons the remaining file reads immediately) behave
        exactly like the subprocess path."""
        err: str | None = None
        try:
            self._pump_mac_chunks()
        except (CdError, OSError, ValueError) as exc:
            err = str(exc)
        if self._cancel:
            err = "cancelled"
        with self._cond:
            self._error = err
            self._done = True
            self._cond.notify_all()
        cb = self.on_done
        if cb is not None and err is None:
            try:
                cb()
            except Exception:
                pass

    def _pump_mac_chunks(self) -> None:
        """The chunked read + decode loop behind _pump_mac.
        Raises = the same CdError contract as ``aiff_to_samples``
        (compressed AIFC codecs / wrong geometry stay errors)."""
        timing = bool(os.environ.get("PURE_PLAYER_CD_TIMING"))
        t0 = time.monotonic() if timing else 0.0
        root = _mac_aiff_root(self._device)
        if not root:
            raise CdError("no audio CD mounted")
        path = _mac_aiff_path(root, self._track)
        t_root = time.monotonic() if timing else 0.0
        got_frames = 0
        first_logged = False
        with open(path, "rb") as fh:
            t_open = time.monotonic() if timing else 0.0
            pcm_type, total_bytes, data_pos = _aiff_stream_header_ex(fh)
            t_hdr = time.monotonic() if timing else 0.0
            total_frames = total_bytes // (CD_CH * 2)
            s0 = min(self.start_frame, total_frames)
            s1 = (total_frames if self.end_frame is None
                  else min(max(s0, self.end_frame), total_frames))
            if s0 > 0:
                fh.seek(data_pos + s0 * CD_CH * 2)
            left = (s1 - s0) * CD_CH * 2
            step = _MAC_STREAM_FRAMES * CD_CH * 2
            while left > 0:
                if self._cancel:
                    return      # stop reading the rest at once
                raw = fh.read(min(step, left))
                if not raw:
                    break
                left -= len(raw)
                keep = (len(raw) // (CD_CH * 2)) * (CD_CH * 2)
                if keep < len(raw):
                    raw = raw[:keep]    # pad/tail byte: end here
                    left = 0
                if not raw:
                    break
                frames = (np.frombuffer(raw, dtype=pcm_type)
                          .astype(np.float64)
                          .reshape(-1, CD_CH) / 32768.0)
                with self._cond:
                    if self._cancel:
                        return
                    self._chunks.append(frames)
                    self._frames += frames.shape[0]
                    got_frames += frames.shape[0]
                    self._cond.notify_all()
                if timing and not first_logged:
                    first_logged = True
                    t_c1 = time.monotonic()
                    sys.stderr.write(
                        f"[cd-timing] mac trk={self._track} "
                        f"start={s0} "
                        f"root={(t_root - t0) * 1000:.0f}ms "
                        f"open={(t_open - t_root) * 1000:.0f}ms "
                        f"hdr={(t_hdr - t_open) * 1000:.0f}ms "
                        f"chunk1={(t_c1 - t_hdr) * 1000:.0f}ms\n")
                    sys.stderr.flush()
        if not got_frames:
            raise CdError("AIFF has no audio samples")


_MAC_STREAM_FRAMES = 14700
"""Frames per f.read() inside the macOS chunk producer: 14700 =
25 CD sectors = 1/3 s of CD audio (s16 stereo = 58800 B). Keeps
first-chunk arrival and cancel() turnaround fast while staying
aligned to Redbook sector boundaries."""


def _aiff_stream_header_ex(fh) -> tuple[str, int, int]:
    """Parse ONLY an AIFF/AIFC file's headers (FORM, COMM, SSND
    8-byte header) from a file handle and return
    ``(numpy sample dtype, SSND sample bytes remaining, data_pos)``.
    See :func:`_aiff_stream_header` for the error contract."""
    head = fh.read(12)
    if len(head) < 12 or head[:4] != b"FORM":
        raise CdError("not an AIFF file")
    form = head[8:12]
    if form not in (b"AIFF", b"AIFC"):
        raise CdError("AIFF: missing FORM/AIFF header")
    chans = bits = rate = 0
    have_comm = False
    pcm_type = ">i2"
    pos = 12
    data_bytes = -1
    ssnd_data_pos: int | None = None
    while True:
        fh.seek(pos)
        chunk = fh.read(8)
        if len(chunk) < 8:
            break
        ident = chunk[:4]
        size = int.from_bytes(chunk[4:8], "big")
        if ident == b"COMM":
            body = fh.read(size) if size > 0 else b""
            if len(body) < 18:
                raise CdError("AIFF COMM chunk truncated")
            chans = int.from_bytes(body[0:2], "big")
            bits = int.from_bytes(body[6:8], "big")
            rate = _ext80_to_int(body[8:18])
            if form == b"AIFC" and len(body) >= 22:
                codec = body[18:22]
                if codec == b"sowt":
                    pcm_type = "<i2"
                elif codec not in (b"NONE", b"twos"):
                    raise CdError(f"AIFF codec {codec!r} unsupported")
            have_comm = True
            if ssnd_data_pos is not None:
                fh.seek(ssnd_data_pos)
                break
        elif ident == b"SSND":
            if size < 8:
                raise CdError("AIFF SSND chunk truncated")
            shdr = fh.read(8)
            if len(shdr) < 8:
                raise CdError("AIFF SSND chunk truncated")
            off = int.from_bytes(shdr[0:4], "big")
            block = int.from_bytes(shdr[4:8], "big")
            rest = size - 8 - off
            data_bytes = min(block, rest) if block else rest
            ssnd_data_pos = pos + 16 + off
            if have_comm:
                if off:
                    fh.seek(ssnd_data_pos)
                break
        pos += 8 + size + (size & 1)   # chunks are even-padded
    if chans != CD_CH or bits != 16 or rate != CD_RATE:
        raise CdError(f"audio CD needs 2ch/16bit/44.1k AIFF, got "
                      f"{chans}ch/{bits}bit/{rate}Hz")
    if data_bytes < 4 or ssnd_data_pos is None:
        raise CdError("AIFF has no audio samples")
    return pcm_type, data_bytes, ssnd_data_pos


def _aiff_stream_header(fh) -> tuple[str, int]:
    """Parse ONLY an AIFF/AIFC file's headers (FORM, COMM, SSND
    8-byte header) from a file handle and return
    ``(numpy sample dtype, SSND sample bytes remaining)`` — the
    same validation and CdError texts as the whole-buffer
    ``aiff_to_samples``: codec 'sowt' (AIFC little endian) reads
    ``<i2``, NONE/twos or plain AIFF read ``>i2``, and real
    compressed codecs (ima4/alaw/ulaw/...) stay errors.

    Crucially, NEVER reads the SSND payload (40-60 MB of PCM) or
    unrelated chunks: only the 8-byte SSND offset/block header is
    read, and unknown chunks are skipped via seek(). The handle is
    left positioned at the first sample byte for streaming reads."""
    pcm_type, data_bytes, _pos = _aiff_stream_header_ex(fh)
    return pcm_type, data_bytes


# ---------------------------------------------------------------------------
# macOS (darwin) drive access — Phase 3B-2.  ``drutil`` is the system
# CLI for optical drives (status / toc / tray; the exit code is the
# truth).  An inserted Audio CD is additionally auto-mounted under
# /Volumes with ONE AIFF FILE PER TRACK — plain Redbook data in an
# AIFF wrapper.  Measured on a real iMac Pro cddafs mount
# (Phase 3B-4): those files are FORM/AIFC with COMM codec 'sowt',
# i.e. uncompressed 2ch 16-bit LITTLE-endian 44.1 kHz; classic
# AIFF mounts carry big-endian data.  The status/toc parsers follow
# real captured tables (macOS 10.x and 26.x share the layout); any
# unrecognised, a missing tool or an empty tray degrades to
# [] / False / CdError — never a crash, mirroring the Linux paths.
# The AIFF parser is self-contained on purpose: ``aifc`` is
# deprecated in 3.12 and removed in 3.13.
# ---------------------------------------------------------------------------

_VOLUMES = "/Volumes"
_MAC_AIFF_EXT = (".aif", ".aiff", ".aifc")
_MAC_MAX_DIGITS = 10 ** 9
_RE_MAC_HEAD = re.compile(r"(?im)^ *(?:Vendor +Product +Rev|Driver:)")
_RE_MAC_MODEL_HDR = re.compile(r"(?im)^ *Vendor +Product +Rev")
_RE_MAC_DEV = re.compile(r"(?:Name|Device): *(/dev/\S+)")
_RE_MAC_VKEY = re.compile(r"(?im)^ *Vendor *: *(.+)$")
_RE_MAC_NKEY = re.compile(r"(?im)^ *Name *: *(.+)$")
_RE_MAC_NO_MEDIA = re.compile(r"(?i)Media: *(?:No Media|Empty)")
_RE_MAC_HAS_MEDIA = re.compile(r"(?i)Media Present")
_RE_MAC_TRACK_COUNT = re.compile(r"(?i)Tracks: *(\d+)")
_RE_MAC_SPACE_USED = re.compile(r"(?i)Space Used:.*blocks: *([1-9]\d*)")
_RE_MAC_TOC_TRACK = re.compile(
    r"(?i)Session +\d+ *, *Track +(\d+) *: *(\d+):(\d+)[:.](\d+)")
_RE_MAC_LEADOUT = re.compile(r"(?i)Lead-out: *(\d+):(\d+)[:.](\d+)")
_RE_MAC_FIRST_TRACK = re.compile(r"(?i)First +track: *(\d+)")
_RE_MAC_LAST_TRACK = re.compile(r"(?i)Last +track: *(\d+)")


def _mac_tool(argv: list, timeout: float = 15.0) -> str:
    """Run drutil / diskutil and return stdout.  A missing tool, a
    failed verb ('no media' exits 1 with stderr-only output) and a
    timeout all answer '' — callers read '' as 'no information'
    (empty list / no media / CdError): the safe-degradation rule."""
    try:
        r = subprocess.run([str(a) for a in argv], capture_output=True,
                           text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout or ""


def _mac_model(block: str) -> str:
    """Drive description from one status block; two real layouts:
    the modern column header with the model line right below it, or
    the legacy 'Vendor:'/'Name:' key lines."""
    vkey = _RE_MAC_VKEY.search(block)
    if vkey:
        name = ""
        nkey = _RE_MAC_NKEY.search(block)
        if nkey:
            cand = nkey.group(1).strip()
            if not cand.startswith("/dev/"):
                name = cand
        return f"{vkey.group(1).strip()} {name}".strip()
    lines = block.splitlines()
    for i, line in enumerate(lines):
        if _RE_MAC_MODEL_HDR.match(line):
            for nxt in lines[i + 1:]:
                text = " ".join(nxt.split())
                if text and ":" not in text:
                    return text
            break
    return ""


def _mac_media_present(block: str) -> bool:
    """Media flag of one status block — measured signals: modern
    'Media: No Media', legacy 'Media Present', session 'Tracks: n'
    and 'Space Used' counters.  Unknown states say False (no disc)."""
    if _RE_MAC_NO_MEDIA.search(block):
        return False
    if _RE_MAC_HAS_MEDIA.search(block):
        return True
    count = _RE_MAC_TRACK_COUNT.search(block)
    if count:
        return int(count.group(1)) >= 1
    return bool(_RE_MAC_SPACE_USED.search(block))


def parse_drutil_status(text: str) -> list:
    """'drutil status' text → [(device, model, media_present)]; a
    column header (or legacy 'Driver:') starts a block, unlabelled
    output is treated as a single block."""
    if not text:
        return []
    heads = [m.start() for m in _RE_MAC_HEAD.finditer(text)] or [0]
    heads.append(len(text))
    out = []
    for i in range(len(heads) - 1):
        block = text[heads[i]:heads[i + 1]]
        dev = _RE_MAC_DEV.search(block)
        if dev:
            out.append((dev.group(1), _mac_model(block),
                        _mac_media_present(block)))
    return out


def _mac_detect_drives() -> list:
    out = []
    for dev, model, _present in parse_drutil_status(
            _mac_tool(["drutil", "status"])):
        out.append((dev, model or os.path.basename(dev)))
    return out


def _safe_listdir(path: str) -> list:
    try:
        return os.listdir(path)
    except OSError:
        return []


def _has_aiff(path: str) -> bool:
    return any(f.lower().endswith(_MAC_AIFF_EXT)
               for f in _safe_listdir(path))


def _mac_mount_dirs(device: str) -> list:
    """Volumes mounted from this disk (diskutil maps the block
    device to its partitions, each partition to a mount point).
    An empty list is normal for an Audio CD (CD-DA has no real
    partition table diskutil exposes)."""
    listing = _mac_tool(["diskutil", "list", device], timeout=10)
    dirs: list = []
    for part in re.findall(r"\b(disk\d+s\d+\w*)\b", listing):
        info = _mac_tool(["diskutil", "info", part], timeout=10)
        for m in re.finditer(r"(?im)^ *Mount Point: *(.+)$", info):
            point = m.group(1).strip()
            if point.startswith("/Volumes/") and point not in dirs:
                dirs.append(point)
    return dirs


def _mac_aiff_root(device: str) -> str:
    """Directory holding the Audio CD's per-track AIFF files, or ''
    (nothing readable mounted).  When exactly one Audio CD volume
    is mounted under /Volumes (the common single-drive case), it is
    returned immediately without spawning ``diskutil`` subprocesses;
    multi-drive mounts disambiguate via ``_mac_mount_dirs``."""
    vols: list[str] = []
    for name in sorted(_safe_listdir(_VOLUMES)):
        path = os.path.join(_VOLUMES, name)
        if os.path.isdir(path) and _has_aiff(path):
            vols.append(path)
    if len(vols) == 1:
        return vols[0]
    for point in _mac_mount_dirs(device):
        if os.path.isdir(point) and _has_aiff(point):
            return point
    return vols[0] if vols else ""


def _mac_probe(device: str) -> bool:
    """Media present?  Mounted AIFF files are the decisive Audio-CD
    signal; otherwise the drutil status fields answer.  Unknown
    states answer False (no disc) — refresh_local tolerates that."""
    if _mac_aiff_root(device):
        return True
    entries = parse_drutil_status(_mac_tool(["drutil", "status"]))
    for dev, _model, present in entries:
        if dev == device:
            return present
    if len(entries) == 1:      # naming may differ (rdiskN vs diskN)
        return entries[0][2]
    return False


def parse_drutil_toc(text: str) -> dict:
    """'drutil toc' text → the cyanrip-shaped dict refresh_local
    consumes, or {} for no disc.  Measured table (identical in the
    10.x and 26.x captures):

        First track: 1 / Last track: N / Lead-out:  MM:SS:FF
        Session  1, Track  n:  MM:SS:FF  2ch audio, ...

    Those MSF values already include the 150-frame lead-in (track 1
    starts at 00:02:00), i.e. they are exactly the LBA+150 unit
    mb_discid expects — NO +150 here (unlike cyanrip LSN)."""
    found = _RE_MAC_TOC_TRACK.findall(text)
    out = _RE_MAC_LEADOUT.search(text)
    if not found or not out:
        return {}

    def frames(mm, ss, ff) -> int:
        return (int(mm) * 60 + int(ss)) * 75 + int(ff)

    leadout = frames(*out.groups())
    starts = [frames(a, b, c) for _num, a, b, c in found]
    tracks = []
    for i, (num, _a, _b, _c) in enumerate(found):
        end = starts[i + 1] if i + 1 < len(starts) else leadout
        length = max(0, end - starts[i])
        samples = length * 588                    # frames→samples
        tracks.append({"number": int(num), "samples": samples,
                       "length": samples / float(CD_RATE),
                       "frames": length,
                       "start_lsn": starts[i] - 150})
    first = _RE_MAC_FIRST_TRACK.search(text)
    last = _RE_MAC_LAST_TRACK.search(text)
    nums = [int(t["number"]) for t in tracks]
    info = {"discid": "", "cddb": "", "model": "", "total": 0.0,
            "tracks": tracks, "ntracks": len(tracks),
            "leadout": leadout, "offs": starts}
    info["total"] = max(0.0, (leadout - starts[0]) / 75.0)
    try:
        info["mbid"] = mb_discid(
            int(first.group(1)) if first else nums[0],
            int(last.group(1)) if last else nums[-1],
            leadout, starts)
        info["discid"] = info["mbid"]
    except ValueError:
        pass
    return info


def _mac_read_toc(device: str, timeout: int = 25) -> dict:
    text = _mac_tool(["drutil", "toc"], timeout=timeout)
    info = parse_drutil_toc(text)
    if not info:
        # empty tray / unmounted disc / missing drutil all land here
        raise CdError("no audio CD detected (drutil toc)")
    info["device"] = device
    return info


def _mac_tray(action: str) -> bool:
    """drutil tray close / eject — honest exit code (batch4 rule).
    drutil even has a first-class 'tray close', so the UI's
    close-tray recovery works on macOS too."""
    try:
        r = subprocess.run(["drutil", "tray", action],
                           capture_output=True, text=True, timeout=12)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _ext80_to_int(raw: bytes) -> int:
    """AIFF sample rate = 80-bit signed extended float; CD rates are
    plain integers — exact through mantissa × 2^(exp-bias)."""
    exp = ((raw[0] & 0x7F) << 8) | raw[1]
    mantissa = int.from_bytes(raw[2:10], "big")
    sign = -1.0 if raw[0] & 0x80 else 1.0
    return int(round(sign * float(mantissa)
                     * 2.0 ** (exp - 16383 - 63)))


def aiff_to_samples(data: bytes) -> np.ndarray:
    """AIFF / AIFC bytes → float64 stereo.  Only what an Audio-CD
    mount produces is accepted: uncompressed 2ch 16-bit SSND — that
    IS the Redbook bit pattern, so the conversion is a plain
    byte-order decode + scale (bit-perfect).  The COMM codec tag
    picks the byte order (Phase 3B-4, measured on a real cddafs
    mount): no tag (plain AIFF), 'NONE' and 'twos' are big-endian;
    'sowt' is uncompressed LITTLE-endian.  Malformed input, truly
    compressed AIFC codecs (ima4 / alaw / ulaw / …) or wrong
    geometry raise CdError, matching the Linux contract.
    (Public: the unit tests feed hand-built AIFF through it.)"""
    if len(data) < 12 or data[:4] != b"FORM":
        raise CdError("not an AIFF file")
    form = data[8:12]
    if form not in (b"AIFF", b"AIFC"):
        raise CdError("AIFF: missing FORM/AIFF header")
    chans = bits = rate = 0
    ssnd = b""
    pcm_type = ">i2"
    pos, end = 12, len(data)
    while pos + 8 <= end:
        ident = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "big")
        body = data[pos + 8:pos + 8 + size]
        if ident == b"COMM":
            if len(body) < 18:
                raise CdError("AIFF COMM chunk truncated")
            chans = int.from_bytes(body[0:2], "big")
            bits = int.from_bytes(body[6:8], "big")
            rate = _ext80_to_int(body[8:18])
            if form == b"AIFC" and len(body) >= 22:
                codec = body[18:22]
                if codec == b"sowt":
                    pcm_type = "<i2"     # uncompressed LE (cddafs)
                elif codec not in (b"NONE", b"twos"):
                    raise CdError(f"AIFF codec {codec!r} unsupported")
        elif ident == b"SSND":
            if len(body) < 8:
                raise CdError("AIFF SSND chunk truncated")
            offset = int.from_bytes(body[0:4], "big")
            block = int.from_bytes(body[4:8], "big")
            stop = 8 + offset + (block or len(body) - 8 - offset)
            ssnd = body[8 + offset:min(stop, len(body))]
        pos += 8 + size + (size & 1)          # chunks pad to even
    if chans != CD_CH or bits != 16 or rate != CD_RATE:
        raise CdError(f"audio CD needs 2ch/16bit/44.1k AIFF, got "
                      f"{chans}ch/{bits}bit/{rate}Hz")
    if len(ssnd) < 4:
        raise CdError("AIFF has no audio samples")
    pcm = np.frombuffer(ssnd[:(len(ssnd) // 2) * 2], dtype=pcm_type)
    return pcm.astype(np.float64).reshape(-1, CD_CH) / 32768.0


_MAC_NAME_NUM = re.compile(r"\d+")


def _mac_aiff_path(root: str, track: int) -> str:
    """Track n on the mounted disc.  Mount layouts name their files
    differently across macOS versions ('Track 01.aif', 'Audio 1.aif'
    …), so the first digit run in the name defines track order
    (measured variants), names break ties."""
    items = []
    for name in _safe_listdir(root):
        if not name.lower().endswith(_MAC_AIFF_EXT):
            continue
        path = os.path.join(root, name)
        if not os.path.isfile(path):
            continue
        digits = _MAC_NAME_NUM.search(name)
        rank = int(digits.group()) if digits else _MAC_MAX_DIGITS
        items.append((rank, name, path))
    if not items:
        raise CdError(f"no AIFF tracks mounted under {root}")
    items.sort(key=lambda item: (item[0], item[1]))
    if not 1 <= track <= len(items):
        raise CdError(f"track number out of range: {track}")
    return items[track - 1][2]


def _mac_read_samples(device: str, track: int) -> np.ndarray:
    """One track of the mounted Audio CD, bit-perfect.  This is the
    very path --cd-server streams from on a Mac (CDManager.samples →
    read_samples → here), so the HTTP contract is unchanged."""
    root = _mac_aiff_root(device)
    if not root:
        raise CdError("no audio CD mounted")
    path = _mac_aiff_path(root, track)
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        raise CdError(f"AIFF read failed: {exc}") from exc
    return aiff_to_samples(data)


# ---------------------------------------------------------------------------
# WAV framing (server payload / remote client)
# ---------------------------------------------------------------------------

def wav_header(data_bytes: int) -> bytes:
    """The exact 44-byte RIFF/WAVE header (s16le, CD geometry)
    describing ``data_bytes`` of sample body — public because the
    progressive /api/cd/track serve must announce it BEFORE the
    first chunk, byte-identical to what ``samples_to_wav`` writes
    (phase 3B-5)."""
    hdr = b"RIFF" + (36 + data_bytes).to_bytes(4, "little") + b"WAVE"
    hdr += (b"fmt " + (16).to_bytes(4, "little")
            + (1).to_bytes(2, "little") + (CD_CH).to_bytes(2, "little")
            + (CD_RATE).to_bytes(4, "little")
            + (CD_RATE * CD_CH * 2).to_bytes(4, "little")
            + (CD_CH * 2).to_bytes(2, "little")
            + (16).to_bytes(2, "little"))
    hdr += b"data" + data_bytes.to_bytes(4, "little")
    return hdr


def samples_to_wav(data: np.ndarray) -> bytes:
    """float64 → 16-bit WAV bytes (what /api/cd/track/N.wav sends).
    batch4: a +1.0 sample (full scale, common after float passes)
    used to wrap around *32768 into -32768 → loud negative-signal
    corruption; quantize with floats, then clamp to int16 range."""
    pcm = np.clip(data, -1.0, 32767.0 / 32768.0)
    pcm = np.rint(pcm * 32768.0).astype("<i2")
    return wav_header(pcm.nbytes) + pcm.tobytes()


def wav_to_samples(b: bytes) -> np.ndarray:
    """WAV bytes (16-bit PCM, as served) → float64 stereo."""
    if len(b) < 44 or b[:4] != b"RIFF" or b[8:12] != b"WAVE":
        raise CdError("not a RIFF/WAVE stream")
    i = b.find(b"data")
    if i < 0:
        raise CdError("no data chunk")
    size = int.from_bytes(b[i + 4:i + 8], "little")
    raw = b[i + 8:i + 8 + size]
    n = len(raw) // 2
    pcm = np.frombuffer(raw[:n * 2], dtype="<i2")
    return pcm.astype(np.float64).reshape(-1, CD_CH) / 32768.0


# ---------------------------------------------------------------------------
# paths
# ---------------------------------------------------------------------------

def local_path(device: str, discid: str, track: int) -> str:
    return f"cd:local:{device}/{discid}/t{int(track):02d}.wav"


def remote_path(base: str, discid: str, track: int) -> str:
    return (f"cd:{base.rstrip('/')}/{discid}"
            f"/t{int(track):02d}.wav")


_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]+")


def safe_disc_token(discid: str) -> str:
    """batch4: a REMOTE server's discid string is data, not a path
    fragment — strip everything else so cache files and cd:-pseudo-
    paths can never traverse out of their directory ("../evil",
    "a/b", unicode… all collapse to a single safe token)."""
    t = _SAFE_ID.sub("_", str(discid or ""))[:64].strip("._")
    return t or "disc"


def parse_cd_path(path: str):
    """(kind, target, discid, track) for cd: pseudo-paths."""
    if not path.startswith("cd:"):
        return None
    rest = path[3:]
    if rest.startswith(("http://", "https://")):
        m = re.match(
            r"(https?://[^/]+(?:/\d+)?.*?)/([^/]+)/t(\d+)\.wav$", rest)
        if not m:
            return None
        return ("remote", m.group(1), m.group(2), int(m.group(3)))
    m = re.match(r"local:(.*?)/([^/]+)/t(\d+)\.wav$", rest)
    if not m:
        return None
    return ("local", m.group(1), m.group(2), int(m.group(3)))


def disc_token(discid: str) -> int:
    """Stable negative pseudo-id (never collides with DB ids)."""
    return -1 - (zlib.crc32((discid or "x").encode()) % 10_000_000)


# ---------------------------------------------------------------------------
# metadata: MusicBrainz → CDDB fallback → Cover Art Archive
# ---------------------------------------------------------------------------

_MB = "https://musicbrainz.org/ws/2"
_CAA = "https://coverartarchive.org"
_CDDB = ("http://gnudb.gnudb.org/~cddb/cddb.cgi")
_throttle_lock = threading.Lock()
_last_req = 0.0


def _http_get(url: str, params: dict | None = None,
              headers: dict | None = None) -> requests.Response:
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    resp = None
    for attempt in range(4):
        try:
            resp = requests.get(url, params=params, headers=hdrs,
                                timeout=12)
        except requests.RequestException as exc:
            if attempt < 3:
                time.sleep(1.0 * (2 ** attempt))
                continue
            raise CdError("network error") from exc
        if resp.status_code in (429, 500, 502, 503) and attempt < 3:
            wait = 1.5 * (2 ** attempt)
            try:
                wait = max(wait,
                           float(resp.headers.get("Retry-After", 0)))
            except (TypeError, ValueError):
                pass
            time.sleep(min(wait, 30.0))
            continue
        break
    assert resp is not None
    if resp.status_code != 200:
        raise CdError(f"HTTP {resp.status_code}")
    return resp


def _throttle() -> None:
    """MusicBrainz courtesy limit: 1 request/second."""
    global _last_req
    with _throttle_lock:
        wait = 1.05 - (time.monotonic() - _last_req)
        if wait > 0:
            time.sleep(wait)
        _last_req = time.monotonic()


def parse_mb_disc(js: dict, discid: str = "") -> list:
    """musicbrainz ``/discid/<id>?inc=artists+recordings`` JSON →
    release candidates, EACH carrying this disc's track titles +
    performers (one lookup gets album, artists and recordings —
    round 52 spec; the media whose ``discs`` list contains our discid
    is picked, else the first media)."""
    out = []
    for r in js.get("releases", []):
        artist = _credits_str(r.get("artist-credit", []))
        media = r.get("media") or []
        pick = None
        for m in media:
            ids = [d.get("id", "") for d in (m.get("discs") or [])]
            if discid and discid in ids:
                pick = m
                break
        if pick is None and media:
            pick = media[0]
        tracks = []
        if pick:
            tlist = pick.get("tracklist") or pick.get("tracks") or []
            for t in tlist:
                rec = t.get("recording") or {}
                perf = _credits_str(
                    t.get("artist-credit")) or artist
                title = rec.get("title") or t.get("title", "")
                if title or perf:
                    tracks.append({"title": title,
                                   "performer": perf})
        out.append({"mbid": r.get("id", ""),
                    "album": r.get("title", ""),
                    "artist": artist,
                    "year": str(r.get("date", ""))[:4],
                    "tracks": tracks})
    return out


def _credits_str(credit) -> str:
    """artist-credit → names; search-result docs may use bare
    strings instead of the dict shape (measured on release search)."""
    if not credit:
        return ""
    parts = []
    for c in credit:
        if isinstance(c, str):
            parts.append(c)
        else:
            parts.append((c.get("artist") or {}).get("name", ""))
    return ", ".join([p for p in parts if p])


def parse_mb_search(js: dict) -> list:
    """``/release/?query=…`` search JSON → dialog rows
    {mbid, album, artist, year, tracks}."""
    out = []
    for r in js.get("releases", []):
        ntracks = 0
        for m in r.get("media", []) or []:
            try:
                ntracks += int(m.get("track-count") or 0)
            except (TypeError, ValueError):
                continue
        if not ntracks:
            try:
                ntracks = int(r.get("track-count")
                              or r.get("media-count") or 0)
            except (TypeError, ValueError):
                ntracks = 0
        out.append({"mbid": r.get("id", ""),
                    "album": r.get("title", ""),
                    "artist": _credits_str(r.get("artist-credit")),
                    "year": str(r.get("date") or r.get("year")
                                or "")[:4],
                    "tracks": ntracks})
    return out


def search_releases(album: str, artist: str,
                    limit: int = 25) -> list:
    """MusicBrainz release search for the manual Search Metadata
    dialog (worker thread — network I/O, throttled)."""
    parts = []
    if album:
        parts.append(f'release:"{album.replace(chr(34), " ")}"')
    if artist:
        parts.append(f'artist:"{artist.replace(chr(34), " ")}"')
    if not parts:
        return []
    _throttle()
    js = _http_get(
        f"{_MB}/release/",
        {"fmt": "json", "query": " AND ".join(parts),
         "limit": str(int(limit))}).json()
    return parse_mb_search(js)


def release_meta(mbid: str) -> dict:
    """Full release lookup (recordings + artist credits) for the
    chosen search candidate."""
    _throttle()
    js = _http_get(f"{_MB}/release/{mbid}",
                   {"fmt": "json",
                    "inc": "recordings+artist-credits"}).json()
    meta = parse_mb_release(js)
    if meta.get("album"):
        meta["source"] = "search"
        meta["mbid"] = mbid
    return meta


def parse_mb_release(js: dict) -> dict:
    """release lookup (inc=recordings+artist-credits) → album meta."""
    title = js.get("title", "")
    artist = _credits_str(js.get("artist-credit", []))
    tracks = []
    for medium in js.get("media", []):
        # measured (round 52): /release/<mbid>?inc=recordings puts
        # the entries under media[].tracks, while /discid/ replies
        # use media[].positions[].tracklist — accept both
        for t in medium.get("tracks",
                           medium.get("tracklist", [])) or []:
            rec = t.get("recording", {}) or {}
            credits = t.get("artist-credit") or js.get(
                "artist-credit", [])
            performer = _credits_str(credits) or artist
            tracks.append({"title": rec.get("title",
                                            t.get("title", "")),
                           "performer": performer})
    return {"album": title, "artist": artist, "tracks": tracks}


def parse_cddb(text: str) -> dict:
    """CDDB (gnudb protocol 1) response → {album,artist,tracks[]}
    — covers discs MusicBrainz has never heard of (measured)."""
    # gnudb puts server chatter in leading # comment lines (measured
    # response had exactly two); the protocol body itself starts at
    # the "210" status line — skip comments, be lenient about their
    # count (some servers add more, some none).
    lines = [ln.rstrip("\r") for ln in text.splitlines()
             if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines or not lines[0].startswith("210"):
        return {}
    kv: dict[str, str] = {}
    for line in lines[1:]:
        if "=" not in line:
            break
        k, v = line.split("=", 1)
        kv[k.strip()] = v.strip()
    artist, _sep, album = kv.get("DTITLE", "").partition(" / ")
    out = {"album": album.strip() or kv.get("DTITLE", ""),
           "artist": artist.strip(),
           "tracks": []}
    for i in range(64):
        v = kv.get(f"TTITLE{i}")
        if v is None:
            break
        out["tracks"].append({"title": v.replace("_", " "),
                              "performer": artist.strip()})
    if not out["tracks"]:
        for t in kv.get("TRACKTITLES", "").split():
            title = t.replace("_", " ")
            m = re.match(r"^\d+\.(.*)$", title)
            out["tracks"].append(
                {"title": m.group(1) if m else title,
                 "performer": artist.strip()})
    if not out["album"]:
        # "query" 210 list line: "<cddbid> <mcn> <Artist / Album>
        # <year> …" — names are enough for the header card; the
        # per-track titles stay on the measured TOC / fallback
        for line in lines[1:]:
            m = re.match(r"^[0-9a-fA-F]{8} \d+ (.+)$", line)
            if m:
                head = re.split(r" \d{4} ", m.group(1))[0]
                a, _s, al = head.partition(" / ")
                if al:
                    out["artist"] = a.strip()
                    out["album"] = al.strip()
                break
    return out


def load_meta_cache(discid: str) -> dict | None:
    """Per-discid metadata cache (round 52: reloading the SAME disc
    must cost zero network — file cache keyed by DiscID)."""
    tok = safe_disc_token(discid)
    if not tok:
        return None
    meta_f = os.path.join(_cache_dir(), tok, "meta.json")
    try:
        with open(meta_f, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def save_meta_cache(discid: str, meta: dict) -> None:
    tok = safe_disc_token(discid)
    if not tok or not meta:
        return
    cdir = os.path.join(_cache_dir(), tok)
    try:
        os.makedirs(cdir, exist_ok=True)
        tmp = os.path.join(
            cdir, f"meta.{os.getpid()}.{threading.get_ident()}.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)
        os.replace(tmp, os.path.join(cdir, "meta.json"))
    except OSError:
        pass


def apply_meta_to_disc(disc: dict, meta: dict) -> dict:
    disc["album"] = meta.get("album") or disc.get("album", "")
    disc["artist"] = meta.get("artist") or disc.get("artist", "")
    disc["meta_source"] = meta.get("source", "")
    titles = meta.get("tracks") or []
    for i, t in enumerate(disc.get("tracks", [])):
        if i < len(titles):
            t["title"] = titles[i].get("title", "") or \
                t.get("title", "")
            t["performer"] = titles[i].get("performer", "") or \
                t.get("performer", "")
    return disc


def ensure_fallbacks(disc: dict) -> dict:
    """Spec fallbacks: never show empty names — ``Audio CD`` /
    ``Track 01`` cover the unmatched/offline cases."""
    if not disc.get("album"):
        disc["album"] = "Audio CD"
    for t in disc.get("tracks", []):
        if not t.get("title"):
            t["title"] = f"Track {int(t.get('number', 0)):02d}"
    return disc


def fetch_cover(discid: str, release_mbid: str = "") -> str:
    """Cover Art Archive download, cached per discid.  Round 52:
    ``/release/<mbid>/front-500`` first (redirect-following — the
    release we actually matched), the discid collection as fallback."""
    tok = safe_disc_token(discid)
    if not tok:
        return ""
    cover_f = os.path.join(_cache_dir(), tok, "cover.jpg")
    if os.path.exists(cover_f):
        return cover_f

    def store(data: bytes) -> bool:
        if len(data) <= 512:
            return False
        tmp = f"{cover_f}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            os.makedirs(os.path.dirname(cover_f), exist_ok=True)
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, cover_f)
            return True
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            return False

    if release_mbid:
        try:
            resp = _http_get(f"{_CAA}/release/{release_mbid}"
                             "/front-500")
            if store(resp.content):
                return cover_f
        except (CdError, OSError):
            pass
    try:
        js = _http_get(f"{_CAA}/discid/{discid}",
                       headers={"Accept": "application/json"}
                       ).json()
        for img in js.get("images", []):
            url = img.get("image", "")
            if not url:
                continue
            try:
                if store(_http_get(url).content):
                    break
            except (CdError, OSError):
                continue
    except (CdError, OSError, ValueError):
        pass
    return cover_f if os.path.exists(cover_f) else ""


def apply_metadata(disc: dict) -> dict:
    """Fill disc album/artist/track titles + cover_path in place.
    Order (round 52): DiscID-keyed local cache → single
    ``/discid/<id>?inc=artists+recordings`` MusicBrainz call (album,
    artists and per-track titles in ONE request, proper UA) → CDDB
    (gnudb) fallback for discs MB does not know → CAA cover.  Every
    failure keeps CD-Text (already merged) or the Audio CD / Track NN
    fallback (spec)."""
    discid = disc.get("discid") or ""
    if not discid:
        return ensure_fallbacks(disc)
    meta = load_meta_cache(discid)
    release_mbid = str((meta or {}).get("mbid", ""))
    if meta is None:
        meta = {}
        try:
            _throttle()
            js = _http_get(f"{_MB}/discid/{discid}",
                           {"fmt": "json",
                            "inc": "artists+recordings"}).json()
            cands = parse_mb_disc(js, discid)
            for c in cands:
                if c.get("tracks"):
                    meta = {"album": c["album"],
                            "artist": c["artist"],
                            "tracks": c["tracks"],
                            "mbid": c["mbid"],
                            "source": "musicbrainz"}
                    break
            if not meta and cands:
                meta = {"album": cands[0]["album"],
                        "artist": cands[0]["artist"],
                        "mbid": cands[0]["mbid"],
                        "source": "musicbrainz"}
            release_mbid = str(meta.get("mbid", ""))
        except (CdError, ValueError):
            meta = {}
        if not meta.get("tracks") and disc.get("cddb"):
            try:
                txt = _http_get(
                    _CDDB,
                    {"cmd": f"query cdtext proto=1 discid="
                            f"{disc['cddb']} "
                            f"mcn={disc.get('mcn', '')}"}
                ).text
                got = parse_cddb(txt)
                if got.get("tracks") or got.get("album"):
                    meta = got
                    meta["source"] = "cddb"
            except CdError:
                pass
        if meta:
            save_meta_cache(discid, meta)
    if meta:
        apply_meta_to_disc(disc, meta)
    ensure_fallbacks(disc)
    cover = fetch_cover(discid, release_mbid)
    if cover:
        disc["cover_path"] = cover
    return disc


# ---------------------------------------------------------------------------
# manager: one place for local + remote discs (Player reads bytes only)
# ---------------------------------------------------------------------------

def _served_key(disc_id, track_no) -> str:
    """One served-RAM cache key per DiscID + track number."""
    return f"{disc_id}#{int(track_no):02d}"


class CDManager:
    """Holds the local disc + registered remote discs and answers the
    Player's cd: pseudo-paths.  Called from Player worker threads for
    samples(); UI state lives in MainWindow/CDPage."""

    def __init__(self, settings) -> None:
        self.settings = settings
        self.disc: dict | None = None      # normalized current disc
        self._remote: dict[str, dict] = {}  # base -> disc dict
        self.busy = False
        # optional hook → player.cached_array (MainWindow wires it):
        # the share server then serves RAM without cold re-reads,
        # and concurrent drive access stops competing with playback
        self.ram_lookup = None
        # phase3B-5: tracks the share server streamed OUT complete
        # to a client without interruption land here — the share's
        # own bounded RAM cache (FIFO). Kept separate from the
        # Player LRU on purpose (the server contract never touches
        # mlock/eviction), but merged into one lookup used by
        # samples() and the /api/cd/track endpoint.
        self._served: dict[str, np.ndarray] = {}
        self._served_lock = threading.Lock()

    # ----- local -----
    def refresh_local(self, device: str | None = None,
                      on_toc=None) -> dict | None:
        """Worker thread: TOC + metadata.  None = no disc (disc is
        cleared).  ``on_toc`` (round 52) is called with the TOC the
        moment it is parsed — BEFORE the network lookups — so the
        progressive reader for track 1 starts while metadata is
        still being fetched (a cold PLAY must not pay both)."""
        self.busy = True
        # phase3B-5: a refresh may swap the disc — drop the old
        # share-served RAM before anything reads the (new) medium
        self._forget_served()
        try:
            drives = detect_drives()
            if not drives:
                self.disc = None
                return None
            dev = device if device in [d for d, _ in drives] \
                else drives[0][0]
            if not quick_probe(dev):
                self.disc = None
                return None
            try:
                info = read_toc(dev)
            except CdError:
                # measured drive behaviour (PIONEER BDR-X13U): after
                # a failed media access the tray-close command resets
                # it back to a state where the TOC reads again
                close_tray(dev)
                time.sleep(1.2)
                info = read_toc(dev)
            info.setdefault("kind", "local")
            # round 52 order: CD-Text first (on-disc data needs no
            # network), then online lookups may refine it
            merge_cdtext(info, cdtext_read(dev))
            if on_toc is not None:
                try:
                    on_toc(info)
                except Exception:
                    pass
            info = apply_metadata(info)
            self.disc = info
            return info
        except CdError:
            self.disc = None
            return None
        finally:
            self.busy = False

    def eject_local(self) -> bool:
        if not self.disc:
            return False
        ok = eject_device(self.disc.get("device", ""))
        if ok:
            self.disc = None
            self._forget_served()
        return ok

    # ----- remote -----
    def set_remote(self, base: str) -> dict:
        """Worker thread: fetch + normalize a remote server's status;
        raises CdError when unreachable (UI shows and retries)."""
        from pure_player.core.cd_network import RemoteCDClient
        js = RemoteCDClient(base).get_status()
        if not js.get("ok"):
            raise CdError("server says not ready")
        d = js.get("disc") or {}
        d["kind"] = "remote"
        d["base"] = base
        d["device"] = js.get("device", "") or base
        # batch4: the discid reported by a remote server is foreign
        # data — it ends up in cache filenames and cd: pseudo-paths,
        # so it must be reduced to one safe token first.
        d["discid"] = safe_disc_token(d.get("discid", ""))
        if not d.get("album"):
            d["album"] = "Remote Audio CD"
        # batch4: cover_url is served INSIDE the disc object (the
        # old top-level read found nothing); a bare "/api/..." must
        # be resolved against the server base via the client.
        cover = d.get("cover_url") or js.get("cover_url") or ""
        if cover:
            cpath = os.path.join(
                _cache_dir(), (d.get("discid") or "remote") +
                ".jpg")
            if not os.path.exists(cpath):
                try:
                    if cover.startswith("/"):
                        data = RemoteCDClient(base).get_cover() \
                            or b""
                    else:
                        data = _http_get(cover).content
                    if len(data) > 512:
                        with open(cpath + ".tmp", "wb") as fh:
                            fh.write(data)
                        os.replace(cpath + ".tmp", cpath)
                except (CdError, OSError):
                    cpath = ""
            if cpath and os.path.exists(cpath):
                d["cover_path"] = cpath
        self._remote[base.rstrip("/")] = d
        return d

    def set_disc(self, disc: dict | None) -> None:
        # any disc swap (or clear) invalidates served old-disc audio
        self._forget_served()
        self.disc = disc

    def clear_remote(self, base: str) -> None:
        """Drop one cached remote disc (batch5: after ejecting a
        self-loop share through the local device, its stale http
        entry must not resurface on the next page switch)."""
        self._remote.pop(base.rstrip("/"), None)

    def disc_for(self, base: str | None) -> dict | None:
        if not base:
            return self.disc
        return self._remote.get(base.rstrip("/"))

    # ----- served RAM (phase3B-5) -----
    # One merged lookup over the Player RAM LRU (``ram_lookup``) and
    # the share server's own bounded FIFO: the /api/cd/track endpoint
    # and samples() must find the same bytes without a cold re-read.
    _SERVE_LIMIT = 6

    def _served_map(self) -> dict:
        """The served cache dict, created on demand — objects built
        without ``__init__`` (test fixtures) never crash on it."""
        served = getattr(self, "_served", None)
        if not isinstance(served, dict):
            served = {}
            self._served = served
        return served

    def _serve_lock(self) -> threading.Lock:
        lock = getattr(self, "_served_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._served_lock = lock
        return lock

    def _forget_served(self) -> None:
        """Disc change / refresh / eject drops the old disc's served
        tracks (defensive: fixtures may carry no _served at all)."""
        served = getattr(self, "_served", None)
        if served:
            served.clear()

    def ram_cache(self, disc_id, track_no, path: str = ""):
        """float64 array for (disc_id, track_no) from the served FIFO
        or the Player LRU (``ram_lookup``), else None.  ``path`` is
        the exact cd: pseudo-path when the caller already parsed one;
        otherwise it is rebuilt from the CURRENT local disc — a
        different DiscID never answers an LRU hit."""
        served = getattr(self, "_served", None)
        if served:
            hit = served.get(_served_key(disc_id, track_no))
            if hit is not None:
                return hit
        lookup = getattr(self, "ram_lookup", None)
        if lookup is None:
            return None
        if not path:
            cur = getattr(self, "disc", None) or {}
            if str(cur.get("discid") or "") != str(disc_id):
                return None
            path = local_path(cur.get("device") or "/dev/sr0",
                              disc_id, track_no)
        try:
            return lookup(path)
        except Exception:
            return None

    def ram_store(self, disc_id, track_no, samples) -> None:
        """Keep one fully streamed track for the share (bounded
        FIFO: beyond _SERVE_LIMIT the oldest entry goes)."""
        if samples is None:
            return
        with self._serve_lock():
            served = self._served_map()
            served[_served_key(disc_id, track_no)] = samples
            while len(served) > self._SERVE_LIMIT:
                served.pop(next(iter(served)))

    def track_data_bytes(self, track_no):
        """Exact 16-bit stereo PCM body length of one TOC track of
        the current local disc (what the WAV data chunk must hold):
        samples*4, or frames*588*4.  None when the TOC carries no
        exact length for that track."""
        disc = getattr(self, "disc", None) or {}
        try:
            want = int(track_no)
        except (TypeError, ValueError):
            return None
        for t in disc.get("tracks", []):
            try:
                if int(t.get("number", 0)) != want:
                    continue
                samples = t.get("samples")
                if samples is not None:
                    return int(samples) * 4
                frames = t.get("frames")
                if frames is not None:
                    return int(frames) * 588 * 4
            except (TypeError, ValueError):
                continue
        return None

    def _read_options(self) -> tuple:
        """cd_read_speed / cd_verify honoured everywhere a reader is
        built (samples() and track_reader(); settings-tolerant)."""
        speed, verify = 0, False
        try:
            speed = int(self.settings.get("cd_read_speed", 0) or 0)
            verify = bool(self.settings.get("cd_verify", False))
        except (AttributeError, TypeError, ValueError):
            pass
        return speed, verify

    def track_reader(self, track_no, on_done=None,
                     start_frame: int = 0,
                     end_frame: int | None = None) -> CddaReader:
        """Progressive CddaReader for one track of the CURRENT local
        disc with the read settings applied — playback pre-roll and
        the share server's streaming endpoint both start here."""
        disc = getattr(self, "disc", None)
        if not disc:
            raise CdError("no local disc loaded")
        speed, verify = self._read_options()
        kw = {}
        if start_frame or end_frame is not None:
            kw["start_frame"] = int(start_frame or 0)
            kw["end_frame"] = end_frame
        return CddaReader(str(disc.get("device") or ""), int(track_no),
                          speed=speed, verify=verify,
                          on_done=on_done, **kw)

    # ----- Player-facing -----
    def samples(self, path: str) -> np.ndarray:
        got = parse_cd_path(path)
        if got is None:
            raise CdError("bad cd path")
        kind, target, discid, track = got
        if kind == "local":
            # phase3B-5: player LRU and served FIFO through ONE lookup
            hit = self.ram_cache(discid, track, path=path)
            if hit is not None:
                return hit
            speed, verify = self._read_options()
            return read_samples(target, track, speed=speed,
                                verify=verify)
        from pure_player.core.cd_network import RemoteCDClient
        raw = RemoteCDClient(target).get_wav(track)
        return wav_to_samples(raw)

    def size_bytes(self, path: str) -> int:
        got = parse_cd_path(path)
        if got is None:
            return 0
        _, target, discid, track = got
        disc = (self.disc if discid == (self.disc or {}).get(
            "discid") else self._remote.get(target.rstrip("/")))
        if not disc:
            return 0
        for t in disc.get("tracks", []):
            if t.get("number") == track:
                return int(float(t.get("length", 0))
                           * CD_BYTES_PER_SEC)
        return 0

    def cover_path_for(self, path: str) -> str:
        got = parse_cd_path(path)
        if got is None:
            return ""
        disc = self.disc_for(got[1] if got[0] == "remote" else "")
        if disc:
            return disc.get("cover_path", "")
        return ""

    # ----- manual metadata search (round 52 Search Metadata…) -----
    def search_releases(self, album: str, artist: str) -> list:
        """Worker-thread MusicBrainz release search (the dialog
        shows {album, artist, year, tracks} candidates)."""
        return search_releases(album, artist)

    def apply_release(self, disc: dict | None, mbid: str) -> dict:
        """Fetch one chosen release candidate and apply it to a
        loaded disc: titles/performers per track, cover, and the
        DiscID-keyed cache (later loads need no network again)."""
        if not disc:
            raise CdError("no disc loaded")
        meta = release_meta(mbid)
        if not meta.get("album"):
            raise CdError("release lookup returned nothing")
        apply_meta_to_disc(disc, meta)
        ensure_fallbacks(disc)
        discid = disc.get("discid") or ""
        save_meta_cache(discid, meta)
        cover = fetch_cover(discid, mbid)
        if cover:
            disc["cover_path"] = cover
        disc["meta_source"] = "search"
        if disc is self.disc:
            return disc
        base = disc.get("base")
        if base:
            self._remote[str(base).rstrip("/")] = disc
        return disc


def build_ref(disc: dict, track: dict,
              base: str = "") -> object:
    """TrackRef for one CD track (RAM pipeline works on the .wav
    pseudo-path; in_text shows CDDA 16bit/44.1kHz Stereo)."""
    from pure_player.core.models import FormatInfo, TrackRef
    discid = disc.get("discid", "")
    aid = disc_token(discid)
    n = int(track.get("number", 0))
    path = (remote_path(base, discid, n) if base
            else local_path(disc.get("device", "/dev/sr0"),
                            discid, n))
    return TrackRef(
        track_id=aid * 100 + n, album_id=aid,
        number=n,
        title=track.get("title") or f"Track {n:02d}",
        performer=track.get("performer") or disc.get(
            "artist", ""),
        album=disc.get("album") or "Audio CD",
        file_path=path, duration=float(track.get("length", 0)),
        fmt=FormatInfo(kind="cdda", rate=CD_RATE, bits=16,
                       channels=CD_CH))
