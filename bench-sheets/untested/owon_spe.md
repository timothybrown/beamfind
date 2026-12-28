# OWON SPE (`owon_spe`)

[How to use this list](README.md). "PM" is OWON's *Single Channel DC Power Supply Programming Manual*, and "UM" its *SPE Series User Manual* V1.0.6. **Nobody has tried one with Beamfind yet.** Owners of an SPE6053 and an SPE6103, and of Kiprim's twins, have written programs for them, and that's what we know beyond the manuals.

## spe-off-witness

- **What we do:** An output is off only if `OUTPut?` says so and it measures less than 0.5 V and 0.02 A. That's asked again while the volts still fall, up to 3 s. A battery on it keeps it from ever reading off. The prompt and each turn-off say that nobody has compared its "off" with a meter.
- **What isn't known:** Whether "off" is off at the terminals, and what it measures while something else holds them up.
- **What settles it:** `OUTPut?` and `MEASure:ALL:INFO?` after a turn-off, with a meter on the terminals. Then the same with a 1.5 V cell on them.
- **If it turns out fine:** Take out `OFF_CAVEAT` and the first half of `unsure`. The two answers stay.

## spe-answers

- **What we do:** Every command goes out in its long form. `ON` and `1` both count, and commas and spaces. If it answers `ERR` to `MEASure:ALL:INFO?`, two other questions tell the volts and amps. Then it can be turned off and not on, since nothing tells a trip.
- **What isn't known:** Which of these a real one says on which firmware. Owners sent the short forms.
- **What settles it:** One `<unit>_status`, with its answers from `bench_log`.
- **If it turns out fine:** Keep the forms that were seen, and take the way around `ERR` out if every model knows the question.

## spe-trip-state

- **What we do:** After a trip its switch may still read on, which counts as on. A turn-on is refused for as long as the supply shows a trip. If an OFF doesn't take that away, we send the person to its power button.
- **What isn't known:** What `OUTPut?` says after a trip, and what takes the sign away. If only an "on" does, the power button is needed after each trip.
- **What settles it:** A turn-on with a resistor that trips the over-current shutoff, `<unit>_status`, `<unit>_output_off` and `<unit>_status` again.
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

- **What we do:** The prompt says that power comes on within about 3 s and that the volts take 2 to 5 s more. The result of a turn-on has what it measured by then, which can be too low.
- **What isn't known:** Whether that holds for every model. One owner saw 16 V after 1.6 s, and another 60 V after 5 s.
- **What settles it:** A turn-on at 5 V and one at 30 V with a meter or a scope on it.
- **If it turns out fine:** Put the right times into the prompt.

## spe-list

- **What we do:** The prompt says that a list of volts and times may run in place of the settings, if its display shows List at the top. Setup asks for that and for the output at power-on to be switched off.
- **What isn't known:** Whether an "on" by command starts the list, as its key does (UM p. 13), and whether anything tells it.
- **What settles it:** A list of one step at 1 V, set at the panel, and then a turn-on with nothing connected.
- **If it turns out fine:** If a command never starts it, take the sentence out of the prompt.

## spe-other-models

- **What we do:** Six models from OWON's page are driven, 150 to 300 W. Kiprim's twins are refused by name, and so are OWON's SP and SPS and the larger SPE.
- **What isn't known:** Whether they answer alike. Owners say that the twins do.
- **What settles it:** A sheet's report for one of them, and for Kiprim its own list of commands.
- **If it turns out fine:** Add a row with its ratings.
