# Using a Siglent SDG2000X or SDG1000X generator

This page is for the Siglent SDG2042X, SDG2082X and SDG2122X, and for the SDG1032X and SDG1062X. Each has two outputs, CH1 and CH2. They connect by their network port or by USB.

> [!WARNING]
> **We haven't tested this on a real generator yet.** Beamfind's commands come from Siglent's programming guide, and some of how it reads the answers from what owners have measured. We've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of its Output keys. We still have some questions, above all whether its USB connection holds up, and whether it takes every command that comes close behind another. <!-- untested: sdg-network-first --> <!-- untested: sdg-off-gap --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/siglent-sdg.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then, and no grant covers it.

On this page, UM is Siglent's *SDG2000X User Manual* (UM0202X-E02C). The SDG1000X has menus with the same names.

## Read this first

**Learn this before you turn anything on. The Output keys toggle: pressed while a channel is off, its key turns it on.**

**To stop it at the panel. Not sure? Switch off the generator.** Otherwise give the channel's **Output** key one short press, but only if it's lit (UM p. 14).

- **Don't hold it.** Held for two seconds, the key switches the load setting between High Z and 50 Ω (UM p. 14), and then every level on the screen means something else.
- **Two sockets on the back can be live with both outputs off:** Aux In/Out, which can give pulses, and 10 MHz In/Out, which can give a clock (UM pp. 121 and 123). Beamfind doesn't switch them. Connect them only to inputs that can take 5 V. <!-- untested: sdg-rear-sockets -->

**To stop it through Claude,** ask for `gen_output_off` or `bench_safe`, where `gen` is your generator's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

- **Without a channel, `gen_output_off` stops both.** `gen_output_off(channels=["CH1"])` leaves CH2 as it is, unless the connection had just failed: then both get an OFF, and the result says so.
- **CH2's OFF goes out 0.3 seconds after CH1's.** An owner's generator lost a setting that came right behind another one, and we don't know whether an OFF can get lost too. <!-- untested: sdg-off-gap -->
- **It's called off only if the generator says so.** If a channel still reads on, it gets one more OFF. Otherwise it's `unknown`, and you look at its key.

## Connect it

**By its network port.** Press **Utility**, go to page 2, then **Interface** (UM pp. 115, 118 to 120).

1. **LAN State** has to be **On**.
2. **LAN Setup** has the IP address. DHCP is off from the factory. Switch it on there, or set an address yourself.
3. Tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest.

**Anybody on your network can turn it on,** from another program and without Beamfind's prompts or limits. Keep it on a network you trust. **An output stays on if the network fails,** past its timer too. Beamfind goes on trying, and turns it off once it gets through.

**By USB,** plug it in, and Claude finds it with `bench_scan`. Owners have had trouble with that port on Linux: answers that came late, and a port that got stuck. If it stops answering, use the Output keys. Then unplug the cable and plug it in again, and if that doesn't help, switch the generator off and on. <!-- untested: sdg-network-first -->

**After a lost answer only a turn-off gets through,** by either connection. `gen_output_off` or `bench_safe` opens a new one, and then the other calls work again.

**GPIB,** which Siglent sells as an option, isn't supported yet.

## What it does and refuses

The tools are those of [the generator page](generator.md#set-up-a-signal-and-turn-it-on), with your generator's name in front. You approve every `gen_output_on` and `gen_set_live`. That page speaks of CH1 and Trigger Out. Here there are two channels and no Trigger Out, so name the channel in each call: `gen_configure(channel="CH2", shape="sine", frequency=1000, amplitude=0.5, offset=0)`.

| | SDG2042X, 2082X, 2122X | SDG1032X, 1062X |
|---|---|---|
| Sine | up to 40, 80 and 120 MHz | up to 30 and 60 MHz |
| Square | up to 25 MHz | up to 30 and 60 MHz |
| Ramp | up to 1 MHz | up to 500 kHz |
| Pulse | up to 25 MHz, from 16.3 ns wide, edges from 8.4 ns | up to 12.5 MHz, from 32.6 ns wide, edges from 16.8 ns |
| Amplitude at High Z | 2 mVpp to 20 Vpp, and above 20 MHz to 10 Vpp | the same, but the step is at 10 MHz |
| Highest peak at High Z | ±10 V, and above that step ±5 V | the same |

At 50 Ω it's half of these levels. They're from Siglent's data sheets (EN02H pp. 7 to 9, EN01I pp. 7 to 9), but for two that an owner measured on an SDG2042X: the ±5 V, and that its amplitude doesn't go below 2 mVpp at 50 Ω either. <!-- untested: sdg-5v-above-step --> <!-- untested: sdg-2mv-at-50 -->

**The generator cuts off what's too high and doesn't say so.** So Beamfind refuses a value outside these ranges before it sends anything, sends one setting at a time, and reads each one back.

- **The waveform and the polarity change only while the channel is off.** DC, for example, has an offset of its own, so the voltage could jump. <!-- untested: sdg-shape-off-only --> <!-- untested: sdg-polarity-off-only -->
- **A square's duty cycle** can't be set from here. Ask for `shape="pulse"` with `pulse_duty` in its place, or set it at the generator. A higher frequency can change it, and then the result lists `square_duty` under `side_effects`.
- **A pulse** takes `pulse_width` or `pulse_duty`, not both. It keeps its width when the frequency changes. While the channel is on, give `pulse_width` along with a higher frequency.
- **`phase`** is in radians. The generator takes it only while Utility > Mode says Phase-locked (UM p. 125).
- **Not supported yet:** modulation other than FM, harmonics, noise, stored and your own waveforms. If the generator says that one of these is on, Beamfind sets nothing on that channel and doesn't turn it on. Turn it off at the generator first.

## Two channels

**Each channel has its own limits, approval and [timer](generator.md#the-generator-timer),** which is Beamfind's own. You can approve both in one call. Beamfind then turns them on one after the other, and the second one only if the first one came on. If it didn't, the result says so.

**What's done to one channel can change the other one** while tracking, a coupling or Wave Combine is on. While tracking is on, CH2 follows CH1's settings and states (UM p. 113), and we don't know yet whether that includes the output. <!-- untested: sdg-coupled-refused --> So Beamfind sets nothing and turns nothing on then, and says what it found. A turn-off always goes. To switch them off, press **Utility**, then:

- **CH Copy Coupling** for **Track** and **Channel Coupling** (UM pp. 111 to 113)
- **Output Setup**, **Wave Combine** for the two channels on one output (UM p. 109). Both have to say CH1 and CH2 alone.

**A new frequency on one channel starts the other one's waveform again** in the Phase-locked mode (UM p. 124), which these generators start in. The levels stay. If CH2 is a clock for something, set CH1's frequency first.

## Sweep the frequency

A sweep takes a sine, a square or a ramp from one frequency up to another, to see what a filter, a speaker or a tuned circuit does on the way. Set it while the channel is off:

```text
gen_configure(channel="CH1", shape="sine", amplitude=1, offset=0, sweep=True, sweep_start=100, sweep_stop=10000, sweep_time=1)
```

- **By itself or one at a time.** It starts again after each one, unless you ask for `sweep_mode="manual"`. Then it waits, and `gen_trigger(channel="CH1")` sends one, so that a scope catches it. Once you've approved the turn-on, that asks you nothing more.
- **`sweep_spacing`** is `"linear"` or `"logarithmic"`, and `sweep_time` goes from 1 ms to 500 s.
- **It only goes up.** `sweep_stop` can be as high as that waveform goes, and it counts for the levels: above 20 MHz, or 10 MHz on an SDG1000X, there's half as much.
- **While the channel is on,** the start, the stop, the time and the spacing can change. The sweep itself goes on or off only while the channel is off, since it comes back with the settings that it had last. Look at them in the result. <!-- untested: sdg-sweep-off-only -->
- **While it's on, the start and the stop set the frequency.** Beamfind refuses a plain `frequency` then. The status shows the middle of the two there.
- **A new waveform ends the sweep.** The result says so. Give `sweep=True` along with it to keep it.
- **Give the levels along with the sweep, or look at them in the result.** It comes on with the stop that it had last. If that was above 20 MHz (10 MHz), the generator may cut levels that were set before. The result then says to what, and you set them again.
- **The voltage should stay inside the levels all the way.** On one owner's SDG2122X it did, from 1 kHz to 1 MHz: 1.04 V from peak to peak for 1 Vpp. We haven't measured it on another one. <!-- untested: sdg-sweep-peaks -->

A sweep that a signal at the back starts isn't supported. If one is on, Beamfind sets nothing on that channel and doesn't turn it on.

## Send a few cycles at a time

A burst is a number of cycles and then a pause: a handful of pulses to clock a chip by hand, or a short train again and again, so that a scope's picture stands still. Set it while the channel is off:

```text
gen_configure(channel="CH1", shape="pulse", frequency=10000, pulse_duty=50, high=3.3, low=0, burst=True, burst_cycles=5, trigger_source="manual")
```

- **One at a time or by itself.** It waits, and `gen_trigger(channel="CH1")` sends one burst. Once you've approved the turn-on, that asks you nothing more. With `trigger_source="timer"` one comes by itself every `trigger_timer` seconds. Without `trigger_source` a burst that comes on always waits, whatever it did last.
- **Between two bursts the output stands still at one level of its signal.** One owner's SDG2122X waited at 0 V, with a sine and no offset set. For anything else we don't know. With a square or a pulse it can be the high level, for as long as nobody triggers it. So a 0 to 3.3 V clock may wait at 3.3 V. Each approval says that. <!-- untested: sdg-burst-rests -->
- **Sine, square, ramp and pulse** can do it, from 2 mHz up to that waveform's highest frequency, with 1 to 1,000,000 cycles (EN02H and EN01I, p. 11). It always starts at phase 0, so the channel's phase goes to 0 with it, and the result lists `phase` under `side_effects`.
- **One trigger is one burst, and it comes at once.** At the panel somebody can set a delay, and newer firmware can give several bursts for one trigger. As a burst comes on, Beamfind sets both back. If you change them while it's on, the status and the next approval say so.
- **The timer** goes from 1 µs to 1000 s, and has to fit the cycles: at least their own length and 0.99 µs (UM p. 79). The generator would lengthen a shorter one and not say so. So Beamfind refuses it first and tells you the shortest that fits, also for more cycles or a lower frequency. <!-- untested: sdg-burst-timer -->
- **While the channel is on,** the cycles, the timer and the frequency can change. The burst itself goes on or off only while the channel is off, and so does the choice between `"manual"` and `"timer"`.
- **A sweep and a burst can't be on together.** To change over, give both in one call: `sweep=False, burst=True`.
- **A new waveform ends the burst.** The result says so. Give `burst=True` along with it to keep it.

A burst that a signal at the back starts, one that lasts as long as a gate is open, and one without an end aren't supported. If one is on, Beamfind sets nothing on that channel and doesn't turn it on.

**On an SDG2000X, one trigger can be set to start both channels.** Beamfind sends no trigger then, since the other channel may be on without your approval. The setting should be under **Utility**, **CH Copy Coupling**. <!-- untested: sdg-trigger-both -->

## Modulate the frequency

With FM the frequency goes up and down around the one that you set, as in an FM radio's signal. Set it while the channel is off:

```text
gen_configure(channel="CH1", shape="sine", frequency=10700000, amplitude=0.1, offset=0, fm=True, fm_deviation=75000, fm_frequency=1000)
```

- **`fm_deviation`** is how far it goes up and down, and **`fm_frequency`** how often. `fm_shape` is `"sine"`, `"square"`, `"triangle"`, `"ramp"` or `"negative_ramp"`. What you leave out is as it was last used, so look at it in the result. Only noise or a stored waveform, which somebody chose at the panel, becomes a sine.
- **Sine, square and ramp** can do it.
- **The deviation can't be above the frequency,** and both together can't be above that waveform's highest (UM p. 58). `fm_frequency` goes up to 1 MHz, or 20 kHz on an SDG1000X (EN02H and EN01I, p. 10), and no higher than the frequency either: an owner's generator cut it there.
- **The highest frequency that it reaches counts for the levels.** On an SDG2000X at 19 MHz, there's half as much with a deviation of 2 MHz as with none.
- **While the channel is on,** the frequency, `fm_deviation` and `fm_frequency` can change. FM itself and its shape only change while the channel is off.
- **A new waveform ends FM.** The result says so. Give `fm=True` along with it to keep it.
- **A sweep, a burst and FM can't be on together.** To change over, give both in one call: `sweep=False, fm=True`.
- **The voltage should stay inside the levels,** since only the frequency moves. On one owner's SDG2122X it did: 2.05 V from peak to peak for 2 Vpp, and the same with FM as without. We haven't measured it on another one. <!-- untested: sdg-fm-peaks -->

FM that a signal at the back or the other channel moves isn't supported, and neither is AM or any other modulation. If one is on, Beamfind sets nothing on that channel and doesn't turn it on.

## What the peaks don't cover

Beamfind works out the lowest and highest voltage from the amplitude and the offset, at the load in your bench file. **`load = 50` on an input with a high impedance gives twice the voltage,** so use `high_z` unless there's a 50 Ω termination at the far end.

- **Harmonics come on top of these levels.** If the generator says that they're on, Beamfind sets and turns on nothing on that channel. One owner's generator gave no answer about them. If yours doesn't either, the first call fails. Turn the outputs off once, and Beamfind goes on without that question until it's restarted. Each approval then tells you to look at the screen first: **Waveforms**, **Sine**, **Harmonic** (UM p. 48). <!-- untested: sdg-harmonics-unread -->
- **An inverted output with an offset is refused.** The manual says that the offset stays (UM p. 108), and an owner measured that it turns over too. <!-- untested: sdg-inverted-offset -->
- **A jump as an output switches on or off** isn't covered. We don't know if there is one.
- **Its overvoltage protection can turn an output off** when something else drives a voltage into it. The generator then shows a message (UM p. 126). Beamfind only sees that the output is off, not why.

## Not checked yet

- **Whether a command can get lost,** an OFF above all, when it comes close behind another one. Beamfind asks a question after each setting for that reason. <!-- untested: sdg-off-gap -->
- **Whether CH2's output switches along with CH1's** while tracking is on. <!-- untested: sdg-coupled-refused -->
- **Whether USB answers reliably,** and on which firmware. <!-- untested: sdg-network-first -->
- **Everything on an SDG1000X.** What owners have told us is all from the SDG2000X.
