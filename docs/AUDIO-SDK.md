[dirtyloader](../README.md) › [docs](README.md) › AUDIO-SDK

# Writing audio mods

Two headers and the PC harness make a mod that touches the M8's sound quicker to write and to check:

- **`dl/audio.h`**: the audio stages core already hooks, as typed hook macros, plus block helpers, smoothed
  parameters, the tempo and buffers from spare RAM.
- **`dl/dsp.h`** (included by `audio.h`): float maths without libm, filters, oscillators, envelopes, saturation,
  delay lines, Q15/Q31 fixed point. Header-only and float-only.
- **The harness's audio graph**: `python -m dirtyloader.sim` runs a mod's audio handlers on a WAV file or a test
  signal and writes what comes out, with a rough cost per block. No M8, no Dirtywave file.

Three examples use all of it: [`examples/master-filter`](../examples/master-filter/) (a filter on the mix),
[`examples/track-drive`](../examples/track-drive/) (saturation on a track) and
[`examples/reverb-echo`](../examples/reverb-echo/) (the reverb send replaced by a tempo-synced echo). They aren't in
the shop: they have only run in the harness so far.

```bash
python -m dirtyloader.sim examples/master-filter -q --set FILTER=1 --set CUTOFF=10 \
    --audio sweep:20:20000 --seconds 3 --out filtered.wav --cost
```

prints the level in and out and what the handler costs, and writes `filtered.wav` to listen to.

## 1. Where a mod can reach the sound

Audio runs in blocks on the audio thread (IRQ 70), at 44.1 kHz, as float samples (Teensy Audio's float graph). A
block is **64 frames on the headless firmware (1.45 ms)** and **32 on the Model:02 and Model:01 (0.73 ms)**;
`DL_AUDIO_FRAMES` is the selected firmware's. One block runs in this order:

| | hook (`dl/audio.h`) | event | what the handler gets |
|---|---|---|---|
| 1 | `DL_ON_BLOCK_START` | `ev_render_in` | nothing: the block starts |
| 2 | `DL_ON_CONTROL` | `ev_render_params` | the firmware's clock object, before the sequencer and the tracks: the place for block-rate control |
| 3 | `DL_ON_TRACK` | `ev_track_audio` | each track's stereo block, right after its instrument rendered it, before its mixer strip and sends |
| 4 | `DL_ON_SEND_FX` | `ev_fx_audio` | each send effect's input: MFX (stereo), delay (mono: `right` is 0), reverb (stereo, with the MFX and delay returns in it) |
| 5 | `DL_ON_MASTER` | `ev_audio_out` | the master block, after the mixer and the effects, at the input of the soft clip that feeds USB and the jack |
| 6 | `DL_ON_BLOCK_END` | `ev_render_out` | nothing: the block is done |

A handler works **in place**: it changes the floats it is handed, and the next handler and then the firmware get
them. Return values:

- The master and send-effect handlers return `DL_AUDIO_PASS` (0) to let the stock code go on, or `DL_AUDIO_TAKE`
  (1) to take the block. Taking the **MFX or reverb** means the stock effect doesn't run and the block, as the
  handler left it, is the effect's output: your own effect in its place. The **delay can't be replaced** (its
  block is a copy); taking it only stops later mods. Taking the **master** is the exclusive mode of
  [CORE-EVENTS.md](CORE-EVENTS.md): write the whole block and take it, and later mods don't run. A silent output
  still gets zeroed blocks, so a master handler runs every block.
- The track, control and block handlers return nothing.

The hook macros check the handler's prototype: `DL_ON_MASTER(DL_ORDER_EFFECT, fn)` with a `void fn(...)` is a
compile error, not a crash on the M8. `DL_ORDER_SOURCE` (30), `DL_ORDER_EFFECT` (50) and `DL_ORDER_METER` (90) say
where in the chain a handler sits when several mods hook the same stage (lower runs first).

Things to know about the stages:

- **A silent track or send has no block**: its handler isn't called. Don't count on one call per block.
- **A track can come twice in one block** while an instrument change crossfades (the old voice and the new). Keep a
  track handler stateless, as `track-drive` does, or keep its state per buffer.
- **Model:01** has only the track and master stages (`ev_track_audio`, `ev_audio_out`).

What isn't hookable yet (each needs a change in core and a site in the firmware):

- a new instrument or voice (a sound engine of its own); the stock engines' internals
- a track after its mixer strip (post-fader), and the master after the soft clip
- the audio inputs and USB audio in
- the delay's output (only its input, read-only)

## 2. Budget and threads

The CPU runs at about 756 MHz. A block is about 1.1 million cycles on the headless and 550,000 on the Model:02,
and the firmware uses most of them. **Keep a mod's audio work to about 100 µs a block** (under 10%): above 75 to
80% audio load the screen and keys starve ([PERF-MON.md](PERF-MON.md) measures it on the unit). `--cost` in the
harness gives a first idea (section 5).

A setting, a page or a key runs on the **UI thread**, which the audio thread interrupts at any instruction. Hand a
value across with a `volatile` variable or a `dl_param` (section 3), never a structure the audio thread could read
half-written. Nothing on the audio thread may block, allocate, touch the SD card or draw.

## 3. `dl/audio.h`

```c
#include "dl/mod.h"
#include "m8-headless/fw.h"        /* the selected firmware's header, first */
#include "dl/audio.h"

/* a fragment: `level` is a setting, and on_boot calls dl_param_init(&gain, 1.0f, 20.0f) */
static struct dl_param gain;       /* a smoothed value: the UI sets it, the audio thread glides to it */

static void changed(void) { dl_param_set(&gain, dl_db_to_gain((float)level - 24.0f)); }   /* UI thread */

static int on_master(float *left, float *right, int frames)
{
    float g0, g1;
    dl_param_span(&gain, &g0, &g1);                    /* this block's start and end */
    dl_block_ramp(left, frames, g0, g1);
    dl_block_ramp(right, frames, g0, g1);
    return DL_AUDIO_PASS;
}

DL_MOD("gain", "0.1.0", "Gain", DL_ON(EV_BOOT, 50, on_boot), DL_ON_MASTER(DL_ORDER_EFFECT, on_master));
```

| | |
|---|---|
| `DL_AUDIO_RATE`, `DL_AUDIO_RATE_F`, `DL_AUDIO_FRAMES`, `DL_AUDIO_MAX_FRAMES`, `DL_AUDIO_BLOCK_HZ` | the sample rate, this firmware's block, the largest block (64, for static buffers) |
| `DL_ON_MASTER`, `DL_ON_TRACK`, `DL_ON_SEND_FX`, `DL_ON_CONTROL`, `DL_ON_BLOCK_START`, `DL_ON_BLOCK_END` | the hooks of section 1, prototype-checked |
| `dl_block_zero`, `_copy`, `_gain`, `_add`, `_ramp`, `_mix`, `_peak`, `_sumsq`, `_each` | one block at a time |
| `dl_param_init(p, v, ms)`, `dl_param_set`, `dl_param_jump`, `dl_param_block`, `dl_param_span` | a value that glides to its target over about `ms`, stepped once a block |
| `dl_norm_u8`, `dl_map_lin`, `dl_map_exp` | a setting's byte as 0..1, then a range (exponential for frequencies and times) |
| `dl_audio_bpm()`, `dl_beats_to_samples(beats)` | the song's tempo (`fw_bpm`, 120 if it reads wrong), for tempo-synced effects |
| `dl_audio_claim(core, bytes)`, `dl_audio_claim_pow2(want, bytes_each)` | a buffer from core's `ram_claim` (core 0.6, at boot), and the largest power of two that fits |

`ram_claim` lends about 40 KB of RAM the firmware doesn't use, first come first served across mods (CHAOS CONTROL
takes most of it). It returns 0 when there isn't enough: run without the effect then, as `reverb-echo` does. A
16-bit delay line (`dl_delay16`) gets twice the time of a float one in the same RAM.

## 4. `dl/dsp.h`

Everything is `static inline` float: a mod links only what it calls, and nothing allocates. **Including it makes a
double a compile error** (`-Wdouble-promotion`): `x * 0.5` is caught, `x * 0.5f` is right. The M7's FPU is single
precision for speed, and the harness can't run doubles at all. Define `DL_ALLOW_DOUBLE` before the include to turn
the check off.

| | |
|---|---|
| maths | `dl_absf`, `minf`, `maxf`, `clampf`, `lerpf`, `floorf`, `fracf`, `roundf`, `sqrtf` (the FPU's), `undenormf` |
| exp and log | `dl_exp2f`, `log2f`, `expf`, `logf`, `log10f`, `powf`, `dl_db_to_gain`, `gain_to_db`, `dl_note_hz`, `dl_semitones` |
| trig | `dl_sin2pi`, `cos2pi` (in turns: keep a phase in 0..1), `dl_sinf`, `cosf`, `tanf` |
| shaping | `dl_tanhf`, `dl_tanh_fast` (a cheap soft clip), `dl_softclip` (cubic), `dl_hardclip`, `dl_quantize` (bit crush) |
| noise | `struct dl_rand`: `dl_rand_u32`, `_unit`, `_noise` (xorshift, seeded) |
| envelopes | `dl_coef_ms`, `struct dl_follower` (peak follower), `struct dl_ar` (attack/release on a gate) |
| filters | `struct dl_onepole` (lp/hp), `struct dl_dcblock`, `struct dl_biquad` (lowpass, highpass, bandpass, notch, peak, shelves, allpass; RBJ), `struct dl_svf` (state variable: lp, bp, hp at once, safe to modulate) |
| oscillators | `struct dl_phasor`, `dl_osc_sine`, `dl_osc_saw` and `dl_osc_square` (band-limited, polyBLEP), `dl_osc_tri` |
| fixed point | `dl_q15`, `dl_q31`: `_from_f`, `_to_f`, `_mul`, `_add` (saturated), `dl_ssat16` |
| delay lines | `struct dl_delay` (float) and `struct dl_delay16` (Q15): `_init` on a power-of-two buffer, `_write`, `_tap`, `_read` (fractional) |

The accuracy of the maths is in the header's first comment and checked by `tests/test_audio_sdk.py` in the harness
(the sines to 1e-6, exp and log to 2e-6, `dl_tanh_fast` to 0.025). A biquad or SVF's coefficients cost a `tan`:
set them when the cutoff moves, not every sample.

## 5. Checking it on the computer

`python -m dirtyloader.sim` boots the mods as usual, then with `--audio` runs a sound through the audio graph:

```bash
python -m dirtyloader.sim examples/track-drive -q --set DRIVE=12 --audio sine:110 --at track1 --out driven.wav
python -m dirtyloader.sim examples/reverb-echo -q --tempo 120 --audio impulse --at reverb --tail 2 --out echo.wav
python -m dirtyloader.sim build/mods/m8-model02/my-mod.m8x --audio song.wav --cost       # 32-frame blocks
```

| | |
|---|---|
| `--audio IN` | a 44.1 kHz WAV (16, 24 or 32-bit, float, mono or stereo) or a signal: `sine:HZ[:DB]`, `square:HZ[:DB]`, `sweep:FROM:TO[:DB]`, `noise[:DB]`, `impulse[:DB]`, `silence` (-12 dBFS unless given; the impulse is 0 dB) |
| `--at` | where it goes in: `master` (default), `track1` .. `track8`, `mfx`, `delay`, `reverb` |
| `--seconds`, `--tail` | a signal's length; seconds of silence after it, for echoes and reverbs |
| `--out OUT.wav`, `--bits` | the master output, 32-bit float (default), 24 or 16 |
| `--set LABEL=VALUE`, `--tempo BPM`, `--send 1:reverb=0.5` | a setting, the tempo, a track's level into the harness's mixer |
| `--cost` | the instructions each audio event's handlers ran a block, and a rough share of the block |

From Python (`tests/test_audio_sdk.py` does all of this):

```python
from dirtyloader import audio, sim
s = sim.Sim("m8-headless"); s.add(open("filter.m8x", "rb").read(), "filter.m8x"); s.boot()
s.set_setting("FILTER", 1); s.set_setting("CUTOFF", 10)                   # lowpass at about 180 Hz
left, right = s.process(audio.signal("sine:8000", 0.5))     # at="track1", tail=1.0, ...
assert audio.tone_db(left[4410:], 8000) < -40
blk = [0.1] * s.frames
res = s.render(tracks={0: (blk, blk)}, fx={"reverb": (blk, blk)})   # one block: res["master"], ["tracks"], ["fx_out"], ["taken"]
s.measure(); ...; s.cost()                                   # instructions per block, per event
```

| | |
|---|---|
| `frames` | this firmware's block (64 or 32) |
| `render(master=, tracks=, fx=)` | one block through all six stages in order, as section 1 |
| `process(left, right, at=, tail=, tap=)` | a whole signal, block by block; the master out (or `tap="stage"`: that stage's output) |
| `set_send(track, dry=, mfx=, delay=, reverb=)` | the harness's mixer: dry 1, sends 0 until set |
| `tempo(bpm)` | `ev_tempo`, then `fw_bpm` holds it (what `dl_audio_bpm` reads) |
| `measure()`, `cost()`, `stock_fx`, `blocks` | the cost counter; the stock effects that would have run; blocks run |
| `audio.read_wav`, `write_wav`, `signal`, `peak`, `rms_db`, `tone_db`, `first_above`, `summary` | WAVs, signals and measures (`dirtyloader/audio.py`, no dependency) |

What the harness's graph is, and isn't:

- **The firmware's sound isn't there.** The tracks play what you give them, the mixer just sums them (at dry 1 and
  the sends you set), and a send effect a mod doesn't take outputs silence: the stock MFX, delay and reverb aren't
  emulated, and neither are the master's own processing, the instruments and the sequencer. It checks your code, not the mix.
- **Cost is a rough guide.** It counts the Thumb instructions your handlers ran and assumes about one a cycle from
  ITCM. Real cycles depend on FPU stalls, memory (DTCM is fast, flash and OCRAM are not) and the firmware around
  it, so measure the real load on the unit with [PERF-MON](PERF-MON.md) before you call a heavy mod done.
- **Timing isn't real**: no interrupts, so a UI-thread race the audio thread would cause won't show here.

## 6. Done?

On top of [WRITING-MODS.md](WRITING-MODS.md#13-done):

- it builds for every target it claims (`python -m dirtyloader.cc build <moddir>`), with no doubles
- it does what it should in the harness on both block sizes, headless and Model:02, with a test if it's in the
  shop
- its cost in the harness is well under 10% of a block, and the unit's performance page agrees
- it handles a missing `ram_claim`, a silent track and a second call in a block
- you have listened to it on the M8: the harness doesn't make the firmware's sound
