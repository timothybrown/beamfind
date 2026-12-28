# HP and Agilent 66xx supply sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a 6631B, 6632B, 6633B, 6634B, 66332A, 6611C, 6612C, 6613C or 6614C behind a GPIB adapter that speaks VXI-11. No step sets more than 5.01 V or 0.5 A.

**You may be the first to try this.** Beamfind's commands for these supplies come from the makers' guides, and nobody has sent them to a real one. That includes the turn-off, so **stay within reach of the supply's power switch the whole time.** In doubt, use it at once.

**What it shows:** the supply gives its name, reads back what was set, turns on only after you approve, and turns off. The full sheet also shows what it says after a trip.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 and 2 | About 15 minutes | 1 |
| **Full sheet** | 1 to 5 | About 35 minutes | 4 |

## What you need

- The supply, already in Beamfind's bench file, with limits of 6 V and 1 A or more. If it isn't there, type `/mcp__beamfind__setup` first.
- **Under its Address key, `LANG` has to say `SCPI`.**
- For part 3, a resistor of about 10 Ω that takes 5 W, and two leads.

## Wiring

**Nothing connected to the output, and never a battery in this sheet.** Only part 3 connects something, and it says when.

## How to stop

**In doubt, use the supply's power switch. Don't wait for Claude.** Otherwise say "stop". Claude calls `psu_output_off()` first and asks questions afterwards. At the panel, press **Local**, then **Output On/Off**, and only if the output is on: that key toggles.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [Rigol sheet](rigol-dp800.md#rules-for-claude) hold here too, with `psu` for `supply` and CH1 alone. Before every step at the panel, have the person press **Local**: Beamfind can't give this panel back.

---

## Part 1: read it and set it, with everything off

**1. Read everything.** `bench_status()`, then `psu_status(full=true)`.
- **Expect:** the model and firmware, CH1 `off`, and `movers` empty.
- **Ask:** "What does the display show? Is `Dis` lit?" **Write down** `setup` and both settings, to put back at the end.
- **If not:** if CH1 is on, or anything in `movers`, **Stop**.

**2. Does it read back what was sent?** `psu_configure(channel="CH1", volts=5.01, amps=0.123)`, then the same with `volts=3.33, amps=0.5`.
- **Expect:** each result gives the same numbers back. **This is the most important answer of the sheet.** <!-- untested: hp66xx-read-back -->
- **If not:** **Note it**, word for word. Then ask `command_query` for `VOLT?` and for `CURR?`, write both down, and end the sheet here.

## Part 2: the first turn-on

**3. Turn it on. Prompt.** `psu_preview_output_on(channels=["CH1"], timer_s=300)`, then `psu_output_on` with its `arguments`.
- **Before the call, ask:** "The prompt should name CH1 at 3.33 V and 0.5 A, with a timer of 300 seconds. Power comes on at once after your Yes. Is anything unclear in it?"
- **Expect:** CH1 `on`, about 3.33 V and about 0 A.
- **Ask:** "What does the display show? Is `Dis` off and `CV` lit?"
- **If not:** **Stop**.

**4. What it says of itself.** `command_query` with `OUTP?`, `STAT:OPER:COND?` and `STAT:QUES:COND?`.
- **Expect:** 1, 256 and 0. Write down exactly what came.

**5. Turn it off.** `psu_output_off()`, then the three questions of step 4 again.
- **Expect:** CH1 `off`, and 0 for each.
- **Ask:** "Is `Dis` lit?"
- **If not:** **Stop**.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 3: a trip

**6. Connect the resistor** between plus and minus, with CH1 off. Have the person press **Local**, then **Shift** and **OCP**, so that `OCP` is lit. `psu_configure(channel="CH1", volts=3.33, amps=0.1)`.

**7. Let it trip. Prompt.** Preview, then `psu_output_on` as in step 3.
- **Before the call, ask:** "This time it should shut itself off right away, since the resistor takes more than 0.1 A. Are you ready?"
- **Expect:** the result can say `on`, and a note may say that a shutoff tripped.
- **Ask:** "Does the display say `Prot`? Is there still a voltage?"
- **Then:** the three questions of step 4. **Write them down.** We don't know what `OUTP?` says here. <!-- untested: hp66xx-trip-state -->

**8. The way back.** `psu_output_off()`. Have the person take the resistor off, press **Local**, then **Shift** and **Prot Clr**, and look at the display.
- **Ask:** "Did the voltage come back?" **We want to know this.** <!-- untested: hp66xx-clear --> Then `OUTP?` once more, and `psu_output_off()`.
- **Expect:** CH1 `off`. Have the person press **Shift** and **OCP** again, so that `OCP` is dark.

## Part 4: the timer

**9. The timer. Prompt.** `psu_configure(channel="CH1", volts=3.33, amps=0.5)`, preview with `timer_s=60`, then turn it on. Don't touch anything.
- **Expect:** it goes off by itself after about a minute.

**Now make the report, before part 5.** Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. It names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again.
- **Why now:** a lost cable leaves an error in the log, and a report with an error in it can't confirm your model.

## Part 5: a fault

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**10. The GPIB cable. Prompt.** Turn it on with `timer_s=60`. Have the person pull the GPIB cable at the supply and wait two minutes.
- **Ask:** "Is the output still on?" **We expect that it is.** Plug the cable in again and wait 30 seconds.
- **Expect:** it goes off by itself. If it doesn't, `psu_output_off()`.

## Put it back

`psu_output_off()` and `psu_configure` with the settings from step 1. The person presses **Local**, sets at the panel what was above your limits, and puts back the over-voltage level, if step 3's prompt said that it changes. If you haven't made the report yet, fill in the form in [result.md](result.md) and call `bench_report`.
