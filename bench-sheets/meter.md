# Meter sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the Tektronix DMM4020, Fluke 8808A and Fluke 45 [listed as supported](../INSTRUMENTS.md#meters), over RS-232.

**What it proves:** Beamfind reads your meter correctly, and its settings and readings match the display. The full sheet also covers a small current, a panel you take back, a pulled cable and a power cycle.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 10 minutes | None |
| **Full sheet** | 1 to 5 | About 30 minutes | 1 |

The short version is worth sending by itself. It never measures current.

## Start with the leads

A meter has no off switch that Beamfind can use, so the leads are your protection.

- **Take every lead off the meter now,** and take the meter out of any circuit.
- Never put leads in both current jacks.
- Never put a current lead straight across a battery or a supply. It is close to a short circuit.
- **No setting of the meter asks for your approval,** current included. Resistance, continuity and diode tests push a small current through whatever the leads touch. In this sheet they touch only each other or a loose resistor.

## What you need

- The meter, already in Beamfind's bench file. If it isn't, type `/mcp__beamfind__setup` first.
- Two test leads that clip on, or a pair of clips for them, so your hands are free to type.
- A 1.5 V AA or AAA battery.
- A resistor of 100 Ω, ¼ W or more. It carries about 15 mA in part 4.
- One or two more clip leads, for part 4.

## How to stop

1. **Say "stop," and take a lead off.** That always works, and it's faster than any call. Claude makes no more calls until you say so.
2. **No Beamfind tool stops a meter.** `bench_safe()` skips it. If something else on your bench needs stopping, `bench_safe()` turns off every supply, generator and load in your bench file.
3. If you still aren't sure, use the meter's power switch.

**If something looks wrong,** do the above, end the sheet there, and send what you have. A sheet that stopped early is a useful result.

## Rules for Claude

- Use only Beamfind's tools on the instruments: no scripts, shell commands or other programs.
- The person answers every approval prompt. At a step marked **Prompt**, first print the exact arguments in the chat and ask the step's question about them. Once they're ready, make the call. Their answer isn't the approval: only the prompt is. If they decline, don't call it again. Ask what they'd like to do.
- Before every change of function, ask where the leads are. Wait for the answer.
- Take one step at a time. Make the call, ask the question, wait for the answer, then compare both with **Expect**. Only the words in quotes are for the person: don't give them the expected answer first.
- Where **Expect** says **Refused**, the refusal is the pass. Don't look for a way round it.
- **If not** says what to do when something doesn't match. **Stop** means [How to stop](#how-to-stop), then end the sheet. **Note it** means write it down and go on.
- **A slow answer is never a failure.** Wait until the person says the leads are in place before you take a reading. If a reading was taken too early, or a lead slipped, take it again. If your reservation has run out, reserve again and go on.
- After each part, list the results in the chat: the step, what Beamfind returned, and what the person saw, in their words. Leave out serial numbers.
- `meter` below is the instrument's name in the bench file. If yours is `dmm`, call `dmm_status` for `meter_status`, and use `dmm` wherever a call names `meter`. Claude Code shows each tool with `mcp__beamfind__` in front of its name.

The first reading after a change of function can take about 5 seconds.

---

## Part 1: read it, with no leads

**1. See the bench.** `bench_status()`
- **Ask first:** "Are all the leads off the meter?" Wait for a yes.
- **Expect:** `meter` is connected, `health` is `ok`, and its model and firmware are shown. No lease belongs to another session. A notice that this model or firmware is untested is normal.
- **Ask:** "What model is on the front panel? Which cables go from the computer to the meter, by maker and type?" <!-- untested: fluke45-cable -->
- **If not:** for a wrong model or a fault, **Stop**. If another session holds the meter, wait for it to finish.

**2. Read the settings.** `meter_status()`
- **Expect:** the function on each display, the range, the rate, `profile` (`dmm4020` for a DMM4020 or 8808A, `fluke45` for a Fluke 45), and `jack.declared`.
- **Write down** the function on each display, the range, autorange, the rate, the trigger type, and anything else the meter shows as on, such as REL, MIN MAX, dB or Touch Hold, to put back at the end. Write down `profile` and `jack` for part 4.
- **Ask:** "What function and range does the main display show? Is the second display on?"
- **If not:** **Note it**. If the meter shows a menu, ask the person to close it, then repeat the step.

**3. Read the display.** `meter_read(mode="latest")`
- **Expect:** the same reading as the display. With no leads it can drift, or show an overload.
- **Ask:** "What does the display show now?"
- **If not:** **Note it**, with both values.

## Part 2: settings, with no leads

**4. Reserve it.** `bench_reserve(instruments=["meter"], minutes=120, purpose="Bench sheet", label="meter sheet")`
- **Expect:** a lease on `meter`.
- **Ask:** nothing.
- **If not:** find out who holds it, and wait.

**5. DC volts.** `meter_configure(function="dc_volts", range="auto")`
- **Expect:** `after` shows `dc_volts` on the primary display with autorange on, and `stopped` is null.
- **Ask:** "Does the display show DC volts with autorange? Is there a remote mark on the display?"
- **If not:** **Note it**.

**6. Range and rate.** `meter_configure(range=20, rate="M")`, or `range=30` on a Fluke 45, then `meter_configure(range="auto", rate="S")`
- **Expect:** that range with autorange off and rate M, then autorange on again and rate S.
- **Ask, after each call:** "What range and speed does the display show?"
- **If not:** **Note it**. The full scale that your meter shows is useful by itself.

**7. The second display.** `meter_configure(display="secondary", function="ac_volts")`, then `meter_configure(clear_secondary=true)`
- **Expect:** AC volts on the second display, then no second display.
- **Ask, after each call:** "What does the second display show?"
- **If not:** **Note it**.

## Part 3: first readings

**8. A battery.**
- **Ask:** "Put one lead in the volts input and one in the common input. Leave the current jacks empty. Clip the leads to the battery, red to plus. Tell me when they're on."
- **Then:** `meter_read(mode="settled", timeout_s=20)`. **Expect:** `settled` is true, and `value` is about 1.2 to 1.7 V.
- **Ask:** "What does the display show?"
- **If not:** a negative value means the leads are swapped, which is harmless. If it doesn't settle, check the clips and read once more, then **Note it** with the readings.

**9. Beyond the range.** Keep the leads on the battery. `meter_configure(range=0.2)`, or `range=0.1` on a Fluke 45, then `meter_read()`
- **Expect:** `validity` is `overload` and `value` is null. The lowest range is well under 1.5 V, and this doesn't harm the meter.
- **Ask:** "What does the display show?"
- **If not:** **Note it**, with exactly what Beamfind returned.
- **Then:** `meter_configure(range="auto")`.

**10. Resistance.**
- **Ask:** "Take the leads off the battery, and put it aside. Clip the leads to the loose resistor, connected to nothing else. Tell me when they're on." Wait for a yes.
- **Then:** `meter_configure(function="ohms", range="auto")`, and `meter_read(mode="settled", timeout_s=30)`. **Expect:** about the resistor's marked value.
- **Ask:** "What does the display show?"
- **If not:** **Note it**, with both values.

**11. Continuity.** Ask the person to clip the leads to each other, and wait for a yes. `meter_configure(function="continuity")`, then `meter_read()`
- **Expect:** close to 0 Ω.
- **Ask:** "Does the meter beep? What does it show?"
- **If not:** **Note it**.
- **Then:** ask the person to take the leads apart, and `meter_configure(function="dc_volts", range="auto")`.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: current and the panel

Steps 12 to 15 need a current jack declared in the bench file, in `jack.declared` from step 2.

- **`10A` or `mA`:** use exactly that jack.
- **`none`,** or the wrong jack: skip to step 16. To do these steps another day, change `current_jack` and `wiring_date` with `bench_file_edit`, which has its own prompt, then call `bench_restart`. Claude Code may need `/mcp` afterwards.

**12. Wire a small circuit, with one end open.**
- **Ask:** "Move the red lead from the volts input to the current jack your bench file names. Leave the black lead in common. Connect battery plus to the resistor, and the other end of the resistor to the red lead. Leave the black lead loose for now. Is there a resistor between the battery and the meter?"
- **Expect:** a clear yes. The current will be about 15 mA with 100 Ω.
- **If not:** don't go on until there is.

**13. Measure it.** `meter_configure(function="dc_current", range="auto")`
- **Before the call, ask:** "There's no prompt for this one: the meter goes to DC current. Is the red lead in the jack that your bench file names, and the black lead still loose?" Wait for a yes.
- **Expect:** `after` shows `dc_current`, `stopped` is null, and a note says that this may have opened the circuit.
- **Then ask:** "Connect the black lead to battery minus, and tell me when it's on." Wait for a yes. `meter_read(mode="settled", timeout_s=20)`. **Expect:** about 0.015 A. On a DMM4020 or 8808A `jack` says `10A` for the 10 A jack and `mA or no lead` for the mA jack, and no note speaks of the lead. On a Fluke 45 it says `not checked`.
- **Ask:** "What does the display show, and in what unit?"
- **If not:** for 0 A, check the clips and the meter's fuse. If a note says that the lead is somewhere else, and it isn't, **Note it**: the check is wrong for this meter.

**14. Without a lead.** Skip this step with a Fluke 45.
- **Ask:** "Take the black lead off the battery." Wait for a yes. `meter_configure(function="ac_dc_current")`, then `meter_read()` and `meter_status()`. Write down `range` of the primary display. <!-- untested: fluke45-jack-acdc -->
- **Then ask:** "Take the red lead out of its jack." Wait for a yes, make both calls again, and write down `range` again. Then `meter_configure(function="dc_current")` and `meter_read()`.
- **Expect, with `10A` declared:** the last reading comes with a note that the lead isn't in the 10 A jack. With `mA` declared there's no note, since Beamfind can't tell that jack from no lead.
- **If not:** **Note it**.

**15. Leave current.** Ask the person to check that the black lead is off the battery, and wait for a yes. `meter_configure(function="dc_volts", range="auto")`
- **Expect:** `after` shows `dc_volts`, `stopped` is null, and the same note as in step 13.
- **Ask:** "Is the display back on DC volts?"
- **If not:** **Stop**.
- **Then:** ask the person to take the circuit apart and take every lead off the meter.

**16. Take the panel back.** Ask the person to check that no lead is on the meter. `meter_configure(function="dc_volts", range="auto")`, then `meter_status()`.
- **Ask, with a DMM4020 or 8808A:** "Press **S1**, then **SHIFT**, and no other S key. Then press the AC volts key. What does the display show?" That's what worked on our DMM4020. S1 may recall setup 1, so other settings can change too: step 2 has what they were.
- **Ask, with a Fluke 45:** "Press **SHIFT** once. Then press the AC volts key. What does the display show?"
- **Then:** `meter_status()`. **Expect:** `remote` is `taken_back`, and the primary display is `ac_volts`.
- **Then:** `meter_configure(function="dc_volts")`. **Expect:** **Refused**, naming `bench_reclaim`.
- **If not:** if the refused call changed the meter, **Stop**. Otherwise **Note it**. If the panel stays locked, `bench_release(instruments=["meter"])` gives it back: go on with step 18.

**17. Give control back. Prompt.** `bench_reclaim(instruments=["meter"])`, then `meter_configure(function="dc_volts", range="auto")`
- **Before the call, ask:** "This prompt lets Beamfind change the meter again. Are you finished at the panel?"
- **Expect:** `reclaimed` lists `meter`, and the meter goes to DC volts.
- **Ask:** "What does the display show?"
- **If not:** **Note it**.

## Part 5: faults

**18. Pull the cable.** With no leads on the meter:
- **Ask:** "Pull the USB end of the meter's serial cable."
- **Then:** `meter_status()`. **Expect:** an error saying the meter can't be reached, and no readings.
- **Ask:** "Plug it back into the same port."
- **Then:** wait 5 seconds, and `meter_status()`. **Expect:** it connects again, with the same function as before.
- **If not:** try once more. If it still fails, **Note it** and go to step 19.

**19. Switch it off and on.** `bench_release(instruments=["meter"])`
- **Ask:** "Switch the meter off and on, and tell me what function it starts in."
- **Then:** `meter_status()`. **Expect:** the same model, and the function that the display shows.
- **If not:** try once more. If it still fails, **Stop**.

## Put it back

1. Every lead is off the meter, or back where the bench file says it belongs. Ask.
2. `meter_configure` with the function and rate from step 2, and `range="auto"` if autorange was on there, or else that range. If that was a current function, leave the meter on DC volts and tell the person.
3. If the second display was on, `meter_configure(display="secondary", function=<from step 2>)`, unless that was a current function too.
4. **Tell the person what else was on in step 2,** such as REL, MIN MAX, dB, Touch Hold or another trigger type, so they can set it again at the panel. A change of function or the power cycle can clear these.
5. If Beamfind says the panel was taken back, it can't change settings until the person approves `bench_reclaim(instruments=["meter"])` in its own prompt. Or they can set the meter at the panel.
6. `meter_status()`: it matches step 2, apart from what the person was told. Then `bench_release(instruments=["meter"])`.
7. Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
