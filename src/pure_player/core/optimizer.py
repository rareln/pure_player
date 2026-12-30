"""SysOptimizer: SCHED_FIFO, mlock, baloo suspend (measured limits in
AGENTS.md Step 0-②: rtprio=0 / memlock 8 MiB → gracefully degrade and
report).  All calls are user-space; the privileged part is only
*proposed* by scripts/setup_optimizer.sh.

batch2: the ctypes paths are declared ONCE with correct argtypes and
use_errno, the thread id comes from os.gettid() (the previous
syscall(186) is x86-only — wrong number on aarch64/macOS: this
project must stay Linux+macOS clean), and a requested priority above
the soft rtprio limit is CLAMPED instead of failing with EPERM."""
from __future__ import annotations

import ctypes
import os
import resource
import subprocess
import sys
import threading

SCHED_FIFO = 1

_libc = None


def _libc_c():
    """Cached libc with errno capture and explicit prototypes —
    an undeclared argtypes mangles c_void_p handles to int32 on
    x86-64 (mlock silently pinning the wrong address)."""
    global _libc
    if _libc is None:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.mlock.restype = ctypes.c_int
        libc.munlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        libc.munlock.restype = ctypes.c_int
        if sys.platform.startswith("linux"):
            libc.sched_setscheduler.argtypes = [
                ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
            libc.sched_setscheduler.restype = ctypes.c_int
        _libc = libc
    return _libc


def get_tid() -> int:
    """Kernel thread id of the CALLING thread (what sched_setscheduler
    needs).  batch2: os.gettid() does not exist on every CPython
    build (this 3.12-Clang wheel lacks it); threading.get_native_id()
    is the portable, standard-library source of the SAME kernel tid —
    the previous raw syscall(186) was x86-only anyway."""
    try:
        return os.gettid()            # newer CPythons (Linux)
    except (AttributeError, ValueError):
        return threading.get_native_id()


def try_realtime(priority: int = 80) -> tuple[bool, str]:
    """SCHED_FIFO for the *calling* (playback) thread."""
    if not sys.platform.startswith("linux"):
        return False, "SCHED_FIFO は Linux のみ対応"
    libc = _libc_c()
    soft, _hard = resource.getrlimit(resource.RLIMIT_RTPRIO)
    if soft == 0:
        # measured (Step 0-②): unconfigured sessions keep rtprio=0 →
        # do not even attempt; the UI maps this exact message to the
        # "OS 権限未設定" badge.
        return False, ("rtprio 未設定（scripts/setup_optimizer.sh を "
                       "実行してください）")
    if priority > soft:
        # batch2: requesting 80 with a soft limit of 1 used to fail
        # EPERM (the optimizer stayed off).  Clamp to what the
        # session actually allows — still real-time, still honest
        # (the message reports the effective priority).
        priority = int(soft)

    class SchedParam(ctypes.Structure):
        _fields_ = [("sched_priority", ctypes.c_int)]

    p = SchedParam(priority)
    rc = libc.sched_setscheduler(get_tid(), SCHED_FIFO,
                                ctypes.byref(p))
    if rc == 0:
        return True, f"SCHED_FIFO prio {priority}"
    errno = ctypes.get_errno()
    return False, f"SCHED_FIFO 失敗 (errno {errno})"


def try_mlock(samples, attempts: bool = True) -> tuple[bool, str]:
    """Pin an RAM-resident buffer in physical memory."""
    if not attempts:
        return False, "off"
    libc = _libc_c()
    nbytes = int(samples.nbytes)
    if libc.mlock(ctypes.c_void_p(samples.ctypes.data),
                  ctypes.c_size_t(nbytes)) == 0:
        return True, f"mlock {nbytes // 1024} KiB"
    soft, _ = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    return False, (f"memlock 上限 {soft // 1024} KiB 不足 "
                   "（setup_optimizer.sh 参照）")


def unlock(samples) -> None:
    _libc_c().munlock(ctypes.c_void_p(samples.ctypes.data),
                      ctypes.c_size_t(samples.nbytes))


def baloo(suspend: bool) -> str:
    """KDE file indexer on/off during playback (baloo may be disabled:
    measured 'Baloo is currently disabled' → ignore output silently)."""
    cmd = ["balooctl6", "suspend" if suspend else "resume"]
    try:
        subprocess.run(cmd, capture_output=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return "n/a"
    return "suspended" if suspend else "resumed"


def baloo_status() -> str:
    try:
        out = subprocess.run(["balooctl6", "status"],
                             capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    first = out.splitlines()[0] if out.splitlines() else ""
    return "disabled" if "disabled" in first.lower() else first


def _rl_rtprio() -> tuple[int, int]:
    """RLIMIT_RTPRIO does not exist on macOS — return (0, 0) so the
    badges/UI degrade instead of crashing (macOS uses CoreAudio
    realtime directly; the optimizer RT path is Linux-only)."""
    try:
        return resource.getrlimit(resource.RLIMIT_RTPRIO)
    except (AttributeError, ValueError):
        return 0, 0


def rtprio_available() -> bool:
    soft, _ = _rl_rtprio()
    return soft > 0


def rtprio_limit() -> int:
    """Soft RLIMIT_RTPRIO (0 = unset; round 46 shows the real value
    in the SysOptimizer status badges)."""
    soft, _ = _rl_rtprio()
    return soft


def memlock_kb() -> int:
    soft, _ = resource.getrlimit(resource.RLIMIT_MEMLOCK)
    return -1 if soft == resource.RLIM_INFINITY else soft // 1024


def try_macos_realtime_hint() -> tuple[bool, str]:
    """v1.5.0: apply macOS thread QoS (QOS_CLASS_USER_INTERACTIVE) via the
    native CoreAudio bridge when available.  Safe no-op off macOS."""
    if sys.platform != "darwin":
        return False, "macOS のみ対応"
    try:
        from pure_player.core.backends import coreaudio_output as ca
        b = ca.load_bridge()
        if b is None:
            return False, "CoreAudio ブリッジ未ロード"
        rc = b.set_thread_qos()
        if rc == ca.CA_OK:
            return True, "QOS_CLASS_USER_INTERACTIVE"
        return False, f"QoS 設定失敗 ({rc})"
    except Exception as exc:
        return False, str(exc)


def is_macos_iokit_sleep_active() -> bool:
    """v1.6.0: True when CoreAudio bridge / isolated engine already holds
    native IOKit IOPMAssertion sleep suppression (no caffeinate fork needed).
    Check the isolated engine singleton first so opening Settings never
    triggers an unnecessary dlopen() of libcoreaudio_bridge.dylib."""
    if sys.platform != "darwin":
        return False
    try:
        from pure_player.core.backends import engine_client as ec
        if ec._ENGINE_SINGLETON is not None and \
                ec._ENGINE_SINGLETON.iokit_sleep_asserted:
            return True
    except Exception:
        pass
    try:
        from pure_player.core.backends import coreaudio_output as ca
        if ca._BRIDGE is not None and ca._BRIDGE.is_iokit_sleep_asserted():
            return True
    except Exception:
        pass
    return False


_MAC_NOISE_PROCS = (
    ("mds_stores", "Spotlight Indexer"),
    ("backupd", "Time Machine"),
    ("photoanalysisd", "Photos Analysis"),
    ("bird", "iCloud Drive Sync"),
    ("cloudd", "iCloud Daemon"),
)


def macos_background_noise_probes() -> list[tuple[str, str]]:
    """Lightweight check for macOS background daemons that can cause CPU/SSD
    spikes during audiophile playback.  Read-only diagnostic; empty off macOS."""
    if sys.platform != "darwin":
        return []
    try:
        res = subprocess.run(
            ["ps", "-eo", "pcpu=,comm="],
            capture_output=True, text=True, timeout=2)
        lines = (res.stdout or "").splitlines()
    except (OSError, subprocess.TimeoutExpired):
        return []
    active: dict[str, float] = {}
    for ln in lines:
        parts = ln.strip().split(None, 1)
        if len(parts) != 2:
            continue
        try:
            cpu = float(parts[0])
        except ValueError:
            continue
        comm = os.path.basename(parts[1].strip())
        if cpu >= 1.0:
            active[comm] = active.get(comm, 0.0) + cpu
    found: list[tuple[str, str]] = []
    for proc, label in _MAC_NOISE_PROCS:
        if proc in active:
            found.append((proc, f"{label} ({active[proc]:.1f}% CPU)"))
    return found


class SleepGuard:
    """Phase 2D-3: macOS playback sleep-suppression.

    On darwin ONLY, playback starts ``caffeinate -d -i -w <pid>``:
    -d / -i assert against display and idle/system sleep while a
    track plays, and -w lets the OS release both automatically if
    this app ever dies without cleanup (no orphan assertion).
    The platform check runs at CALL time (tests simulate darwin by
    patching sys.platform; Linux must never spawn the process).
    ``start()`` is idempotent — a live child is never re-spawned —
    and ``stop()`` always terminate()+wait() (kill() past the
    timeout) so no zombie child can survive stop/pause/quit."""

    def __init__(self) -> None:
        self._proc = None
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        """True while the caffeinate child is alive."""
        with self._lock:
            p = self._proc
        return p is not None and p.poll() is None

    def start(self) -> bool:
        """Spawn the assertion if wanted; True = guard is running.
        v1.6.0: skip spawning external `caffeinate` when native IOKit
        IOPMAssertion is already active inside the CoreAudio bridge/engine."""
        if sys.platform != "darwin":
            return False
        if is_macos_iokit_sleep_active():
            return True
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True                    # never double-spawn
            try:
                self._proc = subprocess.Popen(
                    ["caffeinate", "-d", "-i", "-w",
                     str(os.getpid())])
            except OSError:                    # no tool / fork fail
                self._proc = None
                return False
            return True

    def stop(self) -> None:
        """terminate + wait (kill past the timeout) → no zombie.
        Idempotent and safe to call from any thread."""
        with self._lock:
            p, self._proc = self._proc, None
        if p is None:
            return
        if p.poll() is None:
            try:
                p.terminate()
            except OSError:
                pass
        try:
            p.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                p.kill()
            except OSError:
                pass
            try:
                p.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
