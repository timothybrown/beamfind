# Meter sheet for the HP 3456A

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** the HP 3456A behind a VXI-11 adapter. Its driver was written from the manual. **One has been through steps 1 to 18** (2026-12-28), and all of them passed. Still open are AC volts and high values (step 20) and the faults at the end. Pages are those of its *Operating and Service Manual* (03456-90006). The steps call the meter `dvm`: use the name in the bench file.

**What it shows:** Beamfind finds the right adapter, its readings match the display, "fresh" really is fresh, and the panel stays free. Then, that a reading it orders has the right unit and is new. It takes about 30 minutes. No step has an approval prompt: in part 1 Beamfind sends this meter nothing, and in part 2 only settings.

**You need** clip leads, a battery of a few volts, and a resistor of about 1 kΩ or 10 kΩ whose value you know. For 10 kΩ use `range=1e4` in step 15. For 0 V, take the leads off the battery first, then touch them to each other. If you use a supply that Beamfind controls, its turn-on has a prompt of its own, which you answer in Claude Code, never in the chat.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it.

## Rules for Claude

Make one call at a time, and ask the question before you go on. A reading has no unit: ask what the panel shows, and never fill one in. Write down what the person says, even if it isn't what you expect.

## Before the first call

Ask the person to check that no other program is using the adapter, and to press **LOCAL**, then **RESET** on the meter. While its REMOTE light is on, no other key works (p. 3-19). RESET gives DC volts, autorange and the internal trigger (p. 3-1). For about a second the display then shows `Add`, the meter's address and a 0, such as `Add 001 0` (p. 3-3). The address has to be the one in the bench file's `link`. A 1 at the end means Talk-Only, which has to be off.

## Part 1: readings without a unit

1. `dvm_status()`. **Expect:** the adapter's serial number as in the bench file, and `lock` unknown.
2. Put a steady voltage on the input. `dvm_read()`. **Expect:** the number on the display, and "No unit". **Ask:** "What does the display show? **Is the REMOTE light off?**"
3. `dvm_status()`. **Expect:** `lock` is `taken` or `none`. Write down which.
4. Wait a minute. Change to the other voltage, wait until the display shows it, and at once `dvm_read()`. **Expect:** the new value, not the old one. Do this three times.
5. Wait a minute. Change it again, wait for the display, and at once `dvm_read(mode="latest")`. **Write down** whether that's the old value or the new one. Either is right.
6. `dvm_read(mode="burst", count=10)`. **Expect:** ten readings. **Write down** `elapsed_s` and how many of the ten differ. **Ask:** "Do the keys on the panel still work while it reads?"
7. Have the person press **HOLD**. `dvm_read()`. **Expect:** an error after 10 to 20 s that names Hold and **INT**. Then **INT**, and `dvm_read()` again. **Expect:** a reading.
8. Have the person choose the 100 mV range, with more than 0.2 V on the input. `dvm_read()`. **Expect:** `validity` is `overload`, and no value. Then **AUTO** again.
9. Leads off. Have the person choose 2-wire ohms and put a known resistor on the input, connected to nothing else. `dvm_read()`. **Write down** the number and the resistor's value. The reading is in ohms (p. 3-15).

## Part 2: readings that Beamfind orders

**This overwrites what's set at the panel.** The meter then stays in the function, range and speed of the last call. After each step, ask: "Does the display show an E and a number?" That's an error (p. 3-4), and Beamfind can't see it.

10. **Leads off everything, and touching each other:** the meter is still in ohms from step 9. `dvm_measure(function="dc_volts", range=10)`. **Expect:** about 0 V. **Ask:** "Is the REMOTE light on now? Do the function, range and trigger lights show DC volts, not autorange, and INT?" Go on only if it shows DC volts. Then leads on the battery, and the same call again. **Expect:** the number on the display, in V. Then `bench_log(limit=50)`, and **copy** the lines that begin with `T4` and `T1` into the result: the report itself can't show them.
11. Have the person press **LOCAL**. **Ask:** "Is the REMOTE light off, and do the keys work again?"
12. Change to the other voltage and at once `dvm_measure(function="dc_volts")`. **Expect:** the new value. Do this three times, once with `speed=100`.
13. Leads off the battery, and on the resistor, connected to nothing else. Have the person press **LOCAL** and choose 2-wire ohms. Wait a minute, then `dvm_measure(function="dc_volts", speed=100)`, and 5 s later `dvm_measure(function="ohms_2w")`. **Expect:** about 0 V, and not the resistor's value, then the resistor's value, and not 0.
14. **Write down** that last value. **Is it the resistor's, in ohms?**
15. `dvm_measure(function="ohms_2w", range=1e3, count=10)`. **Expect:** ten readings. **Write down** `elapsed_s`. It should be about 15 s. Then take the leads off the resistor and keep them apart: `dvm_measure(function="ohms_2w")`, and once more with `range=1e4`. **Expect:** an overload, both times.
16. Leads off, and touching each other. If a supply is in use, turn its output off. Have the person press **LOCAL**, then **HOLD**. `dvm_read(mode="latest")` until it says that no reading comes. `bench_release(instruments=["dvm"])`, then `bench_restart()` if they agree, and at once `dvm_measure(function="dc_volts")`. **Expect:** about 0 V, after some 7 s, and `SW1` in `bench_log(limit=50)`. That tries the question for a meter in Hold.
17. `dvm_read()`. **Expect:** a reading with "No unit": the meter measures by itself again.
18. **Leads off everything.** Join HI and LO on the front terminals. Nothing should be on the rear ones, or only a cable that's open at its other end. With the FRONT/REAR switch at front, `dvm_measure(function="dc_volts", range=10)`. **Expect:** `terminals` is `front`, and about 0 V. Have the person set the switch to rear, and call again. **Expect:** `terminals` is `rear`, and a note that it moved from front to rear. Then `dvm_status()`. **Expect:** `rear`. Then the switch back as it was.
19. **If you have Kelvin clips or two more leads:** all four on the resistor, connected to nothing else. `dvm_measure(function="ohms_4w")`. **Expect:** the resistor's value, as on the display.
20. **If you have a generator or a supply:** leads off the resistor and onto the generator, at 1 V rms and 1 kHz. `dvm_measure(function="ac_volts")` and `dvm_measure(function="ac_dc_volts")`. Then leads on the supply, at 15 to 30 V DC. `dvm_measure(function="dc_volts")`. **Expect:** the number on the display each time, and what the source gives. **Write down** all of them. Then turn the source off. <!-- untested: hp3456a-ac-and-high -->

## Put it back

Leads off, and the meter as the person wants it. Then fill in the form in [result.md](result.md) and call `bench_report`. It will say that the report can't confirm the model by itself: a person reads this one.

## Faults, after the report

Start `dvm_read(mode="burst", count=100, timeout_s=50)` and pull the adapter's network or USB cable in the middle. **Expect:** an error or a partial result that says why. Plug it in, wait 10 s, and `dvm_read()`. **Expect:** a reading, with no other step needed. This part gets no report of its own: add what it showed to the issue, as a comment.
