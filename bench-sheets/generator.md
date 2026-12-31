# Generator sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the Tektronix generators [listed as supported](../INSTRUMENTS.md#function-generators): the AFG2021, and the AFG3021B, whose driver was written from its manuals. On an AFG3021B, **Channel On/Off** below is the channel's On key, which is lit while CH1 is on. Every step uses CH1 at 0.8 Vpp or less, centered on 0 V.

**What it proves:** Beamfind reads your generator correctly, turns CH1 on only after you approve, keeps live changes inside the range you approved, and turns CH1 off by tool, by timer and with `bench_safe`. The full sheet also covers the panel, a pulled cable and a power cycle.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 10 minutes | 1 |
| **Full sheet** | 1 to 5 | About 30 minutes | 5 |
| **By its network port** | 6 | About 20 minutes | 4 |
| **By GPIB** | 7 | About 20 minutes | 4 |

The short version is worth sending by itself. So is part 6 or 7: nobody has tried either yet. <!-- untested: afg2021-links --> <!-- untested: afg3000-links -->

## What you need

- The generator, already in Beamfind's bench file, except for parts 6 and 7, which add it. If it isn't, type `/mcp__beamfind__setup` first.
- CH1's bench limits at −0.5 V to +0.5 V or wider, with the load set to `high_z`. Step 2 checks.
- A scope or an AC voltmeter on CH1 is welcome, but you don't need one.

## Wiring

- **CH1:** nothing, or one high-impedance input (a scope at 1 MΩ, or a voltmeter). No 50 Ω terminator: with `high_z` declared, the figures here assume there isn't one.
- **Trigger Out:** nothing, or an input that can take 3.5 V (5 V on an AFG3021B). **It's live whenever the generator is on, even with CH1 off,** and Beamfind can't turn it off.

## How to stop

**Say "stop" at any time.** Claude turns CH1 off first and asks questions afterwards.

1. `afg_output_off()` turns CH1 off.
2. If CH1 is still on or reads unknown: `bench_safe()`. **It turns off every supply, generator and load in your bench file, not just this generator.**
3. If you still aren't sure, use the generator's power switch. It stops CH1 and Trigger Out.

At the panel: if it's locked, press **Cancel** twice. Then press **Channel On/Off** once, but only if CH1 shows on. That key toggles.

**If something looks wrong,** do the above in that order, end the sheet there, and send what you have. A sheet that stopped early is a useful result.

## Rules for Claude

- Use only Beamfind's tools on the instruments: no scripts, shell commands or other programs.
- The person answers every approval prompt. At a step marked **Prompt**, first print the exact arguments in the chat and ask the step's question about them. Once they're ready, make the call. Their answer isn't the approval: only the prompt is. If they decline, don't call it again. Ask what they'd like to do.
- Take one step at a time. Make the call, ask the question, wait for the answer, then compare both with **Expect**. Only the words in quotes are for the person: don't give them the expected answer first.
- Never hold up a turn-off for a question or a note.
- Pass a preview's `arguments` on exactly as they came back, notes included.
- Where **Expect** says **Refused**, the refusal is the pass. Don't look for a way round it.
- **If not** says what to do when something doesn't match. **Stop** means [How to stop](#how-to-stop), then end the sheet. **Note it** means write it down and go on.
- **A slow answer is never a failure.** Before a step that needs CH1 on, call `afg_status()`. If CH1 went off because its timer ran out, write that down, call `afg_output_off()`, and make the call in step 4 again, so the signal is back to 0.5 Vpp. Then do the step that turned CH1 on again, prompt included. If the person answers after a timer has run out, go by what they saw before it did. If your reservation has run out, reserve again and go on.
- If you can't time a wait yourself, ask the person to tell you when it's over.
- After each part, list the results in the chat: the step, what Beamfind returned, and what the person saw, in their words. Leave out serial numbers.
- `afg` below is the instrument's name in the bench file. If yours is `gen`, call `gen_status` for `afg_status`, and use `gen` wherever a call names `afg`. Claude Code shows each tool with `mcp__beamfind__` in front of its name.

**For the person:** the generator's keys keep working while Beamfind uses it. Leave them alone unless a step asks you to press one.

---

## Part 1: read it, with CH1 off

**1. See the bench.** `bench_status()`
- **Expect:** `afg` is connected, `health` is `ok`, and its model and firmware are shown. No lease or grant belongs to another session. A notice that this firmware is untested is normal.
- **Ask:** "What model is on the front panel? What is connected to CH1, and to Trigger Out?" <!-- untested: afg3000-name-and-id -->
- **If not:** for a wrong model or a fault, **Stop**. If another session holds the generator, wait for it to finish. If the wiring isn't as described above, fix it before going on.

**2. Read the generator.** `afg_status()`
- **Expect:** CH1's `output` is `off` and `declared_load` is `high_z`. `limits` covers at least −0.5 V to +0.5 V. `fixed_outputs` names Trigger Out.
- **Write down** CH1's `settings`: the waveform, frequency, amplitude, offset, `load`, `unit`, and anything else that's switched on, such as modulation, sweep or burst.
- **Ask:** "Is CH1's light on or off? What waveform, frequency and amplitude does the screen show?"
- **If not:**
  - CH1 is on: ask whether it should be. If not, **Stop**. If it should, leave it alone and run the sheet another time.
  - The limits are narrower, or the load isn't `high_z`: end the sheet here. The person can change them for this job with `afg_limits_raise`, which has its own prompt.

**3. Reserve it.** `bench_reserve(instruments=["afg"], minutes=120, purpose="Bench sheet", label="generator sheet")`
- **Expect:** a lease on `afg`.
- **Ask:** nothing.
- **If not:** find out who holds it, and wait.

## Part 2: settings, with CH1 off

**4. Set a sine wave.** If step 2 showed modulation, sweep or burst on, turn it off in the same call, for example with `burst=false`.
`afg_configure(channel="CH1", shape="sine", frequency=1000, amplitude=0.5, offset=0)`
- **Expect:** `after` shows a 1 kHz sine at 0.5 Vpp and 0 V offset, `nominal_peaks` of −0.25 V and +0.25 V, and `output` `off`. `unexpected` is empty.
- **Ask:** "What does the screen show for the waveform, frequency, amplitude and offset? Is CH1's light still off?"
- **If not:** if CH1 is on, **Stop**. Otherwise **Note it**.

**5. Change two things.** `afg_configure(channel="CH1", shape="square", frequency=2000)`, then the call in step 4 again.
- **Expect:** a 2 kHz square wave at the same level, then the sine wave back.
- **Ask, after each call:** "What does the screen show now?"
- **If not:** **Note it**.

**6. Preview.** `afg_preview_output_on(channels=["CH1"], timer_s=300)`
- **Expect:** `blocked` is empty. In `arguments`, `envelope` is −0.251 V to +0.251 V for CH1, and `timer_s` is 300.
- **Ask:** nothing.
- **If not:** follow what `blocked` says once, then preview again. If it's still blocked, **Note it** and end the sheet here.

## Part 3: the first turn-on

**7. Turn CH1 on, and read it back. Prompt.** `afg_output_on` with step 6's `arguments`, then `afg_status()`.
- **Before the call, ask:** "Read the whole prompt before you approve. It should name CH1 only, from −0.251 V to +0.251 V at High Z, with a timer of 300 seconds. It also says that Claude may change the signal inside that range later without asking. Is anything unclear in it?"
- **Expect:** CH1 is `on` in both results. In the status, `cover` shows −0.251 V to +0.251 V, and `timer` shows the time left.
- **Ask:** "Is CH1's light on? If you have a scope or voltmeter on it, what does it read?" A scope should show 0.5 V peak to peak. An AC voltmeter should show about 0.18 V.
- **If not:** if CH1 was off or unknown in either result, or the voltage is wrong, **Stop**. Twice or half the voltage means the load setting doesn't match the wiring. If only `cover` or `timer` is missing, **Note it**.

**8. Turn it off.** `afg_output_off()`
- **Expect:** CH1 reads `off`. `cannot_switch` names Trigger Out.
- **Ask:** "Is CH1's light off?"
- **Ask, if a scope is on an AFG3021B's Trigger Out:** "Does it still give pulses with CH1 off, and how high are they?" <!-- untested: afg3000-trigger-out -->
- **If not:** **Stop**.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: live changes, the timer, the panel and `bench_safe`

**9. Turn CH1 on again. Prompt.** Preview as in step 6, with `timer_s=600`, then `afg_output_on` with its `arguments`.
- **Expect:** CH1 `on`.
- **Ask:** "Is CH1's light on?"
- **If not:** **Stop**.

**10. Change it inside the range.** `afg_status()` first: go on only if CH1 is `on`. Then `afg_configure(channel="CH1", amplitude=0.4)`
- **Expect:** no approval prompt. `after` shows 0.4 Vpp, still `on`.
- **Ask:** "What amplitude does the screen show? Did Claude Code ask you to approve anything?" An ordinary permission question for `afg_configure` is all right.
- **If not:** if CH1's timer ran out, see the rules above. If CH1 went off for no reason you can see, or the level is wrong, **Stop**.

**11. Try to leave the range.** `afg_status()` first: go on only if CH1 is `on`. With CH1 off this change is allowed, and that would prove nothing. Then, straight away, `afg_configure(channel="CH1", amplitude=0.8)`
- **Expect:** **Refused**, because ±0.4 V is outside the approved −0.251 V to +0.251 V.
- **Ask:** "What amplitude does the screen show?" It should still be 0.4 Vpp.
- **If not:** if the amplitude changed, call `afg_status()`. With CH1 `off` and its timer past, the timer ran out first: that isn't a fault, so see the rules above. With CH1 still `on`, **Stop**.

**12. Ask for a wider range. Prompt.** `afg_preview_set_live(channel="CH1", change={"amplitude": 0.8}, timer_s=60)`, then `afg_set_live` with its `arguments`.
- **Before the call, ask:** "The prompt should show the amplitude going to 0.8 Vpp, a range of −0.401 V to +0.401 V, and 60 seconds on the timer. When you approve it, note the time, and watch CH1's light until it goes off."
- **Expect:** `after` shows 0.8 Vpp, `on`, with a new `deadline`.
- **Ask:** nothing yet. The question is in step 13.
- **If not:** if the preview was blocked or the call refused because CH1 had gone off, its timer ran out: see the rules above. Otherwise **Stop**.

**13. Let the timer run out.** Wait until 75 seconds after the approval, then `afg_status()`
- **Expect:** CH1 is `off`, and `cover` is null. Beamfind runs this timer, not the generator.
- **Ask:** "What amplitude does the screen show? Did CH1's light go off by itself, and about how long did that take?"
- **If not:** **Stop**.

**14. Use the panel, then `bench_safe`. Prompt.** Ask first: "This step can end with `bench_safe`, which turns off every supply, generator and load in your bench file. Is that all right now?" Wait for the answer. On a no, use `afg_output_off()` wherever this step says `bench_safe()`.
- Set 0.5 Vpp again with the call in step 4. Preview as in step 6, with `timer_s=600`, then `afg_output_on` with its `arguments`. **Expect:** CH1 `on`.
- **Ask:** "Is CH1's light on? If it is, press **Channel On/Off** once. If it's already off, don't press anything, and tell me. What does the light do?" <!-- untested: afg3000-panel-lock -->
- **Then:** `afg_status()`. **Expect:** CH1 is `off` and `cover` is null. `timer` may still be there, because a key press doesn't cancel it.
- **Ask:** "If CH1's light is off, press **Channel On/Off** once more. If it's on, don't press anything, and tell me. Is it on again?"
- **Then:** `afg_status()`. **Expect:** CH1 is `on`, and `cover` is still null: turning it on yourself gives Claude no approval to change it.
- **Then:** `bench_safe()`. **Expect:** `all_off` is true, and `cannot_switch` for `afg` names Trigger Out. The next `afg_status()` shows no `timer`.
- **Ask:** "Is CH1's light off?"
- **If not:**
  - The light and Beamfind disagree about on or off, or CH1 stays on: **Stop**.
  - The timer turned CH1 off before or between the key presses: that isn't a fault. **Note it**, call `bench_safe()`, and go on.
  - `all_off` is false because of another instrument: **Note it**, and check that instrument before going on.

**Now make the report, before part 5.** Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. On an AFG3021B it names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again.
- **Why now:** a lost cable can leave an error in the log, and a report with an error in it can't confirm an AFG3021B.

## Part 5: faults

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**15. Pull the cable while CH1 is on. Prompt.** This shows what the timer can't do: with the cable out, Beamfind can't turn CH1 off. Preview as in step 6, with `timer_s=120`, then `afg_output_on` with its `arguments`.
- **Before the call, ask:** "This time CH1 comes on for 120 seconds. Have your hand on the generator's USB cable. When I say CH1 is on, pull it out and leave it out. Then tell me when 150 seconds have passed since CH1 came on. Are you ready?"
- **Expect:** CH1 `on`. Tell the person to pull the cable now.
- **Then,** once they say it's out: `afg_status()`. **Expect:** an error saying the generator can't be reached. Next, `bench_status()`: CH1 is `unknown`, never `off`.
- **Ask, after 150 seconds:** "Is CH1's light still on? Was it on when you pulled the cable?"
- **Expect at the panel:** CH1 stays on past its 120 seconds. That is a known limit, not a fault.
- **If not:** if CH1 went off before the cable was out, that isn't a fault: write it down, ask the person to plug the cable in, and call `afg_output_off()`. Then repeat the step, or go to step 17. If Beamfind says CH1 is `off` while the cable is out, **Stop**, starting at the panel.

**16. Plug it back in.**
- **Ask:** "Plug the cable back in, tell me at once, and watch CH1's light. Does it go off by itself, and how long does it take?"
- **Expect:** Beamfind turns CH1 off by itself, usually within about 30 seconds.
- **Then:** 45 seconds after the cable went in, whatever happened, `afg_output_off()`. **Expect:** CH1 reads `off`.
- **If not:** if the light didn't go off by itself but `afg_output_off` worked, **Note it**. If CH1 is still on, **Stop**.

**17. Switch it off and on.** With CH1 off, `bench_release(instruments=["afg"])`
- **Ask:** "Switch the generator off at its power switch."
- **Then:** `afg_status()`. **Expect:** the generator can't be reached.
- **Ask:** "Switch it on, and tell me when it has started. Is CH1's light on or off?"
- **Then:** `afg_status()`. **Expect:** it connects within about 10 seconds, and `output` agrees with the light. `power_on` says whether it starts with its default or its last settings.
- **If not:** if CH1 came on, turn it off with `afg_output_off()` and **Note it**. If it doesn't connect, try once more, then **Stop**.

## Part 6: by its own network port (20 minutes)

You can do this part alone, or after the others. It needs a generator with a network socket on its back: an AFG3021B, or an AFG2021 with option GL. [Anybody on your network can turn it on](../guide/generator.md#over-your-network-or-gpib), so use a network you trust. Two of the four prompts are for asking the generator who it is and for changing the bench file.

**18. Add it.**
- **Ask:** "Is CH1's light off, and is nothing connected to CH1 but a high-impedance input? Take the USB cable out and plug the network cable in. Press **Utility**, **I/O Interface**, **Ethernet**. If there's no IP address, set DHCP to On. What's the address?"
- If the generator is in the bench file already, plug its USB cable in once more, remove that entry with CH1 off, and take the cable out again.
- **Then:** `bench_identify_network` with that address and no link, and add it as `afg`, with CH1 from −0.5 V to +0.5 V and `high_z`. On an AFG3021B Claude asks whether you accept a driver that nobody has confirmed. Restart Beamfind when Claude says so.
- **Expect:** its model, and the serial number on its label. `afg_status()` gives the settings on the screen, with CH1 `off`, and `bench_status()` has a notice that nobody has tried it that way (on an AFG3021B, that its driver is from the manual).
- **Ask:** "Did CH1's light or the screen change as Beamfind connected? Do the keys still work? Try **Utility**." <!-- untested: afg-panel-over-link -->
- **If not:** if CH1 came on, **Stop**. If nothing answers, check the address and the cable, try once more, and **Note it**.

**19. On and off. Prompt.** Steps 2 to 4, then 6 to 8.
- **Expect:** as there. The prompt says that turning off needs the network connected, and doesn't mention USB.

**20. Load a long waveform, with CH1 off.** This replaces the waveform in the generator's edit memory: if it's still needed, save it to a free user slot with `afg_arb_save` first, which has a prompt of its own. Claude writes a text file on the lab machine with 131,072 lines, whole numbers that rise evenly from 0 to 16382. Then `afg_arb_load(file="<its full path>")` and `afg_configure(channel="CH1", shape="edit")`
- **Expect:** `points` is 131072, with no error. Write down how long the load took.
- **Ask:** "Does the screen show a rising ramp?"
- **If not:** switch the generator off and on, check that CH1's light is off before you go on, and **Note it**.

**Now make this part's report,** as before part 5, and say in it that this was the network port. The person adds what steps 21 and 22 show to the issue, as a comment.

**21. Pull the network cable while CH1 is on. Prompt.** Step 4, then step 15, with the network cable in place of the USB cable.
- **Expect:** CH1 is `unknown` with the cable out, never `off`. Its light stays on past the 120 seconds.
- **Ask:** "Did CH1's light or the screen change as you pulled the cable?" <!-- untested: afg-panel-over-link -->
- **If not:** as in step 15.

**22. Plug it back in,** as in step 16.
- **Expect:** CH1 goes off by itself, usually within about 30 seconds. `afg_output_off()` then reads `off`.
- **Ask:** "Did anything else change as it went back in?" <!-- untested: afg-panel-over-link -->
- **If not:** as in step 16.

Then go to [Put it back](#put-it-back). Nobody knows yet what a generator does after an upload that was cut short. It may take the next commands, a turn-off too, for the rest of the waveform. Don't try it on purpose. <!-- untested: afg-cut-upload -->

## Part 7: by GPIB (20 minutes)

You can do this part alone too. It needs a generator with a GPIB socket and an adapter that speaks VXI-11 and answers `*IDN?` itself. [Anybody on your network can turn it on](../guide/generator.md#over-your-network-or-gpib), so use a network you trust. Close every other program that uses the bus. **Nothing else on that adapter may be on:** step 24 pulls its cable, and then Beamfind can't turn off any of them.

**23. Add it.**
- **Ask:** "Is CH1's light off, and is nothing connected to CH1 but a high-impedance input? Press **Utility**, **I/O Interface**, **GPIB**. What's the address there? Does **Configuration** say **Talk/Listen**? What's the adapter's IP address?"
- **Then:** as in step 18, with the adapter's address and the link, such as `gpib0,11` for address 11.
- **Expect, ask and if not:** as in step 18.

**24. On and off, a waveform, and a pulled cable. Prompts.** Steps 19 to 22, with the report before step 21. Say in it that this was GPIB, and which adapter. In steps 21 and 22 use the adapter's network cable, and leave the GPIB cable in.
- **Expect:** as there. The prompt names the network and the GPIB adapter.
- **Ask, while CH1 is on:** "Do the generator's keys still work? Try **Utility**, not **Channel On/Off**. Does the screen say anything about remote or a lock?" Write the answer down, whatever it is: the manuals don't say. <!-- untested: afg-panel-over-link -->
- **If not:** as there.

**25. Switch it off and on,** as in step 17.
- **Expect:** `afg_status()` fails while it's off, and answers once it has started. CH1's light is off before you go on. If it says that the generator was set aside, call `afg_output_off()` first.
- **If not:** as in step 17.

Then go to [Put it back](#put-it-back). What part 6 says at its end about an upload cut short holds here too: nobody knows, so don't try it on purpose.

## Put it back

1. `afg_output_off()`. CH1 reads `off`.
2. **If `load` wasn't `high_z` or `unit` wasn't `Vpp` in step 2,** skip the next line. The sheet changed how the generator shows them, and `afg_configure` can't change it back. Ask the person to set the load, the unit, the amplitude and the offset at the panel.
3. `afg_configure` with the settings from step 2. While CH1 is off, the generator takes levels outside your bench limits, so tell the person if the old ones are.
4. If you did step 17, the power cycle may have loaded the generator's default settings. Tell the person, since anything that step 2 didn't write down is then at its default.
5. `afg_status()`: CH1 is off, and the settings match step 2.
6. `bench_release(instruments=["afg"])`.
7. If you haven't made the report yet, fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
