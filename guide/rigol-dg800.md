# Using a Rigol DG800 or DG900 generator

This page is for the Rigol DG811, DG812, DG821, DG822, DG831 and DG832, and the DG952, DG972 and DG992. They connect by USB, or to your network with a USB adapter. They take the commands of the [DG1000Z](rigol-dg1000z.md), so much of that page holds here too, and this one says what's different.

> [!WARNING]
> **We haven't tested this on a real generator yet.** Beamfind's commands come from Rigol's programming guides, and we've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of its Output keys. We still have some questions, above all whether it takes a turn-off right behind a new waveform, and what it answers with an [advanced waveform](#leave-the-waveforms-alone-while-an-output-is-on). <!-- untested: dg800-advanced-waveforms --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/rigol-dg800.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then, and no grant covers it.

On this page, UG is Rigol's *DG800 User's Guide* (UGB11102-1110), PG the *DG800 Programming Guide* (PGB11100-1110), and DS the data sheet of your series.

## Read this first

**Learn this before you turn anything on. The Output keys toggle: pressed while a channel is off, its key turns it on.**

**To stop it at the panel. Not sure? Switch off the generator.** Otherwise:<br>
**1.** Press **Help/Local** once, briefly. That gives the panel back. While Beamfind uses it, the other keys and the touch screen do nothing (UG p. 3-1).<br>
**2.** Press the channel's **Output** key once, but only if it's lit (UG p. 1-4).

- **The sockets on the back can be live with both outputs off:** each channel's Sync/Ext Mod/Trig/FSK, which can give pulses, and 10MHz In/Out, which can give a clock (UG pp. 1-8 and 1-9). Beamfind doesn't switch them. Connect them only to inputs that can take 5 V. <!-- untested: dg1000z-rear-sockets -->

**To stop it through Claude,** ask for `gen_output_off` or `bench_safe`, where `gen` is your generator's name in the bench file. The [DG1000Z's page](rigol-dg1000z.md#read-this-first) says how the two go on from there.

**Off is what the generator's switch says.** It has no gated outputs as the DG1000Z does (UG p. 2-81). <!-- untested: dg800-off-without-mode -->

## Leave the waveforms alone while an output is on

**Sequence, PRBS or RS232 on one channel switches the other channel to it too,** says Rigol's guide (UG p. 2-30). So somebody who chooses one for CH2 at the panel also changes what CH1 gives, while your circuit hangs on it. Beamfind can't stop that. Each approval says so.

Beamfind asks both channels before it sets or turns on anything. If either has one of the three, it does nothing but a turn-off, and the status gives no levels. **We don't know what the generator answers in PRBS and RS232,** so it might miss those two. <!-- untested: dg800-advanced-waveforms --> To end one, choose a waveform under **Menu**, **Continuous**.

Reading a scope's recording into the generator, by its USB socket, puts it on Sequence as well (UG p. 2-80).

## Connect it

**By USB,** plug the cable into the USB DEVICE socket at the back, and Claude finds the generator with `bench_scan`. Rigol's guide gives the DG1000Z's USB ID for it, and five owners have seen another one. Beamfind takes both, and goes by the name that the generator gives. <!-- untested: dg800-usb-id -->

**To your network,** it takes a USB network adapter in its USB HOST socket (UG p. 3-2). Rigol sells one, and owners use others, but some aren't found. We haven't tried it. Set the address under **Utility**, **Interface**, **LAN**. Then it's as [on the DG1000Z](rigol-dg1000z.md#connect-it), with the same warning: **anybody on your network can turn it on.** <!-- untested: dg800-usb-lan -->

**GPIB,** for which Rigol sells an adapter, isn't supported yet.

## One channel or two

**A DG811, DG821 or DG831 has one channel.** Its entry in the bench file has limits for `CH1` alone.

**Rigol sells an option that adds CH2.** Then give `CH2` limits as well, and it works like a DG812. While they're missing, Beamfind turns CH1 off and does nothing else, and each stop says that it doesn't switch CH2. A stop right after a start names CH2 too, on every one of the three, since Beamfind asks for it only with the first other call. <!-- untested: dg800-second-channel -->

**A DG811 that calls itself a DG992** counts as one. Some owners have changed theirs by software. They measured up to 3 dB less near 100 MHz than a DG992 gives.

## What it does and refuses

The tools are those of [the generator page](generator.md#set-up-a-signal-and-turn-it-on), with your generator's name in front. You approve every `gen_output_on` and `gen_set_live`.

| | Sine | Square, pulse | Ramp | Bursts |
|---|---:|---:|---:|---:|
| DG811, DG812 | 10 MHz | 5 MHz | 200 kHz | as the waveform |
| DG821, DG822 | 25 MHz | 10 MHz | 500 kHz | as the waveform |
| DG831, DG832 | 35 MHz | 10 MHz | 1 MHz | as the waveform |
| DG952 | 50 MHz | 15 MHz | 1.5 MHz | 10 MHz |
| DG972 | 70 MHz | 20 MHz | 1.5 MHz | 20 MHz |
| DG992 | 100 MHz | 25 MHz | 2 MHz | 30 MHz |

These are from PG p. 2-50 and DS p. 9. A pulse is at least 16 ns wide, with edges from 8 ns.

**At High Z the amplitude goes from 2 mVpp to 20 Vpp,** above 10 MHz to 10 Vpp, above 30 MHz to 5 Vpp and above 60 MHz to 2 Vpp, with peaks up to ±10 V (DS p. 8). At 50 Ω it's half of that, the least amplitude too. Rigol's guides don't agree on that one. <!-- untested: dg800-1mv -->

- **What can change while a channel is on,** and what only while it's off, is as [on the DG1000Z](rigol-dg1000z.md#what-it-does-and-refuses): no level, no waveform and no frequency past one of those steps. An owner's DG811 dropped out for a moment each time its amplitude went past a step of its attenuator, and there are nine.
- **A pulse doesn't say whether it keeps its width or its duty cycle** as the frequency changes. While the channel is off, that doesn't matter: give the one that you want along with the frequency. While it's on, give the frequency by itself, and it has to fit either way. <!-- untested: dg800-pulse-hold -->
- **The generator has a level limit of its own,** under **OutputSet** in the channel's settings, off from the factory (UG p. 2-82). Beamfind doesn't use it. If it's on, the generator cuts a level without a word. Beamfind sees that and says that the level didn't read back as requested. <!-- untested: dg800-level-limit -->
- **[A sweep](rigol-dg1000z.md#sweep-the-frequency), [bursts](rigol-dg1000z.md#send-a-few-cycles-at-a-time) and [FM](rigol-dg1000z.md#modulate-the-frequency)** work as on the DG1000Z, up to the frequencies above.
- **Coupling and tracking** have to be off, or Beamfind sets nothing and turns nothing on. They're under **CoupleSet** in the channel's settings (UG pp. 2-85 to 2-88): **Freq Cpl**, **Ampl Cpl**, **Phase Cpl**, **Trig Coupling** and **Track Mode**.
- **Not supported:** the advanced waveforms, dual-tone, harmonics, a second waveform on top (Combine), noise, stored and your own waveforms, modulation other than FM, what a signal at the back starts or moves, the frequency counter, and the DG800 Pro and DG900 Pro, which take other commands.

## What the peaks don't cover

It's as [on the DG1000Z](rigol-dg1000z.md#what-the-peaks-dont-cover). **`load = 50` on an input with a high impedance gives twice the voltage,** so use `high_z` unless there's a 50 Ω termination at the far end. The generator's own protection can turn an output off, against a voltage from outside or a short (DS p. 11).
