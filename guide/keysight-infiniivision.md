# Using a Keysight InfiniiVision 2000 X, 3000 X or 3000T

This page is for the DSO-X and MSO-X models 2002A to 2024A, 3012A to 3104A and 3012T to 3104T, from Agilent or Keysight. The 1000 X-Series, the 3000G and the 4000 X-Series aren't supported yet.

**We haven't tested this on a real scope yet.** Beamfind's commands come from Keysight's programmer's guides (pages here are the 2000 X-Series', 02.66), and we've tried them only on a simulated scope. We still have some questions, above all whether a recording that Beamfind calls new always is. <!-- untested: infiniivision-marks --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-infiniivision.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## First: does it have a generator?

**The built-in generator (WaveGen) is an option, and it decides which driver the scope takes.** Look under [Help] > About Oscilloscope whether its licence is listed. A trial counts. **Don't press Wave Gen to find out:** that key switches the output on and off.

- **With it:** `driver = "keysight_infiniivision_s"`. Beamfind reads whether the output is on and switches it off, with `scope_gen_output_off` or `bench_safe`. It never turns it on. <!-- untested: infiniivision-generator -->
- **Without it:** `driver = "keysight_infiniivision"`.

**If the driver doesn't fit,** Beamfind says so in the first result, since the scope lists its options. A scope without the option may not answer the other driver at all. <!-- untested: infiniivision-options -->

**On a 3000 X or 3000T, a power supply rejection test sweeps the generator too.** Beamfind can't see whether one runs, so each stop names it among what it can't switch. End it at the scope. <!-- untested: infiniivision-rejection-test -->

## Connect it

**By USB,** at the DEVICE port on the back: plug it in, and Claude finds it with `bench_scan` and [adds it with you](bench-file.md). **If `bench_scan` has no driver for it,** the scope has a USB ID that we don't know. Please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose) the one that `lsusb` shows, without the serial number. <!-- untested: infiniivision-usb-ids -->

**By the network,** if the scope has the LAN/VGA module: give it a fixed address and tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest. **Anybody on that network can operate the scope too.** Nobody has tried Beamfind over this port yet. <!-- untested: infiniivision-network -->

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | Takes one new recording, or with `record="on_screen"` saves what the scope holds. Then `capture_window` and `capture_info` read it |
| `scope_arm`, `scope_fetch` | For an event that Claude causes, such as a supply's turn-on: arm the scope, cause the event, fetch the recording |

**The digital lines of an MSO aren't read yet.**

## Is a recording really new?

**This scope can show it, by its guide.** It keeps marks of what happened: a trigger came, it was started, a key was pressed. Beamfind stops it, empties the marks, and lets it take a single recording. If the marks then show that one alone, the recording is `new`. Nothing is forced first, so what was on the screen is lost only to the new recording. **Nobody has seen yet whether a real scope sets these marks as the guide says.** <!-- untested: infiniivision-marks -->

**It's `not known`** if somebody pressed a key just before the scope stopped, changed a setting, or stopped it before the recording was full. You get the points all the same, with the reason.

**In the trigger mode auto, the result doesn't say that there was a trigger.** The scope should wait for one in a single even then, but nobody has checked that. Set the mode to normal if it matters. <!-- untested: infiniivision-single-in-auto -->

**The scope is stopped afterwards.** `scope_configure(run=true)` lets it go on.

## Which points you get

- **From a stopped scope, its own samples,** up to 1 million a channel on a 2000 X and 4 million on the others. It chooses the record length itself, by the time per division and the channels that are on, so there's no `record_length`. A long recording takes a while: an owner's scope needed 17 s for 5 MB over USB. **With the driver for a generator it's 500,000 at most,** since a turn-off has to wait for the answer that's under way. From a longer recording the scope then leaves out samples in between, and the result says so. <!-- untested: infiniivision-speed -->
- **From a running scope, and in average, peak or roll, a condensed record** of up to 62,500 points, which the scope makes for its own measurements (p. 742). A short pulse can be missing in it. The result says which of the two it is. <!-- untested: infiniivision-condensed -->
- **Each point has 8 bits.** What high resolution adds to that is lost. <!-- untested: infiniivision-high-resolution -->

## Read this first

- **Change a setting, then take a new recording.** If you change the scale or the time and then read the old one with `record="on_screen"`, its volts and times can be wrong. <!-- untested: infiniivision-other-settings -->
- **`offset` is the volts at the middle of the screen** (p. 247). For a signal between 0 and 3 V that's 1.5. On a Rigol or Siglent it's the other way round.
- **Compare the first numbers with the scope's screen,** its scales and the probe's ratio above all.
- **An offset or a level that's out of range** becomes the nearest that fits. Beamfind reads each setting back and tells you.
- **50 Ω, on a 3000 X or 3000T:** Claude has to give the highest voltage at the input, and more than 5 V is refused. After too much voltage the scope goes back to 1 MΩ by itself, and the status says so. **The input can be damaged all the same,** and that protection only works while the scope is on (3000T user's guide, p. 32). <!-- untested: infiniivision-50-ohms -->
- **Pictures have inverted colours** unless the scope's option Invert Graticule Colors is off. <!-- untested: infiniivision-picture -->
- **Beamfind doesn't switch these outputs:** the Demo 1 and Demo 2 terminals, and TRIG OUT on the back, which can pulse.

## A first look

1. Put a probe from CH1 on the Demo 2 terminal. Set the ratio on the probe, and tell Claude which it is.
2. Ask for `scope_status()` and `scope_screenshot()`, and compare the two.
3. Ask for this, with your probe's ratio and only CH1 on:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": 1, "coupling": "dc"}},
       timebase={"seconds_per_div": 0.0005, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "normal"},
       run=true)
   ```

4. Then `scope_capture()`. Claude can now measure the signal in the saved points.

## Settings

- **`probe_ratio` first, or in the same call.** A new ratio also moves the scale, the offset and the trigger's level. A probe that the scope recognises keeps its own.
- **`bandwidth_limit`** is `25mhz` or `full`.
- **XY, roll, zoom, segments and average** are set at the panel. With XY, zoom or segments on, Beamfind doesn't read the points, and with average or roll it takes no new recording.
- **A channel can be in amps, or inverted,** if somebody set that at the panel. The results give the unit beside each number.

## If it stops answering

Beamfind never clears this scope's connection. After a lost answer the next call opens a new one. If it still doesn't answer, unplug its cable and plug it in again. If that doesn't help, switch it off and on.
