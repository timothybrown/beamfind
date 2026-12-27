# Rigol DG1000Z (`rigol_dg1000z`)

[How to use this list](README.md). There's no bench sheet for these generators yet, and nobody can choose their driver: so far Beamfind can only read them and turn them off. PG is Rigol's *DG1000Z Programming Guide* (PGB09106-1110), and UG the *DG1000Z User's Guide*. All that we know from owners is from the DG1022Z. Some of the code is in the class that the Siglent and the Tektronix generators use too.

## dg1000z-gated-unknown

- **What we do:** While a channel's output mode is Gated, a switch that says OFF counts as `unknown`, never as off. The status and each stop say why. A stop isn't over until somebody sets the mode to Normal at the generator, and until then nothing is set or turned on.
- **What isn't known:** Whether the switch wins over the signal at the rear panel. The guide only says that this signal controls the output (PG p. 2-57), and that with a negative gate a low one lets it out (PG p. 2-55).
- **What settles it:** No step yet. It takes a scope on CH1 and a signal for the rear panel, with CH1 set to Gated at the panel. What comes out after `:OUTP1 OFF`, with that signal high, low and unplugged, and with a positive and a negative gate?
- **If it turns out fine:** Let `read_output` go by the switch alone, and take `unknown_because` out of the driver. No other driver needs it, so the class can lose it too.

## dg1000z-pause-before-on

- **What we do:** Each turn-on waits half a second first. Only then does it read all that it goes by. It sends no setting after that, so with the wrong load or unit it's refused.
- **What isn't known:** How long an output that's turned on right behind a setting gives the old signal. One owner's DG1022Z did that, on firmware 03.01.12, and half a second in between cured it.
- **What settles it:** No step yet. It takes a scope on CH1 that catches the first moment, and a small program: a square of 1 MHz, then a sine of 1 kHz, then the ON after 0, 0.1, 0.2 and 0.5 s, ten times each. Which one comes out, and for how long?
- **If it turns out fine:** Shorten `settle_s`, or take it out. No other generator sets it, so the class and DRIVERS.md can lose it too, and a turn-on puts the load and the unit right by itself again.

## dg1000z-off-gap

- **What we do:** A stop of both channels sends CH2's OFF 0.3 s after CH1's. The notice says that we aren't sure whether a turn-off gets through right behind a new waveform.
- **What isn't known:** Whether an OFF can get lost. One owner's Siglent lost settings that came right behind another one. Nobody has said that of a DG1000Z, and nobody has tried an OFF right behind a new waveform.
- **What settles it:** No step yet. It takes a small program, with nothing but a scope connected. Each of these goes out without a pause in between, ten times from the same start:
  - With both on, `:OUTP1 OFF` and `:OUTP2 OFF`, then half a second later `:OUTP1?` and `:OUTP2?`: are both off?
  - With CH1 on, `:SOUR1:FUNC SQU` and `:OUTP1 OFF`, then half a second later `:OUTP1?`: is it off?
- **If it turns out fine:** Take `off_gap_s` out of the driver, and the first half of the doubt out of `unsure`. The Siglent's driver sets it too, so the class and DRIVERS.md keep it until `sdg-off-gap` is settled as well.

## dg1000z-rear-sockets

- **What we do:** The two Sync/Ext Mod/Trig/FSK sockets and 10MHz In/Out count as live with both outputs off, and each stop names them.
- **What isn't known:** Whether the first two give anything then, and how many volts. The guide has the Sync signal come while its channel's output is on (UG p. 1-11), doesn't say that it stops with it, and calls it TTL-compatible (UG p. 5-6).
- **What settles it:** No step yet. A scope on each socket, with both outputs on and then off.
- **If it turns out fine:** Put what was seen in `_rear` and `fixed_outputs`. If nothing comes out of them then, `always_live` needn't name them. They stay in `cannot_switch`, since Beamfind has no command for them.
