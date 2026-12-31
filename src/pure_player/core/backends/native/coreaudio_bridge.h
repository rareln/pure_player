/* coreaudio_bridge.h — CoreAudio bridge (Phase 2A-1 + v1.5.0 + v1.6.0).
 *
 * Exclusive (Hog Mode) CoreAudio output for the "CoreAudio Direct" path:
 *  - Legacy streaming path: lock-free SPSC ring buffer (ca_write) drained
 *    by the real-time AudioDeviceIOProc callback;
 *  - v1.5.0 Direct RAM-to-DAC path: pre-packed integer PCM track buffers
 *    aligned to Apple Silicon 16 KiB pages and pinned with mlock(), read
 *    directly by AudioDeviceIOProc with double-buffered 0-sample gapless
 *    track transitions (zero Python wakeups / zero GC / zero conversion
 *    during playback);
 *  - v1.6.0 Ultimate Audiophile extensions:
 *      * Read-only IOProc fast path (zero RMW cache-line bouncing in steady
 *        playback for seek_req and startup heartbeat);
 *      * Single-pass C-native bit-perfect integer packing directly into
 *        reusable mlock'd slots (zero Python/NumPy int64 temporary buffers,
 *        no redundant full-buffer memset before copy);
 *      * Deferred AudioDeviceStart (ca_set_defer_start / ca_start_io) so
 *        the first track is already loaded & pinned before DAC streaming
 *        begins (zero startup underruns, exact rate-switch pre-roll);
 *      * On-demand SPSC ring allocation (zero wasted mlock ring in Direct
 *        RAM mode);
 *      * Native macOS IOKit IOPMAssertion sleep suppression (zero caffeinate
 *        child process fork/exec) + hardware mute/unity-gain safety check.
 *
 * C11.  The implementation is guarded by __APPLE__; on other systems every
 * entry point stays linkable (returning CA_ERR_UNSUPPORTED for hardware
 * calls) while the lock-free ring, direct-RAM state machine, and 1-pass
 * PCM packer remain fully testable on Linux.
 */
#ifndef PURE_PLAYER_COREAUDIO_BRIDGE_H
#define PURE_PLAYER_COREAUDIO_BRIDGE_H

/* result codes (all failures are < 0, success is 0) */
#define CA_OK              0
#define CA_ERR_UNSUPPORTED (-1)   /* not macOS / bridge not built */
#define CA_ERR_DEVICE      (-2)   /* unknown device / UID */
#define CA_ERR_HOG         (-3)   /* hog mode refused */
#define CA_ERR_RATE        (-4)   /* sample-rate change refused */
#define CA_ERR_FORMAT      (-5)   /* no matching physical format */
#define CA_ERR_NOMEM       (-6)   /* ring/buffer allocation failed */
#define CA_ERR_CLOSED      (-7)   /* stream not open */
#define CA_ERR_TIMEOUT     (-8)   /* ca_drain / state-transition timeout */
#define CA_ERR_INTERNAL    (-9)   /* unexpected CoreAudio failure */

/* longest format tag stored in CaStatus (NUL included) */
#define CA_FMT_LEN 8

/* v1.6.0 PCM format codes for C-native 1-pass bit-perfect packing */
#define CA_PCM_PACKED   0   /* already in negotiated device format */
#define CA_PCM_S16LE    1   /* 16-bit signed LE interleaved */
#define CA_PCM_S24_3LE  2   /* 24-bit packed 3-byte signed LE */
#define CA_PCM_S24_4H   3   /* 24-bit MSB-aligned in 32-bit LE slot */
#define CA_PCM_S24_4L   4   /* 24-bit LSB-aligned signed in 32-bit LE slot */
#define CA_PCM_S32LE    5   /* 32-bit signed LE */
#define CA_PCM_F32LE    6   /* 32-bit IEEE float LE */

/* The negotiated stream state (ABI-frozen since Phase 2A-1).
 * sample_format values:
 *   "S16LE" / "S24_3LE" / "S24_4H" / "S24_4L" / "S32LE" / "F32LE" / "" */
typedef struct CaStatus {
    char sample_format[CA_FMT_LEN];
    int bits_per_channel;           /* 16/24/32 */
    int bytes_per_frame;            /* channels * bytes per sample slot */
    int channels;                   /* interleaved channels */
    int nominal_rate;               /* Hz actually in effect */
    int is_integer_mode;            /* 1 = non-float stream chosen */
    int is_hog_mode;                /* 1 = device exclusively held */
    int device_gone;                /* 1 = hot-unplug noticed since open */
    int underrun_count;             /* IOProc callbacks that starved */
    long long bytes_written;        /* producer total (ring head) */
    long long bytes_consumed;       /* device total  (ring tail) */
} CaStatus;

/* v1.5.0 extended diagnostics & direct-RAM telemetry (ABI-frozen). */
typedef struct CaExtStatus {
    int io_buffer_frames;           /* negotiated HAL BufferFrameSize */
    int io_buffer_min;              /* device reported min frame size */
    int io_buffer_max;              /* device reported max frame size */
    int ring_mlocked;               /* 1 = SPSC ring pinned in RAM */
    int direct_active;              /* 1 = IOProc reading Direct RAM slot */
    int direct_paused;              /* 1 = Direct playback paused (silent) */
    int direct_finished;            /* 1 = active slot finished (no next) */
    int direct_next_ready;          /* 1 = next track staged for gapless */
    int direct_mlocked;             /* 1 = active slot pinned with mlock */
    int direct_transitions;         /* count of C-level gapless handoffs */
    int align_high;                 /* 1 = S24_4H / MSB, 0 = S24_4L / LSB */
    int app_nap_disabled;           /* 1 = NSProcessInfo latency-critical */
    long long direct_pos;           /* active slot bytes consumed by DAC */
    long long direct_len;           /* active slot total bytes */
    long long preroll_rem;          /* remaining clock-settle silence bytes */
} CaExtStatus;

/* ── Core ABI (Phase 2A-1, unchanged) ──────────────────────────────── */

int ca_list_devices(char *buf, int buflen);

int ca_open(const char *uid, int rate, int channels,
            int requested_bits, int buffer_ms);

int ca_write(const void *data, int nbytes);

int ca_drain(int timeout_ms);

void ca_flush(void);

void ca_close(void);

void ca_get_status(CaStatus *out);

const char *ca_last_error(void);

/* ── v1.5.0 Audiophile extensions ──────────────────────────────────── */

void ca_set_io_buffer_frames(int frames);

void ca_set_rate_settle_ms(int ms);

int ca_direct_load(const void *data, long long nbytes,
                   long long start_byte);

int ca_direct_queue_next(const void *data, long long nbytes);

void ca_direct_clear_next(void);

void ca_direct_set_pause(int paused);

int ca_direct_seek(long long byte_offset);

void ca_direct_stop(void);

void ca_get_ext_status(CaExtStatus *out);

int ca_begin_realtime_activity(void);
void ca_end_realtime_activity(void);
int ca_set_thread_qos(void);

int ca_test_render(void *dst, int nbytes);
void ca_test_set_format(int bytes_per_frame, int preroll_bytes);

/* ── v1.6.0 Ultimate Audiophile extensions ─────────────────────────── */

/* Defer AudioDeviceStart() during ca_open() so the caller can load and pin
 * the first track into Direct RAM BEFORE DAC playback begins (zero startup
 * underruns, exact rate-switch clock-settle pre-roll).  Default 0 = legacy
 * immediate start. */
void ca_set_defer_start(int defer);

/* Start the prepared CoreAudio IOProc after deferred ca_open() + direct load.
 * Safe no-op (returns CA_OK) if already started. */
int ca_start_io(void);

/* Pure-C bit-perfect 1-pass PCM packer (zero float64, zero temporary heap).
 * Returns packed output byte count (>= 0) on success, or < 0 on error
 * (unsupported conversion / bit-width narrowing / buffer too small). */
long long ca_pack_pcm(const void *src, long long src_bytes, int src_fmt,
                      void *dst, long long dst_cap, int dst_fmt);

/* Compute exact packed byte size for `src_bytes` converted from `src_fmt` to
 * `dst_fmt`, or < 0 if invalid/lossy. */
long long ca_packed_size(long long src_bytes, int src_fmt, int dst_fmt);

/* Single-pass raw integer Direct RAM load / gapless next-track staging:
 * packs `src` directly from `src_fmt` into a 16 KiB-aligned, mlock'd C slot
 * buffer (reusing already-pinned slot memory when possible).
 * `start_frame` is in PCM frames (not bytes). */
int ca_direct_load_raw(const void *src, long long src_bytes, int src_fmt,
                       long long start_frame);

int ca_direct_queue_next_raw(const void *src, long long src_bytes,
                             int src_fmt);

/* Query active native format code (CA_PCM_*) for the open stream (0 if closed). */
int ca_get_output_pcm_fmt(void);

/* Returns 1 when macOS IOKit IOPMAssertion sleep suppression is active
 * (eliminates spawning external caffeinate child processes). */
int ca_is_iokit_sleep_asserted(void);

/* Test helper: configure test format code + channels + preroll in addition
 * to bytes_per_frame so ca_direct_load_raw / ca_direct_queue_next_raw can
 * be unit-tested deterministically on Linux. */
void ca_test_set_pcm_format(int dst_fmt, int channels, int preroll_bytes);

/* ── v1.7.0 Zero-Copy Pre-Packed RAM-to-USB Engine extensions ───────── */

/* Maximum lock-free direct-RAM ring capacity (power of two; up to 63 tracks
 * staged ahead simultaneously for 0-copy, 0-IPC album gapless playback). */
#define CA_DIRECT_QUEUE_CAP 64

/* Callback invoked on control-plane thread when a zero-copy reference item
 * has finished playing (or been cleared/stopped) and is safe to unref/free. */
typedef void (*ca_ref_release_fn)(unsigned long long token);

/* Real-time HAL & zero-copy diagnostics (ABI-frozen for v1.7.0). */
typedef struct CaHalDiag {
    double actual_sample_rate;      /* kAudioDevicePropertyActualSampleRate */
    int device_latency_frames;      /* kAudioDevicePropertyLatency */
    int safety_offset_frames;       /* kAudioDevicePropertySafetyOffset */
    int stream_latency_frames;      /* kAudioStreamPropertyLatency */
    int stream_usage_applied;       /* 1 = IOProcStreamUsage configured */
    int power_hint_applied;         /* 1 = kAudioHardwarePowerHintNone set */
    int zero_copy_active;           /* 1 = active slot is zero-copy ref */
    int queued_tracks;              /* tracks waiting ahead in C direct ring */
    long long sample_slips;         /* inOutputTime->mSampleTime slips (0=OK) */
    long long zero_copy_handoffs;   /* count of 0-byte ref gapless handoffs */
} CaHalDiag;

/* Register callback invoked when IOProc retires a zero-copy ref token. */
void ca_direct_set_ref_release_cb(ca_ref_release_fn cb);

/* Zero-copy Direct RAM load / FIFO multi-track enqueue:
 * Caller owns an already-packed, 16 KiB-aligned, mlock'd buffer and passes
 * its pointer + non-zero `ref_token`.  On CA_OK, ownership of that reference
 * passes to the bridge until `ca_ref_release_fn(ref_token)` fires on the
 * control-plane thread.  Zero bytes copied; zero ca_pack_pcm() calls. */
int ca_direct_load_ref(const void *packed_ptr, long long nbytes,
                       long long start_frame, int mlocked,
                       unsigned long long ref_token);

int ca_direct_enqueue_ref(const void *packed_ptr, long long nbytes,
                          int mlocked, unsigned long long ref_token);

/* Reclaim any retired slots (fires ref_release_cb for completed tracks). */
void ca_direct_reclaim(void);

/* Query live HAL & zero-copy diagnostics (safe from control thread). */
void ca_get_hal_diag(CaHalDiag *out);

/* Test helper: render with explicit hardware sample_time to deterministically
 * test mSampleTime discontinuity (slip) detection on Linux. */
int ca_test_render_ex(void *dst, int nbytes, double sample_time);

/* Test helpers (v1.8.2): configure multi-channel / non-interleaved hardware
 * output layout and render from the lock-free direct/ring source on Linux.
 * `ch_left` / `ch_right` are 0-based hardware output channel indices. */
void ca_test_set_hw_layout(int src_channels, int hw_channels,
                           int non_interleaved, int ch_left, int ch_right);

/* Render `nframes` into an interleaved multi-channel buffer (when
 * non_interleaved == 0, `dst` holds `nframes * hw_channels * sample_bytes`),
 * or into `nb` planar channel buffers via `ca_test_render_planar`. */
int ca_test_render_multich(void *dst, int nbytes, double sample_time);
int ca_test_render_planar(void **bufs, const int *sizes, int nb,
                          double sample_time);

/* Returns 1 if the most recent ca_close() verified clean device stop,
 * Mixable physical format restoration, and HogMode release; 0 if any step
 * could not be confirmed (caller may restart isolated engine to guarantee
 * kernel-level CoreAudio HAL cleanup). */
int ca_last_close_clean(void);

#endif /* PURE_PLAYER_COREAUDIO_BRIDGE_H */
