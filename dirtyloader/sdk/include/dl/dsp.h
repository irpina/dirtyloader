/* SPDX-License-Identifier: GPL-2.0-or-later */
/* DSP for mods on the M8's Cortex-M7: float maths without libm, filters, delay lines, oscillators, envelopes,
 * saturation and Q15/Q31 fixed point. Header-only: every function is static inline, so a mod links only what it
 * calls. docs/AUDIO-SDK.md walks through it.
 *
 *     #include "m8-headless/fw.h"
 *     #include "dl/audio.h"            (includes this file)
 *
 * The M7 has a single-precision FPU (fpv5-d16 also does doubles, but slowly and the PC harness can't run them).
 * Everything here is float, with f constants. Including this header makes a double promotion in the rest of the
 * file a compile error (-Wdouble-promotion): `x * 0.5` is caught, `x * 0.5f` is right. Define DL_ALLOW_DOUBLE
 * before including it to turn that off.
 *
 * Accuracy, measured in the harness against Python's maths (tests/test_audio_sdk.py checks these):
 *     dl_sin2pi, dl_cos2pi 1e-6 absolute (the argument in turns: keep an oscillator's phase in 0..1)
 *     dl_sinf, dl_cosf     2e-6 absolute within +-4 pi; a float holds a large angle less exactly (1e-4 at 1000 rad)
 *     dl_exp2f             2e-6 relative over -20..20;  dl_log2f  2e-6 absolute over 2e-9..5e8
 *     dl_tanf              5e-6 relative below 1.5 rad (prewarping a cutoff up to 21 kHz)
 *     dl_db_to_gain, dl_note_hz  2e-6 relative;  dl_sqrtf  the FPU's own (vsqrt)
 *     dl_tanhf             1e-6 absolute;  dl_tanh_fast  0.025 absolute (a soft clip, not a tanh)
 * Nothing here allocates; buffers for delay lines come from the mod (core's ram_claim, or a static array). */
#ifndef DIRTYLOADER_DL_DSP_H
#define DIRTYLOADER_DL_DSP_H

#include <stdint.h>

#ifndef DL_ALLOW_DOUBLE
#pragma GCC diagnostic error "-Wdouble-promotion"
#endif

#if defined(__ARM_FEATURE_DSP) || defined(__ARM_FEATURE_SAT)
#include <arm_acle.h>
#endif

#ifndef DL_AUDIO_RATE_F
#define DL_AUDIO_RATE_F 44100.0f
#endif

#define DL_PI       3.14159265358979f
#define DL_TWO_PI   6.28318530717959f
#define DL_HALF_PI  1.57079632679490f

/* ---- small things ---------------------------------------------------------------------------------------------- */
static inline float dl_absf(float x) { return x < 0.0f ? -x : x; }
static inline float dl_minf(float a, float b) { return a < b ? a : b; }
static inline float dl_maxf(float a, float b) { return a > b ? a : b; }
static inline float dl_clampf(float x, float lo, float hi) { return x < lo ? lo : x > hi ? hi : x; }
static inline float dl_lerpf(float a, float b, float t) { return a + (b - a) * t; }
static inline float dl_floorf(float x)
{
    if (x >= 8388608.0f || x <= -8388608.0f) return x;              /* already whole */
    float t = (float)(int32_t)x;
    return t > x ? t - 1.0f : t;
}
static inline float dl_fracf(float x) { return x - dl_floorf(x); }
static inline float dl_roundf(float x) { return dl_floorf(x + 0.5f); }

static inline float dl_sqrtf(float x)
{
#if defined(__ARM_FP) && defined(__arm__)
    float r;
    __asm__("vsqrt.f32 %0, %1" : "=t"(r) : "t"(x));
    return r;
#else
    return __builtin_sqrtf(x);
#endif
}

/* flush a tiny value to 0: a feedback path that decays into denormals costs nothing on the M7 (it flushes them
   itself in its default mode), but keeps a mod's state clean when it reads it back */
static inline float dl_undenormf(float x) { return dl_absf(x) < 1e-20f ? 0.0f : x; }

/* ---- exp, log, pow --------------------------------------------------------------------------------------------- */
union dl_fbits { float f; uint32_t u; int32_t i; };

/* 2^x: the exponent from the integer part, a degree-7 polynomial for the fraction. Saturates below -126 (0) and
   above 127 (3.4e38). */
static inline float dl_exp2f(float x)
{
    if (x < -126.0f) return 0.0f;
    if (x > 127.0f) x = 127.0f;
    float fl = dl_floorf(x), f = x - fl;
    float p = 1.0f + f * (0.693147180f + f * (0.240226507f + f * (0.0555041087f + f * (0.00961812911f
                    + f * (0.00133335581f + f * (0.000154035304f + f * 0.0000152527338f))))));
    union dl_fbits r = { p };
    r.i += (int32_t)fl << 23;
    return r.f;
}

/* log2(x) for x > 0 (0 or less gives -127): the exponent from the bits, a polynomial for the mantissa (1..2,
   folded about sqrt 2 for accuracy). */
static inline float dl_log2f(float x)
{
    if (!(x > 0.0f)) return -127.0f;
    union dl_fbits v = { x };
    int32_t e = (int32_t)(v.u >> 23 & 0xFF) - 127;
    v.u = (v.u & 0x007FFFFFu) | 0x3F800000u;                         /* m in [1, 2) */
    float m = v.f;
    if (m > 1.41421356f) { m *= 0.5f; e++; }                         /* m in [0.707, 1.414) */
    float t = (m - 1.0f) / (m + 1.0f), t2 = t * t;                  /* log(m) = 2 atanh(t) */
    float ln = 2.0f * t * (1.0f + t2 * (0.333333333f + t2 * (0.2f + t2 * (0.142857143f + t2 * 0.111111111f))));
    return (float)e + ln * 1.44269504f;
}

static inline float dl_expf(float x) { return dl_exp2f(x * 1.44269504f); }
static inline float dl_logf(float x) { return dl_log2f(x) * 0.693147181f; }
static inline float dl_log10f(float x) { return dl_log2f(x) * 0.301029996f; }
static inline float dl_powf(float a, float b) { return dl_exp2f(b * dl_log2f(a)); }    /* a > 0 */

/* decibels and gain: 0 dB is 1.0, -6.02 dB is 0.5 */
static inline float dl_db_to_gain(float db) { return dl_exp2f(db * 0.166096405f); }
static inline float dl_gain_to_db(float g) { return 6.02059991f * dl_log2f(g); }
/* a MIDI note (69 = A4 = 440 Hz) and a frequency */
static inline float dl_note_hz(float note) { return 440.0f * dl_exp2f((note - 69.0f) * (1.0f / 12.0f)); }
static inline float dl_semitones(float st) { return dl_exp2f(st * (1.0f / 12.0f)); }   /* a pitch ratio */

/* ---- trigonometry ---------------------------------------------------------------------------------------------- */
/* sin(x) for x in [-pi/2, pi/2]: Taylor to x^11 */
static inline float dl_sin_core_(float x)
{
    float x2 = x * x;
    return x * (1.0f + x2 * (-0.166666667f + x2 * (0.00833333333f + x2 * (-0.000198412698f
                + x2 * (2.75573192e-6f + x2 * -2.50521084e-8f)))));
}
/* sin of a phase in turns (1.0 = a full cycle): the cheap one for oscillators and LFOs */
static inline float dl_sin2pi(float turns)
{
    float t = turns - dl_floorf(turns + 0.5f);                       /* [-0.5, 0.5) */
    if (t > 0.25f) t = 0.5f - t;
    else if (t < -0.25f) t = -0.5f - t;
    return dl_sin_core_(t * DL_TWO_PI);
}
static inline float dl_sinf(float x) { return dl_sin2pi(x * (1.0f / DL_TWO_PI)); }
static inline float dl_cosf(float x) { return dl_sin2pi(x * (1.0f / DL_TWO_PI) + 0.25f); }
static inline float dl_cos2pi(float turns) { return dl_sin2pi(turns + 0.25f); }
/* tan for a filter's prewarp, x in [0, pi/2) */
static inline float dl_tanf(float x) { return dl_sinf(x) / dl_cosf(x); }

/* ---- saturation ------------------------------------------------------------------------------------------------ */
static inline float dl_tanhf(float x)
{
    if (x > 9.0f) return 1.0f;
    if (x < -9.0f) return -1.0f;
    if (dl_absf(x) < 0.0005f) return x;                              /* e^2x - 1 loses digits near 0 */
    float e = dl_exp2f(2.88539008f * x);                             /* e^2x */
    return (e - 1.0f) / (e + 1.0f);
}
/* a tanh-like soft clip, rational (Pade 3/2), exactly +-1 from +-3: cheap, smooth, for drive and limiting */
static inline float dl_tanh_fast(float x)
{
    if (x > 3.0f) return 1.0f;
    if (x < -3.0f) return -1.0f;
    float x2 = x * x;
    return x * (27.0f + x2) / (27.0f + 9.0f * x2);
}
/* the cubic soft clip: linear-ish to +-0.5, reaches +-2/3 at +-1 and stays there */
static inline float dl_softclip(float x)
{
    if (x > 1.0f) return 0.666666667f;
    if (x < -1.0f) return -0.666666667f;
    return x - x * x * x * 0.333333333f;
}
static inline float dl_hardclip(float x, float limit) { return dl_clampf(x, -limit, limit); }
/* bits of resolution (1..24): the bit-crusher's quantiser */
static inline float dl_quantize(float x, float bits)
{
    float q = dl_exp2f(bits - 1.0f);
    return dl_floorf(x * q + 0.5f) / q;
}

/* ---- noise ----------------------------------------------------------------------------------------------------- */
struct dl_rand { uint32_t s; };                                    /* seed it nonzero */
static inline uint32_t dl_rand_u32(struct dl_rand *r)
{
    uint32_t x = r->s ? r->s : 0x9E3779B9u;
    x ^= x << 13; x ^= x >> 17; x ^= x << 5;
    return r->s = x;
}
static inline float dl_rand_unit(struct dl_rand *r) { return (float)(dl_rand_u32(r) >> 8) * (1.0f / 16777216.0f); }   /* [0, 1) */
static inline float dl_rand_noise(struct dl_rand *r) { return dl_rand_unit(r) * 2.0f - 1.0f; }                      /* [-1, 1) */

/* ---- smoothing and envelopes ----------------------------------------------------------------------------------- */
/* the coefficient of a one-pole smoother that gets 63% of the way in `ms` at the audio rate (per sample), or at the
   block rate when `per` is the block's frames */
static inline float dl_coef_ms(float ms, float per)
{
    if (ms <= 0.0f) return 1.0f;
    return 1.0f - dl_expf(-per * 1000.0f / (ms * DL_AUDIO_RATE_F));
}

/* an envelope follower: peak detection with separate attack and release (ms) */
struct dl_follower { float env, att, rel; };
static inline void dl_follower_init(struct dl_follower *f, float attack_ms, float release_ms)
{
    f->env = 0.0f;
    f->att = dl_coef_ms(attack_ms, 1.0f);
    f->rel = dl_coef_ms(release_ms, 1.0f);
}
static inline float dl_follower_run(struct dl_follower *f, float x)
{
    float a = dl_absf(x);
    f->env += (a - f->env) * (a > f->env ? f->att : f->rel);
    return f->env;
}

/* a linear AR envelope in samples (a gate: dl_ar_gate(e, 1) opens it, 0 lets it fall) */
struct dl_ar { float v, up, down; uint8_t gate; };
static inline void dl_ar_init(struct dl_ar *e, float attack_ms, float release_ms)
{
    e->v = 0.0f; e->gate = 0;
    e->up = attack_ms > 0.0f ? 1000.0f / (attack_ms * DL_AUDIO_RATE_F) : 1.0f;
    e->down = release_ms > 0.0f ? 1000.0f / (release_ms * DL_AUDIO_RATE_F) : 1.0f;
}
static inline void dl_ar_gate(struct dl_ar *e, int on) { e->gate = (uint8_t)(on != 0); }
static inline float dl_ar_run(struct dl_ar *e)
{
    if (e->gate) { e->v += e->up; if (e->v > 1.0f) e->v = 1.0f; }
    else { e->v -= e->down; if (e->v < 0.0f) e->v = 0.0f; }
    return e->v;
}

/* ---- filters --------------------------------------------------------------------------------------------------- */
/* one pole: a gentle low-pass (6 dB an octave), and its high-pass complement */
struct dl_onepole { float a, z; };
static inline void dl_onepole_set(struct dl_onepole *f, float hz)
{
    f->a = 1.0f - dl_expf(-DL_TWO_PI * dl_clampf(hz, 1.0f, 20000.0f) / DL_AUDIO_RATE_F);
}
static inline float dl_onepole_lp(struct dl_onepole *f, float x) { return f->z += (x - f->z) * f->a; }
static inline float dl_onepole_hp(struct dl_onepole *f, float x) { return x - dl_onepole_lp(f, x); }

/* a DC blocker (high-pass at about 5 Hz at 44.1 kHz) */
struct dl_dcblock { float x1, y1; };
static inline float dl_dcblock_run(struct dl_dcblock *d, float x)
{
    float y = x - d->x1 + 0.99929f * d->y1;
    d->x1 = x;
    d->y1 = dl_undenormf(y);
    return y;
}

/* the biquad (transposed direct form II), with the Audio EQ Cookbook's designs. Setting the coefficients costs a
   sin, a cos and a divide: do it once a block, not once a sample. */
struct dl_biquad { float b0, b1, b2, a1, a2, z1, z2; };
enum { DL_BQ_LOWPASS, DL_BQ_HIGHPASS, DL_BQ_BANDPASS, DL_BQ_NOTCH, DL_BQ_PEAK, DL_BQ_LOWSHELF, DL_BQ_HIGHSHELF,
       DL_BQ_ALLPASS };
static inline void dl_biquad_set(struct dl_biquad *f, int type, float hz, float q, float gain_db)
{
    float w = DL_TWO_PI * dl_clampf(hz, 5.0f, 0.49f * DL_AUDIO_RATE_F) / DL_AUDIO_RATE_F;
    float sn = dl_sinf(w), cs = dl_cosf(w);
    float alpha = sn / (2.0f * dl_maxf(q, 0.05f));
    float A = dl_exp2f(gain_db * 0.0830482024f);                      /* 10^(dB / 40) */
    float b0, b1, b2, a0, a1, a2;
    switch (type) {
    default:
    case DL_BQ_LOWPASS:  b1 = 1.0f - cs; b0 = b2 = b1 * 0.5f; a0 = 1.0f + alpha; a1 = -2.0f * cs; a2 = 1.0f - alpha; break;
    case DL_BQ_HIGHPASS: b1 = -(1.0f + cs); b0 = b2 = -b1 * 0.5f; a0 = 1.0f + alpha; a1 = -2.0f * cs; a2 = 1.0f - alpha; break;
    case DL_BQ_BANDPASS: b0 = alpha; b1 = 0.0f; b2 = -alpha; a0 = 1.0f + alpha; a1 = -2.0f * cs; a2 = 1.0f - alpha; break;
    case DL_BQ_NOTCH:    b0 = b2 = 1.0f; b1 = -2.0f * cs; a0 = 1.0f + alpha; a1 = -2.0f * cs; a2 = 1.0f - alpha; break;
    case DL_BQ_ALLPASS:  b0 = a2 = 1.0f - alpha; b1 = a1 = -2.0f * cs; b2 = a0 = 1.0f + alpha; break;
    case DL_BQ_PEAK:
        b0 = 1.0f + alpha * A; b1 = -2.0f * cs; b2 = 1.0f - alpha * A;
        a0 = 1.0f + alpha / A; a1 = -2.0f * cs; a2 = 1.0f - alpha / A;
        break;
    case DL_BQ_LOWSHELF: {
        float s = 2.0f * dl_sqrtf(A) * alpha;
        b0 = A * ((A + 1.0f) - (A - 1.0f) * cs + s); b1 = 2.0f * A * ((A - 1.0f) - (A + 1.0f) * cs);
        b2 = A * ((A + 1.0f) - (A - 1.0f) * cs - s);
        a0 = (A + 1.0f) + (A - 1.0f) * cs + s; a1 = -2.0f * ((A - 1.0f) + (A + 1.0f) * cs);
        a2 = (A + 1.0f) + (A - 1.0f) * cs - s;
        break;
    }
    case DL_BQ_HIGHSHELF: {
        float s = 2.0f * dl_sqrtf(A) * alpha;
        b0 = A * ((A + 1.0f) + (A - 1.0f) * cs + s); b1 = -2.0f * A * ((A - 1.0f) + (A + 1.0f) * cs);
        b2 = A * ((A + 1.0f) + (A - 1.0f) * cs - s);
        a0 = (A + 1.0f) - (A - 1.0f) * cs + s; a1 = 2.0f * ((A - 1.0f) - (A + 1.0f) * cs);
        a2 = (A + 1.0f) - (A - 1.0f) * cs - s;
        break;
    }
    }
    float k = 1.0f / a0;
    f->b0 = b0 * k; f->b1 = b1 * k; f->b2 = b2 * k; f->a1 = a1 * k; f->a2 = a2 * k;
}
static inline void dl_biquad_reset(struct dl_biquad *f) { f->z1 = f->z2 = 0.0f; }
static inline float dl_biquad_run(struct dl_biquad *f, float x)
{
    float y = f->b0 * x + f->z1;
    f->z1 = f->b1 * x - f->a1 * y + f->z2;
    f->z2 = f->b2 * x - f->a2 * y;
    return y;
}
static inline void dl_biquad_block(struct dl_biquad *f, float *buf, int n)
{
    float b0 = f->b0, b1 = f->b1, b2 = f->b2, a1 = f->a1, a2 = f->a2, z1 = f->z1, z2 = f->z2;
    for (int i = 0; i < n; i++) {
        float x = buf[i], y = b0 * x + z1;
        z1 = b1 * x - a1 * y + z2;
        z2 = b2 * x - a2 * y;
        buf[i] = y;
    }
    f->z1 = dl_undenormf(z1); f->z2 = dl_undenormf(z2);
}

/* the state-variable filter (Simper's trapezoidal SVF): low, band and high pass from one run, and stable while
   the cutoff moves every sample. q 0.5 .. 25 (0.707 is flat). */
struct dl_svf { float a1, a2, a3, k, ic1, ic2; };
struct dl_svf_out { float lp, bp, hp; };
static inline void dl_svf_set(struct dl_svf *f, float hz, float q)
{
    float g = dl_tanf(DL_PI * dl_clampf(hz, 5.0f, 0.48f * DL_AUDIO_RATE_F) / DL_AUDIO_RATE_F);
    f->k = 1.0f / dl_maxf(q, 0.05f);
    f->a1 = 1.0f / (1.0f + g * (g + f->k));
    f->a2 = g * f->a1;
    f->a3 = g * f->a2;
}
static inline void dl_svf_reset(struct dl_svf *f) { f->ic1 = f->ic2 = 0.0f; }
static inline struct dl_svf_out dl_svf_run(struct dl_svf *f, float x)
{
    float v3 = x - f->ic2;
    float v1 = f->a1 * f->ic1 + f->a2 * v3;
    float v2 = f->ic2 + f->a2 * f->ic1 + f->a3 * v3;
    f->ic1 = dl_undenormf(2.0f * v1 - f->ic1);
    f->ic2 = dl_undenormf(2.0f * v2 - f->ic2);
    struct dl_svf_out o = { v2, v1, x - f->k * v1 - v2 };
    return o;
}
static inline float dl_svf_lp(struct dl_svf *f, float x) { return dl_svf_run(f, x).lp; }
static inline float dl_svf_hp(struct dl_svf *f, float x) { return dl_svf_run(f, x).hp; }
static inline float dl_svf_bp(struct dl_svf *f, float x) { return dl_svf_run(f, x).bp; }

/* ---- oscillators ----------------------------------------------------------------------------------------------- */
/* a phase in turns (0..1) and its step a sample */
struct dl_phasor { float ph, inc; };
static inline void dl_phasor_set(struct dl_phasor *p, float hz) { p->inc = hz / DL_AUDIO_RATE_F; }
static inline float dl_phasor_run(struct dl_phasor *p)
{
    float ph = p->ph;
    float n = ph + p->inc;
    p->ph = n >= 1.0f ? n - 1.0f : n < 0.0f ? n + 1.0f : n;
    return ph;
}
/* the polyBLEP correction for a step at phase 0 (t the phase, dt its step) */
static inline float dl_polyblep(float t, float dt)
{
    if (t < dt) { t /= dt; return t + t - t * t - 1.0f; }
    if (t > 1.0f - dt) { t = (t - 1.0f) / dt; return t * t + t + t + 1.0f; }
    return 0.0f;
}
static inline float dl_osc_sine(struct dl_phasor *p) { return dl_sin2pi(dl_phasor_run(p)); }
static inline float dl_osc_saw(struct dl_phasor *p)                 /* band-limited (polyBLEP), -1..1 */
{
    float t = dl_phasor_run(p);
    return 2.0f * t - 1.0f - dl_polyblep(t, p->inc);
}
static inline float dl_osc_square(struct dl_phasor *p)              /* band-limited (polyBLEP), -1..1 */
{
    float t = dl_phasor_run(p);
    float s = t < 0.5f ? 1.0f : -1.0f;
    float t2 = t + 0.5f;
    if (t2 >= 1.0f) t2 -= 1.0f;
    return s + dl_polyblep(t, p->inc) - dl_polyblep(t2, p->inc);
}
static inline float dl_osc_tri(struct dl_phasor *p)                 /* naive: fine for LFOs */
{
    float t = dl_phasor_run(p);
    return t < 0.5f ? 4.0f * t - 1.0f : 3.0f - 4.0f * t;
}

/* ---- fixed point ----------------------------------------------------------------------------------------------- */
/* Q15 (int16_t, -1..1-2^-15) and Q31 (int32_t). Storing audio history as Q15 halves its RAM: CHAOS CONTROL keeps
   223 ms of stereo in 40 KB that way. The M7's saturating and DSP instructions do the arithmetic in one cycle. */
typedef int16_t dl_q15;
typedef int32_t dl_q31;

static inline int32_t dl_ssat16(int32_t x)
{
#if defined(__ARM_FEATURE_SAT)
    return __ssat(x, 16);
#else
    return x > 32767 ? 32767 : x < -32768 ? -32768 : x;
#endif
}
static inline dl_q15 dl_q15_from_f(float x)                         /* rounded, saturated */
{
    float v = x * 32768.0f;
    v += v < 0.0f ? -0.5f : 0.5f;
    if (v > 32767.0f) v = 32767.0f;
    if (v < -32768.0f) v = -32768.0f;
    return (dl_q15)(int32_t)v;
}
static inline float dl_q15_to_f(dl_q15 x) { return (float)x * (1.0f / 32768.0f); }
static inline dl_q15 dl_q15_mul(dl_q15 a, dl_q15 b)                 /* (a * b) >> 15, saturated (-1 * -1) */
{
    return (dl_q15)dl_ssat16(((int32_t)a * (int32_t)b) >> 15);
}
static inline dl_q15 dl_q15_add(dl_q15 a, dl_q15 b) { return (dl_q15)dl_ssat16((int32_t)a + (int32_t)b); }
static inline dl_q31 dl_q31_from_f(float x)
{
    if (x >= 1.0f) return 0x7FFFFFFF;
    if (x <= -1.0f) return (dl_q31)0x80000000u;
    return (dl_q31)(x * 2147483648.0f);
}
static inline float dl_q31_to_f(dl_q31 x) { return (float)x * (1.0f / 2147483648.0f); }
static inline dl_q31 dl_q31_mul(dl_q31 a, dl_q31 b)                 /* (a * b) >> 31, saturated (-1 * -1) */
{
    int64_t p = ((int64_t)a * (int64_t)b) >> 31;                    /* smull and a shift */
    return p > 0x7FFFFFFF ? 0x7FFFFFFF : (dl_q31)p;
}
static inline dl_q31 dl_q31_add(dl_q31 a, dl_q31 b)                 /* saturated (qadd) */
{
#if defined(__ARM_FEATURE_DSP)
    return __qadd(a, b);
#else
    int64_t s = (int64_t)a + b;
    return s > 0x7FFFFFFF ? 0x7FFFFFFF : s < -(int64_t)0x80000000 ? (dl_q31)0x80000000u : (dl_q31)s;
#endif
}

/* ---- delay lines ----------------------------------------------------------------------------------------------- */
/* A ring of samples whose length is a power of two (so wrapping is a mask). The buffer is the mod's: from core's
   ram_claim at boot (dl_audio_claim in dl/audio.h), or a static array if it is small. Float (4 bytes a sample) or
   Q15 (2 bytes, -90 dB noise floor: fine for echoes and modulation, not for long feedback at full scale). */
struct dl_delay { float *buf; uint32_t mask, w; };
struct dl_delay16 { int16_t *buf; uint32_t mask, w; };

/* the largest power of two at most n (0 for 0) */
static inline uint32_t dl_pow2_floor(uint32_t n)
{
    uint32_t p = 1;
    if (!n) return 0;
    while (p <= n / 2) p <<= 1;
    return p;
}
/* size: samples in buf; the line uses the largest power of two that fits. Returns the length (0: no buffer). */
static inline uint32_t dl_delay_init(struct dl_delay *d, float *buf, uint32_t size)
{
    uint32_t n = buf ? dl_pow2_floor(size) : 0;
    d->buf = n ? buf : 0; d->mask = n ? n - 1 : 0; d->w = 0;
    for (uint32_t i = 0; i < n; i++) buf[i] = 0.0f;
    return n;
}
static inline void dl_delay_write(struct dl_delay *d, float x) { d->buf[d->w++ & d->mask] = x; }
/* the sample written `n` samples ago (1: the last one) */
static inline float dl_delay_tap(const struct dl_delay *d, uint32_t n) { return d->buf[(d->w - n) & d->mask]; }
/* a fractional delay, linear interpolation; samples >= 1 */
static inline float dl_delay_read(const struct dl_delay *d, float samples)
{
    uint32_t i = (uint32_t)samples;
    float f = samples - (float)i;
    float a = d->buf[(d->w - i) & d->mask], b = d->buf[(d->w - i - 1) & d->mask];
    return a + (b - a) * f;
}

static inline uint32_t dl_delay16_init(struct dl_delay16 *d, int16_t *buf, uint32_t size)
{
    uint32_t n = buf ? dl_pow2_floor(size) : 0;
    d->buf = n ? buf : 0; d->mask = n ? n - 1 : 0; d->w = 0;
    for (uint32_t i = 0; i < n; i++) buf[i] = 0;
    return n;
}
static inline void dl_delay16_write(struct dl_delay16 *d, float x) { d->buf[d->w++ & d->mask] = dl_q15_from_f(x); }
static inline float dl_delay16_tap(const struct dl_delay16 *d, uint32_t n)
{
    return dl_q15_to_f(d->buf[(d->w - n) & d->mask]);
}
static inline float dl_delay16_read(const struct dl_delay16 *d, float samples)
{
    uint32_t i = (uint32_t)samples;
    float f = samples - (float)i;
    float a = (float)d->buf[(d->w - i) & d->mask], b = (float)d->buf[(d->w - i - 1) & d->mask];
    return (a + (b - a) * f) * (1.0f / 32768.0f);
}

#endif
