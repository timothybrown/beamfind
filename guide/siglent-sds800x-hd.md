# Using a Siglent SDS800X HD, SDS1000X HD, SDS2000X HD or SDS2000X Plus

This page is for these scopes, over their network port or the USB port on their back:

| Series | Models | Firmware, at least (PG p. 24) |
|---|---|---|
| SDS800X HD | SDS802X HD, 804X, 812X, 814X, 822X and 824X HD | 1.1.3.1 |
| SDS1000X HD | SDS1072X HD, 1074X, 1102X, 1104X, 1202X and 1204X HD | 1.1.0.2 |
| SDS2000X HD | SDS2104X HD, 2204X and 2354X HD | 1.2.0.2 |
| SDS2000X Plus | SDS2102X Plus, 2104X, 2204X, 2354X and 2504X Plus | 1.3.5R3 |

Older firmware speaks another language, so Beamfind refuses it and says so. Siglent has newer firmware on its website.

**We haven't tested this on a real scope yet.** Beamfind's commands come from Siglent's *SDS Series Programming Guide* (EN11H, "PG" below), and some of how it reads the answers from what owners have found, mostly on an SDS800X HD. We've tried them only on a simulated scope. We still have some questions, above all whether a recording that Beamfind calls new always is, and whether its volts are right at each setting. <!-- untested: sds800-new-recording --> <!-- untested: sds800-volts --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-sds800xhd.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## Connect it

**By USB,** plug it in, and Claude finds it with `bench_scan` and [adds it with you](bench-file.md). **We don't know the USB IDs of the SDS1000X HD and SDS2000X HD.** If the scan doesn't know yours, use the network port, and please send us the scan's `support_request`. <!-- untested: sds-usb-ids -->

**By its network port,** give the scope a fixed address and tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest. **Anybody on that network can operate the scope too.** Nobody has tried Beamfind over this port yet. <!-- untested: sds-network -->

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, record length, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | Takes one new recording, or with `record="on_screen"` saves the one that the scope holds. Either way it's the scope's own samples, 12 bits each, or 8 or 10 on a 2000X Plus. Then `capture_window` and `capture_info` read them |
| `scope_arm`, `scope_fetch` | For an event that Claude causes, such as a supply's turn-on: arm the scope, cause the event, fetch the recording |

**It reads 1,250,000 points at most, of all channels together.** A longer one is refused before any of it is read. For a new recording, the scope says how long it is only once it has taken one. So what was on the screen is gone then, and the scope is stopped, in its single mode. Ask for a shorter `record_length`, or name fewer channels. The scope has 10,000, 100,000, 1,000,000 and more. **A 2000X has twice as many of each with one channel on:** 20,000, 200,000, 2,000,000. **Start with a short one:** nobody has told us yet how fast these scopes send their points. <!-- untested: sds800-most-points --> A million of them are 6 MB, since a new recording takes three reads. Beamfind gives each read a minute.

## Is a recording really new?

**Beamfind makes its best guess, as on the [Rigol DS1000Z](rigol-ds1000z.md#is-a-recording-really-new):** it forces one recording, has the scope wait for its trigger, and compares the two. <!-- untested: sds800-new-recording --> What was on the screen before is gone then. The table there holds here too, with one difference: after **Run/Stop** while the scope waits, it may hold nothing at all. Beamfind then says that there's no recording.

**Leave the panel alone while Beamfind records.** Some of these scopes may lock their panel while their points are read. Beamfind unlocks it afterwards, and says so if it can't. <!-- untested: sds800-panel-lock -->

## 50 Ω inputs

**The SDS1000X HD, 2000X HD and 2000X Plus have them,** and `scope_status` shows each channel's `impedance`. **At 50 Ω an input takes 5 V rms and no more,** and on a 2000X Plus never more than ±10 V (data sheets, p. 9, and p. 10 for the Plus). More can destroy it.

**Claude can switch 50 Ω on without an approval prompt,** since only the scope's own input is at risk. It has to give the highest voltage that your source can put there as `max_v`, DC plus AC peak, and Beamfind refuses more than 5 V: `{"channels": {"CH1": {"impedance": "50ohm", "max_v": 2}}}`. The largest scale is 1 V a division then. If the scope lowers yours, `also_changed` says so.

## The 2000X's own generator

**Beamfind doesn't switch it off, and neither does `bench_safe`.** An SDS2000X HD or Plus can have a generator, on the WaveGen connector on its back, with up to ±3 V. Whether it's on, Beamfind can't see. `bench_safe` names it under `cannot_switch`, and `scope_status` under `outputs`. **To stop it, open Wave Gen at the scope and switch its output off.** The key is lit while the output is on. <!-- untested: sds2000-wavegen -->

## 8 or 10 bits on a 2000X Plus

You choose that at the scope, and Beamfind reads what it's set to. It never changes it, since 10 bits cut the bandwidth to about 100 MHz (data sheet EN01D). **After a change, take a new recording** before you read one: we don't know what an older one gives then. Compare the first volts with the screen in each. <!-- untested: sds2000-bits -->

## Two settings that Beamfind changes by itself

- **How many digits the scope answers with.** It's three by default (PG p. 41), too few to check a setting. Beamfind sets seven at the first call after it connects. It changes nothing that you see on the scope.
- **A faster way to read the points** (`:WAVeform:ACCelerate`). If it's on, the points may not be those of the latest recording (PG p. 1023). So Beamfind switches it off each time before it reads any, and leaves it off. The result doesn't say so. If you want it back, switch it on again: by Siglent's own notes it's in the SERVICE menu, as WAV ACC. Older firmware doesn't have it, and nobody has seen yet what such a scope does with the command. <!-- untested: sds800-cache-off -->

## Read this first

- **Change a setting, then take a new recording.** If you change the scale or the time and then read the old one with `record="on_screen"`, its volts and times can be wrong. Nothing in the scope's answers shows that. <!-- untested: sds800-old-settings -->
- **Compare the first numbers with the scope's screen,** its scales and the probe's ratio above all.
- **A signal that leaves the screen** counts as cut off, since we don't know how far beyond it the scope's points are right. <!-- untested: sds800-cut-off --> If `clipped` isn't 0, the highest and lowest volts, the mean and the rest leave those points out. Take a larger scale and record again.
- **Stop the scope before you read what's on its screen,** if you want to compare channels. While it runs, each channel can come from another moment, and the result says so. **Setting a trigger mode lets a stopped scope run again,** and the recording that it held is gone.
- **Beamfind doesn't switch these outputs:** the 1 kHz test signal, Auxiliary Out on the back, which can pulse, and a USB generator module if one is plugged in, or a 2000X's own generator.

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

   On a 2000X with one channel on, ask for a `record_length` of 200000.

4. Then `scope_capture()`. Claude can now measure the signal in the saved points.

## Settings

- **`probe_ratio` first, or in the same call.** A new ratio also moves the scale. The result lists everything else that changed.
- **`record_length` is the most that a recording may have.** At a short time per division it has fewer points.
- **`holdoff_s` is only set for an edge trigger.** Name the trigger's source in the same call, which selects it.
- **XY, roll, zoom, history, sequence and average** are set at the panel. With XY, zoom, history, sequence or average on, Beamfind doesn't read the points, and says which one is on.
- **A channel can be in amps, or inverted,** if somebody set that at the panel. The results give the unit beside each number.

## If it stops answering

Beamfind never clears this scope's connection. After a lost answer the next call opens a new one. If it still doesn't answer, unplug its cable and plug it in again. If that doesn't help, switch it off and on.

**Don't ask it about decoders by hand:** one owner's scope went silent after such a question, until it was switched off and on. Beamfind never sends them.

## Not supported

- **Older Siglent scopes.** They speak another language. The SDS1000X-E has [a page of its own](siglent-sds1000x-e.md).
- **Digital lines,** the generator, math, the scope's own measurements, decoders, saved setups, and any trigger but edge in `scope_configure`.
