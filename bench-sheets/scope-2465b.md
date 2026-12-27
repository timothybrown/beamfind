# Scope sheet for the 2445B, 2455B, 2465B and 2467B

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a 2445B, 2455B, 2465B or 2467B with Option 10, behind a VXI-11 adapter. **The steps were tried on one 2465B** with firmware SYS:FV10 BB:FV02 GPIB:FV04 (2026-12-26), all but the frequency and the magnifier in step 15. On another model they're tried for the first time. The steps call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, never calls a ratio volts or seconds, puts everything back after a measurement, and switches the 50 Ω input only as it should.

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

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice if nobody has confirmed the driver on that model and firmware.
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
13. `scope_cursors(mode="volts")`. The person puts the two lines on the signal's lowest and highest point. Each has its own knob: the reference knob moves the dotted line, and the delta knob the dashed one. `scope_read(what="cursors")`. **Expect:** the number on the screen, about the signal's peak to peak, in V.
14. The person turns CH1's VAR knob to its middle. `scope_read(what="cursors")`. **Expect: a unit of `%`, never V.** `scope_status()`. **Expect:** CH1 `calibrated` false. **This is the step that matters most.** Then the knob back into its click.
15. `scope_cursors(mode="time")`. The person puts the lines one period apart. `scope_read(what="cursors")`. **Expect:** the period, in s, as on the screen. Then the person turns the SEC/DIV VAR knob, and the same call. **Expect:** `%`, never s. `scope_status()`. **Expect:** the sweep's `calibrated` false. With the knob still out, `scope_cursors(mode="frequency")`. **Write down** what comes, and what the screen's top row says. <!-- untested: tek-2465b-degrees --> Then the knob back. `scope_configure(sweeps={"magnified": true})`, then `scope_cursors(mode="time")`. **Write down** the same two. <!-- untested: tek-2465b-magnifier --> Then `scope_configure(sweeps={"magnified": false})`, and `scope_cursors(mode="off")`.
16. **Only the B sweep,** which has to be faster than A. `scope_configure(sweeps={"a_seconds_per_div": 0.0005, "b_seconds_per_div": 0.0002, "shown": "b"})`, then `scope_cursors(mode="time", reference_div=2, delta_div=4)`. **Expect:** 0.0008 s, as on the screen. Then the person turns the SEC/DIV VAR knob, and `scope_read(what="cursors")`. **Expect:** never s. `scope_status()`. **Write down** both times per division and `calibrated`. Then the knob back.
17. **Both sweeps.** `scope_configure(sweeps={"shown": "a_and_b"})`, then `scope_cursors(mode="time", reference_div=2, delta_div=4)`. **Expect: refused.** Then `scope_cursors(mode="off")` and `scope_setup_restore(setup_id="<from step 2>")`.
18. `scope_measure(what="frequency")`, and the person watches. **Expect:** the picture jumps, and afterwards everything is as before, the brightness too.
19. The same call, and meanwhile the person keeps turning CH2's POSITION knob until it's over. **Expect:** `settings_back` false, event 201, and a note with a setup's `id`. Then hands off, and `scope_setup_restore` with that `id`. **Expect:** `left` empty.
20. **The 50 Ω input.** The generator at 1 V peak to peak or less, with no offset. `scope_configure(channels={"CH1": {"impedance": "50ohm"}})`. **Expect: refused,** since `max_v` is missing. The same with `"max_v": 6`. **Expect: refused.** The same with `"max_v": 1`. **Expect:** accepted. **Ask:** "Does the scope show 50 Ω for CH1?" Then `scope_configure(channels={"CH1": {"coupling": "gnd"}})`. **Expect: refused.** `scope_setup_restore(setup_id="<from step 2>")`. **Expect:** a note that CH1 went back to 1 megohm. **Ask** whether the scope shows that. If it was at 50 Ω in step 2, set `"impedance": "1Mohm"` in place of the restore.
21. If the scope has the counter: `scope_configure(counter="frequency")`, then `scope_read(what="counter")`. **Expect:** the signal's frequency, in Hz, as on the screen. The same with `period`. Then `scope_configure(counter="off")` and `scope_read(what="counter")`. **Expect: refused.** **Ask:** "Is the counter gone from the screen?"

## Put it back

22. `scope_setup_restore(setup_id="<from step 2>")`. **Expect:** `left` empty, but for CH1's coupling if it was at 50 Ω in step 2. Then the person switches that on again. **Write down** what it names. The brightness stays as it is now.
23. The generator's output off, and `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md) and call `bench_report`.
