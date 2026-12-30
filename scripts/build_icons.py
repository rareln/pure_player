#!/usr/bin/env python3
"""Phase 3A: clean app-icon generation from assets/icon_source.png.

実測根拠（原画 2048x2048、alpha チャネル実測値 2026-12-09）:
- 本体（ゴールド調の角丸正方形）は alpha>=128 が bbox (200,200)-
  (1847,1847)=1648px（原画の 80.5%）に乗り、エッジ直下の色は既に
  金色そのもの（ベイク済み白フリンジ無し）。角は円弧ではなく
   squircle 寄り（円弧モデルへの適合は 200px 級で破綻）。
- ドロップシャドウは本体外の低 alpha の晕（643k px、alpha<=90 級、
  右/下でキャンバス端まで伸びてクリップ）として独立している。

したがって白色閾値抜きではなく:
1. alpha>=128（=カバレッジ 50% 境界）で本体形をそのまま検出し、
2. 本体外でのシャドウ alpha 上限が実測 127 なので、alpha から 128 を
   引いて 127 で正規化した値＝原画ベクターのサブピクセルカバレッジ
   をマスクに復元する（実測の角丸/squircle 実形を忠実踏襲）。
3. 不透明ピクセルへの最近接色引き（edge band の色かぶせ除去）で
   エッジ色を内側から取り、
4. 1648→850px の面積平均（integral-image）リサンプルで滑らかに
   統合する。スーパー楕円 n=5 の解析フィットは実測残差が平均
   4.2px/最大 8.5px（2048 基準）で実測輪郭より荒くなるため不採用
   （実測で棄却判断）。
影は完全に除外し、macOS HIG 準拠の余白として 1024 キャンバスに対し
本体 83%（上下左右 8.5% 透明余白）で中央配置する。

Outputs (straight-alpha PNG + icns):
- assets/app_icon_master.png   1024 master
- assets/pure_player.png       512  (app.py / .desktop が参照する既存
  パスはこのまま上書き＝アプリ側の参照差し替え不要)
- assets/pure_player_256/128/64.png
- assets/AppIcon.icns          macOS: iconutil / それ以外: 純 Python
  PNG-in-icns ライター（icns・.iconset は git 除外、再生成可能）
"""
from __future__ import annotations

import argparse
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import numpy as np
import scipy.ndimage as ndi
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QImage

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
SOURCE = ASSETS / "icon_source.png"
CANVAS = 1024
BODY_RATIO = 0.83            # 0.82-0.84 帯の中央（HIG 余白 8.5%）
SOLID_ALPHA = 128            # 本体=カバレッジ 50% 境界で検出

# (repo 内の PNG 出力名, サイズ)。app.py は assets/pure_player.png の
# まま新アイコンを拾う（.desktop の Icon= も同様）。
PNG_TARGETS = (
    ("app_icon_master.png", 1024),
    ("pure_player.png", 512),
    ("pure_player_256.png", 256),
    ("pure_player_128.png", 128),
    ("pure_player_64.png", 64),
)
# icns: 現代的な PNG ペイロード種別（16px→1024px）
ICNS_TYPES = (
    ("icp4", 16), ("icp5", 32), ("ic07", 128),
    ("ic08", 256), ("ic09", 512), ("ic10", 1024),
)
ICONSET_NAMES = (
    (16, "icon_16x16.png"), (32, "icon_16x16@2x.png"),
    (32, "icon_32x32.png"), (64, "icon_32x32@2x.png"),
    (128, "icon_128x128.png"), (256, "icon_128x128@2x.png"),
    (256, "icon_256x256.png"), (512, "icon_256x256@2x.png"),
    (512, "icon_512x512.png"), (1024, "icon_512x512@2x.png"),
)


def read_rgba(path: Path) -> np.ndarray:
    """PNG → straight-alpha RGBA ndarray (H, W, 4)（QImage 経由）。"""
    img = QImage(str(path))
    if img.isNull():
        raise SystemExit(f"cannot read source image: {path}")
    img = img.convertToFormat(QImage.Format.Format_RGBA8888)
    n = img.bytesPerLine() * img.height()
    buf = np.frombuffer(img.constBits(), dtype=np.uint8, count=n)
    arr = buf.reshape(
        img.height(), img.bytesPerLine())[:, : img.width() * 4]
    return arr.reshape(img.height(), img.width(), 4).copy()


def png_bytes(arr: np.ndarray) -> bytes:
    h, w = arr.shape[:2]
    data = arr.tobytes()
    img = QImage(data, w, h, w * 4, QImage.Format.Format_RGBA8888)
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    if not img.save(buf, "PNG"):
        raise SystemExit("QImage.save(PNG) failed")
    return bytes(buf.data())


def write_png(path: Path, arr: np.ndarray) -> None:
    path.write_bytes(png_bytes(arr))


def area_resize_rgba(arr: np.ndarray, wo: int, ho: int) -> np.ndarray:
    """面積平均ダウンサンプル（premultiplied で積分画像、原色保存）。

    縮小専用。境界ピクセルのサブピクセル・カバレッジはここで再現
    される（ハードマスク→滑らかな角丸エッジ）。"""
    h, w = arr.shape[:2]
    if (wo, ho) == (w, h):
        return arr.copy()
    f = arr.astype(np.float64)
    a = f[..., 3:] / 255.0
    prem = np.empty_like(f)
    prem[..., :3] = f[..., :3] * a
    prem[..., 3:] = a
    integ = np.zeros((h + 1, w + 1, 4), dtype=np.float64)
    integ[1:, 1:] = prem.cumsum(axis=0).cumsum(axis=1)
    ys = np.linspace(0, h, ho + 1).round().astype(np.int64)
    xs = np.linspace(0, w, wo + 1).round().astype(np.int64)
    if np.any(np.diff(ys) <= 0) or np.any(np.diff(xs) <= 0):
        raise ValueError("area_resize_rgba is downscale-only")
    sums = (
        integ[np.ix_(ys[1:], xs[1:])]
        - integ[np.ix_(ys[:-1], xs[1:])]
        - integ[np.ix_(ys[1:], xs[:-1])]
        + integ[np.ix_(ys[:-1], xs[:-1])]
    )
    wh = (ys[1:] - ys[:-1]).reshape(-1, 1, 1)
    ww = (xs[1:] - xs[:-1]).reshape(1, -1, 1)
    avg = sums / (wh * ww)
    out_a = avg[..., 3:]
    rgb = avg[..., :3] / np.maximum(out_a, 1e-9)
    rgb8 = np.clip(np.rint(rgb), 0, 255).astype(np.uint8)
    a8 = np.clip(np.rint(out_a * 255.0), 0, 255).astype(np.uint8)
    return np.dstack([rgb8, a8])


def build_master(source: Path = SOURCE) -> np.ndarray:
    """原画 → 1024 master（本体 83% 中央配置・完全透過背景）。"""
    src = read_rgba(source)
    alpha = src[..., 3]
    solid = alpha >= SOLID_ALPHA            # 50%カバレッジ輪郭
    filled = ndi.binary_fill_holes(solid)
    holes = filled & ~solid                 # 内部穴は不透明扱い
    # shadow alpha 上限(実測127)を差し引いたサブピクセル・カバレッジ
    cov = np.clip(
        (alpha.astype(np.float64) - SOLID_ALPHA)
        / (255.0 - SOLID_ALPHA), 0.0, 1.0)
    cov[holes] = 1.0
    dropped = int(np.count_nonzero((alpha > 0) & (alpha < SOLID_ALPHA)))
    print(f"source {src.shape[1]}x{src.shape[0]}: "
          f"body bbox={_bbox_text(filled)} shadow/partial px removed="
          f"{dropped}")
    opaque = alpha >= 255
    ri, ci = ndi.distance_transform_edt(
        ~opaque, return_distances=False, return_indices=True)
    rgb = src[..., :3][ri, ci]              # 色は内側から引く
    mask = np.rint(cov * 255.0).astype(np.uint8)
    body = np.dstack([rgb, mask])
    ys, xs = np.nonzero(filled)
    crop = body[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    ch, cw = crop.shape[:2]
    if abs(ch - cw) > 2:
        print(f"warning: body not square ({cw}x{ch})", file=sys.stderr)
    target = int(round(CANVAS * BODY_RATIO))
    resized = area_resize_rgba(crop, target, target)
    canvas = np.zeros((CANVAS, CANVAS, 4), dtype=np.uint8)
    off = (CANVAS - target) // 2
    canvas[off:off + target, off:off + target] = resized
    return canvas


def _bbox_text(mask: np.ndarray) -> str:
    ys, xs = np.nonzero(mask)
    return (f"({xs.min()},{ys.min()})-({xs.max()},{ys.max()})")


def build_icns(entries: list[tuple[bytes, bytes]]) -> bytes:
    body = b""
    for code, data in entries:
        body += code + struct.pack(">I", len(data) + 8) + data
    return b"icns" + struct.pack(">I", len(body) + 8) + body


def ensure_icns(master: np.ndarray, out_root: Path = ASSETS) -> Path:
    """AppIcon.icns を確認・生成してパスを返す（macOS=iconutil 優先）。"""
    out_root.mkdir(parents=True, exist_ok=True)
    icns = out_root / "AppIcon.icns"
    if sys.platform == "darwin" and shutil.which("iconutil"):
        iconset = out_root / "AppIcon.iconset"
        shutil.rmtree(iconset, ignore_errors=True)
        iconset.mkdir(parents=True)
        for size, name in ICONSET_NAMES:
            write_png(iconset / name,
                      area_resize_rgba(master, size, size))
        rc = subprocess.run(
            ["iconutil", "-c", "icns", str(iconset),
             "-o", str(icns)]).returncode
        shutil.rmtree(iconset, ignore_errors=True)
        if rc == 0 and icns.exists():
            return icns
        print("iconutil failed; falling back to pure-python icns",
              file=sys.stderr)
    entries = [(code.encode("ascii"),
                png_bytes(area_resize_rgba(master, px, px)))
               for code, px in ICNS_TYPES]
    icns.write_bytes(build_icns(entries))
    return icns


def generate_all(out_root: Path = ASSETS,
                 source: Path = SOURCE) -> dict[str, Path]:
    master = build_master(source)
    out_root.mkdir(parents=True, exist_ok=True)
    made: dict[str, Path] = {}
    for name, size in PNG_TARGETS:
        arr = (master if size == CANVAS
               else area_resize_rgba(master, size, size))
        path = out_root / name
        write_png(path, arr)
        made[name] = path
    made["icns"] = ensure_icns(master, out_root)
    return made


def _report(path: Path) -> None:
    """生成 master の幾何実測レポート（受け入れ条件の自己検査）。"""
    arr = read_rgba(path)
    alpha = arr[..., 3]
    ys, xs = np.nonzero(alpha > 0)
    ratio = (xs.max() - xs.min() + 1) / alpha.shape[0]
    corners = [int(alpha[0, 0]), int(alpha[0, -1]),
               int(alpha[-1, 0]), int(alpha[-1, -1])]
    mid = alpha.shape[0] // 2
    print(f"master {arr.shape[1]}x{arr.shape[0]}: body_ratio="
          f"{ratio:.3f} corners_alpha={corners} center_alpha="
          f"{int(alpha[mid, mid])}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="build app icons from assets/icon_source.png")
    ap.add_argument("--source", default=str(SOURCE))
    ap.add_argument("--out-root", default=str(ASSETS))
    args = ap.parse_args(argv)
    made = generate_all(Path(args.out_root), Path(args.source))
    for path in made.values():
        print("wrote", path)
    _report(made["app_icon_master.png"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
