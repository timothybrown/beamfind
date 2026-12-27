# Using an HP or Agilent 66xx supply

This page is for the 6631B, 6632B, 6633B and 6634B, the 66332A, and the 6611C, 6612C, 6613C and 6614C, by HP, Agilent or Keysight. Each has one output, which Beamfind calls CH1. They're reached over GPIB, through [an adapter that speaks VXI-11](bench-file.md#an-instrument-behind-a-network-adapter). Their serial port isn't supported yet, and neither is an older 6632A, 6633A or 6634A, or a 664xA or 665xA.

> [!WARNING]
> **We haven't tested this on a real supply yet.** Beamfind's commands come from the makers' guides, and we've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of the supply, and use its power switch if in doubt. We still have some questions, above all whether a setting reads back just as it was sent. <!-- untested: hp66xx-read-back --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/hp66xx.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

On this page, UB is the user's guide of the B models and the 66332A (5962-8196), UC that of the C models (5962-8194), and P the programming guide for all of them (5962-8198).

## Read this first

**To stop it at the panel. Unsure? Use its power switch.** Otherwise look at the display. If it doesn't show **Dis**, the output is on (UB p. 36): press **Local**, then **Output On/Off** once (UB p. 38), and check that `Dis` comes. That key toggles: pressed while the output is off, it turns it on. After Beamfind's last question the other keys stay locked until you press Local.

**To stop it through Claude,** ask for `psu_output_off` or `bench_safe`, where `psu` is your supply's name in the bench file. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow).

**The output can stay on if Beamfind, the computer, the network or the GPIB adapter fails.** The timer is Beamfind's, not the supply's. A turn-off [waits for its turn on the bus](bench-file.md#an-instrument-behind-a-network-adapter).

## With a battery on it

These supplies can take current in as well as give it, so they're handy with batteries. Three things can go wrong.

- **Its over-voltage shutoff shorts the battery.** When that trips, the supply puts a short across its output, and a battery there gives all that it can (UB p. 26). It also acts early: by 2.4% of its level and up to another 1.2 V (UB p. 49, UC p. 49). **So keep it well away from the battery's voltage, or leave it at its maximum,** which is what the makers advise with a battery.
  - **If something holds the terminals, Beamfind refuses volts that come too close to that level,** before it asks you. It says which level would do. With the shutoff at 14 V, for example, a 6632B with a battery on it goes up to 13.4 V.
  - **While the output is on, it can't tell a battery from a load.** So it refuses to raise the volts that close to the level, whatever is connected. Turn the output off, set the volts, and turn it on again.
  - **Option 760 can hide a battery.** It has relays at the output, and Beamfind sees nothing behind open ones. Check for yourself what's connected. <!-- untested: hp66xx-relays -->
  - Beamfind sets the shutoff itself only if your bench file asks for that with `supply_volts_cap`, and with option 760 it never does. <!-- untested: hp66xx-relays -->
- **It takes current out of the battery if you set lower volts than the battery has.** A B model or a 66332A takes up to the amps you set (UB p. 20). A C model takes up to about 60% of its rated amps, whatever you set (UC pp. 20, 50).
- **Off doesn't disconnect it.** The output goes to 0 V, but only option 760 opens anything. An owner of a 6632B found that it took 15 mA out of a battery while it was off. Take the battery off when you're done.

## Before the first use

- **Its command language has to be SCPI.** Many 6631B to 6634B were delivered with another one, and then they don't answer Beamfind. Press **Address**, go to `LANG` and choose `SCPI` (UB pp. 19, 37). The GPIB address is in the same menu. **A supply in the other language wakes up with its output on, at 0 V** (P p. 83), and Beamfind can't turn it off.
- **How it wakes up.** Normally off. If somebody set `PON:STAT` to `RCL0`, it wakes up as saved in its memory 0, which can be with the output on (P p. 56). `psu_status` with `full` says so.
- **Its sense wires** aren't read. One that comes off raises the output by 3 to 5% (UB p. 25).

## What it does and refuses

The tools are those of [the Rigol page](rigol-dp800.md#the-tools), with your supply's name in front, and you approve every call of a marked one. Set the volts and amps in steps of 10 mV and 1 mA.

| It refuses | Why |
|---|---|
| To set anything or turn on after a trip | Clearing a trip can bring the power back by itself (P p. 56), with whatever is set, so Beamfind never does it. See below <!-- untested: hp66xx-clear --> |
| The same after it shut off for heat, a blown fuse or its inhibit input | The same. For a fuse the supply has to be opened (UB p. 38) |
| Volts too close to the over-voltage shutoff, with something at the terminals or while the output is on | A trip shorts a battery. See above. A capacitor that's still charged looks like one, so wait a little |
| To turn on with an armed trigger | A trigger sets other volts and amps |
| To turn on while the inhibit input at the back is set to `LIVE` | The output follows that input, and could come on later |
| To turn on with option 760's relays reversed | Plus and minus are swapped |

**The over-current shutoff has no level of its own.** If you switch it on at the panel, it shuts the output off when that reaches the amps you've set, after 0.08 s unless somebody changed that (P pp. 56, 58). Beamfind doesn't switch it, and says in the prompt if it's on.

**After a trip** the status may go on saying `on`, though there's no power. <!-- untested: hp66xx-trip-state -->

1. Ask Claude to turn it off.
2. Disconnect the circuit and find out what tripped it.
3. Press **Local**, then **Shift** and **Prot Clr**. Power may come on by that. <!-- untested: hp66xx-clear -->
4. Ask Claude to turn it off once more, before you connect anything.

## Not checked yet

- **Whether a setting reads back as it was sent.** The supply works in odd steps, such as 5 mV and 1.32 mA (UB p. 49). If a real one rounds, every setting ends in an error, and nothing turns on. That's the first thing the bench sheet finds out. <!-- untested: hp66xx-read-back -->
- **What it says after a trip,** and whether clearing it brings the power back even after a turn-off. Beamfind assumes the worse for both. <!-- untested: hp66xx-trip-state --> <!-- untested: hp66xx-clear -->
