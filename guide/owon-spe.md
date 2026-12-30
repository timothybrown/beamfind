# Using an OWON SPE supply

This page is for the OWON SPE3051, SPE3102, SPE3103, SPE6053, SPE6102 and SPE6103, and for the Kiprim DC310S, on their USB cable. Each has one output, which Beamfind calls CH1.

**The DC310S is an SPE3103 under Kiprim's name.** Kiprim doesn't publish its commands, so Beamfind uses OWON's. Two owners found that they work on theirs, and the answers that they show have the form that Beamfind needs. We haven't seen one with the output on, or after a trip. <!-- untested: spe-answers -->

> [!WARNING]
> **We haven't tested this on a real supply yet.** Beamfind's commands come from OWON's programming manual, and some of how it waits and checks from what owners have written. We've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of the supply's power button. We still have some questions, above all whether its output is really off each time it says so, and what it says after one of its shutoffs has tripped. <!-- untested: spe-off-witness --> <!-- untested: spe-trip-state --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/owon-spe.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.
>
> **Nobody has compared this supply's "off" with a meter yet. After a turn-off, look at the light of its On/Off key or a meter.** <!-- untested: spe-off-witness -->

On this page, UM is OWON's *SPE Series User Manual*, V1.0.6, and KM is Kiprim's *TFT Color Screen Single Channel Program Control Series Power Supply Manual*.

## Read this first

**To stop it at the panel. Not sure? Use the power button.** Otherwise press **On/Off**, but only if that key is lit (UM p. 4, KM p. 4). It toggles: with the output off, it turns it on. **Press it briefly.** Held for 3 seconds, it changes what the supply does at power-on (UM p. 14, KM p. 12).

**To stop it through Claude,** ask for `psu_output_off` or `bench_safe`, where `psu` is your supply's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

- **It's called off only if everything fits:** the supply says so twice, and measures under 0.5 V and under 20 mA in between. Its volts may take a moment to fall, and Beamfind waits up to 3 seconds for that. Otherwise it's `unknown`. <!-- untested: spe-off-witness -->
- **The output stays on if Beamfind, the computer or the cable fails.** The [timer](rigol-dp800.md#the-timer) is Beamfind's, not the supply's.

**Switch these two off at the panel. No command tells Beamfind about them:**

- **Output at power-on** (UM p. 14, KM p. 12). With it on, the output comes on as soon as the supply gets power, also after a power cut. Hold **On/Off** for 3 seconds to change it.
- **The list of volts and times** (UM pp. 12 to 14, KM pp. 10 and 11). While its display shows **List** at the top, the next "on" runs the list, with other volts and amps than those you approve. Hold **Memory** for 3 seconds to leave it. <!-- untested: spe-list -->

**The USB port on its front only charges** (UM p. 4, KM p. 4). On an OWON without a U in its name it gives 5 V and 1 A. On one with a U it charges fast, with 5 or 9 V and up to 12 W. Kiprim doesn't say what it gives. Beamfind can't switch it, so each stop lists it under `cannot_switch`. Don't run a circuit from it that has to go off.

## With a battery

**With a battery on it the output never reads off,** since the battery holds its terminals up. <!-- untested: spe-off-witness -->

- **Connect it only after the turn-on.** Beamfind doesn't turn on an output that reads `unknown`.
- **Take it off before the turn-off,** and before the timer runs out. An owner quotes the manual of a supply much like it: it doesn't block current from outside. So an output that's off may not disconnect the battery.

## What it does and refuses

The tools are those of [the Rigol page](rigol-dp800.md#the-tools), with your supply's name in front, and you approve every call of a marked one. Set volts in steps of 10 mV and amps in steps of 1 mA.

- **After your Yes, power comes on within about 3 seconds.** The volts then take 2 to 5 more to come up, so the result says how far they've come. Ask for `psu_status` a little later: until then a shutoff can still trip. <!-- untested: spe-comes-on -->
- **Some models can't give their full volts and amps together.** The SPE3102 and the SPE6102 give 200 W at most, and the SPE6103 300 W. Above that the volts or the amps go down by themselves.
- **Its keys go on working** while Beamfind uses it. If you change something there, Beamfind reads it at its next call.

## Its two shutoffs

**OVP and OCP cut the output when the volts or the amps reach their level** (UM p. 10, KM p. 8). They're always on. From the factory they're a little above what the supply can give.

- **To have Beamfind set them to your limits,** ask for `supply_volts_cap` and `supply_amps_cap` in the [bench file](bench-file.md#limits-for-a-rigol-dp800). It does that as part of a turn-on, never while the output is on, and never loosens one. The prompt says from what to what. Two owners report that writing the level for the amps while current flows can trip it. <!-- untested: spe-level-trips -->
- **To raise one,** press **OVP** or **OCP** at the front.

**After a trip,** ask for `psu_status` before you turn it off. It says which one it was, and a turn-off may take that away. The output may still read on, at 0 V. <!-- untested: spe-trip-state -->

**Turn it off, take the cause away, and turn it on again. If Beamfind says that it still shows the trip, switch the supply off and on at its power button first.**

## Not checked yet

- **Whether its "off" is always true,** and what it says after a trip. That's what the bench sheet finds out first. <!-- untested: spe-off-witness --> <!-- untested: spe-trip-state -->
- **How long a pause it needs between two commands.** Beamfind leaves 0.1 to 0.3 seconds. <!-- untested: spe-pauses -->
- **Which of the ways to answer yours has.** Owners' supplies differ from the manual. If yours doesn't know the question that tells a trip, Beamfind can turn it off and not on, and says so. <!-- untested: spe-answers -->
- **Kiprim's other supplies,** such as the DC305S and the DC605S. Beamfind refuses them for now, since nobody has yet compared what a real one answers with what Beamfind needs. OWON's SP and SPS and the SPE with 80 V or 500 W aren't in it either. <!-- untested: spe-other-models -->
- **One with a LAN port in place of USB** (UM p. 6). Beamfind doesn't connect to it.
