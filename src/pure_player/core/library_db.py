"""SQLite library: scan (dedup), search, playlists, recently-added.

Dedup rule (AGENTS.md §3): if a folder has a .cue, the CUE is the
authority and the WAVs it references are never registered as standalone
albums.  Incremental scans compare per-directory fingerprints.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import sqlite3
import time
from dataclasses import dataclass

from pure_player.core import cue_parser, riff_wav, tagging
from pure_player.core.models import FormatInfo, dsd_name, pcm_text, rate_text

SCHEMA_VERSION = 6  # v6: album_favorites table (Phase 3 お気に入り永続化)


def _path_flag_sql(alias: str = "a") -> str:
    """SELECT fragment: an album row is favorite when its single
    canonical disk-identity key exists in album_favorites.
    The same fragment is used by every album-list query, so every
    grid view renders the heart from real data (phase 3)."""
    return (
        "CASE WHEN EXISTS (SELECT 1 FROM album_favorites f "
        f"WHERE f.album_key = album_fav_key({alias}.dir, "
        f"{alias}.cue_path, COALESCE({alias}.fmt_group, ''))) "
        "THEN 1 ELSE 0 END AS favorite")


_FAV_FLAG = _path_flag_sql()


def _norm_posix(path: str | None) -> str:
    p = (path or "").strip()
    if not p:
        return ""
    p = os.path.expanduser(p).replace("\\", "/")
    p = posixpath.normpath(p)
    return "" if p == "." else p


def build_album_fav_key(dir_path: str | None,
                        cue_path: str | None,
                        music_root: str = "",
                        fmt_group: str = "") -> str:
    """Build one collision-free favorite key for an album row.

    - Uses cue_path when present (so multiple CUE sheets or a CUE plus
      standalone tracks in the same directory never share a key).
    - Otherwise uses dir_path (and appends '::<fmt_group>' when a folder
      holds multiple non-CUE format groups such as WAV + MP3).
    - When music_root is set and the path lives under it, stores the
      full relative path from music_root (preserving every parent
      folder such as CD/ vs HiRes/ while remaining portable if the
      music root moves).
    - Otherwise stores the full normalized path.
    """
    cue = _norm_posix(cue_path)
    fg = ""
    if cue:
        kind, target = "c", cue
    else:
        d = _norm_posix(dir_path)
        if not d:
            return ""
        kind, target = "d", d
        fg = (fmt_group or "").strip().casefold()
    suffix = f"::{fg}" if fg else ""
    root = _norm_posix(music_root).rstrip("/")
    if root:
        tc = target.casefold()
        rc = root.casefold()
        if tc == rc:
            return f"{kind}r:{suffix}"
        if tc.startswith(rc + "/"):
            rel = target[len(root) + 1:].casefold()
            return f"{kind}r:{rel}{suffix}"
    return f"{kind}f:{target.casefold()}{suffix}"


def normalize_rel_key(path: str | None) -> str:
    """Legacy v1.6.0 favorite-key normalizer (last two path components).
    Kept ONLY for migrating pre-v1.6.1 album_favorites rows."""
    p = (path or "").strip().replace("\\", "/")
    if not p:
        return ""
    parts = [s for s in posixpath.normpath(p).split("/") if s and s != "."]
    if p.startswith("/"):
        if len(parts) >= 2:
            p = "/".join(parts[-2:])
        else:
            p = parts[-1] if parts else ""
    else:
        p = "/".join(parts)
    return p.casefold()

AUDIO_EXT = (".wav", ".flac", ".dsf", ".dff", ".mp3", ".m4a")
COVER_IMG_EXT = (".jpg", ".jpeg", ".png")
RECENT_DAYS = 90

# ------------------------------------------------------------------
# Shared library sort keys (Albums / Artists listings)
# ------------------------------------------------------------------
_THE_HEAD_RE = re.compile(r"^the\s+", re.IGNORECASE)


def sort_key_text(text: str | None) -> tuple[str, str]:
    """Case-insensitive natural-order key for album/track names.

    Base key is the stripped text casefolded after ONE leading
    "The " (any case, The + whitespace) is ignored — only when the
    remainder is non-empty, so a bare "The" still sorts under T and
    "The The" sorts under T as "the".  The raw string is the second
    key, which keeps same-folded spellings in a deterministic order.
    Codepoint order of the folded key gives digits -> latin (A-Z
    ignoring case) -> hiragana -> katakana -> kanji.
    """
    s = (text or "").strip()
    headless = _THE_HEAD_RE.sub("", s, count=1)
    return ((headless or s).casefold(), s)


def sort_key_artist(name: str | None) -> tuple[str, str]:
    """Artist-name variant of sort_key_text — same rules apply to
    artist names (leading "The " ignored, case-insensitive)."""
    return sort_key_text(name)


@dataclass
class ScanStats:
    dirs: int = 0
    albums: int = 0
    tracks: int = 0
    skipped: int = 0
    removed: int = 0
    errors: int = 0


def fmt_from_probe(path: str) -> FormatInfo:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".wav":
        return riff_wav.probe(path)
    if ext in (".dsf", ".dff"):
        try:
            from pure_player.core import dsd_dop
            meta = dsd_dop.probe_dsd(path)
            if meta is not None and meta.dsd_rate > 0:
                dur = (float(meta.sample_count) / float(meta.dsd_rate)
                       if meta.sample_count > 0 else 0.0)
                return FormatInfo(
                    kind=ext.lstrip("."),
                    bits=1,
                    channels=meta.channels,
                    dsd_rate=meta.dsd_rate,
                    duration=dur,
                    bitrate_kbps=(meta.dsd_rate * meta.channels) // 1000,
                )
        except Exception:
            pass
    from pure_player.core import decoder
    return decoder.ffprobe(path)


def _like_pattern(text: str) -> str:
    esc = (text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{esc}%"


class LibraryDB:
    def __init__(self, path: str, *, read_only_worker: bool = False):
        # "~" in a settings-supplied path must not create a literal
        # "./~/" directory tree (same rule as Settings, round 47).
        path = os.path.expanduser(path)
        self.path = path
        self._read_only_worker = bool(read_only_worker)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # 30 s busy timeout: concurrent instances (WAL) wait
        # instead of failing with "database is locked".
        self.db = sqlite3.connect(path, timeout=30.0)
        self.db.row_factory = sqlite3.Row
        self._music_root: str = ""
        self.db.create_function("fav_key", 1, normalize_rel_key)
        self.db.create_function(
            "album_fav_key", 2,
            lambda d, c: build_album_fav_key(d, c, self._music_root))
        self.db.create_function(
            "album_fav_key", 3,
            lambda d, c, fg: build_album_fav_key(
                d, c, self._music_root, fg or ""))
        self._closed = False
        if not self._read_only_worker:
            self.db.execute("PRAGMA journal_mode=WAL")
            self._init()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._read_only_worker:
            try:
                self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        try:
            self.db.close()
        except sqlite3.Error:
            pass

    def _init(self) -> None:
        db = self.db
        db.executescript("""
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS albums(
            id INTEGER PRIMARY KEY, dir TEXT, artist TEXT,
            title TEXT, year TEXT, genre TEXT, cue_path TEXT,
            cover_path TEXT, added_ts REAL, fingerprint TEXT,
            has_cue INTEGER, fmt TEXT, fmt_group TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS tracks(
            id INTEGER PRIMARY KEY, album_id INTEGER, number INTEGER,
            title TEXT, performer TEXT, file_path TEXT,
            start_sample INTEGER, end_sample INTEGER, duration REAL,
            rate INTEGER, bits INTEGER, channels INTEGER,
            kind TEXT, dsd_rate INTEGER, bitrate_kbps INTEGER,
            is_image INTEGER, disc INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS playlists(
            id INTEGER PRIMARY KEY, name TEXT UNIQUE,
            created_ts REAL);
        CREATE TABLE IF NOT EXISTS playlist_items(
            id INTEGER PRIMARY KEY, playlist_id INTEGER, ord INTEGER,
            item_json TEXT);
        CREATE TABLE IF NOT EXISTS radio_favs(
            sid TEXT PRIMARY KEY, data TEXT, added_ts REAL);
        CREATE TABLE IF NOT EXISTS radio_custom(
            sid TEXT PRIMARY KEY, data TEXT, added_ts REAL);
        CREATE TABLE IF NOT EXISTS radio_api(
            k TEXT PRIMARY KEY, ts REAL, data TEXT);
        -- Phase 3: album favourites live in their OWN table keyed by
        -- the stable album identity (cue_path, falling back to dir —
        -- never the autoincrement rowid), so "Rescan Library" and the
        -- schema-rebuild migration can never drop a favourite.
        CREATE TABLE IF NOT EXISTS album_favorites(
            album_key TEXT PRIMARY KEY, added_ts REAL NOT NULL
            DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_album_fav_ts
            ON album_favorites(added_ts);
        CREATE INDEX IF NOT EXISTS idx_tracks_album
            ON tracks(album_id);
        CREATE INDEX IF NOT EXISTS idx_albums_dir
            ON albums(dir);
        CREATE INDEX IF NOT EXISTS idx_tracks_path
            ON tracks(file_path);
        CREATE INDEX IF NOT EXISTS idx_albums_cue
            ON albums(cue_path);
        CREATE INDEX IF NOT EXISTS idx_albums_artist
            ON albums(artist);
        CREATE INDEX IF NOT EXISTS idx_albums_added
            ON albums(added_ts);
        CREATE INDEX IF NOT EXISTS idx_pl_items
            ON playlist_items(playlist_id, ord);
        """)
        ver = self.db.execute(
            "SELECT v FROM meta WHERE k='ver'").fetchone()
        if not ver or ver["v"] != str(SCHEMA_VERSION):
            db.execute("DELETE FROM albums")
            db.execute("DELETE FROM tracks")
            db.execute("INSERT OR REPLACE INTO meta(k,v) "
                       "VALUES('ver',?)", (str(SCHEMA_VERSION),))
        mr = self.db.execute(
            "SELECT v FROM meta WHERE k='music_root'").fetchone()
        if mr and mr["v"]:
            self._music_root = _norm_posix(mr["v"])
        # Non-destructive column upgrades for existing v6 databases
        alb_cols = {r[1] for r in db.execute("PRAGMA table_info(albums)")}
        if "fmt_group" not in alb_cols:
            db.execute("ALTER TABLE albums ADD COLUMN fmt_group TEXT DEFAULT ''")
        tr_cols = {r[1] for r in db.execute("PRAGMA table_info(tracks)")}
        if "disc" not in tr_cols:
            db.execute("ALTER TABLE tracks ADD COLUMN disc INTEGER DEFAULT 0")
        # v1.6.1: trigger one-shot re-index of non-CUE folders so any
        # multi-artist compilation / loose-track folder previously
        # misattributed to its first track's artist/album (or polluted
        # by macOS AppleDouble `._*` files) is repaired automatically.
        wfix = self.db.execute(
            "SELECT v FROM meta WHERE k='wavset_artist_fix_v161'"
        ).fetchone()
        if not wfix or wfix["v"] != "1":
            db.execute("UPDATE albums SET fingerprint='' WHERE has_cue=0")
            db.execute(
                "INSERT OR REPLACE INTO meta(k,v) "
                "VALUES('wavset_artist_fix_v161','1')")
        # v1.6.2: one-shot re-index of non-CUE folders for format-type
        # splitting (WAV vs MP3 in same folder), TRCK/TPOS priority,
        # and lossy format badge updates.
        v162 = self.db.execute(
            "SELECT v FROM meta WHERE k='v162_wavset_split_trck'"
        ).fetchone()
        if not v162 or v162["v"] != "1":
            db.execute("UPDATE albums SET fingerprint='' WHERE has_cue=0")
            db.execute(
                "INSERT OR REPLACE INTO meta(k,v) "
                "VALUES('v162_wavset_split_trck','1')")
        db.commit()
        self._migrate_favorites()

    def set_music_root(self, music_root: str | None) -> None:
        """Record the active music root so favorite keys use stable
        root-relative paths (portable across mount points, collision-free
        across nested folders) and playlist relinking knows the previous
        root across folder moves."""
        norm = _norm_posix(music_root)
        if not norm:
            return
        if norm != self._music_root:
            if self._music_root:
                self.db.execute(
                    "INSERT OR REPLACE INTO meta(k,v) "
                    "VALUES('prev_music_root',?)", (self._music_root,))
            self._music_root = norm
            self.db.execute(
                "INSERT OR REPLACE INTO meta(k,v) "
                "VALUES('music_root',?)", (norm,))
            self.db.commit()
        self._migrate_favorites()

    # ---------- scanning ----------
    def _dir_fingerprint(self, d: str) -> str:
        """Audio + CUE + COVER images: adding / replacing / deleting a
        cover.jpg must re-index the album (the jacket is indexed in
        the DB via _album_cover), so the images take part in the
        fingerprint exactly like the audio does."""
        n = 0
        size = 0
        mt = 0.0
        for root, _dirs, files in os.walk(d):
            for f in files:
                if f.startswith("."):
                    continue
                low = f.lower()
                if (low.endswith(AUDIO_EXT) or low.endswith(".cue")
                        or low.endswith(COVER_IMG_EXT)):
                    try:
                        st = os.stat(os.path.join(root, f))
                    except OSError:
                        continue
                    n += 1
                    size += st.st_size
                    mt = max(mt, st.st_mtime)
        return f"{n}:{size}:{int(mt)}"

    def scan(self, music_root: str,
             progress=None) -> ScanStats:
        """Full/incremental scan with the measured dedup rule."""
        self.set_music_root(music_root)
        stats = ScanStats()
        existing: dict[str, str] = {}
        for r in self.db.execute("SELECT dir, fingerprint FROM albums"):
            d_key = r["dir"]
            fp_val = r["fingerprint"] or ""
            if d_key not in existing or not fp_val:
                existing[d_key] = fp_val
        seen_dirs: set[str] = set()
        leaves: list[str] = []
        for root, dirs, files in os.walk(music_root):
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            if any(not f.startswith(".") and f.lower().endswith(AUDIO_EXT)
                   for f in files):
                leaf = [d for d in dirs
                        if self._has_audio(os.path.join(root, d))]
                if not leaf:
                    leaves.append(root)
        for d in leaves:
            stats.dirs += 1
            if progress:
                progress(d)
            fp = self._dir_fingerprint(d)
            seen_dirs.add(d)
            if existing.get(d) == fp:
                stats.skipped += 1
                continue
            self._drop_album_dir(d)
            # SAVEPOINT per album-directory: one half-written album
            # (bad CUE / unreadable WAV) must never leave partial
            # rows in the DB nor poison the next directory.
            self.db.execute("SAVEPOINT album_dir")
            try:
                made = self._index_dir(d, fp)
                self.db.execute("RELEASE album_dir")
            except (OSError, sqlite3.Error, ValueError):
                # a bad folder must never abort the whole scan
                self.db.execute("ROLLBACK TO album_dir")
                self.db.execute("RELEASE album_dir")
                made = 0
                stats.errors += 1
            stats.albums += made
            if stats.dirs % 24 == 0:
                # shorten the write-lock window on a large tree
                self.db.commit()
        cur_ids = {r["dir"] for r in self.db.execute(
            "SELECT dir FROM albums")}
        # anything whose directory was NOT (re)indexed this pass is
        # stale: the dir is gone, or it holds no supported audio any
        # more.  The old `if os.path.isdir(gone): continue` guard
        # kept exactly those obsolete albums visible forever.
        for gone in cur_ids - seen_dirs - set(leaves):
            self._drop_album_dir(gone)
            stats.removed += 1
        self.db.commit()
        self._migrate_favorites()
        self.relink_playlists()
        total = self.db.execute(
            "SELECT COUNT(*) c FROM tracks").fetchone()
        stats.tracks = total["c"]
        return stats

    def clear_library(self) -> None:
        """Drop all indexed albums/tracks (used when the music
        root folder changes).  Playlist containers and items are kept
        so scan() can automatically relink them to the new root."""
        self.db.execute("DELETE FROM tracks")
        self.db.execute("DELETE FROM albums")
        self.db.commit()

    @staticmethod
    def _has_audio(d: str) -> bool:
        try:
            return any(not f.startswith(".") and f.lower().endswith(AUDIO_EXT)
                       for f in os.listdir(d))
        except OSError:
            return False

    def _album_cover(self, d: str, samples: list[str]) -> str:
        """Jacket for the grid: external cover file first (measured
        order), else the ID3 APIC embedded in the first sample file
        (round 24 — pure_ripper .REC analog rips carry the cover
        only inside the WAV).  Embedded art is extracted once into
        the XDG cover cache and indexed by source file fingerprint."""
        p = tagging.find_cover(d)
        if p:
            return p
        for src in samples[:2]:
            data = tagging.embedded_cover(src)
            if data:
                try:
                    return self._write_art_cache(src, data)
                except OSError:
                    return ""
        return ""

    @staticmethod
    def _write_art_cache(src: str, data: bytes) -> str:
        import hashlib

        st = os.stat(src)
        key = hashlib.sha1(
            f"{src}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()[:20]
        cache_root = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache")
        d = os.path.join(cache_root, "pure_player", "covers")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, key + ".jpg")
        if not os.path.exists(path):
            import threading
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
        return path

    def _drop_album_dir(self, d: str) -> None:
        # a folder may hold several albums (multi-disc box sets have
        # one .cue per disc), so drop every row for this dir
        ids = [r["id"] for r in self.db.execute(
            "SELECT id FROM albums WHERE dir=?", (d,))]
        for aid in ids:
            self.db.execute("DELETE FROM tracks WHERE album_id=?",
                            (aid,))
        self.db.execute("DELETE FROM albums WHERE dir=?", (d,))

    def _index_dir(self, d: str, fp: str) -> int:
        entries = [e for e in os.listdir(d) if not e.startswith(".")]
        cues = sorted(e for e in entries if e.lower().endswith(".cue"))
        # standalone candidates = ANY supported audio (the CUE dedup
        # rule still decides); a folder of .flac / .dsf files forms
        # an album too (leaf detection and CUE matching both work on
        # the same set now).
        audio = sorted(e for e in entries
                       if e.lower().endswith(AUDIO_EXT))
        made = 0
        consumed: set[str] = set()
        for c in cues:
            n = self._index_cue(d, c, audio, consumed, fp)
            if n:
                made += 1
        rest = [w for w in audio if w not in consumed]
        if rest:
            # v1.6.2: separate mixed file types in the same directory
            # (e.g., WAV + MP3 copies of the same album) into distinct
            # album entries so tracks never play twice back-to-back.
            groups: dict[str, list[str]] = {}
            for w in rest:
                grp = _format_group(w)
                groups.setdefault(grp, []).append(w)
            multi = len(groups) > 1
            for grp, files in groups.items():
                if self._index_wavset(
                        d, files, fp, fmt_group=(grp if multi else "")):
                    made += 1
        return made

    def _index_cue(self, d: str, cname: str, audio: list[str],
                   consumed: set[str], fp: str) -> int:
        cue_path = os.path.join(d, cname)
        sheet = cue_parser.parse_cue(cue_path)
        if not sheet.files or not any(
                f.tracks for f in sheet.files):
            return 0
        resolved: list[tuple[cue_parser.CueFile, str]] = []
        for cf in sheet.files:
            p = cf.resolve(d)
            if p:
                resolved.append((cf, p))
        if not resolved:
            # measured edge case: CUE FILE names don't match disk.
            # The multi-file fallback pairs ONE FILE directive with
            # ONE file on disk — the old condition compared the file
            # COUNT against the TRACK count of the first FILE, which
            # mispaired (or wrongly refused) real multi-file CUEs.
            if audio and len(sheet.files) == len(audio):
                resolved = [(cf, os.path.join(d, w))
                            for cf, w in zip(sheet.files, audio,
                                             strict=False)]
            elif len(audio) == 1:
                resolved = [(sheet.files[0],
                             os.path.join(d, audio[0]))]
        if not resolved:
            return 0
        # probe each referenced file EXACTLY ONCE (the old code
        # probed the first file twice, and probed every WAV a second
        # time through riff_wav.probe).
        probes: dict[str, FormatInfo] = {}
        for _cf, p in resolved:
            fmt = fmt_from_probe(p)
            probes[p] = (riff_wav.probe(p)
                         if fmt.kind == "wav" else fmt)
        first = probes[resolved[0][1]]
        artist = sheet.performer or os.path.basename(
            os.path.dirname(d)) or "Unknown Artist"
        title = sheet.title or os.path.splitext(cname)[0]
        # "recently added" is about THIS album: the mtime must come
        # from the files this album actually references, never from
        # other discs sharing the folder (multi-disc box sets).
        added_ts = max(os.stat(p).st_mtime for _, p in resolved)
        album_id = self.db.execute(
            "INSERT INTO albums(dir,artist,title,year,genre,cue_path,"
            "cover_path,added_ts,fingerprint,has_cue,fmt) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (d, artist, title, sheet.year, sheet.genre, cue_path,
             self._album_cover(d, [p for _, p in resolved]), added_ts,
             fp, 1,
             _fmt_badge(first))).lastrowid
        is_image = len(resolved) == 1
        for cf, wav_path in resolved:
            info = probes[wav_path]
            fmt = info
            total_samples = sample_count(wav_path, info)
            consumed.add(os.path.basename(wav_path))
            trks = sorted(cf.tracks,
                          key=lambda t: t.offset_frames())
            for i, t in enumerate(trks):
                start = t.offset_samples(t.index01, info.rate)
                if is_image and i + 1 < len(trks):
                    nxt = trks[i + 1].offset_samples(
                        trks[i + 1].index01, info.rate)
                    end = max(start, nxt)
                else:
                    end = 0
                dur = ((end - start) if end else total_samples - start)
                dur = max(0.0, dur) / max(info.rate, 1)
                self.db.execute(
                    "INSERT INTO tracks(album_id,number,title,"
                    "performer,file_path,start_sample,end_sample,"
                    "duration,rate,bits,channels,kind,dsd_rate,"
                    "bitrate_kbps,is_image) VALUES(?,?,?,?,?,?,?,?,?,"
                    "?,?,?,?,?,?)",
                    (album_id, t.number, t.title or f"Track {t.number}",
                     t.performer or artist, wav_path, start, end, dur,
                     info.rate, info.bits, info.channels, fmt.kind,
                     info.dsd_rate, info.bitrate_kbps,
                     1 if is_image else 0))
        return 1

    def _index_wavset(self, d: str, wavs: list[str], fp: str,
                      fmt_group: str = "") -> int:
        """Standalone audio folder album (numbered files or single).

        Inspects tags across ALL valid tracks in the folder (never just
        track 0) so compilation / multi-artist loose-track folders are
        indexed under 'Various Artists' (and the folder name when track
        TALB tags disagree) instead of being misattributed to whichever
        artist sorts first alphabetically.
        """
        paths = [os.path.join(d, w) for w in wavs]
        fmts = [fmt_from_probe(p) for p in paths]
        valid = [(p, f) for p, f in zip(paths, fmts, strict=False)
                 if f.rate > 0]
        if not valid:
            return 0
        vpaths = [p for p, _ in valid]
        first = valid[0][1]
        tag_list = [tagging.read_tags(p) for p in vpaths]
        parent = os.path.basename(os.path.dirname(d))

        def _uniq_canon(key: str) -> tuple[dict[str, tuple[str, int]], int]:
            counts: dict[str, tuple[str, int]] = {}
            total = 0
            for t in tag_list:
                val = str(t.get(key) or "").strip()
                if not val:
                    continue
                total += 1
                cf = val.casefold()
                if cf in counts:
                    orig, cnt = counts[cf]
                    counts[cf] = (orig, cnt + 1)
                else:
                    counts[cf] = (val, 1)
            return counts, total

        tpe2_map, _ = _uniq_canon("TPE2")
        tpe1_map, _ = _uniq_canon("TPE1")
        talb_map, _ = _uniq_canon("TALB")
        tdrc_vals = {str(t.get("TDRC") or "").strip()[:4]
                     for t in tag_list
                     if str(t.get("TDRC") or "").strip()[:4]}
        tcon_map, _ = _uniq_canon("TCON")

        if len(tpe2_map) == 1:
            artist = next(iter(tpe2_map.values()))[0]
        elif len(tpe2_map) > 1:
            artist = "Various Artists"
        elif len(tpe1_map) == 1:
            artist = next(iter(tpe1_map.values()))[0]
        elif len(tpe1_map) > 1:
            top_name, top_cnt = max(tpe1_map.values(), key=lambda x: x[1])
            # Single-album with occasional guest feature tracks keeps its
            # primary artist; multi-artist compilations / loose folders
            # must never be filed under the first track's artist.
            if len(talb_map) <= 1 and top_cnt * 2 > len(valid):
                artist = top_name
            else:
                artist = "Various Artists"
        else:
            artist = parent or "Unknown Artist"

        if len(talb_map) == 1:
            title = next(iter(talb_map.values()))[0]
        else:
            title = os.path.basename(d)

        year = next(iter(tdrc_vals)) if len(tdrc_vals) == 1 else ""
        genre = (next(iter(tcon_map.values()))[0]
                 if len(tcon_map) == 1 else "")

        added_ts = max(os.stat(p).st_mtime for p in vpaths)
        album_id = self.db.execute(
            "INSERT INTO albums(dir,artist,title,year,genre,cue_path,"
            "cover_path,added_ts,fingerprint,has_cue,fmt,fmt_group) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (d, artist, title, year, genre, "",
             self._album_cover(d, vpaths),
             added_ts, fp, 0, _fmt_badge(first), fmt_group or "")).lastrowid
        for i, ((p, fmt), tags) in enumerate(
                zip(valid, tag_list, strict=False), start=1):
            base_name = os.path.basename(p)
            fn_disc, fn_num = _parse_filename_disc_track(base_name)
            tag_disc = _parse_pos_int(tags.get("TPOS"))
            tag_num = _parse_pos_int(tags.get("TRCK"))
            disc = tag_disc if tag_disc is not None else fn_disc
            num = (tag_num if tag_num is not None
                   else (fn_num if fn_num is not None else i))
            raw_tit = str(tags.get("TIT2") or "").strip()
            if raw_tit:
                name = raw_tit
            else:
                stem = os.path.splitext(base_name)[0]
                stripped = re.sub(r"^\d{1,2}-\d+[.\s_-]+", "", stem)
                stripped = re.sub(r"^\d+[.\s_-]+", "", stripped)
                name = stripped or stem
            info = fmt
            total = sample_count(p, info)
            self.db.execute(
                "INSERT INTO tracks(album_id,number,title,performer,"
                "file_path,start_sample,end_sample,duration,rate,bits,"
                "channels,kind,dsd_rate,bitrate_kbps,is_image,disc) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                (album_id, num, name,
                 tags.get("TPE1") or artist, p, 0, 0,
                 total / max(info.rate, 1), info.rate, info.bits,
                 info.channels, fmt.kind, info.dsd_rate,
                 fmt.bitrate_kbps, disc))
        return 1

    # ---------- queries ----------
    def albums(self, search: str = "", recent_days: int | None = None,
               sort: str = "artist") -> list[sqlite3.Row]:
        q = ("SELECT a.*, COUNT(t.id) ntracks, " + _FAV_FLAG +
             " FROM albums a LEFT JOIN tracks t ON t.album_id=a.id")
        cond: list[str] = []
        args: list = []
        if search:
            like = _like_pattern(search)
            cond.append(
                "(a.artist LIKE ? ESCAPE '\\' OR a.title LIKE ? ESCAPE '\\')")
            args += [like, like]
        if recent_days:
            cond.append("a.added_ts >= ?")
            args.append(time.time() - recent_days * 86400)
        if cond:
            q += " WHERE " + " AND ".join(cond)
        q += " GROUP BY a.id"
        # "added" (Recently Added) stays SQL-side — untouched.
        if sort == "added":
            return self.db.execute(q + " ORDER BY a.added_ts DESC",
                                   args).fetchall()
        # name orders use the shared sort keys (case-insensitive,
        # leading "The " ignored) with deterministic tie-breakers
        # (fmt, dir, cue_path) so same-title editions (e.g. 16bit/44.1kHz
        # vs 24bit/96kHz) never swap order across rescans.
        rows = self.db.execute(q, args).fetchall()
        if sort == "title":
            rows.sort(key=lambda r: (
                sort_key_text(r["title"]),
                sort_key_artist(r["artist"]),
                (r["fmt"] or "").casefold(),
                (r["dir"] or "").casefold(),
                (r["cue_path"] or "").casefold(),
            ))
        else:  # "artist" (default) and any unknown value
            rows.sort(key=lambda r: (
                sort_key_artist(r["artist"]),
                sort_key_text(r["title"]),
                (r["fmt"] or "").casefold(),
                (r["dir"] or "").casefold(),
                (r["cue_path"] or "").casefold(),
            ))
        return rows

    def album_tracks(self, album_id: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT t.*, a.title AS album FROM tracks t "
            "JOIN albums a ON a.id=t.album_id WHERE t.album_id=? "
            "ORDER BY t.disc, t.number, t.id", (album_id,)).fetchall()

    def artists(self) -> list[sqlite3.Row]:
        rows = self.db.execute(
            "SELECT a.artist, COUNT(DISTINCT a.id) nalbums, "
            "COUNT(t.id) ntracks FROM albums a "
            "LEFT JOIN tracks t ON t.album_id=a.id "
            "GROUP BY a.artist").fetchall()
        # shared key: case-insensitive + leading "The " ignored
        # (replaces the old bare COLLATE NOCASE order).
        rows.sort(key=lambda r: sort_key_artist(r["artist"]))
        return rows

    def artist_exists(self, artist: str) -> bool:
        """Cheap existence check for the player bar's clickable
        artist line (round 36; radio/live refs must stay inert)."""
        return self.db.execute(
            "SELECT 1 FROM albums WHERE artist = ? "
            "COLLATE NOCASE LIMIT 1", (artist or "",)).\
            fetchone() is not None

    def artist_albums(self, artist: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT a.*, COUNT(t.id) ntracks, " + _FAV_FLAG +
            " FROM albums a "
            "LEFT JOIN tracks t ON t.album_id=a.id "
            "WHERE a.artist=? GROUP BY a.id "
            "ORDER BY a.year, a.title, a.fmt, a.dir, a.cue_path, a.id",
            (artist,)).fetchall()

    def artist_tracks(self, artist: str) -> list[sqlite3.Row]:
        """ALL pseudo-card: the tracks of every album of this
        artist in ONE query — grouped cleanly per album even when
        same-title editions (e.g. 16bit vs 24bit) share year+title."""
        return self.db.execute(
            "SELECT t.*, a.title AS album FROM tracks t "
            "JOIN albums a ON a.id=t.album_id "
            "WHERE a.artist=? "
            "ORDER BY a.year, a.title, a.fmt, a.dir, a.cue_path, "
            "a.id, t.disc, t.number, t.id",
            (artist,)).fetchall()

    def album_by_id(self, album_id: int) -> sqlite3.Row | None:
        """Single album row in the SAME shape as albums() (ntracks
        included) — replaces the linear db.albums() scans the
        player-bar jump used (round 36)."""
        return self.db.execute(
            "SELECT a.*, (SELECT COUNT(*) FROM tracks t "
            "WHERE t.album_id=a.id) ntracks, " + _FAV_FLAG +
            " FROM albums a WHERE a.id=?", (album_id,)).fetchone()

    def track_row(self, track_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT t.*, a.title album, a.artist album_artist, "
            "a.cover_path FROM tracks t JOIN albums a ON a.id=t.album_id"
            " WHERE t.id=?", (track_id,)).fetchone()

    def search_tracks(self, text: str) -> list[sqlite3.Row]:
        like = _like_pattern(text)
        return self.db.execute(
            "SELECT t.*, a.title album, a.artist album_artist,"
            " a.cover_path FROM tracks t JOIN albums a "
            "ON a.id=t.album_id WHERE t.title LIKE ? ESCAPE '\\' OR "
            "t.performer LIKE ? ESCAPE '\\' OR a.title LIKE ? ESCAPE '\\' "
            "OR a.artist LIKE ? ESCAPE '\\' "
            "ORDER BY a.artist, t.number LIMIT 300",
            (like, like, like, like)).fetchall()

    def search_albums(self, text: str) -> list[sqlite3.Row]:
        """One-shot live search (round 25, sidebar field): matches
        album title / album artist / any track title / any track
        performer and returns album rows in the SAME shape as
        `albums()` (ntracks included) so the grid can render them
        directly."""
        like = _like_pattern(text)
        rows = self.db.execute(
            "SELECT a.*, COUNT(t.id) ntracks, " + _FAV_FLAG +
            " FROM albums a "
            "LEFT JOIN tracks t ON t.album_id=a.id "
            "WHERE a.artist LIKE ? ESCAPE '\\' OR a.title LIKE ? ESCAPE '\\' "
            "OR EXISTS (SELECT 1 FROM tracks x WHERE x.album_id=a.id AND "
            "(x.title LIKE ? ESCAPE '\\' OR x.performer LIKE ? ESCAPE '\\')) "
            "GROUP BY a.id",
            (like, like, like, like)).fetchall()
        # same shared artist key as the Albums grid (year kept as
        # the secondary, with deterministic tie-breakers for editions).
        rows.sort(key=lambda r: (
            sort_key_artist(r["artist"]),
            r["year"] or "",
            sort_key_text(r["title"]),
            (r["fmt"] or "").casefold(),
            (r["dir"] or "").casefold(),
            (r["cue_path"] or "").casefold(),
        ))
        return rows

    # ---------- external D&D matching (round 54) ----------
    @staticmethod
    def _path_key(p: str) -> str:
        try:
            return os.path.realpath(os.path.normpath(p or ""))
        except (OSError, ValueError):
            return str(p or "")

    def album_by_cue(self, cue_path: str):
        key = self._path_key(cue_path)
        for r in self.db.execute(
                "SELECT * FROM albums WHERE has_cue=1"):
            if self._path_key(r["cue_path"]) == key:
                return r
        return None

    def tracks_by_file(self, path: str) -> list:
        key = self._path_key(path)
        for cand in (path, os.path.abspath(path or "")):
            rows = self.db.execute(
                "SELECT t.*, a.title AS album FROM tracks t "
                "JOIN albums a ON a.id=t.album_id "
                "WHERE t.file_path=?", (cand,)).fetchall()
            if rows:
                return rows
        return [r for r in self.db.execute(
            "SELECT t.*, a.title AS album FROM tracks t "
            "JOIN albums a ON a.id=t.album_id")
            if self._path_key(r["file_path"]) == key]

    def match_registered(self, path: str) -> list | None:
        """Canonical TrackRefs when the Library already contains the
        dropped file (round 54).  A .cue maps to its whole CUE
        album; a shared image file to every track of that album; a
        standalone file to exactly that row.  None = unregistered."""
        if (path or "").lower().endswith(".cue"):
            a = self.album_by_cue(path)
            if a is None:
                return None
            return [row_to_ref(r) for r in self.album_tracks(a["id"])]
        rows = self.tracks_by_file(path)
        if not rows:
            return None
        if len(rows) > 1 or rows[0]["is_image"]:
            return [row_to_ref(r) for r in
                    self.album_tracks(rows[0]["album_id"])]
        return [row_to_ref(rows[0])]

    # ---------- album favorites (phase 3 / v1.6.1) ------------------
    # Stored in album_favorites keyed by ONE collision-free disk identity
    # (cue_path if present else dir; full path relative to music_root or
    # full normalized path), NEVER inside the rebuilt `albums` rows — so
    # "Rescan Library" cannot lose a favorite and same-title editions
    # (e.g. 16bit/44.1kHz vs 24bit/96kHz) never collide.
    def _album_fav_key(self, dir_path, cue_path, fmt_group: str = "") -> str:
        return build_album_fav_key(
            dir_path, cue_path, self._music_root, fmt_group or "")

    def _row_fav_key(self, album_id: int) -> str:
        row = self.db.execute(
            "SELECT dir, cue_path, fmt_group FROM albums WHERE id=?",
            (album_id,)).fetchone()
        if row is None:
            return ""
        return self._album_fav_key(
            row["dir"], row["cue_path"], row["fmt_group"] or "")

    def _migrate_favorites(self) -> None:
        """Upgrade pre-v1.6.1 legacy (`d:`/`c:`) or full-path (`df:`/`cf:`)
        favorite keys to canonical keys when indexed albums are present.
        Unambiguous legacy keys move to their single matching album;
        ambiguous legacy keys (the very ones that caused duplicate hearts)
        are dropped so they cannot re-collide."""
        favs = self.db.execute(
            "SELECT album_key, added_ts FROM album_favorites").fetchall()
        if not favs:
            return
        legacy = [(r["album_key"], r["added_ts"]) for r in favs
                  if r["album_key"].startswith(("d:", "c:"))]
        full_keys = [(r["album_key"], r["added_ts"]) for r in favs
                     if r["album_key"].startswith(("df:", "cf:"))]
        if not legacy and not (full_keys and self._music_root):
            return
        albums = self.db.execute(
            "SELECT dir, cue_path FROM albums").fetchall()
        changed = False
        if full_keys and self._music_root:
            # Promote full-path keys recorded before music_root was known
            # to portable root-relative keys.
            root = self._music_root.rstrip("/").casefold()
            for fk, ts in full_keys:
                kind = fk[0]
                path_cf = fk[3:]
                if path_cf == root:
                    nk = f"{kind}r:"
                elif path_cf.startswith(root + "/"):
                    nk = f"{kind}r:{path_cf[len(root) + 1:]}"
                else:
                    continue
                self.db.execute(
                    "INSERT OR IGNORE INTO album_favorites"
                    "(album_key, added_ts) VALUES (?,?)", (nk, ts))
                self.db.execute(
                    "DELETE FROM album_favorites WHERE album_key=?",
                    (fk,))
                changed = True
        if legacy and albums:
            by_c: dict[str, list[tuple[str, str]]] = {}
            by_d: dict[str, list[tuple[str, str]]] = {}
            for a in albums:
                d = a["dir"] or ""
                c = a["cue_path"] or ""
                if c:
                    ck = "c:" + normalize_rel_key(c)
                    by_c.setdefault(ck, []).append((d, c))
                if d:
                    dk = "d:" + normalize_rel_key(d)
                    by_d.setdefault(dk, []).append((d, c))
            consumed_d: set[str] = set()
            for k, ts in legacy:
                if not k.startswith("c:"):
                    continue
                hits = by_c.get(k, [])
                if len(hits) == 1:
                    d, c = hits[0]
                    nk = self._album_fav_key(d, c)
                    if nk:
                        self.db.execute(
                            "INSERT OR IGNORE INTO album_favorites"
                            "(album_key, added_ts) VALUES (?,?)",
                            (nk, ts))
                    if d:
                        consumed_d.add("d:" + normalize_rel_key(d))
                    self.db.execute(
                        "DELETE FROM album_favorites WHERE album_key=?",
                        (k,))
                    changed = True
                elif len(hits) > 1:
                    self.db.execute(
                        "DELETE FROM album_favorites WHERE album_key=?",
                        (k,))
                    changed = True
            for k, ts in legacy:
                if not k.startswith("d:"):
                    continue
                if k in consumed_d:
                    self.db.execute(
                        "DELETE FROM album_favorites WHERE album_key=?",
                        (k,))
                    changed = True
                    continue
                hits = by_d.get(k, [])
                if len(hits) == 1:
                    d, c = hits[0]
                    nk = self._album_fav_key(d, c)
                    if nk:
                        self.db.execute(
                            "INSERT OR IGNORE INTO album_favorites"
                            "(album_key, added_ts) VALUES (?,?)",
                            (nk, ts))
                    self.db.execute(
                        "DELETE FROM album_favorites WHERE album_key=?",
                        (k,))
                    changed = True
                elif len(hits) > 1:
                    self.db.execute(
                        "DELETE FROM album_favorites WHERE album_key=?",
                        (k,))
                    changed = True
        if changed:
            self.db.commit()

    def toggle_album_favorite(self, album_id: int) -> bool:
        key = self._row_fav_key(album_id)
        if not key:
            return False
        exists = self.db.execute(
            "SELECT 1 FROM album_favorites WHERE album_key=?",
            (key,)).fetchone() is not None
        on = not exists
        self.set_album_favorite(album_id, on)
        return on

    def set_album_favorite(self, album_id: int, on: bool) -> None:
        key = self._row_fav_key(album_id)
        if not key:
            return
        if on:
            self.db.execute(
                "INSERT OR IGNORE INTO album_favorites"
                "(album_key, added_ts) VALUES (?,?)",
                (key, time.time()))
        else:
            self.db.execute(
                "DELETE FROM album_favorites WHERE album_key=?",
                (key,))
        self.db.commit()

    def is_album_favorite(self, album_id: int) -> bool:
        key = self._row_fav_key(album_id)
        if not key:
            return False
        return self.db.execute(
            "SELECT 1 FROM album_favorites WHERE album_key=?",
            (key,)).fetchone() is not None

    def favorite_ids(self) -> set:
        keys = {r[0] for r in self.db.execute(
            "SELECT album_key FROM album_favorites")}
        if not keys:
            return set()
        out: set = set()
        for r in self.db.execute(
                "SELECT id, dir, cue_path, fmt_group FROM albums"):
            if self._album_fav_key(
                    r["dir"], r["cue_path"], r["fmt_group"] or "") in keys:
                out.add(r["id"])
        return out

    def favorite_albums(self) -> list[sqlite3.Row]:
        """Favorite album rows in the SAME shape as albums()."""
        ids = self.favorite_ids()
        return [r for r in self.albums() if r["id"] in ids]

    # ---------- playlists ----------
    # ---------- radio favourites / custom stations (round 42) -----
    def add_radio_fav(self, sid: str, data: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO radio_favs(sid,data,added_ts)"
            " VALUES(?,?,?)",
            (sid, json.dumps(data, ensure_ascii=False), time.time()))
        self.db.commit()

    def remove_radio_fav(self, sid: str) -> None:
        self.db.execute("DELETE FROM radio_favs WHERE sid=?", (sid,))
        self.db.commit()

    def is_radio_fav(self, sid: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM radio_favs WHERE sid=?",
            (sid,)).fetchone() is not None

    def radio_favs(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT data FROM radio_favs ORDER BY added_ts"
        ).fetchall()
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["data"]))
            except ValueError:
                continue
        return out

    def add_radio_custom(self, sid: str, data: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO radio_custom(sid,data,added_ts)"
            " VALUES(?,?,?)",
            (sid, json.dumps(data, ensure_ascii=False), time.time()))
        self.db.commit()

    def remove_radio_custom(self, sid: str) -> None:
        self.db.execute("DELETE FROM radio_custom WHERE sid=?",
                        (sid,))
        self.db.commit()

    def radio_customs(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT data FROM radio_custom ORDER BY added_ts"
        ).fetchall()
        out = []
        for r in rows:
            try:
                out.append(json.loads(r["data"]))
            except ValueError:
                continue
        return out

    # ---- Radio Browser API response cache (round 43) ------------
    # raw API rows per query key (top / cc / tag / codec), TTL-checked
    def radio_api_get(self, key: str,
                      max_age: float = 3 * 86400) -> list[dict] | None:
        row = self.db.execute(
            "SELECT ts,data FROM radio_api WHERE k=?",
            (key,)).fetchone()
        if row is None:
            return None
        if time.time() - float(row["ts"]) > max_age:
            self.db.execute("DELETE FROM radio_api WHERE k=?",
                            (key,))
            self.db.commit()
            return None
        try:
            data = json.loads(row["data"])
        except ValueError:
            return None
        return data if isinstance(data, list) else None

    def radio_api_set(self, key: str, rows: list[dict]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO radio_api(k,ts,data) "
            "VALUES(?,?,?)",
            (key, time.time(),
             json.dumps(rows, ensure_ascii=False,
                        separators=(",", ":"))))
        self.db.commit()

    def create_playlist(self, name: str) -> int:
        cur = self.db.execute(
            "INSERT INTO playlists(name, created_ts) VALUES(?,?)",
            (name, time.time()))
        self.db.commit()
        return cur.lastrowid

    def rename_playlist(self, pid: int, name: str) -> None:
        self.db.execute("UPDATE playlists SET name=? WHERE id=?",
                        (name, pid))
        self.db.commit()

    def delete_playlist(self, pid: int) -> None:
        self.db.execute("DELETE FROM playlists WHERE id=?", (pid,))
        self.db.execute(
            "DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
        self.db.commit()

    def list_playlists(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM playlist_items i "
            "WHERE i.playlist_id=p.id) n FROM playlists p "
            "ORDER BY p.created_ts").fetchall()

    def clear_playlist(self, pid: int) -> None:
        """Bulk clear — _pl_clear used to call remove_item(0) once
        per item (N DELETE + N renumber statements for one click)."""
        self.db.execute(
            "DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
        self.db.commit()

    def add_items(self, pid: int, items: list[dict],
                  at: int | None = None) -> None:
        rows = self.db.execute(
            "SELECT ord FROM playlist_items WHERE playlist_id=? "
            "ORDER BY ord", (pid,)).fetchall()
        ords = [r["ord"] for r in rows]
        if at is None or not ords:
            pos = (ords[-1] + 1) if ords else 0
        else:
            # clamp the requested index into the real range: a stale
            # UI row index (list changed under the drop) used to be
            # inserted past the end / with a negative ord, and the
            # item then vanished from ORDER BY ord reads.
            pos = max(0, min(int(at), ords[-1] + 1))
            self.db.execute(
                "UPDATE playlist_items SET ord=ord+? "
                "WHERE playlist_id=? AND ord>=?", (len(items), pid,
                                                   pos))
        for i, it in enumerate(items):
            self.db.execute(
                "INSERT INTO playlist_items(playlist_id, ord,"
                " item_json) VALUES(?,?,?)",
                (pid, pos + i, json.dumps(it, ensure_ascii=False)))
        self.db.commit()

    def playlist_items(self, pid: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT item_json FROM playlist_items WHERE playlist_id=?"
            " ORDER BY ord", (pid,)).fetchall()
        # one corrupt row must not break the whole playlist (an old
        # write / external tampering used to raise ValueError inside
        # load(), leaving the page empty).
        out = []
        for r in rows:
            try:
                d = json.loads(r["item_json"])
            except ValueError:
                continue
            if isinstance(d, dict):
                out.append(d)
        return out

    def remove_item(self, pid: int, ord_value: int) -> None:
        self.db.execute(
            "DELETE FROM playlist_items WHERE playlist_id=? AND ord=?",
            (pid, ord_value))
        self.db.execute(
            "UPDATE playlist_items SET ord=ord-1 WHERE playlist_id=?"
            " AND ord>?", (pid, ord_value))
        self.db.commit()

    def move_items(self, pid: int, src_rows: list[int],
                   dst: int) -> None:
        """Reorder several dragged rows to position ``dst`` (the
        round-30 D&D reorder in the playlist view). Rewrites every
        ``ord`` so the persisted order is exactly what the UI shows."""
        rows = self.playlist_items(pid)
        sel = sorted({r for r in src_rows if 0 <= r < len(rows)})
        if not sel:
            return
        moved = [rows[r] for r in sel]
        for r in reversed(sel):
            rows.pop(r)
        ins = max(0, min(dst - sum(1 for r in sel if r < dst),
                         len(rows)))
        rows[ins:ins] = moved
        self._rewrite_ords(pid, rows)

    def _rewrite_ords(self, pid: int, rows: list[dict]) -> None:
        self.db.execute(
            "DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
        for o, it2 in enumerate(rows):
            self.db.execute(
                "INSERT INTO playlist_items(playlist_id,ord,"
                "item_json) VALUES(?,?,?)",
                (pid, o, json.dumps(it2, ensure_ascii=False)))
        self.db.commit()

    def move_item(self, pid: int, src: int, dst: int) -> None:
        rows = self.playlist_items(pid)
        if 0 <= src < len(rows):
            it = rows.pop(src)
            rows.insert(min(max(dst, 0), len(rows)), it)
            self.db.execute(
                "DELETE FROM playlist_items WHERE playlist_id=?",
                (pid,))
            for o, it2 in enumerate(rows):
                self.db.execute(
                    "INSERT INTO playlist_items(playlist_id,ord,"
                    "item_json) VALUES(?,?,?)",
                    (pid, o, json.dumps(it2, ensure_ascii=False)))
            self.db.commit()

    def count_albums(self) -> int:
        return self.db.execute(
            "SELECT COUNT(*) c FROM albums").fetchone()["c"]

    def relink_playlists(
        self, old_root: str | None = None
    ) -> tuple[int, int]:
        """Relink persisted playlist items to the currently indexed tracks
        after a Music Folder move or full rescan (v1.6.1).

        Matching order for each local track item:
          1. Already valid (same track_id + file_path + start_sample) -> keep
          2. Exact normalized path match in current tracks
          3. Full relative path match (old_root -> current music_root),
             keeping same-title 16bit/24bit editions strictly separate
          4. Cross-OS path suffix fallback (tail 3 -> tail 2 -> tail 1)
             with track/sample/format scoring
        Streams (http/https), Audio CDs (cd:), and unmatched items are
        preserved untouched so moving folders never destroys playlists.
        Returns (updated_count, checked_count).
        """
        pl_rows = self.db.execute(
            "SELECT id, item_json FROM playlist_items ORDER BY id"
        ).fetchall()
        if not pl_rows:
            return (0, 0)
        tr_rows = self.db.execute(
            "SELECT t.*, a.title AS album FROM tracks t "
            "LEFT JOIN albums a ON a.id = t.album_id "
            "ORDER BY t.album_id, t.number"
        ).fetchall()
        if not tr_rows:
            return (0, 0)

        prev_root = _norm_posix(old_root) if old_root else ""
        if not prev_root:
            pr = self.db.execute(
                "SELECT v FROM meta WHERE k='prev_music_root'"
            ).fetchone()
            if pr and pr["v"]:
                prev_root = _norm_posix(pr["v"])
        prev_cf = prev_root.rstrip("/").casefold() if prev_root else ""
        cur_cf = (self._music_root.rstrip("/").casefold()
                  if self._music_root else "")

        def _parts(p: str) -> tuple[str, ...]:
            norm = _norm_posix(p)
            return tuple(seg.casefold() for seg in norm.split("/") if seg)

        by_id: dict[int, sqlite3.Row] = {}
        by_norm: dict[str, list[sqlite3.Row]] = {}
        by_rel: dict[str, list[sqlite3.Row]] = {}
        by_tail3: dict[tuple[str, ...], list[sqlite3.Row]] = {}
        by_tail2: dict[tuple[str, ...], list[sqlite3.Row]] = {}
        by_tail1: dict[str, list[sqlite3.Row]] = {}
        for r in tr_rows:
            by_id[int(r["id"])] = r
            fp = _norm_posix(str(r["file_path"] or ""))
            if not fp:
                continue
            fp_cf = fp.casefold()
            by_norm.setdefault(fp_cf, []).append(r)
            if cur_cf and fp_cf.startswith(cur_cf + "/"):
                by_rel.setdefault(fp_cf[len(cur_cf) + 1:], []).append(r)
            pts = _parts(fp)
            if len(pts) >= 3:
                by_tail3.setdefault(pts[-3:], []).append(r)
            if len(pts) >= 2:
                by_tail2.setdefault(pts[-2:], []).append(r)
            if pts:
                by_tail1.setdefault(pts[-1], []).append(r)

        def _pick(cands: list[sqlite3.Row], d: dict) -> sqlite3.Row:
            if len(cands) == 1:
                return cands[0]
            want_s0 = int(d.get("start_sample") or 0)
            want_s1 = int(d.get("end_sample") or 0)
            want_num = int(d.get("number") or 0)
            want_t = str(d.get("title") or "").strip().casefold()
            want_a = str(d.get("performer") or "").strip().casefold()
            want_alb = str(d.get("album") or "").strip().casefold()
            fmt_d = d.get("fmt") if isinstance(d.get("fmt"), dict) else {}
            want_bits = int(d.get("bits") or fmt_d.get("bits") or 0)
            want_rate = int(d.get("rate") or fmt_d.get("rate") or 0)
            best, best_sc = cands[0], -10**9
            for c in cands:
                sc = 0
                if int(c["start_sample"] or 0) == want_s0:
                    sc += 1000
                if int(c["end_sample"] or 0) == want_s1:
                    sc += 200
                if want_num and int(c["number"] or 0) == want_num:
                    sc += 120
                if want_t and str(c["title"] or "").strip().casefold() == want_t:
                    sc += 150
                if want_a and str(c["performer"] or "").strip().casefold() == want_a:
                    sc += 60
                if want_alb and str(c["album"] or "").strip().casefold() == want_alb:
                    sc += 60
                if want_bits and int(c["bits"] or 0) == want_bits:
                    sc += 50
                if want_rate and int(c["rate"] or 0) == want_rate:
                    sc += 50
                if sc > best_sc:
                    best, best_sc = c, sc
            return best

        updated = 0
        checked = 0
        for pr_row in pl_rows:
            try:
                d = json.loads(pr_row["item_json"])
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            raw_fp = str(d.get("file_path") or "")
            if not raw_fp or "://" in raw_fp or raw_fp.startswith("cd:"):
                continue
            checked += 1
            norm_fp = _norm_posix(raw_fp)
            fp_cf = norm_fp.casefold()
            tid = int(d.get("track_id") or 0)
            s0 = int(d.get("start_sample") or 0)
            existing = by_id.get(tid)
            if (existing is not None
                    and _norm_posix(str(existing["file_path"] or "")).casefold() == fp_cf
                    and int(existing["start_sample"] or 0) == s0):
                continue

            cands: list[sqlite3.Row] = []
            # 1. Exact path match (e.g. rescan reassigned track ids)
            cands = by_norm.get(fp_cf, [])
            # 2. Relative path from previous music_root -> current music_root
            if not cands and prev_cf and cur_cf:
                if fp_cf.startswith(prev_cf + "/"):
                    rel = fp_cf[len(prev_cf) + 1:]
                    cands = by_rel.get(rel, [])
            # 3. Cross-OS suffix fallback
            if not cands:
                pts = _parts(norm_fp)
                if len(pts) >= 3:
                    cands = by_tail3.get(pts[-3:], [])
                if not cands and len(pts) >= 2:
                    cands = by_tail2.get(pts[-2:], [])
                if not cands and pts:
                    cands = by_tail1.get(pts[-1], [])
            if not cands:
                continue

            matched = _pick(cands, d)
            new_dict = row_to_ref(matched).ref_json()
            new_json = json.dumps(new_dict, ensure_ascii=False)
            if new_json != pr_row["item_json"]:
                self.db.execute(
                    "UPDATE playlist_items SET item_json=? WHERE id=?",
                    (new_json, pr_row["id"]))
                updated += 1
        if updated:
            self.db.commit()
        return (updated, checked)

    def export_playlist_m3u8(self, playlist_id: int,
                             output_path: str) -> int:
        """Audirvana / foobar2000 compatible extended M3U8.

        UTF-8 (no BOM); first line `#EXTM3U`; per track a
        `#EXTINF:<int seconds>,<artist> - <title>` line followed by
        the ABSOLUTE file path. Image-type CUE albums store several
        tracks pointing at the SAME WAV: the #EXTINF line is kept
        per track (title/artist/duration info), but a file-path
        line is only written when it differs from the one written
        before — consecutive duplicates never occur. Returns the
        number of #EXTINF entries emitted."""
        items = self.playlist_items(playlist_id)
        lines = ["#EXTM3U"]
        entries = 0
        last_path = None
        for it in items:
            path = it.get("file_path") or ""
            if not path:
                continue
            try:
                dur = int(round(float(it.get("duration") or 0)))
            except (TypeError, ValueError):
                dur = 0
            dur = max(0, dur)
            artist = str(it.get("performer") or "").strip()
            title = str(it.get("title") or "").strip()
            label = f"{artist} - {title}" if artist else title
            lines.append(f"#EXTINF:{dur},{label}")
            # URLs / pseudo paths (http://…, cd:…) pass through
            # UNCHANGED: os.path.abspath turns "http://h:8765/x.wav"
            # into "<cwd>/http:/h:8765/x.wav" — a broken entry.
            # v1.1.0: "cd:…" pseudo paths carry NO "://" — they were
            # abspath()'d into junk; keep every cd: path verbatim.
            if "://" in path or path.startswith("cd:"):
                ap = path
            else:
                ap = os.path.abspath(path)
            if ap != last_path:
                lines.append(ap)
                last_path = ap
            entries += 1
        import tempfile
        out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
        os.makedirs(out_dir, exist_ok=True)
        fd = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="\n", dir=out_dir,
            prefix=".m3u8-", suffix=".tmp", delete=False)
        try:
            with fd:
                fd.write("\n".join(lines) + "\n")
                fd.flush()
                os.fsync(fd.fileno())
            os.replace(fd.name, output_path)
        except BaseException:
            try:
                os.unlink(fd.name)
            except OSError:
                pass
            raise
        return entries

    def import_playlist_m3u8(
        self, m3u_path: str, name: str | None = None
    ) -> tuple[int, int, int]:
        """Import an .m3u8 / .m3u playlist into a new DB playlist.

        - Decodes UTF-8 (with or without BOM), falling back to CP932.
        - Supports Pure Player's image-CUE export format where consecutive
          tracks share one WAV path (multiple #EXTINF lines reusing the
          previous path).
        - Resolves tracks in 4 stages:
            1) Exact path match in library.db
            2) Cross-OS suffix match (Artist/Album/File -> Album/File ->
               File) so Linux <-> macOS playlists migrate seamlessly
            3) Existing local audio file outside library.db (tag probe)
            4) HTTP(S) stream URL
        Returns (playlist_id, imported_count, skipped_count).
        """
        from urllib.parse import unquote, urlparse

        with open(m3u_path, "rb") as fh:
            raw = fh.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp932", errors="replace")

        def _parse_extinf(line: str) -> dict:
            body = line.split(":", 1)[1].strip() if ":" in line else ""
            dur_s, _, rest = body.partition(",")
            try:
                dur = max(0.0, float(dur_s.strip()))
            except ValueError:
                dur = 0.0
            rest = rest.strip()
            if " - " in rest:
                art, tit = rest.split(" - ", 1)
                return {"dur": dur, "artist": art.strip(), "title": tit.strip()}
            return {"dur": dur, "artist": "", "title": rest}

        # Parse entries (supporting consecutive #EXTINF for image CUEs)
        m3u_dir = os.path.dirname(os.path.abspath(m3u_path))
        entries: list[tuple[str, dict | None]] = []
        pending_info: dict | None = None
        last_path: str = ""
        for raw_ln in text.splitlines():
            ln = raw_ln.strip()
            if not ln:
                continue
            if ln.upper().startswith("#EXTINF:"):
                if pending_info is not None and last_path:
                    # Previous #EXTINF had no separate path line (image-CUE continuation)
                    entries.append((last_path, pending_info))
                pending_info = _parse_extinf(ln)
                continue
            if ln.startswith("#"):
                continue
            p = ln
            if p.lower().startswith("file://"):
                parsed = urlparse(p)
                p = unquote(parsed.path)
            elif "://" not in p and not p.startswith("cd:"):
                if not os.path.isabs(p) and not (len(p) >= 2 and p[1] == ":"):
                    p = os.path.normpath(os.path.join(m3u_dir, p))
            entries.append((p, pending_info))
            last_path = p
            pending_info = None
        if pending_info is not None and last_path:
            entries.append((last_path, pending_info))

        # Build DB lookup indexes once (exact + cross-OS suffix tables)
        def _parts(p: str) -> tuple[str, ...]:
            norm = p.replace("\\", "/")
            return tuple(seg.lower() for seg in norm.split("/") if seg)

        all_rows = self.db.execute(
            "SELECT t.*, a.title AS album FROM tracks t "
            "LEFT JOIN albums a ON a.id = t.album_id "
            "ORDER BY t.album_id, t.number"
        ).fetchall()
        by_exact: dict[str, list] = {}
        by_tail3: dict[tuple[str, ...], list] = {}
        by_tail2: dict[tuple[str, ...], list] = {}
        by_tail1: dict[str, list] = {}
        for r in all_rows:
            fp = str(r["file_path"] or "")
            if not fp:
                continue
            by_exact.setdefault(fp, []).append(r)
            rp = os.path.realpath(fp) if os.path.isabs(fp) else fp
            if rp != fp:
                by_exact.setdefault(rp, []).append(r)
            pts = _parts(fp)
            if len(pts) >= 3:
                by_tail3.setdefault(pts[-3:], []).append(r)
            if len(pts) >= 2:
                by_tail2.setdefault(pts[-2:], []).append(r)
            if pts:
                by_tail1.setdefault(pts[-1], []).append(r)

        def _pick_best(cands: list, info: dict | None, used_ids: set[int]):
            if not cands:
                return None
            if len(cands) == 1:
                return cands[0]
            if not info:
                for c in cands:
                    if int(c["id"]) not in used_ids:
                        return c
                return cands[0]
            want_t = (info.get("title") or "").strip().lower()
            want_a = (info.get("artist") or "").strip().lower()
            want_d = float(info.get("dur") or 0.0)
            best, best_score = cands[0], -10**9
            for c in cands:
                sc = 0
                ct = str(c["title"] or "").strip().lower()
                ca = str(c["performer"] or "").strip().lower()
                cd = float(c["duration"] or 0.0)
                if want_t and ct == want_t:
                    sc += 100
                elif want_t and (want_t in ct or ct in want_t):
                    sc += 40
                if want_a and ca == want_a:
                    sc += 30
                elif want_a and (want_a in ca or ca in want_a):
                    sc += 10
                if want_d > 0 and cd > 0:
                    diff = abs(cd - want_d)
                    if diff <= 2.0:
                        sc += 25
                    elif diff <= 5.0:
                        sc += 10
                    else:
                        sc -= min(30, int(diff))
                if int(c["id"]) not in used_ids:
                    sc += 5
                if sc > best_score:
                    best, best_score = c, sc
            return best

        def _local_fallback(path: str, info: dict | None) -> dict | None:
            if not os.path.isfile(path):
                return None
            ext = os.path.splitext(path)[1].lower()
            kind = ext.lstrip(".") or "wav"
            try:
                fmt = fmt_from_probe(path)
                if not fmt.kind or fmt.kind == "unknown":
                    fmt.kind = kind
            except Exception:
                fmt = FormatInfo(
                    kind=kind, duration=float((info or {}).get("dur") or 0.0))
            dur = float(fmt.duration or 0.0)
            if dur <= 0.0 and fmt.rate > 0:
                total = sample_count(path, fmt)
                if total > 0:
                    dur = total / float(fmt.rate)
            if dur <= 0.0:
                dur = float((info or {}).get("dur") or 0.0)
            fmt.duration = dur
            tags = tagging.read_tags(path)
            base_name = os.path.basename(path)
            _fn_disc, fn_num = _parse_filename_disc_track(base_name)
            tag_num = _parse_pos_int(tags.get("TRCK"))
            num = (tag_num if tag_num is not None
                   else (fn_num if fn_num is not None else 0))
            title = (str(tags.get("TIT2") or "").strip()
                     or (info or {}).get("title")
                     or os.path.splitext(base_name)[0])
            artist = (str(tags.get("TPE1") or "").strip()
                      or (info or {}).get("artist") or "")
            album = (str(tags.get("TALB") or "").strip()
                     or os.path.basename(os.path.dirname(path)))
            from pure_player.core.models import TrackRef
            ref = TrackRef(
                track_id=0, album_id=0, number=num,
                title=title, performer=artist, album=album,
                file_path=os.path.abspath(path),
                duration=dur,
                fmt=fmt, is_image=0,
            )
            return ref.ref_json()

        items_out: list[dict] = []
        used_ids: set[int] = set()
        skipped = 0

        for path, info in entries:
            if path.lower().startswith(("http://", "https://")):
                from pure_player.core.models import TrackRef
                ref = TrackRef(
                    track_id=0, album_id=0, number=0,
                    title=(info or {}).get("title") or path,
                    performer=(info or {}).get("artist") or "",
                    album="Internet Radio",
                    file_path=path,
                    duration=float((info or {}).get("dur") or 0.0),
                    fmt=FormatInfo(kind="radio"),
                )
                items_out.append(ref.ref_json())
                continue

            # 1) Exact path match
            cands = by_exact.get(path)
            if not cands and os.path.isabs(path):
                cands = by_exact.get(os.path.realpath(path))
            # 2) Cross-OS suffix match (Artist/Album/File -> Album/File -> File)
            if not cands:
                pts = _parts(path)
                if len(pts) >= 3:
                    cands = by_tail3.get(pts[-3:])
                if not cands and len(pts) >= 2:
                    cands = by_tail2.get(pts[-2:])
                if not cands and pts:
                    t1 = by_tail1.get(pts[-1]) or []
                    if len(t1) == 1:
                        cands = t1
                    elif t1 and info and info.get("title"):
                        wt = info["title"].strip().lower()
                        filtered = [
                            r for r in t1
                            if str(r["title"] or "").strip().lower() == wt
                        ]
                        cands = filtered or None
            if cands:
                chosen = _pick_best(cands, info, used_ids)
                if chosen is not None:
                    used_ids.add(int(chosen["id"]))
                    items_out.append(row_to_ref(chosen).ref_json())
                    continue
            # 3) Local file outside library.db
            local_item = _local_fallback(path, info)
            if local_item is not None:
                items_out.append(local_item)
            else:
                skipped += 1

        # Unique playlist name
        base_name = (name or "").strip() or (
            os.path.splitext(os.path.basename(m3u_path))[0].strip()
            or "Imported Playlist"
        )
        existing = {p["name"] for p in self.list_playlists()}
        final_name = base_name
        idx = 2
        while final_name in existing:
            final_name = f"{base_name} ({idx})"
            idx += 1

        pid = self.create_playlist(final_name)
        if items_out:
            self.add_items(pid, items_out)
        return pid, len(items_out), skipped


def row_to_ref(row, album_title: str = "") -> object:
    """DB row → TrackRef (shared by player, playlists, UI).

    Accepts plain `tracks` rows and `track_row()` joins (which carry
    an `album` alias column)."""
    from pure_player.core.models import TrackRef

    def col(name, default=""):
        try:
            v = row[name]
            return default if v is None else v
        except (IndexError, KeyError):
            return default

    fmt = FormatInfo(kind=col("kind"), rate=col("rate", 0),
                     bits=col("bits", 0),
                     channels=col("channels", 0),
                     dsd_rate=col("dsd_rate", 0),
                     bitrate_kbps=col("bitrate_kbps", 0),
                     duration=col("duration", 0.0))
    return TrackRef(
        track_id=col("id", 0), album_id=col("album_id", 0),
        number=col("number", 0), title=col("title"),
        performer=col("performer"),
        album=col("album") or album_title,
        file_path=col("file_path"),
            start_sample=col("start_sample", 0),
            end_sample=col("end_sample", 0),
            duration=col("duration", 0.0),
            fmt=fmt, is_image=col("is_image", 0))


def _format_group(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower().lstrip(".")
    return ext or "other"


def _parse_pos_int(raw) -> int | None:
    """Parse a positive integer from ID3/Vorbis/MP4 tag text such as
    '3', '03', '3/12', or ' 05 / 10 '. Returns None on 0 or non-numeric."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    head = s.split("/", 1)[0].strip()
    m = re.match(r"^(\d+)$", head)
    if not m:
        return None
    val = int(m.group(1))
    return val if val > 0 else None


def _parse_filename_disc_track(basename: str) -> tuple[int, int | None]:
    """Extract (disc, track) from a filename prefix.
    Supports '1-02 Title.mp3' -> (1, 2) and '02 Title.mp3' -> (0, 2)."""
    stem = os.path.splitext(basename or "")[0]
    m = re.match(r"^(\d{1,2})-(\d{1,3})(?:[.\s_-]|$)", stem)
    if m:
        d_val, t_val = int(m.group(1)), int(m.group(2))
        if t_val > 0:
            return (d_val if d_val > 0 else 0, t_val)
    m = re.match(r"^(\d+)[.\s_-]", basename or "")
    if m:
        t_val = int(m.group(1))
        return (0, t_val if t_val > 0 else None)
    return (0, None)


def _fmt_badge(f: FormatInfo) -> str:
    if f.is_dsd:
        return dsd_name(f.dsd_rate)
    if f.bits > 0:
        return pcm_text(f.bits, f.rate)
    kind_u = (f.kind or "").upper()
    if f.bitrate_kbps and f.rate:
        return f"{kind_u} {f.bitrate_kbps}kbps/{rate_text(f.rate)}"
    if f.rate:
        return f"{kind_u} / {rate_text(f.rate)}" if kind_u else rate_text(f.rate)
    return kind_u or "?"


def sample_count(path: str, fmt: FormatInfo) -> int:
    if fmt.kind == "wav":
        try:
            for _cid, size, _fh in riff_wav._chunks(path):
                if _cid == b"data":
                    bps = max(fmt.channels * fmt.bits // 8, 1)
                    return size // bps
        except Exception:
            return 0
    if fmt.rate and fmt.duration:
        return int(fmt.duration * fmt.rate)
    return 0
