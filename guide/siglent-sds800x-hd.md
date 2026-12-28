# Using a Siglent SDS800X HD

This page is for the SDS802X HD, 804X HD, 812X HD, 814X HD, 822X HD and 824X HD, over the USB port on their back. Claude finds one with `bench_scan` and [adds it with you](bench-file.md).

**We haven't tested this on a real scope yet.** Beamfind's commands come from Siglent's *SDS Series Programming Guide* (EN11H, "PG" below), and some of how it reads the answers from what owners have found. We've tried them only on a simulated scope. We still have some questions, above all whether a recording that Beamfind calls new always is, and whether its volts are right at each setting. <!-- untested: sds800-new-recording --> <!-- untested: sds800-volts --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-sds800xhd.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, record length, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | Takes one new recording, or with `record="on_screen"` saves the one that the scope holds. Either way it's the scope's own samples, 12 bits each. Then `capture_window` and `capture_info` read them |
| `scope_arm`, `scope_fetch` | For an event that Claude causes, such as a supply's turn-on: arm the scope, cause the event, fetch the recording |

**It reads 1,250,000 points at most, of all channels together.** A longer one is refused before any of it is read. For a new recording, the scope says how long it is only once it has taken one. So what was on the screen is gone then, and the scope is stopped, in its single mode. Ask for a shorter `record_length`, or name fewer channels. The scope has 10,000, 100,000, 1,000,000 and more. **Start with a short one:** nobody has told us yet how fast these scopes send their points. <!-- untested: sds800-most-points --> A million of them are 6 MB, since a new recording takes three reads. Beamfind gives each read a minute.

## Is a recording really new?

**Beamfind makes its best guess, as on the [Rigol DS1000Z](rigol-ds1000z.md#is-a-recording-really-new):** it forces one recording, has the scope wait for its trigger, and compares the two. <!-- untested: sds800-new-recording --> What was on the screen before is gone then. The table there holds here too, with one difference: after **Run/Stop** while the scope waits, it may hold nothing at all. Beamfind then says that there's no recording.

**Leave the panel alone while Beamfind records.** Some of these scopes may lock their panel while their points are read. Beamfind unlocks it afterwards, and says so if it can't. <!-- untested: sds800-panel-lock -->

## Two settings that Beamfind changes by itself

- **How many digits the scope answers with.** It's three by default (PG p. 41), too few to check a setting. Beamfind sets seven at the first call after it connects. It changes nothing that you see on the scope.
- **A faster way to read the points** (`:WAVeform:ACCelerate`). If it's on, the points may not be those of the latest recording (PG p. 1023). So Beamfind switches it off each time before it reads any, and leaves it off. The result doesn't say so. If you want it back, switch it on again: by Siglent's own notes it's in the SERVICE menu, as WAV ACC. Older firmware doesn't have it, and nobody has seen yet what such a scope does with the command. <!-- untested: sds800-cache-off -->

## Read this first

- **Change a setting, then take a new recording.** If you change the scale or the time and then read the old one with `record="on_screen"`, its volts and times can be wrong. Nothing in the scope's answers shows that. <!-- untested: sds800-old-settings -->
- **Compare the first numbers with the scope's screen,** its scales and the probe's ratio above all.
- **A signal that leaves the screen** counts as cut off, since we don't know how far beyond it the scope's points are right. <!-- untested: sds800-cut-off --> If `clipped` isn't 0, the highest and lowest volts, the mean and the rest leave those points out. Take a larger scale and record again.
- **Stop the scope before you read what's on its screen,** if you want to compare channels. While it runs, each channel can come from another moment, and the result says so. **Setting a trigger mode lets a stopped scope run again,** and the recording that it held is gone.
- **Beamfind doesn't switch these outputs:** the 1 kHz test signal, Auxiliary Out on the back, which can pulse, and a USB generator module if one is plugged in.

## A first look

1. Put a probe from CH1 on the scope's own test signal. Set the ratio on the probe, and tell Claude which it is.
2. Ask for `scope_status()` and `scope_screenshot()`, and compare the two.
3. Ask for this, with your probe's ratio:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": 0, "coupling": "dc"}},
       timebase={"seconds_per_div": 0.0005, "record_length": 100000},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       run=true)
   ```

4. Then `scope_capture()`. Claude can now measure the signal in the saved points.

## Settings

- **`probe_ratio` first, or in the same call.** A new ratio also moves the scale. The result lists everything else that changed.
- **`record_length` is the most that a recording may have.** At a short time per division it has fewer points.
- **`holdoff_s` is only set for an edge trigger.** Name the trigger's source in the same call, which selects it.
- **XY, roll, zoom, history, sequence and average** are set at the panel. With XY, zoom, history, sequence or average on, Beamfind doesn't read the points, and says which one is on.
- **A channel can be in amps, or inverted,** if somebody set that at the panel. The results give the unit beside each number.

## If it stops answering

Beamfind never clears this scope's connection. After a lost answer the next call opens a new one. If it still doesn't answer, unplug its USB cable and plug it in again. If that doesn't help, switch it off and on.

**Don't ask it about decoders by hand:** one owner's scope went silent after such a question, until it was switched off and on. Beamfind never sends them.

## Not supported

- **Other Siglent scopes.** The 2000X Plus and HD have a generator, an output that Beamfind wouldn't switch off. The 1000X HD's inputs can be 50 Ω, which this driver doesn't know. Older ones speak another language.
- **Its network port,** digital lines, math, the scope's own measurements, decoders, saved setups, and any trigger but edge in `scope_configure`.
