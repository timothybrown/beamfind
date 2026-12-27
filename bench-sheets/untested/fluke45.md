# Fluke 45 family (`fluke45`)

[How to use this list](README.md). "The sheet" is [meter.md](../meter.md). Our own DMM4020 with firmware 2.5 D2.0 has settled the rest. Nobody has tried a Fluke 8808A or a real Fluke 45.

## fluke45-probe-acdc

- **What we do:** Every change into or out of combined AC+DC current asks for approval, also with the lead in the 10 A jack. For DC and AC current alone Beamfind checks the jack instead.
- **What isn't known:** Whether that check works in AC+DC current: whether the meter takes the 2 A range there only with the lead in the 10 A jack. For DC and AC current our DMM4020 has shown it.
- **What settles it:** No step yet. It takes `RANGE` in AC+DC current with the lead in each jack in turn.
- **If it turns out fine:** Give `PROBE_RANGE` a line for it, and let `effects.py` treat it like DC and AC current. Then the page's sentence and what the tools say of it change.

## fluke45-two-queries

- **What we do:** On the Fluke 45's commands Beamfind doesn't ask for the second display's range or the value that REL takes off. The status leaves both open.
- **What isn't known:** Whether a Fluke 45 answers `RANGE2?` and `RELSET?`. Both have been tried only on the DMM4020's own commands.
- **What settles it:** No step yet. Beamfind sends no query that wasn't tried on these commands, so it takes a program of its own.
- **If it turns out fine:** Add the two to the catalog's `verified_by_profile` for `fluke45`, and take the look at the profile out of `_secondary_range` and `_configuration`. Then correct INSTRUMENTS.md.

## fluke45-cable

- **What we do:** The page says that an ordinary USB-serial adapter needs a crossed cable to the DMM4020, that we haven't tried one, and that we don't know which cable the 8808A needs.
- **What isn't known:** Just that. We use the USB cable that came with our DMM4020.
- **What settles it:** The sheet, step 1, which asks for the cables. If the meter answers, they're right.
- **If it turns out fine:** Name the cables that worked on the page, and take the doubt out.
