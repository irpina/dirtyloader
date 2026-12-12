"""
Audio on the computer, for testing audio mods in the PC harness (dirtyloader.sim): WAV files in and out, test
signals, and measurements. Stdlib only (no numpy): a signal is a list of floats at 44.1 kHz, full scale +-1.0, and
a stereo signal is a pair of them.

    from dirtyloader import audio
    l, r = audio.read_wav("drums.wav")             # 16, 24 or 32-bit PCM, or 32-bit float; mono or stereo
    tone = audio.signal("sine:1000", seconds=1)    # see SIGNALS
    audio.write_wav("out.wav", l, r)               # 32-bit float (bits=16 or 24 for PCM)
    audio.peak(l), audio.rms_db(l), audio.tone_db(l, 1000.0)

The M8 runs at 44,100 Hz; a WAV at another rate is refused (resample it first) rather than played at the wrong
pitch.
"""
from __future__ import annotations

import math
import random
import struct
from typing import List, Optional, Sequence, Tuple

RATE = 44100
Stereo = Tuple[List[float], List[float]]


class AudioError(ValueError):
    pass


# ---- WAV --------------------------------------------------------------------------------------------------------
def read_wav(path: str, rate: int = RATE) -> Stereo:
    """A WAV file as (left, right) floats; a mono file gives the same list twice."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise AudioError(f"{path}: not a WAV file")
    fmt = None
    pcm = None
    pos = 12
    while pos + 8 <= len(data):
        cid, size = data[pos:pos + 4], struct.unpack_from("<I", data, pos + 4)[0]
        body = data[pos + 8:pos + 8 + size]
        if cid == b"fmt ":
            tag, ch, sr, _br, _ba, bits = struct.unpack_from("<HHIIHH", body)
            if tag == 0xFFFE and len(body) >= 26:                 # WAVE_FORMAT_EXTENSIBLE: the real tag
                tag = struct.unpack_from("<H", body, 24)[0]
            fmt = (tag, ch, sr, bits)
        elif cid == b"data":
            pcm = body
        pos += 8 + size + (size & 1)
    if fmt is None or pcm is None:
        raise AudioError(f"{path}: no fmt or data chunk")
    tag, ch, sr, bits = fmt
    if sr != rate:
        raise AudioError(f"{path}: {sr} Hz; the M8 runs at {rate} Hz (resample it first)")
    if ch not in (1, 2):
        raise AudioError(f"{path}: {ch} channels (mono or stereo only)")
    width = bits // 8
    n = len(pcm) // (width * ch)
    if tag == 3 and bits == 32:
        vals = list(struct.unpack_from(f"<{n * ch}f", pcm))
    elif tag == 1 and bits == 16:
        vals = [v / 32768.0 for v in struct.unpack_from(f"<{n * ch}h", pcm)]
    elif tag == 1 and bits == 32:
        vals = [v / 2147483648.0 for v in struct.unpack_from(f"<{n * ch}i", pcm)]
    elif tag == 1 and bits == 24:
        vals = []
        for i in range(n * ch):
            b = pcm[3 * i:3 * i + 3]
            v = b[0] | b[1] << 8 | b[2] << 16
            vals.append((v - (1 << 24) if v & 0x800000 else v) / 8388608.0)
    else:
        raise AudioError(f"{path}: format {tag}, {bits} bits (16/24/32-bit PCM or 32-bit float)")
    if ch == 1:
        return vals, list(vals)
    return vals[0::2], vals[1::2]


def write_wav(path: str, left: Sequence[float], right: Optional[Sequence[float]] = None, bits: int = 32,
              rate: int = RATE) -> None:
    """Write a WAV: bits=32 is float (nothing clipped), 16 or 24 is PCM (clipped to full scale). Mono when right is
    None."""
    ch = 1 if right is None else 2
    n = len(left)
    if right is not None and len(right) != n:
        raise AudioError("left and right differ in length")
    inter = list(left) if ch == 1 else [v for pair in zip(left, right) for v in pair]
    if bits == 32:
        tag, body = 3, struct.pack(f"<{len(inter)}f", *inter)
    elif bits == 16:
        tag = 1
        body = struct.pack(f"<{len(inter)}h", *[max(-32768, min(32767, round(v * 32768.0))) for v in inter])
    elif bits == 24:
        tag = 1
        out = bytearray()
        for v in inter:
            q = max(-8388608, min(8388607, round(v * 8388608.0))) & 0xFFFFFF
            out += bytes((q & 0xFF, q >> 8 & 0xFF, q >> 16))
        body = bytes(out)
    else:
        raise AudioError("bits: 16, 24 or 32 (float)")
    fmt = struct.pack("<HHIIHH", tag, ch, rate, rate * ch * bits // 8, ch * bits // 8, bits)
    riff = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(body)) + body
    with open(path, "wb") as f:
        f.write(b"RIFF" + struct.pack("<I", len(riff)) + riff)


# ---- test signals -----------------------------------------------------------------------------------------------
SIGNALS = {
    "sine:HZ[:DB]": "a sine at HZ (default -12 dBFS)",
    "sweep:FROM:TO[:DB]": "an exponential sine sweep",
    "noise[:DB]": "white noise (seeded: the same every run)",
    "impulse[:DB]": "one sample at the start, then silence (an impulse response)",
    "square:HZ[:DB]": "a naive square wave",
    "silence": "zeros",
}


def db_to_gain(db: float) -> float:
    return 10.0 ** (db / 20.0)


def signal(spec: str, seconds: float = 1.0, rate: int = RATE) -> List[float]:
    """A test signal by name (SIGNALS): 'sine:440', 'sine:100:-6', 'sweep:20:20000', 'noise:-20', 'impulse'."""
    parts = spec.split(":")
    kind, args = parts[0].lower(), parts[1:]
    n = int(round(seconds * rate))

    def num(i: int, default: float) -> float:
        try:
            return float(args[i]) if len(args) > i and args[i] != "" else default
        except ValueError:
            raise AudioError(f"{spec!r}: {args[i]!r} isn't a number") from None

    if kind == "sine":
        hz, g = num(0, 1000.0), db_to_gain(num(1, -12.0))
        return [g * math.sin(2 * math.pi * hz * i / rate) for i in range(n)]
    if kind == "square":
        hz, g = num(0, 100.0), db_to_gain(num(1, -12.0))
        return [g if (i * hz / rate) % 1.0 < 0.5 else -g for i in range(n)]
    if kind == "sweep":
        f0, f1, g = num(0, 20.0), num(1, 20000.0), db_to_gain(num(2, -12.0))
        k = math.log(f1 / f0)
        T = max(n, 1) / rate
        return [g * math.sin(2 * math.pi * f0 * T / k * (math.exp(k * i / rate / T) - 1.0)) for i in range(n)]
    if kind == "noise":
        g = db_to_gain(num(0, -12.0))
        rng = random.Random(1)
        return [g * (rng.random() * 2.0 - 1.0) for _ in range(n)]
    if kind == "impulse":
        g = db_to_gain(num(0, 0.0))
        return [g] + [0.0] * (n - 1) if n else []
    if kind == "silence":
        return [0.0] * n
    raise AudioError(f"unknown signal {spec!r}: " + ", ".join(SIGNALS))


def source(spec: str, seconds: float = 1.0) -> Stereo:
    """A WAV file's path, or a signal() name, as a stereo pair (a signal is the same on both sides)."""
    if spec.lower().endswith(".wav"):
        return read_wav(spec)
    s = signal(spec, seconds)
    return s, list(s)


# ---- measurements -----------------------------------------------------------------------------------------------
def peak(x: Sequence[float]) -> float:
    return max((abs(v) for v in x), default=0.0)


def rms(x: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in x) / len(x)) if x else 0.0


def to_db(g: float) -> float:
    return 20.0 * math.log10(g) if g > 1e-12 else -240.0


def rms_db(x: Sequence[float]) -> float:
    return to_db(rms(x))


def tone_db(x: Sequence[float], hz: float, rate: int = RATE) -> float:
    """The level of one frequency in x, in dB re a full-scale sine (Goertzel over a Hann window): a sine at -12 dBFS
    reads about -12."""
    n = len(x)
    if n < 2:
        return -240.0
    w = 2 * math.pi * hz / rate
    c = 2 * math.cos(w)
    s1 = s2 = 0.0
    for i, v in enumerate(x):
        h = 0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1))
        s0 = v * h + c * s1 - s2
        s2, s1 = s1, s0
    power = s1 * s1 + s2 * s2 - c * s1 * s2
    amp = 2.0 * math.sqrt(max(power, 0.0)) / (n * 0.5)               # the Hann window's gain is 0.5
    return to_db(amp)


def first_above(x: Sequence[float], threshold: float, start: int = 0) -> int:
    """The index of the first sample at or past `threshold` (absolute) from `start`, or -1."""
    for i in range(start, len(x)):
        if abs(x[i]) >= threshold:
            return i
    return -1


def summary(left: Sequence[float], right: Sequence[float]) -> str:
    return (f"peak {to_db(max(peak(left), peak(right))):.1f} dBFS, rms L {rms_db(left):.1f} R {rms_db(right):.1f} dB"
            f", {len(left) / RATE:.3f} s")
