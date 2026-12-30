# Using a Rigol DHO800 or DHO900

This page is for the DHO802, DHO804, DHO812, DHO814 and DHO824, and the DHO914, DHO924, DHO914S and DHO924S with their analog channels. The last two have [a generator of their own](#the-s-models-own-generator). They connect over the USB DEVICE port on their back or their own network port. Claude finds one on USB with `bench_scan` and [adds it with you](bench-file.md).

**We haven't tested this on a real scope yet.** Beamfind's commands come from Rigol's *DHO800/DHO900 Programming Guide* (PGA39106-1110, "PG" below; only its Chinese edition has the DHO824), and some of how it reads the answers from what owners have found. We've tried them only on a simulated scope. We still have some questions, above all whether a recording that Beamfind calls new always is, and how well the scope holds up over USB. <!-- untested: dho800-new-recording --> <!-- untested: dho800-usb-reads --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-dho800.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, record length, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | Takes one new recording, or with `record="on_screen"` saves what's on the screen now. Either way it's the points of the screen, 1,000 for each channel. Then `capture_window` and `capture_info` read them |
| `scope_arm`, `scope_fetch` | For an event that Claude causes, such as a supply's turn-on: arm the scope, cause the event, fetch the recording |

**It can't read the scope's whole memory yet,** only what the screen shows. An owner found that the memory can come under the wrong channel's name. <!-- untested: dho800-screen-only -->

## Is a recording really new?

**Beamfind makes its best guess, as on the [Rigol DS1000Z](rigol-ds1000z.md#is-a-recording-really-new):** it forces one recording, has the scope wait for its trigger, and compares the two. <!-- untested: dho800-new-recording --> What was on the screen before is gone then. The table there holds here too. **So leave the panel alone while Beamfind records.**

**Two things are different here:**
- **A new recording leaves the trigger mode changed.** If it was auto, Beamfind sets it to normal, since owners saw a single recording in auto end without a trigger. The result says so. To let the scope run as before, ask Claude to run it with trigger mode auto. <!-- untested: dho800-normal-mode -->
- **It takes about 7 seconds at least,** 3 more than on the DS1000Z: the scope needs a moment after each setting. <!-- untested: dho800-waits -->

## Slow signals: roll

**From 50 ms a division on, the scope rolls by itself** if its panel allows that (PG p. 297), and then it doesn't wait for a trigger. Beamfind refuses a new recording there. <!-- untested: dho800-roll --> Switch roll off at the scope's panel, or take a shorter `seconds_per_div`. To read what's on the screen, stop the scope first. Its time 0 isn't a trigger then.

## Read this first

- **How old the points on the screen are isn't known,** nor what triggered them, if you read them with `record="on_screen"`. Every result says so.
- **Compare the first numbers with the scope's screen,** its scales and the probe's ratio above all.
- **A second vertical shift.** The panel can move a channel's trace apart from its offset (PG p. 79). If the numbers then don't fit, Beamfind leaves the channel out.
- **Stop the scope before you read what's on its screen,** if you want to compare channels. While it runs, each channel can come from another moment, and the result says so. **Setting a trigger mode lets a stopped scope run again,** and the recording that it held is gone.
- **If `clipped` isn't 0,** the highest and lowest volts, the mean and the rest leave those points out. Take a larger scale and record again.
- **AUX OUT on the back can pulse** at each trigger, or if somebody left a pass/fail test running at the panel (PG p. 267). Beamfind doesn't switch it, nor the test signal at the front.

## A first look

1. Put a probe from CH1 on the scope's own test signal. Set the ratio on the probe, and tell Claude which it is.
2. Ask for `scope_status()` and `scope_screenshot()`, and compare the two.
3. Ask for this, with your probe's ratio:

   ```text
   scope_configure(
       channels={"CH1": {"enabled": true, "probe_ratio": 10, "scale_per_div": 1, "offset": 0, "coupling": "dc"}},
       timebase={"seconds_per_div": 0.0005},
       trigger={"source": "CH1", "slope": "rising", "level": 1, "mode": "auto"},
       run=true)
   ```

4. Then `scope_capture()`. Claude can now measure the signal in the saved points.

## Settings

- **A much shorter time per division, after a recording:** a stopped scope may not take it, since it keeps to the recording that it holds. Ask Claude to let the scope run in the same call. That recording is gone then. <!-- untested: dho800-stopped-time -->
- **`probe_ratio` first, or in the same call.** A new ratio can move other settings. The result lists everything else that changed.
- **`record_length`** is 1,000, 10,000, 100,000, 1,000,000, 5,000,000, 10,000,000 or 25,000,000 points, on a DHO824 or DHO900 also 50,000,000, or `"auto"`. The longest need fewer channels on. If the scope takes a shorter one, that's an error that says which. It doesn't change how many points Beamfind reads.
- **The external trigger** of a two-channel model is set at the panel. Beamfind can set its level.
- **XY, zoom and UltraAcquire are set at the panel.** With one of them on, Beamfind doesn't read the points, and says which it is.
- **Average can't be set,** since the scope doesn't say how many acquisitions are done. If it's on, Beamfind takes no new recording, since that could be a mix of two. <!-- untested: dho800-average --> It still reads what's on the screen, and the result says that it's an average.

## USB or network

**Over USB Beamfind asks for 16,384 bytes at a time.** An owner's scope lost its USB link after a larger request, until it was plugged in again. <!-- untested: dho800-usb-reads --> Other programs on the lab machine may ask for more: don't use them on this scope at the same time.

**Its network port** should work too, and nobody has tried it with Beamfind. <!-- untested: dho800-network --> Tell Claude the IPv4 address from the scope's network settings. [More](bench-file.md#an-instrument-on-its-own-network-port).

**A DHO824 or DHO900 that `bench_scan` doesn't find over USB** may have another USB ID than the DHO800. Use its network port then, and please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose) the ID that `lsusb` shows for it. <!-- untested: dho800-dho900-usb-id --> <!-- untested: dho824 -->

## The S models' own generator

A DHO914S or DHO924S has a generator, on the AFG OUT connector on its back. Beamfind calls it `GEN1`, reads whether it's on, and switches it off. <!-- untested: dho800-generator --> It goes up to ±5 V as the scope shows it (PG p. 280). Rigol doesn't say whether that's for an open output or for 50 Ω, so an open one may have twice that. <!-- untested: dho800-generator-volts --> **Claude can't turn it on or set it,** and no tool here does. You do that at the scope.

| Tool | What it does |
|---|---|
| `scope_status` | Says under `outputs` whether each output is on, off or unknown |
| `scope_gen_output_off` | Switches it off and reads it again, without asking. So does `bench_safe` |

- **A turn-off doesn't wait for the scope.** If the scope records or waits for a trigger, that call ends with "a turn-off was waiting". Only one answer that's already under way is waited for: up to 5 seconds for points and 10 for a picture, if it never comes. <!-- untested: dho800-answers-in-time -->
- **After a lost answer Beamfind takes the outputs as unknown.** It then refuses every call but a turn-off until they read off. Ask for `scope_gen_output_off`, then go on. If you had the generator on, switch it on again at the scope.
- **Nobody has tried the turn-off on a real scope,** nor whether the scope takes one while it waits for its trigger. So look at the scope too. **To stop it by hand, end a Bode plot and switch the generator's output off at the scope.** If unsure, use its power switch.
- **A Bode plot uses the generator too,** with a switch of its own (PG pp. 64 and 65). So a turn-off ends a Bode plot as well, and `GEN1` counts as off only if both read off. While one runs, it counts as on.
- **If the scope doesn't answer the question about its Bode plot, Beamfind can't use it.** Rigol's guide has that question for these two models, and nobody has tried it. If every call is refused after you add the scope, and `scope_gen_output_off` says unknown each time, please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose).

An S model has a driver of its own, `rigol_dho800_s`. Setup picks it by itself. In all else it works like the others.

## If it stops answering

Beamfind never clears this scope's connection. After a lost answer the next call opens a new one. **If the scope waits for a trigger or its screen was cleared, it may have nothing to send:** let it trigger, then ask again. If it still doesn't answer, unplug its cable and plug it in again. If that doesn't help, switch it off and on.

**Beamfind never uses the scope's own measurements.** One question about them froze an owner's scope until it was switched off, and each one adds itself to your screen.

## Not supported

- **Turning on or setting the generator of an S model,** and its Bode plot.
- **Digital lines,** math, decoders, saved setups, recording and playback, and any trigger but edge in `scope_configure`.
