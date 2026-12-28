# Using the meter

This page is about the Fluke 45 family on a serial cable. The [Keysight 34461A](#the-keysight-34461a), the [HP 34401A](#the-hp-34401a) and the [HP 3456A](#the-hp-3456a-behind-a-network-adapter) have sections of their own. **[Siglent's SDM3045X, SDM3055 and SDM3065X](siglent-sdm.md), [Keithley's 197, 175, 195 and 195A](keithley-197-195.md) and the [Keithley 2000](keithley-2000.md) have pages of their own.**

**Check the wiring first.** Isolate the circuit before moving leads. Connect voltage leads across the load and the current input in series. Never place a current input across a source. Never wire both current jacks. Use only the USB-serial cable on the DB-9. Check the meter's ratings, fuses and the effect of opening or closing the circuit. Isolate and discharge the circuit before resistance, continuity or diode tests. These settings pass measuring current without needing marked approval.

In `[units.meter]` record the jack actually wired as `current_jack = "10A"`, `"mA"` or `"none"`. Set `wiring_date` to the date you checked it. Describe the voltage leads, current path and DB-9 connection in `[units.meter.wiring]` under `volts`, `current` and `connector`, including unused inputs. Check the [example](../deploy/bench.example.toml) against your own setup.

**`bench_safe` and `beamfind safe` skip the meter.** They request a stop on switchable outputs on other instruments. The meter has no output-off tool. A stop doesn't disconnect its leads, change its function or stop the test current.

**To add a meter,** Claude first calls `bench_identify_port`, which needs your approval each time. It opens the port you approve, sends Ctrl-C, asks the meter who it is and closes the port. If you haven't read the speed in the meter's menu, the prompt can list all the speeds it has. Beamfind then sends one Ctrl-C at each, in that order, until the meter answers. Opening it raises DTR and RTS, which resets some boards, so check that the cable goes to the meter.

**The cable.** We use the USB cable that came with our DMM4020, straight from the computer to the meter. Tektronix lists a USB to RS-232 cable as part 174-5813-00 (DMM4020 *Users Manual* 077-0364-02, p. 1-14). An ordinary USB-serial adapter needs a crossed (null-modem) cable between it and the meter, one that joins only pins 2, 3 and 5. The DMM4020 also has +5 V on pin 1 and its trigger output and input on pins 6 and 9 (p. 3-17). It must be crossed, because the DMM4020 receives on pin 2 and sends on pin 3, as a PC does, and the Fluke 45's manual accepts a cable made to join two PCs (Fluke 45 *Users Manual*, p. 5-4). We haven't tried that, and we don't know which cable the 8808A needs. <!-- untested: fluke45-cable -->

| Tool | Effect | What to check |
|---|---|---|
| `meter_status` | PASSIVE | Identity, profile, panel state, both displays, declared jack, last probe and any mismatch. The last reading is saved. This call takes no new sample. |
| `meter_read` | PASSIVE | Readings, validity, time, possible age and any reason the series ended early |
| `meter_configure` | CONFIGURE | At most one function change, then wire mode, any `DBCLR`, range or autorange, rate, the remaining modifiers and trigger. Compare `sent`, `stopped` and the settings read back. |
| `meter_current_path` | ENERGIZE, marked | A change that can open or close the circuit. Each call needs approval, even under a grant. |

`meter_configure` sends `DBCLR` for `db="off"` or to switch between dB and dB power. `meter_current_path` sends it for `clear="db"`. It also clears REL and MIN MAX (DMM4020 manual, p. 4-19, Fluke 45 *Users Manual*, p. 5-23). If either held the range fixed, the simulator restores autorange. Check the range on the meter even if the call stopped early.

## The Keysight 34461A

**We haven't tested this on a real 34461A yet.** It was written from Keysight's manual. We still have some questions, above all whether a circuit in an amps jack stays closed as the function changes. <!-- untested: k34461a-no-current --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter34461a.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

The pages here are those of the *Truevolt Series Operating and Service Guide* (34460-90901, Edition 13). The meter connects by USB or by [its own network port](bench-file.md#an-instrument-on-its-own-network-port). The network way is from the manual too (p. 403). <!-- untested: k34461a-network --> VXI-11 is on when the meter leaves the factory. If you switched it off, a change there counts only after you've switched the meter off and on (p. 145). The rest of this page is about the Fluke 45 family, but its warnings about leads count here too.

**Beamfind has no command that selects current on this meter, and it doesn't measure in it.** The manual doesn't say whether a circuit in an amps jack stays closed when the function, the range or the control changes. <!-- untested: k34461a-no-current --> So if the meter is in current, or its function can't be read, `meter_status` and `meter_read` with `{"mode":"latest"}` still work, and every setting and new measurement is refused. Choose another function at the meter when the circuit can take it. The amps jacks sit at about LO's voltage unless a fuse is open (p. 18), so a lead there may conduct whatever the meter shows.

**For a first reading,** with the leads set up for a DC voltage, ask Claude for `meter_configure` with `{"function":"dc_volts","range":"auto"}`, then `meter_read`. Compare the number with the display.

- **What it can set:** `meter_configure` takes `function` (`dc_volts`, `ac_volts`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`), `range` in volts or ohms or `"auto"`, `nplc` and `trigger`. Period, temperature and ratio can be read once you've chosen them at the panel.
- **The input's limits** (pp. 15 to 20). No range is a permission to go up to them, and your leads may allow less:
  - HI to LO: 1000 V DC, or 750 V AC rms with at most 1000 V peak.
  - LO to earth: 500 V peak. HI to earth: 1500 V peak.
  - Between the sense inputs, or from one of them to LO: 200 V peak.
  - On the mains: 300 V AC, and only at an outlet or something plugged in to one (CAT II), never in a distribution panel or fixed wiring. Above 300 V AC, only circuits isolated from the mains.
- **Before you measure hazardous voltages,** the manual asks for a full self-test at the panel with every lead off (p. 15). Beamfind never starts one.
- **Ohms, continuity and diode tests** pass up to about 1 mA through the circuit, more on the low ranges than on the high ones (pp. 162, 242 and 244).
- **A fresh reading is refused if it might never come,** with an external trigger, an endless count or a long delay. `{"trigger":"immediate"}` puts that right. It's also refused while null or dB scaling waits for its first reading, which would become the new zero (pp. 222 and 373).
- **Null and scaling change the number.** The result says when either is on. The meter's 9.9E37 is never given as a number: the result says whether it's an overload, an open diode or a scaled result out of bounds. 0 Hz can mean no signal (p. 282).
- **Every measurement gives a 3.3 V pulse at the rear VM Comp connector** (p. 457), the panel's own ones too, and no command stops that. Say in the bench file's `vm_comp` what's connected there.
- **The panel.** Any call may put the meter in remote and end readings running at the panel. Beamfind gives the panel back after each call unless a session holds the meter, and that clears the stored readings (p. 99). <!-- untested: k34461a-panel-back --> In current it doesn't, since the panel might then start measuring by itself. <!-- untested: k34461a-no-current --> Press **Local** when the circuit can take it. After Beamfind has connected by itself, press **Local** too if the panel doesn't react. <!-- untested: k34461a-panel-back -->
- **Beamfind notices that somebody used the panel only if a setting changed.** Never use the panel, or another program on the meter's network port, during a call. Beamfind asks for the function right before each setting and each measurement, but nothing stops a change to current just after that. It reads the settings again after each measurement, and doesn't give a reading during which they changed.

## The HP 34401A

**We haven't tested this on a real 34401A yet.** It was written from the manual. We still have some questions, above all what the amps jack does while the meter is in another function. <!-- untested: hp34401a-amps-jack --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter34401a.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

The pages here are those of the *34401A User's Guide* (34401-90004, Edition 10). It also fits a 34401A with Agilent's or Keysight's name on it, if the meter still calls itself `HEWLETT-PACKARD,34401A` (p. 89). Beamfind reaches it over GPIB, through [an adapter that speaks VXI-11](bench-file.md#an-instrument-behind-a-network-adapter), or over RS-232, through [a USB-serial cable](#its-rs-232-port). Claude adds it with you either way. The rest of this page is about the Fluke 45 family, but its warnings about leads count here too.

**Beamfind has no command that selects current on this meter, and it doesn't measure in it.** If the meter is in current, or its function can't be read, `meter_status` still works, and every setting and new measurement is refused. <!-- untested: hp34401a-no-current --> Choose another function at the meter when the circuit can take it.

**Ask yourself before each change whether something is connected to the amps jack (I),** and tell Claude. By the circuit in HP's service guide, that jack probably conducts to LO in every function, whatever the meter shows. Nobody has measured it. <!-- untested: hp34401a-amps-jack --> Another function or range may also change what's in that path: in current the shunt is 0.1 Ω on the 1 A and 3 A ranges, and 5 Ω on the 10 mA and 100 mA ranges (pp. 217 and 219). **So a lead left in it may short a source through LO, also while the meter is in volts. Take it out, front and rear, before you measure voltage.** The jack sits at about LO's voltage (p. iv).

**For a first reading,** with the leads set up for a DC voltage, ask Claude for `meter_configure` with `{"function":"dc_volts","range":"auto"}`, then `meter_read`. Compare the number with another meter.

- **What it can set:** `meter_configure` takes `function` (`dc_volts`, `ac_volts`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`), `range` in volts or ohms or `"auto"`, `nplc` (0.02, 0.2, 1, 10 or 100 power line cycles, for DC volts and ohms) and `trigger`. Period and ratio can be read once you've chosen them at the panel.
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

**The display stands still while the meter is in remote** (`Rmt` lights, p. 4), where it measures only when Beamfind asks. **So the display can show an old value, 0 V too, while the input is live. Never take it, or one reading by Beamfind, as proof that a circuit is dead.** Beamfind reads only the side that the Front/Rear switch shows (p. 58).

- **Over GPIB any call puts it in remote and leaves it there,** and so does the question who it is, which Beamfind asks when it starts and connects. **Only the LOCAL key gives the panel back,** the one marked Shift (p. 2): no command does (p. 178). It stays in remote even after the session that held the meter has released it.
- **Over RS-232 the panel comes back after each call.** While a session holds the meter, it comes back only when the session lets go. In current it doesn't come back, since the meter would then start measuring by itself. <!-- untested: hp34401a-no-current --> The result says so: press LOCAL when the circuit can take it. After a lost answer it can stay in remote too, until the next call or LOCAL.
- **Before you use the panel, have Claude call `bench_release`,** then press LOCAL if `Rmt` is lit. After a setting, Beamfind keeps the meter for the session for three minutes. A change at the panel meanwhile counts as somebody taking the meter back, and settings then wait until you approve `bench_reclaim`.
- **Never use the panel during a call.** Beamfind asks for the function right before each setting and each measurement, but nothing stops a change to current just after that. It reads the settings again after each measurement, and doesn't give a reading during which they changed. It notices that somebody used the panel only if a setting changed.

**What a reading can and can't say:**

- **`latest` is refused.** The meter can't be asked for its last reading, and what Beamfind orders isn't stored in it (p. 114). `meter_status` has the last one that Beamfind took.
- **`settled` works only in DC volts and ohms,** and not with dB or dBm. In the other functions take a `burst` and compare its readings.
- **Null, dB and dBm change the number.** The result says when one is on, with null's stored value, dB's stored value or dBm's resistance. Only one of the meter's math operations is on at a time, and min-max and limits change no number (pp. 63, 64 and 69). A change of function switches them off (p. 63).
- **A fresh reading is refused while null or dB may be waiting for its first one,** which would become the stored value (pp. 66 and 67). Beamfind takes a stored 0 for that. Have Claude call `bench_release`, press LOCAL if `Rmt` is lit, and wait for a reading. Or have Claude switch math off.
- **The meter's 9.9E37 is never given as a number.** The result says whether it's an overload or an open circuit. A frequency or period of 0 can mean no signal (p. 61).
- **Every measurement gives a pulse at the rear VM Comp connector,** from 5 V down to 0 for about 2 µs (p. 83), the panel's own ones too. No command stops that. Say in the bench file's `vm_comp` what's connected there.

**If it doesn't answer or won't measure:**

- **A fresh reading is refused if it might never come:** with an external or bus trigger, more than one reading for each call, or a delay of more than 1 s that somebody set. `{"trigger":"immediate"}` puts that right.
- **If another program left it waiting for a trigger, the meter probably answers nothing at all.** It helps to give the trigger, to have that program send a device clear (p. 160), or to switch the meter off and on. The last resets its settings: DC volts, autorange, math off, and trigger and filter as from the factory (p. 101).
- **Interface firmware 2, 3 or 4** may lose replies: service notes of HP's are said to name a GPIB fault in all three (34401A-08) and an RS-232 fault in 3 and 4 (34401A-07). We haven't seen the notes. It's the middle one of the three numbers under REVISION in the SYS MENU (pp. 3 and 89), and `meter_status` says so too.
- **A 34461A that calls itself a 34401A is refused.** It can be set to give that name. Choose 34461A as its SCPI ID at its panel, connect it by USB, and use [its own driver](#the-keysight-34461a).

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

For a meter of the Fluke 45 family named `meter`, ask Claude to call `meter_status`. If both displays are out of current and the leads are set up for voltage, try `meter_configure` with `{"function":"VDC","autorange":true}`. Check the settings, then use `meter_read` with `{}` for one fresh reading, or `{"mode":"burst","count":10,"timeout_s":20}` for ten samples and per-display statistics.

- `fresh` requests a measurement. `latest` reads the display, which may be arbitrarily old in trigger types 2 to 5. Types 4 and 5 allow only `latest`. Set type 1, 2 or 3 to request new readings. Hold or MIN MAX can keep an old value even on a fresh request. **With REL on, a reading of 0 doesn't mean that the input is dead.** Each reading and `meter_status` say when REL, dB, MIN MAX or Touch Hold is on. Check `may_be_arbitrarily_old` and `validity`. `read_at` records when Beamfind received the reply. For `no_data`, it marks when the read attempt ended or Beamfind skipped the sample.
- `settled` looks for three successive primary readings within three counts on one range. A range change restarts that window. Both `settled` and `burst` have a 60 s call budget. A timeout, change of settings or error can cut a series short. Check `partial`, `reason` and the sample count.
- Unknown settings can appear as null. For resistance, the wire mode is only the last mode Beamfind sent. A previous probe tells you where the lead appeared to be at that time.

## Review a current path change

Entering current on either display can close a circuit. Leaving can open it. A primary function change can also clear the secondary. For `meter_current_path`, compare `expect` with both display functions (`off` for an unused secondary). Verify `profile`, the declared `jack` and `wiring_mismatch` against status and the physical leads. Check `current_path` for `enters`, `leaves`, `changes function`, `changes range` or `changes rate`. Adding or clearing one current function counts even if another stays on.

**The DMM4020 profile has two 10 A exceptions** for DC and AC current. They also apply to the 8808A on that profile. Entering or leaving combined AC+DC current always needs approval. <!-- untested: fluke45-probe-acdc -->

1. **Unmarked entry** through `meter_configure` needs `10A` declared and no recorded or unreadable mismatch. The primary can start measuring current **before the probe**. A wrong declaration can switch the mA circuit. Secondary entry also needs a primary measuring DC or AC current and a probe confirming 10 A **before the change**.
2. Leaving current without approval needs a successful probe **before** the change, even when clearing the secondary. A successful probe suffices for leaving alone, regardless of the declaration or a past mismatch. If a step both leaves and enters current, both rules apply.

**Marked entry** through `meter_current_path` needs your approval in the prompt and can proceed without a probe. On this profile, it probes only after the meter accepts a change to DC or AC current on the primary with `10A` declared. It never probes for secondary entry.

The probe needs a primary DC or AC current function in the same call, with REL and MIN MAX off. It tries a range available only on the 10 A jack, reads the range and function, and attempts to restore the previous range or autorange. `command_set` never probes. Range and rate changes on this profile are ordinary settings even in current. Switching mA ranges briefly broke the circuit on the bench (about 4 ms).

Stop and check the leads on a mismatch or inconclusive probe. A confirmed mismatch against `10A` blocks further unmarked entry. An approved entry with `wiring_mismatch: true` can continue after a confirmed mismatch. Beamfind tries to save mismatches for the meter's name, serial, jack and wiring date. An unreadable record counts as a mismatch. Beamfind tries to copy it aside and replace it. If saving a new mismatch fails, the record may last only until restart. After checking the wiring, approve a `bench_file_edit` that changes `current_jack` or `wiring_date`, then run `bench_restart` when idle. A saved record for a different jack or date no longer applies. If Beamfind couldn't replace an unreadable file, it still counts as a mismatch on restart.

**The Fluke 45 profile has no 10 A exceptions.** Autorange can switch current inputs and some range codes depend on rate (Fluke 45 *Users Manual*, pp. 2-5 and 5-25). With current on either display, changing the range or rate needs approval. The marked tool accepts a function, a clear, a range code, autorange on or a rate. A function can include a rate and a primary function can also include a range or autorange.

With current on, no tool sends `FIXED`, `REL`, `RELSET`, `MIN`, `MAX`, `MINSET`, `MAXSET`, `DB` or `DBPOWER` on this profile. Use the meter's panel or leave current measurement with `meter_current_path` before applying the setting. The marked tool can clear the secondary, REL, MIN MAX or dB. `SET` appears as a suffix. There is no standalone `SET` command. `MNMX` and `MNMXSET` are unavailable on this profile even after clearing current. Use the panel, or leave current and use the supported MIN and MAX commands (Fluke 45 *Users Manual*, pp. 5-23 to 5-25).

## Panel access and power cycles

**Never recall a stored setup at the panel during a Beamfind call.** A recall just before a setting can change the current path after Beamfind checked it. Prefer `bench_release` to hand the panel back. On the DMM4020 we tested, only SHIFT and the S keys worked in remote. S1 showed the key icon with the panel still locked, then SHIFT restored local control. S1 may recall setup 1, which can open or close the circuit. For example, recalling a voltage setup while measuring current can open the circuit. Before pressing S1, check the setup stored in slot 1 against the present wiring or make the circuit safe first. On a physical Fluke 45 use SHIFT (LOCAL) in remote (p. 5-29).

After a power cycle or a change of emulation mode, recheck the leads and `meter_status`. A physical Fluke 45 can load a stored power-up configuration (pp. 3-19 to 3-20). When Beamfind sees the power-on flag it invalidates the identity and remembered settings. It checks identity again before proceeding. An approved change encountering that flag at the start needs a new call. If the meter was held in remote, Beamfind treats this as a panel takeover. Reads remain available and further settings need approval of `bench_reclaim` first.

**One lost reply doesn't end your session's hold on the meter.** An open panel menu makes the meter drop commands, so a lost reply can mean that someone is at the panel. Beamfind checks at once. If the meter answers and every setting it compares reads as before, the session goes on, and the result says that a reply was lost. It can't notice a new wire mode, compare limit or print rate set at the panel. The hold ends, and further settings need approval of `bench_reclaim`, if the meter still doesn't answer, if a setting has changed or can't be read, or if it's the second reply lost in the same hold. It also ends if the reply was lost after Beamfind sent a setting and before it had read that setting back, or if the reply could have reported a power cycle.

Turn off print-only mode and close the meter's menus. Beamfind sends `PRINT 0` during link setup on the DMM4020 profile. The Fluke 45 profile lacks that command. Beamfind listens for one second and can miss intermittent output. Disable printing at the panel (Fluke 45 *Users Manual*, p. 5-3). If the line settings are wrong, compare `bench_file_read` with the RS-232 menu and correct just the changed fields through `bench_file_edit`, then `bench_restart` when idle.

## The HP 3456A, behind a network adapter

Beamfind reads this voltmeter from 1982 through a GPIB adapter that speaks VXI-11. [Claude adds it with you](bench-file.md#an-instrument-behind-a-network-adapter). The pages here are those of its *Operating and Service Manual* (03456-90006). **It has read one real meter,** in DC volts from 0.01 to 100 power line cycles, through an adapter of our own (2026-12-25). It has read ohms too (2026-12-28), but nobody compared those with its display. AC and the panel's part in it haven't been checked yet, so the driver isn't confirmed.

**There are two ways to get a reading:**

| Tool | Effect | What it does |
|---|---|---|
| `dvm_measure` | CONFIGURE | Sets the function, range and speed that Claude asks for, and takes readings with their unit. **It overwrites what you set at the panel.** |
| `dvm_read` | PASSIVE | Takes a reading in whatever the meter is set to. It sends the meter nothing, and the reading has no unit. |
| `dvm_status` | PASSIVE | Checks the adapter, and shows Beamfind's last reading, which terminals the last `dvm_measure` was from, and whether other programs were locked out during the last call. It asks the meter nothing. |

### Measure with a unit

For 1 V to 10 V DC, ask for `dvm_measure` with `{"function":"VDC","range":"10V"}`. It needs no approval, only that no other session holds the meter.

- **Check the wiring and the voltage first.** The most the input may see is 1000 V peak in DC volts, 1000 V peak or 700 V rms in AC and AC+DC volts, whichever is less (pp. 1-2, 1-3 and 3-5), and **350 V peak in ohms** (p. 1-4). In AC volts it's also at most 10⁸ V·Hz. The low terminal may be at most 200 V peak from the guard, and the guard 500 V peak from the case (pp. 1-2 and 1-3). These hold on every range. Choosing a range permits nothing.
- **Ohms sends current through your circuit:** 1 mA on the two lowest ranges, less on the others, and up to 9.5 V with nothing connected (p. 1-4). Beamfind doesn't ask you first. Switch the circuit off and discharge it.
- **Functions:** `VDC`, `VAC`, `VACDC` (both together, as one rms value), `OHMS_2WIRE` and `OHMS_4WIRE`. **Ranges:** `auto`, `100mV` (DC only), `1V`, `10V`, `100V` and `1000V`, or `100ohm` to `1Gohm`. **Speed:** 0.01, 0.1, 1, 10 or 100 power line cycles.
- **Filter:** on in AC and off otherwise, unless you say. In AC below 400 Hz, the mains included, a reading isn't accurate without it (p. 3-9). In DC it takes off noise at the power line's frequency, and adds up to 2 µV of error on the ranges to 10 V and 200 µV above (p. 1-3, which names 10 V twice, the second time surely for 100 V). The meter can't use it in ohms (p. 1-5).
- **Auto zero:** on, unless you say. Then the meter measures its own zero with each reading. Off, it does so only when a setting changes, not each time it's triggered (p. 3-8). **`dvm_measure` sends the settings for each reading, so there it makes little difference.** It shows in what the meter measures by itself afterwards, and so with `dvm_read`: about twice as many readings (p. 3-12), and an input that isn't switched for each one, which suits circuits of high impedance (p. 3-8). While the temperature stays within 1 °C it adds up to 10 µV of error on the DC ranges to 10 V, 1 mV on the two above, and nothing in AC (pp. 1-3 and 1-4). In ohms see p. 1-5: with 4 wires a change of the leads isn't corrected any more.
- **How long it takes:** about 1.2 s for each reading at 10 power line cycles and 5 s at 100, and with the filter 0.8 s more in AC and 0.65 s in DC (p. 3-11). Of that, 0.75 s is Beamfind making sure that no older reading waits in the meter. Each call takes about 1 s more at its start, so that no measurement from before is still under way. <!-- untested: hp3456a-quick-first --> The first call on a connection first waits for one reading, up to 5 s. No new reading begins after 60 s.
- **What you chose at the panel is gone.** Beamfind can't ask the meter what it was, so it can't warn you or put it back. That includes math, ratio, the filter, auto zero, the settling delay, the readings per trigger and reading storage, which are off or at their usual values now.
- **Afterwards the meter measures by itself,** in the function, range, speed, filter and auto zero of the call. Its panel is locked but for **LOCAL**, which gives it back to you (p. 3-19).
- **Front or rear terminals:** each result says which ones the meter measured, by its FRONT/REAR switch (p. 3-27), and tells you if the switch has moved since the last `dvm_measure`. On the wrong side a reading looks like any other, but comes from the terminals that your leads aren't on. If the meter doesn't answer, the reading still counts, and `terminals` is null. `dvm_read` can't tell, since it sends the meter nothing. We haven't tried this on a real 3456A yet. <!-- untested: hp3456a-terminals -->
- **Leave the panel alone during the call.** A key pressed then could change a reading, and Beamfind can't notice.
- **The meter confirms no setting.** An E and a number on its display (p. 3-4) means that it refused something. The manual doesn't say whether it can still measure then, in other settings than asked. So look at the display: does it show the function, and no error? <!-- untested: hp3456a-refused-code -->
- **If the connection breaks,** the meter may be left waiting for a trigger. Press **LOCAL**, then **INT**, or call `dvm_measure` again.

### Read what the panel shows

With `dvm_read` you set everything at the panel, which should stay yours the whole time. If its REMOTE light comes on without a `dvm_measure`, tell us. <!-- untested: hp3456a-panel-free -->

- **A reading is a number without a unit.** The meter sends `+1.234567E+0`, whether that's volts, ohms, a ratio or the result of its math (p. 3-25). So Claude asks you what the panel shows. If you change the function, say so: Beamfind can't notice.
- **`dvm_read` with `fresh`** drops the reading that waits in the meter and gives the next one, so it takes two measurements. At 100 power line cycles that's 7 s or more. It may have begun before the call, so wait for one measurement after a change. **It should be a new one:** on a real 3456A each reading came once (2026-12-25), but nobody has changed the voltage meanwhile yet, so every result says that the value may be old. Compare it with the display. <!-- untested: hp3456a-may-be-old --> `latest` gives the one that waits, of unknown age. `burst` takes several fresh ones. `settled` is refused, since the meter doesn't say its range.
- **In Hold, or with a single or external trigger,** no new reading comes by itself. The call ends after 10 to 20 s and says so. Press **LOCAL** if the REMOTE light is on, then **INT** (p. 3-8). A long settling delay looks the same, and so does a meter that's off or at another address than `link` says.
- **Overload** is reported as overload, never as a number.
- **A negative value in ohms** is no resistance. A large one means that nothing is connected, that it's beyond the range, or that the meter's high ranges have a fault. Measure a known voltage on the 100 V range then: the 100 V, 1000 V, 100 megohm and 1 gigohm ranges share one divider (p. 8-18). With a smaller one, check that the circuit is off, and in 4-wire ohms the sense leads (p. 8-17). `dvm_measure` says so too. <!-- untested: hp3456a-open-ohms -->
- **A reading can come damaged,** if one is waiting in the meter just when it's sent settings: 3 of 61 did, with a wrong character (2026-12-25). `dvm_measure` throws those away, and `dvm_read` drops one after it. If a damaged one still comes, the call says so: read again. **If another program sends the meter settings while you read,** a wrong digit could come too, and Beamfind couldn't notice.
- **The output has to be as it is from power-on:** in text, with the end signal (EOI) on (p. 3-25). If a program has changed that, no reading gets through. Switching the meter off and on puts it back, and clears its stored readings and program.
- **Several readings per trigger** are refused. Store 1 in the register N RDGS/TRIG at the panel (p. 3-11).
