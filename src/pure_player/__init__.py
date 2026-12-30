"""pure_player — bit-perfect library player (Pure 4部作の集大成)."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("pure-player")
except PackageNotFoundError:
    __version__ = "1.8.0"


def main() -> int:
    from pure_player.app import run

    return run()


__all__ = ["__version__", "main"]
