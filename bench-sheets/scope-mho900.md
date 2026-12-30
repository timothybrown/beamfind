# Scope sheet for the Rigol MHO900 and MHO98

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** an MHO934, MHO954, MHO984 or MHO98, over USB. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and gives the points of its screen with the right volts and times. It takes about 35 minutes, and steps 1 to 6 alone about 15. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save them to a file on the scope first (**Storage**), and load that at the end.

## How to stop

**Say "stop."** The scope drives only its test signal, and AUX OUT on the back can pulse. **Its generator is the exception.** The person turns it on, in steps 12 to 14. `bench_safe()` or `scope_gen_output_off()` turns it off with the driver `rigol_mho900_s`, and so does the scope's panel.

## Rules for Claude

The rules in the [DS1000Z sheet](scope-ds1000z.md#rules-for-claude) hold here too.

## Before the first call

**At the scope, once:** GI and GII are off, and no Bode plot runs. **All inputs are at 1 MΩ.** A probe from CH1 to the scope's own test signal, nothing on the other inputs, on GI, GII or AUX OUT. XY, zoom, roll and digital channels are off. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio. **Also at hand:** a second probe, a 1.5 V battery, and for the generator a BNC cable.

## Read it and set it

1. `bench_status()`. **Expect:** `scope` is `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope. **Write down** the ID that `lsusb` shows for it. <!-- untested: mho900-usb-id --> With the driver `rigol_mho900_s`, `GEN1` and `GEN2` are last read off. **If they're unknown or the scope is quarantined,** write that down and stop here. Then `scope_status()`. **Expect:** the channels, their input at 1 MΩ, the scales, time and trigger are those on the scope's screen. **Write down** what differs.
2. `bench_reserve(instruments=["scope"], minutes=45, purpose="Bench sheet", label="MHO900 sheet")`.
3. Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}, "CH3": {"enabled": false}, "CH4": {"enabled": false}},
       timebase={"seconds_per_div": 0.001, "record_length": 10000, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   **Expect:** each `accepted` is what was asked, or close to it. **Ask** the person whether the scope's screen shows these settings and a steady square wave.
4. `scope_capture()`. **Expect:** `new`, 1,000 points, and the lowest and highest volts that the screen shows. **If a channel is left out, write down the whole note.**
5. `capture_window(capture_id="<from step 4>", channel="CH1", start_s=-0.0005, stop_s=0.0005)`. **Expect:** a rising edge at 0 s, within two points (10 µs each).
6. **Volts with a battery.** The person puts the probe's tip on the battery's plus, and its clip on the minus. `scope_configure(channels={"CH1": {"offset": 0}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture(timeout_s=2, if_no_trigger="force")`. The same with `offset` -1. **Expect:** about 1.5 V both times. Then the probe goes back on the test signal, and `offset` -2.

## Is a recording new, and whose is it?

7. `scope_configure(trigger={"mode": "auto"}, run=true)`, then `scope_capture()` five times. **Expect:** each time `new`, and `trigger or Force key`. **If one says `not known`, write down its first note.**
8. **No trigger.** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches: if it does, take a higher level. Then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered. Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `forced by Beamfind`. Then `level` 1 again.
9. **A trigger on a channel that's off.** The second probe goes from CH2 to the battery. `scope_configure(channels={"CH1": {"enabled": false}, "CH2": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": 0}}, trigger={"source": "CH1", "mode": "auto"}, run=true)`, then `scope_capture()`. **Expect:** the first note warns that CH2 may hold another channel's signal. **Write down whether CH2 is the battery's flat line, or CH1's square wave.** <!-- untested: mho900-mixed-channels --> Then CH1 on and CH2 off again.

## The rest

10. **A trace that leaves the screen.** `scope_configure(channels={"CH1": {"scale_per_div": 0.2, "offset": 0}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture()`. **Write down** the highest volts, `clipped`, and any note about the ends of the range. <!-- untested: mho900-clipped --> Then `scale_per_div` 1 again.
11. `scope_screenshot()`. **Expect:** a whole picture. **Write down** how long it took. <!-- untested: mho900-answers-in-time -->

**The generator, only with the driver `rigol_mho900_s`.** <!-- untested: mho900-two-outputs --> The person takes the probe off CH1 and connects GI on the back to CH1 with a BNC cable, with CH1's probe ratio at 1X and its input at 1 MΩ.

12. `scope_configure(channels={"CH1": {"probe_ratio": 1, "scale_per_div": 1, "offset": 0}})`. **At the scope:** a sine of 1 kHz, 1 Vpp, no offset and High Z on GI, and the person switches GI on. `scope_status()`. **Expect:** `GEN1` is on and `GEN2` off. Then `scope_gen_output_off()`. **Expect:** both `off`, and CH1 is flat.
13. **A turn-off while the scope waits. At the scope:** GI on again. `scope_configure(trigger={"source": "CH1", "level": 3, "mode": "normal"})`, which the signal never reaches, then `scope_arm()` and at once `scope_gen_output_off()`. **Expect:** `off`, and CH1 is flat. **If one of the first two is refused, call `scope_gen_output_off()` all the same.**
14. **A Bode plot. It sends its sweep out of the generator, also while GI and GII are off.** So check first that GI goes to CH1 and to nothing else, and that nothing is on GII. **At the scope:** GII on, then a Bode plot with 20 mV. `scope_status()`. **Expect:** both are on. Then `scope_gen_output_off(channels=["GEN2"])`. **Expect:** `off`, and the plot has stopped. **Write down** whether GI and GII show as on at the scope after that. Then `scope_gen_output_off()`, and the probe goes back on CH1.

## Put it back

15. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. Then fill in the form in [result.md](result.md), and call `bench_report`. Then `bench_release(instruments=["scope"])`.
