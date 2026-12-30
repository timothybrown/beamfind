# Using a Rigol MHO900 or MHO98

This page is for the MHO934, MHO954, MHO984 and MHO98, with their analog channels. They connect over the USB DEVICE port on their back or their own network port. Claude finds one on USB with `bench_scan` and [adds it with you](bench-file.md).

**We haven't tested this on a real scope yet.** Beamfind's commands come from Rigol's *MHO900 Programming Guide* (PGA461012-1110, "PG" below), which has the same ones as the MHO98's, and some of how it reads the answers from what owners have found. We've tried them only on a simulated scope. **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-mho900.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

**It works like a [Rigol DHO800](rigol-dho800.md), so read that page too:** the tools, whether a recording is really new, roll mode, and what to do if the scope stops answering. This page has what's different.

## First: does it have a generator?

**An MHO98 always has one,** and its driver is `rigol_mho900_s`. **On an MHO934, MHO954 or MHO984 it's an option,** and Claude asks you about it before it adds the scope. Look at the scope: **Utility**, **Options**. It's `AFG50` or `AFG100`, or `BND`, which has it too. A trial counts as long as it runs. Don't switch GI or GII on to find out.

- **With it,** the driver is `rigol_mho900_s`. It reads whether GI and GII are on, and switches them off. [More](#its-own-generator)
- **Without it,** it's `rigol_mho900`. Beamfind then neither reads nor switches GI, GII or a Bode plot, and `bench_safe` says so.

**Beamfind doesn't ask the scope,** since an owner's hung at that question. <!-- untested: mho900-no-generator-option --> If you add the option later, ask Claude to remove the scope and add it again.

**If the trial ends, or you added it with the wrong driver, every call may be refused,** and then Beamfind can't change its entry either. Switch GI and GII off at the scope, finish what else runs on the bench, and check that every other output is off. Then change `driver` to `"rigol_mho900"` yourself, as in [Editing the file by hand](bench-file.md#editing-the-file-by-hand), and run `beamfind restart --force`. [What that skips](install.md#forcing-a-restart)

## Read this first

- **Trigger on a channel that's on.** With the trigger on one that's off, an owner's MHO98 gave the channels above it the wrong samples: CH2 came with CH1's. That was the scope's memory, which Beamfind doesn't read. We don't know whether the screen's points have that too, so the result begins with a warning. <!-- untested: mho900-mixed-channels -->
- **An input at 50 Ω takes 5 V rms at most.** `scope_status` shows which inputs are at 50 Ω. Beamfind never switches that: do it at the scope. At 50 Ω the largest scale is 1 V a division at 1X.
- **A note that a channel may be cut off** means that its points come close to the ends of their range. Take a larger scale and record again. <!-- untested: mho900-clipped -->
- **AUX OUT on the back can pulse** at each trigger, or if somebody left a pass/fail test running at the panel (PG p. 283). Beamfind doesn't switch it, nor the test signal at the front.

## Settings

- **`record_length`** is 1,000, 10,000, 100,000, 1,000,000, 10,000,000, 25,000,000, 50,000,000 or 100,000,000 points, on an MHO98 or with the memory option also 125,000,000, 200,000,000, 250,000,000 and 500,000,000, or `"auto"`. The longest need fewer channels on. It doesn't change how many points Beamfind reads.
- **`probe_ratio`** can be any from 0.001 to 50,000.
- **`bandwidth_limit`** is `"20mhz"`, `"250mhz"` or `"full"`.
- **The acquisition mode** can be `"high_resolution"` too.

## Its own generator

With `rigol_mho900_s`, Beamfind calls GI `GEN1` and GII `GEN2`. Both are on the back. **Claude can't turn them on or set them,** and no tool here does. You do that at the scope.

| Tool | What it does |
|---|---|
| `scope_status` | Says under `outputs` whether each output is on, off or unknown |
| `scope_gen_output_off` | Switches one or both off and reads them again, without asking. So does `bench_safe` |

- **A Bode plot uses the generator too.** While one runs, both outputs count as on, and each turn-off ends it. <!-- untested: mho900-two-outputs -->
- **To stop it by hand,** end a Bode plot and switch GI and GII off. Their labels at the bottom of the screen are gray then. If unsure, use the scope's power switch.
- **A turn-off waits for one answer at most,** and after a lost answer Beamfind refuses every call but a turn-off until both read off, as on a [DHO914S](rigol-dho800.md#the-s-models-own-generator). <!-- untested: mho900-answers-in-time -->
- **If every call is refused and no turn-off reads off,** the scope may lack the option, or its trial is over. [The way out](#first-does-it-have-a-generator)

## USB or network

**USB is the better guess.** One owner's MHO98 dropped off USB once after a picture, until it was plugged in again. Over the network an owner's program hung with the protocol that Beamfind uses. <!-- untested: mho900-network --> For the network, tell Claude the IPv4 address from the scope's settings. [More](bench-file.md#an-instrument-on-its-own-network-port).

**If `bench_scan` doesn't find it over USB,** use its network port, and please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose) the ID that `lsusb` shows for it. We have one from a single owner. <!-- untested: mho900-usb-id -->

## Not supported

- **Turning on or setting the generator,** its Bode plot, and switching an input to 50 Ω.
- **Digital lines, the scope's memory,** math, decoders, its own measurements, saved setups, recording and playback, and any trigger but edge in `scope_configure`.
