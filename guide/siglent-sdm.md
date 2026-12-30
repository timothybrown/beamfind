# Using a Siglent SDM3000 or SDM4000A meter

This page is for the Siglent SDM3045X, SDM3055 and SDM3065X (the SDM3000), and for the SDM4055A and SDM4065A (the SDM4000A). All but the first also come with a scanner card, and then have `-SC` at the end of their name. An SDM3000 connects by its network port or by USB, an SDM4000A by its network port only, so far.

> [!WARNING]
> **We haven't tested this on a real meter yet.** Beamfind's commands come from Siglent's programming guides, and we've tested them only on a simulated one. We still have some questions, above all whether each reading is a new measurement on every firmware, and what the meter does while its second display shows current. <!-- untested: sdm-read-is-new --> <!-- untested: sdm-second-display --> **So check the first readings against another meter, and keep Dual off. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter-sdm.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

On this page, PG is Siglent's *SDM Series Programming Guide* (EN02A), UM the *SDM3055 User Manual* (EN03B) and UM45 the *SDM3045X User Manual* (UM06034-E01A). For an SDM4000A, RM is its *Remote Manual* (EN01A), and UM65 the *SDM4065A User Manual* (EN01A). What [the meter page](meter.md) says about leads counts here too.

## Read this first

**Switch the second display (Dual) off before Beamfind uses the meter.** Pressing any function key ends it (UM p. 53). Beamfind can't see that display. If it shows current beside volts, a setting from Beamfind can open the circuit in the amps jack. <!-- untested: sdm-second-display -->

**Never take a still display, or one reading, as proof that a circuit is dead.** Any call puts the meter in remote. There it measures only when Beamfind asks, and its display stands still, so it can show an old value while the input is live.

- **On an SDM3000, only the Shift key gives the panel back.** The guide has no command for that. <!-- untested: sdm-panel-stays --> Have Claude call `bench_release` first, then press **Shift**.
- **An SDM4000A gets its panel back at the end of each call** (RM p. 65), or when Claude calls `bench_release`. You can also touch its screen and choose local (UM65 p. 106). **Going back to local erases a data log or digitized readings that are only in its memory** (UM65 p. 104). So log to a file, or leave Beamfind out until you've saved them. <!-- untested: sdm-panel-stays -->
- **After a setting, Beamfind keeps the meter for the session for three minutes.** A change at the panel meanwhile counts as somebody taking the meter back, and settings then wait until you approve `bench_reclaim`.
- **Back in local it measures by itself again** (UM p. 83).
- **`bench_safe` skips the meter,** as it does every meter. To stop a measurement, take a lead off.

**To measure current,** put the lead in the amps jack (I) and LO in series with the circuit, and ask for `{"function":"dc_current"}` or `"ac_current"`.

- **The circuit can open.** No manual of Siglent's says whether it stays closed when the function or the range changes, so the result of each such change says that it may have opened. <!-- untested: sdm-current --> In `"auto"` the meter also changes its range by itself, during readings too, and nothing says so then. If your circuit can't take that, switch it off first.
- **Above 2 A, or 6 A on an SDM3045X, it takes the 10 A range.** On an SDM3000, choose it at the panel (PG p. 71): Beamfind has no command for it, and autorange never takes it (UM p. 22). `meter_read` works in it. On an SDM4000A, ask for `range` 10 (RM p. 44). By its data sheet that meter also changes to 10 A by itself in `"auto"`.
- **Above 7 A, an SDM4000A needs a rest:** 30 seconds on, then 30 seconds off (the SDM4055A's data sheet, EN01A, p. 4). Beamfind doesn't watch that.
- **Take the lead out of the amps jack when you're done.** It sits at about LO's voltage (UM p. 4), so a lead there may short what it touches, whatever the meter shows.

## Connect it

**By its network port.** Press **Utility**, then **I/O Config**, switch it on, and open **LAN Settings** (UM p. 60, UM45 p. 48, UM65 p. 86). An SDM3000's address from the factory is 10.11.11.104, which won't fit most networks, so set one yourself. Tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest. **Anybody on that network can operate the meter too.** Nobody has tried Beamfind over this port yet. <!-- untested: sdm-network -->

**By USB,** plug it in, and Claude looks for it with `bench_scan`. Siglent's guide has no USB IDs. Beamfind knows four from owners: `f4ec:ee38`, `f4ec:1201` and `f4ec:1206` for an SDM3055, and `f4ec:1208` for an SDM3065X. **An SDM3045X may have another one, and so may a newer SDM3055.** Then the scan doesn't know it. Use the network port, and please send us the scan's `support_request`. <!-- untested: sdm-usb-ids -->

`f4ec:ee38` is also the ID of some of Siglent's generators. So the scan names both, and `bench_identify` asks the instrument which it is.

**An SDM4055A or SDM4065A connects by its network port only, so far,** since nobody has named its USB ID yet. If `bench_scan` shows it, please send us the `support_request`. No guide shows what these meters call themselves either. If Beamfind doesn't know yours, tell us what it answered. <!-- untested: sdm-usb-ids --> <!-- untested: sdm4000-name -->

**An SDM3055X-E, an SDM3055A and an SDM4075A aren't supported yet.** Beamfind names them and doesn't use them. Nor is GPIB, which needs Siglent's adapter.

## Take a reading

**For a first one,** with the leads set up for a DC voltage, ask Claude for `meter_measure` with `{"function":"dc_volts","range":"auto"}`. It sets the meter and then takes a new reading. Compare the number with another meter.

`meter_measure` takes `function` (`dc_volts`, `ac_volts`, `dc_current`, `ac_current`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`), `range`, `nplc` and `trigger`, and reads each back. Then it takes `count` new readings, 1 if left out, and with 0 it only sets. If a setting didn't take, it reads nothing and says why. Frequency takes only `"auto"`. If it needs a fixed voltage range, have Claude send `FREQ:VOLT:RANG` with `command_set`. Period, temperature and capacitance can be read once you've chosen them at the panel.

| | SDM3045X | SDM3055 | SDM3065X |
|---|---|---|---|
| Volts | 0.6, 6, 60, 600, 1000 | 0.2, 2, 20, 200, 1000 | the same as the SDM3055 |
| Volts AC | the same, with 750 at the top | the same, with 750 at the top | the same, with 750 at the top |
| Amps DC | 600 µ, 6 m, 60 m, 0.6, 6 | 200 µ, 2 m, 20 m, 0.2, 2 | the same as the SDM3055 |
| Amps AC | 60 m, 0.6, 6 | 20 m, 0.2, 2 | the same as the SDM3055 |
| Ohms | 600 to 600 k, 6 M, 60 M, 100 M | 200 to 200 k, 2 M, 10 M, 100 M | 200 to 200 k, 1 M, 10 M, 100 M |
| `nplc` | 0.3, 1, 10 | 0.3, 1, 10 | 0.005, 0.05, 0.5, 1, 10, 100 |

**An SDM4055A is like the SDM3055 here, and an SDM4065A like the SDM3065X,** but for these (RM pp. 44, 45, 50 and 60):

| | SDM4055A | SDM4065A |
|---|---|---|
| Amps DC | also 10 | also 10 |
| Amps AC | also 10 | also 200 µ, 2 m and 10 |
| `nplc` | 0.01, 1, 10 | 0.001, 0.01, 0.1, 1, 10, 100 |

These are Siglent's (PG pp. 70, 71, 80, 83, 87, 88 and 101). At 60 Hz, an SDM3065X's panel calls 0.5 and 0.005 by 0.6 and 0.006 (PG p. 84). Give the numbers in the table. <!-- untested: sdm-60-hz -->

- **`settled`** waits until three readings agree. It works in DC volts, DC current and ohms. It doesn't on an SDM3065X or SDM4065A, nor on an SDM4055A with another `nplc` than 10, since Siglent's manuals don't say how fine their readings are, or don't agree. There, take a `burst` and compare its readings. On an SDM3045X's highest ranges it may run out of time. <!-- untested: sdm-settled -->
- **`latest`** gives the meter's last reading, of unknown age. Beamfind gives it only if its unit fits the function, or dB or dBm with those on. If it can't read the function, it goes by the reading's unit alone. Otherwise it says what came, and you take a fresh one. <!-- untested: sdm-last-unit -->
- **A setting that the meter didn't take** ends the call, and the result says what it reads instead. The guide has no question for the meter's errors, so Beamfind goes by that alone. <!-- untested: sdm-no-error-list -->
- **A fresh reading is refused if it might never come,** with an external trigger, an endless count or a long delay. `{"trigger":"immediate"}` puts that right. It's also refused while null (**Rel** at the panel) or dB waits for its first reading, which would become the new zero (PG pp. 36 and 99).
- **Null, dB and dBm change the number.** The result says when one is on.
- **The meter's 9.9E37 is never given as a number.** The result says whether it's an overload, an open circuit in continuity, or an open diode. **The diode test stops at about 2 V,** so a good LED can read as open. On an SDM3045X its threshold can be changed at the panel (UM45 p. 33).
- **Never use the panel during a call.** Beamfind asks for the function right before each setting and each measurement, and sends neither if it can't read it. But nothing stops a change just after that. It reads the settings again after each measurement, and doesn't give a reading during which they changed.

## What the input takes

No range is a permission to go up to these, and your leads may allow less. They're from the SDM3055's, the SDM3045X's and the SDM4065A's manuals (UM pp. 4, 5 and 36, UM45 pp. III and IV, UM65 p. 8). We haven't found the SDM3065X's, so look in its own.

- **HI to LO:** 1000 V DC, or 750 V AC with at most 1000 V peak.
- **The amps jack:** 10 A, behind a fuse, at the back of an SDM3000 (UM pp. 4 and 31) and inside an SDM4000A.
- **LO to earth:** 500 V peak on an SDM3000, and only 400 V peak on an SDM4000A. HI to earth: 1000 V peak.
- **Between the sense inputs:** 200 V peak. One page of the SDM3055's manual has 2000, which we take for a misprint.
- **On the mains, only at an outlet** or something plugged in to one (CAT II), never in a distribution panel or fixed wiring: 300 V AC with an SDM3045X or an SDM4000A, 600 V AC with an SDM3055.

**Ohms, continuity and diode tests pass current through the circuit,** 1 mA in the last two, with up to 8 V on open leads (UM pp. 34, 36, 44 and 46). Switch the circuit off and discharge it first.

**Every measurement gives a pulse at the rear VM Comp connector** (PG p. 19), and no command stops that. On an SDM4000A it's 5 V (UM65 p. 21). For an SDM3000 Siglent doesn't say how high it is. Say in the bench file's `vm_comp` what's connected there.

## With a scanner card

**While the card's function is on, Beamfind gives only the meter's status.** The meter measures the card's channels then, and a reading could be one of those. Beamfind asks a meter whose name ends in `-SC` about that right before each setting and each measurement. It has no command that works the card. To use the meter's own inputs, press **Shift**, or touch an SDM4000A's screen, and switch the card's function off. <!-- untested: sdm-scan-card -->

**If you added a card yourself,** look what the meter calls itself. Without the `-SC` Beamfind doesn't ask about the card, so keep its function off, and please tell us.
