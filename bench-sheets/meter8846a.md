# Meter sheet for the Fluke 8845A and 8846A, and Tektronix's DMM4040 and DMM4050

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** these four meters on a USB-serial cable, or behind a VXI-11 adapter. The driver was written from their manuals, so **every step here is tried for the first time.** Pages are those of Fluke's *8845A/8846A Programmers Manual* (Rev. 3, 3/11), and with a U those of Tektronix's *Users Manual* (077-0361-00).

**What it shows:** the meter gives its name as expected, and Beamfind's settings and readings are right, on both amps jacks too. The short version is parts 1 and 2 and the report, about 20 minutes. Parts 3 and 4 take about 20 minutes more. No step has an approval prompt.

**You need** two clip leads, a 1.5 V battery, a loose resistor of about 1 kΩ and an LED. Part 4 needs a second meter that measures ohms.

## How to stop

**Say "stop," and take a lead off.** No Beamfind tool stops a meter, and `bench_safe()` skips it. If you still aren't sure, use the meter's power switch.

## Rules for Claude

The rules in the [other meter sheet](meter.md#rules-for-claude) hold here too. Ask where the leads are before every change of function. Leads go on only once the right function is set and read back, and come off before the next one. Never have the Front/Rear switch moved with a signal on either side.

**Before every step at the panel, call `bench_release(instruments=["meter"])`,** and then have the person press **LOCAL** if the meter is in remote. LOCAL isn't a key with a name on it: the display shows the word above the first soft key. Over GPIB the meter is in remote after every call. **Never send anything to the serial port or the adapter yourself,** from a shell or a script.

## Before the first call

**Ask the person to check:** no lead on the meter, front and rear, and nothing in either amps jack. Nothing on TRIG I/O at the back that a 5 V pulse could set off. No other program uses the port or the adapter. The panel is in DC volts, with null, mx+b and the second display off. The bench file says `current_jack = "none"`. **Write down** what the small amps jack is labelled, 400 mA or 100 mA, and "OutG SW" from the panel (instrument setup, SYSTEM, VERSIONS + SN). The meter's serial number is on that screen too: leave it out.

## Part 1: no lead on the meter

1. `bench_status()`, then `meter_status()`. **Expect:** the model, a date and time as its firmware, and the function, range and Front/Rear switch that the panel shows. **Write down** which way it's connected, the cable or the adapter by maker and type, over RS-232 the line settings, and any error it names. <!-- untested: fluke8846-links -->
2. `meter_measure(function="ohms_2w", range=10, nplc=10, trigger="immediate", count=0)`. **Expect:** `stopped` is null, and that range in the result and at the panel. Then `range=1e9`, the same way. **On an 8845A** use 100 and 1e8 in place of those two. <!-- untested: fluke8846-ranges -->
3. `meter_measure(function="ac_volts", range=1000, count=0)`, or `range=750` on an 8845A or DMM4040. **Expect:** `stopped` is null, and that range in the result and at the panel. Then `command_query(instrument="meter", command="VOLT:AC:RANG?")`. **Write down** the answer.
4. `meter_measure(function="continuity", count=0)`, then `meter_measure(function="dc_volts", range="auto", nplc=10, count=0)` right after. **Expect:** no error -410, and `stopped` null both times. <!-- untested: fluke8846-line -->
5. Only over GPIB: `command_query(instrument="meter", command="SYST:VERS?")`. **Write down** the answer. <!-- untested: fluke8846-replies -->
6. Only on an 8846A or DMM4050: `bench_release(instruments=["meter"])`. The person chooses temperature with a 2-wire RTD at the panel. `meter_status()`. **Expect:** `temperature`. Then `command_query(instrument="meter", command="FUNC?")`. **Write down** the answer. The person chooses DC volts again. <!-- untested: fluke8846-replies -->
7. **The second display.** `bench_release(instruments=["meter"])`. In DC volts the person presses **2ND MEAS** once, so that a second number shows. `meter_measure(function="ohms_2w", range="auto", count=0)`. **Write down** whether it stops, with its words, and whether the second number is still there. <!-- untested: fluke8846-second-display --> The person switches it off.

## Part 2: first readings

8. `meter_measure(function="dc_volts", range=10, count=0)`. Then the leads go on the battery and on HI and LO. `meter_read(mode="settled")`. **Expect:** 1.2 to 1.7 V, and the same at the panel.
9. `meter_measure(range=0.1)`. **Expect:** `overload`, and no value. If the call fails instead, write down its words. <!-- untested: fluke8846-replies -->
10. **Null.** `meter_measure(range=10, count=0)`, with the battery still on. Then `bench_release(instruments=["meter"])`, and the person presses the zero key, which sets a null. `meter_read()`. **Expect:** about 0, and a note that null is on. Then `meter_measure(function="ohms_2w", count=0)`. **Expect:** refused, since null would go on. `bench_release` again, **the battery comes off,** and the person chooses ohms at the panel. **Ask:** "Is null still on?" **Write it down.** Then `command_set(instrument="meter", command="CALC:STAT OFF")`. <!-- untested: fluke8846-null-stays -->
11. `meter_measure(function="ohms_2w", range="auto", count=0)`, then the leads go on the loose resistor. `meter_read(mode="settled")`. **Expect:** about its marked value.
12. **Resistor off.** `meter_measure(function="diode")` with the leads open. **Expect:** `overload`, and a note that it's open. Then the LED with HI on its longer leg, and `meter_read()`. **Write down** its color and what came.

**That's the short version.** Go to [the report](#put-it-back-and-the-report).

## Part 3: current, from the battery through the resistor

**Only these three in one loop: the battery, the 1 kΩ resistor and the meter.** Never the battery straight on an amps jack: that's a short circuit.

13. Every lead off. `meter_measure(function="dc_current", range=0.01, count=0)`. **Expect:** a note that this may have opened a circuit, and DC current at the panel. Then a lead goes from the battery's plus through the resistor to the small amps jack (**400 mA**, or **100 mA** on an older meter), and one from its minus to **LO**. `meter_read(mode="settled")`. **Expect:** about 1.5 mA.
14. `meter_measure(range=0.4)`. **Expect:** about the same. A meter with "OutG SW" below 2.0 stops here, since it lacks that range. `meter_measure(range=1)`. **Expect:** about 0, since the lead is in the other jack, and `amps_terminals` is `10A`. **The lead moves to 10A.** `meter_read()`. **Expect:** about 1.5 mA. <!-- untested: fluke8846-ranges -->
15. **Automatic range, at the panel.** **The lead goes back to the small jack.** `bench_release(instruments=["meter"])`, and the person chooses the mA input and automatic range. `meter_read()`. **Write down** the reading, `range` and `amps_terminals`. Then the person chooses the 10A input, with the lead in 10A, and `meter_read()` again. **Write down** the same. <!-- untested: fluke8846-auto-current --> **Both leads off.**

## Part 4: the amps jacks, only with a second meter

16. `bench_release(instruments=["meter"])`. Every lead off. The second meter measures ohms between the small amps jack and **LO** while the person chooses DC volts, 2-wire ohms and DC current at the panel, one after the other. The same between **10A** and **LO**. **Write down** the six numbers. A few ohms or less each time means that the jack always conducts. An open circuit is just as good a result. <!-- untested: fluke8846-amps-jacks -->

## Put it back, and the report

17. **Every lead is off.** `meter_measure(function="dc_volts", range="auto", nplc=10, count=0)`, then `bench_release(instruments=["meter"])`. The person puts their own settings back at the panel.
18. Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. The person reads the report and sends it.
