# Keysight 33210A and 33220A sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Keysight or Agilent 33210A or 33220A. No step sets more than 1 Vpp or 1 V.

**You may be the first to try this.** Beamfind's commands for these generators come from their two guides, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the Output key the whole time.** In doubt, use the power switch.

**What it shows:** the output goes on only after you approve, and really goes off, by tool, by timer and with `bench_safe`. Then it tries what we don't know yet.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 20 minutes | 1 |
| **Full sheet** | 1 to 4 | About 50 minutes | 6 |
| **On its network port, or by GPIB** | 5 | About 15 minutes more for each | 3 each |

The short version is worth sending by itself.

## What you need

- The generator, already in Beamfind's bench file, by USB. If it isn't there, type `/mcp__beamfind__setup` first.
- **Bench limits of −1 V to +1 V or wider, with the load `high_z`.**
- **A scope** with two inputs at 1 MΩ that take ±10 V. Two BNC cables, and its probe factor at 1X. No 50 Ω terminator anywhere.

## Wiring

**Nothing on the output until part 3 says so.** Then the output goes to the scope's input 1 and the **Sync** socket at the front to its input 2, and nothing else. Nothing on the sockets at the back. Sync can give logic pulses all the time, also with the output off.

## How to stop

**Say "stop" at any time.** Claude calls `gen_output_off()` first and asks questions afterwards.

**At the panel:** if the keys do nothing, press **Local** once, which is the **Graph** key. Then, if the **Output** key is lit, press it once. It toggles: pressed while it's dark, it turns the output on. Not sure? Use the power switch.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [generator sheet](generator.md#rules-for-claude) hold here too, with `gen` for `afg`. Also:

- **After every turn-on and turn-off, ask for the Output key and the scope before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.
- **Write down each note that says "fitted something",** with the call before it. If a call fails with an error that begins with -221, write down the whole text. That's worth sending. <!-- untested: k33220a-conflict-notes -->
- **At the panel, one thing at a time:** call nothing while the person is setting something there.

---

## Part 1: read it, with the output off

**1. Read everything.** `bench_scan()`, `bench_status()`, then `bench_reserve(instruments=["gen"], minutes=90, purpose="Bench sheet", label="Keysight 33220A sheet")`, then `gen_status()`.
- **Expect:** the model and firmware, and CH1 `off`. No note quotes an answer that Beamfind couldn't make sense of.
- **Write down** the `vid` and `pid` from the scan, the maker's name, the firmware, and CH1's `settings`. We expect `0957`, and `0407` for a 33220A or `1507` for a 33210A. Is the serial number more than zeros? Leave the number itself out. <!-- untested: k33220a-usb-id --> <!-- untested: k33220a-names -->
- **Ask:** "Is the Output key dark? What does the screen show for the waveform, frequency, amplitude, offset and load?"
- **If not:** the output is on: **Stop**. A sweep, a burst, modulation or the range hold is on: after step 2, ask the person to switch it off.

**2. Keep its settings.** The person stores them at the panel, under **Store/Recall**, **Store State**, in a place that's empty (A p. 47).

**3. The Output key, while Beamfind uses it.** Nothing is connected to the output. `gen_configure(shape="sine", frequency=1000, amplitude=1, offset=0)`.
- **Ask:** "Press the Output key once, briefly. Is it lit?" If nothing happened: "Press **Local** once, then the Output key again." **Write down** whether it took that. <!-- untested: k33220a-panel -->
- **Then:** `gen_status()`. **Expect:** `on`. Then the person presses it once more, with Local first if it needs that, and `gen_status()` says `off`.

## Part 2: set it, with the output off

**4. From one waveform to another.** `gen_configure(shape="sine", frequency=10000000)`, then `gen_configure(shape="ramp", frequency=1000)`, `gen_configure(shape="square", frequency=2000)` and `gen_configure(shape="dc", offset=0.5)`. <!-- untested: k33220a-conflict-notes -->
- **Expect:** no call fails, `after` has the values of the call, and `unexpected` is empty. The second one has a note that something was fitted to the new shape.
- **Ask, after each:** "What does the screen show?"

**5. A pulse.** `gen_configure(shape="pulse", frequency=1000, high=0.5, low=0, pulse_width=0.000001055)`.
- **Write down** `pulse_width` and `pulse_hold` in `after`. Is the width 1.055 µs, or 1.05 or 1.06? What does the screen show? <!-- untested: k33220a-steps -->
- **If the call gets no answer,** it says how to go on. Its firmware doesn't know one question. That's worth sending, with the firmware. Leave out what's with a pulse below. <!-- untested: k33220a-older-firmware -->

## Part 3: on, and off

**Now connect the scope,** with the key dark: the output to input 1 and Sync to input 2. Input 1 at 0.5 V a division, input 2 at 2 V, 200 µs a division, and the trigger on input 1.

**6. On, and off again. Prompt.** `gen_configure(shape="sine", frequency=1000, amplitude=1, offset=0)`, then `gen_preview_output_on(channels=["CH1"], timer_s=300)`, then `gen_output_on` with its `arguments`.
- **Before the call, ask:** "The prompt should name CH1 with a 1 kHz sine of 1 Vpp, and a timer of 300 seconds. Is anything unclear in it?"
- **Expect:** `on`. **Ask:** "Is the key lit? What does the scope show on each input?" It should be 1 V peak to peak on input 1. Twice or half of that means that the load doesn't match the wiring: **Stop**.
- **Then:** `gen_output_off()`. **Expect:** `off`, and `cannot_switch` names Sync. **Ask:** "Is the key dark, and is input 1 flat? Does input 2 still show pulses?" Something else than Beamfind says of the output is a **Stop**. **Write down** what Sync does. <!-- untested: k33220a-sync-after-off -->

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: what we don't know yet

**7. Levels while it's on. Prompt.** On again as in step 6. The prompt says between which two levels it may change, about −0.55 V and +0.55 V. Then the scope waits for a single event a little above the higher one on input 1, such as 0.65 V, and after that for one below −0.65 V. <!-- untested: k33220a-live-levels -->
- **Each time:** `gen_configure(amplitude=0.05)`, `gen_configure(amplitude=1)`, `gen_configure(amplitude=0.25, offset=0.3)`, `gen_configure(amplitude=1, offset=0)`.
- **Ask:** "Did the scope catch something?" It shouldn't. A peak there is worth sending most of all, with a picture.
- **Then:** `gen_output_off()`.

**8. An inverted output with an offset.** Off. `gen_configure(shape="square", frequency=1000, high=1, low=0)`. Then the person does this at the panel, since Beamfind refuses it: **Utility**, **Output Setup**, and **Normal** there to **Invert**. Then they press **Output**. <!-- untested: k33220a-inverted-offset -->
- **Ask:** "Between which two voltages is the square on input 1?" By the guides it's still 0 V and 1 V. **If it's −1 V and 0 V, the offset turns over too.** Either answer is worth sending.
- **Then:** `gen_output_off()`. **Expect:** `off`. Then the person sets it back to **Normal**.

**9. One at a time. Three prompts.** After each part `gen_output_off()`.
- **Five pulses:** `gen_configure(shape="pulse", frequency=10000, pulse_duty=50, high=1, low=0, burst=True, burst_cycles=5, trigger_source="manual")`, on as in step 6, then `gen_trigger()`, with the scope waiting for a single event. **Ask:** "How many pulses are there? What's the voltage before and after them?" <!-- untested: k33220a-burst-rests --> On a 33210A take `shape="square"` without `pulse_duty`.
- **Bursts by themselves, before the next prompt:** with the output off, `gen_configure(shape="sine", frequency=1000, amplitude=1, offset=0, burst=True, burst_cycles=100, trigger_source="timer", trigger_timer=0.5)`. **Expect:** it doesn't fail, though the generator's own period may be too short at first, and `trigger_timer` in `after` is 0.5. <!-- untested: k33220a-conflict-notes -->
- **A long sweep:** `gen_configure(shape="sine", amplitude=1, offset=0, burst=False, sweep=True, sweep_start=100, sweep_stop=2000, sweep_time=60, sweep_mode="manual")`, on, with the scope running all the time. Then `gen_trigger()`, and ten seconds after you sent that `gen_output_off()`. **Ask, right before the second one:** "Is the sine still getting faster?" **And after it:** "Did input 1 go flat at once?" **If `gen_trigger()` only answers after a minute,** or the sine wasn't getting faster any more, this step didn't show it: write that down. <!-- untested: k33220a-off-in-a-sweep -->
- **FM:** `gen_configure(sweep=False, fm=True, frequency=10000, fm_deviation=2000, fm_frequency=1)`, on. **Ask:** "Does the sine get faster and slower once a second?" Then `gen_output_off()` and `gen_configure(fm=False)`.

**10. The timer and `bench_safe`. Two prompts.** As in step 6, with `timer_s=60`. Don't touch anything.
- **Expect:** it goes off by itself after about a minute. **Ask:** "When did the key go dark?"
- **Then** on again with `timer_s=300`. Ask first: "`bench_safe` turns off every supply, generator and load in your bench file. Is that all right now?" On a yes, `bench_safe()`. **Expect:** `off`.

## Part 5: on its network port, or by GPIB

**11. Move it. Three prompts.** The output is off. Send the report on USB first, as at the end of this sheet. Then `bench_release(instruments=["gen"])`, and Claude takes the generator's entry out with `bench_file_edit`. The person takes the USB cable out and looks for the address under **Utility**, **I/O**. Then `bench_identify_network`, and add it as `gen` with the same limits. Restart Beamfind when Claude says so. Then steps 1, 3 and 6. **Say in the report which way it was.** <!-- untested: k33220a-network -->
- **By GPIB** you need an adapter that speaks VXI-11, with nothing else on it switched on. **At the end,** turn it on as in step 6. The person switches the generator off and on at its power switch, and presses **Output**. Then `gen_configure(frequency=2000)`. **Expect:** **Refused**, since a restart ends the approved range. Then `gen_output_off()`. That takes one more prompt. <!-- untested: k33220a-gpib -->

## Put it back

1. `gen_output_off()`, and the key is dark. Take the scope off.
2. The person recalls the settings from step 2 under **Store/Recall**. **Then they look at the key,** since the guide doesn't say whether that switches the output. **Write it down.**
3. `gen_status()`: `off`. Then `bench_release(instruments=["gen"])`.
4. Fill in the form in [result.md](result.md) and call `bench_report`. Say in it which part you got to.
