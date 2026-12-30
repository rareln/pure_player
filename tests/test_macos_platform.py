"""Mac Phase 1: プラットフォーム分岐ガードの検証。

monkeypatch で sys.platform を模擬し、以下を確認する：
- backends/base.py: darwin で /proc/asound や pactl を呼ばず安全値
- qt_output.py: 共有出力表記 linux=PipeWire / darwin=CoreAudio /
  その他=System Audio
- player._auto_cache_mb(): darwin では sysctl hw.memsize、失敗時は
  4096 へフォールバック（Linux の計算式は同一）
- styles.py: macOS フォントフォールバック追加＋Linux 優先順の保持
- MainWindow / SettingsDialog: darwin で System Capture ナビ・
  show_view("capture")・pkexec/baloo UI が安全にガード・非表示
- Phase 2B 追加: auto_scale_for(darwin)="100"（Linux 規則不変）、
  predict_path() のエンジン名 OS 準拠（darwin=CoreAudio /
  linux=PipeWire）、darwin で出力セレクター・Audio Output タブに
  ALSA/PipeWire 表記が残らない、darwin で SysOptimizer の
  baloo/rtprio 行・警告が非表示かつ mlock 有効時ヘッダーは
  アスタリスク無し「OPT ON」（Linux 側の完全表示は維持）
- Phase 2A-2 追加: モック CoreAudio デバイス一覧／モック
  CoreAudioOutput による detect_dac() の USB DAC 優先と既定出力
  フォールバック、pure モード predict_path() の "Direct (Hog/Int)"
  表記、pure 再生経路の CoreAudioOutput 選択と .dylib 未ビルド・
  オープン失敗時の共有出力への安全フォールバック、
  MainWindow / SettingsDialog の DAC 一覧反映と cfgBridgeNote の
  表示条件（Linux では非表示）、mode_texts() の正式表記化
- Phase 2C 追加: HeaderBar の同一ステータス連続更新で setText /
  再センタリングが走らないノープ化の検証、左サイドバー上部の
  上詰め配置と _topPad の安全上限（Audio CD / System Capture
  非表示・異常計測でも Q 行と LIBRARY の間に余白を作らない）
- Phase 2D-1/2D-3 追加: mode_texts() の短い日本語表記（DAC排他 /
  OS共有）、predict_path の "Direct (Hog/Int)" 化と末尾
  [Bit-Perfect] 省略、FormatInfo.in_text_compact() と IN チップ
  ツールチップの全文表記保持、サイドバー上部の固定構造
  （_fixed_top_pad / apply_nav_layout 冪等性、ビュー切替でも
  Q〜LIBRARY 余白が一定で LIBRARY 見出しが可視のまま）
- Phase 3B-1 追加: macOS でも Audio CD ナビは常時表示（リモート CD
  利用）、capture のみ非表示のまま上部余白不変／ローカル光学ドライブ
  無しで CDView が安全に初期化され darwin 向けリモート案内を出す／
  ask_text・RemoteCDClient スタブでの remote 追加→cd_remotes 保存→
  曲一覧反映／モック CoreAudioOutput + フェイク SleepGuard による
  cd:remote: 再生（Pure Direct・IN=CDDA 16/44.1k、stop/読取例外時
  の close()+sleep_guard.stop() 確実、Desktop モードは QtSink 経路）
- Phase 3B-2 追加: cd_drive の macOS 経路 — detect_drives の
  drutil status 新旧書式解析とツール不在時空リスト、quick_probe の
  メディア有り/無し/ツール不在判定、read_toc / parse_drutil_toc の
  パース（サンプル数・オフセット・mb_discid）と cyanrip パーサとの
  同一 Disc 整合、read_samples / CddaReader の合成 AIFF ビットパー
  フェクト読取（境界値 32767 / -32768→±1.0 BE→float64 検証、AIFC
  は非圧縮コーデック NONE / twos（BE）・sowt（LE, cddafs 実測形式）
  を受理し真の圧縮 ima4 / alaw / ulaw・異常入力は安全な CdError。
  sowt マウントの read_samples / CddaReader 経路も同一結果を検証
  （Phase 3B-4）、eject_device / close_tray
  の drutil tray 戻り値、Linux 側では drutil / diskutil /
  cdparanoia 以外の呼出しも従来経路のまま（drutil を呼ばない）
- Phase 3B-5 Step A 追加: macOS CddaReader の実チャンク逐次読取
  検証 — 大きめ read() を遅延させるモックファイルで低速ドライブを
  模擬し、全量読取完了を待たずに先頭チャンク（0.1s分）を 1 秒
  以内で取得、完走時に全サンプルが元 PCM と一致（AIFF BE /
  AIFC sowt LE 両形式）、読取途中の cancel() がファイルを閉じて
  残り読取を即時打ち切り全量完了より十分に速く終わる。
  CDManager の served RAM 統合（ram_cache 統合参照 / ram_store
  上限 FIFO / 盤交換で _forget_served クリア / track_data_bytes
  正確長算出 / 設定を反映する track_reader）と __init__ を bypass
  した fixture でも安全な防御動作。
Linux（実ホスト）側の既存挙動が変わらないことも併せて検証する。
全件 pytest は Antigravity 側の実行対象（本ファイルは軽量スコープ）。
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("qapp")

from PySide6 import QtMultimedia  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QComboBox,
    QLabel,
)

from pure_player.core import (  # noqa: E402
    capture,
    cd_drive,
)
from pure_player.core import player as player_mod  # noqa: E402
from pure_player.core.backends import base as base_mod  # noqa: E402
from pure_player.core.backends import qt_output as qo_mod  # noqa: E402
from pure_player.ui import styles as S  # noqa: E402
from pure_player.ui.main_window import MainWindow  # noqa: E402


def _expected_cache_mb(kb_total: int) -> int:
    """player._auto_cache_mb と同一の計算式（20%・512..8192 範囲）."""
    return max(512, min(8192, kb_total // 100 // 5))


# ---------- backends/base.py ----------------------------------------


def test_base_darwin_avoids_proc_and_pactl(monkeypatch):
    # conftest の isolate_environment スタブを外し、base.py 実体を
    # 直接検証する（この test はウィジェットを使わない）
    monkeypatch.undo()
    monkeypatch.setattr(sys, "platform", "darwin")

    def no_subprocess(*args, **kwargs):
        raise AssertionError("darwin で pactl を実行してはいけない")

    def no_open(*args, **kwargs):
        raise AssertionError("darwin で /proc を読んではいけない")

    monkeypatch.setattr(base_mod.subprocess, "run", no_subprocess)
    monkeypatch.setattr(base_mod, "open", no_open, raising=False)
    assert base_mod.is_linux() is False
    assert base_mod.detect_dac() == ("No USB DAC (onboard)", [])
    assert base_mod.pulse_sinks() == []
    assert base_mod._pactl_sinks() == ""
    assert base_mod.hw_for_pulse_sink("alsa_output.x") is None
    assert base_mod.sink_for_hw_id("hw:0,0") is None
    assert base_mod.suspend_sink_for_hw("hw:0,0", True) is False


def test_base_linux_paths_still_execute(monkeypatch):
    if sys.platform != "linux":
        pytest.skip("/proc/asound 実読込のため Linux ホストが必要")
    monkeypatch.undo()
    assert base_mod.is_linux() is True
    dac, devices = base_mod.detect_dac()
    assert isinstance(dac, str) and isinstance(devices, list)
    assert isinstance(base_mod._pactl_sinks(), str)
    assert isinstance(base_mod.pulse_sinks(), list)


# ---------- qt_output.py 共有出力表記 --------------------------------


@pytest.mark.parametrize(
    "platform,want",
    [("linux", "PipeWire"), ("darwin", "CoreAudio"),
     ("win32", "System Audio")],
)
def test_shared_output_name_per_platform(monkeypatch, platform, want):
    monkeypatch.setattr(sys, "platform", platform)
    assert qo_mod._shared_output_name() == want


# ---------- player._auto_cache_mb() ----------------------------------


def _probe_sysctl(monkeypatch, stdout_text, error=None):
    """player 経由の subprocess.run を記録だけして実行しない."""
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if error is not None:
            raise error
        return SimpleNamespace(stdout=stdout_text, returncode=0)

    monkeypatch.setattr(player_mod.subprocess, "run", fake_run)

    def no_open(*args, **kwargs):
        raise AssertionError("darwin で /proc/meminfo は不可")

    monkeypatch.setattr(player_mod, "open", no_open, raising=False)
    return calls


def test_auto_cache_darwin_uses_sysctl_64gb(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    nbytes = 64 * 1024**3
    calls = _probe_sysctl(monkeypatch, str(nbytes))
    got = player_mod._auto_cache_mb()
    assert calls == [["sysctl", "-n", "hw.memsize"]]
    assert got == _expected_cache_mb(nbytes // 1024)
    assert got == 8192  # 上限クランプ（Linux と同一の式）


def test_auto_cache_darwin_small_ram_proportional(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    nbytes = 2 * 1024**3
    _probe_sysctl(monkeypatch, str(nbytes))
    got = player_mod._auto_cache_mb()
    assert 512 <= got <= 8192
    assert got == _expected_cache_mb(nbytes // 1024)
    assert got == 4194  # クランプ前の比率計算が効いている証左


def test_auto_cache_darwin_failure_falls_back_4096(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _probe_sysctl(
        monkeypatch, "",
        error=FileNotFoundError(2, "sysctl not found"))
    assert player_mod._auto_cache_mb() == 4096
    _probe_sysctl(monkeypatch, "hw.memsize = ???\n")
    assert player_mod._auto_cache_mb() == 4096
    _probe_sysctl(monkeypatch, "")
    assert player_mod._auto_cache_mb() == 4096


def test_auto_cache_linux_proc_meminfo_unchanged():
    if sys.platform != "linux":
        pytest.skip("/proc/meminfo 実読込のため Linux ホストが必要")
    with open("/proc/meminfo") as fh:
        kb = 0
        for ln in fh:
            if ln.startswith("MemTotal:"):
                kb = int(ln.split()[1])
                break
    assert kb > 0
    assert player_mod._auto_cache_mb() == _expected_cache_mb(kb)


# ---------- styles.py フォントフォールバック --------------------------


def test_macos_font_fallback_appended_linux_order_kept():
    # Linux 優先順（Noto/Inter → Segoe UI）はそのまま、macOS 実体
    # （Hiragino/SF Pro）はその後ろのフォールバックのみ
    assert S.UI_FONT.startswith('"Noto Sans CJK JP", "Inter"')
    assert S.UI_FONT.index('"Segoe UI"') < S.UI_FONT.index(
        '"Hiragino Sans"') < S.UI_FONT.index('"SF Pro Text"')
    assert S.UI_FONT.rstrip().endswith("sans-serif")
    # 等幅も JetBrains Mono 優先を維持し SF Mono/Menlo は末尾側
    assert S.MONO_FONT.startswith('"JetBrains Mono"')
    assert S.MONO_FONT.index('"JetBrains Mono"') < S.MONO_FONT.index(
        '"Noto Sans Mono CJK JP"') < S.MONO_FONT.index('"SF Mono"')
    assert S.MONO_FONT.index('"SF Mono"') < S.MONO_FONT.index(
        '"Menlo"')
    assert S.MONO_FONT.rstrip().endswith("monospace")


def test_auto_scale_for_darwin_rule_kept():
    # Phase 2B user rule: macOS Auto = 100% REGARDLESS of the
    # measured panel (HiDPI double-scaling prevention).  The
    # Linux rule (always 100% today) stays byte-identical.
    assert S.auto_scale_for(55.0, "darwin") == "100"
    assert S.auto_scale_for(27.0, "darwin") == "100"
    assert S.auto_scale_for(55.0, "linux") == "100"


# ---------- MainWindow / SettingsDialog の UI ガード -----------------


def _make_win(demo_settings, demo_db, qtbot, monkeypatch):
    # test_settings_dialog / test_e2e_ui と同じ実測ガード
    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)
    w = MainWindow(demo_settings, demo_db,
                   demo_settings.get("music_root"))
    qtbot.addWidget(w)
    w.show()
    qtbot.waitUntil(lambda: not getattr(w, "_scanning", False),
                    timeout=20000)
    return w


def test_darwin_window_hides_capture_and_stays_quiet(
        demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    pactl_calls: list = []

    def rec(args, timeout=5.0):
        pactl_calls.append(list(args))
        return ""

    monkeypatch.setattr(capture, "_run", rec)
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)

    # ① Phase 4A: System Capture ナビは表示解禁（macOS でも常時表示）
    assert w.sidebar._nav_widgets["capture"].isHidden() is False
    assert w.capturePage._mac_mode is True

    # ② show_view("capture") は capturePage へ遷移（スタック index 4）
    w.show_view("capture")
    assert w._view == "capture"
    assert w.stack.currentIndex() == 4
    assert w.stack.currentWidget() is w.capturePage

    # ③ Linux 専用ハンドラは no-op（pactl / pw-metadata / systemctl を
    #    1 回も起こさない）— macOS では ffmpeg avfoundation 経路のみ
    w.settings.set("priority_dac", "hw:0,0")
    w._ensure_output_route()
    w._sync_capture_engine()
    w._repin_player_output()
    w._refresh_capture_status()
    w._start_capture_poll()
    # 起動時の singleShot(1200) 経路（_sync/_ensure）も素通し
    qtbot.wait(1400)
    linux_calls = [a for a in pactl_calls
                   if a and a[0] in ("pactl", "pw-metadata", "systemctl")]
    assert linux_calls == []
    assert w.cap_engine.active is False
    assert w.player.qt_device_desc == ""

    # ④ Settings ▸ SysOptimizer: pkexec 導入ボタン・baloo は非表示、
    #    その他の最適化スイッチは従来通り表示
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    assert d.btnSetup.isHidden() is True
    assert d.lblSetupNote.isHidden() is True
    assert d.chkBaloo.isHidden() is True
    assert d.chkOpt.isHidden() is False
    # Phase 2D-3: SCHED_FIFO (rtprio) は Linux 専用 — macOS では
    # スイッチ自体も非表示。代わりにスリープ抑止スイッチが表示され、
    # その他の最適化スイッチ（mlock）は従来通り表示
    assert d.chkRt.isHidden() is True
    assert d.chkCaf.isHidden() is False
    assert d.chkMlock.isHidden() is False


def test_linux_window_keeps_capture_and_opt_ui(
        demo_settings, demo_db, qtbot, monkeypatch):
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    assert w.sidebar._nav_widgets["capture"].isHidden() is False
    w.show_view("capture")
    assert w._view == "capture"
    assert w.stack.currentIndex() == 4
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    assert d.btnSetup.isHidden() is False
    assert d.lblSetupNote.isHidden() is False
    assert d.chkBaloo.isHidden() is False
    # Phase 2B / v1.6.7: Linux 側は rtprio / baloo のバッジ行を表示し、
    # macOS 専用のバックグラウンド負荷バッジ行は非表示（重複下部行は廃止）
    d.tabs.setCurrentIndex(d.TAB_SYSOPT)
    d.refresh_from_state()
    brt = w.findChild(QLabel, "cfgBadgeRt")
    bbl = w.findChild(QLabel, "cfgBadgeBaloo")
    bbg = w.findChild(QLabel, "cfgBadgeMacBg")
    assert brt is not None and bbl is not None and bbg is not None
    assert brt.isHidden() is False
    assert bbl.isHidden() is False
    assert bbg.isHidden() is True
    assert w.findChild(QLabel, "cfgOptStatus") is None
    d.close()


# ---------- Phase 2D-3: SleepGuard (caffeinate) ----------------------
#
# 再生中のスリープ・省電力抑止。darwin 模擬でのみ `caffeinate
# -d -i -w <pid>` を起動し、Linux では一切起動しない。二重起動
# 防止と停止時の回収（terminate + wait、詰まれば kill）を検証する。

class _FakeProc:
    """subprocess.Popen のスタンドイン: 実プロセスを作らず、
    送られた信号だけを記録する。"""

    def __init__(self, argv, **_kw):
        self.argv = list(argv)
        self.alive = True
        self.signals = []

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.signals.append("terminate")
        self.alive = False

    def kill(self):
        self.signals.append("kill")
        self.alive = False

    def wait(self, timeout=None):
        return 0


def _fake_popen_sink(spawned):
    def fake_popen(argv, **kw):
        p = _FakeProc(argv, **kw)
        spawned.append(p)
        return p
    return fake_popen


def test_sleep_guard_start_args_no_double_spawn_and_reap(
        monkeypatch):
    """正確な argv（-d -i -w <自pid>）、idempotent start、
    stop = terminate + wait でゾンビを残さない。"""
    import os as _os

    import pure_player.core.optimizer as O
    spawned = []
    monkeypatch.setattr(O.subprocess, "Popen",
                        _fake_popen_sink(spawned))
    monkeypatch.setattr(sys, "platform", "darwin")
    g = O.SleepGuard()
    assert g.active is False
    assert g.start() is True
    assert len(spawned) == 1
    assert spawned[0].argv == ["caffeinate", "-d", "-i", "-w",
                               str(_os.getpid())]
    assert g.active is True
    assert g.start() is True           # 二重起動しない
    assert len(spawned) == 1
    g.stop()
    assert spawned[0].signals == ["terminate"]
    assert g.active is False
    g.stop()                           # 冪等
    assert spawned[0].signals == ["terminate"]
    assert len(spawned) == 1


def test_sleep_guard_never_spawned_on_linux(monkeypatch):
    import pure_player.core.optimizer as O

    def boom(*_a, **_k):
        raise AssertionError("Linux で caffeinate を起動しないこと")
    monkeypatch.setattr(O.subprocess, "Popen", boom)
    monkeypatch.setattr(sys, "platform", "linux")
    g = O.SleepGuard()
    assert g.start() is False
    assert g.active is False


def test_sleep_guard_dead_child_is_replaced(monkeypatch):
    """子が何らかで死んだら active=False、start() で再生成する
    （死亡済みプロセスは再利用しない）。"""
    import pure_player.core.optimizer as O
    spawned = []
    monkeypatch.setattr(O.subprocess, "Popen",
                        _fake_popen_sink(spawned))
    monkeypatch.setattr(sys, "platform", "darwin")
    g = O.SleepGuard()
    g.start()
    spawned[0].alive = False           # 子が落ちた
    assert g.active is False
    assert g.start() is True           # 再生成
    assert len(spawned) == 2
    g.stop()
    assert spawned[1].signals == ["terminate"]


def test_sleep_guard_stuck_child_gets_kill(monkeypatch):
    """terminate 後も居座る子は wait タイムアウト → kill で回収。"""
    import subprocess as sp

    import pure_player.core.optimizer as O

    class _Stuck(_FakeProc):
        def terminate(self):
            self.signals.append("terminate")   # 生き続ける

        def wait(self, timeout=3.0):
            raise sp.TimeoutExpired(self.argv, timeout)

    spawned = []

    def fake_popen(argv, **kw):
        p = _Stuck(argv, **kw)
        spawned.append(p)
        return p
    monkeypatch.setattr(O.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(sys, "platform", "darwin")
    g = O.SleepGuard()
    g.start()
    g.stop()
    assert spawned[0].signals == ["terminate", "kill"]
    assert g.active is False


# ---------- Phase 2B: predict_path / 出力表記 / SysOptimizer --------


def test_predict_path_engine_follows_os(monkeypatch):
    # 待機時の OUT 予測（mode=desktop）: エンジン名は OS 準拠で
    # なければならない（darwin=CoreAudio / linux=PipeWire）。
    class _Fake:
        mode = "desktop"

    predict = player_mod.Player.predict_path
    monkeypatch.setattr(sys, "platform", "darwin")
    assert predict(_Fake())[0] == "CoreAudio"
    monkeypatch.setattr(sys, "platform", "linux")
    assert predict(_Fake())[0] == "PipeWire"


def _combo_texts(combo) -> list:
    return [combo.itemText(i) for i in range(combo.count())]


def test_darwin_output_selectors_have_no_linux_names(
        demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)

    # ① ヘッダー右上の出力モードセレクター
    # Phase 2D-1: short は "Pure Direct (DAC排他)" 等の短い日本語
    # 表記へ変わり、CoreAudio の語も出ない — Linux 語の不在が本質
    texts = _combo_texts(w.header.modeCombo)
    assert len(texts) == 2
    assert texts == list(S.mode_texts("short"))
    assert not any("ALSA" in t or "PipeWire" in t for t in texts)

    # ② Settings ▸ Audio Output タブのモードコンボ
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    cmb = w.findChild(QComboBox, "cfgOutputMode")
    assert cmb is not None
    texts = _combo_texts(cmb)
    assert len(texts) == 2
    # 設定ダイアログ側は long 表記（ヘッダーの short とは別系統）
    assert texts == list(S.mode_texts("long"))
    assert not any("ALSA" in t or "PipeWire" in t for t in texts)
    d.close()


def test_darwin_sysopt_no_linux_warnings_and_plain_opt_on(
        demo_settings, demo_db, qtbot, monkeypatch):
    from pure_player.core import optimizer as O
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    # mlock unlimited = ここで存在する唯一の特権が完全有効
    monkeypatch.setattr(O, "memlock_kb", lambda: -1)
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)

    # ① ヘッダー OPT バッジ: rtprio 不在を理由にした * が付かず
    #    アスタリスク無しの「OPT ON」になる
    w.player.optimize = True
    w._update_sysopt_badge()
    assert w.header.btnSysOpt.text() == "OPT ON"

    # ② Settings ▸ SysOptimizer: rtprio / baloo 行は非表示、
    #    上段ステータスへ mlock / IOProc / caffeinate / バックグラウンド負荷を統合
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    d.tabs.setCurrentIndex(d.TAB_SYSOPT)
    d.refresh_from_state()
    brt = w.findChild(QLabel, "cfgBadgeRt")
    bbl = w.findChild(QLabel, "cfgBadgeBaloo")
    bbg = w.findChild(QLabel, "cfgBadgeMacBg")
    assert brt is not None and bbl is not None and bbg is not None
    assert brt.isHidden() is True
    assert bbl.isHidden() is True
    assert bbg.isHidden() is False
    assert w.findChild(QLabel, "cfgOptStatus") is None
    bcp = w.findChild(QLabel, "cfgBadgeCaProc")
    bcf = w.findChild(QLabel, "cfgBadgeCaf")
    assert bcp is not None and bcp.isHidden() is False
    assert "自動適用" in bcp.text()
    assert bcf is not None and bcf.isHidden() is False
    # 未再生 = 実状態のまま（誤魔化さない）
    assert "停止中" in bcf.text()
    bml = w.findChild(QLabel, "cfgBadgeMlock")
    assert bml is not None
    assert bml.isHidden() is False
    assert "unlimited" in bml.text()
    # rtprio 未設定の tooltip も付与されない
    assert d.chkRt.toolTip() == ""
    d.close()


def test_darwin_display_scale_grid_fits_and_wraps(
        demo_settings, demo_db, qtbot, monkeypatch):
    from PySide6.QtCore import QPoint
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    d.tabs.setCurrentIndex(0)
    d.show()
    qtbot.wait(60)
    cards = [d.rbBoldOff, d.rbBoldOn]
    # 左右列が均等幅であり、右列カードがダイアログ幅内に収まる
    assert abs(cards[0].width() - cards[1].width()) <= 2
    for c in cards:
        right = c.mapTo(d, QPoint(c.width(), 0)).x()
        assert right <= d.width(), (c.objectName(), right, d.width())
        descs = [lb for lb in c.findChildren(QLabel)
                 if lb.property("cls") == "scaleDesc"]
        assert len(descs) == 1 and descs[0].wordWrap() is True
    d.close()


# ---------- Phase 2A-2: CoreAudio Pure Direct 統合 ------------------

CA_TV = base_mod.OutputDevice(
    "AppleInternalGPUHDAOutput:0", "LG C1 TV (HDMI)", "coreaudio")
CA_SPEAKER = base_mod.OutputDevice(
    "BuiltInSpeakerDevice", "MacBook Pro Speakers", "coreaudio",
    True)
CA_USB = base_mod.OutputDevice(
    "AppleUSBAudioEngine:RME:ADI-2/4 Pro SE:0000000001:1",
    "RME ADI-2/4 Pro SE", "coreaudio")


def _ca_rows() -> list:
    """モック CoreAudio デバイス一覧（TV → 内蔵 → USB DAC 順）。"""
    return [CA_TV, CA_SPEAKER, CA_USB]


def _ca_mod():
    from pure_player.core.backends import coreaudio_output as ca
    return ca


def _stub_ca_devices(monkeypatch, devices, available=True):
    ca = _ca_mod()
    monkeypatch.setattr(ca, "is_bridge_available",
                        lambda: available)
    monkeypatch.setattr(ca, "list_coreaudio_devices",
                        lambda bridge=None: list(devices))
    return ca


def test_detect_dac_macos_prefers_usb_dac(monkeypatch):
    # 実測ルール: AppleUSBAudioEngine UID（外部 USB DAC）が
    # BuiltInSpeakerDevice / TV より優先される
    monkeypatch.undo()
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_ca_devices(monkeypatch, _ca_rows())
    dac, devices = base_mod.detect_dac()
    assert dac == "RME ADI-2/4 Pro SE"
    assert [d.id for d in devices] == [d.id for d in _ca_rows()]


def test_detect_dac_macos_falls_back_to_default_output(monkeypatch):
    # USB DAC が無い場合はシステム既定出力（is_default）へ
    monkeypatch.undo()
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_ca_devices(monkeypatch, [CA_TV, CA_SPEAKER])
    dac, _devices = base_mod.detect_dac()
    assert dac == "MacBook Pro Speakers"


def test_detect_dac_macos_without_bridge_is_safe(monkeypatch):
    # .dylib 未ビルド = 例外ではなく Phase 1 と同じ安全値
    monkeypatch.undo()
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_ca_devices(monkeypatch, _ca_rows(), available=False)
    assert base_mod.detect_dac() == ("No USB DAC (onboard)", [])


class _PurePathStub:
    """predict_path() に必要な最小限の self（pure モード）。"""

    mode = "pure"

    def __init__(self, dev):
        self._dev = dev

    def _pick_alsa_dev(self):
        return self._dev


def test_predict_path_macos_pure_is_coreaudio_direct(monkeypatch):
    # v1.6.5: 待機中の DAC チップは機種名省略で "—"（未接続時のみ警告文言）
    predict = player_mod.Player.predict_path
    monkeypatch.setattr(sys, "platform", "darwin")
    eng, dac = predict(_PurePathStub(CA_USB))
    assert eng == "Direct (Hog/Int)"
    assert eng != "ALSA"
    assert dac == "—"
    assert "Bit-Perfect" not in dac
    eng, dac = predict(_PurePathStub(None))
    assert eng == "Direct (Hog/Int)"
    assert dac == "no CoreAudio device"
    monkeypatch.setattr(sys, "platform", "linux")
    eng, dac = predict(_PurePathStub(CA_USB))
    assert eng == "ALSA"
    assert dac == "—"
    assert "Bit-Perfect" not in dac


class _MockCaOk:
    """モック CoreAudioOutput: オープン成功・Hog 維持の正常系。"""

    def __init__(self, device, src_bits, buffer_ms=500):
        self.device = device
        self.src_bits = src_bits
        self.buffer_ms = buffer_ms
        self.opened = 0
        self.last_error = ""

    def open(self, rate, ch):
        self.opened += 1
        return True

    def close(self):
        pass

    def drain(self, *args):
        pass

    def flush(self):
        pass

    def out_text(self):
        return "mock coreaudio"


class _MockCaBad(_MockCaOk):
    """ca_open 失敗系: open() が False を返し last_error を残す。"""

    def open(self, rate, ch):
        self.opened += 1
        self.last_error = "ca_open failed (-2): unit-test"
        return False


def _ca_player(demo_settings, monkeypatch, devices, bridge_ok,
               cls):
    """darwin 模擬 + モックデバイス + モック CoreAudioOutput の
    実 Player（pure モード）を作る Phase 2A-2 共通セットアップ。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        player_mod, "detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", list(devices)))
    ca = _ca_mod()
    monkeypatch.setattr(ca, "is_bridge_available",
                        lambda: bridge_ok)
    monkeypatch.setattr(ca, "CoreAudioOutput", cls)
    from pure_player.core.dsp_eq import EQState
    p = player_mod.Player(demo_settings, EQState())
    p.set_mode("pure")
    return p


def _item24():
    return SimpleNamespace(fmt=SimpleNamespace(bits=24))


def test_macos_pure_path_selects_coreaudio_output(
        demo_settings, monkeypatch):
    p = _ca_player(demo_settings, monkeypatch, _ca_rows(), True,
                   _MockCaOk)
    try:
        out = p._make_output(96000, 2, _item24())
        # 排他経路 = CoreAudioOutput、選択 DAC は USB 行
        assert isinstance(out, _MockCaOk)
        assert out.opened == 1
        assert out.device.id == CA_USB.id
        assert p._engine == "coreaudio"
        assert p._alsa_failed is False
        assert p.eq_state.forced_bypass is True
    finally:
        p.shutdown()


def test_macos_pure_path_without_dylib_falls_back_shared(
        demo_settings, monkeypatch):
    shared: list = []

    def fake_qt(rate, ch):
        shared.append((rate, ch))
        return "SHARED-OUT"

    p = _ca_player(demo_settings, monkeypatch, _ca_rows(), False,
                   _MockCaOk)
    try:
        errs: list = []
        p.errorRaised.connect(lambda m: errs.append(m))
        monkeypatch.setattr(p, "_make_qt_output", fake_qt)
        out = p._make_output(44100, 2, _item24())  # 例外を出さない
        assert out == "SHARED-OUT"
        assert shared == [(44100, 2)]
        assert p._alsa_failed is True
        assert p.eq_state.forced_bypass is False
        assert any("dylib" in m for m in errs)
    finally:
        p.shutdown()


def test_macos_pure_path_open_failure_falls_back_shared(
        demo_settings, monkeypatch):
    shared: list = []

    def fake_qt(rate, ch):
        shared.append((rate, ch))
        return "SHARED-OUT"

    p = _ca_player(demo_settings, monkeypatch, _ca_rows(), True,
                   _MockCaBad)
    try:
        errs: list = []
        p.errorRaised.connect(lambda m: errs.append(m))
        monkeypatch.setattr(p, "_make_qt_output", fake_qt)
        out = p._make_output(44100, 2, _item24())  # 例外を出さない
        assert out == "SHARED-OUT"
        assert shared == [(44100, 2)]
        assert p._alsa_failed is True
        assert any("共有出力" in m for m in errs)
    finally:
        p.shutdown()


def test_macos_dac_selectors_list_coreaudio_devices(
        demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        player_mod, "detect_dac",
        lambda: ("RME ADI-2/4 Pro SE", _ca_rows()))
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)

    # ① 下部出力セレクター: シリアル番号除去後のクリーンな機種名、UID は itemData とツールチップで保持
    from PySide6.QtCore import Qt

    from pure_player.core.backends.coreaudio_output import short_device_name
    texts = _combo_texts(w.bar.deviceCombo)
    assert any(t == short_device_name(CA_USB.name) for t in texts)
    idx_bar = w.bar.deviceCombo.findData(CA_USB.id)
    assert idx_bar >= 0
    tip_bar = str(w.bar.deviceCombo.itemData(
        idx_bar, Qt.ItemDataRole.ToolTipRole) or "")
    assert CA_USB.name in tip_bar and CA_USB.id in tip_bar

    # ② Settings ▸ Audio Output ▸ 優先 DAC: Auto + 実デバイス一覧
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    d.tabs.setCurrentIndex(2)
    cmb = w.findChild(QComboBox, "cfgPriorityDac")
    assert cmb is not None
    assert "Auto（USB DAC を自動選択）" in cmb.itemText(0)
    idx = cmb.findData(CA_USB.id)
    assert idx > 0
    assert CA_USB.name in cmb.itemText(idx)

    # ③ 選択の保存: 保存値は UID（priority_dac / player へ即反映）
    cmb.setCurrentIndex(idx)
    assert w.settings.get("priority_dac") == CA_USB.id
    assert w.player.device_override == CA_USB.id
    d.close()


def _open_audio_tab(demo_settings, demo_db, qtbot, monkeypatch):
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.open_settings()
    d = w._settings_dlg
    assert d is not None
    d.tabs.setCurrentIndex(2)
    return w, d


def test_macos_bridge_note_shown_when_dylib_missing(
        demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    ca = _ca_mod()
    monkeypatch.setattr(ca, "is_bridge_available", lambda: False)
    w, d = _open_audio_tab(demo_settings, demo_db, qtbot,
                           monkeypatch)
    note = w.findChild(QLabel, "cfgBridgeNote")
    assert note is not None
    # 設定ダイアログ表示下で実際に visible（単なる未隠れではない）
    assert note.isVisibleTo(d) is True
    assert "未ビルド" in note.text()
    d.close()


def test_macos_bridge_note_hidden_when_bridge_ready(
        demo_settings, demo_db, qtbot, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    ca = _ca_mod()
    monkeypatch.setattr(ca, "is_bridge_available", lambda: True)
    w, d = _open_audio_tab(demo_settings, demo_db, qtbot,
                           monkeypatch)
    note = w.findChild(QLabel, "cfgBridgeNote")
    assert note is not None
    assert note.isVisibleTo(d) is False
    assert note.isHidden() is True
    d.close()


def test_macos_mode_texts_placeholder_gone(monkeypatch):
    # 受け入れ条件: macOS 表記は「準備中」プレースホルダではなく
    # 正式表記（short/long/status の 3 系統すべて）
    # Phase 2D-1: macOS ラベルは CoreAudio 製品名を繰り返し出さず、
    # short/long は OS が保証する挙動だけの短い日本語表記になった
    # （status のステータスバー文言は従来表記を維持）
    expect = {
        "short": ("Pure Direct (CoreAudio Exclusive)",
                  "Desktop / DSP (CoreAudio)"),
        "long": ("Pure Direct (CoreAudio Exclusive)",
                 "Desktop / DSP (CoreAudio)"),
        "status": ("Pure Direct (CoreAudio exclusive)",
                   "Desktop / DSP (CoreAudio)"),
    }
    for kind, want in expect.items():
        monkeypatch.setattr(sys, "platform", "darwin")
        got = S.mode_texts(kind)
        assert got == want
        assert not any("準備中" in t for t in got)
    # Linux の既存表記はバイト単位で不変（維持条件）
    lin = {
        "short": ("Pure Direct (ALSA)",
                  "Desktop / DSP (PipeWire)"),
        "long": ("Pure Direct (ALSA 排他)",
                 "Desktop / DSP (PipeWire)"),
        "status": ("Pure Direct (ALSA exclusive)",
                   "Desktop / DSP (PipeWire)"),
    }
    monkeypatch.setattr(sys, "platform", "linux")
    for kind, want in lin.items():
        assert S.mode_texts(kind) == want


# ---------- Phase 2C: ヘッダー同一状態ノープ / サイドバー上詰め ------


def _text_spy(wdg, monkeypatch):
    """その widget の setText 呼び出しを記録するリストを返す。"""
    seen: list = []
    real = wdg.setText

    def spy(text, *a, **k):
        seen.append(text)
        return real(text, *a, **k)

    monkeypatch.setattr(wdg, "setText", spy)
    return seen


def test_headerbar_identical_status_is_noop(monkeypatch):
    from pure_player.ui.header import HeaderBar
    hb = HeaderBar()
    centers: list = []
    monkeypatch.setattr(hb, "_schedule_center",
                        lambda: centers.append(1))
    chip_sets = [_text_spy(c, monkeypatch)
                 for c in (hb.path.chipIn, hb.path.chipOut,
                           hb.path.chipDac)]
    ram_sets = _text_spy(hb.path.lblRam, monkeypatch)
    opt_sets = _text_spy(hb.btnSysOpt, monkeypatch)

    # Phase 2D-1 のコンパクト表記で同一状態ノープを確認する
    sig = ("FLAC 24/96k", "Direct (Hog/Int)",
           "ADI-2/4 Pro SE s32/96k")
    hb.set_signal_path(*sig)
    assert len(centers) == 1          # 初回は差分あり＝実行
    n_chip = sum(len(s) for s in chip_sets)
    assert n_chip > 0
    hb.set_signal_path(*sig)          # 同一ステータスの連続更新
    assert len(centers) == 1          # 再センタリングも
    assert sum(len(s) for s in chip_sets) == n_chip  # setText も不要
    hb.set_signal_path(sig[0], sig[1], "Other DAC s16/44.1k")
    assert len(centers) == 2          # 変化すれば走る

    ram = "\u2022  RAM: 486 MB"
    hb.set_ram(ram)
    assert len(centers) == 3 and len(ram_sets) == 1
    hb.set_ram(ram)                   # 1s タイマーの同値繰り返し
    assert len(centers) == 3 and len(ram_sets) == 1
    hb.set_ram("")                    # 非表示化はステータス変化
    assert len(centers) == 4

    hb.set_sysopt(True, "detail", True)
    assert len(opt_sets) == 1
    hb.set_sysopt(True, "detail", True)   # 同一ピル = ノープ
    assert len(opt_sets) == 1
    hb.set_sysopt(False, "detail", True)
    assert len(opt_sets) == 2


def _row_positions(w):
    """(Q ボタン下端, LIBRARY テ文字上端, 初行 rect) を窓座標で。
    main_window._sync_nav_align_safe と同一の実測式を使う。"""
    from PySide6.QtCore import QPoint
    tree = w.sidebar.tree
    item = tree.topLevelItem(0)
    r = tree.visualItemRect(item)
    f = w.spec.font
    padq = int(f * 0.35)              # QSS ::item padding
    th = tree.fontMetrics().height()
    off = padq + max(0, (r.height() - 2 * padq - th) // 2)
    lib_top = tree.viewport().mapTo(w, r.topLeft()).y() + off
    btn = w.sidebar.btnSearch
    btn_bottom = btn.mapTo(w, QPoint(0, 0)).y() + btn.height()
    return btn_bottom, lib_top, r


def test_darwin_hidden_nav_keeps_sidebar_top_packed(
        demo_settings, demo_db, qtbot, monkeypatch):
    from PySide6.QtWidgets import QSizePolicy
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.resize(1600, 1000)
    qtbot.wait(300)
    # Phase 4A: System Capture ナビは表示解禁（macOS でも常時表示）。
    # Audio CD ナビはリモート CD 利用のため表示のまま — 解禁後も上部
    # （Q 行〜LIBRARY）が詰まって固定される。
    assert w.sidebar._nav_widgets["capture"].isHidden() is False
    assert w.sidebar._nav_widgets["cd"].isHidden() is False
    # Phase 2C: LIBRARY 位置づけスペーサは明示的に Fixed（縦伸長なし）
    pol = w.sidebar._topPad.sizePolicy()
    assert pol.verticalPolicy() == QSizePolicy.Policy.Fixed
    assert pol.horizontalPolicy() == QSizePolicy.Policy.Fixed

    for _ in range(2):
        w._sync_nav_align()
        qtbot.wait(120)
    f = w.spec.font
    btn_bottom, lib_top, r = _row_positions(w)
    # Q 行の下端と LIBRARY テ文字上端の間に余剰の縦空きは無い
    gap = lib_top - btn_bottom
    assert 0 <= gap <= max(40, int(f * 4)) + r.height() + 2
    # ツリー / プレイリストは潰れておらず、上詰め維持
    assert w.sidebar.tree.height() >= 100
    assert w.sidebar.playlists.height() > 0
    # PLAYLISTS ヘッダ行（btnNewPl）も縦に伸びない
    nh = w.sidebar.btnNewPl.height()
    assert 0 < nh < max(60, int(f * 5))

    # 窓を高くしても上部列は動かず、余白は最下部へ集約される
    w.resize(1600, 1400)
    qtbot.wait(300)
    _b2, lib_tall, _r2 = _row_positions(w)
    assert abs(lib_tall - lib_top) <= 4
    assert w.sidebar.btnNewPl.height() == nh

    # Phase 2D-3: set_nav_metrics / _clamp_top_pad は廃止され、
    # 上部は own 固定構造（_fixed_top_pad）になった。
    # apply_nav_layout は冪等 — 何度呼んでも pad・拡大鏡位置は
    # 同一（タイマー / resize / スケール切替の再実行安全）
    side = w.sidebar
    want = side._fixed_top_pad()
    assert want == side._nav_side_px() + max(
        10, int(side._f * 1.2))
    geo0 = side.btnSearch.geometry().getRect()
    side._topPad.setFixedHeight(0)   # 乱れを模擬して再主張
    side.apply_nav_layout()
    assert side._topPad.height() == want
    side.apply_nav_layout()          # 2回目の同一呼び = 変化なし
    assert side._topPad.height() == want
    # 拡大鏡の指定 geometry は毎回同一（QSS min-height で実寸が
    # 広がる場合があるため、指定矩形そのものの再現で冪等を見る）
    assert side.btnSearch.geometry().getRect() == geo0
    # タイマー経路（_sync_nav_align）でも同一値を再主張するだけ
    for _ in range(2):
        w._sync_nav_align()
        qtbot.wait(120)
    assert side._topPad.height() == want
    _b4, lib_final, _r4 = _row_positions(w)
    assert abs(lib_final - lib_top) <= 4


# ---------- Phase 2D-1: IN ピル compact 表記＋ツールチップ全文 ------


def test_in_text_compact_keeps_exact_numbers():
    from pure_player.core.models import FormatInfo, rate_compact

    wav = FormatInfo(kind="wav", rate=44100, bits=16, channels=2)
    assert wav.in_text_compact() == "WAV 16/44.1k"
    # 全文表記はツールチップ / EQUALIZER 画面側でそのまま維持
    assert wav.in_text() == "WAV 16bit/44.1kHz Stereo"

    flac = FormatInfo(kind="flac", rate=96000, bits=24, channels=2)
    assert flac.in_text_compact() == "FLAC 24/96k"
    assert "24bit/96kHz" in flac.in_text()

    dsf = FormatInfo(kind="dsf", rate=2822400, bits=1, channels=2,
                     dsd_rate=2822400)
    assert dsf.in_text_compact() == "DSF DSD64"
    assert "1bit/2.8MHz" in dsf.in_text()

    aac = FormatInfo(kind="radio", rate=44100, channels=2,
                     bitrate_kbps=320, codec_label="aac")
    assert aac.in_text_compact() == "AAC 320k/44.1k"
    assert "320kbps" in aac.in_text()

    flac_radio = FormatInfo(kind="radio", rate=44100, bits=16,
                            channels=2, codec_label="flac")
    assert flac_radio.in_text_compact() == "FLAC 16/44.1k"

    # 数値は一切変えない — 単位文字だけを落とす（rate_compact 実測）
    assert rate_compact(96000) == "96k"
    assert rate_compact(2822400) == "2.8M"
    assert rate_compact(88200) == "88.2k"


def test_in_chip_shows_compact_but_keeps_full_in_tooltip():
    from pure_player.ui.header import HeaderBar

    hb = HeaderBar()
    compact = "FLAC 24/96k"
    full = "FLAC 24bit/96kHz Stereo"
    hb.set_signal_path(compact, "Direct (Hog/Int)",
                       "ADI-2/4 Pro SE s32/96k", full)
    chip = hb.path.chipIn
    assert chip.text() == f"IN: {compact}"
    assert chip.toolTip() == f"IN: {full}"
    # 同一 state（表示文言＋全文両方）の再呼び出しはノープ
    assert hb.path.set_parts(compact, "Direct (Hog/Int)",
                             "ADI-2/4 Pro SE s32/96k",
                             full) is False
    # in_full 省略時はツールチップ＝表示文言（従来互換）
    hb.path.set_parts(compact, "Direct (Hog/Int)",
                      "Other DAC s16/44.1k")
    assert chip.text() == f"IN: {compact}"
    assert chip.toolTip() == f"IN: {compact}"
    # OUT / DAC チップのツールチップは表示文言と同一
    assert hb.path.chipOut.toolTip() == "OUT: Direct (Hog/Int)"


# ---------- Phase 2D-3: ビュー切替でもサイドバー上部は固定 --------


def test_darwin_view_switch_keeps_sidebar_top_fixed(
        demo_settings, demo_db, qtbot, monkeypatch):
    """受け入れ条件: macOS で albums ↔ artists ↔ radio ↔ playlist を
    繰り返しても Q 行〜LIBRARY 間余白は _fixed_top_pad() の固定値に
    保たれ、LIBRARY 見出しは viewport 内で可視のまま隠れない。"""
    from PySide6.QtCore import Qt
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.resize(1600, 1000)
    qtbot.wait(300)
    side = w.sidebar
    tree = side.tree
    fixed = side._fixed_top_pad()
    assert side._topPad.height() == fixed

    pid = w.db.create_playlist("P2D Fixed Top")
    side.playlists.refresh()

    def nav(key):
        for i in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(i)
            for j in range(top.childCount()):
                c = top.child(j)
                if c.data(0, Qt.ItemDataRole.UserRole) == key:
                    tree.setCurrentItem(c)
                    return
        raise AssertionError(f"nav row {key} missing")

    btn_bottom, base_lib, _r = _row_positions(w)
    base_geo = side.btnSearch.geometry().getRect()
    for key in ("artists", "albums", "radio"):
        nav(key)
        qtbot.waitUntil(lambda k=key: w._view == k, timeout=3000)
        qtbot.wait(150)
        assert side._topPad.height() == fixed
        assert side.btnSearch.geometry().getRect() == base_geo
        _b, lib, _r2 = _row_positions(w)
        assert abs(lib - base_lib) <= 1
    side.playlists.playlistSelected.emit(pid)
    qtbot.waitUntil(lambda: w._view == "playlist", timeout=2000)
    qtbot.wait(150)
    assert side._topPad.height() == fixed
    btn_bottom2, lib_final, r = _row_positions(w)
    assert abs(lib_final - base_lib) <= 1
    # Q 行と LIBRARY の余白は正の固定値（伸縮しない）
    assert 0 < lib_final - btn_bottom2
    # LIBRARY 見出しは viewport 最上部帯に可視 — itemAt が命中する
    vp = tree.viewport()
    assert r.isValid() and vp.rect().contains(r.topLeft())
    assert tree.itemAt(r.topLeft()) is tree.topLevelItem(0)


# ---------- Phase 3B-1: macOS Audio CD（リモート CD）====================

_MAC_CD_BASE = "http://192.0.2.7:8765"
_MAC_DISC = {"discid": "RMT.01", "album": "Shared On LAN",
             "artist": "Remote Band", "total": 12.0, "cover_path": "",
             "tracks": [{"number": i + 1, "length": 4.0,
                         "title": f"NET {i + 1}"} for i in range(3)]}


def _mac_status(_self):
    import copy
    return {"ok": True, "device": "/dev/sr0",
            "disc": copy.deepcopy(_MAC_DISC)}


def test_darwin_cd_nav_shown_and_navigable_top_stays_fixed(
        demo_settings, demo_db, qtbot, monkeypatch):
    """(a): darwin 模擬で Audio CD がサイドバーに出たまま遷移でき、
    非表示化は System Capture のみ。上部余白は他ビューと同一のまま。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.resize(1600, 1000)
    qtbot.wait(250)
    fixed = w.sidebar._fixed_top_pad()
    assert w.sidebar._topPad.height() == fixed
    base_bottom, base_lib_top, _row = _row_positions(w)
    base_geo = w.sidebar.btnSearch.geometry().getRect()
    base_tree_top = w.sidebar.tree.geometry().top()
    assert w.sidebar._nav_widgets["cd"].isHidden() is False
    assert w.sidebar._nav_widgets["capture"].isHidden() is False

    def nav(key):
        item = w.sidebar._nav_widgets.get(key)
        assert item is not None, key
        # QTreeWidget の選択経由で遷移（他テストと同じ実操作経路）
        w.sidebar.select_nav(key)
        qtbot.wait(60)

    # サイドバー行クリックから Audio CD へ遷移（スタック index 5）
    nav("cd")
    qtbot.waitUntil(lambda: w._view == "cd", timeout=3000)
    assert w.stack.currentIndex() == 5
    # Phase 4A: capture 遷移は capturePage へ直接遷移（スタック index 4）
    w.show_view("capture")
    assert w._view == "capture"
    assert w.stack.currentIndex() == 4
    nav("albums")
    for view in ("artists", "albums"):
        nav(view)
        # サイドバー上部レイアウトの不変性（ツリー内部スクロールに依存しない）
        assert w.sidebar._topPad.height() == fixed, view
        assert w.sidebar.btnSearch.geometry().getRect() == base_geo, view
        assert w.sidebar.tree.geometry().top() == base_tree_top, view
        # 確定済みの失敗原因: 最下部 Audio CD 選択で QTreeWidget が内部
        # スクロールし、artists 戻り後も visualItemRect が約46px上へ残る。
        # 実測前にスクロールを先頭へ戻して行間隔の不変性を検証する。
        w.sidebar.tree.verticalScrollBar().setValue(0)
        qtbot.wait(30)
        b2, lib2, _r2 = _row_positions(w)
        assert lib2 - b2 == base_lib_top - base_bottom, view
    w._shutdown_seq = True


def test_darwin_cd_page_safe_init_and_remote_add_flow(
        demo_settings, demo_db, qtbot, monkeypatch):
    """(b): darwin 模擬＋ローカル光学ドライブ無し（_make_win が
    detect_drives→[] / quick_probe→False を注入済み）でも CDView は
    安全に初期化され、リモート案内が出る。ask_text と
    RemoteCDClient.get_status のスタブで remote 追加 →
    settings.cd_remotes 保存 → トラック一覧が表へ反映される。"""
    from pure_player.core import cd_network
    from pure_player.ui import inputs
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(capture, "_run",
                        lambda args, timeout=5.0: "")
    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w._cd_timer.stop()                 # ティッカーは検証フローから除外
    w._cd_cache_timer.stop()
    page = w.cdPage
    w.show_view("cd")
    assert w._view == "cd"
    # 安全な初期化: 駆動ローカルドライブ無し → 案内のみ
    assert page.drive.count() == 1                  # 「— no drive —」
    txt = page._empty.text()
    assert "No local optical drive detected" in txt
    assert "Add Remote CD" in txt
    assert "No Audio CD detected" not in txt        # Linux 文言ではない
    assert page.tracks.rowCount() == 0
    # 操作（Eject）が例外を出さない
    page.btnEject.click()
    qtbot.waitUntil(lambda: not w._cd_worker_busy, timeout=4000)
    assert page.tracks.rowCount() == 0

    monkeypatch.setattr(inputs, "ask_text",
                        lambda *a, **k: (_MAC_CD_BASE, True))
    monkeypatch.setattr(cd_network.RemoteCDClient, "get_status",
                        _mac_status)
    page.btnAdd.click()
    qtbot.waitUntil(lambda: not w._cd_worker_busy, timeout=8000)
    qtbot.waitUntil(lambda: page.tracks.rowCount() == 3, timeout=8000)

    assert w.settings.get("cd_remotes") == [_MAC_CD_BASE]
    assert page.drive.currentData() == _MAC_CD_BASE
    assert page.lblAlbum.text() == "Shared On LAN"
    assert page._empty.isHidden() is True
    for i, t in enumerate(_MAC_DISC["tracks"]):
        # cd 列モードの # 列は 2 桁ゼロ埋め（set_items の zfill(2)）
        assert page.tracks.item(i, 0).text() == f"{t['number']:02d}"
        assert page.tracks.item(i, 1).text() == t["title"]
    assert w.settings.get("cd_last") == _MAC_CD_BASE
    w._shutdown_seq = True


# ---------- c) Remote CD 再生: モック出力＋フェイク SleepGuard ----


class _RecordingSleepGuard:
    """optimizer.SleepGuard の差し替え: start/stop 呼び出し回数."""

    def __init__(self):
        self.starts = 0
        self.stops = 0

    def start(self):
        self.starts += 1
        return True

    def stop(self):
        self.stops += 1
        return True

    @property
    def active(self):
        return self.starts > self.stops


class _StubCdSource:
    """Player.cd_source スタブ: samples(path) を path 部分一致で
    ndarray 返却または例外送出（ネットワーク切断の模擬）。"""

    def __init__(self, plan: dict):
        self.plan = plan
        self.calls: list[str] = []

    def samples(self, path):
        self.calls.append(path)
        for frag, act in self.plan.items():
            if frag in path:
                if isinstance(act, BaseException):
                    raise act
                return act
        raise RuntimeError(f"unexpected cd path: {path}")

    def size_bytes(self, path):
        return 0


def _cdda_ref(n: int):
    from pure_player.core import cd_drive
    from pure_player.core.models import FormatInfo, TrackRef
    return TrackRef(
        track_id=-100 - n, album_id=-1, number=n,
        title=f"Remote Track {n}", album="Shared On LAN",
        performer="Remote Band",
        file_path=cd_drive.remote_path(_MAC_CD_BASE, "RMT.01", n),
        duration=0.5,
        fmt=FormatInfo(kind="cdda", rate=44100, bits=16, channels=2))


def _pcm(seconds: float, rate: int = 44100):
    import numpy as np
    return np.zeros((int(seconds * rate), 2), dtype=np.float64)


def _wait_player_idle(p, timeout=15.0) -> None:
    import time
    deadline = time.monotonic() + timeout
    while p.is_running() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not p.is_running(), "player thread did not finish"


def test_macos_remote_cd_pure_direct_in_label_and_release(
        demo_settings, monkeypatch):
    """(c)①: cd:remote: トラックを Pure Direct で再生 —
    IN 表記は CDDA 16/44.1k（compact）/ CDDA 16bit/44.1kHz Stereo
    （full）のまま。モック CoreAudioOutput が 44100/16bit/2ch で
    open され、曲完了＝スレッド終了で close() と
    sleep_guard.stop() が確実に呼ばれる（クラッシュなし）。"""
    made = []

    class _Ca(_MockCaOk):
        def __init__(self, device, src_bits, buffer_ms=500):
            super().__init__(device, src_bits, buffer_ms)
            self.closed = 0
            made.append(self)

        def close(self):
            self.closed += 1

    p = _ca_player(demo_settings, monkeypatch, _ca_rows(), True, _Ca)
    p.optimize = True
    guard = _RecordingSleepGuard()
    p.sleep_guard = guard
    ref = _cdda_ref(1)
    # ① IN フォーマット表記（ヘッダーピルの文言そのもの）
    assert ref.fmt.in_text_compact() == "CDDA 16/44.1k"
    assert ref.fmt.in_text() == "CDDA 16bit/44.1kHz Stereo"
    p.cd_source = _StubCdSource({"t01": _pcm(0.5)})
    p.set_queue([ref])
    p.play()
    _wait_player_idle(p)
    try:
        assert len(made) == 1
        assert made[0].opened == 1                  # 1曲1open
        assert made[0].device.id == CA_USB.id       # CoreAudio選択
        assert made[0].src_bits == 16               # CDDA 16bit
        assert p._alsa_failed is False              # 退行しなかった
        assert p.eq_state.forced_bypass is True     # 無加工排他
        # 終了解放: teardown の finally で close()、スレッド末尾で
        # sleep_guard.stop()（開始≥1・停止≥1・バランスが取れている）
        assert made[0].closed == 1
        assert guard.starts >= 1 and guard.stops >= guard.starts
    finally:
        p.shutdown()


def test_macos_remote_cd_stop_and_network_error_release(
        demo_settings, qtbot, monkeypatch):
    """(c)②: 再生中のユーザー STOP でも、次のトラックの
    samples() がネットワーク例外を投げても — クラッシュせず
    errorRaised→スキップ継続→close() と sleep_guard.stop() が
    確実に実行され、スレッドが正常終了する。"""
    import threading
    import time
    made = []
    pumped = threading.Event()

    class _Ca(_MockCaOk):
        def __init__(self, device, src_bits, buffer_ms=500):
            super().__init__(device, src_bits, buffer_ms)
            self.closed = 0
            made.append(self)

        def write(self, chunk):
            # ポンプループに到達した事実のしるし（停止は必ず
            # 「書き出し中」に行うため close() 経路を確定させる）
            pumped.set()

        def close(self):
            self.closed += 1

    errs: list[str] = []
    p = _ca_player(demo_settings, monkeypatch, _ca_rows(), True, _Ca)
    p.optimize = True
    p.errorRaised.connect(lambda m: errs.append(m))
    guard = _RecordingSleepGuard()
    p.sleep_guard = guard
    p.cd_source = _StubCdSource({
        "t01": _pcm(30.0),                           # 途中 STOP 用
        "t02": ConnectionError("network down"),      # 切断模擬
    })

    # --- ユーザー STOP: stop() 自身とスレッド終端、両方で解放 ---
    p.set_queue([_cdda_ref(1)])
    p.play()
    assert pumped.wait(5.0), "playback never reached the pump loop"
    # write() の直後に pos_sec が更新されるまで僅かに待つ
    deadline = time.monotonic() + 2.0
    while p.pos_sec <= 0.0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert p.pos_sec > 0.0, "playback never reached the pump loop"
    p.stop()
    _wait_player_idle(p)
    assert made and made[0].opened == 1
    assert made[0].closed >= 1
    assert guard.stops >= 1

    # --- 読取例外: skip してもプレイバックが止まらず安全解放 ---
    p.set_queue([_cdda_ref(2)])
    p.play()
    _wait_player_idle(p)
    # errorRaised は再生スレッドからキュー配送されるため、イベント
    # ループを回して受け取る（test_player L270 と同一の安定化パターン）
    qtbot.waitUntil(lambda: any("再生エラー" in m for m in errs),
                   timeout=5000)
    # 読取例外は open 前に発生するため新しい backend は生まれない。
    # open された backend は必ず close されていること（開放漏れなし）
    assert all(m.closed >= m.opened for m in made)
    assert guard.stops >= guard.starts               # 停止の総数が上回る
    assert not p.is_running()
    try:
        pass
    finally:
        p.shutdown()


def test_macos_remote_cd_desktop_mode_keeps_qt_path(
        demo_settings, monkeypatch):
    """(c)③: Desktop / DSP モードでは cd:remote: トラックも従来
    経路のまま — QtSinkOutput（共有出力）で作動し、
    CoreAudioOutput は生成されない。"""
    made = []

    class _Ca(_MockCaOk):
        def __init__(self, device, src_bits, buffer_ms=500):
            super().__init__(device, src_bits, buffer_ms)
            made.append(self)

    p = _ca_player(demo_settings, monkeypatch, _ca_rows(), True, _Ca)
    p.set_mode("desktop")
    qt_calls: list[tuple] = []
    outs = []

    class _QtFake:
        lead_seconds = 0.0

        def __init__(self):
            self.written = 0

        def open(self, rate, ch, desc, allow_default=True):
            return True

        def write(self, chunk):
            self.written += int(chunk.shape[0])

        def drain(self, *args):
            pass

        def drop(self):
            pass

        def close(self):
            pass

        def set_volume(self, v):
            pass

    def fake_qt(rate, ch):
        qt_calls.append((rate, ch))
        out = _QtFake()
        outs.append(out)
        p.backend = out                  # teardown の close() 対象
        p._out_sig = ("qt", rate, ch)
        return out

    monkeypatch.setattr(p, "_make_qt_output", fake_qt)
    p.cd_source = _StubCdSource({"t01": _pcm(0.5)})
    p.set_queue([_cdda_ref(1)])
    p.play()
    _wait_player_idle(p)
    try:
        assert made == []                          # CoreAudio 不使用
        assert qt_calls == [(44100, 2)]            # QtSink 経路維持
        # 0.5 s 分 = 0.5 s × 44100 Hz = 22050 サンプル
        assert outs and outs[0].written == 22050
    finally:
        p.shutdown()


# ==================================================================
# Phase 3B-2: cd_drive の macOS 経路（drutil status/toc + マウント
# AIFF 読取）。darwin モック + subprocess スタブで完結させる。
# ==================================================================

# drutil status 新書式（列ヘッダ＋直下モデル行／メディア判定語）
_MAC_STATUS_BOTH = """\
Vendor   Product           Rev
PIONEER  BDR-XD07          1.21
Device:  /dev/disk4
Media:   No Media

Vendor   Product           Rev
SONY     CD-RW CRX320A     1.0R
Device:  /dev/disk5
Media Present
"""

# drutil status 旧書式（"Driver:" / "Vendor:" / "Name:" キー行）
_MAC_STATUS_LEGACY = """\
Driver:   CD-ROM
Vendor:   MATSHITA
Name:     DVD-ROM DR-8152A
Device:   /dev/hd1
Media Present
"""

_MAC_STATUS_TRACKS = """\
Vendor   Product           Rev
TSSTcorp CDDVDW SE-208EB  3L07
Device:  /dev/disk3
Media:   Full Disc
Tracks: 14
"""

_MAC_STATUS_BLANK = """\
Vendor   Product           Rev
TSSTcorp CDDVDW SE-208EB  3L07
Device:  /dev/disk3
Media:   Blank Disc
Space Used: 0 MB, blocks: 652800
"""

_MAC_STATUS_UNKNOWN = """\
Vendor   Product           Rev
TSSTcorp CDDVDW SE-208EB  3L07
Device:  /dev/disk3
tray: open
"""

# drutil toc（トラック開始は 00:02:00 基準の MM:SS:FF）
_MAC_TOC_TEXT = """\
disc: CD-ROM, last session, 1 sessions
total tracks: 3, audio tracks: 3

First track: 1
Last track:  3
Lead-out:    05:00:00

Session  1, Track  1:   00:02:00   2ch audio, copyright=1
Session  1, Track  2:   01:32:00   2ch audio, copyright=0
Session  1, Track  3:   03:15:00   2ch audio, copyright=0
"""

# 上の TOC と同一 Disc を cyanrip 形式（LBA+150 込みの Start LSN）
# で書いたもの。Linux側実証済みパーサとの同一 Disc 整合に使う。
_MAC_TOC_AS_CYANRIP = """\
cyanrip v1.9 fixture
DiscID: TESTFIXTURE0
Track 01 info:
        Start LSN: 0
        Frames: 6750
        Samples: 3969000
Track 02 info:
        Start LSN: 6750
        Frames: 7725
        Samples: 4542300
Track 03 info:
        Start LSN: 14475
        Frames: 7875
        Samples: 4630500
"""

# AIFF 境界値検証用 int16 サンプル（L,R ペアの平坦列）
_CD_VALUES = [32767, 32767, -32768, -32768, 0, -32768,
              32767, 0, 1, -1]


def _stub_run(monkeypatch, plan: dict):
    """cd_drive.subprocess.run を止めて呼出し argv を記録する。

    plan は argv タプル → (stdout, returncode) または例外
    （ツール不在の模擬）。未登録 argv は ("", 0) を返す。"""
    calls: list = []

    def fake_run(cmd, **kwargs):
        argv = [str(a) for a in cmd]
        calls.append(argv)
        resp = plan.get(tuple(argv), plan.get(tuple(argv[:1])))
        if isinstance(resp, BaseException):
            raise resp
        if resp is None:
            resp = ("", 0)
        return SimpleNamespace(stdout=resp[0], stderr="",
                               returncode=resp[1])

    monkeypatch.setattr(cd_drive.subprocess, "run", fake_run)
    return calls


def _ext80(rate: int) -> bytes:
    """AIFF の 80-bit 拡張サンプルレート（整数値のみ）。

    cd_drive._ext80_to_int と同じ定義でエンコードする。"""
    import struct
    e = rate.bit_length() - 1
    return (struct.pack(">H", 16383 + e)
            + struct.pack(">Q", rate << (63 - e)))


def _aiff_bytes(values, form=b"AIFF", codec=None, chans=2,
                rate=44100, bits=16, endian=">") -> bytes:
    """最小の AIFF / AIFC（int16 PCM）を組み立てる。 PCM 本体の
    バイトオーダーは endian で指定する（sowt は "<"、その他は ">"。
    チャンクヘッダ自体は常に big-endian）。"""
    import struct
    frames = len(values) // chans
    pcm = struct.pack(f"{endian}{len(values)}h", *values)
    comm = struct.pack(">HIH", chans, frames, bits) + _ext80(rate)
    if form == b"AIFC":
        comm += codec or b"NONE"
    chunks = b"COMM" + struct.pack(">I", len(comm)) + comm
    ssnd = b"\x00" * 4 + struct.pack(">I", len(pcm)) + pcm
    chunks += b"SSND" + struct.pack(">I", len(ssnd)) + ssnd
    body = form + chunks
    return b"FORM" + struct.pack(">I", len(body)) + body


def _make_volumes(tmp_path, files: dict) -> str:
    """tmp_path/volumes 直下に Audio CD マウントを模したフォルダを
   作り files を配置する。返す volumes ルートを cd_drive._VOLUMES に
    差し替えて使う。"""
    vol = tmp_path / "volumes"
    disc = vol / "Pure Audio CD"
    disc.mkdir(parents=True)
    for name, data in files.items():
        (disc / name).write_bytes(data)
    return str(vol)


def _f32(values):
    import numpy as np
    return np.array(values, dtype=np.float64).reshape(-1, 2) / 32768.0


def test_darwin_detect_drives_parses_both_status_formats(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_run(monkeypatch, {("drutil", "status"): (_MAC_STATUS_BOTH, 0)})
    assert cd_drive.detect_drives() == [
        ("/dev/disk4", "PIONEER BDR-XD07 1.21"),
        ("/dev/disk5", "SONY CD-RW CRX320A 1.0R"),
    ]
    flags = [p[2] for p in cd_drive.parse_drutil_status(_MAC_STATUS_BOTH)]
    assert flags == [False, True]           # No Media / Media Present


def test_darwin_detect_drives_parses_legacy_key_format(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_run(monkeypatch, {("drutil", "status"): (_MAC_STATUS_LEGACY, 0)})
    assert cd_drive.detect_drives() == [
        ("/dev/hd1", "MATSHITA DVD-ROM DR-8152A"),
    ]
    got = cd_drive.parse_drutil_status(_MAC_STATUS_LEGACY)
    assert got[0][2] is True


def test_darwin_parse_status_media_signals_tracks_blank_unknown():
    def flag(text):
        return [p[2] for p in cd_drive.parse_drutil_status(text)]

    assert flag(_MAC_STATUS_TRACKS) == [True]     # Tracks: 14
    assert flag(_MAC_STATUS_BLANK) == [True]      # blocks: 652800
    assert flag(_MAC_STATUS_UNKNOWN) == [False]   # 判断材料なし
    assert cd_drive.parse_drutil_status("") == []


def test_darwin_detect_drives_without_drutil_is_empty(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_run(monkeypatch, {("drutil", "status"):
                            FileNotFoundError(2, "drutil not found")})
    assert cd_drive.detect_drives() == []


def test_darwin_quick_probe_yes_no_missing_tool_and_aiff_mount(
        tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    vol = tmp_path / "volumes"
    vol.mkdir()
    monkeypatch.setattr(cd_drive, "_VOLUMES", str(vol))
    _stub_run(monkeypatch, {("drutil", "status"): (_MAC_STATUS_BOTH, 0)})
    assert cd_drive.quick_probe("/dev/disk5") is True    # Media Present
    assert cd_drive.quick_probe("/dev/disk4") is False   # No Media
    assert cd_drive.quick_probe("/dev/disk9") is False   # 知らない盘
    _stub_run(monkeypatch, {("drutil", "status"):
                            FileNotFoundError(2, "no drutil")})
    assert cd_drive.quick_probe("/dev/disk5") is False   # ツール不在は安全
    # AIFF がマウントされていれば drutil 不在でも「有り」を優先
    monkeypatch.setattr(cd_drive, "_VOLUMES",
                        _make_volumes(tmp_path,
                                      {"Track 01.aif":
                                       _aiff_bytes(_CD_VALUES)}))
    assert cd_drive.quick_probe("/dev/disk5") is True


def test_darwin_read_toc_parses_tracks_offsets_and_discid(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_run(monkeypatch, {("drutil", "toc"): (_MAC_TOC_TEXT, 0)})
    info = cd_drive.read_toc("/dev/disk5")
    assert info["device"] == "/dev/disk5"
    assert info["ntracks"] == 3
    assert info["leadout"] == 22500            # 05:00:00 → フレーム
    assert info["offs"] == [150, 6900, 14625]  # INDEX 01 込みの絶対値
    assert info["total"] == 298.0
    tracks = info["tracks"]
    assert [t["number"] for t in tracks] == [1, 2, 3]
    assert [t["samples"] for t in tracks] == [3969000, 4542300, 4630500]
    assert [t["length"] for t in tracks] == [90.0, 103.0, 105.0]
    assert [t["frames"] for t in tracks] == [6750, 7725, 7875]
    assert [t["start_lsn"] for t in tracks] == [0, 6750, 14475]
    assert info["mbid"] == cd_drive.mb_discid(1, 3, 22500,
                                              [150, 6900, 14625])
    assert info["discid"] == info["mbid"]


def test_macos_toc_matches_cyanrip_parser_same_disc():
    a = cd_drive.parse_drutil_toc(_MAC_TOC_TEXT)
    b = cd_drive.parse_cyanrip_info(_MAC_TOC_AS_CYANRIP)
    assert a and b
    assert a["tracks"] == b["tracks"]
    assert a["offs"] == b["offs"]
    assert a["leadout"] == b["leadout"]
    assert a["mbid"] == b["mbid"]


def test_darwin_read_toc_empty_tray_or_missing_tool_raises(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    _stub_run(monkeypatch, {})  # stdout 空 → TOC を読めない
    with pytest.raises(cd_drive.CdError):
        cd_drive.read_toc("/dev/disk5")
    _stub_run(monkeypatch, {("drutil", "toc"):
                            FileNotFoundError(2, "no drutil")})
    with pytest.raises(cd_drive.CdError):
        cd_drive.read_toc("/dev/disk5")


def test_darwin_read_samples_aiff_bit_perfect_boundaries(
        tmp_path, monkeypatch):
    import numpy as np
    monkeypatch.setattr(sys, "platform", "darwin")
    t2 = [500, -500, 32767, -32768]
    monkeypatch.setattr(cd_drive, "_VOLUMES",
                        _make_volumes(tmp_path, {
                            "Track 01.aif": _aiff_bytes(_CD_VALUES),
                            "Track 02.aif": _aiff_bytes(t2)}))
    calls = _stub_run(monkeypatch, {})  # diskutil → 空 = パーティション表なし
    got = cd_drive.read_samples("/dev/disk4", 1, timeout=5)
    assert got.dtype == np.float64 and got.shape == (5, 2)
    want = _f32(_CD_VALUES)
    assert np.array_equal(got, want)
    assert want[1, 0] == -1.0            # -32768 → ちょうど -1.0
    assert 0.9999 < want[0, 0] < 1.0    # 32767 は +1.0 を超えない
    got2 = cd_drive.read_samples("/dev/disk5", 2)   # 連番2曲目を読む
    assert np.array_equal(got2, _f32(t2))
    for c in calls:   # 読取は diskutil まで。drutil/cdparanoia 非呼び
        assert "drutil" not in c and "cdparanoia" not in c


def test_darwin_cdda_reader_streams_mounted_aiff(tmp_path, monkeypatch):
    import time

    import numpy as np
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cd_drive, "_VOLUMES",
                        _make_volumes(tmp_path, {
                            "Track 01.aif": _aiff_bytes(_CD_VALUES)}))
    _stub_run(monkeypatch, {})
    r = cd_drive.CddaReader("/dev/disk4", 1)
    assert r._mac is True
    r.start()
    try:
        assert r.wait_frames(3, timeout=10) >= 3
        got_mid = r.get(0, 3)
        deadline = time.monotonic() + 10.0
        while not r.done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert r.done and r.error is None
        want = _f32(_CD_VALUES)
        assert np.array_equal(r.full(), want)
        assert np.array_equal(got_mid, want[:3])
    finally:
        r.cancel()


def test_darwin_read_sowt_mounted_aifc_matches_reader(tmp_path,
                                                      monkeypatch):
    """Phase 3B-4: cddafs 実形式（AIFC+sowt, LE）を read_samples と
    CddaReader のマウント経由経路でも従来と同じ float64 で読める。"""
    import time

    import numpy as np
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cd_drive, "_VOLUMES", _make_volumes(
        tmp_path, {"Track 01.aifc": _aiff_bytes(
            _CD_VALUES, form=b"AIFC", codec=b"sowt", endian="<")}))
    _stub_run(monkeypatch, {})
    want = _f32(_CD_VALUES)
    assert np.array_equal(cd_drive.read_samples("/dev/disk4", 1), want)
    r = cd_drive.CddaReader("/dev/disk4", 1)
    r.start()
    try:
        assert r.wait_frames(3, timeout=10) >= 3
        deadline = time.monotonic() + 10.0
        while not r.done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert r.done and r.error is None
        assert np.array_equal(r.full(), want)
    finally:
        r.cancel()


def test_aiff_parser_boundaries_garbage_and_aifc_are_safe():
    import numpy as np
    want = _f32(_CD_VALUES)
    assert np.array_equal(
        cd_drive.aiff_to_samples(_aiff_bytes(_CD_VALUES)), want)
    # AIFC でも非圧縮コーデック（NONE / twos=BE）は同じサンプル
    for codec in (b"NONE", b"twos"):
        assert np.array_equal(cd_drive.aiff_to_samples(
            _aiff_bytes(_CD_VALUES, form=b"AIFC", codec=codec)), want)
    # sowt は非圧縮リトルエンディアン → LE で組めば同一結果
    assert np.array_equal(cd_drive.aiff_to_samples(
        _aiff_bytes(_CD_VALUES, form=b"AIFC", codec=b"sowt",
                    endian="<")), want)
    for codec in (b"ima4", b"alaw", b"ulaw"):   # 真の圧縮は非対応
        with pytest.raises(cd_drive.CdError):
            cd_drive.aiff_to_samples(
                _aiff_bytes(_CD_VALUES, form=b"AIFC", codec=codec))
    with pytest.raises(cd_drive.CdError):     # 48kHz など形状違い
        cd_drive.aiff_to_samples(_aiff_bytes(_CD_VALUES, rate=48000))
    for bad in (b"", b"JUNK" * 30, b"RIFF" + b"\x00" * 40):
        with pytest.raises(cd_drive.CdError):
            cd_drive.aiff_to_samples(bad)


def test_aifc_sowt_little_endian_boundary_values():
    """Phase 3B-4: cddafs が実Mountする AIFC + codec 'sowt'（非圧縮
    LE int16）を、境界値 0, 1, -1, 32767, -32768 が float64 へ
    正確に変換されることを検証する（BE誤読なら byte-swap で不一致）。"""
    import numpy as np
    edges = (0, 1, -1, 32767, -32768)
    values = [edge for edge in edges for _ in range(2)]  # L,R 同じ値
    data = _aiff_bytes(values, form=b"AIFC", codec=b"sowt",
                       endian="<")
    got = cd_drive.aiff_to_samples(data)
    assert got.shape == (5, cd_drive.CD_CH)
    assert np.array_equal(got, _f32(values))
    # 期待値も独立した固定小数値で確認（float64 で正確に表現される値）
    assert got[0, 0] == 0.0
    assert got[1, 1] == 2 ** -15
    assert got[2, 0] == -(2 ** -15)
    assert got[3, 1] == 1.0 - 2 ** -15    # 32767/32768 → +1.0 手前
    assert got[4, 0] == -1.0              # -32768/32768 → ちょうど -1.0


def test_darwin_missing_track_and_compressed_aifc_error_safe(
        tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(sys, "platform", "darwin")
    ima4 = _aiff_bytes(_CD_VALUES, form=b"AIFC", codec=b"ima4")
    monkeypatch.setattr(cd_drive, "_VOLUMES",
                        _make_volumes(tmp_path, {"Track 01.aifc": ima4}))
    _stub_run(monkeypatch, {})
    with pytest.raises(cd_drive.CdError):
        cd_drive.read_samples("/dev/disk4", 1)
    r = cd_drive.CddaReader("/dev/disk4", 1)
    r.start()
    try:
        deadline = time.monotonic() + 10.0
        while not r.done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert r.done and r.error and "unsupported" in r.error
        with pytest.raises(cd_drive.CdError):
            r.full()
    finally:
        r.cancel()
    with pytest.raises(cd_drive.CdError):     # 存在しないトラック番号
        cd_drive.read_samples("/dev/disk4", 9)


def test_darwin_tray_commands_follow_exit_codes(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    calls = _stub_run(monkeypatch, {
        ("drutil", "tray", "eject"): ("", 0),
        ("drutil", "tray", "close"): ("", 1),
    })
    assert cd_drive.eject_device("/dev/disk4") is True
    assert cd_drive.close_tray("/dev/disk4") is False
    assert calls == [["drutil", "tray", "eject"],
                     ["drutil", "tray", "close"]]
    missing = FileNotFoundError(2, "no drutil")
    _stub_run(monkeypatch, {("drutil", "tray", "eject"): missing,
                            ("drutil", "tray", "close"): missing})
    assert cd_drive.eject_device("/dev/disk4") is False
    assert cd_drive.close_tray("/dev/disk4") is False


def test_linux_cd_paths_never_call_drutil(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    calls = _stub_run(monkeypatch, {})
    assert isinstance(cd_drive.detect_drives(), list)
    assert cd_drive.quick_probe("/dev/definitely-not-a-device") is False
    assert cd_drive.eject_device("/dev/sr0") is True
    assert cd_drive.close_tray("/dev/sr0") is True
    with pytest.raises(cd_drive.CdError):      # 空 stdout → 盘なし扱い
        cd_drive.read_toc("/dev/sr0")
    with pytest.raises(cd_drive.CdError):
        cd_drive.read_samples("/dev/sr0", 1, timeout=5)
    r = cd_drive.CddaReader("/dev/sr0", 2)
    assert r._mac is False
    assert r._cmd[0] == "cdparanoia"
    for c in calls:
        assert "drutil" not in c and "diskutil" not in c
    assert any(c[0] == "eject" for c in calls)        # 既存 eject 経路
    assert any(c[0] == "cyanrip" for c in calls)      # 既存 TOC 経路
    assert any(c[0] == "cdparanoia" for c in calls)   # 既存 read 経路


# ==================================================================
# Phase 3B-5 Step A: macOS CddaReader 実チャンク逐次読取 +
# CDManager served RAM 統合。
# 大きめの read() ごとに sleep するモックファイルで低速 cddafs
# ドライブを模擬し、(1) 全量読取完了を待たずに先頭チャンクが
# 短時間で届く、(2) 完走時に全サンプルが元 PCM と一致、
# (3) 途中 cancel() は残読みを即打ち切る、を検証する。
# ==================================================================

_SLOW_CHUNK = 4410       # _MAC_STREAM_FRAMES 差し替え後の 1 呼出し分
_SLOW_DELAY = 0.05       # 大きめ read() 1 回あたりの遅延秒


class _SlowFile:
    """ファイル代替: 読取バイト数に比例して sleep() する。
    ヘッダ解析の小 read() / seek() は即座で、チャンク逐次読取
    だけが実ドライブのように遅延する。もしヘッダ解析が SSND
    全量を一括 read() すると、max_read_bytes が跳ね上がると
    同時に初回 read() だけで全量分の遅延が発生し即 FAIL する。"""

    def __init__(self, data: bytes, delay: float, big: int = 4096,
                 chunk_bytes: int = _SLOW_CHUNK * 4):
        self._data = data
        self._pos = 0
        self._delay = delay
        self._big = big
        self._chunk_bytes = max(1, int(chunk_bytes))
        self.big_reads = 0
        self.max_read_bytes = 0
        self.total_read_bytes = 0
        self.closed = 0

    def read(self, n=-1):
        if n is None or n < 0:
            n = len(self._data) - self._pos
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        sz = len(chunk)
        self.total_read_bytes += sz
        if sz > self.max_read_bytes:
            self.max_read_bytes = sz
        if sz >= self._big:
            self.big_reads += 1
            units = max(1, (sz + self._chunk_bytes - 1)
                        // self._chunk_bytes)
            time.sleep(self._delay * units)
        return chunk

    def seek(self, pos):
        self._pos = max(0, int(pos))
        return self._pos

    def close(self):
        self.closed += 1

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


def _slow_values(frames: int):
    """決定的な int16 L,R 波形（チャンク境界でも全サンプル検分）。"""
    import numpy as np
    idx = np.arange(frames * 2, dtype=np.int64)
    return ((idx * 7919 + 12345) % 65536 - 32768).astype(np.int16)


def _aiff_np(pcm: bytes, form=b"AIFF", codec=None) -> bytes:
    """numpy で組んだ生 PCM バイト列からの最小 AIFF/AIFC
    （チャンクヘッダは常に big-endian、PCM 本体は生成時の順）。"""
    import struct
    frames = len(pcm) // 4
    comm = struct.pack(">HIH", 2, frames, 16) + _ext80(44100)
    if form == b"AIFC":
        comm += codec or b"NONE"
    chunks = b"COMM" + struct.pack(">I", len(comm)) + comm
    ssnd = b"\x00" * 4 + struct.pack(">I", len(pcm)) + pcm
    chunks += b"SSND" + struct.pack(">I", len(ssnd)) + ssnd
    body = form + chunks
    return b"FORM" + struct.pack(">I", len(body)) + body


def _slow_mount_setup(tmp_path, monkeypatch, aiff: bytes):
    """合成 AIFF を低速ドライブで読む構成（0.1s/chunk・各呼出し
    0.05s 遅延）にして、開始前 CddaReader と開かれたモック一覧を
    返す。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cd_drive, "_MAC_STREAM_FRAMES", _SLOW_CHUNK)
    monkeypatch.setattr(cd_drive, "_VOLUMES", _make_volumes(
        tmp_path, {"Track 01.aif": aiff}))
    _stub_run(monkeypatch, {})           # diskutil → 空パーティション表
    opened: list = []

    def slow_open(path, mode="rb", *args, **kwargs):
        fh = _SlowFile(aiff, _SLOW_DELAY)
        opened.append(fh)
        return fh

    monkeypatch.setattr(cd_drive, "open", slow_open, raising=False)
    r = cd_drive.CddaReader("/dev/disk4", 1)
    assert r._mac is True
    return r, opened


@pytest.mark.parametrize("form,codec,endian", [
    (b"AIFF", None, ">"),               # 従来マウント（big-endian）
    (b"AIFC", b"sowt", "<"),            # cddafs 実測形式（LE）
])
def test_darwin_cdda_reader_slow_drive_first_chunk_fast(
        tmp_path, monkeypatch, form, codec, endian):
    """0.05s 遅延×26 呼出し（全量 ≥1.3s）の低速読取でも、
    AIFF / AIFC-sowt とも先頭チャンク（0.1s分）は 1 秒以内に
    届き、完走後は全サンプルが元 PCM と一致（ビットパーフェクト）。"""
    import numpy as np
    frames = 110250                     # 2.5s 分 = PCM 441,000 B
    vals = _slow_values(frames)
    pcm = vals.astype(endian + "i2").tobytes()
    r, opened = _slow_mount_setup(
        tmp_path, monkeypatch, _aiff_np(pcm, form=form, codec=codec))
    want = vals.astype(np.float64).reshape(-1, 2) / 32768.0
    r.start()
    try:
        t0 = time.monotonic()
        assert r.wait_frames(_SLOW_CHUNK, timeout=1.0) >= _SLOW_CHUNK
        first = time.monotonic() - t0
        assert first < 1.0
        got = r.get(0, _SLOW_CHUNK)
        assert np.array_equal(got, want[:_SLOW_CHUNK])
        deadline = time.monotonic() + 15.0
        while not r.done and time.monotonic() < deadline:
            time.sleep(0.01)
        total = time.monotonic() - t0
        assert r.done and r.error is None
        # 遅延モックが実際に効いている（下限: 26×0.05s）＝
        # 先頭チャンクは全量完了を待たずに届いている証左
        assert total >= 1.0 and first < total / 2
        assert np.array_equal(r.full(), want)
        fh = opened[0]
        assert fh.closed >= 1           # 完走でファイルは閉じる
        assert fh.big_reads == 25       # 25 chunk 逐次のみ（SSND丸読0）
        assert fh.max_read_bytes <= _SLOW_CHUNK * 4
    finally:
        r.cancel()


def test_darwin_cdda_reader_cancel_stops_reads_at_once(
        tmp_path, monkeypatch):
    """読取途中の cancel() はファイルを閉じて残読みを即時打ち
    切る。全量完了（≥51×0.05s≈2.6s）より十分に速く完了し、
    未完データの full() は安全な CdError。"""
    frames = 220500                     # 5.0s 分 → 全量 = 50 chunk 読
    vals = _slow_values(frames)
    pcm = vals.astype("<i2").tobytes()
    r, opened = _slow_mount_setup(
        tmp_path, monkeypatch,
        _aiff_np(pcm, form=b"AIFC", codec=b"sowt"))
    r.start()
    try:
        assert r.wait_frames(_SLOW_CHUNK, timeout=2.0) >= _SLOW_CHUNK
        t0 = time.monotonic()
        r.cancel()
        deadline = t0 + 1.5
        while not r.done and time.monotonic() < deadline:
            time.sleep(0.01)
        stopped = time.monotonic() - t0
        assert r.done
        assert stopped < 0.8            # 全量下限 2.6s に対し即時級
        assert r.error == "cancelled"
        fh = opened[0]
        assert fh.closed >= 1           # 残読みなし = 閉じ済み
        assert fh.big_reads < 10        # 全量 51 呼出しの途中中止
        with pytest.raises(cd_drive.CdError):
            r.full()
    finally:
        r.cancel()


def test_cd_manager_served_ram_integration(tmp_path, monkeypatch):
    """ram_store → served FIFO → samples() はドライブ read_samples
    を経ず RAM をそのまま返す。上限 6 は FIFO、Player LRU
    (ram_lookup) とは統合参照、盤交換（eject / set_disc）で消える。
    """
    import numpy as np
    mgr = cd_drive.CDManager({})
    monkeypatch.setattr(cd_drive, "eject_device", lambda d: True)
    disc = {"discid": "D7", "device": "/dev/sr9",
            "tracks": [{"number": 1, "samples": 88200}]}
    mgr.set_disc(disc)
    arr = np.full((88200, 2), 0.25)
    mgr.ram_store("D7", 1, arr)
    assert mgr.ram_cache("D7", 1) is arr
    assert mgr.samples(cd_drive.local_path("/dev/sr9", "D7", 1)) is arr
    # 上限 6（FIFO: 古い順に退避）
    for n in range(2, 9):
        mgr.ram_store("D7", n, np.zeros((2, 2)))
    assert len(mgr._served) == 6
    assert mgr.ram_cache("D7", 1) is None
    assert mgr.ram_cache("D7", 2) is None
    assert mgr.ram_cache("D7", 8) is not None
    # Player LRU 統合: path 未指定でも現在盤から合成パスで引く
    marker = np.zeros((1, 2))
    seen: list = []

    def ram_lookup(path):
        seen.append(path)
        return marker if path.endswith("/t02.wav") else None

    mgr.ram_lookup = ram_lookup
    assert mgr.ram_cache("D7", 2) is marker
    assert seen == [cd_drive.local_path("/dev/sr9", "D7", 2)]
    assert mgr.samples(cd_drive.local_path("/dev/sr9", "D7", 2)) \
        is marker
    # 盤交換（eject_local 成功）で served クリア
    assert mgr.eject_local() is True
    assert mgr._served == {}
    assert mgr.ram_cache("D7", 8) is None
    # set_disc（差替・クリア）でも同様に落ちる
    mgr.set_disc(disc)
    mgr.ram_store("D7", 3, np.full((4, 2), -0.5))
    mgr.set_disc(None)
    assert mgr._served == {}


def test_cd_manager_served_api_without_init_is_safe():
    """__init__ を bypass したオブジェクト（fixture 等）でも
    _served 未設定で落ちず、ram_store は生成的に動く。"""
    import numpy as np
    bare = object.__new__(cd_drive.CDManager)
    assert bare.ram_cache("DX", 1) is None
    assert bare.track_data_bytes(1) is None
    bare.ram_store("DX", 1, np.zeros((2, 2)))
    assert bare.ram_cache("DX", 1) is not None
    bare._forget_served()
    assert bare.ram_cache("DX", 1) is None


def test_cd_manager_track_data_bytes_and_reader_settings():
    """track_data_bytes は TOC の samples / frames から正確な
    16bit ステレオ長（×4 / ×588×4）、track_reader は
    cd_read_speed / cd_verify を argv に反映する。盤なしは
    CdError。"""
    mgr = cd_drive.CDManager({"cd_read_speed": 8, "cd_verify": False})
    mgr.set_disc({"discid": "D6", "device": "/dev/sr8", "tracks": [
        {"number": 1, "samples": 88200},
        {"number": 2, "frames": 200},
        {"number": 3, "length": 5.0},
    ]})
    assert mgr.track_data_bytes(1) == 88200 * 4
    assert mgr.track_data_bytes(2) == 200 * 588 * 4
    assert mgr.track_data_bytes(3) is None        # 正確長なし
    assert mgr.track_data_bytes(99) is None       # 無いトラック
    r = mgr.track_reader(2)
    assert isinstance(r, cd_drive.CddaReader)
    if sys.platform == "linux":
        cmd = r._cmd
        assert cmd[0] == "cdparanoia"
        assert "-Z" in cmd and "-S" in cmd
        assert cmd[cmd.index("-S") + 1] == "8"
        assert cmd[cmd.index("-d") + 1] == "/dev/sr8"
        assert cmd[cmd.index("-r") + 1] == "2"
    else:
        assert r._mac is True
    keep = cd_drive.CDManager({"cd_verify": True})
    keep.set_disc({"discid": "D6", "device": "/dev/sr8",
                   "tracks": [{"number": 1, "frames": 10}]})
    rv = keep.track_reader(1)
    if sys.platform == "linux":
        assert "-Z" not in rv._cmd and "-S" not in rv._cmd
    empty = cd_drive.CDManager({})
    with pytest.raises(cd_drive.CdError):
        empty.track_reader(1)


def test_aiff_stream_header_skips_ssnd_and_unknown_chunks():
    """回帰テスト: _aiff_stream_header は SSND 本体（全曲 PCM）や
    未知チャンク（ANNO 等）を一切 read() せず、先頭数バイトの
    ヘッダ読取＋seek だけでサンプル先頭へ位置決めする。SSND が
    COMM より前に現れる変則レイアウトでも正しく位置決めする。"""
    import struct

    pcm = _slow_values(4410).astype("<i2").tobytes()
    comm = struct.pack(">HIH", 2, 4410, 16) + _ext80(44100) + b"sowt"
    anno = b"X" * 65536
    ssnd = b"\x00" * 4 + struct.pack(">I", len(pcm)) + pcm

    # パターン 1: 通常の COMM → ANNO(64KB) → SSND
    chunks1 = (b"COMM" + struct.pack(">I", len(comm)) + comm
               + b"ANNO" + struct.pack(">I", len(anno)) + anno
               + b"SSND" + struct.pack(">I", len(ssnd)) + ssnd)
    aiff1 = b"FORM" + struct.pack(">I", 4 + len(chunks1)) + b"AIFC" + chunks1
    fh1 = _SlowFile(aiff1, delay=0.0)
    dtype1, nbytes1 = cd_drive._aiff_stream_header(fh1)
    assert dtype1 == "<i2" and nbytes1 == len(pcm)
    assert fh1.max_read_bytes <= 64
    assert fh1.total_read_bytes < 128
    assert fh1.read(len(pcm)) == pcm

    # パターン 2: 変則の SSND → COMM（SSND を読まず通過し戻る）
    chunks2 = (b"SSND" + struct.pack(">I", len(ssnd)) + ssnd
               + b"COMM" + struct.pack(">I", len(comm)) + comm)
    aiff2 = b"FORM" + struct.pack(">I", 4 + len(chunks2)) + b"AIFC" + chunks2
    fh2 = _SlowFile(aiff2, delay=0.0)
    dtype2, nbytes2 = cd_drive._aiff_stream_header(fh2)
    assert dtype2 == "<i2" and nbytes2 == len(pcm)
    assert fh2.max_read_bytes <= 64
    assert fh2.total_read_bytes < 128
    assert fh2.read(len(pcm)) == pcm


def test_darwin_aiff_root_skips_diskutil_for_single_volume(
        tmp_path, monkeypatch):
    """単一 Audio CD マウント時は diskutil サブプロセスを呼ばず
    即座にボリュームを返す。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cd_drive, "_VOLUMES",
                        _make_volumes(tmp_path, {
                            "Track 01.aif": _aiff_bytes(_CD_VALUES)}))
    calls = _stub_run(monkeypatch, {})
    root = cd_drive._mac_aiff_root("/dev/disk4")
    assert root.endswith("Audio CD")
    assert calls == []


def test_darwin_cdda_reader_offset_seek_and_prefix_stitch_bit_perfect(
        tmp_path, monkeypatch):
    """macOS CddaReader のオフセット直接シーク（start_frame > 0）は
    スキップ区間を一切 read() せず後半だけを読み、続く先頭補完
    （start_frame=0, end_frame=s0）と結合した配列が元 PCM 全量と
    ビット単位で完全一致する。"""
    import numpy as np

    frames = 110250                      # 2.5s = 25 chunks
    s0 = cd_drive.align_cd_frame(44100)  # 1.0s (588 倍数 = 44100)
    vals = _slow_values(frames)
    pcm = vals.astype("<i2").tobytes()
    aiff = _aiff_np(pcm, form=b"AIFC", codec=b"sowt")
    want = vals.astype(np.float64).reshape(-1, 2) / 32768.0

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(cd_drive, "_MAC_STREAM_FRAMES", _SLOW_CHUNK)
    monkeypatch.setattr(cd_drive, "_VOLUMES", _make_volumes(
        tmp_path, {"Track 01.aif": aiff}))
    _stub_run(monkeypatch, {})
    opened: list = []

    def slow_open(path, mode="rb", *args, **kwargs):
        fh = _SlowFile(aiff, delay=0.01)
        opened.append(fh)
        return fh

    monkeypatch.setattr(cd_drive, "open", slow_open, raising=False)

    # 1) 後半 [s0, EOF) を直接シーク読取
    r_tail = cd_drive.CddaReader("/dev/disk4", 1, start_frame=s0)
    r_tail.start()
    try:
        assert r_tail.wait_frames(frames - s0, timeout=10.0) \
            == frames - s0
        deadline = time.monotonic() + 5.0
        while not r_tail.done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert r_tail.done and r_tail.error is None
        tail = r_tail.full()
        assert np.array_equal(tail, want[s0:])
        # 先頭 10 チャンクをスキップし、後半 15 チャンクだけを読んだ
        assert opened[0].big_reads == 15
    finally:
        r_tail.cancel()

    # 2) 先頭 [0, s0) のみを補完読取
    r_head = cd_drive.CddaReader(
        "/dev/disk4", 1, start_frame=0, end_frame=s0)
    r_head.start()
    try:
        assert r_head.wait_frames(s0, timeout=10.0) == s0
        deadline = time.monotonic() + 5.0
        while not r_head.done and time.monotonic() < deadline:
            time.sleep(0.01)
        assert r_head.done and r_head.error is None
        head = r_head.full()
        assert np.array_equal(head, want[:s0])
        assert opened[1].big_reads == 10
    finally:
        r_head.cancel()

    # 3) 結合すると全曲と完全ビット一致
    stitched = np.concatenate([head, tail], axis=0)
    assert np.array_equal(stitched, want)


def test_cd_read_argv_span_format():
    """Linux cdparanoia のオフセット／補完スパン指定が仕様どおり
    （トラック内末尾はハイフン無し、補完は閉区間指定）であること。"""
    s0 = cd_drive.align_cd_frame(90 * 44100)  # 01:30.00
    cmd_full = cd_drive.cd_read_argv("/dev/sr0", 2)
    assert cmd_full[-2] == "2"
    cmd_tail = cd_drive.cd_read_argv("/dev/sr0", 2, start_frame=s0)
    assert cmd_tail[-2] == "2[01:30.00]"
    cmd_head = cd_drive.cd_read_argv(
        "/dev/sr0", 2, start_frame=0, end_frame=s0)
    assert cmd_head[-2] == "2[00:00.00]-2[01:30.00]"


def test_styles_platform_fonts_avoid_missing_family_on_macos(
        monkeypatch):
    """v1.3.0: macOS では Hiragino Sans / SF Mono を先頭に選び、
    Linux では従来の Noto Sans CJK JP / JetBrains Mono 順を維持。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    assert S.ui_font().startswith('"Hiragino Sans"')
    assert S.mono_font().startswith('"SF Mono"')
    assert S.mono_family() == "SF Mono"
    qss_mac = S.global_qss(S.SPECS["100"])
    assert 'font-family: "Hiragino Sans"' in qss_mac
    assert 'font-family: "SF Mono"' in qss_mac

    monkeypatch.setattr(sys, "platform", "linux")
    assert S.ui_font() == S.UI_FONT
    assert S.mono_font() == S.MONO_FONT
    assert S.mono_family() == "JetBrains Mono"


# ---------- Phase 4A: macOS System Capture 結合テスト ---------------

_AVF_NO_VIRT = (
    "[AVFoundation indev @ 0x7f8000001000] AVFoundation video devices:\n"
    "[AVFoundation indev @ 0x7f8000001000] [0] FaceTime HD Camera\n"
    "[AVFoundation indev @ 0x7f8000001000] AVFoundation audio devices:\n"
    "[AVFoundation indev @ 0x7f8000001000] [0] MacBook Pro Microphone\n"
)

_AVF_WITH_BLACKHOLE = (
    "[AVFoundation indev @ 0x7f8000001000] AVFoundation video devices:\n"
    "[AVFoundation indev @ 0x7f8000001000] [0] FaceTime HD Camera\n"
    "[AVFoundation indev @ 0x7f8000001000] AVFoundation audio devices:\n"
    "[AVFoundation indev @ 0x7f8000001000] [0] BlackHole 2ch\n"
    "[AVFoundation indev @ 0x7f8000001000] [1] MacBook Pro Microphone\n"
)


class _DummyAudioDev:
    def __init__(self, desc: str):
        self._desc = desc

    def description(self) -> str:
        return self._desc


def test_darwin_system_capture_no_virtual_device_guide(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Phase 4A: BlackHole 2ch 未導入時は導入ガイドを表示し、
    Capture ON を押しても安全に拒否され Linux コマンドは 0 回。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    capture.invalidate_cache()
    calls: list[list[str]] = []

    def fake_run(args, timeout=5.0):
        calls.append(list(args))
        return _AVF_NO_VIRT

    monkeypatch.setattr(capture, "_run", fake_run)

    class _FakeMediaDevices:
        @staticmethod
        def audioOutputs():
            return [_DummyAudioDev("MacBook Pro Speakers")]

    monkeypatch.setattr(QtMultimedia, "QMediaDevices", _FakeMediaDevices)

    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.show_view("capture")
    qtbot.waitUntil(lambda: not w._cap_poll_busy, timeout=3000)
    assert w._view == "capture"
    assert w.stack.currentIndex() == 4
    pg = w.capturePage
    assert pg._mac_mode is True
    assert pg.tree.isHidden() is True
    assert pg.btnDaemon.isHidden() is True
    assert pg.btnRoute.isHidden() is True
    assert "brew install blackhole-2ch" in pg.lblGuide.text()
    assert "BlackHole 2ch not detected" in pg.lblSink.text()

    # 仮想入力が無い状態で Capture ON を押しても起動しない
    pg.btnSink.setChecked(True)
    assert w.cap_engine.active is False
    assert pg.btnSink.isChecked() is False

    linux_cmds = [a for a in calls
                  if a and a[0] in ("pactl", "pw-metadata", "systemctl")]
    assert linux_cmds == []
    w._shutdown_seq = True


def test_darwin_system_capture_start_stop_and_loopback_guard(
        demo_settings, demo_db, qtbot, monkeypatch):
    """Phase 4A: BlackHole 2ch 検出時のルーティングガイド・物理 DAC
    解決（仮想デバイス除外＝ループバック防止）・Capture ON/OFF・
    設定保存・Linux 専用コマンド非呼び出しを一貫検証。"""
    monkeypatch.setattr(sys, "platform", "darwin")
    capture.invalidate_cache()
    calls: list[list[str]] = []

    def fake_run(args, timeout=5.0):
        calls.append(list(args))
        return _AVF_WITH_BLACKHOLE

    monkeypatch.setattr(capture, "_run", fake_run)
    outputs = [_DummyAudioDev("BlackHole 2ch"),
               _DummyAudioDev("ADI-2/4 Pro SE")]

    class _FakeMediaDevices:
        @staticmethod
        def audioOutputs():
            return list(outputs)

    monkeypatch.setattr(QtMultimedia, "QMediaDevices", _FakeMediaDevices)

    w = _make_win(demo_settings, demo_db, qtbot, monkeypatch)
    w.show_view("capture")
    pg = w.capturePage
    qtbot.waitUntil(
        lambda: not w._cap_poll_busy and "Media Players" in pg.lblGuide.text(),
        timeout=3000)
    assert "Media Players" in pg.lblGuide.text()
    assert "BlackHole 2ch" in pg.lblGuide.text()
    assert pg.selected_mac_input() == "BlackHole 2ch"
    # 仮想デバイスは出力先から必ず除外される
    assert w._capture_output_desc() == "ADI-2/4 Pro SE"

    # 仮想デバイスしか無い場合は空文字を返してハウリング防止
    outputs[:] = [_DummyAudioDev("BlackHole 2ch")]
    assert w._capture_output_desc() == ""
    outputs[:] = [_DummyAudioDev("BlackHole 2ch"),
                  _DummyAudioDev("ADI-2/4 Pro SE")]

    # Capture ON → ffmpeg avfoundation 起動 → OFF で確実停止
    monkeypatch.setattr(w.cap_sink_host, "open", lambda *a, **k: True)
    monkeypatch.setattr(w.cap_sink_host, "request_close", lambda: True)
    spawned: list = []

    class _FakeProc:
        def __init__(self, argv):
            self.argv = list(argv)
            self.pid = 4242
            self.terminated = False
            self._ev = threading.Event()
            ev = self._ev

            class _Stdout:
                def read(self, n):
                    ev.wait(2.0)
                    return b""

                def close(self):
                    ev.set()

            self.stdout = _Stdout()

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True
            self._ev.set()

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True
            self._ev.set()

    def fake_popen(args, **kwargs):
        p = _FakeProc(args)
        spawned.append((args, kwargs, p))
        return p

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    pg.btnSink.setChecked(True)
    assert w.cap_engine.active is True
    assert len(spawned) == 1
    argv, kw, proc = spawned[0]
    assert argv == capture.mac_capture_argv("0", 48000)
    assert "env" not in kw or "PULSE_SOURCE" not in kw.get("env", {})
    assert w.settings.get("mac_capture_input") == "BlackHole 2ch"

    # Pure Direct 切替時はエンジン停止と同時に Capture ボタン表示も OFF へ同期
    w._set_mode("pure")
    assert w.cap_engine.active is False
    assert pg.btnSink.isChecked() is False
    assert pg.btnSink.text() == "Capture OFF"
    assert proc.terminated is True

    # Desktop モードへ戻して再起動 → 手動 OFF で確実停止
    w._set_mode("desktop")
    pg.btnSink.setChecked(True)
    assert w.cap_engine.active is True
    assert len(spawned) == 2
    proc2 = spawned[1][2]
    pg.btnSink.setChecked(False)
    assert w.cap_engine.active is False
    assert proc2.terminated is True

    linux_cmds = [a for a in calls
                  if a and a[0] in ("pactl", "pw-metadata", "systemctl")]
    assert linux_cmds == []
    w._shutdown_seq = True
