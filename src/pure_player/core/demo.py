"""--demo data: synthetic albums (image CUE + multi-file CUE + plain
WAV), a fake recent/old album, and one playlist — no DAC required."""
from __future__ import annotations

import os

import numpy as np

from pure_player.core import library_db
from pure_player.core import settings as st_mod

TONE = [261.63, 329.63, 392.0, 440.0, 523.25, 587.33]


def _write_wav(path: str, samples: np.ndarray, rate: int,
               bits: int) -> None:
    import pure_player.core.riff_wav as rw
    data = rw.bit_shift_to_s32(samples, bits)
    if bits == 16:
        payload = np.round(samples * 32767).astype("<i2").tobytes()
    elif bits == 24:
        q = np.round(np.clip(samples, -1, 1) * 8388607).astype("<i4")
        b = q.astype("<u4").view(np.uint8).reshape(-1, 4)[:, :3]
        payload = b.tobytes()
    else:
        payload = data.tobytes()
    hdr = (b"RIFF" + (36 + len(payload)).to_bytes(4, "little") +
           b"WAVEfmt " + (16).to_bytes(4, "little") +
           (1).to_bytes(2, "little") + (2).to_bytes(2, "little") +
           int(rate).to_bytes(4, "little") +
           int(rate * 2 * bits // 8).to_bytes(4, "little") +
           (2 * bits // 8).to_bytes(2, "little") +
           int(bits).to_bytes(2, "little") +
           b"data" + len(payload).to_bytes(4, "little"))
    with open(path, "wb") as fh:
        fh.write(hdr + payload)


def _sine(sec: float, f: float, rate: int, amp: float = 0.4):
    n = int(sec * rate)
    t = np.arange(n) / rate
    s = amp * np.sin(2 * np.pi * f * t)
    return np.stack([s, s], axis=1)


def _cover(path: str) -> None:
    from PySide6.QtGui import QColor, QImage, QPainter
    img = QImage(320, 320, QImage.Format.Format_RGB32)
    img.fill(QColor("#1F2229"))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setBrush(QColor("#D4A359"))
    p.setPen(QColor("#00000000"))
    p.drawEllipse(60, 60, 200, 200)
    p.setBrush(QColor("#121316"))
    p.drawEllipse(140, 140, 60, 60)
    p.end()
    img.save(path, "JPG", 92)


def build_demo_dir(root: str) -> str:
    """Create demo library under root; return its Music dir."""
    music = os.path.join(root, "Music")
    # 1) single-image CUE album with Japanese titles (UTF-8 BOM)
    d1 = os.path.join(music, "Pure Demo Artist", "Demo 統合アルバム")
    os.makedirs(d1, exist_ok=True)
    rate, bits = 44100, 24
    secs = [8.0, 6.0, 10.0]
    parts = []
    for i, sec in enumerate(secs):
        parts.append(_sine(sec, TONE[i % len(TONE)], rate, 0.5))
    img = np.concatenate(parts, axis=0)
    _write_wav(os.path.join(d1, "demo_image.wav"), img, rate, bits)
    off = 0
    cue = ["REM GENRE Jazz", 'PERFORMER "Pure Demo Artist"',
           'TITLE "Demo 統合アルバム"', 'FILE "demo_image.wav" WAVE']
    names = ["第一の夜 (Night One)", "第二の夜 (Night Two)",
             "終曲 — ギャップレス検証"]
    for i, sec in enumerate(secs):
        mm, ss = divmod(int(off), 60)
        cue.append(f"  TRACK {i + 1:02d} AUDIO")
        cue.append(f'    TITLE "{names[i]}"')
        cue.append('    PERFORMER "Pure Demo Artist"')
        cue.append(f"    INDEX 01 {mm:02d}:{ss:02d}:00")
        off += sec
    body = "\r\n".join(cue) + "\r\n"
    with open(os.path.join(d1, "demo.cue"), "wb") as fh:
        fh.write(b"\xef\xbb\xbf" + body.encode("utf-8"))
    _cover(os.path.join(d1, "cover.jpg"))
    # 2) multi-file CUE (per-track WAVs)
    d2 = os.path.join(music, "Pure Demo Quartet", "Multi File Album")
    os.makedirs(d2, exist_ok=True)
    lines = ['PERFORMER "Pure Demo Quartet"',
             'TITLE "Multi File Album"']
    for i in range(4):
        fn = f"0{i + 1}.track{i + 1}.wav"
        _write_wav(os.path.join(d2, fn),
                   _sine(5.0, TONE[(i + 2) % len(TONE)], 44100, 0.4),
                   44100, 16)
        lines.append(f'FILE "{fn}" WAVE')
        lines.append(f"  TRACK {i + 1:02d} AUDIO")
        lines.append(f'    TITLE "Track {i + 1} Multi"')
        lines.append('    PERFORMER "Pure Demo Quartet"')
        lines.append("    INDEX 01 00:00:00")
    with open(os.path.join(d2, "album.cue"), "w",
              encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    # 3) plain numbered WAVs (16-bit) — standalone album
    d3 = os.path.join(music, "Pure Demo Solo", "Live Takes")
    os.makedirs(d3, exist_ok=True)
    for i in range(3):
        _write_wav(os.path.join(d3, f"0{i + 1}.take{1}.wav"),
                   _sine(6.0, 200 + 80 * i, 44100, 0.3), 44100, 16)
    # 4) a "recent" album: backdate mtime beyond 90 days
    d4 = os.path.join(music, "Old Demo", "Archive Session")
    os.makedirs(d4, exist_ok=True)
    _write_wav(os.path.join(d4, "01.old take.wav"),
               _sine(7.0, 330.0, 44100, 0.3), 44100, 16)
    old = __import__("time").time() - 120 * 86400
    for f in os.listdir(d4):
        os.utime(os.path.join(d4, f), (old, old))
    _cover(os.path.join(d3, "Folder.jpg"))
    return music


def ensure_demo_playlists(db: library_db.LibraryDB) -> None:
    if db.list_playlists():
        return
    pid = db.create_playlist("Demo Evening")
    tr = db.db.execute(
        "SELECT t.id FROM tracks t JOIN albums a ON a.id=t.album_id"
        " ORDER BY t.id LIMIT 3").fetchall()
    items = []
    for r in tr:
        row = db.track_row(r["id"])
        items.append(library_db.row_to_ref(row).ref_json())
    db.add_items(pid, items)


def demo_settings(tmp_root: str) -> st_mod.Settings:
    s = st_mod.Settings(os.path.join(tmp_root, "settings.json"))
    return s
