"""Networked CD playback (round 51): a tiny HTTP API around the local
drive + a client with the exact same track/bytes semantics, so the
Player RAM pipeline treats a remote disc like a local one.

Server (default port 8765, started via Settings ▸ Audio Output? no —
via the Audio CD page's "Share Drive on Network" or --cd-server):
  GET  /api/cd/status          drive+disc+tracks JSON
  GET  /api/cd/cover           cached cover image bytes (404 if none)
  GET  /api/cd/track/<n>.wav   CDDA as 16-bit WAV (bit-perfect)
  POST /api/cd/eject           eject the remote drive

ThreadingHTTPServer is stdlib only; one request = one worker thread
(a long cdparanoia read never blocks the status polls)."""
from __future__ import annotations

import http.client
import json
import re
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import numpy as np
import requests
from numpy import ndarray  # typing only (float64 arrays)

from pure_player import __version__
from pure_player.core.cd_drive import (
    CD_CH,
    CddaReader,
    CdError,
    samples_to_wav,
    wav_header,
    wav_to_samples,
)

UA = f"pure-player-cd/{__version__}"


class _Abandoned(Exception):
    """internal (phase3B-3): the requester hung up while this
    worker was queued for the single-access drive."""


def fetch_track_samples(base: str, track: int,
                       abort: threading.Event | None = None,
                       ) -> ndarray:
    """Remote track -> float64, framed exactly like
    ``CDManager.samples()`` (that class lives in cd_drive; the
    Player background RAM prefetch calls through here because it
    needs the abortable ``get_wav`` — stop()/shutdown() must end a
    queued download mid-body, not wait out its socket timeout)."""
    raw = RemoteCDClient(base).get_wav(track, abort=abort)
    return wav_to_samples(raw)


def status_payload(manager) -> dict:
    """Shared by server and tests: normalized status JSON."""
    disc = manager.disc or {}
    tracks = [{"number": t.get("number"),
               "length": float(t.get("length", 0)),
               "title": t.get("title") or
               f"Track {int(t.get('number', 0)):02d}",
               "performer": t.get("performer", "")}
              for t in disc.get("tracks", [])]
    cover_on = bool(disc.get("cover_path"))
    return {
        "ok": bool(disc),
        "server": "pure-player",
        "has_disc": bool(disc),
        "device": disc.get("device", ""),
        "model": disc.get("model", ""),
        "disc": ({
            "discid": disc.get("discid", ""),
            "cddb": disc.get("cddb", ""),
            "album": disc.get("album", ""),
            "artist": disc.get("artist", ""),
            "total": float(disc.get("total", 0)),
            "meta_source": disc.get("meta_source", ""),
            "cover_url": "/api/cd/cover" if cover_on else "",
            "tracks": tracks,
        } if disc else None),
    }


class _Handler(BaseHTTPRequestHandler):
    manager = None          # set by make_server via subclass
    #: batch4: a remote POST must NOT be able to open the tray of a
    #: shared drive by default — ejection is opt-in per server.
    allow_eject = False
    #: batch4: one optical access at a time (cdparanoia on a busy
    #: drive yields EIO garbage); RAM-cached tracks answer instantly.
    read_sem = None
    #: phase3B-3: in-flight drive reads shared per (discid, track):
    #: a duplicate GET joins the running one instead of paying the
    #: optical read twice (installed by make_server; None = legacy)
    read_flight = None
    flight_lock = None
    #: fast-seek backfill cache on the server: holds the most recent
    #: completed tail slice (discid, track) → (start_frame, ndarray)
    #: so the subsequent prefix backfill request merges into a full
    #: served RAM entry without re-reading the tail.
    stream_tails = None
    #: batch4: never let a half-open client socket park a worker
    #: thread forever.
    timeout = 30

    def log_message(self, *_a) -> None:   # quiet
        return

    def _send(self, code: int, ctype: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, "application/json",
                   json.dumps(obj).encode())

    def do_GET(self) -> None:  # noqa: N802
        csem = getattr(self, "conn_sem", None)
        if csem is not None and not csem.acquire(blocking=False):
            self._json(503, {"ok": False, "error": "server busy"})
            return
        try:
            if not self._check_auth():
                return
            parts = urlsplit(self.path)
            m = re.match(r"/api/cd/track/(\d+)\.wav$", parts.path)
            if m:
                qs = parse_qs(parts.query)
                s0 = 0
                s1: int | None = None
                try:
                    if "start" in qs:
                        s0 = max(0, int(qs["start"][0]))
                    if "end" in qs:
                        s1 = max(s0, int(qs["end"][0]))
                except (ValueError, IndexError):
                    self._json(400, {"ok": False,
                                     "error": "bad frame range"})
                    return
                self._track(int(m.group(1)), start_frame=s0,
                            end_frame=s1)
                return
            if parts.path == "/api/cd/status":
                self._json(200, status_payload(self.manager))
                return
            if parts.path == "/api/cd/cover":
                self._cover()
                return
            self._json(404, {"ok": False, "error": "not found"})
        finally:
            if csem is not None:
                csem.release()

    def _check_auth(self) -> bool:
        tok = getattr(self, "auth_token", "") or ""
        if not tok:
            return True
        got = (self.headers.get("X-Pure-Token") or "").strip()
        if not got:
            auth = (self.headers.get("Authorization") or "").strip()
            if auth.lower().startswith("bearer "):
                got = auth[7:].strip()
        if got != tok:
            self._json(401, {"ok": False, "error": "unauthorized"})
            return False
        return True

    def do_POST(self) -> None:  # noqa: N802
        if not self._check_auth():
            return
        if self.path == "/api/cd/eject":
            if not getattr(self, "allow_eject", False):
                # batch4: remote eject is opt-in (see class comment)
                self._json(403, {"ok": False,
                                 "error": "eject disabled"})
                return
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                ohost = (urlsplit(origin).hostname or "").lower()
                if ohost not in ("127.0.0.1", "localhost", "::1"):
                    self._json(403, {"ok": False,
                                     "error": "cross-origin eject denied"})
                    return
            ok = False
            try:
                ok = self.manager.eject_local()
            except Exception:
                pass
            self._json(200, {"ok": bool(ok)})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def _cover(self) -> None:
        disc = (self.manager.disc or {})
        path = disc.get("cover_path") or ""
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError:
            self._json(404, {"ok": False, "error": "no cover"})
            return
        ctype = ("image/png" if data[:8] == b"\x89PNG\r\n\x1a\n"
                 else "image/jpeg")
        self._send(200, ctype, data)

    def _client_gone(self) -> bool:
        """True when the requester already hung up (EOF or error
        on its socket — peeked, never consumed).  phase3B-3: a
        worker queued for the drive must not feed a read result to
        nobody; it gives up and frees the queue for live clients."""
        try:
            sock = self.connection
            if sock is None:
                return True
            r, _, _ = select.select([sock], [], [], 0)
            if not r:
                return False
            return not sock.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def _send_wav(self, data) -> None:
        try:
            self._send(200, "audio/wav", samples_to_wav(data))
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _share_error(self, err: str) -> None:
        try:
            self._json(500, {"ok": False, "error": str(err)})
        except (BrokenPipeError, OSError):
            pass

    def _track(self, n: int, start_frame: int = 0,
               end_frame: int | None = None) -> None:
        # batch4: validate against the CURRENT disc — track 0 / 99 /
        # numbers not on this disc used to reach cdparanoia and came
        # back as 500s (or garbage reads on some drives).
        disc = self.manager.disc or {}
        nums = {int(t.get("number", 0))
                for t in disc.get("tracks", [])}
        if n < 1 or n > 99 or (nums and n not in nums):
            self._json(404, {"ok": False, "error": "no such track"})
            return
        path = _local_track_path(self.manager, n)
        data = None
        ram = getattr(self.manager, "ram_cache", None)
        if ram is not None:
            # phase3B-5: served FIFO + player LRU through ONE
            # lookup (older stand-in managers only expose
            # ram_lookup — keep that fallback too).
            try:
                data = ram(str(disc.get("discid", "")), n, path)
            except Exception:
                data = None
        elif getattr(self.manager, "ram_lookup", None) is not None:
            try:
                data = self.manager.ram_lookup(path)
            except Exception:
                data = None
        if data is not None:
            # phase3B-3: a RAM-resident track answers at once — a
            # playback GET never queues behind an optical read.
            if start_frame or end_frame is not None:
                s0 = min(max(0, start_frame), data.shape[0])
                s1 = (data.shape[0] if end_frame is None
                      else min(max(s0, end_frame), data.shape[0]))
                self._send_wav(data[s0:s1])
            else:
                self._send_wav(data)
            return
        data_bytes = self._track_data_bytes(n)
        if data_bytes is not None and hasattr(
                self.manager, "track_reader"):
            # phase3B-5: the TOC knows the exact body length →
            # stream it, headers out BEFORE the drive seeks. A
            # fixture/legacy disc without exact lengths keeps the
            # old whole-track path below (backward compat).
            total_frames = data_bytes // 4
            s0 = min(max(0, start_frame), total_frames)
            s1 = (total_frames if end_frame is None
                  else min(max(s0, end_frame), total_frames))
            span_bytes = (s1 - s0) * 4
            if span_bytes <= 0:
                self._json(416, {"ok": False, "error": "empty frame range"})
                return
            self._stream_track(
                disc, n, span_bytes, start_frame=s0,
                end_frame=(None if s1 >= total_frames else s1))
            return
        sem = getattr(self, "read_sem", None)
        flight = getattr(self, "read_flight", None)
        flock = getattr(self, "flight_lock", None)
        ent: dict | None = None
        key: tuple | None = None
        leader = True
        if flight is not None and flock is not None:
            # phase3B-3: ONE drive read per (disc, track): a
            # duplicate request joins the in-flight entry and
            # shares its result instead of seeking the drive twice.
            key = (str(disc.get("discid", "")), n)
            with flock:
                ent = flight.get(key)
                if ent is None:
                    ent = {"ev": threading.Event(),
                           "data": None, "err": None}
                    flight[key] = ent
                else:
                    leader = False
        if ent is not None and not leader:
            while not ent["ev"].wait(0.2):
                if self._client_gone():
                    return
            if ent["err"] is not None:
                self._share_error(ent["err"])
                return
            self._send_wav(ent["data"])
            return
        data = None
        err = None
        try:
            have = False
            if sem is not None:
                # phase3B-3: acquire with polling (0.1 s slices) —
                # a client that hung up while we queued must not
                # park this worker, nor lengthen the drive queue
                # every LATER (playing) request pays.
                while not have:
                    if self._client_gone():
                        raise _Abandoned()
                    have = sem.acquire(timeout=0.1)
            try:
                data = self.manager.samples(path)
            except Exception as exc:
                err = str(exc)
            finally:
                if have and sem is not None:
                    sem.release()
        except _Abandoned:
            err = "client disconnected"
        except Exception as exc:            # defensive (never crash)
            err = str(exc)
        if ent is not None:
            with flock:
                if flight.get(key) is ent:
                    del flight[key]
            ent["data"] = data
            ent["err"] = err
            ent["ev"].set()
        if err is not None:
            self._share_error(err)
            return
        self._send_wav(data)

    # ----- phase3B-5: progressive (chunk-streamed) track serve -----

    def _track_data_bytes(self, n: int) -> int | None:
        """Exact WAV body length for track ``n`` per the current
        TOC (``CDManager.track_data_bytes``); None when the
        manager or the TOC cannot state it — callers then keep
        the legacy whole-track path."""
        fn = getattr(self.manager, "track_data_bytes", None)
        if fn is None:
            return None
        try:
            got = fn(n)
        except Exception:
            return None
        if isinstance(got, int) and got > 0 and got % 4 == 0:
            return got
        return None

    @staticmethod
    def _pcm_bytes(part) -> bytes:
        """float64 frames → 16-bit LE body bytes, quantized and
        clamped EXACTLY like ``samples_to_wav`` (CD floats came
        from int16/32768, so this round-trip is bit-perfect; a
        +1.0 never wraps to -full scale)."""
        pcm = np.clip(part, -1.0, 32767.0 / 32768.0)
        pcm = np.rint(pcm * 32768.0).astype("<i2")
        return pcm.tobytes()

    def _stream_track(self, disc, n: int, data_bytes: int,
                      start_frame: int = 0,
                      end_frame: int | None = None) -> None:
        """Serve one track (or a frame range for fast mid-track
        seek / prefix backfill) as it is read: acquire the drive
        read semaphore (single optical reader at a time, polling
        ``_client_gone`` while waiting), then send 200 + exact
        Content-Length + the 44-byte WAV header FIRST, then every
        float64 chunk the progressive reader delivers, converted
        to 16-bit and flushed at once — a remote player starts
        playing while this drive is still seeking/reading. A
        client hangup cancels the reader and caches NOTHING; full
        reads (or a completed tail + prefix backfill pair) land in
        the served FIFO via ``ram_store``."""
        frames_total = data_bytes // 4
        sem = getattr(self, "read_sem", None)
        have_sem = False
        reader = None
        chunks: list = []
        pos = 0
        err: str | None = None
        try:
            if sem is not None:
                while not have_sem:
                    if self._client_gone():
                        return          # client hung up in queue
                    have_sem = sem.acquire(timeout=0.1)
            if start_frame or end_frame is not None:
                try:
                    reader = self.manager.track_reader(
                        n, start_frame=start_frame,
                        end_frame=end_frame)
                except TypeError:
                    reader = self.manager.track_reader(n)
            else:
                reader = self.manager.track_reader(n)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length",
                                 str(44 + data_bytes))
                self.end_headers()
                self.wfile.write(wav_header(data_bytes))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError,
                    OSError):
                return                  # gone before the seek
            reader.start()
            wait = getattr(reader, "wait_frames", None)
            while pos < frames_total:
                # wait only 0.1 s worth of frames before writing —
                # whatever arrived beyond that goes out in one
                # piece, so small thresholds cost wakes, not extra
                # packets (and first audio is not held back)
                want = min(pos + 4410, frames_total)
                have = (wait(want, 0.1) if wait is not None
                        else reader.avail())
                if have <= pos:
                    # drive read ended early / errored: the
                    # announced body can no longer be met — cut
                    # the stream (the client treats the short
                    # body as an error) and cache nothing.
                    if reader.error:
                        err = str(reader.error)
                    elif reader.done:
                        err = "drive read ended early"
                    if err is not None:
                        break
                    if self._client_gone():
                        err = "client disconnected"
                        break
                    if wait is None:
                        time.sleep(0.02)
                    continue
                part = reader.get(
                    pos, min(have, frames_total) - pos)
                if part.shape[0] == 0:
                    continue
                try:
                    self.wfile.write(self._pcm_bytes(part))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError,
                        OSError):
                    err = "client disconnected"
                    break
                chunks.append(part)
                pos += part.shape[0]
                if pos < frames_total and self._client_gone():
                    # the hangup may never surface as a write error
                    # (small payloads fit the socket buffer) — the
                    # MSG_PEEK probe catches it like phase3B-3 does.
                    # Only probe while more frames remain: after the
                    # final frame is flushed, a fast client legitimately
                    # closes its socket (EOF) upon reading Content-Length.
                    err = "client disconnected"
                    break
            if err is None and pos >= frames_total and chunks:
                # Commit full RAM cache / seek tail BEFORE releasing read_sem
                # so an immediate prefix-backfill request always observes the
                # completed tail entry without racing.
                full = np.concatenate(chunks, axis=0)
                disc_id = str(disc.get("discid", ""))
                tails = getattr(self, "stream_tails", None)
                flock = getattr(self, "flight_lock", None)
                if start_frame == 0 and end_frame is None:
                    try:
                        self.manager.ram_store(disc_id, n, full)
                    except Exception:
                        pass
                elif start_frame > 0 and end_frame is None and \
                        tails is not None and flock is not None:
                    with flock:
                        tails.clear()
                        tails[(disc_id, n)] = (start_frame, full)
                elif start_frame == 0 and end_frame is not None and \
                        tails is not None and flock is not None:
                    merged = None
                    with flock:
                        ent = tails.get((disc_id, n))
                        if ent is not None and ent[0] == end_frame \
                                and full.shape[0] == end_frame:
                            merged = np.concatenate(
                                [full, ent[1]], axis=0)
                            tails.pop((disc_id, n), None)
                    if merged is not None:
                        try:
                            self.manager.ram_store(disc_id, n, merged)
                        except Exception:
                            pass
        except Exception as exc:            # defensive (no crash)
            err = str(exc)
        finally:
            if reader is not None:
                if pos < frames_total or err is not None:
                    reader.cancel()
                closer = getattr(reader, "close", None)
                if closer is not None:
                    try:
                        closer()
                    except Exception:
                        pass
            if have_sem and sem is not None:
                sem.release()


def _local_track_path(manager, n: int) -> str:
    from pure_player.core.cd_drive import local_path
    disc = manager.disc or {}
    return local_path(disc.get("device", "/dev/sr0"),
                      disc.get("discid", "?"), n)


def make_server(manager, port: int = 8765,
                allow_eject: bool = False) -> ThreadingHTTPServer:
    """ThreadingHTTPServer bound to ``port`` (0 = ephemeral, used by
    tests).  Caller runs serve_forever() in a thread — see CDServer.
    batch4: daemon_threads (a lingering keep-alive connection must
    never block exit) + a per-request read semaphore (single optical
    access) + opt-in remote eject.  phase3B-3: the shared in-flight
    map makes a duplicate GET for the same (disc, track) join the
    running read instead of seeking the drive twice."""
    handler = type("Bound", (_Handler,), {
        "manager": manager,
        "allow_eject": bool(allow_eject),
        "auth_token": "",
        "conn_sem": threading.BoundedSemaphore(16),
        "read_sem": threading.Semaphore(1),
        "read_flight": {},
        "flight_lock": threading.Lock(),
        "stream_tails": {},
    })
    httpd = ThreadingHTTPServer(("0.0.0.0", port), handler)
    httpd.daemon_threads = True
    return httpd


class CDServer:
    """Background thread wrapper (stop() = shutdown + join)."""

    def __init__(self, manager, port: int = 8765,
                 allow_eject: bool = False) -> None:
        self.httpd = make_server(manager, port,
                                allow_eject=allow_eject)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(
            target=self.httpd.serve_forever,
            name="pure-player-cd-server", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except OSError:
            pass
        self._thread.join(timeout=3)


class RemoteCDClient:
    """Client for a remote pure-player CD server."""

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def _get(self, path: str) -> requests.Response:
        resp = requests.get(f"{self.base}{path}",
                            headers={"User-Agent": UA}, timeout=15)
        if resp.status_code != 200:
            raise CdError(f"HTTP {resp.status_code}")
        return resp

    def get_status(self) -> dict:
        return self._get("/api/cd/status").json()

    def get_wav(self, track: int,
                abort: threading.Event | None = None) -> bytes:
        # batch4: stream responses must be CLOSED even on a non-200
        # (a 500 error page kept the connection + chunk buffer alive
        # per failed prefetch attempt).
        # phase3B-2: an optional ``abort`` cuts a background RAM
        # prefetch mid-body — the body is read chunk by chunk and
        # the event checked between chunks, so stop()/shutdown()
        # never parks the worker for the full timeout.
        # phase3B-3: the cut now reaches BEFORE the headers. An
        # uncached track keeps the server silent for seconds while
        # the drive reads, so with ``abort`` we use http.client +
        # select-polling (0.25 s slices) instead of requests — the
        # event lands mid-header-wait, not just mid-body.
        n = int(track)
        if n < 1 or n > 99:
            raise CdError(f"track number out of range: {n}")
        path = f"/api/cd/track/{n:02d}.wav"
        if abort is None:
            with requests.get(f"{self.base}{path}",
                              headers={"User-Agent": UA},
                              timeout=300, stream=True) as resp:
                if resp.status_code != 200:
                    resp.close()
                    raise CdError(f"HTTP {resp.status_code}")
                return resp.content
        return self._get_wav_abortable(path, abort)

    def _get_wav_abortable(self, path: str,
                           abort: threading.Event) -> bytes:
        """http.client + select: the wire carries NOTHING while the
        server seeks/reads the disc, so waiting for the response is
        a poll loop — ``abort`` lands within one slice (0.25 s),
        long before the first byte. The body is then checked per
        chunk, exactly like the phase3B-2 requests path: an abort
        raises the SAME CdError("prefetch aborted") mid-stream."""
        parts = urlsplit(self.base)
        host = parts.hostname or ""
        kind = (http.client.HTTPSConnection
                if parts.scheme == "https"
                else http.client.HTTPConnection)
        conn = kind(host, parts.port, timeout=300.0)
        try:
            conn.request("GET", path,
                         headers={"User-Agent": UA,
                                  "Accept": "*/*"})
            deadline = time.monotonic() + 300.0
            while True:
                if abort.is_set():
                    raise CdError("prefetch aborted")
                if time.monotonic() >= deadline:
                    raise CdError("prefetch timed out")
                sock = conn.sock
                if sock is None:
                    raise CdError("prefetch connection closed")
                if hasattr(sock, "pending") and sock.pending() > 0:
                    break
                ready, _, _ = select.select([sock], [], [], 0.25)
                if ready:
                    break
            resp = conn.getresponse()
            if resp.status != 200:
                raise CdError(f"HTTP {resp.status}")
            buf = bytearray()
            read_fn = getattr(resp, "read1", resp.read)
            while True:
                if abort.is_set():
                    raise CdError("prefetch aborted")
                chunk = read_fn(1 << 16)
                if not chunk:
                    break
                buf.extend(chunk)
            return bytes(buf)
        except (OSError, http.client.HTTPException) as exc:
            raise CdError(f"prefetch failed: {exc}") from exc
        finally:
            conn.close()

    def get_cover(self) -> bytes | None:
        try:
            return self._get("/api/cd/cover").content
        except CdError:
            return None

    # ----- phase3B-5: progressive (chunk-streamed) track fetch -----

    @staticmethod
    def _read_exact(resp, count: int) -> bytes:
        buf = bytearray()
        while len(buf) < count:
            raw = resp.read(count - len(buf))
            if not raw:
                break
            buf.extend(raw)
        if len(buf) != count:
            raise CdError("truncated stream: no WAV header")
        return bytes(buf)

    @staticmethod
    def _wav_data_bytes(hdr: bytes) -> int:
        """Validate the 44-byte served header (exactly the framing
        of ``cd_drive.wav_header``: RIFF/WAVE, fmt at 12, data
        marker at 36, body length at 40) and return the body
        length it announces."""
        if (len(hdr) != 44 or hdr[:4] != b"RIFF"
                or hdr[8:12] != b"WAVE"
                or hdr[12:16] != b"fmt "
                or hdr[36:40] != b"data"):
            raise CdError("not a streamed RIFF/WAVE body")
        return int.from_bytes(hdr[40:44], "little")

    @staticmethod
    def _emit(on_chunk, raw: bytes) -> int:
        """4-byte-aligned s16le bytes → float64 stereo (same
        framing as ``wav_to_samples``) → hand to the consumer."""
        pcm = np.frombuffer(raw, dtype="<i2")
        on_chunk(pcm.reshape(-1, CD_CH).astype(np.float64)
                 / 32768.0)
        return pcm.shape[0] // CD_CH

    def stream_wav(self, track: int, on_chunk,
                   conn_box: list | None = None,
                   timeout: float = 300.0,
                   start_frame: int = 0,
                   end_frame: int | None = None) -> int:
        """GET one /api/cd/track body PROGRESSIVELY (full track or
        a ``start_frame..end_frame`` range): read and validate the
        44-byte WAV header, then convert the body chunk by chunk
        (always cut on the 4-byte stereo frame boundary) and hand
        every float64 frame group to ``on_chunk`` as it arrives.
        A live connection parked in ``conn_box`` (a list) lets
        another thread close the socket and release a blocking
        ``read`` at once — a cancel never waits out the 300 s
        timeout.  Returns the frames streamed; raises CdError on
        any HTTP error, foreign framing, or a short body
        (Content-Length not met), so incomplete audio can never
        be RAM-cached downstream."""
        n = int(track)
        if n < 1 or n > 99:
            raise CdError(f"track number out of range: {n}")
        parts = urlsplit(self.base)
        host = parts.hostname or ""
        kind = (http.client.HTTPSConnection
                if parts.scheme == "https"
                else http.client.HTTPConnection)
        conn = kind(host, parts.port, timeout=timeout)
        if conn_box is not None:
            conn_box.append(conn)
        path = f"/api/cd/track/{n:02d}.wav"
        q_parts: list[str] = []
        if start_frame:
            q_parts.append(f"start={max(0, int(start_frame))}")
        if end_frame is not None:
            q_parts.append(f"end={max(0, int(end_frame))}")
        if q_parts:
            path += "?" + "&".join(q_parts)
        try:
            conn.request("GET", path,
                         headers={"User-Agent": UA,
                                  "Accept": "*/*"})
            resp = conn.getresponse()
            if resp.status != 200:
                raise CdError(f"HTTP {resp.status}")
            data_bytes = self._wav_data_bytes(
                self._read_exact(resp, 44))
            frames = 0
            got = 0
            carry = b""
            read_fn = getattr(resp, "read1", resp.read)
            while got < data_bytes:
                raw = read_fn(min(1 << 15, data_bytes - got))
                if not raw:
                    break
                got += len(raw)
                if carry:
                    raw = carry + raw
                keep = len(raw) - (len(raw) % (CD_CH * 2))
                carry = raw[keep:] if keep < len(raw) else b""
                if keep:
                    frames += self._emit(on_chunk, raw[:keep])
            if got != data_bytes:
                raise CdError(
                    f"truncated stream: {got} of {data_bytes} "
                    f"bytes")
            if carry:
                raise CdError(
                    "truncated stream: partial stereo frame")
            return frames
        except (OSError, http.client.HTTPException) as exc:
            raise CdError(f"stream interrupted: {exc}") from exc
        finally:
            conn.close()

    def post_eject(self) -> bool:
        try:
            resp = requests.post(f"{self.base}/api/cd/eject",
                                 headers={"User-Agent": UA},
                                 timeout=15)
            return bool(resp.ok and resp.json().get("ok"))
        except (requests.RequestException, ValueError):
            return False


class RemoteCddaReader(CddaReader):
    """phase3B-5: progressive reader for a SHARED remote disc —
    the exact same growing-buffer contract as
    ``cd_drive.CddaReader`` (``avail`` / ``get`` / ``wait_frames``
    / ``done`` / ``error`` / ``full`` / ``cancel`` / ``on_done``),
    but the producer is ``RemoteCDClient.stream_wav``: frames
    start flowing while the server's drive is still reading, and
    ``cancel()`` / ``close()`` cut the HTTP socket at once to
    release a blocking body read.  A truncated body (early close,
    Content-Length not met) stays an ERROR — never an ``on_done``
    — so partial audio can never reach the player's RAM cache."""

    def __init__(self, base: str, track: int,
                 on_done=None, start_frame: int = 0,
                 end_frame: int | None = None) -> None:
        # base state (condition, growing chunks, flags) comes from
        # a dummy argv — the local subprocess producer never runs
        # here; the network pump owns everything below.
        super().__init__("", int(track), argv=["true"],
                         on_done=on_done,
                         start_frame=start_frame,
                         end_frame=end_frame)
        self._client = RemoteCDClient(base)
        #: live connection handle for cancel() (see stream_wav)
        self._conn_box: list = []

    # ----- lifecycle (overrides: HTTP producer, socket cut) -----
    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._pump_net, name="pure-player-remote-cd",
            daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        self._cancel = True
        self._cut_conn()

    def close(self) -> None:
        self.cancel()

    def _cut_conn(self) -> None:
        for conn in list(self._conn_box):
            try:
                conn.close()
            except OSError:
                pass

    # ----- producer thread -----
    def _on_arrival(self, frames) -> None:
        if self._cancel:
            raise _Abandoned()
        with self._cond:
            if self._cancel:
                raise _Abandoned()
            self._chunks.append(frames)
            self._frames += frames.shape[0]
            self._cond.notify_all()

    def _pump_net(self) -> None:
        err: str | None = None
        try:
            kw = {}
            if self.start_frame or self.end_frame is not None:
                kw["start_frame"] = self.start_frame
                kw["end_frame"] = self.end_frame
            self._client.stream_wav(
                self._track, self._on_arrival,
                conn_box=self._conn_box, **kw)
        except _Abandoned:
            err = "cancelled"
        except (CdError, OSError, ValueError) as exc:
            err = str(exc)
        finally:
            self._cut_conn()      # never keep a half-open GET
        if self._cancel:
            err = "cancelled"     # same sentinel as the local reader
        with self._cond:
            self._error = err
            self._done = True
            self._cond.notify_all()
        cb = self.on_done
        if cb is not None and err is None:
            try:
                cb()
            except Exception:
                pass
