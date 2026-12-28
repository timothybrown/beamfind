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

The 2220's USB product ID is still unconfirmed on hardware. If Beamfind can't find your 2220, include its `idProduct` from `/sys/bus/usb/devices/` in your bug report. <!-- untested: keithley-2220-usb-id -->

- **Independent, series and parallel outputs.** Beamfind can [combine CH1 and CH2](guide/supply.md#series-and-parallel). In track mode it can turn outputs off and leave the mode.
- **Also refused for now:** triggered levels (`*TRG`, `TRIGger` and the triggered setpoints), recalling a saved setup (`*RCL`), `*RST`, changing the power-on setup, the self-test, remote key presses and front-panel lockout, and `OUTPut:PON`.

### Rigol DP800 (`rigol_dp800` driver)

**This driver is written from Rigol's manuals, and nobody has tried it on a real supply yet.** It takes a USB cable to the supply's USB DEVICE port. The supply's own network port works too, but it's known to hang, so [use USB if you can](guide/rigol-dp800.md#over-your-network). The [Rigol page](guide/rigol-dp800.md) says how to use it.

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

### HP and Agilent 66xx (`hp66xx` driver)

**This driver is written from the makers' guides, and nobody has tried it on a real supply yet.** It needs [a GPIB adapter that speaks VXI-11](guide/bench-file.md#an-instrument-behind-a-network-adapter). [Its page](guide/hp66xx.md) says how to use it, and what to watch with a battery.

| Model | Output | Commands | Bench-checked firmware |
|---|---|---|---|
| `6631B`, `6632B`, `6633B`, `6634B` | 8 V 10 A, 20 V 5 A, 50 V 2 A, 100 V 1 A | From its manual | — |
| `66332A` | 20 V, 5 A | From its manual | — |
| `6611C`, `6612C`, `6613C`, `6614C` | 8 V 5 A, 20 V 2 A, 50 V 1 A, 100 V 0.5 A | From its manual | — |

The ratings come from the user's guides 5962-8196 and 5962-8194 (both p. 49). Under the Address key, `LANG` has to say `SCPI`. **Not supported:** the 66312A, the older 6632A to 6634A, the 664xA and 665xA, and the serial port of any of them.

- **It needs your word first,** as [the Rigol does](#rigol-dp800-rigol_dp800-driver). Setup asks you.
- **To help confirm yours,** run its [bench sheet](bench-sheets/hp66xx.md) with Claude.

### Korad KA (`korad_ka` driver)

**We haven't tested this driver on a real supply yet.** Its commands are from the makers' sheets. It connects by its USB port, or by RS-232 through a USB-serial cable, at 9600 baud. [Its page](guide/korad-ka3005p.md) says how to use it, and why to look at its OUT light or a meter after a turn-off.

| Model | Output | Commands | Bench-checked firmware |
|---|---|---|---|
| `KORAD KA3003P`, `TENMA 72-2535` | 30 V, 3 A | From its manual | — |
| `KORAD KA3005P`, `TENMA 72-2540`, `RND 320-KA3005P` | 30 V, 5 A | From its manual | — |
| `KORAD KA6003P` | 60 V, 3 A | From its manual | — |

The ratings come from Korad's KA3000/6000 guide (p. 17) and Tenma's (p. 7). **Not supported:** the Tenma 72-2550 until somebody has [checked it](https://github.com/timothybrown/beamfind/issues/6), the KA6002P, KA6005P and KA3005PS, <!-- untested: korad-other-models --> the models with 10 A or more, those with several outputs, and the KD series, whose knob brings the output back after a trip.

- **It needs your word first,** as [the Rigol does](#rigol-dp800-rigol_dp800-driver). Setup asks you.
- **To help confirm yours,** run its [bench sheet](bench-sheets/korad-ka3005p.md) with Claude.

### OWON SPE (`owon_spe` driver)

**We haven't tested this driver on a real supply yet.** Its commands are from OWON's programming manual. It connects by its USB port, which is a serial port at 115200 baud. [Its page](guide/owon-spe.md) says how to use it, why to look at its On/Off key or a meter after a turn-off, and which two things to switch off at its panel first.

| Model | Output | Commands | Bench-checked firmware |
|---|---|---|---|
| `SPE3051` | 30 V, 5 A, 150 W | From its manual | — |
| `SPE3102` | 30 V, 10 A, 200 W | From its manual | — |
| `SPE3103` | 30 V, 10 A, 300 W | From its manual | — |
| `SPE6053` | 60 V, 5 A, 300 W | From its manual | — |
| `SPE6102` | 60 V, 10 A, 200 W | From its manual | — |
| `SPE6103` | 60 V, 10 A, 300 W | From its manual | — |

The ratings come from OWON's product page, since its manuals have none. **Not supported:** the SPE with a LAN port, those with 80 V or 500 W, OWON's SP and SPS, and Kiprim's supplies that look the same. <!-- untested: spe-other-models -->

- **Beamfind can set its two shutoffs,** if the bench file asks for that.
- **It needs your word first,** as [the Rigol does](#rigol-dp800-rigol_dp800-driver). Setup asks you.
- **To help confirm yours,** run its [bench sheet](bench-sheets/owon-spe.md) with Claude.

### Siglent SPD3303X (`siglent_spd` driver)

**We haven't tested this driver on a real supply yet.** Its commands are from Siglent's quick start. It connects over USB, not by its network port. [Its page](guide/siglent-spd3303x.md) says how to use it, why to look at its lights or a meter after a turn-off, and what to watch with a battery.

| Model | CH1 and CH2 (each) | CH3 | USB ID | Bench-checked firmware |
|---|---|---|---|---|
| `SPD3303X`, `SPD3303X-E` | 32 V, 3.2 A | 2.5, 3.3 or 5 V, 3.2 A | `f4ec:1430` or `0483:7540` <!-- untested: spd-usb-ids --> | — |

The ratings come from Siglent's quick start (EN_02A, pp. 12 and 13). **Not supported:** series and parallel, the supply's own timer, and the SPD3303C, SPD1168X, SPD1305X and the RS PRO and Teledyne LeCroy supplies that look the same.

- **CH3 can't be read.** Beamfind never turns it on. A stop of CH1 and CH2 turns it off too.
- **It needs your word first,** as [the Rigol does](#rigol-dp800-rigol_dp800-driver). Setup asks you.
- **To help confirm yours,** run its [bench sheet](bench-sheets/siglent-spd3303x.md) with Claude.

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

Beamfind accepts other firmware on these models. For any combination outside the one checked on the bench, `scope_status`, `bench_status` and the first tool result on each scope connection carry a notice. For example, a DPO2002B on firmware v1.56 gets a warning that Beamfind quarantines an unresponsive scope and tries to recover it.

On the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose), choose **Works on my model** or **Bug report**. Paste the `model` and `firmware` lines from `scope_status`, blank any serial numbers and describe what you tried.

#### Digital lines on the MSO models

The nine MSO models have sixteen digital lines, `D0` to `D15`, on the P6316 probe. The DPO models have none, and Beamfind refuses a line on them. Beamfind's own digital captures ran on an MSO2024B with firmware v1.56 ([what the bench has shown](#what-the-bench-has-shown)).

The scope guide says how to [use the lines](guide/scope.md#digital-lines), [read the record's files](guide/scope.md#the-digital-records-files) and [decode GPIB from a record](guide/scope.md#decoding-gpib-from-a-digital-record).

#### What isn't supported yet

Beamfind can't trigger on a bus, or on setup-and-hold, pulse width or runts on a digital line. A pattern or state trigger takes digital lines only, needs all its conditions to hold at once, and a pattern can't wait for a match that lasts an exact time. Beamfind doesn't save the analog channels' logic states or read the scope's own bus decoding. `"digital"` needs at least one line on.

#### What the bench has shown

On an MSO2024B with firmware v1.56, test scripts (2026-12-21) and Beamfind itself (2026-12-22) got these to work: line, label and threshold settings, edge triggers on D0 and D8, pattern and state triggers, digital records of 125,000 and 1,250,000 samples, and restoring a setup with a state trigger. One GPIB conversation, decoded from all sixteen lines, matched what was sent and received.

**The scope guide has [the details and the surprises](guide/scope.md#what-the-bench-has-shown),** such as when a Single leaves no recording, how a restore can cut an offset short, and the one time the scope hung.

### Tektronix TDS 540C, 754C and 784C (`tek_tds` driver)

| Model | Analog channels | Bandwidth | Connects by | Bench-checked firmware |
|---|---:|---:|---|---|
| `TDS 540C` | 4 | 500 MHz | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | — |
| `TDS 754C` | 4 | 500 MHz | The same | — |
| `TDS 784C` | 4 | 1 GHz | The same | v5.0e |

**Tried on one TDS 784C,** a 754C that was upgraded to a 784C, with firmware v5.0e (2026-12-25): settings, recordings, screenshots and setups, and an input at 50 Ω (2026-12-26), but not Force Trig at the panel. Nobody has tried a TDS 540C or an ordinary 754C: their commands come from Tektronix's manual. Claude [adds yours with you](guide/bench-file.md#an-instrument-behind-a-network-adapter), and for a model or firmware that nobody has confirmed asks whether you accept that (`unconfirmed = true`). [Its page](guide/tek-tds.md) says what's different from the MSO2000, and the [bench sheet](bench-sheets/scope-tds.md) would confirm another one.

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

**Nobody has tried this driver on a real scope yet.** Its commands come from Tektronix's manual. Claude adds the scope with you over USB, and asks whether you accept that (`unconfirmed = true`). [Its page](guide/tek-tds2000.md) says what's different from the MSO2000, and the [bench sheet](bench-sheets/scope-tds2000.md) would confirm it.

- **The USB IDs come from programs that people have published,** since Tektronix's manuals leave them out. A scope with an ID that isn't in this list isn't found. [Tell us yours](guide/tek-tds2000.md#which-scopes). <!-- untested: tds2000-usb-ids -->
- **Not supported:** recording in Peak Detect, math and FFT, any trigger but edge in `scope_configure`, and the scopes without USB: the TDS1000 and TDS2000 without a letter, the TDS200 and the TPS2000.

### Rigol DS1000Z (`rigol_ds1000z` driver)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `DS1054Z` | 4 | 50 MHz | `1ab1:04ce` | — |
| `DS1104Z` | 4 | 100 MHz | The same | — |
| `DS1074Z Plus` | 4 | 70 MHz | The same | — |
| `DS1104Z Plus` | 4 | 100 MHz | The same | — |

**We haven't tested this driver on a real scope yet.** Its commands come from Rigol's programming guide. Claude adds the scope with you over USB, and asks whether you accept that (`unconfirmed = true`). [Its page](guide/rigol-ds1000z.md) says what it can do, and the [bench sheet](bench-sheets/scope-ds1000z.md) would confirm it.

- **It reads the settings, sets them, takes screenshots and saves the points on the screen.** New recordings are [a best guess](guide/rigol-ds1000z.md#is-a-recording-really-new): the scope can't say whether one is new.
- **Not supported:** the models with a generator (-S), the MSO1000Z and its digital channels, the network port, and the scope's whole memory. <!-- untested: ds1000z-screen-only -->

### Rigol DHO800 and DHO900 (`rigol_dho800` driver)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `DHO802`, `DHO804` | 2, 4 | 70 MHz | `1ab1:044d` | — |
| `DHO812`, `DHO814` | 2, 4 | 100 MHz | The same | — |
| `DHO914` | 4 | 125 MHz | The same | — |
| `DHO924` | 4 | 250 MHz | The same | — |

**We haven't tested this driver on a real scope yet.** Its commands come from Rigol's programming guide. Claude adds the scope with you, over USB or its own network port, and asks whether you accept that (`unconfirmed = true`). [Its page](guide/rigol-dho800.md) says what it can do, and the [bench sheet](bench-sheets/scope-dho800.md) would confirm it.

- **It reads the settings, sets them, takes screenshots and saves the points on the screen.** New recordings are [a best guess](guide/rigol-dho800.md#is-a-recording-really-new): the scope can't say whether one is new.
- **Not supported:** the DHO914S and DHO924S, which have a generator, the DHO824, digital lines, and the scope's whole memory. <!-- untested: dho800-screen-only -->

### Siglent SDS800X HD (`siglent_sds` driver)

| Model | Analog channels | Bandwidth | USB ID | Bench-checked firmware |
|---|---:|---:|---|---|
| `SDS802X HD`, `SDS804X HD` | 2, 4 | 70 MHz | `f4ec:1017` | — |
| `SDS812X HD`, `SDS814X HD` | 2, 4 | 100 MHz | The same | — |
| `SDS822X HD`, `SDS824X HD` | 2, 4 | 200 MHz | The same | — |

**We haven't tested this driver on a real scope yet.** Its commands come from Siglent's programming guide. Claude adds the scope with you over USB, and asks whether you accept that (`unconfirmed = true`). [Its page](guide/siglent-sds800x-hd.md) says what it can do, and the [bench sheet](bench-sheets/scope-sds800xhd.md) would confirm it.

- **It reads the settings, sets them, takes screenshots and saves the scope's own points,** 1,250,000 at most. New recordings are [a best guess](guide/siglent-sds800x-hd.md#is-a-recording-really-new): the scope can't say whether one is new.
- **Not supported:** the 2000X Plus and HD, which have a generator, the 1000X HD, older Siglent scopes, the network port, and digital lines.

### Tektronix 2445B, 2455B, 2465B and 2467B (`tek_2400` driver)

| Model | Analog channels | Bandwidth | Connects by | Bench-checked firmware |
|---|---:|---:|---|---|
| `2445B` | 4 | 150 MHz | Option 10, and a GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | — |
| `2455B` | 4 | 250 MHz | The same | — |
| `2465B` | 4 | 400 MHz | The same | SYS:FV10 BB:FV02 GPIB:FV04 |
| `2467B` | 4 | 400 MHz | The same | — |

**Tried on one 2465B** with firmware SYS:FV10 BB:FV02 GPIB:FV04 (2026-12-26): settings, cursors, the 50 Ω input, the counter, its own measurements and setups. Nobody has tried a 2445B, 2455B or 2467B: their commands come from Tektronix's guide for Option 10. Claude [adds yours with you](guide/bench-file.md#an-instrument-behind-a-network-adapter), and for a model or firmware that nobody has confirmed asks whether you accept that (`unconfirmed = true`). [Its page](guide/tek-2465b.md) says what to look out for, and the [bench sheet](bench-sheets/scope-2465b.md) would confirm another one.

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

- A meter has no output limits, output timer or output-off tool. `bench_safe` skips it. Resistance, continuity and diode tests inject current. A current measurement can close a circuit and leaving it can open one. Never wire both current jacks.
- The unmarked 10 A exceptions apply only on the `dmm4020` profile. A primary entry can switch the path before the jack probe runs. On `fluke45`, even a range or rate change with current on either display needs approval. Autorange can switch inputs (Fluke 45 *Users Manual*, p. 2-5).
- With current on either display on `fluke45`, no tool sends `FIXED`, `REL`, `RELSET`, `MIN`, `MAX`, `MINSET`, `MAXSET`, `DB` or `DBPOWER`. Use the meter's panel or leave current measurement with `meter_current_path` first. The marked tool can clear REL, MIN MAX or dB. `SET` appears only as a suffix in these commands. `MNMX` and `MNMXSET` are unavailable on this profile even after leaving current. Use the panel for MIN MAX or use supported commands when out of current (pp. 5-23 to 5-25).
- Only `dmm4020` offers wire selection for resistance. Status reports the wire mode last sent, and the secondary range is available only on this profile. <!-- untested: fluke45-two-queries --> `DIODE2` is specific to `fluke45` (p. 5-22).
- Set trigger types 1 to 3 only. Types 4 and 5 allow `latest` reads only. Disable print-only mode at the panel before use. No tool saves or recalls a meter setup, resets the meter or runs its self-test.

### Keysight 34461A (`keysight34461a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| Keysight or Agilent 34461A | USB, ID `2a8d:1301`, or its own network port (VXI-11) | Volts, ohms, frequency, continuity and diodes, from its manual | — |
| 34460A, 34465A, 34470A | | No | — |

**Nobody has tried this driver on a real 34461A.** It was written from Keysight's manual, so [stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold for it: it needs `unconfirmed = true` in its bench-file entry. To help get it confirmed, run its [bench sheet](bench-sheets/meter34461a.md).

- **It doesn't measure current.** Beamfind has no command that selects it. While the meter is in current, no setting and no new measurement goes out. `meter_status`, the last reading and direct queries work. [The guide](guide/meter.md#the-keysight-34461a) says why. <!-- untested: k34461a-no-current -->
- **Its USB ID is inferred.** The manual doesn't give it. Several projects on GitHub use this one. An older Agilent 34461A probably has `0957:1a07`, which Beamfind names in `bench_scan` and doesn't use. <!-- untested: k34461a-usb-id -->
- **A meter that calls itself a 34401A is refused,** since a 34460A can do that too. Choose 34461A as its SCPI ID at its panel.
- **Each measurement gives a 3.3 V pulse at the rear VM Comp connector.** No command stops that.

### Siglent SDM3045X, SDM3055 and SDM3065X (`siglent_sdm` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| `SDM3045X` | Its own network port (VXI-11), or USB if its ID is one of those below | Volts, ohms, frequency, continuity and diodes, from Siglent's programming guide | — |
| `SDM3055`, `SDM3055-SC` | The same, or USB, ID `f4ec:ee38` | The same | — |
| `SDM3065X`, `SDM3065X-SC` | The same, or USB, ID `f4ec:1208` | The same | — |
| `SDM3055X-E`, `SDM3055A` | | No | — |

**We haven't tested this driver on a real meter yet.** Its commands come from Siglent's programming guide. We aren't sure yet whether each reading is a new measurement on every firmware, and what the meter does while its second display shows current. <!-- untested: sdm-read-is-new --> <!-- untested: sdm-second-display --> Claude adds it with you, and asks whether you accept that (`unconfirmed = true`). [Its page](guide/siglent-sdm.md) says what to look out for, and the [bench sheet](bench-sheets/meter-sdm.md) would confirm it.

- **It doesn't measure current.** Beamfind has no command that selects it. While the meter is in current, no setting and no new measurement goes out. <!-- untested: sdm-no-current -->
- **Keep the second display (Dual) off.** Beamfind can't see it. <!-- untested: sdm-second-display -->
- **Its display stands still after any call, so it can show an old value.** Only the Shift key gives the panel back. <!-- untested: sdm-panel-stays -->
- **The scanner card's channels aren't supported.** While the card is on, Beamfind gives only the meter's status. <!-- untested: sdm-scan-card -->
- **Its USB IDs are from owners,** and an SDM3045X or a newer SDM3055 may have another one. Its network port works for all of them. <!-- untested: sdm-usb-ids -->

### HP 34401A (`hp34401a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 34401A, Agilent's and Keysight's too if it calls itself `HEWLETT-PACKARD` | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | Volts, ohms, frequency, continuity and diodes, from its manual | — |
| The same over RS-232 | A USB-serial cable, and a null-modem cable that crosses DTR and DSR too | The same | — |

**Nobody has tried this driver on a real 34401A.** It was written from the manual, so [stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold for it: it needs `unconfirmed = true` in its bench-file entry. Claude adds it with you, [behind an adapter](guide/bench-file.md#an-instrument-behind-a-network-adapter) or [on a serial cable](guide/bench-file.md#an-hp-34401a-on-a-serial-cable). To help get it confirmed, run its [bench sheet](bench-sheets/meter34401a.md).

- **It doesn't measure current.** Beamfind has no command that selects it. While the meter is in current, no setting and no new measurement goes out. `meter_status` and direct queries work. [The guide](guide/meter.md#the-hp-34401a) says why, and has the input's limits. <!-- untested: hp34401a-no-current -->
- **Over GPIB its display stands still after any call, so it can show an old value.** Only its LOCAL key gives the panel back. Over RS-232 Beamfind does after each call, but not in current or while a session holds the meter.
- **Never use its RS-232 port if the meter was changed to give pass/fail signals there:** [it can be damaged](guide/meter.md#its-rs-232-port).
- **A 34461A that calls itself a 34401A is refused.** Choose 34461A as its SCPI ID at its panel, and connect it by USB.
- **Each measurement gives a 5 V pulse at the rear VM Comp connector.** No command stops that.

### Keithley 2000 (`keithley2000` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| Keithley 2000 | A USB-serial cable and a straight cable to its RS-232 port | Volts, ohms, frequency, continuity and diodes, from its manual | — |
| The same over GPIB | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | The same | — |

**We haven't tested this driver on a real meter yet.** Its commands come from Keithley's manual. We aren't sure yet whether a real one knows the command that asks for a new reading. If it doesn't, a reading ends with an error and gives no number. <!-- untested: k2000-fresh --> Claude adds it with you, and asks whether you accept that (`unconfirmed = true`). [Its page](guide/keithley-2000.md) says what to look out for, and the [bench sheet](bench-sheets/meter-2000.md) would confirm it.

- **It doesn't measure current.** Beamfind has no command that selects it. While the meter is in current, no setting goes out and no reading is taken.
- **A lead in the AMPS jack probably conducts to the front LO in every function.** Take it out before you measure voltage. <!-- untested: k2000-amps-jack -->
- **A fresh reading takes a second or more,** since Beamfind first throws away what's older than the call, also in the meter's filter. <!-- untested: k2000-filter-count -->
- **Over GPIB only the LOCAL key gives the panel back.** Over RS-232 it stays in use.
- **A scanner card's relays are the user's.** During a scan Beamfind gives only the meter's status, and while a channel is closed it doesn't change the function. <!-- untested: k2000-card-partner -->
- **Not supported:** the 2010 and the 2015, and also the 2001, 2002 and 2700.

### HP 3456A (`hp3456a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 3456A | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | Volts and ohms, from its manual | — |

**Tried on one real 3456A so far, in DC volts** (2026-12-25): readings, ranges and speeds, through an adapter of our own. It has read ohms too (2026-12-28), but nobody compared those with its display. Nobody has checked AC or what the panel shows meanwhile, so the driver isn't confirmed. Claude [adds it with you](guide/bench-file.md#an-instrument-behind-a-network-adapter), and asks whether you accept that (`unconfirmed = true`). [The guide](guide/meter.md#the-hp-3456a-behind-a-network-adapter) has the two ways to take a reading, and the [bench sheet](bench-sheets/meter3456a.md) would confirm the rest.

### Keithley 197 and 175 (`keithley197` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| 197, 197A with the Model 1973 or 1972 interface | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | Readings in every function, and range, REL and dB in volts and ohms, from its manual | Tried on one 197A. It can't report its firmware |
| 175, 175A with the Model 1753 interface | The same | The same | — |

### Keithley 195 and 195A (`keithley195` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| 195, 195A | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | Readings in volts, ohms and amps, and function, range, speed, filter and ZERO in volts and ohms, from its manual | — |

**Tried on one real 197A so far** (2026-12-27): DC and AC volts, ohms, ranges, REL and dB, through an adapter of our own. In DC and AC amps Beamfind only listened, as it should. So a 197 and a 197A are confirmed. Nobody has tried a 175, 195 or 195A. We aren't sure yet whether a 195A's readings are new ones, and whether its keys work while Beamfind uses it. <!-- untested: keithley-first-after-t1 --> <!-- untested: keithley-remote-keys --> Claude adds one with you, and for those three asks whether you accept that (`unconfirmed = true`). [Their page](guide/keithley-197-195.md) says what to look out for, and the [bench sheet](bench-sheets/meter-keithley.md) would confirm them.

- **In current Beamfind only listens.** It has no command that selects it. On a 197 or 175 only the panel can.
- **A reading with REL or ZERO on says so,** since the meter doesn't tell the baseline.
- **These meters give no serial number and no firmware,** so one report confirms a model on all of them.
- **Not supported:** the 197's data logger, the 195A's buffer, and the 192, 193, 196 and 199.

## Counters

### HP 5335A (`hp5335a` driver)

| Model | Connects by | Driven | Bench-checked firmware |
|---|---|---|---|
| HP 5335A with Option 040 | A GPIB adapter that speaks VXI-11 and answers `*IDN?` itself | Frequency, period, totals over a gate time and trigger levels, from its manual | Tried on one. It can't report its firmware |
| HP 5335A without Option 040 | The same | Only `counter_read` | — |

**Tried on one 5335A** (2026-12-26): frequency on both inputs, period, totals, trigger levels and 50 Ω. Nobody has tried a count by the MANUAL key. <!-- untested: hp5335a-manual-count --> It was written from the manual and its addendum for both firmware versions, 1.0 and 1.1. The counter can't say which one it has, so Beamfind treats each as confirmed. Claude [adds yours with you](guide/bench-file.md#an-instrument-behind-a-network-adapter). [The guide](guide/counter.md) says what may be connected to its inputs, and the [bench sheet](bench-sheets/counter5335a.md) tries the rest.

## Function generators

### Tektronix AFG2021 (`tek_afg` driver)

| Model | Switchable output | Fixed output | Bench-checked firmware |
|---|---|---|---|
| AFG2021 | CH1 | Trigger Out | `1.1.9` |

The [generator tools](guide/generator.md#using-the-generator) use USBTMC or, on one with option GL, VXI-11 [over your network or GPIB](guide/generator.md#over-your-network-or-gpib), which nobody has tried yet. <!-- untested: afg2021-links --> The driver reads the firmware version after `FV:` in the identity reply. Other firmware on this model gets the untested notice. Beamfind checks the configured signal at the [declared load](guide/bench-file.md#generator-wiring-and-limits). It reads the generator's own voltage limits but does not set them. External modulation and the external add input are unavailable through Beamfind.

- **CH1** has a [service timer](guide/generator.md#the-generator-timer). A lost link can leave CH1 on past the deadline. Know the [panel stop action](guide/generator.md#read-this-first).
- **Trigger Out** can drive 0 to 3.5 V even with CH1 off. Its pulses stop in DC mode. Neither `afg_output_off` nor `bench_safe` switches it off.
- **Waveform files.** Pass the absolute path on the machine running Beamfind as `file` to `afg_arb_load`. Use UTF-8 text or CSV (up to 4 MiB) with 2 to 131,072 sample codes, one whole number from 0 to 16382 per line. Each line may start with a numeric index or time followed by a comma, spaces or tabs. Use the same number of columns throughout. A header must contain a word. Numbers alone are data. Since pandas labels an unnamed column `0`, name the column or pass `header=False`.

### Tektronix AFG3021B (`tek_afg3000` driver)

| Model | Switchable output | Fixed output | Driven | Bench-checked firmware |
|---|---|---|---|---|
| AFG3021B | CH1 | Trigger Out | Yes, from its manuals | — |
| AFG3011, AFG3101, AFG3251, AFG3011C, AFG3021C, AFG3051C, AFG3101C, AFG3251C | CH1 | not listed here | No | — |
| AFG3022B, AFG3102, AFG3252, AFG3022C, AFG3052C, AFG3102C, AFG3252C | CH1, CH2 | not listed here | No | — |

**Nobody has tried this driver on a real AFG3021B.** It was written from Tektronix's manuals, so [stricter rules](guide/safety.md#an-instrument-that-nobody-has-confirmed) hold for it: it needs `unconfirmed = true` in its bench-file entry, and you approve every turn-on. It works like the AFG2021's, with [these differences](guide/generator.md#the-afg3021b). Its network and GPIB ports are built in. To help get it confirmed, run the [generator sheet](bench-sheets/generator.md).

- **Its USB ID and its name are inferred.** The ID, `0699:0346`, comes from other projects. One page gives it to an AFG3102, which Beamfind would refuse by its name. The manual says that the reply to `*IDN?` has `AFG3021`. If yours does, Beamfind refuses it too and shows the line that we need. <!-- untested: afg3000-name-and-id -->
- **The other AFG3000 models** are only known by name. Their USB IDs aren't in Tektronix's manuals, so `bench_scan` can't tell which one it is. Send its `support_request` with the model from the front panel.

### Siglent SDG2000X and SDG1000X (`siglent_sdg` driver)

| Model | Switchable outputs | Sine up to | USB ID | Bench-checked firmware |
|---|---|---:|---|---|
| `SDG2042X`, `SDG2082X`, `SDG2122X` | CH1, CH2 | 40, 80 and 120 MHz | `f4ec:ee38`, `f4ec:1102` or `f4ec:1103` | — |
| `SDG1032X`, `SDG1062X` | CH1, CH2 | 30 and 60 MHz | One of the same | — |

**We haven't tested this driver on a real generator yet.** Its commands come from Siglent's programming guide, its turn-off included. We aren't sure yet whether its USB connection holds up, and whether it takes every command that comes close behind another. Claude adds it with you by its own network port or over USB, and asks whether you accept that (`unconfirmed = true`). You approve every turn-on. [Its page](guide/siglent-sdg.md) says what it can do and how to stop it, and the [bench sheet](bench-sheets/siglent-sdg.md) would confirm it.

- **Both channels,** each with its own limits, approval and [timer](guide/generator.md#the-generator-timer): sine, square, ramp, pulse and DC, with a sweep, bursts or FM. The waveform changes only while the channel is off, and so does whether one of the three is on.
- **While tracking, a coupling or Wave Combine is on,** Beamfind changes nothing and turns nothing on. A turn-off always goes.
- **Aux In/Out and 10 MHz In/Out on the back** can be live with both outputs off. Neither `gen_output_off` nor `bench_safe` switches them.
- **Its USB IDs are from owners.** Nobody has told us which model has which, so Beamfind goes by the name that the generator gives.
- **Not supported:** modulation other than FM, harmonics, noise, stored and your own waveforms, a square's duty cycle, GPIB, and other SDG models such as the SDG800, SDG1000X Plus, SDG6000X and SDG7000A.

### Rigol DG1000Z (`rigol_dg1000z` driver)

| Model | Switchable outputs | Sine up to | USB ID | Bench-checked firmware |
|---|---|---:|---|---|
| `DG1022Z`, `DG1032Z`, `DG1062Z` | CH1, CH2 | 25, 30 and 60 MHz | `1ab1:0642` | — |

**We haven't tested this driver on a real generator yet.** Its commands come from Rigol's programming guide, its turn-off included. We aren't sure yet whether it takes a turn-off right behind a new waveform, and whether one stops an output that's gated. Claude adds it with you by its own network port or over USB, and asks whether you accept that (`unconfirmed = true`). You approve every turn-on. [Its page](guide/rigol-dg1000z.md) says what it can do and how to stop it, and the [bench sheet](bench-sheets/rigol-dg1000z.md) would confirm it.

- **Both channels,** each with its own limits, approval and [timer](guide/generator.md#the-generator-timer): sine, square, ramp, pulse and DC, with a sweep, bursts or FM. The waveform and the levels change only while the channel is off, and so does whether one of the three is on.
- **While tracking or a coupling is on,** Beamfind changes nothing and turns nothing on. A turn-off always goes.
- **The three sockets on the back** can be live with both outputs off. Neither `gen_output_off` nor `bench_safe` switches them.
- **What we know from owners** is all from the DG1022Z.
- **Not supported:** modulation other than FM, harmonics, noise, stored and your own waveforms, gated outputs, a square's duty cycle, the PA1011 amplifier, GPIB, and other DG models such as the DG800 and the DG900.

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

**What the OEL1520's bench check covers.** Test scripts checked its commands, replies, automatic shutoff and panel lock. Then Beamfind drove it in all four modes. [Tested setup](guide/simulator.md#tested-setup) lists what was tried and what wasn't. Most of it ran on a 5 V supply limited to 0.2 A. Constant current also ran at 60 V and up to 1.5 A, and nothing higher has been tried. On an OEL1520 with V1.5.0 Beamfind shows no untested notice, so watch the first turn-on anyway. Every other model and firmware gets the notice.

**An OEL85 isn't supported yet.** Beamfind can identify one and send it a turn-off, but can't confirm the turn-off or do anything else with it. It shows the input as unknown and refuses to turn it on. <!-- untested: owon-oel85 --> To stop it at the panel, hold **LOCK** until the panel unlocks, then press **On/Off** once, but only if the screen shows **ON**. If you're unsure, disconnect the source (OWON *OEL85 Series User Manual*, V1.1.0, p. 13). If one is in your bench file, remove it by hand: `bench_file_edit` can't, because the input never reads off. Restarting then needs `beamfind restart --force`, so [check the whole bench first](guide/install.md#forcing-a-restart). To help add support, use the [issues page](https://github.com/timothybrown/beamfind/issues/new/choose).

**What to know about the supported models**

- **The panel.** Remote control locks the keys. Every time Beamfind takes control, the panel goes to its home screen and an edit is lost. The panel's own lock (SHIFT, then On/Off) is the same state as remote, and handing the panel back clears it. See [the load's panel](guide/load.md#the-loads-panel).
- **Automatic shutoff.** The load turns its own input off at settings that Beamfind sets before each turn-on. More current can flow first. Afterwards you have to switch the load off and on before Beamfind turns its input on again. See [what the OEL1520 did](guide/load.md#if-the-load-shuts-itself-off).
- **SHORT** has its own key on the OEL1520 we tested. While it's on, that load ignores a mode change, and Beamfind won't turn the input on.
- **USB port.** The load's port reports no USB serial number, so [`usb_port`](guide/bench-file.md#load-limits-and-usb-port) says where it's plugged in. Beamfind accepts only the USB IDs `1a86:7523` at 115200 baud, 8 data bits, no parity, 1 stop bit and no flow control. The rear port isn't supported.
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

**We haven't tested this driver on a real load yet.** Its commands and ratings come from BK's *8500 Series DC Electronic Loads* user manual (version 032218, pp. 16 and 17 for the ratings). **Never plug an ordinary RS-232 cable into it:** that can damage it (p. 46). [Its page](guide/bk-8500.md) says what it takes, and how to use and stop it.

- **It needs your word first,** as [the Rigol does](#rigol-dp800-rigol_dp800-driver). Setup asks you.
- **It shuts itself off only above its volts.** At its amps and watts it holds and goes on drawing (pp. 43 and 44).
- **To help confirm yours,** run its [bench sheet](bench-sheets/bk-8500.md) with Claude.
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

**We haven't tested this driver on a real load yet.** Its commands come from ITECH's *IT8500+ Series Frame Format* guide (8500-401, version 1.1), and the one that asks for its name from BK's manual (p. 69). The ratings are from ITECH's *IT8500plus Series User Manual* (version 2.2, pp. 50 to 63), but for the IT8511A+'s lowest resistance, where its data sheet has the stricter number. **Never plug an ordinary RS-232 cable into one,** except an IT8513B+, IT8514B+, IT8514C+ or IT8516C+: that can damage it (p. 65). [Its page](guide/bk-8500.md) is the BK's.

- **It needs your word first,** as the BK does.
- **It shuts itself off at volts and amps,** and holds at its watts (pp. 41 and 42). **Before its first turn-on, [check the amps shutoff at its panel](guide/bk-8500.md#read-this-first).** Nobody has checked the unit of that command yet.
- **To help confirm yours,** run its [bench sheet](bench-sheets/bk-8500.md) with Claude.
- **Not supported:** its other protocol (SCPI), and what's missing for the BK.

## Relay switches

### HP 3488A (`hp3488a` driver)

| Card | What it is | Driven | Bench-checked |
|---|---|---|---|
| 44470A | 10 channels onto one common, 2 wires | One selector | Tried on one 3488A |
| 44471A | 10 single relays | Single relays, or selectors of your own | The same |
| 44472A | Two 1-of-4 switches, 50 Ω, BNC | Two selectors | The same |
| 44473A, 44474A and all others | Matrix, digital lines and more | Never touched | – |

**This driver is written from HP's manual, and one real 3488A has confirmed it** (2026-12-28). Nobody has seen yet what it says of a relay that sticks. <!-- untested: hp3488a-checked --> It connects through a GPIB adapter that speaks VXI-11 and answers `*IDN?` itself. Claude [adds yours with you](guide/bench-file.md#an-instrument-behind-a-network-adapter), and you [name what's wired](guide/bench-file.md#the-parts-of-a-relay-switch). **Closing a relay never asks you.** [Its page](guide/hp3488a.md) has the ratings and what to do with a source, and the [bench sheet](bench-sheets/hp3488a.md) tries yours.

- **It gives no serial number and no firmware version,** so that one report holds for all of them.
- **Not supported:** scan lists, stored setups, paired cards and the external trigger.

## Roadmap

There are no dates.

- **For 1.0:** drivers for widely used USB and serial supplies, meters, generators and scopes, a shared set of conformance tests and strict type checking.
- **Network instruments:** VXI-11 works now for one meter behind a GPIB adapter, so far tried only with our own adapter. More follow before 1.0. Plain TCP sockets come later. Beamfind has no GPIB support of its own.
