"""pure-player-daemon: background System Capture service.

Keeps the `Pure Player` virtual sink alive under `systemd --user`,
monitors incoming audio level (pw-record on the sink monitor) and
optionally runs the 64-bit EQ loopback.  The GUI's System Capture
panel installs/enables this unit.
"""
from __future__ import annotations

import argparse
import signal
import sys
import time

from pure_player.core import capture


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pure-player-daemon")
    ap.add_argument("--once", action="store_true",
                    help="ensure sink, report, exit")
    ap.add_argument("--sink-off", action="store_true",
                    help="remove the virtual sink and exit")
    args = ap.parse_args(argv)

    if args.sink_off:
        capture.remove_sink()
        print("Pure Player sink removed")
        return 0

    # batch4: only remove the sink at exit if THIS process created
    # it — the sink may already be alive because the GUI created it
    # (or another daemon owns it), and unconditionally deleting it
    # silently killed the working desktop "Pure Player" device (e.g.
    # a one-shot `--once` health check).
    preexisting = capture.sink_loaded()
    ok = capture.ensure_sink()
    print(f"Pure Player sink: {'ON' if ok else 'FAILED'}")
    if args.once:
        print(f"default sink = {capture.default_sink()}")
        if ok and not preexisting:
            capture.remove_sink()
        return 0 if ok else 1

    meter = capture.LevelMeter()
    meter.start()
    stop = {"v": False}

    def _bye(_sig, _frm):
        stop["v"] = True

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGINT, _bye)
    try:
        while not stop["v"]:
            if not capture.sink_loaded():
                capture.ensure_sink()
            lvl = meter.level
            if lvl > 0.001:
                print(f"level rms={lvl:.4f}", flush=True)
            time.sleep(1.0)
    finally:
        meter.stop()
        if ok and not preexisting:
            capture.remove_sink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
