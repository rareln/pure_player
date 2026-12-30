"""Hybrid updater core: GitHub Releases (1-click) + local scripts/update-mac.sh.

Design mirrors AHME's proven hybrid macOS updater while adapting to Pure Player:
- GitHub Releases API check (semver compare, Apple Silicon / Intel arch matching
  including Rosetta 2 detection, optional PURE_PLAYER_GITHUB_TOKEN for testing
  against a Private repository before making it Public).
- Streaming download with progress callback and SHA-256 checksum verification
  against ``SHA256SUMS.txt``.
- Detached ``apply-update.sh`` helper that waits for Pure Player to exit cleanly
  (releasing CoreAudio Hog Mode, ``pure-audio-engine``, and SQLite WAL), unpacks
  with ``ditto``, strips quarantine, ad-hoc signs, atomically swaps
  ``/Applications/Pure Player.app`` with automatic rollback on failure, and
  relaunches via ``open -n``.
- Local repository build-and-update runner invoking ``scripts/update-mac.sh
  --from-app <PID> --target-app <APP>``.
"""
from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import requests

from pure_player import __version__
from pure_player.core import runtime

GITHUB_REPO = "rareln/pure_player"
READY_MARKER = "PURE_PLAYER_READY_TO_RESTART"
_TOKEN_ENV_VARS = ("PURE_PLAYER_GITHUB_TOKEN", "GITHUB_TOKEN")
_API_TIMEOUT_S = 12
_DL_TIMEOUT_S = 60


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    download_url: str
    api_url: str
    size: int


@dataclass(frozen=True)
class ReleaseCheckResult:
    success: bool
    current_version: str
    has_release: bool = False
    has_update: bool = False
    latest_version: str = ""
    latest_tag: str = ""
    published_at: str = ""
    release_url: str = ""
    release_notes: str = ""
    asset: ReleaseAsset | None = None
    checksum_asset: ReleaseAsset | None = None
    message: str = ""
    error: str = ""


@dataclass(frozen=True)
class PreparedUpdate:
    work_dir: str
    zip_path: str
    helper_script: str
    target_app: str
    log_path: str


def github_token() -> str:
    """Optional token for checking/downloading from a Private repository."""
    for var in _TOKEN_ENV_VARS:
        val = (os.environ.get(var) or "").strip()
        if val:
            return val
    return ""


def _semver_key(ver: str) -> tuple[tuple[int, ...], str]:
    raw = str(ver or "0.0.0").strip()
    if raw.lower().startswith("v"):
        raw = raw[1:]
    main, _, rest = raw.partition("-")
    parts: list[int] = []
    suffix = ""
    for seg in main.split("."):
        m = re.match(r"^(\d+)(.*)$", seg.strip())
        if m:
            parts.append(int(m.group(1)))
            if m.group(2) and not suffix:
                suffix = m.group(2).lower()
        else:
            parts.append(0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts), suffix or ("" if not rest else f"-{rest.lower()}")


def compare_semver(a: str, b: str) -> int:
    """Compare two version strings (>0 if a > b, 0 if equal, <0 if a < b)."""
    pa, sa = _semver_key(a)
    pb, sb = _semver_key(b)
    n = max(len(pa), len(pb))
    pa = pa + (0,) * (n - len(pa))
    pb = pb + (0,) * (n - len(pb))
    if pa != pb:
        return 1 if pa > pb else -1
    if sa == sb:
        return 0
    # Pre-release suffix ("-rc1") sorts before final (""); letter patch ("a")
    # sorts after plain base version ("1.5.1a" > "1.5.1").
    a_pre = sa.startswith("-")
    b_pre = sb.startswith("-")
    if a_pre != b_pre:
        return -1 if a_pre else 1
    return 1 if sa > sb else -1


def detect_mac_arch() -> str:
    """Return 'arm64' or 'x64' for macOS (Rosetta 2 aware)."""
    mach = platform.machine().lower()
    if mach in ("arm64", "aarch64"):
        return "arm64"
    if sys.platform == "darwin" and mach in ("x86_64", "amd64"):
        try:
            out = subprocess.run(
                ["sysctl", "-in", "sysctl.proc_translated"],
                capture_output=True, text=True, timeout=2,
            ).stdout.strip()
            if out == "1":
                return "arm64"
        except Exception:
            pass
    return "x64"


def select_mac_zip_asset(assets: list[dict], target_arch: str) -> dict | None:
    """Pick the macOS ZIP release asset matching arm64 / x64 (or universal)."""
    if not isinstance(assets, list):
        return None
    tokens = (
        ("arm64", "aarch64")
        if target_arch == "arm64"
        else ("x64", "x86_64", "intel")
    )
    zips = [
        a for a in assets
        if isinstance(a, dict)
        and isinstance(a.get("name"), str)
        and a["name"].lower().endswith(".zip")
        and "blockmap" not in a["name"].lower()
    ]
    for a in zips:
        low = a["name"].lower()
        if any(tok in low for tok in tokens):
            return a
    for a in zips:
        if "universal" in a["name"].lower():
            return a
    return None


def _to_asset(raw: dict | None) -> ReleaseAsset | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    dl = str(raw.get("browser_download_url") or "").strip()
    api = str(raw.get("url") or "").strip()
    if not name or not (dl or api):
        return None
    return ReleaseAsset(
        name=name,
        download_url=dl,
        api_url=api,
        size=int(raw.get("size") or 0),
    )


def _api_headers(accept: str = "application/vnd.github+json",
                 token: str = "") -> dict[str, str]:
    headers = {
        "User-Agent": f"PurePlayer-Updater/{__version__}",
        "Accept": accept,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def check_github_release(
    *,
    repo: str = GITHUB_REPO,
    current_version: str | None = None,
    target_arch: str | None = None,
    token: str | None = None,
    session=None,
) -> ReleaseCheckResult:
    """Query GitHub Releases latest endpoint and compare with current version."""
    cur = str(current_version or __version__)
    arch = target_arch or detect_mac_arch()
    tok = github_token() if token is None else token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    cli = session or requests
    try:
        resp = cli.get(
            url,
            headers=_api_headers(token=tok),
            timeout=_API_TIMEOUT_S,
        )
    except Exception as exc:
        return ReleaseCheckResult(
            success=False, current_version=cur, error=str(exc)
        )

    code = int(getattr(resp, "status_code", 0) or 0)
    if code == 404:
        return ReleaseCheckResult(
            success=True,
            current_version=cur,
            has_release=False,
            has_update=False,
            message=(
                "GitHub Release が見つかりませんでした（未公開、または Private "
                "リポジトリの場合は PURE_PLAYER_GITHUB_TOKEN を設定してください）。"
            ),
        )
    if code != 200:
        return ReleaseCheckResult(
            success=False,
            current_version=cur,
            error=f"GitHub API error (HTTP {code})",
        )
    try:
        data = resp.json()
    except Exception as exc:
        return ReleaseCheckResult(
            success=False, current_version=cur, error=f"Invalid JSON: {exc}"
        )

    latest_tag = str(data.get("tag_name") or "").strip()
    latest_ver = latest_tag[1:] if latest_tag.lower().startswith("v") else latest_tag
    has_upd = compare_semver(latest_ver, cur) > 0
    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    zip_raw = select_mac_zip_asset(assets, arch)
    sum_raw = next(
        (a for a in assets if isinstance(a, dict) and a.get("name") == "SHA256SUMS.txt"),
        None,
    )
    return ReleaseCheckResult(
        success=True,
        current_version=cur,
        has_release=True,
        has_update=has_upd,
        latest_version=latest_ver,
        latest_tag=latest_tag,
        published_at=str(data.get("published_at") or ""),
        release_url=str(
            data.get("html_url") or f"https://github.com/{repo}/releases"
        ),
        release_notes=str(data.get("body") or ""),
        asset=_to_asset(zip_raw),
        checksum_asset=_to_asset(sum_raw),
    )


def compute_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def verify_checksum_text(sums_text: str, filename: str, actual_sha256: str) -> bool:
    """Return True if filename is absent from sums_text or matches actual_sha256."""
    base = os.path.basename(filename)
    for line in (sums_text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith(f" {base}") or s.endswith(f"*{base}"):
            expected = s.split()[0].lower()
            return expected == actual_sha256.lower()
    return True


def _validate_https(url: str) -> None:
    p = urlparse(url)
    if p.scheme.lower() != "https" or not p.netloc:
        raise ValueError(f"Only HTTPS URLs are allowed: {url!r}")


def _download_asset(
    asset: ReleaseAsset,
    dest: Path,
    *,
    token: str = "",
    on_progress: Callable[[int, int], None] | None = None,
    session=None,
) -> None:
    """Download a GitHub Release asset safely (Public & Private compatible).

    For Private repos (when ``token`` is supplied and ``api_url`` exists),
    queries the GitHub Assets API with ``Accept: application/octet-stream``
    without leaking the Bearer token across cross-host S3 redirects.
    """
    use_api = bool(token and asset.api_url)
    url = asset.api_url if use_api else asset.download_url
    _validate_https(url)
    cli = session or requests

    headers = _api_headers(
        accept="application/octet-stream",
        token=token if use_api else "",
    )
    # Follow first redirect manually when authenticated so Authorization header
    # is never sent to a different host (e.g. objects.githubusercontent.com).
    if use_api:
        resp = cli.get(
            url, headers=headers, allow_redirects=False,
            stream=True, timeout=_DL_TIMEOUT_S,
        )
        if 300 <= resp.status_code < 400 and resp.headers.get("location"):
            redir = resp.headers["location"]
            resp.close()
            _validate_https(redir)
            resp = cli.get(
                redir,
                headers={"User-Agent": f"PurePlayer-Updater/{__version__}"},
                stream=True,
                timeout=_DL_TIMEOUT_S,
            )
    else:
        resp = cli.get(
            url, headers=headers, stream=True, timeout=_DL_TIMEOUT_S
        )

    try:
        if resp.status_code != 200:
            raise RuntimeError(
                f"ダウンロードに失敗しました (HTTP {resp.status_code})"
            )
        total = int(resp.headers.get("content-length") or asset.size or 0)
        received = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=131072):
                if not chunk:
                    continue
                fh.write(chunk)
                received += len(chunk)
                if on_progress is not None:
                    on_progress(received, total)
    except BaseException:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        resp.close()


def apply_update_script_text() -> str:
    """Detached bash helper that swaps Pure Player.app after parent exits."""
    return """#!/bin/bash
set -euo pipefail
PARENT_PID="$1"
ZIP_PATH="$2"
WORK_DIR="$3"
TARGET_APP="$4"
LOG_FILE="$5"

mkdir -p "$(dirname "$LOG_FILE")"
exec >> "$LOG_FILE" 2>&1
echo "=== Pure Player GitHub Update Apply ($(date)) ==="

# Wait for Pure Player (CoreAudio Hog Mode + pure-audio-engine + SQLite WAL) to exit cleanly
for _ in $(seq 1 60); do
  if ! kill -0 "$PARENT_PID" 2>/dev/null; then
    break
  fi
  sleep 0.5
done

EXTRACT_DIR="$WORK_DIR/extracted"
mkdir -p "$EXTRACT_DIR"
ditto -x -k "$ZIP_PATH" "$EXTRACT_DIR"

NEW_APP="$(find "$EXTRACT_DIR" -maxdepth 3 -name 'Pure Player.app' -type d | head -n 1)"
if [ -z "$NEW_APP" ] || [ ! -d "$NEW_APP" ]; then
  echo "[ERROR] Pure Player.app がアーカイブ内に見つかりませんでした"
  rm -rf "$WORK_DIR"
  exit 1
fi

xattr -dr com.apple.quarantine "$NEW_APP" 2>/dev/null || true
codesign --force --deep --sign - "$NEW_APP" 2>/dev/null || true

TARGET_DIR="$(dirname "$TARGET_APP")"
mkdir -p "$TARGET_DIR"
BACKUP_APP="${TARGET_APP}.backup.$$"

if [ -d "$TARGET_APP" ]; then
  mv "$TARGET_APP" "$BACKUP_APP"
fi

if ! mv "$NEW_APP" "$TARGET_APP"; then
  echo "[ERROR] 配置に失敗したためロールバックします"
  if [ -d "$BACKUP_APP" ]; then
    mv "$BACKUP_APP" "$TARGET_APP" || true
  fi
  rm -rf "$WORK_DIR"
  exit 1
fi

rm -rf "$BACKUP_APP" "$WORK_DIR"
echo "[OK] $TARGET_APP を更新しました。再起動します。"
open -n "$TARGET_APP"
"""


def download_and_prepare_github_update(
    asset: ReleaseAsset,
    *,
    checksum_asset: ReleaseAsset | None = None,
    target_app: str | None = None,
    token: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_phase: Callable[[str, str], None] | None = None,
    session=None,
) -> PreparedUpdate:
    """Download ZIP, verify SHA-256, and stage the detached apply script."""
    tok = github_token() if token is None else token
    work_dir = Path(tempfile.mkdtemp(prefix="pure-player-gh-update-"))
    zip_path = work_dir / os.path.basename(asset.name)
    install_target = (
        target_app
        or runtime.resolve_install_app_path()
        or runtime.DEFAULT_MAC_INSTALL_PATH
    )
    log_path = str(
        Path.home() / "Library" / "Logs" / "PurePlayer" / "mac-updater.log"
    )
    try:
        if on_phase:
            on_phase("downloading", f"{asset.name} をダウンロードしています…")
        _download_asset(
            asset, zip_path, token=tok, on_progress=on_progress, session=session
        )
        if checksum_asset is not None:
            if on_phase:
                on_phase("verifying", "SHA-256 チェックサムを検証しています…")
            sums_path = work_dir / "SHA256SUMS.txt"
            _download_asset(
                checksum_asset, sums_path, token=tok, session=session
            )
            sums_text = sums_path.read_text(encoding="utf-8", errors="replace")
            actual = compute_sha256(zip_path)
            if not verify_checksum_text(sums_text, asset.name, actual):
                raise RuntimeError(
                    "ダウンロードファイルの SHA-256 チェックサムが一致しませんでした。"
                )
        helper = work_dir / "apply-update.sh"
        helper.write_text(apply_update_script_text(), encoding="utf-8")
        helper.chmod(0o700)
        return PreparedUpdate(
            work_dir=str(work_dir),
            zip_path=str(zip_path),
            helper_script=str(helper),
            target_app=install_target,
            log_path=log_path,
        )
    except BaseException:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise


def launch_prepared_update(prep: PreparedUpdate, parent_pid: int | None = None) -> None:
    """Spawn detached apply-update.sh and return immediately so app can quit."""
    pid = str(parent_pid or os.getpid())
    subprocess.Popen(
        [
            "/bin/bash",
            prep.helper_script,
            pid,
            prep.zip_path,
            prep.work_dir,
            prep.target_app,
            prep.log_path,
        ],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def validate_repo_path(repo_path: str) -> tuple[bool, str]:
    """Validate that repo_path contains scripts/update-mac.sh."""
    trimmed = (repo_path or "").strip()
    if not trimmed:
        return True, ""
    expanded = os.path.expanduser(trimmed)
    script = os.path.join(expanded, "scripts", "update-mac.sh")
    if not os.path.isfile(script):
        return (
            False,
            f"指定フォルダに scripts/update-mac.sh が見つかりません: {expanded}",
        )
    return True, expanded


def run_local_mac_update(
    repo_path: str,
    *,
    target_app: str | None = None,
    parent_pid: int | None = None,
    on_log: Callable[[str], None] | None = None,
) -> tuple[bool, str]:
    """Invoke scripts/update-mac.sh --from-app <PID>; returns (ready_to_restart, msg)."""
    ok, resolved = validate_repo_path(repo_path)
    if not ok or not resolved:
        return False, resolved or "ローカルリポジトリのパスが未設定です。"
    script = os.path.join(resolved, "scripts", "update-mac.sh")
    install_target = (
        target_app
        or runtime.resolve_install_app_path()
        or runtime.DEFAULT_MAC_INSTALL_PATH
    )
    pid = str(parent_pid or os.getpid())
    env = dict(os.environ)
    env["HOME"] = os.path.expanduser("~")
    try:
        proc = subprocess.Popen(
            [
                "/bin/bash",
                script,
                "--from-app",
                pid,
                "--target-app",
                install_target,
            ],
            cwd=resolved,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
    except OSError as exc:
        return False, f"update-mac.sh の起動に失敗しました: {exc}"

    ready = False
    assert proc.stdout is not None
    for line in proc.stdout:
        if READY_MARKER in line:
            ready = True
        if on_log is not None:
            on_log(line)
    rc = proc.wait()
    if rc == 0 and ready:
        return True, "ビルド完了！Pure Player を終了して差し替え・再起動します…"
    return False, f"ローカルビルド更新が失敗しました (exit code: {rc})"
