# Siglent SDM3045X, SDM3055, SDM3065X, SDM4055A and SDM4065A (`siglent_sdm`)

[How to use this list](README.md). "The sheet" is [meter-sdm.md](../meter-sdm.md), and "the page" [siglent-sdm.md](../../guide/siglent-sdm.md). PG is Siglent's *SDM Series Programming Guide*, EN02A, and UM the *SDM3055 User Manual*, EN03B. RM is the *SDM4000A Remote Manual*, EN01A, for the last two. Some of the code is in the class that the Keysight 34461A's and the HP 34401A's drivers use too.

## sdm-read-is-new

- **What we do:** The notice and the page say that we aren't sure whether each reading is a new measurement on every firmware.
- **What isn't known:** Whether `READ?` always starts a measurement, also on old firmware and with Probe Hold on. PG says so on p. 43, but the page on `READ?` itself (p. 21) describes a command that reads stored ones. RM has the same two (pp. 22 and 7). Siglent changed a `READ` that didn't match the guide in an SDM3045X's firmware of 2023. Several numbers in one answer end the connection, but one old number would pass.
- **What settles it:** The sheet, steps 6 and 12.
- **If it turns out fine:** Take the first half of the doubt out of `unsure` and off the page.

## sdm-last-unit

- **What we do:** Beamfind gives the meter's last reading (`latest`) only if its unit is one that we'd expect for the function, or dB or dBm with those on. Otherwise it refuses it and says to take a fresh one.
- **What isn't known:** How the meter spells its units. The guide shows only `VDC` (PG p. 53). We also don't know what it gives with dB or dBm on: if that's still volts, `latest` is refused then.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Cut `_LAST_UNITS` in `_scpi_meter.py` down to what a real one gave, once the other meter's list has settled it too.

## sdm-current

- **What we do:** Beamfind measures current by the guide's commands and ranges, on an SDM3000 without the 10 A one. After each change into, within or out of current the result says that this may have opened the circuit in the amps jack.
- **What isn't known:** Whether the readings are right, and whether a circuit in the amps jack stays closed when the function or the range changes. No manual of Siglent's says so. One page of the guide has no 10 A for the range command (p. 71), and an older one lists it. RM lists it for the SDM4000A (p. 44), without that sentence. By Siglent's data sheets an SDM4000A changes between 10 A and its lower ranges by itself, and nothing says what that does to the circuit.
- **What settles it:** The sheet, step 14, for the readings. No step yet for the circuit: that takes one made for it and a scope.
- **If it turns out fine:** Take out this entry once the readings are confirmed. If no change opens the circuit, take the note off for these meters: `_send` in `_scpi_meter.py`.

## sdm-second-display

- **What we do:** Beamfind can't see the second display. The descriptions of `read` and `measure`, the notice, the page and the SDM's points in `src/beamfind/guides/setup.md` ask to have Dual switched off, and the description of `status` says that Beamfind can't see it.
- **What isn't known:** What `FUNC?` says while the second display shows current, and whether remote ends Dual. PG has no word for it. The two ranges can't be set apart (UM p. 22), or the second one's is automatic (the SDM3045X's user manual, p. 10). So a setting from Beamfind might change the shunt.
- **What settles it:** The sheet, step 13.
- **If it turns out fine:** If `FUNC?` shows it, or remote ends Dual, take the sentences out of all of these, `unsure` and `untested_sentence` among them. If neither does, they stay, and only the doubt goes.

## sdm-panel-stays

- **What we do:** An SDM3000's panel is never given back. A result says that it stays in remote until Shift is pressed. An SDM4000A gets `SYST:LOC` (RM p. 65) at the end of each call, and the page warns that this erases a data log kept in its memory.
- **What isn't known:** Whether any command gives it back. PG has none, and owners found only `*RST`, which resets everything. Of the SDM4000A, whether its command works, and what it does to a log.
- **What settles it:** The end of the sheet, "After the report", where the person sends `SYST:LOC` with a program of their own. For an SDM4000A step 1.
- **If it turns out fine:** Add the command to the catalog as `local`, and take `gives_back` out. `not_given_back` then needs the 34461A's words for a function that can't be read.

## sdm-no-error-list

- **What we do:** Beamfind asks the meter for no errors. It reads each setting back.
- **What isn't known:** Whether every model answers `SYST:ERR?`. PG doesn't have it. One owner's SDM3055X-E answered it, which is a model that we don't support.
- **What settles it:** "After the report" on the sheet, with a program of the person's own.
- **If it turns out fine:** Add the question to the catalog as `system.error`, and take `error_list` out.

## sdm-scan-card

- **What we do:** Only a meter whose name ends in `-SC` is asked whether its scanner card is on. While it is, or if the answer makes no sense, Beamfind gives only the meter's status.
- **What isn't known:** Whether a meter without a card answers `ROUT:STAT?`, which RM doesn't rule out (p. 73), what an SDM3055 with a card added later calls itself, and what `READ?` gives while the card is on.
- **What settles it:** The sheet, step 15 on a meter with a card, with the name that it gives in step 1, and "After the report" on one without. No step yet for `READ?`, since Beamfind doesn't send it while the card is on.
- **If it turns out fine:** If every meter answers, ask each of them, and take `card` out of the rows and the page's last paragraph with it.

## sdm-usb-ids

- **What we do:** Over USB, Beamfind looks for the meter under `f4ec:ee38`, `f4ec:1208`, `f4ec:1201` and `f4ec:1206`. For another ID of Siglent's, setup says that an SDM works by its own network port. An SDM4000A is known by that port only.
- **What isn't known:** The IDs of the SDM3045X, the SDM4055A and the SDM4065A, and which SDM3055 has which. Siglent changed it with the firmware of 2019. PG has none. Owners saw the first on an SDM3055 and the second on two SDM3065X-SC. The last two are only in owners' programs for an SDM3055: `1201` in two, one of which tells the model by its serial number alone, and `1206` in one.
- **What settles it:** The sheet, step 1 over USB. For a meter that isn't found, the `support_request` of `bench_scan`.
- **If it turns out fine:** Add the IDs to `ROWS`, or note there who has `other_ids`, to the page and to INSTRUMENTS.md. Take out `unlisted_ids` once every model has one.

## sdm4000-name

- **What we do:** Beamfind takes an SDM4000A that answers `*IDN?` with `Siglent Technologies` and `SDM4055A` or `SDM4065A`, or one of these with `-SC` behind it.
- **What isn't known:** What they answer. RM speaks of such questions (p. 3) and doesn't show this one, and no owner's answer turned up. The rest is as their older sisters do.
- **What settles it:** The first lines of a bench report, or the answer that a refusal quotes.
- **If it turns out fine:** Set `name_seen` in the rows, and take the sentence off the page.

## sdm-settled

- **What we do:** `settled` goes by the digits that a user manual gives for each speed. On an SDM3065X and an SDM4065A it's refused, and on an SDM4055A it works only with `nplc` 10.
- **What isn't known:** The real steps between two readings, over the link and at each speed. For the SDM3065X Siglent's service manual has only the noise. For the SDM4065A RM has 0.1 ppm of the range at `nplc` 10 (p. 24), and its user manual shows steps five times as big (p. 42). For the SDM4055A its data sheet has 220,000 counts (p. 1), and no speed with them. On the ranges that begin with a 1, such as 1000 V, the steps may be coarser than we take them for, and then `settled` runs out of time.
- **What settles it:** The sheet, step 10, at each speed.
- **If it turns out fine:** Correct `_STEPS_3045X` and `_STEPS_3055`, and fill `_STEPS_3065X`, `_STEPS_4055A` and `_STEPS_4065A`. Then take those meters out of the description of `read` and off the page.

## sdm-60-hz

- **What we do:** On an SDM3065X Beamfind takes the speeds 0.005, 0.05 and 0.5 for set if they read back as 0.006, 0.06 and 0.6.
- **What isn't known:** Which of the two a meter on 60 Hz gives. PG says that its panel has the second names (p. 84).
- **What settles it:** The sheet, step 10 on an SDM3065X at 60 Hz.
- **If it turns out fine:** If it gives the number that was sent, take out the driver's own `_reads_as` and the page's sentence.

## sdm-network

- **What we do:** The meter's own network port and its USB are both marked as not tried.
- **What isn't known:** Whether Beamfind works over each, also after a pulled cable, a power cycle and a long break.
- **What settles it:** The sheet, part 4 for the network, and the other steps over USB.
- **If it turns out fine:** Take `untried=True` out of that one in `reached_by`, and the sentence off the page. For USB, take it out of the SDG generators' at the same time: setup asks for both drivers at once only if their links are declared alike.
