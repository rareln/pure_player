#!/usr/bin/env python3
"""Visual-audit capture (docs/ai/TASK.md).

Launches ``pure-player --demo`` as a separate process once per
requested view x scale.  Each launch uses the app's own PP_GRAB
hook (Qt ``widget.grab()`` -- the project's canonical capture
path; spectacle/WM screenshots are not reliable on HiDPI), saves
``<view>_scale<scale>.png`` and finally writes ``audit_summary.json``
next to the images for a human or AI to audit.

Usage:
    uv run python scripts/capture_audit.py
    uv run python scripts/capture_audit.py --offscreen
    uv run python scripts/capture_audit.py --views albums,cover,eq \\
        --scales 100,200

Every target runs even if one fails; the exit code is non-zero if
any target failed (timeout, crash, or missing/0-byte/unreadable
PNG).  Co-existing with a running pure-player: ``--demo`` skips
the QLocalServer single-instance guard and keeps settings/library
in a throwaway temp dir, so there is no lock or DB contention.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "docs" / "ai" / "screenshots"

# Views accepted by the app's PP_VIEW / PP_QUEUE debug hooks.
# "albums" deliberately sends no PP_VIEW at all: the demo then
# lands on the album grid with the first album inline-expanded,
# which is the richest default shot.  "queue" is that same page
# plus the Play Queue drawer (PP_QUEUE=1).  eq_param/eq_graphic
# map to PP_VIEW=eq + PP_EQ=<mode>.
DEFAULT_VIEWS = ["albums", "artists", "recent", "playlist", "cover",
                 "eq", "radio", "capture", "cd", "queue"]
EQ_MODES = {"eq": "parametric", "eq_param": "parametric",
            "eq_graphic": "graphic"}
NO_VIEW_ENV = {"albums", "queue"}
VALID_VIEWS = set(DEFAULT_VIEWS) | set(EQ_MODES)
SCALES_ALLOWED = (100, 150, 200)
# Extra ms before the grab for pages that load over the network
# or probe devices (radio station list, CD drive).
EXTRA_WAIT_MS = {"radio": 6000}

_WARN_PAT = re.compile(
    r"(traceback|\bwarning\b|\berror\b|\bcritical\b|qt\.\w+|"
    r"qobject::|qfont:|audit:)",
    re.IGNORECASE,
)
MAX_WARNINGS = 40
MAX_LINE = 300


def _split(text: str | None) -> list[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="capture_audit.py",
        description="Screenshot-audit pure-player views via PP_GRAB")
    ap.add_argument("--views", default=None,
                    help="comma separated views; default: "
                         + ",".join(DEFAULT_VIEWS)
                         + " (valid: " + ",".join(sorted(VALID_VIEWS))
                         + ")")
    ap.add_argument("--scales", default="100",
                    help="comma separated UI scales "
                         f"({'/'.join(map(str, SCALES_ALLOWED))})")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--timeout", type=int, default=30,
                    help="seconds per app launch (start -> grab)")
    ap.add_argument("--offscreen", action="store_true",
                    help="force QT_QPA_PLATFORM=offscreen instead "
                         "of xcb (DISPLAY :0)")
    ns = ap.parse_args(argv)
    ns.views = _split(ns.views) or list(DEFAULT_VIEWS)
    bad = [v for v in ns.views if v not in VALID_VIEWS]
    if bad:
        ap.error(f"unknown view(s): {', '.join(bad)}")
    scales: list[int] = []
    for raw in _split(ns.scales) or ["100"]:
        try:
            scale = int(raw)
        except ValueError:
            ap.error(f"invalid scale: {raw!r}")
        if scale not in SCALES_ALLOWED:
            ap.error(f"scale must be one of {SCALES_ALLOWED}: {raw!r}")
        scales.append(scale)
    ns.scales = scales
    ns.out_dir = str(Path(ns.out_dir).expanduser().resolve())
    if ns.timeout < 5:
        ap.error("--timeout must be at least 5 seconds")
    return ns


def qt_env(offscreen: bool) -> dict[str, str]:
    """Qt platform for the child: xcb (DISPLAY :0 if unset) by
    default, offscreen only when explicitly requested."""
    env = dict(os.environ)
    if offscreen:
        env["QT_QPA_PLATFORM"] = "offscreen"
    else:
        env["QT_QPA_PLATFORM"] = "xcb"
        env.setdefault("DISPLAY", ":0")
    return env


def build_targets(views: list[str], scales: list[int]) -> list[dict]:
    return [{"view": view, "scale": scale}
            for scale in scales for view in views]


def target_env(base_env: dict[str, str], view: str,
               png: Path) -> dict[str, str]:
    env = dict(base_env)
    env["PP_GRAB"] = str(png)
    if view in NO_VIEW_ENV:
        if view == "queue":
            env["PP_QUEUE"] = "1"
    elif view in EQ_MODES:
        env["PP_VIEW"] = "eq"
        env["PP_EQ"] = EQ_MODES[view]
    else:
        env["PP_VIEW"] = view
    extra = EXTRA_WAIT_MS.get(view)
    if extra:
        env["PP_GRAB_MS"] = str(extra)
    return env


def app_cmd(scale: int | str) -> list[str]:
    return [sys.executable, "-m", "pure_player.app",
            "--demo", "--scale", str(scale)]


def run_command(cmd: list[str], env: dict[str, str],
                timeout: int) -> tuple[int, str, str]:
    """One app launch to completion. Injectable in capture_one for
    tests. Timeouts terminate first, then kill."""
    proc = subprocess.Popen(cmd, env=env, cwd=str(ROOT),
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
        return -1, out, (err or "") + f"\naudit: timed out after " \
                                      f"{timeout}s"


def png_size(path: Path) -> str | None:
    """'WxH' from the PNG IHDR; None for missing/0-byte/corrupt."""
    try:
        with path.open("rb") as fh:
            head = fh.read(24)
    except OSError:
        return None
    if (len(head) == 24 and head[:8] == b"\x89PNG\r\n\x1a\n"
            and head[12:16] == b"IHDR"):
        w, h = struct.unpack(">II", head[16:24])
        return f"{w}x{h}" if w > 0 and h > 0 else None
    return None


def extract_warnings(stderr: str) -> list[str]:
    """Traceback / Qt warning|error lines only, capped."""
    kept: list[str] = []
    for line in (stderr or "").splitlines():
        line = line.strip()
        if line and _WARN_PAT.search(line):
            kept.append(line[:MAX_LINE])
    return kept[:MAX_WARNINGS]


def capture_one(target: dict, out_dir: Path, base_env: dict[str, str],
                timeout: int, run=None) -> dict:
    run = run or run_command
    view, scale = target["view"], target["scale"]
    png = out_dir / f"{view}_scale{scale}.png"
    env = target_env(base_env, view, png)
    started = time.monotonic()
    rc, _out, err = run(app_cmd(scale), env, timeout)
    elapsed = round(time.monotonic() - started, 2)
    size = png_size(png)
    notes = extract_warnings(err or "")
    if rc != 0:
        notes.append(f"audit: app exited with code {rc}")
    if size is None:
        notes.append("audit: PNG missing, empty or unreadable")
    return {
        "view": view,
        "scale": scale,
        "image_path": str(png),
        "image_size": size,
        "return_code": rc,
        "elapsed_sec": elapsed,
        "stderr_warnings": notes,
        "status": "ok" if rc == 0 and size else "failed",
    }


def run(argv: list[str] | None = None) -> int:
    ns = parse_args(argv)
    out_dir = Path(ns.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base_env = qt_env(ns.offscreen)
    targets = build_targets(ns.views, ns.scales)
    total = len(targets)
    print(f"[audit] {total} target(s) -> {out_dir} "
          f"(platform={base_env.get('QT_QPA_PLATFORM')}, "
          f"timeout={ns.timeout}s)")
    results: list[dict] = []
    for i, target in enumerate(targets, 1):
        entry = capture_one(target, out_dir, base_env, ns.timeout)
        results.append(entry)
        print(f"[audit] {i}/{total} {entry['view']} "
              f"scale{entry['scale']}: {entry['status']} "
              f"(size={entry['image_size'] or 'none'}, "
              f"{entry['elapsed_sec']}s, rc={entry['return_code']})")
    ok = sum(1 for r in results if r["status"] == "ok")
    summary = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "platform": base_env.get("QT_QPA_PLATFORM"),
        "display": base_env.get("DISPLAY"),
        "offscreen": ns.offscreen,
        "app_cmd": " ".join(app_cmd("<scale>")),
        "out_dir": str(out_dir),
        "timeout_sec": ns.timeout,
        "total": total,
        "ok": ok,
        "failed": total - ok,
        "targets": results,
    }
    summary_path = out_dir / "audit_summary.json"
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")
    print(f"[audit] summary -> {summary_path} (ok={ok} "
          f"failed={total - ok})")
    return 0 if ok == total else 1


if __name__ == "__main__":
    raise SystemExit(run())
