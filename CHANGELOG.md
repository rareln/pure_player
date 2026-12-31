# Changelog

Pure Player の全バージョン更新履歴です。

---

### v1.8.2（2026-12-31）— iMac Pro / RME Babyface Pure Direct 対応強化・macOS 13+ ネイティブ互換・モード切替デッドロック修正
- **CoreAudio Pure Direct のマルチチャンネル ＆ RME 公式ドライバ完全対応**（`coreaudio_bridge.c` / `coreaudio_bridge.h`）:
  - 物理フォーマット選定を `mChannelsPerFrame >= ch`（2ch 完全一致最優先 → 最小の余剰 ch を選択）・`Non-Interleaved`・複数モノラルストリーム・`VirtualFormat` フォールバックへ拡張し、RME Babyface（12ch / 10ch / 6ch 等の多チャンネル出力ストリーム）での Pure Direct 出力に対応。
  - `ca_open()` 時に `kAudioStreamPropertyVirtualFormat` を実測検証して IOProc が実際に要求する形式（Integer / Float32）とチャンネル構成を確定し、Mixable Integer 公開ドライバでの形式不整合・無音を根治。
  - `kAudioDevicePropertyPreferredChannelsForStereo` に連動するリアルタイム安全（`NO malloc / NO lock / NO float`）なマルチチャンネル展開・Non-Interleaved 展開レンダラーを実装（従来の 2ch DAC はゼロオーバーヘッド高速パスを完全維持）。
  - `HogMode` 非対応の DriverKit / 多クライアント環境でも HAL ダイレクト出力を継続できるよう頑健化し、`ca_close()` の Mixable 復元もストリーム自身のチャンネル数で実施。
- **macOS ネイティブ 3 バイナリの最小 OS バージョン整合**（`scripts/build_coreaudio_bridge.py`）:
  - `libcoreaudio_bridge.dylib` / `pure-audio-engine` / `libmacos_nowplaying.dylib` のビルド引数へ `-mmacosx-version-min=13.0` を明示追加し、`Info.plist`（`LSMinimumSystemVersion = 13.0`）と一致させて macOS 13 / 14 環境（Intel iMac Pro 等）での dyld ロード失敗を解消。
- **Pure Direct 失敗後のモード切替デッドロック修正**（`player.py` / `main_window.py` / `settings_dialog.py`）:
  - 排他出力のオープン失敗で共有出力へフォールバックした後、ヘッダーや設定ダイアログから `Pure Direct` を選び直しても即座に `Desktop / DSP` へ弾き戻されて切り替え不能になる不具合を修正（再選択時および停止時に失敗フラグをクリアし、ヘッダー・音量ロック・設定ダイアログ表示を完全同期）。
- **RME 公式ドライバの DAC 自動判別 ＆ 診断ログ強化**（`base.py` / `coreaudio_output.py`）:
  - `AppleUSBAudioEngine` UID に加えて USB / Thunderbolt / FireWire transport およびベンダー/製品名（`RME` / `Babyface` / `Fireface` 等）でも外部 DAC を自動認識し、ブリッジ読込・オープン失敗時の詳細を `stderr` へ出力。

### v1.8.1（2026-12-31）— フッター UI 精密整列（NOW PLAYING 3 行揃え・スピーカーアイコン拡大＆近接）・リモート CD サーバーキャッシュ修正
- **フッター NOW PLAYING エリアの水平ライン整列＆行間バランス調整**（`player_bar.py`）:
  - 左下 NOW PLAYING ブロック（ジャケット 64×64px 横）の 3 行（曲名・アルバム名・アーティスト名）の行高と配置を最適化し、**曲名の上辺＝ジャケットの上辺（0px 誤差）**、**アーティスト名の下辺＝ジャケットの下辺（0px 誤差）** に完全合致させつつ、3 行間に均等で読みやすい余白を配分。
- **フッター音量エリアのスピーカーアイコン拡大＆近接配置**（`player_bar.py`）:
  - スピーカーアイコン（`btnVolMute`）を 1.1 倍（`18px → 20px`）へ拡大し、音量ラベル（`100%`）の無駄な左余白とギャップを詰めてスピーカーマークを音量表示へ自然に近接配置（ヘッダー `OPT` 揃え・Pure Direct 切替時の位置不変を維持）。
- **リモート Audio CD サーバーの RAM キャッシュ合体レース修正**（`cd_network.py`）:
  - 最終フレーム送信直後にクライアントが正常クローズした EOF を途中切断と誤認してサーバー側 RAM 化（`tails` / `ram_store`）がスキップされるレース、および `read_sem` 解放順序レースを修正。
- **CI 安定化**（`.github/workflows/` / `tests/`）:
  - GitHub Actions の Python 3.12 固定、macOS `iconutil` `.icns` チャンク検証対応、ラジオ `Local` タブのロケール非依存化、ストリーム終了レース修正を実施。

### v1.8.0（2026-12-30）— GitHub 公開・macOS 単体アプリ化（Apple Silicon / Intel 両対応）・ハイブリッド自動アップデート・GPL 依存完全撤廃
- **macOS 単体アプリ（`Pure Player.app`）パッケージング ＆ GitHub Releases 自動ビルド**（`scripts/build_macos_app.py` / `.github/workflows/release-mac.yml`）:
  - PyInstaller `--onedir` 方式により Python ランタイム・PySide6・純 C ネイティブ 3 バイナリ（`libcoreaudio_bridge.dylib` / `pure-audio-engine` / `libmacos_nowplaying.dylib`）を同梱した自己完結型 `Pure Player.app`（`.zip` / `.dmg` / `SHA256SUMS.txt`）を Apple Silicon（`arm64`）および Intel（`x64`）の両アーキテクチャで自動生成。
  - 新設 `core/runtime.py` により、通常の開発実行と単体 `.app`（`sys.frozen`）の双方でネイティブバイナリ・アセット・Homebrew `PATH`（`ffmpeg` / `ffprobe`）を透過解決。
- **ハイブリッド・アップデート ＆ アンバー点滅通知 UI**（`core/updater.py` / `scripts/update-mac.sh` / `scripts/install-mac.sh` / `ui/header.py` / `ui/settings_dialog.py` / `ui/main_window.py`）:
  - **GitHub Releases 1 クリック更新**：起動時にバックグラウンドで最新版を確認。更新がある場合はヘッダー右上の歯車アイコンがアンバー色に点滅し、クリックすると `Settings ▸ Update` タブが自動選択された状態でアンバー点滅（`Pure Direct` 再生中・Pure Silence 時は CPU 起床 0 回/秒を維持するため点滅を自動停止し点灯固定）。`1クリックで更新` でアーキテクチャ自動判別（Rosetta 2 対応）→ ダウンロード → SHA-256 検証 → CoreAudio / `pure-audio-engine` 安全終了 → バックアップ付き原子差し替え（失敗時自動ロールバック）→ 自動再起動まで完結。
  - **ローカル 1 コマンド／1 クリック更新（`scripts/update-mac.sh`）** および **初回 1 コマンド導入（`scripts/install-mac.sh`）** を実装。
  - Private リポジトリでの事前検証向けに `PURE_PLAYER_GITHUB_TOKEN` 任意認証（クロスホストリダイレクト時のトークン非転送保護付き）を搭載。
- **ライセンス整理 ＆ GPL 依存完全撤廃**（`LICENSE` / `THIRD_PARTY_LICENSES.txt` / `core/tagging.py`）:
  - 唯一の GPL-2.0 依存であった `mutagen` を削除し、ID3v2（WAV / MP3 / AIFF / DSF）・ID3v1・FLAC（VorbisComment + PICTURE）・Ogg（Vorbis / Opus / Ogg-FLAC）・MP4 / M4A（atoms + `covr`）・WAV RIFF INFO に全対応するゼロ外部依存の純 Python タグ＆アートワークパーサへ刷新。
  - All Rights Reserved（個人非商用利用許可＋第 4 条サードパーティ OSS 規定）の `LICENSE` および `THIRD_PARTY_LICENSES.txt` を整備。
- **公開前総合監査・サニタイズ・ドキュメント刷新**（`core/settings.py` / `core/library_db.py` / `README.md`）:
  - 既定ミュージックフォルダを OS 汎用 `~/Music` へ変更、`.dsf`/`.dff` の `dsd_dop` 直プローブ化（`ffmpeg` 不在でも DoP 再生可能）、`ffmpeg` 不在時の分かりやすい導入案内を追加。
  - テスト内ローカルパス・IP サニタイズ、`README.md` 全面刷新、GitHub Actions CI（`.github/workflows/ci.yml`）を導入。

### v1.7.1（2026-12-28）— Internet Radio ライブメタデータ更新・UI 統一・macOS ネイティブメニューバー・分数 total time 表記
- **Internet Radio NOW PLAYING リアルタイム更新（ICY ＋ Ogg-FLAC チェーンストリーム両対応）**（`decoder.py` / `player.py` / `main_window.py`）:
  - HTTP ストリーム時の `ffmpeg` を `-loglevel verbose` 化し、`[http/https @ ...] Metadata update for StreamTitle: ...` をリアルタイムパースして、MP3 / AAC / Icecast・Shoutcast 局の曲変更を即時反映。
  - 新設 `OggMetadataSniffer` により、Radio Paradise `flacm` や Pure Lounge `lounge.ogg` などの Ogg-FLAC / Vorbis / Opus チェーンストリームでも論理ストリーム切替時の `VORBIS_COMMENT`（`ARTIST` / `TITLE`）を非破壊抽出してリアルタイム更新。
  - 局切替・停止時の `_icy_title` リセット（前局の曲名残留を解消）およびストリーム実測フォーマット確定時の下部バー 2 行目リアルタイム更新を追加。
- **Internet Radio カード＆下部プレーヤーバー UX 改善**（`radio_view.py` / `player_bar.py` / `main_window.py` / `sidebar.py` / `inputs.py` / `styles.py`）:
  - ラジオ局カードのジャケット右下に Albums と同一デザインの再生マークを追加（カードホバー時灰色、クリックで下部詳細パネル展開＋最上段 `streams[0]` を再生、再生中緑色 `#34D399` 常時表示）。右上のお気に入りハートも Albums 同様「登録済みは常時アンバー／未登録はカードホバー時のみ灰色表示」へ統一。
  - 左下プレーヤーバー 3 行目（ラジオ局名／ローカル楽曲のアーティスト名）のフォントサイズを 1.1 倍（`14px`）へ拡大。ラジオ再生時（および停止後）も 3 行目のラジオ局名クリックで Internet Radio の当該局を選択・中央スクロール・下部詳細展開できるよう対応（フィルタで隠れている場合は自動解除、`show_view()` での左サイドバー選択ハイライト同期も全ビューへ適用）。
  - `+ Add URL…` ボタン押下後のアンバー枠線残留を `reset_button_hover()` で修正し、Audio CD・EQ プリセット・サイドバーのモーダルダイアログ起動ボタンへも横展開。
  - カスタム登録局の削除機能（カード右クリック `Delete Custom Station` および詳細パネル `Delete Station` ボタン）を追加。
  - `QSplitter::handle` をフラット透明化し、Internet Radio 下部詳細画面の中央最上部に表示されていた OS ネイティブのハンドル突起（macOS 丸ポッチ／Linux 点々）を除去。
- **macOS ネイティブグローバルメニューバー & `About Pure Player`**（`app.py` / `main_window.py` / `media_chrome.py` / `styles.py`）:
  - `Pure Gain` / `Pure Ripper` と同一構成の macOS グローバルメニューバー（`Pure Player` / `File` / `View` / `Playback` / `Window`）を実装（Linux ではウィンドウ高さを消費しないよう非表示維持）。
  - `Pure Player → About Pure Player` でバージョンおよびランタイム診断（アーキテクチャ・出力モード・アクティブ DAC・CoreAudio Bridge / Pure Audio Engine 状態）を表示。`Settings…`（`Cmd+,`）は既存ショートカットと重複しないよう連動、`Quit Pure Player`（`Cmd+Q`）は `MainWindow.close()` 経由で排他モード・独立エンジンを安全解放。
- **合計時間（`total time`）の分数のみ表記化**（`track_table.py` / `queue_view.py`）:
  - Albums / Recently Added / Favorite Albums / Playlists / Audio CD / Play Queue すべての合計時間表示で 1 時間繰り上げを廃止し、`1:07:40` → `67:40`、`1:47:55` → `107:55` のように分数のみで統一表記。
- **macOS Pure Direct モードでの WAV → Internet Radio 切替安定化**（`player.py` / `qt_output.py` / `main_window.py`）:
  - Pure Direct WAV 再生中からラジオ局へ切り替えた際に CoreAudio Hog Mode を即時解放（`drain=False` ＋ GC 復帰）し、GUI スレッドからの Hog 中 `QMediaDevices` 呼び出し・不要な `backend.resume()` IPC を排除してビーチボール発生を根治。
  - `NullOutput` フォールバック非再利用、`SinkHost` リクエスト個別 `Event`＋タイムアウト時ゾンビ破棄、遅延 `"stopped"` シグナル保護、および `_is_live_item()` による排他経路誤爆防止を実装。
- **検証**: 新規テスト `tests/test_v171_radio_and_macos_menu.py`（22 件：実 `ffmpeg` ＋ローカルモックによる ICY 3 曲連続更新・Ogg-FLAC チェーン 2 曲連続更新 E2E・カード再生マーク・バージャンプ・1.1 倍フォント・macOS メニューバー & About・スプリッタ突起ゼロ・分数 total time・macOS Pure Direct WAV→Radio 切替＆SinkHost 回復を網羅）を追加。全テスト **777 passed, 1 skipped, 0 failed**、`ruff check` 警告 0 件、`uv build --offline` 成功、Mac Studio / iMac Pro 実機確認済み。

### v1.7.0（2026-12-23）— Zero-Copy Pre-Packed RAM-to-USB Engine（音質向上総仕上げ）
- **RAM → CoreAudio HAL → USB 経路のゼロコピー化＆64 曲連続キュー刷新（`coreaudio_bridge.h/.c` / `pure_audio_engine.c` / `player.py`）**:
  - **真のゼロコピー・プレパック固定 RAM プール**: `pure-audio-engine` のキャッシュエントリ（`PackedCacheEntry`）を参照カウント保護・16 KiB アライン・DAC 物理形式変換済み・`mlock()` 固定済みへ刷新（再生中・キュー装填中のクリア／追い出しは `g_retired_head` で遅延安全解放）。
  - **64 曲ロックフリー連続リングキュー（`CA_DIRECT_QUEUE_CAP = 64`）**: 従来の 2 スロットを 64 エントリへ拡張し、`ca_direct_load_ref` / `ca_direct_enqueue_ref` ゼロコピー参照 API を新設。`before_play` 時は `AudioDeviceStart()` 前にアルバム後続曲（最大 24 曲）を一括登録し、**アルバム再生中のコピー 0 回・変換 0 回・`mlock` 0 回・IPC 0 回**を実現。
  - **OS ファイルキャッシュ（UBC）バイパス & 1 パス変換**: `open()` ＋ `fcntl(fd, F_NOCACHE, 1)` ＋ 1 MiB ページアラインストリーミング読込で UBC 汚染と一時全曲 `malloc` を撤廃。単一イメージ CUE アルバムは親 WAV 全体を 1 エントリ連続ロードし、各トラックを 0 バイトコピーのオフセットスライスで再生。
  - **IOProc ホットパス極限化 & 制御 QoS 適正化**: 制御フラグ群を単一の `atomic_uint32_t ctrl_mask` へ統合（定常再生時 1 命令スキップ）。IPC 待機メインスレッドの不要な `ca_set_thread_qos()`（P コア高クロック昇格）を撤廃。
- **CoreAudio HAL 高度制御・ゼロコスト時間軸監視・最小バッファ対応（`coreaudio_bridge.c` / `coreaudio_output.py` / `settings_dialog.py`）**:
  - **`CoreAudio I/O バッファ` に `64 frames` / `128 frames` を追加**（既定値 `Auto-Max ≤ 4096` は汎用性のため維持）。急激なレート切替（44.1 kHz → 192 kHz）時の OS 既定フレーム保持・60 ms セトル待機・同一フレーム 1 回自動リトライ・IOProc 再生成付き安全フォールバックを実装。
  - **`kAudioHardwarePropertyPowerHint` (`None`)** 明示保証、多ストリーム DAC 向け **`kAudioDevicePropertyIOProcStreamUsage`** 最適化、および **`inOutputTime->mSampleTime` ゼロコスト時間軸スリップ監視**（`CaHalDiag` / `ENG_CMD_GET_HAL_DIAG`）を実装。
  - Settings ▸ SysOptimizer へ **CoreAudio HAL / Zero-Copy ライブ診断バッジ**（`Zero-Copy` / `Direct RAM` / `CoreAudio Direct`・実測レート・`Safety Offset`・スリップ数）を追加し、再生切替に連動したリアルタイム自動更新に対応。
- **Apple Silicon ARM64 ABI バグ根絶・実機安定化・UI 整理（`engine_client.py` / `coreaudio_output.py` / `player.py` / `settings_dialog.py`）**:
  - macOS ARM64 上で `ctypes` 経由の可変長引数関数 `shm_open` がスタック未初期化値を権限 `mode` として渡していた ABI 不整合を特定し、CPython 標準組み込み C 拡張 `_posixshmem`（正規 `<sys/mman.h>` 可変長 ABI 準拠・`resource_tracker` 不使用）へ刷新。RME ADI-2/4 Pro SE および M2TECH hiFace Evo Two（Evo Clock Two 接続）の双方で `64 frames` 固定のまま WAV / FLAC 24-bit 192 kHz / MP3 / iMac Pro リモート CD の全フォーマット安定動作を実機確認。
  - `open()` / `reconfigure()` 直後の IOKit スリープ抑止状態即時同期（他曲選曲時のバッジ消灯を解消）、`ca_get_hal_diag()` の `g_direct.enabled` 検証、レート切替直後の過渡 `ActualSampleRate` フィルタ、設定変更時の即時 `reconfigure()` 反映を実装。
  - Settings ▸ Display の「文字の視認性」内注記ラベルを削除し、COVER VIEW 表示設定との間隔を他セクションと均一化。
- **検証**: C11 厳格ビルド（`-Wall -Wextra -Werror`）警告 0 件、`ruff check .` 警告 0 件、新規総合テスト `tests/test_audiophile_v170.py`（9 件）追加、全テスト **755 passed, 1 skipped, 0 failed**。

### v1.6.10（2026-12-22）— 全層総合監査メンテナンスリリース（オーディオコア・C/Obj-C ネイティブ・セキュリティ・UI/ライフサイクル全方位改修）
- **致命的バグ・v1.6.9 回帰・ライフサイクル修正（Phase 1）**:
  - `capture_ctrl.py` の `PROJ_DIR` 参照ズレ（systemd デーモン登録時の `WorkingDirectory`）および `UNIT_TEMPLATE` のクォート・改行混入を修正。
  - Route-All ON 時に OS デフォルトを仮想シンクへ切り替える**前**に物理 DAC 記述子を解決・ピン留めするよう順序を修正（自己ループバック防止ガード修復）。`daemon.py` の既存シンク誤削除防止、`LevelMeter` の `OSError` 安全縮退を追加。
  - Repeat バッジ表示ズレ（`("", "ALL", "1")[mode % 3]`）、`icons.draw_record()` Y 座標、`HeaderBar.set_view()` お気に入り同期、`JacketDelegate` 親指定＆再利用、`SettingsDialog` Bold 保護＋太字詳細度・`_cache_timer` 停止・`optimize` 設定永続化、`--library-dir` パス結合、`DesktopEntry` 統一、OS/WM フルスクリーン解除＆最小化検知、`closeEvent` 冪等化、起動遅延タイマー子管理化を修正。
- **オーディオコア・ネイティブ C / Obj-C 層の安定化（Phase 2）**:
  - `player.py` でブロッキングするバックエンド終了処理を `_ctl` ロック外へ分離（GUI ↔ 再生スレッドの AB-BA デッドロック根治）。`set_shuffle()` / `set_repeat()` 整備、シャッフル時 `set_queue(start)` 修正、シーク時 `flush()` とポーズ中時計再基準化、Direct RAM 失敗時クリーンアップ、Desktop 切替時 `gc.enable()` を実施。
  - `alsa_output.py` に `AlsaLib._lock`・`c_uint` 引数型統一・`-EBUSY` 限定リトライ・停止イベント・4×ch 境界切り揃えを追加。`qt_output.py` macOS 同期フラッシュ、`null_output.py` ポーズ時間二重加算を修正。
  - `coreaudio_output.py` の `_buf_ptr` keepalive 返却（UAF 解消）、`coreaudio_bridge.c` の `CaRing.buf` release/acquire 公開・無ロック解放除去・ポーズ中シーク先行化・ObjC autorelease pool・連続レート展開、`pure_audio_engine.c` の `data` 先行 WAV・SHM `fstat`＋2 GiB 上限・`sigaction`・`umask(0077)`、`macos_nowplaying.m` の `_Atomic g_cb`＋同期 `np_shutdown()` を修正。
  - `dsp_eq.py` TOCTOU 解消、`decoder.py` 早期終了時 `_detected.set()`・`_meta_lock`、`riff_wav.py` `RawPcm.sample_bytes` 明示、`cue_parser.py` 非引用符 `FILE`/非 AUDIO 除外、`audio_tap.py` `reset()` ロック統一を実施。
- **データ層・外部連携・セキュリティ・個別 UI 品質改善（Phase 3）**:
  - `cd_network.py` に同時接続制限（`BoundedSemaphore(16)`→503）・`POST /api/cd/eject` の CSRF `Origin` 検証（403）・オプトイン `auth_token` 認証・空レンジ 416・300 秒締切・200 送信順序修正を追加。
  - `cover_fetcher.py` の `kana_to_romaji()` ひらがな破壊バグ修正・Discogs v2 フィールド優先・`cancel` 伝播・20 MiB 上限・TOCTOU 防止、`cd_drive.py` の 4 バイト `carry` バッファ・途中失敗検知・`429` リトライ＆`Retry-After` 上限・キャッシュトークン無害化を実施。
  - `library_db.py` 読取専用ワーカー DB・隠しフォルダ枝刈り・`LIKE` エスケープ・原子 M3U8、`tagging.py`・`drop_import.py`・`session.py`・`settings.py`・`shortcuts.py`・`models.py`・`radio.py`・`radio_data.py`・`mpris.py` の堅牢化を実施。
  - `cover_view.py` 無音/最小化時の 60fps 停止＆`CoverArt` キャッシュ、`eq_widget.py` Graphic EQ プリセット補間・Pure Direct バイパス保護・`apply_spec` 音途切れ解消、`radio_view.py` `RowBgDelegate` 単一再利用・URL 検証、`track_table.py` / `cd_view.py` / `capture_view.py` / `crystal.py` / `queue_view.py` / `console_view.py` / `sidebar.py` を全面改善。
- **テスト・ビルド・ドキュメント同期（Phase 4）**:
  - 新規回帰テスト `tests/test_audit_v169_fixes.py`（17 件）を追加し、テスト警告を 1,083 件 → 10 件（`RuntimeWarning` 0 件）へ削減、`scripts/build_macos_app.py` の 3 バイナリ検査を拡充。全 **746 passed, 1 skipped, 0 failed**、`ruff check` 警告 0 件、`uv build --offline` 成功を確認。

### v1.6.9（2026-12-22）— 100% 表示統一 ＆ 視認性向上（Bold Text）・ウィンドウ復元・Display 設定拡充・macOS Now Playing ＆ メディアキー連携・待機セッションレジューム・大規模モジュール分割
- **UI Scale 廃止（100% 固定統一）＆ 視認性向上機能（Bold Text）**:
  - Kubuntu PC・iMac Pro・55 インチ TV（Mac Studio）全環境で最も見やすい 100% 表示へ統一し、旧 UI Scale 切替（Auto / 150% / 200%）と画面移動時の不要な再スケールを廃止（既存の `settings.json` 旧 `scale` 値および CLI `--scale` オプションは後方互換のため安全に無視）。オーディオ再生・DSP 層は一切無変更。
  - `Settings ▸ Display` へ **「文字の視認性 (Text Visibility)」**（`標準 (Standard)` / `太字・高視認性 (Bold Text)`、JA/EN 両対応、即時反映）を新設。通常テキストを `Bold (700)`、ロゴ・見出し・アルバムカード 1 行目・フッター曲名・現在再生中行を `ExtraBold (800)` とする階層メリハリを全 UI コンポーネント・カスタム描画・`QFontMetrics` 幅計測へ連動。Settings ダイアログ内および `COVER VIEW` はデザイン保護のため隔離。
  - `signalpath.py` / `player_bar.py` / `capture_view.py` の `"monospace"` ハードコードを `S.mono_family()`（macOS=`SF Mono` / Linux=`JetBrains Mono`）へ統一し、macOS での幅計測精度を向上。
- **ウィンドウ位置・サイズ・最大化状態の記憶と復元 ＆ Display タブ拡充**:
  - 新設 `core/session.py` のマルチディスプレイ安全クランプにより、終了時のウィンドウ矩形・最大化状態を記憶・復元（外部モニター取り外し時はプライマリ画面中央へ自動復帰、フルスクリーン終了保護付き）。
  - `Settings ▸ Display` に **「COVER VIEW 表示設定」**（ビジュアライザー切替コンボ双方向同期＋フルスクリーン 3 秒自動隠蔽 ON/OFF）および **「ウィンドウ・起動時の動作」** を集約（JA/EN 固定サイズ・全 6 タブ縦スクロールバー 0 維持）。
- **macOS Now Playing ＆ メディアキー連携（`MediaPlayer.framework`）**:
  - 新設 `core/backends/native/macos_nowplaying.m`（Objective-C ARC、`pyobjc` 依存ゼロ）および `core/macos_media.py`（`MacMediaController`）により、macOS コントロールセンター／ロック画面への曲情報・ジャケット表示とキーボード／リモコンのメディアキー操作を実現。イベント駆動 0 回/秒ポーリングにより `Pure Silence` / `Ultra Silence` と完全両立（`scripts/build_coreaudio_bridge.py --verify` で `libmacos_nowplaying.dylib` を一括ビルド＆検証）。
- **前回再生セッションの任意待機レジューム機能**:
  - `Settings ▸ Display` で ON にした場合（既定 OFF）、終了時のローカル曲キュー・トラック番号・再生位置を `session.json` へ原子保存し、次回起動時は自動発音せず DAC も掴まない待機状態で復元（▶ 押下 1 回で前回位置から再開）。
- **巨大ファイルの段階的モジュール分割リファクタリング**:
  - `main_window.py`（4,261 → 2,611 行）から責務別 Mixin パッケージ `ui/controllers/`（`capture_ctrl` / `cd_ctrl` / `cover_import` / `media_chrome`）を、`library_view.py`（3,017 → 1,697 行）から `ui/track_table.py` を、`player.py`（3,867 → 3,661 行）から `core/audio_cache.py` を分離し、挙動・音質・全テスト互換性を 100% 維持したまま保守性を大幅向上。
- **テスト・実機検証**: 新規テスト `tests/test_bold_ui_and_fixed_scale.py`（6 件）および `tests/test_ux_phase2_5.py`（7 件）を追加し、全 **729 passed**、`ruff check` 警告 0 件、`uv build --offline` 成功、実機確認完了。

### v1.6.8（2026-12-22）— COVER VIEW 全面刷新（Luxe Gallery・シームレス全画面背景・4 モード時間同期ビジュアライザー・フルスクリーン自動隠蔽）＆ UX 強化（ショートカット設定タブ・対数音量・Linux MPRIS2）
- **COVER VIEW 全面刷新（Luxe Gallery & シームレス全画面背景）**:
  - **シームレス全画面アンビエント背景**: 単色ラジアルグラデーションを廃止し、ジャケット画像を多段ブラー展開した有機的カラーメッシュ＋ダークスタジオベール＋ビネット＋極微細フィルムグレイン（8-bit カラーバンディング完全消去）へ刷新。COVER VIEW 表示中は `HeaderBar` / `PlayerBar` / `QStatusBar` の黒背景を透過させ、ウィンドウ最上端から最下端まで継ぎ目なく広がる一体デザインを実現（曲切替時 450 ms クロスフェード）。
  - **主役アートワーク ＆ エディトリアル・タイポグラフィ**: ジャケット上限を `360 px → 560 px` へ大幅拡大し、ウィジェット境界で切れない多層ソフトドロップシャドウ＋1 px インナーエッジハイライトを付与。右カラムへコンテキスト行（`NOW PLAYING • TRACK 03 / 08`）、光学的左端揃えの大型タイポグラフィ、`UP NEXT` 次曲プレビューを配置。
  - **左下フッター重複の解消**: COVER VIEW 表示中のみ左下フッターの重複するサムネイルと 3 行テキストを `setRetainSizeWhenHidden(True)` で非表示化し、中央シークバーやトランスポートの位置を 1 px もずらさずスッキリした鑑賞画面を実現。
  - **フルスクリーン鑑賞モード（シアター自動隠蔽）**: `F` キー・右下ベクターアイコン・余白ダブルクリックでフルスクリーン切替、`Esc` で解除。COVER VIEW フルスクリーン時は 3 秒間の無操作で上下バーと右下操作群を自動隠蔽し、マウス移動で即復帰（カーソルは常時表示を維持）。
- **音切れゼロ・時間同期 60 fps ビジュアライザー（4 モード切替）**:
  - 新設 `core/audio_tap.py`（`AudioSyncTap`）により、**オーディオ再生スレッド上から FFT 演算を完全撤去**（固定 1 MB リングバッファへの極軽量コピーのみ）。UI 側（60 fps）が PipeWire / CoreAudio / ALSA の出力バッファ遅延を差し引いた「今まさにスピーカーから鳴っている瞬間」の窓を解析し、過剰 AGC と人工サイン波ジッターを廃止して音楽の抑揚・アタックへ正確に追従。
  - 右下の `∿` ピル（または `V` キー）から **4 モード切替（設定永続化）** に対応：**`Silk Horizon`**（既定：3 層の絹ベール＋発光ヘアライン）／**`Studio Meter`**（RME 風 L/R RMS＋ピークホールド dBFS メーター）／**`Minimal Spectrum`**（48 本の洗練低背バー）／**`Pure Minimal (OFF)`**（完全非表示・タイマー停止、`Pure Silence` 時は自動移行）。
- **グローバル・キーボードショートカット ＆ Settings「Shortcuts」タブ**:
  - 新設 `core/shortcuts.py` および `Settings ▸ Shortcuts`（全 6 タブ構成・日英切替対応・全タブスクロールバー 0・サイズ不変維持）を追加。全 16 アクション（再生/一時停止/停止/前・次曲/±5 秒シーク/音量/ミュート/画面切替/Queue/フルスクリーン/ビジュアライザー/設定）のキー確認・クリック再設定・重複自動解消・初期値復元に対応（検索欄やテキスト入力中・キー記録中は安全にブロック）。
- **Desktop 対数（聴感）音量カーブ ＆ Linux（KDE Plasma）MPRIS2 連携**:
  - `qt_output.py` に `perceptual_volume()`（`lin ** 2.4`、`100% = 1.0` 無劣化維持）を導入し、Desktop モード小〜中音量域の調整精度を大幅に改善。
  - 新設 `core/mpris.py` で Linux D-Bus セッションバスへ `org.mpris.MediaPlayer2.pure_player` を公開（メディアキー・KDE タスクバー／ロック画面連携、macOS・非 D-Bus 環境では無音 no-op）。
- **テスト・実機検証**: 新規テスト `tests/test_v168_cover_view_and_ux.py`（6 件）を追加し、全 **717 passed**、`ruff check` 警告 0 件、Linux 実機にてシームレス COVER VIEW・設定メニュー・各機能の良好な動作を確認完了。

### v1.6.7（2026-12-22）— Settings UI 改善（日英サイズ完全固定・SysOptimizer 統合・RAM キャッシュ 1 行完全整列）＆ 再生安定化（設定ボタン音切れ根治・MP3/非 WAV 即時再生）
- **フェーズ 1：Settings ダイアログの視認性・レイアウト改善**:
  - **日英切替時のウィンドウサイズ完全固定**: 初期化時に日本語／英語の全 5 タブ必要幅・高さおよび共通左列幅・ヒント高さを一括計測して固定サイズ化（`setFixedSize()`）。Language 切替時に縦幅・横幅が 1px も変動せず、全 5 タブでスクロールバー不要の表示を実現。
  - **SysOptimizer ステータス統合 ＆ 左揃えバッジ**: 上段「現在の最適化ステータス」へ macOS バックグラウンド高負荷プロセス行を統合してステータスを一元化し、下段の重複ベタ文字 4 行を廃止。ステータスバッジ内テキストを左寄せに揃え、スリープ抑止表記を `(IOKit / caffeinate)` に統一。
  - **Audio Output RAM キャッシュ行の 1 行化 ＆ 完全水平整列**: 左列見出し（`現在のRAMキャッシュ:`）＋中央 `PlainText` 値ラベル＋右端クリアボタン（コンボボックスと同高）をフラットな 3 列 `QGridLayout`＋`WA_LayoutUsesWidgetRect` で配置し、再生中・`mlock` 固定・大桁数時でも Linux / macOS ともに 1 行かつ 0px 誤差で水平整列。
  - **DSD 説明文の汎用化**: 特定機種名の記載を廃し、`（24/32-bit・DSD64〜256対応DAC等）`（英語も同等）へ統一。
- **フェーズ 2：再生安定化 ＆ レスポンス改善**:
  - **再生中の設定ボタン押下による音切れ根治（Desktop / 両 OS）**: Settings 初回表示時の 3 重リフレッシュ・GUI スレッド上の同期 `ps` / `balooctl6` 実行・SQLite 全件読込ソート・不要 IPC / `dlopen` を排除し、`SELECT COUNT(*)` 化・バックグラウンド負荷調査の非同期化・C エンジン統計のノンブロッキングキャッシュ参照へ刷新。
  - **MP3 / FLAC 等非 WAV 音源の即時再生 ＆ キャンセル耐性強化**: Pure Direct の `before_play`（アルバム一括先読み）において、WAV は従来の高速プリロードを維持しつつ、デコードが必要な非 WAV 音源は選択した 1 曲目のみ先行展開（CoreAudio Hog Mode 取得前・`abort` 即時中断対応）して即座に再生開始するよう改善。あわせて `TrackRef.from_json()` の `duration` 復元修正、非 WAV バックグラウンド先読み時の展開 PCM サイズ見積もり精度向上、独立純 C エンジン起動 `READY` 待機タイムアウト保護（`selectors.DefaultSelector` 5 秒）を追加。
  - **起動時即時表示 ＆ 変更 0 件時リロード抑止**: 起動直後に既存 DB ライブラリを即座に描画し、バックグラウンド差分スキャンで変更 0 件時は不要なカバーキャッシュ破棄・ビュー再構築を抑止。
- **テスト・実機検証**: 新規回帰テスト `tests/test_v167_settings_and_playback.py`（10 件）を追加し、全 **711 passed**、`ruff check` 警告 0 件、Linux・Mac Studio・iMac Pro 実機確認にて全項目良好を確認完了。

### v1.6.6（2026-12-22）— 全楽曲リスト再生色統一 ＆ EQUALIZER スタジオ UI 全面刷新（RME 風 6 列縦ストリップ・精密ダイヤル・左右均等 Graphic EQ）
- **フェーズ 1：全画面の楽曲リストにおける再生中行の緑一色統一**:
  - ダブルクリック再生時など「再生中かつ選択状態」の行において、0 列目（`▶` / `#`）が緑・1 列目以降が選択色（アンバー）と混在していた現象を `RowBgDelegate` 描画レイヤーの優先制御により根本解消。
  - `TrackTable`（Albums / Recently Added / Favorite Albums / Artists / Playlists / Audio CD）、`QueueTable`（Play Queue ドロワー）、`StreamTable`（Internet Radio）のすべてで、Qt の選択状態（複数選択・右クリック・D&D・キーボード操作）と控えめな行ハイライト背景を維持したまま、全列の文字色を再生色（緑 `#34D399`）一色へ統一。
- **フェーズ 2：EQUALIZER UI のスタジオ機材品質への全面刷新**:
  - **Parametric EQ（RME 風 6 列縦チャンネルストリップ）**: 従来の 3×2 カード配置を廃止し、左から Band `01`〜`06` の 6 列 × 1 行・各列縦一列（`FREQ` → `GAIN` → `Q`）へ再構成。`100%` / `150%` / `200%` 全スケールで動的ノブサイズフィットと数値入力ボックス幅調整により重なり・文字切れゼロを実現。
  - **精密 270° メタリックダイヤル（`Knob`）の角度バグ修正 ＆ デザイン刷新**: `QPainter.drawArc` の開始角度符号ミス（`-225°` → 正しくは `+225°`）を修正し、左下（7 時半）〜右下（4 時半）の可動域（真下 6 時側開口）で溝・アンバー LED 弧・指針先端を 1° の誤差なく完全一致化（`FREQ` / `Q` は左下起点、`GAIN` は 12 時 `0.0 dB` 起点バイポーラ）。外周目盛ティック・アルミ削り出し風グラデーション＆面取り天面キャップ・先端ハイライト付き指針・ホバー／ドラッグ発光リムを実装。
  - **プロ用 EQ 操作性・視認性強化**: `Q` ダイヤルの対数スケール化（`0.5〜3.0` の操作性を大幅向上）、`Shift` ドラッグ 5 倍精密微調整、Band `OFF` 時の番号バッジ＆ダイヤルディム表示、`High-pass` / `Low-pass` 選択時の未使用 `GAIN` 自動無効化、ノブ操作／ホバーと上部応答グラフの番号ハンドル＆単体カーブのハイライト連動、および上部 `Reset` ボタン表記整理（`Flat | Flat` 重複解消）を実装。
  - **Graphic EQ（10-band / 15-band 共通刷新）**: 専用配置コンテナ `GraphicFaderRack` により 10-band 時の左寄せと左端の空きを解消し、10-band・15-band ともに左右対称・全幅均等整列（10-band は上部波形目盛とも高精度に整合）。スタジオコンソール風リセス溝・中央スリット入り立体メタリックキャップ・1.2 倍拡大の高視認性 dB 目盛（`+15 / +6 / 0 / -6 / -15`）・`-0.0` / `+0.0` 表記ブレ修正（`0.0` 正規化・非ゼロ時アンバー強調・値ダブルクリックリセット）を実装。
- **テスト・実機検証**: 新規回帰テスト `tests/test_v166_list_and_eq_ui.py`（5 件）を追加し、全 **701 passed**、`ruff check` 警告 0 件、実機確認にて全項目の仕上がりを確認完了。

### v1.6.5（2026-12-21）— ヘッダー信号パス正規表記刷新・フッター右下水平ライン完全整列・RAM キャッシュ総予算統合＆C エンジン LRU 1024 化
- **ヘッダー中央の信号パス表記を正規表記へ刷新＆視認性最適化**:
  - DAC 機種名をヘッダーから省略し（フッター右下セレクタ＋ツールチップへ集約）、`IN:` / `OUT:` / `DAC:` 大文字統一と正規単位表記を採用（例: `IN: WAV 16bit/44.1kHz  →  OUT: Direct (Hog/Int)  →  DAC: 32bit Int/44.1kHz  • RAM: 3,491MB` / Desktop 時: `DAC: 32bit Float/44.1kHz [DSP active]` / DoP 時: `DAC: DoP (DSD64)/176.4kHz` / 停止時: `DAC: —`）。
  - 緑矢印の左右スペースを拡大し、スラッシュ前後および `MB` 前スペースを詰めて 3 ブロックの視認性を大幅に向上。マウスオーバー時のツールチップには実 DAC 機種名・`hw:` ID・Desktop 時の OS 共有ミキサー注記を保持。
- **フッター右下（Desktop / DSP 時）の水平ライン完全整列・スピーカーアイコン 1.1 倍・DAC コンボ整理**:
  - macOS `QMacStyle` の `QHBoxLayout` 非対称レイアウトインセットによる +3px 下ズレを実機スクショ実測から特定し、`WA_LayoutUsesWidgetRect` ＋ `_layout_vol_page()` の `y=0` 直接配置および `_SeekSlider` 中心線描画統一により、再生ボタン・シークバー・DAC セレクタ・スピーカー・`100%`・ボリュームバーを 0px 誤差の完全一直線へ整列。
  - スピーカーアイコン（`btnVolMute`）に `setIconSize()` を明示適用し、従来の実表示 `16px` の 1.1 倍（100% 時 `18×18px`・150%/200% スケール追従）へ拡大（ボタン枠・ヘッダー `OPT` 揃え基準は不変）。
  - フッター右下の CoreAudio DAC コンボからシリアル番号括弧 `(53081363)` と長い UID を除去して `ADI-2/4 Pro SE` のように末尾切れゼロでクリーンに表示（同機種 2 台接続時はシリアル自動保持、UID はツールチップで参照可能）。
- **RAM キャッシュ総予算管理バグ修正・独立純 C エンジン LRU 修正＆上限 1024 化・`Clear RAM Cache` ボタン**:
  - Python 側（`_image_cache` + `_raw_cache`）と独立純 C エンジン（`pure-audio-engine`）の 3 キャッシュが個別に上限を持っていたため合算が設定上限（例: 16,384 MB）を超過し得た不具合を解消し、常に **3 者合算 ≤ 設定上限** を強制する統合予算管理へ統一（`trim_cache_bytes()` による C 側動的縮退＆上限復元含む）。
  - `pure_audio_engine.c` のキャッシュエントリ上限を `256 → 1024` へ拡張し、エントリ上限到達時の追い出しが先頭固定（FIFO）になっていたバグを最古アクセス順（LRU）へ修正。
  - `Settings ▸ Audio Output` に **`RAMキャッシュをクリア` / `Clear RAM Cache`** ボタンを追加（日英切替対応・押下即座に全キャッシュを 0 MB へ解放）。
- **テスト・実機検証**: 新規回帰テスト `tests/test_v165_ui_signalpath_ram_budget.py`（10 件・C11 実プロセス 1024 エントリ＆LRU 検証含む）を追加し、全 **696 passed**、`ruff check` 警告 0 件、Mac Studio 実機にて全項目の仕上がりを確認完了。

### v1.6.4（2026-12-21）— 楽曲一覧の横スクロールバー最適化・ドラッグ縦オートスクロール・Playlist ＆ Play Queue ライブ連動
- **全楽曲一覧画面（Artists / Albums / Audio CD / Playlist）の列幅・横スクロールバー最適化**:
  - `TrackTable` の `setStretchLastSection(False)` 化により、広幅ウィンドウで最終列（`FileType` / `Cache`）が自動肥大化・誤保存されて不要な横スクロールバーが出続ける問題を根本解消。
  - 手動調整前はウィンドウ幅変更・スプリッター操作・縦スクロールバー出現によるビューポート幅変化に自動追従して `Title / Artist / AlbumTitle` が均等に伸縮し、手動で列幅を広げて枠を超えた場合のみ横スクロールバーが現れる仕様へ刷新（スクロールも滑らかな `ScrollPerPixel` 化）。
  - `Albums`（`track_col_widths_albums`）・`Artists`（`track_col_widths`）・`Playlist`（`track_col_widths_pl`）・`Audio CD`（`track_col_widths_cd`）の列幅を画面別に分離保存し、ヘッダー右クリックに `Reset Column Widths`（自動追従復帰）を追加。
  - Playlist 初回切替時の 1 列ズレ誤保存バグを修正し、既存 `settings.json` の暴走最終列幅・1 列ズレデータも起動時に自動補正。
- **Playlist ＆ Play Queue のドラッグ移動時 縦オートスクロール（上下両方向＋枠外維持）**:
  - 共通 `_DragAutoScroller` を導入し、ビューポート上端／下端ホットゾーンおよび上枠外・下枠外へカーソルが出た状態でも、上限速度キャップ付きの緩やかなピクセルスクロールと 3px アンバー挿入ライン追従を維持（横方向への離脱やドロップ／キャンセルで即停止）。
- **Playlist UX 改善 ＆ 再生中 Play Queue リアルタイム連動**:
  - Playlist の並べ替え・削除時に **縦スクロール位置・移動後の選択行・再生中ハイライト** を維持・再同期するよう改善。
  - 再生中の Playlist で曲順入れ替え・ドロップ追加・削除を行った際、**ライブ Play Queue（Play Queue ドロワー・EQUALIZER CURRENT QUEUE・次曲再生順）へ音切れゼロでリアルタイム連動**（macOS Pure Direct 時は先読み済み旧・次曲を `direct_clear_next()` で破棄し自動再ステージング）。
  - Playlist ヘッダーに合計再生時間（例: `11 tracks / 52:07 total time`）を表示し、フォントサイズを 1.3 倍へ拡大、不要なヒント文言を削除、プレイリスト名との下辺揃え・スペース調整を実施。
- **テスト・実機検証**: 新規回帰テスト `tests/test_v164_tracktable_scroll_playlist.py`（5 件）を追加し、全 **686 passed**、`ruff check` 警告 0 件、Mac Studio / iMac Pro 実機にて全項目の動作を確認完了。

### v1.6.3（2026-12-20）— Audio CD Direct RAM-to-DAC 化・Pure Direct/Silence RAM キャッシュ修正・CD UI ＆ カードボタン視認性刷新
- **Audio CD キャッシュ済みトラックの macOS Pure Direct 向け Direct RAM-to-DAC 化**:
  - RAM キャッシュ済みの Audio CD トラック（2 曲目以降・先読み済み 1 曲目・リピート再生等）を全 65,536 通り int16 でビット完全一致する純整数 `S16LE` として独立純 C エンジン（`pure-audio-engine`）／`mlock()` 固定スロットへ直送し、IOProc 直接読み出し・Pure / Ultra Silence に対応（C ソース再ビルド不要）。
  - 次曲がキャッシュ済み（再生途中の先読み完了を含む）であればセカンダリスロットへ事前装填し、C IOProc 内で **0 サンプル完全ギャップレス遷移** を実現。
  - 未キャッシュ曲（リングバッファ）⇄ キャッシュ済み曲（Direct RAM）間の双方向遷移に `drain()` 曲末保護および `_prepare_ring_output()`（`direct_stop()`＋`start_io()`）を導入し、同一 CoreAudio ストリーム（Hog Mode）を再利用したまま安全に切替。
- **Audio CD RAM Cache の Pure Direct / Pure Silence 互換修正 ＆ 転送最適化**:
  - `Player._preload_kick()` で Audio CD（`cd:`）を含むキューでは `Pure Direct` ＋ `preload_policy="before_play"` / `"track_only"` 再生中でも 2 曲目以降の順次 RAM 先読みを停止しないよう修正（ローカル音源のみのキューでは従来のディスク I/O 抑止を維持）。
  - CD リーダー開始・再利用・完了・失敗およびリモート先読み開始／終了時に `cacheChanged` シグナルを発行し、`MainWindow._refresh_ram_only()` で Audio CD ページ表示中に `cdPage.update_cache()` をイベント駆動同期（`Pure Silence` ON で定期タイマー停止中もリアルタイム更新）。
  - リモート CD の中断対応ダウンロード（`_get_wav_abortable()`）を `read1(64 KB)` へ最適化し、LAN 転送効率と即時中断応答性を両立。
- **Audio CD UI・先読み進捗表示・カード内ボタン視認性改善**:
  - ローカル CD（iMac Pro 等）およびリモート CD 双方で、バックグラウンド先読み中のトラックを琥珀色 `… RAM` ＋ ヘッダー `(preloading…)` として表示し、完了後に緑 `● RAM` へ遷移するよう統一。
  - ジャケット右横のアーティスト名・フォーマット・RAM preload のフォントサイズを全 UI Scale で **1.2 倍** に拡大、フォーマットに合計再生時間（例: `CDDA • 16bit/44.1kHz Stereo  (13 tracks / 50:01 total time)`）を追加し、RAM preload をスケール連動の **1 行空き** 下へ配置（200% 表示でのカード高さ保護含む）。
  - カード内ボタン全体（`QFrame[cls="card"] QPushButton:!checked`）の背景・枠線明度を一段引き上げ、`▶ Play All` ボタン（`#2D3340` 地 / `#4E586B` 枠 / `#F3F5F9` 太字 / ホバー時琥珀枠 `#D4A359`）の視認性を大幅に改善（無ディスク時は無効表示）。
  - リモート CD サーバー選択時のみ表示される `Remove` ボタンを追加し、登録済みリモートサーバーの UI 削除に対応。
- **テスト・実機検証**: 新規回帰テスト `tests/test_cd_ram_cache_ui.py`（6 件）・`tests/test_cd_direct_ram.py`（5 件）を追加し、全 **681 passed**、`ruff check` 警告 0 件、Mac Studio ＋ iMac Pro 実機にて動作およびローカル WAV 同等の音質向上を確認完了。

### v1.6.2（2026-12-20）— 楽曲リスト操作性刷新・同一フォルダ異形式分離・UI Scale 完全追従・Ultra Silence 全形式対応
- **楽曲リスト（TrackTable / PLAY QUEUE / EQUALIZER CURRENT QUEUE）の統一刷新**:
  - `#` 列（および EQUALIZER `CURRENT QUEUE` 左端）を「左：ベクターマーク固定スロット／右：曲順番号固定スロット」に分離し、通常・ホバー・再生中・一時停止中のいずれでも曲順の数字が右にずれないよう固定。
  - **再生中＝緑 `▶`・一時停止中＝緑 `❚❚`・非アクティブ行ホバー＝明るめの灰色 `▶`** に全画面で統一し、最下部再生／一時停止ボタンとも完全連動。`#` 列セル全体のシングルクリックで、別曲なら即再生開始、再生中／一時停止中の曲なら一時停止／再開トグルに対応（一時停止中から別曲をクリックした際に `backend.resume()` されず切り替えが遅れる問題も同時修正）。
  - 全楽曲リストおよび `PLAY QUEUE` の 1 曲あたり行高を **1.2 倍**＋縦センタリングに拡大（EQUALIZER は現状維持）し、`PLAY QUEUE` の文字サイズも `+2px` 拡大して視認性を向上。
  - プレイリスト画面でライブラリ外トラック（`track_id=0`）や同一曲の重複登録がある場合でも、再生中行を正確に 1 行だけ特定してマーク。
- **アルバム管理・タグ読込・フォーマット表記の改善**:
  - **同一フォルダ内の異ファイルタイプ自動分離**: 同一フォルダに WAV と MP3 等が共存する場合にファイルタイプごとに別アルバムへ分離登録し、同一曲の連続再生を解消。`album_favorites` キーも形式別に独立（既存単一形式フォルダのお気に入りは完全互換・既存 DB は次回スキャン時に自動再分類）。
  - **非 CUE フォルダの `TRCK` / `TPOS` 優先読込**: `TRCK` タグ → ファイル名先頭番号 → 連番の順で曲順を決定し、複数枚組（`TPOS` / `discnumber` / M4A `trkn`・`disk` / WAV `ITRK`・`IPRT` / `1-01` 形式）のディスク順ソートにも対応。
  - **ロッシー音源表記の修正**: MP3 / M4A 等の `0bit/44.1kHz` / `?` 表記を解消し、`MP3 320kbps/44.1kHz`（トラック表 Format 列は `44.1kHz`）として正しく表示。
  - **M3U8 プレイリスト外部ファイル解析バグ修正**: `library_db._local_fallback()` の存在しないプローブ関数名および誤タグキー参照を修正し、ライブラリ外 WAV / FLAC / MP3 のフォーマット・タグ・トラック番号を正確に読込。
  - **アルバムインライン展開ヘッダー拡張**: フォーマット文字列を **1.2 倍** に拡大し、右側にスペースを空けてトラック数と合計再生時間（例: `12 tracks / 42:33 total time`）を表示。
- **UI 改善 & UI Scale（100% / 150% / 200%）反映漏れの一括解消**:
  - `Cover size` → `Cover Size` 表記修正、左サイドバーメニューの文字サイズを **1.1 倍** に拡大。
  - `MainWindow.apply_scale()` から全 `TrackTable`・`ConsoleView`・`PlaylistPage`・`CDPage`・`RadioPage`（起動時遅延ロード保護付き）および `Sidebar` 3 階層目（`Favorite` 配下の `Albums` / `Internet Radio`）アイコンまで漏れなく追従するよう修正。
- **Ultra Silence モード案 B（MP3 / M4A Direct RAM 化 ＆ 全ループ更新抑止）**:
  - macOS Pure Direct 時に MP3 / M4A 等も 24-bit 整数 PCM へ事前デコードして Direct RAM-to-DAC（独立純 C エンジン含む）で再生できるようにし、さらに全ローカル再生ループ（`_play_decoded` / `_play_samples` / `_run_packed_stream_loop` / `_play_cdda`）で Pure Direct ＋ Ultra Silence 時の定期シークバー・経過時間更新を完全停止。
- **テスト**: 新規回帰テスト `tests/test_v162_fixes.py`（11 件）を追加し、全 **670 passed**、`ruff check` 警告 0 件、Mac Studio / iMac Pro 実機確認完了。

### v1.6.1（2026-12-18）— ライブラリ整合性・同名アルバム分離・Play Queue 操作性ブラッシュアップ
- **同名タイトルアルバム（16bit/44.1kHz vs 24bit/96kHz 等）のお気に入り完全分離**:
  - `album_favorites` キーを末尾 2 階層方式から「`cue_path` 優先の単一キー＋`music_root` 全階層相対パス」へ刷新し、上位フォルダ分けや同一フォルダ内複数 `.cue` の同名アルバムが連鎖してお気に入り登録される不具合を根治（既存 v1.6.0 DB からの自動マイグレーション・`search_albums()` / `album_by_id()` ハート表示補完を含む）。
- **PLAY QUEUE の再生終了時・停止時カラー復帰 ＆ 操作性強化**:
  - 曲の自然終了および STOP 時に `#`・`Title`・`Artist`・`Time` 全列の色と `#` 列（`▶` → 行番号）が即座に元の表示へ戻るよう修正（EQUALIZER 画面の `CURRENT QUEUE` 含む）。
  - 一時停止（Paused）時に `#` 列を **`❚❚`** 表示にして再生中との視認性を向上し、選択行の **`Delete` / `Backspace` キー削除** ショートカットを追加。
- **ライブラリ表示整合 ＆ プレイリスト保護**:
  - `Artists → ALL` での同名アルバム曲順混在（`1,1,2,2…`）を修正しアルバム単位で正確にグルーピング。
  - `Favorite → Albums` 画面でも再生中アルバムの緑再生マークが点灯するよう統一。
  - `albums()` / `artist_albums()` / `search_albums()` にフォーマット・パス基準のタイブレーカーを追加し、再スキャン後の同名アルバム並び順を安定化。
  - 複数アーティスト／複数アルバム混在フォルダ（非 CUE）で 1 曲目のアーティスト・アルバム名に誤集約されて他アーティスト曲が混入する問題を修正（全曲タグ照合で `Various Artists`＋フォルダ名へ正しく分類・macOS AppleDouble `._*` 隠しファイル除外・既存 DB 自動修復）。
  - **Music Folder 変更時のプレイリスト自動再リンク**: `clear_library()` でプレイリスト項目を削除せず保持し、再スキャン完了時に相対パス・イメージ CUE サンプル位置・フォーマット照合で新パス・新トラック ID へ自動再リンク。
- **ドキュメント刷新 & テスト**: `README.md` を Linux / macOS 機能切り分け＋v1.6.0 音質アーキテクチャ本文統合構成へ全面刷新。新規回帰テスト `tests/test_v161_fixes.py`（10 件）を追加。

### v1.6.0（2026-12-14）— Mac 究極高音質化（独立純 C 再生エンジン ＆ Ultra Silence）
- **独立純 C ネイティブ再生プロセス（`pure-audio-engine`）**: Python / Qt / Metal / SQLite から CoreAudio 再生を物理分離。Zero-Python WAV 直結パス、FLAC/DoP 用 POSIX 共有メモリゼロコピー転送、EOF 自動終了 IPC を実装。
- **Direct RAM-to-DAC・C コア極限最適化**: IOProc ホットパスから毎コールバック RMW 排除、C 1 パス直接パッキング（`ca_pack_pcm`）、遅延開始（`defer_start`）、再生前アルバム一括 RAM プリロード（`before_play`）、ネイティブ IOKit スリープ抑止統合。
- **Ultra Silence ＆ トリプル `0.0%` 静寂達成**: 再生中 GUI 再描画 0 回/秒、起動時ラジオ自動先読み廃止、他画面・Pure Silence 中のラジオロゴワーカー無損失一時停止により、Mac Studio M4 Max 実機にて **`Pure Player 0.0%`・`pure-audio-engine 0.0%`・`coreaudiod 0.0%`** を達成。
- **設定 UI & Internet Radio**: `256 frames` / 3 択プリロード / `Ultra Silence` / 独立 C エンジン設定・macOS 高負荷プロセス診断追加、`STREAMS` 表 6 列幅拡大＆永続化。全 **649 passed**。

### v1.5.2 — UI レイアウト洗練 ＆ Internet Radio 全面強化
- FLAC ロスレス / 256k+ 局の検索ヒット率大幅強化、TuneIn OPML フォールバック、Web App Manifest 高解像度ロゴ抽出、OS ロケール連動 `Local` タブ、カード余白・Artists ヘッダー・COVER VIEW 光学左端揃え・EQUALIZER センターライン固定を実装。全 **639 passed**。

### v1.5.1a — 操作精度・レイアウト整合・視認性ブラッシュアップ
- Playlist 下部フッター再生対応、Playlist D&D ターゲット 1 行限定ハイライト、Settings ▸ Library 3 グループ縦ライン統一、ゼブラストライプ明度調整、ジャケット上ハート＆再生ボタン当たり判定ズレ根治。全 **627 passed**。

### v1.5.1 — プレイリストインポート/削除・UI 視認性刷新・macOS Desktop 音割れ根治
- `.m3u8` / `.m3u` インポート（クロス OS パス解決・イメージ CUE 対応）、Playlist 削除ショートカット、macOS Desktop Qt6 ネイティブ C++ プッシュモード移行＆DAC 維持、Settings ▸ Language タブ新設、4 並列ジャケット読込＆320px サムネイルキャッシュ導入。全 **621 passed**。

### v1.5.0 — 極限ピュア・オーディオ化（Direct RAM-to-DAC・Pure Silence・DoP v1.1）
- 純整数 Direct RAM-to-DAC（16 KiB アライン＋`mlock()` 最大 16 GB）、0 サンプルギャップレス、Pure Silence モード、128B キャッシュライン分離、768 kHz PCM、M2TECH hiFace Evo Two (`S24_4H`/`S24_4L`)・外部クロック安定化プリロール、DoP v1.1 ネイティブ DSD（DSD64〜256）を実装。全 **603 passed**。

### v1.4.0 — macOS System Capture 完全対応
- `ffmpeg -f avfoundation` ＋ BlackHole 2ch 等による macOS System Capture（64-bit EQ・レベルメーター・ループバック自動防止・導入/ルーティングガイド）を実装。全 **576 passed**。

### v1.3.0 — macOS Audio CD 直接再生 ＆ ネットワーク共有・高速途中シーク
- macOS `drutil` ＋ `cddafs`（AIFF / AIFC `sowt`）真のチャンク逐次読取、HTTP CD 共有、セクタ境界アライン途中高速シーク＆自動先頭補完、アプリアイコン刷新＆`.app` ビルダー実装。全 **569 passed**。

### v1.2.0 — macOS CoreAudio Pure Direct ＆ SysOptimizer 対応
- CoreAudio C ブリッジ（Hog / Integer / 自動 SR 追従、RME Bit Test 16/24/32-bit 全通過）および macOS SysOptimizer（`mlock` / `IOProc` / `caffeinate`）を実装。全 **514 passed**。

### v1.1.0 — ライブラリ機能拡充・パフォーマンス・安定化
- ジャケット一括取得、お気に入りハート、自然ソート、非同期ジャケット読込、Internet Radio ロゴ脱 `QtNetwork` 化＋Regions 5 か国追加、終了時堅牢化を実施。

---
