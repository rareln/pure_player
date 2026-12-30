"""Window geometry clamping & playback session persistence (atomic JSON).

Pure helpers live here so both window-state restoration (multi-monitor safe)
and optional playback-session resume are deterministically unit-testable
without touching audio backends or live displays.
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Any

from pure_player.core.models import TrackRef

Rect = tuple[int, int, int, int]  # (x, y, width, height)
MAX_SESSION_TRACKS = 2000


def _intersection_area(a: Rect, b: Rect) -> int:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0 = max(ax, bx)
    y0 = max(ay, by)
    x1 = min(ax + aw, bx + bw)
    y1 = min(ay + ah, by + bh)
    if x1 <= x0 or y1 <= y0:
        return 0
    return (x1 - x0) * (y1 - y0)


def clamp_window_rect(
    saved: dict[str, Any] | None,
    screens: list[Rect],
    *,
    min_w: int = 1280,
    min_h: int = 800,
) -> tuple[Rect, bool] | None:
    """Validate and clamp a saved window geometry against active displays.

    Returns ``((x, y, w, h), maximized)`` or ``None`` when ``saved`` is absent
    or invalid (caller falls back to default sizing).
    """
    if not isinstance(saved, dict):
        return None
    try:
        x = int(saved["x"])
        y = int(saved["y"])
        w = int(saved["w"])
        h = int(saved["h"])
    except (KeyError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    maximized = bool(saved.get("maximized", False))

    valid_screens = [
        (int(sx), int(sy), int(sw), int(sh))
        for sx, sy, sw, sh in (screens or ())
        if int(sw) > 0 and int(sh) > 0
    ]
    if not valid_screens:
        return ((x, y, max(min_w, w), max(min_h, h)), maximized)

    # Pick the screen with the largest overlap (fallback: primary screen[0]).
    req: Rect = (x, y, w, h)
    best = valid_screens[0]
    best_area = _intersection_area(req, best)
    for scr in valid_screens[1:]:
        area = _intersection_area(req, scr)
        if area > best_area:
            best = scr
            best_area = area

    sx, sy, sw, sh = best
    eff_min_w = min(min_w, sw)
    eff_min_h = min(min_h, sh)
    cw = max(eff_min_w, min(w, sw))
    ch = max(eff_min_h, min(h, sh))

    if best_area == 0:
        # Saved position is completely off-screen (e.g. unplugged monitor):
        # center safely inside the primary available area.
        cx = sx + max(0, (sw - cw) // 2)
        cy = sy + max(0, (sh - ch) // 2)
    else:
        cx = max(sx, min(x, sx + sw - cw))
        cy = max(sy, min(y, sy + sh - ch))
    return ((cx, cy, cw, ch), maximized)


def session_file_path(settings_path: str) -> str:
    """Return ``session.json`` path co-located with ``settings.json``."""
    base = os.path.dirname(os.path.expanduser(settings_path)) or "."
    return os.path.join(base, "session.json")


def _is_resumable_ref(ref: TrackRef) -> bool:
    fp = str(getattr(ref, "file_path", "") or "").strip()
    if not fp:
        return False
    if fp.startswith(("http://", "https://", "cd:")):
        return False
    kind = str(getattr(getattr(ref, "fmt", None), "kind", "") or "").lower()
    if kind in ("radio", "cdda"):
        return False
    return True


def save_session(
    path: str,
    queue: list[TrackRef],
    index: int,
    pos_sec: float,
) -> bool:
    """Atomically persist resumable local queue items, index, and position."""
    items: list[dict[str, Any]] = []
    mapped_idx = -1
    for i, ref in enumerate(queue[:MAX_SESSION_TRACKS]):
        if not _is_resumable_ref(ref):
            continue
        if i == index:
            mapped_idx = len(items)
        items.append(ref.ref_json())
    if not items:
        clear_session(path)
        return False
    if mapped_idx < 0:
        mapped_idx = 0
        pos_sec = 0.0
    try:
        pos_val = float(pos_sec or 0.0)
    except (TypeError, ValueError):
        pos_val = 0.0
    if not (pos_val == pos_val and pos_val != float("inf")
            and pos_val != float("-inf")):
        pos_val = 0.0
    payload = {
        "version": 1,
        "index": mapped_idx,
        "pos_sec": max(0.0, pos_val),
        "items": items,
    }
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=d, prefix=".session-",
        suffix=".tmp", delete=False)
    try:
        with fd:
            json.dump(payload, fd, ensure_ascii=False, indent=1,
                      allow_nan=False)
            fd.flush()
            os.fsync(fd.fileno())
        os.replace(fd.name, path)
        return True
    except Exception:
        try:
            os.unlink(fd.name)
        except OSError:
            pass
        return False


def clear_session(path: str) -> None:
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def load_session(
    path: str,
    *,
    verify_files: bool = True,
) -> tuple[list[TrackRef], int, float] | None:
    """Load saved session, skipping missing files and normalizing position.

    Returns ``(refs, index, pos_sec)`` or ``None`` if unavailable/empty.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    raw_items = raw.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        return None
    try:
        want_idx = int(raw.get("index", 0))
    except (TypeError, ValueError):
        want_idx = 0
    try:
        want_pos = max(0.0, float(raw.get("pos_sec", 0.0) or 0.0))
    except (TypeError, ValueError):
        want_pos = 0.0

    refs: list[TrackRef] = []
    mapped_idx = -1
    for i, entry in enumerate(raw_items[:MAX_SESSION_TRACKS]):
        if not isinstance(entry, dict):
            continue
        try:
            ref = TrackRef.from_json(entry)
        except (TypeError, ValueError):
            continue
        if not _is_resumable_ref(ref):
            continue
        if verify_files and not os.path.isfile(ref.file_path):
            continue
        if i == want_idx:
            mapped_idx = len(refs)
        refs.append(ref)
    if not refs:
        return None
    if mapped_idx < 0:
        mapped_idx = 0
        want_pos = 0.0
    cur = refs[mapped_idx]
    dur = float(getattr(cur, "duration", 0.0) or 0.0)
    # Near the very end of a normal-length track (< 3s remaining) or past
    # duration: restart cleanly from 0.0
    if dur > 0.0 and (want_pos >= dur or (dur > 10.0 and want_pos >= dur - 3.0)):
        want_pos = 0.0
    return (refs, mapped_idx, want_pos)
