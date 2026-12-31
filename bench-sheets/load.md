# Load sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the OWON OEL15, OEL30 and OEL60 loads [listed as supported](../INSTRUMENTS.md#electronic-loads). **Not for an OEL85,** which Beamfind can't drive yet. Every step uses a 5 V source limited to 0.2 A.

**What it proves:** Beamfind reads your load correctly, turns its input on only after you approve, keeps live changes inside what you approved, and turns the input off by tool, by timer and with `bench_safe`. The full sheet also covers a grant, constant resistance and power, the panel, a pulled cable and a power cycle. If you agree to it, it also covers the load's own shutoff.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 15 minutes | 1 |
| **Full sheet** | 1 to 5 | About 40 minutes | 5 |

If Beamfind also drives your source, add one prompt each time you turn the source on. The short version is worth sending by itself.

## What you need

- The load, already in Beamfind's bench file, on its front USB port or its [rear port](../guide/load.md#its-rear-port). Say in the report which one. If it isn't, type `/mcp__beamfind__setup` first.
- The load's bench limits at 6 V, 0.2 A and 1.2 W or more. Step 2 checks.
- **A bench supply with a current limit you can set.** Don't use a battery or a fixed adapter: more current can flow for a moment before the load shuts itself off, and only the source's limit holds it down.
- Two leads.
- **A look at the panel afterwards.** Each turn-on sets the load's own shutoff settings low, and Beamfind sets them back once the input reads off. Step 2 writes down what they were, and at the end you check them. <!-- untested: owon-put-back -->

## Wiring

**Parts 1 and 2: nothing connected to the load.** Step 6 says when to connect the source. Leave the sense terminals empty throughout.

**Any time this sheet says to turn the source off or on:** do it at the source, or let Claude do it if Beamfind drives that supply. Claude then uses the supply's own tools, and you approve its turn-on in its own prompt.

## How to stop

**Say "stop" at any time.** Claude turns the load's input off first and asks questions afterwards.

1. `load_input_off()` turns the input off.
2. If the input is still on or reads unknown: `bench_safe()`. **It turns off every supply, generator and load in your bench file, not just this load.**
3. If you still aren't sure, turn the source off, or use the load's power switch. Either one stops the current.

At the panel: if the lock icon shows, press **SHIFT**, then **On/Off**, to unlock it. Then press **On/Off** once, but only if the screen shows **ON**. That key toggles. With no lock icon, skip SHIFT.

**If something looks wrong,** do the above in that order, end the sheet there, and send what you have. A sheet that stopped early is a useful result.

**If the load shuts itself off** when a step didn't mean it to, turn the source off and call `load_input_off()`. Then switch the load off and on at its power switch. Don't try to turn its input on before that, and don't make it shut off again: doing that crashed one load. **Note it**, and end the sheet there.

## Rules for Claude

- Use only Beamfind's tools on the instruments: no scripts, shell commands or other programs.
- The person answers every approval prompt. At a step marked **Prompt**, first print the exact arguments in the chat and ask the step's question about them. Once they're ready, make the call. Their answer isn't the approval: only the prompt is. If they decline, don't call it again. Ask what they'd like to do.
- Take one step at a time. Make the call, ask the question, wait for the answer, then compare both with **Expect**. Only the words in quotes are for the person: don't give them the expected answer first.
- Never hold up a turn-off for a question or a note.
- Pass a preview's `arguments` on exactly as they came back, notes included.
- Where **Expect** says **Refused**, the refusal is the pass. Don't look for a way round it.
- **If not** says what to do when something doesn't match. **Stop** means [How to stop](#how-to-stop), then end the sheet. **Note it** means write it down and go on.
- **A slow answer is never a failure.** Before a step that needs the input on, call `load_status()`. If the input went off because its timer ran out, with every trip flag false, write that down, call `load_input_off()`, and do the step that turned it on again, prompt included. If the person answers after a timer has run out, go by what they saw before it did. If your reservation has run out, reserve again and go on.
- **Judge a current like this.** **Stop** only if the load reads above the `max_amps` you approved, or if the load and the source differ by more than their manuals allow. For anything else that isn't what the step expects, **Note it** with both figures. That is what we want to know about a model nobody has tried.
- If you can't time a wait yourself, ask the person to tell you when it's over.
- After each part, list the results in the chat: the step, what Beamfind returned, and what the person saw, in their words. Leave out serial numbers.
- `load` below is the instrument's name in the bench file. If yours is `eload`, call `eload_status` for `load_status`, and use `eload` wherever a call names `load`. Claude Code shows each tool with `mcp__beamfind__` in front of its name.

**For the person:** each time Beamfind reads the load, its screen jumps to the home page and anything you were editing is lost. Don't press **SHORT** at any point. <!-- untested: owon-short-live -->

At currents this low, a reading can be tens of milliamps off on a 30 A model and still be within its specification. Your manual gives the figure.

---

## Part 1: read it, with nothing connected

**1. See the bench.** `bench_status()`
- **Ask first:** "Is anything connected to the load?" Wait for a no.
- **Expect:** `load` is connected, `health` is `ok`, and its model and firmware are shown. No lease or grant belongs to another session. A notice that this model or firmware is untested is normal.
- **Ask:** "What model is on the front panel?"
- **If not:** for a wrong model or a fault, **Stop**. If another session holds the load, wait for it to finish.

**2. Read the load.** `load_status()`
- **Expect:** `input`, `short` and `remote_sense` are `off`, `test_program` is `normal`, and every entry in `trip_flags` is false. `limits` allows at least 6 V, 0.2 A and 1.2 W. A notice that the load's own shutoff settings are above your bench limits is normal.
- **Write down** `mode`, all four `setpoints`, and the three `levels`, which are the load's shutoff settings.
- **Ask:** "What mode does the screen show, and does it show ON or OFF? Did a lock icon flash up just now?"
- **If not:**
  - The input is on: **Stop**, and find out who turned it on.
  - SHORT, remote sense or a test program is on: ask the person to turn it off at the panel, then repeat this step.
  - A trip flag is true: switch the load off and on, then repeat this step.
  - The limits are too low: end the sheet here. The person can raise them for this job with `load_limits_raise`, which has its own prompt.

**3. Reserve it.** `bench_reserve(instruments=["load"], minutes=120, purpose="Bench sheet", label="load sheet")`
- **Expect:** a lease on `load`.
- **Ask:** nothing.
- **If not:** find out who holds it, and wait.

## Part 2: settings, with the input off

**4. Constant current.** `load_configure(mode="cc", setpoint=0.1)`
- **Expect:** `mode` is `cc`, `setpoint` is 0.1, `input` is `off`. The lock icon stays on while Claude holds the load.
- **Ask:** "What mode and setting does the screen show? Does it show ON or OFF? Is the lock icon there?"
- **If not:** if the input is on, **Stop**. Otherwise **Note it** and end the sheet here.

**5. Another mode, and back.** `load_configure(mode="cr", setpoint=100)`, then the call in step 4 again.
- **Expect:** `cr` at 100 Ω, then `cc` at 0.1 A.
- **Ask, after each call:** "What does the screen show now?"
- **If not:** **Note it**.

## Part 3: the first turn-on

**6. Connect the source.**
- **Ask:** "With the source off, set it to 5 V and its current limit to 0.2 A. Connect its plus to the load's plus, and minus to minus. Is the load the only thing on it? Then turn the source on. What does it show?"
- **Then:** `load_status()`. **Expect:** `input` is `off`, `volts` is about 5 V and `amps` about 0.
- **If not:** if the voltage is negative or missing, turn the source off and check the leads. If the source shows current flowing with the input off, turn it off and **Stop**.

**7. Preview.** `load_preview_input_on(mode="cc", setpoint=0.1, max_amps=0.15, timer_s=300)`
- **Expect:** `blocked` is empty. `arguments` has just what was asked for: `max_amps` is 0.15, and there's no `max_volts`.
- **Ask:** nothing.
- **If not:** follow what `blocked` says once, then preview again. If it's still blocked, **Note it** and end the sheet here.

**8. Turn the input on. Prompt.** `load_input_on` with step 7's `arguments`. About a second after it returns, `load_status()`.
- **Before the call, ask:** "Read every line of `notes` in the prompt before you approve. It should be 0.1 A, with shutoff at 0.15 A, and a timer of 300 seconds. It also says how far Claude may change the setting later without asking, and what the load's own shutoffs go back to. Is anything unclear in it?"
- **Expect:** INPUT is `on` in both results. The status shows about 0.1 A and 5 V, with every trip flag false.
- **Ask:** "Does the screen show ON? What current does the load show, and what does the source show?"
- **If not:** if the input reads unknown, **Stop**. Judge the current by the rule above. If the load shut itself off, see [How to stop](#how-to-stop).

**9. Turn it off.** `load_input_off()`
- **Expect:** INPUT reads `off`.
- **Ask:** "Does the screen show OFF? Has the source's current gone to about 0?"
- **If not:** **Stop**.

**That's the short version.** To finish here, turn the source off and go to [Put it back](#put-it-back).

## Part 4: live changes, the timer, the panel, a grant and `bench_safe`

**10. Turn it on, then change it. Prompt.** `load_preview_input_on(mode="cc", setpoint=0.1, change_to=0.15, max_amps=0.2, timer_s=180)`, then `load_input_on` with its `arguments`.
- **Before the call, ask:** "This one lets Claude go up to 0.15 A without asking. It has a shutoff at 0.2 A and a timer of 180 seconds. When you approve it, note the time and watch the load's screen. I'll make a few calls in a row, then ask what you saw."
- **Expect:** INPUT `on`, about 0.1 A.
- **Then:** `load_configure(setpoint=0.15)`. **Expect:** no approval prompt, and `input` `on`. `load_status()` a second later shows about 0.15 A.
- **Ask:** nothing yet. Go straight to step 11.
- **If not:** if the input is unknown, **Stop**. Judge the current by the rule above. If the load shut itself off, see [How to stop](#how-to-stop).

**11. Try to go past the approval.** `load_status()` first: go on only if `input` is `on`. With the input off these changes are allowed, and that would prove nothing. Then, straight away, `load_configure(setpoint=0.25)` and `load_configure(mode="cv")`
- **Expect:** both **Refused**. The first says that the approval goes up to 0.15 A. If your bench limit is under 0.25 A, it names that instead. The second says that the mode can't change while the input is on.
- **Ask, after both calls:** "What currents did the load show, in order? Did Claude Code ask you to approve a change after the first prompt?" An ordinary permission question for `load_configure` is all right.
- **If not:** if a change went through, call `load_status()`. With `input` `off` and the 180 seconds past, the timer ran out first: that isn't a fault, so see the rules above. With `input` `on`, **Stop**.

**12. Let the timer run out.** Wait until 195 seconds after the approval, then `load_status()`
- **Expect:** `input` is `off`. `timer` and `cover` are null, and every trip flag is false. Beamfind runs this timer, not the load.
- **Ask:** "Did the load go off by itself? About how long after you approved?"
- **If not:** **Stop**.

**13. Take the panel back.** Turn the source off first. Then `load_configure(mode="cc", setpoint=0.05)`.
- **Ask:** "Is the lock icon showing? If it is, press **SHIFT**, then **On/Off**, once each. Is the icon gone? Does the screen still show OFF?"
- **Then:** `load_status()`. **Expect:** `input` is `unknown`, with a reason that the panel has control.
- **Then:** `load_configure(setpoint=0.06)`. **Expect:** **Refused**, naming `bench_reclaim`.
- **Then:** `load_input_off()`. **Expect:** it still works, and INPUT reads `off`.
- **If not:** if the screen shows ON, call `load_input_off()` at once. If the refused change went through, or `load_status` said `off` while you had the panel, **Stop**. Otherwise **Note it**.

**14. Give control back. Prompt.** `bench_reclaim(instruments=["load"])`, then `bench_reserve(instruments=["load"], minutes=120, purpose="Bench sheet", label="load sheet")`
- **Before the call, ask:** "This prompt lets Beamfind control the load again. Are you finished at the panel?"
- **Expect:** `reclaimed` lists `load`, and `load_status()` reads the input `off`.
- **If not:** **Note it** and go to [Put it back](#put-it-back).

**15. Approve a grant. Prompt.** Ask first, before any call: "The next steps use a grant, and `bench_safe` is how a grant is ended early. `bench_safe` turns off every supply, generator and load in your bench file. Is that all right now?" **On a no, skip to step 18.** On a yes:
- Turn the source on again: 5 V, 0.2 A limit.
- `load_preview_input_on(mode="cr", setpoint=100, grant={"INPUT": {"volts": 6, "amps": 0.2}})` gives `grant_notes`.
- `bench_arm(envelope={"load": {"INPUT": {"volts": 6, "amps": 0.2}}}, minutes=5, label="load sheet", notes=<grant_notes>)`
- **Before that call, ask:** "This one approval lets Claude turn the load on again and again for 5 minutes, in any mode, with shutoff settings up to 6 V and 0.2 A. Does the prompt say that?"
- **Expect:** a `grant_id`, with about 300 seconds left.
- **If not:** **Note it** and skip to step 18.

**16. Use the grant in two more modes, then `bench_safe`.** If the grant runs out partway, that isn't a fault: write down which mode you didn't reach, and go to `bench_safe()` below.
- **Constant resistance.** `load_preview_input_on(mode="cr", setpoint=100, max_amps=0.15, timer_s=120)`, then `bench_armed_call(tool="load_input_on", arguments=<the preview's arguments>)`. **Expect:** INPUT `on` with no approval prompt. `load_status()` a second later shows about 0.05 A. **Ask:** "What does the screen show?" Then `load_input_off()`.
- **Constant power.** The same calls, with `mode="cp"` and `setpoint=0.25`. **Expect:** `on`, about 0.05 A and 0.25 W. **Ask:** "What does the screen show?" Don't turn it off this time.
- `bench_safe()`. **Expect:** `all_off` is true. If the timer had already turned the load off, write that down: it's still a pass.
- **Ask:** "Does the load show OFF? Did anything else on your bench go off?"
- **If not:** if the load is still on, **Stop**. Judge the currents by the rule above. If the load shut itself off, see [How to stop](#how-to-stop). If `all_off` is false because of another instrument, **Note it**, and check that instrument before going on.

**17. Check that the grant ended.** Make the last `bench_armed_call` again.
- **Expect:** **Refused**: this session has no grant in force.
- **Ask:** "Does the load still show OFF?"
- **If not:** **Stop**.

## Part 5: faults

**18. Pull the cable, with the input off.** Turn the source off first.
- **Ask:** "Pull the USB plug of the load's cable out of the computer, and remember which port it was in."
- **Then:** `load_status()`. **Expect:** an error saying the load can't be reached. Next, `bench_status()`: INPUT is `unknown`, never `off`.
- **Ask:** "Plug it back into the same port." Beamfind finds a load by its port, unless its cable has a serial number.
- **Then:** wait 5 seconds, and `load_status()`. **Expect:** it connects again, with the input `off`.
- **If not:** if Beamfind said `off` while the cable was out, **Stop**. If it doesn't connect, try once more, then **Stop**.

**19. Optional: let the load shut itself off, once. Prompt.** Ask first: "In this step the load shuts itself off on purpose, at about 0.1 A. It may beep, and it needs its power switch afterwards. Skip it if you'd rather not. Shall we do it?" On a no, write "not run" and go to step 20.
- Turn the source on again: check that it shows 5 V and that its limit is 0.2 A.
- `load_preview_input_on(mode="cr", setpoint=100, change_to=25, max_amps=0.1, timer_s=180)`
- **Before the turn-on, ask:** "The prompt should show 100 Ω, down to 25 Ω without asking, with shutoff at 0.1 A. Once it's on, I'll ask the load for about 0.2 A. Watch the screen, and note any message word for word. Are you ready?"
- `load_input_on` with the preview's `arguments`, then `load_status()` a second later.
- **Expect:** INPUT `on`, about 0.05 A, every trip flag false.
- **If it has already shut itself off,** with a trip flag true, that counts as this step's shutoff. **Don't send the next call.** Go on to "Turn the source off".
- **Then:** `load_configure(setpoint=25)`. **Expect:** the result says that the load shut itself off for high current, and that the approval has ended.
- **Turn the source off.** Then `load_input_off()`, which also clears the timer. Then `load_status()`. **Expect:** `input` is `off`, and `ocp` in `trip_flags` is true.
- **Ask:** "What did the load's screen say, word for word? Did it beep?"
- **If not:** if the load was still drawing about 0.2 A after the change, **Stop**. If `ocp` isn't true, **Note it**, with all three trip flags.
- **Do this only once, and don't turn the input on again before step 20.** A second shutoff before the power switch crashed one load.

**20. Switch it off and on.** Turn the source off. `bench_release(instruments=["load"])`
- **Ask:** "Switch the load off at its power switch."
- **Then:** `load_status()`. **Expect:** an error saying the load isn't answering, or can't be reached. It can take a few seconds.
- **Ask:** "Switch it on, and tell me when it has started. Does it show ON or OFF? Is there any fault message?"
- **Then:** `load_status()`. **Expect:** `input` is `off` and every trip flag is false.
- **If not:** if the input is on, **Stop**. If a trip flag is still true, switch the load off and on once more with the source off, and **Note it**.

## Put it back

1. Turn the source off. `load_input_off()`: INPUT reads `off`. Take the leads off the load.
2. For each setpoint that changed (`cc` and `cr`, and `cp` if you did step 16), `load_configure` with that `mode` and its `setpoint` from step 2. Then `load_configure` with the `mode` from step 2.
3. **`load_status()`, and compare `levels` with step 2.** **Expect:** the same three, or your bench limit where that's a lower number. If they're still low from the last turn-on, write that down, and ask the person to set them again at the panel: otherwise the load would shut itself off in ordinary use. This goes for the short version too. <!-- untested: owon-put-back -->
4. If Beamfind refuses a setting because it's over a bench limit, ask the person to set that one at the panel too.
5. If the person turned off remote sense or a test program in step 2, tell them, so they can set it again if they want it.
6. `load_status()`: the input is off, and the mode and setpoints match step 2. Then `bench_release(instruments=["load"])`.
7. Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
