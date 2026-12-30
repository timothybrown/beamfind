# Scope sheet for the Rigol MSO5000

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** an MSO5072, MSO5074, MSO5102, MSO5104, MSO5204 or MSO5354, over USB. **Nobody has tried these steps on a real scope yet.** They call it `scope`: use the name in the bench file.

**What it shows:** Beamfind reads the scope rightly, sets it, and gives the points of its screen with the right volts and times. It takes about 35 minutes, and steps 1 to 6 alone about 15. No step has an approval prompt of Beamfind's own.

**It changes the scope's settings, and Beamfind can't put them back.** To keep yours, save them to a file on the scope first (**Storage**), and load that at the end.

## How to stop

**Say "stop."** The scope drives only its test signal, and TRIG OUT on the back can pulse. **Its generator is the exception.** The person turns it on, in steps 13 to 15. `bench_safe()` or `scope_gen_output_off()` turns it off with the driver `rigol_mso5000_s`, and so does the scope's panel.

## Rules for Claude

The rules in the [DS1000Z sheet](scope-ds1000z.md#rules-for-claude) hold here too. **Never tell the person to press GI or GII but where a step says so:** each press switches an output on or off.

## Before the first call

**At the scope, once:** GI and GII are off, and no Bode plot runs. A probe from CH1 to the scope's own test signal, nothing on the other inputs, on GI, GII or TRIG OUT. XY, zoom, Auto ROLL and digital channels are off. Say whether the probe is at 1X or 10X. The steps say `10`: use its own ratio. **Also at hand:** a 1.5 V battery, and for the generator a BNC cable.

## Read it and set it

1. `bench_status()`. **Expect:** `scope` is `ok`, with its model and firmware, and a notice that the driver hasn't been tried on a real scope. <!-- untested: mso5000-usb-id --> With the driver `rigol_mso5000_s`, `GEN1` and `GEN2` are last read off. **If they're unknown or the scope is quarantined,** write that down and stop here. Then `scope_status()`. **Expect:** the channels, scales, time and trigger are those on the scope's screen. **Write down** what differs, and on an MSO5072 or MSO5102 with the option for four channels, how many it shows. <!-- untested: mso5000-four-channels -->
2. `bench_reserve(instruments=["scope"], minutes=45, purpose="Bench sheet", label="MSO5000 sheet")`.
3. Set it up:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": -2, "coupling": "dc"},
                 "CH2": {"enabled": false}},
       timebase={"seconds_per_div": 0.001, "record_length": 10000, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       acquisition={"mode": "sample"},
       run=true)
   ```

   **Expect:** each `accepted` is what was asked, or close to it. **Ask** the person whether the scope's screen shows these settings and a steady square wave.
4. `scope_capture()`. **Expect:** `new`, 1,000 points, and the lowest and highest volts that the screen shows. **If a channel is left out, write down the whole note.** <!-- untested: mso5000-step -->
5. `capture_window(capture_id="<from step 4>", channel="CH1", start_s=-0.0005, stop_s=0.0005)`. **Expect:** a rising edge at 0 s, within two points (10 µs each).
6. **Volts with a battery.** The person puts the probe's tip on the battery's plus, and its clip on the minus. For `scale_per_div` 0.5, 1 and 2, with `offset` 0 and then -1: `scope_configure(channels={"CH1": {...}}, trigger={"mode": "auto"}, run=true)`, then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** about 1.5 V each time. **Write down** the volts, and any note about steps. <!-- untested: mso5000-step --> Then the probe goes back on the test signal, `scale_per_div` 1 and `offset` -2.

## Is a recording new?

7. `scope_configure(trigger={"mode": "auto"}, run=true)`, then `scope_capture()` five times. **Expect:** each time `new`, and `trigger or Force key`. **If one says `not known`, write down its first note.** <!-- untested: mso5000-new-recording -->
8. **No trigger.** `scope_configure(trigger={"level": 3.8, "mode": "normal"}, run=true)`, which the signal never reaches, then `scope_capture(timeout_s=5)`. **Expect: refused,** nothing triggered. Then `scope_capture(timeout_s=2, if_no_trigger="force")`. **Expect:** `forced by Beamfind`. Then `level` 1 again.
9. **Slow. At the scope:** the person switches **Auto ROLL** on (**Horizontal**, **More**). `scope_configure(timebase={"seconds_per_div": 0.2}, trigger={"mode": "auto"}, run=true)`, then `scope_status()`. **Write down** the time mode that it says, and whether the trace moves from right to left. <!-- untested: mso5000-roll --> Then Auto ROLL off, and `scope_capture()`. **Expect:** `new`. Then `seconds_per_div` 0.001 again.

## The rest

10. `scope_configure(run=false)`, then `scope_configure(timebase={"record_length": 100000})`. **Expect: refused,** only while it runs. The same with `trigger={"mode": "auto"}, run=true`. **Expect:** it's taken. **At the scope:** stop it, and change the memory depth there. **Write down** whether the scope takes it. <!-- untested: mso5000-stopped-settings -->
11. `scope_configure(channels={"CH2": {"enabled": true, "scale_per_div": 0.5, "offset": 0.5}})`. **Expect:** all three are taken. Then CH2 off, and `scope_configure(channels={"CH2": {"scale_per_div": 2}})`. **Write down** whether it's taken. <!-- untested: mso5000-hidden-channel -->
12. `scope_screenshot()`. **Expect:** a whole picture with the right colours. **Write down** how long it took. <!-- untested: mso5000-picture --> <!-- untested: mso5000-usb-reads --> <!-- untested: mso5000-answers-in-time -->

**The generator, only with the driver `rigol_mso5000_s`.** <!-- untested: mso5000-bode --> The person takes the probe off CH1 and connects GI to CH1 with a BNC cable, with CH1's probe ratio at 1X.

13. `scope_configure(channels={"CH1": {"probe_ratio": 1, "scale_per_div": 1, "offset": 0}})`. **At the scope:** a sine of 1 kHz, 1 Vpp, no offset and High Z on GI, and the person switches GI on. `scope_status()`. **Expect:** `GEN1` is on and `GEN2` off. Then `scope_gen_output_off()`. **Expect:** both `off`, and CH1 is flat.
14. **A turn-off while the scope waits. At the scope:** GI on again. `scope_configure(trigger={"source": "CH1", "level": 3, "mode": "normal"})`, which the signal never reaches, then `scope_arm()` and at once `scope_gen_output_off()`. **Expect:** `off`, and CH1 is flat. **If one of the first two is refused, call `scope_gen_output_off()` all the same.**
15. **A Bode plot. It sends its sweep out of GI,** also while GI is off. So check first that GI goes to CH1 and to nothing else, and that nothing is on GII. **At the scope:** GII on, then a Bode plot with 20 mV. `scope_status()`. **Expect:** both are on. Then `scope_gen_output_off(channels=["GEN2"])`. **Expect:** `off`, and the plot has stopped. **Write down** whether GI and GII show as on at the scope after that. Then `scope_gen_output_off()`, and the probe goes back on CH1.

## Put it back

16. **At the scope:** the person loads the setup that they saved, or sets the scope as they like it. Then fill in the form in [result.md](result.md), and call `bench_report`.

**Only after the report,** if you have a few minutes: `scope_screenshot()` three times, then `scope_status()`. **Expect:** three whole pictures, and the scope still answers. <!-- untested: mso5000-usb-reads --> Then `bench_release(instruments=["scope"])`.
