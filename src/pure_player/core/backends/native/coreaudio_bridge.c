/* coreaudio_bridge.c — CoreAudio HAL bridge for pure_player's
 * "CoreAudio Direct" path (AGENTS.md §4 / v1.5.0 Audiophile).
 *
 * Real-time safety rules (the whole point of this file):
 *  - the AudioDeviceIOProc callback performs NO malloc/free, NO
 *    pthread_mutex, NO file/stdout I/O and NO CoreFoundation or
 *    Objective-C calls;
 *  - all cross-thread channels are lock-free C11 atomics isolated onto
 *    separate 128-byte cache lines (Apple Silicon M-series line size)
 *    to eliminate inter-core false sharing;
 *  - Direct RAM-to-DAC mode streams straight from 16 KiB page-aligned,
 *    mlock()-pinned C track buffers with double-buffered 0-sample gapless
 *    handoff inside IOProc — zero Python wakeups during playback;
 *  - an underrun only zero-fills the output buffer and bumps
 *    underrun_count — never a log line.
 *
 * Control-plane calls (ca_list_devices / ca_open / ca_close /
 * ca_direct_load / ca_direct_queue_next) run on app threads and may
 * allocate, mlock, and call CF/CoreAudio freely.
 */
#ifndef __APPLE__
#define _POSIX_C_SOURCE 200809L
#endif

#include "coreaudio_bridge.h"

#include <math.h>
#include <stdalign.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>

#ifdef __APPLE__
#include <CoreAudio/CoreAudio.h>
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/pwr_mgt/IOPMLib.h>
#include <objc/message.h>
#include <objc/objc.h>
#include <objc/runtime.h>
#include <pthread/qos.h>
#include <unistd.h> /* getpid() */
#endif

#define CA_ERRMSG_LEN   256
#define CA_NAME_LEN     512
#define CA_RATE_WAIT_MS 2000 /* follow rate up to 2 s */
#define CA_RATE_POLL_MS 20
#define CA_DRAIN_POLL_MS 5   /* ca_drain poll granularity */
#define CA_STOP_WAIT_MS 250  /* max wait for IOProc direct-stop ack */
#define CA_CACHELINE    128  /* Apple Silicon L1/L2 cache line size */
#define CA_PAGE_ALIGN   16384 /* Apple Silicon 16 KiB VM page size */
#define CA_MAX_RATE_HZ  1536000.0 /* covers 705.6 / 768 kHz & DSD256 DoP */
#define CA_SLOT_REUSE_MAX (256ULL * 1024ULL * 1024ULL) /* keep <=256 MiB */

#if defined(__GNUC__)
#define CA_MAYBE_UNUSED __attribute__((unused))
#else
#define CA_MAYBE_UNUSED
#endif

/* ------------------------------------------------------------------ */
/* aligned + mlock'd memory helpers                                    */
/* ------------------------------------------------------------------ */

static size_t round_up_page(size_t n)
{
    if (n == 0) {
        return CA_PAGE_ALIGN;
    }
    size_t rem = n & (size_t)(CA_PAGE_ALIGN - 1);
    if (rem == 0) {
        return n;
    }
    return n + (CA_PAGE_ALIGN - rem);
}

static uint8_t *alloc_pinned_raw(size_t nbytes, size_t *out_alloc_len)
{
    size_t alloc_len = round_up_page(nbytes);
    void *ptr = NULL;
    if (posix_memalign(&ptr, CA_PAGE_ALIGN, alloc_len) != 0 || ptr == NULL) {
        *out_alloc_len = 0;
        return NULL;
    }
    *out_alloc_len = alloc_len;
    return (uint8_t *)ptr;
}

static uint8_t *alloc_pinned(size_t nbytes, size_t *out_alloc_len,
                             int *out_mlocked)
{
    size_t alloc_len = 0;
    uint8_t *ptr = alloc_pinned_raw(nbytes, &alloc_len);
    if (ptr == NULL) {
        *out_alloc_len = 0;
        *out_mlocked = 0;
        return NULL;
    }
    /* Pre-fault every page before real-time playback starts. */
    memset(ptr, 0, alloc_len);
    int locked = (mlock(ptr, alloc_len) == 0) ? 1 : 0;
    *out_alloc_len = alloc_len;
    *out_mlocked = locked;
    return ptr;
}

static void free_pinned(uint8_t *ptr, size_t alloc_len, int mlocked)
{
    if (ptr == NULL) {
        return;
    }
    if (mlocked && alloc_len > 0) {
        (void)munlock(ptr, alloc_len);
    }
    free(ptr);
}

/* ------------------------------------------------------------------ */
/* shared lock-free state (128-byte cache-line isolated)               */
/* ------------------------------------------------------------------ */

/* Lock-free SPSC ring (producer = ca_write, consumer = IOProc).
 * Producer-owned and consumer-owned atomics live on separate 128-byte
 * cache lines so Apple Silicon cores never bounce lines between writes
 * and real-time reads. */
typedef struct CaRing {
    alignas(CA_CACHELINE) _Atomic(uint8_t *) buf;
    size_t size;                    /* power of two */
    size_t mask;
    size_t alloc_len;
    int mlocked;

    alignas(CA_CACHELINE) atomic_size_t head; /* producer monotonic */
    atomic_int flush_flag;                    /* producer -> consumer */

    alignas(CA_CACHELINE) atomic_size_t tail; /* consumer monotonic */
    atomic_int underrun_count;                /* consumer starved count */
} CaRing;

/* Direct RAM-to-DAC lock-free multi-track ring queue (v1.7.0).
 * SPSC protocol (Producer = control thread, Consumer = AudioDeviceIOProc):
 *   items[q_tail & MASK]            : active playing track (IOProc read-only)
 *   items[(q_tail+1 .. q_head-1)]   : staged upcoming tracks (0-copy FIFO)
 *   items[(q_reclaim .. q_tail-1)]  : retired tracks awaiting control reclaim
 *
 * Control-plane commands are packed into a single atomic_uint32_t `ctrl_mask`
 * so steady-state IOProc callbacks skip all 5 control checks with ONE load! */
#define CA_DQ_MASK (CA_DIRECT_QUEUE_CAP - 1u)

#define CA_CTRL_PREROLL    (1u << 0)
#define CA_CTRL_STOP       (1u << 1)
#define CA_CTRL_CLEAR_NEXT (1u << 2)
#define CA_CTRL_SEEK       (1u << 3)
#define CA_CTRL_PAUSED     (1u << 4)

typedef struct CaDirectItem {
    const uint8_t *ptr;         /* active readable PCM pointer */
    uint8_t *owned_buf;         /* non-NULL only for bridge-owned copies */
    size_t owned_alloc_len;     /* page-rounded allocation bytes */
    int owned_mlocked;          /* 1 = owned_buf pinned with mlock */
    int is_ref;                 /* 1 = external zero-copy pinned buffer */
    int is_mlocked;             /* 1 = physical RAM pinned (ref or owned) */
    size_t len;                 /* exact playable frame-aligned bytes */
    unsigned long long ref_token; /* opaque caller token for release cb */
} CaDirectItem;

typedef struct CaOwnedBuf {
    uint8_t *buf;
    size_t alloc_len;
    int mlocked;
} CaOwnedBuf;

typedef struct CaDirect {
    CaDirectItem items[CA_DIRECT_QUEUE_CAP];

    /* Producer-owned / control-plane cache line */
    alignas(CA_CACHELINE) atomic_int enabled;
    atomic_uint_least32_t ctrl_mask;
    atomic_size_t seek_target;
    atomic_size_t q_head;       /* monotonic next-write index */
    size_t q_reclaim;           /* producer-only reclaimed cursor */

    /* Consumer-owned (IOProc) cache line */
    alignas(CA_CACHELINE) atomic_size_t q_tail;  /* active item index */
    atomic_size_t cur_pos;                       /* byte cursor in active */
    atomic_int finished;
    atomic_int transitions;
    atomic_size_t preroll_rem;  /* clock-settle silence bytes remaining */
    atomic_llong zero_copy_handoffs;
} CaDirect;

static CaRing g_ring;
static CaDirect g_direct;
static CaOwnedBuf g_owned_pool[2];
static ca_ref_release_fn g_ref_release_cb = NULL;

alignas(CA_CACHELINE) static atomic_int g_open;           /* 0/1: stream live */
alignas(CA_CACHELINE) static atomic_int g_ioproc_running; /* 0/1: IOProc active */
alignas(CA_CACHELINE) CA_MAYBE_UNUSED static atomic_int g_io_started; /* 0->1 once */
alignas(CA_CACHELINE) CA_MAYBE_UNUSED static atomic_size_t g_io_callbacks;
alignas(CA_CACHELINE) static atomic_int g_device_gone;    /* 1: hot-unplug fired */
alignas(CA_CACHELINE) static atomic_llong g_sample_slips; /* mSampleTime slips */
static int g_sample_time_valid = 0;       /* IOProc-only state */
static double g_expected_sample_time = 0.0; /* IOProc-only state */
CA_MAYBE_UNUSED static int g_dirty; /* resources to release remain */
static int g_bpf;                   /* source-channel bytes per frame */
static int g_src_channels = 2;      /* source interleaved channels (1 or 2) */
static int g_hw_channels = 2;       /* IOProc stream channels (>= g_src_channels) */
static int g_hw_non_interleaved = 0;/* 1 = planar / non-interleaved buffers */
static int g_hw_multi_mono = 0;     /* 1 = multiple 1ch mono output streams */
static int g_hw_sample_bytes = 4;   /* bytes per sample slot (2, 3, or 4) */
static int g_ch_map[2] = {0, 1};    /* 0-based hw L/R destination channels */
static int g_dst_pcm_fmt = CA_PCM_S32LE; /* negotiated CA_PCM_* code */
static int g_defer_start = 0;       /* 1 = defer AudioDeviceStart to ca_start_io */
CA_MAYBE_UNUSED static int g_io_started_hw = 0; /* 1 = AudioDeviceStart ran */
CA_MAYBE_UNUSED static long long g_ring_target_bytes = 0; /* lazy ring sizing */
static int g_pref_io_frames = 0;    /* 0 = Auto-Max, <0 = OS default */
static int g_rate_settle_ms = 200;  /* clock-settle pre-roll on rate chg */
static int g_neg_io_frames = 0;
static int g_io_min_frames = 0;
static int g_io_max_frames = 0;
static int g_align_high = 1;        /* 1 = MSB / S24_4H, 0 = LSB / S24_4L */
static int g_dev_latency = 0;
static int g_safety_offset = 0;
static int g_stream_latency = 0;
static int g_stream_usage_applied = 0;
static int g_power_hint_applied = 0;
CA_MAYBE_UNUSED static unsigned int g_target_buf_idx = 0;
CA_MAYBE_UNUSED static unsigned int g_num_out_streams = 0;
static atomic_int g_app_nap_active;
static atomic_int g_iokit_sleep_active;
static char g_error[CA_ERRMSG_LEN];

static void ca_set_error(const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(g_error, sizeof(g_error), fmt, ap);
    va_end(ap);
}

static void ca_clear_error(void)
{
    g_error[0] = '\0';
}

CA_MAYBE_UNUSED static void format_osstatus(int status, char out[32])
{
    uint32_t u = (uint32_t)status;
    char c0 = (char)((u >> 24) & 0xFF);
    char c1 = (char)((u >> 16) & 0xFF);
    char c2 = (char)((u >> 8) & 0xFF);
    char c3 = (char)(u & 0xFF);
    if (c0 >= 32 && c0 <= 126 && c1 >= 32 && c1 <= 126 &&
        c2 >= 32 && c2 <= 126 && c3 >= 32 && c3 <= 126) {
        snprintf(out, 32, "%d '%c%c%c%c'", status, c0, c1, c2, c3);
    } else {
        snprintf(out, 32, "%d", status);
    }
}

const char *ca_last_error(void)
{
    return g_error;
}

static void sleep_ms(int ms)
{
    struct timespec ts;
    ts.tv_sec = (time_t)(ms / 1000);
    ts.tv_nsec = (long)(ms % 1000) * 1000000L;
    (void)nanosleep(&ts, NULL);
}

/* ------------------------------------------------------------------ */
/* ring buffer primitives (16 KiB aligned + mlock, pure stdatomic)     */
/* ------------------------------------------------------------------ */

CA_MAYBE_UNUSED static size_t ring_round_pow2(size_t want)
{
    size_t n = CA_PAGE_ALIGN; /* at least one Apple Silicon page */
    while (n < want && n < (size_t)1 << 31) {
        n <<= 1;
    }
    return n;
}

CA_MAYBE_UNUSED static int ring_alloc(long long target_bytes)
{
    size_t want = (target_bytes < 0) ? 0 : (size_t)target_bytes;
    size_t n = ring_round_pow2(want);
    size_t alloc_len = 0;
    int locked = 0;
    uint8_t *b = alloc_pinned(n, &alloc_len, &locked);
    if (b == NULL) {
        return CA_ERR_NOMEM;
    }
    g_ring.size = n;
    g_ring.mask = n - 1;
    g_ring.alloc_len = alloc_len;
    g_ring.mlocked = locked;
    atomic_store_explicit(&g_ring.head, 0, memory_order_relaxed);
    atomic_store_explicit(&g_ring.tail, 0, memory_order_relaxed);
    atomic_store_explicit(&g_ring.flush_flag, 0, memory_order_relaxed);
    atomic_store_explicit(&g_ring.underrun_count, 0, memory_order_relaxed);
    /* Publish buffer pointer with release semantics after all metadata
     * fields are initialized so an active IOProc sees a consistent ring. */
    atomic_store_explicit(&g_ring.buf, b, memory_order_release);
    return CA_OK;
}

CA_MAYBE_UNUSED static void ring_free(void)
{
    uint8_t *b = atomic_exchange_explicit(&g_ring.buf, NULL,
                                          memory_order_acq_rel);
    free_pinned(b, g_ring.alloc_len, g_ring.mlocked);
    g_ring.size = 0;
    g_ring.mask = 0;
    g_ring.alloc_len = 0;
    g_ring.mlocked = 0;
    atomic_store(&g_ring.head, 0);
    atomic_store(&g_ring.tail, 0);
    atomic_store(&g_ring.flush_flag, 0);
    atomic_store(&g_ring.underrun_count, 0);
}

/* producer: copy up to the free space, never block */
int ca_write(const void *data, int nbytes)
{
    if (!atomic_load(&g_open)) {
        return CA_ERR_CLOSED;
    }
    uint8_t *rbuf = atomic_load_explicit(&g_ring.buf, memory_order_acquire);
    if (rbuf == NULL) {
        if (g_ring_target_bytes <= 0 ||
            ring_alloc(g_ring_target_bytes) != CA_OK) {
            return CA_ERR_CLOSED;
        }
        rbuf = atomic_load_explicit(&g_ring.buf, memory_order_acquire);
        if (rbuf == NULL) {
            return CA_ERR_CLOSED;
        }
    }
    if (data == NULL || nbytes <= 0) {
        return 0;
    }
    size_t head =
        atomic_load_explicit(&g_ring.head, memory_order_relaxed);
    size_t tail =
        atomic_load_explicit(&g_ring.tail, memory_order_acquire);
    size_t free_space = g_ring.size - (head - tail);
    size_t want = (size_t)nbytes;
    size_t take = want < free_space ? want : free_space;
    if (take == 0) {
        return 0; /* ring full: backpressure to the caller */
    }
    size_t pos = head & g_ring.mask;
    size_t first = take;
    if (first > g_ring.size - pos) {
        first = g_ring.size - pos;
    }
    memcpy(rbuf + pos, data, first);
    if (take > first) {
        memcpy(rbuf, (const char *)data + first, take - first);
    }
    atomic_store_explicit(&g_ring.head, head + take,
                          memory_order_release);
    return (int)take;
}

void ca_flush(void)
{
    if (atomic_load_explicit(&g_ring.buf, memory_order_acquire) == NULL) {
        return;
    }
    if (!atomic_load(&g_open)) {
        size_t h = atomic_load(&g_ring.head);
        atomic_store(&g_ring.tail, h);
        return;
    }
    atomic_store(&g_ring.flush_flag, 1);
}

int ca_drain(int timeout_ms)
{
    if (!atomic_load(&g_open)) {
        return CA_ERR_CLOSED;
    }
    if (timeout_ms < 0) {
        timeout_ms = 0;
    }
    int waited = 0;
    for (;;) {
        if (atomic_load_explicit(&g_direct.enabled, memory_order_acquire)) {
            if (atomic_load_explicit(&g_direct.finished,
                                     memory_order_acquire)) {
                return CA_OK;
            }
        } else if (atomic_load_explicit(&g_ring.buf,
                                        memory_order_acquire) != NULL) {
            size_t tail =
                atomic_load_explicit(&g_ring.tail, memory_order_acquire);
            size_t head =
                atomic_load_explicit(&g_ring.head, memory_order_relaxed);
            if (tail >= head) {
                return CA_OK;
            }
        } else {
            return CA_OK;
        }
        if (waited >= timeout_ms) {
            return CA_ERR_TIMEOUT;
        }
        if (!atomic_load(&g_open)) {
            return CA_ERR_CLOSED;
        }
        sleep_ms(CA_DRAIN_POLL_MS);
        waited += CA_DRAIN_POLL_MS;
    }
}

/* ------------------------------------------------------------------ */
/* v1.6.0 C-native 1-pass bit-perfect PCM packer (zero float64/heap)   */
/* ------------------------------------------------------------------ */

static int pcm_fmt_bytes(int fmt)
{
    switch (fmt) {
    case CA_PCM_S16LE:   return 2;
    case CA_PCM_S24_3LE: return 3;
    case CA_PCM_S24_4H:  return 4;
    case CA_PCM_S24_4L:  return 4;
    case CA_PCM_S32LE:   return 4;
    case CA_PCM_F32LE:   return 4;
    default:             return 0;
    }
}

static int pcm_fmt_bits(int fmt)
{
    switch (fmt) {
    case CA_PCM_S16LE:   return 16;
    case CA_PCM_S24_3LE: return 24;
    case CA_PCM_S24_4H:  return 24;
    case CA_PCM_S24_4L:  return 24;
    case CA_PCM_S32LE:   return 32;
    case CA_PCM_F32LE:   return 32;
    default:             return 0;
    }
}

long long ca_packed_size(long long src_bytes, int src_fmt, int dst_fmt)
{
    if (src_bytes < 0) {
        return -1;
    }
    if (src_fmt == CA_PCM_PACKED || src_fmt == dst_fmt) {
        return src_bytes;
    }
    if (src_fmt == CA_PCM_F32LE) {
        return -1; /* F32 -> int would change gain */
    }
    int sb = pcm_fmt_bytes(src_fmt);
    int db = pcm_fmt_bytes(dst_fmt);
    if (sb <= 0 || db <= 0) {
        return -1;
    }
    if ((src_bytes % (long long)sb) != 0) {
        return -1;
    }
    if (dst_fmt != CA_PCM_F32LE &&
        pcm_fmt_bits(dst_fmt) < pcm_fmt_bits(src_fmt)) {
        return -1; /* never drop source bits */
    }
    return (src_bytes / (long long)sb) * (long long)db;
}

static inline int32_t read_s16_le(const uint8_t *p)
{
    uint16_t u = (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
    return (int32_t)(int16_t)u;
}

static inline int32_t read_s24_3le(const uint8_t *p)
{
    uint32_t u = (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
                 ((uint32_t)p[2] << 16);
    if (p[2] & 0x80u) {
        u |= 0xFF000000u;
    }
    return (int32_t)u;
}

static inline int32_t read_s32_le(const uint8_t *p)
{
    uint32_t u = (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
                 ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
    return (int32_t)u;
}

static inline void write_u32_le(uint8_t *p, uint32_t u)
{
    p[0] = (uint8_t)(u & 0xFFu);
    p[1] = (uint8_t)((u >> 8) & 0xFFu);
    p[2] = (uint8_t)((u >> 16) & 0xFFu);
    p[3] = (uint8_t)((u >> 24) & 0xFFu);
}

static inline void write_f32_le(uint8_t *p, float f)
{
    uint32_t u = 0;
    memcpy(&u, &f, sizeof(u));
    write_u32_le(p, u);
}

long long ca_pack_pcm(const void *src, long long src_bytes, int src_fmt,
                      void *dst, long long dst_cap, int dst_fmt)
{
    long long out_bytes = ca_packed_size(src_bytes, src_fmt, dst_fmt);
    if (out_bytes < 0) {
        return -1;
    }
    if (out_bytes == 0) {
        return 0;
    }
    if (src == NULL || dst == NULL || dst_cap < out_bytes) {
        return -1;
    }
    if (src_fmt == CA_PCM_PACKED || src_fmt == dst_fmt) {
        memcpy(dst, src, (size_t)out_bytes);
        return out_bytes;
    }

    const uint8_t *sp = (const uint8_t *)src;
    uint8_t *dp = (uint8_t *)dst;

    /* Fast specialized loops for the common audiophile paths */
    if (src_fmt == CA_PCM_S16LE &&
        (dst_fmt == CA_PCM_S32LE || dst_fmt == CA_PCM_S24_4H)) {
        size_t ns = (size_t)(src_bytes / 2);
        for (size_t i = 0; i < ns; i++) {
            dp[0] = 0;
            dp[1] = 0;
            dp[2] = sp[0];
            dp[3] = sp[1];
            sp += 2;
            dp += 4;
        }
        return out_bytes;
    }
    if (src_fmt == CA_PCM_S24_3LE &&
        (dst_fmt == CA_PCM_S32LE || dst_fmt == CA_PCM_S24_4H)) {
        size_t ns = (size_t)(src_bytes / 3);
        for (size_t i = 0; i < ns; i++) {
            dp[0] = 0;
            dp[1] = sp[0];
            dp[2] = sp[1];
            dp[3] = sp[2];
            sp += 3;
            dp += 4;
        }
        return out_bytes;
    }
    if (src_fmt == CA_PCM_S16LE && dst_fmt == CA_PCM_S24_4L) {
        size_t ns = (size_t)(src_bytes / 2);
        for (size_t i = 0; i < ns; i++) {
            uint8_t sign = (sp[1] & 0x80u) ? 0xFFu : 0x00u;
            dp[0] = 0;
            dp[1] = sp[0];
            dp[2] = sp[1];
            dp[3] = sign;
            sp += 2;
            dp += 4;
        }
        return out_bytes;
    }
    if (src_fmt == CA_PCM_S24_3LE && dst_fmt == CA_PCM_S24_4L) {
        size_t ns = (size_t)(src_bytes / 3);
        for (size_t i = 0; i < ns; i++) {
            uint8_t sign = (sp[2] & 0x80u) ? 0xFFu : 0x00u;
            dp[0] = sp[0];
            dp[1] = sp[1];
            dp[2] = sp[2];
            dp[3] = sign;
            sp += 3;
            dp += 4;
        }
        return out_bytes;
    }
    if (src_fmt == CA_PCM_S16LE && dst_fmt == CA_PCM_S24_3LE) {
        size_t ns = (size_t)(src_bytes / 2);
        for (size_t i = 0; i < ns; i++) {
            dp[0] = 0;
            dp[1] = sp[0];
            dp[2] = sp[1];
            sp += 2;
            dp += 3;
        }
        return out_bytes;
    }

    /* General lossless fallback (incl. S24_4H/S24_4L/S32 -> F32LE/S32LE) */
    int sb = pcm_fmt_bytes(src_fmt);
    int db = pcm_fmt_bytes(dst_fmt);
    int sbits = pcm_fmt_bits(src_fmt);
    int dbits = pcm_fmt_bits(dst_fmt);
    size_t ns = (size_t)(src_bytes / sb);
    double inv_scale = 1.0 / (double)(1ULL << (unsigned)(sbits - 1));

    for (size_t i = 0; i < ns; i++) {
        int32_t v = 0;
        switch (src_fmt) {
        case CA_PCM_S16LE:
            v = read_s16_le(sp);
            break;
        case CA_PCM_S24_3LE:
            v = read_s24_3le(sp);
            break;
        case CA_PCM_S24_4H:
            v = read_s32_le(sp) >> 8;
            break;
        case CA_PCM_S24_4L: {
            uint32_t raw = (uint32_t)read_s32_le(sp) & 0x00FFFFFFu;
            if (raw & 0x00800000u) {
                raw |= 0xFF000000u;
            }
            v = (int32_t)raw;
            break;
        }
        case CA_PCM_S32LE:
            v = read_s32_le(sp);
            break;
        default:
            return -1;
        }
        sp += sb;

        if (dst_fmt == CA_PCM_F32LE) {
            write_f32_le(dp, (float)((double)v * inv_scale));
        } else if (dst_fmt == CA_PCM_S32LE || dst_fmt == CA_PCM_S24_4H) {
            unsigned sh = (unsigned)(32 - sbits);
            uint32_t u = ((uint32_t)v) << sh;
            write_u32_le(dp, u);
        } else if (dst_fmt == CA_PCM_S24_4L) {
            unsigned sh = (unsigned)(24 - sbits);
            uint32_t u = ((uint32_t)v) << sh;
            write_u32_le(dp, u);
        } else if (dst_fmt == CA_PCM_S24_3LE) {
            unsigned sh = (unsigned)(dbits - sbits);
            uint32_t u = ((uint32_t)v) << sh;
            dp[0] = (uint8_t)(u & 0xFFu);
            dp[1] = (uint8_t)((u >> 8) & 0xFFu);
            dp[2] = (uint8_t)((u >> 16) & 0xFFu);
        } else if (dst_fmt == CA_PCM_S16LE) {
            uint16_t u = (uint16_t)(int16_t)v;
            dp[0] = (uint8_t)(u & 0xFFu);
            dp[1] = (uint8_t)((u >> 8) & 0xFFu);
        } else {
            return -1;
        }
        dp += db;
    }
    return out_bytes;
}

/* ------------------------------------------------------------------ */
/* Direct RAM-to-DAC multi-track ring & zero-copy pool (control plane) */
/* ------------------------------------------------------------------ */

static void owned_pool_put(uint8_t *buf, size_t alloc_len, int mlocked)
{
    if (buf == NULL) {
        return;
    }
    if (alloc_len > 0 && alloc_len <= CA_SLOT_REUSE_MAX) {
        for (int i = 0; i < 2; i++) {
            if (g_owned_pool[i].buf == NULL) {
                g_owned_pool[i].buf = buf;
                g_owned_pool[i].alloc_len = alloc_len;
                g_owned_pool[i].mlocked = mlocked;
                return;
            }
        }
    }
    free_pinned(buf, alloc_len, mlocked);
}

static uint8_t *owned_pool_take(size_t payload_len, size_t *out_alloc_len,
                                int *out_mlocked)
{
    size_t need_alloc = round_up_page(payload_len);
    for (int i = 0; i < 2; i++) {
        CaOwnedBuf *p = &g_owned_pool[i];
        if (p->buf != NULL && p->alloc_len >= need_alloc &&
            (p->alloc_len <= CA_SLOT_REUSE_MAX ||
             p->alloc_len <= need_alloc * 2)) {
            uint8_t *b = p->buf;
            *out_alloc_len = p->alloc_len;
            *out_mlocked = p->mlocked;
            p->buf = NULL;
            p->alloc_len = 0;
            p->mlocked = 0;
            return b;
        }
    }
    *out_mlocked = 0;
    return alloc_pinned_raw(payload_len, out_alloc_len);
}

static void owned_pool_clear(void)
{
    for (int i = 0; i < 2; i++) {
        free_pinned(g_owned_pool[i].buf, g_owned_pool[i].alloc_len,
                    g_owned_pool[i].mlocked);
        g_owned_pool[i].buf = NULL;
        g_owned_pool[i].alloc_len = 0;
        g_owned_pool[i].mlocked = 0;
    }
}

static void direct_release_item(CaDirectItem *it)
{
    if (it->is_ref) {
        unsigned long long tok = it->ref_token;
        memset(it, 0, sizeof(*it));
        if (tok != 0 && g_ref_release_cb != NULL) {
            g_ref_release_cb(tok);
        }
        return;
    }
    if (it->owned_buf != NULL) {
        owned_pool_put(it->owned_buf, it->owned_alloc_len, it->owned_mlocked);
    }
    memset(it, 0, sizeof(*it));
}

static void direct_reclaim_retired(void)
{
    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire);
    while (g_direct.q_reclaim < tail) {
        direct_release_item(&g_direct.items[g_direct.q_reclaim & CA_DQ_MASK]);
        g_direct.q_reclaim++;
    }
}

void ca_direct_set_ref_release_cb(ca_ref_release_fn cb)
{
    g_ref_release_cb = cb;
}

void ca_direct_reclaim(void)
{
    direct_reclaim_retired();
}

static void direct_force_release_all(void)
{
    /* Called ONLY when the IOProc is guaranteed stopped (ca_close or
     * non-running test mode).  NOTE: preserves preroll_rem / CA_CTRL_PREROLL
     * so rate-switch clock-settle silence set by ca_open() survives the
     * initial track load; only ca_close() resets preroll. */
    atomic_store_explicit(&g_direct.enabled, 0, memory_order_release);
    uint32_t keep_pre =
        atomic_load_explicit(&g_direct.ctrl_mask, memory_order_relaxed) &
        CA_CTRL_PREROLL;
    atomic_store_explicit(&g_direct.ctrl_mask, keep_pre, memory_order_release);
    atomic_store_explicit(&g_direct.finished, 0, memory_order_relaxed);
    atomic_store_explicit(&g_direct.cur_pos, 0, memory_order_relaxed);

    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    while (g_direct.q_reclaim < head) {
        direct_release_item(&g_direct.items[g_direct.q_reclaim & CA_DQ_MASK]);
        g_direct.q_reclaim++;
    }
    atomic_store_explicit(&g_direct.q_tail, head, memory_order_release);
    owned_pool_clear();
}

static size_t align_frame_bytes(long long raw_bytes)
{
    if (raw_bytes <= 0) {
        return 0;
    }
    size_t n = (size_t)raw_bytes;
    int bpf = g_bpf > 0 ? g_bpf : 1;
    return (n / (size_t)bpf) * (size_t)bpf;
}

void ca_set_io_buffer_frames(int frames)
{
    g_pref_io_frames = frames;
}

void ca_set_rate_settle_ms(int ms)
{
    if (ms < 0) {
        ms = 0;
    }
    if (ms > 2000) {
        ms = 2000;
    }
    g_rate_settle_ms = ms;
}

void ca_set_defer_start(int defer)
{
    g_defer_start = defer ? 1 : 0;
}

int ca_get_output_pcm_fmt(void)
{
    return g_dst_pcm_fmt;
}

int ca_is_iokit_sleep_asserted(void)
{
    return atomic_load_explicit(&g_iokit_sleep_active, memory_order_acquire);
}

void ca_direct_stop(void)
{
    if (!atomic_load_explicit(&g_ioproc_running, memory_order_acquire)) {
        direct_force_release_all();
        return;
    }
    if (atomic_load_explicit(&g_direct.enabled, memory_order_acquire) ||
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire) <
            atomic_load_explicit(&g_direct.q_head, memory_order_acquire)) {
        atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_STOP,
                                 memory_order_release);
        int waited = 0;
        while (waited < CA_STOP_WAIT_MS) {
            uint32_t m = atomic_load_explicit(&g_direct.ctrl_mask,
                                              memory_order_acquire);
            if ((m & CA_CTRL_STOP) == 0 &&
                !atomic_load_explicit(&g_direct.enabled,
                                      memory_order_acquire)) {
                break;
            }
            sleep_ms(2);
            waited += 2;
        }
    }
    direct_reclaim_retired();
}

void ca_direct_clear_next(void)
{
    direct_reclaim_retired();
    size_t old_head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire);
    if (tail + 1 >= old_head) {
        return; /* nothing staged ahead */
    }
    if (!atomic_load_explicit(&g_ioproc_running, memory_order_acquire)) {
        size_t new_head = (tail < old_head) ? (tail + 1) : old_head;
        atomic_store_explicit(&g_direct.q_head, new_head,
                              memory_order_release);
        for (size_t i = new_head; i < old_head; i++) {
            direct_release_item(&g_direct.items[i & CA_DQ_MASK]);
        }
        direct_reclaim_retired();
        return;
    }
    atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_CLEAR_NEXT,
                             memory_order_release);
    int waited = 0;
    while (waited < CA_STOP_WAIT_MS) {
        if ((atomic_load_explicit(&g_direct.ctrl_mask, memory_order_acquire) &
             CA_CTRL_CLEAR_NEXT) == 0) {
            break;
        }
        sleep_ms(2);
        waited += 2;
    }
    size_t new_head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    for (size_t i = new_head; i < old_head; i++) {
        direct_release_item(&g_direct.items[i & CA_DQ_MASK]);
    }
    direct_reclaim_retired();
}

static int direct_build_owned_item(const void *src, long long src_bytes,
                                   int src_fmt, CaDirectItem *out_item)
{
    memset(out_item, 0, sizeof(*out_item));
    if (src == NULL || src_bytes <= 0) {
        ca_set_error("direct: empty buffer");
        return CA_ERR_INTERNAL;
    }
    int dst_fmt = g_dst_pcm_fmt;
    long long packed_bytes = ca_packed_size(src_bytes, src_fmt, dst_fmt);
    if (packed_bytes < 0) {
        ca_set_error("direct: incompatible PCM format (%d -> %d)",
                     src_fmt, dst_fmt);
        return CA_ERR_FORMAT;
    }
    size_t len = align_frame_bytes(packed_bytes);
    if (len == 0) {
        ca_set_error("direct: shorter than one frame");
        return CA_ERR_INTERNAL;
    }
    size_t alloc_len = 0;
    int mlocked = 0;
    uint8_t *buf = owned_pool_take((size_t)packed_bytes, &alloc_len, &mlocked);
    if (buf == NULL) {
        ca_set_error("direct: out of memory (%llu bytes)",
                     (unsigned long long)packed_bytes);
        return CA_ERR_NOMEM;
    }
    long long written =
        ca_pack_pcm(src, src_bytes, src_fmt, buf, packed_bytes, dst_fmt);
    if (written < (long long)len) {
        owned_pool_put(buf, alloc_len, mlocked);
        ca_set_error("direct: pack failed");
        return CA_ERR_FORMAT;
    }
    if (alloc_len > len) {
        memset(buf + len, 0, alloc_len - len);
    }
    if (!mlocked && alloc_len > 0) {
        mlocked = (mlock(buf, alloc_len) == 0) ? 1 : 0;
    }
    out_item->ptr = buf;
    out_item->owned_buf = buf;
    out_item->owned_alloc_len = alloc_len;
    out_item->owned_mlocked = mlocked;
    out_item->is_ref = 0;
    out_item->is_mlocked = mlocked;
    out_item->len = len;
    out_item->ref_token = 0;
    return CA_OK;
}

static int direct_publish_first(const CaDirectItem *item, long long start_byte)
{
    size_t start = align_frame_bytes(start_byte);
    if (start > item->len) {
        start = item->len;
    }

    /* Stop any active direct playback so ring ownership returns cleanly. */
    ca_direct_stop();
    if ((atomic_load_explicit(&g_direct.ctrl_mask, memory_order_acquire) &
         CA_CTRL_STOP) != 0) {
        ca_set_error("ca_direct_load: previous direct stop timed out");
        return CA_ERR_TIMEOUT;
    }
    direct_reclaim_retired();

    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_relaxed);
    if (head - g_direct.q_reclaim >= CA_DIRECT_QUEUE_CAP - 1u) {
        ca_set_error("ca_direct_load: direct ring full");
        return CA_ERR_TIMEOUT;
    }

    g_direct.items[head & CA_DQ_MASK] = *item;
    atomic_store_explicit(&g_direct.q_tail, head, memory_order_relaxed);
    atomic_store_explicit(&g_direct.cur_pos, start, memory_order_relaxed);
    atomic_store_explicit(&g_direct.finished, 0, memory_order_relaxed);
    atomic_fetch_and_explicit(
        &g_direct.ctrl_mask,
        ~(CA_CTRL_PAUSED | CA_CTRL_SEEK | CA_CTRL_STOP | CA_CTRL_CLEAR_NEXT),
        memory_order_relaxed);
    atomic_store_explicit(&g_direct.q_head, head + 1u, memory_order_release);
    atomic_store_explicit(&g_direct.enabled, 1, memory_order_release);
    return CA_OK;
}

static int direct_enqueue_item(const CaDirectItem *item)
{
    direct_reclaim_retired();
    if (!atomic_load_explicit(&g_direct.enabled, memory_order_acquire)) {
        ca_set_error("ca_direct_queue_next: no active direct track");
        return CA_ERR_CLOSED;
    }
    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire);
    if (tail >= head) {
        ca_set_error("ca_direct_queue_next: no active direct track");
        return CA_ERR_CLOSED;
    }
    if (head - g_direct.q_reclaim >= CA_DIRECT_QUEUE_CAP - 1u) {
        ca_set_error("ca_direct_queue_next: direct ring full");
        return CA_ERR_NOMEM;
    }
    g_direct.items[head & CA_DQ_MASK] = *item;
    atomic_store_explicit(&g_direct.q_head, head + 1u, memory_order_release);
    return CA_OK;
}

int ca_direct_load_ref(const void *packed_ptr, long long nbytes,
                       long long start_frame, int mlocked,
                       unsigned long long ref_token)
{
    ca_clear_error();
    if (packed_ptr == NULL || nbytes <= 0) {
        ca_set_error("ca_direct_load_ref: empty buffer");
        return CA_ERR_INTERNAL;
    }
    size_t len = align_frame_bytes(nbytes);
    if (len == 0) {
        ca_set_error("ca_direct_load_ref: shorter than one frame");
        return CA_ERR_INTERNAL;
    }
    CaDirectItem it;
    memset(&it, 0, sizeof(it));
    it.ptr = (const uint8_t *)packed_ptr;
    it.is_ref = 1;
    it.is_mlocked = mlocked ? 1 : 0;
    it.len = len;
    it.ref_token = ref_token;
    long long bpf = (long long)(g_bpf > 0 ? g_bpf : 1);
    long long start_byte = (start_frame > 0) ? (start_frame * bpf) : 0;
    return direct_publish_first(&it, start_byte);
}

int ca_direct_enqueue_ref(const void *packed_ptr, long long nbytes,
                          int mlocked, unsigned long long ref_token)
{
    ca_clear_error();
    if (packed_ptr == NULL || nbytes <= 0) {
        ca_set_error("ca_direct_enqueue_ref: empty buffer");
        return CA_ERR_INTERNAL;
    }
    size_t len = align_frame_bytes(nbytes);
    if (len == 0) {
        ca_set_error("ca_direct_enqueue_ref: shorter than one frame");
        return CA_ERR_INTERNAL;
    }
    CaDirectItem it;
    memset(&it, 0, sizeof(it));
    it.ptr = (const uint8_t *)packed_ptr;
    it.is_ref = 1;
    it.is_mlocked = mlocked ? 1 : 0;
    it.len = len;
    it.ref_token = ref_token;
    return direct_enqueue_item(&it);
}

static int direct_load_impl(const void *src, long long src_bytes, int src_fmt,
                            long long start_byte)
{
    ca_clear_error();
    CaDirectItem it;
    int rc = direct_build_owned_item(src, src_bytes, src_fmt, &it);
    if (rc != CA_OK) {
        return rc;
    }
    rc = direct_publish_first(&it, start_byte);
    if (rc != CA_OK) {
        direct_release_item(&it);
    }
    return rc;
}

int ca_direct_load(const void *data, long long nbytes, long long start_byte)
{
    return direct_load_impl(data, nbytes, CA_PCM_PACKED, start_byte);
}

int ca_direct_load_raw(const void *src, long long src_bytes, int src_fmt,
                       long long start_frame)
{
    long long bpf = (long long)(g_bpf > 0 ? g_bpf : 1);
    long long start_byte = (start_frame > 0) ? (start_frame * bpf) : 0;
    return direct_load_impl(src, src_bytes, src_fmt, start_byte);
}

static int direct_queue_next_impl(const void *src, long long src_bytes,
                                  int src_fmt)
{
    ca_clear_error();
    CaDirectItem it;
    int rc = direct_build_owned_item(src, src_bytes, src_fmt, &it);
    if (rc != CA_OK) {
        return rc;
    }
    rc = direct_enqueue_item(&it);
    if (rc != CA_OK) {
        direct_release_item(&it);
    }
    return rc;
}

int ca_direct_queue_next(const void *data, long long nbytes)
{
    return direct_queue_next_impl(data, nbytes, CA_PCM_PACKED);
}

int ca_direct_queue_next_raw(const void *src, long long src_bytes, int src_fmt)
{
    return direct_queue_next_impl(src, src_bytes, src_fmt);
}

void ca_direct_set_pause(int paused)
{
    if (paused) {
        atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_PAUSED,
                                 memory_order_release);
    } else {
        atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PAUSED,
                                  memory_order_release);
    }
}

int ca_direct_seek(long long byte_offset)
{
    if (!atomic_load_explicit(&g_direct.enabled, memory_order_acquire)) {
        return CA_ERR_CLOSED;
    }
    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire);
    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    if (tail >= head) {
        return CA_ERR_CLOSED;
    }
    size_t off = align_frame_bytes(byte_offset);
    if (!atomic_load_explicit(&g_ioproc_running, memory_order_acquire)) {
        CaDirectItem *it = &g_direct.items[tail & CA_DQ_MASK];
        if (off > it->len) {
            off = it->len;
        }
        atomic_store_explicit(&g_direct.cur_pos, off, memory_order_release);
        atomic_store_explicit(&g_direct.finished, 0, memory_order_release);
        return CA_OK;
    }
    atomic_store_explicit(&g_direct.seek_target, off, memory_order_relaxed);
    atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_SEEK,
                             memory_order_release);
    return CA_OK;
}

/* ------------------------------------------------------------------ */
/* unified real-time render core (called by IOProc & unit tests)       */
/* NO malloc / free / lock / log / CF / ObjC inside this function!     */
/* ------------------------------------------------------------------ */

static void track_sample_time_frames(double sample_time, size_t nframes)
{
    if (nframes == 0) {
        return;
    }
    double frames = (double)nframes;
    if (!g_sample_time_valid) {
        g_expected_sample_time = sample_time + frames;
        g_sample_time_valid = 1;
        return;
    }
    double diff = fabs(sample_time - g_expected_sample_time);
    /* >= 1.0 frame gap indicates a HAL overload or USB isoch slip */
    if (diff >= 1.0) {
        atomic_fetch_add_explicit(&g_sample_slips, 1, memory_order_relaxed);
    }
    g_expected_sample_time = sample_time + frames;
}

static void track_sample_time(double sample_time, size_t nbytes)
{
    int bpf = g_bpf;
    if (bpf <= 0 || nbytes == 0) {
        return;
    }
    track_sample_time_frames(sample_time, nbytes / (size_t)bpf);
}

static void render_direct_buffer(char *dst, size_t n)
{
    size_t written = 0;

    /* v1.7.0 ultra-lean fast path: a single atomic load of ctrl_mask skips
     * preroll, stop, clear_next, seek, and pause checks in steady playback. */
    uint32_t ctrl =
        atomic_load_explicit(&g_direct.ctrl_mask, memory_order_acquire);

    if (ctrl != 0u) {
        /* 1. Clock-lock settling pre-roll silence after sample-rate switch */
        if (ctrl & CA_CTRL_PREROLL) {
            size_t pre = atomic_load_explicit(&g_direct.preroll_rem,
                                              memory_order_relaxed);
            if (pre > 0) {
                size_t sil = pre < n ? pre : n;
                memset(dst, 0, sil);
                size_t rem = pre - sil;
                atomic_store_explicit(&g_direct.preroll_rem, rem,
                                      memory_order_relaxed);
                if (rem == 0) {
                    atomic_fetch_and_explicit(&g_direct.ctrl_mask,
                                              ~CA_CTRL_PREROLL,
                                              memory_order_release);
                }
                written += sil;
                if (written >= n) {
                    return;
                }
            } else {
                atomic_fetch_and_explicit(&g_direct.ctrl_mask,
                                          ~CA_CTRL_PREROLL,
                                          memory_order_release);
            }
        }

        /* 2. Direct stop request from control plane */
        if (ctrl & CA_CTRL_STOP) {
            size_t head =
                atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
            atomic_store_explicit(&g_direct.q_tail, head,
                                  memory_order_release);
            atomic_store_explicit(&g_direct.cur_pos, 0, memory_order_release);
            atomic_store_explicit(&g_direct.enabled, 0, memory_order_release);
            atomic_store_explicit(&g_direct.finished, 0, memory_order_release);
            atomic_fetch_and_explicit(
                &g_direct.ctrl_mask,
                ~(CA_CTRL_STOP | CA_CTRL_CLEAR_NEXT | CA_CTRL_SEEK |
                  CA_CTRL_PAUSED),
                memory_order_release);
            memset(dst + written, 0, n - written);
            return;
        }

        /* 3. Cancel all staged tracks ahead of the currently playing one */
        if (ctrl & CA_CTRL_CLEAR_NEXT) {
            size_t tail =
                atomic_load_explicit(&g_direct.q_tail, memory_order_relaxed);
            size_t head =
                atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
            if (tail + 1u < head) {
                atomic_store_explicit(&g_direct.q_head, tail + 1u,
                                      memory_order_release);
            }
            atomic_fetch_and_explicit(&g_direct.ctrl_mask,
                                      ~CA_CTRL_CLEAR_NEXT,
                                      memory_order_release);
        }

        /* 4. Lock-free instant seek (applied even while paused) */
        if (ctrl & CA_CTRL_SEEK) {
            size_t tail =
                atomic_load_explicit(&g_direct.q_tail, memory_order_relaxed);
            size_t head =
                atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
            if (tail < head) {
                size_t tgt = atomic_load_explicit(&g_direct.seek_target,
                                                  memory_order_relaxed);
                CaDirectItem *it = &g_direct.items[tail & CA_DQ_MASK];
                if (tgt > it->len) {
                    tgt = it->len;
                }
                atomic_store_explicit(&g_direct.cur_pos, tgt,
                                      memory_order_release);
                atomic_store_explicit(&g_direct.finished, 0,
                                      memory_order_release);
            }
            atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_SEEK,
                                      memory_order_release);
        }

        /* 5. Paused: clean digital silence, cursor frozen */
        if (ctrl & CA_CTRL_PAUSED) {
            memset(dst + written, 0, n - written);
            return;
        }
    }

    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_relaxed);
    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    if (tail >= head) {
        memset(dst + written, 0, n - written);
        return;
    }

    /* 6. Stream directly from pinned RAM (0-copy, 0-sample multi-track ring) */
    size_t pos =
        atomic_load_explicit(&g_direct.cur_pos, memory_order_relaxed);
    while (written < n) {
        const CaDirectItem *it = &g_direct.items[tail & CA_DQ_MASK];
        size_t rem_track = (pos < it->len) ? (it->len - pos) : 0;
        size_t need = n - written;
        if (rem_track > 0) {
            size_t take = rem_track < need ? rem_track : need;
            memcpy(dst + written, it->ptr + pos, take);
            pos += take;
            written += take;
            atomic_store_explicit(&g_direct.cur_pos, pos,
                                  memory_order_release);
        }
        if (pos >= it->len) {
            size_t next_tail = tail + 1u;
            if (next_tail < head) {
                /* 0-sample, 0-byte-copy gapless handoff inside IOProc! */
                tail = next_tail;
                pos = 0;
                atomic_store_explicit(&g_direct.cur_pos, 0,
                                      memory_order_release);
                atomic_store_explicit(&g_direct.q_tail, tail,
                                      memory_order_release);
                atomic_fetch_add_explicit(&g_direct.transitions, 1,
                                          memory_order_release);
                if (g_direct.items[tail & CA_DQ_MASK].is_ref) {
                    atomic_fetch_add_explicit(&g_direct.zero_copy_handoffs, 1,
                                              memory_order_relaxed);
                }
                continue;
            }
            atomic_store_explicit(&g_direct.finished, 1,
                                  memory_order_release);
            if (written < n) {
                memset(dst + written, 0, n - written);
            }
            break;
        }
    }
}

static void render_ring_buffer(char *dst, size_t n)
{
    size_t written = 0;

    /* Clock-lock settling pre-roll silence also protects ring mode. */
    size_t pre =
        atomic_load_explicit(&g_direct.preroll_rem, memory_order_relaxed);
    if (pre > 0) {
        size_t sil = pre < n ? pre : n;
        memset(dst, 0, sil);
        size_t rem = pre - sil;
        atomic_store_explicit(&g_direct.preroll_rem, rem,
                              memory_order_relaxed);
        if (rem == 0) {
            atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PREROLL,
                                      memory_order_release);
        }
        written += sil;
        if (written >= n) {
            return;
        }
    }

    size_t head =
        atomic_load_explicit(&g_ring.head, memory_order_acquire);
    size_t tail =
        atomic_load_explicit(&g_ring.tail, memory_order_relaxed);
    if (atomic_exchange_explicit(&g_ring.flush_flag, 0,
                                 memory_order_relaxed)) {
        tail = head; /* seek/stop: drop everything queued */
    }
    size_t avail = head - tail;
    size_t need = n - written;
    size_t take = avail < need ? avail : need;
    uint8_t *rbuf = atomic_load_explicit(&g_ring.buf, memory_order_acquire);
    if (take > 0 && rbuf != NULL) {
        size_t pos = tail & g_ring.mask;
        size_t first = take;
        if (first > g_ring.size - pos) {
            first = g_ring.size - pos;
        }
        memcpy(dst + written, rbuf + pos, first);
        if (take > first) {
            memcpy(dst + written + first, rbuf, take - first);
        }
        tail += take;
    }
    if (take < need) {
        memset(dst + written + take, 0, need - take);
        atomic_fetch_add_explicit(&g_ring.underrun_count, 1,
                                  memory_order_relaxed);
    }
    atomic_store_explicit(&g_ring.tail, tail, memory_order_release);
}

/* Real-time bit-exact expansion from source PCM (g_src_channels interleaved)
 * into a multi-channel interleaved hardware buffer (e.g. RME Babyface 12ch).
 * Unused hardware channels are zero-filled; active L/R slots are placed at
 * g_ch_map[0] / g_ch_map[1] with zero malloc, zero locks, and zero float math.
 * Returns number of hardware frames rendered. */
static size_t render_interleaved_multich_ex(char *dst, size_t dst_bytes,
                                            int hw_ch, int direct)
{
    int src_ch = g_src_channels > 0 ? g_src_channels : 2;
    if (hw_ch < src_ch) {
        hw_ch = src_ch;
    }
    int sb = g_hw_sample_bytes > 0 ? g_hw_sample_bytes : 4;
    size_t hw_bpf = (size_t)hw_ch * (size_t)sb;
    size_t src_bpf = (size_t)src_ch * (size_t)sb;
    if (dst == NULL || dst_bytes == 0) {
        return 0;
    }
    if (hw_bpf == 0 || src_bpf == 0 || dst_bytes < hw_bpf) {
        memset(dst, 0, dst_bytes);
        return 0;
    }
    memset(dst, 0, dst_bytes);
    size_t total_frames = dst_bytes / hw_bpf;
    int map0 = (g_ch_map[0] >= 0 && g_ch_map[0] < hw_ch) ? g_ch_map[0] : 0;
    int map1 = (g_ch_map[1] >= 0 && g_ch_map[1] < hw_ch)
                   ? g_ch_map[1]
                   : (hw_ch > 1 ? 1 : 0);

    char tmp[256 * 32]; /* stack scratch: 256 frames up to 8ch × 4B */
    size_t chunk_max = sizeof(tmp) / src_bpf;
    if (chunk_max == 0) {
        return 0;
    }
    size_t done = 0;
    while (done < total_frames) {
        size_t nf = total_frames - done;
        if (nf > chunk_max) {
            nf = chunk_max;
        }
        size_t src_need = nf * src_bpf;
        if (direct) {
            render_direct_buffer(tmp, src_need);
        } else {
            render_ring_buffer(tmp, src_need);
        }
        for (size_t f = 0; f < nf; f++) {
            const char *sp = tmp + f * src_bpf;
            char *dp = dst + (done + f) * hw_bpf;
            if (src_ch == 2) {
                memcpy(dp + (size_t)map0 * (size_t)sb, sp, (size_t)sb);
                memcpy(dp + (size_t)map1 * (size_t)sb, sp + sb, (size_t)sb);
            } else if (src_ch == 1) {
                memcpy(dp + (size_t)map0 * (size_t)sb, sp, (size_t)sb);
                if (hw_ch >= 2 && map1 != map0) {
                    memcpy(dp + (size_t)map1 * (size_t)sb, sp, (size_t)sb);
                }
            } else {
                int copy_ch = src_ch < hw_ch ? src_ch : hw_ch;
                memcpy(dp, sp, (size_t)copy_ch * (size_t)sb);
            }
        }
        done += nf;
    }
    return total_frames;
}

static size_t render_interleaved_multich(char *dst, size_t dst_bytes,
                                         int direct)
{
    return render_interleaved_multich_ex(dst, dst_bytes, g_hw_channels, direct);
}

/* Real-time bit-exact de-interleave from source PCM (g_src_channels) into
 * planar / non-interleaved or multi-mono CoreAudio output buffers.
 * Returns number of hardware frames rendered. */
static size_t render_noninterleaved_buffers(char **bufs, const size_t *sizes,
                                            unsigned int nb, int direct)
{
    int src_ch = g_src_channels > 0 ? g_src_channels : 2;
    int sb = g_hw_sample_bytes > 0 ? g_hw_sample_bytes : 4;
    if (nb == 0 || sb <= 0) {
        return 0;
    }
    for (unsigned int i = 0; i < nb; i++) {
        if (bufs[i] != NULL && sizes[i] > 0) {
            memset(bufs[i], 0, sizes[i]);
        }
    }
    unsigned int map0 = (g_ch_map[0] >= 0 && (unsigned int)g_ch_map[0] < nb)
                            ? (unsigned int)g_ch_map[0]
                            : 0u;
    unsigned int map1 = (g_ch_map[1] >= 0 && (unsigned int)g_ch_map[1] < nb)
                            ? (unsigned int)g_ch_map[1]
                            : (nb > 1u ? 1u : 0u);
    size_t min_bytes = sizes[map0];
    if (src_ch >= 2 && sizes[map1] < min_bytes) {
        min_bytes = sizes[map1];
    }
    size_t total_frames = min_bytes / (size_t)sb;
    size_t src_bpf = (size_t)src_ch * (size_t)sb;
    if (total_frames == 0 || src_bpf == 0) {
        return 0;
    }
    char tmp[256 * 32];
    size_t chunk_max = sizeof(tmp) / src_bpf;
    if (chunk_max == 0) {
        return 0;
    }
    size_t done = 0;
    while (done < total_frames) {
        size_t nf = total_frames - done;
        if (nf > chunk_max) {
            nf = chunk_max;
        }
        size_t src_need = nf * src_bpf;
        if (direct) {
            render_direct_buffer(tmp, src_need);
        } else {
            render_ring_buffer(tmp, src_need);
        }
        for (size_t f = 0; f < nf; f++) {
            const char *sp = tmp + f * src_bpf;
            size_t off = (done + f) * (size_t)sb;
            if (src_ch == 2) {
                if (bufs[map0] != NULL) {
                    memcpy(bufs[map0] + off, sp, (size_t)sb);
                }
                if (bufs[map1] != NULL) {
                    memcpy(bufs[map1] + off, sp + sb, (size_t)sb);
                }
            } else if (src_ch == 1) {
                if (bufs[map0] != NULL) {
                    memcpy(bufs[map0] + off, sp, (size_t)sb);
                }
                if (nb >= 2u && map1 != map0 && bufs[map1] != NULL) {
                    memcpy(bufs[map1] + off, sp, (size_t)sb);
                }
            } else {
                unsigned int copy_ch =
                    ((unsigned int)src_ch < nb) ? (unsigned int)src_ch : nb;
                for (unsigned int c = 0; c < copy_ch; c++) {
                    if (bufs[c] != NULL && off + (size_t)sb <= sizes[c]) {
                        memcpy(bufs[c] + off, sp + (size_t)c * (size_t)sb,
                               (size_t)sb);
                    }
                }
            }
        }
        done += nf;
    }
    return total_frames;
}

int ca_test_render(void *dst, int nbytes)
{
    if (dst == NULL || nbytes <= 0) {
        return 0;
    }
    if (atomic_load_explicit(&g_direct.enabled, memory_order_acquire)) {
        render_direct_buffer((char *)dst, (size_t)nbytes);
    } else {
        render_ring_buffer((char *)dst, (size_t)nbytes);
    }
    return nbytes;
}

int ca_test_render_ex(void *dst, int nbytes, double sample_time)
{
    if (dst == NULL || nbytes <= 0) {
        return 0;
    }
    if (sample_time >= 0.0) {
        track_sample_time(sample_time, (size_t)nbytes);
    }
    return ca_test_render(dst, nbytes);
}

void ca_test_set_hw_layout(int src_channels, int hw_channels,
                           int non_interleaved, int ch_left, int ch_right)
{
    int sc = src_channels > 0 ? src_channels : 2;
    int hc = hw_channels >= sc ? hw_channels : sc;
    int sb = pcm_fmt_bytes(g_dst_pcm_fmt);
    if (sb <= 0) {
        sb = 4;
    }
    g_src_channels = sc;
    g_hw_channels = hc;
    g_hw_non_interleaved = non_interleaved ? 1 : 0;
    g_hw_multi_mono = 0;
    g_hw_sample_bytes = sb;
    g_bpf = sc * sb;
    g_ch_map[0] = (ch_left >= 0 && ch_left < hc) ? ch_left : 0;
    g_ch_map[1] =
        (ch_right >= 0 && ch_right < hc) ? ch_right : (hc > 1 ? 1 : 0);
}

int ca_test_render_multich(void *dst, int nbytes, double sample_time)
{
    if (dst == NULL || nbytes <= 0) {
        return 0;
    }
    int direct =
        atomic_load_explicit(&g_direct.enabled, memory_order_acquire);
    size_t nf = 0;
    if (g_hw_channels > g_src_channels) {
        nf = render_interleaved_multich((char *)dst, (size_t)nbytes, direct);
    } else {
        if (direct) {
            render_direct_buffer((char *)dst, (size_t)nbytes);
        } else {
            render_ring_buffer((char *)dst, (size_t)nbytes);
        }
        nf = g_bpf > 0 ? ((size_t)nbytes / (size_t)g_bpf) : 0;
    }
    if (sample_time >= 0.0 && nf > 0) {
        track_sample_time_frames(sample_time, nf);
    }
    return nbytes;
}

int ca_test_render_planar(void **bufs, const int *sizes, int nb,
                          double sample_time)
{
    if (bufs == NULL || sizes == NULL || nb <= 0) {
        return 0;
    }
    char *ptrs[64];
    size_t lens[64];
    unsigned int count = (nb > 64) ? 64u : (unsigned int)nb;
    for (unsigned int i = 0; i < count; i++) {
        ptrs[i] = (char *)bufs[i];
        lens[i] = (sizes[i] > 0) ? (size_t)sizes[i] : 0;
    }
    int direct =
        atomic_load_explicit(&g_direct.enabled, memory_order_acquire);
    size_t nf = render_noninterleaved_buffers(ptrs, lens, count, direct);
    if (sample_time >= 0.0 && nf > 0) {
        track_sample_time_frames(sample_time, nf);
    }
    return (int)nf;
}

void ca_test_set_format(int bytes_per_frame, int preroll_bytes)
{
    g_bpf = bytes_per_frame > 0 ? bytes_per_frame : 4;
    g_src_channels = 2;
    g_hw_channels = 2;
    g_hw_non_interleaved = 0;
    g_hw_multi_mono = 0;
    g_hw_sample_bytes = g_bpf >= 2 ? (g_bpf / 2) : 2;
    g_ch_map[0] = 0;
    g_ch_map[1] = 1;
    g_sample_time_valid = 0;
    atomic_store_explicit(&g_sample_slips, 0, memory_order_relaxed);
    size_t pb = preroll_bytes > 0 ? (size_t)preroll_bytes : 0;
    atomic_store_explicit(&g_direct.preroll_rem, pb, memory_order_release);
    if (pb > 0) {
        atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_PREROLL,
                                 memory_order_release);
    } else {
        atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PREROLL,
                                  memory_order_release);
    }
}

void ca_test_set_pcm_format(int dst_fmt, int channels, int preroll_bytes)
{
    int sb = pcm_fmt_bytes(dst_fmt);
    if (sb <= 0) {
        dst_fmt = CA_PCM_S32LE;
        sb = 4;
    }
    int ch = channels > 0 ? channels : 2;
    g_dst_pcm_fmt = dst_fmt;
    g_src_channels = ch;
    g_hw_channels = ch;
    g_hw_non_interleaved = 0;
    g_hw_multi_mono = 0;
    g_hw_sample_bytes = sb;
    g_ch_map[0] = 0;
    g_ch_map[1] = ch > 1 ? 1 : 0;
    g_bpf = ch * sb;
    g_sample_time_valid = 0;
    atomic_store_explicit(&g_sample_slips, 0, memory_order_relaxed);
    atomic_store_explicit(&g_direct.transitions, 0, memory_order_relaxed);
    atomic_store_explicit(&g_direct.zero_copy_handoffs, 0,
                          memory_order_relaxed);
    size_t pb = preroll_bytes > 0 ? (size_t)preroll_bytes : 0;
    atomic_store_explicit(&g_direct.preroll_rem, pb, memory_order_release);
    if (pb > 0) {
        atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_PREROLL,
                                 memory_order_release);
    } else {
        atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PREROLL,
                                  memory_order_release);
    }
}

/* ------------------------------------------------------------------ */
/* status & HAL diagnostics reporting                                  */
/* ------------------------------------------------------------------ */

void ca_get_status(CaStatus *out)
{
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    out->underrun_count =
        atomic_load(&g_ring.underrun_count);
    out->device_gone = atomic_load(&g_device_gone);
    out->bytes_written =
        (long long)atomic_load(&g_ring.head);
    out->bytes_consumed =
        (long long)atomic_load(&g_ring.tail);
#ifdef __APPLE__
    extern int ca_fill_platform_status(CaStatus *out); /* internal */
    ca_fill_platform_status(out);
#endif
}

void ca_get_ext_status(CaExtStatus *out)
{
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    out->io_buffer_frames = g_neg_io_frames;
    out->io_buffer_min = g_io_min_frames;
    out->io_buffer_max = g_io_max_frames;
    out->ring_mlocked = g_ring.mlocked;
    out->direct_active =
        atomic_load_explicit(&g_direct.enabled, memory_order_acquire);
    out->direct_paused =
        (atomic_load_explicit(&g_direct.ctrl_mask, memory_order_acquire) &
         CA_CTRL_PAUSED)
            ? 1
            : 0;
    out->direct_finished =
        atomic_load_explicit(&g_direct.finished, memory_order_acquire);
    out->direct_transitions =
        atomic_load_explicit(&g_direct.transitions, memory_order_acquire);
    out->align_high = g_align_high;
    out->app_nap_disabled =
        atomic_load_explicit(&g_app_nap_active, memory_order_acquire);
    out->preroll_rem = (long long)atomic_load_explicit(
        &g_direct.preroll_rem, memory_order_acquire);

    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire);
    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    if (tail < head) {
        const CaDirectItem *it = &g_direct.items[tail & CA_DQ_MASK];
        out->direct_pos = (long long)atomic_load_explicit(
            &g_direct.cur_pos, memory_order_acquire);
        out->direct_len = (long long)it->len;
        out->direct_mlocked = it->is_mlocked;
        out->direct_next_ready = (tail + 1u < head) ? 1 : 0;
    }
}

void ca_get_hal_diag(CaHalDiag *out)
{
    if (out == NULL) {
        return;
    }
    memset(out, 0, sizeof(*out));
    out->device_latency_frames = g_dev_latency;
    out->safety_offset_frames = g_safety_offset;
    out->stream_latency_frames = g_stream_latency;
    out->stream_usage_applied = g_stream_usage_applied;
    out->power_hint_applied = g_power_hint_applied;
    out->sample_slips =
        atomic_load_explicit(&g_sample_slips, memory_order_acquire);
    out->zero_copy_handoffs = atomic_load_explicit(
        &g_direct.zero_copy_handoffs, memory_order_acquire);

    size_t tail =
        atomic_load_explicit(&g_direct.q_tail, memory_order_acquire);
    size_t head =
        atomic_load_explicit(&g_direct.q_head, memory_order_acquire);
    if (atomic_load_explicit(&g_direct.enabled, memory_order_acquire) &&
        tail < head) {
        out->zero_copy_active = g_direct.items[tail & CA_DQ_MASK].is_ref;
        out->queued_tracks =
            (tail + 1u < head) ? (int)(head - tail - 1u) : 0;
    }
#ifdef __APPLE__
    extern double ca_read_actual_sample_rate(void); /* internal */
    out->actual_sample_rate = ca_read_actual_sample_rate();
#endif
}

static int g_last_close_clean = 1;

int ca_last_close_clean(void)
{
    return g_last_close_clean;
}

#ifdef __APPLE__

/* ------------------------------------------------------------------ */
/* macOS App Nap suppression & thread QoS                              */
/* ------------------------------------------------------------------ */

static id g_activity_token = nil;
static IOPMAssertionID g_disp_assert = 0;
static IOPMAssertionID g_sys_assert = 0;

int ca_begin_realtime_activity(void)
{
    extern void *objc_autoreleasePoolPush(void);
    extern void objc_autoreleasePoolPop(void *pool);
    if (g_activity_token == nil) {
        void *pool = objc_autoreleasePoolPush();
        Class cls = objc_getClass("NSProcessInfo");
        if (cls != Nil) {
            typedef id (*msg_id_fn)(id, SEL);
            typedef id (*msg_begin_fn)(id, SEL, uint64_t, id);
            id pinfo = ((msg_id_fn)objc_msgSend)(
                (id)cls, sel_registerName("processInfo"));
            if (pinfo != nil) {
                /* NSActivityUserInitiated (0x00FFFFFFULL) |
                 * NSActivityLatencyCritical (0xFF00000000ULL) — suppresses
                 * macOS App Nap, timer coalescing, and background demotion. */
                uint64_t opts = 0x00FFFFFFULL | 0xFF00000000ULL;
                CFStringRef reason =
                    CFSTR("Pure Player Bit-Perfect Audio Playback");
                id token = ((msg_begin_fn)objc_msgSend)(
                    pinfo,
                    sel_registerName("beginActivityWithOptions:reason:"),
                    opts, (id)reason);
                if (token != nil) {
                    g_activity_token = ((msg_id_fn)objc_msgSend)(
                        token, sel_registerName("retain"));
                    atomic_store_explicit(&g_app_nap_active, 1,
                                          memory_order_release);
                }
            }
        }
        objc_autoreleasePoolPop(pool);
    }
    /* v1.6.0: Native IOKit sleep assertions (eliminates external
     * `caffeinate` child process fork/exec during playback). */
    CFStringRef reason = CFSTR("Pure Player Bit-Perfect Audio Playback");
    if (g_disp_assert == 0) {
        if (IOPMAssertionCreateWithName(
                kIOPMAssertPreventUserIdleDisplaySleep,
                kIOPMAssertionLevelOn, reason, &g_disp_assert) !=
            kIOReturnSuccess) {
            g_disp_assert = 0;
        }
    }
    if (g_sys_assert == 0) {
        if (IOPMAssertionCreateWithName(
                kIOPMAssertPreventUserIdleSystemSleep,
                kIOPMAssertionLevelOn, reason, &g_sys_assert) !=
            kIOReturnSuccess) {
            g_sys_assert = 0;
        }
    }
    if (g_disp_assert != 0 || g_sys_assert != 0) {
        atomic_store_explicit(&g_iokit_sleep_active, 1, memory_order_release);
    }
    return (g_activity_token != nil || g_disp_assert != 0 ||
            g_sys_assert != 0)
               ? CA_OK
               : CA_ERR_INTERNAL;
}

void ca_end_realtime_activity(void)
{
    if (g_disp_assert != 0) {
        (void)IOPMAssertionRelease(g_disp_assert);
        g_disp_assert = 0;
    }
    if (g_sys_assert != 0) {
        (void)IOPMAssertionRelease(g_sys_assert);
        g_sys_assert = 0;
    }
    atomic_store_explicit(&g_iokit_sleep_active, 0, memory_order_release);

    if (g_activity_token == nil) {
        return;
    }
    Class cls = objc_getClass("NSProcessInfo");
    if (cls != Nil) {
        typedef id (*msg_id_fn)(id, SEL);
        typedef void (*msg_void_id_fn)(id, SEL, id);
        typedef void (*msg_void_fn)(id, SEL);
        id pinfo = ((msg_id_fn)objc_msgSend)(
            (id)cls, sel_registerName("processInfo"));
        if (pinfo != nil) {
            ((msg_void_id_fn)objc_msgSend)(
                pinfo, sel_registerName("endActivity:"), g_activity_token);
        }
        ((msg_void_fn)objc_msgSend)(
            g_activity_token, sel_registerName("release"));
    }
    g_activity_token = nil;
    atomic_store_explicit(&g_app_nap_active, 0, memory_order_release);
}

int ca_set_thread_qos(void)
{
    return (pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0) ==
            0)
               ? CA_OK
               : CA_ERR_INTERNAL;
}

/* ------------------------------------------------------------------ */
/* CoreAudio platform state                                            */
/* ------------------------------------------------------------------ */

static AudioDeviceID g_dev = kAudioObjectUnknown;
static char g_open_uid[CA_NAME_LEN]; /* UID currently held under HogMode */
static char g_no_large_io_uid[CA_NAME_LEN]; /* UID where 4096 stalled */
static AudioStreamID g_stream = kAudioObjectUnknown;
static AudioDeviceIOProcID g_ioproc = NULL;
static AudioObjectPropertyScope g_hog_scope;
static int g_listener_added;
static int g_hog_taken;
static int g_rate_changed;
static Float64 g_orig_rate;
static Float64 g_current_rate;
static int g_format_changed;
static AudioStreamBasicDescription g_orig_asbd;
static int g_io_frames_changed;
static UInt32 g_orig_io_frames;
static AudioObjectPropertyScope g_io_scope = kAudioObjectPropertyScopeOutput;
static int g_power_hint_changed;
static UInt32 g_orig_power_hint;
static char g_fmt_tag[CA_FMT_LEN];
static int g_bits;
static int g_channels;
static int g_int_mode;

static int current_format_matches(AudioObjectID dev,
                                  const AudioStreamBasicDescription *want);
static int prop_get(AudioObjectID obj, AudioObjectPropertySelector sel,
                    AudioObjectPropertyScope scope, void *out,
                    UInt32 *size);

double ca_read_actual_sample_rate(void)
{
    if (!atomic_load(&g_open) || g_dev == kAudioObjectUnknown) {
        return 0.0;
    }
    Float64 act = 0.0;
    UInt32 sz = sizeof(act);
    if (prop_get(g_dev, kAudioDevicePropertyActualSampleRate,
                 kAudioObjectPropertyScopeGlobal, &act, &sz) == noErr &&
        act > 0.0) {
        /* Immediately after a sample-rate jump (e.g. 44.1 -> 192 kHz),
         * CoreAudio's PLL estimator can still report the previous rate for a
         * few callbacks; fall back to the locked nominal rate if >5% off. */
        if (g_current_rate <= 0.0 ||
            fabs((double)act - (double)g_current_rate) <=
                (double)g_current_rate * 0.05) {
            return (double)act;
        }
    }
    return (double)g_current_rate;
}

int ca_fill_platform_status(CaStatus *out)
{
    memcpy(out->sample_format, g_fmt_tag, CA_FMT_LEN);
    out->bits_per_channel = g_bits;
    out->bytes_per_frame = g_bpf;
    out->channels = g_channels;
    out->nominal_rate =
        atomic_load(&g_open) ? (int)(g_current_rate + 0.5) : 0;
    out->is_integer_mode = g_int_mode;
    out->is_hog_mode = g_hog_taken;
    return CA_OK;
}

/* ------------------------------------------------------------------ */
/* the real-time consumer: AudioDeviceIOProc                           */
/* (NO malloc / free / lock / log / CF / ObjC below this line)         */
/* ------------------------------------------------------------------ */

static OSStatus ca_io_proc(AudioDeviceID inDevice,
                           const AudioTimeStamp *inNow,
                           const AudioBufferList *inInputData,
                           const AudioTimeStamp *inInputTime,
                           AudioBufferList *outOutputData,
                           const AudioTimeStamp *inOutputTime,
                           void *inClientData)
{
    (void)inDevice;
    (void)inNow;
    (void)inInputData;
    (void)inInputTime;
    (void)inClientData;

    /* v1.6.0: write startup heartbeat ONCE (read-only check on every
     * subsequent callback — zero RMW traffic during steady playback). */
    if (atomic_load_explicit(&g_io_started, memory_order_relaxed) == 0) {
        atomic_store_explicit(&g_io_started, 1, memory_order_release);
        atomic_fetch_add_explicit(&g_io_callbacks, 1, memory_order_relaxed);
    }
    int direct =
        atomic_load_explicit(&g_direct.enabled, memory_order_acquire);

    UInt32 nb = outOutputData->mNumberBuffers;
    size_t rendered_frames = 0;

    int runtime_planar =
        (g_hw_non_interleaved || g_hw_multi_mono ||
         (nb >= (UInt32)g_src_channels && g_src_channels > 1 &&
          outOutputData->mBuffers[0].mNumberChannels == 1u &&
          outOutputData->mBuffers[1].mNumberChannels == 1u));

    if (runtime_planar) {
        char *ptrs[64];
        size_t lens[64];
        UInt32 take = nb < 64u ? nb : 64u;
        for (UInt32 i = 0; i < take; i++) {
            ptrs[i] = (char *)outOutputData->mBuffers[i].mData;
            lens[i] = outOutputData->mBuffers[i].mDataByteSize;
        }
        for (UInt32 i = take; i < nb; i++) {
            char *z = (char *)outOutputData->mBuffers[i].mData;
            size_t zn = outOutputData->mBuffers[i].mDataByteSize;
            if (z != NULL && zn > 0) {
                memset(z, 0, zn);
            }
        }
        rendered_frames =
            render_noninterleaved_buffers(ptrs, lens, (unsigned int)take,
                                          direct);
    } else {
        int single_target = (nb > 1u && g_target_buf_idx < nb);
        for (UInt32 i = 0; i < nb; i++) {
            char *dst = (char *)outOutputData->mBuffers[i].mData;
            size_t n = outOutputData->mBuffers[i].mDataByteSize;
            if (dst == NULL || n == 0) {
                continue;
            }
            if (single_target && i != g_target_buf_idx) {
                memset(dst, 0, n);
                continue;
            }
            UInt32 buf_ch = outOutputData->mBuffers[i].mNumberChannels;
            int eff_hw_ch =
                (buf_ch > 0u) ? (int)buf_ch : g_hw_channels;
            if (eff_hw_ch > g_src_channels) {
                size_t nf = render_interleaved_multich_ex(dst, n, eff_hw_ch,
                                                          direct);
                if (rendered_frames == 0) {
                    rendered_frames = nf;
                }
            } else {
                if (direct) {
                    render_direct_buffer(dst, n);
                } else {
                    render_ring_buffer(dst, n);
                }
                if (rendered_frames == 0 && g_bpf > 0) {
                    rendered_frames = n / (size_t)g_bpf;
                }
            }
        }
    }

    /* v1.7.0: zero-cost hardware sample-time discontinuity monitor */
    if (rendered_frames > 0 && inOutputTime != NULL &&
        (inOutputTime->mFlags & kAudioTimeStampSampleTimeValid) != 0) {
        track_sample_time_frames((double)inOutputTime->mSampleTime,
                                 rendered_frames);
    }
    return noErr;
}

/* ------------------------------------------------------------------ */
/* small CoreAudio helpers (control plane only — CF allowed)           */
/* ------------------------------------------------------------------ */

static int prop_get(AudioObjectID obj, AudioObjectPropertySelector sel,
                    AudioObjectPropertyScope scope, void *out,
                    UInt32 *size)
{
    AudioObjectPropertyAddress a;
    a.mSelector = sel;
    a.mScope = scope;
    a.mElement = kAudioObjectPropertyElementMain;
    return AudioObjectGetPropertyData(obj, &a, 0, NULL, size, out);
}

static int prop_set(AudioObjectID obj, AudioObjectPropertySelector sel,
                    AudioObjectPropertyScope scope, const void *data,
                    UInt32 size)
{
    AudioObjectPropertyAddress a;
    a.mSelector = sel;
    a.mScope = scope;
    a.mElement = kAudioObjectPropertyElementMain;
    return AudioObjectSetPropertyData(obj, &a, 0, NULL, size, data);
}

static int prop_has(AudioObjectID obj, AudioObjectPropertySelector sel,
                    AudioObjectPropertyScope scope)
{
    AudioObjectPropertyAddress a;
    a.mSelector = sel;
    a.mScope = scope;
    a.mElement = kAudioObjectPropertyElementMain;
    return AudioObjectHasProperty(obj, &a);
}

static CFStringRef cf_from_utf8(const char *s)
{
    if (s == NULL) {
        return NULL;
    }
    return CFStringCreateWithCString(kCFAllocatorDefault, s,
                                     kCFStringEncodingUTF8);
}

static int cf_to_utf8(CFStringRef cf, char *out, int cap)
{
    out[0] = '\0';
    if (cf == NULL) {
        return 0;
    }
    if (CFStringGetCString(cf, out, (CFIndex)cap,
                           kCFStringEncodingUTF8)) {
        return 1;
    }
    CFIndex len = CFStringGetLength(cf);
    CFIndex max = CFStringGetMaximumSizeForEncoding(
                      len, kCFStringEncodingUTF8) +
                  1;
    char *tmp = (char *)malloc((size_t)max);
    if (tmp == NULL) {
        return 0;
    }
    int ok = 0;
    if (CFStringGetCString(cf, tmp, max, kCFStringEncodingUTF8)) {
        strncpy(out, tmp, (size_t)(cap - 1));
        out[cap - 1] = '\0';
        ok = 1;
    }
    free(tmp);
    return ok;
}

static CFStringRef prop_copy_cf(AudioObjectID obj,
                                AudioObjectPropertySelector sel,
                                AudioObjectPropertyScope scope)
{
    CFStringRef cf = NULL;
    UInt32 size = sizeof(cf);
    if (prop_get(obj, sel, scope, &cf, &size) != noErr ||
        cf == NULL) {
        return NULL;
    }
    return cf; /* caller releases */
}

static void *prop_read_array(AudioObjectID obj,
                             AudioObjectPropertySelector sel,
                             AudioObjectPropertyScope scope,
                             UInt32 *out_bytes)
{
    AudioObjectPropertyAddress a;
    a.mSelector = sel;
    a.mScope = scope;
    a.mElement = kAudioObjectPropertyElementMain;
    UInt32 size = 0;
    *out_bytes = 0;
    if (AudioObjectGetPropertyDataSize(obj, &a, 0, NULL, &size) !=
            noErr ||
        size == 0) {
        return NULL;
    }
    void *buf = malloc(size);
    if (buf == NULL) {
        return NULL;
    }
    if (AudioObjectGetPropertyData(obj, &a, 0, NULL, &size, buf) !=
        noErr) {
        free(buf);
        return NULL;
    }
    *out_bytes = size;
    return buf;
}

/* ------------------------------------------------------------------ */
/* device listing (JSON)                                               */
/* ------------------------------------------------------------------ */

typedef struct Sb {
    char *p;
    size_t cap;
    size_t len;
    int oom;
} Sb;

static void sb_addf(Sb *sb, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(NULL, 0, fmt, ap);
    va_end(ap);
    if (n < 0) {
        sb->oom = 1;
        return;
    }
    if (sb->len + (size_t)n + 1 > sb->cap) {
        size_t cap = sb->cap ? sb->cap : 4096;
        while (cap < sb->len + (size_t)n + 1) {
            cap *= 2;
        }
        char *np = (char *)realloc(sb->p, cap);
        if (np == NULL) {
            sb->oom = 1;
            return;
        }
        sb->p = np;
        sb->cap = cap;
    }
    va_start(ap, fmt);
    vsnprintf(sb->p + sb->len, sb->cap - sb->len, fmt, ap);
    va_end(ap);
    sb->len += (size_t)n;
}

static void json_escape(const char *src, char *dst, int cap)
{
    int o = 0;
    for (const unsigned char *p = (const unsigned char *)src;
         *p != '\0' && o < cap - 8; p++) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') {
            dst[o++] = '\\';
            dst[o++] = (char)c;
        } else if (c == '\n') {
            dst[o++] = '\\';
            dst[o++] = 'n';
        } else if (c == '\r') {
            dst[o++] = '\\';
            dst[o++] = 'r';
        } else if (c == '\t') {
            dst[o++] = '\\';
            dst[o++] = 't';
        } else if (c < 0x20) {
            o += snprintf(dst + o, cap - o, "\\u%04x", c);
        } else {
            dst[o++] = (char)c;
        }
    }
    dst[o] = '\0';
}

int ca_list_devices(char *buf, int buflen)
{
    ca_clear_error();
    Sb sb = {NULL, 0, 0, 0};
    sb_addf(&sb, "{\"devices\":[");
    const char *sep = "";

    UInt32 dev_bytes = 0;
    AudioDeviceID *devs = (AudioDeviceID *)prop_read_array(
        kAudioObjectSystemObject, kAudioHardwarePropertyDevices,
        kAudioObjectPropertyScopeGlobal, &dev_bytes);
    AudioDeviceID def_out = kAudioObjectUnknown;
    UInt32 dsize = sizeof(def_out);
    if (prop_get(kAudioObjectSystemObject,
                 kAudioHardwarePropertyDefaultOutputDevice,
                 kAudioObjectPropertyScopeGlobal, &def_out,
                 &dsize) != noErr) {
        def_out = kAudioObjectUnknown;
    }

    UInt32 n = devs ? dev_bytes / (UInt32)sizeof(AudioDeviceID) : 0;
    for (UInt32 i = 0; i < n; i++) {
        AudioDeviceID dev = devs[i];

        UInt32 cbytes = 0;
        AudioBufferList *cfg = (AudioBufferList *)prop_read_array(
            dev, kAudioDevicePropertyStreamConfiguration,
            kAudioObjectPropertyScopeOutput, &cbytes);
        int max_ch = 0;
        if (cfg != NULL) {
            UInt32 slots = 0;
            if (cbytes >= (UInt32)sizeof(AudioBufferList)) {
                slots = 1u +
                        (cbytes - (UInt32)sizeof(AudioBufferList)) /
                            (UInt32)sizeof(AudioBuffer);
            }
            UInt32 nb = cfg->mNumberBuffers;
            if (nb > slots) {
                nb = slots;
            }
            for (UInt32 b = 0; b < nb; b++) {
                max_ch += (int)cfg->mBuffers[b].mNumberChannels;
            }
            free(cfg);
        }
        if (max_ch <= 0) {
            continue;
        }

        char name[CA_NAME_LEN];
        CFStringRef cf_name = prop_copy_cf(
            dev, kAudioDevicePropertyDeviceNameCFString,
            kAudioObjectPropertyScopeGlobal);
        if (!cf_to_utf8(cf_name, name, (int)sizeof(name))) {
            strcpy(name, "Unknown device");
        }
        if (cf_name != NULL) {
            CFRelease(cf_name);
        }
        char uid[CA_NAME_LEN];
        CFStringRef cf_uid = prop_copy_cf(
            dev, kAudioDevicePropertyDeviceUID,
            kAudioObjectPropertyScopeGlobal);
        int uid_ok = cf_to_utf8(cf_uid, uid, (int)sizeof(uid));
        if (cf_uid != NULL) {
            CFRelease(cf_uid);
        }
        if (!uid_ok) {
            continue;
        }
        char esc_name[CA_NAME_LEN * 2];
        char esc_uid[CA_NAME_LEN * 2];
        json_escape(name, esc_name, (int)sizeof(esc_name));
        json_escape(uid, esc_uid, (int)sizeof(esc_uid));

        UInt32 tr = 0;
        UInt32 tsize = sizeof(tr);
        (void)prop_get(dev, kAudioDevicePropertyTransportType,
                       kAudioObjectPropertyScopeGlobal, &tr,
                       &tsize);

        sb_addf(&sb,
                "%s{\"id\":\"%s\",\"name\":\"%s\","
                "\"device_id\":%u,\"channels\":%d,",
                sep, esc_uid, esc_name, (unsigned)dev, max_ch);
        UInt32 rbytes = 0;
        AudioValueRange *rates = (AudioValueRange *)prop_read_array(
            dev, kAudioDevicePropertyAvailableNominalSampleRates,
            kAudioObjectPropertyScopeGlobal, &rbytes);
        sb_addf(&sb, "\"rates\":[");
        if (rates != NULL) {
            UInt32 nr = rbytes / (UInt32)sizeof(AudioValueRange);
            static const int kStdRates[] = {
                44100, 48000, 88200, 96000, 176400, 192000,
                352800, 384000, 705600, 768000
            };
            int emitted = 0;
            for (UInt32 r = 0; r < nr; r++) {
                int lo = (int)(rates[r].mMinimum + 0.5);
                int hi = (int)(rates[r].mMaximum + 0.5);
                if (hi <= lo) {
                    sb_addf(&sb, "%s%d", emitted ? "," : "", lo);
                    emitted = 1;
                } else {
                    sb_addf(&sb, "%s%d", emitted ? "," : "", lo);
                    emitted = 1;
                    for (size_t k = 0;
                         k < sizeof(kStdRates) / sizeof(kStdRates[0]);
                         k++) {
                        int sr = kStdRates[k];
                        if (sr > lo && sr < hi) {
                            sb_addf(&sb, ",%d", sr);
                        }
                    }
                    sb_addf(&sb, ",%d", hi);
                }
            }
            free(rates);
        }
        sb_addf(&sb, "],\"is_default\":%s,\"transport\":%u}",
                dev == def_out ? "true" : "false", (unsigned)tr);
        sep = ",";
    }
    free(devs);
    sb_addf(&sb, "]}");

    if (sb.oom || sb.p == NULL) {
        free(sb.p);
        ca_set_error("device list allocation failed");
        return CA_ERR_NOMEM;
    }
    int need = (int)sb.len;
    if (buf == NULL || buflen <= need) {
        free(sb.p);
        return need;
    }
    memcpy(buf, sb.p, sb.len + 1);
    free(sb.p);
    return CA_OK;
}

/* ------------------------------------------------------------------ */
/* physical-format selection (Integer Mode + S24-in-S32 for DDCs)      */
/* ------------------------------------------------------------------ */

static int fmt_is_s24_in_32(const AudioStreamBasicDescription *f)
{
    if ((f->mFormatFlags & kAudioFormatFlagIsFloat) != 0 ||
        f->mBitsPerChannel != 24) {
        return 0;
    }
    int non_il = (f->mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0;
    UInt32 expect = non_il ? 4u : (f->mChannelsPerFrame * 4u);
    return f->mBytesPerFrame == expect;
}

static int fmt_sample_bytes(const AudioStreamBasicDescription *f)
{
    int non_il = (f->mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0;
    if (non_il) {
        return (int)f->mBytesPerFrame;
    }
    if (f->mChannelsPerFrame > 0 &&
        (f->mBytesPerFrame % f->mChannelsPerFrame) == 0) {
        return (int)(f->mBytesPerFrame / f->mChannelsPerFrame);
    }
    return (int)(f->mBitsPerChannel / 8);
}

static int fmt_score(const AudioStreamRangedDescription *r, int rate,
                     int ch, int bits)
{
    const AudioStreamBasicDescription *f = &r->mFormat;
    if (f->mFormatID != kAudioFormatLinearPCM) {
        return 0;
    }
    if (f->mSampleRate != 0.0 &&
        !(r->mSampleRateRange.mMinimum <= (Float64)rate + 0.5 &&
          (Float64)rate - 0.5 <= r->mSampleRateRange.mMaximum)) {
        return 0;
    }
    int hw_ch = (int)f->mChannelsPerFrame;
    if (hw_ch < ch || hw_ch > 64) {
        return 0;
    }
    if (f->mFramesPerPacket != 1 || f->mBitsPerChannel == 0) {
        return 0;
    }
    if (f->mBitsPerChannel % 8 != 0) {
        return 0;
    }
    int is_float = (f->mFormatFlags & kAudioFormatFlagIsFloat) != 0;
    int be = (f->mFormatFlags & kAudioFormatFlagIsBigEndian) != 0;
    int non_il = (f->mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0;
    if (be) {
        return 0;
    }
    UInt32 slot = f->mBitsPerChannel / 8;
    UInt32 packed_bpf = non_il ? slot : (f->mChannelsPerFrame * slot);
    int is_packed = (f->mBytesPerFrame == packed_bpf);
    /* v1.5.0: support 24-bit integer inside 32-bit container (commonly
     * exposed by USB Audio Class 2.0 DDCs such as M2TECH hiFace Evo Two). */
    int is_s24_in_32 = fmt_is_s24_in_32(f);
    if (!is_packed && !is_s24_in_32) {
        return 0;
    }
    /* Prefer exact channel match (2ch stereo DACs) first; fall back cleanly
     * to multi-channel studio interfaces (e.g. RME Babyface 12ch/10ch/6ch)
     * favoring the narrowest stream that covers `ch`. */
    int ch_bonus = (hw_ch == ch) ? 500 : (400 - (hw_ch - ch));
    if (ch_bonus < 0) {
        ch_bonus = 0;
    }
    int il_bonus = non_il ? 0 : 50;

    if (!is_float) {
        if ((f->mFormatFlags & kAudioFormatFlagIsSignedInteger) == 0) {
            return 0;
        }
        int w = (int)f->mBitsPerChannel;
        if (w != 16 && w != 24 && w != 32) {
            return 0;
        }
        if (w < bits) {
            return 0; /* never drop source bits */
        }
        /* NonMixable Integer Mode is true hardware bit-perfect integer.
         * Mixable Integer is scored below Float32 because CoreAudio HAL
         * requires Float32 in IOProc whenever a stream is Mixable. */
        int base = (f->mFormatFlags & kAudioFormatFlagIsNonMixable)
                       ? 3000
                       : 1500;
        return base + ch_bonus + il_bonus + w - (is_s24_in_32 ? 1 : 0);
    }
    if (is_packed && f->mBitsPerChannel == 32) {
        return 2000 + ch_bonus + il_bonus + 32; /* Mixable float32 */
    }
    return 0;
}

static int fmt_code_of(const AudioStreamBasicDescription *f)
{
    if ((f->mFormatFlags & kAudioFormatFlagIsFloat) != 0) {
        return CA_PCM_F32LE;
    }
    if (fmt_is_s24_in_32(f)) {
        int hi = (f->mFormatFlags & kAudioFormatFlagIsAlignedHigh) != 0;
        return hi ? CA_PCM_S24_4H : CA_PCM_S24_4L;
    }
    switch (f->mBitsPerChannel) {
    case 16: return CA_PCM_S16LE;
    case 24: return CA_PCM_S24_3LE;
    default: return CA_PCM_S32LE;
    }
}

/* v1.6.0: ensure hardware output is unmuted and at 0.0 dB (1.0 scalar) if
 * the device exposes writable volume/mute controls (RME ADI-2/4 Pro SE
 * exposes none, so this safely no-ops on pure bit-perfect DACs while
 * protecting UAC2 DACs/DDCs whose USB mixer was left attenuated). */
static void ensure_unity_hardware_gain(AudioDeviceID dev)
{
    static const AudioObjectPropertyElement elems[3] = {
        kAudioObjectPropertyElementMain, 1, 2
    };
    for (int i = 0; i < 3; i++) {
        AudioObjectPropertyAddress ma = {
            kAudioDevicePropertyMute,
            kAudioObjectPropertyScopeOutput,
            elems[i]
        };
        Boolean settable = false;
        if (AudioObjectHasProperty(dev, &ma) &&
            AudioObjectIsPropertySettable(dev, &ma, &settable) == noErr &&
            settable) {
            UInt32 muted = 0;
            UInt32 msz = sizeof(muted);
            if (AudioObjectGetPropertyData(dev, &ma, 0, NULL, &msz, &muted) ==
                    noErr &&
                muted != 0) {
                UInt32 zero = 0;
                (void)AudioObjectSetPropertyData(dev, &ma, 0, NULL,
                                                 (UInt32)sizeof(zero), &zero);
            }
        }
        AudioObjectPropertyAddress va = {
            kAudioDevicePropertyVolumeScalar,
            kAudioObjectPropertyScopeOutput,
            elems[i]
        };
        settable = false;
        if (AudioObjectHasProperty(dev, &va) &&
            AudioObjectIsPropertySettable(dev, &va, &settable) == noErr &&
            settable) {
            Float32 vol = 1.0f;
            UInt32 vsz = sizeof(vol);
            if (AudioObjectGetPropertyData(dev, &va, 0, NULL, &vsz, &vol) ==
                    noErr &&
                vol < 0.9999f) {
                Float32 unity = 1.0f;
                (void)AudioObjectSetPropertyData(dev, &va, 0, NULL,
                                                 (UInt32)sizeof(unity), &unity);
            }
        }
    }
}

static void fmt_tag_of(const AudioStreamBasicDescription *f,
                       char *tag, int *out_align_high)
{
    if (out_align_high != NULL) {
        *out_align_high = 1;
    }
    if ((f->mFormatFlags & kAudioFormatFlagIsFloat) != 0) {
        strcpy(tag, "F32LE");
        return;
    }
    if (fmt_is_s24_in_32(f)) {
        int hi = (f->mFormatFlags & kAudioFormatFlagIsAlignedHigh) != 0;
        if (out_align_high != NULL) {
            *out_align_high = hi;
        }
        strcpy(tag, hi ? "S24_4H" : "S24_4L");
        return;
    }
    switch (f->mBitsPerChannel) {
    case 16: strcpy(tag, "S16LE"); break;
    case 24: strcpy(tag, "S24_3LE"); break;
    default: strcpy(tag, "S32LE"); break;
    }
}

static int current_format_matches(AudioObjectID dev,
                                  const AudioStreamBasicDescription *want)
{
    UInt32 sbytes = 0;
    AudioObjectID *streams = (AudioObjectID *)prop_read_array(
        dev, kAudioDevicePropertyStreams,
        kAudioObjectPropertyScopeOutput, &sbytes);
    if (streams == NULL) {
        return 0;
    }
    UInt32 ns = sbytes / (UInt32)sizeof(AudioObjectID);
    int found = 0;
    for (UInt32 i = 0; i < ns && !found; i++) {
        AudioStreamBasicDescription asbd;
        UInt32 asize = sizeof(asbd);
        if (prop_get(streams[i], kAudioStreamPropertyPhysicalFormat,
                     kAudioObjectPropertyScopeGlobal, &asbd,
                     &asize) != noErr) {
            continue;
        }
        static const UInt32 fmt_flag_mask =
            kAudioFormatFlagIsFloat | kAudioFormatFlagIsSignedInteger |
            kAudioFormatFlagIsBigEndian | kAudioFormatFlagIsNonMixable |
            kAudioFormatFlagIsAlignedHigh;
        if (asbd.mSampleRate == want->mSampleRate &&
            asbd.mChannelsPerFrame == want->mChannelsPerFrame &&
            asbd.mBitsPerChannel == want->mBitsPerChannel &&
            asbd.mBytesPerFrame == want->mBytesPerFrame &&
            asbd.mFormatID == want->mFormatID &&
            (asbd.mFormatFlags & fmt_flag_mask) ==
                (want->mFormatFlags & fmt_flag_mask)) {
            found = 1;
        }
    }
    free(streams);
    return found;
}

static OSStatus ca_device_went_away(AudioObjectID inObjectID,
                                    UInt32 inNumberAddresses,
                                    const AudioObjectPropertyAddress
                                        *inAddresses,
                                    void *inClientData)
{
    (void)inObjectID;
    (void)inNumberAddresses;
    (void)inAddresses;
    (void)inClientData;
    atomic_store(&g_device_gone, 1);
    return noErr;
}

/* ------------------------------------------------------------------ */
/* ca_open / ca_close                                                  */
/* ------------------------------------------------------------------ */

/* Wait for CoreAudio hardware IO to report stopped (DeviceIsRunning == 0)
 * before mutating stream formats or relinquishing HogMode. */
static void wait_device_stopped(AudioDeviceID dev, int max_ms)
{
    if (dev == kAudioObjectUnknown || max_ms <= 0) {
        return;
    }
    int waited = 0;
    while (waited < max_ms) {
        UInt32 running = 0;
        UInt32 rsz = sizeof(running);
        int ok =
            (prop_get(dev, kAudioDevicePropertyDeviceIsRunning,
                      kAudioObjectPropertyScopeOutput, &running,
                      &rsz) == noErr) ||
            (prop_get(dev, kAudioDevicePropertyDeviceIsRunning,
                      kAudioObjectPropertyScopeGlobal, &running,
                      &rsz) == noErr);
        if (!ok || running == 0) {
            return;
        }
        sleep_ms(10);
        waited += 10;
    }
}

/* Restore a MIXABLE physical format at the CURRENT sample rate before
 * releasing HogMode so shared macOS CoreAudio clients (QAudioSink / AUHAL)
 * never receive Float32 into a stream stuck in NonMixable Integer Mode.
 * Crucially, NominalSampleRate is NEVER changed here — avoiding the USB
 * clock downgrade that deadlocks XMOS UAC2 DDCs (M2TECH hiFace Evo Two).
 *
 * Returns 1 once PhysicalFormat is confirmed Mixable (NonMixable bit == 0),
 * or 0 if the stream remained NonMixable after bounded retries. */
static int restore_mixable_stream(AudioStreamID stream, Float64 cur_rate,
                                  int ch,
                                  const AudioStreamBasicDescription *orig)
{
    if (stream == kAudioObjectUnknown) {
        return 1;
    }
    AudioStreamBasicDescription now_asbd;
    UInt32 nsize = sizeof(now_asbd);
    if (prop_get(stream, kAudioStreamPropertyPhysicalFormat,
                 kAudioObjectPropertyScopeGlobal, &now_asbd,
                 &nsize) != noErr) {
        return 1;
    }
    if ((now_asbd.mFormatFlags & kAudioFormatFlagIsNonMixable) == 0) {
        return 1; /* already mixable */
    }
    Float64 rate = (cur_rate > 0.0) ? cur_rate : now_asbd.mSampleRate;
    /* Prefer this stream's own channel count (e.g. 12ch on RME Babyface)
     * rather than the source track's 2ch count so multi-channel interfaces
     * always locate their native Mixable physical format on close. */
    int want_ch = (now_asbd.mChannelsPerFrame > 0)
                      ? (int)now_asbd.mChannelsPerFrame
                      : ch;
    if (rate <= 0.0 || want_ch <= 0) {
        return 0;
    }

    AudioStreamBasicDescription target;
    memset(&target, 0, sizeof(target));
    int have_target = 0;

    /* Fast path: original format was mixable at the same rate & channels. */
    if (orig != NULL && orig->mFormatID == kAudioFormatLinearPCM &&
        (orig->mFormatFlags & kAudioFormatFlagIsNonMixable) == 0 &&
        (int)orig->mChannelsPerFrame == want_ch &&
        fabs(orig->mSampleRate - rate) <= 0.5) {
        target = *orig;
        target.mSampleRate = rate;
        have_target = 1;
    }

    /* Otherwise pick the best MIXABLE format at the exact current rate
     * (prefer Float32 mixable, else widest SignedInt mixable). */
    if (!have_target) {
        UInt32 fbytes = 0;
        AudioStreamRangedDescription *fmts =
            (AudioStreamRangedDescription *)prop_read_array(
                stream, kAudioStreamPropertyAvailablePhysicalFormats,
                kAudioObjectPropertyScopeGlobal, &fbytes);
        if (fmts != NULL) {
            UInt32 nf = fbytes / (UInt32)sizeof(AudioStreamRangedDescription);
            int best_sc = 0;
            for (UInt32 i = 0; i < nf; i++) {
                const AudioStreamBasicDescription *f = &fmts[i].mFormat;
                if (f->mFormatID != kAudioFormatLinearPCM) {
                    continue;
                }
                if ((f->mFormatFlags & kAudioFormatFlagIsNonMixable) != 0) {
                    continue;
                }
                if ((int)f->mChannelsPerFrame != want_ch) {
                    continue;
                }
                if (f->mSampleRate != 0.0 &&
                    !(fmts[i].mSampleRateRange.mMinimum <= rate + 0.5 &&
                      rate - 0.5 <= fmts[i].mSampleRateRange.mMaximum)) {
                    continue;
                }
                int sc = ((f->mFormatFlags & kAudioFormatFlagIsFloat) != 0)
                             ? 200 + (int)f->mBitsPerChannel
                             : 100 + (int)f->mBitsPerChannel;
                if (sc > best_sc) {
                    best_sc = sc;
                    target = *f;
                    target.mSampleRate = rate;
                    have_target = 1;
                }
            }
            free(fmts);
        }
    }

    if (!have_target) {
        ca_set_error("ca_close: no mixable format at %.0fHz/%dch", rate, want_ch);
        return 0;
    }

    /* Set + poll until CoreAudio HAL confirms NonMixable == 0 (up to 3 tries,
     * ~600 ms total) so HogMode is never released mid-format-transition. */
    for (int attempt = 0; attempt < 3; attempt++) {
        OSStatus st = prop_set(stream, kAudioStreamPropertyPhysicalFormat,
                               kAudioObjectPropertyScopeGlobal, &target,
                               (UInt32)sizeof(target));
        int waited = 0;
        while (waited <= 200) {
            sleep_ms(20);
            waited += 20;
            AudioStreamBasicDescription chk;
            UInt32 csz = sizeof(chk);
            if (prop_get(stream, kAudioStreamPropertyPhysicalFormat,
                         kAudioObjectPropertyScopeGlobal, &chk,
                         &csz) == noErr &&
                (chk.mFormatFlags & kAudioFormatFlagIsNonMixable) == 0) {
                return 1;
            }
        }
        if (st != noErr) {
            sleep_ms(30);
        }
    }
    ca_set_error("ca_close: stream remained NonMixable after restore");
    return 0;
}

static int restore_mixable_all_streams(AudioDeviceID dev,
                                       AudioStreamID primary,
                                       Float64 cur_rate, int ch,
                                       const AudioStreamBasicDescription *orig)
{
    int all_ok = 1;
    if (primary != kAudioObjectUnknown) {
        if (!restore_mixable_stream(primary, cur_rate, ch, orig)) {
            all_ok = 0;
        }
    }
    if (dev == kAudioObjectUnknown) {
        return all_ok;
    }
    UInt32 sbytes = 0;
    AudioObjectID *streams = (AudioObjectID *)prop_read_array(
        dev, kAudioDevicePropertyStreams,
        kAudioObjectPropertyScopeOutput, &sbytes);
    if (streams == NULL) {
        return all_ok;
    }
    UInt32 ns = sbytes / (UInt32)sizeof(AudioObjectID);
    for (UInt32 i = 0; i < ns; i++) {
        AudioStreamID sid = (AudioStreamID)streams[i];
        if (sid == primary) {
            continue;
        }
        if (!restore_mixable_stream(sid, cur_rate, ch, NULL)) {
            all_ok = 0;
        }
    }
    free(streams);
    return all_ok;
}

static int release_hog_verified(AudioDeviceID dev,
                                AudioObjectPropertyScope primary_scope)
{
    if (dev == kAudioObjectUnknown) {
        return 1;
    }
    pid_t me = getpid();
    AudioObjectPropertyScope scopes[2] = {
        primary_scope,
        (primary_scope == kAudioObjectPropertyScopeGlobal)
            ? kAudioObjectPropertyScopeOutput
            : kAudioObjectPropertyScopeGlobal
    };
    int all_ok = 1;
    for (int s = 0; s < 2; s++) {
        AudioObjectPropertyScope sc = scopes[s];
        if (!prop_has(dev, kAudioDevicePropertyHogMode, sc)) {
            continue;
        }
        pid_t holder = -1;
        UInt32 hsz = sizeof(holder);
        if (prop_get(dev, kAudioDevicePropertyHogMode, sc, &holder, &hsz) ==
                noErr &&
            holder != me) {
            continue;
        }
        int released = 0;
        for (int attempt = 0; attempt < 3 && !released; attempt++) {
            pid_t off = -1;
            (void)prop_set(dev, kAudioDevicePropertyHogMode, sc, &off,
                           (UInt32)sizeof(off));
            int waited = 0;
            while (waited <= 200) {
                sleep_ms(20);
                waited += 20;
                pid_t now_h = -1;
                UInt32 nsz = sizeof(now_h);
                if (prop_get(dev, kAudioDevicePropertyHogMode, sc, &now_h,
                             &nsz) == noErr &&
                    now_h != me) {
                    released = 1;
                    break;
                }
            }
        }
        if (!released) {
            all_ok = 0;
            ca_set_error("ca_close: HogMode still held by pid %d", (int)me);
        }
    }
    return all_ok;
}

void ca_close(void)
{
    g_last_close_clean = 1;
    if (!g_dirty) {
        return;
    }
    if (atomic_exchange(&g_open, 0)) {
        sleep_ms(15);
    }
    if (g_ioproc != NULL) {
        if (g_io_started_hw) {
            (void)AudioDeviceStop(g_dev, g_ioproc);
            g_io_started_hw = 0;
            /* Wait until CoreAudio HAL reports DeviceIsRunning == 0 before
             * tearing down IOProc or mutating stream formats. */
            wait_device_stopped(g_dev, 400);
        }
        (void)AudioDeviceDestroyIOProcID(g_dev, g_ioproc);
        g_ioproc = NULL;
        /* Let USB Audio / XMOS DMA wind down before restoring device props */
        sleep_ms(30);
    }
    atomic_store_explicit(&g_io_started, 0, memory_order_release);
    atomic_store_explicit(&g_ioproc_running, 0, memory_order_release);
    atomic_store_explicit(&g_direct.preroll_rem, 0, memory_order_relaxed);
    atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PREROLL,
                              memory_order_release);
    g_sample_time_valid = 0;
    atomic_store_explicit(&g_sample_slips, 0, memory_order_relaxed);
    direct_force_release_all();
    ca_end_realtime_activity();

    if (g_power_hint_changed) {
        (void)prop_set(kAudioObjectSystemObject,
                       kAudioHardwarePropertyPowerHint,
                       kAudioObjectPropertyScopeGlobal, &g_orig_power_hint,
                       (UInt32)sizeof(g_orig_power_hint));
        g_power_hint_changed = 0;
        g_orig_power_hint = 0;
    }
    g_power_hint_applied = 0;
    g_stream_usage_applied = 0;
    g_target_buf_idx = 0;
    g_dev_latency = 0;
    g_safety_offset = 0;
    g_stream_latency = 0;

    if (g_listener_added) {
        AudioObjectPropertyAddress alive_addr = {
            kAudioDevicePropertyDeviceIsAlive,
            kAudioObjectPropertyScopeGlobal,
            kAudioObjectPropertyElementMain
        };
        (void)AudioObjectRemovePropertyListener(
            g_dev, &alive_addr, ca_device_went_away, NULL);
        g_listener_added = 0;
    }
    if (g_io_frames_changed && g_orig_io_frames > 0) {
        (void)prop_set(g_dev, kAudioDevicePropertyBufferFrameSize,
                       g_io_scope, &g_orig_io_frames,
                       (UInt32)sizeof(g_orig_io_frames));
        g_io_frames_changed = 0;
        g_orig_io_frames = 0;
        sleep_ms(20);
    }
    /* v1.5.1 + v1.7.1: exit NonMixable Integer Mode back to a Mixable
     * physical format at the SAME sample rate AND verify completion before
     * releasing HogMode so Desktop / Radio AUHAL (QAudioSink) never collides
     * with a NonMixable stream (prevents AudioOutputUnitStart failed: 35).
     * NominalSampleRate is intentionally NOT rolled back (protects XMOS
     * UAC2 DDCs such as M2TECH hiFace Evo Two from rate-downgrade lockups). */
    int mix_ok = restore_mixable_all_streams(
        g_dev, g_stream, g_current_rate, g_channels,
        g_format_changed ? &g_orig_asbd : NULL);
    g_format_changed = 0;
    g_rate_changed = 0;
    int hog_ok = 1;
    if (g_hog_taken) {
        hog_ok = release_hog_verified(g_dev, g_hog_scope);
        g_hog_taken = 0;
        /* Give coreaudiod time to rebuild the shared mixer after Hog release */
        sleep_ms(120);
    }
    g_last_close_clean = (mix_ok && hog_ok) ? 1 : 0;
    if (!g_last_close_clean && g_error[0] == '\0') {
        ca_set_error("ca_close: incomplete release (mixable=%d hog=%d)",
                     mix_ok, hog_ok);
    }
    ring_free();
    g_dev = kAudioObjectUnknown;
    g_open_uid[0] = '\0';
    g_stream = kAudioObjectUnknown;
    g_bpf = 0;
    g_src_channels = 2;
    g_hw_channels = 2;
    g_hw_non_interleaved = 0;
    g_hw_multi_mono = 0;
    g_hw_sample_bytes = 4;
    g_ch_map[0] = 0;
    g_ch_map[1] = 1;
    g_num_out_streams = 0;
    g_dst_pcm_fmt = CA_PCM_S32LE;
    g_ring_target_bytes = 0;
    g_bits = 0;
    g_channels = 0;
    g_int_mode = 0;
    g_neg_io_frames = 0;
    g_io_min_frames = 0;
    g_io_max_frames = 0;
    g_align_high = 1;
    g_current_rate = 0.0;
    memset(g_fmt_tag, 0, sizeof(g_fmt_tag));
    memset(&g_orig_asbd, 0, sizeof(g_orig_asbd));
    g_dirty = 0;
}

static void resolve_preferred_stereo_channels(AudioDeviceID dev, int hw_ch)
{
    g_ch_map[0] = 0;
    g_ch_map[1] = (hw_ch > 1) ? 1 : 0;
    if (dev == kAudioObjectUnknown || hw_ch <= 2) {
        return;
    }
    UInt32 pref[2] = {0, 0};
    UInt32 psz = sizeof(pref);
    if (prop_get(dev, kAudioDevicePropertyPreferredChannelsForStereo,
                 kAudioObjectPropertyScopeOutput, pref, &psz) == noErr &&
        psz >= sizeof(pref) && pref[0] >= 1u && pref[1] >= 1u &&
        (int)pref[0] <= hw_ch && (int)pref[1] <= hw_ch &&
        pref[0] != pref[1]) {
        g_ch_map[0] = (int)(pref[0] - 1u);
        g_ch_map[1] = (int)(pref[1] - 1u);
    }
}

static void apply_ioproc_stream_usage(AudioDeviceID dev,
                                      AudioDeviceIOProcID ioproc,
                                      UInt32 ns)
{
    g_stream_usage_applied = (ns <= 1u) ? 1 : 0;
    if (ns <= 1u || ioproc == NULL ||
        !prop_has(dev, kAudioDevicePropertyIOProcStreamUsage,
                  kAudioObjectPropertyScopeOutput)) {
        return;
    }
    size_t usz = offsetof(AudioHardwareIOProcStreamUsage, mStreamIsOn) +
                 (size_t)ns * sizeof(UInt32);
    AudioHardwareIOProcStreamUsage *usage =
        (AudioHardwareIOProcStreamUsage *)calloc(1, usz);
    if (usage == NULL) {
        return;
    }
    usage->mIOProc = (void *)ioproc;
    usage->mNumberStreams = ns;
    if (g_hw_multi_mono) {
        if (g_ch_map[0] >= 0 && (UInt32)g_ch_map[0] < ns) {
            usage->mStreamIsOn[g_ch_map[0]] = 1;
        }
        if (g_ch_map[1] >= 0 && (UInt32)g_ch_map[1] < ns) {
            usage->mStreamIsOn[g_ch_map[1]] = 1;
        }
    } else if (g_target_buf_idx < ns) {
        usage->mStreamIsOn[g_target_buf_idx] = 1;
    }
    if (prop_set(dev, kAudioDevicePropertyIOProcStreamUsage,
                 kAudioObjectPropertyScopeOutput, usage,
                 (UInt32)usz) == noErr) {
        g_stream_usage_applied = 1;
    }
    free(usage);
}

static void configure_io_buffer_frames(AudioDeviceID dev, int preserve_orig)
{
    g_neg_io_frames = 0;
    g_io_min_frames = 0;
    g_io_max_frames = 0;
    if (!preserve_orig) {
        g_io_frames_changed = 0;
        g_orig_io_frames = 0;
    }

    AudioValueRange range = {0.0, 0.0};
    UInt32 rsize = sizeof(range);
    int has_range =
        (prop_get(dev, kAudioDevicePropertyBufferFrameSizeRange,
                  kAudioObjectPropertyScopeOutput, &range, &rsize) == noErr) ||
        (prop_get(dev, kAudioDevicePropertyBufferFrameSizeRange,
                  kAudioObjectPropertyScopeGlobal, &range, &rsize) == noErr);
    if (has_range) {
        g_io_min_frames = (int)(range.mMinimum + 0.5);
        g_io_max_frames = (int)(range.mMaximum + 0.5);
    }

    UInt32 cur_frames = 0;
    UInt32 csize = sizeof(cur_frames);
    AudioObjectPropertyScope scope = kAudioObjectPropertyScopeOutput;
    if (prop_get(dev, kAudioDevicePropertyBufferFrameSize, scope,
                 &cur_frames, &csize) != noErr) {
        scope = kAudioObjectPropertyScopeGlobal;
        csize = sizeof(cur_frames);
        if (prop_get(dev, kAudioDevicePropertyBufferFrameSize, scope,
                     &cur_frames, &csize) != noErr) {
            return;
        }
    }
    if (!preserve_orig || g_orig_io_frames == 0) {
        g_orig_io_frames = cur_frames;
    }
    g_io_scope = scope;
    g_neg_io_frames = (int)cur_frames;

    if (g_pref_io_frames < 0) {
        if (preserve_orig && g_io_frames_changed && g_orig_io_frames > 0 &&
            cur_frames != g_orig_io_frames) {
            if (prop_set(dev, kAudioDevicePropertyBufferFrameSize, scope,
                         &g_orig_io_frames,
                         (UInt32)sizeof(g_orig_io_frames)) == noErr) {
                g_neg_io_frames = (int)g_orig_io_frames;
                g_io_frames_changed = 0;
            }
        }
        return; /* keep OS default */
    }
    if (g_pref_io_frames == 0 && g_no_large_io_uid[0] != '\0' &&
        strcmp(g_no_large_io_uid, g_open_uid) == 0) {
        /* This USB device previously stalled at Auto-Max (4096) and fell
         * back to OS default — stay on its stable default frame size. */
        return;
    }

    int target = g_pref_io_frames;
    if (target == 0) {
        /* Auto-Max: largest quiet audiophile IO size up to 4096 frames */
        target = (g_io_max_frames > 0)
                     ? (g_io_max_frames < 4096 ? g_io_max_frames : 4096)
                     : 2048;
    }
    if (g_io_min_frames > 0 && target < g_io_min_frames) {
        target = g_io_min_frames;
    }
    if (g_io_max_frames > 0 && target > g_io_max_frames) {
        target = g_io_max_frames;
    }
    if (target > 0 && (UInt32)target != cur_frames) {
        UInt32 want = (UInt32)target;
        if (prop_set(dev, kAudioDevicePropertyBufferFrameSize, scope,
                     &want, (UInt32)sizeof(want)) == noErr) {
            g_io_frames_changed = 1;
            UInt32 actual = 0;
            UInt32 asize = sizeof(actual);
            if (prop_get(dev, kAudioDevicePropertyBufferFrameSize, scope,
                         &actual, &asize) == noErr &&
                actual > 0) {
                g_neg_io_frames = (int)actual;
            } else {
                g_neg_io_frames = target;
            }
        }
    }
}

int ca_open(const char *uid, int rate, int channels,
            int requested_bits, int buffer_ms)
{
    int rc = CA_ERR_INTERNAL;
    int reuse_hog = 0;
    ca_clear_error();
    atomic_store(&g_device_gone, 0);
    if (uid == NULL || rate < 1 || channels < 1) {
        ca_set_error("ca_open: invalid arguments");
        return CA_ERR_DEVICE;
    }
    if (atomic_load(&g_open)) {
        if (g_hog_taken && g_dev != kAudioObjectUnknown &&
            g_open_uid[0] != '\0' && strcmp(g_open_uid, uid) == 0) {
            /* In-place reconfigure on the SAME device: stop IOProc &
             * free buffers while KEEPING HogMode so CoreAudio never
             * drops and re-acquires the USB device between tracks. */
            if (atomic_exchange(&g_open, 0)) {
                sleep_ms(15);
            }
            if (g_ioproc != NULL) {
                if (g_io_started_hw) {
                    AudioDeviceStop(g_dev, g_ioproc);
                    g_io_started_hw = 0;
                }
                AudioDeviceDestroyIOProcID(g_dev, g_ioproc);
                g_ioproc = NULL;
                sleep_ms(25);
            }
            atomic_store_explicit(&g_io_started, 0, memory_order_release);
            atomic_store_explicit(&g_ioproc_running, 0,
                                  memory_order_release);
            atomic_store_explicit(&g_direct.preroll_rem, 0,
                                  memory_order_relaxed);
            atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PREROLL,
                                      memory_order_release);
            g_sample_time_valid = 0;
            atomic_store_explicit(&g_sample_slips, 0, memory_order_relaxed);
            g_stream_usage_applied = 0;
            direct_force_release_all();
            ring_free();
            g_rate_changed = 0;
            /* Keep g_orig_asbd / g_format_changed across in-place reconfigures
             * so ca_close() still knows the pre-Hog Mixable physical format. */
            reuse_hog = 1;
        } else {
            ca_close();
        }
    }
    if (requested_bits < 1) {
        requested_bits = 16;
    }
    if (buffer_ms < 50) {
        buffer_ms = 50;
    }
    if (buffer_ms > 4000) {
        buffer_ms = 4000;
    }

    if (!reuse_hog) {
        /* 1. resolve device by UID */
        CFStringRef cf_uid = cf_from_utf8(uid);
        if (cf_uid == NULL) {
            ca_set_error("ca_open: UID is not valid UTF-8");
            return CA_ERR_DEVICE;
        }
        AudioDeviceID dev = kAudioObjectUnknown;
        UInt32 dsize = sizeof(dev);
        AudioObjectPropertyAddress uid_addr;
        uid_addr.mSelector = kAudioHardwarePropertyTranslateUIDToDevice;
        uid_addr.mScope = kAudioObjectPropertyScopeGlobal;
        uid_addr.mElement = kAudioObjectPropertyElementMain;
        int os_ = AudioObjectGetPropertyData(
            kAudioObjectSystemObject, &uid_addr, (UInt32)sizeof(cf_uid),
            &cf_uid, &dsize, &dev);
        CFRelease(cf_uid);
        if (os_ != noErr || dev == kAudioObjectUnknown) {
            ca_set_error("ca_open: no device for UID '%s'", uid);
            return CA_ERR_DEVICE;
        }
        g_dev = dev;
        strncpy(g_open_uid, uid, sizeof(g_open_uid) - 1);
        g_open_uid[sizeof(g_open_uid) - 1] = '\0';
        g_dirty = 1;

        /* 2. hog mode (exclusive ownership; optional on drivers that do not
         *    expose writable HogMode, e.g. some DriverKit / studio drivers
         *    such as RME Fireface USB alongside TotalMix FX) */
        g_hog_taken = 0;
        {
            AudioObjectPropertyScope scopes[2] = {
                kAudioObjectPropertyScopeGlobal,
                kAudioObjectPropertyScopeOutput
            };
            for (int s = 0; s < 2; s++) {
                AudioObjectPropertyScope sc = scopes[s];
                AudioObjectPropertyAddress ha = {
                    kAudioDevicePropertyHogMode, sc,
                    kAudioObjectPropertyElementMain
                };
                if (!AudioObjectHasProperty(g_dev, &ha)) {
                    continue;
                }
                Boolean settable = false;
                if (AudioObjectIsPropertySettable(g_dev, &ha, &settable) !=
                        noErr ||
                    !settable) {
                    continue;
                }
                g_hog_scope = sc;
                pid_t pid = getpid();
                pid_t holder = -1;
                UInt32 hsz = sizeof(holder);
                if (prop_get(g_dev, kAudioDevicePropertyHogMode, sc,
                             &holder, &hsz) == noErr) {
                    if (holder == pid) {
                        g_hog_taken = 1;
                        break;
                    }
                    if (holder > 0 && holder != pid) {
                        ca_set_error("ca_open: hog mode held by pid %d",
                                     (int)holder);
                        rc = CA_ERR_HOG;
                        goto fail;
                    }
                }
                OSStatus hst = prop_set(g_dev, kAudioDevicePropertyHogMode,
                                        sc, &pid, (UInt32)sizeof(pid));
                if (hst == noErr) {
                    g_hog_taken = 1;
                    break;
                }
                if (hst != kAudioHardwareUnsupportedOperationError &&
                    hst != kAudioHardwareUnknownPropertyError &&
                    hst != kAudioHardwareIllegalOperationError) {
                    char stbuf[32];
                    format_osstatus((int)hst, stbuf);
                    ca_set_error("ca_open: hog mode refused (%s)", stbuf);
                    rc = CA_ERR_HOG;
                    goto fail;
                }
            }
        }
    }

    /* 3. sample-rate following (up to 768 kHz / 1536 kHz hardware cap) */
    Float64 cur = 0.0;
    UInt32 csize = sizeof(cur);
    if (prop_get(g_dev, kAudioDevicePropertyNominalSampleRate,
                 kAudioObjectPropertyScopeGlobal, &cur,
                 &csize) != noErr) {
        ca_set_error("ca_open: cannot read sample rate");
        rc = CA_ERR_RATE;
        goto fail;
    }
    if (cur < 1.0 || cur > CA_MAX_RATE_HZ) {
        cur = 0.0;
    }
    g_orig_rate = cur;
    g_current_rate = cur;
    if (cur <= 0.0 || fabs(cur - (double)rate) > 0.01) {
        if ((double)rate > CA_MAX_RATE_HZ) {
            ca_set_error("ca_open: unsupported rate %d", rate);
            rc = CA_ERR_RATE;
            goto fail;
        }
        Float64 want_rate = (Float64)rate;
        if (prop_set(g_dev, kAudioDevicePropertyNominalSampleRate,
                     kAudioObjectPropertyScopeGlobal, &want_rate,
                     (UInt32)sizeof(want_rate)) != noErr) {
            ca_set_error("ca_open: device refused rate %d", rate);
            rc = CA_ERR_RATE;
            goto fail;
        }
        g_rate_changed = 1;
        int waited = 0;
        int ok = 0;
        while (waited <= CA_RATE_WAIT_MS) {
            Float64 now_r = 0.0;
            UInt32 nsize = sizeof(now_r);
            if (prop_get(g_dev,
                         kAudioDevicePropertyNominalSampleRate,
                         kAudioObjectPropertyScopeGlobal, &now_r,
                         &nsize) == noErr &&
                fabs(now_r - (double)rate) <= 0.01) {
                g_current_rate = now_r;
                ok = 1;
                break;
            }
            sleep_ms(CA_RATE_POLL_MS);
            waited += CA_RATE_POLL_MS;
        }
        if (!ok) {
            ca_set_error("ca_open: timeout following rate %d", rate);
            rc = CA_ERR_RATE;
            goto fail;
        }
    }

    /* 4. Physical / virtual format selection (supports 2ch stereo DACs,
     *    multi-channel studio interfaces like RME Babyface 12ch/10ch/6ch,
     *    non-interleaved streams, and multi-mono streams). */
    AudioStreamRangedDescription best_ranged;
    memset(&best_ranged, 0, sizeof(best_ranged));
    AudioStreamID best_stream = kAudioObjectUnknown;
    UInt32 best_stream_idx = 0;
    UInt32 ns = 0;
    int best_score = 0;
    int multi_mono = 0;
    int from_virtual = 0;

    int max_probe_tries = g_rate_changed ? 4 : 1;
    for (int ptry = 0; ptry < max_probe_tries && best_score == 0; ptry++) {
        if (ptry > 0) {
            sleep_ms(50); /* allow RME/UAC2 stream rebuild across rate bands */
        }
        UInt32 sbytes = 0;
        AudioObjectID *streams = (AudioObjectID *)prop_read_array(
            g_dev, kAudioDevicePropertyStreams,
            kAudioObjectPropertyScopeOutput, &sbytes);
        if (streams == NULL) {
            continue;
        }
        ns = sbytes / (UInt32)sizeof(AudioObjectID);
        for (UInt32 i = 0; i < ns; i++) {
            UInt32 fbytes = 0;
            AudioStreamRangedDescription *fmts =
                (AudioStreamRangedDescription *)prop_read_array(
                    streams[i],
                    kAudioStreamPropertyAvailablePhysicalFormats,
                    kAudioObjectPropertyScopeGlobal, &fbytes);
            if (fmts == NULL) {
                continue;
            }
            UInt32 nf =
                fbytes / (UInt32)sizeof(AudioStreamRangedDescription);
            for (UInt32 f = 0; f < nf; f++) {
                int sc = fmt_score(&fmts[f], rate, channels, requested_bits);
                if (sc > best_score) {
                    best_score = sc;
                    best_ranged = fmts[f];
                    best_stream = (AudioStreamID)streams[i];
                    best_stream_idx = i;
                }
            }
            free(fmts);
        }
        /* Fallback A: multiple 1-channel mono output streams (ns >= ch). */
        if (best_score == 0 && ns >= (UInt32)channels && channels > 1) {
            UInt32 fbytes = 0;
            AudioStreamRangedDescription *fmts =
                (AudioStreamRangedDescription *)prop_read_array(
                    streams[0],
                    kAudioStreamPropertyAvailablePhysicalFormats,
                    kAudioObjectPropertyScopeGlobal, &fbytes);
            if (fmts != NULL) {
                UInt32 nf =
                    fbytes / (UInt32)sizeof(AudioStreamRangedDescription);
                for (UInt32 f = 0; f < nf; f++) {
                    if (fmts[f].mFormat.mChannelsPerFrame != 1) {
                        continue;
                    }
                    int sc = fmt_score(&fmts[f], rate, 1, requested_bits);
                    if (sc > best_score) {
                        best_score = sc;
                        best_ranged = fmts[f];
                        best_stream = (AudioStreamID)streams[0];
                        best_stream_idx = 0;
                        multi_mono = 1;
                    }
                }
                free(fmts);
            }
        }
        /* Fallback B: read live VirtualFormat directly (for DriverKit /
         * AudioServerPlugIn devices with no AvailablePhysicalFormats). */
        if (best_score == 0) {
            for (UInt32 i = 0; i < ns; i++) {
                AudioStreamBasicDescription vasbd;
                UInt32 vsz = sizeof(vasbd);
                if (prop_get(streams[i], kAudioStreamPropertyVirtualFormat,
                             kAudioObjectPropertyScopeGlobal, &vasbd,
                             &vsz) != noErr) {
                    continue;
                }
                AudioStreamRangedDescription vr;
                memset(&vr, 0, sizeof(vr));
                vr.mFormat = vasbd;
                vr.mSampleRateRange.mMinimum = vasbd.mSampleRate;
                vr.mSampleRateRange.mMaximum = vasbd.mSampleRate;
                int want_c =
                    (vasbd.mChannelsPerFrame == 1 && ns >= (UInt32)channels)
                        ? 1
                        : channels;
                int sc = fmt_score(&vr, rate, want_c, requested_bits);
                if (sc > best_score) {
                    best_score = sc;
                    best_ranged = vr;
                    best_stream = (AudioStreamID)streams[i];
                    best_stream_idx = i;
                    multi_mono = (want_c == 1 && channels > 1) ? 1 : 0;
                    from_virtual = 1;
                }
            }
        }
        free(streams);
    }
    if (best_score == 0 || best_stream == kAudioObjectUnknown) {
        ca_set_error("ca_open: no %dch/%dhz lossless format on this device",
                     channels, rate);
        rc = CA_ERR_FORMAT;
        goto fail;
    }
    g_stream = best_stream;
    g_num_out_streams = ns;
    AudioStreamBasicDescription best_asbd = best_ranged.mFormat;
    best_asbd.mSampleRate = (Float64)rate;
    int want_non_mixable =
        (best_asbd.mFormatFlags & kAudioFormatFlagIsNonMixable) != 0;

    /* 5. adopt physical format ONLY if the stream is not already on the
     *    exact target layout — skips redundant USB SET_INTERFACE calls
     *    after a sample-rate switch on XMOS DDCs. */
    int orig_captured = g_format_changed;
    if (!orig_captured ||
        (g_orig_asbd.mFormatFlags & kAudioFormatFlagIsNonMixable) != 0) {
        AudioStreamBasicDescription cur_asbd;
        memset(&cur_asbd, 0, sizeof(cur_asbd));
        UInt32 osize = sizeof(cur_asbd);
        if (prop_get(g_stream, kAudioStreamPropertyPhysicalFormat,
                     kAudioObjectPropertyScopeGlobal, &cur_asbd,
                     &osize) == noErr) {
            g_orig_asbd = cur_asbd;
            orig_captured = 1;
        }
    }
    if (!from_virtual && !current_format_matches(g_dev, &best_asbd)) {
        if (prop_set(g_stream, kAudioStreamPropertyPhysicalFormat,
                     kAudioObjectPropertyScopeGlobal, &best_asbd,
                     (UInt32)sizeof(best_asbd)) == noErr) {
            g_format_changed = orig_captured;
        } else if (!current_format_matches(g_dev, &best_asbd)) {
            /* If NonMixable integer was refused (e.g. RME DriverKit without
             * HogMode), stay on the stream's active VirtualFormat rather than
             * aborting Pure Direct completely. */
            AudioStreamBasicDescription fallback_v;
            UInt32 fvsz = sizeof(fallback_v);
            if (prop_get(g_stream, kAudioStreamPropertyVirtualFormat,
                         kAudioObjectPropertyScopeGlobal, &fallback_v,
                         &fvsz) == noErr &&
                fallback_v.mFormatID == kAudioFormatLinearPCM &&
                (fallback_v.mFormatFlags & kAudioFormatFlagIsBigEndian) == 0) {
                best_asbd = fallback_v;
                want_non_mixable = 0;
            } else {
                ca_set_error("ca_open: device refused the %s format",
                             want_non_mixable ? "integer" : "float32");
                rc = CA_ERR_FORMAT;
                goto fail;
            }
        }
    }

    /* 5a. Verify the ACTUAL IOProc format via kAudioStreamPropertyVirtualFormat!
     *     CoreAudio HAL always passes VirtualFormat buffers to AudioDeviceIOProc:
     *     when PhysicalFormat is Mixable Integer (e.g. RME Babyface DriverKit),
     *     VirtualFormat stays Float32 — writing raw integer bytes into a Float32
     *     IOProc produces silence or NaN noise. */
    AudioStreamBasicDescription io_asbd = best_asbd;
    {
        int vwait = 0;
        for (;;) {
            AudioStreamBasicDescription vasbd;
            UInt32 vsz = sizeof(vasbd);
            if (prop_get(g_stream, kAudioStreamPropertyVirtualFormat,
                         kAudioObjectPropertyScopeGlobal, &vasbd,
                         &vsz) == noErr &&
                vasbd.mFormatID == kAudioFormatLinearPCM &&
                (vasbd.mFormatFlags & kAudioFormatFlagIsBigEndian) == 0 &&
                vasbd.mChannelsPerFrame >= 1 && vasbd.mBitsPerChannel >= 16) {
                io_asbd = vasbd;
                int v_is_int =
                    (vasbd.mFormatFlags & kAudioFormatFlagIsFloat) == 0;
                if (!want_non_mixable || v_is_int || vwait >= 100) {
                    break;
                }
            } else if (vwait >= 100) {
                break;
            }
            sleep_ms(5);
            vwait += 5;
        }
    }
    g_int_mode = (io_asbd.mFormatFlags & kAudioFormatFlagIsFloat) == 0;
    g_dst_pcm_fmt = fmt_code_of(&io_asbd);
    g_bits = g_int_mode ? (int)io_asbd.mBitsPerChannel : 32;
    g_hw_multi_mono = multi_mono;
    g_hw_non_interleaved =
        ((io_asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0) ? 1
                                                                         : 0;
    g_hw_channels =
        multi_mono ? (int)ns : (int)io_asbd.mChannelsPerFrame;
    if (g_hw_channels < channels) {
        ca_set_error("ca_open: stream has %dch (< requested %dch)",
                     g_hw_channels, channels);
        rc = CA_ERR_FORMAT;
        goto fail;
    }
    g_hw_sample_bytes = fmt_sample_bytes(&io_asbd);
    if (g_hw_sample_bytes <= 0) {
        g_hw_sample_bytes = 4;
    }
    g_src_channels = channels;
    g_channels = channels;
    g_bpf = channels * g_hw_sample_bytes;
    fmt_tag_of(&io_asbd, g_fmt_tag, &g_align_high);
    resolve_preferred_stereo_channels(g_dev, g_hw_channels);

    /* 5b. hardware I/O buffer frame size + unity gain + PowerHint + telemetry.
     *     Preserve the true OS-default g_orig_io_frames across in-place
     *     reconfigure (reuse_hog == 1) so 64-frame rate switches can both
     *     fall back safely and restore the OS default on ca_close(). */
    configure_io_buffer_frames(g_dev, reuse_hog);
    ensure_unity_hardware_gain(g_dev);
    {
        UInt32 cur_ph = 0, phsz = sizeof(cur_ph);
        if (prop_get(kAudioObjectSystemObject,
                     kAudioHardwarePropertyPowerHint,
                     kAudioObjectPropertyScopeGlobal, &cur_ph,
                     &phsz) == noErr) {
            UInt32 want_ph = kAudioHardwarePowerHintNone;
            if (cur_ph == want_ph) {
                g_power_hint_applied = 1;
            } else if (prop_set(kAudioObjectSystemObject,
                                kAudioHardwarePropertyPowerHint,
                                kAudioObjectPropertyScopeGlobal, &want_ph,
                                (UInt32)sizeof(want_ph)) == noErr) {
                if (!g_power_hint_changed) {
                    g_orig_power_hint = cur_ph;
                    g_power_hint_changed = 1;
                }
                g_power_hint_applied = 1;
            }
        }
        UInt32 dl = 0, dlsz = sizeof(dl);
        UInt32 so = 0, sosz = sizeof(so);
        UInt32 sl = 0, slsz = sizeof(sl);
        g_dev_latency =
            (prop_get(g_dev, kAudioDevicePropertyLatency,
                      kAudioObjectPropertyScopeOutput, &dl, &dlsz) == noErr)
                ? (int)dl
                : 0;
        g_safety_offset =
            (prop_get(g_dev, kAudioDevicePropertySafetyOffset,
                      kAudioObjectPropertyScopeOutput, &so, &sosz) == noErr)
                ? (int)so
                : 0;
        g_stream_latency =
            (prop_get(g_stream, kAudioStreamPropertyLatency,
                      kAudioObjectPropertyScopeGlobal, &sl, &slsz) == noErr)
                ? (int)sl
                : 0;
    }

    /* 6. software ring (16 KiB aligned + mlock): in deferred Direct RAM
     *    mode, allocate lazily only if ca_write() is ever used (0 wasted
     *    mlock bytes in pure Direct RAM playback). Sized using source `g_bpf`
     *    (2ch) even on multi-channel studio interfaces so RAM stays lean. */
    long long target = (long long)rate *
                       (long long)g_bpf *
                       (long long)buffer_ms / 1000LL;
    g_ring_target_bytes = target;
    if (!g_defer_start) {
        if (ring_alloc(target) != CA_OK) {
            ca_set_error("ca_open: cannot allocate %d ms audio ring",
                         buffer_ms);
            rc = CA_ERR_NOMEM;
            goto fail;
        }
    }

    /* 6b. reset direct-RAM state and arm clock-settling silence if rate
     *     actually changed (protects RME / M2TECH PLL lock). */
    atomic_store_explicit(&g_direct.preroll_rem, 0, memory_order_relaxed);
    atomic_fetch_and_explicit(&g_direct.ctrl_mask, ~CA_CTRL_PREROLL,
                              memory_order_release);
    direct_force_release_all();
    atomic_store_explicit(&g_direct.transitions, 0, memory_order_relaxed);
    atomic_store_explicit(&g_direct.zero_copy_handoffs, 0,
                          memory_order_relaxed);
    g_sample_time_valid = 0;
    atomic_store_explicit(&g_sample_slips, 0, memory_order_relaxed);
    if (g_rate_changed && g_rate_settle_ms > 0) {
        long long pframes =
            ((long long)rate * (long long)g_rate_settle_ms) / 1000LL;
        size_t pbytes = (size_t)(pframes * (long long)g_bpf);
        atomic_store_explicit(&g_direct.preroll_rem, pbytes,
                              memory_order_release);
        if (pbytes > 0) {
            atomic_fetch_or_explicit(&g_direct.ctrl_mask, CA_CTRL_PREROLL,
                                     memory_order_release);
        }
    }

    /* 6c. suppress macOS App Nap & system/display sleep via IOKit */
    (void)ca_begin_realtime_activity();

    /* 7. Create IOProc (and start immediately unless defer_start is set) */
    if (g_rate_changed) {
        sleep_ms(60); /* allow UAC2 PLL & HAL stream rebuild after rate jump */
    } else if (g_format_changed || g_io_frames_changed) {
        sleep_ms(30);
    }
    OSStatus start_err = AudioDeviceCreateIOProcID(
        g_dev, ca_io_proc, NULL, &g_ioproc);
    if (start_err != noErr) {
        char stbuf[32];
        format_osstatus((int)start_err, stbuf);
        ca_set_error("ca_open: cannot create IOProc (%s)", stbuf);
        rc = CA_ERR_INTERNAL;
        goto fail;
    }
    /* v1.7.0 / v1.8.2: For multi-stream devices (ns > 1), explicitly enable
     * ONLY the selected output stream(s) so unused streams never run DMA. */
    g_target_buf_idx = best_stream_idx;
    apply_ioproc_stream_usage(g_dev, g_ioproc, ns);
    g_io_started_hw = 0;
    atomic_store_explicit(&g_io_started, 0, memory_order_release);
    atomic_store_explicit(&g_io_callbacks, 0, memory_order_release);
    if (!g_listener_added) {
        AudioObjectPropertyAddress alive_addr = {
            kAudioDevicePropertyDeviceIsAlive,
            kAudioObjectPropertyScopeGlobal,
            kAudioObjectPropertyElementMain
        };
        if (AudioObjectAddPropertyListener(
                g_dev, &alive_addr, ca_device_went_away, NULL) == noErr) {
            g_listener_added = 1;
        }
    }
    atomic_store(&g_open, 1);

    if (!g_defer_start) {
        rc = ca_start_io();
        if (rc != CA_OK) {
            goto fail;
        }
    }
    return CA_OK;

fail:
    ca_close();
    return rc;
}

int ca_start_io(void)
{
    ca_clear_error();
    if (!atomic_load(&g_open) || g_dev == kAudioObjectUnknown ||
        g_ioproc == NULL) {
        ca_set_error("ca_start_io: stream not open");
        return CA_ERR_CLOSED;
    }
    if (g_io_started_hw) {
        return CA_OK;
    }

    atomic_store_explicit(&g_io_started, 0, memory_order_release);
    atomic_store_explicit(&g_io_callbacks, 0, memory_order_release);
    g_sample_time_valid = 0;
    atomic_store_explicit(&g_sample_slips, 0, memory_order_relaxed);
    atomic_store_explicit(&g_ioproc_running, 1, memory_order_release);
    OSStatus start_err = AudioDeviceStart(g_dev, g_ioproc);
    if (start_err != noErr) {
        /* Retry twice after short settle (handles async HAL stream rebuild) */
        for (int attempt = 0; attempt < 2 && start_err != noErr; attempt++) {
            sleep_ms(60);
            start_err = AudioDeviceStart(g_dev, g_ioproc);
        }
    }
    if (start_err == noErr) {
        /* Verify IOProc actually fires (catches silent 0:00 USB stall).
         * 4096 frames @ 44.1 kHz = ~93 ms per callback; 600 ms is ample. */
        int waited = 0;
        while (waited < 600 &&
               atomic_load_explicit(&g_io_started,
                                    memory_order_acquire) == 0) {
            sleep_ms(10);
            waited += 10;
        }
        if (atomic_load_explicit(&g_io_started,
                                 memory_order_acquire) == 0) {
            /* Retry ONCE with the SAME user-requested buffer size after a
             * brief settle (recovers transient USB/HAL rate-switch stalls
             * e.g. 44.1kHz -> 192kHz @ 64 frames without dropping 64f). */
            (void)AudioDeviceStop(g_dev, g_ioproc);
            sleep_ms(80);
            atomic_store_explicit(&g_io_started, 0, memory_order_release);
            atomic_store_explicit(&g_io_callbacks, 0, memory_order_release);
            start_err = AudioDeviceStart(g_dev, g_ioproc);
            if (start_err == noErr) {
                int waited2 = 0;
                while (waited2 < 600 &&
                       atomic_load_explicit(&g_io_started,
                                            memory_order_acquire) == 0) {
                    sleep_ms(10);
                    waited2 += 10;
                }
                if (atomic_load_explicit(&g_io_started,
                                         memory_order_acquire) == 0) {
                    (void)AudioDeviceStop(g_dev, g_ioproc);
                    sleep_ms(30);
                    start_err = -50; /* trigger safe IO-buffer fallback below */
                }
            }
        }
    }
    if (start_err != noErr) {
        /* If an extreme IO buffer (either 4096 Auto-Max or 64 frames at high
         * rate) still stalled after retry, fall back to a known-safe frame
         * size (original OS default >= 256, else 512 clamped to range). */
        UInt32 fb = (g_orig_io_frames >= 256u && g_orig_io_frames <= 1024u)
                        ? g_orig_io_frames
                        : 512u;
        if (g_io_min_frames > 0 && fb < (UInt32)g_io_min_frames) {
            fb = (UInt32)g_io_min_frames;
        }
        if (g_io_max_frames > 0 && fb > (UInt32)g_io_max_frames) {
            fb = (UInt32)g_io_max_frames;
        }
        if (fb != (UInt32)g_neg_io_frames) {
            if (g_pref_io_frames == 0 && g_open_uid[0] != '\0') {
                strncpy(g_no_large_io_uid, g_open_uid,
                        sizeof(g_no_large_io_uid) - 1);
                g_no_large_io_uid[sizeof(g_no_large_io_uid) - 1] = '\0';
            }
            (void)AudioDeviceDestroyIOProcID(g_dev, g_ioproc);
            g_ioproc = NULL;
            (void)prop_set(g_dev, kAudioDevicePropertyBufferFrameSize,
                           g_io_scope, &fb, (UInt32)sizeof(fb));
            g_io_frames_changed = (fb != g_orig_io_frames) ? 1 : 0;
            g_neg_io_frames = (int)fb;
            sleep_ms(60);
            start_err = AudioDeviceCreateIOProcID(
                g_dev, ca_io_proc, NULL, &g_ioproc);
            if (start_err == noErr) {
                apply_ioproc_stream_usage(g_dev, g_ioproc, g_num_out_streams);
                atomic_store_explicit(&g_io_started, 0, memory_order_release);
                atomic_store_explicit(&g_io_callbacks, 0, memory_order_release);
                start_err = AudioDeviceStart(g_dev, g_ioproc);
            }
            if (start_err == noErr) {
                int waited = 0;
                while (waited < 600 &&
                       atomic_load_explicit(&g_io_started,
                                            memory_order_acquire) == 0) {
                    sleep_ms(10);
                    waited += 10;
                }
                if (atomic_load_explicit(&g_io_started,
                                         memory_order_acquire) == 0) {
                    (void)AudioDeviceStop(g_dev, g_ioproc);
                    atomic_store_explicit(&g_ioproc_running, 0,
                                          memory_order_release);
                    ca_set_error("ca_start_io: IOProc stalled (no callbacks)");
                    return CA_ERR_INTERNAL;
                }
            }
        }
    }
    if (start_err != noErr) {
        char stbuf[32];
        format_osstatus((int)start_err, stbuf);
        atomic_store_explicit(&g_ioproc_running, 0, memory_order_release);
        ca_set_error("ca_start_io: AudioDeviceStart refused (%s)", stbuf);
        return CA_ERR_INTERNAL;
    }
    g_io_started_hw = 1;
    return CA_OK;
}

#else /* !__APPLE__ — stub hardware calls, full lock-free core testable */

int ca_begin_realtime_activity(void)
{
    return CA_ERR_UNSUPPORTED;
}

void ca_end_realtime_activity(void)
{
}

int ca_set_thread_qos(void)
{
    return CA_ERR_UNSUPPORTED;
}

int ca_fill_platform_status(CaStatus *out)
{
    (void)out;
    return CA_OK;
}

int ca_list_devices(char *buf, int buflen)
{
    ca_clear_error();
    const char empty[] = "{\"devices\":[]}";
    int need = (int)sizeof(empty) - 1;
    if (buf == NULL || buflen <= need) {
        return need;
    }
    memcpy(buf, empty, sizeof(empty));
    return CA_OK;
}

int ca_open(const char *uid, int rate, int channels,
            int requested_bits, int buffer_ms)
{
    (void)uid;
    (void)rate;
    (void)channels;
    (void)requested_bits;
    (void)buffer_ms;
    ca_set_error("CoreAudio bridge is macOS only");
    return CA_ERR_UNSUPPORTED;
}

int ca_start_io(void)
{
    ca_set_error("CoreAudio bridge is macOS only");
    return CA_ERR_UNSUPPORTED;
}

void ca_close(void)
{
    direct_force_release_all();
    ring_free();
    ca_set_error("CoreAudio bridge is macOS only");
}

#endif /* __APPLE__ */
