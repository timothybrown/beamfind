# Using the scope

**This page is about the Tektronix MSO/DPO2000 and 2000B.** A [TDS 540C, 754C or 784C](tek-tds.md) has the same tools without the digital lines, and [some differences](tek-tds.md#if-you-know-the-mso2000). So has a small [TDS1000B, TDS2000B, TDS2000C, TBS1000 or TBS1000B](tek-tds2000.md), which nobody has tried yet. The analog [2445B, 2455B, 2465B and 2467B](tek-2465b.md), [Rigol's DS1000Z](rigol-ds1000z.md) and [DHO800](rigol-dho800.md), [Siglent's SDS800X HD](siglent-sds800x-hd.md) and [SDS1000X-E](siglent-sds1000x-e.md), and [Keysight's InfiniiVision](keysight-infiniivision.md) have pages of their own.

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

**A warning can outlast its cause.** After Beamfind stops a Single that hadn't finished, reading the screen warns that the data may be partial. After a setup restore turns a channel on, or stops a running scope, Beamfind refuses to read what the restore may have touched. Both can stay after you've taken a good record at the panel, and even after a power cycle, since the scope's acquisition count doesn't always show that a record is new. **Take a new capture to clear them.** Restarting Beamfind makes it forget both, so take a new capture after a restart too.

Beamfind assumes `volts_per_div` and `offset_v` refer to the probe tip and divides both by `probe_ratio` (10 for a 10× probe) to check the scope input (Tektronix programmer manual, p. 2-105). Even after applying a new ratio or scale, `scope_configure` refuses a vertical offset if it can't read either setting or if the requested or rounded offset exceeds the input limit of ±1 V at 2–200 mV/div or ±25 V above 200 mV/div through 5 V/div (pp. 2-102, 2-109). `position_div` moves a trace up or down, from -4 to 4 divisions, so that several channels don't draw on top of each other. It doesn't change the volts of a new recording, but it takes room from the side it moves towards: a recording reaches about 5 divisions either way of the screen's center, and what goes past that is cut off, with a warning. The voltage at the center is `offset_v` minus `position_div` × `volts_per_div`. A move can also shift an analog trigger level that would leave the screen, and the result says so. Move the trace back, and the scope returns to the level you asked for (pp. 2-102 and 2-103, and the bench).

**A channel that's set to amps is read in amps.** You choose that at the scope, with Current under Probe Setup (user manual 077-0724-00, p. 82), or ask Claude for it. `scope_status` then says `unit: "A"`, and gives `scale_per_div`, `offset` and the trigger's `level` in amps in place of `volts_per_div`, `offset_v` and `level_v`. In place of `probe_ratio` it has `amps_per_volt`. A recording is kept in amps and says so. One in any other unit is refused.

**To set up a current probe,** tell Claude how many millivolts it gives for each amp. For 100 mV/A that's `amps_per_volt: 10`:

```text
scope_configure(channels={"CH1": {"unit": "A", "amps_per_volt": 10, "scale_per_div": 1, "offset": 0}},
                trigger={"source": "CH1", "level": 0.5})
```

`scale_per_div`, `offset` and `level` are always in the channel's own unit, volts too. `volts_per_div`, `offset_v`, `level_v` and `probe_ratio` are refused for a channel in amps, and `amps_per_volt` for one in volts. Set the switch on the probe to the same range.

**`inverted` turns a channel over.** **With Invert on, a new recording's values have the opposite sign of the signal, and the trigger still works on the true signal.** On the bench a trigger at 2.48 V, rising, worked although no value of the recording was above 0.08 V. A note says so, and the values stay as the scope gives them. **Changing Invert afterwards turns the picture on the screen, but not the recording's values.** So if you read a recording from the screen and something may have been changed since, `inverted` is null, and a note says why.

The panel stays live. The fixed PROBE COMP signal stays on even after `bench_safe` (Tektronix user manual 077-0724-00, p. 38). Beamfind saves the setup before the first change in a [lease](safety.md#sharing-the-bench-leases-and-the-front-panel) and restores it only on request.

## Over your network

With Tektronix's DPO2CONN module (programmer manual, p. 1-2) Beamfind can reach the scope over your network in place of USB. **Nobody has tried that with Beamfind yet,** and a notice says so. <!-- untested: mso2000-network --> [Its entry](bench-file.md#an-instrument-on-its-own-network-port) has the scope's address. [Part 7 of the bench sheet](../bench-sheets/scope.md#part-7-by-its-own-network-port-10-minutes) tries it.

- **Anybody on your network can control the scope,** from another program and without Beamfind's prompts. Keep it on a network you trust.
- **Another program can change the scope's replies.** Whether it puts headers in them counts for USB and the network together (pp. 2-166 and 2-351). Beamfind turns them off as a call begins. If another program turns them on during the call, Beamfind can't use the replies: `scope_status` gives null for those values, and a recording is refused. Try again once the other program is done.
- **After a hang there's no USB reset.** Beamfind closes the connection, and its next call opens a new one and asks the scope who it is. If that doesn't help, switch the scope off and on.
- **A long recording takes longer.** One owner's 125,000 points of 2 bytes took about 3 s with another program.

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
- **You can turn a line on after the record was taken.** The scope records all sixteen lines with every acquisition, on or off (bench, 2026-12-22), so reading the record on screen gives that record's own data for the line. Its times are the record's, even if the time/div has changed since.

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

**How exact the times are.** The scope sends a start time with four decimals, such as `-5.0000E-3`. So a start in milliseconds may be up to about 50 ns off, and the bench has seen 44 ns (2026-12-23). It shifts a whole record, so times between two rows of one record aren't affected. For those, multiply the difference in `index` by `dt_s`. An analog channel's start is rounded too, so the two records can be up to about 100 ns out of step.

The probes add a little more: on the bench, D0 trailed the same signal on a channel by a steady 8 ns. Beside that rounding and one sample interval of each record, allow about 10 ns between a line and a channel.

**In `capture_window`:**

- The first row is the lines' state at `start_s`. When `start_s` falls between samples, that row is the sample before it.
- The first row is a change only if its `changed` isn't `0x0000`.
- If there are more than `max_points` changes, `path_on_beamfind` points to the change list, or to the unmasked `digital.bin` if there is no list.
- No changes after the record's end doesn't mean the lines were quiet. The result notes when a window runs outside the record.

## Decoding GPIB from a digital record

On our bench, a GPIB conversation has been decoded from all sixteen lines (2026-12-22), and the state trigger below caught the right bytes (2026-12-23), but with the lines wired in another order. These steps with exactly this wiring haven't been run.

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

**Turn the lines on in an earlier call,** with `digital={"lines": {"D0": {"enabled": true}, …}}` for D0 to D15, and wait a few seconds before you arm. The scope [hung once](#what-the-bench-has-shown) when a Single started right after all sixteen were turned on. <!-- untested: mso2000-lines-wait -->

**Arm first, then start the transfer on the bus, then fetch.** Ask for all sixteen lines. GPIB signals are true when low, so a line you didn't ask for would look true.

```text
scope_arm(channels=["D0", "D1", "D2", "D3", "D4", "D5", "D6", "D7",
                    "D8", "D9", "D10", "D11", "D12", "D13", "D14", "D15"])
(start the GPIB transfer)
scope_fetch()
```

- **For the first data byte** in place of the first command byte, set ATN to `"high"` in the pattern.
- **No trigger?** If `scope_fetch` reports no trigger, that arm has ended. Call `scope_configure` with `trigger={"type": "edge", "source": "D8", "slope": "falling"}`, arm again and repeat the transfer. This edge trigger takes the first byte of any kind.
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

Check your first decode against bytes you know were sent, such as the instrument's own address command. That mostly checks your own wiring. If DAV was already low when the record began, that byte is missed.

## What the bench has shown

These come from an MSO2024B with firmware v1.56, on 2026-12-21 and 2026-12-22. [What worked](../INSTRUMENTS.md#what-the-bench-has-shown) is in the list of instruments, and these are the surprises.

- **A long digital record takes a while.** One of 1,250,000 samples took 7.5 to 9 s to transfer.
- **A digital record can be half as long as the analog one.** 500,000 samples came beside a channel's 1,000,000. With all sixteen lines on that happened at 10 ns/div and 1 µs/div, and with `record_length` `"1m"` also at 100 µs/div, but not at 1 ms/div.
- **Pattern and state triggers came 2 to 16 ns after their edge,** and a pattern outside its time limit didn't trigger.
- **The time limits for a pattern** come from the bench. The scope changed 1 ns to 2 ns and 20 s to 4 s without an error. The manual gives 39.6 ns to 10 s (p. 2-322). `holdoff_s` goes in steps of 4 ns: 25 ns read back as 24.
- **A restore can cut an offset short at first.** The saved setup sends a channel's offset before its volts per division, so 1.5 V at 1 V/div came back as 1 V, the limit at the reset scale. If the scope reads stopped and time allows, `scope_setup_restore` then sends that offset once more. The result says so, and warns if the offset still differs. It also warns if a state trigger's clock line reads back different.
- **An Average cut short keeps real data in its lines,** and Beamfind warns if the count reads 0. Beamfind refuses to read a channel of it, even after a change to Sample.
- **A Single that ends before one acquisition is complete can leave no recording,** whether the panel's Run/Stop or a cancelled `scope_arm` ended it. The screen is empty, but the scope still sends samples: lines all high, or a channel off the scale throughout. Beamfind refuses the lines. For a channel it can't be sure, since a real record at 10 µs/div or faster can look the same, so it refuses and says both. If the lines show that there is a recording, it says so, and to read them without that channel. A continuous run cut short keeps the older recording.
- **The scope hung once,** during a Single started 0.3 s after all sixteen lines were turned on, and needed a power cycle. Three later captures started at once after all sixteen were turned on went well, so the cause isn't known. A power cycle loses the record on screen.
