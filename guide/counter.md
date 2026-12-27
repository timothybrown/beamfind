# Using the counter

Beamfind drives the HP 5335A universal counter with **Option 040** (programmable inputs) through a GPIB adapter that speaks VXI-11. [Claude adds it with you](bench-file.md#an-instrument-behind-a-network-adapter). The pages here are those of its *Operating and Service Manual* (05335-90021), and "add. p." those of its addendum for firmware 1.1.

**This driver was tried on one 5335A** (2026-12-26): frequency on both inputs, period, totals over a gate time, trigger levels and 50 Ω, all right. **Not tried yet:** a count by the MANUAL key. <!-- untested: hp5335a-manual-count --> The counter can't say which firmware it has, so Beamfind reports it as `not reported` and treats every 5335A as confirmed. The [bench sheet](../bench-sheets/counter5335a.md) has the rest.

**Is it the right one?** With Option 040 the INPUT section has a FILTER key at each end of its upper row, and a light in every key (p. 3-6). Without it no program can set the inputs, and `counter_measure` doesn't work.

| Tool | Effect | What it does |
|---|---|---|
| `counter_measure` | CONFIGURE | Sets the counter as Claude asks, and measures. **It overwrites what you set at the panel.** |
| `counter_read` | PASSIVE | Takes a reading of whatever the panel shows. It sends the counter nothing. |
| `counter_status` | PASSIVE | Checks the adapter, and shows the last reading. It asks the counter nothing. |

## Before you connect a signal

**50 ohms takes 5 V rms and no more,** also with ×10 (pp. 1-2, 3-6). At 1 megohm the limit falls with frequency:

| Input | Most it takes (p. 1-2) |
|---|---|
| 50 Ω | 5 V rms |
| 1 MΩ, ×1 | 250 V (DC plus AC rms) up to 2 kHz, falling to **5 V rms above 100 kHz** |
| 1 MΩ, ×10 | 250 V (DC plus AC rms) up to 20 kHz, falling to 50 V rms above 100 kHz |

So Claude has to say the highest voltage that your source can give, DC plus AC peak, as `max_v`:

- **Up to 5 V:** everything works.
- **Over 5 V, up to 50 V:** only 1 MΩ with ×10. Beamfind chooses ×10 by itself.
- **Over 50 V:** refused. Use a divider or a 10:1 probe.

**Beamfind can't check that number,** and it doesn't ask you first, since only the counter's own input is at risk. 50 Ω is on only while a call runs. Afterwards both inputs have 1 MΩ. If the connection breaks before that, every result and `bench_status` say that 50 Ω may still be on, until a `counter_measure` has set it back or Beamfind restarts. Then look at the light.

## Measure

For a logic clock on input A, ask for `counter_measure` with `{"max_v":3.3}`. It takes three readings of the frequency.

- **`function`:** `frequency` (A to 200 MHz, B to 100 MHz), `period` (A), `total` (A), or `trigger_levels`, which gives the levels in use on both inputs.
- **`gate_s`:** 0.01, 0.1 or 1 s, for 7, 8 or 9 digits.
- **`trigger`:** `auto` finds the middle of a repeating signal of 30 Hz or more. For a slower, small or irregular one give the level in volts, as at the input. **On input B `auto` gives no reading while nothing is on input A,** so give a level there, such as `0`. We've seen that on the bench, and the manual doesn't say it.
- **`slope`, `impedance`, `coupling`, `attenuator`, `lowpass`:** left out, they're rising edge, 1 MΩ, DC, by `max_v`, and off.
- **How long it takes:** with `auto` 6 s or more, with a level about 3 s. Without any signal it takes 1 or 2 s more. No new reading begins after 60 s.

**A total counts for one gate time,** and each starts anew. It can't be started and stopped by hand. The gate time is only good to about 2 % and 2 ms (p. 3-31), and with firmware 1.0 it's 1.5 ms longer still (add. p. 3). So a total over 10 ms can be 40 % off for a frequency. On the one that we tried, 10 ms came out 1.3 % long, and 1 s right to 0.02 %. Measure the frequency instead.

**To count for longer, such as pulses over a minute, use the panel** (pp. 3-16, 3-17). Press LOCAL, TOT A, SINGLE in the cycle group and RESET, then MANUAL to start and MANUAL again to stop. SINGLE matters: without it firmware 1.0 counts wrong (add. p. 4). **Read the total on the display.** `counter_read` gets it only if it's already waiting when you press MANUAL to stop. Below 50 Hz it may come back sooner, with a number and no unit: that's a count still going (p. 3-17). Adding up repeated totals of 1 s isn't a count, since the pulses between them are lost, more than a tenth of the time. We've read this in the manual, and nobody has tried it. <!-- untested: hp5335a-manual-count -->

**A frequency can be wrong and look right:**

- **Noise or ringing at the trigger level** counts too. If the three readings differ by more than 0.1 %, the result says so. Ask for `trigger_levels` with the same settings: the level should lie in the middle of your signal.
- **Too small or too large:** with `auto` a signal needs 50 mV rms and 30 Hz, with a level 25 mV, and ten times that at ×10 (pp. 1-2, 1-4). At ×1 it may have no more than 5 V peak to peak, or 2.5 V above 100 MHz (p. 1-2).
- **Outside the range** of the settings, such as AC with 50 Ω below 200 kHz, the result says so.
- **The counter confirms no setting.** Error 1.0 or 1.1 on its display means that it refused one. Then don't use the reading.
- **Leave the panel and its knobs alone during the call.** Beamfind can't notice.
- **A generator that shares the counter's time base** agrees with it even if both are wrong.

**Afterwards the counter goes on measuring,** a period after `period` and otherwise a frequency. Its panel is locked but for **LOCAL**.

## Read what the panel shows

`counter_read` gives the number with its unit, but the counter doesn't say which input it's from, or whether its math or statistics changed it. For a duty cycle, a phase or 1/time it gives no unit either. So Claude asks you what the panel shows.

The reading ended during the call, and may have begun before it. **Without a signal no reading comes:** the call ends after 15 s. Look at the TRIGGER light of the input. Flashing is right, on means that the level is too low, and off that it's too high (p. 3-8).

## Wiring

The entry's `wiring` needs `input_a`, `input_b` and `rear`. The rear has outputs that follow the settings: the gate, and each input's trigger level (p. 3-12). If nothing is connected, write `nothing`. The counter has no output to turn off, so `bench_safe` skips it.
