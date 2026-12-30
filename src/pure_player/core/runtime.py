"""Runtime environment & resource path resolution (dev vs frozen .app).

Unifies how Pure Player locates native macOS binaries
(libcoreaudio_bridge.dylib, pure-audio-engine, libmacos_nowplaying.dylib),
image assets, build metadata, and external CLI tools (ffmpeg/ffprobe)
across:
  - standard source / ``uv run`` execution (Linux & macOS)
  - PyInstaller ``--onedir`` standalone macOS ``Pure Player.app`` bundles
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
from pathlib import Path

APP_BUNDLE_NAME = "Pure Player.app"
DEFAULT_MAC_INSTALL_PATH = f"/Applications/{APP_BUNDLE_NAME}"
_MAC_APP_RE = re.compile(r"^(.+?\.app)/Contents/MacOS/")


def is_frozen() -> bool:
    """True when running inside a PyInstaller standalone bundle."""
    return bool(getattr(sys, "frozen", False))


def meipass() -> Path | None:
    """Return PyInstaller's unpacked bundle root when frozen."""
    raw = getattr(sys, "_MEIPASS", None)
    return Path(raw) if raw else None


def repo_root() -> Path:
    """Project repository root in development mode."""
    return Path(__file__).resolve().parents[3]


def native_binary_path(filename: str) -> Path:
    """Resolve a macOS native binary inside dev tree or frozen .app."""
    candidates: list[Path] = []
    mp = meipass()
    if is_frozen():
        if mp is not None:
            candidates.append(
                mp / "pure_player" / "core" / "backends" / "native" / filename
            )
            candidates.append(mp / "native" / filename)
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / filename)
        candidates.append(exe_dir.parent / "Resources" / "native" / filename)
    dev_path = Path(__file__).resolve().parent / "backends" / "native" / filename
    candidates.append(dev_path)
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def asset_path(filename: str) -> Path:
    """Resolve an image/icon asset inside dev tree or frozen .app."""
    candidates: list[Path] = []
    mp = meipass()
    if is_frozen():
        if mp is not None:
            candidates.append(mp / "assets" / filename)
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir.parent / "Resources" / "assets" / filename)
        candidates.append(exe_dir.parent / "Resources" / filename)
    candidates.append(repo_root() / "assets" / filename)
    for cand in candidates:
        if cand.exists():
            return cand
    return candidates[0]


def read_build_meta() -> dict:
    """Read optional build-meta.json embedded during standalone packaging."""
    candidates: list[Path] = []
    mp = meipass()
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir.parent / "Resources" / "build-meta.json")
        if mp is not None:
            candidates.append(mp / "build-meta.json")
    candidates.append(repo_root() / "dist" / "build-meta.json")
    for cand in candidates:
        try:
            if cand.is_file():
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError):
            continue
    return {}


def resolve_install_app_path() -> str | None:
    """Return the target .app bundle path to update on macOS (or None)."""
    if sys.platform != "darwin":
        return None
    if is_frozen():
        m = _MAC_APP_RE.match(str(Path(sys.executable).resolve()))
        if m:
            cand = m.group(1)
            is_translocated = (
                "/AppTranslocation/" in cand or cand.startswith("/Volumes/")
            )
            if not is_translocated:
                return cand
    return DEFAULT_MAC_INSTALL_PATH


def resolve_known_repo_path(saved_path: str = "") -> str | None:
    """Resolve local git repo path for local-build updates."""
    trimmed = (saved_path or "").strip()
    if trimmed:
        return os.path.expanduser(trimmed)
    meta = read_build_meta()
    meta_repo = str(meta.get("repoPath") or "").strip()
    if meta_repo:
        return os.path.expanduser(meta_repo)
    if not is_frozen():
        root = repo_root()
        if (root / "scripts" / "update-mac.sh").is_file():
            return str(root)
    return None


def ensure_macos_tool_path() -> None:
    """Prepend standard Homebrew & user bin dirs to PATH on macOS.

    Finder / Dock launches inherit a minimal PATH (/usr/bin:/bin), so
    ``ffmpeg`` / ``ffprobe`` installed via Homebrew would otherwise not be
    discovered by subprocess calls.
    """
    if sys.platform != "darwin":
        return
    extra = [
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
    ]
    cur = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    changed = False
    for d in reversed(extra):
        if os.path.isdir(d) and d not in cur:
            cur.insert(0, d)
            changed = True
    if changed:
        os.environ["PATH"] = os.pathsep.join(cur)


def has_ffmpeg() -> bool:
    """Return True if ``ffmpeg`` is available on PATH."""
    ensure_macos_tool_path()
    return shutil.which("ffmpeg") is not None


def ffmpeg_missing_message(feature: str = "") -> str:
    """Human-friendly guidance when an ffmpeg-dependent feature is used."""
    hint = (
        "brew install ffmpeg"
        if sys.platform == "darwin"
        else "sudo apt install ffmpeg"
    )
    prefix = f"{feature}には " if feature else ""
    return (
        f"{prefix}ffmpeg が必要です。"
        f"未導入のため再生できません（インストール: {hint}）。"
        "※ WAV / .cue / Audio CD は ffmpeg なしで動作します。"
    )
