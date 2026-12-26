# Scope sheet for the 2445B, 2455B, 2465B and 2467B

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a 2445B, 2455B, 2465B or 2467B with Option 10, behind a VXI-11 adapter. **Every step here is tried for the first time.** The steps call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, never calls a ratio volts or seconds, puts everything back after a measurement, and never switches the 50 Ω input.

It takes about 40 minutes. **Parts 1 and 2 need nobody at the scope,** once the signal is connected, and take about 20. **Everything that needs hands comes in one block, part 3.** No step has an approval prompt of the scope's. A generator that Beamfind turns on has its own.

## How to stop

**Say "stop."** The scope drives nothing but its calibrator and its rear outputs, which are always on, and `bench_safe()` skips it. If Beamfind runs a generator, `bench_safe()` turns that off.

## Rules for Claude

- Make one call at a time, and compare it with **Expect** before you go on. Write down what differs.
- Where **Expect** says **refused**, that's the pass. Don't look for a way round it.
- A call can take half a minute. If one gets no answer, stop and write down the message.
- You can't see the trace. In part 3 ask, and wait for the answer.
- Leave out serial numbers in what you list.

## Before the first call

- **A repeating signal on CH1:** a sine of 1 kHz and about 1 V peak to peak from a generator. The scope's own calibrator isn't good for its measurements. **Write down** the signal, and whether the generator needs CH1 at 50 Ω.
- **At the scope, once:** CH1 is the only channel shown, both VAR knobs are in their click, no cursors are on, and the trace is steady.
- No other program uses the adapter.

## Part 1: read and measure

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that nobody has confirmed the driver.
2. `bench_reserve(instruments=["scope"], minutes=90, purpose="Bench sheet", label="2465B sheet")`, then `scope_setup_snapshot()`. **Write down** the setup's `id`.
3. `scope_status()`. **Write it down:** step 12 compares it with the screen. **Expect:** CH1 shown and `calibrated`, the sweeps `calibrated` too, `triggered` true.
4. `scope_measure(what="frequency")`. **Expect:** the signal's frequency and period, and `settings_back` true.
5. `scope_measure(what="volts")`. **Expect:** the signal's peak to peak, average, highest and lowest, and `settings_back` true. Then the same with `width`, `rise`, `fall` and `time`. **Expect:** for a sine of 1 kHz about 0.5 ms high and low with 50 % each, and about 0.3 ms for rise and fall. `settings_back` true each time.
6. **The generator's output off.** `scope_measure(what="volts")`. **Expect:** problems in place of peak to peak, highest and lowest. The average may be a real number near 0. Then the output on again.

## Part 2: set it

7. `scope_cursors(mode="volts", reference_div=-2, delta_div=4)`. **Expect:** four times CH1's volts per division, in V, `of` CH1.
8. `scope_cursors(mode="time", reference_div=2, delta_div=4)`. **Expect:** four times the A sweep's time per division, in s. Then `scope_cursors(mode="frequency")`. **Expect:** one over that time, in Hz.
9. `scope_configure(channels={"CH1": {"volts_per_div": 0.03, "position_div": 1}}, sweeps={"a_seconds_per_div": 0.0005}, a_trigger={"mode": "normal", "slope": "falling"})`. **Expect:** `accepted` is 0.05 V or the next step of the probe, about 1 division, 0.0005 s, `normal` and `falling`.
10. `scope_configure(sweeps={"a_seconds_per_div": 0.001, "b_seconds_per_div": 0.0001, "shown": "b"})`, then `scope_setup_restore(setup_id="<from step 2>")`. **Expect:** all three accepted, then `left` empty.
11. `scope_status()`. **Expect:** the settings of step 3, but the brightness, and the trigger's level if its mode is `auto_level`.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 3: at the scope

All of these need a hand on the panel, one after the other. Claude says what to do, waits, and makes the call.

12. The person reads aloud CH1's volts per division, the time per division, the A trigger's mode and source, and the screen's top row. **Expect:** what step 3 said.
13. `scope_cursors(mode="volts")`. The person puts the two lines on the signal's lowest and highest point. `scope_read(what="cursors")`. **Expect:** the number on the screen, about the signal's peak to peak, in V.
14. The person turns CH1's VAR knob to its middle. `scope_read(what="cursors")`. **Expect: a unit of `%`, never V.** `scope_status()`. **Expect:** CH1 `calibrated` false. **This is the step that matters most.** Then the knob back into its click.
15. `scope_cursors(mode="time")`. The person puts the lines one period apart. `scope_read(what="cursors")`. **Expect:** the period, in s, as on the screen. Then the person turns the SEC/DIV VAR knob, and the same call. **Expect:** `%`, never s. `scope_status()`. **Expect:** the sweep's `calibrated` false. Then the knob back, and `scope_cursors(mode="off")`.
16. **Only the B sweep.** `scope_configure(sweeps={"b_seconds_per_div": 0.0002, "shown": "b"})`, then `scope_cursors(mode="time", reference_div=2, delta_div=4)`. **Write down** the number and its unit, and what the screen says. Then the person turns the SEC/DIV VAR knob, and `scope_read(what="cursors")`. **Expect:** never s. `scope_status()`. **Write down** both times per division and `calibrated`. Then the knob back.
17. **Both sweeps.** `scope_configure(sweeps={"shown": "a_and_b"})`, then `scope_cursors(mode="time", reference_div=2, delta_div=4)`. **Expect: refused.** Then `scope_cursors(mode="off")` and `scope_setup_restore(setup_id="<from step 2>")`.
18. `scope_measure(what="frequency")`, and the person watches. **Expect:** the picture jumps, and afterwards everything is as before, the brightness too.
19. The same call, and meanwhile the person turns CH2's POSITION knob a little. **Write down** what the result says.
20. **The 50 Ω input.** The generator's output off first. The person switches CH1's input to 50 Ω, or leaves it there if it is. `scope_configure(channels={"CH1": {"coupling": "dc"}})`. **Expect: refused.** `scope_status()`. **Expect:** `50ohm`. Then the person puts the coupling back as it was, and the output goes on again.
21. If the scope has the counter: the person turns on COUNT, FREQ. `scope_read(what="counter")`. **Expect:** the signal's frequency, in Hz. Then the counter off, and the same call. **Expect: refused.**

## Put it back

22. `scope_setup_restore(setup_id="<from step 2>")`. **Expect:** `left` empty. **Write down** what it names. The brightness stays as it is now.
23. The generator's output off, and `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md) and call `bench_report`.
