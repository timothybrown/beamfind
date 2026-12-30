# Using a Rigol MSO5000

This page is for the MSO5072, MSO5074, MSO5102, MSO5104, MSO5204 and MSO5354, with their analog channels. They connect over the USB DEVICE port on their back or their own network port. Claude finds one on USB with `bench_scan` and [adds it with you](bench-file.md).

**We haven't tested this on a real scope yet.** Beamfind's commands come from Rigol's *MSO5000 Programming Guide* (PGA25105-1110, "PG" below), and some of how it reads the answers from what owners have found. We've tried them only on a simulated scope. We're not sure yet whether a recording that Beamfind calls new always is. <!-- untested: mso5000-new-recording --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-mso5000.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## First: does it have a generator?

**The generator is an option, and Claude asks you about it before it adds the scope.** Look at the scope: **Utility**, **System**, **Help**, **Option list**. It's `AWG`, or `BND`, which has it too. A new scope comes with a trial of about 36 hours, and that counts as long as it runs.

**Don't press GI or GII to find out.** On this scope each of these keys switches an output on or off (user guide p. 17-2).

- **With it,** the driver is `rigol_mso5000_s`. It reads whether GI and GII are on, and switches them off. [More](#its-own-generator)
- **Without it,** it's `rigol_mso5000`. Beamfind then neither reads nor switches GI, GII or a Bode plot, and `bench_safe` says so.

**Beamfind doesn't ask the scope,** since a question that it can't answer may cost the connection. <!-- untested: mso5000-no-generator-option --> If you add the option later, ask Claude to remove the scope and add it again.

**If the trial ends, or you added it with the wrong driver, every call may be refused,** and then Beamfind can't change its entry either. Switch GI and GII off at the scope, finish what else runs on the bench, and check that every other output is off. Then change `driver` to `"rigol_mso5000"` yourself, as in [Editing the file by hand](bench-file.md#editing-the-file-by-hand), and run `beamfind restart --force`. [What that skips](install.md#forcing-a-restart)

## What it does

The tools are the same as for a [Rigol DHO800](rigol-dho800.md#what-it-does-and-what-it-doesnt-yet): `scope_status`, `scope_configure`, `scope_screenshot`, `scope_capture`, `scope_arm` and `scope_fetch`. It reads the 1,000 points of the screen for each channel, and not the scope's memory.

**[Is a recording really new?](rigol-dho800.md#is-a-recording-really-new)** What that page says holds here too: Beamfind makes its best guess, sets the trigger mode to normal first, and takes about 7 seconds at least.

## Read this first

- **Compare the first volts with the scope's screen.** The scope works with the scale that it really has, which can differ a little from the one it shows (PG p. 2-248). Beamfind goes by the scope's own numbers, and says so if they're far apart. <!-- untested: mso5000-step -->
- **A stopped scope ignores a new `record_length` and acquisition mode,** as an owner found. Ask Claude to let it run in the same call. The recording that it held is gone then. <!-- untested: mso5000-stopped-settings -->
- **A channel that's off ignores a new scale and offset.** Switch it on in the same call. <!-- untested: mso5000-hidden-channel -->
- **From 200 ms a division on, the scope can go into roll mode by itself,** and then it doesn't wait for a trigger. Switch **Auto ROLL** off at the scope for a slow recording. <!-- untested: mso5000-roll -->
- **An MSO5072 or MSO5102 with the option for four channels** has CH3 and CH4 here too. <!-- untested: mso5000-four-channels --> If Claude says that it has only two, ask for `scope_status` first.
- **TRIG OUT on the back can pulse** at each trigger, or if somebody left a pass/fail test running at the panel (PG p. 2-163). Beamfind doesn't switch it, nor the test signal at the front.

## Settings

- **`record_length`** is 1,000, 10,000, 100,000, 1,000,000, 10,000,000, 25,000,000, 50,000,000, 100,000,000 or 200,000,000 points, or `"auto"`. The longest need fewer channels on, and the last an option. It doesn't change how many points Beamfind reads.
- **`bandwidth_limit`** is `"20mhz"` or `"full"`, on an MSO5204 also `"100mhz"`, and on an MSO5354 `"100mhz"` or `"200mhz"`.
- **The trigger's source** is a channel or `"line"`, the mains.
- **XY and zoom are set at the panel.** With one of them on, Beamfind doesn't read the points.
- **Average can't be set.** With it on, Beamfind takes no new recording. What's on the screen can still be read.

## Its own generator

With `rigol_mso5000_s`, Beamfind calls GI `GEN1` and GII `GEN2`. **Claude can't turn them on or set them,** and no tool here does. You do that at the scope. They go up to 5 V from peak to peak into an open circuit, and 2.5 V into 50 Ω.

| Tool | What it does |
|---|---|
| `scope_status` | Says under `outputs` whether each output is on, off or unknown |
| `scope_gen_output_off` | Switches one or both off and reads them again, without asking. So does `bench_safe` |

- **A Bode plot uses the generator too.** While one runs, both outputs count as on, and each turn-off ends it. <!-- untested: mso5000-bode -->
- **To stop it by hand,** end a Bode plot and switch GI and GII off. Each key turns its output on or off, so look at the labels at the bottom of the screen. If unsure, use the scope's power switch.
- **A turn-off waits for one answer at most,** and after a lost answer Beamfind refuses every call but a turn-off until both read off, as on a [DHO914S](rigol-dho800.md#the-s-models-own-generator). <!-- untested: mso5000-answers-in-time -->
- **If every call is refused and no turn-off reads off,** the scope may lack the option, or its trial is over. [The way out](#first-does-it-have-a-generator)

## USB or network

**Over USB Beamfind asks for 4,096 bytes at a time.** An owner's program does the same, and warns that the scope can crash at another size. <!-- untested: mso5000-usb-reads --> A picture has 1.8 MB, so it takes a moment. <!-- untested: mso5000-picture -->

**Its network port** should work too, and nobody has tried it with Beamfind. <!-- untested: mso5000-network --> Tell Claude the IPv4 address from the scope's network settings. [More](bench-file.md#an-instrument-on-its-own-network-port).

**If `bench_scan` doesn't find it over USB,** use its network port, and please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose) the ID that `lsusb` shows for it. <!-- untested: mso5000-usb-id -->

## If it stops answering

After a lost answer the next call opens a new connection. If the scope waits for a trigger, let it trigger, then ask again. If it still doesn't answer, unplug its cable and plug it in again. If that doesn't help, switch it off and on: owners' scopes needed that after a question that they couldn't answer.

## Not supported

- **Turning on or setting the generator,** and its Bode plot.
- **Digital lines.** Owners' scopes stopped answering when they were asked about them.
- **The scope's memory,** math, decoders, its own measurements, saved setups, recording and playback, and any trigger but edge in `scope_configure`.
