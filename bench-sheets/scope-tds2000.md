# Scope sheet for the TDS1000B, TDS2000B, TDS2000C, TBS1000 and TBS1000B

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a TDS1000B, TDS2000B, TDS1000C-EDU, TDS2000C, TBS1000 or TBS1000B over USB. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, records a signal with the right volts and times, never takes an old recording for a new one, and puts the setup back. The signal is the scope's own PROBE COMP: 1 kHz, about 5 V high.

**Nobody has to be at the scope,** once the probe is on. Claude compares with the scope's own screenshot. Steps 19 and 20 need a person, and say **At the scope**. Without one, leave them out and say so in the result.

It takes about 30 minutes, and parts 1 to 3 alone about 15. No step has an approval prompt of Beamfind's own.

## How to stop

**Say "stop."** The scope drives nothing but its probe signal, so nothing can be left on, and `bench_safe()` skips it. Anybody can press RUN/STOP at the panel.

## Rules for Claude

- Make one call at a time, and compare it with **Expect** before you go on. Write down what differs.
- Where **Expect** says **refused**, that's the pass. Don't look for a way round it.
- If a call gets no answer, stop and write down the message.
- Leave out serial numbers in what you list.

## Before the first call

- **At the scope, once:** a probe from CH1 to PROBE COMP, nothing on the other inputs. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio.
- **On the lab machine:** `lsusb`, and write down the line with `0699:`. Its second number is the product number, which Tektronix's manuals leave out. <!-- untested: tds2000-usb-ids -->

## Part 1: read it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that nobody has confirmed the driver.
2. `bench_reserve(instruments=["scope"], minutes=90, purpose="Bench sheet", label="TDS2000 sheet")`, then `scope_setup_snapshot()`. **Write down** the setup's `id`.
3. `scope_status()`, then `scope_screenshot()`. **Expect:** a whole picture. The channels that are on, their scales, the probe's ratio, the time a division, and the trigger's source and level are the same in both. **Write down** how long the picture took. **If there's no picture,** write down the message and go on: the manual says two things about pictures from a TBS1000B. <!-- untested: tds2000-picture --> Compare with the scope's own screen from then on.

## Part 2: set it

4. Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "volts_per_div": 1, "position_div": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}},
       timebase={"seconds_per_div": 0.0005, "delay_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level_v": 2.5, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   The position is there on purpose: the volts have to be right for a trace that was moved, too. **Expect:** each `accepted` is what was asked, or close to it.
5. `scope_screenshot()`. **Expect:** a square wave, with these settings.
6. `scope_configure(trigger={"source": "line"})`. **Expect:** `accepted` is `line`. The manual spells this word in two ways, so **write down** what comes if it isn't. Then `{"source": "CH1", "level_v": 2.5}`.

## Part 3: record it

7. `scope_capture(channels=["CH1"])`. **Expect:** `triggered`, about 0 V to 5 V, 2,500 points, none clipped. **If it says that the count didn't go to 0,** the scope doesn't work as the manual reads: write that down, and stop there. <!-- untested: tds2000-count --> If the volts are off by 2 V, or by a large factor, **that's a serious bug: write down** the capture's `id`, and stop after step 8.
8. `capture_window(capture_id="<from step 7>", channel="CH1", start_s=-0.0001, stop_s=0.0001)`. **Expect:** a rising edge at 0 s, within two samples (2 µs each).
9. `scope_configure(timebase={"delay_s": 0.001})`, then steps 7 and 8 again. **Expect:** the edge at 0 s again, and more of the recording after it than before.
10. **No trigger, so no recording.** `scope_configure(timebase={"delay_s": 0}, trigger={"level_v": 8})`, which the signal never reaches. **If `accepted` is lower than 5.5,** say so and take `volts_per_div` 2 for this step. Then `scope_capture(channels=["CH1"], timeout_s=5)`. **Expect:** it says that no trigger came, and keeps nothing. **This is the step that matters most:** the square wave of step 9 here would be an old recording taken for a new one.
11. `scope_capture(channels=["CH1"], timeout_s=2, if_no_trigger="force")`. **Expect:** `forced`, and a square wave whose edge isn't at 0 s. Then `scope_configure(trigger={"level_v": 2.5})`.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 4: the rest

12. `scope_configure(trigger={"level_v": 8})`, `scope_arm(channels=["CH1"])`, `scope_screenshot()`, then `scope_fetch(timeout_s=2, if_no_trigger="force")`. **Expect:** the arm waits, also after the picture, and the fetch says `forced`. Then `level_v` 2.5 again.
13. `scope_configure(timebase={"seconds_per_div": 0.000001})`, then `scope_capture(channels=["CH1"])` five times. **Expect:** five recordings, each with the edge at 0 s. This is where a recording is over before the first look. <!-- untested: tds2000-count -->
14. `scope_configure(timebase={"seconds_per_div": 0.0005}, trigger={"mode": "normal"})`, then two captures. **Expect:** both work, as with `auto` before. Then `{"mode": "auto"}`.
15. `scope_configure(acquisition={"mode": "average", "averages": 16})`, then a capture. **Expect:** the square wave with the volts of step 7, to within 0.2 V. Then `scope_configure(acquisition={"mode": "sample"})`.
16. `scope_configure(timebase={"seconds_per_div": 0.1}, run=true)`, then `scope_status()`. **Expect:** `trigger_state` is `scan`. Then a capture with `timeout_s=5`. **Expect:** `triggered`. Then `scope_configure(run=true)`, wait 3 seconds, `scope_configure(run=false)` and `scope_capture(channels=["CH1"], record="on_screen")`. **Expect: refused,** since the screen may be from scan mode. Then `seconds_per_div` 0.0005, with `run=true`.
17. A capture, then `scope_configure(channels={"CH1": {"volts_per_div": 2}})` and `scope_capture(channels=["CH1"], record="on_screen")`. **Expect:** the same volts in both, and a warning about the settings. Then `volts_per_div` 1 again.
18. A capture of CH1, then `scope_configure(channels={"CH2": {"enabled": true}})` and `scope_capture(channels=["CH2"], record="on_screen")`. **Expect: refused.** **If it gives a recording, write down its lowest and highest volts:** nobody knows what these scopes send for a channel that wasn't on. Then `scope_capture(channels=["CH1", "CH2"])`. **Expect:** both.
19. **At the scope:** `scope_configure(trigger={"level_v": 8})`, then `scope_capture(channels=["CH1"], timeout_s=20)`, and meanwhile the person turns CH1's VOLTS/DIV knob one step. **Write down** what the result says. Then `level_v` 2.5 again.
20. **At the scope:** the person takes the probe's tip off. `scope_arm(channels=["CH1"])`. The person touches PROBE COMP with it, and `scope_fetch()`. **Expect:** `triggered`, with the first edge at 0 s.

## Put it back

21. `scope_setup_restore(setup_id="<from step 2>")`. **Expect:** the scope stopped, and the settings back. A note may name a setting that Beamfind has no command for. **Write it down.** Then `scope_status()`. **Expect:** the settings of step 3.
22. `scope_configure(run=true)` if the scope was running at the start, and `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md), with the line from `lsusb`, and call `bench_report`.
