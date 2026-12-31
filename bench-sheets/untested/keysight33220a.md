# Keysight 33210A and 33220A (`keysight33220a`)

[How to use this list](README.md). "The sheet" is [keysight33220a.md](../keysight33220a.md). A is the *33220A User's Guide* (33220-90002, Edition 4) and B the *33210A User's Guide* (33210-90001, Edition 4). FM, a sweep and the four-digit steps of a level go by the class that Rigol's DG1000Z has too, so `dg1000z-fm-peaks`, `dg1000z-sweep-peaks` and `dg1000z-level-steps` in [its list](rigol_dg1000z.md) hold here as well.

## k33220a-usb-id

- **What we do:** Beamfind looks for a 33220A under the USB ID `0957:0407` and for a 33210A under `0957:1507`.
- **What isn't known:** Whether the second one is right. It's from usb.ids, a public list. The 33210A's guide prints the 33220A's (B p. 154).
- **What settles it:** The sheet, step 1, on a 33210A: `bench_scan` shows it.
- **If it turns out fine:** Take the sentence off the page and the comment off the rows. If it's the guide's, give the 33210A that one.

## k33220a-names

- **What we do:** Beamfind takes both models with Agilent's name and with Keysight's. On its own network port it refuses one whose serial number is only zeros.
- **What isn't known:** Which name each gives, and whether any gives a 0 for its serial number. Both guides print a 0 in one place and a serial number in another (A pp. 134 and 250, B pp. 144 and 258).
- **What settles it:** The sheet, step 1, by the reply to `*IDN?`.
- **If it turns out fine:** Nothing to do for the names. If one gives a 0, say on the page that it takes USB or GPIB.

## k33220a-inverted-offset

- **What we do:** Beamfind sets no offset on an inverted output, and doesn't turn on one that has both.
- **What isn't known:** Where the offset goes. Both guides say and draw that it stays (A p. 67, B p. 82). A Siglent's guide says the same, and an owner measured there that it turned over too. Then 0 to 3.3 V would come out as −3.3 V to 0 V.
- **What settles it:** The sheet, step 8, with a scope: a square from 0 to 1 V, inverted at the panel.
- **If it turns out fine:** Take `inverted_offset` and `inverted_way` out of the driver, and the point off the page.

## k33220a-conflict-notes

- **What we do:** An error -221 is a note right behind a new waveform, frequency, FM deviation, sweep start or stop, behind a sweep, a burst or FM that comes on, and behind a burst that goes back to its timer. Behind anything else it stops the call. What's read back decides either way.
- **What isn't known:** Which of these really bring one, whether others do in ordinary use, and whether everything that it adjusts reads back.
- **What settles it:** The sheet, steps 4 and 9: the notes in the results, and no call that fails.
- **If it turns out fine:** Take out of `_ADJUSTS` what never brought one, and the first half of `unsure`.

## k33220a-live-levels

- **What we do:** Amplitude, offset, high and low can change while the output is on, inside the approved range.
- **What isn't known:** Whether the output stays inside its levels meanwhile. The guide says that the voltage never goes past the setting as its attenuators switch, but that the signal can break off for a moment (A pp. 183 and 332). It says so of the amplitude alone.
- **What settles it:** The sheet, step 7, with a scope that waits for a peak.
- **If it turns out fine:** Take the doubt off the page. If it jumps, set `levels_live` to False and refuse levels in `live_problem`, as the DG1000Z's driver does.

## k33220a-older-firmware

- **What we do:** Beamfind asks what a pulse keeps as its frequency changes, only while it's on a pulse. If no answer comes, the call fails and says how to go on. A turn-off gets through.
- **What isn't known:** Whether firmware 1.x knows the question. Keysight's page has 1.08 as the last one for a 33220A whose serial number begins with MY43 or SG43. The guide that we have is from 2007.
- **What settles it:** The sheet, step 5, on such a generator.
- **If it turns out fine:** Take the note out of `_pulse_keeps`, and the point off the page.

## k33220a-off-in-a-sweep

- **What we do:** A turn-off goes out at once, also during a sweep or a burst that `gen_trigger` started, which can take minutes. Beamfind never sends `*OPC?` or `*WAI`, which would hold up what comes behind them.
- **What isn't known:** Whether the generator takes it then. By the guide only those two wait (A p. 253).
- **What settles it:** The sheet, step 9.
- **If it turns out fine:** Take the second half of `unsure` out.

## k33220a-steps

- **What we do:** A pulse's width counts as set if it reads back within 5 ns, since the guide has steps of 10 ns for it (A p. 346). Its duty cycle gets the same room.
- **What isn't known:** Whether it rounds what a program sends, and whether it shows that.
- **What settles it:** The sheet, step 5: a width of 1.055 µs, and what's read back.
- **If it turns out fine:** If it reads back what was sent, take `setting_matches` out of the driver.

## k33220a-burst-rests

- **What we do:** The approval says that the output stands still between two bursts at one level of its signal, which can be its highest.
- **What isn't known:** At which. By the guide it's the level of the start phase, which is the offset for a sine, a square and a ramp at 0 degrees (A p. 227). For a pulse it says nothing.
- **What settles it:** The sheet, step 9, with the scope on a pulse from 0 to 1 V.
- **If it turns out fine:** Say the voltage in `rests`, as the DG1000Z's driver does.

## k33220a-sync-after-off

- **What we do:** Each stop lists Sync, Trig Out and 10 MHz Out as live. Beamfind doesn't switch them.
- **What isn't known:** Whether Sync goes on with the output off. The guides don't say (A pp. 68 and 69).
- **What settles it:** The sheet, step 6, with the scope's second input on Sync.
- **If it turns out fine:** If Sync stops with the output, take it out of `_sockets` and off the page.

## k33220a-panel

- **What we do:** Every text about a stop at the panel says to press Local first if the keys do nothing.
- **What isn't known:** Whether the keys are locked while Beamfind uses it, over each link.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Nothing to do. If they always work, take that sentence out.

## k33220a-network

- **What we do:** Beamfind connects to its network port by VXI-11 and says that nobody has tried it.
- **What isn't known:** Whether a stop gets through as on other instruments. The 33220A's guide names VXI-11 (A p. 348). The 33210A's names no protocol, only the LXI class that both have (B p. 3).
- **What settles it:** The sheet, part 5.
- **If it turns out fine:** Take `untried=True` from `Vxi11` in the driver, and the sentence off the page.

## k33220a-gpib

- **What we do:** Behind an adapter, Beamfind reads the event register along with the errors. If it says that the generator was switched on, that ends the approved range.
- **What isn't known:** Whether the register shows a power cycle as the guide says (A p. 268), and whether all else works over GPIB.
- **What settles it:** The sheet, part 6.
- **If it turns out fine:** Take `untried=True` from the adapter's `Vxi11` in the driver.
