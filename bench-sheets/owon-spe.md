# OWON SPE sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** an OWON SPE3051, SPE3102, SPE3103, SPE6053, SPE6102 or SPE6103, or a Kiprim DC310S, on its USB cable. No step sets more than 6 V or 0.5 A.

**You may be the first to try this.** Beamfind's commands for these supplies come from OWON's manual and from what owners have written, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the supply's power button the whole time.** In doubt, use it at once.

**What it shows:** whether the output is really off when the supply says so, and what it says after a trip. The full sheet also tries the timer, a pulled cable, the panel and the power button.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 and 2 | About 20 minutes | 4 |
| **Full sheet** | 1 to 6 | About 45 minutes | 10 |

## What you need

- The supply, already in Beamfind's bench file, with `CH1 = { volts = 6, amps = 1 }` and without `supply_volts_cap` or `supply_amps_cap`. If it isn't there, type `/mcp__beamfind__setup` first.
- **A multimeter,** set to DC volts.
- For step 8, a 1.5 V cell.

## Wiring

**Take everything off the output, and put the multimeter across it.** It stays there for the whole sheet. Nothing goes on the USB port at the front.

## How to stop

**In doubt, press the supply's power button. Don't wait for Claude.** Otherwise say "stop". Claude calls `psu_output_off()` first and asks questions afterwards. The On/Off key works too, but only if it's lit: it toggles.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [Rigol sheet](rigol-dp800.md#rules-for-claude) hold here too, with `psu` for `supply` and CH1 alone. **After every turn-on and turn-off, ask for the light of the On/Off key and the meter before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find. **Copy replies from `bench_log(limit=100)` as they stand there.**

---

## Part 1: read it and set it, with the output off

**1. Look at the panel first.** **Ask:** "Does the display show List at the top?" If so, hold **Memory** for 3 seconds until it's gone. "Did the output come on by itself when you switched the supply on?" If so, hold **On/Off** for 3 seconds, switch the supply off and on, and look again.

**2. Read everything.** `bench_status()`, then `psu_status(full=true)`, then `psu_preview_output_on(channels=["CH1"])`.
- **Expect:** the model and firmware, and CH1 `off`. **Write down** from the log the replies to `OUTPut?`, `MEASure:ALL:INFO?`, `VOLTage:LIMit?` and `CURRent:LIMit?`. <!-- untested: spe-answers -->
- **Ask:** "Is the On/Off key dark? What does the meter show?" **Write down** the volts, the amps, OVP and OCP on the display, to put back at the end.
- **If not:** if CH1 is on, **Stop**.

**3. Set it.** `psu_configure(channel="CH1", volts=5, amps=0.5)`, then the same with `volts=3.33, amps=0.123`.
- **Expect:** each result gives the same numbers back.
- **Ask:** "Does the display show 3.33 V and 0.123 A?"

## Part 2: does off mean off?

**4. Turn it on and off, three times. Prompt, each time.** `psu_preview_output_on(channels=["CH1"], timer_s=300)`, then `psu_output_on` with its `arguments`. Wait 5 seconds, `psu_status()`. Then `psu_output_off()`.
- **Before the first call, ask:** "The prompt should name CH1 at 3.33 V and 0.123 A, with a timer of 300 seconds. Is anything unclear in it?"
- **After each turn-on, ask:** "Is the key lit? What does the meter show?" **Expect:** CH1 `on`, about 3.33 V. **Write down** what the result measured, and what the status did. <!-- untested: spe-comes-on -->
- **After each turn-off, ask the same. Expect:** CH1 `off`, the key dark, and near 0 V. <!-- untested: spe-off-witness -->
- **If not:** **Stop**.

**5. A trip. Prompt.** Turn it on as in step 4. Then the person presses **OVP** and turns its level down to 2 V, which is below what the output gives.
- **Expect:** it cuts the output. **Ask:** "What does the display say? Is the key still lit? What does the meter show?"
- `psu_status()`. **Expect:** it names the over-voltage shutoff. **Write down** the replies to `OUTPut?` and `MEASure:ALL:INFO?`. <!-- untested: spe-trip-state -->
- `psu_output_off()`, then `psu_status()`. **Write down** both replies again. **Does it still show the trip? That decides whether each trip costs a power cycle, so it's one of the most useful things here.**
- The person sets OVP back to what step 2 wrote down. `psu_preview_output_on(channels=["CH1"])`. **Expect:** arguments, or a refusal that says that it tripped. Turn nothing on.
- **If it's refused,** that's an answer too. Do step 11 now, since the power button can leave an error in the log. Then the person switches the supply off and on at its power button and waits 5 seconds. The preview once more. **Expect:** arguments. What the later steps show goes to the issue as a comment.

**That's the short version.** To finish here, do step 11, then [Put it back](#put-it-back).

## Part 3: a change and the timer

**6. A live change. Prompt, twice.** Turn it on as in step 4, then `psu_set_live(channel="CH1", expect_before={"volts": 3.33, "amps": 0.123}, volts=4, timer_s=60)`.
- **Ask:** "What does the meter show? Did the key go dark in between?" **Expect:** about 4 V, and it stayed on.
- Then don't touch anything. **Expect:** it goes off by itself after about a minute. **Ask** for the light and the meter.

## Part 4: its shutoffs, and something on the terminals

**7. Its shutoffs, set by Beamfind. Prompt.** `psu_limits_lower(limits={"CH1": {"supply_volts_cap": true, "supply_amps_cap": true}})`. Then `psu_configure(channel="CH1", volts=5, amps=0.5)` and turn it on.
- **Ask:** "Did the prompt say that both shutoffs go to 6 V and 1 A? Do OVP and OCP on the display show that now?"
- `psu_output_off()`. Leave them like this. `psu_limits_raise` can drop them again at the end, which takes one more approval.

**8. A cell on it.** With the output off, the 1.5 V cell goes across it, plus to plus. `psu_status()`.
- **Expect:** CH1 `unknown`, with about 1.5 V and a sentence on a battery. Take the cell off. `psu_status()`. **Expect:** `off`. <!-- untested: spe-off-witness -->

## Part 5: the panel

**9. The key.** `psu_status()`. Right after it, the person presses **On/Off** once, briefly.
- **Ask:** "Did it come on at once?" `psu_status()`. **Expect:** CH1 `on`. Then `psu_output_off()`. **Expect:** `off`, and the key dark.

**10. A list. Prompt.** With nothing but the meter connected, the person sets a list of one step at the panel: hold **Memory** for 3 seconds, 1 V, 0.1 A, 20 seconds and Y, then hold the knob for 3 seconds. The display shows **List**. `psu_configure(channel="CH1", volts=5, amps=0.5)`, then turn it on with `timer_s=60`.
- **Ask:** "Does the meter show 1 V or 5 V?" **We'd like to know this.** <!-- untested: spe-list --> `psu_output_off()`, and hold **Memory** for 3 seconds until List is gone.

**11. Make the report now, before part 6.** Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. Put the replies of steps 2 and 5 into it: the report by itself doesn't have them. It names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again.
- **Why now:** part 6 can leave errors in the log, and a report with an error in it can't confirm your model.

## Part 6: faults

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**12. A pulled cable. Prompt.** Turn it on with `timer_s=60`. The person pulls the USB cable at the supply and waits two minutes.
- **Ask:** "Is the output still on?" **We expect that it is.** Plug the cable in again and wait 30 seconds.
- **Expect:** it goes off by itself. If it doesn't, `psu_output_off()`, and in doubt the power button.

**13. The power button. Prompt.** Turn it on with `timer_s=300`. The person switches the supply off with its power button, waits 5 seconds, switches it on again, and waits 5 more.
- **Ask:** "Is the key dark? What does the meter show?" Then `psu_status()`. **Expect:** CH1 `off`. **Write down** what the first status said.

## Put it back

`psu_output_off()`, and `psu_configure` with the settings from step 2. If they're above your limits, set them at the panel, OVP and OCP too. **Ask** for the light and the meter once more.
