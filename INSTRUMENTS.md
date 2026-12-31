# Supported instruments

Beamfind drives instruments by class, then by model family. Each family below has one driver, named by the `driver` key in the bench file.

- **Bench-checked** means a person ran that model and firmware on a real bench with Beamfind. It doesn't get the untested notice. Every other listed combination is accepted, but each connection's first result, `bench_status` and the instrument's status show an untested notice until someone reports it working.
- **"Not tested yet"** means that we wrote the driver from the maker's manual, its turn-off included, and nobody has tried it on a real one. Claude adds such an instrument with you, and asks whether you accept that (`unconfirmed = true` in the bench file). [Stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold until somebody has confirmed the model and its firmware. To help with that, run its bench sheet with Claude.
- **"A GPIB adapter"** means one on your network that speaks VXI-11 and answers `*IDN?` itself ([how to add one](guide/bench-file.md#an-instrument-behind-a-network-adapter)). The HP 34401A and the HP 3488A can also be behind [an AR488](guide/bench-file.md#an-instrument-behind-an-ar488), and these two and the TDS 540C, 754C and 784C behind [a UsbGpib](guide/bench-file.md#an-instrument-behind-a-usbgpib). We've tried the AR488 with the HP 3488A, on one Arduino Uno. The AR488 with the HP 34401A, <!-- untested: ar488-switch --> and the UsbGpib with all of them, are **not tested yet**. <!-- untested: usbgpib-instruments -->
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

If your supply is running an untested combination, run the [bench probe](DEVELOPMENT.md#clocks-and-other-tools) first, with the outputs off. The supply has to be in your bench file, and the Beamfind service stopped. The probe blanks serial numbers and your home directory in its report.

The 2220's USB product ID is still unconfirmed on hardware. If Beamfind can't find your 2220, include its `idProduct` from `/sys/bus/usb/devices/` in your bug report. <!-- untested: keithley-2220-usb-id -->

- **Independent, series and parallel outputs.** Beamfind can [combine CH1 and CH2](guide/supply.md#series-and-parallel). In track mode it can turn outputs off and leave the mode.
- **Also refused for now:** triggered levels (`*TRG`, `TRIGger` and the triggered setpoints), recalling a saved setup (`*RCL`), `*RST`, changing the power-on setup, the self-test, remote key presses and front-panel lockout, and `OUTPut:PON`.

### Rigol DP800 (`rigol_dp800` driver)

**Not tested yet.** [Its page](guide/rigol-dp800.md), and its [bench sheet](bench-sheets/rigol-dp800.md). It takes a USB cable to the supply's USB DEVICE port. The supply's own network port works too, but it's known to hang, so [use USB if you can](guide/rigol-dp800.md#over-your-network).

| Model | CH1 | CH2 | CH3 | Commands | Bench-checked firmware |
|---|---|---|---|---|---|
| `DP832`, `DP832A` | 30 V, 3 A | 30 V, 3 A | 5 V, 3 A | From its manual | — |
| `DP822`, `DP822A` | 20 V, 5 A | 5 V, 16 A | — | From its manual | — |
| `DP821`, `DP821A` | 60 V, 1 A | 8 V, 10 A | — | From its manual | — |

The ratings come from Rigol's *DP800 Programming Guide* (PGH03109-1110, p. III).

- **The DP831, DP813 and DP811 aren't supported,** with or without an A. Beamfind recognises them and refuses to add them. The DP831 has a negative output, and the other two have one output with two ranges.
- **Not supported:** tracking, on/off sync, the supply's own timer and delayer, triggers, and recalling saved settings. Beamfind changes no output that one of them could move.

### HP and Agilent 66xx (`hp66xx` driver)

**Not tested yet.** [Its page](guide/hp66xx.md) says what to watch with a battery, too. [Bench sheet](bench-sheets/hp66xx.md). It connects through a GPIB adapter.

| Model | Output | Commands | Bench-checked firmware |
|---|---|---|---|
| `6631B`, `6632B`, `6633B`, `6634B` | 8 V 10 A, 20 V 5 A, 50 V 2 A, 100 V 1 A | From its manual | — |
| `66332A` | 20 V, 5 A | From its manual | — |
| `6611C`, `6612C`, `6613C`, `6614C` | 8 V 5 A, 20 V 2 A, 50 V 1 A, 100 V 0.5 A | From its manual | — |

The ratings come from the user's guides 5962-8196 and 5962-8194 (both p. 49). Under the Address key, `LANG` has to say `SCPI`. **Not supported:** the 66312A, the older 6632A to 6634A, the 664xA and 665xA, and the serial port of any of them.


### HP E3631A (`hp_e3631a` driver)

**Not tested yet.** [Its page](guide/hp-e3631a.md) says why to switch it off and on once at setup, and what never to connect. [Bench sheet](bench-sheets/hp-e3631a.md). It connects by RS-232 through a USB-serial cable, or through a GPIB adapter.

| Output | Volts | Amps | Steps |
|---|---|---|---|
| `P6V` | 0 to 6 V | 5 A | 0.5 mV, 0.5 mA |
| `P25V` | 0 to 25 V | 1 A | 1.5 mV, 0.1 mA |
| `N25V` | 0 to -25 V, given without the minus sign | 1 A | 1.5 mV, 0.1 mA |

The ratings and steps come from its User's Guide, E3631-90002 (pp. 186 and 187), <!-- untested: e3631a-read-back --> and so do its commands. No firmware has been checked on a bench. Beamfind takes one by HP, Agilent or Keysight. <!-- untested: e3631a-maker -->

- **One switch turns all three outputs on and off.** A turn-on has to name all three, and any stop turns all three off.
- **It has no over-voltage and no over-current shutoff.** Only the current limit protects the circuit.
- **It gives no serial number.** So on a serial cable, only one of the same maker and firmware can be in the bench file.
- **Not supported:** the E3632A, E3633A, E3634A and E3640A to E3649A, 300 and 600 baud, tracking, triggers, and storing or recalling its settings.


### Korad KA (`korad_ka` driver)

**Not tested yet.** [Its page](guide/korad-ka3005p.md) says why to look at its OUT light or a meter after a turn-off. [Bench sheet](bench-sheets/korad-ka3005p.md). It connects by its USB port, or by RS-232 through a USB-serial cable, at 9600 baud.

| Model | Output | Commands | Bench-checked firmware |
|---|---|---|---|
| `KORAD KA3003P`, `TENMA 72-2535` | 30 V, 3 A | From its manual | — |
| `KORAD KA3005P`, `TENMA 72-2540`, `RND 320-KA3005P` | 30 V, 5 A | From its manual | — |
| `KORAD KA6003P`, `TENMA 72-2550` | 60 V, 3 A | From its manual | — |

The ratings come from Korad's KA3000/6000 guide (p. 17) and Tenma's (p. 7). **Not supported:** the KA6002P, KA6005P and KA3005PS, <!-- untested: korad-other-models --> the models with 10 A or more, those with several outputs, and the KD series, whose knob brings the output back after a trip.


### OWON SPE (`owon_spe` driver)

**Not tested yet.** [Its page](guide/owon-spe.md) says why to look at its On/Off key or a meter after a turn-off, and which two things to switch off at its panel first. [Bench sheet](bench-sheets/owon-spe.md). It connects by its USB port, which is a serial port at 115200 baud.

| Model | Output | Commands | Bench-checked firmware |
|---|---|---|---|
| `SPE3051` | 30 V, 5 A, 150 W | From its manual | — |
| `SPE3102` | 30 V, 10 A, 200 W | From its manual | — |
| `SPE3103` | 30 V, 10 A, 300 W | From its manual | — |
| `SPE6053` | 60 V, 5 A, 300 W | From its manual | — |
| `SPE6102` | 60 V, 10 A, 200 W | From its manual | — |
| `SPE6103` | 60 V, 10 A, 300 W | From its manual | — |
| `KIPRIM DC310S` | 30 V, 10 A, 300 W | From OWON's manual | — |

The ratings come from OWON's product page, since its manuals have none, and from Kiprim's manual (p. 15). **The DC310S is an SPE3103 under Kiprim's name,** and two owners found that OWON's commands work on theirs. **Not supported:** the SPE with a LAN port, those with 80 V or 500 W, OWON's SP and SPS, and Kiprim's other supplies. <!-- untested: spe-other-models -->

- **Beamfind can set its two shutoffs,** if the bench file asks for that.

### Siglent SPD3303X (`siglent_spd` driver)

**Not tested yet.** [Its page](guide/siglent-spd3303x.md) says why to look at its lights or a meter after a turn-off, and what to watch with a battery. [Bench sheet](bench-sheets/siglent-spd3303x.md). It connects over USB, not by its network port.

| Model | CH1 and CH2 (each) | CH3 | USB ID | Bench-checked firmware |
|---|---|---|---|---|
| `SPD3303X`, `SPD3303X-E` | 32 V, 3.2 A | 2.5, 3.3 or 5 V, 3.2 A | `f4ec:1430` or `0483:7540` <!-- untested: spd-usb-ids --> | — |

The ratings come from Siglent's quick start (EN_02A, pp. 12 and 13). **Not supported:** series and parallel, the supply's own timer, and the SPD3303C and the RS PRO and Teledyne LeCroy supplies that look the same.

- **CH3 can't be read.** Beamfind never turns it on. A stop of CH1 and CH2 turns it off too.

### Siglent SPD1305X and SPD1168X (`siglent_spd1000x` driver)

**Not tested yet.** [Its page](guide/siglent-spd1000x.md) says why to look at its light or a meter after a turn-off, and what 4-wire sense asks for. [Bench sheet](bench-sheets/siglent-spd1000x.md). It connects over USB, not by its network port.

| Model | CH1 | USB ID | Bench-checked firmware |
|---|---|---|---|
| `SPD1305X` | 30 V, 5 A | `f4ec:1410` <!-- untested: spd1000x-usb-id --> | — |
| `SPD1168X` | 16 V, 8 A | The same | — |

The ratings come from Siglent's user manual (UM0501X-E03B, p. 16). **Not supported:** the supply's own timer and shutoffs, and Teledyne LeCroy's supplies that look the same.

## Oscilloscopes

### Tektronix MSO/DPO2000 and 2000B (`tek_mso2000` driver)

The `tek_mso2000` driver uses USBTMC, or VXI-11 [over your network](guide/scope.md#over-your-network) with Tektronix's DPO2CONN module, which nobody has tried yet. <!-- untested: mso2000-network --> The [scope tools](guide/scope.md#using-the-scope) support the analog channels on these 18 models (Tektronix *MSO2000B and DPO2000B Series Programmer Manual*, 077-0738-00, Table 1-2, p. 1-4), and the [digital lines](#digital-lines-on-the-mso-models) on the MSO models.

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

#### Digital lines on the MSO models

The nine MSO models have sixteen digital lines, `D0` to `D15`, on the P6316 probe. The DPO models have none, and Beamfind refuses a line on them. Beamfind's own digital captures ran on an MSO2024B with firmware v1.56 ([what the bench has shown](#what-the-bench-has-shown)).

The scope guide says how to [use the lines](guide/scope.md#digital-lines), [read the record's files](guide/scope.md#the-digital-records-files) and [decode GPIB from a record](guide/scope.md#decoding-gpib-from-a-digital-record).

#### What isn't supported yet

Beamfind can't trigger on a bus, or on setup-and-hold, pulse width or runts on a digital line. A pattern or state trigger takes digital lines only, needs all its conditions to hold at once, and a pattern can't wait for a match that lasts an exact time. Beamfind doesn't save the analog channels' logic states or read the scope's own bus decoding. `"digital"` needs at least one line on.

#### What the bench has shown

On an MSO2024B with firmware v1.56 these worked: line, label and threshold settings, edge triggers on D0 and D8, pattern and state triggers, digital records of 125,000 and 1,250,000 samples, and restoring a setup with a state trigger. One GPIB conversation, decoded from all sixteen lines, matched what was sent and received.

**The scope guide has [the details and the surprises](guide/scope.md#what-the-bench-has-shown),** such as when a Single leaves no recording, how a restore can cut an offset short, and the one time the scope hung.

### Tektronix TDS 540C, 754C and 784C (`tek_tds` driver)

| Model | Analog channels | Bandwidth | Connects by | Bench-checked firmware |
|---|---:|---:|---|---|
| `TDS 540C` | 4 | 500 MHz | A GPIB adapter | — |
| `TDS 754C` | 4 | 500 MHz | The same | — |
| `TDS 784C` | 4 | 1 GHz | The same | v5.0e |

**Tried on one TDS 784C,** a 754C that was upgraded to a 784C, with firmware v5.0e (2026-12-25): settings, recordings, screenshots and setups, and an input at 50 Ω (2026-12-26), but not Force Trig at the panel. A TDS 540C and an ordinary 754C are not tested yet. [Its page](guide/tek-tds.md) says what's different from the MSO2000, and the [bench sheet](bench-sheets/scope-tds.md) would confirm another one.

- **The TDS 540C is black and white,** so its screenshot comes in another format. Nobody has seen one come through yet. <!-- untested: tek-tds-540c-picture -->
- **An input at 50 Ω takes 5 V rms and no more.** Claude can switch it on, without an approval prompt, and has to give the highest voltage there.
- **Not supported:** recording in InstaVu, FastFrame, Hi Res, Envelope or Peak Detect, any trigger but edge in `scope_configure`, and every other TDS model. <!-- untested: tek-tds-other-models -->

### Tektronix TDS1000B to TBS1000B (`tek_tds2000` driver)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `TDS 1001B` | 2 | 40 MHz | `0699:0362` | — |
| `TDS 1002B` | 2 | 60 MHz | `0699:0363` | — |
| `TDS 1012B` | 2 | 100 MHz | Not known | — |
| `TDS 2002B` | 2 | 60 MHz | Not known | — |
| `TDS 2004B` | 4 | 60 MHz | `0699:0365` | — |
| `TDS 2012B` | 2 | 100 MHz | Not known | — |
| `TDS 2014B` | 4 | 100 MHz | `0699:0368` | — |
| `TDS 2022B` | 2 | 200 MHz | `0699:0369` | — |
| `TDS 2024B` | 4 | 200 MHz | `0699:036a` | — |
| `TDS 1001C-EDU` | 2 | 40 MHz | `0699:03aa` | — |
| `TDS 1002C-EDU` | 2 | 60 MHz | Not known | — |
| `TDS 1012C-EDU` | 2 | 100 MHz | Not known | — |
| `TDS 2001C` | 2 | 50 MHz | Not known | — |
| `TDS 2002C` | 2 | 70 MHz | Not known | — |
| `TDS 2004C` | 4 | 70 MHz | Not known | — |
| `TDS 2012C` | 2 | 100 MHz | Not known | — |
| `TDS 2014C` | 4 | 100 MHz | Not known | — |
| `TDS 2022C` | 2 | 200 MHz | Not known | — |
| `TDS 2024C` | 4 | 200 MHz | `0699:03a6` | — |
| `TBS 1022` | 2 | 25 MHz | Not known | — |
| `TBS 1042` | 2 | 40 MHz | Not known | — |
| `TBS 1062` | 2 | 60 MHz | Not known | — |
| `TBS 1064` | 4 | 60 MHz | Not known | — |
| `TBS 1102` | 2 | 100 MHz | Not known | — |
| `TBS 1104` | 4 | 100 MHz | Not known | — |
| `TBS 1152` | 2 | 150 MHz | Not known | — |
| `TBS 1154` | 4 | 150 MHz | Not known | — |
| `TBS 1052B` and `TBS 1052B-EDU` | 2 | 50 MHz | `0699:0368` | — |
| `TBS 1072B` and `TBS 1072B-EDU` | 2 | 70 MHz | `0699:0368` | — |
| `TBS 1102B` and `TBS 1102B-EDU` | 2 | 100 MHz | `0699:0368` | — |
| `TBS 1152B` and `TBS 1152B-EDU` | 2 | 150 MHz | `0699:0368` | — |
| `TBS 1202B` and `TBS 1202B-EDU` | 2 | 200 MHz | `0699:0368` | — |

**Not tested yet.** [Its page](guide/tek-tds2000.md) says what's different from the MSO2000. [Bench sheet](bench-sheets/scope-tds2000.md).

- **The USB IDs come from programs that people have published,** since Tektronix's manuals leave them out. A scope with an ID that isn't in this list isn't found. [Tell us yours](guide/tek-tds2000.md#which-scopes). <!-- untested: tds2000-usb-ids -->
- **Not supported:** recording in Peak Detect, math and FFT, any trigger but edge in `scope_configure`, and the scopes without USB: the TDS1000 and TDS2000 without a letter, the TDS200 and the TPS2000.

### Rigol DS1000Z and DS1000Z-E (`rigol_ds1000z` and `rigol_ds1000z_s` drivers)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `DS1054Z` | 4 | 50 MHz | `1ab1:04ce` | — |
| `DS1104Z` | 4 | 100 MHz | The same | — |
| `DS1074Z Plus` | 4 | 70 MHz | The same | — |
| `DS1104Z Plus` | 4 | 100 MHz | The same | — |
| `DS1202Z-E` | 2 | 200 MHz | `1ab1:0517` | — |
| `DS1102Z-E` | 2 | 100 MHz | The same | — |
| `DS1074Z-S Plus` | 4 | 70 MHz | `1ab1:04ce` | — |
| `DS1104Z-S Plus` | 4 | 100 MHz | The same | — |

**Not tested yet.** [Its page](guide/rigol-ds1000z.md), and its [bench sheet](bench-sheets/scope-ds1000z.md). It connects over USB or its own network port. <!-- untested: ds1000z-network -->

- **It reads the settings, sets them, takes screenshots and saves the points on the screen.** New recordings are [a best guess](guide/rigol-ds1000z.md#is-a-recording-really-new): the scope can't say whether one is new.
- **An S model's own generator** is read and switched off, by `bench_safe` too, and never turned on. [More](guide/rigol-ds1000z.md#the-s-models-own-generator). These two have the `rigol_ds1000z_s` driver. <!-- untested: ds1000z-generator -->
- **Not supported:** the MSO1000Z and its digital channels, and the scope's whole memory. <!-- untested: ds1000z-screen-only -->

### Rigol DHO800 and DHO900 (`rigol_dho800` and `rigol_dho800_s` drivers)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `DHO802`, `DHO804` | 2, 4 | 70 MHz | `1ab1:044d` | — |
| `DHO812`, `DHO814` | 2, 4 | 100 MHz | The same | — |
| `DHO824` | 4 | 200 MHz | The same | — |
| `DHO914`, `DHO914S` | 4 | 125 MHz | The same | — |
| `DHO924`, `DHO924S` | 4 | 250 MHz | The same | — |

**Not tested yet.** [Its page](guide/rigol-dho800.md), and its [bench sheet](bench-sheets/scope-dho800.md). It connects over USB or its own network port.

- **It reads the settings, sets them, takes screenshots and saves the points on the screen.** New recordings are [a best guess](guide/rigol-dho800.md#is-a-recording-really-new): the scope can't say whether one is new.
- **An S model's own generator** is read and switched off, by `bench_safe` too, and never turned on. [More](guide/rigol-dho800.md#the-s-models-own-generator). These two have the `rigol_dho800_s` driver. <!-- untested: dho800-generator -->
- **Not supported:** digital lines, and the scope's whole memory. <!-- untested: dho800-screen-only -->

### Rigol MHO900 and MHO98 (`rigol_mho900` and `rigol_mho900_s` drivers)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `MHO934` | 4 | 350 MHz | `1ab1:0452` | — |
| `MHO954` | 4 | 500 MHz | The same | — |
| `MHO984` | 4 | 800 MHz | The same | — |
| `MHO98` | 4 | 1 GHz | The same | — |

**Not tested yet.** [Its page](guide/rigol-mho900.md), and its [bench sheet](bench-sheets/scope-mho900.md). It connects over USB or its own network port. <!-- untested: mho900-usb-id -->

- **It reads the settings, sets them, takes screenshots and saves the points on the screen.** New recordings are [a best guess](guide/rigol-dho800.md#is-a-recording-really-new): the scope can't say whether one is new.
- **An MHO98 has a generator, and on the others it's an option,** and [you say whether it's there](guide/rigol-mho900.md#first-does-it-have-a-generator). With the `rigol_mho900_s` driver it's read and switched off, by `bench_safe` too, and never turned on. <!-- untested: mho900-no-generator-option -->
- **Not supported:** digital lines, the scope's whole memory, and switching an input to 50 Ω.

### Rigol MSO5000 (`rigol_mso5000` and `rigol_mso5000_s` drivers)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `MSO5072`, `MSO5074` | 2, 4 | 70 MHz | `1ab1:0515` | — |
| `MSO5102`, `MSO5104` | 2, 4 | 100 MHz | The same | — |
| `MSO5204` | 4 | 200 MHz | The same | — |
| `MSO5354` | 4 | 350 MHz | The same | — |

**Not tested yet.** [Its page](guide/rigol-mso5000.md), and its [bench sheet](bench-sheets/scope-mso5000.md). It connects over USB or its own network port.

- **It reads the settings, sets them, takes screenshots and saves the points on the screen.** New recordings are [a best guess](guide/rigol-dho800.md#is-a-recording-really-new): the scope can't say whether one is new.
- **Its generator is an option,** and [you say whether it's there](guide/rigol-mso5000.md#first-does-it-have-a-generator). With the `rigol_mso5000_s` driver it's read and switched off, by `bench_safe` too, and never turned on. <!-- untested: mso5000-no-generator-option -->
- **Not supported:** digital lines, and the scope's whole memory.

### Siglent SDS800X HD, SDS1000X HD, SDS2000X HD and SDS2000X Plus (`siglent_sds` driver)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `SDS802X HD`, `SDS804X HD` | 2, 4 | 70 MHz | `f4ec:1017` | — |
| `SDS812X HD`, `SDS814X HD` | 2, 4 | 100 MHz | The same | — |
| `SDS822X HD`, `SDS824X HD` | 2, 4 | 200 MHz | The same | — |
| `SDS1072X HD`, `SDS1074X HD` | 2, 4 | 70 MHz | Not known | — |
| `SDS1102X HD`, `SDS1104X HD` | 2, 4 | 100 MHz | Not known | — |
| `SDS1202X HD`, `SDS1204X HD` | 2, 4 | 200 MHz | Not known | — |
| `SDS2104X HD`, `SDS2204X HD`, `SDS2354X HD` | 4 | 100, 200, 350 MHz | Not known | — |
| `SDS2102X Plus`, `SDS2104X Plus` | 2, 4 | 100 MHz | `f4ec:1011` | — |
| `SDS2204X Plus`, `SDS2354X Plus`, `SDS2504X Plus` | 4 | 200, 350, 500 MHz | The same | — |

**Not tested yet.** [Its page](guide/siglent-sds800x-hd.md) has the firmware that each needs, and its [bench sheet](bench-sheets/scope-sds800xhd.md). It connects over USB or its own network port.

- **It reads the settings, sets them, takes screenshots and saves the scope's own points,** 1,250,000 at most. New recordings are [a best guess](guide/siglent-sds800x-hd.md#is-a-recording-really-new): the scope can't say whether one is new.
- **50 Ω inputs** on all but the SDS800X HD. Claude has to give the highest voltage at the input, and more than 5 V is refused.
- **Not supported:** digital lines, and the generator of a 2000X, which Beamfind and `bench_safe` don't switch off.

### Siglent SDS1104X-E, SDS1204X-E, SDS1202X-E and SDS1104X-U (`siglent_sds1000xe` driver)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `SDS1104X-E` | 4 | 100 MHz | `f4ec:ee38` | — |
| `SDS1204X-E` | 4 | 200 MHz | The same | — |
| `SDS1202X-E` | 2 | 200 MHz | By its network port only | — |
| `SDS1104X-U` | 4 | 100 MHz | `f4ec:1012` | — |

**Not tested yet.** [Its page](guide/siglent-sds1000x-e.md), and its [bench sheet](bench-sheets/scope-sds1000xe.md). The four-channel ones connect over USB or their own network port.

- **It reads the settings, sets them, takes screenshots and saves the scope's own points,** 1,250,000 at most. New recordings are [a best guess](guide/siglent-sds1000x-e.md#is-a-recording-really-new): Beamfind can't ask the scope whether one is new.
- **Its times aren't sure when the trigger isn't in the middle of the screen,** and each result says so.
- **Not supported:** the SDS2000X-E, digital lines, and Siglent's generator module, which Beamfind and `bench_safe` don't switch off.

### Keysight InfiniiVision 2000 X, 3000 X and 3000T (`keysight_infiniivision` and `keysight_infiniivision_s` drivers)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `DSO-X 2002A`, `MSO-X 2002A` | 2 | 70 MHz | See below | — |
| `DSO-X 2004A`, `MSO-X 2004A` | 4 | 70 MHz | See below | — |
| `DSO-X 2012A`, `MSO-X 2012A` | 2 | 100 MHz | See below | — |
| `DSO-X 2014A`, `MSO-X 2014A` | 4 | 100 MHz | See below | — |
| `DSO-X 2022A`, `MSO-X 2022A` | 2 | 200 MHz | See below | — |
| `DSO-X 2024A`, `MSO-X 2024A` | 4 | 200 MHz | See below | — |
| `DSO-X 3012A`, `MSO-X 3012A` | 2 | 100 MHz | See below | — |
| `DSO-X 3014A`, `MSO-X 3014A` | 4 | 100 MHz | See below | — |
| `DSO-X 3024A`, `MSO-X 3024A` | 4 | 200 MHz | See below | — |
| `DSO-X 3032A`, `MSO-X 3032A` | 2 | 350 MHz | See below | — |
| `DSO-X 3034A`, `MSO-X 3034A` | 4 | 350 MHz | See below | — |
| `DSO-X 3052A`, `MSO-X 3052A` | 2 | 500 MHz | See below | — |
| `DSO-X 3054A`, `MSO-X 3054A` | 4 | 500 MHz | See below | — |
| `DSO-X 3102A`, `MSO-X 3102A` | 2 | 1 GHz | See below | — |
| `DSO-X 3104A`, `MSO-X 3104A` | 4 | 1 GHz | See below | — |
| `DSO-X 3012T`, `MSO-X 3012T` | 2 | 100 MHz | See below | — |
| `DSO-X 3014T`, `MSO-X 3014T` | 4 | 100 MHz | See below | — |
| `DSO-X 3022T`, `MSO-X 3022T` | 2 | 200 MHz | See below | — |
| `DSO-X 3024T`, `MSO-X 3024T` | 4 | 200 MHz | See below | — |
| `DSO-X 3032T`, `MSO-X 3032T` | 2 | 350 MHz | See below | — |
| `DSO-X 3034T`, `MSO-X 3034T` | 4 | 350 MHz | See below | — |
| `DSO-X 3052T`, `MSO-X 3052T` | 2 | 500 MHz | See below | — |
| `DSO-X 3054T`, `MSO-X 3054T` | 4 | 500 MHz | See below | — |
| `DSO-X 3102T`, `MSO-X 3102T` | 2 | 1 GHz | See below | — |
| `DSO-X 3104T`, `MSO-X 3104T` | 4 | 1 GHz | See below | — |

**Not tested yet.** [Its page](guide/keysight-infiniivision.md), and its [bench sheet](bench-sheets/scope-infiniivision.md). They connect over USB, or over the network with their LAN/VGA module. The USB IDs that we know are `0957:1796` (DSO-X 2024A), `0957:179a` (DSO-X 2004A), `0957:1797`, `0957:1799`, `0957:179b`, `0957:17a6`, `2a8d:1764` and `2a8d:1766`. <!-- untested: infiniivision-usb-ids -->

- **It reads the settings, sets them, takes screenshots and saves the scope's own points,** up to 4 million a channel. The scope [can show that a recording is new](guide/keysight-infiniivision.md#is-a-recording-really-new), if a real one does what its guide says.
- **50 Ω inputs** on the 3000 X and 3000T. Claude has to give the highest voltage at the input, and more than 5 V is refused.
- **The built-in generator is an option.** With it the driver ends in `_s`, and Beamfind reads the output and switches it off, but never turns it on.
- **Not supported:** the digital lines of an MSO.

### Tektronix 2445B, 2455B, 2465B and 2467B (`tek_2400` driver)

| Model | Analog channels | Bandwidth | Connects by | Bench-checked firmware |
|---|---:|---:|---|---|
| `2445B` | 4 | 150 MHz | Option 10, and a GPIB adapter | — |
| `2455B` | 4 | 250 MHz | The same | — |
| `2465B` | 4 | 400 MHz | The same | SYS:FV10 BB:FV02 GPIB:FV04 |
| `2467B` | 4 | 400 MHz | The same | — |

**Tried on one 2465B** with firmware SYS:FV10 BB:FV02 GPIB:FV04 (2026-12-26): settings, cursors, the 50 Ω input, the counter, its own measurements and setups. A 2445B, 2455B and 2467B are not tested yet. [Its page](guide/tek-2465b.md) says what to look out for, and the [bench sheet](bench-sheets/scope-2465b.md) would confirm another one.

- **These are analog scopes, with no recording and no screenshot.** Beamfind reads and sets them, reads and places cursors, and has the scope make its own measurements.
- **An input at 50 Ω takes 5 V rms and no more.** Claude can switch it on, without an approval prompt, and has to give the highest voltage there.
- **Not supported:** the 2445, 2465, 2445A to 2467, and a scope without Option 10.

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

- A meter has no output limits, output timer or output-off tool. `bench_safe` skips it. Resistance, continuity and diode tests inject current. A lead in a current jack shorts what it touches, and a change into, within or out of current [can open the circuit](guide/meter.md#measure-current). Beamfind asks for no approval. Never wire both current jacks.
- Only on `dmm4020` does a reading in current show whether the lead is in the 10 A jack. On `fluke45` autorange looks at both inputs, and a fixed range picks one (Fluke 45 *Users Manual*, p. 2-5).
- Only `dmm4020` offers wire selection for resistance. Status reports the wire mode last sent, and the secondary range is available only on this profile. <!-- untested: fluke45-two-queries --> `DIODE2` is specific to `fluke45` (p. 5-22).
- Set trigger types 1 to 3 only. Types 4 and 5 allow `latest` reads only. Disable print-only mode at the panel before use. No tool saves or recalls a meter setup, resets the meter or runs its self-test.

### Keysight 34460A, 34461A, 34465A and 34470A (`keysight34461a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| Keysight or Agilent 34461A | USB, ID `2a8d:1301`, or its own network port (VXI-11) | Volts, amps, ohms, frequency, continuity and diodes, from its manual | — |
| Keysight or Agilent 34460A | USB, ID `2a8d:1601`, or its network port, which is an option | The same, with current up to 3 A | — |
| 34465A | USB, ID `2a8d:0101`, or its own network port | The same as the 34461A, and capacitance once it's chosen at the panel | — |
| 34470A | Its own network port. We don't know its USB ID yet | The same as the 34465A | — |

**Not tested yet.** [Its part of the guide](guide/meter.md#the-keysight-34461a), and its [bench sheet](bench-sheets/meter34461a.md).

- **Current:** up to 3 A or 10 A, by the jack. A 34460A has only the 3 A one. The range picks the jack, and autorange takes the one in the bench file. A change in current can open the circuit there, and the result says so. <!-- untested: k34461a-current -->
- **The USB IDs are inferred.** The manual gives none. Several projects on GitHub use the 34461A's, and the other two are from one owner's report each. An older Agilent 34461A probably has `0957:1a07`, which Beamfind names in `bench_scan` and doesn't use. <!-- untested: k34461a-usb-id -->
- **A meter that calls itself a 34401A, 34410A or 34411A is refused.** These four can be set to do so. Choose the meter's own number as its SCPI ID at its panel.
- **Each measurement gives a 3.3 V pulse at the rear VM Comp connector.** No command stops that.

### Siglent SDM3045X, SDM3055, SDM3065X, SDM4055A and SDM4065A (`siglent_sdm` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| `SDM3045X` | Its own network port (VXI-11), or USB if its ID is one of those below | Volts, amps, ohms, frequency, continuity and diodes, from Siglent's programming guide | — |
| `SDM3055`, `SDM3055-SC` | The same, or USB, ID `f4ec:ee38`, `f4ec:1201` or `f4ec:1206` | The same | — |
| `SDM3065X`, `SDM3065X-SC` | The same, or USB, ID `f4ec:1208` | The same | — |
| `SDM4055A`, `SDM4055A-SC`, `SDM4065A`, `SDM4065A-SC` | Its own network port only, so far. Its USB ID isn't known <!-- untested: sdm-usb-ids --> | The same, with the 10 A range | — |
| `SDM3055X-E`, `SDM3055A`, `SDM4075A` | | No | — |

**Not tested yet.** [Its page](guide/siglent-sdm.md), and its [bench sheet](bench-sheets/meter-sdm.md). We aren't sure yet whether each reading is a new measurement on every firmware, and what the meter does while its second display shows current. <!-- untested: sdm-read-is-new --> <!-- untested: sdm-second-display -->

- **Current:** up to 2 A, or 6 A on an SDM3045X. The 10 A range is chosen at the panel alone, but for the SDM4055A and SDM4065A. A change in current can open the circuit, and the result says so. <!-- untested: sdm-current -->
- **Keep the second display (Dual) off.** Beamfind can't see it. <!-- untested: sdm-second-display -->
- **Its display stands still after any call, so it can show an old value.** Only the Shift key gives the panel back. An SDM4055A or SDM4065A gets it back after each call. <!-- untested: sdm-panel-stays -->
- **The scanner card's channels aren't supported.** While the card is on, Beamfind gives only the meter's status. <!-- untested: sdm-scan-card -->
- **Its USB IDs are from owners,** and an SDM3045X or a newer SDM3055 may have another one. What an SDM4055A or SDM4065A calls itself is a guess. <!-- untested: sdm4000-name --> Its network port works for all of them. <!-- untested: sdm-usb-ids -->

### HP 34401A (`hp34401a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 34401A, Agilent's and Keysight's too if it calls itself `HEWLETT-PACKARD` | A GPIB adapter | Volts, amps, ohms, frequency, continuity and diodes, from its manual | — |
| The same over RS-232 | A USB-serial cable, and a null-modem cable that crosses DTR and DSR too | The same | — |

**Not tested yet.** [Its part of the guide](guide/meter.md#the-hp-34401a) has the input's limits, too. [Bench sheet](bench-sheets/meter34401a.md). How to add it [on a serial cable](guide/bench-file.md#an-hp-34401a-on-a-serial-cable).

- **Current:** up to 3 A, on its one amps jack. A change in current can open the circuit there, and the result says so. <!-- untested: hp34401a-current -->
- **Over GPIB its display stands still after any call, so it can show an old value.** Only its LOCAL key gives the panel back. Over RS-232 Beamfind does after each call, but not while a session holds the meter.
- **Never use its RS-232 port if the meter was changed to give pass/fail signals there:** [it can be damaged](guide/meter.md#its-rs-232-port).
- **A 34461A that calls itself a 34401A is refused.** Choose 34461A as its SCPI ID at its panel, and add it with [its own driver](#keysight-34461a-keysight34461a-driver).
- **Each measurement gives a 5 V pulse at the rear VM Comp connector.** No command stops that.

### Fluke 8845A and 8846A, Tektronix DMM4040 and DMM4050 (`fluke8846a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| Fluke 8845A and 8846A, Tektronix DMM4040 and DMM4050 | A USB-serial cable with a null modem, or a GPIB adapter | Volts, amps, ohms, frequency, continuity and diodes, from their manuals. Capacitance and temperature are read if you chose them at the panel | — |

**Not tested yet.** <!-- untested: fluke8846-links --> [Their page](guide/fluke-8846a.md) has the input's limits, too. [Bench sheet](bench-sheets/meter8846a.md).

- **Two amps jacks:** the range chooses which one is measured, so current always needs a range. The 10 A jack is at the front only. The small one is labelled 400 mA, or 100 mA on older meters.
- **Their network port doesn't work with Beamfind yet.** It's a plain socket.
- **Their command set has to be their own,** not the Fluke 45's or the 8842A's. It's set at the panel.
- **While mx+b is on, Beamfind measures nothing,** since it turns each reading into another number.

### Keithley 2000 (`keithley2000` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| Keithley 2000 | A USB-serial cable and a straight cable to its RS-232 port | Volts, amps, ohms, frequency, continuity and diodes, from its manual | — |
| The same over GPIB | A GPIB adapter | The same | — |

**Not tested yet.** [Its page](guide/keithley-2000.md), and its [bench sheet](bench-sheets/meter-2000.md). We aren't sure yet whether a real one knows the command that asks for a new reading. If it doesn't, a reading ends with an error and gives no number. <!-- untested: k2000-fresh -->

- **Current:** up to 3 A, on the AMPS jack at the front. A change in current can open the circuit there, and the result says so. <!-- untested: k2000-current -->
- **A lead in the AMPS jack probably conducts to the front LO in every function.** Take it out before you measure voltage. <!-- untested: k2000-amps-jack -->
- **A fresh reading takes a second or more,** since Beamfind first throws away what's older than the call, also in the meter's filter. <!-- untested: k2000-filter-count -->
- **Over GPIB only the LOCAL key gives the panel back.** Over RS-232 it stays in use.
- **A scanner card's relays are the user's.** During a scan Beamfind gives only the meter's status, and while a channel is closed it doesn't change the function. <!-- untested: k2000-card-partner -->
- **Not supported:** the 2010 and the 2015, and also the 2001, 2002 and 2700.

### HP 3456A (`hp3456a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 3456A | A GPIB adapter | Volts and ohms, from its manual | Tried on one 3456A. It can't report its firmware |

**This driver is written from HP's manual, and one real 3456A has confirmed it** (2026-12-28), through an adapter of our own: DC volts up to 9 V, ohms up to 10 kΩ with two and four wires, the front and the rear terminals, and the panel. Nobody has compared AC volts, more than 12 V or more than 12 kΩ yet. <!-- untested: hp3456a-ac-and-high --> [The guide](guide/meter.md#the-hp-3456a-behind-a-network-adapter) has the two ways to take a reading, and the [bench sheet](bench-sheets/meter3456a.md) tries yours.

### HP 3457A (`hp3457a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 3457A | A GPIB adapter | Volts, ohms, amps, frequency and period, from its manual | — |

**Not tested yet.** [Its part of the guide](guide/meter.md#the-hp-3457a-behind-a-network-adapter), and its [bench sheet](bench-sheets/meter3457a.md).

- **It can't say which function it's in.** So `dmm_measure` always sets one, and `dmm_read` gives numbers without a unit.
- **Save its calibration before you connect it,** with a program made for that. Beamfind never touches it.
- **Not supported:** the channels of a 44491A or 44492A card, math, the meter's own memory and programs, the external trigger, and the digit beyond 6½.

### HP 3478A (`hp3478a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 3478A | A GPIB adapter | Volts, ohms and amps, from its manuals | — |

**Not tested yet.** [Its part of the guide](guide/meter.md#the-hp-3478a-behind-a-network-adapter), and its [bench sheet](bench-sheets/meter3478a.md). We aren't sure yet whether it tells its settings while it waits in hold. If it doesn't, `dmm_measure` ends with an error and gives no number. <!-- untested: hp3478a-b-in-hold -->

- **Every reading has its unit,** since the meter tells its settings. Each says whether it's from the front or the rear terminals, too.
- **Current:** up to 3 A, at the A terminal on the front. That terminal probably conducts to LO in every function, so take a lead out of it before you measure voltage. <!-- untested: hp3478a-a-terminal -->
- **Turn its CAL ENABLE switch off before you connect it.** Beamfind never sends the commands that reach the calibration, so it can't back it up either. <!-- untested: hp3478a-cal-switch -->
- **Any call locks its panel but for LOCAL.** <!-- untested: hp3478a-panel -->
- **Not supported:** extended ohms for more than 30 MΩ, the external trigger, and text on the display.

### Keithley 197 and 175 (`keithley197` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| 197, 197A with the Model 1973 or 1972 interface | A GPIB adapter | Readings in every function, and range, REL and dB in volts and ohms, from its manual | Tried on one 197A. It can't report its firmware |
| 175, 175A with the Model 1753 interface | The same | The same | — |

### Keithley 195 and 195A (`keithley195` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| 195, 195A | A GPIB adapter | Readings in volts, ohms and amps, and function, range, speed, filter and ZERO, from its manual | — |

**Tried on one real 197A so far** (2026-12-27): DC and AC volts, ohms, ranges, REL and dB, through an adapter of our own. In DC and AC amps Beamfind only listened, as it should. So a 197 and a 197A are confirmed. A 175, 195 and 195A are not tested yet. We aren't sure yet whether a 195A's readings are new ones, and whether its keys work while Beamfind uses it. <!-- untested: keithley-first-after-t1 --> <!-- untested: keithley-remote-keys --> [Their page](guide/keithley-197-195.md) says what to look out for, and the [bench sheet](bench-sheets/meter-keithley.md) would confirm them.

- **Current:** up to 2 A on a 195A with the Model 1950 option. A change in current can open the circuit, and the result says so. <!-- untested: keithley195-current --> On a 197 or 175 only the panel can choose it, and its range. <!-- untested: keithley197-amps -->
- **A reading with REL or ZERO on says so,** since the meter doesn't tell the baseline.
- **These meters give no serial number and no firmware,** so one report confirms a model on all of them.
- **Not supported:** the 197's data logger, the 195A's buffer, and the 192, 193, 196 and 199.

## Counters

### HP 5335A (`hp5335a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 5335A with Option 040 | A GPIB adapter | Frequency, period, totals over a gate time and trigger levels, from its manual | Tried on one. It can't report its firmware |
| HP 5335A without Option 040 | The same | Only `counter_read` | — |

**Tried on one 5335A** (2026-12-26): frequency on both inputs, period, totals, trigger levels and 50 Ω. Nobody has tried a count by the MANUAL key. <!-- untested: hp5335a-manual-count --> There are two firmware versions, 1.0 and 1.1. The counter can't say which one it has, so Beamfind treats each as confirmed. [The guide](guide/counter.md) says what may be connected to its inputs, and the [bench sheet](bench-sheets/counter5335a.md) tries the rest.

## Function generators

### Tektronix AFG2021 (`tek_afg` driver)

| Model | Switchable output | Fixed output | Bench-checked firmware |
|---|---|---|---|
| AFG2021 | CH1 | Trigger Out | `1.1.9` |

The [generator tools](guide/generator.md#using-the-generator) use USBTMC or, on one with option GL, VXI-11 [over your network or GPIB](guide/generator.md#over-your-network-or-gpib), which nobody has tried yet. <!-- untested: afg2021-links --> The driver reads the firmware version after `FV:` in the identity reply. Other firmware on this model gets the untested notice. Beamfind checks the configured signal at the [declared load](guide/bench-file.md#generator-wiring-and-limits). It reads the generator's own voltage limits but does not set them. External modulation and the external add input are unavailable through Beamfind.

- **CH1** has a [service timer](guide/generator.md#the-generator-timer). A lost link can leave CH1 on past the deadline. Know the [panel stop action](guide/generator.md#read-this-first).
- **Trigger Out** can drive 0 to 3.5 V even with CH1 off. Its pulses stop in DC mode. Neither `afg_output_off` nor `bench_safe` switches it off.
- **Waveform files:** [what `afg_arb_load` takes](guide/generator.md#waveform-files).

### Tektronix AFG3021B (`tek_afg3000` driver)

| Model | Switchable output | Fixed output | Driven | Bench-checked firmware |
|---|---|---|---|---|
| AFG3021B | CH1 | Trigger Out | Yes, from its manuals | — |
| AFG3011, AFG3101, AFG3251, AFG3011C, AFG3021C, AFG3051C, AFG3101C, AFG3251C | CH1 | not listed here | No | — |
| AFG3022B, AFG3102, AFG3252, AFG3022C, AFG3052C, AFG3102C, AFG3252C | CH1, CH2 | not listed here | No | — |

**Not tested yet.** It works like the AFG2021's, with [these differences](guide/generator.md#the-afg3021b). Its network and GPIB ports are built in. [Generator sheet](bench-sheets/generator.md).

- **Its USB ID and its name are inferred.** The ID, `0699:0346`, comes from other projects. One page gives it to an AFG3102, which Beamfind would refuse by its name. The manual says that the reply to `*IDN?` has `AFG3021`. If yours does, Beamfind refuses it too and shows the line that we need. <!-- untested: afg3000-name-and-id -->
- **The other AFG3000 models** are only known by name. Their USB IDs aren't in Tektronix's manuals, so `bench_scan` can't tell which one it is. Send its `support_request` with the model from the front panel.

### Siglent SDG2000X and SDG1000X (`siglent_sdg` driver)

| Model | Switchable outputs | Sine up to | USB ID | Bench-checked firmware |
|---|---|---:|---|---|
| `SDG2042X`, `SDG2082X`, `SDG2122X` | CH1, CH2 | 40, 80 and 120 MHz | `f4ec:ee38`, `f4ec:1102` or `f4ec:1103` | — |
| `SDG1032X`, `SDG1062X` | CH1, CH2 | 30 and 60 MHz | One of the same | — |

**Not tested yet.** [Its page](guide/siglent-sdg.md) says how to stop it, too. [Bench sheet](bench-sheets/siglent-sdg.md). It connects by its own network port or over USB. We aren't sure yet whether its USB connection holds up, and whether it takes every command that comes close behind another.

- **Both channels,** each with its own limits, approval and [timer](guide/generator.md#the-generator-timer): sine, square, ramp, pulse and DC, with a sweep, bursts or FM. The waveform and the polarity change only while the channel is off, and so does whether one of the three is on.
- **While tracking, a coupling or Wave Combine is on,** Beamfind changes nothing and turns nothing on. A turn-off always goes.
- **Aux In/Out and 10 MHz In/Out on the back** can be live with both outputs off. Neither `gen_output_off` nor `bench_safe` switches them.
- **Its USB IDs are from owners.** Nobody has told us which model has which, so Beamfind goes by the name that the generator gives.
- **Not supported:** modulation other than FM, one of the three that a signal at the back starts or moves, gated and endless bursts, harmonics, noise, stored and your own waveforms, a square's duty cycle, GPIB, and other SDG models such as the SDG800, SDG1000X Plus, SDG6000X and SDG7000A.

### Rigol DG1000Z (`rigol_dg1000z` driver)

| Model | Switchable outputs | Sine up to | USB ID | Bench-checked firmware |
|---|---|---:|---|---|
| `DG1022Z`, `DG1032Z`, `DG1062Z` | CH1, CH2 | 25, 30 and 60 MHz | `1ab1:0642` | — |

**Not tested yet.** [Its page](guide/rigol-dg1000z.md) says how to stop it, too. [Bench sheet](bench-sheets/rigol-dg1000z.md). It connects by its own network port or over USB. We aren't sure yet whether it takes a turn-off right behind a new waveform, and whether one stops an output that's gated.

- **Both channels,** each with its own limits, approval and [timer](guide/generator.md#the-generator-timer): sine, square, ramp, pulse and DC, with a sweep, bursts or FM. The waveform, the polarity and the levels change only while the channel is off, and so does whether one of the three is on. So does a frequency that passes 10 or 30 MHz.
- **While tracking or a coupling is on,** Beamfind changes nothing and turns nothing on. A turn-off always goes.
- **The three sockets on the back** can be live with both outputs off. Neither `gen_output_off` nor `bench_safe` switches them.
- **What we know from owners** is all from the DG1022Z.
- **Not supported:** modulation other than FM, one of the three that a signal at the back starts or moves, gated and endless bursts, harmonics, noise, stored and your own waveforms, gated outputs, a square's duty cycle, the PA1011 amplifier, GPIB, and other DG models such as the DG2000 and the DG4000.

### Rigol DG800 and DG900 (`rigol_dg800` driver)

| Model | Switchable outputs | Sine up to | USB ID | Bench-checked firmware |
|---|---|---:|---|---|
| `DG811`, `DG821`, `DG831` | CH1, and CH2 with Rigol's option | 10, 25 and 35 MHz | `1ab1:0643`, `1ab1:0642` | — |
| `DG812`, `DG822`, `DG832` | CH1, CH2 | 10, 25 and 35 MHz | the same | — |
| `DG952`, `DG972`, `DG992` | CH1, CH2 | 50, 70 and 100 MHz | the same | — |

**Not tested yet.** [Its page](guide/rigol-dg800.md) says how to stop it, too. [Bench sheet](bench-sheets/rigol-dg800.md). It connects over USB, or to a network with a USB adapter. We aren't sure yet whether it takes a turn-off right behind a new waveform, and what it answers with an advanced waveform.

- **It takes the DG1000Z's commands,** and what the driver does and refuses is the same but for what's here.
- **With Sequence, PRBS or RS232 on either channel,** Beamfind changes nothing and turns nothing on, since one of these on one channel switches the other to it too. A turn-off always goes.
- **Its first USB ID is from owners,** the second from Rigol's guide. Beamfind goes by the name that the generator gives.
- **Not supported:** what the DG1000Z's driver doesn't support either, the advanced waveforms, the generator's own level limit, the counter, and the DG800 Pro and DG900 Pro.

### Keysight 33210A and 33220A (`keysight33220a` driver)

| Model | Switchable output | Sine up to | USB ID | Bench-checked firmware |
|---|---|---:|---|---|
| `33220A` | CH1 | 20 MHz | `0957:0407` | — |
| `33210A` | CH1 | 10 MHz | `0957:1507` | — |

**Not tested yet.** [Its page](guide/keysight33220a.md) says how to stop it, too. [Bench sheet](bench-sheets/keysight33220a.md). It connects over USB, by its own network port, or by GPIB through a network adapter. We aren't sure yet whether everything that it adjusts by itself reads back as its guide says, and whether it takes a turn-off during a long sweep.

- **With Agilent's name or Keysight's.** The 33210A's USB ID is from a public list, since its guide prints the 33220A's.
- **Sine, square, ramp, pulse and DC,** with a sweep, bursts or FM. The levels can change while the output is on. The waveform, the polarity and whether one of the three is on change only while it's off.
- **The Sync socket at the front is live from the factory,** and stays so with the output off. Neither `gen_output_off` nor `bench_safe` switches it.
- **An inverted output with an offset** is refused until somebody has measured where the offset goes.
- **Not supported:** noise, stored and your own waveforms, a square's duty cycle, modulation other than FM, gated and endless bursts, the phase of option 001, and the 33120A, 33250A and 33500 series.

## Electronic loads

### OWON OEL (`owon_oel` driver)

The [load tools](guide/load.md#using-the-load) drive the OEL15, OEL30 and OEL60 models over the USB port on the front panel, or over RS-232 on the back. Read the model on the panel before you add a load.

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

**What the OEL1520's bench check covers.** Test scripts checked its commands, replies, automatic shutoff and panel lock. Then Beamfind drove it in all four modes. [Tested setup](guide/simulator.md#tested-setup) lists what was tried and what wasn't. Most of it ran on a 5 V supply limited to 0.2 A. Constant current also ran at 60 V and up to 1.5 A, and nothing higher has been tried. On an OEL1520 with V1.5.0 Beamfind shows no untested notice, so watch the first turn-on anyway. Every other model and firmware gets the notice.

**An OEL85 isn't supported yet.** Beamfind can identify one and send it a turn-off, but can't confirm the turn-off or do anything else with it. It shows the input as unknown and refuses to turn it on. <!-- untested: owon-oel85 --> To stop it at the panel, hold **LOCK** until the panel unlocks, then press **On/Off** once, but only if the screen shows **ON**. If you're unsure, disconnect the source (OWON *OEL85 Series User Manual*, V1.1.0, p. 13). If one is in your bench file, have Claude remove it. The prompt says that its input couldn't be read. To help add support, use the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose).

**What to know about the supported models**

- **The panel.** Remote control locks the keys. Every time Beamfind takes control, the panel goes to its home screen and an edit is lost. The panel's own lock (SHIFT, then On/Off) is the same state as remote, and handing the panel back clears it. See [the load's panel](guide/load.md#the-loads-panel).
- **Automatic shutoff.** The load turns its own input off at settings that Beamfind sets before each turn-on. More current can flow first. Afterwards you have to switch the load off and on before Beamfind turns its input on again. See [what the OEL1520 did](guide/load.md#if-the-load-shuts-itself-off).
- **SHORT** has its own key on the OEL1520 we tested. While it's on, that load ignores a mode change, and Beamfind won't turn the input on.
- **Its ports.** The load's USB port reports no USB serial number, so [`usb_port`](guide/bench-file.md#load-limits-and-usb-port) says where it's plugged in. The [rear port](guide/load.md#its-rear-port) takes a USB-RS232 cable with three wires, never a ready-made one. Both need 115200 baud, 8 data bits, no parity, 1 stop bit and no flow control.
- **If the load doesn't answer,** check at the panel that its protocol is SCPI and its baud rate is 115200 (the first manual above, p. 19).
- **Not supported yet:** turning SHORT or remote sense on, dynamic mode, the battery and protection test programs, triggers, parallel loads, slew rates, ranges, a start voltage, saved setups and reset. No direct command can change a setting. `command_query` sends the verified queries. Apart from `*IDN?`, they get data only while the load is in remote.

### BK Precision 8500 (`bk_8500` driver)

| Model | Volts | Amps | Watts | Bench-checked firmware |
|---|---:|---:|---:|---|
| `8500` | 120 | 30 | 300 | — |
| `8502` | 500 | 15 | 300 | — |
| `8510` | 120 | 120 | 600 | — |
| `8512` | 500 | 30 | 600 | — |
| `8514` | 120 | 240 | 1,200 | — |
| `8518` | 60 | 240 | 1,200 | — |
| `8520` | 120 | 240 | 2,400 | — |
| `8522` | 500 | 120 | 2,400 | — |
| `8524` | 60 | 240 | 5,000 | — |
| `8526` | 500 | 120 | 5,000 | — |

**Not tested yet.** [Its page](guide/bk-8500.md) says how to use and stop it. [Bench sheet](bench-sheets/bk-8500.md). Its commands and ratings come from BK's *8500 Series DC Electronic Loads* user manual (version 032218, pp. 16 and 17 for the ratings). **Never plug an ordinary RS-232 cable into it:** that can damage it (p. 46).

- **It shuts itself off only above its volts.** At its amps and watts it holds and goes on drawing (pp. 43 and 44).
- **Not supported:** the newer 8500B, SHORT, lists, transients, the battery test and its own timer.

### ITECH IT8500+ (`itech_it8500` driver)

| Model | Volts | Amps | Watts | Lowest resistance | Bench-checked firmware |
|---|---:|---:|---:|---:|---|
| `IT8511+` | 120 | 30 | 150 | 0.05 Ω | — |
| `IT8511A+` | 150 | 30 | 150 | 0.1 Ω | — |
| `IT8511B+` | 500 | 10 | 150 | 0.5 Ω | — |
| `IT8512+` | 120 | 30 | 300 | 0.05 Ω | — |
| `IT8512A+` | 150 | 30 | 300 | 0.05 Ω | — |
| `IT8512B+` | 500 | 15 | 300 | 0.3 Ω | — |
| `IT8512C+` | 120 | 60 | 300 | 0.05 Ω | — |
| `IT8512H+` | 800 | 5 | 300 | 2 Ω | — |
| `IT8513A+` | 150 | 60 | 400 | 0.1 Ω | — |
| `IT8513B+` | 500 | 30 | 600 | 0.05 Ω | — |
| `IT8513C+` | 120 | 120 | 600 | 0.05 Ω | — |
| `IT8514B+` | 500 | 60 | 1,500 | 0.05 Ω | — |
| `IT8514C+` | 120 | 240 | 1,500 | 0.05 Ω | — |
| `IT8516C+` | 120 | 240 | 3,000 | 0.05 Ω | — |

**Not tested yet.** It has the BK's [page](guide/bk-8500.md) and [bench sheet](bench-sheets/bk-8500.md). Its commands come from ITECH's *IT8500+ Series Frame Format* guide (8500-401, version 1.1), and the one that asks for its name from BK's manual (p. 69). The ratings are from ITECH's *IT8500plus Series User Manual* (version 2.2, pp. 50 to 63), but for the IT8511A+'s lowest resistance, where its data sheet has the stricter number. **Never plug an ordinary RS-232 cable into one,** except an IT8513B+, IT8514B+, IT8514C+ or IT8516C+: that can damage it (p. 65).

- **It shuts itself off at volts and amps,** and holds at its watts (pp. 41 and 42). **Before its first turn-on, [check the amps shutoff at its panel](guide/bk-8500.md#read-this-first).** Nobody has checked the unit of that command yet.
- **Not supported:** its other protocol (SCPI), and what's missing for the BK.

## Relay switches

### HP 3488A (`hp3488a` driver)

| Card | What it is | Driven | Bench-checked |
|---|---|---|---|
| 44470A | 10 channels onto one common, 2 wires | One selector | Tried on one 3488A |
| 44471A | 10 single relays | Single relays, or selectors of your own | The same |
| 44472A | Two 1-of-4 switches, 50 Ω, BNC | Two selectors | The same |
| 44473A, 44474A and all others | Matrix, digital lines and more | Never touched | – |

**This driver is written from HP's manual, and one real 3488A has confirmed it** (2026-12-28). Nobody has seen yet what it says of a relay that sticks. <!-- untested: hp3488a-checked --> It connects through a GPIB adapter, and you [name what's wired](guide/bench-file.md#the-parts-of-a-relay-switch). **Closing a relay never asks you.** [Its page](guide/hp3488a.md) has the ratings and what to do with a source, and the [bench sheet](bench-sheets/hp3488a.md) tries yours.

- **It gives no serial number and no firmware version,** so that one report holds for all of them.
- **Not supported:** scan lists, stored setups, paired cards and the external trigger.
