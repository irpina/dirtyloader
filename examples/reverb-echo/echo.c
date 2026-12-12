/* SPDX-License-Identifier: GPL-2.0-or-later */
/* reverb-echo: the reverb send becomes a tempo-synced echo. An example of the audio SDK's send-effect hook and of
 * a delay line in the RAM core lends out (docs/AUDIO-SDK.md).
 *
 * Settings: ECHO TIME (1/16 to 3/8, in sixteenth notes at the song's tempo) and ECHO FEEDBACK (0..15). Each
 * repeat is a little darker than the last (a one-pole lowpass in the loop).
 *
 * How: ev_fx_audio (DL_ON_SEND_FX) hands the mod each send effect's input block; the mod takes the reverb's
 * (DL_AUDIO_TAKE) and writes its own output into the block, so the stock reverb doesn't run. Everything sent to
 * the reverb, the tracks' REV SEND and the MFX and delay returns, goes through the echo. The delay line is 16-bit
 * (dl_delay16) in RAM from core's ram_claim: 32 KB holds 16384 samples, 0.37 s, so a long time at a slow tempo is
 * cut to that. With no RAM to claim (an older core, or another mod took it) the mod leaves the reverb alone.
 *
 * Try it on the computer:
 *   python -m dirtyloader.sim examples/reverb-echo --tempo 120 --audio impulse --at reverb --tail 2 --out echo.wav */
#include "dl/mod.h"
#include "m8-headless/fw.h"
#include "dl/audio.h"

static uint8_t sixteenths = 2;                           /* 1..6 sixteenth notes */
static uint8_t feedback = 8;
static const char *const time_names[] = { "1/16", "1/8", "3/16", "1/4", "5/16", "3/8" };

static struct dl_delay16 line;
static int ready;
static struct dl_onepole tone;
static struct dl_param fb, len;                         /* feedback 0..0.9; the time in samples */

static void changed(void)                               /* UI thread */
{
    dl_param_set(&fb, 0.06f * (float)feedback);
    dl_param_set(&len, (float)sixteenths);              /* in sixteenths: the audio thread turns it into samples */
}

static const struct dl_setting time_setting = { "ECHO TIME", &sixteenths, 1, 6, time_names, changed };
static const struct dl_setting fb_setting = { "ECHO FEEDBACK", &feedback, 0, 15, 0, changed };

static void on_boot(void)
{
    const struct dl_core *core = dl_core();
    uint32_t n = dl_audio_claim_pow2(16384, sizeof(int16_t));
    int16_t *buf = dl_audio_claim(core, n * sizeof(int16_t));
    if (buf) ready = dl_delay16_init(&line, buf, n) != 0;
    dl_onepole_set(&tone, 3500.0f);
    dl_param_init(&fb, 0.06f * (float)feedback, 50.0f);
    dl_param_init(&len, (float)sixteenths, 200.0f);     /* a slow glide, like tape when the time changes */
    if (core && core->version >= 0x500) {
        core->setting_add(&time_setting);
        core->setting_add(&fb_setting);
    }
}

/* audio thread */
static int on_send_fx(int stage, float *left, float *right)
{
    if (stage != FW_FX_REVERB || !ready) return DL_AUDIO_PASS;
    float g = dl_param_block(&fb);
    float d = dl_beats_to_samples(0.25f * dl_param_block(&len));
    d = dl_clampf(d, 1.0f, (float)line.mask - 1.0f);
    for (int i = 0; i < DL_AUDIO_FRAMES; i++) {
        float in = 0.5f * (left[i] + right[i]);
        float wet = dl_delay16_read(&line, d);
        dl_delay16_write(&line, dl_softclip(in + dl_onepole_lp(&tone, wet) * g));
        left[i] = right[i] = wet;
    }
    return DL_AUDIO_TAKE;
}

DL_MOD("reverb-echo", "0.1.0", "Reverb to echo (audio SDK example)",
       DL_INFO("dirtyloader", "Turns the reverb send into a tempo-synced echo: an example of the audio SDK's "
                              "send-effect hook and of a delay line in RAM core lends."),
       DL_ON(EV_BOOT, 50, on_boot),
       DL_ON_SEND_FX(DL_ORDER_EFFECT, on_send_fx));
