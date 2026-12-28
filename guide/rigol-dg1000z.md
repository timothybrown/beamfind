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
- **A [sweep](#sweep-the-frequency), [bursts](#send-a-few-cycles-at-a-time) and [FM](#modulate-the-frequency)** each have a part of their own below.
- **Not supported yet:** modulation other than FM, harmonics, a second waveform on top (Sum), noise, stored and your own waveforms. If one of these is on, Beamfind sets nothing on that channel and doesn't turn it on. Turn it off at the generator first.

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

## Sweep the frequency

A sweep takes a sine, a square or a ramp from one frequency to another, to see what a filter, a speaker or a tuned circuit does on the way. Set it while the channel is off:

```text
gen_configure(channel="CH1", shape="sine", amplitude=1, offset=0, sweep=True, sweep_start=100, sweep_stop=10000, sweep_time=1)
```

- **By itself or one at a time.** It starts again after each one, unless you ask for `sweep_mode="manual"`. Then it waits, and `gen_trigger(channel="CH1")` sends one, so that a scope catches it. Once you've approved the turn-on, that asks you nothing more.
- **Up or down.** With `sweep_start` above `sweep_stop` it goes down (PG p. 2-99). `sweep_spacing` is `"linear"` or `"logarithmic"`, and `sweep_time` goes from 1 ms to 500 s.
- **The higher end counts for the levels:** above 10 MHz there's half as much, and above 30 MHz a quarter.
- **A sweep that passes 10 or 30 MHz may jump there for a moment, every time.** The most that the generator gives halves at both, so it may change its range there, and that made an owner's output [drop out or jump](#why-the-levels-dont-change-while-an-output-is-on). Each approval says so. If your circuit can't take that, stay on one side. <!-- untested: dg1000z-step-off-only -->
- **In a wide sweep the amplitude may change,** says Rigol's guide, but not how much (PG p. 2-99). The approval has the levels that you set. <!-- untested: dg1000z-sweep-peaks -->
- **While the channel is on,** the start, the stop, the time and the spacing can change, but not so that the sweep newly passes 10 or 30 MHz. The sweep itself goes on or off only while the channel is off, since it comes back with the settings that it had last. Look at them in the result. <!-- untested: dg1000z-sweep-off-only -->
- **While it's on, the start and the stop set the frequency.** Beamfind refuses a plain `frequency` then.
- **It goes straight from one sweep to the next.** At the panel somebody can set times to wait at each end and to go back in, up to 500 s each (PG pp. 2-163 to 2-165). The status can't show them, so Beamfind sets them to 0 with each `sweep=True`. If somebody started the sweep at the panel, the approval doesn't name them either.
- **A new waveform ends the sweep.** The result says so. Give `sweep=True` along with it to keep it.
- **Give the levels along with the sweep, or look at them in the result.** It comes on with the ends that it had last. If one was above 10 MHz, the generator may cut levels that were set before. The result then says to what, and you set them again.

A sweep that a signal at the back starts isn't supported. If one is on, Beamfind sets nothing on that channel and doesn't turn it on.

## Send a few cycles at a time

A burst is a number of cycles and then a pause: a handful of pulses to clock a chip by hand, or a short train again and again, so that a scope's picture stands still. Set it while the channel is off:

```text
gen_configure(channel="CH1", shape="pulse", frequency=10000, pulse_duty=50, high=3.3, low=0, burst=True, burst_cycles=5, trigger_source="manual")
```

- **One at a time or by itself.** It waits, and `gen_trigger(channel="CH1")` sends one burst. Once you've approved the turn-on, that asks you nothing more. With `trigger_source="timer"` one comes by itself every `trigger_timer` seconds. Without `trigger_source` a burst that comes on always waits, whatever it did last.
- **You can choose where the output waits between two bursts,** with `burst_idle="low"`, `"center"` or `"high"`. If you don't, a square or a pulse waits at the end that's nearer to 0 V, and a sine or a ramp in its middle. So a 0 to 3.3 V clock waits at 0 V. **A UART, I2C and the clock of SPI mode 3 idle high:** give those `burst_idle="high"`. Each approval says how many volts it is, by Rigol's guide (PG p. 2-91). We haven't measured it. <!-- untested: dg1000z-burst-idle -->
- **Later levels don't move it.** A burst that waits at the top of −5 to 0 V waits at 3.3 V once you set it to 0 to 3.3 V. So give `burst_idle` along with such a change.
- **Sometimes the approval can't say how many volts.** That's so if somebody chose another point at the panel, or if the output is inverted. Then it says that the output stands still at one level of its signal, which can be its highest.
- **Sine, square, ramp and pulse** can do it, from 2 mHz up to that waveform's highest frequency (UG p. 5-4), with 1 to 1,000,000 cycles, or 500,000 with the timer (PG p. 2-85). It always starts at phase 0.
- **One trigger is one burst, and it comes at once.** At the panel somebody can set a delay. As a burst comes on, Beamfind sets it back to 0. If you change it while it's on, the status and the next approval say so.
- **The timer** goes from 2.0166 µs to 500 s, and has to fit the cycles: at least their own length and 2 µs (PG p. 2-83). The generator would lengthen a shorter one and not say so. So Beamfind refuses it first and tells you the shortest that fits, also for more cycles or a lower frequency. <!-- untested: dg1000z-burst-timer -->
- **While the channel is on,** the cycles, the timer and the frequency can change. The burst itself goes on or off only while the channel is off, and so do `burst_idle` and the choice between `"manual"` and `"timer"`.
- **A sweep and a burst can't be on together.** To change over, give both in one call: `sweep=False, burst=True`.
- **A new waveform ends the burst.** The result says so. Give `burst=True` along with it to keep it.

A burst that a signal at the back starts, one that lasts as long as a gate is open, and one without an end aren't supported. If one is on, Beamfind sets nothing on that channel and doesn't turn it on.

**Older firmware may not know the question for where a burst waits.** Then each call but a turn-off fails while a burst is on, and says why. Turn the burst off with the generator's **Burst** key, and ask for `gen_output_off`. Everything but bursts works on such a generator. <!-- untested: dg1000z-idle-question -->

## Modulate the frequency

With FM the frequency goes up and down around the one that you set, as in an FM radio's signal. Set it while the channel is off:

```text
gen_configure(channel="CH1", shape="sine", frequency=10700000, amplitude=0.1, offset=0, fm=True, fm_deviation=75000, fm_frequency=1000)
```

- **`fm_deviation`** is how far it goes up and down, and **`fm_frequency`** how often. `fm_shape` is `"sine"`, `"square"`, `"triangle"`, `"ramp"` or `"negative_ramp"`. What you leave out is as it was last used, so look at it in the result. Only noise or a stored waveform, which somebody chose at the panel, becomes a sine.
- **From the factory the deviation is 1 kHz.** So with a frequency below that, give `fm_deviation` too.
- **Sine, square and ramp** can do it.
- **The deviation can't be above the frequency,** and both together can't be above that waveform's highest. Rigol's guide allows 1 kHz more, but then cuts a sine to 2 Vpp (PG p. 2-127). `fm_frequency` goes from 2 mHz to 1 MHz (PG p. 2-128).
- **The highest frequency that it reaches counts for the levels.** At 9 MHz there's half as much with a deviation of 2 MHz as with none. If FM passes 10 or 30 MHz, the output may jump there each time, as in a [sweep](#sweep-the-frequency), and each approval says so.
- **While the channel is on,** the frequency, `fm_deviation` and `fm_frequency` can change. FM itself and its shape only change while the channel is off.
- **A new waveform ends FM.** The result says so. Give `fm=True` along with it to keep it.
- **A sweep, a burst and FM can't be on together.** To change over, give both in one call: `sweep=False, fm=True`.
- **The voltage should stay inside the levels,** since only the frequency moves. We haven't measured it. <!-- untested: dg1000z-fm-peaks -->

FM that a signal at the back moves isn't supported, and neither is AM or any other modulation. If one is on, Beamfind sets nothing on that channel and doesn't turn it on.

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
- **Whether the voltage jumps at the ON,** or as a sweep passes 10 or 30 MHz. <!-- untested: dg1000z-on-overshoot --> <!-- untested: dg1000z-step-off-only -->
- **Where the output really waits between two bursts.** <!-- untested: dg1000z-burst-idle -->
- **Whether its keys work while Beamfind uses it,** or only after **Help**. On one owner's generator they didn't.
- **Everything on a DG1032Z and a DG1062Z.** What owners have told us is all from the DG1022Z.
