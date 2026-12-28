# Keithley 197, 197A, 175 and 175A (`keithley197`)

[How to use this list](README.md). "The sheet" is [meter-keithley.md](../meter-keithley.md), and [the page](../../guide/keithley-197-195.md) is for the 195A too. The pages are those of the 197's interface manual, 1973-901-01 Rev C. **One 197A has been tried** (2026-12-27), in DC and AC volts, with ranges, REL and dB, through our own adapter. Ohms, current and a power cycle are left: the sheet, steps 10, 14 and 15. Nobody has tried a 175.

This is what that left open. The names that begin with `keithley-` are for the other old Keithley meters too, and what the 197A settled for itself alone is in the [195A's list](keithley195.md).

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

## keithley-remote-keys

- **What we do:** The page and the 197's tool say that with RMT on the range buttons and AC/DC work, and that the REL key does nothing. The 195A's says that nobody has checked its keys.
- **What isn't known:** On a 197A, the dB key and the buttons for V, ohms and A. On a 175 and a 195A, any key.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Say so in `dmm_measure` and on the page, and take the half sentence out of the 195's `unsure`.
