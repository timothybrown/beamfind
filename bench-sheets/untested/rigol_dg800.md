# Rigol DG800 and DG900 (`rigol_dg800`)

[How to use this list](README.md). "The sheet" is [rigol-dg800.md](../rigol-dg800.md). PG is Rigol's *DG800 Programming Guide* (PGB11100-1110), UG the *DG800 User's Guide* (UGB11102-1110), and DS the two data sheets.

**The driver is the DG1000Z's with what differs, so [that list](rigol_dg1000z.md) holds here too,** but for `dg1000z-gated-unknown`, `dg1000z-2mv-at-50` and `dg1000z-pa1011`. Each of its waits and refusals comes from owners of a DG1022Z. A report on a DG800 settles them only for this driver: then give it an attribute of its own.

## dg800-usb-id

- **What we do:** Beamfind takes a generator with the USB ID `1ab1:0643` and one with `1ab1:0642`.
- **What isn't known:** Whether a DG900 from the factory has the first one, too. Five owners of a DG800 saw it. Rigol's guide prints the second one (UG p. 3-2), which is the DG1000Z's.
- **What settles it:** The sheet, step 1: `bench_scan` shows it.
- **If it turns out fine:** Take `other_ids` out of the driver.

## dg800-usb-lan

- **What we do:** Beamfind connects over a network by VXI-11, and says that nobody has tried it.
- **What isn't known:** Whether a stop gets through as on an instrument with a port of its own. Two owners' programs used that way with a USB network adapter.
- **What settles it:** The sheet, part 5, with such an adapter.
- **If it turns out fine:** Take `untried=True` from `Vxi11` in the driver, and the sentence off the page.

## dg800-off-without-mode

- **What we do:** An output counts as off if its switch says OFF. On the DG1000Z its output mode is asked too.
- **What isn't known:** Whether a signal at the back can let the output's signal out while its switch is off. The guides have no gate but a burst's (PG p. 2-59). The introduction to the output commands names an output mode, and has no command for it (PG p. 2-43).
- **What settles it:** The sheet, step 8: a gated burst with nothing at the back, with both polarities of the gate, and the switch off.
- **If it turns out fine:** Nothing to do. If something comes out, count an output with a gated burst as unknown.

## dg800-advanced-waveforms

- **What we do:** Before each setting and each turn-on, Beamfind asks both channels whether Sequence is on and which waveform they have. With an advanced one on either, or two answers that don't name the same waveform, only a turn-off goes out, and the status gives no levels.
- **What isn't known:** What the generator answers in PRBS and RS232, whether the other channel really follows (UG p. 2-30), and whether a new waveform on one channel ends it on both.
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** Put the answers into `_ordinary` and the simulator, and take the doubt out of `unsure` and off the page. If the other channel doesn't follow, let `coupling` leave them out.

## dg800-second-channel

- **What we do:** Beamfind asks a DG811, DG821 or DG831 how many channels it has. With two, and only CH1 in the bench file, nothing but a turn-off goes out, and each stop names CH2. So does one that comes before the question.
- **What isn't known:** What `*IDN?` and `:SYSTem:CHANnel:NUMber?` give once Rigol's option is there (PG pp. 2-24 and 2-144).
- **What settles it:** The sheet, step 2, on a generator with that option.
- **If it turns out fine:** Nothing to do. If the name changes with the option, take `added` out of the rows, and `_has_second` out of the driver.

## dg800-pulse-hold

- **What we do:** With a pulse, the width or the duty cycle goes out behind the frequency. While the channel is on, a new frequency has to fit with either one kept, and goes out by itself.
- **What isn't known:** Which of the two stays as the frequency changes. The guide has no question for it. The panel has one of them highlighted, the duty cycle from the factory (UG p. 2-101).
- **What settles it:** The sheet, step 6.
- **If it turns out fine:** If one of them always stays, say so in `pulse_hold`, and take `setting_order`, `_pulse_problem` and the pulse in `live_problem` out of the driver.

## dg800-level-limit

- **What we do:** Beamfind doesn't ask whether the generator's own level limit is on. A level that it cuts doesn't read back, and that's an error.
- **What isn't known:** Whether the readback shows the cut (UG p. 2-82).
- **What settles it:** No step yet. At the panel, with both outputs off: Level Limit on with 1 V and −1 V, then `gen_configure` with 4 Vpp.
- **If it turns out fine:** Nothing to do. If the readback shows what was asked for, the output only gives less.

## dg800-1mv

- **What we do:** The least amplitude is 1 mVpp at 50 Ω and 2 mVpp at High Z (DS p. 8).
- **What isn't known:** Whether that's right. The programming guide has 2 mVpp and names no load (PG p. 2-138).
- **What settles it:** No step yet. At the panel, with both outputs off: a load of 50 Ω and an amplitude of 1 mVpp. What does the screen show?
- **If it turns out fine:** Nothing to do. If it takes only 2 mVpp, take `minimum_amplitude` out of the row.
