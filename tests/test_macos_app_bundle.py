"""Phase 3A 軽量テスト: scripts/build_icons.py / build_macos_app.py.

検証範囲は TASK.md の受け入れ条件どおり:
①生成 master が 1024×1024・四隅完全透明(alpha==0)・中央不透明
  (alpha==255)・本体がキャンバスの約82〜84%（HIG 余白）、
②各サイズ PNG と .icns（icns コンテナ）が生成されること、
③.app バンドル = XML パース可能な Info.plist（キー群・pyproject
  由来バージョン）+ 実行可能ランチャー + Resources/AppIcon.icns、
④--dry-run が書き出さず 0 を返す（Linux でも同一ロジック）、
⑤アプリのウィンドウアイコン読み込み（QIcon）が壊れていないこと。
"""
from __future__ import annotations

import importlib.util
import plistlib
import shutil
import stat
import struct
import subprocess
import tomllib
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bi = _load_script("build_icons")
bm = _load_script("build_macos_app")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """全生成物を一時 dir へ一度だけ生成（モジュールスコープ）。"""
    out = tmp_path_factory.mktemp("phase3a_icons")
    return bi.generate_all(out)


# ----------------------------------------------------------------
# アイコン生成（受け入れ①）

def test_master_geometry_transparency_and_ratio(built):
    arr = bi.read_rgba(built["app_icon_master.png"])
    assert arr.shape == (1024, 1024, 4)
    a = arr[..., 3]
    for y, x in ((0, 0), (0, 1023), (1023, 0), (1023, 1023)):
        assert int(a[y, x]) == 0, f"corner ({x},{y}) not transparent"
    assert int(a[512, 512]) == 255, "center must be fully opaque"
    ys, xs = np.nonzero(a > 0)
    ratio = (xs.max() - xs.min() + 1) / 1024
    assert 0.82 <= ratio <= 0.84, f"body ratio {ratio:.3f} out of HIG"


def test_master_edges_are_antialiased_not_hard(built):
    """滑らかな角丸マスクの実測証跡: 境界帯に多階調 alpha がある。"""
    a = bi.read_rgba(built["app_icon_master.png"])[..., 3]
    ramp = np.unique(a[(a > 0) & (a < 255)])
    assert len(ramp) >= 16, "expected sub-pixel AA levels at edge"


def test_app_pngs_generated_at_expected_sizes(built):
    for name, size in bi.PNG_TARGETS:
        if name == "app_icon_master.png":
            continue
        arr = bi.read_rgba(built[name])
        assert arr.shape == (size, size, 4), name
        assert int(arr[..., 3][0, 0]) == 0


def test_icns_container(built):
    data = built["icns"].read_bytes()
    assert data[:4] == b"icns"
    total = struct.unpack(">I", data[4:8])[0]
    assert total == len(data)
    off = 8
    png_sizes: dict[str, tuple[int, int]] = {}
    chunks: list[str] = []
    while off < len(data):
        code = data[off:off + 4].decode("ascii", "replace")
        ln = struct.unpack(">I", data[off + 4:off + 8])[0]
        assert ln >= 8 and off + ln <= len(data)
        payload = data[off + 8:off + ln]
        chunks.append(code)
        if payload[:8] == b"\x89PNG\r\n\x1a\n":
            wh = struct.unpack(">II", payload[16:24])
            png_sizes[code] = wh
        off += ln
    assert off == len(data)
    # macOS iconutil writes Apple's canonical order/types (e.g. ic12/ic11/icp4/ic07..ic10);
    # the Linux pure-Python writer writes ICNS_TYPES directly. Both must include
    # standard PNG payloads up to 1024x1024.
    assert "ic10" in png_sizes and png_sizes["ic10"] == (1024, 1024)
    assert "ic09" in png_sizes and png_sizes["ic09"] == (512, 512)
    assert "ic08" in png_sizes and png_sizes["ic08"] == (256, 256)
    assert "ic07" in png_sizes and png_sizes["ic07"] == (128, 128)
    assert len(chunks) >= len(bi.ICNS_TYPES)


# ----------------------------------------------------------------
# macOS .app バンドル（受け入れ②）

def test_bundle_structure_and_plist(tmp_path, built):
    bundle = tmp_path / "Pure Player.app"
    bm.build_bundle(bundle, repo_root=Path("/opt/pure_player"),
                    icns=built["icns"])
    info = plistlib.loads(
        (bundle / "Contents" / "Info.plist").read_bytes())
    version = tomllib.loads(
        (ROOT / "pyproject.toml").read_text("utf-8"))["project"][
            "version"]
    assert info["CFBundleName"] == "Pure Player"
    assert info["CFBundleDisplayName"] == "Pure Player"
    assert info["CFBundleIdentifier"] == "com.pureplayer.app"
    assert info["CFBundleExecutable"] == bm.LAUNCHER
    assert info["CFBundleVersion"] == version
    assert info["CFBundleShortVersionString"] == version
    assert info["CFBundleIconFile"] == "AppIcon"
    assert info["NSHighResolutionCapable"] is True
    assert info["LSMinimumSystemVersion"] == "13.0"
    assert info["NSAppSleepDisabled"] is True

    lp = bundle / "Contents" / "MacOS" / bm.LAUNCHER
    assert lp.exists()
    assert lp.stat().st_mode & stat.S_IXUSR, "launcher not executable"
    text = lp.read_text("utf-8")
    assert text.startswith("#!")
    assert "/opt/pure_player" in text
    assert ".venv/bin/pure-player" in text
    assert "uv run pure-player" in text
    assert "Library/Logs/PurePlayer" in text

    icns = bundle / "Contents" / "Resources" / "AppIcon.icns"
    assert icns.read_bytes()[:4] == b"icns"


@pytest.mark.skipif(shutil.which("bash") is None,
                    reason="no bash for syntax check")
def test_launcher_is_valid_shell(tmp_path, built):
    bundle = tmp_path / "X.app"
    bm.build_bundle(bundle, icns=built["icns"])
    lp = bundle / "Contents" / "MacOS" / bm.LAUNCHER
    rc = subprocess.run(["bash", "-n", str(lp)]).returncode
    assert rc == 0


def test_dry_run_writes_nothing(tmp_path, capsys):
    out = tmp_path / "nothing-here"
    rc = bm.main(["--dry-run", "--out", str(out)])
    assert rc == 0
    assert not out.exists()
    assert "com.pureplayer.app" in capsys.readouterr().out


def test_read_version_matches_pyproject():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(
        "utf-8"))
    assert bm.read_version() == data["project"]["version"]


# ----------------------------------------------------------------
# アプリのウィンドウアイコン（受け入れ: 既存参照が壊れていない）

def _repo_icon_path() -> Path:
    """app.py が実際に使うパス（canonical な参照式のまま）。"""
    import pure_player.app as app_mod
    return Path(app_mod.PROJ_DIR) / "assets" / "pure_player.png"


# ----------------------------------------------------------------
# Phase 3B-2: Dock / Finder 起動でも ffmpeg / uv が解けるよう、
# ランチャー先頭で PATH を補完する（恒久修正）。
# ----------------------------------------------------------------

_LAUNCH_PATH = ('export PATH="/opt/homebrew/bin:/usr/local/bin:'
                '$HOME/.local/bin:$PATH"')


def test_launcher_text_prepends_path_before_uv_lookup():
    text = bm.launcher_text(Path("/opt/pure_player"))
    assert _LAUNCH_PATH in text
    at = text.index("export PATH=")
    # 「先頭付近」= 変数宣言より前・uv / venv 実行よりも前
    assert at < text.index("APP_ROOT=")
    assert at < text.index("command -v uv")
    assert at < text.index('.venv/bin/pure-player')


def test_built_bundle_launcher_contains_path_export(tmp_path, built):
    bundle = tmp_path / "Path.app"
    bm.build_bundle(bundle, repo_root=Path("/opt/pure_player"),
                   icns=built["icns"])
    text = (bundle / "Contents" / "MacOS" / bm.LAUNCHER
            ).read_text(encoding="utf-8")
    assert _LAUNCH_PATH in text
    assert text.index("export PATH=") < text.index("command -v uv")


@pytest.mark.usefixtures("qapp")
def test_window_icon_still_loads():
    png = _repo_icon_path()
    if not png.exists() or \
            bi.read_rgba(png).shape != (512, 512, 4):
        bi.generate_all(png.parent)   # fresh checkout でも自己修復
    from PySide6.QtGui import QIcon
    icon = QIcon(str(png))
    assert not icon.isNull()
    pm = icon.pixmap(256, 256)
    assert not pm.isNull()
    assert pm.width() == 256


def test_standalone_pyinstaller_cmd_and_patch(tmp_path, built):
    """v1.8.0: standalone packaging command, Info.plist enrichment, and zip."""
    meta_file = tmp_path / "build-meta.json"
    meta_file.write_text('{"version":"1.8.0"}\n', encoding="utf-8")
    cmd = bm.build_pyinstaller_cmd(
        repo_root=ROOT,
        out_dir=tmp_path / "out",
        work_dir=tmp_path / "work",
        icns=built["icns"],
        meta_file=meta_file,
    )
    assert "--onedir" in cmd
    assert "--windowed" in cmd
    assert "--osx-bundle-identifier" in cmd
    assert bm.BUNDLE_ID in cmd
    assert "_posixshmem" in cmd

    fake_app = tmp_path / "Pure Player.app"
    (fake_app / "Contents" / "MacOS").mkdir(parents=True)
    (fake_app / "Contents" / "Resources").mkdir(parents=True)
    (fake_app / "Contents" / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleExecutable": "Pure Player"},
                       fmt=plistlib.FMT_XML)
    )
    eng = fake_app / "Contents" / "Frameworks" / "pure-audio-engine"
    eng.parent.mkdir(parents=True)
    eng.write_bytes(b"bin")
    eng.chmod(0o644)

    meta = bm.build_meta_payload("1.8.0", "arm64", repo_path=ROOT)
    bm.patch_standalone_bundle(fake_app, version="1.8.0", meta=meta,
                               repo_root=ROOT)
    info = plistlib.loads(
        (fake_app / "Contents" / "Info.plist").read_bytes()
    )
    assert info["CFBundleVersion"] == "1.8.0"
    assert info["CFBundleExecutable"] == "Pure Player"
    assert info["NSAppSleepDisabled"] is True
    assert "NSMicrophoneUsageDescription" in info
    assert (fake_app / "Contents" / "Resources" / "build-meta.json").is_file()
    assert (fake_app / "Contents" / "Resources" / "LICENSE").is_file()
    assert eng.stat().st_mode & stat.S_IXUSR

    zp = bm.package_zip(fake_app, tmp_path / "Pure-Player-1.8.0-arm64.zip")
    assert zp.is_file() and zp.stat().st_size > 0

