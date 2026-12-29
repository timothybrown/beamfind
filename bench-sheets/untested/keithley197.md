# Keithley 197, 197A, 175 and 175A (`keithley197`)

[How to use this list](README.md). "The sheet" is [meter-keithley.md](../meter-keithley.md), and [the page](../../guide/keithley-197-195.md) is for the 195A too. The pages are those of the 197's interface manual, 1973-901-01 Rev C. **One 197A has been tried** (2026-12-27 and 2026-12-28), in DC and AC volts, ohms, and DC and AC amps, with ranges, REL and dB, through our own adapter. That confirmed a 197 and a 197A. Nobody has tried a 175.

This is what that left open. `keithley-first-after-t1` and `keithley-auto-overload` are for the other old Keithley meters too, and what the 197A settled for itself alone is in the [195A's list](keithley195.md).

## keithley-first-after-t1

- **What we do:** `dmm_measure` waits 1 s after its settings and throws the first reading away. That takes about 1.3 s.
- **What isn't known:** Whether both are needed. On the 197A the reading that's thrown away was a new one each time. But no code seems to end one that's under way, and on the other models an old one may wait for longer.
- **What settles it:** The sheet, step 6, for the other models. Whether the 1 s is needed takes a driver without it.
- **If it turns out fine:** Take the wait and the first `_hear` out of `_order`.

## keithley-auto-overload

- **What we do:** An overload comes with a note that with AUTO on the meter may still have been looking for its range.
- **What isn't known:** Whether one measurement is enough to find the range. On the 197A it was, once, from 1.5 to 9 V, but the reading before it, which is thrown away, was 0.1 % low.
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** Take out `STILL_RANGING`.

## keithley197-megohms

- **What we do:** 5, 6 and 7 for the range in ohms are given as 2e6, 2e7 and 2e8. In AUTO that's right: a 197A had 5 with 1 MΩ, 6 with 10 MΩ and 7 with open leads.
- **What isn't known:** Whether it's the same after `range=2e6`, which sends `R5`, or whether the word then has 5 whatever the meter uses.
- **What settles it:** The sheet, step 10, with resistors of 1 MΩ and 10 MΩ and `range=2e6`.
- **If it turns out fine:** Take the tags out, and settle the simulator's entry. If the word has 5 each time, a call with `range=2e6` can't say which of the three it was.

## keithley197-amps

- **What we do:** In amps, chosen at the panel, `dmm_measure` orders readings as in volts. It sends no range and no dB, and says that the buttons choose the range. `rel` is taken.
- **What isn't known:** Whether that works in amps. On the 197A Beamfind only listened there. Nor whether `Z0` and `Z1` work in amps.
- **What settles it:** The sheet, step 14.
- **If it turns out fine:** Take out this entry. If `rel` doesn't work there, refuse it like the range.
