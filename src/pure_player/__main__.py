"""Module entry point for ``python -m pure_player`` and PyInstaller builds."""
from __future__ import annotations

from pure_player.app import run

if __name__ == "__main__":
    raise SystemExit(run())
