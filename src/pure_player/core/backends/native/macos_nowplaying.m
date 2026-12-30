/*
 * macos_nowplaying.m — Native macOS Now Playing & Media Key bridge.
 *
 * Uses Apple's official MediaPlayer.framework (MPNowPlayingInfoCenter +
 * MPRemoteCommandCenter) so hardware media keys, AirPods/remote controls,
 * and macOS Control Center / Lock Screen Now Playing work natively on both
 * Apple Silicon (Mac Studio) and Intel (iMac Pro) without pyobjc.
 *
 * Build (handled by scripts/build_coreaudio_bridge.py):
 *   clang -O2 -Wall -Wextra -fobjc-arc -shared -fPIC \
 *     -framework MediaPlayer -framework Foundation -framework AppKit \
 *     -o libmacos_nowplaying.dylib macos_nowplaying.m
 */

#ifdef __APPLE__

#import <AppKit/AppKit.h>
#import <Foundation/Foundation.h>
#import <MediaPlayer/MediaPlayer.h>

#include <stdatomic.h>
#include <stdint.h>

enum {
    NP_CMD_PLAY = 1,
    NP_CMD_PAUSE = 2,
    NP_CMD_TOGGLE = 3,
    NP_CMD_STOP = 4,
    NP_CMD_NEXT = 5,
    NP_CMD_PREV = 6,
    NP_CMD_SEEK_ABS = 7,
};

enum {
    NP_STATE_STOPPED = 0,
    NP_STATE_PLAYING = 1,
    NP_STATE_PAUSED = 2,
};

typedef void (*np_command_cb)(int cmd, double arg);

static _Atomic(np_command_cb) g_cb = NULL;
static BOOL g_initialized = NO;
static NSMutableArray<id> *g_tokens = nil;
static NSString *g_cached_art_path = nil;
static MPMediaItemArtwork *g_cached_artwork = nil;

static void np_dispatch_main(dispatch_block_t block) {
    if ([NSThread isMainThread]) {
        block();
    } else {
        dispatch_async(dispatch_get_main_queue(), block);
    }
}

static void np_dispatch_main_sync(dispatch_block_t block) {
    if ([NSThread isMainThread]) {
        block();
    } else {
        dispatch_sync(dispatch_get_main_queue(), block);
    }
}

static void np_emit(int cmd, double arg) {
    np_command_cb cb = atomic_load_explicit(&g_cb, memory_order_acquire);
    if (cb != NULL) {
        cb(cmd, arg);
    }
}

static void np_register_simple(MPRemoteCommand *command, int cmd_id) {
    command.enabled = YES;
    id tok = [command addTargetWithHandler:^MPRemoteCommandHandlerStatus(
                          MPRemoteCommandEvent * _Nonnull event) {
        (void)event;
        np_emit(cmd_id, 0.0);
        return MPRemoteCommandHandlerStatusSuccess;
    }];
    if (tok != nil) {
        [g_tokens addObject:@[command, tok]];
    }
}

int np_api_version(void) {
    return 1;
}

int np_init(np_command_cb cb) {
    atomic_store_explicit(&g_cb, cb, memory_order_release);
    np_dispatch_main(^{
        if (g_initialized) {
            return;
        }
        g_tokens = [NSMutableArray array];
        MPRemoteCommandCenter *cc = [MPRemoteCommandCenter sharedCommandCenter];
        np_register_simple(cc.playCommand, NP_CMD_PLAY);
        np_register_simple(cc.pauseCommand, NP_CMD_PAUSE);
        np_register_simple(cc.togglePlayPauseCommand, NP_CMD_TOGGLE);
        np_register_simple(cc.stopCommand, NP_CMD_STOP);
        np_register_simple(cc.nextTrackCommand, NP_CMD_NEXT);
        np_register_simple(cc.previousTrackCommand, NP_CMD_PREV);

        cc.changePlaybackPositionCommand.enabled = YES;
        id seek_tok = [cc.changePlaybackPositionCommand
            addTargetWithHandler:^MPRemoteCommandHandlerStatus(
                MPRemoteCommandEvent * _Nonnull event) {
                if ([event isKindOfClass:[MPChangePlaybackPositionCommandEvent class]]) {
                    MPChangePlaybackPositionCommandEvent *pe =
                        (MPChangePlaybackPositionCommandEvent *)event;
                    np_emit(NP_CMD_SEEK_ABS, (double)pe.positionTime);
                }
                return MPRemoteCommandHandlerStatusSuccess;
            }];
        if (seek_tok != nil) {
            [g_tokens addObject:@[cc.changePlaybackPositionCommand, seek_tok]];
        }
        g_initialized = YES;
    });
    return 0;
}

static MPMediaItemArtwork *np_load_artwork(NSString *path) {
    if (path == nil || path.length == 0) {
        g_cached_art_path = nil;
        g_cached_artwork = nil;
        return nil;
    }
    if (g_cached_art_path != nil && [g_cached_art_path isEqualToString:path]) {
        return g_cached_artwork;
    }
    NSImage *img = [[NSImage alloc] initWithContentsOfFile:path];
    if (img == nil || img.size.width <= 0 || img.size.height <= 0) {
        g_cached_art_path = nil;
        g_cached_artwork = nil;
        return nil;
    }
    NSSize sz = img.size;
    MPMediaItemArtwork *art = [[MPMediaItemArtwork alloc]
        initWithBoundsSize:sz
            requestHandler:^NSImage * _Nonnull(CGSize requestedSize) {
                (void)requestedSize;
                return img;
            }];
    g_cached_art_path = [path copy];
    g_cached_artwork = art;
    return art;
}

void np_update_info(const char *title,
                    const char *artist,
                    const char *album,
                    const char *art_path,
                    double duration,
                    double elapsed,
                    double rate,
                    int playing_state) {
    NSString *ns_title = (title != NULL && title[0] != '\0')
                             ? [NSString stringWithUTF8String:title]
                             : @"Pure Player";
    NSString *ns_artist = (artist != NULL && artist[0] != '\0')
                              ? [NSString stringWithUTF8String:artist]
                              : nil;
    NSString *ns_album = (album != NULL && album[0] != '\0')
                             ? [NSString stringWithUTF8String:album]
                             : nil;
    NSString *ns_art = (art_path != NULL && art_path[0] != '\0')
                           ? [NSString stringWithUTF8String:art_path]
                           : nil;

    np_dispatch_main(^{
        MPNowPlayingInfoCenter *center = [MPNowPlayingInfoCenter defaultCenter];
        NSMutableDictionary<NSString *, id> *info = [NSMutableDictionary dictionary];
        info[MPMediaItemPropertyTitle] = ns_title ?: @"Pure Player";
        if (ns_artist != nil) {
            info[MPMediaItemPropertyArtist] = ns_artist;
        }
        if (ns_album != nil) {
            info[MPMediaItemPropertyAlbumTitle] = ns_album;
        }
        if (duration > 0.0) {
            info[MPMediaItemPropertyPlaybackDuration] = @(duration);
        }
        info[MPNowPlayingInfoPropertyElapsedPlaybackTime] = @(elapsed > 0.0 ? elapsed : 0.0);
        info[MPNowPlayingInfoPropertyPlaybackRate] = @(rate);
        info[MPNowPlayingInfoPropertyMediaType] = @(MPNowPlayingInfoMediaTypeAudio);

        MPMediaItemArtwork *art = np_load_artwork(ns_art);
        if (art != nil) {
            info[MPMediaItemPropertyArtwork] = art;
        }

        center.nowPlayingInfo = info;
        if (playing_state == NP_STATE_PLAYING) {
            center.playbackState = MPNowPlayingPlaybackStatePlaying;
        } else if (playing_state == NP_STATE_PAUSED) {
            center.playbackState = MPNowPlayingPlaybackStatePaused;
        } else {
            center.playbackState = MPNowPlayingPlaybackStateStopped;
        }
    });
}

void np_clear(void) {
    np_dispatch_main(^{
        MPNowPlayingInfoCenter *center = [MPNowPlayingInfoCenter defaultCenter];
        center.nowPlayingInfo = nil;
        center.playbackState = MPNowPlayingPlaybackStateStopped;
        g_cached_art_path = nil;
        g_cached_artwork = nil;
    });
}

void np_shutdown(void) {
    atomic_store_explicit(&g_cb, NULL, memory_order_release);
    np_dispatch_main_sync(^{
        if (g_tokens != nil) {
            for (NSArray *pair in g_tokens) {
                MPRemoteCommand *cmd = pair[0];
                id tok = pair[1];
                [cmd removeTarget:tok];
                cmd.enabled = NO;
            }
            [g_tokens removeAllObjects];
            g_tokens = nil;
        }
        MPNowPlayingInfoCenter *center = [MPNowPlayingInfoCenter defaultCenter];
        center.nowPlayingInfo = nil;
        center.playbackState = MPNowPlayingPlaybackStateStopped;
        g_cached_art_path = nil;
        g_cached_artwork = nil;
        g_initialized = NO;
    });
}

#endif /* __APPLE__ */
