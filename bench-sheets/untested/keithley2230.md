# Keithley 2220 and 2230 (`keithley2230`)

[How to use this list](README.md). "The sheet" is [supply.md](../supply.md). Our own 2230-30-1 with firmware 1.15-1.03 has settled the rest. "Our 2230" below is that one.

## keithley-2220-usb-id

- **What we do:** Beamfind looks for a 2220 under the USB ID `05e6:2220`. INSTRUMENTS.md says that it isn't confirmed, and what to send us if a 2220 isn't found.
- **What isn't known:** Whether all four 2220s have that ID. Two programs by others use it for a 2220-30-1. We've found nothing on the G, J and GJ versions, and nobody has told us of a real one.
- **What settles it:** The sheet, step 1, with a 2220.
- **If it turns out fine:** Take the two sentences out of INSTRUMENTS.md, and the one in the comment on `KEITHLEY_ROWS`. If it's another ID, correct it in the 2220's rows.

## keithley-timer-was-off

- **What we do:** If a channel's timer was off while the channel was on, a live change counts none of that time. It sets the timer one second under what was asked, says that it may fire sooner, and is refused if the channel has been on for longer than that.
- **What isn't known:** From when the supply counts if its timer is switched on only after the channel. Our 2230 counts from when the channel came on, but its timer was on then each time.
- **What settles it:** No step yet. It takes a turn-on without a timer, a live change with one, and a clock.
- **If it turns out fine:** If it counts from the same moment then, `_live_timer` can always count from there. The second way of counting goes, with `_timer_off_reason` and the page's sentence. If it counts from the live change, the refusal can go.

## keithley-timers-back

- **What we do:** Once every output reads off, Beamfind sets each channel's own timer back to what it was before the run. It reads that the main switch is off before each write, sends the delay and then the state without a pause, and reads both back.
- **What isn't known:** Whether the supply takes both right after each other with its outputs off, and right after a stop. A turn-on sends the same two, also with the outputs off.
- **What settles it:** The sheet, step 8, and the settings at its end.
- **If it turns out fine:** Take the tag out.

## keithley-clear-live

- **What we do:** After a lost reply Beamfind may clear the USB connection with an output on. On any other model or firmware than ours, the result then says that nobody has checked what that does to the output.
- **What isn't known:** Whether the output stays on there. On our 2230 it did.
- **What settles it:** No step yet. Step 15 of the sheet pulls the cable, which is something else.
- **If it turns out fine:** Take the doubt out of the note in `recover`, and the sentence off the safety page. That note goes by `bench_checked`. So don't add a firmware there before this was tried on it, or give the note a list of its own. The outputs are read again after a clear either way.

## keithley-combine-lowers

- **What we do:** Before Beamfind joins CH1 and CH2 or parts them, it lowers each setting that would be over a limit if the supply added up the old ones or copied them.
- **What isn't known:** Whether any of these supplies does that. Our 2230 goes to 1 V and 0.1 A by itself each time.
- **What settles it:** No step yet. The sheet never joins CH1 and CH2.
- **If it turns out fine:** Once a 2220 and another firmware have gone to 1 V and 0.1 A too, take out `_lower_for_combine` and the sentence on the page. The refusal if a limit is under these two stays.

## keithley-paired-queries

- **What we do:** Beamfind sends a direct query that names channel 2 only once it has read that CH1 and CH2 aren't joined.
- **What isn't known:** Which of these queries get no answer while they are. On our 2230 `MEASure:VOLTage? CH2` got none, and nobody has tried the others.
- **What settles it:** No step yet. The sheet never joins CH1 and CH2.
- **If it turns out fine:** Let `before_query` hold back only the queries that got no answer.

## keithley-off-by-both

- **What we do:** To stop one channel while another stays on, Beamfind sends two commands, `CHANnel:OUTPut OFF` and `OUTPut:ENABle 0`.
- **What isn't known:** Whether one of them alone stops a channel that's on. The second also ends series mode on our 2230, and leaves the channel disabled.
- **What settles it:** No step yet. Beamfind always sends both, so it takes a program of its own.
- **If it turns out fine:** If the first is enough, `_turn_off` needn't send the second. A stopped channel then stays enabled, so the notes on that and the page's point on `supply_output_off` change.
