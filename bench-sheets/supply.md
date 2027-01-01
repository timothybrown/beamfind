# Supply sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** any Keithley 2220 or 2230 supply [listed as supported](../INSTRUMENTS.md#power-supplies). Every step uses CH1, at 1.5 V and 0.1 A at most.

**What it proves:** Beamfind reads your supply correctly, turns CH1 on only after you approve, and turns it off by tool, by timer and with `bench_safe`. The full sheet also covers a live change, a panel you take back, a pulled cable and a power cycle.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 10 minutes | 1 |
| **Full sheet** | 1 to 5 | About 30 minutes | 5 |

The short version is worth sending by itself.

## What you need

- The supply, already in Beamfind's bench file. If it isn't, type `/mcp__beamfind__setup` first.
- CH1's bench limits at 1.5 V and 0.1 A or more. Step 2 checks.
- Output Recall off, in the supply's Menu under User Settings. With it on, a power cycle can turn outputs back on.
- A voltmeter on CH1 is welcome, but you don't need one.

## Wiring

**Nothing connected to any output,** except a voltmeter on CH1 if you have one. Take off anything left from another job.

## How to stop

**Say "stop" at any time.** Claude turns the supply off first and asks questions afterwards.

1. `supply_output_off()`, with no channels named, turns every output of this supply off.
2. If an output is still on, or the supply can't be read: `bench_safe()`. **It turns off every supply, generator and load in your bench file, not just this supply.**
3. If you still aren't sure, use the supply's power switch.

At the panel: if the display shows **REM**, press **Menu**. Then press **Output** once, but only if a channel shows readings instead of **OFF**. The Output key toggles, so pressed with everything off it turns outputs on.

**If something looks wrong,** do the above in that order, end the sheet there, and send what you have. A sheet that stopped early is a useful result.

## Rules for Claude

- Use only Beamfind's tools on the instruments: no scripts, shell commands or other programs.
- The person answers every approval prompt. At a step marked **Prompt**, first print the exact arguments in the chat and ask the step's question about them. Once they're ready, make the call. Their answer isn't the approval: only the prompt is. If they decline, don't call it again. Ask what they'd like to do.
- Take one step at a time. Make the call, ask the question, wait for the answer, then compare both with **Expect**. Only the words in quotes are for the person: don't give them the expected answer first.
- Never hold up a turn-off for a question or a note.
- Where **Expect** says **Refused**, the refusal is the pass. Don't look for a way round it.
- **If not** says what to do when something doesn't match. **Stop** means [How to stop](#how-to-stop), then end the sheet. **Note it** means write it down and go on.
- **Voltage left after a turn-off is normal.** With nothing connected, an output can hold a few tenths of a volt for a while. Beamfind still calls it `off`, and says what voltage is left: write that down and go on. An output that reads `on` or `unknown` after a turn-off is a **Stop**. This goes for every turn-off in the sheet.
- **A slow answer is never a failure.** Before a step that needs CH1 on, call `supply_status()`. If CH1 went off because its timer ran out, write that down, call `supply_output_off()`, and do the step that turned it on again, prompt included. If the person answers after a timer has run out, go by what they saw before it did. If your reservation has run out, reserve again and go on.
- If you can't time a wait yourself, ask the person to tell you when it's over.
- After each part, list the results in the chat: the step, what Beamfind returned, and what the person saw, in their words. Leave out serial numbers.
- `supply` below is the instrument's name in the bench file. If yours is `psu`, call `psu_status` for `supply_status`, and use `psu` wherever a call names `supply`. Claude Code shows each tool with `mcp__beamfind__` in front of its name.

---

## Part 1: read it, with everything off

**1. See the bench.** `bench_status()`
- **Expect:** `supply` is connected, `health` is `ok`, and its model and firmware are shown. No lease or grant belongs to another session. A notice that this model or firmware is untested is normal.
- **Ask:** "What model is on the front panel? Is anything else in the bench file in use right now?" <!-- untested: keithley-2220-usb-id -->
- **If not:** for a wrong model or a fault, **Stop**. If another session holds the supply, wait for it to finish.

**2. Read the supply.** `supply_status()`
- **Expect:** `master` is false and every channel's `live` is `off`. `combine` is `NONE`. Under `limits`, CH1's `volts` is at least 1.5 and `amps` at least 0.1 (`"none"` is fine).
- **Write down** every channel's `volts_set`, `amps_set` and `enabled`, and CH1's `timer_on` and `timer_s`, to put back at the end.
- **Ask:** "What does the display show for each channel: OFF, or readings? What are CH1's voltage and current settings?"
- **If not:**
  - An output is on: ask whether it should be. If not, **Stop**. If it should, leave it alone and run the sheet another time.
  - `combine` isn't `NONE`: ask the person to set the channels independent at the panel, then repeat this step.
  - CH1's limits are too low: end the sheet here. The person can raise them for this job with `supply_limits_raise`, which has its own prompt.

**3. Reserve it.** `bench_reserve(instruments=["supply"], minutes=120, purpose="Bench sheet", label="supply sheet")`
- **Expect:** a lease on `supply`. Other sessions can't change the supply now. After the first change, it stays under remote control between steps.
- **Ask:** nothing.
- **If not:** find out who holds it, and wait.

## Part 2: settings, with everything off

**4. Set CH1.** `supply_configure(channels={"CH1": {"volts": 1.0, "amps": 0.1, "enabled": true}})`
- **Expect:** `after` shows CH1 at 1.0 V and 0.1 A, enabled, `live` `off`.
- **Ask:** "What are CH1's voltage and current settings now? Is anything on? Does the display show REM?"
- **If not:** if anything is on, **Stop**. If the numbers differ, **Note it** and end the sheet here.

**5. Preview.** `supply_preview_output_on(channels=["CH1"])`
- **Expect:** `will_go_live` is CH1 alone, `blocked` is empty, and `expect` gives CH1 1.0 V and 0.1 A.
- **Ask:** nothing.
- **If not:** if another channel is listed, it would come on too. Ask the person if you may disable it for this sheet, for example with `supply_configure(channels={"CH2": {"enabled": false}})`, and preview again. If they say no, end the sheet here. For anything in `blocked`, follow what it says, or **Note it** and end the sheet here.

## Part 3: the first turn-on

**6. Turn CH1 on. Prompt.** `supply_output_on(channels=["CH1"], expect={"CH1": {"volts": 1.0, "amps": 0.1}}, timer_s=300, notes=<the notes>)`. The notes are the `approval_notes` of `supply_preview_output_on(channels=["CH1"], timer_s=300)`.
- **Before the call, ask:** "Read the whole prompt before you approve. It should name CH1 only, at 1 V and 0.1 A, with a timer of 300 seconds, and say what CH1's timer goes back to. Is anything unclear in it?"
- **Expect:** `live` shows CH1 `on`. `measured` is about 1.0 V and about 0 A. CH1's timer is on, at 300 s.
- **Ask:** nothing yet. Go straight to step 7.
- **If not:** **Stop**.

**7. Read it back.** `supply_status()`
- **Expect:** CH1 `live` is `on` and `found_on` is false. Every other channel is `off`.
- **Ask:** "What does the display show for CH1? Did any other channel come on? What does the voltmeter read, if you have one?"
- **If not:** **Stop**.

**8. Turn it off.** `supply_output_off()`
- **Expect:** every output reads `off`, at once.
- **Ask:** "Does every channel show OFF?"
- **If not:** **Stop**. Write down any voltage it reported.
- **Then:** `supply_status()`. **Expect:** CH1's `timer_on` is what it was in step 2, and so is `timer_s` if it was on. <!-- untested: keithley-timers-back --> **If not:** **Note it,** with the replies from `bench_log`.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: a live change, the timer, the panel and `bench_safe`

Use `supply_output_off()` with no channels in this part, even after a timer has run out. Beamfind turns outputs on only with the supply's master switch off, and naming one channel leaves the master on while another channel is still enabled.

**9. Turn CH1 on again. Prompt.** First `supply_preview_output_on(channels=["CH1"], timer_s=600)`, which should match step 5. Then the call in step 6, with `timer_s=600` and these notes.
- **Expect:** CH1 `on`, about 1.0 V.
- **Ask:** "Is CH1 on, and only CH1?"
- **If not:** **Stop**.

**10. Change it while it's on. Prompt.** `supply_set_live(channel="CH1", volts=1.5, expect_before={"volts": 1.0, "amps": 0.1}, timer_s=60)`
- **Before the call, ask:** "The prompt should show CH1 going to 1.5 V, with 60 seconds on the timer. When you approve it, note the time, and watch what CH1's display does until it goes off."
- **Expect:** `measured` is about 1.5 V. `timer` is on and `due_by` is about a minute away.
- **Ask:** nothing yet. The question is in step 11.
- **If not:** if the call was refused because CH1 had gone off, its timer ran out: see the rules above. Otherwise **Stop**.

**11. Let the timer run out.** Wait until 75 seconds after the approval, then `supply_status()`
- **Expect:** CH1 `live` is `off`. The supply's own timer did this, not Beamfind. `master` may still be true.
- **Ask:** "What did the display show for CH1 after you approved? Did it go off by itself, and about how long did that take?"
- **If not:** **Stop**.
- **Then:** `supply_output_off()`, and check that every output reads `off`.

**12. Take the panel back.** First `supply_configure(channels={"CH1": {"volts": 1.0, "amps": 0.1}})`, so the supply is under remote control.
- **Ask:** "Does the display show REM? If it does, press **Menu** once. What does it show now?"
- **Then:** `supply_status()`. **Expect:** a notice that the panel was taken back.
- **Then:** `supply_configure(channels={"CH1": {"volts": 1.1}})`. **Expect:** **Refused**, naming `bench_reclaim`.
- **Then:** `supply_output_off()`. **Expect:** it still works, and every output reads `off`.
- **If not:** if the change to 1.1 V went through, or the turn-off didn't, **Stop**. Otherwise **Note it**.

**13. Give control back. Prompt.** `bench_reclaim(instruments=["supply"])`
- **Before the call, ask:** "This prompt lets Beamfind control the supply again. Are you finished at the panel?"
- **Expect:** `reclaimed` lists `supply`.
- **Ask:** nothing.
- **If not:** if Beamfind says the panel wasn't taken back, go on. Otherwise **Note it** and go to [Put it back](#put-it-back).

**14. Turn it on at the panel, then use `bench_safe`.** Ask first: "This step can end with `bench_safe`, which turns off every supply, generator and load in your bench file. Is that all right now?" Wait for the answer. On a no, use `supply_output_off()` wherever this step says `bench_safe()`.
- `supply_configure(channels={"CH1": {"volts": 1.0, "amps": 0.1, "enabled": true}})`, then `supply_status()`. CH1 must be the only channel enabled, at 1.0 V, with everything off. If CH1's `timer_on` is true, its `timer_s` is how long CH1 can stay on.
- `bench_release(instruments=["supply"])`.
- **Ask:** "REM should be gone. Press **Output** once, and tell me straight away. What came on?"
- **Then:** `supply_status()`. **Expect:** CH1 is `on` with `found_on` true, which means Beamfind didn't turn it on.
- **Then:** `bench_safe()`. **Expect:** every output of `supply` reads `off`, and `all_off` is true.
- **Ask:** "Does every channel show OFF?"
- **If not:**
  - CH1 has already gone off by itself: the supply's own timer did that. **Note it** and go on. Don't ask for another press.
  - CH1 is on at the panel and Beamfind says `off`, or anything of this supply's stays on: **Stop**.
  - `all_off` is false because of another instrument: **Note it**, and check that instrument before going on.

## Part 5: faults

**15. Pull the cable while CH1 is on. Prompt.** First `bench_reserve(instruments=["supply"], minutes=120, purpose="Bench sheet", label="supply sheet")`. Preview as in step 5. Then the call in step 6, with `timer_s=120`.
- **Before the call, ask:** "This time CH1 comes on for 120 seconds. Have your hand on the supply's USB cable. When I say CH1 is on, pull it out and leave it out. Then watch CH1, and tell me when it goes off. Are you ready?"
- **Expect:** CH1 `on`. Tell the person to pull the cable now.
- **Then,** once they say it's out: `supply_status()`. **Expect:** an error saying the supply can't be reached. Next, `bench_status()`: CH1 is `unknown`, never `off`.
- **Ask:** "Did CH1 go off by itself? Was the cable already out when it did?"
- **Expect at the panel:** CH1 goes off by itself about 120 seconds after it came on, with the cable still out.
- **If not:**
  - CH1 went off before the cable was out: that isn't a fault. Write it down, and do step 16. Then repeat this step if the person wants to, or go to step 17.
  - CH1 is still on 150 seconds after it came on: use the supply's power switch and end the sheet.
  - Beamfind said `off` while the cable was out: **Stop**.

**16. Plug it back in.** Ask the person to plug the cable in. Wait 5 seconds, then `supply_status()`
- **Expect:** it connects again and every output reads `off`. Then `supply_output_off()`, which should also read `off`.
- **Ask:** "What does the display show?"
- **If not:** try `supply_status()` once more. If it still fails, **Stop**. If Beamfind says the panel was taken back, **Note it** and go on.

**17. Switch it off and on.** With every output off, `bench_release(instruments=["supply"])`. Wait 10 seconds, since the supply can remember an output that was on a moment ago.
- **Ask:** "Switch the supply off at its power switch."
- **Then:** `supply_status()`. **Expect:** the supply can't be reached.
- **Ask:** "Switch it on again and wait until it has started. Is anything on?"
- **Then:** `supply_status()`. **Expect:** every output `off`, and a note about Output Recall.
- **If not:** if an output came on, **Stop**, then check Output Recall in the supply's Menu. If Beamfind says the panel was taken back, **Note it** and go on.

## Put it back

1. `supply_output_off()`. Every output reads `off`.
2. `supply_configure` with the settings from step 2: each changed channel's `volts`, `amps` and `enabled`. If a value is over a bench limit, Beamfind refuses it, so ask the person to set it at the panel. If Beamfind says the panel was taken back, it can't change settings until the person approves `bench_reclaim(instruments=["supply"])` in its own prompt.
3. `supply_status()`: CH1's `timer_on` is what it was in step 2. If it was off, its time may be another one now, which doesn't matter while it's off. If it isn't as it was, the person can set it at the panel (Menu > Protection Settings > Output Timers).
4. If the person left series, parallel or tracking in step 2, they can set it again at the panel.
5. `supply_status()`: everything is off, and the settings match step 2.
6. `bench_release(instruments=["supply"])`.
7. Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
