"""
The audio SDK (dl/audio.h, dl/dsp.h) and the harness's audio graph (Sim.render, Sim.process, dirtyloader.audio).
The WAV and signal tests need nothing; the rest build mods from source, so they need Unicorn and arm-none-eabi-gcc.
"""
import contextlib
import io
import math
import os
import random
import struct
import tempfile
import unittest

from dirtyloader import audio, cc, sim

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLES = os.path.join(ROOT, "examples")
CAN_RUN = sim.available() and cc.available()


def build(source, target="m8-headless", name="probe.c"):
    """Build C source (a string) into an .m8x for a target: (blob, info)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        return cc.build_target([path], target)


def example(name, target="m8-headless"):
    blob, _info = cc.build_target(cc._sources([os.path.join(EXAMPLES, name)]), target)
    s = sim.Sim(target)
    s.add(blob, name + ".m8x")
    s.boot()
    return s


class Wav(unittest.TestCase):
    def test_round_trip(self):
        sig = audio.signal("sine:1000:-6", 0.05)
        with tempfile.TemporaryDirectory() as tmp:
            for bits, tol in ((32, 1e-7), (24, 1e-6), (16, 1e-4)):
                p = os.path.join(tmp, f"{bits}.wav")
                audio.write_wav(p, sig, [-v for v in sig], bits=bits)
                l, r = audio.read_wav(p)
                self.assertEqual(len(l), len(sig))
                self.assertLess(max(abs(a - b) for a, b in zip(l, sig)), tol, bits)
                self.assertLess(max(abs(a + b) for a, b in zip(r, sig)), tol, bits)

    def test_mono_reads_as_both_sides_and_other_rates_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "mono.wav")
            audio.write_wav(p, [0.5, -0.5], bits=16)
            l, r = audio.read_wav(p)
            self.assertEqual(l, r)
            import wave
            q = os.path.join(tmp, "48k.wav")
            with wave.open(q, "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(48000), w.writeframes(b"\0\0" * 4)
            with self.assertRaises(audio.AudioError):
                audio.read_wav(q)

    def test_signals_and_measures(self):
        s = audio.signal("sine:440:-12", 0.5)
        self.assertEqual(len(s), 22050)
        self.assertAlmostEqual(audio.to_db(audio.peak(s)), -12.0, delta=0.05)
        self.assertAlmostEqual(audio.tone_db(s, 440), -12.0, delta=0.3)
        self.assertLess(audio.tone_db(s, 3000), -60.0)
        self.assertEqual(audio.signal("impulse", 0.01)[0], 1.0)
        self.assertEqual(audio.first_above(audio.signal("silence", 0.01), 0.1), -1)
        self.assertEqual(audio.signal("noise", 0.01), audio.signal("noise", 0.01))   # seeded: tests repeat
        with self.assertRaises(audio.AudioError):
            audio.signal("wobble:3")


GRAPH = r"""
#include "dl/mod.h"
#include "m8-headless/fw.h"
#include "dl/audio.h"
uint16_t log_[64];
volatile int log_n;
int seen_track, seen_frames, seen_delay_right;
void *seen_clock;
static void note(uint16_t e) { if (log_n < 64) log_[log_n++] = e; }
static void block_in(void) { note(EV_RENDER_IN); }
static void control(void *clock) { seen_clock = clock; note(EV_RENDER_PARAMS); }
static void track(float *l, float *r, int t) { seen_track = t; note(EV_TRACK_AUDIO); for (int i = 0; i < DL_AUDIO_FRAMES; i++) { l[i] *= 0.5f; r[i] *= 0.5f; } }
static int send_fx(int stage, float *l, float *r) {
    note((uint16_t)(EV_FX_AUDIO + 0x100 * stage));
    if (stage == FW_FX_DELAY) seen_delay_right = r != 0;
    return 0;
}
static int master(float *l, float *r, int frames) { seen_frames = frames; note(EV_AUDIO_OUT); for (int i = 0; i < frames; i++) { l[i] += 0.25f; r[i] -= 0.25f; } return DL_AUDIO_PASS; }
static void block_out(void) { note(EV_RENDER_OUT); }
DL_MOD("graph", "0.1", "GRAPH",
       DL_ON_BLOCK_START(50, block_in), DL_ON_CONTROL(50, control), DL_ON_TRACK(50, track),
       DL_ON_SEND_FX(50, send_fx), DL_ON_MASTER(50, master), DL_ON_BLOCK_END(50, block_out));
"""

ACCURACY = r"""
#include "dl/mod.h"
#include "m8-headless/fw.h"
#include "dl/audio.h"
float t_sin(float x) { return dl_sinf(x); }
float t_sin2pi(float x) { return dl_sin2pi(x); }
float t_cos(float x) { return dl_cosf(x); }
float t_tan(float x) { return dl_tanf(x); }
float t_exp2(float x) { return dl_exp2f(x); }
float t_log2(float x) { return dl_log2f(x); }
float t_tanh(float x) { return dl_tanhf(x); }
float t_tanh_fast(float x) { return dl_tanh_fast(x); }
float t_sqrt(float x) { return dl_sqrtf(x); }
float t_floor(float x) { return dl_floorf(x); }
float t_db(float x) { return dl_db_to_gain(x); }
float t_note(float x) { return dl_note_hz(x); }
float t_q15(float x) { return dl_q15_to_f(dl_q15_from_f(x)); }
float t_q15_mul(float a, float b) { return dl_q15_to_f(dl_q15_mul(dl_q15_from_f(a), dl_q15_from_f(b))); }
float t_q31_mul(float a, float b) { return dl_q31_to_f(dl_q31_mul(dl_q31_from_f(a), dl_q31_from_f(b))); }
float t_biquad(float hz) {                     /* a lowpass's gain at 4 x its cutoff, from a sine through it */
    struct dl_biquad f = {0};
    struct dl_phasor p = {0};
    dl_biquad_set(&f, DL_BQ_LOWPASS, 1000.0f, 0.7071f, 0.0f);
    dl_phasor_set(&p, hz);
    float peak = 0.0f;
    for (int i = 0; i < 4410; i++) {
        float y = dl_biquad_run(&f, dl_osc_sine(&p));
        if (i > 2205) peak = dl_maxf(peak, dl_absf(y));
    }
    return peak;
}
typedef float fn1(float);
void *const keep[] = { t_sin, t_sin2pi, t_cos, t_tan, t_exp2, t_log2, t_tanh, t_tanh_fast, t_sqrt, t_floor, t_db,
                       t_note, t_q15, t_q15_mul, t_q31_mul, t_biquad };
static volatile int n;
static volatile float sink;
static void on_boot(void) { for (int i = 0; i < n; i++) sink = ((fn1 *)keep[i])(0.0f); }
DL_MOD("acc", "0.1", "ACC", DL_ON(EV_BOOT, 50, on_boot));
"""


@unittest.skipUnless(CAN_RUN, "needs Unicorn and arm-none-eabi-gcc")
class Graph(unittest.TestCase):
    def setUp(self):
        blob, self.info = build(GRAPH)
        self.s = sim.Sim("m8-headless")
        self.s.add(blob, "graph.m8x")
        self.s.boot()

    def u32(self, name):
        return self.s.u32(self.s.symbol("graph", self.info["symbols"][name]))

    def log(self):
        n = self.u32("log_n")
        base = self.s.symbol("graph", self.info["symbols"]["log_"])
        return [int.from_bytes(self.s.read(base + 2 * i, 2), "little") for i in range(n)]

    def test_one_block_runs_in_the_firmwares_order(self):
        s = self.s
        s.set_send(2, reverb=1.0, delay=1.0)
        one = [1.0] * s.frames
        res = s.render(tracks={2: (one, one)})
        E = sim.Event
        self.assertEqual(self.log(), [E.RENDER_IN, E.RENDER_PARAMS, E.TRACK_AUDIO, E.FX_AUDIO + 0x100,
                                      E.FX_AUDIO + 0x200, E.AUDIO_OUT, E.RENDER_OUT])
        self.assertEqual(self.u32("seen_track"), 2)
        self.assertEqual(self.u32("seen_frames"), 64)
        self.assertEqual(self.u32("seen_delay_right"), 0)             # the delay's input is mono
        self.assertEqual(self.u32("seen_clock"), s.t["clock"])
        self.assertEqual(res["tracks"][2][0][:2], [0.5, 0.5])          # the track's handler halved it
        self.assertEqual(res["fx_in"]["reverb"][0][0], 0.5)            # its send carried the halved block
        self.assertEqual(res["master"][0][0], 0.75)                     # dry 0.5 + the master's 0.25 (the stock
        self.assertEqual(res["master"][1][0], 0.25)                     # reverb isn't emulated: silence)
        self.assertEqual(s.stock_fx, {"delay": 1, "reverb": 1})

    def test_a_silent_send_has_no_block(self):
        self.s.render(tracks={0: ([0.1] * 64, [0.1] * 64)})
        self.assertNotIn(sim.Event.FX_AUDIO, [e & 0xFF for e in self.log()])

    def test_process_runs_a_long_signal_and_trims_the_last_block(self):
        sig = audio.signal("sine:100", 0.01)                           # 441 frames: 7 blocks, the last part-full
        l, r = self.s.process(sig, at="track1", tail=0.001)
        self.assertEqual(len(l), 441 + 44)
        self.assertAlmostEqual(l[10], sig[10] * 0.5 + 0.25, places=6)
        self.assertAlmostEqual(r[10], sig[10] * 0.5 - 0.25, places=6)
        self.assertEqual(self.s.blocks, 8)
        with self.assertRaises(sim.SimError):
            self.s.process(sig, at="track9")

    def test_tempo_reaches_fw_bpm(self):
        self.s.tempo(97.5)
        self.assertEqual(struct.unpack("<f", self.s.read(self.s.t["bpm"], 4))[0], 97.5)

    def test_cost_is_counted_per_event(self):
        self.s.measure()
        self.s.process(audio.signal("noise", 0.02), at="track1")
        c = self.s.cost()
        self.assertIn("ev_audio_out", c)
        self.assertGreater(c["ev_track_audio"]["mean"], 64)            # a loop over 64 frames, both sides
        self.assertLess(c["ev_audio_out"]["share"], 0.05)


@unittest.skipUnless(CAN_RUN, "needs Unicorn and arm-none-eabi-gcc")
class Dsp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        blob, info = build(ACCURACY)
        cls.s = sim.Sim("m8-headless")
        cls.s.add(blob, "acc.m8x")
        cls.s.boot()
        cls.syms = info["symbols"]

    def f(self, name, *args):
        return self.s.call_float(self.s.symbol("acc", self.syms[name] & ~1), *(float(a) for a in args))

    def worst(self, name, ref, xs, rel=False):
        w = 0.0
        for x in xs:
            r = ref(x)
            e = abs(self.f(name, x) - r)
            w = max(w, e / abs(r) if rel and r else e)
        return w

    def test_accuracy_is_what_dsp_h_says(self):
        R = random.Random(1)
        u = lambda lo, hi, n=300: [R.uniform(lo, hi) for _ in range(n)]
        self.assertLess(self.worst("t_sin2pi", lambda t: math.sin(2 * math.pi * t), u(-4, 4)), 1e-6)
        self.assertLess(self.worst("t_sin", math.sin, u(-4 * math.pi, 4 * math.pi)), 2e-6)
        self.assertLess(self.worst("t_cos", math.cos, u(-4 * math.pi, 4 * math.pi)), 2e-6)
        self.assertLess(self.worst("t_sin", math.sin, u(-1000, 1000, 100)), 1e-4)
        self.assertLess(self.worst("t_tan", math.tan, u(0, 1.5), rel=True), 5e-6)
        self.assertLess(self.worst("t_exp2", lambda x: 2.0 ** x, u(-20, 20), rel=True), 2e-6)
        self.assertLess(self.worst("t_log2", math.log2, [math.exp(x) for x in u(-20, 20)]), 2e-6)
        self.assertLess(self.worst("t_db", lambda d: 10 ** (d / 20), u(-90, 24), rel=True), 2e-6)
        self.assertLess(self.worst("t_note", lambda n: 440 * 2 ** ((n - 69) / 12), u(0, 127), rel=True), 2e-6)
        self.assertLess(self.worst("t_tanh", math.tanh, u(-10, 10)), 1e-6)
        self.assertLess(self.worst("t_tanh_fast", math.tanh, u(-10, 10)), 0.025)
        self.assertLess(self.worst("t_sqrt", math.sqrt, u(0, 100), rel=True), 1e-7)
        self.assertEqual(self.worst("t_floor", math.floor, u(-100, 100) + [-1.0, 0.0, 2.0, -2.5]), 0.0)

    def test_fixed_point_saturates(self):
        self.assertEqual(self.f("t_q15", 1.0), 32767 / 32768)
        self.assertEqual(self.f("t_q15", -1.0), -1.0)
        self.assertEqual(self.f("t_q15", 0.5), 0.5)
        self.assertEqual(self.f("t_q15_mul", -1.0, -1.0), 32767 / 32768)
        self.assertEqual(self.f("t_q31_mul", 0.5, 0.5), 0.25)
        self.assertAlmostEqual(self.f("t_q31_mul", -1.0, -1.0), 1.0, places=6)

    def test_biquad_lowpass_rolls_off_12_db_an_octave(self):
        self.assertAlmostEqual(self.f("t_biquad", 100.0), 1.0, delta=0.02)
        self.assertAlmostEqual(audio.to_db(self.f("t_biquad", 4000.0)), -24.0, delta=1.5)


@unittest.skipUnless(cc.available(), "needs arm-none-eabi-gcc")
class CompileChecks(unittest.TestCase):
    def test_a_handler_with_the_wrong_prototype_is_a_compile_error(self):
        src = GRAPH.replace("static int master(float *l, float *r, int frames)", "static void master(float *l, float *r, int frames)") \
                   .replace("return DL_AUDIO_PASS; }", "}")
        with self.assertRaises(cc.CCError) as e:
            build(src)
        self.assertIn("pointer type mismatch", str(e.exception))

    def test_a_double_is_a_compile_error(self):
        src = GRAPH.replace("l[i] *= 0.5f;", "l[i] *= 0.5;")
        with self.assertRaises(cc.CCError) as e:
            build(src)
        self.assertIn("double-promotion", str(e.exception))

    def test_the_headers_build_on_every_target(self):
        src = r"""
#include "dl/mod.h"
#include "m8-headless/fw.h"
#include "dl/audio.h"
static struct dl_svf f;
static struct dl_param p;
static void on_boot(void) { dl_param_init(&p, 1000.0f, 20.0f); }
static int master(float *l, float *r, int frames) {
    dl_svf_set(&f, dl_param_block(&p), 0.7f);
    for (int i = 0; i < frames; i++) { l[i] = dl_svf_lp(&f, l[i]); r[i] = dl_tanh_fast(r[i]); }
    return DL_AUDIO_PASS;
}
static void track(float *l, float *r, int t) { (void)t; dl_block_gain(l, DL_AUDIO_FRAMES, 0.5f); (void)r; }
DL_MOD("all", "0.1", "ALL", DL_ON(EV_BOOT, 50, on_boot), DL_ON_MASTER(50, master), DL_ON_TRACK(50, track));
"""
        for target in cc.TARGETS:
            with self.subTest(target=target):
                build(src, target)


@unittest.skipUnless(CAN_RUN, "needs Unicorn and arm-none-eabi-gcc")
class Examples(unittest.TestCase):
    def test_master_filter_lowpass(self):
        for target in ("m8-headless", "m8-model02"):
            with self.subTest(target=target):
                s = example("master-filter", target)
                s.set_setting("FILTER", 1)
                s.set_setting("CUTOFF", 20)                              # about 800 Hz
                low, _ = s.process(audio.signal("sine:100", 0.3))
                high, _ = s.process(audio.signal("sine:8000", 0.3))
                self.assertAlmostEqual(audio.tone_db(low[4410:], 100), -12.0, delta=0.5)
                self.assertLess(audio.tone_db(high[4410:], 8000), -45.0)
                self.assertEqual(s.frames, 64 if target == "m8-headless" else 32)

    def test_master_filter_off_passes_untouched(self):
        s = example("master-filter")
        sig = audio.signal("noise", 0.05)
        l, _ = s.process(sig)
        self.assertEqual(l, [struct.unpack("<f", struct.pack("<f", v))[0] for v in sig])   # float32, untouched

    def test_track_drive_limits_and_adds_harmonics(self):
        s = example("track-drive")
        s.set_setting("DRIVE", 16)
        s.set_setting("DRIVE TRACK", 2)
        clean, _ = s.process(audio.signal("sine:110:-6", 0.3), at="track1")
        driven, _ = s.process(audio.signal("sine:110:-6", 0.3), at="track2")
        self.assertLess(audio.tone_db(clean, 330), -80.0)                 # track 1 isn't driven
        self.assertGreater(audio.tone_db(driven, 330), -30.0)             # a third harmonic
        self.assertLessEqual(audio.peak(driven), 1.0)

    def test_reverb_echo_is_tempo_synced(self):
        s = example("reverb-echo")
        s.tempo(120)
        s.set_setting("ECHO TIME", 2)                                    # an eighth: 0.25 s at 120
        s.set_setting("ECHO FEEDBACK", 8)
        l, r = s.process(audio.signal("impulse:-6", 0.01), at="reverb", tail=0.8)
        first = audio.first_above(l, 0.05)
        self.assertEqual(first, 11025)
        self.assertEqual(l, r)
        second = audio.first_above(l, 0.02, first + 100)
        self.assertEqual(second, 22050)
        self.assertLess(abs(l[second]), abs(l[first]))                   # each repeat quieter
        self.assertEqual(s.stock_fx, {})                                 # the reverb was taken every block

    def test_cli_writes_the_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out.wav")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = sim.main([os.path.join(EXAMPLES, "track-drive"), "-q", "--set", "DRIVE=12", "--audio",
                               "sine:220", "--seconds", "0.2", "--at", "track1", "--out", out, "--bits", "16",
                               "--cost"])
            self.assertEqual(rc, 0, buf.getvalue())
            self.assertIn("cost ev_track_audio", buf.getvalue())
            l, _ = audio.read_wav(out)
            self.assertEqual(len(l), 8820)


if __name__ == "__main__":
    unittest.main()
