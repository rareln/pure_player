"""Customizable global keyboard shortcuts (v1.6.8).

Defines all application shortcut actions, default key bindings, JA/EN
descriptions for the Settings -> Shortcuts tab, conflict resolution, and
JSON persistence inside ``settings.json["shortcuts"]``.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ShortcutDef:
    action_id: str
    default_key: str
    group: str          # "playback" | "view"
    label_ja: str
    label_en: str


SHORTCUT_DEFS: tuple[ShortcutDef, ...] = (
    # Left column: Playback & Audio (8 items)
    ShortcutDef("play_pause", "Space", "playback",
                "再生 / 一時停止", "Play / Pause"),
    ShortcutDef("stop", "S", "playback",
                "停止", "Stop"),
    ShortcutDef("prev_track", "Shift+Left", "playback",
                "前の曲", "Previous Track"),
    ShortcutDef("next_track", "Shift+Right", "playback",
                "次の曲", "Next Track"),
    ShortcutDef("seek_back", "Left", "playback",
                "5秒戻る", "Seek Backward (5s)"),
    ShortcutDef("seek_forward", "Right", "playback",
                "5秒進む", "Seek Forward (5s)"),
    ShortcutDef("vol_up", "Up", "playback",
                "音量を上げる (+5%)", "Volume Up (+5%)"),
    ShortcutDef("vol_down", "Down", "playback",
                "音量を下げる (-5%)", "Volume Down (-5%)"),
    # Right column: Mute, Views & Cover Theater (8 items)
    ShortcutDef("mute", "M", "view",
                "ミュート切替", "Mute Toggle"),
    ShortcutDef("view_library", "1", "view",
                "LIBRARY 画面", "Show Library"),
    ShortcutDef("view_cover", "2", "view",
                "COVER VIEW 画面", "Show Cover View"),
    ShortcutDef("view_eq", "3", "view",
                "EQUALIZER 画面", "Show Equalizer"),
    ShortcutDef("toggle_queue", "Q", "view",
                "Play Queue 開閉", "Toggle Play Queue"),
    ShortcutDef("toggle_fullscreen", "F", "view",
                "フルスクリーン切替", "Toggle Fullscreen"),
    ShortcutDef("cycle_visualizer", "V", "view",
                "ビジュアライザー切替", "Cycle Cover Visualizer"),
    ShortcutDef("open_settings", "Ctrl+,", "view",
                "設定画面を開く", "Open Settings"),
)

SHORTCUT_BY_ID: dict[str, ShortcutDef] = {
    d.action_id: d for d in SHORTCUT_DEFS
}


def default_shortcuts() -> dict[str, str]:
    return {d.action_id: d.default_key for d in SHORTCUT_DEFS}


def normalize_key(seq: str) -> str:
    """Normalize a key sequence string via QKeySequence when available."""
    raw = (seq or "").strip()
    if not raw:
        return ""
    try:
        from PySide6.QtGui import QKeySequence
        ks = QKeySequence(raw)
        if ks.isEmpty():
            return ""
        return ks.toString(QKeySequence.SequenceFormat.PortableText)
    except Exception:
        return raw


def load_shortcuts(settings) -> dict[str, str]:
    """Load persisted shortcut overrides merged over defaults, resolving
    any duplicate bindings so Qt QShortcuts never conflict ambiguously."""
    out = default_shortcuts()
    if settings is None:
        return out
    saved = settings.get("shortcuts")
    if isinstance(saved, dict):
        for d in SHORTCUT_DEFS:
            if d.action_id in saved:
                val = saved[d.action_id]
                norm = normalize_key(val) if isinstance(val, str) else ""
                if norm:
                    for other_id, existing in list(out.items()):
                        if (other_id != d.action_id
                                and normalize_key(existing) == norm):
                            out[other_id] = ""
                out[d.action_id] = norm
    return out


def save_shortcuts(settings, mapping: dict[str, str]) -> dict[str, str]:
    """Persist normalized shortcut map to settings and return the saved map."""
    clean: dict[str, str] = {}
    defaults = default_shortcuts()
    for d in SHORTCUT_DEFS:
        raw = mapping.get(d.action_id, defaults[d.action_id])
        clean[d.action_id] = normalize_key(str(raw or ""))
    if settings is not None:
        settings.set("shortcuts", clean)
    return clean


def assign_shortcut(mapping: dict[str, str], action_id: str,
                    new_seq: str) -> tuple[dict[str, str], str | None]:
    """Assign ``new_seq`` to ``action_id`` and clear any duplicate holder.

    Returns ``(updated_map, displaced_action_id_or_None)``.
    """
    updated = dict(mapping)
    if action_id not in SHORTCUT_BY_ID:
        return updated, None
    norm = normalize_key(new_seq)
    displaced: str | None = None
    if norm:
        for other_id, existing in list(updated.items()):
            if other_id != action_id and normalize_key(existing) == norm:
                updated[other_id] = ""
                displaced = other_id
    updated[action_id] = norm
    return updated, displaced
