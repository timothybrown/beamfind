# Supported instruments

Beamfind drives instruments by class, then by model family. Each family below has one driver, named by the `driver` key in the bench file.

- **Bench-checked** means a person ran that model and firmware on a real bench with Beamfind. Every other listed combination is accepted, but each connection's first result, `bench_status` and the instrument's status show an untested notice until someone reports it working.
- **To report a model,** working or not, use **Works on my model** or **Bug report** on the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose). Blank serial numbers in anything you share.
- **For a model missing from this list**, choose [Please support this instrument](https://github.com/timothybrown/beamfind/issues/new?template=please-support.yml). Use `bench_scan` to list connected USB instruments without sending them anything. Copy just the USB vendor and product IDs and the manufacturer and product names. Remove all serial numbers.
- **To add a family,** see [DRIVERS.md](DRIVERS.md).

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

If your supply is running an untested combination, run the [bench probe](DEVELOPMENT.md#trying-a-change-on-the-bench) first, with the outputs off. Use **Works on my model** or **Bug report** on the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose). Share the probe report with serials blanked and your home directory shown as `~`. The probe does both by default.

The 2220's USB product ID is still unconfirmed on hardware. If Beamfind can't find your 2220, include its `idProduct` from `/sys/bus/usb/devices/` in your bug report.

- **Independent, series and parallel outputs.** Beamfind can [combine CH1 and CH2](README.md#series-and-parallel). In track mode it can turn outputs off and leave the mode.
- **Also refused for now:** triggered levels (`*TRG`, `TRIGger` and the triggered setpoints), recalling a saved setup (`*RCL`), `*RST`, changing the power-on setup, the self-test, remote key presses and front-panel lockout, and `OUTPut:PON`.

## Oscilloscopes

### Tektronix MSO/DPO2000 and 2000B (`tek_mso2000` driver)

The `tek_mso2000` driver uses USBTMC. The [scope tools](README.md#using-the-scope) support the analog channels on these 18 models (Tektronix *MSO2000B and DPO2000B Series Programmer Manual*, 077-0738-00, Table 1-2, p. 1-4). MSO digital channels aren't supported yet.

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

## Meters

### Fluke 45 family (`fluke45` driver)

All three use RS-232 over a USB-serial cable. Set `driver` to `"dmm4020"`, `"fluke8808a"` or `"fluke45"` in the bench file. All three names load the same driver. Beamfind selects the command profile from the meter's `*IDN?` reply.

| Meter | Profile | Bench-checked firmware |
|---|---|---|
| Tektronix DMM4020 | `dmm4020` | `2.5 D2.0` |
| Fluke 8808A | `dmm4020` | — |
| Fluke 45 | `fluke45` | — |

Other DMM4020 firmware gets the standard untested notice, as do all 8808A and Fluke 45 versions. Look for it on the first result of a connection, `bench_status` and `meter_status`. A meter answering as `FLUKE, 45` also gets the `fluke45` profile in emulation (Fluke 45 *Users Manual*, p. C-3, for the identity format). The notice warns that the emulator's range numbering may differ from the Fluke 45 table (p. 5-25). Testing the DMM4020 in that mode doesn't verify a physical Fluke 45.

**Limits of the [meter tools](README.md#using-the-meter)**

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

The [generator tools](README.md#using-the-generator) use USBTMC. The driver reads the firmware version after `FV:` in the identity reply. Other firmware on this model gets the untested notice. Beamfind checks the configured signal at the [declared load](README.md#generator-wiring-and-limits). It reads the generator's own voltage limits but does not set them. External modulation and the external add input are unavailable through Beamfind.

- **CH1** has a [service timer](README.md#the-generator-timer). A lost USB link can leave CH1 on past the deadline. Know the [panel stop action](README.md#read-this-first).
- **Trigger Out** can drive 0 to 3.5 V even with CH1 off. Its pulses stop in DC mode. Neither `afg_output_off` nor `bench_safe` switches it off.
- **Waveform files.** Pass the absolute path on the machine running Beamfind as `file` to `afg_arb_load`. Use UTF-8 text or CSV (up to 4 MiB) with 2 to 131,072 sample codes, one whole number from 0 to 16382 per line. Each line may start with a numeric index or time followed by a comma, spaces or tabs. Use the same number of columns throughout. A header must contain a word. Numbers alone are data. Since pandas labels an unnamed column `0`, name the column or pass `header=False`.
