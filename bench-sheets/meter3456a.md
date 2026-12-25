# Meter sheet for the HP 3456A

For the person at the bench, and the Claude Code session that runs the steps with them.

**For:** the HP 3456A behind a VXI-11 adapter. Its driver was written from the manual, so **every step here is tried for the first time.** Pages are those of its *Operating and Service Manual* (03456-90006). The steps call the meter `dvm`: use the name in the bench file.

**What it shows:** Beamfind finds the right adapter, its readings match the display, "fresh" really is fresh, and the panel stays free. It takes about 15 minutes. No step has an approval prompt, since Beamfind sends this meter nothing.

**You need** clip leads, a battery of a few volts, and a resistor of a known value. For 0 V, take the leads off the battery first, then touch them to each other. If you use a supply that Beamfind controls, its turn-on has a prompt of its own, which you answer in Claude Code, never in the chat.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it.

## Rules for Claude

Make one call at a time, and ask the question before you go on. A reading has no unit: ask what the panel shows, and never fill one in. Write down what the person says, even if it isn't what you expect.

## Before the first call

Ask the person to check that no other program is using the adapter, and to press **RESET** on the meter. That gives DC volts, autorange and the internal trigger (p. 3-1).

## The steps

1. `dvm_status()`. **Expect:** the adapter's serial number as in the bench file, and `lock` unknown.
2. Put a steady voltage on the input. `dvm_read()`. **Expect:** the number on the display, and "No unit". **Ask:** "What does the display show? **Is the REMOTE light off?**"
3. `dvm_status()`. **Expect:** `lock` is `held` or `none`. Write down which.
4. Wait a minute. Change to the other voltage, wait until the display shows it, and at once `dvm_read()`. **Expect:** the new value, not the old one. Do this three times: Beamfind marks every reading as one that may be old until this step has shown otherwise.
5. Wait a minute. Change it again, wait for the display, and at once `dvm_read(mode="latest")`. **Write down** whether that's the old value or the new one. Either is right.
6. `dvm_read(mode="burst", count=10)`. **Expect:** ten readings. **Write down** `elapsed_s` and how many of the ten differ. **Ask:** "Do the keys on the panel still work while it reads?"
7. Have the person press **HOLD**. `dvm_read()`. **Expect:** an error after 10 to 20 s that names Hold and **INT**. Then **INT**, and `dvm_read()` again. **Expect:** a reading.
8. Have the person choose the 100 mV range, with more than 0.2 V on the input. `dvm_read()`. **Expect:** `validity` is `overload`, and no value. Then **AUTO** again.
9. Leads off. Have the person choose 2-wire ohms and put a known resistor on the input, connected to nothing else. `dvm_read()`. **Write down** the number and the resistor's value. That shows whether the reading is in ohms (p. 3-15).

## Put it back

Leads off, and the meter as the person wants it. Then fill in the form in [result.md](result.md) and call `bench_report`. It will say that the report can't confirm the model by itself: a person reads this one.

## Faults, after the report

Start `dvm_read(mode="burst", count=100, timeout_s=50)` and pull the adapter's network or USB cable in the middle. **Expect:** an error or a partial result that says why. Plug it in, wait 10 s, and `dvm_read()`. **Expect:** a reading, with no other step needed. This part gets no report of its own: add what it showed to the issue, as a comment.
