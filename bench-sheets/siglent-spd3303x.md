# Siglent SPD3303X sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Siglent SPD3303X or SPD3303X-E, over USB. No step sets more than 5 V or 0.5 A.

**You may be the first to try this.** Beamfind's commands for these supplies come from Siglent's quick start, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the supply's power switch the whole time.** In doubt, use it at once.

**What it shows:** whether an output is really off when the supply says so. An owner's CH2 once stayed on after two quick turn-offs. The full sheet also tries CH3, series and parallel, the keys, the timer, a pulled cable and the power switch.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 and 2 | About 15 minutes | 4 |
| **Full sheet** | 1 to 4 | About 45 minutes | 9, and one more for step 11 |

## What you need

- The supply, already in Beamfind's bench file, with limits of 6 V and 1 A or more on CH1 and CH2. If it isn't there, type `/mcp__beamfind__setup` first.
- **A multimeter,** set to DC volts.
- Only for step 11: a 10 Ω resistor that takes 5 W.

## Wiring

**Take everything off all three outputs, and put the multimeter where a step says.** Never a battery.

## How to stop

**In doubt, use the supply's power switch. Don't wait for Claude.** Otherwise say "stop". Claude calls `psu_output_off()` first and asks questions afterwards.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [Rigol sheet](rigol-dp800.md#rules-for-claude) hold here too, with `psu` for `supply`. CH3 is never in a result: ask the person for its light. **After every turn-on and turn-off, ask for the lights of the On/Off keys and the meter before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.

---

## Part 1: read it and set it, with the outputs off

**1. Read everything.** `bench_status()`, then `psu_status(full=true)`.
- **Expect:** the model and firmware, CH1 and CH2 `off`, and `movers` empty. <!-- untested: spd-usb-ids --> No note says that an answer made no sense.
- **Ask:** "Is every On/Off light off? Does the screen show Ser, Para, a timer or a lock?" **Write down** the volts and amps that are set, to put back at the end, and the `amps` of both outputs. <!-- untested: spd-volts-witness -->
- **If not:** if an output is on, **Stop**. If the first read of CH1 fails, write that down and end the sheet here: that's worth sending.

**2. Set them.** `psu_configure(channel="CH1", volts=5, amps=0.5)`, then the same with `volts=3.333, amps=0.123`, then with `volts=3.33, amps=0.12`. Then CH2, with the same numbers.
- **Expect:** each result gives the same numbers back. Only an SPD3303X-E says that 3.333 and 0.123 went down to 3.33 and 0.12. <!-- untested: spd-steps -->
- **Ask:** "Does the screen show 3.33 V and 0.12 A for both?"

## Part 2: does off mean off?

**3. CH1 on and off. Prompt.** The meter is on CH1. `psu_preview_output_on(channels=["CH1"], timer_s=300)`, then `psu_output_on` with its `arguments`. Then `psu_output_off(channels=["CH1"])`.
- **Before the call, ask:** "The prompt should name CH1 alone, at 3.33 V and 0.12 A, with a timer of 300 seconds. Is anything unclear in it?"
- **After the turn-on, ask:** "Is CH1's light on? What does the meter show?" **Expect:** CH1 `on`, about 3.33 V.
- **After the turn-off, ask:** "Is the light off? About how long did the meter take to fall under 0.5 V?" **Expect:** CH1 `off`, and near 0 V. <!-- untested: spd-volts-fall -->
- **If not:** **Stop**.

**4. Both off by one call, three times. Prompt, each time.** The meter goes on CH2. Preview `channels=["CH1", "CH2"]` with `timer_s=300`, turn both on, then `psu_output_off()` without channels.
- **After each turn-off, ask:** "Are both lights off? What does the meter show?" **Expect:** both `off`, the lights out, and near 0 V. <!-- untested: spd-off-caveat -->
- **If not: if a light stays on while Beamfind says off, Stop, and send that.** It's what we most need to know.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 3: CH3, the modes, the keys and the timer

**5. CH3.** The meter goes on CH3. The person turns CH3 on at its own On/Off key. Then `psu_output_off()`.
- **Ask:** "Did CH3's light go out? What does the meter show?" <!-- untested: spd-ch3-off --> **Expect:** out, near 0 V, and CH3 under `cannot_switch`.

**6. Series and parallel, with everything off.** The person presses **Ser**. `psu_status(full=true)`, then `command_query(instrument="psu", command="SYSTem:STATus?")`, then `psu_configure(channel="CH1", volts=3.33)`, which is what CH1 is set to already. Then the same with **Para**. Then back to neither, and only `psu_status(full=true)`: set nothing then.
- **Expect:** `movers` says that series or parallel mode is on, and the setting is refused. **Write down** both status words. <!-- untested: spd-independent-only -->
- **Ask, at the end:** "Is neither lit now, and is every output off?"

**7. A live change and the timer. Prompt, twice.** The meter goes back on CH1. Turn CH1 on as in step 3, then `psu_set_live(channel="CH1", expect_before={"volts": 3.33, "amps": 0.12}, volts=4, timer_s=60)`.
- **Ask:** "What does the meter show? Did the light go out in between?" **Expect:** about 4 V, and it stayed on.
- Then don't touch anything. **Expect:** it goes off by itself after about a minute. **Ask** for the light and the meter.

**8. The keys. Prompt.** Turn CH1 on with `timer_s=300`, then `psu_status()`. Right after it, the person presses CH1's On/Off key once.
- **Ask:** "Did the key work?" <!-- untested: spd-keys --> If CH1 is off now, the person presses it once more, so that it's on.
- The person holds the lock key until a lock shows, and tries CH1's key again. Then `psu_output_off()`. **Expect:** CH1 `off`, the light out, though the keys are locked. The person holds the lock key until the lock is gone.

**Now make the report, before part 4.** Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. It names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again.
- **Why now:** a lost cable can leave an error in the log, and a report with an error in it can't confirm your model.

## Part 4: faults

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**9. A pulled cable. Prompt.** Turn CH1 on with `timer_s=60`. The person pulls the USB cable at the supply and waits two minutes.
- **Ask:** "Is the output still on?" **We expect that it is.** Plug the cable in again and wait 30 seconds.
- **Expect:** it goes off by itself. If it doesn't, `psu_output_off()`, and in doubt the power switch.

**10. The power switch. Prompt.** Turn CH1 on with `timer_s=300`. The person turns CH3 on at its key, switches the supply off, waits 5 seconds and switches it on again.
- **Ask:** "Which lights are on now? What does the meter show?" <!-- untested: spd-power-on --> Then `psu_output_off()`, and `psu_status()`. **Expect:** both `off`. **Write down** the volts and amps that are set.

**11. Only with the resistor. Prompt.** Put it across CH1. The person holds the **Right** key and sets the over-current shutoff to 0.2 A. `psu_configure(channel="CH1", volts=5, amps=0.5)`, then turn CH1 on with `timer_s=60`.
- **Ask:** "Did it shut itself off? What do the light and the screen show?" Then `psu_status()`. **Write down** what it says of CH1. <!-- untested: spd-trip-unknown --> Then `psu_output_off()`, and the person holds the Right key again to leave that mode.

## Put it back

`psu_output_off()`, and `psu_configure` with the settings from step 1. If they're above your limits, the person sets them at the panel. **Ask** for the lights and the meter once more. If you haven't made the report yet, fill in the form in [result.md](result.md) and call `bench_report`.

## One more, without Beamfind

**How short can the pause be?** Beamfind always waits 0.3 seconds between two turn-offs, so it can't show that. [This small script](https://github.com/timothybrown/beamfind/issues/3) can: it tries 0, 0.1 and 0.3 seconds, at 3 V and 0.1 A, in about ten minutes. <!-- untested: spd-pauses --> Stop Beamfind first with `systemctl --user stop beamfind.socket beamfind.service`, since only one program can use the cable, and start it again afterwards with `systemctl --user start beamfind.socket`.
