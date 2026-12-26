# Meter sheet for the HP 34401A

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the HP 34401A behind a VXI-11 adapter. Its driver was written from the manual, so **every step here is tried for the first time.** Pages are those of the *34401A User's Guide* (34401-90004, Edition 10).

**What it shows:** the meter gives its name as expected, an old answer is never taken for a new one, Beamfind's settings and readings are right, and in current Beamfind sends no setting and starts no measurement. The short version is parts 1 and 2, about 25 minutes. Parts 3 and 4 take about 20 minutes more. No step has an approval prompt.

**You need** two clip leads, a 1.5 V battery, a loose resistor of about 1 kΩ and an LED. Part 4 needs a second meter that measures ohms. Step 3 needs a program of your own that can send a line through the adapter. Without one, leave that step out.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function. Leads go on only once the right function is set and read back, and come off before the next one. Never have the Front/Rear switch moved with a signal on either side (p. iii).

**Before every step at the panel, call `bench_release(instruments=["meter"])`,** and then have the person press **LOCAL**, the key marked Shift. After a setting, Beamfind keeps the meter for three minutes. It would take a change at the panel for somebody taking the meter back, and refuse settings until the person approves `bench_reclaim`.

**The display stands still after each call,** until somebody presses LOCAL. That's expected. Ask what it shows all the same, and write down the answer.

**Never send anything to the adapter yourself,** from a shell or a script. Only the person runs the program in step 3.

## Before the first call

**Ask the person to check:**

- **No lead on the meter,** front and rear, and **nothing in the amps jack (I)** on either side. It probably conducts to LO in every function.
- **Nothing on VM Comp and Ext Trig at the back,** or nothing that a 5 V pulse could set off. Each measurement gives one at VM Comp (p. 83).
- **No other program uses the adapter,** but for step 3.
- **The panel is in DC volts,** not in current. If its keys don't react, press **LOCAL** first.
- **No math is on** (`Math` isn't lit, p. 4). Write down any setting that has to come back.

## Part 1: no lead on the meter

1. `bench_status()`, then `meter_status()`. **Expect:** the model and three firmware numbers, and the function, range and Front/Rear switch that the panel shows. **Ask:** "What does the panel show? Is `Rmt` lit?" **Write down** the firmware.
2. **The automatic delay.** `meter_configure(function="ohms_2w", range=100, nplc=10, trigger="immediate")`. **Expect:** `stopped` is null. Then `command_query(instrument="meter", command="TRIG:DEL:AUTO?")` and `command_query(instrument="meter", command="TRIG:DEL?")`. After that `meter_configure(range=1e7)`, and both questions again. **Write down** the four answers. By the manual the delay is 1.5 ms on the first range and 100 ms on the second (p. 81), which would read `+1.50000000E-03` and `+1.00000000E-01`. **Any answer is a result:** nobody has seen what the meter says while the delay is automatic.
3. **An old answer. Only with a program of the person's own,** and only they run it. It connects to the meter through the adapter, sends `TRIG:DEL?`, reads nothing and closes its connection, without a device clear. **Ask:** "Has it sent the line, and is it closed again?" Then `command_query(instrument="meter", command="RES:RANG?")`. **Expect:** the range, `+1.00000000E+07`, and not the delay. If the call says that the adapter is in use, wait and repeat it. Then `bench_log(limit=50)`. That call begins with `SYSTem:VERSion?`, once or twice. **Write down word for word** its reply, any line `listened, nothing sent` after it with its reply, and the replies to the `SYSTem:ERRor?` that follow. An error -410 there is what the manual announces (p. 177), and the meter may beep. That's what the driver guards against, and nobody has seen it. **If the answer was the delay, stop:** that's a wrong answer, and the most useful result there is. Without such a program, write "left out".
4. `meter_configure(function="dc_volts", range="auto", nplc=10)`, then `command_query(instrument="meter", command="FUNC?")`. **Expect:** `"VOLT"` or `"VOLT:DC"`. Then `meter_configure(function="ac_volts", range=750)`, and `command_query(instrument="meter", command="VOLT:AC:RANG?")`. **Expect:** `stopped` is null, and 750 or 1000. **Write down** both answers as they came. Then `meter_configure(range="auto")`.
5. The other functions, each with `meter_read()` after it: `meter_configure(function="ohms_4w", range="auto", nplc=10)`, `meter_configure(function="frequency", range="auto")` and `meter_configure(function="continuity")`. **Expect:** no useful number, since nothing is connected, but an overload in 4-wire ohms and continuity. **Ask, each time:** "Which function does the panel show?"
6. `meter_configure(function="dc_volts", nplc=100)`, then `meter_read()`. **Expect:** about 0 V. **Write down** `elapsed_s`: it should be about 4 s with 50 Hz mains, and a little less with 60 Hz. Then `meter_configure(nplc=10)`.
7. `bench_release(instruments=["meter"])`. **Ask:** "Does the display still stand still?" Then have the person press **LOCAL**. **Ask:** "Does it move again now? Which function does it show, and is it still on autorange, with no `Man` lit?" **Expect:** the same settings as before, so DC volts and autorange.

## Part 2: first readings

8. No lead yet. `meter_configure(function="dc_volts", range=10)`. **Expect:** `stopped` is null, and the panel shows DC volts. Then put the leads on the battery and on the volts inputs of the side that the Front/Rear switch shows. `meter_read(mode="settled")`. **Expect:** 1.2 to 1.7 V. **Ask:** "What does the display show?"
9. `meter_configure(range=0.1)`, then `meter_read()`. **Expect:** `validity` is `overload`, and no value.
10. **Take the battery off.** `meter_configure(function="ohms_2w", range="auto")`. **Expect:** `stopped` is null, and the panel shows ohms. Then put the leads on the loose resistor, connected to nothing else. `meter_read(mode="settled")`. **Expect:** about its marked value.
11. `bench_release(instruments=["meter"])`. Have the person press **LOCAL**, then **Null** once, and wait until the display shows about 0. `meter_read()`. **Expect:** about 0, and a note that null is on, with about the resistor's value. **If it's refused** because null may be waiting for its first reading, write that down. Then `command_set(instrument="meter", command="CALC:STAT OFF")`, and `meter_read()` again. **Expect:** the resistor's value.
12. **Take the resistor off.** `meter_configure(function="diode")`, then `meter_read()` with the leads open. **Expect:** `overload`, and a note that it's open. Then the LED, connected to nothing else, with HI on its longer leg, and `meter_read()`. **Write down** its color and what came. Above about 1.2 V a good LED reads as open too. **Ask:** "Did it glow?"

## Part 3: current, with nothing in the amps jack

13. Every lead off. `bench_release(instruments=["meter"])`. Have the person press **LOCAL** and choose DC current at the panel. `meter_status()`. **Expect:** DC current. Then `meter_configure(function="dc_volts")` and `meter_read()`. **Expect:** both are **Refused**, and the panel still shows DC current. **If not, stop.**
14. The same with AC current, `bench_release` and **LOCAL** first. Then `bench_release` again, and have the person press **LOCAL** and choose DC volts at the panel. `meter_status()`. **Expect:** DC volts.

## Part 4: the amps jack, only with a second meter

**Beamfind does nothing here.** It shows whether the amps jack really conducts to LO whatever the meter shows, which nobody has measured.

15. `bench_release(instruments=["meter"])`. Every lead off the 34401A, and **LOCAL**. Set the second meter to ohms, hold its leads together and write down what it shows. Then put them on the jack **I** and on **LO**, on the side that the Front/Rear switch shows. Have the person choose these at the 34401A's panel, one after the other, and write down the second meter's ohms for each: DC volts, AC volts, 2-wire ohms, and DC current on the 3 A range and on the 100 mA range. **About 0.1 or 5 Ω each time,** and a little more for the leads and fuses, would mean that the jack always conducts. In current the manual gives 0.1 Ω for 3 A and 5 Ω for 100 mA (p. 217). An open circuit is just as good a result.
16. Take the second meter's leads off, and then choose DC volts at the panel.

## Put it back

Every lead is off, or where the bench file says it belongs. `bench_release(instruments=["meter"])`. The person presses **LOCAL** and puts back the settings they wrote down, at the panel. The trigger is left at one immediate reading. Then fill in the form in [result.md](result.md) and call `bench_report`. **After step 3 it may say `INCOMPLETE` because an error came back:** that's the -410 which that step causes. Say so in the result, and a person reads it. If the report names queries that are missing, do what its `next` says: they change nothing.
