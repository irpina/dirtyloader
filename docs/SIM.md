[dirtyloader](../README.md) › [docs](README.md) › SIM

# Running mods on the computer

`python -m dirtyloader.sim` runs a built mod without an M8 or a Teensy. The mod's own Thumb code runs in
[Unicorn](https://www.unicorn-engine.org/) (an Arm emulator); core's API and the few firmware routines mods draw
with are faked in Python. It needs no Dirtywave file, so it runs in CI (`tests/test_sim.py`).

It is for the edit, build, look loop: a page that draws the wrong thing, a key that isn't handled, a null pointer, a
loop that never returns. It doesn't replace the M8: nothing in the firmware runs, so the song, the sound and the
timing aren't real (below).

```bash
pip install unicorn                       # once (CI pins unicorn==2.1.1)
python -m dirtyloader.cc build examples/hello
python -m dirtyloader.sim build/mods/m8-headless/hello.m8x --page hello --keys UP,UP,SHIFT+DOWN --png hello.png
python -m dirtyloader.sim examples/hello --page hello      # a folder is built first (headless unless --target)
```

It loads the mods in the order given (as `active.txt`), boots them (`ev_card_ready`, `ev_boot`), runs a frame,
opens `--page` (a mod id or page title, as RIGHT on the MODS page does), presses each `--keys` chord with a frame
after it, and prints the events that ran, the pages, the settings, any MIDI out and the 40 x 24 text grid.
`--png` writes the screen. A fault prints `fault: ...` and exits 2.

The firmware comes from the mod's `DL_FW` (`--target m8-headless`, `m8-model02` or `m8-model02-664` to choose;
Model:01 isn't supported yet).

## From Python

```python
from dirtyloader.sim import Sim

sim = Sim.load(["build/mods/m8-headless/hello.m8x"])
sim.boot()
sim.open_page("hello")
sim.keys("UP,UP")                    # ev_key, then the page's key(); a frame after each
assert "COUNT          2" in "\n".join(sim.text())
sim.set_setting("HELLO WORD", 1)     # as the Mod Menu does: the byte, then changed()
sim.millis = 61_000                  # fw_millis only moves when the harness moves it
sim.play(); sim.frame()
sim.screenshot("hello.png")
```

| | |
|---|---|
| `boot()`, `frame(ms)`, `run(ms)`, `tick(n)` | the boot events; one UI frame (`fw_millis` on, `ev_tick`, `ev_draw`, the page's `draw`) |
| `key("SHIFT+UP")`, `keys("UP,DOWN")` | a chord: `ev_key` first, then the open page, OPT closes it; returns whether something took it |
| `open_page(id)`, `page`, `pages` | the pages mods added with `page_add` |
| `play()`, `stop()`, `tempo(bpm)`, `midi(packet)`, `audio_out(l, r)` | raise those events with the arguments core passes |
| `render(...)`, `process(left, right, at=...)`, `measure()`, `cost()` | the audio graph: a block, or a whole signal, through every audio stage ([AUDIO-SDK.md](AUDIO-SDK.md#5-checking-it-on-the-computer)) |
| `song_save(path)`, `song_load(path)` | the song events, and each mod's `song_data` saved and put back (`loaded(n)`) |
| `settings`, `setting(label)`, `set_setting(label, v)`, `saved_settings` | the Mod Menu; `saved_settings` is `settings.txt` |
| `files`, `midi_out`, `midi_in`, `dests`, `inst_ops`, `restarts` | what the mod did through core's API |
| `fire(event, *args)`, `call(fn, *args)`, `call_float(...)` | any event, or any function of the mod (AAPCS, hard float) |
| `text()`, `screenshot(png)`, `pixels` | the text grid; the screen (what `fw_rect` drew, the text over it); RGB565 |
| `read`, `write`, `u32`, `mods[i].base` | memory; a mod's variables are at its base plus their offset |

Events run as core runs them: each handler in order (by `order`, then mod id), and for an int event the first that
returns nonzero takes it. Mods are loaded and relocated as core 0.7 does: one after another in ITCM from the end of
core's RAM, or a big DLX2 mod's code in flash with its data in ITCM; the refusals core makes (E2/E5, E3, E6, E7,
E8, E9) are `SimError`s.

## What is faked, and what isn't there

- **Core's API** (`dl/core.h`, version 0x600): all of it. `file_read`/`file_write` use `sim.files`; `midi_send`
  raises `ev_midi_out` and lands in `midi_out`; `midi_receive` raises `ev_midi`; `inst_load`/`inst_save` record
  the call and raise their events; `mod_dest_add` counts from the stock destinations; `ram_claim` hands out
  `FW_SPARE_RAM`; `last_crash` reads as no crash.
- **Drawing**: `fw_text` writes the text grid and `fw_rect` the pixel screen. The PNG draws text in pixui's 5 x 7
  font, not the M8's, so it shows layout and content, not the exact look. `fw_set_view`, `fw_redraw` and
  `fw_set_pal` are recorded or ignored.
- **The firmware's RAM** is there at the `fw.h` addresses, zeroed: the song, the mixer, the players hold nothing
  until a test writes it. A call to any other `fw_` routine stops with `the mod called fw_... which the harness
  doesn't fake`.
- **Peripherals** read and write as plain memory. The DWT cycle counter counts up as it's read.
- **Double precision.** Unicorn's Cortex-M7 has single-precision floating point only, so a `double` (a `.f64`
  instruction) stops the handler with a fault that says so. Use `float`; the shop's mods don't use doubles.
- **Audio**: `--audio IN.wav` (or a test signal) runs the mods' audio handlers in the firmware's block order and
  `--out` writes the master; the tracks and sends carry only what a test puts in, and the stock effects aren't
  emulated ([AUDIO-SDK.md](AUDIO-SDK.md)).
- **Not there:** the firmware itself (the sequencer, the instruments and effects, the stock screens), the
  audio-thread timing, touch, Model:01.

## Faults

A `SimFault` (exit 2 on the command line) names the mod and the offset in its image, which `arm-none-eabi-objdump`
or the build's symbols turn into a function:

- `read of unmapped memory at 0x00000004 (address 0's page: a null pointer?), at hello+0x1A2`
- `didn't return within 5000000 instructions (a loop waiting on something the harness doesn't move?)`
- `an instruction the emulated CPU doesn't run ... (double precision: ...)`
- `the mod called fw_usb_midi_read_message (0x600A36BD), which the harness doesn't fake`
