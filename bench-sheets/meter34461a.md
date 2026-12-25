# Meter sheet for the Keysight 34461A

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** the Keysight 34461A over USB. Its driver was written from the manual, so **every step here is tried for the first time.** Pages are those of the *Truevolt Series Operating and Service Guide* (34460-90901, Edition 13).

**What it proves:** the meter gives its name as expected, Beamfind's settings and readings match the display, and in current it changes nothing. The short version is parts 1 and 2, about 15 minutes. Part 3 takes about 20 minutes more. No step has an approval prompt.

**You need** two clip leads, a 1.5 V battery and a loose resistor of about 1 kΩ. Part 3 also needs a second meter with an ohms function.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function, and never have the Front/Rear switch moved with a signal on either side (p. 15).

## Part 1: no leads on the meter

1. `bench_status()`, then `meter_status()`. **Expect:** the model, and the function, range and Front/Rear switch that the panel shows. **Ask:** "What does the panel show? Does it say Remote now, or react to its keys?" Write down the settings, to put them back at the end.
2. `meter_configure(function="dc_volts", range="auto", nplc=10, trigger="immediate")`. **Expect:** `stopped` is null. **Ask:** "What does the panel show? Is it measuring by itself again?"
3. The same with `ac_volts`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` and `diode`, each with `meter_read()` after it. **Expect:** an overload in ohms, and an open diode. **Ask, each time:** "Which function does the panel show?"
4. Have the person choose period, then temperature, at the panel. `meter_status()` after each. **Expect:** that function.
5. Search with `command_search` and send each query that it lists as executable with `command_query`. **Expect:** an answer to each, and no error.

## Part 2: first readings

6. Leads on the battery, in the volts inputs. `meter_configure(function="dc_volts", range=10)`, then `meter_read(mode="settled")`. **Expect:** 1.2 to 1.7 V. **Ask:** "What does the display show?"
7. `meter_configure(range=0.1)`, then `meter_read()`. **Expect:** `validity` is `overload`.
8. Leads on the loose resistor, connected to nothing else. `meter_configure(function="ohms_2w", range="auto")`, then `meter_read(mode="settled")`. **Expect:** about its marked value.
9. Have the person press **Null** at the panel. `meter_read()`. **Expect:** about 0, and a note that null is on. Then `command_set` with `RES:NULL OFF`.

## Part 3: current, with nothing in the amps jacks but the second meter

10. Every lead off. Have the person choose DC current at the panel. `meter_status()`, then `meter_configure(function="dc_volts")` and `meter_read()`. **Expect:** the status names DC current and the terminals. The other two are **Refused**, and the panel still shows DC current. **If not, stop.** **Ask:** "Does the panel react, or do you have to press Local?"
11. Have the person measure from the 3 A jack to LO with the second meter's ohms, and write down what it shows: in DC current, in DC volts, in ohms, and with the 34461A switched off.
12. Pull the USB cable, `meter_status()`, and plug it back in. Wait 5 seconds and call it again. Then switch the meter off and on, and call it once more. **Expect:** it answers again both times. **Ask:** "Which function did it start in?"

## Put it back

Every lead is off, or where the bench file says it belongs. Set the function, range and speed from step 1. If that was a current function, the person sets it at the panel. Then fill in the form in [result.md](result.md) and call `bench_report`.
