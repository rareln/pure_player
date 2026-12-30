"""Lightweight tests for scripts/capture_audit.py (no Qt, no app
launch): argument parsing, view/env resolution, summary JSON,
error handling.  The app-launch layer is exercised with an
injectable fake launcher instead of a real subprocess."""
from __future__ import annotations

import importlib.util
import json
import struct
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    path = ROOT / "scripts" / "capture_audit.py"
    spec = importlib.util.spec_from_file_location("capture_audit",
                                                 path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ca = _load_script()


# ----------------------------------------------------------------
# argument parsing

def test_defaults_when_no_args():
    ns = ca.parse_args([])
    assert ns.views == ca.DEFAULT_VIEWS
    assert ns.scales == [100]
    assert ns.out_dir == str(ca.DEFAULT_OUT)
    assert ns.timeout == 30
    assert ns.offscreen is False


def test_custom_lists_and_flags():
    ns = ca.parse_args(["--views", "albums, cover , eq_graphic",
                        "--scales", "100,200",
                        "--out-dir", "/tmp/audit-out",
                        "--timeout", "12", "--offscreen"])
    assert ns.views == ["albums", "cover", "eq_graphic"]
    assert ns.scales == [100, 200]
    assert ns.out_dir == "/tmp/audit-out"
    assert ns.timeout == 12
    assert ns.offscreen is True


def test_rejects_unknown_view_scale_and_short_timeout():
    with pytest.raises(SystemExit):
        ca.parse_args(["--views", "albums,bogus"])
    with pytest.raises(SystemExit):
        ca.parse_args(["--scales", "120"])
    with pytest.raises(SystemExit):
        ca.parse_args(["--scales", "abc"])
    with pytest.raises(SystemExit):
        ca.parse_args(["--timeout", "2"])


# ----------------------------------------------------------------
# target / env resolution

def test_build_targets_product_and_order():
    t = ca.build_targets(["albums", "cover"], [100, 200])
    assert [(x["view"], x["scale"]) for x in t] == [
        ("albums", 100), ("cover", 100),
        ("albums", 200), ("cover", 200),
    ]


def test_image_naming_and_env_per_view(tmp_path):
    png = tmp_path / "cover_scale150.png"
    env = ca.target_env({}, "cover", png)
    assert env["PP_GRAB"] == str(png)
    assert env["PP_VIEW"] == "cover"
    assert "PP_EQ" not in env and "PP_QUEUE" not in env

    env = ca.target_env({}, "albums", png)
    assert "PP_VIEW" not in env and "PP_QUEUE" not in env
    env = ca.target_env({}, "queue", png)
    assert env["PP_QUEUE"] == "1" and "PP_VIEW" not in env

    env = ca.target_env({}, "eq_param", png)
    assert env["PP_VIEW"] == "eq" and env["PP_EQ"] == "parametric"
    env = ca.target_env({}, "eq_graphic", png)
    assert env["PP_VIEW"] == "eq" and env["PP_EQ"] == "graphic"

    assert "PP_GRAB_MS" not in ca.target_env({}, "cd", png)
    assert ca.target_env({}, "radio", png)["PP_GRAB_MS"] == "6000"


def test_qt_env_offscreen_and_xcb_display_default(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    env = ca.qt_env(True)
    assert env["QT_QPA_PLATFORM"] == "offscreen"

    env = ca.qt_env(False)
    assert env["QT_QPA_PLATFORM"] == "xcb"
    assert env["DISPLAY"] == ":0"
    monkeypatch.setenv("DISPLAY", ":1.5")
    assert ca.qt_env(False)["DISPLAY"] == ":1.5"


# ----------------------------------------------------------------
# PNG validity + warning extraction

def _png(tmp_path, name="x.png", w=2048, h=1152):
    data = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\r" + b"IHDR"
    data += struct.pack(">II", w, h) + b"\x00" * 5
    p = tmp_path / name
    p.write_bytes(data)
    return p


def test_png_size_reads_ihdr_and_rejects_bad(tmp_path):
    assert ca.png_size(_png(tmp_path)) == "2048x1152"
    assert ca.png_size(tmp_path / "missing.png") is None
    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    assert ca.png_size(empty) is None
    junk = tmp_path / "junk.png"
    junk.write_bytes(b"not a png at all, but long enough bytes..")
    assert ca.png_size(junk) is None
    zero = _png(tmp_path, "zero.png", w=0, h=1152)
    assert ca.png_size(zero) is None


def test_extract_warnings_filters_and_caps():
    err = ("Traceback (most recent call last):\n"
           "qt.qpa.xcb: could not connect to display\n"
           "some normal startup chatter\n"
           "QObject::connect: no such signal\n"
           + "warning: filler\n" * 60)
    kept = ca.extract_warnings(err)
    assert any(t.startswith("Traceback") for t in kept)
    assert any("qt.qpa.xcb" in t for t in kept)
    assert any("QObject::connect" in t for t in kept)
    assert not any("normal startup chatter" in t for t in kept)
    assert len(kept) <= ca.MAX_WARNINGS


# ----------------------------------------------------------------
# capture_one + summary/exit-code behaviour

def _write_fake_png(cmd, env, timeout):
    Path(env["PP_GRAB"]).write_bytes(b"\x89PNG\r\n\x1a\n")
    Path(env["PP_GRAB"]).write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        + struct.pack(">II", 2048, 1152) + b"\x00" * 5)
    return 0, "", ""


def test_capture_one_success_fields(tmp_path):
    entry = ca.capture_one({"view": "cover", "scale": 100},
                           tmp_path, {}, 30, run=_write_fake_png)
    assert entry["status"] == "ok"
    assert entry["view"] == "cover" and entry["scale"] == 100
    assert entry["image_path"] == str(tmp_path / "cover_scale100.png")
    assert entry["image_size"] == "2048x1152"
    assert entry["return_code"] == 0
    assert entry["elapsed_sec"] >= 0
    assert entry["stderr_warnings"] == []


def _fail_fake(cmd, env, timeout):
    return 1, "", ("Traceback (most recent call last):\n"
                   "RuntimeError: boom\n")


def test_capture_one_zero_byte_png_is_failed(tmp_path):
    def fake(cmd, env, timeout):
        Path(env["PP_GRAB"]).write_bytes(b"")
        return 0, "", ""

    entry = ca.capture_one({"view": "radio", "scale": 200},
                           tmp_path, {}, 30, run=fake)
    assert entry["status"] == "failed"
    assert entry["image_size"] is None
    assert any("PNG" in t for t in entry["stderr_warnings"])


def test_capture_one_timeout_notes_failure(tmp_path):
    def fake(cmd, env, timeout):
        return -1, "", "audit: timed out after 30s"

    entry = ca.capture_one({"view": "cd", "scale": 100},
                           tmp_path, {}, 30, run=fake)
    assert entry["status"] == "failed"
    assert entry["return_code"] == -1
    assert any("timed out" in t for t in entry["stderr_warnings"])


def test_run_all_ok_writes_summary_and_exits_zero(tmp_path,
                                                  monkeypatch):
    monkeypatch.setattr(ca, "run_command", _write_fake_png)
    code = ca.run(["--views", "albums,cover", "--scales", "100",
                   "--out-dir", str(tmp_path), "--offscreen"])
    assert code == 0
    summary = json.loads(
        (tmp_path / "audit_summary.json").read_text("utf-8"))
    assert summary["total"] == 2 and summary["ok"] == 2
    assert summary["failed"] == 0
    assert summary["platform"] == "offscreen"
    assert summary["offscreen"] is True
    assert "--demo" in summary["app_cmd"]
    assert summary["generated_at"]
    views = [t["view"] for t in summary["targets"]]
    assert views == ["albums", "cover"]
    for t in summary["targets"]:
        assert t["status"] == "ok"
        assert t["image_size"] == "2048x1152"
        assert Path(t["image_path"]).name in (
            "albums_scale100.png", "cover_scale100.png")
        for key in ("view", "scale", "image_path", "image_size",
                    "return_code", "elapsed_sec", "stderr_warnings",
                    "status"):
            assert key in t


def test_run_one_failure_continues_rest_and_exits_nonzero(
        tmp_path, monkeypatch):
    calls = []

    def fake(cmd, env, timeout):
        calls.append(env.get("PP_VIEW"))
        if env.get("PP_VIEW") == "cover":
            return _fail_fake(cmd, env, timeout)
        return _write_fake_png(cmd, env, timeout)

    monkeypatch.setattr(ca, "run_command", fake)
    code = ca.run(["--views", "albums,cover,cd", "--scales", "100",
                   "--out-dir", str(tmp_path), "--offscreen"])
    assert code == 1
    # all targets ran despite the middle failure
    assert calls == [None, "cover", "cd"]
    summary = json.loads(
        (tmp_path / "audit_summary.json").read_text("utf-8"))
    assert (summary["total"], summary["ok"], summary["failed"]) \
        == (3, 2, 1)
    bad = [t for t in summary["targets"] if t["status"] == "failed"]
    assert len(bad) == 1 and bad[0]["view"] == "cover"
    assert any("Traceback" in t for t in bad[0]["stderr_warnings"])
    assert any("exited with code 1" in t
               for t in bad[0]["stderr_warnings"])
