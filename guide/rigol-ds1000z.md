# Using a Rigol DS1054Z, DS1202Z-E or another DS1000Z

This page is for the DS1054Z and DS1104Z, the DS1074Z Plus and DS1104Z Plus, the DS1202Z-E and DS1102Z-E, and the DS1074Z-S Plus and DS1104Z-S Plus, which have [a generator of their own](#the-s-models-own-generator). They connect over the USB port on their back or [their own network port](#usb-or-network). Claude finds one on USB with `bench_scan` and [adds it with you](bench-file.md).

**We haven't tested this on a real scope yet.** Beamfind's commands come from Rigol's *MSO1000Z/DS1000Z Programming Guide* (PGA19110-1110, May 2019, "PG" below) and, for the two with an E, from the *DS1000Z-E Programming Guide* (PGA27101-1110, April 2020), and we've tried them only on a simulated one. We still have some questions, above all how the scope shows that a recording is new. <!-- untested: ds1000z-new-recording --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-ds1000z.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, record length, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | Takes one new recording, or with `record="on_screen"` saves what's on the screen now. Either way it's the points of the screen, 1,200 for each channel. Then `capture_window` and `capture_info` read them |
| `scope_arm`, `scope_fetch` | For an event that Claude causes, such as a supply's turn-on: arm the scope, cause the event, fetch the recording |

**It can't read the scope's whole memory yet,** only what the screen shows. <!-- untested: ds1000z-screen-only -->

## Is a recording really new?

**The scope has nothing that would tell, so Beamfind makes its best guess.** It has the scope take one recording by force, reads it, has the scope wait for its trigger, and reads the screen again. Noise makes two real recordings differ. So if the points are different, it calls the recording new. If they aren't, it says that it can't tell, and gives you the points all the same.

| What happens | What you get |
|---|---|
| Somebody presses **RUN/STOP** at the scope during the recording | A mix of new and older points, **called new.** Every result says that this can happen |
| The scope triggers very early, before the part ahead of the trigger is full | The first points can be older ones, **and it's called new.** Whether these scopes do that, we don't know <!-- untested: ds1000z-new-recording --> |
| A clean signal that repeats exactly, or a flat line without noise | "Can't tell", though it's new |
| Somebody presses **RUN/STOP** while the scope still waits | Probably the points of the forced recording, with "can't tell". We don't know whether the scope keeps those <!-- untested: ds1000z-new-recording --> |
| Somebody turns a knob meanwhile | "Can't tell", and which setting changed |
| Somebody presses **FORCE** | Called "trigger or Force key": the scope doesn't say which |

- **So leave the panel alone** while Beamfind records.
- **A recording takes about 4 seconds at least.** The scope has to stay stopped for 2 seconds before Beamfind believes it, and the forced one comes first. <!-- untested: ds1000z-waits --> A slow one takes up to four times its length. Above 30 seconds Beamfind refuses it.
- **What was on the screen before is gone,** since the forced recording replaces it. To keep it, read it first with `record="on_screen"`.
- **Nothing triggered?** After `timeout_s` (10 s) Beamfind says so and stops the scope. With `if_no_trigger="force"` it triggers the scope itself. After an arm the scope goes on waiting instead, until somebody changes a setting, takes another recording or stops it. An arm holds for as long as you like, but only for the session that made it, and until the scope reconnects.
- **Afterwards the scope is stopped, in its single mode.** To let it go on, ask Claude to run it with a trigger mode, such as auto.

## Read this first

- **How old the points on the screen are isn't known,** nor what triggered them, if you read them with `record="on_screen"`. Every result says so.
- **If somebody stops the scope while it's recording,** the screen can show an older recording behind the new points.
- **Compare the first numbers with the scope's screen,** its scales and the probe's ratio above all.
- **Trigger Out on the back can pulse** if somebody left a pass/fail test running at the panel (PG p. 2-114). Beamfind doesn't switch it.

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

- **Scales go in steps of 1, 2 and 5,** times the probe's ratio, unless somebody switched the fine scale on at the panel. `accepted` shows what the scope took.
- **`probe_ratio` first, or in the same call.** A new ratio also moves the scale, the offset and the trigger's level. The result lists everything else that changed.
- **A channel can be in amps or watts, or inverted,** if somebody set that at the panel. The results give the unit beside each number.
- **`offset` moves the trace up** if it's positive.
- **A long record needs fewer channels.** One channel has up to 24 million points, two half of each length, and more a quarter (PG p. 2-5). A DS1202Z-E or DS1102Z-E has two channels. A stopped scope may take a new length only as it starts. <!-- untested: ds1000z-stopped-length -->
- **A DS1202Z-E's or DS1102Z-E's external trigger input is chosen at the panel.** `scope_status` then says `external`, without a level.
- **On these two, settings that the scope refused show only in what it reads back.** Beamfind never asks them for their list of errors, since an owner's gave no answer to that. <!-- untested: ds1000z-e-errors -->
- **XY, roll and the zoom are set at the panel.** With XY or the zoom on, the screen's points have no times, so Beamfind doesn't read them.
- **Average can't be set,** since the scope doesn't say how many acquisitions are done. If it's on, Beamfind takes no new recording, since that could be a mix of two. <!-- untested: ds1000z-average --> It still reads what's on the screen, and the result says that it's an average.

## USB or network

**Over USB Beamfind reads these scopes 48 bytes at a time.** Owners found that they send smaller USB packets than the standard asks for, and Linux then loses the rest of a longer answer. <!-- untested: ds1000z-usb-reads --> So a picture takes longer than on other scopes. Other programs on the lab machine may ask for more: don't use them on this scope at the same time.

**If answers over USB come cut off, or not at all, take the network port.** It should work too, and nobody has tried it with Beamfind. <!-- untested: ds1000z-network --> Give Claude the IPv4 address from the scope's network settings. [More](bench-file.md#an-instrument-on-its-own-network-port).

**Unplug the USB cable first, and leave it out.** With it plugged in, an owner's scope didn't answer on its network port. <!-- untested: ds1000z-network -->

## The S models' own generator

A DS1074Z-S Plus or DS1104Z-S Plus has a generator with two outputs, up to ±2.5 V each (PG p. 2-140). Beamfind calls them `GEN1` and `GEN2`, reads whether they're on, and switches them off. <!-- untested: ds1000z-generator --> **Claude can't turn it on or set it,** and no tool here does. You do that at the scope.

| Tool | What it does |
|---|---|
| `scope_status` | Says under `outputs` whether each output is on, off or unknown |
| `scope_gen_output_off` | Switches it off and reads it again, without asking. So does `bench_safe` |

- **A turn-off doesn't wait for the scope.** If the scope records or waits for a trigger, that call ends with "a turn-off was waiting". Only one answer that's already under way is waited for: up to 5 seconds for points and 10 for a picture, if it never comes. <!-- untested: ds1000z-answers-in-time -->
- **After a lost answer Beamfind takes the outputs as unknown.** It then refuses every call but a turn-off until they read off. Ask for `scope_gen_output_off`, then go on. If you had the generator on, switch it on again at the scope.
- **Nobody has tried the turn-off on a real scope,** nor whether the scope takes one while it waits for its trigger. So look at the scope too. **To stop it by hand, switch both outputs off at the scope.** If unsure, use its power switch.

An S model has a driver of its own, `rigol_ds1000z_s`. Setup picks it by itself. In all else it works like the others.

## If it stops answering

Beamfind never clears this scope's connection, except as a turn-off's last resort on an S model. After a lost answer the next call opens a new one. **If the scope waits for a trigger or its screen was cleared, it may have nothing to send:** let it trigger, then ask again. <!-- untested: ds1000z-no-answer --> If it still doesn't answer, unplug its cable and plug it in again. If that doesn't help, switch it off and on. On the network port, look first that no USB cable is plugged in.

## Not supported

- **Turning on or setting the generator of an S model,** and the MSO1000Z, whose digital channels this driver doesn't know.
- **Math,** digital lines, the scope's own measurements, saved setups, and any trigger but edge in `scope_configure`.
