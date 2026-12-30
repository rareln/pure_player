#!/usr/bin/env bash
# pure_player SysOptimizer helper.  Two run modes (round 46):
#  * Settings ▸ SysOptimizer ▸ 「OS権限をセットアップ…」 runs this
#    via `pkexec bash <this script>` — as root, non-interactive:
#    it writes the limits.d file for the *invoking* user directly.
#  * Manual: `bash scripts/setup_optimizer.sh` prints the same
#    content for review (asks before sudo tee).
# Measured baseline (AGENTS.md Step 0-②): ulimit -r = 0,
# ulimit -l = 8192 KiB → the app degrades gracefully until a new
# login session picks these up.
set -euo pipefail

LIMITS_FILE="/etc/security/limits.d/99-pure-player.conf"

# The policy must apply to the desktop user, not to root (pkexec
# runs us as root; pkexec exports PKEXEC_UID, sudo exports
# SUDO_USER).
TARGET_USER="${SUDO_USER:-}"
if [ -z "$TARGET_USER" ] && [ -n "${PKEXEC_UID:-}" ]; then
  TARGET_USER="$(id -nu "$PKEXEC_UID" || true)"
fi
if [ -z "$TARGET_USER" ]; then
  TARGET_USER="$(id -un)"
  if [ "$(id -u)" -eq 0 ]; then
    echo "エラー: 対象ユーザーを特定できません" \
         "(pkexec/sudo 経由で実行してください)。" >&2
    exit 2
  fi
fi

write_limits() {
  cat > "$LIMITS_FILE" <<EOF
${TARGET_USER} hard rtprio 90
${TARGET_USER} soft rtprio 90
${TARGET_USER} hard memlock unlimited
${TARGET_USER} soft memlock unlimited
EOF
}

if [ "$(id -u)" -eq 0 ]; then
  # one-click path (pkexec / sudo): write immediately, no prompt
  write_limits
  echo " wrote ${LIMITS_FILE} (user=${TARGET_USER}, rtprio 90, memlock unlimited)"
  echo " 有効化には新しいログインセッションが必要です。"
  exit 0
fi

echo "== pure_player SysOptimizer セットアップ =="
echo "対象ユーザー: ${TARGET_USER}"
echo "-- 上記の内容で ${LIMITS_FILE} を作成します（管理者権限が必要） --"
TMP="$(mktemp)"
cat > "$TMP" <<EOF
${TARGET_USER} hard rtprio 90
${TARGET_USER} soft rtprio 90
${TARGET_USER} hard memlock unlimited
${TARGET_USER} soft memlock unlimited
EOF
echo "--- 作成内容 ---"
cat "$TMP"
if [ -f "$LIMITS_FILE" ]; then
  echo "limits ファイルは既に存在します: $LIMITS_FILE"
  echo "（差分がある場合は sudo tee で上書きできます）"
fi
read -r -p "sudo tee で作成/上書きしますか? [y/N] " ans
if [ "${ans,,}" = "y" ]; then
  sudo tee "$LIMITS_FILE" > /dev/null < "$TMP"
  echo "作成しました。セッション再ログイン後に有効になります。"
else
  echo "スキップしました。手動実行用コマンド:"
  echo "  pkexec bash \"$(realpath "$0")\""
fi
rm -f "$TMP"

echo
echo "現在の状態:"
echo "  rtprio soft limit : $(ulimit -r)"
echo "  memlock KB        : $(ulimit -l)"
echo "  baloo status      : $(balooctl6 status 2>/dev/null | head -1 || echo n/a)"
echo
echo "反映を確認するには新しいセッション（再ログイン）で:"
echo "  ulimit -r && ulimit -l"
echo "としてください。"
