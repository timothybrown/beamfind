# Using a Siglent SPD3303X supply

This page is for the Siglent SPD3303X and SPD3303X-E, over USB. Beamfind sets and switches CH1 and CH2, each up to 32 V and 3.2 A. CH3 gives 2.5, 3.3 or 5 V by a switch at the front, and Beamfind only ever [turns it off](#ch3).

> [!WARNING]
> **We haven't tested this on a real supply yet.** Beamfind's commands come from Siglent's quick start, and some of how it waits and checks from what owners have written. We've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of the supply's power switch. We still have some questions, above all whether an output is really off each time the supply says so. <!-- untested: spd-off-caveat --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/siglent-spd3303x.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.
>
> **Nobody has compared this supply's "off" with a meter yet. After a turn-off, look at the lights of its output keys or a meter.** <!-- untested: spd-off-caveat -->

On this page, QS is Siglent's *SPD3303X/3303X-E Quick Start* (EN_02A).

## Read this first

**To stop it at the panel. Not sure? Use the power switch.** Otherwise press the **On/Off** key of each output whose light is on, and only of those. It toggles: on an output that's off, it turns it on.

- Each output has its own On/Off key, below its number (QS p. 4). If one does nothing, press the number first, since the key may switch only the output that's selected (QS p. 5).
- **Don't use All On/Off.** It can turn everything on.
- If a lock shows on the screen, no key works. Hold the lock key until it's gone (QS p. 21), or use the power switch. <!-- untested: spd-keys -->

**To stop it through Claude,** ask for `psu_output_off` or `bench_safe`, where `psu` is your supply's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

- **The OFFs go out one after the other, 0.3 seconds apart.** An owner sent two in quick succession, and CH2 stayed on while the supply said that it was off. Beamfind says "off" about 3 seconds after you ask. <!-- untested: spd-pauses -->
- **An output is called off only if everything fits:** the supply says so twice, and gives under 0.5 V and 20 mA. Otherwise it's `unknown`. <!-- untested: spd-volts-witness -->

**An output can stay on if Beamfind stops, the lab machine sleeps or the USB cable comes out.** The [timer](rigol-dp800.md#the-timer) is Beamfind's, not the supply's.

## With a battery

**A battery keeps an output from reading off,** since it holds the terminals up. <!-- untested: spd-volts-witness --> So does another supply.

- **Once its timer has run out, Beamfind goes on with the stop every 10 seconds until the output reads off. Each time CH1, CH2 and CH3 all get an OFF.** So with a battery on CH1, CH2 and CH3 don't stay on either.
- **To end that, take the battery off.** Better, take it off before you turn the output off, and before the timer runs out.
- **Connect it only after the turn-on.** Beamfind doesn't turn on an output that something else holds up.

## CH3

**The supply can't say whether CH3 is on.** Look at its key. <!-- untested: spd-ch3-off -->

- **A stop of CH1 and CH2 together sends CH3 an OFF too,** last. So does a stop of one of them if it doesn't read off. If something has to stay on, don't run it from CH3.
- **Beamfind never turns CH3 on.** You do that at its key.
- Each stop lists it under `cannot_switch`, since nothing can show that it went off.

## What it does and refuses

The tools are those of [the Rigol page](rigol-dp800.md#the-tools), with your supply's name in front, and you approve every call of a marked one. Volts and amps go in steps of 1 mV and 1 mA, and on the SPD3303X-E of 10 mV and 10 mA. <!-- untested: spd-steps --> After your Yes, power comes on within about 5 seconds. <!-- untested: spd-pauses -->

- **Not in series or parallel.** While **Ser** or **Para** is on, or a timer of the supply's own, Beamfind sets nothing and turns nothing on. A turn-off always goes. `psu_status` with `full` shows what's on. <!-- untested: spd-independent-only -->
- **Its over-current shutoff is yours alone.** You set it at the panel (QS p. 12), and Beamfind can't see it, or that it has tripped. The supply may then go on saying that the output is on, at 0 V. <!-- untested: spd-trip-unknown --> It has none for volts. So the bench file takes no `supply_volts_cap` or `supply_amps_cap` for it.
- **Not over the network.** There an owner's turn-on did nothing, and another's came late. <!-- untested: spd-usb-only -->

## Not checked yet

- **Whether its "off" is always true.** That's the first thing the bench sheet finds out. <!-- untested: spd-off-caveat -->
- **What comes on after a power cut.** Look at the lights first when you switch it on again. <!-- untested: spd-power-on -->
- **Whether its keys work while Beamfind uses it.** <!-- untested: spd-keys -->
- **Which USB ID yours has:** `f4ec:1430` or `0483:7540`. Beamfind takes both. <!-- untested: spd-usb-ids -->

**Not supported:** the SPD3303C, SPD1168X and SPD1305X, and the RS PRO and Teledyne LeCroy supplies that look the same. Beamfind refuses them by name.
