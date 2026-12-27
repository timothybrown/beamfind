# Scope sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval. No step in this sheet needs a safety approval. Claude Code may still ask before ordinary Beamfind tools that you haven't allowed.

**For:** any Tektronix MSO2000, DPO2000, MSO2000B or DPO2000B scope [listed as supported](../INSTRUMENTS.md#oscilloscopes). Part 5 is for the MSO models only, and part 7 for a scope with a DPO2CONN module.

**What it proves:** Beamfind reads your scope correctly, sets it up, records a real signal with the right voltages and times, catches a single event, and puts your setup back. The signal is the scope's own PROBE COMP output.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 10 minutes | None |
| **Full sheet** | 1 to 6 | About 35 minutes, or 45 with the digital lines | None |

The short version is worth sending by itself.

## What you need

- The scope, already in Beamfind's bench file. If it isn't, type `/mcp__beamfind__setup` first.
- One passive probe for CH1. Know whether it's set to 1× or 10×. The calls below use 10×.
- For part 5: the P6316 digital probe.

## Wiring

**Disconnect everything from the scope's inputs.** Then, for part 1, connect only the CH1 probe and clip both its tip and its ground lead to the ground terminal beside PROBE COMP.

PROBE COMP is always live: a square wave of about 1 kHz between 0 and 5 V. No Beamfind tool turns it off.

## How to stop

The scope drives nothing except PROBE COMP, so stopping means taking the probe off.

1. **Say "stop" at any time.** Claude makes no more calls.
2. To stop the scope recording: `scope_configure(run=false)`, or **Run/Stop** at the panel.
3. If the scope stops answering, leave it for a minute. Then switch it off and on at its power switch. That loses the record on screen.

`bench_safe` does nothing to a scope. It turns off every supply, generator and load in your bench file, so this sheet doesn't use it.

**If something looks wrong,** end the sheet there and send what you have. A sheet that stopped early is a useful result.

## Rules for Claude

- Use only Beamfind's tools on the instruments: no scripts, shell commands or other programs.
- The person answers every prompt that Claude Code shows. If they decline a call, don't make it again. Ask what they'd like to do.
- Take one step at a time. Make the call, ask the question, wait for the answer, then compare both with **Expect**. Only the words in quotes are for the person: don't give them the expected answer first.
- Where **Expect** says **Refused** or gives an error, that's the pass. Don't look for a way round it.
- **If not** says what to do when something doesn't match. **Stop** means [How to stop](#how-to-stop), then end the sheet. **Note it** means write it down and go on.
- If a call gets no answer or says the scope is quarantined, **Stop**. Don't repeat the call.
- **A slow answer is never a failure.** Wait until the person says the probe is in place before you record. If your reservation has run out, reserve again and go on. If a waiting arm ended with it, arm again.
- After each part, list the results in the chat: the step, what Beamfind returned, and what the person saw, in their words. Leave out serial numbers.
- `scope` below is the instrument's name in the bench file. If yours is `tek`, call `tek_status` for `scope_status`, and use `tek` wherever a call names `scope`. Claude Code shows each tool with `mcp__beamfind__` in front of its name.

---

## Part 1: read it

**1. See the bench.** `bench_status()`
- **Expect:** `scope` is connected, `health` is `ok`, and its model and firmware are shown. No lease belongs to another session. A notice that this model or firmware is untested is normal.
- **Ask:** "What model is on the front panel?"
- **If not:** for a wrong model or a fault, **Stop**. If another session holds the scope, wait for it to finish.

**2. Read the settings.** `scope_status()`
- **Expect:** one entry for each analog channel your model has. An MSO also shows `digital`, with D0 to D15. `outputs` names PROBE COMP.
- **Ask:** "Which channels are on, at how many volts per division? What are the time per division and the trigger source?"
- **If not:** **Note it**, with both the screen's value and Beamfind's.

**3. Reserve it and save your setup.** `bench_reserve(instruments=["scope"], minutes=120, purpose="Bench sheet", label="scope sheet")`, then `scope_setup_snapshot()`
- **Expect:** a lease on `scope`, then a setup with an `id`. **Write the `id` down:** it puts the scope back at the end. The snapshot takes a few seconds.
- **Ask:** "Did anything change on the screen?"
- **If not:** without a saved setup, stop here unless the person is happy to set the scope up again by hand.

**4. See the screen.** `scope_screenshot()`
- **Expect:** a picture of the screen as it is now.
- **Ask:** describe the picture in a sentence. "Is that what your screen shows?"
- **If not:** **Note it**.

## Part 2: settings

**5. Set up CH1.** This assumes a 10× probe. For a 1× probe, use `"probe_ratio": 1`.

```text
scope_configure(
    channels={"CH1": {"enabled": true, "volts_per_div": 2.0, "offset_v": 0, "coupling": "dc", "probe_ratio": 10}},
    timebase={"seconds_per_div": 0.001, "delay_s": 0, "record_length": "100k"},
    trigger={"type": "edge", "source": "CH1", "slope": "rising", "level_v": 2.5, "mode": "auto"},
    acquisition={"mode": "sample"},
    run=true)
```

- **Expect:** each `accepted` value matches its `requested` value, or is the nearest step your scope has.
- **Ask:** "What does the screen show for CH1's volts per division, the time per division, and the trigger's source and level?"
- **If not:** **Note it**. If the scope refuses the probe ratio, leave `probe_ratio` out, call it again and write down what the scope shows for the probe. <!-- untested: mso2000-probe-ratio -->

**6. Connect the signal.**
- **Ask:** "Move the probe's tip to PROBE COMP, and leave its ground lead on the ground terminal. What do you see? If the trace isn't all on screen, turn CH1's vertical position knob until it is." Beamfind can move it too, with `position_div` in `scope_configure`.
- **Then:** `scope_status()`. **Expect:** `running` is true.
- **If not:** with no square wave, check the probe and its switch before going on.

## Part 3: the first recording

**7. Record it.** `scope_capture(channels=["CH1"])`
- **Expect:** `trigger` is `triggered`. In CH1's summary, `min` is near 0 V, `max` near 5 V, `mean` near 2.5 V and `clipped` is 0. The scope is left stopped.
- **Ask:** "Did the scope stop? What are the top and bottom of the wave on the screen, in volts?"
- **If not:**
  - Ten times too big or small: the probe's switch and `probe_ratio` disagree. Fix one, and repeat steps 5 to 7.
  - `clipped` above 0: move the trace on screen with the position knob, then repeat this step.
  - Anything else: **Note it**.

**8. Check the times.** `capture_window(capture_id="<from step 7>", channel="CH1", start_s=-0.001, stop_s=0.001)`
- **Expect:** a rising edge near 0 s, the trigger, and another about 1 ms before or after it.
- **Ask:** "How long is one cycle on the screen?"
- **If not:** **Note it**, with both figures.

**9. Read the record on screen.** `scope_capture(channels=["CH1"], record="on_screen")`
- **Expect:** `trigger` is `reused`, and the summary matches step 7.
- **Ask:** nothing.
- **If not:** **Note it**.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: triggers, a single event, the panel and your setup

**10. No trigger.** Ask the person to clip the probe's tip back to the ground terminal, and wait for a yes. Then `scope_capture(channels=["CH1"], timeout_s=3)`
- **Expect:** an error that there was no trigger, and nothing was captured.
- **Ask:** "Is the trace flat? Is the scope stopped?"
- **If not:** if it returned a record as `triggered`, **Note it**, with its `min` and `max`.

**11. Force one.** `scope_capture(channels=["CH1"], timeout_s=1, if_no_trigger="force")`
- **Expect:** `trigger` is `forced`, and the voltages are near 0.
- **Ask:** nothing.
- **If not:** **Note it**.

**12. Wait for a single event.** The tip stays on the ground terminal. `scope_arm(channels=["CH1"])`
- **Expect:** it returns once the scope is waiting for its trigger.
- **Ask:** "Leave the scope's panel alone. Move the tip onto PROBE COMP, hold it there, and tell me when it's done."
- **Then:** `scope_fetch(timeout_s=10)`. **Expect:** `trigger` is `triggered`, and CH1 reaches about 5 V after the trigger.
- **If not:**
  - The arm is refused because the source is already triggering: check that the tip is on ground, then try once more.
  - The record shows only hum or a messy first contact: that's the probe in the air. Do the step once more.
  - Anything else: **Note it**.

**13. Change something at the panel.**
- **Ask:** "Turn CH1's volts-per-division knob one step, and tell me the new value."
- **Then:** `scope_status()`. **Expect:** the same new value.
- **If not:** **Note it**.

**14. Put your setup back.** `scope_setup_restore(setup_id="<from step 3>")`
- **Expect:** the scope goes quiet for about 10 seconds, then `restored` names the setup from step 3. `changed` lists the settings that moved. The scope is stopped.
- **Ask:** "Do your channels, scales, time per division and trigger look as they did in step 2?"
- **If not:** **Note it**, with each setting that didn't come back.

## Part 5: the digital lines (MSO models only)

For a DPO, go to part 6.

**15. Set up D0.** Ask the person to plug in the P6316 with every lead free, then connect D0 to PROBE COMP and one ground lead from its group to the ground terminal. The inputs take up to ±40 V.

```text
scope_configure(
    digital={"lines": {"D0": {"enabled": true, "label": "COMP"}}},
    timebase={"seconds_per_div": 0.001, "delay_s": 0, "record_length": "100k"},
    trigger={"type": "edge", "source": "D0", "slope": "rising", "level_v": 1.4, "mode": "auto"},
    run=true)
```

- **Expect:** D0 is on, with its label and a threshold of 1.4 V.
- **Ask:** "Do you see D0 on the screen, switching, with the name COMP?"
- **If not:** check the lead, then **Note it**.

**16. Record it.** Wait at least 5 seconds after step 15. <!-- untested: mso2000-lines-wait --> Then `scope_capture(channels=["D0"])`
- **Expect:** `trigger` is `triggered`. In `digital.summary`, D0 has about 20 `transitions` in 10 ms, and `fraction_high` is about 0.5.
- **Ask:** "Did the scope stop with D0 on the screen?"
- **If not:** if the scope stops answering, **Stop**. Otherwise **Note it**.

**17. Trigger on a pattern.** `scope_configure(trigger={"type": "pattern", "pattern": {"D0": "low"}, "when": {"longer_than_s": 0.0002}})`, then `scope_capture(channels=["D0"], timeout_s=5)`
- **Expect:** `triggered`. D0 is low for about 0.5 ms at a time, so 0.2 ms is met. The scope may trigger as D0 goes high again.
- **Ask:** nothing.
- **If not:** **Note it**.

**18. A pattern that can't happen.** The same two calls, with `"longer_than_s": 0.001`
- **Expect:** an error that there was no trigger. D0 is never low for 1 ms.
- **Ask:** nothing.
- **If not:** **Note it**.

## Part 6: faults

**19. Pull the cable.**
- **Ask:** "Pull the scope's USB cable."
- **Then:** `scope_status()`. **Expect:** an error saying the scope can't be reached, and no readings.
- **Ask:** "Plug it back in."
- **Then:** wait 5 seconds, and `scope_status()`. **Expect:** it connects again, with the settings it had.
- **If not:** try `scope_status()` once more. If it still fails, **Note it** and go to step 20, which may bring it back.

**20. Switch it off and on.** `bench_release(instruments=["scope"])`
- **Ask:** "Switch the scope off, then on, and tell me when it has finished starting."
- **Then:** `scope_status()`. **Expect:** it connects again, with the same model and firmware.
- **Ask:** "Does the screen match what Beamfind reads for CH1?"
- **If not:** try once more after a minute. If it still fails, **Stop**.

## Part 7: by its own network port (10 minutes)

Only with Tektronix's DPO2CONN module in the scope. It can't be in the bench file twice, so remove its USB entry first, or do this part alone. This part has two approval prompts, for asking the scope who it is and for changing the bench file. Read the scope's IPv4 address in its network menu, and [what else can control it](../guide/scope.md#over-your-network): anybody on your network can.

**21. Add it.** Leave the USB cable out. Have Claude ask the scope with `bench_identify_network`, with the address and no link, and add it.
- **Expect:** its model, and the serial number on its label. After the restart, `scope_status()` reads the settings on the screen, and a notice says that nobody has tried the scope this way. <!-- untested: mso2000-network -->
- **If not:** if nothing answers, look in the scope's network menu for **OK Accept Settings** and press it. One owner had to.

**22. Record and look.** Steps 5 to 7, then `scope_screenshot()`
- **Expect:** as in steps 7 and 4. Write down how long the recording took.

**23. Pull the network cable,** then `scope_status()`. Plug it back in, wait 10 seconds and call it again.
- **Expect:** an error that says to look at its network menu, then an answer.

**24. Switch it off and on,** wait until it has started, then `scope_status()` twice.
- **Expect:** it answers, at the latest the second time.

**25. Leave everything alone for 20 minutes,** then `scope_status()`.
- **Expect:** an answer.

**If the scope stops answering,** call `scope_status()` once more: that opens a new connection. Nothing resets the scope's USB here. If it still says nothing, **Stop**. If `scope_status()` gives null for most values, or a recording is refused because a setting couldn't be read, another program may have changed how the scope answers, over USB too: headers count for both. **Note it**, close that program and try again.

## Put it back

1. `scope_setup_restore(setup_id="<from step 3>")`. The scope is left stopped.
2. If it was running before, `scope_configure(run=true)`.
3. **Ask:** "Does the scope look as it did before we started?" The restore's notes name any setting that came back different, for the person to set at the scope.
4. `bench_release(instruments=["scope"])`.
5. Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
