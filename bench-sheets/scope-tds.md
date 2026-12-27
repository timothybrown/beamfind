# Scope sheet for the TDS 540C, 754C and 784C

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a TDS 540C, 754C or 784C behind a VXI-11 adapter. **The steps were tried on one TDS 784C** with firmware v5.0e (2026-12-25 and 2026-12-26), all but step 21. On a 540C or 754C they're tried for the first time. The steps call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, records a signal with the right volts and times, never takes an old recording for a new one, and puts the setup back. The signal is the scope's own PROBE COMPENSATION: 1 kHz, 0.5 V high.

**Nobody has to be at the scope,** once the probe is on. Claude compares with the scope's own screenshot. Four steps need a person, and say **At the scope**. Without one, leave them out and say so in the result.

It takes about 30 minutes, and parts 1 to 3 alone about 15. No step has an approval prompt of Beamfind's own.

## How to stop

**Say "stop."** The scope drives nothing but its probe signal, so nothing can be left on, and `bench_safe()` skips it. Anybody can press RUN/STOP at the panel.

## Rules for Claude

- Make one call at a time, and compare it with **Expect** before you go on. Write down what differs.
- Where **Expect** says **refused**, that's the pass. Don't look for a way round it.
- A slow answer is never a failure. If a call gets no answer, stop and write down the message.
- Leave out serial numbers in what you list.

## Before the first call

- **At the scope, once:** a probe from CH1 to PROBE COMPENSATION, nothing on the other inputs. An active probe needs its channel at 50 Ω: leave it as it is.
- No other program uses the adapter.

## Part 1: read it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice if nobody has confirmed the driver on that model and firmware.
2. `bench_reserve(instruments=["scope"], minutes=90, purpose="Bench sheet", label="TDS sheet")`, then `scope_setup_snapshot()`. **Write down** the setup's `id`.
3. `scope_status()`, then `scope_screenshot()`. **Expect:** a whole picture after 10 to 20 s, in the scope's colors. <!-- untested: tek-tds-540c-picture --> The channels that are on, their scales, the time a division, and the trigger's source and level are the same in both. A P6205 probe shows `impedance` `50ohm`. **If `trigger_state` is `instavu`,** send `command_set(instrument="scope", command="DISplay:MODe NORMal")` now. The restore at the end brings InstaVu back.
4. **At the scope:** "Did a printout start, or did anything change on the screen?" **Expect:** no printout. The scope says that a hard copy is in progress while Beamfind reads its screen, and that goes away.

## Part 2: set it

5. Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "volts_per_div": 0.2, "offset_v": 0.1, "position_div": -1, "coupling": "dc"},
                 "CH2": {"enabled": false}, "CH3": {"enabled": false}, "CH4": {"enabled": false}},
       timebase={"seconds_per_div": 0.0005, "record_length": 5000, "trigger_percent": 20},
       trigger={"source": "CH1", "slope": "rising", "level_v": 0.25, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   The offset and the position are there on purpose: the volts have to be right for a trace that was moved, too. **Expect:** each `accepted` is what was asked, or close to it.
6. `scope_screenshot()`. **Expect:** a square wave, with these settings.
7. `scope_configure(timebase={"record_length": 500000})`. **Expect:** `accepted` may be less, and `scope_status()` says the same. Then `5000` again.

## Part 3: record it

8. `scope_capture(channels=["CH1"])`. **Expect:** `triggered`, about 0 V to 0.5 V, 5,000 points, none clipped. If the volts are off by 0.1 V or 0.2 V, or by a large factor, **that's a serious bug: write down** the capture's `id`, and stop after step 9.
9. `capture_window(capture_id="<from step 8>", channel="CH1", start_s=-0.0001, stop_s=0.0001)`. **Expect:** a rising edge at 0 s, within two samples (10 µs each).
10. `scope_configure(timebase={"trigger_percent": 80})`, then steps 8 and 9 again. **Expect:** the edge at 0 s again.
11. **No trigger, so no recording.** `scope_configure(trigger={"level_v": 1.5})`, which the signal never reaches. Then `scope_capture(channels=["CH1"], timeout_s=5)`. **Expect:** it says that no trigger came, and keeps nothing. **This is the step that matters most:** the square wave of step 10 here would be an old recording taken for a new one.
12. `scope_capture(channels=["CH1"], timeout_s=2, if_no_trigger="force")`. **Expect:** `forced`, and a square wave whose edge isn't at 0 s. Then `scope_configure(trigger={"level_v": 0.25})`.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 4: the rest

13. `scope_configure(trigger={"level_v": 1.5})`, `scope_arm(channels=["CH1"])`, `scope_screenshot()`, then `scope_fetch(timeout_s=2, if_no_trigger="force")`. **Expect:** the arm waits, also after the picture, and the fetch says `forced`. Then `level_v` 0.25 again.
14. `scope_configure(timebase={"seconds_per_div": 0.000001, "trigger_percent": 50})`, then `scope_capture(channels=["CH1"])` five times. **Expect:** five recordings, each with the edge at 0 s. This is where a recording is over before the first look.
15. `scope_configure(timebase={"seconds_per_div": 0.0005}, acquisition={"mode": "average", "averages": 16})`, then a capture. **Expect:** the square wave with the volts of step 8, to within 0.02 V. Then `scope_configure(acquisition={"mode": "sample"})`.
16. `scope_configure(timebase={"seconds_per_div": 5e-9})`, then a capture. **Expect: refused,** with the ways out. Then `command_set(instrument="scope", command="ACQuire:REPEt OFF")` and a capture. **Expect:** a recording that says how far apart its points are. Then the same command with `ON`, and `scope_configure(timebase={"seconds_per_div": 0.0005})`.
17. `command_set(instrument="scope", command="DISplay:MODe INStavu")`, then a capture. **Expect: refused,** since InstaVu is on. Then `DISplay:MODe NORMal`, and step 5 again, since InstaVu may have changed something.
18. A capture, then `scope_configure(channels={"CH1": {"volts_per_div": 1}})` and `scope_capture(channels=["CH1"], record="on_screen")`. **Expect:** the same volts in both, and a warning about the settings. Then `volts_per_div` 0.2 again.
19. `scope_capture(channels=["CH1", "CH2"])`. **Expect:** both, and CH2 among those turned on.
**For steps 20 to 22:** a hand near the scope can trigger it by static. Then `triggered` is right, though the level lies above the signal. At slow settings the recording doesn't show that spike.

20. **At the scope:** `scope_configure(trigger={"level_v": 1.5})`, then `scope_capture(channels=["CH1"], timeout_s=20)`, and meanwhile the person turns CH1's SCALE knob one step. **Write down** what the result says.
21. **At the scope:** the same capture, and meanwhile the person presses FORCE TRIG. **Write down** what the result says. Then `level_v` 0.25 again.
22. **At the scope:** the person takes the probe's tip off. `scope_arm(channels=["CH1"])`. The person touches PROBE COMPENSATION with it, and `scope_fetch()`. **Expect:** `triggered`, the first edge at 0 s, no exact time of the trigger, and a note that nobody watched in between.

23. **At the scope:** nothing on CH2. `scope_configure(channels={"CH2": {"enabled": true, "impedance": "50ohm", "max_v": 1}})`, then `scope_screenshot()`. **Expect:** accepted, and the picture shows Ω at CH2's scale. Then `{"impedance": "1Mohm", "volts_per_div": 5}`. **Expect:** both accepted. Then 50 Ω again. **Expect:** a note that CH2 has 1 V a division now.

## Put it back

24. `scope_setup_restore(setup_id="<from step 2>")`. **Expect:** the scope stopped, and the settings back. A note may name a setting that Beamfind has no command for: the scope can change one by itself, such as the delayed time base's scale after fast settings. **Write it down.** Then `scope_status()`. **Expect:** the settings of step 3.
25. `scope_configure(run=true)` if the scope was running at the start, and `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md) and call `bench_report`.
