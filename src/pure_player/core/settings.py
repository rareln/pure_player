"""Persistent app settings (JSON in XDG config — user space only)."""
from __future__ import annotations

import json
import os
import tempfile
import threading


def _xdg_dir(var: str, fallback: str) -> str:
    """XDG directory with BOTH failure modes guarded (measured: a
    tool exported XDG_CONFIG_HOME="" and the app happily used the
    empty string → settings.json / library.db landed in a
    cwd-relative path): an empty value falls back, and a "~" is
    expanded (a literal "~/" directory must never appear)."""
    val = (os.environ.get(var) or "").strip()
    base = val or fallback
    return os.path.expanduser(base)


def config_dir() -> str:
    """Resolve the config directory at CALL time. Batch7 (measured):
    a tool/pytest session can set XDG_CONFIG_HOME only AFTER this
    module was first imported — a module-level constant then points
    at the wrong (and shared) tree, and e.g. EQ presets started
    accumulating across runs."""
    return os.path.join(_xdg_dir("XDG_CONFIG_HOME", "~/.config"),
                        "pure_player")


APP_DIR = config_dir()
DEFAULT_MUSIC = os.path.expanduser("~/Music")

_DEFAULTS = {
    "music_root": DEFAULT_MUSIC,
    "scale": "100",              # legacy (UI Scale fixed at 100%; ignored)
    "bold_ui": False,            # Text Visibility: True = bold main UI text
    "remember_window_geometry": True,  # Restore window size/pos/maximized on startup
    "window_geometry": None,     # {"x": int, "y": int, "w": int, "h": int, "maximized": bool}
    "cover_visualizer": "silk",  # COVER VIEW visualizer: silk | meter | bars | off
    "cover_fs_autohide": True,   # Auto-hide chrome after 3s in Cover fullscreen
    "resume_session": False,     # Restore last local queue & track position (paused/standby)
    "output_mode": "desktop",    # desktop | pure
    "view": "albums",
    "eq": None,                  # EQState json
    "cover_size": 190,
    "volume": 0.8,               # persisted across launches
    "last_scan_ts": 0,
    "daemon_unit": False,
    "auto_scan": True,
    "recent_days": 90,           # Recently Added 対象期間
    "priority_dac": "",          # 優先 ALSA デバイス id (""=auto)
    "pure_buffer_us": 500000,    # snd_pcm latency target (measured)
    "audio_cache_mb": 2048,      # RAM LRU MB (round 46 UI; 0=legacy auto)
    "cd_share": False,           # Audio CD HTTP share (round 51)
    "cd_port": 8765,             # share server port
    "cd_remotes": [],            # registered remote CD servers
    "cd_last": "",               # selected source (dev or url)
    "cd_read_speed": 0,          # 0=drive full speed (round 52:
                                 # -S forcing is ignored by USB BD
                                 # drives anyway — measured)
    "cd_verify": False,          # True = full cdparanoia read
                                 # verification (archive-grade);
                                 # False = fast -Z (byte-identical
                                 # on the measured drive)
    "dsd_mode": "pcm",           # pcm | dop (v1.5.0: DoP v1.1 on Pure Direct)
    "ca_io_buffer_frames": 0,    # CoreAudio HAL IO frames: 0=Auto-Max(<=4096), -1=OS default, or 512..4096
    "ca_rate_settle_ms": 200,    # clock-lock silence pre-roll after rate switch (ms)
    "pure_silence_mode": True,   # Pure Direct再生中にFFT/スペクトラム/不要タイマーを完全停止
    "ultra_silence_mode": False, # v1.6.0: Pure Direct再生中の経過時間/シークバー更新も完全停止(0起床/秒)
    "ca_isolated_engine": True,  # v1.6.0: macOS 純C独立再生プロセス(pure-audio-engine)を使用
    "preload_policy": "before_play",  # Pure Direct時: before_play(アルバム一括先読み) | track_only | background
    "opt_gc_pause": True,        # Pure Direct再生中のPython GC一時停止
    "capture_latency": 20000,    # engine.high-latency µs
    "mac_capture_input": "",     # macOS System Capture 仮想入力デバイス名
    "opt_rt": True,              # SysOptimizer sub-switches
    "optimize": True,            # SysOptimizer master switch
    "opt_mlock": True,
    "opt_baloo": True,
    "opt_caf": True,             # macOS のみ: 再生中の
                                 # caffeinate スリープ抑止
    "discogs_token": "",         # フェーズ1: 空=Discogs段は呼ばない
                                 # (後方互換: 既存JSONには無いキー)
    "settings_lang": "ja",       # v1.5.1: Settings dialog language ("ja" | "en")
    "updater_repo_path": "",     # v1.8.0: local repo path for scripts/update-mac.sh
    "radio_stream_col_widths": [],  # v1.6.0: Internet Radio STREAMS 手動列幅 (100%基準 px × 6)
}


class Settings:
    def __init__(self, path: str | None = None):
        self._lock = threading.RLock()
        self.path = (os.path.expanduser(path) if path
                     else os.path.join(config_dir(),
                                      "settings.json"))
        self.data = dict(_DEFAULTS)
        try:
            with open(self.path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    def get(self, key: str, default=None):
        with self._lock:
            return self.data.get(key, _DEFAULTS.get(key, default))

    def set(self, key: str, value) -> None:
        with self._lock:
            self.data[key] = value
            self.save()

    def delete(self, key: str) -> None:
        with self._lock:
            if key in self.data:
                self.data.pop(key, None)
                self.save()

    def save(self) -> None:
        """Atomic write: a temp file in the SAME directory + fsync +
        os.replace (thread-safe via RLock)."""
        with self._lock:
            snap = dict(self.data)
            d = os.path.dirname(self.path) or "."
            os.makedirs(d, exist_ok=True)
            fd = tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=d, prefix=".settings-",
                suffix=".tmp", delete=False)
            try:
                with fd:
                    json.dump(snap, fd, ensure_ascii=False, indent=1)
                    fd.flush()
                    os.fsync(fd.fileno())
                os.replace(fd.name, self.path)
            except BaseException:
                try:
                    os.unlink(fd.name)
                except OSError:
                    pass
                raise
