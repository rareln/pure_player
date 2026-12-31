#!/usr/bin/env python3
"""Build the CoreAudio native bridge & isolated pure-audio-engine (macOS).

macOS 専用: clang で
  1. native/coreaudio_bridge.c -> native/libcoreaudio_bridge.dylib
  2. native/coreaudio_bridge.c + native/pure_audio_engine.c
     -> native/pure-audio-engine (v1.6.0 Phase B 独立純Cネイティブ再生プロセス)
の両方をビルドする。

macOS 以外で実行した場合は明確な案内を出して非ゼロで終了する。
``--verify`` はビルド直後に dylib の CDLL ロード＋ca_list_devices と、
pure-audio-engine 独立プロセスの PING＋LIST_DEVICES スモークテストを実行する。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE_DIR = ROOT / "src/pure_player/core/backends/native"
SRC = NATIVE_DIR / "coreaudio_bridge.c"
ENGINE_SRC = NATIVE_DIR / "pure_audio_engine.c"
NOWPLAYING_SRC = NATIVE_DIR / "macos_nowplaying.m"
OUT = NATIVE_DIR / "libcoreaudio_bridge.dylib"
ENGINE_OUT = NATIVE_DIR / "pure-audio-engine"
NOWPLAYING_OUT = NATIVE_DIR / "libmacos_nowplaying.dylib"

MACOS_MIN_VERSION = "13.0"
MIN_VER_FLAG = f"-mmacosx-version-min={MACOS_MIN_VERSION}"

COMMON_FRAMEWORKS = [
    "-framework", "CoreAudio",
    "-framework", "CoreFoundation",
    "-framework", "Foundation",
    "-framework", "IOKit",
    "-lobjc",
]

NOWPLAYING_CLANG_ARGS = [
    "clang", "-O2", "-Wall", "-Wextra", MIN_VER_FLAG,
    "-fobjc-arc", "-shared", "-fPIC",
    "-framework", "MediaPlayer",
    "-framework", "Foundation",
    "-framework", "AppKit",
]

CLANG_ARGS = [
    "clang", "-O3", "-Wall", "-Wextra", MIN_VER_FLAG,
    "-shared", "-fPIC", "-std=c11",
    *COMMON_FRAMEWORKS,
]

ENGINE_CLANG_ARGS = [
    "clang", "-O3", "-Wall", "-Wextra", MIN_VER_FLAG,
    "-std=c11",
    *COMMON_FRAMEWORKS,
]


def build() -> int:
    """clang -> libcoreaudio_bridge.dylib + pure-audio-engine."""
    cmd_lib = CLANG_ARGS + ["-o", str(OUT), str(SRC)]
    print("build dylib:", " ".join(cmd_lib))
    rc = subprocess.run(cmd_lib).returncode
    if rc != 0:
        return rc
    if ENGINE_SRC.exists():
        cmd_eng = ENGINE_CLANG_ARGS + [
            "-o", str(ENGINE_OUT), str(SRC), str(ENGINE_SRC)]
        print("build engine:", " ".join(cmd_eng))
        rc = subprocess.run(cmd_eng).returncode
        if rc != 0:
            return rc
        os.chmod(ENGINE_OUT, 0o755)
    if NOWPLAYING_SRC.exists():
        cmd_np = NOWPLAYING_CLANG_ARGS + [
            "-o", str(NOWPLAYING_OUT), str(NOWPLAYING_SRC)]
        print("build nowplaying:", " ".join(cmd_np))
        rc = subprocess.run(cmd_np).returncode
        if rc != 0:
            return rc
    return 0


def verify() -> int:
    """CDLL ロード + pure-audio-engine 独立プロセススモーク検証。"""
    try:
        lib = ctypes.CDLL(str(OUT))
    except OSError as exc:
        print(f"CDLL load failed: {exc}")
        return 1
    lib.ca_list_devices.argtypes = [ctypes.c_char_p, ctypes.c_int]
    lib.ca_list_devices.restype = ctypes.c_int
    lib.ca_last_error.restype = ctypes.c_char_p
    n = lib.ca_list_devices(None, 0)
    if n < 0:
        msg = lib.ca_last_error() or b""
        print(f"ca_list_devices -> {n}: "
              f"{msg.decode('utf-8', 'replace')}")
        return 1
    buf = ctypes.create_string_buffer(n + 1)
    if lib.ca_list_devices(buf, n + 1) != 0:
        print("ca_list_devices second call failed")
        return 1
    try:
        payload = json.loads(buf.value.decode("utf-8", "replace"))
    except ValueError as exc:
        print(f"device JSON unparsable: {exc}")
        return 1
    devices = payload.get("devices", [])
    print(f"dylib smoke OK: {len(devices)} output device(s)")
    for dev in devices:
        print(f"  - {dev.get('name')}  uid={dev.get('id')}  "
              f"ch={dev.get('channels')}  "
              f"default={dev.get('is_default')}")

    if ENGINE_OUT.exists():
        sys.path.insert(0, str(ROOT / "src"))
        from pure_player.core.backends.engine_client import (
            PureAudioEngineBridge,
        )
        eng = PureAudioEngineBridge(binary_path=ENGINE_OUT)
        try:
            pid = eng.ping()
            j = eng.list_devices_json()
            ep = json.loads(j or "{}")
            print(f"engine smoke OK: pid={pid}, "
                  f"{len(ep.get('devices', []))} output device(s)")
        except Exception as exc:
            print(f"engine smoke failed: {exc}")
            return 1
        finally:
            eng.shutdown()
    if NOWPLAYING_OUT.exists():
        try:
            nplib = ctypes.CDLL(str(NOWPLAYING_OUT))
            nplib.np_api_version.restype = ctypes.c_int
            ver = int(nplib.np_api_version())
            print(f"nowplaying smoke OK: api_version={ver}")
        except Exception as exc:
            print(f"nowplaying smoke failed: {exc}")
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="build libcoreaudio_bridge.dylib and pure-audio-engine (macOS only)")
    parser.add_argument(
        "--verify", action="store_true",
        help="ビルド直後に dylib と pure-audio-engine のスモークテストを実行する")
    args = parser.parse_args(argv)

    if sys.platform != "darwin":
        print(
            "coreaudio_bridge / pure-audio-engine は macOS 上でのみビルドできます。\n"
            f"このホストは {sys.platform} のため macOS ネイティブバイナリを作れません。\n"
            "Mac Studio 等の macOS 環境で次を実行してください:\n"
            "  python scripts/build_coreaudio_bridge.py --verify")
        return 1
    if not SRC.exists():
        print(f"source not found: {SRC}")
        return 1
    rc = build()
    if rc != 0:
        print(f"clang failed (exit {rc})")
        return rc
    print(f"built: {OUT}")
    if ENGINE_OUT.exists():
        print(f"built: {ENGINE_OUT}")
    if NOWPLAYING_OUT.exists():
        print(f"built: {NOWPLAYING_OUT}")
    if args.verify:
        return verify()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
