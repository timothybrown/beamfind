# Tektronix TDS 540C, 754C and 784C (`tek_tds`)

[How to use this list](README.md). The driver is confirmed on a TDS 784C with firmware v5.0e, so this is only what's still open. "The sheet" is [scope-tds.md](../scope-tds.md).

## tek-tds-fit-to-screen

- **What we do:** Beamfind refuses a new recording while the scope's Fit to Screen is on.
- **What isn't known:** How long a record is then, and what the scope gives as its time per division. By the specifications a record is ten divisions, whatever its length (070-9874-02, p. 2-4).
- **What settles it:** No step yet. Beamfind refuses the recording, so it takes a program of its own.
- **If it turns out fine:** Take Fit to Screen out of `_NOT_A_SINGLE`, have `record_place` and the limit in `check_single` count with ten divisions while it's on, and correct the page.

## tek-tds-fast-limits

- **What we do:** With Repetitive Signal on, Beamfind refuses a recording below a time per division that hangs on the model and the channels.
- **What isn't known:** Whether the TDS 540C's and 754C's limits are right. The 784C's were measured, and the others follow from their sample rates (070-9874-02, p. 2-10).
- **What settles it:** No step yet. Step 16 of the sheet is far below every limit.
- **If it turns out fine:** Take the page's sentence on it out. If a limit is lower, correct `_RATES` and the page's table.

## tek-tds-540c-picture

- **What we do:** Beamfind asks a TDS 540C for a black-and-white bitmap, and the page says that nobody has seen one come through.
- **What isn't known:** Whether its picture comes, and in the form that Beamfind reads.
- **What settles it:** The sheet, step 3, on a TDS 540C.
- **If it turns out fine:** Take the sentence off the page and out of INSTRUMENTS.md.

## tek-tds-other-models

- **What we do:** Every other TDS model is refused.
- **What isn't known:** Whether they work with this driver. Tektronix's programmer manual is for ten more, such as the TDS 684B, but nobody has held their limits against it or tried one.
- **What settles it:** No step yet: the model has to be added first, from its specifications, and then the sheet can be run.
- **If it turns out fine:** Give the model a row in `_ROWS` and its rates in `_RATES`, and correct the page, the sheet and INSTRUMENTS.md.
