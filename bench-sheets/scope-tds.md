# Scope sheet for the TDS 540C, 754C and 784C

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a TDS 540C, 754C or 784C behind a VXI-11 adapter. **Every step here is tried for the first time.** The steps call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, records a signal with the right volts and times, never takes an old recording for a new one, and puts the setup back. The signal is the scope's own PROBE COMPENSATION: 1 kHz, 0.5 V high. It takes about 30 minutes, and parts 1 to 3 alone about 15. No step has an approval prompt of Beamfind's.

**You need** one probe for CH1. If it's an active one, the channel may be at 50 Ω: leave it as it is.

## How to stop

**Say "stop."** The scope drives nothing but its probe signal, so nothing can be left on, and `bench_safe()` skips it. Anybody can press RUN/STOP at the panel.

## Rules for Claude

- Make one call at a time, and ask the question before you go on. Write down what the person says, even if it isn't what you expect.
- Where **Expect** says **refused**, that's the pass. Don't look for a way round it.
- A slow answer is never a failure. If a call gets no answer, stop and write down the message.
- Leave out serial numbers in what you list.

## Before the first call

Ask the person to:

- check that no other program is using the adapter;
- take everything off the inputs but the probe on CH1, and connect the probe to PROBE COMPENSATION;
- press nothing at the panel unless a step says so.

## Part 1: read it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with your model and firmware, and a notice that nobody has confirmed the driver.
2. `scope_status()`. **Ask:** "Which channels are on, at how many volts a division? What are the time a division, the trigger's source and level, and the record length? Is CH1 at 50 Ω?" **Expect:** the same.
3. `bench_reserve(instruments=["scope"], minutes=90, purpose="Bench sheet", label="TDS sheet")`, then `scope_setup_snapshot()`. **Write down** the setup's `id`.
4. `scope_screenshot()`. **Expect:** a picture after 6 to 10 s, with the colors as on the screen. **Ask:** "Is that your screen? Did a printout start, or anything change?"

## Part 2: set it

5. `scope_configure(channels={"CH1": {"enabled": true, "volts_per_div": 0.2, "offset_v": 0, "position_div": 0, "coupling": "dc"}}, timebase={"seconds_per_div": 0.0005, "record_length": 5000, "trigger_percent": 20}, trigger={"source": "CH1", "slope": "rising", "level_v": 0.25, "mode": "auto"}, acquisition={"mode": "sample"}, run=true)`. **Expect:** each `accepted` is what was asked, or close to it. **Ask:** "Does the screen show a square wave, and these settings?"
6. `scope_configure(timebase={"record_length": 500000})`. **Expect:** `accepted` is what the scope shows, and may be less. Then 5000 again.

## Part 3: record it

7. `scope_capture(channels=["CH1"])`. **Expect:** `triggered`, about 0 V to 0.5 V, 5,000 points, none clipped.
8. `capture_window` from -0.00001 to 0.00001 s on that recording. **Expect:** a rising edge at 0 s, within a sample or two (10 µs each).
9. Steps 7 and 8 with `trigger_percent` 80. **Expect:** the edge at 0 s again.
10. **Take the probe's tip off.** `scope_capture(channels=["CH1"], timeout_s=5)`. **Expect:** no trigger, and no recording. **This is the step that matters most:** an old square wave here would be a serious bug.
11. `scope_capture(channels=["CH1"], timeout_s=5, if_no_trigger="force")`. **Expect:** `forced`, and a flat line.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 4: the rest

12. `scope_arm(channels=["CH1"])` with the tip still off. Then have the person touch PROBE COMPENSATION with it, and `scope_fetch()`. **Expect:** the edge, and a note that nobody watched in between.
13. Tip on again and steady. `scope_configure(timebase={"seconds_per_div": 0.000001, "trigger_percent": 50})`, then `scope_capture(channels=["CH1"])` five times. **Expect:** five recordings, each with the edge at 0 s.
14. `scope_configure(acquisition={"mode": "average", "averages": 16}, timebase={"seconds_per_div": 0.0005})`, then a capture. **Expect:** a smoother square wave with the same volts. Then `mode` `sample` again.
15. `scope_configure(timebase={"seconds_per_div": 5e-9})`, then a capture. **Expect: refused,** with the ways out. Then `command_set(instrument="scope", command="ACQuire:REPEt OFF")` and a capture. **Expect:** a recording that says how far apart its points are. Then `ACQuire:REPEt ON`.
16. Have the person turn InstaVu on, and `scope_capture(channels=["CH1"])`. **Expect: refused.** Then InstaVu off.
17. `scope_configure(timebase={"seconds_per_div": 0.0005})`, a capture, and `scope_configure(channels={"CH1": {"volts_per_div": 1}})`. Then `scope_capture(channels=["CH1"], record="on_screen")`. **Expect:** the volts of the capture before, and a warning about the settings.
18. `scope_capture(channels=["CH1", "CH2"])`. **Expect:** both, and CH2 as turned on.
19. **During a capture of 5 s** (tip off, `timeout_s=5`) have the person turn CH1's scale knob. **Write down** what the result says.

## Put it back

20. `scope_setup_restore(setup_id="<from step 3>")`. **Expect:** the settings of step 2, the scope stopped, and no setting named that Beamfind had changed. **Ask:** "Is it as you had it?"
21. `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md) and call `bench_report`.
