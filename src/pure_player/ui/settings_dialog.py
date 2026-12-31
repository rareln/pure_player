"""Settings dialog (gear button in the header): five tabs —
Display / Library / Audio Output / SysOptimizer / Language.

v1.5.1 updates:
- Added Language tab (Japanese default / English) switching text INSIDE
  the Settings dialog only (tab labels & main app stay English).
- Updated 200% scale label to "200% large-screen TV".
- Brightened dim explanatory text for readability.
- OS-scoped Audio Output rows (hide CoreAudio-only rows on Linux, hide
  ALSA buffer row on macOS).
- Enlarged dialog width/height so every combo box is fully visible and
  no scrollbar appears on any tab.
- Unified RAM cache readout with the header (always shows actual cached
  MB even in Standby).
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

from PySide6.QtCore import QKeyCombination, QRect, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QGuiApplication,
    QKeySequence,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QTabBar,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from pure_player import __version__
from pure_player.core import runtime, updater
from pure_player.core import shortcuts as _sc
from pure_player.ui import styles as S

LABEL_W = 215        # wide enough for both JA/EN labels on one line
RAM_ITEMS = (
    (512, "512 MB", "512 MB"),
    (1024, "1 GB", "1 GB"),
    (2048, "2 GB（推奨）", "2 GB (Recommended)"),
    (4096, "4 GB", "4 GB"),
    (8192, "8 GB", "8 GB"),
    (16384, "16 GB", "16 GB"),
)
RAM_DEFAULT = 2048

_TR = {
    "ja": {
        "vis_box": "文字の視認性 (Text Visibility)",
        "vis_now_std": "現在の文字表示：標準（適用中）",
        "vis_now_bold": "現在の文字表示：太字・高視認性（適用中）",
        "vis_meta_std": "表示スケール 100% 固定 · メニュー・ボタン・楽曲一覧を標準ウェイトで表示",
        "vis_meta_bold": "表示スケール 100% 固定 · メイン画面の文字列を太字化（設定画面・COVER VIEW は除く）",
        "vis_std_title": "標準 (Standard)",
        "vis_std_desc": "通常の太さで表示します（デフォルト）",
        "vis_bold_title": "太字・高視認性 (Bold Text)",
        "vis_bold_desc": (
            "メニュー・ボタン・楽曲一覧などメイン画面の文字列を太字化します"
            "（見出しや再生中行はさらに強調）"
        ),
        "cv_box": "COVER VIEW 表示設定",
        "cv_vis_lbl": "ビジュアライザー:",
        "cv_fs_hide": "フルスクリーン鑑賞時に操作バーを自動で隠す（3秒無操作）",
        "win_box": "ウィンドウ・起動時の動作",
        "win_geo_chk": "終了時のウィンドウサイズ・位置・最大化状態を記憶して復元する",
        "win_resume_chk": "前回終了時の再生キューと再生位置を待機状態で復元する（自動再生なし）",
        "lib_root": "現在のルート:",
        "lib_stats": "ライブラリ: {al} albums / {tr} tracks",
        "lib_autoscan": "起動時にライブラリを自動スキャン（差分更新）",
        "lib_recent_lbl": "「Recently Added」の期間:",
        "lib_days": "{d} 日",
        "discogs_ph": "Discogs Personal Access Token（任意）",
        "discogs_hint": (
            "※ 未入力でも iTunes ＋ MusicBrainz / Cover Art Archive の"
            "2段階で取得します。Discogs はトークン入力時のみ3段階目と"
            "して使われ、値は settings.json に保存されます（常時マスク）。"
        ),
        "cover_progress_lbl": "進捗:",
        "cover_idle": "まだ実行していません。",
        "cover_scanning": "処理中 — 対象を走査しています…",
        "cover_running": "処理中 {done} / {total} — 保存: {saved} / 既存スキップ: {skipped} / 未一致: {unmatched}",
        "cover_done": "{verb} {done} / {total} — 保存: {saved} / 既存スキップ: {skipped} / 未一致: {unmatched}",
        "cover_verb_cancel": "キャンセル終了",
        "cover_verb_ok": "完了",
        "audio_box_out": "再生モード / 出力先",
        "audio_mode_lbl": "再生モード:",
        "audio_dac_lbl": "優先 DAC:",
        "audio_dac_auto": "Auto（USB DAC を自動選択）",
        "audio_bridge_note": (
            "libcoreaudio_bridge.dylib が未ビルドのため "
            "Pure Direct (CoreAudio Exclusive) は利用できません。"
            "共有出力での再生になります（ビルド: "
            "scripts/build_coreaudio_bridge.py）"
        ),
        "audio_buf_lbl": "Pure Direct バッファ:",
        "audio_buf_note": (
            "デバイス出力時の先読みバッファ時間。"
            "高レート再生で音切れする場合は大きくします"
        ),
        "audio_ram_lbl": "オンメモリ再生（RAM上限）:",
        "audio_ram_note": (
            "音源をRAMへ先読み展開し、再生・曲切替時のディスクアクセスを"
            "排します（LRU管理・キューはバックグラウンドで上限まで連続先読み）"
        ),
        "audio_ca_io_lbl": "CoreAudio I/O バッファ:",
        "audio_ca_io_auto": "Auto-Max（最大 4096 frames・推奨）",
        "audio_ca_io_os": "OS デフォルト",
        "audio_settle_lbl": "レート切替安定化:",
        "audio_settle_0": "0 ms（即時開始）",
        "audio_settle_200": "200 ms（推奨）",
        "audio_settle_500": "500 ms（外部クロック / DDC 向け）",
        "audio_preload_lbl": "Pure Direct 先読み:",
        "audio_preload_before": "アルバム一括先読み（再生前に展開・再生中I/Oゼロ・推奨）",
        "audio_preload_track": "現在曲のみ事前展開（即時開始・バックグラウンドI/Oなし）",
        "audio_preload_bg": "再生中にバックグラウンド連続先読み",
        "audio_silence": (
            "Pure Silence 鑑賞モード（Pure Direct 再生中の FFT / "
            "スペクトラム / 不要タイマーを完全停止）"
        ),
        "audio_ultra_silence": (
            "Ultra Silence モード（Pure Direct 再生中の経過時間・"
            "シークバー更新も完全停止し起床 0 回/秒）"
        ),
        "audio_isolated_engine": (
            "独立純 C 再生エンジン（pure-audio-engine 別プロセス分離・推奨）"
        ),
        "audio_dsd_lbl": "DSD 再生方式:",
        "audio_dsd_pcm": "PCM 変換デコード（ffmpeg・対応率100%）",
        "audio_dsd_dop": "DoP v1.1 ネイティブ（Pure Direct ビットパーフェクト）",
        "audio_dsd_note": (
            "DoP v1.1 は Pure Direct ビットパーフェクト整数出力"
            "（24/32-bit・DSD64〜256対応DAC等）"
            "時のみ動作し、Desktop/DSP や非対応時は自動で安全な "
            "PCM 変換へフォールバックします"
        ),
        "audio_ram_live_lbl": "現在のRAMキャッシュ:",
        "cache_playing": "{mb:,} MB / {cap:,} MB（{entries}曲{ex}）",
        "cache_standby": "{mb:,} MB / {cap:,} MB（{entries}曲・待機中{ex}）",
        "cache_empty": "0 MB / {cap:,} MB（待機中）",
        "cache_mlock": " • mlock固定",
        "cache_clear_btn": "RAMキャッシュをクリア",
        "opt_box_status": "現在の最適化ステータス",
        "opt_row_rt": "リアルタイムスレッド優先度 (SCHED_FIFO / rtprio)",
        "opt_row_mlock": "オンメモリロック (mlock / memlock)",
        "opt_row_baloo": "再生中の KDE ファイル検索 (baloo) 一時停止",
        "opt_row_caproc": "CoreAudio リアルタイムスレッド (IOProc)",
        "opt_row_engine": "独立純 C 再生エンジン (pure-audio-engine)",
        "opt_row_hal": "CoreAudio HAL / Zero-Copy 診断",
        "opt_row_caf": "再生中のスリープ・省電力抑止 (IOKit / caffeinate)",
        "opt_row_mac_bg": "バックグラウンド高負荷プロセス",
        "opt_btn_setup": "OS権限をセットアップ（管理者パスワード入力）…",
        "opt_setup_note": (
            "未設定のままでも再生は停止しません（gracefully 無効化）。"
            "セットアップは /etc/security/limits.d への "
            "rtprio 90 / memlock unlimited 書き込みです。"
        ),
        "opt_box_sw": "適用スイッチ",
        "opt_chk_enable": "再生時に最適化を適用",
        "opt_chk_rt": "SCHED_FIFO (rtprio) — リアルタイム再生スレッド",
        "opt_chk_mlock": "mlock — オンメモリ展開を物理RAMに固定",
        "opt_chk_baloo": "再生中の KDE インデックス (baloo) 停止",
        "opt_chk_caf": "スリープ抑止 (IOKit / caffeinate) — 再生中の画面・システムスリープを防止",
        "opt_chk_gc": "再生中の Python GC 一時停止 — Pure Direct 再生時の CPU スパイクを抑止",
        "opt_caf_active": "有効（画面・システムスリープ抑止中）",
        "opt_caf_iokit": "有効（IOKit ネイティブ抑止・子プロセス 0）",
        "opt_caf_standby": "停止中（再生開始時に自動適用）",
        "opt_caf_off": "オフ（スイッチ無効）",
        "opt_eng_ok": "有効（純 C 独立プロセス分離）",
        "opt_eng_off": "オフ（インプロセス dylib 使用）",
        "opt_eng_missing": "未ビルド（build_coreaudio_bridge.py で構築）",
        "opt_hal_standby": "待機中（Pure Direct 再生時に実測表示）",
        "opt_hal_active": "{mode} · {rate} · Safety {saf}f · スリップ {slips}",
        "opt_mac_bg_clean": "検出なし（静音）",
        "opt_mac_bg_busy": "{procs}",
        "opt_mac_bg_checking": "確認中…",
        "opt_rt_ok": "有効: rtprio {rlim}",
        "opt_rt_no": "OS権限未設定 — OPT ON* の原因",
        "opt_ml_unlim": "有効: unlimited",
        "opt_ml_ok": "有効: {mib} MiB",
        "opt_ml_no": "OS権限未設定 ({mk} KiB)",
        "opt_baloo_on": "有効（再生中に suspend）",
        "opt_baloo_off": "無効",
        "opt_caproc_ok": "自動適用済み（OS が管理）",
        "opt_linux_line": "rtprio: {rt}  memlock: {mk} KiB  baloo: {baloo}",
        "opt_not_set": "未設定 (0)",
        "opt_mac_ml_no": (
            "mlock: OS 権限未設定 ({mk} KiB) — オンメモリ展開時の RAM 固定のみ"
            "自動的にスキップされます（再生自体は続きます）。"
        ),
        "opt_mac_ml_ok": (
            "mlock: 有効 ({size}) — 再生中のオンメモリ領域は物理 RAM に固定されます。"
        ),
        "opt_mac_lines": (
            "{ml}\nCoreAudio リアルタイムスレッド (IOProc): 自動適用済み（OS が管理）\n"
            "スリープ抑止 (caffeinate): {caf}\n{bg}"
        ),
        "opt_setup_title": "SysOptimizer — OS権限セットアップ",
        "opt_setup_ok": (
            "設定が完了しました。\n"
            "有効化には KDE セッションのログアウト（または再起動）後、"
            "再ログインしてください。アプリの終了・再起動だけでは反映されません。\n"
            "再ログイン後に OPT ON* の * が消え、完全有効化されます"
            "（確認: ターミナルで ulimit -r → 90、ulimit -l → unlimited）。"
        ),
        "opt_setup_fail": (
            "セットアップは完了しませんでした (exit {code})。"
            "下のコマンドを端末で手動実行してください。"
        ),
        "lang_box": "設定メニューの表示言語 (Settings Language)",
        "lang_ja_title": "日本語 (Japanese)",
        "lang_ja_desc": "設定メニュー内を日本語で表示します（デフォルト）",
        "lang_en_title": "English",
        "lang_en_desc": "設定メニュー内を英語で表示します",
        "lang_note": (
            "※ この設定は Settings ダイアログ内の表示言語のみを切り替えます。\n"
            "   タブ名およびメイン画面の表示は常に英語表記のまま維持されます。"
        ),
        "sc_hint": (
            "キー欄をクリックして新しいキーを押すとショートカットを変更できます"
            "（Esc でキャンセル / Backspace で割り当て解除）。"
        ),
        "sc_grp_playback": "再生コントロール",
        "sc_grp_view": "画面・表示・操作",
        "sc_press": "キーを入力…",
        "sc_unset": "未設定",
        "sc_reset_btn": "デフォルトに戻す",
        "sc_reset_done": "すべてのショートカットを初期値に戻しました。",
        "sc_reassigned": "「{seq}」を割り当てました（重複していた「{other}」は解除されました）。",
        "sc_saved": "「{action}」を {seq} に変更しました。",
        "sc_cleared": "「{action}」のショートカットを解除しました。",
        "upd_env_standalone": "単体アプリ",
        "upd_env_dev": "開発モード",
        "upd_env_line": "環境: {os} / {arch}（{mode}）",
        "upd_target_line": "更新先: {path}",
        "upd_btn_releases": "GitHub Releases ↗",
        "upd_box_gh": "GitHub Releases から更新（推奨・数秒）",
        "upd_gh_desc": "ビルド済み単体アプリ（ZIP）を取得し、SHA-256 検証・自動差し替え・再起動まで行います。",
        "upd_btn_check": "最新を確認",
        "upd_btn_checking": "確認中…",
        "upd_btn_install": "1クリックで更新",
        "upd_btn_reinstall": "再インストール",
        "upd_idle": "「最新を確認」を押すと GitHub Releases の最新バージョンを確認します。",
        "upd_available": "新しいバージョン {tag} が利用可能です（現在: v{cur}）",
        "upd_latest": "最新バージョン ({tag}) を使用中です。",
        "upd_no_asset": "現在の CPU ({arch}) 向け macOS ZIP アセットがリリースに見つかりませんでした。",
        "upd_mac_only_tip": "1クリック自動適用は macOS 専用です（Linux は git pull / uv sync をご利用ください）",
        "upd_box_local": "ローカルリポジトリからビルド＆更新（開発者向け）",
        "upd_local_desc": "scripts/update-mac.sh を実行し、git pull → ビルド → /Applications/Pure Player.app 更新まで全自動で行います。",
        "upd_repo_ph": "/Users/.../pure_player",
        "upd_btn_browse": "参照…",
        "upd_btn_save_repo": "設定",
        "upd_repo_saved": "ローカルリポジトリパスを保存しました。",
        "upd_repo_cleared": "パス設定をクリアしました。",
        "upd_btn_local": "ローカルからビルド＆更新",
        "upd_local_hint_mac": "最新コミットをローカル環境で即座にビルド反映します。",
        "upd_local_hint_nonmac": "※ ローカル Mac ビルド更新は macOS 環境でのみ有効です。",
        "upd_starting_gh": "GitHub Releases からのアップデートを開始しています…",
        "upd_starting_local": "ローカルリポジトリからのビルド＆更新を開始しています…",
        "upd_restarting": "準備完了 — Pure Player を安全に終了して最新版へ差し替え・再起動します…",
        "upd_browse_title": "Pure Player ローカルリポジトリフォルダを選択",
    },
    "en": {
        "vis_box": "Text Visibility",
        "vis_now_std": "Current Text Visibility: Standard (Active)",
        "vis_now_bold": "Current Text Visibility: Bold Text (Active)",
        "vis_meta_std": "UI Scale fixed at 100% · Standard font weight across menus, buttons, and track lists",
        "vis_meta_bold": "UI Scale fixed at 100% · Bold typography across the main UI (excluding Settings & COVER VIEW)",
        "vis_std_title": "Standard",
        "vis_std_desc": "Default font weight for menus, buttons, and track lists",
        "vis_bold_title": "Bold Text (High Legibility)",
        "vis_bold_desc": (
            "Makes menus, buttons, and track lists bold across the main UI "
            "(headings & active rows stay emphasized)"
        ),
        "cv_box": "COVER VIEW",
        "cv_vis_lbl": "Visualizer:",
        "cv_fs_hide": "Auto-hide controls after 3s of inactivity in fullscreen",
        "win_box": "Window && Startup",
        "win_geo_chk": "Remember and restore window size, position, and maximized state",
        "win_resume_chk": "Restore last playback queue and track position in standby (no auto-play)",
        "lib_root": "Current Root:",
        "lib_stats": "Library: {al} albums / {tr} tracks",
        "lib_autoscan": "Auto-scan library on startup (incremental update)",
        "lib_recent_lbl": "\"Recently Added\" window:",
        "lib_days": "{d} days",
        "discogs_ph": "Discogs Personal Access Token (optional)",
        "discogs_hint": (
            "Note: Without a token, covers are fetched via iTunes + "
            "MusicBrainz / Cover Art Archive. Discogs is used as a 3rd "
            "fallback only when a token is provided (stored masked in settings.json)."
        ),
        "cover_progress_lbl": "Progress:",
        "cover_idle": "Not run yet.",
        "cover_scanning": "Running — scanning target albums…",
        "cover_running": "Running {done} / {total} — Saved: {saved} / Skipped: {skipped} / Unmatched: {unmatched}",
        "cover_done": "{verb} {done} / {total} — Saved: {saved} / Skipped: {skipped} / Unmatched: {unmatched}",
        "cover_verb_cancel": "Cancelled",
        "cover_verb_ok": "Completed",
        "audio_box_out": "Playback Mode / Output",
        "audio_mode_lbl": "Playback Mode:",
        "audio_dac_lbl": "Priority DAC:",
        "audio_dac_auto": "Auto (Select USB DAC automatically)",
        "audio_bridge_note": (
            "libcoreaudio_bridge.dylib is not built, so Pure Direct "
            "(CoreAudio Exclusive) is unavailable. Playback will use shared "
            "output (build with scripts/build_coreaudio_bridge.py)."
        ),
        "audio_buf_lbl": "Pure Direct Buffer:",
        "audio_buf_note": (
            "Hardware output ring buffer duration. Increase if dropouts occur "
            "at high sample rates."
        ),
        "audio_ram_lbl": "RAM Playback (Cache Cap):",
        "audio_ram_note": (
            "Preloads audio tracks into RAM to eliminate disk access during "
            "playback and track changes (LRU managed; background preload fills up to the cap)."
        ),
        "audio_ca_io_lbl": "CoreAudio I/O Buffer:",
        "audio_ca_io_auto": "Auto-Max (up to 4096 frames · Recommended)",
        "audio_ca_io_os": "OS Default",
        "audio_settle_lbl": "Rate-Switch Settle:",
        "audio_settle_0": "0 ms (Immediate)",
        "audio_settle_200": "200 ms (Recommended)",
        "audio_settle_500": "500 ms (External Clock / DDC)",
        "audio_preload_lbl": "Pure Direct Preload:",
        "audio_preload_before": "Preload album before play (Zero disk I/O during play · Recommended)",
        "audio_preload_track": "Current track only (Fast start, no background I/O)",
        "audio_preload_bg": "Continuous background preload during playback",
        "audio_silence": (
            "Pure Silence Mode (Pause FFT, spectrum, and idle timers "
            "during Pure Direct)"
        ),
        "audio_ultra_silence": (
            "Ultra Silence Mode (Freeze elapsed time && seek bar during "
            "Pure Direct — 0 wakeups/s)"
        ),
        "audio_isolated_engine": (
            "Isolated Pure-C Playback Engine (Separate pure-audio-engine "
            "process · Recommended)"
        ),
        "audio_dsd_lbl": "DSD Playback Mode:",
        "audio_dsd_pcm": "PCM Conversion Decode (ffmpeg · 100% compatible)",
        "audio_dsd_dop": "DoP v1.1 Native (Pure Direct Bit-Perfect)",
        "audio_dsd_note": (
            "DoP v1.1 operates only with Pure Direct bit-perfect integer output "
            "(24/32-bit; DSD64–256 compatible DACs, etc.) and "
            "safely falls back to PCM conversion in Desktop/DSP mode or on unsupported devices."
        ),
        "audio_ram_live_lbl": "Current RAM Cache:",
        "cache_playing": "{mb:,} MB / {cap:,} MB ({entries} tracks{ex})",
        "cache_standby": "{mb:,} MB / {cap:,} MB ({entries} tracks · Standby{ex})",
        "cache_empty": "0 MB / {cap:,} MB (Standby)",
        "cache_mlock": " • mlock",
        "cache_clear_btn": "Clear RAM Cache",
        "opt_box_status": "Current Optimization Status",
        "opt_row_rt": "Real-time Thread Priority (SCHED_FIFO / rtprio)",
        "opt_row_mlock": "RAM Memory Lock (mlock / memlock)",
        "opt_row_baloo": "Suspend KDE File Indexing (baloo) During Playback",
        "opt_row_caproc": "CoreAudio Real-time Thread (IOProc)",
        "opt_row_engine": "Isolated Pure-C Playback Engine (pure-audio-engine)",
        "opt_row_hal": "CoreAudio HAL / Zero-Copy Diagnostics",
        "opt_row_caf": "Sleep / Power-Saving Prevention (IOKit / caffeinate)",
        "opt_row_mac_bg": "Background Noise Daemons",
        "opt_btn_setup": "Setup OS Privileges (Admin Password Required)…",
        "opt_setup_note": (
            "Playback still works without these privileges (gracefully disabled). "
            "Setup writes rtprio 90 / memlock unlimited to /etc/security/limits.d."
        ),
        "opt_box_sw": "Optimization Switches",
        "opt_chk_enable": "Apply optimizations during playback",
        "opt_chk_rt": "SCHED_FIFO (rtprio) — Real-time playback thread",
        "opt_chk_mlock": "mlock — Pin in-memory audio buffers in physical RAM",
        "opt_chk_baloo": "Suspend KDE indexer (baloo) during playback",
        "opt_chk_caf": "Prevent sleep (IOKit / caffeinate) — Keep display and system awake during playback",
        "opt_chk_gc": "Pause Python GC during playback — Prevent CPU spikes in Pure Direct",
        "opt_caf_active": "Active (preventing display & system sleep)",
        "opt_caf_iokit": "Active (Native IOKit · 0 child processes)",
        "opt_caf_standby": "Standby (applied automatically on playback)",
        "opt_caf_off": "Off (switch disabled)",
        "opt_eng_ok": "Active (Isolated Pure-C process)",
        "opt_eng_off": "Off (Using in-process dylib)",
        "opt_eng_missing": "Not built (run build_coreaudio_bridge.py)",
        "opt_hal_standby": "Standby (live metrics shown during Pure Direct)",
        "opt_hal_active": "{mode} · {rate} · Safety {saf}f · Slips {slips}",
        "opt_mac_bg_clean": "None detected (Quiet)",
        "opt_mac_bg_busy": "{procs}",
        "opt_mac_bg_checking": "Checking…",
        "opt_rt_ok": "Active: rtprio {rlim}",
        "opt_rt_no": "OS privilege not set — causes OPT ON*",
        "opt_ml_unlim": "Active: unlimited",
        "opt_ml_ok": "Active: {mib} MiB",
        "opt_ml_no": "OS privilege not set ({mk} KiB)",
        "opt_baloo_on": "Enabled (suspends during playback)",
        "opt_baloo_off": "Disabled",
        "opt_caproc_ok": "Managed automatically by OS",
        "opt_linux_line": "rtprio: {rt}  memlock: {mk} KiB  baloo: {baloo}",
        "opt_not_set": "not set (0)",
        "opt_mac_ml_no": (
            "mlock: OS privilege not set ({mk} KiB) — RAM pinning is skipped "
            "automatically (playback continues normally)."
        ),
        "opt_mac_ml_ok": (
            "mlock: Active ({size}) — In-memory playback buffers are pinned in physical RAM."
        ),
        "opt_mac_lines": (
            "{ml}\nCoreAudio Real-time Thread (IOProc): Managed automatically by OS\n"
            "Prevent sleep (caffeinate): {caf}\n{bg}"
        ),
        "opt_setup_title": "SysOptimizer — OS Privilege Setup",
        "opt_setup_ok": (
            "Setup complete.\n"
            "Log out (or reboot) your KDE session and log back in for changes to take effect "
            "(restarting the app alone is not enough).\n"
            "After re-login, the * in OPT ON* disappears "
            "(verify in Terminal: ulimit -r → 90, ulimit -l → unlimited)."
        ),
        "opt_setup_fail": (
            "Setup did not complete (exit {code}). "
            "Please run the command below manually in Terminal."
        ),
        "lang_box": "Settings Display Language",
        "lang_ja_title": "日本語 (Japanese)",
        "lang_ja_desc": "Display Settings menu in Japanese (default)",
        "lang_en_title": "English",
        "lang_en_desc": "Display Settings menu in English",
        "lang_note": (
            "Note: This setting changes only the text inside the Settings dialog.\n"
            "Tab names and the main application UI always remain in English."
        ),
        "sc_hint": (
            "Click any key badge and press a new key to rebind "
            "(Esc to cancel, Backspace to clear)."
        ),
        "sc_grp_playback": "Playback Controls",
        "sc_grp_view": "Views & Controls",
        "sc_press": "Press key…",
        "sc_unset": "Unassigned",
        "sc_reset_btn": "Reset to Defaults",
        "sc_reset_done": "All shortcuts have been reset to defaults.",
        "sc_reassigned": "Assigned \"{seq}\" (cleared conflict on \"{other}\").",
        "sc_saved": "Updated \"{action}\" to {seq}.",
        "sc_cleared": "Cleared shortcut for \"{action}\".",
        "upd_env_standalone": "Standalone App",
        "upd_env_dev": "Dev Mode",
        "upd_env_line": "Environment: {os} / {arch} ({mode})",
        "upd_target_line": "Install target: {path}",
        "upd_btn_releases": "GitHub Releases ↗",
        "upd_box_gh": "Update from GitHub Releases (Recommended · Seconds)",
        "upd_gh_desc": "Downloads the prebuilt macOS ZIP, verifies SHA-256, swaps Pure Player.app, and relaunches.",
        "upd_btn_check": "Check for Updates",
        "upd_btn_checking": "Checking…",
        "upd_btn_install": "Update in 1 Click",
        "upd_btn_reinstall": "Reinstall",
        "upd_idle": "Click \"Check for Updates\" to query the latest GitHub Release.",
        "upd_available": "New version {tag} is available (current: v{cur})",
        "upd_latest": "You are on the latest version ({tag}).",
        "upd_no_asset": "No macOS ZIP asset found for this CPU ({arch}).",
        "upd_mac_only_tip": "1-click self-update is macOS-only (on Linux, use git pull && uv sync).",
        "upd_box_local": "Build && Update from Local Repository (Developers)",
        "upd_local_desc": "Runs scripts/update-mac.sh to git pull, build Pure Player.app, replace /Applications/Pure Player.app, and relaunch.",
        "upd_repo_ph": "/Users/.../pure_player",
        "upd_btn_browse": "Browse…",
        "upd_btn_save_repo": "Save",
        "upd_repo_saved": "Local repository path saved.",
        "upd_repo_cleared": "Local repository path cleared.",
        "upd_btn_local": "Build && Update Locally",
        "upd_local_hint_mac": "Builds and installs the latest local commit immediately.",
        "upd_local_hint_nonmac": "Note: Local macOS build update is available only on macOS.",
        "upd_starting_gh": "Starting update from GitHub Releases…",
        "upd_starting_local": "Starting local repository build && update…",
        "upd_restarting": "Ready — quitting Pure Player cleanly to apply update and relaunch…",
        "upd_browse_title": "Select Pure Player Local Repository Folder",
    },
}


def _dialog_qss() -> str:
    """Readable Settings dialog typography with brightened explanatory text.
    Explicitly resets font-weight inside #settingsDialog so enabling Bold Text
    in the main UI never alters Settings typography or fixed dialog sizing."""
    return f"""
QDialog#settingsDialog {{ background: {S.PANEL}; font-weight: 400; }}
QDialog#settingsDialog * {{ font-weight: 400; }}
QLabel {{ color: {S.TEXT}; font-size: 14px; font-weight: 400; }}
QLabel[cls="dim"] {{ color: {S.TEXT_SUB}; font-size: 13px; font-weight: 400; }}
QLabel[cls="mono"] {{ font-family: {S.mono_font()};
    font-size: 14px; color: {S.TEXT_MED}; font-weight: 400; }}
QCheckBox, QRadioButton {{ color: {S.TEXT}; font-size: 14px;
    font-weight: 400; spacing: 8px; }}
QDialog#settingsDialog QGroupBox {{ color: {S.TEXT_MED}; font-size: 15px;
    font-weight: 700; border: 1px solid {S.BORDER};
    border-radius: 8px; margin-top: 14px; padding: 8px; }}
QDialog#settingsDialog QGroupBox::title {{ subcontrol-origin: margin; left: 10px;
    padding: 0 4px; color: {S.ACCENT}; font-weight: 700; }}
QTabWidget::pane {{ border: 1px solid {S.BORDER};
    border-radius: 6px; }}
QDialog#settingsDialog QTabBar::tab {{ background: {S.BASE}; color: {S.TEXT_DIM};
    border: 1px solid {S.BORDER}; border-bottom: none;
    border-top-left-radius: 6px; border-top-right-radius: 6px;
    padding: 9px 15px; font-size: 13px; font-weight: 700; }}
QDialog#settingsDialog QTabBar::tab:selected {{ background: {S.PANEL};
    color: {S.ACCENT}; border-color: {S.ACCENT}; }}
QDialog#settingsDialog QTabBar::tab:hover {{ color: {S.TEXT}; }}
QComboBox {{ background: {S.SURFACE}; color: {S.TEXT};
    border: 1px solid {S.BORDER}; border-radius: 6px;
    padding: 7px 10px; font-size: 14px; min-height: 20px; }}
QComboBox:hover {{ border-color: {S.ACCENT}; }}
QComboBox:focus {{ border: 1px solid {S.BORDER}; }}
QComboBox QAbstractItemView {{ background: {S.SURFACE};
    color: {S.TEXT}; border: 1px solid {S.BORDER};
    selection-background-color: {S.SURFACE};
    selection-color: {S.ACCENT}; font-size: 14px; }}
QDialog#settingsDialog QPushButton {{ background: {S.SURFACE}; color: {S.TEXT};
    border: 1px solid {S.BORDER}; border-radius: 6px;
    padding: 9px 16px; font-size: 14px; font-weight: 600; }}
QDialog#settingsDialog QPushButton:hover {{ border-color: {S.ACCENT}; color: {S.ACCENT}; }}
QDialog#settingsDialog QRadioButton[cls="scaleCard"] {{ background: {S.PANEL};
    border: 2px solid {S.BORDER}; border-radius: 10px;
    padding: 12px 14px; font-size: 15px; font-weight: 700;
    color: {S.TEXT_MED}; }}
QDialog#settingsDialog QRadioButton[cls="scaleCard"]::indicator {{
    subcontrol-origin: padding; subcontrol-position: left center; }}
QDialog#settingsDialog QRadioButton[cls="scaleCard"]:hover {{ border-color: {S.TEXT_DIM}; }}
QDialog#settingsDialog QRadioButton[cls="scaleCard"]:checked {{ border-color: {S.ACCENT};
    background: rgba(212, 163, 89, 30); color: {S.TEXT}; }}
QDialog#settingsDialog QLabel[cls="scaleTitle"] {{ background: transparent;
    font-size: 15px; font-weight: 700; color: {S.TEXT}; }}
QDialog#settingsDialog QLabel[cls="scaleDesc"] {{ background: transparent;
    font-size: 13px; font-weight: 400; color: {S.TEXT_SUB}; }}
QLabel#lblVisibilityNow {{ background: rgba(52, 211, 153, 22);
    border: 1px solid {S.SUCCESS}; border-radius: 10px;
    padding: 12px 16px; }}
QDialog#settingsDialog QPushButton#btnOptSetup {{ color: {S.ACCENT};
    border: 1px solid {S.ACCENT}; }}
QDialog#settingsDialog QPushButton#btnClearRamCache {{ padding: 0px 14px; font-size: 14px;
    font-weight: 600; }}
QCheckBox:disabled {{ color: {S.TEXT_DIM}; }}
QProgressBar#coverProgress {{ background: #232834;
    border: 1px solid {S.BORDER}; border-radius: 4px;
    min-height: 6px; max-height: 8px; text-align: left; }}
QProgressBar#coverProgress::chunk {{ background: {S.ACCENT};
    border-radius: 3px; }}
QFrame#updVersionCard {{ background: {S.BASE};
    border: 1px solid {S.BORDER}; border-radius: 8px; }}
QDialog#settingsDialog QPushButton#btnUpdateGithub {{
    background: rgba(52, 211, 153, 30); color: {S.SUCCESS};
    border: 1px solid {S.SUCCESS}; font-weight: 700; }}
QDialog#settingsDialog QPushButton#btnUpdateGithub:hover {{
    background: rgba(52, 211, 153, 52); color: {S.TEXT}; }}
QDialog#settingsDialog QPushButton#btnUpdateGithub:disabled {{
    background: {S.SURFACE}; color: {S.TEXT_DIM};
    border-color: {S.BORDER}; }}
QPlainTextEdit#txtUpdateLog {{ background: #10131A; color: {S.TEXT_MED};
    border: 1px solid {S.BORDER}; border-radius: 6px;
    font-family: {S.mono_font()}; font-size: 11px; padding: 6px; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
"""


def _badge_css(color: str) -> str:
    return (f"color: {color}; border: 1px solid {color};"
            f" border-radius: 6px; padding: 5px 12px;"
            f" font-weight: 700; font-size: 13px;"
            f" background: rgba(255, 255, 255, 12);")


_MOD_KEYS = {
    Qt.Key.Key_Shift,
    Qt.Key.Key_Control,
    Qt.Key.Key_Alt,
    Qt.Key.Key_Meta,
    Qt.Key.Key_AltGr,
}


class _ShortcutKeyButton(QPushButton):
    """Keycap-styled shortcut recorder button (Esc cancels, Backspace clears)."""

    keyChanged = Signal(str)

    def __init__(self, seq: str = "", parent=None):
        super().__init__(parent)
        self._seq = _sc.normalize_key(seq)
        self._recording = False
        self._prompt = "キーを入力…"
        self._unset = "未設定"
        self.setFixedWidth(134)
        self.setFixedHeight(30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self._begin_record)
        self._refresh_visual()

    @property
    def recording(self) -> bool:
        return self._recording

    def sequence(self) -> str:
        return self._seq

    def set_texts(self, prompt: str, unset: str) -> None:
        self._prompt = prompt
        self._unset = unset
        self._refresh_visual()

    def set_sequence(self, seq: str) -> None:
        self._seq = _sc.normalize_key(seq)
        self._recording = False
        self._refresh_visual()

    def _begin_record(self) -> None:
        self._recording = True
        self.setFocus()
        self._refresh_visual()

    def _refresh_visual(self) -> None:
        if self._recording:
            self.setText(self._prompt)
            self.setStyleSheet(
                f"QPushButton {{ background: rgba(212, 163, 89, 34);"
                f" color: {S.ACCENT}; border: 1px solid {S.ACCENT};"
                f" border-radius: 6px; font-family: {S.mono_font()};"
                f" font-size: 12px; font-weight: 700; padding: 2px 8px; }}")
        elif self._seq:
            self.setText(self._seq)
            self.setStyleSheet(
                f"QPushButton {{ background: {S.BASE}; color: {S.TEXT};"
                f" border: 1px solid {S.BORDER}; border-radius: 6px;"
                f" font-family: {S.mono_font()}; font-size: 12px;"
                f" font-weight: 600; padding: 2px 8px; }}"
                f"QPushButton:hover {{ border-color: {S.ACCENT};"
                f" color: {S.ACCENT}; }}")
        else:
            self.setText(self._unset)
            self.setStyleSheet(
                f"QPushButton {{ background: {S.BASE}; color: {S.TEXT_DIM};"
                f" border: 1px dashed {S.BORDER}; border-radius: 6px;"
                f" font-size: 12px; padding: 2px 8px; }}"
                f"QPushButton:hover {{ border-color: {S.ACCENT};"
                f" color: {S.TEXT}; }}")

    def keyPressEvent(self, ev) -> None:  # noqa: N802
        if not self._recording:
            super().keyPressEvent(ev)
            return
        k = Qt.Key(ev.key())
        if k in _MOD_KEYS or k == Qt.Key.Key_unknown:
            ev.accept()
            return
        if k == Qt.Key.Key_Escape:
            self._recording = False
            self._refresh_visual()
            ev.accept()
            return
        if k in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            self._seq = ""
            self._recording = False
            self._refresh_visual()
            self.keyChanged.emit("")
            ev.accept()
            return
        mods = ev.modifiers() & (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.ShiftModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        # Drop Shift for printable punctuation like '?' or '!' (which already
        # encodes Shift in its keysym), while keeping Shift for letters,
        # digits, arrows, and named keys (e.g. Shift+Left).
        txt = ev.text()
        if (mods == Qt.KeyboardModifier.ShiftModifier
                and txt and len(txt) == 1 and txt.isprintable()
                and not txt.isalnum() and not txt.isspace()):
            mods = Qt.KeyboardModifier.NoModifier
        comb = QKeyCombination(mods, k)
        seq = QKeySequence(comb).toString(
            QKeySequence.SequenceFormat.PortableText)
        self._seq = _sc.normalize_key(seq)
        self._recording = False
        self._refresh_visual()
        self.keyChanged.emit(self._seq)
        ev.accept()

    def focusOutEvent(self, ev) -> None:  # noqa: N802
        if self._recording:
            self._recording = False
            self._refresh_visual()
        super().focusOutEvent(ev)


class _UpdateTabBar(QTabBar):
    """QTabBar with amber-glow blink highlight on the Update tab."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._glow_idx = -1
        self._glow_active = False
        self._glow_bright = False

    def set_update_glow(self, tab_index: int, active: bool,
                        bright: bool) -> None:
        self._glow_idx = int(tab_index)
        self._glow_active = bool(active)
        self._glow_bright = bool(bright)
        if 0 <= self._glow_idx < self.count():
            if self._glow_active:
                self.setTabTextColor(
                    self._glow_idx,
                    QColor("#F4C26B" if self._glow_bright else S.ACCENT),
                )
            else:
                self.setTabTextColor(self._glow_idx, QColor())
        self.update()

    def paintEvent(self, ev) -> None:  # noqa: N802
        super().paintEvent(ev)
        if (not self._glow_active
                or not (0 <= self._glow_idx < self.count())):
            return
        r = self.tabRect(self._glow_idx)
        if not r.isValid():
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = (QColor(212, 163, 89, 64) if self._glow_bright
                else QColor(212, 163, 89, 20))
        border = (QColor("#F4C26B") if self._glow_bright
                  else QColor(212, 163, 89, 140))
        pen = QPen(border, 2.0 if self._glow_bright else 1.0)
        p.setPen(pen)
        p.setBrush(fill)
        p.drawRoundedRect(r.adjusted(1, 1, -1, 0), 6, 6)
        p.end()


class SettingsDialog(QDialog):
    TAB_SYSOPT = 3  # Display 0 / Library 1 / Audio 2 / SysOpt 3 / Shortcuts 4 / Language 5 / Update 6
    TAB_SHORTCUTS = 4
    TAB_LANGUAGE = 5
    TAB_UPDATE = 6
    _optProbeDone = Signal(int, object)  # (gen, list[tuple[str, str]])
    _updCheckDone = Signal(object)       # ReleaseCheckResult
    _updProgress = Signal(str, int, str) # (phase, pct -1..100, msg)
    _updLog = Signal(str)
    _updFinished = Signal(bool, bool, str)  # (ok, restarting, msg)

    def __init__(self, win, parent=None):
        super().__init__(parent or win)
        self.win = win
        self.setObjectName("settingsDialog")
        self._lang = str(win.settings.get("settings_lang", "ja") or "ja")
        if self._lang not in ("ja", "en"):
            self._lang = "ja"
        self._opt_rows: dict = {}
        self._audio_rows: dict = {}
        self._vis_card_labels: dict = {}
        self._lang_card_labels: dict = {}
        self._sc_rows: dict[str, tuple[QLabel, _ShortcutKeyButton]] = {}
        self._tab_bodies: list[QWidget] = []
        self._cover_status_full: str = ""
        self._mac_bg_probes: list[tuple[str, str]] | None = None
        self._opt_probe_gen: int = 0
        self._opt_probe_busy: bool = False
        self._opt_probe_ts: float = 0.0
        self._size_locked: bool = False
        self._upd_available: bool = False
        self._upd_version: str = ""
        self._upd_blink_paused: bool = False
        self._upd_blink_phase: bool = True
        self._upd_checking: bool = False
        self._upd_running: bool = False
        self._upd_last_result: updater.ReleaseCheckResult | None = None
        self._upd_prepared: updater.PreparedUpdate | None = None
        self._optProbeDone.connect(self._on_opt_probe_done)
        self._updCheckDone.connect(self._on_upd_check_done)
        self._updProgress.connect(self._on_upd_progress)
        self._updLog.connect(self._on_upd_log)
        self._updFinished.connect(self._on_upd_finished)
        self.setWindowTitle("Settings")
        self.setModal(False)
        self.setStyleSheet(_dialog_qss())
        lay = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.setObjectName("settingsTabs")
        self._tab_bar = _UpdateTabBar(self.tabs)
        self.tabs.setTabBar(self._tab_bar)
        for factory, name in ((self._display_tab, "Display"),
                              (self._library_tab, "Library"),
                              (self._audio_tab, "Audio Output"),
                              (self._optimizer_tab, "SysOptimizer"),
                              (self._shortcuts_tab, "Shortcuts"),
                              (self._language_tab, "Language"),
                              (self._update_tab, "Update")):
            body = factory()
            self._tab_bodies.append(body)
            self.tabs.addTab(self._scrollify(body), name)
        self._upd_blink_timer = QTimer(self)
        self._upd_blink_timer.setInterval(700)
        self._upd_blink_timer.timeout.connect(self._tick_upd_tab_blink)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        lay.addWidget(self.tabs)
        self.win.coverProgress.connect(self._cover_sync)
        self.win.coverDone.connect(lambda _s, _c: self._cover_sync())
        # Live-refresh SysOptimizer badges (HAL diag & sleep suppression)
        # while the dialog is visible without blocking or adding timers.
        pl = getattr(self.win, "player", None)
        if pl is not None:
            for sig_name in ("pathChanged", "stateChanged", "trackChanged"):
                sig = getattr(pl, sig_name, None)
                if sig is not None:
                    sig.connect(self._on_player_opt_update)
        self.refresh_from_state()
        self._lock_dialog_size()

    def _t(self, key: str, **kw) -> str:
        tbl = _TR.get(self._lang, _TR["ja"])
        txt = tbl.get(key, _TR["ja"].get(key, key))
        return txt.format(**kw) if kw else txt

    @staticmethod
    def _scrollify(inner: QWidget) -> QScrollArea:
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.Shape.NoFrame)
        sa.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        sa.setWidget(inner)
        return sa

    def _lock_dialog_size(self) -> None:
        """Measure EVERY tab across BOTH Japanese and English once, unify
        cross-language column/hint bounds, and lock the dialog to that
        exact fixed size so toggling Language never shifts width or height
        by even 1 px and no tab ever needs a scrollbar."""
        orig_lang = self._lang
        prev_sync = self._syncing
        self._syncing = True
        max_w = 980
        max_h = 720
        max_col0 = LABEL_W
        max_hint_h = 0
        try:
            self.ensurePolished()
            labels = getattr(self, "_lib_col0_labels", ())
            hint = getattr(self, "lblCoverHint", None)
            # First pass: determine common Library col0 width & hint height
            # across JA and EN so both languages share identical geometry.
            for code in ("ja", "en"):
                self._lang = code
                self._apply_language(skip_layout=True)
                if labels:
                    for lb in labels:
                        lb.setMinimumWidth(0)
                        lb.setMaximumWidth(16777215)
                    max_col0 = max(
                        max_col0, *(lb.sizeHint().width() for lb in labels))
                if hint is not None:
                    need = hint.fontMetrics().boundingRect(
                        QRect(0, 0, 640, -1),
                        int(Qt.TextFlag.TextWordWrap), hint.text()).height()
                    max_hint_h = max(max_hint_h, need + 12)
            self._fixed_lib_col0 = max_col0 + 4
            self._fixed_hint_h = max_hint_h
            self._sync_lib_col_width()
            if hint is not None and max_hint_h > 0:
                hint.setMinimumHeight(max_hint_h)
            # Second pass: measure all 5 tabs under both JA and EN with the
            # unified column/hint bounds applied.
            self._sync_ram_row_height()
            for code in ("ja", "en"):
                self._lang = code
                self._apply_language(skip_layout=True)
                for body in self._tab_bodies:
                    body.ensurePolished()
                    lay = body.layout()
                    if lay is not None:
                        lay.activate()
                    sh = body.sizeHint()
                    max_w = max(max_w, sh.width() + 72)
                    max_h = max(max_h, sh.height() + 96)
            # Restore original language cleanly
            self._lang = orig_lang
            self._apply_language(skip_layout=True)
        finally:
            self._syncing = prev_sync
        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            avail = scr.availableGeometry()
            if avail.isValid() and avail.width() >= 1100 and avail.height() >= 760:
                max_w = min(max_w, int(avail.width() * 0.94))
                max_h = min(max_h, int(avail.height() * 0.94))
        self.setFixedSize(max_w, max_h)
        self._size_locked = True

    def _fit_dialog_size(self) -> None:
        """Backward-compatible wrapper: once locked, dialog geometry never
        changes on language toggles or re-opens."""
        if not self._size_locked:
            self._lock_dialog_size()

    def _lib_counts(self) -> tuple[int, int]:
        """Fast O(1) SQLite COUNT(*) for Library stats (never loads/sorts
        all album rows on the GUI thread)."""
        db = self.win.db.db
        n_al = int(db.execute("SELECT COUNT(*) c FROM albums").fetchone()["c"])
        n_tr = int(db.execute("SELECT COUNT(*) c FROM tracks").fetchone()["c"])
        return n_al, n_tr

    @staticmethod
    def _setup_form(fl: QFormLayout) -> None:
        """macOS QFormLayout defaults to FieldsStayAtSizeHint + centered
        alignment, which squeezes the right column (progress bar, status
        text, token field) to ~120px. Force left-aligned expanding fields
        on every platform."""
        fl.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        fl.setFormAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        fl.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    # ---------- showEvent / resizeEvent / tab change ----------
    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if not self._size_locked:
            self._lock_dialog_size()
        if self._cover_status_full:
            self._set_status_line(self._cover_status_full)
        if hasattr(self, "_cache_timer"):
            if not self._cache_timer.isActive():
                self._cache_timer.start(1000)
            self._cache_live()
        if self.tabs.currentIndex() == self.TAB_SYSOPT:
            self._opt_status()
        self._sync_upd_tab_blink()

    def _on_player_opt_update(self, *_args) -> None:
        if self.isVisible() and self.tabs.currentIndex() == self.TAB_SYSOPT:
            self._opt_status()

    def resizeEvent(self, ev) -> None:  # noqa: N802
        super().resizeEvent(ev)
        if getattr(self, "_cover_status_full", ""):
            self._set_status_line(self._cover_status_full)

    def _on_tab_changed(self, idx: int) -> None:
        if getattr(self, "_cover_status_full", ""):
            self._set_status_line(self._cover_status_full)
        if idx == self.TAB_SYSOPT:
            self._opt_status()

    def _fit_discogs_hint(self) -> None:
        h = getattr(self, "lblCoverHint", None)
        if h is None:
            return
        fixed = getattr(self, "_fixed_hint_h", 0)
        if fixed > 0:
            h.setMinimumHeight(fixed)
            return
        w = h.width()
        if w < 320:
            w = 640
        need = h.fontMetrics().boundingRect(
            QRect(0, 0, w, -1),
            int(Qt.TextFlag.TextWordWrap), h.text()).height()
        h.setMinimumHeight(max(h.minimumHeight(), need + 12))

    # ---------- Display (Text Visibility — 100% fixed + Bold Text) ----------
    def _display_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(14)
        self.lblVisibilityNow = QLabel()
        self.lblVisibilityNow.setObjectName("lblVisibilityNow")
        self.lblVisibilityNow.setTextFormat(Qt.TextFormat.RichText)
        self.lblVisibilityNow.setWordWrap(True)
        lay.addWidget(self.lblVisibilityNow)
        self._boxVisibility = QGroupBox(self._t("vis_box"))
        bl = QGridLayout(self._boxVisibility)
        bl.setContentsMargins(14, 12, 14, 12)
        bl.setSpacing(12)
        bl.setColumnStretch(0, 1)
        bl.setColumnStretch(1, 1)
        self.boldGroup = QButtonGroup(self)
        self.rbBoldOff = self._visibility_card(False)
        self.rbBoldOff.setObjectName("btnBoldOff")
        self.rbBoldOn = self._visibility_card(True)
        self.rbBoldOn.setObjectName("btnBoldOn")
        bl.addWidget(self.rbBoldOff, 0, 0)
        bl.addWidget(self.rbBoldOn, 0, 1)
        lay.addWidget(self._boxVisibility)

        # COVER VIEW settings
        from pure_player.ui.cover_view import VIS_LABELS, VIS_MODES
        self._boxCoverView = QGroupBox(self._t("cv_box"))
        cg = QGridLayout(self._boxCoverView)
        cg.setContentsMargins(16, 12, 16, 12)
        cg.setHorizontalSpacing(16)
        cg.setVerticalSpacing(10)
        cg.setColumnStretch(1, 1)
        self._lblCoverVisTitle = QLabel(self._t("cv_vis_lbl"))
        self.cmbCoverVis = QComboBox()
        self.cmbCoverVis.setObjectName("cfgCoverVis")
        self.cmbCoverVis.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        for m in VIS_MODES:
            self.cmbCoverVis.addItem(VIS_LABELS[m], m)
        self.cmbCoverVis.currentIndexChanged.connect(self._pick_cover_vis)
        vrow = QHBoxLayout()
        vrow.setContentsMargins(0, 0, 0, 0)
        vrow.addWidget(self.cmbCoverVis)
        vrow.addStretch(1)
        vw = QWidget()
        vw.setLayout(vrow)
        vw.setSizePolicy(QSizePolicy.Policy.Expanding,
                         QSizePolicy.Policy.Fixed)
        self.chkCoverFsHide = QCheckBox(self._t("cv_fs_hide"))
        self.chkCoverFsHide.setObjectName("cfgCoverFsHide")
        self.chkCoverFsHide.toggled.connect(self._toggle_cover_fs_hide)
        cg.addWidget(self._lblCoverVisTitle, 0, 0,
                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        cg.addWidget(vw, 0, 1)
        cg.addWidget(self.chkCoverFsHide, 1, 0, 1, 2)
        lay.addWidget(self._boxCoverView)

        # Window & Startup settings
        self._boxStartup = QGroupBox(self._t("win_box"))
        sg = QVBoxLayout(self._boxStartup)
        sg.setContentsMargins(16, 12, 16, 12)
        sg.setSpacing(10)
        self.chkRememberGeo = QCheckBox(self._t("win_geo_chk"))
        self.chkRememberGeo.setObjectName("cfgRememberGeo")
        self.chkRememberGeo.toggled.connect(self._toggle_remember_geo)
        self.chkResumeSession = QCheckBox(self._t("win_resume_chk"))
        self.chkResumeSession.setObjectName("cfgResumeSession")
        self.chkResumeSession.toggled.connect(self._toggle_resume_session)
        sg.addWidget(self.chkRememberGeo)
        sg.addWidget(self.chkResumeSession)
        lay.addWidget(self._boxStartup)

        lay.addStretch(1)
        return w

    def _visibility_card(self, bold_on: bool) -> QRadioButton:
        tkey = "vis_bold_title" if bold_on else "vis_std_title"
        dkey = "vis_bold_desc" if bold_on else "vis_std_desc"
        title = self._t(tkey)
        desc = self._t(dkey)
        b = QRadioButton()
        b.setProperty("cls", "scaleCard")
        b.setMinimumWidth(0)
        b.setMinimumHeight(96)
        b.setSizePolicy(QSizePolicy.Policy.Ignored,
                        QSizePolicy.Policy.Preferred)
        b.setAccessibleName(f"{title} {desc}")
        cl = QVBoxLayout(b)
        cl.setContentsMargins(38, 10, 14, 10)
        cl.setSpacing(4)
        lt = QLabel(title, b)
        lt.setProperty("cls", "scaleTitle")
        lt.setWordWrap(True)
        lt.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        ld = QLabel(desc, b)
        ld.setProperty("cls", "scaleDesc")
        ld.setWordWrap(True)
        ld.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        cl.addWidget(lt)
        cl.addWidget(ld)
        self._vis_card_labels[bold_on] = (b, lt, ld)
        b.toggled.connect(
            lambda checked, on=bold_on: self._on_bold_picked(on, checked))
        self.boldGroup.addButton(b)
        return b

    def _on_bold_picked(self, bold_on: bool, checked: bool) -> None:
        if self._syncing or not checked:
            return
        self.win.apply_display_style(bold_ui=bold_on)

    def _pick_cover_vis(self) -> None:
        if self._syncing:
            return
        mode = str(self.cmbCoverVis.currentData() or "silk")
        self.win.direct.set_visualizer_mode(mode)

    def _toggle_cover_fs_hide(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.set_cover_fs_autohide(bool(on))

    def _toggle_remember_geo(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.settings.set("remember_window_geometry", bool(on))

    def _toggle_resume_session(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.settings.set("resume_session", bool(on))
        if not on:
            from pure_player.core import session as _sess
            _sess.clear_session(
                _sess.session_file_path(self.win.settings.path))

    def _sync_lib_col_width(self) -> None:
        """v1.5.1a / v1.6.7: Align the left edge of the right-hand controls
        across Music Folder, Scan / Recently Added, and Album Artwork Batch
        Fetch to the widest JA/EN label in column 0."""
        grids = getattr(self, "_lib_grids", ())
        labels = getattr(self, "_lib_col0_labels", ())
        if not grids or not labels:
            return
        fixed = getattr(self, "_fixed_lib_col0", 0)
        w = (fixed if fixed > 0
             else max(LABEL_W, *(lb.sizeHint().width() for lb in labels)) + 4)
        for lb in labels:
            lb.setFixedWidth(w)
        for g in grids:
            g.setColumnMinimumWidth(0, w)

    # ---------- Library ----------
    def _library_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(14)

        box = QGroupBox("Music Folder")
        g1 = QGridLayout(box)
        g1.setContentsMargins(16, 12, 16, 12)
        g1.setHorizontalSpacing(16)
        g1.setVerticalSpacing(12)
        g1.setColumnStretch(1, 1)
        self.lblRoot = QLabel("—")
        self.lblRoot.setObjectName("cfgMusicRoot")
        self.lblRoot.setProperty("cls", "mono")
        self.lblRoot.setWordWrap(True)
        self.lblRoot.setSizePolicy(QSizePolicy.Policy.Expanding,
                                   QSizePolicy.Policy.Preferred)
        self.lblRoot.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.btnMusic = QPushButton("Music Folder…")
        self.btnMusic.setObjectName("cfgMusicFolder")
        self.btnRescan = QPushButton("Rescan Library")
        self.btnRescan.setObjectName("cfgRescan")
        self.btnMusic.clicked.connect(
            lambda: self.win.open_music_folder())
        self.btnRescan.clicked.connect(
            lambda: (self.win.start_scan(),
                     self.statusbar_hint()))
        row.addWidget(self.btnMusic)
        row.addWidget(self.btnRescan)
        row.addStretch(1)
        mw = QWidget()
        mw.setLayout(row)
        mw.setSizePolicy(QSizePolicy.Policy.Expanding,
                         QSizePolicy.Policy.Fixed)
        self.lblStats = QLabel("")
        self.lblStats.setObjectName("cfgLibStats")
        self.lblStats.setProperty("cls", "mono")
        self.lblStats.setSizePolicy(QSizePolicy.Policy.Expanding,
                                    QSizePolicy.Policy.Preferred)
        self._lblRootTitle = QLabel(self._t("lib_root"))
        g1.addWidget(self._lblRootTitle, 0, 0,
                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        g1.addWidget(self.lblRoot, 0, 1)
        g1.addWidget(mw, 1, 1)
        g1.addWidget(self.lblStats, 2, 1)
        lay.addWidget(box)

        box2 = QGroupBox("Scan / Recently Added")
        g2 = QGridLayout(box2)
        g2.setContentsMargins(16, 12, 16, 12)
        g2.setHorizontalSpacing(16)
        g2.setVerticalSpacing(12)
        g2.setColumnStretch(1, 1)
        self.chkAutoScan = QCheckBox(self._t("lib_autoscan"))
        self.chkAutoScan.setObjectName("cfgAutoScan")
        self.chkAutoScan.toggled.connect(self._toggle_auto_scan)
        self.cmbRecent = QComboBox()
        self.cmbRecent.setObjectName("cfgRecentDays")
        self.cmbRecent.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.cmbRecent.setMinimumContentsLength(8)
        for d in (30, 90, 180):
            self.cmbRecent.addItem(self._t("lib_days", d=d), d)
        self.cmbRecent.currentIndexChanged.connect(self._pick_recent)
        rrow = QHBoxLayout()
        rrow.setContentsMargins(0, 0, 0, 0)
        rrow.addWidget(self.cmbRecent)
        rrow.addStretch(1)
        rw = QWidget()
        rw.setLayout(rrow)
        rw.setSizePolicy(QSizePolicy.Policy.Expanding,
                         QSizePolicy.Policy.Fixed)
        self._lblRecentTitle = QLabel(self._t("lib_recent_lbl"))
        g2.addWidget(self.chkAutoScan, 0, 0, 1, 2)
        g2.addWidget(self._lblRecentTitle, 1, 0,
                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        g2.addWidget(rw, 1, 1)
        lay.addWidget(box2)

        box3 = QGroupBox("Album Artwork Batch Fetch")
        g3 = QGridLayout(box3)
        g3.setContentsMargins(16, 12, 16, 12)
        g3.setHorizontalSpacing(16)
        g3.setVerticalSpacing(12)
        g3.setColumnStretch(1, 1)
        self.txtDiscogs = QLineEdit()
        self.txtDiscogs.setObjectName("cfgDiscogsToken")
        self.txtDiscogs.setEchoMode(QLineEdit.EchoMode.Password)
        self.txtDiscogs.setClearButtonEnabled(True)
        self.txtDiscogs.setPlaceholderText(self._t("discogs_ph"))
        self.btnDiscogsShow = QPushButton("Show")
        self.btnDiscogsShow.setObjectName("btnDiscogsShow")
        self.btnDiscogsShow.setCheckable(True)
        self.btnDiscogsShow.toggled.connect(
            lambda on: self.txtDiscogs.setEchoMode(
                QLineEdit.EchoMode.Normal if on
                else QLineEdit.EchoMode.Password))
        trow = QHBoxLayout()
        trow.setContentsMargins(0, 0, 0, 0)
        trow.addWidget(self.txtDiscogs, 1)
        trow.addWidget(self.btnDiscogsShow)
        tw = QWidget()
        tw.setLayout(trow)
        tw.setSizePolicy(QSizePolicy.Policy.Expanding,
                         QSizePolicy.Policy.Fixed)
        self.txtDiscogs.editingFinished.connect(self._save_discogs)
        self.lblCoverHint = QLabel(self._t("discogs_hint"))
        hint = self.lblCoverHint
        hint.setObjectName("cfgDiscogsHint")
        hint.setProperty("cls", "dim")
        hint.setWordWrap(True)
        _ls = hint.fontMetrics().lineSpacing()
        hint.setMinimumHeight(_ls * 3 + 8)
        hint.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Minimum)
        self.btnCoverFetch = QPushButton("Fetch Missing Covers")
        self.btnCoverFetch.setObjectName("btnCoverFetch")
        self.btnCoverCancel = QPushButton("Cancel")
        self.btnCoverCancel.setObjectName("btnCoverCancel")
        self.btnCoverCancel.setEnabled(False)
        self.btnCoverReport = QPushButton("Open Last Report")
        self.btnCoverReport.setObjectName("btnCoverReport")
        self.btnCoverFetch.clicked.connect(
            lambda: self.win.start_cover_fetch())
        self.btnCoverCancel.clicked.connect(
            lambda: self.win.cancel_cover_fetch())
        self.btnCoverReport.clicked.connect(
            lambda: self.win.open_cover_report())
        brow = QHBoxLayout()
        brow.setContentsMargins(0, 0, 0, 0)
        brow.setSpacing(8)
        brow.addWidget(self.btnCoverFetch)
        brow.addWidget(self.btnCoverCancel)
        brow.addWidget(self.btnCoverReport)
        brow.addStretch(1)
        bw = QWidget()
        bw.setLayout(brow)
        bw.setSizePolicy(QSizePolicy.Policy.Expanding,
                         QSizePolicy.Policy.Fixed)
        bw.setMinimumHeight(
            max(b.sizeHint().height()
                for b in (self.btnCoverFetch, self.btnCoverCancel,
                          self.btnCoverReport)) + 12)
        self.coverProgress = QProgressBar()
        self.coverProgress.setObjectName("coverProgress")
        self.coverProgress.setRange(0, 100)
        self.coverProgress.setValue(0)
        self.coverProgress.setTextVisible(False)
        self.coverProgress.setFixedHeight(8)
        self.coverProgress.setSizePolicy(QSizePolicy.Policy.Expanding,
                                         QSizePolicy.Policy.Fixed)
        self.lblCoverStatus = QLabel(self._t("cover_idle"))
        self.lblCoverStatus.setObjectName("lblCoverStatus")
        self.lblCoverStatus.setProperty("cls", "mono")
        self.lblCoverStatus.setWordWrap(False)
        self.lblCoverStatus.setSizePolicy(QSizePolicy.Policy.Expanding,
                                          QSizePolicy.Policy.Preferred)
        self.lblCoverStatus.setTextFormat(Qt.TextFormat.PlainText)
        self._lblDiscogsTitle = QLabel("Discogs Personal Access Token:")
        self._lblCoverProgTitle = QLabel(self._t("cover_progress_lbl"))
        g3.addWidget(self._lblDiscogsTitle, 0, 0,
                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        g3.addWidget(tw, 0, 1)
        g3.addWidget(hint, 1, 1)
        g3.addWidget(bw, 2, 1)
        g3.addWidget(self._lblCoverProgTitle, 3, 0,
                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        g3.addWidget(self.coverProgress, 3, 1)
        g3.addWidget(self.lblCoverStatus, 4, 1)
        lay.addWidget(box3)

        self._lib_grids = (g1, g2, g3)
        self._lib_col0_labels = (
            self._lblRootTitle,
            self._lblRecentTitle,
            self._lblDiscogsTitle,
            self._lblCoverProgTitle,
        )
        self._sync_lib_col_width()

        lay.addStretch(1)
        return w

    # ---------- Audio Output ----------
    def _audio_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(14)
        self._boxAudioOut = QGroupBox(self._t("audio_box_out"))
        fl = self._grid(self._boxAudioOut)
        self.cmbMode = QComboBox()
        self.cmbMode.setObjectName("cfgOutputMode")
        self.cmbMode.addItems(list(self._mode_labels()))
        self.cmbMode.currentIndexChanged.connect(self._pick_mode)
        self.cmbDac = QComboBox()
        self.cmbDac.setObjectName("cfgPriorityDac")
        self.cmbDac.currentIndexChanged.connect(self._pick_dac)
        self.cmbBuffer = QComboBox()
        self.cmbBuffer.setObjectName("cfgPureBuffer")
        for ms in (250, 500, 1000):
            self.cmbBuffer.addItem(f"{ms} ms", ms * 1000)
        self.cmbBuffer.currentIndexChanged.connect(self._pick_buf)
        self._arow(fl, 0, self._t("audio_mode_lbl"), self.cmbMode, "mode")
        self._arow(fl, 1, self._t("audio_dac_lbl"), self.cmbDac, "dac")

        from pure_player.core.backends import base as _base_mod
        from pure_player.core.backends import coreaudio_output as _ca_mod
        from pure_player.core.backends import engine_client as _ec_mod
        self.lblBridgeNote = QLabel(self._t("audio_bridge_note"))
        self.lblBridgeNote.setObjectName("cfgBridgeNote")
        self.lblBridgeNote.setProperty("cls", "dim")
        self.lblBridgeNote.setWordWrap(True)
        # Check isolated engine first to avoid unnecessary dylib dlopen
        # on the GUI thread when opening Settings during playback.
        has_mac_direct = (
            _ec_mod.is_engine_available() or _ca_mod.is_bridge_available()
            if _base_mod.is_macos() else True
        )
        self.lblBridgeNote.setVisible(
            _base_mod.is_macos() and not has_mac_direct)
        fl.addWidget(self.lblBridgeNote, 2, 1, 1, 2)

        self._arow(fl, 3, self._t("audio_buf_lbl"), self.cmbBuffer, "alsa_buf")
        self.lblBufNote = QLabel(self._t("audio_buf_note"))
        self.lblBufNote.setObjectName("cfgPureBufferNote")
        self.lblBufNote.setProperty("cls", "dim")
        self.lblBufNote.setWordWrap(True)
        fl.addWidget(self.lblBufNote, 4, 1, 1, 2)

        self.cmbCache = QComboBox()
        self.cmbCache.setObjectName("cfgAudioCacheMb")
        for mb, ja_t, en_t in RAM_ITEMS:
            self.cmbCache.addItem(en_t if self._lang == "en" else ja_t, mb)
        self.cmbCache.currentIndexChanged.connect(self._pick_ram)
        self._arow(fl, 5, self._t("audio_ram_lbl"), self.cmbCache, "ram")
        self.lblCacheNote = QLabel(self._t("audio_ram_note"))
        self.lblCacheNote.setObjectName("cfgAudioCacheNote")
        self.lblCacheNote.setProperty("cls", "dim")
        self.lblCacheNote.setWordWrap(True)
        fl.addWidget(self.lblCacheNote, 6, 1, 1, 2)

        # Place label, PlainText value, and Clear button directly on row 7
        # of the same QGridLayout (no nested QWidget / RichText baseline
        # mismatch) with WA_LayoutUsesWidgetRect so macOS QMacStyle and Linux
        # both align all three on the exact same horizontal line.
        lbl_ram_live = QLabel(self._t("audio_ram_live_lbl"))
        lbl_ram_live.setFixedWidth(LABEL_W)
        lbl_ram_live.setTextFormat(Qt.TextFormat.PlainText)
        lbl_ram_live.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        lbl_ram_live.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.lblCacheLive = QLabel("")
        self.lblCacheLive.setObjectName("cfgCacheStatus")
        self.lblCacheLive.setWordWrap(False)
        self.lblCacheLive.setTextFormat(Qt.TextFormat.PlainText)
        self.lblCacheLive.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.lblCacheLive.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.lblCacheLive.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._cache_live_css = ""
        self.btnClearRamCache = QPushButton(self._t("cache_clear_btn"))
        self.btnClearRamCache.setObjectName("btnClearRamCache")
        self.btnClearRamCache.setAttribute(
            Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        self.btnClearRamCache.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.btnClearRamCache.clicked.connect(self._clear_ram_cache)
        fl.addWidget(lbl_ram_live, 7, 0)
        fl.addWidget(self.lblCacheLive, 7, 1)
        fl.addWidget(self.btnClearRamCache, 7, 2)
        self._audio_rows["ram_live"] = (lbl_ram_live, self.lblCacheLive)
        self._sync_ram_row_height()
        self._cache_timer = QTimer(self)
        self._cache_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._cache_timer.timeout.connect(self._cache_live)
        self._cache_live()

        # CoreAudio-specific tuning (shown only on macOS)
        self.cmbCaIoFrames = QComboBox()
        self.cmbCaIoFrames.setObjectName("cfgCaIoFrames")
        for frames, text in self._ca_io_items():
            self.cmbCaIoFrames.addItem(text, frames)
        self.cmbCaIoFrames.currentIndexChanged.connect(
            self._pick_ca_io_frames)
        self._arow(fl, 8, self._t("audio_ca_io_lbl"),
                   self.cmbCaIoFrames, "ca_io")

        self.cmbRateSettle = QComboBox()
        self.cmbRateSettle.setObjectName("cfgRateSettleMs")
        for ms, text in self._rate_settle_items():
            self.cmbRateSettle.addItem(text, ms)
        self.cmbRateSettle.currentIndexChanged.connect(
            self._pick_rate_settle)
        self._arow(fl, 9, self._t("audio_settle_lbl"),
                   self.cmbRateSettle, "rate_settle")

        self.cmbPreload = QComboBox()
        self.cmbPreload.setObjectName("cfgPreloadPolicy")
        self.cmbPreload.addItem(self._t("audio_preload_before"), "before_play")
        self.cmbPreload.addItem(self._t("audio_preload_track"), "track_only")
        self.cmbPreload.addItem(self._t("audio_preload_bg"), "background")
        self.cmbPreload.currentIndexChanged.connect(self._pick_preload_policy)
        self._arow(fl, 10, self._t("audio_preload_lbl"),
                   self.cmbPreload, "preload")

        self.chkPureSilence = QCheckBox(self._t("audio_silence"))
        self.chkPureSilence.setObjectName("cfgPureSilence")
        self.chkPureSilence.toggled.connect(self._toggle_pure_silence)
        fl.addWidget(self.chkPureSilence, 11, 1, 1, 2)

        self.chkUltraSilence = QCheckBox(self._t("audio_ultra_silence"))
        self.chkUltraSilence.setObjectName("cfgUltraSilence")
        self.chkUltraSilence.toggled.connect(self._toggle_ultra_silence)
        fl.addWidget(self.chkUltraSilence, 12, 1, 1, 2)

        self.chkIsolatedEngine = QCheckBox(self._t("audio_isolated_engine"))
        self.chkIsolatedEngine.setObjectName("cfgIsolatedEngine")
        self.chkIsolatedEngine.toggled.connect(self._toggle_isolated_engine)
        fl.addWidget(self.chkIsolatedEngine, 13, 1, 1, 2)

        lay.addWidget(self._boxAudioOut)

        self._boxDsd = QGroupBox("DSD")
        f2 = self._grid(self._boxDsd)
        self.cmbDsd = QComboBox()
        self.cmbDsd.setObjectName("cfgDsdMode")
        self.cmbDsd.addItem(self._t("audio_dsd_pcm"), "pcm")
        self.cmbDsd.addItem(self._t("audio_dsd_dop"), "dop")
        self.cmbDsd.currentIndexChanged.connect(self._pick_dsd_mode)
        self.lblDsdNote = QLabel(self._t("audio_dsd_note"))
        self.lblDsdNote.setProperty("cls", "dim")
        self.lblDsdNote.setWordWrap(True)
        self._arow(f2, 0, self._t("audio_dsd_lbl"), self.cmbDsd, "dsd")
        f2.addWidget(self.lblDsdNote, 1, 1, 1, 2)
        lay.addWidget(self._boxDsd)
        lay.addStretch(1)
        self._sync_audio_os_visibility()
        return w

    def _sync_ram_row_height(self) -> None:
        """Match Clear RAM Cache button & row labels to the QComboBox height
        so all three widgets sit directly in row 7 with identical y, height,
        and PlainText baseline on both Linux and macOS (QMacStyle)."""
        cmb = getattr(self, "cmbCache", None)
        btn = getattr(self, "btnClearRamCache", None)
        lbl = getattr(self, "lblCacheLive", None)
        pair = self._audio_rows.get("ram_live")
        if cmb is None or btn is None or lbl is None or not pair:
            return
        cmb.ensurePolished()
        h = max(32, cmb.sizeHint().height())
        btn.setFixedHeight(h)
        lbl.setFixedHeight(h)
        lbl.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        pair[0].setFixedHeight(h)
        pair[0].setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

    def _sync_audio_os_visibility(self) -> None:
        """v1.5.1: Hide CoreAudio-only rows on Linux and ALSA-only buffer
        row on macOS so each OS shows only relevant audio controls."""
        is_linux = sys.platform == "linux"
        for key in ("ca_io", "rate_settle"):
            for w in self._audio_rows.get(key, ()):
                w.setVisible(not is_linux)
        self.chkIsolatedEngine.setVisible(not is_linux)
        for w in self._audio_rows.get("alsa_buf", ()):
            w.setVisible(is_linux)
        self.lblBufNote.setVisible(is_linux)

    def _mode_labels(self) -> tuple[str, str]:
        if sys.platform == "linux":
            if self._lang == "en":
                return ("Pure Direct (ALSA Exclusive)",
                        "Desktop / DSP (PipeWire)")
            return S.mode_texts("long")
        return S.mode_texts("long")

    def _ca_io_items(self) -> tuple:
        return (
            (0, self._t("audio_ca_io_auto")),
            (64, "64 frames"),
            (128, "128 frames"),
            (256, "256 frames"),
            (512, "512 frames"),
            (1024, "1024 frames"),
            (2048, "2048 frames"),
            (4096, "4096 frames"),
            (-1, self._t("audio_ca_io_os")),
        )

    def _rate_settle_items(self) -> tuple:
        return (
            (0, self._t("audio_settle_0")),
            (100, "100 ms"),
            (200, self._t("audio_settle_200")),
            (500, self._t("audio_settle_500")),
        )

    def _grid(self, box: QGroupBox) -> QGridLayout:
        grid = QGridLayout(box)
        grid.setContentsMargins(16, 12, 16, 12)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 0)
        return grid

    def _arow(self, grid: QGridLayout, r: int, label: str,
              wdg: QWidget, row_key: str = "") -> None:
        lb = QLabel(label)
        lb.setFixedWidth(LABEL_W)
        lb.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        lb.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        wdg.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        if isinstance(wdg, QComboBox):
            wdg.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy
                .AdjustToMinimumContentsLengthWithIcon)
            wdg.setMinimumContentsLength(32)
            wdg.setSizePolicy(QSizePolicy.Policy.Expanding,
                              QSizePolicy.Policy.Fixed)
        grid.addWidget(lb, r, 0)
        grid.addWidget(wdg, r, 1, 1, 2)
        if row_key:
            self._audio_rows[row_key] = (lb, wdg)

    def _pick_buf(self, _i: int) -> None:
        if self._syncing:
            return
        self.win.settings.set("pure_buffer_us",
                              self.cmbBuffer.currentData())

    def _pick_ca_io_frames(self, _i: int) -> None:
        if self._syncing:
            return
        val = self.cmbCaIoFrames.currentData()
        if val is not None:
            self.win.settings.set("ca_io_buffer_frames", int(val))

    def _pick_rate_settle(self, _i: int) -> None:
        if self._syncing:
            return
        val = self.cmbRateSettle.currentData()
        if val is not None:
            self.win.settings.set("ca_rate_settle_ms", int(val))

    def _pick_preload_policy(self, _i: int) -> None:
        if self._syncing:
            return
        pol = str(self.cmbPreload.currentData() or "before_play")
        self.win.player.preload_policy = pol
        self.win.settings.set("preload_policy", pol)

    def _toggle_pure_silence(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.player.pure_silence_mode = bool(on)
        self.win.settings.set("pure_silence_mode", bool(on))
        self.win._sync_audiophile_silence()

    def _toggle_ultra_silence(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.player.ultra_silence_mode = bool(on)
        self.win.settings.set("ultra_silence_mode", bool(on))
        self.win.player._ctrl_evt.set()

    def _toggle_isolated_engine(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.player.ca_isolated_engine = bool(on)
        self.win.settings.set("ca_isolated_engine", bool(on))
        self._opt_status()

    def _pick_dsd_mode(self, _i: int) -> None:
        if self._syncing:
            return
        mode = str(self.cmbDsd.currentData() or "pcm")
        self.win.settings.set("dsd_mode", mode)

    def _toggle_auto_scan(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.settings.set("auto_scan", bool(on))

    def _pick_recent(self, _i: int) -> None:
        if self._syncing:
            return
        self.win.settings.set("recent_days",
                              self.cmbRecent.currentData())
        self.win._reload_current()

    # ---------- Album Artwork Batch Fetch ----------
    def _save_discogs(self) -> None:
        if self._syncing:
            return
        self.win.settings.set("discogs_token",
                              self.txtDiscogs.text().strip())

    def _set_status_line(self, text: str) -> None:
        self._cover_status_full = text
        fm = self.lblCoverStatus.fontMetrics()
        # Only measure actual label width when visible; while on another
        # tab (e.g. toggling Language EN -> JA), lblCoverStatus.width()
        # can be stale/narrow and would wrongly clip short messages like
        # "まだ実行していません。".
        width = (self.lblCoverStatus.width()
                 if self.lblCoverStatus.isVisible() else 0)
        if width < 260:
            width = max(560, self.width() - 320)
        self.lblCoverStatus.setText(
            fm.elidedText(text, Qt.TextElideMode.ElideRight,
                          max(260, width - 8)))

    def _cover_sync(self, *_) -> None:
        try:
            st = self.win.cover_summary()
        except RuntimeError:
            return
        running = bool(st.get("running"))
        total = int(st.get("total") or 0)
        done = int(st.get("done") or 0)
        saved = int(st.get("saved") or 0)
        skipped = int(st.get("skipped") or 0)
        unmatched = int(st.get("unmatched") or 0)
        label = str(st.get("label") or "")
        self.btnCoverFetch.setEnabled(not running)
        self.btnCoverCancel.setEnabled(running)
        if running and total > 0:
            self.coverProgress.setRange(0, total)
            self.coverProgress.setValue(min(done, total))
            txt = self._t("cover_running", done=done, total=total,
                          saved=saved, skipped=skipped, unmatched=unmatched)
            if label:
                txt += f" ({label})" if self._lang == "en" else f"（{label}）"
            self._set_status_line(txt)
        elif running:
            self.coverProgress.setRange(0, 100)
            self.coverProgress.setValue(0)
            self._set_status_line(self._t("cover_scanning"))
        elif total and st.get("finished"):
            self.coverProgress.setRange(0, 100)
            self.coverProgress.setValue(0)
            verb = self._t("cover_verb_cancel" if st.get("cancelled")
                           else "cover_verb_ok")
            self._set_status_line(
                self._t("cover_done", verb=verb, done=done, total=total,
                        saved=saved, skipped=skipped, unmatched=unmatched))
        else:
            self.coverProgress.setRange(0, 100)
            self.coverProgress.setValue(0)
            self._set_status_line(self._t("cover_idle"))

    def _pick_ram(self, _i: int) -> None:
        if self._syncing:
            return
        mb = self.cmbCache.currentData()
        if mb:
            self.win.player.set_audio_cache_mb(int(mb))

    def statusbar_hint(self) -> None:
        try:
            self.win.status.showMessage("Rescan started", 3000)
        except Exception:
            pass

    def _clear_ram_cache(self) -> None:
        self.win.player.clear_ram_cache()
        self._cache_live(poll_engine=True)
        if hasattr(self.win, "_refresh_ram_only"):
            self.win._refresh_ram_only()

    def _cache_live(self, poll_engine: bool = False) -> None:
        """v1.5.1 / v1.6.7: unified RAM cache readout — always shows the real
        cached bytes (image + raw + C engine) on a single line matching the
        header 1:1.  Uses non-blocking cached engine stats by default so
        opening Settings never stalls playback."""
        try:
            cs = self.win.player.cache_status(poll_engine=poll_engine)
        except TypeError:
            cs = self.win.player.cache_status()
        cap = max(1, cs["cap"] >> 20)
        mb = cs["usage"] >> 20
        playing = (
            getattr(self.win, "_play_state", "") == "playing"
            or bool(self.win.player.is_running())
        )
        ex = self._t("cache_mlock") if cs["locked"] else ""
        if hasattr(self, "btnClearRamCache"):
            self.btnClearRamCache.setEnabled(
                int(cs.get("usage", 0) or 0) > 0
                or int(cs.get("entries", 0) or 0) > 0)
        if mb > 0 and playing:
            txt = self._t("cache_playing", mb=mb, cap=cap,
                          entries=cs["entries"], ex=ex)
            css = ("color: #34D399; font-size: 14px; font-weight: 700;"
                   " padding: 0; margin: 0;")
        elif mb > 0:
            txt = self._t("cache_standby", mb=mb, cap=cap,
                          entries=cs["entries"], ex=ex)
            css = (f"color: {S.TEXT_MED}; font-size: 14px; font-weight: 700;"
                   " padding: 0; margin: 0;")
        else:
            txt = self._t("cache_empty", cap=cap)
            css = (f"color: {S.TEXT_SUB}; font-size: 14px; font-weight: 400;"
                   " padding: 0; margin: 0;")
        if getattr(self, "_cache_live_css", "") != css:
            self._cache_live_css = css
            self.lblCacheLive.setStyleSheet(css)
        self.lblCacheLive.setText(txt)

    def hideEvent(self, ev):  # noqa: N802
        if hasattr(self, "_cache_timer"):
            self._cache_timer.stop()
        if hasattr(self, "_upd_blink_timer"):
            self._upd_blink_timer.stop()
        super().hideEvent(ev)

    def closeEvent(self, ev):  # noqa: N802
        self._cache_timer.stop()
        if hasattr(self, "_upd_blink_timer"):
            self._upd_blink_timer.stop()
        super().closeEvent(ev)

    def _pick_mode(self, i: int) -> None:
        if self._syncing:
            return
        self.win._set_mode("pure" if i == 0 else "desktop")

    def _pick_dac(self, _i: int) -> None:
        if self._syncing:
            return
        self.win._select_device(self.cmbDac.currentData() or "")

    def sync_dac_choice(self) -> None:
        self._fill_dacs()

    def sync_mode_choice(self) -> None:
        p = self.win.player
        eff_mode = (
            "desktop"
            if (p.mode == "pure" and getattr(p, "_alsa_failed", False))
            else p.mode
        )
        self.cmbMode.blockSignals(True)
        self.cmbMode.setCurrentIndex(0 if eff_mode == "pure" else 1)
        self.cmbMode.blockSignals(False)

    # ---------- SysOptimizer ----------
    def _optimizer_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(14)
        self._boxOptStatus = QGroupBox(self._t("opt_box_status"))
        grid = QGridLayout(self._boxOptStatus)
        grid.setContentsMargins(16, 12, 16, 12)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        self._badge_row(grid, 0, self._t("opt_row_rt"), "cfgBadgeRt")
        self._badge_row(grid, 1, self._t("opt_row_mlock"), "cfgBadgeMlock")
        self._badge_row(grid, 2, self._t("opt_row_baloo"), "cfgBadgeBaloo")
        self._badge_row(grid, 3, self._t("opt_row_caproc"), "cfgBadgeCaProc")
        self._badge_row(grid, 4, self._t("opt_row_engine"), "cfgBadgeEngine")
        self._badge_row(grid, 5, self._t("opt_row_hal"), "cfgBadgeHalDiag")
        self._badge_row(grid, 6, self._t("opt_row_caf"), "cfgBadgeCaf")
        self._badge_row(grid, 7, self._t("opt_row_mac_bg"), "cfgBadgeMacBg")
        self.btnSetup = QPushButton(self._t("opt_btn_setup"))
        self.btnSetup.setObjectName("btnOptSetup")
        self.btnSetup.clicked.connect(self._setup_os)
        grid.addWidget(self.btnSetup, 8, 0, 1, 2)
        self.lblSetupNote = QLabel(self._t("opt_setup_note"))
        self.lblSetupNote.setObjectName("cfgOptNote")
        self.lblSetupNote.setProperty("cls", "dim")
        self.lblSetupNote.setWordWrap(True)
        grid.addWidget(self.lblSetupNote, 9, 0, 1, 2)
        lay.addWidget(self._boxOptStatus)

        self._boxOptSw = QGroupBox(self._t("opt_box_sw"))
        fl = QFormLayout(self._boxOptSw)
        self._setup_form(fl)
        fl.setContentsMargins(16, 12, 16, 12)
        fl.setVerticalSpacing(10)
        self.chkOpt = QCheckBox(self._t("opt_chk_enable"))
        self.chkOpt.setObjectName("cfgOptEnable")
        self.chkOpt.toggled.connect(self._toggle_opt)
        self.chkRt = QCheckBox(self._t("opt_chk_rt"))
        self.chkRt.setObjectName("cfgOptRt")
        self.chkRt.toggled.connect(lambda on: self._set_opt(
            "opt_rt", "opt_rt", on))
        self.chkMlock = QCheckBox(self._t("opt_chk_mlock"))
        self.chkMlock.setObjectName("cfgOptMlock")
        self.chkMlock.toggled.connect(lambda on: self._set_opt(
            "opt_mlock", "opt_mlock", on))
        self.chkBaloo = QCheckBox(self._t("opt_chk_baloo"))
        self.chkBaloo.setObjectName("cfgOptBaloo")
        self.chkBaloo.toggled.connect(lambda on: self._set_opt(
            "opt_baloo", "opt_baloo", on))
        self.chkCaf = QCheckBox(self._t("opt_chk_caf"))
        self.chkCaf.setObjectName("cfgOptCaf")
        self.chkCaf.toggled.connect(lambda on: self._set_opt(
            "opt_caf", "opt_caf", on))
        self.chkGcPause = QCheckBox(self._t("opt_chk_gc"))
        self.chkGcPause.setObjectName("cfgOptGcPause")
        self.chkGcPause.toggled.connect(lambda on: self._set_opt(
            "opt_gc_pause", "opt_gc_pause", on))
        fl.addRow(self.chkOpt)
        fl.addRow(self.chkRt)
        fl.addRow(self.chkMlock)
        fl.addRow(self.chkGcPause)
        fl.addRow(self.chkCaf)
        fl.addRow(self.chkBaloo)
        lay.addWidget(self._boxOptSw)

        self._sync_opt_os_visibility()
        lay.addStretch(1)
        return w

    def _sync_opt_os_visibility(self) -> None:
        is_linux = sys.platform == "linux"
        self.chkCaf.setVisible(not is_linux)
        self.btnSetup.setVisible(is_linux)
        self.lblSetupNote.setVisible(is_linux)
        self.chkBaloo.setVisible(is_linux)
        self.chkRt.setVisible(is_linux)
        for name in ("cfgBadgeRt", "cfgBadgeBaloo"):
            for w in self._opt_rows.get(name, ()):
                w.setVisible(is_linux)
        for name in ("cfgBadgeCaProc", "cfgBadgeEngine", "cfgBadgeHalDiag",
                     "cfgBadgeCaf", "cfgBadgeMacBg"):
            for w in self._opt_rows.get(name, ()):
                w.setVisible(not is_linux)

    # ---------- Shortcuts (v1.6.8) ----------
    def is_recording_shortcut(self) -> bool:
        return any(btn.recording for _lb, btn in self._sc_rows.values())

    def _shortcuts_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(12)

        self.lblScHint = QLabel(self._t("sc_hint"))
        self.lblScHint.setObjectName("cfgScHint")
        self.lblScHint.setProperty("cls", "dim")
        self.lblScHint.setWordWrap(True)
        lay.addWidget(self.lblScHint)

        cols = QHBoxLayout()
        cols.setSpacing(14)
        self._boxScPlay = QGroupBox(self._t("sc_grp_playback"))
        self._boxScView = QGroupBox(self._t("sc_grp_view"))
        g_play = QGridLayout(self._boxScPlay)
        g_view = QGridLayout(self._boxScView)
        for g in (g_play, g_view):
            g.setContentsMargins(12, 10, 12, 10)
            g.setHorizontalSpacing(10)
            g.setVerticalSpacing(7)
            g.setColumnStretch(0, 1)

        cur_map = _sc.load_shortcuts(self.win.settings)
        r_p = 0
        r_v = 0
        for d in _sc.SHORTCUT_DEFS:
            lbl_txt = d.label_en if self._lang == "en" else d.label_ja
            lb = QLabel(lbl_txt)
            btn = _ShortcutKeyButton(cur_map.get(d.action_id, d.default_key))
            btn.setObjectName(f"cfgShortcut_{d.action_id}")
            btn.set_texts(self._t("sc_press"), self._t("sc_unset"))
            btn.keyChanged.connect(
                lambda seq, aid=d.action_id: self._on_shortcut_edited(aid, seq))
            self._sc_rows[d.action_id] = (lb, btn)
            if d.group == "playback":
                g_play.addWidget(lb, r_p, 0)
                g_play.addWidget(btn, r_p, 1, Qt.AlignmentFlag.AlignRight)
                r_p += 1
            else:
                g_view.addWidget(lb, r_v, 0)
                g_view.addWidget(btn, r_v, 1, Qt.AlignmentFlag.AlignRight)
                r_v += 1

        cols.addWidget(self._boxScPlay, 1)
        cols.addWidget(self._boxScView, 1)
        lay.addLayout(cols)

        foot = QHBoxLayout()
        foot.setSpacing(10)
        self.lblScNotice = QLabel("")
        self.lblScNotice.setObjectName("cfgScNotice")
        self.lblScNotice.setProperty("cls", "dim")
        self.lblScNotice.setWordWrap(True)
        foot.addWidget(self.lblScNotice, 1)
        self.btnResetShortcuts = QPushButton(self._t("sc_reset_btn"))
        self.btnResetShortcuts.setObjectName("btnResetShortcuts")
        self.btnResetShortcuts.clicked.connect(self._reset_shortcuts)
        foot.addWidget(self.btnResetShortcuts)
        lay.addLayout(foot)
        lay.addStretch(1)
        return w

    def _sc_label(self, action_id: str) -> str:
        d = _sc.SHORTCUT_BY_ID.get(action_id)
        if d is None:
            return action_id
        return d.label_en if self._lang == "en" else d.label_ja

    def _on_shortcut_edited(self, action_id: str, new_seq: str) -> None:
        cur = _sc.load_shortcuts(self.win.settings)
        updated, displaced = _sc.assign_shortcut(cur, action_id, new_seq)
        saved = _sc.save_shortcuts(self.win.settings, updated)
        self._sync_shortcut_buttons(saved)
        if hasattr(self.win, "reload_shortcuts"):
            self.win.reload_shortcuts()
        if not new_seq:
            self.lblScNotice.setText(
                self._t("sc_cleared", action=self._sc_label(action_id)))
        elif displaced:
            self.lblScNotice.setText(
                self._t("sc_reassigned",
                        seq=saved.get(action_id, new_seq),
                        other=self._sc_label(displaced)))
        else:
            self.lblScNotice.setText(
                self._t("sc_saved",
                        action=self._sc_label(action_id),
                        seq=saved.get(action_id, new_seq)))

    def _reset_shortcuts(self) -> None:
        saved = _sc.save_shortcuts(self.win.settings, _sc.default_shortcuts())
        self._sync_shortcut_buttons(saved)
        if hasattr(self.win, "reload_shortcuts"):
            self.win.reload_shortcuts()
        self.lblScNotice.setText(self._t("sc_reset_done"))

    def _sync_shortcut_buttons(self, mapping: dict[str, str]) -> None:
        for aid, (_lb, btn) in self._sc_rows.items():
            btn.set_sequence(mapping.get(aid, ""))

    # ---------- Language (v1.5.1) ----------
    def _language_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(14)
        self._boxLang = QGroupBox(self._t("lang_box"))
        gl = QGridLayout(self._boxLang)
        gl.setContentsMargins(14, 12, 14, 12)
        gl.setSpacing(12)
        gl.setColumnStretch(0, 1)
        gl.setColumnStretch(1, 1)
        self.langGroup = QButtonGroup(self)
        self.rbLangJa = self._lang_card("ja")
        self.rbLangJa.setObjectName("btnLang_ja")
        self.rbLangEn = self._lang_card("en")
        self.rbLangEn.setObjectName("btnLang_en")
        gl.addWidget(self.rbLangJa, 0, 0)
        gl.addWidget(self.rbLangEn, 0, 1)
        lay.addWidget(self._boxLang)
        self.lblLangNote = QLabel(self._t("lang_note"))
        self.lblLangNote.setObjectName("cfgLangNote")
        self.lblLangNote.setProperty("cls", "dim")
        self.lblLangNote.setWordWrap(True)
        lay.addWidget(self.lblLangNote)
        lay.addStretch(1)
        return w

    # ---------- Update (v1.8.0 Hybrid Updater) ----------
    def _update_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(12)

        # Top version / environment summary card
        card = QFrame()
        card.setObjectName("updVersionCard")
        cl = QHBoxLayout(card)
        cl.setContentsMargins(14, 10, 14, 10)
        cl.setSpacing(12)
        info_col = QVBoxLayout()
        info_col.setSpacing(2)
        self.lblUpdVer = QLabel(f"Pure Player v{__version__}")
        self.lblUpdVer.setObjectName("cfgUpdVer")
        self.lblUpdVer.setStyleSheet(
            f"font-size: 16px; font-weight: 700; color: {S.TEXT};"
        )
        self.lblUpdEnv = QLabel("")
        self.lblUpdEnv.setObjectName("cfgUpdEnv")
        self.lblUpdEnv.setProperty("cls", "dim")
        self.lblUpdTarget = QLabel("")
        self.lblUpdTarget.setObjectName("cfgUpdTarget")
        self.lblUpdTarget.setProperty("cls", "dim")
        info_col.addWidget(self.lblUpdVer)
        info_col.addWidget(self.lblUpdEnv)
        info_col.addWidget(self.lblUpdTarget)
        cl.addLayout(info_col, 1)
        self.btnUpdateReleases = QPushButton(self._t("upd_btn_releases"))
        self.btnUpdateReleases.setObjectName("btnUpdateReleases")
        self.btnUpdateReleases.clicked.connect(self._open_github_releases)
        cl.addWidget(self.btnUpdateReleases, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(card)

        # Method 1: GitHub Releases (1-click)
        self._boxUpdGh = QGroupBox(self._t("upd_box_gh"))
        gl = QVBoxLayout(self._boxUpdGh)
        gl.setContentsMargins(14, 12, 14, 12)
        gl.setSpacing(8)
        gh_top = QHBoxLayout()
        gh_top.setSpacing(10)
        self.lblUpdGhDesc = QLabel(self._t("upd_gh_desc"))
        self.lblUpdGhDesc.setProperty("cls", "dim")
        self.lblUpdGhDesc.setWordWrap(True)
        gh_top.addWidget(self.lblUpdGhDesc, 1)
        self.btnUpdateCheck = QPushButton(self._t("upd_btn_check"))
        self.btnUpdateCheck.setObjectName("btnUpdateCheck")
        self.btnUpdateCheck.clicked.connect(self.check_updates_async)
        gh_top.addWidget(self.btnUpdateCheck)
        gl.addLayout(gh_top)

        gh_res = QHBoxLayout()
        gh_res.setSpacing(10)
        res_col = QVBoxLayout()
        res_col.setSpacing(2)
        self.lblUpdateResult = QLabel(self._t("upd_idle"))
        self.lblUpdateResult.setObjectName("cfgUpdateResult")
        self.lblUpdateResult.setWordWrap(True)
        self.lblUpdateAsset = QLabel("")
        self.lblUpdateAsset.setObjectName("cfgUpdateAsset")
        self.lblUpdateAsset.setProperty("cls", "dim")
        self.lblUpdateAsset.setVisible(False)
        res_col.addWidget(self.lblUpdateResult)
        res_col.addWidget(self.lblUpdateAsset)
        gh_res.addLayout(res_col, 1)
        self.btnUpdateGithub = QPushButton(self._t("upd_btn_install"))
        self.btnUpdateGithub.setObjectName("btnUpdateGithub")
        self.btnUpdateGithub.setEnabled(False)
        self.btnUpdateGithub.clicked.connect(self._start_github_update)
        gh_res.addWidget(self.btnUpdateGithub, 0, Qt.AlignmentFlag.AlignVCenter)
        gl.addLayout(gh_res)
        lay.addWidget(self._boxUpdGh)

        # Method 2: Local repo build & update (scripts/update-mac.sh)
        self._boxUpdLocal = QGroupBox(self._t("upd_box_local"))
        ll = QVBoxLayout(self._boxUpdLocal)
        ll.setContentsMargins(14, 12, 14, 12)
        ll.setSpacing(8)
        self.lblUpdLocalDesc = QLabel(self._t("upd_local_desc"))
        self.lblUpdLocalDesc.setProperty("cls", "dim")
        self.lblUpdLocalDesc.setWordWrap(True)
        ll.addWidget(self.lblUpdLocalDesc)

        repo_row = QHBoxLayout()
        repo_row.setSpacing(8)
        self.txtUpdateRepo = QLineEdit()
        self.txtUpdateRepo.setObjectName("txtUpdateRepo")
        self.txtUpdateRepo.setPlaceholderText(self._t("upd_repo_ph"))
        repo_row.addWidget(self.txtUpdateRepo, 1)
        self.btnUpdateBrowse = QPushButton(self._t("upd_btn_browse"))
        self.btnUpdateBrowse.setObjectName("btnUpdateBrowse")
        self.btnUpdateBrowse.clicked.connect(self._browse_update_repo)
        repo_row.addWidget(self.btnUpdateBrowse)
        self.btnUpdateSaveRepo = QPushButton(self._t("upd_btn_save_repo"))
        self.btnUpdateSaveRepo.setObjectName("btnUpdateSaveRepo")
        self.btnUpdateSaveRepo.clicked.connect(self._save_update_repo)
        repo_row.addWidget(self.btnUpdateSaveRepo)
        ll.addLayout(repo_row)

        loc_foot = QHBoxLayout()
        loc_foot.setSpacing(10)
        self.lblUpdateRepoStatus = QLabel("")
        self.lblUpdateRepoStatus.setObjectName("cfgUpdateRepoStatus")
        self.lblUpdateRepoStatus.setProperty("cls", "dim")
        self.lblUpdateRepoStatus.setWordWrap(True)
        loc_foot.addWidget(self.lblUpdateRepoStatus, 1)
        self.btnUpdateLocal = QPushButton(self._t("upd_btn_local"))
        self.btnUpdateLocal.setObjectName("btnUpdateLocal")
        self.btnUpdateLocal.clicked.connect(self._start_local_update)
        loc_foot.addWidget(self.btnUpdateLocal)
        ll.addLayout(loc_foot)
        lay.addWidget(self._boxUpdLocal)

        # Progress & build log area (compact, shown when active)
        self.lblUpdateStatus = QLabel("")
        self.lblUpdateStatus.setObjectName("cfgUpdateStatus")
        self.lblUpdateStatus.setWordWrap(True)
        self.lblUpdateStatus.setVisible(False)
        lay.addWidget(self.lblUpdateStatus)

        self.prgUpdate = QProgressBar()
        self.prgUpdate.setObjectName("coverProgress")
        self.prgUpdate.setRange(0, 100)
        self.prgUpdate.setTextVisible(False)
        self.prgUpdate.setVisible(False)
        lay.addWidget(self.prgUpdate)

        self.txtUpdateLog = QPlainTextEdit()
        self.txtUpdateLog.setObjectName("txtUpdateLog")
        self.txtUpdateLog.setReadOnly(True)
        self.txtUpdateLog.setFixedHeight(88)
        self.txtUpdateLog.setVisible(False)
        lay.addWidget(self.txtUpdateLog)

        lay.addStretch(1)
        self._refresh_update_meta()
        return w

    def _refresh_update_meta(self) -> None:
        os_name = "macOS" if sys.platform == "darwin" else (
            "Linux" if sys.platform == "linux" else sys.platform
        )
        arch = updater.detect_mac_arch() if sys.platform == "darwin" else (
            os.uname().machine if hasattr(os, "uname") else ""
        )
        mode = self._t(
            "upd_env_standalone" if runtime.is_frozen() else "upd_env_dev"
        )
        self.lblUpdEnv.setText(
            self._t("upd_env_line", os=os_name, arch=arch, mode=mode)
        )
        target = runtime.resolve_install_app_path()
        if target:
            self.lblUpdTarget.setText(self._t("upd_target_line", path=target))
            self.lblUpdTarget.setVisible(True)
        else:
            self.lblUpdTarget.setVisible(False)
        saved_repo = str(self.win.settings.get("updater_repo_path", "") or "")
        known = runtime.resolve_known_repo_path(saved_repo) or ""
        if not self.txtUpdateRepo.text().strip() and known:
            self.txtUpdateRepo.setText(known)
        is_mac = sys.platform == "darwin"
        if not self.lblUpdateRepoStatus.text().strip():
            self.lblUpdateRepoStatus.setText(
                self._t("upd_local_hint_mac" if is_mac
                        else "upd_local_hint_nonmac")
            )
        self._sync_update_buttons()

    def _sync_update_buttons(self) -> None:
        is_mac = sys.platform == "darwin"
        busy = self._upd_running
        self.btnUpdateCheck.setEnabled(not self._upd_checking and not busy)
        self.btnUpdateCheck.setText(
            self._t("upd_btn_checking" if self._upd_checking
                    else "upd_btn_check")
        )
        res = self._upd_last_result
        has_asset = bool(res and res.success and res.has_release and res.asset)
        self.btnUpdateGithub.setEnabled(bool(is_mac and has_asset and not busy))
        if res and res.has_release and not res.has_update:
            self.btnUpdateGithub.setText(self._t("upd_btn_reinstall"))
        else:
            self.btnUpdateGithub.setText(self._t("upd_btn_install"))
        if not is_mac:
            self.btnUpdateGithub.setToolTip(self._t("upd_mac_only_tip"))
        else:
            self.btnUpdateGithub.setToolTip("")
        has_repo = bool(self.txtUpdateRepo.text().strip())
        self.btnUpdateBrowse.setEnabled(not busy)
        self.btnUpdateSaveRepo.setEnabled(not busy)
        self.btnUpdateLocal.setEnabled(bool(is_mac and has_repo and not busy))

    def set_update_available(self, available: bool, version: str = "") -> None:
        """Toggle amber blink highlight on the Update tab."""
        self._upd_available = bool(available)
        self._upd_version = str(version or "").strip() if available else ""
        self._upd_blink_phase = True
        self._sync_upd_tab_blink()

    def set_update_blink_paused(self, paused: bool) -> None:
        """Pause Update tab blink during Pure Silence (steady amber, 0 wakeups/s)."""
        self._upd_blink_paused = bool(paused)
        self._sync_upd_tab_blink()

    def _sync_upd_tab_blink(self) -> None:
        if not hasattr(self, "_tab_bar"):
            return
        if not self._upd_available:
            self._upd_blink_timer.stop()
            self._tab_bar.set_update_glow(self.TAB_UPDATE, False, False)
            return
        if self._upd_blink_paused or not self.isVisible():
            self._upd_blink_timer.stop()
            self._upd_blink_phase = True
            self._tab_bar.set_update_glow(self.TAB_UPDATE, True, True)
            return
        self._tab_bar.set_update_glow(
            self.TAB_UPDATE, True, self._upd_blink_phase
        )
        if not self._upd_blink_timer.isActive():
            self._upd_blink_timer.start()

    def _tick_upd_tab_blink(self) -> None:
        if (not self._upd_available or self._upd_blink_paused
                or not self.isVisible()):
            self._upd_blink_timer.stop()
            return
        self._upd_blink_phase = not self._upd_blink_phase
        self._tab_bar.set_update_glow(
            self.TAB_UPDATE, True, self._upd_blink_phase
        )

    def _open_github_releases(self) -> None:
        url = (
            self._upd_last_result.release_url
            if (self._upd_last_result and self._upd_last_result.release_url)
            else f"https://github.com/{updater.GITHUB_REPO}/releases"
        )
        QDesktopServices.openUrl(QUrl(url))

    def check_updates_async(self) -> None:
        """Query GitHub Releases on a background daemon thread."""
        if self._upd_checking or self._upd_running:
            return
        self._upd_checking = True
        self._sync_update_buttons()

        def _work() -> None:
            res = updater.check_github_release()
            try:
                self._updCheckDone.emit(res)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def apply_update_check_result(
        self, res: updater.ReleaseCheckResult | None
    ) -> None:
        """Render a ReleaseCheckResult and sync header/tab amber indicators."""
        self._upd_last_result = res
        if res is None:
            self.lblUpdateResult.setText(self._t("upd_idle"))
            self.lblUpdateResult.setStyleSheet("")
            self.lblUpdateAsset.setVisible(False)
            self._sync_update_buttons()
            return
        if not res.success:
            self.lblUpdateResult.setText(res.error or "Error")
            self.lblUpdateResult.setStyleSheet("color: #F87171;")
            self.lblUpdateAsset.setVisible(False)
        elif not res.has_release:
            self.lblUpdateResult.setText(res.message)
            self.lblUpdateResult.setStyleSheet(f"color: {S.TEXT_SUB};")
            self.lblUpdateAsset.setVisible(False)
            self.set_update_available(False)
            self.win.header.set_update_available(False)
        else:
            if res.has_update:
                self.lblUpdateResult.setText(
                    self._t(
                        "upd_available",
                        tag=res.latest_tag,
                        cur=res.current_version,
                    )
                )
                self.lblUpdateResult.setStyleSheet(
                    f"color: {S.ACCENT}; font-weight: 700;"
                )
                self.set_update_available(True, res.latest_tag)
                self.win.header.set_update_available(True, res.latest_tag)
            else:
                self.lblUpdateResult.setText(
                    self._t("upd_latest", tag=res.latest_tag)
                )
                self.lblUpdateResult.setStyleSheet(
                    f"color: {S.SUCCESS}; font-weight: 700;"
                )
                self.set_update_available(False)
                self.win.header.set_update_available(False)
            if res.asset is not None:
                mb = res.asset.size / 1048576.0
                self.lblUpdateAsset.setText(f"{res.asset.name} ({mb:.1f} MB)")
                self.lblUpdateAsset.setVisible(True)
            else:
                self.lblUpdateAsset.setText(
                    self._t("upd_no_asset", arch=updater.detect_mac_arch())
                )
                self.lblUpdateAsset.setVisible(True)
        self._sync_update_buttons()

    def _on_upd_check_done(self, res: object) -> None:
        self._upd_checking = False
        if isinstance(res, updater.ReleaseCheckResult):
            self.win._latest_update_check = res
            self.apply_update_check_result(res)
        else:
            self._sync_update_buttons()

    def _browse_update_repo(self) -> None:
        start = self.txtUpdateRepo.text().strip() or os.path.expanduser("~")
        d = QFileDialog.getExistingDirectory(
            self, self._t("upd_browse_title"), start
        )
        if d:
            self.txtUpdateRepo.setText(d)
            self._save_update_repo()

    def _save_update_repo(self) -> None:
        raw = self.txtUpdateRepo.text().strip()
        ok, info = updater.validate_repo_path(raw)
        if not ok:
            self.lblUpdateRepoStatus.setText(info)
            self.lblUpdateRepoStatus.setStyleSheet("color: #F87171;")
            return
        self.win.settings.set("updater_repo_path", info)
        self.txtUpdateRepo.setText(info)
        self.lblUpdateRepoStatus.setText(
            self._t("upd_repo_saved" if info else "upd_repo_cleared")
        )
        self.lblUpdateRepoStatus.setStyleSheet(f"color: {S.SUCCESS};")
        self._sync_update_buttons()

    def _start_github_update(self) -> None:
        res = self._upd_last_result
        if (self._upd_running or sys.platform != "darwin"
                or res is None or res.asset is None):
            return
        self._upd_running = True
        self._upd_prepared = None
        self.txtUpdateLog.clear()
        self.txtUpdateLog.setVisible(False)
        self.lblUpdateStatus.setStyleSheet(f"color: {S.TEXT};")
        self.lblUpdateStatus.setText(self._t("upd_starting_gh"))
        self.lblUpdateStatus.setVisible(True)
        self.prgUpdate.setRange(0, 100)
        self.prgUpdate.setValue(0)
        self.prgUpdate.setVisible(True)
        self._sync_update_buttons()

        asset = res.asset
        sums = res.checksum_asset

        def _work() -> None:
            last_emit = [0.0]

            def _on_prog(rec: int, tot: int) -> None:
                now = time.monotonic()
                if now - last_emit[0] < 0.15 and rec != tot:
                    return
                last_emit[0] = now
                pct = min(100, int(rec * 100 / tot)) if tot > 0 else -1
                msg = (
                    f"{asset.name} — {pct}% ({rec / 1048576:.1f} / {tot / 1048576:.1f} MB)"
                    if pct >= 0 else
                    f"{asset.name} — {rec / 1048576:.1f} MB"
                )
                try:
                    self._updProgress.emit("downloading", pct, msg)
                except RuntimeError:
                    pass

            def _on_phase(ph: str, msg: str) -> None:
                try:
                    self._updProgress.emit(ph, 100 if ph == "verifying" else 0, msg)
                except RuntimeError:
                    pass

            try:
                prep = updater.download_and_prepare_github_update(
                    asset,
                    checksum_asset=sums,
                    on_progress=_on_prog,
                    on_phase=_on_phase,
                )
                self._upd_prepared = prep
                updater.launch_prepared_update(prep)
                try:
                    self._updFinished.emit(True, True, self._t("upd_restarting"))
                except RuntimeError:
                    pass
            except Exception as exc:
                try:
                    self._updFinished.emit(False, False, str(exc))
                except RuntimeError:
                    pass

        threading.Thread(target=_work, daemon=True).start()

    def _start_local_update(self) -> None:
        if self._upd_running or sys.platform != "darwin":
            return
        repo = self.txtUpdateRepo.text().strip()
        ok, resolved = updater.validate_repo_path(repo)
        if not ok or not resolved:
            self.lblUpdateRepoStatus.setText(resolved or "Repository path required")
            self.lblUpdateRepoStatus.setStyleSheet("color: #F87171;")
            return
        self.win.settings.set("updater_repo_path", resolved)
        self._upd_running = True
        self.txtUpdateLog.clear()
        self.txtUpdateLog.setVisible(True)
        self.lblUpdateStatus.setStyleSheet(f"color: {S.TEXT};")
        self.lblUpdateStatus.setText(self._t("upd_starting_local"))
        self.lblUpdateStatus.setVisible(True)
        self.prgUpdate.setRange(0, 0)  # indeterminate during build
        self.prgUpdate.setVisible(True)
        self._sync_update_buttons()

        def _work() -> None:
            def _on_line(line: str) -> None:
                try:
                    self._updLog.emit(line)
                except RuntimeError:
                    pass

            ok_run, msg = updater.run_local_mac_update(
                resolved, on_log=_on_line
            )
            try:
                self._updFinished.emit(ok_run, ok_run, msg)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _on_upd_progress(self, _phase: str, pct: int, msg: str) -> None:
        self.lblUpdateStatus.setText(msg)
        if pct < 0:
            self.prgUpdate.setRange(0, 0)
        else:
            if self.prgUpdate.maximum() == 0:
                self.prgUpdate.setRange(0, 100)
            self.prgUpdate.setValue(pct)

    def _on_upd_log(self, text: str) -> None:
        self.txtUpdateLog.setVisible(True)
        cur = self.txtUpdateLog.toPlainText()
        merged = (cur + text)[-12000:]
        self.txtUpdateLog.setPlainText(merged)
        sb = self.txtUpdateLog.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def _on_upd_finished(self, ok: bool, restarting: bool, msg: str) -> None:
        self.lblUpdateStatus.setText(msg)
        if ok and restarting:
            self.prgUpdate.setRange(0, 100)
            self.prgUpdate.setValue(100)
            self.lblUpdateStatus.setStyleSheet(
                f"color: {S.SUCCESS}; font-weight: 700;"
            )
            # Quit cleanly through MainWindow.close() so CoreAudio Hog Mode,
            # pure-audio-engine, and SQLite WAL are released before swap.
            QTimer.singleShot(350, self.win.close)
        else:
            self._upd_running = False
            self.prgUpdate.setVisible(False)
            self.lblUpdateStatus.setStyleSheet("color: #F87171;")
            self._sync_update_buttons()

    def _lang_card(self, code: str) -> QRadioButton:
        tkey = "lang_ja_title" if code == "ja" else "lang_en_title"
        dkey = "lang_ja_desc" if code == "ja" else "lang_en_desc"
        title = self._t(tkey)
        desc = self._t(dkey)
        b = QRadioButton()
        b.setProperty("cls", "scaleCard")
        b.setMinimumWidth(0)
        b.setMinimumHeight(86)
        b.setSizePolicy(QSizePolicy.Policy.Ignored,
                        QSizePolicy.Policy.Preferred)
        b.setAccessibleName(f"{title} {desc}")
        cl = QVBoxLayout(b)
        cl.setContentsMargins(38, 10, 14, 10)
        cl.setSpacing(4)
        lt = QLabel(title, b)
        lt.setProperty("cls", "scaleTitle")
        lt.setWordWrap(True)
        lt.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        ld = QLabel(desc, b)
        ld.setProperty("cls", "scaleDesc")
        ld.setWordWrap(True)
        ld.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        cl.addWidget(lt)
        cl.addWidget(ld)
        self._lang_card_labels[code] = (b, lt, ld)
        b.toggled.connect(
            lambda checked, c=code: self._on_lang_picked(c, checked))
        self.langGroup.addButton(b)
        return b

    def _on_lang_picked(self, code: str, checked: bool) -> None:
        if self._syncing or not checked:
            return
        if code not in ("ja", "en") or code == self._lang:
            return
        self._lang = code
        self.win.settings.set("settings_lang", code)
        self._apply_language()

    def _apply_language(self, *, skip_layout: bool = False) -> None:
        """Retranslate every widget inside SettingsDialog (tabs stay English).
        v1.6.7: Never resizes the dialog once locked so switching JA <-> EN
        keeps exact pixel dimensions."""
        prev_sync = self._syncing
        self._syncing = True
        try:
            # Display tab (Text Visibility)
            self._boxVisibility.setTitle(self._t("vis_box"))
            for bold_on, (btn, lt, ld) in self._vis_card_labels.items():
                tkey = "vis_bold_title" if bold_on else "vis_std_title"
                dkey = "vis_bold_desc" if bold_on else "vis_std_desc"
                title = self._t(tkey)
                desc = self._t(dkey)
                lt.setText(title)
                ld.setText(desc)
                btn.setAccessibleName(f"{title} {desc}")
            self._visibility_badge()
            self._boxCoverView.setTitle(self._t("cv_box"))
            self._lblCoverVisTitle.setText(self._t("cv_vis_lbl"))
            self.chkCoverFsHide.setText(self._t("cv_fs_hide"))
            self._boxStartup.setTitle(self._t("win_box"))
            self.chkRememberGeo.setText(self._t("win_geo_chk"))
            self.chkResumeSession.setText(self._t("win_resume_chk"))

            # Library tab
            self._lblRootTitle.setText(self._t("lib_root"))
            self.chkAutoScan.setText(self._t("lib_autoscan"))
            self._lblRecentTitle.setText(self._t("lib_recent_lbl"))
            cur_days = self.cmbRecent.currentData()
            for i in range(self.cmbRecent.count()):
                d = self.cmbRecent.itemData(i)
                self.cmbRecent.setItemText(i, self._t("lib_days", d=d))
            if cur_days is not None:
                self.cmbRecent.setCurrentIndex(
                    max(0, self.cmbRecent.findData(cur_days)))
            self.txtDiscogs.setPlaceholderText(self._t("discogs_ph"))
            self.lblCoverHint.setText(self._t("discogs_hint"))
            self._lblCoverProgTitle.setText(self._t("cover_progress_lbl"))
            n_al, n_tr = self._lib_counts()
            self.lblStats.setText(
                self._t("lib_stats", al=n_al, tr=n_tr))
            self._cover_sync()

            # Audio Output tab
            self._boxAudioOut.setTitle(self._t("audio_box_out"))
            for key, tr_key in (
                ("mode", "audio_mode_lbl"),
                ("dac", "audio_dac_lbl"),
                ("alsa_buf", "audio_buf_lbl"),
                ("ram", "audio_ram_lbl"),
                ("ram_live", "audio_ram_live_lbl"),
                ("ca_io", "audio_ca_io_lbl"),
                ("rate_settle", "audio_settle_lbl"),
                ("preload", "audio_preload_lbl"),
                ("dsd", "audio_dsd_lbl"),
            ):
                pair = self._audio_rows.get(key)
                if pair:
                    pair[0].setText(self._t(tr_key))
            cur_mode = self.cmbMode.currentIndex()
            self.cmbMode.clear()
            self.cmbMode.addItems(list(self._mode_labels()))
            self.cmbMode.setCurrentIndex(max(0, cur_mode))
            self._fill_dacs()
            self.lblBridgeNote.setText(self._t("audio_bridge_note"))
            self.lblBufNote.setText(self._t("audio_buf_note"))
            cur_ram = self.cmbCache.currentData()
            for i, (_mb, ja_t, en_t) in enumerate(RAM_ITEMS):
                self.cmbCache.setItemText(
                    i, en_t if self._lang == "en" else ja_t)
            if cur_ram is not None:
                self.cmbCache.setCurrentIndex(
                    max(0, self.cmbCache.findData(cur_ram)))
            self.lblCacheNote.setText(self._t("audio_ram_note"))
            cur_io = self.cmbCaIoFrames.currentData()
            self.cmbCaIoFrames.clear()
            for frames, txt in self._ca_io_items():
                self.cmbCaIoFrames.addItem(txt, frames)
            if cur_io is not None:
                self.cmbCaIoFrames.setCurrentIndex(
                    max(0, self.cmbCaIoFrames.findData(cur_io)))
            cur_rs = self.cmbRateSettle.currentData()
            self.cmbRateSettle.clear()
            for ms, txt in self._rate_settle_items():
                self.cmbRateSettle.addItem(txt, ms)
            if cur_rs is not None:
                self.cmbRateSettle.setCurrentIndex(
                    max(0, self.cmbRateSettle.findData(cur_rs)))
            cur_pl = self.cmbPreload.currentData()
            self.cmbPreload.setItemText(0, self._t("audio_preload_before"))
            self.cmbPreload.setItemText(1, self._t("audio_preload_track"))
            self.cmbPreload.setItemText(2, self._t("audio_preload_bg"))
            if cur_pl is not None:
                self.cmbPreload.setCurrentIndex(
                    max(0, self.cmbPreload.findData(cur_pl)))
            self.chkPureSilence.setText(self._t("audio_silence"))
            self.chkUltraSilence.setText(self._t("audio_ultra_silence"))
            self.chkIsolatedEngine.setText(self._t("audio_isolated_engine"))
            cur_dsd = self.cmbDsd.currentData()
            self.cmbDsd.setItemText(0, self._t("audio_dsd_pcm"))
            self.cmbDsd.setItemText(1, self._t("audio_dsd_dop"))
            if cur_dsd is not None:
                self.cmbDsd.setCurrentIndex(
                    max(0, self.cmbDsd.findData(cur_dsd)))
            self.lblDsdNote.setText(self._t("audio_dsd_note"))
            if hasattr(self, "btnClearRamCache"):
                self.btnClearRamCache.setText(self._t("cache_clear_btn"))
            self._cache_live()

            # SysOptimizer tab
            self._boxOptStatus.setTitle(self._t("opt_box_status"))
            for obj, tr_key in (
                ("cfgBadgeRt", "opt_row_rt"),
                ("cfgBadgeMlock", "opt_row_mlock"),
                ("cfgBadgeBaloo", "opt_row_baloo"),
                ("cfgBadgeCaProc", "opt_row_caproc"),
                ("cfgBadgeEngine", "opt_row_engine"),
                ("cfgBadgeHalDiag", "opt_row_hal"),
                ("cfgBadgeCaf", "opt_row_caf"),
                ("cfgBadgeMacBg", "opt_row_mac_bg"),
            ):
                pair = self._opt_rows.get(obj)
                if pair:
                    pair[0].setText(self._t(tr_key))
            self.btnSetup.setText(self._t("opt_btn_setup"))
            self.lblSetupNote.setText(self._t("opt_setup_note"))
            self._boxOptSw.setTitle(self._t("opt_box_sw"))
            self.chkOpt.setText(self._t("opt_chk_enable"))
            self.chkRt.setText(self._t("opt_chk_rt"))
            self.chkMlock.setText(self._t("opt_chk_mlock"))
            self.chkBaloo.setText(self._t("opt_chk_baloo"))
            self.chkCaf.setText(self._t("opt_chk_caf"))
            self.chkGcPause.setText(self._t("opt_chk_gc"))
            self._opt_status()

            # Shortcuts tab
            self.lblScHint.setText(self._t("sc_hint"))
            self._boxScPlay.setTitle(self._t("sc_grp_playback"))
            self._boxScView.setTitle(self._t("sc_grp_view"))
            self.btnResetShortcuts.setText(self._t("sc_reset_btn"))
            for aid, (lb, btn) in self._sc_rows.items():
                lb.setText(self._sc_label(aid))
                btn.set_texts(self._t("sc_press"), self._t("sc_unset"))

            # Language tab
            self._boxLang.setTitle(self._t("lang_box"))
            for code, (btn, lt, ld) in self._lang_card_labels.items():
                tkey = "lang_ja_title" if code == "ja" else "lang_en_title"
                dkey = "lang_ja_desc" if code == "ja" else "lang_en_desc"
                lt.setText(self._t(tkey))
                ld.setText(self._t(dkey))
                btn.setAccessibleName(f"{self._t(tkey)} {self._t(dkey)}")
            self.lblLangNote.setText(self._t("lang_note"))

            # Update tab
            self.btnUpdateReleases.setText(self._t("upd_btn_releases"))
            self._boxUpdGh.setTitle(self._t("upd_box_gh"))
            self.lblUpdGhDesc.setText(self._t("upd_gh_desc"))
            self._boxUpdLocal.setTitle(self._t("upd_box_local"))
            self.lblUpdLocalDesc.setText(self._t("upd_local_desc"))
            self.txtUpdateRepo.setPlaceholderText(self._t("upd_repo_ph"))
            self.btnUpdateBrowse.setText(self._t("upd_btn_browse"))
            self.btnUpdateSaveRepo.setText(self._t("upd_btn_save_repo"))
            self.btnUpdateLocal.setText(self._t("upd_btn_local"))
            self._refresh_update_meta()
            self.apply_update_check_result(self._upd_last_result)
        finally:
            self._syncing = prev_sync
        if not skip_layout:
            self._sync_lib_col_width()

    def _badge_row(self, grid: QGridLayout, r: int, title: str,
                   objname: str) -> None:
        lb = QLabel(title)
        lb.setWordWrap(True)
        grid.addWidget(lb, r, 0)
        badge = QLabel("…")
        badge.setObjectName(objname)
        badge.setAlignment(
            Qt.AlignmentFlag.AlignLeft
            | Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(badge, r, 1)
        self._opt_rows[objname] = (lb, badge)

    def _hide_opt_rows(self, *objnames: str) -> None:
        for name in objnames:
            for w in self._opt_rows.get(name, ()):
                w.setVisible(False)

    def _set_opt(self, key: str, attr: str, on: bool) -> None:
        if not self._syncing:
            if key == "opt_caf":
                self.win.player.set_opt_caf(bool(on))
            else:
                setattr(self.win.player, attr, bool(on))
            self.win.settings.set(key, bool(on))
            if key in ("opt_baloo", "opt_caf"):
                self._opt_status()
            if key == "opt_mlock" and not on:
                self.win.player.release_pins()

    def _toggle_opt(self, on: bool) -> None:
        if self._syncing:
            return
        self.win.player.optimize = bool(on)
        self.win.settings.set("optimize", bool(on))
        if not on:
            self.win.player.release_pins()
            self.win.player.sleep_guard.stop()
        self._opt_status()
        self.win.header.btnSysOpt.blockSignals(True)
        self.win.header.btnSysOpt.setChecked(on)
        self.win.header.btnSysOpt.blockSignals(False)
        self.win._update_sysopt_badge()

    # ---------- OS privilege setup ----------
    @staticmethod
    def _setup_script() -> str:
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))))
        return os.path.join(root, "scripts", "setup_optimizer.sh")

    def _setup_os(self) -> None:
        script = self._setup_script()
        cmd = f'pkexec bash "{script}"'
        try:
            r = subprocess.run(
                ["pkexec", "bash", script],
                capture_output=True, text=True, timeout=180)
            code, err = r.returncode, r.stderr
        except (OSError, subprocess.TimeoutExpired) as exc:
            code, err = -1, str(exc)
        if code == 0:
            self._result_box(
                QMessageBox.Icon.Information,
                self._t("opt_setup_title"),
                self._t("opt_setup_ok"),
                cmd)
        else:
            self._result_box(
                QMessageBox.Icon.Warning,
                self._t("opt_setup_title"),
                self._t("opt_setup_fail", code=code),
                cmd + "\n" + (err or "").strip()[:600])
        self._opt_status()

    def _result_box(self, icon, title: str, text: str,
                    cmd: str) -> None:
        box = QMessageBox(self)
        box.setObjectName("cfgOptResult")
        box.setIcon(icon)
        box.setWindowTitle(title)
        box.setText(text)
        box.setInformativeText(cmd)
        box.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
            | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.setModal(False)
        box.show()

    _syncing = False

    # ---------- state sync ----------
    def refresh_from_state(self) -> None:
        self._syncing = True
        try:
            st = self.win.settings
            lang = str(st.get("settings_lang", "ja") or "ja")
            self._lang = lang if lang in ("ja", "en") else "ja"
            if self._lang == "en":
                self.rbLangEn.setChecked(True)
            else:
                self.rbLangJa.setChecked(True)
            self._sync_audio_os_visibility()
            self._sync_opt_os_visibility()
            bold_on = bool(getattr(self.win, "_bold_ui",
                                   st.get("bold_ui", False)))
            if bold_on:
                self.rbBoldOn.setChecked(True)
            else:
                self.rbBoldOff.setChecked(True)
            self._visibility_badge()
            vis_m = str(getattr(self.win.direct.spectrum, "mode", "")
                        or st.get("cover_visualizer", "silk") or "silk")
            vi = self.cmbCoverVis.findData(vis_m)
            self.cmbCoverVis.setCurrentIndex(max(0, vi))
            self.chkCoverFsHide.setChecked(
                bool(st.get("cover_fs_autohide", True)))
            self.chkRememberGeo.setChecked(
                bool(st.get("remember_window_geometry", True)))
            self.chkResumeSession.setChecked(
                bool(st.get("resume_session", False)))
            self.lblRoot.setText(
                os.path.realpath(self.win.music_root or "?"))
            n_al, n_tr = self._lib_counts()
            self.lblStats.setText(
                self._t("lib_stats", al=n_al, tr=n_tr))
            self.chkAutoScan.setChecked(
                bool(st.get("auto_scan", True)))
            def _safe_int(key: str, default: int) -> int:
                try:
                    v = st.get(key, default)
                    return default if v is None else int(v)
                except (TypeError, ValueError):
                    return default

            idx = self.cmbRecent.findData(_safe_int("recent_days", 90))
            self.cmbRecent.setCurrentIndex(max(0, idx))
            eff_mode = (
                "desktop"
                if (self.win.player.mode == "pure"
                    and getattr(self.win.player, "_alsa_failed", False))
                else self.win.player.mode
            )
            self.cmbMode.setCurrentIndex(0 if eff_mode == "pure" else 1)
            self._fill_dacs()
            bi = self.cmbBuffer.findData(
                _safe_int("pure_buffer_us", 500000))
            self.cmbBuffer.setCurrentIndex(max(0, bi))
            want = _safe_int("audio_cache_mb", RAM_DEFAULT)
            ci = self.cmbCache.findData(want)
            if ci < 0:
                self.win.player.set_audio_cache_mb(RAM_DEFAULT)
                ci = self.cmbCache.findData(RAM_DEFAULT)
            self.cmbCache.setCurrentIndex(max(0, ci))
            io_i = self.cmbCaIoFrames.findData(
                _safe_int("ca_io_buffer_frames", 0))
            self.cmbCaIoFrames.setCurrentIndex(max(0, io_i))
            rs_i = self.cmbRateSettle.findData(
                _safe_int("ca_rate_settle_ms", 200))
            self.cmbRateSettle.setCurrentIndex(max(0, rs_i))
            pl_i = self.cmbPreload.findData(
                str(st.get("preload_policy", "before_play")
                    or "before_play"))
            self.cmbPreload.setCurrentIndex(max(0, pl_i))
            self.chkPureSilence.setChecked(
                bool(st.get("pure_silence_mode", True)))
            self.chkUltraSilence.setChecked(
                bool(st.get("ultra_silence_mode", False)))
            self.chkIsolatedEngine.setChecked(
                bool(st.get("ca_isolated_engine", True)))
            dsd_i = self.cmbDsd.findData(
                str(st.get("dsd_mode", "pcm") or "pcm"))
            self.cmbDsd.setCurrentIndex(max(0, dsd_i))
            self.txtDiscogs.setText(
                str(st.get("discogs_token", "") or ""))
            self.chkOpt.setChecked(bool(self.win.player.optimize))
            self.chkRt.setChecked(bool(st.get("opt_rt", True)))
            self.chkMlock.setChecked(bool(st.get("opt_mlock", True)))
            self.chkGcPause.setChecked(bool(st.get("opt_gc_pause", True)))
            self.chkBaloo.setChecked(bool(st.get("opt_baloo", True)))
            self.chkCaf.setChecked(bool(st.get("opt_caf", True)))
            self._sync_shortcut_buttons(_sc.load_shortcuts(st))
            self._opt_status()
            self._refresh_update_meta()
            latest_upd = getattr(self.win, "_latest_update_check", None)
            if latest_upd is not None:
                self.apply_update_check_result(latest_upd)
        finally:
            self._syncing = False
        self._cover_sync()

    def _visibility_badge(self) -> None:
        bold_on = bool(getattr(self.win, "_bold_ui", False))
        top = self._t("vis_now_bold" if bold_on else "vis_now_std")
        meta = self._t("vis_meta_bold" if bold_on else "vis_meta_std")
        self.lblVisibilityNow.setText(
            '<div style="color:#34D399;font-size:17px;'
            f'font-weight:700;">{top}</div>'
            f'<div style="color:{S.TEXT_SUB};font-size:12px;">'
            f'{meta}</div>')

    def _fill_dacs(self) -> None:
        want = self.win.settings.get("priority_dac", "")
        self.cmbDac.blockSignals(True)
        self.cmbDac.clear()
        self.cmbDac.addItem(self._t("audio_dac_auto"), "")
        for d in self.win.player.devices:
            self.cmbDac.addItem(f"{d.name}  [{d.id}]", d.id)
        i = self.cmbDac.findData(want or "")
        self.cmbDac.setCurrentIndex(max(0, i))
        self.cmbDac.blockSignals(False)

    def _caf_state_text(self) -> tuple[str, str]:
        from pure_player.core import optimizer
        if optimizer.is_macos_iokit_sleep_active():
            return (self._t("opt_caf_iokit"), S.SUCCESS)
        if self.win.player.sleep_guard.active:
            return (self._t("opt_caf_active"), S.SUCCESS)
        if (bool(self.chkCaf.isChecked())
                and bool(self.win.player.optimize)):
            return (self._t("opt_caf_standby"), S.TEXT_DIM)
        return (self._t("opt_caf_off"), S.TEXT_DIM)

    def _schedule_opt_probe(self, force: bool = False) -> None:
        """v1.6.7: Run macOS `ps` background-noise probe OFF the GUI thread
        so opening Settings or switching tabs during playback never stalls
        QAudioSink / _MacPushPumper."""
        if sys.platform != "darwin":
            return
        now = time.monotonic()
        if not force and self._mac_bg_probes is not None and (
                now - self._opt_probe_ts < 3.0):
            return
        if self._opt_probe_busy:
            return
        self._opt_probe_busy = True
        self._opt_probe_gen += 1
        gen = self._opt_probe_gen

        def _work() -> None:
            from pure_player.core import optimizer
            try:
                probes = optimizer.macos_background_noise_probes()
            except Exception:
                probes = []
            try:
                self._optProbeDone.emit(gen, probes)
            except RuntimeError:
                pass

        threading.Thread(target=_work, daemon=True).start()

    def _on_opt_probe_done(self, gen: int, probes: object) -> None:
        self._opt_probe_busy = False
        if gen != self._opt_probe_gen:
            return
        self._mac_bg_probes = list(probes) if isinstance(probes, list) else []
        self._opt_probe_ts = time.monotonic()
        self._update_mac_bg_badge()

    def _update_mac_bg_badge(self) -> None:
        pair = self._opt_rows.get("cfgBadgeMacBg")
        if not pair:
            return
        badge = pair[1]
        if self._mac_bg_probes is None:
            badge.setText(self._t("opt_mac_bg_checking"))
            badge.setStyleSheet(_badge_css(S.TEXT_DIM))
        elif self._mac_bg_probes:
            procs = ", ".join(lbl for _p, lbl in self._mac_bg_probes)
            badge.setText(self._t("opt_mac_bg_busy", procs=procs))
            badge.setStyleSheet(_badge_css(S.ACCENT))
        else:
            badge.setText(self._t("opt_mac_bg_clean"))
            badge.setStyleSheet(_badge_css(S.SUCCESS))

    def _opt_status(self) -> None:
        from pure_player.core import optimizer
        linux = sys.platform == "linux"
        rt = optimizer.rtprio_available()
        rlim = optimizer.rtprio_limit()
        mk = optimizer.memlock_kb()
        pair_rt = self._opt_rows.get("cfgBadgeRt")
        b_rt = pair_rt[1] if pair_rt else None
        if b_rt is not None and linux:
            if rt:
                b_rt.setText(self._t("opt_rt_ok", rlim=rlim))
                b_rt.setStyleSheet(_badge_css(S.SUCCESS))
            else:
                b_rt.setText(self._t("opt_rt_no"))
                b_rt.setStyleSheet(_badge_css(S.ACCENT))
        pair_ml = self._opt_rows.get("cfgBadgeMlock")
        b_ml = pair_ml[1] if pair_ml else None
        if b_ml is not None:
            if mk < 0:
                b_ml.setText(self._t("opt_ml_unlim"))
                b_ml.setStyleSheet(_badge_css(S.SUCCESS))
            elif mk >= 2 * 1024 * 1024:
                b_ml.setText(self._t("opt_ml_ok", mib=mk // 1024))
                b_ml.setStyleSheet(_badge_css(S.SUCCESS))
            else:
                b_ml.setText(self._t("opt_ml_no", mk=mk))
                b_ml.setStyleSheet(_badge_css(S.ACCENT))
        pair_bl = self._opt_rows.get("cfgBadgeBaloo")
        b_bl = pair_bl[1] if pair_bl else None
        if b_bl is not None and linux:
            on = bool(self.chkBaloo.isChecked())
            b_bl.setText(self._t("opt_baloo_on" if on else "opt_baloo_off"))
            b_bl.setStyleSheet(_badge_css(
                S.SUCCESS if on else S.TEXT_DIM))
        pair_cp = self._opt_rows.get("cfgBadgeCaProc")
        b_cp = pair_cp[1] if pair_cp else None
        if b_cp is not None and not linux:
            b_cp.setText(self._t("opt_caproc_ok"))
            b_cp.setStyleSheet(_badge_css(S.SUCCESS))
        pair_eng = self._opt_rows.get("cfgBadgeEngine")
        b_eng = pair_eng[1] if pair_eng else None
        if b_eng is not None and not linux:
            from pure_player.core.backends import engine_client as ec
            if not self.win.player.ca_isolated_engine:
                b_eng.setText(self._t("opt_eng_off"))
                b_eng.setStyleSheet(_badge_css(S.TEXT_DIM))
            elif ec.is_engine_available():
                b_eng.setText(self._t("opt_eng_ok"))
                b_eng.setStyleSheet(_badge_css(S.SUCCESS))
            else:
                b_eng.setText(self._t("opt_eng_missing"))
                b_eng.setStyleSheet(_badge_css(S.ACCENT))
        pair_hal = self._opt_rows.get("cfgBadgeHalDiag")
        b_hal = pair_hal[1] if pair_hal else None
        if b_hal is not None and not linux:
            diag = (self.win.player.hal_diag(poll=False)
                    if callable(getattr(self.win.player, "hal_diag", None))
                    else None)
            if (diag is not None
                    and getattr(diag, "actual_sample_rate", 0.0) > 0.0
                    and self.win.player.is_running()):
                if diag.zero_copy_active:
                    mode = "Zero-Copy"
                elif getattr(self.win.player, "_direct_active_hint", False):
                    mode = "Direct RAM"
                else:
                    mode = "CoreAudio Direct"
                khz = diag.actual_sample_rate / 1000.0
                rtxt = f"{khz:.3f} kHz"
                b_hal.setText(self._t(
                    "opt_hal_active",
                    mode=mode,
                    rate=rtxt,
                    saf=diag.safety_offset_frames,
                    slips=diag.sample_slips,
                ))
                b_hal.setStyleSheet(_badge_css(
                    S.SUCCESS if diag.sample_slips == 0 else S.ACCENT))
            else:
                b_hal.setText(self._t("opt_hal_standby"))
                b_hal.setStyleSheet(_badge_css(S.TEXT_DIM))
        pair_cf = self._opt_rows.get("cfgBadgeCaf")
        b_cf = pair_cf[1] if pair_cf else None
        if b_cf is not None and not linux:
            txt, col = self._caf_state_text()
            b_cf.setText(txt)
            b_cf.setStyleSheet(_badge_css(col))
        if not linux:
            self._update_mac_bg_badge()
            if self.isVisible() and self.tabs.currentIndex() == self.TAB_SYSOPT:
                self._schedule_opt_probe()
        self.chkRt.setEnabled(True)
        if not linux:
            return
        has_conf = os.path.exists(
            "/etc/security/limits.d/99-pure-player.conf")
        if self._lang == "en":
            tip = ("rtprio not configured — automatically disabled when applied."
                   if has_conf else
                   "rtprio not configured — automatically disabled when applied "
                   "(use \"Setup OS Privileges…\" to configure)")
            if has_conf:
                tip += ("\nFound limits.d config file — log out and log back in "
                        "to KDE for it to take effect (app restart is not enough).")
        else:
            tip = ("rtprio 未設定 — 適用時は自動的に無効化されます。"
                   if has_conf else
                   "rtprio 未設定 — 適用時は自動的に無効化されます "
                   "（「OS権限をセットアップ…」で設定できます）")
            if has_conf:
                tip += ("\nlimits.d の設定済みファイルを検出 — この "
                        "セッションより後に KDE をログアウト→再ログイン"
                        "すると反映されます（アプリ再起動だけでは不可）")
        if not rt:
            if b_rt is not None:
                b_rt.setToolTip(tip)
            self.chkRt.setToolTip(tip)
