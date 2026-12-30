# Scope sheet for the Siglent SDS1104X-E, SDS1204X-E, SDS1202X-E and SDS1104X-U

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** one of these four scopes, over its network port, or over USB with four channels. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and takes recordings with the right volts and times. **Step 4 comes first of all that matters:** it shows which way the scope counts its delay, which Siglent's guide and its owners have the other way round.

It takes about 40 minutes, and parts 1 and 2 alone about 15. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save the setup on the scope first, and load it at the end.

## How to stop

**Say "stop."** The scope drives only its test signal, and the Trigger Out connector on the back can pulse. So nothing can be left on, and `bench_safe()` sends it nothing. Anybody can press Run/Stop at the panel.

## Rules for Claude

The rules in the [DS1000Z sheet](scope-ds1000z.md#rules-for-claude) hold here too.

## Before the first call

**At the scope, once:** a probe from CH1 to the scope's own test signal, nothing on the other inputs or on the connector on the back. **If a USB generator module is plugged in, take it off:** Beamfind can't see it or switch it off. The time format is YT, and zoom, history and sequence are off. CH1 isn't inverted and is in volts. No other program uses the scope. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio.

## Part 1: read it, and the delay

1. `bench_status()`. **Expect:** `scope` is connected and `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope.
2. `bench_reserve(instruments=["scope"], minutes=60, purpose="Bench sheet", label="SDS1000X-E sheet")`.
3. `scope_status()`, then `scope_screenshot()`. **Expect:** a whole picture. The channels that are on, their scales, the probe's ratio, the time a division, and the trigger's source and level are the same in both. **Write down** what differs, and how long the picture took. <!-- untested: sds1000xe-picture --> <!-- untested: sds1000xe-usb-reads -->
4. **Which way does the delay count?** Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}},
       timebase={"seconds_per_div": 0.0001, "record_length": 14000, "offset_s": 0.0002},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   On a scope with four channels, switch CH3 and CH4 off, too. **If the record length wasn't taken, that's an answer that we need: write it down.** **Ask:** "Is the trigger's mark now left or right of the middle?" **We expect:** left, by two divisions, since `offset_s` above 0 shows what comes later. Then `scope_capture()`, and `capture_window(capture_id="<that one>", channel="CH1", start_s=-0.00045, stop_s=0.00045)`. **We expect:** the rising edge is at 0 s, and the falling one isn't in this window. **If the mark is on the right, or the edge is at 0.0004 or -0.0004 s, the sign is wrong: write down which.** <!-- untested: sds1000xe-delay-sign --> Then `scope_configure(timebase={"seconds_per_div": 0.001, "offset_s": 0}, trigger={"mode": "auto"}, run=true)`.

## Part 2: volts, times and lengths

5. `scope_screenshot()`, then `scope_capture()`. **Expect:** `new`, and the lowest and highest volts that the screen shows. **If they're off by 2 V, or by a large factor, that's a serious bug: write down** its `capture_id`, the numbers and all its notes. <!-- untested: sds1000xe-volts --> <!-- untested: sds1000xe-points -->
6. **Volts at other settings.** Three times `scope_configure` with `trigger={"mode": "auto"}, run=true` and then `scope_capture()`: with `scale_per_div` 2, with `offset` 0, and, only if the probe is at 10X, with `probe_ratio` 1 and `scale_per_div` 0.1. **Expect:** the volts of step 5 for the first two, and a tenth of them for the third, since Beamfind is told the wrong ratio there. <!-- untested: sds1000xe-volts --> Then step 4's channel settings again, with `trigger={"mode": "auto"}, run=true`.
7. **What a stopped scope ignores.** `scope_configure(run=false)`. `command_query(instrument="scope", command="TRMD?")`. **Write down** the answer. We expect `STOP`. Then `scope_configure(timebase={"record_length": 140000})`. **Expect: refused,** and it says that the scope has to run. **At the scope,** the person picks another memory depth in the ACQUIRE menu. **Ask:** "Did it take it, or show a message?" **Write down** the answer. <!-- untested: sds1000xe-stopped -->
8. **The dead end that isn't one.** **At the scope,** the person lets it run and picks 14M. `scope_capture()`. **Expect: refused,** with a call that sets `record_length` to 140000. Make exactly that call, then `scope_capture()` again. **Expect:** `new`, with 140,000 points. <!-- untested: sds1000xe-points -->

**That's the short version.** To end here, go to [Put it back](#put-it-back).

## Part 3: is a recording new?

**Beamfind can't ask the scope, and compares two recordings.** The panel stays alone, but where a step says otherwise. First `scope_configure(timebase={"record_length": 14000}, trigger={"mode": "auto"}, run=true)`.

9. `scope_capture()` five times. **Expect:** each time `recording` is `new` and `trigger` is `trigger or Force key`. **If one says `not known`, write down its first note.** <!-- untested: sds1000xe-new-recording -->
10. **No trigger.** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches: **if it does,** take a higher level. Then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered, and the scope is stopped. Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `forced by Beamfind`, and a square wave. **Look at it with `capture_window`: is there a false step in the wave? Write that down.** <!-- untested: sds1000xe-force -->
11. **At the scope:** `scope_capture(timeout_s=20)`, and the person watches the scope. Beamfind first forces one recording of its own, and then the scope waits. **Once it has waited for about 3 seconds,** the person presses **Run/Stop** once. **Write down** what comes. We expect that there's no recording, or `not known`. If it says `new`, that's what we most need to know. <!-- untested: sds1000xe-new-recording -->
12. **An event.** The person takes the probe's tip off and holds it to its own ground clip. `scope_configure(trigger={"level": 1, "mode": "normal"}, run=true)`, `scope_arm()`. The person puts the tip on the test signal, then `scope_fetch()`. **Expect:** `new`, with the first edge at 0 s. <!-- untested: sds1000xe-new-recording -->

## Part 4: the rest

13. `scope_configure(channels={"CH2": {"enabled": true}}, timebase={"record_length": 7000}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** both channels, CH2 about 0 V, with 7,000 points each. Then CH2 off again.
14. **A long recording.** `scope_configure(channels={"CH2": {"enabled": false}}, timebase={"seconds_per_div": 0.00005, "record_length": 1400000}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** `new`, with 700,000 points. **Write down** how long it took. <!-- untested: sds1000xe-most-points --> <!-- untested: sds1000xe-points --> <!-- untested: sds1000xe-usb-reads --> Then `scope_status()`. **Expect:** the scope still answers. Then the settings of step 5 again.
15. **A knob after the stop.** `scope_capture()`, then **at the scope** the person turns CH1's scale one step. `scope_capture(record="on_screen")`. **Write down** whether the volts are still those of the capture before, and all its notes. The same with the time. <!-- untested: sds1000xe-old-settings -->
16. **A trace that leaves the screen.** `scope_configure(channels={"CH1": {"scale_per_div": 0.5, "offset": 0}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. The top of the wave is now above the screen, or close to it. **Write down** the highest volts and `clipped`. <!-- untested: sds1000xe-cut-off --> Then `scale_per_div` 1 again.
17. **The other way in,** only with four channels. If you have both, add the scope by its other connection, and do steps 1 to 5 again. **Write down** its line of `lsusb` without the serial number. <!-- untested: sds1000xe-network --> <!-- untested: sds1000xe-usb-ids -->

## Put it back

18. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. `bench_release(instruments=["scope"])`. Then fill in the form in [result.md](result.md), and call `bench_report`.
