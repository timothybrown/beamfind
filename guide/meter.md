# Using the meter

This page is about the Fluke 45 family on a serial cable: the Tektronix DMM4020, the Fluke 8808A and the Fluke 45. The [Keysight 34461A](#the-keysight-34461a), the [HP 34401A](#the-hp-34401a), the [HP 3456A](#the-hp-3456a-behind-a-network-adapter) and the [HP 3478A](#the-hp-3478a-behind-a-network-adapter) have sections of their own. **[Siglent's SDM3045X, SDM3055 and SDM3065X](siglent-sdm.md), [Keithley's 197, 175, 195 and 195A](keithley-197-195.md), the [Keithley 2000](keithley-2000.md), and the [Fluke 8845A and 8846A with Tektronix's DMM4040 and DMM4050](fluke-8846a.md) have pages of their own.**

**Check the wiring first.** Isolate the circuit before moving leads. Connect voltage leads across the load and the current input in series. Never place a current input across a source. Never wire both current jacks. Use only the USB-serial cable on the DB-9. Check the meter's ratings and fuses, and what happens if [the circuit opens](#measure-current). Isolate and discharge the circuit before resistance, continuity or diode tests, which pass a current of their own. **No meter tool asks for your approval.**

In `[units.meter]` record the jack actually wired as `current_jack = "10A"`, `"mA"` or `"none"`. Set `wiring_date` to the date you checked it. If you move a lead later, tell Claude: it corrects the note and the jack with `bench_wiring`, which gives them that day's date. Describe the voltage leads, current path and DB-9 connection in `[units.meter.wiring]` under `volts`, `current` and `connector`, including unused inputs. Check the [example](../deploy/bench.example.toml) against your own setup.

**`bench_safe` and `beamfind safe` skip the meter.** They request a stop on switchable outputs on other instruments. The meter has no output-off tool. A stop doesn't disconnect its leads, change its function or stop the test current.

**To add a meter,** Claude first calls `bench_identify_port`, which needs your approval each time. It opens the port you approve, sends Ctrl-C, asks the meter who it is and closes the port. If you haven't read the speed in the meter's menu, the prompt can list all the speeds it has. Beamfind then sends one Ctrl-C at each, in that order, until the meter answers. Opening it raises DTR and RTS, which resets some boards, so check that the cable goes to the meter.

**The cable.** We use the USB cable that came with our DMM4020, straight from the computer to the meter. Tektronix lists a USB to RS-232 cable as part 174-5813-00 (DMM4020 *Users Manual* 077-0364-02, p. 1-14). An ordinary USB-serial adapter needs a crossed (null-modem) cable between it and the meter, one that joins only pins 2, 3 and 5 (DMM4020 p. 3-17, Fluke 45 *Users Manual* p. 5-4). The DMM4020 also has +5 V on pin 1 and its trigger output and input on pins 6 and 9. We haven't tried that, and we don't know which cable the 8808A needs. <!-- untested: fluke45-cable -->

| Tool | Effect | What to check |
|---|---|---|
| `meter_status` | PASSIVE | Identity, profile, panel state, both displays, the declared jack and where the lead was last seen. The last reading is saved. This call takes no new sample. |
| `meter_read` | PASSIVE | Readings, validity, time, possible age and any reason the series ended early. In current also `jack`. |
| `meter_measure` | CONFIGURE | Sets the main display's function, rate and range, and takes `count` new readings in them. With 0 it only sets. If a setting didn't take, it reads nothing and says why. |
| `meter_configure` | CONFIGURE | Everything else that the meter can do. At most one function change, then any `DBCLR`, rate, range, the remaining modifiers and trigger. Compare `sent`, `stopped` and the settings read back. |

`meter_configure` sends `DBCLR` for `db="off"` or to switch between dB and dB power. It also clears REL and MIN MAX (DMM4020 manual, p. 4-19, Fluke 45 *Users Manual*, p. 5-23). If either held the range fixed, autorange may come back. Check the range on the meter even if the call stopped early.

## The Keysight 34461A

This is also for its sisters, the 34460A, 34465A and 34470A, which have the same manual. **We haven't tested this on a real one of the four yet.** It was written from Keysight's manual. We still have some questions, above all whether a circuit in an amps jack stays closed as the function changes. <!-- untested: k34461a-current --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter34461a.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

The pages here are those of the *Truevolt Series Operating and Service Guide* (34460-90901, Edition 13). The meter connects by USB or by [its own network port](bench-file.md#an-instrument-on-its-own-network-port). The network way is from the manual too (p. 403). <!-- untested: k34461a-network --> VXI-11 is on when the meter leaves the factory. If you switched it off, a change there counts only after you've switched the meter off and on (p. 145). The rest of this page is about the Fluke 45 family, but its warnings about leads count here too.

**What differs from one to the next:**

| | 34460A | 34461A | 34465A, 34470A | Page |
|---|---|---|---|---|
| Amps jacks | 3 A, at the front | 3 A front and rear, 10 A at the front | as the 34461A | 24, 25 |
| Lowest DC current range | 100 µA | 100 µA | 1 µA | 320 |
| Highest ohms range | 100 MΩ | 100 MΩ | 1 GΩ | 349 |
| `nplc` | 0.02, 0.2, 1, 10, 100 | the same | also 0.06 | 325 |
| Capacitance | no | no | `meter_read` reads it once you've chosen it at the panel | 309 |
| Connects by | USB. Its network port is an option | USB or its network port | 34465A the same, **34470A its network port only so far** | 26 |

<!-- untested: k34461a-capacitance --><!-- untested: k34461a-usb-id -->The manual gives none of their USB IDs, so the ones that Beamfind looks for come from owners' reports. Nobody has named the 34470A's. **If you have one, please send us what `bench_scan` shows of it.** The digitizing option (DIG) of the two bigger ones has faster speeds. Beamfind doesn't set those, since it can't see whether the option is there.

**To measure current,** put the lead in one of the two amps jacks and LO in series with the circuit, and ask for `{"function":"dc_current"}` or `"ac_current"`.

- **The range picks the jack** (p. 322): 10 A is the 10 A jack, and every other range is the 3 A one. `"auto"`, or no range, takes the jack that `current_jack` in the bench file names. If the meter then measures on another jack than that, the result says so: a reading of 0 can mean that no lead is there.
- **The 10 A jack is at the front only** (p. 24). With the Front/Rear switch at the rear, `"auto"` takes the 3 A one, and 10 A is refused.
- **Only the side that the Front/Rear switch shows is measured,** and the result says if that's the rear.
- **The circuit can open.** The manual doesn't say whether it stays closed when the function, the range or the jack changes. Only of the 34465A and 34470A it says that a change of range on the 3 A jack keeps it closed, as they come from the factory (p. 329). So the result of each such change says that it may have opened. <!-- untested: k34461a-current --> In `"auto"` the meter also changes its range by itself, during readings too, and nothing says so then. If your circuit can't take that, switch it off first.
- **Take the lead out of the amps jack when you're done.** The jacks sit at about LO's voltage unless a fuse is open (p. 18), so a lead there may short what it touches, whatever the meter shows.

**For a first reading,** with the leads set up for a DC voltage, ask Claude for `meter_measure` with `{"function":"dc_volts","range":"auto"}`. It sets the meter and then takes a new reading. Compare the number with the display.

- **What it can set:** `meter_measure` takes `function` (`dc_volts`, `ac_volts`, `dc_current`, `ac_current`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`), `range` in volts, amps or ohms or `"auto"`, `nplc` and `trigger`. Current has ranges of 100 µA, 1 mA, 10 mA, 100 mA, 1 A, 3 A and 10 A (pp. 320 and 322). Frequency takes only `"auto"`. If it needs a fixed voltage range, have Claude send `FREQ:VOLT:RANG` with `command_set`. **`count`** is how many new readings it takes, 1 if left out, and 0 only sets. If a setting didn't take, it reads nothing and says why. Period, temperature and ratio can be read once you've chosen them at the panel. `meter_read` reads the meter as it stands.
- **The input's limits** (pp. 15 to 20). No range is a permission to go up to them, and your leads may allow less:
  - HI to LO: 1000 V DC, or 750 V AC rms with at most 1000 V peak.
  - LO to earth: 500 V peak. HI to earth: 1500 V peak.
  - Between the sense inputs, or from one of them to LO: 200 V peak.
  - The amps jacks: 3 A in one and 10 A in the other, DC or AC (p. 18).
  - On the mains: 300 V AC, and only at an outlet or something plugged in to one (CAT II), never in a distribution panel or fixed wiring. Above 300 V AC, only circuits isolated from the mains.
- **Before you measure hazardous voltages,** the manual asks for a full self-test at the panel with every lead off (p. 15). Beamfind never starts one.
- **Ohms, continuity and diode tests** pass up to about 1 mA through the circuit, more on the low ranges than on the high ones (pp. 162, 242 and 244).
- **A fresh reading is refused if it might never come,** with an external trigger, an endless count or a long delay. `{"trigger":"immediate"}` puts that right. It's also refused while null or dB scaling waits for its first reading, which would become the new zero (pp. 222 and 373). On a 34465A or 34470A, percent and Mx-B scaling (p. 219) have to be off: Beamfind doesn't read numbers in those.
- **Null and scaling change the number.** The result says when either is on. The meter's 9.9E37 is never given as a number: the result says whether it's an overload, an open diode or a scaled result out of bounds. 0 Hz can mean no signal (p. 282).
- **Every measurement gives a 3.3 V pulse at the rear VM Comp connector** (p. 457), the panel's own ones too, and no command stops that. Say in the bench file's `vm_comp` what's connected there.
- **The panel.** Any call may put the meter in remote and end readings running at the panel. Beamfind gives the panel back after each call unless a session holds the meter, and that clears the stored readings (p. 99). <!-- untested: k34461a-panel-back --> If it can't read the meter's function, it doesn't, and the result says so. After Beamfind has connected by itself, press **Local** too if the panel doesn't react. <!-- untested: k34461a-panel-back -->
- **Beamfind notices that somebody used the panel only if a setting changed.** Never use the panel, or another program on the meter's network port, during a call. Beamfind asks for the function right before each setting and each measurement, and sends neither if it can't read it. But nothing stops a change just after that. It reads the settings again after each measurement, and doesn't give a reading during which they changed.

## The HP 34401A

**We haven't tested this on a real 34401A yet.** It was written from the manual. We still have some questions, above all what the amps jack does while the meter is in another function. <!-- untested: hp34401a-amps-jack --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter34401a.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

The pages here are those of the *34401A User's Guide* (34401-90004, Edition 10). It also fits a 34401A with Agilent's or Keysight's name on it, if the meter still calls itself `HEWLETT-PACKARD,34401A` (p. 89). Beamfind reaches it over GPIB, through [an adapter that speaks VXI-11](bench-file.md#an-instrument-behind-a-network-adapter), or over RS-232, through [a USB-serial cable](#its-rs-232-port). Claude adds it with you either way. The rest of this page is about the Fluke 45 family, but its warnings about leads count here too.

**To measure current,** put the lead in the amps jack (I) and LO in series with the circuit, and ask for `{"function":"dc_current"}` or `"ac_current"`. A change into, within or out of current can open that circuit, for a moment or for good, and the result says so. <!-- untested: hp34401a-current --> In `"auto"` the meter also changes its range by itself, during readings too, and nothing says so then. If your circuit can't take that, switch it off first. Take the lead out of the jack when you're done.

**Ask yourself before each change whether something is connected to the amps jack (I),** and tell Claude. By the circuit in HP's service guide, that jack probably conducts to LO in every function, whatever the meter shows. Nobody has measured it. <!-- untested: hp34401a-amps-jack --> Another function or range may also change what's in that path: in current the shunt is 0.1 Ω on the 1 A and 3 A ranges, and 5 Ω on the 10 mA and 100 mA ranges (pp. 217 and 219). **So a lead left in it may short a source through LO, also while the meter is in volts. Take it out, front and rear, before you measure voltage.** The jack sits at about LO's voltage (p. iv).

**For a first reading,** with the leads set up for a DC voltage, ask Claude for `meter_measure` with `{"function":"dc_volts","range":"auto"}`. It sets the meter and then takes a new reading. Compare the number with another meter.

- **What it can set:** `meter_measure` takes `function` (`dc_volts`, `ac_volts`, `dc_current`, `ac_current`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`), `range` in volts, amps or ohms or `"auto"`, `nplc` (0.02, 0.2, 1, 10 or 100 power line cycles, for DC volts, DC current and ohms) and `trigger`. Current has ranges of 10 mA, 100 mA, 1 A and 3 A in DC, and of 1 A and 3 A in AC (p. 18). Frequency takes only `"auto"`. If it needs a fixed voltage range, have Claude send `FREQ:VOLT:RANG` with `command_set`. **`count`** is how many new readings it takes, 1 if left out, and 0 only sets. If a setting didn't take, it reads nothing and says why. Period and ratio can be read once you've chosen them at the panel. `meter_read` reads the meter as it stands.
- **The input's limits** (pp. iii to v). No range is a permission to go up to them, and your leads may allow less:
  - HI to LO: 1000 V DC, or 750 V AC rms with at most 1000 V peak. A sine reaches that peak at 707 V rms.
  - LO to earth: 500 V peak. HI to earth: 1500 V peak.
  - Between the sense inputs, or from one of them to LO: 200 V peak. In ratio they take the reference, and much less can be measured there: 12 V, with sense LO within 2 V of LO (p. 44).
  - The amps jack: 3 A rms. Its two fuses, 3 A at the back and 7 A inside, are rated 250 V (pp. 100 and 217). Replace them only with the same type (p. iii).
  - **On the mains, only HI and LO:** 300 V AC, and only at an outlet or something plugged in to one (CAT II), never in a distribution panel or fixed wiring. **Never the sense inputs or the amps jack:** the manual allows the mains only on HI and LO (pp. iv and v). Above 300 V AC, only circuits isolated from the mains, and none where spikes could pass 2500 V peak.
  - On the 750 V AC range: at most 100 kHz, and at most 8 × 10⁷ V·Hz (p. 219).
- **AC volts doesn't show DC.** It measures only the AC part (p. 219). So a reading near 0 doesn't mean that nothing is there: look in DC volts too. With more than 400 V DC under it, don't use AC volts.
- **Never move the Front/Rear switch with a signal on either side** (p. iii).
- **Ohms, continuity and diode tests** pass up to 1 mA through the circuit: 1 mA on the 100 Ω and 1 kΩ ranges and in both tests, less on the others (p. 216). Switch the circuit off and discharge it first.
- **The diode test stops at about 1.2 V,** 20% above its fixed 1 V range (pp. 61 and 217). Many LEDs need more, so a good one reads as open.
- **How long it takes:** at 100 power line cycles about 4 s for each reading at 50 Hz, half of that for the meter's own zero (pp. 59 and 217). AC volts waits 1 s for each, and 7 s with the 3 Hz filter (p. 81).

**The display stands still while the meter is in remote** (`Rmt` lights, p. 4), where it measures only when Beamfind asks. **So the display can show an old value, 0 V too, while the input is live. Never take it, or one reading by Beamfind, as proof that a circuit is dead.** Beamfind reads only the side that the Front/Rear switch shows (p. 58), and the result says if that's the rear.

- **Over GPIB any call puts it in remote and leaves it there,** and so does the question who it is, which Beamfind asks when it starts and connects. **Only the LOCAL key gives the panel back,** the one marked Shift (p. 2): no command does (p. 178). It stays in remote even after the session that held the meter has released it.
- **Over RS-232 the panel comes back after each call.** While a session holds the meter, it comes back only when the session lets go. If the meter's function can't be read, it doesn't come back, and the result says so: press LOCAL. After a lost answer it can stay in remote too, until the next call or LOCAL.
- **Before you use the panel, have Claude call `bench_release`,** then press LOCAL if `Rmt` is lit. After a setting, Beamfind keeps the meter for the session for three minutes. A change at the panel meanwhile counts as somebody taking the meter back, and settings then wait until you approve `bench_reclaim`.
- **Never use the panel during a call.** Beamfind asks for the function right before each setting and each measurement, and sends neither if it can't read it. But nothing stops a change just after that. It reads the settings again after each measurement, and doesn't give a reading during which they changed. It notices that somebody used the panel only if a setting changed.

**What a reading can and can't say:**

- **`latest` is refused.** The meter can't be asked for its last reading, and what Beamfind orders isn't stored in it (p. 114). `meter_status` has the last one that Beamfind took.
- **`settled` works only in DC volts, DC current and ohms,** and not with dB or dBm. In the other functions take a `burst` and compare its readings.
- **Null, dB and dBm change the number.** The result says when one is on, with null's stored value, dB's stored value or dBm's resistance. Only one of the meter's math operations is on at a time, and min-max and limits change no number (pp. 63, 64 and 69). A change of function switches them off (p. 63).
- **A fresh reading is refused while null or dB may be waiting for its first one,** which would become the stored value (pp. 66 and 67). Beamfind takes a stored 0 for that. Have Claude call `bench_release`, press LOCAL if `Rmt` is lit, and wait for a reading. Or have Claude switch math off.
- **The meter's 9.9E37 is never given as a number.** The result says whether it's an overload or an open circuit. A frequency or period of 0 can mean no signal (p. 61).
- **Every measurement gives a pulse at the rear VM Comp connector,** from 5 V down to 0 for about 2 µs (p. 83), the panel's own ones too. No command stops that. Say in the bench file's `vm_comp` what's connected there.

**If it doesn't answer or won't measure:**

- **A fresh reading is refused if it might never come:** with an external or bus trigger, more than one reading for each call, or a delay of more than 1 s that somebody set. `{"trigger":"immediate"}` puts that right.
- **If another program left it waiting for a trigger, the meter probably answers nothing at all.** It helps to give the trigger, to have that program send a device clear (p. 160), or to switch the meter off and on. The last resets its settings: DC volts, autorange, math off, and trigger and filter as from the factory (p. 101).
- **Interface firmware 2, 3 or 4** may lose replies: service notes of HP's are said to name a GPIB fault in all three (34401A-08) and an RS-232 fault in 3 and 4 (34401A-07). We haven't seen the notes. It's the middle one of the three numbers under REVISION in the SYS MENU (pp. 3 and 89), and `meter_status` says so too.
- **A 34460A or 34461A that calls itself a 34401A is refused.** It can be set to give that name. Choose its own number as its SCPI ID at its panel, connect it by USB or its network port, and use [its own driver](#the-keysight-34461a).

### Its RS-232 port

**Never use it if the meter was changed to give pass/fail signals on pins 1 and 9** of that connector. RS-232 can then damage it (p. 148).

- **The cable.** Between the USB-serial adapter and the meter goes a null-modem cable, with holes at both ends, that crosses the handshake lines too: DTR on pin 4 at each end to DSR on pin 6 at the other, beside data and ground (pp. 149 to 151). **With only three wires the meter hears and never answers:** it sends only while the computer's DTR is on (p. 151).
- **At its panel,** press Shift, then `<` for the menu, and go to E: I/O MENU. 2: INTERFACE has to say RS-232, and then the meter doesn't answer over GPIB (p. 92). Look what 3: BAUD RATE and 4: PARITY say, and give the bench file the same. From the factory it's 9600 baud and even parity with 7 data bits (pp. 148, 163 and 164). Keep that if you can: with parity the meter notices most characters that reach it spoiled. Beamfind doesn't check it on the way back. **300 and 600 baud are too slow for Beamfind's calls,** so it refuses them. 5: LANGUAGE has to say SCPI (p. 94). There are always 2 stop bits.
- **Its GPIB address must not be 31,** also under 1: HP-IB ADDR. With 31 the meter sends readings over RS-232 by itself while it's in local (p. 91).
- **Two of them** both give 0 as their serial number (p. 89), so Beamfind knows them only by their cables. If you swap the cables, it can't tell. Put a label on each.
- **It's slower than over GPIB:** Beamfind waits 0.3 s or more after each setting and each reading, since owners lost lines that came right after a setting or a beep. <!-- untested: hp34401a-line-pause -->

### Other programs on the GPIB bus

- **Between calls they may use the meter.** One that asks something and never reads the answer leaves it in the meter, where it can come out in front of the next one (pp. 115 and 157). So at the start of each call Beamfind asks for the SCPI version and drops whatever comes before it. <!-- untested: hp34401a-old-reply --> If a program changed a setting, the result says so, and during a session's hold it counts as somebody at the panel.
- **During a call, none may talk to the meter.** It could take an answer meant for Beamfind or leave one of its own, and then a reading or an answer could be wrong with nothing to show it. Beamfind asks for the adapter's lock, but that keeps out only other VXI-11 programs, and only if the adapter has one.

## Take a reading

For a meter of the Fluke 45 family named `meter`, ask Claude to call `meter_status`. If both displays are out of current and the leads are set up for voltage, try `meter_measure` with `{"function":"dc_volts","range":"auto"}`. It sets the meter and takes one new reading, or ten with `"count":10`. `meter_read` reads the meter as it stands: `{}` gives one fresh reading, and `{"mode":"burst","count":10,"timeout_s":20}` ten and per-display statistics.

- `fresh` requests a measurement. `latest` reads the display, which may be arbitrarily old in trigger types 2 to 5. Types 4 and 5 allow only `latest`. Set type 1, 2 or 3 to request new readings. Hold or MIN MAX can keep an old value even on a fresh request. **With REL on, a reading of 0 doesn't mean that the input is dead.** Each reading and `meter_status` say when REL, dB, MIN MAX or Touch Hold is on. Check `may_be_arbitrarily_old` and `validity`. `read_at` records when Beamfind received the reply. For `no_data`, it marks when the read attempt ended or Beamfind skipped the sample.
- `settled` looks for three successive primary readings within three counts on one range. A range change restarts that window. Both `settled` and `burst` have a 60 s call budget. A timeout, change of settings or error can cut a series short. Check `partial`, `reason` and the sample count.
- **`range` is `"auto"` or one of the meter's own ranges as a number,** in volts, amps or ohms. Another number is refused, and the refusal has the list. A DMM4020 and an 8808A have 0.2, 2, 20, 200 and 1000 V, 750 at the top in AC, and 200 Ω to 20 MΩ in decades and 100 MΩ (p. 4-22). **A Fluke 45's ranges depend on its rate** (p. 5-25): 0.1 to 100 V in decades at S and 0.3 to 300 V at M and F, for example. So give the rate in the same call. Frequency takes only `"auto"`.
- **`ohms_2w` and `ohms_4w` set the number of wires too,** and `ohms` leaves it. The meter can't be asked for it. So a reading says it only while a session holds the meter since Beamfind set it, and otherwise `ohms`. A Fluke 45 has only two wires. On a DMM4020 in its Fluke 45 mode Beamfind refuses both, since it can't choose the wires there.
- Unknown settings can appear as null.

## Measure current

Measuring current is an ordinary setting: `meter_measure` with `{"function":"dc_current"}`, `"ac_current"` or `"ac_dc_current"`, or `command_set`. Nobody asks you first, so the leads are what protects your circuit.

- **How much each jack takes:** on a DMM4020 the mA jack takes 200 mA, behind a 440 mA fuse, and the 10 A jack 10 A, behind an 11 A fuse (pp. 2-5 and 3-13). On a Fluke 45 it's 100 mA and 10 A (p. 2-6). If you don't know the current, start with the 10 A jack.
- **Treat a lead in a current jack as a short circuit,** whatever function the meter shows. Take it out before the leads go across a voltage.
- **The circuit can open.** The meter is in series with it, so a change into, within or out of current can open it, for a moment or for good. The result says so. On our DMM4020 the circuit in the mA jack opened for about 4 ms each time the range passed between 2 mA and 20 mA. Autorange does that by itself too. If your circuit can't take that, switch it off first.
- **Is the lead where the bench file has it?** On a DMM4020 or 8808A in autorange, a reading in current shows whether the lead is in the 10 A jack. If that doesn't fit `current_jack`, the result says so. Check the leads then: a reading of 0 can also mean that there's no lead. Beamfind can't tell the mA jack from no lead. In a fixed range and on the Fluke 45 profile, `jack` is `not checked`. `meter_status` has what was last seen, and when. We've seen all this on a DMM4020. Nobody has tried it on an 8808A.
- **Fixed ranges:** a DMM4020 takes only those of the jack with the lead (p. 3-14). That's 2 and 10 A for the 10 A jack, and 0.02 and 0.2 A for the mA jack, in DC also 200 µA and 2 mA (p. 4-22). It refuses the others, and the result says so. In its Fluke 45 mode a DMM4020 takes 0.02 and 0.2 A on the mA jack, and 2 and 10 A on the 10 A jack (our bench, 2026-12-20). Of that mode's ranges we know only those, in DC current at rate S. So for everything else Beamfind takes only `"auto"` there. **On a Fluke 45 a fixed range picks the jack:** 10 is the 10 A one, and 0.01 and 0.1, or 0.03 and 0.1 at M and F, are the mA one (pp. 2-5 and 5-25). In autorange it looks at both by itself.

## Panel access and power cycles

**Never recall a stored setup at the panel during a Beamfind call.** A recall can choose another function, current too, between Beamfind's check and its next setting. Prefer `bench_release` to hand the panel back. On the DMM4020 we tested, S1 and then SHIFT gave the panel back from remote. S1 may recall setup 1, which can open or close the circuit. Before pressing S1, check the setup stored in slot 1 against the present wiring or make the circuit safe first. On a physical Fluke 45 use SHIFT (LOCAL) in remote (p. 5-29).

After a power cycle or a change of emulation mode, recheck the leads and `meter_status`. A physical Fluke 45 can load a stored power-up configuration (pp. 3-19 to 3-20). When Beamfind sees the power-on flag it invalidates the identity and remembered settings. It checks identity again before proceeding. If the meter was held in remote, Beamfind treats this as a panel takeover. Reads remain available and further settings need approval of `bench_reclaim` first.

**One lost reply doesn't end your session's hold on the meter.** An open panel menu makes the meter drop commands, so a lost reply can mean that someone is at the panel. Beamfind checks at once. If the meter answers and every setting it compares reads as before, the session goes on, and the result says that a reply was lost. It can't notice a new wire mode, compare limit or print rate set at the panel. The hold ends, and further settings need approval of `bench_reclaim`, if the meter still doesn't answer, if a setting has changed or can't be read, or if it's the second reply lost in the same hold. It also ends if the reply was lost after Beamfind sent a setting and before it had read that setting back, or if the reply could have reported a power cycle.

Turn off print-only mode and close the meter's menus. Beamfind sends `PRINT 0` during link setup on the DMM4020 profile. The Fluke 45 profile lacks that command. Beamfind listens for one second and can miss intermittent output. Disable printing at the panel (Fluke 45 *Users Manual*, p. 5-3). If the line settings are wrong, compare `bench_file_read` with the RS-232 menu and correct just the changed fields through `bench_file_edit`, then `bench_restart` when idle.

## The HP 3456A, behind a network adapter

Beamfind reads this voltmeter from 1982 through a GPIB adapter that speaks VXI-11. [Claude adds it with you](bench-file.md#an-instrument-behind-a-network-adapter). The pages here are those of its *Operating and Service Manual* (03456-90006). **This driver is confirmed.** One real 3456A has been through steps 1 to 18 of its [bench sheet](../bench-sheets/meter3456a.md) (2026-12-28), through an adapter of our own: DC volts up to 9 V and ohms up to 10 kΩ, with two and four wires, matched its display. That holds for every 3456A, since it can't say which firmware it has.

**Nobody has compared AC volts, more than 12 V or more than 12 kΩ yet.** <!-- untested: hp3456a-ac-and-high --> Our meter can't settle all of that: its 100 V range had a fault, and we don't know the cause yet. So compare those with the display, or with a source that you know, before you rely on them. `dvm_measure` says so too. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).

**There are two ways to get a reading:**

| Tool | Effect | What it does |
|---|---|---|
| `dvm_measure` | CONFIGURE | Sets the function, range and speed that Claude asks for, and takes readings with their unit. **It overwrites what you set at the panel.** |
| `dvm_read` | PASSIVE | Takes a reading in whatever the meter is set to. It sends the meter nothing, and the reading has no unit. |
| `dvm_status` | PASSIVE | Checks the adapter, and shows Beamfind's last reading, which terminals the last `dvm_measure` was from, and whether other programs were locked out during the last call. It asks the meter nothing. |

### Measure with a unit

For 1 V to 10 V DC, ask for `dvm_measure` with `{"function":"dc_volts","range":10}`. It needs no approval, only that no other session holds the meter.

- **Check the wiring and the voltage first.** The most the input may see is 1000 V peak in DC volts, 1000 V peak or 700 V rms in AC and AC+DC volts, whichever is less (pp. 1-2, 1-3 and 3-5), and **350 V peak in ohms** (p. 1-4). In AC volts it's also at most 10⁸ V·Hz. The low terminal may be at most 200 V peak from the guard, and the guard 500 V peak from the case (pp. 1-2 and 1-3). These hold on every range. Choosing a range permits nothing.
- **Ohms sends current through your circuit:** 1 mA on the two lowest ranges, less on the others, and up to 9.5 V with nothing connected (p. 1-4). Beamfind doesn't ask you first. Switch the circuit off and discharge it.
- **Functions:** `dc_volts`, `ac_volts`, `ac_dc_volts` (both together, as one rms value), `ohms_2w` and `ohms_4w`. **Ranges:** `"auto"`, or as a number 0.1 (DC only), 1, 10, 100 and 1000 V, or 100 Ω to 1 GΩ (`1e9`) in decades. **Speed:** 0.01, 0.1, 1, 10 or 100 power line cycles.
- **Filter:** on in AC and off otherwise, unless you say. In AC below 400 Hz, the mains included, a reading isn't accurate without it (p. 3-9). In DC it takes off noise at the power line's frequency, and adds up to 2 µV of error on the ranges to 10 V and 200 µV above (p. 1-3, with a misprint). The meter can't use it in ohms (p. 1-5).
- **Auto zero:** on, unless you say. Off, the meter measures its own zero only when a setting changes, not with each reading (p. 3-8). **`dvm_measure` sends the settings for each reading, so there it makes little difference.** It counts for `dvm_read` afterwards: about twice as many readings (p. 3-12), and an input that isn't switched for each one, which suits circuits of high impedance (p. 3-8). While the temperature stays within 1 °C it adds up to 10 µV of error on the DC ranges to 10 V, 1 mV on the two above, and nothing in AC (pp. 1-3 and 1-4). In ohms see p. 1-5: with 4 wires a change of the leads isn't corrected any more.
- **How long it takes:** about 1.4 s for each reading at 10 power line cycles and 5 s at 100, and with the filter 0.8 s more in AC and 0.65 s in DC (p. 3-11). Each call takes about 1 s more at its start, so that no measurement from before is still under way. <!-- untested: hp3456a-quick-first --> The first call on a connection first waits for one reading, up to 5 s. No new reading begins after 60 s.
- **What you chose at the panel is gone.** Beamfind can't ask the meter what it was, so it can't warn you or put it back. That includes math, ratio, the filter, auto zero, the settling delay, the readings per trigger and reading storage, which are off or at their usual values now.
- **Afterwards the meter measures by itself,** in the function, range, speed, filter and auto zero of the call. Its panel is locked but for **LOCAL**, which gives it back to you (p. 3-19).
- **Front or rear terminals:** each result says which ones the meter measured, by its FRONT/REAR switch (p. 3-27), and tells you if the switch has moved since the last `dvm_measure`. On the wrong side a reading looks like any other, but comes from the terminals that your leads aren't on. If the meter doesn't answer, the reading still counts, and `terminals` is null. `dvm_read` can't tell, since it sends the meter nothing.
- **Leave the panel alone during the call.** A key pressed then could change a reading, and Beamfind can't notice.
- **The meter confirms no setting.** An E and a number on its display (p. 3-4) means that it refused something. The manual doesn't say whether it can still measure then, in other settings than asked. So look at the display: does it show the function, and no error? <!-- untested: hp3456a-refused-code -->
- **If the connection breaks,** the meter may be left waiting for a trigger. Press **LOCAL**, then **INT**, or call `dvm_measure` again.

### Read what the panel shows

With `dvm_read` you set everything at the panel, which stays yours the whole time. After a `dvm_measure`, **LOCAL** unlocks its keys.

- **A reading is a number without a unit.** The meter sends `+1.234567E+0`, whether that's volts, ohms, a ratio or the result of its math (p. 3-25). So Claude asks you what the panel shows. If you change the function, say so: Beamfind can't notice.
- **`dvm_read` with `fresh`** drops the reading that waits in the meter and gives the next one, so it takes two measurements. At 100 power line cycles that's 7 s or more. It may have begun before the call, so wait for one measurement after a change. `latest` gives the one that waits, of unknown age. `burst` takes several fresh ones. `settled` is refused, since the meter doesn't say its range.
- **In Hold, or with a single or external trigger,** no new reading comes by itself. The call ends after 10 to 20 s and says so. Press **LOCAL** if the REMOTE light is on, then **INT** (p. 3-8). A long settling delay looks the same, and so does a meter that's off or at another address than `link` says.
- **Overload** is reported as overload, never as a number.
- **A negative value in ohms** is no resistance. With nothing connected, or beyond the range, a healthy meter gives an overload. A large negative value there means that its high ranges may have a fault. Measure a known voltage on the 100 V range then: the 100 V, 1000 V, 100 megohm and 1 gigohm ranges share one divider (p. 8-18). With a smaller one, check that the circuit is off, and in 4-wire ohms the sense leads (p. 8-17). `dvm_measure` says so too.
- **A reading can come damaged,** if one is waiting in the meter just when it's sent settings: 3 of 61 did, with a wrong character (2026-12-25). `dvm_measure` throws those away, and `dvm_read` drops one after it. If a damaged one still comes, the call says so: read again. **If another program sends the meter settings while you read,** a wrong digit could come too, and Beamfind couldn't notice.
- **The output has to be as it is from power-on:** in text, with the end signal (EOI) on (p. 3-25). If a program has changed that, no reading gets through. Switching the meter off and on puts it back, and clears its stored readings and program.
- **Several readings per trigger** are refused. Store 1 in the register N RDGS/TRIG at the panel (p. 3-11).

## The HP 3457A, behind a network adapter

**We haven't tested this on a real 3457A yet.** It was written from the manual. The main question is whether each request starts a new measurement, as the manual says. <!-- untested: hp3457a-request-starts --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench sheet](../bench-sheets/meter3457a.md).

Beamfind reaches this 6½ digit multimeter through a GPIB adapter that speaks VXI-11. [Claude adds it with you](bench-file.md#an-instrument-behind-a-network-adapter). The pages here are those of its *Operating Manual* (03457-90003).

**Save its calibration first,** with a program made for that. It's in a memory that a battery keeps. **Such a program can't run beside Beamfind,** since both use the same adapter. Take the meter out of the bench file meanwhile, or stop the service. Beamfind never sends the commands that reach the calibration.

| Tool | Effect | What it does |
|---|---|---|
| `dmm_measure` | CONFIGURE | Sets the function, and the range, speed and autozero that Claude asks for, checks what the meter can tell of them, and takes new readings with their unit. |
| `dmm_read` | PASSIVE | Takes new readings in whatever the meter is set to, without a unit. |
| `dmm_status` | PASSIVE | Shows the range, speed, autozero, math, trigger, terminals and errors, and Beamfind's last reading. |

**The meter can't say which function it's in.** So `dmm_measure` always sets one, and sends it again before each reading. What `dmm_read` gives is only a number: tell Claude what the display shows.

- **Check the wiring and the voltage first.** At most 450 V peak between HI and LO, and from either to earth. **The ohms sense terminals take 350 V peak** (p. 3-1). These hold on every range.
- **Ohms sends current through your circuit.** Beamfind doesn't ask you first. Switch the circuit off and discharge it.
- **Current** goes through the I terminal and LO, in series with your circuit: at most 1.5 A, from a source of at most 250 V, behind a 1.5 A fuse (pp. 3-1, 3-18). It's an ordinary setting, so nobody asks you first. A change into or out of it may open your circuit. <!-- untested: hp3457a-current-path -->
- **Functions:** `dc_volts`, `ac_volts`, `ac_dc_volts`, `ohms_2w`, `ohms_4w`, `dc_current`, `ac_current`, `ac_dc_current`, `frequency` and `period`. **Ranges** (p. 4-62): `"auto"`, or 0.03 to 300 V in decades, 30 Ω to 30 MΩ (`3e7`) in decades and 3 GΩ (`3e9`), 0.0003 to 0.3 A in decades and 1.5 A for DC, and 0.03, 0.3 and 1 A for AC. For frequency and period the range is the signal's size, and `signal` says whether it's a voltage or a current.
- **Speed:** `line_periods` is how many periods of the mains each measurement takes, 0.0005 to 100. From 1 on it gives 6½ digits. The seventh and a half, which the meter keeps in a register, isn't read.
- **AC below 400 Hz** needs the slow setting, which is what you get. With `lowest_hz` 400 it's faster (p. 4-9).
- **Math and the fixed input:** `dmm_measure` switches math off, and in ohms the 10 MΩ of FIXEDZ, which would be measured too (p. 4-56). The notes say what was on. `MATH CONT` at the panel brings math back.
- **At its fastest speeds,** about 0.1 line periods and below, its readings can take the place of its answers (p. 3-29). `dmm_read` and `dmm_status` then end with an error that says so, and so may the first call after Beamfind connects. `dmm_measure` puts the meter on hold first. <!-- untested: hp3457a-answers-replaced -->
- **Its own memory:** `dmm_measure` switches it off and leaves the stored readings there. `MEM CONT` at the panel goes on with it, and `MEM FIFO` or `MEM LIFO` erases them (p. 4-79). While it holds some, `dmm_read` reads nothing, since a request would take one out for good (p. 3-37). <!-- untested: hp3457a-memory-empty -->
- **Front or rear:** each reading says which. Beamfind never switches them.
- **A card in the rear slot** (44491A or 44492A): Beamfind doesn't use its channels. While it has a list of channels to scan, you get only the status, because each measurement could switch a relay (p. 4-131).
- **"It isn't calibrated" or "it needs its autocal":** the readings are given, but compare them with another meter. Autocal is started at the panel, with every lead off. <!-- untested: hp3457a-calibration-bits -->

**The panel:** leave it alone during a call. Beamfind can't notice a function that's chosen within one reading. After any call it's locked but for LOCAL. `dmm_measure` leaves the meter measuring by itself. If the connection breaks, its display may stand still: press LOCAL, and then TRIG AUTO, or call `dmm_measure` again.

## The HP 3478A, behind a network adapter

**We haven't tested this on a real 3478A yet.** It was written from the manuals. We still have some questions, above all whether the meter tells its settings while it waits in hold, which `dmm_measure` relies on. If it doesn't, that ends with an error and gives no number. <!-- untested: hp3478a-b-in-hold --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench sheet](../bench-sheets/meter3478a.md), so that we can improve the driver.

Beamfind reaches this 5½ digit multimeter through a GPIB adapter that speaks VXI-11. [Claude adds it with you](bench-file.md#an-instrument-behind-a-network-adapter). The pages here are those of its *Operator's Manual* (03478-90000), and SM is its *Service Manual* (03478-90001).

**Before you connect it:**

- **Turn the CAL ENABLE switch at the front off,** with a small screwdriver. Its slot upright is on (p. 10). It protects the calibration, which is in a memory that a battery keeps. If it's on, every result says so. <!-- untested: hp3478a-cal-switch -->
- **Don't use Beamfind while another program reads or restores the calibration.** Beamfind itself never sends the commands for that. To back the calibration up, use a program made for it.
- **Look at the A terminal.** It probably conducts to LO in every function, whatever the meter shows. A lead left there shorts what it touches, until the fuse blows. <!-- untested: hp3478a-a-terminal -->

| Tool | Effect | What it does |
|---|---|---|
| `dmm_measure` | CONFIGURE | Sets the function, range, digits and autozero that Claude asks for, checks that the meter took them, and takes new readings. |
| `dmm_read` | PASSIVE | Takes new readings in whatever the meter is set to. |
| `dmm_status` | PASSIVE | Shows the function, range, digits, autozero, trigger, terminals, the CAL ENABLE switch and Beamfind's last reading. |

**Every reading has its unit,** since Beamfind asks the meter for its settings before and after each one. If they changed meanwhile, that reading isn't given.

- **Check the wiring and the voltage first.** At most 303 V rms or 450 V peak between HI and LO, and 500 V peak from either to earth (p. 80). **In ohms at most 350 V peak** (p. 81). These hold on every range. Choosing a range permits nothing.
- **Ohms sends current through your circuit:** 1 mA on the ranges up to 3 kΩ, less on the others, and up to 6.5 V with nothing connected (p. 81). Beamfind doesn't ask you first. Switch the circuit off and discharge it.
- **Current** goes through the A terminal and LO, in series with your circuit: at most 3 A, from a source of less than 250 V, behind a 3 A fuse (p. 81). It's an ordinary setting, so nobody asks you first. **Switch the circuit off and take every other lead off the front before you connect it** (p. 11): one that's still on your circuit can short the source.
- **With autozero off, `ohms_4w` keeps the zero of the old leads** (p. 9). After you change them, have Claude measure with autozero on.
- **Every measurement gives a pulse at the rear Voltmeter Complete connector** (p. 34), the panel's own ones too. A scanner that's wired to it may switch on each one. Say in the bench file's `vm_comp` what's connected there.
- **Functions:** `dc_volts`, `ac_volts`, `ohms_2w`, `ohms_4w`, `dc_current` and `ac_current`. **Ranges:** `"auto"`, or as a number 0.03 (DC only), 0.3, 3, 30 and 300 V, 30 Ω to 30 MΩ (`3e7`) in decades, or 0.3 and 3 A (p. 59). **Digits:** 5.5, 4.5 or 3.5. What the call leaves out stays as it was. But another function without a range gets autorange, so that no old range goes along unnoticed.
- **How long it takes:** about half a second for each reading at 5½ digits. In AC it's 1 s, and 0.6 s more for each change of range (p. 81). The first call on a connection listens for up to 3 s first. <!-- untested: hp3478a-listen-first --> `dmm_read` throws one reading away, since it may have begun before the call. <!-- untested: hp3478a-first-dropped --> No new reading begins after about 50 s.
- **Front or rear terminals:** each reading says which, by the Front/Rear switch. In is the rear. On the wrong side a reading looks like any other. The rear has no terminal for current (SM 3-3), so a current reading from there isn't given. <!-- untested: hp3478a-rear-current -->
- **"Its calibration is in doubt":** the meter found an error in its calibration memory. Its display said UNCALIBRATED as it was switched on, and its battery may be empty. The readings are given, but compare them with another meter before you rely on them. The meter doesn't say which range it's about.

**The panel:**

- **Leave it alone during a call.** Beamfind notices a setting that changed, but not one that was changed and put back within one reading.
- **After any call it's locked but for LOCAL** (p. 45), and the REM sign is on. **Press LOCAL without the blue SHIFT key:** after SHIFT it begins a calibration (SM 3-6), which the CAL ENABLE switch stops. <!-- untested: hp3478a-panel -->
- **`dmm_measure` changes what you set there.** Its result has the settings from before and after. The meter then measures by itself.
- **In hold, or after SGL TRIG,** `dmm_read` takes nothing and says so. Press LOCAL, then INT TRIG, or have Claude use `dmm_measure`.
- **If the connection breaks,** the meter may be left in hold, where its display stands still. Press LOCAL, then INT TRIG, or call `dmm_measure` again.
