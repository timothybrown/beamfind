# Using a Keithley 2000 meter

This page is for the Keithley 2000. It connects by [a serial cable](#on-a-serial-cable), or through [a GPIB adapter that speaks VXI-11](#behind-a-gpib-adapter). The 2010 and the 2015 aren't supported yet, and Beamfind refuses them.

> [!WARNING]
> **We haven't tested this on a real meter yet.** Beamfind's commands come from Keithley's manual, and we've tested them only on a simulated one. We still have some questions, above all whether a real 2000 knows the command that asks for a new reading, since its manual only names it. If it doesn't, a reading ends with an error and gives no number. <!-- untested: k2000-fresh --> **So check the first readings against another meter. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter-2000.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

The pages here are those of the *Model 2000 Multimeter User's Manual* (2000-900-01 Rev. F). What [the meter page](meter.md) says about leads counts here too.

## Read this first

**Take every lead out of the AMPS jack before you measure voltage.** By a circuit diagram that owners drew, that jack probably conducts to the front LO in every function, whatever the meter shows. A lead left in it may short a source. <!-- untested: k2000-amps-jack -->

**To measure current,** put the lead in the AMPS jack and the front LO in series with the circuit, set INPUTS to front (p. 2-22), and ask for `{"function":"dc_current"}` or `"ac_current"`. A change into, within or out of current can open that circuit, for a moment or for good, and the result says so. <!-- untested: k2000-current --> In `auto` the meter also changes its range by itself, during readings too, and nothing says so then. If your circuit can't take that, switch it off first. With INPUTS at the rear Beamfind takes no reading in current.

**Never take one reading as proof that a circuit is dead.** With **REL** on, 0 can mean any voltage. AC volts doesn't show DC. And the meter measures only the side that its INPUTS button shows. The result says if that's the rear.

- **Over RS-232 the panel stays yours** (p. 5-67). Leave it alone during a call all the same.
- **Over GPIB any call locks the panel,** and so does the question who it is, which Beamfind asks when it starts. REM lights, the meter goes on measuring, and only the **LOCAL** key gives the panel back (pp. 4-14 and 4-18).
- **Before you use the panel, have Claude call `bench_release`.** After a setting, Beamfind keeps the meter for the session for three minutes. A change at the panel meanwhile counts as somebody taking the meter back, and settings then wait until you approve `bench_reclaim`.
- **`bench_safe` skips the meter,** as it does every meter. To stop a measurement, take a lead off.

## Connect it

The meter uses one of its two ports at a time, and you choose it at the panel (p. 4-2). `/mcp__beamfind__setup` adds the meter with you.

### On a serial cable

1. **Take a USB-serial adapter and a straight cable, not a null modem** (p. 4-8). If replies come garbled after a while, use a cable that connects only pins 2, 3 and 5. One owner's meter drove pin 8, which the manual calls unused. <!-- untested: k2000-cable -->
2. **Press SHIFT, then RS232.** If it says OFF, press **▶**, choose ON with **▲** or **▼**, and press **ENTER**. That switches GPIB off (p. 4-3).
3. **Press SHIFT and RS232 again, then ▼** to go through the other settings (pp. 4-6 and 4-7):
   - **BAUD** is 4800 from the factory. 9600 or 19.2k makes calls quicker. Beamfind refuses 300 and 600, since a call would run out of time.
   - **TX TERM has to be LF.** With CR alone, Beamfind waits in vain for the end of each reply.
   - **FLOW** can stay as it is.
4. **Tell Claude the baud rate.** The rest is always 8 data bits, no parity and 1 stop bit. [Here's what the entry looks like](bench-file.md#an-hp-34401a-on-a-serial-cable).

### Behind a GPIB adapter

**Press SHIFT, then GPIB, and ENTER** to see the address, which is 16 from the factory. The meter also shows it as it's switched on (pp. 2-16 and 4-3). **ENTER** once more shows **LANG,** which has to say SCPI (p. 4-4). In its 199 or 8842 language the meter doesn't say who it is, and Beamfind can't use it. <!-- untested: k2000-other-language --> The [bench file page](bench-file.md#an-instrument-behind-a-network-adapter) has the rest.

**During a call, no other program may talk to the meter.** It could take an answer meant for Beamfind. Between calls it may, and Beamfind says so if a setting changed.

## Take a reading

**For a first one,** with the leads set up for a DC voltage, ask Claude for `meter_measure` with `{"function":"dc_volts","range":"auto"}`. It sets the meter and then takes a new reading. Compare the number with another meter.

| `meter_measure` | |
|---|---|
| `function` | `dc_volts`, `ac_volts`, `dc_current`, `ac_current`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`. Period and temperature can be read once you've chosen them at the panel |
| `range` | `auto`, or 0.1, 1, 10, 100 or 1000 V DC, the same up to 750 V AC, 10 mA, 100 mA, 1 A or 3 A DC, 1 A or 3 A AC, or 100 Ω to 100 MΩ in decades |
| `nplc` | 0.01, 0.1, 1 or 10 power line cycles, for DC volts, DC current and ohms |
| `trigger` | `immediate`: the meter measures all the time, with its own delay and hold off |
| `count` | New readings to take after that, 1 if left out. 0 only sets. If a setting didn't take, it reads nothing and says why |

**A fresh reading has nothing in it from before the call.** The meter measures all the time by itself, and from the factory its filter averages the last 10 measurements (pp. 2-14 and 2-15). So Beamfind first throws away every reading that could still have an old one in it, 11 with that filter. In DC that takes about a second, and in AC about 8. <!-- untested: k2000-filter-count -->

- **To make it quicker,** press **FILTER** until FILT goes out, or have Claude send `VOLTage:DC:AVERage:STATe OFF`. Each function has a filter of its own. If a reading would take longer than a call can, Beamfind says so and asks for none.
- **With the filter on, readings look steadier than the input is.** In a `burst`, each one can share most of its measurements with the one before it. The same goes for `settled`, which waits until three readings agree, in DC volts, DC current and ohms only. For either, switch the filter off if the input may still be moving.
- **`latest` is refused,** since that reading's age isn't known. `meter_status` has the last one that Beamfind took.
- **A reading is refused if it might never come:** with an external trigger, hold, a delay of more than 1 s, or if another program stopped the meter from measuring by itself. `{"trigger":"immediate"}` puts that right.
- **REL, dB and dBm change the number.** The result says when one is on. **mX+b and percent change only the display,** so it then shows another number than Beamfind's (p. 5-38).
- **An overflow is never given as a number.** The result says whether it's an overload or an open circuit. The diode test reads up to 3 V, so a good blue LED can read as open.
- **Frequency and period have a voltage range of their own,** 10 V from the factory and never automatic. For more than that, have Claude send `FREQuency:THReshold:VOLTage:RANGe 750` first.
- **If the automatic range moved during a reading,** the number comes without its range.
- **Never use the panel during a call.** Beamfind asks for the function right before each setting and each reading, and sends neither if it can't read it. But nothing stops a change just after that. If the settings read differently after a reading, it gives no number.

## What the input takes

No range is a permission to go up to these, and your leads may allow less.

- **HI to LO:** 1000 V peak, and in AC volts at most 750 V RMS and 8 × 10⁷ V·Hz (pp. 2-18 and 2-19). In AC volts there may be at most 400 V DC (p. A-4).
- **The AMPS jack:** 3 A, from no more than 250 V, behind a fuse (p. 2-22).
- **LO to earth:** 500 V peak (p. 2-11).
- **The sense inputs:** 350 V peak (p. 2-6).
- **On the mains, only at an outlet** or something plugged in to one (CAT II, by the safety pages at the front of the manual), never in a distribution panel or fixed wiring. **Never through a scanner card.**

**Ohms, continuity and diode tests pass current through the circuit,** up to 1 mA (p. A-2). Switch the circuit off and discharge it first.

**Every measurement gives a pulse at the rear TRIGGER LINK connector** (p. 3-12), also the ones that the meter makes by itself. Say in the bench file's `vm_comp` what's connected there.

## With a scanner card

**The card's relays are yours.** Beamfind has no command that closes or opens one.

- **While a scan is on, Beamfind gives only the meter's status.** Each step switches a relay, and a reading could be any channel's. **SHIFT, then HALT** ends the scan.
- **While a channel is closed, Beamfind reads it and doesn't change the function.** 4-wire ohms uses a second channel with each one (p. 3-24), so a change could close or open that one too. Press **OPEN** first, when the circuit can take it. <!-- untested: k2000-card-partner -->
