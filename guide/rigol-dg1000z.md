# Using a Rigol DG1000Z generator

This page is for the Rigol DG1022Z, DG1032Z and DG1062Z. Each has two outputs, CH1 and CH2. They connect by their network port or by USB.

> [!WARNING]
> **We haven't tested this on a real generator yet.** Beamfind's commands come from Rigol's programming guide, and some of what it waits for and refuses comes from what owners have measured on a DG1022Z. We've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of its Output keys. We still have some questions, above all whether it takes a turn-off right behind a new waveform, and whether one stops an output that's [gated](#gated-outputs). <!-- untested: dg1000z-off-gap --> <!-- untested: dg1000z-gated-unknown --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/rigol-dg1000z.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then, and no grant covers it.

On this page, UG is Rigol's *DG1000Z User's Guide* (UGB09109-1110), and PG the *DG1000Z Programming Guide* (PGB09106-1110).

## Read this first

**Learn this before you turn anything on. The Output keys toggle: pressed while a channel is off, its key turns it on.**

**To stop it at the panel. Not sure? Switch off the generator.** Otherwise:<br>
**1.** If the keys do nothing, press **Help** once, briefly. That gives the panel back (UG p. 1-9).<br>
**2.** Press the channel's **Output1** or **Output2** key once, but only if it's lit (UG p. 1-6).

- **Don't hold Help down.** That locks the keys, until you hold it down again (UG p. 1-9).
- **Three sockets on the back can be live with both outputs off:** each channel's Sync/Ext Mod/Trig/FSK, which can give pulses, and 10MHz In/Out, which can give a clock (UG pp. 1-11 and 1-12). Beamfind doesn't switch them. Connect them only to inputs that can take 5 V. <!-- untested: dg1000z-rear-sockets -->
- **A PA1011 amplifier** has to be [switched off by itself](#a-pa1011-amplifier).

**To stop it through Claude,** ask for `gen_output_off` or `bench_safe`, where `gen` is your generator's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

- **Without a channel, `gen_output_off` stops both.** `gen_output_off(channels=["CH1"])` leaves CH2 as it is, unless the connection had just failed: then both get an OFF, and the result says so.
- **CH2's OFF goes out 0.4 seconds after CH1's,** and only then does Beamfind ask whether they're off. An owner's generator gave no answer for 0.35 seconds after a new waveform, and we don't know whether an OFF can get lost in that time. <!-- untested: dg1000z-off-gap -->
- **It's called off only if the generator says so.** If a channel still reads on, it gets one more OFF. Otherwise it's `unknown`, and you look at its key.

## Connect it

**By its network port.** Press **Utility**, then **I/O Config**, then **LAN** (UG p. 2-103).

1. The status there has to be **Connected**, and below it is the IP address.
2. DHCP is on from the factory (UG p. 2-104). Give the generator a fixed address in your router, or set one yourself: **ManualIP** counts only with **DHCP** and **AutoIP** off (UG p. 2-105).
3. Tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest.

**Anybody on your network can turn it on,** from another program and without Beamfind's prompts or limits. Keep it on a network you trust. **An output stays on if the network fails,** past its timer too. Beamfind goes on trying, and turns it off once it gets through.

**By USB,** plug the cable in at the back, and Claude finds the generator with `bench_scan`. If it doesn't, look under **Utility**, **I/O Config**: the USB device type has to be **Computer**, as from the factory (UG pp. 2-98 and 2-103).

**After a lost answer only a turn-off gets through,** by either connection. `gen_output_off` or `bench_safe` opens a new one, and then the other calls work again.

**GPIB,** for which Rigol sells an adapter, isn't supported yet.

## What it does and refuses

The tools are those of [the generator page](generator.md#set-up-a-signal-and-turn-it-on), with your generator's name in front. You approve every `gen_output_on` and `gen_set_live`. That page speaks of CH1 and Trigger Out. Here there are two channels and no Trigger Out, so name the channel in each call: `gen_configure(channel="CH2", shape="sine", frequency=1000, amplitude=0.5, offset=0)`.

| | DG1022Z | DG1032Z | DG1062Z |
|---|---|---|---|
| Sine | up to 25 MHz | up to 30 MHz | up to 60 MHz |
| Square | up to 25 MHz | the same | the same |
| Ramp | up to 500 kHz | up to 500 kHz | up to 1 MHz |
| Pulse, from 16 ns wide, edges from 10 ns | up to 15 MHz | up to 15 MHz | up to 25 MHz |
| Amplitude at High Z | 2 mVpp to 20 Vpp, and above 10 MHz to 10 Vpp | the same | the same, and above 30 MHz to 5 Vpp |
| Highest peak at High Z | ±10 V | the same | the same |

These are from Rigol's user's guide (UG pp. 5-1 to 5-3). At 50 Ω the levels are half as high, but the least amplitude stays 2 mVpp: Rigol's two guides don't agree there, and we take the higher one (PG p. 2-182). <!-- untested: dg1000z-2mv-at-50 -->

**The generator cuts off what's too high and doesn't say so.** A new amplitude can even move the offset (PG p. 2-185). So Beamfind refuses a value outside these ranges before it sends anything, sends one setting at a time, and reads each one back. If a later one moves an earlier one, the result names it.

- **While a channel is on too:** the frequency, the phase, a ramp's symmetry, and a pulse's width, duty cycle and edges.
- **Only while the channel is off:** the waveform, the polarity, [every level](#why-the-levels-dont-change-while-an-output-is-on), and a frequency that goes past 10 or 30 MHz, since the output might jump there too. <!-- untested: dg1000z-step-off-only --> A live change with a level in it is refused even if the level is the same as before, so leave it out.
- **A square's duty cycle** can't be set from here. Ask for `shape="pulse"` with `pulse_duty` in its place, or set it at the generator.
- **A pulse** takes `pulse_width` or `pulse_duty`, not both. When the frequency changes, it keeps the one that's highlighted at the panel, which is the duty cycle from the factory (PG p. 2-157). So while the channel is on, give `pulse_duty` along with a higher frequency, or `pulse_width` if that's the one that's highlighted.
- **`phase`** is in radians. **Between the two channels it's only certain once somebody has pressed Align Phase,** in the waveform's own menu. By Rigol's guide, two sines of the same frequency at 0 and 180 degrees may stand otherwise until then (UG p. 2-9). That matters for two signals that belong together, such as a two-phase clock. The key sets both channels up anew, and it's greyed out while one of them is modulated. So Beamfind leaves it to you, and each result that sets a phase says so. <!-- untested: dg1000z-align-phase -->
- **Not supported yet:** modulation, sweep, burst, harmonics, a second waveform on top (Sum), noise, stored and your own waveforms. If one of these is on, Beamfind sets nothing on that channel and doesn't turn it on. Turn it off at the generator first.

## Why the levels don't change while an output is on

**A level change can make the output jump.** An owner measured on a DG1022Z that it dropped to 0 V for 23 to 43 ms near an offset of 2 V, and that it once went to −10 V for about 20 ms on the way from 0 to −5 V. So turn the channel off, set the level, and turn it on again, which you approve each time. <!-- untested: dg1000z-levels-off-only -->

## Gated outputs

With the output mode set to Gated, a signal at the back decides whether the output is live (PG p. 2-57). With a negative gate that can be so with nothing connected there (PG p. 2-55). **We don't know whether an OFF still wins then, so Beamfind never calls such an output off:** it's `unknown`. <!-- untested: dg1000z-gated-unknown -->

A stop sends its OFF all the same, and says why it can't be sure. To end that, set the mode to **Normal** under **Utility**, **Channel Set**, **Output Set**. Until then Beamfind sets nothing on that channel and doesn't turn it on. By the network port it also goes on with a stop, and sends the OFF again every ten seconds. So you may have to press **Help** more than once.

## Range hold

**With the range on Hold, an owner's generator went to −13.3 V for a moment.** So Beamfind sets nothing on a channel whose range is on Hold, and doesn't turn it on. Set it to **Auto** under **Utility**, **Channel Set**, **Output Set** (UG p. 2-88).

## The half second before a turn-on

**Each turn-on first waits half a second.** An owner's generator gave its old signal for a moment when it was turned on right behind a new waveform, though its screen already showed the new one. Half a second in between cured it. <!-- untested: dg1000z-pause-before-on -->

Beamfind reads everything again after that wait, and then sends nothing but the ON. If somebody changed the load or the unit at the panel, it refuses. `gen_configure(channel="CH1")` sets both right, and then you ask for a new preview.

## Two channels

**Each channel has its own limits, approval and [timer](generator.md#the-generator-timer),** which is Beamfind's own. You can approve both in one call. Beamfind then turns them on one after the other, and the second one only if the first one came on. If it didn't, the result says so.

**What's done to one channel can change the other one** while tracking or a coupling is on. While tracking is on, CH2 gets all of CH1's settings, though by Rigol's guide not its output state (UG p. 2-93). So Beamfind sets nothing and turns nothing on then, and says what it found. A turn-off always goes. To switch them off, press **Utility**, then **Coupling Set** (UG pp. 2-90 to 2-93):

- **Track** has to be **Off**.
- **Freq Cpl**, **Ampl Cpl** and **PhaseCpl** have to be **Off** too.

## A PA1011 amplifier

**A PA1011 amplifier** makes up to ten times these levels, up to about 12 V (UG pp. 2-109 and 2-111), and Beamfind can't see one. <!-- untested: dg1000z-pa1011 --> It has an offset of its own, so up to 12 V can stay at its output with both of the generator's outputs off. **Switch the amplifier off itself.**

## What the peaks don't cover

Beamfind works out the lowest and highest voltage from the amplitude and the offset, at the load in your bench file. **`load = 50` on an input with a high impedance gives twice the voltage,** so use `high_z` unless there's a 50 Ω termination at the far end.

- **Nobody knows whether the voltage jumps as an output comes on.** It can when a level changes, as [above](#why-the-levels-dont-change-while-an-output-is-on). If your circuit can't take that, look with a scope first. <!-- untested: dg1000z-on-overshoot -->
- **An inverted output with an offset is refused.** Rigol's guide says that the offset stays (UG p. 2-87). Siglent's manual says the same of its generators, and an owner measured on one that it turns over too. <!-- untested: dg1000z-inverted-offset -->
- **Its overvoltage protection can turn an output off** when something else drives a voltage into it, from about 3.5 V on at small levels. The generator then shows a message (UG p. 1-6). Beamfind only sees that the output is off, not why.

## Not checked yet

- **Whether an OFF can get lost** right behind a new waveform, or right behind another OFF. <!-- untested: dg1000z-off-gap -->
- **What comes out of a gated output** after an OFF. <!-- untested: dg1000z-gated-unknown -->
- **Whether the voltage jumps at the ON.** <!-- untested: dg1000z-on-overshoot -->
- **Whether its keys work while Beamfind uses it,** or only after **Help**. On one owner's generator they didn't.
- **Everything on a DG1032Z and a DG1062Z.** What owners have told us is all from the DG1022Z.
