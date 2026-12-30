# Siglent SPD1000X sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Siglent SPD1305X or SPD1168X, over USB. No step sets more than 6 V or 0.5 A.

**You may be the first to try this.** Beamfind's commands for these supplies come from Siglent's user manual, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the supply's power switch the whole time.** In doubt, use it at once.

**What it shows:** whether the output is really off when the supply says so. The full sheet also tries the 4-wire sense, the keys, the timer, a pulled cable and the power switch.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 and 2 | About 15 minutes | 4 |
| **Full sheet** | 1 to 4 | About 40 minutes | 9, and one more for step 10 |

## What you need

- The supply, already in Beamfind's bench file, with limits of 7 V and 1 A or more on CH1. If it isn't there, type `/mcp__beamfind__setup` first.
- **A multimeter,** set to DC volts.
- Only for step 10: a 10 Ω resistor that takes 5 W.

## Wiring

**Take everything off the output, and put the multimeter on it.** Never a battery. **Vsense** is dark, and nothing is on the sense terminals.

## How to stop

**In doubt, use the supply's power switch. Don't wait for Claude.** Otherwise say "stop". Claude calls `psu_output_off()` first and asks questions afterwards.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [Rigol sheet](rigol-dp800.md#rules-for-claude) hold here too, with `psu` for `supply`. **After every turn-on and turn-off, ask for the light of the On/Off key and the meter before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.

---

## Part 1: read it and set it, with the output off

**1. Read everything.** `bench_scan()`, `bench_status()`, then `psu_status(full=true)`.
- **Expect:** the model and firmware, CH1 `off`, `movers` empty, and `setup` says 2-wire. <!-- untested: spd1000x-usb-id --> No note says that an answer made no sense.
- **Ask:** "Is the On/Off light off? Does the screen show a timer, a lock or 4 wire?" **Write down** the `vid` and `pid` of the scan, and the volts and amps that are set, to put back at the end.
- **If not:** if the output is on, **Stop**.

**2. Set it.** `psu_configure(channel="CH1", volts=5, amps=0.5)`, then the same with `volts=3.333, amps=0.123`.
- **Expect:** each result gives the same numbers back. **Ask:** "Does the screen show 3.333 V and 0.123 A?"

## Part 2: does off mean off?

**3. On and off at 3.33 V. Prompt.** `psu_preview_output_on(channels=["CH1"], timer_s=300)`, then `psu_output_on` with its `arguments`. Then `psu_output_off()`.
- **Before the call, ask:** "The prompt should name CH1 at 3.333 V and 0.123 A, with a timer of 300 seconds. Is anything unclear in it?"
- **After the turn-on, ask:** "Is the light on? What does the meter show?" **Expect:** CH1 `on`, about 3.33 V.
- **After the turn-off, ask:** "Is the light off? About how long did the meter take to fall under 0.5 V?" **Expect:** CH1 `off`, and near 0 V. <!-- untested: spd1000x-off-caveat --> <!-- untested: spd1000x-line-feed -->
- **If not:** **Stop**.

**4. The same at 6 V, three times. Prompt, each time.** `psu_configure(channel="CH1", volts=6)`, then turn it on as in step 3, and `psu_output_off()`.
- **After each turn-off, ask:** "Is the light off? What does the meter show? Did a relay click?" **Expect:** CH1 `off`, the light out, and near 0 V.
- **If not: if the light stays on while Beamfind says off, Stop, and send that.** It's what we most need to know.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 3: 4-wire sense, the keys and the timer

**5. 4-wire sense, with the output off.** The person presses **Vsense**. `psu_status(full=true)`, then `command_query(instrument="psu", command="SYSTem:STATus?")`, then `psu_preview_output_on(channels=["CH1"], timer_s=60)`. **Don't turn it on.** Then **Vsense** again, and the same three calls.
- **Expect:** CH1 `off` both times. With **Vsense** lit, `setup` and the preview's notes say that 4-wire sense is on. **Write down** both status words.

**6. A live change and the timer. Prompt, twice.** Turn CH1 on as in step 3, then `psu_set_live(channel="CH1", expect_before={"volts": 6, "amps": 0.123}, volts=4, timer_s=60)`.
- **Ask:** "What does the meter show? Did the light go out in between?" **Expect:** about 4 V, and it stayed on.
- Then don't touch anything. **Expect:** it goes off by itself after about a minute. **Ask** for the light and the meter.

**7. The keys. Prompt.** Turn CH1 on with `timer_s=300`, then `psu_status()`. Right after it, the person presses the On/Off key once, briefly.
- **Ask:** "Did the key work?" <!-- untested: spd-keys --> If CH1 is off now, the person presses it once more, so that it's on.
- The person holds **Ver/Lock** until a lock shows. Then `psu_output_off()`. <!-- untested: spd1000x-lock --> **Ask** for the light and the meter. **Expect:** either CH1 `off` with the light out, or CH1 `on` with the light on. If it's still on, the person holds **Ver/Lock** until the lock is gone, and `psu_output_off()` once more. **Write down** which it was.

**Now make the report, before part 4.** Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. It names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again.
- **Why now:** a lost cable can leave an error in the log, and a report with an error in it can't confirm your model.

## Part 4: faults

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**8. A pulled cable. Prompt.** Turn CH1 on with `timer_s=60`. The person pulls the USB cable at the supply and waits two minutes.
- **Ask:** "Is the output still on?" **We expect that it is.** Plug the cable in again and wait 30 seconds.
- **Expect:** it goes off by itself. If it doesn't, `psu_output_off()`, and in doubt the power switch.

**9. The power switch. Prompt.** Turn CH1 on with `timer_s=300`. The person switches the supply off, waits 5 seconds and switches it on again.
- **Ask:** "Is the On/Off light on now? What does the meter show?" <!-- untested: spd1000x-power-on --> Then `psu_output_off()`, and `psu_status()`. **Expect:** `off`. **Write down** the volts and amps that are set.

**10. Only with the resistor, and firmware 2.1.1.9 or newer. Prompt.** Put it across the output. With the cursor on the amps, the person holds the **Fine** key until OCP shows, sets it to 0.2 A, and holds **Fine** again (UM p. 47). `psu_configure(channel="CH1", volts=5, amps=0.5)`, then turn CH1 on with `timer_s=60`.
- **Ask:** "Did it shut itself off? What do the light and the screen show?" Then `psu_status()`. **Write down** what it says of CH1. <!-- untested: spd1000x-trip-unknown --> Then `psu_output_off()`, and the person sets the shutoff back.

## Put it back

`psu_output_off()`, and `psu_configure` with the settings from step 1. If they're above your limits, the person sets them at the panel. **Ask** for the light and the meter once more. If you haven't made the report yet, fill in the form in [result.md](result.md) and call `bench_report`.
