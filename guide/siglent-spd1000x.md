# Using a Siglent SPD1305X or SPD1168X supply

This page is for the Siglent SPD1305X (30 V, 5 A) and SPD1168X (16 V, 8 A), over USB. Each has one output, which Beamfind calls CH1.

> [!WARNING]
> **We haven't tested this on a real supply yet.** Beamfind's commands come from Siglent's user manual, and some of how it waits and checks from what owners have written. We've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of the supply's power switch. We still have some questions, above all whether the output is really off each time the supply says so, and whether a firmware older than 2.1.1.9 obeys each OFF. <!-- untested: spd1000x-off-caveat --> <!-- untested: spd1000x-line-feed --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/siglent-spd1000x.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.
>
> **Nobody has compared this supply's "off" with a meter yet. After a turn-off, look at the light of its On/Off key or a meter.** <!-- untested: spd1000x-off-caveat -->

On this page, UM is Siglent's *SPD1000X User Manual* (UM0501X-E03B).

## Read this first

**To stop it at the panel. Not sure? Use the power switch.** Otherwise press the **On/Off** key briefly, and only if its light is on. It toggles: with the output off, it turns it on. Held for a second, it starts or ends the supply's own timer instead (UM pp. 23 and 44).

If a lock shows on the screen, no key works. Hold **Ver/Lock** until it's gone (UM p. 47), or use the power switch. By the manual a lock may stop what comes over USB too (UM p. 63), and then a turn-off does nothing. Beamfind says `on` then, not off. <!-- untested: spd1000x-lock -->

**To stop it through Claude,** ask for `psu_output_off` or `bench_safe`, where `psu` is your supply's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

- **The output is called off only if everything fits:** the supply says so twice, it gives under 20 mA, and its volts are under 0.5 V or clearly below what it's set to. Otherwise it's `unknown`. Beamfind says "off" about 1 to 2 seconds after you ask.
- **All of that is the supply's own word.** It has no question for its output but its status, and none for a trip.

**The output can stay on if Beamfind stops, the lab machine sleeps or the USB cable comes out.** The [timer](rigol-dp800.md#the-timer) is Beamfind's, not the supply's.

**A battery, or another supply, keeps it from reading off if its volts are about those the output is set to, or more, or if 20 mA or more flows.** [The SPD3303X's page](siglent-spd3303x.md#with-a-battery) says what to do.

## 4-wire sense

With **Vsense** lit, the supply holds its volts at the sense terminals, and gives up to 1 V more at the others to make up for the leads (UM p. 38).

- **Connect the sense leads to the load before you turn it on.** Without them the output can go up to 1 V too high, and then the supply shuts it off. The turn-on's prompt says when 4-wire sense is on. <!-- untested: spd1000x-sense -->
- **Beamfind doesn't switch it.** Press **Vsense** with the output off.

## What it does and refuses

The tools are those of [the Rigol page](rigol-dp800.md#the-tools), with your supply's name in front, and you approve every call of a marked one. Volts and amps go in steps of 1 mV and 1 mA (UM p. 16).

- **Not while the supply's own timer is on.** It waits while the output is off, and with the next ON it goes on where it was, with its own volts and amps (UM p. 45). So Beamfind sets nothing and turns nothing on then. A turn-off always goes. `psu_status` with `full` shows it.
- **Its shutoffs are yours alone.** You set them at the panel (UM p. 47). The one for amps came with firmware 2.1.1.9, and the one for volts with 2.1.2.12R2. Beamfind can't see them, or that one has tripped. The supply may then go on saying that the output is on, at 0 V. <!-- untested: spd1000x-trip-unknown --> So the bench file takes no `supply_volts_cap` or `supply_amps_cap` for it. <!-- untested: spd1000x-shutoffs -->
- **Not over the network.** An owner's supply took one connection at a time, and after a broken one it answered nobody until it was switched off and on. <!-- untested: spd1000x-network -->

## Not checked yet

- **Whether its "off" is always true.** That's the first thing the bench sheet finds out. <!-- untested: spd1000x-off-caveat -->
- **What comes on after a power cut.** Two people found theirs off, and one of them calls that a panel setting, which the manual doesn't have. Look at the light first when you switch it on again. <!-- untested: spd1000x-power-on -->
- **Whether its keys work while Beamfind uses it.** <!-- untested: spd-keys -->
- **Whether every one has the USB ID `f4ec:1410`.** <!-- untested: spd1000x-usb-id -->

**Not supported:** Teledyne LeCroy's supplies that look the same. The SPD3303X and SPD3303X-E have [a driver of their own](siglent-spd3303x.md).
