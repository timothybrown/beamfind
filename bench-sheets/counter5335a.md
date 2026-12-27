# Counter sheet for the HP 5335A

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** the HP 5335A with Option 040, behind a VXI-11 adapter. Its driver was written from the manual, and tried on one (2026-12-26). **New are** the faults, the count by the MANUAL key (step 17), and most of what the person sees at the panel. Pages are those of its *Operating and Service Manual* (05335-90021). The steps call it `counter`: use the name in the bench file.

**What it shows:** its readings match the display, the settings arrive, and silence is explained. It takes about 30 minutes. No step on the counter has an approval prompt.

**You need** a generator, a BNC cable, and nothing on input B at first. If Beamfind controls the generator, its turn-on has a prompt of its own, which you answer in Claude Code, never in the chat.

## How to stop

**Say "stop," and take the cable off the input.** The counter has no output, and `bench_safe()` skips it.

## Rules for Claude

Make one call at a time, and ask the question before you go on. Write down what the person says, even if it isn't what you expect. Always give the real `max_v`.

## Before the first call

Ask the person to:

- check that no other program is using the adapter;
- switch the counter off and on, and read `HP-IB Addr` on its display. **Write down** whether there's a point after `Addr`: without one it's firmware 1.0, with one 1.1. The number has to be the one in the bench file's `link`;
- check the INPUT section: a FILTER key at each end of the upper row, and a light in every key (p. 3-6). Without them stop here;
- set the generator to a sine of 1 MHz, 1 V peak to peak, 0 V offset, with its load set to high impedance, and connect it to input A.

## Part 1: only listening

1. `counter_status()`. **Expect:** the adapter's serial number as in the bench file, and `lock` unknown.
2. `counter_read()`. **Expect:** the number on the display, in Hz. **Ask:** "Is the REMOTE light off?"
3. Generator to 2 MHz, and at once `counter_read()`. **Expect:** 2 MHz. If it's something between, read again.
4. Generator off. `counter_read()`. **Expect:** after 15 s an error that explains the TRIGGER light. Generator on again and `counter_read()`. **Expect:** a reading.

## Part 2: settings

After each step ask: "Does the display show an error? Does it still count?"

5. Generator to 1 MHz. `counter_measure(max_v=1)`. **Expect:** three readings of 1 MHz. **Ask:** "Is the REMOTE light on?"
6. Have the person press **LOCAL**. **Ask:** "Is the panel free again, and does the gate knob work?"
7. Have the person choose an offset, MEAN and a slow gate at the panel. `counter_measure(max_v=1)`. **Expect:** 1 MHz again.
8. Generator offset to +0.5 V. `counter_measure(max_v=1, function="trigger_levels")`. **Expect:** about +0.5 V for A. Then the same with `trigger=0.3`. **Expect:** about +0.3 V. This shows that the inputs obey. Then the offset back to 0 V.
9. `counter_measure(max_v=1, function="period")`. **Expect:** 1 µs.
10. `counter_measure(max_v=1, function="total", gate_s=1)`. **Expect:** three totals within 2.5 % of 1,000,000 (p. 3-31). Then with `gate_s=0.01`. **Write down** all of them.

## Part 3: the inputs

11. `counter_measure(max_v=1, impedance="50ohm", count=20)`. **Ask, while it runs:** "Is the 50 ohm light of input A on?" And afterwards: "Is it off?"
12. One call each with `coupling="AC"`, `slope="-"`, `attenuator="x10"` together with `trigger=0`, since 1 V peak to peak is too little for auto trigger at ×10, and `lowpass=true` with the generator at 10 kHz. **Ask:** "Did the right light come on?" **Expect:** the generator's frequency each time.
13. Cable to input B, nothing on A. `counter_measure(max_v=1, input="B", trigger=0)`. **Expect:** the generator's frequency. Then without `trigger`. **Expect:** an error that says to give the level in volts.
14. Cable to A again. `counter_measure(max_v=1, trigger=3)`. **Expect:** an error that explains silence. **Ask:** "Is the TRIGGER light off?" Then `counter_measure(max_v=1)`. **Expect:** a reading.
15. Generator off. `counter_measure(max_v=1, function="total")`. **Expect:** an error with firmware 1.0, and totals of 0 with 1.1. Generator on again.
16. One call each with `gate_s` 0.01, 0.1 and 1, and `count=10`. **Write down** `elapsed_s` and the spread.

17. Generator to 10 Hz. Have the person press **LOCAL**, **TOT A**, **SINGLE** and **RESET**, then **MANUAL**, and **MANUAL** again after 60 s by a clock. **Write down** the total on the display: about 600. Then **RESET** and **MANUAL** again, and `counter_read()` while it counts. **Write down** what comes and when: a count still going has no unit (p. 3-17). Then generator to 1 kHz and the same once more, with the person pressing **MANUAL** while the call waits. **Expect:** the total, in counts. <!-- untested: hp5335a-manual-count -->

## Put it back

Cable off, and the counter as the person wants it. Then fill in the form in [result.md](result.md) and call `bench_report`. It will say that the report can't confirm the model by itself: a person reads this one.

## Faults, after the report

With `impedance="50ohm"` and `count=50` running, pull the adapter's network or USB cable. **Expect:** a partial result or an error that says 50 ohms may still be on. **Ask:** "Is the 50 ohm light on?" Then plug it in, wait 10 s, and `counter_measure(max_v=1)`. **Expect:** a reading, and the light off.
