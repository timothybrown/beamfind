# Supported instruments

Beamfind drives instruments by class, then by model family. Each family below has one driver, named by the `driver` key in the bench file.

- **Bench-checked** means a person ran that model and firmware on a real bench with Beamfind. It doesn't get the untested notice. Every other listed combination is accepted, but each connection's first result, `bench_status` and the instrument's status show an untested notice until someone reports it working.
- **To report a model,** working or not, use **Works on my model** or **Bug report** on the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose). Blank serial numbers in anything you share.
- **For a model missing from this list**, choose [Please support this instrument](https://github.com/timothybrown/beamfind/issues/new?template=please-support.yml). Use `bench_scan` to list connected USB instruments without sending them anything. Copy just the USB vendor and product IDs and the manufacturer and product names. Remove all serial numbers. Or have your own agent write the driver, with you doing the checks at the bench: [DRIVERS.md](DRIVERS.md) has the steps.

## Power supplies

### Keithley 2220/2230 (`keithley2230` driver)

The Keithley 2220/2230 driver uses USBTMC (USB Test and Measurement Class). Linux's `usbtmc` driver gives each supply a `/dev/usbtmcN` node.

| Model | Channels | CH1 and CH2 (each) | CH3 | Bench-checked firmware |
|---|---:|---|---|---|
| `2220-30-1` | 2 | 30 V, 1.5 A | — | — |
| `2220G-30-1` | 2 | 30 V, 1.5 A | — | — |
| `2220J-30-1` | 2 | 30 V, 1.5 A | — | — |
| `2220GJ-30-1` | 2 | 30 V, 1.5 A | — | — |
| `2230-30-1` | 3 | 30 V, 1.5 A | 6 V, 5 A | `1.15-1.03` |
| `2230G-30-1` | 3 | 30 V, 1.5 A | 6 V, 5 A | — |
| `2230J-30-1` | 3 | 30 V, 1.5 A | 6 V, 5 A | — |
| `2230GJ-30-1` | 3 | 30 V, 1.5 A | 6 V, 5 A | — |

Beamfind accepts any firmware version on a listed model. It sends only queries whose exact text was verified on the bench-checked 2230-30-1. A supply that doesn't answer a query may lock up its USB interface until cleared.

Every other model and firmware combination gets the untested notice. For example, a 2230G-30-1 on firmware 1.16-1.04 gets a warning to watch the first outputs you turn on.

If your supply is running an untested combination, run the [bench probe](DEVELOPMENT.md#clocks-and-other-tools) first, with the outputs off. The supply has to be in your bench file, and the Beamfind service stopped. Use **Works on my model** or **Bug report** on the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose). Share the probe report with serials blanked and your home directory shown as `~`. The probe does both by default.

The 2220's USB product ID is still unconfirmed on hardware. If Beamfind can't find your 2220, include its `idProduct` from `/sys/bus/usb/devices/` in your bug report.

- **Independent, series and parallel outputs.** Beamfind can [combine CH1 and CH2](guide/supply.md#series-and-parallel). In track mode it can turn outputs off and leave the mode.
- **Also refused for now:** triggered levels (`*TRG`, `TRIGger` and the triggered setpoints), recalling a saved setup (`*RCL`), `*RST`, changing the power-on setup, the self-test, remote key presses and front-panel lockout, and `OUTPut:PON`.

## Oscilloscopes

### Tektronix MSO/DPO2000 and 2000B (`tek_mso2000` driver)

The `tek_mso2000` driver uses USBTMC. The [scope tools](guide/scope.md#using-the-scope) support the analog channels on these 18 models (Tektronix *MSO2000B and DPO2000B Series Programmer Manual*, 077-0738-00, Table 1-2, p. 1-4), and the [digital lines](#digital-lines-on-the-mso-models) on the MSO models.

| Model | Analog channels | Bandwidth | Bench-checked firmware |
|---|---:|---:|---|
| `DPO2002B` | 2 | 70 MHz | — |
| `MSO2002B` | 2 | 70 MHz | — |
| `DPO2004B` | 4 | 70 MHz | — |
| `MSO2004B` | 4 | 70 MHz | — |
| `DPO2012B` | 2 | 100 MHz | — |
| `MSO2012B` | 2 | 100 MHz | — |
| `DPO2014B` | 4 | 100 MHz | — |
| `MSO2014B` | 4 | 100 MHz | — |
| `DPO2022B` | 2 | 200 MHz | — |
| `MSO2022B` | 2 | 200 MHz | — |
| `DPO2024B` | 4 | 200 MHz | — |
| `MSO2024B` | 4 | 200 MHz | `v1.56` |
| `DPO2012` | 2 | 100 MHz | — |
| `DPO2014` | 4 | 100 MHz | — |
| `DPO2024` | 4 | 200 MHz | — |
| `MSO2012` | 2 | 100 MHz | — |
| `MSO2014` | 4 | 100 MHz | — |
| `MSO2024` | 4 | 200 MHz | — |

Beamfind accepts other firmware on these models. For any combination outside the one checked on the bench, `scope_status`, `bench_status` and the first tool result on each scope connection carry a notice. For example, a DPO2002B on firmware v1.56 gets a warning that Beamfind quarantines an unresponsive scope and tries to recover it.

On the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose), choose **Works on my model** or **Bug report**. Paste the `model` and `firmware` lines from `scope_status`, blank any serial numbers and describe what you tried.

#### While the scope is armed

**After `scope_arm`, leave the scope's panel alone until `scope_fetch` finishes.** This goes for analog channels and digital lines. The fetch is refused if the timebase, a trigger setting that Beamfind reads, or a setting of a channel or line you armed changed in between. Some changes aren't noticed, and the record is then returned as if nothing had changed. Among them:

- The conditions of a pulse, video or bus trigger, such as a pulse's width, or of a logic trigger that `scope_status` shows only as `"logic"`.
- The threshold of a line in a pattern, or of its clock, if you armed no line in the same group of eight (D0 to D7, or D8 to D15).

#### Digital lines on the MSO models

The nine MSO models have sixteen digital lines, `D0` to `D15`, on the P6316 probe. The DPO models have none, and Beamfind refuses a line on them. Beamfind's own digital captures ran on an MSO2024B with firmware v1.56 ([what the bench has shown](#what-the-bench-has-shown)).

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

#### The digital record's files

`digital.paths_on_beamfind` in the result gives the paths, on the machine running Beamfind. The capture's folder holds:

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

#### Decoding GPIB from a digital record

One GPIB conversation has been decoded on the bench (2026-12-22): all sixteen lines, triggered by an edge on ATN, with the bytes worked out from `digital-changes.csv`. They were exactly those sent and received. Its lines were wired in another order than below, and these exact steps haven't been run.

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

**Turn the lines on in an earlier call,** with `digital={"lines": {"D0": {"enabled": true}, …}}` for D0 to D15, and wait a few seconds before you arm. The scope [hung once](#what-the-bench-has-shown) when a Single started right after all sixteen were turned on. Three later tries of the same went well, so the cause isn't known.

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

Check your first decode against bytes you know were sent, such as the instrument's own address command. The bench has told only D0 and D8 apart, so this is also the first check of the other lines' order. If DAV was already low when the record began, that byte is missed.

#### What isn't supported yet

Beamfind can't trigger on a bus, or on setup-and-hold, pulse width or runts on a digital line. A pattern or state trigger takes digital lines only, needs all its conditions to hold at once, and a pattern can't wait for a match that lasts an exact time. Beamfind doesn't save the analog channels' logic states or read the scope's own bus decoding. `"digital"` needs at least one line on.

#### What the bench has shown

These come from an MSO2024B with firmware v1.56: test scripts on 2026-12-21, and Beamfind itself on 2026-12-22.

- **Seen to work:** line, label and threshold settings, edge triggers on D0 and D8, and reading a digital record of 125,000 or 1,250,000 samples. The longest took 7.5 to 9 s to transfer.
- **Pattern and state triggers fire.** `"true"` triggered 4 ns after the edge that started the pattern, and a state trigger 2 ns after its clock's edge. `"longer_than_s"` with 200 µs triggered 2 ns after the edge that ended the pattern, and didn't trigger with 1 ms, longer than the pattern lasted. `"shorter_than_s"` with 0.7 ms triggered 16 ns after the end of a pattern that lasted 0.51 ms, and didn't trigger with 0.3 ms.
- **A setup with a state trigger restores exactly,** its clock included. The result warns if the clock line reads back different.
- **A restore can cut an offset short at first** (2026-12-19 and 2026-12-22). The saved setup sends a channel's offset before its volts per division, so 1.5 V on CH2 at 1 V/div came back as 1 V, the limit at the reset scale. If the scope reads stopped and time allows, `scope_setup_restore` then sends that offset once more. The result says so, and warns if the offset still differs. Tried once on a stopped scope (2026-12-22): the offset came back as 1.5 V, the record on screen stayed, and the acquisition count read 0.
- **A digital record can be half as long as the analog one.** 500,000 samples came beside a channel's 1,000,000. With all sixteen lines on, the scope's settings gave half the length and rate at 10 ns/div and 1 µs/div. With `record_length` `"1m"` that also happened at 100 µs/div, but not at 1 ms/div.
- **D0 and D8 were told apart one at a time.** The others follow the programmer manual (p. 2-131). On 2026-12-22 a GPIB conversation decoded from all sixteen lines matched what was sent and received.
- **Every acquisition records all sixteen lines, on or off** (2026-12-22). A Single was taken with every line off, and D0 was turned on at the panel after it. The record on screen held D0's real signal, and those of D7, D8 and D15, which were still off. With the time/div changed from 1 ms to 0.2 ms after another record, a line turned on then still had the record's 80 ns between samples.
- **An edge can sit a sample away from time 0.** In one record triggered on D0, its rising edge was one sample before the trigger.
- **The time limits for a pattern** come from the bench. The scope changed 1 ns to 2 ns and 20 s to 4 s without an error. The manual gives 39.6 ns to 10 s (p. 2-322). Limits round to the nearest nanosecond: 2.5 ns read back as 3, and 123.4 as 123. `holdoff_s` has 4 ns steps: 25 ns read back as 24, and 125 as 124.
- **A change of acquisition mode sets the count to 0** within about a second. Read sooner, it still shows the old count. Once, after a change from Sample to Average while running, the count stayed 0 and the trigger READY for over 4 s.
- **An Average cut short keeps real data in its lines.** One was cut at 4 of 16 and the mode then changed to Sample. The lines on screen were real, and Beamfind warned that the count reads 0. While the mode is still Average, a channel of a cut Average can't be read: the scope offers only `COMPOSITE_YT`, and Beamfind refuses it. After a change to Sample it can't be read either: for one cut at 3 of 16, the scope then offered only `SINGULAR_YT`, and Beamfind refused it.
- **A Single that ends before one acquisition is complete can leave no recording** (2026-12-22), whether the panel's Run/Stop or a cancelled `scope_arm` ended it. The screen is empty and the count reads 0, but the scope still sends samples: lines all high and 0.4 ns apart, faster than it can sample, or a channel off the scale throughout. Beamfind refuses the lines. For a channel it can't be sure, since a real record at 10 µs/div or faster can look the same, so it refuses and says both. If the lines show that there is a recording, it says so, and to read them without that channel. A continuous run cut short keeps the older recording.
- **The scope hung once,** during a Single started 0.3 s after all sixteen lines were turned on, and needed a power cycle. Three later captures started at once after all sixteen were turned on went well, so the cause isn't known. A power cycle loses the record on screen.

## Meters

### Fluke 45 family (`fluke45` driver)

All three use RS-232 over a USB-serial cable. Set `driver` to `"dmm4020"`, `"fluke8808a"` or `"fluke45"` in the bench file. All three names load the same driver. Beamfind selects the command profile from the meter's `*IDN?` reply.

| Meter | Profile | Bench-checked firmware |
|---|---|---|
| Tektronix DMM4020 | `dmm4020` | `2.5 D2.0` |
| Fluke 8808A | `dmm4020` | — |
| Fluke 45 | `fluke45` | — |

Other DMM4020 firmware gets the standard untested notice, as do all 8808A and Fluke 45 versions. Look for it on the first result of a connection, `bench_status` and `meter_status`. A meter answering as `FLUKE, 45` also gets the `fluke45` profile in emulation (Fluke 45 *Users Manual*, p. C-3, for the identity format). The notice warns that the emulator's range numbering may differ from the Fluke 45 table (p. 5-25). Testing the DMM4020 in that mode doesn't verify a physical Fluke 45.

**Limits of the [meter tools](guide/meter.md#using-the-meter)**

- A meter has no output limits, output timer or output-off tool. `bench_safe` skips it. Resistance, continuity and diode tests inject current. A current measurement can close a circuit and leaving it can open one. Never wire both current jacks.
- The unmarked 10 A exceptions apply only on the `dmm4020` profile. A primary entry can switch the path before the jack probe runs. On `fluke45`, even a range or rate change with current on either display needs approval. Autorange can switch inputs (Fluke 45 *Users Manual*, p. 2-5).
- With current on either display on `fluke45`, no tool sends `FIXED`, `REL`, `RELSET`, `MIN`, `MAX`, `MINSET`, `MAXSET`, `DB` or `DBPOWER`. Use the meter's panel or leave current measurement with `meter_current_path` first. The marked tool can clear REL, MIN MAX or dB. `SET` appears only as a suffix in these commands. `MNMX` and `MNMXSET` are unavailable on this profile even after leaving current. Use the panel for MIN MAX or use supported commands when out of current (pp. 5-23 to 5-25).
- Only `dmm4020` offers wire selection for resistance. Status reports the wire mode last sent, and the secondary range is available only on this profile. `DIODE2` is specific to `fluke45` (p. 5-22).
- Set trigger types 1 to 3 only. Types 4 and 5 allow `latest` reads only. Disable print-only mode at the panel before use. No tool saves or recalls a meter setup, resets the meter or runs its self-test.

## Function generators

### Tektronix AFG2021 (`tek_afg` driver)

| Model | Switchable output | Fixed output | Bench-checked firmware |
|---|---|---|---|
| AFG2021 | CH1 | Trigger Out | `1.1.9` |

The [generator tools](guide/generator.md#using-the-generator) use USBTMC. The driver reads the firmware version after `FV:` in the identity reply. Other firmware on this model gets the untested notice. Beamfind checks the configured signal at the [declared load](guide/bench-file.md#generator-wiring-and-limits). It reads the generator's own voltage limits but does not set them. External modulation and the external add input are unavailable through Beamfind.

- **CH1** has a [service timer](guide/generator.md#the-generator-timer). A lost USB link can leave CH1 on past the deadline. Know the [panel stop action](guide/generator.md#read-this-first).
- **Trigger Out** can drive 0 to 3.5 V even with CH1 off. Its pulses stop in DC mode. Neither `afg_output_off` nor `bench_safe` switches it off.
- **Waveform files.** Pass the absolute path on the machine running Beamfind as `file` to `afg_arb_load`. Use UTF-8 text or CSV (up to 4 MiB) with 2 to 131,072 sample codes, one whole number from 0 to 16382 per line. Each line may start with a numeric index or time followed by a comma, spaces or tabs. Use the same number of columns throughout. A header must contain a word. Numbers alone are data. Since pandas labels an unnamed column `0`, name the column or pass `header=False`.

## Electronic loads

### OWON OEL (`owon_oel` driver)

The [load tools](guide/load.md#using-the-load) drive the OEL15, OEL30 and OEL60 models over the USB port on the front panel. Read the model on the panel before you add a load.

| Model | Volts | Amps | Watts | Driven | Catalog profile | Bench-checked firmware |
|---|---:|---:|---:|---|---|---|
| `OEL1515` | 150 | 15 | 150 | Yes | `compact` | — |
| `OEL1520` | 150 | 20 | 300 | Yes | `compact` | `V1.5.0` |
| `OEL1530` | 150 | 30 | 300 | Yes | `compact` | — |
| `OEL3015` | 300 | 15 | 150 | Yes | `compact` | — |
| `OEL3020` | 300 | 20 | 300 | Yes | `compact` | — |
| `OEL3030` | 300 | 30 | 300 | Yes | `compact` | — |
| `OEL6015` | 600 | 15 | 150 | Yes | `compact` | — |
| `OEL6020` | 600 | 20 | 300 | Yes | `compact` | — |
| `OEL6030` | 600 | 30 | 300 | Yes | `compact` | — |
| `OEL8511`, `OEL8511B`, `OEL8511C` | 150, 300, 600 | 20 | 200 | No | `oel85` | — |
| `OEL8512`, `OEL8512B`, `OEL8512C` | 150, 300, 600 | 40 | 400 | No | `oel85` | — |
| `OEL8513`, `OEL8513B`, `OEL8513C` | 150, 300, 600 | 40 | 500 | No | `oel85` | — |
| `OEL8514`, `OEL8514B`, `OEL8514C` | 150, 300, 600 | 80 | 1,000 | No | `oel85` | — |

The ratings come from the OWON *OEL15/30/60 Series User Manual* (V1.0.5, p. 3) and *OEL85 Series User Manual* (V1.1.0, pp. 3 and 47 to 54). Each has one input, named `INPUT`.

**What the OEL1520's bench check covers.** Test scripts checked its commands, replies, automatic shutoff and panel lock. Then Beamfind drove it in all four modes. [Tested setup](guide/simulator.md#tested-setup) lists what was tried and what wasn't. Its source was a 5 V supply limited to 0.2 A, so nothing higher has been tried. On an OEL1520 with V1.5.0 Beamfind shows no untested notice, so watch the first turn-on anyway. Every other model and firmware gets the notice.

**An OEL85 isn't supported yet.** Beamfind can identify one and send it a turn-off, but can't confirm the turn-off or do anything else with it. It shows the input as unknown and refuses to turn it on. To stop it at the panel, hold **LOCK** until the panel unlocks, then press **On/Off** once, but only if the screen shows **ON**. If you're unsure, disconnect the source (OWON *OEL85 Series User Manual*, V1.1.0, p. 13). If one is in your bench file, remove it by hand: `bench_file_edit` can't, because the input never reads off. Restarting then needs `beamfind restart --force`, so [check the whole bench first](guide/install.md#forcing-a-restart). To help add support, use the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose).

**What to know about the supported models**

- **The panel.** Remote control locks the keys. Every time Beamfind takes control, the panel goes to its home screen and an edit is lost. The panel's own lock (SHIFT, then On/Off) is the same state as remote, and handing the panel back clears it. See [the load's panel](guide/load.md#the-loads-panel).
- **Automatic shutoff.** The load turns its own input off at settings that Beamfind sets before each turn-on. More current can flow first. Afterwards you have to switch the load off and on before Beamfind turns its input on again. See [what the OEL1520 did](guide/load.md#if-the-load-shuts-itself-off).
- **SHORT** has its own key on the OEL1520 we tested. While it's on, that load ignores a mode change, and Beamfind won't turn the input on.
- **USB port.** The load's port reports no USB serial number, so [`usb_port`](guide/bench-file.md#load-limits-and-usb-port) says where it's plugged in. Beamfind accepts only the USB IDs `1a86:7523` at 115200 baud, 8 data bits, no parity, 1 stop bit and no flow control. The rear port isn't supported.
- **If the load doesn't answer,** check at the panel that its protocol is SCPI and its baud rate is 115200 (the first manual above, p. 19).
- **Not supported yet:** turning SHORT or remote sense on, dynamic mode, the battery and protection test programs, triggers, parallel loads, slew rates, ranges, a start voltage, saved setups and reset. No direct command can change a setting. `command_query` sends the verified queries. Apart from `*IDN?`, they get data only while the load is in remote.

## Roadmap

There are no dates.

- **For 1.0:** drivers for widely used USB and serial supplies, meters, generators and scopes, a shared set of conformance tests and strict type checking.
- **After 1.0:** network instruments, over VXI-11 and plain TCP sockets. VXI-11 also reaches GPIB instruments through a gateway; Beamfind has no GPIB support of its own.
