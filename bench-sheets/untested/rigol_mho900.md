# Rigol MHO900 and MHO98 (`rigol_mho900`)

[How to use this list](README.md). "The sheet" is [scope-mho900.md](../scope-mho900.md). PG is Rigol's *MHO900 Programming Guide*, PGA461012-1110, and UG its *MHO900 User Guide*, UGA46102-1110. In all else these scopes have the [DHO800's driver](rigol_dho800.md), and its entries hold here too.

## mho900-usb-id

- **What we do:** Beamfind looks for these scopes under `1ab1:0452`, and with the generator's driver under `1ab1:0517` too, which a Rigol DS1000Z-E has. The name that the scope gives decides.
- **What isn't known:** Whether each model has that. One owner's MHO98 had 0452. Another's project names 0517, without saying that anybody saw it there.
- **What settles it:** The sheet, step 1, over USB.
- **If it turns out fine:** Take the tag out, and the paragraph off the page. If it's another ID, correct the rows and INSTRUMENTS.md.

## mho900-mixed-channels

- **What we do:** If the trigger is on a channel that's off, or may be, each result with a channel above it begins with a warning.
- **What isn't known:** Whether the points of the screen are mixed up then, too. An owner's MHO98 on 00.01.00 gave the wrong channel's points from its memory.
- **What settles it:** The sheet, step 9.
- **If it turns out fine:** If the screen's points are right, take the warning out of `_doubt` in `rigol_mho900.py`, and the point off the page. If they're wrong, refuse such a read.

## mho900-clipped

- **What we do:** Points close to the ends of their range get a note that they may be cut off. The DHO800's own last codes count as cut off, as there.
- **What isn't known:** Which code a point above the range gets. One owner's overdriven input read 65495, a little below the last one.
- **What settles it:** The sheet, step 10.
- **If it turns out fine:** Put the codes that were seen in `rails`, and take the note out.

## mho900-no-generator-option

- **What we do:** The user says whether the scope has the generator option, and that picks the driver. An MHO98 always has it. The plain driver never asks about the generator.
- **What isn't known:** What a scope without the option answers when it's asked about GI. If it gives no answer, only a turn-off would go on, and that never reads off. The way out is then to remove the scope and add it with the other driver, as the page says.
- **What settles it:** No step yet: with `rigol_mho900_s` on a scope without the option, `scope_status()` either works or is refused.
- **If it turns out fine:** If it answers `0`, one driver is enough, and the question in setup can go.

## mho900-two-outputs

- **What we do:** A Bode plot counts as on for both outputs. Each turn-off ends it first, and then sends an OFF to the output. Off means that both read off.
- **What isn't known:** Whether the scope carries out an OFF at any time, which output a Bode plot uses, and whether its end leaves both as they were before.
- **What settles it:** The sheet, steps 12 to 14.
- **If it turns out fine:** Take `UNCHECKED` out of `scope/with_generator.py`, once the other families are settled too.

## mho900-answers-in-time

- **What we do:** With the generator's driver, points may take 5 s and a picture 10 s, since a turn-off waits for them.
- **What isn't known:** How long a real scope takes. One owner's picture took 1.3 s over USB, and another's 1.9 s over a network.
- **What settles it:** The sheet, step 11.
- **If it turns out fine:** Shorten both to a little more than what was seen.

## mho900-network

- **What we do:** The scope's own network port is marked as not tried, and the page says that an owner had trouble with it.
- **What isn't known:** Whether Beamfind works over it. One owner's program hung over this protocol (VXI-11) and uses another one now.
- **What settles it:** No step yet: the sheet is for USB.
- **If it turns out fine:** Take the sentence off the page.
