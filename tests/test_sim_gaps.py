"""
What the PC harness (dirtyloader.sim) runs beyond PR 2: double precision (run in Python, dirtyloader.sim_f64), the
touch screen (Sim.touch, Sim.lift, --touch) and the Model:01 6.6.4A target. The hand-made mods need Unicorn (and
Capstone for the doubles); the C ones need arm-none-eabi-gcc too.
"""
import contextlib
import io
import math
import os
import random
import struct
import tempfile
import unittest

from dirtyloader import cc, sim, sim_f64
from dirtyloader.core.abi import Event
from tests.test_sim import RET_0, m8x

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL01_FW = 0x01060604
CAN_RUN = sim.available() and sim_f64.available()
CAN_BUILD = CAN_RUN and cc.available()

VMOV_D0_1 = bytes.fromhex("b7ee000b70470000")      # vmov.f64 d0, #1.0; bx lr
IT_VMOV = bytes.fromhex("002818bfb0ee410b7047")   # cmp r0, #0; it ne; vmovne.f64 d0, d1; bx lr
DOUBLE_LOOP = bytes.fromhex("30ee010bfce7")        # vadd.f64 d0, d0, d1; b .-4
TOUCH_DOWN = bytes.fromhex("806d7047")             # ldr r0, [r0, #0x58]; bx lr  (taken while a finger is down)


def build(source, target="m8-headless", name="probe.c"):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        return cc.build_target([path], target)


def handler(s, m):
    return m.code_at + (m.info["subscribe"][0]["handler"] & ~1)


def d_reg(s, n):
    lo = s.uc.reg_read(getattr(sim._arm, f"UC_ARM_REG_S{2 * n}")) & 0xFFFFFFFF
    hi = s.uc.reg_read(getattr(sim._arm, f"UC_ARM_REG_S{2 * n + 1}")) & 0xFFFFFFFF
    return struct.unpack("<d", struct.pack("<II", lo, hi))[0]


def set_d(s, n, x):
    lo, hi = struct.unpack("<II", struct.pack("<d", x))
    s.uc.reg_write(getattr(sim._arm, f"UC_ARM_REG_S{2 * n}"), lo)
    s.uc.reg_write(getattr(sim._arm, f"UC_ARM_REG_S{2 * n + 1}"), hi)


@unittest.skipUnless(CAN_RUN, "needs Unicorn and Capstone")
class DoublesByHand(unittest.TestCase):
    def setUp(self):
        self.s = sim.Sim("m8-headless", budget=20000)

    def test_a_double_runs(self):
        m = self.s.add(m8x([(Event.TICK, 0, 0)], VMOV_D0_1))
        self.s.tick()
        self.assertEqual(d_reg(self.s, 0), 1.0)
        self.assertEqual(self.s.doubles, 1)
        self.assertEqual(self.s.call_double(handler(self.s, m)), 1.0)

    def test_in_an_it_block_only_when_the_condition_holds(self):
        m = self.s.add(m8x([(Event.TICK, 0, 0)], IT_VMOV))
        fn = handler(self.s, m)
        set_d(self.s, 0, 5.0)
        set_d(self.s, 1, 7.0)
        self.s.call(fn, 0)                              # eq: skipped, and the IT block ends there
        self.assertEqual(d_reg(self.s, 0), 5.0)
        self.s.call(fn, 1)
        self.assertEqual(d_reg(self.s, 0), 7.0)

    def test_a_loop_of_doubles_still_hits_the_budget(self):
        self.s.add(m8x([(Event.TICK, 0, 0)], DOUBLE_LOOP))
        with self.assertRaisesRegex(sim.SimFault, "didn't return within 20000"):
            self.s.tick()
        self.assertLess(self.s.doubles, 20000)


class Arithmetic(unittest.TestCase):
    """sim_f64's IEEE 754 helpers, without an emulator."""

    def test_rounding_and_specials(self):
        f = sim_f64
        R = random.Random(7)
        for _ in range(500):
            a, b, c = (R.uniform(-1e6, 1e6) for _ in range(3))
            self.assertEqual(f._add(a, b), a + b)
            self.assertEqual(f._mul(a, b), a * b)
            self.assertEqual(f._div(a, b), a / b)
            self.assertEqual(f._sqrt(abs(a)), math.sqrt(abs(a)))
            if hasattr(math, "fma"):
                self.assertEqual(f._fma(a, b, c), math.fma(a, b, c))
        self.assertTrue(math.isnan(f._div(0.0, 0.0)))
        self.assertEqual(f._div(1.0, -0.0), -math.inf)
        self.assertEqual(f._fma(0.1, 10.0, -1.0), 5.551115123125783e-17)   # fused: no rounding of 0.1 * 10
        self.assertEqual(f._cmp_flags(1.0, 2.0), 0b1000)
        self.assertEqual(f._cmp_flags(2.0, 2.0), 0b0110)
        self.assertEqual(f._cmp_flags(math.nan, 2.0), 0b0011)
        self.assertEqual(f._to_int(-2.7, True, "z"), (-2) & 0xFFFFFFFF)
        self.assertEqual(f._to_int(1e20, True, "z"), 0x7FFFFFFF)
        self.assertEqual(f._to_int(-1.0, False, "z"), 0)
        self.assertEqual(f._round_int(2.5, "n"), 2.0)
        self.assertEqual(f._round_int(2.5, "a"), 3.0)
        self.assertEqual(f._vfp_expand_imm(0x70), 1.0)
        self.assertEqual(f._vfp_expand_imm(0x00), 2.0)
        self.assertEqual(f._vfp_expand_imm(0xE0), -0.5)
        self.assertEqual(f._f32_bits(1e300), 0x7F800000)


DOUBLES_C = r"""
#include "dl/mod.h"
#include "m8-headless/fw.h"
double t_add(double a, double b) { return a + b; }
double t_sub(double a, double b) { return a - b; }
double t_mul(double a, double b) { return a * b; }
double t_div(double a, double b) { return a / b; }
double t_mla(double a, double b, double c) { return c + a * b; }
double t_neg_abs(double a) { return -(a < 0 ? -a : a); }
double t_sqrt(double a) { double r; __asm__("vsqrt.f64 %P0, %P1" : "=w"(r) : "w"(a)); return r; }
double t_poly(double x) { double y = 0; for (int i = 10; i >= 0; i--) y = y * x + 1.0 / (i + 1); return y; }
int    t_to_int(double a) { return (int)a; }
unsigned t_to_uint(double a) { return (unsigned)a; }
double t_from_int(int a) { return a * 0.5; }
double t_from_uint(unsigned a) { return (double)a; }
float  t_narrow(double a) { return (float)a; }
double t_widen(float a) { return (double)a * 3.0; }
int    t_less(double a, double b) { return a < b; }
double t_max(double a, double b) { return a > b ? a : b; }
double t_mem(const double *p, int n) { double s = 0; for (int i = 0; i < n; i++) s += p[i]; return s; }
static double hist[4];
double t_store(double a) { hist[0] = a; hist[1] = hist[0] * 2; return hist[1] + hist[0]; }
long long t_bits(double a) { union { double d; long long i; } u = { a }; return u.i; }
void *const keep[] = { t_add, t_sub, t_mul, t_div, t_mla, t_neg_abs, t_sqrt, t_poly, t_to_int, t_to_uint, t_from_int,
                       t_from_uint, t_narrow, t_widen, t_less, t_max, t_mem, t_store, t_bits };
static volatile int n;                              /* 0: the table is only referenced, so the link keeps it */
static void on_tick(void) { for (int i = 0; i < n; i++) ((void (*)(void))keep[i])(); }
DL_MOD("dbl", "0.1.0", "Doubles", DL_ON(EV_TICK, 50, on_tick));
"""


@unittest.skipUnless(CAN_BUILD, "needs Unicorn, Capstone and arm-none-eabi-gcc")
class DoublesInC(unittest.TestCase):
    """C that uses double, built as the SDK builds it (-mfpu=fpv5-d16), against Python's doubles."""

    @classmethod
    def setUpClass(cls):
        blob, info = build(DOUBLES_C)
        cls.s = sim.Sim("m8-headless")
        cls.s.add(blob, "dbl.m8x")
        cls.s.boot()
        cls.syms = info["symbols"]

    def fn(self, name):
        return self.s.symbol("dbl", self.syms[name] & ~1)

    def dis(self, name, n=48):
        """The function's instructions (for a failure's message)."""
        a = self.fn(name)
        cs = sim_f64.Cs(sim_f64.CS_ARCH_ARM, sim_f64.CS_MODE_THUMB | sim_f64.CS_MODE_MCLASS)
        return "\n" + "\n".join(f"{i.address:08X} {i.mnemonic} {i.op_str}"
                                 for i in cs.disasm(bytes(self.s.read(a, n)), a))

    def d(self, name, *args):
        return self.s.call_double(self.fn(name), *args)

    def test_arithmetic_matches_python(self):
        R = random.Random(3)
        for _ in range(200):
            a, b, c = R.uniform(-1e3, 1e3), R.uniform(-1e3, 1e3), R.uniform(-1e3, 1e3)
            self.assertEqual(self.d("t_add", a, b), a + b)
            self.assertEqual(self.d("t_sub", a, b), a - b)
            self.assertEqual(self.d("t_mul", a, b), a * b)
            self.assertEqual(self.d("t_div", a, b), a / b)
            self.assertEqual(self.d("t_neg_abs", a), -abs(a), self.dis("t_neg_abs"))
            self.assertEqual(self.d("t_sqrt", abs(a)), math.sqrt(abs(a)))
            self.assertAlmostEqual(self.d("t_mla", a, b, c), c + a * b, delta=1e-9 * (abs(a * b) + abs(c)))
            self.assertEqual(self.d("t_max", a, b), max(a, b))
        y = 0.0
        for i in range(10, -1, -1):
            y = y * 0.7 + 1.0 / (i + 1)
        self.assertEqual(self.d("t_poly", 0.7), y)
        self.assertGreater(self.s.doubles, 1000)

    def r0(self):
        return self.s.uc.reg_read(sim._arm.UC_ARM_REG_R0) & 0xFFFFFFFF

    def test_conversions_and_compares(self):
        f, s = self.fn, self.s
        s.call_double(f("t_to_int"), -7.9)
        self.assertEqual(self.r0(), (-7) & 0xFFFFFFFF)
        s.call_double(f("t_to_uint"), 3e9)
        self.assertEqual(self.r0(), 3000000000)
        self.assertEqual(s.call_double(f("t_from_int"), -5), -2.5)
        self.assertEqual(s.call_double(f("t_from_uint"), 0xFFFFFFFF), 4294967295.0)
        s.call_double(f("t_narrow"), 0.1)
        self.assertEqual(sim._from_f32(s.uc.reg_read(sim._arm.UC_ARM_REG_S0)),
                         struct.unpack("<f", struct.pack("<f", 0.1))[0])
        s.call(f("t_widen"), 0.5)
        self.assertEqual(d_reg(s, 0), 1.5)
        for a, b, want in ((1.0, 2.0, 1), (2.0, 1.0, 0), (math.nan, 1.0, 0)):
            s.call_double(f("t_less"), a, b)
            self.assertEqual(self.r0(), want)

    def test_memory(self):
        p = self.s.alloc(8 * 5)
        xs = [0.1, 0.2, 0.3, -4.5, 1e100]
        self.s.write(p, struct.pack("<5d", *xs))
        self.assertEqual(self.s.call_double(self.fn("t_mem"), p, 5), ((((0.0 + 0.1) + 0.2) + 0.3) + -4.5) + 1e100)
        self.assertEqual(self.d("t_store", 1.25), 3.75)
        self.s.call_double(self.fn("t_bits"), 1.0)
        lo = self.s.uc.reg_read(sim._arm.UC_ARM_REG_R0) & 0xFFFFFFFF
        hi = self.s.uc.reg_read(sim._arm.UC_ARM_REG_R1) & 0xFFFFFFFF
        self.assertEqual(lo | (hi << 32), 0x3FF0000000000000)


@unittest.skipUnless(sim.available(), "needs Unicorn")
class Touch(unittest.TestCase):
    def test_a_touch_reaches_ev_touch_with_the_object(self):
        for target in ("m8-model02", "m8-model02-664", "m8-model01"):
            with self.subTest(target=target):
                fw = sim.TARGETS[target]["fw"]
                s = sim.Sim(target)
                s.add(m8x([(Event.TOUCH, 0, 0)], TOUCH_DOWN, fw=fw))
                self.assertTrue(s.has_touch)
                s.millis = 500
                self.assertTrue(s.touch(0.25, 0.75))          # taken: the handler returns the start time
                o = s.fw["fw_touch"]
                self.assertEqual(struct.unpack("<ff", s.read(o + 0x40, 8)), (0.25, 0.75))
                self.assertEqual(s.u32(o + 0x58), 500)
                s.millis = 520
                s.touch(0.5, 0.5)                             # a drag: the start stays, the movement grows
                self.assertEqual(s.u32(o + 0x58), 500)
                self.assertEqual(struct.unpack("<ff", s.read(o + 0x30, 8)), (0.25, -0.25))
                self.assertEqual(s.touching, (0.5, 0.5))
                self.assertFalse(s.lift())
                self.assertEqual(s.read(o + 0x30, 0x2C), bytes(0x2C))
                self.assertIsNone(s.touching)
                n = s.calls[Event.TOUCH]
                s.frame()                                      # the poll runs every frame
                self.assertEqual(s.calls[Event.TOUCH], n + 1)

    def test_touches_spec_and_the_headless(self):
        s = sim.Sim("m8-model02")
        s.add(m8x([(Event.TOUCH, 0, 0)], RET_0, fw=sim.TARGETS["m8-model02"]["fw"]))
        s.touches("0.1:0.2,0.3:0.4,up")
        self.assertIsNone(s.touching)
        self.assertEqual(s.calls[Event.TOUCH], 6)              # 3 touches, 3 frames
        with self.assertRaisesRegex(sim.SimError, "X:Y"):
            s.touches("left")
        with self.assertRaisesRegex(sim.SimError, "0..1"):
            s.touch(1.5, 0)
        h = sim.Sim("m8-headless")
        self.assertFalse(h.has_touch)
        with self.assertRaisesRegex(sim.SimError, "no touch screen"):
            h.touch(0.5, 0.5)

    def test_chaos_control_takes_the_touch_screen_in_chaos_mode(self):
        path = os.path.join(ROOT, "site", "shop", "mods", "m8-model02", "chaos-control.m8x")
        s = sim.Sim.load([path])
        s.boot()
        s.frame()
        self.assertFalse(s.touch(0.5, 0.5))                   # not in CHAOS mode: the firmware's
        s.lift()


@unittest.skipUnless(sim.available(), "needs Unicorn")
class Model01(unittest.TestCase):
    def test_a_model01_mod_loads_on_its_own_target(self):
        blob = m8x([(Event.TICK, 0, 0)], RET_0, fw=MODEL01_FW)
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "m.m8x")
            with open(p, "wb") as f:
                f.write(blob)
            s = sim.Sim.load([p])
        self.assertEqual(s.target, "m8-model01")
        self.assertEqual(s.mods[0].base, sim.TARGETS["m8-model01"]["area"][0])
        self.assertEqual(s.width, 320)
        s.boot()
        s.run(50)
        self.assertEqual(s.calls[Event.TICK], 3)

    def test_hooks_its_core_doesnt_provide_are_refused(self):
        s = sim.Sim("m8-model01")
        with self.assertRaisesRegex(sim.SimError, "doesn't provide ev_draw"):
            s.add(m8x([(Event.DRAW, 0, 0)], RET_0, fw=MODEL01_FW))
        with self.assertRaisesRegex(sim.SimError, "E7"):
            s.add(m8x([(Event.TICK, 0, 0)], RET_0))
        self.assertEqual(s.mods, [])
        s.add(m8x([(Event.TICK, 0, 0)], RET_0, fw=MODEL01_FW))

    def test_the_audio_stages_it_has(self):
        s = sim.Sim("m8-model01")
        self.assertEqual(s.frames, 32)
        s.add(m8x([(Event.AUDIO_OUT, 0, 0), (Event.TRACK_AUDIO, 0, 0)], RET_0, fw=MODEL01_FW))
        out = s.render(tracks={0: ([0.5] * 32, [0.5] * 32)})
        self.assertEqual(out["master"][0][:2], [0.5, 0.5])


@unittest.skipUnless(CAN_BUILD, "needs Unicorn and arm-none-eabi-gcc")
class Model01Built(unittest.TestCase):
    def test_hello_counts_ticks(self):
        blob, info = cc.build_target(cc._sources([os.path.join(ROOT, "examples", "hello")]), "m8-model01")
        s = sim.Sim("m8-model01")
        s.add(blob, "hello.m8x")
        s.boot()
        s.run(160)
        self.assertEqual(s.u32(s.symbol("hello", info["symbols"]["ticks"])), 10)

    def test_the_command_line_with_touch(self):
        src = r"""
#include "dl/mod.h"
#include "m8-headless/fw.h"
static volatile uint32_t downs;
static int on_touch(void *t) { if (*(const uint32_t *)((const uint8_t *)t + FW_TOUCH_DOWN)) downs++; return 0; }
DL_MOD("tap", "0.1.0", "Tap", DL_ON(EV_TOUCH, 50, on_touch));
"""
        blob, _info = build(src, "m8-model01")
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "tap.m8x")
            with open(p, "wb") as f:
                f.write(blob)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = sim.main([p, "--touch", "0.5:0.5,0.6:0.5,up", "-q"])
        self.assertEqual(code, 0)
        self.assertIn("ev_touch x", out.getvalue())


if __name__ == "__main__":
    unittest.main()
