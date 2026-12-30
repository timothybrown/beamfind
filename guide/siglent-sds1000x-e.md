# Using a Siglent SDS1104X-E, SDS1204X-E, SDS1202X-E or SDS1104X-U

This page is for these four scopes. Siglent's [newer ones](siglent-sds800x-hd.md) speak another language and have a page of their own.

**We haven't tested this on a real scope yet.** Beamfind's commands come from Siglent's *Digital Oscilloscopes Programming Guide* (EN02E, "PG" below), and some of how it reads the answers from what owners have found. We've tried them only on a simulated scope. We still have some questions, above all whether a recording that Beamfind calls new always is, and which way the scope counts its delay. <!-- untested: sds1000xe-new-recording --> <!-- untested: sds1000xe-delay-sign --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-sds1000xe.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## Connect it

**By its network port,** give the scope a fixed address and tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest. **Anybody on that network can operate the scope too.** Close other programs that use it first, since by owners' reports it can stop answering if two do. Nobody has tried Beamfind over this port yet. <!-- untested: sds1000xe-network -->

**By USB,** all but the SDS1202X-E: plug it in, and Claude finds it with `bench_scan` and [adds it with you](bench-file.md). Beamfind reads it in small pieces, because owners' scopes lost the link at larger ones. <!-- untested: sds1000xe-usb-reads --> So the network port may be faster: over USB a picture may take 40 seconds or more, and a long recording a few minutes.

**The SDS1202X-E works by its network port only.** Over USB it shows another vendor's number than the others, which Beamfind can't look for yet in one driver. <!-- untested: sds1000xe-usb-ids -->

**If `bench_scan` doesn't find an SDS1104X-U,** it may have another USB ID than ours, which is from one owner's program. Use its network port then, and please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose) the ID that `lsusb` shows for it. <!-- untested: sds1000xe-usb-ids -->

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, record length, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | Takes one new recording, or with `record="on_screen"` saves the one that the scope holds. Either way it's the scope's own samples, 8 bits each. Then `capture_window` and `capture_info` read them |
| `scope_arm`, `scope_fetch` | For an event that Claude causes, such as a supply's turn-on: arm the scope, cause the event, fetch the recording |

## The first recording: set a shorter length

**The scope starts with up to 14 million points, and Beamfind reads 1,250,000 at most, of all channels together.** <!-- untested: sds1000xe-most-points --> So a first recording at 1 ms a division is refused. The refusal has the call that helps, such as `scope_configure` with `{"timebase": {"record_length": 140000}}`. While the scope runs, that's all, and nothing on its screen is lost.

**A stopped scope ignores a new length** (by owners' reports). It has to run first, with `{"run": true, "trigger": {"mode": "auto"}}`, and the refusal says so. <!-- untested: sds1000xe-stopped -->

**The lengths go by the channels that are on** (PG p. 33). CH1 and CH2 are a pair, and so are CH3 and CH4. With one channel of each pair on, it's 14,000, 140,000, 1,400,000 or 14,000,000. With both of any pair on, it's 7,000, 70,000, 700,000 or 7,000,000. **An SDS1104X-U has one memory for all channels:** with one channel on it's the first four, with any two the second four, and with three or four it's 3,500, 35,000, 350,000 or 3,500,000. <!-- untested: sds1000xe-x-u --> A recording can be longer than its length, by a quarter in an owner's list, and shorter at a short time per division.

## Which way does the delay count?

**Put the trigger in the middle of the screen if you can, with `offset_s` 0. Then this doesn't matter.** By Siglent's guide a delay above 0 shows what comes after the trigger (PG p. 174), and by owners' measurements what comes before it. Beamfind goes by the owners. **If the guide is right, all times of such a recording are off by twice the delay,** and each result says by how much. To check yours, move a known edge to the side and look where the recording has it: the edge has to be at 0 s. <!-- untested: sds1000xe-delay-sign -->

## Is a recording really new?

**Beamfind makes its best guess, as on the [Rigol DS1000Z](rigol-ds1000z.md#is-a-recording-really-new):** it forces one recording, has the scope wait for its trigger, and compares the two. <!-- untested: sds1000xe-new-recording --> What was on the screen before is gone then. **The scope is stopped afterwards.** It can't say which trigger mode it had, so the result does, and you or Claude can set it again with `run` true.

**To force one, Beamfind sets the trigger mode to auto for a moment,** since the scope has no command for it. A recording that was forced can be parts of two, with a false step between them, or that of a trigger that came just then. Its result says so. <!-- untested: sds1000xe-force -->

## Read this first

- **Change a setting, then take a new recording.** If you change the scale or the time and then read the old one with `record="on_screen"`, its volts and times can be wrong. <!-- untested: sds1000xe-old-settings -->
- **Compare the first numbers with the scope's screen,** its scales and the probe's ratio above all. <!-- untested: sds1000xe-volts -->
- **The scope gives its settings with three digits.** With a large offset at a small scale, that hides more than the screen shows. The result then says by how much the values can be off.
- **A signal that leaves the screen** counts as cut off, since we don't know how far beyond it the scope's points are right. <!-- untested: sds1000xe-cut-off --> Take a larger scale and record again.
- **Switch the sequence mode off at the scope.** It splits the memory, and the scope can't tell Beamfind that it's on.
- **Stop the scope before you read what's on its screen,** if you want to compare channels. While it runs, each channel can come from another moment, and the result says so.
- **Beamfind doesn't switch these outputs:** the 1 kHz test signal, the Pass/Fail and Trigger Out connector on the back, which can pulse, and Siglent's USB generator module, if one is plugged into an SDS1104X-E or SDS1204X-E.

## A first look

1. Put a probe from CH1 on the scope's own test signal. Set the ratio on the probe, and tell Claude which it is.
2. Ask for `scope_status()` and `scope_screenshot()`, and compare the two.
3. Ask for this, with your probe's ratio and only CH1 on:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": 0, "coupling": "dc"}},
       timebase={"seconds_per_div": 0.0005, "record_length": 14000, "offset_s": 0},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       run=true)
   ```

4. Then `scope_capture()`. Claude can now measure the signal in the saved points.

## Settings

- **`probe_ratio` first, or in the same call.** A new ratio also moves the scale, and a new scale the offset. The result lists everything else that changed.
- **The probe's ratios** go from 0.1 to 10,000 in steps of 1, 2 and 5 (PG p. 42).
- **A new record length and acquisition mode need a running scope.** To stop it, use a call of its own afterwards.
- **`holdoff_s` is only set for an edge trigger.** Name the trigger's source in the same call, which selects it.
- **XY, roll, zoom, history, sequence and average** are set at the panel. With XY or history on, Beamfind doesn't read the points, and with average or roll it takes no new recording. The zoom doesn't matter: Beamfind always reads the whole recording.
- **A channel can be in amps, or inverted,** if somebody set that at the panel. The results give the unit beside each number.

## If it stops answering

Beamfind never clears this scope's connection. After a lost answer the next call opens a new one. If it still doesn't answer, close other programs that use it, then unplug its cable and plug it in again. If that doesn't help, switch it off and on.

**If another program then gets shortened recordings,** switch the scope off and on, too. After a lost answer the scope may still have the limit that Beamfind set for one read, and a power-on resets it (PG p. 255).

## Not supported

- **Digital lines,** on the four-channel scopes with that option.
- **Other older Siglent scopes,** such as the SDS2000X-E. And scopes like these that another maker sells under its own name.
- **The generator module,** math, the scope's own measurements, decoders, saved setups, and any trigger but edge in `scope_configure`.
