#!/bin/bash
set -euo pipefail

# ==============================================================================
# Pure Player macOS ローカルビルド & 自動アップデートスクリプト
#
# 1コマンドで以下を全自動実行します:
#   1. PATH 自動解決（Homebrew / ~/.local/bin / ログインシェル）
#   2. git pull --ff-only（未コミット変更の安全チェック付き）
#   3. uv.lock 変更時（または .venv 不在時）のみ uv sync --extra packaging
#   4. native/*.c/.h/.m 変更時（または未ビルド時）のみ C エンジン再ビルド＆検証
#   5. 実行中 Mac のアーキテクチャ（arm64 / x64）向け単体 Pure Player.app 生成
#   6. quarantine 解除・アドホック署名・/Applications/Pure Player.app への
#      安全な上書き配置（失敗時自動ロールバック付き）& 自動再起動
#
# 使い方:
#   bash scripts/update-mac.sh
#   bash scripts/update-mac.sh --skip-pull
#   bash scripts/update-mac.sh --from-app <PARENT_PID> --target-app "/Applications/Pure Player.app"
# ==============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TARGET_APP="${PURE_PLAYER_TARGET_APP:-/Applications/Pure Player.app}"
FROM_APP_PID=""
SKIP_PULL=0
NO_LAUNCH=0
FORCE_REBUILD_NATIVE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --from-app)
      FROM_APP_PID="${2:-}"
      shift 2
      ;;
    --target-app)
      TARGET_APP="${2:-/Applications/Pure Player.app}"
      shift 2
      ;;
    --skip-pull)
      SKIP_PULL=1
      shift
      ;;
    --no-launch)
      NO_LAUNCH=1
      shift
      ;;
    --rebuild-native)
      FORCE_REBUILD_NATIVE=1
      shift
      ;;
    *)
      echo "[WARN] 不明なオプションを無視します: $1" >&2
      shift
      ;;
  esac
done

if [ "$(uname -s)" != "Darwin" ]; then
  echo "[ERROR] このスクリプトは macOS 専用です。" >&2
  exit 1
fi

# --- 1. Dock / GUI 起動時でも git / uv / clang が見つかるよう PATH を自動補完 ---
prepend_path_if_dir() {
  if [ -d "$1" ]; then
    case ":${PATH}:" in
      *":$1:"*) ;;
      *) export PATH="$1:${PATH}" ;;
    esac
  fi
}

prepend_path_if_dir "/opt/homebrew/bin"
prepend_path_if_dir "/opt/homebrew/sbin"
prepend_path_if_dir "/usr/local/bin"
prepend_path_if_dir "${HOME}/.local/bin"
prepend_path_if_dir "${HOME}/.cargo/bin"

if ! command -v uv >/dev/null 2>&1 || ! command -v git >/dev/null 2>&1; then
  USER_SHELL="${SHELL:-/bin/zsh}"
  if [ -x "$USER_SHELL" ]; then
    LOGIN_PATH="$("$USER_SHELL" -lc 'printf "%s" "$PATH"' 2>/dev/null || true)"
    if [ -n "$LOGIN_PATH" ]; then
      export PATH="${LOGIN_PATH}:${PATH}"
    fi
  fi
fi

for cmd in git uv clang; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "[ERROR] 必須コマンド '${cmd}' が見つかりませんでした。PATH=${PATH}" >&2
    exit 1
  fi
done

cd "$REPO_DIR"
echo "==> リポジトリ: ${REPO_DIR}"
echo "==> uv: $(uv --version)"

# --- 2. git pull（未コミット変更の安全チェック付き） ---
hash_files() {
  local out=""
  for f in "$@"; do
    if [ -f "$f" ]; then
      out="${out}$(shasum -a 256 "$f")"
    fi
  done
  printf "%s" "$out" | shasum -a 256 | awk '{print $1}'
}

LOCK_HASH_BEFORE="$(hash_files uv.lock pyproject.toml)"
NATIVE_SRCS=(
  "src/pure_player/core/backends/native/coreaudio_bridge.c"
  "src/pure_player/core/backends/native/coreaudio_bridge.h"
  "src/pure_player/core/backends/native/pure_audio_engine.c"
  "src/pure_player/core/backends/native/macos_nowplaying.m"
)
NATIVE_HASH_BEFORE="$(hash_files "${NATIVE_SRCS[@]}")"

if [ "$SKIP_PULL" -eq 0 ]; then
  if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "[ERROR] リポジトリに未コミットの変更があるため git pull を中断しました。" >&2
    echo "        変更をコミット/退避するか、--skip-pull 付きで実行してください。" >&2
    exit 1
  fi
  echo "==> 最新ソースを取得しています (git pull --ff-only)..."
  git pull --ff-only
else
  echo "==> --skip-pull 指定のため git pull をスキップします。"
fi

# --- 3. Python 依存更新（必要時のみ高速実行） ---
LOCK_HASH_AFTER="$(hash_files uv.lock pyproject.toml)"
if [ ! -d ".venv" ] || [ "$LOCK_HASH_BEFORE" != "$LOCK_HASH_AFTER" ]; then
  echo "==> Python 依存関係を同期しています (uv sync)..."
  uv sync
else
  echo "==> uv.lock に変更がないため依存関係同期をスキップします。"
fi

# --- 4. ネイティブ C エンジン & CoreAudio ブリッジビルド（必要時のみ） ---
NATIVE_HASH_AFTER="$(hash_files "${NATIVE_SRCS[@]}")"
NATIVE_DIR="src/pure_player/core/backends/native"
NEED_NATIVE="$FORCE_REBUILD_NATIVE"
for bin in \
  "${NATIVE_DIR}/libcoreaudio_bridge.dylib" \
  "${NATIVE_DIR}/pure-audio-engine" \
  "${NATIVE_DIR}/libmacos_nowplaying.dylib"; do
  if [ ! -f "$bin" ]; then
    NEED_NATIVE=1
  fi
done
if [ "$NATIVE_HASH_BEFORE" != "$NATIVE_HASH_AFTER" ]; then
  NEED_NATIVE=1
fi

if [ "$NEED_NATIVE" -eq 1 ]; then
  echo "==> CoreAudio C ブリッジ & 独立純 C エンジンをビルド・検証しています..."
  uv run python scripts/build_coreaudio_bridge.py --verify
else
  echo "==> ネイティブ C ソースに変更がないためビルドをスキップします。"
fi

# --- 5. 単体 Pure Player.app 生成 ---
RAW_ARCH="$(uname -m)"
if [ "$RAW_ARCH" = "arm64" ]; then
  BUILD_ARCH="arm64"
elif [ "$RAW_ARCH" = "x86_64" ] && [ "$(sysctl -in sysctl.proc_translated 2>/dev/null || echo 0)" = "1" ]; then
  BUILD_ARCH="arm64"
else
  BUILD_ARCH="x64"
fi

echo "==> 単体 Pure Player.app (${BUILD_ARCH}) をパッケージングしています..."
uv run --with "pyinstaller>=6.10.0" python scripts/build_macos_app.py --standalone --repo-path "$REPO_DIR"

BUILT_APP="${REPO_DIR}/dist/Pure Player.app"
if [ ! -d "$BUILT_APP" ]; then
  echo "[ERROR] ビルド済みの Pure Player.app が dist/ 配下に見つかりませんでした。" >&2
  exit 1
fi
echo "==> 生成完了: ${BUILT_APP}"

# 差し替え用ステージングへ退避し、quarantine 解除＆アドホック署名
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/pure-player-local-install.XXXXXX")"
STAGED_APP="${STAGE_DIR}/Pure Player.app"
ditto "$BUILT_APP" "$STAGED_APP"
xattr -dr com.apple.quarantine "$STAGED_APP" 2>/dev/null || true
codesign --force --deep --sign - "$STAGED_APP" 2>/dev/null || true

# --- 6. アプリ内実行モード（--from-app）: 差し替え＆再起動を独立プロセスへ切り離す ---
if [ -n "$FROM_APP_PID" ]; then
  APPLY_SCRIPT="${STAGE_DIR}/apply-local-update.sh"
  LOG_DIR="${HOME}/Library/Logs/PurePlayer"
  mkdir -p "$LOG_DIR"
  APPLY_LOG="${LOG_DIR}/mac-updater.log"

  cat > "$APPLY_SCRIPT" <<'APPLYEOF'
#!/bin/bash
set -euo pipefail
PARENT_PID="$1"
STAGED_APP="$2"
STAGE_DIR="$3"
TARGET_APP="$4"
LOG_FILE="$5"
NO_LAUNCH="$6"

exec >> "$LOG_FILE" 2>&1
echo "=== Pure Player Local Update Apply ($(date)) ==="

for _ in $(seq 1 60); do
  if ! kill -0 "$PARENT_PID" 2>/dev/null; then
    break
  fi
  sleep 0.5
done

TARGET_DIR="$(dirname "$TARGET_APP")"
mkdir -p "$TARGET_DIR"
BACKUP_APP="${TARGET_APP}.backup.$$"

if [ -d "$TARGET_APP" ]; then
  mv "$TARGET_APP" "$BACKUP_APP"
fi

if ! mv "$STAGED_APP" "$TARGET_APP"; then
  echo "[ERROR] 配置に失敗したためロールバックします"
  if [ -d "$BACKUP_APP" ]; then
    mv "$BACKUP_APP" "$TARGET_APP" || true
  fi
  rm -rf "$STAGE_DIR"
  exit 1
fi

rm -rf "$BACKUP_APP" "$STAGE_DIR"
echo "[OK] ${TARGET_APP} を更新しました。"
if [ "$NO_LAUNCH" -eq 0 ]; then
  open -n "$TARGET_APP"
fi
APPLYEOF

  chmod 700 "$APPLY_SCRIPT"
  nohup /bin/bash "$APPLY_SCRIPT" "$FROM_APP_PID" "$STAGED_APP" "$STAGE_DIR" "$TARGET_APP" "$APPLY_LOG" "$NO_LAUNCH" >/dev/null 2>&1 </dev/null &
  echo "PURE_PLAYER_READY_TO_RESTART"
  exit 0
fi

# --- 7. ターミナル直接実行モード: 起動中の Pure Player を終了して差し替え＆起動 ---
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

echo "==> ${TARGET_APP} を上書き更新しています..."
TARGET_DIR="$(dirname "$TARGET_APP")"
mkdir -p "$TARGET_DIR"
BACKUP_APP="${TARGET_APP}.backup.$$"

if [ -d "$TARGET_APP" ]; then
  mv "$TARGET_APP" "$BACKUP_APP"
fi

if ! mv "$STAGED_APP" "$TARGET_APP"; then
  echo "[ERROR] 配置に失敗したためロールバックします。" >&2
  if [ -d "$BACKUP_APP" ]; then
    mv "$BACKUP_APP" "$TARGET_APP" || true
  fi
  rm -rf "$STAGE_DIR"
  exit 1
fi

rm -rf "$BACKUP_APP" "$STAGE_DIR"
echo "==> 更新が完了しました: ${TARGET_APP}"

if [ "$NO_LAUNCH" -eq 0 ]; then
  echo "==> Pure Player を起動します..."
  open -n "$TARGET_APP"
fi
