# Scope sheet for the Rigol DS1000Z

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a DS1054Z, DS1104Z, DS1074Z Plus, DS1104Z Plus, DS1202Z-E, DS1102Z-E, DS1074Z-S Plus or DS1104Z-S Plus over USB. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and gives the points of its screen with the right volts and times. Parts 3 and 4 answer what we'd most like to know: how the scope shows that a recording is new, and how good Beamfind's guess is.

It takes about 40 minutes, and parts 1 to 3 alone about 15. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save them to a file on the scope first (**Storage**), and load that at the end.

## How to stop

**Say "stop."** The scope drives only its test signal, and Trigger Out on the back can pulse. So nothing can be left on, and `bench_safe()` skips it. **An S model's generator is the exception.** The person turns it on, in steps 28 and 29. `bench_safe()` or `scope_gen_output_off()` turns it off, and so do its keys at the scope. Anybody can press RUN/STOP at the panel.

## Rules for Claude

- Make one call at a time, and compare it with **Expect** before you go on. Write down what differs.
- Where **Expect** says **refused**, that's the pass. Don't look for a way round it.
- If a call gets no answer, write down the message, and go on with the next step. The next call opens a new connection. **If that fails too, have the person unplug the scope's USB cable and plug it in again.** If that doesn't help, they switch the scope off and on.
- Leave out serial numbers in what you list.

## Before the first call

**At the scope, once:** the generator's outputs are off, on an S model. A probe from CH1 to the scope's own test signal (the small terminals at the front), nothing on the other inputs or on Trigger Out. The keys work (they aren't locked), the time mode is YT and the zoom is off, and CH1 isn't inverted and is in volts. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio.

## Part 1: read it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope.
2. `bench_reserve(instruments=["scope"], minutes=60, purpose="Bench sheet", label="DS1000Z sheet")`.
3. `scope_status()`, then `scope_screenshot()`. **Expect:** a whole picture. The channels that are on, their scales, the probe's ratio, the time a division, and the trigger's source and level are the same in both. **Write down** what differs, and how long the picture took.

## Part 2: set it, and read the screen

4. Set it up. A DS1202Z-E or DS1102Z-E has no CH3 and CH4: leave them out.

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}, "CH3": {"enabled": false}, "CH4": {"enabled": false}},
       timebase={"seconds_per_div": 0.001, "record_length": 12000, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   The offset is there on purpose: the volts have to be right for a trace that was moved, too. **Expect:** each `accepted` is what was asked, or close to it.
5. `scope_screenshot()`. **Expect:** a steady square wave, with these settings. **Ask** the person whether the scope's screen shows the same.
6. `scope_configure(run=false)`, then `scope_capture(record="on_screen")`. **Expect:** 1,200 points, none clipped, with the lowest and highest volts that the screen shows. **If they're off by 2 V, or by a large factor, that's a serious bug: write down** its `capture_id` and the numbers.
7. `capture_window(capture_id="<from step 6>", channel="CH1", start_s=-0.0005, stop_s=0.0005)`. **Expect:** a rising edge at 0 s, within two points (10 µs each).
8. `scope_capture(record="on_screen")` again. **Expect:** the same lowest and highest volts. Then `capture_window` as in step 7 for both captures. **Write down** whether every number is the same: the scope was stopped, so they should be. <!-- untested: ds1000z-read-twice -->

## Part 3: how does it show that a recording is new?

**Write down each answer, word for word.** There's nothing to expect here, since we don't know it.

9. `scope_configure(run=true)`. **At the scope:** the person presses **SINGLE**, and says when the scope has stopped. Then `command_query(instrument="scope", command=":TRIGger:STATus?")`, and the same with `:ACQuire:SRATe?` and `:TRIGger:POSition?`.
10. `scope_configure(timebase={"offset_s": 0.001})`, then `command_query` with `:TRIGger:POSition?` again. **Did the number change?**
11. **At the scope:** the person takes the probe off the test signal, holds its tip to its own ground clip, and presses **SINGLE**. The scope should wait now. Ask `:TRIGger:STATus?` and `:TRIGger:POSition?`, three times.
12. **At the scope:** the person presses **RUN/STOP** while it still waits. Ask for both once more. Then `scope_capture(record="on_screen")`. **Is it the square wave from before, or something else?** **If a call gets no answer here,** write that down, since it's an answer too. The report can't confirm the driver then, and is just as welcome. <!-- untested: ds1000z-no-answer -->
13. **At the scope:** the probe goes back on the test signal, and the person presses **SINGLE**. Once the scope has stopped, ask for both again. Then `scope_configure(timebase={"offset_s": 0})`.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 4: new recordings

**The scope can't say whether a recording is new, so Beamfind compares the screen before and after.** These steps show how good that guess is. The panel stays alone, but where a step says otherwise.

14. `scope_configure(trigger={"mode": "auto"}, run=true)`, since **SINGLE** left the scope in its single mode. Then `scope_capture()` five times. **Expect:** each time `recording` is `new` and `trigger` is `trigger or Force key`, with the volts of step 6 and a rising edge at 0 s. **If one says `not known`, write down its first note.** <!-- untested: ds1000z-new-recording -->
15. **No trigger.** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches: **if it does,** take a higher level. Then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered, and the scope is stopped. Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `forced by Beamfind`, and a square wave. Its edge is anywhere, and only by chance at 0 s.
16. **At the scope:** `scope_capture(timeout_s=20)`, and the person watches the scope. Beamfind first forces one recording of its own, and then the scope waits. **Once it has waited for about 3 seconds,** the person presses **RUN/STOP** once. **Write down** whether it says `new` or `not known`, and all its notes. We expect `not known`, since nothing triggered. If it says `new`, the scope had begun to overwrite the old recording: that's what we most need to know. <!-- untested: ds1000z-new-recording -->
17. **A flat line.** The person takes the probe's tip off and holds it to its own ground clip. `scope_capture(timeout_s=2, if_no_trigger="force")`, three times. **Write down** `recording` each time: it depends on how much noise a quiet input has, and nobody knows that yet.
18. **An event.** `scope_configure(trigger={"level": 1})`, `scope_arm()`. The person puts the tip on the test signal, then `scope_fetch()`. **Expect:** `new`, with the first edge at 0 s.
19. `scope_configure(timebase={"seconds_per_div": 0.1}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** `new`. **Write down** how long it took. Then `seconds_per_div` 0.001.

## Part 5: the rest

20. `scope_configure(channels={"CH1": {"scale_per_div": 2}}, trigger={"mode": "auto"}, run=true)`. **SINGLE** left the scope in its single mode, so the trigger mode goes with it. Then step 6 again. **Expect:** the same volts as in step 6, to within 0.2 V.
21. `scope_configure(channels={"CH1": {"probe_ratio": 1}}, run=true)`, or 10 if the probe is at 1X. **Expect:** `also_changed` lists what moved with it, and a new screenshot shows the same. Then the right ratio and `scale_per_div` 1 again.
22. `scope_configure(trigger={"source": "line"})`, then `{"source": "CH1", "level": 1}`. **Expect:** both are taken.
23. `scope_configure(channels={"CH2": {"enabled": true}}, run=true)`, then `scope_configure(run=false)` and `scope_capture(record="on_screen")`. **Expect:** both channels, CH2 about 0 V.
24. `scope_configure(acquisition={"mode": "peak"}, run=true)`, then `high_resolution`, then `sample`. **Expect:** each is taken.
25. **At the scope:** the person turns the zoom on (press the horizontal scale knob). `scope_capture(record="on_screen")`. **Expect: refused,** and it says that the zoom is on. Then the zoom off again.
26. **A trace that leaves the screen.** `scope_configure(channels={"CH1": {"scale_per_div": 0.5, "offset": 0}}, trigger={"mode": "auto"}, run=true)`, then step 6 again. The top of the wave is now above the screen. **Write down** the highest volts and `clipped`: we don't know where the points of a real scope stop. Then `scale_per_div` 1 again.
27. Ten screenshots in a row, then `scope_status()`. **Expect:** ten whole pictures, and the scope still answers.

28. **The generator, only on an S model.** The person takes the probe off CH1 and connects the generator's first output to CH1 with a BNC cable. **At the scope:** a sine of 1 kHz and 1 V peak to peak, both outputs on. `scope_status()`. **Expect:** `outputs` says that `GEN1` and `GEN2` are on. Then `scope_gen_output_off(channels=["GEN1"])`. **Expect:** `GEN1` reads `off` and `GEN2` `on`, and CH1 is flat. **Write down** what the person sees. <!-- untested: ds1000z-generator -->
29. **A turn-off while the scope waits. At the scope:** the first output on again. `scope_configure(trigger={"source": "CH1", "level": 3, "mode": "normal"})`, which the signal never reaches, then `scope_arm()` and at once `scope_gen_output_off()`. **Expect:** both read `off`, and CH1 is flat. **Write down** how long it took, and whether the scope took it while it waited. Then the probe back on CH1. <!-- untested: ds1000z-generator -->

## Put it back

30. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. `scope_configure(run=true)` if it was running at the start, and `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md), with every answer from part 3, and call `bench_report`.

## One more, if you have a minute

**Only after the report.** This may cost the connection, and a report with a lost answer in it can't confirm the driver.

31. On a DS1202Z-E or DS1102Z-E with `CH2` in place of `CH3`: `scope_configure(run=false)`, then `scope_configure(channels={"CH3": {"enabled": true}})` and `scope_capture(channels=["CH3"], record="on_screen")`. **Write down** what comes, and add it to your issue: nobody knows what the scope sends for a channel that wasn't on. <!-- untested: ds1000z-no-answer -->
32. **The network port.** The person connects the scope to the network and leaves its USB cable in. Ask it with `bench_identify_network`, at the address in the scope's network settings. **Write down** whether it answers. If not, unplug the USB cable and ask again. Then have Claude take the USB entry out and add the scope by its address, and do steps 1 to 3 again. <!-- untested: ds1000z-network -->
