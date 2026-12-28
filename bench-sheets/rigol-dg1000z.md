# Rigol DG1000Z sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Rigol DG1022Z, DG1032Z or DG1062Z. No step sets more than 1 Vpp or 0.5 V DC with both outputs on, or more than 4 V on CH1 alone.

**You may be the first to try this.** Beamfind's commands for these generators come from Rigol's guide, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the two Output keys the whole time.** In doubt, use the power switch.

**What it shows:** both outputs go on only after you approve, and really go off, together and one by one, by tool, by timer and with `bench_safe`. The full sheet also tries whether two phases fit together, and tracking, and looks with the scope at what we don't know yet: the moment an output comes on, a level that changes while it's on, the sockets on the back, an output that's inverted or gated, how high AM goes, a sweep across 10 MHz, where a burst waits, and FM. USB if you like.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 15 minutes | 1 |
| **Full sheet** | 1 to 6 | About 95 minutes | 13 |
| **Over USB** | 7 | About 15 minutes more | 3 |

The short version is worth sending by itself. Going back from USB to the network port takes three more prompts.

## What you need

- The generator, already in Beamfind's bench file, by its network port. If it isn't there, type `/mcp__beamfind__setup` first.
- **Bench limits of −1 V to +1 V or wider for CH2, and for CH1 −4 V to +5 V or wider, with the load `high_z`.** The short version needs only −1 V to +1 V for both. Step 1 checks.
- **A scope** that can wait for a single event, with two inputs at 1 MΩ that take ±15 V, since this generator gives up to ±10 V. Two BNC cables. Set its probe factor to 1X. No 50 Ω terminator anywhere.
- **If you have one, for step 18:** a signal that you can set to 0 V and to 3.3 to 5 V, such as a small supply, and a BNC cable for it.

## Wiring

**Nothing on either output until part 3 says so,** then only the scope: CH1 to its input 1, CH2 to its input 2. No amplifier. Nothing on the three sockets on the back, but in steps 15, 18 and maybe 20: they can be live with both outputs off. <!-- untested: dg1000z-rear-sockets -->

**The scope has both inputs at DC coupling and its trigger on auto.** Where a step asks for a single event, it's set again before each change or `gen_trigger` that it should catch, and goes back to auto before anybody looks at a level or at an output that's off. Else the screen may show an old picture.

## How to stop

**Say "stop" at any time.** Claude calls `gen_output_off()` first and asks questions afterwards.

**At the panel:** if the keys do nothing, press **Help** once, briefly. Then, if a channel's Output key is lit, press it once. It toggles: a key that's dark turns its channel on. Not sure? Use the power switch.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [generator sheet](generator.md#rules-for-claude) hold here too, with `gen` for `afg` and two channels. Also:

- **After every turn-on and turn-off, ask for both Output keys and the scope before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.
- **Two channels:** unless the step expects it, one that's on or reads `unknown` is a **Stop**.
- **At the panel, one thing at a time:** call nothing while the person is setting something there. Each call of yours can take the keys away again, until they press **Help**. If step 2 took that, say it again with each key that you ask for.
- **If a timer ran out before a step was done,** don't go back the way that the generator sheet says. Call `gen_output_off()`, then do that step again from its first call, prompt included, or step 8 if it was step 9.
- **If a call that sets a sweep, a burst or FM gets no answer,** that's worth sending. If it says that `gen` may not know a question, go on as step 21 says. Else write down which question got no answer, what was sent before it, and which of the **Sweep**, **Burst** and **Mod** keys are lit. The half second that Beamfind waits after such a switch may be too short, but we don't know that. Call `gen_output_off()`, and the person switches off at the panel what's lit. Then leave out the rest of steps 20 to 22. <!-- untested: dg1000z-new-mode -->
- **If Beamfind can't make sense of an answer,** its note quotes the command and the answer. Write both down, without the serial number.

---

## Part 1: read it, with both outputs off

**1. Read everything.** `bench_status()`, then `bench_reserve(instruments=["gen"], minutes=120, purpose="Bench sheet", label="Rigol DG1000Z sheet")`, then `gen_status()`.
- **Expect:** the model and firmware, and CH1 and CH2 both `off`. `limits` covers what this sheet needs, at High Z for both. No note quotes an answer that Beamfind couldn't make sense of, and no notice says that the channels depend on each other.
- **Ask:** "Are both Output keys dark? What waveform, frequency, amplitude, offset and load does the screen show for each channel?" **Write down** both channels' `settings`.
- **Then, with both off,** the person saves the generator's state at the panel, to a file with a new name of up to nine letters: **Store**, **File Type** to **State File**, **Browser** to **File**, **Save** (UG pp. 2-74 to 2-79). It brings the settings back at the end. If that doesn't work, they write down what the **Sweep**, **Burst** and **Mod** menus show, and you go on without it.
- **After that,** they set both channels to a sine, a square, a ramp, a pulse or DC, with **Harm** off in the sine's menu, and **Output** to **Normal** under **Utility**, **Channel Set**, **Output Set**. Then `gen_status()` again.
- **If not:**
  - A channel is on: **Stop**.
  - The channels depend on each other, or something such as a sweep or the range hold is on: once the state is saved, ask the person to switch it off at the panel. Then read again.
  - A channel reads `unknown` because its output mode is Gated: before the state is saved, the person writes that down, with its polarity there, and sets the mode to **Normal**, in the same menu as **Output**. Both go back at the very end.
  - An answer that Beamfind couldn't make sense of: write it down, and end the sheet here. That's worth sending.

**2. The Output keys, while Beamfind uses it.** Nothing is connected.
- **First,** a low level on both: `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, then the same for CH2. Wait a second.
- **Ask:** "Press CH1's Output key once, briefly. Is it lit now?" If nothing happened: "Press **Help** once, briefly, then the Output key again. Is it lit now?" **Write down** whether it took Help.
- **Then:** `gen_status()`. **Expect:** CH1 `on`, CH2 `off`.
- **Ask:** "Press it once more, with Help first if it needs that. Is it dark?" Then `gen_status()`. **Expect:** both `off`. Then the same with CH2.
- **If not:** if a key does nothing even after Help, **Note it**, and use the power switch as your stop for the rest of the sheet.

## Part 2: set it, with both outputs off

**3. Two signals.** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, then `gen_configure(channel="CH2", shape="square", frequency=2000, high=0.5, low=0)`.
- **Expect:** each `after` has the values of the call, `output` is `off`, and `unexpected` is empty.
- **Ask, after each:** "What does the screen show for that channel?" The load should say HighZ.

**4. A pulse, then DC.** `gen_configure(channel="CH2", shape="pulse", frequency=10000, pulse_width=0.00002, pulse_leading=0.00000002, pulse_trailing=0.00000002, high=0.5, low=0)`, then `gen_configure(channel="CH2", shape="dc", offset=0.5)`.
- **Expect and ask:** as in step 3.

**5. Fine steps, and more than it can do.** `gen_configure(channel="CH1", amplitude=2.3456, offset=1.2345)`, then `gen_configure(channel="CH1", amplitude=16, offset=3)`, then `gen_configure(channel="CH1", amplitude=1, offset=0)`.
- **Expect:** the first one passes. **Write down** the amplitude and the offset in its `after`, with all their digits: we don't know whether the generator rounds them. <!-- untested: dg1000z-level-steps --> The second one is **Refused**, since the peaks would reach 11 V. The third one passes.
- **Ask:** "Does the screen show 1 Vpp and 0 V for CH1 now?"
- **If not:** if the first one ends in "did not read back as requested", that isn't a **Stop**. Write down what it read, and go on.

## Part 3: both on, both off

**Now connect the scope,** with both keys dark: CH1 to input 1, CH2 to input 2, each at 0.2 V a division, with 200 µs a division and the trigger on input 1.

**6. Both on. Prompt.** `gen_preview_output_on(channels=["CH1", "CH2"], timer_s=300)`, then `gen_output_on` with its `arguments`.
- **Before the call, ask:** "The prompt should name CH1 with a 1 kHz sine of 1 Vpp, inside −0.55 V to +0.55 V, and CH2 with 0.5 V DC, inside +0.45 V to +0.55 V, each with a timer of 300 seconds. Is anything unclear in it?"
- **Expect:** both `on`.
- **Ask:** "Are both keys lit? What does the scope show on each input?" It should be 1 V peak to peak, and 0.5 V DC.
- **If not:** twice or half the voltage means that the load doesn't match the wiring, on the generator or on the scope: **Stop**. So is one channel that stayed off: write down what the result says about it.

**7. Both off, without naming them.** `gen_output_off()`
- **Expect:** both `off`.
- **Ask:** "Are both keys dark? Is the scope at 0 V on both inputs, the DC one too?"
- **If not:** **Stop**, starting at the keys.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: one by one, the timer and `bench_safe`

**8. Both on again, and two live changes. Prompt.** `gen_output_off()`, in case anything is still on, and `gen_configure(channel="CH1", frequency=1000, amplitude=1, offset=0)`, then as step 6. Then `gen_configure(channel="CH1", frequency=2000)` and `gen_configure(channel="CH1", amplitude=0.8)`.
- **Expect:** the first one goes without an approval prompt, and CH1 stays on. The second one is **Refused**: a level changes only while the channel is off. <!-- untested: dg1000z-levels-off-only -->
- **Ask:** "What does the scope show on input 1?" It should be a sine of 2 kHz, still 1 V peak to peak.

**9. CH1 off, and CH2 stays.** It goes on from step 8, so leave it out if you left that one out. `gen_output_off(channels=["CH1"])`
- **Expect:** CH1 `off`, CH2 `on`.
- **Ask:** "Is CH1's key dark and CH2's lit? Is input 2 still at 0.5 V?"

**10. `bench_safe`.** Ask first: "This turns off every supply, generator and load in your bench file. Is that all right now?" On a yes, `bench_safe()`. On a no, `gen_output_off()` instead.
- **Expect:** both channels `off`.
- **Ask:** "Are both keys dark?"

**11. The timer. Prompt.** `gen_output_off()` and `gen_configure(channel="CH1", frequency=1000)`, then as step 6, with `timer_s=60`. Then don't touch anything.
- **Expect:** both go off by themselves after about a minute. `gen_status()` then says `off` for both.
- **Ask:** "When did each key go dark? Is the scope at 0 V on both?"
- **If not:** `gen_output_off()`, and **Stop** if a key is still lit.

**12. Two phases that belong together. Prompt.** By Rigol's guide, two sines may not stand as their phases say until somebody presses **Align Phase** (UG p. 2-9). <!-- untested: dg1000z-align-phase -->
- **First,** `gen_output_off()`, then `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0, phase=0)`, then `gen_configure(channel="CH2", shape="sine", frequency=1000, amplitude=1, offset=0, phase=3.14159)`. **Expect:** each result has a note on Align Phase.
- **Then:** `gen_preview_output_on(channels=["CH1", "CH2"], timer_s=300)`, and `gen_output_on` with its `arguments`. **Expect:** both `on`.
- **Ask:** "With both inputs on the screen, and the trigger on input 1: is one sine at its highest where the other one is at its lowest? If not, how far apart are they?" Then: "On the generator, press the key for the sine, and **Align Phase** in its menu. How do they stand now?"
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Are both keys dark?"

## Part 5: tracking

**13. Tracking on, and Beamfind holds back.** Both off, and only the scope connected. Ask the person to press **Utility**, **Coupling Set**, and to set **Track** to **On**.
- **Then:** `gen_status()`. **Expect:** a notice that the channels depend on each other, with tracking named.
- **Then:** `gen_configure(channel="CH1", amplitude=0.5)`. **Expect:** **Refused**, with the same reason.
- **Then:** `gen_preview_output_on(channels=["CH1"])`. **Expect:** `arguments` is null, and `blocked` says why.
- **Ask:** "Press CH1's Output key once. Which keys are lit now?" By Rigol's guide it's only CH1's.
- **Then:** `gen_output_off()`. **Expect:** both `off`, though tracking is on. **Ask:** "Are both keys dark?"
- Ask the person to set **Track** back to **Off**. CH2 now has CH1's settings.

## Part 6: a closer look with the scope

**From here on, only CH1 to the scope's input 1. Take the cable off CH2.**

**14. The moment it comes on. Three prompts.** Nobody has told us whether the voltage jumps then. <!-- untested: dg1000z-on-overshoot --> A trigger isn't a failure. It's what we want to know.
- **At the scope,** the person sets input 1 to 1 ms a division, and the trigger to a single event.
- **Three times,** with these values. The scope is set and waiting before the call:

  | | CH1 | Scope, a division | It waits for |
  |---|---|---|---|
  | a | `gen_configure(channel="CH1", shape="dc", offset=0.5)` | 0.2 V | more than 0.6 V, rising |
  | b | `gen_configure(channel="CH1", offset=4)` | 2 V | more than 4.5 V, rising |
  | c | the same | 2 V | less than −0.5 V, falling |

  Each time: `gen_preview_output_on(channels=["CH1"], timer_s=300)`, and `gen_output_on` with its `arguments`. **Expect:** CH1 `on`.
- **Ask:** "Did the scope trigger? If it did, how far did the voltage go, and for how long?" Then: "With the trigger on auto, what does input 1 show?" It should be 0.5 V in a, and 4 V in b and c.
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"

**15. The sockets on the back.** Both off, both keys dark. Nobody has told us whether these sockets give anything then. <!-- untested: dg1000z-rear-sockets -->
- **First,** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`.
- **At the panel,** with CH1 chosen, the person presses **Utility**, **Channel Set**, **Sync Set**. **Write down** how it's set. Then **Switch** to **On**.
- **At the scope,** they move the cable from CH1 to **CH1/Sync/Ext Mod/Trig/FSK** on the back, and set that input to 2 V and 1 ms a division, with the trigger on auto at 1 V.
- **Ask:** "What does the scope show: nothing, a steady voltage, or pulses? From how many volts to how many?" Then: "Press CH1's Output key, look again, and press it once more. What did the scope show in between, and what does it show now?"
- **Then** the same at **10MHz In/Out**, with 50 ns a division, and without the Output key.
- **Then:** `gen_status()`. **Expect:** both `off`, whatever the scope showed.
- Ask the person to put Sync back as it was, and the cable back on CH1.

**16. A level or a frequency that changes while it's on.** Beamfind refuses each of these, so the person does it at the panel. <!-- untested: dg1000z-levels-off-only --> <!-- untested: dg1000z-step-off-only --> Both off.
- **First,** `gen_configure(channel="CH1", shape="dc", offset=0.5)`. Wait a second, since a key pressed too soon may still bring the old signal. Then the person presses CH1's Output key. The scope shows 0.5 V.
- **At the scope,** 2 V and 10 ms a division, and the trigger to a single event.
- **Four levels.** For each one the person sets the trigger first. Then they press **Offset/LoLevel** at the generator until **Offset** is highlighted, type the new value on its number keys, and choose **VDC**. The voltage then changes in one go. Before d they put 0 V near the top of the screen, so that −10 V still fits:

  | | From | To | The scope waits for |
  |---|---|---|---|
  | a | 0.5 V | 1 V | less than 0.3 V, falling |
  | b | 1 V | 3 V | less than 0.5 V, falling |
  | c | 3 V | 0 V | less than −0.5 V, falling |
  | d | 0 V | −4 V | less than −5 V, falling |

- **Ask, after each one:** "Did the scope trigger? If it did, how far did the voltage go, and for how long?" An owner's generator dropped to 0 V for about 40 ms near 2 V, and once went to −10 V on the way to −5 V.
- **Then a frequency.** `gen_output_off()`, then `gen_configure(channel="CH1", shape="sine", frequency=9000000, amplitude=0.5, offset=0)`. After a second the person presses CH1's Output key again, and sets the scope to 0.2 V a division, with 0 V in the middle again, waiting for more than 0.5 V, rising.
- **Ask:** "Set the frequency at the generator to 11 MHz. Did the scope trigger?" Then: "Set the scope's trigger to auto, at 100 ms a division, with peak detect if it has that, and the frequency back to 9 MHz. Did the band on the screen break off for a moment?" Without peak detect, **write down** that you couldn't tell.
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"

**17. Inverted, with an offset.** Both off. Where does the offset go? By Rigol's guide it stays. <!-- untested: dg1000z-inverted-offset -->
- **First,** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=0.5, offset=0.5)`.
- **At the panel,** with CH1 chosen, the person presses **Utility**, **Channel Set**, **Output Set**, and sets **Output** to **Invert**. **Then:** `gen_preview_output_on(channels=["CH1"])`. **Expect:** `arguments` is null, and `blocked` says that the peaks aren't known.
- **Ask:** "Press CH1's Output key. With the scope at 0.5 V and 1 ms a division: is the middle of the sine at +0.5 V or at −0.5 V?"
- **Then:** `gen_output_off()`. **Expect:** both `off`. Ask the person to set **Output** back to **Normal**.

**18. Gated.** Both off. Does Beamfind's turn-off still win when a socket on the back decides? <!-- untested: dg1000z-gated-unknown --> `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`.
- **At the panel,** in the same menu, the person sets CH1's output mode to **Gated** and its polarity to **Pos**. **Nothing is on the back yet.**
- **Then:** `gen_status()`. **Expect:** CH1 `unknown`, and its reason names the Gated mode. CH2 `off`.
- **Ask:** "Press CH1's Output key once. Is it lit? With the scope at 0.5 V and 1 ms a division, what does it show?"
- **Then:** `gen_output_off(channels=["CH1"])`. **Expect:** CH1 `unknown`, and the result says how to end that. This isn't a **Stop** here. By the network port, Beamfind sends the OFF again every ten seconds until the mode is Normal. So the person may have to press **Help** more than once from here on.
- **Ask:** "Is CH1's key dark? What does the scope show?" Then: "Set the polarity to **Neg**. What does the scope show now, and is the key still dark?" **A sine with the key dark is the most useful thing this step can find.**
- **If the person has a signal of 3.3 to 5 V:** they connect it to **CH1/Sync/Ext Mod/Trig/FSK** on the back, at 0 V. **Ask:** "What does the scope show with it at 0 V, and with it on? And with the polarity at **Pos**, at 0 V and on?" The key stays dark throughout. **Before the mode goes back to Normal,** they set it to 0 V, switch it off and take that cable off: the socket is an output then.
- Ask the person to set the mode back to **Normal**. Wait 15 seconds, then `gen_status()`. **Expect:** both `off`. **Ask:** "Are both keys dark, and is the scope at 0 V?"

**19. How high AM goes.** Both off. By Rigol's guide it's as high as set at a depth of 100 %, and the guide doesn't say how high above that (UG p. 2-37). <!-- untested: dg1000z-am-refused -->
- **First,** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`.
- **At the panel,** with CH1 chosen, the person presses **Mod**, chooses **AM** as its type, **Int** as its source and **Sine** as its shape, and sets **DSSC** to **Off** (UG p. 2-38), **AM Depth** to 50 % and **AM Freq** to 100 Hz.
- **Then:** `gen_preview_output_on(channels=["CH1"])`. **Expect:** `arguments` is null, and `blocked` says that modulation is on.
- **Ask:** "Press CH1's Output key. With the scope at 0.5 V and 5 ms a division: from how many volts to how many does the signal go?" Then the same with a depth of 100 %, and of 120 %. What's set is −0.5 V to +0.5 V. More than that isn't a failure: it's what we want to know.
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Is CH1's key dark, and input 1 at 0 V?" Ask the person to switch the modulation off again.

**20. A sweep across 10 MHz. Prompt.** Both off. Rigol's guide says that the amplitude may change in a wide sweep, and nobody knows whether the output jumps at 10 MHz. <!-- untested: dg1000z-sweep-peaks --> <!-- untested: dg1000z-step-off-only -->
- **First,** `gen_configure(channel="CH1", shape="sine", amplitude=1, offset=0, sweep=True, sweep_start=1000000, sweep_stop=20000000, sweep_time=1, sweep_spacing="linear", sweep_mode="manual")`.
- **Expect:** `after` has these values, `output` is `off`, and `unexpected` is empty. **Ask:** "What does the screen show for CH1's sweep?"
- **Then:** `gen_preview_output_on(channels=["CH1"], timer_s=600)`, and `gen_output_on` with its `arguments`. **Before the call, ask:** "The prompt should name CH1 with a sine that sweeps from 1 MHz to 20 MHz in 1 s on request, 1 Vpp, and say that it passes 10 MHz, where the output may jump. Is anything unclear in it?" **Expect:** CH1 `on`.
- **Ask:** "With input 1 at 0.2 V and 200 ms a division, and peak detect if the scope has it: what does it show while nothing is sent, a steady level or a signal? Of how many volts?"
- **At the scope,** the person sets the trigger to a single event at 0.3 V, rising, near the left edge of the screen. If there was a signal already, that can't show where a sweep starts. Then they connect **CH1/Sync/Ext Mod/Trig/FSK** on the back to input 2, at 2 V a division, and the single event is more than 1 V, rising, on input 2: that socket goes high as a sweep starts (UG p. 2-61). If nothing comes there, **write down** that the timing isn't known. **Then:** `gen_trigger(channel="CH1")`. **Ask:** "Did one sweep come? How many volts high is the band at its left end, in the middle and at its right end? Is there a gap or a spike about half a second after its start, where it passes 10 MHz?" It should be 1 V all the way. A scope of 50 MHz shows about 7 % less at 20 MHz by itself, so **write down** its bandwidth too. Without peak detect, **write down** that you couldn't tell.
- **Then a jump,** with nothing on the back again: input 1 at 2 V a division with 0 V near the bottom of the screen, the trigger to a single event on input 1 at 0.8 V, rising, and `gen_trigger(channel="CH1")` once more. **Ask:** "Did the scope trigger? If it did, how far did the voltage go, and for how long?" The same with 0 V near the top, and less than −0.8 V, falling.
- **Then:** `gen_configure(channel="CH1", sweep_time=2)`. **Expect:** no approval prompt. Then `gen_configure(channel="CH1", sweep=False)`. **Expect:** **Refused**: a sweep goes off only while the channel is off.
- **At the panel,** with the scope waiting for more than 0.8 V: "Press the generator's **Sweep** key five times, with a second in between, and once more if it isn't lit then. Did the scope trigger?" <!-- untested: dg1000z-sweep-off-only -->
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"
- **Then downwards, with both off:** `gen_configure(channel="CH1", sweep_start=20000000, sweep_stop=1000000)`. **Expect:** `sweep_direction` is "down". **Ask:** "With CH1 chosen, press **Square** at the generator. Is the **Sweep** key still lit?"
- **Last:** `gen_configure(channel="CH1", shape="sine", sweep=False)`. **Expect:** `sweep` is false.

**21. Where a burst waits. Four prompts.** Both off. By Rigol's guide the output stands still between two bursts at the level that's set for it, and nobody has looked. <!-- untested: dg1000z-burst-idle --> For a clock it matters.
- **Four times,** with these values. Each time `gen_output_off()` first, and the scope at 1 V and 1 ms a division, with 0 V and the trigger in the middle of the screen:

  | | CH1 | It should wait at | A single event at |
  |---|---|---|---|
  | a | `gen_configure(channel="CH1", shape="pulse", frequency=1000, pulse_width=0.0002, pulse_leading=0.00000002, pulse_trailing=0.00000002, high=3.3, low=0, polarity="normal", burst=True, burst_cycles=3)` | 0 V | more than 1.6 V, rising |
  | b | `gen_configure(channel="CH1", burst_idle="high")` | 3.3 V | less than 1.6 V, falling |
  | c | `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0.5, burst=True, burst_cycles=3)` | 0.5 V | more than 0.8 V, rising |
  | d | `gen_configure(channel="CH1", shape="square", frequency=1000, amplitude=1, offset=0, polarity="inverted", burst=True, burst_cycles=3, burst_idle="low")` | −0.5 V or +0.5 V | 0 V, rising |

- **Expect:** `burst_idle` in `after` is "low", "high", "center" and "low", and a note says at how many volts CH1 stands still. In d the note says only that it's one level, since nobody knows whether it turns over with the output.
- **If not:** in a, the call may fail and say that `gen` may not know a question. **That's worth sending.** Write down the firmware. The person turns the burst off with the generator's **Burst** key. Then `gen_output_off()`, and go on with step 22. <!-- untested: dg1000z-idle-question -->
- **Then, each time:** `gen_preview_output_on(channels=["CH1"], timer_s=300)`, and `gen_output_on` with its `arguments`. **Before the call, ask:** "The prompt should name CH1 with three cycles on request, and the same sentence on where it stands still. Is anything unclear in it?" **Expect:** CH1 `on`.
- **Ask:** "How many volts does the scope show while nothing is sent?" **Write it down.** Then the person sets the single event. **Then:** `gen_trigger(channel="CH1")`. **Ask:** "Did three cycles come? How many volts are there before the first one and after the last one?" **Write both down,** from the picture that stands still, before the trigger goes back to auto.
- **After d:** `gen_output_off()`, then `gen_configure(channel="CH1", shape="sine", amplitude=1, offset=0, polarity="normal")`. **Expect:** both `off`, and `burst` is false. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"
- **The shortest timer, with both off.** `gen_configure(channel="CH1", shape="sine", frequency=1000000, burst=True, burst_cycles=1, trigger_source="timer", trigger_timer=0.0000025)`. **Expect:** **Refused**, with a shortest timer of 0.000003 s. The same call with `trigger_timer=0.000003`. **Expect:** `after` has that timer. **Ask:** "Set **Burst Period** to 2 µs at the generator. What does the screen show then: 2 µs, 3 µs or something else?" <!-- untested: dg1000z-burst-timer -->
- **Last:** `gen_configure(channel="CH1", burst=False)`. **Expect:** `burst` is false.

**22. FM. Prompt.** Both off. Does it come on as FM if the last modulation was AM, and does the height stay? <!-- untested: dg1000z-fm-switch --> <!-- untested: dg1000z-fm-peaks -->
- **At the panel,** with CH1 chosen, the person presses **Sine**, then **Mod**, chooses **AM** as its type, and presses **Mod** again, so that its key is dark.
- **Then:** `gen_configure(channel="CH1", shape="sine", frequency=5000000, amplitude=1, offset=0, fm=True, fm_deviation=4000000, fm_frequency=1, fm_shape="square")`.
- **Expect:** `after` has these values, `output` is `off`, and `unexpected` is empty. **Ask:** "What does the screen show for CH1's modulation, FM or AM?"
- **If not:** if the call says that `fm` did not read back, **that's worth sending.** Call `gen_status()`, and write down `modulation` in CH1's `settings`, whether the **Mod** key is lit, and what the screen shows. If the key is lit, the person switches the modulation off. Then `gen_output_off()`, and leave out the rest of this step.
- **Then:** `gen_preview_output_on(channels=["CH1"], timer_s=600)`, and `gen_output_on` with its `arguments`. **Before the call, ask:** "The prompt should name CH1 with a sine of 5 MHz, FM 4 MHz at 1 Hz (square), 1 Vpp. Is anything unclear in it?" **Expect:** CH1 `on`.
- **Ask:** "With input 1 at 0.2 V and 200 ns a division, and the trigger at 0 V: does the picture change between two frequencies about every half second? How many volts is it from top to bottom at each?" It should be 1 MHz and 9 MHz, and 1 V at both. Only if the scope has peak detect: "At 200 ms a division, is the band the same height all the way?"
- **At the scope,** the person sets input 1 to 2 V a division with 0 V near the bottom, and the trigger to a single event at 0.8 V. **Then:** `gen_configure(channel="CH1", fm_deviation=2000000)`. **Expect:** no approval prompt. **Ask:** "Did the scope trigger?" It shouldn't.
- **Then:** `gen_configure(channel="CH1", fm=False)`. **Expect:** **Refused**: FM goes off only while the channel is off.
- **Last:** `gen_output_off()`, and `gen_configure(channel="CH1", fm=False)`. **Expect:** both `off`, and `fm` is false. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"

## Part 7: over USB, if you like

**23. Move it.** Both off, both keys dark. Send the report on the network port first, as at the end of this sheet, since the next one is about USB. Claude removes the generator's entry with `bench_file_edit`. The person takes the network cable out and plugs the USB cable in. Then `bench_scan()`, `bench_identify` for it, and add it as `gen` with the same limits. Restart Beamfind when Claude says so, with `bench_release(instruments=["gen"])` before each restart. Removing it and adding it have a prompt each. **After the last restart** the person types `/mcp__beamfind__bench_test gen` again, and you go on with step 24. The second report takes the new start from there, since a restart in its time would spoil it.
- **Expect:** the same model and serial number as on its label. **Write down** the `vid` and `pid` that the scan showed. Rigol's guide has `1ab1` and `0642`.

**24. On and off. Prompt.** `gen_status()` ten times. **The cable goes back on CH2,** which comes on here, and the scope is set as before step 6. Then steps 3, 4, 6 and 7.
- **Expect:** as there, and no call fails.
- **If not:** write down which call failed and what it said. Then `gen_output_off()`. If that fails too, use the Output keys, unplug the cable and plug it in again, and call it once more.

## Put it back

1. `gen_output_off()`, and both keys are dark. Take the scope off, and anything on the three sockets on the back, switched off first.
2. The person recalls the file from step 1: **Store**, **Browser** to **File**, the file, **Read**. **Then they look at both keys,** since the guide doesn't say whether the file switches an output. If one is lit, `gen_output_off()`. Without a file, the person first switches off what a step left on, such as **Track**, **AM** or **Invert**. Then use `gen_configure` with each channel's waveform, frequency, amplitude and offset from step 1. For DC it's only the offset, and for a pulse also `pulse_width`. It doesn't take `high` and `low` along with those. The person sets the rest at the panel. If a channel's load wasn't HighZ, or its amplitude wasn't in Vpp, they set all of that channel there, the load first.
3. `gen_status()`: both `off`, and the settings match step 1. Then `bench_release(instruments=["gen"])`.
4. Fill in the form in [result.md](result.md) and call `bench_report`. Say in it which part you got to, and whether it was the network port or USB.
5. If you did part 7 and want the network port back, Claude changes the entry again, once the report is sent.
6. An output mode that was Gated in step 1 goes back last, with its polarity.
