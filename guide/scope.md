# Using the scope

For a steady signal, start it and confirm it's running before calling `scope_capture(channels=["CH1"])`. The result includes a capture ID and voltage statistics. Use `capture_window` for the saved samples, or `capture_info` with `preview=true` for the outline of the whole record.

| Tool | Effect | What it does |
|---|---|---|
| `scope_status` | PASSIVE | Read the channels, digital lines, timebase, trigger, acquisition and any pending arm |
| `scope_configure` | CONFIGURE | Set channels, digital lines, timebase, trigger or acquisition, and run or stop the scope |
| `scope_capture` | CONFIGURE | Take a Single in Sample or Average, enabling requested channels and digital lines as needed, and leave the scope stopped |
| `scope_arm` | CONFIGURE | Start a Sample Single and wait until the scope is ready for a transient |
| `scope_fetch` | CONFIGURE | Retrieve this session's armed record and report the trigger timing |
| `scope_setup_snapshot` | PASSIVE | Save the current setup on the lab machine |
| `scope_setup_list` | PASSIVE | List the saved setups for this scope |
| `scope_setup_restore` | CONFIGURE | Save the current setup, restore one from the same model and firmware, and leave the scope stopped |
| `scope_screenshot` | CONFIGURE | Return the screen as a PNG, restoring any image settings it changed |

For a transient, call `scope_arm` first, then cause the event, then call `scope_fetch`. [Leave the scope's panel alone](#while-the-scope-is-armed) until the fetch finishes, because Beamfind doesn't notice every change made there. You can switch the stimulus off before the fetch. If the session sent other instruments anything since the arm, turn-offs included, and the trigger came before all of it, Beamfind refuses the fetch, but the record is still on the scope to read with `record="on_screen"`. Otherwise a note names the last thing sent before the trigger, and anything sent too close to it to tell which came first. With no trigger, a new capture or fetch fails by default. Request `if_no_trigger="force"` to allow a forced trigger, labelled `forced`. To inspect an existing trace, use `scope_capture(channels=["CH1"], record="on_screen")` with the scope stopped and CH1 already enabled. That record is labelled `reused`.

**A warning can outlast its cause.** After Beamfind stops a Single that hadn't finished, reading the screen warns that the data may be partial. After a setup restore turns a channel on, or stops a running scope, Beamfind refuses to read what the restore may have touched. A new capture ends both. So does reading the screen when the scope's acquisition count shows a later whole record. The count can't show one if it comes back to the number it had: a Single after a Single reads 1 again, and most changes of settings make it 0. After a stop whose count Beamfind doesn't know, the first read can also take a good record's count for the old one. So the warning or refusal can stay after you've taken a good record at the panel, and even after a power cycle. Take a new capture to clear it. Restarting Beamfind makes it forget both, so take a new capture after a restart too.

Beamfind assumes `volts_per_div` and `offset_v` refer to the probe tip and divides both by `probe_ratio` (10 for a 10× probe) to check the scope input (Tektronix programmer manual, p. 2-105). Even after applying a new ratio or scale, `scope_configure` refuses a vertical offset if it can't read either setting or if the requested or rounded offset exceeds the input limit of ±1 V at 2–200 mV/div or ±25 V above 200 mV/div through 5 V/div (pp. 2-102, 2-109). `position_div` moves a trace up or down, from -4 to 4 divisions, so that several channels don't draw on top of each other. It doesn't change the volts of a new recording, but it takes room from the side it moves towards: a recording reaches about 5 divisions either way of the screen's center, and what goes past that is cut off, with a warning. The voltage at the center is `offset_v` minus `position_div` × `volts_per_div`. A move can also shift an analog trigger level that would leave the screen, and the result says so. Move the trace back, and the scope returns to the level you asked for (pp. 2-102 and 2-103, and the bench).

The panel stays live. The fixed PROBE COMP signal stays on even after `bench_safe` (Tektronix user manual 077-0724-00, p. 38). Beamfind saves the setup before the first change in a [lease](safety.md#sharing-the-bench-leases-and-the-front-panel) and restores it only on request.

## While the scope is armed

**After `scope_arm`, leave the scope's panel alone until `scope_fetch` finishes.** This goes for analog channels and digital lines. The fetch is refused if the timebase, a trigger setting that Beamfind reads, or a setting of a channel or line you armed changed in between. Some changes aren't noticed, and the record is then returned as if nothing had changed. Among them:

- The conditions of a pulse, video or bus trigger, such as a pulse's width, or of a logic trigger that `scope_status` shows only as `"logic"`.
- The threshold of a line in a pattern, or of its clock, if you armed no line in the same group of eight (D0 to D7, or D8 to D15).

## Digital lines

The [MSO models](../INSTRUMENTS.md#digital-lines-on-the-mso-models) have sixteen, `D0` to `D15`, on the P6316 probe. Some triggers and readings [aren't supported yet](../INSTRUMENTS.md#what-isnt-supported-yet).

The probe's inputs take up to ±40 V without damage (Tektronix user manual 077-0724-00, p. 6). Its ground leads connect to the circuit's ground (p. 59).

| To do this | Use |
|---|---|
| Turn lines on or off, or name them | `scope_configure(digital={"lines": {"D8": {"enabled": true, "label": "DAV"}}})`. Set `enabled` to `false` to turn a line off. A label holds up to 31 printable ASCII characters, without `"` or `;`. |
| Set the voltage between low and high | `digital.thresholds`, from -20 to 20 V, or `"ttl"` (1.4 V) or `"ecl"` (-1.3 V). D0 to D7 share one threshold and D8 to D15 another (programmer manual, p. 2-317). The scope rounds to 20 mV steps, and `accepted` shows what it kept. |
| Trigger on one line's edge | `trigger.source`, such as `"D8"`. `trigger.level_v` then sets the threshold of all eight lines in that group. In one call, give a group's threshold there or in `digital.thresholds`, not both. |
| Trigger on a pattern | `trigger.type` `"pattern"`, with each line that must be `"high"` or `"low"`. Other lines are ignored. `when` is `"true"` by default, which triggers as the pattern starts. `{"longer_than_s": 1e-6}` and `{"shorter_than_s": 1e-6}` trigger when the pattern ends, if it lasted longer or shorter than that. So the sample just after the trigger no longer matches. Times go from 2 ns to 4 s, in steps of 1 ns. |
| Trigger on a clocked state | `trigger.type` `"state"`, with a pattern and a `clock`: a line outside the pattern, and its `"rising"` or `"falling"` edge. It triggers on that edge if the pattern matches. |
| Save a record | `scope_capture`, or `scope_arm` then `scope_fetch`. Name lines and analog channels together, such as `["D0", "D8", "CH1"]`. Lines you name are turned on. `"digital"` means every line that is on when the call starts. |
| Save the record on screen | `scope_capture` with `record="on_screen"`. The scope must be stopped and the lines on now, even if they were off when the record was taken. |
| Read the settings | `scope_status`: each line's state, label and threshold, and the digital record length and sample rate |
| Read a saved record | `capture_info` for statistics, and `capture_window` with `channel="digital"` for part of the record |

**In a capture of digital lines:**

- **Average mode doesn't average them.** The record comes from one acquisition, and which one is unknown.
- **You can turn a line on after the record was taken.** The scope records all sixteen lines with every acquisition, on or off, so reading the record on screen gives that record's own data for the line. Its times are the record's, even if the time/div has changed since.

## Saved captures

| Tool | Effect | What it does |
|---|---|---|
| `capture_list` | PASSIVE | List up to 50 saved scope captures, newest first |
| `capture_info` | PASSIVE | Read a saved capture's metadata, voltage statistics for each analog channel (with `preview=true`, the signal's outline too), and its digital lines' statistics, first 16 changes and file paths |
| `capture_window` | PASSIVE | Read samples over a time range relative to the trigger, with minima and maxima for longer windows, or the changes on digital lines |

### The digital record's files

`digital.paths_on_beamfind`, in the results of `scope_capture`, `scope_fetch` and `capture_info`, gives the paths, on the machine running Beamfind. The capture's folder holds:

| File | What it holds |
|---|---|
| `digital.bin` | Every sample: one unsigned 16-bit word each, low byte first (numpy `"<u2"`), with no header. Bit *n* is line D*n*. |
| `digital-changes.csv` | The first sample, then one row for each sample where a line you asked for changed |
| `manifest.json` | The settings, sample times and file names, in its `digital` block |

**Only `digital.bin` is unmasked.** It holds all sixteen bits as the scope sent them, even for lines that are off. Use only the bits of the lines in `lines.asked`. In the change list and in `capture_window`, a line you didn't ask for always reads 0. That 0 says nothing about its level.

**Times.** Sample *i*, counting from 0, is at `t0_s + i × dt_s` seconds. Time 0 is the trigger. `digital.bin` has no times in it. `t0_s` and `dt_s` are in the manifest, and in `digital.summary` in the results of `scope_capture`, `scope_fetch` and `capture_info`.

**`digital-changes.csv`** has a header row and four columns:

| Column | Meaning |
|---|---|
| `index` | The sample's number, from 0 |
| `time_s` | Its time in seconds, to 12 significant digits. Small values can have an exponent, such as `8e-09`. |
| `word` | The lines you asked for, as four hex digits such as `0x0101`. Other bits are 0. |
| `changed` | The lines that changed since the sample before, in the same form. It is `0x0000` in the first row. |

A record that needs more than 250,000 rows gets no change list. `changes.state` is then `"too busy"`, `files.changes` is null, and `digital.bin` still has every sample.

**The manifest's `digital` block** looks like this. `raw` is shortened here: it holds every field the scope sent ahead of the samples.

```json
{
  "lines": {"asked": ["D0", "D8"], "on": ["D0", "D1", "D8"]},
  "labels": {"D0": "DIO1", "D8": "DAV"},
  "thresholds_v": {"D0-D7": 1.4, "D8-D15": 1.4},
  "t0_s": -0.005,
  "dt_s": 8e-09,
  "points": 1250000,
  "record_length": 1250000,
  "trigger": {"type": "edge", "source": "D8", "slope": "falling"},
  "raw": {"XINCR": "8.0000E-9", "XZERO": "-5.0000E-3"},
  "files": {"samples": "digital.bin", "changes": "digital-changes.csv"},
  "changes": {"state": "written", "rows": 43}
}
```

- `lines.on` lists every line that is on. `labels` covers only the lines you asked for.
- `lines.on`, `labels`, `thresholds_v` and `trigger` are read when Beamfind takes the record from the scope. For an on-screen record, they may have changed since it was acquired.
- `rows` includes the first sample, so 43 rows are 42 changes.
- `trigger` has `pattern` and `when` for a pattern trigger, and `pattern` and `clock` for a state trigger, such as `"D11=low"` and `"D8 falling"`.
- A label or threshold that couldn't be read is left out, and a note in the result says so.

**Lining up with an analog channel.** Match samples by time, never by sample number: the two records can differ in length and sample interval. In the same manifest, `channels.CH1.preamble` has that channel's start time (`XZERO`) and sample interval (`XINCR`), as text in seconds. Its sample *i* is at `XZERO + i × XINCR`.

**How exact the times are.** The scope sends a start time with four decimals, such as `-5.0000E-3`. So a start in milliseconds may be up to about 50 ns off. On the bench (2026-12-23), at 1 ms/div, the edge that triggered sat 8 ns before time 0 with no delay, and 32 ns after and 44 ns before it with two delays of about 1.2 ms. It shifts a whole record, so times between two rows of one record aren't affected. For those, multiply the difference in `index` by `dt_s`. An analog channel's start is rounded too, so the two records can be up to about 100 ns out of step.

The probes add a little more. On the bench, D0 trailed the same signal on a channel by a steady 8 ns, put down to the logic probe's lead against a BNC cable. Beside that rounding and one sample interval of each record, allow about 10 ns between a line and a channel.

**In `capture_window`:**

- The first row is the lines' state at `start_s`. When `start_s` falls between samples, that row is the sample before it.
- The first row is a change only if its `changed` isn't `0x0000`.
- If there are more than `max_points` changes, `path_on_beamfind` points to the change list, or to the unmasked `digital.bin` if there is no list.
- No changes after the record's end doesn't mean the lines were quiet. The result notes when a window runs outside the record.

## Decoding GPIB from a digital record

On our bench, a GPIB conversation [has been decoded](../INSTRUMENTS.md#what-the-bench-has-shown), and the state trigger below caught the right bytes, but with the lines wired in another order. These steps with exactly this wiring haven't been run.

**Wire** the probe like this, with its grounds on the bus ground:

| Lines | GPIB signals |
|---|---|
| D0 to D7 | DIO1 to DIO8, in order |
| D8, D9, D10 | DAV, NRFD, NDAC |
| D11, D12, D13 | ATN, IFC, SRQ |
| D14, D15 | REN, EOI |

**Reserve the scope first.** Without a reservation, Beamfind's hold on the scope ends 3 minutes after your last write to it. That ends the arm, and stops the scope if it hasn't triggered.

```text
bench_reserve(instruments=["scope"], minutes=30, purpose="GPIB capture", label="gpib")
```

**Set up the scope.** This gives 8 ns samples over 10 ms, half of it before the trigger. The state trigger waits for DAV to fall while ATN is low, which is a command byte.

```text
scope_configure(
    timebase={"seconds_per_div": 0.001, "delay_s": 0, "record_length": "1m"},
    acquisition={"mode": "sample"},
    digital={"thresholds": {"D0-D7": "ttl", "D8-D15": "ttl"}},
    trigger={"type": "state", "pattern": {"D11": "low"}, "clock": {"line": "D8", "edge": "falling"}})
```

**Turn the lines on in an earlier call,** with `digital={"lines": {"D0": {"enabled": true}, …}}` for D0 to D15, and wait a few seconds before you arm. The scope [hung once](../INSTRUMENTS.md#what-the-bench-has-shown) when a Single started right after all sixteen were turned on. Three later tries of the same went well, so the cause isn't known.

**Arm first, then start the transfer on the bus, then fetch.** Ask for all sixteen lines. GPIB signals are true when low, so a line you didn't ask for would look true.

```text
scope_arm(channels=["D0", "D1", "D2", "D3", "D4", "D5", "D6", "D7",
                    "D8", "D9", "D10", "D11", "D12", "D13", "D14", "D15"])
(start the GPIB transfer)
scope_fetch()
```

- **No trigger?** On the bench (2026-12-23) this state trigger caught the first command byte of a GPIB transfer. With ATN `"high"` it caught the first data byte. If `scope_fetch` reports no trigger, that arm has ended. Call `scope_configure` with `trigger={"type": "edge", "source": "D8", "slope": "falling"}`, arm again and repeat the transfer. This edge trigger takes the first byte of any kind.
- **Transfer cut short?** The record ends 5 ms after the trigger. If the last byte printed below isn't marked `last byte`, the transfer may have run past it. Use a longer `seconds_per_div`. The samples are then further apart.

**Copy the capture's folder** from the machine running Beamfind. It is the folder that holds `digital.bin` in the result's paths. Copy it soon: Beamfind deletes captures after 7 days, or sooner when they pass 2 GiB in total.

```sh
scp -r <beamfind-host>:<capture-folder> ./
```

**Decode it.** A byte is valid when DAV falls. This script reads `digital-changes.csv` in the copied folder and prints each byte. If `changes.state` is `"too busy"`, there is no such file. Compare consecutive samples in `digital.bin` to find where D8 falls instead, and take the times from `t0_s` and `dt_s`.

```python
import csv

DAV, ATN, EOI = 1 << 8, 1 << 11, 1 << 15

with open("digital-changes.csv", newline="") as file:
    for row in csv.DictReader(file):
        word, changed = int(row["word"], 16), int(row["changed"], 16)
        if not changed & DAV or word & DAV:
            continue  # DAV didn't fall here
        byte = ~word & 0xFF  # a low data line is a 1
        if not word & ATN:
            kind = "command"
        elif not word & EOI:
            kind = "data, last byte"
        else:
            kind = "data"
        print(f"{float(row['time_s']):.9f} 0x{byte:02x} {kind}")
```

These made-up rows are an excerpt. They show a command byte, DAV rising after it, and two data bytes:

```text
index,time_s,word,changed
0,-0.005,0xb3da,0x0000
625000,0,0xb2da,0x0100
625250,2e-06,0xb5da,0x0700
640000,0.00012,0xbace,0x0100
652500,0.00022,0x3af5,0x0100
```

The script prints:

```text
0.000000000 0x25 command
0.000120000 0x31 data
0.000220000 0x0a data, last byte
```

Check your first decode against bytes you know were sent, such as the instrument's own address command. On our bench, the bytes decoded from all sixteen lines were those sent (2026-12-22), so this mostly checks your own wiring. If DAV was already low when the record began, that byte is missed.
