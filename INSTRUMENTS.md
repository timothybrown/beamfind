# Supported instruments

Beamfind drives instruments by class, then by model family. Each family below has one driver, named by the `driver` key in the bench file.

- **Bench-checked** means a person ran that model and firmware on a real bench with Beamfind. Every other listed combination is accepted, but each connection's first result, `bench_status` and the unit's status show an untested notice until someone reports it working.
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

Every model and firmware combination outside the one checked on the bench gets the untested notice. For example:

> Not yet checked on a bench: Beamfind's Keithley 2220/2230 driver has been checked only with a 2230-30-1 on firmware 1.15-1.03; this unit is model 2230G-30-1 on firmware 1.16-1.04. It should work, but watch the first outputs you turn on. If it works, or if you hit a bug, please say so at github.com/timothybrown/beamfind/issues.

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

Beamfind accepts other firmware on these models. For any combination outside the one checked on the bench, `scope_status`, `bench_status` and the first tool result on each scope connection carry a notice like this one.

> Not yet checked on a bench: Beamfind's Tek MSO/DPO2000 driver has been checked only with an MSO2024B on firmware v1.56; this unit is model DPO2002B on firmware v1.56. The family shares one command set, so it should work; if the scope doesn't answer a query, Beamfind quarantines it and tries to recover it. If it works, or if you hit a bug, please say so at github.com/timothybrown/beamfind/issues.

On the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose), choose **Works on my model** or **Bug report**. Paste the `model` and `firmware` lines from `scope_status`, blank any serial numbers and describe what you tried.

## Planned

No dates; see the [roadmap](README.md#tested-setup-and-roadmap).

- **Meters:** the Tektronix DMM4020 and the Fluke 8808A it's based on, over serial.
- **Function generators:** the Tektronix AFG2021.
