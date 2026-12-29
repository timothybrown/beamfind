# Meter sheet for the HP 3478A

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** the HP 3478A behind a VXI-11 adapter. Its driver was written from the manuals, and **nobody has tried it on a real one yet.** Pages are those of its *Operator's Manual* (03478-90000). The steps call the meter `dmm`: use the name in the bench file.

**What it shows:** the meter tells its settings while it waits in hold, which every ordered reading relies on, each reading is a new one with the right unit, and the panel comes back. The short version is parts 1 and 2, about 15 minutes. Part 3 takes about 15 more. No step has an approval prompt: Beamfind sends the meter nothing but settings and questions.

**You need** two clip leads, a 1.5 V cell, a 9 V battery and a loose resistor of about 1 kΩ. For step 13 a second meter with ohms, if you have one.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it.

## Rules for Claude

- **Nothing goes in the A terminal before step 13.** It probably conducts to LO in every function.
- Make one call at a time, and ask the question before you go on. Write down what the person says, even if it isn't what you expect.
- **Copy replies from `bench_log(limit=50)` as they stand there,** escapes such as `\r` or `\u0001` included. A reply to `B` is five bytes: give each as two hex digits, so that `-` is `2D`. An entry `listened, nothing sent` is a reading.

## Before the first call

**Ask the person to check:**

- No other program is using the adapter, and nobody needs the settings of the meter.
- **The CAL ENABLE switch at the front is off.** Its slot upright is on (p. 10). It protects the calibration, and stays off for the whole sheet.
- **LOCAL is always pressed without the blue SHIFT key.** After SHIFT it begins a calibration.
- The display doesn't say UNCALIBRATED when the meter is switched on. If it does, its readings may be wrong (p. 13). The sheet is still useful.
- The Front/Rear switch is out, for the front terminals. The A terminal is empty.
- The two leads are on INPUT HI and LO, and hold nothing.

## Part 1: does it answer?

1. `dmm_status()`. **Expect:** DC volts, automatic range, 5.5 digits, autozero on, trigger internal, front terminals. Then `bench_log(limit=50)`. **Write down** the reply to `B` in hex. <!-- untested: hp3478a-status-form --> <!-- untested: hp3478a-listen-first -->
2. **Does it answer in hold?** <!-- untested: hp3478a-b-in-hold --> The leads touch each other. `dmm_measure(function="dc_volts", range=3)`. **Expect:** about 0 V, and `stopped` is null. Then `bench_log(limit=50)`, and **write down** everything from the message that begins with `T4` to the one with `T1`. **If the call ends with a lost reply after `T4`, that's the most useful thing this sheet can find: say so first of all in the result.** Have the person press **LOCAL**, then **INT TRIG**, and go on with step 5, leaving out every step with `dmm_measure`.
3. **Ask:** "Is REM on in the display? Does the display go on by itself?" The person presses **LOCAL**, then the keys for AC volts and DC volts. **Ask:** "Did REM go off, and did the keys work?" <!-- untested: hp3478a-panel -->

## Part 2: is each reading new, and in the right unit?

4. The leads on the cell. `dmm_measure(function="dc_volts", range="auto", count=5)`. **Expect:** what the display shows, in V. Write down the values and `elapsed_s`.
5. **Does an old value come?** <!-- untested: hp3478a-first-dropped --> Wait a minute without a call. The person changes the cell for the battery, waits until the display shows it, and says "now". At once `dmm_read()`. **Expect:** the battery's voltage. The same back to the cell, three changes in all. After each, look in `bench_log(limit=50)`, and **write down** the first reading after `B`, which Beamfind threw away, and the one it gave. **Ask:** "Does the display go on by itself?"
6. The same three changes with `dmm_measure(function="dc_volts")`. **Expect:** only the new voltage.
7. The battery on. `dmm_measure(range=3, digits=5.5)`, then with `digits=4.5` and `digits=3.5`. **Expect:** `validity` is `overload` each time, and no value. **Write down** the three replies from the log. <!-- untested: hp3478a-overload -->
8. The person presses **LOCAL**, then **SGL TRIG**. `dmm_read()`. **Expect:** an error that says to press LOCAL and INT TRIG. Then `dmm_measure(function="dc_volts", range="auto", digits=5.5)`. **Expect:** the battery's voltage. **Ask:** "Does it measure by itself again?"
9. The leads touch each other. `dmm_measure(function="ac_volts", range=300)`, then `dmm_measure(range="auto")`. **Expect:** close to 0 V. **Write down** `elapsed_s` of both. <!-- untested: hp3478a-times -->
10. **Does each setting take?** The leads hold nothing. `dmm_measure(count=0)` with each of these functions and ranges: `dc_volts` with 0.03 and 300, `ac_volts` with 0.3 and 300, `ohms_2w` with 30 and 3e7, `ohms_4w` with 30 and 3e7, `dc_current` with 0.3 and 3, `ac_current` with 0.3 and 3. **Expect:** `stopped` is null each time. For three of them, **ask** whether the display shows that function.

## Part 3: ohms, the rear, current and a power cycle (15 minutes)

11. The leads on the resistor, connected to nothing else. `dmm_measure(function="ohms_2w")`. **Expect:** about its marked value, in ohms. Then one lead off: the same call. **Expect:** an overload.
12. The leads touch each other. `dmm_measure(function="dc_volts")`. **Expect:** `terminals` is `front`. The person presses the Front/Rear switch in, with nothing at the rear. The same call again. **Expect:** `terminals` is `rear`, and a note that says so.
13. **Current.** The switch is still at the rear, and the A terminal empty. `dmm_measure(function="dc_current")`. **Expect:** no reading, and the reason. **Write down** the reading in the log all the same. <!-- untested: hp3478a-rear-current --> The switch goes out again. **If there's a second meter with ohms:** `dmm_measure(function="dc_volts")`, and the second meter between A and LO. **Write down** what it shows. <!-- untested: hp3478a-a-terminal --> Then it comes off.
14. **Current, from the cell through the resistor.** **Only these three in one loop: the cell, the resistor and the meter.** Never the cell straight on A and LO: that's a short circuit. **Every lead comes off the meter first.** `dmm_measure(function="dc_current", range=0.3)`. **Expect:** about 0 A. Then one lead goes from the cell's plus through the resistor to A, and one from its minus to LO. The same call again. **Expect:** about the cell's volts divided by the resistor's ohms. Then `dmm_measure(function="dc_current", range=3)`. **Expect:** about the same, with fewer digits. **Take both leads off.**
15. The person switches the meter off, waits 10 seconds, and switches it on. Once the display counts, `dmm_status()`. **Expect:** an answer, and the settings of step 1.

## Put it back

Every lead is off, or where the bench file says it belongs. The person presses **LOCAL** and sets the panel as they want it. Then fill in the form in [result.md](result.md) and call `bench_report`. Put the hex of steps 1 and 2 and the replies of steps 5, 7 and 13 into it: the report by itself doesn't have them.

## Faults, after the report

Start `dmm_measure(function="dc_volts", count=100)` and pull the adapter's network or USB cable in the middle. **Expect:** an error or a partial result that says why, and what to press. Plug it in, wait 10 s, and `dmm_measure(function="dc_volts")`. **Expect:** a reading, with no other step needed. This part gets no report of its own: add what it showed to the issue, as a comment.
