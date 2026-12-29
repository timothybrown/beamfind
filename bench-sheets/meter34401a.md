# Meter sheet for the HP 34401A

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the HP 34401A behind a VXI-11 adapter, or on a USB-serial cable at its RS-232 port. Its driver was written from the manual, so **every step here is tried for the first time.** Pages are those of the *34401A User's Guide* (34401-90004, Edition 10).

**What it shows:** the meter gives its name as expected, Beamfind's settings and readings are right, in current too, and an old answer isn't taken for a new one. The short version is parts 1 and 2 and the report, about 20 minutes. Parts 3 to 5 take about 25 minutes more. Part 5 is for the adapter only, and part 6 for RS-232 only. No step has an approval prompt.

**You need** two clip leads, a 1.5 V battery, a loose resistor of about 1 kΩ and an LED. Part 4 needs a second meter that measures ohms. Part 5, over the adapter, needs a program of your own that can send a line through the adapter. Without one, leave that part out.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function. Leads go on only once the right function is set and read back, and come off before the next one. Never have the Front/Rear switch moved with a signal on either side (p. iii).

**Before every step at the panel, call `bench_release(instruments=["meter"])`,** and then have the person press **LOCAL**, the key marked Shift. After a setting, Beamfind keeps the meter for three minutes. It would take a change at the panel for somebody taking the meter back, and refuse settings until the person approves `bench_reclaim`.

**Over the adapter the display stands still after each call,** until somebody presses LOCAL. That's expected, and it can show an old value. **Over RS-232 the panel comes back after each call,** but not while Beamfind keeps the meter after a setting. If `Rmt` isn't lit, leave **LOCAL** out in the steps below: the key would only be Shift. Never take the display as proof that a circuit is dead. Ask what it shows all the same, and write down the answer.

**Never send anything to the adapter or the serial port yourself,** from a shell or a script. Only the person runs the program in part 5.

## Before the first call

**Ask the person to check:**

- **No lead on the meter,** front and rear, and **nothing in the amps jack (I)** on either side. It probably conducts to LO in every function.
- **Nothing on VM Comp and Ext Trig at the back,** or nothing that a 5 V pulse could set off. Each measurement gives one at VM Comp (p. 83).
- **No other program uses the adapter,** but for part 5, **or the serial port.**
- **On RS-232: the meter wasn't changed to give pass/fail signals on pins 1 and 9** of that connector. If it was, stop: RS-232 can damage it (p. 148).
- **The panel is in DC volts,** not in current. If its keys don't react, press **LOCAL** first.
- **No math is on** (`Math` isn't lit, p. 4). Write down any setting that has to come back.

## Part 1: no lead on the meter

1. `bench_status()`, then `meter_status()`. **Expect:** the model and three firmware numbers, and the function, range and Front/Rear switch that the panel shows. **Ask:** "What does the panel show? Is `Rmt` lit?" **Expect:** lit over the adapter, and not lit over RS-232, where the display moves again. **Write down** the firmware, and which way the meter is connected. Over RS-232 write down the cables too, by maker and type, with the baud rate and the parity. <!-- untested: hp34401a-links -->
2. **The automatic delay.** `meter_configure(function="ohms_2w", range=100, nplc=10, trigger="immediate")`. **Expect:** `stopped` is null. Then `command_query(instrument="meter", command="TRIG:DEL:AUTO?")` and `command_query(instrument="meter", command="TRIG:DEL?")`. After that `meter_configure(range=1e7)`, and both questions again. **Write down** the four answers. By the manual the delay is 1.5 ms on the first range and 100 ms on the second (p. 81), which would read `+1.50000000E-03` and `+1.00000000E-01`. **Any answer is a result:** nobody has seen what the meter says while the delay is automatic.
3. `meter_configure(function="dc_volts", range="auto", nplc=10)`, then `command_query(instrument="meter", command="FUNC?")`. **Expect:** `"VOLT"` or `"VOLT:DC"`. Then `meter_configure(function="ac_volts", range=750)`, and `command_query(instrument="meter", command="VOLT:AC:RANG?")`. **Expect:** `stopped` is null, and 750 or 1000. **Write down** both answers as they came. <!-- untested: hp34401a-either-answer --> Then `meter_configure(range="auto")`.
4. The other functions, each with `meter_read()` after it: `meter_configure(function="ohms_4w", range="auto", nplc=10)`, `meter_configure(function="frequency", range="auto")` and `meter_configure(function="continuity")`. **Expect:** no useful number, since nothing is connected, but an overload in 4-wire ohms and continuity. **Ask, each time:** "Which function does the panel show?"
5. `meter_configure(function="dc_volts", nplc=100)`, then `meter_read()`. **Expect:** about 0 V. **Write down** `elapsed_s`: it should be about 4 s with 50 Hz mains, and a little less with 60 Hz. Then `meter_configure(nplc=10)`.
6. `bench_release(instruments=["meter"])`. **Ask:** "Does the display still stand still?" **Expect:** yes over the adapter, and no over RS-232. Then have the person press **LOCAL**. **Ask:** "Does it move again now? Which function does it show, and is it still on autorange, with no `Man` lit?" **Expect:** the same settings as before, so DC volts and autorange.

## Part 2: first readings

7. No lead yet. `meter_configure(function="dc_volts", range=10)`. **Expect:** `stopped` is null, and the panel shows DC volts. Then put the leads on the battery and on the volts inputs of the side that the Front/Rear switch shows. `meter_read(mode="settled")`. **Expect:** 1.2 to 1.7 V. **Ask:** "What does the display show?"
8. `meter_configure(range=0.1)`, then `meter_read()`. **Expect:** `validity` is `overload`, and no value.
9. **Take the battery off.** `meter_configure(function="ohms_2w", range="auto")`. **Expect:** `stopped` is null, and the panel shows ohms. Then put the leads on the loose resistor, connected to nothing else. `meter_read(mode="settled")`. **Expect:** about its marked value.
10. `bench_release(instruments=["meter"])`. Have the person press **LOCAL**, then **Null** once, and wait until the display shows about 0. `meter_read()`. **Expect:** about 0, and a note that null is on, with about the resistor's value. **If it's refused** because null may be waiting for its first reading, write that down. Then `command_set(instrument="meter", command="CALC:STAT OFF")`, and `meter_read()` again. **Expect:** the resistor's value.
11. **Take the resistor off.** `meter_configure(function="diode")`, then `meter_read()` with the leads open. **Expect:** `overload`, and a note that it's open. Then the LED, connected to nothing else, with HI on its longer leg, and `meter_read()`. **Write down** its color and what came. Above about 1.2 V a good LED reads as open too. **Ask:** "Did it glow?"

## Part 3: current, from the battery through the resistor

**Only these three in one loop: the battery, the 1 kΩ resistor and the meter.** Never the battery straight on the amps jack: that's a short circuit.

12. Every lead off. `meter_configure(function="dc_current", range=0.01)`. **Expect:** `stopped` is null, a note that this may have opened the circuit in the amps jack, and DC current at the panel. **If the panel shows something else, stop.** Then one lead goes from the battery's plus through the resistor to **I**, and one from its minus to **LO**, on the side that the Front/Rear switch shows. `meter_read(mode="settled")`. **Expect:** about the battery's volts from step 7 divided by the resistor's ohms from step 9, so 1.5 mA with 1.5 V and 1 kΩ. <!-- untested: hp34401a-current -->
13. `meter_configure(range=3)`, then `meter_read()`. **Expect:** about the same, a little less exact. `meter_configure(range="auto")`, then `meter_read()`. **Expect:** as in step 12, on the 0.01 A range. Then `meter_configure(function="ac_current", range=1)`, and `meter_read()`. **Expect:** about 0, since a battery gives no AC. **Take both leads off, out of I first.** Then `meter_configure(function="dc_volts", range="auto")`.

## Part 4: the amps jack, only with a second meter

**Beamfind does nothing here.** It shows whether the amps jack really conducts to LO whatever the meter shows, which nobody has measured.

14. `bench_release(instruments=["meter"])`. Every lead off the 34401A, and **LOCAL**. Set the second meter to ohms, hold its leads together and write down what it shows. Then put them on the jack **I** and on **LO**, on the side that the Front/Rear switch shows. Have the person choose these at the 34401A's panel, one after the other, and write down the second meter's ohms for each: DC volts, AC volts, 2-wire ohms, and DC current on the 3 A range and on the 100 mA range. **About 0.1 or 5 Ω each time,** and a little more for the leads and fuses, would mean that the jack always conducts. In current the manual gives 0.1 Ω for 3 A and 5 Ω for 100 mA (p. 217). An open circuit is just as good a result. <!-- untested: hp34401a-amps-jack -->
15. Take the second meter's leads off, and then choose DC volts at the panel.

## Put it back, and the report

16. **Every lead is off.** `meter_configure(function="dc_volts", range="auto")`, then `bench_release(instruments=["meter"])`. The person waits with their own settings until step 25, which everybody does. The trigger is left at one immediate reading.
17. Fill in the form in [result.md](result.md) and call `bench_report`. If it names queries that are missing, do what its `next` says: they change no setting. **Don't give the link yet.**

## Part 5: an old answer, after the report

**Only over the adapter, with a program of the person's own, and only they run it.** Without one, or over RS-232, write "left out" and go on with part 6 or step 25. When a program asks the meter something and never reads the answer, that answer may come out in front of the next one (pp. 115 and 157). The driver guards against that, and nobody has seen it.

18. Every lead is still off. **Ask:** "Which function does the panel show?" The person's program connects to the meter through the adapter, sends `TRIG:DEL?`, reads nothing and closes its connection, without a device clear. **Ask:** "Has it sent the line, and is it closed again?" Then `command_query(instrument="meter", command="FUNC?")`. **Expect:** the name of that function in quotes, such as `"VOLT"` for DC volts, and not a number. If the call says that the adapter is in use, wait and repeat it. Then `bench_log(limit=50)`. That call begins with `SYSTem:VERSion?`, once or twice. **Write down word for word** its reply, any line `listened, nothing sent` after it with its reply, and the replies to the `SYSTem:ERRor?` that follow. An error -410 there is what the manual announces (p. 177), and the meter may beep. <!-- untested: hp34401a-old-reply -->
    - **If the answer was a number,** that's the old one, and the most useful result there is. The person doesn't send the report as it is, and says what happened.
    - **Otherwise** the person adds what step 18 showed to the issue, as a comment.
    - **Don't call `bench_report` again after this step.** The -410 is in the log now, and a report with an error can't confirm a model.

## Part 6: only over RS-232, after the report

Every lead is still off. These steps show what the manual leaves open, and what they show goes to the issue as a comment. **Don't call `bench_report` again after them.**

19. **The pause after a setting.** `meter_configure(function="ohms_2w", range=1e4, nplc=1, trigger="immediate")`, then `meter_configure(function="dc_volts", range="auto", nplc=10)`. **Expect:** `stopped` is null both times, with no error -410 and no beep. That error may mean that the meter lost a line because Beamfind's pause of 0.3 s is too short. If it comes, **write it down** with the lines around it in `bench_log(limit=50)`. <!-- untested: hp34401a-line-pause -->
20. **What a call sends.** `bench_release(instruments=["meter"])`, `meter_status()`, then `bench_log(limit=50)`. **Expect:** the call begins with `SYSTem:REMote`, once, and ends with `SYSTem:LOCal`.
21. **Its name in local.** `bench_restart()`, if they agree and nobody else needs the bench. It ends every session of Beamfind, so Claude Code may need `/mcp` afterwards. Once Beamfind is back, `bench_status()`. **Expect:** the meter is found, with its model and firmware. **Ask:** "Is `Rmt` lit?" **Expect:** no, since Beamfind has only sent `*IDN?`. Then `bench_log(limit=20)`. **Write down** whether `*IDN?` went out once or twice. <!-- untested: hp34401a-name-again -->
22. `meter_status()`, the first call after that. **Write down** any error it names. Opening the port can leave -101 or 511 to 513 in the meter, and those are left out of this one result, so `bench_log(limit=50)` may show one in the replies to `SYSTem:ERRor?`. **Write that down too.** <!-- untested: hp34401a-port-noise -->
23. **LOCAL while Beamfind keeps the meter, with nothing in the amps jack.** `meter_configure(function="dc_volts", range=10)`. **Ask:** "Is `Rmt` lit?" **Expect:** yes. This once *without* `bench_release`, have the person press **LOCAL**, then **Shift** and **DC V** for DC current. Then `bench_release(instruments=["meter"])`. **Expect:** the panel stays as it is: DC current, `Rmt` not lit, no beep, and the keys react. Beamfind sends `SYSTem:LOCal` here though the meter is in local already, and nobody has seen that this changes nothing. <!-- untested: hp34401a-panel-unasked --> The person chooses DC volts at the panel. Then `meter_status()`. **Expect:** DC volts.
24. **A meter that beeps.** `meter_configure(function="continuity")`. Then put a lead on HI and one on LO, on the side that the Front/Rear switch shows, and have the person hold their ends together. `meter_status()`, `meter_read()`, then `meter_read(mode="burst", count=5)`. **Expect:** each one comes, with less than 1 Ω or so. **Ask:** "Does it beep for each reading?" Then `bench_release(instruments=["meter"])`, so that the panel measures by itself and the tone sounds, and `meter_read()` once more while it does. **Expect:** it comes too. **If a call says that no answer came, write down** which one, and how long the tone was, by a clock or a recording: Beamfind waits only 0.3 s after a reading. <!-- untested: hp34401a-line-pause --> Take the leads off.

## At the very end

25. `meter_configure(function="dc_volts", range="auto", nplc=10)`, then `bench_release(instruments=["meter"])`, and the person presses **LOCAL** once more if `Rmt` is lit. **They put back the settings they wrote down, at the panel.** Only then does any lead go back where the bench file says it belongs. The link comes last, as [result.md](result.md) says.
