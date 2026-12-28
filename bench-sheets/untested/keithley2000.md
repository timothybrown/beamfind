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
- **If it turns out fine:** If the filter starts over by itself after a jump, that holds only for big ones, so nothing changes. If no answer is from before the question, `_counts` can give one less.

## k2000-card-partner

- **What we do:** While a scanner card has a channel closed, Beamfind doesn't change the function.
- **What isn't known:** Whether a change of function to 4-wire ohms closes the channel's partner at once, or only the next closing does (UM pp. 3-24 and 5-32). Nor how the meter says that no channel is closed: only `(@)` and `(@11)` count, and after any other answer the function stays too.
- **What settles it:** With nothing on the card's terminals, close channel 2 with the CLOSE key, send `FUNC "FRES"` and listen for a relay. `ROUT:MULT:CLOS:STAT?` shows what's closed. Then `FUNC "VOLT:DC"`, press OPEN, and ask it once more.
- **If it turns out fine:** Take `before_write` and its sentence in the description of `configure` out.

## k2000-cable

- **What we do:** Over RS-232 the meter needs a straight cable, and if replies come garbled, one with only pins 2, 3 and 5. A lost reply says so, and names TX TERM: LF. Beamfind sends no `SYSTem:REMote`, no `SYSTem:LOCal` and no pause after a setting, and ends each line with a CR alone.
- **What isn't known:** Whether every 2000 drives pin 8, which UM calls unused (p. 4-8). One owner's did, against the computer's own output, and its replies were garbled after a minute. Nor has anybody seen that a CR alone is enough (UM p. 4-7), that no line is lost after a setting, or that the panel stays in use.
- **What settles it:** With an ordinary straight cable at 9600 baud, a burst of 100 readings and ten changes of the range, with a look at the panel's REM light. The same with three wires.
- **If it turns out fine:** Take the sentence on the three pins out of `CHECK_THE_LINE`.

## k2000-other-language

- **What we do:** If the answer to `*IDN?` looks like a reading, Beamfind says that the meter may be in another language, and which keys choose SCPI.
- **What isn't known:** What a 2000 set to 199 or 8842 answers. One owner's gave a reading to anything in 199 mode.
- **What settles it:** Choose LANG: 199 with SHIFT, GPIB, ENTER twice, send `*IDN?`, then the same with 8842. Choose SCPI again at the end.
- **If it turns out fine:** Cut `_NO_NAME` down to the forms that a real one gave.

## k2000-top-range

- **What we do:** The highest range for AC volts may read back as 750 or as 757.5.
- **What isn't known:** Which one it is. UM has 750 V on p. A-3 and 757.5 in the table on p. 5-12.
- **What settles it:** Send `VOLT:AC:RANG 750`, then `VOLT:AC:RANG?`.
- **If it turns out fine:** Take `_TOPS` out, or keep the one that came.

## k2000-amps-jack

- **What we do:** The status says that a lead in the amps jack probably conducts to the front LO in every function. Beamfind has no command that selects current, and sends nothing but questions while the meter is in current.
- **What isn't known:** Whether that's so. It comes from a circuit diagram that owners drew. Keithley's own book has none.
- **What settles it:** With another meter in ohms from the amps jack to the front LO: DC volts, ohms, DC current at 3 A and at 10 mA, and with the power off.
- **If it turns out fine:** Take "probably" out of `jack_conducts`.
