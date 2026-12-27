# Keithley 2000 (`keithley2000`)

[How to use this list](README.md). The driver isn't offered yet, so there's no sheet: each entry says what to send. UM is Keithley's *Model 2000 Multimeter User's Manual*, 2000-900-01 Rev. F, and "the 2010's" the *Model 2010 Multimeter User's Manual*, 2010-900-01 Rev. E.

## k2000-fresh

- **What we do:** Each reading is asked for with `DATA:FRESh?`. If the meter doesn't know it, the call ends with an error after 20 s and gives no number, and the notice says that we aren't sure.
- **What isn't known:** Whether a real 2000 takes it. UM names it on p. 5-4 and has it in no table. The 2010's says on p. 5-38 that it gives no reading twice and waits for the next one.
- **What settles it:** With the meter measuring by itself, send `DATA:FRESh?` three times with a clock, then `SYST:ERR?`.
- **If it turns out fine:** Take the doubt out of `unsure` and the last two sentences out of `absent_next_step`. If the meter answers -113, the driver needs another way: `INITiate:CONTinuous OFF`, `READ?`, and `ON` again at the end.

## k2000-filter-count

- **What we do:** Before each fresh reading Beamfind throws away two readings, and with the moving filter one more than the filter averages. From the factory that's 11, which takes about a second in DC volts and 9 s in AC.
- **What isn't known:** Whether the moving filter keeps its old measurements when the input jumps (UM p. 3-4 doesn't say), and whether the first `DATA:FRESh?` can give a reading from before the question.
- **What settles it:** Measure a battery with the filter at 10, pull its lead off, then send `DATA:FRESh?` twelve times. The answers show how long the battery stays in them.
- **If it turns out fine:** If the filter starts over by itself after a jump, that holds only for big ones, so nothing changes. If no answer is from before the question, `_old_ones` can be one less.

## k2000-card-partner

- **What we do:** While a scanner card has a channel closed, Beamfind doesn't change the function.
- **What isn't known:** Whether a change of function to 4-wire ohms closes the channel's partner at once, or only the next closing does (UM pp. 3-24 and 5-32).
- **What settles it:** With nothing on the card's terminals, close channel 2 with the CLOSE key, send `FUNC "FRES"` and listen for a relay. `ROUT:MULT:CLOS:STAT?` shows what's closed. Then `FUNC "VOLT:DC"`, and press OPEN.
- **If it turns out fine:** Take `before_write` and its sentence in the description of `configure` out.
