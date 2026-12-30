# Meter sheet for the Keysight 34460A, 34461A, 34465A and 34470A

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the Keysight 34460A, 34461A, 34465A and 34470A over USB (not the 34470A yet), or by its own network port with [part 4](#part-4-by-its-own-network-port-10-minutes). Its driver was written from the manual, so **every step here is tried for the first time.** Pages are those of the *Truevolt Series Operating and Service Guide* (34460-90901, Edition 13).

**What it shows:** the meter gives its name as expected, and Beamfind's settings and readings match the display, in current too. It doesn't show what happens inside the meter. The short version is parts 1 and 2, about 15 minutes. Part 3 takes about 15 minutes more. Only part 4 has approval prompts, for asking the meter who it is and for changing the bench file.

**You need** two clip leads, a 1.5 V battery and a loose resistor of about 1 kΩ.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function. Leads go on only once the right function is set and read back, and come off before the next one. Never have the Front/Rear switch moved with a signal on either side (p. 15).

**Before every step at the panel, call `bench_release(instruments=["meter"])`.** After a setting, Beamfind keeps the meter for three minutes. It would take a change at the panel for somebody taking the meter back, and refuse settings until the person approves `bench_reclaim`.

## Before the first call

**Ask the person to check,** with the meter still theirs:

- **No lead on the meter,** front and rear.
- **Nothing on VM Comp and Ext Trig at the back,** or nothing that a 3.3 V pulse could set off. Each measurement gives one at VM Comp (p. 457).
- **The panel is in DC volts,** not in current. Press **DCV** if it isn't.
- **Null and Math are off,** and nobody needs the readings stored in the meter. Write down any setting that has to come back.

**A 34460A has no Front/Rear switch and no 10 A jack.** Leave out what the steps say about that switch, `CURR:DC:TERM?` in step 5 and the 10 A part of step 11. There `meter_measure(range=10)` is **refused**, and that's the pass.

## Part 1: no leads on the meter

1. `bench_status()`, then `meter_status()`. **Expect:** the model, and the function, range and Front/Rear switch that the panel shows. <!-- untested: k34461a-usb-id --> **Ask:** "What does the panel show? Does it say Remote now, or react to its keys?"
2. `meter_measure(function="dc_volts", range="auto", nplc=10, trigger="immediate", count=0)`. **Expect:** `stopped` is null. **Ask:** "What does the panel show? Is it measuring by itself again?"
3. The next ones, each with `meter_read()` after it and then `meter_read(mode="latest")`: <!-- untested: k34461a-last-unit --> `ohms_2w` and `ohms_4w` with `range="auto", nplc=10`, `ac_volts` and `frequency` with `range="auto"`, then `continuity` and `diode` with nothing else. **Expect:** no useful number, since nothing is connected, but an overload in both ohms functions. Write down what continuity and diode give, and the `unit` of each last reading. If one is refused, write down the answer that it quotes. **Ask, each time:** "Which function does the panel show?"
4. `bench_release`. Have the person choose period, then temperature, at the panel. `meter_status()` after each. **Expect:** that function.
5. Send these with `command_query`, one at a time: `VOLT:IMP:AUTO?`, `VOLT:AC:BAND?`, `FREQ:APER?`, `CURR:DC:TERM?`, `SYST:LFR?`. **Expect:** an answer to each, and no error.

## Part 2: first readings

6. No lead yet. `meter_measure(function="dc_volts", range=10, count=0)`. **Expect:** `stopped` is null, and the panel shows DC volts. Then put the leads on the battery and on the volts inputs of the side that the Front/Rear switch shows. `meter_read(mode="settled")`. **Expect:** 1.2 to 1.7 V. **Ask:** "What does the display show?"
7. `meter_measure(range=0.1)`. **Expect:** `validity` is `overload`.
8. **Take the battery off.** `meter_measure(function="ohms_2w", range="auto", count=0)`. **Expect:** the panel shows ohms. Then put the leads on the loose resistor, connected to nothing else. `meter_read(mode="settled")`. **Expect:** about its marked value.
9. `bench_release`. Have the person press **Null** at the panel once, so that it's on. `meter_read()`. **Expect:** about 0, and a note that null is on. Then `command_set` with `RES:NULL OFF`, and `meter_read()` again. **Expect:** the resistor's value.

## Part 3: current, from the battery through the resistor

**Only these three in one loop: the battery, the 1 kΩ resistor and the meter.** Never the battery straight on an amps jack: that's a short circuit. The results say that the lead isn't where the bench file has it, which is right if `current_jack` is `none`.

10. Every lead off, and the Front/Rear switch at the front. `meter_measure(function="dc_current", range=0.01, count=0)`. **Expect:** `stopped` is null, a note that this may have opened the circuit in the amps jack, and DC current at the panel, on the 3 A terminals. **If the panel shows something else, stop.** Then one lead goes from the battery's plus through the resistor to the **3 A** jack, and one from its minus to **LO**. `meter_read(mode="settled")`. **Expect:** about the battery's volts from step 6 divided by the resistor's ohms from step 8, so 1.5 mA with 1.5 V and 1 kΩ. Then `meter_measure(range=3)`. **Expect:** about the same, a little less exact. <!-- untested: k34461a-current -->
11. `meter_measure(range=10)`. **Expect:** about 0, since the lead is in the other jack, a note on its 10 A jack, and the 10 A terminals at the panel. Move the lead from the 3 A jack to the **10 A** one, and `meter_read()`. **Expect:** about 0.0015 A. Then `meter_measure(function="ac_current", range=10)`. **Expect:** about 0, since a battery gives no AC. **Take both leads off, out of the amps jack first.** Then `meter_measure(function="dc_volts", range="auto", count=0)`.
12. Pull the USB cable, `meter_status()`, and plug it back in. Wait 10 seconds and call it again. Then switch the meter off and on, wait until it has started, and call it once more. **Expect:** it answers again both times. **Ask:** "Which function did it start in?" Then `bench_restart()`, if they agree and nobody else needs the bench. It ends every session of Beamfind, so Claude Code may need `/mcp` afterwards. Once `bench_status()` finds the meter again, and before any other call, **ask:** "Does the panel react, or do you have to press Local?" <!-- untested: k34461a-panel-back -->

**Whether a circuit in the amps jack stays closed** isn't tested here. That takes a circuit made for it and a scope.

## Part 4: by its own network port (10 minutes)

Only if the meter is on your network. <!-- untested: k34461a-network --> It can't be in the bench file twice, so remove its USB entry first, or do this part alone. Read its IPv4 address in its network menu, and [what else can operate it](../guide/bench-file.md#an-instrument-on-its-own-network-port).

13. Leave the USB cable out. Have Claude ask the meter with `bench_identify_network`, with the address and no link, and add it. **Expect:** one prompt for the question, then its model and the serial number on its label. After the restart, `meter_status()` and `meter_read()` as in steps 1 and 6.
14. Open the meter's web page in a browser and leave it open. `meter_read()` ten times. **Expect:** ten readings. Write down how long they took.
15. Have the person pull the network cable, then `meter_read()`. **Expect:** an error that says to look at its network menu. Plug it back in, wait 10 seconds and read again. **Expect:** a reading.
16. Have the person switch the meter off and on. Call `meter_status()` as soon as its display shows readings again, and once more a minute later. **Expect:** it answers, at the latest the second time. Write down what the first one said.
17. Leave everything alone for 20 minutes, then `meter_read()`. **Expect:** a reading.

## Put it back

Every lead is off, or where the bench file says it belongs. `bench_release`. The person puts back the settings they wrote down, at the panel. The trigger is left at one immediate reading, and the readings stored before are gone. Then fill in the form in [result.md](result.md) and call `bench_report`.
