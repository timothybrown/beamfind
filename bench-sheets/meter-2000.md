# Meter sheet for the Keithley 2000

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Keithley 2000 on a USB-serial cable, or behind a VXI-11 adapter. Its driver was written from the manual, so **every step here is tried for the first time.** Pages are those of the *Model 2000 Multimeter User's Manual* (2000-900-01 Rev. F).

**What it shows, in this order:** the meter knows the command that asks for a new reading, each reading is a new one, and Beamfind's settings match the meter. Later, that current is right too. The short version is parts 1 and 2, about 15 minutes. Part 3 takes about 20 minutes more. Part 4 is only for a meter with a scanner card. No step has an approval prompt.

**You need** two clip leads, a 1.5 V battery and a loose resistor of about 1 kΩ. Step 15 needs a second meter that measures ohms.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function. Leads go on only once the right function is set and read back, and come off before the next one.

**Before every step at the panel, call `bench_release(instruments=["meter"])`.** Over the adapter, then have the person press **LOCAL**. Over RS-232 leave **LOCAL** out: there the key is only SHIFT.

## Before the first call

**Ask the person to check:**

- **No lead on the meter,** front and rear, and **nothing in the AMPS jack.** It probably conducts to the front LO in every function.
- **Nothing on TRIGGER LINK at the back,** or nothing that a pulse could set off.
- **No other program uses the serial port or the adapter.**
- **The panel is in DC volts,** and REL, MATH and HOLD aren't lit. **FILT can stay as it is:** from the factory it's lit.
- **If the meter has a scanner card,** nothing is connected to it, no channel is closed and no scan is on.
- Write down any setting that has to come back.

## Part 1: does it give a new reading? (3 minutes)

1. `bench_status()`, then `meter_status()`. **Expect:** the model, DC volts, and the range and the side, front or rear, that the panel shows. If FILT is lit, a note on the filter. **Ask:** "Is REM lit?" **Expect:** not over RS-232, and lit over the adapter. **Write down** the firmware and how the meter is connected. Over RS-232 also the cable, by maker and type, and what SHIFT, RS232 shows for BAUD, FLOW and TX TERM. <!-- untested: k2000-cable -->
2. **Does it know `DATA:FRESh?`** <!-- untested: k2000-fresh --> `meter_measure(function="dc_volts", range="auto", nplc=1, trigger="immediate", count=0)`. **Expect:** `stopped` is null. Then `meter_read()`. **Expect:** a number, with nothing connected any small voltage. **Write down** `elapsed_s`, and from `bench_log(limit=100)` the first three replies to `DATA:FRESh?`, word for word.
    - **If the call ends with an error after about 20 seconds,** call `meter_status()` and **write down** each error that it names, such as -113. **That's the most useful result there is:** the meter doesn't know the command, and Beamfind needs another one. Leave the rest out and go to [Put it back](#put-it-back-and-the-report).

## Part 2: is each reading a new one? (12 minutes)

3. The leads on the battery, and on HI and LO of the side that the INPUTS button shows. `meter_read()`. **Expect:** 1.2 to 1.7 V. **Ask:** "What does the display show?"
4. **The change.** <!-- untested: k2000-filter-count --> The person takes the battery off, holds the two leads together and says "now". `meter_read()` at once. **Expect:** about 0 V. The battery goes on again, "now", and `meter_read()` at once. **Expect:** the battery's voltage. Do that three times and **write down** each number. **If one is the voltage from before, or lies between the two, that matters more than anything after it. Say so first in the result.**
5. After the last of them, `bench_log(limit=100)`. **Write down** all the replies to `DATA:FRESh?` of that one call, in order. With the filter at 10 there are twelve. They show how long the old voltage stays in it.
6. **Without the filter.** `command_set(instrument="meter", command="VOLT:DC:AVER:STAT OFF")`. **Ask:** "Is FILT off now?" Then step 4 once, both ways, and step 5, with three replies this time. If FILT was lit at the start, `command_set(instrument="meter", command="VOLT:DC:AVER:STAT ON")`.
7. `meter_measure(range=0.1, count=0)` with the battery on, then `meter_read()`. **Expect:** `validity` is `overload`, and no value.
8. **Take the battery off.** `meter_measure(function="ohms_2w", range="auto", count=0)`. **Expect:** `stopped` is null, and the panel shows ohms. Then the leads on the loose resistor, connected to nothing else. `meter_read()`. **Expect:** about its marked value.
9. `bench_release`, and over the adapter **LOCAL**. The person presses **REL** once. `meter_read()`. **Expect:** about 0, and a note that rel is on, with about the resistor's value. Then `command_set(instrument="meter", command="RES:REF:STAT OFF")`, and `meter_read()` again. **Expect:** the resistor's value.

**For the short version, go to [Put it back](#put-it-back-and-the-report) now.**

## Part 3: the other functions, and current (20 minutes)

10. Every lead off. The other functions, each with `meter_read()` after it: `meter_measure(function="ohms_4w", range="auto", count=0)`, `meter_measure(function="ac_volts", range="auto", count=0)`, and `meter_measure` with `frequency`, `continuity` and `diode` and nothing else. **Expect:** an overload in 4-wire ohms, continuity and the diode test, since nothing is connected. **Ask, each time:** "Which function does the panel show?" **Write down** `elapsed_s` for AC volts: about 9 s with the filter at 10.
11. `meter_measure(function="ac_volts", range=750, count=0)`, then `command_query(instrument="meter", command="VOLT:AC:RANG?")`. **Expect:** `stopped` is null, and 750 or 757.5. **Write down** the reply as it came. <!-- untested: k2000-top-range --> Then `meter_measure(range="auto", count=0)`.
12. **Many lines in a row.** <!-- untested: k2000-cable --> `meter_measure(function="dc_volts", range=10, count=0)`, then `meter_read(mode="burst", count=100)`. **Expect:** no error. Over RS-232 it may end early, at its time limit. **Write down** how many came. Then `meter_measure(range=1, count=0)` and `meter_measure(range=10, count=0)` in turn, five times each. **Expect:** `stopped` is null every time.
13. **The trigger.** `bench_release`, and over the adapter **LOCAL**. The person presses **EX TRIG**. `meter_read()`. **Expect:** **Refused**, and it names the trigger source. `meter_measure(trigger="immediate")`. **Expect:** a number.
14. **Current, from the battery through the resistor.** <!-- untested: k2000-current --> **Only these three in one loop: the battery, the 1 kΩ resistor and the meter.** Never the battery straight on the AMPS jack: that's a short circuit. Every lead off, and INPUTS at the front. `meter_measure(function="dc_current", range=0.01, nplc=1, count=0)`. **Expect:** `stopped` is null, a note that this may have opened the circuit in the amps jack, and DC current at the panel. **If the panel shows something else, stop.** Then one lead goes from the battery's plus through the resistor to **AMPS**, and one from its minus to the front **LO**. `meter_read()`. **Expect:** about the battery's volts from step 3 divided by the resistor's ohms from step 8, so 1.5 mA with 1.5 V and 1 kΩ. `meter_measure(range=3)`, then `meter_measure(range="auto")`. **Expect:** about the same both times. Then `meter_measure(function="ac_current", range=1)`. **Expect:** about 0. **Take both leads off, out of AMPS first.** Then `meter_measure(function="dc_volts", range="auto", count=0)`.
15. **Only with a second meter: the AMPS jack.** <!-- untested: k2000-amps-jack --> Beamfind does nothing here. `bench_release`, and over the adapter **LOCAL**. Set the second meter to ohms, and put its leads on the AMPS jack and on the front LO. The person chooses at the 2000's panel, one after the other: **DCV**, **Ω2**, **DCI** on the 3 A range and on the 10 mA range, and then switches it off. **Write down** the second meter's ohms each time. Take its leads off, and then switch the 2000 on again, with **DCV**.

## Part 4: only with a scanner card, and nothing connected to it (5 minutes)

16. `bench_release`, and over the adapter **LOCAL**. The person presses **CLOSE** and chooses channel 2. `meter_status()`. **Expect:** a note that channels are closed. **Write down** what it quotes, such as `(@2,11)`. `meter_measure(function="ohms_4w", count=0)`. **Expect:** **Refused**. <!-- untested: k2000-card-partner -->
17. **Does the partner move?** `bench_release`, and over the adapter **LOCAL**. The person presses **Ω4** and listens. **Ask:** "Did a relay click?" Then `command_query(instrument="meter", command="ROUT:MULT:CLOS:STAT?")`. **Write down** the reply. If channel 7 is in it, a change of function closes the partner at once.
18. `bench_release`, and over the adapter **LOCAL**. The person presses **OPEN**, then **DCV**. The same question. **Expect:** `(@)` or `(@11)`. **If it's anything else, say so in the result:** Beamfind then refuses every change of function on a meter with a card. Then `meter_measure(function="ohms_4w", count=0)`. **Expect:** `stopped` is null.
19. `bench_release`, and over the adapter **LOCAL**. The person presses **DCV**, then **STEP**. `meter_status()`, then `meter_read()`. **Expect:** the status says that a scan is on, and the reading is **Refused**. The person presses **SHIFT** and **HALT**.

## Put it back, and the report

Every lead is off, or where the bench file says it belongs. `bench_release`, and over the adapter **LOCAL**. The person puts back the settings that they wrote down. The trigger is left at measuring all the time. Then fill in the form in [result.md](result.md) and call `bench_report`. Put the replies to `DATA:FRESh?` from steps 2 and 5 into it: the report by itself doesn't have them.

## After the report, if you like (5 minutes)

Every lead is off, and nothing is connected to a scanner card. These two can leave an error in Beamfind's log, and a report with an error can't confirm a model. **So don't call `bench_report` again after them.** The person adds what they show to the issue, as a comment.

20. The person switches the meter off, waits 10 seconds and switches it on. Once it shows readings, `meter_status()`. If that says that no answer came, call it once more. **Expect:** DC volts. **Write down** what the first call said.
21. **Only over the adapter: another language.** <!-- untested: k2000-other-language --> `bench_release`, **LOCAL**. The person presses **SHIFT**, **GPIB**, **ENTER** twice, chooses 199 and presses **ENTER** (p. 4-4). `meter_status()`, which can't make sense of the replies. **Write down** three replies from `bench_log(limit=50)`. The same with 8842. Then SCPI again, and `meter_measure(function="dc_volts", trigger="immediate", count=0)`. **Expect:** `stopped` is null.
