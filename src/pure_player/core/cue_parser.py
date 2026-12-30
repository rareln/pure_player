"""CUE sheet parser: image-type and multi-file, UTF-8(BOM)/CP932 chain.

Measured facts (AGENTS.md Step 0-①): 1,257 image / 8 multi-file,
INDEX 01 MM:SS:FF with 1 frame = 1/75 s, CRLF common, encodings
ASCII/UTF-8-BOM/CP932 — decode order utf-8-sig → utf-8 → cp932.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

ENCODINGS = ("utf-8-sig", "utf-8", "cp932")


def read_text(path: str) -> str:
    """Decode a .cue with the measured fallback chain; last resort
    utf-8+replace so no file ever fails to load."""
    with open(path, "rb") as f:
        raw = f.read()
    for enc in ENCODINGS:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


@dataclass
class CueTrack:
    number: int
    title: str = ""
    performer: str = ""
    index01: str = "00:00:00"
    isrc: str = ""
    file_index: int = 0          # which CueFile this track lives in

    def offset_frames(self) -> int:
        return hms_to_frames(self.index01)

    @staticmethod
    def offset_samples(index: str, rate: int) -> int:
        """MM:SS:FF → sample offset (1 frame = 1/75 s, measured rule)."""
        m = re.fullmatch(r"(\d+):(\d+):(\d+)", index.strip())
        if not m:
            return 0
        mm, ss, ff = (int(x) for x in m.groups())
        return (mm * 60 + ss) * rate + round(ff / 75 * rate)


@dataclass
class CueFile:
    name: str                    # as written in the FILE directive
    tracks: list[CueTrack] = field(default_factory=list)

    def resolve(self, directory: str) -> str | None:
        """Match the written name against the real directory listing
        (measured: 210/211 exact; fall back to case-insensitive, then
        caller-side image fallback)."""
        try:
            entries = os.listdir(directory)
        except OSError:
            return None
        if self.name in entries:
            return os.path.join(directory, self.name)
        low = {e.lower(): e for e in entries}
        hit = low.get(self.name.lower())
        return os.path.join(directory, hit) if hit else None


@dataclass
class CueSheet:
    performer: str = ""
    title: str = ""
    year: str = ""
    genre: str = ""
    files: list[CueFile] = field(default_factory=list)
    path: str = ""

    @property
    def is_multifile(self) -> bool:
        return len(self.files) > 1


def _unq(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return s[1:-1]
    return s


def hms_to_frames(hms: str) -> int:
    m = re.fullmatch(r"(\d+):(\d+):(\d+)", hms.strip())
    if not m:
        return 0
    mm, ss, ff = (int(x) for x in m.groups())
    return mm * 60 * 75 + ss * 75 + ff


def parse_cue(path: str) -> CueSheet:
    text = read_text(path)
    sheet = CueSheet(path=path)
    files: list[CueFile] = []
    cur_file_idx = -1
    cur_track: CueTrack | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        up = line.upper()
        if up.startswith("FILE "):
            m = re.match(r'(?i)FILE\s+"(.*?)"', line)
            if m:
                fname = m.group(1)
            else:
                parts = line.split(None, 2)
                if len(parts) < 2:
                    continue
                fname = parts[1]
            files.append(CueFile(name=fname))
            cur_file_idx = len(files) - 1
            cur_track = None
        elif up.startswith("TRACK "):
            if cur_file_idx < 0:
                files.append(CueFile(name=""))
                cur_file_idx = 0
            m = re.match(r"(?i)TRACK\s+(\d+)\s+(\S+)", line)
            if m and m.group(2).upper() != "AUDIO":
                cur_track = None
                continue
            num = int(m.group(1)) if m else len(
                files[cur_file_idx].tracks) + 1
            cur_track = CueTrack(number=num, file_index=cur_file_idx)
            files[cur_file_idx].tracks.append(cur_track)
        elif up.startswith("TITLE "):
            val = _unq(line[6:])
            if cur_track:
                cur_track.title = val
            else:
                sheet.title = val
        elif up.startswith("PERFORMER "):
            val = _unq(line[10:])
            if cur_track:
                cur_track.performer = val
            else:
                sheet.performer = val
        elif up.startswith("REM DATE "):
            m = re.search(r"\d{4}", line)
            if m and not cur_track:
                sheet.year = m.group(0)
        elif up.startswith("REM GENRE "):
            if not cur_track:
                sheet.genre = _unq(line[10:])
        elif up.startswith("INDEX 01"):
            if cur_track:
                cur_track.index01 = line[8:].strip().split()[0] \
                    if len(line) > 8 else "00:00:00"
        elif up.startswith("ISRC"):
            val = _unq(line[4:])
            if cur_track and not cur_track.isrc:
                cur_track.isrc = val
    sheet.files = files
    return sheet
