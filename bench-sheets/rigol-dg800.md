# Rigol DG800 and DG900 sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Rigol DG811, DG812, DG821, DG822, DG831, DG832, DG952, DG972 or DG992. No step sets more than 1 Vpp or 0.5 V DC.

**You may be the first to try this.** Beamfind's commands for these generators come from Rigol's guides, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the Output keys the whole time.** In doubt, use the power switch.

**What it shows:** the outputs go on only after you approve, and really go off, together and one by one, by tool, by timer and with `bench_safe`. Then it tries what we don't know yet about this series.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 to 3 | About 15 minutes | 1 |
| **Full sheet** | 1 to 4 | About 45 minutes | 5 |
| **Over a network** | 5 | About 15 minutes more | 4 |

The short version is worth sending by itself.

## What you need

- The generator, already in Beamfind's bench file, by USB. If it isn't there, type `/mcp__beamfind__setup` first.
- **Bench limits of −1 V to +1 V or wider for each channel, with the load `high_z`.** A DG811, DG821 or DG831 has only CH1: then leave out what's for CH2 in each step.
- **A scope** with two inputs at 1 MΩ that take ±15 V, since this generator gives up to ±10 V. Two BNC cables, and its probe factor at 1X. No 50 Ω terminator anywhere.
- **If you have one, for step 8:** a signal that you can set to 0 V and to 3.3 to 5 V, such as a small supply, and a BNC cable for it.

## Wiring

**Nothing on either output until part 3 says so,** then only the scope: CH1 to its input 1, CH2 to its input 2. Nothing on the sockets on the back, which can be live with both outputs off.

## How to stop

**Say "stop" at any time.** Claude calls `gen_output_off()` first and asks questions afterwards.

**At the panel:** press **Help/Local** once, briefly. Then, if a channel's Output key is lit, press it once. It toggles: a key that's dark turns its channel on. Not sure? Use the power switch.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules of the [DG1000Z sheet](rigol-dg1000z.md#rules-for-claude) hold here too, with **Help/Local** for **Help**. Above all: after every turn-on and turn-off, ask for the Output keys and the scope before you say what Beamfind read. If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.

---

## Part 1: read it, with both outputs off

**1. Read everything.** `bench_scan()`, `bench_status()`, then `bench_reserve(instruments=["gen"], minutes=90, purpose="Bench sheet", label="Rigol DG800 sheet")`, then `gen_status()`.
- **Expect:** the model and firmware, and each channel `off`. No note quotes an answer that Beamfind couldn't make sense of, and no notice says that the channels depend on each other.
- **Write down** the `vid` and `pid` from the scan, the firmware, and both channels' `settings`. We expect `1ab1` and `0643`. <!-- untested: dg800-usb-id -->
- **Ask:** "Are the Output keys dark? What waveform, frequency, amplitude, offset and load does the screen show for each channel?" Then the person saves the state to one of the **User** places under **Preset** that's empty (UG p. 2-98).
- **If not:** a channel is on: **Stop**. The channels depend on each other, or a channel has something on such as a sweep: ask the person to switch it off, and read again. An answer that Beamfind couldn't make sense of: write it down, and end the sheet here. That's worth sending.

**2. How many channels.** Only on a DG811, DG821 or DG831: `command_query(instrument="gen", command=":SYSTem:CHANnel:NUMber?")`, and "Can you choose CH2 on the screen?"
- **Expect:** 1, and no. **Write down** both answers. With Rigol's option it should be 2, and a notice says that CH2 isn't in the bench file. <!-- untested: dg800-second-channel -->

**3. The Output keys, while Beamfind uses it.** Nothing is connected. `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, then `gen_configure(channel="CH2", shape="dc", offset=0.5)`.
- **Expect:** each `after` has the values of the call, and `unexpected` is empty.
- **Ask:** "What does the screen show for each channel? Now press CH1's Output key once, briefly. Is it lit?" If nothing happened: "Press **Help/Local** once, then the Output key again." **Write down** whether it took that.
- **Then:** `gen_status()`. **Expect:** CH1 `on`, CH2 `off`. Then the person presses the key once more, with Help/Local first if it needs that, and `gen_status()` says `off` for both.

## Part 2: set it, with both outputs off

**4. Fast settings.** `gen_configure(channel="CH1", shape="square", frequency=1000000, high=0.5, low=0)`, then `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, and that pair twice more, without a pause.
- **Expect:** no call fails. **If one does,** write down which question got no answer, and what was sent before it.

## Part 3: both on, both off

**Now connect the scope,** with the keys dark: CH1 to input 1, CH2 to input 2, each at 0.2 V a division, with 200 µs a division and the trigger on input 1.

**5. On, and off again. Prompt.** `gen_preview_output_on(channels=["CH1", "CH2"], timer_s=300)`, then `gen_output_on` with its `arguments`.
- **Before the call, ask:** "The prompt should name CH1 with a 1 kHz sine of 1 Vpp, and CH2 with 0.5 V DC, each with a timer of 300 seconds. Is anything unclear in it?"
- **Expect:** both `on`. **Ask:** "Are the keys lit? What does the scope show on each input?" It should be 1 V peak to peak, and 0.5 V DC. Twice or half of that means that the load doesn't match the wiring: **Stop**.
- **Then:** `gen_configure(channel="CH1", frequency=2000)`. **Expect:** no prompt, and 2 kHz on the scope. `gen_configure(channel="CH1", amplitude=0.8)`. **Expect:** **Refused**.
- **Then:** `gen_output_off(channels=["CH1"])`. **Expect:** CH1 `off`, CH2 `on`. **Then:** `gen_output_off()`. **Expect:** both `off`. **Ask, after each:** "Which keys are lit? What does the scope show?" Something else than Beamfind says is a **Stop**.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 4: what we don't know yet

**6. What a pulse keeps.** Both off. `gen_configure(channel="CH1", shape="pulse", frequency=1000, high=0.5, low=0, pulse_width=0.0001)`, then `gen_configure(channel="CH1", frequency=2000)`. <!-- untested: dg800-pulse-hold -->
- **Write down** `pulse_width` and `pulse_duty` in both results. 0.0001 s in the second means that it keeps the width, and 10 % that it keeps the duty cycle.
- **Then** the person highlights the other one of **Width** and **Duty** on the screen, and you do the same again.

**7. The advanced waveforms.** Both off. Ask the person to choose **PRBS** under **Menu**, **Advanced** for CH1, then **RS232**, then **Sequence**. <!-- untested: dg800-advanced-waveforms -->
- **After each:** "What does the screen show for CH2 now?" Then `gen_status()`, and `command_query` with `:SOURce1:APPLy?`, `:SOURce1:FUNCtion?`, `:SOURce1:FUNCtion:SEQuence?` and the same three for `:SOURce2`. **Write down** all six answers.
- **Expect:** each time a notice that the channels depend on each other. If it's missing for one, **that's worth sending** most of all.
- **Then:** the person chooses a sine for CH1 under **Menu**, **Continuous**. **Ask:** "What does the screen show for CH2?"

**8. A gated burst, switched off.** Both off, CH1 on the scope. The person sets a sine of 1 Vpp on CH1, then **Menu**, **Burst**, **Gated**, with **Polarity** once at **Positive** and once at **Negative**. <!-- untested: dg800-off-without-mode -->
- **At the back,** nothing is on [CH1/Sync/Ext Mod/Trig/FSK] at first. If the person has a signal that they can set to 0 V and to 3.3 to 5 V, such as a small supply, connect it there and try both with each polarity. Without one, write down that it was only tried with nothing connected.
- **After each:** `gen_status()`. **Expect:** CH1 `off`, and no levels for it. **Ask:** "Is input 1 at 0 V?" A signal there is a **Stop**, and the most useful thing this sheet can find.
- **Then** the person goes back to **Menu**, **Continuous**.

**9. The timer and `bench_safe`. Two prompts.** `gen_configure(channel="CH1", shape="sine", frequency=1000, amplitude=1, offset=0)`, then as step 5, with `timer_s=60`. Don't touch anything.
- **Expect:** it goes off by itself after about a minute. **Ask:** "When did the key go dark?"
- **Then** on again with `timer_s=300`. Ask first: "`bench_safe` turns off every supply, generator and load in your bench file. Is that all right now?" On a yes, `bench_safe()`. **Expect:** both `off`, and `cannot_switch` names the sockets on the back.

**10. Bursts and a sweep. Two prompts.** `gen_configure(channel="CH1", shape="pulse", frequency=10000, pulse_duty=50, high=0.5, low=0, burst=True, burst_cycles=5, trigger_source="manual")`, turned on as in step 5, then `gen_trigger(channel="CH1")`, with the scope waiting for a single event.
- **Ask:** "How many pulses are there? What's the voltage before and after them?" It should be five, and 0 V.
- **Then:** `gen_output_off()`, `gen_configure(channel="CH1", shape="sine", amplitude=1, offset=0, sweep=True, sweep_start=1000, sweep_stop=5000, sweep_time=1)`, and on again. **Ask:** "Does the sine get faster for a second, and start again?" Then `gen_output_off()`.

## Part 5: over a network, if you have a USB network adapter

**11. Move it. Three prompts.** Both off, both keys dark. Send the report on USB first, as at the end of this sheet. Then `bench_release(instruments=["gen"])`, and Claude takes the generator's entry out with `bench_file_edit`. The person takes the USB cable to the computer out, plugs the adapter into the USB HOST socket, and looks for the address under **Utility**, **Interface**, **LAN**. Then `bench_identify_network` for it, and add it as `gen` with the same limits. Restart Beamfind when Claude says so. <!-- untested: dg800-usb-lan -->
- **Then** steps 1 and 3 to 5. **Write down** the adapter's name or chip, and which call failed, if any.

## Put it back

1. `gen_output_off()`, and both keys are dark. Take the scope off.
2. The person recalls the state from step 1 under **Preset**. **Then they look at the keys,** since the guide doesn't say whether that switches an output.
3. `gen_status()`: both `off`. Then `bench_release(instruments=["gen"])`.
4. Fill in the form in [result.md](result.md) and call `bench_report`. Say in it which part you got to.
