"""External file / folder drag-and-drop (round 54).

Accepted: .wav / .flac / .mp3 / .dsf / .dff / .cue and directories
(recursive).  The measured dedup rule from the library scan applies
(AGENTS.md §3): where a .cue is present it is the authority — the
audio files it references are never re-added as standalone items.

Every dropped item is matched against the library DB by normalized
real path (``LibraryDB.match_registered``).  Registered items become
canonical DB refs (normal colors); unregistered ones become
TEMPORARY playable TrackRefs: negative id tokens (well clear of the
positive DB ids and of the -crc32*100 CD ids, which stay under
~4e11 in magnitude), ``is_unregistered=True``, metadata from file
tags / the .cue itself / folder names.

``copy_units`` implements the Add-to-Library file move: files
outside the configured music folder are copied to
``<music_root>/<Artist>/<Album>/`` — for a CUE unit the .cue, the
referenced audio and the cover images travel together (the copied
cue is re-pointed when a name had to be made unique).  The caller
then runs the normal library scan and ``relink_queue`` swaps the
queue items 1:1 to the canonical refs (same length, playback never
breaks — the round-52 swap mechanism).
"""
from __future__ import annotations

import dataclasses
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field

from pure_player.core import cue_parser, library_db, tagging
from pure_player.core.models import TrackRef

SUPPORTED_EXTS = (".wav", ".flac", ".mp3", ".m4a", ".dsf", ".dff", ".cue")

_NUM_RE = re.compile(r"^\d+[.\s_-]+")
_BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def is_supported(path: str) -> bool:
    return (path or "").lower().endswith(SUPPORTED_EXTS)


def _norm(p: str) -> str:
    return os.path.realpath(os.path.normpath(p or ""))


def inside(path: str, root: str) -> bool:
    """True when ``path`` lives under ``root`` (normalized)."""
    if not root:
        return False
    try:
        p, r = _norm(path), _norm(root)
    except OSError:
        return False
    return p == r or p.startswith(r + os.sep)


class IdPool:
    """Negative id tokens for temporary items (see module docstring).
    The album token also groups one dropped unit across the queue,
    so registration / relink can find its members."""
    BASE = -(10 ** 15)

    def __init__(self) -> None:
        self._n = 0

    def _next(self) -> int:
        self._n += 1
        return self.BASE - self._n

    def album(self) -> int:
        return self._next()

    def track(self) -> int:
        return self._next()


@dataclass
class DropUnit:
    """One dropped album-unit: a CUE (with its resolved audio files)
    or a plain set of audio files sharing one directory.

    ``resolved`` keeps the (CueFile, path) PAIRS: the CUE's written
    FILE names are what a copied .cue must be re-pointed at (the
    plain ``audio`` path list loses that pairing)."""
    kind: str                     # "cue" | "set"
    directory: str = ""
    cue_path: str = ""
    audio: list = field(default_factory=list)
    sheet: object = None          # cue_parser.CueSheet (cue kind only)
    resolved: list = field(default_factory=list)  # (CueFile, path)


def expand_paths(paths) -> list:
    """Expand dropped files/dirs into album units (deterministic
    order).  Unsupported extensions are dropped; a .cue consumes the
    audio files it references (dedup rule), and only leftovers form
    a plain set."""
    files: set = set()
    for p in paths or []:
        if not p:
            continue
        if os.path.isdir(p):
            for root, dirs, fs in os.walk(p):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for f in fs:
                    if (not f.startswith(".")
                            and f.lower().endswith(SUPPORTED_EXTS)):
                        files.add(os.path.abspath(
                            os.path.join(root, f)))
        elif (not os.path.basename(p).startswith(".")
              and is_supported(p)):
            files.add(os.path.abspath(p))
    by_dir: dict = {}
    for f in files:
        by_dir.setdefault(os.path.dirname(f), []).append(f)
    units: list = []
    for d in sorted(by_dir):
        try:
            listing = sorted(os.listdir(d))
        except OSError:
            listing = []
        mine = by_dir[d]
        cues = sorted(c for c in mine if c.lower().endswith(".cue"))
        audio = sorted(a for a in mine if not a.lower().endswith(
            ".cue"))
        used: set = set()
        for c in cues:
            u = _cue_unit(c, listing)
            if u is not None:
                units.append(u)
                used.update(u.audio)
        rest = [a for a in audio if a not in used]
        if rest:
            units.append(DropUnit(kind="set", directory=d,
                                  audio=rest))
    return units


def _cue_unit(cue_path: str, listing) -> object:
    sheet = cue_parser.parse_cue(cue_path)
    if not sheet.files or not any(f.tracks for f in sheet.files):
        return None
    d = os.path.dirname(cue_path)
    resolved = []
    for cf in sheet.files:
        p = cf.resolve(d)
        if p:
            resolved.append((cf, os.path.abspath(p)))
    if not resolved:
        # measured edge case (same rule as the library scan): CUE
        # FILE names do not match the disk.  The pairing fallback
        # compares the FILE DIRECTIVE count with the file count —
        # the old condition compared them with the TRACK count of the
        # first FILE, which mispaired multi-file CUEs (one FILE with
        # several INDEX windows) and refused valid ones.
        wavs = [os.path.join(d, e) for e in listing
                if e.lower().endswith(SUPPORTED_EXTS)
                and not e.lower().endswith(".cue")]
        if wavs and len(sheet.files) == len(wavs):
            resolved = [(cf, os.path.abspath(w))
                        for cf, w in zip(sheet.files, wavs,
                                         strict=False)]
        elif len(wavs) == 1:
            resolved = [(sheet.files[0], os.path.abspath(wavs[0]))]
    if not resolved:
        return None
    return DropUnit(kind="cue", directory=d,
                    cue_path=os.path.abspath(cue_path),
                    audio=[p for _, p in resolved], sheet=sheet,
                    resolved=resolved)


# ---------- temporary (unregistered) refs -------------------------

def temp_refs(units, pool: IdPool, out=None, tokens=None):
    """Build the temporary TrackRefs for unregistered units.
    ``tokens`` (when given) receives {album_token: unit} so the
    caller can later re-find the unit for registration."""
    if out is None:
        out = []
    for u in units:
        aid = pool.album()
        if tokens is not None:
            tokens[aid] = u
        if u.kind == "cue":
            out.extend(_cue_refs(u, pool, aid))
        else:
            out.extend(_set_refs(u, pool, aid))
    return out


def _cue_refs(u, pool: IdPool, aid: int) -> list:
    sheet = u.sheet
    d = u.directory
    artist = (sheet.performer
              or os.path.basename(os.path.dirname(d))
              or "Unknown Artist")
    album = (sheet.title
             or os.path.splitext(os.path.basename(u.cue_path))[0]
             or "Unknown Album")
    is_image = len(u.audio) == 1
    pairs = list(u.resolved) or list(zip(sheet.files, u.audio,
                                         strict=False))
    refs = []
    for cf, wav_path in pairs:
        fmt = library_db.fmt_from_probe(wav_path)
        rate = int(fmt.rate or 44100)
        total = library_db.sample_count(wav_path, fmt)
        trks = sorted(cf.tracks, key=lambda t: t.offset_frames())
        for i, t in enumerate(trks):
            start = t.offset_samples(t.index01, rate)
            if is_image and i + 1 < len(trks):
                nxt = trks[i + 1].offset_samples(
                    trks[i + 1].index01, rate)
                end = max(start, nxt)
            else:
                end = 0
            dur = max(0.0, (end - start) if end
                      else total - start) / max(rate, 1)
            # ONE FormatInfo per track: the image CUE's tracks share
            # one FILE but must not share one MUTABLE object (the old
            # code set fmt.duration per track on the same instance —
            # every earlier track displayed the LAST window's length).
            refs.append(TrackRef(
                track_id=pool.track(), album_id=aid,
                number=t.number,
                title=t.title or f"Track {t.number:02d}",
                performer=t.performer or artist, album=album,
                file_path=wav_path, start_sample=start,
                end_sample=end, duration=dur,
                fmt=dataclasses.replace(fmt, duration=dur),
                is_image=1 if is_image else 0,
                is_unregistered=True))
    return refs


def _set_refs(u, pool: IdPool, aid: int) -> list:
    d = u.directory or (os.path.dirname(u.audio[0])
                        if u.audio else "")
    parent = os.path.basename(os.path.dirname(d)) if d else ""
    refs = []
    for i, p in enumerate(u.audio, start=1):
        fmt = library_db.fmt_from_probe(p)
        rate = int(fmt.rate or 44100)
        total = library_db.sample_count(p, fmt)
        tags = tagging.read_tags(p)
        m = re.match(r"(\d+)[.\s_-]", os.path.basename(p))
        num = int(m.group(1)) if m else i
        base = os.path.splitext(os.path.basename(p))[0]
        title = tags.get("TIT2") or _NUM_RE.sub("", base) or base
        artist = (tags.get("TPE2") or tags.get("TPE1")
                  or parent or "Unknown Artist")
        performer = tags.get("TPE1") or artist
        album = (tags.get("TALB")
                 or (os.path.basename(d) if d else "")
                 or "Unknown Album")
        dur = total / max(rate, 1)
        fmt.duration = dur
        refs.append(TrackRef(
            track_id=pool.track(), album_id=aid, number=num,
            title=title, performer=performer, album=album,
            file_path=p, duration=dur, fmt=fmt,
            is_unregistered=True))
    return refs


def build_refs(db, units, pool):
    """Mixed canonical/temporary queue refs for the drop.
    Returns (refs, n_registered, units_by_token)."""
    refs, tokens = [], {}
    registered = 0
    for u in units:
        m = None
        if u.cue_path:
            m = db.match_registered(u.cue_path)
        if m is None and u.kind == "cue":
            alt = db.match_registered(u.audio[0]) if u.audio \
                else None
            # only an image-CUE album match is consistent with the
            # whole unit; a single-track match would not be
            if alt and len(alt) == sum(
                    len(cf.tracks) for cf in u.sheet.files):
                m = alt
        if m is not None:
            refs.extend(m)
            registered += len(m)
            continue
        if u.kind == "set":
            for p in u.audio:
                one = db.match_registered(p)
                if one is not None:
                    refs.extend(one)
                    registered += len(one)
                else:
                    temp_refs([DropUnit(kind="set",
                                        directory=u.directory,
                                        audio=[p])], pool,
                              refs, tokens)
        else:
            temp_refs([u], pool, refs, tokens)
    return refs, registered, tokens


# ---------- Add to Library (file move + rename-safe copy) ---------

def _safe(name: str, fallback: str) -> str:
    n = _BAD_CHARS.sub("_", str(name or "")).strip(" .\t")
    n = re.sub(r"\s+", " ", n)
    # respect the EXT4 component limit: 255 BYTES of UTF-8 (a long
    # Japanese album name is legal chars but blows the limit — the
    # copy would fail mid-way)
    if len(n.encode("utf-8")) > 250:
        while n and len(n.encode("utf-8")) > 250:
            n = n[:-4]
        n = n.rstrip(" .")
    return n or fallback


def unit_names(unit) -> tuple:
    """Destination <Artist>/<Album> names; empty tags fall back to
    the required Unknown Artist / Unknown Album (round-54 spec)."""
    if unit.kind == "cue" and unit.sheet is not None:
        s = unit.sheet
        artist = s.performer or "Unknown Artist"
        album = (s.title or os.path.splitext(
            os.path.basename(unit.cue_path))[0] or "Unknown Album")
    else:
        tags = tagging.read_tags(unit.audio[0]) if unit.audio \
            else {}
        artist = tags.get("TPE2") or tags.get("TPE1") \
            or "Unknown Artist"
        album = tags.get("TALB") or "Unknown Album"
    return _safe(artist, "Unknown Artist"), _safe(
        album, "Unknown Album")


def unit_files(unit) -> list:
    out = []
    if unit.cue_path:
        out.append(unit.cue_path)
    out.extend(unit.audio)
    out.extend(_cover_files(unit.directory))
    return out


def _cover_files(d: str) -> list:
    try:
        entries = sorted(os.listdir(d))
    except OSError:
        return []
    return [os.path.join(d, e) for e in entries
            if e.lower().endswith((".jpg", ".jpeg", ".png"))]


def _same(a: str, b: str) -> bool:
    """Identical files = the SAME inode (samefile) or byte-for-byte
    EQUAL CONTENT.  The old 64 KiB prefix comparison called two
    files that share a header (two WAVs of one concert!) "the same"
    and silently dropped the real copy."""
    try:
        if os.path.samefile(a, b):
            return True
        if os.stat(a).st_size != os.stat(b).st_size:
            return False
        with open(a, "rb") as f1, open(b, "rb") as f2:
            while True:
                c1 = f1.read(1 << 20)
                c2 = f2.read(1 << 20)
                if c1 != c2:
                    return False
                if not c1:
                    return True
    except OSError:
        return False


def _unique(dst: str) -> str:
    """Free copy target: the plain name when unused, otherwise a
    numbered suffix (same-content reuse is decided by the caller
    before this is reached)."""
    if not os.path.exists(dst):
        return dst
    root, ext = os.path.splitext(dst)
    n = 2
    while True:
        cand = f"{root} ({n}){ext}"
        if not os.path.exists(cand):
            return cand
        n += 1


def _copy_to(src: str, dst: str, created: list) -> None:
    """Atomic single-file copy: temp file INSIDE the destination
    directory + fsync + os.replace, so an interrupted copy never
    leaves a truncated file under the final name.  The new file is
    registered in ``created`` for the unit-level rollback."""
    _fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(dst) or ".", prefix=".pp-copy-",
        suffix=".tmp")
    try:
        with os.fdopen(_fd, "wb") as out, open(src, "rb") as f:
            shutil.copyfileobj(f, out)
            out.flush()
            os.fsync(out.fileno())
        shutil.copystat(src, tmp)
        os.replace(tmp, dst)
        created.append(dst)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _copy_file(src: str, dst_dir: str, created: list) -> str:
    """Copy one file into ``dst_dir``: reuse an existing file only
    when the CONTENT is identical, otherwise a unique atomic copy."""
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, os.path.basename(src))
    if os.path.exists(dst) and _same(src, dst):
        return dst
    dst = _unique(dst)
    _copy_to(src, dst, created)
    return dst


def _patch_cue(cue_dst: str, rename: dict) -> None:
    """Re-point FILE "name" directives after a suffix rename.  The
    map is keyed by the names AS WRITTEN in the CUE (the pairing
    source — a resolve() may have matched with different case, and
    plain basename→basename keys missed those), and lookup is
    case-insensitive to survive the measured case-mismatch files."""
    try:
        text = cue_parser.read_text(cue_dst)
    except OSError:
        return
    low = {str(k).lower(): v for k, v in rename.items()}

    def _rep(m):
        name = m.group(1)
        new = rename.get(name)
        if new is None:
            new = low.get(name.lower(), name)
        return f'FILE "{new}"'
    out = re.sub(r'(?i)FILE\s+"(.*?)"', _rep, text)
    if out != text:
        d = os.path.dirname(cue_dst) or "."
        fd = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=d, prefix=".cue-",
            suffix=".tmp", delete=False)
        try:
            with fd:
                fd.write(out)
                fd.flush()
                os.fsync(fd.fileno())
            os.replace(fd.name, cue_dst)
        except BaseException:
            try:
                os.unlink(fd.name)
            except OSError:
                pass
            raise


def copy_units(units, music_root: str) -> tuple:
    """Copy units that live OUTSIDE the music root into
    ``<root>/<Artist>/<Album>/`` (cue + audio + covers together).
    Units already inside are returned unchanged.  Returns
    (new_units, [(old_path, new_path), …]) for the caller to point
    its queue items at the copies before the scan."""
    if not (music_root or "").strip():
        raise ValueError("music_root is empty")
    out, mapped = [], []
    for u in units:
        files = unit_files(u)
        if files and all(inside(f, music_root) for f in files):
            out.append(u)
            continue
        artist, album = unit_names(u)
        dest = os.path.join(music_root or "", artist, album)
        os.makedirs(dest, exist_ok=True)
        created: list = []
        pairs = (list(u.resolved) if (u.kind == "cue" and u.resolved)
                 else [(None, p) for p in u.audio])
        try:
            new_audio, rename = [], {}
            for cf, src in pairs:
                dst = _copy_file(src, dest, created)
                new_audio.append(dst)
                mapped.append((src, dst))
                written = (cf.name if cf is not None
                           else os.path.basename(src))
                if written != os.path.basename(dst):
                    rename[written] = os.path.basename(dst)
            new_cue = ""
            if u.cue_path:
                if rename:
                    # an audio member was renamed → the .cue must be
                    # re-pointed. Reusing an existing same-named .cue
                    # (the old same-content shortcut) would PATCH
                    # ANOTHER album's cue in place — always create a
                    # fresh unique copy instead.
                    dst = _unique(os.path.join(
                        dest, os.path.basename(u.cue_path)))
                    _copy_to(u.cue_path, dst, created)
                else:
                    dst = _copy_file(u.cue_path, dest, created)
                new_cue = dst
                mapped.append((u.cue_path, dst))
                if rename:
                    _patch_cue(dst, rename)
            for c in _cover_files(u.directory):
                dst = _copy_file(c, dest, created)
                mapped.append((c, dst))
        except OSError:
            # rollback: never leave half a copied album behind
            for p in reversed(created):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            raise
        new_resolved = [(cf, p) for (cf, _s), p in zip(
            pairs, new_audio, strict=False)] if u.kind == "cue" \
            else []
        out.append(DropUnit(kind=u.kind, directory=dest,
                            cue_path=new_cue, audio=new_audio,
                            sheet=u.sheet, resolved=new_resolved))
    return out, mapped


def relink_queue(db, refs: list) -> list:
    """Swap unregistered queue items 1:1 to the canonical DB refs
    once the scan has indexed the imported files (paths already
    point at their final locations).

    1:1 rule (exact, not count-based): each temporary item is
    matched by the FULL identity triple — normalized file_path +
    start_sample + end_sample.  The old "same block length" shortcut
    replaced a run with ALL indexed rows of the album when a subset
    had been dropped/edited, shifting titles onto the wrong windows.
    Items with no exact twin stay temporary."""
    out = []
    for r in refs:
        if not getattr(r, "is_unregistered", False):
            out.append(r)
            continue
        hit = None
        block = db.match_registered(r.file_path) if r.file_path \
            else None
        if block:
            key = (_norm(r.file_path), int(r.start_sample or 0),
                   int(r.end_sample or 0))
            for br in block:
                if (_norm(br.file_path),
                        int(br.start_sample or 0),
                        int(br.end_sample or 0)) == key:
                    hit = br
                    break
            if hit is None and len(block) == 1 \
                    and not r.is_image \
                    and int(r.start_sample or 0) == 0:
                # standalone single-file album (no CUE windows)
                hit = block[0]
        out.append(hit if hit is not None else r)
    return out
