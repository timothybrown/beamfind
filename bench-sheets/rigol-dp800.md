# Rigol DP800 sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Rigol DP832, DP822 or DP821 supply, each with or without an A at the end. No step sets more than 2 V or 0.1 A.

**You may be the first to try this.** Beamfind's commands for these supplies come from Rigol's manuals, and nobody has sent them to a real one. A step that goes wrong is worth as much to us as one that goes right. It also means that the turn-off is untested, so **stay within reach of the supply's power switch the whole time.** In doubt, use it at once.

**What it proves:** Beamfind reads your supply correctly, turns an output on only after you approve, and turns it off. The full sheet also covers the supply's own shutoffs, two outputs in one call, a live change, the timer, `bench_safe`, a pulled cable and a power cycle.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 15 minutes | 1 |
| **Full sheet** | 1 to 5 | About 45 minutes | 6, and up to 3 more for the optional steps |
| **By its own network port** | 6 | About 45 minutes | 6 |

The short version is worth sending by itself.

## What you need

- The supply, already in Beamfind's bench file. If it isn't, type `/mcp__beamfind__setup` first.
- **Every output's bench limits at 3 V and 1 A or more. For CH1, both of the supply's own shutoffs asked for** (`supply_volts_cap` and `supply_amps_cap`). Step 1 checks, and can raise a limit for the sheet with one more prompt.
- Everything that can change an output by itself switched off at the panel: timers, delayers and trigger inputs, and on a DP832 tracking and on/off sync. Step 2 checks. On a DP821 or DP822, also **Sense** for CH2, which Beamfind can't check.
- **A few minutes at the panel afterwards.** The first turn-on sets CH1's own shutoffs to your bench limits, and Beamfind can't put them back. Step 2 writes down what they were.
- Only for the optional steps: a clip lead, or a scope with two probes.

## Wiring

**Nothing connected to any output.** Take off anything left from another job, with the outputs off. Only the optional steps connect something, and they say when.

## How to stop

**In doubt, use the supply's power switch. Don't wait for Claude.** It turns every output off at once.

Otherwise say "stop". Claude turns the supply off first and asks questions afterwards.

1. `supply_output_off()`, with no channels named, turns every output of this supply off.
2. If an output is still on, or the supply can't be read: the power switch. Then `bench_safe()`, if anything else on the bench may be on. **It turns off every supply, generator and load in your bench file.**

To stop a single output at the panel, press its **On/Off** key, and only if it's on: on an output that's off, the key turns it on. Each output has a second key, which only selects it. If a key does nothing, or the screen is dark, use the power switch. Don't use the key for all outputs: it can turn them all on.

**If something looks wrong,** stop it, end the sheet there, and send what you have. A sheet that stopped early is a useful result.

## Rules for Claude

- Use only Beamfind's tools on the instruments: no scripts, shell commands or other programs.
- The person answers every approval prompt. At a step marked **Prompt**, first print the exact arguments in the chat and ask the step's question about them. Once they're ready, make the call. Their answer isn't the approval: only the prompt is. If they decline, don't call it again. Ask what they'd like to do.
- Take one step at a time. Make the call, ask the question, wait for the answer, then compare both with **Expect**. Only the words in quotes are for the person: don't give them the expected answer first.
- Never hold up a turn-off for a question or a note.
- **After every call, look at every output, whatever the step names.** Unless the step expects it, one that's on or reads `unknown` is a **Stop**. So is one that Beamfind and the screen don't agree on.
- Pass a preview's `arguments` on exactly as they came back, notes included.
- **If not** says what to do when something doesn't match. **Stop** means [How to stop](#how-to-stop), then end the sheet. **Note it** means write it down and go on.
- **An answer that Beamfind can't make sense of is the most useful thing this sheet can find.** A result then quotes the command and the answer. Write both down, word for word but for a serial number. In part 1, finish the part and end the sheet there. Later it's a **Stop**.
- **Voltage left after a turn-off is normal for about a second.** Beamfind calls the output `off`, and says what voltage is left: write that down. **Nobody touches a terminal before every output reads `off` and the screen shows about 0 V for each.**
- **A slow answer is never a failure.** Before a step that needs an output on, call `supply_status()`. If the output went off because its timer ran out, write that down, call `supply_output_off()`, and do the step that turned it on again, prompt included. If the person answers after a timer has run out, go by what they saw before it did. If your reservation has run out, reserve again and go on.
- If you can't time a wait yourself, ask the person to tell you when it's over.
- After each part, list the results in the chat: the step, what Beamfind returned, and what the person saw, in their words. Leave out serial numbers.
- `supply` below is the instrument's name in the bench file. If yours is `psu`, call `psu_status` for `supply_status`, and use `psu` wherever a call names `supply`. Claude Code shows each tool with `mcp__beamfind__` in front of its name.
- **A DP821 or DP822 has no CH3.** Leave it out wherever the sheet names it.

---

## Part 1: read it, with everything off

**1. See the bench.** `bench_status()`
- **Expect:** `supply` is connected, `health` is `ok`, and its model and firmware are shown. A notice says that its commands come from the manual. The outputs can read `unknown` until step 2, and a notice may say that the supply is still in remote. No lease or grant belongs to another session. Under `limits`, every output has at least 3 for `volts` and 1 for `amps`, and for CH1 `supply_volts_cap` and `supply_amps_cap` are true.
- **Ask:** "What model is on the front panel? Is anything connected to any output? Is anything else in the bench file in use right now?"
- **If not:**
  - For a wrong model or a fault, **Stop**. If something is connected, see that the outputs are off and at about 0 V before it's taken off. If another session holds the supply, wait for it to finish.
  - Only CH1's shutoffs aren't asked for: write that down, and ask the person if you may ask for them with `supply_limits_lower(limits={"CH1": {"supply_volts_cap": true, "supply_amps_cap": true}})`. Give only those that aren't true yet. It needs no approval of Beamfind's. A limit of `"none"` needs a number in the same call, such as 6 for `volts` and 1 for `amps`.
  - A limit is too low, such as 0 V on an unused output: write down the old limits, and offer to raise them to 3 V and 1 A for this sheet with `supply_limits_raise`, which has its own prompt. On a no, end the sheet here.

**2. Read everything.** `supply_status(full=true)`. It can take a while.
- **Expect:** every output reads `off`. `movers` is empty. No note says that an answer made no sense.
- **Write down** every output's `volts_set` and `amps_set`, to put back at the end, and all of `setup`.
- **Ask:** "What does the screen show for each output: is it on or off, and what are its voltage and current settings? What are its OVP and OCP values, with every digit that the screen shows, and is each of them on or off?" <!-- untested: dp800-steps --> On a DP821 or DP822 also: "Is Sense off for CH2?" Compare the first two with what Beamfind returned. OVP and OCP aren't in the result, so only write them down.
- **If not:**
  - An output is on: ask whether it should be. If not, **Stop**. If it should, leave it alone and run the sheet another time.
  - `movers` names something that's on: have the person switch it off at the panel, then repeat this step. If it names something that couldn't be read, that's an answer that made no sense: see the rules.
  - A setting differs from the screen: **Note it**, with both.

**3. Read the shutoffs.** `supply_preview_output_on(channels=["CH1"])`, then the same for `["CH2"]` and for `["CH3"]`. A preview only reads.
- **Expect:** each gives `arguments`, or `blocked` says that the output's volts or amps are more than its limit allows. Either is fine here: Beamfind has read the output's shutoffs by then.
- **Ask:** nothing.
- **If not:** **Note it**, word for word.

**4. Time an answer.** `bench_log(limit=100)`
- Find ten queries to `supply` in a row, with no other command between them. Each record's `wall_time` is the moment its answer was in. Take the first from the last and divide by nine. If there's no such row, take the longest there is.
- **Write down** the time of one answer, in milliseconds. We've assumed 200. <!-- untested: dp800-answer-time -->
- **Ask:** nothing.

**5. Reserve it.** `bench_reserve(instruments=["supply"], minutes=120, purpose="Bench sheet", label="Rigol DP800 sheet")`
- **Expect:** a lease on `supply`. Other sessions can't change the supply now. Beamfind still gives the panel back after each call.
- **Ask:** nothing.
- **If not:** find out who holds it, and wait.

## Part 2: settings, with everything off

**6. Set each output.** `supply_configure(channel="CH1", volts=2, amps=0.1)`, then `supply_configure(channel="CH2", volts=1, amps=0.1)` and `supply_configure(channel="CH3", volts=1, amps=0.1)`.
- **Expect:** each result gives the same volts and amps back.
- **Ask:** "What voltage and current settings does the screen show for each output now? Is anything on?"
- **If not:** if anything is on, **Stop**. If the numbers differ, **Note it** and end the sheet here.

**7. The keys, while Beamfind is reading.** Rigol says that the On/Off keys work while a computer has control. Here we see. Call `supply_status()` once, without `full`, since a full read also sends commands. See in `bench_log` how long it took, and work out how many such calls fill about 8 seconds.
- **Ask first:** "I'm going to read the supply for about 8 seconds. Look at the top of its screen: does a new icon come up while I read, and go away afterwards? While it's there, press CH2's **On/Off** key once, and not again: I turn CH2 off. Are you ready?"
- **Then:** `supply_status()`, as many times in a row as you worked out, and right after it `supply_output_off()`. **Expect:** every output reads `off` after the last call. A read in between may show CH2 `on`.
- **Ask:** "Did an icon come up, and is it gone now? Did CH2's key work while it was there? Is every output off?" If the icon is still there: "Press **Back** once. Does it go away?" <!-- untested: dp800-panel-back -->
- **If not:** if anything is on after the turn-off, **Stop**. If the key did nothing, or the icon stayed, **Note it**.

## Part 3: the first turn-on

**8. Preview.** `supply_preview_output_on(channels=["CH1"], timer_s=300)`
- **Expect:** `blocked` is null. In `arguments`, `expect` gives CH1 2 V and 0.1 A, and `timer_s` is 300. The last of the `notes` says that CH1 comes on at 2 V, limited to 0.1 A.
- **Ask:** nothing.
- **If not:** follow what `blocked` says once, then preview again. If it's still blocked, **Note it** and end the sheet here.

**9. Turn CH1 on. Prompt.** `supply_output_on` with step 8's `arguments`.
- **Before the call, ask:** "Read the whole prompt before you approve. It should name CH1 only, at 2 V and 0.1 A, with a timer of 300 seconds. It also says what happens to CH1's own shutoffs. After your Yes it can take 15 seconds. Leave the panel alone until then. Is anything unclear in it?"
- **Expect:** `outputs` shows CH1 `on` and every other output `off`. `measured` is about 2 V and about 0 A. `notes` is empty.
- **Ask:** nothing yet. Go straight to step 10.
- **If not:** if CH1 is off and nothing else is on, **Note it** with every note, and go to step 11. Otherwise **Stop**.

**10. Read it back.** `supply_status()`
- **Expect:** CH1 is `on` and `regulation` is `CV`. Every other output is `off`. `timers` shows when Beamfind will turn CH1 off.
- **Ask:** "What does the screen show for CH1? Did any other output come on? What are CH1's OVP and OCP values now, and are they on?"
- **If not:** **Stop**.

**11. Turn it off.** `supply_output_off(channels=["CH1"])`
- **Expect:** every output reads `off`.
- **Ask:** "Is every output off?"
- **If not:** **Stop**. Write down any voltage it reported.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: a shutoff, two outputs, a live change, the timer and `bench_safe`

**12. Let CH1 shut itself off. Prompt.** Preview as in step 8, with `timer_s=600`, then `supply_output_on` with its `arguments`.
- **Before the call, ask:** "This turns CH1 on as before, for up to 600 seconds. Once it's on, I'll ask you to set its OVP so low that it shuts off. Are you ready?"
- **Expect:** CH1 `on`.
- **Ask:** "Select CH1, but not with its **On/Off** key. Press **OVP**, type 1 and press **OK** briefly. Does the screen show OVP on, at 1 V? What did CH1 do? Is there any message, and what does it say, word for word?"
- **If OVP shows off and CH1 is still on:** have the person press **OVP** once more, so that it shows on, and ask again. If CH1 stays on with OVP on at 1 V, write that down and go on.
- **Then:** `supply_status()`. **Write down** what it says of CH1: `off`, `on` or `unknown`. Rigol doesn't say what the switch reads after a shutoff, so we don't know what to expect. <!-- untested: dp800-trip-state -->
- **Then:** `supply_output_off(channels=["CH1"])`, which also ends the timer. **Expect:** every output reads `off`.
- **If not:** if CH1 is still on after the turn-off, or the screen showed it off and Beamfind read it `on`, **Stop**. The second is one of the things we want to know, so write it down.

**13. Turn it on after a shutoff. Prompt.** First ask: "Select CH1, but not with its **On/Off** key. Press **OVP**, type its old value and press **OK** briefly. Does OVP show on? Is CH1 still off?" Give them the value from step 10. Then preview as in step 8.
- **Expect:** one of the `notes` says that CH1's over-voltage shutoff has tripped, and asks if you know why.
- **Then:** `supply_output_on` with the preview's `arguments`.
- **Before the call, ask:** "The prompt should say that CH1's over-voltage shutoff has tripped, and that your Yes clears it. Do you see that line?"
- **Expect:** either CH1 is `on`, or it reads `off` and a note says that an earlier trip may still block it. Every other output is `off`. **Both are good results.** By Rigol's own words it may stay blocked, and nobody has tried. <!-- untested: dp800-blocked-after-trip -->
- **Ask:** "Is CH1 on? Is there any message on the screen?"
- **Then:** `supply_output_off()`. **Expect:** every output reads `off`.
- **If CH1 stayed off:** do step 21 now, and not again later. A power switch can leave errors in the log, and a report with an error in it can't confirm your model. Then ask the person to switch the supply off at its power switch, and on again. When it has started, do step 2 again, then step 6, and go on. **Write down** in step 14 whether CH1 comes on again. The person adds what the later steps show to the issue, as a comment.
- **If not:**
  - No note names a shutoff that tripped: **Note it**, and go on without a turn-on if the preview is blocked.
  - Anything else is on, or stays on: **Stop**.

**14. Two outputs in one call. Prompt.** `supply_preview_output_on(channels=["CH1", "CH2"], timer_s=600)`, then `supply_output_on` with its `arguments`.
- **Before the call, ask:** "The prompt should name CH1 at 2 V and CH2 at 1 V, both limited to 0.1 A, for up to 600 seconds. Its last line says that CH2 follows CH1 at once. Is anything unclear in it?"
- **Expect:** CH1 and CH2 are `on`, and CH3 is `off`.
- **Ask:** "Which outputs are on?"
- **If not:** if only one came on, call `supply_output_off()` and **Note it**: a second command that gets lost is one of the things we want to know. Skip step 15, and turn CH1 on again as in step 12 before step 16. For anything else, **Stop**.

**15. Turn off one and leave the other.** `supply_output_off(channels=["CH2"])`
- **Expect:** CH1 reads `on`, and every other output `off`.
- **Ask:** "Is CH2 off? Is CH1 still on?"
- **If not:** if CH2 is still on, **Stop**. If CH1 went off too, **Note it**, and turn it on again as in step 12 before step 16.

**16. Change CH1 while it's on. Prompt.** `supply_set_live(channel="CH1", expect_before={"volts": 2, "amps": 0.1}, timer_s=60, volts=1.5)`
- **Before the call, ask:** "The prompt should show CH1 going to 1.5 V, with 60 seconds on the timer. When you approve it, note the time, and watch CH1 on the screen until it goes off."
- **Expect:** CH1 is `on`, and `measured` is about 1.5 V. Every other output is `off`.
- **Ask:** nothing yet. The question is in step 17.
- **If not:** if the call was refused because CH1 had gone off, its timer ran out: see the rules above. Otherwise **Stop**.

**17. Let the timer run out.** Wait until 90 seconds after the approval, then `supply_status()`
- **Expect:** every output is `off`, and `timers` is empty. Beamfind runs this timer, not the supply.
- **Ask:** "What did the screen show for CH1 after you approved? Did it go off by itself, and about how long did that take?"
- **If not:** **Stop**.

**18. Turn it on at the panel, then use `bench_safe`.** Ask first: "This step ends with `bench_safe`, which turns off every supply, generator and load in your bench file. Is that all right now?" Wait for the answer. On a no, use `supply_output_off()` instead, and look at its `outputs`.
- **Ask:** "Press CH1's **On/Off** key once, and tell me straight away. What came on?"
- **Then:** `supply_status()`. **Expect:** CH1 is `on`, at about 1.5 V, and nothing else.
- **Then:** `bench_safe()`. **Expect:** every output of `supply` reads `off`, and `all_off` is true. `cannot_switch` may name the supply's trigger outputs.
- **Ask:** "Is every output off?"
- **If not:**
  - CH1 is on at the panel and Beamfind says `off`, or anything of this supply's stays on: **Stop**.
  - `all_off` is false because of another instrument: **Note it**, and check that instrument before going on.

**19. Optional: an over-current shutoff, with a clip lead. Two prompts.** Ask first: "This step shorts CH1 with a clip lead, at 2 V and 0.1 A at most. Skip it if you'd rather not. Shall we do it?" On a no, write "not run" and go to step 20.
- `supply_configure(channel="CH1", volts=2, amps=0.1)`
- **Ask,** once every output reads `off`: "Does the screen show about 0 V for CH1? Then connect a clip lead from CH1's plus to its minus, and nothing else. Select CH1, but not with its **On/Off** key, press **OCP**, type 0.05 and press **OK** briefly. Does OCP show on, at 0.05 A?"
- Preview as in step 8. **A note must say that CH1's over-current shutoff stays at 0.05 A.** If it says anything else, don't turn CH1 on: OCP is off, so have it switched on and preview again. Then `supply_output_on` with the `arguments`.
- **Expect:** CH1 comes on and `regulation` in `measured` is `CC`, or it reads `off` and a note says that its over-current shutoff tripped. Rigol gives this shutoff a tolerance of half an amp, so both are possible.
- **Ask:** "Is CH1 on? Is there any message, word for word?"
- `supply_output_off()`. **Expect:** every output reads `off`.
- **Ask:** "Does the screen show about 0 V for CH1? Then take the clip lead off. Select CH1, press **OCP**, type its old value and press **OK** briefly." Give them the value from step 10.
- **Only if it tripped:** preview as in step 8. A note should say that the over-current shutoff has tripped. Then `supply_output_on` with its `arguments`, and `supply_output_off()`. Whether CH1 came on or stayed blocked, **Note it**. If it stayed blocked, skip step 20 and do step 21. After that, have the supply switched off and on, and do step 2 again.

**20. Optional: the time between two outputs, with a scope. Prompt.** On a no, write "not run" and go to step 21.
- `supply_configure(channel="CH1", volts=2, amps=0.1)` and `supply_configure(channel="CH2", volts=2, amps=0.1)`.
- **Ask,** once every output reads `off`: "Does the screen show about 0 V for both? Then connect one probe to CH1 and one to CH2, each with its ground on that output's minus. The scope joins the two minus terminals and earth, so nothing else may be connected to the supply or the scope. Set the scope to 1 V and 50 ms per division, and to one single capture as CH1 rises through 1 V. Is it waiting?"
- Preview `["CH1", "CH2"]` as in step 14, then `supply_output_on` with its `arguments`, then `supply_output_off()`.
- **Ask,** once every output reads `off`: "How long after CH1 did CH2 rise? If the screen shows about 0 V for both, take the probes off."

**21. Make the report now, before part 5.** If you made it in step 13, go on with part 5. Otherwise fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. It names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again. A query about a trigger line goes out only to a supply with the trigger option: without it, the report says that `command_query` doesn't take it, and that's fine.
- **Why now:** part 5 can leave errors in the log, and a report with an error in it can't confirm your model.

## Part 5: faults

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**22. Pull the cable while CH1 is on. Prompt.** This shows what the timer can't do: with the cable out, Beamfind can't turn CH1 off. `supply_configure(channel="CH1", volts=2, amps=0.1)`, then preview as in step 8, with `timer_s=60`, then `supply_output_on` with its `arguments`.
- **Before the call, ask:** "This time CH1 comes on for 60 seconds. Have your hand on the supply's USB cable. When I say CH1 is on, pull it out and leave it out. Then tell me when 90 seconds have passed since CH1 came on. Are you ready?"
- **Expect:** CH1 `on`. Tell the person to pull the cable now.
- **Then,** once they say it's out: `supply_status()`. **Expect:** an error saying the supply can't be reached. Next, `bench_status()`: CH1 is `unknown`, never `off`.
- **Ask, after 90 seconds:** "Is CH1 still on? Was it on when you pulled the cable?"
- **Expect at the panel:** CH1 stays on past its 60 seconds. That is a known limit, not a fault.
- **If not:** if CH1 went off before the cable was out, that isn't a fault: write it down, ask the person to plug the cable in, and call `supply_output_off()`. Then repeat the step, or go to step 24. If Beamfind says CH1 is `off` while the cable is out, **Stop**, starting at the panel.

**23. Plug it back in.**
- **Ask:** "Plug the cable back in, tell me at once, and watch CH1. Does it go off by itself, and how long does it take?"
- **Expect:** Beamfind turns CH1 off by itself, usually within about 30 seconds.
- **Then:** 45 seconds after the cable went in, whatever happened, `supply_output_off()`. **Expect:** every output reads `off`.
- **If not:** if CH1 didn't go off by itself but `supply_output_off` worked, **Note it**. If CH1 is still on, **Stop**.

**24. Switch it off and on,** with every output off.
- **Ask:** "Switch the supply off at its power switch."
- **Then:** `supply_status()`. **Expect:** an error saying the supply can't be reached.
- **Ask:** "Switch it on again, and tell me when it has started. Is anything on? What voltage and current settings does it show?"
- **Then:** `supply_status(full=true)`. **Expect:** every output is `off`. `setup` has its power-on setting. With `DEFAULT` the settings are Rigol's own, 0 V and the full current. With `LAST` they are the ones from before.
- **If not:** if an output came on, **Stop**. If it doesn't connect, try once more, then **Stop**.

## Part 6: by its own network port (45 minutes)

Only if the supply has a network port, and only after parts 1 to 3 went well over USB. <!-- untested: dp800-network --> It can't be in the bench file twice, so its USB entry goes first. **Read [what owners report](../guide/rigol-dp800.md#over-your-network) before you start: the port can hang, and then only the power switch turns an output off.** Stay beside it for the whole part. Nothing is connected to any output, and only CH1 comes on, at 1 V and 0.1 A.

**Before each turn-on, tell the person:** "If the supply seems frozen, a call fails or an output isn't as you expect, switch the supply off at its power switch at once. Don't wait for me." Then this part ends there. A failed call is expected only while they've pulled the cable for a step, and in the minute after it's back.

**25. Add it.** Have Claude remove the USB entry and ask the supply with `bench_identify_network`, with its address and no link. Then add it with the same limits. Two prompts for the bench file, and one for the question. Call `bench_release(instruments=["supply"])` before each `bench_restart`, and reserve it again as in step 5 after the last one. **The report's time begins after that restart,** so write it down.
- **Expect:** its model, and the serial number that it gave over USB. After the restart, `supply_status()` reads every output `off`.
- **If not:** if nothing answers, or another model or serial number does, **Note it** and end the part here.

**26. On for 20 idle minutes, then a stop. Prompt.** `supply_configure(channel="CH1", volts=1, amps=0.1)`, then `supply_preview_output_on(channels=["CH1"], timer_s=1800)`, then `supply_output_on` with its `arguments`.
- **Before the call, ask:** "The prompt should name CH1 only, at 1 V and 0.1 A. It should also say that the supply's network port is known to hang, and that only its power switch then turns it off. Do you see that line?"
- **Expect:** CH1 `on`. Then call nothing for 20 minutes.
- **Then:** `supply_output_off()`. **Expect:** every output reads `off`.
- **Ask:** "Is every output off? Do the keys still select an output?"
- **If not:** if the call can't confirm off, have the person use the power switch at once. Then write down whether the keys still worked, how long the port had been idle, and what `bench_status()` says.

**27. Does an output change as the connection comes and goes? Prompt.** Turn CH1 on as in step 26, with `timer_s=600`.
- **Ask:** "Watch CH1, and pull the network cable out of the supply. Did anything change? Wait 40 seconds and plug it back in. Did anything change now?"
- **Then:** `supply_status()`, up to three times. **Expect:** CH1 reads `on`, and the screen says the same.
- **Ask:** "Did CH1 change as I read it?" No manual says what happens here, so write down what the person saw, whatever it was.
- **Then:** `supply_output_off()`. **Expect:** every output reads `off`.
- **If not:** as in step 26.

**28. The cable out until the timer is due. Prompt.** Turn CH1 on as in step 26, with `timer_s=60`.
- **Ask:** "Pull the network cable out now and leave it out. Tell me when 90 seconds have passed since CH1 came on. Is it still on?"
- **Then:** `bench_status()`. **Expect:** CH1 is `unknown`, never `off`, and a notice says that its turn-off was due.
- **Ask:** "Plug the cable back in, and watch CH1. Does it go off by itself, and how long does it take?"
- **Expect:** it goes off, usually within about 30 seconds. Then `supply_status()` reads every output `off`, and the notice in `bench_status()` is gone.
- **If not:** if CH1 is still on after a minute, `supply_output_off()`. If that can't confirm off either, the power switch.

**Afterwards,** make a report of this part as in step 21, from the time that you wrote down in step 25. It says by itself that the supply was reached by its network port. **Did it hang?** Then write into the report what else is on that network, such as iPhones, and whether the lab machine runs avahi-daemon. If you want USB back, have Claude remove this entry and add the old one.

## Put it back

1. `supply_output_off()`. Every output reads `off`. Nothing is connected.
2. `supply_configure` for each output, with its volts and amps from step 2. Beamfind refuses a value over a bench limit, or one that isn't below the output's shutoff: ask the person to set that one at the panel.
3. **Tell the person that the shutoffs of the outputs you turned on have changed,** and what OVP and OCP were in step 2. Beamfind can't put them back. They set them at the panel: select the output, press **OVP** or **OCP**, type the value and press **OK** briefly. Pressing **OVP** or **OCP** again switches it on or off. This goes for the short version too.
4. **If step 1 raised a limit,** lower it to what you wrote down with `supply_limits_lower`. If step 1 asked for the shutoffs or gave a limit of `"none"` a number, the bench file has that from now on. If the person doesn't want that, `supply_limits_raise` changes it, with its own prompt.
5. `supply_status()`: everything is off, and the settings match step 2.
6. `bench_release(instruments=["supply"])`.
7. If you haven't made the report yet, fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
8. **Last of all,** name to the person what they switched off for this sheet, such as a timer, a trigger input, tracking or Sense. A timer, a delayer or a trigger input can change or switch an output as soon as it's on again, so they do that only when it can do no harm.
