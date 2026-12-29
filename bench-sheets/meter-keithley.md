# Meter sheet for the Keithley 197, 175, 195 and 195A

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Keithley 197, 197A, 175 or 175A with its IEEE-488 interface, or a 195 or 195A, behind a VXI-11 adapter. Their drivers were written from Keithley's manuals. **One 197A has done them** (2026-12-27), all but step 8 and `range=2e6` in step 10, with a supply and a generator in place of the cell and the battery. On a 175, 195 or 195A every step is tried for the first time. Where the two groups differ, the step says **197** for the first four and **195A** for the last two. The steps call the meter `dmm`: use the name in the bench file. If you have one of each, run the sheet once for each, with a report of its own.

**What it shows:** the meter says who it is as its manual has it, its keys work while Beamfind uses it, and each reading that Beamfind orders is a new one, in current too. The short version is parts 1 and 2, about 15 minutes. Part 3 takes about 15 more. No step has an approval prompt: Beamfind sends the meter nothing but settings.

**You need** two clip leads, a 1.5 V cell, a 9 V battery and a loose resistor of about 1 kΩ.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it.

## Rules for Claude

- **Nothing goes in a jack for current before step 14.** On a 197A the red input jack takes current too, so every lead comes off before **A** is pressed.
- Make one call at a time, and ask the question before you go on. Write down what the person says, even if it isn't what you expect.
- **Copy replies from `bench_log(limit=50)` as they stand there,** escapes such as `\r` or `\u0001` included. Where a step asks for hex, give each byte with two digits: `1970` is `31 39 37 30`, and `ÿ` is `FF`. Beamfind has taken off the line feed at the end. An entry `listened, nothing sent` is a reading.

## Before the first call

**Ask the person to check:**

- **No other program is using the adapter,** and nobody needs the settings of the meter.
- **197:** it runs on line power. The CALIBRATION switch at the back is on DISABLED. At its panel **V** is pressed, **AC/DC** is out and **AUTO** is in, and REL and dB are off. If REL is on and its key does nothing, `dmm_measure(rel=false)` ends it. The jack for 10 A is empty.
- **195A:** the AMPS jack is empty, front and rear. The INPUTS switch at the back is on the jacks in use. VOLTS and AUTO are lit, and AC, ZERO, FILTER and TRIG aren't. The decimal point flashes.
- The two leads are on the volts input and LO, and hold nothing.

## Part 1: who it is, and its keys

1. `dmm_status()`. **Expect:** the model, DC volts, the range in use (on a 195A perhaps auto), REL or ZERO off. <!-- untested: keithley195-auto-digit --> Then `bench_log(limit=50)`. **Write down** the reply to the last `U0X`, as text and as hex. **Expect:** on a 197 `197`, ten digits, a colon and `\r`. On a 175 `175`, nine digits, a colon and `\r`. On a 195A `195A` or `195`, a space, 18 characters and `\r`. Say which of those 18 aren't digits, and where they stand. <!-- untested: keithley195-word -->
2. `dmm_status()` nine more times. **Expect:** an answer each time, and the same one. Write down any that isn't. <!-- untested: keithley-lf-after-x -->
3. **Do the keys still work?** <!-- untested: keithley-remote-keys --> **Ask:** "Is RMT or REMOTE on now?" Then the person presses, with `dmm_status()` after each: **REL** (on a 195A **ZERO**), the same again, **dB** twice on a 197, a range button, **AUTO**, the button for ohms, and **V** or VOLTS. **Expect:** the status shows each, but AUTO only as the range in use. On our 197A the REL and dB keys did nothing. **Write down** which keys did nothing. If none works, have them switch the meter off and on and set it as above, and write down whether that helped. Then do the panel's part of each later step right after switching it on.

## Part 2: is each reading a new one?

On a 195A, `dmm_measure` needs `function="dc_volts"` in every step of this part.

4. The leads on the cell. `dmm_read(count=5)`. **Expect:** what the display shows, with V. Write down the five values and `elapsed_s`.
5. **Does an old value come first?** <!-- untested: keithley-read-may-be-old --> Wait a minute without a call. The person changes the cell for the battery, waits until the display shows it, and says "now". At once `dmm_read(count=3)`. **Expect:** the battery's voltage. Then the same back to the cell, three changes in all. **Write down** all nine values in their order. **If the first of three is the voltage from before, that's one of the most useful things this sheet can find.**
6. The same three changes with `dmm_measure(count=2)`. **Expect:** only the new voltage. After each, find the last message that ends in `G0X`, on a 195A in `G4X` or `G4T0X`, in `bench_log(limit=50)`, and **write down** the first reading after it. Beamfind throws that one away. Is it the old voltage or the new one? <!-- untested: keithley-first-after-t1 --> **Ask each time:** "Does the display go on by itself?" On a 195A: "Does the decimal point flash?" If an old voltage comes as a result, **say so first of all in the result.**
7. The battery on. `dmm_measure(range=2)`. **Expect:** `validity` is `overload`, and no value. **Write down** the reply that begins with `O`. <!-- untested: keithley-overflow --> **On a 195A,** do this five times, and have the person switch the meter off and on before each, since only the first call after that sends `T0`. After each, ask "Does the decimal point still flash?" and call `dmm_status()`. **Write down** each time that it doesn't answer. <!-- untested: keithley195-overload-freeze -->
8. The leads touch each other, without the battery. `dmm_measure(range="auto")`. **Expect:** about 0 V. The battery on, and at once `dmm_measure(range="auto")`. **Expect:** its voltage, and no overload. Three times. <!-- untested: keithley-auto-overload -->
9. The cell on. `dmm_measure(rel=true, count=3)`. **Expect:** three times about 0, each with a note that it's relative. The battery on, `dmm_measure()`. **Expect:** the battery's voltage less the cell's. `dmm_measure(rel=false)`. **Expect:** the battery's voltage. **Write down** all five values, and the first two readings in the log after the message `Z1X`. <!-- untested: keithley-rel-baseline -->

## Part 3: ohms, current and a power cycle (15 minutes)

10. The leads off the battery, and on the resistor, connected to nothing else. On a 197 the person presses the button for ohms, then `dmm_measure()`. On a 195A `dmm_measure(function="ohms")`. **Expect:** about its marked value. If you have resistors of 1 MΩ and 10 MΩ, `dmm_measure(range=2e6)` with each on a 197, and **write down** the fifth character of the last reply to `U0X`. In AUTO it was 5 and 6. Then `dmm_measure(range="auto")`. <!-- untested: keithley197-megohms -->
11. **Only on a 195A,** the leads still on the resistor: `dmm_measure(function="dc_volts")` and `dmm_measure(function="ohms")` in turn, five times each. **Expect:** about 0 V, and the resistor's value to the last digits but one. **Write down** all ten, and for each the first reading after the message that ends in `G4X` in the log. <!-- untested: keithley195-function-wait -->
12. **Only on a 195A,** the resistor off: `dmm_measure(function="dc_volts", filter=true)` on the cell. Then change to the battery, wait until the display shows it, and `dmm_measure(function="dc_volts", filter=true, count=3)`. **Expect:** three times the battery's voltage. **Write down** the values and `elapsed_s`. <!-- untested: keithley195-filter -->
13. **Only on a 195A,** the leads touching each other: `dmm_measure(function="ac_volts")`. **Expect:** close to 0 V, and the AC light on. Without the Model 1950 option it's refused. **Ask:** "What does the display show?" <!-- untested: keithley195-no-option --> Then `dmm_measure(function="dc_volts")`.
14. **Current, from the cell through the resistor.** <!-- untested: keithley197-amps --> <!-- untested: keithley195-current --> **Only these three in one loop: the cell, the resistor and the meter.** Never the cell straight on a jack for current: that's a short circuit. **Every lead comes off the meter first.** On a 197 the person presses **A**, chooses DC and the 20 mA range, and then `dmm_measure()`. On a 195A `dmm_measure(function="dc_current", range=0.02)`. **Expect:** about 0 A, with nothing connected, and on a 195A a note that this may have opened the circuit in the amps jack. **Ask:** "Does the panel show amps?" **If not, stop.** Without the Model 1950 option a 195A gives a refusal that names it: go on with step 15. Then one lead goes from the cell's plus through the resistor to the jack for current, which on a 197A is the red one, and one from its minus to LO. The same call again. **Expect:** about the cell's volts divided by the resistor's ohms. On a 197 also `dmm_measure(rel=true)`, then `dmm_measure(rel=false)`. **Expect:** about 0, then the same as before. On a 195A `dmm_measure(function="dc_current", range=2)` and `dmm_measure(function="dc_current")`. **Expect:** about the same each time. **Take both leads off.** Then **V** at the panel of a 197, or `dmm_measure(function="dc_volts")`.
15. The person switches the meter off, waits 10 seconds, and switches it on. Once the display counts, `dmm_status()`. **Expect:** an answer, and DC volts. Write down the range that it starts in. **Ask:** "Was RMT or REMOTE off before this call?"

## Put it back

Every lead is off, or where the bench file says it belongs, and the person sets the panel as they want it. Then fill in the form in [result.md](result.md) and call `bench_report`. Put the hex of step 1 and the readings of steps 5, 6 and 9 into it: the report by itself doesn't have them.
