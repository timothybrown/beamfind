# Tektronix TDS1000B to TBS1000B (`tek_tds2000`)

[How to use this list](README.md). "The sheet" is [scope-tds2000.md](../scope-tds2000.md). PM is Tektronix's programmer manual, 077-0444-03.

## tds2000-count

- **What we do:** Before each new recording Beamfind moves a channel by 0.2 divisions and back, which should set the scope's count to 0. The notice and the page say that we aren't sure of that.
- **What isn't known:** Whether the count goes to 0 then. The manual says it of a new position (PM p. 2-41). On a TDS 784C, writing the same position again is enough.
- **What settles it:** The sheet, steps 7, 10 and 13. Whether the same position is enough here has no step.
- **If it turns out fine:** Take the doubt out of `unsure` and off the page. If the same position turns out to be enough, `zero_count` can write only that, as in `tek_tds.py`, and `_STEP_DIV` goes.

## tds2000-picture

- **What we do:** The page and the sheet say that a TBS1000B may give no picture.
- **What isn't known:** Whether it has the bitmap that Beamfind asks for. The manual says both (PM pp. 2-98 and 2-99).
- **What settles it:** The sheet, step 3, on a TBS1000B.
- **If it turns out fine:** Take the sentences off the page and out of step 3.

## tds2000-usb-ids

- **What we do:** Beamfind finds a scope by the USB product numbers that people have published. The page says what to do if it doesn't know yours.
- **What isn't known:** The numbers of the models without one in [the list](../../INSTRUMENTS.md#tektronix-tds1000b-to-tbs1000b-tek_tds2000-driver). Tektronix's manuals have none.
- **What settles it:** The sheet, "Before the first call": the line from `lsusb`.
- **If it turns out fine:** Give the model its number in `_ROWS` and in INSTRUMENTS.md. Once no model lacks one, the paragraph on the page can go.
