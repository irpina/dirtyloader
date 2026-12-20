"""
Run built mods (.m8x) on the computer, without an M8: the mod's own Thumb code in Unicorn (an ARM emulator), with
core's API and the firmware routines mods call faked in Python. No Dirtywave file is needed, so it runs in CI.

    from dirtyloader.sim import Sim
    sim = Sim.load(["build/mods/m8-headless/hello.m8x"])   # the target comes from the mod's DL_FW
    sim.boot()                                             # ev_card_ready, ev_boot
    sim.open_page("hello")                                 # as RIGHT on the mod's row of the MODS page
    sim.key("UP")                                          # ev_key, then the page's key()
    sim.frame()                                            # fw_millis on, ev_tick, ev_draw, the page's draw()
    print("\\n".join(sim.text()))                           # the 40 x 24 text grid
    sim.screenshot("hello.png")

    python -m dirtyloader.sim build/mods/m8-headless/hello.m8x --page hello --keys UP,UP --png hello.png
    python -m dirtyloader.sim examples/hello --page hello          (a folder: built first, needs arm-none-eabi-gcc)

What is real: the exact bytes core loads, loaded and relocated as core 0.7 does (ITCM, or flash for a DLX2 mod that
doesn't fit), handlers called in core's order with the AAPCS (hard float), "take it" for int events, and faults:
a read or write of unmapped memory, address 0's page, an instruction the CPU doesn't have, a call of a firmware
routine the harness doesn't fake, or a handler that doesn't return. Each is reported with the mod and offset.

What is faked: core's API (dl/core.h) in full; fw_text and fw_rect drawing into a text grid and a pixel screen;
fw_set_view; fw_millis, which only moves when the harness moves it; the DWT cycle counter. Firmware RAM (the song,
the mixer, the players) is zeroed memory at the fw.h addresses: put what a test needs there with write().
docs/SIM.md has more.

Audio (docs/AUDIO-SDK.md): render() runs one block through the six audio stages in the firmware's order, process()
a whole signal (dirtyloader.audio reads and writes WAVs and makes test signals), measure() and cost() count the
instructions the handlers run. The firmware's own sound isn't emulated: the tracks carry what a test gives them.

    python -m dirtyloader.sim examples/master-filter --set FILTER=1 --audio sweep:20:20000 --out filtered.wav

Unicorn's Cortex-M7 has single-precision floating point only: each double-precision instruction stops it, and the
harness runs that instruction in Python (dirtyloader.sim_f64) and carries on. touch(), lift() and touches() drive the
touch screen (ev_touch) on the Model:02 and Model:01. Model:01 6.6.4A is a target too, with only the hooks its own
core offers.
"""
from __future__ import annotations

import os
import re
import struct
import sys
import zlib
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from dirtyloader import cc, sim_f64
from dirtyloader.core.abi import EVENTS, Event

try:
    import unicorn as _uc
    from unicorn import arm_const as _arm
except ImportError:                                  # pragma: no cover - checked by available()
    _uc = None
    _arm = None


def available() -> bool:
    """Is Unicorn installed (pip install unicorn)?"""
    return _uc is not None


class SimError(RuntimeError):
    """The mod could not be loaded or run (a refusal core would make, or a misuse of the harness)."""


class SimFault(SimError):
    """The mod's code faulted, called something the harness doesn't fake, or didn't return."""

    def __init__(self, message: str, pc: int = 0, where: str = ""):
        super().__init__(message)
        self.pc = pc
        self.where = where


# ---- the targets ------------------------------------------------------------------------------------------------
# core_ram: the bindings' loader.ram; area: core 0.7's mods area in ITCM, AREA_START = core_ram + sizeof(struct
# core_ram) rounded to 8 (measured by compiling core03.c for each firmware), AREA_END = loader.ram_end - 1.5 KB of
# scratch. screen: the display in pixels; text is the firmware's 40 x 24 grid. clock, bpm: FW_CLOCK_OBJ and fw_bpm
# (fw.h gives them as offsets into the audio engine).
TARGETS = {
    "m8-headless": {"fw": 0x00060604, "header": "m8-headless/fw.h", "core_ram": 0x29B40,
                    "area": (0x2ACC0, 0x2F980), "screen": (320, 240), "clock": 0x2000C210, "bpm": 0x2000C240},
    "m8-model02": {"fw": 0x02060602, "header": "m8-model02/fw.h", "core_ram": 0x2B8D0,
                   "area": (0x2CA68, 0x2F980), "screen": (480, 320), "clock": 0x2000D218, "bpm": 0x2000D248},
    "m8-model02-664": {"fw": 0x02060604, "header": "m8-model02-6.6.4A/fw.h", "core_ram": 0x2BFB0,
                       "area": (0x2D148, 0x2F980), "screen": (480, 320), "clock": 0x2000CB38,
                       "bpm": 0x2000CB68},
    # Model:01 6.6.4A runs a separate, smaller core (a port outside this repo) that offers only the hooks in
    # cc.TARGETS["m8-model01"]["events"]. Its loader isn't in this repo, so core_ram and the mods area are assumed:
    # core_ram is DL_CORE_PTR - 0x208 and the area starts 0x1198 after it and ends at 0x2F980, as on the Model:02
    # 6.6.4A. Its fw.h gives no tempo or clock, and no fw_rect (the screen is text only).
    "m8-model01": {"fw": 0x01060604, "header": "m8-model01-6.6.4A/fw.h", "core_ram": 0x2B2A0,
                   "area": (0x2C438, 0x2F980), "screen": (320, 240),
                   "events": tuple(cc.TARGETS["m8-model01"]["events"])},
}
TARGET_OF_FW = {t["fw"]: name for name, t in TARGETS.items()}

KEYS = {"EDIT": 0x01, "OPT": 0x02, "RIGHT": 0x04, "PLAY": 0x08, "SHIFT": 0x10, "DOWN": 0x20, "UP": 0x40,
        "LEFT": 0x80}

DL_CORE_MAGIC = 0x34434C44
DL_CORE_VERSION = 0x600
CORE_API = ["restart", "page_add", "page_open", "page_close", "song_data", "file_read", "file_write",
            "midi_receive", "midi_send", "last_crash", "song", "inst_load", "inst_save", "mod_dest_add",
            "setting_add", "menu_open", "mod_dest_of", "ram_claim"]
CORE_DATA = {"last_crash", "song"}                   # members that are data pointers, not functions
MAX_PAGES, MAX_SONG_DATA, MAX_SETTINGS, MAX_MODS, SLOTS = 8, 8, 24, 16, 64
STOCK_DESTS = [15, 15, 15, 14, 15, 14, 15]           # FW_ENGINE_* order: FM HYPER MACRO SAMPLER WAV EXTERNAL MIDI_OUT

# ---- the memory map ---------------------------------------------------------------------------------------------
NULL_GUARD = 0x1000                                  # 0..0xFFF unmapped: address 0 faults on the unit too
ITCM = (NULL_GUARD, 0x30000)
DTCM = (0x20000000, 0x20080000)
OCRAM = (0x20200000, 0x20280000)
FLASH = (0x60000000, 0x61000000)
PERIPH = [(0x40000000, 0x40400000), (0x42000000, 0x42010000), (0xE0000000, 0xE0100000)]
STACK_TOP = 0x20050000                               # the firmware's stack (fw.h: it grows down from here)
SCRATCH = (0x20200000, 0x20210000)                   # the harness's own buffers: paths, strings
AUDIO_BUFS = 0x20210000                              # the audio graph's blocks: 12 pairs of 64 floats
FX_STAGES = {"mfx": 0, "delay": 1, "reverb": 2}      # FW_FX_*
CPU_HZ = 756_000_000                                 # the Teensy's clock as PERF MON measured it on both models
FAKE_CORE = 0x607F0000                               # struct dl_core (dl_core() wants it in core's flash)
FAKE_STUBS = 0x607F1000                              # one 4-byte slot per API function
FAKE_DATA = 0x607F2000                               # the crash record and the song path
RET = 0x607FFF00                                     # handlers return here
CYCCNT = 0xE0001004
DEFAULT_BUDGET = 5_000_000                           # instructions per handler call


# ---- fw.h -------------------------------------------------------------------------------------------------------
_DEFINE = re.compile(r"^\s*#define\s+(\w+)\s+(.+?)\s*(?:/\*.*)?$")
_HEX = re.compile(r"0x([0-9A-Fa-f]+)u?")


def read_header(path: str) -> Dict[str, int]:
    """The numeric #defines of a device header: names to addresses (a function's has its Thumb bit)."""
    out: Dict[str, int] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = _DEFINE.match(line)
            if not m:
                continue
            name, value = m.groups()
            if "(" in name:
                continue
            nums = _HEX.findall(value)
            if len(nums) == 1 and not re.search(r"[+\-*/]\s*0x|0x\w+\s*[+\-*/]", value):
                out[name] = int(nums[0], 16)
    return out


def _font() -> Dict[str, Tuple[int, ...]]:
    """pixui.h's 5 x 7 font, read from the SDK, so the harness draws text without Pillow."""
    path = os.path.join(cc.SDK_INCLUDE, "dl", "pixui.h")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    chars = re.search(r'pui_chars\[\]\s*=\s*"([^"]*)"', text).group(1)
    body = re.search(r"pui_glyphs\[\]\[7\]\s*=\s*\{(.*?)\};", text, re.S).group(1)
    glyphs = re.findall(r"\{([^{}]*)\}", body)
    return {c: tuple(int(v, 16) for v in g.split(",")) for c, g in zip(chars, glyphs)}


def _png(path: str, width: int, height: int, rgb: bytes) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    stride = width * 3
    raw = b"".join(b"\0" + rgb[y * stride:(y + 1) * stride] for y in range(height))
    data = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(data)


def _f32(v: float) -> int:
    return struct.unpack("<I", struct.pack("<f", v))[0]


def _from_f32(v: int) -> float:
    return struct.unpack("<f", struct.pack("<I", v & 0xFFFFFFFF))[0]


def keys_of(spec: Union[str, int]) -> int:
    """'SHIFT+UP' (or 0x50) as the key chord's action code."""
    if isinstance(spec, int):
        return spec
    action = 0
    for part in spec.upper().replace(" ", "").split("+"):
        if part not in KEYS:
            raise SimError(f"unknown key {part!r}: one of {', '.join(KEYS)}")
        action |= KEYS[part]
    return action


_FRAMES = re.compile(r"^\s*#define\s+FW_AUDIO_FRAMES\s+(\d+)", re.M)


def _frames_of(header: str) -> int:
    """FW_AUDIO_FRAMES from a device header (decimal, which read_header skips)."""
    with open(header, encoding="utf-8") as f:
        m = _FRAMES.search(f.read())
    return int(m.group(1)) if m else 64


def _block(x: Sequence[float], n: int) -> List[float]:
    x = list(x[:n])
    return x + [0.0] * (n - len(x))


def _stage_of(at: Union[str, int]) -> Tuple[str, int]:
    """'master', a track ('track1'..'track8' as the M8 numbers them, or 0..7), or a send effect."""
    if isinstance(at, int):
        if not 0 <= at < 8:
            raise SimError(f"track {at}: 0..7")
        return "track", at
    a = at.lower().replace(" ", "")
    if a == "master":
        return "master", 0
    if a in FX_STAGES:
        return a, 0
    m = re.fullmatch(r"(?:track|t)([1-8])", a)
    if m:
        return "track", int(m.group(1)) - 1
    raise SimError(f"--at {at!r}: master, track1..track8, mfx, delay or reverb")


def _count_insns(code: bytes, addr: int) -> int:
    """Instructions in a basic block: capstone's count if it is installed, else about one per 2.6 bytes."""
    try:
        from capstone import CS_ARCH_ARM, CS_MODE_MCLASS, CS_MODE_THUMB, Cs
        return max(1, sum(1 for _ in Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS).disasm_lite(code, addr)))
    except ImportError:
        return max(1, round(len(code) / 2.6))


# ---- the harness ------------------------------------------------------------------------------------------------
class LoadedMod:
    def __init__(self, name: str, info: dict, base: int, code_at: int, code_end: int, data_at: int, end: int):
        self.name, self.info = name, info
        self.id = info["id"]
        self.base = base            # where the image (or its .data, for a flash mod) lives in ITCM
        self.code_at = code_at      # where its code runs: base, or its place in flash
        self.code_end = code_end
        self.data_at = data_at
        self.end = end              # end of its .bss

    def __repr__(self) -> str:
        return f"<mod {self.id} at 0x{self.code_at:X}>"


class Sim:
    """One M8, loaded with mods. Every method that runs mod code returns once the handlers have returned."""

    def __init__(self, target: str = "m8-headless", budget: int = DEFAULT_BUDGET):
        if not available():
            raise SimError("the harness needs Unicorn: pip install unicorn")
        if target not in TARGETS:
            raise SimError(f"the harness doesn't know {target!r}: one of {', '.join(TARGETS)}")
        self.target = target
        self.t = TARGETS[target]
        self.fw = read_header(os.path.join(cc.SDK_INCLUDE, self.t["header"]))
        self.budget = budget
        self.mods: List[LoadedMod] = []
        self.hooks: List[Tuple[int, int, str, int]] = []      # (order, n, mod id, handler); sorted per event
        self._hooks_by_event: Dict[int, List[int]] = {}
        self.calls: Dict[int, int] = {}                         # event id -> handler calls
        self.log: List[str] = []                                # what the fakes were asked to do

        # what core's API and the firmware keep
        self.pages: List[dict] = []
        self.page: Optional[dict] = None
        self._page_dirty = False
        self.song_blocks: List[dict] = []
        self.settings: List[dict] = []
        self.saved_settings: Dict[str, int] = {}               # settings.txt: put back by setting_add
        self.files: Dict[str, bytes] = {}                       # the SD card, by absolute path
        self.midi_out: List[int] = []                           # packets that reached the host
        self.midi_in: List[int] = []                            # packets that reached the firmware
        self.restarts = 0
        self.menu_opens = 0
        self.view: Optional[int] = None
        self.song = ""
        self.inst_ops: List[tuple] = []
        self.dests: Dict[int, List[str]] = {}
        self._dest_max = 31 if target == "m8-headless" else 16
        self._ram_next = self.fw.get("FW_SPARE_RAM", 0)
        self._scratch = SCRATCH[0]
        self._pending: List[Callable[[], None]] = []
        self._cycles = 0
        self.doubles = 0                                        # double-precision instructions run in Python
        self._touch_from: Optional[Tuple[float, float]] = None   # where the finger came down

        w, h = self.t["screen"]
        self.width, self.height = w, h
        self.pixels = bytearray(w * h * 2)                      # RGB565, what fw_rect drew
        self.rects = 0

        # the audio graph (render, process) and cost (measure)
        self.frames = _frames_of(os.path.join(cc.SDK_INCLUDE, self.t["header"]))
        self.sends: Dict[int, Dict[str, float]] = {}
        self.stock_fx: Dict[str, int] = {}                     # blocks a stock send effect would have run
        self.blocks = 0
        self._count_hook = None
        self._insn_cache: Dict[Tuple[int, int], int] = {}
        self._insns = 0
        self._cost: Dict[int, List[int]] = {}

        self._area_next = self.t["area"][0]
        self._flash_next = self.fw.get("FW_MOD_FLASH", 0)
        self._error: Optional[SimFault] = None
        self._fault: Optional[Tuple[str, int, int]] = None
        self._in_call = False
        self._setup()

    # ---- loading ------------------------------------------------------------------------------------------------
    @classmethod
    def load(cls, paths: Sequence[str], target: Optional[str] = None, **kw) -> "Sim":
        """A Sim with these .m8x files loaded, in order (active.txt's). The target is the first mod's firmware
        unless given."""
        blobs = []
        for p in paths:
            with open(p, "rb") as f:
                blobs.append((os.path.basename(p), f.read()))
        if target is None:
            for _n, b in blobs:
                fw = cc.parse_m8x(b)["fw"]
                if fw:
                    if fw not in TARGET_OF_FW:
                        raise SimError(f"no harness target for firmware 0x{fw:08X} (the harness knows "
                                       f"{', '.join(TARGETS)})")
                    target = TARGET_OF_FW[fw]
                    break
            target = target or "m8-headless"
        sim = cls(target, **kw)
        for name, b in blobs:
            sim.add(b, name)
        return sim

    def add(self, blob: bytes, name: str = "mod.m8x") -> LoadedMod:
        """Load one .m8x as core_load does: checked, placed, relocated, its .bss zeroed, its hooks added."""
        try:
            info = cc.parse_m8x(blob)
        except cc.CCError as e:
            raise SimError(f"{name}: {e} (core: E2/E5)") from None
        if info["abi"] != 1:
            raise SimError(f"{name}: dl_mod ABI {info['abi']}, core takes 1 (E6)")
        if info["fw"] and info["fw"] != self.t["fw"]:
            raise SimError(f"{name}: built for firmware 0x{info['fw']:08X}, this is {self.target} (E7)")
        if any(m.id == info["id"] for m in self.mods):
            raise SimError(f"{name}: a mod with id {info['id']!r} is loaded already (E8)")
        if len(self.mods) >= MAX_MODS:
            raise SimError(f"{name}: too many mods (E10)")
        offered = self.t.get("events")
        if offered:                                              # Model:01: its core hooks only these
            missing = sorted({sub["event"] for sub in info["subscribe"]} - set(offered))
            if missing:
                names = {int(e): e.name.lower() for e in Event}
                hooks = ", ".join("ev_" + names.get(ev, hex(ev)) for ev in missing)
                raise SimError(f"{name}: the {self.target} core doesn't provide {hooks} (cc build refuses it too)")
        hs, image, bss, data = info["header"], info["image"], info["bss"], info["data"]
        img = bytearray(blob[hs:hs + image])
        rel = info["relocations"]
        base = self._area_next
        tail = max(4 * len(rel), bss)
        area_end = self.t["area"][1]
        if base + image + tail <= area_end:                      # ITCM: the whole image where it runs
            for off in rel:
                struct.pack_into("<I", img, off, (struct.unpack_from("<I", img, off)[0] + base) & 0xFFFFFFFF)
            self.uc.mem_write(base, bytes(img) + bytes(bss))
            mod = LoadedMod(name, info, base, base, base + image, base + data if data else base + image,
                            base + image + bss)
            self._area_next = (base + image + bss + 7) & ~7
        elif data >= 32 and self._flash_next:                     # DLX2: code in flash, .data and .bss in ITCM
            code, wdata = data, image - data
            at = self._flash_next
            if base + wdata + bss > area_end or at + code > self.fw.get("FW_MOD_FLASH_END", at + code):
                raise SimError(f"{name}: no room ({image} + {bss} bytes) (E3)")
            for off in rel:
                v = struct.unpack_from("<I", img, off)[0]
                if v > image + bss:
                    raise SimError(f"{name}: a relocation points outside the mod (E2)")
                struct.pack_into("<I", img, off, at + v if v < code else base + (v - code))
            self.uc.mem_write(at, bytes(img[:code]))
            self.uc.mem_write(base, bytes(img[code:]) + bytes(bss))
            mod = LoadedMod(name, info, base, at, at + code, base, base + wdata + bss)
            self._area_next = (base + wdata + bss + 7) & ~7
            self._flash_next = (at + code + 0xFFF) & ~0xFFF
        else:
            raise SimError(f"{name}: no room in ITCM ({image} + {bss} bytes, {area_end - base} free) (E3)")
        # the subscriptions, with the addresses as relocated
        hdr = self.uc.mem_read(mod.code_at, 28)
        _mag, _abi, nsubs, _id, _ver, _title, psubs, _fw = struct.unpack("<IHHIIIII", hdr)
        if len(self.hooks) + nsubs > SLOTS:
            raise SimError(f"{name}: core's hook table is full (E9)")

        for i in range(nsubs):
            ev, order, fn = struct.unpack("<HHI", self.uc.mem_read(psubs + 8 * i, 8))
            if ev == 0x00F0:                                     # DL_INFO: not a hook
                continue
            self.hooks.append((order, len(self.hooks), mod.id, fn))
            self._hooks_by_event.setdefault(ev, []).append(len(self.hooks) - 1)
        for ev, idx in self._hooks_by_event.items():
            idx.sort(key=lambda i: (self.hooks[i][0], self.hooks[i][2], self.hooks[i][1]))
        self.mods.append(mod)
        # double precision: Unicorn's Cortex-M7 has none, and it refuses some .f64 instructions but not all of them
        # the same way, so each one in the mod's code runs in Python before Unicorn gets to it
        code = bytes(self.uc.mem_read(mod.code_at, mod.code_end - mod.code_at))
        for a in sim_f64.scan(code, mod.code_at):
            self.uc.hook_add(_uc.UC_HOOK_CODE, self._on_double, begin=a, end=a)
        return mod

    # ---- the machine --------------------------------------------------------------------------------------------
    def _setup(self) -> None:
        uc = _uc.Uc(_uc.UC_ARCH_ARM, _uc.UC_MODE_THUMB | _uc.UC_MODE_MCLASS)
        uc.ctl_set_cpu_model(_arm.UC_CPU_ARM_CORTEX_M7)
        self.uc = uc
        for lo, hi in [ITCM, DTCM, OCRAM, FLASH] + PERIPH:
            uc.mem_map(lo, hi - lo)
        # core's API: the struct, a stub per function, the pointer at DL_CORE_PTR
        words = [DL_CORE_MAGIC, DL_CORE_VERSION, 4 * (3 + len(CORE_API))]
        self._stubs: Dict[int, Callable[[], Optional[Union[int, float]]]] = {}
        self._song_ptr = FAKE_DATA + 0x100
        for i, name in enumerate(CORE_API):
            if name == "last_crash":
                words.append(FAKE_DATA)                          # an empty crash record: [0] 0
            elif name == "song":
                words.append(self._song_ptr)
            else:
                addr = FAKE_STUBS + 4 * i
                words.append(addr | 1)
                self._stubs[addr] = getattr(self, "_api_" + name)
        uc.mem_write(FAKE_CORE, struct.pack(f"<{len(words)}I", *words))
        uc.mem_write(self.fw["DL_CORE_PTR"], struct.pack("<I", FAKE_CORE))
        # the firmware routines the harness fakes; any other fw.h routine is reported by name
        self._fw_names: Dict[int, str] = {}
        for name, value in self.fw.items():
            if value & 1 and (FLASH[0] <= value < FLASH[1] or value < self.t["core_ram"]):
                self._fw_names[value & ~1] = name
        fakes = {"fw_text": self._fw_text, "fw_rect": self._fw_rect, "fw_set_view": self._fw_set_view,
                 "fw_redraw": lambda: None, "fw_set_pal": lambda: None,
                 "fw_usb_midi_write_packed": self._fw_midi_write}
        for name, fn in fakes.items():
            if name in self.fw:
                self._stubs[self.fw[name] & ~1] = fn
        # firmware code: the fakes, and a report for anything else (the mods' own places in flash run freely)
        mod_flash = (self.fw.get("FW_MOD_FLASH", FAKE_CORE), self.fw.get("FW_MOD_FLASH_END", FAKE_CORE))
        for lo, hi in [(ITCM[0], self.t["core_ram"]), (FLASH[0], mod_flash[0]), (mod_flash[1], FLASH[1])]:
            if hi > lo:
                uc.hook_add(_uc.UC_HOOK_CODE, self._on_code, begin=lo, end=hi - 1)
        uc.hook_add(_uc.UC_HOOK_MEM_INVALID, self._on_bad_mem)
        uc.hook_add(_uc.UC_HOOK_MEM_READ, self._on_cyccnt, begin=CYCCNT, end=CYCCNT + 3)
        self.clear_screen()

    def _on_code(self, uc, addr, size, _data) -> None:
        if addr == RET:
            uc.emu_stop()
            return
        fn = self._stubs.get(addr)
        if fn is None:
            name = self._fw_names.get(addr)
            what = f"{name} (0x{addr | 1:08X})" if name else f"0x{addr:08X}, firmware code"
            lr = uc.reg_read(_arm.UC_ARM_REG_LR)
            self._error = SimFault(f"the mod called {what}, which the harness doesn't fake (from "
                                   f"{self.where(lr & ~1)})", addr, self.where(lr & ~1))
            uc.emu_stop()
            return
        try:
            result = fn()
        except SimFault as e:
            self._error = e
            uc.emu_stop()
            return
        if isinstance(result, float):
            uc.reg_write(_arm.UC_ARM_REG_S0, _f32(result))
        elif result is not None:
            uc.reg_write(_arm.UC_ARM_REG_R0, result & 0xFFFFFFFF)
        uc.reg_write(_arm.UC_ARM_REG_PC, uc.reg_read(_arm.UC_ARM_REG_LR) | 1)

    def _on_bad_mem(self, uc, access, addr, size, value, _data) -> bool:
        kinds = {_uc.UC_MEM_READ_UNMAPPED: "read", _uc.UC_MEM_WRITE_UNMAPPED: "write",
                 _uc.UC_MEM_FETCH_UNMAPPED: "jump to"}
        self._fault = (kinds.get(access, "access"), addr, uc.reg_read(_arm.UC_ARM_REG_PC))
        return False

    def _on_cyccnt(self, uc, access, addr, size, value, _data) -> None:
        self._cycles = (self._cycles + 100) & 0xFFFFFFFF        # about 100 cycles between reads
        ms = self.millis
        uc.mem_write(CYCCNT, struct.pack("<I", (ms * 600_000 + self._cycles) & 0xFFFFFFFF))

    def where(self, pc: int) -> str:
        """pc as mod+offset (the build's symbols give the function), or what else it is."""
        for m in self.mods:
            if m.code_at <= pc < m.code_end:
                return f"{m.id}+0x{pc - m.code_at:X}"
            if m.data_at <= pc < m.end:
                return f"{m.id}'s data +0x{pc - m.data_at:X}"
        if pc < NULL_GUARD:
            return f"0x{pc:08X} (address 0's page: a null pointer?)"
        name = self._fw_names.get(pc & ~1)
        return f"{name} (0x{pc:08X})" if name else f"0x{pc:08X}"

    # ---- calling the mod's code ---------------------------------------------------------------------------------
    def call(self, fn: int, *args: Union[int, float], budget: Optional[int] = None) -> int:
        """Call a Thumb function of the mod with the AAPCS (hard float): ints in r0-r3 then the stack, floats in
        s0-s15. Returns r0. Raises SimFault if it faults or doesn't return within the budget."""
        if self._in_call:
            raise SimError("call() from inside a fake: queue it with defer()")
        uc = self.uc
        ints = [a for a in args if not isinstance(a, float)]
        floats = [a for a in args if isinstance(a, float)]
        sp = STACK_TOP - 0x40
        extra = ints[4:]
        if extra:
            sp -= 4 * len(extra)
            sp &= ~7
            uc.mem_write(sp, struct.pack(f"<{len(extra)}I", *[a & 0xFFFFFFFF for a in extra]))
        regs = [_arm.UC_ARM_REG_R0, _arm.UC_ARM_REG_R1, _arm.UC_ARM_REG_R2, _arm.UC_ARM_REG_R3]
        for r, v in zip(regs, ints[:4]):
            uc.reg_write(r, v & 0xFFFFFFFF)
        for i, v in enumerate(floats[:16]):
            uc.reg_write(getattr(_arm, f"UC_ARM_REG_S{i}"), _f32(v))
        uc.reg_write(_arm.UC_ARM_REG_SP, sp)
        uc.reg_write(_arm.UC_ARM_REG_LR, RET | 1)
        self._error = self._fault = None
        self._in_call = True
        limit = budget or self.budget
        start, left = fn | 1, limit
        counter = None
        try:
            while True:
                try:
                    uc.emu_start(start, RET, count=left)
                    break
                except _uc.UcError as e:
                    pc = uc.reg_read(_arm.UC_ARM_REG_PC)
                    if self._fault:
                        kind, addr, fpc = self._fault
                        hint = " (address 0's page: a null pointer?)" if addr < NULL_GUARD else ""
                        raise SimFault(f"{kind} of unmapped memory at 0x{addr:08X}{hint}, at {self.where(fpc)}",
                                       fpc, self.where(fpc)) from None
                    if e.errno != _uc.UC_ERR_INSN_INVALID:
                        raise SimFault(f"{e} at {self.where(pc)}", pc, self.where(pc)) from None
                    size = self._double(pc)                # a double-precision instruction: run it in Python
                    if size is None:
                        raise SimFault(f"an instruction the emulated CPU doesn't run, at {self.where(pc)}: "
                                       f"{self._disasm(pc)}", pc, self.where(pc)) from None
                    # the budget counts on across restarts: the first double turns on a block counter
                    if counter is None:
                        counter = [0]
                        hook = uc.hook_add(_uc.UC_HOOK_BLOCK, self._count_block, counter)
                        counter.append(hook)
                    counter[0] += 1
                    self.doubles += 1
                    if self._count_hook is not None:
                        self._insns += 1
                    left = limit - counter[0]
                    if left <= 0:
                        uc.reg_write(_arm.UC_ARM_REG_PC, (pc + size) | 1)
                        break
                    start = (pc + size) | 1
        finally:
            self._in_call = False
            if counter is not None:
                uc.hook_del(counter[1])
        if self._error:
            raise self._error
        pc = uc.reg_read(_arm.UC_ARM_REG_PC)
        if pc != RET:
            raise SimFault(f"didn't return within {budget or self.budget} instructions (a loop waiting on "
                           f"something the harness doesn't move?), at {self.where(pc)}", pc, self.where(pc))
        r0 = uc.reg_read(_arm.UC_ARM_REG_R0)
        self._run_pending()
        return r0

    def call_double(self, fn: int, *args: Union[int, float]) -> float:
        """call() for a function that takes and returns doubles: float arguments go in d0-d7 (ints in r0-r3), the
        result comes from d0. The harness runs the double-precision instructions (dirtyloader.sim_f64)."""
        ints = [a for a in args if not isinstance(a, float)]
        dbl = [a for a in args if isinstance(a, float)]
        if len(dbl) > 8:
            raise SimError("call_double: at most 8 double arguments (d0-d7)")
        for i, v in enumerate(dbl):
            lo, hi = struct.unpack("<II", struct.pack("<d", v))
            self.uc.reg_write(getattr(_arm, f"UC_ARM_REG_S{2 * i}"), lo)
            self.uc.reg_write(getattr(_arm, f"UC_ARM_REG_S{2 * i + 1}"), hi)
        self.call(fn, *ints)
        lo = self.uc.reg_read(_arm.UC_ARM_REG_S0) & 0xFFFFFFFF
        hi = self.uc.reg_read(_arm.UC_ARM_REG_S1) & 0xFFFFFFFF
        return struct.unpack("<d", struct.pack("<II", lo, hi))[0]

    def _double(self, pc: int) -> Optional[int]:
        """Run the double-precision instruction at pc (dirtyloader.sim_f64): its size, or None if it isn't one."""
        if not sim_f64.available():
            return None
        try:
            return sim_f64.step(self.uc, pc)
        except sim_f64.Unsupported as e:
            raise SimFault(f"a double-precision instruction the harness doesn't run, at {self.where(pc)}: {e}",
                           pc, self.where(pc)) from None

    def _on_double(self, uc, addr, size, _data) -> None:
        if self._error:
            return
        try:
            n = sim_f64.step(uc, addr)
        except sim_f64.Unsupported as e:
            self._error = SimFault(f"a double-precision instruction the harness doesn't run, at {self.where(addr)}: "
                                   f"{e}", addr, self.where(addr))
            uc.emu_stop()
            return
        if n is None:
            return
        self.doubles += 1
        if self._count_hook is not None:
            self._insns += 1
        uc.reg_write(_arm.UC_ARM_REG_PC, (addr + n) | 1)

    def _count_block(self, uc, addr, size, counter) -> None:
        k = (addr, size)
        c = self._insn_cache.get(k)
        if c is None:
            c = _count_insns(bytes(uc.mem_read(addr, size)), addr)
            self._insn_cache[k] = c
        counter[0] += c

    def call_float(self, fn: int, *args: Union[int, float]) -> float:
        """call() for a function that returns a float (in s0)."""
        self.call(fn, *args)
        return _from_f32(self.uc.reg_read(_arm.UC_ARM_REG_S0))

    def _disasm(self, pc: int) -> str:
        code = bytes(self.uc.mem_read(pc, 4))
        try:
            from capstone import CS_ARCH_ARM, CS_MODE_MCLASS, CS_MODE_THUMB, Cs
            for i in Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS).disasm(code, pc):
                text = f"{i.mnemonic} {i.op_str}".strip()
                if ".f64" in i.mnemonic or re.search(r"\bd\d+\b", i.op_str):
                    text += " (double precision: Unicorn's Cortex-M7 has single-precision floating point only)"
                return text
        except ImportError:
            pass
        return code.hex()

    def defer(self, fn: Callable[[], None]) -> None:
        """Run fn once the current handler returns (a fake can't run mod code itself)."""
        self._pending.append(fn)

    def _run_pending(self) -> None:
        n = 0
        while self._pending:
            n += 1
            if n > 1000:
                raise SimError("callbacks keep queueing callbacks")
            self._pending.pop(0)()

    # ---- events -------------------------------------------------------------------------------------------------
    def handlers(self, event: int) -> List[Tuple[str, int]]:
        """(mod id, handler) for an event, in the order core calls them."""
        return [(self.hooks[i][2], self.hooks[i][3]) for i in self._hooks_by_event.get(int(event), [])]

    def fire(self, event: int, *args: Union[int, float]) -> int:
        """Raise an event as core does: every handler in order; for an int event, the first that returns nonzero
        takes it and the rest don't run. Returns that nonzero value, or 0."""
        event = int(event)
        info = EVENTS.get(Event(event)) if event in Event._value2member_map_ else None
        takeable = info.takeable if info else False
        hs = self.handlers(event)
        start = self._insns
        try:
            for _mod, fn in hs:
                self.calls[event] = self.calls.get(event, 0) + 1
                r = self.call(fn, *args)
                if takeable and r:
                    return r
            return 0
        finally:
            if self._count_hook is not None and hs:
                self._cost.setdefault(event, []).append(self._insns - start)

    def _ptr(self, name: str) -> int:
        return self.fw.get(name, 0)

    def boot(self) -> None:
        """ev_card_ready (the card is mounted), then ev_boot, as at the end of core_boot."""
        self.fire(Event.CARD_READY, 1)
        self.fire(Event.BOOT)

    @property
    def millis(self) -> int:
        a = self.fw.get("fw_millis")
        return struct.unpack("<I", self.uc.mem_read(a, 4))[0] if a else 0

    @millis.setter
    def millis(self, v: int) -> None:
        if "fw_millis" in self.fw:
            self.uc.mem_write(self.fw["fw_millis"], struct.pack("<I", v & 0xFFFFFFFF))

    def tick(self, n: int = 1) -> None:
        """ev_tick n times (the unit runs it about 380k times a second; fw_millis doesn't move here)."""
        for _ in range(n):
            self.fire(Event.TICK)

    def frame(self, ms: int = 16, ticks: int = 1) -> None:
        """One UI frame: fw_millis on by ms, the touch poll (ev_touch, where there's a touch screen), ev_tick,
        ev_draw, then the open page draws."""
        self.millis = self.millis + ms
        if self.has_touch:
            self.fire(Event.TOUCH, self.fw["fw_touch"])
        self.tick(ticks)
        self.fire(Event.DRAW, self._ptr("fw_ui"))
        self._draw_page()

    def run(self, ms: int, frame_ms: int = 16) -> None:
        """Frames for ms milliseconds."""
        for _ in range(max(1, ms // frame_ms)):
            self.frame(frame_ms)

    def key(self, spec: Union[str, int]) -> bool:
        """A key chord ('UP', 'SHIFT+LEFT', or the action code): ev_key first; if no mod takes it, the open page's
        key(); OPT closes the page if that didn't take it. Returns whether something took it."""
        action = keys_of(spec)
        if self.fire(Event.KEY, self._ptr("fw_ui"), action):
            return True
        if self.page:
            p = self.page
            if p["key"] and self.call(p["key"], action):
                return True
            if action == KEYS["OPT"]:
                self.page = None
                self.view = None
                return True
        return False

    def keys(self, specs: Union[str, Iterable[Union[str, int]]], frame_ms: int = 16) -> None:
        """Several chords ('UP,UP,SHIFT+DOWN'), a frame after each."""
        if isinstance(specs, str):
            specs = [s for s in specs.split(",") if s.strip()]
        for s in specs:
            self.key(s)
            self.frame(frame_ms)

    # ---- the touch screen ---------------------------------------------------------------------------------------
    # The touch object at fw_touch, as the stock poll leaves it: x (+0x40) from the left and y (+0x44) from the
    # BOTTOM, both 0..1; +0x30 / +0x34 the movement since the finger came down; +0x58 the time it came down (never 0)
    # while it's down, and 0 once it lifts, with x, y and the movement. ev_touch gets it once a frame and on each
    # touch() and lift(); a handler that returns nonzero takes the frame (no stock view would see it).
    @property
    def has_touch(self) -> bool:
        """Does this firmware's fw.h give a touch object (the Model:02 and Model:01; not the headless)?"""
        return "fw_touch" in self.fw

    def _touch_obj(self) -> int:
        if not self.has_touch:
            raise SimError(f"{self.target} has no touch screen (its fw.h gives no fw_touch)")
        return self.fw["fw_touch"]

    def touch(self, x: float, y: float) -> bool:
        """A finger down at (x, y), or moved there: x from the left, y from the bottom, 0..1 (the firmware's
        calibration). Runs ev_touch once; returns whether a mod took it."""
        o = self._touch_obj()
        x, y = float(x), float(y)
        if not 0.0 <= x <= 1.0 or not 0.0 <= y <= 1.0:
            raise SimError(f"touch at ({x}, {y}): x and y are 0..1")
        if not self._touch_from:
            self._touch_from = (x, y)
            self.uc.mem_write(o + 0x58, struct.pack("<I", max(1, self.millis)))
        fx, fy = self._touch_from
        self.uc.mem_write(o + 0x30, struct.pack("<ff", x - fx, y - fy))
        self.uc.mem_write(o + 0x40, struct.pack("<ff", x, y))
        return bool(self.fire(Event.TOUCH, o))

    def lift(self) -> bool:
        """The finger lifts: the touch object reads 0 (start time, x, y, movement). Runs ev_touch once."""
        o = self._touch_obj()
        self._touch_from = None
        self.uc.mem_write(o + 0x30, bytes(8))
        self.uc.mem_write(o + 0x40, bytes(8))
        self.uc.mem_write(o + 0x58, bytes(4))
        return bool(self.fire(Event.TOUCH, o))

    @property
    def touching(self) -> Optional[Tuple[float, float]]:
        """Where the finger is (x, y), or None."""
        if not self.has_touch or not self._touch_from:
            return None
        return struct.unpack("<ff", self.uc.mem_read(self.fw["fw_touch"] + 0x40, 8))

    def touches(self, spec: Union[str, Iterable], frame_ms: int = 16) -> None:
        """Touches with a frame after each: '0.5:0.5,0.6:0.5,up' (x:y from the bottom-left, 'up' lifts), or a list
        of (x, y) and None. Several in a row are a drag."""
        if isinstance(spec, str):
            items: List[Optional[Tuple[float, float]]] = []
            for part in (p.strip() for p in spec.split(",")):
                if not part:
                    continue
                if part.lower() == "up":
                    items.append(None)
                    continue
                m = re.fullmatch(r"([-+0-9.eE]+)\s*:\s*([-+0-9.eE]+)", part)
                if not m:
                    raise SimError(f"--touch {part!r}: X:Y (0..1, y from the bottom) or up")
                items.append((float(m.group(1)), float(m.group(2))))
            spec = items
        for item in spec:
            if item is None:
                self.lift()
            else:
                self.touch(*item)
            self.frame(frame_ms)

    def open_page(self, mod_or_title: str) -> None:
        """Open a page a mod added (by its mod id or title), as RIGHT on its MODS row does."""
        for p in self.pages:
            if mod_or_title in (p["mod"], p["title"]):
                self._open(p)
                self._run_pending()
                return
        raise SimError(f"no page for {mod_or_title!r}; pages: {[p['mod'] for p in self.pages]}")

    def _open(self, p: dict) -> None:
        self.page = p
        self._page_dirty = True
        self.view = self.fw.get("FW_VIEW_FREE", 7)
        if p["open"]:
            self.defer(lambda: self.call(p["open"]))

    def _draw_page(self) -> None:
        p = self.page
        if not p:
            return
        if self._page_dirty:
            self._page_dirty = False
            for r in range(24):
                self.put_text(0, r, " " * 40)
            if p["title"]:
                self.put_text(0, 3, (" " + p["title"]).ljust(40))
        if p["draw"]:
            self.call(p["draw"])

    def play(self, mode: int = 0) -> int:
        """ev_play(seq, mode); returns nonzero if a mod refused it."""
        return self.fire(Event.PLAY, self._ptr("fw_sequencer"), mode)

    def stop(self) -> int:
        return self.fire(Event.STOP)

    def tempo(self, bpm: float) -> int:
        """ev_tempo; unless a handler takes it, the tempo is then stored where the firmware keeps it (fw_bpm)."""
        taken = self.fire(Event.TEMPO, float(bpm))
        if not taken and self.t.get("bpm"):
            self.uc.mem_write(self.t["bpm"], struct.pack("<f", float(bpm)))
        return taken

    def midi(self, packet: int) -> bool:
        """A USB MIDI packet from the host: ev_midi; if no mod takes it, it reaches the firmware (midi_in)."""
        if self.fire(Event.MIDI, packet):
            return False
        self.midi_in.append(packet)
        return True

    def song_save(self, path: str = "/Songs/test.m8s") -> None:
        """ev_song_save, then each mod's song data saved with the song, as core does."""
        p = self.alloc_str(path)
        self.fire(Event.SONG_SAVE, self._ptr("fw_songs"), p)
        self._set_song(path)
        blob = b""
        for d in self.song_blocks:
            data = bytes(self.uc.mem_read(d["data"], d["size"]))
            ident = self.cstr(d["id"]).encode()
            blob += struct.pack("<B", len(ident)) + ident + struct.pack("<I", len(data)) + data
        if self.song_blocks:
            self.files[path + ".dldata"] = blob

    def song_load(self, path: str = "/Songs/test.m8s") -> None:
        """ev_song_load, then each mod's song data put back (loaded(n); 0 when the song has none)."""
        p = self.alloc_str(path)
        self.fire(Event.SONG_LOAD, self._ptr("fw_songs"), p)
        self._set_song(path)
        saved: Dict[str, bytes] = {}
        blob = self.files.get(path + ".dldata", b"")
        o = 0
        while o < len(blob):
            n = blob[o]
            ident = blob[o + 1:o + 1 + n].decode()
            size = struct.unpack_from("<I", blob, o + 1 + n)[0]
            saved[ident] = blob[o + 5 + n:o + 5 + n + size]
            o += 5 + n + size
        for d in self.song_blocks:
            data = saved.get(self.cstr(d["id"]), b"")[:d["size"]]
            if data:
                self.uc.mem_write(d["data"], data)
            if d["loaded"]:
                self.call(d["loaded"], len(data))

    def _set_song(self, path: str) -> None:
        self.song = path
        self.uc.mem_write(self._song_ptr, path.encode()[:250] + b"\0")

    def audio_out(self, left: Sequence[float], right: Sequence[float]) -> Tuple[int, List[float], List[float]]:
        """ev_audio_out on one block: (taken, left, right) as the handlers left them."""
        n = len(left)
        pl, pr = self.alloc(4 * n), self.alloc(4 * n)
        self.uc.mem_write(pl, struct.pack(f"<{n}f", *left))
        self.uc.mem_write(pr, struct.pack(f"<{n}f", *right))
        taken = self.fire(Event.AUDIO_OUT, pl, pr, n)
        return taken, list(struct.unpack(f"<{n}f", self.uc.mem_read(pl, 4 * n))), \
            list(struct.unpack(f"<{n}f", self.uc.mem_read(pr, 4 * n)))

    # ---- the audio graph ----------------------------------------------------------------------------------------
    # One block as the firmware runs it (dl/audio.h): ev_render_in, ev_render_params (the clock), each track's
    # ev_track_audio, the send effects' ev_fx_audio (MFX, delay, reverb), the master's ev_audio_out, ev_render_out.
    # The firmware's own sound isn't there: the tracks play what a test gives them, the mixer sums them at their
    # DRY level (1.0 unless set_send changes it) and their sends feed the effects' inputs, and a stock effect that
    # isn't taken outputs silence (it isn't emulated). The master is that sum, plus what the test gives it.
    def _audio_pair(self, slot: int) -> Tuple[int, int]:
        base = AUDIO_BUFS + slot * 2 * 4 * 64
        return base, base + 4 * 64

    def _put_pair(self, slot: int, l: Sequence[float], r: Optional[Sequence[float]]) -> Tuple[int, int]:
        n = self.frames
        pl, pr = self._audio_pair(slot)
        self.uc.mem_write(pl, struct.pack(f"<{n}f", *_block(l, n)))
        if r is not None:
            self.uc.mem_write(pr, struct.pack(f"<{n}f", *_block(r, n)))
        return pl, pr

    def _get(self, p: int) -> List[float]:
        n = self.frames
        return list(struct.unpack(f"<{n}f", self.uc.mem_read(p, 4 * n)))

    def set_send(self, track: int, dry: Optional[float] = None, mfx: Optional[float] = None,
                 delay: Optional[float] = None, reverb: Optional[float] = None) -> None:
        """A track's levels in the harness's mixer (track 0..7): dry to the master, and its three sends."""
        s = self.sends.setdefault(track, {"dry": 1.0, "mfx": 0.0, "delay": 0.0, "reverb": 0.0})
        for k, v in (("dry", dry), ("mfx", mfx), ("delay", delay), ("reverb", reverb)):
            if v is not None:
                s[k] = float(v)

    def render(self, master: Optional[Tuple[Sequence[float], Sequence[float]]] = None,
               tracks: Optional[Dict[int, Tuple[Sequence[float], Sequence[float]]]] = None,
               fx: Optional[Dict[str, Tuple[Sequence[float], Sequence[float]]]] = None) -> dict:
        """One audio block (self.frames frames) through the graph. tracks: {track 0..7: (left, right)}, what each
        track's voice rendered; fx: {"mfx" | "delay" | "reverb": (left, right)}, more input for an effect; master:
        more for the master. Returns {"master": (l, r), "tracks": {t: (l, r)}, "fx_in": {stage: (l, r)},
        "fx_out": {stage: (l, r)}, "taken": {"master": n, "mfx": n, ...}}: what the handlers left."""
        n = self.frames
        z = [0.0] * n
        out: dict = {"tracks": {}, "fx_in": {}, "fx_out": {}, "taken": {}}
        self.blocks += 1
        self.fire(Event.RENDER_IN)
        self.fire(Event.RENDER_PARAMS, self.t.get("clock", 0))
        mix_l, mix_r = list(z), list(z)
        bus = {k: ([0.0] * n, [0.0] * n, False) for k in FX_STAGES}
        for t, (l, r) in sorted((tracks or {}).items()):
            pl, pr = self._put_pair(t & 7, l, r)
            self.fire(Event.TRACK_AUDIO, pl, pr, t)
            tl, tr = self._get(pl), self._get(pr)
            out["tracks"][t] = (tl, tr)
            s = self.sends.get(t, {"dry": 1.0, "mfx": 0.0, "delay": 0.0, "reverb": 0.0})
            for i in range(n):
                mix_l[i] += tl[i] * s["dry"]
                mix_r[i] += tr[i] * s["dry"]
            for k in FX_STAGES:
                g = s[k]
                if g:
                    bl, br, _ = bus[k]
                    for i in range(n):
                        if k == "delay":                          # the delay's input is mono
                            bl[i] += (tl[i] + tr[i]) * 0.5 * g
                        else:
                            bl[i] += tl[i] * g
                            br[i] += tr[i] * g
                    bus[k] = (bl, br, True)
        for k, (l, r) in (fx or {}).items():
            if k not in FX_STAGES:
                raise SimError(f"no send effect {k!r}: one of {', '.join(FX_STAGES)}")
            bl, br, _ = bus[k]
            bl = [a + b for a, b in zip(bl, _block(l, n))]
            br = [a + b for a, b in zip(br, _block(r, n))]
            bus[k] = (bl, br, True)
        for k, stage in FX_STAGES.items():
            bl, br, live = bus[k]
            if not live:                                          # no send reaches it: no block, no event
                continue
            stereo = k != "delay"
            pl, pr = self._put_pair(8 + stage, bl, br if stereo else None)
            taken = self.fire(Event.FX_AUDIO, stage, pl, pr if stereo else 0)
            il = self._get(pl)
            ir = self._get(pr) if stereo else list(il)
            out["fx_in"][k] = (il, ir)
            out["taken"][k] = taken
            if taken and stereo:                                  # its blocks are the effect's output
                out["fx_out"][k] = (il, ir)
                for i in range(n):
                    mix_l[i] += il[i]
                    mix_r[i] += ir[i]
            else:
                out["fx_out"][k] = (list(z), list(z))             # the stock effect: not emulated
                self.stock_fx[k] = self.stock_fx.get(k, 0) + 1
        if master is not None:
            ml, mr = _block(master[0], n), _block(master[1], n)
            mix_l = [a + b for a, b in zip(mix_l, ml)]
            mix_r = [a + b for a, b in zip(mix_r, mr)]
        pl, pr = self._put_pair(11, mix_l, mix_r)
        out["taken"]["master"] = self.fire(Event.AUDIO_OUT, pl, pr, n)
        out["master"] = (self._get(pl), self._get(pr))
        self.fire(Event.RENDER_OUT)
        return out

    def process(self, left: Sequence[float], right: Optional[Sequence[float]] = None, at: Union[str, int] = "master",
                tail: float = 0.0, tap: str = "master") -> Tuple[List[float], List[float]]:
        """Run a whole signal through the graph, block by block: into the master ("master"), a track ("track1" ..
        "track8", or 0..7) or a send effect ("mfx", "delay", "reverb"). tail: seconds of silence after it (an echo's
        or a reverb's tail). Returns the master output, or with tap="stage" what the stage itself left (the track's
        blocks; the effect's output). The last block is padded with silence and trimmed off again."""
        right = list(left) if right is None else right
        if len(right) != len(left):
            raise SimError("left and right differ in length")
        where = _stage_of(at)
        n = self.frames
        total = len(left) + int(round(tail * 44100))
        out_l: List[float] = []
        out_r: List[float] = []
        for start in range(0, total, n):
            bl, br = left[start:start + n], right[start:start + n]
            if len(bl) < n:
                bl = list(bl) + [0.0] * (n - len(bl))
                br = list(br) + [0.0] * (n - len(br))
            if where[0] == "master":
                res = self.render(master=(bl, br))
            elif where[0] == "track":
                res = self.render(tracks={where[1]: (bl, br)})
            else:
                res = self.render(fx={where[0]: (bl, br)})
            if tap == "master":
                ol, orr = res["master"]
            elif where[0] == "track":
                ol, orr = res["tracks"][where[1]]
            elif where[0] == "master":
                ol, orr = res["master"]
            else:
                ol, orr = res["fx_out"][where[0]] if res["taken"].get(where[0]) else res["fx_in"][where[0]]
            out_l += ol
            out_r += orr
        return out_l[:total], out_r[:total]

    # ---- cost -----------------------------------------------------------------------------------------------------
    def measure(self, on: bool = True) -> None:
        """Count the instructions each event's handlers run (cost(), the CLI's --cost). Slows the harness down."""
        if on and self._count_hook is None:
            self._count_hook = self.uc.hook_add(_uc.UC_HOOK_BLOCK, self._on_block)
        elif not on and self._count_hook is not None:
            self.uc.hook_del(self._count_hook)
            self._count_hook = None

    def _on_block(self, uc, addr, size, _data) -> None:
        k = (addr, size)
        c = self._insn_cache.get(k)
        if c is None:
            c = _count_insns(bytes(uc.mem_read(addr, size)), addr)
            self._insn_cache[k] = c
        self._insns += c

    def cost(self) -> Dict[str, dict]:
        """Per audio event: the handlers' instructions per block (mean and worst), and a rough share of the block at
        about one instruction a cycle at 756 MHz (ITCM code; a mod running from flash is slower). Needs measure()."""
        block_s = self.frames / 44100.0
        out = {}
        names = {int(e): EVENTS[e].name if e in EVENTS else e.name.lower() for e in Event}
        for ev, samples in sorted(self._cost.items()):
            if not samples:
                continue
            mean = sum(samples) / len(samples)
            worst = max(samples)
            out[names.get(ev, hex(ev))] = {
                "calls": len(samples), "mean": mean, "worst": worst,
                "us": mean / CPU_HZ * 1e6, "worst_us": worst / CPU_HZ * 1e6,
                "share": mean / (CPU_HZ * block_s),
            }
        return out

    def set_setting(self, label: str, value: int) -> None:
        """Change a mod's setting as the Mod Menu does: the byte, then changed()."""
        for s in self.settings:
            if s["label"] == label:
                if not s["min"] <= value <= s["max"]:
                    raise SimError(f"{label}: {value} is outside {s['min']}..{s['max']}")
                self.uc.mem_write(s["value"], bytes([value]))
                if s["changed"]:
                    self.call(s["changed"])
                return
        raise SimError(f"no setting {label!r}; settings: {[s['label'] for s in self.settings]}")

    def setting(self, label: str) -> Tuple[int, str]:
        """A setting's value, and the name the Mod Menu shows for it."""
        for s in self.settings:
            if s["label"] == label:
                v = self.uc.mem_read(s["value"], 1)[0]
                name = str(v)
                if s["names"] and s["min"] <= v <= s["max"]:
                    name = self.cstr(self.u32(s["names"] + 4 * (v - s["min"])))
                return v, name
        raise SimError(f"no setting {label!r}")

    # ---- memory -------------------------------------------------------------------------------------------------
    def read(self, addr: int, n: int) -> bytes:
        return bytes(self.uc.mem_read(addr, n))

    def write(self, addr: int, data: bytes) -> None:
        self.uc.mem_write(addr, bytes(data))

    def u32(self, addr: int) -> int:
        return struct.unpack("<I", self.uc.mem_read(addr, 4))[0]

    def cstr(self, addr: int, limit: int = 256) -> str:
        if not addr:
            return ""
        out = bytearray()
        while len(out) < limit:
            b = self.uc.mem_read(addr + len(out), 1)[0]
            if not b:
                break
            out.append(b)
        return out.decode("latin-1")

    def alloc(self, n: int) -> int:
        """Scratch RAM for a test's buffers (not used by the firmware)."""
        a = (self._scratch + 7) & ~7
        if a + n > SCRATCH[1]:
            self._scratch, a = SCRATCH[0], SCRATCH[0]
        self._scratch = a + n
        return a

    def alloc_str(self, s: str) -> int:
        b = s.encode() + b"\0"
        a = self.alloc(len(b))
        self.uc.mem_write(a, b)
        return a

    def symbol(self, mod_id: str, offset: int) -> int:
        """The address of a mod's offset (as the build's symbols give it) where it runs now."""
        for m in self.mods:
            if m.id == mod_id:
                return m.code_at + offset if m.code_at == m.base or offset < m.info["data"] else \
                    m.base + offset - m.info["data"]
        raise SimError(f"no mod {mod_id!r}")

    def _arg(self, i: int) -> int:
        return self.uc.reg_read([_arm.UC_ARM_REG_R0, _arm.UC_ARM_REG_R1, _arm.UC_ARM_REG_R2,
                                 _arm.UC_ARM_REG_R3][i])

    # ---- the screen ---------------------------------------------------------------------------------------------
    def put_text(self, col: int, row: int, s: str) -> None:
        g = self._ptr("fw_grid")
        if not g or not 0 <= row < 24 or not 0 <= col < 40:
            return
        b = s.encode("latin-1", "replace")[:40 - col]
        self.uc.mem_write(g + 0x10 + row * 40 + col, b)

    def text(self) -> List[str]:
        """The firmware's 40 x 24 text grid, a string a row."""
        g = self._ptr("fw_grid")
        raw = bytes(self.uc.mem_read(g + 0x10, 40 * 24))
        return ["".join(chr(c) if 32 <= c < 127 else " " for c in raw[r * 40:(r + 1) * 40]) for r in range(24)]

    def clear_screen(self) -> None:
        for r in range(24):
            self.put_text(0, r, " " * 40)
        self.pixels = bytearray(self.width * self.height * 2)

    def screenshot(self, path: str, scale: int = 2) -> None:
        """The screen as a PNG: what fw_rect drew, with the text grid over it (pixui's 5 x 7 font, not the M8's)."""
        w, h = self.width, self.height
        rgb = bytearray(w * h * 3)
        for i in range(w * h):
            c = self.pixels[2 * i] | self.pixels[2 * i + 1] << 8
            rgb[3 * i] = (c >> 11 & 0x1F) * 255 // 31
            rgb[3 * i + 1] = (c >> 5 & 0x3F) * 255 // 63
            rgb[3 * i + 2] = (c & 0x1F) * 255 // 31
        font = _font()
        cw, ch = w // 40, h // 24
        for r, line in enumerate(self.text()):
            for c, chx in enumerate(line):
                glyph = font.get(chx.upper())
                if not glyph:
                    continue
                x0, y0 = c * cw + (cw - 5) // 2, r * ch + (ch - 7) // 2
                for gy, bits in enumerate(glyph):
                    for gx in range(5):
                        if bits >> (4 - gx) & 1:
                            o = 3 * ((y0 + gy) * w + x0 + gx)
                            rgb[o:o + 3] = b"\xF6\xEC\xCE"
        if scale > 1:
            big = bytearray()
            for y in range(h):
                line = bytearray()
                for x in range(w):
                    line += rgb[3 * (y * w + x):3 * (y * w + x) + 3] * scale
                big += bytes(line) * scale
            rgb, w, h = big, w * scale, h * scale
        _png(path, w, h, bytes(rgb))

    # ---- the fakes: firmware routines ---------------------------------------------------------------------------
    def _fw_text(self) -> None:
        col, row, s = self._arg(1), self._arg(2), self._arg(3)
        self.put_text(col, row, self.cstr(s, 64))

    def _fw_rect(self) -> None:
        x, y, w = (self._arg(i) for i in (1, 2, 3))
        sp = self.uc.reg_read(_arm.UC_ARM_REG_SP)
        h, colour = struct.unpack("<iI", self.uc.mem_read(sp, 8))
        x, y, w = (struct.unpack("<i", struct.pack("<I", v))[0] for v in (x, y, w))
        colour &= 0xFFFF
        self.rects += 1
        x0, y0, x1, y1 = max(0, x), max(0, y), min(self.width, x + w), min(self.height, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        px = struct.pack("<H", colour) * (x1 - x0)
        for yy in range(y0, y1):
            o = 2 * (yy * self.width + x0)
            self.pixels[o:o + len(px)] = px

    def _fw_set_view(self) -> None:
        self.view = self._arg(1)
        self.log.append(f"set_view {self.view}")

    def _fw_midi_write(self) -> None:
        self.midi_out.append(self._arg(0))

    # ---- the fakes: core's API ----------------------------------------------------------------------------------
    def _api_restart(self) -> None:
        self.restarts += 1
        self.log.append("restart")

    def _api_page_add(self) -> int:
        p = self._arg(0)
        if not p or len(self.pages) >= MAX_PAGES:
            return 0
        mod, title, op, draw, key = struct.unpack("<5I", self.uc.mem_read(p, 20))
        self.pages.append({"addr": p, "mod": self.cstr(mod), "title": self.cstr(title), "open": op, "draw": draw,
                           "key": key})
        return 1

    def _page_at(self, p: int) -> Optional[dict]:
        for pg in self.pages:
            if pg["addr"] == p:
                return pg
        if not p:
            return None
        mod, title, op, draw, key = struct.unpack("<5I", self.uc.mem_read(p, 20))
        return {"addr": p, "mod": self.cstr(mod), "title": self.cstr(title), "open": op, "draw": draw, "key": key}

    def _api_page_open(self) -> None:
        pg = self._page_at(self._arg(0))
        if pg:
            self._open(pg)

    def _api_page_close(self) -> None:
        self.page = None
        self.view = None

    def _api_song_data(self) -> int:
        d = self._arg(0)
        if not d or len(self.song_blocks) >= MAX_SONG_DATA:
            return 0
        ident, data, size, loaded = struct.unpack("<4I", self.uc.mem_read(d, 16))
        self.song_blocks.append({"id": ident, "data": data, "size": size, "loaded": loaded})
        return 1

    def _api_file_read(self) -> int:
        path, off, buf, n = (self._arg(i) for i in range(4))
        name = self.cstr(path)
        if name not in self.files:
            return -1
        data = self.files[name][off:off + n]
        self.uc.mem_write(buf, data)
        return len(data)

    def _api_file_write(self) -> int:
        path, buf, n = (self._arg(i) for i in range(3))
        name = self.cstr(path)
        if not name.startswith("/"):
            return -1
        self.files[name] = bytes(self.uc.mem_read(buf, n)) if n else b""
        return n

    def _api_midi_receive(self) -> None:
        pk = self._arg(0)
        self.defer(lambda: self.midi(pk))

    def _api_midi_send(self) -> None:
        pk = self._arg(0)

        def send() -> None:
            if not self.fire(Event.MIDI_OUT, pk):
                self.midi_out.append(pk)
        self.defer(send)

    def _api_inst_load(self) -> int:
        path, slot = self.cstr(self._arg(0)), self._arg(1)
        self.inst_ops.append(("load", path, slot))
        p = self._arg(0)
        self.defer(lambda: self.fire(Event.INST_LOAD, self._ptr("fw_songs"), p, slot))
        return 1

    def _api_inst_save(self) -> int:
        path, slot = self.cstr(self._arg(0)), self._arg(1)
        self.inst_ops.append(("save", path, slot))
        p = self._arg(0)
        self.defer(lambda: self.fire(Event.INST_SAVE, self._ptr("fw_songs"), p, slot))
        return 1

    def _api_mod_dest_add(self) -> int:
        engine, name = self._arg(0), self.cstr(self._arg(1))
        if not 0 <= engine < len(STOCK_DESTS):
            return 0
        added = self.dests.setdefault(engine, [])
        index = STOCK_DESTS[engine] + len(added)
        if index >= self._dest_max:
            return 0
        added.append(name)
        return index

    def _api_setting_add(self) -> int:
        s = self._arg(0)
        if not s or len(self.settings) >= MAX_SETTINGS:
            return 0
        label, value, mn, mx, names, changed = struct.unpack("<IIBBxxII", self.uc.mem_read(s, 20))
        entry = {"label": self.cstr(label), "value": value, "min": mn, "max": mx, "names": names,
                 "changed": changed}
        if entry["label"] in self.saved_settings:
            v = self.saved_settings[entry["label"]]
            if mn <= v <= mx:
                self.uc.mem_write(value, bytes([v]))
        self.settings.append(entry)
        return 1

    def _api_menu_open(self) -> None:
        self.menu_opens += 1

    def _api_mod_dest_of(self) -> int:
        return self._arg(1)

    def _api_ram_claim(self) -> int:
        n = self._arg(0)
        end = self.fw.get("FW_SPARE_RAM_END", 0)
        a = (self._ram_next + 7) & ~7
        if not self._ram_next or a + n > end:
            return 0
        self._ram_next = a + n
        return a


# ---- the command line -------------------------------------------------------------------------------------------
def _build(folder: str, target: str) -> Tuple[str, bytes]:
    if not cc.available():
        raise SimError(f"{folder} is a folder: building it needs arm-none-eabi-gcc (or give the .m8x)")
    blob, _info = cc.build_target(cc._sources([folder]), target)
    return os.path.basename(os.path.normpath(folder)) + ".m8x", blob


def _run_audio(sim: "Sim", args) -> None:
    from dirtyloader import audio as au
    for kv in args.set:
        label, _, v = kv.partition("=")
        sim.set_setting(label.strip(), int(v, 0))
    for kv in args.send:
        m = re.fullmatch(r"\s*([1-8])\s*:\s*(dry|mfx|delay|reverb)\s*=\s*([-+0-9.eE]+)\s*", kv)
        if not m:
            raise SimError(f"--send {kv!r}: TRACK:STAGE=LEVEL, as in 1:reverb=0.5")
        sim.set_send(int(m.group(1)) - 1, **{m.group(2): float(m.group(3))})
    if args.tempo:
        sim.tempo(args.tempo)
    try:
        left, right = au.source(args.audio, args.seconds)
    except au.AudioError as e:
        raise SimError(str(e)) from None
    if args.cost:
        sim.measure()
    out_l, out_r = sim.process(left, right, at=args.at, tail=args.tail)
    print(f"audio: {len(left)} frames in at {args.at}, {sim.frames}-frame blocks, {sim.blocks} blocks")
    print("  in:  " + au.summary(left, right))
    print("  out: " + au.summary(out_l, out_r))
    if sim.stock_fx:
        print("  stock effects not emulated (their output is silence): " + ", ".join(sorted(sim.stock_fx)))
    if args.cost:
        block_us = sim.frames / 44100 * 1e6
        for name, c in sim.cost().items():
            print(f"  cost {name}: {c['mean']:.0f} instructions a block (worst {c['worst']}), about "
                  f"{c['us']:.1f} us of {block_us:.0f} ({100 * c['share']:.1f}%)")
    if args.out:
        au.write_wav(args.out, out_l, out_r, bits=args.bits)
        print(f"  wrote {args.out}")


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m dirtyloader.sim",
                                 description="Run built mods (.m8x) on the computer: boot them, open a page, press "
                                             "keys, and show the screen.")
    ap.add_argument("mods", nargs="+", help=".m8x files, or mod folders to build first (in load order)")
    ap.add_argument("--target", "-t", choices=list(TARGETS), help="default: the first mod's firmware (a folder: "
                                                                  "m8-headless)")
    ap.add_argument("--page", help="open this mod's page (its id or title) after the boot")
    ap.add_argument("--keys", default="", help="key chords to press, a frame after each: UP,UP,SHIFT+LEFT")
    ap.add_argument("--touch", default="", help="touches, a frame after each (Model:02 and Model:01): "
                                                "0.5:0.5,0.6:0.5,up (x:y, 0..1, y from the bottom; up lifts)")
    ap.add_argument("--frames", type=int, default=2, help="frames to run at the end (default 2)")
    ap.add_argument("--png", help="write the screen to this PNG")
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--quiet", "-q", action="store_true", help="don't print the screen's text")
    au = ap.add_argument_group("audio", "run a sound through the audio graph after the boot (docs/AUDIO-SDK.md)")
    au.add_argument("--audio", metavar="IN", help="a WAV file (44.1 kHz) or a test signal: sine:440, sine:1000:-6, "
                                                  "square:110, sweep:20:20000, noise:-12, impulse, silence")
    au.add_argument("--at", default="master", help="where it goes in: master (default), track1..track8, mfx, "
                                                   "delay or reverb")
    au.add_argument("--seconds", type=float, default=1.0, help="a test signal's length (default 1)")
    au.add_argument("--tail", type=float, default=0.0, help="seconds of silence after it, for echoes and reverbs")
    au.add_argument("--out", metavar="OUT.wav", help="write the master output to this WAV")
    au.add_argument("--bits", type=int, choices=(16, 24, 32), default=32, help="OUT.wav's format (32: float)")
    au.add_argument("--tempo", type=float, help="set the tempo first (ev_tempo)")
    au.add_argument("--set", action="append", default=[], metavar="LABEL=VALUE",
                    help="change one of a mod's settings first (a number), as the settings page would")
    au.add_argument("--send", action="append", default=[], metavar="TRACK:STAGE=LEVEL",
                    help="a track's level into the harness's mixer: 1:reverb=0.5, 1:dry=0")
    au.add_argument("--cost", action="store_true", help="count the instructions the audio handlers run")
    args = ap.parse_args(argv)
    try:
        if not available():
            raise SimError("the harness needs Unicorn: pip install unicorn")
        blobs = []
        for m in args.mods:
            if os.path.isdir(m):
                blobs.append(_build(m, args.target or "m8-headless"))
            else:
                with open(m, "rb") as f:
                    blobs.append((os.path.basename(m), f.read()))
        target = args.target
        if not target:
            fws = [cc.parse_m8x(b)["fw"] for _n, b in blobs]
            target = next((TARGET_OF_FW.get(fw) for fw in fws if fw), None) or "m8-headless"
        sim = Sim(target)
        for name, b in blobs:
            m = sim.add(b, name)
            where = "ITCM" if m.code_at == m.base else "flash"
            print(f"{name}: {m.id} {m.info['version']} at 0x{m.code_at:08X} ({where}), "
                  f"{len(m.info['subscribe'])} hooks")
        sim.boot()
        sim.frame()
        if args.page:
            sim.open_page(args.page)
            sim.frame()
        sim.keys(args.keys)
        if args.touch:
            sim.touches(args.touch)
        for _ in range(args.frames):
            sim.frame()
        if args.audio:
            _run_audio(sim, args)
        names = {int(e): e.name.lower() for e in Event}
        print("events: " + ", ".join(f"ev_{names.get(e, hex(e))} x{n}" for e, n in sorted(sim.calls.items())))
        if sim.pages:
            print("pages: " + ", ".join(p["mod"] for p in sim.pages) + (f" (open: {sim.page['mod']})" if sim.page
                                                                       else ""))
        for s in sim.settings:
            v, name = sim.setting(s["label"])
            print(f"setting {s['label']} = {name}")
        if sim.midi_out:
            print("midi out: " + " ".join(f"{p:08X}" for p in sim.midi_out))
        if sim.doubles:
            print(f"double precision: {sim.doubles} instructions run by the harness (dirtyloader.sim_f64)")
        if not args.quiet:
            lines = sim.text()
            while lines and not lines[-1].strip():
                lines.pop()
            print("+" + "-" * 40 + "+")
            for line in lines:
                print("|" + line + "|")
            print("+" + "-" * 40 + "+")
        if sim.rects:
            print(f"fw_rect: {sim.rects} rects")
        if args.png:
            sim.screenshot(args.png, args.scale)
            print(f"screen: {args.png}")
        return 0
    except SimFault as e:
        print(f"fault: {e}", file=sys.stderr)
        return 2
    except (SimError, cc.CCError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
