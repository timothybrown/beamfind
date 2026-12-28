# ITECH IT8500+ (`itech_it8500`)

[How to use this list](README.md). "The sheet" is [bk-8500.md](../bk-8500.md), which is for both makes. U is ITECH's *IT8500plus Series User Manual*, version 2.2, and F its *IT8500+ Series Frame Format* guide, 8500-401 version 1.1. **It works on the BK's driver,** so [most of that list](bk_8500.md) holds here too.

## itech-name

- **What we do:** The load is asked who it is with a command from BK's manual (0x6A, p. 69). Its answer has room for five characters of the name, which we take for those behind the IT, such as `8511+` or `8511A`. Any other name is refused.
- **What isn't known:** Whether every IT8500+ answers it, and how it writes its name. ITECH's guide doesn't have this command. An older ITECH without the plus may say the same, `8512A` for one.
- **What settles it:** That setup could add the load at all, and the sheet, step 1.
- **If it turns out fine:** Give the names that were seen in the model's row. If one doesn't answer, it can't be used, and the page has to say so.

## itech-amps-unit

- **What we do:** The amps shutoff is set in steps of 0.1 mA, as all other amps. As long as the model isn't confirmed, the prompt says that nobody has checked this unit, and that it may act only at ten times the amps. The page, setup and the sheet have people check it at the panel before the first turn-on.
- **What isn't known:** The unit of that command (0x80). F gives none.
- **What settles it:** The sheet, step 3, with nothing drawing, and then step 8.
- **If it turns out fine:** Take out the prompt's sentence, point 4 of the page, the check in setup and the sheet's step 3.

## itech-amps-delay

- **What we do:** Its delay is set to 1, which we take for a second, and the prompt says so.
- **What isn't known:** The unit of that command (0x82), and the lowest value that it takes. F gives neither. The panel shows seconds (U p. 25).
- **What settles it:** The sheet, step 3 for the unit and step 8 for the time.
- **If it turns out fine:** Say the time that was seen in `trip_time`. If it takes 0, weigh that against a shutoff by the first peak of a turn-on.

## itech-shutoff-order

- **What we do:** The limit for amps that a BK has (0x24) is set to the same value as the shutoff. The prompt says that the load shuts off above it.
- **What isn't known:** Whether the load holds at that limit first. Its current would then stay just at the value, and the shutoff acts only above it (U p. 41), so it might never act. U p. 41 has a limit only at 110 % of the range. And at which of the two its warning for amps comes on.
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** If it shuts off, only the simulator's entry changes. If it holds, either set that limit a little higher than the shutoff, or let the prompt say that it holds.

## itech-shutoff-flag

- **What we do:** Beamfind goes by the warning for amps in the load's status answer (0x5F). While the input reads on, it says that the load holds at its amps. Once the input reads off, it says that the load shut itself off, and refuses a turn-on until it was switched off and on.
- **What isn't known:** Whether that warning stays there after a shutoff. U p. 41 says that it stays until it's reset. F p. 21 has it in this answer, and says nothing of how long.
- **What settles it:** The sheet, step 8: `ocp` is still true 5 seconds later.
- **If it turns out fine:** Only the simulator's entry changes. If the warning goes by itself, Beamfind sees only that the input went off, and the page has to say so.

## itech-watts-hold

- **What we do:** The prompt says that at its watts it holds and goes on drawing. Its shutoff for watts is left alone.
- **What isn't known:** Whether the limit that Beamfind sets (0x26) is the one that holds (U p. 42), and whether the shutoff for watts is always on. F has no command that switches it.
- **What settles it:** The sheet, step 13.
- **If it turns out fine:** Drop the doubt from the simulator's entry. The prompt's sentence stays.

## itech-power-on

- **What we do:** The page and setup ask for POWER-ON at RST, since SAV0 may bring a saved "on" back.
- **What isn't known:** Whether it does. U pp. 23 and 25 say that memory 0 decides the state of the input, and not whether "on" is saved there.
- **What settles it:** The check at the sheet's end, which works without Beamfind.
- **If it turns out fine:** If it stays off, take the point out of setup and off the page.
