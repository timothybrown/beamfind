# Keithley 195A and 195 (`keithley195`)

[How to use this list](README.md). The pages are those of the 195A's instruction manual, 195A-901-01 Rev F. "The sheet" is [meter-keithley.md](../meter-keithley.md), and [the page](../../guide/keithley-197-195.md) is for the 197 too. Nobody has tried the driver on a real meter. **A 197A has settled some of what they share, but only for itself** (2026-12-27). Those entries are here now, with what it showed. Two more, the first reading after the settings and an overload in autorange, are in [keithley197.md](keithley197.md).

## keithley195-word

- **What we do:** A status word is known by 195A or 195, a space and 18 characters. A digit that the manual's table doesn't have is given as unknown. Only with an unknown function, or in temperature, no setting goes out.
- **What isn't known:** What a real one sends there, whether the word always comes first after `U0X`, and whether every 195A says 195A. One owner's began with 195.
- **What settles it:** The sheet, steps 1 and 2.
- **If it turns out fine:** Set `name_seen` in the row, and take this entry out.

## keithley195-auto-digit

- **What we do:** With `range` auto, `dmm_measure` takes any range in the status word after it. `dmm_status` gives the range that the word has, or auto if it has 0.
- **What isn't known:** Which of the two a 195A gives. By its table it's 0 (p. 4-15). A 197A has the same in its manual, and gives the range in use.
- **What settles it:** The sheet, step 1, with AUTO lit.
- **If it turns out fine:** If it's 0, ask for it: in `_measure`, compare the range in auto too.

## keithley-read-may-be-old

- **What we do:** On a 195, 195A and 175 each reading of `dmm_read` is marked as one that may be old, and a note says to go by the last. On a 197 in `T0` the note says half a second.
- **What isn't known:** How long a finished reading waits in the meter, and whether it's sent only once. On a 197A the next one replaces it, about three times a second, and each goes out once. If a 195A sends one twice, what `dmm_measure` gives has still begun after the settings.
- **What settles it:** The sheet, steps 4 and 5.
- **If it turns out fine:** Give the model's row its `waits_s`. Once all have one, take out `MAY_BE_OLD`.

## keithley195-overload-freeze

- **What we do:** The meter wakes up in `T6`, so the first `dmm_measure` after that sends `T0`, and the meter stays there. The tool and the page say what to do if it stands still.
- **What isn't known:** Whether an overload may freeze it at that `T0`. A 197A froze when `T0` followed `T1` after an overload (2026-12-27, 3 times out of 7): one more reading, then no answer until it was switched off and on.
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** Take out the sentences in `dmm_measure` and on the page.

## keithley-rel-baseline

- **What we do:** For `rel` true, `dmm_measure` switches ZERO off with the settings and on in a message of its own. It takes the first reading with a `Z` for the one that was stored, and allows one other before it.
- **What isn't known:** Whether that one comes with a `Z`. On a 197A it does, and it's 0 already.
- **What settles it:** The sheet, step 9.
- **If it turns out fine:** The check stays, since an overload can't be stored. Take the tag out.

## keithley-overflow

- **What we do:** After an `O` anything is taken for an overload, and never shown.
- **What isn't known:** What a 195A sends there. A 197A sends `ODCV+9.99999E+9`.
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** Give `_OVERFLOW` that form.

## keithley-remote-keys

- **What we do:** The 195A's tool and the page say that nobody has checked whether its keys work with REMOTE on.
- **What isn't known:** Whether they do, on a 195A and on a 175. On a 197A the buttons for V, ohms and A, AC/DC and the ranges work, and REL and dB don't.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Say so in `dmm_measure` and on the page, and take the half sentence out of `unsure`.

## keithley-lf-after-x

- **What we do:** Each string goes out with a line feed after its `X`, as every message of Beamfind's does.
- **What isn't known:** Whether a 195A ignores it. A 197A does.
- **What settles it:** The sheet, step 2.
- **If it turns out fine:** Take this entry out.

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

## keithley195-current

- **What we do:** `dmm_measure` measures current by the manual's codes and ranges. After each change into, within or out of current the result says that this may have opened the circuit in the AMPS jack.
- **What isn't known:** Whether the readings are right, and whether each of those changes opens the circuit. Relays in it do move (pp. 7-12 to 7-14).
- **What settles it:** The sheet, step 14, for the readings. No step yet for the circuit: that takes a scope on one made for it.
- **If it turns out fine:** Take out this entry once the readings are confirmed.

## keithley195-no-option

- **What we do:** If the meter doesn't go to AC volts or current, no reading is given, and the refusal names the Model 1950 option. For current the function goes out alone first, so that no range is set in another function.
- **What isn't known:** What `F1`, `F3` and `F4` do on a meter without it. The panel's AC and AMPS keys show NO OP (p. 2-5).
- **What settles it:** The sheet, step 13, on a 195A without the option.
- **If it turns out fine:** Say in the refusal what the display shows then.
