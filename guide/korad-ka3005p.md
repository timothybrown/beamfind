# Using a Korad KA3005P supply

This page is for the Korad KA3003P, KA3005P and KA6003P, and for the RND 320-KA3005P and the Tenma 72-2535 and 72-2540, which are the same inside. Each has one output, which Beamfind calls CH1. They connect by their USB port, or by RS-232 through a USB-serial cable.

> [!WARNING]
> **We haven't tested this on a real supply yet.** Beamfind's commands come from the makers' command sheets and from what owners have written, and we've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of the supply's power button. We still have some questions, above all whether its output is really off each time it says so. <!-- untested: korad-off-caveat --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/korad-ka3005p.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.
>
> **Nobody has compared this supply's "off" with a meter yet. After a turn-off, look at its OUT light or a meter.** <!-- untested: korad-off-caveat -->

On this page, KG is Korad's guide for the KA3000 and KA6000 series.

## Read this first

**To stop it at the panel, use its power button. It always works.** The output key may not: the keys are locked while a computer talks to it (KG p. 15), and owners found them dead for up to a minute after that. <!-- untested: korad-dead-keys -->

**To stop it through Claude,** ask for `psu_output_off` or `bench_safe`, where `psu` is your supply's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

- **The OFF goes out at once, and twice,** since the supply can drop a command without a sign. <!-- untested: korad-off-twice --> Beamfind says "off" about 3 seconds later. <!-- untested: korad-pauses -->
- **It's called off only if everything fits:** the supply says so twice, and gives under 0.5 V and under 10 mA. Otherwise it's `unknown`. <!-- untested: korad-battery-unknown -->
- **If a stop doesn't read off, Beamfind tries again every 10 seconds.** Until it has read off, you can't turn it on or change it live. Use the power button meanwhile.

**The cable is for this supply alone.** A stop sends its OFF before it asks who's there. Something else on that cable would get it, too. Before every other call, Beamfind asks for the name first.

## Before you connect something

- **A battery: connect it only after the turn-on, and take it off before the turn-off.** It holds the terminals up, so Beamfind can't tell whether the output is off, and refuses a turn-on. <!-- untested: korad-battery-unknown -->
- **At switch-on the output can go above the set volts for a moment.** With 3.3 V set, somebody measured 3.76 V. For something delicate, turn it on first and connect it afterwards.
- **The current limit doesn't hold back what the supply's own output capacitor gives.**

## What it does and refuses

The tools are those of [the Rigol page](rigol-dp800.md#the-tools), with your supply's name in front, and you approve every call of a marked one. Set volts in steps of 10 mV and amps in steps of 1 mA. A turn-on takes about 4 seconds after your Yes. <!-- untested: korad-pauses --> Every call takes about half a second longer than on other supplies, since Beamfind asks for the name each time.

**Beamfind doesn't use its OVP and OCP.** There's no command for their levels, and what it says about them isn't reliable. So the bench file takes no `supply_volts_cap` or `supply_amps_cap` for it.

**After a trip of OVP or OCP** the output probably reads `unknown`. Beamfind's tries to stop it then keep its keys locked, so clear the trip with its power button. <!-- untested: korad-trip-unknown -->

1. Switch it off with the power button, and take off what's connected.
2. Find out what tripped it.
3. Switch it on again. It should come up with its output off, and at the volts and amps of its memory M1.
4. Wait 10 seconds, ask Claude to turn it off, and look at the OUT light.

**The [timer](rigol-dp800.md#the-timer) is Beamfind's own.** The output stays on if Beamfind, the computer or the cable fails.

## Two that look the same

**Older ones give no serial number.** Beamfind then knows yours only by its name, such as `KORAD/KA3005P/V2.0`, and by the USB port that its cable is in. So leave the cable in that port, or [identify the supply again](bench-file.md) after you've moved it. Another one like it in that port would pass for it. And only one with that name can be in the bench file, since Beamfind couldn't tell their timers and records apart.

## Not checked yet

- **Whether its "off" is always true.** That's the first thing the bench sheet finds out. <!-- untested: korad-off-caveat -->
- **Whether an OFF can get lost** right after another command, and how long a pause it needs. <!-- untested: korad-off-twice --> <!-- untested: korad-pauses -->
- **Whether a newer one, from about V5, answers more than one question for its name after each power-up.** One owner's didn't. Beamfind asks twice during setup, and doesn't take one like that. <!-- untested: korad-name-twice -->
- **The Tenma 72-2550.** Beamfind refuses it until somebody has shown that these commands work on it. [This check](https://github.com/timothybrown/beamfind/issues/6) would tell. <!-- untested: korad-other-models -->
