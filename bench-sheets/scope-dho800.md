# Scope sheet for the Rigol DHO800 and DHO900

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** a DHO802, DHO804, DHO812, DHO814, DHO824, DHO914, DHO924, DHO914S or DHO924S, over USB. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and gives the points of its screen with the right volts and times. Part 3 answers what we'd most like to know: how good Beamfind's guess is that a recording is new.

It takes about 50 minutes, and parts 1 and 2 alone about 15. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save them to a file on the scope first (**Storage**), and load that at the end.

## How to stop

**Say "stop."** The scope drives only its test signal, and AUX OUT on the back can pulse. So nothing can be left on, and `bench_safe()` skips it. **An S model's generator is the exception.** The person turns it on, in steps 23 to 25. `bench_safe()` or `scope_gen_output_off()` turns it off, and so does the scope's panel. Anybody can press RUN/STOP at the panel.

## Rules for Claude

The rules in the [DS1000Z sheet](scope-ds1000z.md#rules-for-claude) hold here too.

## Before the first call

**At the scope, once:** on an S model, the generator's output and the Bode plot are off. A probe from CH1 to the scope's own test signal, nothing on the other inputs or on AUX OUT. XY, zoom, recording and playback are off. CH1 isn't inverted, is in volts, and its trace is where its offset puts it. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio. **Also at hand:** a 1.5 V battery.

## Part 1: read it

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope. On an S model, `outputs` has `GEN1`, last read off. **If it says unknown or the scope is quarantined,** the scope may not answer the question about its Bode plot: write that down and stop here. <!-- untested: dho800-generator --> <!-- untested: dho800-dho900-usb-id -->
2. `bench_reserve(instruments=["scope"], minutes=60, purpose="Bench sheet", label="DHO800 sheet")`.
3. `scope_status()`. **Expect:** the channels that are on, their scales, the probe's ratio, the time a division, and for an edge trigger its source and level, are the same as on the scope's screen. **Write down** what differs.

## Part 2: set it, and check volts and times

4. Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}},
       timebase={"seconds_per_div": 0.001, "record_length": 10000, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   On a scope with four channels, switch CH3 and CH4 off, too. **Expect:** each `accepted` is what was asked, or close to it. **Ask** the person whether the scope's screen shows these settings and a steady square wave.
5. `scope_capture()`. **Expect:** `new`, 1,000 points, and the lowest and highest volts that the screen shows. **If a channel is left out, write down the whole note:** its numbers are what we need. <!-- untested: dho800-byte-order --> **If the volts are off by 2 V, or by a large factor, that's a serious bug:** write down its `capture_id` and the numbers.
6. `capture_window(capture_id="<from step 5>", channel="CH1", start_s=-0.0005, stop_s=0.0005)`. **Expect:** a rising edge at 0 s, within two points (10 µs each).
7. `scope_configure(timebase={"offset_s": 0.002}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`, and `capture_window` as in step 6. **Expect:** the edge is still at 0 s. Then `offset_s` 0 again.
8. **Volts with a battery.** The person puts the probe's tip on the battery's plus, and its clip on the minus. `scope_configure(channels={"CH1": {"offset": 0}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture(timeout_s=2, if_no_trigger="force")`. The same with `offset` -1. **Expect:** about 1.5 V both times. <!-- untested: dho800-byte-order --> Then the probe goes back on the test signal, and `offset` -2.

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 3: is a recording new?

**The scope can't say so, and Beamfind compares two recordings.** The panel stays alone, but where a step says otherwise.

9. `scope_configure(trigger={"mode": "auto"}, run=true)`, then `scope_capture()` five times. **Expect:** each time `recording` is `new` and `trigger` is `trigger or Force key`. The first says that the trigger mode was set to normal. **If one says `not known`, write down its first note.** <!-- untested: dho800-new-recording --> <!-- untested: dho800-read-twice --> Then `scope_status()`: **write down** the trigger mode.
10. **No trigger.** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches: **if it does,** take a higher level. Then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered, and the scope is stopped. Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `forced by Beamfind`, and a square wave.
11. **An event.** The person takes the probe's tip off and holds it to its own ground clip. `scope_configure(trigger={"level": 1})`, `scope_arm()`. The person puts the tip on the test signal, then `scope_fetch()`. **Expect:** `new`, with the first edge at 0 s.
12. **Slow, with roll off. At the scope:** the person switches roll off. `scope_configure(timebase={"seconds_per_div": 0.1}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** `new`. **Write down** how long it took. The points are too far apart to show the test signal's own edges.
13. **Slow, with roll. At the scope:** the person allows roll again. `scope_configure(trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect: refused,** and it says that the scope is in roll mode. **Ask** whether the trace moves across the screen from right to left now, then `command_query(instrument="scope", command=":TIMebase:MODE?")`. **Write down** both answers. <!-- untested: dho800-roll --> Then `scope_configure(timebase={"seconds_per_div": 0.001}, trigger={"mode": "auto"}, run=true)`. **Expect:** it's taken, and `scope_capture()` works again.

## Part 4: the rest

14. `scope_configure(channels={"CH2": {"enabled": true}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** both channels, CH2 about 0 V. Then CH2 off again.
15. `scope_capture(channels=["CH2"], record="on_screen")`. **Expect: refused,** CH2 is off.
16. `scope_configure(acquisition={"mode": "peak"})`, then `sample`. **Expect:** each is taken.
17. `scope_configure(timebase={"record_length": 1000000})`, then `"auto"`. **Expect:** each is taken. **Write down** `accepted` for `"auto"`. <!-- untested: dho800-read-back -->
18. **At the scope:** the person turns the zoom on. `scope_capture()`. **Expect: refused,** and it says that the zoom is on. Then the zoom off again.
19. **A trace that leaves the screen.** `scope_configure(channels={"CH1": {"scale_per_div": 0.5, "offset": 0}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. The top of the wave is now above the screen, or close to it. **Write down** the highest volts and `clipped`. <!-- untested: dho800-clipped --> Then `scale_per_div` 1 again.

20. **From slow to fast.** `scope_capture()`, which leaves the scope stopped, then `scope_configure(timebase={"seconds_per_div": 0.000001})`. **Write down** whether it's taken. <!-- untested: dho800-stopped-time --> If it's refused, the message says to call again with `run` true and a trigger mode: do that, with `trigger={"mode": "auto"}, run=true`. **Expect:** it's taken then. Then `seconds_per_div` 0.001, with `trigger={"mode": "auto"}, run=true`.
21. **A slow screen while it runs.** `scope_configure(timebase={"seconds_per_div": 0.1}, trigger={"mode": "auto"}, run=true)`, and right after it `scope_capture(record="on_screen")`. **Write down** what comes. If it's refused, `scope_configure(run=false)`, and the same capture again. **Expect:** it works then. Then `seconds_per_div` 0.001 again.
22. **SINGLE in auto.** `scope_configure(trigger={"level": 3.8, "mode": "auto"}, run=true)`, which the signal never reaches. **At the scope:** the person presses the key for a single recording and waits 10 seconds. **Write down** whether the scope still waits for its trigger then, or stopped by itself. <!-- untested: dho800-normal-mode --> Then `scope_configure(trigger={"level": 1, "mode": "auto"}, run=true)`.

23. **The generator, only on an S model.** The person takes the probe off CH1 and connects AFG OUT on the back to CH1 with a BNC cable. **At the scope:** a sine of 1 kHz and 1 V, the output on, and the probe ratio of CH1 at 1X. `scope_status()`. **Expect:** `outputs` says that `GEN1` is on. **Write down** the volts that `scope_capture()` gives, from the lowest to the highest: about 1 V means that the scope's volts are for an open output, about 2 V that they're for 50 Ω. <!-- untested: dho800-generator-volts --> Then `scope_gen_output_off()`. **Expect:** `off`, and CH1 is flat. <!-- untested: dho800-generator -->
24. **A turn-off while the scope waits. At the scope:** the output on again. `scope_configure(trigger={"source": "CH1", "level": 3, "mode": "normal"})`, which the signal never reaches, then `scope_arm()` and at once `scope_gen_output_off()`. **Expect:** `off`, and CH1 is flat. **Write down** how long it took, and whether the scope took it while it waited. <!-- untested: dho800-generator -->
25. **A Bode plot. At the scope:** the person starts one, with 20 mV, and it runs. `scope_status()`. **Expect:** `GEN1` is on. Then `scope_gen_output_off()`. **Expect:** `off`, the plot has stopped, and CH1 is flat. **Write down** what the person sees on CH1, and whether the generator's own output shows as on after that. Then the Bode plot off, the probe back on CH1, and its ratio. <!-- untested: dho800-generator -->

## Put it back

26. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. `scope_configure(run=true)` if it was running at the start. If you go on with the two below, all this waits until after them. Then fill in the form in [result.md](result.md), and call `bench_report`.

## Two more, if you have a few minutes

**Only after the report.** Each of these may cost the connection, and a report with a lost answer in it can't confirm the driver.

**A Stop in the wait. At the scope:** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches. Then `scope_capture(timeout_s=20)`, and the person watches the scope. Beamfind first forces one recording of its own, and then the scope waits. **Once it has waited for about 3 seconds,** the person presses **RUN/STOP** once. **Write down** what comes. We expect `not known`, or that there's nothing to read. If it says `new`, that's what we most need to know. <!-- untested: dho800-new-recording --> If the scope doesn't answer any more, go by the [rules](scope-ds1000z.md#rules-for-claude).

**Pictures over USB.** A picture is the largest thing that Beamfind reads from this scope, and nobody has said whether one comes over USB. `scope_screenshot()`, three times, then `scope_status()`. **Expect:** three whole pictures, and the scope still answers. <!-- untested: dho800-usb-reads --> **If it doesn't,** call `scope_status()` once more, and only then unplug the USB cable and plug it in again. **Write down** which of the two helped.

Add both answers to your issue. The person sets the scope as they like it, and then `bench_release(instruments=["scope"])`.
