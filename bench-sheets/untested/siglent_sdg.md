# Siglent SDG2000X and SDG1000X (`siglent_sdg`)

[How to use this list](README.md). "The sheet" is [siglent-sdg.md](../siglent-sdg.md). PG is Siglent's *SDG Series Programming Guide* (PG02_E05C), UM the *SDG2000X User Manual* (UM0202X-E02C), and DS the data sheets of the two series (EN02H and EN01I). All that we know from owners is from the SDG2000X, so a report on one series doesn't settle an entry for the other. Some of the code is in the class that the Tektronix generators use too, and some in `_two_channels.py`.

## sdg-off-gap

- **What we do:** A stop of both channels sends CH2's OFF 0.3 s after CH1's. The notice and the page say that we aren't sure whether the generator takes every command that comes close behind another.
- **What isn't known:** Whether an OFF can get lost. One owner's SDG2042X lost a setting that came right behind another one, twice, and none with a question in between. Nobody has seen an OFF get lost. Another owner's took up to 0.26 s for its switch.
- **What settles it:** No step yet. Beamfind always waits, so steps 7 and 10 of the sheet only show that both go off. It takes a small program of its own, which the person at the bench runs, with nothing but a scope connected. Each of these pairs goes out without a pause in between, ten times from the same start:
  - `C1:BSWV FRQ,2000` and `C1:BSWV AMP,2`, then `C1:BSWV?`: did it take both?
  - With CH1 on, `C1:BSWV WVTP,SQUARE` and `C1:OUTP OFF`, then `C1:OUTP?`: is it off?
  - With both on, `C1:OUTP OFF` and `C2:OUTP OFF`, then `C1:OUTP?` and `C2:OUTP?`: are both off?
- **If it turns out fine:** If no OFF got lost, take `off_gap_s` out of the driver, and the page's point on it. Rigol's DG1000Z sets it too, so the class and drivers/generator.md keep it until `dg1000z-off-gap` is settled as well. If no setting got lost either, take the second half of the doubt out of `unsure`, off the page and out of INSTRUMENTS.md. Beamfind still reads the channel after each setting, since the generator cuts a value off without a word.

## sdg-shape-off-only

- **What we do:** The waveform changes only while the channel is off. While it's on, Beamfind refuses a new one.
- **What isn't known:** What comes out as it changes. DC has an offset of its own, and a pulse a delay, as one owner found.
- **What settles it:** The sheet, step 15, for a sine, a square and DC. No step yet for a ramp and a pulse.
- **If it turns out fine:** Let `live_problem` take the changes that were clean, in place of the shape in `off_only`, and correct the page and step 8 of the sheet. DC stays for a channel that's off unless its offset can be read before: the generator shows a waveform's own values only once it's chosen.

## sdg-polarity-off-only

- **What we do:** The polarity, too, changes only while the channel is off.
- **What isn't known:** Whether the voltage jumps as the output turns over, and where an offset goes, which is the next entry.
- **What settles it:** No step yet. Beamfind refuses it, so the person would do it at the panel, under Utility > Output Setup > Polarity (UM p. 108), with only the scope connected: a sine of 0.5 Vpp, once with an offset of 0 V and once with 0.5 V.
- **If it turns out fine:** Without a jump, take the polarity out of `off_only` and off the page, for a signal without an offset at least.

## sdg-inverted-offset

- **What we do:** While a channel is inverted with an offset, its peaks count as unknown. Beamfind refuses to set that, and to turn it on.
- **What isn't known:** Where the offset goes. By the manual it stays (UM p. 108). One owner measured on an SDG2042X that it turns over too: +0.5 V came out as −0.5 V.
- **What settles it:** No step yet. The same look as for `sdg-polarity-off-only`.
- **If it turns out fine:** Work the peaks out by what was measured, and take `inverted_offset` out of the driver, which ends both refusals, and the point off the page.

## sdg-coupled-refused

- **What we do:** While tracking, a coupling or Wave Combine is on, Beamfind sets nothing and turns nothing on. It says that what's done to one channel may switch the other.
- **What isn't known:** Whether CH2's output switches along with CH1's while tracking is on: the manual speaks only of CH1's settings or states (UM p. 113). And whether Wave Combine brings CH1's signal out at CH2 while CH1 is off.
- **What settles it:** For tracking, the sheet, step 13. No step yet for Wave Combine: CH1 off, CH2 on with only the scope on it, and Wave Combine switched on for CH2 at the panel.
- **If it turns out fine:** Say what was seen on the page, in place of "we don't know yet", and in the refusal, in place of "maybe". Its text is in `depend` in `_two_channels.py`, for every family that uses it. The refusal stays until Beamfind works out both channels together.

## sdg-am-refused

- **What we do:** While a modulation is on, a channel's peaks count as unknown, since AM may go past the levels that are shown. Beamfind sets nothing on it and doesn't turn it on.
- **What isn't known:** How high AM goes. By the manual the signal is half as high as set at a depth of 0 %, and as high as set at 120 % (UM p. 54). One owner measured ±1.1 V from 1 Vpp at 120 %, on an SDG2042X with 2.01.01.38R4. Another one measured 1.51 V peak to peak from 2 Vpp at 50 %, on an SDG2122X with 2.01.01.23R8, so less than what was set.
- **What settles it:** The sheet, step 16, for 1 Vpp with AM at 50, 100 and 120 %.
- **If it turns out fine:** If AM never went past what's set, say so in the refusal, in place of "may go past". It stays until Beamfind works out modulated signals. That would take the kind of modulation and its depth, and the highest that was measured.

## sdg-harmonics-unread

- **What we do:** If the question for harmonics gets no answer, that call fails, and after a turn-off Beamfind goes on without it, until it's restarted or another firmware answers. The status and each approval then say that harmonics can't be read. A call under a grant is refused.
- **What isn't known:** Whether every firmware answers it. An SDG2042X on 2.01.01.38R4 didn't, and its owner doesn't say with which waveform: the guide has the question for a sine only (PG p. 130). Two SDG2122X, on 39R7 and 39R7T2, did.
- **What settles it:** The sheet, step 1, on firmware 2.01.01.38R4 with a sine on both channels.
- **If it turns out fine:** If it's answered there too, take `_silent`, `_answers` and `unseen` out of the driver, and the sentences off the page and out of step 1 of the sheet. No other driver needs them, so the class can lose `unseen`, `_unseen` and `_require_shown`, and drivers/generator.md its sentence. The question itself stays.

## sdg-5v-above-step

- **What we do:** Above 20 MHz, or 10 MHz on an SDG1000X, Beamfind refuses a signal whose peaks go past ±5 V at High Z.
- **What isn't known:** Whether that holds for the offset too. The data sheets halve only the amplitude there (DS p. 9). One owner's SDG2042X kept every level inside ±5 V.
- **What settles it:** No step yet. Beamfind refuses it, so the person would set it at the panel, with both outputs off and nothing connected: a sine of 2 Vpp at 25 MHz and High Z, then an offset of 6 V. Which offset does the screen show?
- **If it turns out fine:** If it's 6 V, set `steps_halve_peak` to False, which halves only the amplitude, and correct the page's table and the sentence below it.

## sdg-2mv-at-50

- **What we do:** An SDG2000X's amplitude doesn't go below 2 mVpp at 50 Ω either. An SDG1000X's goes down to 1 mVpp there.
- **What isn't known:** The real least at 50 Ω. The data sheets let it be set down to 2 mVpp at High Z, and halve their levels at 50 Ω (DS p. 9). One owner's SDG2042X showed no less than 2 mVpp at any load.
- **What settles it:** No step yet. At the panel, with both outputs off: a load of 50 Ω and an amplitude of 1 mVpp. What does the screen show?
- **If it turns out fine:** If an SDG2000X takes 1 mVpp, take its case out of `minimum_amplitude`, and the half sentence off the page. If an SDG1000X doesn't take it, the 2 mVpp are for both.

## sdg-load-rounding

- **What we do:** At a load other than 50 Ω and High Z, a level counts as taken if it reads back up to 0.3 mV off.
- **What isn't known:** How far off it can be. On one owner's SDG2042X it was up to 0.3 mV.
- **What settles it:** No step yet: the sheet keeps both channels at High Z. Both outputs off, three amplitudes at 75 Ω and three at 600 Ω, each read back.
- **If it turns out fine:** Put the most that was seen in `odd_load_v`, or take that out if they read back exactly.

## sdg-pulse-gap

- **What we do:** A pulse, and the gap behind it, each get at least the data sheet's shortest width, or half of both whole edges if that's longer. A delay goes up to one period.
- **What isn't known:** The real limits. The data sheets have only the shortest pulse and the shortest edge (DS pp. 7 and 8). The gap and the delay are from one owner's SDG2042X, the gap from a single reading. That the pulse itself needs as much is our guess.
- **What settles it:** No step yet. At the panel, with both outputs off: a pulse of 1 kHz with edges of 10 µs. What are the shortest and the longest width that it takes?
- **If it turns out fine:** Put the numbers that were seen in `shortest_pulse`, and a delay's in `_pulse_problem` in `_two_channels.py`.

## sdg-network-first

- **What we do:** Setup proposes the network port, and the pages warn of USB on Linux. Over USB Beamfind sends no clear and asks for no status byte, but as a stop's last resort. The notice says that we aren't sure whether USB holds up.
- **What isn't known:** Whether USB answers reliably, and on which firmware. One owner's SDG2122X sent answers that Linux threw away, and it refused the clear. Another's SDG2042X got stuck, on messages of a kind that Beamfind doesn't send.
- **What settles it:** The sheet, part 7, on Linux.
- **If it turns out fine:** Once it ran well on several, take the warnings off the pages and out of the Siglent's section in `src/beamfind/guides/setup.md`, which has no tag, and offer both links alike. Take the first half of the doubt out of `unsure`, off the page and out of INSTRUMENTS.md, and look at `no_class_requests` again. In `reached_by`, `untried=True` goes for each link that the sheet has run over, the network too.

## sdg-output-word

- **What we do:** In the answer to `OUTP?`, only what the guide shows counts, and `POWERON_STATE`, which newer firmware added. With any other word in it the output reads `unknown`, also behind an OFF, and a note shows the generator's whole answer. Nothing is set or turned on then. A turn-off goes out, but it can't be confirmed.
- **What isn't known:** Whether newer firmware adds another word there, and what it means.
- **What settles it:** No step. An answer from a real one, in that note.
- **If it turns out fine:** Add that word to `_OUTPUT` by its name, once we know what it means. Never let an unknown one pass behind an OFF: it could mean that the output is live all the same.

## sdg-usb-ids

- **What we do:** Each of the three USB IDs stands for all five models.
- **What isn't known:** Which model has which. Owners saw two of them on an SDG2122X, `1102` and `ee38`.
- **What settles it:** The sheet, step 20, which writes them down.
- **If it turns out fine:** Say in INSTRUMENTS.md which model was seen with which. Once every model has been seen with one ID only, correct `_ROWS`, and `rows_for_pid` can go.

## sdg-rear-sockets

- **What we do:** Aux In/Out and 10 MHz In/Out count as live with both outputs off. Each approval names them, and so does each stop. The pages say to connect them only to inputs that can take 5 V.
- **What isn't known:** Whether they give anything then, and how many volts. The manuals don't say that turning an output off stops them. For a high level on Aux In/Out, the data sheet has only the least, 3.8 V (DS p. 12).
- **What settles it:** The sheet, step 14.
- **If it turns out fine:** Put what was seen in `_rear` and `fixed_outputs`, on the pages, and where there's no tag: in README.md, and in the Siglent's section in `src/beamfind/guides/setup.md`. If nothing comes out of them then, `always_live` needn't name them. They stay in `cannot_switch`, since Beamfind has no command for them.

## sdg-sweep-peaks

- **What we do:** With a sweep on, the peaks count as those of the plain signal.
- **What's known:** An owner's SDG2122X (2.01.01.23R8) gave 1.03 to 1.04 V from peak to peak for 1 Vpp, from 1 kHz to 1 MHz, up and down, linear and logarithmic, by itself and on request. Our AFG2021 kept its peaks too.
- **What isn't known:** Whether that holds above 1 MHz and for the other models, and what the output gives while a sweep waits for its trigger.
- **What settles it:** The sheet, step 17.
- **If it turns out fine:** Take the point off the page. If the signal goes past its levels, let `peaks_unknown` name the sweep again.

## sdg-sweep-off-only

- **What we do:** The sweep's switch, and whether it waits for a trigger, change only while the channel is off.
- **What isn't known:** What comes out as they change. The sweep comes on with the settings that it had last, which nobody has approved. No level is among them.
- **What settles it:** No step yet. At the panel, with the scope waiting for more than the level that's set: the Sweep key on and off, ten times.
- **If it turns out fine:** Take `sweep_mode` out of `off_only`, and off the page. The switch stays there.

## sdg-sweep-first

- **What we do:** The sweep goes on first, and only then its start, stop, time, spacing and source go out.
- **What isn't known:** Which firmware throws away what's sent before. One owner's SDG2042X did, on 2.01.01.38R4. Another one's took it, on 2.01.01.23R7.
- **What settles it:** No step yet, and nothing hangs on it: this order suits both.
- **If it turns out fine:** Nothing to do. Take the entry out once an SDG1000X has been seen.

## sdg-burst-rests

- **What we do:** While a burst is on, each approval and the turn-on's result say that the output stands still at one level of its signal between two bursts, which can be its highest. The page says it too.
- **What isn't known:** Which level that is, for a sine, a square and a pulse. An owner's SDG2122X (2.01.01.23R8) waited at 0 V with a sine without an offset. For a square and a pulse, neither the guide nor an owner says. It should always be inside the peaks.
- **What settles it:** The sheet, step 18.
- **If it turns out fine:** Say in the approval which level it is, or leave the line out for a waveform that waits at its offset or its low level.

## sdg-burst-timer

- **What we do:** Beamfind refuses a timer that's shorter than the cycles and 0.99 µs. A generator that lengthens one all the same ends the call with "did not read back as requested".
- **What isn't known:** Whether the manual's formula is exact, and whether more cycles or a lower frequency lengthen the timer as well. One owner's SDG2042X lengthened one by the formula, with a gate. A delay doesn't lengthen it: the same owner asked for one longer than the timer, and the delay was cut.
- **What settles it:** The sheet, step 18, last part.
- **If it turns out fine:** Nothing to do. If less is needed, take the 0.99 µs out of `_burst_problem`.

## sdg-burst-set-back

- **What we do:** As a burst comes on, Beamfind sets the number of bursts for one trigger to 1 and the delay to 0, each only if the generator shows more. If it shows more all the same, the status and the approval say so.
- **What isn't known:** Whether newer firmware takes `COUNT`, as the guide has it (PG p. 47), for what its answer calls `COUNTER`. An owner's older SDG2042X ignored it and showed no such number. The same one took a delay of 0 as 0.68 µs.
- **What settles it:** No step yet. With newer firmware and nothing connected: at the panel, a burst of 5 cycles that waits, with a Burst Counter of 3 and a delay of 1 ms, and the burst off again. Then `gen_configure(channel="CH1", burst=True)`. What does the screen show for both?
- **If it turns out fine:** Nothing to do. If the counter stays at 3, send it by its other name, or say on the page that the person sets it back.

## sdg-trigger-both

- **What we do:** Before each trigger, Beamfind asks whether one trigger starts both channels, and sends none if so.
- **What isn't known:** Whether that holds for a sweep too. The guide (p. 60) doesn't say, and somebody's notes on newer firmware have it for bursts only. Where the setting is at the panel is from those notes too.
- **What settles it:** No step yet. With newer firmware on an SDG2000X: both channels with a burst that waits, the setting on, and one press of the Trigger softkey. Then the same with a sweep.
- **If it turns out fine:** Keep it for bursts, and take it off for sweeps if the second channel stays still.

## sdg-fm-peaks

- **What we do:** With FM on, the peaks count as those of the plain signal. The highest frequency that it reaches decides whether the levels halve.
- **What's known:** An owner's SDG2122X (2.01.01.23R8) gave 2.05 V from peak to peak for 2 Vpp with 10 kHz and a deviation of 2 kHz. With 100 kHz at 1 Vpp it gave 1.03 V, the same with a deviation of 0 and of 50 kHz.
- **What isn't known:** Whether that holds for the other models and firmware, and whether a real one halves its levels by the frequency that it reaches or by the plain one. We take the stricter.
- **What settles it:** The sheet, step 19, for the first. For the second there's no step yet: at the generator, 19 MHz with 15 Vpp and FM with a deviation of 2 MHz. Does the amplitude on the screen change?
- **If it turns out fine:** Take the point off the page. If the signal goes past its levels, let `peaks_unknown` name FM again.
