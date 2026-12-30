"""Unit tests for pure_player.core.updater and pure_player.core.runtime."""
from __future__ import annotations

import hashlib
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from pure_player.core import runtime, updater


class _FakeResponse:
    def __init__(self, status_code=200, *, json_data=None, body=b"",
                 headers=None):
        self.status_code = status_code
        self._json = json_data
        self._body = body
        self.headers = dict(headers or {})
        self.closed = False

    def json(self):
        return self._json

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


class _FakeSession:
    def __init__(self, routes: dict[str, _FakeResponse]):
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, headers=None, **_kwargs):
        self.calls.append((url, dict(headers or {})))
        if url not in self.routes:
            return _FakeResponse(404)
        return self.routes[url]


def test_compare_semver_ordering():
    assert updater.compare_semver("1.8.0", "1.7.1") > 0
    assert updater.compare_semver("v1.8.0", "1.8.0") == 0
    assert updater.compare_semver("1.7.1", "1.8.0") < 0
    assert updater.compare_semver("1.5.1a", "1.5.1") > 0
    assert updater.compare_semver("1.8.0", "1.8.0-rc1") > 0
    assert updater.compare_semver("2.0.0", "1.99.9") > 0


def test_select_mac_zip_asset_picks_arch_and_skips_dmg_and_blockmap():
    assets = [
        {"name": "Pure-Player-1.8.0-arm64.dmg", "browser_download_url": "https://x/a.dmg"},
        {"name": "Pure-Player-1.8.0-arm64.zip.blockmap", "browser_download_url": "https://x/b"},
        {"name": "Pure-Player-1.8.0-arm64.zip", "browser_download_url": "https://x/arm64.zip"},
        {"name": "Pure-Player-1.8.0-x64.zip", "browser_download_url": "https://x/x64.zip"},
        {"name": "SHA256SUMS.txt", "browser_download_url": "https://x/sums"},
    ]
    assert updater.select_mac_zip_asset(assets, "arm64")["name"].endswith("-arm64.zip")
    assert updater.select_mac_zip_asset(assets, "x64")["name"].endswith("-x64.zip")

    univ = [{"name": "Pure-Player-1.8.0-universal.zip", "browser_download_url": "https://x/u.zip"}]
    assert updater.select_mac_zip_asset(univ, "x64")["name"].endswith("universal.zip")


def test_check_github_release_update_available_and_token():
    url = f"https://api.github.com/repos/{updater.GITHUB_REPO}/releases/latest"
    sess = _FakeSession({
        url: _FakeResponse(200, json_data={
            "tag_name": "v1.9.0",
            "published_at": "2026-12-31T00:00:00Z",
            "html_url": "https://github.com/rareln/pure_player/releases/tag/v1.9.0",
            "body": "Release notes",
            "assets": [
                {
                    "name": "Pure-Player-1.9.0-arm64.zip",
                    "browser_download_url": "https://github.com/dl/arm64.zip",
                    "url": "https://api.github.com/repos/rareln/pure_player/releases/assets/101",
                    "size": 123456,
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/dl/SHA256SUMS.txt",
                    "url": "https://api.github.com/repos/rareln/pure_player/releases/assets/102",
                    "size": 128,
                },
            ],
        }),
    })
    res = updater.check_github_release(
        current_version="1.8.0", target_arch="arm64", token="secret-tok", session=sess
    )
    assert res.success is True
    assert res.has_release is True
    assert res.has_update is True
    assert res.latest_tag == "v1.9.0"
    assert res.asset is not None and res.asset.name == "Pure-Player-1.9.0-arm64.zip"
    assert res.checksum_asset is not None and res.checksum_asset.name == "SHA256SUMS.txt"
    assert sess.calls[0][1].get("Authorization") == "Bearer secret-tok"


def test_check_github_release_404_graceful():
    sess = _FakeSession({})
    res = updater.check_github_release(current_version="1.8.0", token="", session=sess)
    assert res.success is True
    assert res.has_release is False
    assert res.has_update is False
    assert "PURE_PLAYER_GITHUB_TOKEN" in res.message


def test_download_and_prepare_verifies_sha256_and_protects_token_on_redirect():
    payload = b"PK\x03\x04fake-zip-payload"
    digest = hashlib.sha256(payload).hexdigest()
    sums_body = f"{digest}  Pure-Player-1.9.0-arm64.zip\n".encode()

    asset = updater.ReleaseAsset(
        name="Pure-Player-1.9.0-arm64.zip",
        download_url="https://github.com/dl/arm64.zip",
        api_url="https://api.github.com/repos/rareln/pure_player/releases/assets/101",
        size=len(payload),
    )
    sums = updater.ReleaseAsset(
        name="SHA256SUMS.txt",
        download_url="https://github.com/dl/SHA256SUMS.txt",
        api_url="https://api.github.com/repos/rareln/pure_player/releases/assets/102",
        size=len(sums_body),
    )
    s3_zip = "https://objects.githubusercontent.com/signed-zip"
    s3_sums = "https://objects.githubusercontent.com/signed-sums"
    sess = _FakeSession({
        asset.api_url: _FakeResponse(302, headers={"location": s3_zip}),
        s3_zip: _FakeResponse(200, body=payload, headers={"content-length": str(len(payload))}),
        sums.api_url: _FakeResponse(302, headers={"location": s3_sums}),
        s3_sums: _FakeResponse(200, body=sums_body, headers={"content-length": str(len(sums_body))}),
    })
    progress_hits: list[tuple[int, int]] = []
    prep = updater.download_and_prepare_github_update(
        asset,
        checksum_asset=sums,
        target_app="/Applications/Pure Player.app",
        token="priv-token",
        on_progress=lambda r, t: progress_hits.append((r, t)),
        session=sess,
    )
    try:
        assert progress_hits and progress_hits[-1] == (len(payload), len(payload))
        helper = Path(prep.helper_script)
        assert helper.is_file()
        assert helper.stat().st_mode & stat.S_IXUSR
        if shutil.which("bash"):
            assert subprocess.run(["bash", "-n", str(helper)]).returncode == 0
        # Authorization must NEVER be forwarded to the redirected S3 host
        s3_calls = [hdrs for u, hdrs in sess.calls if u.startswith("https://objects.")]
        assert len(s3_calls) == 2
        assert all("Authorization" not in h for h in s3_calls)
    finally:
        shutil.rmtree(prep.work_dir, ignore_errors=True)


def test_download_and_prepare_rejects_bad_sha256_and_cleans_up():
    payload = b"PK\x03\x04corrupted"
    sums_body = b"0000000000000000000000000000000000000000000000000000000000000000  Pure-Player-1.9.0-arm64.zip\n"
    asset = updater.ReleaseAsset(
        name="Pure-Player-1.9.0-arm64.zip",
        download_url="https://github.com/dl/arm64.zip",
        api_url="",
        size=len(payload),
    )
    sums = updater.ReleaseAsset(
        name="SHA256SUMS.txt",
        download_url="https://github.com/dl/SHA256SUMS.txt",
        api_url="",
        size=len(sums_body),
    )
    sess = _FakeSession({
        asset.download_url: _FakeResponse(200, body=payload),
        sums.download_url: _FakeResponse(200, body=sums_body),
    })
    with pytest.raises(RuntimeError, match="SHA-256"):
        updater.download_and_prepare_github_update(
            asset, checksum_asset=sums, token="", session=sess
        )


def test_validate_repo_path_checks_update_script(tmp_path):
    assert updater.validate_repo_path("") == (True, "")
    ok, msg = updater.validate_repo_path(str(tmp_path))
    assert ok is False and "update-mac.sh" in msg
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "update-mac.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    ok2, resolved = updater.validate_repo_path(str(tmp_path))
    assert ok2 is True and resolved == str(tmp_path)


def test_runtime_helpers_dev_and_frozen(tmp_path, monkeypatch):
    # Dev mode resolves native path inside repo
    p = runtime.native_binary_path("libcoreaudio_bridge.dylib")
    assert p.name == "libcoreaudio_bridge.dylib"
    assert runtime.asset_path("pure_player.png").name == "pure_player.png"

    # Frozen mode resolves inside _MEIPASS first
    fake_native = tmp_path / "pure_player" / "core" / "backends" / "native"
    fake_native.mkdir(parents=True)
    bin_file = fake_native / "pure-audio-engine"
    bin_file.write_bytes(b"ELF")
    monkeypatch.setattr(runtime, "is_frozen", lambda: True)
    monkeypatch.setattr(runtime, "meipass", lambda: tmp_path)
    assert runtime.native_binary_path("pure-audio-engine") == bin_file
    assert "ffmpeg" in runtime.ffmpeg_missing_message("FLAC再生")


@pytest.mark.usefixtures("qapp")
def test_update_blink_gear_auto_opens_update_tab_and_respects_silence(
    demo_settings, demo_db, qtbot, monkeypatch, tmp_path
):
    """v1.8.0 GUI E2E: update detection blinks gear amber, pauses timer in
    Pure Silence (steady amber, 0 wakeups/s), gear click auto-opens the
    Update tab blinking amber, and JA/EN keeps zero scrollbar."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QScrollArea

    from pure_player.core import cd_drive
    from pure_player.ui.main_window import MainWindow
    from pure_player.ui.settings_dialog import SettingsDialog

    monkeypatch.setattr(cd_drive, "detect_drives", lambda: [])
    monkeypatch.setattr(cd_drive, "quick_probe", lambda dev: False)

    win = MainWindow(demo_settings, demo_db, demo_settings.get("music_root"))
    qtbot.addWidget(win)
    win.show()
    qtbot.waitUntil(lambda: not getattr(win, "_scanning", False), timeout=20000)

    # 1. Simulate startup update check finding a newer release
    res_new = updater.ReleaseCheckResult(
        success=True,
        current_version="1.8.0",
        has_release=True,
        has_update=True,
        latest_version="1.9.0",
        latest_tag="v1.9.0",
        release_url="https://github.com/rareln/pure_player/releases/tag/v1.9.0",
        asset=updater.ReleaseAsset(
            name="Pure-Player-1.9.0-arm64.zip",
            download_url="https://github.com/dl/arm64.zip",
            api_url="",
            size=50 * 1048576,
        ),
    )
    win._on_startup_update_checked(res_new)
    assert win.header.has_update is True
    assert win.header.btnSettings.property("updateGlow") == "bright"
    assert win.header._upd_timer.isActive() is True

    # Toggle blink tick once -> switches to dim
    win.header._tick_update_blink()
    assert win.header.btnSettings.property("updateGlow") == "dim"

    # 2. Pure Silence pauses timer (0 wakeups/s) while keeping steady amber
    win.header.set_update_blink_paused(True)
    assert win.header._upd_timer.isActive() is False
    assert win.header.btnSettings.property("updateGlow") == "bright"
    win.header.set_update_blink_paused(False)
    assert win.header._upd_timer.isActive() is True

    # 3. Clicking gear auto-opens Settings on the Update tab with amber blink
    qtbot.mouseClick(win.header.btnSettings, Qt.MouseButton.LeftButton)
    dlg = win.findChild(SettingsDialog, "settingsDialog")
    assert dlg is not None
    qtbot.wait(50)
    assert dlg.tabs.currentIndex() == SettingsDialog.TAB_UPDATE
    assert dlg._tab_bar._glow_active is True
    assert dlg._upd_blink_timer.isActive() is True
    assert "v1.9.0" in dlg.lblUpdateResult.text()

    # Zero vertical scrollbar on Update tab across JA & EN and fixed size
    orig_size = dlg.size()
    sa = dlg.tabs.widget(SettingsDialog.TAB_UPDATE)
    assert isinstance(sa, QScrollArea)
    assert sa.verticalScrollBar().maximum() == 0
    dlg.rbLangEn.click()
    qtbot.wait(30)
    assert dlg.size() == orig_size
    assert sa.verticalScrollBar().maximum() == 0
    dlg.rbLangJa.click()
    qtbot.wait(30)
    assert dlg.size() == orig_size

    # 4. Save valid local repo path persists to settings
    fake_repo = tmp_path / "repo"
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "scripts" / "update-mac.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    dlg.txtUpdateRepo.setText(str(fake_repo))
    dlg._save_update_repo()
    assert win.settings.get("updater_repo_path") == str(fake_repo)

    # 5. Up-to-date result clears both gear and Update tab glow
    res_same = updater.ReleaseCheckResult(
        success=True,
        current_version="1.8.0",
        has_release=True,
        has_update=False,
        latest_version="1.8.0",
        latest_tag="v1.8.0",
    )
    dlg.apply_update_check_result(res_same)
    assert win.header.has_update is False
    assert win.header.btnSettings.property("updateGlow") == ""
    assert dlg._tab_bar._glow_active is False
    assert dlg._upd_blink_timer.isActive() is False
    dlg.close()

