# Using a Keysight 33210A or 33220A generator

This page is for the Keysight 33210A and 33220A, which are Agilent's too. They connect by USB, to your network, or by GPIB through [an adapter](bench-file.md#an-instrument-behind-a-network-adapter).

> [!WARNING]
> **We haven't tested this on a real generator yet.** Beamfind's commands come from the two user's guides, and we've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of its Output key. We still have some questions, above all whether everything that it adjusts by itself reads back, <!-- untested: k33220a-conflict-notes --> and whether it takes a turn-off during a long sweep. <!-- untested: k33220a-off-in-a-sweep --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/keysight33220a.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then, and no grant covers it.

On this page, A is the *33220A User's Guide* (33220-90002) and B the *33210A User's Guide* (33210-90001).

## Read this first

**Learn this before you turn anything on. The Output key toggles: pressed while the output is off, it turns it on.**

**To stop it at the panel. Not sure? Switch off the generator.** Otherwise:<br>
**1.** If the keys do nothing, press **Local**, which is the **Graph** key. That gives the panel back (A pp. 3 and 254). <!-- untested: k33220a-panel --><br>
**2.** If the **Output** key is lit, press it once (A p. 66).

**To stop it through Claude,** ask for `gen_output_off` or `bench_safe`, where `gen` is your generator's name in the bench file.

- **Sync at the front stays live after that.** It gives logic pulses along with the signal, it's on from the factory, and no guide says that it stops with the output (A p. 68). So can **Trig Out** at the back, if somebody turned it on, and **10 MHz Out**, which comes with option 001. Beamfind doesn't switch them, and each stop names them. Connect them only to inputs that can take 5 V. <!-- untested: k33220a-sync-after-off -->
- **It has no voltage limit of its own.** Only the limits in your bench file count.
- **As the output switches on or off, there can be glitches for about a millisecond** (A p. 188). If your circuit can't take that, connect it once the output is on and at a low level.

## Connect it

**By USB,** plug its cable into the lab machine, and Claude finds it with `bench_scan`. The 33210A's guide prints the 33220A's USB ID, and a public list has another one for it, which we took. <!-- untested: k33220a-usb-id --> If the scan doesn't know your 33210A, please tell us what it shows.

**To your network,** plug in its LAN cable. It asks your router for an address from the factory on (A p. 137). Look it up under **Utility**, **I/O**, **LAN**. **Anybody on your network can turn it on,** from another program or its own web page. Nobody has tried this with Beamfind yet. <!-- untested: k33220a-network --> If its serial number reads as nothing but zeros, Beamfind refuses it there: then use USB. <!-- untested: k33220a-names -->

**By GPIB,** the address is under **Utility**, **I/O** too, and it's 10 from the factory (A p. 136). Nobody has tried that either. <!-- untested: k33220a-gpib --> The adapter stays connected while you switch the generator off and on. Beamfind sees that in its next call, and then the approved range for live changes ends.

[Its entry in the bench file](bench-file.md#a-keysight-33210a-or-33220a) has one channel, `CH1`.

## What it does and refuses

The tools are those of [the generator page](generator.md#set-up-a-signal-and-turn-it-on), with your generator's name in front. You approve every `gen_output_on` and `gen_set_live`.

| | Sine, square | Ramp | Pulse | Bursts | Shortest pulse, edges |
|---|---:|---:|---:|---:|---:|
| 33220A | 20 MHz | 200 kHz | 5 MHz | 6 MHz | 20 ns, 5 ns |
| 33210A | 10 MHz | 100 kHz | 5 MHz | 3 MHz | 40 ns, 20 ns |

These are from A pp. 181, 194, 196 and 224 and B pp. 193, 206, 208 and 233. **At High Z the amplitude goes from 20 mVpp to 20 Vpp,** with peaks up to ±10 V. At 50 Ω it's half of that.

- **While the output is on too:** the levels, the frequency, a ramp's symmetry, and a pulse's width, duty cycle and edges, inside [the approved range](generator.md#change-a-live-signal). As a level passes one of its attenuator's steps, the signal can break off for a moment. The guide says that the voltage never goes past the setting then (A p. 183). <!-- untested: k33220a-live-levels -->
- **Only while it's off:** the waveform, the polarity, and whether a sweep, a burst or FM is on.
- **Both edges of a pulse take the same time,** so there's only `pulse_leading`, up to 100 ns.
- **It fits other settings to a new one, and says so.** From a sine at 10 MHz to a ramp, for example, it brings the frequency down. The result has a note, and shows what you got.
- **An inverted output with an offset is refused.** The guides say that the offset stays, but on another maker's generator, whose guide says the same, an owner measured that it turned over too. Then 0 to 3.3 V would come out as −3.3 V to 0 V. For pulses that go down from 3.3 V, use `shape="pulse"` with `high=3.3`, `low=0` and the rest of the duty cycle: 90 in place of 10. <!-- untested: k33220a-inverted-offset -->
- **With the range on Hold,** Beamfind sets nothing and turns nothing on, since the guide promises no accuracy then. Set it to **Auto** under **Utility**, **Output Setup** (A p. 66).
- **[A sweep](rigol-dg1000z.md#sweep-the-frequency), [bursts](rigol-dg1000z.md#send-a-few-cycles-at-a-time) and [FM](rigol-dg1000z.md#modulate-the-frequency)** are asked for as on the Rigol DG1000Z, up to the frequencies above. What's different:
  - **A sweep on request** goes on with its start frequency while it waits (A p. 104). It has no jumps at certain frequencies.
  - **You can't choose where the output waits between two bursts.** The approval says that it can be the signal's highest level. <!-- untested: k33220a-burst-rests --> A burst has up to 50,000 cycles.
  - **On a 33210A** a pulse has no burst and a ramp no FM (B p. 191).
- **Older firmware may not know what a pulse keeps** as its frequency changes. Then each call but a turn-off fails while it's on a pulse, and says why. Choose another waveform at the generator, and ask for `gen_output_off`. <!-- untested: k33220a-older-firmware -->
- **Not supported:** noise, stored and your own waveforms, a square's duty cycle, modulation other than FM, what a signal at the back starts or moves, gated and endless bursts, the phase that comes with option 001, and the 33250A and 33500 series, which take other commands.

## What the peaks don't cover

**`load = 50` on an input with a high impedance gives twice the voltage,** so use `high_z` unless there's a 50 Ω termination at the far end (A p. 63). The generator's own protection turns the output off if a voltage comes in from outside (A p. 66). Beamfind then sees that it's off, and the error is in the status.
