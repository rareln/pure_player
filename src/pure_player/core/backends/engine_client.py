"""Client facade for the isolated Pure-C `pure-audio-engine` process
(Pure Player v1.6.0 Phase B).

Spawns the minimal native C binary (`native/pure-audio-engine`) and talks
to it over a private Unix domain socket (`0600`).  WAV files can be loaded
and preloaded directly inside the C process (zero audio bytes ever enter
Python).  Non-WAV raw PCM / DoP buffers are transferred through raw POSIX
shared memory (`shm_open` + `mmap`, directly via libc/librt — never using
Python's `multiprocessing.shared_memory`, so no `resource_tracker` helper
process is ever spawned).
"""
from __future__ import annotations

import ctypes
import errno
import itertools
import mmap
import os
import selectors
import socket
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from pure_player.core.backends.coreaudio_output import (
    CA_ERR_CLOSED,
    CA_ERR_INTERNAL,
    CA_ERR_UNSUPPORTED,
    CA_OK,
    CaExtStatus,
    CaHalDiag,
    CaStatus,
    pcm_fmt_code,
)

ENG_REQ_MAGIC = 0x50504531
ENG_RESP_MAGIC = 0x50505231

ENG_CMD_LIST_DEVICES = 1
ENG_CMD_SET_CONFIG = 2
ENG_CMD_OPEN = 3
ENG_CMD_START_IO = 4
ENG_CMD_CLOSE = 5
ENG_CMD_GET_STATUS = 6
ENG_CMD_GET_EXT_STATUS = 7
ENG_CMD_LOAD_WAV_FILE = 8
ENG_CMD_QUEUE_WAV_FILE = 9
ENG_CMD_PRELOAD_WAV_FILE = 10
ENG_CMD_LOAD_SHM = 11
ENG_CMD_QUEUE_SHM = 12
ENG_CMD_CLEAR_NEXT = 13
ENG_CMD_SET_PAUSE = 14
ENG_CMD_SEEK = 15
ENG_CMD_STOP_DIRECT = 16
ENG_CMD_WRITE_SHM = 17
ENG_CMD_DRAIN = 18
ENG_CMD_FLUSH = 19
ENG_CMD_CLEAR_CACHE = 20
ENG_CMD_CACHE_STATS = 21
ENG_CMD_PING = 22
ENG_CMD_SHUTDOWN = 23
ENG_CMD_TEST_RENDER = 24
ENG_CMD_GET_HAL_DIAG = 25
ENG_CMD_TEST_RENDER_TS = 26

_REQ_STRUCT = struct.Struct("<IIIIiiiiqq")      # 48 bytes
_RESP_STRUCT = struct.Struct("<IiII")           # 16 bytes
_STATUS_STRUCT = struct.Struct("<8s8i2q")       # 56 bytes
_EXT_STRUCT = struct.Struct("<14i5q")           # 96 bytes
_CACHE_STRUCT = struct.Struct("<qqii")          # 24 bytes
_HAL_DIAG_STRUCT = struct.Struct("<d8i3q")      # 64 bytes

_SHM_SEQ = itertools.count(1)
_RT_LIB = None
_READY_TIMEOUT_S = 5.0


def engine_binary_path() -> Path:
    from pure_player.core import runtime
    return runtime.native_binary_path("pure-audio-engine")


def is_engine_available(binary_path: Path | None = None) -> bool:
    p = Path(binary_path) if binary_path is not None else engine_binary_path()
    return p.is_file() and os.access(p, os.X_OK)


def _posix_shm_ops():
    """Return `(shm_open, shm_unlink)` backed by CPython's built-in
    `_posixshmem` C extension (zero `multiprocessing.resource_tracker`
    spawn, and compiled with `<sys/mman.h>`'s true variadic prototype so
    Apple Silicon ARM64 passes `mode` on the stack instead of `x2`).

    IMPORTANT: Calling POSIX `shm_open(const char *, int, ...)` via `ctypes`
    with fixed `argtypes` triggers an ARM64 macOS ABI mismatch where `mode`
    is read as uninitialized stack garbage, causing intermittent `EACCES`
    failures in `pure-audio-engine` for SHM-backed playback (MP3/FLAC/CDDA).
    """
    global _RT_LIB
    if _RT_LIB is not None:
        return _RT_LIB
    try:
        import _posixshmem  # CPython stdlib C extension (no resource_tracker)
        _RT_LIB = (_posixshmem.shm_open, _posixshmem.shm_unlink, True)
        return _RT_LIB
    except ImportError:
        pass
    if sys.platform == "darwin":
        raise OSError(
            "CPython _posixshmem module unavailable on macOS "
            "(refusing unsafe ctypes variadic shm_open call)")
    lib = None
    for name in ("librt.so.1", "librt.so", None):
        try:
            cand = ctypes.CDLL(name, use_errno=True)
            if hasattr(cand, "shm_open") and hasattr(cand, "shm_unlink"):
                lib = cand
                break
        except OSError:
            continue
    if lib is None:
        raise OSError("POSIX shm_open unavailable")
    lib.shm_open.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_uint]
    lib.shm_open.restype = ctypes.c_int
    lib.shm_unlink.argtypes = [ctypes.c_char_p]
    lib.shm_unlink.restype = ctypes.c_int
    _RT_LIB = (lib.shm_open, lib.shm_unlink, False)
    return _RT_LIB


def _write_posix_shm(data: bytes | bytearray | memoryview) -> tuple[str, int]:
    """Copy `data` into a fresh POSIX shared memory segment whose name fits
    macOS's 31-byte PSHMNAMLEN limit (<= 22 chars).  Caller passes the name
    to `pure-audio-engine`, which unlinks it immediately after reading."""
    mv = memoryview(data)
    if not mv.c_contiguous:
        mv = memoryview(bytes(mv))
    n = mv.nbytes
    if n <= 0:
        raise ValueError("empty shared memory buffer")
    shm_open_fn, shm_unlink_fn, is_py_ext = _posix_shm_ops()
    pid_tag = f"{os.getpid() & 0xFFFFF:x}"
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR
    fd = -1
    name = ""
    last_err: OSError | None = None
    for _ in range(16):
        seq = next(_SHM_SEQ) & 0xFFFFF
        name = f"/pp_{pid_tag}_{seq:x}"
        if is_py_ext:
            try:
                fd = shm_open_fn(name, flags, 0o600)
                break
            except FileExistsError as exc:
                last_err = exc
                continue
            except OSError as exc:
                last_err = exc
                break
        else:
            fd = shm_open_fn(name.encode("ascii"), flags, 0o600)
            if fd >= 0:
                break
            err = ctypes.get_errno()
            last_err = OSError(err, f"shm_open({name!r}) failed")
            if err != errno.EEXIST:
                break
    if fd < 0:
        if last_err is not None:
            raise last_err
        raise OSError(f"shm_open({name!r}) failed")
    try:
        os.ftruncate(fd, n)
        mm = mmap.mmap(fd, n, mmap.MAP_SHARED,
                       mmap.PROT_READ | mmap.PROT_WRITE)
        try:
            mm[:n] = mv
        finally:
            mm.close()
    except Exception:
        os.close(fd)
        _unlink_posix_shm(name)
        raise
    os.close(fd)
    return name, n


def _unlink_posix_shm(name: str) -> None:
    try:
        _open_fn, shm_unlink_fn, is_py_ext = _posix_shm_ops()
        if is_py_ext:
            shm_unlink_fn(name)
        else:
            shm_unlink_fn(name.encode("ascii"))
    except Exception:
        pass


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray(n)
    mv = memoryview(buf)
    got = 0
    while got < n:
        r = sock.recv_into(mv[got:], n - got)
        if r <= 0:
            raise ConnectionError("pure-audio-engine disconnected")
        got += r
    return bytes(buf)


class PureAudioEngineBridge:
    """Drop-in replacement for `NativeBridge` backed by the isolated
    `pure-audio-engine` native process."""

    supports_direct = True
    is_isolated = True
    supports_multitrack_queue = True

    def __init__(self, binary_path: Path | None = None,
                 cache_mb: int = 2048,
                 test_mode: bool = False):
        self._bin = (Path(binary_path) if binary_path is not None
                     else engine_binary_path())
        self._cache_mb = max(128, int(cache_mb))
        self._test_mode = bool(test_mode)
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._sock: socket.socket | None = None
        self._sock_path: str = ""
        self._last_err: str = ""
        self._io_frames: int = 0
        self._settle_ms: int = 200
        self._defer_start: int = 0
        self._iokit_asserted: bool = False
        self._cache_usage: int = 0
        self._cache_cap: int = self._cache_mb << 20
        self._cache_entries: int = 0
        self._last_hal_diag: CaHalDiag = CaHalDiag()

    @property
    def pid(self) -> int:
        p = self._proc
        return int(p.pid) if (p is not None and p.poll() is None) else 0

    @property
    def is_alive(self) -> bool:
        p = self._proc
        return p is not None and p.poll() is None and self._sock is not None

    @property
    def iokit_sleep_asserted(self) -> bool:
        return self._iokit_asserted

    def _ensure_started(self) -> None:
        if self.is_alive:
            return
        self._teardown_proc()
        if not is_engine_available(self._bin):
            raise FileNotFoundError(
                f"pure-audio-engine not found: {self._bin}")
        tmp_dir = tempfile.gettempdir()
        sock_path = os.path.join(
            tmp_dir, f"pp_eng_{os.getpid()}_{next(_SHM_SEQ)}.sock")
        try:
            os.unlink(sock_path)
        except OSError:
            pass
        cmd = [str(self._bin), "--socket", sock_path,
               "--cache-mb", str(self._cache_mb)]
        if self._test_mode:
            cmd.append("--test-mode")
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
        )
        ready = b""
        try:
            assert proc.stdout is not None
            sel = selectors.DefaultSelector()
            try:
                sel.register(proc.stdout, selectors.EVENT_READ)
                if sel.select(timeout=_READY_TIMEOUT_S):
                    ready = proc.stdout.readline()
            finally:
                sel.close()
        except Exception:
            ready = b""
        if not ready.startswith(b"READY"):
            err_out = b""
            try:
                if proc.stderr is not None:
                    esel = selectors.DefaultSelector()
                    try:
                        esel.register(proc.stderr, selectors.EVENT_READ)
                        if esel.select(timeout=0.1):
                            err_out = os.read(proc.stderr.fileno(), 512)
                    finally:
                        esel.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            detail = (err_out.decode("utf-8", "replace").strip()
                      or "startup timed out waiting for READY")
            raise RuntimeError(
                f"pure-audio-engine failed to start: {detail}")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(15.0)
        try:
            s.connect(sock_path)
        except Exception:
            s.close()
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                pass
            try:
                os.unlink(sock_path)
            except OSError:
                pass
            raise
        # Close stdout/stderr pipes after READY so the child process can
        # never deadlock on a full 64 KiB pipe buffer if CoreAudio/IOKit logs.
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        self._proc = proc
        self._sock = s
        self._sock_path = sock_path

    def _teardown_proc(self) -> None:
        s, self._sock = self._sock, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass
        p, self._proc = self._proc, None
        if p is not None:
            try:
                if p.poll() is None:
                    p.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    p.terminate()
                    p.wait(timeout=2.0)
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
            for pipe in (p.stdout, p.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        sp, self._sock_path = self._sock_path, ""
        if sp:
            try:
                os.unlink(sp)
            except OSError:
                pass
        self._iokit_asserted = False
        self._last_hal_diag = CaHalDiag()

    def _call(self, cmd: int, payload: bytes = b"",
              i0: int = 0, i1: int = 0, i2: int = 0, i3: int = 0,
              l0: int = 0, l1: int = 0) -> tuple[int, bytes]:
        with self._lock:
            self._ensure_started()
            assert self._sock is not None
            hdr = _REQ_STRUCT.pack(
                ENG_REQ_MAGIC, cmd, len(payload), 0,
                int(i0), int(i1), int(i2), int(i3), int(l0), int(l1))
            try:
                self._sock.sendall(hdr)
                if payload:
                    self._sock.sendall(payload)
                rhdr = _recv_exact(self._sock, _RESP_STRUCT.size)
                magic, rc, rlen, _res = _RESP_STRUCT.unpack(rhdr)
                if magic != ENG_RESP_MAGIC:
                    raise ConnectionError("invalid engine response magic")
                body = _recv_exact(self._sock, rlen) if rlen > 0 else b""
            except Exception as exc:
                self._last_err = str(exc)
                self._teardown_proc()
                return CA_ERR_INTERNAL, b""
            if rc < 0:
                self._last_err = body.decode("utf-8", "replace")
            else:
                self._last_err = ""
            return rc, body

    def _push_config(self) -> None:
        self._call(ENG_CMD_SET_CONFIG, b"",
                   self._io_frames, self._settle_ms,
                   self._defer_start, self._cache_mb)

    # ── NativeBridge-compatible API ─────────────────────────────────

    def ping(self) -> int:
        rc, body = self._call(ENG_CMD_PING)
        if rc == CA_OK and len(body) == 4:
            return int(struct.unpack("<i", body)[0])
        return 0

    def list_devices_json(self) -> str:
        rc, body = self._call(ENG_CMD_LIST_DEVICES)
        if rc != CA_OK:
            return ""
        return body.decode("utf-8", "replace")

    def set_io_buffer_frames(self, frames: int) -> None:
        self._io_frames = int(frames)
        if self.is_alive:
            self._push_config()

    def set_rate_settle_ms(self, ms: int) -> None:
        self._settle_ms = max(0, min(int(ms), 2000))
        if self.is_alive:
            self._push_config()

    def set_defer_start(self, defer: bool) -> None:
        self._defer_start = 1 if defer else 0
        if self.is_alive:
            self._push_config()

    def set_cache_mb(self, mb: int) -> None:
        self._cache_mb = max(128, int(mb))
        self._cache_cap = self._cache_mb << 20
        if self.is_alive:
            self._push_config()

    def trim_cache_bytes(self, limit_bytes: int) -> None:
        """Evict C-engine LRU entries down to `limit_bytes` without
        permanently lowering the configured cache ceiling."""
        if not self.is_alive:
            return
        lim = max(0, int(limit_bytes))
        if lim < (1 << 20):
            self.clear_cache()
            return
        lim_mb = lim >> 20
        if lim_mb >= self._cache_mb:
            return
        with self._lock:
            saved_mb = self._cache_mb
            self._call(ENG_CMD_SET_CONFIG, b"",
                       self._io_frames, self._settle_ms,
                       self._defer_start, lim_mb)
            self._call(ENG_CMD_SET_CONFIG, b"",
                       self._io_frames, self._settle_ms,
                       self._defer_start, saved_mb)
        self.cache_stats()

    def open(self, uid: str, rate: int, channels: int,
             bits: int, buffer_ms: int) -> int:
        with self._lock:
            self._push_config()
            rc, _ = self._call(
                ENG_CMD_OPEN, uid.encode("utf-8"),
                int(rate), int(channels), int(bits), int(buffer_ms))
            return rc

    def start_io(self) -> int:
        rc, _ = self._call(ENG_CMD_START_IO)
        return rc

    def close(self) -> None:
        if not self.is_alive:
            self._last_hal_diag = CaHalDiag()
            return
        rc, _ = self._call(ENG_CMD_CLOSE)
        self._iokit_asserted = False
        self._last_hal_diag = CaHalDiag()
        if rc != CA_OK:
            # ca_close() could not confirm clean Mixable / HogMode release:
            # terminate the isolated engine process so the macOS kernel
            # immediately reclaims its CoreAudio HAL client & HogMode.
            err = self._last_err or f"rc={rc}"
            try:
                sys.stderr.write(
                    f"[pure-player] ca_close incomplete ({err}); "
                    "restarting pure-audio-engine to release CoreAudio HAL\n")
                sys.stderr.flush()
            except Exception:
                pass
            self.shutdown()

    def shutdown(self) -> None:
        with self._lock:
            if self.is_alive:
                try:
                    self._call(ENG_CMD_SHUTDOWN)
                except Exception:
                    pass
            self._teardown_proc()
            self._cache_usage = 0
            self._cache_entries = 0

    def get_status(self) -> CaStatus:
        rc, body = self._call(ENG_CMD_GET_STATUS)
        if rc != CA_OK or len(body) != _STATUS_STRUCT.size:
            return CaStatus()
        vals = _STATUS_STRUCT.unpack(body)
        tag = vals[0].split(b"\x00", 1)[0].decode("utf-8", "replace")
        return CaStatus(
            sample_format=tag,
            bits_per_channel=vals[1],
            bytes_per_frame=vals[2],
            channels=vals[3],
            nominal_rate=vals[4],
            is_integer_mode=bool(vals[5]),
            is_hog_mode=bool(vals[6]),
            device_gone=bool(vals[7]),
            underrun_count=vals[8],
            bytes_written=vals[9],
            bytes_consumed=vals[10],
        )

    def get_ext_status(self) -> CaExtStatus:
        rc, body = self._call(ENG_CMD_GET_EXT_STATUS)
        if rc != CA_OK or len(body) != _EXT_STRUCT.size:
            return CaExtStatus()
        v = _EXT_STRUCT.unpack(body)
        self._iokit_asserted = bool(v[12])
        self._cache_entries = int(v[13])
        self._cache_usage = int(v[17])
        self._cache_cap = int(v[18])
        return CaExtStatus(
            io_buffer_frames=v[0],
            io_buffer_min=v[1],
            io_buffer_max=v[2],
            ring_mlocked=bool(v[3]),
            direct_active=bool(v[4]),
            direct_paused=bool(v[5]),
            direct_finished=bool(v[6]),
            direct_next_ready=bool(v[7]),
            direct_mlocked=bool(v[8]),
            direct_transitions=v[9],
            align_high=bool(v[10]),
            app_nap_disabled=bool(v[11]),
            direct_pos=v[14],
            direct_len=v[15],
            preroll_rem=v[16],
        )

    def is_iokit_sleep_asserted(self) -> bool:
        return self._iokit_asserted

    def cached_hal_diag(self) -> CaHalDiag:
        """Non-blocking snapshot of the latest v1.7.0 HAL diagnostics."""
        if not self.is_alive:
            return CaHalDiag()
        return self._last_hal_diag

    def get_hal_diag(self) -> CaHalDiag:
        """Query live v1.7.0 HAL & zero-copy diagnostics from C engine."""
        if not self.is_alive:
            return CaHalDiag()
        rc, body = self._call(ENG_CMD_GET_HAL_DIAG)
        if rc != CA_OK or len(body) != _HAL_DIAG_STRUCT.size:
            return self._last_hal_diag
        v = _HAL_DIAG_STRUCT.unpack(body)
        d = CaHalDiag(
            actual_sample_rate=float(v[0]),
            device_latency_frames=int(v[1]),
            safety_offset_frames=int(v[2]),
            stream_latency_frames=int(v[3]),
            stream_usage_applied=bool(v[4]),
            power_hint_applied=bool(v[5]),
            zero_copy_active=bool(v[6]),
            queued_tracks=int(v[7]),
            cache_mlocked_entries=int(v[8]),
            sample_slips=int(v[9]),
            zero_copy_handoffs=int(v[10]),
            pack_ops_during_io=int(v[11]),
        )
        self._last_hal_diag = d
        return d

    # ── Zero-Python WAV direct path ─────────────────────────────────

    def direct_load_wav_file(self, path: str, start_sample: int = 0,
                             end_sample: int = 0,
                             start_frame: int = 0) -> int:
        rc, _ = self._call(
            ENG_CMD_LOAD_WAV_FILE, str(path).encode("utf-8"),
            i0=max(0, int(start_frame)),
            l0=max(0, int(start_sample or 0)),
            l1=max(0, int(end_sample or 0)),
        )
        return rc

    def direct_queue_next_wav_file(self, path: str, start_sample: int = 0,
                                   end_sample: int = 0) -> int:
        rc, _ = self._call(
            ENG_CMD_QUEUE_WAV_FILE, str(path).encode("utf-8"),
            l0=max(0, int(start_sample or 0)),
            l1=max(0, int(end_sample or 0)),
        )
        return rc

    def preload_wav_file(self, path: str, start_sample: int = 0,
                         end_sample: int = 0) -> int:
        rc, _ = self._call(
            ENG_CMD_PRELOAD_WAV_FILE, str(path).encode("utf-8"),
            l0=max(0, int(start_sample or 0)),
            l1=max(0, int(end_sample or 0)),
        )
        return rc

    # ── POSIX shared memory PCM / DoP transfer ──────────────────────

    def direct_load_raw(self, data: bytes | memoryview, src_format: str,
                        start_frame: int = 0) -> int:
        code = pcm_fmt_code(src_format)
        try:
            shm_name, nbytes = _write_posix_shm(data)
        except Exception as exc:
            self._last_err = str(exc)
            return CA_ERR_INTERNAL
        rc, _ = self._call(
            ENG_CMD_LOAD_SHM, shm_name.encode("ascii"),
            i0=code, l0=nbytes, l1=max(0, int(start_frame)),
        )
        if rc < 0:
            _unlink_posix_shm(shm_name)
        return rc

    def direct_queue_next_raw(self, data: bytes | memoryview,
                              src_format: str) -> int:
        code = pcm_fmt_code(src_format)
        try:
            shm_name, nbytes = _write_posix_shm(data)
        except Exception as exc:
            self._last_err = str(exc)
            return CA_ERR_INTERNAL
        rc, _ = self._call(
            ENG_CMD_QUEUE_SHM, shm_name.encode("ascii"),
            i0=code, l0=nbytes,
        )
        if rc < 0:
            _unlink_posix_shm(shm_name)
        return rc

    def direct_load(self, data: bytes | memoryview,
                    start_byte: int = 0) -> int:
        st = self.get_status()
        bpf = max(1, st.bytes_per_frame or 8)
        return self.direct_load_raw(data, "PACKED", start_byte // bpf)

    def direct_queue_next(self, data: bytes | memoryview) -> int:
        return self.direct_queue_next_raw(data, "PACKED")

    def direct_clear_next(self) -> None:
        if self.is_alive:
            self._call(ENG_CMD_CLEAR_NEXT)

    def direct_set_pause(self, paused: bool) -> None:
        if self.is_alive:
            self._call(ENG_CMD_SET_PAUSE, i0=1 if paused else 0)

    def direct_seek(self, byte_offset: int) -> int:
        rc, _ = self._call(ENG_CMD_SEEK, l0=max(0, int(byte_offset)))
        return rc

    def direct_stop(self) -> None:
        if self.is_alive:
            self._call(ENG_CMD_STOP_DIRECT)

    def write(self, data: bytes | memoryview) -> int:
        try:
            shm_name, nbytes = _write_posix_shm(data)
        except Exception as exc:
            self._last_err = str(exc)
            return CA_ERR_INTERNAL
        rc, body = self._call(
            ENG_CMD_WRITE_SHM, shm_name.encode("ascii"), l0=nbytes)
        if rc != CA_OK:
            _unlink_posix_shm(shm_name)
            return rc
        if len(body) == 4:
            return int(struct.unpack("<i", body)[0])
        return nbytes

    def drain(self, timeout_ms: int) -> int:
        rc, _ = self._call(ENG_CMD_DRAIN, i0=int(timeout_ms))
        return rc

    def flush(self) -> None:
        if self.is_alive:
            self._call(ENG_CMD_FLUSH)

    def clear_cache(self) -> None:
        if self.is_alive:
            self._call(ENG_CMD_CLEAR_CACHE)
        self._cache_usage = 0
        self._cache_entries = 0

    def cached_stats(self) -> tuple[int, int, int]:
        """Non-blocking snapshot of the C engine's RAM cache (updated by
        every ext_status / cache_stats / clear_cache call)."""
        if not self.is_alive:
            return 0, self._cache_cap, 0
        return self._cache_usage, self._cache_cap, self._cache_entries

    def cache_stats(self) -> tuple[int, int, int]:
        """(usage_bytes, cap_bytes, entries) of the C engine's RAM cache."""
        if not self.is_alive:
            return 0, self._cache_cap, 0
        rc, body = self._call(ENG_CMD_CACHE_STATS)
        if rc == CA_OK and len(body) == _CACHE_STRUCT.size:
            usage, cap, entries, _ = _CACHE_STRUCT.unpack(body)
            self._cache_usage = int(usage)
            self._cache_cap = int(cap)
            self._cache_entries = int(entries)
        return self._cache_usage, self._cache_cap, self._cache_entries

    def test_render(self, nbytes: int) -> bytes:
        """Test-mode only: pull rendered bytes from the isolated C process."""
        if not self._test_mode:
            raise RuntimeError("test_render requires test_mode=True")
        rc, body = self._call(ENG_CMD_TEST_RENDER, i0=int(nbytes))
        if rc != CA_OK:
            raise RuntimeError(f"test_render failed ({rc}): {self._last_err}")
        return body

    def test_render_ts(self, nbytes: int, sample_time: int) -> bytes:
        """Test-mode only: render with explicit hardware sample_time."""
        if not self._test_mode:
            raise RuntimeError("test_render_ts requires test_mode=True")
        rc, body = self._call(
            ENG_CMD_TEST_RENDER_TS, i0=int(nbytes), l0=int(sample_time))
        if rc != CA_OK:
            raise RuntimeError(
                f"test_render_ts failed ({rc}): {self._last_err}")
        return body

    def begin_realtime_activity(self) -> int:
        return CA_OK

    def end_realtime_activity(self) -> None:
        return

    def set_thread_qos(self) -> int:
        return CA_OK

    def last_error(self) -> str:
        return self._last_err

    def __del__(self) -> None:
        try:
            self.shutdown()
        except Exception:
            pass


_ENGINE_SINGLETON: PureAudioEngineBridge | None = None
_ENGINE_LOCK = threading.Lock()


def get_shared_engine(cache_mb: int = 2048) -> PureAudioEngineBridge | None:
    """Process-wide isolated engine singleton (lazy spawn on macOS when
    pure-audio-engine binary is built)."""
    global _ENGINE_SINGLETON
    with _ENGINE_LOCK:
        if _ENGINE_SINGLETON is not None:
            _ENGINE_SINGLETON.set_cache_mb(cache_mb)
            return _ENGINE_SINGLETON
        if not is_engine_available():
            return None
        _ENGINE_SINGLETON = PureAudioEngineBridge(cache_mb=cache_mb)
        return _ENGINE_SINGLETON


def shutdown_shared_engine() -> None:
    global _ENGINE_SINGLETON
    with _ENGINE_LOCK:
        eng, _ENGINE_SINGLETON = _ENGINE_SINGLETON, None
    if eng is not None:
        eng.shutdown()


__all__ = [
    "CA_ERR_CLOSED",
    "CA_ERR_UNSUPPORTED",
    "PureAudioEngineBridge",
    "engine_binary_path",
    "get_shared_engine",
    "is_engine_available",
    "shutdown_shared_engine",
]
