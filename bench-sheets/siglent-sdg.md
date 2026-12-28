# Siglent SDG sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Siglent SDG2042X, SDG2082X, SDG2122X, SDG1032X or SDG1062X. No step sets more than 1 Vpp or 0.5 V DC.

**You may be the first to try this.** Beamfind's commands for these generators come from Siglent's guide, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the two Output keys the whole time.** In doubt, use the power switch.

**What it shows:** both outputs go on only after you approve, and really go off, together and one by one, by tool, by timer and with `bench_safe`. The full sheet also tries tracking, the sockets on the back, a new waveform while a channel is on, how high AM goes, a sweep, bursts and FM, and USB if you like.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 15 minutes | 1 |
| **Full sheet** | 1 to 6 | About 60 minutes | 9 |
| **Over USB** | 7 | About 15 minutes more | 3 |

The short version is worth sending by itself. Going back from USB to the network port takes three more prompts.

## What you need

- The generator, already in Beamfind's bench file, by its network port. If it isn't there, type `/mcp__beamfind__setup` first.
- **Bench limits of −1 V to +1 V or wider for both channels, with the load `high_z`.** Step 1 checks.
- **A scope** with two inputs at 1 MΩ that take ±15 V, since this generator gives up to ±10 V. Two BNC cables. Set its probe factor to 1X. No 50 Ω terminator anywhere.

## Wiring

**Nothing on either output until part 3 says so,** then only the scope: CH1 to its input 1, CH2 to its input 2. Nothing on Aux In/Out and 10 MHz In/Out on the back, but for the scope in step 14: they can be live with both outputs off. <!-- untested: sdg-rear-sockets -->

**The scope has both inputs at DC coupling and its trigger on auto.** Where a step asks for a single event, it's set again before each `gen_trigger`, and goes back to auto before anybody looks at a level, at FM or at an output that's off. Else the screen may show an old picture.

## How to stop

**Say "stop" at any time.** Claude calls `gen_output_off()` first and asks questions afterwards.

**At the panel:** if a channel's Output key is lit, press it once, briefly. It toggles: a key that's dark turns its channel on. Not sure? Use the power switch.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [generator sheet](generator.md#rules-for-claude) hold here too, with `gen` for `afg` and two channels. Also:

- **After every turn-on and turn-off, ask for both Output keys and the scope before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.
- **Two channels:** unless the step expects it, one that's on or reads `unknown` is a **Stop**.
- **If a timer ran out before a step was done,** don't go back the way that the generator sheet says. Call `gen_output_off()`, then do that step again from its first call, prompt included, or step 8 if it was step 9.
- **If `gen_trigger` is refused because one trigger may start both channels,** the person switches that off where the refusal says, writes it down, and switches it on again at the end.
- **If Beamfind can't make sense of an answer,** its note quotes the command and the answer. Write both down, without the serial number.

---

## Part 1: read it, with both outputs off

**1. Read everything.** `bench_status()`, then `bench_reserve(instruments=["gen"], minutes=120, purpose="Bench sheet", label="Siglent SDG sheet")`, then `gen_status()`.
- **Expect:** the model and firmware, and CH1 and CH2 both `off`. `limits` covers −1 V to +1 V at High Z for both. No note quotes an answer that Beamfind couldn't make sense of, and no notice says that the channels depend on each other.
- **Ask:** "Are both Output keys dark? What waveform, frequency, amplitude, offset and load does the screen show for each channel?" **Write down** both channels' `settings`.
- **Then, with both off,** the person saves the generator's state at the panel, to a file with a new name: **Store/Recall**, **File Type**, **State**, **Save** (user manual pp. 84 to 86). It brings everything back at the end. If that doesn't work, go on without it.
- **After that,** they set both channels to a sine, a square, a ramp, a pulse or DC, with harmonics off, and **Polarity** to **Normal** under **Utility**, **Output Setup**. Then `gen_status()` again.
- **If not:**
  - A channel is on: **Stop**.
  - The channels depend on each other, or a mode such as AM or a sweep is on: once the state is saved, ask the person to switch it off at the panel. Then read again.
  - The first call fails, and says that `gen` may not know a question: write that down, call `gen_output_off()`, and read again. From then on each approval says that harmonics can't be read, so the person checks **Waveforms**, **Sine**, **Harmonic** on the screen first. <!-- untested: sdg-harmonics-unread -->
  - An answer that Beamfind couldn't make sense of: write it down, and end the sheet here. That's worth sending.

**2. The Output keys.** Nothing is connected.
- **First,** a low level on both: `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, then the same for CH2.
- **Ask:** "Press CH1's Output key once, briefly. Is it lit now?" Then `gen_status()`. **Expect:** CH1 `on`, CH2 `off`.
- **Ask:** "Press it once more. Is it dark?" Then `gen_status()`. **Expect:** both `off`. Then the same with CH2.
- **If not:**
  - The first call fails, and says that `gen` may not know a question: go on as step 1 says for that: `gen_output_off()`, and then the same call again. It can come up here if CH1 had no sine in step 1. <!-- untested: sdg-harmonics-unread -->
  - A key does nothing: **Note it**, and use the power switch as your stop for the rest of the sheet.

## Part 2: set it, with both outputs off

**3. Two signals.** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, then `gen_configure(channel="CH2", shape="square", frequency=2000, high=0.5, low=0)`.
- **Expect:** each `after` has the values of the call, `output` is `off`, and `unexpected` is empty.
- **Ask, after each:** "What does the screen show for that channel?" The load should say High Z.
- **If not:** if you left out step 2 and the first call fails, do as it says there.

**4. A pulse, then DC.** `gen_configure(channel="CH2", shape="pulse", frequency=10000, pulse_width=0.00002, pulse_leading=0.00000002, pulse_trailing=0.00000002, high=0.5, low=0)`, then `gen_configure(channel="CH2", shape="dc", offset=0.5)`.
- **Expect and ask:** as in step 3.

**5. More than it can do.** `gen_configure(channel="CH1", amplitude=16, offset=3)`
- **Expect:** **Refused**, since the peaks would reach 11 V.
- **Ask:** "Does the screen still show 1 Vpp and 0 V for CH1?"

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

**8. Both on again, and a live change. Prompt.** `gen_output_off()`, in case anything is still on, and `gen_configure(channel="CH1", shape="sine", amplitude=1)`, then as step 6. Then `gen_configure(channel="CH1", amplitude=0.8)` and `gen_configure(channel="CH1", shape="square")`.
- **Expect:** the first one goes without an approval prompt, and CH1 stays on. The second one is **Refused**: the shape changes only while the channel is off. <!-- untested: sdg-shape-off-only -->
- **Ask:** "What does the scope show on input 1? Did it jump or drop out in between?" It should be a sine of 0.8 V peak to peak.

**9. CH1 off, and CH2 stays.** It goes on from step 8, so leave it out if you left that one out. `gen_output_off(channels=["CH1"])`
- **Expect:** CH1 `off`, CH2 `on`.
- **Ask:** "Is CH1's key dark and CH2's lit? Is input 2 still at 0.5 V?"

**10. `bench_safe`.** Ask first: "This turns off every supply, generator and load in your bench file. Is that all right now?" On a yes, `bench_safe()`. On a no, `gen_output_off()` instead.
- **Expect:** both channels `off`.
- **Ask:** "Are both keys dark?"

**11. The timer. Prompt.** `gen_output_off()` and `gen_configure(channel="CH1", amplitude=1)`, then as step 6, with `timer_s=60`. Then don't touch anything.
- **Expect:** both go off by themselves after about a minute. `gen_status()` then says `off` for both.
- **Ask:** "When did each key go dark? Is the scope at 0 V on both?"
- **If not:** `gen_output_off()`, and **Stop** if a key is still lit.

## Part 5: tracking

**12. Tracking on, and Beamfind holds back.** Both off. Ask the person to press **Utility**, **CH Copy Coupling**, and to switch **Track** on. **CH2 can come on by itself in this part.** Only the scope may be connected. If you leave out step 13, switch **Track** off again at the end of this one.
- **Then:** `gen_status()`. **Expect:** a notice that the channels depend on each other, with tracking named. <!-- untested: sdg-coupled-refused -->
- **Then:** `gen_configure(channel="CH1", amplitude=0.5)`. **Expect:** **Refused**, with the same reason.
- **Then:** `gen_preview_output_on(channels=["CH1"])`. **Expect:** `arguments` is null, and `blocked` says why.

**13. Does CH2 switch along?** Nobody has told us, so this is one of the most useful answers. It goes on from step 12, with **Track** still on. <!-- untested: sdg-coupled-refused -->
- **Ask:** "Press CH1's Output key once. Which keys are lit now? What does the scope show on each input?"
- **Then:** `gen_status()`, and compare. Then `gen_output_off(channels=["CH1"])`. **Ask:** "Which keys are lit now?"
- **Then:** `gen_output_off()`. **Expect:** both `off`, though tracking is on. **Ask:** "Are both keys dark?"
- Ask the person to switch **Track** off again.

## Part 6: six more looks with the scope

**14. The sockets on the back.** Both off, both keys dark. Nobody has told us whether these sockets give anything then. <!-- untested: sdg-rear-sockets -->
- **At the panel,** the person presses **Utility**, goes to page 2, then **Sync**. **Write down** how it's set. Then **State** to **On**, **Channel** to **CH1**, and **Accept**. If **Clock** on the same page has a **10MOut**, write that down too, and set it to **Enable**.
- **At the scope,** they move the cable from CH2 to Aux In/Out. They set that input to 1 V and 100 ns a division, with 0 V near the bottom of the screen, and the trigger to it. They look with the trigger on auto first, for a steady voltage, and then on normal at 0.5 V, for pulses. Those of Sync are only about 50 ns wide (user manual p. 121).
- **Ask:** "What does the scope show: nothing, a steady voltage, or pulses? From how many volts to how many?" Then the same at 10 MHz In/Out.
- **Then:** `gen_status()`. **Expect:** both `off`, whatever the scope showed.
- Ask the person to put Sync and 10MOut back as they were, to take the cable off the back, and to set the trigger to input 1 again.

**15. A new waveform while it's on. Prompt.** Beamfind refuses that, so the person does it at the panel. <!-- untested: sdg-shape-off-only --> Both off, and only the scope's input 1 on CH1.
- **First,** `gen_configure(channel="CH1", shape="dc", offset=0.2)`, since DC has an offset of its own and an old one could be high. Then `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`.
- **Then:** `gen_preview_output_on(channels=["CH1"], timer_s=600)`, and `gen_output_on` with its `arguments`. **Expect:** CH1 `on`.
- **At the scope,** the person sets input 1 to 0.5 V and 1 ms a division, with a normal trigger at 0.8 V. The sine only reaches 0.5 V, so the scope should wait.
- **Ask:** "With CH1 chosen on the generator's screen, press **Waveforms** and choose **Square**, then **Sine** again, then **DC** on page 2. After each one: did the scope trigger? If it did, how high did it go?" A trigger isn't a failure. It's what we want to know.
- **Ask:** "Set the scope's trigger to auto. What does input 1 show now?" It should be 0.2 V DC.
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"

**16. How high AM goes.** Both off, and only the scope's input 1 on CH1. The manual says that it stays inside what's set, and two owners measured different things. <!-- untested: sdg-am-refused -->
- **First,** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`.
- **At the panel,** with CH1 chosen, the person presses **Mod**, chooses **AM** as its type, **Internal** as its source and **Sine** as its shape, and sets **AM Depth** to 50 % and **AM Freq** to 100 Hz.
- **Then:** `gen_preview_output_on(channels=["CH1"])`. **Expect:** `arguments` is null, and `blocked` says that modulation is on.
- **Ask:** "Press CH1's Output key. With the scope at 0.5 V and 5 ms a division: from how many volts to how many does the signal go?" Then the same with a depth of 100 %, and of 120 %. What's set is −0.5 V to +0.5 V. More than that isn't a failure: it's what we want to know.
- **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask:** "Is CH1's key dark, and input 1 at 0 V?" Ask the person to switch the modulation off again.

**17. A sweep. Prompt.** Both off, and only the scope's input 1 on CH1. On one owner's its levels stayed the same on the way, and we'd like to know about yours. <!-- untested: sdg-sweep-peaks -->
- **First,** `gen_configure(channel="CH1", shape="sine", amplitude=1, offset=0, sweep=True, sweep_start=100, sweep_stop=10000, sweep_time=1, sweep_spacing="logarithmic", sweep_mode="manual")`.
- **Expect:** `after` has these values, `output` is `off`, and `unexpected` is empty. **Ask:** "What does the screen show for CH1's sweep?"
- **Then:** `gen_preview_output_on(channels=["CH1"], timer_s=600)`, and `gen_output_on` with its `arguments`. **Before the call, ask:** "The prompt should name CH1 with a sine that sweeps from 100 Hz to 10 kHz in 1 s on request, logarithmic, 1 Vpp. Is anything unclear in it?" **Expect:** CH1 `on`.
- **Ask:** "With input 1 at 0.5 V and 200 ms a division, what does the scope show while nothing is sent: a steady level, or a signal? Of how many volts?"
- **At the scope,** the person sets the trigger to a single event at 0.3 V. If there was a signal already, it stays on auto, and they watch the sweep go by. **Then:** `gen_trigger(channel="CH1")`. **Ask:** "Did one sweep come? How far up and down does it go, at its start and at its end?" It should be 0.5 V either way.
- **Then a change while it's on:** the trigger to a single event at 0.8 V, then `gen_configure(channel="CH1", sweep_stop=5000)`. **Expect:** no approval prompt. **Ask:** "Did the scope trigger?" It shouldn't.
- **Then:** `gen_configure(channel="CH1", sweep=False)`. **Expect:** **Refused**: a sweep goes off only while the channel is off. <!-- untested: sdg-sweep-off-only -->
- **Then:** `gen_output_off()`, and `gen_configure(channel="CH1", sweep=False)`. **Expect:** both `off`, and `sweep` is false. **Ask:** "Is CH1's key dark, and input 1 at 0 V?"

**18. Between two bursts. Three prompts.** Both off, and only the scope's input 1 on CH1. At which level does the output wait? One owner's waited at 0 V with a sine and no offset, and that's all we know. For a clock it matters. <!-- untested: sdg-burst-rests -->
- **First,** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=0.5, offset=0.25, burst=True, burst_cycles=3, trigger_source="manual")`.
- **Expect:** `after` has these values, `output` is `off`, and `unexpected` is empty. **Ask:** "What does the screen show for CH1's burst?" It should say three cycles, and that it waits for a trigger.
- **Then:** `gen_preview_output_on(channels=["CH1"], timer_s=600)`, and `gen_output_on` with its `arguments`. **Before the call, ask:** "The prompt should name CH1 with a sine of 1 kHz, 3 cycles on request, 0 V to 0.5 V, and say that it stands still at one level between bursts. Is anything unclear in it?" **Expect:** CH1 `on`, and the same sentence under `notes`.
- **Ask:** "With input 1 at 0.2 V and 1 ms a division and DC coupling, how many volts does the scope show while nothing is sent?" **Write it down.** For this sine we'd expect 0.25 V, its offset.
- **At the scope,** the person sets the trigger to a single event at 0.4 V, in the middle of the screen. **Then:** `gen_trigger(channel="CH1")`. **Expect:** no approval prompt. **Ask:** "Did three cycles come? How many volts does it show before the first one and after the last one?" **Write both down,** from the picture that stands still, before the trigger goes back to auto.
- **The same with a square, and with its own prompt:** `gen_output_off()`, `gen_configure(channel="CH1", shape="square", frequency=1000, high=0.5, low=0, burst=True, burst_cycles=3)`, the preview and the turn-on, and `gen_trigger(channel="CH1")`. Then with a pulse, and a prompt again: `gen_output_off()`, `gen_configure(channel="CH1", shape="pulse", frequency=1000, pulse_width=0.0002, high=0.5, low=0, burst=True, burst_cycles=3)`, and so on. **Ask each time** for the level while nothing is sent, before the first cycle and after the last one. **Write down** which are 0 V and which 0.5 V.
- **With the pulse still on:** `gen_configure(channel="CH1", burst_cycles=5)`, and `gen_trigger(channel="CH1")`. **Expect:** no approval prompt for either. **Ask:** "Did five pulses come?"
- **Then:** `gen_configure(channel="CH1", burst=False)`. **Expect:** **Refused**: a burst goes off only while the channel is off.
- **The timer.** `gen_output_off()`, then `gen_configure(channel="CH1", burst=True, frequency=1000, burst_cycles=5, trigger_source="timer", trigger_timer=0.002)`. **Expect:** **Refused**, with a shortest timer of 0.005001 s. Then the same with `trigger_timer=0.005001`. **Expect:** `after` has that timer, or the call says what it read in its place. <!-- untested: sdg-burst-timer -->
- **Last:** `gen_configure(channel="CH1", burst=False)`. **Expect:** both `off`, and `burst` is false. **Ask:** "Is CH1's key dark, and input 1 at 0 V?" The key toggles, and dark means OFF.

**19. FM. Prompt.** Both off, and only the scope's input 1 on CH1. <!-- untested: sdg-fm-peaks -->
- **First,** `gen_configure(channel="CH1", shape="sine", frequency=2000, amplitude=1, offset=0, fm=True, fm_deviation=1000, fm_frequency=1, fm_shape="square")`.
- **Expect:** `after` has these values, `output` is `off`, and `unexpected` is empty. **Ask:** "What does the screen show for CH1's modulation?" It should say FM.
- **Then:** `gen_preview_output_on(channels=["CH1"], timer_s=600)`, and `gen_output_on` with its `arguments`. **Before the call, ask:** "The prompt should name CH1 with a sine of 2 kHz, FM 1 kHz at 1 Hz (square), 1 Vpp. Is anything unclear in it?" **Expect:** CH1 `on`.
- **Ask:** "With input 1 at 0.2 V and 1 ms a division, does the picture change between two frequencies about every half second? How far up and down does the signal go at each?" It should be 1 kHz and 3 kHz, and 0.5 V either way at both.
- **At the scope,** the person sets the trigger to a single event at 0.8 V. **Then:** `gen_configure(channel="CH1", fm_deviation=500)`. **Expect:** no approval prompt. **Ask:** "Did the scope trigger?" It shouldn't.
- **Then:** `gen_configure(channel="CH1", fm=False)`. **Expect:** **Refused**: FM goes off only while the channel is off.
- **Last:** `gen_output_off()`, and `gen_configure(channel="CH1", fm=False)`. **Expect:** both `off`, and `fm` is false. **Ask:** "Is CH1's key dark, and input 1 at 0 V?" The key toggles, and dark means OFF.

## Part 7: over USB, if you like

Owners have had trouble with this port on Linux, so a sheet that stops here tells us a lot. <!-- untested: sdg-network-first --> **If a call gets no answer, use the Output keys, not Claude.**

**20. Move it.** Both off, both keys dark. Send the report on the network port first, as at the end of this sheet, since the next one is about USB. Claude removes the generator's entry with `bench_file_edit`. The person takes the network cable out and plugs the USB cable in. Then `bench_scan()`, `bench_identify` for it, and add it as `gen` with the same limits. Restart Beamfind when Claude says so, with `bench_release(instruments=["gen"])` before each restart. Removing it and adding it have a prompt each. **After the last restart** the person types `/mcp__beamfind__bench_test gen` again, and you go on with step 21. The second report takes the new start from there, since a restart in its time would spoil it.
- **Expect:** the same model and serial number as on its label. **Write down** the `vid` and `pid` that the scan showed. <!-- untested: sdg-usb-ids -->

**21. On and off. Prompt.** `gen_status()` ten times. **The cable goes back on CH2,** which comes on here, and the scope is set as before step 6. Then steps 3, 4, 6 and 7.
- **Expect:** as there, and no call fails.
- **If not:** write down which call failed and what it said. Unplug the cable and plug it in again, then `gen_output_off()`. If that fails too, switch the generator off and on.

## Put it back

1. `gen_output_off()`, and both keys are dark. Take the scope off.
2. The person recalls the file from step 1: **Store/Recall**, **File Type**, **State**, **Recall**. **Then they look at both keys,** since the manual doesn't say whether the file switches an output. If one is lit, `gen_output_off()`. Without a file, the person first switches off what a step left on, such as **Track** or AM. Then use `gen_configure` with each channel's waveform, frequency, amplitude and offset from step 1. For DC it's only the offset, and for a pulse also `pulse_width`. It doesn't take `high` and `low` along with those. The person sets the rest at the panel. If a channel's load wasn't High Z, they set all of that channel there, the load first.
3. `gen_status()`: both `off`, and the settings match step 1. Then `bench_release(instruments=["gen"])`.
4. Fill in the form in [result.md](result.md) and call `bench_report`. Say in it which part you got to, and whether it was the network port or USB.
5. If you did part 7 and want the network port back, Claude changes the entry again, once the report is sent.
