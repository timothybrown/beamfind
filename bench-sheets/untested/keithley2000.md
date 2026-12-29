# Keithley 2000 (`keithley2000`)

[How to use this list](README.md). "The sheet" is [meter-2000.md](../meter-2000.md), and "the page" [keithley-2000.md](../../guide/keithley-2000.md). UM is Keithley's *Model 2000 Multimeter User's Manual*, 2000-900-01 Rev. F, and "the 2010's" the *Model 2010 Multimeter User's Manual*, 2010-900-01 Rev. E.

## k2000-fresh

- **What we do:** Each reading is asked for with `DATA:FRESh?`. If the meter doesn't know it, the call ends with an error after 20 s and gives no number, and the notice says that we aren't sure.
- **What isn't known:** Whether a real 2000 takes it. UM names it on p. 5-4 and has it in no table. The 2010's says on p. 5-38 that it gives no reading twice and waits for the next one.
- **What settles it:** The sheet, step 2.
- **If it turns out fine:** Take the doubt out of `unsure`, of the page, of INSTRUMENTS.md and of the 2000's points in `src/beamfind/guides/setup.md`, and `_NOT_KNOWN` out of the driver. If the meter answers -113, the driver needs another way: `INITiate:CONTinuous OFF`, `READ?`, and `ON` again at the end.

## k2000-filter-count

- **What we do:** Before each fresh reading Beamfind throws away two readings, and with the moving filter one more than the filter averages. From the factory that's 11, which takes about a second in DC volts and 9 s in AC.
- **What isn't known:** Whether the moving filter keeps its old measurements when the input jumps (UM p. 3-4 doesn't say), and whether the first `DATA:FRESh?` can give a reading from before the question.
- **What settles it:** The sheet, steps 4 to 6.
- **If it turns out fine:** If the filter starts over by itself after a jump, that holds only for big ones, so nothing changes. If no answer is from before the question, `_counts` can give one less.

## k2000-card-partner

- **What we do:** While a scanner card has a channel closed, Beamfind doesn't change the function.
- **What isn't known:** Whether a change of function to 4-wire ohms closes the channel's partner at once, or only the next closing does (UM pp. 3-24 and 5-32). Nor how the meter says that no channel is closed: only `(@)` and `(@11)` count, and after any other answer the function stays too.
- **What settles it:** The sheet, steps 16 to 18.
- **If it turns out fine:** Take `before_write` and its sentence in the description of `configure` out.

## k2000-cable

- **What we do:** Over RS-232 the meter needs a straight cable, and if replies come garbled, one with only pins 2, 3 and 5. A lost reply says so, and names TX TERM: LF. Beamfind sends no `SYSTem:REMote`, no `SYSTem:LOCal` and no pause after a setting, and ends each line with a CR alone.
- **What isn't known:** Whether every 2000 drives pin 8, which UM calls unused (p. 4-8). One owner's did, against the computer's own output, and its replies were garbled after a minute. Nor has anybody seen that a CR alone is enough (UM p. 4-7), that no line is lost after a setting, or that the panel stays in use.
- **What settles it:** The sheet, steps 1 and 12, with an ordinary straight cable.
- **If it turns out fine:** Take the sentence on the three pins out of `CHECK_THE_LINE`.

## k2000-other-language

- **What we do:** If the answer to `*IDN?` looks like a reading, Beamfind says that the meter may be in another language, and which keys choose SCPI.
- **What isn't known:** What a 2000 set to 199 or 8842 answers. One owner's gave a reading to anything in 199 mode.
- **What settles it:** The sheet, step 21.
- **If it turns out fine:** Cut `_NO_NAME` down to the forms that a real one gave.

## k2000-top-range

- **What we do:** The highest range for AC volts may read back as 750 or as 757.5.
- **What isn't known:** Which one it is. UM has 750 V on p. A-3 and 757.5 in the table on p. 5-12.
- **What settles it:** The sheet, step 11.
- **If it turns out fine:** Take `_TOPS` out, or keep the one that came.

## k2000-current

- **What we do:** Beamfind measures current by the manual's commands and ranges. After each change into, within or out of current the result says that this may have opened the circuit in the AMPS jack. With INPUTS at the rear it takes no reading in current.
- **What isn't known:** Whether the readings are right, and whether any change opens the circuit. One relay does switch the shunt between the 10 mA range and the others.
- **What settles it:** The sheet, step 14, for the readings. No step yet for the circuit: that takes a scope on one made for it.
- **If it turns out fine:** Take out this entry once the readings are confirmed. If no change opens the circuit, take the note off for this meter: `_send` in `_scpi_meter.py`.

## k2000-amps-jack

- **What we do:** The status says that a lead in the amps jack probably conducts to the front LO in every function, and the page asks for the lead to come out before you measure voltage.
- **What isn't known:** Whether that's so. It comes from a circuit diagram that owners drew. Keithley's own book has none.
- **What settles it:** The sheet, step 15.
- **If it turns out fine:** Take "probably" out of `jack_conducts`.
