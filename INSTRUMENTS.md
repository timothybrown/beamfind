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

### Rigol DP800 (`rigol_dp800` driver)

**This driver is written from Rigol's manuals, and nobody has tried it on a real supply yet.** It takes a USB cable to the supply's USB DEVICE port. The [Rigol page](guide/rigol-dp800.md) says how to use it.

| Model | CH1 | CH2 | CH3 | Commands | Bench-checked firmware |
|---|---|---|---|---|---|
| `DP832`, `DP832A` | 30 V, 3 A | 30 V, 3 A | 5 V, 3 A | From its manual | — |
| `DP822`, `DP822A` | 20 V, 5 A | 5 V, 16 A | — | From its manual | — |
| `DP821`, `DP821A` | 60 V, 1 A | 8 V, 10 A | — | From its manual | — |

The ratings come from Rigol's *DP800 Programming Guide* (PGH03109-1110, p. III).

- **It needs your word first.** Until somebody has confirmed a model and its firmware, Beamfind takes no call but a turn-off without [`unconfirmed = true`](guide/bench-file.md) in the bench file. [Stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold for it, too. Setup asks you.
- **To help confirm yours,** run its [bench sheet](bench-sheets/rigol-dp800.md) with Claude. The short version takes about 15 minutes.
- **The DP831, DP813 and DP811 aren't supported,** with or without an A. Beamfind recognises them and refuses to add them. The DP831 has a negative output, and the other two have one output with two ranges.
- **Not supported:** tracking, on/off sync, the supply's own timer and delayer, triggers, and recalling saved settings. Beamfind changes no output that one of them could move.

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

#### Digital lines on the MSO models

The nine MSO models have sixteen digital lines, `D0` to `D15`, on the P6316 probe. The DPO models have none, and Beamfind refuses a line on them. Beamfind's own digital captures ran on an MSO2024B with firmware v1.56 ([what the bench has shown](#what-the-bench-has-shown)).

The scope guide says how to [use the lines](guide/scope.md#digital-lines), [read the record's files](guide/scope.md#the-digital-records-files) and [decode GPIB from a record](guide/scope.md#decoding-gpib-from-a-digital-record).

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
- **One GPIB conversation has been decoded on the bench** (2026-12-22): all sixteen lines, triggered by an edge on ATN, with the bytes worked out from `digital-changes.csv`. They were exactly those sent and received. Its lines were wired in another order than in the [scope guide](guide/scope.md#decoding-gpib-from-a-digital-record), and the guide's exact steps haven't been run.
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

### Keysight 34461A (`keysight34461a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| Keysight or Agilent 34461A | USB, ID `2a8d:1301` | Volts, ohms, frequency, continuity and diodes, from its manual | — |
| 34460A, 34465A, 34470A | | No | — |

**Nobody has tried this driver on a real 34461A.** It was written from Keysight's manual, so [stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold for it: it needs `unconfirmed = true` in its bench-file entry. To help get it confirmed, run its [bench sheet](bench-sheets/meter34461a.md).

- **It doesn't measure current.** Beamfind has no command that selects it. While the meter is in current, no setting and no new measurement goes out. `meter_status`, the last reading and direct queries work. [The guide](guide/meter.md#the-keysight-34461a) says why.
- **Its USB ID is inferred.** The manual doesn't give it. Several projects on GitHub use this one. An older Agilent 34461A probably has `0957:1a07`, which Beamfind names in `bench_scan` and doesn't use.
- **A meter that calls itself a 34401A is refused,** since a 34460A can do that too. Choose 34461A as its SCPI ID at its panel.
- **Each measurement gives a 3.3 V pulse at the rear VM Comp connector.** No command stops that.

### HP 3456A (`hp3456a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 3456A | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | Readings without a unit, from its manual | — |

**Nobody has tried this driver on a real 3456A.** It needs `unconfirmed = true` in its bench-file entry, which [you write by hand](guide/bench-file.md#an-instrument-behind-a-network-adapter). The meter can't say who it is, so Beamfind checks the adapter and takes your word for the meter. [The guide](guide/meter.md#the-hp-3456a-behind-a-network-adapter) has what a reading does and doesn't say, and the [bench sheet](bench-sheets/meter3456a.md) would confirm them.

## Function generators

### Tektronix AFG2021 (`tek_afg` driver)

| Model | Switchable output | Fixed output | Bench-checked firmware |
|---|---|---|---|
| AFG2021 | CH1 | Trigger Out | `1.1.9` |

The [generator tools](guide/generator.md#using-the-generator) use USBTMC. The driver reads the firmware version after `FV:` in the identity reply. Other firmware on this model gets the untested notice. Beamfind checks the configured signal at the [declared load](guide/bench-file.md#generator-wiring-and-limits). It reads the generator's own voltage limits but does not set them. External modulation and the external add input are unavailable through Beamfind.

- **CH1** has a [service timer](guide/generator.md#the-generator-timer). A lost USB link can leave CH1 on past the deadline. Know the [panel stop action](guide/generator.md#read-this-first).
- **Trigger Out** can drive 0 to 3.5 V even with CH1 off. Its pulses stop in DC mode. Neither `afg_output_off` nor `bench_safe` switches it off.
- **Waveform files.** Pass the absolute path on the machine running Beamfind as `file` to `afg_arb_load`. Use UTF-8 text or CSV (up to 4 MiB) with 2 to 131,072 sample codes, one whole number from 0 to 16382 per line. Each line may start with a numeric index or time followed by a comma, spaces or tabs. Use the same number of columns throughout. A header must contain a word. Numbers alone are data. Since pandas labels an unnamed column `0`, name the column or pass `header=False`.

### Tektronix AFG3021B (`tek_afg3000` driver)

| Model | Switchable output | Fixed output | Driven | Bench-checked firmware |
|---|---|---|---|---|
| AFG3021B | CH1 | Trigger Out | Yes, from its manuals | — |
| AFG3011, AFG3101, AFG3251, AFG3011C, AFG3021C, AFG3051C, AFG3101C, AFG3251C | CH1 | not listed here | No | — |
| AFG3022B, AFG3102, AFG3252, AFG3022C, AFG3052C, AFG3102C, AFG3252C | CH1, CH2 | not listed here | No | — |

**Nobody has tried this driver on a real AFG3021B.** It was written from Tektronix's manuals, so [stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold for it: it needs `unconfirmed = true` in its bench-file entry, and you approve every turn-on. It works like the AFG2021's, with [these differences](guide/generator.md#the-afg3021b). To help get it confirmed, run the [generator sheet](bench-sheets/generator.md).

- **Its USB ID and its name are inferred.** The ID, `0699:0346`, comes from other projects. One page gives it to an AFG3102, which Beamfind would refuse by its name. The manual says that the reply to `*IDN?` has `AFG3021`. If yours does, Beamfind refuses it too and shows the line that we need.
- **The other AFG3000 models** are only known by name. Their USB IDs aren't in Tektronix's manuals, so `bench_scan` can't tell which one it is. Send its `support_request` with the model from the front panel.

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
- **Network instruments:** VXI-11 works now for one meter behind a GPIB adapter. More follow before 1.0. Plain TCP sockets come later. Beamfind has no GPIB support of its own.
