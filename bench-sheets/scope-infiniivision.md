# Scope sheet for the Keysight InfiniiVision 2000 X, 3000 X and 3000T

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a DSO-X or MSO-X 2002A to 2024A, 3012A to 3104A or 3012T to 3104T, over USB or its network module. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and tells a new recording by the scope's own marks. **Part 2 matters most.** It takes about 40 minutes, and parts 1 and 2 alone about 20. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save the setup on the scope first, and load it at the end.

## How to stop

**Say "stop."** Claude calls `bench_safe()`, which switches the scope's generator off if it has the driver ending in `_s`. Its test signal stays on, and TRIG OUT on the back can pulse. Anybody can press Run/Stop at the panel.

## Rules for Claude

The rules in the [DS1000Z sheet](scope-ds1000z.md#rules-for-claude) hold here too.

## Before the first call

**At the scope, once:** a probe from CH1 to the Demo 2 terminal, which has the test signal for probes, and nothing on the other inputs, on Gen Out or on TRIG OUT. **The Wave Gen key isn't lit. If it is, the person presses it once,** and it goes dark. The licence for the generator is under [Help] > About Oscilloscope: with it the scope's `driver` is `keysight_infiniivision_s`. The time mode is Normal, zoom and segments are off, CH1 isn't inverted and is in volts. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio.

## Part 1: read it and set it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope. **Write down** the model and the firmware, and over USB the scope's line of `lsusb` without the serial number. Over the network, write down how long the first answer took. <!-- untested: infiniivision-names --> <!-- untested: infiniivision-usb-ids --> <!-- untested: infiniivision-network -->
2. `bench_reserve(instruments=["scope"], minutes=60, purpose="Bench sheet", label="InfiniiVision sheet")`.
3. `scope_status()`, then `scope_screenshot()`. **Expect:** a whole picture. The channels that are on, their scales, the probe's ratio, the time a division, and the trigger's source and level are the same in both. **Write down** what differs, whether the colours are inverted, and how long it took. <!-- untested: infiniivision-picture -->
4. **Volts and times.**

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": 1, "coupling": "dc"},
                 "CH2": {"enabled": false}},
       timebase={"seconds_per_div": 0.0001, "offset_s": 0.0002},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "normal"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   On a scope with four channels, switch CH3 and CH4 off, too. **Expect:** each setting is taken as asked. If a number reads back a little off, write it down. <!-- untested: infiniivision-read-back --> **Ask:** "Is the trigger's mark left or right of the middle?" **We expect:** left, by two divisions. Then `scope_capture()`, and `capture_window(capture_id="<that one>", channel="CH1", start_s=-0.00025, stop_s=0.00025)`. **We expect:** a rising edge at 0 s, and the lowest and highest volts that the screen shows. **If the notes say that the volts or times don't fit the settings, write that down,** and the `YMULT` that `capture_info` gives. <!-- untested: infiniivision-times --> <!-- untested: infiniivision-codes -->

## Part 2: is a recording new?

The panel stays alone, but where a step says otherwise.

5. `scope_capture()` five times. **Expect:** each time `recording` is `new` and `trigger` is `trigger or Force key`. **If one says `not known`, write down its first note:** that's what we most need to know. **Write down** about how long each took. <!-- untested: infiniivision-marks -->
6. **No trigger.** `scope_configure(trigger={"level": 3.8})`, which the signal never reaches: **if it does,** take a higher level. Then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered, and the scope is stopped. Then `scope_capture(record="on_screen")`. **Write down** what comes. <!-- untested: infiniivision-no-recording --> Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `new` and `forced by Beamfind`. <!-- untested: infiniivision-marks -->
7. **The same in auto.** `scope_configure(trigger={"mode": "auto"})`, then `scope_capture(timeout_s=5)`. **Expect: refused** again. **If a recording comes, a single in auto ends without a trigger: write that down.** <!-- untested: infiniivision-single-in-auto -->
8. **Stop at the panel:** `scope_capture(timeout_s=20)`, and once the scope has waited for about 3 seconds the person presses **Run/Stop** once. **Expect:** `not known`, since a key was pressed, or that there's no recording. <!-- untested: infiniivision-marks -->
9. **A key that changes nothing:** `scope_capture(timeout_s=10, if_no_trigger="force")`, and after about 3 seconds the person presses **Help** once, and nothing more. **Expect:** `new`. <!-- untested: infiniivision-marks -->
10. **An event.** The person takes the probe's tip off and holds it to its own ground clip. `scope_configure(trigger={"level": 1, "mode": "normal"})`, `scope_arm()`. The person puts the tip on the test signal, then `scope_fetch()`. **Expect:** `new`, with the first edge at 0 s.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 3: the rest

11. **A running scope.** `scope_configure(run=true)`, then `scope_capture(record="on_screen")`. **Expect:** `not known`, a condensed record of 62,500 points at most, and the right volts and times. <!-- untested: infiniivision-condensed -->
12. **Peak and high resolution.** `scope_configure(acquisition={"mode": "peak"}, run=true)`, `scope_capture()`, then the same with `high_resolution`, and `sample` again. **Expect:** the signal's own frequency in both, and in peak the points in pairs. **If the times are off by two, write that down.** <!-- untested: infiniivision-peak-pairs --> <!-- untested: infiniivision-high-resolution -->
13. **A long recording.** `scope_configure(timebase={"seconds_per_div": 0.005, "offset_s": 0})`, then `scope_capture()`. **Write down** how many points came and how long it took. Then `scope_status()`. **Expect:** the scope still answers. <!-- untested: infiniivision-speed --> <!-- untested: infiniivision-short-preamble -->
14. **A knob after the stop.** `scope_capture()`, then **at the scope** the person turns CH1's scale one step. `scope_capture(record="on_screen")`. **Write down** whether the volts are still those of the capture before, and all its notes. The same with the time. <!-- untested: infiniivision-other-settings -->
15. **50 Ω,** only on a 3000 X or 3000T, and **only with nothing on CH2:** `scope_configure(channels={"CH2": {"enabled": true, "impedance": "50ohm", "max_v": 1}})`, then back with `"1Mohm"`. **Expect:** both are taken, and the scope shows them. <!-- untested: infiniivision-50-ohms -->
16. **XY and a TV trigger.** **At the scope,** the person sets the time mode to XY. `scope_status()`. **Expect:** it answers, with no time per division. Then Normal again, and the trigger type Video, if the scope has it. `scope_status()`. **Expect:** it answers. Then Edge again. <!-- untested: infiniivision-not-valid -->

## Part 4: the generator, only with its option

**Nothing is connected to Gen Out.**

17. `scope_status()`. **Expect:** GEN1 is off. **At the scope,** the person presses **Wave Gen** once, so that it's lit. `scope_status()`. **Expect:** GEN1 is on. **If it says anything else, press Wave Gen again until it's dark, and end this part.** <!-- untested: infiniivision-generator -->
18. `scope_gen_output_off()`. **Expect:** GEN1 is off, and the key is dark. **Write down** if only one of the two is so. Then the same once more with `bench_safe()`.
19. **A stop during a recording.** The person presses **Wave Gen** again. `scope_configure(trigger={"level": 3.8, "mode": "normal"})`, `scope_arm()`, and then `scope_gen_output_off()`. **Expect:** GEN1 is off within a second or two. <!-- untested: infiniivision-generator -->
20. **The options.** `command_query(instrument="scope", command="*OPT?")`. **Write down** the answer, and whether the generator's licence is a trial. <!-- untested: infiniivision-options -->

## Put it back

21. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md), and call `bench_report`.
