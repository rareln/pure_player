#!/bin/bash
set -euo pipefail

# ==============================================================================
# Pure Player macOS 1コマンド インストーラー（Apple Silicon / Intel 両対応）
#
# GitHub Releases から現在の Mac に適合する最新 ZIP を取得し、
# SHA-256 検証 → /Applications/Pure Player.app へ配置 → quarantine 解除 → 起動
# までを全自動で行います。
#
# 使い方:
#   curl -fsSL https://raw.githubusercontent.com/rareln/pure_player/main/scripts/install-mac.sh | bash
# Private リポジトリ検証時:
#   PURE_PLAYER_GITHUB_TOKEN=<your_token> bash scripts/install-mac.sh
# ==============================================================================

REPO="${PURE_PLAYER_REPO:-rareln/pure_player}"
TARGET_APP="${PURE_PLAYER_TARGET_APP:-/Applications/Pure Player.app}"
TOKEN="${PURE_PLAYER_GITHUB_TOKEN:-${GITHUB_TOKEN:-}}"
NO_LAUNCH=0

for arg in "$@"; do
  case "$arg" in
    --no-launch) NO_LAUNCH=1 ;;
  esac
done

if [ "$(uname -s)" != "Darwin" ]; then
  echo "[ERROR] このインストーラーは macOS 専用です。" >&2
  exit 1
fi

RAW_ARCH="$(uname -m)"
if [ "$RAW_ARCH" = "arm64" ]; then
  ARCH="arm64"
elif [ "$RAW_ARCH" = "x86_64" ] && [ "$(sysctl -in sysctl.proc_translated 2>/dev/null || echo 0)" = "1" ]; then
  ARCH="arm64"
else
  ARCH="x64"
fi

echo "==> Pure Player インストーラー (macOS / ${ARCH})"
echo "==> リリース情報を取得しています (${REPO})..."

CURL_AUTH=()
if [ -n "$TOKEN" ]; then
  CURL_AUTH=(-H "Authorization: Bearer ${TOKEN}")
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pure-player-install.XXXXXX")"
trap 'rm -rf "$WORK_DIR"' EXIT

REL_JSON="${WORK_DIR}/release.json"
HTTP_CODE="$(curl -sS -w "%{http_code}" -o "$REL_JSON" \
  -H "Accept: application/vnd.github+json" \
  -H "User-Agent: PurePlayer-Installer" \
  "${CURL_AUTH[@]}" \
  "https://api.github.com/repos/${REPO}/releases/latest")"

if [ "$HTTP_CODE" != "200" ]; then
  echo "[ERROR] GitHub Releases の取得に失敗しました (HTTP ${HTTP_CODE})。" >&2
  if [ "$HTTP_CODE" = "404" ]; then
    echo "        リリース未公開、または Private リポジトリの場合は PURE_PLAYER_GITHUB_TOKEN を設定してください。" >&2
  fi
  exit 1
fi

read -r TAG ASSET_NAME ASSET_URL ASSET_API SUMS_URL SUMS_API < <(
  python3 - "$REL_JSON" "$ARCH" <<'PYEOF'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
arch = sys.argv[2]
tokens = ("arm64", "aarch64") if arch == "arm64" else ("x64", "x86_64", "intel")
assets = data.get("assets") or []
zips = [a for a in assets if str(a.get("name", "")).lower().endswith(".zip")]
hit = next((a for a in zips if any(t in a["name"].lower() for t in tokens)), None)
if hit is None:
    hit = next((a for a in zips if "universal" in a["name"].lower()), None)
sums = next((a for a in assets if a.get("name") == "SHA256SUMS.txt"), None)
print(
    data.get("tag_name") or "",
    (hit or {}).get("name") or "",
    (hit or {}).get("browser_download_url") or "",
    (hit or {}).get("url") or "",
    (sums or {}).get("browser_download_url") or "",
    (sums or {}).get("url") or "",
)
PYEOF
)

if [ -z "$ASSET_NAME" ]; then
  echo "[ERROR] ${ARCH} 向けの macOS ZIP アセットがリリース (${TAG}) に見つかりませんでした。" >&2
  exit 1
fi

download_asset() {
  local dl_url="$1"
  local api_url="$2"
  local out_path="$3"
  if [ -n "$TOKEN" ] && [ -n "$api_url" ]; then
    local redir
    redir="$(curl -fsSL -o /dev/null -w "%{redirect_url}" \
      -H "Accept: application/octet-stream" \
      -H "Authorization: Bearer ${TOKEN}" \
      -H "User-Agent: PurePlayer-Installer" \
      "$api_url" || true)"
    if [ -n "$redir" ]; then
      curl -fL --progress-bar -o "$out_path" "$redir"
      return
    fi
    curl -fL --progress-bar \
      -H "Accept: application/octet-stream" \
      -H "Authorization: Bearer ${TOKEN}" \
      -H "User-Agent: PurePlayer-Installer" \
      -o "$out_path" "$api_url"
  else
    curl -fL --progress-bar -o "$out_path" "$dl_url"
  fi
}

ZIP_PATH="${WORK_DIR}/${ASSET_NAME}"
echo "==> ダウンロード中: ${ASSET_NAME} (${TAG})"
download_asset "$ASSET_URL" "$ASSET_API" "$ZIP_PATH"

if [ -n "$SUMS_URL" ] || [ -n "$SUMS_API" ]; then
  echo "==> SHA-256 チェックサムを検証しています..."
  SUMS_PATH="${WORK_DIR}/SHA256SUMS.txt"
  download_asset "$SUMS_URL" "$SUMS_API" "$SUMS_PATH"
  EXPECTED="$(awk -v f="$ASSET_NAME" '$2 == f || $2 == "*"f {print tolower($1); exit}' "$SUMS_PATH")"
  if [ -n "$EXPECTED" ]; then
    ACTUAL="$(shasum -a 256 "$ZIP_PATH" | awk '{print tolower($1)}')"
    if [ "$EXPECTED" != "$ACTUAL" ]; then
      echo "[ERROR] SHA-256 チェックサムが一致しませんでした。" >&2
      exit 1
    fi
    echo "==> SHA-256 OK"
  fi
fi

EXTRACT_DIR="${WORK_DIR}/extracted"
mkdir -p "$EXTRACT_DIR"
ditto -x -k "$ZIP_PATH" "$EXTRACT_DIR"

NEW_APP="$(find "$EXTRACT_DIR" -maxdepth 3 -name 'Pure Player.app' -type d | head -n 1)"
if [ -z "$NEW_APP" ] || [ ! -d "$NEW_APP" ]; then
  echo "[ERROR] アーカイブ内に Pure Player.app が見つかりませんでした。" >&2
  exit 1
fi

xattr -dr com.apple.quarantine "$NEW_APP" 2>/dev/null || true
codesign --force --deep --sign - "$NEW_APP" 2>/dev/null || true

if pgrep -f "Pure Player.app/Contents/MacOS" >/dev/null 2>&1; then
  echo "==> 起動中の Pure Player を終了しています..."
  osascript -e 'tell application "Pure Player" to quit' 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! pgrep -f "Pure Player.app/Contents/MacOS" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
fi

echo "==> ${TARGET_APP} へインストールしています..."
mkdir -p "$(dirname "$TARGET_APP")"
BACKUP_APP="${TARGET_APP}.backup.$$"
if [ -d "$TARGET_APP" ]; then
  mv "$TARGET_APP" "$BACKUP_APP"
fi

if ! mv "$NEW_APP" "$TARGET_APP"; then
  echo "[ERROR] インストールに失敗したためロールバックします。" >&2
  if [ -d "$BACKUP_APP" ]; then
    mv "$BACKUP_APP" "$TARGET_APP" || true
  fi
  exit 1
fi

rm -rf "$BACKUP_APP"
echo "==> インストール完了: ${TARGET_APP} (${TAG})"

if ! command -v ffmpeg >/dev/null 2>&1 && [ ! -x /opt/homebrew/bin/ffmpeg ] && [ ! -x /usr/local/bin/ffmpeg ]; then
  echo "    [ヒント] FLAC / MP3 / Internet Radio / System Capture を使うには:"
  echo "            brew install ffmpeg"
fi

if [ "$NO_LAUNCH" -eq 0 ]; then
  echo "==> Pure Player を起動します..."
  open -n "$TARGET_APP"
fi
