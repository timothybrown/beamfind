# HP and Agilent 66xx (`hp66xx`)

[How to use this list](README.md). "The sheet" is [hp66xx.md](../hp66xx.md). P is the makers' programming guide 5962-8198, and UB the user's guide 5962-8196. Some of the code is in the class that the Rigol's and the Korad's drivers use too.

## hp66xx-read-back

- **What we do:** The notice and the page say that we aren't sure whether a setting reads back just as it was sent. If it doesn't, the call ends in an error, and nothing turns on.
- **What isn't known:** Whether the supply rounds what it's sent. It works in odd steps, such as 5 mV and 1.32 mA (UB p. 49).
- **What settles it:** The sheet, step 2.
- **If it turns out fine:** Take the doubt out of `unsure` and off the page. If the supply does round, the class has to allow for that where it compares a setting with what was sent.

## hp66xx-trip-state

- **What we do:** An output that reads on may have shut itself off, so each status and turn-on looks for a trip there too. The page says that the status may go on saying `on` after one.
- **What isn't known:** What `OUTP?` answers after a trip. We expect on, since a clear gives the output back as it was before (P p. 56).
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** If it reads off, set `trip_reads_on` to False, and take the sentence off the page. No other supply sets it so far, but the Rigol may need it: see `dp800-trip-state` in [its list](rigol_dp800.md).

## hp66xx-clear

- **What we do:** Beamfind never clears a trip. It refuses every setting and every turn-on until somebody has cleared it at the panel, and says that power may come on by that. So the output has to be turned off once more.
- **What isn't known:** Whether a clear brings the power back also if an OFF came after the trip. The guide only says that the output comes back as it was before the fault (P p. 56).
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** If the power stays away after an OFF, Beamfind can clear a trip itself, as `rigol_dp800.py` does in `clear_trip`. Then `no_clear`, `restarters`, the catalog's refusal and the page's steps after a trip change.

## hp66xx-relays

- **What we do:** On a supply with option 760 Beamfind never sets the over-voltage shutoff. The prompt and the page say that it can't see a battery behind open relays.
- **What isn't known:** Whether the supply measures the volts behind them. The guide says only when the output's switch works them: on the B models and the 66332A, not on the C models (P p. 55).
- **What settles it:** No step yet. It takes a supply with that option and a battery, and the sheet keeps batteries away.
- **If it turns out fine:** If the volts can be seen, let `refuses` treat such a supply like any other. Then take the sentences out of `comes_on` and off the page, and the one on option 760 out of the 66xx section in `src/beamfind/guides/setup.md`.
