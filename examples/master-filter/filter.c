/* SPDX-License-Identifier: GPL-2.0-or-later */
/* master-filter: a resonant filter on the whole mix, an example of the audio SDK (docs/AUDIO-SDK.md).
 *
 * Two settings in the Mod Menu: FILTER (OFF / LOWPASS / HIGHPASS) and CUTOFF (0..40, 40 Hz to 16 kHz on an
 * exponential scale). The cutoff glides to a new value over about 30 ms (a dl_param), so turning it doesn't click.
 *
 * How: ev_audio_out (DL_ON_MASTER) hands the mod the master's block, after the mixer and the send effects, at
 * the input of the soft clip that feeds the outputs. A state-variable filter (dl_svf) per side runs over it. The
 * setting is changed on the UI thread, the filter runs on the audio thread: dl_param_set is the hand-off.
 *
 * Try it on the computer:
 *   python -m dirtyloader.sim examples/master-filter --set "FILTER=1" --set "CUTOFF=10" \
 *       --audio sweep:20:20000 --seconds 3 --out filtered.wav */
#include "dl/mod.h"
#include "m8-headless/fw.h"
#include "dl/audio.h"

static uint8_t mode;                                     /* 0 off, 1 lowpass, 2 highpass */
static uint8_t cutoff = 30;
static const char *const mode_names[] = { "OFF", "LOWPASS", "HIGHPASS" };

static struct dl_param cut;                             /* Hz */
static struct dl_svf filt[2];
static float set_hz;                                    /* the cutoff the filters were last set to */

static float cutoff_hz(void) { return dl_map_exp(dl_norm_u8(cutoff, 0, 40), 40.0f, 16000.0f); }

static void changed(void) { dl_param_set(&cut, cutoff_hz()); }   /* UI thread */

static const struct dl_setting mode_setting = { "FILTER", &mode, 0, 2, mode_names, changed };
static const struct dl_setting cutoff_setting = { "CUTOFF", &cutoff, 0, 40, 0, changed };

static void on_boot(void)
{
    const struct dl_core *core = dl_core();
    dl_param_init(&cut, cutoff_hz(), 30.0f);
    set_hz = 0.0f;
    if (core && core->version >= 0x500) {
        core->setting_add(&mode_setting);
        core->setting_add(&cutoff_setting);
    }
}

/* audio thread, once a block */
static int on_master(float *left, float *right, int frames)
{
    int m = mode;
    if (!m) return DL_AUDIO_PASS;
    float hz = dl_param_block(&cut);
    if (hz != set_hz) {                                 /* the coefficients cost a tan(): only when it moves */
        dl_svf_set(&filt[0], hz, 0.9f);
        dl_svf_set(&filt[1], hz, 0.9f);
        set_hz = hz;
    }
    for (int i = 0; i < frames; i++) {
        struct dl_svf_out l = dl_svf_run(&filt[0], left[i]);
        struct dl_svf_out r = dl_svf_run(&filt[1], right[i]);
        left[i] = m == 1 ? l.lp : l.hp;
        right[i] = m == 1 ? r.lp : r.hp;
    }
    return DL_AUDIO_PASS;                               /* in place: the next mod and the outputs get it */
}

DL_MOD("master-filter", "0.1.0", "Master filter (audio SDK example)",
       DL_INFO("dirtyloader", "A lowpass or highpass filter on the whole mix, with a cutoff that glides: an example "
                              "of the audio SDK's master hook, filter and smoothed parameter."),
       DL_ON(EV_BOOT, 50, on_boot),
       DL_ON_MASTER(DL_ORDER_EFFECT, on_master));
