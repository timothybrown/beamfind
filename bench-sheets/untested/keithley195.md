# Keithley 195A and 195 (`keithley195`)

[How to use this list](README.md). The pages are those of the 195A's instruction manual, 195A-901-01 Rev F. "The sheet" is [meter-keithley.md](../meter-keithley.md), and [the page](../../guide/keithley-197-195.md) is for the 197 too. Nobody has tried the driver on a real meter. **What it shares with the 197 is in [keithley197.md](keithley197.md),** under the names that begin with `keithley-`, and has to be settled for each of the two: the first reading after `T1`, old readings, a new baseline, the display, an overload and the keys in remote.

## keithley195-word

- **What we do:** Only a status word that begins with 195A or 195, has 18 characters after that and fits the manual's table is taken for one of these meters. Its two bytes for the delay may be anything.
- **What isn't known:** What a real one sends there, whether the word always comes first after `U0X`, and whether every 195A says 195A. One owner's began with 195.
- **What settles it:** The sheet, steps 1 and 2.
- **If it turns out fine:** Set `name_seen` in the row, and take this entry out.

## keithley195-auto-digit

- **What we do:** With `range` auto, `dmm_measure` takes any range in the status word after it. `dmm_status` gives the range that the word has, or auto if it has 0.
- **What isn't known:** Which of the two a 195A gives. By its table it's 0 (p. 4-15). A 197A has the same in its manual, and gives the range in use.
- **What settles it:** The sheet, step 1, with AUTO lit.
- **If it turns out fine:** If it's 0, ask for it: in `_measure`, compare the range in auto too.

## keithley195-trigger-back

- **What we do:** `dmm_measure` leaves the meter in `T0`, continuous on talk, and not in `T6`, in which it wakes up. It says so once.
- **What isn't known:** Whether the display would go on by itself after `T6`. By the manual a continuous mode starts with its trigger (p. 4-18), and that of `T6` is the TRIG key or a pulse.
- **What settles it:** The sheet, "After the report". It takes a program of its own.
- **If it turns out fine:** Put back the trigger that the status word had before, and take out the note.

## keithley195-function-wait

- **What we do:** After a change of function `dmm_measure` waits 2 s, not 1 s.
- **What isn't known:** How long a new function really takes to settle. The manual gives 6.5 ms before each measurement (p. 4-20). An open driver for the 195 waits 2 s.
- **What settles it:** The sheet, step 11, shows whether 2 s are enough. If the first reading in the log is good each time too, 1 s is worth a try.
- **If it turns out fine:** Take out `FUNCTION_S`.

## keithley195-filter

- **What we do:** With `filter` on, a reading is waited for as if it took all 64 samples. What would take more than 8 s is refused. A note says that nobody has checked such a reading for something from before the call.
- **What isn't known:** Whether the filter begins anew with each trigger, or goes on with what it had. If it goes on, the first readings after a change are a mix of the old and the new voltage.
- **What settles it:** The sheet, step 12.
- **If it turns out fine:** Take out `FILTERED` and the page's point. If a reading comes much sooner, take 64 out of the time that's allowed too.

## keithley195-no-option

- **What we do:** If the meter doesn't go to AC volts, no reading is given, and the refusal names the Model 1950 option.
- **What isn't known:** What `F1` does on a meter without it. The panel's AC key shows NO OP (p. 2-5).
- **What settles it:** The sheet, step 13, on a 195A without the option.
- **If it turns out fine:** Say in the refusal what the display shows then.
