# Keithley 195A and 195 (`keithley195`)

[How to use this list](README.md). The pages are those of the 195A's instruction manual, 195A-901-01 Rev F. Nobody has tried the driver on a real meter, and there's no bench sheet for it yet, so each entry says what it takes. **What it shares with the 197 is in [keithley197.md](keithley197.md),** under the names that begin with `keithley-`, and has to be settled for each of the two: the first reading after `T1`, old readings, a new baseline, the display, an overload and the keys in remote.

## keithley195-word

- **What we do:** Only a status word that begins with 195A or 195, has 18 characters after that and fits the manual's table is taken for one of these meters. Its two bytes for the delay may be anything.
- **What isn't known:** What a real one sends there, whether the word always comes first after `U0X`, and whether every 195A says 195A. One owner's began with 195.
- **What settles it:** The first answer to `bench_identify_network`, also as hex, and ten calls of `dmm_status` in a row.
- **If it turns out fine:** Set `name_seen` in the row, and take this entry out.

## keithley195-trigger-back

- **What we do:** `dmm_measure` leaves the meter in `T0`, continuous on talk, and not in `T6`, in which it wakes up. It says so once.
- **What isn't known:** Whether the display would go on by itself after `T6`. By the manual a continuous mode starts with its trigger (p. 4-18), and that of `T6` is the TRIG key or a pulse.
- **What settles it:** A look at the decimal point, which flashes while it measures, after a `T1X`, one reading and a `T6X`. That takes a program of its own.
- **If it turns out fine:** Put back the trigger that the status word had before, and take out the note.

## keithley195-function-wait

- **What we do:** After a change of function `dmm_measure` waits 2 s, not 1 s.
- **What isn't known:** How long a new function really takes to settle. The manual gives 6.5 ms before each measurement (p. 4-20). An open driver for the 195 waits 2 s.
- **What settles it:** Ten `dmm_measure` that change between a cell in VDC and OHMS on a resistor, on a driver that waits 1 s, against the values without a change.
- **If it turns out fine:** Take out `FUNCTION_S`.

## keithley195-filter

- **What we do:** With `filter` on, a reading is waited for as if it took all 64 samples. What would take more than 8 s is refused. A note says that nobody has checked such a reading for something from before the call.
- **What isn't known:** Whether the filter begins anew with each trigger, or goes on with what it had. If it goes on, the first readings after a change are a mix of the old and the new voltage.
- **What settles it:** The cell in place of the battery, then `dmm_measure` with `filter` on and three readings. All have to be the cell's, and each should take about 7 s.
- **If it turns out fine:** Take out `FILTERED`. If a reading comes much sooner, take 64 out of the time that's allowed too.

## keithley195-no-option

- **What we do:** If the meter doesn't go to AC volts, no reading is given, and the refusal names the Model 1950 option.
- **What isn't known:** What `F1` does on a meter without it. The panel's AC key shows NO OP (p. 2-5).
- **What settles it:** `dmm_measure` with VAC on a 195A without the option.
- **If it turns out fine:** Say in the refusal what the display shows then.
