# Keithley 197, 197A, 175 and 175A (`keithley197`)

[How to use this list](README.md). "The sheet" is [meter-keithley.md](../meter-keithley.md), and [the page](../../guide/keithley-197-195.md) is for the 195A too. The pages are those of the 197's interface manual, 1973-901-01 Rev C. **One 197A has been tried** (2026-12-27), in DC and AC volts, ohms and DC amps, with ranges, REL and dB, through our own adapter. Nobody has tried a 175.

This is what that left open. The first two are for the other old Keithley meters too, and what the 197A settled for itself alone is in the [195A's list](keithley195.md).

## keithley-first-after-t1

- **What we do:** `dmm_measure` waits 1 s after its settings and throws the first reading away. That takes about 1.5 s.
- **What isn't known:** Whether either is needed. On the 197A the reading that's thrown away was a new one each time, and in `T1` each request starts a measurement of its own. But one was there at once 1 s after `T1`, so one that's under way may well go on.
- **What settles it:** The sheet, step 6, for the other models. Whether the 1 s is needed takes a driver without it.
- **If it turns out fine:** Take the wait and the first `_hear` out of `_order`.

## keithley-auto-overload

- **What we do:** An overload comes with a note that with AUTO on the meter may still have been looking for its range.
- **What isn't known:** Whether one measurement on `T1` is enough to find the range. On the 197A it was, once, from 1.5 to 9 V, but the reading before it, which is thrown away, was 0.1 % low.
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** Take out `STILL_RANGING`.

## keithley197-megohms

- **What we do:** 5, 6 and 7 for the range in ohms are all called `Mohm`.
- **What isn't known:** Whether 5 is 2 MΩ and 6 is 20 MΩ. With open leads the 197A had 7, which is 200 MΩ.
- **What settles it:** The sheet, step 10, with resistors of 1 MΩ and 10 MΩ.
- **If it turns out fine:** Call them `2Mohm`, `20Mohm` and `200Mohm` in `dmm_status` and in results.
