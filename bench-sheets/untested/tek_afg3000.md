# Tektronix AFG3021B (`tek_afg3000`)

[How to use this list](README.md). "The sheet" is [generator.md](../generator.md). PM is Tektronix's *AFG3000 Series Programmer Manual*, 077-0743-02. What's only about the network port and GPIB is in [the AFG2021's list](tek_afg.md) too: `afg-panel-over-link` and `afg-cut-upload` hold for both.

## afg3000-panel-lock

- **What we do:** The notice and the page say that we aren't sure whether the panel locks while Beamfind uses the generator.
- **What isn't known:** Whether it does over USB. The AFG2021's doesn't.
- **What settles it:** The sheet, step 14: whether the channel's On key works.
- **If it turns out fine:** Take out `unsure`, and the doubt on the page. "Press Cancel twice if locked" stays, since somebody can lock the panel.

## afg3000-trigger-out

- **What we do:** Beamfind says that Trigger Out may run with CH1 off. The approval, the status, the pages and setup say so, and to expect up to 5 V.
- **What isn't known:** Whether it does, and how high it goes. The manuals say TTL, give no highest voltage and don't say that it stops.
- **What settles it:** The sheet, the second question of step 8, with a scope.
- **If it turns out fine:** Put what was seen into `_trigger_out` and `fixed_outputs`, on both pages and into the generator's section in `src/beamfind/guides/setup.md`.

## afg3000-ranges

- **What we do:** Beamfind checks the manuals' ranges itself before it sends a setting. Where two pages differ, it takes the narrower one. So it refuses a phase over 180° and a sweep of all but four shapes.
- **What isn't known:** What the generator does with a value out of range. One page says that it takes a default value instead, another has an error for it (PM pp. 2-5 and 3-15).
- **What settles it:** No step yet. Beamfind sends no such value that it knows of, so it takes a program of its own.
- **If it turns out fine:** If it refuses one and changes nothing, as the AFG2021 does, take out `range_problem` and leave the ranges to the generator. The page's table can stay.

## afg3000-usb-link

- **What we do:** Over USB it gets a plain connection, without the repair that the AFG2021's gets as it opens. It gets no USB clear, except as a stop's last resort. After a lost reply only a turn-off gets through.
- **What isn't known:** Whether it gets out of step after a lost reply, as the AFG2021 does, and what puts that right.
- **What settles it:** No step yet. Steps 15 and 16 of the sheet pull the cable, which is something else.
- **If it turns out fine:** If it's like the AFG2021, give it `TekAFGTransport` and that one's `identity_sequence`. `check_driver` refuses both on a model from its manual, so that rule would change too.

## afg3000-name-and-id

- **What we do:** Beamfind looks for it under the USB ID `0699:0346`, and only as `AFG3021B`. One that says `AFG3021` is refused, with the line that we need.
- **What isn't known:** Both. The ID is from other people's programs, and the one reply that the manual prints says `AFG3021` (PM p. 2-28).
- **What settles it:** The sheet, step 1, over USB. If the generator is refused or not found before that, setup has what we need.
- **If it turns out fine:** Take the point out of INSTRUMENTS.md, and what `unlisted` adds. If it says `AFG3021`, give its row that name.

## afg3000-links

- **What we do:** The network port and GPIB are marked as not tried, and the page says so, for the turn-off too.
- **What isn't known:** Whether Beamfind works over them.
- **What settles it:** The sheet, part 6 for the network port and part 7 for GPIB.
- **If it turns out fine:** Take `untried=True` out of that one in `reached_by`, and correct the page.
