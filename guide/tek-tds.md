# Using a TDS 540C, 754C or 784C

These Tektronix scopes are reached over GPIB, through an adapter that speaks VXI-11. [Claude adds yours with you](bench-file.md#an-instrument-behind-a-network-adapter). The scope has to be set to Talk/Listen, under SHIFT, UTILITY, System, I/O, Port GPIB, Configure. The tools are those on [the scope page](scope.md), but for the digital lines.

**This driver is confirmed on a TDS 784C with firmware v5.0e** (2026-12-25). It's a 754C that was upgraded: it calls itself a 784C, and Beamfind goes by that. Its commands come from Tektronix's *TDS Family Oscilloscopes Programmer Manual* (070-9876-00, "PM" below). Nobody has tried it on a TDS 540C or an ordinary 754C, or on another firmware. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold for those until somebody has. The [bench sheet](../bench-sheets/scope-tds.md) would do that.

## If you know the MSO2000

- **InstaVu has to be off for a recording.** In InstaVu a Single never ends, so Beamfind refuses it and says how to turn InstaVu off. It isn't rare: the scope can come up in InstaVu when you switch it on.
- **Fast settings need one more step.** With Repetitive Signal on, which is the factory setting, the scope builds a fast record from many acquisitions. Beamfind refuses a recording below the times in [the table](#fast-signals).
- **Between `scope_arm` and `scope_fetch` nobody watches.** Asking would take the bus from other programs. So the result says that the trigger came in between, and not when.
- **It can be slow.** Most answers take 30 to 40 ms, but the one after a channel is turned on took 5 s, and a screenshot takes about 6 s. The first answer after a recording starts can take more than a second. Beamfind's time limits allow for all that.
- **The scope changes what it can't have, and says nothing.** 500,000 points became 250,000, and 10 ns a division 12.5 ns. Compare `accepted` with what was asked.

## The inputs

> **At 50 Ω an input takes 5 V rms and no more,** with peaks up to 30 V (*Performance Verification and Specifications*, 070-9874-02, p. 2-19). At 1 MΩ it takes 300 V, less above 1 MHz.

`scope_status` shows each channel's `impedance`.

- **Claude can switch 50 Ω on without an approval prompt,** since only the scope's own input is at risk. It has to give the highest voltage that your source can put there as `max_v`, DC plus AC peak, and Beamfind refuses more than 5 V: `{"channels": {"CH1": {"impedance": "50ohm", "max_v": 1}}}`. **Beamfind can't check that number.** It stays on until somebody sets `"1Mohm"`. Tried on a TDS 784C (2026-12-26).
- **An active probe needs 50 Ω, and the scope switches it on by itself** when you connect one. It doesn't switch it off when you take the probe away (user manual 070-9869-00, p. 3-8). Then set `"1Mohm"` before you connect anything else.
- **At 50 Ω the largest scale is 1 V a division** at the input, and a larger one goes down to that (the same, p. 3-7). The result says which scale it has then. It stays there when you go back to 1 MΩ. With AC coupling, signals under 200 kHz don't read right.
- **A restored setup switches 50 Ω off, and never on.** The result says so if it switched one off, or left one off that was saved at 50 Ω. If an active probe is on that input, have Claude switch it on again.

The scope reads the probe's ratio from the probe, so `probe_ratio` can't be set.

## Settings

`scope_configure` works as on the MSO2000, with these differences:

| Setting | On these scopes |
|---|---|
| `timebase.record_length` | In points: 500, 1,000, 2,500, 5,000, 15,000 or 50,000. With Option 1M or 2M also up to 500,000 (PM p. 2-175) |
| `timebase.trigger_percent` | Where the trigger lies in the record: 0 is its first point and 100 its last. There's no `delay_s` |
| `bandwidth_limit` of a channel | `"20mhz"`, `"250mhz"` or `"full"` |
| `trigger.holdoff_s` | 250 ns to 12 s (PM p. 2-287). Otherwise the scope chooses it. `holdoff_by` in the status says who does |
| `acquisition.averages` | Any number from 2 to 10,000 (PM p. 2-51) |

- **A record is as long as its points.** There are 50 points a division, so 50,000 points at 1 ms a division last 1 s, a hundred times the screen. The scope's Fit to Screen squeezes a long record onto the screen. Beamfind refuses a new recording while it's on. <!-- untested: tek-tds-fit-to-screen -->
- **`position_div` goes from -5 to 5** (PM p. 2-74).
- **With a current probe that the scope recognizes, such as a TCP202, the status calls amps volts.** The scope has no question for a channel's unit. So the scale and the trigger level read as volts, with the right numbers, and a recording in amps is refused.
- **With a current probe amplifier on a plain BNC, the scope shows volts.** For an AM 503B, set the channel to 50 Ω, DC coupling and 10 mV a division, and leave it there. Each 10 mV is then as many amps as the amplifier's CURRENT/DIVISION says (AM 503B and AM 5030 manual, 070-8766-05, pp. 1-7 and 2-10).
- **A new scale moves the trigger level a little.** On the bench 248 mV became 238 mV. The result says so. Give the level in the same call or a later one.

## Fast signals

One acquisition fills a record from these times a division up:

| Channels on | TDS 540C | TDS 754C | TDS 784C |
|---|---:|---:|---:|
| 1 | 25 ns | 25 ns | 12.5 ns |
| 2 | 50 ns | 25 ns | 25 ns |
| 3 or 4 | 100 ns | 50 ns | 50 ns |

The 784C's were measured, and the others follow from their sample rates (070-9874-02, p. 2-10). <!-- untested: tek-tds-fast-limits --> For anything faster there are two ways:

- **For one event,** have Claude send `ACQuire:REPEt OFF` with `command_set`. Each acquisition is a record then. The scope works out the points between its samples, and the result says so. A detail between two samples isn't real.
- **For a signal that repeats,** let the scope run, stop it, and read it with `scope_capture(record="on_screen")`.

## Recordings

- **More channels can mean shorter records.** With three or four on, 130,000 points is the most (070-9874-02, p. 2-11). If `scope_arm` has to turn channels on and that shortens the record, it stops there: call it again. So does `scope_capture`.
- **A new recording is really new.** Before each one Beamfind sets the scope's count of acquisitions to 0, by writing CH1's position again as it was.
- **Sample and Average can be recorded.** Hi Res, Envelope and Peak Detect can't, nor can FastFrame, extended acquisition length or the delayed time base.
- **Reading the screen gives that record's own volts and times,** whatever has been set since. The settings shown are the scope's now.
- **A channel that you turned on after the recording isn't in it.** On the screen Beamfind can't tell it from a signal that lies below the scale throughout, so it refuses that channel and names both causes. Move the trace onto the screen and take a new recording.
- **RUN/STOP goes on working as before.** A Single changes the scope's Stop After setting. Beamfind puts it back to "RUN/STOP button only" if it was that.
- **If the connection breaks during a recording,** the scope can be left at Normal trigger mode. The message says which mode it had.
- **Leave the panel alone during a capture,** and between `scope_arm` and `scope_fetch`. Beamfind compares the settings before and after, but it doesn't see everything.

## Screenshots and setups

- **The scope has no PNG,** so Beamfind takes its bitmap and makes one. While that's read, the scope shows a message that a hard copy is in progress. It isn't in the picture, and nothing is printed. The TDS 540C is black and white, and nobody has seen its picture come through yet. <!-- untested: tek-tds-540c-picture -->
- **`scope_setup_restore` sends only the settings that differ,** each by its own command, and leaves the scope stopped. If a setting still differs, it says so. Beamfind has no command for some, such as cursors, math and colors.

## Not supported

`scope_configure` sets an edge trigger on a channel or the power line. For other triggers and the auxiliary input use the panel: `scope_status` shows their type. Beamfind starts no calibration, never locks the panel and doesn't touch the scope's disks. Other TDS models are refused, since nobody has checked whether they take the same commands. <!-- untested: tek-tds-other-models -->
