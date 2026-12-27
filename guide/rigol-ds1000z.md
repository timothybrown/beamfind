# Using a Rigol DS1054Z, or another DS1000Z

This page is for the DS1054Z and DS1104Z, and the DS1074Z Plus and DS1104Z Plus, over the USB port on their back. Claude finds one with `bench_scan` and [adds it with you](bench-file.md).

**We haven't tested this on a real scope yet.** Beamfind's commands come from Rigol's *MSO1000Z/DS1000Z Programming Guide* (PGA19110-1110, May 2019, "PG" below), and we've tried them only on a simulated one. We still have some questions, above all how the scope shows that a recording is new. **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/scope-ds1000z.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

## What it does, and what it doesn't yet

| Tool | What it does |
|---|---|
| `scope_status` | Reads the channels, the time, the trigger and what the scope is doing |
| `scope_configure` | Sets channels, time, record length, an edge trigger and the acquisition mode, and lets the scope run or stops it |
| `scope_screenshot` | Gives you a picture of the screen |
| `scope_capture` | With `record="on_screen"`, saves the points that are on the screen now, 1,200 for each channel. Then `capture_window` and `capture_info` read them |

**It can't take a new recording by itself yet,** or wait for an event that Claude causes. Let the scope run, or press **SINGLE** at the scope, and then have Claude read the screen. It can't read the scope's whole memory either, only what the screen shows.

## Read this first

- **How old the points on the screen are isn't known,** nor what triggered them. The scope has nothing that would tell. Every result says so.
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

4. Then `scope_configure(run=false)` and `scope_capture(record="on_screen")`. Claude can now measure the signal in the saved points.

## Settings

- **Scales go in steps of 1, 2 and 5,** times the probe's ratio, unless somebody switched the fine scale on at the panel. `accepted` shows what the scope took.
- **`probe_ratio` first, or in the same call.** A new ratio also moves the scale, the offset and the trigger's level. The result lists everything else that changed.
- **A channel can be in amps or watts, or inverted,** if somebody set that at the panel. The results give the unit beside each number.
- **`offset` moves the trace up** if it's positive.
- **A long record needs fewer channels.** One channel has up to 24 million points, two half of each length, and more a quarter (PG p. 2-5). A stopped scope may take a new length only as it starts.
- **XY, roll and the zoom are set at the panel.** With XY or the zoom on, the screen's points have no times, so Beamfind doesn't read them.
- **Average can't be set,** since the scope doesn't say how many acquisitions are done. If it's on, the result says so.

## If it stops answering

Beamfind never clears this scope's connection. After a lost answer the next call opens a new one. **If the scope waits for a trigger or its screen was cleared, it may have nothing to send:** let it trigger, then ask again. If it still doesn't answer, unplug its USB cable and plug it in again. If that doesn't help, switch it off and on.

## Not supported

- **The models with a generator** (-S in their name): Beamfind wouldn't switch that output off. And the MSO1000Z, whose digital channels this driver doesn't know.
- **Its network port,** math, digital lines, the scope's own measurements, saved setups, and any trigger but edge in `scope_configure`.
