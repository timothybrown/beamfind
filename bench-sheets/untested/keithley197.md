# Keithley 197, 197A, 175 and 175A (`keithley197`)

[How to use this list](README.md). The pages are those of the 197's interface manual, 1973-901-01 Rev C. Nobody has tried the driver on a real meter, and there's no bench sheet for it yet, so each entry says what it takes. The names that begin with `keithley-` are for the other old Keithley meters too.

## keithley197-word

- **What we do:** Only a status word that begins with 197 or 175 is taken for one of these meters.
- **What isn't known:** Whether a 197A says 197. The manual is for both and shows only that. And whether the word always comes first after `U0X`. If a reading comes in its place as Beamfind connects, it doesn't ask again before the user approves a `bench_identify_network`.
- **What settles it:** The first answer of a real 197A to `bench_identify_network`, and ten calls of `dmm_status` in a row.
- **If it turns out fine:** Set `name_seen` in the row, and take this entry out.

## keithley-first-after-t1

- **What we do:** `dmm_measure` waits 1 s after its settings and throws the first reading away. That takes about 1.5 s.
- **What isn't known:** Whether the first reading after `T1` is a new one, and whether `T1` ends a measurement that's under way. The manual says only that being asked to talk starts one (p. 4-6).
- **What settles it:** A battery in place of the cell, swapped right before a `dmm_measure`, ten times, on a driver that keeps the first reading.
- **If it turns out fine:** Take the wait and the first `_listen` out of `_order`.

## keithley-read-may-be-old

- **What we do:** Each reading of `dmm_read` is marked as one that may be old. It takes two unless it's asked for another number, and a note says to go by the last.
- **What isn't known:** Whether a finished reading waits in the meter until somebody asks, or whether asking always starts a new one. The 175's specifications give 0.7 s from the trigger to the first byte in `T0` too, which speaks for a new one.
- **What settles it:** `dmm_read` with ten readings, after the cell was swapped for the battery. The first one is the one to look at, and how long each took.
- **If it turns out fine:** Set `may_be_arbitrarily_old` to False in `read_sample`, change `MAY_BE_OLD` and the words of the tool, and let it take one reading.

## keithley-display-runs

- **What we do:** At its end `dmm_measure` puts the trigger back and asks for one more reading, which it throws away. That takes about 0.5 s.
- **What isn't known:** Whether the display goes on by itself after `T0` alone.
- **What settles it:** A look at the display after a `dmm_measure`, with the voltage changing, on a driver without that last reading.
- **If it turns out fine:** Take the `ctx.listen` out of `_run_again`.

## keithley-rel-baseline

- **What we do:** For `rel` true, `dmm_measure` switches REL off with the settings and on in a message of its own. It takes the first reading with a `Z` for the one that was stored, and allows one other before it. After an overload, or without one, it switches REL off again and ends the call.
- **What isn't known:** Which reading `Z1` stores, whether that one comes with a `Z`, and what `Z1` does while REL is on.
- **What settles it:** On a cell, `dmm_measure` with `rel` true and three readings. All should be about 0. Then with the battery and `rel` left out: the difference of the two.
- **If it turns out fine:** The check stays, since an overload can't be stored. If `Z1` alone stores a new reading, the settings can have it.

## keithley-overflow

- **What we do:** After an `O` anything is taken for an overload, and never shown.
- **What isn't known:** What a real meter sends there.
- **What settles it:** The battery on the 2 V range, and the reply in `bench_log`.
- **If it turns out fine:** Give `_OVERFLOW` the form that came.

## keithley-auto-overload

- **What we do:** An overload in autorange comes with a note that the meter may still have been looking for its range.
- **What isn't known:** Whether one measurement on `T1` is enough to find the range.
- **What settles it:** `dmm_measure` with the range auto, right after a change from the shorted leads to the battery, a few times.
- **If it turns out fine:** Take out `STILL_RANGING`.

## keithley-remote-keys

- **What we do:** The tools say that the RMT sign stays on, and that nobody has checked whether the keys work then.
- **What isn't known:** Whether they do. The interface has no remote and local function of its own by its table (p. 3-6), which speaks for it.
- **What settles it:** After a `dmm_status`, REL, a range button and a function button at the panel.
- **If it turns out fine:** Say so in `dmm_measure`, and take the half sentence out of `unsure`.

## keithley-lf-after-x

- **What we do:** Each string goes out with a line feed after its `X`, as every message of Beamfind's does.
- **What isn't known:** Whether the meter ignores it. If it kept it for the next string and didn't know it, it would ignore that one.
- **What settles it:** Any two `dmm_status` calls in a row that both answer.
- **If it turns out fine:** Take this entry out.
