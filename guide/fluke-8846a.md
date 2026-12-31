# The Fluke 8845A and 8846A, and Tektronix's DMM4040 and DMM4050

**We haven't tested this driver on a real meter yet.** It was written from the manuals, and an owner's notes show the replies of an 8846A. Tektronix's two are Fluke's under another name. **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter8846a.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

The pages here are those of Fluke's *8845A/8846A Programmers Manual* (Rev. 3, 3/11), and with a U those of Tektronix's *DMM4040 and DMM4050 Users Manual* (077-0361-00). These meters took over most of the HP 34401A's commands, so much of [that meter's part of the guide](meter.md#the-hp-34401a) holds here too.

## Read this first

- **There are two amps jacks, 400 mA and 10 A, and the range chooses the one that's measured.** On an older meter the small one is labelled 100 mA. Up to 0.4 A it's the small jack. 1, 3 and 10 A are on the 10 A jack, which is **at the front only** (U pp. 1-20 to 1-23). With the lead in the other one the meter reads about 0.
- **Take the leads out of both amps jacks, front and rear, before you measure voltage.** They probably conduct to LO in every function, so a lead left there may short what it touches. Nobody has measured that. <!-- untested: fluke8846-amps-jacks -->
- **On the mains only HI and LO,** up to 600 V AC, at an outlet or something plugged in to one (CAT II, U p. 1-4). Never the sense inputs or an amps jack.
- **Null stays on when the function changes** (p. 51). Beamfind changes no function while it's on.
- **Switch the second display off** (press 2ND MEAS until it's gone). It may keep the meter from changing its function. <!-- untested: fluke8846-second-display -->

## Connect it

Only one of its ports works at a time. Choose it at the panel: INSTR SETUP, then PORT IF and SELECT PORT (p. 3). The command set, under COMMANDS there, has to be the 8845A/8846A's, or a Tektronix's own, not that of the Fluke 45 or 8842A (p. 17). **Look at that before Beamfind first asks the meter who it is.** Among the 8842A's commands, which work over GPIB alone, that question puts the meter back to DC volts and its other power-on settings (p. 86), and can open a circuit in current. <!-- untested: fluke8846-links -->

**RS-232,** through a USB-serial cable:

- Between that cable and the meter goes a null modem (p. 12). The meter needs only pins 2, 3 and 5.
- In the port's menu, choose COMPUTER, not TERMINAL (p. 8), no flow control, and an end of line of LF or CR LF (p. 7). With CR alone Beamfind gets no answer.
- Give the bench file the same baud rate, parity and stop bits. From the factory it's 9600 baud, 8 data bits, no parity and 1 stop bit (p. 6). Beamfind takes 1200 to 115200 baud. <!-- untested: fluke8846-line -->

**GPIB,** through [an adapter that speaks VXI-11](bench-file.md#an-instrument-behind-a-network-adapter). Choose IEEE488 as the port. The address is 1 from the factory, and it's under PORT IF, IEEE488 (pp. 3 and 4).

**Its own network port doesn't work with Beamfind yet.** It's a plain socket (p. 15), which Beamfind has no link for. If you need it, [tell us](https://github.com/timothybrown/beamfind/issues/new/choose).

Claude adds the meter with you, and the entry looks like [an HP 34401A's](bench-file.md#an-hp-34401a-on-a-serial-cable) with these differences: `driver = "fluke8846a"`, the meter's own serial number, its line settings, and `current_jack`, which is `"400mA"` or `"100mA"`, as the small jack is labelled, `"10A"` or `"none"`. On GPIB it has `current_jack` too. Under `vm_comp` goes what's on the rear TRIG I/O connector.

## Measure

**For a first reading,** with the leads set up for a DC voltage, ask Claude for `meter_measure` with `{"function":"dc_volts","range":"auto"}`. Compare the number with another meter.

- **What it can set:** `function` (`dc_volts`, `ac_volts`, `dc_current`, `ac_current`, `ohms_2w`, `ohms_4w`, `frequency`, `continuity` or `diode`), `range`, `nplc` (0.02, 0.2, 1, 10 or 100) and `trigger`. Period, ratio, capacitance and temperature can be read once you've chosen them at the panel. The last two are on an 8846A or DMM4050 alone.
- **Current always needs a range,** never `"auto"`: 0.0001, 0.001, 0.01, 0.1 or 0.4 A on the 400 mA jack, or 1, 3 or 10 A on the 10 A jack. An 8845A has no 0.0001 and 0.001 A for AC. With `current_jack = "100mA"` Beamfind doesn't use 0.4 A: above 100 mA, use the 1 A range on the 10 A jack. **The 0.4 A range came with firmware that owners could install,** so a meter with the old label may have it. If the panel shows "OutG SW" 2.0 or later (INSTR SETUP, SYSTEM, VERSIONS + SN, U pp. 3-3 and 3-24), you can enter `"400mA"` for its small jack. On an older one the 0.4 A range stops the call. A change into, within or out of current can open the circuit, and the result says so.
- **If you choose automatic range in current at the panel,** Beamfind reads the meter as it stands. It may then go on from one jack's ranges to the other's by itself. The result says which jack's range it was on at the end. <!-- untested: fluke8846-auto-current -->
- **AC volts** goes up to 1000 V on an 8846A or DMM4050, and to 750 V on an 8845A or DMM4040 (U p. 4-4). It shows only the AC part.
- **Ohms:** 10 Ω to 1 GΩ, and 100 Ω to 100 MΩ on an 8845A. <!-- untested: fluke8846-ranges --> **The 10 Ω range passes 5 mA,** the others 1 mA or less, with up to 13 V if the circuit is open (U p. 1-19). Switch the circuit off and discharge it first.
- **The diode test** uses 5 or 10 V, and 0.1 or 1 mA, as set at the panel (U p. 4-17).

## The input's limits

No range is a permission to go up to them, and your leads may allow less (U pp. 1-4, 4-3, 4-4 and 4-11):

- HI to LO, and any terminal to earth: 1000 V, and AC at most 1414 V peak (U p. 1-17). On the mains 600 V AC.
- The sense inputs: 300 V. By the marking at the terminals, sense LO may be at most 1 V away from LO.
- The small jack: 400 mA, or 100 mA if that's its label. More than 440 mA blows its fuse.
- The 10 A jack: 10 A. More than 11 A blows its fuse.
- AC volts, and the input for frequency and period: at most 8 × 10⁷ V·Hz (U pp. 1-17 and 1-24). That's 800 V at 100 kHz, and 80 V at 1 MHz.

## What a reading can and can't say

- **mx+b, the second math step, turns each reading into another number** (p. 55). While it's on, Beamfind measures nothing, changes nothing for a measurement, and says how to switch it off.
- **Null, dB and dBm change the number too.** The result says when one is on.
- **`latest` is refused.** `meter_status` has the last reading that Beamfind took.
- **`settled` works only in DC volts, DC current and ohms.**
- **Each measurement gives a pulse at the rear TRIG I/O connector** (U p. 1-15), the panel's own ones too.

## The panel

**In remote the display stands still between Beamfind's readings, so it can show an old value while the input is live.** Never take it as proof that a circuit is dead.

- **Over RS-232 the panel comes back after each call,** but while a session holds the meter only when the session lets go.
- **Over GPIB it stays in remote after any call,** until you press LOCAL. That's F1: the display shows the word above it (p. 75).
- **Before you use the panel, have Claude call `bench_release`.** Never use it during a call.

**If it doesn't answer:** look at the port, the command set and the port's settings above. If it calls itself a Fluke 45, or answers `+1.0071E+21`, it's set to another meter's commands. Change that at the panel: INSTR SETUP, then COMMANDS (pp. 17 and 91). In the second case its settings are back to those of power-on. A measurement that waits for a trigger answers nothing until that comes, or until you switch the meter off and on, which resets its settings.
