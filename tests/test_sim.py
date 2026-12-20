"""
The PC harness (dirtyloader.sim): mods run in Unicorn with core's API faked. Needs no Dirtywave file: it runs the
shop's built .m8x files, small mods assembled here, and examples/hello when arm-none-eabi-gcc is installed.
"""
import contextlib
import io
import os
import struct
import tempfile
import unittest
import zlib

from dirtyloader import cc, sim
from dirtyloader.core.abi import Event

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOP = os.path.join(ROOT, "site", "shop", "mods")
HEADLESS_FW = 0x00060604


def shop(target, name):
    return os.path.join(SHOP, target, name + ".m8x")


def m8x(subs, code, fw=HEADLESS_FW, mod_id="synth"):
    """An .m8x by hand: a dl_mod, its subscriptions [(event, order, offset into code)], then Thumb code."""
    head = 28 + 8 * len(subs)
    code_at = (head + 3) & ~3
    strings_at = (code_at + len(code) + 3) & ~3
    strings = mod_id.encode() + b"\0" + b"0.1\0" + mod_id.upper().encode() + b"\0"
    p_id, p_ver = strings_at, strings_at + len(mod_id) + 1
    p_title = p_ver + 4
    img = bytearray(struct.pack("<IHHIIIII", cc.DL_MOD_MAGIC, 1, len(subs), p_id, p_ver, p_title, 28, fw))
    rel = [8, 12, 16, 20]
    for ev, order, off in subs:
        rel.append(len(img) + 4)
        img += struct.pack("<HHI", ev, order, (code_at + off) | 1)
    img = img.ljust(code_at, b"\0") + code
    img = img.ljust(strings_at, b"\0") + strings
    img = img.ljust((len(img) + 3) & ~3, b"\0")
    relb = b"".join(struct.pack("<I", r) for r in rel)
    crc = zlib.crc32(relb, zlib.crc32(bytes(img))) & 0xFFFFFFFF
    return struct.pack("<4sIIIII", b"DLX2", len(img), 16, len(rel), crc, 0) + bytes(img) + relb


RET_1 = bytes.fromhex("01207047")                     # movs r0, #1; bx lr
RET_0 = bytes.fromhex("00207047")                     # movs r0, #0; bx lr
NULL_READ = bytes.fromhex("0020006870470000")         # movs r0, #0; ldr r0, [r0]; bx lr
LOOP = bytes.fromhex("fee70000")                      # b .
DOUBLE = bytes.fromhex("b7ee000b70470000")            # vmov.f64 d0, #1.0; bx lr
ADD_FLOATS = bytes.fromhex("30ee200a70470000")        # vadd.f32 s0, s0, s1; bx lr


def call_fw(addr):                                    # push {lr}; ldr r3, [pc, #4]; blx r3; pop {pc}; .word addr
    return bytes.fromhex("00b5014b9847 00bd".replace(" ", "")) + struct.pack("<I", addr | 1)


@unittest.skipUnless(sim.available(), "the harness needs Unicorn: pip install unicorn")
class ShopMods(unittest.TestCase):
    """The shop's committed builds, as core would load them."""

    def test_core_api_demo_page_keys_midi_and_song_data(self):
        s = sim.Sim.load([shop("m8-headless", "core-api-demo")])
        self.assertEqual(s.target, "m8-headless")
        s.boot()
        self.assertEqual([p["mod"] for p in s.pages], ["core-api-demo"])
        s.open_page("core-api-demo")
        s.frame()
        text = s.text()
        self.assertEqual(text[3].strip(), "CORE API DEMO")       # core's title row
        s.keys("UP,UP")
        self.assertIn("SONG VALUE         000002", "\n".join(s.text()))
        s.song_save("/Songs/a.m8s")
        self.assertIn("/Songs/a.m8s.dldata", s.files)
        s.keys("DOWN,DOWN")
        s.song_load("/Songs/a.m8s")
        s.frame()
        screen = "\n".join(s.text())
        self.assertIn("SONG VALUE         000002", screen)
        self.assertIn("SONG LOADS         000001", screen)
        s.keys("EDIT")                                            # sends a note out
        self.assertTrue(s.midi_out)
        self.assertEqual(s.dests, {4: ["DEMO"]})                  # FW_ENGINE_WAV gets its first added destination
        s.key("OPT")
        self.assertIsNone(s.page)

    def test_core_selftest_counts_events_with_their_arguments(self):
        s = sim.Sim.load([shop("m8-headless", "core-selftest")])
        s.boot()
        s.frame()
        self.assertFalse(s.key("SHIFT+UP"))                       # every handler returns 0: no one takes it
        s.tempo(133.5)
        s.play()
        s.stop()
        s.midi(0x00403C90)
        s.song_save()
        m = s.mods[0]
        c = struct.unpack("<26I", s.read(m.base + m.info["image"], 104))   # selftest_counts: the start of .bss
        boot, tick, draw, key, _view, tempo = c[:6]
        self.assertEqual((boot, tick, draw, key, tempo), (1, 1, 1, 1, 1))
        self.assertEqual(c[9], 1)                                 # song_save
        self.assertEqual(c[11], 0x50)                             # last_key: SHIFT+UP
        self.assertEqual(c[18:22], (1, 1, 1, 0x00403C90))         # play, stop, midi, last_midi
        self.assertEqual(c[24], 1)                                # card_ready
        self.assertEqual(s.midi_in, [0x00403C90])                 # not taken: it reached the firmware

    def test_chaos_control_draws_on_both_screens(self):
        for target, where in (("m8-headless", "ITCM"), ("m8-model02", "flash")):
            with self.subTest(target=target):
                s = sim.Sim.load([shop(target, "chaos-control")])
                m = s.mods[0]
                self.assertEqual("ITCM" if m.code_at == m.base else "flash", where)
                s.boot()
                s.open_page("chaos-control")
                s.keys("UP,UP,RIGHT")
                screen = "\n".join(s.text())
                self.assertIn("CHAOS CONTROL", screen)
                self.assertIn("CUTOFF", screen)
                with tempfile.TemporaryDirectory() as d:
                    png = os.path.join(d, "chaos.png")
                    s.screenshot(png, scale=1)
                    with open(png, "rb") as f:
                        data = f.read()
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(struct.unpack(">II", data[16:24]), s.t["screen"])

    def test_every_shop_mod_boots_and_runs(self):
        for target in ("m8-headless", "m8-model02", "m8-model02-664"):
            folder = os.path.join(SHOP, target)
            for name in sorted(os.listdir(folder)):
                if not name.endswith(".m8x"):
                    continue
                with self.subTest(target=target, mod=name):
                    s = sim.Sim.load([os.path.join(folder, name)], target=target)
                    s.boot()
                    s.run(100)
                    for p in s.pages:
                        s.open_page(p["mod"])
                        s.keys("UP,DOWN,LEFT,RIGHT,OPT")

    def test_settings_are_put_back_and_changed(self):
        s = sim.Sim.load([shop("m8-headless", "chaos-control")])
        s.saved_settings["CHAOS HOLD"] = 1
        s.boot()
        self.assertEqual(s.setting("CHAOS HOLD"), (1, "ON"))
        s.set_setting("CHAOS HOLD", 0)
        self.assertEqual(s.setting("CHAOS HOLD")[1], "OFF")

    def test_core_refuses_what_core_refuses(self):
        with open(shop("m8-headless", "sd-heartbeat"), "rb") as f:
            blob = f.read()
        s = sim.Sim("m8-model02")
        with self.assertRaisesRegex(sim.SimError, "E7"):
            s.add(blob)
        s = sim.Sim("m8-headless")
        s.add(blob)
        with self.assertRaisesRegex(sim.SimError, "E8"):
            s.add(blob)
        with self.assertRaisesRegex(sim.SimError, "E2/E5"):
            s.add(blob[:-1] + bytes([blob[-1] ^ 1]))

    def test_several_mods_share_the_area(self):
        s = sim.Sim.load([shop("m8-headless", n) for n in ("sd-heartbeat", "core-selftest", "core-api-demo")])
        a, b, c = s.mods
        self.assertEqual(a.base, s.t["area"][0])
        self.assertEqual(b.base, (a.end + 7) & ~7)
        self.assertEqual(c.base, (b.end + 7) & ~7)
        s.boot()
        s.run(50)


@unittest.skipUnless(sim.available(), "the harness needs Unicorn: pip install unicorn")
class Faults(unittest.TestCase):
    """What a broken mod gets: a SimFault naming the mod and the offset, not a hung or crashed harness."""

    def run_tick(self, code, budget=None):
        s = sim.Sim("m8-headless", **({"budget": budget} if budget else {}))
        s.add(m8x([(Event.TICK, 0, 0)], code))
        return s

    def test_null_pointer(self):
        s = self.run_tick(NULL_READ)
        with self.assertRaises(sim.SimFault) as e:
            s.tick()
        self.assertIn("null pointer", str(e.exception))
        self.assertIn("synth+0x", str(e.exception))

    def test_a_loop_that_never_returns(self):
        s = self.run_tick(LOOP, budget=10000)
        with self.assertRaisesRegex(sim.SimFault, "didn't return"):
            s.tick()

    def test_double_precision_runs(self):
        if not sim.sim_f64.available():
            self.skipTest("needs Capstone")
        s = self.run_tick(DOUBLE)                         # Unicorn can't; the harness runs it (sim_f64)
        s.tick()
        self.assertEqual(s.doubles, 1)

    def test_a_firmware_routine_the_harness_doesnt_fake(self):
        fw = sim.read_header(os.path.join(cc.SDK_INCLUDE, "m8-headless", "fw.h"))
        s = self.run_tick(call_fw(fw["fw_usb_midi_read_message"]))
        with self.assertRaisesRegex(sim.SimFault, "fw_usb_midi_read_message.*doesn't fake"):
            s.tick()

    def test_floats_go_in_s_registers(self):
        s = sim.Sim("m8-headless")
        m = s.add(m8x([(Event.TICK, 0, 0)], ADD_FLOATS))
        self.assertAlmostEqual(s.call_float(m.code_at + (m.info["subscribe"][0]["handler"] & ~1), 1.5, 2.25), 3.75)

    def test_the_first_handler_that_returns_nonzero_takes_the_event(self):
        s = sim.Sim("m8-headless")
        s.add(m8x([(Event.KEY, 10, 0)], RET_1, mod_id="late"))
        s.add(m8x([(Event.KEY, 0, 0)], RET_0, mod_id="early"))
        self.assertEqual([m for m, _fn in s.handlers(Event.KEY)], ["early", "late"])
        self.assertTrue(s.key("UP"))
        self.assertEqual(s.calls[Event.KEY], 2)
        s2 = sim.Sim("m8-headless")
        s2.add(m8x([(Event.KEY, 0, 0)], RET_1, mod_id="first"))
        s2.add(m8x([(Event.KEY, 5, 0)], RET_0, mod_id="second"))
        s2.key("UP")
        self.assertEqual(s2.calls[Event.KEY], 1)


@unittest.skipUnless(sim.available() and cc.available(), "needs Unicorn and arm-none-eabi-gcc")
class Hello(unittest.TestCase):
    """examples/hello, built from source for each target the harness runs."""

    def test_hello(self):
        for target in sim.TARGETS:
            if target == "m8-model01":                    # tick-only there (tests/test_sim_gaps.py)
                continue
            with self.subTest(target=target):
                blob, _info = cc.build_target(cc._sources([os.path.join(ROOT, "examples", "hello")]), target)
                s = sim.Sim(target)
                s.add(blob, "hello.m8x")
                s.boot()
                s.open_page("hello")
                s.frame()
                self.assertIn("HELLO, M8!", s.text()[5])
                s.keys("UP,UP,UP,DOWN")
                self.assertIn("COUNT          2", "\n".join(s.text()))
                s.set_setting("HELLO WORD", 1)
                s.frame()
                self.assertIn("HI, M8!", s.text()[5])
                s.millis = 61_000
                s.play()
                s.frame()
                screen = "\n".join(s.text())
                self.assertIn("SECONDS UP     61", screen)
                self.assertIn("PLAYS          1", screen)

    def test_the_command_line(self):
        with tempfile.TemporaryDirectory() as d:
            png = os.path.join(d, "hello.png")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = sim.main([os.path.join(ROOT, "examples", "hello"), "--page", "hello", "--keys",
                                "UP", "--png", png])
            self.assertEqual(code, 0)
            self.assertIn("| COUNT          1", out.getvalue())
            self.assertTrue(os.path.getsize(png) > 100)


if __name__ == "__main__":
    unittest.main()
