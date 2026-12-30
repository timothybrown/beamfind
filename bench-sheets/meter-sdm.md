# Meter sheet for the Siglent SDM3000 and SDM4000A

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Siglent SDM3045X, SDM3055 or SDM3065X (an SDM3000) by its network port or over USB, or an SDM4055A or SDM4065A (an SDM4000A) by its network port, also one with a scanner card and `-SC` at the end of its name. Its driver was written from Siglent's programming guides, so **every step here is tried for the first time.** PG is that guide, *SDM Series Programming Guide*, EN02A, and UM the *SDM3055 User Manual*, EN03B.

**What it shows:** the meter gives its name as expected, Beamfind's settings and readings match the meter, and each reading is a new one, in current too. It doesn't show what happens inside the meter. The short version is parts 1 and 2, about 15 minutes. Part 3 takes about 20 minutes more, and part 4 is for the network port. Only part 4 has approval prompts, for asking the meter who it is and for changing the bench file.

**You need** two clip leads, a 1.5 V battery and a loose resistor of about 1 kΩ.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function. Leads go on only once the right function is set and read back, and come off before the next one.

**The meter's display stands still after each call,** until the person presses **Shift**. **Before every step at the panel, call `bench_release(instruments=["meter"])`,** and then have them press **Shift**. After a setting, Beamfind keeps the meter for three minutes. It would take a change at the panel for somebody taking the meter back, and refuse settings until the person approves `bench_reclaim`.

**On an SDM4055A or SDM4065A leave out every Shift,** which it doesn't have. Its panel comes back by itself after a call that only reads, and after `bench_release`. <!-- untested: sdm-panel-stays --> If it doesn't, the person touches the screen and chooses local. Write down each time that this was needed. Start with part 4, since Beamfind has no USB for these two yet.

## Before the first call

**Ask the person to check,** with the meter still theirs:

- **No lead on the meter,** and nothing in its amps jack (I).
- **The second display (Dual) is off,** and so is a scanner card's function, with nothing connected to the card.
- **Nothing on VM Comp and Ext Trig at the back,** or nothing that a pulse could set off. Each measurement gives one at VM Comp (PG p. 19).
- **The panel is in DC volts,** not in current.
- **Rel, dB, dBm and Probe Hold are off,** and nobody needs the readings stored in the meter, on an SDM4000A a data log in its memory included. Write down any setting that has to come back.

## Part 1: no leads on the meter

1. `bench_status()`, then `meter_status()`. **Expect:** the model, and the function and range that the panel shows. **Ask:** "Does the panel say Remote? Does its display stand still?" Over USB also `bench_scan()`: write down the meter's `vid` and `pid`. <!-- untested: sdm-usb-ids --> For an SDM4000A, plug its USB cable in for that scan alone. <!-- untested: sdm4000-name -->
2. `meter_measure(function="dc_volts", range="auto", nplc=10, trigger="immediate", count=0)`. **Expect:** `stopped` is null.
3. The next ones, each with `meter_read()` after it and then `meter_read(mode="latest")`: <!-- untested: sdm-last-unit --> `ohms_2w` and `ohms_4w` with `range="auto", nplc=10`, `ac_volts` and `frequency` with `range="auto"`, then `continuity` and `diode` with nothing else. **Expect:** an overload in both ohms functions, in continuity and in the diode test, since nothing is connected. Write down the `unit` of each last reading. If one is refused, write down the answer that it quotes. **Ask, each time:** "Which function does the panel show?"
4. Send these with `command_query`, one at a time: `CONF?`, `VOLT:DC:IMP?`, `TRIG:DEL?` and `CALC:AVER:STAT?`. On an -SC also `ROUT:STAT?` and `ROUT:SCAN?`. **Expect:** an answer to each. Write them down.

## Part 2: first readings

5. No lead yet. `meter_measure(function="dc_volts", range=2, count=0)`, or `range=6` on an SDM3045X. **Expect:** `stopped` is null. Then put the leads on the battery and on HI and LO. `meter_read(mode="settled")`, or `meter_read(mode="burst", count=5)` on an SDM3065X or SDM4065A, which refuses the first. **Expect:** 1.2 to 1.7 V.
6. **Is each reading a new one?** <!-- untested: sdm-read-is-new --> `meter_read()` with the battery on. Then the person takes the battery off, holds the two leads together and says "now". `meter_read()` at once. **Expect:** about 0 V. The battery goes on again, "now", `meter_read()` at once. **Expect:** the battery's voltage. Do that three times. Write down each number. **If one is the number from before the change, that's the most useful thing this sheet can find. Say so in the result.**
7. `meter_measure(range=0.2, count=0)`, or `range=0.6` on an SDM3045X, with the battery on, then `meter_read()`. **Expect:** `validity` is `overload`.
8. **Take the battery off.** `meter_measure(function="ohms_2w", range="auto", count=0)`. **Expect:** `stopped` is null. Then put the leads on the loose resistor, connected to nothing else. `meter_read()`. **Expect:** about its marked value.
9. `bench_release`. Have the person press **Shift**, and then **Rel** once, so that it's on. `meter_read()`. **Expect:** about 0, and a note that null is on. Then `command_set` with `RES:NULL:STAT OFF`, and `meter_read()` again. **Expect:** the resistor's value.

## Part 3: what the panel can do (20 minutes)

10. **How fine the readings are.** <!-- untested: sdm-settled --> The battery on, as in step 5. `meter_measure(function="dc_volts", range=2, count=0)`, or `range=6`, with `nplc=10`, then `meter_read(mode="burst", count=10)`. The same with `nplc=1` and `nplc=0.3`, or on an SDM3065X with 100, 10, 1, 0.5, 0.05 and 0.005, on an SDM4055A with 10, 1 and 0.01, and on an SDM4065A with 100, 10, 1, 0.1, 0.01 and 0.001. **Expect:** `stopped` is null each time. Write down the smallest step between two readings at each speed. On an SDM3065X, send `VOLT:DC:NPLC?` with `command_query` after `nplc=0.5`, and write down the answer and your mains frequency. <!-- untested: sdm-60-hz -->
11. Every lead off. `bench_release`. Have the person press **Shift**. **Ask:** "Does it measure by itself again?" Then have them choose period, temperature and capacitance, one after the other, with `meter_status()` after each and `bench_release` and **Shift** before the next. **Expect:** that function.
12. **Probe Hold.** `meter_measure(function="dc_volts", range=2, count=0)`, or `range=6`. `bench_release`, **Shift**, and the person switches Probe Hold on (UM p. 84). One round of step 6. Then Probe Hold off again. <!-- untested: sdm-read-is-new -->
13. **The second display, with nothing in the amps jack.** <!-- untested: sdm-second-display --> Every lead off. `bench_release`, **Shift**. Have the person choose DC volts, then Dual, then DC current. `meter_status()`, then `meter_read()`. Write down the function that Beamfind gives, whether the panel still shows Dual, and whether a relay clicked. `bench_release`, **Shift**, and Dual off again.
14. **Current, from the battery through the resistor.** <!-- untested: sdm-current --> **Only these three in one loop: the battery, the 1 kΩ resistor and the meter.** Never the battery straight on the amps jack: that's a short circuit. Every lead off. `meter_measure(function="dc_current", range=0.002, count=0)`, or `range=0.006` on an SDM3045X. **Expect:** `stopped` is null, a note that this may have opened the circuit in the amps jack, and DC current at the panel. **If the panel shows something else, stop.** Then one lead goes from the battery's plus through the resistor to **I**, and one from its minus to **LO**. `meter_read()`. **Expect:** about the battery's volts from step 5 divided by the resistor's ohms from step 8, so 1.5 mA with 1.5 V and 1 kΩ. If `current_jack` is `none`, a note says that the lead isn't where the bench file has it. `meter_measure(range=2, count=0)`, or `range=6`, and `meter_read()`, then `meter_measure(range="auto")`. **Expect:** about the same both times. Then `meter_measure(function="ac_current", range="auto")`. **Expect:** about 0. **Take both leads off, out of the amps jack first.** Then `meter_measure(function="dc_volts", range="auto", count=0)`. **Whether a circuit in the amps jack stays closed** isn't tested here. That takes a circuit made for it and a scope.
15. **Only on an -SC,** with nothing connected to the card: `bench_release`, **Shift**, and have the person switch the card's function on, without starting a scan. `meter_status()`, then `meter_read()`. **Expect:** a note that the card is on, and the reading is **Refused**. Then **Shift**, and the card's function off. <!-- untested: sdm-scan-card -->
16. Pull the cable that the meter is connected by, `meter_status()`, and plug it back in. Wait 10 seconds and call it again. Then switch the meter off and on, wait until it has started, and call it once more. **Expect:** an error while the cable is out, and an answer both times after that. **Ask:** "Which function did it start in?"

## Part 4: the network port (10 minutes)

If the meter is on your network. <!-- untested: sdm-network --> It can't be in the bench file twice, so if it's there by USB, remove that entry first, or do this part alone. Read its IPv4 address in **Utility**, **I/O Config**, **LAN Settings**, and [what else can operate it](../guide/bench-file.md#an-instrument-on-its-own-network-port). If it's in the bench file by its network port already, start at step 18.

17. Leave the USB cable out. Have Claude ask the meter with `bench_identify_network`, with the address and no link, and add it. **Expect:** one prompt for the question, then its model and the serial number on its label. After the restart, `meter_status()` and `meter_read()`.
18. `meter_read()` ten times. **Expect:** ten readings. Write down how long they took.
19. Have the person switch the meter off and on. Call `meter_status()` as soon as its screen is back, and once more a minute later. **Expect:** it answers, at the latest the second time. Write down what the first one said.
20. Leave everything alone for 20 minutes, then `meter_read()`. **Expect:** a reading.

## Put it back

Every lead is off, or where the bench file says it belongs. `bench_release`, and the person presses **Shift** and puts back the settings they wrote down. The trigger is left at one immediate reading, and the readings stored before are gone. Then fill in the form in [result.md](result.md) and call `bench_report`.

## After the report, if you like

**Three questions that Beamfind doesn't send,** since Siglent's guide doesn't have them for every meter. Stop Beamfind's service first, or leave the meter out of its bench file, and use a program of your own. Nothing on the meter's inputs. Write down each answer, or that none came, and tell us with your result.

- `SYST:ERR?`: does the meter have an error list? <!-- untested: sdm-no-error-list -->
- `SYST:LOC`: does the panel come back? <!-- untested: sdm-panel-stays -->
- `ROUT:STAT?` on a meter without a scanner card: does it answer? <!-- untested: sdm-scan-card -->
