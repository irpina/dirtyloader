"""
Double precision for the PC harness (dirtyloader.sim).

The M8's Cortex-M7 has a double-precision FPU (FPv5-D16, which the SDK builds for), but Unicorn's Cortex-M7 runs
single precision only. Sim.add() finds the double-precision instructions in a mod's code (scan(), a Capstone sweep)
and puts a hook on each, which runs it here, in Python, on the d registers (d0-d15, the pairs of s0-s31), the FPSCR
flags and the memory, and moves the mod on to the next instruction. One inside an IT block (where Unicorn's IT
state is only exact at a refusal), or one the sweep missed, runs when Unicorn refuses it (UC_ERR_INSN_INVALID in
Sim.call()). The VMRS after a double compare runs here too: Unicorn's loses the C flag that the compare set. Python's float is an IEEE 754 double, so the
results are the hardware's in the default modes (round to nearest, no flush to zero, no default NaN), which is
what the firmware runs with.

What runs: VMOV (between d registers, core registers and immediates), VLDR/VSTR, VLDM/VSTM/VPUSH/VPOP of d
registers, VADD, VSUB, VMUL, VNMUL, VDIV, VSQRT, VABS, VNEG, VMLA/VMLS/VNMLA/VNMLS, the fused VFMA/VFMS/VFNMA/VFNMS,
VCMP/VCMPE, every VCVT between f64 and f32 or a 32-bit integer (and the fixed-point forms), VCVTA/N/P/M, VRINTA/N/P/
M/X/Z/R, VMAXNM/VMINNM and VSEL, each in an IT block too. Anything else is reported as before.
"""
from __future__ import annotations

import ctypes
import math
import re
import struct
from fractions import Fraction
from typing import Callable, List, Optional, Tuple

try:
    from unicorn import arm_const as _arm
except ImportError:                                  # pragma: no cover - sim.available() checks
    _arm = None

try:
    from capstone import CS_ARCH_ARM, CS_MODE_MCLASS, CS_MODE_THUMB, Cs
    _CS = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)
except ImportError:                                  # pragma: no cover - CI installs capstone
    _CS = None


def available() -> bool:
    """Is Capstone installed (it decodes the instructions)?"""
    return _CS is not None


class Unsupported(Exception):
    """A double-precision instruction this module doesn't run (the message says which)."""


# ---- bits -----------------------------------------------------------------------------------------------------
def _d(bits: int) -> float:
    return struct.unpack("<d", struct.pack("<Q", bits & 0xFFFFFFFFFFFFFFFF))[0]


def _bits(x: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", x))[0]


def _f32_bits(x: float) -> int:
    return struct.unpack("<I", struct.pack("<f", ctypes.c_float(x).value))[0]


def _from_f32(bits: int) -> float:
    return struct.unpack("<f", struct.pack("<I", bits & 0xFFFFFFFF))[0]


def _vfp_expand_imm(imm8: int) -> float:
    """VFPExpandImm for a double: the 8-bit immediate of VMOV.F64 dd, #imm."""
    sign = (imm8 >> 7) & 1
    b = (imm8 >> 6) & 1
    exp = ((b ^ 1) << 10) | ((0xFF if b else 0) << 2) | ((imm8 >> 4) & 3)
    frac = (imm8 & 0xF) << 48
    return _d((sign << 63) | (exp << 52) | frac)


# ---- arithmetic as the FPU does it ------------------------------------------------------------------------------
def _exact(a: float) -> Fraction:
    return Fraction(a)


def _round(f: Fraction) -> float:
    """A rational to the nearest double (ties to even), with overflow to infinity."""
    try:
        return float(f)
    except OverflowError:
        return math.inf if f > 0 else -math.inf


def _special(*xs: float) -> bool:
    return any(math.isnan(x) or math.isinf(x) for x in xs)


def _add(a: float, b: float) -> float:
    if _special(a, b):
        return a + b if not (math.isinf(a) and math.isinf(b) and a != b) else math.nan
    r = _round(_exact(a) + _exact(b))
    if r == 0 and a == 0 and b == 0:
        return a if math.copysign(1, a) == math.copysign(1, b) else 0.0
    return r


def _mul(a: float, b: float) -> float:
    if _special(a, b):
        if (math.isinf(a) and b == 0) or (math.isinf(b) and a == 0):
            return math.nan
        return a * b
    r = _round(_exact(a) * _exact(b))
    if r == 0:
        return math.copysign(0.0, math.copysign(1, a) * math.copysign(1, b))
    return r


def _div(a: float, b: float) -> float:
    if math.isnan(a) or math.isnan(b):
        return math.nan
    if b == 0:
        if a == 0:
            return math.nan
        return math.copysign(math.inf, math.copysign(1, a) * math.copysign(1, b))
    if math.isinf(a) and math.isinf(b):
        return math.nan
    if math.isinf(a) or math.isinf(b):
        return a / b
    r = _round(_exact(a) / _exact(b))
    if r == 0:
        return math.copysign(0.0, math.copysign(1, a) * math.copysign(1, b))
    return r


def _fma(a: float, b: float, c: float) -> float:
    """a * b + c with one rounding."""
    if _special(a, b, c):
        return _add(_mul(a, b), c)
    prod = _exact(a) * _exact(b)
    r = _round(prod + _exact(c))
    if r == 0:
        sp = math.copysign(1, a) * math.copysign(1, b)
        if prod == 0 and c == 0:
            return c if math.copysign(1, c) == sp else 0.0
        return 0.0
    return r


def _sqrt(a: float) -> float:
    if math.isnan(a) or a < 0:
        return math.nan if not (a == 0) else a
    return math.sqrt(a)                               # correctly rounded in IEEE 754


def _neg(a: float) -> float:
    return _d(_bits(a) ^ (1 << 63))


def _abs(a: float) -> float:
    return _d(_bits(a) & ~(1 << 63))


def _cmp_flags(a: float, b: float) -> int:
    """VCMP's N Z C V for FPSCR[31:28]."""
    if math.isnan(a) or math.isnan(b):
        return 0b0011
    if a == b:
        return 0b0110
    return 0b1000 if a < b else 0b0010


def _round_int(x: float, mode: str) -> float:
    """x rounded to an integer value: 'n' nearest even, 'a' nearest away, 'p' up, 'm' down, 'z' toward zero."""
    if _special(x) or x == 0:
        return x
    if mode == "n":
        r = float(round(x))                           # Python rounds ties to even
    elif mode == "a":
        r = math.floor(abs(x) + 0.5) * (1 if x > 0 else -1)
        r = float(r)
    elif mode == "p":
        r = float(math.ceil(x))
    elif mode == "m":
        r = float(math.floor(x))
    else:
        r = float(math.trunc(x))
    return math.copysign(r, x) if r == 0 else r


def _to_int(x: float, signed: bool, mode: str) -> int:
    """VCVT to a 32-bit integer: rounded, then saturated; NaN is 0."""
    if math.isnan(x):
        return 0
    lo, hi = (-(1 << 31), (1 << 31) - 1) if signed else (0, (1 << 32) - 1)
    if math.isinf(x):
        v = hi if x > 0 else lo
    else:
        v = int(_round_int(x, mode))
        v = max(lo, min(hi, v))
    return v & 0xFFFFFFFF


def _maxnm(a: float, b: float, want_max: bool) -> float:
    if math.isnan(a) and not math.isnan(b):
        return b
    if math.isnan(b) and not math.isnan(a):
        return a
    if math.isnan(a):
        return math.nan
    if a == b == 0:                                   # +0 > -0
        neg_a = math.copysign(1, a) < 0
        neg_b = math.copysign(1, b) < 0
        if want_max:
            return a if not neg_a else b
        return a if neg_a else b
    return max(a, b) if want_max else min(a, b)


_COND = {"eq": lambda n, z, c, v: z, "ne": lambda n, z, c, v: not z, "hs": lambda n, z, c, v: c,
         "cs": lambda n, z, c, v: c, "lo": lambda n, z, c, v: not c, "cc": lambda n, z, c, v: not c,
         "mi": lambda n, z, c, v: n, "pl": lambda n, z, c, v: not n, "vs": lambda n, z, c, v: v,
         "vc": lambda n, z, c, v: not v, "hi": lambda n, z, c, v: c and not z,
         "ls": lambda n, z, c, v: not c or z, "ge": lambda n, z, c, v: n == v,
         "lt": lambda n, z, c, v: n != v, "gt": lambda n, z, c, v: not z and n == v,
         "le": lambda n, z, c, v: z or n != v, "al": lambda n, z, c, v: True}
_COND_CODES = ["eq", "ne", "hs", "lo", "mi", "pl", "vs", "vc", "hi", "ls", "ge", "lt", "gt", "le", "al", "al"]


def _passes(cond: str, flags: int) -> bool:
    n, z, c, v = (flags >> 3) & 1, (flags >> 2) & 1, (flags >> 1) & 1, flags & 1
    return bool(_COND[cond](n, z, c, v))


# ---- the machine's state ----------------------------------------------------------------------------------------
class _State:
    def __init__(self, uc):
        self.uc = uc
        self._s = [getattr(_arm, f"UC_ARM_REG_S{i}") for i in range(32)]
        self._r = [getattr(_arm, f"UC_ARM_REG_R{i}") for i in range(13)] + [
            _arm.UC_ARM_REG_SP, _arm.UC_ARM_REG_LR, _arm.UC_ARM_REG_PC]

    def s(self, n: int) -> int:
        return self.uc.reg_read(self._s[n]) & 0xFFFFFFFF

    def set_s(self, n: int, v: int) -> None:
        self.uc.reg_write(self._s[n], v & 0xFFFFFFFF)

    def d(self, n: int) -> float:
        return _d(self.dbits(n))

    def dbits(self, n: int) -> int:
        if n > 15:
            raise Unsupported(f"d{n}: the M8's FPU (FPv5-D16) has d0-d15 only")
        return self.s(2 * n) | (self.s(2 * n + 1) << 32)

    def set_d(self, n: int, x: float) -> None:
        self.set_dbits(n, _bits(x))

    def set_dbits(self, n: int, v: int) -> None:
        if n > 15:
            raise Unsupported(f"d{n}: the M8's FPU (FPv5-D16) has d0-d15 only")
        self.set_s(2 * n, v & 0xFFFFFFFF)
        self.set_s(2 * n + 1, (v >> 32) & 0xFFFFFFFF)

    def r(self, n: int) -> int:
        return self.uc.reg_read(self._r[n]) & 0xFFFFFFFF

    def set_r(self, n: int, v: int) -> None:
        if n == 15:
            raise Unsupported("a double-precision move into pc")
        self.uc.reg_write(self._r[n], v & 0xFFFFFFFF)

    def fpscr(self) -> int:
        return self.uc.reg_read(_arm.UC_ARM_REG_FPSCR) & 0xFFFFFFFF

    def set_fpscr_flags(self, nzcv: int) -> None:
        v = (self.fpscr() & 0x0FFFFFFF) | (nzcv << 28)
        self.uc.reg_write(_arm.UC_ARM_REG_FPSCR, v)

    def rmode(self) -> str:
        return "npmz"[(self.fpscr() >> 22) & 3]       # FPSCR.RMode: nearest, plus, minus, zero

    def set_nzcv(self, nzcv: int) -> None:
        self.uc.reg_write(_arm.UC_ARM_REG_APSR_NZCV, (nzcv & 0xF) << 28)

    def xpsr(self) -> int:
        return self.uc.reg_read(_arm.UC_ARM_REG_XPSR) & 0xFFFFFFFF

    def set_xpsr(self, v: int) -> None:
        self.uc.reg_write(_arm.UC_ARM_REG_XPSR, v & 0xFFFFFFFF)

    def read(self, addr: int, n: int) -> bytes:
        return bytes(self.uc.mem_read(addr, n))

    def write(self, addr: int, data: bytes) -> None:
        self.uc.mem_write(addr, data)


_REG = re.compile(r"^([rsd])(\d+)$")
_ALIASES = {"sb": 9, "sl": 10, "fp": 11, "ip": 12, "sp": 13, "lr": 14, "pc": 15}


def _reg(tok: str) -> Tuple[str, int]:
    tok = tok.strip().lower()
    if tok in _ALIASES:
        return "r", _ALIASES[tok]
    m = _REG.match(tok)
    if not m:
        raise Unsupported(f"operand {tok!r}")
    return m.group(1), int(m.group(2))


def _split_ops(op_str: str) -> List[str]:
    """Top-level comma split (brackets and braces kept whole)."""
    out, depth, cur = [], 0, ""
    for ch in op_str:
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def _imm(tok: str) -> int:
    tok = tok.strip().lstrip("#")
    return int(tok, 0)


def _addr(st: _State, mem: str, pc: int, size: int) -> Tuple[int, int, Optional[int]]:
    """[rn], [rn, #imm] or [pc, #imm]: (address, base register, None)."""
    inner = mem.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        raise Unsupported(f"address {mem!r}")
    parts = [p.strip() for p in inner[1:-1].split(",")]
    _k, rn = _reg(parts[0])
    off = _imm(parts[1]) if len(parts) > 1 else 0
    base = ((pc + 4) & ~3) if rn == 15 else st.r(rn)
    return (base + off) & 0xFFFFFFFF, rn, None


def _reglist(tok: str) -> List[int]:
    tok = tok.strip()
    if not (tok.startswith("{") and tok.endswith("}")):
        raise Unsupported(f"register list {tok!r}")
    regs: List[int] = []
    for part in tok[1:-1].split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            ka, na = _reg(a)
            _kb, nb = _reg(b)
            if ka != "d":
                raise Unsupported(f"register list {tok!r}")
            regs += list(range(na, nb + 1))
        else:
            k, n = _reg(part)
            if k != "d":
                raise Unsupported(f"register list {tok!r}")
            regs.append(n)
    return regs


# ---- the IT block -----------------------------------------------------------------------------------------------
def _itstate(xpsr: int) -> int:
    return ((xpsr >> 8) & 0xFC) | ((xpsr >> 25) & 3)


def _with_itstate(xpsr: int, it: int) -> int:
    xpsr &= ~((0x3F << 10) | (3 << 25))
    return xpsr | ((it & 0xFC) << 8) | ((it & 3) << 25)


def _it_advance(it: int) -> int:
    if it & 7 == 0:
        return 0
    return (it & 0xE0) | ((it << 1) & 0x1F)


# ---- one instruction ------------------------------------------------------------------------------------------
def decode(code: bytes, pc: int):
    """The Capstone instruction at pc, or None."""
    if _CS is None:
        return None
    for i in _CS.disasm(code, pc, 1):
        return i
    return None


def scan(code: bytes, addr: int) -> List[int]:
    """The addresses of the double-precision instructions in a stretch of Thumb code, by a linear sweep (data in it
    is skipped; an instruction the sweep misses is still caught when Unicorn refuses it)."""
    if _CS is None:
        return []
    cs = Cs(CS_ARCH_ARM, CS_MODE_THUMB | CS_MODE_MCLASS)
    cs.skipdata = True
    out, in_it, f64_cmp = [], 0, False
    for i in cs.disasm(code, addr):
        m = i.mnemonic
        if m.startswith("vcmp"):
            f64_cmp = ".f64" in m                     # VMRS runs here only after a double compare (a float
        if in_it:                                     # one's is Unicorn's, and a hook on each would be slow)
            in_it -= 1                                # inside an IT block: left to the refusal (Unicorn checks
            continue                                  # the condition, and its IT state is only exact there)
        if re.fullmatch(r"it[te]{0,3}", m):
            in_it = len(m) - 1
            continue
        if m.startswith("v") and (is_double(i) or (m.startswith("vmrs") and f64_cmp)):
            out.append(i.address)
    return out


def is_double(insn) -> bool:
    """Does this instruction use double precision (a .f64 type or a d register)?"""
    return ".f64" in insn.mnemonic or bool(re.search(r"\bd\d+\b", insn.op_str))


def step(uc, pc: int) -> Optional[int]:
    """Run the double-precision instruction at pc. Returns its size (the caller goes on at pc + size), or None if
    it isn't one (the fault stands). Raises Unsupported for one this module doesn't run."""
    code = bytes(uc.mem_read(pc, 4))
    insn = decode(code, pc)
    if insn is None or not (is_double(insn) or insn.mnemonic.startswith("vmrs")):
        return None
    st = _State(uc)
    xpsr = st.xpsr()
    it = _itstate(xpsr)
    in_it = it & 0xF != 0
    if in_it:
        cond = _COND_CODES[(it >> 4) & 0xF]
        run = _passes(cond, xpsr >> 28)
    else:
        run = True
    if run:
        _execute(st, insn, pc)
    if in_it:
        st.set_xpsr(_with_itstate(st.xpsr(), _it_advance(it)))
    return insn.size


def _strip_cond(mnemonic: str) -> Tuple[str, List[str]]:
    """'vaddgt.f64' -> ('vadd', ['f64']); the condition comes from the IT block, not the mnemonic."""
    parts = mnemonic.lower().split(".")
    base, types = parts[0], parts[1:]
    for c in list(_COND) + ["cs", "cc"]:
        if base.endswith(c) and base[:-len(c)] in _BASES:
            base = base[:-len(c)]
            break
    return base, types


_BASES = {"vmrs", "vmov", "vldr", "vstr", "vldmia", "vldmdb", "vstmia", "vstmdb", "vldm", "vstm", "vpush", "vpop",
          "vadd", "vsub", "vmul", "vnmul", "vdiv", "vsqrt", "vabs", "vneg", "vmla", "vmls", "vnmla", "vnmls",
          "vfma", "vfms", "vfnma", "vfnms", "vcmp", "vcmpe", "vcvt", "vcvtr", "vcvta", "vcvtn", "vcvtp",
          "vcvtm", "vrinta", "vrintn", "vrintp", "vrintm", "vrintx", "vrintz", "vrintr", "vmaxnm", "vminnm",
          "vseleq", "vselge", "vselgt", "vselvs"}


def _execute(st: _State, insn, pc: int) -> None:
    base, types = _strip_cond(insn.mnemonic)
    ops = _split_ops(insn.op_str)
    word = int.from_bytes(insn.bytes[:4].ljust(4, b"\0"), "little")
    hw = ((word & 0xFFFF) << 16) | (word >> 16)       # the two halfwords as the ARM ARM writes T32

    def dreg(i: int) -> int:
        k, n = _reg(ops[i])
        if k != "d":
            raise Unsupported(f"{insn.mnemonic} {insn.op_str}")
        return n

    def dval(i: int) -> float:
        return st.d(dreg(i))

    if base == "vmrs":                                 # after a compare run here, Unicorn's own VMRS can lose
        dst = ops[0].strip().lower()                   # the flags, so it runs here too
        if ops[1].strip().lower() != "fpscr":
            raise Unsupported(f"{insn.mnemonic} {insn.op_str}")
        if dst == "apsr_nzcv":
            st.set_nzcv(st.fpscr() >> 28)
        else:
            st.set_r(_reg(dst)[1], st.fpscr())
        return

    if base == "vmov":
        kinds = [_reg(o)[0] if not o.startswith("#") else "#" for o in ops]
        if kinds == ["d", "d"]:
            st.set_dbits(dreg(0), st.dbits(dreg(1)))
        elif kinds == ["d", "#"]:
            imm8 = ((hw >> 12) & 0xF0) | (hw & 0xF)   # imm4H at [19:16], imm4L at [3:0]
            st.set_d(dreg(0), _vfp_expand_imm(imm8))
        elif kinds == ["d", "r", "r"]:
            lo, hi = st.r(_reg(ops[1])[1]), st.r(_reg(ops[2])[1])
            st.set_dbits(dreg(0), lo | (hi << 32))
        elif kinds == ["r", "r", "d"]:
            v = st.dbits(dreg(2))
            st.set_r(_reg(ops[0])[1], v & 0xFFFFFFFF)
            st.set_r(_reg(ops[1])[1], v >> 32)
        else:
            m = re.match(r"^d(\d+)\[([01])\]$", ops[0].strip()) or re.match(r"^d(\d+)\[([01])\]$", ops[-1].strip())
            if m and len(ops) == 2:                    # vmov.32 d0[1], r1 / vmov.32 r1, d0[1]
                n, half = int(m.group(1)), int(m.group(2))
                if ops[0].strip().startswith("d"):
                    st.set_s(2 * n + half, st.r(_reg(ops[1])[1]))
                else:
                    st.set_r(_reg(ops[0])[1], st.s(2 * n + half))
            else:
                raise Unsupported(f"{insn.mnemonic} {insn.op_str}")
        return

    if base in ("vldr", "vstr"):
        n = dreg(0)
        addr, _rn, _ = _addr(st, ops[1], pc, 8)
        if base == "vldr":
            lo, hi = struct.unpack("<II", st.read(addr, 8))
            st.set_dbits(n, lo | (hi << 32))
        else:
            v = st.dbits(n)
            st.write(addr, struct.pack("<II", v & 0xFFFFFFFF, v >> 32))
        return

    if base in ("vpush", "vpop", "vldmia", "vldmdb", "vstmia", "vstmdb", "vldm", "vstm"):
        if base in ("vpush", "vpop"):
            rn, wb, regs = 13, True, _reglist(ops[0])
            kind = "stmdb" if base == "vpush" else "ldmia"
        else:
            first = ops[0].strip()
            wb = first.endswith("!")
            rn = _reg(first.rstrip("!"))[1]
            regs = _reglist(ops[1])
            kind = base[1:].replace("vldm", "ldm")
            kind = {"ldm": "ldmia", "stm": "stmia"}.get(kind, kind)
        start = st.r(rn)
        size = 8 * len(regs)
        addr = start - size if kind.endswith("db") else start
        for i, d in enumerate(regs):
            a = addr + 8 * i
            if kind.startswith("ld"):
                lo, hi = struct.unpack("<II", st.read(a, 8))
                st.set_dbits(d, lo | (hi << 32))
            else:
                v = st.dbits(d)
                st.write(a, struct.pack("<II", v & 0xFFFFFFFF, v >> 32))
        if wb:
            st.set_r(rn, start - size if kind.endswith("db") else start + size)
        return

    two = {"vadd": _add, "vsub": lambda a, b: _add(a, _neg(b)), "vmul": _mul, "vdiv": _div,
           "vnmul": lambda a, b: _neg(_mul(a, b))}
    if base in two and types == ["f64"]:
        st.set_d(dreg(0), two[base](dval(1), dval(2)))
        return

    one = {"vsqrt": _sqrt, "vabs": _abs, "vneg": _neg}
    if base in one and types == ["f64"]:
        st.set_d(dreg(0), one[base](dval(1)))
        return

    if base in ("vmla", "vmls", "vnmla", "vnmls") and types == ["f64"]:
        d, a, b = dreg(0), dval(1), dval(2)
        acc = st.d(d)
        prod = _mul(a, b)                             # rounded, then the add rounded again (not fused)
        if base == "vmla":
            r = _add(acc, prod)
        elif base == "vmls":
            r = _add(acc, _neg(prod))
        elif base == "vnmla":
            r = _add(_neg(acc), _neg(prod))
        else:
            r = _add(_neg(acc), prod)
        st.set_d(d, r)
        return

    if base in ("vfma", "vfms", "vfnma", "vfnms") and types == ["f64"]:
        d, a, b = dreg(0), dval(1), dval(2)
        acc = st.d(d)
        if base == "vfma":
            r = _fma(a, b, acc)
        elif base == "vfms":
            r = _fma(_neg(a), b, acc)
        elif base == "vfnma":
            r = _fma(_neg(a), b, _neg(acc))
        else:
            r = _fma(a, b, _neg(acc))
        st.set_d(d, r)
        return

    if base in ("vcmp", "vcmpe") and types == ["f64"]:
        a = dval(0)
        b = 0.0 if ops[1].strip().startswith("#") else dval(1)
        st.set_fpscr_flags(_cmp_flags(a, b))
        return

    if base in ("vrinta", "vrintn", "vrintp", "vrintm", "vrintx", "vrintz", "vrintr") and types[-1] == "f64":
        mode = base[-1]
        if mode in "xr":
            mode = st.rmode()
        st.set_d(dreg(0), _round_int(dval(1), mode))
        return

    if base in ("vmaxnm", "vminnm") and types == ["f64"]:
        st.set_d(dreg(0), _maxnm(dval(1), dval(2), base == "vmaxnm"))
        return

    if base.startswith("vsel") and types == ["f64"]:
        cond = base[4:]
        st.set_dbits(dreg(0), st.dbits(dreg(1) if _passes(cond, st.xpsr() >> 28) else dreg(2)))
        return

    if base.startswith("vcvt"):
        _convert(st, insn, base, types, ops, dreg)
        return

    raise Unsupported(f"{insn.mnemonic} {insn.op_str}")


def _convert(st: _State, insn, base: str, types: List[str], ops: List[str], dreg: Callable[[int], int]) -> None:
    what = f"{insn.mnemonic} {insn.op_str}"
    if len(types) != 2:
        raise Unsupported(what)
    to, frm = types
    k0, n0 = _reg(ops[0])
    k1, n1 = _reg(ops[1]) if not ops[1].startswith("#") else ("#", 0)
    mode = {"vcvt": "z", "vcvtr": st.rmode(), "vcvta": "a", "vcvtn": "n", "vcvtp": "p", "vcvtm": "m"}[base]
    if len(ops) == 3 and k0 == k1 and n0 == n1:       # fixed point: vcvt.s32.f64 d0, d0, #16 (in place)
        fbits = _imm(ops[2])
        size = int(re.sub(r"\D", "", to if to != "f64" else frm) or 32)
        signed = (to if to != "f64" else frm)[0] == "s"
        if to == "f64":                                # fixed -> double: the low bits of d as an integer
            raw = st.dbits(n0) & ((1 << size) - 1)
            if signed and raw >> (size - 1):
                raw -= 1 << size
            st.set_d(n0, _round(Fraction(raw, 1 << fbits)))
        else:                                          # double -> fixed, toward zero, saturated
            x = st.d(n0)
            lo, hi = (-(1 << (size - 1)), (1 << (size - 1)) - 1) if signed else (0, (1 << size) - 1)
            if math.isnan(x):
                v = 0
            elif math.isinf(x):
                v = hi if x > 0 else lo
            else:
                v = max(lo, min(hi, math.trunc(x * (1 << fbits))))
            v &= (1 << size) - 1
            if signed and v >> (size - 1):
                v |= ((1 << 64) - 1) ^ ((1 << size) - 1)     # sign-extended to 64 bits, as the FPU writes it
            st.set_dbits(n0, v)
        return
    if len(ops) != 2:
        raise Unsupported(what)
    if to == "f64" and frm == "f32" and k0 == "d" and k1 == "s":
        st.set_d(n0, _from_f32(st.s(n1)))
    elif to == "f32" and frm == "f64" and k0 == "s" and k1 == "d":
        x = st.d(n1)
        st.set_s(n0, _f32_bits(x) if not math.isnan(x) else (0x7FC00000 | ((st.dbits(n1) >> 63) << 31)
                                                              | ((st.dbits(n1) >> 29) & 0x3FFFFF)))
    elif to == "f64" and frm in ("s32", "u32") and k0 == "d" and k1 == "s":
        v = st.s(n1)
        if frm == "s32" and v >> 31:
            v -= 1 << 32
        st.set_d(n0, float(v))
    elif to in ("s32", "u32") and frm == "f64" and k0 == "s" and k1 == "d":
        st.set_s(n0, _to_int(st.d(n1), to == "s32", mode))
    else:
        raise Unsupported(what)
