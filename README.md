<div align="center">

<img src="assets/pure_player.png" alt="Pure Player" width="112" />

# Pure Player

**ビットパーフェクト再生・独立純 C エンジン・64-bit DSP・ライブラリ統合オーディオプレーヤー**  
*Audiophile bit-perfect library player for macOS & Linux — featuring an isolated pure-C CoreAudio engine, Direct RAM-to-DAC integer playback, Ultra Silence mode, 64-bit float EQ, CUE gapless, Audio CD, lossless Internet Radio, and System Capture.*

[![version](https://img.shields.io/badge/version-1.8.2-D4A359)](https://github.com/rareln/pure_player/releases)
[![platform](https://img.shields.io/badge/platform-macOS%20(Apple%20Silicon%20%7C%20Intel)%20%7C%20Linux-1E2430)](#プラットフォーム別機能一覧)
[![python](https://img.shields.io/badge/python-3.12%2B-3776AB)](https://www.python.org/)
[![license](https://img.shields.io/badge/license-All%20Rights%20Reserved-8B5E3C)](LICENSE)

<img width="3071" height="1771" alt="screenshot" src="https://github.com/user-attachments/assets/29453cb2-2374-497d-bf88-f3468d93f727" />

</div>

---

> **English Summary.** **Pure Player** is an audiophile-grade desktop audio player for **macOS (Apple Silicon & Intel)** and **Linux** that unifies local libraries (`WAV / FLAC / ALAC / AIFF / MP3 / DSD / .cue`), Audio CDs (local & LAN-shared), lossless Internet Radio, and external app audio into one transparent signal path.
>
> In **Pure Direct** mode on macOS, a standalone **Zero-Copy Pre-Packed Pure-C engine (`pure-audio-engine`)** completely isolates CoreAudio HAL output from Python, Qt, Metal, and SQLite: WAV files bypass the OS file cache (`F_NOCACHE`), pre-pack in 1 pass directly into `mlock()`-pinned 16 KiB-aligned RAM pools (up to **16 GB**), and stream through a **64-track lock-free SPSC ring** with **0 copies / 0 conversions / 0 IPCs mid-album**, **0-sample gapless**, **64–4096 frame HAL buffer**, **DoP v1.1 (DSD64–DSD256)**, and **Ultra Silence** achieving **0.0% CPU across Pure Player, `pure-audio-engine`, and `coreaudiod`**. On Linux, Pure Direct drives ALSA `hw:` exclusively in native integer format. In **Desktop / DSP** mode on both platforms, a 64-bit floating-point biquad equalizer runs alongside other apps.

---

## 開発のこだわり

- **音質へのこだわり**：操作性を損なわない範囲で、**音源ファイルを直接耳に当てて聴いている状態**を目指して開発しました。
- **オーディオファイルの使い勝手のこだわり**：Audio CD のリモート再生、Album ジャケットの一括取り込み（特に CUE ファイルユーザー向け）、ドラッグ＆ドロップ再生（ワンクリック・ライブラリ登録）など、**痒いところに手が届く機能**を搭載しています。

---

## 目次

- [主な特長](#主な特長)
- [クイックスタート（macOS）](#クイックスタートmacos)
- [クイックスタート（Linux）](#クイックスタートlinux)
- [ハイブリッド・アップデート（macOS）](#ハイブリッドアップデートmacos)
- [音質アーキテクチャと実機検証](#音質アーキテクチャと実機検証)
- [対応フォーマットと外部ツール（ffmpeg）](#対応フォーマットと外部ツールffmpeg)
- [プラットフォーム別機能一覧](#プラットフォーム別機能一覧)
- [トラブルシューティング](#トラブルシューティング)
- [ライセンス](#ライセンス)

---

## 主な特長

### 1. 妥協なきビットパーフェクト ＆ ゼロノイズ再生（Pure Direct）
- **独立純 C 再生プロセス（macOS `pure-audio-engine`）**：音声再生の中核を Python / Qt / Metal / SQLite から物理分離。`fcntl(F_NOCACHE, 1)` で OS ファイルキャッシュをバイパスし、`mlock()` 固定の 16 KiB アライン RAM プール（最大 16 GB）から DAC へ純整数直送します。
- **64 曲ゼロコピー連続キュー**：再生前にアルバム全曲を DAC 物理形式へプレパック＆固定。曲間でのメモリコピー・変換・IPC をゼロ化し、0 サンプル完全ギャップレスを実現します（単一イメージ `.cue` は 1 枚の連続 RAM バッファから 0 バイトスライス再生）。
- **Pure Silence / Ultra Silence モード**：Pure Direct 再生中の FFT・タイマー・GUI 再描画を停止し、Mac Studio M4 Max 実機にて **Pure Player `0.0%` / `pure-audio-engine` `0.0%` / `coreaudiod` `0.0%`** のトリプル静寂を達成。
- **Linux ALSA `hw:` 排他出力**：PipeWire を自動 suspend して `libasound` 経由で `hw:` デバイスへ直接ビットパーフェクト出力し、停止時にシームレス復帰します。
- **透明な信号パス表示**：ヘッダー中央に `IN ➔ OUT ➔ DAC` の実フォーマットと RAM キャッシュ使用量を常時表示します。

```text
# macOS (Pure Direct / Isolated Pure-C Engine)
IN: WAV 24bit/96kHz Stereo    ➔  OUT: CoreAudio Direct (Hog/Int)  ➔  DAC: ADI-2/4 Pro SE 24/96k   RAM: 1.24 GB

# Linux (Pure Direct)
IN: WAV 16bit/44.1kHz Stereo  ➔  OUT: ALSA  ➔  DAC: RME Babyface s32/44.1kHz [Bit-Perfect]       RAM: 412 MB
```

### 2. 64-bit 浮動小数点イコライザー ＆ System Capture
- **Parametric EQ（6 バンド）** と **Graphic EQ（10 / 15 バンド）** をワンクリック切替。全演算は `numpy` / `scipy` の `float64` biquad フィルタ（Preamp ±15 dB、EQ ON/BYPASS 即時比較、プリセット保存）。
- **System Capture**：ブラウザや VLC 等の外部アプリ音声を取り込み、64-bit EQ を通して DAC へ出力（macOS: BlackHole 2ch + `avfoundation`、Linux: `pure-player-daemon` 裏側常駐仮想シンク）。

### 3. ライブラリ・`.cue`・Audio CD・ロスレスラジオ・COVER VIEW を 1 つに統合
- **高速 SQLite(WAL) ライブラリ**：イメージ型・マルチファイル型 `.cue`（UTF-8 / CP932 自動判別・二重登録除外）、自然ソート、同名異フォーマット独立お気に入り、`.m3u8` / `.m3u` インポート・エクスポート、既存画像・埋め込み APIC を完全保護するジャケット一括取り込み、外部ファイル／フォルダのドラッグ＆ドロップ即再生＆ワンクリックライブラリ登録。
- **Audio CD（ローカル ＆ LAN リモート再生）**：1〜2 秒の即時再生開始・途中高速シーク・RAM キャッシュ後は純整数 Direct RAM-to-DAC 再生に対応。光学ドライブ付き Mac（例: iMac Pro）から別 Mac（Mac Studio）へ HTTP 経由でリモート再生も可能。
- **Internet Radio**：Radio Paradise FLAC 等の高音質プリセット内蔵、Radio Browser API 検索、ICY / Ogg-FLAC リアルタイム曲名表示。
- **COVER VIEW（Luxe Gallery）**：ジャケット由来のシームレス全画面アンビエント背景＋時間同期 60 fps ビジュアライザー（4 モード）＋フルスクリーン鑑賞モード。

---

## クイックスタート（macOS）

Apple Silicon（`arm64`）および Intel Mac（`x86_64`）の両方に対応した **単体アプリ（`Pure Player.app`）** を配布しています。Python 環境の構築は不要です。

### 方法 1：1 コマンドで簡単インストール（推奨）

お使いの Mac の CPU（Apple Silicon / Intel）を自動判別し、最新の GitHub Release からダウンロード・SHA-256 検証・`/Applications/Pure Player.app` への配置・初回起動設定までを自動で行います。

```bash
curl -fsSL https://raw.githubusercontent.com/rareln/pure_player/main/scripts/install-mac.sh | bash
```

### 方法 2：DMG / ZIP から手動インストール

1. [GitHub Releases](https://github.com/rareln/pure_player/releases/latest) からお使いの Mac に対応するファイルを取得します。
   - Apple Silicon（M1 / M2 / M3 / M4）: `Pure-Player-x.y.z-arm64.dmg`（または `.zip`）
   - Intel Mac（iMac Pro / Intel MacBook 等）: `Pure-Player-x.y.z-x64.dmg`（または `.zip`）
2. `Pure Player.app` を `/Applications` フォルダへドラッグ＆ドロップします。
3. 本アプリは Apple 公証（Notarization）を行っていないため、ブラウザ経由で手動ダウンロードした場合は初回起動前にターミナルで次を 1 回だけ実行してください：
   ```bash
   xattr -dr com.apple.quarantine "/Applications/Pure Player.app"
   ```

### 推奨ツール（任意）

```bash
# FLAC / ALAC / MP3 / Internet Radio / System Capture を利用する場合
brew install ffmpeg

# macOS で System Capture（ブラウザ・VLC 等の外部音声に 64-bit EQ 適用）を利用する場合
brew install blackhole-2ch
```

---

## クイックスタート（Linux）

Kubuntu / Ubuntu 系（PipeWire + ALSA 環境）で検証済みです。前提ツール：**Python 3.12+**、**[uv](https://docs.astral.sh/uv/)**、`ffmpeg`。

```bash
git clone https://github.com/rareln/pure_player.git
cd pure_player
uv sync

# GUI 起動
uv run pure-player

# System Capture 常駐デーモン（任意：GUI 終了中も仮想シンク「Pure Player」を維持）
uv run pure-player-daemon
```

- **Linux SysOptimizer（任意・初回のみ）**：`SCHED_FIFO`（`rtprio 90`）と `mlock`（`memlock unlimited`）を有効化するには以下を実行し、デスクトップへ再ログインしてください（アプリ内 `Settings ▸ SysOptimizer` からも実行可能）。
  ```bash
  pkexec bash scripts/setup_optimizer.sh
  ```
- **DAC 不要のデモ起動**：`uv run pure-player --demo`（合成ライブラリを一時生成して全画面を体験できます）。

---

## ハイブリッド・アップデート（macOS）

Pure Player は 2 通りのアップデート方式に対応しています。設定・ライブラリ DB・プレイリスト・お気に入りは `~/.config/pure_player/` に保存されるため、**アップデートでユーザーデータが失われることはありません**。

1. **アプリ内から数秒で 1 クリック更新（GitHub Releases）**
   - 起動時にバックグラウンドで最新版を自動チェックします。更新がある場合はヘッダー右上の **歯車アイコンがアンバー色に点滅** し、クリックすると **`Settings ▸ Update` タブが自動で開いてアンバー点滅** でお知らせします（※ `Pure Direct` 再生中・Pure Silence 時は点滅を停止して静的な点灯とし、CPU 起床 0 回/秒を維持）。
   - `1クリックで更新` を押すと、対応アーキテクチャの ZIP 取得 → SHA-256 検証 → 自動差し替え → 再起動まで数秒で完了します。
2. **ローカルリポジトリから 1 コマンドでビルド＆更新（開発・先行反映向け）**
   - ターミナルまたは `Settings ▸ Update` から 1 クリックで `git pull` → 必要時のみ依存・C エンジン再ビルド → 単体 `.app` 生成 → `/Applications/Pure Player.app` 上書き＆再起動まで全自動で行います。
   ```bash
   bash scripts/update-mac.sh
   ```

---

## 音質アーキテクチャと実機検証

### Mac Studio M4 Max 実機 CPU / GPU 負荷（RME ADI-2/4 Pro SE）

| 指標 | Pure Silence | Ultra Silence + `pure-audio-engine` |
|---|---|---|
| `Pure Player`（GUI / Python）CPU | `0.3%` | **`0.0%`** |
| `pure-audio-engine`（独立純 C）CPU | — | **`0.0%`** |
| `coreaudiod` CPU | 極小 | **`0.0%`** |
| GPU 使用率 | **`0.0%`** | **`0.0%`** |

### 実機検証済み環境
- **Mac Studio (M4 Max) → RME ADI-2/4 Pro SE**：RME Bit Test `16-bit/44.1kHz`・`24-bit/48kHz`・`32-bit/192kHz` 全通過（`Bit test passed!`）、768 kHz PCM、DSD64〜256 DoP v1.1、`64 frames` 固定安定再生（`Zero-Copy · Safety 13f · スリップ 0`）
- **Mac Studio (M4 Max) → M2TECH hiFace Evo Two + Evo Clock Two → AES/EBU → RME ADI-2/4 Pro SE**：`S24_4H`（`Direct (Hog/Int)`）にて `64 frames` 固定安定再生・外部クロック安定化（500 ms プリロール）
- **iMac Pro (Intel x86_64)**：ローカル再生・Audio CD ネットワーク共有サーバー（→ Mac Studio 再生）
- **Linux (Kubuntu 26.04.1 LTS) → RME Babyface**：ALSA `hw:` 排他 S32_LE ビットパーフェクト出力・PipeWire ライブ切替

---

## 対応フォーマットと外部ツール（ffmpeg）

Pure Player は軽量性およびライセンス整合性のため `ffmpeg` をアプリ本体へ同梱していません。macOS では Homebrew（`/opt/homebrew/bin`・`/usr/local/bin`）を自動検出します。

| ソース / 機能 | `ffmpeg` 未導入時 | `ffmpeg` 導入時 | 備考 |
|---|---|---|---|
| **WAV / `.cue`（イメージ型・マルチ型）** | **完全動作**（Pure Direct / Desktop / EQ） | **完全動作** | 自前 RIFF/WAV パーサ＆純整数パス |
| **Audio CD（ローカル / LAN 共有）** | **完全動作** | **完全動作** | macOS `drutil`+`cddafs` / Linux `cdparanoia` |
| **DSF / DFF（DSD DoP v1.1 / Pure Direct）** | **動作**（DoP 対応 DAC） | **完全動作**（PCM 変換含む） | DSD64 / DSD128 / DSD256 |
| **FLAC / ALAC / AIFF / MP3 / M4A / Ogg** | 非対応（導入案内を表示） | **完全動作** | Pure Direct 時は再生前に純整数 RAM 展開 |
| **Internet Radio / System Capture** | 非対応（導入案内を表示） | **完全動作** | FLAC / AAC / MP3 / Ogg / HLS・ICY 曲名対応 |

---

## プラットフォーム別機能一覧

| 機能カテゴリ | macOS 版（Apple Silicon / Intel） | Linux 版（Kubuntu / PipeWire / ALSA） |
|---|---|---|
| **Pure Direct 出力** | 独立純 C エンジン `pure-audio-engine` + CoreAudio HAL（Zero-Copy 64 曲リング / `F_NOCACHE` / Hog・Integer・`S24_4H`・`S24_4L` / 64〜4096f / 768 kHz / DoP v1.1 / Ultra Silence） | ALSA `hw:` 排他直叩き（`libasound`・S32_LE / DoP・PipeWire 自動 suspend/復帰） |
| **Desktop / DSP 出力** | Qt6 ネイティブ C++ プッシュ（ゼロ GIL）+ 64-bit EQ | Qt6 `QAudioSink` → PipeWire + 64-bit EQ |
| **System Capture** | `ffmpeg -f avfoundation` + BlackHole 2ch | `pure-player-daemon`（`systemd --user` 常駐仮想シンク） |
| **Audio CD** | `drutil` + `cddafs` 直接再生・RAM 化・HTTP 共有サーバー/クライアント | `cdparanoia` / `cyanrip` / `libcdio` 直接再生・RAM 化・HTTP 共有 |
| **SysOptimizer** | `mlock`・CoreAudio `IOProc`・IOKit スリープ抑止・App Nap 抑止・バックグラウンド診断 | `SCHED_FIFO`・`mlock`・KDE `balooctl6` 一時停止 |
| **OS 統合** | Now Playing & メディアキー連携（`MediaPlayer.framework`・0 起床/秒）・単体 `.app`・ハイブリッド自動更新 | KDE Plasma / freedesktop MPRIS2 D-Bus 連携・`.desktop` 統合 |
| **共通コア機能** | ライブラリ / CUE / お気に入り / プレイリスト / Play Queue / 64-bit EQ / Radio / COVER VIEW / Bold Text / カスタムショートカット / 日英設定 UI | **macOS 版と完全同一** |

---

## トラブルシューティング

<details>
<summary><strong>macOS で「開発元を確認できないため開けません」「壊れています」と表示される</strong></summary>

ブラウザから手動ダウンロードした `.dmg` / `.zip` には macOS の隔離属性が付与されます。ターミナルで次を実行してください（1 コマンド導入およびアプリ内自動更新では自動処理されます）：
```bash
xattr -dr com.apple.quarantine "/Applications/Pure Player.app"
```
</details>

<details>
<summary><strong>macOS で FLAC / MP3 / Internet Radio / System Capture が動かない</strong></summary>

Homebrew で `ffmpeg` を導入してください：
```bash
brew install ffmpeg
```
System Capture を使う場合は加えて `brew install blackhole-2ch` を導入し、macOS「システム設定 ▸ プライバシーとセキュリティ ▸ マイク」で Pure Player を許可してください。
</details>

<details>
<summary><strong>外部ワードクロック同期 DDC（M2TECH 等）で曲頭がわずかに欠ける</strong></summary>

`Settings ▸ Audio Output` の「レート切替安定化（クロック安定化プリロール）」を `200 ms` または `500 ms` に設定してください。
</details>

<details>
<summary><strong>Linux で <code>OPT ON*</code> の <code>*</code> が消えない</strong></summary>

`scripts/setup_optimizer.sh` による `limits.d` 設定はログイン時に反映されます。デスクトップからログアウト→再ログインしてください（確認：`ulimit -r` → `90`、`ulimit -l` → `unlimited`）。
</details>

---

## 開発・テスト

```bash
uv sync
QT_QPA_PLATFORM=offscreen uv run pytest -q
uv run ruff check .
```

詳細な変更履歴は [CHANGELOG.md](CHANGELOG.md) を参照してください。

---

## ライセンス

**Copyright (c) 2026 rareln — All Rights Reserved.**

本ソフトウェアは **個人による非商用目的でのダウンロード、インストール、および実行のみ** を許可しています。改変・再配布・商用利用は禁止されています。詳細は [LICENSE](LICENSE) をご確認ください。

本ソフトウェアには、各オープンソースライセンスのもとで提供されるサードパーティ製ライブラリ（PySide6 / Qt6、NumPy、SciPy、Requests 等）が含まれています。各ライブラリのライセンスおよび著作権表示は [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt) を参照してください。
