# Fluke 8845A and 8846A, Tektronix DMM4040 and DMM4050 (`fluke8846a`)

[How to use this list](README.md). "The sheet" is [meter8846a.md](../meter8846a.md). Pages are those of Fluke's *8845A/8846A Programmers Manual*, Rev. 3, and with a U those of Tektronix's *Users Manual*, 077-0361-00. The driver is the [HP 34401A's](hp34401a.md) with what differs, so what that list says of old replies, errors from opening the port and the panel over RS-232 holds here too.

## fluke8846-links

- **What we do:** Both ways to the meter, a serial cable and an adapter, are marked as not tried.
- **What isn't known:** Whether Beamfind works over each of them. An owner's 8846A answered over its network port, which Beamfind can't use.
- **What settles it:** The sheet, once over each. Step 1 asks which one it was.
- **If it turns out fine:** Take `untried=True` out of that one in `reached_by`.

## fluke8846-line

- **What we do:** Beamfind waits 0.3 s after each setting and each reading, as for the 34401A. The page asks for COMPUTER, no flow control, and LF or CR LF.
- **What isn't known:** Whether these meters lose a line that comes too soon. Their manual says that they work off what comes in order (p. 19).
- **What settles it:** No step yet for a shorter wait. Step 4 can only show whether 0.3 s is enough.
- **If it turns out fine:** Give the driver a `line_framing` of its own with a shorter wait.

## fluke8846-replies

- **What we do:** Beamfind takes temperature by three names, a reading with 8 decimals or as in the manual with 4, an overload with or without its sign, and any number with a point as the SCPI version.
- **What isn't known:** Which of them a real one gives. An owner's 8846A gave 8 decimals, and the manual's example has 4 (p. 22). It shows an open diode without a sign (p. 39), and `FRON` in quotes (p. 51), so Beamfind takes both forms of each.
- **What settles it:** The sheet, steps 5, 6 and 9.
- **If it turns out fine:** Keep the ones that were seen in `_own_name`, `reading_form`, `version_form` and `sides`.

## fluke8846-ranges

- **What we do:** An 8845A gets 100 Ω to 100 MΩ, and no 100 µA and 1 mA for AC. The others get all ranges. A range that doesn't read back as asked stops the call.
- **What isn't known:** Whether that's right for each model. The 8845A's are by an owner's notes on Fluke's specifications. Older meters lack 400 mA (U p. 3-3), and their small jack says 100 mA. Whether one with that label and newer firmware takes 400 mA is by an announcement of Fluke's alone.
- **What settles it:** Steps 2, 3 and 14 of the sheet, for that model.
- **If it turns out fine:** Correct `_BY_MODEL`, and the page.

## fluke8846-fixed-range

- **What we do:** Before a fixed range Beamfind switches the automatic one off, unless it's off already.
- **What isn't known:** Whether a fixed range does that by itself, as on the 34401A. The manual doesn't say (p. 44).
- **What settles it:** No step yet, since Beamfind never sends the one without the other.
- **If it turns out fine:** Take the `.range.auto` step out of `_range_steps`.

## fluke8846-auto-current

- **What we do:** Beamfind never sets an automatic range for current, and asks for a fixed one.
- **What isn't known:** Whether an automatic range stays on the jack that's in use. The panel has a key for each jack (U pp. 4-12 and 4-14), which suggests it.
- **What settles it:** The sheet, step 15.
- **If it turns out fine:** If it stays, let `measure` take `"auto"`: a fixed range of the bench file's jack first, then automatic.

## fluke8846-amps-jacks

- **What we do:** The page, setup and each status say that the amps jacks probably conduct to LO in every function.
- **What isn't known:** Whether they do. It's a guess from the 34401A.
- **What settles it:** The sheet, step 16.
- **If it turns out fine:** If they're open outside current, take the warning out of `jack_conducts`, `unsure`, the page and `src/beamfind/guides/setup.md`. If they always conduct, take out "probably".

## fluke8846-null-stays

- **What we do:** With null on, or not readable, Beamfind refuses a change of function.
- **What isn't known:** Whether null stays on over the change. The manual says that a math function stays until another one or power-off (p. 51).
- **What settles it:** The sheet, step 10.
- **If it turns out fine:** If the meter switches it off by itself, take `_steps` out of the driver.

## fluke8846-second-display

- **What we do:** Setup asks for the second display to be off, and a change of function that didn't take names it.
- **What isn't known:** Whether it keeps the meter from changing its function. Error 223 is for two functions that don't go together (p. 98).
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** Take out `_reads_otherwise`, and the sentence in setup and on the page.
