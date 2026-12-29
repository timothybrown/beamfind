# Scope sheet for the Siglent SDS800X HD, 1000X HD, 2000X HD and 2000X Plus

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** an SDS800X HD, SDS1000X HD, SDS2000X HD or SDS2000X Plus, over USB or its network port. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and takes recordings with the right volts and times. Part 3 answers what we'd most like to know: how good Beamfind's guess is that a recording is new.

It takes about 40 minutes, and parts 1 and 2 alone about 15. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save the setup on the scope first, and load it at the end.

## How to stop

**Say "stop."** The scope drives only its test signal, and Auxiliary Out on the back can pulse. **A 2000X's own generator stays off,** and only the scope's panel switches it. So nothing can be left on, and `bench_safe()` sends it nothing. Anybody can press Run/Stop at the panel.

## Rules for Claude

The rules in the [DS1000Z sheet](scope-ds1000z.md#rules-for-claude) hold here too.

## Before the first call

**At the scope, once:** a probe from CH1 to the scope's own test signal, nothing on the other inputs or on Auxiliary Out. **If a USB generator module is plugged in, take it off:** Beamfind can't see it or switch it off. **On a 2000X nothing is on the WaveGen connector,** and the Wave Gen key isn't lit. The time mode is YT, and zoom, history and sequence are off. CH1 isn't inverted and is in volts. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio.

## Part 1: read it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope.
2. `bench_reserve(instruments=["scope"], minutes=60, purpose="Bench sheet", label="SDS800X HD sheet")`.
3. `scope_status()`, then `scope_screenshot()`. **Expect:** a whole picture. The channels that are on, their scales, the probe's ratio, the time a division, and the trigger's source and level are the same in both. **Write down** what differs, and how long the picture took.

## Part 2: set it, and check volts and times

4. Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}},
       timebase={"seconds_per_div": 0.001, "record_length": 100000, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   On a scope with four channels, switch CH3 and CH4 off, too. **A 2000X has other lengths with one channel on:** ask it for a `record_length` of 200000 here and in step 16, and for 20000 at the end of step 16. **Expect:** each `accepted` is what was asked, or close to it. **If the record length wasn't taken, that's an answer that we need: write it down.**
5. `scope_screenshot()`. **Expect:** a steady square wave, with these settings. **Ask** the person whether the scope's screen shows the same.
6. `scope_capture()`. **Expect:** `new`, and the lowest and highest volts that the screen shows. **If they're off by 2 V, or by a large factor, that's a serious bug: write down** its `capture_id`, the numbers and all its notes. <!-- untested: sds800-volts -->
7. `capture_window(capture_id="<from step 6>", channel="CH1", start_s=-0.0005, stop_s=0.0005)`. **Expect:** a rising edge at 0 s.
8. **Which way does the time move?** `scope_configure(timebase={"offset_s": 0.002}, trigger={"mode": "auto"}, run=true)`. **Ask:** "Is the trigger's mark now left or right of the middle?" **Expect:** left, by two divisions. Then `scope_capture()`, and `capture_window` as in step 7. **Expect:** the edge is still at 0 s, and no note says that the times may be wrong. <!-- untested: sds800-delay-sign --> Then `offset_s` 0 again.
9. **Volts at other settings.** Three times `scope_configure` with `trigger={"mode": "auto"}, run=true` and then `scope_capture()`: with `scale_per_div` 2, with `offset` 0, and, only if the probe is at 10X, with `probe_ratio` 1 and `scale_per_div` 0.1. **Expect:** the volts of step 6 for the first two, and a tenth of them for the third, since Beamfind is told the wrong ratio there. <!-- untested: sds800-volts --> Then the settings of step 4 again.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 3: is a recording new?

**The scope can't say so, and Beamfind compares two recordings.** The panel stays alone, but where a step says otherwise.

10. `scope_capture()` five times. **Expect:** each time `recording` is `new` and `trigger` is `trigger or Force key`. **If one says `not known`, write down its first note.** <!-- untested: sds800-new-recording --> <!-- untested: sds800-read-twice -->
11. **No trigger.** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches: **if it does,** take a higher level. Then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered, and the scope is stopped. Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `forced by Beamfind`, and a square wave. **Write down** what `command_query(instrument="scope", command=":TRIGger:MODE?")` says now.
12. **At the scope:** `scope_capture(timeout_s=20)`, and the person watches the scope. Beamfind first forces one recording of its own, and then the scope waits. **Once it has waited for about 3 seconds,** the person presses **Run/Stop** once. **Write down** what comes. We expect that there's no recording, or `not known`. If it says `new`, that's what we most need to know. <!-- untested: sds800-new-recording -->
13. **An event.** The person takes the probe's tip off and holds it to its own ground clip. `scope_configure(trigger={"level": 1})`, `scope_arm()`. The person puts the tip on the test signal, then `scope_fetch()`. **Expect:** `new`, with the first edge at 0 s.
14. `scope_configure(timebase={"seconds_per_div": 0.1}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** `new`. **Write down** how long it took. Then `seconds_per_div` 0.001.

## Part 4: the rest

15. **The panel after a read. At the scope:** the person turns CH1's scale knob one step and back. **Ask:** "Does the panel work? Are the channels that were off still off?" <!-- untested: sds800-panel-lock -->
16. **A long recording.** `scope_configure(timebase={"record_length": 1000000}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** `new`. **Write down** its `points` and how long it took. <!-- untested: sds800-most-points --> Then `scope_status()`. **Expect:** the scope still answers. Then `record_length` 10000.
17. **From fast to slow.** `scope_configure(timebase={"seconds_per_div": 0.000001}, trigger={"mode": "auto"}, run=true)` and `scope_capture()`. Then `scope_configure(timebase={"seconds_per_div": 0.001})`, without `run`, and `scope_capture()` again. **Expect:** `new`, both times.
18. `scope_configure(channels={"CH2": {"enabled": true}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** both channels, CH2 about 0 V.
19. `scope_configure(acquisition={"mode": "peak"})`, then `sample`. **Expect:** each is taken.
20. **At the scope:** the person turns the zoom on. `scope_capture()`. **Expect: refused,** and it says that the zoom is on. Then the zoom off again.
21. **A trace that leaves the screen.** `scope_configure(channels={"CH1": {"scale_per_div": 0.5, "offset": 0}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. The top of the wave is now above the screen, or close to it. **Write down** the highest volts and `clipped`. <!-- untested: sds800-cut-off --> Then `scale_per_div` 1 again.
22. **A knob after the stop.** `scope_capture()`, then **at the scope** the person turns CH1's scale one step. `scope_capture(record="on_screen")`. **Write down** whether the volts are still those of the capture before, and all its notes. <!-- untested: sds800-old-settings -->
23. Ten screenshots in a row, then `scope_status()`. **Expect:** ten whole pictures, and the scope still answers.
24. **Its faster way to read. At the scope:** the person looks for WAV ACC in the SERVICE menu, and switches it on if it's there. Then `scope_capture()`. **Expect:** `new`. **Ask:** "Is WAV ACC off now? Does the screen show any message?" **Expect:** off, and no message. **Write down** the answers, or that there's no WAV ACC, and the firmware. <!-- untested: sds800-cache-off -->

25. **50 Ω, only on a 1000X HD or 2000X.** Nothing on CH2. `scope_configure(channels={"CH2": {"enabled": true, "impedance": "50ohm", "max_v": 1}})`, then `scope_screenshot()`. **Expect:** accepted, and the picture shows 50 Ω at CH2. Then `{"impedance": "1Mohm", "scale_per_div": 5}`. **Expect:** both taken.
26. **8 and 10 bits, only on a 2000X Plus. At the scope:** the person sets 8 bits. Steps 5 and 6. Then 10 bits, and the same. **Expect:** the same volts both times, and those of the screen. **Write down** what `command_query(instrument="scope", command=":ACQuire:RESolution?")` says each time, and whether the scope lets you change the bits while it's stopped. <!-- untested: sds2000-bits -->
27. **The generator, only on a 2000X.** `bench_safe()`. **Expect:** it names the WaveGen output under `cannot_switch`. <!-- untested: sds2000-wavegen --> It turns off the other instruments on this bench too.
28. **The other way in.** If you have both, add the scope by its other connection, and do steps 1 to 6 again. **Write down** its line of `lsusb` without the serial number. <!-- untested: sds-network --> <!-- untested: sds-usb-ids -->

## Put it back

29. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. `scope_configure(run=true)` if it was running at the start, and `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md), and call `bench_report`.
