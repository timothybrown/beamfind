# Meter sheet for the HP 3457A

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** the HP 3457A behind a VXI-11 adapter. Its driver was written from the manual, and **nobody has tried it on a real one yet.** Pages are those of its *Operating Manual* (03457-90003). The steps call the meter `dmm`: use the name in the bench file.

**What it shows:** each request starts a new measurement, each reading has the right unit, and the panel comes back. The short version is parts 1 and 2, about 20 minutes. Part 3 takes about 15 more. No step has an approval prompt: Beamfind sends the meter nothing but settings and questions.

**You need** two clip leads, a 1.5 V cell, a 9 V battery and a loose resistor of about 1 kΩ.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it.

## Rules for Claude

- Make one call at a time, and ask the question before you go on. Write down what the person says, even if it isn't what you expect.
- **Copy replies from `bench_log(limit=50)` as they stand there,** escapes such as `\r` included. An entry `listened, nothing sent` is a reading.

## Before the first call

**Ask the person to check:**

- **The meter's calibration is saved,** with a program made for that, and that program is closed. It can't run beside Beamfind.
- No other program is using the adapter, and nobody needs the settings of the meter.
- The two leads are on INPUT HI and LO at the front, and hold nothing. The current terminal is empty.

## Part 1: does it answer?

1. `dmm_status()`. **Expect:** 10 line periods, autozero on, no math, trigger auto, front terminals, no card. Then `bench_log(limit=50)`. **Write down** the reply to `ID?` and to every other question. <!-- untested: hp3457a-answers --> <!-- untested: hp3457a-end -->
2. The leads touch each other. `dmm_measure(function="dc_volts", range=3)`. **Expect:** about 0 V, and `stopped` is null. Then `bench_log(limit=60)`, and **write down** everything from `TRIG HOLD` to the last `TRIG?`. **If it ends with an error, that's the most useful thing this sheet can find: say so first of all in the result.** <!-- untested: hp3457a-request-starts -->
3. **Ask:** "Does the display go on by itself?" The person presses **LOCAL**, then the keys for AC volts and DC volts. **Ask:** "Did the keys work?"

## Part 2: is each reading new, and in the right unit?

4. The leads on the cell. `dmm_measure(function="dc_volts", count=5)`. **Expect:** what the display shows, in V. Write down the values and `elapsed_s`.
5. **Does an old value come?** <!-- untested: hp3457a-request-starts --> Wait a minute without a call. The person changes the cell for the battery, waits until the display shows it, and says "now". At once `dmm_measure(function="dc_volts")`. **Expect:** the battery's voltage. The same back to the cell, three changes in all. Then the same three changes with `dmm_read()`. **Expect:** the new voltage, with no unit.
6. The battery on. `dmm_measure(function="dc_volts", range=3)`. **Expect:** `validity` is `overload`, and no value. Then `range="auto"`. **Expect:** the battery's voltage, and `range` is 30. <!-- untested: hp3457a-range-of-last --> **Write down** both replies from the log.
7. **How long does it take?** <!-- untested: hp3457a-times --> The leads touch each other. `dmm_measure(function="dc_volts", line_periods=100)`, `dmm_measure(function="ac_volts")` and `dmm_measure(function="ac_volts", line_periods=100, range=300)`. **Write down** `elapsed_s` of each.
   **Do its readings take the place of its answers?** <!-- untested: hp3457a-answers-replaced --> The leads on the cell. `dmm_measure(function="dc_volts", line_periods=0.1)`, then `dmm_measure(function="dc_volts")`, `dmm_read()` and `dmm_status()`. **Expect:** the cell's voltage from the first two. The last two may say that the meter measures too fast. **Write down** what they said, and copy every reply from the log. Then `dmm_measure(function="dc_volts", line_periods=10)`.
8. **Does each setting take?** The leads hold nothing. `dmm_measure(count=0)` with each of these functions and ranges: `dc_volts` with 0.03 and 300, `ac_volts` with 0.03 and 300, `ac_dc_volts` with 3, `ohms_2w` with 30 and 3e9, `ohms_4w` with 30, `dc_current` with 0.0003 and 1.5, `ac_current` with 0.03 and 1, `ac_dc_current` with 0.3, `frequency` with 3. **Expect:** `stopped` is null each time. **Write down** what `RANGE?` answered for 3e9 and for 1.5. For three of them, **ask** whether the display shows that function.
9. **Its memory.** <!-- untested: hp3457a-memory-empty --> The person presses **LOCAL**, and chooses MEM FIFO at the panel. After ten seconds: `dmm_read()`. **Expect:** an error that says how many readings are stored. Then `dmm_measure(function="dc_volts")`, and `dmm_status()`. **Expect:** a reading, and `stored_readings` isn't 0.

## Part 3: ohms, math, current and a power cycle (15 minutes)

10. The leads on the resistor, connected to nothing else. `dmm_measure(function="ohms_2w")`. **Expect:** about its marked value, in ohms. Then one lead off: the same call. **Expect:** an overload.
11. **Math.** The leads on the resistor. The person presses **LOCAL**, and switches the NULL math on at the panel. `dmm_measure(function="ohms_2w")`. **Expect:** the resistor's value, and a note that says NULL was switched off.
12. **Current, from the cell through the resistor.** **Only these three in one loop: the cell, the resistor and the meter.** Never the cell straight on I and LO: that's a short circuit. **Every lead comes off the meter first.** `dmm_measure(function="dc_current", range=0.03)`. **Expect:** about 0 A. Then one lead goes from the cell's plus through the resistor to I, and one from its minus to LO. The same call again. **Expect:** about the cell's volts divided by the resistor's ohms. **Does its path open in another function?** <!-- untested: hp3457a-current-path --> `dmm_measure(function="dc_volts")`, then a second meter across the resistor, if there's one. **Write down** whether it still has a voltage. **Take both leads off.**
13. The person switches the meter off, waits 10 seconds, and switches it on. Once the display counts, `dmm_status()`. **Expect:** an answer, and the settings of step 1. **Write down** any note about its calibration. <!-- untested: hp3457a-calibration-bits -->

## Put it back

Every lead is off, or where the bench file says it belongs. The person presses **LOCAL** and sets the panel as they want it. Then fill in the form in [result.md](result.md) and call `bench_report`. Put the replies of steps 1, 2, 6 and 8 into it: the report by itself doesn't have them.

## Faults, after the report

Start `dmm_measure(function="dc_volts", count=50)` and pull the adapter's network or USB cable in the middle. **Expect:** an error or a partial result that says why, and what to press. Plug it in, wait 30 s, and `dmm_measure(function="dc_volts")`. **Expect:** a reading, with no other step needed. This part gets no report of its own: add what it showed to the issue, as a comment.
