# Using a TDS1000B, TDS2000B, TDS2000C, TBS1000 or TBS1000B

These small Tektronix scopes are reached over the USB port on their back. Claude finds one with `bench_scan` and [adds it with you](bench-file.md). The tools are those on [the scope page](scope.md), but for the digital lines.

**We haven't tested this on a real scope yet.** The commands come from Tektronix's programmer manual (077-0444-03, "PM" below). We still have some questions, above all whether the scope's count of recordings goes back to 0 when it should. <!-- untested: tds2000-count --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-tds2000.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## Which scopes

- **With USB:** the TDS1000B, TDS2000B, TDS1000C-EDU, TDS2000C, TBS1000 and TBS1000B series. [The list](../INSTRUMENTS.md#tektronix-tds1000b-to-tbs1000b-tek_tds2000-driver) has every model.
- **Not the older TDS1000 and TDS2000 without a letter,** such as a TDS 2012. They have no USB, only a module with a serial and a GPIB port. Nor the TDS200, the TPS2000, the TBS1000C and the TBS2000.

**If `bench_scan` doesn't know your scope:** it goes by the USB product number, and Tektronix's manuals don't give those. Beamfind has the ones that people have published. Run `lsusb` on the lab machine, look for the line with `0699:`, and [tell us](https://github.com/timothybrown/beamfind/issues) the number and the model. <!-- untested: tds2000-usb-ids -->

**If it doesn't answer:** early TDS1000B and TDS2000B weren't fully USBTMC compliant (Tektronix's note 063-3967). Tektronix has newer firmware for them.

## If you know the MSO2000

- **A record always has 2,500 points,** 250 a division (PM p. 2-113).
- **Channels have no offset.** `position_div` moves a trace, and the volts stay right. It goes from ±10 divisions at 5 V a division and at 200 mV to ±1,000 at 2 mV, with a 1x probe (PM p. 2-55). Beamfind refuses only more than 1,000, so compare `accepted` with what was asked.
- **Set the probe's ratio yourself.** The scope can't tell. `probe_ratio` takes 1, 10, 20, 50, 100, 500 or 1000 (PM p. 2-56). If it's wrong, all volts are wrong by that factor. A new ratio also changes the volts a division and the trigger's level, and the result says to what.
- **`timebase.delay_s` is how long after the trigger the middle of the record is.** It's always on, and 0 has the trigger in the middle.
- **Averages** are 4, 16, 64 or 128 (PM p. 2-42), and the holdoff is 500 ns to 10 s (PM p. 2-196).
- **The time a division goes in steps of 1, 2.5 and 5.** The scope takes the nearest, so 2 µs becomes 2.5 µs. Compare `accepted` with what was asked.

## Recordings

- **A new recording is really new.** Before each one Beamfind sets the scope's count of acquisitions to 0. It does that by moving a channel's position by 0.2 divisions and back. If the count doesn't go to 0, it starts nothing and says so. **If that happens each time, please tell us:** then these scopes don't work as we read the manual. <!-- untested: tds2000-count -->
- **Sample and Average can be recorded.** Peak Detect can't.
- **At 100 ns a division and faster the scope works out points between its samples** (user manual 071-1817-02, p. 76). On a model with 500 MS/s that starts at 250 ns. The result says so. A detail between two samples isn't real.
- **In auto mode at 100 ms a division or slower the scope draws the signal as it comes** ("scan mode"). About a division of what it holds then isn't valid (PM p. 2-68). The scope counts no acquisitions in that mode, so Beamfind reads a slow screen only if there's a count. After a slow capture in auto mode there's none, since the mode is put back: use the capture that you have, by its `capture_id`. A new recording is taken in normal mode, where there's no scan mode. It can last up to about two minutes.
- **Set the display to YT, and the horizontal view to Main,** or a recording is refused. The refusal gives the command.
- **An inverted channel is recorded inverted,** and the result says so. For a recording read from the screen, the scope doesn't say whether it was inverted then.
- **A channel set to amps isn't recorded.** `scope_status` and `scope_configure` then leave out its scale, its probe ratio and its trigger level, and say that it's set for a current probe. `scope_configure` refuses `volts_per_div` and `level_v` for it, since the scope would take them for amps.
- **Reading the screen gives that record's own volts and times,** whatever has been set since. If any setting was changed, the scope no longer says how many acquisitions an average has, and the result says so.

## Screenshots and setups

- **A screenshot is the scope's bitmap,** made into a PNG. For the TBS1000B the manual contradicts itself on whether it has one. If yours gives no picture, please tell us. <!-- untested: tds2000-picture --> With Ink Saver on, its background is white.
- **`scope_setup_restore` sends only the settings that differ,** each by its own command, and leaves the scope stopped. If a setting still differs, it says so. Beamfind has no command for some, such as cursors and math.

## Not supported

`scope_configure` sets an edge trigger on a channel or the power line. For the external input, pulse and video use the panel: `scope_status` shows the type. Beamfind doesn't read math, FFT or reference waveforms, doesn't use the scope's flash drive, starts no calibration and never locks the panel.
