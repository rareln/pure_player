/* pure_audio_engine.c — Isolated Pure-C Native Audio Playback Process
 * (Pure Player v1.6.0 Phase B + v1.7.0 Zero-Copy Pre-Packed RAM-to-USB Engine).
 *
 * Runs as a minimal standalone native executable (zero Python, zero Qt,
 * zero Metal/GPU, zero SQLite) with its own virtual address space, page
 * tables, and mlock'd RAM buffers.
 *
 * v1.7.0 Zero-Copy Pre-Packed RAM-to-USB upgrades:
 *  - WAV files are read via POSIX open() + fcntl(F_NOCACHE, 1) (bypassing
 *    macOS Unified Buffer Cache to eliminate double/triple RAM residency
 *    and vm_compressor churn) and streamed in 1 MiB page-aligned chunks
 *    directly into 16 KiB-aligned, mlock()-pinned, DAC-format pre-packed
 *    buffers (zero intermediate full-track malloc);
 *  - Reference-counted PackedCacheEntry pool hands raw pointers directly to
 *    AudioDeviceIOProc via ca_direct_load_ref / ca_direct_enqueue_ref with
 *    0-byte copy, 0 ca_pack_pcm() calls, and 0 mlock/munlock during playback;
 *  - Single-image CUE albums loaded as (path, 0, 0) serve every track slice
 *    as a zero-copy pointer offset inside ONE contiguous mlock'd array;
 *  - Multi-track C-side lock-free ring queue (up to 63 staged tracks) plays
 *    entire albums gaplessly with 0 mid-album IPC and 0 memory copies;
 *  - Control-plane main thread runs at normal QoS (never forces P-core
 *    boost during idle IPC waits), leaving real-time priority exclusively
 *    to CoreAudio's Time-Constraint IOProc thread;
 *  - Live HAL diagnostics (ENG_CMD_GET_HAL_DIAG) expose ActualSampleRate,
 *    DeviceLatency, SafetyOffset, IOProcStreamUsage, PowerHint, zero-copy
 *    status, sample_slips, and pack_ops_during_io.
 */
#ifndef __APPLE__
#define _POSIX_C_SOURCE 200809L
#endif

#include "coreaudio_bridge.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#define ENG_REQ_MAGIC  0x50504531u /* 'PPE1' */
#define ENG_RESP_MAGIC 0x50505231u /* 'PPR1' */
#define ENG_MAX_PAYLOAD 65536u
#define ENG_CACHE_MAX_ENTRIES 1024
#define ENG_PAGE_ALIGN 16384u
#define ENG_READ_CHUNK (1024u * 1024u) /* 1 MiB streaming read chunk */

enum {
    ENG_CMD_LIST_DEVICES     = 1,
    ENG_CMD_SET_CONFIG       = 2,
    ENG_CMD_OPEN             = 3,
    ENG_CMD_START_IO         = 4,
    ENG_CMD_CLOSE            = 5,
    ENG_CMD_GET_STATUS       = 6,
    ENG_CMD_GET_EXT_STATUS   = 7,
    ENG_CMD_LOAD_WAV_FILE    = 8,
    ENG_CMD_QUEUE_WAV_FILE   = 9,
    ENG_CMD_PRELOAD_WAV_FILE = 10,
    ENG_CMD_LOAD_SHM         = 11,
    ENG_CMD_QUEUE_SHM        = 12,
    ENG_CMD_CLEAR_NEXT       = 13,
    ENG_CMD_SET_PAUSE        = 14,
    ENG_CMD_SEEK             = 15,
    ENG_CMD_STOP_DIRECT      = 16,
    ENG_CMD_WRITE_SHM        = 17,
    ENG_CMD_DRAIN            = 18,
    ENG_CMD_FLUSH            = 19,
    ENG_CMD_CLEAR_CACHE      = 20,
    ENG_CMD_CACHE_STATS      = 21,
    ENG_CMD_PING             = 22,
    ENG_CMD_SHUTDOWN         = 23,
    ENG_CMD_TEST_RENDER      = 24,
    ENG_CMD_GET_HAL_DIAG     = 25,
    ENG_CMD_TEST_RENDER_TS   = 26
};

/* Fixed 48-byte little-endian request header (Python: "<IIIIiiiiqq") */
typedef struct EngReqHdr {
    uint32_t magic;
    uint32_t cmd;
    uint32_t payload_len;
    uint32_t reserved;
    int32_t  iarg0;
    int32_t  iarg1;
    int32_t  iarg2;
    int32_t  iarg3;
    int64_t  larg0;
    int64_t  larg1;
} EngReqHdr;

/* Fixed 16-byte little-endian response header (Python: "<IiII") */
typedef struct EngRespHdr {
    uint32_t magic;
    int32_t  rc;
    uint32_t payload_len;
    uint32_t reserved;
} EngRespHdr;

/* Wire-portable status payloads (explicit fixed-width fields) */
typedef struct EngStatusWire {
    char     sample_format[8];
    int32_t  bits_per_channel;
    int32_t  bytes_per_frame;
    int32_t  channels;
    int32_t  nominal_rate;
    int32_t  is_integer_mode;
    int32_t  is_hog_mode;
    int32_t  device_gone;
    int32_t  underrun_count;
    int64_t  bytes_written;
    int64_t  bytes_consumed;
} EngStatusWire;

typedef struct EngExtStatusWire {
    int32_t  io_buffer_frames;
    int32_t  io_buffer_min;
    int32_t  io_buffer_max;
    int32_t  ring_mlocked;
    int32_t  direct_active;
    int32_t  direct_paused;
    int32_t  direct_finished;
    int32_t  direct_next_ready;
    int32_t  direct_mlocked;
    int32_t  direct_transitions;
    int32_t  align_high;
    int32_t  app_nap_disabled;
    int32_t  iokit_sleep_asserted;
    int32_t  cache_entries;
    int64_t  direct_pos;
    int64_t  direct_len;
    int64_t  preroll_rem;
    int64_t  cache_usage;
    int64_t  cache_cap;
} EngExtStatusWire;

/* v1.7.0 wire HAL & zero-copy diagnostics (Python: "<d8i3q", 64 bytes) */
typedef struct EngHalDiagWire {
    double   actual_sample_rate;
    int32_t  device_latency_frames;
    int32_t  safety_offset_frames;
    int32_t  stream_latency_frames;
    int32_t  stream_usage_applied;
    int32_t  power_hint_applied;
    int32_t  zero_copy_active;
    int32_t  queued_tracks;
    int32_t  cache_mlocked_entries;
    int64_t  sample_slips;
    int64_t  zero_copy_handoffs;
    int64_t  pack_ops_during_io;
} EngHalDiagWire;

_Static_assert(sizeof(EngReqHdr) == 48, "EngReqHdr wire size mismatch");
_Static_assert(sizeof(EngRespHdr) == 16, "EngRespHdr wire size mismatch");
_Static_assert(sizeof(EngStatusWire) == 56, "EngStatusWire wire size mismatch");
_Static_assert(sizeof(EngExtStatusWire) == 96,
               "EngExtStatusWire wire size mismatch");
_Static_assert(sizeof(EngHalDiagWire) == 64,
               "EngHalDiagWire wire size mismatch");

/* ------------------------------------------------------------------ */
/* Test-mode simulated device state & telemetry                        */
/* ------------------------------------------------------------------ */

static int g_test_mode = 0;
static int g_test_open = 0;
static int g_test_started = 0;
static int g_test_rate = 0;
static int g_test_ch = 0;
static int g_test_dst_fmt = CA_PCM_S32LE;
static int g_test_io_frames = 4096;
static int g_test_settle_ms = 200;
static int g_test_defer = 0;
static int g_cfg_defer = 0;
static int g_io_live = 0;
static int64_t g_pack_ops_during_io = 0;
static char g_eng_err[256];
static volatile sig_atomic_t g_sig_stop = 0;

static void eng_set_err(const char *msg)
{
    if (msg == NULL) {
        g_eng_err[0] = '\0';
        return;
    }
    strncpy(g_eng_err, msg, sizeof(g_eng_err) - 1);
    g_eng_err[sizeof(g_eng_err) - 1] = '\0';
}

static void on_signal(int sig)
{
    (void)sig;
    g_sig_stop = 1;
}

static int eng_active_dst_fmt(void)
{
    if (g_test_mode) {
        return g_test_dst_fmt > 0 ? g_test_dst_fmt : CA_PCM_S32LE;
    }
    int f = ca_get_output_pcm_fmt();
    return f > 0 ? f : CA_PCM_S32LE;
}

static int eng_fmt_sample_bytes(int fmt)
{
    switch (fmt) {
    case CA_PCM_S16LE:   return 2;
    case CA_PCM_S24_3LE: return 3;
    case CA_PCM_S24_4H:
    case CA_PCM_S24_4L:
    case CA_PCM_S32LE:
    case CA_PCM_F32LE:   return 4;
    default:             return 4;
    }
}

static size_t eng_round_page(size_t n)
{
    if (n == 0) {
        return ENG_PAGE_ALIGN;
    }
    size_t rem = n & (size_t)(ENG_PAGE_ALIGN - 1u);
    return rem == 0 ? n : (n + (ENG_PAGE_ALIGN - rem));
}

/* ------------------------------------------------------------------ */
/* Reference-counted pre-packed mlock'd RAM cache (v1.7.0)             */
/* ------------------------------------------------------------------ */

typedef struct PackedCacheEntry {
    char     *path;
    int64_t   start_sample;
    int64_t   end_sample;
    int       dst_fmt;
    int       src_fmt;
    int       rate;
    int       bits;
    int       channels;
    uint64_t  frames;
    uint8_t  *data;       /* 16 KiB aligned, pre-packed, mlock'd */
    size_t    nbytes;     /* exact playable packed bytes */
    size_t    alloc_len;  /* 16 KiB page-rounded allocation */
    int       mlocked;    /* 1 = pinned with mlock() */
    uint64_t  token;      /* non-zero unique ref token */
    int       refcount;   /* >0 while referenced by IOProc direct ring */
    int       evicted;    /* 1 = removed from LRU, free when refcount == 0 */
    uint64_t  last_used;
    struct PackedCacheEntry *retired_next;
} PackedCacheEntry;

static PackedCacheEntry *g_cache[ENG_CACHE_MAX_ENTRIES];
static int               g_cache_count = 0;
static uint64_t          g_cache_usage = 0;
static uint64_t          g_cache_cap = 2048ULL * 1024ULL * 1024ULL;
static uint64_t          g_cache_clock = 0;
static uint64_t          g_next_token = 1;
static PackedCacheEntry *g_retired_head = NULL;

static void entry_destroy(PackedCacheEntry *e)
{
    if (e == NULL) {
        return;
    }
    if (e->data != NULL) {
        if (e->mlocked && e->alloc_len > 0) {
            (void)munlock(e->data, e->alloc_len);
        }
        free(e->data);
    }
    free(e->path);
    free(e);
}

static void retired_add(PackedCacheEntry *e)
{
    e->evicted = 1;
    e->retired_next = g_retired_head;
    g_retired_head = e;
}

static void entry_unref(PackedCacheEntry *e)
{
    if (e == NULL) {
        return;
    }
    if (e->refcount > 0) {
        e->refcount--;
    }
    if (e->evicted && e->refcount == 0) {
        PackedCacheEntry **pp = &g_retired_head;
        while (*pp != NULL) {
            if (*pp == e) {
                *pp = e->retired_next;
                break;
            }
            pp = &(*pp)->retired_next;
        }
        entry_destroy(e);
    }
}

/* Callback fired from coreaudio_bridge.c on control-plane reclaim when
 * IOProc has retired a zero-copy reference item. */
static void on_ref_release(unsigned long long token)
{
    if (token == 0) {
        return;
    }
    uint64_t tok = (uint64_t)token;
    for (int i = 0; i < g_cache_count; i++) {
        if (g_cache[i]->token == tok) {
            entry_unref(g_cache[i]);
            return;
        }
    }
    for (PackedCacheEntry *p = g_retired_head; p != NULL;
         p = p->retired_next) {
        if (p->token == tok) {
            entry_unref(p);
            return;
        }
    }
}

static void cache_detach_idx(int idx)
{
    PackedCacheEntry *e = g_cache[idx];
    if (g_cache_usage >= e->nbytes) {
        g_cache_usage -= e->nbytes;
    } else {
        g_cache_usage = 0;
    }
    for (int j = idx; j + 1 < g_cache_count; j++) {
        g_cache[j] = g_cache[j + 1];
    }
    g_cache_count--;
    if (e->refcount == 0) {
        entry_destroy(e);
    } else {
        retired_add(e);
    }
}

static void cache_clear(void)
{
    ca_direct_reclaim();
    while (g_cache_count > 0) {
        cache_detach_idx(g_cache_count - 1);
    }
    g_cache_usage = 0;
}

static int cache_mlocked_count(void)
{
    int n = 0;
    for (int i = 0; i < g_cache_count; i++) {
        if (g_cache[i]->mlocked) {
            n++;
        }
    }
    return n;
}

static void cache_evict_oldest(void)
{
    if (g_cache_count <= 0) {
        return;
    }
    ca_direct_reclaim();
    /* Prefer evicting an unreferenced entry so live playing/queued tracks
     * stay resident in g_cache without moving to the retired list. */
    int victim = -1;
    for (int i = 0; i < g_cache_count; i++) {
        if (g_cache[i]->refcount == 0) {
            if (victim < 0 ||
                g_cache[i]->last_used < g_cache[victim]->last_used) {
                victim = i;
            }
        }
    }
    if (victim < 0) {
        victim = 0;
        for (int i = 1; i < g_cache_count; i++) {
            if (g_cache[i]->last_used < g_cache[victim]->last_used) {
                victim = i;
            }
        }
    }
    cache_detach_idx(victim);
}

static void cache_evict_to(uint64_t limit)
{
    while (g_cache_count > 0 && g_cache_usage > limit) {
        cache_evict_oldest();
    }
}

static int cache_find(const char *path, int64_t s0, int64_t s1, int dst_fmt)
{
    for (int i = 0; i < g_cache_count; i++) {
        PackedCacheEntry *e = g_cache[i];
        if (e->dst_fmt == dst_fmt && e->start_sample == s0 &&
            e->end_sample == s1 && strcmp(e->path, path) == 0) {
            e->last_used = ++g_cache_clock;
            return i;
        }
    }
    return -1;
}

/* ------------------------------------------------------------------ */
/* F_NOCACHE direct RIFF/WAV streaming 1-pass pre-packer (v1.7.0)      */
/* ------------------------------------------------------------------ */

static uint16_t u16_le(const uint8_t *p)
{
    return (uint16_t)((uint16_t)p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t u32_le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static const uint8_t kGuidPcm[16] = {
    0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x10, 0x00,
    0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71
};

static int pread_exact(int fd, void *buf, size_t n, off_t off)
{
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < n) {
        ssize_t r = pread(fd, p + got, n - got, off + (off_t)got);
        if (r == 0) {
            return -1;
        }
        if (r < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        got += (size_t)r;
    }
    return 0;
}

static int load_wav_prepacked(const char *path, int64_t start_sample,
                              int64_t end_sample, int dst_fmt,
                              PackedCacheEntry **out_entry)
{
    *out_entry = NULL;
    int fd = open(path, O_RDONLY);
    if (fd < 0) {
        eng_set_err("cannot open WAV file");
        return CA_ERR_INTERNAL;
    }
#ifdef F_NOCACHE
    /* macOS: bypass Unified Buffer Cache so audio never sits twice in RAM
     * or triggers vm_compressor during playback. */
    (void)fcntl(fd, F_NOCACHE, 1);
#endif

    uint8_t head[12];
    if (pread_exact(fd, head, 12, 0) != 0 ||
        memcmp(head, "RIFF", 4) != 0 || memcmp(head + 8, "WAVE", 4) != 0) {
        close(fd);
        eng_set_err("not a RIFF/WAVE file");
        return CA_ERR_FORMAT;
    }

    struct stat st;
    off_t file_size = (fstat(fd, &st) == 0) ? st.st_size : 0;

    int have_fmt = 0;
    uint16_t tag = 0;
    uint16_t chs = 0;
    uint32_t rate = 0;
    uint16_t bits = 0;
    uint32_t data_size = 0;
    off_t data_pos = -1;
    int have_data = 0;
    off_t pos = 12;

    for (;;) {
        uint8_t chdr[8];
        if (pread_exact(fd, chdr, 8, pos) != 0) {
            break;
        }
        uint32_t csize = u32_le(chdr + 4);
        off_t body_pos = pos + 8;
        if (memcmp(chdr, "fmt ", 4) == 0) {
            if (csize < 16 || csize > 4096) {
                close(fd);
                eng_set_err("invalid WAV fmt chunk");
                return CA_ERR_FORMAT;
            }
            uint8_t *fbuf = (uint8_t *)malloc(csize);
            if (fbuf == NULL) {
                close(fd);
                return CA_ERR_NOMEM;
            }
            if (pread_exact(fd, fbuf, csize, body_pos) != 0) {
                free(fbuf);
                close(fd);
                eng_set_err("truncated WAV fmt chunk");
                return CA_ERR_FORMAT;
            }
            tag = u16_le(fbuf + 0);
            chs = u16_le(fbuf + 2);
            rate = u32_le(fbuf + 4);
            bits = u16_le(fbuf + 14);
            if (tag == 0xFFFEu) {
                if (csize >= 40 && memcmp(fbuf + 24, kGuidPcm, 16) == 0) {
                    tag = 1;
                } else {
                    tag = 0; /* IEEE float or unsupported extensible */
                }
            }
            free(fbuf);
            have_fmt = 1;
            if (have_data) {
                break;
            }
        } else if (memcmp(chdr, "data", 4) == 0) {
            data_size = csize;
            data_pos = body_pos;
            have_data = 1;
            if (have_fmt) {
                break;
            }
        }
        off_t skip = (off_t)csize + (off_t)(csize & 1u);
        pos = body_pos + skip;
        if (file_size > 0 && pos >= file_size) {
            break;
        }
    }

    if (!have_fmt || !have_data || data_pos < 0 || tag != 1 || chs == 0 ||
        rate == 0) {
        close(fd);
        eng_set_err("unsupported WAV format (integer PCM required)");
        return CA_ERR_FORMAT;
    }

    int src_fmt = 0;
    switch (bits) {
    case 16: src_fmt = CA_PCM_S16LE; break;
    case 24: src_fmt = CA_PCM_S24_3LE; break;
    case 32: src_fmt = CA_PCM_S32LE; break;
    default:
        close(fd);
        eng_set_err("unsupported WAV bit depth");
        return CA_ERR_FORMAT;
    }

    size_t src_bps = (size_t)chs * (size_t)(bits / 8);
    if (src_bps == 0) {
        close(fd);
        return CA_ERR_FORMAT;
    }
    uint64_t total_frames = (uint64_t)data_size / (uint64_t)src_bps;
    uint64_t s = (start_sample > 0) ? (uint64_t)start_sample : 0;
    uint64_t e = (end_sample > 0 && (uint64_t)end_sample < total_frames)
                     ? (uint64_t)end_sample
                     : total_frames;
    if (e <= s) {
        close(fd);
        eng_set_err("empty WAV frame window");
        return CA_ERR_FORMAT;
    }
    uint64_t want_frames = e - s;
    uint64_t want_src_bytes = want_frames * (uint64_t)src_bps;
    long long packed_ll =
        ca_packed_size((long long)want_src_bytes, src_fmt, dst_fmt);
    if (packed_ll <= 0) {
        close(fd);
        eng_set_err("incompatible WAV PCM format for DAC stream");
        return CA_ERR_FORMAT;
    }
    if ((uint64_t)packed_ll > (uint64_t)(4ULL * 1024ULL * 1024ULL * 1024ULL)) {
        close(fd);
        eng_set_err("WAV packed buffer exceeds 4 GiB single-entry limit");
        return CA_ERR_NOMEM;
    }

    size_t packed_cap = (size_t)packed_ll;
    size_t alloc_len = eng_round_page(packed_cap);
    void *dst_raw = NULL;
    if (posix_memalign(&dst_raw, ENG_PAGE_ALIGN, alloc_len) != 0 ||
        dst_raw == NULL) {
        close(fd);
        return CA_ERR_NOMEM;
    }
    uint8_t *dst_buf = (uint8_t *)dst_raw;

    /* Streaming 1-pass read + pack into final 16 KiB-aligned output buffer.
     * Uses only a single 1 MiB scratch chunk — zero full-track temp heap! */
    size_t chunk_cap = (ENG_READ_CHUNK / src_bps) * src_bps;
    if (chunk_cap < src_bps) {
        chunk_cap = src_bps;
    }
    void *chunk_raw = NULL;
    if (posix_memalign(&chunk_raw, ENG_PAGE_ALIGN, eng_round_page(chunk_cap)) !=
            0 ||
        chunk_raw == NULL) {
        free(dst_buf);
        close(fd);
        return CA_ERR_NOMEM;
    }
    uint8_t *chunk = (uint8_t *)chunk_raw;

    off_t read_off = data_pos + (off_t)(s * (uint64_t)src_bps);
    uint64_t rem_src = want_src_bytes;
    size_t out_off = 0;
    int pack_err = 0;

    if (g_io_live) {
        g_pack_ops_during_io++;
    }

    while (rem_src > 0) {
        size_t want_now =
            rem_src < (uint64_t)chunk_cap ? (size_t)rem_src : chunk_cap;
        size_t got = 0;
        while (got < want_now) {
            ssize_t r = pread(fd, chunk + got, want_now - got,
                              read_off + (off_t)got);
            if (r == 0) {
                break;
            }
            if (r < 0) {
                if (errno == EINTR) {
                    continue;
                }
                break;
            }
            got += (size_t)r;
        }
        size_t aligned = (got / src_bps) * src_bps;
        if (aligned == 0) {
            break;
        }
        long long w = ca_pack_pcm(chunk, (long long)aligned, src_fmt,
                                  dst_buf + out_off,
                                  (long long)(packed_cap - out_off), dst_fmt);
        if (w < 0) {
            pack_err = 1;
            break;
        }
        out_off += (size_t)w;
        read_off += (off_t)aligned;
        rem_src -= (uint64_t)aligned;
        if (got < want_now) {
            break; /* short file EOF */
        }
    }

    free(chunk);
    close(fd);

    if (pack_err || out_off == 0) {
        free(dst_buf);
        eng_set_err(pack_err ? "WAV 1-pass pack failed"
                             : "WAV read returned 0 frames");
        return pack_err ? CA_ERR_FORMAT : CA_ERR_INTERNAL;
    }

    /* Zero only trailing page padding and pin in physical RAM. */
    if (alloc_len > out_off) {
        memset(dst_buf + out_off, 0, alloc_len - out_off);
    }
    int locked = (mlock(dst_buf, alloc_len) == 0) ? 1 : 0;

    PackedCacheEntry *entry =
        (PackedCacheEntry *)calloc(1, sizeof(PackedCacheEntry));
    if (entry == NULL) {
        if (locked) {
            (void)munlock(dst_buf, alloc_len);
        }
        free(dst_buf);
        return CA_ERR_NOMEM;
    }
    size_t plen = strlen(path) + 1;
    entry->path = (char *)malloc(plen);
    if (entry->path == NULL) {
        if (locked) {
            (void)munlock(dst_buf, alloc_len);
        }
        free(dst_buf);
        free(entry);
        return CA_ERR_NOMEM;
    }
    memcpy(entry->path, path, plen);
    entry->start_sample = start_sample;
    entry->end_sample = end_sample;
    entry->dst_fmt = dst_fmt;
    entry->src_fmt = src_fmt;
    entry->rate = (int)rate;
    entry->bits = (int)bits;
    entry->channels = (int)chs;
    size_t dst_bpf = (size_t)chs * (size_t)eng_fmt_sample_bytes(dst_fmt);
    entry->frames = dst_bpf > 0 ? (uint64_t)(out_off / dst_bpf) : 0;
    entry->data = dst_buf;
    entry->nbytes = out_off;
    entry->alloc_len = alloc_len;
    entry->mlocked = locked;
    entry->token = g_next_token++;
    entry->refcount = 0;
    entry->evicted = 0;
    entry->last_used = ++g_cache_clock;
    *out_entry = entry;
    return CA_OK;
}

/* Return zero-copy pointer & byte slice for (path, s0, s1) at `dst_fmt`.
 * Whole-file hit for CUE images returns a direct pointer offset inside ONE
 * contiguous mlock'd PackedCacheEntry (0 bytes copied).
 * Caller receives an entry with `refcount` already incremented by +1 (unless
 * `add_ref == 0`, used by PRELOAD). */
static int cache_get_or_load_packed(const char *path, int64_t s0, int64_t s1,
                                    int dst_fmt, int add_ref,
                                    const uint8_t **out_ptr, size_t *out_bytes,
                                    PackedCacheEntry **out_entry)
{
    *out_ptr = NULL;
    *out_bytes = 0;
    *out_entry = NULL;

    /* 1. Exact window hit */
    int idx = cache_find(path, s0, s1, dst_fmt);
    if (idx >= 0) {
        PackedCacheEntry *e = g_cache[idx];
        if (add_ref) {
            e->refcount++;
        }
        *out_ptr = e->data;
        *out_bytes = e->nbytes;
        *out_entry = e;
        return CA_OK;
    }

    /* 2. Whole-image contiguous hit for CUE slices */
    if (s0 > 0 || s1 > 0) {
        int widx = cache_find(path, 0, 0, dst_fmt);
        if (widx >= 0) {
            PackedCacheEntry *w = g_cache[widx];
            size_t dst_bpf =
                (size_t)w->channels * (size_t)eng_fmt_sample_bytes(dst_fmt);
            uint64_t ws = (s0 > 0) ? (uint64_t)s0 : 0;
            uint64_t we = (s1 > 0 && (uint64_t)s1 < w->frames)
                              ? (uint64_t)s1
                              : w->frames;
            if (we > ws && dst_bpf > 0) {
                if (add_ref) {
                    w->refcount++;
                }
                *out_ptr = w->data + (size_t)(ws * (uint64_t)dst_bpf);
                *out_bytes = (size_t)((we - ws) * (uint64_t)dst_bpf);
                *out_entry = w;
                return CA_OK;
            }
        }
    }

    /* 3. Load from disk via F_NOCACHE + 1-pass pre-pack + mlock */
    PackedCacheEntry *entry = NULL;
    int rc = load_wav_prepacked(path, s0, s1, dst_fmt, &entry);
    if (rc != CA_OK) {
        return rc;
    }

    if ((uint64_t)entry->nbytes <= g_cache_cap && g_cache_cap > 0) {
        while (g_cache_count >= ENG_CACHE_MAX_ENTRIES) {
            cache_evict_oldest();
        }
        if (g_cache_usage + (uint64_t)entry->nbytes > g_cache_cap) {
            cache_evict_to(g_cache_cap - (uint64_t)entry->nbytes);
        }
        g_cache[g_cache_count++] = entry;
        g_cache_usage += (uint64_t)entry->nbytes;
    } else if (add_ref) {
        /* Oversized track: hold on retired list until IOProc releases it */
        retired_add(entry);
    } else {
        /* Preload of oversized entry that doesn't fit cap: release cleanly */
        entry_destroy(entry);
        return CA_OK;
    }

    if (add_ref) {
        entry->refcount++;
    }
    *out_ptr = entry->data;
    *out_bytes = entry->nbytes;
    *out_entry = entry;
    return CA_OK;
}

/* ------------------------------------------------------------------ */
/* Socket I/O helpers                                                  */
/* ------------------------------------------------------------------ */

static int read_exact(int fd, void *buf, size_t n)
{
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < n) {
        ssize_t r = read(fd, p + got, n - got);
        if (r == 0) {
            return -1; /* EOF: parent disconnected */
        }
        if (r < 0) {
            if (errno == EINTR) {
                if (g_sig_stop) {
                    return -1;
                }
                continue;
            }
            return -1;
        }
        got += (size_t)r;
    }
    return 0;
}

static int write_exact(int fd, const void *buf, size_t n)
{
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < n) {
        ssize_t w = write(fd, p + sent, n - sent);
        if (w < 0) {
            if (errno == EINTR) {
                continue;
            }
            return -1;
        }
        sent += (size_t)w;
    }
    return 0;
}

static int send_resp(int fd, int32_t rc, const void *payload, uint32_t len)
{
    EngRespHdr hdr;
    hdr.magic = ENG_RESP_MAGIC;
    hdr.rc = rc;
    hdr.payload_len = len;
    hdr.reserved = 0;
    if (write_exact(fd, &hdr, sizeof(hdr)) != 0) {
        return -1;
    }
    if (len > 0 && payload != NULL) {
        if (write_exact(fd, payload, len) != 0) {
            return -1;
        }
    }
    return 0;
}

static int send_err_resp(int fd, int32_t rc)
{
    const char *msg = g_eng_err[0] ? g_eng_err : ca_last_error();
    uint32_t len = (msg != NULL) ? (uint32_t)strlen(msg) : 0;
    return send_resp(fd, rc, msg, len);
}

/* ------------------------------------------------------------------ */
/* POSIX shared memory helper (for FLAC / DoP / arbitrary PCM)         */
/* ------------------------------------------------------------------ */

static int handle_shm_op(int cmd, const char *shm_name, int64_t byte_len,
                         int32_t src_fmt, int64_t start_frame)
{
    eng_set_err("");
    if (shm_name == NULL || shm_name[0] != '/' || byte_len <= 0 ||
        (uint64_t)byte_len > (2ULL * 1024ULL * 1024ULL * 1024ULL)) {
        eng_set_err("invalid shm descriptor");
        return CA_ERR_INTERNAL;
    }
    int sfd = shm_open(shm_name, O_RDONLY, 0);
    if (sfd < 0) {
        int e = errno;
        (void)shm_unlink(shm_name);
        char emsg[128];
        snprintf(emsg, sizeof(emsg), "shm_open(%s) failed: errno=%d (%s)",
                 shm_name, e, strerror(e));
        eng_set_err(emsg);
        return CA_ERR_INTERNAL;
    }
    struct stat st;
    if (fstat(sfd, &st) != 0 || st.st_size < (off_t)byte_len) {
        close(sfd);
        (void)shm_unlink(shm_name);
        eng_set_err("shm size mismatch");
        return CA_ERR_INTERNAL;
    }
    void *addr = mmap(NULL, (size_t)byte_len, PROT_READ, MAP_SHARED, sfd, 0);
    close(sfd);
    if (addr == MAP_FAILED) {
        (void)shm_unlink(shm_name);
        eng_set_err("mmap failed");
        return CA_ERR_NOMEM;
    }

    int rc = CA_ERR_INTERNAL;
    if (cmd == ENG_CMD_LOAD_SHM) {
        rc = ca_direct_load_raw(addr, (long long)byte_len, src_fmt,
                                (long long)start_frame);
    } else if (cmd == ENG_CMD_QUEUE_SHM) {
        rc = ca_direct_queue_next_raw(addr, (long long)byte_len, src_fmt);
    } else if (cmd == ENG_CMD_WRITE_SHM) {
        if (byte_len > INT32_MAX) {
            eng_set_err("write shm exceeds INT32_MAX");
            rc = CA_ERR_INTERNAL;
        } else {
            rc = ca_write(addr, (int)byte_len);
        }
    }

    (void)munmap(addr, (size_t)byte_len);
    (void)shm_unlink(shm_name);
    return rc;
}

/* ------------------------------------------------------------------ */
/* Command dispatch                                                    */
/* ------------------------------------------------------------------ */

static int handle_command(int cfd, const EngReqHdr *req, const char *payload)
{
    eng_set_err("");
    switch (req->cmd) {
    case ENG_CMD_PING: {
        int32_t pid = (int32_t)getpid();
        return send_resp(cfd, CA_OK, &pid, (uint32_t)sizeof(pid));
    }

    case ENG_CMD_SHUTDOWN:
        (void)send_resp(cfd, CA_OK, NULL, 0);
        return 1; /* clean exit */

    case ENG_CMD_LIST_DEVICES: {
        if (g_test_mode) {
            const char sim[] =
                "{\"devices\":[{\"id\":\"AppleUSBAudioEngine:RME:ADI-2/4:1\","
                "\"name\":\"RME ADI-2/4 Pro SE (53081363)\",\"device_id\":1,"
                "\"channels\":2,\"rates\":[44100,48000,88200,96000,176400,"
                "192000,352800,384000,705600,768000],"
                "\"is_default\":true,\"transport\":0}]}";
            return send_resp(cfd, CA_OK, sim, (uint32_t)(sizeof(sim) - 1));
        }
        int need = ca_list_devices(NULL, 0);
        if (need < 0) {
            return send_err_resp(cfd, need);
        }
        char *buf = (char *)malloc((size_t)need + 1);
        if (buf == NULL) {
            return send_err_resp(cfd, CA_ERR_NOMEM);
        }
        int rc = ca_list_devices(buf, need + 1);
        int sr = (rc == CA_OK)
                     ? send_resp(cfd, CA_OK, buf, (uint32_t)need)
                     : send_err_resp(cfd, rc);
        free(buf);
        return sr;
    }

    case ENG_CMD_SET_CONFIG: {
        ca_set_io_buffer_frames(req->iarg0);
        ca_set_rate_settle_ms(req->iarg1);
        ca_set_defer_start(req->iarg2);
        g_cfg_defer = req->iarg2 ? 1 : 0;
        if (req->iarg3 > 0) {
            uint64_t cap = (uint64_t)req->iarg3 * 1024ULL * 1024ULL;
            g_cache_cap = cap;
            cache_evict_to(g_cache_cap);
        }
        if (g_test_mode) {
            g_test_io_frames = req->iarg0 > 0 ? req->iarg0 : 4096;
            g_test_settle_ms = req->iarg1 >= 0 ? req->iarg1 : 200;
            g_test_defer = req->iarg2 ? 1 : 0;
        }
        return send_resp(cfd, CA_OK, NULL, 0);
    }

    case ENG_CMD_OPEN: {
        g_io_live = 0;
        g_pack_ops_during_io = 0;
        if (g_test_mode) {
            int rate = req->iarg0 > 0 ? req->iarg0 : 44100;
            int ch = req->iarg1 > 0 ? req->iarg1 : 2;
            int prev_rate = g_test_rate;
            g_test_rate = rate;
            g_test_ch = ch;
            g_test_dst_fmt = CA_PCM_S32LE;
            int pbytes = 0;
            if (prev_rate != rate && g_test_settle_ms > 0) {
                long long pf = ((long long)rate * g_test_settle_ms) / 1000LL;
                pbytes = (int)(pf * ch * 4);
            }
            ca_direct_stop();
            ca_test_set_pcm_format(g_test_dst_fmt, ch, pbytes);
            g_test_open = 1;
            g_test_started = g_test_defer ? 0 : 1;
            g_io_live = g_test_started;
            return send_resp(cfd, CA_OK, NULL, 0);
        }
        int rc = ca_open(payload, req->iarg0, req->iarg1, req->iarg2,
                         req->iarg3);
        if (rc == CA_OK && !g_cfg_defer) {
            g_io_live = 1;
        }
        return (rc == CA_OK) ? send_resp(cfd, CA_OK, NULL, 0)
                             : send_err_resp(cfd, rc);
    }

    case ENG_CMD_START_IO: {
        if (g_test_mode) {
            if (!g_test_open) {
                return send_err_resp(cfd, CA_ERR_CLOSED);
            }
            g_test_started = 1;
            g_io_live = 1;
            return send_resp(cfd, CA_OK, NULL, 0);
        }
        int rc = ca_start_io();
        if (rc == CA_OK) {
            g_io_live = 1;
        }
        return (rc == CA_OK) ? send_resp(cfd, CA_OK, NULL, 0)
                             : send_err_resp(cfd, rc);
    }

    case ENG_CMD_CLOSE: {
        g_io_live = 0;
        if (g_test_mode) {
            ca_direct_stop();
            g_test_open = 0;
            g_test_started = 0;
            return send_resp(cfd, CA_OK, NULL, 0);
        }
        ca_close();
        if (!ca_last_close_clean()) {
            return send_err_resp(cfd, CA_ERR_TIMEOUT);
        }
        return send_resp(cfd, CA_OK, NULL, 0);
    }

    case ENG_CMD_GET_STATUS: {
        EngStatusWire w;
        memset(&w, 0, sizeof(w));
        if (g_test_mode) {
            if (g_test_open) {
                memcpy(w.sample_format, "S32LE", 5);
                w.bits_per_channel = 32;
                w.bytes_per_frame = g_test_ch * 4;
                w.channels = g_test_ch;
                w.nominal_rate = g_test_rate;
                w.is_integer_mode = 1;
                w.is_hog_mode = 1;
            }
            return send_resp(cfd, CA_OK, &w, (uint32_t)sizeof(w));
        }
        CaStatus st;
        ca_get_status(&st);
        memcpy(w.sample_format, st.sample_format, 8);
        w.bits_per_channel = st.bits_per_channel;
        w.bytes_per_frame = st.bytes_per_frame;
        w.channels = st.channels;
        w.nominal_rate = st.nominal_rate;
        w.is_integer_mode = st.is_integer_mode;
        w.is_hog_mode = st.is_hog_mode;
        w.device_gone = st.device_gone;
        w.underrun_count = st.underrun_count;
        w.bytes_written = (int64_t)st.bytes_written;
        w.bytes_consumed = (int64_t)st.bytes_consumed;
        return send_resp(cfd, CA_OK, &w, (uint32_t)sizeof(w));
    }

    case ENG_CMD_GET_EXT_STATUS: {
        ca_direct_reclaim();
        CaExtStatus ext;
        ca_get_ext_status(&ext);
        EngExtStatusWire w;
        memset(&w, 0, sizeof(w));
        w.io_buffer_frames =
            g_test_mode ? g_test_io_frames : ext.io_buffer_frames;
        w.io_buffer_min = ext.io_buffer_min;
        w.io_buffer_max = ext.io_buffer_max;
        w.ring_mlocked = ext.ring_mlocked;
        w.direct_active = ext.direct_active;
        w.direct_paused = ext.direct_paused;
        w.direct_finished = ext.direct_finished;
        w.direct_next_ready = ext.direct_next_ready;
        w.direct_mlocked = ext.direct_mlocked;
        w.direct_transitions = ext.direct_transitions;
        w.align_high = ext.align_high;
        w.app_nap_disabled = g_test_mode ? 1 : ext.app_nap_disabled;
        w.iokit_sleep_asserted =
            g_test_mode ? 1 : ca_is_iokit_sleep_asserted();
        w.cache_entries = g_cache_count;
        w.direct_pos = (int64_t)ext.direct_pos;
        w.direct_len = (int64_t)ext.direct_len;
        w.preroll_rem = (int64_t)ext.preroll_rem;
        w.cache_usage = (int64_t)g_cache_usage;
        w.cache_cap = (int64_t)g_cache_cap;
        return send_resp(cfd, CA_OK, &w, (uint32_t)sizeof(w));
    }

    case ENG_CMD_GET_HAL_DIAG: {
        ca_direct_reclaim();
        CaHalDiag d;
        ca_get_hal_diag(&d);
        EngHalDiagWire w;
        memset(&w, 0, sizeof(w));
        w.actual_sample_rate =
            g_test_mode ? (double)g_test_rate : d.actual_sample_rate;
        w.device_latency_frames =
            g_test_mode ? 13 : d.device_latency_frames;
        w.safety_offset_frames =
            g_test_mode ? 13 : d.safety_offset_frames;
        w.stream_latency_frames =
            g_test_mode ? 0 : d.stream_latency_frames;
        w.stream_usage_applied =
            g_test_mode ? (g_test_open ? 1 : 0) : d.stream_usage_applied;
        w.power_hint_applied =
            g_test_mode ? (g_test_open ? 1 : 0) : d.power_hint_applied;
        w.zero_copy_active = d.zero_copy_active;
        w.queued_tracks = d.queued_tracks;
        w.cache_mlocked_entries = cache_mlocked_count();
        w.sample_slips = (int64_t)d.sample_slips;
        w.zero_copy_handoffs = (int64_t)d.zero_copy_handoffs;
        w.pack_ops_during_io = g_pack_ops_during_io;
        return send_resp(cfd, CA_OK, &w, (uint32_t)sizeof(w));
    }

    case ENG_CMD_LOAD_WAV_FILE:
    case ENG_CMD_QUEUE_WAV_FILE:
    case ENG_CMD_PRELOAD_WAV_FILE: {
        ca_direct_reclaim();
        int dst_fmt = eng_active_dst_fmt();
        int add_ref = (req->cmd != ENG_CMD_PRELOAD_WAV_FILE) ? 1 : 0;
        const uint8_t *ptr = NULL;
        size_t nbytes = 0;
        PackedCacheEntry *entry = NULL;
        int rc = cache_get_or_load_packed(payload, req->larg0, req->larg1,
                                          dst_fmt, add_ref, &ptr, &nbytes,
                                          &entry);
        if (rc != CA_OK) {
            return send_err_resp(cfd, rc);
        }
        if (req->cmd == ENG_CMD_LOAD_WAV_FILE) {
            rc = ca_direct_load_ref(ptr, (long long)nbytes,
                                    (long long)req->iarg0, entry->mlocked,
                                    (unsigned long long)entry->token);
            if (rc != CA_OK) {
                entry_unref(entry);
            }
        } else if (req->cmd == ENG_CMD_QUEUE_WAV_FILE) {
            rc = ca_direct_enqueue_ref(ptr, (long long)nbytes, entry->mlocked,
                                       (unsigned long long)entry->token);
            if (rc != CA_OK) {
                entry_unref(entry);
            }
        } else {
            rc = CA_OK; /* pre-packed & mlock'd in g_cache */
        }
        return (rc == CA_OK) ? send_resp(cfd, CA_OK, NULL, 0)
                             : send_err_resp(cfd, rc);
    }

    case ENG_CMD_LOAD_SHM:
    case ENG_CMD_QUEUE_SHM:
    case ENG_CMD_WRITE_SHM: {
        int rc = handle_shm_op((int)req->cmd, payload, req->larg0,
                               req->iarg0, req->larg1);
        if (req->cmd == ENG_CMD_WRITE_SHM && rc >= 0) {
            int32_t nw = (int32_t)rc;
            return send_resp(cfd, CA_OK, &nw, (uint32_t)sizeof(nw));
        }
        return (rc == CA_OK) ? send_resp(cfd, CA_OK, NULL, 0)
                             : send_err_resp(cfd, rc);
    }

    case ENG_CMD_CLEAR_NEXT:
        ca_direct_clear_next();
        return send_resp(cfd, CA_OK, NULL, 0);

    case ENG_CMD_SET_PAUSE:
        ca_direct_set_pause(req->iarg0);
        return send_resp(cfd, CA_OK, NULL, 0);

    case ENG_CMD_SEEK: {
        int rc = ca_direct_seek((long long)req->larg0);
        return (rc == CA_OK) ? send_resp(cfd, CA_OK, NULL, 0)
                             : send_err_resp(cfd, rc);
    }

    case ENG_CMD_STOP_DIRECT:
        ca_direct_stop();
        return send_resp(cfd, CA_OK, NULL, 0);

    case ENG_CMD_DRAIN: {
        int rc = g_test_mode ? CA_OK : ca_drain(req->iarg0);
        return (rc == CA_OK) ? send_resp(cfd, CA_OK, NULL, 0)
                             : send_err_resp(cfd, rc);
    }

    case ENG_CMD_FLUSH:
        ca_flush();
        return send_resp(cfd, CA_OK, NULL, 0);

    case ENG_CMD_CLEAR_CACHE:
        cache_clear();
        return send_resp(cfd, CA_OK, NULL, 0);

    case ENG_CMD_CACHE_STATS: {
        ca_direct_reclaim();
        struct {
            int64_t usage;
            int64_t cap;
            int32_t entries;
            int32_t reserved;
        } cs;
        cs.usage = (int64_t)g_cache_usage;
        cs.cap = (int64_t)g_cache_cap;
        cs.entries = g_cache_count;
        cs.reserved = 0;
        return send_resp(cfd, CA_OK, &cs, (uint32_t)sizeof(cs));
    }

    case ENG_CMD_TEST_RENDER:
    case ENG_CMD_TEST_RENDER_TS: {
        if (!g_test_mode || req->iarg0 <= 0 || req->iarg0 > 1048576) {
            return send_err_resp(cfd, CA_ERR_UNSUPPORTED);
        }
        if (!g_test_started) {
            eng_set_err("IOProc not started yet");
            return send_err_resp(cfd, CA_ERR_CLOSED);
        }
        uint8_t *out = (uint8_t *)malloc((size_t)req->iarg0);
        if (out == NULL) {
            return send_err_resp(cfd, CA_ERR_NOMEM);
        }
        int n = (req->cmd == ENG_CMD_TEST_RENDER_TS)
                    ? ca_test_render_ex(out, req->iarg0, (double)req->larg0)
                    : ca_test_render(out, req->iarg0);
        int sr = send_resp(cfd, CA_OK, out, (uint32_t)(n > 0 ? n : 0));
        free(out);
        return sr;
    }

    default:
        eng_set_err("unknown engine command");
        return send_err_resp(cfd, CA_ERR_UNSUPPORTED);
    }
}

int main(int argc, char **argv)
{
    const char *sock_path = NULL;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--socket") == 0 && i + 1 < argc) {
            sock_path = argv[++i];
        } else if (strcmp(argv[i], "--cache-mb") == 0 && i + 1 < argc) {
            long long mb = atoll(argv[++i]);
            if (mb >= 128 && mb <= 32768) {
                g_cache_cap = (uint64_t)mb * 1024ULL * 1024ULL;
            }
        } else if (strcmp(argv[i], "--test-mode") == 0) {
            g_test_mode = 1;
        }
    }
    if (sock_path == NULL || sock_path[0] == '\0') {
        fprintf(stderr, "usage: %s --socket <path> [--cache-mb N] [--test-mode]\n",
                argv[0]);
        return 2;
    }

    signal(SIGPIPE, SIG_IGN);
    {
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_handler = on_signal;
        sigemptyset(&sa.sa_mask);
        /* No SA_RESTART so accept()/read() interrupt promptly on SIGTERM/SIGINT */
        sigaction(SIGTERM, &sa, NULL);
        sigaction(SIGINT, &sa, NULL);
    }

    /* v1.7.0: register zero-copy ref-release callback & keep IPC control
     * thread at normal OS QoS (do NOT force P-core boost via
     * QOS_CLASS_USER_INTERACTIVE — CoreAudio gives IOProc real-time class). */
    ca_direct_set_ref_release_cb(on_ref_release);

    int lfd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (lfd < 0) {
        perror("socket");
        return 1;
    }
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(sock_path) >= sizeof(addr.sun_path)) {
        fprintf(stderr, "socket path too long\n");
        close(lfd);
        return 1;
    }
    strncpy(addr.sun_path, sock_path, sizeof(addr.sun_path) - 1);
    (void)unlink(sock_path);

    mode_t old_um = umask(0077);
    int brc = bind(lfd, (struct sockaddr *)&addr, sizeof(addr));
    umask(old_um);
    if (brc != 0) {
        perror("bind");
        close(lfd);
        return 1;
    }
    (void)chmod(sock_path, 0600);
    if (listen(lfd, 2) != 0) {
        perror("listen");
        close(lfd);
        (void)unlink(sock_path);
        return 1;
    }

    /* Announce readiness to parent GUI process (zero polling delay). */
    fprintf(stdout, "READY\n");
    fflush(stdout);

    int cfd = accept(lfd, NULL, NULL);
    close(lfd);
    if (cfd < 0) {
        (void)unlink(sock_path);
        return 1;
    }

    char *payload = (char *)malloc(ENG_MAX_PAYLOAD + 1);
    if (payload == NULL) {
        close(cfd);
        (void)unlink(sock_path);
        return 1;
    }

    while (!g_sig_stop) {
        EngReqHdr req;
        if (read_exact(cfd, &req, sizeof(req)) != 0) {
            break; /* parent closed or crashed -> immediate clean teardown */
        }
        if (req.magic != ENG_REQ_MAGIC || req.payload_len > ENG_MAX_PAYLOAD) {
            break;
        }
        if (req.payload_len > 0) {
            if (read_exact(cfd, payload, req.payload_len) != 0) {
                break;
            }
        }
        payload[req.payload_len] = '\0';

        int hrc = handle_command(cfd, &req, payload);
        if (hrc != 0) {
            break; /* 1 = SHUTDOWN, -1 = socket write error */
        }
    }

    free(payload);
    close(cfd);
    if (!g_test_mode) {
        ca_close();
    } else {
        ca_direct_stop();
    }
    cache_clear();
    while (g_retired_head != NULL) {
        PackedCacheEntry *n = g_retired_head->retired_next;
        entry_destroy(g_retired_head);
        g_retired_head = n;
    }
    (void)unlink(sock_path);
    return 0;
}
