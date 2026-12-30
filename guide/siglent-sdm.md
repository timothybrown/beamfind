# Using a Siglent SDM3045X, SDM3055 or SDM3065X meter

This page is for the Siglent SDM3045X, SDM3055 and SDM3065X, and for the last two with a scanner card, which call themselves SDM3055-SC and SDM3065X-SC. They connect by their network port or by USB.

> [!WARNING]
> **We haven't tested this on a real meter yet.** Beamfind's commands come from Siglent's programming guide, and we've tested them only on a simulated one. We still have some questions, above all whether each reading is a new measurement on every firmware, and what the meter does while its second display shows current. <!-- untested: sdm-read-is-new --> <!-- untested: sdm-second-display --> **So check the first readings against another meter, and keep Dual off. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter-sdm.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

On this page, PG is Siglent's *SDM Series Programming Guide* (EN02A), UM the *SDM3055 User Manual* (EN03B) and UM45 the *SDM3045X User Manual* (UM06034-E01A). What [the meter page](meter.md) says about leads counts here too.

## Read this first

**Switch the second display (Dual) off before Beamfind uses the meter.** Pressing any function key ends it (UM p. 53). Beamfind can't see that display. If it shows current beside volts, a setting from Beamfind can open the circuit in the amps jack. <!-- untested: sdm-second-display -->

**Never take a still display, or one reading, as proof that a circuit is dead.** Any call puts the meter in remote. There it measures only when Beamfind asks, and its display stands still, so it can show an old value while the input is live.

- **Only the Shift key gives the panel back.** The guide has no command for that. <!-- untested: sdm-panel-stays --> Have Claude call `bench_release` first, then press **Shift**. After a setting, Beamfind keeps the meter for the session for three minutes. A change at the panel meanwhile counts as somebody taking the meter back, and settings then wait until you approve `bench_reclaim`.
- **After Shift it measures by itself again** (UM p. 83).
- **`bench_safe` skips the meter,** as it does every meter. To stop a measurement, take a lead off.

**To measure current,** put the lead in the amps jack (I) and LO in series with the circuit, and ask for `{"function":"dc_current"}` or `"ac_current"`.

- **The circuit can open.** No manual of Siglent's says whether it stays closed when the function or the range changes, so the result of each such change says that it may have opened. <!-- untested: sdm-current --> In `"auto"` the meter also changes its range by itself, during readings too, and nothing says so then. If your circuit can't take that, switch it off first.
- **Above 2 A, or 6 A on an SDM3045X, choose the 10 A range at the panel** (PG p. 71). Beamfind has no command for it, and autorange never takes it (UM p. 22). `meter_read` works in it.
- **Take the lead out of the amps jack when you're done.** It sits at about LO's voltage (UM p. 4), so a lead there may short what it touches, whatever the meter shows.

## Connect it

**By its network port.** Press **Utility**, then **I/O Config**, switch it on, and open **LAN Settings** (UM p. 60, UM45 p. 48). The address from the factory is 10.11.11.104, which won't fit most networks, so set one yourself. Tell Claude that address. The [bench file page](bench-file.md#an-instrument-on-its-own-network-port) has the rest. **Anybody on that network can operate the meter too.** Nobody has tried Beamfind over this port yet. <!-- untested: sdm-network -->

**By USB,** plug it in, and Claude looks for it with `bench_scan`. Siglent's guide has no USB IDs. Beamfind knows four from owners: `f4ec:ee38`, `f4ec:1201` and `f4ec:1206` for an SDM3055, and `f4ec:1208` for an SDM3065X. **An SDM3045X may have another one, and so may a newer SDM3055.** Then the scan doesn't know it. Use the network port, and please send us the scan's `support_request`. <!-- untested: sdm-usb-ids -->

`f4ec:ee38` is also the ID of some of Siglent's generators. So the scan names both, and `bench_identify` asks the instrument which it is.

**An SDM3055X-E and an SDM3055A aren't supported yet.** Beamfind names them and doesn't use them. Nor is GPIB, which needs Siglent's adapter.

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

These are Siglent's (PG pp. 70, 71, 80, 83, 87, 88 and 101). At 60 Hz, an SDM3065X's panel calls 0.5 and 0.005 by 0.6 and 0.006 (PG p. 84). Give the numbers in the table. <!-- untested: sdm-60-hz -->

- **`settled`** waits until three readings agree. It works in DC volts, DC current and ohms, and not on an SDM3065X, since Siglent's manuals don't say how fine its readings are. There, take a `burst` and compare its readings. On an SDM3045X's highest ranges it may run out of time. <!-- untested: sdm-settled -->
- **`latest`** gives the meter's last reading, of unknown age. Beamfind gives it only if its unit fits the function, or dB or dBm with those on. If it can't read the function, it goes by the reading's unit alone. Otherwise it says what came, and you take a fresh one. <!-- untested: sdm-last-unit -->
- **A setting that the meter didn't take** ends the call, and the result says what it reads instead. The guide has no question for the meter's errors, so Beamfind goes by that alone. <!-- untested: sdm-no-error-list -->
- **A fresh reading is refused if it might never come,** with an external trigger, an endless count or a long delay. `{"trigger":"immediate"}` puts that right. It's also refused while null (**Rel** at the panel) or dB waits for its first reading, which would become the new zero (PG pp. 36 and 99).
- **Null, dB and dBm change the number.** The result says when one is on.
- **The meter's 9.9E37 is never given as a number.** The result says whether it's an overload, an open circuit in continuity, or an open diode. **The diode test stops at about 2 V,** so a good LED can read as open. On an SDM3045X its threshold can be changed at the panel (UM45 p. 33).
- **Never use the panel during a call.** Beamfind asks for the function right before each setting and each measurement, and sends neither if it can't read it. But nothing stops a change just after that. It reads the settings again after each measurement, and doesn't give a reading during which they changed.

## What the input takes

No range is a permission to go up to these, and your leads may allow less. They're from the SDM3055's and the SDM3045X's manuals (UM pp. 4, 5 and 36, UM45 pp. III and IV). We haven't found the SDM3065X's, so look in its own.

- **HI to LO:** 1000 V DC, or 750 V AC with at most 1000 V peak.
- **The amps jack:** 10 A, behind a fuse at the back (UM pp. 4 and 31).
- **LO to earth:** 500 V peak. HI to earth: 1000 V peak.
- **Between the sense inputs:** 200 V peak. One page of the SDM3055's manual has 2000, which we take for a misprint.
- **On the mains, only at an outlet** or something plugged in to one (CAT II), never in a distribution panel or fixed wiring: 300 V AC with an SDM3045X, 600 V AC with an SDM3055.

**Ohms, continuity and diode tests pass current through the circuit,** 1 mA in the last two, with up to 8 V on open leads (UM pp. 34, 36, 44 and 46). Switch the circuit off and discharge it first.

**Every measurement gives a pulse at the rear VM Comp connector** (PG p. 19), and no command stops that. Siglent doesn't say how high it is. Say in the bench file's `vm_comp` what's connected there.

## With a scanner card

**While the card's function is on, Beamfind gives only the meter's status.** The meter measures the card's channels then, and a reading could be one of those. Beamfind asks a meter that calls itself SDM3055-SC or SDM3065X-SC about that right before each setting and each measurement. It has no command that works the card. To use the meter's own inputs, press **Shift** and switch the card's function off. <!-- untested: sdm-scan-card -->

**If you added a card to an SDM3055 or SDM3065X yourself,** look what the meter calls itself. Without the `-SC` Beamfind doesn't ask about the card, so keep its function off, and please tell us.
