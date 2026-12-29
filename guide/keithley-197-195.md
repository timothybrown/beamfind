# Using a Keithley 197, 175, 195 or 195A meter

This page is for the Keithley 197, 197A, 175 and 175A with their IEEE-488 interface, and for the 195 and 195A. They connect through a GPIB adapter that speaks VXI-11.

> [!WARNING]
> **Nobody has tried a 175, 195 or 195A yet.** Beamfind's commands for those come from Keithley's manuals alone, and we still have some questions, above all whether a 195A's readings are new ones, and whether its keys work while Beamfind uses it. <!-- untested: keithley-first-after-t1 --> <!-- untested: keithley-remote-keys --> **So compare the first readings with the display. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/meter-keithley.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold for these until then.

**A 197 and a 197A are confirmed.** We've tried one 197A (2026-12-27): DC and AC volts, ohms, ranges, REL and dB, through an adapter of our own. In DC and AC amps Beamfind only listened, as it should. The meter can't say which firmware it has, so Beamfind reports it as `not reported` and treats every 197 as confirmed.

On this page, "197" is the 197's interface manual (1973-901-01 Rev C), "197A" the 197A's users manual (197A-901-01 Rev C) and "195A" its instruction manual (195A-901-01 Rev F). The steps call the meter `dmm`.

## Read this first

**Never take one reading as proof that a circuit is dead.** Two things can make it wrong while the meter is fine:

- **It can be old.** `dmm_read` only listens, and the first reading may be from before the call. On a 197 that measures by itself that's half a second at most. If another program chose another trigger, or on a 175, 195 or 195A, nobody knows how long, and the result says so. Take two or more after a change, and go by the last. `dmm_measure` orders new ones. <!-- untested: keithley-read-may-be-old -->
- **It can be relative.** With **REL** (on a 195A **ZERO**) on, the meter subtracts a baseline that it doesn't tell. The result says so. A reading of 0 V can then mean any voltage.

**To measure current,** put the leads in series with the circuit.

- **On a 197 or 175** you choose amps and the range with the buttons, since no command does. Then `dmm_measure` takes new readings. Leave `range` and `db` out. <!-- untested: keithley197-amps --> **On a 197A the red input jack also takes current up to 2 A** (197A p. 2-4), so with leads on a source, pressing **A** nearly shorts it.
- **On a 195A with the Model 1950 option** ask for `{"function":"dc_current"}` or `"ac_current"`, with the lead in the AMPS jack. A change into, within or out of current moves relays there (195A pp. 7-12 to 7-14). It can open the circuit, for a moment or for good, and the result says so. <!-- untested: keithley195-current --> In `auto` the meter also changes its range by itself, during readings too, and nothing says so then. If your circuit can't take that, switch it off first. Beamfind sends the function first and alone. If the meter doesn't take it, the call ends there: it may lack the option.
- **Take the leads out of the amps jack when you're done.** One that's left there can short what it touches.

**Another program's device clear puts a 195A back into DC volts on the 1000 V range,** whatever it was measuring (195A p. 4-13). That moves relays, so it can open a circuit on its amps jack. Beamfind sends none.

**On a 197A, keep the CALIBRATION switch at the back on DISABLED** (197A p. 2-5). A 175 with such a switch, too. Beamfind has no command that calibrates, but another program may. A 195A has no switch for it.

**`bench_safe` skips the meter,** as it does every meter. To stop a measurement, take a lead off.

## Connect it

Every instrument on the bus needs an address of its own, from 0 to 30. The [bench file page](bench-file.md#an-instrument-behind-a-network-adapter) has the rest, and `/mcp__beamfind__setup` adds the meter with you.

**A 197 or 175** needs line power: its interface doesn't work from the battery (197A p. 2-2). The address is on small switches at the back, marked 1, 2, 4, 8 and 16, which add up. A 197 has 20 from the factory, which is 4 and 16 up, and a 175 has 24. The last switch has to be down, at ADDRESSABLE. The meter reads them only as it's switched on (197 pp. 3-3 and 3-4).

**A 195A** shows its address as it's switched on. Or press **PRGM**, then **3**, and **ENT** to leave it as it is. It's 16 from the factory. If it shows 40 or 41, the meter only talks: key in an address, then **ENT** (195A p. 4-9). The INPUTS switch at the back chooses the front or the rear jacks, and Beamfind can't see it.

**Beamfind's question who it is puts the meter in remote,** also each time Beamfind's service starts: a 197 shows RMT, and a 195A lights REMOTE. That stays on.

- **On a 197 the buttons for the function, AC/DC and the ranges work then. The REL and dB keys do nothing.** Ask Claude for those in their place: `dmm_measure` with `rel` or `db`, true or false.
- **On a 195A nobody has tried the keys.** If they don't work, switch the meter off and on. **It then goes to DC volts,** so take care with a circuit on its amps jack. <!-- untested: keithley-remote-keys -->

## Take a reading

**For a first one,** with the leads on a battery and the meter in DC volts, ask Claude for `dmm_status`, then `dmm_measure`, on a 195A with `{"function":"dc_volts"}`. Compare the number with the display.

| | 197 and 175 | 195 and 195A |
|---|---|---|
| **Function** | You choose it at the panel | `function`: `dc_volts` or `ohms`, and with the 1950 option `ac_volts`, `dc_current` or `ac_current`. The leads decide between 2 and 4 wires |
| **`range`** | `"auto"`, or a number: 0.2, 2, 20, 200 or 1000 V (750 in AC), or 200 Ω to 200 kΩ (`2e5`) in decades. `2e6` is the button for megohms, where the meter chooses 2, 20 or 200. Not in amps. Left out, it stays | `"auto"`, or a number: 0.02 to 200 V in decades or 1000, in AC 0.2 to 200 or 700, 20 Ω to 20 MΩ (`2e7`), or 20 µA (`2e-5`) to 2 A, in AC from 200 µA. Left out, it's `"auto"` |
| **Speed** | Fixed | `digits` (3.5, 4.5 or 5.5), `average` (up to 16 samples), and `filter`, the meter's own, which averages 64 of those |
| **dB** | `db`. The result says if it's on | None |
| **Baseline** | `rel` | `rel` |
| **One call takes** | About 2 s, on a 175 up to 3 s | About 2 s. With `filter` up to 30 s, and the next call up to 9 s more |

- **You see the range in use,** also 2e7 or 2e8 where you set `2e6`. <!-- untested: keithley197-megohms --> A 197 doesn't tell whether AUTO is on, so neither `dmm_status` nor a result can. <!-- untested: keithley195-auto-digit -->
- **What you set stays after the call.** On a 197 or 175 the range buttons then don't show the range. Switching the meter off and on goes back to them (197 p. 4-5). On a 195A every call overwrites the function, range, speed and filter that you had, and the result says which function, range and digits those were.
- **`rel` true makes what's connected now the baseline,** so that call reads about 0, and later ones the difference. After an overload it's switched off again. Left out, REL or ZERO stays as you had it. <!-- untested: keithley-rel-baseline -->
- **Leave the panel alone during a call.** Afterwards Beamfind asks the meter for its settings again. If the function, the range or REL isn't what it sent, no number is given. Other digits, averaging or filter on a 195A come as a note.
- **An overload is never given as a number.** In `auto` the meter may still have been looking for its range, so measure once more. <!-- untested: keithley-auto-overload -->
- **dB is against 1 mW in 600 ohms,** unless somebody chose another impedance at a 197A's panel (197A p. 2-13). The meter doesn't tell.
- **With a 195A's `filter` on,** nobody has checked yet that a reading has nothing in it from before the call. <!-- untested: keithley195-filter --> The filter also slows the next call, and so does the FILTER key: Beamfind first waits until a reading from before must be done.
- **A 197A's diode test comes as DC volts on the 2V range,** with the drop in volts. The meter doesn't tell the two apart, so neither can Beamfind. You choose it with the ohms button, then the ones for 2k and 200k together.
- **If a 195A's display stands still and it doesn't answer any more,** switch it off and on, once nothing is on its amps jack. An overload may freeze it at the first `dmm_measure` after it was switched on. <!-- untested: keithley195-overload-freeze -->
- **If no reading comes,** the meter is off, or it waits for a trigger that another program chose. The call ends within 10 s and says what to check.

The 197's data logger and the 195A's buffer aren't supported. With a 195A in temperature Beamfind only listens, and `dmm_read` gives °C or °F.

## What the input takes

No range is a permission to go up to these, and your leads may allow less (197A p. 2-6, 195A p. 2-9).

| | 197 and 175 | 195 and 195A |
|---|---|---|
| **DC volts** | 1000 V DC or peak | 1000 V DC or peak |
| **AC volts** | 750 V rms, 1000 V peak | 700 V rms, 1000 V peak |
| **Ohms** | 350 V rms, or 450 V DC or peak for 10 s a minute | 250 V rms, 360 V peak |
| **Amps** | 2 A, or 10 A in its own jack (197A p. 2-4) | 2 A, from no more than 250 V, behind a fuse |
| **LO to earth** | 500 V | 500 V |

**On a 197's 200 mV and 2 V ranges** more than 300 V rms may be there for only 10 s a minute. So don't choose one of them for a higher voltage. AC volts also end at 10⁷ V·Hz, which is 100 V at 100 kHz.

**Ohms passes current through the circuit,** up to 2 mA. Switch the circuit off and discharge it first, and take the leads off a source before you change to ohms.
