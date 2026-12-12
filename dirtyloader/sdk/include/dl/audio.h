/* SPDX-License-Identifier: GPL-2.0-or-later */
/* The audio layer of the mod SDK: where a mod can reach the M8's sound, the prototypes of those handlers (checked
 * by the compiler), block helpers, parameters handed from the UI thread to the audio thread, tempo, and buffers
 * from core's spare RAM. docs/AUDIO-SDK.md is the guide.
 *
 *     #include "dl/mod.h"
 *     #include "m8-headless/fw.h"              (each firmware's own header: block size, tempo, ram)
 *     #include "dl/core.h"
 *     #include "dl/audio.h"                    (and dl/dsp.h with it)
 *
 *     static int master(float *l, float *r, int n) { ...; return DL_AUDIO_PASS; }
 *     DL_MOD("my-fx", "0.1.0", "My effect", DL_ON_MASTER(50, master));
 *
 * One audio block, in the order the firmware runs it (one audio interrupt, IRQ 70; 44.1 kHz; FW_AUDIO_FRAMES
 * frames: 64 on the Headless, 32 on the Model:02 and Model:01):
 *
 *     DL_ON_BLOCK_START  ev_render_in       the interrupt starts (nothing has rendered)
 *     DL_ON_CONTROL      ev_render_params   the sequencer clock runs first in the graph: read tempo, ramp params
 *       (the sequencer ticks: ev_seq_tick, ev_row, ev_note, ev_fx_row, ev_mod_apply ... run in here)
 *     DL_ON_TRACK        ev_track_audio     each track's voice has rendered: change its blocks in place, before
 *                                           its mixer strip (DRY) and its MFX, delay and reverb sends read them
 *     DL_ON_SEND_FX      ev_fx_audio        each send effect's input, before it runs: MFX (stereo), delay (mono,
 *                                           right is 0), reverb (stereo, with the delay and MFX returns in it).
 *                                           Take MFX or the reverb to replace it: your blocks are its output
 *     DL_ON_MASTER       ev_audio_out       the master output after the mixer and the send effects, at the
 *                                           input of the soft clip that feeds USB and the headphones
 *     DL_ON_BLOCK_END    ev_render_out      the interrupt ends
 *
 * The buffers are the firmware's own float blocks: process them in place. Full scale is +-1.0; the soft clip
 * after ev_audio_out rounds off what goes past it. A track or send that is silent has no blocks, so its handler
 * doesn't run that block (ev_audio_out always runs while a mod subscribes: core gives it zeroed blocks).
 *
 * The audio thread must finish in time: a Headless block is 1,451 us, a Model:02 block 726 us, and the firmware
 * uses up to half of that with every track playing. Keep a mod under ~100 us a block (docs/PERF-MON.md). On it:
 * no SD card, no drawing, no core API but midi_send, no waiting. Hand values over from the UI thread in single
 * words (struct dl_param below). */
#ifndef DIRTYLOADER_DL_AUDIO_H
#define DIRTYLOADER_DL_AUDIO_H

#include <stdint.h>
#include "dl/mod.h"
#include "dl/core.h"

#ifndef FW_AUDIO_FRAMES
#error "include m8-headless/fw.h (the firmware's header) before dl/audio.h"
#endif

#define DL_AUDIO_RATE       FW_AUDIO_RATE           /* 44100 */
#ifndef DL_AUDIO_RATE_F
#define DL_AUDIO_RATE_F     ((float)FW_AUDIO_RATE)
#endif
#define DL_AUDIO_FRAMES     FW_AUDIO_FRAMES         /* this firmware's block: 64 Headless, 32 Model:02 / Model:01 */
#define DL_AUDIO_MAX_FRAMES 64                      /* the largest block on any firmware: size scratch arrays by it */
#define DL_AUDIO_BLOCK_HZ   ((float)FW_AUDIO_RATE / (float)FW_AUDIO_FRAMES)   /* blocks a second */

#include "dl/dsp.h"

/* ---- the handlers -------------------------------------------------------------------------------------------- */
/* What an int handler returns: PASS lets the next mod and the firmware carry on; TAKE stops the event (master:
   no later mod's handler runs; send FX: the stock effect doesn't run and your blocks are its output). */
#define DL_AUDIO_PASS 0
#define DL_AUDIO_TAKE 1

typedef int  dl_master_fn(float *left, float *right, int frames);       /* ev_audio_out */
typedef void dl_track_fn(float *left, float *right, int track);         /* ev_track_audio: track 0..7 */
typedef int  dl_send_fx_fn(int stage, float *left, float *right);       /* ev_fx_audio: stage FW_FX_*, frames
                                                                            DL_AUDIO_FRAMES; right is 0 for the delay */
typedef void dl_control_fn(void *clock);                                 /* ev_render_params: FW_CLOCK_OBJ */
typedef void dl_block_fn(void);                                          /* ev_render_in, ev_render_out */

/* DL_ON for each audio event, with the handler's prototype checked: a handler with the wrong arguments (which
   would read garbage registers in the audio interrupt) doesn't compile ("pointer type mismatch"). */
#define DL_AUDIO_CHECKED_(type, fn) ((void *)(1 ? (fn) : (type *)0))
#define DL_ON_MASTER(order, fn)      { EV_AUDIO_OUT, (order), DL_AUDIO_CHECKED_(dl_master_fn, fn) }
#define DL_ON_TRACK(order, fn)       { EV_TRACK_AUDIO, (order), DL_AUDIO_CHECKED_(dl_track_fn, fn) }
#define DL_ON_SEND_FX(order, fn)     { EV_FX_AUDIO, (order), DL_AUDIO_CHECKED_(dl_send_fx_fn, fn) }
#define DL_ON_CONTROL(order, fn)     { EV_RENDER_PARAMS, (order), DL_AUDIO_CHECKED_(dl_control_fn, fn) }
#define DL_ON_BLOCK_START(order, fn) { EV_RENDER_IN, (order), DL_AUDIO_CHECKED_(dl_block_fn, fn) }
#define DL_ON_BLOCK_END(order, fn)   { EV_RENDER_OUT, (order), DL_AUDIO_CHECKED_(dl_block_fn, fn) }

/* order, for the audio events (CORE-EVENTS.md): 10-49 make sound, 50-89 change sound already made */
#define DL_ORDER_SOURCE  30
#define DL_ORDER_EFFECT  50
#define DL_ORDER_METER   90                         /* reads what the others left: meters, recorders */

/* ---- blocks ---------------------------------------------------------------------------------------------------- */
static inline void dl_block_zero(float *b, int n) { for (int i = 0; i < n; i++) b[i] = 0.0f; }
static inline void dl_block_copy(float *d, const float *s, int n) { for (int i = 0; i < n; i++) d[i] = s[i]; }
static inline void dl_block_gain(float *b, int n, float g) { for (int i = 0; i < n; i++) b[i] *= g; }
static inline void dl_block_add(float *d, const float *s, int n, float g) { for (int i = 0; i < n; i++) d[i] += s[i] * g; }
/* a gain ramped across the block from g0 to g1: a level change without a click */
static inline void dl_block_ramp(float *b, int n, float g0, float g1)
{
    float g = g0, step = (g1 - g0) / (float)n;
    for (int i = 0; i < n; i++) { g += step; b[i] *= g; }
}
/* wet/dry: dry = dry * (1 - mix) + wet * mix */
static inline void dl_block_mix(float *dry, const float *wet, int n, float mix)
{
    for (int i = 0; i < n; i++) dry[i] += (wet[i] - dry[i]) * mix;
}
static inline float dl_block_peak(const float *b, int n)
{
    float p = 0.0f;
    for (int i = 0; i < n; i++) { float a = dl_absf(b[i]); if (a > p) p = a; }
    return p;
}
static inline float dl_block_sumsq(const float *b, int n)              /* rms = sqrt(sumsq / n) */
{
    float s = 0.0f;
    for (int i = 0; i < n; i++) s += b[i] * b[i];
    return s;
}
/* a stereo pair through a per-sample function of the mod's: dl_block_each(l, r, n, fn, state) */
typedef float dl_sample_fn(void *state, float x, int channel);
static inline void dl_block_each(float *l, float *r, int n, dl_sample_fn *fn, void *state)
{
    for (int i = 0; i < n; i++) {
        l[i] = fn(state, l[i], 0);
        if (r) r[i] = fn(state, r[i], 1);
    }
}

/* ---- parameters: UI thread to audio thread --------------------------------------------------------------------- */
/* The UI thread (a key, a setting's changed(), MIDI) sets the target, one 32-bit store; the audio thread moves the
   value toward it, a little each block, so a change doesn't click. */
struct dl_param { volatile float target; float value, coef; };
/* on the UI thread, at boot: the starting value and how long a change takes (63% of the way), in ms */
static inline void dl_param_init(struct dl_param *p, float v, float ms)
{
    p->target = p->value = v;
    p->coef = dl_coef_ms(ms, (float)DL_AUDIO_FRAMES);
}
static inline void dl_param_set(struct dl_param *p, float v) { p->target = v; }        /* UI thread */
static inline void dl_param_jump(struct dl_param *p) { p->value = p->target; }          /* audio thread */
/* audio thread, once a block: the value for this block */
static inline float dl_param_block(struct dl_param *p)
{
    float t = p->target, v = p->value;
    v += (t - v) * p->coef;
    if (dl_absf(t - v) < 1e-6f) v = t;
    return p->value = v;
}
/* audio thread, once a block: this block's start and end, for a ramp across it (dl_block_ramp) */
static inline void dl_param_span(struct dl_param *p, float *from, float *to)
{
    *from = p->value;
    *to = dl_param_block(p);
}

/* A setting's byte as a number: 0..1 across its range, or exponential between lo and hi (frequencies, times) */
static inline float dl_norm_u8(uint8_t v, uint8_t min, uint8_t max)
{
    return max > min ? (float)(v - min) / (float)(max - min) : 0.0f;
}
static inline float dl_map_lin(float x, float lo, float hi) { return lo + (hi - lo) * x; }
static inline float dl_map_exp(float x, float lo, float hi) { return lo * dl_exp2f(x * dl_log2f(hi / lo)); }

/* ---- tempo ------------------------------------------------------------------------------------------------------- */
/* the song's tempo from the firmware (fw_bpm), or 120 while it reads as nonsense (before a song loads) */
static inline float dl_audio_bpm(void)
{
#ifdef fw_bpm
    float b = fw_bpm;
    if (b >= 20.0f && b <= 999.0f) return b;
#endif
    return 120.0f;
}
/* samples in `beats` beats at the current tempo (0.25: a sixteenth) */
static inline float dl_beats_to_samples(float beats) { return beats * 60.0f * DL_AUDIO_RATE_F / dl_audio_bpm(); }

/* ---- buffers --------------------------------------------------------------------------------------------------- */
/* A buffer from the RAM the firmware never uses (core 0.6's ram_claim: about 40 KB shared by every mod, first come
   first served). Call at ev_boot, from the UI thread; 0 when the core is older, the RAM is gone or there is none
   on this firmware: run without the effect that needs it then. Not zeroed (dl_delay_init zeroes a delay line). */
static inline void *dl_audio_claim(const struct dl_core *core, uint32_t bytes)
{
    if (!core || core->version < 0x600 || !core->ram_claim) return 0;
    return core->ram_claim(bytes);
}
/* the most samples of `bytes_each` that fit, a power of two, at most `want`: claim that many */
static inline uint32_t dl_audio_claim_pow2(uint32_t want, uint32_t bytes_each)
{
#ifdef FW_SPARE_RAM
    uint32_t room = (uint32_t)(FW_SPARE_RAM_END - FW_SPARE_RAM) / bytes_each;
    uint32_t n = dl_pow2_floor(want < room ? want : room);
    return n;
#else
    (void)bytes_each;
    return dl_pow2_floor(want);
#endif
}

#endif
