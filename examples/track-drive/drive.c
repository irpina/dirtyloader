/* SPDX-License-Identifier: GPL-2.0-or-later */
/* track-drive: saturation on one track, or all of them, before the track's mixer strip and sends. An example of
 * the audio SDK's track hook (docs/AUDIO-SDK.md).
 *
 * Settings: DRIVE TRACK (ALL, or 1..8) and DRIVE (0..16: off, then up to about +24 dB into a tanh curve, with the
 * level brought back down so a quiet sound stays about as loud).
 *
 * How: ev_track_audio (DL_ON_TRACK) hands the mod a track's block right after its instrument rendered it. The
 * handler keeps no state between calls on purpose: while an instrument change crossfades, the firmware calls it
 * twice in a block for the same track (the old voice and the new), and a filter's memory would mix the two. A
 * silent track has no block and the handler isn't called for it.
 *
 * Try it on the computer:
 *   python -m dirtyloader.sim examples/track-drive --set "DRIVE=12" --audio sine:110 --at track1 --out driven.wav */
#include "dl/mod.h"
#include "m8-headless/fw.h"
#include "dl/audio.h"

static uint8_t which;                                    /* 0 all, 1..8 one track */
static uint8_t drive = 8;
static const char *const which_names[] = { "ALL", "1", "2", "3", "4", "5", "6", "7", "8" };

static volatile float pre = 1.0f, post = 1.0f;          /* written on the UI thread, read on the audio thread */

static void changed(void)
{
    if (!drive) { pre = post = 1.0f; return; }
    float g = dl_db_to_gain(1.5f * (float)drive);       /* up to +24 dB */
    pre = g;
    post = 1.0f / dl_tanh_fast(g);                      /* a full-scale input comes out at full scale */
}

static const struct dl_setting which_setting = { "DRIVE TRACK", &which, 0, 8, which_names, changed };
static const struct dl_setting drive_setting = { "DRIVE", &drive, 0, 16, 0, changed };

static void on_boot(void)
{
    const struct dl_core *core = dl_core();
    changed();
    if (core && core->version >= 0x500) {
        core->setting_add(&which_setting);
        core->setting_add(&drive_setting);
    }
}

/* audio thread: track is 0..7 */
static void on_track(float *left, float *right, int track)
{
    if (!drive || (which && which != track + 1)) return;
    float a = pre, b = post;
    for (int i = 0; i < DL_AUDIO_FRAMES; i++) {
        left[i] = dl_tanh_fast(left[i] * a) * b;
        right[i] = dl_tanh_fast(right[i] * a) * b;
    }
}

DL_MOD("track-drive", "0.1.0", "Track drive (audio SDK example)",
       DL_INFO("dirtyloader", "Saturation on a track's sound before its mixer strip: an example of the audio SDK's "
                              "track hook."),
       DL_ON(EV_BOOT, 50, on_boot),
       DL_ON_TRACK(DL_ORDER_EFFECT, on_track));
