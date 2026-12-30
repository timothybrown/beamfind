# Rigol DG1000Z (`rigol_dg1000z`)

[How to use this list](README.md). "The sheet" is [rigol-dg1000z.md](../rigol-dg1000z.md). PG is Rigol's *DG1000Z Programming Guide* (PGB09106-1110), and UG the *DG1000Z User's Guide* (UGB09109-1110). All that we know from owners is from the DG1022Z. Some of the code is in the class that the Siglent and the Tektronix generators use too, and some in `_two_channels.py`.

## dg1000z-gated-unknown

- **What we do:** While a channel's output mode is Gated, a switch that says OFF counts as `unknown`, never as off. The status and each stop say why. Until somebody sets the mode to Normal at the generator, nothing is set on that channel, and it isn't turned on. A stop that has read the switch as off doesn't go on.
- **What isn't known:** Whether the switch wins over the signal at the rear panel. The guide only says that this signal controls the output (PG p. 2-57), and that with a negative gate a low one lets it out (PG p. 2-55).
- **What settles it:** The sheet, step 18: what comes out after Beamfind's OFF, with a positive and a negative gate and nothing at the rear panel. For a signal there that's high and low, the person needs one.
- **If it turns out fine:** Let `read_output` go by the switch alone, and take `unknown_because` and `held_by_mode` out of the driver. No other driver needs the second, so the class can lose it too. Take the second half of the doubt out of `unsure`, off the page and out of INSTRUMENTS.md, and step 18 out of the sheet.

## dg1000z-pause-before-on

- **What we do:** Each turn-on waits half a second first. Only then does it read all that it goes by. It sends no setting after that, so with the wrong load or unit it's refused.
- **What isn't known:** How long an output that's turned on right behind a setting gives the old signal. One owner's DG1022Z did that, on firmware 03.01.12, and half a second in between cured it.
- **What settles it:** No step yet. Beamfind always waits, so the sheet can't show it. It takes a scope on CH1 that catches the first moment, and a small program: a square of 1 MHz, then a sine of 1 kHz, then the ON after 0, 0.1, 0.2 and 0.5 s, ten times each. Which one comes out, and for how long?
- **If it turns out fine:** Shorten `settle_s`, or take it out. No other generator sets it, so the class and drivers/generator.md can lose it too, and a turn-on puts the load and the unit right by itself again. The page has a section on the wait.

## dg1000z-levels-off-only

- **What we do:** While a channel is on, no level goes out: not the amplitude, the offset, the high or the low level, and not the load or the unit that they're shown for. Beamfind refuses it and says to turn the channel off.
- **What isn't known:** Where the generator changes its range, and what comes out then. One owner's DG1022Z, on firmware 03.01.12, dropped to 0 V for 23 to 43 ms near an offset of 2 V, and with the amplitude too. Once it went to at least −10 V for about 20 ms on the way from 0 to −5 V.
- **What settles it:** The sheet, step 16, for DC at five levels. No step yet for the amplitude.
- **If it turns out fine:** Let `live_problem` take the levels that stay inside one range, and add them to `may_change`. Correct the page, INSTRUMENTS.md and step 8 of the sheet.

## dg1000z-on-overshoot

- **What we do:** The page says that nobody knows whether the voltage jumps as an output comes on. Beamfind can't prevent it.
- **What isn't known:** Whether the generator changes its range only then. If it does, the first moment could go past the approved range, as a level change did for one owner.
- **What settles it:** The sheet, step 14, for 0.5 V and 4 V DC. No step yet for a negative level.
- **If it turns out fine:** Take the sentence off the page. If the voltage does jump, say in the approval how far.

## dg1000z-step-off-only

- **What we do:** While a channel is on, a new frequency has to stay on its side of 10 MHz and of 30 MHz, and so has a sweep. Beamfind refuses one that goes past either, and says to turn the channel off. A sweep that passes one from the start is allowed. Each approval and the turn-on's result say that the output may jump there.
- **What isn't known:** Whether the generator changes its range there. The most that it gives halves at both (UG p. 5-3), and a range change made one owner's output drop out, and once go to −10 V. Nobody has said that a new frequency does that.
- **What settles it:** The sheet, step 16, for a sine of 0.5 Vpp from 9 to 11 MHz and back, and step 20, for a sweep of 1 Vpp from 1 to 20 MHz. No step yet for 30 MHz, which takes a DG1062Z.
- **If it turns out fine:** If nothing drops out or jumps, take the refusal out of `live_problem`, the sentence out of `rests`, and the half sentence off the page.

## dg1000z-am-refused

- **What we do:** While a modulation is on, a channel's peaks count as unknown, since AM may go past the levels that are shown. Beamfind sets nothing on it and doesn't turn it on.
- **What isn't known:** How high AM goes. By the guide the signal is half as high as set at a depth of 0 %, and as high as set at 100 %. Above that, the guide only says that it stays inside 10 Vpp at 50 Ω (UG p. 2-37). Nobody has measured it on a DG1000Z, and two owners of a Siglent contradict each other.
- **What settles it:** The sheet, step 19, for 1 Vpp with AM at 50, 100 and 120 %.
- **If it turns out fine:** If AM never went past what's set, say so in the refusal, in place of "may go past". It stays until Beamfind works out modulated signals. That would take the kind of modulation and its depth, and the highest that was measured.

## dg1000z-new-waveform

- **What we do:** After a new waveform Beamfind waits half a second before it asks anything.
- **What isn't known:** How long the generator stays silent. One owner's DG1022Z gave no answer for 0.35 s. A question in that time costs the connection.
- **What settles it:** No step yet. Steps 3 and 4 of the sheet only show whether half a second is enough. It takes a small program, with both outputs off: a new waveform, then a question after 0, 0.1, 0.2 and 0.4 s, for each of the five waveforms.
- **If it turns out fine:** Shorten the wait in `write_setting`.

## dg1000z-new-mode

- **What we do:** After a sweep, a burst or FM is switched on or off, Beamfind waits half a second before it asks anything.
- **What isn't known:** Whether the generator stays silent then, as one owner's DG1022Z did for 0.35 s after a new waveform. A question in that time costs the connection.
- **What settles it:** Steps 20 to 22 of the sheet only show whether half a second is enough: a call that gets no answer right after a switch may mean that it isn't. How long it really takes needs the small program for `dg1000z-new-waveform`, with `:SOUR1:SWE:STAT ON` and `OFF`, `:SOUR1:BURS ON` and `OFF`, and `:SOUR1:FM:STAT ON` and `:SOUR1:MOD OFF`, in place of the waveforms.
- **If it turns out fine:** Shorten the wait for a mode in `write_setting`, or take it out.

## dg1000z-sweep-peaks

- **What we do:** With a sweep on, the peaks count as those of the plain signal.
- **What isn't known:** How much they change in a wide sweep. By Rigol's guide the amplitude may change then, and it doesn't say how much (PG p. 2-99). The user's guide only has a flatness for the generator as a whole: ±0.1 dB up to 10 MHz and ±0.2 dB up to 60 MHz, about 1 and 2 % (UG p. 5-3). Nor do we know what the output gives while a sweep waits for its trigger.
- **What settles it:** The sheet, step 20, for 1 Vpp from 1 to 20 MHz: how high the signal is at both ends and in the middle, and what comes out while a sweep waits.
- **If it turns out fine:** Take the point off the page. If the signal goes further past its levels than the flatness, let `peaks_unknown` name the sweep again.

## dg1000z-sweep-off-only

- **What we do:** The switch of a sweep, a burst or FM, what starts it, and FM's shape change only while the channel is off. One that's on goes off before a new waveform goes out, since the guide doesn't say that the waveform ends it.
- **What isn't known:** What comes out as they change. Each comes on with the settings that it had last, which nobody has approved. No level is among them.
- **What settles it:** The sheet, step 20: the Sweep key off and on while the scope waits for more than the level that's set, and whether a new waveform puts the key out. No step yet for the Burst key and the Mod key.
- **If it turns out fine:** Take `sweep_mode`, `trigger_source` and `fm_shape` out of `off_only`. The switches stay there. If a new waveform ends a mode, take the OFF out of `write_setting`.

## dg1000z-fm-switch

- **What we do:** Beamfind turns FM on with `:FM:STATe ON`, which names it, and off with `:MOD OFF`. It never sends `:MOD ON`, since that brings back the kind of modulation that was last, which can be AM.
- **What isn't known:** Whether `:FM:STATe ON` makes it FM in one go if the last kind was AM. The guide only says that it turns FM on (PG p. 2-131). The kind is read right after it, and with any other one Beamfind sets nothing more.
- **What settles it:** The sheet, step 22: FM comes on after somebody chose AM at the panel and switched it off. What does the screen show then?
- **If it turns out fine:** Nothing to do. If it doesn't, send `:MOD:TYPe FM` first and read it back.

## dg1000z-fm-peaks

- **What we do:** With FM on, the peaks count as those of the plain signal, at its frequency plus the deviation. Beamfind keeps that sum at the waveform's highest frequency.
- **What isn't known:** Whether the levels stay the same as the frequency moves. The guide only has them cut to 2 Vpp for a sine that goes above its highest frequency (PG p. 2-127).
- **What settles it:** The sheet, step 22, for 1 Vpp at 5 MHz with a deviation of 4 MHz: is it as high at 1 MHz as at 9 MHz?
- **If it turns out fine:** Take the entry out. If the signal goes past its levels, let `peaks_unknown` name FM again.

## dg1000z-burst-idle

- **What we do:** As a burst comes on, Beamfind sets where the output waits between two of them, unless the call says it: a square or a pulse at the end that's nearer to 0 V, and a sine or a ramp in its middle. The approval says how many volts that is, by Rigol's guide. If somebody chose another point at the panel, or the output is inverted, it only says that the output stands still at one level, which can be the signal's highest.
- **What isn't known:** Whether the output really waits there (PG p. 2-91, UG p. 2-69), also before the first burst, and whether that level turns over with an inverted output.
- **What settles it:** The sheet, step 21: how many volts are there before a burst and after it, with a pulse of 0 to 3.3 V at "low" and at "high", a sine in its middle, and an inverted square at "low"?
- **If it turns out fine:** Take "By Rigol's guide" out of the sentence in `rests`. If it turns over with the output, work it out for that too.

## dg1000z-idle-question

- **What we do:** While a burst is on, Beamfind asks where it waits. If no answer comes, the call fails and says that the generator may not know that question, and how to get out of that.
- **What isn't known:** Whether older firmware knows it. The question is in the guide from October 2016. An unknown one costs the connection.
- **What settles it:** The sheet, step 21: whether its first call gets through, and on which firmware.
- **If it turns out fine:** Nothing to do. If a firmware doesn't know it, leave the question out for that one, and say as on the Siglent that the output can wait at the signal's highest level.

## dg1000z-burst-timer

- **What we do:** A burst's timer takes at least the time of its cycles and 2 µs more, and at least 2.0166 µs.
- **What isn't known:** Which guide is right. That's from the programming guide (PG p. 2-83). The user's guide has 1 µs for both (UG p. 2-67). One that's too short gets longer without an error.
- **What settles it:** The sheet, step 21: at the panel, a burst of 1 cycle at 1 MHz by the inner timer gets a period of 2 µs. If the screen keeps the 2 µs, 1 µs beside the cycles is enough.
- **If it turns out fine:** Correct `burst_gap_s` in the row, and the shortest period in the catalog.

## dg1000z-level-steps

- **What we do:** A level counts as taken if it reads back within 0.1 mV or one step of its fourth digit, whichever is more.
- **What isn't known:** Whether the generator rounds what a program sets. The guide gives an amplitude's steps as 0.1 mVpp or four digits (UG p. 5-3), and says nothing of the other levels. A comment in one owner's program says that the offset has steps of 1 mV. Its answers have seven digits.
- **What settles it:** The sheet, step 5, for an amplitude of 2.3456 Vpp and an offset of 1.2345 V.
- **If it turns out fine:** If both read back exactly, take `setting_matches` out of the driver, and that call out of step 5.

## dg1000z-2mv-at-50

- **What we do:** An amplitude doesn't go below 2 mVpp, at 50 Ω either.
- **What isn't known:** The real least at 50 Ω. The user's guide has 1 mVpp there (UG p. 5-3). The programming guide has 2 mVpp and names no load (PG p. 2-182).
- **What settles it:** No step yet. At the panel, with both outputs off: a load of 50 Ω and an amplitude of 1 mVpp. What does the screen show?
- **If it turns out fine:** Halve `minimum_amplitude` at 50 Ω, and correct the sentence below the page's table.

## dg1000z-fast-pulse

- **What we do:** Above about 20 MHz, a pulse gets the 16 ns that are its shortest, though the guide's own limit leaves no room for any.
- **What isn't known:** How long a pulse can be at 25 MHz. The guide has that as its highest frequency on a DG1062Z (UG p. 5-1), and wants 32 ns of the 40 ns to stay free (PG p. 2-159).
- **What settles it:** No step yet. On a DG1062Z at the panel, with both outputs off: a pulse of 25 MHz. What are the shortest and the longest width that it takes?
- **If it turns out fine:** Put the numbers that were seen in `shortest_gap`.

## dg1000z-off-gap

- **What we do:** A stop of both channels sends CH2's OFF 0.4 s after CH1's, and asks nothing before that. One owner's DG1022Z gave no answer for 0.35 s after a new waveform, so a question in that time costs the connection. The notice and the page say that we aren't sure whether a turn-off gets through right behind a new waveform.
- **What isn't known:** Whether an OFF can get lost. One owner's Siglent lost settings that came right behind another one. Nobody has said that of a DG1000Z, and nobody has tried an OFF right behind a new waveform.
- **What settles it:** No step yet. Beamfind always waits, so steps 7 and 10 of the sheet only show that both go off. It takes a small program, with nothing but a scope connected. Each of these goes out without a pause in between, ten times from the same start:
  - With both on, `:OUTP1 OFF` and `:OUTP2 OFF`, then half a second later `:OUTP1?` and `:OUTP2?`: are both off?
  - With CH1 on, `:SOUR1:FUNC SQU` and `:OUTP1 OFF`, then half a second later `:OUTP1?`: is it off?
- **If it turns out fine:** Take `off_gap_s` out of the driver, and the page's point on it. Take the first half of the doubt out of `unsure`, off the page and out of INSTRUMENTS.md. The Siglent's driver sets it too, so the class and drivers/generator.md keep it until `sdg-off-gap` is settled as well.

## dg1000z-rear-sockets

- **What we do:** The two Sync/Ext Mod/Trig/FSK sockets and 10MHz In/Out count as live with both outputs off, and each stop names them.
- **What isn't known:** Whether the first two give anything then, and how many volts. The guide has the Sync signal come while its channel's output is on (UG p. 1-11), doesn't say that it stops with it, and calls it TTL-compatible (UG p. 5-6).
- **What settles it:** The sheet, step 15, for CH1's socket and 10MHz In/Out.
- **If it turns out fine:** Put what was seen in `_rear` and `fixed_outputs`, on the pages, and where there's no tag: in README.md, and in the DG1000Z's section in `src/beamfind/guides/setup.md`. If nothing comes out of them then, `always_live` needn't name them. They stay in `cannot_switch`, since Beamfind has no command for them.

## dg1000z-pa1011

- **What we do:** The page and each approval name the PA1011 amplifier, since Beamfind can't see one. It never asks `:PA?`.
- **What isn't known:** Whether `:PA?` gets an answer when no amplifier is connected. If it doesn't, the question costs the connection.
- **What settles it:** No step yet. A small program, with both outputs off and no amplifier: `:PA?`, then `*IDN?`. Which of them is answered?
- **If it turns out fine:** Ask it, and turn nothing on while the amplifier is on. The amplifier's sentence in `approval_caveat` can go then. The one on the page about its own offset stays.

## dg1000z-inverted-offset

- **What we do:** While a channel is inverted with an offset, its peaks count as unknown. Beamfind refuses to set that, and to turn it on. An inverted output without an offset is allowed.
- **What isn't known:** Where the offset goes. By the guide it stays (PG p. 2-58, UG p. 2-87). Siglent's manual says the same of its generators, and one owner measured on an SDG2042X that it turns over too.
- **What settles it:** The sheet, step 17, for a sine of 0.5 Vpp with an offset of 0.5 V.
- **If it turns out fine:** If the offset stays, take `inverted_offset` out of the driver, which ends both refusals. If it turns over, work the peaks out that way. Either way the point on the page goes.

## dg1000z-align-phase

- **What we do:** Each result that sets a phase says that it's only certain between CH1 and CH2 once somebody presses Align Phase at the generator. The page says so too. Beamfind doesn't send that command, since it sets up both channels anew.
- **What isn't known:** Whether a phase that a program sets holds between the channels by itself. By the guide, two sines of the same frequency at 0° and 180° may stand otherwise until the key is pressed (UG p. 2-9).
- **What settles it:** The sheet, step 12, for a phase that's set while both are off. No step yet for one that's set while they're on.
- **If it turns out fine:** Take the note out of `write_setting`, and the sentences off the page.
