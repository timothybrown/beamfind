# OWON SPE (`owon_spe`)

[How to use this list](README.md). "PM" is OWON's *Single Channel DC Power Supply Programming Manual*, and "UM" its *SPE Series User Manual* V1.0.6. The sheet is [owon-spe.md](../owon-spe.md), and the page [owon-spe.md](../../guide/owon-spe.md). **Nobody has tried one with Beamfind yet.** Owners of an SPE6053 and an SPE6103, and of Kiprim's twins, have written programs for them, and that's what we know beyond the manuals.

## spe-off-witness

- **What we do:** An output is off only if `OUTPut?` says so twice and it measures less than 0.5 V and 0.02 A in between. That's asked again while the volts still fall, up to 3 s. A battery on it keeps it from ever reading off. The prompt and each turn-off say that nobody has compared its "off" with a meter.
- **What isn't known:** Whether "off" is off at the terminals, and what it measures while something else holds them up.
- **What settles it:** The sheet, steps 4 and 8.
- **If it turns out fine:** Take out `OFF_CAVEAT` and the first half of `unsure`. The three answers stay.

## spe-answers

- **What we do:** Every command goes out in its long form. `ON` and `1` both count, and commas and spaces. If it answers `ERR` to `MEASure:ALL:INFO?`, two other questions tell the volts and amps. Then it can be turned off and not on, since nothing tells a trip. The same goes for one that takes only the short form of that question. A setting or a shutoff's level counts only with three decimals, as an SPE6103 and one of Kiprim's twins gave them.
- **What isn't known:** Which of these a real one says on which firmware. Owners sent the short forms. On a Kiprim DC310S with V3.3.0 `MEAS:ALL:INFO?` was answered. We've seen that answer only with the output off, and none to its long form. Another model could say `5.00`, and then every turn-on is refused.
- **What settles it:** The sheet, step 2.
- **If it turns out fine:** Keep the forms that were seen, and take the way around `ERR` out if every model knows the question. If one gives two decimals, take those as well in `_HELD`.

## spe-trip-state

- **What we do:** After a trip its switch may still read on, which counts as on. A turn-on is refused for as long as the supply shows a trip. If an OFF doesn't take that away, we send the person to its power button.
- **What isn't known:** What `OUTPut?` says after a trip, and what takes the sign away. If only an "on" does, the power button is needed after each trip.
- **What settles it:** The sheet, step 5.
- **If it turns out fine:** If an OFF takes it away, take the power button out of `no_clear`. If only an "on" does, let a new turn-on clear it, as on the Rigol. Set `trip_reads_on` by what it said.

## spe-level-trips

- **What we do:** The levels of its two shutoffs are written only in a turn-on, while the output is off. A live change never moves them.
- **What isn't known:** Whether writing the level for the amps really trips it while current flows, as two owners report.
- **What settles it:** Nothing in our sheet, since we never do it.
- **If it turns out fine:** Nothing changes. Keep the order, and take the tag out.

## spe-pauses

- **What we do:** 0.1 s behind each answer and 0.3 s behind each set, also in a stop. Its name is asked for once more if it didn't come or came garbled.
- **What isn't known:** How soon it takes the next command. An owner of a twin got `ERR` when they came quickly, and others saw answers within 5 ms.
- **What settles it:** A program of its own, with shorter and shorter pauses.
- **If it turns out fine:** Shorten both in `line_framing`.

## spe-comes-on

- **What we do:** The prompt says that power comes on within about 3 s and that the volts take 2 to 5 s more. The result of a turn-on has what it measured by then, with a note while that's below what's set.
- **What isn't known:** Whether that holds for every model. One owner saw 16 V after 1.6 s, and another 60 V after 5 s.
- **What settles it:** The sheet, step 4, and a turn-on at 30 V with a meter on it.
- **If it turns out fine:** Put the right times into the prompt.

## spe-list

- **What we do:** The prompt says that a list of volts and times may run in place of the settings, if its display shows List at the top. Setup asks for that and for the output at power-on to be switched off.
- **What isn't known:** Whether an "on" by command starts the list, as its key does (UM p. 13), and whether anything tells it.
- **What settles it:** The sheet, step 10.
- **If it turns out fine:** If a command never starts it, take the sentence out of the prompt.

## spe-other-models

- **What we do:** Six models from OWON's page are driven, 150 to 300 W, and Kiprim's DC310S by OWON's commands. Kiprim's others are refused by name, such as the DC305S, the DC605S and the Pro models, which have a multimeter too. So are OWON's SP and SPS and the larger SPE.
- **What isn't known:** Whether they answer alike. Programs of owners treat the DC605S as an SPE6053, and a DC310Pro was seen to end its answers in another way.
- **What settles it:** The answers of a real one to `*IDN?` and to the questions in the sheet's step 2, with the output on and off.
- **If it turns out fine:** Add a row with its ratings.
